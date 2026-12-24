import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { Construct } from "constructs";
import { NetworkStack } from "./network-stack";

/**
 * Resolve the auto-heal VPC + shared agentcore SG for a consumer stack with NO
 * hardcoded account/region/VPC/subnet/SG ids.
 *
 * The VPC is discovered by the Name tag that NetworkStack sets
 * ("auto-heal-vpc") via `ec2.Vpc.fromLookup`, so whatever NetworkStack created
 * in the TARGET account/region is used — including its real private subnets and
 * AZs (resolved at synth time, cached in cdk.context.json).
 *
 * Overrides (optional): `-c autoHealVpcName=<name>` to look up a differently-named
 * auto-heal VPC. There is intentionally NO way to pass a raw VPC/subnet/SG id — a
 * clean deploy always discovers the NetworkStack VPC, in every account/region.
 *
 * Requires NetworkStack to be deployed first (fromLookup fails synth otherwise
 * with a clear "no VPC found" error — which is the correct signal to deploy
 * `-c stack=network` before the VPC consumers).
 */
export interface AutoHealNetwork {
  vpc: ec2.IVpc;
  privateSubnets: ec2.ISubnet[];
  securityGroup: ec2.ISecurityGroup;
}

export function resolveAutoHealNetwork(scope: Construct, idPrefix: string): AutoHealNetwork {
  // Discover the NetworkStack VPC by its Name tag. One mechanism, every
  // environment — no hardcoded ids and no fallback to a specific VPC. The tag is
  // overridable ONLY to point at a differently-named auto-heal VPC (legitimate
  // config), not to smuggle in literal ids.
  const vpcName =
    (scope.node.tryGetContext("autoHealVpcName") as string) || NetworkStack.VPC_NAME;

  const vpc = ec2.Vpc.fromLookup(scope, `${idPrefix}Vpc`, {
    tags: { Name: vpcName },
  });

  const privateSubnets = vpc.privateSubnets.length
    ? vpc.privateSubnets
    : vpc.selectSubnets({ subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS }).subnets;

  // Discover the shared SG by its well-known name (NetworkStack creates it).
  const securityGroup = ec2.SecurityGroup.fromLookupByName(
    scope,
    `${idPrefix}Sg`,
    "auto-heal-agentcore-sg",
    vpc
  );

  return { vpc, privateSubnets, securityGroup };
}

/**
 * Network for the simulation GPU hosts (IsaacSimStack, CosmosTransferStack).
 *
 * The hosts run in the SAME auto-heal VPC as the rest of the solution, so an
 * install creates one VPC in total. They get their own security groups; only the
 * VPC and subnets are shared.
 *
 *   -c simSubnetType=public   (default) the VPC's public subnets: each host gets a
 *                             public IP, so -c adminCidr can reach DCV/SSH directly.
 *   -c simSubnetType=private  the VPC's private-with-egress subnets: no public IP,
 *                             reached only through SSM; outbound internet via NAT.
 *
 * Every subnet of the chosen type is returned (one per AZ), so the hosts' Auto
 * Scaling groups can fall back to another AZ on InsufficientInstanceCapacity.
 *
 * VPC discovery is the same Name-tag lookup as resolveAutoHealNetwork
 * (`-c autoHealVpcName` honoured). When NetworkStack ADOPTED a VPC
 * (`-c vpcId=...`, which deploy.sh passes to every stack), that VPC carries no
 * auto-heal Name tag, so it is looked up by that id instead.
 */
export type SimSubnetType = "public" | "private";

export interface SimNetwork {
  vpc: ec2.IVpc;
  /** Subnets the sim host may launch in (public by default; private with simSubnetType=private). */
  publicSubnets: ec2.ISubnet[];
  subnetType: SimSubnetType;
}

export function resolveSimNetwork(scope: Construct, idPrefix: string): SimNetwork {
  const rawType = ((scope.node.tryGetContext("simSubnetType") as string | undefined) || "public")
    .trim()
    .toLowerCase();
  if (rawType !== "public" && rawType !== "private") {
    throw new Error(`simSubnetType must be "public" or "private" (got "${rawType}").`);
  }
  const subnetType = rawType as SimSubnetType;

  const adoptedVpcId = scope.node.tryGetContext("vpcId") as string | undefined;
  const vpcName =
    (scope.node.tryGetContext("autoHealVpcName") as string) || NetworkStack.VPC_NAME;
  const vpc = ec2.Vpc.fromLookup(
    scope,
    `${idPrefix}Vpc`,
    adoptedVpcId ? { vpcId: adoptedVpcId.trim() } : { tags: { Name: vpcName } }
  );

  if (subnetType === "private") {
    const privateSubnets = vpc.privateSubnets;
    if (!privateSubnets.length) {
      throw new Error(
        "The auto-heal VPC has no private subnets with egress; use -c simSubnetType=public."
      );
    }
    return { vpc, publicSubnets: privateSubnets, subnetType };
  }

  const publicSubnets = vpc.publicSubnets;
  if (!publicSubnets.length) {
    throw new Error(
      "The auto-heal VPC has no public subnets; pass -c publicSubnetIds=... to NetworkStack " +
        "or use -c simSubnetType=private."
    );
  }
  return { vpc, publicSubnets, subnetType };
}
