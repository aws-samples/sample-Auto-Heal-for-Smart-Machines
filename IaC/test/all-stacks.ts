import * as cdk from "aws-cdk-lib";
import { Stack } from "aws-cdk-lib";
import { NetworkStack } from "../lib/network-stack";
import { SharedStorageStack } from "../lib/shared-storage-stack";
import { GreengrassStack } from "../lib/greengrass-stack";
import { IotRuleStack } from "../lib/iot-rule-stack";
import { StatusBusStack } from "../lib/status-bus-stack";
import { KvsStack } from "../lib/kvs-stack";
import { KnowledgeBaseStack } from "../lib/knowledge-base-stack";
import { ViewerStack } from "../lib/viewer-stack";
import { WebrtcStack } from "../lib/webrtc-stack";
import { DetectStack } from "../lib/detect-stack";
import { AgenticStack } from "../lib/agentic-stack";
import { Cosmos3SageMakerStack } from "../lib/cosmos3-sagemaker-stack";
import { TrainingStack } from "../lib/training-stack";
import { ObservabilityStack } from "../lib/observability-stack";
import { SageMakerMlopsStack } from "../lib/sagemaker-mlops-stack";
import { IsaacSimStack } from "../lib/isaac-sim-stack";
import { CosmosTransferStack } from "../lib/cosmos-transfer-stack";

/**
 * Every stack deploy.sh deploys, synthesized offline (VPC lookup from the fixture,
 * no asset bundling). Shared by the deployment-IAM tests.
 */
import { env, vpcFixture } from "./test-env";
import { applyProjectTags } from "../lib/project-tags";

export { env };

export const STACK_CLASSES: Array<[string, new (s: cdk.App, id: string, p: cdk.StackProps) => Stack]> = [
  ["NetworkStack", NetworkStack], ["SharedStorageStack", SharedStorageStack],
  ["GreengrassStack", GreengrassStack], ["IotRuleStack", IotRuleStack],
  ["StatusBusStack", StatusBusStack], ["KvsStack", KvsStack],
  ["KnowledgeBaseStack", KnowledgeBaseStack], ["ViewerStack", ViewerStack],
  ["WebrtcStack", WebrtcStack], ["DetectStack", DetectStack], ["AgenticStack", AgenticStack],
  ["Cosmos3SageMakerStack", Cosmos3SageMakerStack], ["TrainingStack", TrainingStack],
  ["ObservabilityStack", ObservabilityStack as any], ["SageMakerMlopsStack", SageMakerMlopsStack],
  ["IsaacSimStack", IsaacSimStack], ["CosmosTransferStack", CosmosTransferStack],
];

export function synthAll(extraContext: Record<string, unknown> = {}): Record<string, any> {
  const templates: Record<string, any> = {};
  // Same translation bin/app.ts does for -c permissionsBoundary.
  const { permissionsBoundary, ...rest } = extraContext;
  const boundaryContext = permissionsBoundary
    ? { [cdk.PERMISSIONS_BOUNDARY_CONTEXT_KEY]: { name: permissionsBoundary } }
    : {};
  for (const [name, cls] of STACK_CLASSES) {
    const app = new cdk.App({
      context: {
        ...vpcFixture,
        "aws:cdk:bundling-stacks": [],
        createDcvSecret: "true",
        createGreengrassIamRole: "true",
        frameAlbDns: "internal-frame.example.com",
        frameVpcOriginId: "vo_0123456789abcdef",
        originVerify: "test-origin-verify",
        ...boundaryContext,
        ...rest,
      },
    });
    const stack = new cls(app, name, { env });
    // The same tags bin/app.ts applies; the execution policy's create conditions rely on them.
    applyProjectTags(app);
    templates[name] = app.synth().getStackByName(stack.stackName).template;
  }
  return templates;
}
