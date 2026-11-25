"""Supertonic 3 backend (supertone-inc).

Single multilingual ONNX model. Sample rate: 44100 Hz.
Voices: M1-M5, F1-F5 (built-in) + custom JSON styles.
First run downloads ~400 MB model to ~/.cache/supertonic3/.
"""
import os
import struct
import threading
from pathlib import Path

# Map our language names to Supertonic ISO codes
LANG_MAP = {
    "english": "en",
    "french": "fr",
}

# Friendly name → internal code mapping
VOICE_NAMES = {
    "alex": "M1",
    "james": "M2",
    "robert": "M3",
    "sam": "M4",
    "daniel": "M5",
    "sarah": "F1",
    "lily": "F2",
    "jessica": "F3",
    "olivia": "F4",
    "emily": "F5",
}
# Reverse: internal code → friendly name
VOICE_CODES = {v: k for k, v in VOICE_NAMES.items()}

SUPPORTED_LANGUAGES = tuple(LANG_MAP.keys())
SAMPLE_RATE = 44100


class SupertonicBackend:
    """Wraps the supertonic Python package behind our backend interface."""

    def __init__(self, default_language: str, default_voices: dict):
        self._lock = threading.Lock()
        self.status = {lang: "loading" for lang in SUPPORTED_LANGUAGES}
        self.tts = None
        self.voices = []
        self.default_language = default_language
        self.default_voices = default_voices
        self._voice_styles: dict[str, object] = {}

    def load(self):
        try:
            from supertonic import TTS
            self.tts = TTS(auto_download=True)
            # Expose friendly names (alex, lily, …) not codes (M1, F2)
            self.voices = sorted(VOICE_NAMES.keys())
            # Also check for custom voice styles in our voices dir
            voice_dir = Path(__file__).resolve().parent.parent / "voices"
            if voice_dir.exists():
                for f in voice_dir.glob("*.json"):
                    name = f.stem
                    if name not in self.voices:
                        self.voices.append(name)
            for lang in SUPPORTED_LANGUAGES:
                self.status[lang] = "ready"
            print(f"squid-tts [supertonic]: model ready, voices: {self.voices}",
                  flush=True)
        except Exception as e:
            for lang in SUPPORTED_LANGUAGES:
                self.status[lang] = f"error: {e}"
            print(f"squid-tts [supertonic]: FAILED: {e}", flush=True)

    def _get_style(self, voice: str | None, lang: str):
        """Get or cache a voice style object."""
        if not voice:
            voice = self.default_voices.get(lang, "M1")
        if voice in self._voice_styles:
            return self._voice_styles[voice]
        # Built-in voice
        style = self.tts.get_voice_style(voice_name=voice)
        self._voice_styles[voice] = style
        return style

    def resolve_voice(self, name: str | None, lang: str) -> str:
        """Accepts friendly names (lily) or codes (F2). Returns the code."""
        if not name:
            # Default might be a friendly name or a code
            default = self.default_voices.get(lang, "F2")
            return VOICE_NAMES.get(default, default)
        # Already a code?
        if name in VOICE_CODES:
            return name
        # Friendly name?
        if name.lower() in VOICE_NAMES:
            return VOICE_NAMES[name.lower()]
        raise ValueError(f"unknown voice {name!r} (have: {self.voices})")

    def stream(self, text: str, language: str, voice: str | None):
        """Yield (pcm_bytes, sample_rate) chunks as they are generated.

        Supertonic processes text in chunks internally (max_chunk_length).
        We replicate that loop here and yield each chunk's PCM immediately,
        giving true progressive streaming to the HTTP layer.
        """
        if self.tts is None:
            raise RuntimeError("supertonic model not loaded")
        if language not in LANG_MAP:
            raise ValueError(f"language {language!r} not supported")

        iso_lang = LANG_MAP[language]
        voice_name = self.resolve_voice(voice, language)
        style = self._get_style(voice_name, language)

        import numpy as np
        from supertonic.pipeline import chunk_text, DEFAULT_MAX_CHUNK_LENGTH

        # Split text into chunks the same way the library does
        max_chunk = DEFAULT_MAX_CHUNK_LENGTH  # 300 chars
        text_chunks = chunk_text(text, max_chunk)

        with self._lock:
            for text_chunk in text_chunks:
                wav, _dur = self.tts.model(
                    [text_chunk], style, 5, 1.0, iso_lang
                )
                pcm = (np.clip(wav[0], -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                yield pcm, SAMPLE_RATE

    def sample_rate(self, language: str) -> int:
        return SAMPLE_RATE
