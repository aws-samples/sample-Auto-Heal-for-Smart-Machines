/**
 * Embedded single sign-on when this app runs in an iframe inside SmartMachines.
 *
 * Handshake (window.postMessage):
 *   1. child  -> parent  { type: "autoheal:ready" }                 (no data, target "*")
 *   2. parent -> child   { type: "autoheal:token", idToken }        (parent pins our origin)
 *   3. parent re-sends autoheal:token periodically with a refreshed ID token.
 *
 * Tokens are accepted ONLY from origins in config.embed.allowedParentOrigins and only
 * from window.parent. If no token arrives within EMBED_TIMEOUT_MS, the normal
 * login form is shown.
 */
import { useEffect, useState } from "react";
import { loginWithParentToken } from "./auth";
import { config } from "./config";
import { useStore } from "./store";

const EMBED_TIMEOUT_MS = 10_000;

export const isFramed = (() => {
  try {
    return window.self !== window.top;
  } catch {
    return true; // cross-origin access to window.top throws => we are framed
  }
})();

export type EmbedState = "disabled" | "waiting" | "authenticated" | "failed";

/** Drives embedded SSO. Returns "disabled" when not framed or not configured. */
export function useEmbeddedSso(): EmbedState {
  const setSession = useStore((s) => s.setSession);
  const embed = config.embed;
  const enabled = isFramed && !!embed?.providerName;
  const [state, setState] = useState<EmbedState>(enabled ? "waiting" : "disabled");

  useEffect(() => {
    if (!enabled || !embed) return;
    let latestToken = "";
    let signingIn = false;
    let done = false;

    const onMessage = async (event: MessageEvent) => {
      if (event.source !== window.parent) return;
      if (!embed.allowedParentOrigins.includes(event.origin)) return;
      const msg = event.data as { type?: unknown; idToken?: unknown } | null;
      if (!msg || msg.type !== "autoheal:token" || typeof msg.idToken !== "string") return;

      latestToken = msg.idToken; // refreshes are picked up by the credential provider
      if (done || signingIn) return;
      signingIn = true;
      try {
        const session = await loginWithParentToken(embed.providerName, () => latestToken);
        done = true;
        setSession(session);
        setState("authenticated");
      } catch (err) {
        console.error("Embedded SSO failed:", err);
        setState("failed");
      } finally {
        signingIn = false;
      }
    };

    window.addEventListener("message", onMessage);
    window.parent.postMessage({ type: "autoheal:ready" }, "*");
    const timer = window.setTimeout(() => {
      if (!done) setState((s) => (s === "waiting" ? "failed" : s));
    }, EMBED_TIMEOUT_MS);

    return () => {
      window.removeEventListener("message", onMessage);
      window.clearTimeout(timer);
    };
  }, [enabled, embed, setSession]);

  return state;
}
