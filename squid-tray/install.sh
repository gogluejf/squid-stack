#!/usr/bin/env bash
# ─── squid-tray setup ─────────────────────────────────────────────────────────
# Installs the squid-tray icon (top-bar controller for the voice stack).
# Self-contained: safe to run standalone or called from squid-stack.sh.
# Idempotent — re-run anytime to update.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

echo "→ Checking dependencies..."
command -v python3 >/dev/null 2>&1 || die "python3 not found on PATH"
python3 -c "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('AyatanaAppIndicator3', '0.1')" 2>/dev/null \
    || die "GTK3 + AyatanaAppIndicator3 not available — install: sudo apt install python3-gi ayatana-app-indicator3"

echo "→ Installing squid-tray icon..."

install -Dm755 "$SCRIPT_DIR/squid_tray_icon.py" "$HOME/.local/bin/squid_tray_icon.py"
mkdir -p "$HOME/.local/share/icons/squid-tray"
install -Dm644 "$SCRIPT_DIR"/icons/squid-tray-*.svg "$HOME/.local/share/icons/squid-tray/"
[ -f "$SCRIPT_DIR/icons/squid-tray-squid.png" ] && \
    install -Dm644 "$SCRIPT_DIR/icons/squid-tray-squid.png" "$HOME/.local/share/icons/squid-tray/"
install -Dm644 "$SCRIPT_DIR/squid-tray.service" "$HOME/.config/systemd/user/squid-tray.service"
systemctl --user daemon-reload

GRAPHICAL=0
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then GRAPHICAL=1; fi

if [ "$GRAPHICAL" = 1 ]; then
    systemctl --user enable --now squid-tray 2>/dev/null || \
        warn "squid-tray failed to start (needs a graphical session) — check: journalctl --user -u squid-tray"
else
    systemctl --user enable squid-tray 2>/dev/null
    info "squid-tray enabled — starts at next graphical login"
fi

systemctl --user restart squid-tray 2>/dev/null || true
info "squid-tray icon installed (right-click menu: OFF / ENTER / SQUID)"
