#!/usr/bin/env python3
"""
Lightweight KVS Streamer with MQTT Overlay.

Streams raw RGB camera feed to KVS. Subscribes to MQTT for overlay commands
from cloud-based detection (Bedrock Vision). When overlay arrives, draws
bounding box + label + distance (from depth camera) on the stream.

MQTT Topics:
  Subscribe: auto-heal/detect/overlay
    {"label": "blue cylinder", "bbox": [x,y,w,h], "center": [cx,cy]}
    {"clear": true}  - remove overlay

  Subscribe: auto-heal/detect/target  (passthrough - cloud Lambda handles this)

Backend configuration (stream name, region, IoT endpoint/certs) is resolved
at startup from the active auto-heal backend via
backend_config.load_backend_config() — no values are passed on the command
line and nothing is hardcoded. Switching the robot to a different cloud
backend is a symlink flip + component restart (see src/edge/backend-switch/).
"""
import sys
import os
import json
import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gst, GLib
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import Image
from geometry_msgs.msg import Twist
from arm_interface.msg import AprilTagInfo, CurJoints
from arm_msgs.msg import ArmJoints
from std_msgs.msg import Int16, Bool
import threading
import numpy as np
import cv2
import ssl
import time

import paho.mqtt.client as mqtt

sys.path.insert(0, '/etc/auto-heal')  # backend_config.py is deployed here
from backend_config import load_backend_config

_backend = load_backend_config()
STREAM_NAME = _backend['kvs_stream_name']
REGION = _backend['region']
IOT_CRED_ENDPOINT = _backend['iot_cred_endpoint']
IOT_CERT = _backend['cert_path']
IOT_KEY = _backend['key_path']
IOT_CA = _backend['ca_path']
ROLE_ALIAS = _backend['role_alias']
THING_NAME = _backend['thing_name']
print(f"Active backend: region={REGION} stream={STREAM_NAME} thing={THING_NAME}", flush=True)

WIDTH = 640
HEIGHT = 480
FPS = 15

MQTT_OVERLAY_TOPIC = "auto-heal/detect/overlay"
MQTT_MOVE_TOPIC = "auto-heal/detect/move"
MQTT_GRASP_TOPIC = "auto-heal/detect/grasp"
MQTT_DRIVE_TOPIC = "auto-heal/control/drive"
MQTT_ARM_TOPIC = "auto-heal/control/arm"
MQTT_DEPTH_REQUEST_TOPIC = "auto-heal/depth/request"
MQTT_DEPTH_RESPONSE_TOPIC = "auto-heal/depth/response"
MQTT_MOVEIT_ARM_TOPIC = "auto-heal/moveit/arm_joints"
MQTT_PORT = 8883

# Overlay colors (RGB)
OVERLAY_COLOR = (0, 255, 255)       # Cyan for target box
OVERLAY_FOUND_COLOR = (0, 255, 128)  # Green when tracking
OVERLAY_NOT_FOUND = (255, 100, 100)  # Red when not found


class MqttOverlayListener:
    """Listens for overlay commands from cloud detection."""

    def __init__(self, endpoint, cert, key, ca, thing_name):
        self.overlay = None  # Current overlay to draw
        self.move_target = None  # Move command target
        self.grasp_requested = False  # Grasp command flag
        self.drive_command = None  # Drive direction
        self.arm_command = None  # Arm action
        self.moveit_joints = None  # MoveIt joint command
        self.lock = threading.Lock()

        try:
            # paho-mqtt v2.x requires explicit callback API version
            self.client = mqtt.Client(
                client_id=thing_name + "-kvs-overlay",
                protocol=mqtt.MQTTv311,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1
            )
        except TypeError:
            # paho-mqtt v1.x doesn't have callback_api_version
            self.client = mqtt.Client(
                client_id=thing_name + "-kvs-overlay",
                protocol=mqtt.MQTTv311
            )
        self.client.tls_set(ca_certs=ca, certfile=cert, keyfile=key,
                            tls_version=ssl.PROTOCOL_TLSv1_2)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

        print(f"MQTT: connecting to {endpoint}:{MQTT_PORT}", flush=True)
        try:
            self.client.connect(endpoint, MQTT_PORT, keepalive=60)
            # Run MQTT loop in its own dedicated thread
            self.mqtt_thread = threading.Thread(target=self.client.loop_forever, daemon=True)
            self.mqtt_thread.start()
        except Exception as e:
            print(f"MQTT: connection failed: {e}", flush=True)

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            print(f"MQTT: connected, subscribing to all topics", flush=True)
            client.subscribe(MQTT_OVERLAY_TOPIC, qos=1)
            client.subscribe(MQTT_MOVE_TOPIC, qos=1)
            client.subscribe(MQTT_GRASP_TOPIC, qos=1)
            client.subscribe(MQTT_DRIVE_TOPIC, qos=0)
            client.subscribe(MQTT_ARM_TOPIC, qos=0)
            client.subscribe(MQTT_DEPTH_REQUEST_TOPIC, qos=0)
            client.subscribe(MQTT_MOVEIT_ARM_TOPIC, qos=0)
        else:
            print(f"MQTT: connect failed rc={rc}", flush=True)

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode())

            if msg.topic == MQTT_MOVE_TOPIC:
                print(f"MQTT move command: {payload}", flush=True)
                with self.lock:
                    self.move_target = {
                        'label': payload.get('label', 'object'),
                        'center': payload.get('center', [320, 240]),
                        'bbox': payload.get('bbox', [0, 0, 0, 0]),
                        'timestamp': time.time(),
                    }
                return

            if msg.topic == MQTT_GRASP_TOPIC:
                print(f"MQTT grasp command: {payload}", flush=True)
                with self.lock:
                    if payload.get('center'):
                        # Fresh coordinates from cloud re-detection
                        self.grasp_requested = payload
                    elif payload.get('error') or payload.get('not_found'):
                        print(f"Grasp: cloud error — {payload}", flush=True)
                        self.grasp_requested = None
                    else:
                        self.grasp_requested = {'grasp': True}
                return

            if msg.topic == MQTT_DRIVE_TOPIC:
                with self.lock:
                    self.drive_command = payload.get('direction', 'stop')
                return

            if msg.topic == MQTT_ARM_TOPIC:
                with self.lock:
                    self.arm_command = payload.get('action', None)
                return

            if msg.topic == MQTT_DEPTH_REQUEST_TOPIC:
                self.handle_depth_request(payload)
                return

            if msg.topic == MQTT_MOVEIT_ARM_TOPIC:
                # MoveIt sends pre-converted joint angles — queue for main loop
                with self.lock:
                    self.moveit_joints = payload
                return

            # Overlay topic
            print(f"MQTT overlay: {payload}", flush=True)

            with self.lock:
                if payload.get('clear', False):
                    self.overlay = None
                    print("MQTT: overlay cleared", flush=True)
                elif 'objects' in payload:
                    self.overlay = {
                        'objects': payload['objects'],
                        'timestamp': time.time(),
                    }
                    print(f"MQTT: overlay set — {len(payload['objects'])} objects", flush=True)
                elif 'bbox' in payload:
                    self.overlay = {
                        'label': payload.get('label', 'object'),
                        'bbox': payload['bbox'],
                        'center': payload.get('center', None),
                        'confidence': payload.get('confidence', None),
                        'timestamp': time.time(),
                    }
                    print(f"MQTT: overlay set — {self.overlay['label']}", flush=True)
                elif payload.get('not_found', False):
                    self.overlay = {
                        'label': payload.get('label', 'object'),
                        'not_found': True,
                        'timestamp': time.time(),
                    }
                    print(f"MQTT: object not found — {payload.get('label')}", flush=True)
        except Exception as e:
            print(f"MQTT: parse error: {e}", flush=True)

    def get_overlay(self):
        with self.lock:
            if self.overlay is None:
                return None
            # Expire overlay after 30 seconds
            if time.time() - self.overlay.get('timestamp', 0) > 30:
                self.overlay = None
                return None
            return self.overlay.copy()

    def get_move_target(self):
        """Get and consume move target (one-shot)."""
        with self.lock:
            if self.move_target is None:
                return None
            target = self.move_target.copy()
            self.move_target = None  # Consume it
            return target

    def get_grasp_requested(self):
        """Get and consume grasp request (one-shot). Returns payload or None."""
        with self.lock:
            if not self.grasp_requested:
                return None
            payload = self.grasp_requested
            self.grasp_requested = None
            return payload

    def get_drive_command(self):
        """Get and consume drive command."""
        with self.lock:
            cmd = self.drive_command
            self.drive_command = None
            return cmd

    def get_arm_command(self):
        """Get and consume arm command."""
        with self.lock:
            cmd = self.arm_command
            self.arm_command = None
            return cmd

    def get_moveit_joints(self):
        """Get and consume MoveIt joint command."""
        with self.lock:
            cmd = self.moveit_joints
            self.moveit_joints = None
            return cmd

    def stop(self):
        self.client.disconnect()


class RosToKvs(Node):
    def __init__(self, appsrc, mqtt_listener):
        super().__init__('ros_to_kvs')
        self.appsrc = appsrc
        self.mqtt = mqtt_listener
        self.frame_count = 0
        self.latest_depth = None
        self.depth_lock = threading.Lock()

        # Subscribe to RGB
        self.rgb_sub = self.create_subscription(
            Image, '/camera/color/image_raw', self.on_image, 1
        )
        # Subscribe to depth
        self.depth_sub = self.create_subscription(
            Image, '/camera/depth/image_raw', self.on_depth, 1
        )

        # Publisher for robot movement
        self.cmd_vel_pub = self.create_publisher(Twist, 'cmd_vel', 1)
        self.move_active = False
        self.move_target_center = None
        self.move_target_label = None
        self.target_distance = 200  # mm - stop distance from object

        # Publisher for grasp pipeline
        self.pos_info_pub = self.create_publisher(AprilTagInfo, 'PosInfo', 1)
        self.pub_cur_joints = self.create_publisher(CurJoints, 'Curjoints', 1)
        self.pub_arm_joints = self.create_publisher(ArmJoints, 'arm6_joints', 10)
        self.pub_joint5 = self.create_publisher(Int16, 'set_joint5', 10)
        self.pub_grasp_done = self.create_publisher(Bool, 'grasp_done', 10)
        self.grasp_init_joints = [90, 120, 0, 0, 90, 90]

        # PID for forward movement
        self.linear_kp = 0.0005
        self.angular_kp = 0.003

        self.get_logger().info('Lightweight KVS streamer with MQTT overlay + move active')

    def on_depth(self, msg):
        with self.depth_lock:
            if msg.encoding == '32FC1':
                self.latest_depth = np.frombuffer(msg.data, dtype=np.float32).reshape(HEIGHT, WIDTH)
            elif msg.encoding == '16UC1':
                raw = np.frombuffer(msg.data, dtype=np.uint16).reshape(HEIGHT, WIDTH)
                self.latest_depth = raw.astype(np.float32) / 1000.0

    def on_image(self, msg):
        self.frame_count += 1
        if self.frame_count % 2 != 0:
            return

        # Backpressure
        current_bytes = self.appsrc.get_property('current-level-bytes')
        if current_bytes > WIDTH * HEIGHT * 3 * 3:
            return

        # Convert to numpy
        frame = np.frombuffer(msg.data, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3).copy()

        # Get overlay from MQTT
        overlay = self.mqtt.get_overlay()

        # Draw overlay if present
        if overlay:
            with self.depth_lock:
                depth_image = self.latest_depth
            frame = self.draw_overlay(frame, overlay, depth_image)

        # Draw minimal HUD
        frame = self.draw_hud(frame, overlay)

        # Check for move command
        move_target = self.mqtt.get_move_target()
        if move_target:
            self.move_active = True
            self.move_target_center = move_target['center']
            self.move_target_label = move_target['label']
            print(f"Move command: driving toward {self.move_target_label} at {self.move_target_center}", flush=True)

        # Execute move if active
        if self.move_active:
            self.execute_move()

        # Check for grasp command
        grasp_payload = self.mqtt.get_grasp_requested()
        if grasp_payload:
            try:
                self.execute_grasp(grasp_payload)
            except Exception as e:
                print(f"Grasp error: {e}", flush=True)

        # Check for drive command
        drive_cmd = self.mqtt.get_drive_command()
        if drive_cmd:
            self.execute_drive(drive_cmd)

        # Check for arm command
        arm_cmd = self.mqtt.get_arm_command()
        if arm_cmd:
            self.execute_arm(arm_cmd)

        # Process MoveIt joint commands
        moveit_cmd = self.mqtt.get_moveit_joints()
        if moveit_cmd:
            self.handle_moveit_joints(moveit_cmd)

        # Push to GStreamer
        buf = Gst.Buffer.new_wrapped(frame.tobytes())
        buf.pts = self.frame_count * (Gst.SECOND // FPS)
        buf.duration = Gst.SECOND // FPS
        self.appsrc.emit('push-buffer', buf)

        if self.frame_count % 100 == 0:
            print(f"Frames pushed: {self.frame_count // 2}, overlay: {'YES' if overlay else 'no'}", flush=True)

    def execute_move(self):
        """Drive robot toward the target object - one-shot movement."""

        if not self.move_active or self.move_target_center is None:
            return

        # One-shot: calculate movement on first call, then execute for fixed time
        if not hasattr(self, '_move_started') or not self._move_started:
            cx, cy = int(self.move_target_center[0]), int(self.move_target_center[1])

            # Get depth at target
            with self.depth_lock:
                depth_image = self.latest_depth

            if depth_image is None:
                self.move_active = False
                return

            dh, dw = depth_image.shape[:2]
            depths = []
            for dx in [-10, 0, 10]:
                for dy in [-10, 0, 10]:
                    sx, sy = cx + dx, cy + dy
                    if 0 <= sx < dw and 0 <= sy < dh:
                        d = depth_image[sy, sx]
                        if 0.05 < d < 5.0:
                            depths.append(d)

            if not depths:
                print("Move: no valid depth at target, aborting", flush=True)
                self.move_active = False
                return

            distance_mm = int(sorted(depths)[len(depths) // 2] * 1000)
            drive_distance_mm = max(0, distance_mm - self.target_distance)

            # Calculate drive time (at 0.08 m/s)
            drive_speed = 0.08  # m/s
            self._drive_time = drive_distance_mm / 1000.0 / drive_speed

            # Calculate initial turn needed (object offset from center)
            error_x = cx - (WIDTH // 2)
            # Turn proportional to offset
            self._turn_speed = -0.4 if error_x > 0 else 0.4
            self._turn_time = abs(error_x) / 320.0 * 1.5  # More time for larger offset
            if abs(error_x) < 30:
                self._turn_time = 0.0  # Nearly centered, skip turn

            self._drive_speed = drive_speed
            self._move_start_time = time.time()
            self._move_started = True
            self._phase = 'turn'  # 'turn' then 'drive' then 'stop'

            print(f"Move: {self.move_target_label} at {distance_mm}mm, "
                  f"drive {drive_distance_mm}mm in {self._drive_time:.1f}s, "
                  f"turn {self._turn_speed:.2f} for {self._turn_time:.1f}s", flush=True)

        # Execute phases
        elapsed = time.time() - self._move_start_time
        vel = Twist()

        if self._phase == 'turn' and elapsed < self._turn_time:
            vel.angular.z = float(self._turn_speed)
        elif self._phase == 'turn':
            self._phase = 'drive'
            self._drive_start_time = time.time()
        
        if self._phase == 'drive':
            drive_elapsed = time.time() - self._drive_start_time
            if drive_elapsed < self._drive_time:
                vel.linear.x = float(self._drive_speed)
            else:
                self._phase = 'stop'

        if self._phase == 'stop':
            vel.linear.x = 0.0
            vel.angular.z = 0.0
            self.cmd_vel_pub.publish(vel)
            print(f"Move: reached target {self.move_target_label}", flush=True)
            self.move_active = False
            self._move_started = False
            return

        self.cmd_vel_pub.publish(vel)

    def stop_robot(self):
        """Stop the robot."""
        vel = Twist()
        vel.linear.x = 0.0
        vel.angular.z = 0.0
        self.cmd_vel_pub.publish(vel)

    def execute_drive(self, direction):
        """Drive robot in a direction."""
        vel = Twist()
        speed = 0.15  # m/s
        turn_speed = 0.5  # rad/s

        if direction == 'forward':
            vel.linear.x = speed
        elif direction == 'backward':
            vel.linear.x = -speed
        elif direction == 'left':
            vel.angular.z = turn_speed
        elif direction == 'right':
            vel.angular.z = -turn_speed
        elif direction == 'stop':
            pass  # All zeros

        self.cmd_vel_pub.publish(vel)

    def handle_moveit_joints(self, payload):
        """Handle MoveIt joint commands from cloud.
        
        Input: {"joint1": 90, "joint2": 120, ..., "joint6": 30, "time": 500}
        Publishes directly to the arm6_joints ROS topic.
        """
        arm = ArmJoints()
        arm.joint1 = int(payload.get('joint1', 90))
        arm.joint2 = int(payload.get('joint2', 90))
        arm.joint3 = int(payload.get('joint3', 90))
        arm.joint4 = int(payload.get('joint4', 90))
        arm.joint5 = int(payload.get('joint5', 90))
        arm.joint6 = int(payload.get('joint6', 30))
        arm.time = int(payload.get('time', 500))
        self.pub_arm_joints.publish(arm)
        print(f"MoveIt joints: [{arm.joint1},{arm.joint2},{arm.joint3},{arm.joint4},{arm.joint5},{arm.joint6}] t={arm.time}ms", flush=True)

    def handle_depth_request(self, payload):
        """Handle depth request from cloud.
        
        Input: {"points": [[x1,y1], [x2,y2], ...], "request_id": "..."}
        Output published to MQTT_DEPTH_RESPONSE_TOPIC:
            {"points": [{"x": x1, "y": y1, "depth_m": 0.45}, ...], "request_id": "..."}
        """
        points = payload.get('points', [])
        request_id = payload.get('request_id', '')
        
        with self.depth_lock:
            depth_image = self.latest_depth
        
        results = []
        for pt in points:
            if len(pt) < 2:
                continue
            x, y = int(pt[0]), int(pt[1])
            depth_m = 0.0
            
            if depth_image is not None:
                dh, dw = depth_image.shape[:2]
                # Sample 3x3 grid for robustness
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
        self.mqtt_client.publish(MQTT_DEPTH_RESPONSE_TOPIC, json.dumps(response), qos=0)
        print(f"Depth response: {len(results)} points, depths={[r['depth_m'] for r in results]}", flush=True)

    def execute_arm(self, action):
        """Control arm position."""
        # Current arm joint positions (track state)
        if not hasattr(self, '_arm_joints'):
            self._arm_joints = list(self.grasp_init_joints)

        step = 10  # degrees per step

        if action == 'up':
            self._arm_joints[1] = max(0, self._arm_joints[1] - step)  # joint2 down = arm up
            self._arm_joints[2] = min(90, self._arm_joints[2] + step // 2)
        elif action == 'down':
            self._arm_joints[1] = min(180, self._arm_joints[1] + step)
            self._arm_joints[2] = max(0, self._arm_joints[2] - step // 2)
        elif action == 'open':
            self._arm_joints[5] = 0  # Gripper open
        elif action == 'close':
            self._arm_joints[5] = 90  # Gripper close
        elif action == 'init':
            self._arm_joints = [90, 120, 0, 0, 90, 90]
        elif action == 'camera_up':
            self._arm_joints[3] = min(45, self._arm_joints[3] + step)  # joint4 (wrist pitch) tilts camera up
        elif action == 'camera_down':
            self._arm_joints[3] = max(-45, self._arm_joints[3] - step)  # joint4 (wrist pitch) tilts camera down

        # Publish arm joints
        arm = ArmJoints()
        arm.joint1 = 180 - self._arm_joints[0]
        arm.joint2 = self._arm_joints[1]
        arm.joint3 = self._arm_joints[2]
        arm.joint4 = self._arm_joints[3]
        arm.joint5 = self._arm_joints[4]
        arm.joint6 = self._arm_joints[5]
        arm.time = 500  # Fast movement
        self.pub_arm_joints.publish(arm)
        print(f"Arm: {action} -> joints={self._arm_joints}", flush=True)

    def execute_grasp(self, grasp_payload):
        """
        Full grasp sequence using fresh coordinates from cloud:
        1. Set arm to init position
        2. Publish Curjoints
        3. Use fresh bbox center from cloud detection for depth lookup
        4. Publish set_joint5 + PosInfo
        """
        print("Grasp: starting sequence...", flush=True)

        # Reset grasp_desktop state so it accepts new PosInfo
        reset_msg = Bool()
        reset_msg.data = True
        self.pub_grasp_done.publish(reset_msg)
        time.sleep(0.5)
        print("Grasp: reset grasp_desktop state", flush=True)

        # Step 1: Set arm to init position
        arm = ArmJoints()
        arm.joint1 = 180 - self.grasp_init_joints[0]
        arm.joint2 = self.grasp_init_joints[1]
        arm.joint3 = self.grasp_init_joints[2]
        arm.joint4 = self.grasp_init_joints[3]
        arm.joint5 = self.grasp_init_joints[4]
        arm.joint6 = self.grasp_init_joints[5]
        arm.time = 2000
        self.pub_arm_joints.publish(arm)
        print(f"Grasp: arm moving to init {self.grasp_init_joints}", flush=True)

        # Step 2: Wait for arm to reach position
        time.sleep(2.5)

        # Step 3: Publish current joints
        cur_joints = CurJoints()
        cur_joints.joints = self.grasp_init_joints
        self.pub_cur_joints.publish(cur_joints)
        print("Grasp: published Curjoints", flush=True)

        # Step 4: Get target pixel from cloud detection or use center
        if grasp_payload.get('center'):
            best_x = int(grasp_payload['center'][0])
            best_y = int(grasp_payload['center'][1])
            print(f"Grasp: using fresh cloud coords ({best_x}, {best_y})", flush=True)
        else:
            best_x, best_y = WIDTH // 2, HEIGHT // 2
            print(f"Grasp: using frame center ({best_x}, {best_y})", flush=True)

        # Step 5: Get depth at the target pixel
        with self.depth_lock:
            depth_image = self.latest_depth

        if depth_image is None:
            print("Grasp: no depth image, aborting", flush=True)
            return

        dh, dw = depth_image.shape[:2]
        best_depth = None

        # Sample depth in a SMALL area around the target (don't wander)
        valid_depths = []
        for dx in range(-10, 11, 2):
            for dy in range(-10, 11, 2):
                sx, sy = best_x + dx, best_y + dy
                if 0 <= sx < dw and 0 <= sy < dh:
                    d = depth_image[sy, sx]
                    if 0.04 < d < 0.50:
                        valid_depths.append(d)

        if not valid_depths:
            print("Grasp: no valid depth at target, aborting", flush=True)
            return

        # Use median depth (not minimum — avoids noise)
        valid_depths.sort()
        best_depth = valid_depths[len(valid_depths) // 2]

        if best_depth is None:
            print("Grasp: no valid depth at target, aborting", flush=True)
            return

        print(f"Grasp: target at pixel ({best_x}, {best_y}), depth={best_depth:.3f}m ({int(best_depth*1000)}mm)", flush=True)

        # Use raw depth - the calibration offsets in grasp_desktop handle fine-tuning
        grasp_depth = best_depth

        # Step 6: Publish set_joint5 (default rotation)
        joint5 = Int16()
        joint5.data = 90
        self.pub_joint5.publish(joint5)
        print("Grasp: published joint5=90", flush=True)

        # Step 7: Publish PosInfo
        tag = AprilTagInfo()
        tag.id = 0
        tag.x = float(best_x)
        tag.y = float(best_y)
        tag.z = float(grasp_depth)
        self.pos_info_pub.publish(tag)
        print(f"Grasp: published PosInfo — grasp_desktop should take over", flush=True)

    def draw_overlay(self, frame, overlay, depth_image):
        """Draw bounding boxes + labels + distance for detected objects."""
        if overlay.get('not_found', False):
            label = overlay.get('label', 'object')
            cv2.putText(frame, f"NOT FOUND: {label}", (WIDTH // 2 - 100, HEIGHT // 2),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, OVERLAY_NOT_FOUND, 2, cv2.LINE_AA)
            return frame

        # Handle multi-object overlay
        objects = overlay.get('objects', [])
        if not objects:
            # Legacy single-object format
            if 'bbox' in overlay:
                objects = [overlay]
            else:
                return frame

        colors = [
            (0, 255, 128), (0, 200, 255), (255, 100, 100),
            (200, 100, 255), (100, 255, 255), (255, 200, 50),
            (50, 255, 50), (255, 50, 200), (100, 200, 100),
        ]

        for idx, obj in enumerate(objects):
            bbox = obj.get('bbox', [0, 0, 0, 0])
            x, y, w, h = int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])
            label = obj.get('label', 'object')
            center = obj.get('center', [x + w // 2, y + h // 2])
            cx, cy = int(center[0]), int(center[1])
            confidence = obj.get('confidence', 0)

            color = colors[idx % len(colors)]

            # Draw bounding box
            cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)

            # Corner accents
            corner_len = min(15, w // 4, h // 4)
            cv2.line(frame, (x, y), (x + corner_len, y), color, 3)
            cv2.line(frame, (x, y), (x, y + corner_len), color, 3)
            cv2.line(frame, (x + w, y), (x + w - corner_len, y), color, 3)
            cv2.line(frame, (x + w, y), (x + w, y + corner_len), color, 3)
            cv2.line(frame, (x, y + h), (x + corner_len, y + h), color, 3)
            cv2.line(frame, (x, y + h), (x, y + h - corner_len), color, 3)
            cv2.line(frame, (x + w, y + h), (x + w - corner_len, y + h), color, 3)
            cv2.line(frame, (x + w, y + h), (x + w, y + h - corner_len), color, 3)

            # Get distance from depth - sample multiple points
            dist_text = ""
            if depth_image is not None:
                dh, dw = depth_image.shape[:2]
                sample_points = [
                    (cx, cy), (cx - 10, cy), (cx + 10, cy),
                    (cx, cy - 10), (cx, cy + 10),
                    (cx - 20, cy), (cx + 20, cy),
                    (cx, cy - 20), (cx, cy + 20),
                ]
                depths = []
                for sx, sy in sample_points:
                    if 0 <= sx < dw and 0 <= sy < dh:
                        d = depth_image[sy, sx]
                        if d > 0.05 and d < 5.0:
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

    def draw_hud(self, frame, overlay):
        """Minimal HUD."""
        # Top bar
        bar = frame.copy()
        cv2.rectangle(bar, (0, 0), (WIDTH, 26), (0, 0, 0), -1)
        cv2.addWeighted(bar, 0.5, frame, 0.5, 0, frame)

        if overlay:
            if overlay.get('not_found'):
                status = f"SEARCHING: {overlay.get('label', 'object')}"
                color = OVERLAY_NOT_FOUND
            elif 'objects' in overlay:
                num = len(overlay['objects'])
                names = ', '.join(o['label'] for o in overlay['objects'][:3])
                status = f"DETECTED: {num} objects ({names})"
                color = OVERLAY_FOUND_COLOR
            elif 'label' in overlay:
                status = f"TRACKING: {overlay['label']}"
                color = OVERLAY_FOUND_COLOR
            else:
                status = "LIVE"
                color = (255, 255, 255)
        else:
            status = "LIVE"
            color = (255, 255, 255)

        cv2.putText(frame, status, (8, 17),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)

        # Timestamp
        ts = time.strftime("%H:%M:%S")
        cv2.putText(frame, ts, (WIDTH - 75, 17),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.4, (200, 200, 200), 1, cv2.LINE_AA)

        return frame


def main():
    Gst.init(None)
    rclpy.init()

    # MQTT data endpoint comes from the active backend (resolved at import
    # time into _backend / module globals above) — no probing, no fallback.
    mqtt_endpoint = _backend['iot_data_endpoint']
    print(f"MQTT endpoint: {mqtt_endpoint}", flush=True)

    # Start MQTT listener
    mqtt_listener = MqttOverlayListener(mqtt_endpoint, IOT_CERT, IOT_KEY, IOT_CA, THING_NAME)

    # GStreamer pipeline
    iot_cred = (
        f"iot-certificate,endpoint={IOT_CRED_ENDPOINT},"
        f"cert-path={IOT_CERT},key-path={IOT_KEY},"
        f"ca-path={IOT_CA},role-aliases={ROLE_ALIAS},"
        f"iot-thing-name={THING_NAME}"
    )

    pipeline_str = (
        f'appsrc name=src is-live=true format=time max-bytes={WIDTH * HEIGHT * 3 * 5} '
        f'caps=video/x-raw,format=RGB,width={WIDTH},height={HEIGHT},framerate={FPS}/1 '
        f'! queue max-size-buffers=3 leaky=downstream '
        f'! videoconvert '
        f'! video/x-raw,format=I420 '
        f'! openh264enc bitrate=1500000 complexity=low multi-thread={max(1, os.cpu_count() - 2)} '
        f'! h264parse '
        f'! kvssink stream-name="{STREAM_NAME}" aws-region="{REGION}" '
        f'iot-certificate="{iot_cred}"'
    )

    pipeline = Gst.parse_launch(pipeline_str)
    appsrc = pipeline.get_by_name('src')
    pipeline.set_state(Gst.State.PLAYING)
    print(f'Pipeline started, streaming to {STREAM_NAME}', flush=True)

    node = RosToKvs(appsrc, mqtt_listener)

    spin_thread = threading.Thread(target=rclpy.spin, args=(node,), daemon=True)
    spin_thread.start()

    loop = GLib.MainLoop()
    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        pipeline.set_state(Gst.State.NULL)
        mqtt_listener.stop()
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
