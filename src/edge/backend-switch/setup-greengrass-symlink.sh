#!/bin/bash
# auto-heal — ONE-TIME re-layout so /etc/greengrass is a SYMLINK into the active
# backend (Option B of the backend-switch design).
#
# Greengrass Lite installs /etc/greengrass as a REAL directory (config.yaml,
# config.d/, device certs). The backend switcher needs it to be a symlink into
# /etc/auto-heal/active/greengrass so a switch is a symlink flip + config-DB
# reset. This script performs that conversion safely and idempotently:
#
#   1. Verifies an active backend is selected (/etc/auto-heal/active -> backends/<name>).
#   2. Ensures that active backend's greengrass/ dir is a COMPLETE copy of the real
#      /etc/greengrass — including the device-local config.d/ (preserved across all
#      switches). If files are missing there, they are copied in from the live dir.
#   3. Backs up the real /etc/greengrass to /etc/greengrass.pre-symlink.<ts>,
#      removes it, and replaces it with: /etc/greengrass -> /etc/auto-heal/active/greengrass.
#
# After this runs once, `switch-backend.sh <name>` flips backends correctly.
# Re-running is a no-op if /etc/greengrass is already the symlink.
#
# Run as root on the robot. Stop Greengrass core first for a clean swap.

set -euo pipefail

AUTO_HEAL_ROOT="/etc/auto-heal"
ACTIVE_LINK="${AUTO_HEAL_ROOT}/active"
GG_LINK="/etc/greengrass"

[ "$(id -u)" -eq 0 ] || { echo "Must run as root." >&2; exit 1; }

if [ -L "$GG_LINK" ]; then
  echo "$GG_LINK is already a symlink -> $(readlink "$GG_LINK"). Nothing to do."
  exit 0
fi
if [ ! -d "$GG_LINK" ]; then
  echo "ERROR: $GG_LINK does not exist as a directory; unexpected layout." >&2
  exit 1
fi
if [ ! -L "$ACTIVE_LINK" ]; then
  echo "ERROR: no active backend selected ($ACTIVE_LINK is not a symlink)." >&2
  echo "Provision + select a backend first (provision-backend.sh / switch flip)." >&2
  exit 1
fi

ACTIVE_TARGET="$(readlink -f "$ACTIVE_LINK")"
ACTIVE_GG="${ACTIVE_TARGET}/greengrass"
echo "Active backend dir: $ACTIVE_TARGET"

mkdir -p "$ACTIVE_GG"

# Ensure the active backend's greengrass/ is a complete copy of the live dir.
# Copy any file/dir present in /etc/greengrass but missing in the backend
# (notably config.d/ and the certs), WITHOUT overwriting backend files that
# already exist (the backend's config.yaml is authoritative for its endpoints).
echo "Reconciling $ACTIVE_GG against the live $GG_LINK ..."
shopt -s dotglob
for item in "$GG_LINK"/*; do
  base="$(basename "$item")"
  # Skip the stray nested symlink a previous buggy switch may have created.
  [ "$base" = "greengrass" ] && continue
  if [ ! -e "$ACTIVE_GG/$base" ]; then
    echo "  + copying missing $base into the active backend"
    cp -a "$item" "$ACTIVE_GG/$base"
  else
    echo "  = $base already present in active backend (kept)"
  fi
done
shopt -u dotglob

# Back up and replace the real dir with a symlink.
TS="$(date +%Y%m%d%H%M%S)"
BACKUP="/etc/greengrass.pre-symlink.${TS}"
echo "Backing up real $GG_LINK -> $BACKUP"
mv "$GG_LINK" "$BACKUP"
ln -sfn "${ACTIVE_LINK}/greengrass" "$GG_LINK"

echo ""
echo "Done. $GG_LINK -> $(readlink "$GG_LINK")"
echo "Active backend greengrass/ contents:"
ls -la "$ACTIVE_GG" | sed 's/^/  /'
echo ""
echo "Backup of the original directory kept at: $BACKUP"
echo "You can now switch backends with: sudo switch-backend.sh <name>"
