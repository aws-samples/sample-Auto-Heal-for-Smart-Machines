"""
Lambda: auto-heal-iot-policy-attach (deployed by ViewerStack)

Attaches the WebViewerCognitoPolicy IoT policy to the caller's Cognito
identity. Called from the web viewer after login so the browser can connect
to IoT Core MQTT for the 3D digital twin. IoT Core authorises a Cognito
identity only when BOTH the IAM role and an IoT policy attached to that
identity allow the action, so without this the twin shows
"Not connected — model only".

Idempotent — safe to call on every login (attach-policy is a no-op if the
policy is already attached).

Target selection: when Lambda exposes the caller's Cognito identity
(context.identity), that identity is used and a mismatching identityId in the
payload is rejected. Otherwise the payload identityId is accepted only if it
is an existing Cognito identity in this account/region.
"""

import json
import logging
import os

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

iot_client = boto3.client("iot")
cognito_identity = boto3.client("cognito-identity")

POLICY_NAME = os.environ.get("POLICY_NAME", "WebViewerCognitoPolicy")


def _response(status, body):
    return {"statusCode": status, "body": json.dumps(body)}


def _caller_identity(context):
    ident = getattr(context, "identity", None)
    return getattr(ident, "cognito_identity_id", None) or None


def _identity_exists(identity_id):
    """True if identity_id is a Cognito identity of this account and region.

    DescribeIdentity only resolves identities in the caller's account/region.
    The policy grants nothing beyond the viewer's authenticated IAM role (IoT
    requires both), so attaching it to another identity here is not an
    escalation.
    """
    try:
        return bool(cognito_identity.describe_identity(IdentityId=identity_id).get("IdentityId"))
    except (cognito_identity.exceptions.ResourceNotFoundException,
            cognito_identity.exceptions.InvalidParameterException):
        return False


def handler(event, context):
    """Attach the IoT policy to the caller's Cognito identity."""
    try:
        body = json.loads(event.get("body", "{}")) if isinstance(event.get("body"), str) else (event or {})
        requested = body.get("identityId")
        caller = _caller_identity(context)

        if caller:
            if requested and requested != caller:
                logger.warning("Rejected attach: payload identity %s != caller %s", requested, caller)
                return _response(403, {"error": "identityId does not match caller"})
            target = caller
        else:
            if not requested:
                return _response(400, {"error": "identityId is required"})
            if not _identity_exists(requested):
                logger.warning("Rejected attach: %s is not a Cognito identity here", requested)
                return _response(403, {"error": "unknown identityId"})
            target = requested

        logger.info("Attaching %s to identity: %s", POLICY_NAME, target)
        iot_client.attach_policy(policyName=POLICY_NAME, target=target)
        return _response(200, {"status": "attached", "identityId": target})

    except iot_client.exceptions.ResourceNotFoundException:
        logger.error("IoT policy %s not found", POLICY_NAME)
        return _response(500, {"error": f"Policy {POLICY_NAME} not found"})
    except Exception as e:  # noqa: BLE001 — surface any failure to the caller
        logger.error("Error attaching policy: %s", e)
        return _response(500, {"error": str(e)})
