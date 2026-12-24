#!/usr/bin/env bash
# =============================================================================
# Offline tests for deploy.sh, scripts/register-robot.sh and scripts/verify-robot.sh.
#
# No AWS account is touched: `aws`, `npx`, `npm`, `node`, `finch` and `curl` are replaced
# by stubs that record every call, so the tests can assert the deployment ORDER, the exact
# CDK context passed to each stack, how secrets are handled, and what ends up in the robot
# zip. Runs under macOS's bash 3.2 as well as bash 5:
#
#   /bin/bash scripts/test-deploy.sh
# =============================================================================
set -u

TEST_ACCOUNT="111122223333"   # AWS documentation example account; the aws stub answers with it
export TEST_ACCOUNT
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
PASS=0; FAIL=0

# ---- stubs ---------------------------------------------------------------------
BIN="$TMP/bin"; mkdir -p "$BIN"

cat > "$BIN/aws" <<'STUB'
#!/bin/bash
# Records the call; answers the handful of queries deploy.sh / register-robot.sh make.
args=(); while [ $# -gt 0 ]; do case "$1" in --region|--profile) shift 2 ;; *) args+=("$1"); shift ;; esac; done
set -- ${args[@]+"${args[@]}"}
echo "aws $*" >> "$MOCK_LOG"
all="$*"
opt() { local n="$1"; shift; while [ $# -gt 0 ]; do [ "$1" = "$n" ] && { echo "$2"; return; }; shift; done; }
case "$1 $2" in
  "sts get-caller-identity") echo "${MOCK_ACCOUNT:-$TEST_ACCOUNT}" ;;
  "configure get") echo "us-east-1" ;;
  "cloudformation describe-stacks")
    name="$(opt --stack-name "$@")"
    if [ "$name" = CDKToolkit ]; then [ -f "$MOCK_DIR/bootstrapped" ] && echo ok || exit 255; exit 0; fi
    case "$all" in
      *"OutputKey=='WebSocketURL'"*)  echo "wss://abc123.execute-api.us-east-1.amazonaws.com/prod" ;;
      *"OutputKey=='ViewerURL'"*)     echo "https://d111111abcdef8.cloudfront.net" ;;
      *"WebrtcServerInstanceId"*)     echo "i-0webrtc000000001" ;;
      *"CoturnInstanceId"*)           echo "i-0coturn000000002" ;;
      *"GetOperatorPasswordCommand"*) echo "aws secretsmanager get-secret-value --secret-id viewer-pw" ;;
      *) echo None ;;
    esac ;;
  "iam get-role")
    role="$(opt --role-name "$@")"
    case "$role" in
      GreengrassV2CoreDeviceRole) [ "${MOCK_GG_ROLE:-absent}" = absent ] && exit 255; echo "arn:aws:iot:*:111122223333:rolealias/x" ;;
      AutoHeal-SSMServiceRole-*)  echo role ;;
      *) exit 255 ;;
    esac ;;
  "iam list-role-tags") echo "${MOCK_GG_ROLE_STACKID:-}" ;;
  "secretsmanager get-secret-value")
    case "$(opt --query "$@")" in
      VersionId) echo "11111111-2222-3333-4444-555555555555" ;;
      *) echo "origin-verify-secret-value" ;;
    esac ;;
  "secretsmanager describe-secret")
    sid="$(opt --secret-id "$@")"
    case "$sid" in
      auto-heal/ngc-api-key)      [ "${MOCK_NGC_SECRET:-absent}" = present ] || exit 255; echo ok ;;
      auto-heal/webrtc-dcv-password) [ "${MOCK_DCV_SECRET:-absent}" = absent ] && exit 255
                                  case "$all" in *Tags*) echo "${MOCK_DCV_STACKID:-}" ;; *) echo ok ;; esac ;;
      *) exit 255 ;;
    esac ;;
  "secretsmanager create-secret")
    f="$(opt --secret-string "$@")"; f="${f#file://}"
    if [ -r "$f" ]; then cp "$f" "$MOCK_DIR/ngc_created"; echo "mode:$(stat -f %Lp "$f" 2>/dev/null || stat -c %a "$f")" > "$MOCK_DIR/ngc_mode"; else exit 1; fi ;;
  "ecr describe-images") [ "${MOCK_NIM_IMAGE:-absent}" = present ] || exit 255 ;;
  "service-quotas list-service-quotas") echo "ml.g6e.2xlarge for endpoint usage" ;;
  "ec2 describe-key-pairs") exit 255 ;;
  "ec2 describe-vpcs")
    case "$all" in
      *"length(Vpcs)"*) echo "${MOCK_VPC_COUNT:-1}" ;;
      *) [ "${MOCK_VPC:-present}" = present ] && echo vpc-0mock000000001 || echo None ;;
    esac ;;
  "ec2 describe-subnets") printf 'us-east-1a\tus-east-1b\tus-east-1a\tus-east-1b\n' ;;
  "ec2 describe-availability-zones") printf 'us-east-1a\tus-east-1b\tus-east-1c\n' ;;
  "ec2 describe-instance-type-offerings")
    # every requested type is offered in us-east-1a/b, except those in MOCK_OFFER_NONE
    f="$(opt --filters "$@")"; types="${f#Name=instance-type,Values=}"
    IFS=','; for t in $types; do
      case ",${MOCK_OFFER_NONE:-}," in *",$t,"*) continue ;; esac
      printf '%s\tus-east-1a\n%s\tus-east-1b\n' "$t" "$t"
    done ;;
  "ec2 describe-instance-types")
    for t in "$@"; do case "$t" in
      *.2xlarge) printf '8\t' ;; *.4xlarge) printf '16\t' ;; *.8xlarge) printf '32\t' ;; *.12xlarge) printf '48\t' ;;
    esac; done; echo ;;
  "service-quotas get-service-quota")
    case "$all" in
      *L-DB2E81BA*) echo "${MOCK_G_QUOTA:-128.0}" ;;
      *L-F678F1CE*) echo "${MOCK_VPC_QUOTA:-5.0}" ;;
    esac ;;
  # Test fixture only: placeholder key material, NOT a key (nothing parses it).
  "ec2 create-key-pair") echo "MOCK-EC2-KEY-MATERIAL-NOT-A-REAL-KEY" ;;
  "ssm get-parameter") echo "${MOCK_THING:-test-robot}" ;;
  "ssm create-activation") echo "11111111-2222-3333-4444-555555555555 ACTIVATIONCODE123" ;;
  "iot describe-thing"|"iot describe-role-alias"|"iot get-policy") echo ok ;;
  "iot list-thing-principals") if [ "${MOCK_THING_CERT:-no}" = yes ]; then echo "arn:aws:iot:us-east-1:111122223333:cert/old"; else echo None; fi ;;
  "iot describe-endpoint")
    case "$all" in *CredentialProvider*) echo "cred.credentials.iot.us-east-1.amazonaws.com" ;; *) echo "data-ats.iot.us-east-1.amazonaws.com" ;; esac ;;
  "iot create-keys-and-certificate")
    c="$(opt --certificate-pem-outfile "$@")"; p="$(opt --public-key-outfile "$@")"; k="$(opt --private-key-outfile "$@")"
    printf -- '-----BEGIN CERTIFICATE-----\nMOCKCERT\n-----END CERTIFICATE-----\n' > "$c"
    # Test fixture only: placeholder private-key content, NOT a key (nothing parses it).
    printf 'MOCKPUB\n' > "$p"; printf 'MOCK-IOT-PRIVATE-KEY-NOT-A-REAL-KEY\n' > "$k"
    echo "arn:aws:iot:us-east-1:111122223333:cert/abc123" ;;
  *) : ;;
esac
exit 0
STUB

cat > "$BIN/npx" <<'STUB'
#!/bin/bash
echo "npx $*" >> "$MOCK_LOG"
if [ "$1 $2" = "cdk bootstrap" ]; then touch "$MOCK_DIR/bootstrapped"; fi
exit 0
STUB
cat > "$BIN/npm"   <<'STUB'
#!/bin/bash
echo "npm $*" >> "$MOCK_LOG"; exit 0
STUB
cat > "$BIN/node"  <<'STUB'
#!/bin/bash
case "$1" in -p) echo 20 ;; --version) echo v20.11.0 ;; *) echo v20.11.0 ;; esac
STUB
cat > "$BIN/finch" <<'STUB'
#!/bin/bash
echo "finch $*" >> "$MOCK_LOG"
[ "$1 $2" = "vm status" ] && echo Running
exit 0
STUB
cat > "$BIN/curl"  <<'STUB'
#!/bin/bash
echo "curl $*" >> "$MOCK_LOG"
out=""; while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done
if [ -n "$out" ]; then printf -- '-----BEGIN CERTIFICATE-----\nMOCKROOTCA\n-----END CERTIFICATE-----\n' > "$out"; else echo "203.0.113.9"; fi
STUB
chmod +x "$BIN"/*

# The NIM image build script is replaced so the test never builds a 30 GB image.
mkdir -p "$TMP/repo"
cp -R "$ROOT/deploy.sh" "$ROOT/scripts" "$TMP/repo/"
mkdir -p "$TMP/repo/containers/cosmos3-nim-sagemaker" "$TMP/repo/IaC/node_modules" "$TMP/repo/src"
cp -R "$ROOT/src/edge" "$TMP/repo/src/edge"
cat > "$TMP/repo/containers/cosmos3-nim-sagemaker/build-and-push.sh" <<'STUB'
#!/bin/bash
echo "build-and-push $* cli=$CONTAINER_CLI ngc_set=$([ -n "${NGC_API_KEY:-}" ] && echo yes || echo no)" >> "$MOCK_LOG"
# the key must arrive through the environment, never as an argument
exit 0
STUB
chmod +x "$TMP/repo/containers/cosmos3-nim-sagemaker/build-and-push.sh"

# ---- helpers -------------------------------------------------------------------
check() { # check <description> <command...>
  local d="$1"; shift
  if "$@" >/dev/null 2>&1; then PASS=$((PASS+1)); printf '  PASS  %s\n' "$d"
  else FAIL=$((FAIL+1)); printf '  FAIL  %s\n' "$d"; fi
}
reset() {
  export MOCK_DIR="$TMP/state"; rm -rf "$MOCK_DIR"; mkdir -p "$MOCK_DIR"
  export MOCK_LOG="$MOCK_DIR/calls.log"; : > "$MOCK_LOG"
  export DEPLOY_OUT_DIR="$MOCK_DIR/dist"
  unset MOCK_ACCOUNT MOCK_GG_ROLE MOCK_GG_ROLE_STACKID MOCK_NGC_SECRET MOCK_DCV_SECRET MOCK_DCV_STACKID MOCK_NIM_IMAGE MOCK_THING_CERT NGC_API_KEY
  unset MOCK_VPC MOCK_VPC_COUNT MOCK_VPC_QUOTA MOCK_OFFER_NONE MOCK_G_QUOTA
}
deploy() { # deploy <args...>  -> runs deploy.sh under /bin/bash with the stubs first in PATH
  PATH="$BIN:$PATH" /bin/bash "$TMP/repo/deploy.sh" "$@" > "$MOCK_DIR/out.txt" 2>&1 < /dev/null
}
log_has()  { grep -q -- "$1" "$MOCK_LOG"; }
out_has()  { grep -q -- "$1" "$MOCK_DIR/out.txt"; }
cdk_calls() { grep '^npx cdk deploy' "$MOCK_LOG" | awk '{print $4}'; }
order_ok() { # order_ok StackA StackB ...  -> first occurrences appear in this order
  local prev=0 s n
  for s in "$@"; do
    n="$(cdk_calls | grep -n -x -- "$s" | head -1 | cut -d: -f1)"
    [ -n "$n" ] && [ "$n" -gt "$prev" ] || return 1
    prev="$n"
  done
}
call_for() { grep "^npx cdk deploy $1 " "$MOCK_LOG" | head -1; }
call_n()   { grep "^npx cdk deploy $1 " "$MOCK_LOG" | sed -n "$2p"; }

BASE=(--account "$TEST_ACCOUNT" --region us-east-1 --robot-name test-robot --operator ops --yes)

# =============================================================================
echo "1. Full deployment (everything on, mocked)"
reset
printf 'nvapi-TESTKEY-1234567890' > "$MOCK_DIR/ngc.key"
deploy "${BASE[@]}" --ngc-api-key-file "$MOCK_DIR/ngc.key" --kb-standby DISABLED
rc=$?
check "exit status 0" test "$rc" -eq 0
check "deploys in dependency order" order_ok NetworkStack SharedStorageStack GreengrassStack IotRuleStack StatusBusStack KvsStack KnowledgeBaseStack ViewerStack WebrtcStack DetectStack AgenticStack Cosmos3SageMakerStack TrainingStack ObservabilityStack
check "ViewerStack is deployed twice (first and final pass)" test "$(cdk_calls | grep -c -x ViewerStack)" -eq 2
check "CDK bootstrap runs once when the account is not bootstrapped" test "$(grep -c '^npx cdk bootstrap' "$MOCK_LOG")" -eq 1
check "bootstrap targets the chosen account/region" log_has "npx cdk bootstrap aws://$TEST_ACCOUNT/us-east-1"
check "every deploy carries account, region, robot name and operator" \
  test "$(grep '^npx cdk deploy' "$MOCK_LOG" | grep -c "account=$TEST_ACCOUNT.*region=us-east-1\|region=us-east-1.*account=$TEST_ACCOUNT")" -eq "$(grep -c '^npx cdk deploy' "$MOCK_LOG")"
check "robotThingName is passed to every stack" test "$(grep '^npx cdk deploy' "$MOCK_LOG" | grep -c 'robotThingName=test-robot')" -eq "$(grep -c '^npx cdk deploy' "$MOCK_LOG")"
check "operatorUsername is passed" log_has 'operatorUsername=ops'
check "Greengrass IAM role is created when absent" test -n "$(call_for GreengrassStack | grep createGreengrassIamRole=true)"
check "knowledge base gets the standby setting" test -n "$(call_for KnowledgeBaseStack | grep kbStandbyReplicas=DISABLED)"
check "WebrtcStack receives the origin-verify secret from the viewer" test -n "$(call_for WebrtcStack | grep 'originVerify=origin-verify-secret-value')"
check "WebrtcStack creates the DCV secret on a clean account" test -n "$(call_for WebrtcStack | grep createDcvSecret=true)"
check "final viewer pass reads the frame ALB and the chat endpoint" \
  test -n "$(call_n ViewerStack 2 | grep 'lookupFrameAlbDns=true' | grep 'wsEndpoint=wss://abc123.execute-api.us-east-1.amazonaws.com/prod')"
check "first viewer pass does not use the chat endpoint" test -z "$(call_n ViewerStack 1 | grep wsEndpoint)"
check "final viewer pass pins the origin-verify secret version" test -n "$(call_n ViewerStack 2 | grep 'originVerifyVersionId=11111111-2222-3333-4444-555555555555')"
check "…and never passes the secret value to the viewer" test -z "$(grep '^npx cdk deploy ViewerStack ' "$MOCK_LOG" | grep origin-verify-secret-value)"
check "observability gets the instance ids from the webrtc stack" \
  test -n "$(call_for ObservabilityStack | grep 'webrtcServerInstanceId=i-0webrtc000000001' | grep 'coturnInstanceId=i-0coturn000000002')"
check "observability gets the endpoint name" test -n "$(call_for ObservabilityStack | grep cosmos3EndpointName=cosmos3-nano-realtime)"
check "the CDK context cache is cleared between phases" test "$(grep -c 'cdk context --clear' "$MOCK_LOG")" -ge 3
check "NGC secret is created from a file, not a command-line value" test -f "$MOCK_DIR/ngc_created"
check "NGC secret content is the key" test "$(cat "$MOCK_DIR/ngc_created" 2>/dev/null)" = "nvapi-TESTKEY-1234567890"
check "NGC secret temp file was private (mode 600)" grep -q 'mode:600' "$MOCK_DIR/ngc_mode"
check "the NGC key never appears in any recorded command line" test -z "$(grep -r 'nvapi-TESTKEY' "$MOCK_LOG" "$MOCK_DIR/out.txt")"
check "the NIM image is built with the key in the environment" log_has 'build-and-push us-east-1 cli=finch ngc_set=yes'
check "isaac sim / cosmos transfer are NOT deployed by default" test -z "$(cdk_calls | grep -E 'IsaacSimStack|CosmosTransferStack')"
check "the robot is registered" log_has 'aws iot create-keys-and-certificate'
ZIP="$MOCK_DIR/dist/auto-heal-robot-test-robot-us-east-1.zip"
check "the robot zip is written" test -f "$ZIP"
check "the zip is owner-only (mode 600)" test "$(stat -f %Lp "$ZIP" 2>/dev/null || stat -c %a "$ZIP")" = "600"
check "the zip holds the installer, the kit and the private key" sh -c "unzip -l '$ZIP' | grep -q 'auto-heal-robot/install-robot.sh' && unzip -l '$ZIP' | grep -q 'kit/private.pem.key' && unzip -l '$ZIP' | grep -q 'kit/config.yaml'"
check "robot.env names the account, region and thing" sh -c "unzip -p '$ZIP' auto-heal-robot/robot.env | grep -q 'ACCOUNT_ID=$TEST_ACCOUNT' && unzip -p '$ZIP' auto-heal-robot/robot.env | grep -q 'REGION=us-east-1' && unzip -p '$ZIP' auto-heal-robot/robot.env | grep -q 'THING_NAME=test-robot'"
check "robot.env carries the SSM activation" sh -c "unzip -p '$ZIP' auto-heal-robot/robot.env | grep -q 'SSM_ACTIVATION_ID=11111111-2222-3333-4444-555555555555'"
check "config.yaml points at this region's IoT endpoints" sh -c "unzip -p '$ZIP' auto-heal-robot/kit/config.yaml | grep -q 'data-ats.iot.us-east-1' && unzip -p '$ZIP' auto-heal-robot/kit/config.yaml | grep -q 'thingName: \"test-robot\"'"
check "the zip has no test files or caches" sh -c "! unzip -l '$ZIP' | grep -E '__pycache__|test_.*\\.py'"
check "the summary prints the viewer URL" out_has 'https://d111111abcdef8.cloudfront.net'
check "the summary says how to verify the robot" out_has 'verify-robot.sh --region us-east-1'

# =============================================================================
echo "2. Dry run changes nothing"
reset
deploy "${BASE[@]}" --dry-run
check "exit status 0" test "$?" -eq 0
check "no stack is actually deployed" test -z "$(grep '^npx cdk deploy' "$MOCK_LOG")"
check "no secret / certificate / activation is created" test -z "$(grep -E 'create-secret|create-keys-and-certificate|create-activation|create-key-pair' "$MOCK_LOG")"
check "no bootstrap" test -z "$(grep '^npx cdk bootstrap' "$MOCK_LOG")"
check "the plan lists the cdk deploy commands" out_has 'dry-run.*cdk deploy ViewerStack'
check "the dry run reads no secret and pins no secret version" sh -c "! grep -q 'secretsmanager get-secret-value' '$MOCK_LOG' && ! grep -q 'originVerifyVersionId' '$MOCK_DIR/out.txt'"
check "no robot zip is written" test ! -e "$MOCK_DIR/dist"

# =============================================================================
echo "3. Account and region are explicit and verified"
reset; MOCK_ACCOUNT=999999999999 deploy "${BASE[@]}"
check "refuses when the credentials are for another account" test "$?" -ne 0
check "…and says which accounts differ" out_has '999999999999'
check "…and deploys nothing" test -z "$(grep '^npx cdk deploy' "$MOCK_LOG")"
reset; deploy --yes --region us-east-1
check "unattended mode without --account is refused" test "$?" -ne 0
reset; deploy --yes --account 111122223333
check "unattended mode without --region is refused" test "$?" -ne 0
reset; deploy "${BASE[@]/111122223333/1234}"
check "a malformed account id is refused" test "$?" -ne 0
reset; deploy --account 111122223333 --region mars --yes
check "a malformed region is refused" test "$?" -ne 0
reset; deploy "${BASE[@]}" --with-sim --admin-cidr 0.0.0.0/0
check "an admin CIDR of the whole internet is refused" test "$?" -ne 0

# =============================================================================
echo "4. Interactive prompts (a pty driver answers each prompt when it appears)"
reset
cat > "$MOCK_DIR/drive.py" <<'PY'
import os, pty, select, sys, time
script, = sys.argv[1:2]
# (text that must appear in the prompt, answer typed in response)
answers = [
    ("AWS CLI profile", ""),
    ("AWS account id to deploy to", "111122223333"),
    ("AWS region to deploy to", "us-east-1"),
    ("Robot name", "mybot"),
    ("operator username", "bob"),
    ("OpenSearch standby replicas", "DISABLED"),
    ("existing VPC", "n"),
    ("simulation GPU hosts", "n"),
    ("DevOps Agent space id", ""),
    ("Proceed with the deployment", "y"),
]
pid, fd = pty.fork()
if pid == 0:
    os.execv("/bin/bash", ["/bin/bash", script, "--skip-cosmos3"])
buf, i, t0 = b"", 0, time.time()
out = open(sys.argv[2], "wb")
while time.time() - t0 < 120:
    r, _, _ = select.select([fd], [], [], 1)
    if fd in r:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        out.write(data); buf += data
        if i < len(answers) and answers[i][0].encode() in buf:
            os.write(fd, (answers[i][1] + "\n").encode()); buf = b""; i += 1
os.waitpid(pid, 0)
print("answered", i, "of", len(answers))
PY
PATH="$BIN:$PATH" python3 "$MOCK_DIR/drive.py" "$TMP/repo/deploy.sh" "$MOCK_DIR/out.txt" > "$MOCK_DIR/drive.log" 2>&1
tr -d '\r' < "$MOCK_DIR/out.txt" > "$MOCK_DIR/out.clean"
check "asks for the account id (offering the credentials' account as the default)" grep -q 'AWS account id to deploy to \[111122223333\]' "$MOCK_DIR/out.clean"
check "asks for the region" grep -q 'AWS region to deploy to' "$MOCK_DIR/out.clean"
check "asks for the robot name, operator, OpenSearch setting, VPC, simulation and DevOps Agent" \
  sh -c "grep -q 'Robot name' '$MOCK_DIR/out.clean' && grep -q 'operator username' '$MOCK_DIR/out.clean' && grep -q 'standby replicas' '$MOCK_DIR/out.clean' && grep -q 'existing VPC' '$MOCK_DIR/out.clean' && grep -q 'simulation GPU hosts' '$MOCK_DIR/out.clean' && grep -q 'DevOps Agent space' '$MOCK_DIR/out.clean'"
check "all prompts were answered" grep -q 'answered 10 of 10' "$MOCK_DIR/drive.log"
check "shows the plan before deploying" grep -q 'Plan' "$MOCK_DIR/out.clean"
check "uses the typed robot name" log_has 'robotThingName=mybot'
check "uses the typed operator" log_has 'operatorUsername=bob'
check "deploys after the confirmation" test -n "$(grep '^npx cdk deploy' "$MOCK_LOG")"
if ! log_has 'operatorUsername=bob'; then echo "  ---- terminal output ----"; tail -25 "$MOCK_DIR/out.clean" | sed 's/^/  | /'; fi
reset
printf 'x' > /dev/null
PATH="$BIN:$PATH" python3 - "$TMP/repo/deploy.sh" "$MOCK_DIR/out2.txt" <<'PY'
import os, pty, select, sys, time
script, outp = sys.argv[1:3]
pid, fd = pty.fork()
if pid == 0:
    os.execv("/bin/bash", ["/bin/bash", script, "--skip-cosmos3", "--account", "111122223333", "--region", "us-east-1", "--robot-name", "r", "--operator", "o"])
buf = b""; sent = False; t0 = time.time(); out = open(outp, "wb")
while time.time() - t0 < 60:
    r, _, _ = select.select([fd], [], [], 1)
    if fd in r:
        try: d = os.read(fd, 4096)
        except OSError: break
        if not d: break
        out.write(d); buf += d
        for q, a in (("AWS CLI profile", "\n"), ("OpenSearch standby", "\n"), ("existing VPC", "\n"), ("simulation GPU", "\n"), ("DevOps Agent space", "\n"), ("Proceed with the deployment", "n\n")):
            if q.encode() in buf: os.write(fd, a.encode()); buf = b""; break
os.waitpid(pid, 0)
PY
check "answering 'no' at the confirmation deploys nothing" test -z "$(grep '^npx cdk deploy' "$MOCK_LOG")"

# =============================================================================
echo "5. Re-runs keep what the stacks own (CloudFormation would delete it otherwise)"
reset
MOCK_GG_ROLE=present MOCK_GG_ROLE_STACKID="arn:aws:cloudformation:us-east-1:111122223333:stack/GreengrassStack/uuid" \
MOCK_DCV_SECRET=present MOCK_DCV_STACKID="arn:aws:cloudformation:us-east-1:111122223333:stack/WebrtcStack/uuid" \
MOCK_NGC_SECRET=present MOCK_NIM_IMAGE=present MOCK_THING_CERT=yes deploy "${BASE[@]}"
check "role owned by this region's GreengrassStack: still declared" test -n "$(call_for GreengrassStack | grep createGreengrassIamRole=true)"
check "DCV secret owned by WebrtcStack: still declared" test -n "$(call_for WebrtcStack | grep createDcvSecret=true)"
check "existing NGC secret is not recreated" test -z "$(grep 'create-secret' "$MOCK_LOG")"
check "existing NIM image is not rebuilt" test -z "$(grep 'build-and-push' "$MOCK_LOG")"
check "a robot that already has a certificate is not given a second one" test -z "$(grep 'create-keys-and-certificate' "$MOCK_LOG")"
reset
MOCK_GG_ROLE=present MOCK_GG_ROLE_STACKID="arn:aws:cloudformation:eu-west-1:111122223333:stack/GreengrassStack/other" \
MOCK_DCV_SECRET=present MOCK_DCV_STACKID="" MOCK_NGC_SECRET=present MOCK_NIM_IMAGE=present deploy "${BASE[@]}"
check "role owned elsewhere: referenced, not recreated" test -z "$(call_for GreengrassStack | grep createGreengrassIamRole)"
check "secret not owned by the stack: not declared" test -z "$(call_for WebrtcStack | grep createDcvSecret)"

# =============================================================================
echo "6. Options"
reset; deploy "${BASE[@]}" --skip-cosmos3
check "--skip-cosmos3 omits the endpoint stack" test -z "$(cdk_calls | grep Cosmos3SageMakerStack)"
check "…and tells you about it" out_has 'Cosmos 3 endpoint was skipped'
check "…and observability gets no endpoint name" test -z "$(call_for ObservabilityStack | grep cosmos3EndpointName)"
reset; deploy "${BASE[@]}" --skip-cosmos3 --skip-robot
check "--skip-robot registers nothing" test -z "$(grep 'create-keys-and-certificate' "$MOCK_LOG")"
reset; deploy "${BASE[@]}" --skip-cosmos3 --with-sim --admin-cidr 198.51.100.4/32
check "--with-sim deploys both GPU hosts" order_ok IsaacSimStack CosmosTransferStack
check "…limited to the admin CIDR" test -n "$(call_for IsaacSimStack | grep adminCidr=198.51.100.4/32)"
check "…with an EC2 key pair parameter" test -n "$(call_for CosmosTransferStack | grep 'KeyPairName=auto-heal-keypair')"
check "…and the key pair file is private" sh -c "test \$(stat -f %Lp '$MOCK_DIR/dist/auto-heal-keypair-us-east-1.pem' 2>/dev/null || stat -c %a '$MOCK_DIR/dist/auto-heal-keypair-us-east-1.pem') = 600"
reset; deploy "${BASE[@]}" --skip-cosmos3 --with-sim
check "--with-sim with no CIDR opens nothing" test -z "$(call_for IsaacSimStack | grep adminCidr)"
reset; deploy "${BASE[@]}" --skip-cosmos3 --vpc-id vpc-0abc --private-subnets subnet-1,subnet-2 --azs us-east-1a,us-east-1b
check "an existing VPC is passed to the network stack" test -n "$(call_for NetworkStack | grep 'vpcId=vpc-0abc' | grep 'privateSubnetIds=subnet-1,subnet-2' | grep 'availabilityZones=us-east-1a,us-east-1b')"
reset; deploy "${BASE[@]}" --skip-cosmos3 --vpc-id vpc-0abc
check "an existing VPC without subnets is refused" test "$?" -ne 0
reset; deploy "${BASE[@]}" --skip-cosmos3 --devops-agent-space abc-123
check "the DevOps Agent space reaches observability" test -n "$(call_for ObservabilityStack | grep 'devopsAgentSpaceId=abc-123')"
reset; deploy "${BASE[@]}" --skip-cosmos3 --from agent
check "--from agent skips the earlier phases" test -z "$(cdk_calls | grep -E 'NetworkStack|KvsStack|WebrtcStack')"
check "…and starts at the agent" test "$(cdk_calls | head -1)" = "DetectStack"
reset; deploy "${BASE[@]}" --skip-cosmos3 --embed-user-pool us-east-1_ABC --embed-client cid123 --embed-origins https://a.example,https://b.example
check "when embedding is requested, the first viewer pass carries the context" test -n "$(call_n ViewerStack 1 | grep smartMachinesUserPoolId)"
check "--embed-* reaches BOTH viewer passes" test "$(grep '^npx cdk deploy ViewerStack' "$MOCK_LOG" | grep -c 'smartMachinesUserPoolId=us-east-1_ABC')" -eq 2
check "…with the origins as a JSON array" test -n "$(call_for ViewerStack | grep 'smartMachinesOrigins=\["https://a.example","https://b.example"\]')"
reset; deploy "${BASE[@]}" --skip-cosmos3
check "by default NO embedding context is passed to the viewer" test -z "$(grep '^npx cdk deploy ViewerStack' "$MOCK_LOG" | grep smartMachines)"
reset; deploy "${BASE[@]}" --skip-cosmos3 --permissions-boundary auto-heal-permissions-boundary --cfn-exec-policy arn:aws:iam::111122223333:policy/auto-heal-cfn-execution,arn:aws:iam::111122223333:policy/auto-heal-cfn-execution-2
rc=$?
check "--cfn-exec-policy on an account that is not bootstrapped stops before deploying" sh -c "[ $rc -ne 0 ] && ! grep -q '^npx cdk' '$MOCK_LOG'"
check "…and points to the administrator setup" out_has 'setup-deployment-iam.sh'
reset; touch "$MOCK_DIR/bootstrapped"; deploy "${BASE[@]}" --skip-cosmos3 --permissions-boundary auto-heal-permissions-boundary --cfn-exec-policy arn:aws:iam::111122223333:policy/auto-heal-cfn-execution,arn:aws:iam::111122223333:policy/auto-heal-cfn-execution-2
check "--permissions-boundary reaches every stack" test "$(grep '^npx cdk deploy' "$MOCK_LOG" | grep -c 'permissionsBoundary=auto-heal-permissions-boundary')" -eq "$(grep -c '^npx cdk deploy' "$MOCK_LOG")"
check "the boundary is never attached to the CDK execution role" test -z "$(grep -- '--custom-permissions-boundary' "$MOCK_LOG")"
reset; deploy "${BASE[@]}" --skip-cosmos3
check "by default no permissions boundary is passed" test -z "$(grep '^npx cdk deploy' "$MOCK_LOG" | grep permissionsBoundary)"
reset; deploy "${BASE[@]}" --embed-user-pool us-east-1_ABC
check "embedding needs both the pool and the client" test "$?" -ne 0
reset; deploy "${BASE[@]}" --skip-cosmos3
check "by default the frame path gets no TLS context" test -z "$(call_for WebrtcStack | grep -E 'frameDomain|frameCertArn')"
check "by default the knowledge base stays private" test -z "$(call_for KnowledgeBaseStack | grep -E 'kbPublicAccess|kbAdminRoleArn')"
reset; deploy "${BASE[@]}" --skip-cosmos3 --frame-domain frames.example.com --frame-cert-arn arn:aws:acm:us-east-1:111122223333:certificate/abc
check "--frame-domain/--frame-cert-arn reach the webrtc stack" test -n "$(call_for WebrtcStack | grep 'frameDomain=frames.example.com' | grep 'frameCertArn=arn:aws:acm:us-east-1:111122223333:certificate/abc')"
reset; deploy "${BASE[@]}" --frame-domain frames.example.com
check "TLS on the frame path needs both the domain and the certificate" test "$?" -ne 0
reset; deploy "${BASE[@]}" --skip-cosmos3 --kb-admin-role-arn arn:aws:iam::111122223333:role/kb-admin --kb-public-access
check "--kb-admin-role-arn and --kb-public-access reach the knowledge base" test -n "$(call_for KnowledgeBaseStack | grep 'kbAdminRoleArn=arn:aws:iam::111122223333:role/kb-admin' | grep 'kbPublicAccess=true')"
reset; deploy "${BASE[@]}" --dry-run
check "a dry run does not claim anything was deployed" out_has 'DRY RUN complete: nothing was created'
reset; deploy "${BASE[@]}" --from nonsense
check "an unknown --from phase is refused" test "$?" -ne 0

# =============================================================================
echo "7. One VPC and the simulation capacity pools"
reset; MOCK_VPC=absent MOCK_VPC_COUNT=5 MOCK_VPC_QUOTA=5.0 deploy "${BASE[@]}" --skip-cosmos3
check "no free VPC slot: refused before NetworkStack" test "$?" -ne 0
check "…with a clear message" out_has 'NetworkStack needs 1 free VPC'
check "…and nothing is deployed" test -z "$(grep '^npx cdk deploy' "$MOCK_LOG")"
reset; MOCK_VPC=absent MOCK_VPC_COUNT=4 MOCK_VPC_QUOTA=5.0 deploy "${BASE[@]}" --skip-cosmos3
check "one free VPC slot is enough" test "$?" -eq 0
check "…and the check says only 1 VPC is needed" out_has '4 of 5 in use; 1 is needed'
reset; deploy "${BASE[@]}" --skip-cosmos3 --with-sim
check "--with-sim: exit status 0" test "$?" -eq 0
check "prints the Isaac Sim type x AZ offering table" sh -c "grep -q 'Isaac Sim pool (priority order)' '$MOCK_DIR/out.txt' && grep -Eq 'g6\.4xlarge +yes +yes' '$MOCK_DIR/out.txt'"
check "prints the Cosmos Transfer table for the VPC's AZs only" sh -c "grep -Eq 'type +us-east-1a +us-east-1b *\$' '$MOCK_DIR/out.txt' && grep -Eq 'g6e\.12xlarge +yes +yes' '$MOCK_DIR/out.txt'"
check "the offering lookup runs before the sim stacks deploy" sh -c "awk '/describe-instance-type-offerings/{o=NR} /^npx cdk deploy IsaacSimStack/{d=NR} END{exit !(o && d && o<d)}' '$MOCK_LOG'"
check "default pools are left to the CDK app (no override passed)" test -z "$(grep '^npx cdk deploy' "$MOCK_LOG" | grep -E 'isaacSimInstanceTypes|cosmosTransferInstanceTypes')"
check "no VPC creation in the sim phase (NetworkStack deployed once, before the sim stacks)" test "$(cdk_calls | grep -c -x NetworkStack)" -eq 1
reset; deploy "${BASE[@]}" --skip-cosmos3 --with-sim --isaac-types g6e.4xlarge --cosmos-types g6e.8xlarge,g6e.4xlarge
check "--isaac-types reaches IsaacSimStack only" sh -c "echo '$(call_for IsaacSimStack)' | grep -q 'isaacSimInstanceTypes=g6e.4xlarge' && ! echo '$(call_for IsaacSimStack)' | grep -q cosmosTransferInstanceTypes"
check "--cosmos-types reaches CosmosTransferStack" test -n "$(call_for CosmosTransferStack | grep 'cosmosTransferInstanceTypes=g6e.8xlarge,g6e.4xlarge')"
check "…and the preflight checks the override list" log_has 'Values=g6e.8xlarge,g6e.4xlarge'
reset; deploy "${BASE[@]}" --skip-cosmos3 --with-sim --isaac-types 'G6 BAD'
check "an invalid --isaac-types is refused" test "$?" -ne 0
reset; MOCK_OFFER_NONE=g6e.4xlarge,g6e.8xlarge,g6e.2xlarge,g6e.12xlarge deploy "${BASE[@]}" --skip-cosmos3 --with-sim
check "a pool with no offered type stops the install" test "$?" -ne 0
check "…naming the override flag" out_has '--cosmos-types'
check "…before any sim stack deploys" test -z "$(cdk_calls | grep -E 'IsaacSimStack|CosmosTransferStack')"
reset; MOCK_G_QUOTA=16.0 deploy "${BASE[@]}" --skip-cosmos3 --with-sim
check "a low G and VT vCPU quota is a warning, not a stop" test "$?" -eq 0
check "…that names the quota" out_has 'L-DB2E81BA'
reset; MOCK_VPC=absent deploy "${BASE[@]}" --skip-cosmos3 --with-sim --dry-run
check "--dry-run --with-sim: exit status 0" test "$?" -eq 0
check "…prints the offering table (all region AZs before the VPC exists)" sh -c "grep -q 'dry run: auto-heal-vpc does not exist yet' '$MOCK_DIR/out.txt' && grep -Eq 'g6\.4xlarge +yes +yes +-' '$MOCK_DIR/out.txt'"
check "…lists the sim stack deploys without running them" sh -c "grep -q 'dry-run.*cdk deploy IsaacSimStack' '$MOCK_DIR/out.txt' && ! grep -q '^npx cdk deploy' '$MOCK_LOG'"

# =============================================================================
echo "8. register-robot.sh safety"
reset
PATH="$BIN:$PATH" /bin/bash "$TMP/repo/scripts/register-robot.sh" --region us-east-1 --thing-name test-robot --out "$MOCK_DIR/o" > "$MOCK_DIR/out.txt" 2>&1
check "builds a bundle" test -f "$MOCK_DIR/o/auto-heal-robot-test-robot-us-east-1.zip"
Z2="$MOCK_DIR/o/auto-heal-robot-test-robot-us-east-1.zip"
check "config.yaml is world-readable inside the bundle (the daemons run unprivileged)" sh -c "unzip -Z '$Z2' | grep 'kit/config.yaml' | grep -q '^-rw-r--r--'"
check "the private key is owner-only inside the bundle" sh -c "unzip -Z '$Z2' | grep 'kit/private.pem.key' | grep -q '^-rw-------'"
reset; MOCK_THING_CERT=yes PATH="$BIN:$PATH" /bin/bash "$TMP/repo/scripts/register-robot.sh" --region us-east-1 --thing-name test-robot --out "$MOCK_DIR/o" > "$MOCK_DIR/out.txt" 2>&1
check "refuses to mint a second certificate without --force" test "$?" -ne 0
check "…and mints nothing" test -z "$(grep 'create-keys-and-certificate' "$MOCK_LOG")"
reset; MOCK_ACCOUNT=999999999999 PATH="$BIN:$PATH" /bin/bash "$TMP/repo/scripts/register-robot.sh" --region us-east-1 --account 111122223333 --thing-name t --out "$MOCK_DIR/o" > "$MOCK_DIR/out.txt" 2>&1
check "refuses the wrong account" test "$?" -ne 0
reset; PATH="$BIN:$PATH" /bin/bash "$TMP/repo/scripts/register-robot.sh" --region us-east-1 --thing-name test-robot --out "$MOCK_DIR/o" --dry-run > "$MOCK_DIR/out.txt" 2>&1
check "--dry-run creates nothing" test -z "$(grep -E 'create-keys-and-certificate|create-activation' "$MOCK_LOG")"
# a failure after the certificate exists must remove it again
reset; mkdir -p "$MOCK_DIR/ro"; chmod 500 "$MOCK_DIR/ro"
PATH="$BIN:$PATH" /bin/bash "$TMP/repo/scripts/register-robot.sh" --region us-east-1 --thing-name test-robot --out "$MOCK_DIR/ro/sub" > "$MOCK_DIR/out.txt" 2>&1
rc=$?; chmod 700 "$MOCK_DIR/ro"
check "a failure after minting deactivates and deletes the certificate" sh -c "[ $rc -ne 0 ] && grep -q 'update-certificate' '$MOCK_LOG' && grep -q 'delete-certificate' '$MOCK_LOG'"

# =============================================================================
echo
echo "passed: $PASS   failed: $FAIL"
[ "$FAIL" -eq 0 ]
