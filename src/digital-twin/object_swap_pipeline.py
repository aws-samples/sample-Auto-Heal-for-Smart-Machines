#!/usr/bin/env python3
"""
Object Swap Pipeline for Cosmos Transfer 2.5
Preprocesses a real-world video to generate segmentation masks and edge maps,
then runs Cosmos Transfer inference to swap the target object.

Usage:
    source ~/sam2/.venv/bin/activate
    python object_swap_pipeline.py --video input.mp4 --prompt "a red apple" --output output_dir/
"""
import argparse
import json
import os
import subprocess

import cv2
import numpy as np
import torch

# Cosmos Transfer 2.5 checkout on the sim host (CosmosTransferStack user data) and the
# interpreter of its own virtualenv, which has the Cosmos dependencies.
COSMOS_DIR = "/home/ubuntu/cosmos-transfer2.5"
COSMOS_PYTHON = "/home/ubuntu/cosmos-transfer2.5/.venv/bin/python"
COSMOS_GENERATE = "/home/ubuntu/cosmos-transfer2.5/cosmos_transfer2/inference/generate_video.py"


def extract_frames(video_path, output_dir, fps=24):
    """Extract frames from video at target FPS."""
    frames_dir = os.path.join(output_dir, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    
    cap = cv2.VideoCapture(video_path)
    src_fps = cap.get(cv2.CAP_PROP_FPS)
    frame_interval = max(1, round(src_fps / fps))
    
    idx = 0
    saved = 0
    while True:
        ret, frame = cap.read()
        if not ret:
            break
        if idx % frame_interval == 0:
            cv2.imwrite(os.path.join(frames_dir, f"{saved:05d}.jpg"), frame)
            saved += 1
        idx += 1
    
    cap.release()
    print(f"Extracted {saved} frames at {fps}fps to {frames_dir}")
    return frames_dir, saved


def generate_segmentation_masks(frames_dir, output_dir, num_frames, point=None):
    """Use SAM 2 to track and segment the object across all frames."""
    seg_dir = os.path.join(output_dir, "seg")
    os.makedirs(seg_dir, exist_ok=True)
    
    # Load SAM 2 video predictor
    sam2_dir = "/home/ubuntu/sam2_repo"
    # Must import from inside sam2 dir to avoid package shadowing
    original_cwd = os.getcwd()
    os.chdir(sam2_dir)
    from sam2.sam2_video_predictor import SAM2VideoPredictor
    predictor = SAM2VideoPredictor.from_pretrained("facebook/sam2.1-hiera-large")
    os.chdir(original_cwd)
    
    # Initialize video state
    with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
        state = predictor.init_state(video_path=frames_dir)
        
        # Use provided point or default to center
        first_frame = cv2.imread(os.path.join(frames_dir, "00000.jpg"))
        h, w = first_frame.shape[:2]
        
        if point:
            center_x, center_y = point
        else:
            center_x, center_y = w // 2, h // 2
        
        print(f"SAM 2 point prompt: ({center_x}, {center_y})")
        points = np.array([[center_x, center_y]], dtype=np.float32)
        labels = np.array([1], dtype=np.int32)  # 1 = foreground
        
        _, obj_ids, mask_logits = predictor.add_new_points_or_box(
            inference_state=state,
            frame_idx=0,
            obj_id=1,
            points=points,
            labels=labels,
        )
        
        # Propagate through all frames
        for frame_idx, obj_ids, mask_logits in predictor.propagate_in_video(state):
            mask = (mask_logits[0] > 0.0).cpu().numpy().squeeze().astype(np.uint8) * 255
            cv2.imwrite(os.path.join(seg_dir, f"{frame_idx:05d}.png"), mask)
    
    print(f"Generated {num_frames} segmentation masks to {seg_dir}")
    return seg_dir


def generate_edge_maps(frames_dir, output_dir, num_frames):
    """Generate Canny edge maps from source frames."""
    edge_dir = os.path.join(output_dir, "edge")
    os.makedirs(edge_dir, exist_ok=True)
    
    for i in range(num_frames):
        frame = cv2.imread(os.path.join(frames_dir, f"{i:05d}.jpg"))
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 50, 150)
        cv2.imwrite(os.path.join(edge_dir, f"{i:05d}.png"), edges)
    
    print(f"Generated {num_frames} edge maps to {edge_dir}")
    return edge_dir


def create_inference_spec(output_dir, prompt, num_frames):
    """Create the Cosmos Transfer inference JSON spec."""
    spec = {
        "input_video": os.path.join(output_dir, "frames"),
        "seg_video": os.path.join(output_dir, "seg"),
        "edge_video": os.path.join(output_dir, "edge"),
        "text_prompt": prompt,
        "num_frames": num_frames,
        "seg_weight": 0.9,
        "edge_weight": 0.2,
        "num_inference_steps": 50,
        "guidance_scale": 7.5,
        "seed": 42,
    }
    
    spec_path = os.path.join(output_dir, "object_swap_spec.json")
    with open(spec_path, "w") as f:
        json.dump(spec, f, indent=2)
    
    # Also write prompt to text file
    prompt_path = os.path.join(output_dir, "text_prompt.txt")
    with open(prompt_path, "w") as f:
        f.write(prompt)
    
    print(f"Inference spec written to {spec_path}")
    return spec_path


def run_cosmos_inference(spec_path, output_dir):
    """Run Cosmos Transfer 2.5 inference with the interpreter of its own virtualenv."""
    cosmos_dir = COSMOS_DIR
    output_video = os.path.join(output_dir, "output.mp4")

    print(f"Running Cosmos Transfer inference...")
    print(f"Command: {COSMOS_PYTHON} {COSMOS_GENERATE} --spec {spec_path} --output {output_video}")
    print("(This may take several minutes on a single GPU)")

    result = subprocess.run(  # nosec B603 - fixed interpreter and script paths; spec and output paths are built by this script
        [COSMOS_PYTHON, COSMOS_GENERATE, "--spec", spec_path, "--output", output_video],
        capture_output=True, text=True, cwd=cosmos_dir)
    if result.returncode == 0:
        print(f"Output video saved to {output_video}")
    else:
        print(f"Inference failed: {result.stderr}")
        # Save spec for manual run
        print(f"\nTo run manually:\n  cd {cosmos_dir}")
        print(f"  source .venv/bin/activate")
        print(f"  python cosmos_transfer2/inference/generate_video.py --spec {spec_path} --output {output_video}")
    
    return output_video


def main():
    parser = argparse.ArgumentParser(description="Object Swap Pipeline for Cosmos Transfer 2.5")
    parser.add_argument("--video", required=True, help="Input video path")
    parser.add_argument("--prompt", required=True, help="Text prompt describing the replacement object")
    parser.add_argument("--output", default="./object_swap_output", help="Output directory")
    parser.add_argument("--fps", type=int, default=24, help="Target FPS for frame extraction")
    parser.add_argument("--point", type=str, default=None, help="X,Y coordinates of target object (e.g. '320,240')")
    parser.add_argument("--skip-inference", action="store_true", help="Only preprocess, skip Cosmos inference")
    args = parser.parse_args()
    
    os.makedirs(args.output, exist_ok=True)
    
    # Step 1: Extract frames
    print("\n=== Step 1: Extracting frames ===")
    frames_dir, num_frames = extract_frames(args.video, args.output, args.fps)
    
    # Step 2: Generate segmentation masks with SAM 2
    print("\n=== Step 2: Generating segmentation masks (SAM 2) ===")
    point = None
    if args.point:
        x, y = args.point.split(",")
        point = (int(x), int(y))
        print(f"Using click point: {point}")
    seg_dir = generate_segmentation_masks(frames_dir, args.output, num_frames, point=point)
    
    # Step 3: Generate edge maps
    print("\n=== Step 3: Generating edge maps ===")
    edge_dir = generate_edge_maps(frames_dir, args.output, num_frames)
    
    # Step 4: Create inference spec
    print("\n=== Step 4: Creating inference specification ===")
    spec_path = create_inference_spec(args.output, args.prompt, num_frames)
    
    # Step 5: Run Cosmos Transfer
    if not args.skip_inference:
        print("\n=== Step 5: Running Cosmos Transfer 2.5 inference ===")
        run_cosmos_inference(spec_path, args.output)
    else:
        print("\n=== Skipping inference (--skip-inference flag set) ===")
        print(f"Preprocessing complete. Run inference manually with the spec at: {spec_path}")
    
    print(f"\n=== Pipeline complete ===")
    print(f"Output directory: {args.output}")
    print(f"  frames/  - {num_frames} source frames")
    print(f"  seg/     - {num_frames} segmentation masks")
    print(f"  edge/    - {num_frames} edge maps")
    print(f"  object_swap_spec.json - inference configuration")


if __name__ == "__main__":
    main()
