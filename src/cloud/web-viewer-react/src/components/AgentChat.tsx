import { useCallback, useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  Container,
  Header,
  Input,
  StatusIndicator,
} from "@cloudscape-design/components";
import { useStore } from "../store";
import { useAgentSocket, type AgentMessage } from "../api/agentSocket";
import { emergencyStop } from "../api/robotCommands";
import { renderMarkdown } from "../util/markdown";
import { useSpeech } from "../hooks/useSpeech";

interface ChatItem {
  kind: "user" | "agent" | "system" | "phase" | "tool";
  text: string;
  markdown?: boolean;
  /** Where a user message came from: typed here (default), typed in another
   *  viewer tab, or spoken to the robot ("hey autobot …"). */
  source?: "typed" | "voice";
}

function newSessionEpoch(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
}

// Quick-goal buttons under the chat (ported from the vanilla viewer). Clicking
// one prefills the input for the operator to review/edit — it never auto-sends.
const QUICK_GOALS: { label: string; prompt: string }[] = [
  { label: "🎾 Pick up ball", prompt: "Pick up the tennis ball" },
  { label: "☕ Move cup", prompt: "Move the cup 30cm to the right" },
  { label: "👁 Detect", prompt: "What objects do you see?" },
  { label: "🚗 Drive", prompt: "Drive forward 1 meter" },
  { label: "🔎 Verify last task", prompt: "verify" },
];

/**
 * Agentic chat panel — Plan→Act→Reflect stream over the SigV4-signed WebSocket.
 * Preserves the vanilla chat.js event protocol and the STOP behavior (halt wheels
 * + start a fresh AgentCore session so the agent's memory is cleared).
 */
export default function AgentChat() {
  const session = useStore((s) => s.session)!;
  const [items, setItems] = useState<ChatItem[]>([
    { kind: "system", text: "Agent ready. Describe a goal for the robot." },
  ]);
  const [input, setInput] = useState("");
  const [processing, setProcessing] = useState(false);
  const sessionEpochRef = useRef<string>(newSessionEpoch());
  const listRef = useRef<HTMLDivElement | null>(null);

  // Voice: speech-to-text dictates into the input (never auto-sends); TTS reads
  // agent replies aloud. Ports the vanilla chat.js mic + speaker behavior.
  const speech = useSpeech({
    onTranscript: (text) => setInput(text),
    getBaseText: () => input,
  });

  const push = useCallback((item: ChatItem) => {
    setItems((prev) => [...prev, item]);
  }, []);

  // Auto-scroll the transcript to the bottom whenever a new item is appended
  // (runs after React commits the DOM, so scrollHeight includes the new item).
  useEffect(() => {
    const el = listRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [items]);

  const onMessage = useCallback(
    (msg: AgentMessage) => {
      switch (msg.type) {
        case "ack":
          break;
        case "agent_event": {
          const ev = msg.data || {};
          switch (ev.event) {
            case "phase_start":
              push({ kind: "phase", text: `${phaseIcon(String(ev.phase))} ${ev.message ?? ev.phase}` });
              break;
            case "phase_complete":
              if (ev.result) {
                push({ kind: "agent", text: String(ev.result), markdown: true });
              }
              break;
            case "agent_thinking":
              if (ev.text) push({ kind: "agent", text: String(ev.text), markdown: true });
              break;
            case "tool_call":
              push({ kind: "tool", text: `⚡ ${ev.tool ?? "tool"} ${ev.args ? JSON.stringify(ev.args) : ""}` });
              break;
            case "action":
              push({
                kind: "agent",
                text: typeof ev.result === "string" ? ev.result : JSON.stringify(ev.result, null, 2),
                markdown: true,
              });
              break;
            case "handoff":
              push({ kind: "system", text: `🔀 Handoff: ${(ev.from as string[])?.join(", ")} → ${(ev.to as string[])?.join(", ")}` });
              break;
            case "error":
              push({ kind: "system", text: `⚠️ [${ev.phase}] ${ev.message}` });
              break;
            case "complete":
              if (ev.message) push({ kind: "system", text: String(ev.message) });
              break;
          }
          break;
        }
        case "user_message":
          // A command that did NOT originate in this tab: spoken to the robot
          // ("hey autobot …") or typed in another viewer. Show it like a typed one
          // and mark the agent busy; its reasoning streams in as agent_event.
          if (msg.text) {
            const voice = msg.source === "voice";
            push({ kind: "user", text: voice ? `🎙 ${String(msg.text)}` : String(msg.text), source: voice ? "voice" : "typed" });
            setProcessing(true);
          }
          break;
        case "session_reset":
          // Server confirmed the new session (voice now follows it too). Nothing to render.
          break;
        case "busy":
          push({ kind: "system", text: `⏳ ${msg.message || "The robot is busy with the previous request."}` });
          break;
        case "complete":
          setProcessing(false);
          break;
        case "error":
          push({ kind: "agent", text: `⚠️ ${msg.message || "Agent error"}`, markdown: false });
          setProcessing(false);
          break;
      }
    },
    [push],
  );

  const { sendPrompt, resetSession, isConnected, connectionStatus } = useAgentSocket(session, onMessage);

  const send = () => {
    const text = input.trim();
    if (!text || processing || !isConnected) return;
    push({ kind: "user", text });
    setInput("");
    setProcessing(true);
    sendPrompt(text, sessionEpochRef.current);
  };

  const onStop = async () => {
    if (speech.listening) speech.toggleListening();
    push({ kind: "system", text: "🛑 Emergency stop — halting the robot's wheels…" });
    const ok = await emergencyStop(session);
    sessionEpochRef.current = newSessionEpoch(); // fresh AgentCore session → memory cleared
    // Tell the server too, so VOICE commands move to the new session and the old
    // sessions' containers are stopped (otherwise voice kept one session alive forever).
    if (isConnected) resetSession(sessionEpochRef.current);
    setProcessing(false);
    push({
      kind: "system",
      text: ok
        ? "🛑 Wheels halted. 🔄 New session started for typed and voice commands — the agent's memory is cleared."
        : "🔄 New session started for typed and voice commands (memory cleared). ⚠️ E-stop may not have been delivered — retry.",
    });
  };

  const statusType: "success" | "loading" = isConnected ? "success" : "loading";

  return (
    <Container
      header={
        <Header
          variant="h2"
          actions={
            <Button iconName="status-negative" onClick={onStop}>
              ⏹ STOP
            </Button>
          }
        >
          Agent Control
        </Header>
      }
    >
      {/* Reduced from 420 to 315 (−25%) so the whole page is shorter and the
          latest chat messages stay in view without scrolling the browser window.
          The transcript still auto-scrolls to the newest item within this height. */}
      <div style={{ display: "flex", gap: 16, height: 315 }} className="amr-chat-split">
        {/* Left: transcript (fills remaining width, scrolls internally). */}
        <div
          ref={listRef}
          style={{
            flex: 1,
            minWidth: 0,
            overflowY: "auto",
            padding: 8,
            background: "#0f1b2a",
            borderRadius: 8,
            display: "flex",
            flexDirection: "column",
            gap: 6,
          }}
        >
          {items.map((it, i) => (
            <ChatBubble key={i} item={it} />
          ))}
        </div>

        {/* Right: status + input + mic/send + quick goals (always visible). */}
        <div style={{ width: 340, flexShrink: 0, display: "flex", flexDirection: "column", gap: 8 }}>
          <StatusIndicator type={statusType}>{connectionStatus}</StatusIndicator>
          <Input
            value={input}
            placeholder="Describe a goal for the robot…"
            onChange={({ detail }) => setInput(detail.value)}
            onKeyDown={({ detail }) => {
              if (detail.key === "Enter") send();
            }}
            disabled={processing}
          />
          <div style={{ display: "flex", gap: 8 }}>
            {speech.sttSupported && (
              <Button
                variant={speech.listening ? "primary" : "normal"}
                iconName="microphone"
                onClick={speech.toggleListening}
                disabled={processing}
                ariaLabel={speech.listening ? "Stop dictation" : "Dictate a goal"}
              >
                {speech.listening ? "● Listening" : "🎤"}
              </Button>
            )}
            <Button variant="primary" onClick={send} loading={processing} disabled={!isConnected}>
              Send
            </Button>
          </div>

          {/* Quick goals — click to prefill the input (does NOT auto-send). */}
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            {QUICK_GOALS.map((g) => (
              <Button key={g.prompt} onClick={() => setInput(g.prompt)} disabled={processing}>
                {g.label}
              </Button>
            ))}
          </div>
        </div>
      </div>
    </Container>
  );
}

function ChatBubble({ item }: { item: ChatItem }) {
  const base: React.CSSProperties = {
    padding: "6px 10px",
    borderRadius: 8,
    maxWidth: "92%",
    fontSize: 13,
    lineHeight: 1.4,
    wordBreak: "break-word",
  };
  const styles: Record<ChatItem["kind"], React.CSSProperties> = {
    user: { ...base, alignSelf: "flex-end", background: "#0972d3", color: "#fff" },
    agent: { ...base, alignSelf: "flex-start", background: "#232f3e", color: "#e9ebed" },
    system: { ...base, alignSelf: "center", background: "transparent", color: "#8d99a8", fontStyle: "italic" },
    phase: { ...base, alignSelf: "flex-start", background: "#1a3b2e", color: "#7ce3b1", fontWeight: 600 },
    tool: { ...base, alignSelf: "flex-start", background: "#2a2438", color: "#c8b6e6", fontFamily: "monospace", fontSize: 12 },
  };
  const style =
    item.kind === "user" && item.source === "voice"
      ? { ...styles.user, background: "#6b40c4" } // spoken to the robot
      : styles[item.kind];
  if (item.markdown) {
    return <MarkdownBubble style={style} text={item.text} />;
  }
  return <div style={style}>{item.text}</div>;
}

/**
 * Agent Markdown, inserted as the DOMPurify-sanitized nodes from renderMarkdown()
 * (util/markdown.ts). Falls back to plain text if rendering fails.
 */
function MarkdownBubble({ style, text }: { style: React.CSSProperties; text: string }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const fragment = renderMarkdown(text);
    if (fragment) el.replaceChildren(fragment);
    else el.textContent = text;
  }, [text]);
  return <div ref={ref} style={style} />;
}

function phaseIcon(phase: string): string {
  switch (phase) {
    case "Plan":
      return "🧠";
    case "Act":
      return "⚡";
    case "Reflect":
      return "🔍";
    default:
      return "📋";
  }
}
