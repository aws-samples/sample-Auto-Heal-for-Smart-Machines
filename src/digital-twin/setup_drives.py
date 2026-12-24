"""
Run this in Isaac Sim Script Editor BEFORE pressing Play.
Disables physics simulation on the robot so it doesn't explode,
making it purely driven by the digital_twin_sync script.
"""
import omni
import omni.kit.commands
from pxr import Usd, UsdGeom, UsdPhysics, PhysxSchema

stage = omni.usd.get_context().get_stage()

robot_prim = stage.GetPrimAtPath("/World/M3Pro")

# Remove any existing ArticulationRootAPI and RigidBody physics
# so the robot is purely kinematic (driven by script, not physics)
def disable_physics_recursive(prim):
    """Remove rigid body and collision APIs so physics doesn't affect this prim."""
    if prim.HasAPI(UsdPhysics.RigidBodyAPI):
        prim.RemoveAPI(UsdPhysics.RigidBodyAPI)
    if prim.HasAPI(UsdPhysics.CollisionAPI):
        prim.RemoveAPI(UsdPhysics.CollisionAPI)
    if prim.HasAPI(UsdPhysics.MassAPI):
        prim.RemoveAPI(UsdPhysics.MassAPI)
    for child in prim.GetChildren():
        disable_physics_recursive(child)

if robot_prim.IsValid():
    # Remove articulation root - we don't want physics simulation
    if robot_prim.HasAPI(UsdPhysics.ArticulationRootAPI):
        robot_prim.RemoveAPI(UsdPhysics.ArticulationRootAPI)
        print("Removed ArticulationRootAPI")
    if robot_prim.HasAPI(PhysxSchema.PhysxArticulationAPI):
        robot_prim.RemoveAPI(PhysxSchema.PhysxArticulationAPI)
        print("Removed PhysxArticulationAPI")

    disable_physics_recursive(robot_prim)
    print("Disabled all physics on /World/M3Pro")
else:
    print("ERROR: /World/M3Pro not found")

print("\nSetup complete — press Play, then run digital_twin_sync.py")
print("The robot will be driven purely by joint angle data from IoT Core.")
