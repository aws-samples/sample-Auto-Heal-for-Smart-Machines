import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as iam from "aws-cdk-lib/aws-iam";
import * as iot from "aws-cdk-lib/aws-iot";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as path from "path";
import { Construct } from "constructs";
import { resolveAutoHealNetwork } from "./network-lookup";

/** The detect Lambdas share src/cloud/detect-lambda; its offline tests are not deployed. */
const DETECT_ASSET_OPTIONS = { exclude: ["test_*.py", "__pycache__"] };

/**
 * DetectStack: Cloud-based object detection via Bedrock Vision.
 *
 * - Lambda function triggered by IoT Rule on auto-heal/detect/target
 * - Pulls frame from KVS, sends to Bedrock Claude Vision
 * - Publishes bounding box overlay back via IoT MQTT
 */
export class DetectStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // The DetectStack Lambdas run inside the auto-heal VPC (private subnets + the
    // agentcore SG) so they can reach the private frame server / Cosmos endpoints.
    // The VPC/subnets/SG are DISCOVERED from NetworkStack (no hardcoded ids).
    // Deploy `-c stack=network` first.
    const net = resolveAutoHealNetwork(this, "Detect");
    const lambdaVpc = net.vpc;
    const lambdaSg = net.securityGroup;
    const lambdaVpcSubnets: ec2.SubnetSelection = { subnets: net.privateSubnets };

    // Lambda function for object detection
    const detectFn = new lambda.Function(this, "DetectFunction", {
      functionName: "auto-heal-detect-object",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(
        path.join(__dirname, "../../src/cloud/detect-lambda"), DETECT_ASSET_OPTIONS
      ),
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      // X-Ray active tracing: end-to-end trace of the chat->agent->detect request path.
      tracing: lambda.Tracing.ACTIVE,
      vpc: lambdaVpc,
      vpcSubnets: lambdaVpcSubnets,
      securityGroups: [lambdaSg],
      environment: {
        KVS_STREAM_NAME: "auto-heal-rover-camera",
        OVERLAY_TOPIC: "auto-heal/detect/overlay",
        SAGEMAKER_ENDPOINT: "auto-heal-object-detection",
        // Detection frames are fetched IN-VPC from the WebRTC host private IP
        // (published to SSM on boot), not the public CloudFront /frame path.
        FRAME_PRIVATE_IP_PARAM: "/auto-heal/cosmos3/private-ip",
      },
    });

    // Permissions: read the in-VPC frame-host private IP + Cosmos3 endpoint name
    // from SSM (no hardcoded frame URL / endpoint).
    detectFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/*`,
        ],
      })
    );

    // Permissions: KVS read (GetMedia, GetImages)
    detectFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:GetDataEndpoint",
          "kinesisvideo:GetMedia",
          "kinesisvideo:GetImages",
          "kinesisvideo:ListFragments",
          "kinesisvideo:GetMediaForFragmentList",
        ],
        resources: [
          `arn:aws:kinesisvideo:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:stream/auto-heal-rover-camera/*`,
        ],
      })
    );

    // Permissions: SageMaker endpoint invoke
    detectFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sagemaker:InvokeEndpoint"],
        resources: [
          `arn:aws:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:endpoint/auto-heal-object-detection`,
          `arn:aws:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:endpoint/cosmos3-nano-realtime`,
        ],
      })
    );

    // Permissions: IoT publish (to send overlay back to device)
    detectFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["iot:Publish"],
        resources: [
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/detect/overlay`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/detect/move`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/detect/grasp`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/control/drive`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/control/arm`,
        ],
      })
    );

    // IoT Rule: trigger Lambda when message arrives on auto-heal/detect/target
    const ruleRole = new iam.Role(this, "DetectIotRuleRole", {
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
    });

    ruleRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [detectFn.functionArn],
      })
    );

    const rule = new iot.CfnTopicRule(this, "DetectTargetRule", {
      ruleName: "auto_heal_detect_target",
      topicRulePayload: {
        sql: "SELECT * FROM 'auto-heal/detect/target'",
        actions: [
          {
            lambda: {
              functionArn: detectFn.functionArn,
            },
          },
        ],
        ruleDisabled: false,
        awsIotSqlVersion: "2016-03-23",
      },
    });

    // Allow IoT to invoke the Lambda
    detectFn.addPermission("AllowIotInvoke", {
      principal: new iam.ServicePrincipal("iot.amazonaws.com"),
      sourceArn: `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:rule/auto_heal_detect_target`,
    });

    // Lambda to provision SageMaker endpoint on-demand (called by web viewer on login)
    const provisionFn = new lambda.Function(this, "ProvisionEndpointFn", {
      functionName: "auto-heal-provision-endpoint",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromInline(`
import boto3
import json
import time

def handler(event, context):
    sm = boto3.client('sagemaker')
    endpoint_name = 'auto-heal-object-detection'
    model_name = f'{endpoint_name}-model'
    config_name = f'{endpoint_name}-config'

    # Check if endpoint already exists and is InService
    try:
        resp = sm.describe_endpoint(EndpointName=endpoint_name)
        status = resp['EndpointStatus']
        if status == 'InService':
            return {'statusCode': 200, 'body': 'Endpoint already running', 'status': 'InService'}
        elif status == 'Creating':
            return {'statusCode': 200, 'body': 'Endpoint is starting up', 'status': 'Creating'}
        elif status == 'Failed':
            sm.delete_endpoint(EndpointName=endpoint_name)
            time.sleep(5)
        else:
            return {'statusCode': 200, 'body': f'Endpoint status: {status}', 'status': status}
    except sm.exceptions.ClientError:
        pass  # Endpoint doesn't exist, create it

    # Check if endpoint config exists, create if not
    try:
        sm.describe_endpoint_config(EndpointConfigName=config_name)
    except sm.exceptions.ClientError:
        # Check if model exists
        try:
            sm.describe_model(ModelName=model_name)
        except sm.exceptions.ClientError:
            return {'statusCode': 500, 'body': 'Model not found. Run deploy_od_endpoint.py first.'}

        sm.create_endpoint_config(
            EndpointConfigName=config_name,
            ProductionVariants=[{
                'VariantName': 'AllTraffic',
                'ModelName': model_name,
                'InitialInstanceCount': 1,
                'InstanceType': 'ml.m5.xlarge',
            }]
        )

    # Create endpoint
    sm.create_endpoint(
        EndpointName=endpoint_name,
        EndpointConfigName=config_name,
    )
    return {'statusCode': 200, 'body': 'Endpoint creating (~5 min)', 'status': 'Creating'}
`),
      timeout: cdk.Duration.seconds(30),
      memorySize: 128,
    });

    // Least privilege: the inline handler manages only the
    // auto-heal-object-detection endpoint, its config and its model.
    const odArn = (type: string, name: string) =>
      `arn:${cdk.Aws.PARTITION}:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:${type}/${name}`;
    const odEndpointArn = odArn("endpoint", "auto-heal-object-detection");
    const odConfigArn = odArn("endpoint-config", "auto-heal-object-detection-config");
    const odModelArn = odArn("model", "auto-heal-object-detection-model");
    provisionFn.addToRolePolicy(
      new iam.PolicyStatement({
        // CreateEndpoint needs both the endpoint and the endpoint-config resource.
        actions: [
          "sagemaker:DescribeEndpoint",
          "sagemaker:CreateEndpoint",
          "sagemaker:DeleteEndpoint",
        ],
        resources: [odEndpointArn, odConfigArn],
      })
    );
    provisionFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sagemaker:DescribeEndpointConfig", "sagemaker:CreateEndpointConfig"],
        resources: [odConfigArn],
      })
    );
    provisionFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sagemaker:DescribeModel"],
        resources: [odModelArn],
      })
    );

    // Outputs
    new cdk.CfnOutput(this, "DetectFunctionName", {
      value: detectFn.functionName,
    });

    new cdk.CfnOutput(this, "DetectFunctionArn", {
      value: detectFn.functionArn,
    });

    new cdk.CfnOutput(this, "IoTRuleName", {
      value: "auto_heal_detect_target",
    });

    // --- Cosmos 3 Provision Lambda ---
    // Starts the Cosmos 3 EC2 instance if stopped, checks vLLM readiness
    const cosmos3ProvisionFn = new lambda.Function(this, "Cosmos3ProvisionFn", {
      functionName: "auto-heal-cosmos3-provision",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "cosmos3_provision.handler",
      code: lambda.Code.fromAsset(
        path.join(__dirname, "../../src/cloud/detect-lambda"), DETECT_ASSET_OPTIONS
      ),
      timeout: cdk.Duration.seconds(30),
      memorySize: 128,
      // Reuse the detect function's execution role (matches the deployed state —
      // all three DetectStack Lambdas share one role) and run in the same VPC.
      role: detectFn.role,
      vpc: lambdaVpc,
      vpcSubnets: lambdaVpcSubnets,
      securityGroups: [lambdaSg],
      environment: {
        // Best-effort warm of the Cosmos3 SageMaker endpoint on login. Name is
        // the lifecycle Lambda deployed by Cosmos3SageMakerStack. Overridable via
        // CDK context so it stays decoupled from that stack's logical id churn.
        // Default: the Lambda resolves the function at runtime from the SSM
        // parameter /auto-heal/cosmos3/lifecycle-fn (published by
        // Cosmos3SageMakerStack), so no deployment-specific name is baked in.
        ...((this.node.tryGetContext("endpointLifecycleFn") as string)
          ? { ENDPOINT_LIFECYCLE_FN: this.node.tryGetContext("endpointLifecycleFn") as string }
          : {}),
      },
    });

    // Runtime discovery: frame-server private IP + endpoint lifecycle Lambda name.
    cosmos3ProvisionFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/cosmos3/*`,
        ],
      })
    );

    // EC2: DescribeInstances has no resource-level permissions. StartInstances is
    // limited to the two WebrtcStack hosts by their Name tag (the same tags
    // cosmos3_provision.py looks them up by).
    cosmos3ProvisionFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ec2:DescribeInstances"],
        resources: ["*"],
      })
    );
    cosmos3ProvisionFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ec2:StartInstances"],
        resources: [`arn:${cdk.Aws.PARTITION}:ec2:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:instance/*`],
        conditions: {
          StringEquals: { "aws:ResourceTag/Name": ["auto-heal-webrtc-server", "coturn-relay"] },
        },
      })
    );

    // Allow warming the SageMaker endpoint via its lifecycle Lambda (async).
    cosmos3ProvisionFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:aws:lambda:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:function:Cosmos3SageMakerStack-LifecycleFn*`,
        ],
      })
    );

    // --- Frame Proxy Lambda ---
    // Proxies video frames from Cosmos 3 frame server (private IP) to web viewer
    const frameProxyFn = new lambda.Function(this, "FrameProxyFn", {
      functionName: "auto-heal-frame-proxy",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "frame_proxy.handler",
      code: lambda.Code.fromAsset(
        path.join(__dirname, "../../src/cloud/detect-lambda"), DETECT_ASSET_OPTIONS
      ),
      timeout: cdk.Duration.seconds(10),
      memorySize: 128,
      // Reuse the shared detect execution role (matches deployed state). No VPC:
      // the live frame-proxy function runs outside the VPC.
      role: detectFn.role,
    });

    // SSM read permission (to resolve Cosmos 3 private IP)
    frameProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/*`,
        ],
      })
    );
  }
}
