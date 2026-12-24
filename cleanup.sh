#!/usr/bin/env bash
# =============================================================================
# auto-heal: remove everything deploy.sh created in ONE account + region.
#
#   ./cleanup.sh --dry-run                       # list what would be deleted; change nothing
#   ./cleanup.sh --account 111122223333 --region us-east-1
#
# Order (reverse of deploy.sh):
#   1  robot identity   deactivate + delete the robot's IoT certificate(s); deregister its
#                       Systems Manager managed instance and any unused activations
#   2  SageMaker AI     delete the Cosmos 3 endpoint (owned by a Lambda, not CloudFormation), the
#                       optional object-detection endpoint, and -- if the fine-tuning pipeline was set
#                       up -- the pipeline, the registered model versions and the Studio apps
#   3  stacks           delete the CloudFormation stacks, last-deployed first
#   4  leftovers        S3 buckets that stacks keep on purpose (emptied first), Secrets Manager
#                       secrets under auto-heal/, the Cosmos 3 ECR repository, CloudWatch log groups
#                       under /auto-heal/ and the local robot bundle in dist/
#
# Kept unless you ask for them:
#   --delete-ngc-key       the secret auto-heal/ngc-api-key (your NVIDIA key)
#   --delete-bootstrap     the CDKToolkit stack and the CDK asset bucket/repository. Other CDK apps in
#                          the same account and region may use them -- the default is to keep them.
#   The shared IAM role GreengrassV2CoreDeviceRole is never touched (it is account-wide and
#   may serve other Greengrass devices).
#
# DELETION IS PERMANENT: the episode/training data, the knowledge base and the robot
# certificate cannot be recovered. You must type the account id to confirm (or pass --yes).
#
# Options:
#   --account <id>   --region <region>   --profile <name>
#   --robot-name <n> Thing name (default: read from SSM /auto-heal/robot/thing-name)
#   --keep-data      keep the S3 buckets (shared sensor data, training episodes) and log groups
#   --yes, -y        no confirmation prompt (needs --account and --region)
#   --dry-run        print what would be deleted; delete nothing
#
# Needs: aws CLI (v1 or v2) and python3. Does not need node or a container runtime.
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${DEPLOY_OUT_DIR:-$SCRIPT_DIR/dist}"

ACCOUNT_ID=""; REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"; PROFILE=""
ROBOT_NAME=""; KEEP_DATA=0; YES=0; DRY_RUN=0; DEL_NGC=0; DEL_BOOT=0

# Newest first: the order in which they are safe to delete.
STACKS=(
  CosmosTransferStack IsaacSimStack SageMakerMlopsStack
  ObservabilityStack TrainingStack Cosmos3SageMakerStack
  ViewerStack AgenticStack DetectStack WebrtcStack KnowledgeBaseStack
  KvsStack StatusBusStack IotRuleStack GreengrassStack SharedStorageStack NetworkStack
)
SECRETS=(
  auto-heal/cloudfront-origin-verify auto-heal/turn-credentials auto-heal/webrtc-dcv-password
  auto-heal/isaac-sim/ubuntu-password auto-heal/cosmos-transfer/ubuntu-password
)

if [ -t 1 ]; then G=$'\033[32m'; Y=$'\033[33m'; B=$'\033[1m'; N=$'\033[0m'; else G=""; Y=""; B=""; N=""; fi
log()  { printf '%s\n' "$*"; }
step() { printf '\n%s== %s%s\n' "$B" "$*" "$N"; }
ok()   { if [ "${DRY_RUN:-0}" = 1 ]; then printf '  %s-%s would: %s\n' "$G" "$N" "$*"; else printf '  %s✓%s %s\n' "$G" "$N" "$*"; fi; }
warn() { printf '  %sWARNING:%s %s\n' "$Y" "$N" "$*" >&2; WARNINGS="${WARNINGS:-}  - $*"$'\n'; }
die()  { printf '\n%sERROR:%s %s\n' "$Y" "$N" "$*" >&2; exit 1; }
WARNINGS=""

while [ $# -gt 0 ]; do
  case "$1" in
    --account) ACCOUNT_ID="${2:-}"; shift 2;;
    --region) REGION="${2:-}"; shift 2;;
    --profile) PROFILE="${2:-}"; shift 2;;
    --robot-name) ROBOT_NAME="${2:-}"; shift 2;;
    --keep-data) KEEP_DATA=1; shift;;
    --delete-ngc-key) DEL_NGC=1; shift;;
    --delete-bootstrap) DEL_BOOT=1; shift;;
    --yes|-y) YES=1; shift;;
    --dry-run) DRY_RUN=1; shift;;
    -h|--help) sed -n '2,38p' "$0"; exit 0;;
    *) die "unknown option: $1 (see --help)";;
  esac
done

command -v aws >/dev/null 2>&1 || die "aws CLI not found"
command -v python3 >/dev/null 2>&1 || die "python3 not found"
[ -n "$PROFILE" ] && export AWS_PROFILE="$PROFILE"
[ -n "$REGION" ] || { [ "$YES" = 1 ] && die "--region is required with --yes"; read -r -p "Region to clean up: " REGION; }
[ -n "$REGION" ] || die "a region is required"
export AWS_DEFAULT_REGION="$REGION" AWS_REGION="$REGION"

CALLER="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" \
  || die "cannot read your AWS credentials (set --profile or AWS_PROFILE)"
[ -n "$ACCOUNT_ID" ] || ACCOUNT_ID="$CALLER"
[ "$ACCOUNT_ID" = "$CALLER" ] || die "credentials are for account $CALLER, but you asked for $ACCOUNT_ID"

# Run a mutating command, or only print it with --dry-run.
do_it() {
  if [ "$DRY_RUN" = 1 ]; then log "  [dry-run] $*"; return 0; fi
  "$@"
}
exists_stack() { aws cloudformation describe-stacks --stack-name "$1" >/dev/null 2>&1; }

# Empty an S3 bucket including all object versions and delete markers.
empty_bucket() {
  local b="$1"
  aws s3api head-bucket --bucket "$b" >/dev/null 2>&1 || return 1
  if [ "$DRY_RUN" = 1 ]; then log "  [dry-run] empty and delete bucket $b"; return 0; fi
  python3 - "$b" <<'PY'
import json, subprocess, sys
b = sys.argv[1]
def aws(*a):
    r = subprocess.run(["aws", *a], capture_output=True, text=True)
    return r.returncode, r.stdout
while True:
    rc, out = aws("s3api", "list-object-versions", "--bucket", b, "--max-items", "1000", "--output", "json")
    if rc != 0 or not out.strip():
        break
    d = json.loads(out) or {}
    items = [{"Key": x["Key"], "VersionId": x["VersionId"]}
             for k in ("Versions", "DeleteMarkers") for x in (d.get(k) or [])]
    if not items:
        break
    for i in range(0, len(items), 1000):
        payload = json.dumps({"Objects": items[i:i+1000], "Quiet": True})
        subprocess.run(["aws", "s3api", "delete-objects", "--bucket", b, "--delete", payload],
                       capture_output=True, text=True)
PY
  aws s3api delete-bucket --bucket "$b" >/dev/null 2>&1
}

# ---- plan ---------------------------------------------------------------------
[ -n "$ROBOT_NAME" ] || ROBOT_NAME="$(aws ssm get-parameter --name /auto-heal/robot/thing-name \
  --query Parameter.Value --output text 2>/dev/null || true)"
[ "$ROBOT_NAME" = "None" ] && ROBOT_NAME=""
SHARED="auto-heal-shared-$ACCOUNT_ID-$REGION"
SHARED_LOGS="auto-heal-shared-logs-$ACCOUNT_ID-$REGION"
TRAIN="auto-heal-training-$ACCOUNT_ID-$REGION"
VIEWER="auto-heal-viewer-$ACCOUNT_ID-$REGION"

step "auto-heal cleanup  (account $ACCOUNT_ID, region $REGION)"
[ "$DRY_RUN" = 1 ] && log "DRY RUN: nothing will be deleted."
log "Robot (Thing):   ${ROBOT_NAME:-<not found: no robot identity will be removed>}"
log "Stacks present:"
FOUND=0
for s in "${STACKS[@]}"; do exists_stack "$s" && { log "  - $s"; FOUND=1; }; done
[ "$FOUND" = 0 ] && log "  (none)"
if [ "$KEEP_DATA" = 1 ]; then log "Data buckets:    KEPT (--keep-data)"; else log "Data buckets:    $SHARED, $TRAIN, $VIEWER  (emptied and deleted)"; fi

if [ "$DRY_RUN" = 0 ] && [ "$YES" = 0 ]; then
  printf '\n%sThis permanently deletes the resources above, including stored data.%s\n' "$Y" "$N"
  read -r -p "Type the account id ($ACCOUNT_ID) to continue: " ans
  [ "$ans" = "$ACCOUNT_ID" ] || die "not confirmed; nothing was deleted"
fi

# ---- 1 robot identity -----------------------------------------------------------
step "1/4 Robot identity"
if [ -n "$ROBOT_NAME" ]; then
  PRINCIPALS="$(aws iot list-thing-principals --thing-name "$ROBOT_NAME" --query 'principals[]' --output text 2>/dev/null || true)"
  if [ -z "$PRINCIPALS" ]; then ok "no certificates attached to $ROBOT_NAME"; fi
  for arn in $PRINCIPALS; do
    cid="${arn##*/}"
    for p in $(aws iot list-attached-policies --target "$arn" --query 'policies[].policyName' --output text 2>/dev/null); do
      do_it aws iot detach-policy --policy-name "$p" --target "$arn"
    done
    do_it aws iot detach-thing-principal --thing-name "$ROBOT_NAME" --principal "$arn"
    do_it aws iot update-certificate --certificate-id "$cid" --new-status INACTIVE
    do_it aws iot delete-certificate --certificate-id "$cid" --force-delete && ok "certificate $cid removed"
  done
  MI="$(aws ssm describe-instance-information --filters "Key=ResourceType,Values=ManagedInstance" \
        --query "InstanceInformationList[?Name=='$ROBOT_NAME'].InstanceId" --output text 2>/dev/null || true)"
  for mi in $MI; do do_it aws ssm deregister-managed-instance --instance-id "$mi" && ok "SSM managed instance $mi deregistered"; done
  [ -z "$MI" ] && ok "no SSM managed instance named $ROBOT_NAME"
else
  warn "robot Thing name unknown; pass --robot-name to remove its certificate"
fi
for a in $(aws ssm describe-activations --query "ActivationList[?starts_with(DefaultInstanceName,'${ROBOT_NAME:-__none__}')].ActivationId" --output text 2>/dev/null || true); do
  do_it aws ssm delete-activation --activation-id "$a" && ok "SSM activation $a deleted"
done

# ---- 2 SageMaker AI resources outside CloudFormation -------------------------------
step "2/4 SageMaker AI resources the stacks do not own"
for EP in cosmos3-nano-realtime auto-heal-object-detection; do
  if aws sagemaker describe-endpoint --endpoint-name "$EP" >/dev/null 2>&1; then
    do_it aws sagemaker delete-endpoint --endpoint-name "$EP" && ok "endpoint $EP deleting (billing stops)"
  fi
done
# Fine-tuning pipeline (registered with pipeline_def.py upsert, not by CDK)
if aws sagemaker describe-pipeline --pipeline-name auto-heal-cosmos3-training >/dev/null 2>&1; then
  do_it aws sagemaker delete-pipeline --pipeline-name auto-heal-cosmos3-training >/dev/null && ok "pipeline auto-heal-cosmos3-training deleted"
fi
# Model versions must be deleted before the stack can delete their group
for arn in $(aws sagemaker list-model-packages --model-package-group-name auto-heal-cosmos3-planner \
             --query 'ModelPackageSummaryList[].ModelPackageArn' --output text 2>/dev/null); do
  do_it aws sagemaker delete-model-package --model-package-name "$arn" && ok "model version ${arn##*/} deleted"
done
# Studio domain: running apps block its deletion; its EFS volume and NFS security groups
# outlive it and would block NetworkStack. Remember them for step 3.
MLOPS_DOMAIN="$(aws sagemaker list-domains --query "Domains[?DomainName=='auto-heal-mlops'].DomainId" --output text 2>/dev/null)"
[ "$MLOPS_DOMAIN" = "None" ] && MLOPS_DOMAIN=""
MLOPS_EFS=""
if [ -n "$MLOPS_DOMAIN" ]; then
  MLOPS_EFS="$(aws sagemaker describe-domain --domain-id "$MLOPS_DOMAIN" --query HomeEfsFileSystemId --output text 2>/dev/null)"
  aws sagemaker list-apps --domain-id-equals "$MLOPS_DOMAIN" --output json 2>/dev/null | python3 -c '
import json, sys
for a in (json.load(sys.stdin) or {}).get("Apps", []):
    if a.get("Status") not in ("Deleted", "Deleting"):
        print(a["AppType"], a["AppName"], a.get("UserProfileName") or "-", a.get("SpaceName") or "-")
' | while read -r t n u sp; do
    if [ "$sp" != "-" ]; then
      do_it aws sagemaker delete-app --domain-id "$MLOPS_DOMAIN" --app-type "$t" --app-name "$n" --space-name "$sp"
    else
      do_it aws sagemaker delete-app --domain-id "$MLOPS_DOMAIN" --app-type "$t" --app-name "$n" --user-profile-name "$u"
    fi
    ok "Studio app $n deleting"
  done
  for sp in $(aws sagemaker list-spaces --domain-id-equals "$MLOPS_DOMAIN" --query 'Spaces[].SpaceName' --output text 2>/dev/null); do
    do_it aws sagemaker delete-space --domain-id "$MLOPS_DOMAIN" --space-name "$sp" && ok "Studio space $sp deleting"
  done
  [ "$DRY_RUN" = 0 ] && sleep 30   # app deletion is asynchronous
fi

# Called after SageMakerMlopsStack is gone: remove the retained Studio EFS volume and its
# NFS security groups, which would otherwise block deleting the VPC.
mlops_leftovers() {
  [ -n "$MLOPS_DOMAIN" ] || return 0
  if [ -n "$MLOPS_EFS" ] && [ "$MLOPS_EFS" != "None" ]; then
    for mt in $(aws efs describe-mount-targets --file-system-id "$MLOPS_EFS" --query 'MountTargets[].MountTargetId' --output text 2>/dev/null); do
      do_it aws efs delete-mount-target --mount-target-id "$mt"
    done
    if [ "$DRY_RUN" = 0 ]; then
      for _ in $(seq 1 30); do
        [ -z "$(aws efs describe-mount-targets --file-system-id "$MLOPS_EFS" --query 'MountTargets[].MountTargetId' --output text 2>/dev/null)" ] && break
        sleep 10
      done
    fi
    do_it aws efs delete-file-system --file-system-id "$MLOPS_EFS" && ok "Studio EFS $MLOPS_EFS deleted"
  fi
  for sg in $(aws ec2 describe-security-groups --filters "Name=group-name,Values=security-group-for-*-nfs-$MLOPS_DOMAIN" \
              --query 'SecurityGroups[].GroupId' --output text 2>/dev/null); do
    # the inbound and outbound NFS groups reference each other; drop the rules first
    if [ "$DRY_RUN" = 0 ]; then
      perms="$(aws ec2 describe-security-groups --group-ids "$sg" --query 'SecurityGroups[0].IpPermissions' --output json)"
      [ "$perms" != "[]" ] && aws ec2 revoke-security-group-ingress --group-id "$sg" --ip-permissions "$perms" >/dev/null 2>&1
      perms="$(aws ec2 describe-security-groups --group-ids "$sg" --query 'SecurityGroups[0].IpPermissionsEgress' --output json)"
      [ "$perms" != "[]" ] && aws ec2 revoke-security-group-egress --group-id "$sg" --ip-permissions "$perms" >/dev/null 2>&1
    fi
  done
  for sg in $(aws ec2 describe-security-groups --filters "Name=group-name,Values=security-group-for-*-nfs-$MLOPS_DOMAIN" \
              --query 'SecurityGroups[].GroupId' --output text 2>/dev/null); do
    do_it aws ec2 delete-security-group --group-id "$sg" && ok "Studio security group $sg deleted"
  done
}

# ---- 3 stacks -------------------------------------------------------------------
step "3/4 CloudFormation stacks"
# The viewer bucket must be empty or its stack delete fails.
if [ "$KEEP_DATA" = 0 ]; then empty_bucket "$VIEWER" && ok "viewer bucket emptied" ; fi
for s in "${STACKS[@]}"; do
  exists_stack "$s" || continue
  log "  deleting $s ..."
  if [ "$DRY_RUN" = 1 ]; then log "  [dry-run] aws cloudformation delete-stack --stack-name $s"; continue; fi
  aws cloudformation delete-stack --stack-name "$s" 2>/dev/null
  if aws cloudformation wait stack-delete-complete --stack-name "$s" 2>/dev/null; then
    ok "$s deleted"
  else
    reason="$(aws cloudformation describe-stack-events --stack-name "$s" \
      --query "StackEvents[?ResourceStatus=='DELETE_FAILED'].[LogicalResourceId,ResourceStatusReason]|[0]" --output text 2>/dev/null)"
    warn "$s did not delete: ${reason:-see the CloudFormation console}. Fix it and re-run ./cleanup.sh (it resumes)."
  fi
  [ "$s" = SageMakerMlopsStack ] && mlops_leftovers
done

# ---- 4 leftovers ----------------------------------------------------------------
step "4/4 Resources the stacks keep on purpose"
if [ "$KEEP_DATA" = 0 ]; then
  for b in "$SHARED" "$SHARED_LOGS" "$TRAIN" "$VIEWER"; do
    if aws s3api head-bucket --bucket "$b" >/dev/null 2>&1; then
      empty_bucket "$b" && ok "bucket $b deleted" || warn "could not delete bucket $b"
    fi
  done
  for lg in $(aws logs describe-log-groups --log-group-name-prefix /auto-heal/ --query 'logGroups[].logGroupName' --output text 2>/dev/null); do
    do_it aws logs delete-log-group --log-group-name "$lg" && ok "log group $lg deleted"
  done
else
  log "  --keep-data: buckets and log groups kept"
fi
SEC=("${SECRETS[@]}"); [ "$DEL_NGC" = 1 ] && SEC+=(auto-heal/ngc-api-key)
for sec in "${SEC[@]}"; do
  if aws secretsmanager describe-secret --secret-id "$sec" >/dev/null 2>&1; then
    do_it aws secretsmanager delete-secret --secret-id "$sec" --force-delete-without-recovery >/dev/null && ok "secret $sec deleted"
  fi
done
[ "$DEL_NGC" = 0 ] && log "  kept secret auto-heal/ngc-api-key (use --delete-ngc-key to remove it)"
if aws ecr describe-repositories --repository-names auto-heal/cosmos3-nim-sagemaker >/dev/null 2>&1; then
  do_it aws ecr delete-repository --repository-name auto-heal/cosmos3-nim-sagemaker --force >/dev/null && ok "ECR repository auto-heal/cosmos3-nim-sagemaker deleted"
fi
for p in $(aws ssm get-parameters-by-path --path /auto-heal --recursive --query 'Parameters[].Name' --output text 2>/dev/null); do
  do_it aws ssm delete-parameter --name "$p" >/dev/null && ok "SSM parameter $p deleted"
done
if [ "$DEL_BOOT" = 1 ]; then
  CA="cdk-hnb659fds-assets-$ACCOUNT_ID-$REGION"
  empty_bucket "$CA" && ok "CDK asset bucket deleted"
  for r in $(aws ecr describe-repositories --query "repositories[?starts_with(repositoryName,'cdk-hnb659fds-container-assets')].repositoryName" --output text 2>/dev/null); do
    do_it aws ecr delete-repository --repository-name "$r" --force >/dev/null && ok "CDK image repository $r deleted"
  done
  if exists_stack CDKToolkit; then
    do_it aws cloudformation delete-stack --stack-name CDKToolkit && ok "CDKToolkit stack deleting"
  fi
else
  log "  kept the CDK bootstrap (CDKToolkit); use --delete-bootstrap to remove it"
fi
if [ -d "$OUT_DIR" ]; then
  if [ "$DRY_RUN" = 1 ]; then log "  [dry-run] remove $OUT_DIR"; else rm -rf "$OUT_DIR" && ok "removed local $OUT_DIR (robot bundle and key)"; fi
fi

step "Done"
if [ -n "$WARNINGS" ]; then
  printf '%sCompleted with warnings:%s\n%s' "$Y" "$N" "$WARNINGS"
  exit 1
fi
[ "$DRY_RUN" = 1 ] && log "Dry run complete. Nothing was deleted." || log "All auto-heal resources in $ACCOUNT_ID / $REGION were removed."
log "On the robot: sudo systemctl disable --now gst-webrtc-master auto-heal-voice 2>/dev/null; sudo rm -rf /etc/auto-heal /etc/greengrass"
exit 0
