#!/usr/bin/env bash
# ─── hex-enter setup ──────────────────────────────────────────────────────────
# Installs the hex-enter daemon (fires Enter after Hex dictation).
# Self-contained: safe to run standalone or called from squid-stack.sh.
# Idempotent — re-run anytime to update.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

echo "→ Checking dependencies..."
command -v python3 >/dev/null 2>&1 || die "python3 not found on PATH"
command -v xdotool >/dev/null 2>&1 || die "xdotool not found — required to fire Enter (sudo apt install xdotool)"
command -v hex >/dev/null 2>&1     || warn "hex CLI not found on PATH — hex-enter watches its history file"

echo "→ Installing hex-enter..."

install -Dm755 "$SCRIPT_DIR/hex_enter.py"      "$HOME/.local/bin/hex_enter.py"
install -Dm755 "$SCRIPT_DIR/hex-enter-toggle"  "$HOME/.local/bin/hex-enter-toggle"
install -Dm644 "$SCRIPT_DIR/hex-enter.service" "$HOME/.config/systemd/user/hex-enter.service"
systemctl --user daemon-reload

systemctl --user enable --now hex-enter 2>/dev/null || \
    warn "hex-enter service failed to start — check: journalctl --user -u hex-enter"

systemctl --user restart hex-enter
info "hex-enter installed (toggle: hex-enter-toggle on|off|status|delay <ms>)"
