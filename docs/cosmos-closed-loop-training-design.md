# Closed-Loop Training for Cosmos 3 from Physical Robot Executions

**Status:** Proposed
**Author:** auto-heal team
**Date:** 2026-08-22
**Related:** [`docs/cosmos-planner-design.md`](cosmos-planner-design.md) (the supervised
planner this trains)

---

## 1. Goal

Continuously improve the **Cosmos 3 Nano** model that powers `cosmos_plan` (step
planning) and `detect_objects` (VLM detection) by learning from what actually happened
when the physical robot executed its plans — successes *and* failures — instead of
relying only on the runtime knowledge-base retrieval bolt-on.

Today the loop is **retrieval-only**: failures are written to OpenSearch as text
"learnings" and injected into the prompt on the next task. That helps in-context but the
model's weights never change, the same mistakes recur across different phrasings, and the
KB grows unbounded. This document defines a **weight-level** closed loop: robot executions
become labelled training examples, the model is periodically fine-tuned, and each new
checkpoint is gated behind offline + shadow + canary evaluation before it serves traffic.

### Non-goals

- Not reinforcement learning on the physical robot in real time (unsafe, slow, sample-
  starved). We use **offline** fine-tuning on logged episodes.
- Not training the supervisor (Claude); it stays a frozen Bedrock model. We only train the
  Cosmos 3 planner/detector.
- Not replacing the runtime KB. Retrieval and fine-tuning are complementary (see §9).

---

## 1a. Implementation status — Phase 0 LIVE (2026-08-23)

Phase 0 (instrumentation + verification) is deployed and verified end-to-end on the
physical robot. What was built differs from the original after-frame sketch below in one
important way: **verification uses a time-bounded KVS video clip, not a single after-
frame.** A side-view USB webcam streams continuously to KVS, and each episode records a
`[t_start_ms, t_end_ms]` window that indexes into that stream, so the verifier watches the
whole motion.

**Live components:**

- **Verification camera:** side-view USB webcam (`/dev/video2`) on the Orin Nano, streamed
  continuously to the existing KVS stream `auto-heal-rover-camera` (free — the Orbbec goes
  over WebRTC, not KVS). systemd unit `auto-heal-verifycam.service`
  (`v4l2src → openh264enc → kvssink`, IoT role-alias creds incl. `iot-thing-name`).
  Exposure tuned via v4l2 (brightness/gamma/saturation/backlight/contrast) and re-applied
  on start. CPU capped at 1.2 cores; measured ~0.35 core, ~38 MB RAM — no robot impact.
  Because this stream now carries the webcam, the KVS fallback in `detect_objects` was
  **removed** (detection uses only the Orbbec WebRTC frame).
- **Episode logging (inline, best-effort):** `src/cloud/agentic/episode.py`, wired into the
  agent turn (`start`/`finish` in the handler, `set_plan` in `cosmos_plan`, `record_step`
  in the physical tools). Writes one JSON record per task to
  `s3://auto-heal-training-<account>-<region>/episodes/dt=<date>/<id>.json` with the intent payload
  (goal, plan, per-step tool+args+`self_report`) and the `t_start_ms`/`t_end_ms` window.
  Records `self_report` only — never a verified outcome.
- **Async dual-verifier:** `src/cloud/training/verifier_lambda.py` (Lambda
  `auto-heal-training-verifier`, in the Cosmos VPC so it can reach the vLLM). S3-triggered
  on new `episodes/*.json`. Samples 6 keyframes from the KVS window via `GetImages`, then:
  **Claude** produces the authoritative pass/fail `verified_outcome`; **Cosmos 3** produces
  the intent-vs-actual narrative. Writes an enriched record to `verified/` with the
  `discrepancy` flag (self_report=success ∧ verified=failed).
- **Infra:** `TrainingStack` (`IaC/lib/training-stack.ts`) — bucket `auto-heal-training-<account>-<region>`
  (RETAIN, 180-day lifecycle on `episodes/` + `frames/`), the verifier Lambda + S3 trigger,
  IAM (KVS `GetImages`, Bedrock `InvokeModel`, SSM `GetParameter`), and a managed policy
  granting the AgentCore role `s3:PutObject` on `episodes/*` + `frames/*`.

**Verified:** a synthetic `claimed_success` episode over a live KVS window produced
`verified_outcome=failed`, `discrepancy=true`, `label_source=camera`, `n_verify_frames=6`
— Claude correctly reported the cylinder was never touched, and Cosmos narrated the gap.
This is exactly the reward-hacking case §2 warns about, caught automatically.

**Model-version note:** the served vLLM reports `max_model_len=4096` and accepts multiple
images (confirmed). Six 640×360 keyframes fit; if context proves tight, reduce frame count
or resolution before dense sampling.

The sections below are the full design; where they describe a single "after-frame," the
implemented reality is the KVS clip window described here.

## 2. What an execution gives us — and which signals are trustworthy

The system emits many signals per task, but they fall into two very different classes, and
conflating them is the trap this design must avoid.

| Signal | Where it is today | Class | Training use |
|---|---|---|---|
| Operator goal (natural language) | WebSocket prompt / Lambda logs | input | Planner input |
| Live camera frame(s) at each step | CloudFront `/frame/base64`, KVS | input | VLM input (plan + detect) |
| The plan Cosmos produced | `cosmos_plan` result, agent logs | model output | Candidate — *only if externally verified* |
| Detections Cosmos produced | `detect_objects` result + overlay MQTT | model output | Candidate — *only if externally verified* |
| Per-step robot status (`success`, `needs_closer`, …) | `auto-heal/*/status` → S3 | **self-report (weak)** | Feature only — NOT a label |
| Depth, IK result, clamp diff | robot log → CloudWatch | self-report (weak) | Feature / QA, not a label |
| Failure learnings | AOSS `robot-knowledge` | self-report | Hard-negative candidates, eval seeds |

### The robot's self-report is NOT ground truth

An earlier version of this document proposed using the robot's `success`/`failed` status
as the reward label. **That is wrong, and this system is its own counter-example.**

The robot's status is a **proprioceptive claim**: "I computed an IK solution and commanded
the servos to it," or "I closed the gripper." It is *blind to the physical result*. During
development the robot repeatedly reported `success` while the gripper had actually closed
on empty air, and while objects had been knocked off the table. We patched those specific
cases with guardrails, but that is whack-a-mole: the self-report can only ever assert what
the robot *intended*, never what *happened*.

Training on the self-report would teach Cosmos to **satisfy the self-report**, not to
succeed — classic reward hacking. The model would get better at producing plans that make
the robot *say* success while physical outcomes stagnate or regress, and the offline
metrics (built from the same self-report) would not catch it. A closed loop labelled by
the actor's own claim is not closed; it is a mirror.

### The label must come from a third party that sees the physical result

Every training label — positive or negative — must originate **outside the robot's own
control loop**, from an observer of the actual scene:

1. **External verification camera (primary).** A fixed third-person camera (or the robot's
   own camera used *after* the action to re-observe the scene, which is independent of the
   servo command) provides a frame that a verifier judges: is the object actually in the
   gripper? did it end up beside the reference object? did anything get knocked over? This
   is the automatable ground-truth source and the one the loop scales on.
2. **Human feedback (authoritative).** An operator judgement — a thumbs-up/down or a short
   label in the chat UI — is the gold standard, used to (a) label ambiguous episodes, (b)
   *audit and calibrate* the camera verifier, and (c) seed the frozen golden set. Human
   labels are scarce, so they anchor and validate the cheaper camera labels rather than
   labelling every episode.

The robot's self-report is kept only as an **input feature** (it tells the model what the
robot believed) and as a **discrepancy signal**: episodes where self-report says `success`
but the verifier says the object is not grasped are the highest-value training data — they
are exactly the reward-hacking failures, mined as hard negatives.

This is the property that makes closed-loop training safe here: **the actor never grades
its own homework.**

---

## 3. Architecture

```
┌──────────────────────────────────────────────────────────────────────────────┐
│  RUNTIME (already exists)                                                      │
│  Supervisor → cosmos_plan / detect_objects → Cosmos 3 (vLLM) → robot           │
│  robot → SELF-REPORT status MQTT ─► IoT rule ─► S3  (a claim, NOT a label)     │
└───────────────┬────────────────────────────────────────────────────────────────┘
                │
                ▼   (0) THIRD-PARTY VERIFICATION — the label source
┌──────────────────────────────────────────────────────────────────────────────┐
│  EXTERNAL VERIFIER (outside the robot's control loop)                          │
│   ├─ fixed 3rd-person camera  ─┐                                               │
│   ├─ robot camera re-observed  ├─► verifier (VLM/Cosmos or Claude) judges the  │
│   │   AFTER the action          │   PHYSICAL result: in-gripper? placed right? │
│   └─ operator thumbs-up/down ───┘   anything knocked over?  → verified_outcome │
│   human labels audit + calibrate the camera verifier; disagreements flagged    │
└───────────────┬────────────────────────────────────────────────────────────────┘
                │ (1) EPISODE LOGGING — record + self_report + verified_outcome
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  EPISODE STORE   S3  s3://auto-heal-training-<account>-<region>/episodes/dt=YYYY-MM-DD/*.jsonl     │
│  {goal, frames[], plan, steps[], self_report, verifier_frames[], verified…}    │
└───────────────┬────────────────────────────────────────────────────────────────┘
                │ (2) DATASET BUILD — label ONLY from verified_outcome
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  CURATED DATASET   S3  .../datasets/vN/{plan,detect}/{train,val,test}.jsonl     │
│  verifier-labelled, deduped, balanced, split by TIME (no leakage)              │
└───────────────┬────────────────────────────────────────────────────────────────┘
                │ (3) FINE-TUNE — SageMaker training job on g6e/p4d
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  CANDIDATE CHECKPOINT   S3  .../checkpoints/cosmos3-nano-vN/                    │
│  LoRA adapter (default) or merged weights                                      │
└───────────────┬────────────────────────────────────────────────────────────────┘
                │ (4) EVALUATE — offline replay + skeptic gate (verifier-labelled)
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  EVAL REPORT   pass/fail vs frozen benchmark + current-prod baseline           │
└───────────────┬────────────────────────────────────────────────────────────────┘
        pass    │ (5) SHADOW → CANARY → PROMOTE   (human-approved)
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  SERVING   vLLM on 10.0.0.91 loads new adapter; SSM flips the version pointer   │
│            /auto-heal/cosmos3/model-version   (instant rollback = flip back)    │
└────────────────────────────────────────────────────────────────────────────────┘
```

The loop is **offline and gated**, and — critically — **the actor never grades its own
homework**: labels come from stage (0), a verifier outside the robot's control loop. No
robot execution ever updates a serving model directly. A new checkpoint reaches the robot
only after passing evaluation and an explicit human promotion.

---

## 4. Stage 0 — Third-party verification (the label source)

This is the stage that makes the loop trustworthy. It runs after each physical action and
produces a `verified_outcome` from an observer **outside the robot's control loop**. It is
described first because every downstream stage depends on it — no verification, no label.

### Observation sources (in order of authority)

1. **Human feedback — authoritative, scarce.** A thumbs-up/down and optional one-line note
   in the chat UI after a task. This is ground truth. It is too scarce to label every
   episode, so it is used to (a) label ambiguous episodes, (b) **audit and calibrate** the
   camera verifier, and (c) build the frozen golden set. Target: 100% of episodes get a
   human label during bootstrap; later, a sampled fraction plus all verifier-disagreements.
2. **External verification camera — automatable, scalable.** A frame captured *after* the
   action, showing the physical result, judged by a verifier model. Two options:
   - **Fixed third-person camera** (preferred): a cheap USB/IP camera on a tripod viewing
     the workspace. Fully independent of the robot's pose and servo command.
   - **Robot camera, re-observation mode**: reuse the on-arm camera but capture *after* the
     action completes and the arm has retracted to a known survey pose. This is weaker than
     a fixed camera (same physical camera, and the arm pose affects the view) but shares no
     signal with the *servo command*, so it still catches "gripper closed on air" and
     "objects knocked over." Usable as a stopgap before a fixed camera is installed.

### The verifier

A VLM (Cosmos 3 itself, or Claude via Bedrock for independence) is asked a **narrow,
physical, checkable** question per action type, given the after-frame:

| Action | Verifier question | `verified_outcome` |
|---|---|---|
| pick | "Is the `<label>` now held in the gripper (off the surface)?" | `grasped` / `not_grasped` |
| place | "Is the `<label>` resting `<side>` of the `<reference>`, upright, not on top of another object?" | `placed_ok` / `misplaced` / `toppled` |
| move | "Is the robot near the `<label>` with nothing knocked over?" | `ok` / `disturbed_scene` |

Independence matters: prefer a **different** model (Claude) as verifier than the one being
trained (Cosmos), so the verifier's blind spots don't correlate with the planner's. When
Cosmos must double as verifier, use a frozen prod version, never the candidate.

### Trust model

- `verified_outcome` is the **label**. `self_report` is a **feature**.
- **Disagreement (`self_report == success` AND `verified_outcome == not_grasped`)** is the
  most valuable record in the whole system — it is a captured reward-hacking / false-
  success event. These are mined as **hard negatives** and added to the golden eval set.
- The camera verifier is itself audited against human labels; if verifier-vs-human
  agreement drops below a threshold, automatic labelling **pauses** and falls back to
  human-only until the verifier is recalibrated. The verifier is never assumed correct
  just because it is automated — the same lesson that motivated this whole change.

### Cost / effort

A fixed camera + a per-action Bedrock call is cheap relative to robot time. Human labels
are the expensive input, so the design minimises them (calibration + ambiguous + sampled),
not zero — human judgement remains the anchor.

---

## 5. Stage 1 — Episode logging

Add a single structured **episode record** per task, emitted by the supervisor at end of
turn (success or failure). This is the one new piece of runtime instrumentation.

```json
{
  "episode_id": "ep-2026-08-22T15:03:11-<conn>-<nonce>",
  "goal": "pick the green cylinder and place it left of the red cylinder",
  "model_version": "cosmos3-nano-v3",          // which checkpoint produced the plan
  "plan": { "reasoning": "...", "steps": [ ... ] },
  "steps": [
    {
      "index": 0,
      "tool": "detect_objects",
      "args": {},
      "frame_ref": "s3://auto-heal-training-<account>-<region>/frames/ep-.../step0.jpg",
      "cosmos_output": { "objects": [ ... ] },   // raw model output for this call
      "robot_status": null                        // no physical action
    },
    {
      "index": 3,
      "tool": "pick_object",
      "args": {"label": "green cylinder", "center": [420, 270]},
      "frame_ref": "s3://.../step3_before.jpg",
      "self_report": {"status": "success", "joints": [...], "depth_mm": 234},
      "after_frame_ref": "s3://.../step3_after.jpg",   // 3rd-party / re-observation frame
      "verified_outcome": "grasped",                    // from Stage 0 verifier — the LABEL
      "verifier": "claude-bedrock"                      // which observer produced it
    }
  ],
  "self_report_outcome": "success",   // what the robot CLAIMED (feature, not label)
  "verified_outcome": "success",      // what the VERIFIER observed (the label)
  "label_source": "camera+human",     // camera | human | camera+human | none
  "discrepancy": false,               // true when self_report != verified (hard negative)
  "failure_reason": null,             // e.g. "needs_closer", "place_failed"
  "duration_s": 41.2,
  "operator_feedback": "thumbs_up"    // human judgement from the chat UI when present
}
```

Implementation:
- The supervisor accumulates step records in-process (it already sees every tool result)
  and writes one JSONL line at turn end to
  `s3://auto-heal-training-<account>-<region>/episodes/dt=<date>/<episode_id>.jsonl`.
- **Frames** are captured at the moment each Cosmos call is made (the same base64 frame
  already fetched for `cosmos_plan`/`detect_objects`) and uploaded once; steps reference
  them by S3 key so the model input is reproducible.
- Robot statuses are already in S3 (`iot-data/auto-heal/*/status/`); the supervisor
  already reads them via `_await_pick_status` etc., so it folds them into the record.
- **Privacy/retention:** frames may contain the lab environment only; still, apply a
  bucket lifecycle policy (e.g. 180 days) and a tag `data-classification: training`.

No change to the control path or guardrails — logging is best-effort and must never block
or alter a robot action.

---

## 6. Stage 2 — Dataset build & reward labelling

A scheduled job (Glue or a Lambda + Athena) turns raw episodes into curated,
reward-labelled training pairs. Two datasets are produced because Cosmos serves two jobs.

### 6.1 Planner dataset (`plan`)

Each example is `(goal, frame, retrieved-KB-context) → target plan`.

**Reward labelling from robot outcome:**
**Reward labelling — from `verified_outcome` (Stage 0), never from self-report:**

| Verified outcome (+ self-report) | Label treatment |
|---|---|
| `verified=success`, no failed steps | **Positive** — the produced plan is the target (SFT example). |
| `verified=success` but with a recovered failure | Positive target = the *corrected* trajectory (drop the dead-end step); the failed step is a **hard negative**. |
| `verified=failed` | **Negative** — never a positive target. Mined into a preference pair and into eval. |
| **`self_report=success` BUT `verified=failed`** (discrepancy) | **Highest-value hard negative** — a captured false-success. Rejected side of a preference pair, and added to the frozen golden eval set so future models are tested against exactly this reward-hacking failure. |
| Guardrail-corrected (validator stripped a drive-after-grasp) | The **validated** plan is the positive; the raw Cosmos output is the rejected side of a preference pair. |
| `label_source=none` (no verifier frame and no human) | **Dropped** — an unverifiable episode is not a training example, at all. Better no data than mislabelled data. |

**Preference pairs (for DPO/ORPO):** where we have both a bad model output and a known-good
alternative — the guardrail-corrected plan, a later verified-successful plan for the same
goal, or the self-report/verified discrepancy — we emit `(chosen, rejected)` pairs. This
teaches the model the guardrails and the true-success criterion *directly* so fewer plans
need runtime correction over time.

### 6.2 Detection dataset (`detect`)

Each example is `frame → objects[]`. The **verified** signal decides labels:
- A detection is a **positive** only if a physical action keyed on it was later confirmed
  by the Stage 0 verifier to have physically succeeded (e.g. the `pick_object` on that
  label produced `verified_outcome=grasped`). The robot's own `success` claim is *not*
  sufficient — this is what filters hallucinated/mislocated boxes that nonetheless made the
  robot report success.
- Detections that led to a verifier-confirmed miss (object still on the surface) with a
  large re-track shift are **negatives**
  (wrong location) and become hard examples.

### 6.3 Curation rules (enforced in the job)

- **Dedup** near-identical frames/goals (perceptual hash + goal string) so common scenes
  don't dominate.
- **Balance** outcomes and object classes; cap positives per scene so the model doesn't
  overfit the demo table layout.
- **Time-based split**: train = older episodes, val/test = most recent. Never random-split
  — episodes from one session are correlated and would leak.
- **Freeze a golden test set** of hand-picked hard cases (the exact failures from the
  design-doc history: 280 mm clamp, edge-of-frame grasp, occupied-slot placement, floor/
  black-platform depth) that every candidate must pass and that is *never* trained on.
- Minimum volume gate: do not launch a fine-tune until ≥ N new labelled episodes exist
  (start N≈500 planner examples; tune as data accrues).

---

## 7. Stage 3 — Fine-tuning

- **Method:** parameter-efficient **LoRA/QLoRA** by default. Cosmos 3 Nano is 16B; a LoRA
  adapter trains on a single g6e/p4d node, keeps base weights immutable (trivial rollback
  = drop the adapter), and lets us keep *per-domain* adapters if needed.
- **Objectives:**
  - **SFT** on positive `(input → target)` pairs (planner and detector).
  - **DPO/ORPO** on the preference pairs from §6.1 to internalise the guardrails and
    prefer corrected trajectories. Run SFT first, then preference-tune the SFT checkpoint.
- **Platform:** SageMaker Training job (spot where possible), reading the curated dataset
  from S3, writing the adapter to `.../checkpoints/cosmos3-nano-vN/`. The job is the same
  vLLM-compatible model family already served, so the artifact loads back into the
  existing serving stack.
- **Reproducibility:** pin base-model hash, dataset version, hyperparameters, and seed in a
  `manifest.json` beside the checkpoint. Every checkpoint is traceable to an exact dataset
  version and code commit.
- **Cadence:** triggered when the data gate (§6.3) is met, or weekly, whichever is later.
  Not per-episode — that would be unstable and expensive.

---

## 8. Stage 4 — Evaluation (the gate that prevents regressions)

A candidate must clear **three** bars before it can serve. This mirrors the hard-won
lesson from the runtime work: never trust a component that reports success without
verification.

1. **Offline replay (deterministic).** Run the candidate on the frozen golden test set and
   the held-out `test` split. Metrics:
   - *Planner:* schema-valid plan rate; guardrail-violation rate (drive-after-grasp, etc.)
     — must be **lower** than current prod; plan-step F1 vs known-good trajectories.
   - *Detector:* mAP / label accuracy / centre-pixel error vs confirmed detections.
   - **Regression rule:** the candidate must be ≥ current-prod on aggregate *and* must not
     regress on **any** golden case. A single golden regression = automatic fail.
2. **Skeptic panel (LLM-as-judge, isolated).** For planning quality that isn't a simple
   metric — occupancy reasoning, sensible ordering, safe sequencing — an independent judge
   (Claude, fresh context) scores candidate vs prod plans blind. Used as a *tie-breaker and
   safety check*, never the sole gate.
3. **Simulation replay (optional, if Isaac Sim scene available).** Replay a sample of
   episodes in sim to catch gross planning regressions before any hardware.

Output: a signed eval report comparing candidate vs prod, attached to the checkpoint.
Fail → the checkpoint is archived, never promoted; the dataset/hyperparameters are
revisited.

---

## 9. Stage 5 — Shadow, canary, promote (safe rollout)

Reuse the existing SSM-based endpoint-discovery pattern — the same mechanism that already
lets us repoint Cosmos with no redeploy.

1. **Shadow.** Serve the candidate adapter alongside prod on the vLLM host. For live tasks,
   prod's plan executes; the candidate's plan is computed and **logged only**, never sent
   to the robot. Compare agreement and would-be guardrail violations on real traffic with
   zero physical risk.
2. **Canary.** After a clean shadow window, route a small fraction of tasks (behind an
   operator opt-in, or explicitly "try the new model" in the UI) to the candidate. Watch
   the live success rate, `needs_closer`/`move_failed` rates, and interventions. Auto-halt
   canary if failure rate exceeds prod by a threshold.
3. **Promote.** A human flips `SSM /auto-heal/cosmos3/model-version` to the new version.
   vLLM loads that adapter. **Rollback = flip the parameter back** — instant, no rebuild,
   consistent with the "no hardcoded endpoints" principle.

New SSM parameters:

| Parameter | Purpose |
|---|---|
| `/auto-heal/cosmos3/model-version` | Active checkpoint id the vLLM host loads |
| `/auto-heal/cosmos3/shadow-version` | Candidate served in shadow (optional) |
| `/auto-heal/cosmos3/canary-percent` | Fraction of tasks routed to the candidate |

---

## 10. How this relates to the runtime knowledge base

Retrieval (KB) and fine-tuning are **complementary**, not redundant:

- **KB / retrieval** = fast, immediate, reversible memory. A new learning helps the *very
  next* task and is auditable/editable. Keep it for recency and for facts that change
  (calibration, reach envelope).
- **Fine-tuning** = slow, durable, generalising. It bakes *repeated* lessons into weights
  so they hold across phrasings and free up the prompt/context budget.

Policy: a learning that recurs across many episodes (same failure mode, many times) is a
signal to promote it from "KB text" to "training example." The dataset-build job counts
learning recurrence and tags high-frequency lessons for inclusion. Over time the model
needs less retrieved hand-holding, and the KB trends toward *facts* rather than *fixes*.

---

## 11. Guardrails stay authoritative

Fine-tuning **reduces** how often the planner proposes an unsafe step; it does **not**
remove the code-level guardrails. The validator (strip drive-after-grasp, allowlist
actions), the robot-side invariants (confirmed-pick-only, clamp=failure, arm-retract-
before-drive, approach limits), and the confirmation-based status reporting remain in
force regardless of model version. A smarter model is defence-in-depth, never a
replacement for the safety layer. This is a hard requirement: any promotion that assumed
guardrails could be relaxed is rejected.

---

## 12. Infrastructure & components

| Component | Service | Purpose |
|---|---|---|
| Episode store | S3 (`auto-heal-training-<account>-<region>`) | Raw JSONL episodes + frames, partitioned by date |
| Dataset build | AWS Glue / Lambda + Athena | Reward labelling, curation, splits, versioned datasets |
| Fine-tune | SageMaker Training (g6e/p4d, spot) | LoRA/QLoRA SFT + DPO, writes checkpoints |
| Checkpoint registry | S3 + `manifest.json` (or SageMaker Model Registry) | Traceability: dataset ver + commit + hyperparams |
| Offline eval | SageMaker Processing / batch job | Replay golden + test set, skeptic panel |
| Orchestration | Step Functions | build → train → eval → (gate) → shadow → canary |
| Serving | existing vLLM on g6e.4xlarge (`10.0.0.91`) | Loads active adapter per SSM version pointer |
| Version control | SSM Parameter Store | model-version / shadow / canary pointers |

New CDK (proposed `TrainingStack`): the S3 buckets + lifecycle, Glue job + schedule, the
Step Functions state machine, SageMaker execution role (least-privilege to the training
bucket and ECR), and the three SSM parameters. No change to `AgenticStack`/
`KnowledgeBaseStack` beyond the supervisor emitting episode records and a training-bucket
write grant.

---

## 13. Metrics & success criteria

Track per model version, on live traffic and eval:

- **Task success rate** (episode `outcome == success`) — primary.
- **First-attempt pick success** (no `needs_closer` retry) — planner+detector quality.
- **Guardrail-violation rate** (how often the validator had to correct the plan) — should
  fall toward zero as preference-tuning takes effect.
- **Detection centre-pixel error** and **hallucination rate** (boxes with no confirmed
  object).
- **Interventions / e-stops per task** — operator toil.
- **Mean tool calls per task** — efficiency (fewer re-plans).

A version is "better" only if success rate and first-attempt pick rate improve **and** no
metric regresses beyond a set tolerance, **and** the golden set is fully green.

---

## 14. Risks & mitigations

| Risk | Mitigation |
|---|---|
| **Feedback loop / self-reinforcement** (model trained on its own outputs drifts) | Only *robot-confirmed* successes are positive labels; failures never become targets; keep a frozen golden set the model can't train on. |
| **Distribution collapse** (overfits the demo table) | Dedup + per-scene caps + class balancing; require scene diversity before a fine-tune. |
| **Data leakage** (val/test correlated with train) | Time-based split by session, never random. |
| **Silent regression** | Three-bar eval + shadow + canary + any-golden-regression-fails rule; instant SSM rollback. |
| **Reward mislabelling** (robot reported success but actually missed) | This is the central risk and the reason for Stage 0. Labels come from the third-party verifier, never the robot's self-report; self-report/verified discrepancies are captured as hard negatives, not silently trusted. |
| **Verifier is itself wrong** | The camera verifier is audited against human labels; agreement below threshold pauses auto-labelling and falls back to human-only. Prefer a different model (Claude) as verifier than the trained model (Cosmos) so blind spots don't correlate. |
| **Sparse data early on** | Start with retrieval (KB) doing the heavy lifting; gate fine-tunes on a minimum episode count; augment with Isaac Sim / Cosmos Transfer synthetic scenes. |
| **Cost** | LoRA on spot; weekly cadence not per-episode; shadow uses logged frames, no extra robot time. |
| **Catastrophic forgetting** | LoRA over frozen base; keep base general capabilities in the eval set; blend a slice of original instruction data into SFT. |

---

## 15. Phased rollout

1. **Phase 0 — Instrumentation + verification.** Add episode logging, the training bucket,
   an after-action frame capture, and a verifier (start with human thumbs-up/down in the
   chat UI + a Bedrock/Claude camera judge). Ship first; it is pure observation and unlocks
   everything else. **Do not train on any episode that lacks a verified label.** A fixed
   third-person camera can be added here or in Phase 1.
2. **Phase 1 — Offline dataset + eval harness.** Build the labelling job and the golden
   test set. Validate labels by hand on a sample. No training yet.
3. **Phase 2 — First LoRA SFT + offline gate.** Train, evaluate offline only, compare to
   prod. Do not serve.
4. **Phase 3 — Shadow.** Serve candidate in shadow on live traffic; compare.
5. **Phase 4 — Canary + promote.** Opt-in canary, then human promotion via SSM.
6. **Phase 5 — Preference tuning (DPO) + recurrence-driven KB→dataset promotion.** Close
   the loop fully.

Each phase is independently valuable and safe to stop at.

---

## 16. Open questions

- **Cosmos 3 fine-tuning support:** confirm the exact fine-tune recipe/toolchain NVIDIA
  supports for this checkpoint (LoRA target modules, chat template) and that the resulting
  adapter loads in the deployed vLLM version. This gates Phase 2.
- **Frame sufficiency:** is a single frame per Cosmos call enough, or do planning errors
  need a short clip (the robot streams to KVS already)? Start single-frame; revisit if
  eval shows temporal errors.
- **Human feedback:** add a thumbs-up/down in the chat UI to capture operator judgement on
  ambiguous "partial" outcomes the robot status can't classify.
- **Multi-adapter serving:** if planning and detection diverge in data needs, do we serve
  two adapters or one merged model? Decide after Phase 2 metrics.
