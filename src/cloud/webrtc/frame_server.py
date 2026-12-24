#!/usr/bin/env python3
"""
Frame Receiver Server — Cosmos 3 Instance

Accepts JPEG frames via HTTP POST from the robot and serves them
to the agent/detection pipeline via GET endpoints.

Replaces the WebRTC viewer approach (which has NAT traversal issues).

Usage:
    python3 frame_server.py

Endpoints:
    POST /frame          — Robot pushes JPEG frame here
    GET  /frame          — Returns latest JPEG frame
    GET  /frame/base64   — Returns latest frame as JSON with base64 JPEG
    GET  /health         — Health check
"""

import time
import threading

from aiohttp import web

# --- Configuration ---
FRAME_SERVER_PORT = 8001

# --- Global State ---
latest_frame_jpeg = None
latest_frame_time = 0
frame_lock = threading.Lock()
frame_width = 640
frame_height = 480


# --- HTTP Handlers ---

async def handle_post_frame(request):
    """Receive a JPEG frame from the robot."""
    global latest_frame_jpeg, latest_frame_time, frame_width, frame_height

    body = await request.read()
    if not body:
        return web.Response(status=400, text="Empty body")

    with frame_lock:
        latest_frame_jpeg = body
        latest_frame_time = time.time()
        # Read dimensions from headers if provided
        w = request.headers.get('X-Frame-Width')
        h = request.headers.get('X-Frame-Height')
        if w and h:
            frame_width = int(w)
            frame_height = int(h)

    return web.Response(status=200, text="OK")


async def handle_get_frame(request):
    """Serve the latest frame as JPEG."""
    with frame_lock:
        jpeg = latest_frame_jpeg
        ts = latest_frame_time

    if jpeg is None:
        return web.Response(status=503, text="No frame available")

    age = time.time() - ts
    return web.Response(
        body=jpeg,
        content_type='image/jpeg',
        headers={
            'X-Frame-Age-Ms': str(int(age * 1000)),
            'X-Frame-Timestamp': str(ts),
            'Access-Control-Allow-Origin': '*',
        }
    )


async def handle_frame_base64(request):
    """Serve the latest frame as base64-encoded JPEG."""
    import base64
    import json

    with frame_lock:
        jpeg = latest_frame_jpeg
        ts = latest_frame_time
        w = frame_width
        h = frame_height

    if jpeg is None:
        return web.json_response({"error": "No frame available"}, status=503)

    age = time.time() - ts
    b64 = base64.b64encode(jpeg).decode()
    return web.json_response({
        "image": b64,
        "width": w,
        "height": h,
        "timestamp": ts,
        "age_ms": int(age * 1000),
    })


async def handle_health(request):
    """Health check endpoint."""
    with frame_lock:
        has_frame = latest_frame_jpeg is not None
        age = time.time() - latest_frame_time if has_frame else -1

    return web.json_response({
        "status": "healthy" if has_frame and age < 5 else "no_frames",
        "has_frame": has_frame,
        "frame_age_ms": int(age * 1000) if has_frame else None,
    })


async def main():
    """Start the frame server."""
    print("=" * 60)
    print("Frame Receiver Server (HTTP POST push)")
    print(f"  Port: {FRAME_SERVER_PORT}")
    print("=" * 60)

    app = web.Application(client_max_size=10 * 1024 * 1024)  # 10MB max
    app.router.add_post('/frame', handle_post_frame)
    app.router.add_get('/frame', handle_get_frame)
    app.router.add_get('/frame/base64', handle_frame_base64)
    app.router.add_get('/health', handle_health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', FRAME_SERVER_PORT)  # nosec B104 - SG allows 8001 only from the frame ALB and the VPC
    await site.start()
    print(f"Frame server running on port {FRAME_SERVER_PORT}", flush=True)
    print(f"  POST /frame        ← Robot pushes JPEG here", flush=True)
    print(f"  GET  /frame        → JPEG image", flush=True)
    print(f"  GET  /frame/base64 → JSON with base64 JPEG", flush=True)
    print(f"  GET  /health       → Health check", flush=True)
    print("Waiting for frames from robot...", flush=True)

    # Keep running
    import asyncio
    await asyncio.Event().wait()


if __name__ == '__main__':
    import asyncio
    asyncio.run(main())
