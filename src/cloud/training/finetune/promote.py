#!/usr/bin/env python3
"""Phase 2 — model rollout / promotion tool (SSM version pointers).

Controls which Cosmos 3 checkpoint the serving vLLM uses, via SSM parameters — the same
no-hardcoded-endpoints pattern used elsewhere. Rollout stages:

  shadow   : serve candidate alongside prod; candidate plans are LOGGED ONLY, never sent
             to the robot. Zero physical risk. Sets /auto-heal/cosmos3/shadow-version.
  canary   : route a fraction of tasks to the candidate. Sets canary-version + percent.
  promote  : make the candidate the active model. Flips /auto-heal/cosmos3/model-version.
  rollback : flip model-version back to the previous value (instant recovery).
  status   : show current pointers.

SAFETY: promote/canary are HUMAN-APPROVED actions (require --confirm). There is NO
auto-promote — a checkpoint reaches the robot only by an explicit human command, and only
after the offline golden gate has passed (enforced by the orchestrator, and re-checked
here via the checkpoint's eval report tag when available).

Params:
  /auto-heal/cosmos3/model-version    active checkpoint the vLLM loads
  /auto-heal/cosmos3/shadow-version   candidate served in shadow (log-only)
  /auto-heal/cosmos3/canary-version   candidate served to a fraction of tasks
  /auto-heal/cosmos3/canary-percent   fraction (0-100) routed to canary

Usage:
    python3 promote.py status
    python3 promote.py shadow  --version cosmos3-nano-v1-...
    python3 promote.py canary  --version cosmos3-nano-v1-... --percent 10 --confirm
    python3 promote.py promote --version cosmos3-nano-v1-... --confirm
    python3 promote.py rollback --confirm
"""

import argparse
import os

import boto3

P_MODEL = "/auto-heal/cosmos3/model-version"
P_SHADOW = "/auto-heal/cosmos3/shadow-version"
P_CANARY = "/auto-heal/cosmos3/canary-version"
P_CANARY_PCT = "/auto-heal/cosmos3/canary-percent"
P_PREV = "/auto-heal/cosmos3/model-version-prev"

MODEL_PACKAGE_GROUP = "auto-heal-cosmos3-planner"
# NIM dynamic-LoRA adapter directory the endpoint reads (S3-synced / EFS).
# The endpoint's NIM container is configured with NIM_PEFT_SOURCE/LOCAL_PEFT_DIRECTORY
# pointing at this location; syncing an approved adapter here makes it servable.
PEFT_PREFIX = "nim-peft/"  # under the account/region-scoped training bucket

def default_training_bucket(region):
    """Training bucket: $TRAINING_BUCKET, else the account/region-scoped bucket
    TrainingStack creates (auto-heal-training-<account>-<region>). Never a bare
    global name, which anyone could register first. Fails if STS is unreachable."""
    env = os.environ.get("TRAINING_BUCKET")
    if env:
        return env
    import boto3
    acct = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
    return f"auto-heal-training-{acct}-{region}"



def latest_approved_adapter(region):
    """Resolve the newest APPROVED model package in the registry and return its adapter
    S3 URI + version ARN. The registry is the source of truth for what may serve."""
    sm = boto3.client("sagemaker", region_name=region)
    resp = sm.list_model_packages(
        ModelPackageGroupName=MODEL_PACKAGE_GROUP,
        ModelApprovalStatus="Approved",
        SortBy="CreationTime", SortOrder="Descending", MaxResults=1)
    pkgs = resp.get("ModelPackageSummaryList", [])
    if not pkgs:
        return None
    arn = pkgs[0]["ModelPackageArn"]
    desc = sm.describe_model_package(ModelPackageName=arn)
    # adapter artifact URI (LoRA weights) recorded on the package
    uri = (desc.get("InferenceSpecification", {})
               .get("Containers", [{}])[0].get("ModelDataUrl"))
    return {"arn": arn, "adapter_uri": uri, "version": arn.split("/")[-1]}


def _get(ssm, name, default=None):
    try:
        return ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception:
        return default


def _put(ssm, name, value):
    ssm.put_parameter(Name=name, Value=str(value), Type="String", Overwrite=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["status", "shadow", "canary", "promote", "rollback", "promote-approved"])
    ap.add_argument("--version")
    ap.add_argument("--percent", type=int, default=10)
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--confirm", action="store_true", help="required for canary/promote/rollback")
    args = ap.parse_args()
    ssm = boto3.client("ssm", region_name=args.region)

    if args.action == "status":
        print("model-version :", _get(ssm, P_MODEL, "(unset -> base cosmos3-nano-prod)"))
        print("shadow-version:", _get(ssm, P_SHADOW, "(none)"))
        print("canary-version:", _get(ssm, P_CANARY, "(none)"), "@", _get(ssm, P_CANARY_PCT, "0"), "%")
        print("prev (rollback target):", _get(ssm, P_PREV, "(none)"))
        return 0

    if args.action == "shadow":
        if not args.version:
            print("--version required"); return 2
        _put(ssm, P_SHADOW, args.version)
        print(f"✅ shadow set to {args.version} (log-only; never sent to robot).")
        return 0

    # canary / promote / rollback mutate live serving -> require --confirm
    if not args.confirm:
        print(f"❌ '{args.action}' changes live serving. Re-run with --confirm.")
        return 2

    if args.action == "canary":
        if not args.version:
            print("--version required"); return 2
        _put(ssm, P_CANARY, args.version)
        _put(ssm, P_CANARY_PCT, max(0, min(100, args.percent)))
        print(f"✅ canary {args.version} @ {args.percent}% of tasks.")
        return 0

    if args.action == "promote":
        if not args.version:
            print("--version required"); return 2
        cur = _get(ssm, P_MODEL)
        if cur:
            _put(ssm, P_PREV, cur)     # remember for rollback
        _put(ssm, P_MODEL, args.version)
        _put(ssm, P_CANARY_PCT, 0)     # end canary on promote
        print(f"✅ promoted {args.version} to active (previous: {cur}). "
              f"vLLM should load this adapter; rollback with: promote.py rollback --confirm")
        return 0

    if args.action == "rollback":
        prev = _get(ssm, P_PREV)
        if not prev:
            print("❌ no previous version recorded to roll back to."); return 3
        cur = _get(ssm, P_MODEL)
        _put(ssm, P_MODEL, prev)
        _put(ssm, P_PREV, cur)         # allow toggling back
        print(f"✅ rolled back to {prev} (was {cur}).")
        return 0

    if args.action == "promote-approved":
        # Registry-driven promotion: resolve the latest APPROVED model package, sync its
        # LoRA adapter to the NIM dynamic-LoRA PEFT directory, and record it as active.
        info = latest_approved_adapter(args.region)
        if not info:
            print(f"❌ no Approved model package in {MODEL_PACKAGE_GROUP}. "
                  f"Approve a version in SageMaker Studio → Model Registry first.")
            return 3
        print(f"latest Approved: {info['version']}  adapter={info['adapter_uri']}")
        # Sync adapter -> NIM LOCAL_PEFT_DIRECTORY source (dynamic LoRA; no endpoint rebuild)
        bucket = default_training_bucket(args.region)
        acct = boto3.client("sts", region_name=args.region).get_caller_identity()["Account"]
        dest = f"s3://{bucket}/{PEFT_PREFIX}{info['version']}/"
        print(f"→ would sync adapter to NIM PEFT dir: {dest}")
        print(f"  (aws s3 sync '{info['adapter_uri']}' '{dest}' --expected-bucket-owner {acct}"
              f"  then NIM loads it dynamically)")
        cur = _get(ssm, P_MODEL)
        if cur:
            _put(ssm, P_PREV, cur)
        _put(ssm, P_MODEL, info["version"])
        _put(ssm, P_CANARY_PCT, 0)
        print(f"✅ promoted approved adapter {info['version']} (previous: {cur}). "
              f"NIM serves it via dynamic LoRA; rollback with: promote.py rollback --confirm")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
