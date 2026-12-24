// Environment for the offline CDK tests. The default account is the AWS documentation
// example account; set AUTOHEAL_TEST_ACCOUNT to synthesize for another one.
const TEST_ACCOUNT = process.env.AUTOHEAL_TEST_ACCOUNT ?? "111122223333";

export const env = { account: TEST_ACCOUNT, region: "us-east-1" };

const SUBNETS = {
  Public: [["subnet-0aaaaaaaaaaaaaaa1", "10.0.0.0/24", "us-east-1a"], ["subnet-0bbbbbbbbbbbbbbb2", "10.0.1.0/24", "us-east-1b"]],
  Private: [["subnet-0ccccccccccccccc3", "10.0.2.0/24", "us-east-1a"], ["subnet-0ddddddddddddddd4", "10.0.3.0/24", "us-east-1b"]],
};

/**
 * Context that answers Vpc.fromLookup for the auto-heal-vpc (2 AZs, public and private
 * subnets) in `env`, so the stacks synthesize without AWS credentials.
 */
export const vpcFixture = {
  [`vpc-provider:account=${env.account}:filter.tag:Name=auto-heal-vpc:region=${env.region}:returnAsymmetricSubnets=true`]: {
    vpcId: "vpc-0a1b2c3d4e5f60718",
    vpcCidrBlock: "10.0.0.0/16",
    ownerAccountId: env.account,
    availabilityZones: [],
    subnetGroups: Object.entries(SUBNETS).map(([type, subnets]) => ({
      name: type.toLowerCase(),
      type,
      subnets: subnets.map(([subnetId, cidr, availabilityZone]) => ({
        subnetId, cidr, availabilityZone, routeTableId: subnetId.replace("subnet-", "rtb-"),
      })),
    })),
  },
};
