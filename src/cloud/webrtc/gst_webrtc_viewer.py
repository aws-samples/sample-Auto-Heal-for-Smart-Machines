#!/usr/bin/env python3
"""
GStreamer WebRTC Viewer + Frame Server — Cosmos 3 Instance

Connects as a WebRTC viewer via KVS signaling, receives video
through GStreamer webrtcbin, and serves frames via HTTP on port 8001.

Usage:
    python3 gst_webrtc_viewer.py

Prerequisites:
    sudo apt-get install -y gstreamer1.0-nice gstreamer1.0-plugins-bad \
        gir1.2-gst-plugins-bad-1.0 gir1.2-nice-0.1 python3-gst-1.0
    pip install boto3 websockets aiohttp numpy opencv-python-headless
"""

import asyncio
import os
import json
import base64
import ssl
import time
import threading
from urllib.parse import quote

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstWebRTC', '1.0')
gi.require_version('GstSdp', '1.0')
gi.require_version('GstApp', '1.0')
from gi.repository import Gst, GstWebRTC, GstSdp, GstApp, GLib

import boto3
import websockets
import numpy as np
import cv2
from aiohttp import web

# --- Configuration ---
CHANNEL_NAME = "auto-heal-rover-webrtc"


def _resolve_region():
    """Resolve region from env, falling back to the instance's own region via
    IMDS — never hardcoded, so the viewer runs in any region's backend. If both
    env and IMDS fail there is NO hardcoded region default (a literal like
    "us-east-2" would silently run the viewer against the wrong region); raise
    instead so the service fails loudly and is retried once metadata is reachable.
    botocore's IMDS client handles the IMDSv2 token exchange."""
    import os as _os
    from botocore.utils import InstanceMetadataRegionFetcher
    r = _os.environ.get("AWS_DEFAULT_REGION") or _os.environ.get("AWS_REGION")
    if r:
        return r
    r = InstanceMetadataRegionFetcher(timeout=2, num_attempts=3).retrieve_region()
    if not r:
        raise RuntimeError("no AWS region: set AWS_REGION or run on EC2 with IMDS reachable")
    return r


REGION = _resolve_region()
# TURN/STUN URLs — resolved from SSM at startup (see resolve_turn_config)
TURN_URL = None
STUN_URL = None
# TURN credential comes from Secrets Manager (auto-heal/turn-credentials, created by
# WebrtcStack) — never a literal in source. Override the name with TURN_SECRET_NAME.
TURN_SECRET_NAME = os.environ.get("TURN_SECRET_NAME", "auto-heal/turn-credentials")
FRAME_SERVER_PORT = 8001


def resolve_turn_config():
    """Read coturn IP from SSM Parameter Store and set TURN/STUN URLs.

    There is deliberately NO hardcoded fallback: a stale literal (previously a
    us-east-2 coturn IP) is exactly what turned a transient SSM/DNS outage into a
    WRONG-REGION failure — the viewer pointed ICE at a coturn in another region.
    If SSM can't be reached we RAISE so the service fails loudly and systemd
    restarts it; once SSM/DNS is reachable the correct, region-local coturn IP is
    resolved. Fail loud over silently talking to the wrong relay.
    """
    global TURN_URL, STUN_URL
    ssm = boto3.client('ssm', region_name=REGION)
    resp = ssm.get_parameter(Name='/auto-heal/coturn/public-ip')
    coturn_ip = resp['Parameter']['Value']
    cred = json.loads(boto3.client('secretsmanager', region_name=REGION)
                      .get_secret_value(SecretId=TURN_SECRET_NAME)['SecretString'])
    TURN_URL = f"turn://{cred['username']}:{cred['password']}@{coturn_ip}:3478"
    STUN_URL = f"stun://{coturn_ip}:3478"
    print(f"Resolved from SSM: TURN=turn://{cred['username']}:***@{coturn_ip}:3478", flush=True)

# --- Global State ---
latest_frame_jpeg = None
latest_frame_time = 0
frame_lock = threading.Lock()
frame_count = 0

pipe = None
webrtc = None
ws_conn = None
loop = None

# --- Local ICE candidate buffering (fixes the gather-before-signaling race) ---
# set-local-description starts ICE gathering BEFORE the signaling WebSocket for
# this attempt is open. Against an in-region coturn, host/srflx/relay gathering
# completes in milliseconds — faster than the TLS handshake to KVS — so sending
# candidates straight to ws_conn dropped them all (ws_conn was None or the
# PREVIOUS attempt's closed socket; the send error was swallowed). The master then
# never learned this viewer's addresses, never created a TURN permission for them,
# and ICE went CHECKING -> FAILED until a lucky timing let a late candidate through.
# Candidates are now buffered until the offer has been sent on the current
# socket, then flushed in order and sent live thereafter.
_cand_lock = threading.Lock()
_cand_pending = []     # (mlineindex, candidate) gathered before the offer was sent
_cand_ready = False    # True once the offer for the current attempt is sent


def _send_candidate_msg(ws, mlineindex, candidate):
    msg = {
        'action': 'ICE_CANDIDATE',
        'recipientClientId': 'master',
        'messagePayload': base64.b64encode(json.dumps({
            'candidate': candidate,
            'sdpMid': str(mlineindex),
            'sdpMLineIndex': mlineindex,
        }).encode()).decode()
    }
    return ws.send(json.dumps(msg))


def get_signaling_info():
    """Get KVS signaling channel ARN and WSS endpoint."""
    kvs = boto3.client('kinesisvideo', region_name=REGION)
    resp = kvs.describe_signaling_channel(ChannelName=CHANNEL_NAME)
    channel_arn = resp['ChannelInfo']['ChannelARN']

    resp = kvs.get_signaling_channel_endpoint(
        ChannelARN=channel_arn,
        SingleMasterChannelEndpointConfiguration={'Protocols': ['WSS'], 'Role': 'VIEWER'})
    wss_endpoint = resp['ResourceEndpointList'][0]['ResourceEndpoint']

    return channel_arn, wss_endpoint


def get_signed_url(channel_arn, wss_endpoint):
    """Generate SigV4 signed WebSocket URL."""
    from botocore.auth import SigV4QueryAuth
    from botocore.awsrequest import AWSRequest
    session = boto3.Session()
    creds = session.get_credentials().get_frozen_credentials()
    url = f"{wss_endpoint}?X-Amz-ChannelARN={quote(channel_arn, safe='')}&X-Amz-ClientId={quote('cosmos3-viewer', safe='')}"
    request = AWSRequest(method='GET', url=url)
    SigV4QueryAuth(creds, 'kinesisvideo', REGION).add_auth(request)
    return request.url


def on_new_sample(sink):
    """Called when a new video frame arrives from webrtcbin."""
    global latest_frame_jpeg, latest_frame_time, frame_count

    sample = sink.emit('pull-sample')
    if sample is None:
        return Gst.FlowReturn.OK

    buf = sample.get_buffer()
    caps = sample.get_caps()
    struct = caps.get_structure(0)
    width = struct.get_int('width').value
    height = struct.get_int('height').value

    success, mapinfo = buf.map(Gst.MapFlags.READ)
    if not success:
        return Gst.FlowReturn.OK

    # Convert to numpy BGR (from RGB)
    frame = np.frombuffer(mapinfo.data, dtype=np.uint8).reshape(height, width, 3)
    frame_bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
    buf.unmap(mapinfo)

    # Encode as JPEG
    _, jpeg = cv2.imencode('.jpg', frame_bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])

    with frame_lock:
        latest_frame_jpeg = jpeg.tobytes()
        latest_frame_time = time.time()

    frame_count += 1
    if frame_count == 1:
        print(f"First frame received! {width}x{height}", flush=True)
    elif frame_count % 150 == 0:
        print(f"Frames: {frame_count}", flush=True)

    return Gst.FlowReturn.OK


def on_pad_added(webrtc, pad):
    """Handle new pad from webrtcbin (incoming video)."""
    if pad.direction != Gst.PadDirection.SRC:
        return

    print(f"New pad: {pad.get_name()}", flush=True)

    # Create decoding pipeline: depay → decode → convert → appsink
    decodebin = Gst.parse_bin_from_description(
        "rtpvp8depay ! vp8dec ! videoconvert ! "
        "video/x-raw,format=RGB ! "
        "appsink name=sink emit-signals=true sync=false",
        True)

    pipe.add(decodebin)
    decodebin.sync_state_with_parent()

    # Connect appsink signal
    sink = decodebin.get_by_name('sink')
    sink.connect('new-sample', on_new_sample)

    # Link webrtcbin pad to our decode bin
    sinkpad = decodebin.get_static_pad('sink')
    pad.link(sinkpad)
    print("Video pipeline linked!", flush=True)


def on_ice_candidate(webrtc, mlineindex, candidate):
    """Send ICE candidate to master via signaling (buffered until the offer is out)."""
    if not candidate:
        return
    with _cand_lock:
        if not _cand_ready or ws_conn is None:
            _cand_pending.append((mlineindex, candidate))
            return
        ws = ws_conn
    asyncio.run_coroutine_threadsafe(_send_candidate_msg(ws, mlineindex, candidate), loop)


def on_ice_connection_state(webrtc, pspec):
    """Log ICE connection state."""
    state = webrtc.get_property('ice-connection-state')
    print(f"ICE: {state}", flush=True)


async def run_viewer():
    """Connect as WebRTC viewer via KVS signaling."""
    global pipe, webrtc, ws_conn, loop, _cand_ready
    loop = asyncio.get_event_loop()

    channel_arn, wss_endpoint = get_signaling_info()
    print(f"Channel: {channel_arn}", flush=True)

    while True:
        pipe = None
        webrtc = None
        # New attempt: forget the previous socket and arm candidate buffering
        # BEFORE gathering starts (set-local-description below).
        with _cand_lock:
            ws_conn = None
            _cand_ready = False
            _cand_pending.clear()
        try:
            signed_url = get_signed_url(channel_arn, wss_endpoint)
            print("Connecting to signaling...", flush=True)

            # Reset frame state for this connection attempt
            with frame_lock:
                global latest_frame_jpeg, latest_frame_time
                latest_frame_jpeg = None
                latest_frame_time = 0

            # Create pipeline with webrtcbin
            pipe = Gst.Pipeline.new('viewer')
            webrtc_elem = Gst.ElementFactory.make('webrtcbin', 'webrtc')
            webrtc_elem.set_property('bundle-policy', GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
            # Set TURN and STUN servers (resolved from SSM)
            webrtc_elem.set_property('turn-server', TURN_URL)
            webrtc_elem.set_property('stun-server', STUN_URL)
            pipe.add(webrtc_elem)
            webrtc = webrtc_elem

            # Connect signals
            webrtc.connect('pad-added', on_pad_added)
            webrtc.connect('on-ice-candidate', on_ice_candidate)
            webrtc.connect('notify::ice-connection-state', on_ice_connection_state)

            # Add recvonly transceiver
            caps = Gst.caps_from_string("application/x-rtp,media=video,clock-rate=90000,encoding-name=VP8,payload=96")
            direction = GstWebRTC.WebRTCRTPTransceiverDirection.RECVONLY
            webrtc.emit('add-transceiver', direction, caps)

            pipe.set_state(Gst.State.PLAYING)

            # Create offer
            promise = Gst.Promise.new()
            webrtc.emit('create-offer', None, promise)
            promise.wait()
            reply = promise.get_reply()
            offer = reply.get_value('offer')
            webrtc.emit('set-local-description', offer, None)
            offer_sdp = offer.sdp.as_text()

            async with websockets.connect(signed_url, ssl=ssl.create_default_context()) as ws:
                print("Signaling connected, sending offer...", flush=True)

                await ws.send(json.dumps({
                    'action': 'SDP_OFFER',
                    'messagePayload': base64.b64encode(json.dumps({
                        'sdp': offer_sdp,
                        'type': 'offer',
                    }).encode()).decode()
                }))

                # Offer is out on THIS socket: flush candidates gathered meanwhile,
                # then let on_ice_candidate send live.
                with _cand_lock:
                    ws_conn = ws
                    _cand_ready = True
                    pending = list(_cand_pending)
                    _cand_pending.clear()
                for mline, cand in pending:
                    await _send_candidate_msg(ws, mline, cand)
                print(f"Sent {len(pending)} buffered ICE candidate(s)", flush=True)

                # Frame watchdog: close connection if no frames arrive/stall.
                # Shorter grace (12s) than before (45s): ICE gather+check against coturn
                # completes well within ~10s, so a 45s grace just meant a long black screen
                # after a restart before the viewer re-offered. 12s recovers fast while
                # still tolerating a slow initial connection.
                async def frame_watchdog():
                    """Monitor frame freshness — force reconnect if stream dies or never starts."""
                    await asyncio.sleep(12)  # grace for initial connection + ICE (was 45)
                    while True:
                        await asyncio.sleep(2)
                        with frame_lock:
                            has_frame = latest_frame_jpeg is not None
                            age = time.time() - latest_frame_time if has_frame else 999
                        # Case 1: Had frames but they stopped (master died / restarted)
                        if has_frame and age > 8.0:
                            print(f"Watchdog: frames stale ({age:.0f}s) — forcing reconnect!", flush=True)
                            await ws.close()
                            return
                        # Case 2: Never received any frames (master wasn't ready when we offered)
                        if not has_frame:
                            print(f"Watchdog: no frames ever received — forcing reconnect!", flush=True)
                            await ws.close()
                            return

                watchdog_task = asyncio.ensure_future(frame_watchdog())

                try:
                    async for message in ws:
                        if not message or not message.strip():
                            continue
                        msg = json.loads(message)
                        msg_type = msg.get('messageType')

                        if msg_type == 'SDP_ANSWER':
                            answer_data = json.loads(base64.b64decode(msg['messagePayload']))
                            _, sdpmsg = GstSdp.SDPMessage.new()
                            GstSdp.sdp_message_parse_buffer(
                                bytes(answer_data['sdp'], 'utf-8'), sdpmsg)
                            answer = GstWebRTC.WebRTCSessionDescription.new(
                                GstWebRTC.WebRTCSDPType.ANSWER, sdpmsg)
                            webrtc.emit('set-remote-description', answer, None)
                            print("WebRTC connected!", flush=True)

                        elif msg_type == 'ICE_CANDIDATE':
                            cand_data = json.loads(base64.b64decode(msg['messagePayload']))
                            candidate = cand_data.get('candidate', '')
                            sdp_mline_index = cand_data.get('sdpMLineIndex', 0)
                            if candidate:
                                webrtc.emit('add-ice-candidate', sdp_mline_index, candidate)
                finally:
                    watchdog_task.cancel()

        except Exception as e:
            print(f"Viewer error: {e}. Reconnecting in 2s...", flush=True)
            await asyncio.sleep(2)
        finally:
            # ALWAYS tear down this iteration's pipeline — not only on exception.
            # FD-LEAK FIX: the watchdog closes the websocket cleanly, so the normal
            # path exits the `async with` with NO exception and previously skipped the
            # teardown, leaking the webrtcbin's ICE/UDP sockets + GLib poll pipes on
            # every reconnect until the process hit its 1024 fd soft limit and crashed
            # ("[Errno 24] Too many open files" / "Creating pipes for GWakeup"). Setting
            # the pipeline to NULL and dropping the refs here releases those fds every
            # iteration regardless of how it ended.
            if pipe is not None:
                pipe.set_state(Gst.State.NULL)
            pipe = None
            webrtc = None


# --- HTTP Frame Server ---

async def handle_frame(request):
    with frame_lock:
        jpeg = latest_frame_jpeg
        ts = latest_frame_time
    if jpeg is None:
        return web.Response(status=503, text='No frame available')
    age = time.time() - ts
    return web.Response(body=jpeg, content_type='image/jpeg', headers={
        'X-Frame-Age-Ms': str(int(age * 1000)),
        'Access-Control-Allow-Origin': '*'})


async def handle_frame_base64(request):
    with frame_lock:
        jpeg = latest_frame_jpeg
        ts = latest_frame_time
    if jpeg is None:
        return web.json_response({'error': 'No frame available'}, status=503)
    age = time.time() - ts
    b64 = base64.b64encode(jpeg).decode()
    return web.json_response({
        'image': b64, 'width': 640, 'height': 480,
        'timestamp': ts, 'age_ms': int(age * 1000)})


async def handle_health(request):
    with frame_lock:
        has_frame = latest_frame_jpeg is not None
        age = time.time() - latest_frame_time if has_frame else -1
    return web.json_response({
        'status': 'healthy' if has_frame and age < 5 else 'no_frames',
        'has_frame': has_frame,
        'frame_age_ms': int(age * 1000) if has_frame else None})


async def start_frame_server():
    """Start the HTTP frame server."""
    app = web.Application()
    app.router.add_get('/frame', handle_frame)
    app.router.add_get('/frame/base64', handle_frame_base64)
    app.router.add_get('/health', handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', FRAME_SERVER_PORT)  # nosec B104 - SG allows 8001 only from the frame ALB and the VPC
    await site.start()
    print(f"Frame server on port {FRAME_SERVER_PORT}", flush=True)


def glib_thread():
    """Run GLib main loop in a separate thread for GStreamer."""
    glib_loop = GLib.MainLoop()
    glib_loop.run()


async def main():
    print("=" * 50, flush=True)
    print("GStreamer WebRTC Viewer + Frame Server", flush=True)
    print("=" * 50, flush=True)

    Gst.init(None)

    # Resolve TURN/STUN config from SSM
    resolve_turn_config()

    # Start GLib main loop thread (needed for GStreamer signals)
    glib_t = threading.Thread(target=glib_thread, daemon=True)
    glib_t.start()

    # Start frame server
    await start_frame_server()

    # Run viewer (reconnects on failure)
    await run_viewer()


if __name__ == '__main__':
    asyncio.run(main())
