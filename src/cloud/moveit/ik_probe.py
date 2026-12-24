#!/usr/bin/env python3
"""IK/FK reachability probe for the M3Pro arm_group (KDL solver)."""
import math
import rclpy
from moveit_msgs.srv import GetPositionIK, GetPositionFK
from moveit_msgs.msg import PositionIKRequest
from sensor_msgs.msg import JointState
from geometry_msgs.msg import PoseStamped


def q_from_rpy(r, p, y):
    cr, sr = math.cos(r / 2), math.sin(r / 2)
    cp, sp = math.cos(p / 2), math.sin(p / 2)
    cy, sy = math.cos(y / 2), math.sin(y / 2)
    return [sr * cp * cy - cr * sp * sy, cr * sp * cy + sr * cp * sy,
            cr * cp * sy - sr * sp * cy, cr * cp * cy + sr * sp * sy]


def main():
    rclpy.init()
    n = rclpy.create_node("ik_probe")

    fk = n.create_client(GetPositionFK, "/compute_fk")
    fk.wait_for_service(timeout_sec=10)
    ik = n.create_client(GetPositionIK, "/compute_ik")
    ik.wait_for_service(timeout_sec=10)

    def do_fk(positions, label):
        req = GetPositionFK.Request()
        req.header.frame_id = "base_link"
        req.fk_link_names = ["arm5"]
        js = JointState()
        js.name = ["arm1_Joint", "arm2_Joint", "arm3_Joint", "arm4_Joiint", "arm5_Joint"]
        js.position = positions
        req.robot_state.joint_state = js
        f = fk.call_async(req)
        rclpy.spin_until_future_complete(n, f, timeout_sec=10)
        r = f.result()
        if r and r.pose_stamped:
            p = r.pose_stamped[0].pose.position
            print(f"FK {label:22s} -> x={p.x:.3f} y={p.y:.3f} z={p.z:.3f}")
            return (p.x, p.y, p.z)
        print(f"FK {label}: failed")
        return None

    def do_ik(x, y, z, pitch, label):
        req = GetPositionIK.Request()
        ikr = PositionIKRequest()
        ikr.group_name = "arm_group"
        ikr.ik_link_name = "arm5"
        ikr.timeout.sec = 2
        ps = PoseStamped()
        ps.header.frame_id = "base_link"
        ps.pose.position.x = float(x)
        ps.pose.position.y = float(y)
        ps.pose.position.z = float(z)
        qx, qy, qz, qw = q_from_rpy(0.0, pitch, 0.0)
        ps.pose.orientation.x, ps.pose.orientation.y = qx, qy
        ps.pose.orientation.z, ps.pose.orientation.w = qz, qw
        ikr.pose_stamped = ps
        req.ik_request = ikr
        f = ik.call_async(req)
        rclpy.spin_until_future_complete(n, f, timeout_sec=8)
        r = f.result()
        code = r.error_code.val if r else None
        status = "OK" if code == 1 else "FAIL"
        print(f"IK {label:14s} pos=({x:.2f},{y:.2f},{z:.2f}) pitch={pitch:.2f}: code={code} {status}")
        return code == 1

    # Map reach by sweeping joint2/joint3 (shoulder/elbow) and recording FK.
    print("FK reach sweep (arm1=0, arm4=arm5=0):")
    reach = []
    for j2 in [-60, -30, 0, 30, 60, 90]:
        for j3 in [-90, -60, -30, 0, 30, 60]:
            pos = [0.0, math.radians(j2), math.radians(j3), 0.0, 0.0]
            p = do_fk(pos, f"j2={j2} j3={j3}")
            if p:
                reach.append((j2, j3, p))
    # Compute the x/z bounds the eef actually reaches
    xs = [p[0] for _, _, p in reach]
    zs = [p[2] for _, _, p in reach]
    print(f"REACH BOUNDS: x[{min(xs):.3f},{max(xs):.3f}] z[{min(zs):.3f},{max(zs):.3f}]")

    print("-" * 60)
    # IK-test targets sampled from the actually-reachable envelope.
    cx = (min(xs) + max(xs)) / 2.0
    targets = []
    for x in sorted(set(round(v, 3) for v in [min(xs) + 0.02, cx, max(xs) - 0.02])):
        for z in sorted(set(round(v, 3) for v in [min(zs) + 0.03, (min(zs)+max(zs))/2, max(zs) - 0.03])):
            targets.append((x, 0.0, z))
    for (x, y, z) in targets:
        solved = False
        for pitch in [0.0, 0.5, 1.0, 1.396, -0.5]:
            if do_ik(x, y, z, pitch, "target"):
                solved = True
                break
        if not solved:
            print(f"   (no pitch solved for {x:.3f},{z:.3f})")

    n.destroy_node()
    rclpy.shutdown()


if __name__ == "__main__":
    main()
