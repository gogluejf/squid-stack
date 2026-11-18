#!/usr/bin/env python3
"""squid-tts — local multilingual TTS server (Pocket TTS / Kyutai).

One process, both languages resident in RAM:
  • english  model (~85M)   • french model (~85M)

Language: pass "auto" (or omit) and the server detects FR/EN from the text
with a deterministic scorer (function words + accents + elision + morphology).
Ambiguous text falls back to --default-language.

Voices: bare catalog NAMES ("anna", "estelle", …) — NEVER resolved hf://
paths (path-form voice states silently degrade; see examples/). Per-language
defaults are configurable; a voice can drive either language.

HTTP API (127.0.0.1 only):
  GET  /health            → readiness per language
  GET  /voices            → defaults + available catalog names
  POST /tts               → audio/wav, complete file with a CORRECT header
       body: {"text":"...","language":"auto|english|french","voice":"anna"}
  GET  /tts?text=..&language=auto&voice=..   → same, shell-friendly
  POST /tts/raw           → TRUE STREAMING: raw PCM (no WAV header), chunked,
                            forwarded as generated — first audio ~0.3 s after
                            the request. Sample rate in X-Tts-Sample-Rate.
                            Pipe to: aplay -r <sr> -f S16_LE -c 1
  POST /detect            → {"language":"fr|en|null","scores":{...}}

/tts generates the whole utterance first (~1.9x real-time on this machine),
then sends one valid WAV file — header sizes are always correct, so
`curl -o file.wav`, aplay, and any player just work. Use /tts/raw when you
want audio to start while generation is still running.
"""
import argparse
import json
import os
import re
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

LANGUAGES = ("english", "french")
VOICE_DIR = Path(__file__).resolve().parent / "voices"

# Per-language default voices (catalog names). French defaults to a native
# French voice so auto-detected French never gets an English accent.
DEFAULT_VOICES = {"english": "jane", "french": "jane"}

# ─────────────────────────── language detection ────────────────────────────
# Deterministic scorer for exactly two languages. Same text → same answer.
# Signals: function-word lists (backbone), accents & apostrophe-elision
# (decisively French), -ing/-ed morphology (decisively English).
FR_WORDS = {
    "le", "la", "les", "de", "des", "du", "et", "je", "tu", "il", "elle",
    "on", "nous", "vous", "ils", "elles", "est", "sont", "dans", "pour",
    "avec", "mais", "aussi", "très", "bien", "peu", "encore", "alors",
    "donc", "que", "qui", "quoi", "quand", "où", "ou", "ne", "pas", "plus",
    "mon", "ma", "mes", "ton", "ta", "tes", "son", "sa", "ses", "ce", "cette",
    "ces", "un", "une", "au", "aux", "se", "même", "tout", "toute",
    "trouvé", "fait", "comme", "chez", "vers", "sur", "sous", "entre",
    # high-frequency verbs/nouns (disjoint from EN list on purpose)
    "faire", "faites", "fasse", "lance", "lancer", "prendre", "prends",
    "mettre", "mettez", "ouvrir", "ouvre", "fermer", "regarde", "regarder",
    "parler", "parle", "dire", "dis", "vouloir", "voudrais", "peux",
    "peut", "dois", "devrait", "merci", "bonjour", "s'il", "d'accord",
    "beaucoup", "peu", "chat", "chats", "serveur", "jour", "journée",
    "vraiment", "maintenant", "ensuite", "ensuites", "chaque", "tous",
    "toutes", "autre", "autres", "nouveau", "nouvelle", "petit", "petite",
    "grand", "grande", "premier", "dernier", "nouveaux",
}
EN_WORDS = {
    "the", "a", "an", "and", "or", "but", "i", "you", "he", "she", "it",
    "we", "they", "is", "are", "was", "were", "be", "been", "in", "on",
    "at", "for", "with", "that", "this", "what", "when", "how", "why",
    "do", "does", "did", "can", "will", "would", "could", "should", "my",
    "your", "his", "her", "its", "our", "their", "me", "him", "them",
    "am", "have", "has", "had", "not", "no", "yes", "so", "if", "then",
    "there", "here", "just", "now", "like", "get", "got", "make", "made",
    # high-frequency verbs (disjoint from FR list on purpose)
    "open", "close", "start", "stop", "run", "check", "look", "see",
    "want", "need", "know", "think", "tell", "ask", "give", "take",
    "come", "go", "going", "work", "working", "works", "worked",
    "please", "thanks", "hello", "okay", "ok", "really", "very",
    "much", "many", "first", "last", "new", "old", "big", "small",
    "good", "bad", "great", "next", "previous", "another", "some",
    "any", "all", "each", "every", "more", "most", "less",
}
ACCENTS = set("éèêëàâäçùûüîïôö")


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-zà-öø-ÿ']+", text.lower())


def detect_language(text: str) -> tuple[str | None, dict]:
    """Return ('fr'|'en'|None, scores). None = undecidable."""
    words = _tokenize(text)
    if len(words) < 2:
        return None, {"fr": 0, "en": 0}
    fr = en = 0
    for w in words:
        if w in FR_WORDS:
            fr += 1
        if w in EN_WORDS:
            en += 1
        if any(c in ACCENTS for c in w):
            fr += 2                      # é à ç … rare in English
        if "'" in w[1:]:
            fr += 2                      # j'ai, l'homme — not English
        if len(w) >= 4 and (w.endswith("ing") or w.endswith("ed")):
            en += 2
    scores = {"fr": fr, "en": en}
    if fr - en >= 2:
        return "fr", scores
    if en - fr >= 2:
        return "en", scores
    return None, scores


def resolve_requested_lang(requested: str | None, text: str,
                           fallback: str) -> tuple[str, str | None, dict]:
    """Map the API's language field to a concrete model language.

    Returns (model_lang, detected_or_None, scores). model_lang is always
    'english' or 'french'.
    """
    requested = (requested or "auto").lower()
    if requested in ("en", "english"):
        return "english", None, {}
    if requested in ("fr", "french"):
        return "french", None, {}
    if requested != "auto":
        raise ValueError(f"unknown language {requested!r} (auto|english|french)")
    detected, scores = detect_language(text)
    lang = {"fr": "french", "en": "english"}.get(detected, fallback)
    return lang, detected, scores

# ─────────────────────────────── TTS backend ───────────────────────────────


class TTSBackend:
    """Loads both models once; caches voice states; serializes generation."""

    def __init__(self, default_language: str):
        self._lock = threading.Lock()
        self.status = {lang: "loading" for lang in LANGUAGES}
        self.models = {}
        self.voices = []
        self.default_language = default_language
        self._voice_states: dict[tuple, object] = {}  # (lang, voice) -> state

    def load(self):
        from pocket_tts.models.tts_model import TTSModel  # lazy: heavy deps

        for lang in LANGUAGES:
            try:
                t0 = time.time()
                self.models[lang] = TTSModel.load_model(language=lang)
                self.status[lang] = f"ready ({time.time()-t0:.1f}s load)"
                print(f"squid-tts: {lang} model ready", flush=True)
            except Exception as e:  # keep serving the other language
                self.status[lang] = f"error: {e}"
                print(f"squid-tts: {lang} model FAILED: {e}", flush=True)
        self.voices = self._catalog_names()
        print(f"squid-tts: voices: {self.voices or '(catalog unavailable)'}",
              flush=True)

    @staticmethod
    def _catalog_names() -> list[str]:
        try:
            from pocket_tts.utils.utils import _ORIGINS_OF_PREDEFINED_VOICES
            return sorted(_ORIGINS_OF_PREDEFINED_VOICES)
        except Exception:
            return []

    def resolve_voice(self, name: str | None, lang: str) -> str | None:
        """Voice NAME for get_state_for_audio_prompt — never a resolved path.

        CRITICAL (learned the hard way): passing a pre-resolved
        hf://…embeddings/<name>.safetensors string yields a degraded voice
        state that EOS-outs after one phrase. The library's internal
        name-resolution is the correct path. Local .wav files (custom
        cloning) are passed as paths — that form is what cloning expects.
        """
        if not name:
            return DEFAULT_VOICES.get(lang)     # per-language default
        if name in self.voices:
            return name                          # catalog name, verbatim
        if (VOICE_DIR / f"{name}.wav").exists():
            return str(VOICE_DIR / f"{name}.wav")
        if os.path.exists(name):
            return name
        raise ValueError(f"unknown voice {name!r} (have: {self.voices})")

    def _voice_state(self, lang: str, voice: str | None):
        key = (lang, voice or "<default>")
        with self._lock:
            st = self._voice_states.get(key)
            if st is None:
                st = self.models[lang].get_state_for_audio_prompt(voice)
                self._voice_states[key] = st
            return st

    def stream(self, text: str, language: str, voice: str | None):
        """Yield (pcm_bytes, sample_rate) chunks as they are generated."""
        if language not in self.models:
            raise ValueError(f"language {language!r} not loaded "
                             f"({self.status.get(language)})")
        if self.status.get(language, "").startswith("error"):
            raise RuntimeError(f"{language} model unavailable: "
                               f"{self.status[language]}")
        voice_name = self.resolve_voice(voice, language)
        state = self._voice_state(language, voice_name)
        sr = int(self.models[language].sample_rate)
        with self._lock:  # one generation at a time — CPU, 2 cores
            for chunk in self.models[language].generate_audio_stream(
                    state, text, copy_state=True):
                pcm = (chunk.clamp(-1, 1) * 32767).short().cpu().numpy()
                yield pcm.tobytes(), sr


backend: TTSBackend  # set in main()

# ─────────────────────────────── HTTP layer ────────────────────────────────


def wav_header(data_size: int, sr: int) -> bytes:
    """Complete 44-byte WAV header for a mono 16-bit PCM body of data_size bytes."""
    return (b"RIFF" + struct.pack("<I", 36 + data_size) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16)
            + b"data" + struct.pack("<I", data_size))


class Handler(BaseHTTPRequestHandler):
    server_version = "squid-tts/1.0"

    def _json(self, code: int, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            self._json(200, {"ok": True, "languages": backend.status,
                             "default_voices": DEFAULT_VOICES,
                             "default_language": backend.default_language})
        elif u.path == "/voices":
            self._json(200, {"defaults": DEFAULT_VOICES,
                             "available": backend.voices})
        elif u.path == "/tts":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            self._tts(q.get("text", ""), q.get("language", "auto"),
                      q.get("voice"))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path).path
        if p == "/detect":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                lang, scores = detect_language(body.get("text", ""))
                self._json(200, {"language": lang, "scores": scores})
            except (ValueError, json.JSONDecodeError) as e:
                self._json(400, {"error": str(e)})
            return
        if p not in ("/tts", "/tts/raw"):
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if p == "/tts/raw":
                self._tts_raw(body.get("text", ""), body.get("language", "auto"),
                              body.get("voice"))
            else:
                self._tts(body.get("text", ""), body.get("language", "auto"),
                          body.get("voice"))
        except (ValueError, json.JSONDecodeError) as e:
            self._json(400, {"error": str(e)})

    def _tts_raw(self, text: str, language: str, voice: str | None):
        """True streaming: RAW PCM (no WAV header), chunked, as generated.

        First audio reaches the client ~0.3 s after the request. Clients pipe
        it straight to a raw-PCM player (aplay -r <sr> -f S16_LE -c 1). The
        sample rate is advertised in X-Tts-Sample-Rate.
        """
        if not text.strip():
            self._json(400, {"error": "empty text"})
            return
        try:
            lang, detected, scores = resolve_requested_lang(
                language, text, backend.default_language)
        except ValueError as e:
            self._json(400, {"error": str(e)})
            return
        try:
            sr = int(backend.models[lang].sample_rate) if lang in backend.models else 24000
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Tts-Language", lang)
            self.send_header("X-Tts-Sample-Rate", str(sr))
            if detected:
                self.send_header("X-Tts-Detected", detected)
            self.end_headers()
            total = 0
            for pcm, rate in backend.stream(text, lang, voice):
                self._chunk(pcm)
                total += len(pcm)
            self._chunk(b"")  # terminate chunked response
            print(f"squid-tts: tts/raw lang={lang} detected={detected} "
                  f"scores={scores or '-'} bytes={total}", flush=True)
        except (ValueError, RuntimeError) as e:
            try:
                self._json(400 if isinstance(e, ValueError) else 503,
                           {"error": str(e)})
            except Exception:
                pass
        except BrokenPipeError:
            pass  # client stopped listening (interrupt) — normal

    def _tts(self, text: str, language: str, voice: str | None):
        if not text.strip():
            self._json(400, {"error": "empty text"})
            return
        try:
            lang, detected, scores = resolve_requested_lang(
                language, text, backend.default_language)
        except ValueError as e:
            self._json(400, {"error": str(e)})
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Tts-Language", lang)
            if detected:
                self.send_header("X-Tts-Detected", detected)
            self.end_headers()
            # STREAMING with a CORRECT header: generate into memory (fast —
            # ~1.9x real-time), then send one valid 44-byte WAV header plus the
            # full body as a single chunked payload. The header's data size is
            # real this time (last night's zero-size header made players read
            # zero frames and play silence). Clients see the complete file
            # within generation time + a few ms.
            pcm_parts = []
            sr = 24000
            total = 0
            for chunk, rate in backend.stream(text, lang, voice):
                sr = rate
                pcm_parts.append(chunk)
                total += len(chunk)
            self._chunk(wav_header(total, sr))
            for chunk in pcm_parts:
                self._chunk(chunk)
            self._chunk(b"")  # terminate chunked response
            print(f"squid-tts: tts lang={lang} detected={detected} "
                  f"scores={scores or '-'} bytes={total}", flush=True)
        except (ValueError, RuntimeError) as e:
            # headers may not be sent yet — reply JSON when possible
            try:
                self._json(400 if isinstance(e, ValueError) else 503,
                           {"error": str(e)})
            except Exception:
                pass
        except BrokenPipeError:
            pass  # client stopped listening (interrupt) — normal

    def _chunk(self, data: bytes):
        """Write one HTTP chunk (chunked transfer encoding)."""
        if data:
            self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
        else:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def log_message(self, fmt, *args):
        print(f"squid-tts: {self.address_string()} {fmt % args}", flush=True)


def main():
    global backend
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8811)
    ap.add_argument("--default-language", default="english",
                    choices=["english", "french"],
                    help="fallback when detection is undecidable")
    args = ap.parse_args()

    backend = TTSBackend(args.default_language)
    print(f"squid-tts: loading models {list(LANGUAGES)}...", flush=True)
    backend.load()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"squid-tts: serving on http://{args.host}:{args.port} "
          f"(auto-detect FR/EN, defaults: {DEFAULT_VOICES})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
