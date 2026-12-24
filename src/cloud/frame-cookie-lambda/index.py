"""
Frame signed-cookie minter — gates the public CloudFront /frame* path with the
operator's Cognito session.

WHY: the camera-frame path (CloudFront /frame* -> ALB -> frame server) was
anonymously public. The agent and the detect Lambda now fetch frames IN-VPC, so
the ONLY remaining public consumer is the browser <img> live-view. This Lambda
lets the browser obtain short-lived CloudFront SIGNED COOKIES after it has logged
in, and the /frame* behavior is configured to REQUIRE those cookies (a trusted
key group), so an anonymous caller with no cookie now gets 403.

AUTHENTICATION (the gate verifies a credential, it does not merely detect one):
this function is invoked by the browser through the AWS SDK using the operator's
Cognito-authenticated IAM credentials (the identity pool `authenticatedRole`).
Only an authenticated Cognito identity can assume that role, and only that role is
granted lambda:InvokeFunction on this function — so the SigV4-signed invoke IS the
authentication, exactly like the existing detect / provision Lambdas. There is no
anonymous entry point (no function URL, no API Gateway): if you can invoke it, AWS
IAM has already proven you hold valid authenticated Cognito credentials.

It signs a CloudFront CANNED policy for the /frame* resource with the private key
whose public half is registered in the CloudFront key group on that behavior, and
returns the four CloudFront-* cookie values (RSA-SHA256 signature) for the browser to set.

No hardcoded ids: the CloudFront domain, key-pair id, and the private-key secret
name all arrive via environment variables set by ViewerStack.
"""

import base64
import json
import os
import time

import boto3
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

_secrets = boto3.client("secretsmanager")

# Env (set by ViewerStack): the CloudFront distribution domain, the CloudFront
# public-key id for the registered key, the Secrets Manager secret holding the
# PEM private key, and the cookie lifetime.
CF_DOMAIN = os.environ["CF_DOMAIN"]
CF_KEY_PAIR_ID = os.environ["CF_KEY_PAIR_ID"]
PRIVATE_KEY_SECRET_ARN = os.environ["PRIVATE_KEY_SECRET_ARN"]
COOKIE_TTL_SECONDS = int(os.environ.get("COOKIE_TTL_SECONDS", "3600"))

_private_key_pem = None


def _get_private_key():
    """Load + cache the PEM private key from Secrets Manager (cold start only)."""
    global _private_key_pem
    if _private_key_pem is None:
        resp = _secrets.get_secret_value(SecretId=PRIVATE_KEY_SECRET_ARN)
        _private_key_pem = resp["SecretString"].encode("utf-8")
    return serialization.load_pem_private_key(_private_key_pem, password=None)


def _cf_b64(data: bytes) -> str:
    """CloudFront's base64 variant: +/=  ->  -~_  (URL/cookie safe)."""
    return (
        base64.b64encode(data)
        .decode("utf-8")
        .replace("+", "-")
        .replace("=", "_")
        .replace("/", "~")
    )


def handler(event, context):
    """Return CloudFront signed-cookie values for the /frame* resource.

    Response shape (consumed by the React app, which sets each as a cookie):
      {
        "domain": "<cf-domain>",
        "resource": "https://<cf-domain>/frame*",
        "expires": <epoch>,
        "cookies": {
          "CloudFront-Policy":      "...",
          "CloudFront-Signature":   "...",
          "CloudFront-Key-Pair-Id": "...",
          "CloudFront-Hash-Algorithm": "SHA256",
        }
      }
    """
    expires = int(time.time()) + COOKIE_TTL_SECONDS
    resource = f"https://{CF_DOMAIN}/frame*"

    # CloudFront CANNED policy (wildcard resource + DateLessThan only). The policy
    # JSON must be compact and exactly this shape for a canned policy.
    policy = {
        "Statement": [
            {
                "Resource": resource,
                "Condition": {"DateLessThan": {"AWS:EpochTime": expires}},
            }
        ]
    }
    policy_json = json.dumps(policy, separators=(",", ":")).encode("utf-8")

    # RSA-SHA256 signature; CloudFront needs the CloudFront-Hash-Algorithm=SHA256 cookie to
    # verify it (the default, without that cookie, is SHA-1).
    signature = _get_private_key().sign(policy_json, padding.PKCS1v15(), hashes.SHA256())

    return {
        "domain": CF_DOMAIN,
        "resource": resource,
        "expires": expires,
        "cookies": {
            "CloudFront-Policy": _cf_b64(policy_json),
            "CloudFront-Signature": _cf_b64(signature),
            "CloudFront-Key-Pair-Id": CF_KEY_PAIR_ID,
            "CloudFront-Hash-Algorithm": "SHA256",
        },
    }
