#!/usr/bin/env node
import "source-map-support/register";
import * as cdk from "aws-cdk-lib";
import * as os from "os";
import { applyProjectTags } from "../lib/project-tags";
import { IsaacSimStack } from "../lib/isaac-sim-stack";
import { NetworkStack } from "../lib/network-stack";
import { CosmosTransferStack } from "../lib/cosmos-transfer-stack";
import { WebrtcStack } from "../lib/webrtc-stack";
import { SharedStorageStack } from "../lib/shared-storage-stack";
import { IotRuleStack } from "../lib/iot-rule-stack";
import { GreengrassStack } from "../lib/greengrass-stack";
import { KvsStack } from "../lib/kvs-stack";
import { DetectStack } from "../lib/detect-stack";
import { ViewerStack } from "../lib/viewer-stack";
import { AgenticStack } from "../lib/agentic-stack";
import { KnowledgeBaseStack } from "../lib/knowledge-base-stack";
import { TrainingStack } from "../lib/training-stack";
import { SageMakerMlopsStack } from "../lib/sagemaker-mlops-stack";
import { ObservabilityStack, observabilityPropsFromContext } from "../lib/observability-stack";
import { Cosmos3SageMakerStack } from "../lib/cosmos3-sagemaker-stack";
import { StatusBusStack } from "../lib/status-bus-stack";
import { EdgeFullDeployStage } from "../lib/edge-full-deploy-stage";
import { DeploymentIamStack } from "../lib/deployment-iam-stack";

const app = new cdk.App();

// Permissions boundary for every IAM role the stacks create:
//   -c permissionsBoundary=auto-heal-permissions-boundary   (deploy.sh --permissions-boundary)
// The policy is created by DeploymentIamStack (scripts/setup-deployment-iam.sh).
const permissionsBoundary = app.node.tryGetContext("permissionsBoundary") as string | undefined;
if (permissionsBoundary) {
  app.node.setContext(cdk.PERMISSIONS_BOUNDARY_CONTEXT_KEY, { name: permissionsBoundary });
}

const region = app.node.tryGetContext("region") || process.env.CDK_DEFAULT_REGION || "us-east-1";
const account = app.node.tryGetContext("account") || process.env.CDK_DEFAULT_ACCOUNT;
const stack = app.node.tryGetContext("stack") || "all";

// One-time account setup by an administrator (not part of "all"): the permissions
// boundary, the CloudFormation execution policy and the deployer policy. Deployed with
// plain CloudFormation by scripts/setup-deployment-iam.sh; see docs/iam/README.md.
if (stack === "deployment-iam") {
  new DeploymentIamStack(app, "AutoHealDeploymentIam", { env: { region, account } });
}

const env = { region, account };

// Tag EVERY resource in the app (all stacks, including any added later) with the
// project tag and auto-delete=no. Applying at the App level means tags propagate
// to every taggable resource in every stack without relying on a per-stack call,
// so a newly-added stack can never miss them. The CloudFormation execution policy
// requires the project tag on creates (lib/project-tags.ts).
applyProjectTags(app);

// Retained as a no-op alias so existing per-stack `tags(...)` calls below keep
// working; the authoritative tagging is the App-level call above.
const tags = (_s: cdk.Stack) => {
  /* tags applied app-wide above */
};

// --- Edge full deploy: ONE orchestrator for the complete robot cloud backend ---
//
//   npx cdk deploy "EdgeFullDeploy/*" -c stack=fulldeploy \
//     -c region=<REGION> -c account=<ACCOUNT_ID> [--require-approval never]
//
// Deploys EVERY edge stack (network, storage, kvs, greengrass, iot, statusbus, kb,
// viewer, webrtc, detect, agentic, cosmos3-sagemaker, training, observability) in
// dependency order, in the given account/region. VPC is created by NetworkStack
// unless you pass an existing one:
//
//   -c vpcId=vpc-xxxx -c privateSubnetIds=subnet-a,subnet-b \
//     -c availabilityZones=<az-a>,<az-b>
//
// account/region/VPC flow through to every stack via the stage env + context — no
// hardcoded ids. Cosmos3SageMakerStack needs the NIM image in the region's ECR and
// the auto-heal/ngc-api-key secret first (see README). Sim/MLOps stacks (IsaacSim,
// CosmosTransfer, SageMakerMlops) are not part of the edge backend.
if (stack === "fulldeploy") {
  if (!account) {
    throw new Error(
      "fulldeploy requires an account: pass -c account=<ACCOUNT_ID> (or set " +
        "CDK_DEFAULT_ACCOUNT). Refusing to deploy the full backend without one."
    );
  }
  new EdgeFullDeployStage(app, "EdgeFullDeploy", { env });
  // Early return: the stage owns all edge stacks; skip the flat per-stack blocks
  // below so stack ids are not instantiated twice in the same app.
  app.synth();
  process.exit(0);
}

/**
 * Stack selection via -c stack=<name>
 *
 * Available stacks:
 *   all         - Deploy all stacks
 *   storage     - SharedStorageStack (S3 bucket for shared data)
 *   network     - NetworkStack (VPC + subnets + agentcore SG; required by agentic/training/detect/mlops)
 *   isaacsim    - IsaacSimStack (NVIDIA Isaac Sim 5.1; GPU pool g6.4xlarge first, -c isaacSimInstanceTypes)
 *   cosmos      - CosmosTransferStack (Cosmos Transfer 2.5; GPU pool g6e.4xlarge first, -c cosmosTransferInstanceTypes)
 *                 Both sim stacks run in the shared auto-heal VPC (deploy `network` first).
 *   iot         - IotRuleStack (IoT Rule routing MQTT to S3)
 *   statusbus   - StatusBusStack (DynamoDB + IoT rule: robot status correlated by command_id)
 *   greengrass  - GreengrassStack (IoT Thing, policies, role alias)
 *   kvs         - KvsStack (Kinesis Video Stream for camera)
 *   webrtc      - WebrtcStack (coturn TURN relay + WebRTC server host: frame server + MoveIt)
 *   detect      - DetectStack (Faster R-CNN object detection Lambda — LEGACY)
 *   cosmos3-sagemaker - Cosmos3SageMakerStack (Cosmos3-Nano real-time SageMaker endpoint)
 *   sagemaker-mlops - SageMakerMlopsStack (Studio domain, MLOps role, model registry, training pipeline)
 *   cosmos3-training - Cosmos3SageMakerStack + SageMakerMlopsStack as flat stacks (for a backend
 *                 deployed per-stack; in a fulldeploy environment the endpoint is already in
 *                 EdgeFullDeploy, so use `sagemaker-mlops` alone)
 *   viewer      - ViewerStack (Cognito auth + S3/CloudFront web viewer)
 *   agentic     - AgenticStack (WebSocket API, Lambda, DynamoDB, AgentCore IAM)
 *   knowledge-base - KnowledgeBaseStack (OpenSearch Serverless vector KB + Titan embeddings IAM)
 *   training    - TrainingStack (closed-loop training bucket + async dual-verifier Lambda)
 *   observability - ObservabilityStack (SSM, CloudWatch logs/metrics/alarms, dashboard)
 *
 * Examples:
 *   npx cdk deploy -c stack=cosmos3 -c region=<REGION> -c account=<ACCOUNT_ID> --parameters KeyPairName=auto-heal-keypair
 *   npx cdk deploy -c stack=isaacsim -c region=<REGION> -c account=<ACCOUNT_ID> --parameters KeyPairName=auto-heal-keypair
 *   npx cdk deploy -c stack=cosmos3-sagemaker -c region=<REGION> -c account=<ACCOUNT_ID>
 *   npx cdk deploy -c stack=all -c region=<REGION> -c account=<ACCOUNT_ID> --parameters KeyPairName=auto-heal-keypair --require-approval never
 *   npx cdk deploy -c stack=sagemaker-mlops -c region=<REGION> -c account=<ACCOUNT_ID>
 *   npx cdk deploy --all -c stack=cosmos3-training -c region=<REGION> -c account=<ACCOUNT_ID>
 */

if (stack === "all" || stack === "storage") {
  const storage = new SharedStorageStack(app, "SharedStorageStack", { env });
  tags(storage);
}

if (stack === "all" || stack === "network") {
  const network = new NetworkStack(app, "NetworkStack", { env });
  tags(network);
}

if (stack === "all" || stack === "isaacsim") {
  const isaacSim = new IsaacSimStack(app, "IsaacSimStack", { env });
  tags(isaacSim);
}

if (stack === "all" || stack === "cosmos") {
  const cosmos = new CosmosTransferStack(app, "CosmosTransferStack", { env });
  tags(cosmos);
}

// WebrtcStack owns BOTH the coturn TURN relay and the WebRTC server host (frame
// server + MoveIt). Self-registering: each instance's boot script writes its
// public IP to SSM (/auto-heal/{coturn,cosmos3}/public-ip). KvsStack seeds those
// params with 0.0.0.0 placeholders and the instances overwrite them, so there is
// NO cross-stack EIP coupling.
if (stack === "all" || stack === "webrtc") {
  const webrtc = new WebrtcStack(app, "WebrtcStack", { env });
  tags(webrtc);
}

if (stack === "all" || stack === "iot") {
  const iotRule = new IotRuleStack(app, "IotRuleStack", { env });
  tags(iotRule);
}

if (stack === "all" || stack === "statusbus") {
  const statusBus = new StatusBusStack(app, "StatusBusStack", { env });
  tags(statusBus);
}

if (stack === "all" || stack === "greengrass") {
  const greengrass = new GreengrassStack(app, "GreengrassStack", { env });
  tags(greengrass);
}

if (stack === "all" || stack === "kvs") {
  const kvs = new KvsStack(app, "KvsStack", { env });
  tags(kvs);
}

if (stack === "all" || stack === "detect") {
  const detect = new DetectStack(app, "DetectStack", { env });
  tags(detect);
}

if (stack === "all" || stack === "viewer") {
  const viewer = new ViewerStack(app, "ViewerStack", { env });
  tags(viewer);
}

if (stack === "all" || stack === "agentic") {
  const agentic = new AgenticStack(app, "AgenticStack", { env });
  tags(agentic);
}

if (stack === "all" || stack === "knowledge-base") {
  const knowledgeBase = new KnowledgeBaseStack(app, "KnowledgeBaseStack", { env });
  tags(knowledgeBase);
}

if (stack === "all" || stack === "training") {
  const training = new TrainingStack(app, "TrainingStack", { env });
  tags(training);
}

if (stack === "sagemaker-mlops" || stack === "cosmos3-training") {
  const mlops = new SageMakerMlopsStack(app, "SageMakerMlopsStack", { env });
  tags(mlops);
}

if (stack === "all" || stack === "observability") {
  // DevOps Agent ids default to the existing agent space; instance/API ids have
  // no default (pass -c webrtcServerInstanceId / coturnInstanceId / agentWsApiId /
  // cosmos3EndpointName, or those alarms are skipped). Same helper as the stage.
  const observability = new ObservabilityStack(app, "ObservabilityStack", {
    env,
    ...observabilityPropsFromContext(app.node),
  });
  tags(observability);
}

// --- Cosmos 3 Nano SageMaker (NIM container, not included in 'all' to avoid accidental GPU cost) ---

if (stack === "cosmos3-sagemaker" || stack === "cosmos3-training") {
  const cosmos3Sagemaker = new Cosmos3SageMakerStack(app, "Cosmos3SageMakerStack", { env });
  tags(cosmos3Sagemaker);
}
