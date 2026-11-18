#!/usr/bin/env python3
"""squid-tray: fire a real Enter key when Hex completes a dictation (ENTER mode).

Watches Hex's history.json (~/.local/share/hex/history.json) and reacts to
every NEW entry (tracked by its id — no log parsing, gives us the text).

Modes (file ~/.config/squid-tray/mode):
  off    → do nothing
  enter  → press Enter in the focused window after a short delay
  squid  → owned by squid-sponge (soaks Hex's paste, delivers to Squid-OS);
           this daemon ignores entries while in squid mode

Every reaction is appended to ~/.local/state/squid-tray/captures.log.

Back-compat: if mode file is missing but the old enabled file exists → "enter".
"""
import json
import os
import subprocess
import time
from datetime import datetime

HOME = os.path.expanduser("~")
HISTORY = os.path.join(HOME, ".local/share/hex/history.json")
STATE_DIR = os.path.join(HOME, ".config", "squid-tray")
RUN_DIR = os.path.join(HOME, ".local", "state", "squid-tray")
MODE_FILE = os.path.join(STATE_DIR, "mode")
ENABLED_LEGACY = os.path.join(STATE_DIR, "enabled")
DELAY_FILE = os.path.join(STATE_DIR, "delay_ms")
CAPTURES = os.path.join(RUN_DIR, "captures.log")
DEFAULT_DELAY_MS = 200


def get_mode() -> str:
    try:
        m = open(MODE_FILE).read().strip().lower()
        if m in ("off", "enter", "squid"):
            return m
    except OSError:
        pass
    return "enter" if os.path.exists(ENABLED_LEGACY) else "off"


def set_mode(m: str) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(MODE_FILE, "w") as f:
        f.write(m)
    # keep legacy file in sync so old tooling keeps working
    if m == "off":
        if os.path.exists(ENABLED_LEGACY):
            os.remove(ENABLED_LEGACY)
    else:
        open(ENABLED_LEGACY, "a").close()


def delay_s() -> float:
    try:
        with open(DELAY_FILE) as f:
            return max(0, int(f.read().strip())) / 1000.0
    except (OSError, ValueError):
        return DEFAULT_DELAY_MS / 1000.0


def _x() -> list:
    """Base xdotool command (display env is inherited from the user session)."""
    return ["xdotool"]


def press_enter() -> bool:
    try:
        r = subprocess.run(_x() + ["key", "Return"], capture_output=True)
        if r.returncode != 0:
            print(f"squid-tray: Enter failed rc={r.returncode}: {r.stderr.decode(errors='replace').strip()}", flush=True)
            return False
        return True
    except FileNotFoundError:
        print("squid-tray: xdotool not installed — cannot fire Enter", flush=True)
        return False


def log_capture(mode: str, app: str, text: str, ok: bool) -> None:
    os.makedirs(RUN_DIR, exist_ok=True)
    ts = datetime.now().isoformat(timespec="seconds")
    with open(CAPTURES, "a") as f:
        f.write(f"{ts} | {mode} | {'ok' if ok else 'FAIL'} | {app} | {text}\n")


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
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(RUN_DIR, exist_ok=True)
    # First run: remember current ids without reacting to old history
    primed = os.path.exists(os.path.join(RUN_DIR, "last_id"))
    if not primed:
        _, last = read_new_entries()
        print(f"squid-tray primed at history id={last} (mode={get_mode()})", flush=True)

    print(f"squid-tray watching {HISTORY} (mode={get_mode()})", flush=True)
    while True:
        mode_now = get_mode()
        fresh, _ = read_new_entries()
        for e in fresh:
            text = e.get("final_text") or e.get("raw_text") or ""
            app = e.get("application", "?")
            if mode_now == "off":
                continue
            if mode_now == "squid":
                # squid-sponge owns squid mode (it saw the hotkey and delivered)
                continue
            # enter mode
            time.sleep(delay_s())
            ok = press_enter()
            log_capture("enter", app, text, ok)
            print(f"squid-tray: [enter] {text[:60]!r} -> {'fired' if ok else 'FAILED'}", flush=True)
        time.sleep(0.1)


if __name__ == "__main__":
    main()
