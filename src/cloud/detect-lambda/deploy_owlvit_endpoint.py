#!/usr/bin/env python3
"""
Deploy OWL-ViT (Open-World Localization Vision Transformer) on SageMaker.

OWL-ViT is an open-vocabulary object detection model that can detect ANY object
by text description — no fixed class list. You provide an image + text queries
like ["cup", "pencil", "charger"] and it returns precise bounding boxes.

Usage:
    python3 deploy_owlvit_endpoint.py --region us-east-2
"""
import argparse
import boto3
import json
import time
import tarfile
import io
import os


def create_inference_code():
    """Create custom inference script for OWL-ViT."""
    code = '''
import torch
from transformers import OwlViTProcessor, OwlViTForObjectDetection
from PIL import Image
import io
import json
import base64

# Global model/processor (loaded once)
model = None
processor = None

def model_fn(model_dir):
    """Load OWL-ViT model."""
    global model, processor
    processor = OwlViTProcessor.from_pretrained("google/owlvit-base-patch32")
    model = OwlViTForObjectDetection.from_pretrained("google/owlvit-base-patch32")
    model.eval()
    return model

def input_fn(request_body, content_type):
    """Parse input: JSON with base64 image + text queries."""
    if content_type == "application/json":
        data = json.loads(request_body)
        image_bytes = base64.b64decode(data["image"])
        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        queries = data.get("queries", ["object"])
        threshold = data.get("threshold", 0.1)
        return {"image": image, "queries": queries, "threshold": threshold}
    elif content_type in ("application/x-image", "image/jpeg", "image/png"):
        image = Image.open(io.BytesIO(request_body)).convert("RGB")
        return {"image": image, "queries": ["object"], "threshold": 0.1}
    else:
        raise ValueError(f"Unsupported content type: {content_type}")

def predict_fn(data, model):
    """Run OWL-ViT inference."""
    global processor
    image = data["image"]
    queries = data["queries"]
    threshold = data["threshold"]
    
    # Process inputs
    texts = [queries]  # OWL-ViT expects list of list
    inputs = processor(text=texts, images=image, return_tensors="pt")
    
    # Inference
    with torch.no_grad():
        outputs = model(**inputs)
    
    # Post-process
    target_sizes = torch.Tensor([image.size[::-1]])  # (height, width)
    results = processor.post_process_object_detection(
        outputs=outputs, target_sizes=target_sizes, threshold=threshold
    )
    
    # Format results
    detections = []
    result = results[0]
    boxes = result["boxes"].tolist()
    scores = result["scores"].tolist()
    labels = result["labels"].tolist()
    
    for box, score, label_idx in zip(boxes, scores, labels):
        x1, y1, x2, y2 = [int(b) for b in box]
        detections.append({
            "label": queries[label_idx],
            "confidence": round(float(score), 3),
            "bbox": [x1, y1, x2 - x1, y2 - y1],
            "center": [(x1 + x2) // 2, (y1 + y2) // 2],
        })
    
    # Sort by confidence
    detections.sort(key=lambda d: d["confidence"], reverse=True)
    return detections

def output_fn(prediction, accept):
    """Return JSON response."""
    return json.dumps({"detections": prediction}), "application/json"
'''
    return code


def create_requirements():
    """Requirements for the inference container."""
    return "transformers==4.37.0\ntorch==2.1.0\nPillow==12.3.0\n"


ROLE_NAME = 'auto-heal-sagemaker-execution'
ROLE_POLICY_NAME = 'auto-heal-owlvit-endpoint'
DLC_ACCOUNT = '763104351884'
DLC_REPOSITORY = 'huggingface-pytorch-inference'


def execution_policy(region, account_id, endpoint_name, bucket, model_key):
    """Least-privilege policy for the endpoint execution role: pull the DLC image, read the
    one model artifact, and write this endpoint's logs and metrics."""
    log_group = f'arn:aws:logs:{region}:{account_id}:log-group:/aws/sagemaker/Endpoints/{endpoint_name}'
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "PullModelImage", "Effect": "Allow",
             "Action": ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
             "Resource": f'arn:aws:ecr:{region}:{DLC_ACCOUNT}:repository/{DLC_REPOSITORY}'},
            {"Sid": "EcrAuth", "Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
            {"Sid": "EndpointLogs", "Effect": "Allow",
             "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"],
             "Resource": [log_group, f'{log_group}:*']},
            {"Sid": "EndpointMetrics", "Effect": "Allow", "Action": "cloudwatch:PutMetricData", "Resource": "*",
             "Condition": {"StringLike": {"cloudwatch:namespace": "/aws/sagemaker/*"}}},
            {"Sid": "ReadModelArtifact", "Effect": "Allow", "Action": "s3:GetObject",
             "Resource": f'arn:aws:s3:::{bucket}/{model_key}'},
        ],
    }


def ensure_execution_role(iam, policy):
    """Create the endpoint execution role if needed and (re)apply the least-privilege policy."""
    try:
        role_arn = iam.get_role(RoleName=ROLE_NAME)['Role']['Arn']
    except iam.exceptions.NoSuchEntityException:
        print("Creating SageMaker execution role...")
        trust_policy = {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Principal": {"Service": "sagemaker.amazonaws.com"}, "Action": "sts:AssumeRole"}]
        }
        role_arn = iam.create_role(RoleName=ROLE_NAME, AssumeRolePolicyDocument=json.dumps(trust_policy))['Role']['Arn']
    iam.put_role_policy(RoleName=ROLE_NAME, PolicyName=ROLE_POLICY_NAME, PolicyDocument=json.dumps(policy))
    attached = iam.list_attached_role_policies(RoleName=ROLE_NAME)['AttachedPolicies']
    if any(p['PolicyName'] == 'AmazonSageMakerFullAccess' for p in attached):
        print(f"WARNING: {ROLE_NAME} still has AmazonSageMakerFullAccess attached from an earlier run. "
              f"It is not needed; remove it with:\n  aws iam detach-role-policy --role-name {ROLE_NAME} "
              "--policy-arn arn:aws:iam::aws:policy/AmazonSageMakerFullAccess")
    time.sleep(15)  # IAM changes are eventually consistent
    return role_arn


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--region', default='us-east-2')
    parser.add_argument('--instance-type', default='ml.m5.xlarge')
    parser.add_argument('--endpoint-name', default='auto-heal-object-detection')
    args = parser.parse_args()

    sm = boto3.client('sagemaker', region_name=args.region)
    s3 = boto3.client('s3', region_name=args.region)
    iam = boto3.client('iam')

    endpoint_name = args.endpoint_name
    model_name = f'{endpoint_name}-model'
    config_name = f'{endpoint_name}-config'

    # Check if endpoint exists
    try:
        resp = sm.describe_endpoint(EndpointName=endpoint_name)
        print(f"Endpoint already exists: {resp['EndpointStatus']}")
        if resp['EndpointStatus'] == 'InService':
            print("Ready to use!")
            return
    except sm.exceptions.ClientError:
        pass

    # Model artifact location (inference code + requirements)
    account_id = boto3.client('sts').get_caller_identity()['Account']
    bucket = f'auto-heal-shared-{account_id}-{args.region}'
    model_key = 'sagemaker/owlvit-inference-code.tar.gz'

    role_arn = ensure_execution_role(
        iam, execution_policy(args.region, account_id, endpoint_name, bucket, model_key))
    print(f"Using role: {role_arn}")

    print("Creating inference code package...")
    tar_buffer = io.BytesIO()
    with tarfile.open(fileobj=tar_buffer, mode='w:gz') as tar:
        # inference.py
        code = create_inference_code()
        info = tarfile.TarInfo(name='code/inference.py')
        info.size = len(code.encode())
        tar.addfile(info, io.BytesIO(code.encode()))

        # requirements.txt
        reqs = create_requirements()
        info = tarfile.TarInfo(name='code/requirements.txt')
        info.size = len(reqs.encode())
        tar.addfile(info, io.BytesIO(reqs.encode()))

    tar_buffer.seek(0)
    s3.put_object(Bucket=bucket, Key=model_key, Body=tar_buffer.read())
    print(f"Uploaded to s3://{bucket}/{model_key}")

    # HuggingFace DLC image for PyTorch inference
    # https://github.com/aws/deep-learning-containers/blob/master/available_images.md
    hf_image = f"{DLC_ACCOUNT}.dkr.ecr.{args.region}.amazonaws.com/{DLC_REPOSITORY}:2.1.0-transformers4.37.0-cpu-py310-ubuntu22.04"

    # Delete old model/config if exists
    for name in [model_name]:
        try:
            sm.delete_model(ModelName=name)
        except: pass
    for name in [config_name]:
        try:
            sm.delete_endpoint_config(EndpointConfigName=name)
        except: pass

    print(f"Creating model with HuggingFace DLC...")
    sm.create_model(
        ModelName=model_name,
        PrimaryContainer={
            'Image': hf_image,
            'ModelDataUrl': f's3://{bucket}/{model_key}',
            'Environment': {
                'HF_MODEL_ID': 'google/owlvit-base-patch32',
                'HF_TASK': 'zero-shot-object-detection',
                'SAGEMAKER_PROGRAM': 'inference.py',
                'SAGEMAKER_SUBMIT_DIRECTORY': '/opt/ml/model/code',
                'SAGEMAKER_CONTAINER_LOG_LEVEL': '20',
                'SAGEMAKER_MODEL_SERVER_TIMEOUT': '300',
            }
        },
        ExecutionRoleArn=role_arn,
    )
    print("Model created")

    print("Creating endpoint config...")
    sm.create_endpoint_config(
        EndpointConfigName=config_name,
        ProductionVariants=[{
            'VariantName': 'AllTraffic',
            'ModelName': model_name,
            'InitialInstanceCount': 1,
            'InstanceType': args.instance_type,
        }]
    )

    print(f"Creating endpoint: {endpoint_name}")
    sm.create_endpoint(
        EndpointName=endpoint_name,
        EndpointConfigName=config_name,
    )

    print("Waiting for InService (~7-10 min for model download)...")
    waiter = sm.get_waiter('endpoint_in_service')
    try:
        waiter.wait(EndpointName=endpoint_name, WaiterConfig={'Delay': 30, 'MaxAttempts': 40})
        print(f"\n✅ Endpoint deployed: {endpoint_name}")
        print(f"\nOWL-ViT can detect ANY object by text description!")
        print(f"Example queries: ['cup', 'pencil', 'charger cable', 'red ball', 'robot arm']")
    except Exception as e:
        resp = sm.describe_endpoint(EndpointName=endpoint_name)
        print(f"Status: {resp['EndpointStatus']}")
        if 'FailureReason' in resp:
            print(f"Failure: {resp['FailureReason']}")


if __name__ == '__main__':
    main()
