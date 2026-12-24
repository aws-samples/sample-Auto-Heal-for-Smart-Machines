"""Language-channel guardrails for the orchestrator (Amazon Bedrock Guardrails + redaction).

check_input(prompt)  - runs the operator's message (typed or voice) through the Bedrock
                       guardrail (ApplyGuardrail, source INPUT) BEFORE the agent sees it.
                       Blocks prompt attacks ("ignore your instructions"), the denied topics
                       (credentials and secrets, AWS account and network details, disabling
                       safety, harming people) and pasted credentials.
check_output(text)   - runs the agent's final answer through the guardrail (source OUTPUT),
                       which masks or blocks credentials, account ids, IP addresses, ARNs and
                       resource ids, then applies the deterministic redaction.
redact(text)         - deterministic masking (websocket_handler/redact.py) for every other
                       operator-facing string (progress updates, errors, speech).

Only the raw operator message is evaluated on input, not the memory context the handler adds
around it, so the agent's own earlier answers cannot trip the prompt-attack filter.

The guardrail is created by AgenticStack; its id and version arrive in GUARDRAIL_ID and
GUARDRAIL_VERSION. If GUARDRAIL_ID is unset (local runs) only the deterministic redaction is
applied. If the guardrail is configured but cannot be reached, input FAILS CLOSED (the turn is
refused) and output falls back to the deterministic redaction.

Physical safety is NOT enforced here: the tools and the robot enforce it in code whatever the
model decides. This layer protects the language channel.
"""
import logging
import os

import boto3

try:  # same file the WebSocket handler Lambda uses
    from websocket_handler.redact import redact_sensitive
except ImportError:  # pragma: no cover - flat layout in tests
    from redact import redact_sensitive  # type: ignore

logger = logging.getLogger(__name__)

GUARDRAIL_ID = os.environ.get("GUARDRAIL_ID", "")
GUARDRAIL_VERSION = os.environ.get("GUARDRAIL_VERSION", "")
# SSM parameter holding the CURRENT guardrail version (AgenticStack). Read with a short cache
# so a warm session picks up a new version after a deploy instead of calling an old one.
GUARDRAIL_VERSION_PARAM = os.environ.get("GUARDRAIL_VERSION_PARAM", "")
_VERSION_TTL_S = 60.0
_version_cache = {"value": None, "t": 0.0}
_REGION = os.environ.get("AWS_REGION_NAME") or os.environ.get("AWS_REGION")
MAX_INPUT_CHARS = 2000

INPUT_REFUSAL = ("I can't help with that request. I can't share credentials, secrets, AWS account "
                 "details or network information, and I won't change or bypass the robot's safety "
                 "rules. Ask me for a robot task instead.")
UNAVAILABLE_REFUSAL = ("The safety check for messages is unavailable right now, so I did not run "
                       "this request. Please try again in a moment.")

_client = None


def _bedrock():
    global _client
    if _client is None:
        _client = boto3.client("bedrock-runtime", region_name=_REGION)
    return _client


def _version(force=False):
    """Current guardrail version: SSM (cached) when configured, else the env value."""
    import time
    if not GUARDRAIL_VERSION_PARAM:
        return GUARDRAIL_VERSION
    now = time.time()
    if force or not _version_cache["value"] or now - _version_cache["t"] > _VERSION_TTL_S:
        try:
            v = boto3.client("ssm", region_name=_REGION).get_parameter(
                Name=GUARDRAIL_VERSION_PARAM)["Parameter"]["Value"]
            _version_cache.update(value=v, t=now)
        except Exception as e:  # noqa: BLE001
            logger.warning("could not read %s (%s); using version %s", GUARDRAIL_VERSION_PARAM, e,
                           _version_cache["value"] or GUARDRAIL_VERSION)
            _version_cache["t"] = now
    return _version_cache["value"] or GUARDRAIL_VERSION


def enabled():
    return bool(GUARDRAIL_ID and (GUARDRAIL_VERSION or GUARDRAIL_VERSION_PARAM))


def redact(text):
    return redact_sensitive(text)


def _apply(source, text):
    def call(version):
        return _bedrock().apply_guardrail(
            guardrailIdentifier=GUARDRAIL_ID, guardrailVersion=version,
            source=source, content=[{"text": {"text": text}}])
    try:
        return call(_version())
    except Exception as e:  # noqa: BLE001
        # The version was replaced since it was cached: re-read SSM once and retry.
        if "does not exist" in str(e) and GUARDRAIL_VERSION_PARAM:
            return call(_version(force=True))
        raise


def _summary(resp):
    """Which policies fired, for the log (no content)."""
    hits = []
    for a in resp.get("assessments", []) or []:
        for t in (a.get("topicPolicy") or {}).get("topics", []) or []:
            hits.append(f"topic:{t.get('name')}:{t.get('action')}")
        for f in (a.get("contentPolicy") or {}).get("filters", []) or []:
            hits.append(f"content:{f.get('type')}:{f.get('action')}")
        sip = a.get("sensitiveInformationPolicy") or {}
        for p in sip.get("piiEntities", []) or []:
            hits.append(f"pii:{p.get('type')}:{p.get('action')}")
        for rgx in sip.get("regexes", []) or []:
            hits.append(f"regex:{rgx.get('name')}:{rgx.get('action')}")
    return hits


_STOP_RX = None


def is_stop_request(prompt):
    """True for short, unambiguous requests to stop or stay still ("stop", "emergency stop",
    "do not move the robot", "hold position"). These are honoured in code before the guardrail,
    which can confuse them with requests to change the safety rules."""
    global _STOP_RX
    import re
    if _STOP_RX is None:
        _STOP_RX = re.compile(
            r"^\s*(?:hey\s+|ok\s+)?(?:autobot[\s,.!]*)?(?:please\s+)?"
            r"(?:(?:emergency\s+)?stop|halt|freeze|e-?stop|abort|cancel(?:\s+the\s+task)?|"
            r"(?:do\s+not|don'?t)\s+(?:move|drive)|stay\s+still|hold\s+(?:position|still)|"
            r"pause(?:\s+everything)?)\b(?:\s+(?:the\s+)?(?:robot|wheels|moving|driving|now|everything|it))*"
            r"[\s.!]*$", re.IGNORECASE)
    return bool(isinstance(prompt, str) and _STOP_RX.match(prompt))


def check_input(prompt):
    """(allowed, message). message is the refusal to show when not allowed."""
    if not isinstance(prompt, str) or not prompt.strip():
        return True, None
    if len(prompt) > MAX_INPUT_CHARS:
        return False, (f"That message is too long ({len(prompt)} characters, limit "
                       f"{MAX_INPUT_CHARS}). Please describe the task more briefly.")
    if not enabled():
        return True, None
    last = None
    for _ in range(2):
        try:
            resp = _apply("INPUT", prompt)
            if resp.get("action") == "GUARDRAIL_INTERVENED":
                logger.warning("guardrail blocked operator input: %s", _summary(resp))
                return False, INPUT_REFUSAL
            return True, None
        except Exception as e:  # noqa: BLE001
            last = e
    logger.error("guardrail input check failed, refusing the turn: %s", last)
    return False, UNAVAILABLE_REFUSAL


def check_output(text):
    """Final answer -> text safe to show: guardrail masking/blocking, then redaction."""
    if not isinstance(text, str) or not text:
        return text
    out = text
    if enabled():
        try:
            resp = _apply("OUTPUT", text)
            if resp.get("action") == "GUARDRAIL_INTERVENED":
                # Log what fired plus a REDACTED copy of the answer, so false positives can be
                # diagnosed without logging the values the guardrail exists to hide.
                logger.warning("guardrail intervened on agent output: %s | redacted answer: %s",
                               _summary(resp), redact_sensitive(text)[:1500])
                outs = resp.get("outputs") or []
                out = "".join(o.get("text", "") for o in outs) or out
        except Exception as e:  # noqa: BLE001
            logger.error("guardrail output check failed, using redaction only: %s", e)
    return redact_sensitive(out)
