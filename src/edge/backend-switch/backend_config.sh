# Shared shell helper — source this from any edge bash script to resolve the
# active auto-heal backend. Sets:
#   REGION, KVS_STREAM_NAME, KVS_CHANNEL_NAME, SSM_TURN_PARAM   (from backend.env)
#   IOT_CRED_ENDPOINT, ROLE_ALIAS, THING_NAME                   (from greengrass config.yaml,
#                                                                 which /etc/greengrass now
#                                                                 symlinks to the active backend)
#
# Usage:
#   source /etc/auto-heal/backend_config.sh   # (deployed alongside this file)
#
# Fails loudly (set -e friendly: returns non-zero) if no backend is active,
# rather than silently falling back to a stale hardcoded region/endpoint.

ACTIVE_BACKEND_ENV="/etc/auto-heal/active/backend.env"

if [ ! -f "$ACTIVE_BACKEND_ENV" ]; then
  echo "ERROR: no active auto-heal backend ($ACTIVE_BACKEND_ENV not found)." >&2
  echo "Run: sudo switch-backend.sh <backend-name>" >&2
  return 1 2>/dev/null || exit 1
fi

# shellcheck disable=SC1090
source "$ACTIVE_BACKEND_ENV"

if [ ! -f /etc/greengrass/config.yaml ]; then
  echo "ERROR: /etc/greengrass/config.yaml not found — is /etc/greengrass symlinked to the active backend?" >&2
  return 1 2>/dev/null || exit 1
fi

IOT_CRED_ENDPOINT=$(grep iotCredEndpoint /etc/greengrass/config.yaml | awk '{print $2}' | tr -d '"')
ROLE_ALIAS=$(grep iotRoleAlias /etc/greengrass/config.yaml | awk '{print $2}' | tr -d '"')
THING_NAME=$(grep thingName /etc/greengrass/config.yaml | awk '{print $2}' | tr -d '"')
