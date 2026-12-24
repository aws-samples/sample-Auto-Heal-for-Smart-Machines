"""
Frame Proxy Lambda

Fetches the latest frame from the Cosmos 3 WebRTC viewer frame server
(private IP) and returns it as base64 JPEG. Called by the web viewer
via Cognito-authenticated Lambda.invoke().

This avoids mixed-content issues and self-signed cert problems by
proxying through Lambda (which has VPC access to Cosmos 3).
"""

import json
import os
import base64
import urllib.request
import urllib.error
import boto3

# Resolved at runtime in this Lambda's own region — no hardcoded region or IP. The
# frame server registers its private (in-VPC) IP at boot; this Lambda runs in the
# same VPC and reads it on port 8001.
REGION = os.environ.get("AWS_REGION") or os.environ["AWS_DEFAULT_REGION"]
PRIVATE_IP_PARAM = os.environ.get("FRAME_PRIVATE_IP_PARAM", "/auto-heal/cosmos3/private-ip")
FRAME_SERVER_PORT = 8001

ssm = boto3.client("ssm", region_name=REGION)

_frame_server_url = None


def get_frame_server_url():
    """http://<frame-server private IP>:8001 from SSM (cached per container)."""
    global _frame_server_url
    if not _frame_server_url:
        ip = ssm.get_parameter(Name=PRIVATE_IP_PARAM)["Parameter"]["Value"]
        _frame_server_url = f"http://{ip}:{FRAME_SERVER_PORT}"
    return _frame_server_url


def handler(event, context):
    """Lambda handler — returns latest frame as base64 JPEG."""
    url = get_frame_server_url()

    try:
        req = urllib.request.Request(f"{url}/frame", method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - fixed http:// URL to the in-VPC frame server
            jpeg_data = resp.read()
            b64 = base64.b64encode(jpeg_data).decode()

            return {
                "statusCode": 200,
                "image": b64,
                "contentType": "image/jpeg",
                "width": 640,
                "height": 480,
            }

    except urllib.error.HTTPError as e:
        if e.code == 503:
            return {
                "statusCode": 503,
                "error": "No frame available — robot not streaming",
            }
        return {"statusCode": e.code, "error": str(e)}

    except Exception as e:
        return {
            "statusCode": 500,
            "error": f"Frame server unreachable: {str(e)}",
        }
