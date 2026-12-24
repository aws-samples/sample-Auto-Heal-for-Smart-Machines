import * as cdk from "aws-cdk-lib";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as elbtargets from "aws-cdk-lib/aws-elasticloadbalancingv2-targets";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as s3deploy from "aws-cdk-lib/aws-s3-deployment";
import { Construct } from "constructs";
import * as fs from "fs";
import * as zlib from "zlib";
import * as path from "path";
import { resolveAutoHealNetwork } from "./network-lookup";

/**
 * WebrtcStack — the full server-side WebRTC media path for the robot camera, in
 * ONE stack:
 *
 *   1. coturn TURN relay  — NAT traversal for the robot↔cloud WebRTC connection.
 *   2. WebRTC server host — the frame server (:8001, the detection camera path the
 *      viewer/detect-Lambda/agent read via CloudFront /frame) + the MoveIt2 cloud
 *      IK plan service. This host runs NO Cosmos inference (that is the SageMaker
 *      endpoint); it was historically mis-named "Cosmos3" — it is a plain WebRTC/
 *      MoveIt CPU host.
 *
 * REGION/ACCOUNT PORTABLE. A clean `cdk deploy` into any account/region stands up
 * both instances with NO hardcoded account/region/VPC/subnet/SG/AMI/EIP: both run
 * in the NetworkStack VPC (discovered by tag) in PUBLIC subnets with in-stack
 * Elastic IPs, a latest-Ubuntu-22.04 AMI resolved via SSM public parameter, their
 * own security groups, and instance profiles scoped to exactly what each boot
 * script needs. Each instance registers its public IP to SSM on boot
 * (/auto-heal/coturn/public-ip, /auto-heal/cosmos3/public-ip).
 *
 * Keypair optional (-c keyName=…; prefer SSM). SSH closed unless -c sshCidr=… given.
 * WebRTC server instance type override: -c webrtcInstanceType=… (default m7i.2xlarge).
 *
 * Deploy (after NetworkStack + SharedStorage + Viewer buckets exist):
 *   npx cdk deploy -c stack=webrtc -c region=<REGION> -c account=<ACCOUNT_ID>
 */
const COTURN_USER_DATA = fs.readFileSync(
  path.join(__dirname, "userdata", "coturn-userdata.sh"),
  "utf8"
);
const WEBRTC_SERVER_USER_DATA = fs.readFileSync(
  path.join(__dirname, "userdata", "webrtc-server-userdata.sh"),
  "utf8"
);

/**
 * EC2 caps user data at 16 KB; webrtc-server-userdata.sh outgrew it (17.3 KB →
 * "User data is limited to 16384 bytes"). Ship the script gzip+base64 inside a
 * tiny wrapper that unpacks and runs it on first boot (base64 + gunzip are on
 * every Ubuntu AMI; no AWS CLI / S3 dependency). The readable script stays the
 * source of truth in lib/userdata/.
 */
function compressedUserData(script: string, name: string, env: Record<string, string> = {}): string {
  const b64 = zlib.gzipSync(Buffer.from(script, "utf8"), { level: 9 }).toString("base64");
  const out = `/var/lib/cloud/${name}`;
  return [
    "#!/bin/bash",
    "set -e",
    ...Object.entries(env).map(([k, v]) => `export ${k}=${v}`),
    `echo '${b64}' | base64 -d | gunzip > ${out}`,
    `chmod 700 ${out}`,
    `exec ${out}`,
    "",
  ].join("\n");
}

export class WebrtcStack extends cdk.Stack {
  public readonly coturnPublicIp: string;
  public readonly serverPublicIp: string;

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    const net = resolveAutoHealNetwork(this, "Webrtc");

    // DCV login password for the ubuntu user — the ONLY control on the open 8443
    // DCV port. Stored in Secrets Manager (auto-heal/webrtc-dcv-password); the
    // host's userdata reads it by name to set the ubuntu OS password on boot.
    // Creation is OPT-IN (-c createDcvSecret=true) for a brand-new account, so a
    // redeploy of an environment where the secret already exists does not clash
    // on the fixed name. When not creating it here, the secret must already exist
    // (created once out-of-band with a strong random value).
    // CLI context values arrive as STRINGS ("true"), so compare both forms — the old
    // `=== true` check silently skipped creation for `-c createDcvSecret=true`.
    const createDcv = String(this.node.tryGetContext("createDcvSecret")) === "true";
    let dcvSecret: secretsmanager.Secret | undefined;
    if (createDcv) {
      dcvSecret = new secretsmanager.Secret(this, "DcvPassword", {
        secretName: "auto-heal/webrtc-dcv-password",
        description: "DCV login password (ubuntu user) for the WebRTC server host",
        generateSecretString: {
          secretStringTemplate: JSON.stringify({ username: "ubuntu" }),
          generateStringKey: "password",
          passwordLength: 20,
          excludePunctuation: true,
        },
      });
    }

    // coturn long-term credential (shared by coturn, the frame-server viewer and the
    // robot). Previously a literal credential was hardcoded in five
    // files in the repo. Randomly generated here; readers fetch it by name at start.
    const turnSecret = new secretsmanager.Secret(this, "TurnCredentials", {
      secretName: "auto-heal/turn-credentials",
      description: "coturn TURN long-term credential (robot + frame-server viewer)",
      generateSecretString: {
        secretStringTemplate: JSON.stringify({ username: "robot" }),
        generateStringKey: "password",
        passwordLength: 24,
        excludePunctuation: true,
      },
    });

    // Ubuntu 22.04 LTS AMI via SSM public parameter (region-agnostic), PINNED per
    // account/region in cdk.context.json (cachedInContext). Without the pin every
    // synth resolved "latest", so any redeploy after Canonical published a new
    // image REPLACED coturn + the frame server (new IPs, lost on-host state).
    // To move to a newer AMI deliberately: `npx cdk context --reset <key>`.
    const ami = ec2.MachineImage.fromSsmParameter(
      "/aws/service/canonical/ubuntu/server/22.04/stable/current/amd64/hvm/ebs-gp2/ami-id",
      { os: ec2.OperatingSystemType.LINUX, cachedInContext: true }
    );

    const keyName = this.node.tryGetContext("keyName") as string | undefined;
    const sshCidr = this.node.tryGetContext("sshCidr") as string | undefined;

    // -------------------------------------------------------------------------
    // 1. coturn TURN relay
    // -------------------------------------------------------------------------
    const coturnSg = new ec2.SecurityGroup(this, "CoturnSg", {
      vpc: net.vpc,
      // No fixed securityGroupName: a pinned name forces a REPLACE-with-same-name
      // clash whenever CloudFormation must modify the SG. Let CDK auto-name it.
      description: "coturn TURN relay: 3478 tcp/udp + 49152-49252/udp",
      allowAllOutbound: true,
    });
    coturnSg.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(3478), "TURN control (tcp)");
    coturnSg.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.udp(3478), "TURN control (udp)");
    coturnSg.addIngressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.udpRange(49152, 49252),
      "TURN relay media (udp)"
    );
    if (sshCidr) {
      coturnSg.addIngressRule(ec2.Peer.ipv4(sshCidr), ec2.Port.tcp(22), "SSH (operator)");
    }

    const coturnRole = new iam.Role(this, "CoturnRole", {
      assumedBy: new iam.ServicePrincipal("ec2.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName("AmazonSSMManagedInstanceCore"),
      ],
    });
    coturnRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["ssm:PutParameter"],
        resources: [
          `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/coturn/public-ip`,
        ],
      })
    );

    turnSecret.grantRead(coturnRole);
    // EIP created BEFORE the instance and passed in as AUTO_HEAL_EIP: reading
    // public-ipv4 from IMDS at boot raced the EIP association and could advertise
    // the temporary auto-assigned IP to TURN clients.
    const coturnEip = new ec2.CfnEIP(this, "CoturnEip", { domain: "vpc" });

    const coturn = new ec2.Instance(this, "CoturnInstance", {
      vpc: net.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
      instanceType: ec2.InstanceType.of(ec2.InstanceClass.T3, ec2.InstanceSize.MICRO),
      machineImage: ami,
      securityGroup: coturnSg,
      role: coturnRole,
      keyName,
      userData: ec2.UserData.custom(
        [
          "#!/bin/bash",
          `export AUTO_HEAL_EIP=${coturnEip.ref}`,
          `export AUTO_HEAL_TURN_SECRET=${turnSecret.secretName}`,
          COTURN_USER_DATA.replace(/^#!.*\n/, ""),
        ].join("\n")
      ),
      // User data only runs on an instance's FIRST boot, so a changed boot script
      // must replace the instance — otherwise CloudFormation just stop/starts it
      // and the change never applies (silent drift).
      userDataCausesReplacement: true,
      blockDevices: [
        {
          deviceName: "/dev/sda1",
          volume: ec2.BlockDeviceVolume.ebs(20, {
            volumeType: ec2.EbsDeviceVolumeType.GP3,
            encrypted: true,
          }),
        },
      ],
    });
    cdk.Tags.of(coturn).add("Name", "coturn-relay");

    new ec2.CfnEIPAssociation(this, "CoturnEipAssoc", {
      allocationId: coturnEip.attrAllocationId,
      instanceId: coturn.instanceId,
    });
    this.coturnPublicIp = coturnEip.ref;

    // -------------------------------------------------------------------------
    // 2. WebRTC server host (frame server :8001 + MoveIt2 plan service)
    // -------------------------------------------------------------------------
    const serverSg = new ec2.SecurityGroup(this, "WebrtcServerSg", {
      vpc: net.vpc,
      description: "WebRTC server host: frame server (8001) + NICE DCV (8443)",
      allowAllOutbound: true,
    });
    // Frame path is fronted by CloudFront→ALB; allow the frame port from in-VPC.
    serverSg.addIngressRule(
      ec2.Peer.ipv4(net.vpc.vpcCidrBlock),
      ec2.Port.tcp(8001),
      "frame server"
    );
    // NICE DCV remote desktop (for MoveIt/RViz GUI). PRIVATE BY DEFAULT: no public
    // ingress on 8443. It used to be open to 0.0.0.0/0 gated only by the ubuntu OS
    // password (and, if the DCV secret was missing, a known placeholder password).
    // Reach it through an IAM-authenticated SSM tunnel instead:
    //   aws ssm start-session --target <instance-id> --region <REGION> \
    //     --document-name AWS-StartPortForwardingSession \
    //     --parameters portNumber=8443,localPortNumber=8443   → https://localhost:8443
    // -c dcvCidr=<operator-cidr> adds a narrow ingress if a tunnel isn't an option.
    const dcvCidr = this.node.tryGetContext("dcvCidr") as string | undefined;
    if (dcvCidr) {
      serverSg.addIngressRule(ec2.Peer.ipv4(dcvCidr), ec2.Port.tcp(8443), "NICE DCV (operator CIDR)");
    }
    if (sshCidr) {
      serverSg.addIngressRule(ec2.Peer.ipv4(sshCidr), ec2.Port.tcp(22), "SSH (operator)");
    }

    const serverRole = new iam.Role(this, "WebrtcServerRole", {
      assumedBy: new iam.ServicePrincipal("ec2.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName("AmazonSSMManagedInstanceCore"),
        // The CloudWatch agent (configured in webrtc-server-userdata.sh) ships
        // /var/log/syslog + disk usage to the /auto-heal/webrtc-server log group /
        // AutoHeal/WebRTCServer namespace that ObservabilityStack alarms on.
        iam.ManagedPolicy.fromAwsManagedPolicyName("CloudWatchAgentServerPolicy"),
      ],
    });
    serverRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["ssm:PutParameter"],
        resources: [
          `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/cosmos3/public-ip`,
          // Private (in-VPC) IP so the AgentCore runtime fetches frames directly
          // over the VPC instead of the public CloudFront /frame path.
          `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/cosmos3/private-ip`,
        ],
      })
    );
    serverRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["sts:GetCallerIdentity"], resources: ["*"] })
    );
    // Read the DCV password secret so userdata can set the ubuntu login password.
    serverRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["secretsmanager:GetSecretValue"],
        resources: [
          `arn:aws:secretsmanager:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:secret:auto-heal/webrtc-dcv-password*`,
        ],
      })
    );
    // KVS WebRTC signaling: the frame-server viewer connects to the signaling
    // channel as VIEWER to receive the robot's live stream, so it needs describe +
    // endpoint + ICE-config + connect-as-viewer on the channel. (This was missing,
    // which left the viewer running but AccessDenied on DescribeSignalingChannel.)
    serverRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:DescribeSignalingChannel",
          "kinesisvideo:GetSignalingChannelEndpoint",
          "kinesisvideo:GetIceServerConfig",
          "kinesisvideo:ConnectAsViewer",
        ],
        resources: [
          `arn:aws:kinesisvideo:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:channel/auto-heal-rover-webrtc/*`,
        ],
      })
    );
    serverRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["s3:GetObject", "s3:ListBucket"],
        resources: [
          `arn:aws:s3:::auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`,
          `arn:aws:s3:::auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}/*`,
        ],
      })
    );
    serverRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["s3:PutObject"],
        resources: [
          `arn:aws:s3:::auto-heal-viewer-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}/runtime-config.json`,
        ],
      })
    );

    const serverInstanceType =
      (this.node.tryGetContext("webrtcInstanceType") as string) || "m7i.2xlarge";

    turnSecret.grantRead(serverRole);
    const serverEip = new ec2.CfnEIP(this, "WebrtcServerEip", { domain: "vpc" });

    // Stage the host's boot artifacts (frame server, MoveIt plan service, MoveIt
    // config, M3Pro URDF) into the shared bucket BEFORE the instance boots — this
    // replaces the manual IaC/scripts/deploy-cosmos3-host.sh step, without which a
    // fresh region's userdata aborted on the first `aws s3 cp`. prune:false so
    // nothing else in the shared bucket is ever deleted.
    const sharedBucket = s3.Bucket.fromBucketName(
      this, "SharedBucket", `auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`
    );
    const repoRoot = path.join(__dirname, "..", "..");
    const stage = (id: string, src: s3deploy.ISource[], prefix: string) =>
      new s3deploy.BucketDeployment(this, id, {
        destinationBucket: sharedBucket,
        destinationKeyPrefix: prefix,
        sources: src,
        prune: false,
        retainOnDelete: true,
        memoryLimit: 1024,
      });
    const staged = [
      stage("StageWebrtcViewer", [s3deploy.Source.asset(path.join(repoRoot, "src/cloud/webrtc"), {
        exclude: ["*", "!gst_webrtc_viewer.py", "!requirements.txt"] })], "deploy/webrtc"),
      stage("StageMoveitService", [s3deploy.Source.asset(path.join(repoRoot, "src/cloud/moveit"), {
        exclude: ["*", "!moveit_plan_service.py"] })], "deploy/moveit"),
      stage("StageMoveitConfig", [s3deploy.Source.asset(path.join(repoRoot, "resources/test_moveit_config"))],
        "deploy/moveit/test_moveit_config"),
      stage("StageM3ProUrdf", [s3deploy.Source.asset(path.join(repoRoot, "resources/M3Pro"))], "rosmaster/M3Pro"),
    ];

    const server = new ec2.Instance(this, "WebrtcServerInstance", {
      vpc: net.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
      instanceType: new ec2.InstanceType(serverInstanceType),
      machineImage: ami,
      securityGroup: serverSg,
      role: serverRole,
      keyName,
      userData: ec2.UserData.custom(
        compressedUserData(WEBRTC_SERVER_USER_DATA, "auto-heal-webrtc-server-userdata.sh", {
          AUTO_HEAL_EIP: serverEip.ref,
          AUTO_HEAL_TURN_SECRET: turnSecret.secretName,
        })
      ),
      // User data runs only on FIRST boot — a changed boot script must replace the
      // instance, or the change silently never applies.
      userDataCausesReplacement: true,
      blockDevices: [
        {
          deviceName: "/dev/sda1",
          volume: ec2.BlockDeviceVolume.ebs(200, {
            volumeType: ec2.EbsDeviceVolumeType.GP3,
            encrypted: true,
            // The host is fully reproducible from the repo (boot script + artifacts
            // staged above), so its root volume is deleted with the instance —
            // previously `false` left a detached 200 GB volume after every replacement.
            deleteOnTermination: true,
          }),
        },
      ],
    });
    cdk.Tags.of(server).add("Name", "auto-heal-webrtc-server");
    staged.forEach((d) => server.node.addDependency(d));
    // The host reads the DCV password on FIRST boot only; make sure the secret
    // exists before the instance is created.
    if (dcvSecret) server.node.addDependency(dcvSecret);
    new ec2.CfnEIPAssociation(this, "WebrtcServerEipAssoc", {
      allocationId: serverEip.attrAllocationId,
      instanceId: server.instanceId,
    });
    this.serverPublicIp = serverEip.ref;

    // --- Frame-delivery ALB (CloudFront /frame* -> VPC origin -> ALB -> host:8001) ---
    // The browser live camera fetches /frame from CloudFront. CloudFront reaches this
    // INTERNAL ALB through a CloudFront VPC origin, so the CloudFront-to-ALB hop stays
    // on the AWS network and the ALB has no internet-facing listener. The ALB forwards
    // to the frame server on 8001 ONLY when the X-Origin-Verify header matches the
    // shared secret (default: 403). ViewerStack reads the VPC origin id and the origin
    // domain from the SSM parameters published below.
    //
    // TLS on the hop: pass -c frameDomain=<name> and -c frameCertArn=<ACM cert ARN in
    // this region covering that name> to serve HTTPS only (no port 80 listener) and set
    // the VPC origin to HTTPS-only. Without them the hop is HTTP inside the VPC.
    const frameDomain = (this.node.tryGetContext("frameDomain") as string | undefined)?.trim() || undefined;
    const frameCertArn = (this.node.tryGetContext("frameCertArn") as string | undefined)?.trim() || undefined;
    if (!!frameDomain !== !!frameCertArn) {
      throw new Error("-c frameDomain and -c frameCertArn must be passed together (or neither).");
    }
    const frameHttps = !!frameCertArn;
    const frameListenerPort = frameHttps ? 443 : 80;
    if (!frameHttps) {
      cdk.Annotations.of(this).addWarningV2(
        "auto-heal:frameOriginHttp",
        "The CloudFront-to-frame-ALB hop uses HTTP inside the VPC. Pass -c frameDomain and " +
          "-c frameCertArn to encrypt it with TLS."
      );
    }

    const albSg = new ec2.SecurityGroup(this, "FrameAlbSg", {
      vpc: net.vpc,
      description: `Frame ALB: ${frameListenerPort} from the CloudFront VPC origin (header-gated to host:8001)`,
      allowAllOutbound: true,
    });
    // The CloudFront VPC origin connects from ENIs inside this VPC; nothing outside
    // the VPC can reach the internal ALB.
    albSg.addIngressRule(
      ec2.Peer.ipv4(net.vpc.vpcCidrBlock),
      ec2.Port.tcp(frameListenerPort),
      "CloudFront VPC origin to frame ALB (header-gated)"
    );
    // ALB -> frame server on 8001
    serverSg.addIngressRule(albSg, ec2.Port.tcp(8001), "frame ALB to frame server");

    const regionName = cdk.Token.isUnresolved(this.region) ? "edge" : this.region;
    const frameAlb = new elbv2.ApplicationLoadBalancer(this, "FrameAlb", {
      vpc: net.vpc,
      internetFacing: false,
      securityGroup: albSg,
      // Stable, readable name from the stack's CONCRETE region (env is always set by
      // bin/app.ts). An internal ALB replaces the earlier internet-facing one, so it
      // gets a new name (an ALB name and scheme cannot change in place).
      // -c frameAlbName=<name> sets the name explicitly.
      loadBalancerName:
        (this.node.tryGetContext("frameAlbName") as string | undefined) ||
        `auto-heal-frame-vpc-${regionName}`.slice(0, 32),
      vpcSubnets: { subnets: net.privateSubnets },
    });

    const frameTg = new elbv2.ApplicationTargetGroup(this, "FrameTg", {
      vpc: net.vpc,
      port: 8001,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targetType: elbv2.TargetType.INSTANCE,
      targets: [new elbtargets.InstanceTarget(server, 8001)],
      healthCheck: { path: "/health", healthyHttpCodes: "200" },
    });

    // Shared secret the CloudFront origin injects as X-Origin-Verify (ViewerStack
    // stores it in Secrets Manager: auto-heal/cloudfront-origin-verify). An ALB
    // listener-rule header condition needs a PLAIN literal, not a secret dynamic
    // reference (that fails to resolve at rule-create). Pass the value at deploy
    // via -c originVerify=<value>; both this ALB and ViewerStack's CloudFront
    // custom header must use the same literal:
    //   -c originVerify="$(aws secretsmanager get-secret-value --region <REGION> \
    //       --secret-id auto-heal/cloudfront-origin-verify --query SecretString --output text)"
    // FAIL-CLOSED: if it is omitted the ALB rejects EVERY request (403) — it never
    // falls back to forwarding ungated (which let any CloudFront distribution, not
    // just ours, reach the frame server). Deploy ViewerStack first so the secret exists.
    const originVerify = this.node.tryGetContext("originVerify") as string | undefined;
    if (!originVerify) {
      cdk.Annotations.of(this).addWarningV2(
        "auto-heal:originVerifyMissing",
        "originVerify not set: the frame ALB will reject all requests (fail-closed). " +
          "Pass -c originVerify=<auto-heal/cloudfront-origin-verify secret value>."
      );
    }

    const listener = frameAlb.addListener("FrameListener", {
      port: frameListenerPort,
      protocol: frameHttps ? elbv2.ApplicationProtocol.HTTPS : elbv2.ApplicationProtocol.HTTP,
      ...(frameHttps
        ? {
            certificates: [elbv2.ListenerCertificate.fromArn(frameCertArn!)],
            sslPolicy: elbv2.SslPolicy.RECOMMENDED_TLS,
          }
        : {}),
      open: false,
      defaultAction: elbv2.ListenerAction.fixedResponse(403, {
        contentType: "text/plain",
        messageBody: "Forbidden",
      }),
    });
    if (originVerify) {
      listener.addAction("ForwardIfVerified", {
        priority: 10,
        conditions: [elbv2.ListenerCondition.httpHeader("X-Origin-Verify", [originVerify])],
        action: elbv2.ListenerAction.forward([frameTg]),
      });
    }

    // CloudFront VPC origin for the internal ALB. It lives in this stack (next to the
    // ALB) because ViewerStack deploys first and must not import WebrtcStack.
    // CloudFront is global, so the name is region-qualified.
    const frameVpcOrigin = new cloudfront.VpcOrigin(this, "FrameVpcOrigin", {
      endpoint: cloudfront.VpcOriginEndpoint.applicationLoadBalancer(frameAlb),
      vpcOriginName: `auto-heal-frame-${regionName}`,
      protocolPolicy: frameHttps
        ? cloudfront.OriginProtocolPolicy.HTTPS_ONLY
        : cloudfront.OriginProtocolPolicy.HTTP_ONLY,
      ...(frameHttps ? { originSslProtocols: [cloudfront.OriginSslPolicy.TLS_V1_2] } : {}),
    });

    // Publish what ViewerStack needs to wire /frame* (no hardcoding). The origin domain
    // is the certificate's name when TLS is on, else the internal ALB DNS name.
    const frameOriginDomain = frameDomain ?? frameAlb.loadBalancerDnsName;
    new ssm.StringParameter(this, "FrameAlbDnsParam", {
      parameterName: "/auto-heal/viewer/frame-alb-dns",
      stringValue: frameOriginDomain,
      description: "Domain of the CloudFront /frame* VPC origin (frameDomain, or the internal ALB DNS)",
    });
    new ssm.StringParameter(this, "FrameVpcOriginIdParam", {
      parameterName: "/auto-heal/viewer/frame-vpc-origin-id",
      stringValue: frameVpcOrigin.vpcOriginId,
      description: "CloudFront VPC origin id for the internal frame ALB",
    });

    new cdk.CfnOutput(this, "FrameAlbDns", { value: frameAlb.loadBalancerDnsName });
    new cdk.CfnOutput(this, "FrameVpcOriginId", { value: frameVpcOrigin.vpcOriginId });
    if (frameDomain) {
      new cdk.CfnOutput(this, "FrameDomainTarget", {
        value: frameAlb.loadBalancerDnsName,
        description: `Optional: point ${frameDomain} (CNAME/alias) at this internal ALB name`,
      });
    }

    new cdk.CfnOutput(this, "CoturnInstanceId", { value: coturn.instanceId });
    new cdk.CfnOutput(this, "CoturnPublicIp", { value: coturnEip.ref });
    new cdk.CfnOutput(this, "WebrtcServerInstanceId", { value: server.instanceId });
    new cdk.CfnOutput(this, "WebrtcServerPublicIp", { value: serverEip.ref });
  }
}
