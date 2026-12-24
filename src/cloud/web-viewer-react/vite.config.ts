import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Phase 0: standalone AutoHeal viewer (Cloudscape + React + Vite), unchanged backend.
// Dev server on 3001 to avoid clashing with the SmartMachines app (3000).
export default defineConfig({
  plugins: [react()],
  server: {
    host: true,
    port: 3001,
  },
  build: {
    outDir: "dist",
    sourcemap: false,
  },
});
