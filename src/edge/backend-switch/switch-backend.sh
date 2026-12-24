#!/bin/bash
# auto-heal backend switcher — flips the robot between pre-provisioned cloud
# backends (different AWS account and/or region) by repointing two symlinks:
#
#   /etc/auto-heal/active   -> /etc/auto-heal/backends/<name>
#   /etc/greengrass         -> /etc/auto-heal/active/greengrass
#
# Every edge script resolves region/stream names from
# /etc/auto-heal/active/backend.env, and endpoint/cert/thing-name from
# /etc/greengrass/config.yaml (standard Greengrass path, now backend-scoped
# via the symlink). Switching backends is therefore just: stop services,
# flip the two symlinks, start services — no re-provisioning, no code edits.
#
# Prerequisite: each backend under /etc/auto-heal/backends/<name>/ must
# already be fully provisioned (see provision-backend.sh) before it can be
# selected here.
#
# Usage:
#   sudo switch-backend.sh <backend-name>
#   sudo switch-backend.sh --list
#   sudo switch-backend.sh --status

set -euo pipefail

AUTO_HEAL_ROOT="/etc/auto-heal"
BACKENDS_DIR="${AUTO_HEAL_ROOT}/backends"
ACTIVE_LINK="${AUTO_HEAL_ROOT}/active"
GG_LINK="/etc/greengrass"
# Greengrass Lite's config DB (ggconfigd ingests /etc/greengrass config into this
# on first boot and caches it; it is cleared on every backend switch so the new
# backend's config.yaml is re-ingested). Overridable for a non-default rootPath.
GG_CONFIG_DB="${GG_CONFIG_DB:-/var/lib/greengrass/config.db}"

# Greengrass Lite's own core daemons (IoT MQTT proxy, credential provider,
# deployment processor, etc.) read /etc/greengrass/config.yaml and the device
# cert/key at THEIR OWN startup and hold long-lived MQTT/TLS connections built
# from it. If these are left running across a symlink flip, they keep using
# the OLD identity in memory even though /etc/greengrass now points at the
# new backend — a real account/region switch would silently keep talking to
# the previous backend's IoT Core until these are restarted too. They must be
# stopped/started around the symlink flip, same as the edge components.
GREENGRASS_CORE_SERVICES=(
  "ggl.core.iotcored.service"
  "ggl.core.tesd.service"
  "ggl.core.ggipcd.service"
  "ggl.core.ggdeploymentd.service"
  "ggl.core.gghealthd.service"
  "ggl.core.ggconfigd.service"
  "ggl.core.ggpubsubd.service"
  "ggl.core.gg-fleet-statusd.service"
)

SERVICES=(
  "ggl.com.autoheal.RosMqttBridge.service"
  "ggl.com.autoheal.KvsStreamer.service"
  "ggl.com.autoheal.SystemHealthMonitor.service"
  # Forwards gst_webrtc_master logs over MQTT with the backend's identity.
  "ggl.com.autoheal.LogForwarder.service"
  "gst-webrtc-master.service"
  "auto-heal-verifycam.service"
  # Voice commands publish over MQTT with the backend's identity resolved at start.
  "auto-heal-voice.service"
)

usage() {
  echo "Usage: $0 <backend-name> | --list | --status" >&2
  exit 1
}

require_root() {
  if [ "$(id -u)" -ne 0 ]; then
    echo "This script must be run as root (sudo)." >&2
    exit 1
  fi
}

list_backends() {
  echo "Provisioned backends:"
  if [ ! -d "$BACKENDS_DIR" ]; then
    echo "  (none — $BACKENDS_DIR does not exist)"
    return
  fi
  local current=""
  if [ -L "$ACTIVE_LINK" ]; then
    current="$(basename "$(readlink -f "$ACTIVE_LINK")")"
  fi
  for d in "$BACKENDS_DIR"/*/; do
    [ -d "$d" ] || continue
    local name
    name="$(basename "$d")"
    local marker=""
    [ "$name" = "$current" ] && marker="  <-- active"
    echo "  - $name$marker"
  done
}

show_status() {
  if [ ! -L "$ACTIVE_LINK" ]; then
    echo "No active backend set ($ACTIVE_LINK is not a symlink)."
    return
  fi
  local target
  target="$(readlink -f "$ACTIVE_LINK")"
  echo "Active backend: $(basename "$target")"
  if [ -f "$target/backend.env" ]; then
    echo "--- backend.env ---"
    cat "$target/backend.env"
  fi
  if [ -f "$GG_LINK/config.yaml" ]; then
    echo "--- greengrass thing ---"
    grep -E 'thingName|iotDataEndpoint|iotCredEndpoint|iotRoleAlias' "$GG_LINK/config.yaml" || true
  fi
}

stop_services() {
  echo "Stopping edge services..."
  for svc in "${SERVICES[@]}"; do
    systemctl stop "$svc" 2>/dev/null || true
  done
  echo "Stopping Greengrass core daemons (so they drop the old identity)..."
  for svc in "${GREENGRASS_CORE_SERVICES[@]}"; do
    systemctl stop "$svc" 2>/dev/null || true
  done
  # Stop the socket-activation units too, so systemd removes the socket files.
  # Otherwise a daemon whose .socket unit is not handing it an fd falls back to
  # creating the socket itself, cannot unlink the stale file in root-owned
  # /run/greengrass (it runs as ggcore) and exits: "Failed to unlink server
  # socket: 13".
  for sock in $(gg_socket_units); do
    systemctl stop "$sock" 2>/dev/null || true
  done
}

# All Greengrass Lite socket-activation units installed on this host.
gg_socket_units() {
  systemctl list-unit-files 'ggl.*.socket' --no-legend 2>/dev/null | awk '{print $1}'
}

start_services() {
  # A daemon that crash-loops (e.g. an unreadable cert during a bad switch) hits
  # its StartLimitBurst; systemd then marks it AND its .socket unit failed
  # (service-start-limit-hit) and refuses to start either until reset. Clear that
  # state for every Greengrass core unit before starting, so a retried switch
  # recovers without manual reset-failed.
  echo "Resetting failed state on Greengrass core units..."
  for svc in "${GREENGRASS_CORE_SERVICES[@]}"; do
    systemctl reset-failed "$svc" 2>/dev/null || true
  done
  for sock in $(gg_socket_units); do
    systemctl reset-failed "$sock" 2>/dev/null || true
  done

  echo "Starting Greengrass socket units..."
  for sock in $(gg_socket_units); do
    systemctl start "$sock" 2>/dev/null || echo "  WARNING: could not start $sock"
  done

  echo "Starting Greengrass core daemons..."
  for svc in "${GREENGRASS_CORE_SERVICES[@]}"; do
    systemctl start "$svc" 2>/dev/null || echo "  (skipped $svc — not installed on this host)"
  done

  # The Greengrass components (RosMqttBridge, SystemHealthMonitor, …) authenticate
  # to the Nucleus over its IPC socket and fail hard if they start before it
  # exists ("Failed to connect to GG-IPC socket … Start request repeated too
  # quickly"), which then leaves them dead after a switch. Wait for the socket
  # (and reset any failed state from the restart) before starting the components,
  # so a switch brings the digital-twin / telemetry back up with no manual poke.
  local ipc="/var/lib/greengrass/gg-ipc.socket"
  echo "Waiting for the Greengrass Nucleus IPC socket ($ipc) ..."
  for _ in $(seq 1 30); do
    [ -S "$ipc" ] && break
    sleep 1
  done
  [ -S "$ipc" ] && echo "  IPC socket is up." || echo "  WARNING: IPC socket not up after 30s; components may need a retry."

  echo "Starting edge + component services..."
  for svc in "${SERVICES[@]}"; do
    systemctl reset-failed "$svc" 2>/dev/null || true
    systemctl start "$svc" 2>/dev/null || echo "  (skipped $svc — not installed on this host)"
  done
}

switch_to() {
  local name="$1"
  local target="${BACKENDS_DIR}/${name}"

  if [ ! -d "$target" ]; then
    echo "Backend '$name' not found under $BACKENDS_DIR." >&2
    list_backends
    exit 1
  fi
  if [ ! -f "$target/backend.env" ]; then
    echo "Backend '$name' is missing backend.env — not fully provisioned." >&2
    exit 1
  fi
  if [ ! -d "$target/greengrass" ] || [ ! -f "$target/greengrass/config.yaml" ]; then
    echo "Backend '$name' is missing greengrass/config.yaml — not fully provisioned." >&2
    exit 1
  fi

  stop_services

  echo "Repointing ${ACTIVE_LINK} -> ${target}"
  ln -sfn "$target" "$ACTIVE_LINK"

  # Option B: /etc/greengrass is a SYMLINK into the active backend. Flip it.
  # If it is still a real directory, the one-time re-layout has not been run —
  # fail loudly rather than silently create a useless nested symlink inside it.
  if [ -e "$GG_LINK" ] && [ ! -L "$GG_LINK" ]; then
    echo "ERROR: $GG_LINK is a real directory, not a symlink." >&2
    echo "Run the one-time re-layout first: sudo setup-greengrass-symlink.sh" >&2
    exit 1
  fi
  echo "Repointing ${GG_LINK} -> ${ACTIVE_LINK}/greengrass"
  ln -sfn "${ACTIVE_LINK}/greengrass" "$GG_LINK"

  # Greengrass Lite's ggconfigd ingests /etc/greengrass config into its own
  # database (config.db) on first boot and does NOT re-read the files on restart.
  # So flipping the symlink is not enough — the cached DB must be cleared so the
  # new backend's config.yaml (identity + region + endpoints) is re-ingested on
  # the next ggconfigd start. The device-local config.d/greengrass-lite.yaml is
  # preserved (it lives in each backend's greengrass/ dir, identical across them).
  reset_gg_config_db

  start_services

  echo ""
  echo "Switched to backend: $name"
  show_status
}

reset_gg_config_db() {
  echo "Resetting Greengrass Lite config DB so the new backend config is re-ingested..."
  for f in "$GG_CONFIG_DB" "$GG_CONFIG_DB.backup"; do
    if [ -f "$f" ]; then
      rm -f "$f" && echo "  removed $f"
    fi
  done
}

main() {
  if [ $# -lt 1 ]; then
    usage
  fi

  case "$1" in
    --list)
      list_backends
      ;;
    --status)
      show_status
      ;;
    -h|--help)
      usage
      ;;
    *)
      require_root
      switch_to "$1"
      ;;
  esac
}

main "$@"
