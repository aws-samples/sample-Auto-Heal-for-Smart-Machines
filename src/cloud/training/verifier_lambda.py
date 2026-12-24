"""Async dual-verifier for closed-loop training (Phase 0).

Triggered by S3 when the agent writes a new episode record under episodes/. For that
episode it:

  1. Samples N keyframes from the KVS verification-camera stream over the episode's
     [t_start_ms, t_end_ms] window (third-person side view via GetImages).
  2. Asks CLAUDE (Bedrock, independent of the trained model) for the authoritative
     pass/fail `verified_outcome` per the physical result it sees.
  3. Asks COSMOS 3 (SageMaker endpoint) for a rich intent-vs-actual NARRATIVE of the
     whole motion.
  4. Writes an enriched record to verified/ with verified_outcome, discrepancy flag,
     the narrative, and references to the sampled frames.

The label comes from what the camera shows, never from the robot's self-report — the
self-report is kept only as a feature and to compute the discrepancy signal (the
highest-value training case: self_report=success but camera says failed).

Design: docs/cosmos-closed-loop-training-design.md
"""

import base64
import datetime
import json
import os
import re
import urllib.parse
import urllib.request

import boto3

REGION = os.environ.get("AWS_REGION", "us-east-2")
TRAINING_BUCKET = os.environ["TRAINING_BUCKET"]
CLAUDE_MODEL_ID = os.environ.get("CLAUDE_MODEL_ID", "us.anthropic.claude-sonnet-4-6")
N_FRAMES = int(os.environ.get("VERIFY_N_FRAMES", "6"))
FRAME_W = int(os.environ.get("VERIFY_FRAME_W", "640"))
FRAME_H = int(os.environ.get("VERIFY_FRAME_H", "360"))

_s3 = boto3.client("s3", region_name=REGION)
_kv = boto3.client("kinesisvideo", region_name=REGION)
_bedrock = boto3.client("bedrock-runtime", region_name=REGION)
_ssm = boto3.client("ssm", region_name=REGION)
_sm_runtime = boto3.client("sagemaker-runtime", region_name=REGION)

# Cosmos 3 Nano is served by a SageMaker endpoint (NVIDIA NIM), not the retired EC2
# vLLM server. The NIM model id differs from the old vLLM model id.
COSMOS3_MODEL_ID = "nvidia/cosmos3-nano-reasoner"
_logs = boto3.client("logs", region_name=REGION)

ROBOT_LOG_GROUP = os.environ.get("ROBOT_LOG_GROUP", "/auto-heal/robot/gst-webrtc-master")


def _robot_log(t_start_ms, t_end_ms):
    """Fetch the robot's own log lines over the episode window from CloudWatch.

    The robot ships gst_webrtc_master stdout to CloudWatch over MQTT (IoT certs, no IAM
    user) as JSON events {timestamp, host, source, lines:[...]}. This is the robot's
    first-person account — PICK/PLACE/Move outcomes, needs_closer, PLACE_AT FAILED,
    overshoot, blind place_right fallback — which the camera alone cannot infer. We give
    it to the verifiers so they reconcile intent + robot-account + physical reality.
    Returns a compact newline-joined string (most-informative lines), or "" on failure.
    """
    try:
        # widen slightly so boundary events are included
        resp = _logs.filter_log_events(
            logGroupName=ROBOT_LOG_GROUP,
            startTime=int(t_start_ms) - 2000,
            endTime=int(t_end_ms) + 5000,
            limit=200,
        )
    except Exception as e:
        print(f"robot_log fetch failed: {e}")
        return ""
    out = []
    for ev in resp.get("events", []):
        msg = ev.get("message", "")
        try:
            j = json.loads(msg)
            for ln in j.get("lines", []):
                out.append(ln)
        except Exception:
            out.append(msg)
    # Keep the decision-relevant lines to stay within the model context budget.
    keep_kw = ("PICK", "PLACE", "Move:", "HOLD", "LIFT", "SAFETY", "needs_closer",
               "FAILED", "unreachable", "overshot", "clamp", "grasp", "survey",
               "depth_contradiction", "speak")
    filtered = [ln for ln in out if any(k in ln for k in keep_kw)]
    lines = filtered or out
    return "\n".join(lines[-80:])


def _extract_last_json_object(text):
    """Return the last balanced {...} JSON object parsed from text, or None.

    Claude may narrate before the JSON (the served inference profile rejects the
    assistant-prefill trick that would suppress this), so we scan for the last
    brace-balanced object and parse it.
    """
    if not text:
        return None
    end = text.rfind("}")
    while end != -1:
        depth = 0
        for i in range(end, -1, -1):
            c = text[i]
            if c == "}":
                depth += 1
            elif c == "{":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[i:end + 1])
                    except Exception:
                        break
        end = text.rfind("}", 0, end)
    return None


def _cosmos_endpoint():
    try:
        return _ssm.get_parameter(Name="/auto-heal/cosmos3/endpoint-name")["Parameter"]["Value"]
    except Exception:
        return None


# The Cosmos 3 NIM (cosmos3-reasoner) rejects a prompt with more than 5 images
# (HTTP 422). Claude has no such cap, so we only down-select for the Cosmos call.
COSMOS_MAX_IMAGES = 5


def _cap_frames(frames, max_n):
    """Return at most max_n frames, keeping the FIRST and LAST (before/after) and
    evenly spaced middles. Preserves order."""
    n = len(frames)
    if n <= max_n:
        return frames
    if max_n <= 1:
        return [frames[0]]
    if max_n == 2:
        return [frames[0], frames[-1]]
    # first + last pinned; sample (max_n-2) evenly from the interior.
    idxs = [0]
    inner = max_n - 2
    step = (n - 1) / (inner + 1)
    for i in range(1, inner + 1):
        idxs.append(round(i * step))
    idxs.append(n - 1)
    seen, out = set(), []
    for i in idxs:
        if 0 <= i < n and i not in seen:
            seen.add(i); out.append(frames[i])
    return out


def _sample_kvs_frames(stream, t_start_ms, t_end_ms):
    """Return up to N_FRAMES base64 JPEGs sampled across the episode window."""
    try:
        ep = _kv.get_data_endpoint(StreamName=stream, APIName="GET_IMAGES")["DataEndpoint"]
    except Exception as e:
        print(f"get_data_endpoint failed: {e}")
        return []
    kvam = boto3.client("kinesis-video-archived-media", endpoint_url=ep, region_name=REGION)
    start_s = t_start_ms / 1000.0
    end_s = max(t_end_ms / 1000.0, start_s + 1)
    dur = end_s - start_s

    # KVS GetImages requires 200 <= SamplingInterval <= 20000 ms and returns at most
    # ceil(window / interval) images per call (capped by MaxResults). For a long episode
    # (e.g. 170s) an even N-frame spacing exceeds 20000ms, which KVS rejects. So we pick
    # target timestamps ourselves and fetch each with a tight single-image query, giving
    # N frames spread across the WHOLE window regardless of its length.
    frames = []
    if dur <= 1.0:
        targets = [start_s]
    else:
        # Pin the true START and END (needed for before/after disturbance comparison),
        # and spread the rest across the window.
        inner = max(0, N_FRAMES - 2)
        step = dur / (inner + 1)
        targets = [start_s + 0.3]
        targets += [start_s + step * (i + 1) for i in range(inner)]
        targets += [end_s - 0.3]
    for t in targets:
        t0 = max(start_s, t - 1.0)
        t1 = min(end_s, t + 1.0)
        try:
            resp = kvam.get_images(
                StreamName=stream,
                ImageSelectorType="SERVER_TIMESTAMP",
                StartTimestamp=datetime.datetime.utcfromtimestamp(t0),
                EndTimestamp=datetime.datetime.utcfromtimestamp(t1),
                SamplingInterval=1000,   # within [200, 20000]; we only take the first hit
                Format="JPEG",
                WidthPixels=FRAME_W,
                HeightPixels=FRAME_H,
                MaxResults=1,
            )
            imgs = resp.get("Images", [])
            if imgs and imgs[0].get("ImageContent"):
                frames.append({"ts": imgs[0].get("TimeStamp"), "b64": imgs[0]["ImageContent"]})
        except Exception as e:
            print(f"get_images @ {t0:.0f} failed: {e}")
    return frames


def _intent_text(ep, robot_log=None):
    """Compact human-readable intent payload from the episode record, plus the robot's
    own first-person log account when available."""
    lines = [f"GOAL: {ep.get('goal')}"]
    plan = ep.get("plan") or {}
    if plan.get("steps"):
        seq = " -> ".join(
            s.get("action", "") + (f"({s.get('target') or s.get('arg')})" if (s.get("target") or s.get("arg")) else "")
            for s in plan["steps"]
        )
        lines.append(f"PLANNED STEPS: {seq}")
    for st in ep.get("steps", []):
        sr = st.get("self_report") or {}
        lines.append(f"  step {st.get('index')}: {st.get('tool')}{st.get('args') or ''} "
                     f"-> robot claimed: {st.get('result_status')} {sr.get('status','') if isinstance(sr,dict) else ''}")
    lines.append(f"ROBOT SELF-REPORT OVERALL: {ep.get('self_report_outcome')}")
    if robot_log:
        lines.append(
            "\nROBOT ON-BOARD LOG (first-person account of what the robot's own code did — "
            "use it to explain HOW the outcome happened, but the camera is the ground "
            "truth for WHETHER the goal was achieved):\n" + robot_log
        )
    return "\n".join(lines)


def _task_type(ep):
    """Classify the episode so the verifier applies the right rubric.

    'perception' = a look/report/question task with no intended physical change
    (e.g. "what objects do you see?", "describe the scene"). Judged on the agent's
    ANSWER vs the camera scene, NOT on arm motion.
    'manipulation' = pick / place / move / grasp — judged on physical change.
    Heuristic: perception if the plan/steps contain no physical action and the goal
    reads as a question/observation.
    """
    goal = (ep.get("goal") or "").lower().strip()
    steps = ep.get("steps") or []
    plan_steps = (ep.get("plan") or {}).get("steps") or []
    PHYS = {"move_to_object", "pick_object", "place_at_object", "arm_control",
            "drive", "move", "pick", "place"}
    has_phys = any((s.get("tool") in PHYS) for s in steps) or \
               any((s.get("action") in PHYS) for s in plan_steps)
    if has_phys:
        return "manipulation"
    PERCEPTION_CUES = ("what", "describe", "do you see", "identify", "list",
                       "how many", "count", "is there", "are there", "tell me",
                       "report", "look")
    if goal.endswith("?") or any(c in goal for c in PERCEPTION_CUES):
        return "perception"
    # No physical steps and not clearly a question -> treat as perception so a
    # non-manipulation turn is not auto-failed by the physical-change rubric.
    return "perception"


def _perception_label(ep, frames):
    """Pass/fail for a PERCEPTION task: grade the agent's ANSWER against the camera
    scene. The camera gives ground-truth scene content; success = the agent's
    final_response correctly answers the goal. Arm motion is irrelevant here."""
    answer = (ep.get("final_response") or "").strip() or "(no answer recorded)"
    content = [{"type": "text", "text": (
        "You are a third-party verifier for a ROBOT PERCEPTION/REPORTING task (no physical "
        "action is expected — the arm correctly stays still). The images are fixed "
        "side-camera frames showing the scene; use them ONLY as ground truth for what is "
        "actually present. Judge WHETHER THE ROBOT'S ANSWER below correctly satisfies the "
        "goal (e.g. correctly names/counts/describes the objects actually visible). The arm "
        "NOT moving is EXPECTED and must NOT count as failure.\n\n"
        f"GOAL: {ep.get('goal')}\n"
        f"ROBOT'S ANSWER: {answer}\n\n"
        "Respond with ONLY this JSON and nothing else. Keys: "
        "verified_outcome (\"success\"|\"failed\"|\"partial\"), "
        "answer_correct (bool — does the answer match what the camera shows), "
        "objects_disturbed (bool — almost always false for perception), "
        "mechanism (\"perception task, no physical action expected\"), "
        "reason (<=1 sentence comparing the answer to the visible scene)."
    )}]
    for i, f in enumerate(frames):
        content.append({"type": "text", "text": f"FRAME {i+1}/{len(frames)}:"})
        content.append({"type": "image", "source": {"type": "base64",
                        "media_type": "image/jpeg", "data": f["b64"]}})
    return content


def _claude_invoke_json(content):
    """Invoke Claude on a prepared content block and return the parsed JSON dict."""
    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 1200,
        "temperature": 0,
        "messages": [{"role": "user", "content": content}],
    }
    try:
        r = _bedrock.invoke_model(modelId=CLAUDE_MODEL_ID, body=json.dumps(body))
        payload = json.loads(r["body"].read())
        blocks = payload.get("content", []) or []
        txt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        if not txt.strip():
            return {"verified_outcome": "unknown", "reason": "verifier returned empty text"}
        obj = _extract_last_json_object(txt)
        if obj is None:
            return {"verified_outcome": "unknown", "reason": txt[:200]}
        return obj
    except Exception as e:
        print(f"claude_invoke failed: {e}")
        return {"verified_outcome": "unknown", "reason": f"verifier error: {str(e)[:150]}"}


def _claude_label(ep, frames, robot_log=None):
    """Authoritative pass/fail from Claude. Perception tasks are graded on the agent's
    answer vs the camera scene; manipulation tasks on physical change."""
    if _task_type(ep) == "perception":
        content = _perception_label(ep, frames)
        return _claude_invoke_json(content)
    intent = _intent_text(ep, robot_log)
    content = [{"type": "text", "text": (
        "You are a third-party verifier watching a robot arm from a fixed side camera. The "
        "images below are frames in TIME ORDER (FRAME 1 = start, last = end). The camera "
        "does not move, so anything that changes position between frames was moved by the "
        "robot. Judge the PHYSICAL result from the CAMERA — it is ground truth for WHETHER "
        "the goal was achieved.\n\n"
        "IMPORTANT — scene disturbance: explicitly COMPARE the FIRST frame to the LAST "
        "frame. Set objects_disturbed=true if ANY object OR the platform/tray/surface has "
        "shifted, tipped, or been pushed out of place versus the start — not only the "
        "target object. The robot approaching too far and shoving the platform is a common "
        "failure. In the robot log, a Move that hits 'travel_limit', 'overshot', 'ABORT', "
        "or drives a long distance (large travel= before aborting) is strong evidence the "
        "robot collided with / pushed the platform — weigh that as disturbance even if a "
        "single still frame does not show the moment of contact.\n\n"
        "The robot's on-board log (in the intent block) explains HOW things happened; use "
        "it, but never let the robot's own success claims override what the camera shows.\n\n"
        "CRITICAL — a PICK requires POSITIVE evidence the object is HELD, not just gone.\n"
        "For any grasp/pick/'pick up' goal, verified_outcome=\"success\" ONLY if you can "
        "positively SEE the target object held in the gripper and/or raised OFF the surface "
        "WITH the arm as it lifts (it moves with the gripper between frames). The object "
        "simply being ABSENT from its starting spot in the last frame is NOT sufficient and "
        "must NOT be read as a successful pick on its own — a knocked-over, pushed-aside, or "
        "swept-off object is also 'absent', and the gripper frequently closes on air. If you "
        "cannot see the object clearly held/lifted in the gripper, the pick is \"failed\" "
        "(or \"partial\" if it was moved/disturbed but not secured). Set grasp_confirmed=true "
        "ONLY when the object is visibly in the gripper or rising with the arm. If the object "
        "left the frame with no visible lift, treat it as failed/knocked-away, not picked.\n\n"
        "EQUALLY IMPORTANT — do not under-call a real success. The OUTCOME is whatever the "
        "LAST frames show, NOT a mid-sequence frame. The arm dips DOWN to the platform to "
        "grasp (a middle frame showing the arm low is EXPECTED and is not the result), then "
        "RAISES with the object. Before deciding, look specifically at the FINAL 2-3 frames: "
        "if the arm is raised/retracted and the target object is visibly pinched in the "
        "gripper and elevated off the surface — even small, even near the frame edge — that "
        "IS a confirmed successful pick (verified_outcome=\"success\", grasp_confirmed=true). "
        "Do not describe the arm as 'still at platform level' if a later frame shows it "
        "raised; judge the LAST frame as the end state. When the robot log shows a completed "
        "grasp+lift AND the final frame shows the object held aloft, that is success.\n\n"
        "GOAL TYPE — PICK vs PLACE. The above (held/lifted) applies to a PICK/grasp goal. "
        "For a PLACE / 'put' / 'place it to the {left|right} of X' goal the success test is "
        "DIFFERENT: at the start the robot is CARRYING the object (in the gripper); success "
        "means by the final frame the carried object is RESTING at the requested location "
        "relative to the reference object (e.g. to the right of the red cylinder) AND the "
        "gripper is EMPTY/open. So for a place, compare start vs end: a NEW object now sits "
        "on the surface at the correct side of the reference, and the gripper no longer holds "
        "it. The object being out of the gripper and resting in the right spot IS success — "
        "do NOT require it to be 'held aloft' for a place. Count objects on the surface: one "
        "MORE resting object at the end (the placed one) next to the reference on the correct "
        "side = success. grasp_confirmed refers to the earlier carry; for a place, judge by "
        "the object resting correctly, not by the gripper holding it.\n\n"
        + intent + "\n\n"
        "Respond with ONLY the JSON object below and NOTHING else — no analysis, no "
        "'I need to analyze', no prose before or after. Emit the JSON as the very first "
        "characters of your reply. Keys: "
        "verified_outcome (\"success\"|\"failed\"|\"partial\"), grasp_confirmed (bool — for a "
        "PICK: object visibly held/lifted; for a PLACE: the object was carried then released "
        "at the target), "
        "objects_disturbed (bool — includes the platform/other objects being pushed), "
        "disturbance_detail (<=1 sentence: what moved vs start, or \"none\"), "
        "mechanism (<=1 sentence on what the robot log reveals), "
        "final_frame_obs (<=1 sentence: what the LAST frame specifically shows — arm "
        "position, and whether the object is held aloft (pick) or resting at the target with "
        "an empty gripper (place)), "
        "reason (<=1 sentence citing the CAMERA evidence — the final-frame state, not mere absence)."
    )}]
    n = len(frames)
    for i, f in enumerate(frames):
        # Mark the last frames explicitly as the OUTCOME frames so the model weights
        # them as the end state (it was anchoring on the mid-sequence 'arm down' frame
        # and under-calling real lifts).
        if i == n - 1:
            pos = "END — FINAL OUTCOME FRAME, judge the result from THIS"
        elif i >= n - 3:
            pos = f"near-end t={i}/{n-1}"
        elif i == 0:
            pos = "start"
        else:
            pos = f"t={i}/{n-1}"
        content.append({"type": "text", "text": f"FRAME {i+1} ({pos}):"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": f["b64"]}})
    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 1200,
        "temperature": 0,
        "messages": [
            {"role": "user", "content": content},
        ],
    }
    try:
        r = _bedrock.invoke_model(modelId=CLAUDE_MODEL_ID, body=json.dumps(body))
        payload = json.loads(r["body"].read())
        blocks = payload.get("content", []) or []
        txt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        if not txt.strip():
            print(f"claude_label empty; stop_reason={payload.get('stop_reason')}")
            return {"verified_outcome": "unknown", "reason": "verifier returned empty text"}
        # Extract the LAST complete {...} object (the model may narrate before it).
        obj = _extract_last_json_object(txt)
        if obj is None:
            print(f"claude_label no closed JSON (stop_reason={payload.get('stop_reason')}): {txt[-200:]}")
            return {"verified_outcome": "unknown", "reason": txt[:200]}
        return obj
    except Exception as e:
        print(f"claude_label failed: {e}")
        return {"verified_outcome": "unknown", "reason": f"verifier error: {str(e)[:150]}"}


def _cosmos_narrative(ep, frames, robot_log=None):
    """Rich intent-vs-actual narrative from Cosmos 3 (the model being trained).

    Returns (narrative_text, outcome) where outcome is "success"|"failed"|
    "partial"|"unknown" parsed from an explicit trailing OUTCOME: token (with a
    keyword fallback). The outcome lets the handler detect Claude-vs-Cosmos
    DISAGREEMENT — the strongest "look closer" signal, since the two models have
    uncorrelated blind spots.
    """
    endpoint = _cosmos_endpoint()
    if not endpoint or not frames:
        return None, "unknown"
    # The Cosmos 3 NIM (cosmos3-reasoner) caps a prompt at 5 images (422
    # UnprocessableEntityError otherwise). We sample up to VERIFY_N_FRAMES keyframes
    # for Claude (which has no such cap), so down-select to <=5 for Cosmos here —
    # keep the FIRST and LAST (before/after comparison) and evenly spaced middles.
    cosmos_frames = _cap_frames(frames, COSMOS_MAX_IMAGES)
    user_content = []
    for f in cosmos_frames:
        user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{f['b64']}"}})
    if _task_type(ep) == "perception":
        answer = (ep.get("final_response") or "").strip() or "(no answer recorded)"
        user_content.append({"type": "text", "text": (
            "This is a PERCEPTION/REPORTING task — the robot is NOT expected to move. "
            "Using the frames as ground truth for what is present, judge whether the "
            "robot's ANSWER satisfies the goal. The arm staying still is EXPECTED and is "
            "NOT a failure. Describe the gap between the answer and the visible scene in "
            "2-3 sentences. On the FINAL line output exactly 'OUTCOME: success' if the "
            "answer is correct, 'OUTCOME: failed' if wrong/missing, or 'OUTCOME: partial'.\n\n"
            f"GOAL: {ep.get('goal')}\nROBOT'S ANSWER: {answer}"
        )})
    else:
        intent = _intent_text(ep, robot_log)
        user_content.append({"type": "text", "text": (
            "These side-camera frames are one robot task in time order. Given the INTENT "
            "below, describe what ACTUALLY happened and name the gap between intent and "
            "actual in 2-3 sentences. Then, on the FINAL line, output exactly "
            "'OUTCOME: success' if the goal was physically achieved, 'OUTCOME: failed' if "
            "it was not, or 'OUTCOME: partial' if only partly.\n\n" + intent
        )})
    payload = {
        "model": COSMOS3_MODEL_ID,
        "messages": [{"role": "user", "content": user_content}],
        "max_tokens": 300,
        "temperature": 0.2,
    }
    try:
        resp = _sm_runtime.invoke_endpoint(
            EndpointName=endpoint,
            ContentType="application/json",
            Accept="application/json",
            Body=json.dumps(payload).encode(),
        )
        r = json.loads(resp["Body"].read().decode())
        text = r.get("choices", [{}])[0].get("message", {}).get("content", "")[:1000]
        return text, _outcome_from_narrative(text)
    except Exception as e:
        print(f"cosmos_narrative failed: {e}")
        return None, "unknown"


def _outcome_from_narrative(text):
    """Parse an outcome from Cosmos's narrative: explicit OUTCOME: token first,
    then a keyword fallback. Returns success|failed|partial|unknown."""
    if not text:
        return "unknown"
    low = text.lower()
    m = re.search(r"outcome:\s*(success|failed|partial)", low)
    if m:
        return m.group(1)
    # Fallback: failure language dominates these narratives when things go wrong.
    fail_kw = ("did not", "failed", "was not picked", "not picked up", "unsuccessful",
               "could not", "knocked", "pushed", "missed", "empty", "no object",
               "not grasp", "did not grasp", "fell", "dropped")
    ok_kw = ("successfully", "was picked up", "picked it up", "completed the task",
             "goal achieved", "successfully picked")
    if any(k in low for k in fail_kw):
        return "failed"
    if any(k in low for k in ok_kw):
        return "success"
    return "unknown"


def handler(event, context=None):
    for rec in event.get("Records", []):
        bucket = rec["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(rec["s3"]["object"]["key"])
        if not key.startswith("episodes/") or not key.endswith(".json"):
            continue
        try:
            ep = json.loads(_s3.get_object(Bucket=bucket, Key=key)["Body"].read())
        except Exception as e:
            print(f"read episode failed {key}: {e}")
            continue

        stream = ep.get("kvs_stream", "auto-heal-rover-camera")
        frames = _sample_kvs_frames(stream, ep.get("t_start_ms", 0), ep.get("t_end_ms", 0))
        robot_log = _robot_log(ep.get("t_start_ms", 0), ep.get("t_end_ms", 0))
        print(f"{ep.get('episode_id')}: sampled {len(frames)} frames, robot_log {len(robot_log)} chars")

        if not frames:
            ep["verified_outcome"] = "unverifiable"
            ep["label_source"] = "none"
            ep["verify_note"] = "no KVS frames in window"
            ep["robot_log"] = robot_log
        else:
            label = _claude_label(ep, frames, robot_log)
            narrative, cosmos_outcome = _cosmos_narrative(ep, frames, robot_log)
            verified = label.get("verified_outcome", "unknown")

            # Consistency guard: for a PICK goal, "success" without a confirmed grasp is
            # self-contradictory (the exact false-positive we saw — object gone from the
            # platform but never seen held). If Claude says success but grasp_confirmed is
            # not true, downgrade to failed and record why. Backs the prompt with code.
            goal_l = (ep.get("goal") or "").lower()
            is_place_goal = any(w in goal_l for w in ("place", "put", "drop", "set it", "left of", "right of"))
            is_pick_goal = (not is_place_goal) and any(w in goal_l for w in ("pick", "grasp", "grab", "pick up"))
            if (is_pick_goal and verified == "success"
                    and label.get("grasp_confirmed") is not True):
                print(f"{ep.get('episode_id')}: DOWNGRADE success->failed "
                      f"(grasp_confirmed={label.get('grasp_confirmed')} for a pick goal)")
                label["verified_outcome"] = "failed"
                label["downgraded_reason"] = "success claimed but grasp not visually confirmed"
                verified = "failed"

            self_rep = ep.get("self_report_outcome")
            claimed_ok = self_rep in ("claimed_success", "success")
            ep["label_source"] = "camera+robotlog" if robot_log else "camera"
            ep["verifier_label"] = label
            ep["cosmos_narrative"] = narrative
            ep["cosmos_outcome"] = cosmos_outcome
            ep["robot_log"] = robot_log
            ep["n_verify_frames"] = len(frames)

            # DISAGREEMENT: Claude (label) vs Cosmos (narrative outcome) contradict.
            # These are different models with uncorrelated blind spots, so a
            # contradiction is the strongest "the label may be wrong" signal —
            # exactly the green-cylinder false-success case where Claude said
            # "success" (object gone from platform) while Cosmos said "failed".
            # Only compare when both produced a definitive success/failed.
            defin = {"success", "failed"}
            models_disagree = (
                verified in defin and cosmos_outcome in defin and verified != cosmos_outcome
            )
            ep["models_disagree"] = bool(models_disagree)

            if models_disagree:
                # Do NOT auto-trust either verdict — a false success must never be
                # silently labeled success. Hold the episode for human review; the
                # `verify` command / human_feedback path sets the authoritative
                # training_label. Keep both raw verdicts for the reviewer.
                ep["verified_outcome"] = "needs_review"
                ep["camera_outcome"] = verified
                ep["verify_note"] = (
                    f"camera={verified} vs cosmos={cosmos_outcome} disagree — held for human review"
                )
                print(f"{ep.get('episode_id')}: MODELS DISAGREE camera={verified} "
                      f"cosmos={cosmos_outcome} -> needs_review")
            else:
                ep["verified_outcome"] = verified

            # discrepancy = highest-value hard-negative signal. Now fires when the
            # robot CLAIMED success but the label is failed/partial OR the two
            # verifier models disagree (which itself implies the success claim is
            # unconfirmed).
            ep["discrepancy"] = bool(
                (claimed_ok and verified in ("failed", "partial")) or models_disagree
            )

        out_key = key.replace("episodes/", "verified/", 1)
        try:
            _s3.put_object(Bucket=bucket, Key=out_key,
                           Body=json.dumps(ep).encode(), ContentType="application/json",
                           Tagging="data-classification=training")
            print(f"wrote {out_key} verified={ep.get('verified_outcome')} discrepancy={ep.get('discrepancy')}")
        except Exception as e:
            print(f"write verified failed: {e}")
    return {"ok": True}
