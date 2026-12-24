/**
 * Live arm-joint subscription over AWS IoT Core MQTT (WebSocket), ported from
 * the vanilla robot-viewer.js. Uses mqtt.js over a SigV4-presigned URL and
 * subscribes to ONE joints topic — the real robot's (config.armJointsTopic,
 * default) or Isaac Sim's (config.simArmJointsTopic) — never both, so the two
 * sources can't interleave on the twin. Returns the latest servo-degree map.
 *
 * Robot publishes: {joint1..joint6} in servo degrees, wrapped by the ROS-MQTT
 * bridge as { topic, data: {...} }. Isaac Sim publishes { data: {...}, time }.
 */
import { useEffect, useState } from "react";
import mqtt, { type MqttClient } from "mqtt";
import { config } from "../config";
import { signIotMqttWsUrl } from "../api/sigv4";
import type { Session } from "../auth";

export type JointDegrees = Partial<Record<"joint1" | "joint2" | "joint3" | "joint4" | "joint5" | "joint6", number>>;

export type ArmMqttStatus = "connecting" | "connected" | "live" | "error" | "closed";

export function useArmJoints(
  session: Session | null,
  topic: string = config.armJointsTopic
): {
  joints: JointDegrees;
  status: ArmMqttStatus;
  lastError: string | null;
} {
  const [joints, setJoints] = useState<JointDegrees>({});
  const [status, setStatus] = useState<ArmMqttStatus>("connecting");
  const [lastError, setLastError] = useState<string | null>(null);

  useEffect(() => {
    if (!session || !config.iotEndpoint) return;
    let client: MqttClient | null = null;
    let cancelled = false;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let refreshTimer: ReturnType<typeof setTimeout> | null = null;
    // Switching source: drop the previous source's pose so it is never shown as
    // if it came from the new one.
    setJoints({});
    setStatus("connecting");
    setLastError(null);

    // Re-sign + reconnect loop. The IoT MQTT-over-WebSocket URL is SigV4-presigned
    // and expires within minutes, and IoT Core also caps the WebSocket connection
    // lifetime — so a connection that "works for a while then stops" is the socket
    // dropping and every mqtt.js auto-reconnect reusing the SAME now-expired URL.
    // We therefore disable mqtt.js's internal reconnect (reconnectPeriod: 0) and
    // drive reconnection ourselves, re-signing with FRESH credentials each time.
    // We also proactively recycle the connection before the presigned URL / IoT
    // connection window expires, so the twin never goes stale in steady state.
    const PROACTIVE_RECYCLE_MS = 50 * 60 * 1000; // re-sign+reconnect every 50 min (< 1h cred/idToken ceiling)
    const RECONNECT_DELAY_MS = 3000;

    const scheduleReconnect = (why: string) => {
      if (cancelled) return;
      if (reconnectTimer) return; // already scheduled
      console.info(`AMR arm MQTT reconnecting (${why}) in ${RECONNECT_DELAY_MS}ms with a fresh signed URL`);
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        connect();
      }, RECONNECT_DELAY_MS);
    };

    const connect = async () => {
      if (cancelled) return;
      // Tear down any previous client before opening a new one. Detach it FIRST so
      // its "close" (fired while we await signing below) is recognised as stale.
      const old = client;
      client = null;
      if (refreshTimer) {
        clearTimeout(refreshTimer);
        refreshTimer = null;
      }
      try {
        old?.end(true);
      } catch {
        /* noop */
      }
      try {
        // Re-sign EVERY connect with current (auto-refreshed) credentials.
        const url = await signIotMqttWsUrl(config.iotEndpoint, session.credentials, config.region);
        if (cancelled) return;
        // Client id MUST match the IoT policy's iot:Connect resource
        // (client/web-viewer-*), else IoT denies the connection and the socket
        // closes immediately ("Not connected — model only").
        const clientId = `web-viewer-${Math.random().toString(16).slice(2, 10)}`;
        // reconnectPeriod: 0 -> we own reconnection (so it re-signs); mqtt.js would
        // otherwise silently retry the stale URL.
        const c = mqtt.connect(url, { clientId, protocolVersion: 4, reconnectPeriod: 0 });
        client = c;
        // Ignore events from a client we already replaced. connect() ends the old
        // client, and that client still fires "close"; acting on it scheduled a
        // reconnect that ended the NEW healthy client 3 s later, whose own "close"
        // scheduled the next one — a self-sustaining 3 s connect/disconnect loop
        // (status flapping connected/live/connecting).
        const current = () => !cancelled && client === c;

        c.on("connect", () => {
          if (!current()) return;
          console.info("AMR arm MQTT connected; subscribing", topic);
          setStatus("connected");
          c.subscribe(topic, { qos: 0 }, (err) => {
            if (err) {
              console.warn("AMR arm MQTT subscribe failed:", err.message);
              setLastError(`subscribe failed: ${err.message}`);
            }
          });
          // Proactively recycle before the signed URL / IoT window expires.
          if (refreshTimer) clearTimeout(refreshTimer);
          refreshTimer = setTimeout(() => {
            console.info("AMR arm MQTT proactive recycle (re-sign before expiry)");
            connect();
          }, PROACTIVE_RECYCLE_MS);
        });
        c.on("close", () => {
          if (!current()) return;
          setStatus((s) => (s === "live" ? "connecting" : "closed"));
          scheduleReconnect("close");
        });
        c.on("error", (e) => {
          if (!current()) return;
          const msg = (e as Error)?.message || String(e);
          console.warn("AMR arm MQTT error:", msg);
          setStatus("error");
          setLastError(msg);
          scheduleReconnect("error");
        });
        c.on("message", (msgTopic, payload) => {
          if (!current()) return;
          if (msgTopic !== topic) return; // only the selected source
          try {
            const parsed = JSON.parse(payload.toString());
            const data = parsed.data || parsed;
            setStatus("live");
            setJoints((prev) => ({ ...prev, ...data }));
          } catch (e) {
            console.warn("AMR arm MQTT parse error:", e);
          }
        });
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e);
        console.warn("Failed to connect arm MQTT:", msg);
        setStatus("error");
        setLastError(msg);
        scheduleReconnect("connect-exception");
      }
    };

    connect();

    return () => {
      cancelled = true;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (refreshTimer) clearTimeout(refreshTimer);
      try {
        client?.end(true);
      } catch {
        /* noop */
      }
    };
  }, [session, topic]);

  return { joints, status, lastError };
}

/** servo-degrees → URDF radians, ported verbatim from robot-viewer.js JOINT_MAP. */
export const JOINT_MAP: Record<string, { urdf: string; convert: (deg: number) => number }> = {
  joint1: { urdf: "arm1_Joint", convert: (deg) => (-(deg - 90) * Math.PI) / 180 },
  joint2: { urdf: "arm2_Joint", convert: (deg) => ((deg - 90) * Math.PI) / 180 },
  joint3: { urdf: "arm3_Joint", convert: (deg) => ((deg - 90) * Math.PI) / 180 },
  joint4: { urdf: "arm4_Joiint", convert: (deg) => ((deg - 90) * Math.PI) / 180 },
  joint5: { urdf: "arm5_Joint", convert: (deg) => ((deg - 90) * Math.PI) / 180 },
  joint6: {
    urdf: "rlink1_Joint",
    convert: (deg) => {
      const gripDeg = 180 - (deg / 180) * 46;
      return ((gripDeg - 180) * Math.PI) / 180;
    },
  },
};
