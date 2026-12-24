import { useEffect, useRef, useState } from "react";
import { Button, Container, Header, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";

/**
 * Live camera view — WebRTC frames served as JPEG via the same-origin
 * CloudFront `/frame` path (CloudFront → ALB → the Cosmos 3 frame server, which
 * decodes the robot's WebRTC stream). This is the vanilla viewer's PRIMARY path
 * (it polls `/frame?t=...` into an <img> at ~12fps); the robot streams over
 * WebRTC, not KVS ingestion, so there are no KVS HLS fragments to play.
 */
export default function LiveVideo() {
  const imgRef = useRef<HTMLImageElement | null>(null);
  const runningRef = useRef(false);
  const errorCountRef = useRef(0);
  const [status, setStatus] = useState<"connecting" | "live" | "reconnecting" | "down">("connecting");

  const startPolling = () => {
    runningRef.current = true;
    errorCountRef.current = 0;
    setStatus("connecting");
    loadNext();
  };

  const loadNext = () => {
    if (!runningRef.current || !imgRef.current) return;
    imgRef.current.src = `/frame?t=${Date.now()}`;
  };

  useEffect(() => {
    startPolling();
    return () => {
      runningRef.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const onImgLoad = () => {
    errorCountRef.current = 0;
    setStatus("live");
    // ~12fps
    setTimeout(loadNext, 80);
  };

  const onImgError = () => {
    errorCountRef.current += 1;
    if (errorCountRef.current < 10) {
      setStatus("reconnecting");
      setTimeout(loadNext, 2000);
    } else {
      setStatus("down");
      // Keep trying every 10s so it recovers when the robot streamer comes back.
      setTimeout(() => {
        errorCountRef.current = 0;
        loadNext();
      }, 10000);
    }
  };

  const statusEl = {
    connecting: <StatusIndicator type="loading">Connecting to camera…</StatusIndicator>,
    live: <StatusIndicator type="success">Live (WebRTC via CloudFront)</StatusIndicator>,
    reconnecting: <StatusIndicator type="warning">Reconnecting to stream…</StatusIndicator>,
    down: <StatusIndicator type="error">Camera not streaming — robot master may need a restart</StatusIndicator>,
  }[status];

  return (
    <Container
      fitHeight
      header={
        <Header
          variant="h2"
          actions={
            <Button iconName="refresh" onClick={startPolling}>
              Reload
            </Button>
          }
        >
          Live Camera
        </Header>
      }
    >
      <div style={{ width: "100%", minWidth: 0 }}>
        <SpaceBetween size="s">
          {/* Keep the status line from dictating the column width: it fills the
              full width and wraps, so a short message ("Reconnecting…") vs a long
              one ("Camera not streaming — …") no longer changes the Live View
              column width (the grid track was sizing to this text). */}
          <div style={{ width: "100%", minWidth: 0, whiteSpace: "normal", overflowWrap: "anywhere" }}>
            {statusEl}
          </div>
          {/* Fixed-size frame box: its dimensions NEVER depend on whether an image
              loaded, so a failed/broken frame can't feed its intrinsic size back into
              the Row-1 grid track. The <img> fills this box and is hidden when not
              live so the broken-image state never renders. */}
          <div
            style={{
              width: "100%",
              minWidth: 0,
              aspectRatio: "4 / 3",
              background: "#000",
              borderRadius: 8,
              overflow: "hidden",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
            }}
        >
          <img
            ref={imgRef}
            alt=""
            onLoad={onImgLoad}
            onError={onImgError}
            style={{
              width: "100%",
              height: "100%",
              objectFit: "contain",
              display: status === "live" ? "block" : "none",
            }}
          />
          {status !== "live" && (
            <span style={{ color: "#888", fontSize: 13, padding: 16, textAlign: "center" }}>
              {status === "down"
                ? "Camera not streaming"
                : status === "reconnecting"
                  ? "Reconnecting…"
                  : "Connecting…"}
            </span>
          )}
          </div>
        </SpaceBetween>
      </div>
    </Container>
  );
}
