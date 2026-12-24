#!/usr/bin/env bash
# =============================================================================
# auto-heal: confirm a robot reached the cloud backend.
#
# Checks, from your computer, that the robot is registered with Systems Manager (SSM)
# in the deployment's account + region and, through SSM, reports the state of the
# robot's services. Read-only: it runs only status commands on the robot.
#
# Usage:
#   scripts/verify-robot.sh --region <region> [--profile <p>] [--thing-name <name>]
#                           [--wait <seconds>] [--no-commands]
#
#   --thing-name   the robot's Thing name (default: SSM /auto-heal/robot/thing-name).
#                  The SSM activation names the managed instance after it.
#   --wait         keep polling for up to N seconds until the robot is Online (default 0)
#   --no-commands  only check registration, do not run status commands on the robot
#
# Exit status: 0 = robot is Online in SSM; 1 = not registered / not online.
# =============================================================================
set -euo pipefail

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
PROFILE=""
THING_NAME=""
WAIT=0
RUN_COMMANDS=1

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-1}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --region)       REGION="${2:?}"; shift 2 ;;
    --profile)      PROFILE="${2:?}"; shift 2 ;;
    --thing-name)   THING_NAME="${2:?}"; shift 2 ;;
    --wait)         WAIT="${2:?}"; shift 2 ;;
    --no-commands)  RUN_COMMANDS=0; shift ;;
    -h|--help)      usage 0 ;;
    *)              printf 'unknown argument: %s\n' "$1" >&2; usage 1 ;;
  esac
done
[ -n "$REGION" ] || die "no region: pass --region <region>"
case "$WAIT" in ''|*[!0-9]*) die "--wait must be a number of seconds";; esac
command -v aws >/dev/null 2>&1 || die "aws CLI not found"

aws_() {
  if [ -n "$PROFILE" ]; then aws --profile "$PROFILE" --region "$REGION" "$@"
  else aws --region "$REGION" "$@"; fi
}

if [ -z "$THING_NAME" ]; then
  THING_NAME="$(aws_ ssm get-parameter --name /auto-heal/robot/thing-name --query Parameter.Value --output text 2>/dev/null || true)"
  [ -n "$THING_NAME" ] && [ "$THING_NAME" != "None" ] || die "could not read /auto-heal/robot/thing-name; pass --thing-name"
fi

echo "Looking for the robot '$THING_NAME' in SSM ($REGION) ..."
deadline=$(( $(date +%s) + WAIT ))
INSTANCE=""; PING=""
while :; do
  ROW="$(aws_ ssm describe-instance-information \
    --filters "Key=ResourceType,Values=ManagedInstance" \
    --query "InstanceInformationList[?Name=='$THING_NAME'] | [0].[InstanceId,PingStatus,LastPingDateTime,PlatformName,PlatformVersion,AgentVersion]" \
    --output text 2>/dev/null || true)"
  if [ -n "$ROW" ] && [ "$ROW" != "None" ]; then
    INSTANCE="$(printf '%s' "$ROW" | awk '{print $1}')"
    PING="$(printf '%s' "$ROW" | awk '{print $2}')"
    [ "$PING" = "Online" ] && break
  fi
  [ "$(date +%s)" -ge "$deadline" ] && break
  sleep 10
done

if [ -z "$INSTANCE" ]; then
  echo "NOT REGISTERED: no managed instance named '$THING_NAME' in $REGION."
  echo "  On the robot: sudo ./install-robot.sh (step 6 registers it); then re-run this (use --wait 120)."
  exit 1
fi
echo "  instance: $INSTANCE   ping: $PING"
printf '  %s\n' "$ROW"
if [ "$PING" != "Online" ]; then
  echo "NOT ONLINE: the robot registered but is not reporting. Is it powered and connected?"
  exit 1
fi

if [ "$RUN_COMMANDS" -eq 1 ]; then
  echo ""
  echo "Service status on the robot (via SSM, read-only):"
  STATUS_SCRIPT='
ssm=$(systemctl is-active amazon-ssm-agent 2>/dev/null)
[ "$ssm" = active ] || ssm=$(systemctl is-active snap.amazon-ssm-agent.amazon-ssm-agent 2>/dev/null)
printf "%-34s %s\n" amazon-ssm-agent "${ssm:-unknown}"
for u in gst-webrtc-master ggl.core.ggconfigd ggl.core.iotcored ggl.core.tesd ggl.core.ggdeploymentd \
         ggl.com.autoheal.RosMqttBridge ggl.com.autoheal.KvsStreamer ggl.com.autoheal.SystemHealthMonitor \
         ggl.com.autoheal.LogForwarder; do
  printf "%-34s %s\n" "$u" "$(systemctl is-active "$u" 2>&1 | head -1)"
done
echo
(switch-backend.sh --status 2>&1 || true) | head -12
'
  B64="$(printf '%s' "$STATUS_SCRIPT" | base64 | tr -d '\n')"
  CID="$(aws_ ssm send-command --instance-ids "$INSTANCE" --document-name AWS-RunShellScript \
    --parameters "commands=[\"echo $B64 | base64 -d | bash 2>&1\"]" \
    --query Command.CommandId --output text 2>/dev/null || true)"
  if [ -n "$CID" ] && [ "$CID" != "None" ]; then
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      sleep 3
      ST="$(aws_ ssm get-command-invocation --command-id "$CID" --instance-id "$INSTANCE" --query Status --output text 2>/dev/null || echo Pending)"
      case "$ST" in Success|Failed|Cancelled|TimedOut) break ;; esac
    done
    aws_ ssm get-command-invocation --command-id "$CID" --instance-id "$INSTANCE" \
      --query StandardOutputContent --output text 2>/dev/null | sed 's/^/  /'
  else
    echo "  (could not send the status command; the robot is Online but Run Command is unavailable)"
  fi
fi
echo ""
echo "OK: the robot is registered with SSM in $REGION and Online."
