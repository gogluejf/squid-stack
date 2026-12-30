#!/usr/bin/env bash
# ─── squid-sponge setup ───────────────────────────────────────────────────────
# Installs the squid-sponge daemon (soaks Hex paste, delivers to Squid-OS).
# Self-contained: safe to run standalone or called from squid-stack.sh.
# Idempotent — re-run anytime to update.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

echo "→ Checking dependencies..."
command -v python3 >/dev/null 2>&1 || die "python3 not found on PATH"
command -v hex >/dev/null 2>&1     || die "hex CLI not found on PATH — sponge requires 'hex dictation start/stop'"

SQUID_OS_BIN="${SQUID_OS_BIN:-}"
if [ -z "$SQUID_OS_BIN" ]; then
    SQUID_OS_BIN="$(command -v squid-os || true)"
fi
if [ -z "$SQUID_OS_BIN" ] && [ -x /home/goglue/src/squid-os/bin/squid-os ]; then
    SQUID_OS_BIN=/home/goglue/src/squid-os/bin/squid-os
fi
[ -n "$SQUID_OS_BIN" ] && [ -x "$SQUID_OS_BIN" ] \
    || die "squid-os binary not resolvable — delivery requires the 'squid-os input' CLI"

if ! python3 -c "import Xlib" >/dev/null 2>&1; then
    warn "python3-xlib missing — the sponge needs it to watch keys."
    warn "Install it yourself (requires sudo):"
    warn "  sudo apt install python3-xlib"
fi

# stack-core is the shared pipeline (Hex + delivery). Sponge is now a thin
# skin over it; install it first (editable install from the sibling checkout).
VC_DIR="$SCRIPT_DIR/../stack-core"
if [ -f "$VC_DIR/pyproject.toml" ]; then
    if ! python3 -c "import stack_core" 2>/dev/null; then
        info "Installing stack-core..."
        python3 -m pip install --user --break-system-packages -e "$VC_DIR" ||             die "stack-core install failed"
    fi
else
    die "stack-core not found at $VC_DIR"
fi

echo "→ Installing squid-sponge..."

install -Dm755 "$SCRIPT_DIR/squid_sponge.py"  "$HOME/.local/bin/squid_sponge.py"
install -Dm644 "$SCRIPT_DIR/assets/click.wav" "$HOME/.local/share/squid-sponge/assets/click.wav"
install -Dm644 "$SCRIPT_DIR/squid-sponge.service" "$HOME/.config/systemd/user/squid-sponge.service"
systemctl --user daemon-reload

GRAPHICAL=0
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then GRAPHICAL=1; fi

if [ "$GRAPHICAL" = 1 ]; then
    systemctl --user enable --now squid-sponge 2>/dev/null || \
        warn "squid-sponge failed to start (needs a graphical session) — check: journalctl --user -u squid-sponge"
else
    systemctl --user enable squid-sponge 2>/dev/null
    info "squid-sponge enabled — starts at next graphical login"
fi

systemctl --user restart squid-sponge 2>/dev/null || true
info "squid-sponge installed"
