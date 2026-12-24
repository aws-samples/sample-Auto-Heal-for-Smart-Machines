#!/usr/bin/env python3
"""Camera-verifier vs human agreement metric for closed-loop training.

Scans verified/ episode records that have human_feedback and reports how often the
automated CAMERA verdict agreed with the operator's validation. This is the calibration
signal from the design: while agreement is low, keep human-in-the-loop; once it is high
and stable over enough samples, automated camera labels can be trusted to reduce human
review.

Usage:
    python3 agreement_metric.py [--bucket <training-bucket>] [--region us-east-2] [--days 30]

Reports overall agreement, a breakdown, and the disagreement cases (which are the ones
worth inspecting — either a verifier error or a mislabeled episode).
"""

import argparse
import os
import json
from collections import Counter

import boto3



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

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bucket", default=None,
                    help="training bucket (default: $TRAINING_BUCKET, else auto-heal-training-<account>-<region>)")
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--prefix", default="verified/")
    args = ap.parse_args()
    args.bucket = args.bucket or default_training_bucket(args.region)

    s3 = boto3.client("s3", region_name=args.region)

    validated = 0        # episodes with human_feedback
    agree = 0            # camera agreed with human
    disagree = []        # list of (episode_id, camera, human_note)
    by_camera = Counter()
    total = 0

    token = None
    while True:
        kw = {"Bucket": args.bucket, "Prefix": args.prefix}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        for o in resp.get("Contents", []):
            if not o["Key"].endswith(".json"):
                continue
            total += 1
            try:
                rec = json.loads(s3.get_object(Bucket=args.bucket, Key=o["Key"])["Body"].read())
            except Exception:
                continue
            hf = rec.get("human_feedback")
            if not hf:
                continue
            validated += 1
            cam = (rec.get("verifier_label") or {}).get("verified_outcome", rec.get("verified_outcome"))
            by_camera[cam] += 1
            # Prefer the new outcome-level agreement; fall back to the old field.
            agrees = hf.get("outcome_agrees_with_camera")
            if agrees is None:
                agrees = hf.get("agrees_with_camera")
            if agrees:
                agree += 1
            else:
                disagree.append((rec.get("episode_id"), cam, hf.get("human_outcome"), hf.get("note", "")))
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")

    print(f"verified episodes total:        {total}")
    print(f"human-validated:                {validated}")
    if validated:
        rate = 100.0 * agree / validated
        print(f"camera-vs-human agreement:      {agree}/{validated}  ({rate:.0f}%)")
        print(f"camera verdict distribution:    {dict(by_camera)}")
        if disagree:
            print("\ndisagreements (inspect these):")
            for ep, cam, human, note in disagree:
                print(f"  - {ep}: camera={cam} human={human} :: {note[:80]}")
        # Simple trust guidance
        if validated >= 20 and rate >= 90:
            print("\n➡️  Agreement is high over a meaningful sample — automated camera labels look trustworthy;")
            print("    consider sampling human review instead of validating every episode.")
        else:
            print("\n➡️  Keep human-in-the-loop: not enough validated samples or agreement below 90%.")
    else:
        print("No human-validated episodes yet. Use the chat `verify` command and validate a few.")


if __name__ == "__main__":
    main()
