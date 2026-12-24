"""
Bidirectional MoveIt ↔ Robot Bridge via AWS IoT Core

Runs on the Cosmos 3 instance alongside MoveIt.

Outbound (MoveIt → Robot):
  Subscribes to MoveIt controller state, converts joint angles,
  publishes to robot via IoT Core MQTT (auto-heal/moveit/arm_joints).

Inbound (Robot → MoveIt):
  Subscribes to robot's actual joint state via IoT Core MQTT
  (auto-heal/arm6_joints), converts back to MoveIt radians,
  publishes to /joint_states so MoveIt's model matches reality.
  Only active when MoveIt is NOT executing a trajectory (idle).

Usage:
    source /opt/ros/humble/setup.bash
    source ~/moveit_ws/install/setup.bash
    python3 moveit_iot_bridge.py
"""

import json
import math
import os
import ssl
import threading
import time

import numpy as np
import rclpy
from rclpy.node import Node
from control_msgs.msg import JointTrajectoryControllerState
import boto3
import paho.mqtt.client as paho_mqtt


# --- Configuration ---
# Set IOT_ENDPOINT to this account's IoT data endpoint (never commit it):
#   aws iot describe-endpoint --endpoint-type iot:Data-ATS --query endpointAddress --output text
IOT_ENDPOINT = os.environ.get("IOT_ENDPOINT", "<YOUR_IOT_DATA_ENDPOINT>")
REGION = "us-east-2"
MQTT_TOPIC_ARM = "auto-heal/moveit/arm_joints"
MQTT_TOPIC_ROBOT_STATE = "auto-heal/arm6_joints"
MQTT_PORT = 8883

# MoveIt joint names (must match URDF exactly)
ARM_JOINT_NAMES = ['arm1_Joint', 'arm2_Joint', 'arm3_Joint', 'arm4_Joiint', 'arm5_Joint']
GRIP_JOINT_NAMES = ['rlink1_Joint']
ALL_JOINT_NAMES = ARM_JOINT_NAMES + GRIP_JOINT_NAMES

# Cooldown: suppress robot→MoveIt feedback for this many seconds after
# the last MoveIt→Robot command (avoids feedback loop during execution)
FEEDBACK_COOLDOWN_S = 3.0


class MoveItIoTBridge(Node):
    def __init__(self):
        super().__init__('moveit_iot_bridge')

        # IoT Data client for publishing commands TO robot
        self.iot_client = boto3.client('iot-data', region_name=REGION)

        # --- Outbound: MoveIt → Robot ---

        # Subscribe to arm controller state (5 joints)
        self.sub_arm = self.create_subscription(
            JointTrajectoryControllerState,
            '/arm_group_controller/state',
            self.arm_state_callback,
            1
        )

        # Subscribe to gripper controller state (1 joint)
        self.sub_grip = self.create_subscription(
            JointTrajectoryControllerState,
            '/grip_group_controller/state',
            self.grip_state_callback,
            1
        )

        # --- Inbound: Robot → MoveIt ---

        # Action clients for sending trajectories to MoveIt controllers
        from rclpy.action import ActionClient
        from control_msgs.action import FollowJointTrajectory

        self.arm_action_client = ActionClient(
            self, FollowJointTrajectory, '/arm_group_controller/follow_joint_trajectory')
        self.grip_action_client = ActionClient(
            self, FollowJointTrajectory, '/grip_group_controller/follow_joint_trajectory')

        # Wait for action servers (non-blocking, log status)
        self._action_servers_ready = False
        self.create_timer(2.0, self._check_action_servers)

        # Track state
        self.joints = [90.0, 90.0, 90.0, 90.0, 90.0, 30.0]
        self.last_published = [0.0] * 6
        self.publish_threshold = 1.0
        self.last_command_time = 0.0  # Timestamp of last outbound command
        self.feedback_enabled = True  # Whether to accept robot state

        # Start IoT MQTT subscriber for robot state (separate from boto3 publish)
        self._start_mqtt_subscriber()

        self.get_logger().info(f'MoveIt IoT Bridge started (bidirectional)')
        self.get_logger().info(f'  Outbound: MoveIt → {MQTT_TOPIC_ARM} → Robot')
        self.get_logger().info(f'  Inbound:  Robot → {MQTT_TOPIC_ROBOT_STATE} → /joint_states')

    # ==================================================================
    # IoT MQTT Subscriber (for robot state feedback)
    # ==================================================================

    def _check_action_servers(self):
        """Periodically check if action servers are ready."""
        arm_ready = self.arm_action_client.server_is_ready()
        grip_ready = self.grip_action_client.server_is_ready()
        if arm_ready and grip_ready:
            if not self._action_servers_ready:
                self.get_logger().info('Action servers ready (arm + grip)')
                self._action_servers_ready = True
        else:
            if not self._action_servers_ready:
                self.get_logger().info(f'Waiting for action servers... arm={arm_ready} grip={grip_ready}')

    def _start_mqtt_subscriber(self):
        """Start MQTT client to receive robot's actual joint state."""
        # IoT certs on the Cosmos 3 instance
        cert_dir = '/home/ubuntu/certs'
        cert_file = f'{cert_dir}/device.pem.crt'
        key_file = f'{cert_dir}/private.pem.key'
        ca_file = f'{cert_dir}/AmazonRootCA1.pem'

        try:
            # Try paho-mqtt v2 API first, fall back to v1
            try:
                self.mqtt_client = paho_mqtt.Client(
                    client_id="cosmos3-moveit-bridge",
                    protocol=paho_mqtt.MQTTv311,
                    callback_api_version=paho_mqtt.CallbackAPIVersion.VERSION1,
                )
            except (TypeError, AttributeError):
                self.mqtt_client = paho_mqtt.Client(
                    client_id="cosmos3-moveit-bridge",
                    protocol=paho_mqtt.MQTTv311,
                )
            self.mqtt_client.tls_set(
                ca_certs=ca_file, certfile=cert_file, keyfile=key_file,
                tls_version=ssl.PROTOCOL_TLSv1_2
            )
            self.mqtt_client.on_connect = self._on_mqtt_connect
            self.mqtt_client.on_message = self._on_mqtt_message
            self.mqtt_client.on_disconnect = self._on_mqtt_disconnect
            self.mqtt_client.connect(IOT_ENDPOINT, MQTT_PORT, keepalive=60)
            self.mqtt_thread = threading.Thread(target=self.mqtt_client.loop_forever, daemon=True)
            self.mqtt_thread.start()
            self.get_logger().info('MQTT subscriber connecting...')
        except Exception as e:
            self.get_logger().warn(f'MQTT subscriber failed: {e}. Robot→MoveIt feedback disabled.')
            self.feedback_enabled = False

    def _on_mqtt_connect(self, client, userdata, flags, rc):
        if rc == 0:
            client.subscribe(MQTT_TOPIC_ROBOT_STATE, qos=0)
            self.get_logger().info(f'MQTT: connected and subscribed to {MQTT_TOPIC_ROBOT_STATE}')
        else:
            self.get_logger().warn(f'MQTT: connect failed rc={rc}')

    def _on_mqtt_disconnect(self, client, userdata, rc):
        self.get_logger().warn(f'MQTT: disconnected rc={rc}')

    def _on_mqtt_message(self, client, userdata, msg):
        """Handle incoming robot joint state from MQTT."""
        if not self.feedback_enabled:
            return

        # Suppress during active MoveIt execution (cooldown)
        elapsed = time.time() - self.last_command_time
        if elapsed < FEEDBACK_COOLDOWN_S:
            return

        try:
            payload = json.loads(msg.payload.decode())
            # ROS-MQTT bridge format: {"topic": "/arm6_joints", "timestamp": ..., "data": {...}}
            data = payload.get('data', payload)
            self._publish_robot_state_to_moveit(data)
        except Exception as e:
            self.get_logger().warn(f'Robot state parse error: {e}')

    def _publish_robot_state_to_moveit(self, payload):
        """Convert robot servo angles to MoveIt radians and send as trajectory goal."""
        from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint
        from builtin_interfaces.msg import Duration
        from control_msgs.action import FollowJointTrajectory

        # Robot ArmJoints message format:
        # joint1-joint5: servo degrees (0-180), joint6: gripper servo
        try:
            j1 = 180 - int(payload.get('joint1', 90))  # Reverse the 180- transform
            j2 = int(payload.get('joint2', 90))
            j3 = int(payload.get('joint3', 90))
            j4 = int(payload.get('joint4', 90))
            j5 = int(payload.get('joint5', 90))
            j6 = int(payload.get('joint6', 30))
        except (TypeError, ValueError):
            return

        # Convert servo degrees to MoveIt radians (subtract 90° offset)
        arm_rad = [(deg - 90.0) * math.pi / 180.0 for deg in [j1, j2, j3, j4, j5]]

        # Gripper: reverse the mapping
        # servo 180 (closed) → grip_deg 134 → MoveIt rad = (134-180)*pi/180
        # servo 0 (open)     → grip_deg 180 → MoveIt rad = (180-180)*pi/180 = 0
        grip_deg = 180.0 - (float(j6) / 180.0) * (180.0 - 134.0)
        grip_rad = (grip_deg - 180.0) * math.pi / 180.0

        # Send arm trajectory goal via action
        if self.arm_action_client.server_is_ready():
            arm_goal = FollowJointTrajectory.Goal()
            arm_goal.trajectory.joint_names = ARM_JOINT_NAMES
            point = JointTrajectoryPoint()
            point.positions = arm_rad
            point.time_from_start = Duration(sec=0, nanosec=500000000)  # 500ms
            arm_goal.trajectory.points = [point]
            self.arm_action_client.send_goal_async(arm_goal)

        # Send grip trajectory goal via action
        if self.grip_action_client.server_is_ready():
            grip_goal = FollowJointTrajectory.Goal()
            grip_goal.trajectory.joint_names = GRIP_JOINT_NAMES
            grip_point = JointTrajectoryPoint()
            grip_point.positions = [grip_rad]
            grip_point.time_from_start = Duration(sec=0, nanosec=500000000)  # 500ms
            grip_goal.trajectory.points = [grip_point]
            self.grip_action_client.send_goal_async(grip_goal)
        else:
            self.get_logger().warn('Grip action server not ready — skipping')

        self.get_logger().info(
            f'Robot→MoveIt: arm={[int(d) for d in [j1,j2,j3,j4,j5]]}° grip={j6}°')

    # ==================================================================
    # Outbound: MoveIt → Robot
    # ==================================================================

    def arm_state_callback(self, msg):
        """Handle arm controller state from MoveIt."""
        if not msg.actual.positions:
            return

        arm_rad = np.array(msg.actual.positions)
        arm_deg = arm_rad * (180.0 / math.pi)

        if len(msg.actual.positions) == 5:
            mid = np.array([90, 90, 90, 90, 90])
            arm_array = arm_deg + mid
            for i in range(5):
                self.joints[i] = float(arm_array[i])

        self.publish_arm_only()

    def grip_state_callback(self, msg):
        """Handle gripper controller state from MoveIt."""
        if not msg.actual.positions:
            return

        arm_rad = np.array(msg.actual.positions)
        arm_deg = arm_rad * (180.0 / math.pi)

        if len(msg.actual.positions) == 1:
            # Gripper mapping:
            # MoveIt close → grip_deg decreases (toward ~134)
            # MoveIt open  → grip_deg increases (toward ~180)
            # Robot servo: 0 = open, 180 = closed
            grip_deg = float(arm_deg[0] + 180)
            grip_deg_clamped = float(np.clip(grip_deg, 134, 180))
            servo_value = 180.0 - ((grip_deg_clamped - 134.0) / (180.0 - 134.0)) * 180.0
            self.joints[5] = float(np.clip(servo_value, 0, 180))

        self.publish_grip_only()

    def publish_arm_only(self):
        """Publish arm joints (1-5) to IoT Core MQTT if changed."""
        changes = [abs(self.joints[i] - self.last_published[i]) for i in range(5)]
        if max(changes) < self.publish_threshold:
            return

        payload = {
            'joint1': 180 - int(self.joints[0]),
            'joint2': int(self.joints[1]),
            'joint3': int(self.joints[2]),
            'joint4': int(self.joints[3]),
            'joint5': int(self.joints[4]),
            'time': 500,
        }

        try:
            self.iot_client.publish(
                topic=MQTT_TOPIC_ARM,
                qos=0,
                payload=json.dumps(payload)
            )
            self.last_command_time = time.time()  # Mark active execution
            for i in range(5):
                self.last_published[i] = self.joints[i]
            self.get_logger().info(f'Published arm: {payload}')
        except Exception as e:
            self.get_logger().error(f'IoT publish failed: {e}')

    def publish_grip_only(self):
        """Publish gripper joint (6) to IoT Core MQTT if changed."""
        if abs(self.joints[5] - self.last_published[5]) < self.publish_threshold:
            return

        payload = {
            'joint6': int(self.joints[5]),
            'time': 500,
        }

        try:
            self.iot_client.publish(
                topic=MQTT_TOPIC_ARM,
                qos=0,
                payload=json.dumps(payload)
            )
            self.last_command_time = time.time()  # Mark active execution
            self.last_published[5] = self.joints[5]
            self.get_logger().info(f'Published grip: {payload}')
        except Exception as e:
            self.get_logger().error(f'IoT publish failed: {e}')


def main():
    import argparse
    parser = argparse.ArgumentParser(description='MoveIt ↔ Robot Bridge via AWS IoT Core')
    parser.add_argument('--no-echo', action='store_true',
                        help='Disable Robot→MoveIt feedback (only MoveIt→Robot commands). '
                             'Use when agent or other systems are controlling the arm directly.')
    args = parser.parse_args()

    rclpy.init()
    bridge = MoveItIoTBridge()

    if args.no_echo:
        bridge.feedback_enabled = False
        bridge.get_logger().info('Robot→MoveIt echo DISABLED (--no-echo). Only MoveIt→Robot active.')

    print("=" * 60)
    print("MoveIt ↔ Robot Bidirectional Bridge")
    print(f"  Outbound: /arm_group_controller/state → {MQTT_TOPIC_ARM}")
    print(f"            /grip_group_controller/state → {MQTT_TOPIC_ARM}")
    if args.no_echo:
        print(f"  Inbound:  DISABLED (--no-echo)")
    else:
        print(f"  Inbound:  {MQTT_TOPIC_ROBOT_STATE} → /joint_states")
        print(f"  Cooldown: {FEEDBACK_COOLDOWN_S}s after last command")
    print("=" * 60)

    try:
        rclpy.spin(bridge)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
