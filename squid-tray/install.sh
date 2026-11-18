#!/usr/bin/env bash
# ─── squid-tray setup ─────────────────────────────────────────────────────────
# Installs the squid-tray stack:
#   • squid_tray.py      — ENTER-mode daemon (fires Enter after dictation)
#   • squid_sponge.py     — SQUID-mode sponge (soaks Hex's paste, delivers to Squid-OS)
#   • squid_client.py   — input-gateway client used by the sponge (discovery/send/receipts)
#   • squid_tray_icon.py — top-bar tray icon (OFF / ENTER / SQUID modes)
# Self-contained: safe to run standalone or called from squid-stack.sh.
# Idempotent — re-run anytime to update.
#
# Dependency checks run BEFORE anything is deployed or restarted. If a hard
# dependency is missing the script fails loudly and changes nothing. No sudo
# is ever invoked; if one of the optional packages needs root, the script says
# so and stops instead of running it silently.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

if [ ! -d "$SCRIPT_DIR/icons" ]; then
    die "not in the squid-tray dir (expected: $SCRIPT_DIR/icons)"
fi

echo "→ Checking dependencies (before deploying anything)..."

# --- hard dependencies: missing any of these aborts before deployment -------
command -v python3 >/dev/null 2>&1 || die "python3 not found on PATH — required by every component"
command -v hex >/dev/null 2>&1     || die "hex CLI not found on PATH — capture requires 'hex dictation start/stop'"

# squid-os binary: PATH first, then the known source build (same rule as
# squid_client.default_bin()).
SQUID_OS_BIN="${SQUID_OS_BIN:-}"
if [ -z "$SQUID_OS_BIN" ]; then
    SQUID_OS_BIN="$(command -v squid-os || true)"
fi
if [ -z "$SQUID_OS_BIN" ] && [ -x /home/goglue/src/squid-os/bin/squid-os ]; then
    SQUID_OS_BIN=/home/goglue/src/squid-os/bin/squid-os
fi
[ -n "$SQUID_OS_BIN" ] && [ -x "$SQUID_OS_BIN" ] \
    || die "squid-os binary not resolvable (PATH, \$SQUID_OS_BIN, or /home/goglue/src/squid-os/bin/squid-os) — delivery requires the 'squid-os input' CLI"

# Terminal candidate for launch-when-absent: at least one must be present,
# otherwise the zero-instance launch path can never work. A custom
# SQUID_OS_TERMINAL override counts too.
TERMINAL_OK=0
if [ -n "${SQUID_OS_TERMINAL:-}" ]; then
    TERMINAL_OK=1
else
    for cand in x-terminal-emulator gnome-terminal xfce4-terminal konsole xterm; do
        if command -v "$cand" >/dev/null 2>&1; then TERMINAL_OK=1; break; fi
    done
fi
[ "$TERMINAL_OK" = 1 ] \
    || die "no terminal emulator found (tried x-terminal-emulator, gnome-terminal, xfce4-terminal, konsole, xterm) and no SQUID_OS_TERMINAL set — the launch-when-absent path needs one"

info "dependencies ok (python3, hex, squid-os=$SQUID_OS_BIN, terminal available)"

# --- optional dependencies: warn only, with explicit install commands -------
# python3-xlib is required by the sponge (raw X11 key watching). Installing it
# needs root; we say so and stop rather than invoking sudo silently.
if ! python3 -c "import Xlib" >/dev/null 2>&1; then
    warn "python3-xlib missing — the sponge needs it to watch keys."
    warn "Install it yourself (requires sudo, which this script will NOT run):"
    warn "  sudo apt install python3-xlib"
    warn "The rest of the stack still installs; the sponge service will fail until it is present."
fi

echo "→ Installing squid-tray (daemon + sponge + tray icon)..."

# Deploy scripts
install -Dm755 "$SCRIPT_DIR/squid_tray.py"      "$HOME/.local/bin/squid_tray.py"
install -Dm755 "$SCRIPT_DIR/squid_sponge.py"     "$HOME/.local/bin/squid_sponge.py"
install -Dm644 "$SCRIPT_DIR/squid_client.py"   "$HOME/.local/bin/squid_client.py"
install -Dm755 "$SCRIPT_DIR/squid_tray_icon.py" "$HOME/.local/bin/squid_tray_icon.py"
install -Dm755 "$SCRIPT_DIR/squid-tray-toggle"  "$HOME/.local/bin/squid-tray-toggle"

# Icons ship next to the scripts (absolute-path lookup — no theme system involved)
mkdir -p "$HOME/.local/bin/icons"
install -Dm644 "$SCRIPT_DIR"/icons/squid-tray-*.svg "$HOME/.local/bin/icons/"
install -Dm644 "$SCRIPT_DIR"/icons/squid-tray-squid.png "$HOME/.local/bin/icons/"

# systemd user units
install -Dm644 "$SCRIPT_DIR/squid-tray.service"      "$HOME/.config/systemd/user/squid-tray.service"
install -Dm644 "$SCRIPT_DIR/squid-sponge.service"     "$HOME/.config/systemd/user/squid-sponge.service"
install -Dm644 "$SCRIPT_DIR/squid-tray-icon.service" "$HOME/.config/systemd/user/squid-tray-icon.service"
systemctl --user daemon-reload

# Daemon: always start (headless-safe)
systemctl --user enable --now squid-tray 2>/dev/null || \
    warn "squid-tray service failed to start — check: journalctl --user -u squid-tray"

# Sponge + tray: need a graphical session to start now; otherwise enable for next login
GRAPHICAL=0
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then GRAPHICAL=1; fi

if [ "$GRAPHICAL" = 1 ]; then
    systemctl --user enable --now squid-sponge 2>/dev/null || \
        warn "squid-sponge failed to start (needs a graphical session) — check: journalctl --user -u squid-sponge"
    systemctl --user enable --now squid-tray-icon 2>/dev/null || \
        warn "squid-tray-icon failed to start (needs a graphical session) — check: journalctl --user -u squid-tray-icon"
else
    systemctl --user enable squid-sponge 2>/dev/null
    systemctl --user enable squid-tray-icon 2>/dev/null
    info "squid-sponge + tray enabled — start automatically at next graphical login"
fi

# Explicitly restart the updated services: `enable --now` alone does not
# reload already-running code. User-level units only — no sudo involved.
systemctl --user restart squid-tray
if [ "$GRAPHICAL" = 1 ]; then
    systemctl --user restart squid-sponge squid-tray-icon
fi
info "squid-tray installed (tray right-click menu: OFF / ENTER / SQUID; SQUID shortcut: Ctrl+Shift+Space)"
