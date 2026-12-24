"""CDK custom-resource handler — register (upsert) the Cosmos 3 training Pipeline.

This runs at `cdk deploy` time (invoked by the SageMakerMlopsStack custom resource,
via the cr.Provider framework). It imports the SAME `pipeline_def._pipeline(...)` used
for a manual/local run and calls `.upsert()`, so the pipeline that CDK registers can
never drift from `pipeline_def.py` — there is one definition, one code path.

After a successful deploy the Pipeline `auto-heal-cosmos3-training` exists in SageMaker
(visible in Studio). An operator then only has to START it — no manual `upsert` step:

    aws sagemaker start-pipeline-execution \\
        --pipeline-name auto-heal-cosmos3-training --region <region>

Lifecycle:
  Create / Update  -> build the definition and upsert it (idempotent; safe to repeat).
  Delete           -> delete the pipeline so a `cdk destroy` leaves nothing behind.
                      A missing pipeline on Delete is treated as success (idempotent).

The cr.Provider framework sends the CloudFormation response for us; we just return a
dict (or raise to signal failure). PhysicalResourceId is the pipeline name so a rename
triggers a proper replace.

NOTE: this handler only BUILDS and UPSERTS the definition (control-plane). It never
starts an execution — starting training stays an explicit, human-triggered action.
"""

import logging
import os
import sys

# The custom-resource asset is this finetune/ directory, so pipeline_def is importable
# as a sibling module. Make the import robust regardless of Lambda's cwd.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pipeline_def  # noqa: E402  (sibling module in the same asset)

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _props(event):
    """Resource properties from the custom resource, with sane fallbacks."""
    props = event.get("ResourceProperties", {}) or {}
    role_arn = props.get("RoleArn")
    if not role_arn:
        raise ValueError("RoleArn is required (pass the MLOps execution role ARN).")
    # Region: prefer the explicit property, else the Lambda's own region.
    region = props.get("Region") or os.environ.get("AWS_REGION") or "us-east-2"
    # None -> pipeline_def falls back to TRAINING_BUCKET, else auto-heal-training-<account>-<region>.
    bucket = props.get("Bucket") or None
    version = props.get("Version") or "v1"
    return role_arn, region, bucket, version


def _upsert(event):
    role_arn, region, bucket, version = _props(event)
    logger.info(
        "Upserting pipeline %s (region=%s, bucket=%s, version=%s)",
        pipeline_def.PIPELINE_NAME, region, bucket, version,
    )
    pipe = pipeline_def._pipeline(role_arn, region, bucket=bucket, version=version)
    pipe.upsert(role_arn=role_arn)
    logger.info("Pipeline %s upserted.", pipeline_def.PIPELINE_NAME)
    return {
        "PhysicalResourceId": pipeline_def.PIPELINE_NAME,
        "Data": {
            "PipelineName": pipeline_def.PIPELINE_NAME,
            "ModelPackageGroup": pipeline_def.MODEL_PACKAGE_GROUP,
            "Region": region,
        },
    }


def _delete(event):
    # Best-effort: remove the pipeline so `cdk destroy` is clean. A missing pipeline
    # (never created, or already gone) is success — Delete must be idempotent.
    _role_arn, region, _bucket, _version = _props(event)
    import boto3

    sm = boto3.client("sagemaker", region_name=region)
    name = pipeline_def.PIPELINE_NAME
    try:
        sm.delete_pipeline(PipelineName=name)
        logger.info("Deleted pipeline %s.", name)
    except sm.exceptions.ResourceNotFound:
        logger.info("Pipeline %s already absent on Delete — nothing to do.", name)
    except Exception as e:  # noqa: BLE001 — never fail a stack delete on cleanup.
        # Do not block `cdk destroy` on a cleanup error; log and move on.
        logger.warning("delete_pipeline(%s) failed (ignored on Delete): %s", name, e)
    return {"PhysicalResourceId": event.get("PhysicalResourceId", name)}


def handler(event, context):
    request_type = event.get("RequestType")
    logger.info("Custom resource %s", request_type)
    if request_type in ("Create", "Update"):
        return _upsert(event)
    if request_type == "Delete":
        return _delete(event)
    raise ValueError(f"Unexpected RequestType: {request_type}")
