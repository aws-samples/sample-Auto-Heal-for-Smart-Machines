import { useEffect, useRef, useState } from "react";
import { ContentLayout, Box, SpaceBetween, Button, Container, Header } from "@cloudscape-design/components";
import { useStore } from "../store";
import { provisionCosmos3 } from "../api/robotCommands";
import LiveVideo from "../components/LiveVideo";
import AgentChat from "../components/AgentChat";
import RobotControls from "../components/RobotControls";
import RobotArm3D from "../components/RobotArm3D";

// Natural size of the diagram's content (its .canvas is 1500x900; add the h1/sub
// header + .board padding(22) + body padding(18)). We render the iframe at this
// fixed size and SCALE it to the available width so the WHOLE diagram fits on
// screen with no inner scrollbars.
const DIAGRAM_W = 1580;
const DIAGRAM_H = 1060;

/**
 * The AMR control surface — a cohesive, self-contained teleop + agentic console
 * (distinct from the SmartMachines telemetry dashboards). In Phase 1 this whole
 * layout mounts inside the SmartMachines Shell as the "Autonomous Mobility Robot"
 * section.
 *
 * Layout:
 *   Row 1: Live View | 3D Model | Robot Controls (equal thirds). The Lidar is a
 *          button within Robot Controls that opens a modal overlay.
 *   Row 2: Agent Control, full width (transcript left, input/quick-goals/mic/send right).
 */
export default function ControlSurface() {
  const session = useStore((s) => s.session);

  // On login, start the Cosmos 3 instance + coturn (and warm the endpoint) if
  // they're not already running — same as the vanilla viewer. Best-effort/once.
  useEffect(() => {
    if (session) {
      provisionCosmos3(session).then((r) => {
        if (r.status) console.info("Cosmos 3 provision:", r.status, r.message ?? "");
      });
    }
  }, [session]);

  // Scale the fixed-size diagram iframe to fit the container width so the whole
  // thing is visible on screen (no inner scrollbars). The iframe's natural WIDTH is
  // fixed (its .canvas is 1680px + padding); its natural HEIGHT is measured from the
  // loaded content (same-origin, so we can read scrollHeight) rather than guessed.
  // Recomputed on resize and on iframe load.
  const diagramWrapRef = useRef<HTMLDivElement | null>(null);
  const diagramFrameRef = useRef<HTMLIFrameElement | null>(null);
  const [diagramScale, setDiagramScale] = useState(1);
  const [diagramH, setDiagramH] = useState(DIAGRAM_H);
  useEffect(() => {
    const el = diagramWrapRef.current;
    if (!el) return;
    const measureHeight = () => {
      try {
        const doc = diagramFrameRef.current?.contentDocument;
        const h = doc?.body?.scrollHeight;
        if (h && h > 100) setDiagramH(h);
      } catch {
        /* cross-origin (shouldn't happen — same CloudFront origin); keep fallback */
      }
    };
    const recompute = () => {
      measureHeight();
      setDiagramScale(Math.min(1, el.clientWidth / DIAGRAM_W));
    };
    recompute();
    // Re-measure shortly after mount in case the diagram's inline script lays out
    // the wires/canvas slightly after load.
    const t = setTimeout(recompute, 600);
    const ro = new ResizeObserver(recompute);
    ro.observe(el);
    window.addEventListener("resize", recompute);
    return () => {
      clearTimeout(t);
      ro.disconnect();
      window.removeEventListener("resize", recompute);
    };
  }, []);

  // Smoothly scroll the architecture diagram (rendered at the bottom) into view.
  const scrollToDiagram = () => {
    document
      .getElementById("architecture-diagram")
      ?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  return (
    <ContentLayout>
      {/* The page title/description header was removed — the "Autonomous Mobility
          Robot" title is already shown in the TopNavigation (Shell.tsx), so the
          duplicate h1 + description here only consumed vertical space. Dropping it
          lets Row 1 and the Agent Control row move up and show more. */}
      {/* Responsive: collapse the 3-column row to a single column on narrow screens. */}
      <style>{`
        @media (max-width: 1100px) {
          .amr-row1 { grid-template-columns: 1fr !important; }
        }
      `}</style>
      <Box padding={{ horizontal: "l", bottom: "l" }}>
        <SpaceBetween size="l">
          {/* Top action: jump straight to the end-to-end architecture diagram
              rendered at the bottom of the page. */}
          <Box textAlign="right">
            <Button iconName="angle-down" onClick={scrollToDiagram}>
              View architecture diagram
            </Button>
          </Box>

          {/* Row 1: three panels sized to their (reduced) content; Row 2 (Agent
              Control) flows naturally below. No fixed height — that caused Row 1 to
              overlap Row 2 when content exceeded it. */}
          <div
            className="amr-row1"
            style={{
              display: "grid",
              gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr) 320px",
              gridAutoRows: "1fr",
              gap: 16,
              alignItems: "stretch",
            }}
          >
            <div style={{ display: "flex", flexDirection: "column", minWidth: 0, width: "100%" }}>
              <LiveVideo />
            </div>
            <div style={{ display: "flex", flexDirection: "column", minWidth: 0, width: "100%" }}>
              <RobotArm3D />
            </div>
            <div style={{ display: "flex", flexDirection: "column", minWidth: 0, width: "100%" }}>
              <RobotControls />
            </div>
          </div>

          {/* Row 2: Agent Control, full width. */}
          <AgentChat />

          {/* Architecture diagram — the self-contained end-to-end HTML, rendered in
              an ISOLATED iframe so its global theme CSS (:root !important vars) and
              inline script cannot bleed into / clobber the Cloudscape app styling.
              The iframe is rendered at the diagram's NATURAL size and scaled with a
              CSS transform to fit the container width, so the WHOLE diagram fits on
              screen with no inner scrollbars. Served as a static asset from
              public/architecture-diagram.html. */}
          <div id="architecture-diagram">
            <Container
              header={<Header variant="h2">AutoHeal — End-to-End Architecture</Header>}
            >
              <div
                ref={diagramWrapRef}
                style={{
                  width: "100%",
                  // Collapse the wrapper to the SCALED height so there is no extra
                  // whitespace below the (shrunk) diagram.
                  height: diagramH * diagramScale,
                  overflow: "hidden",
                }}
              >
                <iframe
                  ref={diagramFrameRef}
                  src="/architecture-diagram.html"
                  title="AutoHeal End-to-End Architecture Diagram"
                  scrolling="no"
                  onLoad={() => {
                    try {
                      const doc = diagramFrameRef.current?.contentDocument;
                      const h = doc?.body?.scrollHeight;
                      if (h && h > 100) setDiagramH(h);
                    } catch {
                      /* keep fallback height */
                    }
                    if (diagramWrapRef.current) {
                      setDiagramScale(Math.min(1, diagramWrapRef.current.clientWidth / DIAGRAM_W));
                    }
                  }}
                  style={{
                    width: DIAGRAM_W,
                    height: diagramH,
                    border: "none",
                    borderRadius: 8,
                    background: "#0b1017",
                    transform: `scale(${diagramScale})`,
                    transformOrigin: "top left",
                  }}
                />
              </div>
            </Container>
          </div>
        </SpaceBetween>
      </Box>
    </ContentLayout>
  );
}
