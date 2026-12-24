#!/usr/bin/env python3
"""Phase 1 — Dataset builder for Cosmos 3 closed-loop training.

Reads verified episode records from s3://<bucket>/verified/, applies a READINESS GATE,
and (only if the gate passes) emits curated training datasets:

  - PLANNER SFT   : (goal + KB context) -> validated plan, from VERIFIED SUCCESSES.
  - PLANNER DPO   : (chosen, rejected) preference pairs from guardrail-corrections and
                    from discrepancies (self-report success but camera says failed).
  - DETECT SFT    : frame -> objects, only where a physical action keyed on the detection
                    was verified to succeed.

Records are emitted in the model's NATIVE chat/JSON format (Cosmos 3 trains on
`caption_json` = its inference format; see docs/cosmos3-finetune-toolchain.md), so
training stays aligned with inference. Split is TIME-BASED (older=train, newer=val/test)
to avoid session leakage.

CRITICAL: this builder REFUSES to emit a trainable dataset until the readiness gate is
met. Its job is as much to say "not ready, here's why" as to produce data.

SOURCES:
  --source verified  (default): real-hardware episodes under s3://<bucket>/verified/.
  --source sim                 : Isaac Sim episodes under s3://<bucket>/sim_episodes/
                                 [dt=<dt>/]. The outcome label is lifted from the nested
                                 `sim_ground_truth.verified_outcome`, and the human-
                                 validation gate checks are WAIVED (sim ground truth is the
                                 authoritative oracle — there is no human-in-the-loop). The
                                 count and goal-diversity checks still apply, and the
                                 outcome mix follows the sim data spec §8: 40–60% success
                                 and >=15% discrepancy episodes.

Usage:
    # real-hardware verified episodes
    python3 build_dataset.py [--bucket <training-bucket>] [--region us-east-2]
                             [--out-version v1] [--force]

    # Isaac Sim episodes for a date partition
    python3 build_dataset.py --source sim --dt 2026-09-22 \
                             --bucket <training-bucket> --region us-east-2 --out-version v1

    # preview the gate without writing anything (exit 3 = NOT READY)
    python3 build_dataset.py --source sim --region us-east-2 --dry-run

--bucket defaults to $TRAINING_BUCKET, else auto-heal-training-<account>-<region> (the
bucket TrainingStack creates, which holds the Isaac Sim episodes and that the deployed
training pipeline reads).

Exit codes: 0 = gate passed (dataset + manifest written, or --dry-run/--force);
3 = gate NOT met. On a failed gate (without --dry-run) the manifest is overwritten with
gate_passed=false so a stale passing manifest cannot be reused by train.py.

Design: docs/cosmos-closed-loop-training-design.md
"""

import argparse
import datetime
import hashlib
import json
import os
import sys
from collections import Counter

import boto3

# Exit codes. A NON-ZERO exit is what makes the SageMaker Pipeline's BuildDatasetGate
# step FAIL (and stop the pipeline before the GPU training step starts). Returning 0 on a
# failed gate would mark the step green and let the pipeline proceed.
EXIT_OK = 0
EXIT_GATE_NOT_MET = 3


def _default_bucket(region):
    """TRAINING_BUCKET env wins; otherwise auto-heal-training-<account>-<region> (the
    bucket TrainingStack creates). Pass --bucket to target any other bucket explicitly."""
    env = os.environ.get("TRAINING_BUCKET")
    if env:
        return env
    acct = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
    return f"auto-heal-training-{acct}-{region}"

def _require_own_bucket(s3, region):
    """Make every S3 call this script makes fail unless the bucket is owned by the
    caller's own account (ExpectedBucketOwner), so a bucket someone else registered
    can never feed episodes into training or receive the dataset."""
    acct = boto3.client("sts", region_name=region).get_caller_identity()["Account"]

    def _add_owner(params, **_):
        params.setdefault("ExpectedBucketOwner", acct)

    for op in ("ListObjectsV2", "GetObject", "PutObject"):
        s3.meta.events.register(f"provide-client-params.s3.{op}", _add_owner)


# --- Readiness gate thresholds (design doc Phase gates) ----------------------
GATE = {
    "min_episodes": 500,          # total labelled episodes
    "min_successes": 150,         # positive trajectories (SFT needs these)
    "min_success_ratio": 0.30,    # healthy mix, not almost-all-failures
    "min_human_validated": 20,    # representative human-labelled sample
    "min_human_agreement": 0.90,  # camera verifier trusted vs human (outcome-level)
    "min_distinct_goals": 8,      # task diversity (not one template)
}

# Isaac Sim batch coverage contract (docs/isaac-sim-episode-data-spec.md §8). Replaces
# the real-hardware min_success_ratio for --source sim; adds the discrepancy check.
SIM_GATE = {
    "success_ratio_range": (0.40, 0.60),  # 40–60% success per delivered batch
    "min_discrepancy_ratio": 0.15,        # >=15% false-success hard negatives
}

# Actions Cosmos may plan (kept in sync with the agent allowlist).
PLAN_ACTIONS = {"detect_objects", "move_to_object", "pick_object", "drive",
                "arm_control", "place_at_object", "speak", "get_lidar_scan"}


def _load_verified(s3, bucket):
    recs = []
    token = None
    while True:
        kw = {"Bucket": bucket, "Prefix": "verified/"}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        for o in resp.get("Contents", []):
            if o["Key"].endswith(".json"):
                try:
                    recs.append(json.loads(s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read()))
                except Exception as e:
                    print(f"skip {o['Key']}: {e}")
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
    return recs


def _load_sim(s3, bucket, dt=None):
    """Load Isaac Sim episodes from s3://<bucket>/sim_episodes/[dt=<dt>/].

    Reads only the per-episode `episode.json` objects (ignores the frame image dirs and
    batch manifests). Each episode is normalized to the common record shape via
    `_normalize_sim` so the rest of the builder (labelling, planner-SFT, DPO, split) is
    source-agnostic. Pass `dt` to restrict to a single date partition (e.g. 2026-09-22).
    """
    prefix = "sim_episodes/"
    if dt:
        prefix += f"dt={dt}/"
    recs = []
    token = None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        for o in resp.get("Contents", []):
            key = o["Key"]
            # Only the episode descriptor; skip meta.json, manifests, and frame dirs.
            if key.endswith("/episode.json"):
                try:
                    rec = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                    recs.append(_normalize_sim(rec))
                except Exception as e:
                    print(f"skip {key}: {e}")
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
    return recs


def _normalize_sim(rec):
    """Map an Isaac Sim episode.json onto the common record shape the builder expects.

    Sim episodes carry the authoritative outcome under `sim_ground_truth` (the simulator
    IS the oracle), and there is no human-in-the-loop. We lift that onto the top-level
    fields the rest of the builder reads, so no downstream branching on source is needed:
      - verified_outcome  <- sim_ground_truth.verified_outcome
      - discrepancy       <- sim_ground_truth.discrepancy
      - verifier_label    <- {mechanism: failure_mode or narrative}  (used by DPO)
    The original `sim_ground_truth` is left intact for provenance.
    """
    sgt = rec.get("sim_ground_truth") or {}
    if rec.get("verified_outcome") is None:
        rec["verified_outcome"] = sgt.get("verified_outcome")
    if rec.get("discrepancy") is None:
        rec["discrepancy"] = bool(sgt.get("discrepancy"))
    if not rec.get("verifier_label"):
        mech = sgt.get("failure_mode") or sgt.get("narrative") or ""
        rec["verifier_label"] = {"mechanism": mech}
    return rec


def _label(rec):
    """Authoritative outcome: human training_label if present, else camera verified_outcome."""
    if rec.get("training_label"):
        return rec["training_label"]
    return rec.get("verified_outcome")


def readiness(recs, source="verified"):
    """Return (ready: bool, report: dict) evaluating the gate.

    For source="sim" the human-validation checks (human_validated, human_agreement) are
    WAIVED: Isaac Sim episodes have no human-in-the-loop because the simulator ground truth
    (sim_ground_truth) is itself the authoritative oracle. All other checks — episode count,
    success count, success ratio, and goal diversity — still apply unchanged, so a sim run
    must still bring enough balanced, diverse, successful episodes to be trainable.
    """
    labelled = [r for r in recs if _label(r) in ("success", "failed", "partial")]
    successes = [r for r in labelled if _label(r) == "success"]
    human = [r for r in recs if r.get("human_feedback")]
    agree = [r for r in human if (r["human_feedback"].get("outcome_agrees_with_camera")
                                  if r["human_feedback"].get("outcome_agrees_with_camera") is not None
                                  else r["human_feedback"].get("agrees_with_camera"))]
    goals = {r.get("goal", "") for r in labelled}
    n = len(labelled)
    ratio = (len(successes) / n) if n else 0.0
    agreement = (len(agree) / len(human)) if human else 0.0

    checks = {
        "episodes": (n, GATE["min_episodes"], n >= GATE["min_episodes"]),
        "successes": (len(successes), GATE["min_successes"], len(successes) >= GATE["min_successes"]),
        "distinct_goals": (len(goals), GATE["min_distinct_goals"], len(goals) >= GATE["min_distinct_goals"]),
    }
    if source == "sim":
        # Isaac Sim batches follow the coverage contract in
        # docs/isaac-sim-episode-data-spec.md §8: 40–60% success, >=15% discrepancy.
        lo, hi = SIM_GATE["success_ratio_range"]
        checks["success_ratio"] = (round(ratio, 2), f"{lo}..{hi}", lo <= ratio <= hi)
        disc = [r for r in labelled if r.get("discrepancy")]
        disc_ratio = (len(disc) / n) if n else 0.0
        checks["discrepancy_ratio"] = (round(disc_ratio, 2), SIM_GATE["min_discrepancy_ratio"],
                                       disc_ratio >= SIM_GATE["min_discrepancy_ratio"])
    else:
        checks["success_ratio"] = (round(ratio, 2), GATE["min_success_ratio"],
                                   ratio >= GATE["min_success_ratio"])
    # Human-validation checks apply only to real-hardware ("verified") data. Sim is the oracle.
    if source != "sim":
        checks["human_validated"] = (len(human), GATE["min_human_validated"],
                                     len(human) >= GATE["min_human_validated"])
        checks["human_agreement"] = (round(agreement, 2), GATE["min_human_agreement"],
                                     agreement >= GATE["min_human_agreement"])
    else:
        print("  (source=sim: human-validation gate checks WAIVED — sim_ground_truth is the oracle)")

    ready = all(c[2] for c in checks.values())
    return ready, {"checks": checks, "n_labelled": n, "n_success": len(successes)}


# --- Training-pair construction (Cosmos-native message/JSON format) ----------

def _planner_target(rec):
    """The plan we want the model to have produced, as JSON (the SFT target)."""
    plan = rec.get("plan") or {}
    steps = [{k: v for k, v in s.items() if k in ("action", "target", "arg")}
             for s in plan.get("steps", []) if s.get("action") in PLAN_ACTIONS]
    return {"reasoning": plan.get("reasoning", ""), "steps": steps}


def _planner_sft_example(rec):
    """(goal -> validated plan) for a VERIFIED SUCCESS, in chat/JSON format."""
    tgt = _planner_target(rec)
    if not tgt["steps"]:
        return None
    return {
        "kind": "planner_sft",
        "episode_id": rec["episode_id"],
        "messages": [
            {"role": "system", "content": "You are a robot task planner. Output a JSON plan of discrete steps."},
            {"role": "user", "content": f"GOAL: {rec.get('goal')}"},
        ],
        "target": json.dumps(tgt),
    }


def _planner_dpo_pair(rec):
    """(chosen, rejected) preference pair.

    - Guardrail correction: the executed/validated plan is chosen; a plan containing the
      offending step (e.g. drive-after-grasp, or a blind place after a failed targeted
      place) is rejected. We synthesise the rejected side from the failure mechanism.
    - Discrepancy: self-report success but camera failed -> the produced plan/trajectory
      is the REJECTED side (it led to a false success); no chosen unless a later success
      exists for the same goal (left to a future join).
    """
    chosen = _planner_target(rec)
    if not chosen["steps"]:
        return None
    mech = (rec.get("verifier_label") or {}).get("mechanism") or rec.get("cosmos_narrative") or ""
    if rec.get("discrepancy"):
        # The trajectory that produced a false success is the rejected side.
        return {
            "kind": "planner_dpo",
            "episode_id": rec["episode_id"],
            "prompt": f"GOAL: {rec.get('goal')}",
            "rejected": json.dumps(chosen),
            "rejected_reason": f"led to a false success / {mech[:160]}",
            "chosen": None,   # filled by a later same-goal success join (future work)
        }
    return None


def _dedup_key(ex):
    return hashlib.sha256(json.dumps(ex.get("messages") or ex.get("prompt"), sort_keys=True).encode()).hexdigest()


def build(recs):
    """Return {planner_sft:[], planner_dpo:[], detect_sft:[]} (unsplit)."""
    out = {"planner_sft": [], "planner_dpo": [], "detect_sft": []}
    seen = set()
    for r in sorted(recs, key=lambda x: x.get("t_start_ms", 0)):
        lbl = _label(r)
        if lbl == "success":
            ex = _planner_sft_example(r)
            if ex and _dedup_key(ex) not in seen:
                seen.add(_dedup_key(ex)); out["planner_sft"].append(ex)
        # preference pairs from discrepancies / guardrail corrections
        dpo = _planner_dpo_pair(r)
        if dpo:
            out["planner_dpo"].append(dpo)
    return out


def time_split(items, val_frac=0.15, test_frac=0.15):
    """Older -> train, newest -> val/test. Items assumed already time-sorted-ish; we sort
    by episode_id (embeds a timestamp) to be safe."""
    items = sorted(items, key=lambda x: x.get("episode_id", ""))
    n = len(items)
    n_test = int(n * test_frac); n_val = int(n * val_frac)
    train = items[: n - n_val - n_test]
    val = items[n - n_val - n_test: n - n_test]
    test = items[n - n_test:]
    return train, val, test


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--bucket", default=None,
                    help="training bucket (default: $TRAINING_BUCKET, else auto-heal-training-<account>-<region>)")
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--out-version", default="v1")
    ap.add_argument("--source", choices=["verified", "sim"], default="verified",
                    help="episode source: 'verified' (real-hardware, s3://.../verified/) "
                         "or 'sim' (Isaac Sim, s3://.../sim_episodes/)")
    ap.add_argument("--dt", default=None,
                    help="when --source sim, restrict to a single date partition, e.g. 2026-09-22")
    ap.add_argument("--force", action="store_true", help="emit datasets even if the gate fails (for pipeline testing only)")
    ap.add_argument("--dry-run", action="store_true", help="report only, do not write to S3")
    args = ap.parse_args(argv)
    if not args.bucket:
        args.bucket = _default_bucket(args.region)

    s3 = boto3.client("s3", region_name=args.region)
    _require_own_bucket(s3, args.region)
    if args.source == "sim":
        src_desc = f"sim_episodes/" + (f"dt={args.dt}/" if args.dt else "(all partitions)")
        print(f"source: Isaac Sim  —  s3://{args.bucket}/{src_desc}")
        recs = _load_sim(s3, args.bucket, dt=args.dt)
    else:
        print(f"source: verified  —  s3://{args.bucket}/verified/")
        recs = _load_verified(s3, args.bucket)
    print(f"loaded {len(recs)} episode records")
    ready, rep = readiness(recs, source=args.source)

    print("=== READINESS GATE ===")
    for name, (val, thr, ok) in rep["checks"].items():
        need = f"in {thr}" if isinstance(thr, str) else f">= {thr}"
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {val} (need {need})")
    print(f"  overall: {'READY ✅' if ready else 'NOT READY ❌'}")

    ds = build(recs)
    print("\n=== DATASET (candidate) ===")
    for k, v in ds.items():
        print(f"  {k}: {len(v)} examples")

    base = f"datasets/{args.out_version}"
    manifest = {
        "version": args.out_version,
        "built_at": datetime.datetime.utcnow().isoformat() + "Z",
        "gate_passed": ready,
        "source": args.source,
        "source_partition": args.dt if args.source == "sim" else None,
        "counts": {k: len(v) for k, v in ds.items()},
        "source_episodes": len(recs),
        "checks": {name: {"value": val, "need": thr, "pass": ok}
                   for name, (val, thr, ok) in rep["checks"].items()},
    }

    if not ready and not args.force:
        print("\nGate not met — NOT emitting a trainable dataset. "
              "Accumulate more successful, diverse episodes and rerun.")
        if args.dry_run:
            print("--dry-run: not writing to S3.")
        else:
            # Overwrite the manifest with gate_passed=false so a STALE manifest from an
            # earlier passing run can never let train.py fine-tune on an old dataset.
            # Dataset JSONL files are deliberately NOT written.
            _put_manifest(s3, args.bucket, base, manifest)
        # Non-zero exit -> the pipeline's BuildDatasetGate step FAILS and the pipeline
        # stops here, before the GPU training step is launched.
        return EXIT_GATE_NOT_MET
    if not ready and args.force:
        print("\n⚠️ --force: emitting despite failed gate (PIPELINE TEST ONLY — not for training). "
              "The manifest still records gate_passed=false, so train.py will refuse it.")

    if args.dry_run:
        print("\n--dry-run: not writing to S3.")
        return EXIT_OK

    for name, items in ds.items():
        tr, va, te = time_split(items)
        for split, rows in (("train", tr), ("val", va), ("test", te)):
            body = "\n".join(json.dumps(r) for r in rows).encode()
            key = f"{base}/{name}/{split}.jsonl"
            s3.put_object(Bucket=args.bucket, Key=key, Body=body,
                          ContentType="application/x-ndjson", Tagging="data-classification=training")
            print(f"  wrote s3://{args.bucket}/{key} ({len(rows)})")
    # Manifest is written LAST, after every dataset file, so a reader never sees
    # gate_passed=true pointing at a partially written dataset.
    _put_manifest(s3, args.bucket, base, manifest)
    return EXIT_OK


def _put_manifest(s3, bucket, base, manifest):
    s3.put_object(Bucket=bucket, Key=f"{base}/manifest.json",
                  Body=json.dumps(manifest, indent=2).encode(), ContentType="application/json")
    print(f"  wrote s3://{bucket}/{base}/manifest.json (gate_passed={manifest['gate_passed']})")


if __name__ == "__main__":
    sys.exit(main())
