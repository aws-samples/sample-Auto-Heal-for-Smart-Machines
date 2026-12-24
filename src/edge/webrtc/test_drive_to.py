"""Offline tests for the closed-loop drive (drive_to) in gst_webrtc_master.py.

Extracts drive_profile_speed / _wrap_pi and the RobotNode drive methods from the source
(the module needs ROS + GStreamer to import) and runs _drive_to against a simulated
mecanum base: odometry at ~11 Hz, 0.1 s actuation lag, and coasting after the stop.

    python3 src/edge/webrtc/test_drive_to.py
"""
import ast
import math
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from source_extract import load_statements  # noqa: E402

SRC = os.path.join(os.path.dirname(__file__), "gst_webrtc_master.py")
tree = ast.parse(open(SRC).read())

nodes = []
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in ("drive_profile_speed", "_wrap_pi"):
        nodes.append(node)
    if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "DRIVE_CAL_DEFAULTS" for t in node.targets):
        nodes.append(node)

# RobotNode is defined inside a function; pull the methods + class constants we need.
WANT = {"_drive_to", "handle_drive", "_drive_timed", "_safety_tick"}
CONSTS = {"_LINEAR_AXES", "_TURN_SIGN", "DRIVE_MAX_MM", "DRIVE_MAX_DEG"}
method_names, const_names = [], []
for n in ast.walk(tree):
    if isinstance(n, ast.ClassDef) and n.name == "RobotNode":
        for b in n.body:
            if isinstance(b, ast.FunctionDef) and b.name in WANT:
                nodes.append(b)
                method_names.append(b.name)
            if isinstance(b, ast.Assign) and b.targets[0].id in CONSTS:
                nodes.append(b)
                const_names.append(b.targets[0].id)

ns = load_statements(nodes, {"math": math, "time": time, "threading": threading,
                             "json": __import__("json"), "os": os}, name="drive_to", source_path=SRC)
methods = {name: ns[name] for name in method_names}
consts = {name: ns[name] for name in const_names}


class SimBase:
    """Kinematic base: commanded body velocity applied after `lag` s, first-order
    response (tau), and `slip` scaling of real motion vs commanded. Odom reports the
    TRUE pose divided by odom_err (odom_err > 1: odometry under-reports)."""

    def __init__(self, lag=0.15, tau=0.08, odom_err=1.0, stuck=False, imu_ok=True):
        self.x = self.y = self.yaw = 0.0
        self.cmd = (0.0, 0.0, 0.0)
        self.vel = [0.0, 0.0, 0.0]
        self.q = []
        self.lag, self.tau, self.odom_err, self.stuck = lag, tau, odom_err, stuck
        self.imu_yaw = 0.0
        self.imu_ok = imu_ok
        self.odom = (0.0, 0.0, 0.0, time.time())
        self.run = True
        threading.Thread(target=self._loop, daemon=True).start()

    def set_cmd(self, vx, vy, wz):
        self.q.append((time.time() + self.lag, (vx, vy, wz)))

    def _loop(self):
        last, last_odom = time.time(), 0.0
        while self.run:
            now = time.time()
            dt = now - last
            last = now
            while self.q and self.q[0][0] <= now:
                self.cmd = self.q.pop(0)[1]
            for i in range(3):
                tgt = 0.0 if self.stuck else self.cmd[i]
                self.vel[i] += (tgt - self.vel[i]) * min(1.0, dt / self.tau)
            c, s = math.cos(self.yaw), math.sin(self.yaw)
            self.x += (c * self.vel[0] - s * self.vel[1]) * dt
            self.y += (s * self.vel[0] + c * self.vel[1]) * dt
            self.yaw += self.vel[2] * dt
            self.imu_yaw += self.vel[2] * dt
            if now - last_odom >= 0.09:              # ~11 Hz odom
                e = self.odom_err
                self.odom = (self.x / e, self.y / e, self.yaw / e, now)
                last_odom = now
            time.sleep(0.005)


class FakeMqtt:
    def __init__(self):
        self.msgs = []

    def publish(self, topic, payload):
        self.msgs.append((topic, payload))


class FakeCmdVel:
    """Stands in for GuardedCmdVel: records safety stops; `block` simulates the guard."""

    def __init__(self, sim):
        self.sim = sim
        self.last_block = None
        self.last_nonzero = None

    def blocked_since(self, t0):
        b = self.last_block
        return b[1] if b and b[0] >= t0 else None

    def stop(self, reason):
        self.sim.set_cmd(0, 0, 0)
        self.last_nonzero = None
        self.last_block = (time.time(), reason)


class FakeGuard:
    cfg = {"deadman_s": 1.0, "stale_cmd_s": 2.5}

    def __init__(self):
        self.reason = None

    def check(self, vx, vy, wz):
        return (0, 0, 0, self.reason) if self.reason else (vx, vy, wz, None)


class FakeNode:
    def __init__(self, sim, **cal):
        self.sim = sim
        self.drive_cal = {**ns["DRIVE_CAL_DEFAULTS"], **cal}
        self.mqtt = FakeMqtt()
        self._drive_cancel = threading.Event()
        self._drive_timer = None
        self._drive_thread = None
        self.legacy = []
        self.cmd_vel_pub = FakeCmdVel(sim)
        self.safety = FakeGuard()
        self._joystick_until = None
        for k, v in consts.items():
            setattr(self, k, v)

    def _ensure_safe_to_drive(self, reason=""):
        return False

    def _pose_snapshot(self):
        x, y, yaw, t = self.sim.odom
        return {"x": x, "y": y, "yaw_odom": yaw, "t": t,
                "yaw_imu": self.sim.imu_yaw if self.sim.imu_ok else None}

    def _publish_twist(self, vx=0.0, vy=0.0, wz=0.0):
        self.sim.set_cmd(vx, vy, wz)

    def execute_drive(self, direction):
        self.legacy.append(direction)
        v = {"forward": (0.15, 0, 0), "stop": (0, 0, 0)}.get(direction, (0, 0, 0))
        self.sim.set_cmd(*v)

    _drive_to = methods["_drive_to"]
    handle_drive = methods["handle_drive"]
    _drive_timed = methods["_drive_timed"]
    _safety_tick = methods["_safety_tick"]


def run(direction, dist=0, ang=0, sim=None, **cal):
    sim = sim or SimBase()
    n = FakeNode(sim, **cal)
    n._drive_to(direction, dist, ang, "cid-1", 1, threading.Event())
    sim.run = False
    assert n.mqtt.msgs and n.mqtt.msgs[-1][0] == "auto-heal/drive/status"
    return n.mqtt.msgs[-1][1], sim


def check(name, cond, info):
    print(("PASS " if cond else "FAIL ") + name + "  " + str(info))
    return cond


ok = True
# Pure speed profile
f = ns["drive_profile_speed"]
ok &= check("profile: zero when arrived", f(0, 0.1, 0.1, 0.03, 0.25, 1) == 0.0, "")
ok &= check("profile: starts at vmin", abs(f(0.2, 0, 0.1, 0.03, 0.25, 0) - 0.03) < 1e-9, "")
ok &= check("profile: cruises at vmax", abs(f(0.5, 0.1, 0.1, 0.03, 0.25, 5) - 0.1) < 1e-9, "")
ok &= check("profile: creeps inside the creep zone", f(0.010, 0.2, 0.1, 0.03, 0.25, 5, 0.015) == 0.03, "")
ok &= check("profile: brakes before the creep zone", 0.03 < f(0.020, 0.2, 0.1, 0.03, 0.25, 5, 0.015) < 0.1, "")

for d in (30, 100, 200):
    r, s = run("forward", dist=d)
    true_mm = s.x * 1000
    ok &= check(f"forward {d} mm", r["status"] == "drive_complete" and abs(true_mm - d) <= 6,
                {k: r.get(k) for k in ("status", "achieved_mm", "error_mm", "duration_ms")} | {"true_mm": round(true_mm, 1)})

r, s = run("left", dist=100)
ok &= check("strafe left 100 mm", r["status"] == "drive_complete" and abs(s.y * 1000 - 100) <= 6 and abs(s.x) < 0.003,
            {"achieved": r.get("achieved_mm"), "true_y": round(s.y * 1000, 1)})

r, s = run("backward", dist=60)
ok &= check("backward 60 mm", r["status"] == "drive_complete" and abs(-s.x * 1000 - 60) <= 6,
            {"achieved": r.get("achieved_mm"), "true": round(-s.x * 1000, 1)})

for src in ("odom", "imu"):
    r, s = run("turn_left", ang=90, yaw_source=src)
    ok &= check(f"turn_left 90 deg ({src})", r["status"] == "drive_complete" and abs(math.degrees(s.yaw) - 90) <= 3,
                {"achieved": r.get("achieved_deg"), "true": round(math.degrees(s.yaw), 1), "src": r.get("yaw_source")})
r, s = run("turn_right", ang=30)
ok &= check("turn_right 30 deg", abs(-math.degrees(s.yaw) - 30) <= 3, {"true": round(math.degrees(s.yaw), 1)})

# Calibration scale: odometry under-reports by 20 % (odom_err 1.2) -> scale_x 1.2 corrects it.
r, s = run("forward", dist=150, sim=SimBase(odom_err=1.2), scale_x=1.2)
ok &= check("scale_x corrects under-reporting odom", abs(s.x * 1000 - 150) <= 7, {"true": round(s.x * 1000, 1)})
r, s = run("forward", dist=150, sim=SimBase(odom_err=1.2))
ok &= check("uncalibrated overshoots by the odom error (expected)", s.x * 1000 > 170, {"true": round(s.x * 1000, 1)})

# Stall: wheels don't move -> drive_stalled, quickly, and the base is stopped.
t0 = time.time()
r, s = run("forward", dist=200, sim=SimBase(stuck=True))
ok &= check("stall detected", r["status"] == "drive_stalled" and time.time() - t0 < 4, {"status": r["status"], "s": round(time.time() - t0, 1)})

# Invalid input refused without motion
r, s = run("forward", dist=5000)
ok &= check("refuses > 1000 mm", r["status"] == "drive_failed" and abs(s.x) < 1e-6, r.get("reason"))
r, s = run("spin", ang=10)
ok &= check("refuses unknown direction", r["status"] == "drive_failed", r.get("reason"))

# Cancel via a 'stop' through handle_drive mid-move
sim = SimBase()
n = FakeNode(sim)
n.handle_drive({"direction": "forward", "distance_mm": 400, "command_id": "c2", "rx_ms": 1})
time.sleep(1.2)
n.handle_drive({"direction": "stop"})
n._drive_thread.join(3)
time.sleep(0.4)
st = [p for t, p in n.mqtt.msgs if p.get("command_id") == "c2"]
x_after = sim.x
time.sleep(0.5)
ok &= check("stop cancels drive_to", st and st[-1]["status"] == "drive_cancelled" and abs(sim.x - x_after) < 0.002,
            {"status": st[-1]["status"] if st else None, "moved_mm": round(x_after * 1000, 1)})
sim.run = False

# Timed drive is stopped BY THE ROBOT after duration_ms (no cloud stop needed)
sim = SimBase()
n = FakeNode(sim)
n.handle_drive({"direction": "forward", "duration_ms": 200, "command_id": "c3", "rx_ms": 1})
time.sleep(1.2)
ok &= check("timed drive robot-enforced", n.legacy[-1] == "stop" and sim.x * 1000 < 60,
            {"moved_mm": round(sim.x * 1000, 1), "status": n.mqtt.msgs[-1][1]["status"] if n.mqtt.msgs else None})
sim.run = False

# Robot-side safety stop during a closed-loop move -> drive_blocked, base stops
sim = SimBase()
n = FakeNode(sim)
n.handle_drive({"direction": "forward", "distance_mm": 400, "command_id": "c4", "rx_ms": 1})
time.sleep(1.0)
n.cmd_vel_pub.stop("obstacle front: clearance 0.020 m <= 0.040 m needed at 0.10 m/s")
n._drive_thread.join(3)
st = [p for t, p in n.mqtt.msgs if p.get("command_id") == "c4"]
ok &= check("safety stop ends drive_to as drive_blocked",
            st and st[-1]["status"] == "drive_blocked" and "robot safety stop" in st[-1].get("reason", ""),
            {"status": st[-1]["status"] if st else None, "reason": st[-1].get("reason") if st else None})
sim.run = False

# Dead man: an open-ended joystick drive stops when it is not refreshed
sim = SimBase()
n = FakeNode(sim)
n.mqtt.connected = True
n.handle_drive({"direction": "forward"})
n.cmd_vel_pub.last_nonzero = (0.15, 0, 0, time.time())
n._safety_tick()
moving_ok = n.cmd_vel_pub.last_block is None
n._joystick_until = time.time() - 0.01          # deadline passed (no refresh within deadman_s)
n._safety_tick()
ok &= check("joystick dead man stops an unrefreshed drive",
            moving_ok and n.cmd_vel_pub.last_block and "dead man" in n.cmd_vel_pub.last_block[1], n.cmd_vel_pub.last_block)
# MQTT loss stops motion
n.cmd_vel_pub.last_nonzero = (0.15, 0, 0, time.time())
n._joystick_until = None
n.mqtt.connected = False
n._safety_tick()
ok &= check("MQTT disconnect stops motion", "MQTT disconnected" in n.cmd_vel_pub.last_block[1], n.cmd_vel_pub.last_block)
# Stale command (crashed control thread)
n.mqtt.connected = True
n.cmd_vel_pub.last_nonzero = (0.15, 0, 0, time.time() - 3.0)
n._safety_tick()
ok &= check("stale non-zero command is zeroed", "stale velocity" in n.cmd_vel_pub.last_block[1], n.cmd_vel_pub.last_block)
# Lidar re-check of the motion in progress
n.cmd_vel_pub.last_nonzero = (0.15, 0, 0, time.time())
n.safety.reason = "obstacle front: clearance 0.010 m <= 0.052 m needed at 0.15 m/s"
n._safety_tick()
ok &= check("motion in progress stopped when the lidar shows an obstacle", "obstacle front" in n.cmd_vel_pub.last_block[1],
            n.cmd_vel_pub.last_block)
sim.run = False

print("\nALL PASS" if ok else "\nSOME FAILED")
raise SystemExit(0 if ok else 1)
