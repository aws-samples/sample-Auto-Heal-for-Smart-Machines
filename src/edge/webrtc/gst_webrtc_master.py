#!/usr/bin/env python3
"""
GStreamer WebRTC Master + MQTT-to-ROS Bridge — Robot (Orin Nano)

Streams the robot's camera via GStreamer webrtcbin through KVS signaling.
Also bridges MQTT commands from cloud to ROS (move, grasp, drive, arm, depth).

Usage:
    python3 gst_webrtc_master.py

Prerequisites:
    sudo apt-get install -y gstreamer1.0-nice gstreamer1.0-plugins-bad \
        gir1.2-gst-plugins-bad-1.0 gir1.2-nice-0.1 python3-gst-1.0
    pip install -r requirements.txt   # exact pins, in this directory

    src/edge/setup/install-robot.sh installs the same pinned versions on the robot.

Backend configuration (region, KVS names, IoT endpoint/certs) is resolved at
startup from the active auto-heal backend via backend_config.load_backend_config()
(see src/edge/backend-switch/). Switching the robot to a different cloud
backend (different account/region) is a symlink flip + restart — no edits
here. There is deliberately no hardcoded region/endpoint/channel fallback:
a missing backend fails loudly instead of silently reconnecting to a stale one.
"""

import asyncio
import json
import re
import base64
import ssl
import threading
import os
import sys
import math
import time
from urllib.parse import quote

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstWebRTC', '1.0')
gi.require_version('GstSdp', '1.0')
from gi.repository import Gst, GstWebRTC, GstSdp, GLib

import boto3
import websockets
import numpy as np
import cv2
import paho.mqtt.client as mqtt

sys.path.insert(0, '/etc/auto-heal')  # backend_config.py is deployed here
from backend_config import load_backend_config
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import robot_safety  # noqa: E402  robot-side motion safety layer (same directory)

# --- Configuration ---
# Populated at startup from the active backend by resolve_backend_config().
# Deliberately start as None (not a hardcoded region) so any code path that
# runs before resolve_backend_config() fails fast instead of silently using
# a stale value.
CHANNEL_NAME = None
REGION = None
# TURN/STUN URLs — resolved from SSM at startup (see resolve_turn_config)
TURN_URL = None
STUN_URL = None
SSM_TURN_PARAM = None
WIDTH = 640
HEIGHT = 480
FPS = 15

# Clean-shutdown references, set in run_master()/main(). A SIGTERM handler uses
# these to stop the GStreamer pipeline and quit the GLib loop promptly so
# `systemctl restart` completes fast instead of hanging to the stop-timeout SIGKILL.
_pipe_ref = None
_glib_loop_ref = None
_shutting_down = False

# --- Per-session ICE negotiation state (fixes the candidate/offer race) ---
# The master's webrtcbin starts gathering ICE candidates the moment the pipeline
# goes PLAYING — BEFORE any viewer offer arrives. Sending those candidates to a
# hardcoded recipient, before the answer for the current offer is set, means the
# viewer receives candidates that don't match its active offer/answer session, so
# ICE never pairs (CHECKING -> FAILED). We fix this by:
#   * recording the CURRENT offering client id (_ice_recipient), and
#   * BUFFERING locally-gathered candidates (_ice_pending) until the answer for
#     that offer has been sent, then flushing + sending live thereafter.
# _ice_ready gates live-send; a new offer resets the buffer and re-arms it.
_ice_recipient = None      # senderClientId of the current offer
_ice_pending = []          # candidates gathered before the answer was sent
_ice_ready = False         # True once the answer for the current offer is sent
_ice_lock = threading.Lock()

# MQTT Topics
MQTT_OVERLAY_TOPIC = "auto-heal/detect/overlay"
MQTT_MOVE_TOPIC = "auto-heal/detect/move"
MQTT_GRASP_TOPIC = "auto-heal/detect/grasp"
MQTT_DRIVE_TOPIC = "auto-heal/control/drive"
MQTT_ARM_TOPIC = "auto-heal/control/arm"
MQTT_PLACE_AT_TOPIC = "auto-heal/control/place_at"
MQTT_SPEAK_TOPIC = "auto-heal/control/speak"
MQTT_DEPTH_REQUEST_TOPIC = "auto-heal/depth/request"
MQTT_DEPTH_RESPONSE_TOPIC = "auto-heal/depth/response"
MQTT_MOVEIT_ARM_TOPIC = "auto-heal/moveit/arm_joints"
MQTT_MOVEIT_PLAN_RESULT_TOPIC = "auto-heal/moveit/plan_result"
MQTT_SAFETY_EVENT_TOPIC = "auto-heal/safety/event"   # robot-side safety stops
MQTT_PORT = 8883
# Resolved at startup from the active backend's Greengrass config — see
# resolve_backend_config(). No hardcoded endpoint fallback.
MQTT_ENDPOINT = None

# --- Globals ---
loop = None
pipe = None
webrtc = None
ws_conn = None
mqtt_listener_ref = None  # Reference for frame overlay drawing
_frame_pump_id = None     # GLib source id of the 15Hz frame pump, so a pipeline
                          # rebuild can remove the old pump before attaching a new one
_creds_expiry = None      # epoch seconds when the IoT creds expire (None = unknown/env)


def resolve_backend_config():
    """Load region/KVS/MQTT config from the active auto-heal backend.

    Must be called once at startup, before any code reads REGION,
    CHANNEL_NAME, MQTT_ENDPOINT, or SSM_TURN_PARAM. Raises
    BackendNotConfiguredError (uncaught, by design) if no backend is active —
    we want a loud failure here, not a silent fallback to a stale region.
    """
    global REGION, CHANNEL_NAME, MQTT_ENDPOINT, SSM_TURN_PARAM
    cfg = load_backend_config()
    REGION = cfg['region']
    CHANNEL_NAME = cfg['kvs_channel_name']
    SSM_TURN_PARAM = cfg['ssm_turn_param']
    MQTT_ENDPOINT = cfg['iot_data_endpoint']
    print(f"Active backend: region={REGION} channel={CHANNEL_NAME} "
          f"mqtt_endpoint={MQTT_ENDPOINT}", flush=True)
    return cfg


def resolve_turn_config():
    """Read coturn IP from SSM Parameter Store and set TURN/STUN URLs.

    Returns the resolved coturn IP (str). REGION must already be set from the
    active backend (resolve_backend_config). We pass region_name=REGION explicitly
    AND assert it is set, so this can never silently fall back to boto3's ambient
    region — on this device the SSM *agent* is registered in us-east-2 while the
    WebRTC backend is eu-central-1, and the stale us-east-2 copy of this parameter
    (an old coturn IP) is exactly what a region fallback would wrongly return.
    """
    global TURN_URL, STUN_URL
    if not REGION:
        raise RuntimeError("resolve_turn_config called before REGION was set "
                           "(resolve_backend_config must run first)")
    ssm = boto3.client('ssm', region_name=REGION)
    resp = ssm.get_parameter(Name=SSM_TURN_PARAM)
    coturn_ip = resp['Parameter']['Value']
    # TURN credential from Secrets Manager (auto-heal/turn-credentials, WebrtcStack)
    # with the robot's IoT-provider credentials — never a literal in source.
    secret_name = os.environ.get('TURN_SECRET_NAME', 'auto-heal/turn-credentials')
    cred = json.loads(boto3.client('secretsmanager', region_name=REGION)
                      .get_secret_value(SecretId=secret_name)['SecretString'])
    TURN_URL = f"turn://{cred['username']}:{cred['password']}@{coturn_ip}:3478"
    STUN_URL = f"stun://{coturn_ip}:3478"
    print(f"Resolved from SSM ({REGION} {SSM_TURN_PARAM}): "
          f"TURN=turn://{cred['username']}:***@{coturn_ip}:3478", flush=True)
    return coturn_ip


# ============================================================
# MQTT Listener — receives commands from cloud
# ============================================================

class MqttCommandListener:
    """Subscribes to MQTT topics and queues commands for ROS execution."""

    def __init__(self, endpoint, cert, key, ca, thing_name):
        self.move_target = None
        self.grasp_requested = None
        self.drive_command = None
        self.arm_command = None
        self.place_at_request = None  # targeted placement request (relative to an object)
        self.moveit_joints = None
        self.plan_result = None  # MoveIt2 plan response from Cosmos 3
        self.overlay = None  # Current detection overlay to draw on frames
        self.pick_busy = False  # Lock: True while pick sequence is executing
        # Correlation id of the command currently being executed. publish() stamps it
        # into every ".../status" payload so the cloud agent can match a status to the
        # exact command it issued (set in _on_message when a command arrives).
        self.active_command_id = None
        self.lock = threading.Lock()
        # Connection state for the robot-side dead man: motion stops while disconnected.
        self.connected = False

        try:
            self.client = mqtt.Client(
                client_id=thing_name + "-webrtc-master",
                protocol=mqtt.MQTTv311,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1
            )
        except TypeError:
            self.client = mqtt.Client(
                client_id=thing_name + "-webrtc-master",
                protocol=mqtt.MQTTv311
            )

        self.client.tls_set(ca_certs=ca, certfile=cert, keyfile=key,
                            tls_version=ssl.PROTOCOL_TLSv1_2)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

        print(f"MQTT: connecting to {endpoint}:{MQTT_PORT}", flush=True)
        try:
            self.client.connect(endpoint, MQTT_PORT, keepalive=60)
            self.mqtt_thread = threading.Thread(target=self.client.loop_forever, daemon=True)
            self.mqtt_thread.start()
        except Exception as e:
            print(f"MQTT: connection failed: {e}", flush=True)

    def _on_disconnect(self, client, userdata, rc):
        self.connected = False
        print(f"MQTT: disconnected (rc={rc}); robot safety stops any motion", flush=True)

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self.connected = True
            print("MQTT: connected, subscribing to command topics", flush=True)
            client.subscribe(MQTT_OVERLAY_TOPIC, qos=1)
            client.subscribe(MQTT_MOVE_TOPIC, qos=1)
            client.subscribe(MQTT_GRASP_TOPIC, qos=1)
            client.subscribe(MQTT_DRIVE_TOPIC, qos=0)
            client.subscribe(MQTT_ARM_TOPIC, qos=0)
            client.subscribe(MQTT_PLACE_AT_TOPIC, qos=1)
            client.subscribe(MQTT_SPEAK_TOPIC, qos=1)
            client.subscribe(MQTT_DEPTH_REQUEST_TOPIC, qos=0)
            client.subscribe(MQTT_MOVEIT_ARM_TOPIC, qos=0)
            client.subscribe(MQTT_MOVEIT_PLAN_RESULT_TOPIC, qos=1)
        else:
            print(f"MQTT: connect failed rc={rc}", flush=True)

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode())

            if msg.topic == MQTT_OVERLAY_TOPIC:
                with self.lock:
                    if payload.get('clear', False):
                        self.overlay = None
                    elif 'objects' in payload:
                        self.overlay = {'objects': payload['objects'], 'timestamp': time.time()}
                    elif 'bbox' in payload:
                        self.overlay = {'objects': [payload], 'timestamp': time.time()}
                return

            if msg.topic == MQTT_MOVE_TOPIC:
                print(f"MQTT move: {payload}", flush=True)
                with self.lock:
                    self._set_active_command(payload)
                    self.move_target = {
                        'label': payload.get('label', 'object'),
                        'center': payload.get('center', [320, 240]),
                        'bbox': payload.get('bbox', [0, 0, 0, 0]),
                        'timestamp': time.time(),
                    }

            elif msg.topic == MQTT_GRASP_TOPIC:
                print(f"MQTT grasp: {payload}", flush=True)
                with self.lock:
                    self._set_active_command(payload)
                    if payload.get('center'):
                        self.grasp_requested = payload
                    elif payload.get('error') or payload.get('not_found'):
                        self.grasp_requested = None
                    else:
                        self.grasp_requested = {'grasp': True}

            elif msg.topic == MQTT_DRIVE_TOPIC:
                # Log drive receipts like every other command (grasp/move/arm) so the
                # robot's on-board CloudWatch log is a COMPLETE record of commands the
                # edge received — drive was previously the only silent one.
                print(f"MQTT drive: {payload}", flush=True)
                with self.lock:
                    # Full payload: direction plus optional distance_mm / angle_deg
                    # (closed-loop drive_to), duration_ms (timed, now enforced on the
                    # robot) and command_id (drive status correlation).
                    self.drive_command = {**payload, "direction": payload.get('direction', 'stop'),
                                          "rx_ms": int(time.time() * 1000)}

            elif msg.topic == MQTT_ARM_TOPIC:
                print(f"MQTT arm: {payload}", flush=True)
                with self.lock:
                    self.arm_command = payload.get('action', None)
                    # Correlation for the arm status the ROS node publishes when the
                    # action finishes (auto-heal/arm/status, keyed by command_id).
                    self.arm_command_id = payload.get('command_id')
                    self.arm_command_rx_ms = int(time.time() * 1000)
                    self.arm_command_pan = payload.get('pan_deg')

            elif msg.topic == MQTT_PLACE_AT_TOPIC:
                print(f"MQTT place_at: {payload}", flush=True)
                with self.lock:
                    self._set_active_command(payload)
                    self.place_at_request = payload

            elif msg.topic == MQTT_DEPTH_REQUEST_TOPIC:
                # Depth handled directly in ROS node
                with self.lock:
                    self._depth_request = payload

            elif msg.topic == MQTT_MOVEIT_ARM_TOPIC:
                with self.lock:
                    self.moveit_joints = payload

            elif msg.topic == MQTT_MOVEIT_PLAN_RESULT_TOPIC:
                print(f"MQTT: plan_result received: success={payload.get('success')}", flush=True)
                with self.lock:
                    self.plan_result = payload

            elif msg.topic == MQTT_SPEAK_TOPIC:
                text = payload.get('text', '')
                if text:
                    print(f"MQTT speak: '{text}'", flush=True)
                    self._enqueue_speech(text, payload.get('kind', 'agent'))

        except Exception as e:
            print(f"MQTT: parse error: {e}", flush=True)

    def _enqueue_speech(self, text, kind):
        """Play announcements one at a time, in arrival order.

        Step announcements from the agent's tools arrive close together; spawning
        one espeak per message made them talk over each other. A single worker
        drains a queue instead. If the queue backs up (robot busy speaking while
        steps keep coming), stale *step* messages are dropped so speech never lags
        far behind the robot; plan/result messages from speak() are always kept.
        """
        import collections
        if not hasattr(self, '_speech_q'):
            self._speech_q = collections.deque()
            self._speech_cv = threading.Condition()
            threading.Thread(target=self._speech_worker, daemon=True).start()
        with self._speech_cv:
            while len(self._speech_q) >= 3:
                stale = next((m for m in self._speech_q if m[1] == 'step'), None)
                if stale is None:
                    break
                self._speech_q.remove(stale)
                print(f"Speak: dropped stale step '{stale[0]}'", flush=True)
            self._speech_q.append((text, kind))
            self._speech_cv.notify()

    def _speech_worker(self):
        while True:
            with self._speech_cv:
                while not self._speech_q:
                    self._speech_cv.wait()
                text, _kind = self._speech_q.popleft()
            self._speak_text(text)

    def _speak_text(self, text):
        """Speak text aloud using espeak-ng (non-blocking, runs in thread).

        This runs inside a systemd *system* service, which has no
        XDG_RUNTIME_DIR, so espeak-ng cannot find the desktop user's
        PulseAudio and falls back to the ALSA default — on the Orin that is
        NVIDIA's hw:APE,0 (no speaker attached) and the call hangs/silent.
        So: point it at the user's PulseAudio socket when present (PulseAudio
        owns the USB card and its default sink is the C-Media speaker);
        otherwise pipe WAV straight to the USB card by ALSA name.
        """
        import subprocess
        uid = os.getuid()
        runtime_dir = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{uid}'
        pulse_sock = os.path.join(runtime_dir, 'pulse', 'native')
        env = dict(os.environ, XDG_RUNTIME_DIR=runtime_dir)
        args = ['-v', 'en', '-s', '160']
        try:
            if os.path.exists(pulse_sock):
                env['PULSE_SERVER'] = f'unix:{pulse_sock}'
                # Argument lists with '--' before the spoken text, so text is never
                # read as an option; no shell.
                r = subprocess.run(['espeak-ng', *args, '--', text],  # nosec B603
                                   env=env, timeout=15, capture_output=True)
            else:
                # No PulseAudio: write to the USB sound card directly.
                alsa_dev = os.environ.get('SPEAK_ALSA_DEVICE', 'plughw:CARD=Device')
                tts = subprocess.Popen(['espeak-ng', *args, '--stdout', '--', text],  # nosec B603
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                r = subprocess.run(['aplay', '-q', '-D', alsa_dev], stdin=tts.stdout,  # nosec B603
                                   env=env, timeout=15, capture_output=True)
                tts.stdout.close()
                tts.wait(timeout=5)
            if r.returncode != 0:
                print(f"Speak: rc={r.returncode} {r.stderr.decode(errors='ignore')[:200]}", flush=True)
        except FileNotFoundError:
            # Fallback: try espeak if espeak-ng not installed
            try:
                subprocess.run(  # nosec B603
                    ['espeak', '-v', 'en', '-s', '160', '--', text],
                    timeout=10, capture_output=True
                )
            except Exception as e:
                print(f"Speak failed (no TTS engine): {e}", flush=True)
        except Exception as e:
            print(f"Speak error: {e}", flush=True)

    def get_move_target(self):
        with self.lock:
            t = self.move_target
            self.move_target = None
            return t

    def get_grasp_requested(self):
        with self.lock:
            g = self.grasp_requested
            self.grasp_requested = None
            return g

    def get_drive_command(self):
        """Pending drive payload dict: direction ("forward" ... "turn_left", "stop") plus
        optional duration_ms (timed), distance_mm / angle_deg (drive_to), command_id."""
        with self.lock:
            c = self.drive_command
            self.drive_command = None
            return c

    def get_arm_command(self):
        """(action, command_id, received_ms, pan_deg) of the pending arm command, or None."""
        with self.lock:
            c = self.arm_command
            self.arm_command = None
            if c is None:
                return None
            return (c, getattr(self, "arm_command_id", None), getattr(self, "arm_command_rx_ms", None),
                    getattr(self, "arm_command_pan", None))

    def get_moveit_joints(self):
        with self.lock:
            c = self.moveit_joints
            self.moveit_joints = None
            return c

    def get_place_at_request(self):
        with self.lock:
            r = self.place_at_request
            self.place_at_request = None
            return r

    def get_depth_request(self):
        with self.lock:
            r = getattr(self, '_depth_request', None)
            self._depth_request = None
            return r

    def get_overlay(self):
        with self.lock:
            if self.overlay is None:
                return None
            # Expire after 30 seconds
            if time.time() - self.overlay.get('timestamp', 0) > 30:
                self.overlay = None
                return None
            return self.overlay.copy()

    def clear_overlay(self):
        with self.lock:
            self.overlay = None

    def _set_active_command(self, payload):
        """Remember the command being executed and when it arrived (robot clock, ms), so
        every status for it carries command_id + robot_rx_ms/robot_tx_ms (the cloud agent
        turns those into an X-Ray span of the robot's own execution time)."""
        self.active_command_id = payload.get('command_id')
        self.active_command_rx_ms = int(time.time() * 1000)

    def publish(self, topic, payload):
        # Correlation: stamp every ".../status" message with the command_id of the
        # command currently being executed, so the cloud agent can match a status to
        # the exact command it is waiting on (event-driven: IoT rule -> DynamoDB keyed
        # by command_id -> the waiting tool). Non-status telemetry is left untouched.
        # Only set when not already present so an explicit per-call id still wins.
        if topic.endswith("/status") and isinstance(payload, dict):
            cid = getattr(self, "active_command_id", None)
            if cid and "command_id" not in payload:
                payload = {**payload, "command_id": cid}
            if cid and payload.get("command_id") == cid and "robot_rx_ms" not in payload:
                rx = getattr(self, "active_command_rx_ms", None)
                if rx:
                    payload = {**payload, "robot_rx_ms": rx, "robot_tx_ms": int(time.time() * 1000)}
        self.client.publish(topic, json.dumps(payload), qos=0)


# ============================================================
# AWS Credentials & KVS Signaling
# ============================================================

def get_greengrass_config():
    """Read IoT certs/endpoints for the ACTIVE backend.

    Thin wrapper over backend_config.load_backend_config() kept for call-site
    compatibility; the underlying Greengrass config path (/etc/greengrass/
    config.yaml) is itself backend-scoped by switch-backend.sh's symlink.
    """
    cfg = load_backend_config()
    return {
        'iot_cred_endpoint': cfg['iot_cred_endpoint'] or '',
        'role_alias': cfg['role_alias'] or '',
        'thing_name': cfg['thing_name'] or '',
        'cert_path': cfg['cert_path'],
        'key_path': cfg['key_path'],
        'ca_path': cfg['ca_path'],
    }


def setup_credentials(gg_config):
    """Set up AWS credentials from IoT Credential Provider or env.

    Stores the credential expiry in the module global _creds_expiry (epoch seconds)
    so the reconnect loop can refresh BEFORE they lapse. Returns True on success.
    """
    global _creds_expiry
    if os.environ.get('AWS_ACCESS_KEY_ID') and not gg_config.get('iot_cred_endpoint'):
        # Only honour ambient env creds when there is no IoT provider to refresh from.
        print("Using credentials from environment", flush=True)
        _creds_expiry = None
        return True

    try:
        import requests
        from datetime import datetime, timezone
        url = f"https://{gg_config['iot_cred_endpoint']}/role-aliases/{gg_config['role_alias']}/credentials"
        resp = requests.get(url,
                            headers={"x-amzn-iot-thingname": gg_config['thing_name']},
                            cert=(gg_config['cert_path'], gg_config['key_path']),
                            verify=gg_config['ca_path'], timeout=10)
        resp.raise_for_status()
        creds = resp.json()['credentials']
        os.environ['AWS_ACCESS_KEY_ID'] = creds['accessKeyId']
        os.environ['AWS_SECRET_ACCESS_KEY'] = creds['secretAccessKey']
        os.environ['AWS_SESSION_TOKEN'] = creds['sessionToken']
        os.environ['AWS_DEFAULT_REGION'] = REGION
        # Parse the expiration (ISO8601, e.g. 2026-10-21T22:00:00Z) to epoch seconds.
        exp = creds.get('expiration')
        if exp:
            try:
                _creds_expiry = datetime.fromisoformat(exp.replace('Z', '+00:00')).timestamp()
            except Exception:  # noqa: BLE001
                _creds_expiry = None
        else:
            _creds_expiry = None
        print(f"Using IoT Credential Provider credentials (expires {exp})", flush=True)
        return True
    except Exception as e:
        print(f"Credential setup error: {e}", flush=True)
        return False


def refresh_credentials_if_needed():
    """Re-fetch IoT credentials if they are missing or within REFRESH_MARGIN of
    expiry. CREDENTIAL-EXPIRY FIX: the master used to fetch creds ONCE at startup;
    the IoT role-alias creds last only a few hours, so after that every KVS
    signaling connect returned HTTP 403 and the WebRTC stream died until a manual
    restart. Call this on each signaling (re)connect so creds stay valid. The SSM
    (coturn re-resolve) and SigV4 signing both read the refreshed env creds on their
    next call, so no client rebuild is needed. Best-effort — never raises into the
    signaling loop."""
    try:
        import time as _t
        REFRESH_MARGIN = 600  # refresh when <10 min of validity remains
        if _creds_expiry is not None and (_creds_expiry - _t.time()) > REFRESH_MARGIN:
            return  # still valid with margin to spare
        gg = get_greengrass_config()
        if setup_credentials(gg):
            print("Credentials refreshed before expiry", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Credential refresh skipped: {e}", flush=True)


def get_signaling_info():
    """Get KVS signaling channel ARN and WSS endpoint."""
    kvs = boto3.client('kinesisvideo', region_name=REGION)
    resp = kvs.describe_signaling_channel(ChannelName=CHANNEL_NAME)
    channel_arn = resp['ChannelInfo']['ChannelARN']
    resp = kvs.get_signaling_channel_endpoint(
        ChannelARN=channel_arn,
        SingleMasterChannelEndpointConfiguration={'Protocols': ['WSS'], 'Role': 'MASTER'})
    wss_endpoint = resp['ResourceEndpointList'][0]['ResourceEndpoint']
    return channel_arn, wss_endpoint


def get_signed_url(channel_arn, wss_endpoint):
    """Generate SigV4 signed WebSocket URL.

    Reads credentials DIRECTLY from the env the IoT provider populated (not via a
    cached boto3 Session), so a refresh in refresh_credentials_if_needed() takes
    effect immediately for the next signing.
    """
    from botocore.auth import SigV4QueryAuth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials
    creds = Credentials(
        access_key=os.environ['AWS_ACCESS_KEY_ID'],
        secret_key=os.environ['AWS_SECRET_ACCESS_KEY'],
        token=os.environ.get('AWS_SESSION_TOKEN'),
    )
    url = f"{wss_endpoint}?X-Amz-ChannelARN={quote(channel_arn, safe='')}"
    request = AWSRequest(method='GET', url=url)
    SigV4QueryAuth(creds, 'kinesisvideo', REGION).add_auth(request)
    return request.url


# ============================================================
# GStreamer Pipeline
# ============================================================

def create_pipeline():
    """Create GStreamer pipeline with webrtcbin."""
    p = Gst.Pipeline.new('master')

    src = Gst.ElementFactory.make('appsrc', 'src')
    src.set_property('is-live', True)
    src.set_property('do-timestamp', True)
    src.set_property('format', Gst.Format.TIME)
    src.set_property('max-bytes', 5 * 1024 * 1024)  # Cap at 5 MB to prevent memory leak
    src.set_property('caps', Gst.caps_from_string(
        f'video/x-raw,format=RGB,width={WIDTH},height={HEIGHT},framerate={FPS}/1'))

    convert = Gst.ElementFactory.make('videoconvert', 'convert')
    encoder = Gst.ElementFactory.make('vp8enc', 'encoder')
    encoder.set_property('deadline', 1)
    encoder.set_property('target-bitrate', 500000)
    # LOSS RECOVERY (fix for pixelated/blocky video): vp8enc's default
    # keyframe-max-dist is 128 frames = ~8.5 s at 15 fps, and error-resilient is off.
    # Over a lossy WAN path (robot in the US -> coturn/viewer in Frankfurt, ~170 ms RTT,
    # ~1% UDP loss measured) a single lost packet corrupts the reference frames and the
    # picture stays blocky until the NEXT keyframe — up to 8.5 s later. A keyframe every
    # 2 s (30 frames) bounds the damage, and error-resilient mode makes inter-frames
    # independent of earlier probability state so a loss does not poison what follows.
    # Guarded: a property failure must never prevent the pipeline from being created.
    try:
        encoder.set_property('keyframe-max-dist', 30)
        encoder.set_property('error-resilient', 1)  # VPX_ERROR_RESILIENT_DEFAULT
        print("Encoder: vp8enc keyframe-max-dist=30 error-resilient=default "
              "target-bitrate=500000", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Encoder loss-recovery tuning skipped: {e}", flush=True)

    # Leaky queue drops old frames when downstream (webrtcbin) can't consume them
    queue = Gst.ElementFactory.make('queue', 'leaky-queue')
    queue.set_property('max-size-buffers', 3)
    queue.set_property('max-size-time', 0)
    queue.set_property('max-size-bytes', 0)
    queue.set_property('leaky', 2)  # 2 = downstream (drop oldest)

    payloader = Gst.ElementFactory.make('rtpvp8pay', 'pay')
    payloader.set_property('pt', 96)

    webrtc_elem = Gst.ElementFactory.make('webrtcbin', 'webrtc')
    webrtc_elem.set_property('bundle-policy', GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
    webrtc_elem.set_property('stun-server', STUN_URL)
    webrtc_elem.set_property('turn-server', TURN_URL)

    for elem in [src, convert, encoder, queue, payloader, webrtc_elem]:
        p.add(elem)

    assert src.link(convert)
    assert convert.link(encoder)
    assert encoder.link(queue)
    assert queue.link(payloader)
    assert payloader.link(webrtc_elem)

    print(f"Pipeline created with TURN: {re.sub(r':[^:@/]+@', ':***@', TURN_URL or '')}", flush=True)
    return p


def teardown_master_pipeline():
    """Fully tear down the current master pipeline + frame pump, releasing all of
    its GStreamer/webrtcbin resources. MEMORY-LEAK FIX: webrtcbin is NOT designed to
    be renegotiated across independent peer sessions — each viewer reconnect applies
    a fresh offer (new ICE ufrag/pwd, new m-lines) onto the same element, and the old
    ICE agents / DTLS transports / transceivers are never released, so RSS climbed
    ~400 MB/min under the viewer's ~12s reconnects until the Orin's RAM was exhausted
    and ICE could no longer allocate sockets (CHECKING -> FAILED). We instead build a
    FRESH pipeline per viewer session and tear the old one down here."""
    global pipe, webrtc, _pipe_ref, _frame_pump_id
    if _frame_pump_id is not None:
        try:
            GLib.source_remove(_frame_pump_id)
        except Exception:  # noqa: BLE001
            pass
        _frame_pump_id = None
    if pipe is not None:
        try:
            pipe.set_state(Gst.State.NULL)
        except Exception as e:  # noqa: BLE001
            print(f"teardown: pipeline stop error: {e}", flush=True)
    pipe = None
    webrtc = None
    _pipe_ref = None


def build_master_pipeline():
    """Create a FRESH master pipeline + webrtcbin for a new viewer session, wire its
    signals, start it PLAYING, and attach the frame pump. Tears down any existing one
    first (see teardown_master_pipeline). Returns the new webrtcbin element."""
    global pipe, webrtc, _pipe_ref, _frame_pump_id
    teardown_master_pipeline()
    pipe = create_pipeline()
    webrtc = pipe.get_by_name('webrtc')
    _pipe_ref = pipe
    webrtc.connect('on-ice-candidate', on_ice_candidate)
    webrtc.connect('notify::ice-connection-state', on_ice_connection_state)
    pipe.set_state(Gst.State.PLAYING)
    src = pipe.get_by_name('src')
    _frame_pump_id = GLib.timeout_add(1000 // FPS, push_frame_callback, src)
    print("Pipeline PLAYING (fresh webrtcbin for this session)", flush=True)
    return webrtc


# ============================================================
# ROS 2 Node — Camera + Command Execution
# ============================================================

latest_frame = None
latest_depth = None
latest_odom = None          # (x, y) metres from /odom_raw; for odometry-bounded approach
frame_lock = threading.Lock()
depth_lock = threading.Lock()
odom_lock = threading.Lock()
# Full base pose for closed-loop drive_to: (x m, y m, yaw rad, robot time s) from /odom_raw,
# and the IMU gyro-z integrated heading (rad, robot time s) from /imu/data_raw. Two heading
# sources so calibration can pick the one that tracks a real turn.
latest_odom_pose = None
latest_imu_yaw = None


# ------------------------------------------------------------
# Closed-loop drive calibration. Measured scale = true / odom-reported, per axis. Loaded
# from DRIVE_CALIBRATION_FILE (written after the supervised calibration test) so a new
# calibration needs no code change; defaults are uncalibrated (1.0, odom heading).
# ------------------------------------------------------------
DRIVE_CALIBRATION_FILE = os.environ.get("DRIVE_CALIBRATION_FILE", "/etc/auto-heal/drive_calibration.json")
DRIVE_CAL_DEFAULTS = {
    "scale_x": 1.0,          # forward/backward: true mm = odom mm * scale_x
    "scale_y": 1.0,          # strafe
    "scale_yaw": 1.0,        # turn: true deg = measured deg * scale_yaw
    "yaw_source": "odom",    # "odom" | "imu"
    "heading_hold": False,   # correct heading during straight moves (enable once the yaw sign is verified)
    "lin_max_mps": 0.10,
    "lin_min_mps": 0.03,     # below this the mecanum wheels stall
    "ang_max_rps": 0.6,
    "ang_min_rps": 0.18,
    "accel_mps2": 0.25,
    "tol_mm": 5.0,
    "tol_deg": 2.0,
    "latency_s": 0.15,       # command -> wheel response lag; progress is predicted ahead by this
    "creep_mm": 15.0,        # final approach at lin_min_mps
    "creep_deg": 6.0,        # final turn at ang_min_rps
    "ang_accel_rps2": 1.5,
}


def load_drive_calibration():
    cal = dict(DRIVE_CAL_DEFAULTS)
    try:
        with open(DRIVE_CALIBRATION_FILE) as f:
            cal.update({k: v for k, v in json.load(f).items() if k in DRIVE_CAL_DEFAULTS})
        print(f"Drive calibration loaded from {DRIVE_CALIBRATION_FILE}: {cal}", flush=True)
    except FileNotFoundError:
        print(f"Drive calibration: {DRIVE_CALIBRATION_FILE} not found, using uncalibrated defaults", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Drive calibration: could not read {DRIVE_CALIBRATION_FILE} ({e}); defaults", flush=True)
    return cal


def _wrap_pi(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def drive_profile_speed(remaining, travelled, vmax, vmin, accel, elapsed, creep=0.0):
    """Speed for a closed-loop move: ramp up with `accel` (from rest), cruise at vmax,
    brake so the speed is down to vmin `creep` before the target, then creep at vmin
    (never below it while remaining > 0: mecanum static friction). Units: m and m/s (or
    rad, rad/s for turns). Pure function, unit tested."""
    if remaining <= 0:
        return 0.0
    v_up = vmin + accel * elapsed                                     # ramp-up from rest
    v_down = vmin + math.sqrt(max(0.0, 2 * accel * (remaining - creep)))  # braking curve
    return max(vmin, min(vmax, v_up, v_down))


# ------------------------------------------------------------------------------------
# Stacking geometry (pure functions — unit-tested offline, no ROS needed)
#
# v1 found the reference's top edge by walking up the depth image while depth stayed
# within 40 mm of the centre pixel. On hardware that failed (height estimates 0-4 mm): the
# camera looks steeply down at the platform the cylinder stands on, so the surface just
# behind the cylinder is only ~30-60 mm deeper and depth alone cannot separate them.
# v2 segments the reference by COLOUR (seeded at its centre pixel), projects its pixels to
# world 3D, takes the top as a high percentile of their z, and measures the support surface
# from a ring of pixels around it. Height, top and centre then come straight from 3D.
# ------------------------------------------------------------------------------------
STACK_FX, STACK_FY = 477.57421875, 477.55718994140625
STACK_CX, STACK_CY = 319.3820495605469, 238.64108276367188
STACK_END_TO_CAM = np.array([[0, 0, 1, -0.100],
                             [-1, 0, 0, 0.000],
                             [0, -1, 0, 0.049],
                             [0, 0, 0, 1.000]])
STACK_SEG_WIN = 120              # px half-window searched around the seed
STACK_HUE_TOL = 12               # OpenCV hue units (0-180)
STACK_MIN_PTS = 40               # min valid-depth points on the object / in the ring
STACK_TOP_PCT = 92               # percentile of object z taken as its top (rejects noise)
STACK_TOP_BAND_M = 0.010         # points within this of the rough top = top face
STACK_MIN_H_M, STACK_MAX_H_M = 0.015, 0.12  # sane reference / carried object heights
STACK_MIN_R_M, STACK_MAX_R_M = 0.012, 0.045 # sane reference radius
STACK_DEFAULT_R_M = 0.022        # ~45 mm cylinders
STACK_X_CAL = 0.019              # forward (+x = away from the robot) bias on the top-face
                                 # centre. Started at 13 mm (pick cal 35 mm on the NEAR face
                                 # minus ~22 mm radius); hardware calibration: 2026-10-29
                                 # stacked cylinder ~4 mm short -> 17 mm; 2026-11-01 still
                                 # ~2 mm toward the reference's front edge -> 19 mm.
STACK_Z_CAL = -0.005             # hardware calibration 2026-10-29: with the FK-verified release
                                 # (bottom computed 1 mm above the top), the operator saw it
                                 # release ~5 mm high -> lower hover/contact/release by 5 mm.
# Reach-dependent sag correction. The arm droops more at full extension than FK models, so
# at long reach the release lands short (toward the robot) and a fixed STACK_X_CAL cannot
# cover it. Extra RADIAL offset = GAIN * (reach - REF), 0 at/below REF, capped at MAX.
# REF is where STACK_X_CAL was calibrated (reference centres ~0.27-0.30 m). Hardware
# 2026-11-01: reference at reach 0.314 m (release target 0.333 m, shoulder 13-14 deg) was
# placed at the near edge, "on the verge of falling" -> +~10 mm needed there.
STACK_REACH_REF_M = 0.300
STACK_REACH_GAIN = 0.70          # m of extra radial offset per m of reach beyond REF
STACK_REACH_MAX_M = 0.015
STACK_HOVER_M = 0.040            # approach above the final contact height
STACK_RELEASE_CLEARANCE_M = 0.001  # release this far above contact (was 4 mm: released
                                   # visibly early on hardware)
STACK_MIN_Z = 0.12               # never command the gripper below this world z
STACK_FK_TOL_M = 0.0015          # re-solve if the commanded (integer) joints miss z by more
STACK_FK_MAX_ERR_M = 0.003       # refuse the stack if the commanded release still misses z by more
STACK_JOINT2_MIN_DEG = 2         # shoulder at/near its 0 deg limit = full extension: refuse
STACK_MIN_BODY_PTS = 1500        # depth points on the reference body; good stacks had 2200-4000
STACK_CLOSE_REACH_M = 0.27       # a clamped pose below this reach means "too close", above "too far"
STACK_NEAR_DEPTH_MM = 210        # a reference nearer than this is genuinely inside the depth
                                 # camera's weak range; at or beyond it a poor measurement means
                                 # sparse depth coverage (2026-11-02: 224/239/244 mm were reported
                                 # as "too close" and the back-off advice did nothing)
STACK_REFINE_SPAN_DEG = 1        # +-deg searched on joints 2-4 to hit the release height
STACK_REFINE_XY_TOL_M = 0.004    # a refined joint set may not move the gripper xy more than this
STACK_REFINE_PITCH_TOL_RAD = 0.05  # ... nor change the gripper pitch (same arm configuration)
STACK_REFINE_MAX_S = 6.0         # time budget for the FK evaluations (one ROS call each)
SURVEY_PAN_MAX_DEG = 45          # max |arm-base pan| for a survey (camera looks left/right without the wheels)


def segment_seed_color(bgr, px, py, win=STACK_SEG_WIN, hue_tol=STACK_HUE_TOL):
    """Mask of the coloured object containing pixel (px,py), by colour similarity to a
    small patch around the seed. Returns a full-size uint8 mask (0/1) or None.

    Adaptive (thresholds come from the seed patch, not a fixed colour), restricted to a
    window around the seed, and only the connected component at/nearest the seed is kept,
    so similar colours elsewhere in the frame are ignored."""
    import cv2 as _cv2
    h, w = bgr.shape[:2]
    if not (0 <= px < w and 0 <= py < h):
        return None
    hsv = _cv2.cvtColor(bgr, _cv2.COLOR_BGR2HSV)
    patch = hsv[max(0, py - 4):py + 5, max(0, px - 4):px + 5].reshape(-1, 3).astype(float)
    if patch.size == 0:
        return None
    # Circular hue median via the dominant bin.
    hues = patch[:, 0]
    hist = np.bincount(hues.astype(int) % 180, minlength=180)
    h0 = int(np.argmax(np.convolve(np.concatenate([hist[-5:], hist, hist[:5]]),
                                   np.ones(11), mode="valid")))
    s0 = float(np.median(patch[:, 1]))
    v0 = float(np.median(patch[:, 2]))
    if s0 < 50:
        return None  # low-saturation object: colour cannot isolate it
    x0, x1 = max(0, px - win), min(w, px + win)
    y0, y1 = max(0, py - win), min(h, py + win)
    sub = hsv[y0:y1, x0:x1].astype(int)
    dh = np.abs(sub[..., 0] - h0)
    dh = np.minimum(dh, 180 - dh)
    m = ((dh <= hue_tol) & (sub[..., 1] >= max(50, 0.45 * s0)) &
         (sub[..., 2] >= 0.35 * v0)).astype(np.uint8)
    m = _cv2.morphologyEx(m, _cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, lab, stats, cents = _cv2.connectedComponentsWithStats(m)
    if n <= 1:
        return None
    sx, sy = px - x0, py - y0
    k = int(lab[sy, sx])
    if k == 0:
        d = [np.hypot(cents[i][0] - sx, cents[i][1] - sy) for i in range(1, n)]
        i = int(np.argmin(d)) + 1
        if d[i - 1] > 25:
            return None
        k = i
    full = np.zeros((h, w), np.uint8)
    full[y0:y1, x0:x1] = (lab == k).astype(np.uint8)
    return full


def segment_reference(bgr, px, py, search=14, step=7):
    """segment_seed_color with a few nearby seeds: the detection centre often lands on a
    specular highlight / pale top face (low saturation), so try a small grid around it and
    keep the largest mask that contains a seed. Returns mask or None."""
    best = None
    for dy in range(-search, search + 1, step):
        for dx in range(-search, search + 1, step):
            m = segment_seed_color(bgr, px + dx, py + dy)
            if m is not None and (best is None or m.sum() > best.sum()):
                best = m
    return best


def project_pixels(cam_to_world, us, vs, depths_m):
    """Vectorised pixel+depth -> world xyz (N,3), same chain as _pixel_to_world."""
    us = np.asarray(us, float); vs = np.asarray(vs, float); d = np.asarray(depths_m, float)
    cam = np.stack([(us - STACK_CX) * d / STACK_FX, (vs - STACK_CY) * d / STACK_FY, d,
                    np.ones_like(d)], axis=0)
    return (cam_to_world @ cam)[:3].T


def object_and_ring_points(mask, depth_image, cam_to_world, ring_in=6, ring_out=18, near=35):
    """World points: on the colour mask, on the surface ring around it, and ALL valid points
    in a window around it (so a pale/specular top face the colour mask misses is still
    measured). Returns (obj_xyz, ring_xyz, near_xyz, stats)."""
    import cv2 as _cv2
    valid = (depth_image > 0.05) & (depth_image < 5.0)
    k_in = np.ones((2 * ring_in + 1,) * 2, np.uint8)
    k_out = np.ones((2 * ring_out + 1,) * 2, np.uint8)
    k_near = np.ones((2 * near + 1,) * 2, np.uint8)
    ring = (_cv2.dilate(mask, k_out) > 0) & ~(_cv2.dilate(mask, k_in) > 0)
    obj = (mask > 0)
    win = _cv2.dilate(mask, k_near) > 0

    def pts(sel):
        yy, xx = np.nonzero(sel & valid)
        if not len(xx):
            return np.zeros((0, 3))
        return project_pixels(cam_to_world, xx, yy, depth_image[yy, xx])
    o, r, n = pts(obj), pts(ring), pts(win)
    stats = {"mask_px": int(obj.sum()), "mask_valid_px": int(len(o)),
             "ring_valid_px": int(len(r)), "near_valid_px": int(len(n))}
    return o, r, n, stats


def stack_geometry_from_points(obj_xyz, ring_xyz, near_xyz=None,
                               near_r=STACK_MAX_R_M, above_m=0.010):
    """Reference top height, centre and support-surface height from 3D points.

    Colour points (obj_xyz) only LOCATE the object (xy centroid). The object's 3D extent is
    every nearby point (near_xyz) within near_r of that centroid that stands more than
    above_m above the support surface (median z of the ring) — so the top face counts even
    where it is too pale/specular for the colour mask."""
    if len(obj_xyz) < STACK_MIN_PTS:
        return {"ok": False, "reason": f"only {len(obj_xyz)} valid depth points on the reference"}
    if len(ring_xyz) < STACK_MIN_PTS:
        return {"ok": False, "reason": f"only {len(ring_xyz)} valid depth points around the reference"}
    table_z = float(np.median(ring_xyz[:, 2]))
    mx, my = float(np.median(obj_xyz[:, 0])), float(np.median(obj_xyz[:, 1]))
    pool = obj_xyz if near_xyz is None or not len(near_xyz) else np.vstack([obj_xyz, near_xyz])
    d = np.hypot(pool[:, 0] - mx, pool[:, 1] - my)
    body = pool[(d <= near_r) & (pool[:, 2] > table_z + above_m)]
    if len(body) < STACK_MIN_PTS:
        return {"ok": False, "reason": f"only {len(body)} points stand above the surface near the "
                f"reference (surface z {table_z:.3f})", "table_z": table_z}
    # A high percentile alone sits ABOVE the real top face by ~1-2 sigma of depth noise
    # (observed: release a few mm high). Use it only to find the top-face band, then take
    # the band's median, which is unbiased for a flat top face.
    rough = float(np.percentile(body[:, 2], STACK_TOP_PCT))
    top = body[body[:, 2] >= rough - STACK_TOP_BAND_M]
    top_z = float(np.median(top[:, 2]))
    ref_h = top_z - table_z
    cx, cy = float(np.median(top[:, 0])), float(np.median(top[:, 1]))
    rr = np.hypot(body[:, 0] - cx, body[:, 1] - cy)
    r = float(np.percentile(rr, 85)) if len(rr) >= 10 else STACK_DEFAULT_R_M
    if not (STACK_MIN_R_M <= r <= STACK_MAX_R_M):
        r = STACK_DEFAULT_R_M
    out = {"top_z": top_z, "table_z": table_z, "ref_h": ref_h, "ref_r": r, "cx": cx, "cy": cy,
           "n_obj": int(len(obj_xyz)), "n_ring": int(len(ring_xyz)), "n_body": int(len(body)),
           "n_top": int(len(top))}
    if not (STACK_MIN_H_M <= ref_h <= STACK_MAX_H_M):
        out.update(ok=False, reason=(f"reference height estimate {ref_h*1000:.0f}mm (top z "
                   f"{top_z:.3f} vs surface {table_z:.3f}) outside "
                   f"{STACK_MIN_H_M*1000:.0f}-{STACK_MAX_H_M*1000:.0f}mm"))
        return out
    out["ok"] = True
    return out


def stack_reach_correction(cx, cy):
    """Extra radial offset (m) for arm sag at long reach; see STACK_REACH_*."""
    reach = math.hypot(cx, cy)
    extra = min(max(0.0, STACK_REACH_GAIN * (reach - STACK_REACH_REF_M)), STACK_REACH_MAX_M)
    return reach, extra


def mask_width_m(mask, depth_image, obj_depth, py=None, near_tol_m=0.045, min_pts=3):
    """Object width in METRES from a colour mask (segment_reference) + per-pixel depth: each
    mask pixel with valid depth near the object's near face is projected to camera X with
    ITS OWN depth (the same projection the stacking geometry uses, which measured the
    28.6 mm demo cylinders correctly), and the width is the median over rows of the X extent.
    The 2D estimates (bbox px x one depth, mask px x one depth) read these cylinders as
    40-49 mm on hardware (2026-11-02). Returns (width_m, rows_used) or (None, rows_used)."""
    h, w = mask.shape[:2]
    if depth_image.shape[:2] != (h, w):
        return None, 0
    ys, xs = np.nonzero(mask)
    if ys.size == 0:
        return None, 0
    d = depth_image[ys, xs].astype(float)
    ok = np.isfinite(d) & (d > obj_depth - 0.015) & (d < obj_depth + near_tol_m)
    ys, xs, d = ys[ok], xs[ok], d[ok]
    if ys.size == 0:
        return None, 0
    cam_x = (xs - STACK_CX) * d / STACK_FX
    widths = []
    for y in np.unique(ys):
        if py is not None and abs(int(y) - py) > 40:
            continue
        row = cam_x[ys == y]
        if row.size >= min_pts:
            widths.append(float(row.max() - row.min()))
    if len(widths) < 3:
        return None, len(widths)
    widths.sort()
    return widths[len(widths) // 2], len(widths)


def compute_stack_target(geo, carried_h_m=None, grasp_z=None, x_cal=STACK_X_CAL):
    """Gripper targets so the CARRIED object's bottom rests on the reference's top face.

    The gripper point is NOT the carried object's centre: on hardware, picks grip these
    short cylinders ~26-31 mm above their base (logged pick z ~0.140-0.145 vs surface
    ~0.114), i.e. near the top. So the carried bottom hangs `bottom_offset` below the
    gripper, measured as (last grasp z - surface z), assuming the object was picked from the
    same surface level as the reference stands on. Without a usable grasp record the offset
    defaults to the FULL carried height (grip at the very top) — the collision-safe side:
    the object is released at most a few mm too high rather than pushed into the reference."""
    hc = carried_h_m if carried_h_m else geo["ref_h"]   # assume similar objects by default
    hc = min(max(hc, STACK_MIN_H_M), STACK_MAX_H_M)
    offset, source = hc, "default_full_height"
    if grasp_z is not None:
        o = float(grasp_z) - geo["table_z"]
        if 0.005 <= o <= hc + 0.01:
            offset, source = o, "last_pick"
    z_contact = max(geo["top_z"] + offset + STACK_Z_CAL, STACK_MIN_Z)
    reach, extra = stack_reach_correction(geo["cx"], geo["cy"])
    ux, uy = (geo["cx"] / reach, geo["cy"] / reach) if reach > 1e-6 else (1.0, 0.0)
    x = geo["cx"] + x_cal + extra * ux
    y = geo["cy"] + extra * uy
    return {
        "carried_h": hc, "bottom_offset": offset, "offset_source": source,
        "ref_reach": reach, "reach_correction": extra,
        "contact": [x, y, z_contact],
        "hover": [x, y, z_contact + STACK_HOVER_M],
        "release": [x, y, z_contact + STACK_RELEASE_CLEARANCE_M],
    }


class PlaceRefusal(RuntimeError):
    """A placement refused for a MEASURED reason. `kind` and `info` are published in the
    failed status so the agent can pick the right recovery instead of parsing the text."""

    def __init__(self, kind, message, **info):
        super().__init__(message)
        self.kind = kind
        self.info = info


def classify_reference_measurement(meas, seg, ref_depth_mm,
                                   min_body_pts=STACK_MIN_BODY_PTS,
                                   near_depth_mm=STACK_NEAR_DEPTH_MM):
    """Is the reference measurement good enough to stack on?

    Returns None when it is, else (kind, message, info):
      "too_close"          reference nearer than near_depth_mm (depth camera's weak range)
      "depth_coverage_low" the reference is at a normal range but too few of its pixels have
                           valid depth (2026-11-02: 42% / 20% / 7% valid at 224-244 mm with
                           the reference near the image centre, where the arm/carried object
                           can shadow the depth sensor). Backing off does not help.
    info always carries valid_depth_pct, n_body and the mask counts."""
    n_body = int(meas.get("n_body", 0))
    r = meas.get("ref_r")
    r_defaulted = (r is None or not (STACK_MIN_R_M <= r <= STACK_MAX_R_M)
                   or r == STACK_DEFAULT_R_M)
    if n_body >= min_body_pts and not r_defaulted:
        return None
    mask_px = int(seg.get("mask_px", 0))
    valid = int(seg.get("mask_valid_px", 0))
    pct = int(round(100.0 * valid / mask_px)) if mask_px > 0 else 0
    info = {"valid_depth_pct": pct, "n_body": n_body, "mask_px": mask_px,
            "mask_valid_px": valid, "radius_measurable": not r_defaulted}
    tail = f"{n_body} depth points on the reference body (need {min_body_pts})" + \
        ("" if not r_defaulted else ", radius not measurable")
    if ref_depth_mm is not None and ref_depth_mm < near_depth_mm:
        return ("too_close",
                f"stack target too close to measure: reference depth {ref_depth_mm} mm; {tail}",
                info)
    return ("depth_coverage_low",
            f"depth coverage on the reference is too sparse: only {pct}% of its pixels have "
            f"valid depth; {tail}; reference depth {ref_depth_mm} mm is NOT too close",
            info)


def refine_release_joints(joints, want_xyz, fk_pose, span=STACK_REFINE_SPAN_DEG,
                          xy_tol=STACK_REFINE_XY_TOL_M, pitch_tol=STACK_REFINE_PITCH_TOL_RAD,
                          good_z=0.001, max_s=STACK_REFINE_MAX_S, clock=time.time):
    """Hit the release height with the whole-degree servos.

    The servos take integer degrees, so the commanded joints land a few mm off the IK
    target (2026-11-02: a release 3.6 mm off the wanted height was refused, limit 3 mm).
    Search +-span degrees on joints 2-4 (indexes 1..3) of the integer command and keep the
    combination whose FORWARD-KINEMATICS height is closest to the wanted one, as long as
    the gripper xy stays within xy_tol (or no worse than the start) and its pitch within
    pitch_tol of the start's (same arm configuration, a true vertical drop).

    fk_pose(joints) -> (x, y, z, pitch) or None. Returns (joints, pose, evaluated) where
    pose is the FK pose of the returned joints (None when FK was unavailable)."""
    base = fk_pose(joints)
    if base is None:
        return list(joints), None, 0
    wx, wy, wz = want_xyz
    base_xy_err = ((base[0] - wx) ** 2 + (base[1] - wy) ** 2) ** 0.5
    xy_limit = max(xy_tol, base_xy_err + 0.0005)
    best_err, best_j, best_pose = abs(base[2] - wz), list(joints), base
    evaluated = 0
    t0 = clock()
    rng = range(-span, span + 1)
    for d2 in rng:
        for d3 in rng:
            for d4 in rng:
                if best_err <= good_z or clock() - t0 > max_s:
                    return best_j, best_pose, evaluated
                if d2 == d3 == d4 == 0:
                    continue
                cand = list(joints)
                cand[1] += d2
                cand[2] += d3
                cand[3] += d4
                if any(c <= 1 or c >= 179 for c in cand[1:4]) or cand[3] > 90:
                    continue
                pose = fk_pose(cand)
                evaluated += 1
                if pose is None:
                    continue
                if ((pose[0] - wx) ** 2 + (pose[1] - wy) ** 2) ** 0.5 > xy_limit:
                    continue
                if abs(pose[3] - base[3]) > pitch_tol:
                    continue
                err = abs(pose[2] - wz)
                if err < best_err - 1e-6:
                    best_err, best_j, best_pose = err, cand, pose
    return best_j, best_pose, evaluated


def render_depth_diag(frame_bgr, depth_image, mask, px, py, half=100, quality=70,
                      max_bytes=60000):
    """Small 3-panel JPEG explaining a refused placement, or None.

    Panels (each 2*half px square, centred on the reference pixel):
      1 colour crop with the colour-mask outline and the % of mask pixels with valid depth
      2 depth heat map (blue near .. red far), invalid depth in black
      3 mask pixels: green = valid depth, red = NO depth; grey = valid depth outside the mask
    Sent in the failed status so the episode records WHY the measurement was sparse."""
    try:
        h, w = depth_image.shape[:2]
        side = 2 * half
        x0 = max(0, min(w - side, int(px) - half)) if w >= side else 0
        y0 = max(0, min(h - side, int(py) - half)) if h >= side else 0
        x1, y1 = min(w, x0 + side), min(h, y0 + side)
        col = np.ascontiguousarray(frame_bgr[y0:y1, x0:x1]).copy()
        m = mask[y0:y1, x0:x1] > 0
        d = depth_image[y0:y1, x0:x1]
        valid = (d > 0.05) & (d < 5.0)
        cnts, _ = cv2.findContours(m.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(col, cnts, -1, (0, 255, 255), 1)
        cv2.circle(col, (int(px) - x0, int(py) - y0), 3, (255, 255, 255), -1)
        n_mask = int(m.sum())
        pct = int(round(100.0 * int((m & valid).sum()) / n_mask)) if n_mask else 0
        cv2.putText(col, f"valid depth {pct}%", (4, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                    (255, 255, 255), 1, cv2.LINE_AA)
        dn = np.clip((np.nan_to_num(d) - 0.15) / 0.30, 0.0, 1.0)
        heat = cv2.applyColorMap((dn * 255).astype(np.uint8), cv2.COLORMAP_JET)
        heat[~valid] = 0
        cv2.putText(heat, "depth (black = none)", (4, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                    (255, 255, 255), 1, cv2.LINE_AA)
        cover = np.zeros(col.shape, np.uint8)
        cover[valid & ~m] = (70, 70, 70)
        cover[m & valid] = (0, 200, 0)
        cover[m & ~valid] = (0, 0, 220)
        cv2.putText(cover, "mask: green=depth red=none", (4, 14), cv2.FONT_HERSHEY_SIMPLEX,
                    0.4, (255, 255, 255), 1, cv2.LINE_AA)
        img = np.hstack([col, heat, cover])
        for q in (quality, 50, 35):
            ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), q])
            if ok and len(buf) <= max_bytes:
                return bytes(buf)
    except Exception as e:  # noqa: BLE001  (diagnostics must never break a placement report)
        print(f"PLACE_AT: depth diagnostic render failed: {e}", flush=True)
    return None


def ros_node_thread(mqtt_listener):
    """ROS 2 node: subscribes to camera+depth, executes MQTT commands."""
    global latest_frame, latest_depth
    import rclpy
    from rclpy.node import Node
    from sensor_msgs.msg import Image, Imu, LaserScan
    from geometry_msgs.msg import Twist
    from nav_msgs.msg import Odometry
    from arm_msgs.msg import ArmJoints, ArmJoint
    from arm_interface.msg import AprilTagInfo, CurJoints
    from std_msgs.msg import Int16, Bool

    rclpy.init()

    class GuardedCmdVel:
        """Wraps the cmd_vel publisher: EVERY velocity command (agent, joystick, approach,
        drive_to, pick/place base moves) goes through robot_safety.MotionGuard, which
        clamps speeds and turns a translation toward an obstacle (or with no fresh lidar)
        into a stop. The ROS node's safety tick also stops motion that becomes unsafe."""

        def __init__(self, pub, guard, on_block):
            self._pub = pub
            self.guard = guard
            self._on_block = on_block
            self._lock = threading.Lock()
            self.last_nonzero = None      # (vx, vy, wz, t) of the motion currently commanded
            self.last_block = None        # (t, reason) of the latest safety stop

        def _raw(self, vx=0.0, vy=0.0, wz=0.0):
            out = Twist()
            out.linear.x, out.linear.y, out.angular.z = float(vx), float(vy), float(wz)
            self._pub.publish(out)

        def publish(self, msg):
            vx, vy, wz, reason = self.guard.check(msg.linear.x, msg.linear.y, msg.angular.z)
            self._raw(vx, vy, wz)
            now = time.time()
            with self._lock:
                if reason:
                    self.last_block = (now, reason)
                    self.last_nonzero = None
                elif max(abs(vx), abs(vy), abs(wz)) > robot_safety.LINEAR_EPS:
                    self.last_nonzero = (vx, vy, wz, now)
                else:
                    self.last_nonzero = None
            if reason:
                self._on_block(reason)

        def stop(self, reason):
            """Safety stop: zero velocity now and record why."""
            for _ in range(2):
                self._raw()
            with self._lock:
                self.last_nonzero = None
                self.last_block = (time.time(), reason)
            self._on_block(reason)

        def blocked_since(self, t0):
            """Reason of a safety stop at or after t0, else None."""
            with self._lock:
                b = self.last_block
            return b[1] if b and b[0] >= t0 else None

    class RobotNode(Node):
        # Carrying state mirrored to a tmpfs flag so tools outside this process (the
        # robot updater, auto-heal-update) can refuse to restart the service while an
        # object is gripped — a restart forgets the state and placement then refuses.
        _CARRYING_FLAG = "/dev/shm/auto-heal-carrying"  # nosec B108 - fixed path the updater checks; holds no data

        @property
        def _carrying(self):
            return getattr(self, "_carrying_state", False)

        @_carrying.setter
        def _carrying(self, value):
            self._carrying_state = bool(value)
            try:
                if self._carrying_state:
                    with open(self._CARRYING_FLAG, "w") as f:
                        f.write(str(time.time()))
                elif os.path.exists(self._CARRYING_FLAG):
                    os.remove(self._CARRYING_FLAG)
            except OSError as e:
                print(f"carrying flag update failed: {e}", flush=True)

        def __init__(self):
            super().__init__('gst_webrtc_master')
            # Subscribers
            self.create_subscription(Image, '/camera/color/image_raw', self.on_image, 1)
            self.create_subscription(Image, '/camera/depth/image_raw', self.on_depth, 1)
            self.create_subscription(Odometry, '/odom_raw', self.on_odom, 10)
            self.create_subscription(Imu, '/imu/data_raw', self.on_imu, 20)
            # Robot-side safety: own lidar copy for the motion gate (works with no network).
            self.safety = robot_safety.MotionGuard()
            self.create_subscription(LaserScan, '/scan0', lambda m: self.on_scan('scan0', m), 10)
            self.create_subscription(LaserScan, '/scan1', lambda m: self.on_scan('scan1', m), 10)
            self._joystick_until = None    # dead-man deadline of an open-ended joystick drive
            self._last_block_log = 0.0
            self.drive_cal = load_drive_calibration()
            self._drive_cancel = threading.Event()
            self._drive_thread = None
            self._drive_timer = None

            # Publishers
            self.cmd_vel_pub = GuardedCmdVel(self.create_publisher(Twist, 'cmd_vel', 1),
                                             self.safety, self._on_safety_block)
            cfg = self.safety.cfg
            print(f"SAFETY: robot motion guard on: lidar_gate={cfg['lidar_gate']} "
                  f"stop_margin={cfg['stop_margin_m']} m + v*{cfg['stop_time_s']} s, "
                  f"max {cfg['max_linear_mps']} m/s / {cfg['max_angular_rps']} rad/s, "
                  f"dead man {cfg['deadman_s']} s", flush=True)
            if not cfg["lidar_gate"]:
                print("SAFETY: WARNING — the robot-side lidar gate is DISABLED in "
                      f"{robot_safety.CONFIG_PATH}", flush=True)
            self.pub_arm_joints = self.create_publisher(ArmJoints, 'arm6_joints', 10)
            self.pos_info_pub = self.create_publisher(AprilTagInfo, 'PosInfo', 1)
            self.pub_cur_joints = self.create_publisher(CurJoints, 'Curjoints', 1)
            self.pub_joint5 = self.create_publisher(Int16, 'set_joint5', 10)
            self.pub_grasp_done = self.create_publisher(Bool, 'grasp_done', 10)
            self.pub_single_joint = self.create_publisher(ArmJoint, 'arm_joint', 10)

            # IK/FK Service client
            from arm_interface.srv import ArmKinemarics
            self.ik_client = self.create_client(ArmKinemarics, 'get_kinemarics')

            # State
            self.mqtt = mqtt_listener
            self.move_active = False
            self._move_started = False
            self.target_distance = 250  # mm — arm IK needs ~250mm clearance
            self.grasp_init_joints = [90, 120, 0, 0, 90, 0]
            self._arm_joints = list(self.grasp_init_joints)

            # --- Arm safety state (prevents driving with the arm extended) ---
            # _arm_deployed: True whenever the arm has been commanded to a reaching
            #   pose (pick target, lowered, etc.) and has NOT been returned to a
            #   travel-safe pose. Driving/turning in this state swings the extended
            #   arm through the scene and knocks objects over.
            # _carrying: True between a successful 'hold' and the next release/place,
            #   i.e. an object is gripped. Retracting to init would drop it, so the
            #   carry pose is used as the travel pose instead.
            self._arm_deployed = False
            self._carrying = False
            # Outcome of the most recent pick attempt. 'hold' is refused unless this is
            # True, so a mis-sequenced command cannot close the gripper on empty air
            # after a needs_closer/failed pick (which retracts the arm).
            self._last_pick_ok = False
            # Travel poses: arm tucked up, safe to drive.
            self.travel_joints = [90, 130, 0, 5, 90, 0]        # empty gripper
            self.carry_travel_joints = [90, 180, 0, 0, 90, 140]  # gripper closed on object

            # Timer for command processing (10Hz)
            self.create_timer(0.1, self.process_commands)
            # Safety watchdog (10 Hz): lidar re-check of the motion in progress, dead man,
            # MQTT loss, stale commands.
            self.create_timer(0.1, self._safety_tick)
            self.get_logger().info('WebRTC Master ROS node ready')

        def on_image(self, msg):
            global latest_frame
            # Use the message's OWN dimensions, not the hardcoded 640x480. The camera
            # can intermittently publish a different resolution; a hardcoded reshape then
            # raises ValueError inside the rclpy callback, which propagates out of
            # rclpy.spin and KILLS the entire ROS node thread — after which no depth,
            # odom, or arm commands are processed while MQTT still logs them (observed:
            # "cannot reshape array of size ... into shape (480,640)"). Guard the reshape
            # and skip a malformed frame instead of crashing.
            try:
                h = msg.height or HEIGHT
                w = msg.width or WIDTH
                buf = np.frombuffer(msg.data, dtype=np.uint8)
                if buf.size != h * w * 3:
                    print(f"on_image: unexpected RGB size {buf.size} for {w}x{h}; skipping frame", flush=True)
                    return
                frame = buf.reshape(h, w, 3)
            except Exception as e:
                print(f"on_image: bad frame skipped ({e})", flush=True)
                return
            with frame_lock:
                latest_frame = frame.copy()

        def on_depth(self, msg):
            global latest_depth
            # Guard against a wrong-sized / mis-encoded depth frame crashing the ROS
            # spin thread (see on_image). Use msg.height/msg.width and verify the buffer
            # size matches before reshaping; skip the frame otherwise. A crash here was
            # the root cause of intermittent, geometry-independent grasp misses: when a
            # malformed depth frame killed the node, picks ran on stale/absent depth.
            try:
                h = msg.height or HEIGHT
                w = msg.width or WIDTH
                with depth_lock:
                    if msg.encoding == '32FC1':
                        buf = np.frombuffer(msg.data, dtype=np.float32)
                        if buf.size != h * w:
                            print(f"on_depth: unexpected 32FC1 size {buf.size} for {w}x{h}; skipping", flush=True)
                            return
                        latest_depth = buf.reshape(h, w)
                    elif msg.encoding == '16UC1':
                        buf = np.frombuffer(msg.data, dtype=np.uint16)
                        if buf.size != h * w:
                            print(f"on_depth: unexpected 16UC1 size {buf.size} for {w}x{h}; skipping", flush=True)
                            return
                        latest_depth = buf.reshape(h, w).astype(np.float32) / 1000.0
            except Exception as e:
                print(f"on_depth: bad frame skipped ({e})", flush=True)
                return

        def on_odom(self, msg):
            global latest_odom, latest_odom_pose
            p = msg.pose.pose.position
            q = msg.pose.pose.orientation
            yaw = math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))
            with odom_lock:
                latest_odom = (p.x, p.y)
                latest_odom_pose = (p.x, p.y, yaw, time.time())

        def on_scan(self, sensor, msg):
            try:
                self.safety.update_scan(sensor, msg.ranges, msg.angle_min, msg.angle_increment)
            except Exception as e:  # noqa: BLE001
                print(f"SAFETY: bad {sensor} scan skipped ({e})", flush=True)

        def _on_safety_block(self, reason):
            """A velocity command was refused or a motion was stopped for safety: cancel
            the drive in progress and report it (rate-limited)."""
            self._drive_cancel.set()
            self._joystick_until = None
            now = time.time()
            if now - self._last_block_log < 1.0:
                return
            self._last_block_log = now
            print(f"SAFETY STOP: {reason}", flush=True)
            if self.mqtt.connected:
                self.mqtt.publish(MQTT_SAFETY_EVENT_TOPIC, {
                    "event": "safety_stop", "reason": reason, "robot_tx_ms": int(now * 1000)})

        def _safety_tick(self):
            pub = self.cmd_vel_pub
            cur = pub.last_nonzero
            if cur is None:
                return
            vx, vy, wz, t = cur
            now = time.time()
            if not self.mqtt.connected:
                pub.stop("MQTT disconnected: motion stopped")
                return
            if self._joystick_until is not None and now > self._joystick_until:
                pub.stop(f"dead man: joystick drive not refreshed within "
                         f"{self.safety.cfg['deadman_s']} s")
                return
            if now - t > self.safety.cfg["stale_cmd_s"]:
                pub.stop(f"stale velocity command ({now - t:.1f} s without a refresh)")
                return
            _, _, _, reason = self.safety.check(vx, vy, wz)
            if reason:
                pub.stop(reason)

        def on_imu(self, msg):
            """Integrate gyro z into a heading (rad). Only differences over one move are
            used, so drift over a few seconds is negligible."""
            global latest_imu_yaw
            now = time.time()
            gz = float(msg.angular_velocity.z)
            with odom_lock:
                if latest_imu_yaw is None:
                    latest_imu_yaw = (0.0, now)
                    return
                yaw, t = latest_imu_yaw
                dt = now - t
                if 0 < dt < 0.5:          # skip gaps (bus stall) instead of integrating them
                    yaw += gz * dt
                latest_imu_yaw = (yaw, now)

        def process_commands(self):
            """Check MQTT for pending commands and execute."""
            # Move command
            move_target = self.mqtt.get_move_target()
            if move_target:
                self.start_move(move_target)

            # Execute ongoing move
            if self.move_active:
                self.execute_move()

            # Drive command (manual joystick, timed, or closed-loop drive_to)
            drive_cmd = self.mqtt.get_drive_command()
            if drive_cmd:
                self.handle_drive(drive_cmd)

            # Arm command
            arm_req = self.mqtt.get_arm_command()
            if arm_req:
                arm_cmd, arm_cid, arm_rx, arm_pan = arm_req
                if self.mqtt.pick_busy and arm_cmd not in ('hold', 'lift', 'release', 'place', 'place_left', 'place_right'):
                    print(f"ARM: ignoring '{arm_cmd}' — pick in progress", flush=True)
                    self._arm_status(arm_cid, arm_cmd, "arm_ignored_pick_busy", arm_rx)
                else:
                    self.execute_arm(arm_cmd, arm_cid, arm_rx, arm_pan)

            # Grasp command
            grasp_payload = self.mqtt.get_grasp_requested()
            if grasp_payload:
                if self.mqtt.pick_busy:
                    print("PICK: ignoring — previous pick still in progress", flush=True)
                else:
                    threading.Thread(target=self.execute_grasp, args=(grasp_payload,), daemon=True).start()

            # Targeted placement (relative to a reference object)
            place_at = self.mqtt.get_place_at_request()
            if place_at:
                if self.mqtt.pick_busy:
                    print("PLACE_AT: ignoring — pick in progress", flush=True)
                else:
                    threading.Thread(target=self.execute_place_at, args=(place_at,), daemon=True).start()

            # MoveIt joints
            moveit_cmd = self.mqtt.get_moveit_joints()
            if moveit_cmd:
                self.handle_moveit_joints(moveit_cmd)

            # Depth request
            depth_req = self.mqtt.get_depth_request()
            if depth_req:
                self.handle_depth_request(depth_req)

        # --- Move Logic (iterative small moves with depth re-check) ---

        def start_move(self, target):
            """Start iterative movement toward target object."""
            # Run in a thread to avoid blocking the timer
            threading.Thread(target=self._iterative_move, args=(target,), daemon=True).start()

        def _iterative_move(self, target):
            """Move toward object using PID-controlled depth approach.
            
            Continuously reads depth at the target pixel, computes a velocity
            proportional to the distance error, and drives until within tolerance
            of target_distance (250mm). Based on color_recognize.py's approach loop.
            
            Steps:
            1. Turn toward object (align heading)
            2. PID loop: read depth → compute velocity → drive → repeat
            3. Stop when within tolerance of target distance
            4. Publish status with final measured distance
            """
            from geometry_msgs.msg import Twist

            cx, cy = int(target['center'][0]), int(target['center'][1])
            label = target['label']

            # PID gains — conservative to prevent overshoot
            # Lower Kp than color_recognize.py (0.3 vs 0.5) since we only get one shot
            Kp = 0.5 / 1000.0
            Ki = 0.0
            Kd = 0.15 / 1000.0
            prev_error = 0.0
            integral = 0.0
            
            max_speed = 0.06  # m/s — slow to prevent pushing objects
            # m/s — floor to keep the mecanum wheels rolling. 0.025 stalled on 2026-11-02 (4 mm
            # in 1 s) and the approach 'converged' 17 mm short only because the readings
            # stopped changing; the drive calibration also found ~0.03 the stall floor.
            min_drive_speed = 0.032
            decel_distance_mm = 80  # start slowing down within this range
            # Stop distance is measured as CAMERA depth, but reachability depends on the
            # target's position in the ARM/world frame, which is consistently larger
            # because the camera sits forward of the arm base. Observed pairs:
            #   camera 245mm (py=352) -> world x 292mm  -> IK clean
            #   camera 268mm (py=242) -> world x 348mm  -> IK clamped 11 deg (missed)
            #   camera 270mm (py=230) -> world x 354mm  -> IK clamped 7 deg  (missed)
            # The offset grows the higher the object sits in frame. Stopping at 250mm
            # therefore put the world target ~350mm out — beyond the ~310mm envelope.
            # 215mm keeps the world target near 290-300mm across the observed range.
            target_dist_mm = 215
            # Stop within 12 mm (was 20: approaches stopped 13-17 mm short, which put the
            # grasp point beyond reach and needed a base creep at pick time).
            tolerance_mm = 12
            max_iterations = 80  # safety: 80 * 0.1s = 8s max
            min_valid_depth_mm = 100  # closer than this is unreliable

            print(f"Move: PID approach to '{label}' at pixel ({cx},{cy}), target={target_dist_mm}mm", flush=True)

            # Capture the object's colour signature BEFORE moving, while the supplied
            # pixel/bbox is still valid. During the approach we re-locate the object in
            # each frame instead of trusting this stale pixel.
            track_sig = self._object_color_sig(target.get('bbox'))
            if track_sig:
                print("Move: object re-tracking enabled (colour signature captured)", flush=True)
            else:
                print("Move: WARNING — no colour signature; falling back to fixed pixel", flush=True)

            # --- Step 0: Arm safety ---
            # Retract before turning/driving. A pick attempt (including one that
            # returned needs_closer) leaves the arm extended; turning with it out
            # sweeps it through the scene and knocks objects over.
            self._ensure_safe_to_drive(reason=f"move to {label}")

            # --- Step 1: Strafe to CENTRE the object before approaching ---
            # Grasp depth-sampling and the pixel->world transform are only reliable when
            # the object is near the frame CENTRE. Off to the edge, the depth window
            # balloons (observed 27-35mm centred vs 65-213mm at the edge — it starts
            # spanning the background behind the object) and the transform error grows,
            # so the arm reaches to the wrong place and the gripper closes on air. The
            # old heuristic skipped centring for anything in 80..560 and let arm1 absorb
            # the offset at grasp — that is exactly what pushed grasps to the unreliable
            # edge regime. Instead, mecanum-STRAFE (translate, camera stays square) until
            # the object is within CENTER_BAND px of centre, then approach.
            CENTER_X = WIDTH // 2            # 320
            CENTER_BAND = 60                 # px: good grasp regime is |cx-320| <= 60
            STRAFE_BURST_S = 0.35            # one short translate per correction
            for _c in range(6):              # bounded: never strafe forever
                # Re-locate the object live (colour sig), else fall back to detection cx.
                rc = self._retrack_object(track_sig, last_center=(cx, cy),
                                          search_radius=160) if track_sig else None
                live_cx = rc[0] if rc else cx
                err = live_cx - CENTER_X
                if abs(err) <= CENTER_BAND:
                    print(f"Move: object centred at cx={live_cx} (|err|={abs(err)}<= {CENTER_BAND}); "
                          f"proceeding to approach.", flush=True)
                    cx = live_cx
                    break
                # Object LEFT of centre (err<0, cx<320) -> strafe LEFT moves objects
                # RIGHT in frame (cx increases) toward centre. Object RIGHT of centre
                # (err>0) -> strafe RIGHT. (left: linear.y=+; right: linear.y=-.)
                sdir = 'left' if err < 0 else 'right'
                burst = min(STRAFE_BURST_S * (abs(err) / 160.0 + 0.5), STRAFE_BURST_S)
                print(f"Move: object off-centre at cx={live_cx} (err={err:+d}); "
                      f"strafing {sdir} {burst:.2f}s to centre it.", flush=True)
                self._ensure_safe_to_drive(reason="strafe to centre object")
                v = Twist()
                v.linear.y = 0.15 if sdir == 'left' else -0.15
                self.cmd_vel_pub.publish(v)
                time.sleep(burst)
                self.cmd_vel_pub.publish(Twist())
                time.sleep(0.4)              # let the image settle before re-checking
                cx = live_cx

            # --- Step 1b: (legacy) turn only if STILL outside the arm's lateral reach ---
            # After strafing, the object should be centred; this remains only as a guard
            # for the rare case the strafe could not centre it (e.g. against a wall).
            ARM_REACH_X_MIN = 80
            ARM_REACH_X_MAX = WIDTH - 80   # 560 on a 640-wide frame
            error_x = cx - (WIDTH // 2)
            within_arm_lateral_reach = ARM_REACH_X_MIN <= cx <= ARM_REACH_X_MAX
            if abs(error_x) > 30 and not within_arm_lateral_reach:
                turn_speed = -0.25 if error_x > 0 else 0.25
                turn_time = min(abs(error_x) / 320.0 * 0.5, 0.8)
                vel = Twist()
                vel.angular.z = float(turn_speed)
                self.cmd_vel_pub.publish(vel)
                time.sleep(turn_time)
                self.cmd_vel_pub.publish(Twist())
                time.sleep(0.3)

            # --- Step 2: PID approach loop ---
            final_distance_mm = None
            consecutive_close = 0  # require multiple readings within tolerance
            prev_distance_mm = None  # for jump detection
            lost_frames = 0  # consecutive frames where re-tracking failed
            initial_depth_mm = None  # first valid depth — baseline for odom-backed convergence

            # --- Hard safety limits -------------------------------------------------
            # The approach must never plough forward on a depth reading that does not
            # correspond to the target. Observed failure: depth reported 601mm for an
            # object that was actually close, so the loop drove at full speed for the
            # entire 8s window (~48cm) and pushed every object off the platform.
            # These limits bound the damage no matter WHY the depth was wrong. Odometry
            # (below) enforces this against REAL wheel travel, so a bad first depth
            # reading can't plough further than this — a legitimate approach from a
            # sensible start distance needs well under this.
            MAX_TRAVEL_MM = 220      # total forward travel allowed in one approach (odom-enforced)
            DIVERGE_MM = 100         # distance growth vs best that counts as diverging
            DIVERGE_FRAMES = 5       # consecutive diverging frames before aborting
            # Unconditional proximity floor: if ANYTHING in the forward path is closer
            # than this we stop, regardless of what the target pixel's depth claims.
            # Must sit below target_dist_mm so a normal approach can still reach target.
            SAFE_STOP_MM = 170
            travel_mm = 0.0
            best_distance_mm = None  # closest reading seen so far
            diverging_frames = 0
            abort_reason = None
            prev_area = None

            # --- Odometry-bounded approach --------------------------------------------
            # Wheel odometry (/odom_raw) measures how far the base ACTUALLY moved. The
            # camera-depth PID is unreliable on small objects at range (it drove 264mm
            # into the platform chasing a bad reading). Odometry gives an independent,
            # depth-free bound: from the FIRST valid depth we know roughly how far we
            # should travel (initial_depth - target); we never drive more than that plus
            # a margin, nor more than MAX_TRAVEL_MM, regardless of what depth later says.
            # (Mecanum odometry drifts, so it is used as a BOUND, not absolute truth.)
            def _odom_xy():
                with odom_lock:
                    return latest_odom
            odom_start = _odom_xy()
            odom_travel_mm = 0.0

            # --- Camera-follow (Option A) --------------------------------------------
            # A floor-level object slides toward the BOTTOM of the frame as the robot
            # closes in, and exits the field of view before the base reaches the
            # target distance — the approach then aborts as "object_lost" / never
            # converges (observed: blue cylinder on the floor, stopped at 275mm,
            # converged:false). To keep a low object in view we tilt the camera DOWN
            # (joint4, same DOF as the camera_down primitive) whenever the re-tracked
            # object drops into the lower band of the frame. The starting tilt is
            # restored when the approach ends so table-height picks are unaffected.
            CAM_TILT_JOINT = 3            # self._arm_joints index for camera pitch (joint4)
            CAM_TILT_MIN = -45            # clamp (same as camera_down)
            CAM_TILT_STEP = 6             # degrees per nudge
            CAM_LOW_BAND = int(HEIGHT * 0.72)   # cy below this = object is low in frame
            # Baseline camera tilt for the approach. Pin to 0 (the pick's init-pose
            # joint4) rather than whatever leftover tilt a prior approach left behind,
            # so (a) the follow always starts from the pick-consistent geometry and
            # (b) the restore/neutral-tilt re-reads correct to the SAME pose the pick
            # uses. A stale non-zero baseline previously made the "restore" land at
            # -10 and left depth mismatched.
            cam_tilt_start = 0
            if int(self._arm_joints[CAM_TILT_JOINT]) != cam_tilt_start:
                self._arm_joints[CAM_TILT_JOINT] = cam_tilt_start
                self._publish_arm_pose(self._arm_joints, move_time=300)
                time.sleep(0.3)
            cam_tilt_cur = cam_tilt_start
            cam_follow_moves = 0
            approach_t0 = time.time()

            for i in range(max_iterations):
                with depth_lock:
                    depth_image = latest_depth

                if depth_image is None:
                    time.sleep(0.1)
                    continue

                # --- Unconditional safety: is something already close in front? ---
                # IMPORTANT: _min_forward_depth returns the closest thing in the central
                # band — which, when the TARGET object is right in front, IS the target
                # itself. We must not treat the target as a collision obstacle: a cylinder
                # placed ~0.17 m away reads 168mm here while the target pixel also reads
                # ~172mm, and a naive floor aborts every approach (obstacle_too_close) even
                # though the only thing ahead is the object we are trying to reach. So the
                # floor fires ONLY when something is MEANINGFULLY CLOSER than the target —
                # i.e. a real obstacle BETWEEN the robot and the target. If min_fwd is at
                # (or beyond) the target depth, that close reading is the target, and we
                # stop the approach as "arrived close enough" rather than a safety abort,
                # so the pick can grasp instead of the run thrashing.
                min_fwd = self._min_forward_depth(depth_image)
                tgt_depth = self._read_depth_at(cx, cy, depth_image)
                if min_fwd is not None and min_fwd < SAFE_STOP_MM:
                    OBSTACLE_MARGIN_MM = 40  # min_fwd must be this much closer than target
                    target_is_the_close_thing = (
                        tgt_depth is not None and min_fwd >= (tgt_depth - OBSTACLE_MARGIN_MM)
                    )
                    if target_is_the_close_thing:
                        # The close reading is the target, not an obstacle. We are already
                        # at (or inside) grasp range — stop here and report the measured
                        # distance so the pick can proceed, instead of a safety abort.
                        print(f"Move: target is close ({min_fwd}mm fwd ~ target "
                              f"{tgt_depth}mm) — within grasp range, stopping to grasp "
                              f"(not an obstacle).", flush=True)
                        self.cmd_vel_pub.publish(Twist())
                        final_distance_mm = tgt_depth
                        if initial_depth_mm is None:
                            initial_depth_mm = tgt_depth
                        break
                    print(f"Move: ABORT — obstacle {min_fwd}mm ahead (< {SAFE_STOP_MM}mm "
                          f"safety floor), closer than target ({tgt_depth}mm). "
                          f"Stopping before contact.",
                          flush=True)
                    self.cmd_vel_pub.publish(Twist())
                    abort_reason = "obstacle_too_close"
                    break

                # Re-locate the object in the CURRENT frame. The robot has been turning
                # and driving, so the original pixel no longer points at the object.
                if track_sig:
                    found = self._retrack_object(track_sig, last_center=(cx, cy))
                    if found:
                        cx, cy = found
                        lost_frames = 0
                        # Camera-follow: keep a low object in frame by tilting the
                        # camera down as it drifts toward the bottom edge. Only tilt
                        # while there is headroom; restored after the approach.
                        if cy > CAM_LOW_BAND and cam_tilt_cur > CAM_TILT_MIN:
                            cam_tilt_cur = max(CAM_TILT_MIN, cam_tilt_cur - CAM_TILT_STEP)
                            self._arm_joints[CAM_TILT_JOINT] = cam_tilt_cur
                            self._publish_arm_pose(self._arm_joints, move_time=250)
                            cam_follow_moves += 1
                            print(f"Move: camera-follow tilt down -> joint4={cam_tilt_cur} "
                                  f"(object low at cy={cy})", flush=True)
                            # Let the servo settle and the frame refresh before the
                            # next depth/track reading, so we track the moved view.
                            time.sleep(0.2)
                    else:
                        lost_frames += 1
                        if lost_frames >= 15:
                            # Object has not been seen for ~1.5s — stop rather than
                            # driving blind toward a stale pixel.
                            print(f"Move: object lost for {lost_frames} frames — stopping", flush=True)
                            self.cmd_vel_pub.publish(Twist())
                            abort_reason = "object_lost"
                            break
                        self.cmd_vel_pub.publish(Twist())
                        time.sleep(0.1)
                        continue

                distance_mm = self._read_depth_at(cx, cy, depth_image)

                if distance_mm is None or distance_mm < min_valid_depth_mm:
                    # Invalid reading — stop and retry
                    self.cmd_vel_pub.publish(Twist())
                    time.sleep(0.1)
                    continue

                # Baseline for the odom-backed convergence guard: remember how far the
                # object was when we FIRST got a valid depth. If we later "converge" on a
                # much smaller depth without the wheels having actually travelled roughly
                # (initial - target), the depth came from a distractor/stale pixel, not a
                # real arrival — see the convergence block below.
                if initial_depth_mm is None:
                    initial_depth_mm = distance_mm

                # --- Odometry: measure ACTUAL wheel travel (independent of the noisy
                # depth pixel). Used only as the HARD safety cap below — NOT as a
                # "we're done" signal, because a budget from one noisy first depth can
                # stop the approach short and leave the object beyond grasp range.
                # Convergence is decided by the depth PID (target/overshoot); the
                # reach-envelope gate in the pick refuses a too-far grasp regardless.
                cur = _odom_xy()
                if odom_start and cur:
                    dxo = (cur[0] - odom_start[0]) * 1000.0
                    dyo = (cur[1] - odom_start[1]) * 1000.0
                    odom_travel_mm = (dxo * dxo + dyo * dyo) ** 0.5

                # CONTRADICTION CHECK: if the object is visibly growing (we are getting
                # closer) while the measured depth is growing too, the depth is not
                # describing the target. Trust neither and stop.
                area = getattr(self, "_last_track_area", None)
                if (prev_area and area and prev_distance_mm
                        and area > prev_area * 1.4
                        and distance_mm > prev_distance_mm + 60):
                    print(f"Move: ABORT — object appears larger (area {prev_area:.0f}->{area:.0f}) "
                          f"but depth increased ({prev_distance_mm}->{distance_mm}mm). Depth does "
                          f"not match the target.", flush=True)
                    self.cmd_vel_pub.publish(Twist())
                    abort_reason = "depth_contradiction"
                    break
                prev_area = area if area else prev_area

                # DIVERGENCE CHECK: distance should shrink as we drive forward. If it
                # keeps growing relative to the best reading, we are chasing something
                # that is not the object.
                if best_distance_mm is None or distance_mm < best_distance_mm:
                    best_distance_mm = distance_mm
                    diverging_frames = 0
                elif distance_mm > best_distance_mm + DIVERGE_MM:
                    diverging_frames += 1
                    if diverging_frames >= DIVERGE_FRAMES:
                        print(f"Move: ABORT — distance diverging (best={best_distance_mm}mm, "
                              f"now={distance_mm}mm). Not approaching the target.", flush=True)
                        self.cmd_vel_pub.publish(Twist())
                        abort_reason = "diverging"
                        break
                else:
                    diverging_frames = 0

                # JUMP DETECTION: if depth suddenly increases by >100mm,
                # the object has left the pixel (now reading background).
                # Stop immediately — we're likely close enough.
                if prev_distance_mm is not None and (distance_mm - prev_distance_mm) > 100:
                    print(f"Move: depth JUMP detected ({prev_distance_mm}mm → {distance_mm}mm) — "
                          f"object left pixel. Stopping at last good distance={prev_distance_mm}mm", flush=True)
                    final_distance_mm = prev_distance_mm
                    break

                prev_distance_mm = distance_mm
                final_distance_mm = distance_mm
                error = distance_mm - target_dist_mm

                # Check if we're within tolerance
                if abs(error) < tolerance_mm:
                    # Camera-follow correction: if we tilted the camera down to keep a
                    # low object in view, the depth just read is the SLANT range along
                    # the tilted ray — not the horizontal distance the arm's world
                    # transform (taken at the init/neutral camera pose) expects. That
                    # mismatch made the approach "converge" at 232mm while the pick
                    # then measured 321mm and reported needs_closer. Before accepting
                    # convergence, restore the neutral tilt, let the frame settle,
                    # re-track, and RE-READ the depth at true geometry. Decide
                    # convergence on that corrected reading.
                    if cam_follow_moves and int(self._arm_joints[CAM_TILT_JOINT]) != cam_tilt_start:
                        self.cmd_vel_pub.publish(Twist())  # hold position
                        self._arm_joints[CAM_TILT_JOINT] = cam_tilt_start
                        self._publish_arm_pose(self._arm_joints, move_time=300)
                        cam_tilt_cur = cam_tilt_start
                        time.sleep(0.4)
                        with depth_lock:
                            depth_image = latest_depth
                        if track_sig and depth_image is not None:
                            refound = self._retrack_object(track_sig, last_center=(cx, cy))
                            if refound:
                                cx, cy = refound
                        corr = self._read_depth_at(cx, cy, depth_image) if depth_image is not None else None
                        if corr is not None and corr >= min_valid_depth_mm:
                            print(f"Move: neutral-tilt re-read after camera-follow: "
                                  f"slant={distance_mm}mm -> true={corr}mm", flush=True)
                            distance_mm = corr
                            final_distance_mm = corr
                            prev_distance_mm = corr
                            error = distance_mm - target_dist_mm
                            # If the true distance is still beyond tolerance, keep
                            # approaching from here (follow re-enables if it drops out).
                            if abs(error) >= tolerance_mm:
                                consecutive_close = 0
                                # fall through to PID drive below
                            else:
                                consecutive_close += 1
                        else:
                            consecutive_close += 1
                    else:
                        consecutive_close += 1
                    if consecutive_close >= 3:  # 3 consecutive readings = stable
                        # ODOM-BACKED CONVERGENCE GUARD. Depth alone declared "in range",
                        # but convergence is only real if the WHEELS actually closed the
                        # gap. If the object started well beyond target yet the base barely
                        # moved, the small depth came from a same-hue DISTRACTOR or a stale
                        # pixel — not from arriving at the object. Accepting it makes the
                        # move report ~220mm while the pick then measures the true ~570mm
                        # and refuses (needs_closer), wasting a full move+grasp cycle.
                        # Require odometry travel of at least HALF the gap the first depth
                        # implied, before trusting a converged depth. (Only when the first
                        # depth implied a meaningful approach; a legitimately-close start
                        # needs little travel and is accepted as-is.)
                        expected_travel_mm = (initial_depth_mm - target_dist_mm) if initial_depth_mm else 0
                        odom_ok = (not odom_start) or (odom_travel_mm <= 0) \
                            or expected_travel_mm < 60 \
                            or odom_travel_mm >= 0.5 * expected_travel_mm
                        if not odom_ok:
                            print(f"Move: REJECTING false convergence — depth claims "
                                  f"{distance_mm}mm but the base only travelled "
                                  f"{odom_travel_mm:.0f}mm of the ~{expected_travel_mm:.0f}mm the "
                                  f"first depth ({initial_depth_mm}mm) implied. The depth is from a "
                                  f"distractor/stale pixel, not a real arrival. Aborting so the "
                                  f"agent re-detects.", flush=True)
                            self.cmd_vel_pub.publish(Twist())
                            abort_reason = "false_convergence_no_travel"
                            break
                        print(f"Move: PID converged — distance={distance_mm}mm (stable for 3 readings)", flush=True)
                        break
                    if abs(error) < tolerance_mm:
                        self.cmd_vel_pub.publish(Twist())  # hold position while confirming
                        time.sleep(0.1)
                        continue
                else:
                    consecutive_close = 0

                # Check if we overshot (too close)
                if distance_mm < (target_dist_mm - 40):
                    # If tilted for camera-follow, the slant reading reads CLOSER than
                    # the true horizontal distance — re-read at neutral tilt before
                    # declaring an overshoot, so we don't stop short of grasp range.
                    if cam_follow_moves and int(self._arm_joints[CAM_TILT_JOINT]) != cam_tilt_start:
                        self.cmd_vel_pub.publish(Twist())
                        self._arm_joints[CAM_TILT_JOINT] = cam_tilt_start
                        self._publish_arm_pose(self._arm_joints, move_time=300)
                        cam_tilt_cur = cam_tilt_start
                        time.sleep(0.4)
                        with depth_lock:
                            depth_image = latest_depth
                        if track_sig and depth_image is not None:
                            refound = self._retrack_object(track_sig, last_center=(cx, cy))
                            if refound:
                                cx, cy = refound
                        corr = self._read_depth_at(cx, cy, depth_image) if depth_image is not None else None
                        if corr is not None and corr >= min_valid_depth_mm:
                            print(f"Move: neutral-tilt re-read on overshoot: "
                                  f"slant={distance_mm}mm -> true={corr}mm", flush=True)
                            distance_mm = corr
                            final_distance_mm = corr
                            prev_distance_mm = corr
                            error = distance_mm - target_dist_mm
                            if distance_mm >= (target_dist_mm - 40):
                                # Not actually too close at true geometry — keep going.
                                continue
                    print(f"Move: overshot — distance={distance_mm}mm, stopping immediately", flush=True)
                    break

                # PID computation
                integral += error
                derivative = error - prev_error
                output = Kp * error + Ki * integral + Kd * derivative
                prev_error = error

                # Speed limiting with deceleration zone
                speed_limit = max_speed
                if error < decel_distance_mm:
                    # Linear deceleration as we approach target
                    speed_limit = max_speed * (error / decel_distance_mm)
                    speed_limit = max(min_drive_speed, speed_limit)  # minimum to overcome static friction

                # Clamp speed — enforce minimum drive speed so wheels actually move
                linear_x = max(-speed_limit, min(speed_limit, output))
                if 0 < linear_x < min_drive_speed:
                    linear_x = min_drive_speed  # floor: wheels need this minimum to move

                vel = Twist()
                vel.linear.x = float(linear_x)
                self.cmd_vel_pub.publish(vel)
                time.sleep(0.1)  # 10Hz control loop
                _blk = self.cmd_vel_pub.blocked_since(approach_t0)
                if _blk:
                    print(f"Move: ABORT — robot safety stop ({_blk})", flush=True)
                    abort_reason = f"robot_safety_stop: {_blk}"
                    break

                # Open-loop integral (fallback if odometry is unavailable).
                travel_mm += abs(linear_x) * 0.1 * 1000.0
                # Prefer ODOMETRY-measured travel for the hard limit — it reflects what
                # the wheels actually did, so a stuck/slipping or bad-depth situation
                # can't drive further than physically bounded.
                eff_travel_mm = odom_travel_mm if (odom_start and odom_travel_mm > 0) else travel_mm
                if eff_travel_mm >= MAX_TRAVEL_MM:
                    src = "odometry" if (odom_start and odom_travel_mm > 0) else "estimate"
                    print(f"Move: ABORT — travel limit reached ({eff_travel_mm:.0f}mm >= "
                          f"{MAX_TRAVEL_MM}mm via {src}) without converging (last dist={distance_mm}mm). "
                          f"Refusing to drive further.", flush=True)
                    self.cmd_vel_pub.publish(Twist())
                    abort_reason = "travel_limit"
                    break

                if i % 10 == 0:
                    print(f"Move: iter={i}, dist={distance_mm}mm, error={error}mm, "
                          f"vel={linear_x:.3f}m/s, odom_travel={odom_travel_mm:.0f}mm/"
                          f"{MAX_TRAVEL_MM}mm", flush=True)
            else:
                print(f"Move: PID max iterations reached, final distance={final_distance_mm}mm", flush=True)

            # --- Step 3: Full stop ---
            self.cmd_vel_pub.publish(Twist())
            time.sleep(0.2)
            self.cmd_vel_pub.publish(Twist())  # double-send for reliability

            # Restore the camera tilt to where it started before the approach, so the
            # subsequent detect/pick use the standard camera geometry the pixel->world
            # transform assumes. (No-op unless camera-follow tilted during approach.)
            if cam_follow_moves and int(self._arm_joints[CAM_TILT_JOINT]) != cam_tilt_start:
                self._arm_joints[CAM_TILT_JOINT] = cam_tilt_start
                self._publish_arm_pose(self._arm_joints, move_time=400)
                print(f"Move: camera-follow restored tilt joint4={cam_tilt_start} "
                      f"(after {cam_follow_moves} follow steps)", flush=True)
                time.sleep(0.4)
                # Correct the final reported distance to true (neutral-tilt) geometry —
                # any exit path that stopped while tilted (max-iterations, jump) would
                # otherwise report the shorter slant range and mislead the pick.
                if final_distance_mm is not None and not abort_reason:
                    with depth_lock:
                        _di = latest_depth
                    if track_sig and _di is not None:
                        _rf = self._retrack_object(track_sig, last_center=(cx, cy))
                        if _rf:
                            cx, cy = _rf
                    _corr = self._read_depth_at(cx, cy, _di) if _di is not None else None
                    if _corr is not None and _corr >= min_valid_depth_mm:
                        print(f"Move: final neutral-tilt distance correction: "
                              f"{final_distance_mm}mm -> {_corr}mm", flush=True)
                        final_distance_mm = _corr

            # Clear overlay for fresh detection
            self.mqtt.clear_overlay()

            # If we aborted for a safety reason, report FAILURE with the reason. The
            # agent must not treat an aborted approach as "we are now in range".
            if abort_reason:
                print(f"Move: FAILED — {abort_reason} (travel={travel_mm:.0f}mm, "
                      f"best={best_distance_mm}mm)", flush=True)
                time.sleep(1.0)
                self.mqtt.publish("auto-heal/detect/status", {
                    "status": "move_failed",
                    "label": label,
                    "reason": abort_reason,
                    "distance_mm": best_distance_mm,
                    "travel_mm": int(travel_mm),
                })
                self.cmd_vel_pub.publish(Twist())
                self.move_active = False
                self._move_started = False
                return

            # Report the MEASURED distance only. If the PID loop never obtained a
            # valid depth reading we must NOT claim we reached the target — doing so
            # made the agent believe the object was in reach when it was 350mm away.
            if final_distance_mm is None:
                print("Move: FAILED — no valid depth reading during approach; "
                      "actual distance unknown", flush=True)
                time.sleep(1.5)
                self.mqtt.publish("auto-heal/detect/status", {
                    "status": "move_failed",
                    "label": label,
                    "reason": "no_valid_depth",
                    "distance_mm": None,
                })
                self.cmd_vel_pub.publish(Twist())
                self.move_active = False
                self._move_started = False
                return

            actual_dist = final_distance_mm
            converged = abs(actual_dist - target_dist_mm) <= tolerance_mm
            print(f"Move: complete — stopped at {actual_dist}mm from object"
                  f"{'' if converged else ' (did NOT converge to target)'}", flush=True)

            # Wait for camera to stabilize, then publish status
            time.sleep(1.5)
            self.mqtt.publish("auto-heal/detect/status", {
                "status": "move_complete",
                "label": label,
                "distance_mm": actual_dist,
                "converged": converged,
                "target_mm": target_dist_mm,
            })

            self.cmd_vel_pub.publish(Twist())
            self.move_active = False
            self._move_started = False

        def _read_reference_depth_fallback(self, cx, cy, depth_image):
            """(depth_mm, source) when the 31x31 window at the reference pixel has no valid
            depth (2026-11-01: two stack attempts failed this way and a small turn fixed it —
            a depth hole/occlusion near the sampled pixels). Tries, in order:
              1. the reference's colour mask (segment_reference) — median valid depth of the
                 object's own pixels, nearest quartile (its front face);
              2. a 71x71 window, nearest-quartile median (the object is nearer than the
                 table behind it).
            Returns (None, reason) if neither has >= 15 valid pixels."""
            dh, dw = depth_image.shape[:2]
            try:
                with frame_lock:
                    frame = None if latest_frame is None else latest_frame.copy()
                if frame is not None and frame.shape[:2] == (dh, dw):
                    mask = segment_reference(np.ascontiguousarray(frame[..., ::-1]), cx, cy)
                    if mask is not None:
                        vals = depth_image[mask > 0]
                        vals = np.sort(vals[(vals > 0.05) & (vals < 5.0)])
                        if vals.size >= 15:
                            near = vals[: max(5, vals.size // 4)]
                            return int(float(np.median(near)) * 1000), f"colour_mask({vals.size}px)"
            except Exception as e:  # noqa: BLE001
                print(f"PLACE_AT: mask depth fallback failed: {e}", flush=True)
            y0, y1, x0, x1 = max(0, cy - 35), min(dh, cy + 36), max(0, cx - 35), min(dw, cx + 36)
            win = depth_image[y0:y1, x0:x1].ravel()
            win = np.sort(win[(win > 0.05) & (win < 5.0)])
            if win.size >= 15:
                near = win[: max(5, win.size // 4)]
                return int(float(np.median(near)) * 1000), f"window_71px({win.size}px)"
            return None, "no_valid_depth"

        def _read_depth_at(self, cx, cy, depth_image):
            """Read median depth at pixel (cx, cy) with a sampling region. Returns mm or None."""
            dh, dw = depth_image.shape[:2]
            depths = []
            for dx in range(-15, 16, 5):
                for dy in range(-15, 16, 5):
                    sx, sy = cx + dx, cy + dy
                    if 0 <= sx < dw and 0 <= sy < dh:
                        d = depth_image[sy, sx]
                        if 0.05 < d < 5.0:
                            depths.append(d)
            if not depths:
                return None
            return int(sorted(depths)[len(depths) // 2] * 1000)

        # --- Object re-tracking -------------------------------------------------
        # Detection coordinates come from the cloud VLM and are only valid for the
        # frame they were computed on. Any base motion (drive/turn) or arm motion
        # (the camera is mounted on the arm, joint4 is the tilt) moves the object to a
        # different pixel. Sampling depth at the stale pixel reads the background,
        # which previously caused the PID approach to bail out ("depth JUMP") and the
        # arm to be aimed using coordinates that no longer matched the scene.
        #
        # These helpers re-locate the SAME object locally, on-robot, with no cloud
        # round trip: we capture the object's colour signature from the detection
        # bounding box, then find that colour again in the current frame. This suits
        # the coloured-cylinder workspace and uses only base OpenCV.

        def _object_color_sig(self, bbox, frame=None):
            """Capture an HSV colour signature from inside the detection bbox.

            Returns a dict with the hue/saturation histogram, or None if the frame or
            bbox is unusable. Sampled from the middle of the bbox to avoid edges and
            background bleed.
            """
            if not bbox or len(bbox) != 4:
                return None
            if frame is None:
                with frame_lock:
                    frame = None if latest_frame is None else latest_frame.copy()
            if frame is None:
                return None
            x, y, w, h = [int(v) for v in bbox]
            # Shrink to the central 50% of the box: mostly object, little background.
            cx0 = max(0, x + w // 4)
            cy0 = max(0, y + h // 4)
            cx1 = min(frame.shape[1], x + w - w // 4)
            cy1 = min(frame.shape[0], y + h - h // 4)
            if cx1 - cx0 < 4 or cy1 - cy0 < 4:
                return None
            patch = frame[cy0:cy1, cx0:cx1]
            try:
                hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
                # Ignore very dark / very desaturated pixels (shadow, white table).
                mask = cv2.inRange(hsv, np.array([0, 60, 50]), np.array([180, 255, 255]))
                if int(np.count_nonzero(mask)) < 20:
                    mask = None  # low-saturation object; use the whole patch
                hist = cv2.calcHist([hsv], [0, 1], mask, [24, 8], [0, 180, 0, 256])
                cv2.normalize(hist, hist, 0, 255, cv2.NORM_MINMAX)
            except Exception as e:  # noqa: BLE001
                print(f"TRACK: colour signature failed: {e}", flush=True)
                return None
            area = (cx1 - cx0) * (cy1 - cy0)
            # seed_area is only the central patch (~1/4 of the box); bbox_area is the whole
            # detected box, which is what a full-object blob is compared against.
            return {"hist": hist, "seed_area": area, "seed_center": (x + w // 2, y + h // 2),
                    "bbox_area": max(1, w * h)}

        def _retrack_object(self, sig, frame=None, last_center=None,
                            search_radius=170, min_area=120):
            """Find the object described by sig, near last_center.

            Returns (cx, cy) of the best match, or None when the object cannot be
            confidently located. Callers MUST treat None as "position unknown" and
            fall back rather than guessing.

            Three gates stop the tracker from locking onto same-hue BACKGROUND. A brown
            wooden floor matches a yellow cylinder's histogram closely enough that the
            merged blob's centroid lands on the floor; depth then reads the floor
            (~600mm) instead of the object, and the approach ploughs forward:
              1. SPATIAL  - only search a window around the last known position.
              2. AREA     - reject blobs implausibly larger/smaller than the seed patch.
              3. NEAREST  - pick the blob closest to the last known position, NOT the
                            largest, so a big background region cannot win.
            """
            if not sig:
                return None
            if frame is None:
                with frame_lock:
                    frame = None if latest_frame is None else latest_frame.copy()
            if frame is None:
                return None

            h, w = frame.shape[:2]
            anchor = last_center or sig.get("seed_center")

            # --- Gate 1: spatial window around the anchor ---
            if anchor:
                ax, ay = int(anchor[0]), int(anchor[1])
                x0, x1 = max(0, ax - search_radius), min(w, ax + search_radius)
                y0, y1 = max(0, ay - search_radius), min(h, ay + search_radius)
            else:
                x0, y0, x1, y1 = 0, 0, w, h
            if x1 - x0 < 8 or y1 - y0 < 8:
                return None
            window = frame[y0:y1, x0:x1]

            try:
                hsv = cv2.cvtColor(window, cv2.COLOR_BGR2HSV)
                back = cv2.calcBackProject([hsv], [0, 1], sig["hist"], [0, 180, 0, 256], 1)
                disc = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
                cv2.filter2D(back, -1, disc, back)
                # Stricter threshold than before (was 60): a weak partial match against
                # background texture must not survive.
                _, thresh = cv2.threshold(back, 90, 255, cv2.THRESH_BINARY)
                thresh = cv2.morphologyEx(thresh, cv2.MORPH_OPEN,
                                          cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
                contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            except Exception as e:  # noqa: BLE001
                print(f"TRACK: retrack failed: {e}", flush=True)
                return None
            if not contours:
                return None

            # --- Gate 2: area plausibility vs the seed patch ---
            # The seed is only the central patch (~1/4 of the detected box), so seed*4 is about
            # the original box area: a whole-object blob already fills 90-95% of it and is
            # rejected as soon as the robot closes in and the object looks bigger
            # (2026-11-02: three approaches from ~280-300 mm aborted as object_lost after
            # 26-33 mm of travel; the blob area on the saved detection frames was
            # 0.90-0.95 of the old limit). The object legitimately grows as we approach, so
            # the limit follows the last accepted blob (up to 2x per frame) and is capped
            # at 4x the detected box (300 -> 150 mm is a 4x area change).
            seed_area = max(1, int(sig.get("seed_area", 2500)))
            bbox_area = max(1, int(sig.get("bbox_area", seed_area * 4)))
            ref_area = max(1, int(sig.get("track_area", bbox_area)))
            max_area = min(bbox_area * 4, max(seed_area * 4, ref_area * 2))
            candidates = []
            for c in contours:
                a = cv2.contourArea(c)
                if a < min_area or a > max_area:
                    continue
                m = cv2.moments(c)
                if m["m00"] == 0:
                    continue
                candidates.append((int(m["m10"] / m["m00"]) + x0,
                                   int(m["m01"] / m["m00"]) + y0, a))
            if not candidates:
                return None

            # --- Gate 3: nearest to the anchor wins (not the biggest) ---
            if anchor:
                ax, ay = int(anchor[0]), int(anchor[1])
                candidates.sort(key=lambda t: (t[0] - ax) ** 2 + (t[1] - ay) ** 2)
            else:
                candidates.sort(key=lambda t: -t[2])
            # Expose the matched blob area so callers can sanity-check depth against
            # apparent size (object growing while depth grows = depth is not the target).
            self._last_track_area = candidates[0][2]
            sig["track_area"] = candidates[0][2]   # reference for the next frame's area gate
            return (candidates[0][0], candidates[0][1])

        def _min_forward_depth(self, depth_image):
            """Closest valid depth in the forward path, in mm (None if unmeasurable).

            This is deliberately INDEPENDENT of the tracked target pixel. If the target
            depth reading is wrong — the object sits on a dark/IR-absorbing surface, is
            inside the sensor's near blind zone, or the tracker drifted onto background
            — the approach loop would otherwise happily drive into whatever is actually
            in front of it. Sampling a central band gives an unconditional "something is
            close, stop now" signal.

            Uses the 5th percentile rather than the raw minimum so a few noisy pixels
            cannot halt the robot spuriously. The band excludes the bottom of the frame
            where the chassis and retracted arm appear.
            """
            if depth_image is None:
                return None
            h, w = depth_image.shape[:2]
            y0, y1 = int(h * 0.35), int(h * 0.75)
            x0, x1 = int(w * 0.30), int(w * 0.70)
            roi = depth_image[y0:y1, x0:x1]
            valid = roi[(roi > 0.05) & (roi < 5.0)]
            if valid.size < 20:
                return None
            return int(float(np.percentile(valid, 5)) * 1000)

        def execute_move(self):
            """Legacy — no longer used (iterative move runs in thread)."""
            pass

        # --- Arm safety before wheel motion ---

        def _joint1_servo_value(self):
            """Servo command for joint1 from the tracked state. Two conventions coexist:
            _publish_arm_pose / lift store the SERVO value; the generic execute_arm poses
            store the kinematics angle K (servo = 180 - K). They agree only at 90, so with a
            panned survey a wrong read would swing the arm to the mirror angle."""
            j = self._arm_joints[0] if self._arm_joints and self._arm_joints[0] else 90
            return int(j) if getattr(self, "_joint1_is_servo", False) else int(180 - j)

        def _publish_arm_pose(self, joints, move_time=1500):
            """Publish a full arm pose and update tracked joint state."""
            arm = ArmJoints()
            arm.joint1 = int(joints[0])
            arm.joint2 = int(joints[1])
            arm.joint3 = int(joints[2])
            arm.joint4 = int(joints[3])
            arm.joint5 = int(joints[4])
            arm.joint6 = int(joints[5])
            arm.time = int(move_time)
            self.pub_arm_joints.publish(arm)
            self._arm_joints = list(joints)
            self._joint1_is_servo = True

        def _ensure_safe_to_drive(self, reason=""):
            """Retract the arm to a travel-safe pose before any wheel motion.

            Driving or turning with the arm extended sweeps it through the scene and
            knocks objects over (and risks damaging the arm). If an object is being
            carried we move to the carry pose (gripper stays closed) rather than the
            empty travel pose, so the object is not dropped.

            Returns True if the arm was moved, False if it was already safe.
            """
            if not self._arm_deployed:
                return False
            if self._carrying:
                target = list(self.carry_travel_joints)
                # Preserve the current base rotation so a carried object stays over
                # the same side; only tuck the reaching joints.
                target[0] = self._joint1_servo_value()
                # Hold the gripper at the grasp's firm value, not the static 140 —
                # relaxing to 140 mid-drive could drop a tighter-gripped object.
                target[5] = int(getattr(self, "_grip_close_value", 140))
                label = "carry"
            else:
                target = list(self.travel_joints)
                label = "travel"
            print(f"SAFETY: retracting arm to {label} pose before driving"
                  f"{(' (' + reason + ')') if reason else ''}...", flush=True)
            self._publish_arm_pose(target, move_time=1500)
            time.sleep(2.0)
            self._arm_deployed = False
            print(f"SAFETY: arm at {label} pose — safe to drive ✓", flush=True)
            return True

        # --- Drive (manual joystick) ---

        def execute_drive(self, direction):
            vel = Twist()
            speed = 0.15
            strafe_speed = 0.15
            turn_speed = 0.5

            # Never move the wheels with the arm extended.
            if direction != 'stop':
                self._ensure_safe_to_drive(reason=f"drive {direction}")

            if direction == 'forward':
                vel.linear.x = speed
            elif direction == 'backward':
                vel.linear.x = -speed
            elif direction == 'left':
                # True mecanum strafe: translate sideways without rotating, so the
                # camera keeps facing the same direction.
                vel.linear.y = strafe_speed
            elif direction == 'right':
                vel.linear.y = -strafe_speed
            elif direction == 'turn_left':
                vel.angular.z = turn_speed
            elif direction == 'turn_right':
                vel.angular.z = -turn_speed
            # 'stop' => all zeros

            self.cmd_vel_pub.publish(vel)

        # --- Drive: routing, timed (robot-enforced) and closed-loop drive_to ---

        _LINEAR_AXES = {"forward": (1.0, 0.0), "backward": (-1.0, 0.0),
                        "left": (0.0, 1.0), "right": (0.0, -1.0)}
        _TURN_SIGN = {"turn_left": 1.0, "turn_right": -1.0}
        DRIVE_MAX_MM = 1000
        DRIVE_MAX_DEG = 180

        def handle_drive(self, cmd):
            """Route a drive command. Any new drive command (including 'stop') cancels a
            closed-loop move or timed drive in progress.
              distance_mm / angle_deg -> closed-loop _drive_to (odometry / heading)
              duration_ms             -> timed drive, STOPPED BY THE ROBOT after the duration
                                         (previously only the cloud's later 'stop' ended it)
              neither                 -> legacy joystick: drive until 'stop'"""
            if isinstance(cmd, str):
                cmd = {"direction": cmd}
            direction = cmd.get("direction", "stop")
            self._drive_cancel.set()
            if self._drive_timer is not None:
                self._drive_timer.cancel()
                self._drive_timer = None
            cancel = threading.Event()
            self._drive_cancel = cancel
            cid, rx = cmd.get("command_id"), cmd.get("rx_ms")
            self._joystick_until = None
            if direction == "stop":
                self.execute_drive("stop")
                return
            dist, ang = cmd.get("distance_mm"), cmd.get("angle_deg")
            if dist or ang:
                self._drive_thread = threading.Thread(
                    target=self._drive_to, daemon=True,
                    args=(direction, float(dist or 0), float(ang or 0), cid, rx, cancel))
                self._drive_thread.start()
            elif cmd.get("duration_ms"):
                threading.Thread(target=self._drive_timed, daemon=True,
                                 args=(direction, int(cmd["duration_ms"]), cid, rx, cancel)).start()
            else:
                # Open-ended joystick drive: runs only while the operator keeps sending it
                # (the viewer repeats the command while the button is held).
                self.execute_drive(direction)
                self._joystick_until = time.time() + self.safety.cfg["deadman_s"]

        def _drive_timed(self, direction, duration_ms, cid, rx_ms, cancel):
            duration_ms = max(0, min(duration_ms, 2000))
            self.execute_drive(direction)          # retracts the arm first if needed
            t0 = time.time()
            cancel.wait(duration_ms / 1000.0)
            self.execute_drive("stop")
            blocked = self.cmd_vel_pub.blocked_since(t0)
            if cid:
                self.mqtt.publish("auto-heal/drive/status", {
                    "command_id": cid, "mode": "timed", "direction": direction,
                    "status": ("drive_blocked" if blocked else
                               "drive_cancelled" if cancel.is_set() else "drive_complete"),
                    **({"reason": f"robot safety stop: {blocked}"} if blocked else {}),
                    "duration_ms": int((time.time() - t0) * 1000),
                    "robot_rx_ms": rx_ms or int(t0 * 1000), "robot_tx_ms": int(time.time() * 1000)})

        def _pose_snapshot(self):
            with odom_lock:
                p, imu = latest_odom_pose, latest_imu_yaw
            if p is None:
                return None
            return {"x": p[0], "y": p[1], "yaw_odom": p[2], "t": p[3],
                    "yaw_imu": imu[0] if imu else None}

        def _publish_twist(self, vx=0.0, vy=0.0, wz=0.0):
            v = Twist()
            v.linear.x, v.linear.y, v.angular.z = float(vx), float(vy), float(wz)
            self.cmd_vel_pub.publish(v)

        def _drive_to(self, direction, dist_mm, ang_deg, cid, rx_ms, cancel):
            """Closed-loop move: drive `dist_mm` along `direction` (body frame at the start
            pose, from /odom_raw) or turn `ang_deg` (heading from odom or IMU), with an
            accel-limited ramp, braking to a slow creep, and progress predicted ahead by the
            control latency (odom age + latency_s) so it stops ON the target, not after it.
            Aborts on stale odometry, no progress (stall/slip), timeout or cancel. Always
            reports the ACHIEVED distance/angle (measured after the robot settles, coast
            included) on auto-heal/drive/status."""
            cal = self.drive_cal
            t0 = time.time()
            linear = direction in self._LINEAR_AXES
            res = {"command_id": cid, "mode": "closed_loop", "direction": direction,
                   "robot_rx_ms": rx_ms or int(t0 * 1000)}
            if linear:
                res["target_mm"] = round(dist_mm, 1)
            else:
                res["target_deg"] = round(ang_deg, 1)
            box = {"start": None}

            def _run():
                if not linear and direction not in self._TURN_SIGN:
                    return "drive_failed", f"unknown direction {direction}"
                if linear and not (0 < dist_mm <= self.DRIVE_MAX_MM):
                    return "drive_failed", f"distance_mm must be in (0, {self.DRIVE_MAX_MM}]"
                if not linear and not (0 < ang_deg <= self.DRIVE_MAX_DEG):
                    return "drive_failed", f"angle_deg must be in (0, {self.DRIVE_MAX_DEG}]"
                self._ensure_safe_to_drive(reason=f"drive_to {direction}")
                if cancel.is_set():
                    return "drive_cancelled", None
                start = self._pose_snapshot()
                if start is None or time.time() - start["t"] > 0.5:
                    return "drive_failed", "odometry unavailable or stale"
                box["start"] = start
                yaw_key = ("yaw_imu" if cal["yaw_source"] == "imu" and start["yaw_imu"] is not None
                           else "yaw_odom")
                res["yaw_source"] = yaw_key
                if linear:
                    ax, ay = self._LINEAR_AXES[direction]
                    scale = cal["scale_y"] if ay else cal["scale_x"]
                    target = dist_mm / 1000.0
                    lead = cal.get("stop_lead_mm", 1.0) / 1000.0
                    creep = cal["creep_mm"] / 1000.0
                    vmax, vmin, acc = cal["lin_max_mps"], cal["lin_min_mps"], cal["accel_mps2"]
                    min_prog = 0.003
                else:
                    sign = self._TURN_SIGN[direction]
                    scale = cal["scale_yaw"]
                    target = math.radians(ang_deg)
                    lead = math.radians(cal.get("stop_lead_deg", 0.5))
                    creep = math.radians(cal["creep_deg"])
                    vmax, vmin, acc = cal["ang_max_rps"], cal["ang_min_rps"], cal["ang_accel_rps2"]
                    min_prog = math.radians(1.0)
                timeout = 2.0 * (target / vmin if target < creep else
                                 (target - creep) / vmax + creep / vmin + vmax / acc) + 2.0
                yaw0 = start[yaw_key]
                c0, s0 = math.cos(start["yaw_odom"]), math.sin(start["yaw_odom"])
                turned, prev_yaw = 0.0, yaw0
                hist = []                      # (t, progress) for stall detection
                v_cmd = 0.0
                while True:
                    blocked = self.cmd_vel_pub.blocked_since(t0)
                    if blocked:
                        return "drive_blocked", f"robot safety stop: {blocked}"
                    if cancel.is_set():
                        return "drive_cancelled", None
                    now = time.time()
                    el = now - t0
                    pose = self._pose_snapshot()
                    if pose is None or now - pose["t"] > 0.5:
                        return "drive_failed", "odometry stale during move"
                    if linear:
                        dx, dy = pose["x"] - start["x"], pose["y"] - start["y"]
                        bx, by = c0 * dx + s0 * dy, -s0 * dx + c0 * dy
                        prog = (bx * ax + by * ay) * scale
                    else:
                        y = pose[yaw_key]
                        turned += _wrap_pi(y - prev_yaw)
                        prev_yaw = y
                        prog = turned * sign * scale
                    # Predict where the base is NOW and where it will be when a stop takes
                    # effect: odom is up to ~90 ms old and the wheels respond ~latency_s late.
                    predicted = prog + v_cmd * ((now - pose["t"]) + cal["latency_s"])
                    remaining = target - predicted
                    if remaining <= lead:
                        return "drive_complete", None
                    if el > timeout:
                        return "drive_timeout", f"no arrival within {timeout:.1f} s"
                    hist.append((now, prog))
                    while hist and now - hist[0][0] > 1.2:
                        hist.pop(0)
                    if el > 1.5 and now - hist[0][0] > 1.0 and prog - hist[0][1] < min_prog:
                        return "drive_stalled", ("no odometry progress while driving "
                                                 "(stall, slip, or no odometry for this axis)")
                    v_cmd = drive_profile_speed(remaining, prog, vmax, vmin, acc, el, creep)
                    if linear:
                        wz = 0.0
                        if cal["heading_hold"]:
                            err = _wrap_pi(pose[yaw_key] - yaw0)
                            wz = max(-0.3, min(0.3, -1.5 * err))
                        self._publish_twist(v_cmd * ax, v_cmd * ay, wz)
                    else:
                        self._publish_twist(0.0, 0.0, v_cmd * sign)
                    time.sleep(0.04)

            try:
                status, reason = _run()
            except Exception as e:  # noqa: BLE001
                status, reason = "drive_failed", f"exception: {e}"[:160]
            finally:
                for _ in range(3):
                    self._publish_twist()
                    time.sleep(0.03)
            start = box["start"]
            if start is not None:
                # Settle, then measure what was ACHIEVED (includes coasting after the stop).
                time.sleep(0.5)
                end = self._pose_snapshot()
                dx, dy = end["x"] - start["x"], end["y"] - start["y"]
                c0, s0 = math.cos(start["yaw_odom"]), math.sin(start["yaw_odom"])
                bx, by = c0 * dx + s0 * dy, -s0 * dx + c0 * dy
                res["odom_fwd_mm"] = round(bx * 1000, 1)
                res["odom_left_mm"] = round(by * 1000, 1)
                res["odom_yaw_deg"] = round(math.degrees(_wrap_pi(end["yaw_odom"] - start["yaw_odom"])), 1)
                if start["yaw_imu"] is not None and end["yaw_imu"] is not None:
                    res["imu_yaw_deg"] = round(math.degrees(end["yaw_imu"] - start["yaw_imu"]), 1)
                if linear:
                    ax, ay = self._LINEAR_AXES[direction]
                    scale = cal["scale_y"] if ay else cal["scale_x"]
                    ach = (bx * ax + by * ay) * scale * 1000
                    res["achieved_mm"] = round(ach, 1)
                    res["error_mm"] = round(ach - dist_mm, 1)
                    res["within_tolerance"] = abs(ach - dist_mm) <= cal["tol_mm"]
                else:
                    raw = (res.get("imu_yaw_deg") if res.get("yaw_source") == "yaw_imu"
                           else res["odom_yaw_deg"])
                    if raw is not None:
                        ach = raw * self._TURN_SIGN[direction] * cal["scale_yaw"]
                        res["achieved_deg"] = round(ach, 1)
                        res["error_deg"] = round(ach - ang_deg, 1)
                        res["within_tolerance"] = abs(ach - ang_deg) <= cal["tol_deg"]
            res.update(status=status, duration_ms=int((time.time() - t0) * 1000),
                       robot_tx_ms=int(time.time() * 1000))
            if reason:
                res["reason"] = reason
            print(f"DRIVE_TO: {res}", flush=True)
            if cid:
                self.mqtt.publish("auto-heal/drive/status", res)
            return res

        # --- Arm Control ---

        def _arm_status(self, command_id, action, status, rx_ms, **extra):
            """Publish the outcome of an arm command (auto-heal/arm/status, keyed by
            command_id via the auto-heal/+/status -> DynamoDB rule) so the agent's
            arm_control returns when the action is DONE instead of after a fixed sleep."""
            if not command_id:
                return
            self.mqtt.publish("auto-heal/arm/status", {
                "command_id": command_id, "status": status, "action": action,
                "robot_rx_ms": rx_ms or int(time.time() * 1000),
                "robot_tx_ms": int(time.time() * 1000), **extra})

        def _arm_status_after(self, command_id, action, rx_ms, delay_s):
            """Report completion after the commanded move time, without blocking the
            10 Hz command loop."""
            if command_id:
                threading.Timer(delay_s, self._arm_status,
                                args=(command_id, action, "arm_action_complete", rx_ms)).start()

        def _run_arm_action(self, fn, args, command_id, action, rx_ms):
            """Thread target for hold/lift/release/place*: run, then report the outcome.
            A function returning False was refused (e.g. hold after a failed pick)."""
            try:
                res = fn(*args)
                status = (f"{action}_refused" if res is False else "arm_action_complete")
                self._arm_status(command_id, action, status, rx_ms)
            except Exception as e:  # noqa: BLE001
                print(f"ARM: {action} failed — {e}", flush=True)
                self._arm_status(command_id, action, "arm_action_failed", rx_ms, reason=str(e)[:160])

        def execute_arm(self, action, command_id=None, rx_ms=None, pan_deg=None):
            step = 10
            if action == 'up':
                self._arm_joints[1] = max(0, self._arm_joints[1] - step)
                self._arm_joints[2] = min(90, self._arm_joints[2] + step // 2)
            elif action == 'down':
                self._arm_joints[1] = min(180, self._arm_joints[1] + step)
                self._arm_joints[2] = max(0, self._arm_joints[2] - step // 2)
            elif action == 'open':
                # Use single-joint publisher so only the gripper moves
                # (avoids resetting arm position to stale self._arm_joints)
                gripper_msg = ArmJoint()
                gripper_msg.id = 6
                gripper_msg.joint = 0
                gripper_msg.time = 1500
                self.pub_single_joint.publish(gripper_msg)
                self._arm_joints[5] = 0
                self._echo_full_state()
                print(f"Arm: open (gripper only)", flush=True)
                self._arm_status_after(command_id, action, rx_ms, 1.6)
                return
            elif action == 'close':
                # Use single-joint publisher so only the gripper moves
                gripper_msg = ArmJoint()
                gripper_msg.id = 6
                gripper_msg.joint = 180
                gripper_msg.time = 2000
                self.pub_single_joint.publish(gripper_msg)
                self._arm_joints[5] = 180
                self._echo_full_state()
                print(f"Arm: close (gripper only)", flush=True)
                self._arm_status_after(command_id, action, rx_ms, 2.1)
                return
            elif action == 'init':
                self._arm_joints = [90, 130, 0, 5, 90, 0]
                # Init returns the arm to the travel pose with the gripper open.
                self._arm_deployed = False
                self._carrying = False
            elif action == 'survey' and pan_deg:
                # Panned survey: rotate the arm base (joint1) so the arm-mounted camera looks
                # left (pan>0) or right (pan<0) without moving the wheels. Kinematics angle
                # K = 90 + pan (robot FK: K>90 points to +y, the robot's left), servo = 180 - K.
                # pixel->world uses FK at the actual joints, so placement stays correct.
                pan = max(-SURVEY_PAN_MAX_DEG, min(SURVEY_PAN_MAX_DEG, int(round(float(pan_deg)))))
                grip_hold = int(getattr(self, "_grip_close_value", 140))
                pose = [180 - (90 + pan), 130, 0, 5, 90, grip_hold if self._carrying else 0]
                self._publish_arm_pose(pose, move_time=900)
                self._arm_deployed = False
                print(f"Arm: survey pose panned {pan:+d} deg (K1={90 + pan}, servo={pose[0]}, "
                      f"carrying={self._carrying})", flush=True)
                self._arm_status_after(command_id, action, rx_ms, 1.0)
                return
            elif action == 'survey':
                # SURVEY: same geometry as the pick init pose (so the pixel -> world
                # transform is identical to the proven pick path) but with the gripper
                # CLOSED, so a carried object is retained. Use this while carrying to
                # look at the workspace before a targeted placement. Hold at the grasp's
                # firm value (not a fixed 140) so surveying never relaxes the grip.
                grip_hold = int(getattr(self, "_grip_close_value", 140))
                self._arm_joints = [90, 130, 0, 5, 90, grip_hold if self._carrying else 0]
                self._arm_deployed = False
                print(f"Arm: survey pose (carrying={self._carrying})", flush=True)
            elif action == 'camera_up':
                self._arm_joints[3] = min(45, self._arm_joints[3] + step)
            elif action == 'camera_down':
                self._arm_joints[3] = max(-45, self._arm_joints[3] - step)
            elif action in ('hold', 'lift', 'release', 'place', 'place_left', 'place_right'):
                fn, args = {'hold': (self.execute_hold, ()), 'lift': (self.execute_lift, ()),
                            'release': (self.execute_release, ()),
                            'place': (self.execute_place, ('center',)),
                            'place_left': (self.execute_place, ('left',)),
                            'place_right': (self.execute_place, ('right',))}[action]
                threading.Thread(target=self._run_arm_action,
                                 args=(fn, args, command_id, action, rx_ms), daemon=True).start()
                return
            else:
                print(f"Arm: unknown action '{action}'", flush=True)
                self._arm_status(command_id, action, "arm_unknown_action", rx_ms)
                return

            arm = ArmJoints()
            arm.joint1 = self._joint1_servo_value()
            arm.joint2 = self._arm_joints[1]
            arm.joint3 = self._arm_joints[2]
            arm.joint4 = self._arm_joints[3]
            arm.joint5 = self._arm_joints[4]
            arm.joint6 = self._arm_joints[5]
            arm.time = 500
            self.pub_arm_joints.publish(arm)
            print(f"Arm: {action} -> {self._arm_joints}", flush=True)
            self._arm_status_after(command_id, action, rx_ms, 0.6)   # 500 ms move + margin

        # --- Pick / Hold / Place (separated for fine control) ---

        # Shared state for grasp sequence
        _grasp_joints = None  # Joints used for the pick position (for place to return to)

        def execute_grasp(self, grasp_payload):
            """PICK only: move arm to the object (gripper open).
            Agent controls hold/lift/place as separate steps via arm_control."""
            self.execute_pick(grasp_payload)

        def execute_pick(self, grasp_payload):
            """PICK: Init arm → compute target → request MoveIt2 IK from Cosmos 3 → move arm."""
            print("PICK: starting...", flush=True)
            # Any new attempt invalidates the previous outcome. Only a confirmed
            # success below re-enables 'hold'.
            self._last_pick_ok = False
            self._probe_mode = bool(grasp_payload.get("probe"))
            if self._probe_mode:
                print("PICK: PROBE MODE — will position arm at target but NOT close/lift.", flush=True)
            self.mqtt.pick_busy = True

            # --- Camera intrinsics (Orbbec Astra) ---
            fx, fy = 477.57421875, 477.55718994140625
            cx_cam, cy_cam = 319.3820495605469, 238.64108276367188

            # End-effector to camera transform (fixed mount)
            EndToCamMat = np.array([[ 0,  0,  1, -0.100],
                                    [-1,  0,  0,  0.000],
                                    [ 0, -1,  0,  0.049],
                                    [ 0,  0,  0,  1.000]])

            # Grasp offsets (calibration), applied to the world-frame target.
            # Probe-calibrated then fine-tuned with the object IN the gripper (2026-08-23):
            #   y_offset +0.012 centres the object between the fingers (was biased right).
            #   dx: 0.035 -> 0.034 (1mm back) was too much (nearly missed); 0.5mm back is
            #       right -> 0.0345.
            #   dz was a couple mm high -> lowered 0.006 -> 0.004.
            x_offset = 0.0345
            y_offset = 0.012
            z_offset = 0.004

            # Init arm pose (gripper open)
            init_joints = [90, 130, 0, 5, 90, 0]
            arm = ArmJoints()
            arm.joint1 = init_joints[0]
            arm.joint2 = init_joints[1]
            arm.joint3 = init_joints[2]
            arm.joint4 = init_joints[3]
            arm.joint5 = init_joints[4]
            arm.joint6 = init_joints[5]
            arm.time = 2000

            # Capture the object's colour signature BEFORE the arm moves. The camera is
            # mounted on the arm (joint4 is the tilt), so moving to the init pose shifts
            # the whole scene in frame and invalidates the detection pixel.
            bbox = grasp_payload.get('bbox')
            # A reach-adjusted retry reuses the signature captured before the base moved.
            track_sig = grasp_payload.get("_track_sig") or self._object_color_sig(bbox)

            self.pub_arm_joints.publish(arm)
            print("PICK: arm init pose", flush=True)
            # Wait only slightly longer than the commanded move duration (arm.time=2000ms).
            # The base-board MCU completes the move within arm.time; a small buffer covers
            # serial/jitter. Previously this slept 2.5s (0.5s dead margin over the 2.0s
            # move) — trimmed to 2.1s. (No servo-feedback topic is available on this node
            # to wait on true arrival, so the wait is bounded by arm.time, not removed.)
            time.sleep(2.1)
            # Heartbeat: these phases (re-track + depth settle) take ~6s and previously
            # emitted no log, so a stall here looked like a silent hang after 'arm init
            # pose'. Log entry into the re-track + depth phases to pinpoint stalls.
            print("PICK: arm at init; re-tracking object before extending...", flush=True)

            # --- Target pixel: prefer a freshly re-tracked position ---
            # Aim slightly below the object's centre (grip the body, not the top edge).
            bbox_h = int(bbox[3]) if bbox and len(bbox) == 4 else 0
            aim_below = bbox_h // 4

            if grasp_payload.get('center'):
                det_cx = int(grasp_payload['center'][0])
                det_cy = int(grasp_payload['center'][1])
            else:
                det_cx, det_cy = WIDTH // 2, HEIGHT // 2
            px, py = det_cx, det_cy + aim_below

            # Let the image settle after the arm move, then re-locate the object.
            time.sleep(0.8)
            retracked = self._retrack_object(track_sig, last_center=(det_cx, det_cy),
                                             search_radius=120) if track_sig else None

            if retracked:
                # The re-track runs AFTER the approach has finished and the arm is at
                # init — the base is stationary, so the object is essentially where the
                # detector saw it. A small shift confirms/refines the pixel. A LARGE shift
                # means the colour tracker jumped onto a same-hue distractor (e.g. the
                # green mat), NOT that the object moved — so we reject the tracker and
                # keep the DETECTION pixel (the reliable source for a stationary object).
                # Downstream depth validation (near_spread + envelope) still guards
                # against grasping a bad 3D point, so this is safe.
                #
                # TUNING (live-diagnosed overshoot): at ~227mm the re-track was landing
                # ~42px from the detection pixel and getting REJECTED at the 40px cap, so
                # the pick fell back to the RAW detection pixel — which projected ~20mm
                # too far forward (world X 0.312 vs the ~0.29 of good picks), making the
                # gripper close on the BACK of the cylinder and slip. Good picks had
                # shift≈22px (accepted). The re-track is the MORE accurate position here;
                # the 40px cap was too tight and discarded the correction. Raised to 60px
                # so a genuine re-track correction is accepted, while a true same-hue
                # distractor jump (typically much larger) is still rejected. (near_spread
                # + envelope + odom-convergence guards still gate a bad 3D point.)
                MAX_RETRACK_SHIFT = 60  # px
                dx = retracked[0] - det_cx
                dy = retracked[1] - det_cy
                shift = int((dx * dx + dy * dy) ** 0.5)
                if shift <= MAX_RETRACK_SHIFT:
                    px, py = retracked[0], retracked[1] + aim_below
                    print(f"PICK: re-tracked object after arm move: ({det_cx},{det_cy}) -> "
                          f"({retracked[0]},{retracked[1]}), shift={shift}px (accepted)", flush=True)
                else:
                    px, py = det_cx, det_cy + aim_below
                    print(f"PICK: re-track shift={shift}px exceeds {MAX_RETRACK_SHIFT}px "
                          f"(tracker likely jumped to a same-hue distractor); object is "
                          f"stationary so using DETECTION pixel ({det_cx},{det_cy}).", flush=True)
            else:
                # No re-track match at all — object is stationary, so fall back to the
                # detection pixel (depth validation downstream gates it).
                px, py = det_cx, det_cy + aim_below
                print(f"PICK: no re-track match; object stationary, using detection pixel "
                          f"({det_cx},{det_cy}).", flush=True)

            px = max(0, min(WIDTH - 1, px))
            py = max(0, min(HEIGHT - 1, py))
            print(f"PICK: extending to pixel ({px},{py}); sampling object depth (settling)...", flush=True)

            # Let the depth camera STABILIZE after the base/arm move. The Orbbec depth
            # stream is noisy for a short window after any motion (the arm just moved to
            # the init pose, and the base may have just finished a PID approach) — reading
            # too early yields sparse, jumpy depth that produced an off-target grasp.
            #
            # ADAPTIVE settle (perf): previously a flat 3.0s pre-sleep. But the TWO-READ
            # AGREEMENT gate below already rejects unsettled depth (it requires two reads
            # within DEPTH_AGREE_M, waiting RESAMPLE_PAUSE_S between them and resampling
            # on disagreement). So the long pre-sleep was redundant protection: on an
            # already-settled scene it was pure dead time; on a noisy scene the agreement
            # gate catches it anyway. Use a SHORTER base settle (1.5s) and let the
            # agreement loop extend only as needed — reclaims up to ~1.5s/pick on clean
            # frames while keeping identical safety on noisy ones (the gate is unchanged).
            DEPTH_SETTLE_S = 1.5
            time.sleep(DEPTH_SETTLE_S)

            # --- Sample depth ON THE OBJECT and validate it (fix for grasping air) ---
            # A short cylinder on a raised platform occupies few pixels; sampling a single
            # pixel (or aiming below-centre) often reads the PLATFORM/BACKGROUND behind or
            # below the object, producing a target that is not on the object -> gripper
            # closes on air. We instead sample a window sized to the object's bbox, take
            # the NEAREST depth cluster (the object is closer than the surface behind it),
            # and REJECT the pick if the depth is inconsistent or looks like background.
            bbox_w = int(bbox[2]) if bbox and len(bbox) == 4 else 60
            # sampling half-extent in pixels, bounded so we stay on the object
            hx = max(8, min(30, bbox_w // 3))
            hy = max(8, min(30, (bbox_h // 3) if bbox_h else 15))

            best_depth = None
            depth_reject = None
            # Two-read agreement: a single accepted read is not enough — the depth must be
            # reproducible. We keep the last accepted reading and only COMMIT when a second
            # accepted reading agrees within DEPTH_AGREE_M. This rejects one-off noisy
            # samples (the class of failure that missed the block) without trusting a lone
            # frame. We also require a denser sample (MIN_DEPTH_PTS) than the bare minimum.
            DEPTH_AGREE_M = 0.015          # two reads must agree within 15mm
            MIN_DEPTH_PTS = 20             # denser than the old accept-any (>=8) threshold
            RESAMPLE_PAUSE_S = 0.6         # let a fresh depth frame arrive between reads
            prev_accepted = None
            for attempt in range(5):
                with depth_lock:
                    depth_image = latest_depth
                if depth_image is None:
                    time.sleep(0.5)
                    continue
                dh, dw = depth_image.shape[:2]
                vals = []
                for sx in range(px - hx, px + hx + 1, 4):
                    for sy in range(py - hy, py + hy + 1, 4):
                        if 0 <= sx < dw and 0 <= sy < dh:
                            d = depth_image[sy, sx]
                            if 0.04 < d < 0.60:
                                vals.append(float(d))
                if len(vals) < MIN_DEPTH_PTS:
                    depth_reject = f"too_few_depth_points({len(vals)}<{MIN_DEPTH_PTS})"
                    prev_accepted = None       # sparse frame breaks the agreement streak
                    time.sleep(RESAMPLE_PAUSE_S)
                    continue
                vals.sort()
                q = max(5, len(vals) // 4)
                near = vals[:q]                                # nearest quartile
                far = vals[-q:]                                # farthest quartile
                obj_depth = sum(near) / len(near)
                near_spread = near[-1] - near[0]
                window_spread = vals[-1] - vals[0]
                gap = (sum(far) / len(far)) - obj_depth        # object-vs-background separation
                # Accept only if the nearest cluster is a TIGHT plane AND either the whole
                # window is tight (object ~ flat surface, fine) or the near cluster is
                # clearly separated from the background (a distinct object in front).
                # Reject chaotic windows (wide spread with no clean near plane) — that is
                # noise/edge pixels, exactly what produced grasps into thin air.
                if near_spread > 0.025:
                    depth_reject = f"noisy_object_depth(near_spread={near_spread*1000:.0f}mm)"
                    prev_accepted = None
                    time.sleep(RESAMPLE_PAUSE_S)
                    continue
                if window_spread > 0.05 and gap < 0.02:
                    depth_reject = (f"ambiguous_depth(window={window_spread*1000:.0f}mm,"
                                    f"gap={gap*1000:.0f}mm)")
                    prev_accepted = None
                    time.sleep(RESAMPLE_PAUSE_S)
                    continue
                # This read passed the quality gates. Require a PRIOR accepted read that
                # AGREES before committing (two-read agreement).
                if prev_accepted is None:
                    prev_accepted = obj_depth
                    print(f"PICK: depth read #1 ok={obj_depth:.3f}m from {len(vals)} pts "
                          f"(near_spread={near_spread*1000:.0f}mm, gap={gap*1000:.0f}mm, "
                          f"window={window_spread*1000:.0f}mm) — need a second agreeing read",
                          flush=True)
                    time.sleep(RESAMPLE_PAUSE_S)
                    continue
                delta = abs(obj_depth - prev_accepted)
                if delta > DEPTH_AGREE_M:
                    depth_reject = (f"depth_unstable(|{obj_depth*1000:.0f}-"
                                    f"{prev_accepted*1000:.0f}|={delta*1000:.0f}mm>"
                                    f"{DEPTH_AGREE_M*1000:.0f}mm)")
                    print(f"PICK: depth reads disagree ({prev_accepted*1000:.0f}mm vs "
                          f"{obj_depth*1000:.0f}mm) — camera not settled, resampling", flush=True)
                    prev_accepted = obj_depth   # slide: compare next read to this one
                    time.sleep(RESAMPLE_PAUSE_S)
                    continue
                # Two consecutive accepted reads agree — commit the average.
                best_depth = (obj_depth + prev_accepted) / 2.0
                print(f"PICK: object depth={best_depth:.3f}m CONFIRMED by 2 agreeing reads "
                      f"({prev_accepted*1000:.0f}mm & {obj_depth*1000:.0f}mm, from {len(vals)} pts, "
                      f"near_spread={near_spread*1000:.0f}mm, gap={gap*1000:.0f}mm, "
                      f"window={window_spread*1000:.0f}mm)", flush=True)
                break

            if best_depth is None:
                reason = depth_reject or "no_valid_depth"
                print(f"PICK: ABORT — could not get reliable object depth ({reason}); not grasping", flush=True)
                self._last_pick_ok = False
                self.mqtt.pick_busy = False
                self.mqtt.publish("auto-heal/pick/status", {"status": "failed", "reason": reason, "pixel": [px, py]})
                return

            print(f"PICK: pixel ({px},{py}), depth={best_depth:.3f}m ({int(best_depth*1000)}mm)", flush=True)

            # --- Reach-envelope gate (fix for grasp-from-too-far -> push/air) ---------
            # Empirically, arm reaches that actually grasped were at object depth <= ~250mm;
            # at ~264mm+ the arm reaches the far edge and pushes the short cylinder over
            # instead of grasping it. A 'minor clamp' IK success is NOT sufficient — the
            # real predictor is measured object depth. If the object is beyond the reliable
            # grasp envelope, refuse and ask the agent to approach closer (do NOT grasp).
            GRASP_MAX_DEPTH_MM = 250
            obj_depth_mm = int(best_depth * 1000)
            if obj_depth_mm > GRASP_MAX_DEPTH_MM:
                print(f"PICK: needs_closer — object at {obj_depth_mm}mm exceeds grasp envelope "
                      f"{GRASP_MAX_DEPTH_MM}mm. Not grasping (would push the object). Approach closer.",
                      flush=True)
                self._last_pick_ok = False
                self._ensure_safe_to_drive(reason="object beyond grasp envelope")
                self.mqtt.pick_busy = False
                self.mqtt.publish("auto-heal/pick/status", {
                    "status": "needs_closer", "depth_mm": obj_depth_mm,
                    "envelope_mm": GRASP_MAX_DEPTH_MM, "pixel": [px, py]})
                return

            # After a reach creep the object's depth is predicted from the measured move; a
            # read that disagrees means the pixel is not on the object (edge / background).
            exp_d = grasp_payload.get("_expect_depth_m")
            if exp_d and abs(best_depth - float(exp_d)) > 0.015:
                print(f"PICK: depth {best_depth*1000:.0f} mm disagrees with the {float(exp_d)*1000:.0f} mm "
                      f"predicted after the creep — not grasping", flush=True)
                self._last_pick_ok = False
                self._ensure_safe_to_drive(reason="post-creep depth mismatch")
                self.mqtt.pick_busy = False
                self.mqtt.publish("auto-heal/pick/status", {
                    "status": "failed", "reason": "post_creep_depth_mismatch",
                    "depth_mm": int(best_depth * 1000), "expected_mm": int(float(exp_d) * 1000),
                    "pixel": [px, py]})
                return

            # --- Object width + neighbour spacing (size the gripper to just clear it) ---
            # Real-world width from the target bbox pixel width at the measured depth, and
            # the gap to the nearest OTHER detected object, so we can open the gripper only
            # as wide as needed and refuse/adjust if a neighbour is close enough to be hit.
            fx_w = 477.57421875
            # A placeholder box (the agent had no matching detection; until 2026-11-02 it
            # ALWAYS sent a 100x100 px box, read as 50 mm at 242 mm -> grip 124, loose) is
            # not a width.
            obj_w_px = int(bbox[2]) if bbox and len(bbox) == 4 and not grasp_payload.get("bbox_placeholder") else 0
            bbox_width_mm = int(obj_w_px * best_depth / fx_w * 1000) if obj_w_px else None
            # Width from the COLOUR MASK (the bbox is loose: it read 47-49mm for 28.6mm
            # cylinders on 2026-11-02, which left the gripper ~open; a depth run also
            # failed — the table behind is only ~20mm farther than the near face). Use
            # the smaller of the two (a loose bbox only ever over-estimates) when the
            # mask width is plausible; otherwise fall back to the bbox.
            mask_width_mm, width_rows = None, 0
            try:
                with frame_lock:
                    frame = None if latest_frame is None else latest_frame.copy()
                if frame is not None and frame.shape[:2] == depth_image.shape[:2]:
                    # latest_frame is rgb8; segment_reference expects BGR.
                    wmask = segment_reference(np.ascontiguousarray(frame[..., ::-1]), px, py)
                    if wmask is not None:
                        mw_m, width_rows = mask_width_m(wmask, depth_image, best_depth, py)
                        if mw_m:
                            mask_width_mm = int(round(mw_m * 1000))
            except Exception as e:
                print(f"PICK: mask width warning: {e}", flush=True)
            if mask_width_mm is not None and not (10 <= mask_width_mm <= 90):
                print(f"PICK: mask width {mask_width_mm}mm implausible (10-90) — ignored", flush=True)
                mask_width_mm = None
            if mask_width_mm is not None:
                obj_width_mm = min(mask_width_mm, bbox_width_mm) if bbox_width_mm else mask_width_mm
                width_source = "mask" if obj_width_mm == mask_width_mm else "bbox"
            else:
                obj_width_mm, width_source = bbox_width_mm, "bbox"
            print(f"PICK: width mask={mask_width_mm}mm ({width_rows} rows) bbox={bbox_width_mm}mm "
                  f"-> using {obj_width_mm}mm ({width_source})", flush=True)
            neighbour_gap_mm = None
            try:
                ov = self.mqtt.get_overlay()
                objs = (ov or {}).get("objects", []) if ov else []
                # target centre in pixels
                tcx = det_cx
                for o in objs:
                    ob = o.get("bbox")
                    oc = o.get("center")
                    if not oc:
                        continue
                    ocx = int(oc[0])
                    if abs(ocx - tcx) < 10:
                        continue  # this is (approximately) the target itself
                    # edge-to-edge pixel gap between target and this neighbour, ->mm
                    ow = int(ob[2]) if ob and len(ob) == 4 else 0
                    edge_px = abs(ocx - tcx) - (obj_w_px + ow) / 2.0
                    if edge_px > 0:
                        g = int(edge_px * best_depth / fx_w * 1000)
                        neighbour_gap_mm = g if neighbour_gap_mm is None else min(neighbour_gap_mm, g)
            except Exception as e:
                print(f"PICK: width/spacing calc warning: {e}", flush=True)
            # Choose a gripper CLOSE value sized to the object. joint6 semantics:
            # ~30 = fully OPEN, HIGHER = more CLOSED. The servo's usable closing travel
            # ENDS at ~140 — commands above that do not actuate further (the gripper
            # stops moving), so a value >140 fails to grip at all. Everything below is
            # derived from the object's measured width (from the detection bounding box:
            # obj_width_mm = bbox_width_px * depth / fx) — NOT a hardcoded close value —
            # and is hard-capped at the servo limit.
            #
            # Model (all width-driven):
            #   contact(width) = value at which the fingers first MEET the object surface.
            #     Anchored at the one calibrated point we trust — a ~40mm object contacts
            #     at ~140 — and sloped so a WIDER object stops the fingers SOONER (a lower
            #     value); closing further on a fat object just drives the fingers past the
            #     surface and never clamps. ~1.4 servo units per mm (the long-working slope).
            #       40mm -> 140 ;  48mm -> ~129 ;  67mm ball -> ~102
            #   grip_close = contact + firm margin, then CAPPED at the servo's closed limit.
            #     A margin closes PAST first contact for real clamping force (the gripper +
            #     cylinder are compliant, so a few units past contact is what actually grips).
            #
            # IMPORTANT (fix for "gripper not closing tight on the cylinder"): the servo's
            # usable closing travel goes to ~180, NOT 140 — the manual 'close' action
            # commands joint6=180 and grips firmly, and 'survey'/'lift' hold a carried
            # object at 140. The pick path previously capped grip_close at 140 with only a
            # +8 margin, so a narrow cylinder (<=40mm, contact>=140) closed to EXACTLY the
            # contact point with ZERO squeeze — it touched but never clamped.
            #
            # TUNING (fix: "gripper closed but the cylinder slipped back"): a prior change
            # raised the cap to 175 and the margin to 40 on the theory that the servo
            # actuates to ~180. Live hardware disproved it — a 43mm cylinder computed
            # grip_close=175, logged "closed ✓", and still slipped: the servo's usable
            # closing travel ENDS at ~140 and a command above that does NOT actuate, so the
            # fingers never clamped. Every historical HOLD was <=140. Cap restored to 140
            # (the real actuating limit) with a small +6 margin so a narrow object closes a
            # few units past first contact at the servo limit — matching the picks that held.
            # HARDWARE CALIBRATION 2026-11-02 (gripper-only sweep, operator watching): with
            # a 28.6mm (1 1/8 in) cylinder between the fingers, commanding joint6 140 did
            # NOT grip and 150 DID. So the servo actuates past 140 (the old cap left narrow
            # objects un-clamped), and the model is now anchored at that measured point.
            # The slope stays at the long-working 1.4 units/mm. The cap is raised to 170
            # (the sweep commanded up to 180 without fault).
            GRIP_SERVO_CLOSED_LIMIT = 170   # was 140; the 2026-11-02 sweep proved 150 actuates
            GRIP_REF_WIDTH_MM = 28.6        # measured anchor: this width grips at...
            GRIP_CONTACT_AT_REF = 150       # ...joint6 = 150 (operator-observed)
            GRIP_SERVO_PER_MM = 1.4         # fingers meet sooner (lower value) as width grows
            GRIP_FIRM_MARGIN = 4            # a few units past the grip point for slip resistance
            GRIP_SERVO_MIN = 95             # floor: a noisy width can't fling the gripper open

            if obj_width_mm:
                contact = GRIP_CONTACT_AT_REF - GRIP_SERVO_PER_MM * (obj_width_mm - GRIP_REF_WIDTH_MM)
            else:
                # No width (missing bbox and depth): fall back to the calibrated anchor.
                contact = GRIP_CONTACT_AT_REF
            grip_close = int(round(contact + GRIP_FIRM_MARGIN))
            # Cap at the servo's real closed limit (prevents the no-close regression) and
            # floor so a bad width can't open the gripper. Narrow objects whose contact is
            # already >=140 simply close to the 140 limit.
            grip_close = max(GRIP_SERVO_MIN, min(GRIP_SERVO_CLOSED_LIMIT, grip_close))
            self._grip_close_value = grip_close
            self._obj_width_mm = obj_width_mm
            self._neighbour_gap_mm = neighbour_gap_mm
            print(f"PICK: object_width={obj_width_mm}mm neighbour_gap={neighbour_gap_mm}mm "
                  f"-> grip_close={grip_close} (contact≈{int(round(contact))}, cap={GRIP_SERVO_CLOSED_LIMIT})", flush=True)
            # Warn (do not block) if a neighbour is close enough that a wide-open gripper
            # could disturb it; the width-sized close above already minimises the opening.
            if neighbour_gap_mm is not None and neighbour_gap_mm < 20:
                print(f"PICK: WARNING — neighbour only {neighbour_gap_mm}mm away; "
                      f"using minimal gripper opening to avoid disturbing it", flush=True)

            # Pixel → Camera frame
            cam_x = (px - cx_cam) * best_depth / fx
            cam_y = (py - cy_cam) * best_depth / fy
            cam_z = best_depth
            camera_location = np.array([cam_x, cam_y, cam_z])

            # Camera → World transform using FK + camera extrinsics
            from arm_interface.srv import ArmKinemarics
            fk_request = ArmKinemarics.Request()
            fk_request.cur_joint1 = float(init_joints[0])
            fk_request.cur_joint2 = float(init_joints[1])
            fk_request.cur_joint3 = float(init_joints[2])
            fk_request.cur_joint4 = float(init_joints[3])
            fk_request.cur_joint5 = float(init_joints[4])
            fk_request.kin_name = "fk"

            if not self.ik_client.wait_for_service(timeout_sec=3.0):
                print("PICK: FK service not available", flush=True)
                self.mqtt.pick_busy = False
                return

            fk_future = self.ik_client.call_async(fk_request)
            t0 = time.time()
            while not fk_future.done() and time.time() - t0 < 5.0:
                time.sleep(0.05)
            if not fk_future.done():
                print("PICK: FK timeout", flush=True)
                self.mqtt.pick_busy = False
                return

            fk_resp = fk_future.result()
            cur_end_pos = [fk_resp.x, fk_resp.y, fk_resp.z,
                           fk_resp.roll, fk_resp.pitch, fk_resp.yaw]

            # Camera → World transform
            import transforms3d as tfs
            import tf_transformations as tf_trans

            quat = tf_trans.quaternion_from_euler(cur_end_pos[3], cur_end_pos[4], cur_end_pos[5])
            qw, qx, qy, qz = quat[3], quat[0], quat[1], quat[2]
            end_rot = tfs.quaternions.quat2mat([qw, qx, qy, qz])
            EndPointMat = tfs.affines.compose(
                [cur_end_pos[0], cur_end_pos[1], cur_end_pos[2]], end_rot, [1, 1, 1])

            cam_rot = tfs.euler.euler2mat(0, 0, 0)
            CamPosMat = tfs.affines.compose(camera_location, cam_rot, [1, 1, 1])

            PoseEndMat = np.matmul(EndToCamMat, CamPosMat)
            WorldPose = np.matmul(EndPointMat, PoseEndMat)
            pose_T, _, _, _ = tfs.affines.decompose(WorldPose)

            # Apply calibration offsets
            pose_T[0] += x_offset
            pose_T[1] += y_offset
            pose_T[2] += z_offset

            # --- Round-object axis nudge (fix: "gripper closes on the FRONT edge of the
            # cylinder and it slips back") ------------------------------------------------
            # The depth camera measures the NEAR face of the object, so the projected world
            # target sits on the cylinder's front surface, ~radius in front of its axis.
            # With only the flat x_offset the fingers clamp that front rim; a round object
            # then cams backward out of the grip as they close. Boxes have a flat face and
            # do not need this. Live evidence: a yellow cylinder that landed at world X~0.29
            # -0.30 held; the green cylinder landed at X=0.283 (closer, 206mm) and slipped,
            # and with this +13mm nudge (X 0.283 -> 0.296) it held.
            # Push the grasp point back toward the axis by ~0.6*radius (0.3*width), clamped
            # so a noisy width cannot throw the target far. Self-scaling with measured width.
            _lbl = str(grasp_payload.get('label', '')).lower()
            if ('cylinder' in _lbl or 'ball' in _lbl) and obj_width_mm:
                axis_nudge_m = min(0.018, max(0.0, 0.3 * (obj_width_mm / 1000.0)))
                pose_T[0] += axis_nudge_m
                print(f"PICK: round-object axis nudge +{axis_nudge_m*1000:.0f}mm forward "
                      f"(width={obj_width_mm}mm) -> X={pose_T[0]:.4f}", flush=True)

            print(f"PICK: world target = [{pose_T[0]:.4f}, {pose_T[1]:.4f}, {pose_T[2]:.4f}]", flush=True)

            # --- Reach: creep the BASE, do not stretch the ARM ---------------------------
            # Good picks land at world X 0.29-0.30; on 2026-11-02 the approach stopped at
            # 228 mm, the pick read 242 mm and the target came out at X=0.328: IK still
            # solved by stretching (joint2 7.8 deg) and the gripper went past the cylinder.
            # Beyond PICK_REACH_MAX_X, drive the measured shortfall forward (closed loop,
            # arm still at init), re-track the object and restart the pick once.
            PICK_REACH_MAX_X, PICK_REACH_TARGET_X, PICK_CREEP_MAX_MM = 0.305, 0.292, 40
            if pose_T[0] > PICK_REACH_MAX_X:
                short_mm = int(round((pose_T[0] - PICK_REACH_TARGET_X) * 1000))
                room_mm = obj_depth_mm - 205      # keep the object deeper than ~205 mm (depth floor)
                if not grasp_payload.get("_reach_adjusted") and 0 < short_mm <= min(PICK_CREEP_MAX_MM, room_mm):
                    print(f"PICK: target X={pose_T[0]:.3f} beyond reach {PICK_REACH_MAX_X} — creeping the base "
                          f"forward {short_mm} mm, then re-measuring", flush=True)
                    res = self._drive_to("forward", float(short_mm), 0.0, None, None, threading.Event())
                    moved_m = float(res.get("achieved_mm") or 0.0) / 1000.0
                    print(f"PICK: creep {res.get('status')} achieved={res.get('achieved_mm')}mm", flush=True)
                    if res.get("status") != "drive_complete" or moved_m <= 0:
                        self._last_pick_ok = False
                        self.mqtt.pick_busy = False
                        self.mqtt.publish("auto-heal/pick/status", {
                            "status": "needs_closer", "reason": "reach_creep_failed",
                            "creep": {k: res.get(k) for k in ("status", "achieved_mm", "reason")},
                            "world_x": round(float(pose_T[0]), 4)})
                        return
                    # Where the object is in the image NOW: the base moved forward moved_m, the
                    # arm is in the same init pose, so move the measured 3D point back by that
                    # distance and project it through the same camera chain. (Re-tracking after
                    # the creep found no match on 2026-11-02 and the old pixel was used: it hit
                    # the cylinder's top edge, the grasp came out 23 mm high and closed on air.)
                    M = np.matmul(EndPointMat, EndToCamMat)
                    p_raw = np.matmul(M, np.append(camera_location, 1.0))
                    p_raw[0] -= moved_m
                    c_new = np.matmul(np.linalg.inv(M), p_raw)
                    if c_new[2] <= 0.05:
                        self._last_pick_ok = False
                        self.mqtt.pick_busy = False
                        self.mqtt.publish("auto-heal/pick/status", {"status": "failed", "reason": "reach_projection_invalid"})
                        return
                    u = int(round(fx * c_new[0] / c_new[2] + cx_cam))
                    v = int(round(fy * c_new[1] / c_new[2] + cy_cam))
                    print(f"PICK: after the {moved_m*1000:.0f} mm creep the object should be at pixel ({u},{v}) "
                          f"depth {c_new[2]*1000:.0f} mm (was ({px},{py}) {best_depth*1000:.0f} mm)", flush=True)
                    time.sleep(0.4)
                    self.mqtt.pick_busy = False
                    return self.execute_pick({**grasp_payload, "center": [u, v - aim_below],
                                              "_reach_adjusted": True, "_track_sig": track_sig,
                                              "_expect_depth_m": float(c_new[2])})
                print(f"PICK: needs_closer — target X={pose_T[0]:.3f} beyond reach {PICK_REACH_MAX_X} "
                      f"(shortfall {short_mm} mm, creep room {room_mm} mm"
                      f"{', already adjusted once' if grasp_payload.get('_reach_adjusted') else ''}). Not grasping.",
                      flush=True)
                self._last_pick_ok = False
                self._ensure_safe_to_drive(reason="object beyond arm reach")
                self.mqtt.pick_busy = False
                self.mqtt.publish("auto-heal/pick/status", {
                    "status": "needs_closer", "depth_mm": obj_depth_mm, "world_x": round(float(pose_T[0]), 4),
                    "reach_max_x": PICK_REACH_MAX_X, "reason": "beyond_arm_reach", "pixel": [px, py]})
                return
            # Remember the commanded grasp height: stacking needs how far below the gripper
            # the carried object's bottom hangs (grasp z - surface z at the pick).
            self._last_grasp_z = float(pose_T[2])

            # --- Request IK from MoveIt2 on Cosmos 3 via MQTT ---
            # NOTE: MoveIt2 planning disabled — not functioning yet.
            # Going directly to local IK solver.
            # import uuid
            # request_id = str(uuid.uuid4())[:8]
            # plan_request = {
            #     'target_x': float(pose_T[0]),
            #     'target_y': float(pose_T[1]),
            #     'target_z': float(pose_T[2]),
            #     'roll': 0.0,
            #     'pitch': 1.3962614,  # ~80° approach angle
            #     'yaw': 0.0,
            #     'request_id': request_id,
            # }
            # with self.mqtt.lock:
            #     self.mqtt.plan_result = None
            # self.mqtt.publish("auto-heal/moveit/plan_request", plan_request)
            # ... (MoveIt2 wait loop removed) ...

            # Go directly to local IK
            print("PICK: using local IK solver...", flush=True)
            self._pick_fallback_local_ik(pose_T)
            return

        def _pick_fallback_local_ik(self, pose_T):
            """Fallback: use local IK if MoveIt2 is unavailable."""
            print("PICK: using local IK fallback...", flush=True)
            from arm_interface.srv import ArmKinemarics

            # Clamp tolerance: if the IK solution must be clamped by more than this many
            # degrees (summed across joints), the gripper will miss the object. In that
            # case we report 'needs_closer' instead of 'success' so the cloud agent
            # drives closer and retries, rather than grasping air.
            CLAMP_OK_DEG = 3

            # Try multiple pitch angles — steep approach may be unreachable at max distance
            pitches_to_try = [1.3962614, 1.0, 0.7, 0.5]

            chosen_clamp_diff = 0
            for pitch in pitches_to_try:
                ik_request = ArmKinemarics.Request()
                ik_request.tar_x = float(pose_T[0])
                ik_request.tar_y = float(pose_T[1])
                ik_request.tar_z = float(pose_T[2])
                ik_request.kin_name = "ik"
                ik_request.roll = 0.0
                ik_request.pitch = pitch
                ik_request.yaw = 0.0

                ik_future = self.ik_client.call_async(ik_request)
                t0 = time.time()
                while not ik_future.done() and time.time() - t0 < 5.0:
                    time.sleep(0.05)
                if not ik_future.done():
                    print("PICK: local IK timeout", flush=True)
                    return

                ik_resp = ik_future.result()
                # DIAGNOSTIC (inconsistent miss investigation 2026): log the RAW IK
                # solution BEFORE any clamping, so a miss can be correlated with a joint
                # being silently truncated. Suspected cause of distance/angle-dependent
                # short-fall: joint4 is clamped to <=90 below; when the IK genuinely needs
                # joint4>90 to tilt the wrist down onto a close/steep target, truncation
                # under-tilts the wrist and the fingertip lands IN FRONT of the object —
                # yet 'valid' still reports a clean success. This log reveals exactly that.
                print(f"PICK: RAW IK @pitch={pitch:.2f} -> j1={ik_resp.joint1:.1f} "
                      f"j2={ik_resp.joint2:.1f} j3={ik_resp.joint3:.1f} "
                      f"j4={ik_resp.joint4:.1f} (j4 will be clamped to min(90,j4)="
                      f"{min(90, int(ik_resp.joint4))}{' <<< TRUNCATED' if int(ik_resp.joint4) > 90 else ''})",
                      flush=True)
                joints = [0] * 6
                joints[0] = 180 - int(ik_resp.joint1)
                joints[1] = int(ik_resp.joint2)
                joints[2] = int(ik_resp.joint3)
                joints[3] = min(90, int(ik_resp.joint4))
                joints[4] = 90
                joints[5] = 30

                valid = all(0 <= j <= 180 for j in joints)
                if valid:
                    chosen_clamp_diff = 0
                    print(f"PICK: local IK OK at pitch={pitch:.2f}, joints={joints}", flush=True)
                    break
                else:
                    # Compute how far out of range the raw solution is. Small clamp = the
                    # servos absorb minor overreach and still hit the target. Large clamp =
                    # the arm cannot actually reach and would miss.
                    clamped = [max(0, min(180, j)) for j in joints]
                    diff = sum(abs(joints[i] - clamped[i]) for i in range(5))
                    if diff <= CLAMP_OK_DEG:
                        joints = clamped
                        chosen_clamp_diff = diff
                        print(f"PICK: local IK at pitch={pitch:.2f}, minor clamp joints={joints} (diff={diff}°)", flush=True)
                        break
                    elif diff <= 15:
                        # Reachable-but-marginal: move the arm to the best pose AND report
                        # needs_closer so the agent approaches and retries.
                        joints = clamped
                        chosen_clamp_diff = diff
                        print(f"PICK: local IK at pitch={pitch:.2f}, LARGE clamp joints={joints} (diff={diff}°) — will report needs_closer", flush=True)
                        break
                    else:
                        bad = [(i+1, j) for i, j in enumerate(joints) if j < 0 or j > 180]
                        print(f"PICK: pitch={pitch:.2f} too far out of range (joints: {bad}, diff={diff}°), trying next...", flush=True)
            else:
                print("PICK: ABORT — all pitch angles failed local IK", flush=True)
                self.mqtt.pick_busy = False
                self.mqtt.publish("auto-heal/pick/status", {"status": "failed", "reason": "ik_unreachable", "target": [float(pose_T[0]), float(pose_T[1]), float(pose_T[2])]})
                return

            self.__class__._grasp_joints = list(joints)

            arm = ArmJoints()
            arm.joint1 = joints[0]
            arm.joint2 = joints[1]
            arm.joint3 = joints[2]
            arm.joint4 = joints[3]
            arm.joint5 = joints[4]
            arm.joint6 = joints[5]
            arm.time = 2000
            self.pub_arm_joints.publish(arm)
            # Update _arm_joints so lift/place know the current arm1 angle
            self._arm_joints = list(joints)
            # The arm is now extended toward the object — unsafe to drive until it is
            # retracted (see _ensure_safe_to_drive).
            self._arm_deployed = True
            # Wait only slightly longer than the commanded move (arm.time=2000ms). This
            # is the extend-to-object move, so the arm MUST be settled before the gripper
            # closes — but 3.5s was 1.5s of dead margin over the 2.0s move. Trimmed to
            # 2.3s (0.3s buffer for serial/jitter on this larger sweep), reclaiming ~1.2s
            # per pick while still fully covering the commanded motion.
            time.sleep(2.3)

            # --- Pre-narrow the gripper to JUST CLEAR the object -----------------------
            # The arm reaches with the gripper fully open (joint6~30), which is wide
            # enough to knock a neighbouring cylinder while descending/closing. Pre-open
            # to only slightly wider than the measured object so it clears the target but
            # not the neighbour. joint6: ~30=fully open, ~140=closed on a ~30mm object.
            # Map object width -> a pre-open between the two, biased open by a clearance.
            ow = getattr(self, "_obj_width_mm", None)
            if ow:
                # joint6: ~30 = fully OPEN, higher = narrower. The gripper must pre-open
                # WIDER than the object so the fingers pass AROUND it before closing.
                # A wider object needs a wider opening (a LOWER joint6). Slope chosen so a
                # ~40mm cylinder is UNCHANGED (~90, the verified-good value) while a wider
                # object opens much more — the ~67mm tennis ball needed ~1cm (≈17 servo)
                # MORE opening than the first estimate, so the slope is steepened to
                # ~2.3 servo/mm and the floor lowered to 25 so the ball can reach it.
                #   ~40mm -> ~90 (cylinder, unchanged) ;  ~67mm -> ~28 (ball) ;  clamp [25,100].
                pre_open = int(round(90 - 2.3 * (ow - 40)))
                pre_open = max(25, min(100, pre_open))
                gm = ArmJoint(); gm.id = 6; gm.joint = pre_open; gm.time = 1200
                self.pub_single_joint.publish(gm)
                self._arm_joints[5] = pre_open
                time.sleep(1.3)
                print(f"PICK: pre-opened gripper to {pre_open} for {ow}mm object "
                      f"(wide enough to clear it before closing)", flush=True)

            # Depth of the target in mm (planar distance from base) for agent context.
            depth_mm = int(round((float(pose_T[0]) ** 2 + float(pose_T[1]) ** 2) ** 0.5 * 1000))
            target = [float(pose_T[0]), float(pose_T[1]), float(pose_T[2])]

            if chosen_clamp_diff > CLAMP_OK_DEG:
                # The arm moved to its best reachable pose but it is NOT on the object.
                # Retract to a travel-safe pose so the follow-up approach does not
                # drive with the arm extended.
                self._last_pick_ok = False
                self._ensure_safe_to_drive(reason="pick needs closer approach")
                self.mqtt.publish("auto-heal/pick/status", {
                    "status": "needs_closer",
                    "clamp_diff": chosen_clamp_diff,
                    "depth_mm": depth_mm,
                    "joints": joints,
                    "source": "local_ik",
                    "target": target,
                    "arm_retracted": True,
                })
                self.mqtt.pick_busy = False
                print(f"PICK: best-effort pose was {chosen_clamp_diff}° clamped — "
                      f"arm retracted, reported needs_closer", flush=True)
                return

            if getattr(self, "_probe_mode", False):
                # CALIBRATION PROBE: the arm is now at the COMPUTED grasp pose with the
                # gripper still OPEN. Do NOT enable hold. The operator visually compares
                # where the open gripper sits vs the actual object and reports the miss
                # (dx forward, dy left/right, dz up/down); we then set x/y/z_offset.
                self._last_pick_ok = False
                self._probe_mode = False
                self.mqtt.publish("auto-heal/pick/status", {
                    "status": "probe",
                    "world_target": target,
                    "current_offsets": {"x": 0.0345, "y": 0.012, "z": 0.004},
                    "grip_close_value": int(getattr(self, "_grip_close_value", 140)),
                    "object_width_mm": getattr(self, "_obj_width_mm", None),
                    "note": "arm at computed grasp pose, gripper OPEN. Report miss dx/dy/dz.",
                })
                self.mqtt.pick_busy = False
                print(f"PROBE: arm at computed grasp target {target} — gripper OPEN, "
                      f"not closing. Report how far the gripper is from the object "
                      f"(dx forward+, dy left+, dz up+ in mm).", flush=True)
                return

            self._last_pick_ok = True
            self.mqtt.publish("auto-heal/pick/status", {"status": "success", "joints": joints, "source": "local_ik", "target": target,
                "object_width_mm": getattr(self, "_obj_width_mm", None),
                "neighbour_gap_mm": getattr(self, "_neighbour_gap_mm", None),
                "grip_close_value": int(getattr(self, "_grip_close_value", 140))})
            self.mqtt.pick_busy = False
            print("PICK: arm at object (local IK) ✓", flush=True)

        def execute_hold(self):
            """HOLD: Close gripper to grasp the object.

            Refused unless the most recent pick succeeded. After a needs_closer or
            failed pick the arm has been retracted and there is nothing between the
            gripper fingers — closing it would grasp air and make the rest of the
            sequence (lift/place) meaningless while appearing to work.
            """
            if not self._last_pick_ok:
                print("HOLD: REFUSED — last pick did not succeed (gripper would close on "
                      "nothing). Approach closer and retry pick first.", flush=True)
                self.mqtt.publish("auto-heal/pick/status", {
                    "status": "hold_refused",
                    "reason": "no_successful_pick",
                })
                return False
            print("HOLD: closing gripper...", flush=True)
            grip_close = int(getattr(self, "_grip_close_value", 140))
            gripper_msg = ArmJoint()
            gripper_msg.id = 6
            gripper_msg.joint = grip_close
            gripper_msg.time = 2000
            self.pub_single_joint.publish(gripper_msg)
            time.sleep(2.5)
            print(f"HOLD: gripper closed ({grip_close}) ✓", flush=True)
            # An object is now gripped. Retracting to the empty travel pose would
            # drop it, so travel uses the carry pose from here until release/place.
            self._carrying = True

        def execute_lift(self):
            """LIFT: Raise arm to carry pose (object held). Preserves arm1 rotation."""
            print("LIFT: raising arm...", flush=True)
            # Preserve arm1 angle from pick (don't force to center)
            current_joint1 = self._joint1_servo_value()
            # Hold the gripper at the SAME value the grasp closed to — not a fixed 140.
            # Hardcoding 140 would RELAX a firmer grasp (e.g. a 40mm cylinder grips at
            # ~160) and the object could slip or drop during the lift.
            grip_hold = int(getattr(self, "_grip_close_value", 140))
            arm = ArmJoints()
            arm.joint1 = current_joint1
            arm.joint2 = 180
            arm.joint3 = 0
            arm.joint4 = 0
            arm.joint5 = 90
            arm.joint6 = grip_hold  # keep gripper closed at the grasp's firm value
            arm.time = 2000
            self.pub_arm_joints.publish(arm)
            self._arm_joints = [current_joint1, 180, 0, 0, 90, grip_hold]
            self._joint1_is_servo = True
            # Lifted to the carry pose — this IS the travel-safe pose while carrying.
            self._arm_deployed = False
            time.sleep(2.5)
            print(f"LIFT: arm raised (joint1={current_joint1}) ✓", flush=True)

        def execute_release(self):
            """RELEASE: Open gripper to drop object."""
            print("RELEASE: opening gripper...", flush=True)
            gripper_msg = ArmJoint()
            gripper_msg.id = 6
            gripper_msg.joint = 30
            gripper_msg.time = 1500
            self.pub_single_joint.publish(gripper_msg)
            time.sleep(2.0)
            self._carrying = False
            print("RELEASE: gripper open (30) ✓", flush=True)

        def _fk_call(self, fk_joints):
            """Forward-kinematics service response for the given arm joints, or None."""
            from arm_interface.srv import ArmKinemarics

            fk_request = ArmKinemarics.Request()
            fk_request.cur_joint1 = float(fk_joints[0])
            fk_request.cur_joint2 = float(fk_joints[1])
            fk_request.cur_joint3 = float(fk_joints[2])
            fk_request.cur_joint4 = float(fk_joints[3])
            fk_request.cur_joint5 = float(fk_joints[4])
            fk_request.kin_name = "fk"

            if not self.ik_client.wait_for_service(timeout_sec=3.0):
                print("PLACE_AT: FK service unavailable", flush=True)
                return None
            fut = self.ik_client.call_async(fk_request)
            t0 = time.time()
            while not fut.done() and time.time() - t0 < 5.0:
                time.sleep(0.05)
            if not fut.done():
                print("PLACE_AT: FK timeout", flush=True)
                return None
            return fut.result()

        def _cam_to_world_matrix(self, fk_joints):
            """4x4 camera->world transform at the given arm joints (one FK call), or None.
            The camera is mounted on the arm, so callers MUST pass the joints the arm is
            ACTUALLY at."""
            import transforms3d as tfs
            import tf_transformations as tf_trans

            fk = self._fk_call(fk_joints)
            if fk is None:
                return None
            quat = tf_trans.quaternion_from_euler(fk.roll, fk.pitch, fk.yaw)
            end_rot = tfs.quaternions.quat2mat([quat[3], quat[0], quat[1], quat[2]])
            EndPointMat = tfs.affines.compose([fk.x, fk.y, fk.z], end_rot, [1, 1, 1])
            return np.matmul(EndPointMat, STACK_END_TO_CAM)

        def _fk_end_pose(self, joints):
            """(x, y, z, pitch) of the gripper point for commanded servo joints, or None."""
            fk = self._fk_call(joints)
            if fk is None:
                return None
            return (float(fk.x), float(fk.y), float(fk.z), float(fk.pitch))

        def _fk_end_z(self, joints):
            """World z of the gripper point for commanded servo joints (one FK call), or None."""
            M = self._cam_to_world_matrix(joints)
            if M is None:
                return None
            # _cam_to_world_matrix = EndPointMat @ STACK_END_TO_CAM; recover the end point.
            End = M @ np.linalg.inv(STACK_END_TO_CAM)
            return float(End[2, 3])

        def _pixel_to_world(self, px, py, depth_m, fk_joints):
            """Convert a pixel + depth into a world-frame position, using FK at the
            supplied arm joints. Returns numpy [x, y, z] in metres, or None.

            Same transform chain the pick path uses: pixel -> camera frame -> end-effector
            frame (fixed camera mount) -> world via forward kinematics."""
            M = self._cam_to_world_matrix(fk_joints)
            if M is None:
                return None
            return project_pixels(M, [px], [py], [depth_m])[0]

        def execute_place_at(self, payload):
            """Place the carried object at a position defined RELATIVE to a reference
            object that the operator named (e.g. "to the left of the red cylinder").

            Previously the only placement primitives were place_left/place_right/place,
            which rotate arm1 to a FIXED angle and drop the object. They ignore where the
            reference object actually is, so "place it left of the red cylinder" merely
            swung the arm left and released. This computes a real target.

            Requires: the arm is at the SURVEY pose (same camera geometry as pick init,
            gripper closed) and the supplied pixel was detected at that pose, so the
            coordinates are valid. Payload:
              {"center": [px, py], "side": "left"|"right"|"front"|"back", "offset_mm": 70, "label": str}
            """
            label = payload.get("label", "reference")
            side = (payload.get("side") or "left").lower()
            offset_mm = int(payload.get("offset_mm") or 70)

            if not self._carrying:
                print("PLACE_AT: REFUSED — not carrying an object", flush=True)
                self.mqtt.publish("auto-heal/place/status",
                                  {"status": "failed", "reason": "not_carrying"})
                return
            if not payload.get("center"):
                print("PLACE_AT: REFUSED — no reference pixel supplied", flush=True)
                self.mqtt.publish("auto-heal/place/status",
                                  {"status": "failed", "reason": "no_reference"})
                return

            self.mqtt.pick_busy = True
            try:
                px = int(payload["center"][0])
                py = int(payload["center"][1])

                # The arm must be at the survey pose for the transform to be valid. A PANNED
                # survey (arm base rotated, joints 2-5 unchanged) is valid too: FK uses the
                # actual base angle (kinematics convention K = 180 - servo).
                grip_now = int(getattr(self, "_grip_close_value", 140))
                if list(self._arm_joints[1:5]) == [130, 0, 5, 90]:
                    k1 = 180 - self._joint1_servo_value()
                    survey_joints = [k1, 130, 0, 5, 90, grip_now]
                    if k1 != 90:
                        print(f"PLACE_AT: using panned survey (K1={k1}, pan {k1 - 90:+d} deg)", flush=True)
                else:
                    survey_joints = [90, 130, 0, 5, 90, grip_now]
                if list(self._arm_joints[1:5]) != [130, 0, 5, 90]:
                    print(f"PLACE_AT: arm at {self._arm_joints[:5]}, moving to survey "
                          f"pose {survey_joints[:5]} first", flush=True)
                    self._publish_arm_pose(survey_joints, move_time=2000)
                    time.sleep(2.5)
                    print("PLACE_AT: WARNING — arm moved after detection; reference "
                          "pixel may be stale", flush=True)

                time.sleep(1.0)  # let depth settle

                # Depth at the reference object
                with depth_lock:
                    depth_image = latest_depth
                if depth_image is None:
                    raise RuntimeError("no depth image")
                ref_depth_mm = self._read_depth_at(px, py, depth_image)
                depth_src = "window_31px"
                if ref_depth_mm is None:
                    ref_depth_mm, depth_src = self._read_reference_depth_fallback(px, py, depth_image)
                if ref_depth_mm is None:
                    raise RuntimeError("no valid depth at reference pixel")
                print(f"PLACE_AT: reference '{label}' at pixel ({px},{py}), "
                      f"depth={ref_depth_mm}mm ({depth_src})", flush=True)

                ref_world = self._pixel_to_world(px, py, ref_depth_mm / 1000.0, survey_joints)
                if ref_world is None:
                    raise RuntimeError("world transform failed")
                print(f"PLACE_AT: reference world = [{ref_world[0]:.4f}, "
                      f"{ref_world[1]:.4f}, {ref_world[2]:.4f}]", flush=True)

                if side in ("top", "on", "onto", "on_top", "atop", "stack"):
                    self._execute_stack_on(payload, label, px, py, ref_depth_mm,
                                           ref_world, depth_image, survey_joints)
                    return

                # Direction offset relative to the reference object.
                #   left/right -> lateral (world y). World y is NEGATIVE toward
                #     image-right (verified from the grasp calibration analysis), so the
                #     operator's "left" is +y.
                #   front/back -> depth (world x). "front of the reference" (operator's
                #     view) means BETWEEN the reference and the robot, i.e. CLOSER =
                #     SMALLER x; "back"/"behind" is further out = LARGER x.
                off = offset_mm / 1000.0
                tx, ty, tz = float(ref_world[0]), float(ref_world[1]), float(ref_world[2])
                if side in ("left", "right"):
                    ty += off if side == "left" else -off
                elif side in ("front", "back", "behind"):
                    tx += -off if side == "front" else off
                else:
                    # Unknown direction: default to left rather than silently coercing to
                    # right (the old `else -dy` bug that made "front" place to the right).
                    print(f"PLACE_AT: WARNING — unknown side '{side}', defaulting to left", flush=True)
                    ty += off
                target = [tx, ty, tz]
                # Same forward calibration the pick path uses.
                target[0] += 0.035
                print(f"PLACE_AT: placing {offset_mm}mm to the {side} -> "
                      f"target = [{target[0]:.4f}, {target[1]:.4f}, {target[2]:.4f}]", flush=True)

                # Solve IK for the placement target (reuse the pick IK strategy).
                joints, place_pitch = self._solve_place_ik(target)
                if joints is None:
                    raise RuntimeError("placement target unreachable")

                print(f"PLACE_AT: moving arm to place pose {joints}", flush=True)
                self._publish_arm_pose(joints[:5] + [int(getattr(self, "_grip_close_value", 140))], move_time=2000)
                self._arm_deployed = True
                time.sleep(3.0)

                # LOWER-BEFORE-RELEASE: do not drop from the carry height. Descend to
                # just above the surface so the object is SET DOWN. The descent MUST stay
                # in the SAME arm configuration as the reach pose — we force the lowered
                # IK to the pitch the place pose solved at (place_pitch). Previously the
                # lower re-solved from scratch and could pick a DIFFERENT pitch than the
                # reach pose (e.g. front targets reach at pitch 1.0 but the lower solved
                # at 1.4), swinging the wrist and driving the gripper THROUGH the platform
                # — the "pushed too far down" on front placement. Side placements were
                # unaffected only because they reach and lower at the same pitch (1.4).
                #
                # The lowered z is also floored at a safe surface height so a bad IK can
                # never command below the table. 30mm (was 45mm) is enough to set a short
                # object down without ramming the surface.
                PLACE_LOWER_M = 0.030            # descend ~30mm toward the surface
                PLACE_MIN_Z = 0.11               # never command the gripper below this z
                low_z = max(PLACE_MIN_Z, target[2] - PLACE_LOWER_M)
                low_target = [target[0], target[1], low_z]
                low_joints, _ = self._solve_place_ik(low_target, force_pitch=place_pitch)
                if low_joints is not None:
                    print(f"PLACE_AT: lowering to z={low_z:.4f} (pitch={place_pitch:.2f}, "
                          f"same as reach) before release, joints={low_joints}", flush=True)
                    self._publish_arm_pose(low_joints[:5] + [int(getattr(self, "_grip_close_value", 140))], move_time=1500)
                    time.sleep(1.8)
                else:
                    print("PLACE_AT: lowered target unreachable at reach pitch; releasing "
                          "at reach height (no lower)", flush=True)

                # Release
                grip = ArmJoint()
                grip.id = 6
                grip.joint = 30
                grip.time = 1500
                self.pub_single_joint.publish(grip)
                time.sleep(1.8)
                self._carrying = False
                print("PLACE_AT: released ✓", flush=True)

                # Return to travel pose
                self._publish_arm_pose([90, 130, 0, 5, 90, 0], move_time=2000)
                self._arm_deployed = False
                time.sleep(2.0)

                self.mqtt.publish("auto-heal/place/status", {
                    "status": "success", "reference": label, "side": side,
                    "offset_mm": offset_mm, "target": target, "joints": joints,
                })
                print(f"PLACE_AT: complete — placed {offset_mm}mm {side} of '{label}' ✓", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"PLACE_AT: FAILED — {e}", flush=True)
                # Measured reference depth (if read before the failure), so the agent can
                # size a forward step instead of guessing (a 500 ms step from 263 mm put the
                # reference inside the depth camera's minimum range, 2026-11-01).
                status = {"status": "failed", "reason": str(e)[:300],
                          "ref_depth_mm": locals().get("ref_depth_mm")}
                # Structured cause (PlaceRefusal): failure_kind + measured numbers, so the agent
                # does not have to parse the text, and a small JPEG of what the depth camera
                # saw on the reference (episode diagnostics, 2026-11-02 sparse-depth failures).
                kind = getattr(e, "kind", None)
                if kind:
                    status["failure_kind"] = kind
                    for k, v in (getattr(e, "info", None) or {}).items():
                        if v is not None and k != "ref_depth_mm":
                            status[k] = v
                diag = getattr(self, "_last_place_diag", None)
                if diag:
                    status["diag_jpg_b64"] = base64.b64encode(diag).decode("ascii")
                self.mqtt.publish("auto-heal/place/status", status)
            finally:
                self._last_place_diag = None
                self.mqtt.pick_busy = False

        def _execute_stack_on(self, payload, label, px, py, ref_depth_mm, ref_world,
                              depth_image, survey_joints):
            """Place the carried object ON TOP of the reference (stacking).

            Measures the reference's top edge and width from the depth image, computes the
            carried object's contact height, verifies IK reach for hover/release, then (unless
            payload.dry_run) hovers above, descends slowly, releases just above contact and
            lifts straight up before retracting. Called from execute_place_at's try/except,
            so an exception here is reported as a failed placement.

            dry_run: measure + IK-check only, no motion towards the target. Status
            'dry_run_ok' (or failed with a reason) carries the numbers for review."""
            dry_run = bool(payload.get("dry_run"))
            carried_mm = payload.get("carried_height_mm")
            carried_h = (float(carried_mm) / 1000.0) if carried_mm else None

            with frame_lock:
                frame = None if latest_frame is None else latest_frame.copy()
            if frame is None:
                raise RuntimeError("stack: no colour frame")
            if frame.shape[:2] != depth_image.shape[:2]:
                raise RuntimeError(f"stack: colour {frame.shape[:2]} and depth "
                                   f"{depth_image.shape[:2]} sizes differ")
            # latest_frame is the raw camera image (rgb8); segment_seed_color expects BGR.
            mask = segment_reference(np.ascontiguousarray(frame[..., ::-1]), px, py)
            if mask is None:
                raise RuntimeError("stack: could not segment the reference by colour at its "
                                   "centre pixel (low saturation or pixel not on the object)")
            M = self._cam_to_world_matrix(survey_joints)
            if M is None:
                raise RuntimeError("stack: forward kinematics failed")
            obj_xyz, ring_xyz, near_xyz, seg = object_and_ring_points(mask, depth_image, M)
            meas = stack_geometry_from_points(obj_xyz, ring_xyz, near_xyz)
            print(f"STACK: seg={seg} geo={ {k: (round(v, 4) if isinstance(v, float) else v) for k, v in meas.items()} }",
                  flush=True)
            if not meas["ok"]:
                self._last_place_diag = render_depth_diag(
                    np.ascontiguousarray(frame[..., ::-1]), depth_image, mask, px, py)
                mp, mv = int(seg.get("mask_px", 0)), int(seg.get("mask_valid_px", 0))
                raise PlaceRefusal(
                    "depth_coverage_low",
                    "stack: " + meas["reason"] + f"; only {int(round(100.0 * mv / mp)) if mp else 0}% "
                    f"of the reference's pixels have valid depth",
                    ref_depth_mm=ref_depth_mm, valid_depth_pct=int(round(100.0 * mv / mp)) if mp else 0,
                    n_body=0, mask_px=mp, mask_valid_px=mv)
            # Measurement quality gate. Hardware 2026-11-02: at ~198 mm camera depth the
            # depth camera saw only ~550 points on the reference body (good stacks: 2200-4000),
            # the radius fell back to the default, the centre landed ~13 mm off, and the stacked
            # cylinder toppled. Refuse instead of stacking on a guessed geometry. A refusal says
            # WHICH problem it is: genuinely too close (< STACK_NEAR_DEPTH_MM) or sparse depth
            # coverage at a normal range (where backing off does not help).
            refusal = classify_reference_measurement(meas, seg, ref_depth_mm)
            if refusal is not None:
                kind, msg, info = refusal
                self._last_place_diag = render_depth_diag(
                    np.ascontiguousarray(frame[..., ::-1]), depth_image, mask, px, py)
                raise PlaceRefusal(kind, msg, ref_depth_mm=ref_depth_mm, **info)
            geo = compute_stack_target(meas, carried_h, getattr(self, "_last_grasp_z", None))
            geo.update(ref_h=meas["ref_h"], ref_r=meas["ref_r"], z_top=meas["top_z"])

            hover_j, pitch = self._solve_place_ik(geo["hover"])
            if hover_j is None:
                raise RuntimeError(f"stack target unreachable (hover z={geo['hover'][2]:.3f}, "
                                   f"x={geo['hover'][0]:.3f})")
            rel_j, _ = self._solve_place_ik(geo["release"], force_pitch=pitch)
            if rel_j is None:
                raise RuntimeError(f"stack target unreachable (release z={geo['release'][2]:.3f} "
                                   f"at pitch {pitch:.2f})")
            # The servos take whole degrees, so the commanded joints land a few mm off the IK
            # target. Check the ACTUAL commanded pose with FK and, if z is off, re-solve once
            # with the error subtracted; keep whichever command lands closer. If it still misses
            # by more than the tolerance, search +-1 deg on joints 2-4 for the integer combination
            # whose FK height is closest (same xy and pitch) before giving up.
            want_z = geo["release"][2]
            fk_z = self._fk_end_z(rel_j)
            fk_z1 = fk_z
            if fk_z is not None and abs(fk_z - want_z) > STACK_FK_TOL_M:
                adj = list(geo["release"])
                adj[2] = want_z - (fk_z - want_z)
                j2, _ = self._solve_place_ik(adj, force_pitch=pitch)
                z2 = self._fk_end_z(j2) if j2 is not None else None
                if z2 is not None and abs(z2 - want_z) < abs(fk_z - want_z):
                    rel_j, fk_z = j2, z2
            if fk_z is not None and abs(fk_z - want_z) > STACK_FK_TOL_M:
                rj, pose, n_eval = refine_release_joints(rel_j, geo["release"], self._fk_end_pose)
                if pose is not None and abs(pose[2] - want_z) < abs(fk_z - want_z):
                    print(f"STACK: joint refinement {rel_j} -> {rj}: release z error "
                          f"{(fk_z - want_z) * 1000:+.1f} -> {(pose[2] - want_z) * 1000:+.1f} mm "
                          f"({n_eval} FK evaluations)", flush=True)
                    rel_j, fk_z = rj, pose[2]
                else:
                    print(f"STACK: joint refinement found nothing better ({n_eval} FK evaluations)",
                          flush=True)
            print(f"STACK: release want z={want_z:.4f}, commanded joints reach z="
                  f"{(fk_z if fk_z is not None else float('nan')):.4f} (first solve "
                  f"{(fk_z1 if fk_z1 is not None else float('nan')):.4f})", flush=True)
            # Refuse a release the arm cannot actually make. Hardware 2026-11-01: at full
            # extension (shoulder joint2 at its 0 deg limit, IK clamped 1-2 deg) the
            # commanded pose released 4.7 mm above the planned height and the arm sags
            # further there, so the stacked cylinder fell over. Report it as unreachable
            # (the agent then repositions) instead of dropping it.
            at_limit = rel_j[1] <= STACK_JOINT2_MIN_DEG or hover_j[1] <= STACK_JOINT2_MIN_DEG
            # Any joint within 1 deg of its 0/180 servo limit means the IK was clamped and the
            # gripper cannot hold the planned pose (2026-11-02: wrist joint4 = 0 after a 3 deg
            # clamp at short reach -> the stack landed off-centre and toppled).
            limit_j = [i + 1 for i, j in enumerate(list(rel_j[:5]) + list(hover_j[:5]))
                       if j <= 1 or j >= 179]
            if limit_j:
                close = geo["ref_reach"] < STACK_CLOSE_REACH_M
                raise PlaceRefusal(
                    "too_close" if close else "unreachable",
                    f"stack target {'too close' if close else 'unreachable'}: joint(s) "
                    f"{sorted({(k - 1) % 5 + 1 for k in limit_j})} at their limit (clamped IK) for the "
                    f"hover/release pose at reach {geo['ref_reach']:.3f} m — "
                    f"{'back the base off a little' if close else 'move the base closer to the reference'}",
                    ref_depth_mm=ref_depth_mm, ref_reach_m=round(geo["ref_reach"], 3))
            if at_limit:
                raise PlaceRefusal(
                    "unreachable",
                    f"stack target unreachable: shoulder at its limit (joint2={rel_j[1]} deg, full "
                    f"extension); reference centre x={meas['cx']:.3f} y={meas['cy']:.3f} m is too far "
                    f"to stack precisely — move the base closer to the reference",
                    ref_depth_mm=ref_depth_mm, ref_reach_m=round(geo["ref_reach"], 3))
            if fk_z is None or abs(fk_z - want_z) > STACK_FK_MAX_ERR_M:
                miss = abs((fk_z or 0) - want_z) * 1000
                raise PlaceRefusal(
                    "height_miss",
                    f"release height cannot be hit within {STACK_FK_MAX_ERR_M * 1000:.0f} mm with "
                    f"whole-degree servos (best miss {miss:.1f} mm at reach {geo['ref_reach']:.3f} m); "
                    f"this is NOT a distance problem — a small change of base position or arm pan "
                    f"changes the joint rounding",
                    ref_depth_mm=ref_depth_mm, miss_mm=round(miss, 1),
                    ref_reach_m=round(geo["ref_reach"], 3))

            report = {
                "reference": label, "side": "top",
                "ref_height_mm": round(geo["ref_h"] * 1000), "ref_radius_mm": round(geo["ref_r"] * 1000),
                "carried_height_mm": round(geo["carried_h"] * 1000),
                "bottom_offset_mm": round(geo["bottom_offset"] * 1000),
                "offset_source": geo["offset_source"],
                "ref_top_z": round(geo["z_top"], 4),
                "surface_z": round(meas["table_z"], 4),
                "ref_centre_xy": [round(meas["cx"], 4), round(meas["cy"], 4)],
                "ref_reach_m": round(geo["ref_reach"], 4),
                "reach_correction_mm": round(geo["reach_correction"] * 1000, 1),
                "mask_px": seg["mask_px"], "depth_pts": seg["mask_valid_px"],
                "target": [round(v, 4) for v in geo["release"]],
                "hover_z": round(geo["hover"][2], 4),
                "release_fk_z": round(fk_z, 4) if fk_z is not None else None,
                "joints": rel_j, "pitch": round(pitch, 2),
            }
            if dry_run:
                print(f"STACK: DRY RUN ok — {report}", flush=True)
                self.mqtt.publish("auto-heal/place/status", {"status": "dry_run_ok", **report})
                return

            # Real run: hover above, descend slowly, release just above contact, lift straight up.
            print(f"STACK: hovering at {hover_j}", flush=True)
            self._publish_arm_pose(hover_j[:5] + [int(getattr(self, "_grip_close_value", 140))], move_time=2500)
            self._arm_deployed = True
            time.sleep(3.2)
            print(f"STACK: descending to release pose {rel_j} (z={geo['release'][2]:.3f})", flush=True)
            self._publish_arm_pose(rel_j[:5] + [int(getattr(self, "_grip_close_value", 140))], move_time=3000)
            time.sleep(3.4)
            grip = ArmJoint()
            grip.id = 6
            grip.joint = 30
            grip.time = 1500
            self.pub_single_joint.publish(grip)
            time.sleep(1.8)
            self._carrying = False
            print("STACK: released ✓ — lifting straight up before retracting", flush=True)
            self._publish_arm_pose(hover_j[:5] + [30], move_time=1800)
            time.sleep(2.2)
            self._publish_arm_pose([90, 130, 0, 5, 90, 0], move_time=2000)
            self._arm_deployed = False
            time.sleep(2.0)
            self.mqtt.publish("auto-heal/place/status", {"status": "success", **report})
            print(f"STACK: complete — placed on top of '{label}' ✓", flush=True)

        def _solve_place_ik(self, target, force_pitch=None):
            """IK for a placement target. Returns (joints, pitch) or (None, None).

            force_pitch: if given, ONLY try that pitch. The lower-before-release step
            passes the pitch the place pose solved at, so the descent stays in the SAME
            arm configuration (a true vertical drop) instead of re-picking a different
            pitch — a pitch change between the reach pose and the lowered pose swings the
            wrist and drove the gripper into the platform on near/front targets.
            """
            from arm_interface.srv import ArmKinemarics
            pitches = [force_pitch] if force_pitch is not None else [1.3962614, 1.0, 0.7, 0.5]
            for pitch in pitches:
                req = ArmKinemarics.Request()
                req.tar_x = float(target[0])
                req.tar_y = float(target[1])
                req.tar_z = float(target[2])
                req.kin_name = "ik"
                req.roll = 0.0
                req.pitch = pitch
                req.yaw = 0.0
                fut = self.ik_client.call_async(req)
                t0 = time.time()
                while not fut.done() and time.time() - t0 < 5.0:
                    time.sleep(0.05)
                if not fut.done():
                    continue
                resp = fut.result()
                j = [180 - int(resp.joint1), int(resp.joint2), int(resp.joint3),
                     min(90, int(resp.joint4)), 90]
                if all(0 <= v <= 180 for v in j):
                    print(f"PLACE_AT: IK ok at pitch={pitch:.2f}, joints={j}", flush=True)
                    return j, pitch
                clamped = [max(0, min(180, v)) for v in j]
                diff = sum(abs(j[k] - clamped[k]) for k in range(5))
                if diff <= 3:
                    print(f"PLACE_AT: IK ok (minor clamp {diff}°) joints={clamped}", flush=True)
                    return clamped, pitch
                print(f"PLACE_AT: pitch={pitch:.2f} out of range (diff={diff}°), trying next", flush=True)
            return None, None

        def execute_place(self, direction='center'):
            """PLACE: Rotate arm1 to direction, lower arm, release, return to init.
            
            Args:
                direction: 'left', 'right', or 'center' (default)
            """
            # Determine arm1 angle based on direction
            # NOTE: directions are from the OPERATOR's perspective (looking at camera feed)
            # Camera view mirrors left/right vs robot frame
            if direction == 'left':
                place_joint1 = 30   # operator's left = robot's right (servo 30°)
            elif direction == 'right':
                place_joint1 = 150  # operator's right = robot's left (servo 150°)
            else:
                place_joint1 = 90   # center (forward)

            print(f"PLACE ({direction}): rotating arm1 to {place_joint1}°...", flush=True)

            # Step 1: Rotate arm1 while keeping arm raised (don't swing object into things)
            arm = ArmJoints()
            arm.joint1 = place_joint1
            arm.joint2 = 180
            arm.joint3 = 0
            arm.joint4 = 0
            arm.joint5 = 90
            arm.joint6 = int(getattr(self, "_grip_close_value", 140))  # keep holding at the grasp value
            arm.time = 1500
            self.pub_arm_joints.publish(arm)
            time.sleep(2.0)

            # Step 2: Lower arm to place height (low enough to reach into a box)
            print(f"PLACE ({direction}): lowering arm...", flush=True)
            arm = ArmJoints()
            arm.joint1 = place_joint1
            arm.joint2 = 100
            arm.joint3 = 35
            arm.joint4 = 20
            arm.joint5 = 90
            arm.joint6 = int(getattr(self, "_grip_close_value", 140))  # still holding at the grasp value
            arm.time = 2000
            self.pub_arm_joints.publish(arm)
            self._arm_joints = [place_joint1, 100, 35, 20, 90, int(getattr(self, "_grip_close_value", 140))]
            self._joint1_is_servo = True
            self._arm_deployed = True  # arm is lowered/extended — do not drive now
            time.sleep(2.5)

            # Step 3: Open gripper to release
            print(f"PLACE ({direction}): releasing...", flush=True)
            gripper_msg = ArmJoint()
            gripper_msg.id = 6
            gripper_msg.joint = 30
            gripper_msg.time = 1500
            self.pub_single_joint.publish(gripper_msg)
            time.sleep(2.0)
            self._carrying = False  # object released

            # Step 4: Return to init pose
            arm = ArmJoints()
            arm.joint1 = 90
            arm.joint2 = 130
            arm.joint3 = 0
            arm.joint4 = 5
            arm.joint5 = 90
            arm.joint6 = 0  # gripper fully open
            arm.time = 2000
            self.pub_arm_joints.publish(arm)
            self._arm_joints = [90, 130, 0, 5, 90, 0]
            self._arm_deployed = False  # back at travel pose — safe to drive
            time.sleep(2.0)
            print(f"PLACE ({direction}): complete ✓", flush=True)

        # --- MoveIt Joints ---

        def handle_moveit_joints(self, payload):
            # If only joint6 is present, it's a gripper-only command
            if 'joint6' in payload and 'joint1' not in payload:
                gripper_msg = ArmJoint()
                gripper_msg.id = 6
                gripper_msg.joint = int(payload['joint6'])
                gripper_msg.time = int(payload.get('time', 500))
                self.pub_single_joint.publish(gripper_msg)
                self._arm_joints[5] = int(payload['joint6'])
                self._echo_full_state()
                print(f"MoveIt grip: joint6={payload['joint6']}", flush=True)
                return

            # Arm joints message — only include gripper if explicitly provided
            arm = ArmJoints()
            arm.joint1 = int(payload.get('joint1', 90))
            arm.joint2 = int(payload.get('joint2', 90))
            arm.joint3 = int(payload.get('joint3', 90))
            arm.joint4 = int(payload.get('joint4', 90))
            arm.joint5 = int(payload.get('joint5', 90))
            # Preserve current gripper position if not specified
            arm.joint6 = int(payload['joint6']) if 'joint6' in payload else self._arm_joints[5]
            arm.time = int(payload.get('time', 500))
            self.pub_arm_joints.publish(arm)
            print(f"MoveIt: [{arm.joint1},{arm.joint2},{arm.joint3},{arm.joint4},{arm.joint5},{arm.joint6}]", flush=True)

        def _echo_full_state(self):
            """Publish full ArmJoints to arm6_joints so ROS-MQTT bridge forwards it."""
            arm = ArmJoints()
            arm.joint1 = self._joint1_servo_value()
            arm.joint2 = self._arm_joints[1]
            arm.joint3 = self._arm_joints[2]
            arm.joint4 = self._arm_joints[3]
            arm.joint5 = self._arm_joints[4]
            arm.joint6 = self._arm_joints[5]
            arm.time = 500
            self.pub_arm_joints.publish(arm)

        # --- Depth Request/Response ---

        def handle_depth_request(self, payload):
            points = payload.get('points', [])
            request_id = payload.get('request_id', '')

            with depth_lock:
                depth_image = latest_depth

            results = []
            for pt in points:
                if len(pt) < 2:
                    continue
                x, y = int(pt[0]), int(pt[1])
                depth_m = 0.0
                if depth_image is not None:
                    dh, dw = depth_image.shape[:2]
                    depths = []
                    for dx in [-5, 0, 5]:
                        for dy in [-5, 0, 5]:
                            sx, sy = x + dx, y + dy
                            if 0 <= sx < dw and 0 <= sy < dh:
                                d = float(depth_image[sy, sx])
                                if 0.05 < d < 5.0:
                                    depths.append(d)
                    if depths:
                        depth_m = round(sorted(depths)[len(depths) // 2], 3)
                results.append({"x": x, "y": y, "depth_m": depth_m})

            response = {"points": results, "request_id": request_id}
            self.mqtt.publish(MQTT_DEPTH_RESPONSE_TOPIC, response)
            print(f"Depth: {len(results)} points, depths={[r['depth_m'] for r in results]}", flush=True)

    node = RobotNode()
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        rclpy.shutdown()


# ============================================================
# WebRTC Signaling + Frame Push + Main
# ============================================================

def _send_ice_candidate(candidate, mlineindex, recipient, ctyp="?"):
    """Send one ICE candidate to a specific recipient over the current signaling ws."""
    global ws_conn
    if not (ws_conn and candidate and recipient):
        print(f"ICE cand DROPPED (typ={ctyp}, ws_conn={'set' if ws_conn else 'None'}, "
              f"recipient={recipient})", flush=True)
        return
    msg = {
        'action': 'ICE_CANDIDATE',
        'recipientClientId': recipient,
        'messagePayload': base64.b64encode(json.dumps({
            'candidate': candidate,
            'sdpMid': str(mlineindex),
            'sdpMLineIndex': mlineindex,
        }).encode()).decode()
    }
    asyncio.run_coroutine_threadsafe(ws_conn.send(json.dumps(msg)), loop)
    print(f"ICE cand SENT (typ={ctyp}) -> {recipient}", flush=True)


def _candidate_type(candidate):
    for tok in ("typ relay", "typ srflx", "typ host", "typ prflx"):
        if tok in candidate:
            return tok.split()[1]
    return "?"


def on_ice_candidate(webrtc_elem, mlineindex, candidate):
    """Buffer or send a locally-gathered ICE candidate for the CURRENT session.

    webrtcbin gathers candidates as soon as the pipeline is PLAYING — often before
    a viewer offer arrives and before the answer is set. Sending those to the wrong
    (or no) session is why ICE failed. So: if the current session's answer has not
    been sent yet (_ice_ready False), BUFFER the candidate; once the answer is sent,
    the buffer is flushed and later candidates are sent live. Always target the
    current offering client (_ice_recipient), not a hardcoded id.
    """
    if not candidate:
        return
    ctyp = _candidate_type(candidate)
    with _ice_lock:
        ready = _ice_ready
        recipient = _ice_recipient
        if not ready:
            _ice_pending.append((candidate, mlineindex, ctyp))
            print(f"ICE cand BUFFERED (typ={ctyp}, pending={len(_ice_pending)})", flush=True)
            return
    _send_ice_candidate(candidate, mlineindex, recipient, ctyp)


def on_ice_connection_state(webrtc_elem, pspec):
    state = webrtc_elem.get_property('ice-connection-state')
    print(f"ICE state: {state}", flush=True)


def push_frame_callback(src):
    """Push frames from ROS camera to GStreamer appsrc, with overlay if present."""
    with frame_lock:
        frame = latest_frame

    if frame is None:
        frame = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    else:
        frame = frame.copy()

    # Draw detection overlay with depth if available
    if mqtt_listener_ref:
        overlay = mqtt_listener_ref.get_overlay()
        if overlay and 'objects' in overlay:
            with depth_lock:
                depth_image = latest_depth
            frame = draw_overlay(frame, overlay['objects'], depth_image)

    buf = Gst.Buffer.new_wrapped(frame.tobytes())
    buf.pts = src.get_current_clock_time() - src.get_base_time()
    buf.duration = Gst.SECOND // FPS
    src.emit('push-buffer', buf)
    return True


OVERLAY_COLORS = [
    (0, 255, 128), (0, 200, 255), (255, 100, 100),
    (200, 100, 255), (100, 255, 255), (255, 200, 50),
]


def draw_overlay(frame, objects, depth_image):
    """Draw bounding boxes + labels + distance on frame."""
    for idx, obj in enumerate(objects):
        bbox = obj.get('bbox', [0, 0, 0, 0])
        x, y, w, h = int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])
        label = obj.get('label', 'object')
        center = obj.get('center', [x + w // 2, y + h // 2])
        cx, cy = int(center[0]), int(center[1])
        confidence = obj.get('confidence', 0)
        color = OVERLAY_COLORS[idx % len(OVERLAY_COLORS)]

        # Draw bounding box
        cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)

        # Get distance from depth camera
        dist_text = ""
        if depth_image is not None:
            dh, dw = depth_image.shape[:2]
            depths = []
            for dx in [-10, 0, 10]:
                for dy in [-10, 0, 10]:
                    sx, sy = cx + dx, cy + dy
                    if 0 <= sx < dw and 0 <= sy < dh:
                        d = depth_image[sy, sx]
                        if 0.05 < d < 5.0:
                            depths.append(d)
            if depths:
                median_depth = sorted(depths)[len(depths) // 2]
                dist_mm = int(median_depth * 1000)
                dist_text = f" | {dist_mm}mm"

        # Label with background
        conf_text = f" ({int(confidence * 100)}%)" if confidence else ""
        label_text = f"{label}{conf_text}{dist_text}"
        (tw, th), _ = cv2.getTextSize(label_text, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
        cv2.rectangle(frame, (x, y - th - 8), (x + tw + 6, y), color, -1)
        cv2.putText(frame, label_text, (x + 3, y - 4),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 1, cv2.LINE_AA)

        # Center dot
        cv2.circle(frame, (cx, cy), 3, color, -1)

    return frame


async def run_master():
    """Run the WebRTC master - receives viewer's offer, creates answer."""
    global pipe, webrtc, ws_conn, loop
    global _ice_recipient, _ice_ready
    global _pipe_ref, _frame_pump_id
    loop = asyncio.get_event_loop()

    print("Starting GStreamer WebRTC Master...", flush=True)

    channel_arn, wss_endpoint = get_signaling_info()
    print(f"Channel: {channel_arn}", flush=True)

    signed_url = get_signed_url(channel_arn, wss_endpoint)
    print("Connecting to signaling channel...", flush=True)

    # The pipeline is now built FRESH per viewer session (per SDP_OFFER) inside the
    # loop — see build_master_pipeline() — rather than once here, so webrtcbin is
    # never renegotiated across independent peer sessions (the memory leak that
    # exhausted RAM and broke ICE). Build an initial one so the first offer has a
    # webrtcbin and the camera starts flowing immediately.
    build_master_pipeline()

    time.sleep(1)

    # Track the coturn IP the live pipeline is currently using, so a reconnect can
    # detect an SSM change and re-point webrtcbin WITHOUT a full process restart.
    _current_coturn_ip = (TURN_URL or "").split("@")[-1].split(":")[0]

    while True:
        try:
            # Keep AWS credentials fresh (fix for "WebRTC stops after a few hours").
            # The IoT role-alias creds expire in a few hours; without refresh, the KVS
            # signaling connect below returns HTTP 403 forever and the stream dies until
            # a manual restart. Refresh before (re)connecting whenever near expiry.
            refresh_credentials_if_needed()

            # Per-reconnect coturn re-resolve (fix for "connection keeps dropping"):
            # the master used to resolve the coturn IP ONCE at startup and cache it
            # for the whole process. When coturn's public IP changes (its box reboots
            # and re-registers /auto-heal/coturn/public-ip), the long-running master
            # kept relaying through the OLD IP while the viewer used the new one, so
            # ICE relay candidates never paired and every viewer session failed with
            # "no frames". Re-resolving here means a coturn IP change is picked up on
            # the next reconnect instead of needing a manual restart. Best-effort: a
            # transient SSM error must not kill the signaling loop, so we keep the
            # last-known IP on failure.
            try:
                new_ip = resolve_turn_config()
                if new_ip and new_ip != _current_coturn_ip:
                    print(f"coturn IP changed {_current_coturn_ip} -> {new_ip}; "
                          f"re-pointing webrtcbin", flush=True)
                    if webrtc is not None:
                        webrtc.set_property('turn-server', TURN_URL)
                        webrtc.set_property('stun-server', STUN_URL)
                    _current_coturn_ip = new_ip
            except Exception as e:  # noqa: BLE001
                print(f"coturn re-resolve skipped (keeping {_current_coturn_ip}): {e}",
                      flush=True)

            signed_url = get_signed_url(channel_arn, wss_endpoint)
            async with websockets.connect(signed_url, ssl=ssl.create_default_context(),
                                          open_timeout=30, ping_interval=20, ping_timeout=20) as ws:
                ws_conn = ws
                print("Connected as MASTER! Waiting for viewer...", flush=True)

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
                        print(f"Received offer from: {sender_id}", flush=True)

                        # NEW PEER SESSION -> FRESH webrtcbin (memory-leak fix). Each
                        # viewer reconnect sends a brand-new offer; renegotiating the
                        # SAME webrtcbin across sessions leaks ICE/DTLS/transceiver state
                        # until RAM is exhausted and ICE fails. Rebuild the pipeline so
                        # every session starts from a clean element and the previous
                        # session's resources are released.
                        webrtc = build_master_pipeline()

                        # New negotiation session: target this offerer, drop any
                        # candidates buffered/gathered for a previous offer, and
                        # re-arm buffering until this offer's answer is sent.
                        with _ice_lock:
                            _ice_recipient = sender_id
                            _ice_pending.clear()
                            _ice_ready = False

                        offer_data = json.loads(base64.b64decode(msg['messagePayload']))
                        _, sdpmsg = GstSdp.SDPMessage.new()
                        GstSdp.sdp_message_parse_buffer(bytes(offer_data['sdp'], 'utf-8'), sdpmsg)
                        offer = GstWebRTC.WebRTCSessionDescription.new(
                            GstWebRTC.WebRTCSDPType.OFFER, sdpmsg)

                        answer_ready = threading.Event()
                        answer_sdp = [None]

                        def do_set_remote_and_answer():
                            webrtc.emit('set-remote-description', offer, None)
                            GLib.timeout_add(200, do_create_answer)
                            return False

                        def do_create_answer():
                            promise = Gst.Promise.new_with_change_func(on_answer_done)
                            webrtc.emit('create-answer', None, promise)
                            return False

                        def on_answer_done(promise):
                            reply = promise.get_reply()
                            if reply:
                                answer = reply.get_value('answer')
                                if answer:
                                    webrtc.emit('set-local-description', answer, None)
                                    answer_sdp[0] = answer.sdp.as_text()
                                    print("Answer created!", flush=True)
                                else:
                                    print(f"ERROR: {reply.to_string()}", flush=True)
                            else:
                                print("ERROR: no reply", flush=True)
                            answer_ready.set()

                        GLib.idle_add(do_set_remote_and_answer)
                        answer_ready.wait(timeout=5.0)

                        if answer_sdp[0]:
                            print(f"Sending answer to {sender_id}", flush=True)
                            await ws.send(json.dumps({
                                'action': 'SDP_ANSWER',
                                'recipientClientId': sender_id,
                                'messagePayload': base64.b64encode(json.dumps({
                                    'sdp': answer_sdp[0],
                                    'type': 'answer',
                                }).encode()).decode()
                            }))
                            # Answer is out — now flush any candidates gathered before
                            # this point and switch to live-send for the rest.
                            with _ice_lock:
                                _ice_ready = True
                                pending = list(_ice_pending)
                                _ice_pending.clear()
                                recipient = _ice_recipient
                            for cand, mline, ctyp in pending:
                                _send_ice_candidate(cand, mline, recipient, ctyp)
                            if pending:
                                print(f"ICE flushed {len(pending)} buffered candidate(s) "
                                      f"to {recipient}", flush=True)
                        else:
                            print("ERROR: Failed to create answer", flush=True)

                    elif msg_type == 'ICE_CANDIDATE':
                        if webrtc:
                            cand_data = json.loads(base64.b64decode(msg['messagePayload']))
                            candidate = cand_data.get('candidate', '')
                            sdp_mline_index = cand_data.get('sdpMLineIndex', 0)
                            if candidate:
                                webrtc.emit('add-ice-candidate', sdp_mline_index, candidate)

        except (asyncio.TimeoutError, OSError, websockets.exceptions.WebSocketException) as e:
            print(f"Signaling connection error: {e}. Reconnecting in 5s...", flush=True)
            ws_conn = None
            await asyncio.sleep(5)


def main():
    Gst.init(None)

    # Resolve the active backend FIRST — everything else (greengrass config,
    # TURN lookup, MQTT connect, KVS signaling) depends on REGION/CHANNEL_NAME/
    # MQTT_ENDPOINT being set.
    resolve_backend_config()

    # Load Greengrass config
    gg_config = get_greengrass_config()
    setup_credentials(gg_config)

    # Resolve TURN/STUN config from SSM
    resolve_turn_config()

    # Clean shutdown on SIGTERM (systemctl stop/restart) and SIGINT (Ctrl-C).
    # Without this, the GStreamer/webrtcbin pipeline does not tear down on the
    # default SIGTERM, so systemd waits out its stop-timeout and then SIGKILLs —
    # a slow, ~30-90s restart during which the master is still registered on the
    # KVS signaling channel but not answering (the "registered but dead" window
    # that made restarts hit-or-miss). Stopping the pipeline + quitting the loop
    # here lets the process exit in ~1-2s.
    import signal as _signal

    def _graceful_shutdown(signum, _frame):
        global _shutting_down
        if _shutting_down:
            return
        _shutting_down = True
        print(f"Received signal {signum}, shutting down cleanly...", flush=True)
        try:
            if _pipe_ref is not None:
                _pipe_ref.set_state(Gst.State.NULL)   # tears down webrtcbin/KVS transport
        except Exception as e:  # noqa: BLE001
            print(f"shutdown: pipeline stop error: {e}", flush=True)
        try:
            if _glib_loop_ref is not None and _glib_loop_ref.is_running():
                _glib_loop_ref.quit()
        except Exception as e:  # noqa: BLE001
            print(f"shutdown: glib quit error: {e}", flush=True)
        # Exit promptly; daemon threads (ROS, GLib) do not block interpreter exit.
        os._exit(0)

    _signal.signal(_signal.SIGTERM, _graceful_shutdown)
    _signal.signal(_signal.SIGINT, _graceful_shutdown)

    # Start GLib main loop
    global _glib_loop_ref
    glib_loop = GLib.MainLoop()
    _glib_loop_ref = glib_loop
    glib_thread = threading.Thread(target=glib_loop.run, daemon=True)
    glib_thread.start()

    # Start MQTT listener
    mqtt_listener = MqttCommandListener(
        MQTT_ENDPOINT,
        gg_config['cert_path'],
        gg_config['key_path'],
        gg_config['ca_path'],
        gg_config['thing_name']
    )

    # Set global reference for frame overlay drawing
    global mqtt_listener_ref
    mqtt_listener_ref = mqtt_listener

    # Start ROS node (camera + depth + command execution)
    ros_thread = threading.Thread(target=ros_node_thread, args=(mqtt_listener,), daemon=True)
    ros_thread.start()
    print("ROS node thread started", flush=True)

    # Wait for first frame
    for _ in range(30):
        with frame_lock:
            if latest_frame is not None:
                break
        time.sleep(1)
    print("Camera ready", flush=True)

    # Run WebRTC master
    asyncio.run(run_master())


if __name__ == '__main__':
    main()
