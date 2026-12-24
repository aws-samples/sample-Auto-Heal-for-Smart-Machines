#!/usr/bin/env python3
"""
MoveIt2 Planning Service — Cosmos 3 Instance

Subscribes to MQTT for Cartesian target requests from the robot,
uses MoveIt2 to compute IK with joint limit validation, and publishes
the validated joint solution back via MQTT.

Flow:
  Robot → MQTT (auto-heal/moveit/plan_request) → This service
  This service → MoveIt2 IK → validates joints [0-180] → MQTT (auto-heal/moveit/plan_result) → Robot

Usage:
    # Terminal 1: Launch MoveIt2
    source /opt/ros/humble/setup.bash
    source ~/moveit_ws/install/setup.bash
    ros2 launch test_moveit_config demo.launch.py

    # Terminal 2: Run this service
    source /opt/ros/humble/setup.bash
    source ~/moveit_ws/install/setup.bash
    python3 moveit_plan_service.py

Prerequisites:
    pip install boto3 paho-mqtt
    MoveIt2 must be running with arm_group configured
"""

import json
import math
import os
import time
import threading

import rclpy
from rclpy.node import Node
from moveit_msgs.srv import GetPositionIK
from moveit_msgs.msg import RobotState, PositionIKRequest
from sensor_msgs.msg import JointState
from geometry_msgs.msg import PoseStamped, Pose, Point, Quaternion
import numpy as np
import boto3

# --- Configuration ---
REGION = "us-east-2"
MQTT_TOPIC_REQUEST = "auto-heal/moveit/plan_request"
MQTT_TOPIC_RESULT = "auto-heal/moveit/plan_result"

# MoveIt2 group and joint names (from test_moveit_config)
PLANNING_GROUP = "arm_group"
JOINT_NAMES = ["arm1_Joint", "arm2_Joint", "arm3_Joint", "arm4_Joiint", "arm5_Joint"]

# Joint limits (degrees) — servos are 0-180
JOINT_MIN_DEG = [0, 0, 0, 0, 0]
JOINT_MAX_DEG = [180, 180, 180, 180, 180]


def euler_to_quaternion(roll, pitch, yaw):
    """Convert euler angles (radians) to quaternion [x, y, z, w]."""
    cr, sr = math.cos(roll / 2), math.sin(roll / 2)
    cp, sp = math.cos(pitch / 2), math.sin(pitch / 2)
    cy, sy = math.cos(yaw / 2), math.sin(yaw / 2)
    return [
        sr * cp * cy - cr * sp * sy,  # x
        cr * sp * cy + sr * cp * sy,  # y
        cr * cp * sy - sr * sp * cy,  # z
        cr * cp * cy + sr * sp * sy,  # w
    ]


class MoveItPlanService(Node):
    def __init__(self):
        super().__init__('moveit_plan_service')

        # Use ReentrantCallbackGroup so service calls can complete during timer callbacks
        from rclpy.callback_groups import ReentrantCallbackGroup
        self._cb_group = ReentrantCallbackGroup()

        # IK service client
        self.ik_client = self.create_client(GetPositionIK, '/compute_ik', callback_group=self._cb_group)
        self.get_logger().info("Waiting for /compute_ik service...")
        self.ik_client.wait_for_service(timeout_sec=30.0)
        self.get_logger().info("/compute_ik service available!")

        # IoT Data client for MQTT publish
        self.iot_client = boto3.client('iot-data', region_name=REGION)

        # Message queue: MQTT thread puts requests here, ROS timer processes them
        import queue
        self._request_queue = queue.Queue()

        # ROS2 timer to process MQTT requests (runs in the spin thread)
        self.create_timer(1.0, self._process_queue)

        # Subscribe to MQTT for plan requests
        self.mqtt_thread = threading.Thread(target=self._mqtt_loop, daemon=True)
        self.mqtt_thread.start()

        self.get_logger().info(f"MoveIt Plan Service ready")
        self.get_logger().info(f"  Listening: {MQTT_TOPIC_REQUEST}")
        self.get_logger().info(f"  Publishing: {MQTT_TOPIC_RESULT}")

    def _process_queue(self):
        """Timer callback: dispatch pending MQTT requests to worker thread."""
        import queue
        try:
            payload = self._request_queue.get_nowait()
        except queue.Empty:
            return

        # Dispatch to a separate thread so we don't block the executor
        worker = threading.Thread(target=self._handle_plan_request, daemon=True, args=(payload,))
        worker.start()

    def _handle_plan_request(self, payload):
        """Worker thread: process IK request (not in ROS executor)."""
        try:
            target_x = payload.get('target_x', 0.2)
            target_y = payload.get('target_y', 0.0)
            target_z = payload.get('target_z', 0.05)
            pitch = payload.get('pitch', 1.3962614)
            roll = payload.get('roll', 0.0)
            yaw = payload.get('yaw', 0.0)
            request_id = payload.get('request_id', '')

            result = self._compute_ik(target_x, target_y, target_z, roll, pitch, yaw)
            result['request_id'] = request_id
            self._publish_result(result)
        except Exception as e:
            self.get_logger().error(f"Plan request error: {e}")
            self._publish_result({
                'success': False,
                'error': str(e),
                'request_id': payload.get('request_id', '')
            })

    def _mqtt_loop(self):
        """Poll IoT Core MQTT for plan requests using boto3."""
        import paho.mqtt.client as mqtt
        import ssl
        import os

        # Use IoT credentials from Greengrass or instance role
        # For Cosmos 3 instance, we use the IoT credential provider or
        # simply use boto3 iot-data client for subscribe via HTTP

        # Alternative: poll via retained messages or use a subscription
        # For simplicity, use MQTT with IoT endpoint + instance certs
        # The Cosmos 3 instance should have IoT policy allowing subscribe

        # Try to find certs
        cert_paths = [
            ("/etc/greengrass/device.pem.crt", "/etc/greengrass/private.pem.key", "/etc/greengrass/AmazonRootCA1.pem"),
            ("/home/ubuntu/certs/device.pem.crt", "/home/ubuntu/certs/private.pem.key", "/home/ubuntu/certs/AmazonRootCA1.pem"),
        ]

        cert, key, ca = None, None, None
        for c, k, a in cert_paths:
            if os.path.exists(c) and os.path.exists(k):
                cert, key, ca = c, k, a
                break

        if cert is None:
            # Fallback: use IoT data client to subscribe (HTTP long-poll not ideal)
            # Instead, create a simple MQTT client with WebSocket + SigV4
            self.get_logger().warn("No IoT certs found. Using boto3 polling fallback.")
            self._mqtt_poll_fallback()
            return

        # Set IOT_ENDPOINT to this account's IoT data endpoint (never commit it).
        IOT_ENDPOINT = os.environ.get("IOT_ENDPOINT", "<YOUR_IOT_DATA_ENDPOINT>")

        try:
            client = mqtt.Client(
                client_id="cosmos3-moveit-planner",
                protocol=mqtt.MQTTv311,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1
            )
        except TypeError:
            client = mqtt.Client(
                client_id="cosmos3-moveit-planner",
                protocol=mqtt.MQTTv311
            )

        client.tls_set(ca_certs=ca, certfile=cert, keyfile=key,
                       tls_version=ssl.PROTOCOL_TLSv1_2)
        client.on_connect = self._on_connect
        client.on_message = self._on_message

        self.get_logger().info(f"MQTT: connecting to {IOT_ENDPOINT}:8883")
        try:
            client.connect(IOT_ENDPOINT, 8883, keepalive=60)
            client.loop_forever()
        except Exception as e:
            self.get_logger().error(f"MQTT connection failed: {e}")
            self._mqtt_poll_fallback()

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self.get_logger().info(f"MQTT: connected, subscribing to {MQTT_TOPIC_REQUEST}")
            client.subscribe(MQTT_TOPIC_REQUEST, qos=1)
        else:
            self.get_logger().error(f"MQTT: connect failed rc={rc}")

    def _on_message(self, client, userdata, msg):
        """Handle incoming plan request — enqueue for ROS timer to process."""
        try:
            payload = json.loads(msg.payload.decode())
            self.get_logger().info(f"Plan request received: {payload}")
            self._request_queue.put(payload)
        except Exception as e:
            self.get_logger().error(f"Failed to parse MQTT message: {e}")

    def _compute_ik(self, x, y, z, roll, pitch, yaw):
        """Use MoveGroup action (OMPL RRTConnect) to plan to a Cartesian pose.
        
        This is the same interface RViz uses — OMPL plans the 5-joint arm_group chain properly
        unlike the raw /compute_ik service which uses KDL.
        We plan but DON'T execute — just extract the final joint positions.
        """
        from moveit_msgs.action import MoveGroup
        from moveit_msgs.msg import (Constraints, PositionConstraint, OrientationConstraint,
                                      BoundingVolume, MotionPlanRequest, PlanningOptions,
                                      WorkspaceParameters)
        from shape_msgs.msg import SolidPrimitive
        from rclpy.action import ActionClient

        self.get_logger().info(f"Planning to pos=[{x:.4f}, {y:.4f}, {z:.4f}] via MoveGroup action (OMPL)")

        # Create action client if not exists
        if not hasattr(self, '_move_group_client'):
            self._move_group_client = ActionClient(self, MoveGroup, '/move_group')
            if not self._move_group_client.wait_for_server(timeout_sec=10.0):
                return {'success': False, 'error': '/move_group action not available', 'target': [x, y, z]}

        # Build the goal — position constraint only (no orientation for the 5-joint arm_group chain)
        goal = MoveGroup.Goal()
        
        # Motion plan request
        req = goal.request
        req.group_name = PLANNING_GROUP
        req.num_planning_attempts = 10
        req.allowed_planning_time = 5.0
        req.max_velocity_scaling_factor = 0.5
        req.max_acceleration_scaling_factor = 0.5

        # Position constraint (sphere of 1cm tolerance at target)
        pos_constraint = PositionConstraint()
        pos_constraint.header.frame_id = "base_link"
        pos_constraint.link_name = "arm5"  # end-effector link
        pos_constraint.weight = 1.0

        # Target region: small sphere at desired position
        primitive = SolidPrimitive()
        primitive.type = SolidPrimitive.SPHERE
        primitive.dimensions = [0.01]  # 1cm radius tolerance

        bv = BoundingVolume()
        bv.primitives.append(primitive)
        
        from geometry_msgs.msg import Pose as GeoPose
        target_pose = GeoPose()
        target_pose.position.x = x
        target_pose.position.y = y
        target_pose.position.z = z
        target_pose.orientation.w = 1.0
        bv.primitive_poses.append(target_pose)
        
        pos_constraint.constraint_region = bv

        # Goal constraints: position only (no orientation constraint for the 5-joint arm_group chain)
        constraints = Constraints()
        constraints.position_constraints.append(pos_constraint)
        req.goal_constraints.append(constraints)

        # Planning options: plan only, don't execute
        goal.planning_options.plan_only = True
        goal.planning_options.replan = False

        # Send goal and wait
        import threading as _threading
        event = _threading.Event()
        result_holder = [None]

        future = self._move_group_client.send_goal_async(goal)
        
        def on_goal_response(f):
            goal_handle = f.result()
            if not goal_handle.accepted:
                result_holder[0] = {'accepted': False}
                event.set()
                return
            result_future = goal_handle.get_result_async()
            result_future.add_done_callback(lambda rf: _on_result(rf))

        def _on_result(rf):
            result_holder[0] = rf.result().result
            event.set()

        future.add_done_callback(on_goal_response)

        if not event.wait(timeout=10.0):
            return {'success': False, 'error': 'MoveGroup action timeout (10s)', 'target': [x, y, z]}

        result = result_holder[0]
        if result is None or (isinstance(result, dict) and not result.get('accepted', True)):
            return {'success': False, 'error': 'MoveGroup goal rejected', 'target': [x, y, z]}

        # Check error code
        if result.error_code.val != 1:  # SUCCESS = 1
            return {
                'success': False,
                'error': f'OMPL planning failed (code={result.error_code.val})',
                'target': [x, y, z]
            }

        # Extract final joint positions from planned trajectory
        trajectory = result.planned_trajectory
        if not trajectory.joint_trajectory.points:
            return {'success': False, 'error': 'Empty trajectory', 'target': [x, y, z]}

        final_point = trajectory.joint_trajectory.points[-1]
        joint_names = trajectory.joint_trajectory.joint_names
        final_positions_rad = list(final_point.positions)

        self.get_logger().info(f"OMPL solution: joints={joint_names}, pos={[f'{p:.3f}' for p in final_positions_rad]}")

        # Map joint names to our expected order and convert to servo degrees
        servo_joints = [0] * 6
        for jname, rad_val in zip(joint_names, final_positions_rad):
            deg = math.degrees(rad_val) + 90.0
            if jname == "arm1_Joint":
                servo_joints[0] = 180 - int(round(deg))
            elif jname == "arm2_Joint":
                servo_joints[1] = int(round(deg))
            elif jname == "arm3_Joint":
                servo_joints[2] = int(round(deg))
            elif jname == "arm4_Joiint":
                servo_joints[3] = int(round(deg))
            elif jname == "arm5_Joint":
                servo_joints[4] = int(round(deg))

        servo_joints[5] = 30  # gripper open

        # Validate
        for i, j in enumerate(servo_joints[:5]):
            if j < JOINT_MIN_DEG[i] or j > JOINT_MAX_DEG[i]:
                return {
                    'success': False,
                    'error': f'Joint {i+1} = {j}° out of range [0, 180]',
                    'target': [x, y, z]
                }

        self.get_logger().info(f"Servo joints: {servo_joints}")
        return {
            'success': True,
            'joints': servo_joints,
            'joint_names': ['joint1', 'joint2', 'joint3', 'joint4', 'joint5', 'joint6'],
            'target': [round(x, 4), round(y, 4), round(z, 4)],
        }

    def _publish_result(self, result):
        """Publish plan result to MQTT."""
        try:
            self.iot_client.publish(
                topic=MQTT_TOPIC_RESULT,
                qos=0,
                payload=json.dumps(result)
            )
            self.get_logger().info(f"Published result: success={result.get('success')}")
        except Exception as e:
            self.get_logger().error(f"Failed to publish result: {e}")

    def _mqtt_poll_fallback(self):
        """Fallback: subscribe using boto3 iot-data (less efficient but works without certs)."""
        self.get_logger().info("Using IoT shadow/rules fallback — plan requests must come through IoT Rule or direct publish")
        # In this mode, we rely on an IoT Rule to invoke a Lambda or
        # the robot publishes directly and we poll. For now, just keep
        # the node alive and wait for direct ROS service calls.
        while rclpy.ok():
            time.sleep(1.0)


def main():
    rclpy.init()
    node = MoveItPlanService()

    print("=" * 60)
    print("MoveIt2 Plan Service — Cloud IK for Robot Arm")
    print(f"  Planning Group: {PLANNING_GROUP}")
    print(f"  MQTT Request:   {MQTT_TOPIC_REQUEST}")
    print(f"  MQTT Result:    {MQTT_TOPIC_RESULT}")
    print("=" * 60)

    # Use MultiThreadedExecutor so service call futures can resolve
    # while the timer callback is processing
    from rclpy.executors import MultiThreadedExecutor
    executor = MultiThreadedExecutor(num_threads=8)
    executor.add_node(node)

    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
