# Cosmos 3 Nano Fine-Tuning Toolchain — Findings

**Question (design doc §Open):** can THIS `nvidia/Cosmos3-Nano` checkpoint be fine-tuned
(LoRA), and will an adapter load into the deployed vLLM? Answer: **Yes, supported.**

## Evidence

- **NVIDIA-TAO `post_train_cosmos3_lora`** — official tutorial for **LoRA post-training the
  Cosmos 3 Nano VLM** (VQA task) via TAO Skill Bank.
  https://github.com/NVIDIA-TAO/tao-tutorials/.../post_train_cosmos3/post_train_cosmos3_lora.md
- **NVIDIA blog "Post-Train NVIDIA Cosmos 3 in One Day Using Agent Skills"** — Cosmos 3 +
  TAO + LoRA, 54.41% → 93.35% on a driving-safety VQA dataset in < 1 day.
- **NVIDIA NIM LoRA** — serve a base model plus one or more fine-tuned adapters without
  retraining/rebuilding; adapters are small and swappable at inference. Matches our
  shadow → canary → promote design (swap adapter, flip SSM `model-version`).
- **NVIDIA/cosmos cookbook** — Cosmos 3 recipes "train on **structured-JSON captions
  (`caption_json`), the model's native prompt format**, so training stays aligned with
  inference."

## Concrete requirements this imposes on our pipeline

1. **Training format must match inference.** Our `cosmos_plan`/`detect_objects` prompts
   send `messages` with image + text and expect JSON out. Training pairs must be built in
   the SAME chat/JSON format the model sees at inference, not an ad-hoc format. The Phase 1
   dataset builder emits records in this message/JSON shape.
2. **Method:** LoRA (parameter-efficient) — trains a small adapter, base frozen; single
   GPU feasible; adapter is portable and swappable. This is what our Phase 2 job will use.
3. **Serving:** the deployed vLLM must be started with LoRA-adapter support enabled
   (`--enable-lora` / adapter path) so a promoted adapter loads without a rebuild. Verify
   the running vLLM version supports this; if not, that is a serving-side config change,
   not a blocker to training.
4. **DPO/preference tuning:** the TAO path documents SFT/LoRA; preference (DPO/ORPO) may
   require a different trainer. For Phase 2 v1, plan **SFT LoRA** on positive trajectories
   first; treat DPO on discrepancy pairs as a follow-up once SFT is proven.

## Implementation status (Phase 2)

- **Trainer implemented** (open-source path): `finetune/train.py` runs LoRA SFT via
  Hugging Face `transformers` + `peft` + `trl`. No NVIDIA TAO required. The TAO Skill
  Bank / Agent path (natural-language-driven) remains a viable alternative to wire later.
- **Hyperparameters pinned** from the NVIDIA "Post-Train Cosmos 3 in One Day" tutorial's
  single-LoRA-run reference: rank 16, alpha 256, targets `q_proj`/`v_proj`, lr 1e-5,
  1 epoch. (The tutorial's AutoML sweep later found rank 64 / alpha 2048 stronger — treat
  the pinned values as a validated starting point, not the optimum.)
- **Requirements:** `finetune/requirements.txt`, with exact pins. Cosmos 3 uses a custom
  `cosmos3_omni` architecture; the pinned `transformers==5.25.1` release recognizes it. Do not
  install `transformers` from git main: update the pin to a newer tested release instead.

## Serving the fine-tuned model — IMPORTANT correction

The NVIDIA tutorial states that, unlike LLaMA-style NIMs (which serve base + a standalone
LoRA adapter directory), the **Cosmos 3 Reasoner NIM expects a MERGED checkpoint** (base
weights fused with the LoRA adapter), NOT a bare adapter. So the dynamic-LoRA
`NIM_PEFT_SOURCE` path does not apply here. Promotion must:

1. Merge the trained LoRA adapter into the base (`peft` `merge_and_unload`), producing a
   full merged checkpoint.
2. Point the NIM endpoint at that merged checkpoint.

`promote.py`'s current dynamic-LoRA assumption should be revisited accordingly.

## Still to confirm before a production run

- Exact chat template Cosmos 3 Nano expects (train.py uses the tokenizer's
  `apply_chat_template`; verify it matches the served NIM's format).
- GPU sizing: `train.py` defaults assume a single L40S (48GB) with gradient checkpointing
  + bf16. The 16B base may need more headroom; the tutorial used 8× A100 80GB.

## Bottom line

The fine-tune phase is **viable** and aligns with the design. Nothing here blocks building
Phase 1 (dataset builder + eval/golden set). The actual fine-tune stays deferred behind the
data-readiness gate; when it runs, use the TAO Cosmos 3 LoRA recipe and match the
`caption_json`/messages inference format.
