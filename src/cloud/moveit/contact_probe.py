#!/usr/bin/env python3
"""Report which link pairs collide at ground-reaching arm configs.

Uses /check_state_validity to get contact details, so we know exactly what
prevents the arm from reaching a ground-level (z~0.05) cylinder.
"""
import math, threading, time
import rclpy
from moveit_msgs.srv import GetStateValidity, GetPositionFK
from moveit_msgs.msg import RobotState
from sensor_msgs.msg import JointState

ARM = ["arm1_Joint", "arm2_Joint", "arm3_Joint", "arm4_Joiint", "arm5_Joint"]


def main():
    rclpy.init()
    n = rclpy.create_node("contact_probe")
    sv = n.create_client(GetStateValidity, "/check_state_validity")
    fk = n.create_client(GetPositionFK, "/compute_fk")
    sv.wait_for_service(timeout_sec=10)
    fk.wait_for_service(timeout_sec=10)

    def do_fk(cfg):
        req = GetPositionFK.Request()
        req.header.frame_id = "base_link"; req.fk_link_names = ["arm5"]
        js = JointState(); js.name = ARM; js.position = [float(v) for v in cfg]
        req.robot_state.joint_state = js
        f = fk.call_async(req); rclpy.spin_until_future_complete(n, f, timeout_sec=8)
        if f.result() and f.result().pose_stamped:
            p = f.result().pose_stamped[0].pose.position
            return (round(p.x,3), round(p.y,3), round(p.z,3))
        return None

    def check(cfg):
        req = GetStateValidity.Request()
        req.group_name = "arm_group"
        rs = RobotState(); js = JointState(); js.name = ARM; js.position=[float(v) for v in cfg]
        rs.joint_state = js; req.robot_state = rs
        f = sv.call_async(req); rclpy.spin_until_future_complete(n, f, timeout_sec=8)
        r = f.result()
        if not r: return None
        contacts = []
        for c in r.contacts:
            contacts.append(f"{c.contact_body_1}<->{c.contact_body_2}")
        return r.valid, contacts

    d = math.radians
    # Configs progressively reaching lower/ground
    for j2, j3 in [(-75,-45),(-90,-45),(-90,-60),(-90,-75),(-75,-75)]:
        cfg = [0, d(j2), d(j3), 0, 0]
        eef = do_fk(cfg)
        res = check(cfg)
        if res is None:
            print(f"j2={j2} j3={j3} eef={eef}: no result")
            continue
        valid, contacts = res
        print(f"j2={j2} j3={j3} eef={eef} valid={valid} contacts={contacts[:6]}")

    # Place config: base rotated 35 deg, low reach
    for j1 in [0, 20, 35, 50]:
        cfg = [d(j1), d(-90), d(-75), 0, 0]
        eef = do_fk(cfg)
        res = check(cfg)
        v, c = res if res else (None, [])
        print(f"PLACE j1={j1} j2=-90 j3=-75 eef={eef} valid={v} contacts={c[:6]}")

    n.destroy_node(); rclpy.shutdown()


if __name__ == "__main__":
    main()
