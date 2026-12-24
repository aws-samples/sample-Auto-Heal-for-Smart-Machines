#!/usr/bin/env python3
"""Publish the M3Pro passive joints so MoveIt has a COMPLETE robot state.

The mock/ros2_control setup only publishes the actuated joints (arm1..arm5,
rlink1). The URDF also has passive joints — Camera_Joint and the four wheels —
that nothing publishes, so the planning_scene_monitor logs:

  "The complete state of the robot is not yet known. Missing Camera_Joint,
   lwheel1_Joint, lwheel2_Joint, rwheel1_Joint, rwheel2_Joint"

and rejects EVERY motion plan with code 99999. Publishing these joints at a
fixed 0.0 completes the state and unblocks planning. Run this alongside
demo.launch.py (it publishes on /joint_states, which the scene monitor
aggregates with the controller-published joints).
"""
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import JointState

PASSIVE_JOINTS = [
    "Camera_Joint",
    "lwheel1_Joint",
    "lwheel2_Joint",
    "rwheel1_Joint",
    "rwheel2_Joint",
]


class PassiveJointPublisher(Node):
    def __init__(self):
        super().__init__("passive_joint_publisher")
        self.pub = self.create_publisher(JointState, "/joint_states", 10)
        self.timer = self.create_timer(0.1, self._tick)  # 10 Hz
        self.get_logger().info(
            "Publishing passive joints at 0.0: " + ", ".join(PASSIVE_JOINTS)
        )

    def _tick(self):
        msg = JointState()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.name = list(PASSIVE_JOINTS)
        msg.position = [0.0] * len(PASSIVE_JOINTS)
        msg.velocity = [0.0] * len(PASSIVE_JOINTS)
        msg.effort = [0.0] * len(PASSIVE_JOINTS)
        self.pub.publish(msg)


def main():
    rclpy.init()
    node = PassiveJointPublisher()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
