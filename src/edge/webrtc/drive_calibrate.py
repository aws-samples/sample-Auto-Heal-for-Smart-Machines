#!/usr/bin/env python3
"""Supervised calibration helper for the robot's closed-loop drive (drive_to).

Sends ONE measured move to the robot over IoT (auto-heal/control/drive with
distance_mm / angle_deg + command_id), waits for its auto-heal/drive/status (via the
auto-heal-command-status DynamoDB table), and for forward/backward moves measures the
camera depth to a flat target straight ahead before and after, giving a truth for the
distance independent of odometry. Strafe and turn truth comes from a tape measure.

Run with someone watching the robot, with clear floor around it (no lidar gate here).

  drive_calibrate.py depth                      # depth to the flat target ahead
  drive_calibrate.py move forward 200           # mm
  drive_calibrate.py move turn_left 90          # deg
  drive_calibrate.py stop

Env: AWS profile/region for the robot's backend (e.g. AWS_PROFILE=ah AWS_DEFAULT_REGION=us-east-1).
"""
import json
import statistics
import sys
import time
import uuid

import boto3

TABLE = "auto-heal-command-status"
TURNS = ("turn_left", "turn_right")
# Depth camera intrinsics (640x480, same as the front colour camera: _CAM_FX in app.py).
FY = 477.57
CY = 240.0
LAST_FIT = {}

iot = boto3.client("iot")
ep = iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
data = boto3.client("iot-data", endpoint_url=f"https://{ep}")
ddb = boto3.client("dynamodb")


def _wait(cid, timeout):
    t_end = time.time() + timeout
    while time.time() < t_end:
        r = ddb.get_item(TableName=TABLE, Key={"command_id": {"S": cid}}, ConsistentRead=True)
        if "Item" in r:
            return {k: list(v.values())[0] for k, v in r["Item"].items()}
        time.sleep(0.25)
    return None


def depth_mm(samples=3):
    """Horizontal distance (mm) from the camera to a flat VERTICAL target ahead.

    The camera is pitched down in the travel pose, so a raw depth value on the target is
    not the horizontal distance, and centre pixels can land on the floor below it. Fit the
    plane instead: for a vertical face at horizontal distance D seen by a camera pitched
    down by theta, 1/z = (cos(theta) - sin(theta) * v') / D at normalised image row
    v' = (v - CY) / FY (any column). Fit 1/z = a + b*v' over the face rows (dropping the
    floor / background with a residual check): D = 1/sqrt(a^2 + b^2), theta = atan(-b/a)."""
    rows = list(range(20, 480, 20))
    cols = (240, 280, 320, 360, 400)
    pts = [[x, y] for y in rows for x in cols]
    fits = []
    for _ in range(samples):
        rid = uuid.uuid4().hex
        data.publish(topic="auto-heal/depth/request", qos=0,
                     payload=json.dumps({"request_id": rid, "points": pts}))
        st = _wait(rid, 5)
        if not (st and st.get("points")):
            continue
        z = [float(p["M"]["depth_m"]["N"]) for p in st["points"]]
        med = []
        for i, y in enumerate(rows):
            row = [v for v in z[i * len(cols):(i + 1) * len(cols)] if v > 0]
            med.append((y, statistics.median(row)) if len(row) >= 3 else (y, None))
        # The face rows are ABOVE the box base: down the image, depth rises along the
        # (pitched) face and falls along the floor, so the base is the deepest row.
        valid = [m for m in med if m[1] is not None]
        if not valid:
            continue
        base_y = max(valid, key=lambda m: m[1])[0]
        obs = [((y - CY) / FY, 1.0 / d) for y, d in valid if y <= base_y - 20]
        fit = _fit_face(obs)
        if fit:
            fits.append(fit)
        time.sleep(0.3)
    if not fits:
        return None
    global LAST_FIT
    LAST_FIT = {"tilt_deg": round(statistics.median(f[1] for f in fits), 1),
                "rows_used": min(f[2] for f in fits)}
    return round(statistics.median(f[0] for f in fits) * 1000, 1)


def _fit_face(obs):
    """Least-squares 1/z = a + b*v'; drop the worst-fitting row while its residual is
    > 3 % (floor / background rows), keep >= 4 rows. Returns (D m, tilt deg, rows)."""
    import math
    obs = list(obs)
    while len(obs) >= 3:
        n = len(obs)
        mx = sum(o[0] for o in obs) / n
        my = sum(o[1] for o in obs) / n
        sxx = sum((o[0] - mx) ** 2 for o in obs)
        if sxx <= 0:
            return None
        b = sum((o[0] - mx) * (o[1] - my) for o in obs) / sxx
        a = my - b * mx
        res = [abs(o[1] - (a + b * o[0])) / o[1] for o in obs]
        worst = max(range(n), key=lambda i: res[i])
        if res[worst] <= 0.03:
            return 1.0 / math.hypot(a, b), math.degrees(math.atan2(-b, a)), n
        obs.pop(worst)
    return None


def move(direction, value):
    cid = uuid.uuid4().hex
    payload = {"direction": direction, "command_id": cid}
    payload["angle_deg" if direction in TURNS else "distance_mm"] = float(value)
    before = depth_mm() if direction in ("forward", "backward") else None
    data.publish(topic="auto-heal/control/drive", qos=1, payload=json.dumps(payload))
    st = _wait(cid, 40)
    if st is None:
        data.publish(topic="auto-heal/control/drive", qos=1, payload=json.dumps({"direction": "stop"}))
        print(json.dumps({"error": "no status; stop sent", "command_id": cid}))
        return
    time.sleep(0.5)
    out = {k: st.get(k) for k in ("status", "reason", "target_mm", "achieved_mm", "error_mm",
                                  "target_deg", "achieved_deg", "error_deg", "odom_fwd_mm",
                                  "odom_left_mm", "odom_yaw_deg", "imu_yaw_deg", "yaw_source",
                                  "duration_ms") if st.get(k) is not None}
    if before is not None:
        after = depth_mm()
        out["depth_before_mm"], out["depth_after_mm"] = before, after
        if after is not None:
            out["depth_truth_mm"] = round(before - after if direction == "forward" else after - before, 1)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "depth":
        print(json.dumps({"depth_mm": depth_mm()}))
    elif cmd == "move" and len(sys.argv) == 4:
        move(sys.argv[2], sys.argv[3])
    elif cmd == "stop":
        data.publish(topic="auto-heal/control/drive", qos=1, payload=json.dumps({"direction": "stop"}))
        print("stop sent")
    else:
        print(__doc__)
