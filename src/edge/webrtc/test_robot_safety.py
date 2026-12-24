"""Offline tests for robot_safety.py: python3 src/edge/webrtc/test_robot_safety.py"""
import math
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import robot_safety as rs  # noqa: E402

N = 720
INC = 2 * math.pi / N


def empty_scan():
    return [float("inf")] * N


def scan_with_point(sensor, x_base, y_base, width=3):
    """A scan from `sensor` with a return at base-frame (x_base, y_base)."""
    m = rs.MOUNTS[sensor]
    dx, dy = x_base - m["x"], y_base - m["y"]
    r, th = math.hypot(dx, dy), math.atan2(dy, dx)
    ranges = empty_scan()
    i0 = int(round((th + math.pi) / INC)) % N
    for k in range(-width, width + 1):
        ranges[(i0 + k) % N] = r
    return ranges


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def guard(cfg=None):
    c = Clock()
    g = rs.MotionGuard(cfg=dict(rs.DEFAULTS, **(cfg or {})), clock=c)
    return g, c


def feed(g, scan0=None, scan1=None):
    g.update_scan("scan0", scan0 or empty_scan(), -math.pi, INC)
    g.update_scan("scan1", scan1 or empty_scan(), -math.pi, INC)


PASS = 0


def check(name, cond):
    global PASS
    if not cond:
        raise AssertionError(name)
    PASS += 1
    print(f"  PASS  {name}")


def main():
    # Geometry: an object 10 cm in front of the bumper.
    g, c = guard()
    feed(g, scan1=scan_with_point("scan1", rs.FOOT_FRONT + 0.10, 0.0))
    clear, err = g.current_clearances()
    check("front clearance measured from the body edge", err is None and abs(clear["front"] - 0.10) < 0.01)
    check("rear clear when only the front is blocked", clear["rear"] > 1.0)

    # Forward at 0.15 m/s with 10 cm clearance: needs 0.015 + 0.0375 -> allowed.
    vx, vy, wz, why = g.check(0.15, 0, 0)
    check("forward allowed with 10 cm clearance", why is None and vx == 0.15)

    # Object 3 cm in front: blocked forward, backward allowed, turns allowed.
    feed(g, scan1=scan_with_point("scan1", rs.FOOT_FRONT + 0.03, 0.0))
    vx, vy, wz, why = g.check(0.15, 0, 0)
    check("forward blocked with 3 cm clearance at 0.15 m/s", why and vx == 0.0 and "front" in why)
    check("slow approach (0.03 m/s) still allowed at 3 cm", g.check(0.03, 0, 0)[3] is None)
    check("backward allowed when only the front is blocked", g.check(-0.15, 0, 0)[3] is None)
    check("in-place turn is not lidar-gated", g.check(0, 0, 0.5)[3] is None)
    check("stop always passes", g.check(0, 0, 0)[3] is None)

    # Strafe: object 2 cm to the right of the body.
    feed(g, scan1=scan_with_point("scan1", 0.0, -(rs.FOOT_HALF_W + 0.02)))
    check("strafe right blocked", "right" in (g.check(0, -0.15, 0)[3] or ""))
    check("strafe left allowed", g.check(0, 0.15, 0)[3] is None)

    # Rear: object 2 cm behind, seen by the rear-left lidar.
    feed(g, scan0=scan_with_point("scan0", rs.FOOT_REAR - 0.02, 0.0))
    check("backward blocked by an object behind", "rear" in (g.check(-0.1, 0, 0)[3] or ""))

    # The robot's own body is not an obstacle.
    feed(g, scan1=scan_with_point("scan1", 0.10, -0.05))
    check("returns inside the footprint are ignored", g.check(0.15, 0, 0)[3] is None)

    # Dark object: a run of no-return samples next to a near return becomes points at the
    # neighbour's range (dark faces return 0); the same run as "nothing in range" does not.
    m = rs.MOUNTS["scan1"]
    tx, ty = rs.FOOT_FRONT + 0.05, 0.0
    r = math.hypot(tx - m["x"], ty - m["y"])
    i0 = int(round((math.atan2(ty - m["y"], tx - m["x"]) + math.pi) / INC)) % N
    dark = empty_scan()
    dark[(i0 - 4) % N] = r
    for k in range(-3, 4):
        dark[(i0 + k) % N] = 0.0
    lit = list(dark)
    for k in range(-3, 4):
        lit[(i0 + k) % N] = float("inf")
    n_dark = len(rs.scan_points(dark, -math.pi, INC, m))
    n_lit = len(rs.scan_points(lit, -math.pi, INC, m))
    check("no-return run next to a near return is filled in as an obstacle", n_dark == n_lit + 7)
    short = list(dark)
    short[(i0 + 1) % N] = float("inf")
    short[(i0 + 2) % N] = float("inf")
    short[(i0 + 3) % N] = float("inf")
    check("a remaining run of 3 is still filled (4 points)",
          len(rs.scan_points(short, -math.pi, INC, m)) == n_lit + 4)

    # Fail closed: missing or stale lidar blocks translation but not turns.
    g2, c2 = guard()
    check("no scan yet -> translation refused", "lidar unavailable" in (g2.check(0.1, 0, 0)[3] or ""))
    check("no scan yet -> turn still allowed", g2.check(0, 0, 0.5)[3] is None)
    feed(g2)
    check("fresh empty scans -> allowed", g2.check(0.1, 0, 0)[3] is None)
    c2.t += 1.5
    check("scan older than scan_max_age_s -> refused", "old" in (g2.check(0.1, 0, 0)[3] or ""))

    # Speed clamp.
    vx, vy, wz, why = guard()[0].check(0, 0, 5.0)
    check("angular speed clamped to max_angular_rps", wz == rs.DEFAULTS["max_angular_rps"])
    g3, _ = guard()
    feed(g3)
    check("linear speed clamped to max_linear_mps", g3.check(1.0, 0, 0)[0] == rs.DEFAULTS["max_linear_mps"])

    # Gate disabled by config: translation passes without lidar.
    g4, _ = guard({"lidar_gate": False})
    check("lidar_gate=false lets translation through", g4.check(0.1, 0, 0)[3] is None)

    # Config file override.
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        f.write('{"stop_margin_m": 0.05, "unknown_key": 1}')
    cfg = rs.load_config(f.name)
    os.unlink(f.name)
    check("config file overrides known keys only", cfg["stop_margin_m"] == 0.05 and "unknown_key" not in cfg)

    print(f"\npassed: {PASS}")


if __name__ == "__main__":
    main()
