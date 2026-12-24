import * as cdk from "aws-cdk-lib";
import * as kvs from "aws-cdk-lib/aws-kinesisvideo";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";

export class KvsStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    const stream = new kvs.CfnStream(this, "RoverCameraStream", {
      name: "auto-heal-rover-camera",
      dataRetentionInHours: 24,
    });

    // Add KVS permissions to the existing Greengrass token exchange role
    const coreDeviceRole = iam.Role.fromRoleName(
      this,
      "CoreDeviceRole",
      "GreengrassV2CoreDeviceRole"
    );

    // The role is account-GLOBAL and shared by every regional backend, so the policy
    // that carries this region's (region-specific ARN) statements MUST have a
    // region-qualified name. `coreDeviceRole.addToPrincipalPolicy(...)` on an imported
    // role auto-creates one policy named only from the logical id
    // ("CoreDeviceRolePolicy10912F6C") — identical in every region — so a second
    // region either fails ("already exists on the role") or, worse, would overwrite
    // the first region's statements. Collect the statements and attach ONE explicit,
    // region-named policy instead.
    const coreDeviceStatements: iam.PolicyStatement[] = [];

    coreDeviceStatements.push(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:PutMedia",
          "kinesisvideo:GetDataEndpoint",
          "kinesisvideo:DescribeStream",
          "kinesisvideo:CreateStream",
        ],
        resources: [
          `arn:aws:kinesisvideo:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:stream/auto-heal-rover-camera/*`,
        ],
      })
    );

    new cdk.CfnOutput(this, "StreamName", {
      value: stream.name!,
    });

    // --- WebRTC Signaling Channel ---
    const signalingChannel = new kvs.CfnSignalingChannel(this, "RoverWebRTCChannel", {
      name: "auto-heal-rover-webrtc",
      type: "SINGLE_MASTER",
      messageTtlSeconds: 60,
    });

    // Add WebRTC signaling permissions to Greengrass role
    coreDeviceStatements.push(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:ConnectAsMaster",
          "kinesisvideo:GetSignalingChannelEndpoint",
          "kinesisvideo:DescribeSignalingChannel",
          "kinesisvideo:GetIceServerConfig",
        ],
        resources: [
          `arn:aws:kinesisvideo:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:channel/auto-heal-rover-webrtc/*`,
        ],
      })
    );

    // SSM Parameter Store: read coturn/cosmos3 IPs for WebRTC config
    coreDeviceStatements.push(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/*`,
        ],
      })
    );

    // TURN credential (auto-heal/turn-credentials, created by WebrtcStack): the
    // robot's gst_webrtc_master reads it to authenticate to coturn — read-only,
    // this one secret only.
    coreDeviceStatements.push(
      new iam.PolicyStatement({
        actions: ["secretsmanager:GetSecretValue"],
        resources: [
          `arn:aws:secretsmanager:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:secret:auto-heal/turn-credentials-*`,
        ],
      })
    );

    // Robot software releases (src/edge/updater): the robot's auto-heal-update pulls
    // robot-releases/<id>/manifest.json + files from this region's shared bucket with
    // its own IoT-credential-provider credentials. Read-only, that prefix only; write
    // access stays with deployers (anyone who can write here can run code on the robot).
    coreDeviceStatements.push(
      new iam.PolicyStatement({
        actions: ["s3:GetObject"],
        resources: [
          `arn:aws:s3:::auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}/robot-releases/*`,
        ],
      })
    );

    new iam.Policy(this, "CoreDeviceKvsPolicy", {
      policyName: `auto-heal-kvs-core-device-${cdk.Aws.REGION}`,
      roles: [coreDeviceRole],
      statements: coreDeviceStatements,
    });

    new cdk.CfnOutput(this, "SignalingChannelName", {
      value: "auto-heal-rover-webrtc",
      description: "WebRTC Signaling Channel for live video",
    });

    // --- SSM Parameters for WebRTC IP configuration ---
    // Seeded as placeholders; the coturn and cosmos3 instances register their real
    // public IPs here via their boot scripts (self-registering, no cross-stack
    // EIP coupling). KvsStack owning the parameter resource keeps a single creator.
    new cdk.aws_ssm.StringParameter(this, "CoturnIpParam", {
      parameterName: "/auto-heal/coturn/public-ip",
      description: "Public IP of the coturn TURN relay server (registered on boot)",
      stringValue: "0.0.0.0",
    });

    new cdk.aws_ssm.StringParameter(this, "Cosmos3IpParam", {
      parameterName: "/auto-heal/cosmos3/public-ip",
      description: "Public IP of the Cosmos 3 host (registered on boot)",
      stringValue: "0.0.0.0",
    });
  }
}
