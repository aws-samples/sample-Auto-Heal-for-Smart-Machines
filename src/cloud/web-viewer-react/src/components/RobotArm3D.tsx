import { useEffect, useRef, useState } from "react";
import { Canvas, useThree, useFrame } from "@react-three/fiber";
import { OrbitControls, Grid } from "@react-three/drei";
import { Container, Header, SegmentedControl, StatusIndicator } from "@cloudscape-design/components";
import * as THREE from "three";
import URDFLoader, { type URDFRobot } from "urdf-loader";
import { config } from "../config";
import { useStore } from "../store";
import { useArmJoints, JOINT_MAP, type JointDegrees } from "../hooks/useArmJoints";
import { useOdom, type OdomTwist } from "../hooks/useOdom";
import SideView from "./SideView";

/**
 * 3D robot arm viewer — three/fiber + urdf-loader, with live joint values from
 * IoT MQTT. Ports the vanilla robot-viewer.js (same URDF + servo→radian mapping).
 *
 * Joint source toggle: "Live robot" (default, auto-heal/arm6_joints from the real
 * robot) or "Sim" (auto-heal/sim/arm6_joints from Isaac Sim). Exactly one topic is
 * subscribed at a time. The selection is NOT persisted — every load starts on the
 * live robot. Odometry (base position / wheels) always comes from the real robot.
 */
type JointSource = "live" | "sim";

export default function RobotArm3D() {
  const session = useStore((s) => s.session);
  const [source, setSource] = useState<JointSource>("live");
  const topic = source === "sim" ? config.simArmJointsTopic : config.armJointsTopic;
  const { joints, status, lastError } = useArmJoints(session, topic);
  const twist = useOdom(session);
  // Live robot base position (scene coords), shared so the camera can follow it.
  const baseTargetRef = useRef(new THREE.Vector3(0, 0.15, 0));
  const who = source === "sim" ? "Isaac Sim" : "robot";

  const statusEl = (() => {
    switch (status) {
      case "live":
        return <StatusIndicator type="success">{source === "sim" ? "Sim" : "Live"}</StatusIndicator>;
      case "connected":
        return <StatusIndicator type="info">{`Connected — waiting for ${who} data`}</StatusIndicator>;
      case "connecting":
        return <StatusIndicator type="loading">{`Connecting to ${who}…`}</StatusIndicator>;
      case "error":
        return <StatusIndicator type="error">{`MQTT error${lastError ? `: ${lastError}` : ""}`}</StatusIndicator>;
      case "closed":
      default:
        return <StatusIndicator type="warning">Not connected — model only</StatusIndicator>;
    }
  })();

  return (
    <Container
      fitHeight
      header={
        <Header variant="h2">
          {/* Single non-wrapping row with a fixed height: title and toggle never
              move; only the status text (truncated with an ellipsis) varies. This
              stops long connection messages from pushing the toggle onto a second
              line, which resized the card and shifted the Agent Control panel. */}
          <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "nowrap", height: 32, overflow: "hidden" }}>
            <span style={{ flex: "none" }}>Digital Twin</span>
            <span
              title={typeof status === "string" ? status : undefined}
              style={{
                flex: "1 1 0",
                minWidth: 0,
                fontSize: 12,
                fontWeight: 400,
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {statusEl}
            </span>
            <div style={{ flex: "none" }}>
              <SegmentedControl
                label="Digital twin joint source"
                selectedId={source}
                onChange={({ detail }) => setSource(detail.selectedId as JointSource)}
                options={[
                  { id: "live", text: "Live robot" },
                  { id: "sim", text: "Sim" },
                ]}
              />
            </div>
          </div>
        </Header>
      }
    >
      {/* Two stacked views in one cell: Digital Twin (3D) on top, the live Side
          View docked directly below it. The column FILLS the Container's
          (fitHeight) cell — height:100% — so if Row 1 stretches the cell to match
          a taller sibling (e.g. Live View), the stacked views grow to use that
          space instead of leaving a gap below the side view. minHeight keeps a
          sane floor on short viewports. The twin and docked side view split the
          cell roughly evenly so the side view is not a thin strip. */}
      <div style={{ display: "flex", flexDirection: "column", gap: 8, height: "100%", minHeight: 320 }}>
        <div style={{ flex: 1, minHeight: 140, background: "#0f1b2a", borderRadius: 8, position: "relative" }}>
          <Canvas camera={{ position: [0.6, 0.5, 0.6], fov: 50 }} shadows>
            <ambientLight intensity={0.8} />
            <directionalLight position={[2, 4, 3]} intensity={1.1} />
            <Grid args={[2, 2]} cellColor="#2a3b4d" sectionColor="#3a4b5d" infiniteGrid fadeDistance={6} />
            <UrdfRobot joints={joints} twist={twist} baseTargetRef={baseTargetRef} />
            <FollowControls targetRef={baseTargetRef} />
          </Canvas>
        </div>
        {/* Permanently docked side/verification camera (embedded mode: raw video,
            no header/decorator — fills the cell). The floating "Side view" button
            in RobotControls still opens the draggable overlay independently. */}
        <div style={{ flex: 1, minHeight: 140, display: "flex" }}>
          <SideView embedded />
        </div>
      </div>
    </Container>
  );
}

function UrdfRobot({ joints, twist, baseTargetRef }: { joints: JointDegrees; twist: OdomTwist; baseTargetRef: React.MutableRefObject<THREE.Vector3> }) {
  const { scene } = useThree();
  const robotRef = useRef<URDFRobot | null>(null);
  const baseRef = useRef<THREE.Group | null>(null);
  const [loaded, setLoaded] = useState(false);

  // Load the URDF once.
  useEffect(() => {
    const manager = new THREE.LoadingManager();
    const loader = new URDFLoader(manager);
    // The M3Pro URDF uses ROS-style mesh paths (package://M3Pro/meshes/…, needed by
    // MoveIt / Isaac Sim). Map the package to the directory the URDF is served from
    // (/robot/), where ViewerStack ships the meshes at robot/meshes/*.STL.
    loader.packages = { M3Pro: config.urdfUrl.replace(/\/[^/]*$/, "") };
    let robot: URDFRobot | null = null;
    loader.load(config.urdfUrl, (r: URDFRobot) => {
      robot = r;
      // Orient Z-up URDF into three's Y-up scene (same as the vanilla viewer).
      r.rotation.x = -Math.PI / 2;
      // Remove joint limits so the 3D model tracks the full physical servo range.
      Object.values(r.joints).forEach((j: any) => {
        j.ignoreLimits = true;
      });
      robotRef.current = r;
      // Wrap the robot in a base group so odom pose can translate/rotate the
      // whole robot across the grid WITHOUT clobbering the robot's own Z-up->Y-up
      // rotation (spinning wheels alone never moves it on the floor).
      const base = new THREE.Group();
      base.add(r);
      baseRef.current = base;
      scene.add(base);
      setLoaded(true);
    });
    return () => {
      if (baseRef.current) scene.remove(baseRef.current);
      robotRef.current = null;
      baseRef.current = null;
    };
  }, [scene]);

  // Apply live joint values.
  useEffect(() => {
    const robot = robotRef.current;
    if (!robot || !loaded) return;
    for (const [key, mapping] of Object.entries(JOINT_MAP)) {
      const deg = (joints as Record<string, number | undefined>)[key];
      if (deg === undefined) continue;
      const joint = robot.joints[mapping.urdf];
      if (joint) joint.setJointValue(mapping.convert(deg));
    }
  }, [joints, loaded]);

  // Spin the wheels from accumulated odometry. useOdom advances leftWheel/
  // rightWheel per odom message by the actual pose delta, so each real robot
  // move produces a definite wheel-angle change here — set the joints to those
  // accumulated angles directly. ignoreLimits (set on load) lets the revolute
  // wheel joints rotate freely.
  useEffect(() => {
    const robot = robotRef.current;
    if (!robot || !loaded) return;
    const setWheel = (name: string, v: number) => {
      const j = robot.joints[name];
      if (j) j.setJointValue(v);
    };
    setWheel("lwheel1_Joint", twist.leftWheel);
    setWheel("lwheel2_Joint", twist.leftWheel);
    setWheel("rwheel1_Joint", twist.rightWheel);
    setWheel("rwheel2_Joint", twist.rightWheel);
  }, [twist.leftWheel, twist.rightWheel, loaded]);

  // Drive the robot ACROSS the grid from odom pose. Spinning wheels alone keeps
  // the robot in place; moving the base group translates/rotates the whole robot
  // on the floor. Pose is applied RELATIVE to the first sample so the robot
  // starts centered, and scaled up so this robot's small/low-res odom motion is
  // visible on the grid. URDF root is Z-up->Y-up (rotation.x=-90), so world +x
  // maps to scene +x and world +y maps to scene -z; yaw is about scene +y.
  const originRef = useRef<{ x: number; y: number } | null>(null);
  useEffect(() => {
    const base = baseRef.current;
    if (!base || !loaded) return;
    if (twist.msgs === 0) return;
    if (!originRef.current) originRef.current = { x: twist.poseX, y: twist.poseY };
    const SCALE = 2; // amplify cm-scale odom translation into visible grid motion
    const dx = (twist.poseX - originRef.current.x) * SCALE;
    const dy = (twist.poseY - originRef.current.y) * SCALE;
    base.position.set(dx, 0, -dy);
    base.rotation.y = twist.yaw;
    // Share the robot's base position so the camera can follow it (keep the small
    // vertical offset so the camera targets the robot body, not the floor).
    baseTargetRef.current.set(dx, 0.15, -dy);
  }, [twist.poseX, twist.poseY, twist.yaw, twist.msgs, loaded]);

  return null;
}

// OrbitControls that keep the robot centred as it drives across the grid.
// Without this the target is pinned at the origin and the robot drives out of
// view (the operator had to pan to find it). The camera smoothly tracks the
// robot's base position each frame while still allowing orbit/zoom/pan.
function FollowControls({ targetRef }: { targetRef: React.MutableRefObject<THREE.Vector3> }) {
  const controlsRef = useRef<any>(null);
  useFrame(() => {
    const c = controlsRef.current;
    if (!c) return;
    // Ease the orbit target toward the robot so motion is smooth, not jumpy.
    c.target.lerp(targetRef.current, 0.15);
    c.update();
  });
  return <OrbitControls ref={controlsRef} enablePan target={[0, 0.15, 0]} />;
}
