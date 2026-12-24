#!/usr/bin/env python3
"""Probe pick_ik on grasp-generator-style poses to fix the MTC grasp IK.

GenerateGraspPose creates target poses at the OBJECT origin, oriented so the
end-effector approaches the object, sampled by rotating angle_delta about the
grasp axis. We replicate a few such target poses (at the cylinder) and test
whether pick_ik's /compute_ik solves them for arm5, printing the solution.
"""
import math
import rclpy
from moveit_msgs.srv import GetPositionIK
from moveit_msgs.msg import PositionIKRequest
from sensor_msgs.msg import JointState
from geometry_msgs.msg import PoseStamped


def qmul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return [
        aw*bx + ax*bw + ay*bz - az*by,
        aw*by - ax*bz + ay*bw + az*bx,
        aw*bz + ax*by - ay*bx + az*bw,
        aw*bw - ax*bx - ay*by - az*bz,
    ]


def rpy(r, p, y):
    cr, sr = math.cos(r/2), math.sin(r/2)
    cp, sp = math.cos(p/2), math.sin(p/2)
    cy, sy = math.cos(y/2), math.sin(y/2)
    return [sr*cp*cy - cr*sp*sy, cr*sp*cy + sr*cp*sy,
            cr*cp*sy - sr*sp*cy, cr*cp*cy + sr*sp*sy]


def main():
    rclpy.init()
    n = rclpy.create_node("grasp_ik_probe")
    c = n.create_client(GetPositionIK, "/compute_ik")
    c.wait_for_service(timeout_sec=10)

    OBJ = (0.16, 0.0, 0.06)   # cylinder centre

    def ik(pos, quat, label):
        r = GetPositionIK.Request()
        k = PositionIKRequest()
        k.group_name = "arm_group"
        k.ik_link_name = "arm5"
        k.timeout.sec = 1
        ps = PoseStamped()
        ps.header.frame_id = "base_link"
        ps.pose.position.x, ps.pose.position.y, ps.pose.position.z = pos
        ps.pose.orientation.x, ps.pose.orientation.y = quat[0], quat[1]
        ps.pose.orientation.z, ps.pose.orientation.w = quat[2], quat[3]
        k.pose_stamped = ps
        r.ik_request = k
        f = c.call_async(r)
        rclpy.spin_until_future_complete(n, f, timeout_sec=8)
        code = f.result().error_code.val if f.result() else None
        js = f.result().solution.joint_state if f.result() else None
        sol = [round(p, 3) for p in js.position[:5]] if (js and code == 1) else None
        print(f"{label}: code={code} {'OK' if code==1 else 'FAIL'} sol={sol}")
        return code == 1

    # Grasp-generator style: approach the object from several orientations.
    # Sample yaw about vertical and pitch of the approach.
    solved = 0
    for yaw in [0, 45, 90, 135, 180]:
        for pitch in [90, 70, 50, 110]:
            q = rpy(0.0, math.radians(pitch), math.radians(yaw))
            if ik(OBJ, q, f"grasp yaw={yaw} pitch={pitch}"):
                solved += 1
    print(f"--- solved {solved} grasp-style poses ---")
    n.destroy_node()
    rclpy.shutdown()


if __name__ == "__main__":
    main()
