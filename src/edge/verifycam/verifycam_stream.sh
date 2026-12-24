#!/bin/bash
# Side-view verification camera -> KVS (stream from the active auto-heal backend).
# Tuned for low latency: short KVS fragments + 1s GOP + zerolatency H.264.
set -e

# Camera device: the USB side webcam re-enumerates across reboots (seen as both
# /dev/video2 and /dev/video0 at different times), so a hardcoded index crash-loops
# when it moves. Auto-detect the first V4L2 CAPTURE node that advertises MJPG (the
# USB camera's capture node; metadata-only nodes do not list MJPG). Fall back to
# /dev/video0 if detection finds nothing.
DEV=""
for d in /dev/video0 /dev/video1 /dev/video2 /dev/video3 /dev/video4; do
  [ -e "$d" ] || continue
  if v4l2-ctl -d "$d" --list-formats 2>/dev/null | grep -q 'MJPG'; then
    DEV="$d"; break
  fi
done
DEV="${DEV:-/dev/video0}"
echo "verifycam: using camera device ${DEV}"

# Resolves REGION, KVS_STREAM_NAME, IOT_CRED_ENDPOINT, ROLE_ALIAS, THING_NAME
# from the active auto-heal backend (/etc/auto-heal/active/backend.env +
# /etc/greengrass/config.yaml). Switching backends is a symlink flip
# (switch-backend.sh) + restart — this script never needs to be edited.
source /etc/auto-heal/backend_config.sh

STREAM_NAME="$KVS_STREAM_NAME"
REGION="$REGION"
IOT_CERT="/etc/greengrass/device.pem.crt"
IOT_KEY="/etc/greengrass/private.pem.key"
IOT_CA="/etc/greengrass/AmazonRootCA1.pem"

# Exposure/colour tuning for the side webcam (re-applied on every start).
v4l2-ctl -d "$DEV" --set-ctrl=brightness=0 || true
v4l2-ctl -d "$DEV" --set-ctrl=gamma=125 || true
v4l2-ctl -d "$DEV" --set-ctrl=saturation=36 || true
v4l2-ctl -d "$DEV" --set-ctrl=backlight_compensation=10 || true
v4l2-ctl -d "$DEV" --set-ctrl=contrast=8 || true

# kvssink IoT credential provider MUST include iot-thing-name (the creds endpoint
# requires the x-amzn-iot-thingname header; without it the provider gets HTTP 403).
IOT_CRED="iot-certificate,endpoint=${IOT_CRED_ENDPOINT},cert-path=${IOT_CERT},key-path=${IOT_KEY},ca-path=${IOT_CA},role-aliases=${ROLE_ALIAS},iot-thing-name=${THING_NAME}"

# Latency tuning:
#   FPS=15, gop-size=8 -> a keyframe ~every 0.5s (was 15 -> 1s).
#   kvssink key-frame-fragmentation=true + fragment-duration=500 (ms) -> a new
#     fragment starts on each keyframe (~0.5s), so KVS can close+upload+publish a
#     fragment twice as often. This is Option B: it trims the producer-side piece of
#     the lag below the earlier 1s fragment. The gain is marginal — the KVS
#     packaging + HLS manifest floor (~3-5s) dominates and is server-side — and more
#     frequent keyframes raise bitrate/overhead slightly, so if the stream turns
#     choppy, revert GOP/fragment-duration to 15/1000.
#   openh264enc rate-control=bitrate + complexity=low -> minimal encoder buffering.
#   do-timestamp=true on v4l2src -> honest producer timestamps for KVS.
# NOTE: kvssink property units — fragment-duration is MILLISECONDS; max-latency is
#   SECONDS (so it is intentionally omitted here rather than set to a ms value).
FPS=15
GOP=8
WIDTH=1280
HEIGHT=720

echo "verifycam: streaming ${DEV} -> KVS ${STREAM_NAME} (${REGION}) thing=${THING_NAME} low-latency"
cd /home/jetson/kvs-sdk 2>/dev/null || true
exec gst-launch-1.0 -e \
  v4l2src device="${DEV}" do-timestamp=true ! image/jpeg,width=${WIDTH},height=${HEIGHT},framerate=${FPS}/1 \
  ! jpegdec ! videoconvert \
  ! openh264enc bitrate=1200000 complexity=low rate-control=bitrate gop-size=${GOP} \
  ! video/x-h264,profile=baseline ! h264parse \
  ! kvssink stream-name="${STREAM_NAME}" aws-region="${REGION}" \
      iot-certificate="${IOT_CRED}" \
      fragment-duration=500 key-frame-fragmentation=true

