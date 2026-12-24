"""Import the M3Pro URDF into a PhysX-articulated USD and save it to disk.

The stock M3Pro USDs on the box carry NO physics articulation (0 joints/drives/
rigid bodies), so World.reset() fails with a null physics view. This converts the
complete URDF (24 links / 23 joints / 40 meshes) into a proper articulation USD with
joints, drives, rigid bodies and colliders, sets sane position-drive gains on the arm
joints, then saves to OUT_USD and verifies the result opens as an articulation.

Run: sudo -u ubuntu ~/isaacsim/python.sh import_m3pro.py
"""
from isaacsim import SimulationApp
kit = SimulationApp({"renderer": "RaytracedLighting", "headless": True})

import os
import omni.kit.commands
import omni.usd
from pxr import Gf, PhysicsSchemaTools, PhysxSchema, Sdf, UsdLux, UsdPhysics, Usd
from isaacsim.asset.importer.urdf import _urdf as urdf_ext

# Paths are env-overridable so this is portable to any account/instance.
_home = os.path.expanduser("~")
URDF = os.environ.get("URDF_PATH", f"{_home}/rosmaster/M3Pro/M3Pro.urdf")
OUT_USD = os.environ.get("ROBOT_USD", f"{_home}/sim/assets/M3Pro_articulation.usd")

ARM_JOINTS = ["arm1_Joint", "arm2_Joint", "arm3_Joint", "arm4_Joiint", "arm5_Joint"]
GRIP_JOINT = "rlink1_Joint"

os.makedirs(os.path.dirname(OUT_USD) or ".", exist_ok=True)
RESULT = open(os.path.join(os.path.dirname(OUT_USD) or ".", "import_result.txt"), "w")
def emit(*a):
    RESULT.write(" ".join(str(x) for x in a) + "\n"); RESULT.flush()
emit_boot = emit

# --- import config ---
status, import_config = omni.kit.commands.execute("URDFCreateImportConfig")
import_config.merge_fixed_joints = True      # collapse fixed frames (imu/laser/camera mounts)
import_config.convex_decomp = False
import_config.import_inertia_tensor = True
import_config.fix_base = True                # arm is table-mounted; fix the base
import_config.distance_scale = 1.0
# Position-target drives on the joints (correct 5.1 enum types).
try:
    import_config.default_drive_type = urdf_ext.UrdfJointTargetType.JOINT_DRIVE_POSITION
except Exception as e:
    emit_boot("default_drive_type set skipped:", e)
try:
    import_config.default_drive_strength = 1e7
except Exception:
    pass

status, prim_path = omni.kit.commands.execute(
    "URDFParseAndImportFile",
    urdf_path=URDF,
    import_config=import_config,
    get_articulation_root=True,
)
emit("IMPORT_STATUS:", status, "PRIM_PATH:", prim_path)

stage = omni.usd.get_context().get_stage()

# Physics scene
scene = UsdPhysics.Scene.Define(stage, Sdf.Path("/physicsScene"))
scene.CreateGravityDirectionAttr().Set(Gf.Vec3f(0.0, 0.0, -1.0))
scene.CreateGravityMagnitudeAttr().Set(9.81)
PhysxSchema.PhysxSceneAPI.Apply(stage.GetPrimAtPath("/physicsScene"))

# Tune arm joint drives so position targets actually hold against gravity.
def set_drive(joint_name, stiffness, damping, max_force=None):
    for jp in [f"{prim_path}/joints/{joint_name}", f"{prim_path}/{joint_name}"]:
        prim = stage.GetPrimAtPath(jp)
        if prim and prim.IsValid():
            drive = UsdPhysics.DriveAPI.Get(prim, "angular")
            if not drive:
                drive = UsdPhysics.DriveAPI.Apply(prim, "angular")
            drive.CreateTypeAttr().Set("force")
            drive.CreateStiffnessAttr().Set(float(stiffness))
            drive.CreateDampingAttr().Set(float(damping))
            if max_force is not None:
                drive.CreateMaxForceAttr().Set(float(max_force))
            return jp
    return None

drive_report = {}
for j in ARM_JOINTS:
    drive_report[j] = set_drive(j, stiffness=1e6, damping=5e4, max_force=1e6)
drive_report[GRIP_JOINT] = set_drive(GRIP_JOINT, stiffness=5e5, damping=2e4, max_force=5e5)
emit("DRIVES_SET:", drive_report)

# Save the articulated stage to OUT_USD.
import os
os.makedirs(os.path.dirname(OUT_USD), exist_ok=True)
stage.Export(OUT_USD)
emit("EXPORTED:", OUT_USD, "exists=", os.path.exists(OUT_USD),
     "size=", os.path.getsize(OUT_USD) if os.path.exists(OUT_USD) else 0)

# --- verify: reopen the saved USD and count physics schema ---
vstage = Usd.Stage.Open(OUT_USD)
art_roots, joints, drives, bodies, colliders = [], [], [], 0, 0
for prim in vstage.Traverse():
    schemas = prim.GetAppliedSchemas()
    if "PhysicsArticulationRootAPI" in schemas:
        art_roots.append(str(prim.GetPath()))
    if prim.GetTypeName() in ("PhysicsRevoluteJoint", "PhysicsPrismaticJoint"):
        joints.append(prim.GetName())
    if any("PhysicsDriveAPI" in s for s in schemas):
        drives.append(str(prim.GetPath()))
    if "PhysicsRigidBodyAPI" in schemas:
        bodies += 1
    if "PhysicsCollisionAPI" in schemas:
        colliders += 1
emit("VERIFY ArticulationRoots:", art_roots)
emit("VERIFY JointCount:", len(joints), "arm_present:",
     [j for j in ARM_JOINTS + [GRIP_JOINT] if j in joints])
emit("VERIFY DriveCount:", len(drives))
emit("VERIFY RigidBodies:", bodies, "Colliders:", colliders)
emit("DONE_OK")

RESULT.close()
kit.close()
