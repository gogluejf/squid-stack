"""Backend factory: reads config and returns the active TTS backend.

Config: ~/.config/squid-tts/settings.json
  {
    "provider": "supertonic" | "pocket",
    "default_voices": {"english": "lily", "french": "lily"},
    "default_language": "english"
  }

If the file is missing, defaults to supertonic (daniel/sarah).
"""
import json
import os
from pathlib import Path

CONFIG_DIR = Path(os.path.expanduser("~/.config/squid-tts"))
SETTINGS_FILE = CONFIG_DIR / "settings.json"

DEFAULTS = {
    "provider": "supertonic",
    "default_voices": {"english": "lily", "french": "lily"},
    "default_language": "english",
}


def load_settings() -> dict:
    """Load settings, merging over defaults. Creates file if missing."""
    settings = dict(DEFAULTS)
    if SETTINGS_FILE.exists():
        try:
            user = json.loads(SETTINGS_FILE.read_text())
            settings.update(user)
        except (json.JSONDecodeError, OSError):
            pass
    else:
        # First run: write the defaults so the user can edit them
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(DEFAULTS, indent=2) + "\n")
    return settings


def get_backend(default_language: str = None):
    """Instantiate and return the configured backend (loaded and ready)."""
    settings = load_settings()
    provider = settings.get("provider", "supertonic")
    default_lang = default_language or settings.get("default_language", "english")
    default_voices = settings.get("default_voices", DEFAULTS["default_voices"])

    if provider == "supertonic":
        from .supertonic import SupertonicBackend
        backend = SupertonicBackend(default_lang, default_voices)
    else:
        from .pocket import PocketBackend
        backend = PocketBackend(default_lang, default_voices)

    backend.load()
    return backend
