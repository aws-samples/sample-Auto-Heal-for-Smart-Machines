#!/usr/bin/env python3
"""Find collision-free arm configs and their FK eef, using MoveGroup planning.

The arm reaches upward; the 'grasp' config was self-colliding (99999). This
plans (plan-only) from home to a set of candidate configs and reports which
succeed and where the eef ends up, so we can choose a reachable, collision-free
grasp/place pose.
"""
import math, threading
import rclpy
from rclpy.action import ActionClient
from moveit_msgs.action import MoveGroup
from moveit_msgs.msg import Constraints, JointConstraint, RobotState
from moveit_msgs.srv import GetPositionFK
from sensor_msgs.msg import JointState

ARM = ["arm1_Joint", "arm2_Joint", "arm3_Joint", "arm4_Joiint", "arm5_Joint"]


def main():
    rclpy.init()
    n = rclpy.create_node("valid_probe")
    mg = ActionClient(n, MoveGroup, "/move_action")
    mg.wait_for_server(timeout_sec=15)
    fk = n.create_client(GetPositionFK, "/compute_fk")
    fk.wait_for_service(timeout_sec=10)
    ex = rclpy.executors.MultiThreadedExecutor(); ex.add_node(n)
    threading.Thread(target=ex.spin, daemon=True).start()

    def do_fk(cfg):
        req = GetPositionFK.Request()
        req.header.frame_id = "base_link"
        req.fk_link_names = ["arm5"]
        js = JointState(); js.name = ARM; js.position = [float(v) for v in cfg]
        req.robot_state.joint_state = js
        f = fk.call_async(req)
        for _ in range(50):
            if f.done(): break
            import time; time.sleep(0.05)
        r = f.result()
        if r and r.pose_stamped:
            p = r.pose_stamped[0].pose.position
            return (round(p.x,3), round(p.y,3), round(p.z,3))
        return None

    def plan(seed, cfg):
        goal = MoveGroup.Goal(); r = goal.request
        r.group_name = "arm_group"; r.num_planning_attempts = 3; r.allowed_planning_time = 2.0
        c = Constraints()
        for jn, val in zip(ARM, cfg):
            jc = JointConstraint(); jc.joint_name = jn; jc.position = float(val)
            jc.tolerance_above = 0.01; jc.tolerance_below = 0.01; jc.weight = 1.0
            c.joint_constraints.append(jc)
        r.goal_constraints.append(c)
        rs = RobotState(); js = JointState(); js.name = ARM; js.position=[float(v) for v in seed]
        rs.joint_state = js; r.start_state = rs
        goal.planning_options.plan_only = True
        done = threading.Event(); holder=[None]
        def on_res(rf): holder[0]=rf.result().result; done.set()
        def on_goal(f):
            gh=f.result()
            if not gh.accepted: done.set(); return
            gh.get_result_async().add_done_callback(on_res)
        mg.send_goal_async(goal).add_done_callback(on_goal)
        if not done.wait(timeout=8): return None
        return holder[0].error_code.val if holder[0] else None

    d = math.radians
    home = [0,0,0,0,0]
    # Sweep forward-reaching configs (arm2 negative tilts forward/down).
    print("cfg (deg j2,j3) -> plan_code, fk_eef")
    good = []
    for j2 in [-30,-45,-60,-75,-90]:
        for j3 in [-15,-30,-45,-60]:
            cfg=[0,d(j2),d(j3),0,0]
            code=plan(home,cfg)
            eef=do_fk(cfg)
            ok = code==1
            print(f"  j2={j2:>4} j3={j3:>4} -> code={code} {'OK' if ok else ''} eef={eef}")
            if ok: good.append((j2,j3,eef))
    print("--- collision-free candidates ---")
    for j2,j3,eef in good:
        print(f"  j2={j2} j3={j3} eef={eef}")
    n.destroy_node(); rclpy.shutdown()


if __name__ == "__main__":
    main()
