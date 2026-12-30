#!/usr/bin/env bash
# ─── squid-tts setup (main) ──────────────────────────────────────────────────
# Installs the local multilingual TTS server.
# Default provider: supertonic. Change in ~/.config/squid-tts/settings.json.
#
# This script:
#   1. Creates ~/.config/squid-tts/settings.json (if missing)
#   2. Calls the provider-specific sub-installer
#   3. Deploys the server + systemd unit
#   4. Enables + starts the service, smoke-tests
#
# Self-contained: safe to run standalone or called from squid-stack.sh.
# Idempotent — re-run anytime to update. No sudo is ever invoked.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="$HOME/.config/squid-tts"
SETTINGS="$CONFIG_DIR/settings.json"
BIN_LINK="$HOME/.local/bin/squid_tts_server.py"
PORT=8811

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

echo "→ Checking dependencies..."
command -v python3 >/dev/null || die "python3 not found"
info "python3 ok"

# ─── 1. Create config if missing ─────────────────────────────────────────────
if [ ! -f "$SETTINGS" ]; then
    mkdir -p "$CONFIG_DIR"
    cat > "$SETTINGS" <<'JSON'
{
  "provider": "supertonic",
  "default_voices": {"english": "lily", "french": "lily"},
  "default_language": "english"
}
JSON
    info "created $SETTINGS (default provider: supertonic)"
else
    PROVIDER=$(python3 -c "import json; print(json.load(open('$SETTINGS')).get('provider','supertonic'))")
    info "config exists (provider: $PROVIDER)"
fi

PROVIDER=$(python3 -c "import json; print(json.load(open('$SETTINGS')).get('provider','supertonic'))")

# ─── 2. Call provider sub-installer ─────────────────────────────────────────
case "$PROVIDER" in
    pocket)
        bash "$SCRIPT_DIR/install-pocket.sh" || die "pocket install failed"
        ;;
    supertonic)
        bash "$SCRIPT_DIR/install-supertonic.sh" || die "supertonic install failed"
        ;;
    *)
        die "unknown provider '$PROVIDER' (expected: pocket|supertonic)"
        ;;
esac

# ─── 3. Deploy server + systemd unit ────────────────────────────────────────
echo "→ Deploying server + systemd unit..."
install -Dm755 "$SCRIPT_DIR/squid_tts_server.py" "$BIN_LINK"
# Put the client on PATH so skills/tools call bare `squid-tts-say`.
mkdir -p "$HOME/.local/bin"
ln -sfn "$SCRIPT_DIR/squid-tts-say" "$HOME/.local/bin/squid-tts-say"
info "squid-tts-say -> $SCRIPT_DIR/squid-tts-say"
# Copy backends package next to the deployed server
mkdir -p "$HOME/.local/bin/backends"
cp -f "$SCRIPT_DIR/backends/"*.py "$HOME/.local/bin/backends/"
# Copy voices dir
mkdir -p "$HOME/.local/bin/voices"
cp -f "$SCRIPT_DIR"/voices/* "$HOME/.local/bin/voices/" 2>/dev/null || true

# Resolve the Python interpreter for the service
TTS_PY="$("$SCRIPT_DIR/resolve_python.sh" 2>/dev/null || echo "python3")"
sed "s|__TTS_PY__|$TTS_PY|" "$SCRIPT_DIR/squid-tts.service" \
    > "$HOME/.config/systemd/user/squid-tts.service"
systemctl --user daemon-reload

# ─── 4. Enable + start + smoke test ─────────────────────────────────────────
echo "→ Enabling + starting squid-tts service..."
systemctl --user enable squid-tts
systemctl --user restart squid-tts || warn "service start reported an error"

echo "→ Waiting for readiness (up to 5 min on first run)..."
READY=0
for _ in $(seq 1 150); do
    if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/health" 2>/dev/null | \
       python3 -c "import json,sys; d=json.load(sys.stdin); \
sys.exit(0 if all(str(v).startswith('ready') for v in d['languages'].values()) else 1)" 2>/dev/null; then
        READY=1; break
    fi
    sleep 2
done

if [ "$READY" = 1 ]; then
    info "server healthy:"
    curl -fsS "http://127.0.0.1:$PORT/health" | python3 -m json.tool | sed 's/^/    /'
    # Smoke test
    curl -fsS -X POST "http://127.0.0.1:$PORT/tts" \
        -d '{"text":"Hello, this is a test.","language":"english"}' \
        -o /tmp/squid-tts-smoke.wav && info "smoke test → /tmp/squid-tts-smoke.wav"
else
    warn "server not ready yet — models may still be downloading."
    warn "Check: journalctl --user -u squid-tts -n 30   and   curl localhost:$PORT/health"
fi

echo
echo "═══════════════════════════════════════════════"
echo "  squid-tts ready (provider: $PROVIDER)"
echo "  Config:   $SETTINGS"
echo "  API:      http://127.0.0.1:$PORT/tts"
echo "  Health:   http://127.0.0.1:$PORT/health"
echo "  Service:  systemctl --user status squid-tts"
echo "═══════════════════════════════════════════════"
