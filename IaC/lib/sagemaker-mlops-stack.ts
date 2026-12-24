import * as cdk from "aws-cdk-lib";
import * as sagemaker from "aws-cdk-lib/aws-sagemaker";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as cr from "aws-cdk-lib/custom-resources";
import * as path from "path";
import { Construct } from "constructs";
import { resolveAutoHealNetwork } from "./network-lookup";
import { pipelineRolePolicy, studioRolePolicy } from "./mlops-policies";

/**
 * SageMakerMlopsStack: the MLOps control plane for Cosmos 3 closed-loop training.
 *
 * - SageMaker Studio DOMAIN + user profile → the console where the training Pipeline's
 *   visual DAG, per-execution status, and the Model Registry (with approve/reject) are
 *   viewed. (This is the "see the entire pipeline status" surface the operator asked for.)
 * - Pipeline/training EXECUTION ROLE (used by the SageMaker Pipeline steps + training job).
 * - MODEL PACKAGE GROUP `auto-heal-cosmos3-planner` → the registry that holds each
 *   fine-tuned LoRA adapter as a versioned model package (PendingManualApproval), and is
 *   the single source of truth for what may be promoted to the NIM endpoint.
 * - PIPELINE REGISTRATION (custom resource) → a Lambda imports pipeline_def.py and
 *   upserts the `auto-heal-cosmos3-training` Pipeline on every deploy, so it exists in
 *   SageMaker without a manual `python3 pipeline_def.py upsert`. The operator then only
 *   STARTS it (see the StartPipelineCommand output). Registration is control-plane only
 *   — it never starts a run, so training stays a deliberate, human-triggered action.
 *
 * Reuses the Cosmos VPC (private subnets) so pipeline/eval steps can reach the Cosmos 3
 * vLLM/NIM when needed. Creating this stack has negligible standing cost — you pay only
 * when a Pipeline EXECUTES (processing/training jobs) or the endpoint runs.
 *
 * Deploy: npx cdk deploy -c stack=sagemaker-mlops -c region=us-east-2 -c account=<ACCOUNT_ID>
 */
export class SageMakerMlopsStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // Network — discovered from NetworkStack (no hardcoded VPC/subnet ids).
    // Studio domain + pipeline/eval steps run in-VPC. Deploy `-c stack=network` first.
    const net = resolveAutoHealNetwork(this, "Mlops");
    const vpcId = net.vpc.vpcId;
    const subnetIds: string[] = net.privateSubnets.map((s) => s.subnetId);
    // Training bucket: the account/region-scoped bucket TrainingStack creates
    // (auto-heal-training-<account>-<region>). It holds the Isaac Sim episodes and is
    // what the training pipeline reads. Override with -c trainingBucket=<name>. The
    // pipeline steps and the execution role both use this. A bare global name is
    // never used: anyone could register it first.
    const bucket =
      (this.node.tryGetContext("trainingBucket") as string) ||
      `auto-heal-training-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`;

    // --- Roles: one for the pipeline and its jobs, one for the Studio user ---
    // Both use customer-managed least-privilege policies (lib/mlops-policies.ts), not
    // AmazonSageMakerFullAccess. The pipeline role keeps its account-wide name because
    // pipeline_def.py users pass it as --role-arn.
    const role = new iam.Role(this, "MlopsExecutionRole", {
      roleName: "auto-heal-sagemaker-mlops",
      assumedBy: new iam.ServicePrincipal("sagemaker.amazonaws.com"),
      description: "auto-heal training pipeline and its processing/training jobs",
    });
    const studioRole = new iam.Role(this, "StudioUserRole", {
      roleName: "auto-heal-sagemaker-studio",
      assumedBy: new iam.ServicePrincipal("sagemaker.amazonaws.com"),
      description: "auto-heal SageMaker Studio user: view/run the pipeline, review adapters",
    });
    const policyProps = {
      pipelineName: "auto-heal-cosmos3-training",
      modelPackageGroupName: "auto-heal-cosmos3-planner",
      trainingBucket: bucket,
    };
    const pipelinePolicy = pipelineRolePolicy(this, "MlopsPipelinePolicy", role, policyProps);

    // --- Model Package Group (the registry for fine-tuned Cosmos 3 LoRA adapters) ---
    const mpg = new sagemaker.CfnModelPackageGroup(this, "PlannerModelGroup", {
      modelPackageGroupName: "auto-heal-cosmos3-planner",
      modelPackageGroupDescription:
        "Cosmos 3 Nano planner LoRA adapters from closed-loop training. " +
        "Each version = one fine-tune; approval here gates promotion to the NIM endpoint.",
    });

    // --- Studio domain (the pipeline/registry viewing surface) ---
    const domain = new sagemaker.CfnDomain(this, "StudioDomain", {
      domainName: "auto-heal-mlops",
      authMode: "IAM",
      vpcId,
      subnetIds,
      defaultUserSettings: { executionRole: studioRole.roleArn },
    });

    new sagemaker.CfnUserProfile(this, "StudioUser", {
      domainId: domain.attrDomainId,
      userProfileName: "auto-heal-operator",
      userSettings: { executionRole: studioRole.roleArn },
    });
    studioRolePolicy(this, "StudioUserPolicy", studioRole, { ...policyProps, domainId: domain.attrDomainId });

    // --- Register (upsert) the training Pipeline at DEPLOY time ---
    // A custom-resource Lambda imports pipeline_def.py and calls the SAME
    // _pipeline(...).upsert() a manual run uses, so the deployed Pipeline can never
    // drift from pipeline_def.py. After deploy, the operator ONLY starts it
    // (start-pipeline-execution) — no manual `python3 pipeline_def.py upsert` step.
    //
    // The Lambda needs the SageMaker Python SDK v3 (sagemaker.core / sagemaker.mlops /
    // sagemaker.train / sagemaker.serve), which pipeline_def.py imports. We bundle it
    // into the asset via pip (the stock PYTHON_3_12 runtime has only boto3). The upsert
    // is control-plane only — it builds + registers the definition and never starts an
    // execution, so training stays an explicit, human-triggered action.
    //
    // Pass the stack's deploy region through so the SDK upsert targets THIS region
    // (pipeline_def.py defaults to us-east-2; do not rely on that default here).
    const deployRegion =
      (this.node.tryGetContext("region") as string) ||
      process.env.CDK_DEFAULT_REGION ||
      cdk.Aws.REGION;

    const upsertFn = new lambda.Function(this, "PipelineUpsertFn", {
      functionName: "auto-heal-cosmos3-pipeline-upsert",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "upsert_handler.handler",
      // The SageMaker SDK v3 definition build is pure Python (no GPU); give it room
      // and time for the pip-installed import graph + the CreatePipeline call.
      timeout: cdk.Duration.minutes(10),
      memorySize: 1024,
      logRetention: logs.RetentionDays.TWO_WEEKS,
      // The finetune/ dir holds pipeline_def.py + upsert_handler.py + config.yaml.
      // Bundle it and pip-install the SageMaker SDK v3 into the asset (pure-Python,
      // so no platform wheel pinning is needed, unlike the viewer cryptography lambda).
      code: lambda.Code.fromAsset(
        path.join(__dirname, "..", "..", "src", "cloud", "training", "finetune"),
        {
          bundling: {
            image: lambda.Runtime.PYTHON_3_12.bundlingImage,
            command: [
              "bash",
              "-c",
              [
                // SDK v3 pulls in sagemaker-core + sagemaker-mlops as deps.
                "pip install 'sagemaker>=3,<4' pyyaml -t /asset-output",
                // Ship only what the handler imports at deploy time; exclude the
                // training-container-only trainer/eval deps and local caches.
                "cp -au upsert_handler.py pipeline_def.py config.yaml /asset-output",
              ].join(" && "),
            ],
          },
        }
      ),
    });

    // The upsert builds the pipeline with the MLOps role as the steps' execution role,
    // so the Lambda must be allowed to PassRole it. Scope PassRole to that one role and
    // gate it on the sagemaker service (the only consumer).
    upsertFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["iam:PassRole"],
        resources: [role.roleArn],
        conditions: {
          StringEquals: { "iam:PassedToService": "sagemaker.amazonaws.com" },
        },
      })
    );
    // Pipeline control-plane: create/update/describe on deploy, delete on destroy.
    // SageMaker pipeline names are not ARN-scopable for Create (the resource does not
    // exist yet), so these are account/region-wide on the pipeline resource type.
    upsertFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "sagemaker:CreatePipeline",
          "sagemaker:UpdatePipeline",
          "sagemaker:DescribePipeline",
          "sagemaker:DeletePipeline",
          "sagemaker:ListTags",
          "sagemaker:AddTags",
        ],
        resources: [
          `arn:aws:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:pipeline/auto-heal-cosmos3-training`,
        ],
      })
    );

    const upsertProvider = new cr.Provider(this, "PipelineUpsertProvider", {
      onEventHandler: upsertFn,
    });
    const pipelineResource = new cdk.CustomResource(this, "Cosmos3TrainingPipeline", {
      serviceToken: upsertProvider.serviceToken,
      properties: {
        RoleArn: role.roleArn,
        Region: deployRegion,
        Bucket: bucket,
        Version: "v1",
      },
    });
    // The pipeline references the MLOps role as its steps' execution role and feeds the
    // model package group, so register it only after both exist.
    pipelineResource.node.addDependency(role);
    pipelineResource.node.addDependency(pipelinePolicy);
    pipelineResource.node.addDependency(mpg);

    new cdk.CfnOutput(this, "PipelineName", {
      value: "auto-heal-cosmos3-training",
      description: "Registered at deploy time — start it with the StartPipelineCommand output",
    });
    new cdk.CfnOutput(this, "StartPipelineCommand", {
      value:
        "aws sagemaker start-pipeline-execution " +
        "--pipeline-name auto-heal-cosmos3-training " +
        `--region ${deployRegion}`,
      description: "Operator command to START a training run (pipeline is already registered)",
    });

    new cdk.CfnOutput(this, "StudioDomainId", { value: domain.attrDomainId });
    new cdk.CfnOutput(this, "MlopsRoleArn", { value: role.roleArn });
    new cdk.CfnOutput(this, "StudioRoleArn", { value: studioRole.roleArn });
    new cdk.CfnOutput(this, "ModelPackageGroup", { value: "auto-heal-cosmos3-planner" });
    new cdk.CfnOutput(this, "StudioUrl", {
      value: `https://${cdk.Aws.REGION}.console.aws.amazon.com/sagemaker/home?region=${cdk.Aws.REGION}#/studio/`,
      description: "Open SageMaker Studio to view the pipeline DAG + Model Registry",
    });
  }
}
