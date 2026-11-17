#!/usr/bin/env bash
# ─── hex-enter setup ─────────────────────────────────────────────────────────
# Installs the hex-enter stack:
#   • hex_enter.py      — ENTER-mode daemon (fires Enter after dictation)
#   • hex_sponge.py     — SQUID-mode sponge (soaks Hex's paste, delivers to Squid-OS)
#   • squid_client.py   — input-gateway client used by the sponge (discovery/send/receipts)
#   • hex_enter_tray.py — top-bar tray icon (OFF / ENTER / SQUID modes)
# Self-contained: safe to run standalone or called from install-hex-stack.sh.
# Idempotent — re-run anytime to update.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }

if [ ! -d "$SCRIPT_DIR/icons" ]; then
    warn "not in the hex-enter dir (expected: $SCRIPT_DIR/icons)"
    exit 1
fi

echo "→ Installing hex-enter (daemon + sponge + tray icon)..."

# Deploy scripts
install -Dm755 "$SCRIPT_DIR/hex_enter.py"      "$HOME/.local/bin/hex_enter.py"
install -Dm755 "$SCRIPT_DIR/hex_sponge.py"     "$HOME/.local/bin/hex_sponge.py"
install -Dm644 "$SCRIPT_DIR/squid_client.py"   "$HOME/.local/bin/squid_client.py"
install -Dm755 "$SCRIPT_DIR/hex_enter_tray.py" "$HOME/.local/bin/hex_enter_tray.py"

# Icons ship next to the scripts (absolute-path lookup — no theme system involved)
mkdir -p "$HOME/.local/bin/icons"
install -Dm644 "$SCRIPT_DIR"/icons/hex-enter-*.svg "$HOME/.local/bin/icons/"
install -Dm644 "$SCRIPT_DIR"/icons/hex-enter-squid.png "$HOME/.local/bin/icons/"

# systemd user units
install -Dm644 "$SCRIPT_DIR/hex-enter.service"      "$HOME/.config/systemd/user/hex-enter.service"
install -Dm644 "$SCRIPT_DIR/hex-sponge.service"     "$HOME/.config/systemd/user/hex-sponge.service"
install -Dm644 "$SCRIPT_DIR/hex-enter-tray.service" "$HOME/.config/systemd/user/hex-enter-tray.service"
systemctl --user daemon-reload

# Daemon: always start (headless-safe)
systemctl --user enable --now hex-enter 2>/dev/null || \
    warn "hex-enter service failed to start — check: journalctl --user -u hex-enter"

# Sponge + tray: need a graphical session to start now; otherwise enable for next login
GRAPHICAL=0
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then GRAPHICAL=1; fi

if [ "$GRAPHICAL" = 1 ]; then
    systemctl --user enable --now hex-sponge 2>/dev/null || \
        warn "hex-sponge failed to start (needs a graphical session) — check: journalctl --user -u hex-sponge"
    systemctl --user enable --now hex-enter-tray 2>/dev/null || \
        warn "hex-enter-tray failed to start (needs a graphical session) — check: journalctl --user -u hex-enter-tray"
else
    systemctl --user enable hex-sponge 2>/dev/null
    systemctl --user enable hex-enter-tray 2>/dev/null
    info "hex-sponge + tray enabled — start automatically at next graphical login"
fi

# python3-xlib is required by the sponge (raw X11 key watching)
if ! python3 -c "import Xlib" >/dev/null 2>&1; then
    warn "python3-xlib missing — the sponge needs it. Run: sudo apt install python3-xlib"
fi

# Reload running code as well as enabling services; enable --now alone does not restart.
systemctl --user restart hex-enter
if [ "$GRAPHICAL" = 1 ]; then
    systemctl --user restart hex-sponge hex-enter-tray
fi
info "hex-enter installed (tray menu: OFF / ENTER / SQUID; SQUID shortcut: Ctrl+Shift+Space)"
