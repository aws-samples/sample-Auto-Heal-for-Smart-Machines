import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as path from "path";
import * as fs from "fs";
import { PROJECT_TAG } from "./project-tags";

/**
 * Exact CloudFormation execution permissions, built from cfn-exec-permissions.json: the
 * create/read/update/delete handler permissions AWS publishes for each resource type the
 * stacks create (regenerate with IaC/scripts/gen-cfn-exec-permissions.py).
 *
 *  - IAM is excluded here; deployment-iam-stack.ts grants it scoped to project roles.
 *  - S3, Secrets Manager, SSM parameters, DynamoDB, SNS, ECR, STS and Lambda functions are
 *    scoped to project ARNs; EFS deletes and changes to existing EC2 instances to resources
 *    tagged as the SageMaker domain's or a solution stack's.
 *  - Every change or delete of an existing resource whose action accepts aws:ResourceTag,
 *    and whose CloudFormation resource types all get CloudFormation's system tags,
 *    (cfn-exec-permissions.json "_stackTagScoped", from the Service Authorization Reference
 *    and the resource schemas) is allowed only on resources tagged
 *    aws:cloudformation:stack-name = a solution stack. S3, DynamoDB, Secrets Manager, SSM,
 *    SNS, ECR, STS, KMS and EFS keep their own statements.
 *  - KMS is allowed only through the AWS services that use it (kms:ViaService), and grants
 *    only for AWS resources. The stacks use AWS-owned keys; a customer-managed key needs a
 *    statement scoped to that key.
 *  - Route 53: record changes only for OpenSearch Serverless endpoint names, hosted-zone
 *    creation only for private zones in the deployment region, the rest on hosted-zone ARNs.
 *    CloudFront: only creates and lists use Resource "*"; the rest are on this account's ARNs.
 *  - Describe* and List* reads are folded into one prefix per service (IAM size limits),
 *    except for services where those prefixes also read data (NO_FOLD).
 *  - What is left (mostly creates, which have no tag yet) keeps Resource "*" limited to the
 *    deployment region with aws:RequestedRegion. It is sample scope: see the note at the
 *    RegionalResourceTypes statements.
 */
export const CFN_PERMISSIONS: Record<string, string[]> = JSON.parse(
  fs.readFileSync(path.join(__dirname, "cfn-exec-permissions.json"), "utf8")
);

/**
 * Handler actions left out because they only run when a resource sets the listed
 * property, and no stack sets it (IaC/test/deployment-iam.test.ts checks that).
 */
export const FEATURE_GATED: { type: string; actions: RegExp; properties: string[]; reason: string }[] = [
  { type: "AWS::SageMaker::UserProfile", actions: /^(identitystore|sso):/, properties: ["SingleSignOnUserIdentifier", "SingleSignOnUserValue"],
    reason: "IAM Identity Center users; the domain uses AuthMode IAM" },
  { type: "AWS::S3::Bucket", actions: /^s3tables:/, properties: ["MetadataTableConfiguration", "MetadataConfiguration"],
    reason: "S3 metadata tables" },
  { type: "AWS::DynamoDB::Table", actions: /^kinesis:/, properties: ["KinesisStreamSpecification"],
    reason: "Kinesis streaming destination" },
  { type: "AWS::Cognito::IdentityPool", actions: /^cognito-sync:/, properties: ["CognitoEvents", "PushSync", "CognitoStreams"],
    reason: "Cognito Sync" },
  { type: "AWS::AutoScaling::AutoScalingGroup", actions: /^vpc-lattice:/, properties: ["TrafficSources"],
    reason: "VPC Lattice traffic sources" },
  { type: "AWS::Lambda::Function", actions: /^(s3files|elasticfilesystem):/, properties: ["FileSystemConfigs"],
    reason: "mounted file systems" },
  { type: "AWS::BedrockAgentCore::Runtime", actions: /^iam:PassWorkloadIdentityTemplate$/, properties: ["WorkloadIdentityTemplateArn"],
    reason: "checked only when a runtime passes a workload identity template" },
  { type: "AWS::EC2::Instance", actions: /^ssm:CreateAssociation$/, properties: ["SsmAssociations"],
    reason: "SSM associations run documents on instances" },
];

const VALID_ACTION = /^[a-z0-9-]+:[A-Za-z][A-Za-z0-9*]*$/;
// Services whose List*/Describe* prefixes would also read data (objects, users, agent
// memory, command output), so their reads stay exact.
const NO_FOLD = new Set(["s3", "cognito-idp", "bedrock-agentcore", "ssm"]);
const GLOBAL_SERVICES = new Set(["cloudfront", "route53"]);
const KMS_SERVICES = ["dynamodb", "cognito-idp", "bedrock", "bedrock-agentcore", "lambda", "sagemaker", "aoss", "iot", "xray", "logs"];

/** Handler actions for the given resource type, without the feature-gated ones. */
export function typeActions(type: string): string[] {
  const gates = FEATURE_GATED.filter((g) => g.type === type);
  return (CFN_PERMISSIONS[type] ?? []).filter((a) => VALID_ACTION.test(a) && !gates.some((g) => g.actions.test(a)));
}

/** Every action the resource types need, without IAM. */
export function cfnActions(): string[] {
  const out = new Set<string>();
  for (const type of Object.keys(CFN_PERMISSIONS)) {
    if (type.startsWith("_")) continue;
    for (const a of typeActions(type)) {
      if (a.startsWith("iam:")) continue;
      const m = a.match(/^([a-z0-9-]+):(Describe|List)/);
      out.add(m && !NO_FOLD.has(m[1]) && a !== "kms:ListAliases" ? `${m[1]}:${m[2]}*` : a);
    }
  }
  return [...out].sort();
}

/** Project resource ARNs for the services whose resources carry project names. */
function scopedResources(stacks: string[]): Record<string, { actions: RegExp; resources: string[] }> {
  const { PARTITION: P, REGION: R, ACCOUNT_ID: A } = cdk.Aws;
  const names = (prefix: string) => [`${prefix}auto-heal*`, `${prefix}AutoHeal*`, ...stacks.map((s) => `${prefix}${s}-*`)];
  return {
    s3: {
      actions: /./,
      resources: [
        `arn:${P}:s3:::auto-heal-*`, `arn:${P}:s3:::auto-heal-*/*`,
        `arn:${P}:s3:::cdk-hnb659fds-assets-${A}-${R}`, `arn:${P}:s3:::cdk-hnb659fds-assets-${A}-${R}/*`,
      ],
    },
    secretsmanager: {
      actions: /^secretsmanager:(?!GetRandomPassword)/,
      resources: names(`arn:${P}:secretsmanager:${R}:${A}:secret:`).concat(
        `arn:${P}:secretsmanager:${R}:${A}:secret:auto-heal/*`),
    },
    ssm: {
      actions: /^ssm:(Get|PutParameter|DeleteParameter|AddTagsToResource|RemoveTagsFromResource|ListTagsForResource)/,
      resources: [
        `arn:${P}:ssm:${R}:${A}:parameter/auto-heal/*`, `arn:${P}:ssm:${R}:${A}:parameter/CFN-*`,
        // CDK bootstrap version and public AMI parameters that templates resolve.
        `arn:${P}:ssm:${R}:${A}:parameter/cdk-bootstrap/*`, `arn:${P}:ssm:${R}::parameter/aws/service/*`,
      ],
    },
    dynamodb: {
      actions: /./,
      resources: names(`arn:${P}:dynamodb:${R}:${A}:table/`).flatMap((t) => [t, `${t}/*`]),
    },
    sns: { actions: /./, resources: names(`arn:${P}:sns:${R}:${A}:`) },
    ecr: {
      actions: /./,
      resources: [
        `arn:${P}:ecr:${R}:${A}:repository/auto-heal/*`,
        `arn:${P}:ecr:${R}:${A}:repository/cdk-hnb659fds-container-assets-*`,
      ],
    },
    // AWS::CloudFront::VpcOrigin lists sts:AssumeRole; limit it to CloudFront's VPC-origin
    // service-linked role instead of every role in the account.
    sts: {
      actions: /./,
      resources: [`arn:${P}:iam::${A}:role/aws-service-role/vpcorigin.cloudfront.amazonaws.com/*`],
    },
    // Function-level actions; solution functions are named auto-heal-* or <StackName>-*.
    lambda: {
      actions: /^lambda:(CreateFunction|DeleteFunction|GetFunction|GetPolicy|AddPermission|RemovePermission|PublishVersion|PutFunction|UpdateFunction|GetRuntimeManagementConfig|PutRuntimeManagementConfig|TagResource|UntagResource)/,
      resources: [`arn:${P}:lambda:${R}:${A}:function:auto-heal-*`, ...stacks.map((s) => `arn:${P}:lambda:${R}:${A}:function:${s}-*`)],
    },
  };
}

/** Actions allowed only on resources that carry a condition, by service. */
function conditionedActions(stacks: string[]): { sid: string; actions: RegExp; conditions: Record<string, unknown> }[] {
  const { PARTITION: P, REGION: R, ACCOUNT_ID: A } = cdk.Aws;
  return [
    // The SageMaker domain's home file system; SageMaker tags it with its domain ARN.
    { sid: "EfsSageMakerDomainDeletes", actions: /^elasticfilesystem:Delete/,
      conditions: { StringLike: { "aws:ResourceTag/ManagedByAmazonSageMakerResource": `arn:${P}:sagemaker:${R}:${A}:domain/*` } } },
    // Changes to existing instances only on instances CloudFormation created for these stacks.
    { sid: "Ec2SolutionInstances",
      actions: /^ec2:(ModifyInstance|StartInstances|StopInstances|TerminateInstances|AssociateIamInstanceProfile|DisassociateIamInstanceProfile|ReplaceIamInstanceProfileAssociation)/,
      conditions: { StringLike: { "aws:ResourceTag/aws:cloudformation:stack-name": stacks } } },
  ];
}

/** Statements granting cfnActions(), scoped as described above. */
export function cfnExecStatements(stacks: string[]): iam.PolicyStatement[] {
  const { PARTITION: P, REGION: R, ACCOUNT_ID: A } = cdk.Aws;
  const scoped = scopedResources(stacks);
  const region = { StringEquals: { "aws:RequestedRegion": R } };
  const byService = new Map<string, string[]>();
  for (const a of cfnActions()) {
    const svc = a.split(":")[0];
    byService.set(svc, [...(byService.get(svc) ?? []), a]);
  }
  const out: iam.PolicyStatement[] = [];
  const regional: string[] = [];
  const sid = (svc: string, suffix: string) =>
    svc.replace(/(^|-)([a-z0-9])/g, (_m, _d, c: string) => c.toUpperCase()) + suffix;

  const kms = byService.get("kms") ?? [];
  byService.delete("kms");
  const viaService = { "kms:ViaService": KMS_SERVICES.map((s) => `${s}.${R}.amazonaws.com`) };
  const grants = kms.filter((a) => /Grant$/.test(a) && a !== "kms:ListGrants");
  const keyUse = kms.filter((a) => !grants.includes(a) && a !== "kms:ListAliases");
  if (keyUse.length) out.push(new iam.PolicyStatement({ sid: "KmsViaService", actions: keyUse, resources: ["*"], conditions: { StringEquals: viaService } }));
  if (grants.length) {
    out.push(new iam.PolicyStatement({
      sid: "KmsGrantsForAwsResources", actions: grants, resources: ["*"],
      conditions: { StringEquals: viaService, Bool: { "kms:GrantIsForAWSResource": "true" } },
    }));
  }
  if (kms.includes("kms:ListAliases")) regional.push("kms:ListAliases");

  const route53 = byService.get("route53") ?? [];
  byService.delete("route53");
  if (route53.includes("route53:ChangeResourceRecordSets")) {
    out.push(new iam.PolicyStatement({
      sid: "Route53AossEndpointRecords", actions: ["route53:ChangeResourceRecordSets"], resources: ["*"],
      conditions: { "ForAllValues:StringLike": { "route53:ChangeResourceRecordSetsNormalizedRecordNames": ["*aoss.amazonaws.com"] } },
    }));
  }
  // The OpenSearch Serverless VPC endpoint creates a private hosted zone: only private zones,
  // only for VPCs in the deployment region (route53:VPCs is absent for a public zone).
  const route53Vpc: string[] = route53.filter((a) => a === "route53:CreateHostedZone" || a === "route53:AssociateVPCWithHostedZone");
  if (route53Vpc.length) {
    out.push(new iam.PolicyStatement({
      sid: "Route53PrivateZonesInRegion", actions: route53Vpc, resources: ["*"],
      conditions: {
        "ForAllValues:StringLike": { "route53:VPCs": [`VPCId=vpc-*,VPCRegion=${R}`] },
        Null: { "route53:VPCs": "false" },
      },
    }));
  }
  const route53Rest = route53.filter((a) => a !== "route53:ChangeResourceRecordSets" && !route53Vpc.includes(a));
  const route53Lists = route53Rest.filter((a) => a.startsWith("route53:List"));
  const route53Zones = route53Rest.filter((a) => !route53Lists.includes(a));
  if (route53Zones.length) {
    out.push(new iam.PolicyStatement({
      sid: "Route53HostedZones", actions: route53Zones,
      resources: [`arn:${P}:route53:::hostedzone/*`, `arn:${P}:route53:::change/*`],
    }));
  }
  if (route53Lists.length) out.push(new iam.PolicyStatement({ sid: "Route53Lists", actions: route53Lists, resources: ["*"] }));

  // Changes and deletes on existing resources, where the action accepts a resource tag: only
  // on resources CloudFormation created for a solution stack. Only CloudFormation can set
  // aws:cloudformation:* tags, so another resource cannot be made to match.
  const stackTagged = new Set(CFN_PERMISSIONS._stackTagScoped ?? []);
  const stackTag = { StringLike: { "aws:ResourceTag/aws:cloudformation:stack-name": stacks } };
  const stackTaggedRegional: string[] = [];
  const stackTaggedGlobal: string[] = [];

  for (const [svc, actions] of byService) {
    const scope = scoped[svc];
    const inScope = scope ? actions.filter((a) => scope.actions.test(a)) : [];
    let rest = actions.filter((a) => !inScope.includes(a));
    if (inScope.length) out.push(new iam.PolicyStatement({ sid: sid(svc, "Project"), actions: inScope, resources: scope!.resources }));
    for (const c of conditionedActions(stacks)) {
      const hit = rest.filter((a) => c.actions.test(a));
      if (!hit.length) continue;
      out.push(new iam.PolicyStatement({ sid: c.sid, actions: hit, resources: ["*"], conditions: { ...c.conditions, ...region } }));
      rest = rest.filter((a) => !hit.includes(a));
    }
    if (!rest.length) continue;
    const tagged = rest.filter((a) => stackTagged.has(a));
    rest = rest.filter((a) => !stackTagged.has(a));
    (GLOBAL_SERVICES.has(svc) ? stackTaggedGlobal : stackTaggedRegional).push(...tagged);
    if (!rest.length) continue;
    if (svc === "ssm") {
      // An EC2 instance's delete handler removes its SSM associations (none are created:
      // ssm:CreateAssociation is feature-gated); limit that to association ARNs.
      const assoc = rest.filter((a) => /^ssm:(Delete|Describe)Association$/.test(a));
      if (assoc.length) {
        out.push(new iam.PolicyStatement({
          sid: "SsmAssociations", actions: assoc, resources: [`arn:${P}:ssm:${R}:${A}:association/*`], conditions: region,
        }));
        rest = rest.filter((a) => !assoc.includes(a));
      }
      if (!rest.length) continue;
    }
    if (svc === "cloudfront") {
      // Create and List actions have no resource type, so they need Resource "*". The rest
      // act on a resource of this account.
      const noResource = rest.filter((a) => /^cloudfront:(Create|List)/.test(a));
      const onResource = rest.filter((a) => !noResource.includes(a));
      if (noResource.length) out.push(new iam.PolicyStatement({ sid: "CloudfrontCreateAndList", actions: noResource, resources: ["*"] }));
      if (onResource.length) {
        out.push(new iam.PolicyStatement({
          sid: "CloudfrontAccountResources", actions: onResource,
          resources: ["distribution", "origin-access-identity", "response-headers-policy", "vpcorigin", "connection-group"]
            .map((t) => `arn:${P}:cloudfront::${A}:${t}/*`),
        }));
      }
      continue;
    }
    if (GLOBAL_SERVICES.has(svc)) out.push(new iam.PolicyStatement({ sid: sid(svc, "Global"), actions: rest, resources: ["*"] }));
    else regional.push(...rest);
  }
  if (stackTaggedGlobal.length) {
    out.push(new iam.PolicyStatement({ sid: "StackResourcesGlobal", actions: stackTaggedGlobal.sort(), resources: ["*"], conditions: stackTag }));
  }
  stackTaggedRegional.sort();
  for (let i = 0, n = 1; i < stackTaggedRegional.length; i += 150, n++) {
    out.push(new iam.PolicyStatement({
      sid: `StackResources${n}`, actions: stackTaggedRegional.slice(i, i + 150), resources: ["*"],
      conditions: { ...stackTag, ...region },
    }));
  }
  // Everything else that writes: scoped per IAM resource type by the generator
  // (cfn-exec-permissions.json "_resourceScoping", from the Service Authorization Reference
  // and the resource schemas). For each resource type an action acts on:
  //   requestTag  - it creates the resource: the request must carry project=auto-heal, which
  //                 bin/app.ts puts on every resource (applyProjectTags), and the type sends
  //                 its tags in the create call
  //   resourceTag - an existing resource of a type the stacks create: it must carry
  //                 CloudFormation's aws:cloudformation:stack-name tag for a solution stack,
  //                 which only CloudFormation can set
  //   tagging     - a tag write: on such a stack resource, or adding project=auto-heal
  //   upsert      - a create-or-update call: either of the two conditions above
  //   arn         - its ARNs in this account and region only (types CloudFormation does not
  //                 tag, and VPC parts that may belong to an adopted VPC)
  // IaC/test/deployment-iam.test.ts checks every resource of a tag-on-create type carries
  // the project tag.
  const scoping: Record<string, [string, string[]][]> = CFN_PERMISSIONS._resourceScoping as any ?? {};
  const projectTag = { StringEquals: { [`aws:RequestTag/${PROJECT_TAG.key}`]: PROJECT_TAG.value } };
  const kindConditions: Record<string, Record<string, unknown>[]> = {
    requestTag: [{ StringEquals: { ...projectTag.StringEquals, ...region.StringEquals } }],
    resourceTag: [{ ...stackTag, ...region }],
    arn: [region],
  };
  const servicePrefix = (f: string) => {
    // Same rule as _service_prefix in IaC/scripts/gen-cfn-exec-permissions.py.
    const parts = f.split(":");
    return `${parts.slice(0, 5).join(":")}:${(parts.slice(5).join(":")).startsWith("/") ? "/*" : "*"}`;
  };
  const arn = (f: string) => f.replace(/\$\{Partition\}/g, P).replace(/\$\{Region\}/g, R).replace(/\$\{Account\}/g, A);
  // IAM matches a "*" in an ARN pattern against any characters.
  const covers = (pattern: string, target: string) =>
    new RegExp(`^${pattern.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*")}$`).test(target);
  // One statement per condition. ProjectResources merges on each service's ARN prefix: the
  // stack tag is a property of the resource, so the condition decides what matches.
  // CreateWithProjectTag keeps the typed ARNs, because aws:RequestTag says nothing about
  // the existing resources a create call also references. Unconditioned ("arn") groups merge
  // per service only when the union covers no type the action has under a condition.
  type Group = { svc: string; kind: string; arns: Set<string>; actions: Set<string> };
  const groups = new Map<string, Group>();
  const add = (key: string, svc: string, kind: string, a: string, arns: string[]) => {
    const g = groups.get(key) ?? { svc, kind, arns: new Set<string>(), actions: new Set<string>() };
    arns.forEach((x) => g.arns.add(x));
    g.actions.add(a);
    groups.set(key, g);
  };
  const conditionedArns = new Map<string, Set<string>>();
  const unscoped: string[] = [];
  for (const a of regional) {
    const entry = scoping[a];
    if (!entry) { unscoped.push(a); continue; }
    const cond = new Set(entry.filter(([k]) => k !== "arn").flatMap(([, x]) => x));
    conditionedArns.set(a, cond);
    for (const [kind, arns] of entry) {
      if (kind === "arn") continue;
      // A tag write, or a create-or-update call (PutMetricAlarm, PutDashboard, PutRule),
      // is allowed on a stack resource, or when the request carries project=auto-heal.
      for (const k of kind === "tagging" || kind === "upsert" ? ["resourceTag", "requestTag"] : [kind]) {
        const targets = k === "resourceTag" ? arns.map((x) => (x === "*" ? "*" : servicePrefix(x))) : arns;
        add(`${k}|${targets.includes("*") ? "*" : ""}`, "", k, a, targets);
      }
    }
  }
  const arnUnion = new Map<string, Set<string>>();
  for (const a of regional) {
    for (const [kind, arns] of scoping[a] ?? []) {
      if (kind !== "arn") continue;
      const svc = a.split(":")[0];
      const u = arnUnion.get(svc) ?? new Set<string>();
      arns.forEach((x) => u.add(x));
      arnUnion.set(svc, u);
    }
  }
  for (const a of regional) {
    for (const [kind, arns] of scoping[a] ?? []) {
      if (kind !== "arn") continue;
      const svc = a.split(":")[0];
      const union = arnUnion.get(svc)!;
      const clash = [...conditionedArns.get(a) ?? []].some((c) => [...union].some((u) => covers(u, c)));
      add(clash ? `${svc}|arn|${a}` : `${svc}|arn|`, svc, kind, a, clash ? arns : [...union]);
    }
  }
  const title = (s: string) => s.replace(/(^|-)([a-z0-9])/g, (_m, _d, c: string) => c.toUpperCase());
  const named: Record<string, string> = { resourceTag: "ProjectResources", requestTag: "CreateWithProjectTag" };
  const used = new Map<string, number>();
  for (const g of [...groups.values()].sort((x, y) => (x.kind + x.svc).localeCompare(y.kind + y.svc))) {
    const base = g.svc ? `${title(g.svc)}${title(g.kind)}` : named[g.kind];
    const actions = [...g.actions].sort();
    for (let i = 0; i < actions.length; i += 80) {
      const k = (used.get(base) ?? 0) + 1;
      used.set(base, k);
      out.push(new iam.PolicyStatement({
        sid: `${base}${k > 1 ? k : ""}`,
        actions: actions.slice(i, i + 80), resources: [...g.arns].sort().map(arn), conditions: kindConditions[g.kind][0],
      }));
    }
  }

  // SAMPLE SCOPE: what is left keeps Resource "*", limited to the deployment region. It is
  // reads, actions the Service Authorization Reference gives no resource type (so IAM
  // accepts only "*"), and actions the reference does not list. docs/iam/README.md lists
  // every write among them ("Actions that keep Resource *"). Review them before production use.
  const noResourceType = new Set([...(CFN_PERMISSIONS._unscopable ?? []), ...(CFN_PERMISSIONS._notInReference ?? [])]);
  const wildcardWrites = unscoped.filter((a) => noResourceType.has(a) && !a.includes("*")).sort();
  const reads = unscoped.filter((a) => !wildcardWrites.includes(a)).sort();
  if (wildcardWrites.length) {
    out.push(new iam.PolicyStatement({ sid: "RegionalNoResourceType", actions: wildcardWrites, resources: ["*"], conditions: region }));
  }
  for (let i = 0, k = 1; i < reads.length; i += 150, k++) {
    out.push(new iam.PolicyStatement({ sid: `RegionalReads${k}`, actions: reads.slice(i, i + 150), resources: ["*"], conditions: region }));
  }
  // CloudFormation invokes the Lambda functions behind custom resources.
  out.push(new iam.PolicyStatement({
    sid: "InvokeCustomResourceProviders",
    actions: ["lambda:InvokeFunction"],
    resources: [`arn:${P}:lambda:${R}:${A}:function:auto-heal-*`, ...stacks.map((s) => `arn:${P}:lambda:${R}:${A}:function:${s}-*`)],
  }));
  return out;
}

/**
 * Pack statements into exactly `count` groups that each fit an IAM managed policy (6,144
 * characters). `first` always goes in group 1, so the guard-rail Denies sit in the policy
 * every bootstrap attaches. A fixed count keeps an update from deleting a policy that is
 * still attached to the CDK execution role; unused groups hold `filler`.
 */
export function packStatements(
  first: iam.PolicyStatement[], rest: iam.PolicyStatement[], count: number,
  filler: () => iam.PolicyStatement, budget = 6000,
): iam.PolicyStatement[][] {
  // Sized at the deployed length with the longest partition, region and account values
  // (unresolved token strings are longer); IaC/test/deployment-iam.test.ts checks each
  // policy against IAM's 6,144-character limit the same way.
  const size = (s: iam.PolicyStatement) => JSON.stringify(s.toStatementJson())
    .replace(/\$\{Token\[AWS\.Partition\.\d+\]\}/g, "aws-us-gov")
    .replace(/\$\{Token\[AWS\.Region\.\d+\]\}/g, "ap-southeast-55")
    .replace(/\$\{Token\[AWS\.AccountId\.\d+\]\}/g, "111122223333").length + 1;
  const bins = [{ used: first.reduce((n, s) => n + size(s), 0), stmts: [...first] }];
  for (const s of [...rest].sort((a, b) => size(b) - size(a))) {
    const n = size(s);
    const bin = bins.find((b) => b.used + n <= budget);
    if (bin) { bin.stmts.push(s); bin.used += n; } else bins.push({ used: n, stmts: [s] });
  }
  if (bins.length > count) {
    throw new Error(`CloudFormation execution permissions need ${bins.length} managed policies; raise the count (max 10 per role)`);
  }
  while (bins.length < count) bins.push({ used: 0, stmts: [filler()] });
  return bins.map((b) => b.stmts);
}
