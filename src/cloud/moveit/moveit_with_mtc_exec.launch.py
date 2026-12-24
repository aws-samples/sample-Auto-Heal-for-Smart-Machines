#!/usr/bin/env python3
"""Launch move_group WITH the MTC ExecuteTaskSolutionCapability.

The stock demo/move_group launch does not load the capability that provides
the 'execute_task_solution' action server, so MTC's task.execute() logs
"Failed to connect to the 'execute_task_solution' action server" and the arm
never moves. This launch adds that capability (from
moveit_task_constructor_capabilities) plus RViz, so MTC solutions execute and
the arm moves.
"""
import os
from launch import LaunchDescription
from launch_ros.actions import Node
from moveit_configs_utils import MoveItConfigsBuilder
from ament_index_python.packages import get_package_share_directory


def generate_launch_description():
    moveit_config = MoveItConfigsBuilder(
        "M3Pro", package_name="test_moveit_config"
    ).to_moveit_configs()

    # Enable the MTC execution capability in move_group.
    move_group_capabilities = {
        "capabilities": "move_group/ExecuteTaskSolutionCapability"
    }

    ld = []

    ld.append(Node(
        package="moveit_ros_move_group",
        executable="move_group",
        output="screen",
        parameters=[moveit_config.to_dict(), move_group_capabilities],
    ))

    # ros2_control + controllers
    ld.append(Node(
        package="controller_manager",
        executable="ros2_control_node",
        parameters=[moveit_config.robot_description,
                    os.path.join(
                        get_package_share_directory("test_moveit_config"),
                        "config", "ros2_controllers.yaml")],
        output="screen",
    ))
    for ctrl in ["joint_state_broadcaster", "arm_group_controller",
                 "grip_group_controller"]:
        ld.append(Node(
            package="controller_manager", executable="spawner",
            arguments=[ctrl, "-c", "/controller_manager"], output="screen",
        ))

    # robot_state_publisher
    ld.append(Node(
        package="robot_state_publisher", executable="robot_state_publisher",
        output="screen", parameters=[moveit_config.robot_description],
    ))

    # RViz with the MoveIt config
    rviz_cfg = os.path.join(
        get_package_share_directory("test_moveit_config"),
        "config", "moveit.rviz")
    ld.append(Node(
        package="rviz2", executable="rviz2", output="screen",
        arguments=["-d", rviz_cfg],
        parameters=[moveit_config.robot_description,
                    moveit_config.robot_description_semantic,
                    moveit_config.robot_description_kinematics],
    ))

    return LaunchDescription(ld)
