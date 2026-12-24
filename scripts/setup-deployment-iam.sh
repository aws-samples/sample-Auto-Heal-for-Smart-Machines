#!/usr/bin/env bash
# =============================================================================
# One-time account setup, run by an account ADMINISTRATOR before the first install.
# Creates the IAM that lets the solution be installed without an administrator identity
# (see docs/iam/README.md), then CDK-bootstraps the account with it:
#   auto-heal-permissions-boundary  boundary attached to every role the stacks create
#   auto-heal-cfn-execution[-N]     CloudFormation execution policies for the CDK bootstrap
#   auto-heal-deployer              policy for the identity that runs deploy.sh
#
#   bash scripts/setup-deployment-iam.sh --region <region> [--profile <name>] [--attach-to-role <role>]
#
# The IAM stack is synthesized from IaC/lib/deployment-iam-stack.ts and deployed with plain
# CloudFormation. --attach-to-role attaches auto-heal-deployer to an existing role, for
# example a CI role or an IAM Identity Center permission-set role.
# =============================================================================
set -euo pipefail

REGION=""; PROFILE=""; ATTACH_ROLE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --region)         REGION="${2:?}"; shift 2 ;;
    --profile)        PROFILE="${2:?}"; shift 2 ;;
    --attach-to-role) ATTACH_ROLE="${2:?}"; shift 2 ;;
    -h|--help)        sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)                echo "unknown option: $1" >&2; exit 1 ;;
  esac
done
[ -n "$REGION" ] || { echo "--region is required" >&2; exit 1; }

aws_() { aws ${PROFILE:+--profile "$PROFILE"} --region "$REGION" "$@"; }
HERE="$(cd "$(dirname "$0")/.." && pwd)"
ACCOUNT_ID="$(aws_ sts get-caller-identity --query Account --output text)"
OUT="$(mktemp -d)"; trap 'rm -rf "$OUT"' EXIT

echo "[1/3] Synthesizing the deployment IAM for $ACCOUNT_ID / $REGION ..."
( cd "$HERE/IaC" && { [ -d node_modules ] || npm ci --no-audit --no-fund; } \
  && npx cdk synth AutoHealDeploymentIam -c stack=deployment-iam -c "region=$REGION" -c "account=$ACCOUNT_ID" \
       --output "$OUT/cdk.out" --quiet )

echo "[2/3] Deploying stack AutoHealDeploymentIam ..."
aws_ cloudformation deploy --stack-name AutoHealDeploymentIam \
  --template-file "$OUT/cdk.out/AutoHealDeploymentIam.template.json" \
  --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset
# The execution permissions are split over several managed policies (IAM size limit).
EXEC_POLICY_ARN="$(aws_ cloudformation describe-stacks --stack-name AutoHealDeploymentIam \
  --query "Stacks[0].Outputs[?OutputKey=='CfnExecutionPolicyArns'].OutputValue" --output text)"
[ -n "$EXEC_POLICY_ARN" ] && [ "$EXEC_POLICY_ARN" != "None" ] || { echo "no CfnExecutionPolicyArns output" >&2; exit 1; }
if [ -n "$ATTACH_ROLE" ]; then
  aws_ iam attach-role-policy --role-name "$ATTACH_ROLE" \
    --policy-arn "arn:aws:iam::${ACCOUNT_ID}:policy/auto-heal-deployer"
  echo "  attached auto-heal-deployer to role $ATTACH_ROLE"
fi

# The bootstrap creates IAM roles, so it runs here (as the administrator), not in deploy.sh.
# Only the execution policy is set: the permissions boundary is for the roles the stacks
# create (deploy.sh --permissions-boundary), not for the CloudFormation execution role.
# Re-running it on an account bootstrapped with AdministratorAccess replaces that policy.
echo "[3/3] CDK bootstrap with the scoped execution policy ..."
( cd "$HERE/IaC" && npx cdk bootstrap "aws://$ACCOUNT_ID/$REGION" ${PROFILE:+--profile "$PROFILE"} \
    --cloudformation-execution-policies "$EXEC_POLICY_ARN" )

cat <<EOF

Done. The deploying identity (with auto-heal-deployer only) installs with:

  ./deploy.sh --account $ACCOUNT_ID --region $REGION \\
    --permissions-boundary auto-heal-permissions-boundary \\
    --cfn-exec-policy "$EXEC_POLICY_ARN"
EOF
