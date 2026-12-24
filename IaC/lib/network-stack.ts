import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";

/**
 * NetworkStack — the one place that OWNS the auto-heal VPC.
 *
 * Goal: a clean `cdk deploy` into ANY account/region stands up its own network
 * with NO hardcoded account/region/VPC/subnet/SG ids anywhere. Every stack that
 * needs a VPC (AgenticStack's AgentCore runtime, the training verifier Lambda,
 * the detect Lambda, the SageMaker MLOps jobs) discovers THIS VPC instead of
 * carrying literal ids.
 *
 * What it creates:
 *   - A VPC across 2 AZs with public + private-with-egress (NAT) subnets. The
 *     private subnets give the AgentCore runtime / Lambdas outbound internet via
 *     NAT (needed to reach Bedrock and SageMaker; the knowledge base is reached
 *     through its AOSS VPC endpoint) while staying
 *     unreachable from the internet.
 *   - A shared security group (`auto-heal-agentcore-sg`) for the AgentCore runtime
 *     and the VPC Lambdas. Self-referencing ingress so same-SG members can talk;
 *     all egress open (NAT).
 *
 * How consumers discover it (two mechanisms, both id-free):
 *   1. A well-known Name tag ("auto-heal-vpc") so `ec2.Vpc.fromLookup({ tags })`
 *      resolves the real VPC + subnets + AZs at synth time in whatever
 *      account/region is targeted.
 *   2. SSM parameters under /auto-heal/network/* (vpc-id, private-subnet-ids,
 *      public-subnet-ids, agentcore-sg-id) for any runtime/code path that prefers
 *      a parameter read.
 *
 * The simulation hosts (IsaacSimStack, CosmosTransferStack) also run in this VPC,
 * in its public subnets by default (see resolveSimNetwork), so a full install has
 * exactly one VPC.
 *
 * Deploy FIRST (before agentic/training/detect/sagemaker-mlops):
 *   npx cdk deploy -c stack=network -c region=<REGION> -c account=<ACCOUNT_ID>
 */
export class NetworkStack extends cdk.Stack {
  public readonly vpc: ec2.IVpc;
  public readonly agentCoreSg: ec2.ISecurityGroup;

  /** Well-known Name tag used by consumers' Vpc.fromLookup. */
  public static readonly VPC_NAME = "auto-heal-vpc";

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // VPC: ADOPT a caller-supplied VPC when ids are passed, else CREATE one.
    //
    //   -c vpcId=vpc-xxxx                      → adopt existing VPC
    //   -c privateSubnetIds=subnet-a,subnet-b  → (with vpcId) its private subnets
    //   -c availabilityZones=euc1-az1,euc1-az2 → (with vpcId) the subnets' AZs
    //   -c publicSubnetIds=subnet-c,subnet-d   → (optional, with vpcId) its public
    //                                            subnets, same AZ order; used by the
    //                                            sim hosts unless -c simSubnetType=private
    //
    // When no vpcId is passed, a VPC is created from scratch (2 AZs, public +
    // private-with-egress). Either way this stack publishes the SAME Name tag and
    // SSM discovery params, so every consumer discovers the network identically
    // and nothing downstream needs to know whether the VPC was adopted or created.
    const vpcId = this.node.tryGetContext("vpcId") as string | undefined;

    if (vpcId) {
      const privateSubnetIdsCtx = this.node.tryGetContext("privateSubnetIds") as
        | string
        | undefined;
      const azsCtx = this.node.tryGetContext("availabilityZones") as string | undefined;
      if (!privateSubnetIdsCtx || !azsCtx) {
        throw new Error(
          "When -c vpcId is passed you MUST also pass -c privateSubnetIds=<id,id> and " +
            "-c availabilityZones=<az,az> (same order) so the adopted VPC's private " +
            "subnets are known. Refusing to guess subnets for a passed-in VPC."
        );
      }
      const privateSubnetIds = privateSubnetIdsCtx.split(",").map((s) => s.trim());
      const availabilityZones = azsCtx.split(",").map((s) => s.trim());
      if (privateSubnetIds.length !== availabilityZones.length) {
        throw new Error(
          "privateSubnetIds and availabilityZones must have the same count and order."
        );
      }
      const publicSubnetIdsCtx = this.node.tryGetContext("publicSubnetIds") as
        | string
        | undefined;
      const publicSubnetIds = publicSubnetIdsCtx
        ? publicSubnetIdsCtx.split(",").map((s) => s.trim()).filter(Boolean)
        : [];
      if (publicSubnetIds.length && publicSubnetIds.length !== availabilityZones.length) {
        throw new Error(
          "publicSubnetIds and availabilityZones must have the same count and order."
        );
      }
      const adopted = ec2.Vpc.fromVpcAttributes(this, "AdoptedVpc", {
        vpcId,
        availabilityZones,
        privateSubnetIds,
        ...(publicSubnetIds.length ? { publicSubnetIds } : {}),
      });
      this.vpc = adopted;

      // A shared SG is still OURS to create (named for discovery) inside the
      // adopted VPC — it is auto-heal's security boundary, not the caller's.
      const sg = new ec2.SecurityGroup(this, "AgentCoreSg", {
        vpc: adopted,
        securityGroupName: "auto-heal-agentcore-sg",
        description: "Shared SG for the AgentCore runtime and auto-heal VPC Lambdas",
        allowAllOutbound: true,
      });
      sg.addIngressRule(sg, ec2.Port.allTraffic(), "self: allow intra-SG traffic");
      this.agentCoreSg = sg;

      this.publishDiscovery(privateSubnetIds, publicSubnetIds);
      return;
    }

    const createdVpc = new ec2.Vpc(this, "AutoHealVpc", {
      vpcName: NetworkStack.VPC_NAME,
      maxAzs: 2,
      natGateways: 1,
      ipAddresses: ec2.IpAddresses.cidr("10.0.0.0/16"),
      subnetConfiguration: [
        {
          name: "public",
          subnetType: ec2.SubnetType.PUBLIC,
          cidrMask: 24,
        },
        {
          name: "private",
          subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
          cidrMask: 24,
        },
      ],
    });
    this.vpc = createdVpc;
    // Explicit Name tag so Vpc.fromLookup({ tags: { Name: VPC_NAME } }) resolves it.
    cdk.Tags.of(createdVpc).add("Name", NetworkStack.VPC_NAME);

    const createdSg = new ec2.SecurityGroup(this, "AgentCoreSg", {
      vpc: createdVpc,
      securityGroupName: "auto-heal-agentcore-sg",
      description: "Shared SG for the AgentCore runtime and auto-heal VPC Lambdas",
      allowAllOutbound: true,
    });
    // Allow same-SG members to reach each other (e.g. runtime ↔ in-VPC services).
    createdSg.addIngressRule(
      createdSg,
      ec2.Port.allTraffic(),
      "self: allow intra-SG traffic"
    );
    this.agentCoreSg = createdSg;

    this.publishDiscovery(
      createdVpc.privateSubnets.map((s) => s.subnetId),
      createdVpc.publicSubnets.map((s) => s.subnetId)
    );
  }

  /** Publish the id-free discovery params + outputs (same for adopt or create). */
  private publishDiscovery(privateSubnetIds: string[], publicSubnetIds: string[]) {
    new ssm.StringParameter(this, "VpcIdParam", {
      parameterName: "/auto-heal/network/vpc-id",
      stringValue: this.vpc.vpcId,
      description: "auto-heal VPC id (owned by NetworkStack)",
    });

    new ssm.StringParameter(this, "PrivateSubnetIdsParam", {
      parameterName: "/auto-heal/network/private-subnet-ids",
      stringValue: cdk.Fn.join(",", privateSubnetIds),
      description: "Comma-separated private subnet ids for VPC-mode consumers",
    });

    // Only published when there are public subnets (an adopted VPC without
    // -c publicSubnetIds has none known); SSM rejects an empty string value.
    if (publicSubnetIds.length) {
      new ssm.StringParameter(this, "PublicSubnetIdsParam", {
        parameterName: "/auto-heal/network/public-subnet-ids",
        stringValue: cdk.Fn.join(",", publicSubnetIds),
        description: "Comma-separated public subnet ids (used by the sim GPU hosts)",
      });
    }

    new ssm.StringParameter(this, "AgentCoreSgParam", {
      parameterName: "/auto-heal/network/agentcore-sg-id",
      stringValue: this.agentCoreSg.securityGroupId,
      description: "Shared agentcore/Lambda security group id",
    });

    new cdk.CfnOutput(this, "VpcId", { value: this.vpc.vpcId });
    new cdk.CfnOutput(this, "PrivateSubnetIds", {
      value: cdk.Fn.join(",", privateSubnetIds),
    });
    if (publicSubnetIds.length) {
      new cdk.CfnOutput(this, "PublicSubnetIds", {
        value: cdk.Fn.join(",", publicSubnetIds),
      });
    }
    new cdk.CfnOutput(this, "AgentCoreSgId", { value: this.agentCoreSg.securityGroupId });
  }
}
