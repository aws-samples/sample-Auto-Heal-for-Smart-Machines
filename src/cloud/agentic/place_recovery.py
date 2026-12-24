"""Recovery advice for a refused place_at_object (pure functions, no I/O).

The robot reports WHY a placement was refused in `failure_kind` (see gst_webrtc_master.py
PlaceRefusal). Choosing the right recovery matters: on 2026-11-02 sparse depth on a
reference that sat dead ahead was reported as "too close", the agent backed off by 10 mm and
forward by 6 mm (below the ~5 mm odometry accuracy) and nothing changed; turning 11 deg,
which moved the reference off the image centre, fixed it.
"""
import math

CAM_FX = 477.57421875          # same intrinsics as the robot (STACK_FX)
IMAGE_CENTRE_X = 320
MIN_MEANINGFUL_DRIVE_MM = 20   # smaller base moves are within odometry error and do nothing
OFFCENTRE_PX = 90              # successes: references 74-234 px off the centre; failures: +20/+22
PAN_MAX_DEG = 45               # robot SURVEY_PAN_MAX_DEG
MAX_STEP_MM = 120
TARGET_DEPTH_MM = 230          # middle of the 200-250 mm window


def pan_for_pixel(center_x, current_pan_deg, target_x, fx=CAM_FX, pan_max=PAN_MAX_DEG):
    """Survey pan (deg) that moves a reference seen at `center_x` (at `current_pan_deg`) to
    `target_x`. Positive pan looks left, which moves objects RIGHT in the image. Exact pinhole
    geometry: the object's bearing is atan((x - cx) / fx); the pan changes it by the pan delta.
    (For target_x = the image centre this is the formula the agent already uses to centre.)"""
    bearing_now = math.atan((center_x - IMAGE_CENTRE_X) / fx)
    bearing_want = math.atan((target_x - IMAGE_CENTRE_X) / fx)
    delta = math.degrees(bearing_want - bearing_now)
    return int(max(-pan_max, min(pan_max, round(current_pan_deg + delta))))


def offcentre_pan_options(center_x, current_pan_deg, offcentre_px=OFFCENTRE_PX):
    """Pans that put the reference ~offcentre_px to the left or right of the image centre,
    smallest change first. Each: {"pan_deg", "reference_x_after"}."""
    out = []
    for target in (IMAGE_CENTRE_X - offcentre_px, IMAGE_CENTRE_X + offcentre_px):
        pan = pan_for_pixel(center_x, current_pan_deg, target)
        if pan != int(current_pan_deg):
            out.append({"pan_deg": pan, "reference_x_after": target})
    out.sort(key=lambda o: abs(o["pan_deg"] - int(current_pan_deg)))
    return out


def drive_step_mm(depth_mm, target_mm=TARGET_DEPTH_MM):
    """Signed base step to bring a reference at `depth_mm` to `target_mm`: (direction, mm) or
    None when the needed step is below MIN_MEANINGFUL_DRIVE_MM (it would be noise)."""
    if not isinstance(depth_mm, (int, float)) or depth_mm <= 0:
        return None
    need = int(depth_mm) - target_mm
    if abs(need) < MIN_MEANINGFUL_DRIVE_MM:
        return None
    return ("forward" if need > 0 else "backward", int(min(MAX_STEP_MM, abs(need))))


def depth_coverage_advice(reference_label, center_x, current_pan_deg, status):
    """Response for failure_kind == 'depth_coverage_low'."""
    pct = status.get("valid_depth_pct")
    n_body = status.get("n_body")
    opts = offcentre_pan_options(center_x, current_pan_deg)
    pan_text = " or ".join(
        f"arm_control('survey', pan_deg={o['pan_deg']}) (puts it near x={o['reference_x_after']})"
        for o in opts) or "a small in-place turn"
    return {
        "status": "place_failed",
        "reason": status.get("reason"),
        "diagnosis": "depth_coverage_low",
        "valid_depth_pct": pct,
        "n_body": n_body,
        "ref_depth_mm": status.get("ref_depth_mm"),
        "pan_options": opts,
        "error": (
            f"Placement refused: the depth camera sees too little of '{reference_label}' "
            f"(valid depth on {pct}% of its pixels, {n_body} body points). Its distance "
            f"({status.get('ref_depth_mm')} mm) is fine, so DO NOT back off or step forward: a "
            f"base move of a few mm is below the odometry accuracy and changes nothing. Sparse "
            f"depth has been seen when the reference sits near the image centre (x={center_x}), "
            f"where the arm or the carried object can shadow the depth sensor. You are STILL "
            f"HOLDING the object. Change the VIEW without moving the base: {pan_text}, then "
            f"detect_objects('{reference_label}') and place_at_object again (the first call is a "
            f"preview). If panning does not help, a small in-place turn (10-15 deg) does the "
            f"same. Verify from the result; do not repeat the same view."),
    }


def height_miss_advice(reference_label, center_x, current_pan_deg, status):
    """Response for failure_kind == 'height_miss' (release height unreachable by whole-degree
    servos). Not a distance problem."""
    opts = offcentre_pan_options(center_x, current_pan_deg, offcentre_px=40)
    return {
        "status": "place_failed",
        "reason": status.get("reason"),
        "diagnosis": "release_height_miss",
        "miss_mm": status.get("miss_mm"),
        "pan_options": opts,
        "error": (
            f"Placement refused: the arm cannot hit the release height above '{reference_label}' "
            f"within tolerance with its whole-degree servos (miss {status.get('miss_mm')} mm). "
            f"This is NOT a distance problem; do not drive. You are STILL HOLDING the object. A "
            f"small change of view changes the joint rounding: arm_control('survey', pan_deg=N) "
            f"with N about 5 deg from the current pan, or an in-place turn of a few degrees, then "
            f"detect_objects('{reference_label}') and place_at_object again."),
    }


def too_close_step(status):
    """(direction, mm, hint) for a genuine 'too close' refusal; mm None when too small."""
    rd = status.get("ref_depth_mm")
    step = drive_step_mm(rd)
    if step and step[0] == "backward":
        return step[0], step[1], (
            f" Measured reference depth: {int(rd)} mm; drive('backward', distance_mm={step[1]}) "
            f"brings it to ~{TARGET_DEPTH_MM} mm.")
    return None, None, ""
