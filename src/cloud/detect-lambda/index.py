"""
WebRTC Frame Detector Lambda — Cosmos 3 Nano Object Detection

Triggered by IoT Rule on auto-heal/detect/target.
1. Pulls the latest FRESH frame from the robot's WebRTC stream (served by the
   frame server at CloudFront /frame — NOT KVS; the KVS stream carries the side
   verification webcam, not the detection camera)
2. Sends to SageMaker JumpStart object detection endpoint (Faster R-CNN / COCO 80 classes)
3. Matches detected objects against target description (color + class)
4. Publishes bounding box overlay back via IoT MQTT

Input (from MQTT auto-heal/detect/target):
  {"color": "blue", "shape": "bottle"}
  {"target": "cup"}
  {"target": null}  -> clears overlay

Output (to MQTT auto-heal/detect/overlay):
  {"label": "blue bottle", "bbox": [x,y,w,h], "center": [cx,cy], "confidence": 0.9}
  {"not_found": true, "label": "blue bottle"}
  {"clear": true}
"""
import json
import base64
import time
import boto3
import os

# Clients
kvs_client = boto3.client('kinesisvideo', region_name=os.environ.get('AWS_REGION', 'us-east-2'))
sagemaker_client = boto3.client('sagemaker-runtime', region_name=os.environ.get('AWS_REGION', 'us-east-2'))
iot_client = boto3.client('iot-data', region_name=os.environ.get('AWS_REGION', 'us-east-2'))
ssm_client = boto3.client('ssm', region_name=os.environ.get('AWS_REGION', 'us-east-2'))

# Cosmos 3 Nano is served by a SageMaker endpoint (NVIDIA NIM) now that the EC2 vLLM
# server is retired. Resolve the endpoint NAME from SSM (no hardcoded endpoint).
COSMOS3_MODEL_ID = "nvidia/cosmos3-nano-reasoner"
COSMOS3_ENDPOINT_PARAM = os.environ.get("COSMOS3_ENDPOINT_PARAM", "/auto-heal/cosmos3/endpoint-name")
_cosmos3_endpoint = None


def get_cosmos3_endpoint():
    """Resolve the Cosmos 3 SageMaker endpoint name from SSM (cached on cold start)."""
    global _cosmos3_endpoint
    if _cosmos3_endpoint:
        return _cosmos3_endpoint
    _cosmos3_endpoint = ssm_client.get_parameter(Name=COSMOS3_ENDPOINT_PARAM)["Parameter"]["Value"]
    return _cosmos3_endpoint


# This Lambda runs INSIDE the auto-heal VPC (same VPC as the WebRTC frame-server
# host), so it fetches frames directly over the private network from the host's
# PRIVATE ip (published to SSM on boot) rather than the public CloudFront /frame
# path. That keeps the detection frame fetch in-VPC and lets the public /frame path
# be auth-gated. No hardcoded URL, no public fallback (fail loudly instead).
FRAME_PRIVATE_IP_PARAM = os.environ.get("FRAME_PRIVATE_IP_PARAM", "/auto-heal/cosmos3/private-ip")
FRAME_SERVER_PORT = os.environ.get("FRAME_SERVER_PORT", "8001")
_frame_url = None


def get_frame_url():
    """Build the in-VPC frame URL from the WebRTC host private IP in SSM (cached)."""
    global _frame_url
    if _frame_url:
        return _frame_url
    private_ip = ssm_client.get_parameter(Name=FRAME_PRIVATE_IP_PARAM)["Parameter"]["Value"].strip()
    _frame_url = f"http://{private_ip}:{FRAME_SERVER_PORT}/frame"
    return _frame_url

STREAM_NAME = os.environ.get('KVS_STREAM_NAME', 'auto-heal-rover-camera')
OVERLAY_TOPIC = os.environ.get('OVERLAY_TOPIC', 'auto-heal/detect/overlay')
ENDPOINT_NAME = os.environ.get('SAGEMAKER_ENDPOINT', 'auto-heal-object-detection')
IMAGE_WIDTH = 640
IMAGE_HEIGHT = 480
CONFIDENCE_THRESHOLD = 0.3

# COCO class ID to name mapping (91 classes, 1-indexed as used by Faster R-CNN)
COCO_ID_TO_NAME = {
    1: 'person', 2: 'bicycle', 3: 'car', 4: 'motorcycle', 5: 'airplane',
    6: 'bus', 7: 'train', 8: 'truck', 9: 'boat', 10: 'traffic light',
    11: 'fire hydrant', 13: 'stop sign', 14: 'parking meter', 15: 'bench',
    16: 'bird', 17: 'cat', 18: 'dog', 19: 'horse', 20: 'sheep',
    21: 'cow', 22: 'elephant', 23: 'bear', 24: 'zebra', 25: 'giraffe',
    27: 'backpack', 28: 'umbrella', 31: 'handbag', 32: 'tie', 33: 'suitcase',
    34: 'frisbee', 35: 'skis', 36: 'snowboard', 37: 'sports ball', 38: 'kite',
    39: 'baseball bat', 40: 'baseball glove', 41: 'skateboard', 42: 'surfboard',
    43: 'tennis racket', 44: 'bottle', 46: 'wine glass', 47: 'cup',
    48: 'fork', 49: 'knife', 50: 'spoon', 51: 'bowl', 52: 'banana',
    53: 'apple', 54: 'sandwich', 55: 'orange', 56: 'broccoli', 57: 'carrot',
    58: 'hot dog', 59: 'pizza', 60: 'donut', 61: 'cake', 62: 'chair',
    63: 'couch', 64: 'potted plant', 65: 'bed', 67: 'dining table',
    70: 'toilet', 72: 'tv', 73: 'laptop', 74: 'mouse', 75: 'remote',
    76: 'keyboard', 77: 'cell phone', 78: 'microwave', 79: 'oven',
    80: 'toaster', 81: 'sink', 82: 'refrigerator', 84: 'book', 85: 'clock',
    86: 'vase', 87: 'scissors', 88: 'teddy bear', 89: 'hair drier',
    90: 'toothbrush',
}


def get_webrtc_frame(max_age_ms=1200, wait_s=6.0, min_detail=12.0):
    """Pull the LATEST FRESH, quality-checked WebRTC frame from the frame server.

    The robot streams its Orbbec camera over WebRTC to the Cosmos 3 viewer, which
    decodes it and serves the latest frame at CloudFront `/frame` (there is NO KVS
    in this path — the KVS stream carries the side verification webcam, not the
    detection camera). Because it's a live WebRTC frame relayed through a decoder and
    a CDN, `/frame` lags the robot's real-time view, and acting on a stale frame is
    the root cause of the robot driving toward a lagging target and of placements
    landing in the wrong spot.

    The frame server reports honest frame age in `X-Frame-Age-Ms`, reset each time a
    NEW WebRTC frame decodes. We only accept a frame that is BOTH fresh
    (age <= max_age_ms) AND passes a cheap quality check (decodes, sane size, not
    blank/near-uniform), retrying until one qualifies or wait_s elapses, then fall
    back to the freshest decodable frame seen rather than hard-failing. Returns the
    JPEG bytes, or None if nothing decodable arrived.
    """
    import urllib.request

    FRAME_URL = get_frame_url()
    deadline = time.time() + wait_s
    best = None  # (age_ms, bytes) — freshest decodable frame seen, as a fallback

    while time.time() < deadline:
        try:
            req = urllib.request.Request(FRAME_URL)
            with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - fixed http:// URL to the in-VPC frame server
                if resp.status != 200:
                    time.sleep(0.2)
                    continue
                data = resp.read()
                if len(data) <= 1000:  # not a valid JPEG
                    time.sleep(0.2)
                    continue
                try:
                    age_ms = int(resp.headers.get("X-Frame-Age-Ms", "999999"))
                except (TypeError, ValueError):
                    age_ms = 999999

                ok, detail = _frame_quality(data)
                if not ok:
                    time.sleep(0.2)
                    continue

                # Track the freshest decodable frame as a fallback.
                if best is None or age_ms < best[0]:
                    best = (age_ms, data)

                if age_ms <= max_age_ms and detail >= min_detail:
                    print(f"Frame OK: age={age_ms}ms detail={detail:.1f}", flush=True)
                    return data
                # Fresh-but-low-detail or stale — keep polling for a better one.
                time.sleep(0.2)
        except Exception as e:
            print(f"Frame server attempt failed: {e}", flush=True)
            time.sleep(0.3)

    if best is not None:
        print(f"Frame server: no fresh+clear frame within {wait_s}s; "
              f"using freshest decodable ({best[0]}ms old)", flush=True)
        return best[1]

    print("Frame server unavailable (no decodable frame)", flush=True)
    return None


def _frame_quality(jpeg_bytes):
    """Cheap quality gate: (ok, detail_score). Rejects blank/frozen/near-uniform
    frames that produce hallucinated detections. detail_score is the std-dev of a
    downsampled grayscale thumbnail; a near-uniform frame scores near 0. If Pillow
    is unavailable in the Lambda runtime, fall back to accepting the frame (size was
    already validated by the caller)."""
    try:
        import io
        from PIL import Image, ImageStat
        im = Image.open(io.BytesIO(jpeg_bytes))
        im.verify()  # detect truncated/corrupt JPEG
        im = Image.open(io.BytesIO(jpeg_bytes)).convert("L")
        w, h = im.size
        if w < 320 or h < 240:
            return (False, 0.0)
        small = im.resize((64, 48))
        return (True, float(ImageStat.Stat(small).stddev[0]))
    except ImportError:
        return (True, 999.0)  # no Pillow in runtime — don't block on quality
    except Exception:  # noqa: BLE001 — any decode failure is a bad frame
        return (False, 0.0)


# Backward-compatible alias. These frames come from the robot's WebRTC stream via
# the frame server, NOT from KVS; the old name `get_kvs_image` was a misnomer.
get_kvs_image = get_webrtc_frame


def detect_objects_sagemaker(image_bytes, text_queries=None):
    """
    Send image to Cosmos 3 Nano (SageMaker endpoint, NVIDIA NIM) for object detection.
    Returns list of detections with label, bbox [x,y,w,h], center [cx,cy], confidence.
    """
    IMG_W, IMG_H = IMAGE_WIDTH, IMAGE_HEIGHT

    img_b64 = base64.b64encode(image_bytes).decode("utf-8")
    img_data_url = f"data:image/jpeg;base64,{img_b64}"

    payload = json.dumps({
        "model": COSMOS3_MODEL_ID,
        "messages": [
            {"role": "system", "content": "You are a visual object detector. You identify each object individually and describe its color and shape. Never use generic labels like 'toys' or 'objects' — always specify the exact color and shape of each item separately."},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img_data_url}},
                {"type": "text", "text": (
                    "List every individual object in this image with a bounding box.\n"
                    "\n"
                    "Rules:\n"
                    "- Each object gets its OWN entry even if they look similar\n"
                    "- Label format: \"[color] [shape/type]\" — e.g. \"red cylinder\", \"green tennis ball\", \"blue cube\"\n"
                    "- NEVER use generic words like \"toys\", \"objects\", \"items\", \"things\"\n"
                    "- If you see 3 cylinders, list each one separately with its color\n"
                    "\n"
                    "Return ONLY a JSON array with bbox as [x_min, y_min, x_max, y_max] in 0-1000 normalized coordinates.\n"
                    "\n"
                    "Example for a scene with colored blocks:\n"
                    '[{"label": "red cylinder", "bbox": [100, 300, 200, 500]}, {"label": "blue cylinder", "bbox": [250, 320, 350, 510]}, {"label": "green tennis ball", "bbox": [400, 350, 500, 450]}]'
                )}
            ]}
        ],
        "max_tokens": 2048,
        "temperature": 0.1,
    })

    try:
        resp = sagemaker_client.invoke_endpoint(
            EndpointName=get_cosmos3_endpoint(),
            ContentType="application/json",
            Accept="application/json",
            Body=payload.encode("utf-8"),
        )
        result = json.loads(resp["Body"].read().decode("utf-8"))
    except Exception as e:
        print(f"Cosmos 3 request failed: {e}", flush=True)
        raise

    response_text = result.get("choices", [{}])[0].get("message", {}).get("content", "")
    print(f"Cosmos 3 response: {len(response_text)} chars", flush=True)

    # Parse JSON response
    text = response_text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

    import re
    detections_raw = []
    try:
        detections_raw = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r'\[.*\]', text, re.DOTALL)
        if match:
            try:
                detections_raw = json.loads(match.group())
            except json.JSONDecodeError:
                pass
        # If still empty, try to extract individual complete objects from truncated JSON
        if not detections_raw:
            obj_matches = re.findall(r'\{[^{}]*"label"\s*:\s*"[^"]+"\s*,\s*"bbox"\s*:\s*\[\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\][^{}]*\}', text)
            for obj_str in obj_matches:
                try:
                    detections_raw.append(json.loads(obj_str))
                except json.JSONDecodeError:
                    pass
            if detections_raw:
                print(f"Recovered {len(detections_raw)} objects from truncated response", flush=True)

    # Convert normalized coords to pixel coords
    detections = []
    for det in detections_raw:
        bbox_norm = det.get("bbox", [0, 0, 0, 0])
        if len(bbox_norm) != 4:
            continue
        x_min = int(bbox_norm[0] * IMG_W / 1000)
        y_min = int(bbox_norm[1] * IMG_H / 1000)
        x_max = int(bbox_norm[2] * IMG_W / 1000)
        y_max = int(bbox_norm[3] * IMG_H / 1000)
        w = x_max - x_min
        h = y_max - y_min
        center_x = (x_min + x_max) // 2
        center_y = (y_min + y_max) // 2
        detections.append({
            "label": det.get("label", "object"),
            "class": det.get("label", "object"),
            "bbox": [x_min, y_min, w, h],
            "center": [center_x, center_y],
            "confidence": 0.9,
        })

    print(f"Cosmos 3 detected {len(detections)} objects", flush=True)
    for d in detections[:5]:
        print(f"  {d['label']}: bbox={d['bbox']}, center={d['center']}", flush=True)
    return detections


def match_target(detections, target_description):
    """
    Match detected objects against the target description.
    Returns the best matching detection or None.
    """
    words = target_description.lower().split()
    colors = ['red', 'green', 'blue', 'yellow', 'orange', 'purple', 'white', 'black', 'brown', 'pink', 'gray', 'grey']
    target_color = None
    target_labels = []

    for word in words:
        if word in colors:
            target_color = word
        else:
            target_labels.append(word)

    target_shape = ' '.join(target_labels)
    print(f"Matching target: shape='{target_shape}', color='{target_color}'", flush=True)

    best_match = None
    best_confidence = 0

    for det in detections:
        class_name = det.get('class', det.get('label', 'object'))

        # Check if class matches target
        shape_match = False
        if target_shape:
            for target_word in target_labels:
                if target_word in class_name or class_name in target_word:
                    shape_match = True
                    break
        else:
            shape_match = True  # No shape filter

        if shape_match and det['confidence'] > best_confidence:
            best_confidence = det['confidence']
            best_match = det

    if best_match:
        best_match['label'] = target_description
        print(f"Matched: {best_match['class']} (conf={best_match['confidence']:.2f})", flush=True)
    else:
        print(f"No match for '{target_description}'", flush=True)

    return best_match


def suppress_overlaps(detections, iou_threshold=0.5):
    """Remove overlapping detections - keep highest confidence for each object."""
    if len(detections) <= 1:
        return detections

    # Sort by confidence descending
    detections = sorted(detections, key=lambda d: d['confidence'], reverse=True)
    keep = []

    for det in detections:
        overlaps = False
        for kept in keep:
            iou = compute_iou(det['bbox'], kept['bbox'])
            if iou > iou_threshold:
                overlaps = True
                break
        if not overlaps:
            keep.append(det)

    print(f"NMS: {len(detections)} -> {len(keep)} detections", flush=True)
    return keep


def compute_iou(bbox1, bbox2):
    """Compute Intersection over Union of two [x, y, w, h] bounding boxes."""
    x1, y1, w1, h1 = bbox1
    x2, y2, w2, h2 = bbox2

    # Convert to [x1, y1, x2, y2]
    ax1, ay1, ax2, ay2 = x1, y1, x1 + w1, y1 + h1
    bx1, by1, bx2, by2 = x2, y2, x2 + w2, y2 + h2

    # Intersection
    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)

    if ix1 >= ix2 or iy1 >= iy2:
        return 0.0

    intersection = (ix2 - ix1) * (iy2 - iy1)
    area1 = w1 * h1
    area2 = w2 * h2
    union = area1 + area2 - intersection

    return intersection / union if union > 0 else 0.0


def publish_overlay(payload):
    """Publish overlay command to IoT Core MQTT."""
    iot_client.publish(
        topic=OVERLAY_TOPIC,
        qos=1,
        payload=json.dumps(payload)
    )
    print(f"Published to {OVERLAY_TOPIC}: keys={sorted(payload)}", flush=True)


def handler(event, context):
    """Lambda handler. Triggered by IoT Rule on auto-heal/detect/target."""
    # Log the event shape only: its values carry operator prompts and model output.
    print(f"Received event: keys={sorted(event)}", flush=True)

    # Handle clear command
    if event.get('target') is None and event.get('clear', False):
        publish_overlay({'clear': True})
        return {'statusCode': 200, 'body': 'Overlay cleared'}

    # Handle drive command
    if event.get('drive'):
        iot_client.publish(
            topic='auto-heal/control/drive',
            qos=0,
            payload=json.dumps({'direction': event['drive']})
        )
        return {'statusCode': 200, 'body': f"Drive: {event['drive']}"}

    # Handle arm command
    if event.get('arm'):
        iot_client.publish(
            topic='auto-heal/control/arm',
            qos=0,
            payload=json.dumps({'action': event['arm']})
        )
        return {'statusCode': 200, 'body': f"Arm: {event['arm']}"}

    # Handle move_to command — send target to robot
    if event.get('move_to', False):
        move_payload = {
            'label': event.get('label', 'object'),
            'center': event.get('center', [320, 240]),
            'bbox': event.get('bbox', [0, 0, 0, 0]),
        }
        iot_client.publish(
            topic='auto-heal/detect/move',
            qos=1,
            payload=json.dumps(move_payload)
        )
        print(f"Published move command: label_len={len(str(move_payload.get('label', '')))}", flush=True)
        return {'statusCode': 200, 'body': f"Moving to {move_payload['label']}"}

    # Handle grasp command — re-detect object then send coordinates to robot
    if event.get('grasp', False):
        target_label = event.get('label', 'object')

        # Pull a fresh WebRTC frame (post-move) from the frame server
        image_bytes = get_webrtc_frame()
        if not image_bytes:
            # Fallback: tell robot to use center of frame
            iot_client.publish(
                topic='auto-heal/detect/grasp',
                qos=1,
                payload=json.dumps({'grasp': True, 'label': target_label})
            )
            return {'statusCode': 200, 'body': 'No frame - using center'}

        # Try to detect the object with broader queries
        queries = [target_label, f"a {target_label}", "an object", "a thing"]
        try:
            detections = detect_objects_sagemaker(image_bytes, text_queries=queries)
        except:
            detections = []

        # Find best match or use closest to center
        grasp_payload = {'grasp': True, 'label': target_label}

        if detections:
            # Use the highest confidence detection
            best = detections[0]
            grasp_payload['center'] = best['center']
            grasp_payload['bbox'] = best['bbox']
            print(f"Grasp: found {best['label']} at {best['center']}", flush=True)
        else:
            # No detection - robot will use center of frame
            print(f"Grasp: object not found, robot will use frame center", flush=True)

        iot_client.publish(
            topic='auto-heal/detect/grasp',
            qos=1,
            payload=json.dumps(grasp_payload)
        )
        return {'statusCode': 200, 'body': f"Grasp sent: {target_label}"}

    print("Detecting all objects in frame", flush=True)

    # Default queries for open-vocabulary detection
    default_queries = [
        "a cup", "a bottle", "a ball", "an apple", "a banana", "a book",
        "a pen", "a pencil", "a phone", "a charger", "a remote control",
        "a toy", "a block", "a can", "a box", "a bowl", "a mug",
        "a scissors", "a key", "a coin"
    ]

    # Pull a fresh WebRTC frame from the frame server
    image_bytes = get_webrtc_frame()
    if not image_bytes:
        print("Failed to get WebRTC frame from frame server", flush=True)
        publish_overlay({'not_found': True, 'label': 'No frame'})
        return {'statusCode': 500, 'body': 'Failed to get WebRTC frame'}

    print(f"Got WebRTC frame: {len(image_bytes)} bytes", flush=True)

    # Detect all objects using SageMaker endpoint
    try:
        detections = detect_objects_sagemaker(image_bytes, text_queries=default_queries)
    except Exception as e:
        print(f"SageMaker error: {e}", flush=True)
        return {'statusCode': 500, 'body': f'Detection error: {str(e)}'}

    if not detections:
        publish_overlay({'not_found': True, 'label': 'No objects detected'})
        return {'statusCode': 200, 'body': 'No objects detected'}

    # Remove overlapping detections (Non-Maximum Suppression)
    detections = suppress_overlaps(detections)

    # Publish ALL detections as overlay
    overlay_msg = {
        'objects': [
            {
                'label': det.get('class', det.get('label', 'object')),
                'bbox': det['bbox'],
                'center': det['center'],
                'confidence': round(det['confidence'], 2),
            }
            for det in detections
        ]
    }
    publish_overlay(overlay_msg)
    return {
        'statusCode': 200,
        'body': f'Detected {len(detections)} objects',
        'detections': overlay_msg['objects']
    }
