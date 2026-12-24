import * as cdk from "aws-cdk-lib";
import * as sagemaker from "aws-cdk-lib/aws-sagemaker";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";
import { endpointExecutionStatements } from "./sagemaker-endpoint-role";

/**
 * SageMakerODStack: Deploys a JumpStart object detection model as a real-time endpoint.
 *
 * Uses PyTorch Faster R-CNN ResNet50 FPN (COCO 80 classes) for precise bounding boxes.
 * The Lambda in DetectStack calls this endpoint for object detection.
 */
export class SageMakerODStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // SageMaker execution role for the JumpStart endpoint deployed with the command in
    // the DeployCommand output. Least privilege: pull the PyTorch inference DLC, read
    // the JumpStart model artifact (and the SDK's default bucket, where it may repack
    // the model), and write this endpoint's logs and metrics.
    const endpointName = "auto-heal-object-detection";
    const { REGION, ACCOUNT_ID, PARTITION } = cdk.Aws;
    const modelBuckets = [
      `arn:${PARTITION}:s3:::jumpstart-cache-prod-${REGION}`,
      `arn:${PARTITION}:s3:::sagemaker-${REGION}-${ACCOUNT_ID}`,
    ];
    const executionRole = new iam.Role(this, "SageMakerExecutionRole", {
      assumedBy: new iam.ServicePrincipal("sagemaker.amazonaws.com"),
    });
    endpointExecutionStatements({
      endpointName,
      dlcRepositories: ["pytorch-inference"],
      modelObjectArns: modelBuckets.map((b) => `${b}/*`),
      modelBucketArns: modelBuckets,
    }).forEach((s) => executionRole.addToPolicy(s));

    // JumpStart model parameters
    const modelId = "pytorch-od1-fasterrcnn-resnet50-fpn";
    const modelVersion = "*"; // Latest
    const instanceType = "ml.m5.large"; // CPU instance - cost effective for ~1 req/sec

    // The JumpStart model is deployed using a SageMaker Model package
    // We'll create the endpoint configuration programmatically via a Custom Resource
    // For simplicity, use the SageMaker SDK to deploy in a Lambda-backed CR

    // Alternative: deploy via CLI after stack creation
    // This stack outputs the role ARN and instance config for deployment

    new cdk.CfnOutput(this, "ExecutionRoleArn", {
      value: executionRole.roleArn,
    });

    new cdk.CfnOutput(this, "ModelId", {
      value: modelId,
      description: "JumpStart model ID for object detection",
    });

    new cdk.CfnOutput(this, "DeployCommand", {
      value: [
        `python3 -c "`,
        `from sagemaker.jumpstart.model import JumpStartModel;`,
        `model = JumpStartModel(model_id='${modelId}', role='${executionRole.roleArn}');`,
        `predictor = model.deploy(initial_instance_count=1, instance_type='${instanceType}', endpoint_name='${endpointName}');`,
        `print('Endpoint deployed:', predictor.endpoint_name)`,
        `"`,
      ].join(""),
      description: "Run this to deploy the JumpStart model endpoint",
    });

    new cdk.CfnOutput(this, "EndpointName", {
      value: endpointName,
      description: "SageMaker endpoint name for the detect Lambda",
    });
  }
}
