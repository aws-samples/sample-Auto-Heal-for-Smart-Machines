#!/usr/bin/env python3
"""
Generate the filtered edge control video frames for Cosmos Transfer 2.5 object replacement.

Canny edges are kept everywhere EXCEPT inside the object mask (dilated by a small margin),
so the robot, wheels and background keep their structure while the model is free to change
the shape of the object being replaced.

Inputs:  <frames-dir>/<NNNNN>.jpg|png   video frames (object_swap_pipeline.py)
         <mask-dir>/<NNNNN>.png         object masks, white = object (SAM 2)
Output:  <output-dir>/<NNNNN>.png       edge maps, white edges on black

Usage:
    python3 ~/make_filtered_edge.py
    python3 ~/make_filtered_edge.py --frames-dir ~/block_swap/frames --mask-dir ~/block_swap/seg \
        --output-dir ~/block_swap/filtered_edge --low 100 --high 200 --dilate 9
"""
import argparse
import os

import cv2
import numpy as np


def filtered_edges(frame_bgr, mask, low=100, high=200, dilate=9):
    """Canny edges of `frame_bgr` with everything inside `mask` (non-zero) removed.
    The mask is dilated by `dilate` pixels so the object's own outline is removed too."""
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)
    edges = cv2.Canny(gray, low, high)
    if mask is None:
        return edges
    if mask.shape[:2] != edges.shape[:2]:
        mask = cv2.resize(mask, (edges.shape[1], edges.shape[0]), interpolation=cv2.INTER_NEAREST)
    m = (mask > 127).astype(np.uint8)
    if dilate > 0:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * dilate + 1, 2 * dilate + 1))
        m = cv2.dilate(m, k)
    edges[m > 0] = 0
    return edges


def main():
    home = os.path.expanduser("~")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--frames-dir", default=os.path.join(home, "block_swap", "frames"))
    ap.add_argument("--mask-dir", default=os.path.join(home, "block_swap", "seg"))
    ap.add_argument("--output-dir", default=os.path.join(home, "block_swap", "filtered_edge"))
    ap.add_argument("--low", type=int, default=100, help="Canny low threshold")
    ap.add_argument("--high", type=int, default=200, help="Canny high threshold")
    ap.add_argument("--dilate", type=int, default=9, help="pixels the object mask is grown before removing edges")
    a = ap.parse_args()

    os.makedirs(a.output_dir, exist_ok=True)
    frames = sorted(f for f in os.listdir(a.frames_dir) if f.lower().endswith((".jpg", ".jpeg", ".png")))
    if not frames:
        raise SystemExit(f"no frames in {a.frames_dir}")
    missing = 0
    for name in frames:
        stem = os.path.splitext(name)[0]
        frame = cv2.imread(os.path.join(a.frames_dir, name))
        mask_path = os.path.join(a.mask_dir, stem + ".png")
        mask = cv2.imread(mask_path, cv2.IMREAD_GRAYSCALE) if os.path.exists(mask_path) else None
        missing += mask is None
        cv2.imwrite(os.path.join(a.output_dir, stem + ".png"), filtered_edges(frame, mask, a.low, a.high, a.dilate))
    print(f"wrote {len(frames)} edge maps to {a.output_dir}"
          + (f" ({missing} frames had no mask; their edges are unfiltered)" if missing else ""))


if __name__ == "__main__":
    main()
