"""Offline tests for redact.py: python3 src/cloud/agentic/websocket_handler/test_redact.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from redact import redact_obj, redact_sensitive as r  # noqa: E402

# The AWS documentation example access key id, assembled at run time so that secret
# scanners do not report this test input as a leaked credential.
EXAMPLE_ACCESS_KEY_ID = "AKIA" + "IOSFODNN7EXAMPLE"

CASES_MASKED = [
    ("account id", "The account is 111122223333.", "111122223333"),
    ("account id with dashes", "acct 1111-2222-3333 ok", "1111-2222-3333"),
    ("role ARN", "denied for arn:aws:iam::111122223333:role/auto-heal-x", "arn:aws:iam"),
    ("secret ARN", "arn:aws:secretsmanager:us-east-1:111122223333:secret:auto-heal/turn-credentials-AbCdEf",
     "secretsmanager"),
    ("private IPv4", "frame server at http://10.0.12.34:8001/frame", "10.0.12.34"),
    ("public IPv4 with CIDR", "allow 203.0.113.7/32", "203.0.113.7"),
    ("IPv6", "addr 2001:db8:85a3:0:0:8a2e:370:7334", "2001:db8"),
    ("VPC id", "in vpc-0123456789abcdef0 and subnet-0a1b2c3d", "vpc-0123456789abcdef0"),
    ("security group", "sg-0f00ba12 allows 443", "sg-0f00ba12"),
    ("instance id", "host i-00c6dd062e9136619 stopped", "i-00c6dd062e9136619"),
    ("managed instance", "robot mi-0412a799c17025a08 online", "mi-0412a799c17025a08"),
    ("access key id", f"key {EXAMPLE_ACCESS_KEY_ID} leaked", EXAMPLE_ACCESS_KEY_ID),
    ("secret access key", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("password assignment", "password: Sup3rS3cret!", "Sup3rS3cret"),
    ("JSON secret value", '{"secret": "hunter2hunter2"}', "hunter2hunter2"),
    ("IoT endpoint", "connect to a1b2c3d4e5f6g7-ats.iot.us-east-1.amazonaws.com", "ats.iot"),
    ("CloudFront host", "open https://d1234abcd5678.cloudfront.net", "d1234abcd5678"),
    ("execute-api host", "wss://abc123.execute-api.us-east-1.amazonaws.com/prod", "abc123.execute-api"),
    ("bucket with account id", "s3://auto-heal-training-111122223333-us-east-1/episodes/x.json",
     "auto-heal-training-111122223333"),
]

CASES_KEPT = [
    ("distances", "The red cylinder is 263 mm away; clearance 0.12 m."),
    ("13-digit timestamp", "robot_rx_ms 1793983651744"),
    ("joint angles", "joints [90, 120, 0, 0, 90, 154] at 0.29 m reach"),
    ("version string", "Isaac Sim 5.1 and Cosmos Transfer 2.5"),
    ("command id", "command_id 3f2c9a1e-7b4d-4c2a-9e1f-0a6b7c8d9e0f"),
    ("plain prose", "I picked up the blue cylinder and placed it on the red one."),
    ("time of day", "at 12:30:45 the robot stopped"),
]


def main():
    n = 0
    for name, text, secret in CASES_MASKED:
        out = r(text)
        assert secret not in out, f"{name}: not masked: {out}"
        assert "[REDACTED" in out, f"{name}: no marker: {out}"
        n += 1
        print(f"  PASS  masks {name}")
    for name, text in CASES_KEPT:
        out = r(text)
        assert out == text, f"{name}: changed: {out}"
        n += 1
        print(f"  PASS  keeps {name}")
    nested = redact_obj({"a": ["ip 10.1.2.3"], "b": 5})
    assert nested == {"a": ["ip [REDACTED-IP]"], "b": 5}, nested
    n += 1
    print("  PASS  redact_obj walks dicts and lists")
    print(f"\npassed: {n}")


if __name__ == "__main__":
    main()
