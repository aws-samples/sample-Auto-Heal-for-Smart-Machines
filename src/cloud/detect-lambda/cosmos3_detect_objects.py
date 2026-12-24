"""
Cosmos 3 Nano — KVS Frame Object Detection with Bounding Boxes

DEPRECATED: standalone developer/debug CLI that talks to the OLD EC2 vLLM server
(port 8000). Cosmos 3 inference has moved to the SageMaker endpoint
`cosmos3-nano-realtime`; the runtime detection path is the detect Lambda / agent,
not this script. Kept only as a local probe against a vLLM host if one is run
manually. Not part of the deployed solution.

Pulls a frame from the KVS stream, sends it to the Cosmos 3 Nano Reasoner
(vLLM on EC2), asks it to detect all objects and return bounding box coordinates,
then draws the boxes on the image.

Usage:
    python3 cosmos3_detect_objects.py --host <vllm-host-with-tls>
    python3 cosmos3_detect_objects.py --host <vllm-host-with-tls> --image /path/to/local/image.jpg
    python3 cosmos3_detect_objects.py --host 127.0.0.1 --port 8000 --insecure-loopback   # SSM port-forward

Prerequisites:
    - Cosmos 3 Nano vLLM server running on EC2 (port 8000)
    - KVS stream 'auto-heal-rover-camera' active in us-east-2
    - pip install boto3 Pillow requests
"""

import argparse
import base64
import json
import io
import re
import datetime
from pathlib import Path

import boto3
import requests
from PIL import Image, ImageDraw, ImageFont

# --- Config ---
KVS_STREAM_NAME = "auto-heal-rover-camera"
KVS_REGION = "us-east-2"
IMAGE_WIDTH = 640
IMAGE_HEIGHT = 480
COSMOS3_PORT = 8000


def get_kvs_frame() -> bytes:
    """Pull latest JPEG frame from KVS stream."""
    kvs = boto3.client("kinesisvideo", region_name=KVS_REGION)
    endpoint_resp = kvs.get_data_endpoint(StreamName=KVS_STREAM_NAME, APIName="GET_IMAGES")
    
    kvs_archived = boto3.client(
        "kinesis-video-archived-media",
        endpoint_url=endpoint_resp["DataEndpoint"],
        region_name=KVS_REGION,
    )
    
    now = datetime.datetime.now(datetime.timezone.utc)
    response = kvs_archived.get_images(
        StreamName=KVS_STREAM_NAME,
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
    if not images or not images[0].get("ImageContent"):
        raise RuntimeError("No frame available from KVS stream. Is the robot streaming?")
    
    return base64.b64decode(images[0]["ImageContent"])


LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}


def endpoint_url(host: str, port: int, insecure_loopback: bool = False) -> str:
    """HTTPS by default. Plain HTTP only to loopback, where an SSM port-forward
    carries the traffic over an encrypted session to the vLLM host."""
    if insecure_loopback:
        if host not in LOOPBACK_HOSTS:
            raise ValueError("--insecure-loopback is only allowed with --host 127.0.0.1 (an SSM port-forward)")
        scheme = "http"
    else:
        scheme = "https"
    return f"{scheme}://{host}:{port}/v1/chat/completions"


def detect_objects_cosmos3(host: str, port: int, image_bytes: bytes, insecure_loopback: bool = False) -> str:
    """Send image to Cosmos 3 Nano vLLM server and ask for object detection."""
    url = endpoint_url(host, port, insecure_loopback)
    
    img_b64 = base64.b64encode(image_bytes).decode("utf-8")
    img_data_url = f"data:image/jpeg;base64,{img_b64}"
    
    payload = {
        "model": "nvidia/Cosmos3-Nano",
        "messages": [
            {
                "role": "system",
                "content": "You are a precise visual object detector. When asked to detect objects, return bounding box coordinates on a normalized 0-1000 scale where (0,0) is top-left and (1000,1000) is bottom-right of the image."
            },
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": img_data_url}},
                    {
                        "type": "text",
                        "text": (
                            "Detect ALL objects visible in this image. For each object, provide:\n"
                            "- label: what the object is (be specific)\n"
                            "- bbox: [x_min, y_min, x_max, y_max] using normalized coordinates from 0 to 1000\n"
                            "  where (0,0) = top-left corner and (1000,1000) = bottom-right corner\n"
                            "\n"
                            "Return ONLY a JSON array. Example:\n"
                            '[{"label": "red cup", "bbox": [150, 400, 280, 620]}, {"label": "book", "bbox": [450, 300, 780, 700]}]\n'
                            "\n"
                            "Detect everything: cups, bottles, balls, toys, books, pens, boxes, "
                            "robot arms, wheels, blocks, and any other objects visible."
                        )
                    }
                ]
            }
        ],
        "max_tokens": 1024,
        "temperature": 0.1,
        "top_p": 0.9,
    }
    
    print(f"Invoking Cosmos 3 Nano at {url}...")
    response = requests.post(url, json=payload, timeout=120)
    response.raise_for_status()
    
    result = response.json()
    
    if "choices" in result:
        return result["choices"][0]["message"]["content"]
    else:
        return json.dumps(result)


def parse_detections(response_text: str) -> list:
    """Parse the model's JSON response into a list of detections."""
    text = response_text.strip()
    
    # Strip markdown code blocks if present
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    
    try:
        detections = json.loads(text)
        if isinstance(detections, list):
            return detections
    except json.JSONDecodeError:
        pass
    
    # Try to find array within the text
    match = re.search(r'\[.*\]', text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass
    
    print(f"WARNING: Could not parse response as JSON:\n{text[:500]}")
    return []


def draw_bounding_boxes(image_bytes: bytes, detections: list) -> Image.Image:
    """Draw bounding boxes and labels on the image.
    Coordinates are normalized 0-1000 scale, scaled to actual image dimensions."""
    img = Image.open(io.BytesIO(image_bytes))
    draw = ImageDraw.Draw(img)
    w, h = img.size
    
    colors = [
        "#FF4444", "#44FF44", "#4444FF", "#FFFF44", "#FF44FF", "#44FFFF",
        "#FF8800", "#8800FF", "#00FF88", "#FF0088", "#0088FF", "#88FF00",
    ]
    
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
    except (OSError, IOError):
        try:
            font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 14)
        except (OSError, IOError):
            font = ImageFont.load_default()
    
    for i, det in enumerate(detections):
        label = det.get("label", "object")
        bbox = det.get("bbox", [0, 0, 0, 0])
        
        if len(bbox) != 4:
            continue
        
        x_min, y_min, x_max, y_max = bbox
        
        # Scale from 0-1000 normalized to actual pixel coordinates
        # Only scale if values suggest normalized coords (max > image dimension = pixel coords)
        if max(x_min, x_max) <= 1000 and max(y_min, y_max) <= 1000:
            x_min = int(x_min * w / 1000)
            y_min = int(y_min * h / 1000)
            x_max = int(x_max * w / 1000)
            y_max = int(y_max * h / 1000)
        
        color = colors[i % len(colors)]
        
        # Draw box
        draw.rectangle([x_min, y_min, x_max, y_max], outline=color, width=3)
        
        # Draw label background
        label_y = max(0, y_min - 20)
        text_bbox = draw.textbbox((x_min, label_y), label, font=font)
        draw.rectangle([text_bbox[0] - 2, text_bbox[1] - 2, text_bbox[2] + 2, text_bbox[3] + 2], fill=color)
        draw.text((x_min, label_y), label, fill="white", font=font)
    
    return img


def main():
    parser = argparse.ArgumentParser(description="Cosmos 3 Nano object detection from KVS frame")
    parser.add_argument("--host", required=True,
                        help="Private address of the Cosmos 3 vLLM host (reach it over the VPC or an SSM tunnel)")
    parser.add_argument("--port", type=int, default=COSMOS3_PORT, help="Cosmos 3 vLLM server port")
    parser.add_argument("--output", default="cosmos3_detections.jpg", help="Output image path")
    parser.add_argument("--image", default=None, help="Use local image instead of KVS frame")
    parser.add_argument("--insecure-loopback", action="store_true",
                        help="Plain HTTP to 127.0.0.1 through an SSM port-forward (vLLM without TLS)")
    args = parser.parse_args()
    
    # Step 1: Get frame
    if args.image:
        print(f"Loading image from: {args.image}")
        image_bytes = Path(args.image).read_bytes()
    else:
        print("Pulling frame from KVS stream...")
        image_bytes = get_kvs_frame()
        Path("kvs_frame.jpg").write_bytes(image_bytes)
        print(f"  Saved raw frame: kvs_frame.jpg ({len(image_bytes)} bytes)")
    
    # Step 2: Detect objects
    response_text = detect_objects_cosmos3(args.host, args.port, image_bytes, args.insecure_loopback)
    print(f"\nModel response:\n{response_text}\n")
    
    # Step 3: Parse detections
    detections = parse_detections(response_text)
    print(f"Parsed {len(detections)} detections:")
    for det in detections:
        print(f"  - {det.get('label', '?')}: {det.get('bbox', [])}")
    
    # Step 4: Draw bounding boxes
    result_img = draw_bounding_boxes(image_bytes, detections)
    result_img.save(args.output, quality=90)
    print(f"\nSaved annotated image: {args.output}")
    print(f"Detected {len(detections)} objects")


if __name__ == "__main__":
    main()
