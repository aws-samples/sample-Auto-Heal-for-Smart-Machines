#!/usr/bin/env python3
"""Generate IaC/lib/cfn-exec-permissions.json: the IAM actions CloudFormation needs for each
resource type the stacks create, taken from the AWS CloudFormation resource-provider schemas
(handlers.create/read/update/delete permissions).

  python3 IaC/scripts/gen-cfn-exec-permissions.py <CloudformationSchema.zip> <types> <out.json> <sar-dir>

<CloudformationSchema.zip>  https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip
<types>                     a cdk.out directory (every *.template.json is read), or a JSON list
                            of resource types. IaC/test/deployment-iam.test.ts fails and names
                            any synthesized type that is missing from the output.
<sar-dir>                   one JSON file per service from the AWS Service Authorization
                            Reference (https://servicereference.us-east-1.amazonaws.com/).

Schemas contain a few action names that IAM does not have; they are renamed or dropped below
and reported. Resource types without published handler permissions (Custom::*,
AWS::CloudFormation::CustomResource) are listed under "_noSchema"; cfn-exec-statements.ts covers
them. Which actions are left out because the stacks do not use the feature is decided in
cfn-exec-statements.ts (FEATURE_GATED), not here.

"_stackTagScoped" lists the actions that change or delete an existing resource and accept
aws:ResourceTag on every IAM resource type they act on, and that only CloudFormation resource
types with tagging.cloudFormationSystemTags list. cfn-exec-statements.ts allows them only on
resources that carry CloudFormation's aws:cloudformation:stack-name tag for a solution stack.
Actions that create resources are not in the list: the new resource has no tag yet.
"""
import datetime
import json
import os
import re
import sys
import zipfile

HANDLERS = ("create", "read", "update", "delete")
SCHEMA_URL = "https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip"
# Wrong service prefixes or casing in published schemas.
RENAME_PREFIX = {"efs:": "elasticfilesystem:"}
RENAME = {"s3:getObject": "s3:GetObject", "kms:GenerateDataKeyWithoutPlainText": "kms:GenerateDataKeyWithoutPlaintext"}
# Not IAM actions (an S3 REST operation name, and a HEAD request, which IAM authorizes as GetObject).
DROP = {"s3:REST.PUT.OBJECT", "s3:GetObjectMetadata"}

# Verbs that create a resource or a sub-resource, or add to one: the new part carries no tag.
CREATE_VERB = re.compile(r"^(Create|Run|Import|Request|Allocate|Register|Publish|Copy|Authorize|Start|Put|Add|Associate|Attach|Enable)")
RESOURCE_TAG = "aws:ResourceTag/${TagKey}"
# Pass the tag test but act on a resource CloudFormation does not tag:
NOT_STACK_TAGGED = {
    "ec2:DisassociateAddress",            # the instance's primary network interface
    "ec2:DetachVolume",                   # root volumes created by RunInstances
    "sagemaker:DeleteApp",                # Studio apps, created by users
    "bedrock-agentcore:PassCapacityProvider",  # a pass check, not a change
    "apigateway:POST", "apigateway:PUT",  # HTTP verbs that create API Gateway resources
    # Children AgentCore creates for a runtime (its workload identity and DEFAULT endpoint).
    "bedrock-agentcore:DeleteWorkloadIdentity",
    "bedrock-agentcore:DeleteAgentRuntimeEndpoint", "bedrock-agentcore:UpdateAgentRuntimeEndpoint",
}
# Services that cfn-exec-statements.ts scopes with tighter statements of their own
# (project ARNs, kms:ViaService, the SageMaker domain tag).
GOVERNED_ELSEWHERE = {"kms", "s3", "elasticfilesystem", "dynamodb", "sns", "secretsmanager", "ssm", "ecr", "sts"}


def cfn_system_tagged(schema):
    """True when CloudFormation adds its aws:cloudformation:* tags to this resource type."""
    tagging = schema.get("tagging")
    return isinstance(tagging, dict) and tagging.get("taggable") is True and tagging.get("cloudFormationSystemTags") is True


def stack_tag_scoped(type_actions, schemas, sar_dir):
    """Actions that change or delete an existing resource, accept aws:ResourceTag on every
    IAM resource type they act on, and are listed only by CloudFormation resource types that
    carry CloudFormation's aws:cloudformation:stack-name tag."""
    sar = {}
    for name in os.listdir(sar_dir):
        with open(os.path.join(sar_dir, name)) as f:
            d = json.load(f)
        res = {r["Name"]: r.get("ConditionKeys") or [] for r in d.get("Resources", [])}
        sar[d["Name"]] = ({a["Name"]: a for a in d["Actions"]}, res)
    owners = {}
    for t, actions in type_actions.items():
        for a in actions:
            owners.setdefault(a, []).append(t)
    out = []
    for action in sorted(owners):
        svc, name = action.split(":", 1)
        if svc in GOVERNED_ELSEWHERE or action in NOT_STACK_TAGGED or CREATE_VERB.match(name) or svc not in sar:
            continue
        if not all(cfn_system_tagged(schemas.get(t, {})) for t in owners[action]):
            continue
        acts, res = sar[svc]
        a = acts.get(name)
        if not a:
            continue
        p = a["Annotations"]["Properties"]
        if p["IsTaggingOnly"] or not (p["IsWrite"] or p["IsPermissionManagement"]) or not a.get("Resources"):
            continue
        action_keys = a.get("ActionConditionKeys") or []
        if all(RESOURCE_TAG in (r.get("ConditionKeys") or res.get(r["Name"], [])) or RESOURCE_TAG in action_keys
               for r in a["Resources"]):
            out.append(action)
    return out


# ---------------------------------------------------------------------------- per-resource scoping
# CloudFormation namespace -> IAM service prefix, for matching IAM resource types to the
# CloudFormation types the stacks create.
CFN_NAMESPACE = {
    "EC2": "ec2", "ElasticLoadBalancingV2": "elasticloadbalancing", "AutoScaling": "autoscaling",
    "Events": "events", "IoT": "iot", "Logs": "logs", "SageMaker": "sagemaker", "Bedrock": "bedrock",
    "BedrockAgentCore": "bedrock-agentcore", "CloudWatch": "cloudwatch", "KinesisVideo": "kinesisvideo",
    "OpenSearchServerless": "aoss", "Lambda": "lambda", "XRay": "xray",
}
# IAM resource type -> CloudFormation type, where the names differ.
IAM_TO_CFN = {
    ("ec2", "elastic-ip"): "AWS::EC2::EIP",
    ("elasticloadbalancing", "loadbalancer/app/"): "AWS::ElasticLoadBalancingV2::LoadBalancer",
    ("elasticloadbalancing", "listener/app"): "AWS::ElasticLoadBalancingV2::Listener",
    ("elasticloadbalancing", "listener-rule/app"): "AWS::ElasticLoadBalancingV2::ListenerRule",
    ("events", "rule-on-default-event-bus"): "AWS::Events::Rule",
    ("iot", "rule"): "AWS::IoT::TopicRule",
    ("kinesisvideo", "channel"): "AWS::KinesisVideo::SignalingChannel",
    ("cognito-idp", "userpool"): "AWS::Cognito::UserPool",
    ("cognito-identity", "identitypool"): "AWS::Cognito::IdentityPool",
}
# The VPC can be adopted (-c vpcId): these may belong to the customer, untagged.
ADOPTABLE = {("ec2", t) for t in ("vpc", "subnet", "route-table", "internet-gateway", "natgateway", "image")}
# Resources that get tags in a create call although no template declares them (an
# instance's root volume and network interface).
TAGGED_WITHOUT_TEMPLATE = {("ec2", "volume"), ("ec2", "network-interface")}
# Verbs that make a new resource of the type named after them.
CREATING = re.compile(r"^(Create|Run|Allocate|Put)(.+)$")
NOUN_ALIASES = {"address": "elastic-ip", "metricalarm": "alarm"}
REQUEST_TAG = "aws:RequestTag/${TagKey}"
# An action's ARN list above this length is replaced by the service's account-and-region prefix.
MAX_ARNS = 8


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _cfn_type_for(svc, iam_type, synthesized):
    if (svc, iam_type) in IAM_TO_CFN:
        t = IAM_TO_CFN[(svc, iam_type)]
        return t if t in synthesized else None
    for t in synthesized:
        parts = t.split("::")
        if len(parts) == 3 and CFN_NAMESPACE.get(parts[1]) == svc and _norm(parts[2]) == _norm(iam_type):
            return t
    return None


def _arn_patterns(formats):
    out = []
    for f in formats:
        f = f.replace("${Partition}", "@P").replace("${Region}", "@R").replace("${Account}", "@A")
        out.append(re.sub(r"\$\{[^}]+\}", "*", f).replace("@P", "${Partition}").replace("@R", "${Region}").replace("@A", "${Account}"))
    return out


def _service_prefix(fmt):
    # Same rule as servicePrefix in IaC/lib/cfn-exec-statements.ts.
    head = fmt.split(":", 5)
    rest = head[5] if len(head) > 5 else ""
    return ":".join(head[:5]) + (":/*" if rest.startswith("/") else ":*")


def resource_scoping(type_actions, create_actions, update_actions, schemas, sar, synthesized, skip, skip_services):
    """For each write action that names IAM resource types: the condition to put on each
    resource type, and its ARN patterns. Kinds:
      requestTag  - the action creates this resource; the request must carry project=auto-heal
                    (CDK tags every taggable resource, and the type is tagged on create)
      resourceTag - an existing resource the stacks create and CloudFormation tags
      tagging     - tag writes on such a resource (either of the two conditions above)
      upsert      - a create-or-update call: the request tag, or the stack tag on the existing resource
      arn         - only the type's ARNs in this account and region
    Actions the reference gives no resource type are returned in a separate list (they need
    Resource "*"), except creates whose resources send tags on create, which get the request
    tag on "*". Every action that has a resource type gets at least its ARNs.
    Also returns which CloudFormation types each request-tag create makes, and the read-only
    actions."""
    owners = {}
    for t, actions in type_actions.items():
        for a in actions:
            owners.setdefault(a, []).append(t)
    scoping, unscopable, unknown, read_only = {}, [], [], []
    request_tag_types = {}
    for action in sorted(owners):
        svc, name = action.split(":", 1)
        if svc == "iam":
            continue
        acts = {k.lower(): v for k, v in sar[svc][0].items()} if svc in sar else {}
        if name.lower() in acts:
            p0 = acts[name.lower()]["Annotations"]["Properties"]
            if not (p0["IsWrite"] or p0["IsPermissionManagement"]):
                read_only.append(action)
        if svc in skip_services or action in skip:
            continue
        if name.lower() not in acts:
            unknown.append(action)
            continue
        a = acts[name.lower()]
        p = a["Annotations"]["Properties"]
        if not (p["IsWrite"] or p["IsPermissionManagement"]):
            continue
        resources = a.get("Resources") or []
        action_keys = a.get("ActionConditionKeys") or []
        m = CREATING.match(name)
        noun = _norm(m.group(2)) if m else ""
        noun = _norm(NOUN_ALIASES.get(noun, noun))
        if not resources:
            creators = [t for t in owners[action] if action in create_actions.get(t, ())
                        and noun and noun.endswith(_norm(t.split("::")[2]))]
            if not p["IsTaggingOnly"] and REQUEST_TAG in action_keys and _creates_tagged(creators, schemas):
                request_tag_types[action] = sorted(creators)
                scoping[action] = [["requestTag", ["*"]]]
            else:
                unscopable.append(action)
            continue
        kinds = {}
        for r in resources:
            rname = r["Name"]
            rkeys = (r.get("ConditionKeys") or sar[svc][1].get(rname, {}).get("ConditionKeys") or []) + action_keys
            cfn = _cfn_type_for(svc, rname, synthesized)
            tagging = (schemas.get(cfn, {}).get("tagging") or {}) if cfn else {}
            system_tagged = tagging.get("taggable") is True and tagging.get("cloudFormationSystemTags") is True
            short = _norm(cfn.split("::")[2]) if cfn else ""
            names_it = noun in {_norm(rname), short, _norm(rname) + "s", short + "s"}
            created = bool(cfn and names_it and action in create_actions.get(cfn, ())
                           and tagging.get("tagOnCreate") is True and tagging.get("taggable") is True
                           and REQUEST_TAG in rkeys)
            if p["IsTaggingOnly"]:
                # Tags are only written on resources the stacks create; other types are
                # used only when none is left (below).
                if not cfn and (svc, rname) not in TAGGED_WITHOUT_TEMPLATE:
                    continue
                if not system_tagged or RESOURCE_TAG not in rkeys:
                    kind = "arn"
                else:
                    kind = "tagging" if REQUEST_TAG in rkeys else "resourceTag"
            elif created and action in update_actions.get(cfn, ()):
                # Create-or-update calls (PutMetricAlarm, PutDashboard, PutRule): an update
                # need not send tags, so it must also match on the existing stack resource.
                kind = "upsert" if system_tagged and RESOURCE_TAG in rkeys else "arn"
                if kind == "upsert":
                    request_tag_types.setdefault(action, [])
                    if cfn not in request_tag_types[action]:
                        request_tag_types[action].append(cfn)
            elif created:
                kind = "requestTag"
                request_tag_types.setdefault(action, [])
                if cfn not in request_tag_types[action]:
                    request_tag_types[action].append(cfn)
            elif system_tagged and (svc, rname) not in ADOPTABLE and RESOURCE_TAG in rkeys:
                kind = "resourceTag"
            else:
                kind = "arn"
            formats = _arn_patterns(sar[svc][1].get(rname, {}).get("ARNFormats") or [])
            if formats:
                kinds.setdefault(kind, []).extend(formats)
        if not kinds:
            # A tag write whose types no template creates (firehose:TagDeliveryStream):
            # limit it to those types' ARNs rather than leave it on "*".
            for r in resources:
                kinds.setdefault("arn", []).extend(_arn_patterns(sar[svc][1].get(r["Name"], {}).get("ARNFormats") or []))
        groups = []
        for kind, arns in sorted(kinds.items()):
            arns = sorted(set(arns))
            # Collapse a long list only when it is the action's only group: a service-wide
            # prefix would otherwise also cover the types another group puts a condition on.
            if len(arns) > MAX_ARNS and len(kinds) == 1:
                arns = sorted({_service_prefix(f) for f in arns})
            groups.append([kind, arns])
        if groups:
            scoping[action] = groups
        else:
            # Has resource types but none could be scoped (no ARN format): never "no resource type".
            raise SystemExit(f"{action}: the reference lists resource types but none has an ARN format")
    return scoping, unscopable, unknown, request_tag_types, read_only


def _creates_tagged(creators, schemas):
    """The CloudFormation types that create with this action all send their tags on create."""
    return bool(creators) and all(
        (schemas.get(t, {}).get("tagging") or {}).get("tagOnCreate") is True
        and (schemas.get(t, {}).get("tagging") or {}).get("taggable") is True for t in creators)


def load_sar(sar_dir):
    """{service: ({action: entry}, {resource type: entry})} from Service Authorization Reference files."""
    sar = {}
    for name in os.listdir(sar_dir):
        with open(os.path.join(sar_dir, name)) as f:
            d = json.load(f)
        sar[d["Name"]] = ({a["Name"]: a for a in d["Actions"]}, {r["Name"]: r for r in d.get("Resources", [])})
    return sar


def load_types(path):
    if os.path.isdir(path):
        types = set()
        for name in os.listdir(path):
            if name.endswith(".template.json"):
                with open(os.path.join(path, name)) as f:
                    types.update(r["Type"] for r in json.load(f).get("Resources", {}).values())
        return sorted(types)
    with open(path) as f:
        return json.load(f)


def normalize(action, dropped):
    if action in DROP:
        dropped.add(action)
        return None
    for old, new in RENAME_PREFIX.items():
        if action.startswith(old):
            return new + action[len(old):]
    return RENAME.get(action, action)


def main(schema_zip, types_path, out_path, sar_dir):
    types = [t for t in load_types(types_path) if t.startswith("AWS::") and t != "AWS::CDK::Metadata"]
    schemas = {}
    with zipfile.ZipFile(schema_zip) as z:
        for name in z.namelist():
            if name.endswith(".json"):
                s = json.loads(z.read(name))
                schemas[s.get("typeName")] = s
    out, missing, dropped = {}, [], set()
    for t in types:
        handlers = schemas.get(t, {}).get("handlers") or {}
        actions = {normalize(a, dropped) for h in HANDLERS for a in handlers.get(h, {}).get("permissions", [])}
        actions.discard(None)
        if actions:
            out[t] = sorted(actions)
        else:
            missing.append(t)
    out["_noSchema"] = sorted(missing)
    type_actions = {t: a for t, a in out.items() if not t.startswith("_")}
    out["_stackTagScoped"] = stack_tag_scoped(type_actions, schemas, sar_dir)
    sar = load_sar(sar_dir)
    create_actions, update_actions = {}, {}
    for t in type_actions:
        handlers = schemas.get(t, {}).get("handlers") or {}
        create_actions[t] = {normalize(a, set()) for a in handlers.get("create", {}).get("permissions", [])}
        update_actions[t] = {normalize(a, set()) for a in handlers.get("update", {}).get("permissions", [])}
    (out["_resourceScoping"], out["_unscopable"], out["_notInReference"],
     out["_requestTagTypes"], out["_readOnly"]) = resource_scoping(
        type_actions, create_actions, update_actions, schemas, sar, set(type_actions), set(out["_stackTagScoped"]),
        # Scoped by cfn-exec-statements.ts itself (project ARNs, kms:ViaService). EFS keeps
        # its domain-tag delete statement, so only its other actions are scoped here.
        GOVERNED_ELSEWHERE - {"elasticfilesystem"} | {"route53", "cloudfront"})
    out["_source"] = [SCHEMA_URL, "https://servicereference.us-east-1.amazonaws.com/", datetime.date.today().isoformat()]
    with open(out_path, "w") as f:
        json.dump(out, f, indent=1, sort_keys=True)
        f.write("\n")
    print(f"{len(type_actions)} types with handler permissions; no schema: {missing}; dropped: {sorted(dropped)}; "
          f"stack-tag scoped: {len(out['_stackTagScoped'])}; resource-scoped: {len(out['_resourceScoping'])}; "
          f"no resource type: {len(out['_unscopable'])}; not in the reference: {len(out['_notInReference'])}")


if __name__ == "__main__":
    main(*sys.argv[1:5])
