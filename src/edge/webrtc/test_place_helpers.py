"""Offline tests for the placement helpers in gst_webrtc_master.py:
classify_reference_measurement, refine_release_joints, render_depth_diag, PlaceRefusal.

Numbers in the classification cases are the real ones from the 2026-11-02 pick-and-place
(reference dead ahead; the old code called all of these "too close" and told the agent to
back the base off by 6-10 mm, which did nothing).

    python3 src/edge/webrtc/test_place_helpers.py
"""
import ast
import math
import os
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from source_extract import load_statements  # noqa: E402

SRC = os.environ.get("MASTER_SRC") or os.path.join(os.path.dirname(__file__), "gst_webrtc_master.py")
tree = ast.parse(open(SRC).read())


def names(t):
    if isinstance(t, ast.Name):
        return [t.id]
    if isinstance(t, ast.Tuple):
        return [n for e in t.elts for n in names(e)]
    return []


nodes, optional = [], []
for node in tree.body:
    if isinstance(node, ast.Assign) and all(n.startswith("STACK_") for t in node.targets for n in names(t)):
        nodes.append(node)
        optional.append(node)  # constants that need unavailable names are not used here
    if isinstance(node, ast.ClassDef) and node.name == "PlaceRefusal":
        nodes.append(node)
    if isinstance(node, ast.FunctionDef) and node.name in (
            "classify_reference_measurement", "refine_release_joints", "render_depth_diag"):
        nodes.append(node)
ns = load_statements(nodes, {"np": np, "cv2": cv2, "time": time, "math": math},
                     tolerant=optional, name="place_helpers", source_path=SRC)

classify = ns["classify_reference_measurement"]
refine = ns["refine_release_joints"]
render = ns["render_depth_diag"]


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


# ---- classify_reference_measurement --------------------------------------------------------
good = {"n_body": 3416, "ref_r": 0.0134}
check(classify(good, {"mask_px": 2136, "mask_valid_px": 1046}, 226) is None, "good measurement passes")

k, msg, info = classify({"n_body": 1859, "ref_r": 0.022}, {"mask_px": 2483, "mask_valid_px": 1033}, 224)
check(k == "depth_coverage_low" and info["valid_depth_pct"] == 42 and "NOT too close" in msg,
      f"224 mm, radius defaulted, 42% valid -> depth_coverage_low ({msg[:70]}...)")
k, msg, info = classify({"n_body": 969, "ref_r": 0.0209}, {"mask_px": 2475, "mask_valid_px": 507}, 239)
check(k == "depth_coverage_low" and info["valid_depth_pct"] == 20, "239 mm, 969 points, 20% valid -> depth_coverage_low")
k, msg, info = classify({"n_body": 550, "ref_r": 0.022}, {"mask_px": 2600, "mask_valid_px": 600}, 198)
check(k == "too_close" and "too close" in msg, "198 mm, 550 points -> genuinely too_close")
k, _, info = classify({"n_body": 0}, {"mask_px": 0, "mask_valid_px": 0}, 230)
check(k == "depth_coverage_low" and info["valid_depth_pct"] == 0, "empty mask does not divide by zero")

# PlaceRefusal carries the structured fields
e = ns["PlaceRefusal"]("depth_coverage_low", "x", valid_depth_pct=20, n_body=969)
check(e.kind == "depth_coverage_low" and e.info["n_body"] == 969 and str(e) == "x", "PlaceRefusal carries kind + info")


# ---- refine_release_joints -----------------------------------------------------------------
def fk(j):
    """Planar 3-link arm (joints 2-4, degrees) + base rotation joint1: returns x, y, z, pitch."""
    a2, a3, a4 = math.radians(j[1] - 90), math.radians(j[2] - 90), math.radians(j[3] - 90)
    l2, l3, l4 = 0.105, 0.098, 0.150
    r = l2 * math.cos(a2) + l3 * math.cos(a2 + a3) + l4 * math.cos(a2 + a3 + a4)
    z = 0.10 + l2 * math.sin(a2) + l3 * math.sin(a2 + a3) + l4 * math.sin(a2 + a3 + a4)
    th = math.radians(j[0] - 90)
    return (r * math.cos(th), r * math.sin(th), z, a2 + a3 + a4)


base = [83, 36, 90, 14, 90]
# choose a wanted point that one neighbouring integer combination hits almost exactly
target_j = [83, 37, 89, 13, 90]   # (+1, -1, -1) deg: +2.8 mm in z, 0.5 mm in xy
want = list(fk(target_j)[:3])
start_err = abs(fk(base)[2] - want[2])
check(start_err > 0.0015, f"setup: the start misses the wanted height by {start_err * 1000:.1f} mm")
calls = {"n": 0}


def fk_counted(j):
    calls["n"] += 1
    return fk(j)


rj, pose, n = refine(base, want, fk_counted)
err = abs(pose[2] - want[2])
check(err < 0.001, f"refinement reaches {err * 1000:.2f} mm (was {start_err * 1000:.1f} mm), joints {rj}")
check(calls["n"] <= 27, f"bounded FK evaluations ({calls['n']} <= 27)")
check(all(abs(a - b) <= 1 for a, b in zip(rj[1:4], base[1:4])) and rj[0] == base[0] and rj[4] == base[4],
      "only joints 2-4, at most 1 deg each")
check(abs(pose[3] - fk(base)[3]) <= 0.05, "gripper pitch stays within tolerance")

# if the base is already good it is returned untouched with no extra evaluations
calls["n"] = 0
rj, pose, n = refine(target_j, want, fk_counted)
check(rj == target_j and calls["n"] == 1, "already within 1 mm -> unchanged after a single FK call")

# a wanted point 15 mm away in xy: the start already misses it by 15 mm, so a candidate may not be
# WORSE in xy than the start (no trading lateral position for height)
far = [want[0] + 0.015, want[1], want[2]]
rj, pose, n = refine(base, far, fk)
b = fk(base)
check(math.hypot(pose[0] - far[0], pose[1] - far[1]) <= math.hypot(b[0] - far[0], b[1] - far[1]) + 0.0006,
      "does not trade xy position for height")

# FK unavailable -> start returned
rj, pose, n = refine(base, want, lambda j: None)
check(rj == base and pose is None and n == 0, "FK unavailable -> start unchanged")

# time budget
t = {"v": 0.0}
rj, pose, n = refine(base, want, fk, max_s=0.5, clock=lambda: t.__setitem__("v", t["v"] + 0.3) or t["v"])
check(n <= 3, f"time budget stops the search early ({n} evaluations)")

# ---- render_depth_diag ---------------------------------------------------------------------
frame = np.full((480, 640, 3), 140, np.uint8)
cv2.rectangle(frame, (310, 240), (370, 320), (30, 30, 200), -1)
depth = np.full((480, 640), 0.30, np.float32)
depth[240:320, 310:340] = 0.0          # left half of the object has no depth
mask = np.zeros((480, 640), np.uint8)
mask[240:320, 310:370] = 255
jpg = render(frame, depth, mask, 340, 280)
check(jpg is not None and len(jpg) < 60000, f"diagnostic JPEG rendered ({len(jpg) if jpg else 0} bytes)")
img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
check(img.shape == (200, 600, 3), f"three 200x200 panels side by side {img.shape}")
red = int(((img[:, 400:, 2] > 150) & (img[:, 400:, 1] < 80)).sum())
green = int(((img[:, 400:, 1] > 150) & (img[:, 400:, 2] < 80)).sum())
check(red > 500 and green > 500, f"panel 3 shows both no-depth (red {red}px) and valid (green {green}px)")
# reference near an image corner and an all-invalid depth image must not raise
check(render(frame, np.zeros((480, 640), np.float32), mask, 5, 5) is not None, "corner reference, no depth at all")
check(render(frame, depth, mask, 340, 280, max_bytes=10) is None, "over the size cap -> None (never oversize)")
print("ALL PASS")
