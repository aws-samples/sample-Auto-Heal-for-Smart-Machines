# Isaac Sim Episode Data Specification — Cosmos 3 Training

**Audience:** Simulation team producing synthetic pick-and-place episodes in NVIDIA
Isaac Sim for training the Auto-Heal **Cosmos 3 Nano** planner/detector.

**Purpose:** Define exactly what an "episode" is, the file/artifact format, the folder
layout, and the acceptance criteria, so simulated episodes drop straight into the
existing closed-loop training pipeline alongside real-robot episodes.

> Read this together with the closed-loop training design:
> [`docs/cosmos-closed-loop-training-design.md`](cosmos-closed-loop-training-design.md).
> The real-robot episode logger this spec mirrors is
> [`src/cloud/agentic/episode.py`](../src/cloud/agentic/episode.py); the consumer is
> [`src/cloud/training/build_dataset.py`](../src/cloud/training/build_dataset.py).

---

## 1. What an "episode" is

One episode = **one robot task attempt**: a natural-language goal, the ordered plan of
discrete steps the planner produced, the per-step actions with their arguments, the
sensor observations captured while the robot executed, and a **ground-truth outcome**.

Real-robot episodes get their outcome from an independent camera + human verifier (the
robot's self-report is never the label). **In simulation you own ground truth** — Isaac
Sim knows object poses exactly — so simulated episodes must provide the
**`sim_ground_truth`** outcome directly (Section 4). This is the biggest advantage of
sim data: perfect, cheap labels.

Each episode must include a **healthy mix of successes AND failures** (Section 8). The
planner learns from both; failure trajectories are as valuable as successes.

---

## 2. Coordinate frames, units, conventions

| Item | Convention |
|---|---|
| Reference frame | `base_link` (robot base), right-handed, X forward, Y left, Z up |
| Position units | **meters** |
| Orientation | quaternion `[x, y, z, w]` (also provide RPY radians where noted) |
| Time | integer **milliseconds** since episode start (`t_start_ms` is the origin) |
| Joint angles | **radians**, joint order `[arm1, arm2, arm3, arm4, arm5]` then gripper `rlink1` |
| Image color | RGB, 8-bit |
| Camera intrinsics | pinhole `fx, fy, cx, cy` + distortion, provided per stream (Section 5) |

Match the physical robot: a **6-DOF arm** — six servos `joint1..joint6`. Five of these
are the positioning joints `arm1_Joint..arm5_Joint` (note the URDF spells the 4th
`arm4_Joiint`) and the sixth, `rlink1_Joint`, actuates the gripper (0 = open, negative =
closing). MoveIt's `arm_group` uses the five positioning joints to the `arm5` link;
`grip_group` is the gripper.

---

## 3. Folder layout per episode

One directory per episode, named by `episode_id`. `episode_id` format:
`sim-ep-<UTC-YYYYMMDDThhmmss>-<8 hex>` (the `sim-` prefix distinguishes simulated from
real `ep-...`).

```
<episode_id>/
├── episode.json                 # REQUIRED — the intent + ground-truth record (Section 4)
├── front_camera/                # REQUIRED — robot POV RGB (the planner/detector input)
│   ├── frames/00000.jpg ...      #   sequential frames, >=10 Hz
│   └── camera.json               #   intrinsics + extrinsics + timestamps (Section 5)
├── side_camera/                 # REQUIRED — third-person "verification" view
│   ├── frames/00000.jpg ...
│   └── camera.json
├── depth/                       # REQUIRED — aligned depth for the front camera
│   └── 00000.png ...             #   16-bit PNG, millimeters
├── segmentation/                # OPTIONAL but recommended — instance seg (front cam)
│   └── 00000.png ...             #   per-object instance IDs mapped in episode.json
├── states/
│   └── robot_states.jsonl        # REQUIRED — time-series joint/eef/object states (Section 6)
└── meta.json                    # REQUIRED — scene/domain-randomization manifest (Section 7)
```

Deliver each episode as the directory above, plus upload to the training bucket per
Section 9. Keep raw USD/scene files out of the episode dir; reference them in `meta.json`.

---

## 4. `episode.json` — the core record (REQUIRED)

This mirrors the real-robot record so it flows through `build_dataset.py` unchanged, with
**additional sim-only ground-truth fields**. All keys below are required unless marked
optional.

```jsonc
{
  "episode_id": "sim-ep-20260826T140312-9f3a1b2c",
  "source": "isaac_sim",                 // MUST be "isaac_sim" (real robot uses absence/"robot")
  "sim_version": "isaac-sim-4.2.0",       // Isaac Sim + your generator version
  "goal": "pick the green cylinder and place it to the left of the red cylinder",
  "session_id": "sim-batch-2026-08-26-001",
  "model_version": "n/a-sim",             // planner that produced the plan, or "scripted"/"oracle"

  "t_start_ms": 0,                        // episode clock origin (ms); everything is relative
  "t_end_ms": 8450,

  // --- INTENT: the plan (ordered discrete steps) ---
  "plan": {
    "reasoning": "green cylinder is graspable; red cylinder is the place reference",
    "steps": [
      { "action": "detect_objects", "target": null,           "arg": null },
      { "action": "move_to_object",  "target": "green_cylinder","arg": null },
      { "action": "pick_object",     "target": "green_cylinder","arg": null },
      { "action": "place_at_object", "target": "red_cylinder",  "arg": "left" }
    ]
  },

  // --- EXECUTION: per-step, timestamped, with the sim's authoritative result ---
  "steps": [
    {
      "index": 0, "t_ms": 120,
      "action": "detect_objects", "args": {},
      "result_status": "success",           // the executor's status for this step
      "self_report": { "objects": ["green_cylinder","red_cylinder"] },
      "sim_truth": { "detected_correct": true, "false_positives": 0, "missed": 0 }
    },
    {
      "index": 1, "t_ms": 2400,
      "action": "move_to_object", "args": { "target": "green_cylinder" },
      "result_status": "success",
      "self_report": { "status": "move_complete", "distance_mm": 205 },
      "sim_truth": { "eef_to_target_mm": 203.5, "reached": true }
    },
    {
      "index": 2, "t_ms": 5200,
      "action": "pick_object", "args": { "target": "green_cylinder" },
      "result_status": "success",
      "self_report": { "status": "success" },
      "sim_truth": { "object_grasped": true, "grasp_contact": true,
                     "object_lifted_mm": 62.0 }
    },
    {
      "index": 3, "t_ms": 8200,
      "action": "place_at_object", "args": { "target": "red_cylinder", "side": "left" },
      "result_status": "success",
      "self_report": { "status": "success" },
      "sim_truth": { "final_object_pose_m": [0.11, 0.14, 0.03],
                     "place_error_mm": 12.0, "object_upright": true,
                     "disturbed_other_objects": false }
    }
  ],

  // --- what the executor *believed* (a FEATURE, never the label) ---
  "self_report_outcome": "claimed_success",   // claimed_success | partial_or_failed | unknown

  // --- SIM GROUND TRUTH: the authoritative label (sim only) ---
  "sim_ground_truth": {
    "verified_outcome": "success",             // success | failed | partial   (REQUIRED)
    "failure_mode": null,                      // see Section 8 taxonomy, null on success
    "failure_step_index": null,                // which step failed, or null
    "discrepancy": false,                      // self_report=success but truth=failed/partial
    "metrics": {
      "grasp_success": true,
      "place_position_error_mm": 12.0,
      "object_final_upright": true,
      "scene_disturbance": false,
      "collision_events": 0
    },
    "narrative": "Arm approached the green cylinder, grasped it cleanly, lifted 6 cm, and placed it 12 mm left of the red cylinder without disturbing the scene."
  },

  // --- artifact references (relative to the episode dir; Section 3) ---
  "artifacts": {
    "front_camera": "front_camera/",
    "side_camera": "side_camera/",
    "depth": "depth/",
    "segmentation": "segmentation/",
    "robot_states": "states/robot_states.jsonl"
  },

  "final_response": "Placed the green cylinder to the left of the red one."
}
```

### Field rules that matter to training

- **`plan.steps[].action`** MUST be one of the planner action allowlist:
  `detect_objects`, `move_to_object`, `pick_object`, `place_at_object`, `drive`,
  `arm_control`, `speak`, `get_lidar_scan`. Unknown actions are dropped by the builder.
- **Never** put a `drive`/`move_to_object` step *after* a `pick_object` in a
  ground-truth-success plan — the real guardrail forbids driving while carrying. Model
  such cases as **failures** if you want negative examples, not as successes.
- `sim_ground_truth.verified_outcome` is the label. Fill it from Isaac Sim's known poses,
  not from `self_report`.
- Set `discrepancy: true` whenever `self_report_outcome == "claimed_success"` but
  `verified_outcome != "success"`. These are the **highest-value training pairs**
  (false-success hard negatives) — please produce a meaningful fraction of them
  (Section 8).

---

## 5. Camera streams & `camera.json` (REQUIRED)

Two camera views, both mandatory:

- **`front_camera`** — mounted where the physical Orbbec is (robot POV). This is the
  planner/detector **input** at inference time; it must match the real camera's mount,
  FOV, and resolution as closely as possible.
- **`side_camera`** — a third-person view of the whole workspace (the "verification"
  view). On real robots this is what the independent verifier watches; keep it so
  sim and real stay symmetric and so humans can review sim episodes.

Frames: sequential JPEGs `frames/00000.jpg` at **≥10 Hz** (15–30 Hz preferred), RGB,
matching the real camera resolution (front camera default **640×480**; if different,
state it in `camera.json`).

`camera.json` per stream:

```jsonc
{
  "stream": "front_camera",
  "resolution": [640, 480],
  "fps": 30,
  "intrinsics": { "fx": 615.0, "fy": 615.0, "cx": 320.0, "cy": 240.0,
                  "distortion_model": "plumb_bob", "distortion": [0,0,0,0,0] },
  "extrinsics_base_link": { "position_m": [0.05, 0.0, 0.35],
                            "orientation_xyzw": [0,0,0,1] },
  "frames": [
    { "file": "frames/00000.jpg", "t_ms": 0 },
    { "file": "frames/00001.jpg", "t_ms": 33 }
  ]
}
```

Every frame's `t_ms` MUST be on the episode clock (Section 2) so frames align with
`steps[].t_ms` and `robot_states.jsonl`.

---

## 6. `states/robot_states.jsonl` (REQUIRED)

One JSON object per line, sampled at **≥30 Hz**, giving the full physical state Isaac Sim
knows exactly. This is the sim's superpower — provide it densely.

```jsonc
{ "t_ms": 0,
  "joints_rad": { "arm1_Joint": 0.06, "arm2_Joint": -1.41, "arm3_Joint": -0.62,
                  "arm4_Joiint": -0.91, "arm5_Joint": -0.16, "rlink1_Joint": 0.0 },
  "eef_pose_base_link": { "position_m": [0.205, 0.011, 0.121],
                          "orientation_xyzw": [-0.03, 0.999, 0.001, 0.017] },
  "gripper_opening_m": 0.05,
  "objects": [
    { "id": "green_cylinder", "type": "cylinder",
      "size_m": { "radius": 0.0125, "height": 0.06 },
      "pose_base_link": { "position_m": [0.16, 0.0, 0.03], "orientation_xyzw": [0,0,0,1] },
      "attached_to": null },                       // or "Gripping" once grasped
    { "id": "red_cylinder", "type": "cylinder",
      "size_m": { "radius": 0.0125, "height": 0.06 },
      "pose_base_link": { "position_m": [0.12, 0.14, 0.03], "orientation_xyzw": [0,0,0,1] },
      "attached_to": null }
  ],
  "contacts": []            // list of {body_a, body_b} contact pairs this tick (optional but useful)
}
```

Object `id`s MUST match the `target` values used in `plan.steps` and the segmentation
instance map.

---

## 7. `meta.json` — scene & domain-randomization manifest (REQUIRED)

Captures what was randomized so we can balance the dataset and diagnose model behavior.

```jsonc
{
  "episode_id": "sim-ep-20260826T140312-9f3a1b2c",
  "scene_usd": "s3://.../scenes/tabletop_v3.usd",   // reference, not shipped in episode dir
  "task_family": "pick_place_relative",              // see Section 8 task families
  "objects": [
    { "id": "green_cylinder", "class": "cylinder", "color": "green",
      "graspable": true, "seg_instance_id": 1 },
    { "id": "red_cylinder",   "class": "cylinder", "color": "red",
      "graspable": true, "seg_instance_id": 2 }
  ],
  "domain_randomization": {
    "lighting": "randomized_3pt", "table_texture": "wood_07",
    "camera_jitter_deg": 2.0, "object_pose_jitter_mm": 15,
    "distractor_count": 2
  },
  "robot": "M3Pro", "physics_dt_s": 0.0083, "render_dt_s": 0.033
}
```

---

## 8. Coverage requirements (what to generate)

The training readiness gate (in `build_dataset.py`) will reject a dataset that is not
diverse and balanced. Target these across the delivered batch:

**Task families (aim for ≥8 distinct goals, spread across families):**

| Family | Example goal |
|---|---|
| `pick_place_absolute` | "pick the green cylinder and put it in the bin" |
| `pick_place_relative` | "place the green cylinder to the left of the red one" |
| `pick_only` | "pick up the blue block" |
| `move_to` | "drive to the red marker" |
| `multi_object` | "stack the small cube on the large cube" |
| `clutter` | pick a target with 2–4 distractors present |

**Outcome mix (per delivered batch):**

- **40–60% `success`**, the rest `failed`/`partial`. Do NOT deliver near-all-successes;
  the gate requires a healthy failure fraction and the planner needs negatives.
- **≥15% discrepancy episodes** (`self_report=claimed_success` but
  `verified_outcome != success`) — the false-success hard negatives.

**Failure-mode taxonomy** (use these strings in `sim_ground_truth.failure_mode`):

| `failure_mode` | Meaning |
|---|---|
| `missed_grasp` | gripper closed but object not held |
| `wrong_object` | grasped/moved the wrong object |
| `place_miss` | placed but position error beyond tolerance (>25 mm) |
| `knocked_over` | target or neighbor toppled |
| `scene_disturbance` | disturbed non-target objects |
| `unreachable` | target outside the arm envelope |
| `collision` | arm/gripper collided with robot body, table, or object improperly |
| `dropped` | object slipped during transport |
| `detection_error` | detect step produced false positive/negative that drove a bad plan |
| `drove_while_carrying` | illegal drive/move after a grasp (guardrail violation) |

Place tolerance for `success`: **position error ≤ 25 mm AND object upright AND no scene
disturbance** unless the goal states otherwise.

---

## 9. Scaling ONE successful episode into many (recommended workflow)

A single verified-success episode is a **seed**, not the finished dataset. NVIDIA's
public Isaac tooling is built to expand a handful of good demonstrations into a large,
diverse, balanced set. Use two complementary axes of variation, then re-emit each
generated run through the Section 4 format with its own `sim_ground_truth`.

### Axis A — trajectory / spatial variation (more *behaviors*)

Take the successful episode's grasp-and-place demonstration and regenerate it for many
new object placements and robot start poses, automatically:

- **Isaac Lab Mimic** — given a few annotated demonstrations, it generates new
  demonstrations for the *same task* under *different spatial configurations* by applying
  rigid-body object/trajectory transformations. This is the primary tool: annotate the
  seed episode's subtasks (approach, grasp, transport, place) once, then let Mimic
  synthesize hundreds of variants with the object/target moved around the reachable
  workspace.
  Tutorial: <https://isaac-sim.github.io/IsaacLab/main/source/overview/imitation-learning/teleop_imitation.html>
- **SkillGen** — extends Mimic with motion planning to produce collision-free, adaptive
  demonstrations from the same subtask segments; useful for cluttered scenes and to keep
  generated grasps physically valid.
  Tutorial: <https://isaac-sim.github.io/IsaacLab/main/source/overview/imitation-learning/skillgen.html>
- **GR00T-Mimic / Synthetic Manipulation Motion Generation blueprint** — NVIDIA's
  reference workflow (Omniverse + Cosmos) for turning a small number of demonstrations
  into exponentially many manipulation trajectories; a good end-to-end template.
  Blueprint: <https://github.com/NVIDIA-Omniverse-blueprints/synthetic-manipulation-motion-generation>
  (background: MimicGen — 50k demos from <200 human demos — <https://mimicgen.github.io/>).

For each generated trajectory, **re-simulate it and record ground truth** exactly as in
Section 4/6: object poses, contacts, and the resulting `sim_ground_truth.verified_outcome`
(re-evaluate success/failure from the actual final object pose — a spatial variant that
misses tolerance becomes a valuable `place_miss`/`missed_grasp` failure, not a success).

### Axis B — visual / scene variation (more *appearances*)

Hold the behavior fixed and vary how the scene *looks*, so the planner/detector learns to
focus on essential features rather than overfitting. Use **Omniverse Replicator**:

- **Domain randomization with Replicator** — randomize lighting, object color/texture,
  scale, background/table material, and camera pose/jitter.
  Tutorial: <https://docs.nvidia.com/learning/physical-ai/getting-started-with-isaac-sim/latest/synthetic-data-generation-for-perception-model-training-in-isaac-sim/03-domain-randomization-with-replicator.html>
- **Generating a synthetic dataset with Replicator** — the offline SDG writer pattern for
  producing frames + annotations at scale.
  Tutorial: <https://docs.nvidia.com/learning/physical-ai/getting-started-with-isaac-sim/latest/synthetic-data-generation-for-perception-model-training-in-isaac-sim/04-generating-a-synthetic-dataset-using-a-replicator.html>
- **Event-triggered SDG during a robot task** — capture data at specific simulation
  events (e.g., as the arm nears the object), then re-randomize and continue; the UR10
  palletizing and AMR navigation tutorials are directly analogous to a pick-and-place run.
  UR10 palletizing: <https://docs.isaacsim.omniverse.nvidia.com/latest/replicator_tutorials/tutorial_replicator_ur10_palletizing.html>
  Scene-based SDG: <https://docs.isaacsim.omniverse.nvidia.com/latest/replicator_tutorials/tutorial_replicator_scene_based_sdg.html>

Record the randomization settings per run in `meta.json.domain_randomization` (Section 7)
so we can balance appearance coverage.

### Recommended pipeline (seed → batch)

```
1 verified-success seed episode (teleop or the working MoveIt pick-and-place)
        │
        ├─ Axis A: Isaac Lab Mimic / SkillGen  ─► N spatial variants (new object/target poses,
        │                                          re-simulated, each re-labeled from true poses)
        │
        └─ Axis B: Replicator domain randomization ─► M appearance variants per trajectory
                                                       (lighting/texture/camera/distractors)
        ▼
   N × M candidate episodes ─► emit each in the Section 4 episode.json format
        ▼
   drop the ones that don't meet a coverage/quality target; KEEP the failures Mimic
   produces (out-of-reach placements, misses) — they satisfy the failure/discrepancy mix
        ▼
   upload under sim_episodes/dt=.../ (Section 9) + per-batch manifest.jsonl
```

**Balance while scaling (do NOT let it skew all-success):** Mimic variants that push the
object outside the reachable envelope, add clutter, or perturb the grasp naturally yield
the `failed`/`partial` and false-success cases the readiness gate requires (40–60%
success, ≥15% discrepancy). Deliberately seed some variants near/over the arm's limits to
manufacture `unreachable`, `place_miss`, and `knocked_over` failures with correct labels.

**Keep labels honest:** every generated episode must be **re-evaluated from Isaac Sim's
actual final state**, not copied from the seed. A spatially-shifted "pick" that ends with
the object still on the table is a `missed_grasp` failure — label it as such. The value of
sim data is precisely that you can label these correctly and for free.

---

## 10. Delivery / upload

- Bucket: **`s3://auto-heal-training-<account>-<region>/`** (us-east-2).
- Upload each episode directory under:
  `sim_episodes/dt=<YYYY-MM-DD>/<episode_id>/...`
  (real-robot episodes live under `episodes/`; keeping sim under `sim_episodes/` lets us
  weight/mix them deliberately).
- Also write a per-batch `manifest.jsonl` at
  `sim_episodes/dt=<date>/<batch>/manifest.jsonl` — one line per episode with:
  `{episode_id, goal, task_family, verified_outcome, failure_mode, discrepancy, n_frames_front, n_frames_side, duration_ms}`.
- Tag objects with `data-classification=training`.
- Keep each episode self-contained; do not rely on absolute local paths inside JSON —
  all artifact references are **relative to the episode dir**.

---

## 11. Acceptance checklist (per episode)

An episode is accepted only if ALL of these hold:

- [ ] `episode.json` present and parses; `source == "isaac_sim"`.
- [ ] `plan.steps` non-empty; every `action` is in the allowlist; no drive/move after a
      pick in a `success` episode.
- [ ] `steps[]` timestamps are monotonic and within `[t_start_ms, t_end_ms]`.
- [ ] `sim_ground_truth.verified_outcome` ∈ {success, failed, partial}; `failure_mode`
      set (and in the taxonomy) whenever not `success`.
- [ ] `discrepancy` correctly set relative to `self_report_outcome`.
- [ ] `front_camera` and `side_camera` present, ≥10 Hz, with `camera.json` intrinsics +
      per-frame `t_ms` on the episode clock.
- [ ] `depth/` present and frame-aligned to the front camera.
- [ ] `robot_states.jsonl` present, ≥30 Hz, object `id`s match `plan` targets and
      segmentation instance ids.
- [ ] `meta.json` present with `task_family` and domain-randomization manifest.
- [ ] Frame counts across front/side/depth are consistent with their declared fps and the
      episode duration.

A small validator will run these checks on upload; episodes failing any check are
quarantined, not ingested.

---

## 12. Minimal example (smallest valid episode)

A `pick_only` success with the required artifacts:

```
sim-ep-20260826T140312-9f3a1b2c/
├── episode.json          # goal="pick the green cylinder", 2-step plan (detect, pick),
│                         #   sim_ground_truth.verified_outcome="success"
├── front_camera/frames/00000.jpg ... 00119.jpg   # 4 s @ 30 Hz
├── front_camera/camera.json
├── side_camera/frames/00000.jpg ...
├── side_camera/camera.json
├── depth/00000.png ...
├── states/robot_states.jsonl                      # ~120 lines @ 30 Hz
└── meta.json
```

---

## 13. Questions / point of contact

Open a ticket against the Auto-Heal training component or reach the ML/robotics owner.
Include the `episode_id` and the batch `manifest.jsonl` line when reporting a data issue.
