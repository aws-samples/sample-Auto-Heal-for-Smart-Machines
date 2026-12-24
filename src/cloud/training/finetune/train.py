#!/usr/bin/env python3
"""Phase 2 — Cosmos 3 Nano LoRA fine-tune ENTRY.

Training-job entry point (runs inside a SageMaker Training job / GPU container). It:
  1. loads config.yaml,
  2. HARD-REFUSES to train unless the dataset manifest reports gate_passed: true,
  3. loads the planner SFT dataset (messages/JSON chat format from build_dataset.py),
  4. runs LoRA supervised fine-tuning of nvidia/Cosmos3-Nano via HF transformers + peft,
  5. writes the LoRA adapter to the output dir (SageMaker uploads it to S3).

This is the OPEN-SOURCE path (transformers + peft + trl) — no NVIDIA TAO required.
The TAO Skill Bank / Agent path is an alternative that can be wired later; the LoRA
hyperparameters here are pinned from the NVIDIA "Post-Train Cosmos 3 in One Day" tutorial
(rank 16, alpha 256, q_proj/v_proj targets, lr 1e-5, 1 epoch).

HARD SAFETY: it REFUSES to train unless the dataset manifest reports gate_passed: true.
No amount of --force overrides that — training on non-ready data is exactly what the
gate is designed to prevent.

Usage:
    # local wiring/validation (no GPU work):
    python3 train.py --config config.yaml --dry-run

    # real run (inside a GPU container; SageMaker sets SM_CHANNEL_TRAIN / SM_MODEL_DIR):
    python3 train.py --config config.yaml
"""

import argparse
import datetime
import json
import os
import tempfile

try:
    import yaml
except Exception:
    yaml = None
import boto3


# SageMaker convention: training data is mounted here, model artifacts written here.
SM_MODEL_DIR = os.environ.get("SM_MODEL_DIR", "/opt/ml/model")
SM_CHANNEL_TRAIN = os.environ.get("SM_CHANNEL_TRAIN", "/opt/ml/input/data/train")


def _load_config(path):
    with open(path) as f:
        if yaml:
            return yaml.safe_load(f)
        raise RuntimeError("pyyaml required to parse config")


def _read_manifest(s3, bucket, version):
    key = f"datasets/{version}/manifest.json"
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception as e:
        return {"_error": f"no manifest at s3://{bucket}/{key}: {e}"}


def _resolve_train_files(cfg, s3):
    """Return local paths to train/val JSONL.

    Prefers the SageMaker-mounted channel (SM_CHANNEL_TRAIN). Falls back to downloading
    from S3 (for local runs / testing outside SageMaker).
    """
    version = cfg["data"]["version"]
    bucket = cfg["data"]["bucket"]
    train_rel = cfg["data"]["planner_sft"]           # e.g. datasets/v1/planner_sft/train.jsonl
    val_rel = cfg["data"].get("planner_sft_val")

    # 1) SageMaker channel (files mounted locally)
    ch_train = os.path.join(SM_CHANNEL_TRAIN, "train.jsonl")
    ch_val = os.path.join(SM_CHANNEL_TRAIN, "val.jsonl")
    if os.path.exists(ch_train):
        return ch_train, (ch_val if os.path.exists(ch_val) else None)

    # 2) Download from S3 to a private temporary directory
    local_dir = tempfile.mkdtemp(prefix="ah-sft-")
    local_train = os.path.join(local_dir, "train.jsonl")
    s3.download_file(bucket, train_rel, local_train)
    local_val = None
    if val_rel:
        try:
            local_val = os.path.join(local_dir, "val.jsonl")
            s3.download_file(bucket, val_rel, local_val)
        except Exception:
            local_val = None
    return local_train, local_val


def _load_jsonl(path):
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _to_prompt_completion(example):
    """Reshape a planner_sft example into TRL's conversational prompt-completion format.

    The builder emits: {messages:[{role,content}...], target: "<plan json string>"}.
    TRL's SFTTrainer, given a conversational prompt-completion dataset, applies the model's
    chat template itself and (by default) computes loss on the COMPLETION only — i.e. the
    plan JSON, not the system/user prompt. So we hand it:
        prompt     = the system+user messages (the GOAL)
        completion = a single assistant turn carrying the target plan JSON
    This keeps training aligned with inference (messages in, plan JSON out) and means the
    model only pays loss on producing the plan.
    """
    return {
        "prompt": list(example["messages"]),
        "completion": [{"role": "assistant", "content": example["target"]}],
    }


def _train_lora(cfg, train_path, val_path, output_dir):
    """Real LoRA SFT of Cosmos 3 Nano via transformers + peft + trl.

    Cosmos 3 Nano is an OMNI-modal (cosmos3_omni) model, not a plain causal LM. Per the
    transformers model doc, the Reasoner tower is a thin subclass of Qwen3-VL and MUST be
    loaded with `Cosmos3OmniForConditionalGeneration` + `AutoProcessor` (loading it with
    `AutoModelForCausalLM` raises "Unrecognized configuration class ... Cosmos3OmniConfig").
    Our planner-SFT data is text-only (goal -> plan JSON); the Reasoner accepts text-only
    input, so no images are needed, but we still go through the processor + VLM model class.

    Deferred imports so the file stays inspectable / --dry-run works without the heavy ML
    stack installed. In the training container these are present.
    """
    import torch
    from datasets import Dataset
    from transformers import AutoProcessor, Cosmos3OmniForConditionalGeneration
    from peft import LoraConfig
    from trl import SFTConfig, SFTTrainer

    base_model = cfg["base_model"]
    # Pinned Hugging Face commit: the model loads with trust_remote_code.
    revision = cfg["base_model_revision"]
    lora_cfg = cfg["lora"]
    tr = cfg["train"]

    print(f"Loading processor + base model (cosmos3_omni): {base_model}@{revision}")
    processor = AutoProcessor.from_pretrained(base_model, revision=revision, trust_remote_code=True)  # nosec B615 - revision is base_model_revision from config.yaml (a commit)

    model = Cosmos3OmniForConditionalGeneration.from_pretrained(  # nosec B615 - revision is base_model_revision from config.yaml (a commit)
        base_model,
        revision=revision,
        dtype=torch.bfloat16 if tr.get("bf16", True) else torch.float16,
        trust_remote_code=True,
        device_map="auto",
    )
    if tr.get("gradient_checkpointing", True):
        model.gradient_checkpointing_enable()
        model.config.use_cache = False

    # LoRA adapter config. target_modules (q_proj/v_proj) exist in the Qwen3-VL-style
    # attention of the Reasoner tower. Passed to SFTTrainer, which applies PEFT itself.
    peft_config = LoraConfig(
        r=int(lora_cfg["r"]),
        lora_alpha=int(lora_cfg["alpha"]),
        lora_dropout=float(lora_cfg.get("dropout", 0.05)),
        target_modules=list(lora_cfg["target_modules"]),
        bias="none",
        task_type="CAUSAL_LM",
    )

    # Conversational prompt-completion dataset — TRL applies the chat template and computes
    # loss on the completion (the plan) only.
    def _build_ds(path):
        rows = _load_jsonl(path)
        return Dataset.from_list([_to_prompt_completion(r) for r in rows])

    train_ds = _build_ds(train_path)
    eval_ds = _build_ds(val_path) if val_path else None
    print(f"train examples: {len(train_ds)}"
          + (f", val examples: {len(eval_ds)}" if eval_ds is not None else ""))

    # SFTConfig (not TrainingArguments). max_length=None is REQUIRED for VLMs so truncation
    # never drops multimodal/image tokens (harmless for our text-only data, required for the
    # VLM code path TRL uses once the model is a *ForConditionalGeneration).
    args = SFTConfig(
        output_dir=output_dir,
        num_train_epochs=float(tr.get("epochs", 1)),
        per_device_train_batch_size=int(tr.get("batch_size", 4)),
        gradient_accumulation_steps=int(tr.get("grad_accum_steps", 2)),
        learning_rate=float(tr.get("learning_rate", 1e-5)),
        # transformers v5 (the training container ships 5.19) REMOVED `warmup_ratio` in
        # favor of `warmup_steps`. Our runs are tiny (few total steps), so warmup is near
        # meaningless; default to 0 steps and allow an explicit override via config.
        warmup_steps=int(tr.get("warmup_steps", 0)),
        weight_decay=float(tr.get("weight_decay", 0.0)),
        bf16=bool(tr.get("bf16", True)),
        gradient_checkpointing=bool(tr.get("gradient_checkpointing", True)),
        max_length=None,  # VLM: do not truncate (would risk dropping multimodal tokens)
        logging_steps=10,
        save_strategy="epoch",
        eval_strategy="epoch" if eval_ds is not None else "no",
        seed=int(tr.get("seed", 42)),
        report_to="none",
    )

    trainer = SFTTrainer(
        model=model,
        args=args,
        train_dataset=train_ds,
        eval_dataset=eval_ds,
        processing_class=processor,
        peft_config=peft_config,
    )

    print("Starting LoRA SFT ...")
    trainer.train()

    # Save the LoRA adapter (small; base weights are untouched) + the processor.
    print(f"Saving LoRA adapter to {output_dir}")
    trainer.model.save_pretrained(output_dir)
    processor.save_pretrained(output_dir)

    # Record what produced this adapter for provenance / registry metadata.
    with open(os.path.join(output_dir, "training_meta.json"), "w") as f:
        json.dump({
            "base_model": base_model,
            "method": "lora",
            "model_class": "Cosmos3OmniForConditionalGeneration",
            "lora": lora_cfg,
            "train": tr,
            "dataset_version": cfg["data"]["version"],
            "finished_at": datetime.datetime.utcnow().isoformat() + "Z",
        }, f, indent=2)
    print("LoRA fine-tune complete.")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "config.yaml"))
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--output-dir", default=SM_MODEL_DIR,
                    help="where to write the LoRA adapter (SageMaker uploads SM_MODEL_DIR to S3)")
    ap.add_argument("--dry-run", action="store_true", help="validate config + gate, do not train")
    args = ap.parse_args(argv)

    cfg = _load_config(args.config)
    # The pipeline passes the training bucket via the job environment so this step reads
    # the SAME bucket BuildDatasetGate wrote to. config.yaml's value is only the fallback
    # for local/standalone runs.
    if os.environ.get("TRAINING_BUCKET"):
        cfg["data"]["bucket"] = os.environ["TRAINING_BUCKET"]
    if not cfg["data"].get("bucket"):
        # Same default as the pipeline: the account/region-scoped TrainingStack bucket.
        acct = boto3.client("sts", region_name=args.region).get_caller_identity()["Account"]
        cfg["data"]["bucket"] = f"auto-heal-training-{acct}-{args.region}"
    bucket = cfg["data"]["bucket"]
    version = cfg["data"]["version"]
    s3 = boto3.client("s3", region_name=args.region)

    print(f"=== Phase 2 LoRA fine-tune ({cfg['base_model']}, method={cfg['method']}) ===")
    print(f"dataset: s3://{bucket}/datasets/{version}/")

    manifest = _read_manifest(s3, bucket, version)
    if "_error" in manifest:
        print(f"❌ {manifest['_error']}")
        print("   Run build_dataset.py first; it only writes a manifest when the gate passes.")
        return 2

    gate_passed = bool(manifest.get("gate_passed"))
    print(f"dataset manifest: built_at={manifest.get('built_at')} gate_passed={gate_passed} "
          f"counts={manifest.get('counts')}")

    # HARD GATE — the whole point of the closed loop.
    if not gate_passed:
        print("\n❌ REFUSING to train: dataset gate did NOT pass. Accumulate more "
              "successful, human-validated, diverse episodes and rebuild the dataset.")
        return 3

    # Config sanity: unresolved recipe placeholders must be pinned before a real run.
    todo = [k for k, v in _flatten(cfg).items() if isinstance(v, str) and "TODO_CONFIRM" in v]
    if todo:
        print(f"\n❌ Config has unresolved recipe placeholders: {todo}. Pin them before training.")
        return 4

    if args.dry_run:
        print("\n--dry-run: config + gate OK. (Would load the dataset and launch LoRA SFT here.)")
        return 0

    # Resolve the training data (SageMaker channel or S3 download), then train.
    train_path, val_path = _resolve_train_files(cfg, s3)
    print(f"train file: {train_path}" + (f", val file: {val_path}" if val_path else ""))

    run_id = f"cosmos3-nano-{version}-{datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%S')}"
    print(f"\nlaunching LoRA training run {run_id} ...")
    _train_lora(cfg, train_path, val_path, args.output_dir)
    return 0


def _flatten(d, prefix=""):
    out = {}
    for k, v in (d or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


if __name__ == "__main__":
    raise SystemExit(main())
