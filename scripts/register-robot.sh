#!/usr/bin/env bash
# =============================================================================
# auto-heal: register a robot with the deployed cloud backend and build its
# robot-side setup bundle (a zip you copy to the robot).
#
# deploy.sh runs this as its last step; you can also run it on its own to
# register another robot, or to re-issue a bundle.
#
# What it does (all in ONE account + region, the one your credentials point at):
#   1. verifies the cloud side exists (IoT Thing, role alias, the two IoT policies
#      that GreengrassStack creates)
#   2. mints a device certificate + private key, activates it, attaches the two
#      IoT policies and the Thing to it
#   3. resolves the region's IoT data + credential-provider endpoints
#   4. creates a Systems Manager hybrid activation (single use, expires) so the
#      robot can register itself with SSM
#   5. writes a Greengrass Lite connection kit + robot.env and zips them together
#      with the robot software (src/edge) and the robot installer
#
# The zip contains the robot's PRIVATE KEY. It is written only to your disk
# (mode 600) -- it is never uploaded anywhere. Copy it to the robot over a trusted
# channel (scp) and delete the local copy afterwards.
#
# Usage:
#   scripts/register-robot.sh --region <region> [--profile <p>] [--account <id>]
#       [--thing-name <name>] [--out <dir>] [--force] [--no-ssm] [--ssm-days <n>]
#       [--dry-run]
#
#   --thing-name  default: read from SSM /auto-heal/robot/thing-name (GreengrassStack)
#   --force       the Thing already has a certificate: mint an ADDITIONAL one
#                 (a private key cannot be recovered, so a lost zip needs this)
#   --no-ssm      skip the SSM hybrid activation (no remote shell/management)
#   --ssm-days    activation lifetime in days, 1-30 (default 7)
#   --dry-run     read-only: check the cloud side and show what would be created
#
# Requires: aws CLI (v1 or v2), python3, zip, curl, tar.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
PROFILE=""
EXPECT_ACCOUNT=""
THING_NAME=""
OUT_DIR="$REPO_ROOT/dist"
FORCE=0
NO_SSM=0
SSM_DAYS=7
DRY_RUN=0

# Names fixed by the CDK stacks (GreengrassStack / KvsStack / WebrtcStack).
ROLE_ALIAS="GreengrassV2TokenExchangeCoreDeviceRoleAlias"
THING_POLICY="GreengrassV2IoTThingPolicy"
TES_POLICY="GreengrassV2TokenExchangeCoreDeviceRoleAliasPolicy"
KVS_STREAM_NAME="auto-heal-rover-camera"
KVS_CHANNEL_NAME="auto-heal-rover-webrtc"
SSM_TURN_PARAM="/auto-heal/coturn/public-ip"

log()  { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() { sed -n '2,38p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-1}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --region)      REGION="${2:?--region needs a value}"; shift 2 ;;
    --profile)     PROFILE="${2:?--profile needs a value}"; shift 2 ;;
    --account)     EXPECT_ACCOUNT="${2:?--account needs a value}"; shift 2 ;;
    --thing-name)  THING_NAME="${2:?--thing-name needs a value}"; shift 2 ;;
    --out)         OUT_DIR="${2:?--out needs a value}"; shift 2 ;;
    --force)       FORCE=1; shift ;;
    --no-ssm)      NO_SSM=1; shift ;;
    --ssm-days)    SSM_DAYS="${2:?--ssm-days needs a value}"; shift 2 ;;
    --dry-run)     DRY_RUN=1; shift ;;
    -h|--help)     usage 0 ;;
    *)             warn "unknown argument: $1"; usage 1 ;;
  esac
done

[ -n "$REGION" ] || die "no region: pass --region <region> (or set AWS_REGION)."
case "$SSM_DAYS" in ''|*[!0-9]*) die "--ssm-days must be a number (1-30)";; esac
{ [ "$SSM_DAYS" -ge 1 ] && [ "$SSM_DAYS" -le 30 ]; } || die "--ssm-days must be between 1 and 30"

for tool in aws python3 zip curl tar; do
  command -v "$tool" >/dev/null 2>&1 || die "'$tool' is required but not installed."
done

# aws wrapper: ALWAYS pass --region explicitly (AWS CLI v1 ignores AWS_REGION).
aws_() {
  if [ -n "$PROFILE" ]; then aws --profile "$PROFILE" --region "$REGION" "$@"
  else aws --region "$REGION" "$@"; fi
}

# ---- account ----------------------------------------------------------------
step "Checking credentials"
ACCOUNT="$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null || true)"
[ -n "$ACCOUNT" ] && [ "$ACCOUNT" != "None" ] || die "could not resolve the AWS account: no valid credentials (profile: ${PROFILE:-default})."
if [ -n "$EXPECT_ACCOUNT" ] && [ "$EXPECT_ACCOUNT" != "$ACCOUNT" ]; then
  die "credentials are for account $ACCOUNT but --account $EXPECT_ACCOUNT was requested."
fi
log "  account: $ACCOUNT   region: $REGION"

# ---- thing name -------------------------------------------------------------
if [ -z "$THING_NAME" ]; then
  THING_NAME="$(aws_ ssm get-parameter --name /auto-heal/robot/thing-name --query Parameter.Value --output text 2>/dev/null || true)"
  [ -n "$THING_NAME" ] && [ "$THING_NAME" != "None" ] || die "could not read /auto-heal/robot/thing-name from SSM in $REGION.
       Deploy the cloud backend first (./deploy.sh), or pass --thing-name <name>."
fi
log "  thing:   $THING_NAME"

# ---- the cloud side must exist ----------------------------------------------
step "Checking the cloud side (GreengrassStack)"
aws_ iot describe-thing --thing-name "$THING_NAME" >/dev/null 2>&1 \
  || die "IoT Thing '$THING_NAME' not found in $ACCOUNT/$REGION. Deploy GreengrassStack first (./deploy.sh)."
aws_ iot describe-role-alias --role-alias "$ROLE_ALIAS" >/dev/null 2>&1 \
  || die "IoT role alias '$ROLE_ALIAS' not found in $REGION. Deploy GreengrassStack first."
for pol in "$THING_POLICY" "$TES_POLICY"; do
  aws_ iot get-policy --policy-name "$pol" >/dev/null 2>&1 || die "IoT policy '$pol' not found in $REGION. Deploy GreengrassStack first."
done
log "  Thing, role alias and both IoT policies exist."

# ---- do not silently mint a second identity ---------------------------------
EXISTING="$(aws_ iot list-thing-principals --thing-name "$THING_NAME" --query 'principals' --output text 2>/dev/null || true)"
if [ -n "$EXISTING" ] && [ "$EXISTING" != "None" ] && [ "$FORCE" -ne 1 ]; then
  log ""
  log "The Thing already has a certificate:"
  printf '  %s\n' $EXISTING
  die "a certificate's private key cannot be recovered, so its bundle cannot be rebuilt.
       Re-run with --force to mint an ADDITIONAL certificate for a new bundle
       (afterwards, deactivate the old one in the IoT console if that robot is retired)."
fi

# ---- endpoints --------------------------------------------------------------
step "Resolving IoT endpoints"
DATA_EP="$(aws_ iot describe-endpoint --endpoint-type iot:Data-ATS --query endpointAddress --output text)"
CRED_EP="$(aws_ iot describe-endpoint --endpoint-type iot:CredentialProvider --query endpointAddress --output text)"
[ -n "$DATA_EP" ] && [ -n "$CRED_EP" ] || die "could not resolve the IoT endpoints in $REGION."
log "  data:       $DATA_EP"
log "  credential: $CRED_EP"

BACKEND_NAME="${REGION}-${ACCOUNT#${ACCOUNT%????}}"
SSM_ROLE="AutoHeal-SSMServiceRole-${REGION}"
BUNDLE_NAME="auto-heal-robot-${THING_NAME}-${REGION}"
ZIP_PATH="$OUT_DIR/${BUNDLE_NAME}.zip"

if [ "$NO_SSM" -ne 1 ]; then
  aws_ iam get-role --role-name "$SSM_ROLE" >/dev/null 2>&1 \
    || die "IAM role '$SSM_ROLE' not found. Deploy ObservabilityStack first (./deploy.sh), or pass --no-ssm."
fi

if [ "$DRY_RUN" -eq 1 ]; then
  step "Dry run: nothing created"
  log "  would mint a certificate for '$THING_NAME' and attach: $THING_POLICY, $TES_POLICY"
  [ "$NO_SSM" -eq 1 ] || log "  would create a single-use SSM activation (role $SSM_ROLE, ${SSM_DAYS} days)"
  log "  would write $ZIP_PATH   (backend name on the robot: $BACKEND_NAME)"
  exit 0
fi

# ---- work area (private) ----------------------------------------------------
umask 077
WORK="$(mktemp -d)"
KIT="$WORK/kit"
mkdir -p "$KIT"
CERT_ARN=""
DONE=0

# If anything fails after the certificate exists (including die/exit), undo it so no
# orphan active certificate is left behind. A finished run sets DONE=1 first.
cleanup_cert() {
  warn "setup failed after the certificate was created; deactivating and removing it."
  aws_ iot detach-thing-principal --thing-name "$THING_NAME" --principal "$CERT_ARN" >/dev/null 2>&1 || true
  for pol in "$THING_POLICY" "$TES_POLICY"; do
    aws_ iot detach-policy --policy-name "$pol" --target "$CERT_ARN" >/dev/null 2>&1 || true
  done
  aws_ iot update-certificate --certificate-id "${CERT_ARN##*/}" --new-status INACTIVE >/dev/null 2>&1 || true
  aws_ iot delete-certificate --certificate-id "${CERT_ARN##*/}" >/dev/null 2>&1 || true
}
on_exit() {
  local rc=$?
  if [ -n "$CERT_ARN" ] && [ "$DONE" -ne 1 ]; then cleanup_cert; fi
  rm -rf "$WORK"
  return $rc
}
trap on_exit EXIT

step "Creating the device certificate"
CERT_ARN="$(aws_ iot create-keys-and-certificate --set-as-active \
  --certificate-pem-outfile "$KIT/device.pem.crt" \
  --public-key-outfile "$WORK/public.pem.key" \
  --private-key-outfile "$KIT/private.pem.key" \
  --query certificateArn --output text)"
[ -s "$KIT/device.pem.crt" ] && [ -s "$KIT/private.pem.key" ] || die "certificate creation returned no key material."
log "  certificate: $CERT_ARN"

for pol in "$THING_POLICY" "$TES_POLICY"; do
  aws_ iot attach-policy --policy-name "$pol" --target "$CERT_ARN"
done
aws_ iot attach-thing-principal --thing-name "$THING_NAME" --principal "$CERT_ARN" >/dev/null
log "  policies and Thing attached."

step "Fetching the Amazon root CA"
curl -fsSL https://www.amazontrust.com/repository/AmazonRootCA1.pem -o "$KIT/AmazonRootCA1.pem" \
  || die "could not download AmazonRootCA1.pem (network?)."
head -1 "$KIT/AmazonRootCA1.pem" | grep -q "BEGIN CERTIFICATE" || die "AmazonRootCA1.pem is not a PEM certificate."

# Greengrass Lite connection-kit config.yaml: only what differs per backend (identity,
# endpoints, role alias). Device-local settings (rootPath, posixUser, ...) come from
# the Greengrass Lite package on the robot.
cat > "$KIT/config.yaml" <<YAML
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

ACT_ID=""; ACT_CODE=""
if [ "$NO_SSM" -ne 1 ]; then
  step "Creating the SSM hybrid activation"
  EXPIRES="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(days=$SSM_DAYS)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
  ACT="$(aws_ ssm create-activation --iam-role "$SSM_ROLE" --registration-limit 1 \
    --default-instance-name "$THING_NAME" --expiration-date "$EXPIRES" \
    --query '[ActivationId,ActivationCode]' --output text)"
  ACT_ID="$(printf '%s' "$ACT" | awk '{print $1}')"
  ACT_CODE="$(printf '%s' "$ACT" | awk '{print $2}')"
  [ -n "$ACT_ID" ] && [ -n "$ACT_CODE" ] || die "SSM activation returned no id/code."
  log "  activation $ACT_ID (single use, expires $EXPIRES)"
fi

# ---- assemble the bundle ----------------------------------------------------
step "Building the robot bundle"
umask 022   # bundle content is not secret except the files chmod 600 below
STAGE="$WORK/stage/auto-heal-robot"
mkdir -p "$STAGE/kit"
cp "$KIT/config.yaml" "$KIT/device.pem.crt" "$KIT/private.pem.key" "$KIT/AmazonRootCA1.pem" "$STAGE/kit/"

# Robot software: all of src/edge except tests and caches.
( cd "$REPO_ROOT/src" && tar -cf - --exclude='__pycache__' --exclude='*.pyc' --exclude='test_*.py' --exclude='.DS_Store' edge ) \
  | ( cd "$STAGE" && tar -xf - )
[ -f "$STAGE/edge/setup/install-robot.sh" ] || die "src/edge/setup/install-robot.sh is missing from the repository."
cp "$STAGE/edge/setup/install-robot.sh" "$STAGE/install-robot.sh"
cp "$STAGE/edge/setup/README-ROBOT.md" "$STAGE/README-ROBOT.md" 2>/dev/null || true
chmod +x "$STAGE/install-robot.sh"

VERSION="unknown"
if command -v git >/dev/null 2>&1 && git -C "$REPO_ROOT" rev-parse --short HEAD >/dev/null 2>&1; then
  VERSION="$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
  # any uncommitted or untracked change under src/edge marks the bundle as built from a dirty tree
  [ -z "$(git -C "$REPO_ROOT" status --porcelain -- src/edge 2>/dev/null)" ] || VERSION="${VERSION}-dirty"
fi
printf '%s\n' "$VERSION" > "$STAGE/VERSION"

{
  echo "# Generated by scripts/register-robot.sh -- contains secrets (SSM activation); do not commit or share."
  echo "ACCOUNT_ID=$ACCOUNT"
  echo "REGION=$REGION"
  echo "THING_NAME=$THING_NAME"
  echo "BACKEND_NAME=$BACKEND_NAME"
  echo "KVS_STREAM_NAME=$KVS_STREAM_NAME"
  echo "KVS_CHANNEL_NAME=$KVS_CHANNEL_NAME"
  echo "SSM_TURN_PARAM=$SSM_TURN_PARAM"
  echo "SSM_ACTIVATION_ID=$ACT_ID"
  echo "SSM_ACTIVATION_CODE=$ACT_CODE"
} > "$STAGE/robot.env"
# Modes the Greengrass daemons need on the robot: they run as an unprivileged user and cannot read a
# root-only config.yaml (found in testing: iotcored crash-loops on a 0600 config). Only the SSM
# activation and the private key stay owner-only inside the zip; the installer applies the key's
# on-robot mode.
chmod 644 "$STAGE/kit/config.yaml" "$STAGE/kit/device.pem.crt" "$STAGE/kit/AmazonRootCA1.pem"
chmod 600 "$STAGE/robot.env" "$STAGE/kit/private.pem.key"

mkdir -p "$OUT_DIR"
OUT_ABS="$(cd "$OUT_DIR" && pwd)"
ZIP_PATH="$OUT_ABS/${BUNDLE_NAME}.zip"
rm -f "$ZIP_PATH"
( cd "$WORK/stage" && zip -q -r -X "$ZIP_PATH" auto-heal-robot )
chmod 600 "$ZIP_PATH"
if command -v shasum >/dev/null 2>&1; then SHA="$(shasum -a 256 "$ZIP_PATH" | awk '{print $1}')"
elif command -v sha256sum >/dev/null 2>&1; then SHA="$(sha256sum "$ZIP_PATH" | awk '{print $1}')"
else SHA="(no sha256 tool found)"; fi

DONE=1
cat <<EOF

============================================================================
 Robot bundle ready
============================================================================
   $ZIP_PATH
   sha256: $SHA
   version: $VERSION     account: $ACCOUNT     region: $REGION     thing: $THING_NAME

 !! The zip contains the robot's PRIVATE KEY and an SSM activation code.
 !! Copy it to the robot over a trusted channel, then delete your local copy.

 On the robot:
   scp "$ZIP_PATH" <user>@<robot-ip>:~
   ssh <user>@<robot-ip>
   unzip ${BUNDLE_NAME}.zip && cd auto-heal-robot
   sudo ./install-robot.sh            # add --dry-run first to see what it will do

 See README-ROBOT.md inside the zip for prerequisites and options.
============================================================================
EOF
