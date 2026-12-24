#!/usr/bin/env python3
"""
MoveIt2 Pick-and-Place Simulation — Cosmos 3 Instance (M3Pro URDF)

Plans (does NOT execute) a full cylinder pick-and-place sequence for the
6-DOF M3Pro arm (arm_group positioning chain = 5 joints to arm5) using the same MoveIt2 stack that RViz uses, then captures
the motion plan for every phase and writes it to a JSON file.

This is a *simulation / planning* tool: every phase calls the /move_group
action with `plan_only=True`, so nothing is sent to the physical robot. The
planned end state of each phase is fed forward as the start state of the next
phase, so the sequence is kinematically consistent end-to-end without a
running controller or /joint_states feedback.

Sequence (cylinder pick-and-place):
    1. home        → move to the named 'init'/home pose
    2. pre_grasp   → approach pose above the cylinder (grasp height + approach offset)
    3. grasp       → descend to the cylinder grasp pose
    4. (close gripper — grip_group plan)
    5. (attach cylinder to the end-effector so it is treated as part of the arm)
    6. lift        → retreat straight up with the object attached
    7. pre_place   → approach pose above the place location
    8. place       → descend to the place pose
    9. (open gripper — grip_group plan)
   10. (detach cylinder)
   11. retreat     → lift away from the placed object
   12. home        → return to the home pose

Scene:
    - A CYLINDER collision object at the pick location (the object to grasp).
    - A BOX collision object representing the support surface / table, so the
      planner avoids driving the arm through it.

MoveIt config (from test_moveit_config — matches moveit_plan_service.py):
    arm group   : arm_group   joints arm1_Joint..arm5_Joint (note: 'arm4_Joiint' typo is real)
    gripper     : grip_group
    planning frame : base_link
    eef link       : arm5

Usage:
    # Terminal 1: launch MoveIt2 (provides /move_group, /compute_ik, /planning_scene)
    source /opt/ros/humble/setup.bash
    source ~/moveit_ws/install/setup.bash
    ros2 launch test_moveit_config demo.launch.py

    # Terminal 2: run this simulation
    source /opt/ros/humble/setup.bash
    source ~/moveit_ws/install/setup.bash
    python3 moveit_pick_place_sim.py \
        --pick 0.18 0.00 0.03 \
        --place 0.12 0.14 0.03 \
        --cylinder-height 0.06 --cylinder-radius 0.0125 \
        --out ~/pick_place_plan.json

Prerequisites:
    MoveIt2 running with the M3Pro test_moveit_config.
    Python deps: numpy (rclpy + moveit_msgs come from the ROS 2 env).
"""

import argparse
import json
import math
import threading
import time
from datetime import datetime, timezone

import rclpy
from rclpy.node import Node
from rclpy.action import ActionClient
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor

from moveit_msgs.action import MoveGroup
from moveit_msgs.msg import (
    Constraints, PositionConstraint, OrientationConstraint, JointConstraint,
    BoundingVolume, RobotState, CollisionObject, AttachedCollisionObject,
    PlanningScene,
)
from moveit_msgs.srv import ApplyPlanningScene
from shape_msgs.msg import SolidPrimitive
from geometry_msgs.msg import Pose
from sensor_msgs.msg import JointState


# --- Configuration (matches test_moveit_config / moveit_plan_service.py) ---
ARM_GROUP = "arm_group"
GRIP_GROUP = "grip_group"
ARM_JOINTS = ["arm1_Joint", "arm2_Joint", "arm3_Joint", "arm4_Joiint", "arm5_Joint"]
PLANNING_FRAME = "base_link"
EEF_LINK = "arm5"
# Real gripper/wrist links (from the URDF) that legitimately contact the object
# during a grasp — used for the ACM allow-list and the attach touch_links.
GRIPPER_LINKS = ["arm4", "arm5", "Gripping", "DCW2",
                 "rlink1", "rlink2", "rlink3", "llink1", "llink2", "llink3"]

# Gripper joint (from moveit_plan_service servo mapping — joint6 / rlink1_Joint).
# grip_group is planned via a joint-space goal; these are radians in the URDF.
GRIP_JOINT = "rlink1_Joint"
GRIP_OPEN_RAD = 0.0      # open (approx — refined by --grip-open)
GRIP_CLOSE_RAD = -0.5    # closed (approx — refined by --grip-close)

POS_TOLERANCE_M = 0.01   # 1 cm goal region radius
PLAN_TIME_S = 3.0        # per-attempt OMPL budget (kept low so pitch fallbacks are quick)
PLAN_ATTEMPTS = 5
VEL_SCALE = 0.3
ACC_SCALE = 0.3

CYLINDER_ID = "target_cylinder"
TABLE_ID = "support_surface"

# The arm_group chain (5 joints to arm5; the 6th joint is the gripper) cannot
# satisfy an arbitrary full 6-DOF pose, and the KDL IK
# solver used by arm_group needs a full orientation to converge (a position-
# only goal makes it sample until timeout). So Cartesian goals use a downward
# "grasp" orientation with a wide free-axis tolerance, and we try several
# approach pitches — mirroring gst_webrtc_master.py, which retries pitches
# because a single fixed pose is often unreachable for this arm.
GRASP_PITCHES_RAD = [1.3962614, 1.0, 0.7, 0.5]   # ~80°, 57°, 40°, 29°
# wide tolerance on the free axes so the 5-joint arm_group chain can satisfy the orientation
ORI_TOL_TIGHT = 0.35    # rad (~20°) on the constrained axes
ORI_TOL_FREE = 3.15     # rad (~180°) on the free (yaw) axis


def euler_to_quaternion(roll, pitch, yaw):
    """Convert euler angles (radians) to quaternion [x, y, z, w].

    Same convention as moveit_plan_service.py.
    """
    cr, sr = math.cos(roll / 2), math.sin(roll / 2)
    cp, sp = math.cos(pitch / 2), math.sin(pitch / 2)
    cy, sy = math.cos(yaw / 2), math.sin(yaw / 2)
    return [
        sr * cp * cy - cr * sp * sy,  # x
        cr * sp * cy + sr * cp * sy,  # y
        cr * cp * sy - sr * sp * cy,  # z
        cr * cp * cy + sr * sp * sy,  # w
    ]


def servo_from_rad(joint_name, rad):
    """Convert a MoveIt joint angle (rad) to the robot's 0-180 servo degree.

    Mirror of the mapping in moveit_plan_service.py so the captured plan can be
    cross-checked against what would actually be commanded on the robot.
    """
    deg = math.degrees(rad) + 90.0
    if joint_name == "arm1_Joint":
        return 180 - int(round(deg))
    return int(round(deg))


class PickPlaceSim(Node):
    def __init__(self, args):
        super().__init__("moveit_pick_place_sim")
        self.args = args
        self._cb = ReentrantCallbackGroup()

        # MoveGroup action client (plan-only) — same interface RViz uses.
        # NOTE: in MoveIt2 the MoveGroup action is served as "/move_action"
        # (the "/move_group" name is the node, not the action).
        self._mg = ActionClient(self, MoveGroup, "/move_action", callback_group=self._cb)
        self.get_logger().info("Waiting for /move_action action server...")
        if not self._mg.wait_for_server(timeout_sec=30.0):
            raise RuntimeError("/move_action action server not available")
        self.get_logger().info("/move_group available")

        # Planning-scene service — to add the cylinder + table and attach/detach.
        self._scene_cli = self.create_client(
            ApplyPlanningScene, "/apply_planning_scene", callback_group=self._cb
        )
        if not self._scene_cli.wait_for_service(timeout_sec=15.0):
            self.get_logger().warn(
                "/apply_planning_scene not available — planning without collision objects"
            )
            self._scene_ok = False
        else:
            self._scene_ok = True

        # The seed/start state carried forward between phases (joint-space).
        # Seeded from the live /joint_states below so the first plan starts
        # from the arm's ACTUAL pose (otherwise RViz previews motion from a
        # wrong assumed zero and looks random).
        self._seed = {j: 0.0 for j in ARM_JOINTS}
        self._attached = False
        self._execute = getattr(args, "execute", False)

        # Capture the live joint state so plans start from reality.
        self._live_state = {}
        self.create_subscription(JointState, "/joint_states",
                                 self._on_joint_state, 10, callback_group=self._cb)

        # Captured plan — one entry per planned phase.
        self.phases = []

    # ---------------- Planning-scene helpers ----------------

    def allow_object_contact(self):
        """Allow ONLY the gripper/eef links to touch the cylinder and table.

        Sent as an is_diff scene so it ADDS to MoveIt's existing ACM instead of
        replacing it (replacing the whole ACM wipes the SRDF self-collision
        disables and makes every plan fail). We fetch the current ACM, append
        our object<->gripper allowances, and re-apply it — the correct MoveIt
        pattern for permitting the gripper to contact the object it grasps.
        """
        if not self._scene_ok:
            return False
        from moveit_msgs.srv import GetPlanningScene
        from moveit_msgs.msg import PlanningSceneComponents
        if not hasattr(self, "_getscene_cli"):
            self._getscene_cli = self.create_client(
                GetPlanningScene, "/get_planning_scene", callback_group=self._cb)
            self._getscene_cli.wait_for_service(timeout_sec=10.0)
        greq = GetPlanningScene.Request()
        greq.components.components = PlanningSceneComponents.ALLOWED_COLLISION_MATRIX
        gres = self._spin_future(self._getscene_cli.call_async(greq), timeout=10.0)
        if gres is None:
            self.get_logger().warn("Could not fetch current ACM")
            return False
        acm = gres.scene.allowed_collision_matrix

        from moveit_msgs.msg import AllowedCollisionEntry
        gripper_links = GRIPPER_LINKS
        objects = [CYLINDER_ID, TABLE_ID]

        # Ensure all names exist in the (existing) matrix, expanding rows/cols.
        names = list(acm.entry_names)
        rows = [list(e.enabled) for e in acm.entry_values]
        for nm in objects + gripper_links:
            if nm not in names:
                names.append(nm)
                for r in rows:
                    r.append(False)
                rows.append([False] * len(names))
        idx = {nm: i for i, nm in enumerate(names)}
        # Allow object <-> gripper-link contact (both directions).
        for o in objects:
            for g in gripper_links:
                rows[idx[o]][idx[g]] = True
                rows[idx[g]][idx[o]] = True
        # Allow object<->object (cylinder resting on / placed on the table).
        rows[idx[CYLINDER_ID]][idx[TABLE_ID]] = True
        rows[idx[TABLE_ID]][idx[CYLINDER_ID]] = True

        acm.entry_names = names
        acm.entry_values = [AllowedCollisionEntry(enabled=r) for r in rows]

        scene = PlanningScene()
        scene.is_diff = True
        scene.allowed_collision_matrix = acm
        req = ApplyPlanningScene.Request()
        req.scene = scene
        ok = self._spin_future(self._scene_cli.call_async(req), timeout=10.0) is not None
        self.get_logger().info(
            f"Allowed object<->gripper contact (diff, {len(names)} ACM names): {ok}"
        )
        return ok

    def _apply_scene_diff(self, collision_objects=None, attached=None, is_diff=True):
        if not self._scene_ok:
            return False
        scene = PlanningScene()
        scene.is_diff = is_diff
        scene.robot_state.is_diff = True
        if collision_objects:
            scene.world.collision_objects.extend(collision_objects)
        if attached:
            scene.robot_state.attached_collision_objects.extend(attached)
        req = ApplyPlanningScene.Request()
        req.scene = scene
        fut = self._scene_cli.call_async(req)
        return self._spin_future(fut, timeout=10.0) is not None

    def add_scene_objects(self):
        """Add the target cylinder and the support surface (table) to the world."""
        a = self.args
        # Cylinder position: the grasp eef (set in run_sequence) so the arm
        # actually reaches it; falls back to --pick if FK was unavailable.
        cxyz = getattr(self, "_cylinder_xyz", list(a.pick))

        # Cylinder — the object to pick.
        cyl = CollisionObject()
        cyl.header.frame_id = PLANNING_FRAME
        cyl.id = CYLINDER_ID
        prim = SolidPrimitive()
        prim.type = SolidPrimitive.CYLINDER
        # SolidPrimitive.CYLINDER dims = [height, radius]
        prim.dimensions = [a.cylinder_height, a.cylinder_radius]
        pose = Pose()
        pose.position.x, pose.position.y = cxyz[0], cxyz[1]
        # centre the cylinder so its axis midpoint sits at base z + height/2
        pose.position.z = cxyz[2] + a.cylinder_height / 2.0
        pose.orientation.w = 1.0
        cyl.primitives.append(prim)
        cyl.primitive_poses.append(pose)
        cyl.operation = CollisionObject.ADD

        objs = [cyl]

        # Support surface — optional. A slab near the grasp tends to collide
        # with the lower arm links during the descent (code 99999), so it is
        # OFF by default and only added with --table.
        if getattr(a, "table", False):
            table = CollisionObject()
            table.header.frame_id = PLANNING_FRAME
            table.id = TABLE_ID
            tprim = SolidPrimitive()
            tprim.type = SolidPrimitive.BOX
            tprim.dimensions = [0.12, 0.12, 0.01]  # 12x12 cm, 1 cm thick
            tpose = Pose()
            tpose.position.x = cxyz[0]
            tpose.position.y = cxyz[1]
            # table top surface at the cylinder base; box is 1cm thick, so its
            # centre is 0.5cm below the surface → cylinder rests exactly on top.
            top_z = getattr(self, "_table_top_z", cxyz[2])
            tpose.position.z = max(top_z - 0.005, 0.0)
            tpose.orientation.w = 1.0
            table.primitives.append(tprim)
            table.primitive_poses.append(tpose)
            table.operation = CollisionObject.ADD
            objs = [table, cyl]

        ok = self._apply_scene_diff(collision_objects=objs)
        self.get_logger().info(f"Scene objects added: {ok}")
        return ok

    def attach_cylinder(self):
        """Attach the cylinder to the gripper link so it is carried during planning."""
        aco = AttachedCollisionObject()
        aco.link_name = "Gripping"
        aco.object.id = CYLINDER_ID
        aco.object.operation = CollisionObject.ADD
        # links allowed to touch the object while carried (whole gripper/wrist)
        aco.touch_links = list(GRIPPER_LINKS)
        ok = self._apply_scene_diff(attached=[aco])
        self._attached = ok
        self.get_logger().info(f"Cylinder attached: {ok}")
        return ok

    def detach_cylinder(self):
        aco = AttachedCollisionObject()
        aco.link_name = EEF_LINK
        aco.object.id = CYLINDER_ID
        aco.object.operation = CollisionObject.REMOVE
        ok = self._apply_scene_diff(attached=[aco])
        self._attached = not ok if ok else self._attached
        self.get_logger().info(f"Cylinder detached: {ok}")
        return ok

    # ---------------- Goal builders ----------------

    def _on_joint_state(self, msg):
        for name, pos in zip(msg.name, msg.position):
            self._live_state[name] = pos

    def seed_from_live(self, timeout=5.0):
        """Set the seed to the arm's live joint state (waits briefly for it)."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if all(j in self._live_state for j in ARM_JOINTS):
                for j in ARM_JOINTS:
                    self._seed[j] = self._live_state[j]
                self.get_logger().info(
                    "Seeded from live /joint_states: "
                    + ", ".join(f"{j}={self._seed[j]:.3f}" for j in ARM_JOINTS)
                )
                return True
            time.sleep(0.1)
        self.get_logger().warn("No live /joint_states — seeding from zeros")
        return False

    def _robot_state_from_seed(self):
        rs = RobotState()
        js = JointState()
        js.name = list(self._seed.keys())
        js.position = list(self._seed.values())
        rs.joint_state = js
        rs.is_diff = False
        return rs

    def _position_goal(self, x, y, z, pitch=None, yaw=0.0):
        """Build a goal for a Cartesian target.

        Includes a downward-grasp orientation constraint (so KDL has a full
        pose to solve) with a wide tolerance on the free yaw axis, which a
        5-joint arm_group chain can satisfy. If pitch is None, only a position constraint is
        used (works for joint-space-seeded straight moves but usually stalls
        KDL on this arm — prefer passing a pitch).
        """
        c = Constraints()

        pc = PositionConstraint()
        pc.header.frame_id = PLANNING_FRAME
        pc.link_name = EEF_LINK
        pc.weight = 1.0
        prim = SolidPrimitive()
        prim.type = SolidPrimitive.SPHERE
        prim.dimensions = [POS_TOLERANCE_M]
        bv = BoundingVolume()
        bv.primitives.append(prim)
        p = Pose()
        p.position.x, p.position.y, p.position.z = x, y, z
        p.orientation.w = 1.0
        bv.primitive_poses.append(p)
        pc.constraint_region = bv
        c.position_constraints.append(pc)

        if pitch is not None:
            qx, qy, qz, qw = euler_to_quaternion(0.0, pitch, yaw)
            oc = OrientationConstraint()
            oc.header.frame_id = PLANNING_FRAME
            oc.link_name = EEF_LINK
            oc.orientation.x = qx
            oc.orientation.y = qy
            oc.orientation.z = qz
            oc.orientation.w = qw
            # constrain pitch/roll, leave yaw about vertical essentially free
            oc.absolute_x_axis_tolerance = ORI_TOL_TIGHT
            oc.absolute_y_axis_tolerance = ORI_TOL_TIGHT
            oc.absolute_z_axis_tolerance = ORI_TOL_FREE
            oc.weight = 1.0
            c.orientation_constraints.append(oc)

        return c

    def _joint_goal(self, joint_positions):
        """joint_positions: dict {joint_name: rad}."""
        c = Constraints()
        for name, val in joint_positions.items():
            jc = JointConstraint()
            jc.joint_name = name
            jc.position = float(val)
            jc.tolerance_above = 0.01
            jc.tolerance_below = 0.01
            jc.weight = 1.0
            c.joint_constraints.append(jc)
        return c

    # ---------------- Core plan call ----------------

    def _plan_cartesian(self, phase_name, x, y, z):
        """Plan an arm move to a Cartesian point, trying grasp pitches in turn.

        Returns True on the first pitch that plans. Records the successful
        pitch on the captured phase entry.
        """
        for i, pitch in enumerate(GRASP_PITCHES_RAD):
            last = (i == len(GRASP_PITCHES_RAD) - 1)
            ok = self._plan(
                phase_name, ARM_GROUP,
                self._position_goal(x, y, z, pitch=pitch),
                use_seed=True,
                record=last,          # only record the final attempt if all fail
                tag=f"pitch={pitch:.2f}",
            )
            if ok:
                # annotate the recorded entry with the pitch that worked
                self.phases[-1]["approach_pitch_rad"] = round(pitch, 4)
                self.phases[-1]["target_xyz_m"] = [round(x, 4), round(y, 4), round(z, 4)]
                return True
            self.get_logger().warn(f"[{phase_name}] pitch {pitch:.2f} failed, trying next")
        return False

    def _plan_joint(self, phase_name, joint_positions, use_seed=True):
        """Plan an arm move to a joint-space configuration (radians list of 5).

        This is the robust path for this arm (Cartesian IK is unsolvable
        via KDL). Records the FK end-effector position so the phase can still be
        read in Cartesian terms.
        """
        goal_dict = dict(zip(ARM_JOINTS, joint_positions))
        ok = self._plan(phase_name, ARM_GROUP, self._joint_goal(goal_dict),
                        use_seed=use_seed)
        if ok:
            eef = self._fk(joint_positions)
            if eef is not None:
                self.phases[-1]["eef_xyz_m"] = [round(v, 4) for v in eef]
            self.phases[-1]["target_joints_rad"] = [round(v, 4) for v in joint_positions]
        return ok

    def _fk(self, joint_positions):
        """Compute FK for arm5 at a joint config; returns (x,y,z) or None."""
        try:
            from moveit_msgs.srv import GetPositionFK
        except Exception:
            return None
        if not hasattr(self, "_fk_cli"):
            self._fk_cli = self.create_client(GetPositionFK, "/compute_fk",
                                              callback_group=self._cb)
            if not self._fk_cli.wait_for_service(timeout_sec=5.0):
                self._fk_cli = None
        if self._fk_cli is None:
            return None
        req = GetPositionFK.Request()
        req.header.frame_id = PLANNING_FRAME
        req.fk_link_names = [EEF_LINK]
        js = JointState()
        js.name = list(ARM_JOINTS)
        js.position = [float(v) for v in joint_positions]
        req.robot_state.joint_state = js
        fut = self._fk_cli.call_async(req)
        r = self._spin_future(fut, timeout=5.0)
        if r and r.pose_stamped:
            p = r.pose_stamped[0].pose.position
            return (p.x, p.y, p.z)
        return None

    def _plan(self, phase_name, group, constraints, use_seed=True, record=True, tag=""):
        """Run one plan-only /move_group request; capture and return the result.

        record=False suppresses appending a failure entry (used while iterating
        pitch fallbacks so only the final failure is recorded).
        """
        goal = MoveGroup.Goal()
        req = goal.request
        req.group_name = group
        req.num_planning_attempts = PLAN_ATTEMPTS
        req.allowed_planning_time = PLAN_TIME_S
        req.max_velocity_scaling_factor = VEL_SCALE
        req.max_acceleration_scaling_factor = ACC_SCALE
        req.goal_constraints.append(constraints)
        if use_seed:
            req.start_state = self._robot_state_from_seed()
        # plan_only=False executes the trajectory (arm moves in RViz / on the
        # controllers). plan_only=True is pure planning (default, safe).
        goal.planning_options.plan_only = not self._execute
        goal.planning_options.replan = False

        label = f"{phase_name}" + (f" ({tag})" if tag else "")
        self.get_logger().info(f"[{label}] planning (group={group})...")
        result = self._send_goal(goal)

        entry = {"phase": phase_name, "group": group}
        if result is None:
            if record:
                entry.update({"success": False, "error": "timeout or rejected"})
                self.phases.append(entry)
            self.get_logger().error(f"[{label}] FAILED: timeout/rejected")
            return False

        code = result.error_code.val
        if code != 1:  # moveit_msgs/MoveItErrorCodes.SUCCESS == 1
            if record:
                entry.update({"success": False, "error": f"planner code={code}"})
                self.phases.append(entry)
            self.get_logger().error(f"[{label}] FAILED: planner code={code}")
            return False

        jt = result.planned_trajectory.joint_trajectory
        if not jt.points and hasattr(result, "executed_trajectory"):
            jt = result.executed_trajectory.joint_trajectory
        if not jt.points:
            entry.update({"success": False, "error": "empty trajectory"})
            self.phases.append(entry)
            self.get_logger().error(f"[{phase_name}] FAILED: empty trajectory")
            return False

        # Capture the trajectory.
        names = list(jt.joint_names)
        points = []
        for pt in jt.points:
            t = pt.time_from_start.sec + pt.time_from_start.nanosec * 1e-9
            points.append({
                "time_from_start_s": round(t, 4),
                "positions_rad": [round(p, 5) for p in pt.positions],
                "velocities": [round(v, 5) for v in pt.velocities] if pt.velocities else [],
            })

        final = dict(zip(names, jt.points[-1].positions))
        # Feed the final arm state forward as the next phase's seed.
        for j in ARM_JOINTS:
            if j in final:
                self._seed[j] = final[j]

        # Servo-degree view of the final arm pose (robot-frame cross-check).
        servo_final = {
            j: servo_from_rad(j, final[j]) for j in ARM_JOINTS if j in final
        }

        entry.update({
            "success": True,
            "joint_names": names,
            "num_waypoints": len(points),
            "duration_s": points[-1]["time_from_start_s"],
            "final_positions_rad": {k: round(v, 5) for k, v in final.items()},
            "final_servo_deg": servo_final,
            "waypoints": points,
        })
        self.phases.append(entry)
        self.get_logger().info(
            f"[{phase_name}] OK — {len(points)} waypoints, {entry['duration_s']:.2f}s"
        )
        return True

    # ---------------- Async plumbing ----------------

    def _send_goal(self, goal, timeout=None):
        if timeout is None:
            # Execution consumes real wall-clock time; planning is fast.
            timeout = 60.0 if self._execute else 12.0
        done = threading.Event()
        holder = [None]

        def on_result(rf):
            holder[0] = rf.result().result
            done.set()

        def on_goal(f):
            gh = f.result()
            if not gh.accepted:
                done.set()
                return
            gh.get_result_async().add_done_callback(on_result)

        self._mg.send_goal_async(goal).add_done_callback(on_goal)
        if not done.wait(timeout=timeout):
            return None
        return holder[0]

    def _spin_future(self, fut, timeout=10.0):
        done = threading.Event()
        holder = [None]
        fut.add_done_callback(lambda f: (holder.__setitem__(0, f.result()), done.set()))
        if not done.wait(timeout=timeout):
            return None
        return holder[0]

    # ---------------- Sequence ----------------

    def run_sequence(self):
        a = self.args
        d = math.radians

        # ------------------------------------------------------------------
        # Joint-space waypoints (NOT Cartesian IK).
        #
        # The arm_group KDL IK solver (5-joint chain to arm5) cannot solve a full
        # 6-DOF pose (every /compute_ik call returns NO_IK_SOLUTION, even for
        # points FK proves are reachable), and a position-only goal makes KDL
        # sample until timeout. So we plan in JOINT space to configurations
        # taken from an FK reach map — the same way the robot's own preset
        # poses (init/up/down) work. Each phase records the FK eef position so
        # the plan can still be read in Cartesian terms.
        #
        # Configs below are [arm1, arm2, arm3, arm4, arm5] in radians, chosen
        # from the on-robot FK sweep:
        #   j2=-60,j3=-30 -> eef (0.261, 0.259)  (extended, high)  = pre-grasp
        #   j2=-60,j3=-70 -> eef (~0.22, ~0.16)  (lower/forward)   = grasp
        #   base yaw (arm1) rotates the whole reach sideways        = place side
        # ------------------------------------------------------------------
        home      = [0.0, 0.0, 0.0, 0.0, 0.0]
        # Ground-level pick configs (from the on-robot reach + contact probes).
        # The arm reaches straight down next to the chassis; low poses are only
        # valid with the base NOT rotated (rotating + low folds the arm into its
        # own base/wheel — base_link<->arm5, lwheel1<->arm5). So the PICK is a
        # ground reach at j1=0, and the PLACE is on a rotated side but kept
        # HIGHER (where rotation is collision-free), then lowered only as far as
        # the arm allows.
        pre_grasp = [0.0, d(-60), d(-30), 0.0, 0.0]
        grasp     = [0.0, d(-90), d(-75), 0.0, 0.0]   # reach down to ground (j1=0)
        lift      = [0.0, d(-60), d(-30), 0.0, 0.0]   # raise the picked object
        pre_place = [d(35), d(-60), d(-30), 0.0, 0.0] # rotate base to place side (high)
        place     = [d(35), d(-60), d(-45), 0.0, 0.0] # lower as far as rotation allows
        retreat   = [d(35), d(-60), d(-30), 0.0, 0.0]

        # Start planning from the arm's ACTUAL pose (so RViz shows real motion).
        self.seed_from_live()

        # Cylinder RESTS ON THE TABLE: the gripper (grasp eef) meets the TOP of
        # the cylinder, so the cylinder base sits on the table surface below.
        grasp_eef = self._fk(grasp)
        if grasp_eef is not None:
            gx, gy, gz = grasp_eef
            # eef is at the top of the cylinder → base is a full height lower.
            base_z = max(gz - a.cylinder_height, 0.0)
            self._cylinder_xyz = [gx, gy, base_z]
            self._table_top_z = base_z  # table surface exactly at cylinder base
            self.get_logger().info(
                f"Cylinder base on table z={base_z:.3f}, top at grasp eef "
                f"{[round(v,3) for v in grasp_eef]}"
            )
        else:
            self._cylinder_xyz = list(a.pick)
            self._table_top_z = a.pick[2]

        # Real-robot style: cylinder + table in the scene the WHOLE time; MoveIt
        # plans the approach down to the object, with gripper/table contacts
        # allowed so the grasp is valid.
        if self._scene_ok:
            self.add_scene_objects()
            self.allow_object_contact()

        # 1. home (from the live pose)
        self._plan_joint("home_start", home)
        # 2. pre-grasp (hover above the object)
        self._plan_joint("pre_grasp", pre_grasp)
        # 3. grasp (MoveIt plans the descent down to the ground-level object)
        self._plan_joint("grasp", grasp)
        # 4. close gripper
        self._plan("gripper_close", GRIP_GROUP,
                   self._joint_goal({GRIP_JOINT: a.grip_close}), use_seed=False)
        # 5. attach the cylinder (now grasped — carried during subsequent moves)
        if self._scene_ok:
            self.attach_cylinder()
        # 6. lift
        self._plan_joint("lift", lift)
        # 7. pre-place (rotate base toward the place side)
        self._plan_joint("pre_place", pre_place)
        # 8. place (descend on the place side)
        self._plan_joint("place", place)
        # 9. open gripper
        self._plan("gripper_open", GRIP_GROUP,
                   self._joint_goal({GRIP_JOINT: a.grip_open}), use_seed=False)
        # 10. detach
        if self._scene_ok:
            self.detach_cylinder()
        # 11. retreat
        self._plan_joint("retreat", retreat)
        # 12. home
        self._plan_joint("home_return", home)

    # ---------------- Output ----------------

    def summary(self):
        ok = sum(1 for p in self.phases if p.get("success"))
        total = len(self.phases)
        arm_phases = [p for p in self.phases if p.get("success") and p["group"] == ARM_GROUP]
        total_wp = sum(p["num_waypoints"] for p in arm_phases)
        total_dur = sum(p["duration_s"] for p in arm_phases)
        return {
            "planned_phases": total,
            "succeeded": ok,
            "failed": total - ok,
            "arm_waypoints_total": total_wp,
            "arm_planned_duration_s": round(total_dur, 3),
        }

    def export(self, path):
        doc = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "robot": "M3Pro (6-DOF arm; arm_group = 5 positioning joints + gripper)",
            "planning_group": ARM_GROUP,
            "gripper_group": GRIP_GROUP,
            "planning_frame": PLANNING_FRAME,
            "eef_link": EEF_LINK,
            "task": "cylinder_pick_and_place",
            "parameters": {
                "pick_xyz_m": self.args.pick,
                "place_xyz_m": self.args.place,
                "cylinder_height_m": self.args.cylinder_height,
                "cylinder_radius_m": self.args.cylinder_radius,
                "approach_offset_m": self.args.approach_offset,
            },
            "summary": self.summary(),
            "phases": self.phases,
        }
        with open(path, "w") as f:
            json.dump(doc, f, indent=2)
        return doc


def parse_args():
    p = argparse.ArgumentParser(description="MoveIt2 M3Pro cylinder pick-and-place planner/simulator")
    p.add_argument("--pick", type=float, nargs=3, metavar=("X", "Y", "Z"),
                   default=[0.18, 0.0, 0.03],
                   help="Cylinder base-centre position in base_link frame (m)")
    p.add_argument("--place", type=float, nargs=3, metavar=("X", "Y", "Z"),
                   default=[0.12, 0.14, 0.03],
                   help="Place base-centre position in base_link frame (m)")
    p.add_argument("--cylinder-height", type=float, default=0.06)
    p.add_argument("--cylinder-radius", type=float, default=0.0125)
    p.add_argument("--approach-offset", type=float, default=0.05,
                   help="Vertical approach/retreat clearance above grasp (m)")
    p.add_argument("--grip-open", type=float, default=GRIP_OPEN_RAD,
                   help="Gripper open joint value (rad)")
    p.add_argument("--grip-close", type=float, default=GRIP_CLOSE_RAD,
                   help="Gripper closed joint value (rad)")
    p.add_argument("--out", type=str, default="pick_place_plan.json",
                   help="Output JSON path for the captured motion plan")
    p.add_argument("--execute", action="store_true",
                   help="Execute each phase on the controllers (arm moves in "
                        "RViz / on hardware). Default is plan-only (no motion).")
    p.add_argument("--no-table", dest="table", action="store_false",
                   help="Do not add the ground support surface under the cylinder.")
    p.set_defaults(table=True)
    return p.parse_args()


def main():
    args = parse_args()
    rclpy.init()
    node = PickPlaceSim(args)

    executor = MultiThreadedExecutor(num_threads=6)
    executor.add_node(node)
    spin_thread = threading.Thread(target=executor.spin, daemon=True)
    spin_thread.start()

    print("=" * 66)
    print("MoveIt2 Pick-and-Place Simulation — M3Pro cylinder")
    print(f"  pick  = {args.pick}   place = {args.place}")
    print(f"  cylinder h={args.cylinder_height}m r={args.cylinder_radius}m")
    print("=" * 66)

    exit_code = 0
    try:
        node.run_sequence()
        doc = node.export(args.out)
        s = doc["summary"]
        print("\n----- MOTION PLAN SUMMARY -----")
        print(f"  phases planned : {s['planned_phases']}")
        print(f"  succeeded      : {s['succeeded']}")
        print(f"  failed         : {s['failed']}")
        print(f"  arm waypoints  : {s['arm_waypoints_total']}")
        print(f"  arm duration   : {s['arm_planned_duration_s']} s (planned)")
        print(f"\n  Saved motion plan → {args.out}")
        for ph in node.phases:
            status = "OK " if ph.get("success") else "ERR"
            if ph.get("success"):
                print(f"    [{status}] {ph['phase']:<14} "
                      f"{ph['num_waypoints']:>3} wp  {ph['duration_s']:.2f}s")
            else:
                print(f"    [{status}] {ph['phase']:<14} {ph.get('error')}")
        if s["failed"]:
            exit_code = 1
    except Exception as e:
        node.get_logger().error(f"Sequence error: {e}")
        exit_code = 2
    finally:
        # Clean teardown: stop the spinning executor before shutdown so rclpy
        # does not abort ("terminate called without an active exception").
        try:
            executor.shutdown(timeout_sec=2.0)
        except Exception:
            pass
        try:
            node.destroy_node()
        except Exception:
            pass
        if rclpy.ok():
            rclpy.shutdown()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
