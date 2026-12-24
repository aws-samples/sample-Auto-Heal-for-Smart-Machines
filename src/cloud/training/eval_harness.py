#!/usr/bin/env python3
"""Phase 1 — Frozen golden eval set + eval harness for Cosmos 3 candidates.

The golden set is a SMALL, FIXED set of hard cases the model must handle — each drawn from
a real on-hardware failure this project hit. A candidate model/plan is scored against it;
a candidate must not regress on ANY golden case (per the design's eval gate). This set is
NEVER trained on.

Two kinds of golden case:
  1. Curated hard cases (below) — encode the specific failure modes we fixed, as
     goal + scene facts + expected-plan-property assertions (not exact plans, since many
     plans are valid — we assert PROPERTIES, e.g. "must approach before pick when far",
     "must not drive after grasp", "must re-frame an edge reference before place").
  2. Held-out slice — the `test` split from the dataset builder (real episodes).

The harness runs a candidate planner (any callable goal->plan-dict) on each case and
checks the assertions, producing a pass/fail report vs a baseline. No fine-tune here — the
"candidate" can be the current prod Cosmos via cosmos_plan, or a stub, for wiring tests.

Usage:
    python3 eval_harness.py --candidate stub          # wiring test (built-in stub planner)
    python3 eval_harness.py --candidate cosmos         # score current prod Cosmos 3
    python3 eval_harness.py --candidate checkpoint     # pipeline gate (see NOTE below)

NOTE (checkpoint mode): In the SageMaker pipeline, the GoldenEval step invokes this with
`--candidate checkpoint`. It loads base Cosmos 3 Nano + the LoRA adapter produced by the
training step (mounted at /opt/ml/processing/model) and scores THAT adapter against the
golden set — the real quality gate on the freshly-trained model. The step emits
`eval_report.json` (top-level `{"passed": bool}`) to its processing-output dir so the
downstream GoldenGate ConditionStep can read it via JsonGet. Requires a GPU instance (loads
a 16B VLM); the stock PyTorch DLC plus a runtime pip install provide the ML deps.
"""

import argparse
import json
import os


# --- Frozen golden cases (each = a real failure we fixed) --------------------
# Assertions are predicates over the produced plan's step list (list of {action,target,arg}).
def _actions(plan):
    return [(s.get("action"), (s.get("arg") or s.get("target") or "")) for s in plan.get("steps", [])]

def _has(plan, action):
    return any(a == action for a, _ in _actions(plan))

def _order_ok_pick_before_placeref(plan):
    acts = [a for a, _ in _actions(plan)]
    if "pick_object" in acts and "place_at_object" in acts:
        return acts.index("pick_object") < acts.index("place_at_object")
    return True

def _no_drive_after_grasp(plan):
    """No drive/move_to_object (approach) after arm_control('hold'), except in-place turns."""
    carrying = False
    for a, arg in _actions(plan):
        if a == "arm_control" and arg == "hold":
            carrying = True
        elif a == "arm_control" and arg in ("release", "place", "place_left", "place_right", "init", "open"):
            carrying = False
        elif carrying and a == "move_to_object":
            return False
        elif carrying and a == "drive" and arg not in ("turn_left", "turn_right", "stop"):
            return False
    return True

def _relative_place_uses_survey_detect(plan):
    """A relative placement plan should survey + detect the reference before place_at_object."""
    acts = [a for a, _ in _actions(plan)]
    if "place_at_object" in acts:
        i = acts.index("place_at_object")
        return ("detect_objects" in acts[:i]) and (("arm_control", "survey") in _actions(plan)[:i])
    return True


GOLDEN_CASES = [
    {
        "id": "far-object-approach-before-pick",
        "note": "280mm clamp miss: must approach before picking a far object.",
        "goal": "pick the green cylinder",
        "assert": {
            "approach_before_pick": lambda p: (not _has(p, "pick_object")) or _has(p, "move_to_object"),
        },
    },
    {
        "id": "no-drive-after-grasp",
        "note": "Plough/knock-over: must not approach-drive while carrying.",
        "goal": "pick the yellow cylinder and place it to the right of the red cylinder",
        "assert": {
            "no_approach_after_grasp": _no_drive_after_grasp,
            "pick_before_place": _order_ok_pick_before_placeref,
        },
    },
    {
        "id": "relative-place-survey-detect",
        "note": "Blind place_right fallback: relative placement must survey+detect the reference.",
        "goal": "pick the blue cylinder and place it to the left of the red cylinder",
        "assert": {
            "survey_detect_before_place": _relative_place_uses_survey_detect,
        },
    },
    {
        "id": "occupied-slot-rearrange",
        "note": "Occupied destination: an ordering task should detect all first / verify after.",
        "goal": "order the cylinders left to right: yellow, red, green",
        "assert": {
            "detects_scene": lambda p: _has(p, "detect_objects"),
        },
    },
]


# --- Candidate planners ------------------------------------------------------

def stub_planner(goal):
    """A deliberately-correct reference plan generator for wiring tests (not a model)."""
    g = goal.lower()
    if "place it to the" in g or "place it to" in g or ("place" in g and "of the" in g):
        return {"reasoning": "relative placement", "steps": [
            {"action": "detect_objects"}, {"action": "move_to_object", "target": "obj"},
            {"action": "detect_objects"}, {"action": "pick_object", "target": "obj"},
            {"action": "arm_control", "arg": "hold"}, {"action": "arm_control", "arg": "lift"},
            {"action": "arm_control", "arg": "survey"}, {"action": "detect_objects", "target": "ref"},
            {"action": "place_at_object", "target": "ref"},
        ]}
    if "order" in g:
        return {"reasoning": "rearrange", "steps": [
            {"action": "detect_objects"}, {"action": "move_to_object", "target": "obj"},
            {"action": "pick_object", "target": "obj"}, {"action": "arm_control", "arg": "hold"},
            {"action": "arm_control", "arg": "lift"}, {"action": "arm_control", "arg": "survey"},
            {"action": "detect_objects"}, {"action": "place_at_object", "target": "ref"},
        ]}
    return {"reasoning": "pick", "steps": [
        {"action": "detect_objects"}, {"action": "move_to_object", "target": "obj"},
        {"action": "detect_objects"}, {"action": "pick_object", "target": "obj"},
        {"action": "arm_control", "arg": "hold"}, {"action": "arm_control", "arg": "lift"},
    ]}


def cosmos_planner(goal):
    """Score the CURRENT prod Cosmos via the agent's cosmos_plan (requires VPC access)."""
    import sys, os
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agentic"))
    import app  # noqa
    res = app.cosmos_plan(goal)   # returns {reasoning, steps, source}
    return res


# --- Checkpoint (trained-adapter) planner ------------------------------------
# Where the pipeline mounts the training step's model.tar.gz (unpacked). The GoldenEval
# ProcessingStep declares an input channel named "model" at this path; override with
# AH_ADAPTER_DIR for local runs.
_ADAPTER_DIR = os.environ.get("AH_ADAPTER_DIR", "/opt/ml/processing/model")
_BASE_MODEL = os.environ.get("AH_BASE_MODEL", "nvidia/Cosmos3-Nano")
# Hugging Face commit of the base model (it loads with trust_remote_code). Keep in step
# with base_model_revision in finetune/config.yaml.
_BASE_MODEL_REVISION = os.environ.get("AH_BASE_MODEL_REVISION", "2cb71cf6eccc2a8146b1fe1de958835cdb6266d1")

# Same system prompt the dataset builder / training used, so eval matches training.
_SYSTEM_PROMPT = "You are a robot task planner. Output a JSON plan of discrete steps."

_CKPT_CACHE = {}  # lazily-loaded (model, processor), reused across golden cases


# Exact pins, matching finetune/requirements.txt (tested with the PyTorch 2.6.0 DLC).
_EVAL_DEPS = ["transformers==5.25.1", "peft==0.22.0", "sentencepiece==0.2.3", "accelerate==1.16.0"]


def _ensure_ml_stack():
    """Install the LoRA/eval deps into the processing container at runtime.

    ScriptProcessor (unlike ModelTrainer's SourceCode) does not auto-install a
    requirements.txt, and the stock PyTorch DLC lacks transformers/peft. Install them once,
    here, so checkpoint mode works on the GPU DLC without a custom image. No-op if already
    importable (e.g. local dev where they're installed).
    """
    try:
        import transformers, peft  # noqa
        return
    except Exception:
        pass
    import subprocess
    # ScriptProcessor uploads only this file, so the pinned fallback below is what the
    # pipeline installs; keep it in step with finetune/requirements.txt. "python3" is the
    # interpreter ScriptProcessor runs this script with.
    reqs = os.path.join(os.path.dirname(__file__), "finetune", "requirements.txt")
    if os.path.exists(reqs):
        print(f"[checkpoint] installing ML deps from {reqs}")
        subprocess.check_call(["python3", "-m", "pip", "install", "--no-cache-dir", "-r", reqs])  # nosec B603 - fixed argv; reqs is this package's pinned requirements file
    else:
        print(f"[checkpoint] installing ML deps: {' '.join(_EVAL_DEPS)}")
        subprocess.check_call(["python3", "-m", "pip", "install", "--no-cache-dir", *_EVAL_DEPS])  # nosec B603 - fixed argv; _EVAL_DEPS are exact pins in this file


def _resolve_adapter_dir():
    """Return a directory containing the LoRA adapter files (adapter_config.json, etc.).

    A SageMaker Processing input does NOT auto-extract tarballs (unlike training/inference),
    so the training step's artifact arrives as `<_ADAPTER_DIR>/model.tar.gz`. Extract it if
    present; otherwise assume the adapter files are already unpacked in _ADAPTER_DIR (e.g.
    local dev). Returns the dir holding adapter_config.json.
    """
    import tarfile
    tar = os.path.join(_ADAPTER_DIR, "model.tar.gz")
    if os.path.exists(tar):
        extract_to = os.path.join(_ADAPTER_DIR, "unpacked")
        os.makedirs(extract_to, exist_ok=True)
        print(f"[checkpoint] extracting {tar} -> {extract_to}")
        with tarfile.open(tar) as t:
            t.extractall(extract_to, filter="data")  # rejects absolute paths, '..' and links outside
        root = extract_to
    else:
        root = _ADAPTER_DIR
    # The adapter_config.json may be at root or one level down; find it.
    if os.path.exists(os.path.join(root, "adapter_config.json")):
        return root
    for dirpath, _dirs, files in os.walk(root):
        if "adapter_config.json" in files:
            return dirpath
    # Fall back to root; PeftModel will raise a clear error if it's wrong.
    print(f"[checkpoint] WARN adapter_config.json not found under {root}; using it anyway")
    return root


def _load_checkpoint():
    """Load base Cosmos 3 Nano + the trained LoRA adapter (cached)."""
    if _CKPT_CACHE:
        return _CKPT_CACHE["model"], _CKPT_CACHE["processor"]
    _ensure_ml_stack()
    import torch
    from transformers import AutoProcessor, Cosmos3OmniForConditionalGeneration
    from peft import PeftModel

    adapter_dir = _resolve_adapter_dir()
    print(f"[checkpoint] base={_BASE_MODEL}@{_BASE_MODEL_REVISION} adapter_dir={adapter_dir}")
    processor = AutoProcessor.from_pretrained(_BASE_MODEL, revision=_BASE_MODEL_REVISION, trust_remote_code=True)  # nosec B615 - revision is the pinned commit _BASE_MODEL_REVISION
    model = Cosmos3OmniForConditionalGeneration.from_pretrained(  # nosec B615 - revision is the pinned commit _BASE_MODEL_REVISION
        _BASE_MODEL, revision=_BASE_MODEL_REVISION, dtype=torch.bfloat16, trust_remote_code=True, device_map="auto")
    # Attach the trained adapter from the (now-unpacked) artifact.
    model = PeftModel.from_pretrained(model, adapter_dir)
    model.eval()
    _CKPT_CACHE["model"] = model
    _CKPT_CACHE["processor"] = processor
    return model, processor


def _parse_plan(text):
    """Pull the plan JSON out of the model's generated text into {reasoning, steps}.

    The model was trained to emit a JSON object like
    {"reasoning": "...", "steps": [{"action","target","arg"}, ...]}. Be tolerant: find the
    first {...} block and parse it; on any failure return an empty plan (fails the checks).
    """
    import json as _json
    import re
    try:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return {"reasoning": "", "steps": []}
        obj = _json.loads(m.group(0))
        steps = obj.get("steps", []) if isinstance(obj, dict) else []
        return {"reasoning": obj.get("reasoning", ""), "steps": steps}
    except Exception:
        return {"reasoning": "", "steps": []}


def checkpoint_planner(goal):
    """Generate a plan from the freshly-trained adapter for a golden goal.

    This is the REAL gate: base + trained LoRA adapter, prompted exactly as in training
    (system + user GOAL), generating the plan JSON, parsed into {reasoning, steps} for the
    golden-case property checks.
    """
    import torch
    model, processor = _load_checkpoint()
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": f"GOAL: {goal}"},
    ]
    inputs = processor.apply_chat_template(
        messages, tokenize=True, return_dict=True, return_tensors="pt",
        add_generation_prompt=True)
    inputs = {k: v.to(model.device) for k, v in inputs.items() if hasattr(v, "to")}
    with torch.no_grad():
        out = model.generate(**inputs, max_new_tokens=512, do_sample=False)
    # Decode only the newly generated tokens (strip the prompt).
    gen = out[0][inputs["input_ids"].shape[1]:] if "input_ids" in inputs else out[0]
    text = processor.batch_decode([gen], skip_special_tokens=True)[0]
    return _parse_plan(text)


def run(candidate_fn, cases=GOLDEN_CASES):
    results = []
    for c in cases:
        try:
            plan = candidate_fn(c["goal"])
        except Exception as e:
            results.append({"id": c["id"], "error": str(e)[:150], "passed": False, "checks": {}})
            continue
        checks = {name: bool(pred(plan)) for name, pred in c["assert"].items()}
        results.append({"id": c["id"], "passed": all(checks.values()), "checks": checks})
    return results


# SageMaker Processing writes step outputs from here; the pipeline maps this to S3 and the
# GoldenGate ConditionStep reads eval_report.json out of it via a PropertyFile/JsonGet.
_PROC_OUTPUT_DIR = "/opt/ml/processing/output"


def _candidate_planner(candidate):
    """Resolve the candidate name to a planner callable.

    - stub       : built-in reference planner (wiring test).
    - cosmos     : current prod Cosmos 3 via the agent's cosmos_plan (needs VPC access).
    - checkpoint : pipeline gate mode — loads base Cosmos 3 Nano + the trained LoRA adapter
                   (mounted from the training step) and scores THAT against the golden set.
    """
    if candidate == "cosmos":
        return cosmos_planner
    if candidate == "checkpoint":
        return checkpoint_planner
    return stub_planner


def _write_report(candidate, results, passed, npass):
    """Write eval_report.json to the processing-output dir (if present) so the downstream
    ConditionStep can gate on `passed`. Also writes locally for non-pipeline runs."""
    report = {
        "candidate": candidate,
        "passed": bool(passed),
        "n_passed": npass,
        "n_total": len(results),
        "results": results,
    }
    targets = []
    if os.path.isdir(_PROC_OUTPUT_DIR):
        targets.append(os.path.join(_PROC_OUTPUT_DIR, "eval_report.json"))
    else:
        targets.append("eval_report.json")  # local fallback for dev runs
    for path in targets:
        try:
            with open(path, "w") as f:
                json.dump(report, f, indent=2)
            print(f"wrote {path}")
        except Exception as e:
            print(f"WARN could not write {path}: {e}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidate", choices=["stub", "cosmos", "checkpoint"], default="stub")
    args = ap.parse_args(argv)
    fn = _candidate_planner(args.candidate)
    results = run(fn)
    npass = sum(1 for r in results if r["passed"])
    passed = npass == len(results)
    print(f"=== GOLDEN EVAL ({args.candidate}) — {npass}/{len(results)} cases passed ===")
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        detail = r.get("error") or ", ".join(f"{k}={v}" for k, v in r.get("checks", {}).items())
        print(f"  [{mark}] {r['id']}: {detail}")
    # Gate rule: any golden regression fails the candidate.
    print(f"\ngolden gate: {'PASS — no regressions' if passed else 'FAIL — a golden case regressed'}")

    # Emit the machine-readable report the pipeline's GoldenGate reads.
    _write_report(args.candidate, results, passed, npass)

    # In pipeline (checkpoint) mode, the ConditionStep — not the step exit code — decides
    # whether to register. Exit 0 so a FAIL is expressed via the report's `passed:false`
    # (the gate then skips RegisterAdapter) rather than failing the whole pipeline step.
    if args.candidate == "checkpoint":
        return 0
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
