import * as cdk from "aws-cdk-lib";
import * as fs from "fs";
import * as path from "path";
import { Match, Template } from "aws-cdk-lib/assertions";
import { CosmosTransferStack, COSMOS_TRANSFER_DEFAULT_INSTANCE_TYPES } from "../lib/cosmos-transfer-stack";
import { IsaacSimStack, ISAAC_SIM_DEFAULT_INSTANCE_TYPES } from "../lib/isaac-sim-stack";
import { NetworkStack } from "../lib/network-stack";
import { SUSPENDED_PROCESSES } from "../lib/constructs/gpu-host-pool";

// Vpc.fromLookup needs a real account; the fixture answers the lookup for the
// auto-heal-vpc (2 AZs, public + private subnets) in the test account.
import { env, vpcFixture } from "./test-env";
const PUBLIC_SUBNETS = ["subnet-0aaaaaaaaaaaaaaa1", "subnet-0bbbbbbbbbbbbbbb2"];
const PRIVATE_SUBNETS = ["subnet-0ccccccccccccccc3", "subnet-0ddddddddddddddd4"];

type SimStackClass = typeof IsaacSimStack | typeof CosmosTransferStack;

function synth(cls: SimStackClass, context: Record<string, unknown> = {}): Template {
  const app = new cdk.App({ context: { ...vpcFixture, ...context } });
  return Template.fromStack(new cls(app, "Sim", { env }));
}

const cases: Array<{
  name: string;
  cls: SimStackClass;
  ctxKey: string;
  defaults: string[];
  hostName: string;
}> = [
  {
    name: "IsaacSimStack",
    cls: IsaacSimStack,
    ctxKey: "isaacSimInstanceTypes",
    defaults: ISAAC_SIM_DEFAULT_INSTANCE_TYPES,
    hostName: "isaac-sim",
  },
  {
    name: "CosmosTransferStack",
    cls: CosmosTransferStack,
    ctxKey: "cosmosTransferInstanceTypes",
    defaults: COSMOS_TRANSFER_DEFAULT_INSTANCE_TYPES,
    hostName: "cosmos-transfer",
  },
];

test("default pools match the documented priority order", () => {
  expect(ISAAC_SIM_DEFAULT_INSTANCE_TYPES).toEqual([
    "g6.4xlarge",
    "g6.8xlarge",
    "g6e.4xlarge",
    "g5.4xlarge",
    "g6e.8xlarge",
  ]);
  expect(COSMOS_TRANSFER_DEFAULT_INSTANCE_TYPES).toEqual([
    "g6e.4xlarge",
    "g6e.8xlarge",
    "g6e.2xlarge",
    "g6e.12xlarge",
  ]);
});

describe.each(cases)("$name", ({ cls, ctxKey, defaults, hostName }) => {
  const t = synth(cls);

  test("creates no VPC, internet gateway or subnet (uses the shared auto-heal VPC)", () => {
    t.resourceCountIs("AWS::EC2::VPC", 0);
    t.resourceCountIs("AWS::EC2::InternetGateway", 0);
    t.resourceCountIs("AWS::EC2::Subnet", 0);
    t.resourceCountIs("AWS::EC2::Instance", 0);
  });

  test("one 1-instance ASG over the default pool, in every public subnet", () => {
    t.resourceCountIs("AWS::AutoScaling::AutoScalingGroup", 1);
    t.hasResourceProperties("AWS::AutoScaling::AutoScalingGroup", {
      MinSize: "1",
      MaxSize: "1",
      DesiredCapacity: "1",
      CapacityRebalance: false,
      NewInstancesProtectedFromScaleIn: true,
      VPCZoneIdentifier: PUBLIC_SUBNETS,
      MixedInstancesPolicy: {
        InstancesDistribution: {
          OnDemandAllocationStrategy: "prioritized",
          OnDemandBaseCapacity: 0,
          OnDemandPercentageAboveBaseCapacity: 100,
        },
        LaunchTemplate: {
          Overrides: defaults.map((InstanceType) => ({ InstanceType })),
        },
      },
    });
    const asg = Object.values(t.findResources("AWS::AutoScaling::AutoScalingGroup"))[0];
    expect(asg.Properties.VPCZoneIdentifier.length).toBeGreaterThanOrEqual(2);
  });

  test("launch template: encrypted 500 GB gp3 root kept on termination, IMDSv2, auto-stop tag on the instance", () => {
    t.resourceCountIs("AWS::EC2::LaunchTemplate", 1);
    t.hasResourceProperties("AWS::EC2::LaunchTemplate", {
      LaunchTemplateData: Match.objectLike({
        BlockDeviceMappings: [
          {
            DeviceName: "/dev/sda1",
            Ebs: { Encrypted: true, VolumeSize: 500, VolumeType: "gp3", DeleteOnTermination: false },
          },
        ],
        MetadataOptions: Match.objectLike({ HttpTokens: "required" }),
        KeyName: { Ref: "KeyPairName" },
        NetworkInterfaces: [Match.objectLike({ AssociatePublicIpAddress: true })],
        TagSpecifications: Match.arrayWith([
          {
            ResourceType: "instance",
            Tags: Match.arrayWith([
              { Key: "auto-stop", Value: "yes" },
              { Key: "Name", Value: hostName },
            ]),
          },
        ]),
      }),
    });
  });

  test("a custom resource suspends replacement and reports the launched instance", () => {
    t.resourceCountIs("Custom::GpuHostLookup", 1);
    t.hasResourceProperties("AWS::Lambda::Function", {
      Environment: { Variables: { SUSPENDED_PROCESSES: SUSPENDED_PROCESSES.join(",") } },
    });
    expect(SUSPENDED_PROCESSES).toEqual(["HealthCheck", "ReplaceUnhealthy", "AZRebalance", "Terminate"]);
    for (const key of ["InstanceId", "InstancePublicIp", "DcvTunnelCommand", "ChosenInstanceType"]) {
      t.hasOutput(key, {});
    }
    t.hasOutput("ChosenInstanceType", {
      Value: { "Fn::GetAtt": [Match.stringLikeRegexp("HostLookup"), "InstanceType"] },
    });
  });

  test(`-c ${ctxKey}=g6e.4xlarge narrows the pool to that type`, () => {
    const o = synth(cls, { [ctxKey]: "g6e.4xlarge" });
    o.hasResourceProperties("AWS::AutoScaling::AutoScalingGroup", {
      MixedInstancesPolicy: { LaunchTemplate: { Overrides: [{ InstanceType: "g6e.4xlarge" }] } },
    });
  });

  test.each([
    ["an invalid name", "g6e.4xlarge,G6 BAD", /invalid instance type/],
    ["an empty list", " , ", /at least one instance type/],
    ["a duplicate", "g6e.4xlarge,g6e.4xlarge", /more than once/],
    ["more than 20 types", Array.from({ length: 21 }, (_, i) => `g6e.x${i}`).join(","), /maximum is 20/],
  ])(`-c ${ctxKey} with %s fails synth`, (_label, value, err) => {
    expect(() => synth(cls, { [ctxKey]: value })).toThrow(err);
  });

  test("-c simSubnetType=private uses the private subnets with no public IP", () => {
    const p = synth(cls, { simSubnetType: "private" });
    p.hasResourceProperties("AWS::AutoScaling::AutoScalingGroup", {
      VPCZoneIdentifier: PRIVATE_SUBNETS,
    });
    p.hasResourceProperties("AWS::EC2::LaunchTemplate", {
      LaunchTemplateData: Match.objectLike({
        NetworkInterfaces: [Match.objectLike({ AssociatePublicIpAddress: false })],
      }),
    });
  });

  test("an unknown simSubnetType fails synth", () => {
    expect(() => synth(cls, { simSubnetType: "isolated" })).toThrow(/simSubnetType/);
  });

  test("admin CIDR rules are unchanged (8443 + 22, whole internet refused)", () => {
    const a = synth(cls, { adminCidr: "203.0.113.7/32" });
    for (const port of [8443, 22]) {
      a.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupIngress: Match.arrayWith([
          Match.objectLike({ CidrIp: "203.0.113.7/32", FromPort: port, ToPort: port }),
        ]),
      });
    }
    expect(() => synth(cls, { adminCidr: "0.0.0.0/0" })).toThrow(/adminCidr/);
  });
});

test("the Cosmos Transfer host installs pinned tools and a verified Cosmos Transfer release", () => {
  const userData = JSON.stringify(synth(CosmosTransferStack).findResources("AWS::EC2::LaunchTemplate"));
  expect(userData).not.toMatch(/uv tool install -U|astral\.sh\/uv\/install\.sh/);
  expect(userData).toMatch(/astral\.sh\/uv\/\d+\.\d+\.\d+\/install\.sh/);
  expect(userData).toMatch(/uv tool install rust-just==\d+\.\d+\.\d+/);
  expect(userData).toMatch(/huggingface_hub\[cli\]==\d+\.\d+\.\d+/);
  expect(userData).toMatch(/git clone --depth 1 --branch v\d+\.\d+\.\d+ https:\/\/github\.com\/nvidia-cosmos\/cosmos-transfer2\.5\.git/);
  // The clone belongs to ubuntu; root's git refuses to read it (safe.directory), so the
  // commit check must run as ubuntu.
  expect(userData).toMatch(/su - ubuntu -c 'git -C \/home\/ubuntu\/cosmos-transfer2\.5 rev-parse HEAD'\)\\" = \\"[0-9a-f]{40}\\"/);
});

test("every NICE DCV bundle is checked against its SHA-256 before it is installed", () => {
  for (const cls of [IsaacSimStack, CosmosTransferStack]) {
    const userData = JSON.stringify(synth(cls).findResources("AWS::EC2::LaunchTemplate"));
    expect(userData).toMatch(/[0-9a-f]{64}  nice-dcv-2024\.0-17979-ubuntu2204-x86_64\.tgz\\" \| sha256sum -c -/);
  }
  const webrtcUserData = fs.readFileSync(path.join(__dirname, "..", "lib", "userdata", "webrtc-server-userdata.sh"), "utf8");
  expect(webrtcUserData).toMatch(/[0-9a-f]{64}  dcv\.tgz" \| sha256sum -c -/);
});

test("the Isaac Sim host builds a verified release of the ROS 2 workspaces", () => {
  const userData = JSON.stringify(synth(IsaacSimStack).findResources("AWS::EC2::LaunchTemplate"));
  expect(userData).toMatch(/git clone --depth 1 --branch [^ ]+ https:\/\/github\.com\/isaac-sim\/IsaacSim-ros_workspaces\.git/);
  expect(userData).toMatch(/su - ubuntu -c 'git -C \/home\/ubuntu\/IsaacSim-ros_workspaces rev-parse HEAD'\)\\" = \\"[0-9a-f]{40}\\"/);
});

test("the nightly auto-stop Lambda still targets instances tagged auto-stop=yes", () => {
  const t = synth(IsaacSimStack);
  t.hasResourceProperties("AWS::IAM::Policy", {
    PolicyDocument: {
      Statement: Match.arrayWith([
        Match.objectLike({
          Action: "ec2:StopInstances",
          Condition: { StringEquals: { "aws:ResourceTag/auto-stop": "yes" } },
        }),
      ]),
    },
  });
});

describe("NetworkStack public subnet discovery", () => {
  test("create mode publishes /auto-heal/network/public-subnet-ids", () => {
    const app = new cdk.App();
    const t = Template.fromStack(new NetworkStack(app, "Net", { env }));
    t.resourceCountIs("AWS::EC2::VPC", 1);
    t.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/auto-heal/network/public-subnet-ids",
    });
  });

  test("adopt mode publishes -c publicSubnetIds when given", () => {
    const app = new cdk.App({
      context: {
        vpcId: "vpc-0123456789abcdef0",
        privateSubnetIds: "subnet-p1,subnet-p2",
        availabilityZones: "us-east-1a,us-east-1b",
        publicSubnetIds: "subnet-u1,subnet-u2",
      },
    });
    const t = Template.fromStack(new NetworkStack(app, "Net", { env }));
    t.resourceCountIs("AWS::EC2::VPC", 0);
    t.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/auto-heal/network/public-subnet-ids",
      Value: "subnet-u1,subnet-u2",
    });
  });

  test("adopt mode rejects publicSubnetIds that do not match the AZ count", () => {
    const app = new cdk.App({
      context: {
        vpcId: "vpc-0123456789abcdef0",
        privateSubnetIds: "subnet-p1,subnet-p2",
        availabilityZones: "us-east-1a,us-east-1b",
        publicSubnetIds: "subnet-u1",
      },
    });
    expect(() => new NetworkStack(app, "Net", { env })).toThrow(/publicSubnetIds/);
  });
});
