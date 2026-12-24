#!/bin/bash
# =============================================================================
# Build and Push: NVIDIA NIM Cosmos3-Reasoner → SageMaker-compatible ECR image
#
# Uses Finch (https://github.com/runfinch/finch) as the container runtime.
# Finch is a drop-in Docker replacement that doesn't require Docker Desktop.
#
# Prerequisites:
#   1. Finch installed: brew install --cask finch && finch vm init
#   2. AWS CLI configured with permissions to create/push to ECR
#   3. NGC API key (for pulling from nvcr.io):
#        export NGC_API_KEY=nvapi-YOUR_KEY
#      Or stored in Secrets Manager:
#        aws secretsmanager get-secret-value --secret-id auto-heal/ngc-api-key \
#          --query SecretString --output text --region us-east-2
#   4. Sufficient disk space (~30GB for NIM image + build layers)
#
# Usage:
#   ./build-and-push.sh                    # Uses defaults (us-east-2)
#   ./build-and-push.sh us-west-2          # Override region
#   NGC_API_KEY=nvapi-xxx ./build-and-push.sh
# =============================================================================
set -euo pipefail

# Container CLI: Finch or Docker (override with CONTAINER_CLI=docker|finch).
CLI="${CONTAINER_CLI:-}"
if [ -z "$CLI" ]; then
    if command -v finch >/dev/null 2>&1; then CLI=finch
    elif command -v docker >/dev/null 2>&1; then CLI=docker
    else echo "ERROR: neither finch nor docker found (install one, or set CONTAINER_CLI)." >&2; exit 1
    fi
fi

REGION="${1:-us-east-2}"
REPO_NAME="auto-heal/cosmos3-nim-sagemaker"
NIM_IMAGE="nvcr.io/nim/nvidia/cosmos3-reasoner:1.7.0"
# Shim revision on top of the NIM release: -shim2 reads the NGC key from Secrets Manager
# at container start. Keep in sync with IaC/lib/cosmos3-sagemaker-stack.ts and deploy.sh.
TAG="1.7.0-shim2"

ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
ECR_URI="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com/${REPO_NAME}"

echo "============================================="
echo "  Cosmos3 NIM → SageMaker Container Build"
echo "============================================="
echo "  Region:    ${REGION}"
echo "  Account:   ${ACCOUNT_ID}"
echo "  ECR Repo:  ${ECR_URI}"
echo "  NIM Image: ${NIM_IMAGE}"
echo "  Tag:       ${TAG}"
echo "============================================="
echo ""

# --- Step 1: Get NGC API key ---
if [ -z "${NGC_API_KEY:-}" ]; then
    echo "[1/6] Fetching NGC API key from Secrets Manager..."
    NGC_API_KEY=$(aws secretsmanager get-secret-value \
        --secret-id auto-heal/ngc-api-key \
        --query SecretString --output text \
        --region "${REGION}")
    if [ -z "${NGC_API_KEY}" ]; then
        echo "ERROR: Could not retrieve NGC API key from Secrets Manager."
        echo "Either set NGC_API_KEY env var or create the secret:"
        echo "  aws secretsmanager create-secret --name auto-heal/ngc-api-key \\"
        echo "    --secret-string 'nvapi-YOUR_KEY' --region ${REGION}"
        exit 1
    fi
    echo "  Retrieved NGC API key from Secrets Manager."
else
    echo "[1/6] Using NGC_API_KEY from environment."
fi

# --- Step 2: Login to NVIDIA NGC registry ---
echo "[2/6] Logging into nvcr.io..."
echo "${NGC_API_KEY}" | "$CLI" login nvcr.io --username '$oauthtoken' --password-stdin

# --- Step 3: Create ECR repository (if it doesn't exist) ---
echo "[3/6] Ensuring ECR repository exists..."
aws ecr describe-repositories --repository-names "${REPO_NAME}" --region "${REGION}" > /dev/null 2>&1 || \
    aws ecr create-repository --repository-name "${REPO_NAME}" --region "${REGION}" --image-scanning-configuration scanOnPush=true

# --- Step 4: Login to ECR ---
echo "[4/6] Logging into ECR..."
aws ecr get-login-password --region "${REGION}" | \
    "$CLI" login --username AWS --password-stdin "${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com"

# --- Step 5: Build the shimmed image ---
echo "[5/6] Building SageMaker-compatible NIM image (linux/amd64)..."
echo "  (This pulls ~25GB NIM base image on first run)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"$CLI" build \
    --platform linux/amd64 \
    --build-arg NIM_IMAGE="${NIM_IMAGE}" \
    -t "${ECR_URI}:${TAG}" \
    -t "${ECR_URI}:latest" \
    "${SCRIPT_DIR}"

# --- Step 6: Push to ECR ---
echo "[6/6] Pushing to ECR..."
"$CLI" push "${ECR_URI}:${TAG}"
"$CLI" push "${ECR_URI}:latest"

echo ""
echo "============================================="
echo "  SUCCESS (Account: ${ACCOUNT_ID})"
echo "============================================="
echo "  Image pushed to: ${ECR_URI}:${TAG}"
echo ""

# --- Push to additional accounts (if specified) ---
# Pass extra account IDs as additional arguments: ./build-and-push.sh us-east-2 111222333444 555666777888
shift 2>/dev/null || true  # Remove the region arg, remaining args are extra account IDs
for EXTRA_ACCOUNT in "$@"; do
    echo ""
    echo "  Pushing to additional account: ${EXTRA_ACCOUNT}..."
    EXTRA_ECR="${EXTRA_ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com/${REPO_NAME}"

    # Create repo in extra account (assumes you have cross-account creds or the repo exists)
    aws ecr get-login-password --region "${REGION}" | \
        "$CLI" login --username AWS --password-stdin "${EXTRA_ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com" 2>/dev/null || \
        echo "    WARNING: Could not login to ${EXTRA_ACCOUNT} ECR. Ensure credentials allow cross-account push or repo has a resource policy."

    "$CLI" tag "${ECR_URI}:${TAG}" "${EXTRA_ECR}:${TAG}"
    "$CLI" tag "${ECR_URI}:latest" "${EXTRA_ECR}:latest"
    "$CLI" push "${EXTRA_ECR}:${TAG}" && echo "    Pushed: ${EXTRA_ECR}:${TAG}" || echo "    FAILED to push to ${EXTRA_ACCOUNT}"
    "$CLI" push "${EXTRA_ECR}:latest" 2>/dev/null || true
done

echo ""
echo "============================================="
echo "  DONE"
echo "============================================="
echo "  Primary image: ${ECR_URI}:${TAG}"
echo ""
echo "  Deploy via CDK:"
echo "    npx cdk deploy -c stack=cosmos3-sagemaker -c region=${REGION}"
echo "============================================="
