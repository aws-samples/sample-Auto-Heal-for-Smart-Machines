import { useEffect, useRef, useState } from "react";
import Hls from "hls.js";
import {
  KinesisVideoClient,
  GetDataEndpointCommand,
} from "@aws-sdk/client-kinesis-video";
import {
  KinesisVideoArchivedMediaClient,
  GetHLSStreamingSessionURLCommand,
} from "@aws-sdk/client-kinesis-video-archived-media";
import { config } from "../config";
import { useStore } from "../store";

/**
 * SideView — the LIVE side/verification camera (KVS stream auto-heal-rover-camera)
 * as real video via KVS HLS playback (GetHLSStreamingSessionURL + hls.js), NOT
 * GetImages frame polling (which lags and isn't real video). Mirrors the KVS HLS
 * workshop playback approach.
 *
 * Two render modes:
 *   - Floating overlay (default): draggable by the header, ✕ closes it. Opened by
 *     the "Side view" button in RobotControls. Requires `onClose`.
 *   - Embedded/docked (`embedded`): renders inline (no fixed positioning, no drag,
 *     no close button) so it can be permanently docked below the Digital Twin in
 *     the same grid cell. Fills its container's width/height.
 */
export default function SideView({ onClose, embedded = false }: { onClose?: () => void; embedded?: boolean }) {
  const session = useStore((s) => s.session)!;
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const hlsRef = useRef<Hls | null>(null);
  const [status, setStatus] = useState<"connecting" | "live" | "error">("connecting");
  const [pos, setPos] = useState<{ x: number; y: number }>({ x: 80, y: 80 });

  // --- Drag handling (move by the header) ---
  const dragRef = useRef<{ dx: number; dy: number } | null>(null);
  const onDragStart = (e: React.MouseEvent) => {
    dragRef.current = { dx: e.clientX - pos.x, dy: e.clientY - pos.y };
    e.preventDefault();
  };
  useEffect(() => {
    const onMove = (e: MouseEvent) => {
      if (!dragRef.current) return;
      setPos({ x: e.clientX - dragRef.current.dx, y: e.clientY - dragRef.current.dy });
    };
    const onUp = () => {
      dragRef.current = null;
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, []);

  // --- Start KVS HLS live playback ---
  const start = async () => {
    setStatus("connecting");
    try {
      const kv = new KinesisVideoClient({ region: config.region, credentials: session.credentials });
      const ep = await kv.send(
        new GetDataEndpointCommand({
          StreamName: config.kvsStreamName,
          APIName: "GET_HLS_STREAMING_SESSION_URL",
        }),
      );
      const archived = new KinesisVideoArchivedMediaClient({
        region: config.region,
        credentials: session.credentials,
        endpoint: ep.DataEndpoint,
      });
      const resp = await archived.send(
        new GetHLSStreamingSessionURLCommand({
          StreamName: config.kvsStreamName,
          PlaybackMode: "LIVE",
          HLSFragmentSelector: { FragmentSelectorType: "SERVER_TIMESTAMP" },
          ContainerFormat: "FRAGMENTED_MP4",
          DiscontinuityMode: "ALWAYS",
          DisplayFragmentTimestamp: "NEVER",
          Expires: 3600,
        }),
      );
      const url = resp.HLSStreamingSessionURL!;
      const video = videoRef.current!;
      if (Hls.isSupported()) {
        hlsRef.current?.destroy();
        // Low-latency live tuning: stay as close to the live edge as KVS-HLS allows.
        //   - lowLatencyMode: use the LL-HLS code path (partial-segment handling).
        //   - liveSyncDurationCount: 1 -> target ~1 fragment (~1s) behind live.
        //   - liveMaxLatencyDurationCount: 3 -> if we drift >3 fragments behind,
        //     hls.js jumps back toward live rather than letting lag accumulate.
        //   - maxLiveSyncPlaybackRate: 1.5 -> when we fall behind the live edge,
        //     play up to 1.5x to CATCH UP smoothly (removes the session-long drift
        //     that makes the side view feel progressively more delayed) instead of
        //     a visible jump. This is the main perceived-lag win on the player side.
        //   - backBufferLength: 0 / liveBackBufferLength: 0 -> don't retain played
        //     fragments; keeps the buffer tight at the live edge.
        // NOTE: the KVS fragment-packaging + manifest floor (~3-5s) is server-side
        // and cannot be removed by any client setting — this only eliminates the
        // extra player-side buffering/drift on top of that floor.
        const h = new Hls({
          lowLatencyMode: true,
          liveSyncDurationCount: 1,
          liveMaxLatencyDurationCount: 3,
          maxLiveSyncPlaybackRate: 1.5,
          liveDurationInfinity: true,
          backBufferLength: 0,
          liveBackBufferLength: 0,
        });
        hlsRef.current = h;
        h.loadSource(url);
        h.attachMedia(video);
        h.on(Hls.Events.MANIFEST_PARSED, () => {
          video.play().catch(() => {});
          setStatus("live");
        });
        h.on(Hls.Events.ERROR, (_e, data) => {
          if (data.fatal) setStatus("error");
        });
      } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
        // Safari native HLS
        video.src = url;
        video.play().catch(() => {});
        setStatus("live");
      } else {
        setStatus("error");
      }
    } catch {
      setStatus("error");
    }
  };

  useEffect(() => {
    start();
    return () => {
      hlsRef.current?.destroy();
      hlsRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // --- Shared header content (status pill + reload; close only when floating) ---
  const statusPill = (
    <span>
      Side View{" "}
      <span style={{ color: status === "live" ? "#4caf50" : status === "error" ? "#ff6b6b" : "#ffa500" }}>
        ● {status === "live" ? "Live" : status === "error" ? "Unavailable" : "Connecting…"}
      </span>
    </span>
  );

  const videoPane = (
    <div style={{ background: "#000", flex: embedded ? 1 : undefined, minHeight: embedded ? 0 : 200, height: embedded ? "100%" : undefined, display: "flex", alignItems: "center", justifyContent: "center", position: "relative" }}>
      <video
        ref={videoRef}
        muted
        playsInline
        autoPlay
        style={{
          display: status === "live" ? "block" : "none",
          // Embedded: FILL the docked cell edge-to-edge (cover) so the video uses
          // the whole cell with no letterbox gaps. Floating: natural width.
          ...(embedded ? { width: "100%", height: "100%", objectFit: "cover" as const } : { width: "100%" }),
        }}
      />
      {status !== "live" && (
        <span style={{ color: "#888", fontSize: 12, padding: 24 }}>
          {status === "error" ? "Side camera unavailable (no HLS fragments?)" : "Connecting to side camera…"}
        </span>
      )}
    </div>
  );

  // --- Embedded/docked mode: the raw video fills the cell edge-to-edge, with NO
  // header/decorator. A small reload affordance floats in the corner only when the
  // stream isn't live, so a stuck stream can still be re-fetched without a chrome bar. ---
  if (embedded) {
    return (
      <div
        aria-label="Side camera view"
        style={{
          position: "relative",
          height: "100%",
          width: "100%",
          background: "#000",
          borderRadius: 8,
          overflow: "hidden",
        }}
      >
        {videoPane}
        {status !== "live" && (
          <button
            onClick={start}
            aria-label="Reload side view"
            title="Reload side view"
            style={{
              position: "absolute",
              top: 6,
              right: 6,
              background: "rgba(35,47,62,0.8)",
              color: "#fff",
              border: "none",
              borderRadius: 4,
              fontSize: 13,
              cursor: "pointer",
              padding: "2px 6px",
            }}
          >
            ⟳
          </button>
        )}
      </div>
    );
  }

  // --- Floating overlay mode (default) ---
  return (
    <div
      role="dialog"
      aria-label="Side camera view"
      style={{
        position: "fixed",
        left: pos.x,
        top: pos.y,
        width: 360,
        zIndex: 2000,
        background: "#0f1b2a",
        border: "1px solid #414d5c",
        borderRadius: 8,
        boxShadow: "0 8px 24px rgba(0,0,0,0.5)",
        overflow: "hidden",
        userSelect: "none",
      }}
    >
      {/* Header — drag handle + close button */}
      <div
        onMouseDown={onDragStart}
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "6px 10px",
          background: "#232f3e",
          cursor: "move",
          color: "#fff",
          fontSize: 13,
        }}
      >
        {statusPill}
        <span style={{ display: "flex", gap: 8 }}>
          <button
            onClick={start}
            aria-label="Reload side view"
            title="Reload"
            style={{ background: "transparent", color: "#fff", border: "none", fontSize: 13, cursor: "pointer", padding: "0 2px" }}
          >
            ⟳
          </button>
          <button
            onClick={onClose}
            aria-label="Close side view"
            title="Close"
            style={{ background: "transparent", color: "#fff", border: "none", fontSize: 16, lineHeight: 1, cursor: "pointer", padding: "0 4px" }}
          >
            ✕
          </button>
        </span>
      </div>

      {videoPane}
    </div>
  );
}
