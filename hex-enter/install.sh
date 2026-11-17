#!/usr/bin/env bash
# ─── hex-enter setup ─────────────────────────────────────────────────────────
# Installs the hex-enter auto-Enter daemon + top-bar tray icon (green=ON, red=OFF).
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

echo "→ Installing hex-enter (auto-Enter daemon + tray icon)..."

# Deploy scripts
install -Dm755 "$SCRIPT_DIR/hex_enter.py"      "$HOME/.local/bin/hex_enter.py"
install -Dm755 "$SCRIPT_DIR/hex_enter_tray.py" "$HOME/.local/bin/hex_enter_tray.py"

# Icons ship next to the tray script (absolute-path lookup — no theme system involved)
mkdir -p "$HOME/.local/bin/icons"
install -Dm644 "$SCRIPT_DIR"/icons/hex-enter-*.svg "$HOME/.local/bin/icons/"

# systemd user units
install -Dm644 "$SCRIPT_DIR/hex-enter.service"      "$HOME/.config/systemd/user/hex-enter.service"
install -Dm644 "$SCRIPT_DIR/hex-enter-tray.service" "$HOME/.config/systemd/user/hex-enter-tray.service"
systemctl --user daemon-reload

# Daemon: always start
systemctl --user enable --now hex-enter 2>/dev/null || \
    warn "hex-enter service failed to start — check: journalctl --user -u hex-enter"

# Tray: needs a graphical session to start now; otherwise just enable for next login
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    systemctl --user enable --now hex-enter-tray 2>/dev/null || \
        warn "hex-enter-tray failed to start (needs a graphical session) — check: journalctl --user -u hex-enter-tray"
else
    systemctl --user enable hex-enter-tray 2>/dev/null
    info "hex-enter-tray enabled — starts automatically at next graphical login"
fi

info "hex-enter installed (left-click tray icon to toggle, right-click for delay presets)"
