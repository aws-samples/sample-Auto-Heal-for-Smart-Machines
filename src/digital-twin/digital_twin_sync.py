#!/usr/bin/env python3
"""
Digital Twin Sync: Subscribes to AWS IoT Core MQTT topics from the physical
M3Pro robot and applies joint positions, odometry, and IMU data to the
m3pro.usd articulation in Isaac Sim.

Usage (run inside Isaac Sim's Python environment):
    ~/.local/share/ov/pkg/isaac-sim-*/python.sh digital_twin_sync.py

Or as an Isaac Sim extension script from the Script Editor.
"""
import json
import os
import threading
import time

import numpy as np
from awscrt import io, mqtt
from awsiot import mqtt_connection_builder

# --- Configuration ---
# Set IOT_ENDPOINT to this account's IoT data endpoint (never commit it):
#   aws iot describe-endpoint --endpoint-type iot:Data-ATS --query endpointAddress --output text
IOT_ENDPOINT = os.environ.get("IOT_ENDPOINT", "<YOUR_IOT_DATA_ENDPOINT>")
MQTT_TOPIC_PREFIX = "auto-heal"
USD_PRIM_PATH = "/World/M3Pro"

# Joint mapping: maps indices from the arm6_joints ROS topic to USD joint prim paths
# The M3Pro has 5 arm revolute joints + gripper, 4 wheel joints, and 6 gripper linkage joints
ARM_JOINTS = [
    "/World/M3Pro/joints/arm1_Joint",
    "/World/M3Pro/joints/arm2_Joint",
    "/World/M3Pro/joints/arm3_Joint",
    "/World/M3Pro/joints/arm4_Joiint",  # Note: typo in USD ("Joiint")
    "/World/M3Pro/joints/arm5_Joint",
    "/World/M3Pro/joints/Gripping_Joint",
]

WHEEL_JOINTS = [
    "/World/M3Pro/joints/lwheel1_Joint",
    "/World/M3Pro/joints/lwheel2_Joint",
    "/World/M3Pro/joints/rwheel1_Joint",
    "/World/M3Pro/joints/rwheel2_Joint",
]


def get_iot_credential():
    """Get temporary IoT credentials via EC2 instance metadata (IAM role)."""
    import boto3
    session = boto3.Session(region_name="us-east-2")
    iot_client = session.client("iot")
    endpoint = iot_client.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
    return endpoint, session


def create_mqtt_connection():
    """Create MQTT connection using WebSocket with EC2 instance role credentials."""
    from awscrt.auth import AwsCredentialsProvider

    event_loop_group = io.EventLoopGroup(1)
    host_resolver = io.DefaultHostResolver(event_loop_group)
    client_bootstrap = io.ClientBootstrap(event_loop_group, host_resolver)

    credentials_provider = AwsCredentialsProvider.new_default_chain(client_bootstrap)

    connection = mqtt_connection_builder.websockets_with_default_aws_signing(
        endpoint=IOT_ENDPOINT,
        client_bootstrap=client_bootstrap,
        region="us-east-2",
        credentials_provider=credentials_provider,
        client_id=f"isaac-sim-twin-{int(time.time())}",
        clean_session=True,
    )
    return connection


class DigitalTwinSync:
    """Subscribes to IoT Core and drives the Isaac Sim USD articulation."""

    def __init__(self):
        self._arm_positions = np.zeros(6)
        self._odom_position = np.zeros(3)
        self._odom_orientation = np.array([1.0, 0.0, 0.0, 0.0])  # wxyz
        self._lock = threading.Lock()
        self._connected = False

    def start(self):
        """Connect to IoT Core and subscribe to robot topics."""
        self._connection = create_mqtt_connection()
        connect_future = self._connection.connect()
        connect_future.result(timeout=10)
        self._connected = True
        print("[DigitalTwinSync] Connected to IoT Core")

        # Subscribe to joint positions
        self._connection.subscribe(
            topic=f"{MQTT_TOPIC_PREFIX}/arm6_joints",
            qos=mqtt.QoS.AT_LEAST_ONCE,
            callback=self._on_joints,
        )

        # Subscribe to odometry
        self._connection.subscribe(
            topic=f"{MQTT_TOPIC_PREFIX}/odom_raw",
            qos=mqtt.QoS.AT_LEAST_ONCE,
            callback=self._on_odom,
        )

        # Subscribe to IMU
        self._connection.subscribe(
            topic=f"{MQTT_TOPIC_PREFIX}/imu/data_raw",
            qos=mqtt.QoS.AT_LEAST_ONCE,
            callback=self._on_imu,
        )

        print("[DigitalTwinSync] Subscribed to auto-heal/arm6_joints, odom_raw, imu/data_raw")

    def stop(self):
        if self._connected:
            self._connection.disconnect().result(timeout=5)
            self._connected = False

    def _on_joints(self, topic, payload, **kwargs):
        """Handle joint position messages."""
        try:
            msg = json.loads(payload)
            data = msg.get("data", {})
            # Extract joint positions from the ROS JointState message
            positions = data.get("position", [])
            if positions and len(positions) >= 6:
                with self._lock:
                    self._arm_positions = np.array(positions[:6], dtype=np.float64)
        except Exception as e:
            print(f"[DigitalTwinSync] Joint parse error: {e}")

    def _on_odom(self, topic, payload, **kwargs):
        """Handle odometry messages for base movement."""
        try:
            msg = json.loads(payload)
            data = msg.get("data", {})
            pose = data.get("pose", {}).get("pose", {})
            pos = pose.get("position", {})
            ori = pose.get("orientation", {})
            with self._lock:
                self._odom_position = np.array([
                    pos.get("x", 0.0),
                    pos.get("y", 0.0),
                    pos.get("z", 0.0),
                ])
                # ROS quaternion (xyzw) -> Isaac Sim (wxyz)
                self._odom_orientation = np.array([
                    ori.get("w", 1.0),
                    ori.get("x", 0.0),
                    ori.get("y", 0.0),
                    ori.get("z", 0.0),
                ])
        except Exception as e:
            print(f"[DigitalTwinSync] Odom parse error: {e}")

    def _on_imu(self, topic, payload, **kwargs):
        """Handle IMU messages (for future use — orientation correction)."""
        pass

    def get_arm_positions(self):
        with self._lock:
            return self._arm_positions.copy()

    def get_base_pose(self):
        with self._lock:
            return self._odom_position.copy(), self._odom_orientation.copy()


# --- Isaac Sim Integration ---
# This section runs inside Isaac Sim's Python runtime

def run_in_isaac_sim():
    """Main loop that applies physical robot state to the digital twin."""
    import omni
    import omni.timeline
    from pxr import Usd, UsdGeom, Gf
    from omni.physx import get_physx_interface

    stage = omni.usd.get_context().get_stage()
    if stage is None:
        print("[DigitalTwinSync] ERROR: No stage open")
        return

    sync = DigitalTwinSync()
    sync.start()

    # Get joint prims — we'll rotate the child link xforms directly
    arm_link_paths = [
        "/World/M3Pro/arm1",
        "/World/M3Pro/arm2",
        "/World/M3Pro/arm3",
        "/World/M3Pro/arm4",
        "/World/M3Pro/arm5",
        "/World/M3Pro/Gripping",
    ]
    arm_xforms = []
    for path in arm_link_paths:
        prim = stage.GetPrimAtPath(path)
        if prim.IsValid():
            arm_xforms.append(UsdGeom.Xformable(prim))
            print(f"[DigitalTwinSync] Found link: {path}")
        else:
            arm_xforms.append(None)
            print(f"[DigitalTwinSync] WARNING: Link not found: {path}")

    print(f"[DigitalTwinSync] Driving {len([x for x in arm_xforms if x])} links")

    def on_physics_step(dt):
        arm_pos = sync.get_arm_positions()
        for i, xform in enumerate(arm_xforms):
            if xform is None or i >= len(arm_pos):
                continue
            # Each arm joint rotates around Z axis
            angle = float(arm_pos[i])
            # Set rotation via the joint's rotate op
            ops = xform.GetOrderedXformOps()
            for op in ops:
                if op.GetOpType() == UsdGeom.XformOp.TypeRotateZ:
                    op.Set(float(np.degrees(angle)))
                    break

    # Subscribe to physics step
    physx = get_physx_interface()
    sub = physx.subscribe_physics_step_events(on_physics_step)
    print("[DigitalTwinSync] Physics step subscription active. Digital twin is live.")
    # Keep subscription alive
    global _dt_sync_sub
    _dt_sync_sub = sub


if __name__ == "__main__":
    run_in_isaac_sim()
