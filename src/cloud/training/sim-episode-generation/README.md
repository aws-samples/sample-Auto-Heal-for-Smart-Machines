# Isaac Sim Episode Generation (Cosmos 3 Nano planner training data)

Generates spec-compliant **simulated** pick-and-place episodes for the M3Pro arm in
NVIDIA Isaac Sim and uploads them to the training bucket under `sim_episodes/`. Each
episode is a complete, physics-truth-labeled record that drops straight into the
closed-loop training pipeline alongside real-robot episodes.

> Full data contract: `docs/isaac-sim-episode-data-spec.md`.
> The real-robot logger this mirrors: `src/cloud/agentic/episode.py`.
> The consumer of this data: `src/cloud/training/build_dataset.py`.

---

## What it produces

One directory per episode:

```
sim_episodes/dt=<YYYY-MM-DD>/<episode_id>/
├── episode.json                 # intent + physics-truth label (the planner training record)
├── front_camera/frames/*.jpg + camera.json
├── side_camera/frames/*.jpg  + camera.json
├── depth/*.png                  # 16-bit mm, front-aligned
├── segmentation/*.png           # instance seg, front cam
├── states/robot_states.jsonl    # dense joint/eef/object states
└── meta.json                    # scene + domain-randomization manifest
```

Plus a per-batch `sim_episodes/dt=<date>/<batch>.manifest.jsonl` (one line per episode:
`episode_id, goal, verified_outcome, failure_mode, discrepancy, frame counts, duration`).

**For planner training, the file that matters is `episode.json`:** `goal` is the prompt,
`plan.steps` is the target plan, and `sim_ground_truth` (`verified_outcome` /
`failure_mode` / `discrepancy`) is the label, read from the sim's true object poses —
never from the robot self-report. Camera/depth/segmentation are for perception models.

---

## Files

| File | Purpose |
|---|---|
| `import_m3pro.py` | One-time: import the M3Pro URDF into a PhysX-articulated USD. |
| `generate_episode.py` | Generate ONE episode (headless Isaac Sim) + optionally upload. |
| `batch_runner.sh` | Drive N coverage-balanced episodes; upload each; write a manifest. |

---

## Prerequisites

- NVIDIA Isaac Sim 5.1 installed (provides `isaacsim/python.sh`).
- The M3Pro URDF (`M3Pro.urdf` + meshes) available on the instance.
- The instance's IAM role can `s3:PutObject`/`ListBucket` on the training bucket's
  `sim_episodes/*` prefix (least-privilege; no delete needed). Scoped policy to attach
  to the Isaac Sim instance role in any account (replace `<TRAINING_BUCKET>`):

  ```json
  {
    "Version": "2012-10-17",
    "Statement": [
      {
        "Sid": "SimEpisodeWrite",
        "Effect": "Allow",
        "Action": ["s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload"],
        "Resource": "arn:aws:s3:::<TRAINING_BUCKET>/sim_episodes/*"
      },
      {
        "Sid": "SimEpisodeList",
        "Effect": "Allow",
        "Action": "s3:ListBucket",
        "Resource": "arn:aws:s3:::<TRAINING_BUCKET>",
        "Condition": { "StringLike": { "s3:prefix": "sim_episodes/*" } }
      }
    ]
  }
  ```
- An NVIDIA GPU with a matching driver (a driver/library mismatch after an unattended
  upgrade requires a reboot before the GPU is usable headless).

## Configuration (all env-overridable; defaults match the reference instance)

| Env var | Default | Meaning |
|---|---|---|
| `TRAINING_BUCKET` | `auto-heal-training-<account>-<region>` (the bucket TrainingStack creates) | S3 bucket for episodes |
| `AWS_REGION` | `us-east-2` | bucket region |
| `SIM_DIR` | `$HOME/sim` | where the scripts live |
| `OUT_DIR` / `OUT` | `$HOME/sim_out` | local episode output |
| `ISAAC_PYTHON` | `$HOME/isaacsim/python.sh` | Isaac Sim Python launcher |
| `URDF_PATH` | `$HOME/rosmaster/M3Pro/M3Pro.urdf` | robot URDF |
| `ROBOT_USD` | `$HOME/sim/assets/M3Pro_articulation.usd` | articulated USD (built by `import_m3pro.py`) |

---

## Usage

### 1. Build the articulated robot USD (once)

```bash
cd "$HOME/sim/assets"
"$HOME/isaacsim/python.sh" import_m3pro.py
```

### 2. Generate a single episode

```bash
cd "$HOME/sim/assets"
"$HOME/isaacsim/python.sh" generate_episode.py \
  --scenario success \
  --goal "pick the green cylinder and place it to the left of the red cylinder" \
  --task-family pick_place_relative \
  --pick-id green_cylinder --pick-color green \
  --place-id red_cylinder  --place-color red --place-side left \
  --seed 1 --batch my-batch --out "$HOME/sim_out" --upload
```

Scenarios: `success | fail_missed_grasp | fail_place_miss | discrepancy | fail_unreachable`.
The scenario is a *hint*; the final label always reflects the object's true resting pose.

### 3. Generate a coverage-balanced batch

```bash
bash batch_runner.sh <N> <batch_id> <YYYY-MM-DD>
# e.g.
bash batch_runner.sh 500 sim-batch-2026-09-22-b500 2026-09-22
```

The runner cycles 24 goal specs across 5 task families and a scenario mix giving
~50% success / ~20% discrepancy / ~30% other-failure — satisfying the spec readiness
gate (≥8 goals, 40–60% success, ≥15% discrepancy). It uploads each episode immediately,
checkpoints the manifest every 25 episodes, and deletes the local copy after upload.
~30–120 s/episode depending on outcome length.

---

## Implementation notes

- **The stock M3Pro USDs are not physics articulations** (0 joints/drives/bodies), so
  `World.reset()` fails. `import_m3pro.py` imports the URDF to a real articulation.
- **`fix_base=True` alone does not anchor the arm** — it flies off on reset. An explicit
  world→`base_link` `PhysicsFixedJoint` is added to hold it.
- **URDF import splits visuals into a `/visuals` scope** stuck at the world origin; the
  generator reparents each `/visuals/<link>` under `/M3Pro/<link>` and clears its xform
  ops so the arm renders at the correct pose.
- **Disable RTX histogram auto-exposure** (`/rtx/post/histogram/enabled=False`) or
  headless frames blow out to white.
- **Upload is decoupled from Isaac** (`aws s3 sync` after the process exits) because the
  Isaac app can segfault during shutdown *after* the episode data is already written —
  the on-disk episode is complete regardless.

## Known follow-ups

- The robot's own body is not yet reliably rendered in the RGB frames (the reparent fix
  works standalone but doesn't always survive `World.reset()` in the full generator).
  Objects, depth, segmentation, physics, and all labels are correct. This only affects
  perception/detector training, not the planner.
- Fold the scoped S3-write IAM policy and these scripts into the CDK (`IaC/`) so the
  whole generation path deploys cleanly into any account.
