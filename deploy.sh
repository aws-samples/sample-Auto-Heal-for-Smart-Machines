#!/usr/bin/env bash
# =============================================================================
# auto-heal: clean-install deployment of the whole cloud backend, plus the
# registration of your robot and its setup bundle.
#
#   ./deploy.sh                      # interactive: asks for account, region and options
#   ./deploy.sh --dry-run            # show every step; create nothing
#   ./deploy.sh --account 111122223333 --region us-east-1 --yes   # unattended
#
# What it deploys (the order matters, and this script handles the parts that normally
# break a clean install):
#   1  CDK bootstrap of the account/region (if needed)
#   2  network, shared storage, Greengrass IoT identity, IoT rules, status bus, KVS
#   3  knowledge base (OpenSearch Serverless)
#   4  viewer (Cognito, CloudFront, web app) -- first pass
#   5  WebRTC hosts (coturn + frame server), wired to the viewer with a shared secret
#   6  object detection + the AgentCore agent (builds its container image)
#   7  viewer -- final pass (frame path and chat WebSocket endpoint)
#   8  Cosmos 3 SageMaker endpoint (needs an NVIDIA NGC API key; builds + pushes the image)
#   9  training (episode bucket + verifier)
#  10  observability (alarms, dashboard, the SSM service role for the robot)
#  11  robot registration: IoT certificate, SSM activation, and the robot setup zip
#  12  optional: Isaac Sim and Cosmos Transfer GPU hosts (simulation)
#
# Re-running is safe: every step is idempotent. Use --from <phase> to resume.
# Phases: foundation kb viewer1 webrtc agent viewer2 cosmos3 training observability robot sim
#
# Options (anything not given is asked, unless --yes):
#   --account <id>         AWS account id (verified against your credentials)
#   --region <region>      region to deploy to
#   --profile <name>       AWS CLI profile
#   --robot-name <name>    IoT Thing name for the robot            (default auto-heal-robot)
#   --operator <user>      web viewer operator username            (default operator)
#   --vpc-id <id> --private-subnets <a,b> --azs <az1,az2>   use an existing VPC instead of creating one
#   --kb-standby <ENABLED|DISABLED>   OpenSearch standby replicas  (default DISABLED, ~half the idle cost)
#   --kb-admin-role-arn <arn>  an extra IAM role allowed to read/write the knowledge base (e.g. for seeding)
#   --kb-public-access     also expose the knowledge base on its public TLS endpoint (default: VPC endpoint only)
#   --permissions-boundary <name>  attach this IAM policy as the permissions boundary of every role the
#                          stacks create (auto-heal-permissions-boundary from scripts/setup-deployment-iam.sh)
#   --cfn-exec-policy <arns> CloudFormation execution policies for the CDK bootstrap, comma-separated
#                            (the CfnExecutionPolicyArns output of scripts/setup-deployment-iam.sh).
#                          With it, an account that is not bootstrapped yet is an error: an administrator
#                          runs scripts/setup-deployment-iam.sh first. See docs/iam/README.md
#   --skip-cosmos3         do not deploy the Cosmos 3 GPU endpoint (the agent then cannot plan or detect)
#   --ngc-api-key-file <f> file holding the NVIDIA NGC API key (or set NGC_API_KEY)
#   --with-sim             also deploy the Isaac Sim + Cosmos Transfer GPU hosts
#   --admin-cidr <cidr>    allow DCV/SSH to the sim hosts from this CIDR only (default: none, use SSM)
#   --isaac-types <a,b>    Isaac Sim instance type pool, priority order (default g6.4xlarge,g6.8xlarge,...)
#   --cosmos-types <a,b>   Cosmos Transfer instance type pool, priority order (default g6e.4xlarge,...)
#                          (the sim hosts share the auto-heal VPC and launch in any of its AZs)
#   --devops-agent-space <id> [--devops-agent-region <r>] [--devops-event-channel <id>]
#   --embed-user-pool <id> --embed-client <id> --embed-origins <https://a,https://b> [--embed-region <r>]
#                          let ANOTHER app embed the viewer and sign its users in with that app's Cognito
#                          pool (off by default: every user of that pool then acts as the operator)
#   --frame-domain <name> --frame-cert-arn <arn>
#                          encrypt the CloudFront-to-frame-ALB hop with TLS: a domain name and an ACM
#                          certificate for it in --region (default: HTTP inside the VPC only)
#   --skip-robot           do not register a robot / build the bundle
#   --from <phase>         resume at a phase
#   --yes, -y              no prompts (needs --account and --region)
#   --dry-run              print the plan and commands, change nothing
#
# Needs: aws CLI, node 18+ and npm, python3, zip, curl, and Finch or Docker (the web app,
# the Lambda packages and the agent image are built in containers).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
IAC_DIR="$SCRIPT_DIR/IaC"
OUT_DIR="${DEPLOY_OUT_DIR:-$SCRIPT_DIR/dist}"   # robot zip + key pair file (overridable for tests)

# ---- defaults ----------------------------------------------------------------
ACCOUNT_ID=""; REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"; PROFILE=""
ROBOT_NAME=""; OPERATOR=""; VPC_ID=""; PRIVATE_SUBNETS=""; AZS=""
KB_STANDBY=""; SKIP_COSMOS3=-1; NGC_KEY_FILE=""; WITH_SIM=-1; ADMIN_CIDR="__ask__"
DEVOPS_SPACE=""; DEVOPS_REGION=""; DEVOPS_CHANNEL=""
EMBED_POOL=""; EMBED_CLIENT=""; EMBED_ORIGINS=""; EMBED_REGION=""
PERMISSIONS_BOUNDARY=""; CFN_EXEC_POLICY=""
FRAME_DOMAIN=""; FRAME_CERT_ARN=""; KB_ADMIN_ROLE_ARN=""; KB_PUBLIC_ACCESS=0
SKIP_ROBOT=0; FROM_PHASE=""; ASSUME_YES=0; DRY_RUN=0
ISAAC_TYPES=""; COSMOS_TYPES=""
# Default sim capacity pools. Keep in sync with ISAAC_SIM_DEFAULT_INSTANCE_TYPES and
# COSMOS_TRANSFER_DEFAULT_INSTANCE_TYPES in IaC/lib/*-stack.ts (the CDK app uses its own
# defaults; these are only used by the capacity preflight when no override is given).
ISAAC_TYPES_DEFAULT="g6.4xlarge,g6.8xlarge,g6e.4xlarge,g5.4xlarge,g6e.8xlarge"
COSMOS_TYPES_DEFAULT="g6e.4xlarge,g6e.8xlarge,g6e.2xlarge,g6e.12xlarge"
PHASES="foundation kb viewer1 webrtc agent viewer2 cosmos3 training observability robot sim"

WARNINGS=""
SUMMARY=""

# ---- output helpers ------------------------------------------------------------
if [ -t 1 ]; then B=$'\033[1m'; G=$'\033[0;32m'; Y=$'\033[1;33m'; C=$'\033[0;36m'; N=$'\033[0m'; else B=""; G=""; Y=""; C=""; N=""; fi
log()   { printf '%s\n' "$*"; }
step()  { printf '\n%s==> %s%s\n' "$C" "$*" "$N"; }
ok()    { printf '  %s✓%s %s\n' "$G" "$N" "$*"; }
warn()  { printf '  %sWARNING:%s %s\n' "$Y" "$N" "$*" >&2; WARNINGS="${WARNINGS}  - $*"$'\n'; }
die()   { printf '\n%sERROR:%s %s\n' "$Y" "$N" "$*" >&2; exit 1; }
note()  { SUMMARY="${SUMMARY}$*"$'\n'; }

usage() { sed -n '2,53p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-1}"; }

# ---- arguments ---------------------------------------------------------------
while [ $# -gt 0 ]; do
  case "$1" in
    --account)            ACCOUNT_ID="${2:?}"; shift 2 ;;
    --region)             REGION="${2:?}"; shift 2 ;;
    --profile)            PROFILE="${2:?}"; shift 2 ;;
    --robot-name)         ROBOT_NAME="${2:?}"; shift 2 ;;
    --operator)           OPERATOR="${2:?}"; shift 2 ;;
    --vpc-id)             VPC_ID="${2:?}"; shift 2 ;;
    --private-subnets)    PRIVATE_SUBNETS="${2:?}"; shift 2 ;;
    --azs)                AZS="${2:?}"; shift 2 ;;
    --kb-standby)         KB_STANDBY="${2:?}"; shift 2 ;;
    --kb-admin-role-arn)  KB_ADMIN_ROLE_ARN="${2:?}"; shift 2 ;;
    --kb-public-access)   KB_PUBLIC_ACCESS=1; shift ;;
    --skip-cosmos3)       SKIP_COSMOS3=1; shift ;;
    --ngc-api-key-file)   NGC_KEY_FILE="${2:?}"; shift 2 ;;
    --with-sim)           WITH_SIM=1; shift ;;
    --admin-cidr)         ADMIN_CIDR="${2:?}"; shift 2 ;;
    --isaac-types)        ISAAC_TYPES="${2:?}"; shift 2 ;;
    --cosmos-types)       COSMOS_TYPES="${2:?}"; shift 2 ;;
    --devops-agent-space) DEVOPS_SPACE="${2:?}"; shift 2 ;;
    --devops-agent-region) DEVOPS_REGION="${2:?}"; shift 2 ;;
    --devops-event-channel) DEVOPS_CHANNEL="${2:?}"; shift 2 ;;
    --embed-user-pool)    EMBED_POOL="${2:?}"; shift 2 ;;
    --embed-client)       EMBED_CLIENT="${2:?}"; shift 2 ;;
    --embed-origins)      EMBED_ORIGINS="${2:?}"; shift 2 ;;
    --embed-region)       EMBED_REGION="${2:?}"; shift 2 ;;
    --permissions-boundary) PERMISSIONS_BOUNDARY="${2:?}"; shift 2 ;;
    --cfn-exec-policy)    CFN_EXEC_POLICY="${2:?}"; shift 2 ;;
    --frame-domain)       FRAME_DOMAIN="${2:?}"; shift 2 ;;
    --frame-cert-arn)     FRAME_CERT_ARN="${2:?}"; shift 2 ;;
    --skip-robot)         SKIP_ROBOT=1; shift ;;
    --from)               FROM_PHASE="${2:?}"; shift 2 ;;
    --yes|-y)             ASSUME_YES=1; shift ;;
    --dry-run)            DRY_RUN=1; shift ;;
    -h|--help)            usage 0 ;;
    *)                    printf 'unknown option: %s\n\n' "$1" >&2; usage 1 ;;
  esac
done

# valid_type_list <flag> <a,b,c>: same rules as the CDK app (1-20 EC2 type names).
valid_type_list() {
  local flag="$1" list="$2" t n=0
  [ -n "$list" ] || die "$flag needs a comma-separated list of instance types."
  local IFS=','
  for t in $list; do
    n=$((n+1))
    printf '%s' "$t" | grep -Eq '^[a-z0-9]+\.[a-z0-9]+$' || die "$flag: '$t' is not an EC2 instance type name (e.g. g6e.4xlarge)."
  done
  [ "$n" -le 20 ] || die "$flag lists $n instance types; the maximum is 20."
}
[ -z "$ISAAC_TYPES" ]  || valid_type_list --isaac-types "$ISAAC_TYPES"
[ -z "$COSMOS_TYPES" ] || valid_type_list --cosmos-types "$COSMOS_TYPES"

if [ -n "$FROM_PHASE" ]; then
  case " $PHASES " in *" $FROM_PHASE "*) ;; *) die "unknown phase '$FROM_PHASE'. Phases: $PHASES" ;; esac
fi

INTERACTIVE=1
{ [ "$ASSUME_YES" -eq 1 ] || [ ! -t 0 ]; } && INTERACTIVE=0

# ---- prompts (bash 3.2 compatible) -------------------------------------------
# ask VAR "question" "default"
ask() {
  local var="$1" q="$2" def="${3:-}" ans=""
  if [ "$INTERACTIVE" -eq 1 ]; then
    if [ -n "$def" ]; then printf '%s [%s]: ' "$q" "$def"; else printf '%s: ' "$q"; fi
    read -r ans || true
  fi
  ans="${ans:-$def}"
  eval "$var=\"\$ans\""
}
# ask_yn "question" default(y|n)  -> returns 0 for yes
ask_yn() {
  local q="$1" def="${2:-n}" ans=""
  if [ "$INTERACTIVE" -eq 1 ]; then
    printf '%s [%s]: ' "$q" "$( [ "$def" = y ] && echo 'Y/n' || echo 'y/N' )"
    read -r ans || true
  fi
  ans="${ans:-$def}"
  case "$ans" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

# ---- command wrappers ----------------------------------------------------------
# aws_: ALWAYS pass --region (AWS CLI v1 ignores AWS_REGION).
aws_() { aws --region "$REGION" "$@"; }
# run: print the command; execute it unless this is a dry run.
run() {
  if [ "$DRY_RUN" -eq 1 ]; then printf '  [dry-run] %s\n' "$*"; return 0; fi
  "$@"
}
# stack_output <stack> <key>
stack_output() {
  aws_ cloudformation describe-stacks --stack-name "$1" \
    --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue" --output text 2>/dev/null | grep -v '^None$' || true
}
# phase_selected <phase>: honour --from
SEEN_FROM=0
phase_selected() {
  [ -z "$FROM_PHASE" ] && return 0
  [ "$SEEN_FROM" -eq 1 ] && return 0
  if [ "$1" = "$FROM_PHASE" ]; then SEEN_FROM=1; return 0; fi
  return 1
}

# ---- 0. preflight ---------------------------------------------------------------
preflight() {
  step "Preflight"
  local missing=""
  for t in aws node npm npx python3 zip curl; do
    command -v "$t" >/dev/null 2>&1 || missing="$missing $t"
  done
  [ -z "$missing" ] || die "missing tools:$missing"
  local nodemajor
  nodemajor="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
  [ "$nodemajor" -ge 18 ] || die "node 18 or newer is required (found $(node --version))."
  ok "aws, node $(node --version), npm, python3, zip, curl"

  # Container runtime for CDK asset bundling (web app, Lambda packages, agent image).
  CDK_DOCKER_CLI=""
  if command -v finch >/dev/null 2>&1; then
    CDK_DOCKER_CLI=finch
    if ! finch vm status 2>/dev/null | grep -qi running; then
      [ "$DRY_RUN" -eq 1 ] || die "Finch is installed but its VM is not running. Run: finch vm start   (first time: finch vm init)"
    fi
  elif command -v docker >/dev/null 2>&1; then
    CDK_DOCKER_CLI=docker
    if [ "$DRY_RUN" -ne 1 ] && ! docker info >/dev/null 2>&1; then die "Docker is installed but not running."; fi
  else
    [ "$DRY_RUN" -eq 1 ] || die "a container runtime is required (Finch or Docker): the web app, Lambda packages and agent image are built in containers."
    warn "no container runtime found (needed for a real deployment)."
  fi
  [ -z "$CDK_DOCKER_CLI" ] || ok "container runtime: $CDK_DOCKER_CLI"
  # The cdk docker client is selected with CDK_DOCKER. Finch has no keychain helper in
  # some shells, so give it an empty docker config for registry logins.
  if [ "$CDK_DOCKER_CLI" = finch ]; then
    export CDK_DOCKER=finch
    if [ -z "${DOCKER_CONFIG:-}" ]; then
      DOCKER_CONFIG="$(mktemp -d)"; echo '{}' > "$DOCKER_CONFIG/config.json"; export DOCKER_CONFIG
    fi
  fi
  [ "$(uname -m)" != "arm64" ] || [ "$CDK_DOCKER_CLI" != "docker" ] || log "  (note: building amd64 images on an arm64 machine is slow)"
}

# ---- 1. questions ---------------------------------------------------------------
collect_parameters() {
  step "Deployment parameters"
  if [ -z "$PROFILE" ] && [ "$INTERACTIVE" -eq 1 ]; then
    ask PROFILE "AWS CLI profile (Enter for the default credentials)" ""
  fi
  if [ -n "$PROFILE" ]; then export AWS_PROFILE="$PROFILE"; fi

  local detected=""
  detected="$(aws sts get-caller-identity --query Account --output text 2>/dev/null || true)"
  [ -n "$detected" ] && [ "$detected" != "None" ] || die "no valid AWS credentials${PROFILE:+ for profile '$PROFILE'}. Configure them (aws configure / SSO login) and retry."

  # The account and region are always chosen explicitly: asked interactively (the account your
  # credentials point to is only offered as the default), or required as flags when unattended.
  if [ "$INTERACTIVE" -eq 0 ] && { [ -z "$ACCOUNT_ID" ] || [ -z "$REGION" ]; }; then
    die "unattended mode (--yes / no terminal) needs --account and --region."
  fi
  [ -n "$ACCOUNT_ID" ] || ask ACCOUNT_ID "AWS account id to deploy to" "$detected"
  case "$ACCOUNT_ID" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;; *) die "the account id must be 12 digits (got '$ACCOUNT_ID')." ;; esac
  [ "$ACCOUNT_ID" = "$detected" ] || die "your credentials are for account $detected, but you asked for $ACCOUNT_ID.
       Use credentials for $ACCOUNT_ID (a different --profile) or correct the account id."

  if [ -z "$REGION" ]; then
    [ "$INTERACTIVE" -eq 1 ] && log "  The region must offer Amazon Bedrock AgentCore, SageMaker g6e GPUs and IoT Core (for example us-east-1)."
    ask REGION "AWS region to deploy to" "$(aws configure get region 2>/dev/null || true)"
  fi
  [ -n "$REGION" ] || die "a region is required (--region)."
  case "$REGION" in [a-z][a-z]-*-[0-9]*) ;; *) die "'$REGION' does not look like an AWS region (e.g. us-east-1)." ;; esac
  export AWS_DEFAULT_REGION="$REGION"

  [ -n "$ROBOT_NAME" ] || ask ROBOT_NAME "Robot name (the IoT Thing)" "auto-heal-robot"
  case "$ROBOT_NAME" in *[!A-Za-z0-9:_-]*|"") die "robot name may contain only letters, digits, - _ :" ;; esac
  [ -n "$OPERATOR" ]   || ask OPERATOR "Web viewer operator username" "operator"
  [ -n "$KB_STANDBY" ] || ask KB_STANDBY "OpenSearch standby replicas (DISABLED ~ half the idle cost, ENABLED = multi-AZ)" "DISABLED"
  case "$KB_STANDBY" in ENABLED|DISABLED) ;; *) die "--kb-standby must be ENABLED or DISABLED" ;; esac

  if [ -z "$VPC_ID" ] && [ "$INTERACTIVE" -eq 1 ]; then
    if ask_yn "Use an existing VPC instead of creating a new one?" n; then
      ask VPC_ID "VPC id" ""
      ask PRIVATE_SUBNETS "Two private subnet ids (comma separated, with NAT egress)" ""
      ask AZS "Their availability zones (comma separated, same order)" ""
    fi
  fi
  if [ -n "$VPC_ID" ]; then
    [ -n "$PRIVATE_SUBNETS" ] && [ -n "$AZS" ] || die "an existing VPC needs --private-subnets and --azs as well."
  fi

  if [ "$SKIP_COSMOS3" -lt 0 ]; then
    if ask_yn "Deploy the Cosmos 3 GPU endpoint (needs an NVIDIA NGC API key; ~\$3-9/hour while running)?" y; then SKIP_COSMOS3=0; else SKIP_COSMOS3=1; fi
  fi
  if [ "$WITH_SIM" -lt 0 ]; then
    if ask_yn "Also deploy the simulation GPU hosts (Isaac Sim + Cosmos Transfer)?" n; then WITH_SIM=1; else WITH_SIM=0; fi
  fi
  if [ "$WITH_SIM" -eq 1 ] && [ "$ADMIN_CIDR" = "__ask__" ]; then
    # Offered only when asking a person; unattended runs open nothing unless --admin-cidr is given.
    local def=""
    if [ "$INTERACTIVE" -eq 1 ]; then
      local myip=""; myip="$(curl -fsS -m 5 https://checkip.amazonaws.com 2>/dev/null | tr -d '[:space:]' || true)"
      [ -z "$myip" ] || def="$myip/32"
    fi
    ask ADMIN_CIDR "Allow DCV/SSH to the sim hosts from this CIDR (empty = nobody; use an SSM tunnel)" "$def"
  fi
  [ "$ADMIN_CIDR" != "__ask__" ] || ADMIN_CIDR=""
  case "$ADMIN_CIDR" in "0.0.0.0/0"|"::/0") die "--admin-cidr must be a specific range, not the whole internet." ;; esac

  if [ -n "$EMBED_POOL" ] || [ -n "$EMBED_CLIENT" ]; then
    { [ -n "$EMBED_POOL" ] && [ -n "$EMBED_CLIENT" ]; } || die "embedding needs BOTH --embed-user-pool and --embed-client."
    [ -n "$EMBED_ORIGINS" ] || warn "embedding without --embed-origins: the parent app cannot frame the viewer (frame-ancestors 'self')."
  fi
  if [ -n "$FRAME_DOMAIN" ] || [ -n "$FRAME_CERT_ARN" ]; then
    { [ -n "$FRAME_DOMAIN" ] && [ -n "$FRAME_CERT_ARN" ]; } || die "TLS on the frame path needs BOTH --frame-domain and --frame-cert-arn."
  fi

  if [ -z "$DEVOPS_SPACE" ] && [ "$INTERACTIVE" -eq 1 ]; then
    ask DEVOPS_SPACE "AWS DevOps Agent space id for alarm investigations (optional, Enter to skip)" ""
  fi
  if [ -n "$DEVOPS_SPACE" ] && [ -z "$DEVOPS_REGION" ]; then DEVOPS_REGION="$REGION"; fi

  step "Plan"
  log "  account:        $ACCOUNT_ID"
  log "  region:         $REGION"
  log "  profile:        ${PROFILE:-default credentials}"
  log "  robot (Thing):  $ROBOT_NAME"
  log "  operator user:  $OPERATOR"
  log "  VPC:            $( [ -n "$VPC_ID" ] && echo "existing $VPC_ID" || echo 'create a new one' )"
  log "  OpenSearch:     standby replicas $KB_STANDBY"
  log "  Cosmos 3 GPU:   $( [ "$SKIP_COSMOS3" -eq 1 ] && echo 'skipped' || echo 'yes' )"
  log "  simulation:     $( [ "$WITH_SIM" -eq 1 ] && echo "yes (direct access from: ${ADMIN_CIDR:-nobody, SSM tunnel only})" || echo 'no' )"
  if [ "$WITH_SIM" -eq 1 ]; then
    log "    Isaac Sim pool:       ${ISAAC_TYPES:-$ISAAC_TYPES_DEFAULT}"
    log "    Cosmos Transfer pool: ${COSMOS_TYPES:-$COSMOS_TYPES_DEFAULT}"
  fi
  log "  DevOps Agent:   ${DEVOPS_SPACE:-none}"
  log "  viewer embedding: $( [ -n "$EMBED_POOL" ] && echo "ON for Cognito pool $EMBED_POOL (its users can act as the operator)" || echo 'off (the viewer trusts only its own user pool)' )"
  log "  frame path:     $( [ -n "$FRAME_DOMAIN" ] && echo "HTTPS to $FRAME_DOMAIN through a CloudFront VPC origin" || echo 'HTTP inside the VPC through a CloudFront VPC origin' )"
  log "  robot bundle:   $( [ "$SKIP_ROBOT" -eq 1 ] && echo 'skipped' || echo "yes -> $OUT_DIR/" )"
  [ "$DRY_RUN" -eq 0 ] || log "  mode:           DRY RUN (nothing is created)"
  if [ "$INTERACTIVE" -eq 1 ] && [ "$DRY_RUN" -eq 0 ]; then
    ask_yn "Proceed with the deployment?" n || { log "Cancelled."; exit 0; }
  fi
}

# ---- cdk helpers ----------------------------------------------------------------
COMMON_CTX=()
VIEWER_CTX=()
build_common_context() {
  VIEWER_CTX=()
  if [ -n "$EMBED_POOL" ]; then
    local o json="["
    local IFS=','
    for o in $EMBED_ORIGINS; do [ -z "$o" ] || json="${json}\"${o}\","; done
    json="${json%,}]"
    VIEWER_CTX=(-c "smartMachinesUserPoolId=$EMBED_POOL" -c "smartMachinesUserPoolClientId=$EMBED_CLIENT" -c "smartMachinesOrigins=$json")
    [ -z "$EMBED_REGION" ] || VIEWER_CTX+=(-c "smartMachinesRegion=$EMBED_REGION")
  fi
  COMMON_CTX=(-c "region=$REGION" -c "account=$ACCOUNT_ID" -c "robotThingName=$ROBOT_NAME" -c "operatorUsername=$OPERATOR" --require-approval never)
  if [ -n "$VPC_ID" ]; then
    COMMON_CTX+=(-c "vpcId=$VPC_ID" -c "privateSubnetIds=$PRIVATE_SUBNETS" -c "availabilityZones=$AZS")
  fi
  [ -z "$PERMISSIONS_BOUNDARY" ] || COMMON_CTX+=(-c "permissionsBoundary=$PERMISSIONS_BOUNDARY")
}
# cdk_deploy <selector> <StackName> [extra cdk args...]
cdk_deploy() {
  local sel="$1" stack="$2"; shift 2
  log "  deploying $stack ..."
  ( cd "$IAC_DIR" && run npx cdk deploy "$stack" -c "stack=$sel" "${COMMON_CTX[@]}" ${1+"$@"} )
}
cdk_clear_context() { ( cd "$IAC_DIR" && run npx cdk context --clear >/dev/null 2>&1 ) || true; }

# ---- phase: foundation -------------------------------------------------------------
# Does the stack in THIS region own this resource? (a resource a stack created must keep
# being declared by it on every deploy, or CloudFormation deletes it.)
iam_role_owned_by_greengrass_stack() {
  local sid
  sid="$(aws iam list-role-tags --role-name GreengrassV2CoreDeviceRole \
    --query "Tags[?Key=='aws:cloudformation:stack-id'].Value" --output text 2>/dev/null || true)"
  case "$sid" in *":$REGION:"*"/GreengrassStack/"*) return 0 ;; esac
  return 1
}
# The whole solution uses ONE VPC (auto-heal-vpc, created by NetworkStack; the simulation
# hosts run in it too). When NetworkStack is about to create it, make sure one VPC slot is free.
auto_heal_vpc_id() {
  if [ -n "$VPC_ID" ]; then echo "$VPC_ID"; return 0; fi
  aws_ ec2 describe-vpcs --filters Name=tag:Name,Values=auto-heal-vpc \
    --query 'Vpcs[0].VpcId' --output text 2>/dev/null | grep -v '^None$' || true
}
vpc_slot_check() {
  [ -z "$VPC_ID" ] || { ok "using the existing VPC $VPC_ID (no VPC is created)"; return 0; }
  local existing; existing="$(auto_heal_vpc_id)"
  [ -z "$existing" ] || { ok "auto-heal-vpc already exists ($existing); no VPC is created"; return 0; }
  local quota used
  quota="$(aws_ service-quotas get-service-quota --service-code vpc --quota-code L-F678F1CE \
    --query 'Quota.Value' --output text 2>/dev/null || true)"
  case "$quota" in ""|None) quota="$(aws_ service-quotas get-aws-default-service-quota --service-code vpc \
    --quota-code L-F678F1CE --query 'Quota.Value' --output text 2>/dev/null || true)" ;; esac
  quota="${quota%%.*}"
  used="$(aws_ ec2 describe-vpcs --query 'length(Vpcs)' --output text 2>/dev/null || true)"
  case "$quota$used" in *[!0-9]*|"") warn "could not read the VPC quota in $REGION; NetworkStack needs 1 free VPC."; return 0 ;; esac
  [ "$used" -lt "$quota" ] || die "NetworkStack needs 1 free VPC in $REGION, but $used of $quota are in use.
       Delete an unused VPC, request a higher 'VPCs per Region' quota, or pass --vpc-id to use an existing VPC."
  ok "VPC quota: $used of $quota in use; 1 is needed (the sim hosts share it)"
}

phase_foundation() {
  step "1/11 CDK bootstrap and foundation (network, storage, IoT identity, rules, status bus, KVS)"
  if aws_ cloudformation describe-stacks --stack-name CDKToolkit >/dev/null 2>&1; then
    ok "CDK is already bootstrapped in $ACCOUNT_ID/$REGION"
  else
    # The deployer policy cannot create the bootstrap's IAM roles; the administrator's
    # setup script bootstraps with the scoped execution policy.
    [ -z "$CFN_EXEC_POLICY" ] || [ "$DRY_RUN" -eq 1 ] \
      || die "CDK is not bootstrapped in $ACCOUNT_ID/$REGION. An administrator runs scripts/setup-deployment-iam.sh --region $REGION first (see docs/iam/README.md)."
    log "  bootstrapping CDK in aws://$ACCOUNT_ID/$REGION ..."
    local boot_args=()
    [ -z "$CFN_EXEC_POLICY" ] || boot_args=(--cloudformation-execution-policies "$CFN_EXEC_POLICY")
    ( cd "$IAC_DIR" && run npx cdk bootstrap "aws://$ACCOUNT_ID/$REGION" ${PROFILE:+--profile "$PROFILE"} ${boot_args[@]+"${boot_args[@]}"} )
  fi
  if [ ! -d "$IAC_DIR/node_modules" ]; then
    log "  installing CDK dependencies (npm install) ..."
    ( cd "$IAC_DIR" && run npm install --no-audit --no-fund )
  fi
  # Stale lookups from an earlier attempt (a deleted VPC, an old ALB name) break synthesis.
  cdk_clear_context

  vpc_slot_check
  cdk_deploy network NetworkStack
  cdk_clear_context   # the VPC now exists: let later stacks look it up fresh
  cdk_deploy storage SharedStorageStack

  # The Greengrass token-exchange IAM role is account-global. Create it only when it does not
  # exist, or when this region's GreengrassStack already owns it (so a re-run keeps it).
  local gg_args=()
  if aws iam get-role --role-name GreengrassV2CoreDeviceRole >/dev/null 2>&1; then
    if iam_role_owned_by_greengrass_stack; then
      gg_args=(-c createGreengrassIamRole=true)
    else
      ok "reusing the existing IAM role GreengrassV2CoreDeviceRole"
      aws iam get-role --role-name GreengrassV2CoreDeviceRole \
        --query 'Role.AssumeRolePolicyDocument.Statement[0].Condition.ArnLike' --output text 2>/dev/null \
        | grep -q 'iot:\*:' || warn "GreengrassV2CoreDeviceRole's trust policy does not allow role aliases in every region; the robot's credentials may fail in $REGION until it does (see the README, multi-region backends)."
    fi
  else
    gg_args=(-c createGreengrassIamRole=true)
  fi
  cdk_deploy greengrass GreengrassStack ${gg_args[@]+"${gg_args[@]}"}
  cdk_deploy iot IotRuleStack
  cdk_deploy statusbus StatusBusStack
  cdk_deploy kvs KvsStack
}

phase_kb() {
  step "2/11 Knowledge base (OpenSearch Serverless; standby replicas $KB_STANDBY)"
  log "  (StandbyReplicas cannot be changed after the collection exists.)"
  local kb_args=()
  [ -z "$KB_ADMIN_ROLE_ARN" ] || kb_args+=(-c "kbAdminRoleArn=$KB_ADMIN_ROLE_ARN")
  [ "$KB_PUBLIC_ACCESS" -eq 0 ] || kb_args+=(-c kbPublicAccess=true)
  cdk_deploy knowledge-base KnowledgeBaseStack -c "kbStandbyReplicas=$KB_STANDBY" ${kb_args[@]+"${kb_args[@]}"}
}

phase_viewer1() {
  step "3/11 Web viewer, first pass (Cognito, CloudFront, app)"
  cdk_deploy viewer ViewerStack ${VIEWER_CTX[@]+"${VIEWER_CTX[@]}"}
}

webrtc_owns_dcv_secret() {
  local sid
  sid="$(aws_ secretsmanager describe-secret --secret-id auto-heal/webrtc-dcv-password \
    --query "Tags[?Key=='aws:cloudformation:stack-id'].Value" --output text 2>/dev/null || true)"
  case "$sid" in *"/WebrtcStack/"*) return 0 ;; esac
  return 1
}
phase_webrtc() {
  step "4/11 WebRTC hosts (coturn relay + frame server)"
  local ov="" dcv_args=()
  if [ "$DRY_RUN" -eq 1 ]; then
    ov="<origin-verify-secret>"
  else
    ov="$(aws_ secretsmanager get-secret-value --secret-id auto-heal/cloudfront-origin-verify \
      --query SecretString --output text 2>/dev/null || true)"
    [ -n "$ov" ] && [ "$ov" != "None" ] || die "the secret auto-heal/cloudfront-origin-verify was not created by the viewer stack; the frame ALB would reject every request."
  fi
  # createDcvSecret creates the frame server's DCV password: when the secret exists but is owned
  # by someone else, reference it; when this stack owns it (a re-run), keep declaring it.
  if aws_ secretsmanager describe-secret --secret-id auto-heal/webrtc-dcv-password >/dev/null 2>&1; then
    webrtc_owns_dcv_secret && dcv_args=(-c createDcvSecret=true)
  else
    dcv_args=(-c createDcvSecret=true)
  fi
  local frame_args=()
  [ -z "$FRAME_DOMAIN" ] || frame_args=(-c "frameDomain=$FRAME_DOMAIN" -c "frameCertArn=$FRAME_CERT_ARN")
  cdk_deploy webrtc WebrtcStack -c "originVerify=$ov" ${dcv_args[@]+"${dcv_args[@]}"} ${frame_args[@]+"${frame_args[@]}"}
  cdk_clear_context
}

phase_agent() {
  step "5/11 Object detection and the AgentCore agent (builds the agent container image)"
  cdk_deploy detect DetectStack
  cdk_deploy agentic AgenticStack
}

phase_viewer2() {
  step "6/11 Web viewer, final pass (live frame path + chat endpoint)"
  local ws=""
  if [ "$DRY_RUN" -eq 1 ]; then ws="wss://<api-id>.execute-api.$REGION.amazonaws.com/prod"
  else
    ws="$(stack_output AgenticStack WebSocketURL)"
    [ -n "$ws" ] || die "could not read WebSocketURL from AgenticStack."
  fi
  # Pin the secret's current version, so a rotated origin-verify secret changes the template
  # and CloudFormation re-resolves the CloudFront header (see docs/security-scan-exceptions.md).
  local ov_args=() ov_version=""
  if [ "$DRY_RUN" -ne 1 ]; then
    ov_version="$(aws_ secretsmanager get-secret-value --secret-id auto-heal/cloudfront-origin-verify \
      --query VersionId --output text 2>/dev/null || true)"
    if [ -n "$ov_version" ] && [ "$ov_version" != "None" ]; then
      ov_args=(-c "originVerifyVersionId=$ov_version")
    else
      warn "could not read the origin-verify secret version: a rotated secret will not reach CloudFront until the viewer template changes."
    fi
  fi
  cdk_clear_context
  cdk_deploy viewer ViewerStack -c lookupFrameAlbDns=true -c "wsEndpoint=$ws" ${ov_args[@]+"${ov_args[@]}"} ${VIEWER_CTX[@]+"${VIEWER_CTX[@]}"}
}

# ---- cosmos 3 ------------------------------------------------------------------------
cosmos3_gpu_quota_hint() {
  local q
  q="$(aws_ service-quotas list-service-quotas --service-code sagemaker \
    --query "Quotas[?contains(QuotaName,'ml.g6e') && contains(QuotaName,'endpoint usage') && Value>\`0\`].QuotaName" \
    --output text 2>/dev/null || true)"
  if [ -z "$q" ] || [ "$q" = "None" ]; then
    warn "no SageMaker 'ml.g6e.* for endpoint usage' quota above 0 was found in $REGION. Request one (Service Quotas > SageMaker) or the endpoint cannot start."
  else
    ok "SageMaker g6e endpoint quota available"
  fi
}
read_ngc_key() {
  NGC_KEY=""
  if [ -n "${NGC_API_KEY:-}" ]; then NGC_KEY="$NGC_API_KEY"
  elif [ -n "$NGC_KEY_FILE" ]; then
    [ -r "$NGC_KEY_FILE" ] || die "cannot read $NGC_KEY_FILE"
    NGC_KEY="$(tr -d '[:space:]' < "$NGC_KEY_FILE")"
  elif aws_ secretsmanager describe-secret --secret-id auto-heal/ngc-api-key >/dev/null 2>&1; then
    NGC_KEY=""   # the secret already exists; build-and-push.sh reads it from there
  elif [ "$INTERACTIVE" -eq 1 ] && [ "$DRY_RUN" -eq 0 ]; then
    printf 'NVIDIA NGC API key (get one at https://org.ngc.nvidia.com/setup/api-keys; input hidden): '
    read -r -s NGC_KEY || true; printf '\n'
  fi
}
phase_cosmos3() {
  if [ "$SKIP_COSMOS3" -eq 1 ]; then
    step "7/11 Cosmos 3 endpoint: skipped"
    warn "the Cosmos 3 endpoint was skipped: the agent cannot plan or detect objects until you deploy it (./deploy.sh --from cosmos3)."
    return 0
  fi
  step "7/11 Cosmos 3 GPU endpoint (SageMaker)"
  cosmos3_gpu_quota_hint
  read_ngc_key
  local have_secret=0 have_image=0
  aws_ secretsmanager describe-secret --secret-id auto-heal/ngc-api-key >/dev/null 2>&1 && have_secret=1
  aws_ ecr describe-images --repository-name auto-heal/cosmos3-nim-sagemaker --image-ids imageTag=1.7.0-shim2 >/dev/null 2>&1 && have_image=1

  if [ "$have_secret" -eq 0 ]; then
    if [ -z "$NGC_KEY" ] && [ "$DRY_RUN" -eq 1 ]; then NGC_KEY="<ngc-api-key>"; fi
    [ -n "$NGC_KEY" ] || die "the Cosmos 3 endpoint needs an NVIDIA NGC API key. Set NGC_API_KEY, pass --ngc-api-key-file, or use --skip-cosmos3."
    log "  storing the NGC API key in Secrets Manager (auto-heal/ngc-api-key) ..."
    if [ "$DRY_RUN" -eq 1 ]; then log "  [dry-run] aws secretsmanager create-secret --name auto-heal/ngc-api-key"
    else
      local tmp; umask 077; tmp="$(mktemp)"; printf '%s' "$NGC_KEY" > "$tmp"
      aws_ secretsmanager create-secret --name auto-heal/ngc-api-key --secret-string "file://$tmp" >/dev/null || { rm -f "$tmp"; die "could not store the NGC API key."; }
      rm -f "$tmp"; umask 022
    fi
  else
    ok "NGC API key secret already exists"
  fi

  if [ "$have_image" -eq 1 ]; then
    ok "NIM image auto-heal/cosmos3-nim-sagemaker:1.7.0-shim2 is already in ECR"
  else
    log "  building and pushing the NIM image (about 30 GB of downloads; this takes a while) ..."
    [ "$(uname -m)" != "arm64" ] || warn "building the amd64 NIM image on an arm64 machine runs under emulation and can take hours. An x86-64 Linux host (or CloudShell) is much faster: run containers/cosmos3-nim-sagemaker/build-and-push.sh $REGION there, then ./deploy.sh --from cosmos3."
    if [ "$DRY_RUN" -eq 1 ]; then
      log "  [dry-run] containers/cosmos3-nim-sagemaker/build-and-push.sh $REGION"
    else
      CONTAINER_CLI="$CDK_DOCKER_CLI" NGC_API_KEY="$NGC_KEY" "$SCRIPT_DIR/containers/cosmos3-nim-sagemaker/build-and-push.sh" "$REGION" \
        || die "the NIM image build failed (see above). Fix it and re-run: ./deploy.sh --from cosmos3"
    fi
  fi
  cdk_deploy cosmos3-sagemaker Cosmos3SageMakerStack
  note "  Cosmos 3 endpoint: SageMaker compiles TensorRT on first start (~20 minutes). The agent picks it up automatically."
}

phase_training() {
  step "8/11 Training (episode bucket + verifier)"
  cdk_deploy training TrainingStack
}

phase_observability() {
  step "9/11 Observability (alarms, dashboard, SSM service role)"
  local web="" tur="" args=()
  if [ "$DRY_RUN" -eq 1 ]; then web="<webrtc-server-instance-id>"; tur="<coturn-instance-id>"
  else
    web="$(stack_output WebrtcStack WebrtcServerInstanceId)"
    tur="$(stack_output WebrtcStack CoturnInstanceId)"
  fi
  [ -n "$web" ] && args+=(-c "webrtcServerInstanceId=$web")
  [ -n "$tur" ] && args+=(-c "coturnInstanceId=$tur")
  [ "$SKIP_COSMOS3" -eq 1 ] || args+=(-c cosmos3EndpointName=cosmos3-nano-realtime)
  if [ -n "$DEVOPS_SPACE" ]; then
    args+=(-c "devopsAgentSpaceId=$DEVOPS_SPACE" -c "devopsAgentRegion=$DEVOPS_REGION")
    [ -z "$DEVOPS_CHANNEL" ] || args+=(-c "devopsEventChannelAssociationId=$DEVOPS_CHANNEL")
  fi
  cdk_deploy observability ObservabilityStack ${args[@]+"${args[@]}"}
}

phase_robot() {
  step "10/11 Robot registration (IoT certificate, SSM activation, setup zip)"
  if [ "$SKIP_ROBOT" -eq 1 ]; then log "  skipped (--skip-robot). Run scripts/register-robot.sh --region $REGION later."; return 0; fi
  local args=(--region "$REGION" --account "$ACCOUNT_ID" --thing-name "$ROBOT_NAME" --out "$OUT_DIR")
  [ -z "$PROFILE" ] || args+=(--profile "$PROFILE")
  if [ "$DRY_RUN" -eq 1 ]; then
    run "$SCRIPT_DIR/scripts/register-robot.sh" "${args[@]}" --dry-run || true
    return 0
  fi
  local existing
  existing="$(aws_ iot list-thing-principals --thing-name "$ROBOT_NAME" --query 'principals' --output text 2>/dev/null || true)"
  if [ -n "$existing" ] && [ "$existing" != "None" ]; then
    ok "the robot '$ROBOT_NAME' already has a certificate; not minting another."
    note "  Robot: already registered. To build a new setup zip (a new certificate): scripts/register-robot.sh --region $REGION --thing-name $ROBOT_NAME --force"
    return 0
  fi
  "$SCRIPT_DIR/scripts/register-robot.sh" "${args[@]}"
  note "  Robot setup zip: $OUT_DIR/auto-heal-robot-${ROBOT_NAME}-${REGION}.zip (contains the robot's private key: copy it to the robot, then delete it)"
}

# ---- sim capacity preflight -------------------------------------------------------
# Prints which pool types EC2 offers in which AZ of the auto-heal VPC (raw data: the Auto
# Scaling group picks the type and AZ itself), stops when a pool has no offered type at
# all, and warns when the G/VT On-Demand vCPU quota cannot fit the largest type.
SIM_AZS=""
sim_azs() {
  local vpc; vpc="$(auto_heal_vpc_id)"
  if [ -n "$vpc" ]; then
    SIM_AZS="$(aws_ ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" \
      --query 'Subnets[].AvailabilityZone' --output text 2>/dev/null | tr '\t' '\n' | sort -u | tr '\n' ' ' || true)"
    SIM_AZS="${SIM_AZS% }"
    [ -n "$SIM_AZS" ] || die "could not read the subnets of the auto-heal VPC ($vpc)."
    log "  auto-heal VPC $vpc, AZs: $SIM_AZS"
  elif [ "$DRY_RUN" -eq 1 ]; then
    SIM_AZS="$(aws_ ec2 describe-availability-zones --filters Name=state,Values=available \
      --query 'AvailabilityZones[].ZoneName' --output text 2>/dev/null | tr '\t' ' ' || true)"
    log "  (dry run: auto-heal-vpc does not exist yet; showing every AZ in $REGION: $SIM_AZS)"
  else
    die "the auto-heal VPC was not found in $REGION. Deploy the network first (./deploy.sh --from foundation)."
  fi
}
# sim_pool_offerings <label> <a,b,c> <flag>
sim_pool_offerings() {
  local label="$1" list="$2" flag="$3" offers t az row any=0
  offers="$(aws_ ec2 describe-instance-type-offerings --location-type availability-zone \
    --filters "Name=instance-type,Values=$list" \
    --query 'InstanceTypeOfferings[].[InstanceType,Location]' --output text 2>/dev/null || true)"
  log "  $label pool (priority order), offered by EC2 per AZ:"
  row="$(printf '    %-14s' 'type')"; for az in $SIM_AZS; do row="$row$(printf ' %-12s' "$az")"; done; log "$row"
  local IFS=','
  for t in $list; do
    row="$(printf '    %-14s' "$t")"
    IFS=' '
    for az in $SIM_AZS; do
      if printf '%s\n' "$offers" | awk -v t="$t" -v a="$az" '$1==t && $2==a {f=1} END {exit !f}'; then row="$row$(printf ' %-12s' yes)"; any=1
      else row="$row$(printf ' %-12s' -)"; fi
    done
    IFS=','
    log "$row"
  done
  [ "$any" -eq 1 ] || die "no instance type in the $label pool ($list) is offered in any AZ of the auto-heal VPC ($SIM_AZS).
       Pass $flag <type,type> with GPU types offered in $REGION (aws ec2 describe-instance-type-offerings)."
}
# max_vcpus <a,b,c> -> largest default vCPU count among the types (0 if unknown)
max_vcpus() {
  local list="$1" out
  out="$(aws_ ec2 describe-instance-types --instance-types $(printf '%s' "$list" | tr ',' ' ') \
    --query 'InstanceTypes[].VCpuInfo.DefaultVCpus' --output text 2>/dev/null || true)"
  printf '%s\n' "$out" | tr '\t ' '\n\n' | grep -E '^[0-9]+$' | sort -n | tail -1 || true
}
sim_quota_check() {
  local quota isaac_max cosmos_max
  quota="$(aws_ service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA \
    --query 'Quota.Value' --output text 2>/dev/null || true)"
  quota="${quota%%.*}"
  case "$quota" in ""|None|*[!0-9]*) warn "could not read the EC2 quota 'Running On-Demand G and VT instances' (L-DB2E81BA) in $REGION."; return 0 ;; esac
  isaac_max="$(max_vcpus "$1")"; cosmos_max="$(max_vcpus "$2")"
  isaac_max="${isaac_max:-0}"; cosmos_max="${cosmos_max:-0}"
  log "  EC2 quota 'Running On-Demand G and VT instances': $quota vCPUs (largest type: Isaac Sim $isaac_max, Cosmos Transfer $cosmos_max)"
  [ "$quota" -ge "$isaac_max" ]  || warn "the G and VT On-Demand vCPU quota ($quota) is below the largest Isaac Sim pool type ($isaac_max vCPUs). Request an increase (Service Quotas > EC2 > L-DB2E81BA) or narrow --isaac-types."
  [ "$quota" -ge "$cosmos_max" ] || warn "the G and VT On-Demand vCPU quota ($quota) is below the largest Cosmos Transfer pool type ($cosmos_max vCPUs). Request an increase (Service Quotas > EC2 > L-DB2E81BA) or narrow --cosmos-types."
  [ "$quota" -ge $((isaac_max + cosmos_max)) ] || warn "both sim hosts at their largest pool types need $((isaac_max + cosmos_max)) G and VT vCPUs; the quota is $quota."
}
sim_capacity_preflight() {
  step "Simulation capacity preflight (raw EC2 data; the Auto Scaling group picks the type and AZ)"
  sim_azs
  sim_pool_offerings "Isaac Sim" "${ISAAC_TYPES:-$ISAAC_TYPES_DEFAULT}" --isaac-types
  sim_pool_offerings "Cosmos Transfer" "${COSMOS_TYPES:-$COSMOS_TYPES_DEFAULT}" --cosmos-types
  sim_quota_check "${ISAAC_TYPES:-$ISAAC_TYPES_DEFAULT}" "${COSMOS_TYPES:-$COSMOS_TYPES_DEFAULT}"
}

phase_sim() {
  if [ "$WITH_SIM" -ne 1 ]; then return 0; fi
  step "11/11 Simulation hosts (Isaac Sim 5.1 and Cosmos Transfer 2.5; GPU instances, billed while running)"
  local kp="auto-heal-keypair"
  if ! aws_ ec2 describe-key-pairs --key-names "$kp" >/dev/null 2>&1; then
    log "  creating EC2 key pair '$kp' ..."
    if [ "$DRY_RUN" -eq 1 ]; then log "  [dry-run] aws ec2 create-key-pair --key-name $kp"
    else
      mkdir -p "$OUT_DIR"; umask 077
      aws_ ec2 create-key-pair --key-name "$kp" --query KeyMaterial --output text > "$OUT_DIR/${kp}-${REGION}.pem"
      umask 022
      note "  EC2 key pair private key saved to $OUT_DIR/${kp}-${REGION}.pem (mode 600; the hosts are normally reached through SSM)."
    fi
  fi
  sim_capacity_preflight
  local sim_args=(--parameters "KeyPairName=$kp")
  [ -z "$ADMIN_CIDR" ] || sim_args+=(-c "adminCidr=$ADMIN_CIDR")
  local isaac_args=() cosmos_args=()
  [ -z "$ISAAC_TYPES" ]  || isaac_args=(-c "isaacSimInstanceTypes=$ISAAC_TYPES")
  [ -z "$COSMOS_TYPES" ] || cosmos_args=(-c "cosmosTransferInstanceTypes=$COSMOS_TYPES")
  cdk_deploy isaacsim IsaacSimStack ${sim_args[@]+"${sim_args[@]}"} ${isaac_args[@]+"${isaac_args[@]}"}
  cdk_deploy cosmos CosmosTransferStack ${sim_args[@]+"${sim_args[@]}"} ${cosmos_args[@]+"${cosmos_args[@]}"}
  note "  Simulation: DCV needs -c adminCidr or an SSM tunnel (see the stack outputs DcvTunnelCommand). Gradio is only reachable inside the DCV desktop (http://localhost:7860)."
  note "  Simulation: each host's type and AZ were picked from its pool; see the stack outputs ChosenInstanceType and InstanceAvailabilityZone."
}

# ---- summary -------------------------------------------------------------------------
print_summary() {
  step "Done"
  local url="" pw=""
  if [ "$DRY_RUN" -eq 1 ]; then url="<ViewerURL>"; pw="<GetOperatorPasswordCommand>"
  else
    url="$(stack_output ViewerStack ViewerURL)"
    pw="$(stack_output ViewerStack GetOperatorPasswordCommand)"
  fi
  local headline="auto-heal is deployed"
  [ "$DRY_RUN" -ne 1 ] || headline="DRY RUN complete: nothing was created"
  cat <<EOF

$B============================================================================$N
 $headline   account $ACCOUNT_ID   region $REGION
$B============================================================================$N
 Web viewer:      ${url:-<not found>}
 Operator login:  user '$OPERATOR'; password:
                  ${pw:-aws secretsmanager get-secret-value --secret-id auto-heal/viewer-operator-password --query SecretString --output text --region $REGION}
${SUMMARY}
EOF
  if [ -n "$WARNINGS" ]; then printf '%s Things to check:%s\n%s\n' "$Y" "$N" "$WARNINGS"; fi
  cat <<EOF
 Before the agent works, enable model access in the Amazon Bedrock console for the Anthropic
 Claude model the agent uses (this cannot be done from a script).

 Next: copy the robot zip to the robot and run its installer (see README-ROBOT.md inside), then
   scripts/verify-robot.sh --region $REGION --wait 120${PROFILE:+ --profile $PROFILE}
 confirms it reached SSM and is running.
$B============================================================================$N
EOF
}

# ---- main ------------------------------------------------------------------------
main() {
  printf '%s%s%s\n' "$B" "auto-heal deployment" "$N"
  preflight
  collect_parameters
  build_common_context

  phase_selected foundation    && phase_foundation
  phase_selected kb            && phase_kb
  phase_selected viewer1       && phase_viewer1
  phase_selected webrtc        && phase_webrtc
  phase_selected agent         && phase_agent
  phase_selected viewer2       && phase_viewer2
  phase_selected cosmos3       && phase_cosmos3
  phase_selected training      && phase_training
  phase_selected observability && phase_observability
  phase_selected robot         && phase_robot
  phase_selected sim           && phase_sim
  print_summary
}
main "$@"
