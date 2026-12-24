#!/bin/bash
# Launcher for gst_webrtc_master.py (used by gst-webrtc-master.service).
#
# The ROS settings match the Greengrass component recipes in src/edge/recipes
# (ROS_DOMAIN_ID=30, ROS 2 Humble, the Yahboom workspace in the jetson user's home),
# so the master and the bridge see the same ROS graph. Override ROS_DOMAIN_ID in the
# environment if your robot uses another domain.
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-30}"

# ROS setup files reference unset variables; do not run them with `set -u`.
. /opt/ros/humble/setup.bash
if [ -f "$HOME/yahboomcar_ws/install/setup.bash" ]; then
  . "$HOME/yahboomcar_ws/install/setup.bash"
fi

cd "$(dirname "$0")" || exit 1
exec python3 -u gst_webrtc_master.py
