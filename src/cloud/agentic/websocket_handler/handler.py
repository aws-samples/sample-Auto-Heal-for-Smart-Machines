"""Lambda function for API Gateway WebSocket.

Handles:
  - $connect: Store connectionId in DynamoDB
  - $disconnect: Remove connectionId from DynamoDB
  - sendMessage: Invoke AgentCore Runtime with the prompt, stream results back
  - robot voice commands (IoT rule on auto-heal/voice/command, no requestContext):
    run the spoken command exactly like a typed one and show it in every viewer

Every chat frame (user message, ack, agent updates, final reply, complete/error,
busy) is broadcast to ALL connected viewers, so a command typed in one tab or
spoken to the robot shows up — with the agent's reasoning — in every open viewer.
One robot-wide lock serialises typed and voice turns (there is one robot).
"""

import json
import logging
import os
import time
import uuid

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError, ParamValidationError

from redact import redact_sensitive  # same masking the agent applies (redact.py)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Sentinel items in the connections table (never real connections; skipped by
# broadcast). Robot-wide agent lock + voice-command dedupe markers.
ROBOT_LOCK_KEY = "__robot_lock__"
VOICE_DEDUPE_PREFIX = "__voice__#"
ROBOT_THING_NAME = os.environ.get("ROBOT_THING_NAME", "")
MAX_VOICE_CHARS = 300

CONNECTIONS_TABLE = os.environ.get("CONNECTIONS_TABLE", "auto-heal-websocket-connections")
AGENT_RUNTIME_ENDPOINT = os.environ.get("AGENT_RUNTIME_ENDPOINT", "")
AGENT_NAME = os.environ.get("AGENT_NAME", "AutoHealAgent")
WEBSOCKET_API_ENDPOINT = os.environ.get("WEBSOCKET_API_ENDPOINT", "")

# Max seconds an in-flight agent request can hold the per-connection lock before a
# new request is allowed through. Slightly above the Lambda timeout (300s) so a
# crashed invocation cannot wedge the session permanently.
AGENT_LOCK_TIMEOUT_SEC = int(os.environ.get("AGENT_LOCK_TIMEOUT_SEC", "320"))

# Read timeout for InvokeAgentRuntime. Must exceed the longest expected agent turn and
# sit just under the Lambda timeout (300s) so we surface a real error rather than
# letting botocore give up early and retry.
AGENT_INVOKE_READ_TIMEOUT_SEC = int(os.environ.get("AGENT_INVOKE_READ_TIMEOUT_SEC", "290"))

# Region is always provided by the Lambda runtime (AWS_REGION). AWS_REGION_NAME is
# an optional explicit override set by the stack. No hardcoded region/account.
REGION = os.environ.get("AWS_REGION_NAME") or os.environ["AWS_REGION"]

# The AgentCore runtime ARN is a shared, per-deployment endpoint. It is resolved at
# runtime from SSM Parameter Store (parameter NAME carried in env), matching the
# project's endpoint-discovery convention — never hardcoded to an account/region.
# AGENT_RUNTIME_ARN may also be set directly in env as an override.
AGENT_RUNTIME_ARN_PARAM = os.environ.get("AGENT_RUNTIME_ARN_PARAM", "/auto-heal/agentcore/runtime-arn")

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(CONNECTIONS_TABLE)
_ssm = boto3.client("ssm", region_name=REGION)

_agent_runtime_arn_cache = None


def _resolve_agent_runtime_arn():
    """Resolve the AgentCore runtime ARN from env override or SSM (cached).

    No hardcoded account/region fallback — a clean deployment in any account/region
    supplies this via the SSM parameter that the stack writes.
    """
    global _agent_runtime_arn_cache
    direct = os.environ.get("AGENT_RUNTIME_ARN")
    if direct:
        return direct
    if _agent_runtime_arn_cache:
        return _agent_runtime_arn_cache
    resp = _ssm.get_parameter(Name=AGENT_RUNTIME_ARN_PARAM)
    _agent_runtime_arn_cache = resp["Parameter"]["Value"]
    return _agent_runtime_arn_cache


bedrock_agentcore = boto3.client(
    "bedrock-agentcore",
    region_name=REGION,
    # A robot task legitimately runs for minutes (detect ~10s, approach ~11s, pick ~10s,
    # plus arm actions). With botocore's DEFAULT 60s read timeout and 3 retry attempts,
    # a long turn times out client-side and boto3 SILENTLY RE-SENDS InvokeAgentRuntime
    # on the SAME runtimeSessionId. AgentCore then rejects the duplicate with
    # "Agent is already processing a request. Concurrent invocations are not supported",
    # which surfaced to the operator as a spurious failure mid-task and started a second
    # planning turn. Wait for the real response and never retry.
    config=BotoConfig(
        read_timeout=AGENT_INVOKE_READ_TIMEOUT_SEC,
        connect_timeout=10,
        retries={"max_attempts": 1, "mode": "standard"},
    ),
)


def get_apigw_management_client(event):
    """Create ApiGatewayManagementApi client from the event context."""
    domain = event["requestContext"]["domainName"]
    stage = event["requestContext"]["stage"]
    endpoint_url = f"https://{domain}/{stage}"
    return boto3.client("apigatewaymanagementapi", endpoint_url=endpoint_url)


def handle_connect(event):
    """Store connectionId + authenticated userId in DynamoDB on $connect.

    Authorization is enforced by API Gateway's AWS_IAM authorizer on the
    $connect route: the browser SigV4-signs the WebSocket handshake with the
    Cognito Identity Pool's temporary credentials. API Gateway rejects any
    unsigned/unauthorized handshake before this Lambda ever runs, so if we get
    here the caller is already authenticated. We therefore do NOT validate a
    token here (the previous ?token= scheme and its weak JWT fallback are gone).

    We read the caller identity that API Gateway derived from the *signed*
    request — this value is set by the service, not by the client, so it cannot
    be forged or tampered with — and bind it to this connectionId. Every later
    sendMessage frame is trusted to be this user via that stored binding
    (frames carry no re-presented credential), which prevents one authenticated
    client from acting as another.
    """
    connection_id = event["requestContext"]["connectionId"]

    # Identity injected by API Gateway from the SigV4-signed handshake.
    # For Cognito Identity Pool creds this is the Cognito identity id; fall back
    # to the caller principal / user ARN. Never read identity from the client.
    identity = (event.get("requestContext") or {}).get("identity") or {}
    user_id = (
        identity.get("cognitoIdentityId")
        or identity.get("userArn")
        or identity.get("caller")
        or "unknown"
    )
    logger.info(f"Connect: {connection_id} (user: {user_id})")

    table.put_item(
        Item={
            "connectionId": connection_id,
            "userId": user_id,
            "connectedAt": int(time.time()),
            "ttl": int(time.time()) + 86400  # 24-hour TTL
        }
    )

    return {"statusCode": 200, "body": "Connected"}


def handle_disconnect(event):
    """Remove connectionId from DynamoDB on $disconnect."""
    connection_id = event["requestContext"]["connectionId"]
    logger.info(f"Disconnect: {connection_id}")

    table.delete_item(Key={"connectionId": connection_id})

    return {"statusCode": 200, "body": "Disconnected"}


def handle_send_message(event):
    """Typed chat command: invoke AgentCore with the prompt, broadcast the turn."""
    connection_id = event["requestContext"]["connectionId"]
    body = json.loads(event.get("body", "{}"))
    prompt = body.get("prompt", "")

    if not prompt:
        return {"statusCode": 400, "body": "prompt is required"}

    logger.info("sendMessage from %s: prompt %d chars", connection_id, len(prompt))

    apigw = get_apigw_management_client(event)

    # --- verify / human-validation commands (handled locally, no robot/AgentCore) ---
    try:
        import verify_command as vc
        conn = table.get_item(Key={"connectionId": connection_id}).get("Item", {}) or {}
        pending = conn.get("pending_verify")
        if vc.is_verify_command(prompt):
            msg, new_pending = vc.handle_verify(prompt)
            post_to_connection(apigw, connection_id, {"type": "agent_event",
                "data": {"event": "phase_complete", "phase": "Verify", "result": msg}})
            table.update_item(
                Key={"connectionId": connection_id},
                UpdateExpression="SET pending_verify = :p" if new_pending else "REMOVE pending_verify",
                **({"ExpressionAttributeValues": {":p": new_pending}} if new_pending else {}),
            )
            post_to_connection(apigw, connection_id, {"type": "complete", "message": "Verification shown."})
            return {"statusCode": 200, "body": "verify"}
        if vc.is_validation_reply(prompt, pending):
            msg = vc.handle_validation(prompt, pending)
            post_to_connection(apigw, connection_id, {"type": "agent_event",
                "data": {"event": "phase_complete", "phase": "Verify", "result": msg}})
            table.update_item(Key={"connectionId": connection_id}, UpdateExpression="REMOVE pending_verify")
            post_to_connection(apigw, connection_id, {"type": "complete", "message": "Validation saved."})
            return {"statusCode": 200, "body": "validation"}
    except Exception as e:
        logger.warning(f"verify command handling failed (continuing to agent): {e}")

    # Session identity is derived from the SERVER-TRUSTED userId bound to this
    # connection at $connect (from the SigV4-signed handshake), NOT from any
    # client-supplied field — so a client cannot impersonate another user's
    # session. The client-supplied sessionId nonce is used only to let the
    # operator start a fresh agent memory (e.g. after STOP); it cannot change
    # WHICH user the session belongs to.
    conn_item = table.get_item(Key={"connectionId": connection_id}).get("Item", {}) or {}
    session_id, safe_user = _session_for(connection_id, conn_item, body.get("sessionId"))

    # Remember this connection's live session so a robot VOICE command continues
    # the same conversation (same agent memory) as the operator's typed chat.
    try:
        table.update_item(
            Key={"connectionId": connection_id},
            UpdateExpression="SET lastSessionId = :s, lastActiveAt = :t",
            ExpressionAttributeValues={":s": session_id, ":t": int(time.time())},
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("could not record lastSessionId: %s", e)

    if not _acquire_robot_lock(f"typed:{connection_id}"):
        logger.warning("Rejected concurrent request from %s", connection_id)
        post_to_connection(apigw, connection_id, {
            "type": "busy",
            "message": (
                "Still working on the previous request — the robot is mid-task. "
                "Wait for it to finish, or press ⏹ STOP to cancel and start fresh."
            ),
        })
        return {"statusCode": 200, "body": "busy"}

    try:
        # Show the typed command in the OTHER open viewers (the sender already
        # rendered it locally when it pressed Send).
        broadcast(apigw, {"type": "user_message", "text": prompt, "source": "typed",
                          "id": uuid.uuid4().hex}, exclude={connection_id})
        return run_agent_turn(apigw, _ws_callback_url_from_event(event), prompt,
                              session_id, safe_user or "operator", origin=connection_id)
    finally:
        _release_robot_lock()


def _session_for(connection_id, conn_item, raw_nonce):
    """(runtimeSessionId, safe_user) for a viewer connection: derived from the
    server-trusted userId bound at $connect plus the client's session nonce."""
    user_id = (conn_item or {}).get("userId", "unknown")
    safe_user = "".join(c for c in str(user_id) if c.isalnum() or c in "-:")[:40]
    client_nonce = "".join(c for c in str(raw_nonce or "") if c.isalnum() or c == "-")[:32]
    base_session = f"ws-session-auto-heal-{connection_id}-{safe_user}"
    return (f"{base_session}-{client_nonce}" if client_nonce else base_session)[:96], safe_user


VOICE_EPOCH_KEY = "__voice_session__"


def _xray_to_traceparent(header):
    """'Root=1-<8hex>-<24hex>;Parent=<16hex>;Sampled=1' -> W3C '00-<32hex>-<16hex>-01'.
    None if the header lacks a Root or Parent."""
    parts = dict(p.split("=", 1) for p in str(header).split(";") if "=" in p)
    root, parent = parts.get("Root", ""), parts.get("Parent", "")
    bits = root.split("-")
    if len(bits) != 3 or len(bits[1]) != 8 or len(bits[2]) != 24 or len(parent) != 16:
        return None
    return f"00-{bits[1]}{bits[2]}-{parent}-{'01' if parts.get('Sampled') == '1' else '00'}"


def _voice_epoch():
    try:
        it = table.get_item(Key={"connectionId": VOICE_EPOCH_KEY}).get("Item") or {}
        return int(it.get("epoch", 0))
    except Exception as e:  # noqa: BLE001
        logger.warning("voice epoch read failed: %s", e)
        return 0


def _voice_session_id(epoch, day=None):
    """No-viewer voice session id. It carries the UTC date, so the voice session rotates
    daily: a long-lived session otherwise re-sends days of history on every command and
    keeps running old agent code after a deploy."""
    thing = "".join(c for c in ROBOT_THING_NAME if c.isalnum() or c == "-")[:40] or "robot"
    base = f"robot-voice-session-auto-heal-{thing}"
    day = day or time.strftime("%Y%m%d", time.gmtime())
    return (f"{base}-{epoch}-{day}" if epoch else f"{base}-{day}")[:96]


def _stop_runtime_session(session_id):
    """End an AgentCore runtime session (its microVM goes away; an in-flight turn on it
    is cancelled). The next invocation with a NEW session id starts a fresh container on
    the current runtime version. Best-effort."""
    if not session_id:
        return "skipped"
    try:
        bedrock_agentcore.stop_runtime_session(
            agentRuntimeArn=_resolve_agent_runtime_arn(), runtimeSessionId=session_id,
            qualifier="DEFAULT")
        return "stopped"
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("ResourceNotFoundException", "ValidationException"):
            return "not_running"
        logger.warning("stop_runtime_session(%s) failed: %s", session_id, e)
        return f"error:{code}"
    except Exception as e:  # noqa: BLE001
        logger.warning("stop_runtime_session(%s) failed: %s", session_id, e)
        return "error"


def handle_reset_session(event, body):
    """STOP in the viewer: start a fresh agent session for typed AND voice commands.

    - this connection's lastSessionId (which voice commands follow) moves to the new
      session the browser will use;
    - the no-viewer voice session id advances (epoch), so voice never keeps reusing one
      long-lived session across deploys;
    - the previous sessions are stopped, so their containers (and any in-flight turn)
      end and the next command starts on the current runtime version."""
    connection_id = event["requestContext"]["connectionId"]
    conn_item = table.get_item(Key={"connectionId": connection_id}).get("Item", {}) or {}
    old_session = conn_item.get("lastSessionId")
    new_session, _ = _session_for(connection_id, conn_item, body.get("sessionId"))
    old_voice = _voice_session_id(_voice_epoch())
    try:
        table.update_item(Key={"connectionId": connection_id},
                          UpdateExpression="SET lastSessionId = :s, lastActiveAt = :t",
                          ExpressionAttributeValues={":s": new_session, ":t": int(time.time())})
        table.update_item(Key={"connectionId": VOICE_EPOCH_KEY},
                          UpdateExpression="ADD epoch :one SET updatedAt = :t",
                          ExpressionAttributeValues={":one": 1, ":t": int(time.time())})
    except Exception as e:  # noqa: BLE001
        logger.warning("session reset bookkeeping failed: %s", e)
    stopped = {sid: _stop_runtime_session(sid)
               for sid in {old_session, old_voice} - {None, new_session}}
    logger.info("session reset by %s: new=%s stopped=%s", connection_id, new_session, stopped)
    apigw = get_apigw_management_client(event)
    post_to_connection(apigw, connection_id, {"type": "session_reset", "sessionId": new_session,
                                              "stopped": stopped})
    return {"statusCode": 200, "body": "session reset"}


def handle_voice_command(event):
    """Robot voice command from the IoT rule on auto-heal/voice/command.

    Authorization: the IoT rule passes principal() — the X.509 certificate that
    published the message. Only a certificate attached to the robot's IoT thing
    (ROBOT_THING_NAME) may issue voice commands; anything else is rejected
    (fail closed if the thing/principal can't be checked).
    """
    principal = str(event.get("principal") or "")
    if not _is_robot_principal(principal):
        logger.warning("voice command REJECTED: principal %r is not attached to thing %r",
                       principal, ROBOT_THING_NAME)
        return {"status": "rejected"}

    text = " ".join(str(event.get("text") or "").split())[:MAX_VOICE_CHARS]
    if not text:
        return {"status": "empty"}
    msg_id = "".join(c for c in str(event.get("id") or "") if c.isalnum())[:64] or uuid.uuid4().hex

    # IoT invokes Lambda asynchronously and may redeliver; never run a robot
    # command twice for the same utterance.
    try:
        table.put_item(
            Item={"connectionId": f"{VOICE_DEDUPE_PREFIX}{msg_id}", "ttl": int(time.time()) + 3600},
            ConditionExpression="attribute_not_exists(connectionId)",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.info("voice command %s already handled", msg_id)
            return {"status": "duplicate"}
        raise

    logger.info("voice command %s: %d chars", msg_id, len(text))
    if not WEBSOCKET_API_ENDPOINT:
        logger.error("WEBSOCKET_API_ENDPOINT not configured; cannot reach viewers")
    apigw = boto3.client("apigatewaymanagementapi", endpoint_url=WEBSOCKET_API_ENDPOINT) \
        if WEBSOCKET_API_ENDPOINT else None

    # Continue the operator's most recent chat session (same agent memory as
    # typed commands). No viewer has chatted yet -> a stable robot voice session.
    session_id, user_id = _latest_operator_session()

    if not _acquire_robot_lock(f"voice:{msg_id}"):
        logger.warning("voice command %s rejected: robot busy", msg_id)
        if apigw:
            broadcast(apigw, {"type": "busy", "message":
                f"🎙 Voice command \"{text}\" ignored — the robot is still working on the previous request."})
        _robot_say("I'm still busy with the last task.")
        return {"status": "busy"}

    try:
        if apigw:
            broadcast(apigw, {"type": "user_message", "text": text, "source": "voice", "id": msg_id})
        run_agent_turn(apigw, WEBSOCKET_API_ENDPOINT, text, session_id, user_id, origin=None)
        return {"status": "done"}
    finally:
        _release_robot_lock()


def run_agent_turn(apigw, ws_callback_url, prompt, session_id, user_id, origin=None):
    """Invoke the AgentCore runtime and broadcast the turn to every viewer."""
    conn_ids = list_connection_ids()
    if apigw:
        broadcast(apigw, {"type": "ack", "message": "Processing your request..."}, ids=conn_ids)

    try:
        agent_arn = _resolve_agent_runtime_arn()
        agent_payload = {
            "prompt": prompt,
            "ws_callback_url": ws_callback_url,
            # Back-compat single target + the full fan-out list (snapshot now).
            "connection_id": origin or (conn_ids[0] if conn_ids else None),
            "connection_ids": conn_ids,
            "session_id": session_id,
            # Server-trusted user identity (from the SigV4 handshake, bound at
            # $connect — or the latest operator's for a voice command). The agent
            # uses it as the AgentCore Memory actorId. Never from a client body.
            "user_id": user_id or "operator",
        }

        invoke_args = dict(
            agentRuntimeArn=agent_arn,
            runtimeSessionId=session_id,
            payload=json.dumps(agent_payload).encode("utf-8"),
            qualifier="DEFAULT",
        )
        # End-to-end X-Ray: hand this Lambda's trace (active tracing sets _X_AMZN_TRACE_ID)
        # to AgentCore, so the agent's spans (Claude, Cosmos, robot commands) land in the
        # SAME trace as this invocation. AgentCore/ADOT continue the trace from the W3C
        # traceparent (verified 2026-11-01: X-Amzn-Trace-Id alone started a new trace).
        trace_header = os.environ.get("_X_AMZN_TRACE_ID")
        if trace_header:
            invoke_args["traceId"] = trace_header
            tp = _xray_to_traceparent(trace_header)
            if tp:
                invoke_args["traceParent"] = tp
        try:
            response = bedrock_agentcore.invoke_agent_runtime(**invoke_args)
        except ParamValidationError:
            # Older runtime boto3 without the trace parameters: invoke without them.
            invoke_args.pop("traceId", None)
            invoke_args.pop("traceParent", None)
            response = bedrock_agentcore.invoke_agent_runtime(**invoke_args)

        # Read final response from AgentCore
        response_body = response.get("response")
        raw = response_body.read().decode("utf-8") if response_body else ""

        if raw.strip() and apigw:
            try:
                data = json.loads(raw)
                agent_text = data.get("response", raw)
            except json.JSONDecodeError:
                agent_text = raw
            broadcast(apigw, {
                "type": "agent_event",
                "data": {"event": "phase_complete", "phase": "Reflect", "result": agent_text}
            })

        if apigw:
            broadcast(apigw, {"type": "complete", "message": "Agent execution finished."})

    except Exception as e:
        logger.error(f"Error invoking agent runtime: {e}", exc_info=True)
        if apigw:
            broadcast(apigw, {"type": "error", "message": f"Agent invocation failed: {str(e)}"})

    return {"statusCode": 200, "body": "Message processed"}


# --- helpers ----------------------------------------------------------------

def _ws_callback_url_from_event(event):
    return f"https://{event['requestContext']['domainName']}/{event['requestContext']['stage']}"


def list_connection_ids():
    """All live viewer connection ids (sentinel lock/dedupe items excluded)."""
    ids, kwargs = [], {"ProjectionExpression": "connectionId"}
    while True:
        page = table.scan(**kwargs)
        ids += [i["connectionId"] for i in page.get("Items", [])
                if not str(i.get("connectionId", "")).startswith("__")]
        if "LastEvaluatedKey" not in page:
            return ids
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def broadcast(apigw, data, exclude=None, ids=None):
    for cid in (ids if ids is not None else list_connection_ids()):
        if exclude and cid in exclude:
            continue
        post_to_connection(apigw, cid, data)


def _acquire_robot_lock(owner):
    """One agent turn at a time for the (single) robot — typed or voice.

    AgentCore allows only ONE active request per runtimeSessionId, and two turns
    must never drive the robot at once. Conditional write on a sentinel item;
    expires after AGENT_LOCK_TIMEOUT_SEC so a crashed turn can't wedge it.
    """
    now = int(time.time())
    try:
        table.update_item(
            Key={"connectionId": ROBOT_LOCK_KEY},
            UpdateExpression="SET inFlight = :true, inFlightUntil = :until, lockOwner = :o",
            ConditionExpression=(
                "attribute_not_exists(inFlight) OR inFlight = :false OR inFlightUntil < :now"
            ),
            ExpressionAttributeValues={":true": True, ":false": False, ":o": owner,
                                       ":until": now + AGENT_LOCK_TIMEOUT_SEC, ":now": now},
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def _release_robot_lock():
    try:
        table.update_item(
            Key={"connectionId": ROBOT_LOCK_KEY},
            UpdateExpression="SET inFlight = :false REMOVE inFlightUntil, lockOwner",
            ExpressionAttributeValues={":false": False},
        )
    except Exception as release_err:  # noqa: BLE001
        logger.warning("Failed to release robot lock: %s", release_err)


def _latest_operator_session():
    """(session_id, user_id) of the most recently active viewer chat, else a
    stable robot voice session (AgentCore runtimeSessionId must be >= 33 chars)."""
    best = None
    kwargs = {"ProjectionExpression": "connectionId, lastSessionId, lastActiveAt, userId"}
    while True:
        page = table.scan(**kwargs)
        for it in page.get("Items", []):
            if str(it.get("connectionId", "")).startswith("__") or not it.get("lastSessionId"):
                continue
            if best is None or int(it.get("lastActiveAt", 0)) > int(best.get("lastActiveAt", 0)):
                best = it
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    if best:
        user = "".join(c for c in str(best.get("userId", "")) if c.isalnum() or c in "-:")[:40]
        return str(best["lastSessionId"]), user or "operator"
    return _voice_session_id(_voice_epoch()), "operator"


_iot = None
_robot_cert_cache = {"at": 0.0, "certs": set()}


def _is_robot_principal(principal):
    """True only if `principal` (certificate id from the IoT rule) is a certificate
    attached to the robot's thing. Fails closed on any error or missing config."""
    global _iot
    if not principal or not ROBOT_THING_NAME:
        return False
    try:
        if time.time() - _robot_cert_cache["at"] > 300:
            _iot = _iot or boto3.client("iot", region_name=REGION)
            certs = set()
            for arn in _iot.list_thing_principals(thingName=ROBOT_THING_NAME).get("principals", []):
                if ":cert/" in arn:
                    certs.add(arn.rsplit("/", 1)[-1])
            _robot_cert_cache.update(at=time.time(), certs=certs)
        return principal.rsplit("/", 1)[-1] in _robot_cert_cache["certs"]
    except Exception as e:  # noqa: BLE001
        logger.error("robot principal check failed (rejecting): %s", e)
        return False


_iot_data = None


def _robot_say(text):
    """Best-effort spoken feedback on the robot (auto-heal/control/speak)."""
    global _iot, _iot_data
    try:
        if _iot_data is None:
            _iot = _iot or boto3.client("iot", region_name=REGION)
            ep = _iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
            _iot_data = boto3.client("iot-data", region_name=REGION, endpoint_url=f"https://{ep}")
        _iot_data.publish(topic="auto-heal/control/speak", qos=1,
                          payload=json.dumps({"text": text, "kind": "agent"}))
    except Exception as e:  # noqa: BLE001
        logger.warning("robot speak failed: %s", e)


# Fields that carry protocol ids, not text: never rewritten by the redaction.
_NO_REDACT_KEYS = {"type", "sessionId", "connectionId", "id", "source", "event", "phase"}


def _redact_payload(data):
    """Mask credentials, account ids, ARNs, IPs, resource ids and AWS endpoints in every
    text field sent to a viewer (errors, agent replies, verify output)."""
    if isinstance(data, dict):
        return {k: (v if k in _NO_REDACT_KEYS else _redact_payload(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [_redact_payload(v) for v in data]
    return redact_sensitive(data) if isinstance(data, str) else data


def post_to_connection(apigw_client, connection_id, data):
    """Post a message back to the WebSocket connection (text fields redacted)."""
    try:
        apigw_client.post_to_connection(
            ConnectionId=connection_id,
            Data=json.dumps(_redact_payload(data)).encode("utf-8")
        )
    except apigw_client.exceptions.GoneException:
        logger.warning(f"Connection {connection_id} is gone, removing from table")
        table.delete_item(Key={"connectionId": connection_id})
    except Exception as e:
        logger.error(f"Failed to post to {connection_id}: {e}")


def lambda_handler(event, context):
    """Main Lambda handler - routes based on WebSocket route key.

    Events without an API Gateway requestContext come from the IoT rule on
    auto-heal/voice/command (robot voice commands)."""
    if not isinstance(event, dict) or "requestContext" not in event:
        if isinstance(event, dict) and event.get("source") == "voice":
            return handle_voice_command(event)
        logger.warning("Ignoring non-WebSocket event without source=voice")
        return {"status": "ignored"}

    route_key = event["requestContext"].get("routeKey")
    logger.info(f"Route: {route_key}")

    # Client keepalive ping (action: "ping") lands on $default. It exists only to
    # reset API Gateway's 10-min idle timer so an idle chat is not dropped — do NOT
    # invoke the agent or touch the in-flight lock; just acknowledge cheaply.
    if route_key == "$default":
        try:
            body = json.loads(event.get("body", "{}") or "{}")
        except (ValueError, TypeError):
            body = {}
        if body.get("action") == "ping":
            return {"statusCode": 200, "body": "pong"}
        if body.get("action") == "resetSession":
            return handle_reset_session(event, body)

    if route_key == "$connect":
        return handle_connect(event)
    elif route_key == "$disconnect":
        return handle_disconnect(event)
    elif route_key == "sendMessage":
        return handle_send_message(event)
    else:
        logger.warning(f"Unknown route: {route_key}")
        return {"statusCode": 400, "body": f"Unknown route: {route_key}"}
