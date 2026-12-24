/**
 * Auth — Cognito Identity-Pool SigV4 model (UNCHANGED contract from the vanilla
 * viewer), now with TRANSPARENT TOKEN REFRESH.
 *
 * Flow:
 *   1. User Pool login via InitiateAuth (USER_PASSWORD_AUTH) -> idToken + refreshToken.
 *   2. Identity Pool credentials via fromCognitoIdentityPool(Logins{userPool: idToken}).
 *   3. Invoke auto-heal-iot-policy-attach with the Cognito identityId (best-effort).
 *
 * Why refresh matters: fromCognitoIdentityPool refreshes the *Identity Pool*
 * credentials, but it does so using the User Pool `idToken` in its `logins` map —
 * and that idToken expires (~1h). Once it expires the provider can no longer
 * refresh and every signed AWS call fails with "Invalid login token. Token
 * expired". The old viewer had the same 1-hour ceiling. To eliminate the hourly
 * logout, we keep the `refreshToken` (valid ~30 days) and pass `logins` as a
 * PROVIDER FUNCTION that returns a always-current idToken — refreshing it via
 * REFRESH_TOKEN_AUTH before it expires. The Identity Pool provider calls that
 * function on each credential refresh, so the whole chain self-heals.
 */
import {
  CognitoIdentityProviderClient,
  InitiateAuthCommand,
} from "@aws-sdk/client-cognito-identity-provider";
import { fromCognitoIdentityPool } from "@aws-sdk/credential-provider-cognito-identity";
import { LambdaClient, InvokeCommand } from "@aws-sdk/client-lambda";
import type { AwsCredentialIdentity, AwsCredentialIdentityProvider } from "@smithy/types";
import { config } from "./config";
import { armFrameCookies } from "./api/frameCookies";

export interface Session {
  idToken: string;
  /** SDK v3 credential provider (auto-refreshing) for all signed AWS calls. */
  credentials: AwsCredentialIdentityProvider;
  /** Resolved identity id (used for the IoT policy attach + MQTT client id). */
  identityId: string;
}

const loginKey = () => `cognito-idp.${config.region}.amazonaws.com/${config.userPoolId}`;

/** Decode a JWT's `exp` (seconds since epoch), or 0 if unparseable. */
function jwtExp(token: string): number {
  try {
    const payload = JSON.parse(atob(token.split(".")[1]));
    return typeof payload.exp === "number" ? payload.exp : 0;
  } catch {
    return 0;
  }
}

/**
 * Build a function that always returns a valid idToken, refreshing it via the
 * Cognito refresh token when within `SKEW_S` of expiry. Passed as the `logins`
 * value so the Identity Pool credential provider transparently gets a fresh
 * idToken on every credential refresh — no hourly re-login.
 */
function makeIdTokenProvider(initialIdToken: string, refreshToken: string): () => Promise<string> {
  const SKEW_S = 120; // refresh 2 min before expiry
  let currentIdToken = initialIdToken;
  let exp = jwtExp(initialIdToken);
  let inflight: Promise<string> | null = null;

  const refresh = async (): Promise<string> => {
    const idp = new CognitoIdentityProviderClient({ region: config.region });
    const resp = await idp.send(
      new InitiateAuthCommand({
        AuthFlow: "REFRESH_TOKEN_AUTH",
        ClientId: config.userPoolClientId,
        AuthParameters: { REFRESH_TOKEN: refreshToken },
      }),
    );
    const fresh = resp.AuthenticationResult?.IdToken;
    if (!fresh) throw new Error("Token refresh failed: no ID token returned");
    currentIdToken = fresh;
    exp = jwtExp(fresh);
    return fresh;
  };

  return async () => {
    const now = Math.floor(Date.now() / 1000);
    if (exp - SKEW_S > now) return currentIdToken; // still valid
    if (!inflight) {
      inflight = refresh().finally(() => {
        inflight = null;
      });
    }
    return inflight;
  };
}

/** Log in with username/password and return an authenticated Session. */
export async function login(username: string, password: string): Promise<Session> {
  const idp = new CognitoIdentityProviderClient({ region: config.region });
  const resp = await idp.send(
    new InitiateAuthCommand({
      AuthFlow: "USER_PASSWORD_AUTH",
      ClientId: config.userPoolClientId,
      AuthParameters: { USERNAME: username, PASSWORD: password },
    }),
  );

  const idToken = resp.AuthenticationResult?.IdToken;
  const refreshToken = resp.AuthenticationResult?.RefreshToken;
  if (!idToken) {
    // NEW_PASSWORD_REQUIRED and other challenges are surfaced to the operator.
    const challenge = resp.ChallengeName ? ` (challenge: ${resp.ChallengeName})` : "";
    throw new Error(`Login failed: no ID token returned${challenge}`);
  }

  // A provider function that yields an always-current idToken. If there is no
  // refresh token (unexpected), fall back to the static idToken (1h ceiling).
  const idTokenProvider = refreshToken
    ? makeIdTokenProvider(idToken, refreshToken)
    : async () => idToken;

  return createSession({ [loginKey()]: idTokenProvider }, idToken);
}

/**
 * Embedded single sign-on: the parent SmartMachines app passes its own Cognito
 * user pool ID token (and re-sends a fresh one periodically). The identity pool
 * lists that user pool as a second authentication provider, so the token is
 * exchanged for the same credentials an operator login would get. `getIdToken`
 * is called on every credential refresh, so pushed tokens are picked up without
 * a re-login.
 */
export async function loginWithParentToken(
  providerName: string,
  getIdToken: () => string,
): Promise<Session> {
  return createSession({ [providerName]: async () => getIdToken() }, getIdToken());
}

async function createSession(
  logins: Record<string, () => Promise<string>>,
  idToken: string,
): Promise<Session> {
  const credentials = fromCognitoIdentityPool({
    clientConfig: { region: config.region },
    identityPoolId: config.identityPoolId,
    logins,
  });

  // Resolve once to obtain the identity id and prime the credentials.
  const resolved = (await credentials()) as AwsCredentialIdentity & { identityId?: string };
  const identityId = (resolved as { identityId?: string }).identityId || "";

  const session: Session = { idToken, credentials, identityId };

  // Enable IoT for the 3D arm viewer (best-effort, idempotent) — same as before.
  await attachIoTPolicy(session).catch((e) =>
    console.warn("IoT policy attach failed (3D viewer MQTT may not work):", e),
  );

  // Arm the CloudFront /frame* signed cookies so the live-view <img> is admitted
  // (the frame path is Cognito-gated now). Best-effort: a failure only affects the
  // camera <img>, not the rest of the app.
  await armFrameCookies(session).catch((e) =>
    console.warn("frame signed-cookie arming failed (live camera may 403):", e),
  );

  return session;
}

/** Attach the IoT policy to this Cognito identity so MQTT-over-WS works. */
async function attachIoTPolicy(session: Session): Promise<void> {
  if (!session.identityId) return;
  const lambda = new LambdaClient({ region: config.region, credentials: session.credentials });
  await lambda.send(
    new InvokeCommand({
      FunctionName: config.iotPolicyAttachLambda,
      Payload: new TextEncoder().encode(JSON.stringify({ identityId: session.identityId })),
    }),
  );
}
