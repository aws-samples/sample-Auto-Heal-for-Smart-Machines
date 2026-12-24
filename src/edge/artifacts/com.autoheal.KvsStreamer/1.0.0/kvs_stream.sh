#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Region, stream name, IoT endpoint/certs are resolved by ros_to_kvs.py itself
# from the active auto-heal backend (/etc/auto-heal/active/backend.env +
# /etc/greengrass/config.yaml, symlinked per-backend by switch-backend.sh).
# No values are passed on the command line.

export PYTHONUNBUFFERED=1
export ROS_DOMAIN_ID=30
. /opt/ros/humble/setup.bash
. /home/jetson/yahboomcar_ws/install/setup.bash 2>/dev/null || true

python3 "$SCRIPT_DIR/ros_to_kvs.py"

