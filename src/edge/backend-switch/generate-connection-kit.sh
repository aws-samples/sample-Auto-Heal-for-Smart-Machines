#!/bin/bash
# auto-heal — generate a Greengrass Lite connection kit for a backend region.
#
# The CDK GreengrassStack creates the Thing, token-exchange role alias, and IoT
# policies for a region, but NOT the device certificate (certs cannot be created
# in CloudFormation and delivered to a device). This script fills that gap: it
# creates a device cert+key, attaches the two Greengrass IoT policies and the
# Thing to it, resolves the region's IoT data + credentials endpoints, and
# assembles a connection-kit zip in the exact layout provision-backend.sh expects
# (config.yaml + device.pem.crt + private.pem.key + AmazonRootCA1.pem).
#
# Idempotency: if the Thing already has a certificate principal, the script
# refuses rather than minting a second identity — pass --force to add another.
#
# ACCOUNT + REGION: a Greengrass identity is scoped to ONE account + ONE region.
# The region is an argument; the ACCOUNT is whichever your current credentials
# point to. Pass the expected account id so the script VERIFIES it (via
# sts get-caller-identity) and refuses if your creds are for a different account
# — this prevents accidentally registering the robot identity in the wrong
# account. Register once per (account, region) backend you want the robot to
# reach: switch accounts by changing credentials, then run this again.
#
# Usage:
#   ./generate-connection-kit.sh <region> [--account <id>] [--thing-name <name>] [--out <dir>] [--force]
#
# Examples:
#   # Frankfurt in the current-credentials account:
#   ./generate-connection-kit.sh eu-central-1 --out ./kits
#   # A DIFFERENT account (verified) — set creds for that account first:
#   export AWS_PROFILE=<profile-for-111122223333>      # credentials for that account
#   ./generate-connection-kit.sh eu-central-1 --account 111122223333 --out ./kits
#   # -> ./kits/<thing>-<account>-eu-central-1.zip
#
# Then on the robot (provision-backend.sh is account-agnostic — the kit's
# config.yaml + certs already encode the account+region):
#   sudo provision-backend.sh <name> <kit>.zip <region>
#   sudo switch-backend.sh <name>
#
# Requires: awscli, jq, zip, and credentials for the target account.

set -euo pipefail

THING_NAME=""   # --thing-name, else SSM /auto-heal/robot/thing-name (written by GreengrassStack)
ROLE_ALIAS="GreengrassV2TokenExchangeCoreDeviceRoleAlias"
THING_POLICY="GreengrassV2IoTThingPolicy"
TES_POLICY="GreengrassV2TokenExchangeCoreDeviceRoleAliasPolicy"

usage() {
  echo "Usage: $0 <region> [--account <id>] [--thing-name <name>] [--out <dir>] [--force]" >&2
  exit 1
}

[ $# -ge 1 ] || usage
REGION="$1"; shift
OUT_DIR="./kits"
FORCE=""
EXPECT_ACCOUNT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --account) EXPECT_ACCOUNT="$2"; shift 2 ;;
    --out)     OUT_DIR="$2"; shift 2 ;;
    --force)   FORCE="--force"; shift ;;
    --thing-name) THING_NAME="$2"; shift 2 ;;
    *) echo "Unknown argument: $1" >&2; usage ;;
  esac
done

command -v jq >/dev/null || { echo "jq is required" >&2; exit 1; }

# --- Resolve + (optionally) verify the account the current credentials target ---
ACCOUNT=$(aws sts get-caller-identity --query Account --output text 2>/dev/null || true)
if [ -z "$ACCOUNT" ]; then
  echo "ERROR: could not resolve the AWS account (no valid credentials?)." >&2
  exit 1
fi
if [ -n "$EXPECT_ACCOUNT" ] && [ "$EXPECT_ACCOUNT" != "$ACCOUNT" ]; then
  echo "ERROR: credentials are for account $ACCOUNT but --account $EXPECT_ACCOUNT was requested." >&2
  echo "Set credentials for $EXPECT_ACCOUNT (a different --profile / AWS_PROFILE) and retry." >&2
  exit 1
fi

if [ -z "$THING_NAME" ]; then
  THING_NAME="$(aws ssm get-parameter --region "$REGION" --name /auto-heal/robot/thing-name --query Parameter.Value --output text 2>/dev/null || true)"
  [ -n "$THING_NAME" ] && [ "$THING_NAME" != "None" ] || { echo "ERROR: pass --thing-name <name> (or deploy GreengrassStack so /auto-heal/robot/thing-name exists)." >&2; exit 1; }
fi

echo "Account:    $ACCOUNT"
echo "Region:     $REGION"
echo "Thing:      $THING_NAME"

# --- Refuse to mint a duplicate identity unless --force ---
EXISTING=$(aws iot list-thing-principals --region "$REGION" --thing-name "$THING_NAME" \
  --query 'principals' --output json 2>/dev/null || echo '[]')
if [ "$EXISTING" != "[]" ] && [ "$FORCE" != "--force" ]; then
  echo "ERROR: Thing $THING_NAME already has a certificate in $ACCOUNT/$REGION:" >&2
  echo "$EXISTING" >&2
  echo "Pass --force to attach an additional certificate." >&2
  exit 1
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "Creating device certificate + keys ..."
CERT_JSON=$(aws iot create-keys-and-certificate --region "$REGION" --set-as-active \
  --certificate-pem-outfile "$WORK/device.pem.crt" \
  --public-key-outfile "$WORK/public.pem.key" \
  --private-key-outfile "$WORK/private.pem.key")
CERT_ARN=$(echo "$CERT_JSON" | jq -r '.certificateArn')
echo "  certificate: $CERT_ARN"

echo "Attaching IoT policies to the certificate ..."
aws iot attach-policy --region "$REGION" --policy-name "$THING_POLICY" --target "$CERT_ARN"
aws iot attach-policy --region "$REGION" --policy-name "$TES_POLICY"   --target "$CERT_ARN"

echo "Attaching the Thing to the certificate ..."
aws iot attach-thing-principal --region "$REGION" --thing-name "$THING_NAME" --principal "$CERT_ARN"

echo "Resolving region IoT endpoints ..."
DATA_EP=$(aws iot describe-endpoint --region "$REGION" --endpoint-type iot:Data-ATS           --query endpointAddress --output text)
CRED_EP=$(aws iot describe-endpoint --region "$REGION" --endpoint-type iot:CredentialProvider --query endpointAddress --output text)
echo "  data endpoint: $DATA_EP"
echo "  cred endpoint: $CRED_EP"

echo "Fetching Amazon Root CA ..."
curl -s https://www.amazontrust.com/repository/AmazonRootCA1.pem -o "$WORK/AmazonRootCA1.pem"

# --- Greengrass Lite config.yaml ---
# Backend-specific config.yaml. Carries ONLY what differs per backend: the device
# identity (cert/key/CA + Thing) and the region's endpoints + role alias. Device-
# LOCAL settings (rootPath, posixUser, data-plane port) live in the robot's
# /etc/greengrass/config.d/greengrass-lite.yaml, which is preserved across switches
# and NOT part of a backend kit — so this file must not set posixUser/rootPath.
cat > "$WORK/config.yaml" <<YAML
---
system:
  privateKeyPath: "/etc/greengrass/private.pem.key"
  certificateFilePath: "/etc/greengrass/device.pem.crt"
  rootCaPath: "/etc/greengrass/AmazonRootCA1.pem"
  rootPath: "/var/lib/greengrass"
  thingName: "$THING_NAME"
services:
  aws.greengrass.NucleusLite:
    componentType: "NUCLEUS"
    configuration:
      awsRegion: "$REGION"
      iotCredEndpoint: "$CRED_EP"
      iotDataEndpoint: "$DATA_EP"
      iotRoleAlias: "$ROLE_ALIAS"
YAML

mkdir -p "$OUT_DIR"
OUT_DIR_ABS="$(cd "$OUT_DIR" && pwd)"
KIT="$OUT_DIR_ABS/${THING_NAME}-${ACCOUNT}-${REGION}.zip"
rm -f "$KIT"
( cd "$WORK" && zip -q "$KIT" config.yaml device.pem.crt private.pem.key AmazonRootCA1.pem )

# A stable backend name the robot can select: <region>-<account-last4> keeps it
# unique across accounts in the same region.
BACKEND_NAME="${REGION}-${ACCOUNT: -4}"

echo ""
echo "Connection kit written: $KIT"
echo "Contents:"
unzip -l "$KIT" | sed 's/^/  /'
echo ""
echo "Next, on the robot (copy the kit over first):"
echo "  sudo provision-backend.sh ${BACKEND_NAME} $(basename "$KIT") $REGION"
echo "  sudo switch-backend.sh ${BACKEND_NAME}"
