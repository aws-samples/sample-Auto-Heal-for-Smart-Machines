import * as cdk from "aws-cdk-lib";
import { Construct } from "constructs";

import { NetworkStack } from "./network-stack";
import { SharedStorageStack } from "./shared-storage-stack";
import { KvsStack } from "./kvs-stack";
import { GreengrassStack } from "./greengrass-stack";
import { IotRuleStack } from "./iot-rule-stack";
import { StatusBusStack } from "./status-bus-stack";
import { KnowledgeBaseStack } from "./knowledge-base-stack";
import { ViewerStack } from "./viewer-stack";
import { WebrtcStack } from "./webrtc-stack";
import { DetectStack } from "./detect-stack";
import { AgenticStack } from "./agentic-stack";
import { Cosmos3SageMakerStack } from "./cosmos3-sagemaker-stack";
import { TrainingStack } from "./training-stack";
import { ObservabilityStack, observabilityPropsFromContext } from "./observability-stack";

/**
 * EdgeFullDeployStage — ONE orchestrator that stands up the complete auto-heal
 * cloud backend ("edge full deploy") for the robot, in dependency order, in a
 * single account/region, with NO hardcoded account/region/VPC/subnet ids.
 *
 * Why a Stage (and not a parent Stack with nested stacks):
 *   - A `cdk.Stage` groups several first-class stacks and lets us express the
 *     real deploy ORDER with `addDependency()` edges, while each stack stays its
 *     own CloudFormation stack. Nested stacks would collapse everything into one
 *     template and break the patterns these stacks rely on (the CDK-managed
 *     AgentCore Runtime, the SageMaker/Viewer assets, the per-stack GPU-cost
 *     opt-outs). The Stage is the correct "call all the sub-stacks in order" unit.
 *
 * Account / region:
 *   - Passed straight through from `env` (the app resolves it from -c account /
 *     -c region or CDK_DEFAULT_*). Every stack in the stage inherits this env, so
 *     one invocation targets exactly one account+region.
 *
 * VPC — passed-in OR created:
 *   - If `-c vpcId` (+ `-c privateSubnetIds` + `-c availabilityZones`) is supplied,
 *     NetworkStack ADOPTS that VPC. Otherwise NetworkStack CREATES a VPC. Either
 *     way NetworkStack publishes the same Name tag + SSM discovery params, and the
 *     VPC consumers (webrtc, detect, agentic) discover it identically — so nothing
 *     downstream changes based on adopt-vs-create.
 *
 * Deploy ORDER (expressed as addDependency edges below):
 *
 *   NetworkStack ─┬─────────────────────────────────────────────┐
 *                 │                                              │
 *   SharedStorage │   (independent root)                        │
 *                 │                                              ▼
 *   KvsStack  ────┤   seeds /auto-heal/{coturn,cosmos3}/public-ip   WebrtcStack
 *                 │                                              ▲ (VPC + KVS params
 *   Greengrass ───┤   IoT Thing / role alias                    │  + Viewer buckets)
 *                 │                                              │
 *   IotRule   ────┤   MQTT → S3 (needs SharedStorage bucket)     │
 *                 │                                              │
 *   KnowledgeBase ┤   OpenSearch Serverless (needs Network)      │
 *                 │                                              │
 *   ViewerStack ──┤   Cognito + CloudFront + buckets + frame-url  │
 *                 │        │                                     │
 *                 │        ├──────────────► DetectStack (VPC + Viewer frame path)
 *                 │        │                                     │
 *                 │        └──────────────► AgenticStack (VPC + Viewer + KB + KVS)
 *
 *   Note: KVS/Greengrass/IotRule/Viewer talk to Webrtc/Detect/Agentic largely via
 *   SSM parameters (loose coupling, no CFN export), so the dependency edges here
 *   are what GUARANTEE the deploy order a clean environment needs — CDK would not
 *   infer them from SSM reads alone.
 *
 *   Cosmos3SageMakerStack (GPU endpoint; publishes /auto-heal/cosmos3/endpoint-name)
 *        ├──────────────► AgenticStack / TrainingStack read it at runtime
 *   TrainingStack  (after Network + Agentic: grants the AgentCore role by name)
 *   ObservabilityStack (last: alarms on the WebRTC hosts, agent API, endpoint)
 *
 * This is the COMPLETE edge backend — every stack the live robot uses. Nothing is
 * optional or deployed separately. Prerequisites outside CloudFormation, per
 * region: the NIM image auto-heal/cosmos3-nim-sagemaker:1.7.0-shim2 in the region's ECR
 * and the auto-heal/ngc-api-key secret (see README "Multi-region backends").
 * Sim/MLOps stacks (IsaacSim, CosmosTransfer, SageMakerMlops) are
 * not part of the robot backend.
 */
export class EdgeFullDeployStage extends cdk.Stage {
  constructor(scope: Construct, id: string, props?: cdk.StageProps) {
    super(scope, id, props);

    // --- Roots: network + storage + device/stream plumbing ---
    const network = new NetworkStack(this, "NetworkStack");
    const storage = new SharedStorageStack(this, "SharedStorageStack");
    const kvs = new KvsStack(this, "KvsStack");
    const greengrass = new GreengrassStack(this, "GreengrassStack");
    const iotRule = new IotRuleStack(this, "IotRuleStack");

    // IoT rule writes robot messages into the SharedStorage bucket.
    iotRule.addStackDependency(storage);

    // Status bus: DynamoDB + IoT rule correlating robot status by command_id (the
    // event-driven replacement for the agent's S3-poll status waits).
    const statusBus = new StatusBusStack(this, "StatusBusStack");

    // --- KB (OpenSearch Serverless) needs the VPC ---
    const kb = new KnowledgeBaseStack(this, "KnowledgeBaseStack");
    kb.addStackDependency(network);

    // --- Viewer (Cognito + CloudFront + buckets + frame-base64-url SSM param) ---
    const viewer = new ViewerStack(this, "ViewerStack");

    // --- WebRTC media path (coturn + frame server), VPC + KVS SSM seeds + Viewer buckets ---
    const webrtc = new WebrtcStack(this, "WebrtcStack");
    webrtc.addStackDependency(network);
    webrtc.addStackDependency(kvs); // KvsStack seeds the public-ip SSM params the instances overwrite
    webrtc.addStackDependency(viewer); // frame ALB fronts the viewer's CloudFront /frame path

    // --- Detect Lambda: VPC + the Viewer frame path it fetches ---
    const detect = new DetectStack(this, "DetectStack");
    detect.addStackDependency(network);
    detect.addStackDependency(viewer);

    // --- Agentic (AgentCore runtime in VPC + Viewer + KB + KVS) ---
    const agentic = new AgenticStack(this, "AgenticStack");
    agentic.addStackDependency(network);
    agentic.addStackDependency(viewer);
    agentic.addStackDependency(kb);
    agentic.addStackDependency(kvs);
    agentic.addStackDependency(statusBus); // agent reads command-status from the bus table

    // --- Cosmos 3 Nano GPU endpoint (detection + planning for the agent) ---
    const cosmos3 = new Cosmos3SageMakerStack(this, "Cosmos3SageMakerStack");

    // --- Training: episode bucket + verifier (VPC; grants the AgentCore role) ---
    const training = new TrainingStack(this, "TrainingStack");
    training.addStackDependency(network);
    training.addStackDependency(agentic); // AgentCore execution role must exist
    training.addStackDependency(cosmos3); // verifier calls the Cosmos 3 endpoint

    // --- Observability: alarms/dashboards over everything above ---
    const observability = new ObservabilityStack(this, "ObservabilityStack", {
      ...observabilityPropsFromContext(this.node, {
        cosmos3EndpointName:
          (this.node.tryGetContext("cosmos3EndpointName") as string) || cosmos3.endpointName,
      }),
    });
    for (const s of [webrtc, agentic, cosmos3, training]) {
      observability.addStackDependency(s);
    }
  }
}
