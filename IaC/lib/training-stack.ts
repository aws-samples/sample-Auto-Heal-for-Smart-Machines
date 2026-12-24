import * as cdk from "aws-cdk-lib";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as s3n from "aws-cdk-lib/aws-s3-notifications";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { resolveAutoHealNetwork } from "./network-lookup";

/**
 * TrainingStack: Phase 0 closed-loop training infrastructure.
 *
 * - S3 bucket `auto-heal-training-<account>-<region>` for episode records + verified records. Each
 *   episode is self-contained under episodes/dt=<date>/<episode_id>/: the episode
 *   JSON (goal, plan, steps, robot_states, kb_context) plus frames/ (planner/detector
 *   input frames) and verify/ (side-camera keyframes copied out of KVS).
 * - Async dual-verifier Lambda: on each new episodes/*.json, samples KVS keyframes
 *   over the episode window, gets a Claude pass/fail label + a Cosmos intent-vs-actual
 *   narrative, writes an enriched record to verified/.
 * - The verifier Lambda runs in the auto-heal VPC (discovered from NetworkStack)
 *   with NAT egress so it can reach Bedrock and the Cosmos 3 SageMaker endpoint.
 * - Grants the AgentCore execution role write access to the bucket (episode logging).
 *
 * Design: docs/cosmos-closed-loop-training-design.md
 * Deploy:  npx cdk deploy -c stack=training -c region=us-east-2 -c account=<ACCOUNT_ID>
 */
export class TrainingStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // Network — discovered from NetworkStack (no hardcoded VPC/subnet/SG ids).
    // The verifier Lambda runs in-VPC with NAT egress to reach Bedrock + the
    // Cosmos 3 SageMaker endpoint. Deploy `-c stack=network` first.
    const net = resolveAutoHealNetwork(this, "Training");
    const vpc = net.vpc;
    const privateSubnets = net.privateSubnets;
    const sg = net.securityGroup;

    // --- Training bucket ---
    // Bedrock Claude is invocable only via a cross-region INFERENCE PROFILE whose id
    // is prefixed by the caller region's geo (us. / eu. / apac.). A hardcoded "us."
    // profile is invalid outside the US (InvokeModel: "provided model identifier is
    // invalid"), which made the Frankfurt verifier return camera verdict = unknown.
    // Derive the prefix from the concrete deploy region (context value, not the CFN
    // token) so the verifier uses the right profile in any region.
    const deployRegion =
      (this.node.tryGetContext("region") as string) || process.env.CDK_DEFAULT_REGION || "us-east-1";
    const geoPrefix =
      deployRegion.startsWith("eu-") ? "eu"
      : deployRegion.startsWith("ap-") ? "apac"
      : "us";
    const claudeModelId = `${geoPrefix}.anthropic.claude-sonnet-4-6`;

    const bucket = new s3.Bucket(this, "TrainingBucket", {
      // Region/account-scoped so a clean deploy in any region creates its OWN
      // bucket. A bare global `auto-heal-training` only ever exists in one region,
      // so a second-region agent would write cross-region and get AccessDenied.
      bucketName: `auto-heal-training-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      removalPolicy: cdk.RemovalPolicy.RETAIN, // training data — do not auto-delete
      lifecycleRules: [
        {
          // Frames/episodes age out after 180 days; keep the cheaper verified JSON longer.
          id: "expire-raw-episodes",
          prefix: "episodes/",
          expiration: cdk.Duration.days(180),
        },
        {
          id: "expire-frames",
          prefix: "frames/",
          expiration: cdk.Duration.days(180),
        },
      ],
    });

    // --- Verifier Lambda ---
    const verifier = new lambda.Function(this, "VerifierFn", {
      functionName: "auto-heal-training-verifier",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "verifier_lambda.handler",
      code: lambda.Code.fromAsset("../src/cloud/training"),
      timeout: cdk.Duration.minutes(5),
      memorySize: 512,
      vpc,
      vpcSubnets: { subnets: privateSubnets },
      securityGroups: [sg],
      environment: {
        TRAINING_BUCKET: bucket.bucketName,
        CLAUDE_MODEL_ID: claudeModelId,
        ROBOT_LOG_GROUP: "/auto-heal/robot/gst-webrtc-master",
        VERIFY_N_FRAMES: "10",
        VERIFY_FRAME_W: "640",
        VERIFY_FRAME_H: "360",
      },
      logRetention: logs.RetentionDays.TWO_WEEKS,
    });

    bucket.grantReadWrite(verifier);

    // KVS GetImages (verification-camera frames)
    verifier.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "kinesisvideo:GetDataEndpoint",
        "kinesisvideo:GetImages",
        "kinesisvideo:DescribeStream",
      ],
      resources: [
        `arn:aws:kinesisvideo:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:stream/auto-heal-rover-camera/*`,
      ],
    }));

    // Bedrock (Claude) for the authoritative label
    verifier.addToRolePolicy(new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel"],
      resources: [
        `arn:aws:bedrock:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:inference-profile/*`,
        `arn:aws:bedrock:*::foundation-model/*`,
      ],
    }));

    // SSM to resolve the Cosmos 3 SageMaker endpoint name (no hardcoded endpoint)
    verifier.addToRolePolicy(new iam.PolicyStatement({
      actions: ["ssm:GetParameter"],
      resources: [`arn:aws:ssm:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:parameter/auto-heal/*`],
    }));

    // Cosmos 3 Nano SageMaker endpoint invocation (intent-vs-actual narrative). The
    // EC2 vLLM server is retired; Cosmos 3 inference is the SageMaker endpoint.
    verifier.addToRolePolicy(new iam.PolicyStatement({
      actions: ["sagemaker:InvokeEndpoint"],
      resources: [
        `arn:aws:sagemaker:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:endpoint/cosmos3-nano-realtime`,
      ],
    }));

    // CloudWatch Logs read: the robot's first-person log (shipped via MQTT/IoT certs)
    // is a verification input alongside the camera.
    verifier.addToRolePolicy(new iam.PolicyStatement({
      actions: ["logs:FilterLogEvents", "logs:GetLogEvents", "logs:DescribeLogStreams"],
      resources: [
        `arn:aws:logs:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:log-group:/auto-heal/robot/gst-webrtc-master:*`,
      ],
    }));

    // S3 trigger: new episode record → verifier
    bucket.addEventNotification(
      s3.EventType.OBJECT_CREATED,
      new s3n.LambdaDestination(verifier),
      { prefix: "episodes/", suffix: ".json" }
    );

    // --- Grant the AgentCore execution role write access (episode logging) ---
    // Referenced by the region-qualified name to stay decoupled from AgenticStack.
    const agentCoreRoleArn = `arn:aws:iam::${cdk.Aws.ACCOUNT_ID}:role/auto-heal-agentcore-execution-${cdk.Aws.REGION}`;
    new iam.ManagedPolicy(this, "AgentCoreTrainingWrite", {
      managedPolicyName: `auto-heal-training-agentcore-write-${cdk.Aws.REGION}`,
      roles: [iam.Role.fromRoleArn(this, "ImportedAgentCoreRole", agentCoreRoleArn, { mutable: false })],
      statements: [
        new iam.PolicyStatement({
          sid: "WriteEpisodes",
          actions: ["s3:PutObject", "s3:PutObjectTagging"],
          resources: [
            `${bucket.bucketArn}/episodes/*`,
            `${bucket.bucketArn}/frames/*`,
            // Side-camera verification keyframes copied out of KVS per episode.
            `${bucket.bucketArn}/verify/*`,
            // Detection audit: frame + Cosmos/Claude detections + reconciliation metrics
            // written by the agent's detect_objects cross-check for debugging/quality.
            `${bucket.bucketArn}/detect-audit/*`,
          ],
        }),
      ],
    });

    new cdk.CfnOutput(this, "TrainingBucketName", { value: bucket.bucketName });
    new cdk.CfnOutput(this, "VerifierFunctionName", { value: verifier.functionName });
  }
}
