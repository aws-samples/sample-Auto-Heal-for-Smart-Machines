#!/usr/bin/env python3
"""
Deploy SageMaker JumpStart Object Detection Endpoint.

Deploys PyTorch Faster R-CNN ResNet50 FPN trained on COCO (80 classes).
Returns precise bounding boxes for detected objects.

Usage:
    python3 deploy_od_endpoint.py [--region us-east-2] [--instance-type ml.m5.large]
"""
import argparse
import boto3
import sagemaker
from sagemaker.jumpstart.model import JumpStartModel

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--region', default='us-east-2')
    parser.add_argument('--instance-type', default='ml.m5.large')
    parser.add_argument('--endpoint-name', default='auto-heal-object-detection')
    parser.add_argument('--model-id', default='pytorch-od1-fasterrcnn-resnet50-fpn')
    args = parser.parse_args()

    print(f"Deploying JumpStart model: {args.model_id}")
    print(f"Region: {args.region}")
    print(f"Instance type: {args.instance_type}")
    print(f"Endpoint name: {args.endpoint_name}")

    # Initialize SageMaker session
    boto_session = boto3.Session(region_name=args.region)
    sm_session = sagemaker.Session(boto_session=boto_session)
    role = sagemaker.get_execution_role(sagemaker_session=sm_session)

    print(f"Using role: {role}")

    # Deploy JumpStart model
    model = JumpStartModel(
        model_id=args.model_id,
        role=role,
        sagemaker_session=sm_session,
    )

    predictor = model.deploy(
        initial_instance_count=1,
        instance_type=args.instance_type,
        endpoint_name=args.endpoint_name,
    )

    print(f"\n✅ Endpoint deployed: {predictor.endpoint_name}")
    print(f"\nTo test:")
    print(f"  python3 test_od_endpoint.py --image test.jpg")
    print(f"\nTo delete:")
    print(f"  aws sagemaker delete-endpoint --endpoint-name {args.endpoint_name} --region {args.region}")
    print(f"  aws sagemaker delete-endpoint-config --endpoint-config-name {args.endpoint_name} --region {args.region}")


if __name__ == '__main__':
    main()
