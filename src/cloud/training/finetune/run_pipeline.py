#!/usr/bin/env python3
"""Phase 2 — training pipeline orchestrator (SKELETON).

Chains the closed-loop training stages and STOPS at the first gate that fails. Intended to
be the logic a Step Functions state machine (or a CI job) would run; here it is a single
runnable script so the whole flow is inspectable and testable end-to-end.

Stages:
  1. BUILD   — run build_dataset (readiness gate). Stop if NOT ready.
  2. TRAIN   — run the LoRA train entry (itself re-checks the manifest gate). Stop on fail.
  3. EVAL    — offline golden-set gate on the resulting checkpoint. Stop if any regression.
  4. REGISTER— record the checkpoint + eval report; leave promotion to a HUMAN via
               promote.py (shadow -> canary -> promote). NEVER auto-promotes.

Design: docs/cosmos-closed-loop-training-design.md
Usage:
    python3 run_pipeline.py --region us-east-2 [--version v1]
"""

import argparse
import sys
import os
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
TRAINING = os.path.join(HERE, "..")

# The stages run in this process: each stage module's main(argv) is called directly.
sys.path[:0] = [HERE, TRAINING]
import build_dataset  # noqa: E402
import eval_harness  # noqa: E402
import train  # noqa: E402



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

def _run(desc, stage_main, argv):
    """Run one stage's main(argv) in this process and return its exit code. A stage that
    raises counts as failed (rc 1), so the gates below decide, as for a crashed process."""
    print(f"\n===== {desc} =====")
    print("$", stage_main.__module__, " ".join(argv))
    try:
        rc = stage_main(argv)
    except SystemExit as e:  # argparse errors and explicit exits inside a stage
        rc = 0 if e.code is None else (e.code if isinstance(e.code, int) else 1)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        rc = 1
    return rc or 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--version", default="v1")
    ap.add_argument("--bucket", default=None,
                    help="training bucket (default: $TRAINING_BUCKET, else auto-heal-training-<account>-<region>)")
    args = ap.parse_args()
    args.bucket = args.bucket or default_training_bucket(args.region)

    # 1. BUILD + readiness gate. build_dataset emits a manifest only if the gate passes;
    #    in dry-run it just reports. We run it for-real: if not ready, it won't write a
    #    trainable dataset and the train step will then refuse.
    rc = _run("STAGE 1 — build dataset + readiness gate", build_dataset.main,
              ["--bucket", args.bucket, "--region", args.region, "--out-version", args.version])
    # build_dataset returns 0 even when not-ready (it reports); the train gate is the hard stop.

    # 2. TRAIN — refuses unless manifest.gate_passed. dry-run here validates the gate wiring
    #    without launching a GPU job; a real run drops --dry-run once the trainer is wired.
    rc = _run("STAGE 2 — LoRA fine-tune (gated)", train.main,
              ["--config", os.path.join(HERE, "config.yaml"), "--region", args.region, "--dry-run"])
    if rc != 0:
        print(f"\n⛔ Pipeline STOPPED at TRAIN gate (rc={rc}). "
              f"Most likely: dataset gate not met (not enough successful/validated episodes) "
              f"or unresolved recipe placeholders. This is expected until data is ready.")
        return rc

    # 3. EVAL — offline golden-set gate on the candidate. (Skeleton: scores the stub; a real
    #    run would load the freshly-trained adapter and score it. Any golden regression fails.)
    rc = _run("STAGE 3 — offline golden-set eval gate", eval_harness.main, ["--candidate", "stub"])
    if rc != 0:
        print("\n⛔ Pipeline STOPPED at EVAL gate — a golden case regressed. Candidate rejected.")
        return rc

    # 4. REGISTER — record + hand off to human-approved rollout.
    print("\n===== STAGE 4 — register checkpoint =====")
    print("Candidate passed build + train-gate + golden eval.")
    print("NEXT (human-approved, NOT automatic):")
    print("  promote.py shadow  --version <ckpt>            # log-only on live traffic")
    print("  promote.py canary  --version <ckpt> --percent 10 --confirm")
    print("  promote.py promote --version <ckpt> --confirm  # flip SSM model-version")
    print("  promote.py rollback --confirm                  # instant revert")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
