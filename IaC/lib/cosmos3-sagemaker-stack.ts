import * as cdk from "aws-cdk-lib";
import * as sagemaker from "aws-cdk-lib/aws-sagemaker";
import * as iam from "aws-cdk-lib/aws-iam";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as cr from "aws-cdk-lib/custom-resources";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import { Construct } from "constructs";
import { endpointExecutionStatements } from "./sagemaker-endpoint-role";

/**
 * Cosmos3SageMakerStack: Deploys NVIDIA Cosmos3-Nano Reasoner (8B active, 16B loaded)
 * as a SageMaker Real-Time Inference endpoint using NVIDIA NIM container.
 *
 * Architecture:
 * - NVIDIA NIM container (cosmos3-reasoner:1.7.0) wrapped with SageMaker shim
 * - Shim provides /ping (health) and /invocations (inference) via Caddy proxy
 * - Real-time endpoint: client sends request → gets response directly
 * - ALWAYS-ON by default: the endpoint must not restart or shut down (operator
 *   requirement). A midnight-UTC nightly cleanup is implemented but DISABLED; opt in
 *   with `-c enableNightlyCleanup=true`. The lifecycle Lambda handles manual
 *   provision/status/cleanup and the on-deploy create.
 *
 * Container: NVIDIA NIM cosmos3-reasoner (pre-optimized, TensorRT compiled)
 * Model: nvidia/cosmos3-nano-reasoner (Reasoner tower of Cosmos3-Nano)
 * Instance: instance pools of 1x L40S 48GB types, priority g6e.2xlarge → 4xlarge → 8xlarge → 16xlarge → xlarge (us-east-1 $2.80–9.47/hr)
 *
 * Why NIM instead of vLLM DLC?
 * - The AWS vLLM DLC does not support the cosmos3_omni architecture (Transformers too old)
 * - NIM has built-in support with TensorRT optimization for best performance
 * - NIM serves the Reasoner tower only (8B active) — no wasted VRAM on Generator
 *
 * Prerequisites:
 *   1. Build and push the NIM-shim container:
 *        cd containers/cosmos3-nim-sagemaker && ./build-and-push.sh us-east-2
 *
 *   2. NGC API key in Secrets Manager:
 *        aws secretsmanager create-secret --name auto-heal/ngc-api-key \
 *          --secret-string "nvapi-YOUR_KEY" --region <REGION>
 */
export class Cosmos3SageMakerStack extends cdk.Stack {
  public readonly endpointName: string;

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // --- Configuration ---
    // Instance pools: SageMaker tries these in priority order and falls through to
    // the next on InsufficientInstanceCapacity (up to 5 types), within
    // VariantInstanceProvisionTimeoutInSeconds. All are 1x L40S 48 GB — Cosmos 3
    // Nano needs ~40 GB GPU memory (82% of 48 GB measured) and only ~8 GB host RAM,
    // so the container behaves identically on each. Ordered by SageMaker us-east-1
    // hosting price ($/hr): g6e.2xlarge 2.80, 4xlarge 3.76, 8xlarge 5.66,
    // 16xlarge 9.47 — with g6e.xlarge (2.61, 32 GB host RAM) LAST: its RAM is about
    // the weight size and NIM builds TensorRT engines on first boot, and an OOM
    // there is an endpoint failure, not a capacity error (no fall-through).
    // 24 GB-GPU types (g5/g6) cannot hold the model. Override with
    // -c cosmos3InstanceTypes=ml.g6e.2xlarge,ml.g6e.4xlarge,… (max 5, priority order).
    const ctxTypes = this.node.tryGetContext("cosmos3InstanceTypes") as string | undefined;
    const instanceTypes = (ctxTypes
      ? ctxTypes.split(",").map((s) => s.trim()).filter(Boolean)
      : ["ml.g6e.2xlarge", "ml.g6e.4xlarge", "ml.g6e.8xlarge", "ml.g6e.16xlarge", "ml.g6e.xlarge"]);
    if (instanceTypes.length < 1 || instanceTypes.length > 5) {
      throw new Error(`cosmos3InstanceTypes must list 1-5 instance types (got ${instanceTypes.length})`);
    }

    // NIM container image from your ECR (built via build-and-push.sh). The -shim2 image
    // reads the NGC key from Secrets Manager at start; older 1.7.0 images do not.
    const nimImage = `${cdk.Aws.ACCOUNT_ID}.dkr.ecr.${cdk.Aws.REGION}.amazonaws.com/auto-heal/cosmos3-nim-sagemaker:1.7.0-shim2`;

    // NGC API key — NIM needs it to download/cache model weights on first boot. The
    // container's start script reads it from Secrets Manager at runtime (execution-role
    // credentials), so the key never appears in the model definition (DescribeModel).
    const ngcApiKey = secretsmanager.Secret.fromSecretNameV2(this, "NgcApiKey", "auto-heal/ngc-api-key");

    // --- SageMaker Execution Role ---
    // Least privilege: pull the NIM image from this account's repository, write the
    // endpoint's logs and metrics, and read the promoted LoRA adapters under nim-peft/
    // in the training bucket. The NGC key arrives as a container environment value.
    const trainingBucketArn = `arn:${cdk.Aws.PARTITION}:s3:::auto-heal-training-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`;
    const executionRole = new iam.Role(this, "Cosmos3ExecutionRole", {
      assumedBy: new iam.ServicePrincipal("sagemaker.amazonaws.com"),
    });
    endpointExecutionStatements({
      endpointName: "cosmos3-nano-realtime",
      repositoryArns: [
        `arn:${cdk.Aws.PARTITION}:ecr:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:repository/auto-heal/cosmos3-nim-sagemaker`,
      ],
      modelObjectArns: [`${trainingBucketArn}/nim-peft/*`],
    }).forEach((s) => executionRole.addToPolicy(s));
    executionRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ListPeftAdapters",
        actions: ["s3:ListBucket"],
        resources: [trainingBucketArn],
        conditions: { StringLike: { "s3:prefix": ["nim-peft/*"] } },
      })
    );
    ngcApiKey.grantRead(executionRole);

    // --- SageMaker Model (NVIDIA NIM container) ---
    const model = new sagemaker.CfnModel(this, "Cosmos3Model", {
      executionRoleArn: executionRole.roleArn,
      primaryContainer: {
        image: nimImage,
        environment: {
          NGC_API_KEY_SECRET_ID: ngcApiKey.secretName,
          AWS_DEFAULT_REGION: cdk.Aws.REGION,
          NIM_MODEL_SIZE: "nano",
          // Dynamic multi-LoRA: NIM loads/swaps PEFT adapters at runtime from this dir
          // (S3-synced). Registry-approved adapters are synced here by promote.py
          // (promote-approved), so an approved fine-tune serves without an endpoint rebuild.
          NIM_PEFT_SOURCE: "/opt/ml/peft",
          NIM_PEFT_REFRESH_INTERVAL: "60",
        },
      },
    });

    // --- SageMaker Real-Time Endpoint Config ---
    const endpointConfig = new sagemaker.CfnEndpointConfig(this, "Cosmos3EndpointConfig", {
      productionVariants: [
        {
          variantName: "AllTraffic",
          modelName: model.attrModelName,
          instancePools: instanceTypes.map((t, i) => ({ instanceType: t, priority: i + 1 })),
          // Total time SageMaker spends provisioning across ALL pools (max 3600).
          variantInstanceProvisionTimeoutInSeconds: 3600,
          initialInstanceCount: 1,
          // NIM compiles TensorRT engines on first boot — can take 20+ min
          containerStartupHealthCheckTimeoutInSeconds: 1800, // 30 min
        },
      ],
    });
    endpointConfig.addDependency(model);
    // The inline policy (not just the role) must exist before SageMaker pulls the image.
    model.node.addDependency(executionRole);

    // Add InferenceAmiVersion via property override
    endpointConfig.addPropertyOverride(
      "ProductionVariants.0.InferenceAmiVersion",
      "al2-ami-sagemaker-inference-gpu-3-1"
    );

    // --- Endpoint ownership: the lifecycle Lambda, NOT CloudFormation ---
    // The endpoint is ALWAYS-ON (no nightly delete). The Lambda still owns the
    // Endpoint's create lifecycle (so the on-deploy custom resource can create it
    // against a STABLE name without CloudFormation owning the Endpoint resource —
    // which previously caused "Could not find endpoint" drift). CFN owns only the
    // Model + EndpointConfig; nothing deletes the Endpoint on a schedule.
    const stableEndpointName = "cosmos3-nano-realtime";

    // --- Lifecycle Lambda (manual provision/status + on-deploy create) ---
    const lifecycleFn = new lambda.Function(this, "LifecycleFn", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(
        require("path").join(__dirname, "../../src/cloud/cosmos3-sagemaker-lifecycle-lambda")
      ),
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      environment: {
        ENDPOINT_NAME: stableEndpointName,
        ENDPOINT_CONFIG_NAME: endpointConfig.attrEndpointConfigName,
      },
    });

    // Least privilege: the Lambda manages exactly one endpoint, built from this
    // stack's endpoint config and model. (CfnEndpointConfig / CfnModel `ref` is the
    // resource ARN, which SageMaker stores in lowercase as IAM requires.)
    const stableEndpointArn = `arn:${cdk.Aws.PARTITION}:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:endpoint/${stableEndpointName}`;
    lifecycleFn.addToRolePolicy(
      new iam.PolicyStatement({
        // Create/Update need BOTH the endpoint and the endpoint-config resource.
        actions: [
          "sagemaker:CreateEndpoint",
          "sagemaker:UpdateEndpoint",
          "sagemaker:DeleteEndpoint",
          "sagemaker:DescribeEndpoint",
        ],
        resources: [stableEndpointArn, endpointConfig.ref],
      })
    );
    lifecycleFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sagemaker:DescribeEndpointConfig"],
        resources: [endpointConfig.ref],
      })
    );
    lifecycleFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sagemaker:DescribeModel"],
        resources: [model.ref],
      })
    );

    // --- Nightly cleanup: IMPLEMENTED, DISABLED BY DEFAULT ---
    // Default is ALWAYS-ON (operator requirement): no rule is created, nothing deletes
    // the endpoint on a schedule, and it bills continuously at the provisioned pool's
    // rate (us-east-1: $2.80/hr on g6e.2xlarge, ~$2.0k/month). Opt in with `-c enableNightlyCleanup=true` to create an EventBridge rule that
    // invokes the lifecycle Lambda with {"action":"cleanup"} at midnight UTC. When
    // enabled, the endpoint is recreated by the webviewer login warm-up
    // (auto-heal-cosmos3-provision -> {"action":"provision"}) or by the StartCommand
    // output; first boot after a cleanup takes ~15–20 min (TensorRT compile).
    const nightlyCleanupEnabled =
      String(this.node.tryGetContext("enableNightlyCleanup") ?? "false").toLowerCase() === "true";
    if (nightlyCleanupEnabled) {
      new events.Rule(this, "NightlyCleanupRule", {
        description: "Delete the Cosmos 3 endpoint at midnight UTC (opt-in cost control)",
        schedule: events.Schedule.cron({ minute: "0", hour: "0" }),
        targets: [
          new targets.LambdaFunction(lifecycleFn, {
            event: events.RuleTargetInput.fromObject({ action: "cleanup" }),
          }),
        ],
      });
    }

    // --- Provision the endpoint on deploy (Lambda creates it; CFN does not own it) ---
    // The lifecycle Lambda is the single owner of endpoint create/delete. This
    // custom resource simply invokes `provision` once on stack create/update so
    // the endpoint exists after a fresh deploy without a manual CLI step.
    const provisionOnDeploy = new cr.AwsCustomResource(this, "ProvisionEndpointOnDeploy", {
      onCreate: {
        service: "Lambda",
        action: "invoke",
        parameters: {
          FunctionName: lifecycleFn.functionName,
          Payload: JSON.stringify({ action: "provision" }),
        },
        physicalResourceId: cr.PhysicalResourceId.of(stableEndpointName),
      },
      onUpdate: {
        service: "Lambda",
        action: "invoke",
        parameters: {
          FunctionName: lifecycleFn.functionName,
          Payload: JSON.stringify({ action: "provision" }),
        },
        physicalResourceId: cr.PhysicalResourceId.of(stableEndpointName),
      },
      policy: cr.AwsCustomResourcePolicy.fromStatements([
        new iam.PolicyStatement({
          actions: ["lambda:InvokeFunction"],
          resources: [lifecycleFn.functionArn],
        }),
      ]),
    });
    provisionOnDeploy.node.addDependency(lifecycleFn);

    // Expose the endpoint name for external use
    this.endpointName = stableEndpointName;

    // Publish the endpoint NAME to SSM so inference clients (the AgentCore agent and
    // the training verifier Lambda) resolve it at runtime — no hardcoded endpoint. This
    // is the Cosmos 3 inference endpoint now that the EC2 vLLM server is retired.
    new ssm.StringParameter(this, "Cosmos3EndpointNameParam", {
      parameterName: "/auto-heal/cosmos3/endpoint-name",
      stringValue: stableEndpointName,
      description: "Cosmos 3 Nano SageMaker real-time endpoint name (inference clients resolve this)",
    });

    // --- Outputs ---
    new cdk.CfnOutput(this, "EndpointName", {
      value: stableEndpointName,
      description: "Cosmos3 Nano SageMaker real-time endpoint name (Lambda-owned)",
    });

    // Discovery for the login-time provision Lambda (DetectStack), which warms the
    // endpoint through this function without a deployment-specific name baked in.
    new ssm.StringParameter(this, "Cosmos3LifecycleFnParam", {
      parameterName: "/auto-heal/cosmos3/lifecycle-fn",
      stringValue: lifecycleFn.functionName,
      description: "Cosmos 3 endpoint lifecycle Lambda (provision/status)",
    });

    new cdk.CfnOutput(this, "LifecycleFunctionName", {
      value: lifecycleFn.functionName,
      description: "Lambda for manual provision/status (no automatic stop — endpoint is always-on)",
    });

    new cdk.CfnOutput(this, "ExecutionRoleArn", {
      value: executionRole.roleArn,
    });

    new cdk.CfnOutput(this, "StartCommand", {
      value: `aws lambda invoke --function-name ${lifecycleFn.functionName} --payload '{"action":"provision"}' --cli-binary-format raw-in-base64-out --region ${cdk.Aws.REGION} /dev/stdout`,
      description: "CLI command to (re)create the endpoint if it is ever missing — idempotent",
    });

    new cdk.CfnOutput(this, "StopCommand", {
      value: `aws lambda invoke --function-name ${lifecycleFn.functionName} --payload '{"action":"cleanup"}' --cli-binary-format raw-in-base64-out --region ${cdk.Aws.REGION} /dev/stdout`,
      description: "MANUAL emergency stop ONLY — the endpoint is intentionally always-on; nothing deletes it on a schedule",
    });

    new cdk.CfnOutput(this, "TestCommand", {
      value: [
        `aws sagemaker-runtime invoke-endpoint --endpoint-name <EndpointName>`,
        `--content-type application/json --accept application/json`,
        `--body '{"model":"nvidia/cosmos3-nano-reasoner","messages":[{"role":"user","content":"What is 2+2?"}],"max_tokens":64}'`,
        `--region ${cdk.Aws.REGION} /tmp/response.json && cat /tmp/response.json`,
      ].join(" \\\n  "),
      description: "Quick test command",
    });

    new cdk.CfnOutput(this, "CostInfo", {
      value: nightlyCleanupEnabled
        ? `Instance pools (priority order): ${instanceTypes.join(", ")}; 1x L40S 48GB each. Nightly cleanup ENABLED: endpoint deleted at 00:00 UTC, recreated on webviewer login (~20 min first boot: NIM TensorRT build).`
        : `Instance pools (priority order): ${instanceTypes.join(", ")}; 1x L40S 48GB each. ALWAYS-ON — us-east-1 $2.80/hr (~$2.0k/month) on g6e.2xlarge, more if it falls back. Nightly cleanup is implemented but DISABLED (enable with -c enableNightlyCleanup=true). NIM compiles TensorRT on first boot (~20 min).`,
    });

    new cdk.CfnOutput(this, "ContainerBuildCommand", {
      value: "cd containers/cosmos3-nim-sagemaker && ./build-and-push.sh us-east-2",
      description: "Run this BEFORE deploying to push the NIM container to ECR",
    });
  }
}
