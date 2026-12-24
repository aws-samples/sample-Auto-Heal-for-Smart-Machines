import React from "react";
import ReactDOM from "react-dom/client";
import "@cloudscape-design/global-styles/index.css";
import { applyMode, Mode } from "@cloudscape-design/global-styles";
import { loadRuntimeConfig } from "./config";
import App from "./App";

// Match the SmartMachines app: dark mode by default.
applyMode(Mode.Dark);

// Best-effort live-config fetch (frameServerUrl / cosmos3Ip) before first render,
// preserving the old viewer's runtime-config.json behavior. Never blocks startup.
loadRuntimeConfig().finally(() => {
  ReactDOM.createRoot(document.getElementById("root")!).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  );
});
