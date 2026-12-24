#! /usr/bin/env python3
"""MoveIt Task Constructor cylinder pick-and-place — M3Pro (named-pose grasp).

Uses MoveIt Task Constructor with pick_ik, but drives the grasp from the
operator-created **'pick' SRDF pose** — a joint configuration that bends the
arm down to the object WITHOUT colliding with the robot base (FK: gripper at
~(0.205, 0.011, 0.028), i.e. ground level). This sidesteps the two things that
kept failing on this column-mounted arm (a 6-DOF arm whose arm_group positioning
chain is 5 joints to arm5, so full 6-DOF Cartesian IK is under-constrained):
  - GenerateGraspPose orientations whose finger-close collided, and
  - Cartesian straight-line approaches that left the reachable set (min_fraction).

Because 'pick' is a validated joint pose, every arm motion is a joint-space
MoveTo (always solvable, collision-checked) rather than Cartesian IK.

Sequence:
  CurrentState -> open gripper -> add cylinder at the pick gripper point
  -> allow gripper<->object collision
  -> MoveTo('pick')            (arm bends down to the object)
  -> MoveTo('grasp_close')     (partial close sized to the object)
  -> attach object
  -> MoveTo('up')              (lift, joint-space)
  -> MoveTo('init')            (carry to a place-ish pose)
  -> MoveTo('grasp'->open)     (release)
  -> detach
  -> MoveTo('init')            (home)
Then EXECUTE the solution so the arm moves in RViz.

Run:  ros2 launch mtc_pick_place.launch.py
"""

import math
import time

import rclcpp
from moveit.task_constructor import core, stages
from geometry_msgs.msg import PoseStamped
from moveit_msgs.msg import CollisionObject, PlanningScene, AttachedCollisionObject
from moveit_msgs.srv import ApplyPlanningScene, GetPlanningScene
from moveit_msgs.msg import PlanningSceneComponents
from shape_msgs.msg import SolidPrimitive


ARM = "arm_group"
GRIP = "grip_group"
HAND_FRAME = "arm5"
GRIP_LINK = "Gripping"
BASE = "base_link"
OBJECT = "cylinder"
CYL_HEIGHT = 0.06
CYL_RADIUS = 0.0125

# Where the 'pick' pose puts the gripper (FK of Gripping): the object sits here.
PICK_GRIPPER_XYZ = (0.205, 0.011, 0.03)

GRIPPER_LINKS = ["arm4", "arm5", "DCW2", "Gripping",
                 "rlink1", "rlink2", "rlink3", "llink1", "llink2", "llink3"]


def clear_and_add_object():
    """Clear stale objects and add the cylinder at the pick gripper location."""
    import rclpy
    rclpy.init()
    nd = rclpy.create_node("mtc_scene_setup")
    apply_cli = nd.create_client(ApplyPlanningScene, "/apply_planning_scene")
    get_cli = nd.create_client(GetPlanningScene, "/get_planning_scene")
    apply_cli.wait_for_service(timeout_sec=10.0)

    # clear stale world + attached objects
    if get_cli.wait_for_service(timeout_sec=5.0):
        greq = GetPlanningScene.Request()
        greq.components.components = (
            PlanningSceneComponents.WORLD_OBJECT_NAMES
            | PlanningSceneComponents.ROBOT_STATE_ATTACHED_OBJECTS
        )
        gf = get_cli.call_async(greq)
        rclpy.spin_until_future_complete(nd, gf, timeout_sec=5.0)
        clr = PlanningScene()
        clr.is_diff = True
        clr.robot_state.is_diff = True
        if gf.result():
            for wo in gf.result().scene.world.collision_objects:
                r = CollisionObject()
                r.id = wo.id
                r.operation = CollisionObject.REMOVE
                clr.world.collision_objects.append(r)
            for ao in gf.result().scene.robot_state.attached_collision_objects:
                d = AttachedCollisionObject()
                d.object.id = ao.object.id
                d.object.operation = CollisionObject.REMOVE
                clr.robot_state.attached_collision_objects.append(d)
        cf = apply_cli.call_async(ApplyPlanningScene.Request(scene=clr))
        rclpy.spin_until_future_complete(nd, cf, timeout_sec=5.0)

    co = CollisionObject()
    co.header.frame_id = BASE
    co.id = OBJECT
    prim = SolidPrimitive()
    prim.type = SolidPrimitive.CYLINDER
    prim.dimensions = [CYL_HEIGHT, CYL_RADIUS]
    co.primitives.append(prim)
    pose = PoseStamped()
    pose.pose.orientation.w = 1.0
    pose.pose.position.x = PICK_GRIPPER_XYZ[0]
    pose.pose.position.y = PICK_GRIPPER_XYZ[1]
    pose.pose.position.z = PICK_GRIPPER_XYZ[2]
    co.primitive_poses.append(pose.pose)
    co.operation = CollisionObject.ADD
    scene = PlanningScene()
    scene.is_diff = True
    scene.world.collision_objects.append(co)
    af = apply_cli.call_async(ApplyPlanningScene.Request(scene=scene))
    rclpy.spin_until_future_complete(nd, af, timeout_sec=10.0)
    nd.destroy_node()
    rclpy.shutdown()
    print("Scene ready: cylinder at pick gripper point", PICK_GRIPPER_XYZ)


def main():
    rclcpp.init()
    node = rclcpp.Node("mtc_pick_place")

    clear_and_add_object()

    task = core.Task()
    task.name = "m3pro named-pose pick + place"
    task.loadRobotModel(node)

    joint = core.JointInterpolationPlanner()

    task.add(stages.CurrentState("current"))

    # open gripper
    o = stages.MoveTo("open gripper", joint)
    o.group = GRIP
    o.setGoal("open")
    task.add(o)

    # allow gripper<->object collision (so grasp pose + close are valid)
    allow = stages.ModifyPlanningScene("allow gripper-object")
    allow.allowCollisions(OBJECT, GRIPPER_LINKS, True)
    task.add(allow)

    # move the arm DOWN to the object using the operator's validated 'pick' pose
    to_pick = stages.MoveTo("move to pick", joint)
    to_pick.group = ARM
    to_pick.setGoal("pick")
    task.add(to_pick)

    # close the gripper to the object (partial, sized to the cylinder)
    close = stages.MoveTo("close gripper", joint)
    close.group = GRIP
    close.setGoal("grasp_close")
    task.add(close)

    # attach the object → it is now carried
    attach = stages.ModifyPlanningScene("attach object")
    attach.attachObject(OBJECT, GRIP_LINK)
    task.add(attach)

    # lift by moving to the 'up' named pose (joint-space, no Cartesian)
    lift = stages.MoveTo("lift", joint)
    lift.group = ARM
    lift.setGoal("up")
    task.add(lift)

    # carry to the 'init' pose (stand-in for a place location)
    carry = stages.MoveTo("carry to place", joint)
    carry.group = ARM
    carry.setGoal("init")
    task.add(carry)

    # open the gripper to release
    release = stages.MoveTo("release", joint)
    release.group = GRIP
    release.setGoal("open")
    task.add(release)

    # detach
    detach = stages.ModifyPlanningScene("detach object")
    detach.detachObject(OBJECT, GRIP_LINK)
    task.add(detach)

    # return home
    home = stages.MoveTo("home", joint)
    home.group = ARM
    home.setGoal("init")
    task.add(home)

    # --- plan + execute ---
    print("=" * 60)
    ok = False
    try:
        ok = task.plan(5)
    except Exception as e:
        print(f"plan() raised: {e}")

    if ok and len(task.solutions) > 0:
        best = task.solutions[0]
        print(f"MTC PLAN SUCCEEDED — {len(task.solutions)} solution(s), "
              f"best cost {best.cost:.4f}")
        task.publish(best)
        print("Executing sub-trajectories directly on the controllers "
              "(arm will move in RViz)...")
        execute_directly(best.toMsg())
    else:
        print("MTC PLAN FAILED — see per-stage counts above.")
    print("=" * 60)
    time.sleep(3)
    return 0 if ok else 1


def execute_directly(sol_msg):
    """Execute an MTC solution on the real controllers, in order:
      - for motion sub-trajectories: send to the follow_joint_trajectory
        controllers (verified to move the arm), and
      - for scene sub-steps: apply the sub's scene_diff to the live planning
        scene, so attachObject/detachObject actually parent the cylinder to the
        gripper (and release it) — this is what makes the block LIFT and PLACE
        with the arm. MTC's own executor does this; we replicate it directly.
    """
    import rclpy
    from rclpy.action import ActionClient
    from control_msgs.action import FollowJointTrajectory
    from moveit_msgs.srv import ApplyPlanningScene

    rclpy.init()
    ex = rclpy.create_node("mtc_direct_exec")
    arm_ac = ActionClient(ex, FollowJointTrajectory,
                          "/arm_group_controller/follow_joint_trajectory")
    grip_ac = ActionClient(ex, FollowJointTrajectory,
                           "/grip_group_controller/follow_joint_trajectory")
    scene_cli = ex.create_client(ApplyPlanningScene, "/apply_planning_scene")
    arm_ac.wait_for_server(timeout_sec=10)
    grip_ac.wait_for_server(timeout_sec=10)
    scene_cli.wait_for_service(timeout_sec=10)

    n_traj = 0
    n_scene = 0
    for i, sub in enumerate(sol_msg.sub_trajectory):
        jt = sub.trajectory.joint_trajectory

        if jt.points and jt.joint_names:
            # --- motion: send to the matching controller ---
            ac = grip_ac if any("rlink" in j for j in jt.joint_names) else arm_ac
            target = [round(p, 2) for p in jt.points[-1].positions]
            print(f"  sub[{i}] MOVE {list(jt.joint_names)} target={target} "
                  f"({len(jt.points)} pts)")
            goal = FollowJointTrajectory.Goal()
            goal.trajectory = jt
            fut = ac.send_goal_async(goal)
            rclpy.spin_until_future_complete(ex, fut, timeout_sec=10)
            gh = fut.result()
            if gh is None or not gh.accepted:
                print(f"    sub[{i}] rejected")
            else:
                rf = gh.get_result_async()
                rclpy.spin_until_future_complete(ex, rf, timeout_sec=15)
                n_traj += 1
            end_t = jt.points[-1].time_from_start
            time.sleep(min(end_t.sec + end_t.nanosec * 1e-9 + 0.3, 6.0))

        # --- apply this sub's scene diff (attach/detach/allow-collision) ---
        sd = sub.scene_diff
        has_attach = len(sd.robot_state.attached_collision_objects) > 0
        has_world = len(sd.world.collision_objects) > 0
        if has_attach or has_world:
            sd.is_diff = True
            sd.robot_state.is_diff = True
            req = ApplyPlanningScene.Request()
            req.scene = sd
            sf = scene_cli.call_async(req)
            rclpy.spin_until_future_complete(ex, sf, timeout_sec=10)
            n_scene += 1
            for aco in sd.robot_state.attached_collision_objects:
                op = ord(aco.object.operation) if isinstance(
                    aco.object.operation, (bytes, str)) else int(aco.object.operation)
                opname = {0: "ADD/attach", 1: "REMOVE", 2: "APPEND",
                          3: "MOVE"}.get(op, f"op{op}")
                print(f"  sub[{i}] SCENE {opname} '{aco.object.id}' "
                      f"-> {aco.link_name}")
            time.sleep(0.3)

    print(f"Executed {n_traj} trajectories + {n_scene} scene updates "
          f"(block lifts/places with the gripper).")
    ex.destroy_node()
    rclpy.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
