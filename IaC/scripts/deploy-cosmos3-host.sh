#!/bin/bash
# =============================================================================
# Stage the Cosmos 3 CPU-host artifacts to the shared S3 bucket.
#
# The downsized Cosmos 3 host's userdata (IaC/lib/userdata/cosmos3-userdata.sh)
# pulls these on boot so a FRESH instance comes up self-sufficient (WebRTC frame
# server + MoveIt) with no manual migration. Run this ONCE before deploying the
# Cosmos3Stack instance-type change, and again whenever the frame server or
# MoveIt plan service source changes.
#
# Usage: ./deploy-cosmos3-host.sh [REGION] [ACCOUNT_ID]
# =============================================================================
set -euo pipefail

REGION="${1:-us-east-2}"
# Account defaults to the one your current AWS credentials belong to.
ACCOUNT_ID="${2:-$(aws sts get-caller-identity --query Account --output text)}"
case "$ACCOUNT_ID" in
  [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;;
  *) echo "ERROR: could not determine the AWS account id (got '$ACCOUNT_ID'); pass it as the 2nd argument." >&2; exit 1 ;;
esac
BUCKET="auto-heal-shared-${ACCOUNT_ID}-${REGION}"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

echo "=== Staging Cosmos 3 host artifacts to s3://${BUCKET}/deploy ==="

# 1. WebRTC frame server (GStreamer webrtcbin — the one webrtc-viewer.service runs) + its deps
aws s3 cp "${REPO_ROOT}/src/cloud/webrtc/gst_webrtc_viewer.py" \
  "s3://${BUCKET}/deploy/webrtc/gst_webrtc_viewer.py" --region "$REGION"
aws s3 cp "${REPO_ROOT}/src/cloud/webrtc/requirements.txt" \
  "s3://${BUCKET}/deploy/webrtc/requirements.txt" --region "$REGION"

# 2. MoveIt plan service + the prebuilt MoveIt config package
aws s3 cp "${REPO_ROOT}/src/cloud/moveit/moveit_plan_service.py" \
  "s3://${BUCKET}/deploy/moveit/moveit_plan_service.py" --region "$REGION"
if [ -d "${REPO_ROOT}/resources/test_moveit_config" ]; then
  aws s3 cp "${REPO_ROOT}/resources/test_moveit_config" \
    "s3://${BUCKET}/deploy/moveit/test_moveit_config" --recursive --region "$REGION"
else
  echo "WARN: resources/test_moveit_config not found — the host will build the"
  echo "      MoveIt config from rosmaster/ only. Stage it if MTC/pick_ik is needed."
fi

# 3. The M3Pro URDF package is expected at s3://${BUCKET}/rosmaster/M3Pro
if ! aws s3 ls "s3://${BUCKET}/rosmaster/M3Pro/" --region "$REGION" >/dev/null 2>&1; then
  echo "WARN: s3://${BUCKET}/rosmaster/M3Pro not found. The MoveIt workspace needs it."
  if [ -d "${REPO_ROOT}/resources/M3Pro" ]; then
    echo "      Staging it from resources/M3Pro ..."
    aws s3 cp "${REPO_ROOT}/resources/M3Pro" "s3://${BUCKET}/rosmaster/M3Pro" \
      --recursive --region "$REGION"
  fi
fi

echo "=== Done. The Cosmos 3 host userdata will pull these on next boot. ==="
