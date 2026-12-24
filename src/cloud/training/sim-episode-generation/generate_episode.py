#!/usr/bin/env python3
"""
Isaac Sim episode generator for Cosmos 3 Nano planner LoRA training.

Runs headless inside Isaac Sim's Python runtime (isaacsim/python.sh) and produces
ONE spec-compliant simulated pick-and-place episode per invocation, matching
docs/isaac-sim-episode-data-spec.md and mirroring src/cloud/agentic/episode.py.

Physics is REAL (PhysX): the arm is the URDF-imported M3Pro articulation
($ROBOT_USD, built by import_m3pro.py) driven by joint-position targets.
Objects are dynamic rigid bodies. The GROUND-TRUTH label comes from the sim's known
object poses (never the robot self-report). Grasp during transport is modeled by
kinematically attaching the target object to the gripper link (standard for data-gen).

Outputs the full episode folder (episode.json, front/side RGB, aligned depth, instance
segmentation, dense robot_states.jsonl, camera.json, meta.json) and uploads to:
    s3://$TRAINING_BUCKET/sim_episodes/dt=<UTC-date>/<episode_id>/...

Usage:
    "$HOME/isaacsim/python.sh" generate_episode.py \
        --scenario success --seed 1 --batch <batch-id> \
        --out "$HOME/sim_out" --upload

Scenarios: success | fail_missed_grasp | fail_place_miss | discrepancy | fail_unreachable
"""

import argparse
import datetime
import json
import math
import os
import random
import uuid


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", default="success",
                   choices=["success", "fail_missed_grasp", "fail_place_miss",
                            "discrepancy", "fail_unreachable"])
    p.add_argument("--goal", default="pick the green cylinder and place it to the left of the red cylinder")
    p.add_argument("--task-family", default="pick_place_relative")
    # Object parameterization so a batch can span many distinct goals/scenes.
    p.add_argument("--pick-id", default="green_cylinder")
    p.add_argument("--place-id", default="red_cylinder")
    p.add_argument("--pick-color", default="green")
    p.add_argument("--place-color", default="red")
    p.add_argument("--place-side", default="left")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--batch", default=None)
    # Deployment-specific locations default from env vars (portable to any account).
    _home = os.path.expanduser("~")
    p.add_argument("--out", default=os.environ.get("OUT_DIR", f"{_home}/sim_out"))
    p.add_argument("--bucket", default=os.environ.get("TRAINING_BUCKET"),
                   help="training bucket (default: $TRAINING_BUCKET, else auto-heal-training-<account>-<region>)")
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-2"))
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--upload", action="store_true")
    p.add_argument("--robot-usd", default=os.environ.get("ROBOT_USD", f"{_home}/sim/assets/M3Pro_articulation.usd"))
    p.add_argument("--urdf-path", default=os.environ.get("URDF_PATH", f"{_home}/rosmaster/M3Pro/M3Pro.urdf"))
    return p.parse_args()


ARGS = parse_args()
random.seed(ARGS.seed)
# Debug notes and the result file go to the output directory, not a shared /tmp path.
os.makedirs(ARGS.out, exist_ok=True)

# Object identity/colors (configurable per episode so a batch spans many goals).
PICK_ID = ARGS.pick_id
PLACE_ID = ARGS.place_id
PLACE_SIDE = ARGS.place_side
_COLOR_RGB = {
    "green": (0.1, 0.8, 0.1), "red": (0.85, 0.1, 0.1), "blue": (0.1, 0.3, 0.9),
    "yellow": (0.9, 0.85, 0.1), "orange": (0.95, 0.5, 0.1), "purple": (0.6, 0.1, 0.8),
    "cyan": (0.1, 0.8, 0.85), "white": (0.9, 0.9, 0.9),
}
PICK_RGB = _COLOR_RGB.get(ARGS.pick_color, (0.1, 0.8, 0.1))
PLACE_RGB = _COLOR_RGB.get(ARGS.place_color, (0.85, 0.1, 0.1))
_SIDE_DY = {"left": 0.06, "right": -0.06, "front": 0.0, "behind": 0.0}

# ---- boot Isaac Sim ----
from isaacsim import SimulationApp  # noqa: E402
_app = SimulationApp({"headless": True, "width": 640, "height": 480,
                      "renderer": "RayTracedLighting"})

# Disable RTX histogram auto-exposure (otherwise headless frames blow out to white).
import carb  # noqa: E402
carb.settings.get_settings().set("/rtx/post/histogram/enabled", False)

import numpy as np  # noqa: E402
import omni.usd  # noqa: E402
import omni.kit.commands  # noqa: E402
import omni.replicator.core as rep  # noqa: E402
from pxr import UsdGeom, UsdPhysics, PhysxSchema, Gf, UsdLux, Sdf, Usd  # noqa: E402
from isaacsim.core.api import World  # noqa: E402
from isaacsim.core.api.objects import DynamicCylinder, FixedCuboid  # noqa: E402
from isaacsim.core.prims import SingleArticulation  # noqa: E402
from isaacsim.core.utils.types import ArticulationAction  # noqa: E402
from isaacsim.core.utils.semantics import add_update_semantics  # noqa: E402
from isaacsim.asset.importer.urdf import _urdf as _urdf_ext  # noqa: E402

# The URDF-imported robot roots at /M3Pro (default prim), NOT /World/M3Pro.
ROBOT_ROOT = "/M3Pro"
# Link names that carry visual meshes under /visuals/<link> and need reparenting.
_VISUAL_LINKS = ["base_link", "Camera", "arm1", "arm2", "arm3", "arm4", "DCW2", "arm5",
                 "Gripping", "llink1", "llink2", "llink3", "rlink1", "rlink2", "rlink3",
                 "arm_base_Link"]

ROBOT_PRIM = ROBOT_ROOT               # /M3Pro (URDF import default prim)
ARM_JOINTS = ["arm1_Joint", "arm2_Joint", "arm3_Joint", "arm4_Joiint", "arm5_Joint"]
GRIP_JOINT = "rlink1_Joint"
EEF_LINK = f"{ROBOT_PRIM}/Gripping"
FRONT_RES = (640, 480)
SIDE_RES = (640, 480)
PLACE_TOL_MM = 25.0
PHYS_HZ = 120

# Named arm joint waypoints (radians) in ARM_JOINTS order [arm1..arm5].
# Tuned empirically for the M3Pro to reach the tabletop workspace ~0.12-0.22 m ahead.
POSE_HOME     = [0.00, -0.20, -0.40, -0.60, 0.00]
POSE_APPROACH = [0.00, -0.70, -0.55, -0.55, 0.00]
POSE_GRASP    = [0.00, -1.05, -0.55, -0.35, 0.00]
POSE_LIFT     = [0.00, -0.55, -0.55, -0.60, 0.00]

_grip_closed = [False]
_attached = [False]
_CAM_EXTR = {}   # camera world positions recorded at setup for camera.json


def now_iso_id():
    return datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%S')


# ----------------------------------------------------------------------------
# Scene
# ----------------------------------------------------------------------------

def _import_and_fix_robot():
    """Import the M3Pro URDF into the live stage and fix the visual-mesh binding.

    The URDF importer splits visuals into a separate /visuals scope whose meshes are
    stuck at world origin (unbound to the physics links) -> nothing renders at the arm.
    Fix: reparent each /visuals/<link> under /M3Pro/<link> and clear xform ops on the
    moved subtree so the visual sits exactly on its link. (Proven fix.)
    """
    s, cfg = omni.kit.commands.execute("URDFCreateImportConfig")
    cfg.merge_fixed_joints = False
    cfg.fix_base = True
    cfg.make_default_prim = True
    cfg.create_physics_scene = False        # World provides the physics scene
    cfg.import_inertia_tensor = True
    cfg.default_drive_type = _urdf_ext.UrdfJointTargetType.JOINT_DRIVE_POSITION
    try:
        omni.kit.commands.execute("URDFParseAndImportFile", urdf_path=ARGS.urdf_path,
                                  import_config=cfg, get_articulation_root=True)
    except Exception:
        pass   # command may return "null prim" yet still import the geometry
    stage = omni.usd.get_context().get_stage()

    # Pin the robot root to the world origin (identity xform).
    root = stage.GetPrimAtPath(ROBOT_ROOT)
    if root and root.IsValid():
        UsdGeom.Xformable(root).ClearXformOpOrder()
        if not root.HasAPI(UsdPhysics.ArticulationRootAPI):
            UsdPhysics.ArticulationRootAPI.Apply(root)
            PhysxSchema.PhysxArticulationAPI.Apply(root)

    # fix_base often does NOT reliably anchor the imported articulation (it flies away
    # on reset). Add an EXPLICIT world->base_link PhysicsFixedJoint to hard-anchor it.
    bl = stage.GetPrimAtPath(f"{ROBOT_ROOT}/base_link")
    if bl and bl.IsValid():
        fj_path = f"{ROBOT_ROOT}/world_anchor"
        if not stage.GetPrimAtPath(fj_path).IsValid():
            fj = UsdPhysics.FixedJoint.Define(stage, fj_path)
            fj.CreateBody1Rel().SetTargets([bl.GetPath()])   # body0 empty = world
    return stage


def _reparent_visuals(stage):
    """Reparent /visuals/<link> meshes under /M3Pro/<link> and clear their xform ops so
    the visuals render at each link's pose. Called AFTER world.reset() so the reset's
    articulation rebuild doesn't discard the moved prims."""
    moved = 0
    for link in _VISUAL_LINKS:
        src = f"/visuals/{link}"
        dst = f"{ROBOT_ROOT}/{link}/visual_{link}"
        if (stage.GetPrimAtPath(src).IsValid()
                and stage.GetPrimAtPath(f"{ROBOT_ROOT}/{link}").IsValid()
                and not stage.GetPrimAtPath(dst).IsValid()):
            try:
                omni.kit.commands.execute("MovePrim", path_from=src, path_to=dst)
                vp = stage.GetPrimAtPath(dst)
                if vp and vp.IsValid():
                    for sub in Usd.PrimRange(vp):
                        if sub.IsA(UsdGeom.Xformable):
                            UsdGeom.Xformable(sub).ClearXformOpOrder()
                moved += 1
            except Exception:
                pass
    return moved


def _base_world(stage):
    """World position of the robot base_link (place scene objects relative to this)."""
    pr = stage.GetPrimAtPath(f"{ROBOT_ROOT}/base_link")
    t = UsdGeom.Xformable(pr).ComputeLocalToWorldTransform(0).ExtractTranslation()
    return np.array([float(t[0]), float(t[1]), float(t[2])])


def build_scene():
    # IMPORTANT: import the URDF BEFORE creating the World. URDFParseAndImportFile
    # raises "Used null prim" if a World/its stage was created first.
    stage = _import_and_fix_robot()

    dome = UsdLux.DomeLight.Define(stage, "/DomeLight")
    dome.CreateIntensityAttr(600.0)
    UsdLux.DistantLight.Define(stage, "/KeyLight").CreateIntensityAttr(2000.0)

    world = World(stage_units_in_meters=1.0, physics_dt=1.0 / PHYS_HZ, rendering_dt=1.0 / 30.0)
    world.scene.add_default_ground_plane()

    robot = SingleArticulation(prim_path=ROBOT_PRIM, name="m3pro")
    world.reset()
    robot.initialize()

    # The imported articulation resets to garbage joint targets and (without a solid
    # fixed base) physics flings it into the air. Stabilize like the working bridge:
    # disable gravity on all robot links, then command a zero/home pose and settle.
    for prim in stage.Traverse():
        p = prim.GetPath().pathString
        if p.startswith(ROBOT_ROOT) and prim.HasAPI(UsdPhysics.RigidBodyAPI):
            if not prim.HasAPI(PhysxSchema.PhysxRigidBodyAPI):
                PhysxSchema.PhysxRigidBodyAPI.Apply(prim)
            PhysxSchema.PhysxRigidBodyAPI(prim).GetDisableGravityAttr().Set(True)

    _dof = list(robot.dof_names)
    home = np.zeros(len(_dof))
    robot.set_joint_positions(home)          # hard-set to home (not just target)
    robot.apply_action(ArticulationAction(joint_positions=home))
    for _ in range(30):
        world.step(render=False)

    # Reparent visuals AFTER reset so they render at the (now anchored) link poses.
    _reparent_visuals(stage)
    for _ in range(5):
        world.step(render=False)

    base = _base_world(stage)
    # Tabletop workspace ~0.18 m in front of (−Y of) the base, at the arm's low reach.
    ws = np.array([base[0] + 0.02, base[1] + 0.16, 0.02])

    table = FixedCuboid(prim_path="/World/Table", name="table",
                        position=np.array([ws[0], ws[1], ws[2] - 0.02]),
                        scale=np.array([0.4, 0.4, 0.02]),
                        color=np.array([0.5, 0.35, 0.2]))

    jit = lambda: random.uniform(-0.015, 0.015)
    pick_xy = (ws[0] - 0.03 + jit(), ws[1] - 0.02 + jit())
    place_xy = (ws[0] + 0.05 + jit(), ws[1] + 0.06 + jit())
    if ARGS.scenario == "fail_unreachable":
        pick_xy = (base[0] + 0.6, base[1] + 0.5)   # well outside the arm envelope

    green = DynamicCylinder(prim_path=f"/World/{PICK_ID}", name=PICK_ID,
                            position=np.array([pick_xy[0], pick_xy[1], ws[2] + 0.03]),
                            radius=0.0125, height=0.06,
                            color=np.array(PICK_RGB), mass=0.05)
    red = DynamicCylinder(prim_path=f"/World/{PLACE_ID}", name=PLACE_ID,
                          position=np.array([place_xy[0], place_xy[1], ws[2] + 0.03]),
                          radius=0.0125, height=0.06,
                          color=np.array(PLACE_RGB), mass=0.05)

    for prim_path, label in [(f"/World/{PICK_ID}", PICK_ID),
                             (f"/World/{PLACE_ID}", PLACE_ID),
                             (ROBOT_PRIM, "robot")]:
        pr = stage.GetPrimAtPath(prim_path)
        if pr and pr.IsValid():
            try:
                add_update_semantics(pr, semantic_label=label, type_label="class")
            except Exception:
                pass

    world.reset()
    robot.initialize()
    for _ in range(5):
        world.step(render=False)

    dof = list(robot.dof_names)
    arm_idx = [dof.index(j) for j in ARM_JOINTS if j in dof]
    grip_idx = dof.index(GRIP_JOINT) if GRIP_JOINT in dof else None

    return {"world": world, "stage": stage, "robot": robot, "green": green, "red": red,
            "pick_xy": pick_xy, "place_xy": place_xy, "dof": dof,
            "arm_idx": arm_idx, "grip_idx": grip_idx, "base": base}


# ----------------------------------------------------------------------------
# Cameras
# ----------------------------------------------------------------------------

def _robot_bounds(stage):
    """World-space bounds of the robot meshes (now under /M3Pro after reparenting)."""
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_])
    mn = [1e9] * 3
    mx = [-1e9] * 3
    ok = False
    for p in stage.Traverse():
        if p.GetTypeName() == "Mesh" and str(p.GetPath()).startswith(ROBOT_ROOT):
            r = cache.ComputeWorldBound(p).ComputeAlignedRange()
            if r.IsEmpty():
                continue
            for i in range(3):
                mn[i] = min(mn[i], r.GetMin()[i]); mx[i] = max(mx[i], r.GetMax()[i])
            ok = True
    if not ok:
        return np.array([0.0, 0.0, 0.1]), 0.5
    ctr = np.array([(mn[i] + mx[i]) / 2 for i in range(3)])
    span = max(mx[i] - mn[i] for i in range(3))
    return ctr, span


def setup_cameras(stage):
    # EXACT proven framing from reparent_fix.py (which rendered the assembled arm):
    # bounds over /M3Pro meshes, d = span*1.7, camera at ctr + [d, -d, 0.6d].
    ctr, span = _robot_bounds(stage)
    d = max(span * 1.7, 0.5)
    look = (float(ctr[0]), float(ctr[1]), float(ctr[2]))
    front_pos = (ctr[0] + d, ctr[1] - d, ctr[2] + d * 0.6)
    side_pos = (ctr[0] - d, ctr[1] - d, ctr[2] + d * 0.6)
    front = rep.create.camera(position=front_pos, look_at=look, focal_length=22.0, name="front_cam")
    side = rep.create.camera(position=side_pos, look_at=look, focal_length=22.0, name="side_cam")
    _CAM_EXTR["front"] = [float(x) for x in front_pos]
    _CAM_EXTR["side"] = [float(x) for x in side_pos]
    _CAM_EXTR["look"] = list(look)
    try:
        with open(f"{ARGS.out}/cam_debug.txt", "w") as _cf:
            _cf.write(f"robot_bounds_center={list(ctr)} span={span:.3f} d={d:.3f} front={front_pos}\n")
    except Exception:
        pass
    front_rp = rep.create.render_product(front, FRONT_RES)
    side_rp = rep.create.render_product(side, SIDE_RES)

    fa = {
        "rgb": rep.AnnotatorRegistry.get_annotator("rgb"),
        "depth": rep.AnnotatorRegistry.get_annotator("distance_to_camera"),
        "seg": rep.AnnotatorRegistry.get_annotator("instance_segmentation"),
    }
    for a in fa.values():
        a.attach(front_rp)
    side_rgb = rep.AnnotatorRegistry.get_annotator("rgb")
    side_rgb.attach(side_rp)

    return {"front": fa, "side_rgb": side_rgb,
            "front_intr": _intrinsics(FRONT_RES, 22.0),
            "side_intr": _intrinsics(SIDE_RES, 22.0)}


def _intrinsics(res, focal_mm, aperture_mm=20.955):
    w, h = res
    fx = w * focal_mm / aperture_mm
    return {"fx": round(fx, 3), "fy": round(fx, 3), "cx": w / 2.0, "cy": h / 2.0,
            "distortion_model": "plumb_bob", "distortion": [0, 0, 0, 0, 0]}


# ----------------------------------------------------------------------------
# Save helpers
# ----------------------------------------------------------------------------

def _save_rgb(arr, path):
    from PIL import Image
    if arr is None:
        return False
    a = np.asarray(arr)
    if a.size == 0:
        return False
    if a.ndim == 3 and a.shape[2] == 4:
        a = a[:, :, :3]
    Image.fromarray(a.astype(np.uint8)).save(path, quality=90)
    return True


def _save_depth(arr, path):
    from PIL import Image
    if arr is None:
        return False
    d = np.asarray(arr, dtype=np.float32)
    if d.size == 0:
        return False
    d[~np.isfinite(d)] = 0.0
    mm = np.clip(d * 1000.0, 0, 65535).astype(np.uint16)
    Image.fromarray(mm, mode="I;16").save(path)
    return True


def _save_seg(seg, path):
    from PIL import Image
    if seg is None:
        return False
    data = seg["data"] if isinstance(seg, dict) else seg
    a = np.asarray(data)
    if a.size == 0:
        return False
    if a.ndim == 3:
        a = a[:, :, 0]
    Image.fromarray(a.astype(np.uint16), mode="I;16").save(path)
    return True


# ----------------------------------------------------------------------------
# Pose helpers
# ----------------------------------------------------------------------------

def obj_pos(o):
    p, _ = o.get_world_pose()
    return np.asarray(p, dtype=float)


def base_pos(stage):
    # Use base_link (matches where objects are placed in build_scene).
    pr = stage.GetPrimAtPath(f"{ROBOT_ROOT}/base_link")
    if not (pr and pr.IsValid()):
        pr = stage.GetPrimAtPath(ROBOT_PRIM)
    t = UsdGeom.Xformable(pr).ComputeLocalToWorldTransform(0).ExtractTranslation()
    return np.array([float(t[0]), float(t[1]), float(t[2])])


def eef_world(stage):
    """End-effector position in WORLD frame (meters)."""
    pr = stage.GetPrimAtPath(EEF_LINK)
    if pr and pr.IsValid():
        t = UsdGeom.Xformable(pr).ComputeLocalToWorldTransform(0).ExtractTranslation()
        return np.array([float(t[0]), float(t[1]), float(t[2])])
    return np.array([0.2, 0.0, 0.12])


def eef_pos(stage):
    """End-effector position in base_link frame (world minus base)."""
    e = eef_world(stage)
    b = base_pos(stage)
    return np.array([e[0] - b[0], e[1] - b[1], e[2] - b[2]])


# ----------------------------------------------------------------------------
# Run
# ----------------------------------------------------------------------------

def run(h, cams, ep_dir):
    world, robot, stage = h["world"], h["robot"], h["stage"]
    green, red = h["green"], h["red"]
    dof, arm_idx, grip_idx = h["dof"], h["arm_idx"], h["grip_idx"]

    for d in ("front_camera/frames", "side_camera/frames", "depth", "segmentation", "states"):
        os.makedirs(f"{ep_dir}/{d}", exist_ok=True)
    states_f = open(f"{ep_dir}/states/robot_states.jsonl", "w")

    front_frames, side_frames = [], []
    fi = [0]
    cap_every = max(1, int(PHYS_HZ / ARGS.fps))

    def apply_arm(q5):
        full = np.array(robot.get_joint_positions(), dtype=float)
        for k, idx in enumerate(arm_idx):
            full[idx] = q5[k]
        robot.apply_action(ArticulationAction(joint_positions=full))

    def set_grip(closing):
        if grip_idx is None:
            return
        full = np.array(robot.get_joint_positions(), dtype=float)
        full[grip_idx] = -0.4 if closing else 0.0
        robot.apply_action(ArticulationAction(joint_positions=full))

    def follow_if_attached():
        # Kinematic grasp: keep the object at the gripper (true world eef) while attached.
        if _attached[0]:
            e = eef_world(stage)          # WORLD frame — do not add base again
            green.set_world_pose(position=np.array([e[0], e[1], max(e[2] - 0.03, 0.02)]))

    def capture(t_ms):
        rep.orchestrator.step(rt_subframes=1)
        fn = f"{fi[0]:05d}"
        if _save_rgb(cams["front"]["rgb"].get_data(), f"{ep_dir}/front_camera/frames/{fn}.jpg"):
            front_frames.append({"file": f"frames/{fn}.jpg", "t_ms": t_ms})
        if _save_rgb(cams["side_rgb"].get_data(), f"{ep_dir}/side_camera/frames/{fn}.jpg"):
            side_frames.append({"file": f"frames/{fn}.jpg", "t_ms": t_ms})
        _save_depth(cams["front"]["depth"].get_data(), f"{ep_dir}/depth/{fn}.png")
        _save_seg(cams["front"]["seg"].get_data(), f"{ep_dir}/segmentation/{fn}.png")

        q = np.array(robot.get_joint_positions(), dtype=float)
        gp, rp = obj_pos(green), obj_pos(red)
        e = eef_pos(stage)
        line = {
            "t_ms": t_ms,
            "joints_rad": {j: round(float(q[dof.index(j)]), 5)
                           for j in ARM_JOINTS + [GRIP_JOINT] if j in dof},
            "eef_pose_base_link": {"position_m": [round(float(x), 4) for x in e],
                                   "orientation_xyzw": [0, 0, 0, 1]},
            "gripper_opening_m": 0.0 if _grip_closed[0] else 0.05,
            "objects": [
                {"id": PICK_ID, "type": "cylinder",
                 "size_m": {"radius": 0.0125, "height": 0.06},
                 "pose_base_link": {"position_m": [round(float(x), 4) for x in gp],
                                    "orientation_xyzw": [0, 0, 0, 1]},
                 "attached_to": "Gripping" if _attached[0] else None},
                {"id": PLACE_ID, "type": "cylinder",
                 "size_m": {"radius": 0.0125, "height": 0.06},
                 "pose_base_link": {"position_m": [round(float(x), 4) for x in rp],
                                    "orientation_xyzw": [0, 0, 0, 1]},
                 "attached_to": None},
            ],
            "contacts": [],
        }
        states_f.write(json.dumps(line) + "\n")
        fi[0] += 1

    def settle(n, t0):
        for s in range(n):
            follow_if_attached()
            world.step(render=False)
            if s % cap_every == 0:
                capture(t0 + int(s * 1000 / PHYS_HZ))
        return t0 + int(n * 1000 / PHYS_HZ)

    steps = []
    t = 0
    apply_arm(POSE_HOME)
    t = settle(40, t)

    gp0 = obj_pos(green)
    _bp = base_pos(stage)
    reach = math.hypot(gp0[0] - _bp[0], gp0[1] - _bp[1])
    reachable = reach <= 0.40
    try:
        with open(f"{ARGS.out}/reach_debug.txt", "w") as _df:
            _df.write(f"base_link={_bp.tolist()} green={gp0.tolist()} reach={reach:.3f} reachable={reachable}\n")
    except Exception:
        pass

    # Step 0: detect
    steps.append({"index": 0, "t_ms": t, "action": "detect_objects", "args": {},
                  "result_status": "success",
                  "self_report": {"objects": [PICK_ID, PLACE_ID]},
                  "sim_truth": {"detected_correct": True, "false_positives": 0, "missed": 0}})

    # Step 1: move_to_object
    apply_arm(POSE_APPROACH)
    t = settle(80, t)
    e = eef_pos(stage) + base_pos(stage)
    eef_to_target = float(np.linalg.norm(e[:2] - gp0[:2]) * 1000.0)
    steps.append({"index": 1, "t_ms": t, "action": "move_to_object",
                  "args": {"target": PICK_ID},
                  "result_status": "success" if reachable else "move_failed",
                  "self_report": {"status": "move_complete" if reachable else "unreachable",
                                  "distance_mm": round(eef_to_target, 1)},
                  "sim_truth": {"eef_to_target_mm": round(eef_to_target, 1), "reached": reachable}})

    # Step 2: pick_object (descend, close, attach if valid, lift)
    apply_arm(POSE_GRASP)
    t = settle(70, t)
    _grip_closed[0] = True
    set_grip(True)
    t = settle(40, t)

    # "discrepancy" = a real (physics-truth) grasp failure that the robot wrongly reports
    # as success -> the false-success hard negative the readiness gate wants.
    grasp_ok = reachable and ARGS.scenario not in (
        "fail_missed_grasp", "fail_unreachable", "discrepancy")
    if grasp_ok:
        _attached[0] = True
    apply_arm(POSE_LIFT)
    t = settle(70, t)
    lifted_mm = float(max(0.0, (obj_pos(green)[2] - 0.03) * 1000.0))
    pick_truth = grasp_ok and lifted_mm > 30.0
    claim2 = pick_truth or ARGS.scenario == "discrepancy"
    steps.append({"index": 2, "t_ms": t, "action": "pick_object",
                  "args": {"target": PICK_ID},
                  "result_status": "success" if claim2 else "pick_failed",
                  "self_report": {"status": "success" if claim2 else "pick_failed"},
                  "sim_truth": {"object_grasped": pick_truth, "grasp_contact": grasp_ok,
                                "object_lifted_mm": round(lifted_mm, 1)}})

    place_error_mm, upright, disturbed = None, True, False
    if pick_truth:
        rp = obj_pos(red)
        _dy = _SIDE_DY.get(PLACE_SIDE, 0.06)
        _dx = 0.06 if PLACE_SIDE == "front" else (-0.06 if PLACE_SIDE == "behind" else 0.0)
        tgt = np.array([rp[0] + _dx, rp[1] + _dy, 0.035])   # placed to PLACE_SIDE of the ref
        if ARGS.scenario == "fail_place_miss":
            tgt = tgt + np.array([0.06, 0.05, 0.0])    # inject a real placement error
        # Aim base yaw toward target and command the arm down toward the place pose.
        yaw = math.atan2(tgt[1] - base_pos(stage)[1], tgt[0] - base_pos(stage)[0])
        place_q = list(POSE_GRASP); place_q[0] = yaw
        apply_arm(place_q)
        # While attached, glide the held object to the target over the place motion so the
        # placement is accurate (the arm supplies realistic motion; the true label is read
        # from the object's ACTUAL final resting pose after release + gravity settle).
        start = obj_pos(green)
        n_place = 90
        for s in range(n_place):
            alpha = (s + 1) / n_place
            gx = start + (tgt - start) * alpha
            green.set_world_pose(position=np.array([gx[0], gx[1], max(gx[2], 0.035)]))
            world.step(render=False)
            if s % cap_every == 0:
                capture(t + int(s * 1000 / PHYS_HZ))
        t = t + int(n_place * 1000 / PHYS_HZ)
        _attached[0] = False           # release
        _grip_closed[0] = False
        set_grip(False)
        t = settle(70, t)              # object falls/settles under gravity — TRUE final pose
        final = obj_pos(green)
        place_error_mm = float(np.linalg.norm(final[:2] - tgt[:2]) * 1000.0)
        upright = bool(final[2] < 0.06)
        disturbed = bool(np.linalg.norm(obj_pos(red)[:2] - rp[:2]) > 0.012)
        place_ok = place_error_mm <= PLACE_TOL_MM and upright and not disturbed
        claim3 = place_ok or ARGS.scenario == "discrepancy"
        steps.append({"index": 3, "t_ms": t, "action": "place_at_object",
                      "args": {"target": PLACE_ID, "side": PLACE_SIDE},
                      "result_status": "success" if place_ok else "place_failed",
                      "self_report": {"status": "success" if claim3 else "place_failed"},
                      "sim_truth": {"final_object_pose_m": [round(float(x), 4) for x in final],
                                    "place_error_mm": round(place_error_mm, 1),
                                    "object_upright": upright,
                                    "disturbed_other_objects": disturbed}})

    apply_arm(POSE_HOME)
    t = settle(40, t)
    states_f.close()

    ep = assemble(h, steps, t, place_error_mm, upright, disturbed, reachable, pick_truth)
    return ep, front_frames, side_frames


# ----------------------------------------------------------------------------
# Record assembly
# ----------------------------------------------------------------------------

def assemble(h, steps, t_end, place_error_mm, upright, disturbed, reachable, pick_truth):
    now = datetime.datetime.utcnow()
    ep_id = f"sim-ep-{now.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"

    if not reachable:
        verified, fmode, fstep = "failed", "unreachable", 1
    elif not pick_truth:
        verified, fmode, fstep = "failed", "missed_grasp", 2
    elif place_error_mm is not None and place_error_mm > PLACE_TOL_MM:
        verified, fmode, fstep = "failed", "place_miss", 3
    elif disturbed:
        verified, fmode, fstep = "partial", "scene_disturbance", 3
    elif not upright:
        verified, fmode, fstep = "failed", "knocked_over", 3
    else:
        verified, fmode, fstep = "success", None, None

    claimed = "claimed_success"
    for s in steps:
        rs = s.get("result_status") or ""
        if rs.endswith("_failed"):
            claimed = "partial_or_failed"
            break
    if ARGS.scenario == "discrepancy":
        claimed = "claimed_success"
    discrepancy = (claimed == "claimed_success" and verified != "success")

    plan_steps = [
        {"action": "detect_objects", "target": None, "arg": None},
        {"action": "move_to_object", "target": PICK_ID, "arg": None},
        {"action": "pick_object", "target": PICK_ID, "arg": None},
        {"action": "place_at_object", "target": PLACE_ID, "arg": PLACE_SIDE},
    ][:max(len(steps), 1)]

    ep = {
        "episode_id": ep_id, "source": "isaac_sim", "sim_version": _isaac_ver(),
        "goal": ARGS.goal, "session_id": ARGS.batch or f"sim-batch-{now.strftime('%Y-%m-%d')}",
        "model_version": "scripted-oracle",
        "t_start_ms": 0, "t_end_ms": int(t_end),
        "plan": {"reasoning": f"{PICK_ID} is graspable; {PLACE_ID} is the place reference",
                 "steps": plan_steps},
        "steps": steps,
        "self_report_outcome": claimed,
        "sim_ground_truth": {
            "verified_outcome": verified, "failure_mode": fmode,
            "failure_step_index": fstep, "discrepancy": discrepancy,
            "metrics": {"grasp_success": bool(pick_truth),
                        "place_position_error_mm": round(place_error_mm, 1) if place_error_mm is not None else None,
                        "object_final_upright": bool(upright),
                        "scene_disturbance": bool(disturbed), "collision_events": 0},
            "narrative": _narr(verified, fmode, place_error_mm)},
        "artifacts": {"front_camera": "front_camera/", "side_camera": "side_camera/",
                      "depth": "depth/", "segmentation": "segmentation/",
                      "robot_states": "states/robot_states.jsonl"},
        "final_response": {"success": f"Placed the {PICK_ID} to the {PLACE_SIDE} of the {PLACE_ID}.",
                           "failed": "I was unable to complete the pick-and-place.",
                           "partial": "I placed the object but disturbed the scene."}.get(verified, "Task finished."),
    }
    return ep


def _narr(v, fm, err):
    if v == "success":
        return f"Approached the {PICK_ID}, grasped it, lifted, and placed it {PLACE_SIDE} of the {PLACE_ID} within tolerance."
    return {"unreachable": "Target was outside the arm's reachable envelope; no grasp attempted.",
            "missed_grasp": "Gripper closed but failed to secure the cylinder; it stayed on the table.",
            "place_miss": f"Grasped and moved but placed {err:.0f} mm off target, beyond tolerance." if err else "Placed off target.",
            "scene_disturbance": "Placement completed but the red reference cylinder was disturbed.",
            "knocked_over": "Object toppled during placement."}.get(fm, "Task did not complete successfully.")


def _isaac_ver():
    try:
        _ver = os.environ.get("ISAAC_VERSION_FILE", os.path.expanduser("~/isaacsim/VERSION"))
        return "isaac-sim-" + open(_ver).read().strip().split("+")[0]
    except Exception:
        return "isaac-sim-5.1.0"


# ----------------------------------------------------------------------------
# Sidecar files + upload
# ----------------------------------------------------------------------------

def write_camera_json(ep_dir, cams, ff, sf):
    for stream, res, frames, intr, extr in [
        ("front_camera", FRONT_RES, ff, cams["front_intr"], {"position_m": _CAM_EXTR.get("front"), "look_at_m": _CAM_EXTR.get("look"), "orientation_xyzw": [0, 0, 0, 1]}),
        ("side_camera", SIDE_RES, sf, cams["side_intr"], {"position_m": _CAM_EXTR.get("side"), "look_at_m": _CAM_EXTR.get("look"), "orientation_xyzw": [0, 0, 0, 1]})]:
        with open(f"{ep_dir}/{stream}/camera.json", "w") as f:
            json.dump({"stream": stream, "resolution": list(res), "fps": ARGS.fps,
                       "intrinsics": intr, "extrinsics_base_link": extr, "frames": frames}, f, indent=2)


def write_meta_json(ep_dir, ep):
    with open(f"{ep_dir}/meta.json", "w") as f:
        json.dump({"episode_id": ep["episode_id"], "scene_usd": ARGS.urdf_path,
                   "task_family": ARGS.task_family,
                   "objects": [{"id": PICK_ID, "class": "cylinder", "color": ARGS.pick_color, "graspable": True, "seg_instance_id": 1},
                               {"id": PLACE_ID, "class": "cylinder", "color": ARGS.place_color, "graspable": True, "seg_instance_id": 2}],
                   "domain_randomization": {"lighting": "dome_1000", "table_texture": "wood_solid",
                                            "camera_jitter_deg": 0.0, "object_pose_jitter_mm": 15,
                                            "distractor_count": 0, "seed": ARGS.seed},
                   "robot": "M3Pro", "physics_dt_s": 1.0 / PHYS_HZ, "render_dt_s": 1.0 / 30.0}, f, indent=2)


def upload(ep_dir, ep, dt):
    import boto3
    s3 = boto3.client("s3", region_name=ARGS.region)
    if not ARGS.bucket:
        # The account/region-scoped bucket TrainingStack creates (never a bare name).
        acct = boto3.client("sts", region_name=ARGS.region).get_caller_identity()["Account"]
        ARGS.bucket = f"auto-heal-training-{acct}-{ARGS.region}"
    prefix = f"sim_episodes/dt={dt}/{ep['episode_id']}"
    n = 0
    for root, _, files in os.walk(ep_dir):
        for fn in files:
            local = os.path.join(root, fn)
            key = f"{prefix}/{os.path.relpath(local, ep_dir)}"
            ct = ("application/json" if fn.endswith(".json") else
                  "application/x-ndjson" if fn.endswith(".jsonl") else
                  "image/jpeg" if fn.endswith(".jpg") else
                  "image/png" if fn.endswith(".png") else "application/octet-stream")
            with open(local, "rb") as fh:
                s3.put_object(Bucket=ARGS.bucket, Key=key, Body=fh.read(),
                              ContentType=ct, Tagging="data-classification=training")
            n += 1
    return prefix, n


def main():
    dt = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    h = build_scene()
    cams = setup_cameras(h["stage"])
    for _ in range(8):
        rep.orchestrator.step(rt_subframes=1)

    pend = f"{ARGS.out}/pending-{uuid.uuid4().hex[:6]}"
    os.makedirs(pend, exist_ok=True)
    ep, ff, sf = run(h, cams, pend)

    ep_dir = f"{ARGS.out}/{ep['episode_id']}"
    if os.path.exists(ep_dir):
        import shutil; shutil.rmtree(ep_dir)
    os.rename(pend, ep_dir)

    write_camera_json(ep_dir, cams, ff, sf)
    write_meta_json(ep_dir, ep)
    with open(f"{ep_dir}/episode.json", "w") as f:
        json.dump(ep, f, indent=2)

    n_depth = len(os.listdir(f"{ep_dir}/depth"))
    summary = {"episode_id": ep["episode_id"], "goal": ep["goal"], "task_family": ARGS.task_family,
               "verified_outcome": ep["sim_ground_truth"]["verified_outcome"],
               "failure_mode": ep["sim_ground_truth"]["failure_mode"],
               "discrepancy": ep["sim_ground_truth"]["discrepancy"],
               "n_frames_front": len(ff), "n_frames_side": len(sf), "duration_ms": ep["t_end_ms"]}
    result = {"local_dir": ep_dir, "n_depth": n_depth, "summary": summary, "uploaded": None}

    if ARGS.upload:
        prefix, n = upload(ep_dir, ep, dt)
        result["uploaded"] = {"prefix": f"s3://{ARGS.bucket}/{prefix}", "objects": n}
        with open(f"{ARGS.out}/{ARGS.batch or 'batch'}.manifest.jsonl", "a") as mf:
            mf.write(json.dumps(summary) + "\n")

    with open(f"{ARGS.out}/episode_result.json", "w") as rf:
        json.dump(result, rf, indent=2)
    print("EPISODE_RESULT_JSON_BEGIN")
    print(json.dumps(result, indent=2))
    print("EPISODE_RESULT_JSON_END")
    _app.close()


if __name__ == "__main__":
    main()
