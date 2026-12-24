#!/bin/bash
# auto-heal backend provisioning helper — stages a NEW backend directory under
# /etc/auto-heal/backends/<name>/ so it can later be selected with
# switch-backend.sh. This does not itself talk to AWS: it packages a
# Greengrass connection-kit zip (downloaded from the IoT console / fleet
# provisioning for the target account+region) plus a backend.env you fill in,
# into the directory layout switch-backend.sh expects.
#
# Run this ONCE per backend (e.g. once for us-east-2, once for the Frankfurt
# eu-central-1 test deployment). It does not affect whichever backend is
# currently active/running.
#
# Usage:
#   sudo provision-backend.sh <name> <connection-kit.zip> <region> \
#       [kvs-stream-name] [kvs-channel-name] [ssm-turn-param]
#
# Example:
#   sudo provision-backend.sh eu-central-1-frankfurt \
#       ~/Downloads/RoverGreengrassCore-frankfurt.zip eu-central-1 \
#       auto-heal-rover-camera auto-heal-rover-webrtc /auto-heal/coturn/public-ip

set -euo pipefail

AUTO_HEAL_ROOT="/etc/auto-heal"
BACKENDS_DIR="${AUTO_HEAL_ROOT}/backends"
TEMPLATE_DIR="$(cd "$(dirname "$0")" && pwd)"

usage() {
  cat >&2 <<'EOF'
Usage: provision-backend.sh <name> <connection-kit.zip> <region> \
    [kvs-stream-name] [kvs-channel-name] [ssm-turn-param]

  <name>                 Short identifier for this backend, e.g. "frankfurt"
  <connection-kit.zip>    Greengrass "Generate connection kit" download for
                          the target AWS account + region (contains
                          config.yaml, device cert, private key, root CA)
  <region>                AWS region the backend's resources live in
  [kvs-stream-name]       default: auto-heal-rover-camera
  [kvs-channel-name]      default: auto-heal-rover-webrtc
  [ssm-turn-param]        default: /auto-heal/coturn/public-ip
EOF
  exit 1
}

if [ "$(id -u)" -ne 0 ]; then
  echo "This script must be run as root (sudo)." >&2
  exit 1
fi

[ $# -ge 3 ] || usage

NAME="$1"
KIT_ZIP="$2"
REGION="$3"
KVS_STREAM_NAME="${4:-auto-heal-rover-camera}"
KVS_CHANNEL_NAME="${5:-auto-heal-rover-webrtc}"
SSM_TURN_PARAM="${6:-/auto-heal/coturn/public-ip}"

TARGET_DIR="${BACKENDS_DIR}/${NAME}"

if [ -e "$TARGET_DIR" ]; then
  echo "ERROR: $TARGET_DIR already exists. Remove it first or choose a different name." >&2
  exit 1
fi

if [ ! -f "$KIT_ZIP" ]; then
  echo "ERROR: connection kit not found: $KIT_ZIP" >&2
  exit 1
fi

mkdir -p "$TARGET_DIR/greengrass"

echo "Extracting connection kit into ${TARGET_DIR}/greengrass ..."
TMP_EXTRACT="$(mktemp -d)"
unzip -q "$KIT_ZIP" -d "$TMP_EXTRACT"

# Connection kits typically contain config.yaml plus *.pem.crt / *.pem.key /
# AmazonRootCA1.pem at the top level (sometimes one level deep). Copy
# everything greengrass needs; fail loudly if config.yaml is missing.
find "$TMP_EXTRACT" -maxdepth 2 \( -name '*.yaml' -o -name '*.pem.crt' -o -name '*.pem.key' -o -name 'AmazonRootCA1.pem' \) \
  -exec cp {} "$TARGET_DIR/greengrass/" \;
rm -rf "$TMP_EXTRACT"

if [ ! -f "$TARGET_DIR/greengrass/config.yaml" ]; then
  echo "ERROR: connection kit did not contain a config.yaml — check the zip contents." >&2
  rm -rf "$TARGET_DIR"
  exit 1
fi

# Greengrass Lite's core daemons run as the ggcore user and must be able to READ
# the device cert + root CA AND the private key. On this robot TWO different users
# consume them: the Greengrass core daemons run as `ggcore`, and the edge services
# (gst-webrtc-master, verifycam — the live + side cameras) run as `jetson`. A
# connection kit often extracts these root-only (0600), which breaks BOTH:
# iotcored "Permission denied ... device.pem.crt" and the jetson edge services'
# IoT credential-provider call "unable to set private key file". The certificates
# are public (0644). The private key is readable only by the members of one group
# that holds just those two service users (0640 root:auto-heal-iot), so no other
# local account can read it and impersonate the robot.
KEY_GROUP="${AUTO_HEAL_KEY_GROUP:-auto-heal-iot}"
getent group "$KEY_GROUP" >/dev/null || groupadd --system "$KEY_GROUP"
for u in "${GG_USER:-ggcore}" "${ROBOT_USER:-jetson}"; do
  if id "$u" >/dev/null 2>&1; then
    usermod -aG "$KEY_GROUP" "$u"
  else
    echo "WARNING: user '$u' does not exist yet, so it cannot read the device key. Once it exists, run:" >&2
    echo "  sudo usermod -aG $KEY_GROUP $u && sudo switch-backend.sh $NAME" >&2
  fi
done
for f in "$TARGET_DIR/greengrass/device.pem.crt" \
         "$TARGET_DIR/greengrass/AmazonRootCA1.pem"; do
  [ -f "$f" ] && chmod 644 "$f" && chown root:root "$f"
done
if [ -f "$TARGET_DIR/greengrass/private.pem.key" ]; then
  chown "root:$KEY_GROUP" "$TARGET_DIR/greengrass/private.pem.key"
  chmod 640 "$TARGET_DIR/greengrass/private.pem.key"
fi

# Carry over the device-LOCAL Greengrass Lite config (config.d/greengrass-lite.yaml:
# rootPath, posixUser, data-plane port) from the currently-active backend if this
# kit did not ship one. It is identical across backends and required for the core
# to start; it is NOT backend-specific and not part of a connection kit.
if [ ! -d "$TARGET_DIR/greengrass/config.d" ] && [ -d "${AUTO_HEAL_ROOT}/active/greengrass/config.d" ]; then
  echo "Copying device-local config.d/ from the active backend ..."
  cp -a "${AUTO_HEAL_ROOT}/active/greengrass/config.d" "$TARGET_DIR/greengrass/config.d"
fi

cat > "$TARGET_DIR/backend.env" <<EOF
# Generated by provision-backend.sh for backend: ${NAME}
REGION=${REGION}
KVS_STREAM_NAME=${KVS_STREAM_NAME}
KVS_CHANNEL_NAME=${KVS_CHANNEL_NAME}
SSM_TURN_PARAM=${SSM_TURN_PARAM}
EOF

echo ""
echo "Provisioned backend '${NAME}' at ${TARGET_DIR}"
echo "  region            = ${REGION}"
echo "  kvs_stream_name   = ${KVS_STREAM_NAME}"
echo "  kvs_channel_name  = ${KVS_CHANNEL_NAME}"
echo "  ssm_turn_param    = ${SSM_TURN_PARAM}"
echo ""
echo "This backend is NOT active yet. To switch to it:"
echo "  sudo switch-backend.sh ${NAME}"
