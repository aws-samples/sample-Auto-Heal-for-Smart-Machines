import * as cdk from "aws-cdk-lib";
import * as fs from "fs";
import * as path from "path";
import { Template } from "aws-cdk-lib/assertions";
import {
  BOUNDARY_POLICY_NAME, CFN_EXEC_POLICY_COUNT, CFN_EXEC_POLICY_NAME, DeploymentIamStack, ROLE_SERVICES, SOLUTION_STACKS,
} from "../lib/deployment-iam-stack";
import { CFN_PERMISSIONS, FEATURE_GATED, typeActions } from "../lib/cfn-exec-statements";
import { env, STACK_CLASSES, synthAll } from "./all-stacks";

// The deployment IAM (docs/iam/README.md) must let the solution deploy and run:
//  - the permissions boundary covers every action of every role the stacks create;
//  - the CloudFormation execution policy covers every resource type, and only lets
//    CloudFormation create project-named roles that carry the boundary;
//  - the deployer policy covers every AWS CLI call the scripts make.

type Stmt = { Sid?: string; Effect?: string; Action: string | string[]; Resource: unknown; Condition?: any; Principal?: unknown };
const asList = <T>(v: T | T[] | undefined): T[] => (v === undefined ? [] : Array.isArray(v) ? v : [v]);
const matches = (pattern: string, action: string) =>
  new RegExp("^" + pattern.toLowerCase().replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*") + "$")
    .test(action.toLowerCase());
const allowed = (stmts: Stmt[], action: string) =>
  stmts.some((s) => s.Effect !== "Deny" && asList(s.Action).some((p) => matches(p, action))) &&
  !stmts.some((s) => s.Effect === "Deny" && asList(s.Action).some((p) => matches(p, action)));

// AWS managed policies the stacks attach (from the AWS Managed Policy Reference).
const AWS_MANAGED: Record<string, string[]> = {
  "service-role/AWSLambdaBasicExecutionRole": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
  "service-role/AWSLambdaVPCAccessExecutionRole": [
    "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "ec2:CreateNetworkInterface",
    "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets", "ec2:DeleteNetworkInterface",
    "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
  ],
  CloudWatchAgentServerPolicy: [
    "cloudwatch:PutMetricData", "cloudwatch:PutProfileRecords", "ec2:DescribeVolumes", "ec2:DescribeTags",
    "logs:PutLogEvents", "logs:PutRetentionPolicy", "logs:DescribeLogStreams", "logs:DescribeLogGroups",
    "logs:CreateLogStream", "logs:CreateLogGroup", "xray:PutTraceSegments", "xray:PutTelemetryRecords",
    "xray:GetSamplingRules", "xray:GetSamplingTargets", "xray:GetSamplingStatisticSummaries", "ssm:GetParameter",
  ],
  AmazonSSMManagedInstanceCore: [
    "ssm:DescribeAssociation", "ssm:GetDeployablePatchSnapshotForInstance", "ssm:GetDocument",
    "ssm:DescribeDocument", "ssm:GetManifest", "ssm:GetParameter", "ssm:GetParameters", "ssm:ListAssociations",
    "ssm:ListInstanceAssociations", "ssm:PutInventory", "ssm:PutComplianceItems", "ssm:PutConfigurePackageResult",
    "ssm:UpdateAssociationStatus", "ssm:UpdateInstanceAssociationStatus", "ssm:UpdateInstanceInformation",
    "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel",
    "ssmmessages:OpenDataChannel", "ec2messages:AcknowledgeMessage", "ec2messages:DeleteMessage",
    "ec2messages:FailMessage", "ec2messages:GetEndpoint", "ec2messages:GetMessages", "ec2messages:SendReply",
  ],
};

const iamTemplate = Template.fromStack(new DeploymentIamStack(new cdk.App(), "AutoHealDeploymentIam", { env }));
const policies = iamTemplate.findResources("AWS::IAM::ManagedPolicy");
const policyStatements = (name: string): Stmt[] => {
  const p = Object.values(policies).find((r: any) => r.Properties.ManagedPolicyName === name) as any;
  return asList(p.Properties.PolicyDocument.Statement as Stmt[]);
};
const boundary = policyStatements(BOUNDARY_POLICY_NAME);
// The execution permissions span auto-heal-cfn-execution and auto-heal-cfn-execution-2..N.
const cfnExec: Stmt[] = Object.values(policies)
  .filter((r: any) => r.Properties.ManagedPolicyName.startsWith(CFN_EXEC_POLICY_NAME))
  .flatMap((r: any) => asList(r.Properties.PolicyDocument.Statement as Stmt[]));
const deployer = policyStatements("auto-heal-deployer");

const templates = synthAll({ permissionsBoundary: BOUNDARY_POLICY_NAME });

function roleActions(): { actions: Set<string>; managed: Set<string> } {
  const actions = new Set<string>(), managed = new Set<string>();
  const add = (doc: any) => asList<Stmt>(doc?.Statement).forEach((s) => {
    if (s.Effect === "Allow" && !s.Principal) asList(s.Action).forEach((a) => actions.add(a));
  });
  for (const t of Object.values(templates)) {
    for (const r of Object.values<any>(t.Resources ?? {})) {
      if (r.Type === "AWS::IAM::Role") {
        asList<any>(r.Properties.Policies).forEach((p) => add(p.PolicyDocument));
        for (const arn of asList<any>(r.Properties.ManagedPolicyArns)) {
          const m = JSON.stringify(arn).match(/:iam::aws:policy\/([A-Za-z/-]+)/);
          if (m) managed.add(m[1]);
        }
      }
      if (r.Type === "AWS::IAM::Policy" || r.Type === "AWS::IAM::ManagedPolicy") add(r.Properties.PolicyDocument);
    }
  }
  return { actions, managed };
}

describe("permissions boundary", () => {
  const { actions, managed } = roleActions();

  test("covers every action of every role the stacks create", () => {
    expect(actions.size).toBeGreaterThan(100);
    expect([...actions].filter((a) => !allowed(boundary, a))).toEqual([]);
  });

  test("covers the AWS managed policies the roles attach", () => {
    expect([...managed].filter((m) => !AWS_MANAGED[m])).toEqual([]);
    const missing = [...managed].flatMap((m) => AWS_MANAGED[m]).filter((a) => !allowed(boundary, a));
    expect(missing).toEqual([]);
  });

  test("allows no IAM action except PassRole on solution roles", () => {
    const iamActions = boundary.flatMap((s) => asList(s.Action)).filter((a) => a.startsWith("iam:"));
    expect(iamActions).toEqual(["iam:PassRole"]);
    expect(allowed(boundary, "iam:CreateRole")).toBe(false);
    expect(allowed(boundary, "organizations:LeaveOrganization")).toBe(false);
    const pass = boundary.find((s) => s.Sid === "PassSolutionRoles")!;
    expect(JSON.stringify(pass.Resource)).not.toContain(":role/*\"");
  });

  test("is attached to every role when -c permissionsBoundary is set", () => {
    const roles = Object.values(templates).flatMap((t) =>
      Object.values<any>(t.Resources ?? {}).filter((r) => r.Type === "AWS::IAM::Role"));
    expect(roles.length).toBeGreaterThan(30);
    for (const r of roles) expect(JSON.stringify(r.Properties.PermissionsBoundary)).toContain(BOUNDARY_POLICY_NAME);
  });

  test("ROLE_SERVICES lists no service the roles do not use", () => {
    const used = new Set([...actions, ...[...managed].flatMap((m) => AWS_MANAGED[m])].map((a) => a.split(":")[0]));
    expect(ROLE_SERVICES.filter((s) => !used.has(s))).toEqual([]);
  });
});

describe("CloudFormation execution policy", () => {
  // CDK applies `cdk bootstrap --custom-permissions-boundary` to its CloudFormation
  // execution role. The solution boundary would block that role (it cannot create IAM
  // roles), so no script may pass it to the bootstrap.
  test("no script attaches the permissions boundary to the CDK execution role", () => {
    const repo = path.join(__dirname, "..", "..");
    for (const f of ["deploy.sh", "scripts/setup-deployment-iam.sh"]) {
      const code = fs.readFileSync(path.join(repo, f), "utf8").split("\n").filter((l) => !/^\s*#/.test(l)).join("\n");
      expect(code).not.toContain("--custom-permissions-boundary");
      expect(code).not.toContain("--example-permissions-boundary");
    }
  });

  // Fixed physical names the stacks create must fall inside the execution policy's ARN patterns.
  const glob = (p: string) => new RegExp("^" + p.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*") + "$");
  const ref = (x: any) => (x.Ref === "AWS::Region" ? env.region : x.Ref === "AWS::AccountId" ? env.account
    : x.Ref === "AWS::Partition" ? "aws" : "UNRESOLVED");
  const render = (r: any): string => (typeof r === "string" ? r
    : r?.Ref ? ref(r) : (r?.["Fn::Join"]?.[1] ?? []).map((x: any) => (typeof x === "string" ? x : ref(x))).join(""));
  const arnPatterns = (sid: string) =>
    asList(cfnExec.find((s) => s.Sid === sid)!.Resource as any[]).map((r) => glob(render(r)));
  const fixedNames = (type: string, prop: string) => Object.values(templates).flatMap((t) =>
    Object.values<any>(t.Resources ?? {}).filter((r) => r.Type === type && r.Properties?.[prop])
      .map((r) => render(r.Properties[prop])));

  test("every fixed role name the stacks use is a solution role", () => {
    const roles = fixedNames("AWS::IAM::Role", "RoleName");
    expect(roles.length).toBeGreaterThan(5);
    const pats = arnPatterns("SolutionRolesWithBoundary");
    expect(roles.filter((n) => !pats.some((p) => p.test(`arn:aws:iam::${env.account}:role/${n}`)))).toEqual([]);
  });

  test("every fixed bucket name the stacks use is a solution bucket", () => {
    const buckets = fixedNames("AWS::S3::Bucket", "BucketName");
    expect(buckets.length).toBeGreaterThan(2);
    const pats = arnPatterns("S3Project");
    expect(buckets.filter((n) => !pats.some((p) => p.test(`arn:aws:s3:::${n}`)))).toEqual([]);
  });

  test.each([
    ["AWS::SecretsManager::Secret", "Name", "SecretsmanagerProject", (n: string) => `arn:aws:secretsmanager:${env.region}:${env.account}:secret:${n}`],
    ["AWS::SSM::Parameter", "Name", "SsmProject", (n: string) => `arn:aws:ssm:${env.region}:${env.account}:parameter${n.startsWith("/") ? "" : "/"}${n}`],
    ["AWS::DynamoDB::Table", "TableName", "DynamodbProject", (n: string) => `arn:aws:dynamodb:${env.region}:${env.account}:table/${n}`],
    ["AWS::SNS::Topic", "TopicName", "SnsProject", (n: string) => `arn:aws:sns:${env.region}:${env.account}:${n}`],
    ["AWS::S3::Bucket", "BucketName", "S3Project", (n: string) => `arn:aws:s3:::${n}`],
  ])("every %s has a fixed name inside the project-scoped statement", (type, prop, sid, arn) => {
    const pats = arnPatterns(sid);
    const all = Object.values(templates).flatMap((t) => Object.values<any>(t.Resources ?? {}).filter((r) => r.Type === type));
    // A generated name would fall outside the ARN patterns.
    expect(fixedNames(type, prop).length).toBe(all.length);
    expect(fixedNames(type, prop).filter((n) => !pats.some((p) => p.test(arn(n))))).toEqual([]);
  });

  test("every fixed Lambda function name is a solution function (generated names start with the stack name)", () => {
    const pats = arnPatterns("LambdaProject");
    const fns = fixedNames("AWS::Lambda::Function", "FunctionName");
    expect(fns.length).toBeGreaterThan(5);
    expect(fns.filter((n) => !pats.some((p) => p.test(`arn:aws:lambda:${env.region}:${env.account}:function:${n}`)))).toEqual([]);
  });

  const types = new Set(Object.values(templates).flatMap((t) => Object.values<any>(t.Resources ?? {}).map((r) => r.Type)));

  test("has handler permissions for every resource type the stacks create", () => {
    const known = new Set([...Object.keys(CFN_PERMISSIONS), ...CFN_PERMISSIONS._noSchema]);
    const missing = [...types].filter((t) => t.startsWith("AWS::") && t !== "AWS::CDK::Metadata" && !known.has(t));
    // A new resource type: regenerate lib/cfn-exec-permissions.json (scripts/gen-cfn-exec-permissions.py).
    expect(missing).toEqual([]);
  });

  test("allows every handler action of those types (IAM via the scoped role statements)", () => {
    const denied = /^iam:(.*User.*|.*Group.*|DeleteRolePermissionsBoundary)$/;
    const needed = [...types].flatMap((t) => typeActions(t)).filter((a) => !denied.test(a));
    expect(needed.length).toBeGreaterThan(300);
    // Denies on specific ARNs (the setup policies) do not block the same action elsewhere.
    const effective = cfnExec.filter((s) => s.Effect !== "Deny" || asList(s.Resource as unknown[]).includes("*"));
    expect([...new Set(needed)].filter((a) => !allowed(effective, a))).toEqual([]);
  });

  test("leaves out only handler actions of features no stack uses", () => {
    const used = FEATURE_GATED.flatMap((g) => Object.values(templates).flatMap((t) =>
      Object.entries<any>(t.Resources ?? {}).filter(([, r]) => r.Type === g.type && g.properties.some((p) => r.Properties?.[p] !== undefined))
        .map(([id]) => `${g.type} ${id}: ${g.reason}`)));
    // A stack now uses the feature: remove its FEATURE_GATED entry in lib/cfn-exec-statements.ts.
    expect(used).toEqual([]);
  });

  test("keeps the guard rails in the policy every bootstrap attaches, with a fixed policy count", () => {
    const sids = policyStatements(CFN_EXEC_POLICY_NAME).map((s) => s.Sid);
    for (const sid of ["DenyEscalation", "DenySetupPolicyChanges", "SolutionManagedPolicies", "SolutionRolesWithBoundary"]) {
      expect(sids).toContain(sid);
    }
    const exec = (Object.values(policies) as any[]).filter((p) => p.Properties.ManagedPolicyName.startsWith(CFN_EXEC_POLICY_NAME));
    expect(exec.length).toBe(CFN_EXEC_POLICY_COUNT);
    expect(CFN_EXEC_POLICY_COUNT).toBeLessThanOrEqual(10);
  });

  test("changes and deletes that accept a resource tag apply only to the solution stacks' resources", () => {
    const scoped = new Set(CFN_PERMISSIONS._stackTagScoped);
    expect(scoped.size).toBeGreaterThan(50);
    const unconditioned = cfnExec.filter((s) => s.Effect !== "Deny" && asList(s.Resource as unknown[]).includes("*")
      && !JSON.stringify(s.Condition ?? {}).includes("aws:ResourceTag/"));
    // KMS is limited by kms:ViaService instead: the keys are AWS-owned, not stack resources.
    const leaked = unconditioned.flatMap((s) => asList(s.Action)).filter((a) => scoped.has(a) && !a.startsWith("kms:"));
    expect(leaked).toEqual([]);
    for (const s of cfnExec.filter((x) => (x.Sid ?? "").startsWith("StackResources"))) {
      const cond = JSON.stringify(s.Condition);
      expect(cond).toContain("aws:ResourceTag/aws:cloudformation:stack-name");
      for (const stack of SOLUTION_STACKS) expect(cond).toContain(`"${stack}"`);
    }
    for (const a of ["ec2:DeleteVpc", "ec2:DeleteSecurityGroup", "elasticloadbalancing:DeleteLoadBalancer",
      "elasticloadbalancing:ModifyRule", "cloudwatch:DeleteDashboards"]) {
      expect(scoped.has(a)).toBe(true);
    }
    // Listed by resource types CloudFormation does not tag (routes, route-table associations,
    // ingress rules, launch templates, user pool clients): a tag condition would block them.
    for (const a of ["ec2:DeleteRoute", "ec2:DisassociateRouteTable", "ec2:RevokeSecurityGroupIngress",
      "ec2:DeleteLaunchTemplate", "cognito-idp:DeleteUserPoolClient",
      // Children AgentCore creates for a runtime; CloudFormation does not tag them.
      "bedrock-agentcore:DeleteWorkloadIdentity", "bedrock-agentcore:DeleteAgentRuntimeEndpoint"]) {
      expect(scoped.has(a)).toBe(false);
    }
  });

  test("keeps writes on Resource * without a tag condition only where IAM accepts nothing else", () => {
    const noResourceType = new Set([...CFN_PERMISSIONS._unscopable, ...CFN_PERMISSIONS._notInReference]);
    const scopedWrites = new Set(Object.keys(CFN_PERMISSIONS._resourceScoping));
    const starNoTag = cfnExec.filter((s) => s.Effect !== "Deny" && asList(s.Resource as unknown[]).includes("*")
      && !JSON.stringify(s.Condition ?? {}).match(/aws:(Resource|Request)Tag\//) && !/^(KmsViaService|KmsGrantsForAwsResources)$/.test(s.Sid ?? ""));
    for (const s of starNoTag) {
      for (const a of asList(s.Action)) {
        // A write with a resource type is never here: it is scoped by ARN or tag (the
        // generator stops if one cannot be).
        expect(`${s.Sid}: ${a} scoped=${scopedWrites.has(a)}`).toBe(`${s.Sid}: ${a} scoped=false`);
      }
    }
    const wildcardWrites = asList(cfnExec.find((s) => s.Sid === "RegionalNoResourceType")!.Action);
    expect(wildcardWrites.filter((a) => !noResourceType.has(a))).toEqual([]);
    // The reads statements hold only actions the reference marks read-only (or folded reads).
    const readOnly = new Set<string>(CFN_PERMISSIONS._readOnly);
    const reads = cfnExec.filter((s) => (s.Sid ?? "").startsWith("RegionalReads")).flatMap((s) => asList(s.Action));
    expect(reads.filter((a) => !readOnly.has(a) && !/:(Describe|List|Get)\*$/.test(a))).toEqual([]);
    // docs/iam/README.md lists each one.
    const readme = fs.readFileSync(path.join(__dirname, "..", "..", "docs", "iam", "README.md"), "utf8");
    expect(wildcardWrites.filter((a) => !readme.includes(`\`${a}\``))).toEqual([]);
  });

  test("create-or-update calls also work on existing stack resources", () => {
    const scoping: Record<string, [string, string[]][]> = CFN_PERMISSIONS._resourceScoping as any;
    const upserts = Object.entries(scoping).filter(([, g]) => g.some(([k]) => k === "upsert")).map(([a]) => a);
    expect(upserts.sort()).toEqual(expect.arrayContaining(["cloudwatch:PutDashboard", "cloudwatch:PutMetricAlarm", "events:PutRule"]));
    const onStack = cfnExec.filter((s) => (s.Sid ?? "").startsWith("ProjectResources")).flatMap((s) => asList(s.Action));
    expect(upserts.filter((a) => !onStack.includes(a))).toEqual([]);
  });

  test("no statement without a tag condition covers an ARN an action may use only under one", () => {
    const scoping: Record<string, [string, string[]][]> = CFN_PERMISSIONS._resourceScoping as any;
    const covers = (p: string, t: string) =>
      new RegExp(`^${p.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*")}$`).test(t);
    const leaks: string[] = [];
    for (const s of cfnExec.filter((x) => x.Effect !== "Deny" && !JSON.stringify(x.Condition ?? {}).match(/aws:(Resource|Request)Tag\//))) {
      const resources = asList(s.Resource as unknown[]).map((r) => render(r));
      for (const a of asList(s.Action)) {
        const conditioned = (scoping[a] ?? []).filter(([k]) => k !== "arn").flatMap(([, x]) => x)
          .filter((x) => x !== "*").map((x) => x.replace(/\$\{Partition\}/g, "aws").replace(/\$\{Region\}/g, env.region).replace(/\$\{Account\}/g, env.account));
        for (const c of conditioned) if (resources.some((r) => covers(r, c))) leaks.push(`${s.Sid} ${a} ${c}`);
      }
    }
    expect(leaks).toEqual([]);
  });

  test("every resource whose create requires the project tag carries it", () => {
    // The CloudFormation types behind each create action in the CreateWithProjectTag statements.
    const creates = cfnExec.filter((s) => (s.Sid ?? "").startsWith("CreateWithProjectTag")).flatMap((s) => asList(s.Action));
    const requestTagTypes: Record<string, string[]> = CFN_PERMISSIONS._requestTagTypes as any;
    const typesNeedingTag = new Set(creates.flatMap((a) => requestTagTypes[a] ?? []));
    expect(typesNeedingTag.size).toBeGreaterThan(20);
    const missing: string[] = [];
    for (const [stack, t] of Object.entries(templates)) {
      for (const [id, r] of Object.entries<any>(t.Resources ?? {})) {
        if (!typesNeedingTag.has(r.Type)) continue;
        // The resource's own tag property (Tags, or e.g. UserPoolTags / IdentityPoolTags).
        const own = Object.entries<any>(r.Properties ?? {}).filter(([k]) => /Tags$/.test(k) && k !== "TagSpecifications");
        const text = JSON.stringify(own.map(([, v]) => v));
        if (!/"Key":"project",("PropagateAtLaunch":true,)?"Value":"auto-heal"|"project":"auto-heal"/.test(text)) {
          missing.push(`${stack}/${id} (${r.Type})`);
        }
      }
    }
    expect(missing).toEqual([]);
  });

  test("grants no service-level wildcard and scopes every Resource * by region or condition", () => {
    const actions = cfnExec.filter((s) => s.Effect !== "Deny").flatMap((s) => asList(s.Action));
    expect(actions.filter((a) => a === "*" || /^[a-z0-9-]+:\*$/.test(a))).toEqual([]);
    // Resource "*" without any condition only for actions that have no resource type:
    // CloudFront creates, lists, and the IAM and S3 reads.
    const unscoped = cfnExec.filter((s) => s.Effect !== "Deny" && asList(s.Resource as unknown[]).includes("*") && !s.Condition);
    expect(unscoped.map((s) => s.Sid).sort()).toEqual(["CloudfrontCreateAndList", "IamRead", "Route53Lists", "S3ReadNoResource"]);
    const unscopedWrites = unscoped.flatMap((s) => asList(s.Action))
      .filter((a) => !/^[a-z0-9-]+:(Get|List|Describe)/.test(a) && !/^cloudfront:Create/.test(a));
    expect(unscopedWrites).toEqual([]);
    expect(JSON.stringify(cfnExec.find((s) => s.Sid === "Route53HostedZones")!.Resource)).toContain(":hostedzone/*");
    const privateZones = cfnExec.find((s) => s.Sid === "Route53PrivateZonesInRegion")!;
    expect(JSON.stringify(privateZones.Condition)).toContain("VPCRegion=");
    expect(JSON.stringify(privateZones.Condition)).toContain('"route53:VPCs":"false"');
    const kms = cfnExec.filter((s) => asList(s.Action).some((a) => a.startsWith("kms:") && a !== "kms:ListAliases"));
    for (const s of kms) expect(JSON.stringify(s.Condition)).toContain("kms:ViaService");
    const grant = kms.find((s) => asList(s.Action).includes("kms:CreateGrant"));
    if (grant) expect(JSON.stringify(grant.Condition)).toContain("kms:GrantIsForAWSResource");
  });

  test("each execution policy fits the IAM managed policy size limit", () => {
    const over: string[] = [];
    for (const p of Object.values(policies) as any[]) {
      if (!p.Properties.ManagedPolicyName.startsWith(CFN_EXEC_POLICY_NAME)) continue;
      // Rendered at deployed length, with the longest region and partition names.
      const long = (x: any) => (x.Ref === "AWS::Region" ? "ap-southeast-55" : x.Ref === "AWS::Partition" ? "aws-us-gov" : ref(x));
      const renderLong = (r: any): string => (r?.Ref ? long(r)
        : (r?.["Fn::Join"]?.[1] ?? []).map((x: any) => (typeof x === "string" ? x : long(x))).join(""));
      const doc = JSON.stringify(p.Properties.PolicyDocument, (_k, v) => (v && typeof v === "object" && (v.Ref || v["Fn::Join"]) ? renderLong(v) : v));
      if (doc.length > 6144) over.push(`${p.Properties.ManagedPolicyName}: ${doc.length}`);
    }
    expect(over).toEqual([]);
  });

  test("creates roles only with the boundary, and only project-named ones", () => {
    const create = cfnExec.find((s) => asList(s.Action).includes("iam:CreateRole"))!;
    expect(JSON.stringify(create.Condition)).toContain(BOUNDARY_POLICY_NAME);
    expect(JSON.stringify(create.Resource)).not.toMatch(/:role\/\*"/);
    const fixed = Object.values(templates).flatMap((t) =>
      Object.values<any>(t.Resources ?? {}).filter((r) => r.Type === "AWS::IAM::Role" && r.Properties.RoleName)
        .map((r) => JSON.stringify(r.Properties.RoleName)));
    for (const n of fixed) expect(n).toMatch(/auto-heal-|AutoHeal-|GreengrassV2CoreDeviceRole/);
    for (const [name] of STACK_CLASSES) expect(SOLUTION_STACKS).toContain(name);
  });

  test("never grants IAM users, boundary removal or setup-policy changes", () => {
    for (const a of ["iam:CreateUser", "iam:CreateAccessKey", "iam:DeleteRolePermissionsBoundary", "iam:AttachUserPolicy"]) {
      expect(allowed(cfnExec, a)).toBe(false);
    }
    const deny = cfnExec.find((s) => s.Sid === "DenySetupPolicyChanges")!;
    expect(JSON.stringify(deny.Resource)).toContain(BOUNDARY_POLICY_NAME);
    const all = cfnExec.flatMap((s) => asList(s.Action));
    expect(all).not.toContain("*");
    expect(all).not.toContain("iam:*");
  });
});

describe("deployer policy", () => {
  const repo = path.join(__dirname, "..", "..");
  const SCRIPTS = ["deploy.sh", "cleanup.sh", "scripts/register-robot.sh", "scripts/verify-robot.sh",
    "containers/cosmos3-nim-sagemaker/build-and-push.sh"];
  const PREFIX: Record<string, string> = { s3api: "s3", "service-quotas": "servicequotas", efs: "elasticfilesystem" };
  const SPECIAL: Record<string, string | null> = {
    "s3api head-bucket": "s3:ListBucket", "s3api list-object-versions": "s3:ListBucketVersions",
    "s3api delete-objects": "s3:DeleteObject", "ecr get-login-password": "ecr:GetAuthorizationToken",
    "cloudformation wait": "cloudformation:DescribeStacks", "sts get-caller-identity": null, "configure get": null,
  };
  const pascal = (cmd: string) => cmd.split("-").map((w) => w[0].toUpperCase() + w.slice(1)).join("");

  function cliActions(): Map<string, string> {
    const out = new Map<string, string>();
    const re = /(?:\baws_?(?:\s+--[a-z-]+\s+\S+)*\s+([a-z0-9-]+)\s+([a-z0-9-]+)|(?:"aws",|\baws\()\s*"([a-z0-9-]+)",\s*"([a-z0-9-]+)")/g;
    // Lines that mention the CLI without calling a service: wrapper definitions, tool checks,
    // the cleanup.sh Python helper (its calls are parsed as aws("svc", "cmd")), messages.
    const NOT_A_CALL = /aws_?\(\)\s*\{|^\s*(if|else)\b.*aws --(profile|region) .*"\$@"|command -v aws|aws configure\b|\(aws configu|^\s*for \w+ in aws\b|subprocess\.run\(\["aws", \*a\]/;
    const unparsed: string[] = [];
    for (const f of SCRIPTS) {
      fs.readFileSync(path.join(repo, f), "utf8").split("\n").forEach((line, i) => {
        if (/^\s*#/.test(line)) return;
        const hits = [...line.matchAll(re)].filter((m) => !["python3", "node", "cli"].includes(m[1] ?? m[3]));
        if (hits.length === 0 && /(^|[^\w"/.-])aws_?(\s|$)|"aws",/.test(line) && !NOT_A_CALL.test(line)) {
          unparsed.push(`${f}:${i + 1}: ${line.trim()}`);
        }
        for (const m of hits) {
          const svc = m[1] ?? m[3], cmd = m[2] ?? m[4];
          if (svc === "s3") throw new Error(`${f}:${i + 1}: map the high-level "aws s3 ${cmd}" call to IAM actions`);
          const key = `${svc} ${cmd}`;
          const action = key in SPECIAL ? SPECIAL[key] : `${PREFIX[svc] ?? svc}:${pascal(cmd)}`;
          if (action) out.set(action, `${f}: ${key}`);
        }
      });
    }
    // An AWS CLI call the parser cannot read would silently drop out of the check.
    expect(unparsed).toEqual([]);
    return out;
  }

  test("covers every AWS CLI call the scripts make", () => {
    const calls = cliActions();
    expect(calls.size).toBeGreaterThan(40);
    // Calls the parser must see (one per script family), so a parser regression cannot pass silently.
    for (const a of ["cloudformation:DescribeStacks", "iot:CreateKeysAndCertificate", "ssm:SendCommand",
      "ecr:GetAuthorizationToken", "s3:ListBucketVersions", "s3:DeleteObject", "sagemaker:DeleteApp"]) {
      expect([...calls.keys()]).toContain(a);
    }
    expect([...calls].filter(([a]) => !allowed(deployer, a)).map(([a, w]) => `${a} (${w})`)).toEqual([]);
  });

  test("covers the ECR push and the CDK bootstrap roles", () => {
    for (const a of ["ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage"]) {
      expect(allowed(deployer, a)).toBe(true);
    }
    const assume = deployer.find((s) => s.Sid === "CdkBootstrapRoles")!;
    expect(JSON.stringify(assume.Resource)).toContain("cdk-hnb659fds-deploy-role-");
  });

  test("cannot change IAM or create stacks directly; secrets limited to auto-heal/*", () => {
    for (const a of ["iam:CreateRole", "iam:AttachRolePolicy", "iam:PutRolePolicy",
      "cloudformation:CreateStack", "cloudformation:UpdateStack"]) {
      expect(deployer.filter((s) => asList(s.Action).some((p) => matches(p, a)))).toEqual([]);
    }
    const assumes = deployer.filter((s) => asList(s.Action).includes("sts:AssumeRole"));
    expect(JSON.stringify(assumes.map((s) => s.Resource))).not.toMatch(/role\/\*"/);
    const secrets = deployer.find((s) => s.Sid === "Secrets")!;
    expect(JSON.stringify(secrets.Resource)).toContain("secret:auto-heal/*");
  });
});
