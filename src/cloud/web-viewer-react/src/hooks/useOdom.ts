/**
 * Live odometry subscription over AWS IoT Core MQTT (WebSocket), sibling of
 * useArmJoints. Subscribes to auto-heal/odom_raw (nav_msgs/Odometry, forwarded
 * by the ROS-MQTT bridge as { topic, data: {...} }) and returns the latest body
 * twist — linear.x (forward m/s) and angular.z (yaw rad/s) — which the digital
 * twin uses to spin the wheel joints when the robot drives.
 *
 * Reuses the SAME mqtt client contract/clientId pattern as useArmJoints so the
 * existing WebViewerCognitoPolicy (which already allows Subscribe/Receive on
 * auto-heal/odom_raw) covers it with no IoT policy change.
 */
import { useEffect, useRef, useState } from "react";
import mqtt, { type MqttClient } from "mqtt";
import { config } from "../config";
import { signIotMqttWsUrl } from "../api/sigv4";
import type { Session } from "../auth";

export type OdomTwist = { leftWheel: number; rightWheel: number; linear: number; angular: number; msgs: number; poseX: number; poseY: number; yaw: number };

export function useOdom(session: Session | null): OdomTwist {
  const [twist, setTwist] = useState<OdomTwist>({ leftWheel: 0, rightWheel: 0, linear: 0, angular: 0, msgs: 0, poseX: 0, poseY: 0, yaw: 0 });
  const msgsRef = useRef(0);
  // Accumulated wheel angles (radians) applied directly to the joints. Advancing
  // these PER odom message (by the actual pose delta) makes each real robot move
  // produce a definite, visible wheel jump — independent of frame timing or any
  // idle logic (the old velocity×delta frame loop barely nudged at ~1 msg/s).
  const leftRef = useRef(0);
  const rightRef = useRef(0);
  // Previous pose sample, to derive velocity from pose deltas (the robot's odom
  // twist is ~0 even while driving; motion is only in pose).
  const prevRef = useRef<{ x: number; y: number; yaw: number; t: number } | null>(null);

  useEffect(() => {
    const odomTopic = config.odomTopic || "auto-heal/odom_raw";
    if (!session || !config.iotEndpoint) return;
    let client: MqttClient | null = null;
    let cancelled = false;

    (async () => {
      try {
        const url = await signIotMqttWsUrl(config.iotEndpoint, session.credentials, config.region);
        if (cancelled) return;
        const clientId = `web-viewer-${Math.random().toString(16).slice(2, 10)}`;
        client = mqtt.connect(url, { clientId, protocolVersion: 4, reconnectPeriod: 5000 });

        client.on("connect", () => {
          client?.subscribe(odomTopic, { qos: 0 }, (err) => {
            if (err) console.warn("AMR odom MQTT subscribe failed:", err.message);
          });
        });
        client.on("message", (_topic, payload) => {
          try {
            const parsed = JSON.parse(payload.toString());
            const d = parsed.data || parsed;
            const pose = d?.pose?.pose || {};
            const pos = pose?.position || {};
            const ori = pose?.orientation || {};
            const px = Number(pos?.x ?? 0) || 0;
            const py = Number(pos?.y ?? 0) || 0;
            // yaw from quaternion (z,w dominate for a planar base)
            const qz = Number(ori?.z ?? 0) || 0;
            const qw = Number(ori?.w ?? 1) || 1;
            const yaw = Math.atan2(2 * qw * qz, 1 - 2 * qz * qz);
            const now = Date.now();
            const prev = prevRef.current;
            prevRef.current = { x: px, y: py, yaw, t: now };
            msgsRef.current += 1;
            if (!prev) {
              setTwist((p) => ({ ...p, msgs: msgsRef.current }));
              return;
            }
            // Signed forward distance (project XY move onto previous heading) and
            // yaw change since the last message — the ACTUAL motion this tick.
            const dxy = Math.hypot(px - prev.x, py - prev.y);
            const fwdSign = (px - prev.x) * Math.cos(prev.yaw) + (py - prev.y) * Math.sin(prev.yaw) >= 0 ? 1 : -1;
            let fwd = fwdSign * dxy;
            let dyaw = yaw - prev.yaw;
            dyaw = Math.atan2(Math.sin(dyaw), Math.cos(dyaw));
            // Deadband: this robot's odom jitters ~mm/sub-degree while stationary;
            // integrating that noise drifts the wheels slowly (seen as wheel:-1.4
            // over 320 msgs with lin/ang ~0). Ignore motion below the threshold so
            // only REAL driving spins the wheels.
            const MOVE_DB = 0.003; // m   (3mm)
            const YAW_DB = 0.01;   // rad (~0.6deg)
            if (Math.abs(fwd) < MOVE_DB) fwd = 0;
            if (Math.abs(dyaw) < YAW_DB) dyaw = 0;
            // Big scale so a real drive is an obvious spin (mecanum: forward spins
            // both sides same way, yaw spins them opposite).
            const SPIN = 200; // rad of wheel per m of travel
            const TURN = 25;  // rad of wheel per rad of yaw
            leftRef.current += fwd * SPIN - dyaw * TURN;
            rightRef.current += fwd * SPIN + dyaw * TURN;
            const dt = Math.max((now - prev.t) / 1000, 1e-3);
            setTwist({
              leftWheel: leftRef.current,
              rightWheel: rightRef.current,
              linear: fwd / dt,
              angular: dyaw / dt,
              msgs: msgsRef.current,
              poseX: px,
              poseY: py,
              yaw,
            });
          } catch {
            /* ignore malformed */
          }
        });
      } catch (e) {
        console.warn("Failed to connect odom MQTT:", e instanceof Error ? e.message : String(e));
      }
    })();

    return () => {
      cancelled = true;
      try {
        client?.end(true);
      } catch {
        /* noop */
      }
    };
  }, [session]);

  return twist;
}
