import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { AWS_DLC_ACCOUNT } from "./sagemaker-endpoint-role";

/**
 * Customer-managed, least-privilege policies for the MLOps stack, replacing
 * AmazonSageMakerFullAccess.
 *
 *  - Pipeline role: SageMaker Pipelines runs the pipeline with it, and the pipeline passes
 *    it to the processing and training jobs it starts. It can start and watch only those
 *    jobs, register only into the planner model package group, pull only the PyTorch DLC
 *    images, and read/write only the training bucket and the SageMaker SDK default bucket
 *    (where the SDK stages step code and the training job writes model.tar.gz).
 *  - Studio role: the Studio user profile's execution role. It can view and run this one
 *    pipeline, approve or reject packages in the planner group, read job status and logs,
 *    read the training bucket, use the SDK default bucket, and manage its own Studio apps
 *    and spaces in this domain.
 */
export interface MlopsPolicyProps {
  readonly pipelineName: string;
  readonly modelPackageGroupName: string;
  readonly trainingBucket: string;
}

const sm = (resource: string) =>
  `arn:${cdk.Aws.PARTITION}:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:${resource}`;
const logGroup = (name: string) =>
  `arn:${cdk.Aws.PARTITION}:logs:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:log-group:${name}`;
const bucketArns = (bucket: string) => [
  `arn:${cdk.Aws.PARTITION}:s3:::${bucket}`,
  `arn:${cdk.Aws.PARTITION}:s3:::${bucket}/*`,
];
/** The SageMaker Python SDK's default bucket. */
const sdkDefaultBucket = () => `sagemaker-${cdk.Aws.REGION}-${cdk.Aws.ACCOUNT_ID}`;
/** Jobs the pipeline starts are named pipelines-<execution>-<step>-<hash>; manual runs use ah-*. */
const JOB_NAME_PATTERNS = ["pipelines-*", "ah-*"];

export function pipelineRolePolicy(scope: cdk.Stack, id: string, role: iam.IRole, props: MlopsPolicyProps): iam.ManagedPolicy {
  const jobs = (type: string) => JOB_NAME_PATTERNS.map((p) => sm(`${type}/${p}`));
  return new iam.ManagedPolicy(scope, id, {
    description: "auto-heal MLOps pipeline and job role (least privilege)",
    roles: [role],
    statements: [
      new iam.PolicyStatement({
        sid: "RunPipelineJobs",
        actions: [
          "sagemaker:CreateProcessingJob", "sagemaker:DescribeProcessingJob", "sagemaker:StopProcessingJob",
          "sagemaker:CreateTrainingJob", "sagemaker:DescribeTrainingJob", "sagemaker:StopTrainingJob",
          "sagemaker:AddTags", "sagemaker:ListTags",
        ],
        resources: [...jobs("processing-job"), ...jobs("training-job")],
      }),
      new iam.PolicyStatement({
        sid: "RegisterAdapter",
        actions: [
          "sagemaker:CreateModelPackage", "sagemaker:DescribeModelPackage",
          "sagemaker:DescribeModelPackageGroup", "sagemaker:AddTags", "sagemaker:ListTags",
        ],
        resources: [
          sm(`model-package-group/${props.modelPackageGroupName}`),
          sm(`model-package/${props.modelPackageGroupName}/*`),
        ],
      }),
      new iam.PolicyStatement({
        sid: "ReadOwnPipeline",
        actions: ["sagemaker:DescribePipeline", "sagemaker:DescribePipelineExecution",
          "sagemaker:ListPipelineExecutionSteps"],
        resources: [sm(`pipeline/${props.pipelineName}`), sm(`pipeline/${props.pipelineName}/execution/*`)],
      }),
      // The pipeline hands this same role to the jobs it starts.
      new iam.PolicyStatement({
        sid: "PassRoleToJobs",
        actions: ["iam:PassRole"],
        resources: [role.roleArn],
        conditions: { StringEquals: { "iam:PassedToService": "sagemaker.amazonaws.com" } },
      }),
      new iam.PolicyStatement({
        sid: "PullTrainingImages",
        actions: ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
        resources: [`arn:${cdk.Aws.PARTITION}:ecr:${cdk.Aws.REGION}:${AWS_DLC_ACCOUNT}:repository/pytorch-training`],
      }),
      // GetAuthorizationToken has no resource-level permissions.
      new iam.PolicyStatement({ sid: "EcrAuth", actions: ["ecr:GetAuthorizationToken"], resources: ["*"] }),
      new iam.PolicyStatement({
        sid: "Data",
        actions: [
          "s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:DeleteObject",
          // build_dataset.py tags each dataset object data-classification=training.
          "s3:PutObjectTagging", "s3:GetObjectTagging",
        ],
        resources: bucketArns(props.trainingBucket),
      }),
      new iam.PolicyStatement({
        sid: "SdkDefaultBucket",
        actions: ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:GetBucketLocation"],
        resources: bucketArns(sdkDefaultBucket()),
      }),
      new iam.PolicyStatement({
        sid: "JobLogs",
        actions: ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"],
        resources: ["/aws/sagemaker/ProcessingJobs", "/aws/sagemaker/TrainingJobs"].flatMap((g) => [
          logGroup(g), `${logGroup(g)}:*`,
        ]),
      }),
      // PutMetricData has no resource-level permissions; limit it to SageMaker namespaces.
      new iam.PolicyStatement({
        sid: "JobMetrics",
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
        conditions: { StringLike: { "cloudwatch:namespace": "/aws/sagemaker/*" } },
      }),
      // Endpoint discovery for the eval step (no hardcoded endpoints).
      new iam.PolicyStatement({
        sid: "ReadConfig",
        actions: ["ssm:GetParameter", "ssm:GetParameters"],
        resources: [`arn:${cdk.Aws.PARTITION}:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/*`],
      }),
    ],
  });
}

export function studioRolePolicy(
  scope: cdk.Stack, id: string, role: iam.IRole, props: MlopsPolicyProps & { domainId: string }
): iam.ManagedPolicy {
  const jobs = (type: string) => JOB_NAME_PATTERNS.map((p) => sm(`${type}/${p}`));
  const d = props.domainId;
  return new iam.ManagedPolicy(scope, id, {
    description: "auto-heal SageMaker Studio user role (least privilege)",
    roles: [role],
    statements: [
      new iam.PolicyStatement({
        sid: "OwnStudioAppsAndSpaces",
        actions: [
          "sagemaker:CreateApp", "sagemaker:DeleteApp", "sagemaker:DescribeApp",
          "sagemaker:CreateSpace", "sagemaker:UpdateSpace", "sagemaker:DeleteSpace", "sagemaker:DescribeSpace",
          "sagemaker:DescribeDomain", "sagemaker:DescribeUserProfile", "sagemaker:AddTags", "sagemaker:ListTags",
        ],
        resources: [sm(`domain/${d}`), sm(`user-profile/${d}/*`), sm(`app/${d}/*`), sm(`space/${d}/*`)],
      }),
      new iam.PolicyStatement({
        sid: "ViewAndRunPipeline",
        actions: [
          "sagemaker:DescribePipeline", "sagemaker:DescribePipelineDefinitionForExecution",
          "sagemaker:DescribePipelineExecution", "sagemaker:ListPipelineExecutions",
          "sagemaker:ListPipelineExecutionSteps", "sagemaker:ListPipelineParametersForExecution",
          "sagemaker:StartPipelineExecution", "sagemaker:StopPipelineExecution",
          "sagemaker:RetryPipelineExecution", "sagemaker:ListTags",
        ],
        resources: [sm(`pipeline/${props.pipelineName}`), sm(`pipeline/${props.pipelineName}/execution/*`)],
      }),
      new iam.PolicyStatement({
        sid: "ReviewAdapters",
        actions: [
          "sagemaker:DescribeModelPackageGroup", "sagemaker:DescribeModelPackage",
          "sagemaker:UpdateModelPackage", "sagemaker:ListTags",
        ],
        resources: [
          sm(`model-package-group/${props.modelPackageGroupName}`),
          sm(`model-package/${props.modelPackageGroupName}/*`),
        ],
      }),
      new iam.PolicyStatement({
        sid: "ViewJobs",
        actions: ["sagemaker:DescribeProcessingJob", "sagemaker:DescribeTrainingJob", "sagemaker:ListTags"],
        resources: [...jobs("processing-job"), ...jobs("training-job")],
      }),
      // List and search calls the Studio UI makes; they have no resource-level permissions.
      new iam.PolicyStatement({
        sid: "StudioListViews",
        actions: [
          "sagemaker:ListApps", "sagemaker:ListSpaces", "sagemaker:ListDomains", "sagemaker:ListUserProfiles",
          "sagemaker:ListPipelines", "sagemaker:ListModelPackageGroups", "sagemaker:ListModelPackages",
          "sagemaker:ListProcessingJobs", "sagemaker:ListTrainingJobs", "sagemaker:Search",
          "sagemaker:GetSagemakerServicecatalogPortfolioStatus",
        ],
        resources: ["*"],
      }),
      new iam.PolicyStatement({
        sid: "ReadJobLogs",
        actions: ["logs:DescribeLogStreams", "logs:GetLogEvents", "logs:FilterLogEvents"],
        resources: ["/aws/sagemaker/ProcessingJobs", "/aws/sagemaker/TrainingJobs"].map(
          (g) => `${logGroup(g)}:*`
        ),
      }),
      // Studio apps write their own logs.
      new iam.PolicyStatement({
        sid: "StudioLogs",
        actions: ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"],
        resources: [logGroup("/aws/sagemaker/studio"), `${logGroup("/aws/sagemaker/studio")}:*`],
      }),
      new iam.PolicyStatement({
        sid: "ReadArtifacts",
        actions: ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
        resources: bucketArns(props.trainingBucket),
      }),
      // The SageMaker Python SDK in a Studio notebook stages files in its default bucket.
      new iam.PolicyStatement({
        sid: "SdkDefaultBucket",
        actions: ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:GetBucketLocation"],
        resources: bucketArns(sdkDefaultBucket()),
      }),
    ],
  });
}
