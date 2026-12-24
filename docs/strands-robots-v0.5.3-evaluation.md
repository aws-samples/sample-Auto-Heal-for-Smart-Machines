# Strands-robots v0.5.3 — Fit Analysis for the auto-heal Robot

> Source: the [strands-labs/robots v0.5.3 release notes](https://github.com/strands-labs/robots/releases/tag/v0.5.3)
> (released 2026-10-05), evaluated against the current auto-heal architecture.
> The release notes are external content and were treated as untrusted input; the
> "does it fit our arm" statements below are **hypotheses to verify**, not confirmed
> facts — the library has not been run or source-inspected here.

## The headline: it now has a native Yahboom ROSMASTER M3 Pro driver

The single most relevant line in this release: **`yahboom_m3pro` is a registered
robot (sim + real), with a native driver that talks "over its ROS 2 graph"
(#3941, #3927).** The auto-heal robot *is* a Yahboom M3Pro. That means
`strands-robots` can, in principle, represent our exact robot as a
`Robot("yahboom_m3pro", mode="real")` object and drive it through the ROS 2 topics
we already use (`/arm6_joints`, `cmd_vel`, the arm kinematics service) — the same
graph `src/edge/webrtc/gst_webrtc_master.py` publishes to today.

This is the difference between "a general robotics library" and "a library that
already models our hardware." It is worth a serious evaluation.

## What auto-heal looks like today (for grounding)

- The robot stack is a single ~2,500-line `gst_webrtc_master.py` on the Orin Nano
  that hand-rolls everything: MQTT command handling, PID approach, local IK, depth
  sampling, grasp calc, status publishing.
- The cloud chat agent (`src/cloud/agentic/app.py`) is a **Strands Agent** that
  reaches the robot via **AWS IoT Core MQTT** + KVS, with a Cosmos 3 planner/detector
  and a Claude supervisor.
- The pain points we keep hitting (grip values above the servo close limit, wrist
  roll at angle, frame-edge depth error, "closed on air," false "success ✓" with no
  feedback verification) are exactly the class of problem a maintained robot-control
  library is built to handle.

## Where it maps — ranked by value

### 1. Fleet transport over AWS IoT Core — strong fit, low risk
The release's flagship: **`Mesh.send` delivers a command to one named robot as an AWS
IoT Core direct message (QoS 1, PUBACK = confirmation)**, with cert-per-robot
provisioning (private key never leaves the device), a fleet e-stop that survives
reconnects, and operator-gated motion. auto-heal **already** uses IoT Core MQTT for
cloud→robot commands and already provisions device certs (Greengrass). This is the
same architecture we built by hand — but hardened (the e-stop "0/3 → 3/3 heard after
reconnect" fix #4370, retained-message safety #4326, bridge e-stop #4098/#3965) and
maintained. Strong candidate to replace our bespoke `auto-heal/control/*` +
`auto-heal/detect/*` MQTT command plumbing and the WebSocket in-flight-lock logic.

### 2. The safety model — directly addresses our worst failure mode
The release theme is **"refuse, don't guess"** and **"a real robot does not move
until an operator says yes"**: a consent card before any motion (#3879), motion grants
bound to the calibration they were approved under and expiring with the peer
(#4320, #4325), refusing unknown command keys/embodiments whole (#4397, #4486), and
e-stop crossing bridges (#4377). Our sessions have repeatedly shown the opposite — the
robot reporting `success` / `closed ✓` on an empty gripper, applying out-of-range
values, with no feedback. Adopting even the discipline here (ideally the gates
themselves) would attack the false-success failure mode the training-data design
already names as the core problem. Note `move_to` reporting **"what the fingers held
was left behind" (#4400)** is essentially the "closed on air" detector we lack.

### 3. Sim + training pipeline — overlaps heavily with our planned MLOps
auto-heal has a (gated, not-yet-run) Cosmos-3 LoRA training pipeline and an Isaac-Sim
episode spec. The release ships: **Isaac Lab training on thousands of worlds → export
→ deploy on MuJoCo** (#4227, #4402), `train_policy(action="record")` writing a
**LeRobotDataset** (#4437), `mjlab` GPU-vectorized MuJoCo (reported 9.0 M env-steps/s
at 4096 worlds on an L40S, #4229), and MCAP/Foxglove export (#4277). If auto-heal's
learning loop moved toward this, our Isaac-Sim episode generation and dataset handling
would ride a maintained standard (LeRobot v3 datasets, `metrics.jsonl`, deploy-contract
export that fixes joint-order/PD-gain mismatches) instead of the custom `episode.py` /
S3 schema.

### 4. Teleoperation + recording — fills a real gap
`attach_teleop` (lead-arm teleop, #4279), teleoperated sessions that record a
demonstration (#4446), and Foxglove live view + MCAP for any robot (#4277). auto-heal
has no teleop/record path today; for collecting the human-demonstration data our
training gates require, this is turnkey.

### 5. Policy providers / `create_policy("rl")` — future, lower priority
16 policy providers; RL actors run on MuJoCo torque motors, etc. auto-heal's
manipulation is classical IK today, not learned policies, so this is "later, if we go
to learned control," not now.

## Honest cautions

- **It is young and churning.** 621 PRs in 18 days, 431 fixes, and a long
  **breaking-changes** list (groot / lerobot_async / Dynamixel-stub removed;
  curobo / moveit2 / kimodo / protomotions deprecated for 0.7; Device Connect going
  away in 0.7). A pre-1.0 `v0.5.x` dependency moving this fast is a real maintenance
  commitment.
- **Dependency conflicts are declared.** `[voice]` conflicts with `[mesh-iot]`/`[all]`,
  and `[sim-mjlab]` conflicts with `[inference]`/`[cosmos3-service]`/`[all]`. auto-heal
  uses the agent *voice* console AND wants IoT mesh AND has a Cosmos 3 service, so we
  could not simply install `[all]` — concerns would have to be split across
  processes/hosts. The release even exposes a `cosmos3-service` extra; worth confirming
  whether that relates to our Cosmos 3 or is coincidental.
- **The M3Pro native driver is unproven for us.** "Over its ROS 2 graph" is promising,
  but our arm uses a specific `ArmJoints` / `arm6_joints` convention, a custom
  kinematics service, and a hand-tuned grasp calibration. Whether the upstream driver
  matches our joint order, gripper semantics (the ~30 = open / ~140 = closed servo
  range, and the servo's effective close limit that bit us), and the arm-mounted-camera
  transform needs hands-on verification before it is trusted to move the arm.
- **Grasp calibration is not magicked away.** The frame-edge depth problem and offset
  calibration we have been fighting are our robot's physical reality. A library gives
  better structure (feedback-verified moves, the `move_to` "left behind" report), but
  we would still calibrate.

## Recommended next step (concrete, low-commitment)

Do **not** rip-and-replace. Start in simulation:

1. Stand up `Robot("yahboom_m3pro", mode="sim")` on a dev box (sim asset exists,
   #3927) — zero hardware risk — and evaluate whether the agent-tool surface
   (`Agent(tools=[Robot(...)])`) expresses our detect → approach → grasp → place flow
   cleanly.
2. Then `mode="real"` over the ROS 2 graph on the Orin Nano, with the e-stop/consent
   gates on, to verify it drives our arm correctly (joint order, gripper, strafe).
3. Confirm the IoT mesh backend can coexist with our Cosmos 3 service and the voice
   console given the declared extras conflicts.

If those pass, the highest-value, lowest-risk adoption order is:

1. **IoT mesh transport + safety gates** (replace bespoke MQTT command plumbing),
2. **teleop / record for training data**,
3. **the Isaac Lab / LeRobot training path**,

leaving our Cosmos 3 planner + Claude supervisor on top as the "brain" and letting
`strands-robots` be the hardened "body + nervous system."

## Reference — relevant v0.5.3 capabilities

| Capability | PR(s) | auto-heal relevance |
|---|---|---|
| `yahboom_m3pro` registry entry (sim + real) | #3927, #3941 | Our exact robot, modeled upstream |
| M3Pro native driver over ROS 2 graph | #3941 | Could drive our existing ROS 2 topics |
| `Mesh.send` AWS IoT Core direct message, QoS1/PUBACK | #4242 | Replaces our IoT command plumbing |
| Fleet e-stop survives reconnect; retained-msg safety | #4370, #4326 | Hardens our e-stop |
| Operator consent gate before motion; grants bound to calibration | #3879, #4320, #4325 | Fixes false-success / "moves without saying yes" |
| `move_to` reports object left behind | #4400 | The "closed on air" detector we lack |
| Isaac Lab train → export → deploy on MuJoCo | #4227, #4402 | Overlaps our Cosmos-3 training plan |
| `train_policy(action="record")` → LeRobotDataset | #4437 | Standard dataset vs our `episode.py` |
| `mjlab` GPU-vectorized MuJoCo | #4229 | Fast sim for training |
| Foxglove live view + MCAP export | #4277 | Observability / episode review |
| `attach_teleop` lead-arm teleop + recording | #4279, #4446 | Human-demo data collection (gap today) |
| Declared extras conflicts (`voice` vs `mesh-iot`; `sim-mjlab` vs `cosmos3-service`) | tool.uv.conflicts | Constrains how we can install |
