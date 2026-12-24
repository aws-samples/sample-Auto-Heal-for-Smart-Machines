"""Deterministic redaction of AWS account and network details in operator-facing text.

Second layer behind the Amazon Bedrock Guardrail: the guardrail is a model and can miss,
and some operator-facing text never passes through it (tool progress updates, error
messages, the `verify` command). Everything the chat or the speaker shows goes through
redact_sensitive() first.

Masks: AWS access keys and secret-looking values, ARNs, 12-digit account ids, IPv4 and
IPv6 addresses, AWS resource ids (vpc-, subnet-, sg-, i-, eni-, vol-, snap-, ami-, ...),
AWS service endpoint hostnames, and bucket names that embed an account id.

Shared by the WebSocket handler Lambda (this directory) and the agent runtime (which
imports it as websocket_handler.redact). No dependencies; test: test_redact.py.
"""
import re

MASK = {
    "key": "[REDACTED-CREDENTIAL]",
    "arn": "[REDACTED-ARN]",
    "account": "[REDACTED-ACCOUNT-ID]",
    "ip": "[REDACTED-IP]",
    "resource": "[REDACTED-RESOURCE-ID]",
    "host": "[REDACTED-ENDPOINT]",
}

_RULES = [
    # Credentials first, so their digits are not partly masked as account ids.
    (re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|AIPA|ANPA|ANVA|AGPA)[A-Z0-9]{16}\b"), MASK["key"]),
    (re.compile(r"(?i)\b(aws_secret_access_key|secret_access_key|secretaccesskey|aws_session_token|"
                r"sessiontoken|password|passwd|secret|api[_-]?key|token)(\s*[:=]\s*|\"\s*:\s*\")"
                r"[^\s\"',;]{6,}"), r"\1\2" + MASK["key"]),
    (re.compile(r"\b[A-Za-z0-9/+]{40}\b(?=[^A-Za-z0-9/+]|$)"), None),   # handled in _secret_like
    (re.compile(r"\barn:aws[a-z-]*:[^\s\"'`<>]+"), MASK["arn"]),
    (re.compile(r"\b[a-z0-9.-]*\d{12}[a-z0-9.-]*\.s3[.-][a-z0-9.-]*amazonaws\.com\b"), MASK["host"]),
    (re.compile(r"\b[a-z0-9][a-z0-9.-]*\.(?:amazonaws\.com(?:\.cn)?|cloudfront\.net|api\.aws|on\.aws)\b"),
     MASK["host"]),
    (re.compile(r"\b(?:auto-heal|cdk)-[a-z0-9-]*?-\d{12}(?:-[a-z0-9-]+)?\b"), "[REDACTED-BUCKET]"),
    (re.compile(r"\b(?:vpc|subnet|sg|i|eni|igw|nat|vol|snap|ami|rtb|acl|vpce|eipalloc|tgw|lt)-"
                r"[0-9a-f]{8}(?:[0-9a-f]{9})?\b"), MASK["resource"]),
    (re.compile(r"\bmi-[0-9a-f]{17}\b"), MASK["resource"]),
    (re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:/\d{1,2})?(?![\d.])"),
     MASK["ip"]),
    (re.compile(r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{1,4}:){4,7}[0-9a-f]{1,4}(?![0-9a-f:])"), MASK["ip"]),
    (re.compile(r"(?<!\d)\d{4}[- ]?\d{4}[- ]?\d{4}(?!\d)"), None),      # handled in _account_like
]


def _secret_like(m):
    s = m.group(0)
    # A 40-char base64 run with mixed case and a digit or symbol looks like a secret key.
    if (re.search(r"[a-z]", s) and re.search(r"[A-Z]", s)
            and re.search(r"[0-9/+]", s)):
        return MASK["key"]
    return s


def _account_like(m):
    digits = re.sub(r"\D", "", m.group(0))
    return MASK["account"] if len(digits) == 12 else m.group(0)


def redact_sensitive(text):
    """Return `text` with credentials, ARNs, account ids, IPs, resource ids and AWS
    endpoints masked. Non-strings are returned unchanged."""
    if not isinstance(text, str) or not text:
        return text
    out = text
    for rx, repl in _RULES:
        if repl is None:
            fn = _secret_like if "{40}" in rx.pattern else _account_like
            out = rx.sub(fn, out)
        else:
            out = rx.sub(repl, out)
    return out


def redact_obj(obj):
    """redact_sensitive() applied to every string inside dicts / lists."""
    if isinstance(obj, str):
        return redact_sensitive(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj
