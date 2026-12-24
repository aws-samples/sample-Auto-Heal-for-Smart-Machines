import { useEffect, useRef } from "react";
import { Container, Header, StatusIndicator } from "@cloudscape-design/components";
import { useStore } from "../store";
import { useLidar } from "../hooks/useLidar";
import { MAX_RANGE, FOOT_FRONT, FOOT_REAR, FOOT_HALF_W, type LaserScan } from "../util/lidar";

const SCALE = 120; // pixels per meter (fits the panel)
const ROBOT_SIZE = 8;

/**
 * Lidar bird's-eye view — 2D top-down point cloud of the fused scan0+scan1.
 * Ports the vanilla lidar.js canvas rendering. Polls S3 while mounted; shows the age of
 * the newest scan and warns when it is stale.
 */
export default function Lidar() {
  const session = useStore((s) => s.session);
  const { scan, error, ageS } = useLidar(session, true);
  const stale = ageS != null && ageS > 8;
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useEffect(() => {
    render(canvasRef.current, scan);
  }, [scan]);

  return (
    <Container
      fitHeight
      header={
        <Header variant="h2">
          Lidar{" "}
          <span style={{ fontSize: 12, fontWeight: 400 }}>
            {error ? (
              <StatusIndicator type="warning">No data</StatusIndicator>
            ) : scan && stale ? (
              <StatusIndicator type="warning">{`STALE — newest scan is ${Math.round(ageS!)}s old`}</StatusIndicator>
            ) : scan ? (
              <StatusIndicator type="success">
                {`Live (scan0 + scan1)${ageS != null ? ` · ${ageS.toFixed(0)}s old` : ""}`}
              </StatusIndicator>
            ) : (
              <StatusIndicator type="loading">Waiting for scans…</StatusIndicator>
            )}
          </span>
        </Header>
      }
    >
      <div style={{ background: "#0d1525", borderRadius: 8, display: "flex", justifyContent: "center" }}>
        <canvas ref={canvasRef} width={360} height={360} style={{ width: "100%", maxWidth: 360 }} />
      </div>
    </Container>
  );
}

function render(canvas: HTMLCanvasElement | null, scan: LaserScan | null) {
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const w = canvas.width;
  const h = canvas.height;
  const cx = w / 2;
  const cy = h / 2;

  ctx.fillStyle = "#0d1525";
  ctx.fillRect(0, 0, w, h);

  // Range rings
  ctx.strokeStyle = "#1e2a3a";
  ctx.lineWidth = 1;
  for (let r = 0.5; r <= MAX_RANGE; r += 0.5) {
    ctx.beginPath();
    ctx.arc(cx, cy, r * SCALE, 0, Math.PI * 2);
    ctx.stroke();
    ctx.fillStyle = "#444";
    ctx.font = "10px sans-serif";
    ctx.fillText(`${r}m`, cx + r * SCALE + 3, cy - 3);
  }

  // Axes
  ctx.strokeStyle = "#333";
  ctx.beginPath();
  ctx.moveTo(cx, 0);
  ctx.lineTo(cx, h);
  ctx.moveTo(0, cy);
  ctx.lineTo(w, cy);
  ctx.stroke();

  // Robot footprint (to scale) + forward arrow. Points inside it are the robot itself
  // and are never drawn; anything just outside it is a real obstacle.
  ctx.fillStyle = "rgba(0,115,187,0.35)";
  ctx.strokeStyle = "#0073bb";
  ctx.lineWidth = 1;
  const fx = cx - FOOT_HALF_W * SCALE;
  const fy = cy - FOOT_FRONT * SCALE;
  ctx.fillRect(fx, fy, 2 * FOOT_HALF_W * SCALE, (FOOT_FRONT - FOOT_REAR) * SCALE);
  ctx.strokeRect(fx, fy, 2 * FOOT_HALF_W * SCALE, (FOOT_FRONT - FOOT_REAR) * SCALE);
  ctx.fillStyle = "#0073bb";
  ctx.beginPath();
  ctx.arc(cx, cy, ROBOT_SIZE / 2, 0, Math.PI * 2);
  ctx.fill();
  ctx.strokeStyle = "#0073bb";
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(cx, cy - ROBOT_SIZE);
  ctx.lineTo(cx, cy - ROBOT_SIZE - 12);
  ctx.lineTo(cx - 4, cy - ROBOT_SIZE - 8);
  ctx.moveTo(cx, cy - ROBOT_SIZE - 12);
  ctx.lineTo(cx + 4, cy - ROBOT_SIZE - 8);
  ctx.stroke();

  // Scan points (colored by distance)
  if (scan) {
    const ranges = scan.ranges || [];
    const angleMin = scan.angle_min || 0;
    const angleInc = scan.angle_increment || (Math.PI * 2) / ranges.length;
    for (let i = 0; i < ranges.length; i++) {
      const r = ranges[i];
      if (r <= 0 || r > MAX_RANGE || !isFinite(r)) continue;
      const angle = angleMin + i * angleInc;
      const px = cx - r * Math.sin(angle) * SCALE;
      const py = cy - r * Math.cos(angle) * SCALE;
      if (scan.shadow?.[i]) {
        // Inferred from a run of no-echo samples (dark/absorbing object): hollow marker.
        ctx.strokeStyle = "#d500f9";
        ctx.lineWidth = 1;
        ctx.strokeRect(px - 2, py - 2, 4, 4);
        continue;
      }
      ctx.fillStyle = r < 0.3 ? "#f44336" : r < 0.6 ? "#ff9800" : "#4caf50";
      ctx.fillRect(px - 1.5, py - 1.5, 3, 3);
    }
  }

  // Legend
  ctx.font = "11px sans-serif";
  ctx.fillStyle = "#f44336";
  ctx.fillRect(10, h - 50, 8, 8);
  ctx.fillStyle = "#aaa";
  ctx.fillText("< 0.3m (danger)", 22, h - 42);
  ctx.fillStyle = "#ff9800";
  ctx.fillRect(10, h - 35, 8, 8);
  ctx.fillStyle = "#aaa";
  ctx.fillText("< 0.6m (warning)", 22, h - 27);
  ctx.fillStyle = "#4caf50";
  ctx.fillRect(10, h - 20, 8, 8);
  ctx.fillStyle = "#aaa";
  ctx.fillText("> 0.6m (clear)", 22, h - 12);
  ctx.strokeStyle = "#d500f9";
  ctx.strokeRect(150, h - 20, 8, 8);
  ctx.fillStyle = "#aaa";
  ctx.fillText("no echo (dark object?)", 162, h - 12);
}
