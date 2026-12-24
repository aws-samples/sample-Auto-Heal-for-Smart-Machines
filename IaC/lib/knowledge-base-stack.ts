import * as cdk from "aws-cdk-lib";
import * as aoss from "aws-cdk-lib/aws-opensearchserverless";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { resolveAutoHealNetwork } from "./network-lookup";

/**
 * KnowledgeBaseStack: OpenSearch Serverless (AOSS) vector knowledge base for the
 * Cosmos 3 supervised planner, plus the SSM parameters the agent uses for endpoint
 * discovery (so no endpoint is hardcoded in application source).
 *
 * Holds two kinds of documents, retrieved via k-NN over Titan Text Embeddings v2:
 *   - Robot facts distilled from the M3Pro URDF (joint limits, link lengths,
 *     grasp envelope, calibration).
 *   - Past learnings written back at runtime by the agent when a step fails
 *     (e.g. "pick at ~280mm clamped and missed → approach before picking").
 *
 * Network model: the collection is private. It is reachable only through an
 * OpenSearch Serverless interface VPC endpoint in the auto-heal VPC (the AgentCore
 * runtime runs there in VPC mode), and a data access policy limits use to the
 * AgentCore execution role and an optional -c kbAdminRoleArn. -c kbPublicAccess=true
 * opts in to the public TLS endpoint as well.
 *
 * The AgentCore execution role is created by AgenticStack with the fixed name
 * `auto-heal-agentcore-execution`. We reference it by its well-known ARN to avoid a
 * cross-stack circular dependency (AgenticStack does not depend on this stack).
 *
 * Deploy (after NetworkStack): npx cdk deploy -c stack=knowledge-base -c region=us-east-2 -c account=<ACCOUNT_ID>
 */
export class KnowledgeBaseStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    const collectionName = "auto-heal-robot-kb";

    // The AgentCore runtime execution role (created in AgenticStack, region-qualified name).
    const agentCoreRoleArn = `arn:aws:iam::${cdk.Aws.ACCOUNT_ID}:role/auto-heal-agentcore-execution-${cdk.Aws.REGION}`;

    // Principals allowed to use the collection: the AgentCore role, plus an optional
    // admin role (-c kbAdminRoleArn=<role ARN>) for seeding or inspecting the index by
    // hand. The account root is not listed, so other principals in the account get no
    // data access.
    const kbAdminRoleArn = (this.node.tryGetContext("kbAdminRoleArn") as string | undefined)?.trim();
    if (kbAdminRoleArn && !/^arn:aws[a-z-]*:iam::\d{12}:role\/.+$/.test(kbAdminRoleArn)) {
      throw new Error(`-c kbAdminRoleArn must be an IAM role ARN (got '${kbAdminRoleArn}')`);
    }
    const dataAccessPrincipals = [agentCoreRoleArn, ...(kbAdminRoleArn ? [kbAdminRoleArn] : [])];

    // --- Encryption policy (required before the collection is created) ---
    // Uses an AWS-owned key managed by AOSS.
    const encryptionPolicy = new aoss.CfnSecurityPolicy(this, "KbEncryptionPolicy", {
      name: "auto-heal-kb-encryption",
      type: "encryption",
      policy: JSON.stringify({
        Rules: [
          {
            ResourceType: "collection",
            Resource: [`collection/${collectionName}`],
          },
        ],
        AWSOwnedKey: true,
      }),
    });

    // --- Network policy: private by default ---
    // The collection endpoint is reachable only through an OpenSearch Serverless
    // interface VPC endpoint in the auto-heal VPC, where the AgentCore runtime runs.
    // AOSS adds a private hosted zone, so the collection URL is unchanged and resolves
    // to the endpoint inside the VPC. The dashboard is never exposed.
    // -c kbPublicAccess=true additionally allows the public (TLS) endpoint, for example
    // to seed the index from outside the VPC; the data access policy still applies.
    const kbPublicAccess = String(this.node.tryGetContext("kbPublicAccess")) === "true";
    const net = resolveAutoHealNetwork(this, "Kb");
    const endpointSg = new ec2.SecurityGroup(this, "KbEndpointSg", {
      vpc: net.vpc,
      description: "OpenSearch Serverless VPC endpoint: HTTPS from the AgentCore runtime",
      allowAllOutbound: false,
    });
    endpointSg.addIngressRule(net.securityGroup, ec2.Port.tcp(443), "AgentCore runtime to AOSS");
    const vpcEndpoint = new aoss.CfnVpcEndpoint(this, "KbVpcEndpoint", {
      name: "auto-heal-kb-vpce",
      vpcId: net.vpc.vpcId,
      subnetIds: net.privateSubnets.map((s) => s.subnetId),
      securityGroupIds: [endpointSg.securityGroupId],
    });

    const networkPolicy = new aoss.CfnSecurityPolicy(this, "KbNetworkPolicy", {
      name: "auto-heal-kb-network",
      type: "network",
      policy: JSON.stringify([
        {
          Rules: [{ ResourceType: "collection", Resource: [`collection/${collectionName}`] }],
          AllowFromPublic: false,
          SourceVPCEs: [vpcEndpoint.attrId],
        },
        ...(kbPublicAccess
          ? [
              {
                Rules: [{ ResourceType: "collection", Resource: [`collection/${collectionName}`] }],
                AllowFromPublic: true,
              },
            ]
          : []),
      ]),
    });
    networkPolicy.addResourceDependency(vpcEndpoint);
    if (kbPublicAccess) {
      cdk.Annotations.of(this).addWarningV2(
        "auto-heal:kbPublicAccess",
        "kbPublicAccess=true: the knowledge base collection endpoint is reachable from the internet " +
          "(the data access policy still limits who can use it)."
      );
    }

    // --- Vector search collection ---
    //
    // COST KNOB: OpenSearch Serverless bills in OCUs (~$0.24/OCU-hour). By default a
    // collection is created with STANDBY REPLICAS ENABLED (multi-AZ redundancy),
    // which has a 4-OCU floor (2 indexing + 2 search) ≈ $700/month even when idle.
    // Setting standby replicas DISABLED (the "dev/test" option) halves the floor to
    // 2 OCUs ≈ $350/month, at the price of no standby capacity / lower availability
    // — fine for a demo or non-production backend.
    //
    //   -c kbStandbyReplicas=DISABLED   → dev/test (≈ half the standing cost)
    //   -c kbStandbyReplicas=ENABLED    → explicit redundancy
    //   (flag omitted)                  → property NOT emitted, so existing
    //                                     collections are unchanged
    //
    // The property is emitted ONLY when the flag is passed, on purpose: StandbyReplicas
    // is IMMUTABLE after creation, so adding it (even as "ENABLED") to the template of
    // an already-deployed collection would be a replacement-class change. Leaving it
    // unset keeps existing regions' templates byte-identical. It therefore only takes
    // effect when the collection is first created (a clean deploy of a new region); to
    // change it for an existing collection you must delete and recreate the collection
    // (which also discards the indexed knowledge — re-seed afterwards).
    const kbStandbyReplicasCtx = this.node.tryGetContext("kbStandbyReplicas") as
      | string
      | undefined;
    if (
      kbStandbyReplicasCtx !== undefined &&
      !["ENABLED", "DISABLED"].includes(kbStandbyReplicasCtx)
    ) {
      throw new Error(
        `-c kbStandbyReplicas must be ENABLED or DISABLED (got '${kbStandbyReplicasCtx}')`
      );
    }

    const collection = new aoss.CfnCollection(this, "KbCollection", {
      name: collectionName,
      type: "VECTORSEARCH",
      description: "auto-heal robot knowledge base: URDF facts + runtime learnings",
      ...(kbStandbyReplicasCtx ? { standbyReplicas: kbStandbyReplicasCtx } : {}),
    });
    collection.addDependency(encryptionPolicy);
    collection.addDependency(networkPolicy);

    // --- Data access policy: grant the AgentCore role (and the optional admin role)
    // full index + document permissions on the collection and its indexes. ---
    const dataAccessPolicy = new aoss.CfnAccessPolicy(this, "KbDataAccessPolicy", {
      name: "auto-heal-kb-access",
      type: "data",
      policy: JSON.stringify([
        {
          Rules: [
            {
              ResourceType: "collection",
              Resource: [`collection/${collectionName}`],
              Permission: [
                "aoss:CreateCollectionItems",
                "aoss:DeleteCollectionItems",
                "aoss:UpdateCollectionItems",
                "aoss:DescribeCollectionItems",
              ],
            },
            {
              ResourceType: "index",
              Resource: [`index/${collectionName}/*`],
              Permission: [
                "aoss:CreateIndex",
                "aoss:DeleteIndex",
                "aoss:UpdateIndex",
                "aoss:DescribeIndex",
                "aoss:ReadDocument",
                "aoss:WriteDocument",
              ],
            },
          ],
          Principal: dataAccessPrincipals,
        },
      ]),
    });
    dataAccessPolicy.addDependency(collection);

    // --- SSM Parameter Store: endpoint discovery ---
    // The agent resolves endpoints from SSM rather than hardcoded values or
    // redeployed env vars, matching the project convention for coturn/cosmos3 IPs.
    // If the collection is ever recreated, the agent picks up the new endpoint
    // without a container rebuild.
    const endpointParam = new ssm.StringParameter(this, "KbEndpointParam", {
      parameterName: "/auto-heal/kb/aoss-endpoint",
      stringValue: collection.attrCollectionEndpoint,
      description: "OpenSearch Serverless collection endpoint for the robot knowledge base",
      tier: ssm.ParameterTier.STANDARD,
    });
    endpointParam.node.addDependency(collection);

    new ssm.StringParameter(this, "KbIndexParam", {
      parameterName: "/auto-heal/kb/index-name",
      stringValue: "robot-knowledge",
      description: "Vector index name inside the robot knowledge base collection",
      tier: ssm.ParameterTier.STANDARD,
    });

    // --- Agent endpoint discovery parameters ---
    // The agent (app.py) resolves these at runtime instead of embedding literals in
    // source. Values are overridable at deploy time via CDK context, and can also be
    // updated in place (aws ssm put-parameter) without rebuilding the container —
    // e.g. if the CloudFront domain changes.
    //
    // NOTE: Cosmos 3 inference moved to the SageMaker endpoint `cosmos3-nano-realtime`.
    // The endpoint NAME is now published to `/auto-heal/cosmos3/endpoint-name` by
    // Cosmos3SageMakerStack (not here). The old `/auto-heal/cosmos3/vllm-url` parameter
    // is retired along with the EC2 vLLM server.
    //
    // NOTE: /auto-heal/viewer/frame-base64-url (the camera-frame URL the agent reads
    // for detect_objects) is published by ViewerStack from its OWN CloudFront domain
    // — so it is always region-correct. It used to be hardcoded here to the us-east-2
    // distribution, which broke the agent in other regions (it fetched frames from
    // us-east-2 where the robot wasn't streaming). Do not re-add it here.

    // --- IAM: allow the AgentCore role to call the AOSS data plane + Titan embeddings.
    // Standalone managed policy with a well-known name. It is NOT attached here:
    // AgenticStack (which creates the role) attaches it by name. Attaching it from
    // this stack required the role to already exist, which broke a clean deploy
    // (KB deploys BEFORE Agentic: "role auto-heal-agentcore-execution-<region>
    // cannot be found"). ---
    new iam.ManagedPolicy(this, "KbAgentCoreAccessPolicy", {
      managedPolicyName: `auto-heal-kb-agentcore-access-${cdk.Aws.REGION}`,
      statements: [
        new iam.PolicyStatement({
          sid: "AossDataPlane",
          actions: ["aoss:APIAccessAll"],
          // Only this knowledge-base collection; the data access policy above is the
          // second control on its indexes and documents.
          resources: [collection.attrArn],
        }),
        new iam.PolicyStatement({
          sid: "TitanEmbeddings",
          actions: ["bedrock:InvokeModel"],
          resources: [
            `arn:aws:bedrock:${cdk.Aws.REGION}::foundation-model/amazon.titan-embed-text-v2:0`,
          ],
        }),
        new iam.PolicyStatement({
          sid: "EndpointDiscoveryFromSsm",
          actions: ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"],
          resources: [
            `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/*`,
          ],
        }),
      ],
    });

    // --- Outputs ---
    new cdk.CfnOutput(this, "CollectionEndpoint", {
      value: collection.attrCollectionEndpoint,
      description:
        "AOSS collection endpoint. Set as AOSS_ENDPOINT env var on the AgentCore runtime.",
    });

    new cdk.CfnOutput(this, "CollectionArn", {
      value: collection.attrArn,
      description: "AOSS collection ARN",
    });

    new cdk.CfnOutput(this, "CollectionName", {
      value: collectionName,
      description: "AOSS collection name (index: robot-knowledge)",
    });
  }
}
