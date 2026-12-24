#!/usr/bin/env python3
"""
Generate full scene segmentation for Cosmos Transfer 2.5.
Uses SAM 2 automatic mask generator to produce a colored segmentation map
where each object gets a unique color.

Usage:
    cd /tmp
    python3 ~/generate_full_seg.py --frames-dir ~/block_swap/frames --output-dir ~/block_swap/full_seg
"""
import argparse
import os
import cv2
import numpy as np
import torch

def generate_full_segmentation(frames_dir, output_dir, num_frames=None):
    """Generate full scene segmentation using SAM 2 automatic mask generator."""
    os.makedirs(output_dir, exist_ok=True)

    # Import SAM 2 from the renamed repo directory
    original_cwd = os.getcwd()
    os.chdir("/home/ubuntu/sam2_repo")
    from sam2.sam2_image_predictor import SAM2ImagePredictor
    from sam2.automatic_mask_generator import SAM2AutomaticMaskGenerator
    os.chdir(original_cwd)

    # Build SAM 2 image model for auto segmentation
    predictor = SAM2ImagePredictor.from_pretrained("facebook/sam2.1-hiera-large")
    mask_generator = SAM2AutomaticMaskGenerator(
        model=predictor.model,
        points_per_side=32,
        pred_iou_thresh=0.7,
        stability_score_thresh=0.85,
    )

    # Get frame list
    frame_files = sorted([f for f in os.listdir(frames_dir) if f.endswith(('.jpg', '.png'))])
    if num_frames:
        frame_files = frame_files[:num_frames]

    print(f"Generating full segmentation for {len(frame_files)} frames...")

    # Use fixed colors for consistency across frames
    np.random.seed(42)
    color_palette = np.random.randint(50, 255, size=(256, 3), dtype=np.uint8)

    for i, fname in enumerate(frame_files):
        frame = cv2.imread(os.path.join(frames_dir, fname))
        frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

        with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
            masks = mask_generator.generate(frame_rgb)

        # Sort masks by area (largest first = background)
        masks = sorted(masks, key=lambda x: x['area'], reverse=True)

        # Create colored segmentation map
        seg_map = np.zeros_like(frame)
        for idx, mask_data in enumerate(masks):
            mask = mask_data['segmentation']
            color = color_palette[idx % 256]
            seg_map[mask] = color.tolist()

        cv2.imwrite(os.path.join(output_dir, f"{i:05d}.png"), seg_map)

        if (i + 1) % 10 == 0:
            print(f"  Processed {i+1}/{len(frame_files)} frames")

    print(f"Full segmentation saved to {output_dir}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--frames-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--num-frames", type=int, default=None)
    args = parser.parse_args()

    generate_full_segmentation(args.frames_dir, args.output_dir, args.num_frames)
