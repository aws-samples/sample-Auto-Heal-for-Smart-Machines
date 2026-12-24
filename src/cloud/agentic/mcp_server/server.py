"""
IoT Core MQTT MCP Server — AI Agent Robot Control

Exposes AWS IoT Core MQTT as MCP tools for AI agents to detect objects,
navigate, and control a robot arm via the auto-heal rover platform.
"""

import json
import base64
import datetime
from typing import Any

import boto3
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "auto-heal-robot",
    stateless_http=True,
)

# ---------------------------------------------------------------------------
# AWS Clients
# ---------------------------------------------------------------------------

REGION = "us-east-2"
STREAM_NAME = "auto-heal-rover-camera"
ENDPOINT_NAME = "auto-heal-object-detection"
IMAGE_WIDTH = 640
IMAGE_HEIGHT = 480
CONFIDENCE_THRESHOLD = 0.3

kvs_client = boto3.client("kinesisvideo", region_name=REGION)
sagemaker_client = boto3.client("sagemaker-runtime", region_name=REGION)
iot_client = boto3.client("iot-data", region_name=REGION)

# COCO class ID to name mapping (Faster R-CNN, 1-indexed)
COCO_ID_TO_NAME = {
    1: "person", 2: "bicycle", 3: "car", 4: "motorcycle", 5: "airplane",
    6: "bus", 7: "train", 8: "truck", 9: "boat", 10: "traffic light",
    11: "fire hydrant", 13: "stop sign", 14: "parking meter", 15: "bench",
    16: "bird", 17: "cat", 18: "dog", 19: "horse", 20: "sheep",
    21: "cow", 22: "elephant", 23: "bear", 24: "zebra", 25: "giraffe",
    27: "backpack", 28: "umbrella", 31: "handbag", 32: "tie", 33: "suitcase",
    34: "frisbee", 35: "skis", 36: "snowboard", 37: "sports ball", 38: "kite",
    39: "baseball bat", 40: "baseball glove", 41: "skateboard", 42: "surfboard",
    43: "tennis racket", 44: "bottle", 46: "wine glass", 47: "cup",
    48: "fork", 49: "knife", 50: "spoon", 51: "bowl", 52: "banana",
    53: "apple", 54: "sandwich", 55: "orange", 56: "broccoli", 57: "carrot",
    58: "hot dog", 59: "pizza", 60: "donut", 61: "cake", 62: "chair",
    63: "couch", 64: "potted plant", 65: "bed", 67: "dining table",
    70: "toilet", 72: "tv", 73: "laptop", 74: "mouse", 75: "remote",
    76: "keyboard", 77: "cell phone", 78: "microwave", 79: "oven",
    80: "toaster", 81: "sink", 82: "refrigerator", 84: "book", 85: "clock",
    86: "vase", 87: "scissors", 88: "teddy bear", 89: "hair drier",
    90: "toothbrush",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_kvs_frame() -> bytes | None:
    """Pull the latest JPEG frame from the KVS stream."""
    endpoint_response = kvs_client.get_data_endpoint(
        StreamName=STREAM_NAME,
        APIName="GET_IMAGES",
    )
    data_endpoint = endpoint_response["DataEndpoint"]

    kvs_archived = boto3.client(
        "kinesis-video-archived-media",
        endpoint_url=data_endpoint,
        region_name=REGION,
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    response = kvs_archived.get_images(
        StreamName=STREAM_NAME,
        ImageSelectorType="SERVER_TIMESTAMP",
        StartTimestamp=now - datetime.timedelta(seconds=5),
        EndTimestamp=now,
        SamplingInterval=200,
        Format="JPEG",
        WidthPixels=IMAGE_WIDTH,
        HeightPixels=IMAGE_HEIGHT,
        MaxResults=1,
    )

    images = response.get("Images", [])
    if not images:
        return None

    image_content = images[0].get("ImageContent")
    if image_content:
        return base64.b64decode(image_content)
    return None


def _invoke_sagemaker(image_bytes: bytes) -> list[dict[str, Any]]:
    """Send image to SageMaker Faster R-CNN endpoint, return detections."""
    payload = json.dumps({
        "image": base64.b64encode(image_bytes).decode(),
        "queries": [
            "a cup", "a bottle", "a ball", "an apple", "a banana", "a book",
            "a pen", "a phone", "a remote control", "a toy", "a block",
            "a can", "a box", "a bowl", "a mug", "a scissors", "a key",
        ],
        "threshold": CONFIDENCE_THRESHOLD,
    })

    response = sagemaker_client.invoke_endpoint(
        EndpointName=ENDPOINT_NAME,
        ContentType="application/json",
        Body=payload,
        Accept="application/json",
    )
    result = json.loads(response["Body"].read().decode())
    return result.get("detections", [])


def _suppress_overlaps(detections: list[dict], iou_threshold: float = 0.5) -> list[dict]:
    """Non-Maximum Suppression — keep highest confidence for overlapping boxes."""
    if len(detections) <= 1:
        return detections

    detections = sorted(detections, key=lambda d: d["confidence"], reverse=True)
    keep = []

    for det in detections:
        overlaps = False
        for kept in keep:
            if _compute_iou(det["bbox"], kept["bbox"]) > iou_threshold:
                overlaps = True
                break
        if not overlaps:
            keep.append(det)
    return keep


def _compute_iou(bbox1: list, bbox2: list) -> float:
    """Compute IoU of two [x, y, w, h] bounding boxes."""
    x1, y1, w1, h1 = bbox1
    x2, y2, w2, h2 = bbox2

    ax1, ay1, ax2, ay2 = x1, y1, x1 + w1, y1 + h1
    bx1, by1, bx2, by2 = x2, y2, x2 + w2, y2 + h2

    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)

    if ix1 >= ix2 or iy1 >= iy2:
        return 0.0

    intersection = (ix2 - ix1) * (iy2 - iy1)
    union = w1 * h1 + w2 * h2 - intersection
    return intersection / union if union > 0 else 0.0


def _publish_mqtt(topic: str, payload: dict) -> None:
    """Publish a JSON message to an IoT Core MQTT topic."""
    iot_client.publish(
        topic=topic,
        qos=1,
        payload=json.dumps(payload),
    )


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def detect_objects() -> list[dict[str, Any]]:
    """Detect objects in the robot's camera view using cloud-based Faster R-CNN.

    Pulls the latest frame from the Kinesis Video Stream (auto-heal-rover-camera),
    sends it to the SageMaker object detection endpoint, applies Non-Maximum
    Suppression, and publishes a bounding-box overlay to the robot's video stream
    via MQTT (auto-heal/detect/overlay).

    Returns a list of detected objects, each with:
      - label: object class name (e.g. "cup", "bottle")
      - bbox: [x, y, width, height] in pixels
      - center: [center_x, center_y] in pixels
      - confidence: detection confidence 0.0-1.0

    Use the center coordinates from the response when calling move_to_object
    or grasp_object.
    """
    image_bytes = _get_kvs_frame()
    if not image_bytes:
        return [{"error": "Failed to get frame from KVS stream. Is the robot streaming?"}]

    try:
        detections = _invoke_sagemaker(image_bytes)
    except Exception as e:
        return [{"error": f"SageMaker inference failed: {str(e)}"}]

    if not detections:
        _publish_mqtt("auto-heal/detect/overlay", {"not_found": True, "label": "No objects detected"})
        return []

    detections = _suppress_overlaps(detections)

    objects = [
        {
            "label": det.get("class", det.get("label", "object")),
            "bbox": det["bbox"],
            "center": det["center"],
            "confidence": round(det["confidence"], 2),
        }
        for det in detections
    ]

    _publish_mqtt("auto-heal/detect/overlay", {"objects": objects})
    return objects


@mcp.tool()
def move_to_object(label: str, center_x: int, center_y: int) -> dict[str, Any]:
    """Move the robot toward a detected object.

    The robot will turn to face the object and then drive forward until it
    reaches approximately 200mm from the target. Use detect_objects() first
    to get the center coordinates of the desired object.

    Args:
        label: The object class name (e.g. "cup", "bottle") for logging.
        center_x: X pixel coordinate of the object center in the camera frame.
        center_y: Y pixel coordinate of the object center in the camera frame.

    Returns:
        Confirmation dict with the command that was sent.
    """
    payload = {
        "label": label,
        "center": [center_x, center_y],
        "bbox": [center_x - 50, center_y - 50, 100, 100],
    }
    _publish_mqtt("auto-heal/detect/move", payload)
    return {"status": "move_command_sent", "target": label, "center": [center_x, center_y]}


@mcp.tool()
def grasp_object(label: str, center_x: int, center_y: int) -> dict[str, Any]:
    """Command the robot arm to grasp an object at the given pixel position.

    The robot must already be close to the object (use move_to_object first).
    The robot will initialize its arm, read the depth sensor at the target
    pixel, compute inverse kinematics, and close the gripper.

    Args:
        label: The object class name (e.g. "cup") for logging.
        center_x: X pixel coordinate of the object center in the camera frame.
        center_y: Y pixel coordinate of the object center in the camera frame.

    Returns:
        Confirmation dict with the grasp command that was sent.
    """
    payload = {
        "grasp": True,
        "label": label,
        "center": [center_x, center_y],
        "bbox": [center_x - 50, center_y - 50, 100, 100],
    }
    _publish_mqtt("auto-heal/detect/grasp", payload)
    return {"status": "grasp_command_sent", "target": label, "center": [center_x, center_y]}


@mcp.tool()
def drive(direction: str, distance_mm: int = 0, angle_deg: int = 0) -> dict[str, Any]:
    """Move the robot base a measured distance or turn a measured angle (closed-loop on
    the robot, odometry-based; it stops on the target and reports the achieved move on
    auto-heal/drive/status).

    Args:
        direction: One of "forward", "backward", "left", "right" (strafe),
            "turn_left", "turn_right", "stop".
        distance_mm: Millimetres for forward/backward/left/right (1-1000, default 50).
        angle_deg: Degrees for turn_left/turn_right (1-180, default 15).

    Returns:
        Confirmation dict with the drive command that was sent. This tool does NOT gate on
        the lidar; the agent runtime's drive() does.
    """
    turns = {"turn_left", "turn_right"}
    valid_directions = {"forward", "backward", "left", "right", "stop"} | turns
    if direction not in valid_directions:
        return {"error": f"Invalid direction '{direction}'. Must be one of: {valid_directions}"}
    payload: dict[str, Any] = {"direction": direction}
    if direction in turns:
        payload["angle_deg"] = int(max(1, min(180, abs(angle_deg or 15))))
    elif direction != "stop":
        payload["distance_mm"] = int(max(1, min(1000, abs(distance_mm or 50))))
    _publish_mqtt("auto-heal/control/drive", payload)
    return {"status": "drive_command_sent", **payload}


@mcp.tool()
def arm_control(action: str) -> dict[str, Any]:
    """Control the robot arm with a high-level action.

    Args:
        action: Arm action to perform. One of:
            - "up": Raise the arm
            - "down": Lower the arm
            - "open": Open the gripper
            - "close": Close the gripper
            - "init": Move arm to initial/home position

    Returns:
        Confirmation dict with the arm command that was sent.
    """
    valid_actions = {"up", "down", "open", "close", "init"}
    if action not in valid_actions:
        return {"error": f"Invalid action '{action}'. Must be one of: {valid_actions}"}

    payload = {"action": action}
    _publish_mqtt("auto-heal/arm/command", payload)
    return {"status": "arm_command_sent", "action": action}


@mcp.tool()
def get_battery_status() -> dict[str, Any]:
    """Get the robot's latest battery status.

    Queries the most recent message published to auto-heal/battery by
    retrieving the retained message from the IoT device shadow or the
    latest S3-stored telemetry.

    Returns:
        Battery status dict with voltage, percentage, and charging state
        if available, or an error message if no data is found.
    """
    try:
        # Try to get the retained message on the battery topic
        response = iot_client.get_retained_message(topic="auto-heal/battery")
        payload_bytes = response.get("Payload", b"")
        if payload_bytes:
            return json.loads(payload_bytes)
    except iot_client.exceptions.ResourceNotFoundException:
        pass
    except Exception:
        pass

    # Fallback: query S3 for most recent battery data
    try:
        s3_client = boto3.client("s3", region_name=REGION)
        # Get account ID for bucket name
        sts_client = boto3.client("sts", region_name=REGION)
        account_id = sts_client.get_caller_identity()["Account"]
        bucket = f"auto-heal-shared-{account_id}-{REGION}"
        prefix = "iot-data/auto-heal/battery/"

        response = s3_client.list_objects_v2(
            Bucket=bucket,
            Prefix=prefix,
            MaxKeys=1,
        )
        # Sort by key (timestamp-based) to get latest
        objects = response.get("Contents", [])
        if not objects:
            return {"error": "No battery data available. Is the robot publishing telemetry?"}

        # Get the most recent object
        latest = sorted(objects, key=lambda o: o["LastModified"], reverse=True)[0]
        obj_response = s3_client.get_object(Bucket=bucket, Key=latest["Key"])
        data = json.loads(obj_response["Body"].read().decode())
        return data
    except Exception as e:
        return {"error": f"Failed to retrieve battery status: {str(e)}"}


@mcp.tool()
def get_robot_position() -> dict[str, Any]:
    """Get the robot's latest odometry (position and orientation).

    Queries the most recent message published to auto-heal/odom_raw by
    retrieving the retained message or the latest S3-stored telemetry.

    Returns:
        Odometry dict with position (x, y, z) and orientation (quaternion)
        if available, or an error message if no data is found.
    """
    try:
        response = iot_client.get_retained_message(topic="auto-heal/odom_raw")
        payload_bytes = response.get("Payload", b"")
        if payload_bytes:
            return json.loads(payload_bytes)
    except iot_client.exceptions.ResourceNotFoundException:
        pass
    except Exception:
        pass

    # Fallback: query S3 for most recent odom data
    try:
        s3_client = boto3.client("s3", region_name=REGION)
        sts_client = boto3.client("sts", region_name=REGION)
        account_id = sts_client.get_caller_identity()["Account"]
        bucket = f"auto-heal-shared-{account_id}-{REGION}"
        prefix = "iot-data/auto-heal/odom_raw/"

        response = s3_client.list_objects_v2(
            Bucket=bucket,
            Prefix=prefix,
            MaxKeys=1,
        )
        objects = response.get("Contents", [])
        if not objects:
            return {"error": "No odometry data available. Is the robot publishing telemetry?"}

        latest = sorted(objects, key=lambda o: o["LastModified"], reverse=True)[0]
        obj_response = s3_client.get_object(Bucket=bucket, Key=latest["Key"])
        data = json.loads(obj_response["Body"].read().decode())
        return data
    except Exception as e:
        return {"error": f"Failed to retrieve odometry: {str(e)}"}
