#!/usr/bin/env python3
"""Aggregate Cosmos 3 plan quality across recorded episodes.

For every episode: each plan's validity (actions, arguments, physical sequencing — see
src/cloud/agentic/planner.py) and adherence (longest common subsequence of planned vs
executed tool steps; precision = share of executed steps that were on plan, recall =
share of planned steps that were carried out). Episodes recorded before the metrics
existed are scored on the fly with the same code.

  python3 src/cloud/training/plan_metrics.py --region us-east-1 [--since 2026-10-30] [--json]
  python3 src/cloud/training/plan_metrics.py --local-dir /path/to/episodes

Bucket default: $TRAINING_BUCKET, else auto-heal-training-<account>-<region>.
"""

import argparse
import collections
import glob
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agentic"))
import planner  # noqa: E402


def load_episodes(args):
    if args.local_dir:
        for f in glob.glob(os.path.join(args.local_dir, "**", "*.json"), recursive=True):
            try:
                yield json.load(open(f))
            except (OSError, ValueError):
                continue
        return
    import boto3
    sess = boto3.session.Session(profile_name=args.profile, region_name=args.region)
    bucket = args.bucket or os.environ.get("TRAINING_BUCKET") or \
        f"auto-heal-training-{sess.client('sts').get_caller_identity()['Account']}-{args.region}"
    s3 = sess.client("s3")
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="episodes/"):
        for o in page.get("Contents", []):
            k = o["Key"]
            if not k.endswith(".json") or k.count("/") != 2:   # episodes/dt=<d>/<id>.json only
                continue
            if args.since and k.split("/")[1].removeprefix("dt=") < args.since:
                continue
            try:
                yield json.loads(s3.get_object(Bucket=bucket, Key=k)["Body"].read())
            except Exception:  # noqa: BLE001
                continue


def score_episode(ep):
    """plan_metrics as stored, else computed now (legacy episodes: validity re-checked)."""
    pm = ep.get("plan_metrics")
    if pm:
        return pm
    plans = ep.get("plans") or ([ep["plan"]] if ep.get("plan") else [])
    if not plans:
        return {"n_plans": 0, "plans": []}
    steps = ep.get("steps") or []
    out = []
    for i, p in enumerate(plans):
        lo = p.get("first_step_index", 0)
        hi = plans[i + 1].get("first_step_index", len(steps)) if i + 1 < len(plans) else len(steps)
        v = p.get("valid")
        issues = p.get("issues")
        mv, fixes = p.get("model_valid"), p.get("auto_fixes")
        if v is None:   # legacy (pre-grounding) plans: these were raw model output
            chk = planner.validate_plan({"steps": p.get("steps") or []})
            v, issues, mv = chk["valid"], chk["issues"], chk["valid"]
        out.append({"index": i, "source": p.get("source"), "valid": v, "model_valid": mv,
                    "auto_fixes": len(fixes) if fixes is not None else None,
                    "issues": len(issues or []), "issue_text": issues or [],
                    "repaired": p.get("repaired"), "side_frames_used": p.get("side_frames_used"),
                    "latency_ms": p.get("latency_ms"),
                    **planner.adherence(p.get("steps"), steps[lo:hi])})
    return {"n_plans": len(out), "plans": out, "legacy": True}


def summarize(episodes):
    n_ep = n_with = 0
    plans = []
    for ep in episodes:
        n_ep += 1
        pm = score_episode(ep)
        if pm["n_plans"]:
            n_with += 1
            plans += pm["plans"]

    def mean(xs):
        xs = [x for x in xs if x is not None]
        return round(statistics.mean(xs), 3) if xs else None

    issue_kinds = collections.Counter()
    for p in plans:
        for t in p.get("issue_text") or []:
            issue_kinds[t.split(":", 1)[-1].strip().split("'")[0][:60]] += 1
    lat = sorted(p["latency_ms"] for p in plans if p.get("latency_ms"))
    return {
        "episodes": n_ep, "episodes_with_plan": n_with, "plans": len(plans),
        "valid_rate": mean([1.0 if p.get("valid") else 0.0 for p in plans]),
        "model_valid_rate": mean([(1.0 if p.get("model_valid") else 0.0) if p.get("model_valid") is not None
                                  else (1.0 if p.get("valid") else 0.0) for p in plans]),
        "mean_auto_fixes": mean([p.get("auto_fixes") for p in plans if p.get("auto_fixes") is not None]),
        "mean_issues": mean([p.get("issues") for p in plans]),
        "repaired_rate": mean([1.0 if p.get("repaired") else 0.0 for p in plans if p.get("repaired") is not None]),
        "adherence_precision": mean([p.get("precision") for p in plans]),
        "adherence_recall": mean([p.get("recall") for p in plans]),
        "plans_with_side_frames": sum(1 for p in plans if p.get("side_frames_used")),
        "latency_ms_p50": lat[len(lat) // 2] if lat else None,
        "by_source": dict(collections.Counter(p.get("source") for p in plans)),
        "top_issues": issue_kinds.most_common(8),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default=os.environ.get("AWS_REGION"))
    ap.add_argument("--profile")
    ap.add_argument("--bucket")
    ap.add_argument("--since", help="YYYY-MM-DD (episode date partition)")
    ap.add_argument("--local-dir")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if not args.local_dir and not args.region:
        ap.error("--region (or --local-dir) is required")
    rep = summarize(load_episodes(args))
    if args.json:
        print(json.dumps(rep, indent=2))
        return
    for k, v in rep.items():
        print(f"{k:24} {v}")


if __name__ == "__main__":
    main()
