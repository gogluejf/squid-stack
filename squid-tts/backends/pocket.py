"""Pocket TTS backend (kyutai-labs).

One model per language, loaded at startup. Streaming generation via
generate_audio_stream. Sample rate: 24000 Hz.
"""
import os
import threading
import time
from pathlib import Path

LANGUAGES = ("english", "french")
VOICE_DIR = Path(__file__).resolve().parent.parent / "voices"


class PocketBackend:
    """Loads both models once; caches voice states; serializes generation."""

    def __init__(self, default_language: str, default_voices: dict):
        self._lock = threading.Lock()
        self.status = {lang: "loading" for lang in LANGUAGES}
        self.models = {}
        self.voices = []
        self.default_language = default_language
        self.default_voices = default_voices
        self._voice_states: dict[tuple, object] = {}

    def load(self):
        from pocket_tts.models.tts_model import TTSModel  # lazy: heavy deps

        for lang in LANGUAGES:
            try:
                t0 = time.time()
                self.models[lang] = TTSModel.load_model(language=lang)
                self.status[lang] = f"ready ({time.time()-t0:.1f}s load)"
                print(f"squid-tts [pocket]: {lang} model ready", flush=True)
            except Exception as e:
                self.status[lang] = f"error: {e}"
                print(f"squid-tts [pocket]: {lang} model FAILED: {e}", flush=True)
        self.voices = self._catalog_names()
        print(f"squid-tts [pocket]: voices: {self.voices or '(catalog unavailable)'}",
              flush=True)

    @staticmethod
    def _catalog_names() -> list[str]:
        try:
            from pocket_tts.utils.utils import _ORIGINS_OF_PREDEFINED_VOICES
            return sorted(_ORIGINS_OF_PREDEFINED_VOICES)
        except Exception:
            return []

    def resolve_voice(self, name: str | None, lang: str) -> str | None:
        if not name:
            return self.default_voices.get(lang)
        if name in self.voices:
            return name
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
        with self._lock:
            for chunk in self.models[language].generate_audio_stream(
                    state, text, copy_state=True):
                pcm = (chunk.clamp(-1, 1) * 32767).short().cpu().numpy()
                yield pcm.tobytes(), sr

    def sample_rate(self, language: str) -> int:
        if language in self.models:
            return int(self.models[language].sample_rate)
        return 24000
