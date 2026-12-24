#!/usr/bin/env python3
"""Launch the M3Pro MTC pick-and-place task with full MoveIt config params.

Standalone MTC nodes need the MoveIt config (robot_description, SRDF,
kinematics.yaml, joint limits, planning pipelines) passed as node parameters —
otherwise ComputeIK finds "No kinematics plugins defined" and planning falls
back to CHOMP. This mirrors moveit_task_constructor_demo/launch/run.launch.py.

Run:
  source /opt/ros/humble/setup.bash
  source ~/moveit_ws/install/setup.bash
  ros2 launch <this file>   # or: ros2 launch mtc_pick_place.launch.py
"""
from launch import LaunchDescription
from launch_ros.actions import Node
from moveit_configs_utils import MoveItConfigsBuilder


def generate_launch_description():
    moveit_config = (
        MoveItConfigsBuilder("M3Pro", package_name="test_moveit_config")
        .to_moveit_configs()
    )

    task_node = Node(
        executable="/home/ubuntu/moveit_ws/mtc_pick_place.py",
        output="screen",
        parameters=[
            moveit_config.robot_description,
            moveit_config.robot_description_semantic,
            moveit_config.robot_description_kinematics,
            moveit_config.joint_limits,
            moveit_config.planning_pipelines,
        ],
    )

    return LaunchDescription([task_node])
