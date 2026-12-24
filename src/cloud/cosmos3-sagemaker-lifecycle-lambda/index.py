"""
Cosmos 3 Nano — SageMaker Async Endpoint Lifecycle Manager

Handles start (provision) and stop (cleanup) of the SageMaker async endpoint.
The Model and EndpointConfig are managed by CDK — this Lambda only
creates/deletes the Endpoint resource itself.

Actions (passed via event payload):
  - provision: Create Endpoint (if not running) using existing EndpointConfig
  - cleanup:   Delete Endpoint to stop billing
  - status:    Return current endpoint status

Environment Variables:
  ENDPOINT_NAME        - SageMaker endpoint name
  ENDPOINT_CONFIG_NAME - SageMaker endpoint config name (for re-creation)

Usage:
  Start:  {"action": "provision"}
  Stop:   {"action": "cleanup"}
  Check:  {"action": "status"}

Nightly cleanup is OFF by default (the endpoint is always-on). When the stack is
deployed with `-c enableNightlyCleanup=true`, an EventBridge rule invokes this with
{"action": "cleanup"} at midnight UTC.
"""
import json
import os
import boto3

sm_client = boto3.client("sagemaker")

ENDPOINT_NAME = os.environ.get("ENDPOINT_NAME", "cosmos3-nano-async-endpoint")
ENDPOINT_CONFIG_NAME = os.environ.get("ENDPOINT_CONFIG_NAME", "cosmos3-nano-async-epc")


def get_endpoint_status():
    """Check current endpoint status. Returns None if endpoint doesn't exist."""
    try:
        resp = sm_client.describe_endpoint(EndpointName=ENDPOINT_NAME)
        return resp["EndpointStatus"]
    except sm_client.exceptions.ClientError as e:
        if "Could not find endpoint" in str(e):
            return None
        raise


def provision():
    """
    Create the Endpoint using the existing EndpointConfig (managed by CDK).
    Idempotent — if already running, returns current status.
    """
    status = get_endpoint_status()

    if status == "InService":
        return {"statusCode": 200, "status": "InService", "body": "Endpoint already running"}
    if status == "Creating":
        return {"statusCode": 200, "status": "Creating", "body": "Endpoint is starting up (~15 min for Cosmos3-Nano model download + loading)"}
    if status == "Updating":
        return {"statusCode": 200, "status": "Updating", "body": "Endpoint is updating"}

    # If Failed, delete and recreate
    if status == "Failed":
        print(f"Endpoint in Failed state, deleting before recreate...")
        try:
            sm_client.delete_endpoint(EndpointName=ENDPOINT_NAME)
            import time
            time.sleep(10)
        except Exception as e:
            print(f"Delete failed endpoint error: {e}")

    # If Deleting, wait
    if status == "Deleting":
        return {"statusCode": 200, "status": "Deleting", "body": "Endpoint is being deleted. Try again in a minute."}

    # Endpoint doesn't exist — create it using CDK-managed EndpointConfig
    if status is None:
        # Verify EndpointConfig exists
        try:
            sm_client.describe_endpoint_config(EndpointConfigName=ENDPOINT_CONFIG_NAME)
        except sm_client.exceptions.ClientError:
            return {
                "statusCode": 500,
                "status": "Error",
                "body": f"EndpointConfig '{ENDPOINT_CONFIG_NAME}' not found. Deploy the CDK stack first."
            }

        print(f"Creating endpoint: {ENDPOINT_NAME} with config: {ENDPOINT_CONFIG_NAME}")
        sm_client.create_endpoint(
            EndpointName=ENDPOINT_NAME,
            EndpointConfigName=ENDPOINT_CONFIG_NAME,
        )
        return {
            "statusCode": 200,
            "status": "Creating",
            "body": "Endpoint creating (~20 min: NIM model load + TensorRT build; SageMaker falls through the instance pools on capacity errors)"
        }

    return {"statusCode": 200, "status": status or "Unknown", "body": f"Endpoint status: {status}"}


def cleanup():
    """
    Delete the Endpoint to stop all compute costs.
    The Model and EndpointConfig remain (managed by CDK) for quick restart.
    """
    status = get_endpoint_status()

    if status is None:
        return {
            "statusCode": 200,
            "status": "NotFound",
            "body": "Endpoint already deleted. No costs running."
        }

    if status == "Deleting":
        return {
            "statusCode": 200,
            "status": "Deleting",
            "body": "Endpoint is already being deleted."
        }

    print(f"Deleting endpoint: {ENDPOINT_NAME} (current status: {status})")
    try:
        sm_client.delete_endpoint(EndpointName=ENDPOINT_NAME)
        return {
            "statusCode": 200,
            "status": "Deleting",
            "body": f"Endpoint '{ENDPOINT_NAME}' deletion initiated. Costs will stop in ~1 min.",
        }
    except Exception as e:
        return {
            "statusCode": 500,
            "status": "Error",
            "body": f"Failed to delete endpoint: {str(e)}"
        }


def handler(event, context):
    """Lambda handler. Action from event payload or defaults to 'status'."""
    print(f"Event: {json.dumps(event)}")

    action = event.get("action", "status").lower()

    if action == "provision":
        return provision()
    elif action == "cleanup":
        return cleanup()
    elif action == "status":
        status = get_endpoint_status()
        return {
            "statusCode": 200,
            "status": status or "NotFound",
            "body": f"Endpoint status: {status or 'Not deployed (run provision to start)'}",
        }
    else:
        return {
            "statusCode": 400,
            "body": f"Unknown action: {action}. Use 'provision', 'cleanup', or 'status'."
        }
