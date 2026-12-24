/**
 * Agent chat WebSocket hook — AMR-specific transport.
 *
 * Mirrors the SmartMachines `react-use-websocket` hook shape, but the AutoHeal
 * chat WS $connect route uses API Gateway AWS_IAM auth, so the handshake URL is
 * SigV4-signed with the Identity-Pool credentials (NOT a ?token= query param).
 * The message contract is unchanged from the vanilla chat.js:
 *   send: { action: 'sendMessage', prompt, sessionId }
 *   send: { action: 'resetSession', sessionId }   (STOP — fresh session for typed + voice)
 *   recv: { type: 'ack'|'agent_event'|'complete'|'error', ... }
 */
import { useCallback, useEffect, useRef } from "react";
import useWebSocket, { ReadyState } from "react-use-websocket";
import { config } from "../config";
import { signExecuteApiWsUrl } from "./sigv4";
import type { Session } from "../auth";

export interface AgentMessage {
  type: "ack" | "agent_event" | "complete" | "error" | string;
  data?: { event?: string; [k: string]: unknown };
  message?: string;
  [k: string]: unknown;
}

export function useAgentSocket(
  session: Session | null,
  onMessage?: (msg: AgentMessage) => void,
) {
  const onMessageRef = useRef(onMessage);
  useEffect(() => {
    onMessageRef.current = onMessage;
  }, [onMessage]);

  // The SigV4-presigned $connect handshake URL is valid only ~5 min and a NEW
  // signature is produced on every sign. We must therefore sign FRESH for each
  // (re)connect — but WITHOUT churning an already-open socket.
  //
  // react-use-websocket reopens the socket whenever its URL ARGUMENT changes. An
  // earlier version signed into a `signedUrl` state and refreshed it on a timer +
  // on every reconnect; because each signature differs, that changed the URL
  // constantly and forced reconnects (a connect STORM at startup and a reconnect
  // every 4 min — the UI stuck on "Connecting"). Fix: pass the URL as an ASYNC
  // GETTER. The library calls it only when it actually needs to (re)connect, so each
  // handshake gets a fresh signature and a live socket is never torn down by a
  // re-sign. The getter identity is kept STABLE (useCallback with no deps, reading
  // the session via a ref) so the hook does not re-subscribe on every render.
  const sessionRef = useRef(session);
  useEffect(() => {
    sessionRef.current = session;
  }, [session]);

  const getSignedUrl = useCallback(async (): Promise<string> => {
    const s = sessionRef.current;
    if (!s || !config.wsEndpoint) return "";
    try {
      return await signExecuteApiWsUrl(config.wsEndpoint, s.credentials, config.region);
    } catch (e) {
      console.error("Failed to sign chat WebSocket URL:", e);
      return "";
    }
  }, []);

  // Only connect once we actually have a session (avoids signing with no creds).
  const canConnect = !!session && !!config.wsEndpoint;

  const { sendJsonMessage, lastJsonMessage, readyState } = useWebSocket(
    getSignedUrl,
    {
      // Keep retrying on drop; the async getter above re-signs for each attempt, so
      // every reconnect handshake uses a fresh (non-expired) signature. No manual
      // re-sign/URL-swap here — that is what caused the reconnect storm.
      shouldReconnect: () => true,
      reconnectAttempts: 60,
      reconnectInterval: 3000,
    },
    canConnect,
  );

  // Keepalive. API Gateway closes a WebSocket after 10 min of IDLE (no frames in
  // EITHER direction). We send a tiny client->server ping every 5 min to reset that
  // idle timer so an idle chat session is not dropped mid-conversation.
  //
  // NOTE: we deliberately do NOT use react-use-websocket's built-in `heartbeat`,
  // because it force-CLOSES the socket if no message is RECEIVED within its timeout
  // (it assumes a server that echoes a pong). Our handler does not echo, and is
  // silent between agent turns, so that would wrongly kill an idle-but-healthy
  // socket. A one-way client ping defeats the idle timeout without that risk. The
  // handler routes on `action`; an unknown `ping` action is a safe no-op frame.
  useEffect(() => {
    if (readyState !== ReadyState.OPEN) return;
    const t = setInterval(() => {
      try {
        sendJsonMessage({ action: "ping" });
      } catch {
        /* send failures are handled by the reconnect logic */
      }
    }, 5 * 60 * 1000);
    return () => clearInterval(t);
  }, [readyState, sendJsonMessage]);

  useEffect(() => {
    if (lastJsonMessage) {
      setTimeout(() => onMessageRef.current?.(lastJsonMessage as AgentMessage), 0);
    }
  }, [lastJsonMessage]);

  const sendPrompt = useCallback(
    (prompt: string, sessionId: string) => {
      sendJsonMessage({ action: "sendMessage", prompt, sessionId });
    },
    [sendJsonMessage],
  );

  /** STOP: move typed AND voice commands to a fresh agent session and end the old
   *  sessions server-side (their containers stop; the next command starts on the
   *  current runtime version). Replies with {type: "session_reset"}. */
  const resetSession = useCallback(
    (sessionId: string) => {
      sendJsonMessage({ action: "resetSession", sessionId });
    },
    [sendJsonMessage],
  );

  return {
    sendPrompt,
    resetSession,
    isConnected: readyState === ReadyState.OPEN,
    connectionStatus: {
      [ReadyState.CONNECTING]: "Connecting",
      [ReadyState.OPEN]: "Connected",
      [ReadyState.CLOSING]: "Closing",
      [ReadyState.CLOSED]: "Disconnected",
      [ReadyState.UNINSTANTIATED]: "Uninstantiated",
    }[readyState],
  };
}
