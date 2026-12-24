import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import { Construct } from "constructs";
import { resolveSimNetwork } from "./network-lookup";
import { GpuHostPool, instanceTypesFromContext } from "./constructs/gpu-host-pool";

// Pinned install sources for the Cosmos Transfer host. The release tag is checked against
// its commit before anything from the checkout runs. Update the four together after testing.
const UV_VERSION = "0.13.17";
const JUST_VERSION = "1.59.0";
const HF_HUB_VERSION = "2.5.0";
const COSMOS_TRANSFER_TAG = "v1.5.4";
const COSMOS_TRANSFER_COMMIT = "45c6f0fb4c21d4bed8907a1e153326ad4b6686c0";
// SHA-256 of the NICE DCV 2024.0-17979 Ubuntu 22.04 server bundle (AWS download host).
const DCV_2024_SHA256 = "a296c2c45d0bd673693b4c3741517b997caa2d398ba055436046821640bed8d7";

/**
 * CosmosTransferStack: the optional Cosmos Transfer 2.5 GPU workstation (NICE DCV
 * desktop, Gradio UI on loopback only). It is stopped nightly by the auto-stop
 * Lambda in IsaacSimStack (instance tag auto-stop=yes).
 *
 * Network: the host runs in the SHARED auto-heal VPC owned by NetworkStack (found
 * with resolveSimNetwork: public subnets by default, -c simSubnetType=private for
 * an SSM-only host). This stack creates no VPC, subnet or internet gateway; it
 * has its own security group (no inbound rules unless -c adminCidr is passed).
 *
 * Capacity: the host comes from a GpuHostPool, a 1-instance Auto Scaling group
 * that tries COSMOS_TRANSFER_DEFAULT_INSTANCE_TYPES in order (override with
 * -c cosmosTransferInstanceTypes=a,b,c) in every AZ of the VPC. The output
 * ChosenInstanceType shows which type was launched.
 */
// Cosmos Transfer 2.5 needs the 48 GB NVIDIA L40S, so the pool is g6e only.
// g6e.2xlarge has less host RAM (64 GB) so it is not first; g6e.12xlarge
// (4 GPUs) is a costly last resort. Approx. us-east-1 On-Demand $/hr (for
// visibility only, never used in logic): g6e.4xlarge ~3.00, g6e.8xlarge ~4.53,
// g6e.2xlarge ~2.24, g6e.12xlarge ~10.49.
// Override: -c cosmosTransferInstanceTypes=a,b,c (priority order, max 20).
export const COSMOS_TRANSFER_DEFAULT_INSTANCE_TYPES = [
  "g6e.4xlarge",
  "g6e.8xlarge",
  "g6e.2xlarge",
  "g6e.12xlarge",
];

export class CosmosTransferStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // Shared auto-heal VPC (owned by NetworkStack); this stack creates no VPC,
    // subnets or internet gateway of its own.
    const { vpc, publicSubnets, subnetType } = resolveSimNetwork(this, "CosmosTransfer");

    const securityGroup = new ec2.SecurityGroup(this, "CosmosSG", {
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
    // Gradio (7860) is NEVER opened to the network: it has no login. It listens on the
    // instance's loopback only; use it from a browser INSIDE the NICE DCV desktop
    // (http://localhost:7860). DCV is the authenticated way in (ubuntu user + the password in
    // Secrets Manager), reachable from -c adminCidr or through an SSM port-forward.

    const role = new iam.Role(this, "CosmosRole", {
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

    const ubuntuPassword = new secretsmanager.Secret(this, "UbuntuPassword", {
      secretName: "auto-heal/cosmos-transfer/ubuntu-password",
      description: "Ubuntu user password for Cosmos Transfer EC2 instance",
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
      "# Install NVIDIA driver 550 + CUDA toolkit",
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
      "create-session = true",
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
      "# Set up desktop environment for DCV",
      "apt-get install -y ubuntu-desktop-minimal gdm3 python3-pip unzip git-lfs",
      "# A browser on the DCV desktop: Gradio is opened there (http://localhost:7860)",
      "apt-get install -y firefox || true",
      "nvidia-xconfig --preserve-busid --enable-all-gpus",
      "systemctl set-default graphical.target",
      "",
      "# Install VS Code",
      "wget -qO- https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor > /usr/share/keyrings/packages.microsoft.gpg",
      "echo 'deb [arch=amd64 signed-by=/usr/share/keyrings/packages.microsoft.gpg] https://packages.microsoft.com/repos/code stable main' > /etc/apt/sources.list.d/vscode.list",
      "apt-get update",
      "apt-get install -y code",
      "",
      "# Install Cosmos Transfer 2.5",
      "su - ubuntu -c 'git lfs install'",
      `su - ubuntu -c 'cd /home/ubuntu && git clone --depth 1 --branch ${COSMOS_TRANSFER_TAG} https://github.com/nvidia-cosmos/cosmos-transfer2.5.git'`,
      `[ "$(su - ubuntu -c 'git -C /home/ubuntu/cosmos-transfer2.5 rev-parse HEAD')" = "${COSMOS_TRANSFER_COMMIT}" ] || { echo "cosmos-transfer2.5 ${COSMOS_TRANSFER_TAG} is not commit ${COSMOS_TRANSFER_COMMIT}; stopping" >&2; exit 1; }`,
      "su - ubuntu -c 'cd /home/ubuntu/cosmos-transfer2.5 && git lfs pull'",
      `su - ubuntu -c 'curl -LsSf https://astral.sh/uv/${UV_VERSION}/install.sh | sh'`,
      `su - ubuntu -c 'source /home/ubuntu/.local/bin/env && uv tool install rust-just==${JUST_VERSION}'`,
      `su - ubuntu -c 'source /home/ubuntu/.local/bin/env && uv tool install "huggingface_hub[cli]==${HF_HUB_VERSION}"'`,
      "su - ubuntu -c 'source /home/ubuntu/.local/bin/env && cd /home/ubuntu/cosmos-transfer2.5 && uv python pin 3.10 && just install'",
      "su - ubuntu -c 'source /home/ubuntu/.local/bin/env && cd /home/ubuntu/cosmos-transfer2.5 && uv pip install torch==2.7.0+cu128 torchvision==0.22.0+cu128 --index-url https://download.pytorch.org/whl/cu128 --reinstall && uv pip install flash-attn==2.7.3+cu128.torch27 transformer-engine==2.2+cu128.torch27 natten==0.21.0+cu128.torch27 --index-url https://nvidia-cosmos.github.io/cosmos-dependencies/v1.2.0/cu128_torch27/simple --reinstall --no-deps'",
      "",
      "# Environment variables",
      "echo 'export UV_CACHE_DIR=~/.cache/uv' >> /home/ubuntu/.bashrc",
      "echo 'export COSMOS_EXPERIMENTAL_CHECKPOINTS=1' >> /home/ubuntu/.bashrc",
      "echo 'source /home/ubuntu/.local/bin/env' >> /home/ubuntu/.bashrc",
      "",
      "# Create Gradio launch script",
      "cat > /home/ubuntu/cosmos-transfer2.5/start_gradio.sh << 'SCRIPT'",
      "#!/bin/bash",
      "cd ~/cosmos-transfer2.5",
      "export PATH=$PWD/.venv/bin:$PATH",
      "export UV_CACHE_DIR=~/.cache/uv",
      "export COSMOS_EXPERIMENTAL_CHECKPOINTS=1",
      "export MODEL_NAME=multicontrol",
      "export NUM_GPUS=1",
      "export DISABLE_GUARDRAILS=true",
      "export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True",
      "# Gradio has no login: listen on loopback only (reach it via the SSM port-forward).",
      "export GRADIO_SERVER_NAME=127.0.0.1",
      ".venv/bin/python cosmos_transfer2/gradio/gradio_bootstrapper.py",
      "SCRIPT",
      "chmod +x /home/ubuntu/cosmos-transfer2.5/start_gradio.sh",
      "chown ubuntu:ubuntu /home/ubuntu/cosmos-transfer2.5/start_gradio.sh",
      "",
      "# Set password for ubuntu user",
      "# Tracing off: with set -x the password would be written to the cloud-init log.",
      "set +x",
      `UBUNTU_PASSWORD=$(aws secretsmanager get-secret-value --secret-id ${ubuntuPassword.secretName} --region ${cdk.Aws.REGION} --query SecretString --output text)`,
      "echo \"ubuntu:$UBUNTU_PASSWORD\" | chpasswd",
      "unset UBUNTU_PASSWORD",
      "set -x",
      "",
      "# Install and configure Mountpoint for S3",
      "wget -q https://s3.amazonaws.com/mountpoint-s3-release/latest/x86_64/mount-s3.deb",
      "apt-get install -y ./mount-s3.deb",
      "rm mount-s3.deb",
      `mkdir -p /home/ubuntu/s3-shared`,
      `echo "mount-s3 auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION} /home/ubuntu/s3-shared --allow-other --allow-overwrite --uid 1000 --gid 1000" >> /etc/rc.local`,
      "chmod +x /etc/rc.local",
      `mount-s3 auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION} /home/ubuntu/s3-shared --allow-other --allow-overwrite --uid 1000 --gid 1000 || true`,
      "",
      "# Reboot to load NVIDIA driver",
      "reboot"
    );

    // Capacity pool: a 1-instance Auto Scaling group that tries these types in
    // order, in every AZ of the shared VPC, instead of one type in one AZ.
    const instanceTypes = instanceTypesFromContext(this, "cosmosTransferInstanceTypes", COSMOS_TRANSFER_DEFAULT_INSTANCE_TYPES);
    const host = new GpuHostPool(this, "CosmosHost", {
      vpc,
      subnets: publicSubnets,
      securityGroup,
      role,
      machineImage: ami,
      userData,
      instanceTypes,
      rootVolumeGiB: 500,
      keyPairName: cdk.Fn.ref("KeyPairName"),
      hostName: "cosmos-transfer",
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

    new cdk.CfnOutput(this, "GradioAccess", {
      value:
        "Sign in to the DCV desktop, open a terminal, run ~/cosmos-transfer2.5/start_gradio.sh, " +
        "then open http://localhost:7860 in Firefox on that desktop. Gradio is not reachable from the internet.",
      description: "How to use the (login-less) Gradio UI safely",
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
  }
}
