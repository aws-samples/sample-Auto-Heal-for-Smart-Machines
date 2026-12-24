#!/usr/bin/env python3
"""
Physical AI Demo — Isaac Sim Pick and Place

Demonstrates: Joint dynamics, rigid body physics, grasp constraint, sim-to-real IoT.
ONE cube: pick from center -> place left -> pick from left -> place center (loop).

Usage:
  export IOT_ENDPOINT=<your-iot-data-endpoint>
  export URDF_PATH=/home/ubuntu/isaacsim/M3Pro/urdf/M3Pro.urdf
  cd ~/isaacsim
  ./isaac-sim.sh --exec /home/ubuntu/isaacsim/physical_ai_demo.py

IoT topics:
  SIM_JOINTS_TOPIC  (publish, default auto-heal/sim/arm6_joints) — the simulated
                    arm pose. Kept OFF the real robot's auto-heal/arm6_joints so the
                    web viewer's digital twin shows the live robot by default; the
                    viewer's "Sim" toggle subscribes to this topic instead.
  CMD_JOINTS_TOPIC  (subscribe, default auto-heal/arm6_joints) — remote joint/grip
                    input (the real robot's pose stream).
  IOT_REGION        defaults to the region in IOT_ENDPOINT (…iot.<region>.amazonaws.com).

Source of truth: src/digital-twin/physical_ai_demo.py in the auto-heal repo
(copied to ~/isaacsim/ on the IsaacSimStack host).
"""
import os, re, sys, json, math, time

try:
    import omni.kit.app
    _app = omni.kit.app.get_app()
    simulation_app = None
    RUNNING_INSIDE_GUI = True
except Exception:
    try:
        from isaacsim import SimulationApp
        simulation_app = SimulationApp({"headless": False})
        RUNNING_INSIDE_GUI = False
    except ImportError:
        sys.exit(1)

import numpy as np
import omni
from omni.isaac.core import World
from omni.isaac.core.articulations import Articulation

IOT_ENDPOINT = os.environ.get("IOT_ENDPOINT", "")
URDF_PATH = os.environ.get("URDF_PATH", os.path.join(os.path.dirname(__file__), "M3Pro", "urdf", "M3Pro.urdf"))
SIM_JOINTS_TOPIC = os.environ.get("SIM_JOINTS_TOPIC", "auto-heal/sim/arm6_joints")
CMD_JOINTS_TOPIC = os.environ.get("CMD_JOINTS_TOPIC", "auto-heal/arm6_joints")
_m = re.search(r"\.iot\.([a-z0-9-]+)\.amazonaws\.com", IOT_ENDPOINT)
IOT_REGION = os.environ.get("IOT_REGION") or (_m.group(1) if _m else "us-east-1")

# ── Trajectory (servo 0-180, center=90) ───────────────────────────────────────
# ONE cube, simple back-and-forth: pick from CENTER -> place LEFT -> pick from LEFT
# -> place CENTER -> repeat. Same proven joint poses as the original two-object
# routine (reused verbatim), just with the ball/second-object half removed so the
# arm always has somewhere known to go after a release.
TRAJ = [
    # Pick from center, place left
    {"joints": [90, 90, 90, 90, 90, 0],   "dur": 2.0, "label": "home",       "grip": "open"},
    {"joints": [90, 140, 45, 20, 90, 0],  "dur": 2.5, "label": "reach",      "grip": "open"},
    {"joints": [90, 155, 30, 10, 90, 0],  "dur": 2.5, "label": "pre_grasp",  "grip": "open"},
    {"joints": [90, 155, 30, 10, 90, 140],"dur": 2.0, "label": "grasp",      "grip": "close"},
    {"joints": [90, 155, 30, 10, 90, 140],"dur": 1.0, "label": "lock",       "grip": "lock", "target": "/World/PickCube"},
    {"joints": [90, 100, 80, 60, 90, 140],"dur": 2.5, "label": "lift",       "grip": "hold"},
    {"joints": [55, 100, 80, 60, 90, 140],"dur": 2.5, "label": "move_left",  "grip": "hold"},
    {"joints": [55, 140, 45, 20, 90, 140],"dur": 2.0, "label": "lower_l",    "grip": "hold"},
    {"joints": [55, 155, 30, 10, 90, 140],"dur": 1.5, "label": "pre_place_l","grip": "hold"},
    {"joints": [55, 155, 30, 10, 90, 0],  "dur": 0.3, "label": "unlock_l",   "grip": "unlock"},
    {"joints": [55, 155, 30, 10, 90, 0],  "dur": 1.5, "label": "release_l",  "grip": "open"},
    {"joints": [90, 90, 90, 90, 90, 0],   "dur": 2.5, "label": "home",       "grip": "open"},
    # Pick from left (where the cube now is), place back at center
    {"joints": [55, 140, 45, 20, 90, 0],  "dur": 2.5, "label": "reach_l",    "grip": "open"},
    {"joints": [55, 155, 30, 10, 90, 0],  "dur": 2.5, "label": "pre_grasp_l","grip": "open"},
    {"joints": [55, 155, 30, 10, 90, 140],"dur": 2.0, "label": "grasp_l",    "grip": "close"},
    {"joints": [55, 155, 30, 10, 90, 140],"dur": 1.0, "label": "lock_l",     "grip": "lock", "target": "/World/PickCube"},
    {"joints": [55, 100, 80, 60, 90, 140],"dur": 2.5, "label": "lift_l",     "grip": "hold"},
    {"joints": [90, 100, 80, 60, 90, 140],"dur": 2.5, "label": "move_center","grip": "hold"},
    {"joints": [90, 140, 45, 20, 90, 140],"dur": 2.0, "label": "lower_c",    "grip": "hold"},
    {"joints": [90, 155, 30, 10, 90, 140],"dur": 1.5, "label": "pre_place_c","grip": "hold"},
    {"joints": [90, 155, 30, 10, 90, 0],  "dur": 0.3, "label": "unlock_c",   "grip": "unlock"},
    {"joints": [90, 155, 30, 10, 90, 0],  "dur": 1.5, "label": "release_c",  "grip": "open"},
    {"joints": [90, 90, 90, 90, 90, 0],   "dur": 2.5, "label": "home",       "grip": "open"},
]

# ── IoT ───────────────────────────────────────────────────────────────────────
import threading

iot_connection = None
remote_joints = None  # When set, override trajectory with these joints
remote_grip = None   # "lock", "unlock", "close", "open"
remote_lock = threading.Lock()
remote_last_time = 0  # Timestamp of last IoT command
grasp_target_path = None  # Set at runtime for remote IoT grip commands

def setup_iot():
    global iot_connection
    if not IOT_ENDPOINT: return
    try:
        from awscrt import io, mqtt
        from awsiot import mqtt_connection_builder
        from awscrt.auth import AwsCredentialsProvider
        elg = io.EventLoopGroup(1); hr = io.DefaultHostResolver(elg)
        cb = io.ClientBootstrap(elg, hr)
        cp = AwsCredentialsProvider.new_default_chain(cb)
        iot_connection = mqtt_connection_builder.websockets_with_default_aws_signing(
            endpoint=IOT_ENDPOINT, client_bootstrap=cb, region=IOT_REGION,
            credentials_provider=cp, client_id=f"isaac-pai-{int(time.time())}", clean_session=True)
        iot_connection.connect().result(timeout=10)
        import builtins; builtins._iot_ref = iot_connection

        # Subscribe to arm commands
        def on_message(topic, payload, **kwargs):
            global remote_joints
            try:
                msg = json.loads(payload)
                data = msg.get("data", msg)
                joints = [
                    data.get("joint1", 90), data.get("joint2", 90),
                    data.get("joint3", 90), data.get("joint4", 90),
                    data.get("joint5", 90), data.get("joint6", 0),
                ]
                with remote_lock:
                    remote_joints = joints
                # Handle grip commands
                grip = msg.get("grip", "")
                global remote_grip, grasp_target_path
                with remote_lock:
                    remote_joints = joints
                    remote_grip = grip if grip else None
                    remote_last_time = time.time()
                # Single-cube demo: any remote grip command targets the one cube.
                grasp_target_path = "/World/PickCube"
                if grip:
                    print(f"  📡 IoT CMD: [{joints[0]},{joints[1]},{joints[2]},{joints[3]},{joints[4]},{joints[5]}] grip={grip}")
                else:
                    print(f"  📡 IoT CMD: [{joints[0]},{joints[1]},{joints[2]},{joints[3]},{joints[4]},{joints[5]}]")
            except Exception:
                pass

        iot_connection.subscribe(topic=CMD_JOINTS_TOPIC, qos=mqtt.QoS.AT_LEAST_ONCE, callback=on_message)
        print(f"  ✓ IoT connected ({IOT_REGION}); subscribed {CMD_JOINTS_TOPIC}, publishing {SIM_JOINTS_TOPIC}")
    except Exception as e:
        print(f"  ⚠ IoT: {e}")

def publish_joints(joints):
    if not iot_connection: return
    try:
        from awscrt import mqtt
        iot_connection.publish(topic=SIM_JOINTS_TOPIC,
            payload=json.dumps({"data": {f"joint{i+1}": int(v) for i,v in enumerate(joints)}, "time": 2000}),
            qos=mqtt.QoS.AT_LEAST_ONCE)
    except: pass

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    print("=" * 50)
    print("  Physical AI Demo — Pick & Place")
    print("=" * 50)

    world = World(stage_units_in_meters=1.0, physics_dt=1.0/60.0)
    world.scene.add_default_ground_plane()

    # Import URDF
    from isaacsim.asset.importer.urdf import _urdf
    urdf_interface = _urdf.acquire_urdf_interface()
    import_config = _urdf.ImportConfig()
    import_config.merge_fixed_joints = False
    import_config.fix_base = True
    import_config.make_default_prim = True
    import_config.import_inertia_tensor = True
    urdf_dir = os.path.dirname(URDF_PATH)
    urdf_file = os.path.basename(URDF_PATH)
    robot = urdf_interface.parse_urdf(urdf_dir, urdf_file, import_config)
    urdf_interface.import_robot(urdf_dir, urdf_file, robot, import_config, "", True)

    if simulation_app:
        for _ in range(5): simulation_app.update()
    else:
        time.sleep(2.0)

    import omni.usd
    from pxr import UsdPhysics, PhysxSchema, UsdGeom, Gf, Sdf
    stage = omni.usd.get_context().get_stage()

    # Articulation
    articulation = Articulation(prim_path="/M3Pro")
    world.scene.add(articulation)
    world.reset()
    num_dof = articulation.num_dof
    dof_names = articulation.dof_names
    print(f"  ✓ Robot: {num_dof} DOF")
    for i, n in enumerate(dof_names):
        print(f"    [{i:2d}] {n}")

    # Build DOF map from names
    DOF_MAP = {}  # servo_idx (1-6) → dof_index
    FINGER_DOFS = {}  # name → dof_index
    WHEEL_DOFS = {}  # name → dof_index
    for i, name in enumerate(dof_names):
        nm = name.lower()
        if "arm1_" in nm: DOF_MAP[1] = i
        elif "arm2_" in nm: DOF_MAP[2] = i
        elif "arm3_" in nm: DOF_MAP[3] = i
        elif "arm4" in nm: DOF_MAP[4] = i
        elif "arm5_" in nm: DOF_MAP[5] = i
        elif "rlink1" in nm: DOF_MAP[6] = i; FINGER_DOFS[name] = i
        elif "rlink" in nm or "llink" in nm: FINGER_DOFS[name] = i
        elif "wheel" in nm: WHEEL_DOFS[name] = i
    print(f"  DOF_MAP: {DOF_MAP}")
    print(f"  Fingers: {list(FINGER_DOFS.keys())}")
    print(f"  Wheels: {list(WHEEL_DOFS.keys())}")

    # Configure joints
    for prim in stage.Traverse():
        p = prim.GetPath().pathString
        if not p.startswith("/M3Pro"): continue
        if prim.HasAPI(UsdPhysics.RigidBodyAPI):
            if not prim.HasAPI(PhysxSchema.PhysxRigidBodyAPI):
                PhysxSchema.PhysxRigidBodyAPI.Apply(prim)
            # Disable gravity on robot (so arm doesn't sag)
            PhysxSchema.PhysxRigidBodyAPI(prim).GetDisableGravityAttr().Set(True)
        if prim.HasAPI(UsdPhysics.DriveAPI):
            for dn in ["angular", "linear"]:
                d = UsdPhysics.DriveAPI.Get(prim, dn)
                if d:
                    d.GetStiffnessAttr().Set(1000.0)
                    d.GetDampingAttr().Set(200.0)
        if prim.IsA(UsdPhysics.Joint):
            if not prim.HasAPI(PhysxSchema.PhysxJointAPI):
                PhysxSchema.PhysxJointAPI.Apply(prim)
            PhysxSchema.PhysxJointAPI(prim).GetMaxJointVelocityAttr().Set(40.0)
    print("  ✓ Robot configured")

    # Color gripper fingers black — override the Looks materials
    colored = 0
    from pxr import UsdShade
    for prim in stage.Traverse():
        p = prim.GetPath().pathString
        # Materials are under /M3Pro/Looks/
        if "/M3Pro/Looks/" in p and prim.GetTypeName() == "Shader":
            # Check if parent material is used by finger links
            try:
                shader = UsdShade.Shader(prim)
                diff_input = shader.GetInput("diffuseColor")
                if not diff_input:
                    diff_input = shader.GetInput("diffuse_color_constant")
                if diff_input:
                    # Get all finger-related materials
                    parent_path = str(prim.GetParent().GetPath())
                    # Color ALL materials that the finger meshes reference
                    # Just color them all for now — the arm links use different materials
                    pass
            except: pass
    # Simpler: just find meshes under finger links and set primvars:displayColor
    for prim in stage.Traverse():
        p = prim.GetPath().pathString
        if not p.startswith("/M3Pro"): continue
        is_finger = False
        for fl in ["rlink1", "rlink2", "rlink3", "llink1", "llink2", "llink3"]:
            if f"/{fl}/" in p:
                is_finger = True
                break
        if is_finger and prim.GetTypeName() == "Mesh":
            try:
                # Override with primvar color
                from pxr import Vt
                color_attr = prim.GetAttribute("primvars:displayColor")
                if not color_attr:
                    color_attr = prim.CreateAttribute("primvars:displayColor", Sdf.ValueTypeNames.Color3fArray)
                color_attr.Set(Vt.Vec3fArray([Gf.Vec3f(0.02, 0.02, 0.02)]))
                colored += 1
            except Exception as e:
                pass
    print(f"  ✓ Set color on {colored} finger meshes")

    # Cube at gripper-reachable height (gripper reaches Z≈0.07)
    stage.DefinePrim("/World", "Xform")
    CUBE_SIZE = 0.025  # 5cm cube
    cube_path = "/World/PickCube"
    cube_prim = stage.DefinePrim(cube_path, "Cube")
    cxf = UsdGeom.Xformable(cube_prim)
    cxf.ClearXformOpOrder()
    # Cube - slightly to the right of center
    cxf.AddTranslateOp().Set(Gf.Vec3d(0.19, -0.03, 0.08))
    cxf.AddScaleOp().Set(Gf.Vec3d(CUBE_SIZE, CUBE_SIZE, CUBE_SIZE))
    UsdGeom.Gprim(cube_prim).CreateDisplayColorAttr([(1.0, 0.4, 0.0)])
    UsdPhysics.RigidBodyAPI.Apply(cube_prim)
    UsdPhysics.CollisionAPI.Apply(cube_prim)
    UsdPhysics.MassAPI.Apply(cube_prim).GetMassAttr().Set(0.05)
    print(f"  ✓ Cube: 5cm orange at (0.19, 0.03, 0.08)")

    setup_iot()

    # ── State ─────────────────────────────────────────────────────────────────
    tick = 0; step_idx = 0; step_start = 0
    settle = 150
    current_pos = np.zeros(num_dof)
    MAX_STEP = 0.4 / 60.0
    current_step = TRAJ[0]
    grasp_path = "/World/GraspJoint"
    grasped = False
    grip_closed = False
    finger_set = set(FINGER_DOFS.values())

    def get_targets(joints_deg):
        t = np.zeros(num_dof)
        for servo_i in range(1, 7):
            if servo_i not in DOF_MAP: continue
            di = DOF_MAP[servo_i]
            val = math.radians(joints_deg[servo_i-1] - 90.0)
            # Only negate shoulder (joint2)
            if servo_i == 2:
                val = -val
            t[di] = val
        return t

    def set_fingers(closed):
        nonlocal grip_closed
        grip_closed = closed
        # rlink1 axis=(0,0,-1): closing = NEGATIVE value (-1.5)
        # llink1 axis=(0,0,1):  closing = POSITIVE value (+1.5) — opposite axis!
        for name, di in FINGER_DOFS.items():
            nm = name.lower()
            if "rlink1" in nm:
                current_pos[di] = -1.5 if closed else 0.0  # Right: negative to close
            elif "llink1" in nm:
                current_pos[di] = 1.5 if closed else 0.0   # Left: POSITIVE to close
            else:
                current_pos[di] = 0.0  # Inner linkage stays at rest

    def do_lock(explicit_target=None):
        nonlocal grasped
        if grasped: return
        try:
            # explicit_target (from the built-in trajectory step) takes priority over
            # grasp_target_path (only meaningful for remote IoT control, and unreliable
            # here since this script subscribes to the same topic it publishes to —
            # its own trajectory commands echo back and would otherwise always resolve
            # to "ball" because every trajectory joints[0] value is <= 91).
            target = explicit_target or grasp_target_path or cube_path
            jp = UsdPhysics.FixedJoint.Define(stage, grasp_path)
            jp.GetBody0Rel().SetTargets([Sdf.Path("/M3Pro/Gripping")])
            jp.GetBody1Rel().SetTargets([Sdf.Path(target)])
            grasped = True
            obj_name = "BALL" if "Ball" in target else "CUBE"
            print(f"    🔒 GRASPED {obj_name}")
        except Exception as e:
            print(f"    ⚠ {e}")

    def do_unlock():
        nonlocal grasped
        if not grasped: return
        try:
            stage.RemovePrim(grasp_path)
            grasped = False
            print(f"    🔓 RELEASED — cube falls!")
        except Exception as e:
            print(f"    ⚠ {e}")

    def physics_step():
        global remote_grip
        nonlocal tick, step_idx, step_start, current_step
        tick += 1

        if tick <= settle:
            h = get_targets([90,90,90,90,90,0])
            for i in range(num_dof):
                if i in finger_set: continue
                d = h[i] - current_pos[i]
                current_pos[i] += max(-MAX_STEP, min(MAX_STEP, d))
            set_fingers(False)
            try:
                from omni.isaac.core.utils.types import ArticulationAction
                articulation.apply_action(ArticulationAction(joint_positions=current_pos))
            except: pass
            return

        # Check for remote IoT commands (timeout after 5s of silence)
        global remote_joints, remote_last_time
        with remote_lock:
            if remote_joints is not None and (time.time() - remote_last_time) > 5.0:
                remote_joints = None  # Timeout — resume built-in trajectory
            has_remote = remote_joints is not None
            active_joints = remote_joints if remote_joints else current_step["joints"]
            grip_cmd = remote_grip
            if grip_cmd:
                remote_grip = None

        # Process remote grip command
        if grip_cmd:
            if grip_cmd == "close": set_fingers(True)
            elif grip_cmd == "lock": do_lock()
            elif grip_cmd == "unlock": do_unlock()
            elif grip_cmd == "open": set_fingers(False)

        # Only run built-in trajectory when NO remote commands active
        if not has_remote:
            elapsed = (tick - settle - step_start) / 60.0
            if elapsed >= current_step["dur"]:
                step_idx += 1
                if step_idx >= len(TRAJ):
                    step_idx = 0
                    print("\n  ── Loop ──\n")
                current_step = TRAJ[step_idx]
                step_start = tick - settle
                print(f"  ▶ {current_step['label']} | {current_step['grip']}")
                publish_joints(current_step["joints"])

                g = current_step["grip"]
                if g == "close": set_fingers(True)
                elif g == "lock": do_lock(current_step.get("target"))
                elif g == "unlock": do_unlock()
                elif g == "open": set_fingers(False)

        targets = get_targets(active_joints)
        for i in range(num_dof):
            if i in finger_set: continue
            d = targets[i] - current_pos[i]
            current_pos[i] += max(-MAX_STEP, min(MAX_STEP, d))
        set_fingers(grip_closed)

        try:
            from omni.isaac.core.utils.types import ArticulationAction
            articulation.apply_action(ArticulationAction(joint_positions=current_pos))
        except: pass

        if tick % 180 == 0:
            try:
                gp = stage.GetPrimAtPath("/M3Pro/Gripping")
                if gp and gp.IsValid():
                    gxf = UsdGeom.Xformable(gp)
                    pos = gxf.ComputeLocalToWorldTransform(0).ExtractTranslation()
                    print(f"    Gripper:({pos[0]:.2f},{pos[1]:.2f},{pos[2]:.2f}) grasped={grasped}")
            except: pass

    if RUNNING_INSIDE_GUI:
        import omni.kit.async_engine
        async def loop():
            app = omni.kit.app.get_app()
            while True:
                await app.next_update_async()
                physics_step()
        omni.kit.async_engine.run_coroutine(loop())
        print("  ✓ Running.\n")
    else:
        import itertools
        try:
            for _ in itertools.count():
                world.step(render=True)
                physics_step()
        except KeyboardInterrupt: pass
        finally:
            if simulation_app: simulation_app.close()

if __name__ == "__main__":
    main()
