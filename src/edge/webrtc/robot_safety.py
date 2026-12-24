"""Robot-side motion safety layer (runs on the robot, independent of the cloud).

The cloud agent already refuses unsafe wheel moves, but the robot executes any well-formed
command it receives (agent, viewer joystick, MoveIt, a bad release). This module is the last
line of defence and is enforced on EVERY velocity command the executor publishes:

  * Lidar gate: a translation (forward / backward / strafe) is refused, and a motion in
    progress is stopped, when the clearance from the robot's body edge in the swept
    corridor is below ``stop_margin_m + |v| * stop_time_s``. Uses the robot's own
    /scan0 + /scan1 (fused in base_link exactly like the cloud gate), not the cloud's
    copy, so it works with no network and reacts within one scan.
  * Fail closed: no scan, or a scan older than ``scan_max_age_s``, blocks translation.
  * Speed limits: every command is clamped to ``max_linear_mps`` / ``max_angular_rps``.
  * Dead man: an open-ended joystick drive stops unless it is refreshed within
    ``deadman_s``; any motion stops when MQTT disconnects; a non-zero command that is not
    re-published within ``stale_cmd_s`` (a crashed control thread) is zeroed.

In-place turns are not lidar-gated (no translation), the same rule as the cloud gate.

Pure Python (no ROS imports) so it can be unit-tested offline: test_robot_safety.py.
Configuration: defaults below, overridden by /etc/auto-heal/robot_safety.json if present.
"""
import json
import math
import os
import threading
import time

CONFIG_PATH = os.environ.get("AUTO_HEAL_SAFETY_CONFIG", "/etc/auto-heal/robot_safety.json")

DEFAULTS = {
    "lidar_gate": True,        # False disables the lidar gate (logged loudly at start-up)
    "stop_margin_m": 0.015,    # minimum clearance from the body edge, at zero speed
    "stop_time_s": 0.25,       # + |v| x this: distance covered while the stop takes effect
    "scan_max_age_s": 1.0,     # older scans do not count (lidars publish at ~10 Hz)
    "max_linear_mps": 0.20,    # hard cap on |vx| and |vy| (executor uses <= 0.15)
    "max_angular_rps": 1.0,    # hard cap on |wz| (executor uses <= 0.6)
    "deadman_s": 1.0,          # open-ended joystick drive must be refreshed within this
    "stale_cmd_s": 2.5,        # a non-zero command not re-published within this is zeroed
}

# Robot geometry, kept in sync with the cloud gate (src/cloud/agentic/app.py) and
# resources/M3Pro/urdf/M3Pro.urdf.
MOUNTS = {
    "scan0": {"x": -0.11617, "y": 0.09156, "yaw": 0.0},   # rear-left lidar
    "scan1": {"x": 0.10766, "y": -0.09078, "yaw": 0.0},   # front-right lidar
}
FOOT_FRONT = 0.135
FOOT_REAR = -0.14
FOOT_HALF_W = 0.125
CORRIDOR_PAD = 0.02
SHADOW_MIN_RUN = 3
SHADOW_NEIGHBOUR_MAX_M = 1.0
LINEAR_EPS = 1e-3


def load_config(path=CONFIG_PATH):
    cfg = dict(DEFAULTS)
    try:
        with open(path) as f:
            user = json.load(f)
        for k, v in user.items():
            if k in DEFAULTS:
                cfg[k] = type(DEFAULTS[k])(v)
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        print(f"SAFETY: ignoring unreadable {path}: {e}", flush=True)
    return cfg


def _valid(v):
    return isinstance(v, (int, float)) and math.isfinite(v) and 0.05 < v <= 3.0


def _no_return(v):
    return (not isinstance(v, (int, float))) or math.isnan(v) or v <= 0.0


def scan_points(ranges, angle_min, angle_inc, mount):
    """Base-frame points (x, y) of one scan, robot body removed. A run of >= 3 no-return
    samples next to a return within 1 m is treated as an object at that range (dark
    surfaces return 0), as in the cloud gate."""
    n = len(ranges)
    eff = [float(v) if _valid(v) else None for v in ranges]
    i = 0
    while i < n:
        if _no_return(ranges[i]):
            j = i
            while j < n and _no_return(ranges[j]):
                j += 1
            if j - i >= SHADOW_MIN_RUN:
                nbrs = [float(ranges[k]) for k in (i - 1, j) if 0 <= k < n and _valid(ranges[k])]
                near = [x for x in nbrs if x <= SHADOW_NEIGHBOUR_MAX_M]
                if near:
                    for k in range(i, j):
                        eff[k] = min(near)
            i = j
        else:
            i += 1
    c, s = math.cos(mount["yaw"]), math.sin(mount["yaw"])
    pts = []
    for i, r in enumerate(eff):
        if r is None:
            continue
        th = angle_min + i * angle_inc
        xs, ys = r * math.cos(th), r * math.sin(th)
        xb = c * xs - s * ys + mount["x"]
        yb = s * xs + c * ys + mount["y"]
        if FOOT_REAR <= xb <= FOOT_FRONT and abs(yb) <= FOOT_HALF_W:
            continue                       # the robot's own body
        pts.append((xb, yb))
    return pts


def clearances(points):
    """Clearance (m) from the body edge in each swept corridor: front, rear, left, right."""
    out = {"front": 99.0, "rear": 99.0, "left": 99.0, "right": 99.0}
    pad = CORRIDOR_PAD
    for xb, yb in points:
        if abs(yb) <= FOOT_HALF_W + pad:
            if xb > FOOT_FRONT:
                out["front"] = min(out["front"], xb - FOOT_FRONT)
            elif xb < FOOT_REAR:
                out["rear"] = min(out["rear"], FOOT_REAR - xb)
        if FOOT_REAR - pad <= xb <= FOOT_FRONT + pad:
            if yb > FOOT_HALF_W:
                out["left"] = min(out["left"], yb - FOOT_HALF_W)
            elif yb < -FOOT_HALF_W:
                out["right"] = min(out["right"], -yb - FOOT_HALF_W)
    return out


def clamp_twist(vx, vy, wz, cfg):
    lm, am = cfg["max_linear_mps"], cfg["max_angular_rps"]
    return (max(-lm, min(lm, vx)), max(-lm, min(lm, vy)), max(-am, min(am, wz)))


def translation_block_reason(vx, vy, clear, cfg):
    """None if the translation (vx, vy) is allowed by `clear` (from clearances), else a reason."""
    checks = []
    if vx > LINEAR_EPS:
        checks.append(("front", abs(vx)))
    elif vx < -LINEAR_EPS:
        checks.append(("rear", abs(vx)))
    if vy > LINEAR_EPS:
        checks.append(("left", abs(vy)))
    elif vy < -LINEAR_EPS:
        checks.append(("right", abs(vy)))
    for side, speed in checks:
        need = cfg["stop_margin_m"] + speed * cfg["stop_time_s"]
        have = clear.get(side, 0.0)
        if have <= need:
            return f"obstacle {side}: clearance {have:.3f} m <= {need:.3f} m needed at {speed:.2f} m/s"
    return None


class MotionGuard:
    """Holds the latest lidar scans and decides whether a velocity command may run."""

    def __init__(self, cfg=None, clock=time.time):
        self.cfg = cfg or load_config()
        self.clock = clock
        self._lock = threading.Lock()
        self._scans = {}          # sensor -> (points, t)

    def update_scan(self, sensor, ranges, angle_min, angle_inc, t=None):
        if sensor not in MOUNTS:
            return
        pts = scan_points(list(ranges), angle_min, angle_inc, MOUNTS[sensor])
        with self._lock:
            self._scans[sensor] = (pts, self.clock() if t is None else t)

    def current_clearances(self):
        """(clearances dict, None) or (None, reason) when lidar data is missing or stale."""
        now = self.clock()
        with self._lock:
            scans = dict(self._scans)
        pts = []
        for sensor in MOUNTS:
            if sensor not in scans:
                return None, f"no {sensor} scan received"
            p, t = scans[sensor]
            age = now - t
            if age > self.cfg["scan_max_age_s"]:
                return None, f"{sensor} scan is {age:.1f} s old"
            pts.extend(p)
        return clearances(pts), None

    def check(self, vx, vy, wz):
        """Return (vx, vy, wz, block_reason). Speeds are clamped; a blocked translation
        returns zeros and the reason. Turns and stops always pass."""
        vx, vy, wz = clamp_twist(vx, vy, wz, self.cfg)
        if abs(vx) <= LINEAR_EPS and abs(vy) <= LINEAR_EPS:
            return vx, vy, wz, None
        if not self.cfg["lidar_gate"]:
            return vx, vy, wz, None
        clear, err = self.current_clearances()
        if err:
            return 0.0, 0.0, 0.0, f"lidar unavailable ({err}); translation refused"
        reason = translation_block_reason(vx, vy, clear, self.cfg)
        if reason:
            return 0.0, 0.0, 0.0, reason
        return vx, vy, wz, None
