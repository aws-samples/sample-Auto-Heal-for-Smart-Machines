# AMR Operator Console (Cloudscape / React / Vite)

Phase 0 re-skin of the AutoHeal web viewer to the **Cloudscape** UI standard used by the
SmartMachines web app — same design system and toolchain (React 19 + TypeScript + Vite).

**Standalone:** this app runs entirely against the **unchanged AutoHeal backend**. There is
no SmartMachines integration here (that begins in Phase 1). The backend contract (Cognito
Identity-Pool SigV4 auth, KVS/HLS video, the agent chat WebSocket, IoT MQTT for the 3D arm,
and the `auto-heal-detect-object` Lambda) is identical to the previous vanilla viewer.

This is the sole operator viewer; the legacy vanilla HTML/JS viewer has been removed.

## Structure

```
src/
├── index.tsx                # entry: dark mode + runtime-config, render App
├── App.tsx                  # login gate → Shell → ControlSurface
├── config.ts                # VITE_* env → ViewerConfig (+ runtime-config.json)
├── auth.ts                  # Cognito USER_PASSWORD login → Identity-Pool creds
├── store.ts                 # zustand: session, detections, moveTarget
├── api/
│   ├── sigv4.ts             # presign execute-api (chat WS) + iotdevicegateway (MQTT)
│   ├── agentSocket.ts       # useAgentSocket — react-use-websocket over signed URL
│   └── robotCommands.ts     # detect/move/grasp/clear/drive/e-stop Lambda calls
├── hooks/useArmJoints.ts    # IoT MQTT (mqtt.js) live arm joints + servo→rad map
├── components/
│   ├── Shell.tsx            # Cloudscape TopNavigation + AppLayout (dark)
│   ├── LiveVideo.tsx        # KVS HLS + hls.js
│   ├── AgentChat.tsx        # Plan→Act→Reflect chat, Markdown, STOP
│   ├── RobotControls.tsx    # detect→move→grasp, drive pad (strafe + in-place Z-rotation), e-stop
│   └── RobotArm3D.tsx       # three/fiber + urdf-loader, live joints
└── pages/
    ├── Login.tsx
    └── ControlSurface.tsx   # the cohesive AMR control layout
```

The AMR control surface is intentionally **self-contained and portable** — in Phase 1 it
drops into the SmartMachines app as the "Autonomous Mobility Robot" section, sharing only
the Cloudscape design system (its interaction model is distinct from the SmartMachines
telemetry dashboards).

## Configuration

All config is public client identifiers via `VITE_*` env (no secrets), mapping the values
the old `config.js` held. Copy the example and adjust if needed:

```bash
cp .env.example .env
```

`VITE_*` values are **inlined into the bundle at build time**, so set `.env` (or pass the
env) **before** `npm run build`. `VITE_APP_TITLE` defaults to "Autonomous Mobility Robot".

## Deploy — CDK-managed (one command)

The **ViewerStack** builds this app in-synth (Vite, in a Node container) and ships the
built `dist/` to the viewer bucket, then invalidates CloudFront — no manual `aws s3 sync`.

```bash
cd IaC
CDK_DOCKER=finch npx cdk deploy ViewerStack -c region=us-east-2 -c account=<ACCOUNT_ID>
```
(omit `CDK_DOCKER=finch` on a Docker host).

How the CDK deploy handles config and shared assets:
- **Token config isn't baked into the bundle.** The Cognito ids / endpoints are
  CloudFormation tokens at synth time, so CDK writes them to **`/app-config.json`** at
  deploy time (via `Source.jsonData` with CDK token markers) and the app reads it at
  startup (`loadRuntimeConfig`). Only the static app title is passed as a Vite build env.
- **Shared bucket assets are protected.** The deployment uses `prune: false`, so `robot/`
  (URDF + meshes) and the EC2-owned `/runtime-config.json` (live IPs) are never deleted.
- The in-synth build needs a container builder on the synth host (Finch here).

### Manual deploy (fallback, no container builder)

```bash
cp .env.example .env      # bake VITE_* at build time
npm ci && npm run build
aws s3 sync dist/ s3://auto-heal-viewer-<ACCOUNT_ID>-<REGION>/ --region <REGION>   # NO --delete
aws cloudfront create-invalidation --distribution-id <DISTRIBUTION_ID> --paths "/*" --region <REGION>
```

> Do NOT pass `--delete` — it would remove `robot/` and `runtime-config.json`.

## Build / develop

```bash
npm ci
npm run dev      # http://localhost:3001
npm run build    # tsc -b && vite build → dist/
```

## Deployment

`cdk deploy ViewerStack` builds this app in-synth and ships `dist/` to the viewer
bucket (then invalidates CloudFront). This is the only operator viewer; the legacy
vanilla HTML/JS viewer has been removed from the repo. To revert a specific release,
redeploy an earlier commit of this app.
