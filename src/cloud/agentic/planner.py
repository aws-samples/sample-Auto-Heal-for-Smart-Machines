"""Cosmos 3 planner core — pure functions (no AWS calls), shared by the agent
(app.py cosmos_plan), the episode logger (plan metrics) and the offline eval
(src/cloud/training/plan_replay_eval.py).

Why this exists: the first planner gave Cosmos 3 one RGB frame, a goal and six KB
sentences, forbade any quantity in the output and demanded JSON only. Over 20 recorded
episodes its plans never included pick_object, used arguments no tool accepts, and the
executed tool order matched 0/20 plans. This module makes the planner physically
grounded and measurable:

  1. a structured, MEASURED scene state (detections + robot-measured depth, agent-tracked
     robot state, lidar clearances, last failure, hard limits) goes into the prompt;
  2. the model reasons first (<think>) and answers in <answer>; the answer is validated
     for actions, ARGUMENTS and physical sequencing; tool-protocol fixes are applied in
     code (no model repair round — it was slow and never produced a valid plan);
  3. a recent side-camera frame adds motion/scene context (handled by the caller);
  5. plan validity and plan adherence (planned vs executed) are computed per episode.
"""

import json
import re

# ---------------------------------------------------------------- action schema
DRIVE_DIRS = ("forward", "backward", "left", "right", "turn_left", "turn_right", "stop")
ARM_ACTIONS = ("init", "hold", "lift", "survey", "release", "place", "place_left",
               "place_right", "open", "close", "up", "down", "camera_up", "camera_down")
PLACE_SIDES = ("left", "right", "front", "back", "top")
SIDE_ALIASES = {"behind": "back", "rear": "back", "on": "top", "onto": "top",
                "on top": "top", "on_top": "top", "stack": "top", "atop": "top"}

PLAN_ACTIONS = ("detect_objects", "move_to_object", "pick_object", "drive", "arm_control",
                "place_at_object", "speak", "get_lidar_scan")

# Robot-measured limits the planner must respect (also stated in the prompt).
LIMITS = {
    "pick_camera_depth_mm": [200, 250],
    "pick_camera_depth_note": ("camera depth is SMALLER than the arm's reach distance "
                               "(camera sits forward of the arm base); approach until the "
                               "target reads ~200-250 mm before pick_object"),
    "move_to_object_stops_at_mm": 250,
    "lidar_min_clearance_m": 0.03,
    "drive_speed_mps": 0.15,
    "frame_size_px": [640, 480],
    "edge_margin_px": 70,
    "carrying_allowed_wheel_motion": "in-place turns, and a short forward step only after "
                                     "place_at_object reports reference_too_far",
}

# ---------------------------------------------------------------- prompt
SYSTEM_PROMPT = """You are the task planner for a Yahboom M3 Pro mobile manipulator: mecanum base, 6-DOF arm with a gripper, an arm-mounted RGB-D camera (front view), two 2D lidars, and a fixed side camera that watches the arm.

You receive: the goal; the FRONT camera image; up to a few recent SIDE camera frames (oldest first) showing the arm and the objects from the side; and SCENE_STATE, a JSON object with MEASURED values. Treat SCENE_STATE as ground truth for distances, robot state and clearances; use the images for geometry and relations the measurements do not cover (which object is where, what is on top of what, clutter, whether something would fall or be knocked over).

Reason about the PHYSICS before choosing steps: distances vs the arm's reach (LIMITS), what the gripper is holding, what the base can do while carrying, support and stability (a stacked object needs a flat, stable top; a placement spot must be free), collisions along a drive, and why the last failure (if any) happened and what change fixes it.

Tools (use EXACT argument values):
- detect_objects                          - locate objects in the front view (re-run after any motion)
- move_to_object(target)                  - drive toward a detected object; stops ~250 mm (camera depth)
- pick_object(target)                     - extend the arm and grasp; requires the target within reach
- arm_control(arg)  arg in: init, hold, lift, survey, release, place, place_left, place_right, open, close, up, down, camera_up, camera_down
      hold = close the gripper on the object just picked; lift = raise it to the carry pose; survey = look at the workspace while still holding
- drive(arg)        arg in: forward, backward, left, right, turn_left, turn_right, stop   (left/right strafe; turn_* rotate in place)
- place_at_object(target, arg)  target = REFERENCE object, arg (side) in: left, right, front, back, top   (top = stack on it)
- speak(arg)                              - short announcement
- get_lidar_scan                          - obstacle clearances

Rules: a grasp is pick_object(target) -> arm_control(hold) -> arm_control(lift). A relative placement is ... -> arm_control(survey) -> detect_objects -> place_at_object(reference, side). place_at_object reaches the reference with the ARM from where the base already is: never move_to_object toward the reference while carrying, and never strafe while carrying. If the reference could be out of the arm's reach after the pick, reposition the base BEFORE picking (while the gripper is empty), keeping the object to pick within reach. Never use place/place_left/place_right for a placement relative to another object. Do not output joint angles.

Output format, exactly:
<think>
your physical reasoning: what is measured, what is reachable, what could go wrong, why each step
</think>
<answer>
{"reasoning": "one or two sentences", "steps": [{"action": "...", "target": "...", "arg": "..."}]}
</answer>"""


def build_user_text(goal, kb_facts, scene_state, n_side_frames):
    kb = "\n".join(f"- {f}" for f in (kb_facts or [])) or "- (none)"
    views = "Image 1 = FRONT camera (now)."
    if n_side_frames:
        views += f" Images 2-{1 + n_side_frames} = SIDE camera, oldest first, the last ~{n_side_frames} s."
    return (f"GOAL: {goal}\n\n{views}\n\nSCENE_STATE (measured):\n"
            f"{json.dumps(scene_state, indent=1, sort_keys=True)}\n\n"
            f"ROBOT FACTS AND PAST LEARNINGS:\n{kb}\n\nPlan the steps.")


def build_messages(goal, kb_facts, scene_state, front_b64, side_b64s=()):
    content = []
    if front_b64:
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{front_b64}"}})
    for b in side_b64s or ():
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b}"}})
    content.append({"type": "text", "text": build_user_text(
        goal, kb_facts, scene_state, len(side_b64s or ()))})
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content}]


def build_repair_messages(messages, previous_text, issues):
    """One repair round: show the model its own answer and the validation errors."""
    return messages + [
        {"role": "assistant", "content": previous_text[-6000:]},
        {"role": "user", "content": (
            "Your plan failed validation:\n" + "\n".join(f"- {i}" for i in issues) +
            "\nFix every issue. Reply in the same <think>/<answer> format.")},
    ]


# ---------------------------------------------------------------- parsing
def parse_response(text):
    """Return (think_text, parsed_json_or_None). Accepts <answer> blocks, fenced JSON, or
    the last {...} object in the text."""
    text = text or ""
    think = ""
    m = re.search(r"<think>(.*?)</think>", text, re.S)
    if m:
        think = m.group(1).strip()
    body = text
    m = re.search(r"<answer>(.*?)(?:</answer>|$)", text, re.S)
    if m:
        body = m.group(1)
    elif "</think>" in text:
        body = text.split("</think>", 1)[1]
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", body.strip())
    for candidate in (body, *reversed(re.findall(r"\{.*\}", body, re.S))):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return think, obj
        except (ValueError, TypeError):
            continue
    return think, None


# ---------------------------------------------------------------- validation
def _norm(s):
    return str(s or "").strip().lower()


def validate_plan(raw, scene_state=None):
    """Validate actions, arguments and physical sequencing.

    Returns {"reasoning", "steps", "issues", "valid", "dropped"}: steps keep only
    well-formed actions (normalised); issues lists every problem (malformed steps AND
    sequencing errors); valid is True only when there are no issues. Never raises.
    """
    out = {"reasoning": "", "steps": [], "issues": [], "valid": False, "dropped": 0}
    if not isinstance(raw, dict) or not isinstance(raw.get("steps"), list) or not raw["steps"]:
        out["issues"].append("no steps list in the answer")
        return out
    out["reasoning"] = str(raw.get("reasoning", ""))[:500]
    st = scene_state or {}
    labels = {_norm(d.get("label")) for d in (st.get("detections") or []) if d.get("label")}
    # Measured camera depth per detected label (robot depth image); None = no reading.
    depth_mm = {_norm(d.get("label")): d.get("camera_depth_mm")
                for d in (st.get("detections") or []) if d.get("label")}
    reach_max = LIMITS["pick_camera_depth_mm"][1]
    approached = set()
    # Only a CONFIRMED carry counts: a fresh session reports "unknown", which must not
    # be treated as carrying (it produced false issues and a wasted repair round).
    carrying = (st.get("robot") or {}).get("carrying") is True
    picked_pending = False   # pick_object done, hold not yet
    surveyed_detected = False
    steps = []
    for i, s in enumerate(raw["steps"]):
        n = i + 1
        if not isinstance(s, dict):
            out["issues"].append(f"step {n}: not an object"); out["dropped"] += 1; continue
        a = _norm(s.get("action"))
        tgt = str(s.get("target") or "").strip()
        arg = _norm(s.get("arg"))
        if a not in PLAN_ACTIONS:
            out["issues"].append(f"step {n}: unknown action '{s.get('action')}'"); out["dropped"] += 1; continue
        step = {"action": a}
        if a == "drive":
            if arg not in DRIVE_DIRS:
                out["issues"].append(f"step {n}: drive arg '{s.get('arg')}' not in {list(DRIVE_DIRS)}"); out["dropped"] += 1; continue
            planned_move = bool(s.get("reposition")) and arg in REPOSITION_DIRS
            if carrying and arg in ("forward", "backward", "left", "right") and not planned_move:
                out["issues"].append(f"step {n}: drive('{arg}') while carrying an object")
            if planned_move and isinstance(s.get("distance_mm"), (int, float)) and \
                    s["distance_mm"] > REPOSITION_MAX_MM + 1:
                out["issues"].append(f"step {n}: planned carrying move longer than {REPOSITION_MAX_MM} mm")
            step["arg"] = arg
            if planned_move:
                step["reposition"] = True
            # Closed-loop drive: translations carry distance_mm, turns carry angle_deg
            # (the robot measures the move with odometry). duration_ms is legacy.
            for key in ("distance_mm", "angle_deg", "duration_ms"):
                if isinstance(s.get(key), (int, float)):
                    step[key] = int(s[key])
        elif a == "arm_control":
            if arg not in ARM_ACTIONS:
                out["issues"].append(f"step {n}: arm_control arg '{s.get('arg') or tgt}' not in {list(ARM_ACTIONS)}"); out["dropped"] += 1; continue
            step["arg"] = arg
            if arg == "hold":
                if not picked_pending:
                    out["issues"].append(f"step {n}: arm_control('hold') without a preceding pick_object")
                carrying, picked_pending = True, False
            elif arg == "lift" and not carrying:
                out["issues"].append(f"step {n}: arm_control('lift') while not holding anything")
            elif arg in ("open", "release", "init") and carrying:
                out["issues"].append(f"step {n}: arm_control('{arg}') while carrying drops the object")
                carrying = False
            elif arg in ("place", "place_left", "place_right"):
                carrying = False
            elif arg == "survey":
                surveyed_detected = False
        elif a in ("move_to_object", "pick_object"):
            if not tgt:
                out["issues"].append(f"step {n}: {a} needs a target"); out["dropped"] += 1; continue
            step["target"] = tgt
            if a == "move_to_object":
                if carrying:
                    out["issues"].append(f"step {n}: move_to_object while carrying an object")
                approached.add(_norm(tgt))
            if a == "pick_object":
                if carrying:
                    out["issues"].append(f"step {n}: pick_object while already carrying")
                d = depth_mm.get(_norm(tgt))
                if isinstance(d, (int, float)) and d > reach_max and _norm(tgt) not in approached:
                    out["issues"].append(
                        f"step {n}: pick_object('{tgt}') at measured camera depth {int(d)} mm, beyond "
                        f"the {reach_max} mm pick limit, with no move_to_object('{tgt}') before it")
                picked_pending = True
        elif a == "place_at_object":
            side = SIDE_ALIASES.get(arg, arg)
            tgt_as_side = SIDE_ALIASES.get(_norm(tgt), _norm(tgt))
            if side not in PLACE_SIDES and tgt_as_side in PLACE_SIDES:   # common swap
                side, tgt = tgt_as_side, str(s.get("arg") or "")
            if side not in PLACE_SIDES:
                out["issues"].append(f"step {n}: place_at_object side '{s.get('arg')}' not in {list(PLACE_SIDES)}"); out["dropped"] += 1; continue
            if not tgt:
                out["issues"].append(f"step {n}: place_at_object needs the reference object as target"); out["dropped"] += 1; continue
            if not carrying:
                out["issues"].append(f"step {n}: place_at_object while not carrying anything")
            if not surveyed_detected:
                out["issues"].append(f"step {n}: place_at_object without arm_control('survey') then detect_objects before it")
            step.update(target=tgt, arg=side)
            carrying = False
        elif a == "detect_objects":
            if tgt:
                step["target"] = tgt
            surveyed_detected = True
        elif a == "speak":
            step["arg"] = str(s.get("arg") or tgt)[:200]
        # get_lidar_scan: no args
        if a in ("move_to_object", "pick_object") and labels and _norm(tgt) not in labels:
            out["issues"].append(f"step {n}: target '{tgt}' is not among detected objects {sorted(labels)}")
        steps.append(step)
    if picked_pending:
        out["issues"].append("plan picks an object but never closes the gripper (arm_control('hold'))")
    out["steps"] = steps
    out["valid"] = not out["issues"] and bool(steps)
    return out


# ---------------------------------------------------------------- protocol fixes
def normalize_protocol(steps, scene_state=None):
    """Deterministically apply the TOOL PROTOCOL the model keeps getting wrong, so the
    model is judged on what/where/order and code supplies the fixed mechanics:

      - pick_object is followed by arm_control('hold')          (insert if missing)
      - a relative place is preceded by survey + detect_objects (insert if missing)
      - no translating drive / move_to_object while carrying    (remove; safety rule)

    These are the same invariants the robot tools and guardrails already enforce; they are
    not task reasoning. Returns (steps, fixes) where fixes describes every change."""
    out, fixes = [], []
    carrying = bool(((scene_state or {}).get("robot") or {}).get("carrying") is True)
    since_lift = []          # actions since the object was lifted (to check survey/detect)
    i = 0
    steps = list(steps or [])
    while i < len(steps):
        s = dict(steps[i])
        a, arg = s.get("action"), s.get("arg")
        if carrying and ((a == "drive" and arg in ("forward", "backward", "left", "right"))
                         or a == "move_to_object"):
            fixes.append(f"removed {a}({arg or s.get('target')}) while carrying")
            i += 1
            continue
        if a == "place_at_object" and carrying:
            seen = [x.get("action") + (":" + str(x.get("arg")) if x.get("action") == "arm_control" else "")
                    for x in since_lift]
            surveyed = "arm_control:survey" in seen
            detected_after = surveyed and "detect_objects" in seen[seen.index("arm_control:survey"):]
            if not surveyed:
                out.append({"action": "arm_control", "arg": "survey"})
                fixes.append("inserted arm_control(survey) before place_at_object")
            if not detected_after:
                out.append({"action": "detect_objects", "target": s.get("target")})
                fixes.append("inserted detect_objects before place_at_object")
        out.append(s)
        if carrying:
            since_lift.append(s)
        if a == "pick_object":
            nxt = steps[i + 1] if i + 1 < len(steps) else {}
            if not (nxt.get("action") == "arm_control" and nxt.get("arg") == "hold"):
                out.append({"action": "arm_control", "arg": "hold"})
                fixes.append("inserted arm_control(hold) after pick_object")
            carrying, since_lift = True, []
        elif a == "arm_control" and arg in ("open", "release", "init", "place", "place_left", "place_right"):
            carrying = False
        elif a == "place_at_object":
            carrying = False
        i += 1
    return out, fixes


def plan_from_answer(parsed, scene_state=None):
    """Validate the model's answer, apply protocol fixes, re-validate.

    Returns the final plan dict plus model_valid / model_issues (the model's own answer
    before fixes — what the metrics judge the model on) and auto_fixes."""
    raw = validate_plan(parsed, scene_state)
    fixed_steps, fixes = normalize_protocol(raw["steps"], scene_state)
    final = validate_plan({"reasoning": raw["reasoning"], "steps": fixed_steps}, scene_state) \
        if fixed_steps else raw
    final["model_valid"] = raw["valid"]
    final["model_issues"] = raw["issues"]
    final["auto_fixes"] = fixes
    final["dropped"] = raw.get("dropped", 0)
    return final


# ---------------------------------------------------------------- adherence (step 5)
PERCEPTION_ONLY = {"speak", "get_lidar_scan", "cosmos_plan", "remember", "recall", "record_learning"}


def _key(action, arg=None, target=None):
    if action == "arm_control":
        return f"arm_control:{_norm(arg)}"
    if action == "drive":
        return f"drive:{_norm(arg)}"
    if action == "place_at_object":
        return f"place_at_object:{_norm(arg)}"
    return action


def executed_sequence(steps):
    """Executed tool keys from episode steps (perception/speech excluded)."""
    seq = []
    for s in steps or []:
        tool = s.get("tool")
        if not tool or tool in PERCEPTION_ONLY:
            continue
        args = s.get("args") or {}
        if tool == "arm_control":
            seq.append(_key(tool, args.get("action")))
        elif tool == "drive":
            seq.append(_key(tool, args.get("direction")))
        elif tool == "place_at_object":
            seq.append(_key(tool, args.get("side")))
        else:
            seq.append(tool)
    return seq


def planned_sequence(plan_steps):
    return [_key(s.get("action"), s.get("arg"), s.get("target")) for s in plan_steps or []
            if s.get("action") not in PERCEPTION_ONLY]


def _lcs(a, b):
    dp = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            dp[i][j] = dp[i - 1][j - 1] + 1 if a[i - 1] == b[j - 1] else max(dp[i - 1][j], dp[i][j - 1])
    return dp[-1][-1]


def adherence(plan_steps, executed_steps):
    """How much of the executed run followed the plan.

    precision = matched / executed (did execution stay on plan?)
    recall    = matched / planned  (did the plan get carried out?)
    matched   = longest common subsequence of action keys (order-aware, gaps allowed),
                perception and speech excluded.
    """
    p = planned_sequence(plan_steps)
    e = executed_sequence(executed_steps)
    m = _lcs(p, e) if p and e else 0
    return {"planned": len(p), "executed": len(e), "matched": m,
            "precision": round(m / len(e), 3) if e else None,
            "recall": round(m / len(p), 3) if p else None,
            "planned_seq": p[:40], "executed_seq": e[:40]}


# =====================================================================================
# SKILL PLANNER (PLANNER_MODE=skills)
#
# The tool-level planner above asks Cosmos 3 to write calls to this robot's tool API,
# which it has never seen: over 22 hardware plans (2026-11-01) its own plan was never
# valid (missing hold, place while not carrying, missing survey/detect, invalid args),
# and its physical judgment was generic (9/22 approached a target already in pick range).
# The skill planner changes what Cosmos is asked:
#   1. it chooses robot SKILLS (approach / pick / place / stack / reframe / ask_operator);
#      code expands each skill into the exact tool protocol (expand_skills);
#   2. code pre-computes numbered FACTS from the measurements (derive_facts) and every
#      skill must cite the facts it relies on; the validator flags contradictions;
#   3. the output is constrained to a JSON schema (enums for skills, targets, sides,
#      fact ids) — the Cosmos NIM endpoint enforces response_format json_schema;
#   4. the system prompt carries a static ROBOT_CARD (URDF + calibration + limits) and
#      worked examples modelled on real episodes.
# =====================================================================================

SKILLS = ("approach", "pick", "reposition", "place", "stack", "reframe", "ask_operator")
# The model never plans the carrying move: code inserts reposition after the pick when the
# ref_after_pick fact calls for one (replay 2026-11-02: as a model skill Cosmos used it before
# the pick or when not needed in 10 of 28 plans; model-valid fell from 79% to 64%).
MODEL_SKILLS = tuple(k for k in SKILLS if k != "reposition")
REPOSITION_DIRS = ("forward", "backward")
PLACE_TARGET_MM = 230        # reference camera depth to aim for before a place / stack
REPOSITION_MAX_MM = 120      # longest planned carrying move (short, lidar gated)
REFRAME_TURN_DEG = 15        # in-place re-framing turn (closed-loop angle)
REFRAME_BACK_MM = 30         # backward re-framing step with an empty gripper (closed-loop distance)
PLACE_SIDES_PLANAR = ("left", "right", "front", "back")
REFRAME_DIRS = ("turn_left", "turn_right", "backward")   # backward: only with an empty gripper
PICK_YAW_X_RANGE_PX = (80, 560)       # arm1 yaw covers objects in this image-x band
PLACE_EDGE_MARGIN_PX = 70             # same as app.py place_at_object guard
PLACE_REACH_X_OFFSET_PX = 125         # same as app.py place_at_object reach pre-check

# Static robot description: from resources/M3Pro/urdf/M3Pro.urdf (joint types/limits,
# link lengths), the calibration in kb.py seed facts, and the measured LIMITS above.
ROBOT_CARD = """ROBOT (Yahboom M3 Pro; facts from its URDF, calibration and measured limits):
- Base: mecanum, 4 continuous wheel joints; moves forward/backward, strafes left/right, turns in place. Moves are closed-loop (the robot measures distance and turn angle with odometry, about +/-5 mm / +/-2 deg). While CARRYING only in-place turns and the planned short reposition (forward/backward, at most 120 mm) are allowed.
- Arm: 5 revolute joints + gripper. arm1 = base yaw, +/-90 deg (lets the arm reach objects anywhere from image x=80 to x=560 without moving the base). arm2, arm3, arm4 = +/-90 deg. arm5 (wrist) = -90..+180 deg. Gripper finger joint 0..-88 deg (open..closed).
- Links: arm2-arm3 82.85 mm, arm3-arm4 82.85 mm, arm4-arm5 74.8 mm: a SHORT arm. Total reach from the arm base is small, so the base must be close to the object.
- Pick window: the object's CAMERA depth must be 200-250 mm (the camera sits forward of the arm base, so camera depth < arm reach). Deeper than 250 mm -> approach first. move_to_object stops at ~215-250 mm.
- Gripper: holds objects ~20-60 mm wide (narrower is gripped harder). It grips low on short cylinders.
- Camera: RGB-D on the END of the arm, 640x480; moving the arm or base changes the view (detections go stale). Rotating the arm BASE (arm1) pans the camera left/right up to +/-45 deg without moving the wheels (survey with pan); the robot does this itself to re-frame a placement reference at the frame edge, so plan no wheel turn for that.
- Lidars: two 2D lidars, front/left/right/rear clearance from the body edge. Every wheel move is lidar-gated.
- Side camera: fixed, watches the arm (shows whether the gripper actually holds the object)."""

SKILL_DOC = """SKILLS (choose these; the robot's code expands each into the exact tool calls):
- approach(target): drive to the object until it is in the pick window. Use ONLY if its depth fact says beyond the window or unknown. Not while carrying.
- pick(target): grasp the object and lift it (code adds the gripper close and the lift). Requires the target reachable now (or an approach to it first) and an empty gripper.
- place(target=reference, side): set the CARRIED object down left/right/front/back of the reference (code adds survey + detect). The arm reaches from where the base is; the robot turns in place by itself if the reference is at the frame edge.
- stack(target=reference): set the carried object ON TOP of the reference.
- If a fact says the reference will be outside the place window after the pick, the robot code adds the short measured carrying move itself: still plan just pick -> place/stack (no base move for the reference).
- reframe(direction): turn in place (turn_left/turn_right) or back off (backward, ONLY with an empty gripper), then re-detect. Turn when the object to PICK is outside the arm's yaw band (image x < 80 or > 560) or not visible; back off only when the object to PICK is too close to grasp. Never move the base for the placement reference before the pick.
- ask_operator(reason): the goal is impossible or ambiguous with the measured facts (e.g. the object is not detected). Stop and say why."""

SKILL_RULES = """RULES:
- Use the FACTS as ground truth. Every skill must cite in "because" the fact ids it relies on. Do not contradict a cited fact.
- If a fact says an object is reachable now, do NOT approach it.
- The placement must match the goal relation fact exactly (stack for "on top of"; place with the stated side otherwise).
- Pick before place/stack; place/stack only while carrying; at most one object carried. Each skill appears once for one goal — the plan ends with the final placement (no repeats).
- reframe takes only a direction (target ""); place takes target + side; stack takes only a target.
- Keep it minimal: no skill that the facts make unnecessary."""

SKILL_EXAMPLES = """EXAMPLES (facts abbreviated):
Goal: pick the blue cylinder and place it in front of the red cylinder
FACTS: F1 gripper empty. F2 blue cylinder: camera depth 231 mm, inside the 200-250 mm pick window -> reachable now, no approach needed; image x=388, inside the arm yaw band. F3 red cylinder: camera depth 226 mm; image x=120. F4 Goal relation: put the blue cylinder FRONT of the red cylinder -> the placement skill must be place(target=red cylinder, side=front).
{"assessment":[{"object":"blue cylinder","reachable_now":"yes","fact":"F2"},{"object":"red cylinder","reachable_now":"yes","fact":"F3"}],"skills":[{"skill":"pick","target":"blue cylinder","side":"","direction":"","because":["F1","F2"]},{"skill":"place","target":"red cylinder","side":"front","direction":"","because":["F3","F4"]}],"reasoning":"Blue is already in the pick window, so pick it directly and place it in front of red."}

Goal: pick up the green cylinder
FACTS: F1 gripper empty. F2 green cylinder: camera depth 320 mm, beyond the 250 mm pick limit -> approach first. F3 front clearance 0.80 m.
{"assessment":[{"object":"green cylinder","reachable_now":"no","fact":"F2"}],"skills":[{"skill":"approach","target":"green cylinder","side":"","direction":"","because":["F2","F3"]},{"skill":"pick","target":"green cylinder","side":"","direction":"","because":["F2"]}],"reasoning":"Green is 70 mm beyond the pick window and the front is clear, so approach then pick."}

Goal: stack the yellow cylinder on the red one
FACTS: F1 gripper empty. F2 yellow cylinder: no depth reading -> reachability unknown, approach first to measure; image x=300. F3 red cylinder: camera depth 240 mm; image x=420. F4 Goal relation: put the yellow cylinder ON TOP OF the red cylinder -> the placement skill must be stack(target=red cylinder).
{"assessment":[{"object":"yellow cylinder","reachable_now":"unknown","fact":"F2"},{"object":"red cylinder","reachable_now":"yes","fact":"F3"}],"skills":[{"skill":"approach","target":"yellow cylinder","side":"","direction":"","because":["F2"]},{"skill":"pick","target":"yellow cylinder","side":"","direction":"","because":["F2"]},{"skill":"stack","target":"red cylinder","side":"","direction":"","because":["F3","F4"]}],"reasoning":"Yellow has no depth, so approach to measure, pick, then stack on red."}

Goal: put the cup next to the box
FACTS: F1 gripper empty. F2 detected objects: red cylinder, blue cylinder (no cup, no box).
{"assessment":[],"skills":[{"skill":"ask_operator","target":"","side":"","direction":"","because":["F2"]}],"reasoning":"Neither a cup nor a box is detected."}

Goal: pick the blue cylinder and place it in front of the red cylinder
FACTS: F1 gripper empty. F2 red cylinder: camera depth 240 mm; image x=520. F3 Detected objects: red cylinder. F4 The goal names the blue cylinder, which is NOT detected in the current view -> reframe (turn) to look for it, or ask_operator. Do not substitute another object.
{"assessment":[{"object":"red cylinder","reachable_now":"yes","fact":"F2"}],"skills":[{"skill":"reframe","target":"","side":"","direction":"turn_left","because":["F4"]}],"reasoning":"Blue is not visible; turn to look for it before planning the pick (replan after the turn)."}

Goal: stack the blue cylinder on top of the red cylinder
FACTS: F1 gripper empty. F2 red cylinder: camera depth 264 mm, 14 mm beyond the 250 mm pick limit -> approach first; image x=219. F3 blue cylinder: camera depth 275 mm, 25 mm beyond the 250 mm pick limit -> approach first; image x=447. F4 Goal relation: put the blue cylinder ON TOP OF the red cylinder -> stack(target=red cylinder). F5 After approaching and picking the blue cylinder, the placement reference red cylinder will be at about 219 mm (F2, base ~45 mm forward) - inside the place window: NO extra base move for the reference.
{"assessment":[{"object":"blue cylinder","reachable_now":"no","fact":"F3"},{"object":"red cylinder","reachable_now":"no","fact":"F2"}],"skills":[{"skill":"approach","target":"blue cylinder","side":"","direction":"","because":["F3"]},{"skill":"pick","target":"blue cylinder","side":"","direction":"","because":["F3"]},{"skill":"stack","target":"red cylinder","side":"","direction":"","because":["F4","F5"]}],"reasoning":"Approaching blue also brings red into the place window, so approach blue, pick it and stack; never approach red first."}

Goal: put the blue cylinder on top of the red cylinder
FACTS: F1 gripper empty. F2 red cylinder: camera depth 193 mm, 7 mm CLOSER than the 200 mm lower edge -> pickable now, but too close to be a reliable placement reference. F3 blue cylinder: camera depth 205 mm, inside the pick window -> reachable now. F4 Goal relation: put the blue cylinder ON TOP OF the red cylinder -> stack(target=red cylinder). F5 After picking the blue cylinder, the placement reference red cylinder will be at about 193 mm (F2) - closer than the place window -> the robot code moves the base backward 37 mm while carrying, after the pick and before the stack (not a skill to plan); do NOT move the base for the reference before the pick.
{"assessment":[{"object":"blue cylinder","reachable_now":"yes","fact":"F3"},{"object":"red cylinder","reachable_now":"yes","fact":"F2"}],"skills":[{"skill":"pick","target":"blue cylinder","side":"","direction":"","because":["F3"]},{"skill":"stack","target":"red cylinder","side":"","direction":"","because":["F4","F5"]}],"reasoning":"Pick blue where it is (the code backs off 37 mm while carrying so red is in the place window), then stack."}

Goal: place the blue cylinder in front of the red cylinder
FACTS: F1 gripper empty. F2 red cylinder: camera depth 330 mm, 80 mm beyond the 250 mm pick limit -> approach first; image x=250. F3 blue cylinder: camera depth 225 mm, inside the pick window -> reachable now; image x=380. F4 Goal relation: put the blue cylinder FRONT of the red cylinder -> place(target=red cylinder, side=front). F5 After picking the blue cylinder, the placement reference red cylinder will be at about 330 mm (F2) - beyond the place window -> the robot code moves the base forward 100 mm while carrying, after the pick and before the place (not a skill to plan); do NOT move the base for the reference before the pick.
{"assessment":[{"object":"blue cylinder","reachable_now":"yes","fact":"F3"},{"object":"red cylinder","reachable_now":"no","fact":"F2"}],"skills":[{"skill":"pick","target":"blue cylinder","side":"","direction":"","because":["F3"]},{"skill":"place","target":"red cylinder","side":"front","direction":"","because":["F4","F5"]}],"reasoning":"Pick blue in place (the code carries it 100 mm forward so red is in the place window), then place in front of red."}"""

SKILL_SYSTEM_PROMPT = (
    "You are the task planner for a mobile manipulator. Decide WHICH robot skills to run, in "
    "which order, with which targets — grounded in the measured FACTS.\n\n"
    + ROBOT_CARD + "\n\n" + SKILL_DOC + "\n\n" + SKILL_RULES + "\n\n" + SKILL_EXAMPLES +
    "\n\nAnswer with the JSON object only.")


def parse_goal_relation(goal, labels=()):
    """(relation, reference_label, carried_label) parsed from the goal text, or None.
    relation in left/right/front/back/top. The reference is matched to a detected label
    when possible (all of the label's words after the relation phrase)."""
    g = " " + re.sub(r"[^a-z ]", " ", str(goal or "").lower()) + " "
    pats = [("top", r" (?:on top of|on to|onto|on top|atop|stack(?:ed)? (?:it )?on) "),
            ("front", r" (?:in front of|front of) "), ("back", r" (?:behind|in back of|back of) "),
            ("left", r" (?:to the left of|left of) "), ("right", r" (?:to the right of|right of) ")]
    best = None
    for rel, p in pats:
        m = re.search(p, g)
        if m and (best is None or m.start() < best[1]):
            best = (rel, m.start(), m.end())
    if best is None:
        m = re.search(r" (?:place|put|set) it on (?:the )?", g)   # "place it on the red cylinder"
        if not m:
            m = re.search(r" stack\b.*? on (?:top of )?(?:the )?", g)   # "stack the blue cylinder on the red one"
        if not m:
            return None
        best = ("top", m.start(), m.end())
    rel, s, e = best
    after, before = g[e:], g[:s]
    norm_labels = [_norm(l) for l in labels if l]

    def match(text):
        words = text.split()
        hits = [l for l in norm_labels if all(w in words for w in l.split())]
        if hits:
            return max(hits, key=len)
        # "the red one": a unique label sharing the first (colour) word
        first = [l for l in norm_labels if l.split() and l.split()[0] in words[:3]]
        return first[0] if len(first) == 1 else None
    ref = match(after)
    carried = match(before)
    return rel, ref, carried


def _goal_relation_fact(goal, labels):
    r = parse_goal_relation(goal, labels)
    if not r:
        return None
    rel, ref, carried = r
    if not ref:
        return None
    want = f"stack(target={ref})" if rel == "top" else f"place(target={ref}, side={rel})"
    who = f"the {carried}" if carried else "the carried object"
    return {"rel": rel, "ref": ref, "carried": carried,
            "text": (f"Goal relation (parsed from the goal text): put {who} "
                     f"{'ON TOP OF' if rel == 'top' else rel.upper() + ' of'} the {ref} "
                     f"-> the placement skill must be {want}.")}


def derive_facts(scene_state, goal=None):
    """Numbered, pre-computed facts from the measured scene state. Each fact:
    {"id", "text", "object" (label or None), "reachable_now" ("yes"|"no"|"unknown"|None),
     "in_yaw_band" (bool|None)}. The model cites ids; the validator checks against them."""
    st = scene_state or {}
    lim = st.get("limits") or LIMITS
    lo, hi = (lim.get("pick_camera_depth_mm") or LIMITS["pick_camera_depth_mm"])
    facts = []

    def add(text, **kw):
        facts.append({"id": f"F{len(facts) + 1}", "text": text, "object": None,
                      "reachable_now": None, "in_yaw_band": None, **kw})

    robot = st.get("robot") or {}
    carrying = robot.get("carrying")
    if carrying is True:
        add("The gripper is HOLDING an object (carrying). Only in-place turns are allowed.", kind="carrying")
    elif robot.get("pick_pending_hold"):
        add("A pick just completed; the gripper has not closed yet (the pick skill closes it).", kind="carrying")
    else:
        add("The gripper is empty." if carrying is False else
            "Gripper state unknown (new session); treat it as empty.", kind="carrying")

    dets = st.get("detections") or []
    la = robot.get("last_approach") or {}
    for d in dets:
        label = str(d.get("label") or "").strip()
        if not label:
            continue
        depth = d.get("camera_depth_mm")
        cx = (d.get("center_px") or [None])[0]
        parts, reach = [], "unknown"
        if isinstance(depth, (int, float)):
            if depth < lo:
                reach = "yes"
                parts.append(f"camera depth {int(depth)} mm, {int(lo - depth)} mm CLOSER than the "
                             f"{lo} mm lower edge of the pick window -> pickable now (no approach), "
                             f"but too close to be a reliable placement reference (the depth camera "
                             f"can lose it at the survey pose)")
            elif depth <= hi:
                reach = "yes"
                parts.append(f"camera depth {int(depth)} mm, inside the {lo}-{hi} mm pick window "
                             f"-> reachable now, no approach needed")
            else:
                reach = "no"
                parts.append(f"camera depth {int(depth)} mm, {int(depth - hi)} mm beyond the {hi} mm "
                             f"pick limit -> approach first")
        else:
            if (_norm(la.get("label")) == _norm(label) and la.get("converged")
                    and isinstance(la.get("distance_mm"), (int, float)) and la["distance_mm"] <= hi):
                reach = "yes"
                parts.append(f"no depth in this frame, but the last approach to it converged at "
                             f"{int(la['distance_mm'])} mm -> reachable now")
            else:
                parts.append("no depth reading -> reachability unknown, approach first to measure")
        band = None
        if isinstance(cx, (int, float)):
            band = PICK_YAW_X_RANGE_PX[0] <= cx <= PICK_YAW_X_RANGE_PX[1]
            pos = f"image x={int(cx)}"
            if not band:
                pos += (f", OUTSIDE the arm yaw band {PICK_YAW_X_RANGE_PX[0]}-{PICK_YAW_X_RANGE_PX[1]}"
                        f" -> to PICK it, reframe ({'turn_left' if cx < 320 else 'turn_right'}) first")
            else:
                pos += ", inside the arm yaw band"
            if cx < PLACE_EDGE_MARGIN_PX or cx > 640 - PLACE_EDGE_MARGIN_PX:
                pos += "; near the frame edge (as a place reference the robot re-frames itself)"
            off = cx - 320
            if off > PLACE_REACH_X_OFFSET_PX:
                pos += "; placing RIGHT of it needs a re-frame (the robot does it itself)"
            elif off < -PLACE_REACH_X_OFFSET_PX:
                pos += "; placing LEFT of it needs a re-frame (the robot does it itself)"
            parts.append(pos)
        add(f"{label}: " + "; ".join(parts) + ".", object=label, reachable_now=reach,
            in_yaw_band=band, kind="object", depth_mm=depth if isinstance(depth, (int, float)) else None)
    if not dets:
        add("No objects are detected in the current view.", kind="detections")
    else:
        add("Detected objects: " + ", ".join(sorted({str(d.get('label')) for d in dets if d.get('label')}))
            + ". Anything else named in the goal is NOT visible.", kind="detections")

    lid = st.get("lidar_clearance_m") or {}
    if any(isinstance(lid.get(k), (int, float)) for k in ("front", "left", "right", "rear")):
        add("Lidar clearance from the body edge: " + ", ".join(
            f"{k} {lid[k]:.2f} m" for k in ("front", "left", "right", "rear")
            if isinstance(lid.get(k), (int, float))) + ".", kind="lidar")
    lf = st.get("last_failure")
    if lf:
        add(f"Last failure: {lf.get('tool')} -> {lf.get('status')}"
            + (f" ({lf.get('reason')})" if lf.get("reason") else "")
            + (f": {str(lf.get('diagnosis'))[:200]}" if lf.get("diagnosis") else "") + ".",
            kind="failure")
    gr = _goal_relation_fact(goal, [d.get("label") for d in dets]) if goal else None
    if gr:
        add(gr["text"], kind="goal_relation", goal_relation=gr)
        ref_fact = next((f for f in facts if f.get("object") and _norm(f["object"]) == _norm(gr["ref"])), None)
        carried_lbl = gr.get("carried")
        if not carried_lbl:   # e.g. voice "Thee cylinder ..." lost the colour: the one other object
            others = [f["object"] for f in facts if f.get("object") and _norm(f["object"]) != _norm(gr["ref"])]
            carried_lbl = others[0] if len(others) == 1 else None
        pick_fact = next((f for f in facts if f.get("object") and carried_lbl
                          and _norm(f["object"]) == _norm(carried_lbl)), None)
        rd = (ref_fact or {}).get("depth_mm")
        pd = (pick_fact or {}).get("depth_mm")
        if isinstance(rd, (int, float)) and carrying is not True:
            # Where the reference will be AFTER the pick. Approaching the object to pick moves
            # the base forward ~ (its depth - 230 mm), which brings the reference closer by
            # about the same amount. 2026-11-02: a rule that forced approach(reference) BEFORE
            # the pick (red 14 mm beyond) made the agent drive to red first, then needed 4 more
            # moves to grasp blue — approaching blue alone would have put red at ~219 mm.
            fwd = max(0, int(pd) - 230) if isinstance(pd, (int, float)) and pd > hi else 0
            pred = int(rd) - fwd
            # Does the pick-side approach turn the base? move_to_object turns toward an object
            # outside the arm yaw band; the reference's predicted range is then unreliable.
            turns = bool(fwd) and pick_fact is not None and pick_fact.get("in_yaw_band") is False
            need_mm = 0 if lo <= pred <= hi else pred - PLACE_TARGET_MM
            rep_dir = "forward" if need_mm > 0 else "backward"
            rep_mm = min(abs(need_mm), REPOSITION_MAX_MM)
            if turns:
                verdict = ("the approach turns the base toward the object to pick, so this is only a rough "
                           "estimate: no carrying move is added; place_at re-measures and corrects with a measured step")
                rep_mm = 0
            elif not need_mm:
                verdict = "inside the place window: no carrying move needed"
            else:
                verdict = (f"{'beyond' if need_mm > 0 else 'closer than'} the place window -> the robot "
                           f"code moves the base {rep_dir} {rep_mm} mm while carrying, after the pick and "
                           f"before the {('stack' if gr['rel'] == 'top' else 'place')} (not a skill to plan)"
                           + (f" (capped at {REPOSITION_MAX_MM} mm; place_at corrects the rest)"
                              if abs(need_mm) > REPOSITION_MAX_MM else "")
                           + "; do NOT move the base for the reference before the pick")
            add(f"After {'approaching and ' if fwd else ''}picking the "
                f"{carried_lbl or 'object'}, the placement reference {gr['ref']} will be at about "
                f"{pred} mm ({ref_fact['id']}{', base ~' + str(fwd) + ' mm forward' if fwd else ''}) — "
                f"{verdict}.", kind="ref_after_pick", ref=gr["ref"], pred_mm=pred,
                reposition=({"direction": rep_dir, "mm": rep_mm} if rep_mm else None))
    for phrase in goal_objects_missing(goal, [d.get("label") for d in dets]) if goal else []:
        add(f"The goal names the {phrase}, which is NOT detected in the current view -> it cannot "
            f"be picked or used as a reference now; reframe (turn) to look for it, or "
            f"ask_operator. Do not substitute another object.", kind="missing", missing=phrase)
    return facts


_COLOURS = ("red", "blue", "green", "yellow", "orange", "purple", "black", "white", "pink",
            "brown", "gray", "grey")


def goal_objects_missing(goal, labels):
    """'<colour> <noun>' phrases named in the goal that match no detected label (by colour)."""
    g = re.sub(r"[^a-z ]", " ", str(goal or "").lower())
    have = {(_norm(l).split() or [""])[0] for l in labels if l}
    out = []
    for m in re.finditer(r"\b(" + "|".join(_COLOURS) + r")\s+([a-z]+)", g):
        colour, noun = m.group(1), m.group(2)
        if colour not in have and f"{colour} {noun}" not in out:
            out.append(f"{colour} {noun}")
    return out


def facts_text(facts):
    return "\n".join(f"{f['id']} {f['text']}" for f in facts)


def skill_schema(scene_state, facts):
    """JSON schema for response_format: enums for skills, targets (detected labels),
    sides, directions and fact ids, so malformed or invented values cannot be produced."""
    labels = sorted({str(d.get("label")).strip() for d in (scene_state or {}).get("detections") or []
                     if d.get("label")})
    ids = [f["id"] for f in facts] or ["F1"]
    target = {"type": "string", "enum": labels + [""]}
    # The goal relation is the operator's literal instruction (parsed in code): restrict
    # the placement skill/side to it. In replay, every remaining invalid plan was a
    # "place(side=…)" for an "on top of" goal.
    skills, sides = list(MODEL_SKILLS), [""] + list(PLACE_SIDES_PLANAR)
    gr = next((f.get("goal_relation") for f in facts if f.get("kind") == "goal_relation"), None)
    if gr:
        if gr["rel"] == "top":
            skills.remove("place")
        else:
            skills.remove("stack")
            sides = ["", gr["rel"]]
    return {
        "type": "object",
        "properties": {
            "assessment": {"type": "array", "maxItems": 8, "items": {
                "type": "object",
                "properties": {"object": {"type": "string", "enum": labels or [""]},
                               "reachable_now": {"type": "string", "enum": ["yes", "no", "unknown"]},
                               "fact": {"type": "string", "enum": ids}},
                "required": ["object", "reachable_now", "fact"], "additionalProperties": False}},
            "skills": {"type": "array", "minItems": 1, "maxItems": 5, "items": {
                "type": "object",
                "properties": {"skill": {"type": "string", "enum": skills},
                               "target": target,
                               "side": {"type": "string", "enum": sides},
                               "direction": {"type": "string", "enum": [""] + sorted(set(REFRAME_DIRS) | set(REPOSITION_DIRS))},
                               "because": {"type": "array", "minItems": 1, "maxItems": 4,
                                           "items": {"type": "string", "enum": ids}}},
                "required": ["skill", "target", "side", "direction", "because"],
                "additionalProperties": False}},
            "reasoning": {"type": "string"},
        },
        "required": ["assessment", "skills", "reasoning"],
        "additionalProperties": False,
    }


def build_skill_messages(goal, kb_facts, scene_state, front_b64, side_b64s=()):
    """(messages, facts, schema) for the skill planner."""
    facts = derive_facts(scene_state, goal)
    content = []
    if front_b64:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{front_b64}"}})
    for b in side_b64s or ():
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}})
    views = "Image 1 = FRONT camera (now)."
    if side_b64s:
        views += f" Image 2{'-' + str(1 + len(side_b64s)) if len(side_b64s) > 1 else ''} = SIDE camera (recent)."
    learn = "\n".join(f"- {f}" for f in (kb_facts or [])[:4]) or "- (none)"
    content.append({"type": "text", "text": (
        f"GOAL: {goal}\n\n{views}\n\nFACTS (measured, ground truth):\n{facts_text(facts)}\n\n"
        f"PAST LEARNINGS (context, may be outdated; do not cite):\n{learn}\n\n"
        "Plan the skills.")})
    return ([{"role": "system", "content": SKILL_SYSTEM_PROMPT}, {"role": "user", "content": content}],
            facts, skill_schema(scene_state, facts))


def validate_skills(raw, scene_state, facts):
    """Skill-level validation + grounding. Returns {"skills", "issues", "contradictions",
    "citations": {"cited", "valid", "relevant"}, "valid"}. Never raises."""
    out = {"skills": [], "issues": [], "contradictions": [], "valid": False,
           "citations": {"skills": 0, "cited": 0, "valid": 0, "relevant": 0}}
    if not isinstance(raw, dict) or not isinstance(raw.get("skills"), list) or not raw["skills"]:
        out["issues"].append("no skills list in the answer")
        return out
    by_id = {f["id"]: f for f in facts}
    obj_fact = {_norm(f["object"]): f for f in facts if f.get("object")}
    labels = set(obj_fact)
    carrying = ((scene_state or {}).get("robot") or {}).get("carrying") is True
    approached = set()
    picked = None
    for i, s in enumerate(raw["skills"]):
        n = i + 1
        if not isinstance(s, dict):
            out["issues"].append(f"skill {n}: not an object"); continue
        sk, tgt = _norm(s.get("skill")), str(s.get("target") or "").strip()
        side, direction = _norm(s.get("side")), _norm(s.get("direction"))
        because = [str(b) for b in (s.get("because") or []) if isinstance(b, (str, int))]
        if sk not in SKILLS:
            out["issues"].append(f"skill {n}: unknown skill '{s.get('skill')}'"); continue
        out["citations"]["skills"] += 1
        if because:
            out["citations"]["cited"] += 1
        valid_ids = [b for b in because if b in by_id]
        if because and len(valid_ids) == len(because):
            out["citations"]["valid"] += 1
        tf = obj_fact.get(_norm(tgt))
        if tf is not None and tf["id"] in valid_ids:
            out["citations"]["relevant"] += 1
        elif sk in ("ask_operator", "reframe") and valid_ids:
            out["citations"]["relevant"] += 1
        if not because:
            out["issues"].append(f"skill {n} ({sk}): cites no fact")
        elif len(valid_ids) != len(because):
            out["issues"].append(f"skill {n} ({sk}): cites unknown fact ids {sorted(set(because) - set(by_id))}")
        rec = {"skill": sk, "target": tgt, "side": side, "direction": direction, "because": because}
        if sk in ("approach", "pick", "place", "stack"):
            if not tgt:
                out["issues"].append(f"skill {n} ({sk}): needs a target"); continue
            if labels and _norm(tgt) not in labels:
                out["issues"].append(f"skill {n} ({sk}): target '{tgt}' is not detected")
        if sk == "approach":
            if carrying:
                out["issues"].append(f"skill {n}: approach while carrying")
            if tf is not None and tf.get("reachable_now") == "yes":
                out["contradictions"].append(
                    f"skill {n}: approach('{tgt}') although {tf['id']} says it is reachable now")
            approached.add(_norm(tgt))
        elif sk == "pick":
            if carrying:
                out["issues"].append(f"skill {n}: pick while already carrying")
            picked = _norm(tgt)
            gr0 = next((f.get("goal_relation") for f in facts if f.get("kind") == "goal_relation"), None)
            if gr0 and gr0.get("carried") and picked != _norm(gr0["carried"]):
                gid = next(f["id"] for f in facts if f.get("kind") == "goal_relation")
                out["contradictions"].append(
                    f"skill {n}: pick('{tgt}') but the goal ({gid}) moves the {gr0['carried']}")
            if tf is not None and tf.get("reachable_now") in ("no", "unknown") and _norm(tgt) not in approached \
                    and not approached:   # after ANY approach the base moved: other depths are stale
                out["contradictions"].append(
                    f"skill {n}: pick('{tgt}') without approach although {tf['id']} says "
                    f"{'it is beyond the pick window' if tf['reachable_now'] == 'no' else 'its depth is unknown'}")
            if tf is not None and tf.get("in_yaw_band") is False and not any(
                    r["skill"] == "reframe" for r in out["skills"]):
                out["contradictions"].append(
                    f"skill {n}: pick('{tgt}') outside the arm yaw band ({tf['id']}) without a reframe first")
            carrying = True
        elif sk in ("place", "stack"):
            if sk == "place" and side not in PLACE_SIDES_PLANAR:
                out["issues"].append(f"skill {n}: place needs side in {list(PLACE_SIDES_PLANAR)}")
            if not carrying:
                out["issues"].append(f"skill {n}: {sk} while not carrying anything")
            if picked and _norm(tgt) == picked:
                out["issues"].append(f"skill {n}: {sk} relative to '{tgt}', the object being carried")
            carrying = False
        elif sk == "reposition":
            if direction not in REPOSITION_DIRS:
                out["issues"].append(f"skill {n}: reposition needs direction in {list(REPOSITION_DIRS)}")
            if not carrying:
                out["contradictions"].append(f"skill {n}: reposition while not carrying (it is the planned "
                                             f"move between the pick and the place)")
        elif sk == "reframe":
            if direction not in REFRAME_DIRS:
                out["issues"].append(f"skill {n}: reframe needs direction in {list(REFRAME_DIRS)}")
            elif direction == "backward" and carrying:
                out["issues"].append(f"skill {n}: reframe(backward) while carrying (only in-place turns allowed)")
            if direction == "backward":
                approached.add("__moved__")   # base moved: other depths are stale
        out["skills"].append(rec)
    gr = next((f.get("goal_relation") for f in facts if f.get("kind") == "goal_relation"), None)
    after = next((f for f in facts if f.get("kind") == "ref_after_pick"), None)
    if after:
        planned = (after.get("reposition") or {})
        reps_ = [r for r in out["skills"] if r["skill"] == "reposition"]
        # A missing reposition is not the model's job (code inserts it); one it plans anyway
        # is still judged.
        if not planned and reps_:
            out["contradictions"].append(
                f"reposition planned although {after['id']} says no carrying move is needed")
        elif reps_ and planned and any(r["direction"] != planned["direction"] for r in reps_):
            out["contradictions"].append(
                f"reposition direction differs from {after['id']} ({planned['direction']})")
    first_pick_i = next((i for i, r in enumerate(out["skills"]) if r["skill"] == "pick"), None)
    pre_pick = out["skills"][:first_pick_i] if first_pick_i is not None else out["skills"]
    if after:
        # Moving the base for the REFERENCE before the pick moves it relative to the object to
        # pick too (2026-11-02: approach(red) first cost 4 extra moves to grasp blue). The
        # place step corrects the reference distance with measured steps while carrying.
        for r in pre_pick:
            if (r["skill"] == "approach" and _norm(r["target"]) == _norm(after["ref"])) or \
                    (r["skill"] == "reframe" and r["direction"] == "backward"):
                out["contradictions"].append(
                    f"moves the base for the placement reference before the pick ({r['skill']}"
                    f"{'(' + r['target'] + ')' if r['target'] else '(' + r['direction'] + ')'}) although "
                    f"{after['id']} says to pick first and let the place step correct the distance")
                break
    for i, r in enumerate(pre_pick):
        if r["skill"] == "reframe" and r["direction"] == "backward" and any(
                x["skill"] == "approach" for x in pre_pick[i + 1:]):
            out["contradictions"].append(
                "reframe(backward) before an approach: the approach drives the base forward again "
                "and undoes the back-off")
            break
    missing = [f for f in facts if f.get("kind") == "missing"]
    if missing and not any(r["skill"] in ("reframe", "ask_operator") for r in out["skills"][:1]):
        acts = [r for r in out["skills"] if r["skill"] in ("approach", "pick", "place", "stack")]
        if acts:
            out["contradictions"].append(
                f"plan {acts[0]['skill']}s '{acts[0]['target']}' although "
                f"{', '.join(f['id'] for f in missing)} says the goal's "
                f"{', '.join(f['missing'] for f in missing)} is not detected (reframe or ask_operator first)")
    placements = [r for r in out["skills"] if r["skill"] in ("place", "stack")]
    if len(placements) > 1:
        out["issues"].append(f"{len(placements)} placements for one goal (repeats)")
    if gr:
        gid = next(f["id"] for f in facts if f.get("kind") == "goal_relation")
        if not placements:
            out["contradictions"].append(f"no placement although {gid} requires one")
        else:
            p = placements[0]
            ok_ref = _norm(p["target"]) == _norm(gr["ref"])
            ok_rel = (p["skill"] == "stack") if gr["rel"] == "top" else \
                (p["skill"] == "place" and p["side"] == gr["rel"])
            if not (ok_ref and ok_rel):
                got = "stack" if p["skill"] == "stack" else f"place(side={p['side']})"
                out["contradictions"].append(
                    f"placement {got} on '{p['target']}' does not match the goal relation {gid} "
                    f"({gr['rel']} of '{gr['ref']}')")
    out["valid"] = bool(out["skills"]) and not out["issues"] and not out["contradictions"]
    return out


def expand_skills(skills):
    """Skill list -> tool-level steps (the protocol the tools enforce)."""
    steps = []
    for s in skills:
        sk, tgt = s["skill"], s.get("target")
        if sk == "approach":
            steps += [{"action": "move_to_object", "target": tgt},
                      {"action": "detect_objects", "target": tgt}]
        elif sk == "pick":
            steps += [{"action": "pick_object", "target": tgt},
                      {"action": "arm_control", "arg": "hold"},
                      {"action": "arm_control", "arg": "lift"}]
        elif sk in ("place", "stack"):
            steps += [{"action": "arm_control", "arg": "survey"},
                      {"action": "detect_objects", "target": tgt},
                      {"action": "place_at_object", "target": tgt,
                       "arg": "top" if sk == "stack" else s.get("side")}]
        elif sk == "reposition":
            steps.append({"action": "drive", "arg": s.get("direction"),
                          "distance_mm": int(s.get("distance_mm") or REPOSITION_MAX_MM // 2),
                          "reposition": True})
        elif sk == "reframe":
            d = {"action": "drive", "arg": s.get("direction")}
            if s.get("direction") == "backward":
                d["distance_mm"] = int(s.get("distance_mm") or REFRAME_BACK_MM)
            else:
                d["angle_deg"] = int(s.get("angle_deg") or REFRAME_TURN_DEG)
            steps += [d, {"action": "detect_objects"}]
        elif sk == "ask_operator":
            steps.append({"action": "speak", "arg": "I need your help: the goal does not match what I measure."})
            break
    return steps


def skill_plan_from_answer(parsed, scene_state, facts):
    """Same dict shape as plan_from_answer (steps/valid/issues/model_valid/model_issues/
    auto_fixes) plus skills, facts and grounding metrics. model_valid judges the MODEL's
    skills (format issues + physical contradictions); steps are the code expansion,
    validated with the tool-level validator."""
    sv = validate_skills(parsed, scene_state, facts)
    planned_rep = next((f.get("reposition") for f in facts if f.get("kind") == "ref_after_pick"), None)
    # Cosmos often appends a "fallback" retry after the goal's placement (reframe + place
    # again). The plan ends with the placement, so drop the tail in code (listed in
    # auto_fixes); model_valid / model_issues still judge the model's own answer.
    auto_fixes = []
    first_place = next((i for i, r in enumerate(sv["skills"]) if r["skill"] in ("place", "stack")), None)
    model_valid, model_issues = sv["valid"], sv["issues"] + sv["contradictions"]
    if first_place is not None and first_place + 1 < len(sv["skills"]):
        tail = sv["skills"][first_place + 1:]
        auto_fixes.append(f"dropped {len(tail)} skill(s) after the placement: "
                          + ", ".join(r["skill"] for r in tail))
        trimmed = dict(parsed or {}, skills=[{k: r[k] for k in ("skill", "target", "side", "direction", "because")}
                                             for r in sv["skills"][:first_place + 1]])
        sv = validate_skills(trimmed, scene_state, facts)
    # The carrying move is code's decision: drop any reposition the model planned and insert
    # the fact's one right after the first pick (only when a placement follows it).
    if any(r["skill"] == "reposition" for r in sv["skills"]):
        auto_fixes.append("dropped model-planned reposition (the code plans the carrying move)")
        sv["skills"] = [r for r in sv["skills"] if r["skill"] != "reposition"]
    pick_i = next((i for i, r in enumerate(sv["skills"]) if r["skill"] == "pick"), None)
    if planned_rep and pick_i is not None and any(
            r["skill"] in ("place", "stack") for r in sv["skills"][pick_i + 1:]):
        sv["skills"].insert(pick_i + 1, {"skill": "reposition", "target": "", "side": "",
                                         "direction": planned_rep["direction"], "because": [],
                                         "distance_mm": int(planned_rep["mm"]), "by_code": True})
        auto_fixes.append(f"added reposition({planned_rep['direction']}, {planned_rep['mm']} mm) "
                          f"after the pick (ref_after_pick)")
    for s in sv["skills"]:
        if s["skill"] == "reframe" and s.get("direction") == "backward":
            s["distance_mm"] = REFRAME_BACK_MM
    steps = expand_skills(sv["skills"])
    tool = validate_plan({"reasoning": str((parsed or {}).get("reasoning", ""))[:500], "steps": steps},
                         scene_state) if steps else {"reasoning": "", "steps": [], "issues": ["no skills"],
                                                     "valid": False}
    c = sv["citations"]
    return {
        "reasoning": str((parsed or {}).get("reasoning", ""))[:500],
        "steps": tool["steps"], "valid": tool["valid"] and not sv["contradictions"],
        "issues": tool["issues"] + sv["contradictions"],
        "model_valid": model_valid, "model_issues": model_issues,
        "auto_fixes": auto_fixes, "dropped": 0,
        "skills": sv["skills"], "assessment": (parsed or {}).get("assessment") or [],
        "facts": [{"id": f["id"], "text": f["text"]} for f in facts],
        "grounding": {"skills": c["skills"],
                      "cited_rate": round(c["cited"] / c["skills"], 3) if c["skills"] else None,
                      "valid_citation_rate": round(c["valid"] / c["skills"], 3) if c["skills"] else None,
                      "relevant_citation_rate": round(c["relevant"] / c["skills"], 3) if c["skills"] else None,
                      "contradictions": len(sv["contradictions"])},
    }


def physics_contradictions(steps, scene_state, goal=None):
    """Mode-independent check on TOOL-level steps (for comparing the tool planner and the
    skill planner on the same scenes): approaching a target the measurements say is
    reachable now, picking a target beyond/unknown depth without approaching it, and a
    placement that does not match the relation stated in the goal."""
    facts = derive_facts(scene_state, goal)
    obj = {_norm(f["object"]): f for f in facts if f.get("object")}
    out, approached = [], set()
    gr = next((f.get("goal_relation") for f in facts if f.get("kind") == "goal_relation"), None)
    picked = None
    for s in steps or []:
        a, t = s.get("action"), _norm(s.get("target"))
        f = obj.get(t)
        if a == "move_to_object":
            if f and f.get("reachable_now") == "yes":
                out.append(f"approach '{s.get('target')}' already reachable ({f['id']})")
            approached.add(t)
        elif a == "pick_object":
            if f and f.get("reachable_now") in ("no", "unknown") and t not in approached and not approached:
                out.append(f"pick '{s.get('target')}' without approach ({f['reachable_now']} reach)")
            if gr and gr.get("carried") and t != _norm(gr["carried"]):
                out.append(f"pick '{s.get('target')}' but the goal moves the {gr['carried']}")
            picked = t
        elif a == "place_at_object" and picked and t == picked:
            out.append(f"place relative to the carried '{s.get('target')}'")
    places = [s for s in steps or [] if s.get("action") == "place_at_object"]
    ra = next((f for f in facts if f.get("kind") == "ref_after_pick"), None)
    if ra:
        ip = next((i for i, s in enumerate(steps or []) if s.get("action") == "pick_object"), None)
        pre = (steps or [])[:ip] if ip is not None else (steps or [])
        if any(s.get("action") == "move_to_object" and _norm(s.get("target")) == _norm(ra["ref"]) for s in pre):
            out.append(f"approaches the placement reference '{ra['ref']}' before the pick")
    missing = [f["missing"] for f in facts if f.get("kind") == "missing"]
    acts = [s for s in steps or [] if s.get("action") in ("move_to_object", "pick_object", "place_at_object", "drive")]
    if missing and acts and acts[0].get("action") != "drive":
        out.append(f"acts on '{acts[0].get('target')}' although the goal's {', '.join(missing)} is not detected")
    if gr:
        if not places:
            out.append(f"no placement for goal relation {gr['rel']} of '{gr['ref']}'")
        elif not (_norm(places[0].get("target")) == _norm(gr["ref"]) and _norm(places[0].get("arg")) == gr["rel"]):
            out.append(f"placement {places[0].get('arg')} of '{places[0].get('target')}' != goal "
                       f"{gr['rel']} of '{gr['ref']}'")
    return out
