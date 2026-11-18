#!/usr/bin/env python3
"""squid-tts — local multilingual TTS server (Pocket TTS / Kyutai).

One process, both languages resident in RAM:
  • english  model (default ~85M)
  • french   model (default ~85M)

Switching language is a request parameter — zero switch latency.
Voices are reference .wav samples (voice cloning), not separate models:
  • female default: anna
  • male   default: bill_boerst

HTTP API (localhost only):
  GET /health              → {"ok":true,"languages":{"english":"ready","french":"ready"}}
  GET /voices              → {"female":"anna","male":"bill_boerst","available":[...]}
  POST /tts                → audio/wav
      body: {"text":"...","language":"english|french","voice":"anna|bill_boerst|<path.wav>"}
  GET  /tts?text=..&language=..&voice=..  → same, for quick shell use

Design notes:
  • Models load ONCE at boot and stay resident (no per-request reload).
  • Weights are cached by HuggingFace under ~/.cache/huggingface — downloaded
    exactly once, ever.
  • Binds 127.0.0.1 only. No auth (loopback), no internet exposure.
"""
import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Voice catalog: name -> wav file kept next to this script (voices/ dir).
# These are reference samples for voice cloning; the SAME sample can drive
# either language model.
FEMALE_DEFAULT = "anna"
MALE_DEFAULT = "bill_boerst"
LANGUAGES = ("english", "french")

VOICE_DIR = Path(__file__).resolve().parent / "voices"


class TTSBackend:
    """Loads both language models once; serializes generation (2 cores)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.status = {lang: "loading" for lang in LANGUAGES}
        self.models = {}
        self.voices = []

    def load(self):
        from pocket_tts import Tts  # imported lazily: heavy deps

        for lang in LANGUAGES:
            try:
                t0 = time.time()
                self.models[lang] = Tts.from_pretrained(lang)
                self.status[lang] = f"ready ({time.time()-t0:.1f}s load)"
                print(f"squid-tts: {lang} model ready", flush=True)
            except Exception as e:  # keep serving the other language
                self.status[lang] = f"error: {e}"
                print(f"squid-tts: {lang} model FAILED: {e}", flush=True)
        self.voices = sorted(p.stem for p in VOICE_DIR.glob("*.wav"))
        print(f"squid-tts: voices available: {self.voices or '(none — pass a wav path)'}",
              flush=True)

    def resolve_voice(self, name: str | None) -> str | None:
        if not name:
            return None  # model's built-in default voice
        if (VOICE_DIR / f"{name}.wav").exists():
            return str(VOICE_DIR / f"{name}.wav")
        if os.path.exists(name):
            return name
        raise ValueError(f"unknown voice {name!r} (have: {self.voices})")

    def synthesize(self, text: str, language: str, voice: str | None) -> bytes:
        if language not in self.models:
            raise ValueError(f"language {language!r} not loaded ({self.status.get(language)})")
        if self.status.get(language, "").startswith("error"):
            raise RuntimeError(f"{language} model unavailable: {self.status[language]}")
        voice_path = self.resolve_voice(voice)
        with self._lock:  # one generation at a time — CPU, 2 cores
            audio, _sr = self.models[language].generate(text, voice=voice_path)
        # audio: numpy int16 mono waveform
        return audio.tobytes()


backend = TTSBackend()


def wav_header(n_frames: int, sr: int = 16000, channels: int = 1, bits: int = 16) -> bytes:
    import struct
    data_size = n_frames * channels * (bits // 8)
    return b"RIFF" + struct.pack("<I", 36 + data_size) + b"WAVEfmt " \
        + struct.pack("<IHHIIHH", 16, 1, channels, sr, sr * channels * bits // 8,
                      channels * bits // 8, bits) + b"data" + struct.pack("<I", data_size)


class Handler(BaseHTTPRequestHandler):
    server_version = "squid-tts/1.0"

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            self._json(200, {"ok": True, "languages": backend.status,
                             "default_voices": {"female": FEMALE_DEFAULT, "male": MALE_DEFAULT}})
        elif u.path == "/voices":
            self._json(200, {"female": FEMALE_DEFAULT, "male": MALE_DEFAULT,
                             "available": backend.voices})
        elif u.path == "/tts":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            self._tts(q.get("text", ""), q.get("language", "english"), q.get("voice"))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if urlparse(self.path).path != "/tts":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            self._tts(body.get("text", ""), body.get("language", "english"), body.get("voice"))
        except (ValueError, json.JSONDecodeError) as e:
            self._json(400, {"error": str(e)})

    def _tts(self, text: str, language: str, voice: str | None):
        if not text.strip():
            self._json(400, {"error": "empty text"})
            return
        try:
            pcm = backend.synthesize(text, language, voice)
        except (ValueError, RuntimeError) as e:
            self._json(400 if isinstance(e, ValueError) else 503, {"error": str(e)})
            return
        import numpy as np
        wav = wav_header(len(np.frombuffer(pcm, dtype="int16"))) + pcm
        self._send(200, wav, "audio/wav")

    def log_message(self, fmt, *args):  # quiet access log → journal
        print(f"squid-tts: {self.address_string()} {fmt % args}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8811)
    args = ap.parse_args()

    print(f"squid-tts: loading models {list(LANGUAGES)} (first run downloads weights)...",
          flush=True)
    backend.load()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"squid-tts: serving on http://{args.host}:{args.port} "
          f"(EN+FR resident, voices: {backend.voices})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
