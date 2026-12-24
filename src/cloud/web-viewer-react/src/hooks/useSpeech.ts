/**
 * Web Speech API — speech-to-text (dictate goals) + text-to-speech (read replies).
 * Browser-native, no backend. Ports the vanilla chat.js voice behavior:
 *  - STT transcribes into the chat input for REVIEW; it never auto-sends (this
 *    drives a real robot). Interim results stream; final text accumulates.
 *  - TTS optionally reads agent replies aloud; toggle persisted in localStorage.
 */
import { useCallback, useEffect, useRef, useState } from "react";

// Minimal typings for the vendor-prefixed Web Speech API.
type SpeechRecognitionLike = {
  lang: string;
  interimResults: boolean;
  continuous: boolean;
  maxAlternatives: number;
  start: () => void;
  stop: () => void;
  onstart: (() => void) | null;
  onend: (() => void) | null;
  onerror: ((e: { error?: string }) => void) | null;
  onresult: ((e: SpeechResultEvent) => void) | null;
};
interface SpeechResultEvent {
  resultIndex: number;
  results: ArrayLike<ArrayLike<{ transcript: string }> & { isFinal: boolean }>;
}

function getSR(): (new () => SpeechRecognitionLike) | null {
  const w = window as unknown as {
    SpeechRecognition?: new () => SpeechRecognitionLike;
    webkitSpeechRecognition?: new () => SpeechRecognitionLike;
  };
  return w.SpeechRecognition || w.webkitSpeechRecognition || null;
}

export function useSpeech(opts: {
  /** Called with the current transcript so the caller can put it in the input. */
  onTranscript: (text: string) => void;
  /** Current input value when dictation starts (new speech is appended to it). */
  getBaseText: () => string;
}) {
  const { onTranscript, getBaseText } = opts;
  const sttSupported = !!getSR();
  const ttsSupported =
    typeof window !== "undefined" && "speechSynthesis" in window && "SpeechSynthesisUtterance" in window;

  const [listening, setListening] = useState(false);
  const [ttsEnabled, setTtsEnabled] = useState<boolean>(() => {
    try {
      return localStorage.getItem("amr_tts") === "1";
    } catch {
      return false;
    }
  });

  const recRef = useRef<SpeechRecognitionLike | null>(null);
  const baseRef = useRef("");
  const finalRef = useRef("");
  const onTranscriptRef = useRef(onTranscript);
  const getBaseRef = useRef(getBaseText);
  useEffect(() => {
    onTranscriptRef.current = onTranscript;
    getBaseRef.current = getBaseText;
  });

  useEffect(() => {
    const SR = getSR();
    if (!SR) return;
    const r = new SR();
    r.lang = "en-US";
    r.interimResults = true;
    r.continuous = false;
    r.maxAlternatives = 1;
    r.onstart = () => {
      setListening(true);
      finalRef.current = "";
      const cur = getBaseRef.current();
      baseRef.current = cur ? cur.replace(/\s*$/, "") + " " : "";
    };
    r.onend = () => setListening(false);
    r.onerror = (e) => {
      setListening(false);
      const err = e?.error || "unknown";
      if (err !== "no-speech" && err !== "aborted") {
        console.warn("Voice input error:", err);
      }
    };
    r.onresult = (e) => {
      let interim = "";
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const seg = e.results[i][0].transcript;
        if (e.results[i].isFinal) finalRef.current += seg;
        else interim += seg;
      }
      onTranscriptRef.current((baseRef.current + finalRef.current + interim).trimStart());
    };
    recRef.current = r;
    return () => {
      try {
        r.stop();
      } catch {
        /* noop */
      }
    };
  }, []);

  const toggleListening = useCallback(() => {
    const r = recRef.current;
    if (!r) return;
    if (listening) {
      try {
        r.stop();
      } catch {
        /* noop */
      }
    } else {
      try {
        r.start();
      } catch {
        /* start() throws if already active */
      }
    }
  }, [listening]);

  const speak = useCallback(
    (text: string) => {
      if (!ttsEnabled || !ttsSupported || !text) return;
      try {
        window.speechSynthesis.cancel();
        const u = new SpeechSynthesisUtterance(String(text));
        u.lang = "en-US";
        u.rate = 1.0;
        window.speechSynthesis.speak(u);
      } catch (e) {
        console.error("TTS failed:", e);
      }
    },
    [ttsEnabled, ttsSupported],
  );

  const stopSpeaking = useCallback(() => {
    if (ttsSupported) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* noop */
      }
    }
  }, [ttsSupported]);

  const setTts = useCallback(
    (on: boolean) => {
      setTtsEnabled(on);
      try {
        localStorage.setItem("amr_tts", on ? "1" : "0");
      } catch {
        /* noop */
      }
      if (!on) stopSpeaking();
    },
    [stopSpeaking],
  );

  return {
    sttSupported,
    ttsSupported,
    listening,
    toggleListening,
    ttsEnabled,
    setTts,
    speak,
    stopSpeaking,
  };
}
