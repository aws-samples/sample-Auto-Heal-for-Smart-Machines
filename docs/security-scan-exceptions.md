# Security scan: accepted exceptions and open items

Scans reviewed: `ddbd76e5-eef4-49ff-848b-dceab58d61f0`, `4ac6eaf5-3b33-40a7-b47f-1e1e6f52202b`,
`32ce30a1-e973-4fb0-ab31-fdd43687cde2` and `1999178b-1613-4de2-95e1-1024f860c102`
(HolmesContentSecurityReviewBaselinePolicy v3), and the AWS Guardian PCSR re-reviews of `c457f53`
(findings G-H1..G-M3) and `8eb0916` (re-review #3).

This file records the scanner findings that are **accepted without a code change**, why, and
the findings that are **still open**. Each accepted line in the code carries an inline `# nosec` /
`# nosemgrep` marker with a one-line reason. The scan still reports a finding that carries a
marker (as "suppressed"), so high-severity findings are fixed in code rather than marked.
Review this file again before each publication scan.

## Accepted exceptions

| Finding | Where | Why it is acceptable |
|---|---|---|
| Bandit B104: bind to all interfaces | `src/cloud/agentic/agents/main.py`, `src/cloud/agentic/mcp_server/run.py`, `src/cloud/webrtc/frame_server.py`, `src/cloud/webrtc/gst_webrtc_viewer.py` | Container entrypoints and an EC2 service. A container must listen on all interfaces to be reachable; the frame server's security group allows port 8001 only from the frame ALB and the VPC. Binding to localhost would break the service. |
| Bandit B310 / Semgrep insecure-transport: `urlopen` over HTTP | `src/cloud/agentic/app.py`, `src/cloud/detect-lambda/cosmos3_provision.py`, `frame_proxy.py`, `index.py` | The URL is fixed by the code: the in-VPC frame server, whose private IP comes from SSM `/auto-heal/cosmos3/private-ip`. The server's security group admits only the VPC. |
| Bandit B310 | `src/cloud/operator-password-lambda/index.py` | The CloudFormation custom-resource response URL (a presigned HTTPS S3 URL supplied by CloudFormation). |
| Bandit B603 / B607 (low): subprocess with an argument list | `src/cloud/training/eval_harness.py`, `src/digital-twin/object_swap_pipeline.py`, `src/edge/updater/auto_heal_update.py`, `src/edge/updater/publish_release.py`, `src/edge/voice/voice_command.py`, `src/edge/webrtc/gst_webrtc_master.py` | Every call passes a literal argument list (no `shell=True`) whose program is a fixed name or path; the arguments are constants, unit names or paths already validated against the update manifest's allowlist. Spoken text is passed after `--`, so it is never read as an option. Each call carries a `# nosec B603` marker with its reason. Semgrep reports none of these. |
| Bandit B615: `from_pretrained` revision | `src/cloud/training/eval_harness.py`, `src/cloud/training/finetune/train.py` | The base model is pinned to a Hugging Face commit (`base_model_revision` in `finetune/config.yaml`, `AH_BASE_MODEL_REVISION` in `eval_harness.py`). Bandit only accepts a hash written in the call itself, so these calls carry `# nosec B615`. |
| Bandit B108: fixed path under `/dev/shm` | `src/edge/updater/auto_heal_update.py`, `src/edge/webrtc/gst_webrtc_master.py` | `/dev/shm/auto-heal-carrying` is an empty flag file. The robot service creates it while it holds an object, and the updater refuses to restart the service while it exists. Both processes must agree on the path, and nothing is read from the file. The worst a local user could do is block an update by creating it. |
| Semgrep `insufficient-rsa-key-size` (RSA 2048) | `src/cloud/frame-keygen-lambda/index.py`, `src/cloud/frame-cookie-lambda/test_cookies.py` | CloudFront signed URLs and signed cookies accept RSA 2048 or ECDSA public keys only, so a larger RSA key would be rejected. |
| ACAT External3PDownload (informational) | `IaC/lib/userdata/webrtc-server-userdata.sh`, `IaC/lib/cosmos-transfer-stack.ts`, `IaC/lib/isaac-sim-stack.ts`, `src/edge/setup/install-robot.sh` | ACAT reports every download of third-party software, and it has no inline suppression. Each download is a vendor installer that is not on PyPI or npm, needed by the host it runs on, and checked before it runs:<br>- **NICE DCV** (AWS download host `d1uj6qtbmh3dt5.cloudfront.net`), the remote desktop on the frame server and the GPU hosts. Each bundle is checked against its SHA-256 before it is installed.<br>- **NVIDIA Isaac Sim 5.1.0** standalone zip, the simulator on the Isaac Sim host (`isaac-sim-stack.ts`).<br>- **Isaac Sim ROS 2 workspaces**, tag `IsaacSim-5.1.0`, checked against its commit; the ROS bridge on the Isaac Sim host.<br>- **NVIDIA Cosmos Transfer 2.5**, tag `v1.5.4`, checked against its commit; the video augmentation model on the Cosmos Transfer host. Its tools `uv`, `rust-just` and `huggingface_hub[cli]` are installed at exact versions.<br>- **AWS KVS producer SDK**, tag `v3.7.0`, checked against its commit; the camera stream on the robot (`install-robot.sh`).<br>The GPU hosts are optional sample hosts (`--with-sim`). |
| ACAT SecureCdkBsc43Violation (S3 access logging) | `IaC/lib/iot-rule-stack.ts`, `IaC/lib/webrtc-stack.ts` | Both stacks import the shared bucket by name (the IoT rule writes to it; WebrtcStack stages the frame server's boot files into it). Access logging is configured where the bucket is defined, in `SharedStorageStack` (`auto-heal-shared-logs-<account>-<region>`). ACAT has no inline suppression. |
| S3 access logging on the access-log bucket | `IaC/lib/shared-storage-stack.ts` (`SharedBucketAccessLogs`) | It is the log destination. Logging a log bucket to itself or another bucket only produces logs of log delivery. It blocks public access, requires TLS, uses bucket-owner-enforced ownership and expires objects after 90 days. |
| Service-level wildcards in the permissions boundary (rubric, medium) | `IaC/lib/deployment-iam-stack.ts` (`auto-heal-permissions-boundary`) | A boundary is a ceiling and grants nothing. Each role's own policy is least-privilege, and the boundary allows no IAM action except `iam:PassRole` on solution roles. `docs/iam/README.md` explains how to narrow it. The CloudFormation execution policies no longer use service wildcards (G-M4). |
| `unsafeUnwrap()` on the origin-verify secret (Guardian, low) | `IaC/lib/viewer-stack.ts` (`OriginVerifySecret`, CloudFront `X-Origin-Verify` header); `IaC/lib/webrtc-stack.ts` (frame ALB listener rule) | The secret is 32 random characters generated by Secrets Manager (`auto-heal/cloudfront-origin-verify`); it is never in source. A CloudFront custom origin header takes a plain string, so the template carries a `{{resolve:secretsmanager:…}}` dynamic reference that CloudFormation resolves at deploy time. The value is then readable by anyone with `cloudfront:GetDistributionConfig`. An ALB header condition needs a literal, so `deploy.sh` reads the secret and passes it as `-c originVerify`. It is therefore readable in several places: in the ALB rule (`elasticloadbalancing:DescribeRules`), in the `WebrtcStack` template (`cloudformation:GetTemplate`), in the template copy CDK uploads to the bootstrap assets bucket (`cdk-hnb659fds-assets-<account>-<region>`), and in the local `cdk.out`. The header is defense in depth and grants no AWS access. The frame ALB is internal and reachable only through the CloudFront VPC origin, `/frame*` also requires CloudFront signed cookies, and the header only shows that a request came through this distribution. Rotate it as described below. |

### Rotating the origin-verify secret

The CloudFront header and the ALB rule must carry the same value. Live camera frames return 403
from the end of the `webrtc` phase until the `viewer2` phase has updated CloudFront. The
`agent` phase runs between them, so this can take tens of minutes on a host without a warm
Docker cache. Nothing else is affected.

1. Store a new value (the AWS CLI command prints the new `VersionId`):

   ```bash
   aws secretsmanager put-secret-value --region <region> --secret-id auto-heal/cloudfront-origin-verify \
     --secret-string "$(aws secretsmanager get-random-password --region <region> \
       --password-length 32 --exclude-punctuation --query RandomPassword --output text)"
   ```

2. Re-run the install from the WebRTC phase with the flags you installed with:
   `./deploy.sh <same flags> --from webrtc`. The `webrtc` phase gives the frame ALB the new
   value.
3. The `viewer2` phase of the same run updates CloudFront. It passes the secret's current
   `VersionId` as `-c originVerifyVersionId`. That changes the template, so CloudFormation
   resolves the new value. Without a template change, CloudFormation would keep the old one.
   The later phases are idempotent.

Rotate after anyone who could read the distribution config or the `WebrtcStack` template
leaves the team, and whenever the value may have been exposed. Rotation does not remove old
template copies from the bootstrap assets bucket. Delete them (`cdk gc`, or a lifecycle rule
on that bucket) if the old value must not stay readable there.

## Resolved

| ID | Finding | Resolution |
|---|---|---|
| P0-1 | Hardcoded HuggingFace token | `Notebook/` removed (experimental, not part of the CDK stacks). **Revoke the token**: it is still in Git history. |
| P0-2 | Mutating SageMaker / EC2 actions on `Resource: "*"` | Scoped to exact endpoint, endpoint-config and model ARNs; `ec2:StartInstances` limited by `Name` tag. |
| P0-3 | `greengrass:*` and MQTT on `*` | Least-privilege robot policy based on the AWS minimal Greengrass V2 core-device policy. |
| P0-4 | CloudFront → frame ALB over HTTP; ALB port 80 open to the internet | The frame ALB is internal (private subnets, ingress from the VPC CIDR only) and CloudFront reaches it through a CloudFront VPC origin. `--frame-domain` + `--frame-cert-arn` make the hop HTTPS-only (TLS 1.2, no port 80). |
| P0-5 | `frame_push.py` default public HTTP URL | `--url` required; HTTPS only (HTTP only to loopback). |
| P0-6 | Predictable `auto-heal-training` bucket | Always `auto-heal-training-<account>-<region>` (or `$TRAINING_BUCKET`); `ExpectedBucketOwner` in the dataset builder. |
| P0-7 | Password and user content in logs | Shell tracing off around secrets; prompts, events and transcripts logged as lengths/keys only. `test_ice_candidates.py` prints the TURN host and port, never the credential. |
| P1-1 (part) | `s3:*` on the sim host roles; `AmazonSageMakerFullAccess` on the object-detection endpoint role | Mountpoint actions on the sim hosts; endpoint roles scoped to their DLC image, model artifacts, log group and SageMaker metric namespaces (`IaC/lib/sagemaker-endpoint-role.ts`, `deploy_owlvit_endpoint.py`). |
| P1-2 | Unpinned dependencies | Exact pins in every requirements file, `pyproject.toml`, the frame-server user data, the robot installer, the Greengrass recipes and the READMEs; `transformers` from a release, never git main; `package.json` matches `package-lock.json`. |
| P1-3 | No non-production disclaimer; real account ids | README notice and Scope and limitations section; account ids replaced with `<ACCOUNT_ID>`; IoT endpoint replaced with `IOT_ENDPOINT` / `<YOUR_IOT_DATA_ENDPOINT>`. |
| P1-4 | Public OpenSearch Serverless collection and dashboard; account root in the data access policy | VPC endpoint only by default (`-c kbPublicAccess=true` opts in to the public endpoint), no dashboard access, principals are the AgentCore role and an optional `-c kbAdminRoleArn`. |
| P1-5 | Real IP addresses and a personal session-notes file | `webrtc_master.py` reads `ICE_CANDIDATE_ADDRESSES`; `test_ice_candidates.py` reads `STUN_URL`; `docs/session-context-2026-08-05.md` is removed (it remains in Git history). |
| P1-6 | `dangerouslySetInnerHTML` / `innerHTML` | The chat inserts DOMPurify's sanitized DOM fragment; `architecture-diagram.html` builds its SVG, labels and captions with DOM APIs. |
| P2-1 | SHA-1 dedup key in `build_dataset.py` | SHA-256. |
| P2-2 | RSA-SHA1 CloudFront signed cookies | `frame-cookie-lambda` signs with RSA-SHA256 and sets `CloudFront-Hash-Algorithm=SHA256`. |
| P2-3 | `exec()` in the robot unit tests | `src/edge/webrtc/source_extract.py` writes the extracted statements to a temporary module and imports it with `importlib`. |
| P2-4 | Subprocess calls built from variables (Semgrep `dangerous-subprocess-use-audit`) | `run_pipeline.py` calls each stage's `main(argv)` in-process; `auto_heal_update.py` checks Python syntax with `compile()`; `eval_harness.py`, `voice_command.py` and `object_swap_pipeline.py` pass literal argument lists with fixed programs (Bandit's low B603/B607 remain and are accepted above). `eval_harness.py`'s fallback install is pinned and its tarball extraction uses `filter="data"`. |
| P2-5 | Hand-written IMDS requests in `gst_webrtc_viewer.py` | Region from botocore's `InstanceMetadataRegionFetcher` (IMDSv2); still no hardcoded default. |
| P2-6 | Logger credential warning; operator goal text in logs | `operator-password-lambda` logs only the user pool; `orchestrator.py` and `app.py` log the goal's length, not its text. |
| P2-7 | World-readable robot private key; unpinned pip upgrade | The device key is `0640 root:auto-heal-iot`, a group holding only `ggcore` and the robot user (`provision-backend.sh`, `install-robot.sh`); `install_service.sh` pins `pip==26.3`. |
| P1-1 (Cosmos 3) | `AmazonSageMakerFullAccess` on the Cosmos 3 endpoint role | Scoped to its NIM repository, its log group, the SageMaker metric namespaces and `nim-peft/` in the training bucket. |
| G-H1 | Internal operational notes (`docs/SESSION-CONTEXT.md`) | Removed from the tree. It remains in Git history from commit `29080fd`; see "Still open". |
| G-H2 | README recommended an administrator role | `docs/iam/README.md` and `scripts/setup-deployment-iam.sh`: a permissions boundary on every role the stacks create, a scoped CloudFormation execution policy for the CDK bootstrap instead of `AdministratorAccess`, and an `auto-heal-deployer` policy for the installer (`deploy.sh --permissions-boundary` / `--cfn-exec-policy`). `IaC/test/deployment-iam.test.ts` checks them against every synthesized role, resource type and scripted AWS CLI call. |
| G-H3 / P1-1 (MLOps) | `AmazonSageMakerFullAccess` on the MLOps role | Split into a pipeline/job role and a Studio user role with customer-managed least-privilege policies (`IaC/lib/mlops-policies.ts`, `IaC/test/mlops-roles.test.ts`). |
| G-M1 | Secrets rendered into resource configuration (`unsafeUnwrap`) | `NGC_API_KEY` is read by the NIM container from Secrets Manager at start (execution role, image `1.7.0-shim2`); the model definition carries only the secret name. `HF_TOKEN` was only in the legacy Cosmos Reason 2 stack, which is removed. |
| G-M2 | Unpinned install sources in `install-robot.sh` | Greengrass Lite pinned to v2.7.0 with a per-architecture SHA-256; SSM agent pinned to 3.3.5828.0 with its GPG signature checked against AWS's published key (bundled, fingerprint checked); KVS producer SDK pinned to v3.7.0 and checked against its commit. |
| G-M3 | Full event logged by `cosmos-lifecycle-lambda` | The legacy Cosmos Reason 2 lifecycle and detection Lambdas and stacks are removed (not deployed by `deploy.sh`). |
| G-M4 | CloudFormation execution policy granted `svc:*` on `Resource "*"` for about 24 services | No service wildcards remain. The policies grant the published CloudFormation handler actions for each resource type the stacks create (`IaC/lib/cfn-exec-permissions.json`, from `IaC/scripts/gen-cfn-exec-permissions.py`). S3, DynamoDB, Secrets Manager, SSM, SNS, ECR, Lambda invoke and STS are scoped to project ARNs, and IAM to project roles that carry the boundary. KMS is limited by `kms:ViaService` and `kms:GrantIsForAWSResource`, and Route 53 record changes to OpenSearch Serverless names. Handler actions for features the stacks do not use are left out. Lambda function actions are scoped to solution functions. EFS deletes are limited to the SageMaker domain's file system, and changes to existing EC2 instances to instances that carry a solution stack's `aws:cloudformation:stack-name` tag. Everything else is limited to the deployment region with `aws:RequestedRegion`, except CloudFront and the Route 53 hosted-zone actions, which are global. Tests check that every remaining handler action is allowed, that no `svc:*` is present, and that the guard rails sit in the first policy. |
| S4-H1 | CloudFormation execution policy: changes and deletes on `Resource "*"` limited only by region (scan `1999178b`) | 86 change and delete actions are allowed only on resources tagged `aws:cloudformation:stack-name` with a solution stack, and only CloudFormation can set that tag. Each is an action where IAM accepts a resource tag (AWS Service Authorization Reference), used only by resource types that CloudFormation tags (`tagging.cloudFormationSystemTags` in the resource schema), and acting on that resource itself, not on children the service creates (such as an AgentCore runtime's workload identity). The list is `_stackTagScoped` in `cfn-exec-permissions.json`. S3, DynamoDB, Secrets Manager, SSM, SNS, ECR, STS, KMS and EFS keep their tighter statements. Route 53 hosted zones can be created only as private zones for VPCs in the deployment region (`route53:VPCs`), and the other zone actions are on hosted-zone ARNs. CloudFront uses `Resource "*"` only for creates and lists, which have no resource type. What stays on region-only `Resource "*"` is creates, reads, tagging, rules added to existing resources (for example `ec2:AuthorizeSecurityGroupIngress`), and resource types CloudFormation does not tag. A "sample scope" note at those statements and in `docs/iam/README.md` says to narrow them before production use. The tests check the actions only. One deploy, update and delete of every stack in a sandbox account, with CloudTrail filtered for `AccessDenied` from the CloudFormation execution role, is still needed to show that no condition blocks a real deployment. |
| S4-M1 | Unpinned tools and repository on the Cosmos Transfer host | `uv` 0.13.17 (versioned installer), `rust-just` 1.59.0 and `huggingface_hub[cli]` 2.5.0 are exact versions with no upgrade flag. Cosmos Transfer 2.5 is cloned at `v1.5.4` and checked against its commit before anything from it runs. The Isaac Sim ROS 2 workspaces get the same treatment (`IsaacSim-5.1.0`). |
| S4-M2 | `aoss:APIAccessAll` on every collection | Limited to the knowledge-base collection's ARN; the data access policy stays as the second control. |
| S4-M3 | CloudFront key-management actions on `Resource "*"` in the keygen Lambda role | CloudFront public keys and key groups have no IAM resource type: Create, Get and Delete accept only `Resource "*"` (Service Authorization Reference), so ARN scoping is not possible. The statement is split into create and clean-up parts. The name check is in the Lambda code: it deletes only the key group and public keys it named (`<NamePrefix>-*`), tested in `src/cloud/frame-keygen-lambda/test_keygen.py`. IAM still allows the role to delete any public key or key group in the account, because CloudFront offers no resource type for them. |
| S4-M4 | Unpinned `pip install` in the `gst_webrtc_master.py` docstring | The docstring points at `src/edge/webrtc/requirements.txt`, which now also pins `paho-mqtt` and `PyYAML` (the same versions `install-robot.sh` installs). |
| S4-L1 | Semgrep account id and gitleaks findings in tests; HTTP in the Cosmos 3 probe | The test account comes from one helper (`IaC/test/test-env.ts`, overridable with `AUTOHEAL_TEST_ACCOUNT`), which also builds the VPC lookup fixture. The example access key id in `test_redact.py` is assembled at run time. The fake CloudFront key-pair id in `test_cookies.py` is `test-key-pair-id`. The SSM agent's public GPG fingerprint variable no longer has `KEY` in its name. `cosmos3_detect_objects.py` uses HTTPS, with plain HTTP allowed only to loopback (`--insecure-loopback`, an SSM port-forward). Also fixed although the scan did not report them: the Hugging Face base model is pinned to a commit (Bandit B615), and training and Isaac Sim scripts write to a private temporary directory or their output directory instead of fixed `/tmp` paths (Bandit B108). |
| S5-H1 | `RegionalResourceTypes` statements: creates and changes to existing resources on `Resource "*"`, limited only by region (rubric re-scan of `b995727`) | Those statements are gone. Creates need the `project = auto-heal` request tag, which `IaC/lib/project-tags.ts` puts on every resource, and a test checks every resource of a tag-on-create type carries it. Changes to existing solution resources need CloudFormation's stack tag. The other resource types an action touches are limited to their ARNs in this account and region. Only `RegionalNoResourceType` (actions the Service Authorization Reference gives no resource type, or does not list) and reads keep `Resource "*"`, with the region condition. `docs/iam/README.md` lists each wildcard write; a test fails if any other write lands there. The execution policies now use all ten managed-policy slots (the default per-role quota). Create-or-update calls (`PutMetricAlarm`, `PutDashboard`, `PutRule`) are allowed either with the request tag or on the existing stack resource. Not proven offline: a sandbox deploy, update and delete of every stack, with CloudTrail filtered for `AccessDenied` from the CloudFormation execution role, must confirm that no condition blocks a real deployment. Check in particular the GPU host Auto Scaling groups (launch template), alarm, dashboard and rule updates, and re-bootstrapping an account that had `AdministratorAccess`. |

## Still open

| ID | Finding | Why it is open |
|---|---|---|
| G-H1 (history) | Removed files, internal notes and the old Hugging Face token remain in Git history | Needs a squashed publication or a history rewrite by the repository owner (see below). Revoke the token regardless. |
| P1-2 (rest) | Transitive Python dependencies are not hash-locked | Direct packages are pinned. Hash-pinned lock files need one per platform (x86 cloud hosts, ARM64 Jetson, GPU training container). |

### Purging history (repository owner)

The working tree is clean. The removed files and values are only in history:
- the Hugging Face token (`Notebook/`, commit `29080fd`);
- internal notes, including a CloudFront URL and an `isengardcli --role Admin` command
  (`docs/SESSION-CONTEXT.md`, `docs/session-context-2026-08-05.md`);
- the real account ids and IoT endpoint that `3e5a54b` and `e937e65` replaced.

**Revoke the Hugging Face token first.** Rewriting history does not un-leak it.

Pushing a clean `main` into this GitLab project is not enough. The old commits stay reachable
from the other branches (`feature/single-vpc-capacity-pool`, `fix/security-scan-remediation`,
`fix/security-scan-round2`, `fix/guardian-pcsr-review`) and from GitLab's hidden merge-request
and keep-around refs. Housekeeping prunes only unreachable objects, so it does not remove
them.

**Preferred: publish a single squashed commit to a new, empty project.** After the fixes are
merged to `main`, publish one commit that holds the tree of `main` and nothing else:

```bash
git fetch origin
c=$(git commit-tree "origin/main^{tree}" -m "Initial publication of the Auto-Heal sample")
git push <new-empty-project-remote> "$c:refs/heads/main"
```

Pushing `$c` to a branch of this project (for example `publish/clean`) is useful for review,
but it purges nothing. Once the new project is the published one, archive or delete this one.

**Alternative: clean this project in place.** Run one filter-repo pass, so that
`commit-map` maps the original commits to the final ones:

```bash
git clone --mirror git@ssh.gitlab.aws.dev:sauppal/Autoheal-Clean-Install.git && cd Autoheal-Clean-Install.git
git filter-repo --invert-paths \
  --path docs/SESSION-CONTEXT.md --path docs/session-context-2026-08-05.md --path Notebook/ \
  --replace-text ../replacements.txt   # one "old==>new" line per account id / IoT endpoint
git push --force origin 'refs/heads/*' 'refs/tags/*'   # after unprotecting the branches
```

Then delete the stale branches that should not survive. Upload `filter-repo/commit-map` in
**Settings → Repository → Repository cleanup**. That step removes the merge-request and
keep-around refs and runs garbage collection. `replacements.txt` holds the old values, so
delete it afterwards and never commit it. In both cases every existing clone and fork still
has the old history, and each one must re-clone.
