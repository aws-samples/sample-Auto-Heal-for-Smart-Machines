import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";

/** AWS Deep Learning Containers registry account (hosts the SageMaker inference images). */
export const AWS_DLC_ACCOUNT = "763104351884";

export interface EndpointExecutionPolicyProps {
  /** Endpoint the role serves: scopes the CloudWatch Logs permissions to its log group. */
  readonly endpointName: string;
  /** ECR repositories (in the AWS DLC account) whose images the model container pulls. */
  readonly dlcRepositories?: string[];
  /** Other ECR repository ARNs the model container pulls from (e.g. an image in this account). */
  readonly repositoryArns?: string[];
  /** S3 object ARNs the endpoint reads model artifacts from (optional). */
  readonly modelObjectArns?: string[];
  /** S3 bucket ARNs to allow ListBucket on, for prefix-style model data (optional). */
  readonly modelBucketArns?: string[];
}

/**
 * Least-privilege statements for a SageMaker real-time endpoint execution role: pull the
 * model image, write the endpoint's own logs and metrics, and read its model artifacts.
 * Replaces AmazonSageMakerFullAccess, which also grants every SageMaker action and broad
 * S3, ECR and IAM PassRole access the endpoint never uses.
 */
export function endpointExecutionStatements(props: EndpointExecutionPolicyProps): iam.PolicyStatement[] {
  if (!(props.dlcRepositories?.length || props.repositoryArns?.length)) {
    throw new Error("endpointExecutionStatements: pass dlcRepositories or repositoryArns");
  }
  const { REGION, ACCOUNT_ID, PARTITION } = cdk.Aws;
  const logGroup = `arn:${PARTITION}:logs:${REGION}:${ACCOUNT_ID}:log-group:/aws/sagemaker/Endpoints/${props.endpointName}`;
  const statements = [
    new iam.PolicyStatement({
      sid: "PullModelImage",
      actions: ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      resources: [
        ...(props.dlcRepositories ?? []).map(
          (repo) => `arn:${PARTITION}:ecr:${REGION}:${AWS_DLC_ACCOUNT}:repository/${repo}`
        ),
        ...(props.repositoryArns ?? []),
      ],
    }),
    // GetAuthorizationToken has no resource-level permissions.
    new iam.PolicyStatement({ sid: "EcrAuth", actions: ["ecr:GetAuthorizationToken"], resources: ["*"] }),
    new iam.PolicyStatement({
      sid: "EndpointLogs",
      actions: ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"],
      resources: [logGroup, `${logGroup}:*`],
    }),
    // PutMetricData has no resource-level permissions; limit it to the SageMaker namespaces.
    new iam.PolicyStatement({
      sid: "EndpointMetrics",
      actions: ["cloudwatch:PutMetricData"],
      resources: ["*"],
      conditions: { StringLike: { "cloudwatch:namespace": "/aws/sagemaker/*" } },
    }),
  ];
  if (props.modelObjectArns?.length) {
    statements.push(
      new iam.PolicyStatement({ sid: "ReadModelArtifacts", actions: ["s3:GetObject"], resources: props.modelObjectArns })
    );
  }
  if (props.modelBucketArns?.length) {
    statements.push(
      new iam.PolicyStatement({ sid: "ListModelBuckets", actions: ["s3:ListBucket"], resources: props.modelBucketArns })
    );
  }
  return statements;
}
