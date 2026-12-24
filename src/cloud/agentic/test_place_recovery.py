"""Offline tests for place_recovery.py (agent-side recovery advice for a refused placement).

Cases are the real ones from the 2026-11-02 pick-and-place: the reference sat dead ahead
(x=340-342) at 224-244 mm, depth coverage was sparse, the old advice was a 10 mm back step and
a 6 mm forward step (below the odometry accuracy), and what fixed it was an 11 deg turn that
moved the reference to x=246.

    python3 src/cloud/agentic/test_place_recovery.py
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import place_recovery as pr  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


# ---- drive_step_mm: no steps below the odometry accuracy -----------------------------------
check(pr.drive_step_mm(224) is None, "224 mm is within 20 mm of 230 -> no drive hint (was 'back 6 mm')")
check(pr.drive_step_mm(239) is None, "239 mm -> no drive hint (was 'forward 9 mm')")
check(pr.drive_step_mm(263) == ("forward", 33), "263 mm -> forward 33 mm")
check(pr.drive_step_mm(205) == ("backward", 25), "205 mm -> backward 25 mm")
check(pr.drive_step_mm(500) == ("forward", pr.MAX_STEP_MM), "step capped at 120 mm")
check(pr.drive_step_mm(None) is None and pr.drive_step_mm(0) is None, "unknown depth -> no hint")

# ---- pan math ------------------------------------------------------------------------------
# panning left (positive) moves objects RIGHT in the image; centring a reference at x=86 needs +
check(pr.pan_for_pixel(86, 0, 320) > 0, "reference on the left: pan left (+) to centre it")
check(pr.pan_for_pixel(500, 0, 320) < 0, "reference on the right: pan right (-) to centre it")
check(pr.pan_for_pixel(342, 0, 342) == 0, "already there -> no change")
check(pr.pan_for_pixel(86, 40, 640) == pr.PAN_MAX_DEG or abs(pr.pan_for_pixel(86, 40, 640)) <= pr.PAN_MAX_DEG,
      "clamped to the robot's pan limit")
# applying the same atan model back must put the reference near the target
for x in (86, 246, 342, 500):
    for cur in (0, 12, -20):
        for tgt in (230, 410):
            p = pr.pan_for_pixel(x, cur, tgt)
            moved = 320 + 477.57 * math.tan(math.atan((x - 320) / 477.57) + math.radians(p - cur))  # pan left (+) raises the bearing
            if abs(p) < pr.PAN_MAX_DEG:
                assert abs(moved - tgt) <= 477.57 * math.radians(1.0) + 1, (x, cur, tgt, p, moved)
check(True, "pan options place the reference within one degree's worth of pixels of the target (exact pinhole model)")

# ---- the real failure ----------------------------------------------------------------------
opts = pr.offcentre_pan_options(342, 0)
check(len(opts) == 2 and abs(opts[0]["pan_deg"]) <= abs(opts[1]["pan_deg"]), "two options, smaller pan first")
left = [o for o in opts if o["reference_x_after"] == 230][0]
check(left["pan_deg"] < 0, f"reference at x=342 -> x=230 needs a RIGHT pan ({left['pan_deg']} deg); the 11 deg right turn fixed it")
check(all(abs(o["reference_x_after"] - 320) == pr.OFFCENTRE_PX for o in opts), "options sit 90 px off the centre")

status = {"failure_kind": "depth_coverage_low", "valid_depth_pct": 42, "n_body": 1859,
          "ref_depth_mm": 224, "reason": "depth coverage on the reference is too sparse"}
adv = pr.depth_coverage_advice("red cylinder", 340, 0, status)
check(adv["diagnosis"] == "depth_coverage_low" and adv["status"] == "place_failed", "diagnosis + status set")
check("DO NOT back off" in adv["error"] and "pan_deg=" in adv["error"], "advice says do not drive and gives a pan")
check("42%" in adv["error"] and "224 mm" in adv["error"], "advice quotes the measurement")
check(adv["pan_options"] == pr.offcentre_pan_options(340, 0), "pan options are returned as data too")

adv2 = pr.height_miss_advice("red cylinder", 86, 0, {"miss_mm": 3.6, "reason": "r"})
check(adv2["diagnosis"] == "release_height_miss" and "NOT a distance problem" in adv2["error"]
      and "do not drive" in adv2["error"], "height miss: not a distance problem")

d, mm, hint = pr.too_close_step({"ref_depth_mm": 198})
check((d, mm) == ("backward", 32) and "198" in hint, "genuinely too close (198 mm) -> backward 32 mm")
d, mm, hint = pr.too_close_step({"ref_depth_mm": 224})
check(mm is None and hint == "", "224 mm 'too close' -> no tiny step")
print("ALL PASS")
