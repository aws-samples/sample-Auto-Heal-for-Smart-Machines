# Deployment IAM: install without an administrator identity

The installer does not need an administrator. An account administrator runs one script once;
after that, the person or CI role that installs the solution needs only the
`auto-heal-deployer` policy.

## What the setup creates

`scripts/setup-deployment-iam.sh` deploys the CloudFormation stack `AutoHealDeploymentIam`
(source: [`IaC/lib/deployment-iam-stack.ts`](../../IaC/lib/deployment-iam-stack.ts)) with three
customer-managed policies:

| Policy | Attached to | What it allows |
|---|---|---|
| `auto-heal-permissions-boundary` | Every IAM role the stacks create (`deploy.sh --permissions-boundary`) | The AWS services the solution's roles use, `iam:PassRole` on the solution's own roles, and nothing else in IAM. A role's own policy stays least-privilege; the boundary is the ceiling. |
| `auto-heal-cfn-execution`, `-2` … `-10` | The CDK bootstrap's CloudFormation execution role (`deploy.sh --cfn-exec-policy`), replacing the default `AdministratorAccess`. The actions are split over ten managed policies to fit IAM's size limit. The guard rails are always in `auto-heal-cfn-execution`. | The exact handler actions for the resource types the stacks use, with no service wildcards. They are limited to project ARNs where the names are known and to the deployment region elsewhere (see Notes). The policies create **only** project-named IAM roles (`auto-heal-*`, `AutoHeal-*`, `<StackName>-*`, `GreengrassV2CoreDeviceRole`), and only when they carry the boundary. They deny IAM users and access keys, removing a boundary, and editing the setup policies. |
| `auto-heal-deployer` | The identity that runs the scripts | Assume the four CDK bootstrap roles (deploy, file and image publishing, lookup), plus the direct AWS CLI calls that `deploy.sh`, `register-robot.sh`, `verify-robot.sh`, `build-and-push.sh` and `cleanup.sh` make: read and delete the solution's stacks, the `auto-heal/*` secrets and parameters, the robot's IoT certificate and SSM activation, the model image repository, the preflight quota and capacity checks, and the cleanup of what SageMaker leaves behind. It cannot create or change IAM, and cannot create stacks except through the CDK deploy role. |

`IaC/test/deployment-iam.test.ts` checks these policies against the code:
- The boundary covers every action of every synthesized role and of the AWS managed policies
  they attach.
- The execution policies allow every handler action of every resource type and grant no
  service wildcard. The test checks the actions only; it does not prove that each condition
  matches the requests a real deployment makes. A sandbox deploy is the proof.
- The deployer policy covers every AWS CLI call in the scripts.

Update the policies and the test together when a stack gains a service.

## Steps

1. **Administrator, once per account and region:**

   ```bash
   bash scripts/setup-deployment-iam.sh --region <region> [--attach-to-role <deployer-role>]
   ```

   The script deploys the three policies and CDK-bootstraps the account with the execution
   policy (the bootstrap creates IAM roles, so it runs as the administrator). The boundary is
   not given to the bootstrap: CDK would attach it to the CloudFormation execution role, which
   must create IAM roles and resources outside the boundary's services. On an account
   bootstrapped earlier with the default `AdministratorAccess`, this replaces that policy.

2. **Deployer** (with `auto-heal-deployer` only):

   ```bash
   ./deploy.sh --account <account> --region <region> \
     --permissions-boundary auto-heal-permissions-boundary \
     --cfn-exec-policy <CfnExecutionPolicyArns from the setup script's output>
   ```

   `--cfn-exec-policy` takes the comma-separated list of the `auto-heal-cfn-execution*`
   policy ARNs. The setup script prints the full command.

   `deploy.sh` finds the bootstrap from step 1 and skips it. If the account is not
   bootstrapped, `deploy.sh --cfn-exec-policy` stops and points to step 1.

## Notes

- **How the execution policies are scoped.** They grant no service-level wildcards. The
  actions are the create, read, update and delete handler permissions that AWS publishes for
  each resource type in the synthesized templates (`IaC/lib/cfn-exec-permissions.json`).
  To regenerate them after a stack gains a resource type, use
  `IaC/scripts/gen-cfn-exec-permissions.py`. A test fails and names any type that is missing.
  - S3, DynamoDB, Secrets Manager, SSM parameters, SNS, ECR, STS and Lambda functions are
    limited to project-named ARNs.
  - EFS deletes are limited to the SageMaker domain's file system
    (`ManagedByAmazonSageMakerResource` tag). Changes to existing EC2 instances (modify, stop,
    start, terminate, instance profile) are limited to instances whose
    `aws:cloudformation:stack-name` tag is a solution stack.
  - IAM is limited to project-named roles that carry the boundary.
  - KMS is allowed only through the services that use it (`kms:ViaService`). Grants are
    allowed only for AWS resources (`kms:GrantIsForAWSResource`). The stacks use AWS-owned
    keys; if you add a customer-managed key, add a statement scoped to that key's ARN.
  - Route 53 record changes are limited to OpenSearch Serverless endpoint names. Hosted
    zones can be created and associated only as private zones for VPCs in the deployment
    region (`route53:VPCs`); reading and deleting a zone is limited to hosted-zone ARNs.
  - Every change or delete of an existing resource is limited to resources CloudFormation
    created for a solution stack (`aws:ResourceTag/aws:cloudformation:stack-name`), when
    IAM accepts a resource tag for the action and CloudFormation puts its system tags on
    every resource type that uses it (`tagging.cloudFormationSystemTags` in the resource
    schema). Only CloudFormation can set `aws:cloudformation:*` tags. That covers 86 actions,
    among them deleting VPCs, subnets, security groups, load balancers, listeners, Cognito
    user pools and dashboards. The list is `_stackTagScoped` in `cfn-exec-permissions.json`.
    S3, DynamoDB, Secrets Manager, SSM, SNS, ECR, STS, KMS and EFS are left out of that list
    because the statements above already scope them more tightly.
  - CloudFront uses `Resource "*"` only for creates and lists, which have no resource type.
    Its other actions are limited to this account's distributions, origin access
    identities, response-headers policies, VPC origins and connection groups.
  - Handler actions for features no stack uses are left out. Examples: IAM Identity Center
    users, S3 metadata tables, DynamoDB Kinesis streaming, Lambda file systems, AgentCore
    workload identity templates, VPC Lattice traffic sources and Cognito Sync. The list is
    `FEATURE_GATED` in `IaC/lib/cfn-exec-statements.ts`. A test fails when a stack starts
    using one of these features.
  - Every other write is scoped per IAM resource type, from the Service Authorization
    Reference and the resource schemas (`_resourceScoping` in `cfn-exec-permissions.json`):
    - **Creates** need the `project = auto-heal` tag in the request (`aws:RequestTag`), for
      resource types that send their tags in the create call. `bin/app.ts` puts that tag on
      every resource (`IaC/lib/project-tags.ts`), and a test fails if a resource of such a
      type lacks it. For example, `ec2:CreateSecurityGroup` and `ec2:RunInstances` work
      only when the new security group or instance is tagged `project = auto-heal`.
    - **Changes to existing resources** (Authorize, Attach, Associate, Put, Register and so
      on) need the target to carry CloudFormation's `aws:cloudformation:stack-name` tag for
      a solution stack (`aws:ResourceTag`) when it is a resource type the stacks create.
      Only CloudFormation can set that tag. For example,
      `ec2:AuthorizeSecurityGroupIngress` works only on the solution's security groups.
    - **Tag writes** are allowed on such a stack resource, or when they add
      `project = auto-heal`. So are create-or-update calls (`cloudwatch:PutMetricAlarm`,
      `cloudwatch:PutDashboard`, `events:PutRule`), because an update need not send tags.
    - The other resource types an action touches are limited to their ARNs in this account
      and region: types CloudFormation does not tag (routes, launch templates, network
      interfaces, IoT things) and VPC parts that may belong to an adopted VPC (`-c vpcId`).
  - **Actions that keep `Resource "*"`** (statement `RegionalNoResourceType`, limited to the
    deployment region). The Service Authorization Reference gives them no resource type, so
    IAM accepts only `"*"`, or the reference does not list them. A test fails if any other
    write ends up here, or if this list misses one.
    - OpenSearch Serverless policies and VPC endpoints: `aoss:CreateAccessPolicy`,
      `aoss:UpdateAccessPolicy`, `aoss:DeleteAccessPolicy`, `aoss:CreateSecurityPolicy`,
      `aoss:UpdateSecurityPolicy`, `aoss:DeleteSecurityPolicy`, `aoss:CreateVpcEndpoint`,
      `aoss:UpdateVpcEndpoint`, `aoss:DeleteVpcEndpoint`.
    - CloudWatch Logs account-level settings: `logs:CreateLogDelivery`,
      `logs:PutResourcePolicy`, `logs:DeleteResourcePolicy`, `logs:PutIndexPolicy`,
      `logs:DeleteIndexPolicy`.
    - X-Ray and Application Signals (transaction search): `xray:UpdateIndexingRule`,
      `xray:UpdateTraceSegmentDestination`, `application-signals:StartDiscovery`.
    - Others with no resource type: `cognito-identity:SetIdentityPoolRoles`,
      `iot:SetV2LoggingOptions`, `elasticfilesystem:CreateFileSystem` (the SageMaker domain's
      home volume), `vpc-lattice:AssociateViaAWSService`.
    - Not in the reference (IAM may not know them): `apigateway:TagResource`,
      `apigateway:UntagResource`, `ec2:ModifySecurityGroupAttribute`,
      `ec2:ResetSecurityGroupAttribute`, `managed-fleets:CreateAutoScalingGroup`,
      `managed-fleets:UpdateAutoScalingGroup`, `managed-fleets:DeleteAutoScalingGroup`,
      `managed-fleets:RegisterAutoScalingGroup`, `managed-fleets:DeregisterAutoScalingGroup`.

    Reads (actions the reference marks read-only, and the folded `Describe*`, `List*` and
    `Get*` prefixes) also keep `Resource "*"` with the region condition; a test fails if a
    write lands among them. **Sample scope:** before production use, review these against
    what your deployment needs, and run one deploy, update and delete of every stack in a
    sandbox account with CloudTrail filtered for `AccessDenied` from the CloudFormation
    execution role.
  - `Describe*` and `List*` reads are folded into one prefix per service so the policies fit
    IAM's size limits. S3, Cognito user pools, AgentCore and SSM are not folded, because their
    list actions can read data (objects, users, agent memory, command output).
  - The number of execution policies is fixed at ten (the default quota of managed policies per role; it can be raised to 20), so updating the setup stack never
    deletes a policy that is still attached to the CDK execution role. Unused policies hold a
    placeholder deny statement.
- **Regenerating the action list.** After a stack gains a resource type, synthesize the
  stacks into `cdk.out`, download
  `https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip` and the
  Service Authorization Reference files for the services in the policy (one JSON per
  service, listed at `https://servicereference.us-east-1.amazonaws.com/`) into a
  directory, and run
  `python3 IaC/scripts/gen-cfn-exec-permissions.py CloudformationSchema.zip IaC/cdk.out IaC/lib/cfn-exec-permissions.json <sar-dir>`.
  The script corrects the few action names in the published schemas that IAM does not
  have, and reports them.
- **The boundary is a ceiling, not a grant.** It allows the services the solution's roles use,
  and each role's own policy stays least-privilege. For production, you can narrow the boundary
  to the actions those policies use. `IaC/test/deployment-iam.test.ts` lists them.
- One setup stack covers one account and region; run it in each region you use.
- To remove: delete the solution first (`cleanup.sh`), then the `AutoHealDeploymentIam` stack.
- The tests check every action list against the code, but try a first install in a sandbox
  account before relying on these policies in a shared one.
