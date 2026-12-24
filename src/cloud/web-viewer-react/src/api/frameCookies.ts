/**
 * CloudFront /frame* signed-cookie arming.
 *
 * The public /frame* path is gated with CloudFront signed cookies tied to the
 * operator's Cognito session (so the robot camera is no longer anonymously
 * public). After login the browser invokes the cookie-minting Lambda (SigV4 with
 * Cognito creds — only an authenticated operator can) and sets the
 * CloudFront-* cookies it returns so the live-view <img src="/frame?..."> is admitted.
 *
 * Best-effort + self-renewing: the cookies are short-lived, so we re-arm on an
 * interval well before expiry. A failure never throws into the login flow (the
 * rest of the app still works; only the live camera <img> would 403).
 */
import { LambdaClient, InvokeCommand } from "@aws-sdk/client-lambda";
import type { Session } from "../auth";
import { config } from "../config";

interface CookieResponse {
  domain: string;
  resource: string;
  expires: number;
  cookies: Record<string, string>;
}

/** Set a cookie scoped to the frame path for the current (CloudFront) origin. */
function setFrameCookie(name: string, value: string, expiresEpoch: number): void {
  const expires = new Date(expiresEpoch * 1000).toUTCString();
  // Path=/frame so the cookie is sent for /frame and /frame/base64 only.
  // SameSite=None;Secure is required because the viewer may be embedded in an
  // iframe (SmartMachines) — the <img> request is same-origin to CloudFront but
  // the top frame can be a different origin.
  document.cookie = `${name}=${value}; Path=/; Expires=${expires}; Secure; SameSite=None`;
}

let timer: ReturnType<typeof setTimeout> | undefined;

/**
 * Mint + set the CloudFront signed cookies for /frame*, then schedule a refresh.
 * No-op when no cookie Lambda is configured (frame path not wired in this deploy).
 */
export async function armFrameCookies(session: Session): Promise<void> {
  if (!config.frameCookieLambda) return;
  const lambda = new LambdaClient({ region: config.region, credentials: session.credentials });
  const out = await lambda.send(
    new InvokeCommand({
      FunctionName: config.frameCookieLambda,
      Payload: new TextEncoder().encode(JSON.stringify({})),
    }),
  );
  if (!out.Payload) throw new Error("frame cookie Lambda returned no payload");
  const resp = JSON.parse(new TextDecoder().decode(out.Payload)) as CookieResponse;
  if (!resp.cookies) throw new Error("frame cookie Lambda returned no cookies");

  for (const [name, value] of Object.entries(resp.cookies)) {
    setFrameCookie(name, value, resp.expires);
  }

  // Re-arm ~5 min before expiry so the live view never flips to 403 mid-session.
  const ttlMs = Math.max(60_000, (resp.expires - Math.floor(Date.now() / 1000) - 300) * 1000);
  if (timer) clearTimeout(timer);
  timer = setTimeout(() => {
    armFrameCookies(session).catch((e) => console.warn("frame cookie re-arm failed:", e));
  }, ttlMs);
}
