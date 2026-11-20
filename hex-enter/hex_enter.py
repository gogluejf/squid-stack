#!/usr/bin/env python3
"""hex-enter: fire a real Enter key when Hex completes a dictation.

Watches Hex's history.json (~/.local/share/hex/history.json) and reacts to
every NEW entry (tracked by its id — no log parsing, gives us the text).

Enabled (file ~/.config/hex-enter/enabled):
  file exists → active (presses Enter after each dictation)
  file absent → inactive (daemon idles)

Every reaction is appended to ~/.local/state/hex-enter/captures.log.

Back-compat: if old ~/.config/squid-tray/mode exists with "enter", migrates
on first run.
"""
import json
import os
import subprocess
import time
from datetime import datetime

HOME = os.path.expanduser("~")
HISTORY = os.path.join(HOME, ".local/share/hex/history.json")
STATE_DIR = os.path.join(HOME, ".config", "hex-enter")
RUN_DIR = os.path.join(HOME, ".local", "state", "hex-enter")
ENABLED_FILE = os.path.join(STATE_DIR, "enabled")
DELAY_FILE = os.path.join(STATE_DIR, "delay_ms")
CAPTURES = os.path.join(RUN_DIR, "captures.log")
DEFAULT_DELAY_MS = 200

# Legacy paths (one-time migration)
LEGACY_STATE_DIR = os.path.join(HOME, ".config", "squid-tray")
LEGACY_MODE_FILE = os.path.join(LEGACY_STATE_DIR, "mode")
LEGACY_RUN_DIR = os.path.join(HOME, ".local", "state", "squid-tray")


def _migrate() -> None:
    """One-time: move config from old squid-tray paths if new ones don't exist."""
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(RUN_DIR, exist_ok=True)
    # Migrate enabled state
    if not os.path.exists(ENABLED_FILE):
        # Check legacy mode file
        try:
            mode = open(LEGACY_MODE_FILE).read().strip().lower()
            if mode == "enter":
                open(ENABLED_FILE, "a").close()
        except OSError:
            pass
        # Check legacy enabled file
        if not os.path.exists(ENABLED_FILE) and os.path.exists(os.path.join(LEGACY_STATE_DIR, "enabled")):
            open(ENABLED_FILE, "a").close()
    # Migrate delay
    if not os.path.exists(DELAY_FILE) and os.path.exists(os.path.join(LEGACY_STATE_DIR, "delay_ms")):
        import shutil
        shutil.copy2(os.path.join(LEGACY_STATE_DIR, "delay_ms"), DELAY_FILE)
    # Migrate last_id
    legacy_last = os.path.join(LEGACY_RUN_DIR, "last_id")
    new_last = os.path.join(RUN_DIR, "last_id")
    if not os.path.exists(new_last) and os.path.exists(legacy_last):
        import shutil
        shutil.copy2(legacy_last, new_last)


def is_enabled() -> bool:
    return os.path.exists(ENABLED_FILE)


def set_enabled(on: bool) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    if on:
        open(ENABLED_FILE, "a").close()
    else:
        try:
            os.remove(ENABLED_FILE)
        except FileNotFoundError:
            pass


def delay_s() -> float:
    try:
        with open(DELAY_FILE) as f:
            return max(0, int(f.read().strip())) / 1000.0
    except (OSError, ValueError):
        return DEFAULT_DELAY_MS / 1000.0


def press_enter() -> bool:
    try:
        r = subprocess.run(["xdotool", "key", "Return"], capture_output=True)
        if r.returncode != 0:
            print(f"hex-enter: Enter failed rc={r.returncode}: {r.stderr.decode(errors='replace').strip()}", flush=True)
            return False
        return True
    except FileNotFoundError:
        print("hex-enter: xdotool not installed — cannot fire Enter", flush=True)
        return False


def log_capture(app: str, text: str, ok: bool) -> None:
    os.makedirs(RUN_DIR, exist_ok=True)
    ts = datetime.now().isoformat(timespec="seconds")
    with open(CAPTURES, "a") as f:
        f.write(f"{ts} | {'ok' if ok else 'FAIL'} | {app} | {text}\n")


def read_new_entries():
    """Return (new_entries, last_id) since last call, tracked by id."""
    state_file = os.path.join(RUN_DIR, "last_id")
    try:
        last_id = int(open(state_file).read().strip())
    except (OSError, ValueError):
        last_id = 0
    try:
        with open(HISTORY) as f:
            data = json.load(f)
        entries = data.get("entries", [])
    except (OSError, ValueError):
        return [], last_id
    fresh = [e for e in entries if isinstance(e, dict) and e.get("id", 0) > last_id]
    if fresh:
        new_last = max(e["id"] for e in fresh)
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(state_file, "w") as f:
            f.write(str(new_last))
        last_id = new_last
    return sorted(fresh, key=lambda e: e["id"]), last_id


def main() -> None:
    _migrate()
    # First run: remember current ids without reacting to old history
    primed = os.path.exists(os.path.join(RUN_DIR, "last_id"))
    if not primed:
        _, last = read_new_entries()
        print(f"hex-enter primed at history id={last} (enabled={is_enabled()})", flush=True)

    print(f"hex-enter watching {HISTORY} (enabled={is_enabled()})", flush=True)
    while True:
        if not is_enabled():
            time.sleep(0.5)
            continue
        fresh, _ = read_new_entries()
        for e in fresh:
            text = e.get("final_text") or e.get("raw_text") or ""
            app = e.get("application", "?")
            time.sleep(delay_s())
            ok = press_enter()
            log_capture(app, text, ok)
            print(f"hex-enter: {text[:60]!r} -> {'fired' if ok else 'FAILED'}", flush=True)
        time.sleep(0.1)


if __name__ == "__main__":
    main()
