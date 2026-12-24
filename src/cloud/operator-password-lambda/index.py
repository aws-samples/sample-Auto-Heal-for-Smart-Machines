"""
CloudFormation custom-resource handler: set the viewer operator's Cognito
password to the value stored in Secrets Manager, as a PERMANENT password.

Why a dedicated Lambda-backed custom resource (not cr.AwsCustomResource):
the generic single-call wrapper, with a changing physicalResourceId, makes
CloudFormation REPLACE the resource (create-new then delete-old), and that
lifecycle did not deterministically leave the Cognito password set — the
operator password kept drifting from the secret across ViewerStack redeploys.

This handler instead:
  - keeps a STABLE PhysicalResourceId (no replace/delete churn),
  - runs adminSetUserPassword(Permanent=true) on BOTH Create and Update, as its
    single deterministic action, reading the current secret value at run time,
  - is a no-op on Delete (and still reports SUCCESS so stack delete/rollback
    never hangs).

It re-runs on every deploy because the stack passes a changing `Trigger`
property, so the password is re-asserted from the secret every time — but
without the replacement semantics that broke the previous approach.
"""

import json
import logging
import urllib.request

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

cognito = boto3.client("cognito-idp")
secrets = boto3.client("secretsmanager")

PHYSICAL_ID = "operator-password-setter"


def _send(event, context, status, reason=""):
    """Minimal CFN response sender (no cfnresponse dependency)."""
    body = json.dumps(
        {
            "Status": status,
            "Reason": reason or f"See CloudWatch log stream {context.log_stream_name}",
            "PhysicalResourceId": PHYSICAL_ID,
            "StackId": event["StackId"],
            "RequestId": event["RequestId"],
            "LogicalResourceId": event["LogicalResourceId"],
            "Data": {},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        event["ResponseURL"], data=body, method="PUT",
        headers={"content-type": "", "content-length": str(len(body))},
    )
    urllib.request.urlopen(req)  # noqa: S310 (CFN presigned S3 URL)  # nosec B310


def handler(event, context):
    logger.info("event: %s", json.dumps({k: v for k, v in event.items() if k != "ResponseURL"}))
    req_type = event["RequestType"]
    props = event.get("ResourceProperties", {})
    try:
        if req_type == "Delete":
            # Nothing to undo — leaving the user's password in place is correct.
            _send(event, context, "SUCCESS", "Delete is a no-op")
            return

        user_pool_id = props["UserPoolId"]
        username = props["Username"]
        secret_id = props["SecretId"]
        secret_key = props.get("SecretKey", "password")

        secret_str = secrets.get_secret_value(SecretId=secret_id)["SecretString"]
        password = json.loads(secret_str)[secret_key]

        cognito.admin_set_user_password(
            UserPoolId=user_pool_id,
            Username=username,
            Password=password,
            Permanent=True,
        )
        logger.info("Operator sign-in configured in user pool %s", user_pool_id)
        _send(event, context, "SUCCESS", "Password set from secret")
    except Exception as e:  # noqa: BLE001 — must always respond or the stack hangs
        logger.exception("Failed to set operator password")
        # Report FAILED so the deploy surfaces the problem rather than silently
        # leaving a broken login.
        _send(event, context, "FAILED", str(e))
