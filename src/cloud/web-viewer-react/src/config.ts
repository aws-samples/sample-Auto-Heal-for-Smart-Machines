/**
 * Viewer configuration — maps the old vanilla `config.js` (window.VIEWER_CONFIG)
 * to Vite env vars. All values are public client identifiers (no secrets), shipped
 * to the browser exactly as the previous viewer did.
 *
 * Phase 0: standalone AutoHeal viewer against the UNCHANGED AutoHeal backend.
 */

export interface EmbedConfig {
  /** Identity-pool login key of the parent user pool: cognito-idp.<region>.amazonaws.com/<poolId>. */
  providerName: string;
  /** Exact origins allowed to frame this app and send it a token. */
  allowedParentOrigins: string[];
}

export interface ViewerConfig {
  appTitle: string;
  region: string;
  userPoolId: string;
  userPoolClientId: string;
  identityPoolId: string;
  kvsStreamName: string;
  iotEndpoint: string;
  detectTopic: string;
  armJointsTopic: string;
  /** Simulated arm pose published by Isaac Sim (the twin's "Sim" source). */
  simArmJointsTopic: string;
  /** Odometry topic the digital twin uses to spin the wheels when driving. */
  odomTopic: string;
  wsEndpoint: string;
  frameServerUrl: string;
  detectLambda: string;
  iotPolicyAttachLambda: string;
  /** Cookie-minting Lambda for the CloudFront /frame* signed-cookie gate (optional). */
  frameCookieLambda?: string;
  urdfUrl: string;
  /** Shared S3 bucket that holds iot-data/ (lidar scans, sensor sink). */
  sharedBucket: string;
  /**
   * Embedded mode (iframe inside SmartMachines). When set and the app is framed by
   * an allowlisted origin, the parent's Cognito ID token is used instead of the
   * login form. Written to /app-config.json by ViewerStack.
   */
  embed?: EmbedConfig;
  /** Populated at runtime from /runtime-config.json (live IPs, best-effort). */
  cosmos3Ip?: string;
}

const env = import.meta.env;

export const config: ViewerConfig = {
  appTitle: env.VITE_APP_TITLE || "Autonomous Mobility Robot",
  region: env.VITE_REGION || "us-east-2",
  userPoolId: env.VITE_USER_POOL_ID || "",
  userPoolClientId: env.VITE_USER_POOL_CLIENT_ID || "",
  identityPoolId: env.VITE_IDENTITY_POOL_ID || "",
  kvsStreamName: env.VITE_KVS_STREAM_NAME || "auto-heal-rover-camera",
  iotEndpoint: env.VITE_IOT_ENDPOINT || "",
  detectTopic: env.VITE_DETECT_TOPIC || "auto-heal/detect/target",
  armJointsTopic: env.VITE_ARM_JOINTS_TOPIC || "auto-heal/arm6_joints",
  simArmJointsTopic: env.VITE_SIM_ARM_JOINTS_TOPIC || "auto-heal/sim/arm6_joints",
  odomTopic: env.VITE_ODOM_TOPIC || "auto-heal/odom_raw",
  wsEndpoint: env.VITE_WS_ENDPOINT || "",
  frameServerUrl: env.VITE_FRAME_SERVER_URL || "",
  detectLambda: env.VITE_DETECT_LAMBDA || "auto-heal-detect-object",
  iotPolicyAttachLambda: env.VITE_IOT_POLICY_ATTACH_LAMBDA || "auto-heal-iot-policy-attach",
  urdfUrl: env.VITE_URDF_URL || "/robot/M3Pro.urdf",
  sharedBucket: env.VITE_SHARED_BUCKET || "",
};

/**
 * Deploy-time + runtime config loading (both best-effort, never throw):
 *
 *  - /app-config.json      — written by CDK BucketDeployment at `cdk deploy` time
 *    (Source.jsonData with the stack's RESOLVED Cognito ids / endpoints). This is
 *    how the CFN-token values (userPoolId, clientId, identityPoolId, wsEndpoint…)
 *    reach the browser without being baked into the Vite bundle at synth time.
 *  - /runtime-config.json  — written by the EC2 instances on boot with the live
 *    frameServerUrl / cosmos3Ip. Owned by the instances; NOT written by CDK, so
 *    the two files never collide.
 *
 * Precedence: build-time VITE_* defaults < /app-config.json < /runtime-config.json.
 * Any field present in a later source overrides earlier ones.
 */
async function fetchJson(path: string): Promise<Record<string, unknown> | null> {
  try {
    const resp = await fetch(`${path}?t=${Date.now()}`);
    if (resp.ok) return (await resp.json()) as Record<string, unknown>;
  } catch {
    /* ignore — fall back to whatever config we already have */
  }
  return null;
}

export async function loadRuntimeConfig(): Promise<void> {
  // Deploy-time config (CDK-written): resolved Cognito ids + endpoints.
  const app = await fetchJson("/app-config.json");
  if (app) {
    if (app.region) config.region = String(app.region);
    if (app.userPoolId) config.userPoolId = String(app.userPoolId);
    if (app.userPoolClientId) config.userPoolClientId = String(app.userPoolClientId);
    if (app.identityPoolId) config.identityPoolId = String(app.identityPoolId);
    if (app.kvsStreamName) config.kvsStreamName = String(app.kvsStreamName);
    if (app.iotEndpoint) config.iotEndpoint = String(app.iotEndpoint);
    if (app.wsEndpoint) config.wsEndpoint = String(app.wsEndpoint);
    if (app.detectTopic) config.detectTopic = String(app.detectTopic);
    if (app.armJointsTopic) config.armJointsTopic = String(app.armJointsTopic);
    if (app.simArmJointsTopic) config.simArmJointsTopic = String(app.simArmJointsTopic);
    if (app.odomTopic) config.odomTopic = String(app.odomTopic);
    if (app.sharedBucket) config.sharedBucket = String(app.sharedBucket);
    if (app.frameCookieLambda) config.frameCookieLambda = String(app.frameCookieLambda);
    if (app.appTitle) config.appTitle = String(app.appTitle);
    const embed = app.embed as Partial<EmbedConfig> | undefined;
    if (embed && typeof embed.providerName === "string" && Array.isArray(embed.allowedParentOrigins)) {
      config.embed = {
        providerName: embed.providerName,
        allowedParentOrigins: embed.allowedParentOrigins.map(String),
      };
    }
  }

  // Live runtime config (EC2-written): current IPs.
  const rc = await fetchJson("/runtime-config.json");
  if (rc) {
    if (rc.frameServerUrl) config.frameServerUrl = String(rc.frameServerUrl);
    if (rc.cosmos3Ip) config.cosmos3Ip = String(rc.cosmos3Ip);
  }
}
