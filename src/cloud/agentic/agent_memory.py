"""
AgentCore Memory wrapper — durable conversational memory for the orchestrator.

Thin, best-effort wrapper over the Bedrock AgentCore data plane
(bedrock-agentcore) Memory APIs:

  - record_turn(actor, session, role, text)   -> CreateEvent   (short-term memory)
  - recent_events(actor, session, k)          -> ListEvents    (short-term recall)
  - recall_longterm(actor, query, k)          -> RetrieveMemoryRecords (long-term)

Design intent (mirrors kb.py):
  - The memory id is resolved at runtime from SSM Parameter Store (no hardcoded
    id). Resolution order: MEMORY_ID env override, then the SSM parameter named
    by MEMORY_ID_PARAM (default /auto-heal/agentcore/memory-id, written by
    AgenticStack).
  - EVERY function is best-effort: any failure (memory not provisioned, no id,
    auth error, throttling) is logged and swallowed so robot control and the
    chat turn are NEVER blocked by memory being unavailable.
  - Short-term memory (STM) is the exact, instant path: events written with
    CreateEvent are read back verbatim with ListEvents in the same or a later
    turn (survives container recycle, unlike the in-process agent cache). The
    orchestrator's reasoned strategy, game state, and object identities all live
    here. The configured long-term strategies (summary + semantic) additionally
    extract cross-session facts asynchronously, surfaced via recall_longterm.

The interface is deliberately small so the backing store is easy to reason about.
"""

import datetime
import logging
import os

import boto3

logger = logging.getLogger(__name__)

REGION = os.environ.get("AWS_REGION_NAME") or os.environ.get("AWS_REGION")
if not REGION:
    raise RuntimeError(
        "No AWS region configured: set AWS_REGION_NAME or AWS_REGION. "
        "Refusing to start with a hardcoded fallback region."
    )

# --- Memory id resolution: SSM Parameter Store is the source of truth ---------
MEMORY_ID_PARAM = os.environ.get("MEMORY_ID_PARAM", "/auto-heal/agentcore/memory-id")

_ssm = boto3.client("ssm", region_name=REGION)
# Data-plane client. The memory CreateEvent/ListEvents/RetrieveMemoryRecords ops
# live on the bedrock-agentcore (data plane) client, not the control plane.
_agentcore = boto3.client("bedrock-agentcore", region_name=REGION)

_memory_id_cache = None


def _get_ssm_param(name, default=None):
    """Fetch an SSM parameter value, returning default on any failure."""
    try:
        resp = _ssm.get_parameter(Name=name)
        return resp["Parameter"]["Value"]
    except Exception as e:  # noqa: BLE001 - best effort
        logger.warning("agent_memory: SSM parameter %s unavailable: %s", name, e)
        return default


def _resolve_memory_id():
    """Resolve the AgentCore Memory id from env override or SSM (cached).

    Returns None if it cannot be resolved — callers treat that as "memory
    disabled" and continue without it.
    """
    global _memory_id_cache
    direct = os.environ.get("MEMORY_ID", "").strip()
    if direct:
        return direct
    if _memory_id_cache:
        return _memory_id_cache
    val = _get_ssm_param(MEMORY_ID_PARAM)
    # A freshly-created SSM param may still hold a placeholder before the real
    # deploy writes it; treat obvious non-ids as unresolved.
    if val and not val.upper().startswith("PLACEHOLDER"):
        _memory_id_cache = val
        return val
    return None


def is_enabled():
    """True if a memory id can be resolved (memory is provisioned + discoverable)."""
    return _resolve_memory_id() is not None


def _actor(actor):
    """Normalize an actor id to the AgentCore id pattern [a-zA-Z0-9][a-zA-Z0-9-_]*.

    AgentCore requires a non-empty id and rejects any other character (notably ':',
    which appears in Cognito identity ids like 'us-east-2:<uuid>'). We replace every
    disallowed character with '-' and ensure the first char is alphanumeric, so a
    colon-bearing user id no longer silently fails CreateEvent/RetrieveMemoryRecords.
    """
    a = (actor or "").strip() if isinstance(actor, str) else ""
    return _sanitize_id(a) or "operator"


def _session(session):
    """Normalize a session id to the AgentCore id pattern [a-zA-Z0-9][a-zA-Z0-9-_]*.

    See _actor: a ':' in the id (e.g. from a Cognito identity id folded into the
    runtime session id) was failing CreateEvent/ListEvents on every turn, silently
    disabling conversational memory. Coerce to the allowed character set here.
    """
    s = (session or "").strip() if isinstance(session, str) else ""
    return _sanitize_id(s) or "default"


def _sanitize_id(value):
    """Coerce an arbitrary string to the AgentCore id grammar
    [a-zA-Z0-9][a-zA-Z0-9-_]*: map every disallowed char to '-', collapse the
    result, and drop any leading non-alphanumeric so the first char is valid.
    Returns '' if nothing usable remains (callers supply a default)."""
    if not value:
        return ""
    out = "".join(c if (c.isalnum() or c in "-_") else "-" for c in value)
    out = out.lstrip("-_")  # first char must be alphanumeric
    return out[:200]


def record_turn(actor, session, role, text):
    """Record one conversational turn into short-term memory (CreateEvent).

    role is one of USER | ASSISTANT | TOOL | OTHER. Best-effort; returns the
    event id on success, else None. Never raises.
    """
    if not text:
        return None
    memory_id = _resolve_memory_id()
    if not memory_id:
        return None
    r = (role or "OTHER").upper()
    if r not in ("USER", "ASSISTANT", "TOOL", "OTHER"):
        r = "OTHER"
    try:
        resp = _agentcore.create_event(
            memoryId=memory_id,
            actorId=_actor(actor),
            sessionId=_session(session),
            eventTimestamp=datetime.datetime.now(datetime.timezone.utc),
            payload=[
                {
                    "conversational": {
                        "content": {"text": str(text)[:8000]},
                        "role": r,
                    }
                }
            ],
        )
        ev = (resp or {}).get("event", {}) or {}
        return ev.get("eventId")
    except Exception as e:  # noqa: BLE001 - best effort
        logger.warning("agent_memory.record_turn failed: %s", e)
        return None


def recent_events(actor, session, k=20):
    """Return recent conversational turns for this session, oldest→newest.

    Each item is {"role": <str>, "text": <str>}. Best-effort; [] on any failure.
    This is the exact short-term recall the orchestrator reads at the start of a
    turn so it sees prior state even if the in-process agent cache was lost.
    """
    memory_id = _resolve_memory_id()
    if not memory_id:
        return []
    try:
        resp = _agentcore.list_events(
            memoryId=memory_id,
            actorId=_actor(actor),
            sessionId=_session(session),
            includePayloads=True,
            maxResults=min(max(int(k), 1), 100),
        )
    except Exception as e:  # noqa: BLE001 - best effort
        logger.warning("agent_memory.recent_events failed: %s", e)
        return []

    out = []
    for ev in (resp or {}).get("events", []) or []:
        for item in ev.get("payload", []) or []:
            conv = item.get("conversational")
            if not conv:
                continue
            content = conv.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else None
            if text:
                out.append({"role": conv.get("role", "OTHER"), "text": text})
    # ListEvents returns most-recent first; present oldest→newest for reading.
    out.reverse()
    return out


def recall_longterm(actor, query, k=5):
    """Semantic recall over long-term memory (RetrieveMemoryRecords).

    Returns a list of extracted memory strings relevant to `query` (summaries /
    semantic facts across sessions for this actor). Best-effort; [] on failure.
    LTM extraction is asynchronous, so this may be empty shortly after events are
    written — the STM path (recent_events) is the instant, authoritative source.
    """
    if not query:
        return []
    memory_id = _resolve_memory_id()
    if not memory_id:
        return []
    try:
        resp = _agentcore.retrieve_memory_records(
            memoryId=memory_id,
            namespace=f"/actor/{_actor(actor)}",
            searchCriteria={"searchQuery": str(query)[:1000], "topK": min(max(int(k), 1), 20)},
        )
    except Exception as e:  # noqa: BLE001 - best effort
        logger.warning("agent_memory.recall_longterm failed: %s", e)
        return []

    out = []
    for rec in (resp or {}).get("memoryRecordSummaries", []) or []:
        content = rec.get("content") or {}
        # content may be {"text": ...} or a nested structure depending on strategy
        text = content.get("text") if isinstance(content, dict) else None
        if not text and isinstance(content, dict):
            text = content.get("summary") or content.get("memory")
        if text:
            out.append(text)
    return out


def format_context(actor, session, query=None, recent_k=20, ltm_k=5):
    """Build a compact context block to inject into the agent's turn.

    Combines recent short-term turns and (if a query is given) long-term recall.
    Returns "" if memory is unavailable or empty, so the caller can inject it
    unconditionally without adding noise.
    """
    if not is_enabled():
        return ""
    lines = []
    events = recent_events(actor, session, k=recent_k)
    if events:
        lines.append("Conversation so far (earlier → latest):")
        for e in events:
            who = {"USER": "User", "ASSISTANT": "You", "TOOL": "Tool"}.get(e["role"], e["role"].title())
            lines.append(f"  {who}: {e['text']}")
    if query:
        facts = recall_longterm(actor, query, k=ltm_k)
        if facts:
            lines.append("")
            lines.append("Relevant long-term memory (facts/strategies from earlier sessions):")
            for f in facts:
                lines.append(f"  - {f}")
    return "\n".join(lines)
