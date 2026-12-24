#!/usr/bin/env python3
"""
Auto-heal robot voice commands: "autobot, <command>" ("hey autobot" also works).

Listens on the USB sound board's microphone, segments speech with WebRTC VAD,
transcribes each utterance locally with SenseVoiceSmall (FunASR, GPU), and when
the transcript starts with the wake word ("autobot", optionally "hey autobot") publishes
the rest of the sentence as a chat command:

    topic   auto-heal/voice/command
    payload {"text": "pick the red cylinder", "heard": "<full transcript>",
             "source": "voice", "id": "<uuid>", "ts": <epoch>, "thing": "<thing>"}

The cloud (IoT rule -> chat WebSocket handler) runs it exactly like a command
typed in the viewer chat and shows it in every open viewer. Saying only the wake
word ("autobot") makes the robot answer "Yes?" and treat the NEXT utterance
(within WAKE_FOLLOWUP_S) as the command.

No network listener: audio stays on the robot; only the recognised command text
is published, over the robot's existing mutual-TLS IoT connection.

Env (all optional):
  VOICE_DRY_RUN=1        log transcripts only, never publish
  WAKE_PHRASES           comma list, default "autobot" (a leading "hey" is optional)
  ASR_MODEL_DIR          default /home/jetson/MODELS/asr/SenseVoiceSmall
  ASR_DEVICE             default cuda:0 (falls back to cpu)
  MIC_SOURCE             PulseAudio source name (auto-detects the C-Media card)
  MIC_GAIN               digital pre-gain before VAD/ASR, default 1.0 (higher clipped)
  VAD_MODE               webrtcvad aggressiveness 0-3, default 3
"""

import difflib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import uuid

import numpy as np
import paho.mqtt.client as mqtt
import webrtcvad

sys.path.insert(0, "/etc/auto-heal")  # backend_config.py is deployed here
from backend_config import load_backend_config  # noqa: E402

VOICE_TOPIC = "auto-heal/voice/command"
LOG_TRANSCRIPTS = os.environ.get("VOICE_LOG_TRANSCRIPTS") == "1"  # debugging only
SPEAK_TOPIC = "auto-heal/control/speak"
MQTT_PORT = 8883

RATE = 16000
FRAME_MS = 30
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2           # s16le mono
PREROLL_FRAMES = 10                                  # 300 ms kept before speech start
START_VOICED = 6                                     # voiced frames out of last 10 to start
END_SILENCE_FRAMES = 20                              # ~600 ms of silence ends an utterance
MIN_UTTER_FRAMES = 12                                # ignore < ~360 ms blips
MAX_UTTER_FRAMES = int(8000 / FRAME_MS)              # hard cap 8 s
WAKE_FOLLOWUP_S = 15.0                               # measured from the START of the next utterance
SPEAKING_TAIL_S = 0.6                                # ignore mic briefly after TTS ends
MAX_COMMAND_CHARS = 300

DRY_RUN = os.environ.get("VOICE_DRY_RUN", "0") in ("1", "true", "True")
WAKE_PHRASES = [p.strip().lower() for p in
                os.environ.get("WAKE_PHRASES", "autobot").split(",") if p.strip()]
ASR_MODEL_DIR = os.environ.get("ASR_MODEL_DIR", "/home/jetson/MODELS/asr/SenseVoiceSmall")
ASR_DEVICE = os.environ.get("ASR_DEVICE", "cuda:0")
MIC_GAIN = float(os.environ.get("MIC_GAIN", "1.0"))
VAD_MODE = int(os.environ.get("VAD_MODE", "3"))


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------------------
# Wake phrase matching
# ---------------------------------------------------------------------------
# Wake word: "autobot" ("hey autobot" also works). The ASR spells it loosely ("Hey, Autobot.",
# "hey auto bot", "Otto bot", "Autobar", "Auto board", "Autobots"), and the low-gain mic
# often clips the "hey". "autobot" is distinctive, so we match:
#   * a greeting-like word ("hey", "hi", "a", ...) followed by an autobot-like
#     span of 1-2 words, within the first few words, or
#   * an autobot-like span as the FIRST word(s) of the sentence (no "hey").
# Everything after the match is the command.
_GREETINGS = {"hey", "hay", "hei", "heh", "hi", "hiya", "a", "eh", "ey", "ay", "okay", "ok", "oh"}


def _core_words():
    """Distinctive part of each wake phrase, e.g. 'hey autobot' -> 'autobot'."""
    cores = []
    for p in WAKE_PHRASES or ["hey autobot"]:
        w = p.split()
        cores.append("".join(w[1:] if len(w) > 1 and w[0] in _GREETINGS else w))
    return cores


def _norm_words(text):
    t = text.lower().replace("-", " ")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return [w for w in t.split() if w]


# Sound shape of "autobot" as this mic/ASR renders it: a/o, optional u, t,
# up to two vowels, b, then at most 3 letters — "atobar", "ataba", "atoba",
# "otobot", "autobar". "about" doesn't fit (its b comes before the t).
_AUTOBOT_SHAPE = re.compile(r"^[ao]u?t{1,2}[aeiou]{0,2}b[a-z]{0,3}$")


def _core_span(words, i, threshold=0.7, shape=True):
    """Length (1 or 2) of an autobot-like span starting at words[i], else 0."""
    if shape and i < len(words) and _AUTOBOT_SHAPE.match(words[i]):
        return 1
    for n in (1, 2):
        if i + n > len(words):
            break
        joined = "".join(words[i:i + n])
        if len(joined) < 5 or joined[0] not in "ao":   # auto…/otto… only
            continue
        for core in _core_words():
            if difflib.SequenceMatcher(None, joined, core).ratio() >= threshold or \
                    joined.rstrip("s") == core:
                return n
    return 0


def split_wake(text):
    """Return (matched, command_text) for a transcript."""
    words = _norm_words(text)
    if not words:
        return False, ""
    # "Autobot, pick up …" — the distinctive word leads the sentence.
    n = _core_span(words, 0)
    if n:
        return True, " ".join(words[n:]).strip()
    # "Hey autobot, …" — greeting then the core within the first few words.
    for i in range(min(len(words) - 1, 3)):
        if words[i] in _GREETINGS:
            n = _core_span(words, i + 1)
            if n:
                return True, " ".join(words[i + 1 + n:]).strip()
    # Strong match ANYWHERE (wake word buried mid-segment in a noisy room, e.g.
    # "...not a Auto Autobo, pick it up"). Use the LAST strong occurrence; the
    # command is what follows it. Weak look-alikes ("Otto bot") stay start-only.
    for i in range(len(words) - 1, 0, -1):
        n = _core_span(words, i, threshold=0.85, shape=False)
        if n:
            return True, " ".join(words[i + n:]).strip()
    # Fused "heyautobot" / "hiautobot" (only greeting-prefixed tokens, so a later
    # mention like "I like the autobot" never triggers).
    for i in range(min(len(words), 3)):
        w = words[i]
        if w.startswith(("hey", "hi", "hay")) and any(
                difflib.SequenceMatcher(None, w, "hey" + core).ratio() >= 0.8
                for core in _core_words()):
            return True, " ".join(words[i + 1:]).strip()
    return False, ""


# ---------------------------------------------------------------------------
# Speech recognition (SenseVoiceSmall via FunASR)
# ---------------------------------------------------------------------------
class Recognizer:
    def __init__(self):
        from funasr import AutoModel
        dev = ASR_DEVICE
        try:
            import torch
            if dev.startswith("cuda") and not torch.cuda.is_available():
                dev = "cpu"
        except Exception:  # noqa: BLE001
            dev = "cpu"
        t0 = time.time()
        self.model = AutoModel(model=ASR_MODEL_DIR, trust_remote_code=False,
                               disable_update=True, device=dev)
        log(f"ASR: SenseVoiceSmall loaded on {dev} in {time.time() - t0:.1f}s")

    def transcribe(self, pcm16):
        audio = pcm16.astype(np.float32) / 32768.0
        res = self.model.generate(input=audio, cache={}, language="en", use_itn=True,
                                  disable_pbar=True)
        if not res:
            return ""
        # SenseVoice prefixes tags like <|en|><|NEUTRAL|><|Speech|><|withitn|>
        return re.sub(r"<\|[^|]*\|>", "", res[0].get("text", "")).strip()


# ---------------------------------------------------------------------------
# Microphone (PulseAudio owns the USB card; record through it)
# ---------------------------------------------------------------------------
def _pulse_env():
    env = dict(os.environ)
    runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = runtime_dir
    sock = os.path.join(runtime_dir, "pulse", "native")
    if os.path.exists(sock):
        env["PULSE_SERVER"] = f"unix:{sock}"
    return env


def _find_source(env):
    if os.environ.get("MIC_SOURCE"):
        return os.environ["MIC_SOURCE"]
    try:
        out = subprocess.run(["pactl", "list", "short", "sources"], env=env,  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - fixed command, no shell
                             capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            name = line.split("\t")[1] if "\t" in line else ""
            if "C-Media" in name and ".monitor" not in name:
                return name
    except Exception:  # noqa: BLE001
        pass
    return None


def open_mic():
    """Start a 16 kHz mono s16le capture process; returns (proc, description)."""
    env = _pulse_env()
    src = _find_source(env) if shutil.which("parec") else None
    if src:
        proc = subprocess.Popen(["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1",  # nosec B603 - fixed argv; src is a PulseAudio source name from pactl
                                 "--latency-msec=30", "-d", src],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        return proc, f"pulse:{src}"
    proc = subprocess.Popen(["arecord", "-q", "-D", "plughw:CARD=Device", "-f", "S16_LE",  # nosec B603 - fixed argv
                             "-r", str(RATE), "-c", "1", "-t", "raw"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    return proc, "alsa:plughw:CARD=Device"


def robot_is_speaking():
    """True while the robot's own TTS is playing (don't transcribe ourselves)."""
    try:
        return subprocess.run(["pgrep", "-x", "espeak-ng"], capture_output=True).returncode == 0  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - fixed command, no shell
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------
class Publisher:
    def __init__(self, cfg):
        self.thing = cfg["thing_name"]
        try:
            self.client = mqtt.Client(client_id=self.thing + "-voice", protocol=mqtt.MQTTv311,
                                      callback_api_version=mqtt.CallbackAPIVersion.VERSION1)
        except (TypeError, AttributeError):
            self.client = mqtt.Client(client_id=self.thing + "-voice", protocol=mqtt.MQTTv311)
        self.client.tls_set(ca_certs=cfg["ca_path"], certfile=cfg["cert_path"],
                            keyfile=cfg["key_path"], tls_version=ssl.PROTOCOL_TLSv1_2)
        self.client.on_connect = lambda c, u, f, rc: log(
            "MQTT: connected" if rc == 0 else f"MQTT: connect failed rc={rc}")
        log(f"MQTT: connecting to {cfg['iot_data_endpoint']}:{MQTT_PORT}")
        self.client.connect_async(cfg["iot_data_endpoint"], MQTT_PORT, keepalive=60)
        self.client.loop_start()

    def say(self, text):
        self.client.publish(SPEAK_TOPIC, json.dumps({"text": text, "kind": "agent"}), qos=1)

    def command(self, text, heard):
        payload = {"text": text[:MAX_COMMAND_CHARS], "heard": heard[:MAX_COMMAND_CHARS],
                   "source": "voice", "id": uuid.uuid4().hex, "ts": int(time.time()),
                   "thing": self.thing}
        self.client.publish(VOICE_TOPIC, json.dumps(payload), qos=1)
        return payload["id"]


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main():
    cfg = load_backend_config()
    pub = None if DRY_RUN else Publisher(cfg)
    asr = Recognizer()
    vad = webrtcvad.Vad(VAD_MODE)
    log(f"Voice: wake phrases={WAKE_PHRASES} gain={MIC_GAIN} vad={VAD_MODE} dry_run={DRY_RUN}")

    awaiting_until = 0.0  # after a bare "autobot", the next utterance is the command

    # Track TTS in a side thread so the audio loop never blocks on pgrep.
    speaking = {"on": False, "until": 0.0}

    def _watch_tts():
        while True:
            if robot_is_speaking():
                speaking["on"] = True
                speaking["until"] = time.time() + SPEAKING_TAIL_S
            elif time.time() > speaking["until"]:
                speaking["on"] = False
            time.sleep(0.15)

    threading.Thread(target=_watch_tts, daemon=True).start()

    def handle(pcm, started_at):
        nonlocal awaiting_until
        t0 = time.time()
        # Normalise quiet speech (the board's mic is low-gain) before ASR.
        peak = float(np.max(np.abs(pcm))) or 1.0
        norm = np.clip(pcm.astype(np.float32) * min(20.0, 26000.0 / peak), -32767, 32767)
        text = asr.transcribe(norm.astype(np.int16))
        dt = time.time() - t0
        if not text:
            return
        matched, cmd = split_wake(text)
        rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))) or 1.0
        level = f"rms {20 * np.log10(rms / 32768):.0f}dB peak {20 * np.log10(peak / 32768):.0f}dB"
        # Never log what the microphone heard unless VOICE_LOG_TRANSCRIPTS=1 (it can
        # include private speech that is not a command).
        heard = f"'{text}'" if LOG_TRANSCRIPTS else f"{len(text)} chars"
        log(f"ASR ({len(pcm) / RATE:.1f}s audio, {level}, {dt:.2f}s): {heard} wake={matched}")
        if not matched:
            if started_at < awaiting_until:
                cmd, matched = text, True
                awaiting_until = 0.0
            else:
                return
        if not cmd:
            awaiting_until = time.time() + WAKE_FOLLOWUP_S
            log("Voice: wake phrase only — waiting for the command")
            if pub:
                pub.say("Yes?")
            return
        if DRY_RUN:
            log(f"Voice: [dry-run] would send command ({len(cmd)} chars)")
            return
        cid = pub.command(cmd, text)
        log(f"Voice: sent command ({len(cmd)} chars) id={cid}")
        pub.say("Okay.")

    while True:
        proc, desc = open_mic()
        log(f"Mic: capturing from {desc}")
        ring = []          # pre-roll frames
        voiced_hist = []   # last 10 VAD decisions
        utter = []
        silence = 0
        in_speech = False
        utter_start = 0.0
        try:
            while True:
                buf = proc.stdout.read(FRAME_BYTES)
                if not buf or len(buf) < FRAME_BYTES:
                    raise EOFError("mic stream ended")
                frame = np.frombuffer(buf, dtype=np.int16)
                if speaking["on"]:
                    ring, voiced_hist, utter, silence, in_speech = [], [], [], 0, False
                    continue
                boosted = np.clip(frame.astype(np.int32) * MIC_GAIN, -32767, 32767).astype(np.int16)
                is_voiced = vad.is_speech(boosted.tobytes(), RATE)
                if not in_speech:
                    ring.append(boosted)
                    ring = ring[-PREROLL_FRAMES:]
                    voiced_hist = (voiced_hist + [is_voiced])[-10:]
                    if sum(voiced_hist) >= START_VOICED:
                        in_speech, utter, silence = True, list(ring), 0
                        utter_start = time.time() - len(ring) * FRAME_MS / 1000.0
                    continue
                utter.append(boosted)
                silence = 0 if is_voiced else silence + 1
                if silence >= END_SILENCE_FRAMES or len(utter) >= MAX_UTTER_FRAMES:
                    if len(utter) - silence >= MIN_UTTER_FRAMES:
                        try:
                            handle(np.concatenate(utter), utter_start)
                        except Exception as e:  # noqa: BLE001
                            log(f"Voice: handling failed: {e}")
                    in_speech, ring, voiced_hist, utter, silence = False, [], [], [], 0
        except Exception as e:  # noqa: BLE001
            log(f"Mic: {e}; reopening in 3s (is the USB sound board connected?)")
        finally:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(3)


if __name__ == "__main__":
    main()
