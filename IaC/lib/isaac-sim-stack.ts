import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import { Construct } from "constructs";
import { resolveSimNetwork } from "./network-lookup";
import { GpuHostPool, instanceTypesFromContext } from "./constructs/gpu-host-pool";

// The ROS 2 workspaces release that matches Isaac Sim 5.1, checked against its commit
// before it is built.
const ROS_WS_TAG = "IsaacSim-5.1.0";
const ROS_WS_COMMIT = "50de00358f220d790d17050c6368cfe9a9cb9f51";
// SHA-256 of the NICE DCV 2024.0-17979 Ubuntu 22.04 server bundle (AWS download host).
const DCV_2024_SHA256 = "a296c2c45d0bd673693b4c3741517b997caa2d398ba055436046821640bed8d7";

/**
 * IsaacSimStack: the optional Isaac Sim 5.1 GPU workstation (NICE DCV desktop,
 * ROS 2 Humble, MoveIt 2) plus the nightly auto-stop Lambda for both sim hosts.
 *
 * Network: the host runs in the SHARED auto-heal VPC owned by NetworkStack (found
 * with resolveSimNetwork: public subnets by default, -c simSubnetType=private for
 * an SSM-only host). This stack creates no VPC, subnet or internet gateway; it
 * has its own security group (no inbound rules unless -c adminCidr is passed).
 *
 * Capacity: the host comes from a GpuHostPool, a 1-instance Auto Scaling group
 * that tries ISAAC_SIM_DEFAULT_INSTANCE_TYPES in order (override with
 * -c isaacSimInstanceTypes=a,b,c) in every AZ of the VPC, so one type being out
 * of capacity in one AZ no longer rolls the stack back. The output
 * ChosenInstanceType shows which type was launched.
 */
// Isaac Sim 5.1 needs an RTX-class NVIDIA GPU with >= 24 GB. Priority order:
// L4 first (cheapest), then L40S, then A10G. Approx. us-east-1 On-Demand $/hr
// (for visibility only, never used in logic): g6.4xlarge ~1.32 (L4 24 GB),
// g6.8xlarge ~2.01 (L4), g6e.4xlarge ~3.00 (L40S 48 GB), g5.4xlarge ~1.62
// (A10G 24 GB), g6e.8xlarge ~4.53 (L40S).
// Override: -c isaacSimInstanceTypes=a,b,c (priority order, max 20).
export const ISAAC_SIM_DEFAULT_INSTANCE_TYPES = [
  "g6.4xlarge",
  "g6.8xlarge",
  "g6e.4xlarge",
  "g5.4xlarge",
  "g6e.8xlarge",
];

export class IsaacSimStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // Shared auto-heal VPC (owned by NetworkStack); this stack creates no VPC,
    // subnets or internet gateway of its own.
    const { vpc, publicSubnets, subnetType } = resolveSimNetwork(this, "IsaacSim");

    const securityGroup = new ec2.SecurityGroup(this, "IsaacSimSG", {
      vpc,
      allowAllOutbound: true,
    });

    // No inbound rules by default (the instance has SSM Session Manager: use
    // `aws ssm start-session --document-name AWS-StartPortForwardingSession` for DCV / SSH).
    // Pass ONE narrow CIDR to allow direct access from it: -c adminCidr=203.0.113.7/32
    // (deploy.sh detects your public IP). The whole internet is refused.
    const adminCidr = this.node.tryGetContext("adminCidr") as string | undefined;
    if (adminCidr && /^(0\.0\.0\.0\/0|::\/0)$/.test(adminCidr.trim())) {
      throw new Error("adminCidr must be a specific address range, not the whole internet (" + adminCidr + ")");
    }
    if (adminCidr) {
      securityGroup.addIngressRule(ec2.Peer.ipv4(adminCidr.trim()), ec2.Port.tcp(8443), "NICE DCV (admin CIDR)");
      securityGroup.addIngressRule(ec2.Peer.ipv4(adminCidr.trim()), ec2.Port.tcp(22), "SSH (admin CIDR)");
    }

    const role = new iam.Role(this, "IsaacSimRole", {
      assumedBy: new iam.ServicePrincipal("ec2.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName("AmazonSSMManagedInstanceCore"),
      ],
    });

    role.addToPolicy(new iam.PolicyStatement({
      actions: ["s3:GetObject"],
      resources: [`arn:aws:s3:::dcv-license.${cdk.Aws.REGION}/*`],
    }));

    // Shared bucket, mounted read/write at ~/s3-shared with Mountpoint for S3
    // (--allow-overwrite). These are the actions Mountpoint documents as needed for
    // full read/write/delete access; no bucket-level administration.
    const sharedBucketArn = `arn:aws:s3:::auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`;
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["s3:ListBucket", "s3:GetBucketLocation"],
      resources: [sharedBucketArn],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload", "s3:DeleteObject"],
      resources: [`${sharedBucketArn}/*`],
    }));

    // IoT for the sim digital twin (src/digital-twin/physical_ai_demo.py). The sim
    // talks to the ROBOT BACKEND's IoT Core, which may be a different region than
    // this stack (e.g. this host in us-east-2, robot backend in us-east-1): set
    // -c simIotRegion=<backend-region> (defaults to this stack's region).
    // It PUBLISHES only under auto-heal/sim/* (the viewer's "Sim" twin source) and
    // never to the real robot's auto-heal/arm6_joints, which it may still subscribe
    // to as remote joint/grip input.
    const simIotRegion =
      (this.node.tryGetContext("simIotRegion") as string | undefined) || cdk.Aws.REGION;
    const iotArn = (res: string) =>
      `arn:aws:iot:${simIotRegion}:${cdk.Aws.ACCOUNT_ID}:${res}`;
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:Connect"],
      resources: [iotArn("client/isaac-sim-twin-*"), iotArn("client/isaac-pai-*")],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:Subscribe"],
      resources: [iotArn("topicfilter/auto-heal/*")],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:Receive"],
      resources: [iotArn("topic/auto-heal/*")],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:Publish"],
      resources: [iotArn("topic/auto-heal/sim/*")],
    }));

    const ubuntuPassword = new secretsmanager.Secret(this, "UbuntuPassword", {
      secretName: "auto-heal/isaac-sim/ubuntu-password",
      description: "Ubuntu user password for Isaac Sim EC2 instance",
      generateSecretString: {
        excludePunctuation: false,
        passwordLength: 24,
        excludeCharacters: "'\"\\`$",
      },
    });

    role.addToPolicy(new iam.PolicyStatement({
      actions: ["secretsmanager:GetSecretValue"],
      resources: [ubuntuPassword.secretArn],
    }));

    const ami = ec2.MachineImage.fromSsmParameter(
      "/aws/service/canonical/ubuntu/server/22.04/stable/current/amd64/hvm/ebs-gp2/ami-id"
    );

    const userData = ec2.UserData.forLinux();
    userData.addCommands(
      "#!/bin/bash",
      "set -ex",
      "export DEBIAN_FRONTEND=noninteractive",
      "",
      "# Update system",
      "apt-get update && apt-get upgrade -y",
      "",
      "# Install NVIDIA driver 550",
      "apt-get install -y linux-headers-$(uname -r) build-essential",
      "apt-get install -y nvidia-driver-550-server nvidia-cuda-toolkit",
      "",
      "# Install NICE DCV",
      "apt-get install -y wget",
      'wget https://d1uj6qtbmh3dt5.cloudfront.net/NICE-GPG-KEY',
      'gpg --import NICE-GPG-KEY',
      "wget https://d1uj6qtbmh3dt5.cloudfront.net/2024.0/Servers/nice-dcv-2024.0-17979-ubuntu2204-x86_64.tgz",
      `echo "${DCV_2024_SHA256}  nice-dcv-2024.0-17979-ubuntu2204-x86_64.tgz" | sha256sum -c -`,
      "tar -xvzf nice-dcv-2024.0-17979-ubuntu2204-x86_64.tgz",
      "cd nice-dcv-2024.0-17979-ubuntu2204-x86_64",
      "apt-get install -y ./nice-dcv-server_*.deb",
      "apt-get install -y ./nice-dcv-web-viewer_*.deb",
      "apt-get install -y ./nice-xdcv_*.deb",
      "apt-get install -y ./nice-dcv-gl_*.deb",
      "cd ..",
      "",
      "# Configure NICE DCV",
      "mkdir -p /etc/dcv",
      "cat > /etc/dcv/dcv.conf << 'EOF'",
      "[license]",
      "[log]",
      "[session-management]",
      "# create-session is FALSE: the DCV automatic session is CONSOLE type, which binds",
      "# to a GDM-launched GPU Xorg. On this headless datacenter GPU (NVIDIA L4, no display",
      "# engine) that Xorg crash-loops ('(EE) NVIDIA: Failed to select a display subsystem',",
      "# /dev/dri/card0 missing) and the DCV client just spins. We instead create a VIRTUAL",
      "# session on boot (Xdcv + nice-dcv-gl EGL offload) via auto-heal-dcv-session.service.",
      "create-session = false",
      "[session-management/defaults]",
      "[session-management/automatic-console-session]",
      "owner=\"ubuntu\"",
      "[display]",
      "[connectivity]",
      "web-port=8443",
      "EOF",
      "",
      "# Enable and start DCV",
      "mkdir -p /etc/dcv/tls",
      "openssl req -x509 -newkey rsa:2048 -keyout /etc/dcv/tls/key.pem -out /etc/dcv/tls/cert.pem -days 365 -nodes -subj '/CN=localhost'",
      "chown dcv:dcv /etc/dcv/tls/key.pem /etc/dcv/tls/cert.pem",
      "chmod 600 /etc/dcv/tls/key.pem",
      "systemctl enable dcvserver",
      "",
      "# Boot-time DCV VIRTUAL session (headless-GPU safe — see dcv.conf note above).",
      "cat > /usr/local/bin/auto-heal-dcv-session.sh << 'SH'",
      "#!/bin/bash",
      "set -e",
      "for i in $(seq 1 30); do dcv list-endpoints >/dev/null 2>&1 && break; sleep 2; done",
      "if dcv list-sessions 2>/dev/null | grep -q \"'console'\"; then exit 0; fi",
      "dcv create-session --type=virtual --owner ubuntu console",
      "dcv list-sessions",
      "SH",
      "chmod +x /usr/local/bin/auto-heal-dcv-session.sh",
      "cat > /etc/systemd/system/auto-heal-dcv-session.service << 'UNIT'",
      "[Unit]",
      "Description=Create AutoHeal DCV virtual session (headless-GPU safe)",
      "After=dcvserver.service",
      "Requires=dcvserver.service",
      "[Service]",
      "Type=oneshot",
      "RemainAfterExit=yes",
      "ExecStart=/usr/local/bin/auto-heal-dcv-session.sh",
      "[Install]",
      "WantedBy=multi-user.target",
      "UNIT",
      "systemctl enable auto-heal-dcv-session.service",
      "",
      "# Install Isaac Sim 5.1 (workstation method)",
      "apt-get install -y python3-pip unzip",
      "mkdir -p /home/ubuntu/isaacsim",
      "wget -O /tmp/isaac-sim-5.1.0.zip https://downloads.isaacsim.nvidia.com/isaac-sim-standalone-5.1.0-linux-x86_64.zip",
      "unzip /tmp/isaac-sim-5.1.0.zip -d /home/ubuntu/isaacsim",
      "rm /tmp/isaac-sim-5.1.0.zip",
      "cd /home/ubuntu/isaacsim && ./post_install.sh",
      "chown -R ubuntu:ubuntu /home/ubuntu/isaacsim",
      "",
      "# Set up desktop environment for DCV",
      "apt-get install -y ubuntu-desktop-minimal gdm3",
      "nvidia-xconfig --preserve-busid --enable-all-gpus",
      "systemctl set-default graphical.target",
      "",
      "# Install VS Code",
      "wget -qO- https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor > /usr/share/keyrings/packages.microsoft.gpg",
      "echo 'deb [arch=amd64 signed-by=/usr/share/keyrings/packages.microsoft.gpg] https://packages.microsoft.com/repos/code stable main' > /etc/apt/sources.list.d/vscode.list",
      "apt-get update",
      "apt-get install -y code",
      "",
      "# Install ROS2 Humble",
      "apt-get install -y software-properties-common curl",
      "curl -sSL https://raw.githubusercontent.com/ros/rosdistro/master/ros.key -o /usr/share/keyrings/ros-archive-keyring.gpg",
      "echo 'deb [arch=amd64 signed-by=/usr/share/keyrings/ros-archive-keyring.gpg] http://packages.ros.org/ros2/ubuntu jammy main' > /etc/apt/sources.list.d/ros2.list",
      "apt-get update",
      "apt-get install -y ros-humble-desktop ros-humble-vision-msgs ros-humble-ackermann-msgs ros-humble-moveit",
      "apt-get install -y python3-rosdep python3-rosinstall python3-rosinstall-generator python3-wstool python3-colcon-common-extensions",
      "rosdep init || true",
      "su - ubuntu -c 'rosdep update'",
      "",
      "# Clone and build Isaac Sim ROS2 workspace",
      `su - ubuntu -c 'cd /home/ubuntu && git clone --depth 1 --branch ${ROS_WS_TAG} https://github.com/isaac-sim/IsaacSim-ros_workspaces.git'`,
      `[ "$(su - ubuntu -c 'git -C /home/ubuntu/IsaacSim-ros_workspaces rev-parse HEAD')" = "${ROS_WS_COMMIT}" ] || { echo "IsaacSim-ros_workspaces ${ROS_WS_TAG} is not commit ${ROS_WS_COMMIT}; stopping" >&2; exit 1; }`,
      "su - ubuntu -c 'source /opt/ros/humble/setup.bash && cd /home/ubuntu/IsaacSim-ros_workspaces/humble_ws && rosdep install -i --from-path src --rosdistro humble -y && colcon build'",
      "echo 'source /opt/ros/humble/setup.bash' >> /home/ubuntu/.bashrc",
      "echo 'source /home/ubuntu/IsaacSim-ros_workspaces/humble_ws/install/local_setup.bash' >> /home/ubuntu/.bashrc",
      "echo 'export VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/nvidia_icd.json' >> /home/ubuntu/.bashrc",
      "echo 'alias isaacsim=\"/home/ubuntu/isaacsim/isaac-sim.sh\"' >> /home/ubuntu/.bashrc",
      "rm -f /usr/share/vulkan/icd.d/intel_*.json /usr/share/vulkan/icd.d/lvp_*.json /usr/share/vulkan/icd.d/radeon_*.json /usr/share/vulkan/icd.d/virtio_*.json",
      "",
      "# Set password for ubuntu user (persists across AMI relaunches via cloud-init)",
      "# Tracing off: with set -x the password would be written to the cloud-init log.",
      "set +x",
      `UBUNTU_PASSWORD=$(aws secretsmanager get-secret-value --secret-id ${ubuntuPassword.secretName} --region ${cdk.Aws.REGION} --query SecretString --output text)`,
      "echo \"ubuntu:$UBUNTU_PASSWORD\" | chpasswd",
      "unset UBUNTU_PASSWORD",
      "set -x",
      "cat > /etc/cloud/cloud.cfg.d/99-keep-password.cfg << 'EOF'",
      "chpasswd:",
      "  expire: false",
      "ssh_pwauth: true",
      "EOF",
      "",
      "# Install and configure Mountpoint for S3",
      "wget -q https://s3.amazonaws.com/mountpoint-s3-release/latest/x86_64/mount-s3.deb",
      "apt-get install -y ./mount-s3.deb",
      "rm mount-s3.deb",
      `mkdir -p /home/ubuntu/s3-shared`,
      `printf '#!/bin/bash\\nmountpoint -q /home/ubuntu/s3-shared || mount-s3 auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION} /home/ubuntu/s3-shared --allow-other --allow-overwrite --uid 1000 --gid 1000\\nexit 0\\n' > /etc/rc.local`,
      "chmod +x /etc/rc.local",
      `mount-s3 auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION} /home/ubuntu/s3-shared --allow-other --allow-overwrite --uid 1000 --gid 1000 || true`,
      "",
      "# Reboot to load NVIDIA driver",
      "reboot"
    );

    // Capacity pool: a 1-instance Auto Scaling group that tries these types in
    // order, in every AZ of the shared VPC, instead of one type in one AZ.
    const instanceTypes = instanceTypesFromContext(this, "isaacSimInstanceTypes", ISAAC_SIM_DEFAULT_INSTANCE_TYPES);
    const host = new GpuHostPool(this, "IsaacSimHost", {
      vpc,
      subnets: publicSubnets,
      securityGroup,
      role,
      machineImage: ami,
      userData,
      instanceTypes,
      rootVolumeGiB: 500,
      keyPairName: cdk.Fn.ref("KeyPairName"),
      hostName: "isaac-sim",
      associatePublicIpAddress: subnetType === "public",
    });

    new cdk.CfnParameter(this, "KeyPairName", {
      type: "AWS::EC2::KeyPair::KeyName",
      description: "EC2 Key Pair for SSH access",
    });

    new cdk.CfnOutput(this, "InstancePublicIp", {
      value: host.publicIpOutput,
      description: "Public IP at launch (changes after a stop/start; \"none\" with simSubnetType=private) - NICE DCV at https://<IP>:8443 only from -c adminCidr; otherwise use an SSM port-forward",
    });

    new cdk.CfnOutput(this, "DcvTunnelCommand", {
      value:
        `aws ssm start-session --region ${cdk.Aws.REGION} --target ${host.instanceIdOutput} ` +
        `--document-name AWS-StartPortForwardingSession --parameters portNumber=8443,localPortNumber=8443` +
        `  # then open https://localhost:8443 (no inbound rule needed)`,
      description: "Reach NICE DCV through SSM when you did not pass -c adminCidr",
    });

    new cdk.CfnOutput(this, "UbuntuPasswordCommand", {
      value:
        `aws secretsmanager get-secret-value --region ${cdk.Aws.REGION} ` +
        `--secret-id ${ubuntuPassword.secretName} --query SecretString --output text`,
      description: "DCV login: user 'ubuntu', password from this command",
    });

    new cdk.CfnOutput(this, "InstanceId", {
      value: host.instanceIdOutput,
      description: "Instance launched by the capacity pool (same instance across stop/start)",
    });

    new cdk.CfnOutput(this, "ChosenInstanceType", {
      value: host.chosenInstanceType,
      description: `Type picked from the pool (${instanceTypes.join(" > ")})`,
    });

    new cdk.CfnOutput(this, "InstanceAvailabilityZone", {
      value: host.availabilityZoneOutput,
    });

    new cdk.CfnOutput(this, "AutoScalingGroupName", {
      value: host.asgName,
      description: "1-instance ASG that owns the host (replacement processes are suspended)",
    });

    new cdk.CfnOutput(this, "PasswordSecretArn", {
      value: ubuntuPassword.secretArn,
      description: "Secrets Manager ARN for ubuntu password",
    });

    // Lambda to stop running EC2 instances and delete SageMaker endpoints.
    // Both sim hosts are launched by GpuHostPool Auto Scaling groups. They still
    // match this Lambda's filter and IAM condition because auto-stop=yes is set on
    // the INSTANCE through the launch template TagSpecifications. Stopping one
    // does not make its group replace it: GpuHostPool suspends HealthCheck and
    // ReplaceUnhealthy (a stopped instance fails EC2 health checks), AZRebalance
    // and Terminate on the group.
    const stopInstancesFn = new lambda.Function(this, "StopInstancesFn", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromInline(`
import boto3

def handler(event, context):
    # Stop EC2 instances that opted in with the tag auto-stop=yes (the simulation hosts).
    # Untagged instances, including the WebRTC hosts and anything else in the region, are never touched.
    ec2 = boto3.client('ec2')
    response = ec2.describe_instances(Filters=[
        {'Name': 'instance-state-name', 'Values': ['running']},
        {'Name': 'tag:auto-stop', 'Values': ['yes']},
    ])
    instance_ids = [inst['InstanceId'] for r in response['Reservations'] for inst in r['Instances']]
    if instance_ids:
        ec2.stop_instances(InstanceIds=instance_ids)
        print(f'Stopped instances: {instance_ids}')
    else:
        print('No instances to stop')

    # Delete SageMaker object detection endpoint
    sm = boto3.client('sagemaker')
    endpoint_name = 'auto-heal-object-detection'
    try:
        sm.describe_endpoint(EndpointName=endpoint_name)
        sm.delete_endpoint(EndpointName=endpoint_name)
        print(f'Deleted SageMaker endpoint: {endpoint_name}')
    except sm.exceptions.ClientError:
        print(f'SageMaker endpoint {endpoint_name} not found, skipping')

    return {'stopped': instance_ids, 'sagemaker_deleted': endpoint_name}
`),
      timeout: cdk.Duration.seconds(60),
    });

    stopInstancesFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ec2:DescribeInstances"],
        resources: ["*"],
      })
    );
    // Stop only instances tagged auto-stop=yes, also enforced in IAM.
    stopInstancesFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ec2:StopInstances"],
        resources: [`arn:aws:ec2:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:instance/*`],
        conditions: { StringEquals: { "aws:ResourceTag/auto-stop": "yes" } },
      })
    );

    stopInstancesFn.addToRolePolicy(
      new iam.PolicyStatement({
        // Only the endpoint the handler deletes (it never deletes endpoint configs).
        actions: ["sagemaker:DescribeEndpoint", "sagemaker:DeleteEndpoint"],
        resources: [
          `arn:${cdk.Aws.PARTITION}:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:endpoint/auto-heal-object-detection`,
        ],
      })
    );

    new events.Rule(this, "StopInstancesSchedule", {
      schedule: events.Schedule.cron({ minute: "0", hour: "3" }),
      targets: [new targets.LambdaFunction(stopInstancesFn)],
    });
  }
}
