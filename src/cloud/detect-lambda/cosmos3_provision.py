"""
Cosmos 3 Provision Lambda

Starts the Cosmos 3 host EC2 instance and coturn TURN relay if stopped, warms the
Cosmos 3 SageMaker inference endpoint, and checks the WebRTC frame server.
Called by the web viewer on login to ensure detection, inference, and WebRTC are available.

Actions:
  - Warm the Cosmos 3 SageMaker endpoint (primary inference path) via its lifecycle Lambda
  - Start Cosmos 3 host instance if stopped (runs the WebRTC frame server + MoveIt)
  - Start coturn instance if stopped
  - Check if the WebRTC frame server is responding on port 8001
  - Return status: stopped | starting | running | ready
"""

import json
import os
import boto3
import urllib.request
import urllib.error

# Everything is resolved in THIS Lambda's own region at runtime — no instance ids,
# IPs or function names baked in, so the same code works in any account/region:
#   - EC2 instances by their Name tag (set by WebrtcStack)
#   - frame-server private IP from SSM (registered by the server at boot)
#   - endpoint lifecycle Lambda from env, else SSM (published by Cosmos3SageMakerStack)
REGION = os.environ.get("AWS_REGION") or os.environ["AWS_DEFAULT_REGION"]
FRAME_SERVER_TAG = os.environ.get("FRAME_SERVER_NAME_TAG", "auto-heal-webrtc-server")
COTURN_TAG = os.environ.get("COTURN_NAME_TAG", "coturn-relay")
PRIVATE_IP_PARAM = os.environ.get("FRAME_PRIVATE_IP_PARAM", "/auto-heal/cosmos3/private-ip")
LIFECYCLE_FN_PARAM = os.environ.get("ENDPOINT_LIFECYCLE_FN_PARAM", "/auto-heal/cosmos3/lifecycle-fn")
FRAME_SERVER_PORT = 8001

ec2 = boto3.client("ec2", region_name=REGION)
ssm = boto3.client("ssm", region_name=REGION)
_lambda = boto3.client("lambda", region_name=REGION)


def _ssm(name):
    try:
        return ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception as e:  # noqa: BLE001
        print(f"SSM {name} unavailable: {e}", flush=True)
        return None


def find_instance(name_tag):
    """(instance_id, state, private_ip) of the newest non-terminated instance with
    this Name tag in this region, or (None, None, None)."""
    resp = ec2.describe_instances(Filters=[
        {"Name": "tag:Name", "Values": [name_tag]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
    ])
    insts = [i for r in resp["Reservations"] for i in r["Instances"]]
    if not insts:
        return None, None, None
    i = max(insts, key=lambda x: x["LaunchTime"])
    return i["InstanceId"], i["State"]["Name"], i.get("PrivateIpAddress")


ENDPOINT_LIFECYCLE_FN = os.environ.get("ENDPOINT_LIFECYCLE_FN", "")


def ensure_sagemaker_endpoint():
    """Best-effort async warm of the Cosmos 3 SageMaker endpoint via its lifecycle
    Lambda. This is the inference path (planner + detector).

    Fire-and-forget (InvocationType=Event): the endpoint takes ~15-20 min to
    reach InService, so we never wait. Any failure is swallowed so login never breaks.
    """
    fn = ENDPOINT_LIFECYCLE_FN or _ssm(LIFECYCLE_FN_PARAM)
    if not fn:
        return "disabled"
    try:
        _lambda.invoke(
            FunctionName=fn,
            InvocationType="Event",  # async, fire-and-forget
            Payload=json.dumps({"action": "provision"}).encode(),
        )
        print(f"Warmed SageMaker endpoint via {fn}", flush=True)
        return "provisioning"
    except Exception as e:
        print(f"SageMaker endpoint warm failed (non-fatal): {e}", flush=True)
        return "error"


def ensure_coturn_running():
    """Start coturn if it's stopped."""
    try:
        iid, state, _ = find_instance(COTURN_TAG)
        if iid is None:
            return "not_found"
        if state == "stopped":
            print(f"Starting coturn instance {iid}", flush=True)
            ec2.start_instances(InstanceIds=[iid])
            return "starting"
        return state
    except Exception as e:  # noqa: BLE001
        print(f"Coturn check failed: {e}", flush=True)
        return "error"


def check_frame_server_health(private_ip):
    """Check if the WebRTC frame server is responding (in-VPC, port 8001)."""
    if not private_ip:
        return False
    try:
        url = f"http://{private_ip}:{FRAME_SERVER_PORT}/health"
        with urllib.request.urlopen(urllib.request.Request(url), timeout=5) as resp:  # nosec B310 - fixed http:// URL to the in-VPC frame server health check
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def handler(event, context):
    """Lambda handler."""
    print(f"Cosmos 3 host + coturn + SageMaker endpoint provision check", flush=True)

    # Always ensure coturn is running (needed for WebRTC)
    coturn_state = ensure_coturn_running()
    print(f"Coturn state: {coturn_state}", flush=True)

    # Warm the SageMaker endpoint — the inference path (non-blocking)
    endpoint_state = ensure_sagemaker_endpoint()
    print(f"SageMaker endpoint warm: {endpoint_state}", flush=True)

    iid, state, inst_ip = find_instance(FRAME_SERVER_TAG)
    print(f"Frame server instance {iid} state: {state}", flush=True)
    if iid is None:
        return {"status": "not_found",
                "message": f"No instance tagged Name={FRAME_SERVER_TAG} in {REGION} (deploy WebrtcStack).",
                "coturn": coturn_state, "endpoint": endpoint_state}

    if state == "stopped":
        print("Starting frame server instance...", flush=True)
        ec2.start_instances(InstanceIds=[iid])
        return {
            "status": "starting",
            "message": "Cosmos 3 host is starting. WebRTC frame server will come up shortly.",
            "coturn": coturn_state,
            "endpoint": endpoint_state,
        }

    if state == "pending":
        return {
            "status": "starting",
            "message": "Instance is booting up...",
            "coturn": coturn_state,
            "endpoint": endpoint_state,
        }

    if state == "running":
        # Check if the WebRTC frame server is ready
        if check_frame_server_health(_ssm(PRIVATE_IP_PARAM) or inst_ip):
            return {
                "status": "ready",
                "message": "Cosmos 3 host ready (WebRTC frame server up).",
                "coturn": coturn_state,
                "endpoint": endpoint_state,
            }
        else:
            return {
                "status": "loading",
                "message": "Host running. WebRTC frame server is starting...",
                "coturn": coturn_state,
                "endpoint": endpoint_state,
            }

    # stopping, terminated, etc.
    return {
        "status": state,
        "message": f"Instance is in state: {state}",
        "coturn": coturn_state,
        "endpoint": endpoint_state,
    }
