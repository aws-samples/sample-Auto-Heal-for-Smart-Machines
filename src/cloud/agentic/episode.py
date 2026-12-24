"""Phase 0 closed-loop training instrumentation: episode logging.

Records one structured JSONL episode per operator task to the training bucket. The
record captures the INTENT (goal, plan, per-step tool + args + the robot's SELF-REPORT)
and the time window [t_start, t_end] that indexes the KVS verification-camera clip.

It deliberately records `self_report` only — NOT a verified outcome. Per the design
(docs/cosmos-closed-loop-training-design.md), the label comes later from an independent
verifier (Claude + Cosmos) that watches the KVS clip. This module is the "intent" half.

Everything here is BEST-EFFORT: any failure is swallowed so it can never block or alter
a robot action or the agent turn.
"""

import datetime
import json
import logging
import os
import threading
import time
import uuid

import boto3

logger = logging.getLogger(__name__)

REGION = os.environ.get("AWS_REGION_NAME") or os.environ.get("AWS_REGION")
if not REGION:
    raise RuntimeError(
        "No AWS region configured: set AWS_REGION_NAME or AWS_REGION. "
        "Refusing to start with a hardcoded fallback region."
    )


def _default_training_bucket():
    """Region/account-scoped training bucket name (no hardcoded single-region bucket).

    The stack sets TRAINING_BUCKET explicitly; this default is used only if the env
    var is absent, and resolves the account from STS so it targets the IN-REGION
    bucket (a bare `auto-heal-training` is a single global name that only exists in
    one region, which made the Frankfurt agent write cross-region and get AccessDenied).
    """
    env = os.environ.get("TRAINING_BUCKET")
    if env:
        return env
    try:
        acct = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
        return f"auto-heal-training-{acct}-{REGION}"
    except Exception as e:  # noqa: BLE001
        # Fail closed: no bare global bucket name (anyone could own it). Episode
        # writes are best-effort and will log a failure instead.
        logger.warning("TRAINING_BUCKET unset and STS unavailable; episode logging off: %s", e)
        return ""


TRAINING_BUCKET = _default_training_bucket()

_s3 = boto3.client("s3", region_name=REGION)

# Current episode for the in-flight turn. AgentCore serves one turn per container at a
# time, and Strands may invoke tools on a different thread than the request handler, so a
# process-global (not thread-local) is used — otherwise tool-thread record_step() calls
# would not see the episode started on the handler thread (observed: empty steps).
_lock = threading.Lock()
_current = {"episode": None}

# Which code and which container handled an episode. AgentCore keeps a session on the
# container it started on, so after a deploy an old session can still run old code;
# this makes that visible in every episode instead of needing log forensics.
_CONTAINER_STARTED = datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"


def _runtime_identity():
    import socket
    return {
        "code_fingerprint": os.environ.get("AUTO_HEAL_CODE_FINGERPRINT", "unknown"),
        "git_commit": os.environ.get("AUTO_HEAL_GIT_COMMIT", "unknown"),
        "container": socket.gethostname(),
        "container_started": _CONTAINER_STARTED,
    }


def _now_ms():
    return int(time.time() * 1000)


def start(goal, session_id, model_version=None):
    """Begin recording a new episode. Called at the start of a turn."""
    try:
        ep = {
            "episode_id": f"ep-{datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}",
            "goal": goal,
            "session_id": session_id,
            "model_version": model_version or os.environ.get("COSMOS_MODEL_VERSION", "cosmos3-nano-prod"),
            "t_start_ms": _now_ms(),
            "t_end_ms": None,
            "runtime": _runtime_identity(),
            "kvs_stream": "auto-heal-rover-camera",   # the side verification camera
            "plan": None,                  # the LAST plan of the turn (kept for compatibility)
            "plans": [],                   # every plan of the turn (re-plans included), with inputs
            "plan_metrics": None,          # validity + adherence per plan (see finish)
            "steps": [],
            "frames": [],                  # captured planner/detect input frames (see record_frame)
            "verify_keyframes": [],        # side-camera keyframes copied out of KVS (see finish)
            "robot_states": [],            # per-step robot telemetry extracted from self_reports
            "kb_context": None,            # knowledge-base facts/learnings used at plan time
            "lidar_readouts": [],          # EVERY obstacle-sector read this turn (see set_lidar_readout)
            "self_report_outcome": None,   # what the agent believed (feature, not label)
            "verified_outcome": None,      # filled in later by the async verifier
            "label_source": None,          # filled in later
            "final_response": None,
        }
        with _lock:
            _current["episode"] = ep
    except Exception as e:  # noqa: BLE001
        logger.warning("episode.start failed: %s", e)
        with _lock:
            _current["episode"] = None


def set_plan(plan):
    """Record a Cosmos-produced plan for this episode (every call; re-plans included).

    Each plan is stamped with the index of the next step, so finish() can score it
    against exactly the steps executed while it was the plan in effect."""
    with _lock:
        ep = _current.get("episode")
        if ep is not None:
            try:
                rec = dict(plan) if isinstance(plan, dict) else {"value": plan}
                rec["first_step_index"] = len(ep["steps"])
                ep["plans"].append(rec)
                ep["plan"] = rec
            except Exception:  # noqa: BLE001
                pass


def compute_plan_metrics(ep):
    """Validity and adherence of each plan in the episode (pure; also used offline).

    A plan is scored against the executed steps from its first_step_index up to the
    next plan's (or the end of the turn). See planner.adherence for the definitions."""
    import planner
    plans = ep.get("plans") or ([ep["plan"]] if ep.get("plan") else [])
    steps = ep.get("steps") or []
    per = []
    for i, p in enumerate(plans):
        lo = p.get("first_step_index", 0) if isinstance(p, dict) else 0
        hi = plans[i + 1].get("first_step_index", len(steps)) if i + 1 < len(plans) else len(steps)
        adh = planner.adherence((p or {}).get("steps"), steps[lo:hi])
        per.append({"index": i, "source": (p or {}).get("source"), "valid": (p or {}).get("valid"),
                    "model_valid": (p or {}).get("model_valid"),
                    "auto_fixes": len((p or {}).get("auto_fixes") or []),
                    "issues": len((p or {}).get("issues") or []), "repaired": (p or {}).get("repaired"),
                    "side_frames_used": (p or {}).get("side_frames_used"),
                    "latency_ms": (p or {}).get("latency_ms"), **adh})
    return {"n_plans": len(per), "plans": per}


def set_kb_context(facts):
    """Record the knowledge-base facts/learnings the planner was grounded on.

    Part of making the episode self-contained: the plan is a function of (frame, goal,
    KB context), so the retrieved facts are a model INPUT and must be stored to rebuild
    or audit a (context -> plan) training example. Best-effort; never raises.
    """
    with _lock:
        ep = _current.get("episode")
        if ep is not None:
            try:
                ep["kb_context"] = list(facts) if facts else []
            except Exception:  # noqa: BLE001
                pass


def set_lidar_readout(readout):
    """Append an obstacle-sector snapshot from get_lidar_scan.

    A quick, top-level trail of EVERY lidar read in the turn (base_link
    front/left/right clearance), so the episode shows the robot's obstacle sense
    over the whole turn without digging through per-step self_reports — and lets us
    confirm the agent safety-checked before each wheel move. Each entry is stamped
    with `t_ms` and `seq`. Best-effort; never raises.
    """
    with _lock:
        ep = _current.get("episode")
        if ep is not None:
            try:
                r = dict(readout) if isinstance(readout, dict) else {"value": readout}
                r["t_ms"] = _now_ms()
                r["seq"] = len(ep["lidar_readouts"])
                ep["lidar_readouts"].append(r)
            except Exception:  # noqa: BLE001
                pass


def record_frame(kind, jpeg_bytes, meta=None):
    """Durably persist a model-INPUT camera frame for this episode.

    This is what makes an episode SELF-CONTAINED and reproducible: it stores the
    exact JPEG the planner/detector reasoned over, alongside the episode JSON, in the
    training bucket — independent of the KVS verification stream (24h retention). The
    frame bytes are the model input; without them a (frame -> plan) fine-tuning example
    cannot be rebuilt after the KVS clip expires.

    Layout: episodes/dt=<date>/<episode_id>/frames/<NNN>_<kind>.jpg
    A metadata entry (key, kind, t_ms, size, meta) is appended to ep["frames"] so the
    JSON record indexes every captured frame.

    `kind`   : short tag, e.g. "plan" or "detect".
    `meta`   : optional small dict (e.g. {"age_ms":..., "quality_ok":..., "w":..,"h":..}).
    Best-effort: any failure is swallowed so it never blocks or alters a robot action.
    """
    if not jpeg_bytes:
        return None
    with _lock:
        ep = _current.get("episode")
        if ep is None:
            return None
        try:
            seq = len(ep["frames"])
            date = ep["episode_id"].split("-")[1][:8]  # YYYYMMDD from ep id
            date_fmt = f"{date[0:4]}-{date[4:6]}-{date[6:8]}"
            key = (
                f"episodes/dt={date_fmt}/{ep['episode_id']}/frames/"
                f"{seq:03d}_{kind}.jpg"
            )
            entry = {
                "seq": seq,
                "kind": kind,
                "t_ms": _now_ms(),
                "key": key,
                "size_bytes": len(jpeg_bytes),
                "meta": meta or {},
            }
            ep["frames"].append(entry)
        except Exception as e:  # noqa: BLE001
            logger.warning("record_frame: index failed: %s", e)
            return None
    # Upload OUTSIDE the lock (network I/O); still best-effort.
    try:
        _s3.put_object(
            Bucket=TRAINING_BUCKET,
            Key=key,
            Body=jpeg_bytes,
            ContentType="image/jpeg",
            Tagging="data-classification=training",
        )
        return key
    except Exception as e:  # noqa: BLE001
        logger.warning("record_frame: upload failed (not fatal): %s", e)
        return None


def record_step(tool, args=None, result=None, self_report=None):
    """Append one executed tool step. `result`/`self_report` are trimmed to essentials.

    Called by each tool after it runs (possibly on a different thread than start()).
    Timestamps let the verifier slice the KVS clip per action later. Never raises.
    """
    with _lock:
        ep = _current.get("episode")
        if ep is None:
            return
        try:
            ep["steps"].append({
                "index": len(ep["steps"]),
                "t_ms": _now_ms(),
                "tool": tool,
                "args": args or {},
                "result_status": (result or {}).get("status") if isinstance(result, dict) else None,
                "self_report": self_report,   # raw robot status when the tool got one
            })
        except Exception:  # noqa: BLE001
            pass


def _extract_robot_states(ep):
    """Derive a clean per-step robot-telemetry list from the recorded self_reports.

    Gap-2 (robot states): depth and joint angles already arrive inside each step's raw
    `self_report`, but buried and inconsistent. This lifts them into a flat, trainer-
    friendly `robot_states` list so a (frame -> plan -> outcome) example carries the
    measured physical state (depth envelope, grasp joints, target xyz) without digging
    through raw status blobs. Pure/best-effort; returns a list.
    """
    states = []
    for s in ep.get("steps", []):
        sr = s.get("self_report") or {}
        if not isinstance(sr, dict):
            continue
        state = {"step_index": s.get("index"), "t_ms": s.get("t_ms"), "tool": s.get("tool")}
        # Keep only known telemetry keys when present.
        for key_src, key_dst in (
            ("distance_mm", "distance_mm"),
            ("target_mm", "target_mm"),
            ("joints", "joints"),
            ("target", "target_xyz"),
            ("object_width_mm", "object_width_mm"),
            ("neighbour_gap_mm", "neighbour_gap_mm"),
            ("grip_close_value", "grip_close_value"),
            ("converged", "converged"),
            ("status", "status"),
        ):
            if key_src in sr:
                state[key_dst] = sr[key_src]
        # Only record steps that carried at least one telemetry field beyond status.
        if len(state) > 4 or "distance_mm" in state or "joints" in state:
            states.append(state)
    return states


def _capture_verify_keyframes(ep, max_frames=6):
    """Copy side-camera keyframes out of the KVS verification stream into the episode
    folder, BEFORE the 24h KVS retention expires.

    Gap-1 (verification clip): the independent-truth side camera lives only in KVS
    (24h). For a durable, auditable, self-contained episode we sample keyframes across
    the episode's [t_start, t_end] window via GetImages (pinned first + last) and store
    them under episodes/.../verify/. Appends index entries to ep["verify_keyframes"].
    Best-effort: any failure is logged and swallowed.
    """
    t_start = ep.get("t_start_ms")
    t_end = ep.get("t_end_ms")
    stream = ep.get("kvs_stream")
    # Require a window of at least ~1.5s: KVS GetImages rejects a zero/sub-second
    # window (StartTimestamp must be before EndTimestamp). Real task episodes span
    # many seconds; a shorter window carries no useful verification footage anyway.
    if not (t_start and t_end and stream) or (t_end - t_start) < 1500:
        return
    try:
        kvs = boto3.client("kinesisvideo", region_name=REGION)
        ep_resp = kvs.get_data_endpoint(StreamName=stream, APIName="GET_IMAGES")
        data_endpoint = ep_resp["DataEndpoint"]
        archived = boto3.client("kinesis-video-archived-media",
                                endpoint_url=data_endpoint, region_name=REGION)
        dur_ms = t_end - t_start
        # Sample evenly across the window; GetImages requires SamplingInterval in
        # [200, 20000] ms. Clamp into that range (a long episode would otherwise
        # exceed the 20000 ceiling and the call is rejected).
        sampling_ms = int(dur_ms / max_frames)
        sampling_ms = max(200, min(sampling_ms, 20000))
        resp = archived.get_images(
            StreamName=stream,
            ImageSelectorType="SERVER_TIMESTAMP",
            # boto3 archived-media expects epoch SECONDS (number), not datetime.
            StartTimestamp=t_start / 1000.0,
            EndTimestamp=t_end / 1000.0,
            SamplingInterval=sampling_ms,
            Format="JPEG",
            MaxResults=max_frames,
        )
        images = resp.get("Images", []) or []
        date = ep["episode_id"].split("-")[1][:8]
        date_fmt = f"{date[0:4]}-{date[4:6]}-{date[6:8]}"
        for i, img in enumerate(images):
            content = img.get("ImageContent")
            if not content:
                continue
            raw = _b64decode(content)
            if not raw:
                continue
            # GetImages returns TimeStamp as a datetime (or epoch); normalise to an
            # int epoch for the filename. int(datetime) raises, which previously
            # failed every capture AFTER GetImages succeeded.
            ts = img.get("TimeStamp", 0)
            if isinstance(ts, datetime.datetime):
                ts_int = int(ts.timestamp())
            else:
                try:
                    ts_int = int(ts)
                except Exception:  # noqa: BLE001
                    ts_int = 0
            key = (f"episodes/dt={date_fmt}/{ep['episode_id']}/verify/"
                   f"{i:03d}_{ts_int}.jpg")
            try:
                _s3.put_object(Bucket=TRAINING_BUCKET, Key=key, Body=raw,
                               ContentType="image/jpeg",
                               Tagging="data-classification=training")
                ep["verify_keyframes"].append({
                    "seq": i, "key": key,
                    "server_ts": ts_int,
                    "size_bytes": len(raw),
                })
            except Exception as e:  # noqa: BLE001
                logger.warning("_capture_verify_keyframes: put failed: %s", e)
        logger.info("verify keyframes captured: %d for %s",
                    len(ep["verify_keyframes"]), ep["episode_id"])
    except Exception as e:  # noqa: BLE001
        logger.warning("_capture_verify_keyframes failed (not fatal): %s", e)


def _b64decode(s):
    try:
        import base64
        return base64.b64decode(s)
    except Exception:  # noqa: BLE001
        return None


def finish(final_response=None, self_report_outcome=None):
    """Close the episode, stamp t_end, and write it to S3. Called at end of turn."""
    with _lock:
        ep = _current.get("episode")
        _current["episode"] = None
    if ep is None:
        return None
    try:
        ep["t_end_ms"] = _now_ms()
        ep["final_response"] = (final_response or "")[:2000]
        ep["self_report_outcome"] = self_report_outcome or _infer_self_report(ep)
        try:
            ep["plan_metrics"] = compute_plan_metrics(ep)
        except Exception as e:  # noqa: BLE001
            logger.warning("plan metrics failed: %s", e)
        # Gap-2: lift depth/joints/target telemetry into a flat robot_states list.
        try:
            ep["robot_states"] = _extract_robot_states(ep)
        except Exception as e:  # noqa: BLE001
            logger.warning("robot_states extraction failed: %s", e)
        # Gap-1: copy side-camera keyframes out of KVS before the 24h clip expires.
        try:
            _capture_verify_keyframes(ep)
        except Exception as e:  # noqa: BLE001
            logger.warning("verify keyframe capture failed: %s", e)
        key = (
            f"episodes/dt={datetime.datetime.utcnow().strftime('%Y-%m-%d')}/"
            f"{ep['episode_id']}.json"
        )
        _s3.put_object(
            Bucket=TRAINING_BUCKET,
            Key=key,
            Body=json.dumps(ep).encode("utf-8"),
            ContentType="application/json",
            Tagging="data-classification=training",
        )
        logger.info("episode written: s3://%s/%s (%d steps)", TRAINING_BUCKET, key, len(ep["steps"]))
        return key
    except Exception as e:  # noqa: BLE001
        logger.warning("episode.finish failed (not fatal): %s", e)
        return None


def _infer_self_report(ep):
    """Best-effort self-report outcome from the recorded steps (a feature, not a label)."""
    statuses = [s.get("result_status") for s in ep.get("steps", [])]
    if any(s in ("pick_failed", "move_failed", "place_failed", "pick_unverified") for s in statuses):
        return "partial_or_failed"
    if statuses:
        return "claimed_success"
    return "unknown"
