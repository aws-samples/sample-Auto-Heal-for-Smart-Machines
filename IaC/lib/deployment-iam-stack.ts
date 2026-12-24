import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";
import { cfnExecStatements, packStatements } from "./cfn-exec-statements";

/**
 * DeploymentIamStack: the IAM an account administrator creates ONCE so the solution can
 * be installed without an administrator identity.
 *
 *  1. auto-heal-permissions-boundary: the permissions boundary CDK attaches to every role
 *     the stacks create (deploy.sh --permissions-boundary). It caps each role at the
 *     services the solution uses and forbids IAM changes; each role's own policy stays
 *     least-privilege.
 *  2. auto-heal-cfn-execution[-N]: the CloudFormation execution policies for the CDK bootstrap
 *     (cdk bootstrap --cloudformation-execution-policies), replacing the default
 *     AdministratorAccess. They grant the exact handler actions of the resource types the
 *     stacks create (see cfn-exec-statements.ts), and create or change only project-named
 *     roles that carry the boundary.
 *  3. auto-heal-deployer: the policy for the person or CI identity that runs deploy.sh,
 *     register-robot.sh, verify-robot.sh, build-and-push.sh and cleanup.sh. It assumes the
 *     CDK bootstrap roles and makes the few direct AWS CLI calls those scripts make.
 *
 * It uses no CDK assets and no bootstrap, so an administrator deploys it with plain
 * CloudFormation: scripts/setup-deployment-iam.sh. See docs/iam/README.md.
 */

export const BOUNDARY_POLICY_NAME = "auto-heal-permissions-boundary";
export const CFN_EXEC_POLICY_NAME = "auto-heal-cfn-execution";
/** Fixed so that a smaller permission set never deletes a policy the CDK role still has. */
export const CFN_EXEC_POLICY_COUNT = 10;
export const DEPLOYER_POLICY_NAME = "auto-heal-deployer";

/** Stacks of the solution; CloudFormation names their unnamed roles <stack>-<id>-<suffix>. */
export const SOLUTION_STACKS = [
  "NetworkStack", "SharedStorageStack", "GreengrassStack", "IotRuleStack", "StatusBusStack",
  "KvsStack", "KnowledgeBaseStack", "ViewerStack", "WebrtcStack", "DetectStack", "AgenticStack",
  "Cosmos3SageMakerStack", "TrainingStack", "ObservabilityStack", "SageMakerMlopsStack",
  "IsaacSimStack", "CosmosTransferStack", "EdgeFullDeploy",
];

/**
 * Services the solution's roles call. The boundary allows these and nothing else; the
 * test in IaC/test/deployment-iam.test.ts checks every action of every synthesized role
 * (and of the AWS managed policies they attach) against this list.
 */
export const ROLE_SERVICES = [
  "aoss", "autoscaling", "bedrock", "bedrock-agentcore", "cloudfront", "cloudwatch",
  "cognito-identity", "cognito-idp", "dynamodb", "ec2", "ec2messages", "ecr", "execute-api",
  "iot", "kinesisvideo", "lambda", "logs", "s3", "sagemaker", "secretsmanager",
  "ssm", "ssmmessages", "xray",
];

const SERVICE_LINKED_ROLE_SERVICES = [
  "elasticloadbalancing.amazonaws.com", "autoscaling.amazonaws.com",
  "observability.aoss.amazonaws.com", "ops.apigateway.amazonaws.com",
  "vpcorigin.cloudfront.amazonaws.com", "network.bedrock-agentcore.amazonaws.com",
  // AWS::XRay::TransactionSearchConfig turns on Application Signals discovery.
  "application-signals.cloudwatch.amazonaws.com",
];

export class DeploymentIamStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, { ...props, synthesizer: new cdk.BootstraplessSynthesizer() });

    const { PARTITION, ACCOUNT_ID, REGION } = cdk.Aws;
    const iamArn = (resource: string) => `arn:${PARTITION}:iam::${ACCOUNT_ID}:${resource}`;
    const boundaryArn = iamArn(`policy/${BOUNDARY_POLICY_NAME}`);
    const setupPolicyArns = [BOUNDARY_POLICY_NAME, `${CFN_EXEC_POLICY_NAME}*`, DEPLOYER_POLICY_NAME].map(
      (n) => iamArn(`policy/${n}`)
    );
    // Roles and policies the stacks may create: fixed auto-heal names, the Greengrass token
    // exchange role, and CloudFormation-generated names prefixed with a solution stack name.
    const named = (kind: string) => [
      iamArn(`${kind}/auto-heal-*`), iamArn(`${kind}/AutoHeal-*`),
      ...SOLUTION_STACKS.map((s) => iamArn(`${kind}/${s}-*`)),
    ];
    const solutionRoles = [...named("role"), iamArn("role/GreengrassV2CoreDeviceRole")];
    const cdkRole = (r: string) => iamArn(`role/cdk-hnb659fds-${r}-role-${ACCOUNT_ID}-${REGION}`);

    // ------------------------------------------------------------ 1. permissions boundary
    new iam.ManagedPolicy(this, "PermissionsBoundary", {
      managedPolicyName: BOUNDARY_POLICY_NAME,
      description: "auto-heal: ceiling for every role the solution creates",
      statements: [
        // A boundary is a ceiling, not a grant: each role's own policy stays least-privilege.
        // Service-level wildcards keep it valid as the stacks change. For production, narrow
        // it to the actions the roles' policies use (IaC/test/deployment-iam.test.ts lists them).
        new iam.PolicyStatement({
          sid: "SolutionServices",
          actions: ROLE_SERVICES.map((s) => `${s}:*`),
          resources: ["*"],
        }),
        // Roles hand other solution roles to services (jobs, rules, activations); nothing else in IAM.
        new iam.PolicyStatement({ sid: "PassSolutionRoles", actions: ["iam:PassRole"], resources: solutionRoles }),
        // Needs no permission, but listed so an explicit boundary does not hide it.
        new iam.PolicyStatement({ sid: "CallerIdentity", actions: ["sts:GetCallerIdentity"], resources: ["*"] }),
      ],
    });

    // ------------------------------------------------------ 2. CloudFormation execution
    const baseExecStatements = [
        // IAM, S3 listing and the guard rails; every other service gets the exact actions
        // CloudFormation needs for the stacks' resource types (cfnExecStatements below).
        new iam.PolicyStatement({
          sid: "S3ReadNoResource",
          actions: ["s3:ListAllMyBuckets", "s3:GetBucketLocation"],
          resources: ["*"],
        }),
        new iam.PolicyStatement({ sid: "IamRead", actions: ["iam:Get*", "iam:List*"], resources: ["*"] }),
        // Create or change a solution role only when it carries the boundary.
        new iam.PolicyStatement({
          sid: "SolutionRolesWithBoundary",
          actions: [
            "iam:CreateRole", "iam:PutRolePolicy", "iam:DeleteRolePolicy",
            "iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:PutRolePermissionsBoundary",
          ],
          resources: solutionRoles,
          conditions: { StringEquals: { "iam:PermissionsBoundary": boundaryArn } },
        }),
        // These actions do not support the iam:PermissionsBoundary condition key.
        new iam.PolicyStatement({
          sid: "SolutionRolesLifecycle",
          actions: [
            "iam:DeleteRole", "iam:UpdateRole", "iam:UpdateRoleDescription", "iam:UpdateAssumeRolePolicy",
            "iam:TagRole", "iam:UntagRole", "iam:PassRole",
          ],
          resources: solutionRoles,
        }),
        new iam.PolicyStatement({
          sid: "SolutionInstanceProfiles",
          actions: [
            "iam:CreateInstanceProfile", "iam:DeleteInstanceProfile", "iam:AddRoleToInstanceProfile",
            "iam:RemoveRoleFromInstanceProfile", "iam:TagInstanceProfile", "iam:UntagInstanceProfile",
          ],
          resources: named("instance-profile"),
        }),
        new iam.PolicyStatement({
          sid: "SolutionManagedPolicies",
          actions: [
            "iam:CreatePolicy", "iam:DeletePolicy", "iam:CreatePolicyVersion", "iam:DeletePolicyVersion",
            "iam:SetDefaultPolicyVersion", "iam:TagPolicy", "iam:UntagPolicy",
          ],
          resources: named("policy"),
        }),
        new iam.PolicyStatement({
          sid: "ServiceLinkedRoles",
          actions: ["iam:CreateServiceLinkedRole"],
          resources: [iamArn("role/aws-service-role/*")],
          conditions: { StringEquals: { "iam:AWSServiceName": SERVICE_LINKED_ROLE_SERVICES } },
        }),
        // Never let a stack edit the setup policies, remove a boundary or create users.
        new iam.PolicyStatement({
          sid: "DenySetupPolicyChanges",
          effect: iam.Effect.DENY,
          actions: [
            "iam:CreatePolicyVersion", "iam:DeletePolicy", "iam:DeletePolicyVersion", "iam:SetDefaultPolicyVersion",
          ],
          resources: setupPolicyArns,
        }),
        new iam.PolicyStatement({
          sid: "DenyEscalation",
          effect: iam.Effect.DENY,
          actions: [
            "iam:DeleteRolePermissionsBoundary", "iam:CreateUser", "iam:CreateAccessKey",
            "iam:CreateLoginProfile", "iam:AttachUserPolicy", "iam:PutUserPolicy",
            "iam:AttachGroupPolicy", "iam:PutGroupPolicy",
          ],
          resources: ["*"],
        }),
    ];

    // Exact handler actions per resource type (lib/cfn-exec-permissions.json), split across
    // a fixed number of managed policies auto-heal-cfn-execution[-2..N] to stay under the
    // IAM managed-policy size limit; cdk bootstrap attaches all of them. The guard rails and
    // the IAM statements they restrict stay together in auto-heal-cfn-execution.
    const pinned = new Set(["SolutionRolesWithBoundary", "SolutionManagedPolicies", "DenySetupPolicyChanges", "DenyEscalation"]);
    const execPolicyNames: string[] = [];
    packStatements(
      baseExecStatements.filter((s) => pinned.has(s.sid!)),
      [...baseExecStatements.filter((s) => !pinned.has(s.sid!)), ...cfnExecStatements(SOLUTION_STACKS)],
      CFN_EXEC_POLICY_COUNT,
      () => new iam.PolicyStatement({ sid: "Reserved", effect: iam.Effect.DENY, actions: ["iam:CreateUser"], resources: ["*"] }),
    ).forEach((statements, i) => {
      const name = i === 0 ? CFN_EXEC_POLICY_NAME : `${CFN_EXEC_POLICY_NAME}-${i + 1}`;
      execPolicyNames.push(name);
      new iam.ManagedPolicy(this, i === 0 ? "CfnExecutionPolicy" : `CfnExecutionPolicy${i + 1}`, {
        managedPolicyName: name,
        description: "auto-heal: what CloudFormation may create for the CDK stacks",
        statements,
      });
    });

    // --------------------------------------------------------------------- 3. deployer
    const sm = (r: string) => `arn:${PARTITION}:sagemaker:${REGION}:${ACCOUNT_ID}:${r}`;
    const sagemakerDomainTag = {
      StringLike: { "aws:ResourceTag/ManagedByAmazonSageMakerResource": sm("domain/*") },
    };
    new iam.ManagedPolicy(this, "DeployerPolicy", {
      managedPolicyName: DEPLOYER_POLICY_NAME,
      description: "auto-heal: run deploy.sh, register-robot.sh, verify-robot.sh, build-and-push.sh, cleanup.sh",
      statements: [
        new iam.PolicyStatement({
          sid: "CdkBootstrapRoles",
          actions: ["sts:AssumeRole"],
          resources: ["deploy", "file-publishing", "image-publishing", "lookup"].map(cdkRole),
        }),
        new iam.PolicyStatement({
          sid: "Stacks",
          actions: [
            "cloudformation:DescribeStacks", "cloudformation:DescribeStackEvents",
            "cloudformation:DescribeStackResources", "cloudformation:DeleteStack",
          ],
          resources: [
            ...SOLUTION_STACKS.map((s) => `arn:${PARTITION}:cloudformation:${REGION}:${ACCOUNT_ID}:stack/${s}*/*`),
            `arn:${PARTITION}:cloudformation:${REGION}:${ACCOUNT_ID}:stack/CDKToolkit/*`,
          ],
        }),
        // cleanup.sh deletes stacks; CloudFormation runs the delete as the stack's execution role.
        new iam.PolicyStatement({
          sid: "PassCfnExecRole",
          actions: ["iam:PassRole"],
          resources: [cdkRole("cfn-exec")],
          conditions: { StringEquals: { "iam:PassedToService": "cloudformation.amazonaws.com" } },
        }),
        new iam.PolicyStatement({
          sid: "PassRobotSsmRole",
          actions: ["iam:PassRole"],
          resources: [iamArn(`role/AutoHeal-SSMServiceRole-${REGION}`)],
          conditions: { StringEquals: { "iam:PassedToService": "ssm.amazonaws.com" } },
        }),
        new iam.PolicyStatement({
          sid: "ReadSetupIam",
          actions: ["iam:GetRole", "iam:ListRoleTags", "iam:GetPolicy"],
          resources: [iamArn("role/GreengrassV2CoreDeviceRole"), iamArn(`policy/${BOUNDARY_POLICY_NAME}`)],
        }),
        new iam.PolicyStatement({
          sid: "Secrets",
          actions: [
            "secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue",
            "secretsmanager:CreateSecret", "secretsmanager:DeleteSecret", "secretsmanager:TagResource",
          ],
          resources: [`arn:${PARTITION}:secretsmanager:${REGION}:${ACCOUNT_ID}:secret:auto-heal/*`],
        }),
        new iam.PolicyStatement({
          sid: "Parameters",
          actions: ["ssm:GetParameter", "ssm:GetParametersByPath", "ssm:DeleteParameter"],
          resources: [`arn:${PARTITION}:ssm:${REGION}:${ACCOUNT_ID}:parameter/auto-heal/*`],
        }),
        new iam.PolicyStatement({
          sid: "RobotSsm",
          actions: ["ssm:SendCommand"],
          resources: [
            `arn:${PARTITION}:ssm:${REGION}::document/AWS-RunShellScript`,
            `arn:${PARTITION}:ssm:${REGION}:${ACCOUNT_ID}:managed-instance/*`,
          ],
        }),
        new iam.PolicyStatement({
          sid: "RobotSsmManagedInstance",
          actions: ["ssm:DeregisterManagedInstance"],
          resources: [`arn:${PARTITION}:ssm:${REGION}:${ACCOUNT_ID}:managed-instance/*`],
        }),
        // These SSM calls have no resource-level permissions.
        new iam.PolicyStatement({
          sid: "RobotSsmNoResource",
          actions: [
            "ssm:CreateActivation", "ssm:DeleteActivation", "ssm:DescribeActivations",
            "ssm:DescribeInstanceInformation", "ssm:GetCommandInvocation", "ssm:AddTagsToResource",
          ],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          sid: "RobotIdentity",
          actions: [
            "iot:DescribeThing", "iot:ListThingPrincipals", "iot:AttachThingPrincipal", "iot:DetachThingPrincipal",
            "iot:GetPolicy", "iot:AttachPolicy", "iot:DetachPolicy", "iot:ListAttachedPolicies",
            "iot:UpdateCertificate", "iot:DeleteCertificate", "iot:DescribeRoleAlias",
          ],
          resources: ["thing/*", "policy/*", "cert/*", "rolealias/*"].map(
            (r) => `arn:${PARTITION}:iot:${REGION}:${ACCOUNT_ID}:${r}`
          ),
        }),
        new iam.PolicyStatement({
          sid: "RobotIdentityNoResource",
          actions: ["iot:CreateKeysAndCertificate", "iot:DescribeEndpoint"],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          sid: "ModelImage",
          actions: [
            "ecr:CreateRepository", "ecr:DescribeRepositories", "ecr:DescribeImages", "ecr:DeleteRepository",
            "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
            "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
          ],
          resources: [
            `arn:${PARTITION}:ecr:${REGION}:${ACCOUNT_ID}:repository/auto-heal/*`,
            `arn:${PARTITION}:ecr:${REGION}:${ACCOUNT_ID}:repository/cdk-hnb659fds-container-assets-*`,
          ],
        }),
        new iam.PolicyStatement({ sid: "EcrAuth", actions: ["ecr:GetAuthorizationToken"], resources: ["*"] }),
        // Preflight checks (VPC/EIP quotas, GPU capacity, AZs) and the sim hosts' key pair.
        new iam.PolicyStatement({
          sid: "Preflight",
          actions: [
            "ec2:DescribeVpcs", "ec2:DescribeSubnets", "ec2:DescribeAvailabilityZones",
            "ec2:DescribeInstanceTypes", "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeKeyPairs",
            "ec2:DescribeSecurityGroups", "servicequotas:GetServiceQuota",
            "servicequotas:GetAWSDefaultServiceQuota", "servicequotas:ListServiceQuotas",
          ],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          sid: "SimKeyPair",
          actions: ["ec2:CreateKeyPair", "ec2:CreateTags"],
          resources: [`arn:${PARTITION}:ec2:${REGION}:${ACCOUNT_ID}:key-pair/auto-heal-*`],
        }),
        // cleanup.sh: what SageMaker leaves behind outside CloudFormation.
        new iam.PolicyStatement({
          sid: "CleanupSageMaker",
          actions: [
            "sagemaker:DescribeEndpoint", "sagemaker:DeleteEndpoint", "sagemaker:DescribePipeline",
            "sagemaker:DeletePipeline", "sagemaker:ListModelPackages", "sagemaker:DeleteModelPackage",
            "sagemaker:DescribeDomain", "sagemaker:DeleteApp", "sagemaker:DeleteSpace",
          ],
          resources: [
            sm("endpoint/cosmos3-nano-realtime"), sm("pipeline/auto-heal-cosmos3-training"),
            sm("model-package-group/auto-heal-cosmos3-planner"), sm("model-package/auto-heal-cosmos3-planner/*"),
            sm("domain/*"), sm("app/*"), sm("space/*"),
          ],
        }),
        new iam.PolicyStatement({
          sid: "CleanupSageMakerList",
          actions: ["sagemaker:ListDomains", "sagemaker:ListApps", "sagemaker:ListSpaces"],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          sid: "CleanupStudioNetwork",
          actions: [
            "ec2:RevokeSecurityGroupIngress", "ec2:RevokeSecurityGroupEgress", "ec2:DeleteSecurityGroup",
            "elasticfilesystem:DeleteMountTarget", "elasticfilesystem:DeleteFileSystem",
          ],
          resources: [
            `arn:${PARTITION}:ec2:${REGION}:${ACCOUNT_ID}:security-group/*`,
            `arn:${PARTITION}:elasticfilesystem:${REGION}:${ACCOUNT_ID}:file-system/*`,
          ],
          conditions: sagemakerDomainTag,
        }),
        new iam.PolicyStatement({
          sid: "CleanupStudioNetworkRead",
          actions: ["elasticfilesystem:DescribeMountTargets", "elasticfilesystem:DescribeFileSystems"],
          resources: [`arn:${PARTITION}:elasticfilesystem:${REGION}:${ACCOUNT_ID}:file-system/*`],
        }),
        new iam.PolicyStatement({
          sid: "CleanupBuckets",
          actions: [
            "s3:ListBucket", "s3:ListBucketVersions", "s3:GetBucketLocation", "s3:DeleteObject",
            "s3:DeleteObjectVersion", "s3:DeleteBucket",
          ],
          resources: [
            `arn:${PARTITION}:s3:::auto-heal-*`, `arn:${PARTITION}:s3:::auto-heal-*/*`,
            `arn:${PARTITION}:s3:::cdk-hnb659fds-assets-${ACCOUNT_ID}-${REGION}`,
            `arn:${PARTITION}:s3:::cdk-hnb659fds-assets-${ACCOUNT_ID}-${REGION}/*`,
          ],
        }),
        new iam.PolicyStatement({
          sid: "CleanupLogs",
          actions: ["logs:DeleteLogGroup"],
          resources: [`arn:${PARTITION}:logs:${REGION}:${ACCOUNT_ID}:log-group:/auto-heal/*`],
        }),
        new iam.PolicyStatement({ sid: "CleanupLogsList", actions: ["logs:DescribeLogGroups"], resources: ["*"] }),
      ],
    });

    new cdk.CfnOutput(this, "PermissionsBoundaryName", { value: BOUNDARY_POLICY_NAME });
    new cdk.CfnOutput(this, "CfnExecutionPolicyArns", {
      value: execPolicyNames.map((n) => iamArn(`policy/${n}`)).join(","),
      description: "Pass as cdk bootstrap --cloudformation-execution-policies (comma-separated)",
    });
    new cdk.CfnOutput(this, "DeployerPolicyArn", { value: iamArn(`policy/${DEPLOYER_POLICY_NAME}`) });
  }
}
