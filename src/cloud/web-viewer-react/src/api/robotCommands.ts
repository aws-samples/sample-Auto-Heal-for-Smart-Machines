/**
 * Robot command API — wraps the `auto-heal-detect-object` Lambda with the EXACT
 * payloads the vanilla viewer used (unchanged backend contract):
 *   detect : { detect_all: true }                          -> { detections: [...] }
 *   move   : { move_to: true, label, center, bbox }
 *   grasp  : { grasp: true, label }                        -> { statusCode, body }
 *   clear  : { target: null, clear: true }
 *   drive  : { drive: 'forward'|'backward'|'left'|'right'|'turn_left'|'turn_right'|'stop' }
 *   e-stop : drive('stop') sent a few times for delivery reliability
 */
import { LambdaClient, InvokeCommand } from "@aws-sdk/client-lambda";
import type { Session } from "../auth";
import { config } from "../config";
import type { Detection } from "../store";

function lambda(session: Session): LambdaClient {
  return new LambdaClient({ region: config.region, credentials: session.credentials });
}

async function invoke<T = unknown>(session: Session, payload: Record<string, unknown>): Promise<T> {
  const out = await lambda(session).send(
    new InvokeCommand({
      FunctionName: config.detectLambda,
      Payload: new TextEncoder().encode(JSON.stringify(payload)),
    }),
  );
  const text = out.Payload ? new TextDecoder().decode(out.Payload) : "{}";
  return JSON.parse(text) as T;
}

export async function detectObjects(session: Session): Promise<Detection[]> {
  const resp = await invoke<{ detections?: Detection[] }>(session, { detect_all: true });
  return resp.detections ?? [];
}

export async function moveToObject(session: Session, det: Detection): Promise<void> {
  await invoke(session, {
    move_to: true,
    label: det.label,
    center: det.center,
    bbox: det.bbox,
  });
}

export async function graspObject(
  session: Session,
  label: string,
): Promise<{ statusCode?: number; body?: string }> {
  return invoke(session, { grasp: true, label });
}

export async function clearOverlay(session: Session): Promise<void> {
  await invoke(session, { target: null, clear: true });
}

export type DriveDirection =
  | "forward"
  | "backward"
  | "left"
  | "right"
  | "turn_left"
  | "turn_right"
  | "stop";

export async function drive(session: Session, direction: DriveDirection): Promise<void> {
  await invoke(session, { drive: direction });
}

/**
 * Arm control — same contract as the vanilla viewer: invoke the Lambda with
 * `{ arm: action }`, which publishes `{action}` to `auto-heal/control/arm`.
 * The vanilla viewer exposed up | down | open | close | init.
 */
export type ArmAction = "up" | "down" | "open" | "close" | "init";

export async function armControl(session: Session, action: ArmAction): Promise<void> {
  await invoke(session, { arm: action });
}

/** Emergency stop — send drive:stop a few times for delivery reliability. */
export async function emergencyStop(session: Session): Promise<boolean> {
  try {
    for (let i = 0; i < 3; i++) {
      await drive(session, "stop");
    }
    return true;
  } catch (e) {
    console.error("emergencyStop failed:", e);
    return false;
  }
}

/**
 * Start the Cosmos 3 EC2 instance + coturn (and warm the SageMaker endpoint) if
 * they are not already running — invoked once on login, same as the vanilla
 * viewer. Best-effort: never blocks the UI. Returns the provision status.
 */
export async function provisionCosmos3(
  session: Session,
): Promise<{ status?: string; message?: string }> {
  try {
    const out = await lambda(session).send(
      new InvokeCommand({
        FunctionName: "auto-heal-cosmos3-provision",
        Payload: new TextEncoder().encode(JSON.stringify({})),
      }),
    );
    const text = out.Payload ? new TextDecoder().decode(out.Payload) : "{}";
    return JSON.parse(text);
  } catch (e) {
    console.warn("Cosmos 3 provision failed:", e);
    return { status: "error", message: e instanceof Error ? e.message : String(e) };
  }
}
