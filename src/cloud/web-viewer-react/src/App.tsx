import Box from "@cloudscape-design/components/box";
import Spinner from "@cloudscape-design/components/spinner";
import { useStore } from "./store";
import { useEmbeddedSso } from "./embed";
import Login from "./pages/Login";
import Shell from "./components/Shell";
import ControlSurface from "./pages/ControlSurface";

/**
 * App root. Phase 0: a single cohesive AMR control surface behind login.
 * (Kept intentionally simple — the AMR is one interactive teleop/agentic
 * experience, not a multi-dashboard app. In Phase 1 this whole surface drops
 * into SmartMachines as the "Autonomous Mobility Robot" section.)
 */
export default function App() {
  const session = useStore((s) => s.session);
  // Inside SmartMachines: sign in with the parent's token instead of the login form.
  const embedState = useEmbeddedSso();

  if (!session) {
    if (embedState === "waiting") {
      return (
        <Box textAlign="center" padding="xxxl">
          <Spinner size="large" />
        </Box>
      );
    }
    return <Login />;
  }

  return (
    <Shell embedded={embedState === "authenticated"}>
      <ControlSurface />
    </Shell>
  );
}
