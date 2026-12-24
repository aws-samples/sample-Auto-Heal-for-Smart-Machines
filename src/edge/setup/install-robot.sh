#!/usr/bin/env bash
# =============================================================================
# auto-heal robot installer. Run ON THE ROBOT, as root, from the unzipped bundle
# that scripts/register-robot.sh (deploy.sh) produced:
#
#   unzip auto-heal-robot-<thing>-<region>.zip && cd auto-heal-robot
#   sudo ./install-robot.sh --dry-run     # show every step first
#   sudo ./install-robot.sh
#
# What it does (each step is idempotent, so re-running is safe):
#   1  clock sync (TLS to AWS needs a correct clock)
#   2  OS packages + Python packages
#   3  Greengrass Lite (official package) with the connection kit from this bundle
#   4  backend layout: /etc/auto-heal/backends/<name>, /etc/greengrass -> active backend
#   5  robot software -> /home/jetson/{webrtc,...}, edge helper scripts -> /etc/auto-heal
#   6  Systems Manager (SSM) registration with the account + region of the bundle
#   7  Greengrass components (ROS<->MQTT bridge, KVS streamer, health monitor, log forwarder)
#   8  systemd services (gst-webrtc-master, optionally the side camera and voice)
#   9  optional: build the KVS GStreamer sink (kvssink)
#
# NOT installed here (prerequisites of the robot itself): ROS 2 Humble and the
# Yahboom M3Pro workspace (/home/jetson/yahboomcar_ws, package arm_interface) with its
# camera + arm kinematics nodes running. See README-ROBOT.md.
#
# Options:
#   --dry-run          print what would be done, change nothing
#   --yes              do not ask for confirmation
#   --skip-apt         do not install OS / Python packages
#   --skip-greengrass  do not install Greengrass Lite / components
#   --skip-ssm         do not register with Systems Manager
#   --ggl-version <v>  Greengrass Lite release tag (default and only tested release: v2.7.0; another tag
#                      needs --ggl-sha256 <hash of aws-greengrass-lite-deb-<arch>.zip>)
#   --with-verifycam   install + enable the side-camera -> KVS service
#   --with-voice       install the voice-command files (model download is manual)
#   --build-kvssink    build the KVS GStreamer plugin if it is missing (30+ minutes)
#   --force-units      overwrite systemd unit files that already exist
#   --skip-ros-check   do not require ROS 2 / arm_interface
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"

DRY_RUN=0; ASSUME_YES=0; SKIP_APT=0; SKIP_GG=0; SKIP_SSM=0; WITH_VERIFYCAM=0
WITH_VOICE=0; BUILD_KVSSINK=0; FORCE_UNITS=0; SKIP_ROS_CHECK=0; GGL_VERSION="v2.7.0"; GGL_SHA256=""
# Pinned third-party installs, each verified before it runs as root.
#  Greengrass Lite: release asset SHA-256 per architecture (v2.7.0).
GGL_PINNED_VERSION="v2.7.0"
GGL_SHA256_arm64="bcf9906a697bf102e22aad6fa7ea21f4e2dc8918c70012a1bbc9e1e98c5d6e35"
GGL_SHA256_x86_64="5932bcdad632b1e1bf4dab95aae766ed15f82d9acb8dcbe842fc4101fff682e6"
GGL_SHA256_armv7="bbdb79985d1c19d2fb768df7f3a54526c4d1b41ed8f403ece6c88e88cb875339"
#  SSM agent: fixed version, GPG signature checked against AWS's published key
#  (edge/setup/amazon-ssm-agent.gpg, fingerprint below, expires 2027-11-25).
SSM_AGENT_VERSION="3.3.5828.0"
SSM_SIGNER_FINGERPRINT="1C5B395CBE5E74E2F1CA21592784DBF388D19D46"
#  KVS producer SDK (kvssink): release tag and the commit it must resolve to.
KVS_SDK_TAG="v3.7.0"
KVS_SDK_COMMIT="b4114705b357da0946341df60469c39221cff9b9"

# Paths. ROOT_PREFIX exists so the installer can be exercised against a scratch tree in
# tests; on a real robot it is empty.
ROOT_PREFIX="${ROOT_PREFIX:-}"
ROBOT_USER="${ROBOT_USER:-jetson}"   # the Greengrass recipes + services in this repo run as jetson
ETC="$ROOT_PREFIX/etc"
HOME_DIR="$ROOT_PREFIX/home/$ROBOT_USER"
LOG_DIR="$ROOT_PREFIX/var/log/auto-heal"
UNIT_DIR="$ROOT_PREFIX/etc/systemd/system"
LOCAL_BIN="$ROOT_PREFIX/usr/local/bin"

log()  { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() { sed -n '2,38p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-1}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)         DRY_RUN=1; shift ;;
    --yes|-y)          ASSUME_YES=1; shift ;;
    --skip-apt)        SKIP_APT=1; shift ;;
    --skip-greengrass) SKIP_GG=1; shift ;;
    --skip-ssm)        SKIP_SSM=1; shift ;;
    --ggl-version)     GGL_VERSION="${2:?--ggl-version needs a value}"; shift 2 ;;
    --ggl-sha256)      GGL_SHA256="${2:?--ggl-sha256 needs a value}"; shift 2 ;;
    --with-verifycam)  WITH_VERIFYCAM=1; shift ;;
    --with-voice)      WITH_VOICE=1; shift ;;
    --build-kvssink)   BUILD_KVSSINK=1; shift ;;
    --force-units)     FORCE_UNITS=1; shift ;;
    --skip-ros-check)  SKIP_ROS_CHECK=1; shift ;;
    -h|--help)         usage 0 ;;
    *)                 warn "unknown option: $1"; usage 1 ;;
  esac
done

# run: print the command; execute it unless this is a dry run.
run() {
  if [ "$DRY_RUN" -eq 1 ]; then printf '   [dry-run] %s\n' "$*"; return 0; fi
  "$@"
}
# write_file <mode> <dest>   (content on stdin)
write_file() {
  local mode="$1" dest="$2"
  if [ "$DRY_RUN" -eq 1 ]; then printf '   [dry-run] write %s (mode %s)\n' "$dest" "$mode"; cat >/dev/null; return 0; fi
  mkdir -p "$(dirname "$dest")"
  cat > "$dest"
  chmod "$mode" "$dest"
}
# install_file <mode> <src> <dest>
install_file() {
  local mode="$1" src="$2" dest="$3"
  [ -f "$src" ] || die "bundle file missing: $src"
  if [ "$DRY_RUN" -eq 1 ]; then printf '   [dry-run] install %s -> %s (mode %s)\n' "$src" "$dest" "$mode"; return 0; fi
  mkdir -p "$(dirname "$dest")"
  cp "$src" "$dest"
  chmod "$mode" "$dest"
}
own() { # own [-R] <path>...   chown to the robot user and group (no-op in a dry run)
  [ "$DRY_RUN" -eq 1 ] && return 0
  local rec=""
  if [ "$1" = "-R" ]; then rec="-R"; shift; fi
  chown $rec "$ROBOT_USER:$ROBOT_USER" "$@" 2>/dev/null || chown $rec "$ROBOT_USER" "$@" 2>/dev/null || true
}
svc() { run systemctl "$@"; }

# ---- configuration from the bundle ------------------------------------------
[ -f "$HERE/robot.env" ] || die "robot.env not found next to this script. Run it from the unzipped auto-heal-robot directory."
set -a
# shellcheck disable=SC1091
. "$HERE/robot.env"
set +a
for v in REGION THING_NAME BACKEND_NAME KVS_STREAM_NAME KVS_CHANNEL_NAME SSM_TURN_PARAM; do
  [ -n "${!v:-}" ] || die "robot.env is missing $v."
done
for f in config.yaml device.pem.crt private.pem.key AmazonRootCA1.pem; do
  [ -s "$HERE/kit/$f" ] || die "kit/$f is missing or empty in the bundle."
done
[ -d "$HERE/edge" ] || die "edge/ (robot software) is missing from the bundle."

# ---- preflight ---------------------------------------------------------------
step "Preflight"
if [ -z "$ROOT_PREFIX" ] && [ "$(id -u)" -ne 0 ]; then die "run as root: sudo ./install-robot.sh"; fi
if [ -z "$ROOT_PREFIX" ] && ! id "$ROBOT_USER" >/dev/null 2>&1; then
  die "user '$ROBOT_USER' does not exist. The Greengrass recipes and services in this repo run as 'jetson'."
fi
log "  account $ACCOUNT_ID  region $REGION  thing $THING_NAME  backend $BACKEND_NAME  (bundle $(cat "$HERE/VERSION" 2>/dev/null || echo '?'))"
ARCH="$(uname -m)"
[ "$ARCH" = "aarch64" ] || warn "architecture is $ARCH; the reference robot (Jetson Orin Nano) is aarch64. Greengrass Lite will be fetched for $ARCH."
if [ -r /etc/os-release ] && ! grep -q 'VERSION_ID="22.04"' /etc/os-release; then
  warn "this is not Ubuntu 22.04 (the tested release); ROS 2 Humble and the GStreamer packages may differ."
fi

if [ "$SKIP_ROS_CHECK" -ne 1 ] && [ -z "$ROOT_PREFIX" ]; then
  [ -f /opt/ros/humble/setup.bash ] || die "ROS 2 Humble not found (/opt/ros/humble). Install it and the Yahboom M3Pro workspace first, or pass --skip-ros-check."
  # shellcheck disable=SC1091
  set +u; . /opt/ros/humble/setup.bash
  [ -f "$HOME_DIR/yahboomcar_ws/install/setup.bash" ] && . "$HOME_DIR/yahboomcar_ws/install/setup.bash"
  set -u
  python3 -c 'from arm_interface.srv import ArmKinemarics' 2>/dev/null \
    || die "the Python package 'arm_interface' (Yahboom arm kinematics) is not importable. Build/source $HOME_DIR/yahboomcar_ws first, or pass --skip-ros-check."
  log "  ROS 2 Humble and arm_interface found."
fi

if [ "$DRY_RUN" -ne 1 ] && [ "$ASSUME_YES" -ne 1 ]; then
  printf '\nThis will install packages, Greengrass Lite and services on this machine. Continue? [y/N] '
  read -r ans
  case "$ans" in y|Y|yes|YES) ;; *) die "cancelled." ;; esac
fi

# ---- 1. clock ----------------------------------------------------------------
step "1/9 Clock sync"
log "  (TLS to AWS fails with a wrong clock; the Orin has no battery-backed RTC)"
run timedatectl set-ntp true || warn "could not enable NTP via timedatectl"
run systemctl enable systemd-time-wait-sync.service || true

# ---- 2. packages -------------------------------------------------------------
step "2/9 OS and Python packages"
if [ "$SKIP_APT" -eq 1 ]; then
  log "  skipped (--skip-apt)"
else
  run apt-get update
  # Required: the install fails if any of these is unavailable.
  run apt-get install -y --no-install-recommends \
    curl unzip zip ca-certificates python3-pip python3-yaml python3-gi gir1.2-gstreamer-1.0 \
    gir1.2-gst-plugins-base-1.0 gir1.2-gst-plugins-bad-1.0 \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
    gstreamer1.0-plugins-ugly gstreamer1.0-nice espeak-ng pulseaudio-utils alsa-utils v4l-utils \
    logrotate rsyslog
  # Optional: present on ROS images, not worth failing for.
  for pkg in ros-humble-tf-transformations python3-transforms3d python3-opencv python3-numpy; do
    run apt-get install -y --no-install-recommends "$pkg" || warn "optional package $pkg not installed"
  done
  # pip: exact pins. numpy/OpenCV come from apt/ROS and are left alone.
  run python3 -m pip install --no-input websockets==16.1.1 boto3==1.44.18 paho-mqtt==2.2.0 \
    pyyaml==6.0.4 psutil==7.2.2 requests==2.34.2
fi

# ---- 3. Greengrass Lite ------------------------------------------------------
step "3/9 Greengrass Lite"
GG_INSTALLED=0
if [ "$SKIP_GG" -eq 1 ]; then
  log "  skipped (--skip-greengrass)"
elif command -v ggl-cli >/dev/null 2>&1 || [ -f "$ETC/greengrass/config.yaml" ]; then
  log "  Greengrass Lite is already installed; leaving it as is."
  GG_INSTALLED=1
else
  GGL_ARCH="arm64"; [ "$ARCH" = "x86_64" ] && GGL_ARCH="x86-64"; [ "$ARCH" = "armv7l" ] && GGL_ARCH="armv7"
  ASSET="aws-greengrass-lite-deb-${GGL_ARCH}.zip"
  URL="https://github.com/aws-greengrass/aws-greengrass-lite/releases/download/$GGL_VERSION/$ASSET"
  if [ -z "$GGL_SHA256" ]; then
    [ "$GGL_VERSION" = "$GGL_PINNED_VERSION" ] || die "--ggl-version $GGL_VERSION needs --ggl-sha256 (the tested release is $GGL_PINNED_VERSION)."
    v="GGL_SHA256_${GGL_ARCH//-/_}"; GGL_SHA256="${!v:-}"
    [ -n "$GGL_SHA256" ] || die "no pinned Greengrass Lite checksum for $GGL_ARCH; pass --ggl-sha256."
  fi
  log "  package: $URL (sha256 $GGL_SHA256)"
  if [ "$DRY_RUN" -eq 1 ]; then
    log "   [dry-run] download, unzip, add the connection kit as the only .zip beside the installer, run install-greengrass-lite.sh"
    GG_INSTALLED=1   # so the later steps (symlink conversion, components) are previewed too
  else
    GGTMP="$(mktemp -d)"; trap 'rm -rf "$GGTMP"' EXIT
    curl -fL --retry 3 -o "$GGTMP/ggl.zip" "$URL" || die "could not download Greengrass Lite from $URL"
    echo "$GGL_SHA256  $GGTMP/ggl.zip" | sha256sum -c --quiet - \
      || die "Greengrass Lite package checksum mismatch ($URL); not installing it."
    mkdir -p "$GGTMP/pkg"
    unzip -q "$GGTMP/ggl.zip" -d "$GGTMP/pkg"
    # The Greengrass Lite installer wants exactly ONE .zip beside it: the connection kit.
    # The package script auto-detects a kit only when its name matches *connectionKit*.zip, and it
    # refuses to guess when there is more than one candidate: pass both files explicitly.
    ( cd "$HERE/kit" && zip -q "$GGTMP/pkg/connectionKit.zip" config.yaml device.pem.crt private.pem.key AmazonRootCA1.pem )
    GGL_DEB="$(cd "$GGTMP/pkg" && ls aws-greengrass-lite-*.deb 2>/dev/null | head -1)"
    [ -n "$GGL_DEB" ] || die "no aws-greengrass-lite-*.deb in the downloaded package ($URL)."
    chmod +x "$GGTMP/pkg/install-greengrass-lite.sh"
    ( cd "$GGTMP/pkg" && ./install-greengrass-lite.sh -p "$GGL_DEB" -k connectionKit.zip )
    GG_INSTALLED=1
  fi
fi

# ---- 4. backend layout -------------------------------------------------------
step "4/9 Backend layout (/etc/auto-heal)"
BS="$HERE/edge/backend-switch"
run mkdir -p "$ETC/auto-heal/backends" "$LOCAL_BIN"
for f in backend_config.sh backend_config.py switch-backend.sh provision-backend.sh setup-greengrass-symlink.sh; do
  install_file 755 "$BS/$f" "$ETC/auto-heal/$f"
done
for f in switch-backend.sh provision-backend.sh setup-greengrass-symlink.sh; do
  run ln -sf "$ETC/auto-heal/$f" "$LOCAL_BIN/$f"
done
BACKEND_DIR="$ETC/auto-heal/backends/$BACKEND_NAME"
if [ -d "$BACKEND_DIR" ]; then
  log "  backend '$BACKEND_NAME' already provisioned; keeping it."
else
  if [ "$DRY_RUN" -eq 1 ]; then
    log "   [dry-run] provision-backend.sh $BACKEND_NAME <kit.zip> $REGION $KVS_STREAM_NAME $KVS_CHANNEL_NAME $SSM_TURN_PARAM"
  else
    KITZIP="$(mktemp -d)/connection-kit.zip"
    ( cd "$HERE/kit" && zip -q "$KITZIP" config.yaml device.pem.crt private.pem.key AmazonRootCA1.pem )
    "$ETC/auto-heal/provision-backend.sh" "$BACKEND_NAME" "$KITZIP" "$REGION" \
      "$KVS_STREAM_NAME" "$KVS_CHANNEL_NAME" "$SSM_TURN_PARAM"
    rm -f "$KITZIP"
  fi
fi
# The Greengrass core daemons run as an unprivileged user (ggcore) and the edge services as jetson:
# every file of the backend must be readable by them (a root-only config.yaml makes iotcored
# crash-loop). Directories 755 and files 644, except the device private key: 0640 and group
# auto-heal-iot, which holds only ggcore and jetson (provision-backend.sh creates it).
fix_backend_perms() {
  if [ "$DRY_RUN" -eq 1 ]; then log "   [dry-run] chmod 755 dirs / 644 files (640 private key) under $BACKEND_DIR/greengrass"; return 0; fi
  [ -d "$BACKEND_DIR/greengrass" ] || return 0
  find "$BACKEND_DIR/greengrass" -type d -exec chmod 755 {} +
  find "$BACKEND_DIR/greengrass" -type f ! -name private.pem.key -exec chmod 644 {} +
  local key="$BACKEND_DIR/greengrass/private.pem.key" grp="${AUTO_HEAL_KEY_GROUP:-auto-heal-iot}"
  [ -f "$key" ] || return 0
  getent group "$grp" >/dev/null || groupadd --system "$grp"
  for u in "${GG_USER:-ggcore}" "$ROBOT_USER"; do
    if id "$u" >/dev/null 2>&1; then usermod -aG "$grp" "$u"
    else warn "user '$u' does not exist yet, so it cannot read the device key; once it does: sudo usermod -aG $grp $u"
    fi
  done
  chown "root:$grp" "$key"
  chmod 640 "$key"
}
fix_backend_perms
if [ ! -L "$ETC/auto-heal/active" ]; then
  run ln -sfn "$BACKEND_DIR" "$ETC/auto-heal/active"
fi
if [ "$GG_INSTALLED" -eq 1 ] && [ ! -L "$ETC/greengrass" ] && [ -d "$ETC/greengrass" ]; then
  log "  converting /etc/greengrass into a symlink to the active backend (one time)"
  svc stop greengrass-lite.target || true
  run "$ETC/auto-heal/setup-greengrass-symlink.sh"
fi
fix_backend_perms   # the symlink conversion copies files in from /etc/greengrass: re-apply the modes
if [ "$GG_INSTALLED" -eq 1 ]; then
  run "$ETC/auto-heal/switch-backend.sh" "$BACKEND_NAME" || warn "switch-backend.sh reported a problem; check: sudo switch-backend.sh --status"
fi

# ---- 5. robot software -------------------------------------------------------
step "5/9 Robot software"
run mkdir -p "$HOME_DIR/webrtc" "$LOG_DIR"
for f in gst_webrtc_master.py robot_safety.py requirements.txt drive_calibrate.py frame_push.py; do
  [ -f "$HERE/edge/webrtc/$f" ] && install_file 755 "$HERE/edge/webrtc/$f" "$HOME_DIR/webrtc/$f"
done
install_file 755 "$HERE/edge/setup/start_webrtc_master.sh" "$HOME_DIR/webrtc/start_webrtc_master.sh"
if [ "$WITH_VERIFYCAM" -eq 1 ]; then
  run mkdir -p "$HOME_DIR/verifycam"
  install_file 755 "$HERE/edge/verifycam/verifycam_stream.sh" "$HOME_DIR/verifycam/verifycam_stream.sh"
fi
if [ "$WITH_VOICE" -eq 1 ]; then
  run mkdir -p "$HOME_DIR/voice"
  install_file 755 "$HERE/edge/voice/voice_command.py" "$HOME_DIR/voice/voice_command.py"
fi
# Greengrass components (recipes + artifacts), deployed in step 7.
run mkdir -p "$HOME_DIR/gg_components"
if [ "$DRY_RUN" -eq 1 ]; then
  log "   [dry-run] copy edge/recipes and edge/artifacts -> $HOME_DIR/gg_components"
else
  rm -rf "$HOME_DIR/gg_components/recipes" "$HOME_DIR/gg_components/artifacts"
  cp -R "$HERE/edge/recipes" "$HERE/edge/artifacts" "$HOME_DIR/gg_components/"
fi
# Log hygiene: rotation for our logs, and the Greengrass Lite DEBUG-noise filter for syslog.
write_file 644 "$ETC/logrotate.d/auto-heal" <<'EOF'
/var/log/auto-heal/*.log {
    size 10M
    rotate 2
    compress
    missingok
    notifempty
    copytruncate
}
EOF
if [ -f "$HERE/edge/system/rsyslog/10-greengrass-lite-debug.conf" ]; then
  install_file 644 "$HERE/edge/system/rsyslog/10-greengrass-lite-debug.conf" "$ETC/rsyslog.d/10-greengrass-lite-debug.conf"
  svc restart rsyslog || true
fi
own -R "$HOME_DIR/webrtc" ; own -R "$HOME_DIR/gg_components"; own -R "$LOG_DIR"
[ -d "$HOME_DIR/verifycam" ] && own -R "$HOME_DIR/verifycam"
[ -d "$HOME_DIR/voice" ] && own -R "$HOME_DIR/voice"
log "  note: drive calibration is robot specific. Until you run edge/webrtc/drive_calibrate.py the"
log "        robot uses uncalibrated defaults (a missing /etc/auto-heal/drive_calibration.json is fine)."

# ---- 6. SSM ------------------------------------------------------------------
step "6/9 Systems Manager (SSM) registration -> account $ACCOUNT_ID, $REGION"
SSM_KEY="$ROOT_PREFIX/var/lib/amazon/ssm/Vault/Store/RegistrationKey"
SSM_SENTINEL="$ETC/auto-heal/ssm-registered"
SSM_SNAP=0
if command -v snap >/dev/null 2>&1 && snap list amazon-ssm-agent >/dev/null 2>&1; then SSM_SNAP=1; fi
if [ "$SKIP_SSM" -eq 1 ]; then
  log "  skipped (--skip-ssm)"
elif [ -z "${SSM_ACTIVATION_ID:-}" ] || [ -z "${SSM_ACTIVATION_CODE:-}" ]; then
  log "  this bundle has no SSM activation (built with --no-ssm); skipping."
elif [ -f "$SSM_SENTINEL" ] && grep -q "^region=$REGION\$" "$SSM_SENTINEL" && grep -q "^account=$ACCOUNT_ID\$" "$SSM_SENTINEL"; then
  log "  already registered with SSM for account $ACCOUNT_ID / $REGION (see $SSM_SENTINEL); leaving it."
elif [ -s "$SSM_KEY" ] && [ ! -f "$SSM_SENTINEL" ]; then
  log "  this machine is already registered with SSM (by something else); leaving it. To move it to this"
  log "  account/region: sudo amazon-ssm-agent -register -clear, then re-run this installer."
else
  # Ubuntu server images ship the agent as a snap; other images use the .deb.
  if [ "$SSM_SNAP" -eq 1 ]; then
    SSM_BIN="/snap/amazon-ssm-agent/current/amazon-ssm-agent"
    log "  SSM agent: snap"
    run snap stop amazon-ssm-agent || true
  else
    SSM_BIN="amazon-ssm-agent"
    if ! command -v amazon-ssm-agent >/dev/null 2>&1; then
      SSM_ARCH="arm64"; [ "$ARCH" = "x86_64" ] && SSM_ARCH="amd64"
      SSM_URL="https://s3.${REGION}.amazonaws.com/amazon-ssm-${REGION}/${SSM_AGENT_VERSION}/debian_${SSM_ARCH}/amazon-ssm-agent.deb"
      log "  SSM agent: installing $SSM_AGENT_VERSION from $SSM_URL (GPG-verified)"
      if [ "$DRY_RUN" -eq 1 ]; then
        log "   [dry-run] download, gpg --verify, dpkg -i"
      else
        SSMTMP="$(mktemp -d)"
        curl -fL --retry 3 -o "$SSMTMP/amazon-ssm-agent.deb" "$SSM_URL" \
          && curl -fL --retry 3 -o "$SSMTMP/amazon-ssm-agent.deb.sig" "$SSM_URL.sig" \
          || die "could not download the SSM agent from $SSM_URL"
        command -v gpg >/dev/null 2>&1 || run apt-get install -y --no-install-recommends gnupg
        mkdir -m 700 "$SSMTMP/gnupg"
        gpg --homedir "$SSMTMP/gnupg" --quiet --import "$HERE/edge/setup/amazon-ssm-agent.gpg"
        # The bundled key expires 2027-11-25; after that, refresh it from the AWS SSM
        # "Verifying the signature of SSM Agent" page and update the fingerprint above.
        KEY_FPRS="$(gpg --homedir "$SSMTMP/gnupg" --with-colons --fingerprint)"
        case "$KEY_FPRS" in *"fpr:::::::::${SSM_SIGNER_FINGERPRINT}:"*) ;;
          *) rm -rf "$SSMTMP"; die "the SSM agent signing key in the bundle does not have the expected fingerprint." ;;
        esac
        SIG_STATUS="$(gpg --homedir "$SSMTMP/gnupg" --status-fd 1 --verify "$SSMTMP/amazon-ssm-agent.deb.sig" "$SSMTMP/amazon-ssm-agent.deb" 2>/dev/null || true)"
        case "$SIG_STATUS" in *"[GNUPG:] VALIDSIG ${SSM_SIGNER_FINGERPRINT} "*) ;;
          *) rm -rf "$SSMTMP"; die "SSM agent signature check failed ($SSM_URL; if the signing key has expired, refresh edge/setup/amazon-ssm-agent.gpg); not installing it." ;;
        esac
        dpkg -i "$SSMTMP/amazon-ssm-agent.deb"; rm -rf "$SSMTMP"
      fi
    else
      log "  SSM agent: .deb"
    fi
    svc stop amazon-ssm-agent || true
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    log "   [dry-run] $SSM_BIN -register -code <hidden> -id $SSM_ACTIVATION_ID -region $REGION"
  else
    "$SSM_BIN" -register -code "$SSM_ACTIVATION_CODE" -id "$SSM_ACTIVATION_ID" -region "$REGION" \
      || die "SSM registration failed (activation expired or already used?). Re-run scripts/register-robot.sh --force for a fresh bundle."
    mkdir -p "$ETC/auto-heal"
    printf 'account=%s\nregion=%s\nthing=%s\nactivation=%s\n' "$ACCOUNT_ID" "$REGION" "$THING_NAME" "$SSM_ACTIVATION_ID" > "$SSM_SENTINEL"
  fi
  if [ "$SSM_SNAP" -eq 1 ]; then
    run snap start --enable amazon-ssm-agent
  else
    svc enable amazon-ssm-agent
    svc restart amazon-ssm-agent
  fi
  log "  registered. Within ~1 minute the robot appears as a managed instance (mi-...) named '$THING_NAME' in $REGION."
fi

# ---- 7. Greengrass components -----------------------------------------------
step "7/9 Greengrass components"
if [ "$GG_INSTALLED" -ne 1 ]; then
  log "  skipped (Greengrass Lite not installed by this run)"
elif ! command -v ggl-cli >/dev/null 2>&1 && [ "$DRY_RUN" -ne 1 ]; then
  warn "ggl-cli not found; deploy the components manually (see README-ROBOT.md)."
else
  if [ "$DRY_RUN" -ne 1 ]; then
    for _ in $(seq 1 30); do [ -S "$ROOT_PREFIX/var/lib/greengrass/gg-ipc.socket" ] && break; sleep 1; done
  fi
  # ggl-cli deploy REPLACES the local component set: always list every component.
  run ggl-cli deploy --recipe-dir "$HOME_DIR/gg_components/recipes" --artifacts-dir "$HOME_DIR/gg_components/artifacts" \
    --add-component com.autoheal.RosMqttBridge=1.0.0 \
    --add-component com.autoheal.SystemHealthMonitor=1.0.0 \
    --add-component com.autoheal.LogForwarder=1.1.0 \
    --add-component com.autoheal.KvsStreamer=1.0.0
fi

# ---- 8. systemd services -----------------------------------------------------
step "8/9 systemd services"
install_unit() { # install_unit <name> <source>
  local name="$1" src="$2" dest="$UNIT_DIR/$1"
  if [ -f "$dest" ] && [ "$FORCE_UNITS" -ne 1 ]; then
    log "  $name already exists; keeping it (use --force-units to replace)."
  else
    install_file 644 "$src" "$dest"
  fi
}
install_unit gst-webrtc-master.service "$HERE/edge/setup/gst-webrtc-master.service"
UNITS="gst-webrtc-master.service"
if [ "$WITH_VERIFYCAM" -eq 1 ]; then
  install_unit auto-heal-verifycam.service "$HERE/edge/verifycam/auto-heal-verifycam.service"
  UNITS="$UNITS auto-heal-verifycam.service"
fi
if [ "$WITH_VOICE" -eq 1 ]; then
  install_unit auto-heal-voice.service "$HERE/edge/voice/auto-heal-voice.service"
  log "  voice: the unit is installed but NOT enabled. It needs the SenseVoiceSmall model in"
  log "         $HOME_DIR/MODELS/asr/SenseVoiceSmall and: pip3 install funasr==1.4.29 torch==2.14.1 webrtcvad==2.0.10 (see README-ROBOT.md)."
fi
svc daemon-reload
for u in $UNITS; do svc enable "$u"; svc restart "$u"; done

# ---- 9. kvssink --------------------------------------------------------------
step "9/9 KVS GStreamer sink (kvssink)"
if [ "$DRY_RUN" -ne 1 ] && command -v gst-inspect-1.0 >/dev/null 2>&1 && gst-inspect-1.0 kvssink >/dev/null 2>&1; then
  log "  kvssink is already available."
elif [ "$BUILD_KVSSINK" -ne 1 ]; then
  log "  kvssink not built (it is needed by the KVS streamer and the side camera)."
  log "  Build it with:  sudo ./install-robot.sh --build-kvssink   (30+ minutes on the Orin)"
else
  run apt-get install -y cmake g++ git libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
    libcurl4-openssl-dev libssl-dev liblog4cplus-dev
  if [ "$DRY_RUN" -eq 1 ]; then
    log "   [dry-run] git clone amazon-kinesis-video-streams-producer-sdk-cpp $KVS_SDK_TAG (commit $KVS_SDK_COMMIT); cmake -DBUILD_GSTREAMER_PLUGIN=ON; make; install libgstkvssink.so"
  else
    KTMP="$(mktemp -d)"
    git clone --depth 1 --branch "$KVS_SDK_TAG" https://github.com/awslabs/amazon-kinesis-video-streams-producer-sdk-cpp.git "$KTMP/kvs-sdk"
    [ "$(git -C "$KTMP/kvs-sdk" rev-parse HEAD)" = "$KVS_SDK_COMMIT" ] \
      || die "KVS producer SDK $KVS_SDK_TAG does not resolve to the pinned commit $KVS_SDK_COMMIT; not building it."
    mkdir -p "$KTMP/kvs-sdk/build"
    ( cd "$KTMP/kvs-sdk/build" && cmake .. -DBUILD_GSTREAMER_PLUGIN=ON && make -j"$(nproc)" )
    PLUGDIR="$(pkg-config --variable=pluginsdir gstreamer-1.0 2>/dev/null || echo /usr/lib/aarch64-linux-gnu/gstreamer-1.0)"
    cp "$KTMP/kvs-sdk/build/libgstkvssink.so" "$PLUGDIR/" && ldconfig
    rm -rf "$KTMP"
    gst-inspect-1.0 kvssink >/dev/null 2>&1 && log "  kvssink installed." || warn "kvssink built but gst-inspect cannot load it."
  fi
fi

cat <<EOF

============================================================================
 auto-heal robot setup finished ($( [ "$DRY_RUN" -eq 1 ] && echo "DRY RUN, nothing changed" || echo "done" ))
============================================================================
 Check:
   sudo switch-backend.sh --status        # backend, region, thing
   sudo ggl-cli status                    # Greengrass components
   systemctl status gst-webrtc-master
   tail -f /var/log/auto-heal/gst_webrtc_master.log
 From your computer (cloud side), confirm the robot reached SSM and the services run:
   scripts/verify-robot.sh --region $REGION
============================================================================
EOF
