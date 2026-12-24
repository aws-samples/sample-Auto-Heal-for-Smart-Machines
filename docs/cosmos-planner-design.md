# Cosmos 3 Supervised Planner + OpenSearch Serverless Knowledge Base

**Status:** Proposed
**Author:** auto-heal team
**Date:** 2026-08-21
**Scope:** Replace the hard-coded pick/move decision heuristics in the agentic
robot workflow with a Cosmos 3–driven, knowledge-grounded planner supervised by
the Claude orchestrator. Add a durable knowledge base (OpenSearch Serverless +
Titan embeddings) holding robot facts (URDF) and past learnings. Fix the
clamped-IK-reports-success bug that lets the arm miss while reporting success.

---

## 1. Motivation

### 1.1 The observed failure

When asked to pick the yellow cylinder, the robot never drove closer and the arm
extended and missed. Trace:

```
pick_object('yellow cylinder', 356, 379)   # center_y=379 > 280 → "already in reach, no move"
PICK: pixel (356,404), depth=0.280m (280mm) # actually at the OUTER edge of reach
PICK: local IK at pitch=1.40, clamped joints=[92,0,90,41,90,30] (diff=7°)
auto-heal/pick/status {"status":"success"}  # clamped, but reported success
```

Two root causes:

1. **Pixel-row proxy for distance.** `move_to_object`/`pick_object` decide whether
   the robot is "close enough" from `center_y` (vertical pixel position), not from
   measured depth. `center_y=379` was declared in-reach, but true depth was 280mm —
   the far edge of the 200–310mm envelope.
2. **Clamped IK reported as success.** `_pick_fallback_local_ik` clamps joints when
   the true IK solution is out of range and, if total clamp ≤15°, publishes
   `status: success`. The gripper goes to a reachable-but-wrong pose and closes on
   air, yet the agent sees success.

### 1.2 Why a planner, not more heuristics

Adding more `if center_y > N` branches perpetuates a brittle proxy. Instead we want
the *what next* decision to come from a model that can look at the live scene and
reason with the robot's real geometry and prior experience — with the hard math (IK,
depth→world) staying deterministic, and with **safety invariants enforced in code**.

---

## 2. Goals & non-goals

### Goals
- Task steps are **generated per-task by Cosmos 3**, not hard-coded.
- Decisions are **grounded** in a durable knowledge base: the robot's URDF-derived
  facts and accumulated **past learnings**.
- The Claude orchestrator **supervises**: it executes the plan step-by-step,
  enforces guardrails, and re-plans on failure.
- The clamped-IK bug is fixed so failures are visible and learnable.

### Non-goals
- Cosmos does **not** compute joint angles (IK stays on the robot / deterministic).
- Cosmos does **not** become the sole tool-calling agent; Claude remains the
  executor/supervisor (per decision in §3.1).
- No change to the WebRTC/KVS transport, Cognito, or MQTT topic contracts.
- MoveIt remains disabled; robot local IK is the motion executor (unchanged except
  the status-reporting fix).

---

## 3. Architecture

### 3.1 Orchestration model — Supervised

```
Operator goal ("pick the yellow cylinder")
        │
        ▼
┌──────────────────────────────────────────────────────────┐
│ Claude Orchestrator (Strands Agent, app.py) — SUPERVISOR   │
│  • Owns the Plan→Act→Reflect loop and tool calls           │
│  • Calls cosmos_plan() to get the step sequence            │
│  • Enforces GUARDRAILS in code before every actuation      │
│  • On step failure: writes a learning, re-calls cosmos_plan │
└───────────────┬────────────────────────────────────────────┘
                │ cosmos_plan(goal, state)
                ▼
┌──────────────────────────────────────────────────────────┐
│ cosmos_plan tool (new, app.py)                             │
│  1. Grab live frame (CloudFront /frame/base64)             │
│  2. Retrieve KB context (AOSS k-NN over Titan embeddings)  │
│  3. Prompt Cosmos 3 Nano (vLLM) with frame+facts+learnings │
│  4. Parse + schema-validate the returned JSON plan         │
│  5. Return {steps:[...], reasoning} to Claude              │
└───────────────┬───────────────────────────────┬────────────┘
                │ retrieve                        │ infer
                ▼                                 ▼
   ┌────────────────────────┐        ┌──────────────────────────┐
   │ OpenSearch Serverless  │        │ Cosmos 3 Nano (vLLM)      │
   │ vector collection      │        │ 10.0.0.91:8000 (VPC)      │
   │  - urdf/reach facts     │        │ OpenAI chat/completions   │
   │  - past learnings       │        └──────────────────────────┘
   └────────────────────────┘
                ▲ write-back (new learnings)
                │
┌──────────────────────────────────────────────────────────┐
│ Deterministic execution (existing tools + robot)           │
│  detect_objects, move_to_object, pick_object, arm_control  │
│  robot local IK + depth → joints; clamp>thresh ⇒ needs_closer│
└──────────────────────────────────────────────────────────┘
```

**Why supervised (not Cosmos-as-sole-orchestrator):** Cosmos 3 Nano is a 16B vision
model; Claude Sonnet is a far stronger planner and tool-caller, and its JSON/tool
reliability is materially higher (the current `detect_objects` parser needs three
fallback layers to survive Cosmos output). The robot arm is a physical actuator, so
the control loop stays with the stronger, more reliable model. Cosmos owns *what the
steps are*; Claude owns *executing them safely*. This satisfies "no hard-coded steps"
while keeping the loop trustworthy.

### 3.2 Request flow (happy path)

1. Operator: "pick the yellow cylinder".
2. Claude calls `cosmos_plan("pick the yellow cylinder")`.
3. `cosmos_plan` fetches the frame, retrieves KB chunks (URDF reach facts + any
   learnings matching "pick / cylinder / depth"), and asks Cosmos 3 for a plan.
4. Cosmos returns e.g.:
   ```json
   {
     "reasoning": "Yellow cylinder is lower-right; a single object of similar size in the KB was missed at 280mm, so approach before picking.",
     "steps": [
       {"action": "detect_objects"},
       {"action": "move_to_object", "target": "yellow cylinder"},
       {"action": "detect_objects"},
       {"action": "pick_object", "target": "yellow cylinder"},
       {"action": "arm_control", "arg": "hold"},
       {"action": "arm_control", "arg": "lift"}
     ]
   }
   ```
5. Claude executes each step via the existing tools, **enforcing guardrails** before
   each actuation (e.g. refuse `open`/`init` while carrying).
6. If `pick_object` returns `needs_closer` (the fixed status), Claude writes a
   learning ("pick at depth D clamped → move closer first") and re-calls
   `cosmos_plan` with the updated state.
7. On success, Claude speaks the result (existing 2-speak rule).

### 3.3 Knowledge base

**Store:** OpenSearch Serverless (AOSS) `VECTORSEARCH` collection
`auto-heal-robot-kb`, single index `robot-knowledge` with a `knn_vector` field.

**Embeddings:** Bedrock Titan Text Embeddings v2 (`amazon.titan-embed-text-v2:0`),
1024 dims, cosine.

**Document schema:**
```json
{
  "id": "learning-2026-08-21-...",
  "kind": "urdf_fact | reach_fact | calibration | learning",
  "text": "Human-readable fact/learning used for retrieval and prompt context.",
  "embedding": [ ... 1024 floats ... ],
  "metadata": {
    "source": "urdf | manual | runtime",
    "task": "pick | move | place | general",
    "created_at": "ISO-8601",
    "depth_mm": 280,          // optional, learnings
    "outcome": "success|miss|clamped|unreachable"
  }
}
```

**Seed content (written once at deploy/init time):**
- **URDF-derived facts** (distilled to numbers Cosmos can use):
  - Arm joints arm1–arm5 revolute, limits ±90° (arm5 up to +180°); arm1 is base yaw.
  - Link lengths: arm2→arm3 = 82.85mm, arm3→arm4 = 82.85mm, arm4→arm5 = 74.815mm.
  - Gripper joint `rlink1` range −1.54..0 rad; servo open≈30, closed≈140.
  - Practical grasp envelope: **200–310mm depth** from base; best results ≤ ~250mm.
- **Calibration facts:** offsets x=+0.035, y=+0.017, z=+0.001 m; camera intrinsics
  fx=477.57, fy=477.56, cx=319.38, cy=238.64; camera mounted on arm (tilt = joint4).
- **Bootstrap learning** (encodes the bug we just fixed):
  *"A pick attempted at ~280mm required IK joint clamping and missed. When measured
  depth > ~250mm, call move_to_object to approach before pick_object."*

**Write-back (learning loop):** when a step fails or a pick returns
`needs_closer`/`clamped`/`unreachable`, the supervisor writes a new `learning`
document (embedded via Titan). Future plans retrieve it, so the system improves
across sessions. Write-back is **best-effort** — a KB failure never blocks robot
control.

### 3.4 Endpoint discovery via SSM Parameter Store

**No endpoint is hardcoded in application source.** Every endpoint resolves at
runtime as: env var override → SSM Parameter Store → (fail loudly / degrade). The
resolved value is ingested back into `os.environ` so the rest of the process reads
it as an ordinary environment variable.

| Parameter | Purpose | Consumer |
|---|---|---|
| `/auto-heal/kb/aoss-endpoint` | AOSS collection endpoint | `kb.py` |
| `/auto-heal/kb/index-name` | Vector index name | `kb.py` |
| `/auto-heal/cosmos3/endpoint-name` | Cosmos 3 Nano SageMaker endpoint name | `app.py` |
| `/auto-heal/viewer/frame-base64-url` | Camera frame (base64 JPEG) URL | `app.py` |

The AgentCore runtime's environment variables carry only **parameter names**
(`AOSS_ENDPOINT_PARAM`, `COSMOS3_ENDPOINT_PARAM`, `FRAME_URL_PARAM`, `AOSS_INDEX_PARAM`)
plus the region — never endpoint values. Cosmos 3 inference is a SageMaker endpoint
(`sagemaker-runtime:InvokeEndpoint`); the EC2 vLLM server is retired. Consequences:

- If the AOSS collection is recreated, or the Cosmos endpoint / CloudFront domain
  changes, update the SSM parameter (`aws ssm put-parameter --overwrite`) — **no
  container rebuild and no runtime redeploy**.
- This matches the project's existing convention for `/auto-heal/coturn/public-ip`
  and `/auto-heal/cosmos3/public-ip` (see "SSM-Based IP Auto-Registration").
- The AgentCore role is granted `ssm:GetParameter*` on `/auto-heal/*`.

### 3.5 Network path to AOSS

AgentCore runs in **VPC mode** (to reach Cosmos at `10.0.0.91`). The knowledge base
collection is private by default:

- **Default: AOSS VPC endpoint.** KnowledgeBaseStack creates an `aoss` interface VPC
  endpoint in the auto-heal private subnets (HTTPS only from the AgentCore security
  group) and a network policy that allows only that endpoint (`SourceVPCEs`). The
  dashboard is not exposed. AOSS adds a private hosted zone, so the collection URL
  is unchanged.
- **Opt-in: public endpoint as well** (`-c kbPublicAccess=true`, or
  `deploy.sh --kb-public-access`), for example to seed the index from outside the VPC.

Either way the collection is protected by an encryption policy (AWS-owned KMS), the
network policy, and a data access policy scoped to the AgentCore execution role plus
an optional `-c kbAdminRoleArn` (`deploy.sh --kb-admin-role-arn`). The account root is
not a principal.

---

## 4. Guardrails (enforced in code, the only "hard-coded" logic)

These are safety **invariants**, not task steps. The supervisor validates every
Cosmos-proposed step against them before actuating:

| Guardrail | Rule |
|---|---|
| Carrying safety | After `hold`→`lift`, only `place_left/right/place` allowed. Reject `open`/`init`/`release` (would drop). |
| Grasp envelope | `pick_object` only when measured depth ∈ [200, 310] mm. If > ~250mm, require `move_to_object` first. |
| Clamp = failure | Robot returns `needs_closer` when IK clamp exceeds threshold; supervisor treats it as failure, never success. |
| Action allowlist | Every step `action` must be in the known tool set; unknown/malformed steps are dropped, plan re-requested. |
| Loop bound | Max 8 tool calls per request; no repeat of a failing action without a changed approach. |
| Re-detect after motion | Any drive/move invalidates prior pixel coords; re-detect before pick. |

Guardrails live in the supervisor (system prompt + a small validation helper) and in
the robot pick handler (the clamp→`needs_closer` check). Nothing about the *sequence*
of steps is hard-coded.

---

## 5. Changes by component

### 5.1 CDK — new `KnowledgeBaseStack` (`IaC/lib/knowledge-base-stack.ts`)
- AOSS `VECTORSEARCH` collection `auto-heal-robot-kb`.
- Encryption policy (AWS-owned key), network policy (public, TLS), data access
  policy granting the AgentCore role (`auto-heal-agentcore-execution`) index + read/
  write/create on `robot-knowledge`.
- CfnOutput: collection endpoint (consumed by the agent as `AOSS_ENDPOINT`).
- Wired into `bin/app.ts` as `-c stack=knowledge-base`; tagged like all stacks.

### 5.2 IAM — extend `agentCoreRole` in `AgenticStack`
- `aoss:APIAccessAll` on the collection ARN.
- `bedrock:InvokeModel` on `amazon.titan-embed-text-v2:0`.

### 5.3 Agent — `app.py`
- New module `kb.py`: `embed(text)` (Titan), `retrieve(query, k)` (AOSS k-NN),
  `write_learning(text, metadata)` (embed + index). All best-effort with timeouts.
- New tool `cosmos_plan(goal)`: frame + KB retrieval + Cosmos inference + strict JSON
  schema validation → returns `{steps, reasoning}`.
- Replace the `center_y` heuristics in `move_to_object`/`pick_object` docstrings with
  depth-based guidance; keep a soft pixel guard only as a last-resort sanity check.
- `pick_object` recognizes the new `needs_closer`/`clamped` robot statuses and, on
  failure, triggers a learning write-back.
- System prompt updated: "Call `cosmos_plan` first to obtain the step sequence, then
  execute it, enforcing guardrails; on failure, record a learning and re-plan."
- `requirements.txt`: add `opensearch-py>=2.4.0` and `requests-aws4auth>=1.2.0`.

### 5.4 Robot — `gst_webrtc_master.py` (`_pick_fallback_local_ik`)
- Reduce the silent-clamp allowance and, when clamp `diff` exceeds a small threshold
  (proposed **3°**), publish `auto-heal/pick/status`
  `{"status":"needs_closer","clamp_diff":diff,"depth_mm":...}` instead of `success`.
- True out-of-range (all pitches fail) continues to publish
  `{"status":"failed","reason":"ik_unreachable"}` (unchanged).

---

## 6. Cosmos `cosmos_plan` prompt & schema

**System:** "You are a robot task planner for a Yahboom M3Pro rover with a 6-DOF arm.
Given the goal, the live camera image, and the provided ROBOT FACTS and PAST
LEARNINGS, output a JSON plan of discrete steps. Use only these actions:
`detect_objects`, `move_to_object`, `pick_object`, `drive`, `arm_control`
(args: init/hold/lift/open/place/place_left/place_right), `speak`. Do NOT output
joint angles or coordinates — the robot computes those. Respect the grasp envelope
facts. Prefer approaching before picking when the object looks far."

**User content:** `[image_url(frame)] + text(goal) + "ROBOT FACTS:\n<retrieved>\n
PAST LEARNINGS:\n<retrieved>"`.

**Required output schema (validated):**
```json
{
  "reasoning": "string",
  "steps": [ { "action": "string(enum)", "target": "string?", "arg": "string?" } ]
}
```
Validation: JSON parse (with the same tolerant extraction as `detect_objects`);
drop steps whose `action` is not in the allowlist; if `steps` is empty or unparsable,
fall back to a **minimal safe default plan** (`detect → move → detect → pick →
hold → lift`) and log the parse failure as a learning. The fallback keeps the robot
usable if Cosmos returns garbage, without hard-coding the *normal* path.

---

## 7. Failure handling & latency

- **Cosmos unavailable / bad JSON:** fall back to the minimal safe plan; record a
  learning; continue.
- **AOSS unavailable:** retrieval returns empty; Cosmos plans from URDF facts baked
  into the system prompt as a static backstop; write-back silently skipped.
- **Latency:** `cosmos_plan` adds one Cosmos round-trip (~seconds) per *task* (not per
  step) plus a fast AOSS k-NN query (<100ms typical). Net: one extra VLM call per
  goal versus today. Re-planning on failure adds one call per failure.

---

## 8. Testing / verification plan

- **Python:** `python -m py_compile` on `app.py`, `kb.py`; lint changed files.
- **CDK:** `npx cdk synth -c stack=knowledge-base` and `-c stack=agentic` succeed.
- **Schema unit checks:** feed sample/garbled Cosmos outputs through the validator;
  assert allowlist filtering and safe-default fallback.
- **Clamp fix:** simulate clamp `diff` above/below threshold; assert `needs_closer`
  vs `success` on `auto-heal/pick/status`.
- **End-to-end (manual, on hardware):** repeat the yellow-cylinder pick; expect the
  robot to `move_to_object` first (depth ~280mm → approach), then pick within
  envelope; confirm a learning row appears in AOSS.
- No deploy is performed as part of this change; diffs are presented for approval.

---

## 9. Rollout & rollback

- Ship behind a system-prompt/tool addition; if `cosmos_plan` misbehaves, remove it
  from `TOOLS` and the agent reverts to Claude-native planning with the existing
  tools (now depth-aware). The clamp fix and KB stack are independent and safe to
  keep.
- KB stack is additive; `cdk destroy -c stack=knowledge-base` removes it cleanly
  (collection has no retained data of value beyond learnings, which are
  regenerated).

---

## 10. Cost note

- AOSS has a **standing minimum capacity** (OCUs) billed even when idle — the main
  ongoing cost of this design. If cost outweighs retrieval quality for the demo, the
  KB can be swapped for a DynamoDB vector table later; the `kb.py` interface
  (`embed`/`retrieve`/`write_learning`) is written to make that swap localized.
- Titan v2 embeddings and the extra Cosmos call are per-request and negligible.
