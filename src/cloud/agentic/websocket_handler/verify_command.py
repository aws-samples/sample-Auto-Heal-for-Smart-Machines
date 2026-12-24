"""Operator `verify` command + human validation capture for closed-loop training.

Handled entirely in the WebSocket Lambda (no robot / AgentCore involvement), so it is
fast and cannot interfere with a running task.

Commands (typed in the chat):
  - "verify"                    -> show the verification result for the latest episode
  - "verify <episode_id>"       -> show verification for a specific episode
  - after a verify, the operator replies with a validation:
      "correct"                 -> human agrees with the camera verdict
      "wrong: <note>"           -> human disagrees; note is the ground truth
      "partial: <note>"         -> human marks partial with a note
    The human label is stored back onto the verified record as `human_feedback` — the
    authoritative calibration signal for the camera verifier (design doc §"human anchor").

Per-connection pending state (which episode is awaiting validation) is kept in the
DynamoDB connections table under `pending_verify`.
"""

import datetime
import json
import os

import boto3

REGION = os.environ.get("AWS_REGION", "us-east-2")
_s3 = boto3.client("s3", region_name=REGION)


def _training_bucket():
    """$TRAINING_BUCKET (set by AgenticStack), else the account/region-scoped bucket."""
    env = os.environ.get("TRAINING_BUCKET")
    if env:
        return env
    acct = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    return f"auto-heal-training-{acct}-{REGION}"


TRAINING_BUCKET = _training_bucket()


def is_verify_command(text):
    t = (text or "").strip().lower()
    return t == "verify" or t.startswith("verify ")


def is_validation_reply(text, pending):
    """True if there's a pending verify for this connection and text looks like a verdict."""
    if not pending:
        return False
    t = (text or "").strip().lower()
    return t.startswith(("correct", "agree", "yes", "wrong", "incorrect", "no", "partial", "disagree"))


def _latest_verified_key():
    """Most recent object under verified/ (lexical order ~ chronological by our key naming)."""
    latest = None
    token = None
    while True:
        kw = {"Bucket": TRAINING_BUCKET, "Prefix": "verified/"}
        if token:
            kw["ContinuationToken"] = token
        resp = _s3.list_objects_v2(**kw)
        for o in resp.get("Contents", []):
            if o["Key"].endswith(".json") and (latest is None or o["LastModified"] > latest[1]):
                latest = (o["Key"], o["LastModified"])
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
    return latest[0] if latest else None


def _find_verified_key(episode_id):
    resp = _s3.list_objects_v2(Bucket=TRAINING_BUCKET, Prefix="verified/")
    for o in resp.get("Contents", []):
        if episode_id in o["Key"]:
            return o["Key"]
    return None


def _load(key):
    return json.loads(_s3.get_object(Bucket=TRAINING_BUCKET, Key=key)["Body"].read())


def format_verification(rec):
    """Human-readable verification summary for the chat."""
    vl = rec.get("verifier_label") or {}
    camera_verdict = vl.get("verified_outcome", rec.get("camera_outcome"))
    cosmos_verdict = rec.get("cosmos_outcome")
    authoritative = rec.get("verified_outcome")
    lines = [
        f"🔎 **Verification — {rec.get('goal','(unknown goal)')}**",
        f"• Episode: `{rec.get('episode_id')}`",
        f"• Robot self-report: **{rec.get('self_report_outcome')}**",
    ]
    # Lead with the AUTHORITATIVE outcome, not the raw camera sub-verdict — when the
    # two verifier models disagree this is `needs_review` (held), NOT the camera's
    # possibly-wrong "success". Then show each model's verdict so the reviewer sees why.
    if authoritative == "needs_review":
        lines.append("• Verdict: **⏸ NEEDS REVIEW — the two verifiers disagree** (not auto-labeled)")
    else:
        lines.append(f"• Verdict: **{authoritative}**")
    lines.append(f"   – Camera (Claude): **{camera_verdict}**"
                 + (f" — {vl.get('reason')}" if vl.get("reason") else ""))
    if cosmos_verdict:
        lines.append(f"   – Cosmos: **{cosmos_verdict}**")
    if vl.get("mechanism"):
        lines.append(f"• Mechanism (robot log): {vl.get('mechanism')}")
    if rec.get("cosmos_narrative"):
        lines.append(f"• Cosmos narrative: {rec.get('cosmos_narrative')}")
    if rec.get("models_disagree"):
        lines.append(f"• ⚠️ **Models disagree** — camera says *{camera_verdict}*, "
                     f"Cosmos says *{cosmos_verdict}*. Your call decides the training label.")
    elif rec.get("discrepancy"):
        lines.append("• ⚠️ **Discrepancy**: robot claimed success but the camera says otherwise.")
    lines.append("")
    lines.append("Please validate: reply **correct**, or **wrong: <what actually happened>**, "
                 "or **partial: <note>**. Your answer is saved as the training label.")
    return "\n".join(lines)


def handle_verify(text):
    """Return (message, pending_state). pending_state is stored on the connection."""
    parts = (text or "").strip().split(maxsplit=1)
    episode_id = parts[1].strip() if len(parts) > 1 else None
    try:
        key = _find_verified_key(episode_id) if episode_id else _latest_verified_key()
        if not key:
            return ("No verified episodes found yet. Run a task first, then `verify`.", None)
        rec = _load(key)
        return (format_verification(rec), {"key": key, "episode_id": rec.get("episode_id")})
    except Exception as e:  # noqa: BLE001
        return (f"Could not load verification: {str(e)[:150]}", None)


def _parse_validation(text):
    """Map the operator reply to (explicit_verdict, human_outcome, note).

    explicit_verdict: what the operator said literally — 'correct' | 'wrong' | 'partial'.
    human_outcome: the operator's outcome for the task — 'success' | 'failed' | 'partial'
                   (inferred; 'correct' means "the camera outcome is right").
    """
    t = (text or "").strip()
    low = t.lower()
    note = t.split(":", 1)[1].strip() if ":" in t else ""
    if low.startswith(("correct", "agree", "yes")):
        return "correct", None, note      # human outcome == camera outcome
    if low.startswith("partial"):
        return "partial", "partial", note
    # Explicit outcome replies (useful under needs_review): "success" / "failed".
    if low.startswith("success") or low.startswith("succeeded"):
        return "wrong", "success", note
    if low.startswith(("failed", "fail", "miss")):
        return "wrong", "failed", note
    # wrong / incorrect / no / disagree — the human is asserting a failure/miss unless the
    # note clearly says it actually succeeded.
    human_outcome = "success" if any(w in low for w in ("did succeed", "actually placed", "was placed", "success")) else "failed"
    return "wrong", human_outcome, note


def handle_validation(text, pending):
    """Store the human label on the verified record. Returns a confirmation message.

    Distinguishes OUTCOME agreement (did the camera get success/failed right? — the
    metric that matters for trusting automated labels) from a NARRATIVE correction
    (the operator adds detail but the pass/fail verdict still matches).
    """
    try:
        key = pending["key"]
        rec = _load(key)
        camera_outcome = (rec.get("verifier_label") or {}).get("verified_outcome", rec.get("verified_outcome"))
        verdict, human_outcome, note = _parse_validation(text)

        # Under needs_review the two verifiers disagreed, so a bare "correct" is
        # ambiguous (correct about WHICH verdict?). Require an explicit outcome.
        if rec.get("verified_outcome") == "needs_review" and verdict == "correct" and not note:
            return ("This episode is **held for review** because the camera and Cosmos "
                    f"verifiers disagree (camera said *{camera_outcome}*, Cosmos said "
                    f"*{rec.get('cosmos_outcome')}*). Please state the actual result "
                    "explicitly: **success**, or **wrong: <what happened>**, or "
                    "**partial: <note>** — not just 'correct'.", pending)

        if verdict == "correct":
            human_outcome = camera_outcome            # operator affirms the camera outcome
        # Did the human's OUTCOME match the camera's outcome?
        outcome_agrees = (human_outcome == camera_outcome)

        rec["human_feedback"] = {
            "verdict": verdict,                       # correct | wrong | partial (literal)
            "human_outcome": human_outcome,           # success | failed | partial
            "camera_outcome": camera_outcome,
            "outcome_agrees_with_camera": outcome_agrees,
            "note": note,
            "raw": text.strip()[:500],
            "at": datetime.datetime.utcnow().isoformat() + "Z",
        }
        # Human outcome is always the authoritative training label.
        rec["training_label"] = human_outcome
        rec["training_label_source"] = "human" if not outcome_agrees else "camera+human"
        _s3.put_object(Bucket=TRAINING_BUCKET, Key=key,
                       Body=json.dumps(rec).encode(), ContentType="application/json",
                       Tagging="data-classification=training")
        if verdict == "correct":
            return "✅ Recorded: you confirmed the camera verdict. Saved as a training label."
        if outcome_agrees:
            return ("✅ Recorded. Your note refines the mechanism but the outcome "
                    f"(**{human_outcome}**) matches the camera. Saved as the training label."
                    + (f" Note: {note}" if note else ""))
        return (f"✅ Recorded your correction — true outcome **{human_outcome}** "
                f"(camera said {camera_outcome})"
                + (f": {note}" if note else "")
                + ". Saved as the authoritative training label.")
    except Exception as e:  # noqa: BLE001
        return f"Could not save your validation: {str(e)[:150]}"
