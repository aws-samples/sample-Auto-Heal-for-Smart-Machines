"""Offline test for the frame signed-cookie minter: python3 src/cloud/frame-cookie-lambda/test_cookies.py

Needs `cryptography`. Signs with a throwaway RSA key and checks the cookies CloudFront expects.
"""
import base64
import json
import os
import sys
from unittest import mock

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # nosemgrep: insufficient-rsa-key-size - the size CloudFront accepts
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()

os.environ.update({"CF_DOMAIN": "d111111abcdef8.cloudfront.net", "CF_KEY_PAIR_ID": "test-key-pair-id",
                   "PRIVATE_KEY_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:111122223333:secret:x"})
boto3 = mock.MagicMock()
boto3.client.return_value.get_secret_value.return_value = {"SecretString": PEM}
sys.modules["boto3"] = boto3
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import index  # noqa: E402


def cf_b64decode(s):
    return base64.b64decode(s.replace("-", "+").replace("_", "=").replace("~", "/"))


def main():
    n = 0
    out = index.handler({}, None)
    cookies = out["cookies"]
    assert cookies["CloudFront-Hash-Algorithm"] == "SHA256", cookies
    assert cookies["CloudFront-Key-Pair-Id"] == "test-key-pair-id"
    n += 1
    print("  PASS  returns the CloudFront-Hash-Algorithm=SHA256 cookie")

    policy = cf_b64decode(cookies["CloudFront-Policy"])
    signature = cf_b64decode(cookies["CloudFront-Signature"])
    KEY.public_key().verify(signature, policy, padding.PKCS1v15(), hashes.SHA256())
    n += 1
    print("  PASS  the signature verifies as RSA-SHA256 over the policy")

    try:
        KEY.public_key().verify(signature, policy, padding.PKCS1v15(), hashes.SHA512())
        raise AssertionError("signature verifies with another hash")
    except InvalidSignature:
        pass
    n += 1
    print("  PASS  the signature does not verify with a different hash")

    stmt = json.loads(policy)["Statement"][0]
    assert stmt["Resource"] == "https://d111111abcdef8.cloudfront.net/frame*", stmt
    assert stmt["Condition"]["DateLessThan"]["AWS:EpochTime"] == out["expires"]
    n += 1
    print("  PASS  canned policy covers /frame* until the returned expiry")
    print(f"\npassed: {n}")


if __name__ == "__main__":
    main()
