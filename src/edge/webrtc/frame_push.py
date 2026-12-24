#!/usr/bin/env python3
"""
Frame Push Client — Robot (Orin Nano)

Captures frames from the ROS 2 camera and POSTs them as JPEG
to the Cosmos 3 frame server. Simple HTTP push — no WebRTC/NAT issues.

Usage:
    python3 frame_push.py --url https://<your-frame-server>/frame [--fps 10]

The URL is required and must use HTTPS (camera frames cross the network).
Plain HTTP is accepted only for a loopback address, for local development.

Prerequisites:
    pip install numpy opencv-python requests
    ROS 2 camera publishing /camera/color/image_raw
"""

import argparse
import ipaddress
import sys
import threading
import time
from urllib.parse import urlparse

import numpy as np
import cv2
import requests

# --- Configuration ---
WIDTH = 640
HEIGHT = 480
DEFAULT_FPS = 10

# --- ROS 2 Camera ---
latest_frame = None
frame_lock = threading.Lock()


def ros_camera_thread():
    """Subscribe to ROS 2 camera topic."""
    global latest_frame
    import rclpy
    from rclpy.node import Node
    from sensor_msgs.msg import Image

    rclpy.init()

    class CameraSub(Node):
        def __init__(self):
            super().__init__('frame_push_camera')
            self.sub = self.create_subscription(
                Image, '/camera/color/image_raw', self.on_image, 1)
            self.count = 0

        def on_image(self, msg):
            global latest_frame
            self.count += 1
            if self.count % 2 != 0:
                return
            frame = np.frombuffer(msg.data, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
            with frame_lock:
                latest_frame = frame.copy()

    node = CameraSub()
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        rclpy.shutdown()


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_url(url):
    """Return url if it is HTTPS (or HTTP to loopback); raise ValueError otherwise."""
    u = urlparse(url)
    if not u.hostname:
        raise ValueError(f"not a valid URL: {url!r}")
    if u.scheme == "https":
        return url
    if u.scheme == "http" and _is_loopback(u.hostname):
        return url
    raise ValueError(
        f"refusing to send camera frames to {url!r}: use https:// "
        "(plain http:// is allowed only for localhost)")


def main():
    parser = argparse.ArgumentParser(description='Push camera frames to Cosmos 3')
    parser.add_argument('--url', required=True,
                        help='Frame server URL, https:// (http:// only for localhost)')
    parser.add_argument('--fps', type=int, default=DEFAULT_FPS, help='Target FPS')
    args = parser.parse_args()
    try:
        validate_url(args.url)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr, flush=True)
        sys.exit(2)

    print(f"Frame Push Client", flush=True)
    print(f"  Target: {args.url}", flush=True)
    print(f"  FPS: {args.fps}", flush=True)

    # Start camera thread
    cam_thread = threading.Thread(target=ros_camera_thread, daemon=True)
    cam_thread.start()
    print("Camera thread started, waiting for frames...", flush=True)

    # Wait for first frame
    for _ in range(30):
        with frame_lock:
            if latest_frame is not None:
                break
        time.sleep(1)

    print("Camera ready. Pushing frames...", flush=True)

    interval = 1.0 / args.fps
    session = requests.Session()
    consecutive_errors = 0
    frames_sent = 0

    while True:
        start = time.time()

        with frame_lock:
            frame = latest_frame

        if frame is not None:
            # Encode as JPEG
            _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            jpeg_bytes = jpeg.tobytes()

            try:
                resp = session.post(
                    args.url,
                    data=jpeg_bytes,
                    headers={
                        'Content-Type': 'image/jpeg',
                        'X-Frame-Width': str(WIDTH),
                        'X-Frame-Height': str(HEIGHT),
                    },
                    timeout=2,
                )
                if resp.status_code == 200:
                    consecutive_errors = 0
                    frames_sent += 1
                    if frames_sent == 1:
                        print(f"First frame sent! ({len(jpeg_bytes)} bytes)", flush=True)
                    elif frames_sent % 100 == 0:
                        print(f"Frames sent: {frames_sent}", flush=True)
                else:
                    consecutive_errors += 1
                    if consecutive_errors <= 3:
                        print(f"Server returned {resp.status_code}", flush=True)
            except requests.exceptions.RequestException as e:
                consecutive_errors += 1
                if consecutive_errors <= 3 or consecutive_errors % 30 == 0:
                    print(f"Push error ({consecutive_errors}): {e}", flush=True)
                if consecutive_errors > 10:
                    time.sleep(2)  # Back off on persistent errors

        # Maintain target FPS
        elapsed = time.time() - start
        sleep_time = interval - elapsed
        if sleep_time > 0:
            time.sleep(sleep_time)


if __name__ == '__main__':
    main()
