#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

command -v python3 >/dev/null || die "python3 not found"

# voice-core: installable package (Hex + delivery + coordinator). The gateway
# is a skin over it; no sponge, no X11, no xdotool needed.
VC_DIR="$SCRIPT_DIR/../voice-core"
if [ -f "$VC_DIR/pyproject.toml" ]; then
    if python3 -c "import voice_core" 2>/dev/null; then
        info "voice-core already importable"
    else
        info "Installing voice-core..."
        python3 -m pip install --user -e "$VC_DIR" || \
            die "voice-core install failed (python3 -m pip install --user -e $VC_DIR)"
    fi
else
    die "voice-core not found at $VC_DIR"
fi

command -v hex >/dev/null || warn "hex CLI not found on PATH — capture will fail until Hex is installed"
command -v squid-os >/dev/null || warn "squid-os not found on PATH — delivery will fail until it is"

install -Dm755 "$SCRIPT_DIR/squid_voice_gateway.py" "$HOME/.local/bin/squid_voice_gateway.py"
install -Dm755 "$SCRIPT_DIR/squid-voice-gw" "$HOME/.local/bin/squid-voice-gw"
install -Dm644 "$SCRIPT_DIR/squid-voice-gateway.service" "$HOME/.config/systemd/user/squid-voice-gateway.service"
systemctl --user daemon-reload
systemctl --user enable --now squid-voice-gateway 2>/dev/null || \
    warn "gateway failed to start — check: journalctl --user -u squid-voice-gateway"
info "squid-voice-gateway installed (headless: no sponge, no display)"
