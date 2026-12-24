#!/usr/bin/env python3
"""Cosmos 3 closed-loop training — SageMaker Pipeline definition (SageMaker Python SDK v3).

Defines (and `upsert`s) the training Pipeline so it appears in SageMaker Studio with a
VISUAL DAG, per-execution status, and feeds the Model Registry. Triggering an execution of
THIS pipeline is the single, complete path to post-train Cosmos 3 Nano — there are no
manual side-steps. The input is Isaac Sim episodes in the training S3 bucket
(s3://<bucket>/sim_episodes/); the build step reads them directly.

DAG (unchanged from the original design):
  BuildDatasetGate (Processing)   # readiness gate; reads sim_episodes/, writes
        │                         #   datasets/vN/planner_sft/* + manifest.json
  LoRAFineTuneFromBase (Training) # Cosmos 3 Nano LoRA via transformers+peft+trl,
        │                         #   FROM BASE (non-iterative); re-checks the gate
  GoldenEval (Processing)         # offline golden-set gate on the candidate adapter;
        │                         #   emits eval_report.json {"passed": true|false}
  GoldenGate (ConditionStep)      # any golden regression -> stop, do not register
        │  passed == true
  RegisterAdapter (ModelStep)     # -> Model Package Group auto-heal-cosmos3-planner,
                                  #    status PendingManualApproval (human approves in Studio)

After a human APPROVES the package in the registry, promote.py syncs that approved LoRA
adapter to the NIM endpoint's LOCAL_PEFT_DIRECTORY (dynamic LoRA) — see promote.py. The
registered package is the approval gate + provenance record; real serving is the NIM
endpoint, so the registry inference_instances are metadata only (not a deploy target).

SDK v3 NOTES (this file targets SDK v3 ONLY — v2 is not used anywhere):
  - Pipelines/steps moved to sagemaker.mlops.workflow (Pipeline, ProcessingStep,
    TrainingStep, ConditionStep, ModelStep).
  - Parameters / conditions / functions / properties moved to sagemaker.core.workflow.*.
  - Steps are built from "step args": you call processor.run(...) /
    model_trainer.train(...) / model_builder.register(...) under a PipelineSession, which
    returns a lazy args object, and pass it as step_args=... to the Step. (This replaces
    the v2 pattern of handing the estimator/processor to the Step directly.)
  - Training uses ModelTrainer running the real train.py (transformers+peft+trl) on a
    stock PyTorch DLC with requirements.txt — the same code path as a standalone run, so
    the pipeline and a direct run can never drift.

Usage:
    python3 pipeline_def.py upsert   --role-arn <MlopsRoleArn> --region us-east-2
    python3 pipeline_def.py run      --role-arn <MlopsRoleArn> --region us-east-2
    python3 pipeline_def.py describe --role-arn <MlopsRoleArn> --region us-east-2
    python3 pipeline_def.py definition
"""

import argparse
import os

PIPELINE_NAME = "auto-heal-cosmos3-training"
MODEL_PACKAGE_GROUP = "auto-heal-cosmos3-planner"

# finetune/ holds this file + train.py + requirements.txt + config.yaml (the training step
# source_dir). The Processing step scripts (build_dataset.py, eval_harness.py) live one
# level up in src/cloud/training/.
_FINETUNE_DIR = os.path.abspath(os.path.dirname(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_FINETUNE_DIR, ".."))
_BUILD_DATASET = os.path.join(_SCRIPTS_DIR, "build_dataset.py")
_EVAL_HARNESS = os.path.join(_SCRIPTS_DIR, "eval_harness.py")

# Stock PyTorch GPU training DLC (torch prebuilt; requirements.txt adds transformers/
# peft/trl at job start). Resolved per-region via image_uris.retrieve — no custom ECR
# image to build. A lightweight CPU DLC runs the build/eval Processing steps.
_TRAIN_DLC = {"framework": "pytorch", "version": "2.6.0", "py_version": "py312"}
_PROC_DLC = {"framework": "pytorch", "version": "2.6.0", "py_version": "py312"}


def default_training_bucket(region):
    """Training bucket: $TRAINING_BUCKET, else the account/region-scoped bucket
    TrainingStack creates (auto-heal-training-<account>-<region>). Never a bare
    global name, which anyone could register first. Fails if STS is unreachable."""
    env = os.environ.get("TRAINING_BUCKET")
    if env:
        return env
    import boto3
    acct = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
    return f"auto-heal-training-{acct}-{region}"


def _pipeline(role_arn, region, bucket=None, version="v1",
              train_instance_type="ml.g5.8xlarge", proc_instance_type="ml.m5.large",
              eval_instance_type="ml.g5.8xlarge"):
    """Build the v3 Pipeline object. """
    import boto3
    bucket = bucket or default_training_bucket(region)
    from sagemaker.core.helper.session_helper import Session
    from sagemaker.core.workflow.pipeline_context import PipelineSession
    from sagemaker.core import image_uris
    from sagemaker.core.processing import ScriptProcessor
    from sagemaker.core.shapes import (
        ProcessingInput, ProcessingS3Input, ProcessingOutput, ProcessingS3Output,
    )
    from sagemaker.core.workflow.parameters import ParameterString
    from sagemaker.core.workflow.properties import PropertyFile
    from sagemaker.core.workflow.functions import JsonGet
    from sagemaker.core.workflow.conditions import ConditionEquals

    from sagemaker.train import ModelTrainer
    from sagemaker.core.training.configs import SourceCode, Compute, InputData, StoppingCondition
    from sagemaker.serve.model_builder import ModelBuilder

    from sagemaker.mlops.workflow.pipeline import Pipeline
    from sagemaker.mlops.workflow.steps import ProcessingStep, TrainingStep
    from sagemaker.mlops.workflow.condition_step import ConditionStep
    from sagemaker.mlops.workflow.model_step import ModelStep

    boto_sess = boto3.Session(region_name=region)
    sm_session = Session(boto_session=boto_sess)
    # Steps must be built under a PipelineSession so .run()/.train()/.register() return
    # lazy "step args" (a pipeline definition) instead of launching jobs immediately.
    pipe_session = PipelineSession(boto_session=boto_sess)

    # DatasetVersion is the only pipeline parameter — the data SOURCE is fixed (Isaac Sim).
    ds_version = ParameterString(name="DatasetVersion", default_value=version)

    train_image = image_uris.retrieve(
        framework=_TRAIN_DLC["framework"], region=region, version=_TRAIN_DLC["version"],
        py_version=_TRAIN_DLC["py_version"], instance_type=train_instance_type,
        image_scope="training", sagemaker_session=sm_session)
    proc_image = image_uris.retrieve(
        framework=_PROC_DLC["framework"], region=region, version=_PROC_DLC["version"],
        py_version=_PROC_DLC["py_version"], instance_type=proc_instance_type,
        image_scope="training", sagemaker_session=sm_session)
    # GoldenEval loads a 16B VLM + adapter, so it needs a GPU DLC (resolved for the GPU
    # eval instance type), not the CPU processing image.
    eval_image = image_uris.retrieve(
        framework=_TRAIN_DLC["framework"], region=region, version=_TRAIN_DLC["version"],
        py_version=_TRAIN_DLC["py_version"], instance_type=eval_instance_type,
        image_scope="training", sagemaker_session=sm_session)

    train_prefix = f"s3://{bucket}/datasets/{version}/planner_sft/"

    # ----------------------------------------------------------------- 1. BuildDatasetGate
    # Reads Isaac Sim episodes directly from s3://<bucket>/sim_episodes/ (source is fixed),
    # applies the readiness gate, and writes datasets/<version>/planner_sft/* + manifest.
    # The step runs build_dataset.py in sim mode; sim is the authoritative oracle so the
    # human-validation gate checks are waived inside the builder.
    build_proc = ScriptProcessor(
        image_uri=proc_image, command=["python3"], role=role_arn,
        instance_type=proc_instance_type, instance_count=1,
        sagemaker_session=pipe_session, base_job_name="ah-build-dataset")
    build_args = build_proc.run(
        code=_BUILD_DATASET,
        arguments=["--source", "sim", "--bucket", bucket,
                   "--out-version", version, "--region", region],
        outputs=[ProcessingOutput(
            output_name="manifest",
            s3_output=ProcessingS3Output(
                s3_uri=f"s3://{bucket}/datasets/{version}/pipeline-build/",
                local_path="/opt/ml/processing/output",
                s3_upload_mode="EndOfJob"))],
    )
    build_step = ProcessingStep(name="BuildDatasetGate", step_args=build_args)

    # ------------------------------------------------------------- 2. LoRAFineTuneFromBase
    # Runs the REAL train.py (transformers+peft+trl) on the stock PyTorch DLC, FROM BASE.
    # train.py itself re-enforces the data gate (refuses unless manifest.gate_passed), and
    # reads the train channel at SM_CHANNEL_TRAIN + writes the adapter to SM_MODEL_DIR.
    source_code = SourceCode(
        source_dir=_FINETUNE_DIR, requirements="requirements.txt", entry_script="train.py")
    compute = Compute(
        instance_type=train_instance_type, instance_count=1, volume_size_in_gb=200)
    stopping = StoppingCondition(max_runtime_in_seconds=24 * 3600)
    model_trainer = ModelTrainer(
        training_image=train_image, role=role_arn, base_job_name="ah-cosmos3-lora",
        source_code=source_code, compute=compute, stopping_condition=stopping,
        sagemaker_session=pipe_session,
        hyperparameters={"config": "config.yaml", "region": region},
        environment={"DATASET_VERSION": version, "TRAIN_FROM": "base",
                     # train.py reads the manifest/dataset from THIS bucket (the one
                     # BuildDatasetGate wrote to), not config.yaml's fallback value.
                     "TRAINING_BUCKET": bucket,
                     "HF_HOME": "/opt/ml/input/data/hf-cache"})
    train_args = model_trainer.train(input_data_config=[
        InputData(channel_name="train", data_source=train_prefix)])
    train_step = TrainingStep(
        name="LoRAFineTuneFromBase", step_args=train_args, depends_on=[build_step.name])

    # --------------------------------------------------------------------- 3. GoldenEval
    # REAL golden-set gate: loads base Cosmos 3 Nano + the LoRA adapter produced by the
    # training step and scores THAT adapter on the golden cases, writing eval_report.json
    # ({"passed": true|false}). Runs on a GPU instance (loads a 16B VLM); eval_harness.py
    # pip-installs transformers/peft at startup since ScriptProcessor (unlike the training
    # step) does not auto-install requirements. The trained model.tar.gz is mounted as the
    # "model" input channel at /opt/ml/processing/model (SageMaker unpacks the tarball).
    eval_proc = ScriptProcessor(
        image_uri=eval_image, command=["python3"], role=role_arn,
        instance_type=eval_instance_type, instance_count=1, volume_size_in_gb=200,
        sagemaker_session=pipe_session, base_job_name="ah-golden-eval")
    eval_args = eval_proc.run(
        code=_EVAL_HARNESS,
        arguments=["--candidate", "checkpoint"],
        inputs=[ProcessingInput(
            input_name="model",
            s3_input=ProcessingS3Input(
                s3_uri=train_step.properties.ModelArtifacts.S3ModelArtifacts,
                local_path="/opt/ml/processing/model",
                s3_data_type="S3Prefix",
                s3_input_mode="File"))],
        outputs=[ProcessingOutput(
            output_name="eval",
            s3_output=ProcessingS3Output(
                s3_uri=f"s3://{bucket}/datasets/{version}/pipeline-eval/",
                local_path="/opt/ml/processing/output",
                s3_upload_mode="EndOfJob"))],
    )
    eval_report = PropertyFile(name="EvalReport", output_name="eval", path="eval_report.json")
    eval_step = ProcessingStep(
        name="GoldenEval", step_args=eval_args,
        property_files=[eval_report], depends_on=[train_step.name])

    # --------------------------------------------------------- 4. Register (gated by eval)
    # ModelBuilder points at the trained adapter artifact; .register() produces the
    # registration step args. Serving is the NIM endpoint (promote.py), so the registry
    # inference_instances are valid metadata only, not a deploy target. Approval is manual.
    model_builder = ModelBuilder(
        s3_model_data_url=train_step.properties.ModelArtifacts.S3ModelArtifacts,
        image_uri=train_image, role_arn=role_arn, sagemaker_session=pipe_session)
    register_args = model_builder.register(
        model_package_group_name=MODEL_PACKAGE_GROUP,
        content_types=["application/json"], response_types=["application/json"],
        inference_instances=["ml.g5.4xlarge"], transform_instances=["ml.g5.4xlarge"],
        approval_status="PendingManualApproval")
    register_step = ModelStep(name="RegisterAdapter", step_args=register_args)

    # GoldenGate: register ONLY if the golden eval reported passed == true.
    gate = ConditionStep(
        name="GoldenGate",
        conditions=[ConditionEquals(
            left=JsonGet(step_name=eval_step.name, property_file=eval_report, json_path="passed"),
            right=True)],
        if_steps=[register_step],
        else_steps=[])

    return Pipeline(
        name=PIPELINE_NAME,
        parameters=[ds_version],
        steps=[build_step, train_step, eval_step, gate],
        sagemaker_session=pipe_session,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["upsert", "run", "describe", "definition"])
    ap.add_argument("--role-arn")
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--bucket", default=None,
                    help="training bucket (default: $TRAINING_BUCKET, else auto-heal-training-<account>-<region>)")
    ap.add_argument("--version", default="v1")
    args = ap.parse_args()

    if args.action == "definition":
        # Human summary without AWS creds / SDK network calls.
        print(f"Pipeline: {PIPELINE_NAME}  (SageMaker SDK v3)")
        print("  input source: Isaac Sim episodes — s3://<bucket>/sim_episodes/ (fixed)")
        print("  steps: BuildDatasetGate -> LoRAFineTuneFromBase -> GoldenEval -> GoldenGate -> RegisterAdapter")
        print(f"  registry: {MODEL_PACKAGE_GROUP} (PendingManualApproval)")
        print("  training: real train.py (transformers+peft+trl) on PyTorch DLC, FROM BASE (non-iterative)")
        return 0

    if not args.role_arn:
        print("--role-arn required (from SageMakerMlopsStack output MlopsRoleArn)")
        return 2

    p = _pipeline(args.role_arn, args.region, bucket=args.bucket, version=args.version)

    if args.action == "upsert":
        p.upsert(role_arn=args.role_arn)
        print(f"✅ pipeline upserted — visible in SageMaker Studio → Pipelines ({PIPELINE_NAME}). "
              "Definition only; no execution started. Run it with: "
              "python3 pipeline_def.py run --role-arn <arn> --region <region>")
    elif args.action == "run":
        # upsert-then-start so a run always reflects the current definition.
        p.upsert(role_arn=args.role_arn)
        execution = p.start()
        print(f"✅ pipeline execution STARTED for {PIPELINE_NAME}.")
        print(f"   execution ARN: {getattr(execution, 'arn', '(see Studio)')}")
        print("   Watch progress: SageMaker Studio → Pipelines → "
              f"{PIPELINE_NAME}, or execution.wait().")
    elif args.action == "describe":
        print(p.describe())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
