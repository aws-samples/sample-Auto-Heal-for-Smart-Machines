import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  Container,
  Header,
  SpaceBetween,
  StatusIndicator,
  Modal,
} from "@cloudscape-design/components";
import { useStore } from "../store";
import Lidar from "./Lidar";
import SideView from "./SideView";
import {
  drive,
  armControl,
  type DriveDirection,
  type ArmAction,
} from "../api/robotCommands";

/**
 * AMR robot controls — arm poses, a drive pad, and Lidar / Side-view overlays.
 * This is the AMR-specific control surface (distinct from the telemetry
 * dashboards of the other SmartMachines machines). Object detect/move/grasp is
 * driven from the agent chat, so the manual detect button was removed to keep
 * this panel compact and let Agent Control take more vertical space.
 */
export default function RobotControls() {
  const session = useStore((s) => s.session)!;
  const [status, setStatus] = useState<string>("");
  const [busy, setBusy] = useState(false);
  const [lidarOpen, setLidarOpen] = useState(false);
  const [sideViewOpen, setSideViewOpen] = useState(false);

  const run = async (label: string, fn: () => Promise<void>) => {
    setBusy(true);
    setStatus(label);
    try {
      await fn();
    } catch (e) {
      setStatus(`Error: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  // The robot's dead man stops an open-ended drive unless it is refreshed within ~1 s,
  // so while a drive button is held the same command is re-sent every DRIVE_REPEAT_MS.
  // Releasing the button (or the page losing it) stops the repeats and sends "stop".
  const DRIVE_REPEAT_MS = 300;
  const driveTimer = useRef<number | null>(null);
  const clearDriveTimer = () => {
    if (driveTimer.current !== null) {
      window.clearInterval(driveTimer.current);
      driveTimer.current = null;
    }
  };
  useEffect(() => clearDriveTimer, []);

  const driveHold = (dir: DriveDirection) => () => {
    clearDriveTimer();
    drive(session, dir).catch(() => {});
    driveTimer.current = window.setInterval(() => {
      drive(session, dir).catch(() => {});
    }, DRIVE_REPEAT_MS);
  };
  const driveStop = () => {
    clearDriveTimer();
    drive(session, "stop").catch(() => {});
  };

  const onArm = (action: ArmAction) => () =>
    run(`Arm: ${action}…`, async () => {
      await armControl(session, action);
      setStatus(`Arm: ${action}`);
    });

  const driveBtn = (dir: DriveDirection, label: string) => (
    <button
      onMouseDown={driveHold(dir)}
      onMouseUp={driveStop}
      onMouseLeave={driveStop}
      onTouchStart={driveHold(dir)}
      onTouchEnd={driveStop}
      style={{
        height: 40,
        width: 48,
        background: "#232f3e",
        color: "#fff",
        border: "1px solid #414d5c",
        borderRadius: 6,
        cursor: "pointer",
        fontSize: 18,
      }}
    >
      {label}
    </button>
  );

  return (
    <Container fitHeight header={<Header variant="h2">Robot Controls</Header>}>
      <SpaceBetween size="m">
        {/* Utility views moved to the top for quick access. */}
        <SpaceBetween size="xs" direction="horizontal">
          <Button iconName="map" onClick={() => setLidarOpen(true)}>
            Lidar view
          </Button>
          <Button iconName="video-on" onClick={() => setSideViewOpen(true)}>
            Side view
          </Button>
        </SpaceBetween>

        {status && (
          <StatusIndicator type={status.startsWith("Error") || status.startsWith("⚠️") ? "warning" : "info"}>
            {status}
          </StatusIndicator>
        )}

        <Box>
          <Header variant="h3">Arm</Header>
          <SpaceBetween size="xs" direction="horizontal">
            <Button onClick={onArm("up")} disabled={busy}>+ Up</Button>
            <Button onClick={onArm("down")} disabled={busy}>− Down</Button>
            <Button onClick={onArm("open")} disabled={busy}>Open</Button>
            <Button onClick={onArm("close")} disabled={busy}>Close</Button>
            <Button variant="primary" onClick={onArm("init")} disabled={busy}>Init</Button>
          </SpaceBetween>
        </Box>

        <Box>
          <Header variant="h3">Drive</Header>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(3, 48px)",
              gridTemplateRows: "repeat(3, 40px)",
              gap: 6,
              justifyContent: "center",
              alignItems: "center",
            }}
          >
            {/* Top row: in-place Z-axis rotation (mecanum yaw) on the corners,
                strafe-forward in the middle. ↺/↻ spin the robot about its vertical
                axis without translating (left/right wheels opposite); ↑ translates. */}
            <div style={{ textAlign: "center" }}>{driveBtn("turn_left", "↺")}</div>
            <div style={{ textAlign: "center" }}>{driveBtn("forward", "↑")}</div>
            <div style={{ textAlign: "center" }}>{driveBtn("turn_right", "↻")}</div>
            <div style={{ textAlign: "center" }}>{driveBtn("left", "←")}</div>
            <div style={{ textAlign: "center" }}>
              <button
                onClick={driveStop}
                title="Stop wheels"
                style={{
                  height: 40,
                  width: 48,
                  background: "#d13212",
                  color: "#fff",
                  border: "1px solid #414d5c",
                  borderRadius: 6,
                  cursor: "pointer",
                  fontSize: 14,
                }}
              >
                ■
              </button>
            </div>
            <div style={{ textAlign: "center" }}>{driveBtn("right", "→")}</div>
            <div />
            <div style={{ textAlign: "center" }}>{driveBtn("backward", "↓")}</div>
            <div />
          </div>
          <Box fontSize="body-s" color="text-body-secondary" padding={{ top: "xxs" }}>
            ↺ ↻ rotate in place (yaw) · ← → strafe · ↑ ↓ forward/back
          </Box>
        </Box>
      </SpaceBetween>

      <Modal
        visible={lidarOpen}
        onDismiss={() => setLidarOpen(false)}
        header="Lidar"
        size="large"
      >
        <Lidar />
      </Modal>

      {/* Draggable live side-view overlay (KVS). Rendered outside the Modal so it
          floats freely and can be moved around; closes via its own ✕. */}
      {sideViewOpen && <SideView onClose={() => setSideViewOpen(false)} />}
    </Container>
  );
}
