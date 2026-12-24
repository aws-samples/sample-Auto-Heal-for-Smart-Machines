"""Offline test for the colour re-tracker (_object_color_sig / _retrack_object).

Regression for 2026-11-02: three move_to_object approaches aborted as object_lost after
26-33 mm of travel. The area gate allowed a blob of at most 4x the *central patch* of the
detected box (~ the box area); a whole-object blob already filled 90-95% of that, so the
object looking a little bigger as the robot closed in made the tracker return None.

The two methods are extracted from the source (the module needs ROS + GStreamer to import).

    python3 src/edge/webrtc/test_retrack.py
    MASTER_SRC=/path/to/older/gst_webrtc_master.py python3 src/edge/webrtc/test_retrack.py   # check a version
"""
import ast
import os
import sys
import threading

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from source_extract import load_statements  # noqa: E402

SRC = os.environ.get("MASTER_SRC") or os.path.join(os.path.dirname(__file__), "gst_webrtc_master.py")
tree = ast.parse(open(SRC).read())
nodes = [
    b
    for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "RobotNode"
    for b in n.body if isinstance(b, ast.FunctionDef) and b.name in ("_object_color_sig", "_retrack_object")
]
ns = load_statements(nodes, {"cv2": cv2, "np": np, "frame_lock": threading.Lock(), "latest_frame": None},
                     name="retrack", source_path=SRC)


class Dummy:
    pass


D = Dummy()
sig_fn, retrack = ns["_object_color_sig"], ns["_retrack_object"]


def scene(cx, cy, w, h, extra=None):
    """Grey table, a blue cylinder-ish rounded box (fills ~90% of its bbox), optional extras."""
    img = np.full((480, 640, 3), (150, 150, 150), np.uint8)
    for x0, y0, x1, y1, col in (extra or []):
        cv2.rectangle(img, (x0, y0), (x1, y1), col, -1)
    x0, y0 = int(cx - w / 2), int(cy - h / 2)
    cv2.rectangle(img, (x0, y0), (x0 + w, y0 + h), (200, 80, 20), -1)   # BGR blue
    cv2.rectangle(img, (x0 + w // 3, y0), (x0 + w // 3 + 3, y0 + h), (215, 95, 30), -1)  # shading
    return img, [x0, y0, w, h]


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


# ---- 1. growth while approaching (the 2026-11-02 failure) ----------------------------------
frame, bbox = scene(392, 133, 48, 64)           # detection from ~300 mm
sig = sig_fn(D, bbox, frame)
old_limit = sig["seed_area"] * 4                  # the previous area gate
pos = (392, 133)
found_all = True
blob_over_old = False
w, h = 48, 64
for factor in (1.0, 1.1, 1.2, 1.3, 1.4, 1.5):    # 300 -> ~200 mm is ~1.5x linear
    fr, _ = scene(392, 133 + int((factor - 1) * 60), int(48 * factor), int(64 * factor))
    r = retrack(D, sig, frame=fr, last_center=pos)
    area = getattr(D, "_last_track_area", 0) if r else 0
    print(f"  factor {factor}: found={r} blob_area={area:.0f} old_limit={old_limit}")
    if r is None:
        found_all = False
        break
    pos = r
    blob_over_old = blob_over_old or area > old_limit
check(found_all, "object stays tracked while it grows 1.5x as the robot approaches")
check(blob_over_old, "the blob did exceed the OLD limit (seed*4), so the old gate would have lost it")

# ---- 2. a huge same-hue background region is still rejected --------------------------------
frame, bbox = scene(392, 133, 48, 64)
sig = sig_fn(D, bbox, frame)
bg, _ = scene(392, 133, 48, 64, extra=[(250, 40, 639, 300, (200, 80, 20))])  # blue floor patch
# the object sits inside the big blue region -> one merged blob far larger than 4x the box
r = retrack(D, sig, frame=bg, last_center=(392, 133))
check(r is None, "a blob far larger than the object (merged same-hue background) is rejected")

# ---- 3. a legacy signature (no bbox_area/track_area) still works ----------------------------
legacy = {"hist": sig["hist"], "seed_area": sig["seed_area"], "seed_center": sig["seed_center"]}
frame, _ = scene(392, 133, 48, 64)
check(retrack(D, legacy, frame=frame, last_center=(392, 133)) is not None,
      "a signature without bbox_area still tracks")

# ---- 4. nothing found when the object is gone -----------------------------------------------
empty = np.full((480, 640, 3), (150, 150, 150), np.uint8)
check(retrack(D, sig, frame=empty, last_center=(392, 133)) is None, "no object -> None")
print("ALL PASS")
