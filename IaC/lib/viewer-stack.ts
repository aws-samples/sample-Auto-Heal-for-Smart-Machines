import * as cdk from "aws-cdk-lib";
import * as path from "path";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as iam from "aws-cdk-lib/aws-iam";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as s3deploy from "aws-cdk-lib/aws-s3-deployment";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iot from "aws-cdk-lib/aws-iot";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as cr from "aws-cdk-lib/custom-resources";
import { Construct } from "constructs";

/**
 * ViewerStack: Secure web viewer for robot camera stream.
 *
 * - Cognito User Pool for authentication
 * - Cognito Identity Pool for temporary AWS credentials
 * - S3 bucket for static website hosting
 * - CloudFront distribution for HTTPS access
 * - IAM roles granting authenticated users KVS + IoT access
 */
export class ViewerStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // --- Cognito User Pool ---
    const userPool = new cognito.UserPool(this, "OperatorUserPool", {
      userPoolName: "auto-heal-operators",
      selfSignUpEnabled: false, // Admin creates users only
      signInAliases: { username: true, email: true },
      passwordPolicy: {
        minLength: 8,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: false,
      },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const userPoolClient = userPool.addClient("ViewerClient", {
      userPoolClientName: "auto-heal-viewer",
      authFlows: {
        userPassword: true, // Allow USER_PASSWORD_AUTH
        userSrp: true,
      },
      generateSecret: false,
    });

    // --- Operator user (CDK-provisioned, password in Secrets Manager) ---
    // The pool is admin-create-only (no self-signup), so a fresh deploy would have
    // ZERO users and login would fail with "user does not exist". Provision the
    // default operator here so a clean `cdk deploy` yields a usable login with no
    // manual step. The password is RANDOMLY GENERATED and stored in Secrets Manager
    // (never in source, context, or CloudFormation parameters). Username is
    // overridable via -c operatorUsername=….
    const operatorUsername =
      (this.node.tryGetContext("operatorUsername") as string) || "operator";

    // Random password generated and held by Secrets Manager. Excludes characters
    // that are awkward in a Cognito password / shell copy-paste; satisfies the
    // pool's policy (upper+lower+digit, len>=8).
    const operatorSecret = new secretsmanager.Secret(this, "OperatorPasswordSecret", {
      secretName: "auto-heal/viewer-operator-password",
      description: `Randomly generated password for the viewer operator user "${operatorUsername}"`,
      generateSecretString: {
        secretStringTemplate: JSON.stringify({ username: operatorUsername }),
        generateStringKey: "password",
        passwordLength: 20,
        excludePunctuation: true, // keep it Cognito/shell-safe
        includeSpace: false,
        requireEachIncludedType: true, // guarantees upper+lower+digit
      },
    });

    const operatorUser = new cognito.CfnUserPoolUser(this, "OperatorUser", {
      userPoolId: userPool.userPoolId,
      username: operatorUsername,
      // No SES on this pool — suppress the invite email entirely.
      messageAction: "SUPPRESS",
    });

    // Set the operator's PERMANENT password from the secret via a dedicated
    // Lambda-backed custom resource.
    //
    // History: a cr.AwsCustomResource (the generic single-call wrapper) could NOT
    // keep the Cognito password in sync with the secret across ViewerStack
    // redeploys — with a static physical id it was skipped; with a changing id it
    // caused a REPLACE (create-new then delete-old) whose lifecycle left the
    // password wrong. A controlled redeploy proved both failed. This replaces it
    // with a real handler (src/cloud/operator-password-lambda) that keeps a STABLE
    // PhysicalResourceId (no replace churn) and, on Create AND Update, reads the
    // secret and calls adminSetUserPassword(Permanent=true) as its single
    // deterministic action. The `trigger` property changes every synth so the
    // password is re-asserted on every deploy — without replacement semantics.
    const pwSetterFn = new lambda.Function(this, "OperatorPasswordFn", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(
        path.join(__dirname, "..", "..", "src", "cloud", "operator-password-lambda")
      ),
      timeout: cdk.Duration.seconds(60),
      memorySize: 128,
    });
    pwSetterFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["cognito-idp:AdminSetUserPassword"],
        resources: [userPool.userPoolArn],
      })
    );
    operatorSecret.grantRead(pwSetterFn);

    const pwProvider = new cr.Provider(this, "OperatorPasswordProvider", {
      onEventHandler: pwSetterFn,
    });

    const setOperatorPw = new cdk.CustomResource(this, "OperatorUserPassword", {
      serviceToken: pwProvider.serviceToken,
      properties: {
        UserPoolId: userPool.userPoolId,
        Username: operatorUsername,
        SecretId: operatorSecret.secretArn,
        SecretKey: "password",
        // Changes every synth so the handler re-runs on every deploy (re-asserting
        // the password from the secret). The handler keeps a stable PhysicalId, so
        // this is an Update (not a replace) — the lifecycle that broke before.
        trigger: Date.now().toString(),
      },
    });
    // Run after the user exists (and after any user replacement).
    setOperatorPw.node.addDependency(operatorUser);

    new cdk.CfnOutput(this, "OperatorPasswordSecretName", {
      value: operatorSecret.secretName,
      description:
        "Secrets Manager secret holding the operator username + random password (get-secret-value to retrieve)",
    });
    // OPTIONAL embedding in a parent web app (e.g. a portal that shows this viewer in an
    // iframe and passes its signed-in user's Cognito ID token to it). OFF by default: with
    // no context, the identity pool trusts ONLY this deployment's own user pool and only
    // this site may frame the viewer. Enabling it lets every user of the parent app's
    // Cognito user pool assume the operator role (IoT publish, Lambda invoke, ...), so
    // only turn it on for a pool you own and trust:
    //   -c smartMachinesUserPoolId=<pool-id> -c smartMachinesUserPoolClientId=<client-id> \
    //   [-c smartMachinesRegion=<region>] -c 'smartMachinesOrigins=["https://parent.example.com"]'
    // (the context keys keep the name of the original parent app.)
    const embedPoolId = this.node.tryGetContext("smartMachinesUserPoolId") as string | undefined;
    const embedClientId = this.node.tryGetContext("smartMachinesUserPoolClientId") as string | undefined;
    if (!!embedPoolId !== !!embedClientId) {
      throw new Error(
        "Embedding needs BOTH -c smartMachinesUserPoolId and -c smartMachinesUserPoolClientId " +
          "(or neither, to keep the viewer private to its own user pool)."
      );
    }
    // -c values arrive as strings from the CLI (a JSON array or a comma-separated list) and as
    // arrays from cdk.json; accept all three.
    const parseOrigins = (v: unknown): string[] => {
      if (Array.isArray(v)) return v.map(String);
      if (typeof v !== "string" || !v.trim()) return [];
      const t = v.trim();
      if (t.startsWith("[")) {
        const parsed = JSON.parse(t);
        if (!Array.isArray(parsed)) throw new Error("smartMachinesOrigins must be a JSON array of origins");
        return parsed.map(String);
      }
      return t.split(",").map((o) => o.trim()).filter(Boolean);
    };
    const smartMachines = embedPoolId && embedClientId
      ? {
          region: (this.node.tryGetContext("smartMachinesRegion") as string | undefined) || cdk.Aws.REGION,
          userPoolId: embedPoolId,
          userPoolClientId: embedClientId,
          origins: parseOrigins(this.node.tryGetContext("smartMachinesOrigins")),
        }
      : undefined;
    const smartMachinesProviderName = smartMachines
      ? `cognito-idp.${smartMachines.region}.amazonaws.com/${smartMachines.userPoolId}`
      : undefined;

    // --- Cognito Identity Pool ---
    const identityPool = new cognito.CfnIdentityPool(this, "OperatorIdentityPool", {
      identityPoolName: "auto_heal_operators",
      allowUnauthenticatedIdentities: false,
      cognitoIdentityProviders: [
        {
          clientId: userPoolClient.userPoolClientId,
          providerName: userPool.userPoolProviderName,
        },
        ...(smartMachines && smartMachinesProviderName
          ? [
              {
                clientId: smartMachines.userPoolClientId,
                providerName: smartMachinesProviderName,
                serverSideTokenCheck: false,
              },
            ]
          : []),
      ],
    });

    // IAM role for authenticated users.
    // Stable roleName so other stacks (e.g. AgenticStack, which owns the chat
    // WebSocket API) can grant this role additional permissions without a
    // cross-stack circular dependency. The chat WS $connect route uses AWS_IAM
    // auth, so this role must be allowed execute-api:Invoke on it — that grant
    // is added in AgenticStack via iam.Role.fromRoleName(this name).
    const authenticatedRole = new iam.Role(this, "AuthenticatedRole", {
      // Region-qualified (IAM names are global; a bare name collides across the
      // multi-region backend model). AgenticStack references this SAME name.
      roleName: `auto-heal-viewer-authenticated-${cdk.Aws.REGION}`,
      assumedBy: new iam.FederatedPrincipal(
        "cognito-identity.amazonaws.com",
        {
          StringEquals: {
            "cognito-identity.amazonaws.com:aud": identityPool.ref,
          },
          "ForAnyValue:StringLike": {
            "cognito-identity.amazonaws.com:amr": "authenticated",
          },
        },
        "sts:AssumeRoleWithWebIdentity"
      ),
    });

    // Grant KVS read access
    authenticatedRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:GetDataEndpoint",
          "kinesisvideo:GetHLSStreamingSessionURL",
          "kinesisvideo:GetMedia",
          "kinesisvideo:GetMediaForFragmentList",
          "kinesisvideo:ListFragments",
          "kinesisvideo:GetImages",
          "kinesisvideo:DescribeStream",
        ],
        resources: [
          `arn:aws:kinesisvideo:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:stream/auto-heal-rover-camera/*`,
        ],
      })
    );

    // Grant Lambda invoke (for detect commands + IoT policy attach from browser)
    authenticatedRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:aws:lambda:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:function:auto-heal-detect-object`,
          `arn:aws:lambda:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:function:auto-heal-provision-endpoint`,
          `arn:aws:lambda:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:function:auto-heal-cosmos3-provision`,
          `arn:aws:lambda:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:function:auto-heal-frame-proxy`,
          // Required so the browser can attach the IoT policy to its Cognito
          // identity on login — the prerequisite for the 3D arm's MQTT-over-WS
          // connection. Without this the viewer shows "Model only (no MQTT)".
          `arn:aws:lambda:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:function:auto-heal-iot-policy-attach`,
        ],
      })
    );

    // Grant S3 read on the shared bucket's lidar scan prefixes so the browser's
    // Lidar panel can poll scan0/scan1 objects (iot-data/auto-heal/scan*).
    authenticatedRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["s3:GetObject"],
        resources: [
          `arn:aws:s3:::auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}/iot-data/auto-heal/*`,
        ],
      })
    );
    authenticatedRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["s3:ListBucket"],
        resources: [`arn:aws:s3:::auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`],
        conditions: { StringLike: { "s3:prefix": ["iot-data/auto-heal/*"] } },
      })
    );

    // Grant IoT Core access (for real-time joint state updates in 3D viewer)
    authenticatedRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["iot:Connect"],
        resources: [
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:client/web-viewer-*`,
        ],
      })
    );
    authenticatedRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["iot:Subscribe"],
        resources: [
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topicfilter/auto-heal/arm6_joints`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topicfilter/auto-heal/sim/arm6_joints`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topicfilter/auto-heal/odom_raw`,
        ],
      })
    );
    authenticatedRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["iot:Receive"],
        resources: [
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/arm6_joints`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/sim/arm6_joints`,
          `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/odom_raw`,
        ],
      })
    );

    // Attach role to identity pool
    new cognito.CfnIdentityPoolRoleAttachment(this, "IdentityPoolRoles", {
      identityPoolId: identityPool.ref,
      roles: {
        authenticated: authenticatedRole.roleArn,
      },
    });

    // IoT Core policy for Cognito-authenticated users (3D robot viewer MQTT).
    // Attached to each Cognito identity at login by IotPolicyAttachFn below.
    new iot.CfnPolicy(this, "WebViewerIoTPolicy", {
      policyName: "WebViewerCognitoPolicy",
      policyDocument: {
        Version: "2012-10-17",
        Statement: [
          {
            Effect: "Allow",
            Action: "iot:Connect",
            Resource: `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:client/web-viewer-*`,
          },
          {
            Effect: "Allow",
            Action: "iot:Subscribe",
            Resource: [
              `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topicfilter/auto-heal/arm6_joints`,
              `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topicfilter/auto-heal/sim/arm6_joints`,
              `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topicfilter/auto-heal/odom_raw`,
            ],
          },
          {
            Effect: "Allow",
            Action: "iot:Receive",
            Resource: [
              `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/arm6_joints`,
              `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/sim/arm6_joints`,
              `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/auto-heal/odom_raw`,
            ],
          },
        ],
      },
    });

    // Login-time attach Lambda (auto-heal-iot-policy-attach). The browser invokes it
    // after login with its Cognito identity id; it attaches WebViewerCognitoPolicy to
    // that identity. IoT Core requires the IoT policy on the identity IN ADDITION to
    // the IAM role above, so without this every new identity (and every fresh region)
    // gets "Not connected — model only" on the digital twin. The function name is
    // fixed because the authenticated role's lambda:InvokeFunction grant and the
    // viewer's VITE_IOT_POLICY_ATTACH_LAMBDA reference it by name.
    const iotPolicyAttachFn = new lambda.Function(this, "IotPolicyAttachFn", {
      functionName: "auto-heal-iot-policy-attach",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(
        path.join(__dirname, "..", "..", "src", "cloud", "iot-policy-lambda")
      ),
      timeout: cdk.Duration.seconds(15),
      memorySize: 128,
      environment: { POLICY_NAME: "WebViewerCognitoPolicy" },
    });
    // iot:AttachPolicy's resource is the target principal (a per-user Cognito
    // identity id), which cannot be scoped in IAM — hence "*". The function only
    // ever attaches the fixed policy name above.
    iotPolicyAttachFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["iot:AttachPolicy"],
        resources: ["*"],
      })
    );
    // DescribeIdentity is authorised against an empty identity-pool ARN
    // ("identitypool/"), so it cannot be scoped to this pool. Read-only.
    iotPolicyAttachFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["cognito-identity:DescribeIdentity"],
        resources: ["*"],
      })
    );

    // --- IoT Core V2 logging (account/region-level) ---
    // Captures Connect/Subscribe/Receive and authorization failures to the
    // CloudWatch log group AWSIotLogsV2 — the audit trail for diagnosing the
    // 3D viewer's MQTT connection (e.g. a Cognito identity missing the IoT policy).
    const iotLoggingRole = new iam.Role(this, "IotLoggingRole", {
      roleName: `auto-heal-iot-logging-role-${cdk.Aws.REGION}`,
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
    });
    iotLoggingRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents",
          "logs:PutMetricFilter",
          "logs:PutRetentionPolicy",
          "logs:GetLogEvents",
          "logs:DeleteLogStream",
        ],
        resources: [
          `arn:aws:logs:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:log-group:AWSIotLogsV2:*`,
        ],
      })
    );
    new iot.CfnLogging(this, "IotV2Logging", {
      accountId: cdk.Aws.ACCOUNT_ID,
      defaultLogLevel: "INFO",
      roleArn: iotLoggingRole.roleArn,
    });

    // --- S3 Static Website ---
    const websiteBucket = new s3.Bucket(this, "ViewerBucket", {
      bucketName: `auto-heal-viewer-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    });

    // --- CloudFront Distribution ---
    const originAccessIdentity = new cloudfront.OriginAccessIdentity(this, "ViewerOAI");
    websiteBucket.grantRead(originAccessIdentity);

    // Frame-delivery origin: the CloudFront VPC origin and origin domain that
    // WebrtcStack publishes (/auto-heal/viewer/frame-vpc-origin-id and
    // /auto-heal/viewer/frame-alb-dns), with -c frameVpcOriginId / -c frameAlbDns
    // overrides. No hardcoded default. When either is missing the /frame* behavior
    // is omitted (viewer still serves login + 3D arm + agent chat), so the stack
    // never ships a dead origin. Deploy WebrtcStack before the second ViewerStack pass.
    //
    // CLEAN-DEPLOY FIX: valueFromLookup on a MISSING parameter is a hard synth error,
    // but WebrtcStack — which publishes the params — deploys AFTER this stack, so a
    // fresh region could never synth ViewerStack.
    // Resolution order: -c <key> → the value already cached in cdk.context.json
    // → an explicit lookup only when -c lookupFrameAlbDns=true (2nd viewer pass,
    // after WebrtcStack) → otherwise omit /frame* with a warning.
    const resolveFrameParam = (ctxKey: string, paramName: string): string | undefined => {
      let v = this.node.tryGetContext(ctxKey) as string | undefined;
      if (!v && !cdk.Token.isUnresolved(this.account) && !cdk.Token.isUnresolved(this.region)) {
        v = this.node.tryGetContext(
          `ssm:account=${this.account}:parameterName=${paramName}:region=${this.region}`
        ) as string | undefined;
      }
      if (!v && this.node.tryGetContext("lookupFrameAlbDns") === "true") {
        const looked = ssm.StringParameter.valueFromLookup(this, paramName);
        // valueFromLookup returns a dummy token while the lookup is pending.
        if (looked && !looked.includes("dummy-value")) v = looked;
      }
      return v;
    };
    const frameOriginDomain = resolveFrameParam("frameAlbDns", "/auto-heal/viewer/frame-alb-dns");
    const frameVpcOriginId = resolveFrameParam("frameVpcOriginId", "/auto-heal/viewer/frame-vpc-origin-id");
    const frameAlbDns = frameOriginDomain && frameVpcOriginId ? frameOriginDomain : undefined;
    if (!frameAlbDns) {
      cdk.Annotations.of(this).addWarningV2(
        "auto-heal:frameAlbDnsMissing",
        "No frame VPC origin: /frame* (live camera view) is omitted. Deploy WebrtcStack, then " +
          "redeploy ViewerStack with -c lookupFrameAlbDns=true (or -c frameAlbDns=... -c frameVpcOriginId=...)."
      );
    }

    // CloudFront → ALB shared secret for the "X-Origin-Verify" header the ALB
    // checks. RANDOMLY GENERATED into Secrets Manager (never a literal in source).
    // The frame ALB validates the header against this same secret.
    const originVerifyResource = new secretsmanager.Secret(this, "OriginVerifySecret", {
      secretName: "auto-heal/cloudfront-origin-verify",
      description: "Shared secret for the CloudFront->ALB X-Origin-Verify header",
      generateSecretString: {
        passwordLength: 32,
        excludePunctuation: true,
        includeSpace: false,
      },
    });
    // CloudFront custom headers take a plain string, so the header is a Secrets Manager
    // dynamic reference that CloudFormation resolves at deploy time; the value is never in
    // the template (docs/security-scan-exceptions.md). CloudFormation re-resolves it only
    // when the template changes, so deploy.sh pins the current version (-c
    // originVerifyVersionId) and a rotated secret reaches CloudFront on the next deploy.
    const originVerifyVersionId = this.node.tryGetContext("originVerifyVersionId") as string | undefined;
    const originVerifySecret = (originVerifyVersionId
      ? cdk.SecretValue.secretsManager(originVerifyResource.secretArn, { versionId: originVerifyVersionId })
      : originVerifyResource.secretValue
    ).unsafeUnwrap();

    // Only this site (and any explicitly configured embedding origins) may frame the viewer
    // (clickjacking protection).
    // CloudFront is a GLOBAL service, so an explicit, region-qualified name avoids a
    // cross-region collision when the viewer is deployed in more than one region.
    const viewerHeaders = new cloudfront.ResponseHeadersPolicy(this, "ViewerHeadersPolicy", {
      responseHeadersPolicyName: `auto-heal-viewer-headers-${cdk.Aws.REGION}`,
      comment: "Auto-Heal viewer: allow framing only by this site and configured embedding origins",
      securityHeadersBehavior: {
        contentSecurityPolicy: {
          contentSecurityPolicy: `frame-ancestors 'self' ${(smartMachines?.origins ?? []).join(" ")}`.trim(),
          override: true,
        },
      },
    });

    // Frame behavior only exists when a frame ALB DNS is supplied. (The old
    // /gradio* behavior is removed — Gradio was the GPU Cosmos generation UI that
    // no longer runs on the cosmos3 host now that inference is on SageMaker.)
    //
    // SECURITY: the /frame* path is GATED with CloudFront SIGNED COOKIES tied to the
    // operator's Cognito session (option 2). A trusted key group is attached to the
    // behavior below (via escape hatch, using the key-group id the keygen custom
    // resource returns), so an anonymous caller with no valid cookie gets 403. The
    // agent + detect Lambda do NOT use this path (they fetch frames in-VPC), so the
    // only consumer that needs the cookie is the browser <img> live-view, which the
    // React app arms by calling the cookie-minting Lambda after login.
    const frameBehaviors: { [path: string]: cloudfront.BehaviorOptions } = frameAlbDns
      ? {
          "/frame*": {
            // CloudFront reaches the internal frame ALB through the VPC origin that
            // WebrtcStack owns; its protocol policy (HTTPS-only when WebrtcStack has
            // -c frameCertArn) is set on that VPC origin.
            origin: origins.VpcOrigin.withVpcOrigin(
              cloudfront.VpcOrigin.fromVpcOriginAttributes(this, "FrameVpcOrigin", {
                vpcOriginId: frameVpcOriginId!,
                domainName: frameAlbDns,
              }),
              {
                domainName: frameAlbDns,
                customHeaders: { "X-Origin-Verify": originVerifySecret },
              }
            ),
            viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
            allowedMethods: cloudfront.AllowedMethods.ALLOW_GET_HEAD,
          },
        }
      : {};

    // --- Frame signed-cookie gate (option 2): key material + minting Lambda ---
    //
    // Provisioned only when the frame path exists. The keygen custom resource
    // creates an RSA keypair at DEPLOY time (private key born in Secrets Manager,
    // never in source/state), registers a CloudFront public key + key group, and
    // returns the key-group id. We attach that key group to /frame* (below, via
    // escape hatch) so the path requires a signed cookie. The cookie-minting Lambda
    // signs with the private key; the browser invokes it (Cognito-authenticated,
    // via the authenticatedRole) to arm its live-view <img>.
    let frameCookieLambdaName: string | undefined;
    let frameKeyGroupId: string | undefined;
    let frameCookieFn: lambda.Function | undefined;
    if (frameAlbDns) {
      // Private-key secret (CDK-owned so it is removed with the stack). The keygen
      // Lambda PUTs the generated PEM into it; starts empty.
      const frameKeySecret = new secretsmanager.Secret(this, "FrameSigningKeySecret", {
        secretName: "auto-heal/frame-cf-signing-key",
        description: "PEM private key for CloudFront /frame* signed cookies (keygen Lambda writes it)",
      });

      // Keygen custom-resource Lambda (needs `cryptography` + CloudFront admin).
      const keygenFn = new lambda.Function(this, "FrameKeygenFn", {
        runtime: lambda.Runtime.PYTHON_3_12,
        // ARM64 so the cryptography native wheel built by the (arm64) bundling
        // container on the synth host matches the Lambda execution architecture.
        architecture: lambda.Architecture.ARM_64,
        handler: "index.handler",
        timeout: cdk.Duration.minutes(2),
        memorySize: 256,
        code: lambda.Code.fromAsset(
          path.join(__dirname, "..", "..", "src", "cloud", "frame-keygen-lambda"),
          {
            bundling: {
              image: lambda.Runtime.PYTHON_3_12.bundlingImage,
              // Pin the Linux ARM64 manylinux wheel so the native cryptography
              // binary matches the Lambda arch regardless of the synth host.
              command: [
                "bash", "-c",
                "pip install --platform manylinux2014_aarch64 --implementation cp " +
                  "--python-version 3.12 --only-binary=:all: --target /asset-output cryptography && " +
                  "cp -au . /asset-output",
              ],
            },
          }
        ),
      });
      frameKeySecret.grantWrite(keygenFn);
      // CloudFront public keys and key groups have no IAM resource type: Create, Get and
      // Delete accept only Resource "*" (Service Authorization Reference, CloudFront).
      // The Lambda therefore checks the name itself and deletes only the key group and
      // public keys it created, named with this NamePrefix.
      keygenFn.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "CreateFrameSigningKeys",
          actions: ["cloudfront:CreatePublicKey", "cloudfront:CreateKeyGroup"],
          resources: ["*"],
        })
      );
      keygenFn.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "FrameSigningKeyCleanup",
          actions: [
            "cloudfront:GetPublicKey",
            "cloudfront:DeletePublicKey",
            "cloudfront:GetKeyGroup",
            "cloudfront:DeleteKeyGroup",
          ],
          resources: ["*"],
        })
      );

      const keygenProvider = new cr.Provider(this, "FrameKeygenProvider", {
        onEventHandler: keygenFn,
      });
      const keygen = new cdk.CustomResource(this, "FrameSigningKeys", {
        serviceToken: keygenProvider.serviceToken,
        properties: {
          PrivateKeySecretArn: frameKeySecret.secretArn,
          NamePrefix: `auto-heal-frame-${cdk.Aws.REGION}`,
        },
      });
      frameKeyGroupId = keygen.getAttString("KeyGroupId");
      const framePublicKeyId = keygen.getAttString("PublicKeyId");

      // Cookie-minting Lambda — signs a canned policy for /frame* with the private
      // key. Invoked by the browser via the SDK using Cognito creds (the invoke IS
      // the auth; no anonymous entry point). Needs `cryptography` + secret read.
      const cookieFn = new lambda.Function(this, "FrameCookieFn", {
        functionName: `auto-heal-frame-cookie-${cdk.Aws.REGION}`,
        runtime: lambda.Runtime.PYTHON_3_12,
        // ARM64 to match the arm64 bundling container's native cryptography wheel.
        architecture: lambda.Architecture.ARM_64,
        handler: "index.handler",
        timeout: cdk.Duration.seconds(10),
        memorySize: 256,
        code: lambda.Code.fromAsset(
          path.join(__dirname, "..", "..", "src", "cloud", "frame-cookie-lambda"),
          {
            // Offline tests are not part of the function package.
            exclude: ["test_*.py", "__pycache__"],
            bundling: {
              image: lambda.Runtime.PYTHON_3_12.bundlingImage,
              // Pin the Linux ARM64 manylinux wheel (see keygen note above).
              command: [
                "bash", "-c",
                "pip install --platform manylinux2014_aarch64 --implementation cp " +
                  "--python-version 3.12 --only-binary=:all: --target /asset-output cryptography && " +
                  "cp -au . /asset-output && rm -rf /asset-output/test_*.py /asset-output/__pycache__",
              ],
            },
          }
        ),
        environment: {
          CF_DOMAIN: "", // set below once the distribution exists (addEnvironment)
          CF_KEY_PAIR_ID: framePublicKeyId,
          PRIVATE_KEY_SECRET_ARN: frameKeySecret.secretArn,
          COOKIE_TTL_SECONDS: "3600",
        },
      });
      frameKeySecret.grantRead(cookieFn);
      frameCookieLambdaName = cookieFn.functionName;
      frameCookieFn = cookieFn;
      // Defer CF_DOMAIN wiring + authenticatedRole invoke grant until after the
      // distribution + role exist (see below).
    }

    const distribution = new cloudfront.Distribution(this, "ViewerDistribution", {
      defaultBehavior: {
        origin: new origins.S3Origin(websiteBucket, {
          originAccessIdentity,
        }),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        responseHeadersPolicy: viewerHeaders,
      },
      additionalBehaviors: frameBehaviors,
      defaultRootObject: "index.html",
      comment: "Auto-Heal Robot Operator Viewer",
    });

    // --- Arm the frame signed-cookie gate now that the distribution + role exist ---
    if (frameAlbDns && frameCookieFn && frameKeyGroupId) {
      // (1) Require signed cookies on /frame* by attaching the trusted key group.
      //     The L2 BehaviorOptions has no trustedKeyGroups field, so set it via the
      //     CfnDistribution escape hatch. CacheBehaviors[0] is our only additional
      //     behavior (/frame*); the default behavior (index/app) stays public.
      const cfnDist = distribution.node.defaultChild as cloudfront.CfnDistribution;
      cfnDist.addPropertyOverride(
        "DistributionConfig.CacheBehaviors.0.TrustedKeyGroups",
        [frameKeyGroupId]
      );

      // (2) The cookie Lambda signs a policy for THIS distribution's domain.
      frameCookieFn.addEnvironment("CF_DOMAIN", distribution.distributionDomainName);

      // (3) Let the Cognito-authenticated browser invoke the cookie minter. The
      //     invoke is SigV4-signed with the authenticatedRole creds — only a
      //     logged-in operator can call it (the gate verifies a real credential).
      frameCookieFn.grantInvoke(authenticatedRole);
    }

    // --- Deploy website (CDK-managed, one `cdk deploy`) ---
    // The Cloudscape/React viewer lives in src/cloud/web-viewer-react. CDK builds
    // it in-synth (Vite, in a Node container) and ships the built dist/ to the
    // viewer bucket, then invalidates CloudFront — no manual `aws s3 sync`.
    //
    // Requires a container builder on the synth host (this repo uses Finch, so
    // prefix the deploy with `CDK_DOCKER=finch`; on a Docker host, omit it).
    //
    // Token-valued config (Cognito ids, endpoints) is NOT baked into the bundle
    // (those are unresolved CloudFormation tokens at synth/bundling time). Instead
    // it is written at DEPLOY time to /app-config.json (Source.jsonData below) and
    // read by the app at startup (loadRuntimeConfig). Only the truly-static app
    // title is passed as a Vite build env.
    const viewerAppPath = path.join(__dirname, "..", "..", "src", "cloud", "web-viewer-react");

    const viewerAsset = s3deploy.Source.asset(viewerAppPath, {
      // Don't copy local build artifacts / deps / env into the container input —
      // the container runs a clean `npm ci && npm run build`. Excluding a local
      // .env also ensures deploy-time config comes only from app-config.json.
      exclude: ["node_modules", "dist", ".env", ".env.local", ".vite"],
      bundling: {
        image: cdk.DockerImage.fromRegistry("public.ecr.aws/docker/library/node:20"),
        // Env baked into the Vite build (static, non-token only).
        environment: {
          VITE_APP_TITLE: "Autonomous Mobility Robot",
          // The container runs as the host uid (no root); give npm a writable
          // HOME/cache so `npm ci` doesn't fail with EACCES on /.npm.
          HOME: "/tmp",
          npm_config_cache: "/tmp/.npm",
        },
        command: [
          "bash",
          "-c",
          [
            "npm ci",
            "npm run build",
            "cp -r dist/* /asset-output/",
          ].join(" && "),
        ],
        // Skip node_modules/dist from the input copy for a faster, cleaner build.
        // (CDK copies the source into the container; the build regenerates them.)
      },
    });

    // Deploy-time config the app reads at startup. Uses the stack's RESOLVED
    // values (tokens become concrete at deploy). Kept in a SEPARATE file from the
    // EC2-owned /runtime-config.json so the two never collide.
    //
    // The IoT data endpoint is account+region specific. Rather than hardcode a
    // us-east-2 endpoint, resolve THIS account/region's endpoint at deploy time
    // via iot:DescribeEndpoint (overridable with -c iotEndpoint=... for an air-gapped
    // synth). This keeps the viewer region-portable with no hardcoded endpoint.
    const iotEndpointOverride = this.node.tryGetContext("iotEndpoint") as string | undefined;
    const iotEndpoint = iotEndpointOverride
      ? iotEndpointOverride
      : new cr.AwsCustomResource(this, "IotDataEndpoint", {
          onUpdate: {
            service: "Iot",
            action: "describeEndpoint",
            parameters: { endpointType: "iot:Data-ATS" },
            physicalResourceId: cr.PhysicalResourceId.of(`iot-data-endpoint-${this.region}`),
          },
          policy: cr.AwsCustomResourcePolicy.fromStatements([
            new iam.PolicyStatement({
              actions: ["iot:DescribeEndpoint"],
              resources: ["*"], // DescribeEndpoint does not support resource-level scoping
            }),
          ]),
        }).getResponseField("endpointAddress");

    const appConfig = s3deploy.Source.jsonData("app-config.json", {
      appTitle: "Autonomous Mobility Robot",
      region: cdk.Aws.REGION,
      userPoolId: userPool.userPoolId,
      userPoolClientId: userPoolClient.userPoolClientId,
      identityPoolId: identityPool.ref,
      kvsStreamName: "auto-heal-rover-camera",
      iotEndpoint,
      detectTopic: "auto-heal/detect/target",
      armJointsTopic: "auto-heal/arm6_joints",
      // Isaac Sim's simulated arm pose — the twin's "Sim" toggle source.
      simArmJointsTopic: "auto-heal/sim/arm6_joints",
      odomTopic: "auto-heal/odom_raw",
      sharedBucket: `auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`,
      // Cookie-minting Lambda for the CloudFront /frame* signed-cookie gate. The
      // app invokes it after login to arm the live-view <img>. Absent when the
      // frame path isn't wired (then the app skips cookie minting).
      ...(frameCookieLambdaName ? { frameCookieLambda: frameCookieLambdaName } : {}),
      ...(smartMachines && smartMachinesProviderName
        ? {
            embed: {
              providerName: smartMachinesProviderName,
              allowedParentOrigins: smartMachines.origins,
            },
          }
        : {}),
      // wsEndpoint is owned by AgenticStack; supplied via context if provided,
      // else the app keeps its build-time default. Kept out of hardcoding here.
      ...(this.node.tryGetContext("wsEndpoint")
        ? { wsEndpoint: this.node.tryGetContext("wsEndpoint") }
        : {}),
    });

    new s3deploy.BucketDeployment(this, "ViewerDeployment", {
      sources: [viewerAsset, appConfig],
      destinationBucket: websiteBucket,
      distribution,
      distributionPaths: ["/*"],
      // CRITICAL: do NOT prune. The bucket also holds robot/ (URDF + meshes) and
      // runtime-config.json (written by the EC2 instances on boot); pruning would
      // delete them.
      prune: false,
    });

    // --- Robot digital-twin assets (CDK-managed, shipped on every deploy) ---
    // The 3D "digital twin" loads /robot/M3Pro.urdf + /robot/meshes/*.STL from this
    // bucket. These are shipped by CDK so a CLEAN `cdk deploy` renders the twin with
    // NO manual `aws s3 cp` step. The URDF references meshes relatively
    // ("meshes/<x>.STL"), and the viewer loads the URDF from /robot/, so the files
    // must land at robot/M3Pro.urdf and robot/meshes/*.STL. Two deployments place
    // each at the right prefix. prune:false so they don't clobber the app bundle.
    const robotAssetsPath = path.join(__dirname, "..", "..", "resources", "M3Pro");
    new s3deploy.BucketDeployment(this, "RobotUrdfDeployment", {
      sources: [
        s3deploy.Source.asset(path.join(robotAssetsPath, "urdf"), {
          // Ship only the URDF the viewer loads, not the sibling CSV / alt URDFs.
          exclude: ["*", "!M3Pro.urdf"],
        }),
      ],
      destinationBucket: websiteBucket,
      destinationKeyPrefix: "robot",
      distribution,
      distributionPaths: ["/robot/*"],
      prune: false,
    });
    new s3deploy.BucketDeployment(this, "RobotMeshesDeployment", {
      sources: [s3deploy.Source.asset(path.join(robotAssetsPath, "meshes"))],
      destinationBucket: websiteBucket,
      destinationKeyPrefix: "robot/meshes",
      distribution,
      distributionPaths: ["/robot/meshes/*"],
      prune: false,
    });

    // --- Outputs ---
    new cdk.CfnOutput(this, "ViewerURL", {
      value: `https://${distribution.distributionDomainName}`,
      description: "Operator Viewer URL",
    });

    // The camera-frame URL the AgentCore agent reads (via SSM) for detect_objects.
    // Published from THIS stack's own CloudFront domain, so it is always correct
    // for the region the viewer is deployed in (previously hardcoded to us-east-2
    // in KnowledgeBaseStack, which made the agent fetch frames from the wrong
    // region). The /frame/base64 behavior is served only when the frame ALB is
    // wired (frameAlbDns present); the value is still published for the agent.
    new ssm.StringParameter(this, "FrameBase64UrlParam", {
      parameterName: "/auto-heal/viewer/frame-base64-url",
      stringValue: `https://${distribution.distributionDomainName}/frame/base64`,
      description: "CloudFront endpoint serving the latest camera frame as base64 JPEG",
    });

    new cdk.CfnOutput(this, "WebsiteBucketName", {
      value: websiteBucket.bucketName,
      description: "S3 bucket for viewer files",
    });

    new cdk.CfnOutput(this, "UserPoolId", {
      value: userPool.userPoolId,
    });

    new cdk.CfnOutput(this, "UserPoolClientId", {
      value: userPoolClient.userPoolClientId,
    });

    new cdk.CfnOutput(this, "IdentityPoolId", {
      value: identityPool.ref,
    });

    // NOTE: the viewer frontend is deployed by the CDK BucketDeployment above
    // (in-synth Vite build → dist/ → bucket, prune:false, + CloudFront
    // invalidation). Deploy the whole thing with one command:
    //   CDK_DOCKER=finch npx cdk deploy ViewerStack -c region=us-east-2 -c account=<ACCOUNT_ID>
    // (omit CDK_DOCKER=finch on a Docker host). No manual `aws s3 sync` is needed.
    new cdk.CfnOutput(this, "DeployCommand", {
      value: `CDK_DOCKER=finch npx cdk deploy ViewerStack -c region=${cdk.Aws.REGION} -c account=${cdk.Aws.ACCOUNT_ID}`,
      description: "Deploy the viewer (builds the React app in-synth and ships it)",
    });

    new cdk.CfnOutput(this, "GetOperatorPasswordCommand", {
      value: `aws secretsmanager get-secret-value --secret-id ${operatorSecret.secretName} --query SecretString --output text --region ${cdk.Aws.REGION}`,
      description:
        "The operator user is provisioned by this stack; retrieve its random password with this command",
    });
  }
}
