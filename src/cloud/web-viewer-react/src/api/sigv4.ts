/**
 * SigV4 URL signing for WebSocket handshakes — preserves the exact contract the
 * AutoHeal backend expects, using @smithy/signature-v4 instead of hand-rolled
 * CryptoJS (the previous viewer's sigv4SignWsUrl / buildSignedUrl).
 *
 *  - signExecuteApiWsUrl: signs the chat WebSocket (service `execute-api`); the
 *    API Gateway $connect route uses AWS_IAM auth and validates this signature.
 *  - signIotMqttWsUrl: signs the IoT Core MQTT-over-WebSocket URL (service
 *    `iotdevicegateway`) for the 3D arm viewer's Paho/mqtt client.
 *
 * Both use presigned query-string SigV4 with an empty body (GET upgrade), host as
 * the only signed header, and the session token carried in the query string.
 */
import { SignatureV4 } from "@smithy/signature-v4";
import { Sha256 } from "@aws-crypto/sha256-js";
import type { AwsCredentialIdentityProvider } from "@smithy/types";

/**
 * Presign a wss:// URL for `execute-api` (the chat WebSocket). Returns a signed
 * https/wss URL with X-Amz-* query params appended.
 */
export async function signExecuteApiWsUrl(
  wsUrl: string,
  credentials: AwsCredentialIdentityProvider,
  region: string,
): Promise<string> {
  return presignWs(wsUrl, credentials, region, "execute-api");
}

/**
 * Presign the IoT Core MQTT-over-WebSocket URL. `endpoint` is the ATS IoT host
 * (e.g. xxxx-ats.iot.us-east-2.amazonaws.com); the MQTT WS path is `/mqtt`.
 *
 * IMPORTANT: IoT Core's WebSocket SigV4 has a quirk that differs from execute-api
 * (and from @smithy/signature-v4's generic presign): the session token for
 * temporary credentials must NOT be part of the SIGNED canonical query string —
 * it is appended AFTER X-Amz-Signature, unsigned. If it is included in the
 * signature (as smithy's presign does), IoT rejects the handshake and the 3D
 * arm falls back to "Model only (no MQTT)". So we sign this URL by hand,
 * replicating the vanilla robot-viewer.js buildSignedUrl exactly.
 */
export async function signIotMqttWsUrl(
  endpoint: string,
  credentials: AwsCredentialIdentityProvider,
  region: string,
): Promise<string> {
  const creds = await credentials();
  const service = "iotdevicegateway";
  const host = endpoint;
  const path = "/mqtt";

  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, ""); // YYYYMMDDTHHMMSSZ
  const dateStamp = amzDate.slice(0, 8);
  const scope = `${dateStamp}/${region}/${service}/aws4_request`;
  const algorithm = "AWS4-HMAC-SHA256";

  // Canonical query string — session token deliberately EXCLUDED from signing.
  const q: Record<string, string> = {
    "X-Amz-Algorithm": algorithm,
    "X-Amz-Credential": `${creds.accessKeyId}/${scope}`,
    "X-Amz-Date": amzDate,
    "X-Amz-SignedHeaders": "host",
  };
  const canonicalQuery = Object.keys(q)
    .sort()
    .map((k) => `${encodeURIComponent(k)}=${encodeURIComponent(q[k])}`)
    .join("&");

  const canonicalHeaders = `host:${host}\n`;
  const payloadHash = await sha256Hex("");
  const canonicalRequest = ["GET", path, canonicalQuery, canonicalHeaders, "host", payloadHash].join("\n");
  const stringToSign = [algorithm, amzDate, scope, await sha256Hex(canonicalRequest)].join("\n");

  const signingKey = await getSignatureKey(creds.secretAccessKey, dateStamp, region, service);
  const signature = toHex(await hmac(signingKey, stringToSign));

  let url = `wss://${host}:443${path}?${canonicalQuery}&X-Amz-Signature=${signature}`;
  if (creds.sessionToken) {
    // Appended AFTER the signature, NOT part of the signed query (IoT requirement).
    url += `&X-Amz-Security-Token=${encodeURIComponent(creds.sessionToken)}`;
  }
  return url;
}

// --- minimal SigV4 crypto helpers (via @aws-crypto/sha256-js) ---
async function sha256Hex(msg: string): Promise<string> {
  const h = new Sha256();
  h.update(msg);
  return toHex(await h.digest());
}
async function hmac(key: Uint8Array | string, msg: string): Promise<Uint8Array> {
  const h = new Sha256(key);
  h.update(msg);
  return h.digest();
}
async function getSignatureKey(
  secret: string,
  dateStamp: string,
  region: string,
  service: string,
): Promise<Uint8Array> {
  const kDate = await hmac(`AWS4${secret}`, dateStamp);
  const kRegion = await hmac(kDate, region);
  const kService = await hmac(kRegion, service);
  return hmac(kService, "aws4_request");
}
function toHex(bytes: Uint8Array): string {
  return Array.from(bytes)
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

async function presignWs(
  wsUrl: string,
  credentials: AwsCredentialIdentityProvider,
  region: string,
  service: string,
): Promise<string> {
  const u = new URL(wsUrl);
  const signer = new SignatureV4({
    service,
    region,
    credentials,
    sha256: Sha256,
    applyChecksum: false,
  });

  const presigned = await signer.presign(
    {
      protocol: u.protocol,
      hostname: u.hostname,
      port: u.port ? Number(u.port) : undefined,
      path: u.pathname,
      method: "GET",
      headers: { host: u.host },
      query: {},
    },
    { expiresIn: 300 },
  );

  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(presigned.query || {})) {
    if (Array.isArray(v)) v.forEach((vv) => q.append(k, vv));
    else if (v != null) q.append(k, String(v));
  }
  return `${u.protocol}//${u.host}${u.pathname}?${q.toString()}`;
}
