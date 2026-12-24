#!/usr/bin/env python3
"""
WebRTC Master — Robot (Orin Nano)

Streams the robot's camera via KVS WebRTC Signaling Channel.
Replaces the GStreamer kvssink pipeline with a Python WebRTC master
that uses aiortc for peer connections.

Usage:
    python3 webrtc_master.py

Prerequisites:
    pip install aiortc aiohttp boto3 numpy opencv-python
    ROS 2 camera publishing /camera/color/image_raw
"""

import asyncio
import json
import os
import time
import threading
import ssl
import hashlib
import hmac
import base64
from datetime import datetime, timezone
from urllib.parse import urlencode, quote

import boto3
import numpy as np
import cv2
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiortc.contrib.media import MediaBlackhole
from av import VideoFrame
import aiohttp
import websockets

# --- Configuration ---
CHANNEL_NAME = "auto-heal-rover-webrtc"
REGION = "us-east-2"
WIDTH = 640
HEIGHT = 480
FPS = 15

# ICE candidates to advertise: comma-separated address prefixes of the robot's own
# interfaces, e.g. ICE_CANDIDATE_ADDRESSES="192.168.1.,203.0.113.10". Docker bridge
# (172.17.*) and IPv6 candidates are always dropped: they confuse ICE on this robot.
ICE_CANDIDATE_ADDRESSES = [
    a.strip() for a in os.environ.get("ICE_CANDIDATE_ADDRESSES", "").split(",") if a.strip()
]


def filter_sdp_candidates(sdp, allowed=ICE_CANDIDATE_ADDRESSES):
    """Drop Docker (172.17.*) and IPv6 candidates and, when `allowed` is set, every
    candidate that does not contain one of the allowed address prefixes. Non-candidate
    lines are kept."""
    kept = []
    for line in sdp.split('\r\n'):
        if line.startswith('a=candidate:'):
            fields = line.split()
            address = fields[4] if len(fields) > 4 else ''
            if '172.17.' in line or ':' in address:
                continue
            if allowed and not any(a in line for a in allowed):
                continue
        kept.append(line)
    return '\r\n'.join(kept)

# IoT credential provider settings (from kvs_stream.sh args or greengrass config)
import sys
import yaml
import requests as http_requests

def get_iot_credentials():
    """Get temporary AWS credentials from IoT Credential Provider."""
    try:
        with open('/etc/greengrass/config.yaml', 'r') as f:
            cfg = yaml.safe_load(f)
        
        system = cfg.get('system', {})
        services = cfg.get('services', {})
        nucleus = (
            services.get('aws.greengrass.NucleusLite', {}).get('configuration', {})
            or services.get('aws.greengrass.Nucleus', {}).get('configuration', {})
        )
        
        iot_cred_endpoint = nucleus.get('iotCredEndpoint', '')
        role_alias = nucleus.get('iotRoleAlias', '')
        thing_name = system.get('thingName', '')
        cert_path = system.get('certificateFilePath', '/etc/greengrass/device.pem.crt')
        key_path = system.get('privateKeyPath', '/etc/greengrass/private.pem.key')
        ca_path = system.get('rootCaPath', '/etc/greengrass/AmazonRootCA1.pem')
    except Exception as e:
        print(f"Error reading greengrass config: {e}", flush=True)
        return None
    
    # Call the IoT credential provider endpoint
    url = f"https://{iot_cred_endpoint}/role-aliases/{role_alias}/credentials"
    try:
        resp = http_requests.get(
            url,
            headers={"x-amzn-iot-thingname": thing_name},
            cert=(cert_path, key_path),
            verify=ca_path,
            timeout=10
        )
        resp.raise_for_status()
        creds = resp.json()['credentials']
        return {
            'aws_access_key_id': creds['accessKeyId'],
            'aws_secret_access_key': creds['secretAccessKey'],
            'aws_session_token': creds['sessionToken'],
        }
    except Exception as e:
        print(f"Error getting IoT credentials: {e}", flush=True)
        return None


def setup_boto3_credentials():
    """Set up boto3 with IoT credentials or existing env vars."""
    # Check if credentials already in environment
    if os.environ.get('AWS_ACCESS_KEY_ID'):
        print("Using credentials from environment", flush=True)
        return
    
    # Get from IoT Credential Provider
    creds = get_iot_credentials()
    if creds:
        os.environ['AWS_ACCESS_KEY_ID'] = creds['aws_access_key_id']
        os.environ['AWS_SECRET_ACCESS_KEY'] = creds['aws_secret_access_key']
        os.environ['AWS_SESSION_TOKEN'] = creds['aws_session_token']
        os.environ['AWS_DEFAULT_REGION'] = REGION
        print("Using IoT Credential Provider credentials", flush=True)
    else:
        print("WARNING: No credentials available!", flush=True)

# --- ROS 2 Camera Integration ---
latest_frame = None
frame_lock = threading.Lock()


def ros_camera_thread():
    """Subscribe to ROS 2 camera topic and update latest_frame."""
    global latest_frame
    import rclpy
    from rclpy.node import Node
    from sensor_msgs.msg import Image

    rclpy.init()

    class CameraSubscriber(Node):
        def __init__(self):
            super().__init__('webrtc_camera_sub')
            self.sub = self.create_subscription(
                Image, '/camera/color/image_raw', self.on_image, 1)
            self.frame_count = 0

        def on_image(self, msg):
            global latest_frame
            self.frame_count += 1
            if self.frame_count % 2 != 0:
                return
            frame = np.frombuffer(msg.data, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
            with frame_lock:
                latest_frame = frame.copy()

    node = CameraSubscriber()
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        rclpy.shutdown()


class RobotCameraTrack(VideoStreamTrack):
    """A video track that reads from the robot's ROS camera."""

    kind = "video"

    def __init__(self):
        super().__init__()
        self._timestamp = 0

    async def recv(self):
        pts, time_base = await self.next_timestamp()

        with frame_lock:
            frame = latest_frame

        if frame is None:
            # Black frame if no camera data
            frame = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)

        # Convert BGR to RGB for aiortc
        frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        video_frame = VideoFrame.from_ndarray(frame_rgb, format="rgb24")
        video_frame.pts = pts
        video_frame.time_base = time_base
        return video_frame


# --- KVS Signaling ---

def get_signaling_channel_arn():
    """Get the signaling channel ARN."""
    kvs = boto3.client('kinesisvideo', region_name=REGION)
    response = kvs.describe_signaling_channel(ChannelName=CHANNEL_NAME)
    return response['ChannelInfo']['ChannelARN']


def get_signaling_endpoints(channel_arn):
    """Get WSS and HTTPS endpoints for the signaling channel."""
    kvs = boto3.client('kinesisvideo', region_name=REGION)
    response = kvs.get_signaling_channel_endpoint(
        ChannelARN=channel_arn,
        SingleMasterChannelEndpointConfiguration={
            'Protocols': ['WSS', 'HTTPS'],
            'Role': 'MASTER'
        }
    )
    endpoints = {}
    for ep in response['ResourceEndpointList']:
        endpoints[ep['Protocol']] = ep['ResourceEndpoint']
    return endpoints


def get_ice_servers(channel_arn, endpoints):
    """Get ICE server configuration (STUN/TURN)."""
    kvs_signaling = boto3.client(
        'kinesis-video-signaling',
        region_name=REGION,
        endpoint_url=endpoints['HTTPS']
    )
    response = kvs_signaling.get_ice_server_config(ChannelARN=channel_arn)
    ice_servers = []
    for server in response['IceServerList']:
        ice_servers.append({
            'urls': server['Uris'],
            'username': server.get('Username', ''),
            'credential': server.get('Password', ''),
        })
    return ice_servers


def get_signed_wss_url(channel_arn, wss_endpoint):
    """Generate a SigV4 signed WebSocket URL for the signaling channel."""
    session = boto3.Session()
    credentials = session.get_credentials().get_frozen_credentials()

    # Parse the endpoint
    from urllib.parse import urlparse
    parsed = urlparse(wss_endpoint)
    host = parsed.hostname

    # Build the canonical request
    now = datetime.now(timezone.utc)
    datestamp = now.strftime('%Y%m%d')
    amz_date = now.strftime('%Y%m%dT%H%M%SZ')

    query_params = {
        'X-Amz-ChannelARN': channel_arn,
    }

    # Use boto3's built-in request signing
    from botocore.auth import SigV4QueryAuth
    from botocore.awsrequest import AWSRequest

    url = f"{wss_endpoint}?X-Amz-ChannelARN={quote(channel_arn, safe='')}"

    request = AWSRequest(method='GET', url=url)
    SigV4QueryAuth(credentials, 'kinesisvideo', REGION).add_auth(request)

    return request.url


async def run_master():
    """Run the WebRTC master signaling loop."""
    print("Starting WebRTC Master...", flush=True)

    channel_arn = get_signaling_channel_arn()
    print(f"Channel ARN: {channel_arn}", flush=True)

    endpoints = get_signaling_endpoints(channel_arn)
    print(f"WSS endpoint: {endpoints['WSS']}", flush=True)

    ice_servers = get_ice_servers(channel_arn, endpoints)
    print(f"ICE servers: {len(ice_servers)}", flush=True)

    signed_url = get_signed_wss_url(channel_arn, endpoints['WSS'])
    print("Connecting to signaling channel as MASTER...", flush=True)

    peers = {}  # viewer_id -> RTCPeerConnection

    async with websockets.connect(signed_url, ssl=ssl.create_default_context()) as ws:
        print("Connected to signaling channel!", flush=True)

        async for message in ws:
            if not message or not message.strip():
                continue
            try:
                msg = json.loads(message)
            except json.JSONDecodeError:
                continue
            msg_type = msg.get('messageType')
            sender_id = msg.get('senderClientId', 'unknown')

            if msg_type == 'SDP_OFFER':
                print(f"Received SDP offer from viewer: {sender_id}", flush=True)

                # Create peer connection with dedicated coturn TURN relay
                from aiortc import RTCConfiguration, RTCIceServer
                pc = RTCPeerConnection(configuration=RTCConfiguration(
                    iceServers=[
                        RTCIceServer(urls=['stun:stun.l.google.com:19302']),
                        RTCIceServer(
                            urls=['turn:3.145.93.22:3478'],
                            username='robot',
                            credential=os.environ['TURN_PASS'],  # Secrets Manager auto-heal/turn-credentials
                        ),
                    ]
                ))
                peers[sender_id] = pc

                # Send ICE candidates to the viewer as they are gathered
                @pc.on("icecandidate")
                async def on_ice_candidate(candidate):
                    if candidate:
                        await ws.send(json.dumps({
                            'action': 'ICE_CANDIDATE',
                            'recipientClientId': sender_id,
                            'messagePayload': base64.b64encode(json.dumps({
                                'candidate': candidate.candidate,
                                'sdpMid': candidate.sdpMid,
                                'sdpMLineIndex': candidate.sdpMLineIndex,
                            }).encode()).decode()
                        }))

                # Add video track BEFORE setting remote description
                video_track = RobotCameraTrack()
                pc.addTrack(video_track)

                # Set remote description (offer from viewer)
                offer_sdp = json.loads(base64.b64decode(msg['messagePayload']))
                offer = RTCSessionDescription(
                    sdp=offer_sdp['sdp'],
                    type=offer_sdp['type']
                )
                await pc.setRemoteDescription(offer)

                # Create and send answer
                answer = await pc.createAnswer()
                await pc.setLocalDescription(answer)

                # Filter SDP: only advertise the robot's real interfaces (see
                # ICE_CANDIDATE_ADDRESSES); Docker bridge and IPv6 candidates confuse ICE.
                filtered_sdp = filter_sdp_candidates(pc.localDescription.sdp)

                await ws.send(json.dumps({
                    'action': 'SDP_ANSWER',
                    'recipientClientId': sender_id,
                    'messagePayload': base64.b64encode(json.dumps({
                        'sdp': filtered_sdp,
                        'type': pc.localDescription.type,
                    }).encode()).decode()
                }))
                print(f"Sent SDP answer to viewer: {sender_id}", flush=True)

            elif msg_type == 'ICE_CANDIDATE':
                candidate_data = json.loads(base64.b64decode(msg['messagePayload']))
                if sender_id in peers:
                    from aiortc import RTCIceCandidate
                    # Add ICE candidate to the peer connection
                    candidate = candidate_data.get('candidate', '')
                    if candidate:
                        await peers[sender_id].addIceCandidate(RTCIceCandidate(
                            candidate=candidate,
                            sdpMid=candidate_data.get('sdpMid'),
                            sdpMLineIndex=candidate_data.get('sdpMLineIndex'),
                        ))


def main():
    # Set up AWS credentials from IoT Credential Provider
    setup_boto3_credentials()
    
    # Start ROS camera thread
    cam_thread = threading.Thread(target=ros_camera_thread, daemon=True)
    cam_thread.start()
    print("Camera thread started, waiting for frames...", flush=True)

    # Wait for first frame
    for _ in range(30):
        with frame_lock:
            if latest_frame is not None:
                break
        time.sleep(1)

    print("Camera ready. Starting WebRTC master...", flush=True)

    # Run the async WebRTC master
    asyncio.run(run_master())


if __name__ == '__main__':
    main()
