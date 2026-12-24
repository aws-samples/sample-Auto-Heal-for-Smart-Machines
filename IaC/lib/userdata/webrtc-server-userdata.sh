#!/bin/bash
set -ex
exec > >(tee /var/log/cosmos3-setup.log) 2>&1

# =============================================================================
# WebRTC server host userdata — CPU host
#
# This host provides the server-side half of the WebRTC media path plus cloud
# motion planning. It runs NO Cosmos inference (that is the SageMaker endpoint).
# Self-sufficient CPU host providing ONLY:
#
#   1. SSM IP registration  — writes /auto-heal/cosmos3/public-ip on boot and
#      uploads /runtime-config.json (live frame-server URL) to the viewer bucket.
#   2. WebRTC frame server  — gst_webrtc_viewer.py on :8001 (GStreamer) (the detection
#      camera path the viewer, detect Lambda, and agent read via CloudFront /frame).
#   3. MoveIt2 plan service — cloud IK for the robot arm (moveit_plan_service.py).
#
# Everything is pulled from the shared S3 bucket's deploy/ + rosmaster/ prefixes
# so a FRESH instance comes up fully configured with NO manual migration. All
# units are Restart=always.
# =============================================================================

echo "=== WebRTC server host setup starting ==="
# NOTE: no `cloud-init status --wait` here — this script RUNS INSIDE cloud-init
# (user data), so waiting for cloud-init to finish deadlocked the first boot.

# Install prerequisites FIRST — the base Ubuntu AMI has no AWS CLI, so any `aws`
# call before this would abort the script (set -e). awscli must precede the
# region/account derivation and all SSM/S3 fetches below.
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y unzip ffmpeg git curl jq python3-venv python3-pip \
  libgl1 libglib2.0-0
# AWS CLI v2 (self-contained binary). NOT the apt `awscli` (v1): it imports the
# system botocore, and the `pip install boto3` below upgrades that botocore, which
# crashes awscli v1 (KeyError: 'opsworkscm') — that broke every later `aws` call.
curl -sSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o /tmp/awscliv2.zip
unzip -q -o /tmp/awscliv2.zip -d /tmp && /tmp/aws/install --update && rm -rf /tmp/aws /tmp/awscliv2.zip
export PATH=/usr/local/bin:$PATH
aws --version

# Region from IMDS (no CLI needed); account from STS (CLI now installed).
TOKEN="$(curl -sX PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')"
REGION="$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/placement/region)"
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
SHARED_BUCKET="auto-heal-shared-${ACCOUNT_ID}-${REGION}"
VIEWER_BUCKET="auto-heal-viewer-${ACCOUNT_ID}-${REGION}"
echo "Region=$REGION Account=$ACCOUNT_ID"

# The ubuntu OS password is set ONLY from Secrets Manager in the DCV section below
# (locked if the secret is absent). SSH password login stays disabled (Ubuntu
# default) — use SSM Session Manager.

# ---------------------------------------------------------------------------
# 1. SSM IP registration (writes public IP to SSM, uploads runtime-config.json)
# ---------------------------------------------------------------------------
cat > /opt/auto-heal-ip-register.sh << REGEOF
#!/bin/bash
set -e
REGION="${REGION}"
VIEWER_BUCKET="${VIEWER_BUCKET}"
# IMDSv2 token
TOKEN=\$(curl -sX PUT "http://169.254.169.254/latest/api/token" \
  -H "X-aws-ec2-metadata-token-ttl-seconds: 300")
# Authoritative public IP = the stack's Elastic IP (baked in at first boot);
# IMDS public-ipv4 at first boot could still be the pre-EIP temporary address.
PUBLIC_IP="${AUTO_HEAL_EIP}"
[ -n "\$PUBLIC_IP" ] || PUBLIC_IP=\$(curl -s -H "X-aws-ec2-metadata-token: \$TOKEN" \
  http://169.254.169.254/latest/meta-data/public-ipv4)
PRIVATE_IP=\$(curl -s -H "X-aws-ec2-metadata-token: \$TOKEN" \
  http://169.254.169.254/latest/meta-data/local-ipv4)
echo "Registering Cosmos 3 host public IP: \$PUBLIC_IP"
aws ssm put-parameter --name /auto-heal/cosmos3/public-ip --type String \
  --value "\$PUBLIC_IP" --overwrite --region "\$REGION"
# ALSO publish the PRIVATE (in-VPC) IP. The AgentCore runtime lives in the SAME
# VPC as this host, so it fetches camera frames directly over the private network
# (10.0.0.0/16 :8001) instead of hair-pinning out through NAT → CloudFront → ALB.
# This keeps the agent's frame fetch INSIDE the VPC and lets the public /frame
# path be auth-gated without breaking the agent.
echo "Registering Cosmos 3 host private IP: \$PRIVATE_IP"
aws ssm put-parameter --name /auto-heal/cosmos3/private-ip --type String \
  --value "\$PRIVATE_IP" --overwrite --region "\$REGION"
# Publish the live frame-server info for the React viewer (best-effort). The
# viewer reads frames via CloudFront /frame → ALB → this host:8001; this file
# records the host IP + frame-server port for diagnostics/runtime wiring.
cat > /tmp/runtime-config.json << RC
{"frameServerUrl": "http://\${PUBLIC_IP}:8001", "cosmos3Ip": "\${PUBLIC_IP}"}
RC
aws s3 cp /tmp/runtime-config.json "s3://\${VIEWER_BUCKET}/runtime-config.json" \
  --region "\$REGION" --content-type application/json || true
REGEOF
chmod +x /opt/auto-heal-ip-register.sh

cat > /etc/systemd/system/auto-heal-ip-register.service << 'IPSVC'
[Unit]
Description=auto-heal: register host public IP in SSM on boot
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/opt/auto-heal-ip-register.sh
RemainAfterExit=true

[Install]
WantedBy=multi-user.target
IPSVC

# ---------------------------------------------------------------------------
# 2. WebRTC frame server — GStreamer webrtcbin (gst_webrtc_viewer.py) on :8001.
#    This is the SAME viewer the working us-east-2 host runs. It uses GStreamer's
#    native webrtcbin (not aiortc) via system python3-gi, so it has none of the
#    aiortc RTCIceCandidate / signaling-state issues. It runs under SYSTEM python3
#    (for the gi/GStreamer bindings), with numpy/opencv/boto3/etc. installed there.
#    GStreamer plugin deps (nice/plugins-bad) are required for webrtcbin + ICE.
# ---------------------------------------------------------------------------
apt-get install -y gstreamer1.0-nice gstreamer1.0-plugins-bad gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-base python3-gst-1.0 gir1.2-gst-plugins-bad-1.0 gir1.2-gstreamer-1.0 python3-gi || true
install -d -o ubuntu -g ubuntu /home/ubuntu/webrtc
aws s3 cp "s3://${SHARED_BUCKET}/deploy/webrtc/gst_webrtc_viewer.py" \
  /home/ubuntu/webrtc/gst_webrtc_viewer.py --region "$REGION"
chown -R ubuntu:ubuntu /home/ubuntu/webrtc
# gst_webrtc_viewer.py imports gi (system) + numpy/cv2/boto3/websockets/aiohttp —
# install those for the SYSTEM interpreter (a plain venv can't see python3-gi).
# Exact pins, matching src/cloud/webrtc/requirements.txt.
pip3 install --quiet numpy==2.2.6 opencv-python-headless==5.1.0.95 boto3==1.44.18 \
  websockets==16.1.1 aiohttp==3.14.5

cat > /etc/systemd/system/webrtc-viewer.service << 'WRTC'
[Unit]
Description=WebRTC Viewer + Frame Server (GStreamer)
After=network-online.target auto-heal-ip-register.service
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/webrtc
ExecStart=/usr/bin/python3 /home/ubuntu/webrtc/gst_webrtc_viewer.py
Restart=always
RestartSec=5
# Headroom for the reconnect loop: the frame server opens webrtcbin ICE sockets +
# GLib poll pipes per connection. The code tears them down each reconnect (see
# gst_webrtc_viewer.py), but a raised fd ceiling (default soft limit is only 1024)
# keeps a transient spike from crashing with "[Errno 24] Too many open files".
LimitNOFILE=65536
Environment=PYTHONUNBUFFERED=1
Environment=GST_PLUGIN_PATH=/usr/lib/x86_64-linux-gnu/gstreamer-1.0

[Install]
WantedBy=multi-user.target
WRTC

# ---------------------------------------------------------------------------
# 3. MoveIt2 — ROS 2 Humble + MoveIt + M3Pro workspace + plan service
#    (CPU-only; no GPU needed for OMPL / pick_ik motion planning)
# ---------------------------------------------------------------------------
# ROS 2 Humble apt repo
apt-get install -y software-properties-common
add-apt-repository -y universe
curl -sSL https://raw.githubusercontent.com/ros/rosdistro/master/ros.key \
  -o /usr/share/keyrings/ros-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/ros-archive-keyring.gpg] http://packages.ros.org/ros2/ubuntu $(. /etc/os-release && echo $UBUNTU_CODENAME) main" \
  > /etc/apt/sources.list.d/ros2.list
apt-get update
apt-get install -y \
  ros-humble-ros-base \
  ros-humble-moveit \
  ros-humble-ros2-control \
  ros-humble-ros2-controllers \
  ros-humble-controller-manager \
  ros-humble-pick-ik \
  ros-humble-moveit-task-constructor-core \
  python3-colcon-common-extensions

# M3Pro workspace: URDF package (rosmaster/M3Pro) + MoveIt config + plan service.
#
# Source of truth is the REPO: resources/M3Pro and resources/test_moveit_config
# (copied 2026-10-26 from the working us-east-2 host) and src/cloud/moveit are
# staged to the shared bucket by WebrtcStack, and every fresh instance builds its
# workspace from them. The root volume is deleted with the instance. The guard
# below only skips the build if a workspace already exists on this volume.
if [ ! -d /home/ubuntu/moveit_ws/install ]; then
  echo "No existing MoveIt workspace found — provisioning a fresh one from S3."
  install -d -o ubuntu -g ubuntu /home/ubuntu/moveit_ws/src
  [ -d /home/ubuntu/moveit_ws/src/M3Pro ] || \
    aws s3 cp "s3://${SHARED_BUCKET}/rosmaster/M3Pro" /home/ubuntu/moveit_ws/src/M3Pro \
      --recursive --region "$REGION" || true
  [ -d /home/ubuntu/moveit_ws/src/test_moveit_config ] || \
    aws s3 cp "s3://${SHARED_BUCKET}/deploy/moveit/test_moveit_config" \
      /home/ubuntu/moveit_ws/src/test_moveit_config --recursive --region "$REGION" || true
  [ -f /home/ubuntu/moveit_ws/moveit_plan_service.py ] || \
    aws s3 cp "s3://${SHARED_BUCKET}/deploy/moveit/moveit_plan_service.py" \
      /home/ubuntu/moveit_ws/moveit_plan_service.py --region "$REGION" || true
  chown -R ubuntu:ubuntu /home/ubuntu/moveit_ws
  su - ubuntu -c "bash -c '
    source /opt/ros/humble/setup.bash
    cd /home/ubuntu/moveit_ws
    colcon build || true
  '"
else
  echo "Existing MoveIt workspace detected on the EBS volume — preserving it as-is."
  chown -R ubuntu:ubuntu /home/ubuntu/moveit_ws || true
fi

cat > /etc/systemd/system/moveit-plan-service.service << 'MVSVC'
[Unit]
Description=MoveIt2 Plan Service — Cloud IK for Robot Arm
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/moveit_ws
ExecStart=/bin/bash -c 'source /opt/ros/humble/setup.bash && source /home/ubuntu/moveit_ws/install/setup.bash && python3 /home/ubuntu/moveit_ws/moveit_plan_service.py'
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1
Environment=ROS_DOMAIN_ID=0

[Install]
WantedBy=multi-user.target
MVSVC

# ---------------------------------------------------------------------------
# 4. NICE DCV remote desktop (so operators can run the MoveIt/RViz GUI).
#    NOT internet-exposed: no public 8443 ingress (WebrtcStack); reach it via an
#    SSM port-forwarding tunnel. Login = ubuntu + the RANDOM password from Secrets
#    Manager (auto-heal/webrtc-dcv-password); locked if that secret is missing.
#    Non-destructive: skips install if DCV is already present (volume re-attach).
# ---------------------------------------------------------------------------
if ! command -v dcv >/dev/null 2>&1; then
  echo "Installing MATE desktop + NICE DCV ..."
  apt-get install -y mate-desktop-environment-core mesa-utils wget gnupg || true
  wget -q https://d1uj6qtbmh3dt5.cloudfront.net/NICE-GPG-KEY -O /tmp/NICE-GPG-KEY && gpg --import /tmp/NICE-GPG-KEY || true
  ( cd /tmp
    wget -q https://d1uj6qtbmh3dt5.cloudfront.net/2023.1/Servers/nice-dcv-2023.1-16388-ubuntu2204-x86_64.tgz -O dcv.tgz
    # Published NICE DCV 2023.1 server bundle; a different file is never installed.
    echo "2b996c4a422adaa7912a59cca06f38fcc59451b927be0dc0f49b362ecfcc23fb  dcv.tgz" | sha256sum -c - \
      || { echo "NICE DCV bundle checksum mismatch; not installing DCV" >&2; exit 0; }
    tar xzf dcv.tgz
    cd nice-dcv-*-ubuntu2204-x86_64
    apt-get install -y ./nice-dcv-server_*.deb ./nice-dcv-web-viewer_*.deb ./nice-xdcv_*.deb || true )
fi
# Set the ubuntu password from Secrets Manager (the ONLY control on the open DCV port).
# Tracing is OFF here: with `set -x` the password would be written to this log
# (and CloudWatch Logs).
set +x
DCV_PW=$(aws secretsmanager get-secret-value --secret-id auto-heal/webrtc-dcv-password \
  --query SecretString --output text --region "$REGION" 2>/dev/null \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['password'])" 2>/dev/null || true)
if [ -n "$DCV_PW" ]; then echo "ubuntu:${DCV_PW}" | chpasswd; echo "ubuntu password set from Secrets Manager"; else passwd -l ubuntu; echo "DCV secret missing: ubuntu password LOCKED (fail-closed)"; fi
unset DCV_PW
set -x
systemctl enable dcvserver 2>/dev/null || true
systemctl restart dcvserver 2>/dev/null || true
# Auto-create a virtual session owned by ubuntu on every boot.
cat > /etc/systemd/system/dcv-session.service << 'DCVSESS'
[Unit]
Description=auto-heal DCV virtual session
After=dcvserver.service
Requires=dcvserver.service

[Service]
Type=oneshot
ExecStart=/usr/bin/dcv create-session --type virtual --owner ubuntu dcvsession
RemainAfterExit=true

[Install]
WantedBy=multi-user.target
DCVSESS

# ---------------------------------------------------------------------------
# 5. Log-flood guardrail (prevents the 199GB /var/log/syslog disk-fill incident).
#    Root cause seen in the field: a service crash-loop (viewer could not reach
#    KVS/SSM → exit → systemd restart) + apport/whoopsie + an rsyslog
#    write-error feedback loop grew /var/log/syslog until the root disk hit 100%,
#    which then broke DCV ("No session available") and the SSM agent
#    (ConnectionLost/Undeliverable). These three controls cap that blast radius:
#      - rsyslog rate limiting  → a crash loop costs MB, not GB
#      - logrotate SIZE cap      → syslog/kern.log force-rotate at 200MB
#      - hourly logrotate cron   → the cap is enforced within the hour, not daily
# ---------------------------------------------------------------------------
cat > /etc/rsyslog.d/01-ratelimit.conf << 'RLCONF'
# auto-heal: prevent a runaway logger (crash loop) from filling the root disk.
# Drop repeated identical messages and cap per-interval burst from any source.
$RepeatedMsgReduction on
$SystemLogRateLimitInterval 5
$SystemLogRateLimitBurst 500
RLCONF

cat > /etc/logrotate.d/auto-heal-syslog-cap << 'LRCONF'
/var/log/syslog
/var/log/kern.log
{
    size 200M
    rotate 3
    missingok
    notifempty
    compress
    delaycompress
    sharedscripts
    postrotate
        /usr/lib/rsyslog/rsyslog-rotate 2>/dev/null || true
    endscript
}
LRCONF

cat > /etc/cron.hourly/auto-heal-logrotate << 'CRONF'
#!/bin/sh
/usr/sbin/logrotate /etc/logrotate.conf 2>/dev/null || true
CRONF
chmod +x /etc/cron.hourly/auto-heal-logrotate
systemctl restart rsyslog || true

# ---------------------------------------------------------------------------
# 6. CloudWatch agent — ship host logs + disk usage to CloudWatch.
#    This is the coverage gap that let the 199GB /var/log/syslog disk-fill
#    incident go uncaught: this host had NO cloud log/metric coverage. The agent
#    ships /var/log/syslog (journald → rsyslog, which carries the webrtc-viewer
#    output AND the "webrtc-viewer.service: Scheduled restart" crash-loop lines)
#    and the setup log to the /auto-heal/webrtc-server log group, and reports
#    disk used_percent on "/" into the AutoHeal/WebRTCServer namespace. The
#    instance role carries CloudWatchAgentServerPolicy (granted in webrtc-stack.ts).
#    Idempotent: install only if the agent binary is absent.
# ---------------------------------------------------------------------------
if ! command -v amazon-cloudwatch-agent-ctl >/dev/null 2>&1 \
   && [ ! -x /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl ]; then
  CWA_DEB="/tmp/amazon-cloudwatch-agent.deb"
  curl -fsSL -o "$CWA_DEB" \
    "https://amazoncloudwatch-agent.s3.amazonaws.com/ubuntu/amd64/latest/amazon-cloudwatch-agent.deb" \
    && dpkg -i -E "$CWA_DEB" || true
fi

mkdir -p /opt/aws/amazon-cloudwatch-agent/etc
cat > /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json << 'CWAGENT'
{
  "agent": {
    "run_as_user": "root"
  },
  "logs": {
    "logs_collected": {
      "files": {
        "collect_list": [
          {
            "file_path": "/var/log/syslog",
            "log_group_name": "/auto-heal/webrtc-server",
            "log_stream_name": "{instance_id}/syslog",
            "retention_in_days": 7
          },
          {
            "file_path": "/var/log/cosmos3-setup.log",
            "log_group_name": "/auto-heal/webrtc-server",
            "log_stream_name": "{instance_id}/setup",
            "retention_in_days": 7
          }
        ]
      }
    }
  },
  "metrics": {
    "namespace": "AutoHeal/WebRTCServer",
    "append_dimensions": {
      "InstanceId": "${aws:InstanceId}"
    },
    "metrics_collected": {
      "disk": {
        "resources": ["/"],
        "measurement": [
          {"name": "used_percent", "rename": "disk_used_percent", "unit": "Percent"}
        ],
        "metrics_collection_interval": 60,
        "ignore_file_system_types": ["sysfs", "tmpfs", "devtmpfs", "overlay"]
      }
    }
  }
}
CWAGENT

# Start/refresh the agent against the config above. Non-fatal if the agent is
# not present yet (set -e is relaxed with `|| true`) so a transient download
# failure does not abort the whole boot.
if [ -x /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl ]; then
  /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -m ec2 -s \
    -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json || true
fi

# ---------------------------------------------------------------------------
# Enable + start everything
# ---------------------------------------------------------------------------
systemctl daemon-reload
systemctl enable auto-heal-ip-register.service webrtc-viewer.service moveit-plan-service.service
systemctl start auto-heal-ip-register.service
systemctl start webrtc-viewer.service
systemctl start moveit-plan-service.service
# DCV is skipped when its bundle fails the checksum; the frame server does not need it.
if command -v dcv >/dev/null 2>&1; then
  systemctl enable dcv-session.service
  systemctl start dcv-session.service
else
  echo "NICE DCV is not installed; the remote desktop is unavailable on this host." >&2
fi

echo "=== WebRTC server host setup complete ==="
echo "Frame server health: curl http://localhost:8001/health"
echo "DCV desktop: SSM tunnel (AWS-StartPortForwardingSession portNumber=8443) -> https://localhost:8443 (user ubuntu, password in Secrets Manager auto-heal/webrtc-dcv-password)"
