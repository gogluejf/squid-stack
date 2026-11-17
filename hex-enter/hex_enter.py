#!/usr/bin/env python3
"""hex-enter: fire a real Enter key when Hex completes a dictation.

Watches Hex's process.log for "completed Linux dictation job" (written the
instant Hex finishes pasting) and injects a physical Enter via ydotool.

State:
  enabled  → ~/.config/hex-enter/enabled   (file exists = ON)
  delay    → ~/.config/hex-enter/delay_ms  (int, default 400)

Toggle without restart:
  touch/rm the enabled file, or: hex-enter-toggle on|off|status
"""
import os
import subprocess
import time

HOME = os.path.expanduser("~")
LOG = os.path.join(HOME, ".local/share/hex/logs/process.log")
STATE_DIR = os.path.join(HOME, ".config/hex-enter")
ENABLED = os.path.join(STATE_DIR, "enabled")
DELAY_FILE = os.path.join(STATE_DIR, "delay_ms")
TRIGGER = "completed Linux dictation job"
DEFAULT_DELAY_MS = 400


def is_enabled() -> bool:
    return os.path.exists(ENABLED)


def delay_s() -> float:
    try:
        with open(DELAY_FILE) as f:
            return max(0, int(f.read().strip())) / 1000.0
    except (OSError, ValueError):
        return DEFAULT_DELAY_MS / 1000.0


def press_enter() -> None:
    # ydotool key 28 = Return (Wayland). Fallback to xdotool on X11 setups.
    # NOTE: subprocess.run raises FileNotFoundError when the binary is absent
    # (it does NOT return rc!=0) — must catch or the watch loop dies.
    try:
        r = subprocess.run(["ydotool", "key", "28"], capture_output=True)
        if r.returncode == 0:
            return
    except FileNotFoundError:
        pass
    try:
        subprocess.run(["xdotool", "key", "Return"], check=True, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        print(f"hex-enter: Enter injection failed: {e}", flush=True)


def main() -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    if not is_enabled():
        # start disabled by default; enable with: touch ~/.config/hex-enter/enabled
        open(ENABLED, "w").close()
    print(f"hex-enter watching {LOG} (enabled={is_enabled()})", flush=True)

    with open(LOG, errors="replace") as f:
        f.seek(0, 2)  # only react to NEW completions, not history
        while True:
            line = f.readline()
            if not line:
                time.sleep(0.05)
                continue
            if TRIGGER not in line:
                continue
            if not is_enabled():
                continue
            time.sleep(delay_s())
            press_enter()
            print(line.strip() + " -> Enter fired", flush=True)


if __name__ == "__main__":
    main()
