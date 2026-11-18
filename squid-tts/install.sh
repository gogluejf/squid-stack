#!/usr/bin/env bash
# ─── squid-tts setup ──────────────────────────────────────────────────────────
# Installs and configures the local multilingual TTS server (Pocket TTS):
#   • pip-installs pocket-tts with the CPU-only PyTorch index (~200 MB, NOT the
#     3 GB CUDA build)
#   • downloads the female/male voice reference samples (tiny .wav files)
#   • pre-downloads the english + french model weights (one-time, HF cache)
#   • deploys squid_tts_server.py + systemd user unit
#   • enables + starts the service and smoke-tests both languages
#
# Self-contained: safe to run standalone or called from squid-stack.sh.
# Idempotent — re-run anytime to update. No sudo is ever invoked.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$HOME/.local/share/squid-tts/venv"
BIN_LINK="$HOME/.local/bin/squid_tts_server.py"
PORT=8811
HF_VOICES="https://huggingface.co/kyutai/tts-voices/resolve/main"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

echo "→ Checking dependencies (before deploying anything)..."
command -v python3 >/dev/null || die "python3 not found"
PYVER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
python3 - "$PYVER" <<'EOF' || die "pocket-tts needs Python 3.10–3.14 (found $PYVER)"
import sys
v = tuple(map(int, sys.argv[1].split(".")))
sys.exit(0 if (3, 10) <= v <= (3, 14) else 1)
EOF
info "python3 $PYVER ok"

# uv is preferred (fast, isolated); fall back to a dedicated venv + pip.
USE_UV=0
if command -v uv >/dev/null 2>&1; then USE_UV=1; fi

echo "→ Installing pocket-tts (CPU-only PyTorch index)..."
if [ "$USE_UV" = 1 ]; then
    # uv tool install: isolated env, CPU torch via explicit index.
    uv tool install --force \
        --python 3.12 \
        --index https://download.pytorch.org/whl/cpu \
        pocket-tts >/dev/null 2>&1 || \
    uv tool install --force pocket-tts >/dev/null 2>&1 || \
        die "uv tool install pocket-tts failed"
    info "pocket-tts installed via uv tool"
else
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install --upgrade pip >/dev/null
    "$VENV/bin/pip" install pocket-tts \
        --extra-index-url https://download.pytorch.org/whl/cpu >/dev/null || \
        die "pip install pocket-tts failed"
    info "pocket-tts installed in $VENV"
fi

echo "→ Fetching voice reference samples (female: anna, male: bill_boerst)..."
mkdir -p "$SCRIPT_DIR/voices"
fetch_voice() { # $1=name $2=hf-path
    local dst="$SCRIPT_DIR/voices/$1.wav"
    [ -f "$dst" ] && { info "$1 already present"; return; }
    curl -fsSL --max-time 60 "$HF_VOICES/$2" -o "$dst" || {
        warn "voice $1 download failed ($2) — server will use model defaults until it exists"
        rm -f "$dst"; return; }
    info "voice $1 downloaded"
}
fetch_voice anna       "vctk/p228_023_enhanced.wav"
fetch_voice bill_boerst "voice-zero/bill_boerst.wav"

echo "→ Deploying server + systemd unit..."
# The service must run with the interpreter that owns pocket-tts:
# uv's isolated tool env when uv was used, the fallback venv otherwise.
if [ "$USE_UV" = 1 ]; then
    TTS_PY="$HOME/.local/share/uv/tools/pocket-tts/bin/python"
else
    TTS_PY="$VENV/bin/python"
fi
[ -x "$TTS_PY" ] || die "pocket-tts interpreter not found at $TTS_PY — install step failed?"
install -Dm755 "$SCRIPT_DIR/squid_tts_server.py" "$BIN_LINK"
mkdir -p "$HOME/.local/bin/voices"
cp -f "$SCRIPT_DIR"/voices/*.wav "$HOME/.local/bin/voices/" 2>/dev/null || true
# Render the unit with the resolved interpreter (template ships __TTS_PY__).
sed "s|__TTS_PY__|$TTS_PY|" "$SCRIPT_DIR/squid-tts.service" \
    > "$HOME/.config/systemd/user/squid-tts.service"
systemctl --user daemon-reload

echo "→ Pre-downloading model weights (english + french; one-time)..."
# Warm the HF cache WITHOUT freezing the session: run detached, poll the log.
PRELOG="/tmp/squid-tts-preload.log"
(
  if [ "$USE_UV" = 1 ]; then
    # uv tool exposes the console script on PATH after install
    pocket-tts generate --language english --text "warm" --output /tmp/squid-tts-warm-en.wav >/dev/null 2>&1 || true
    pocket-tts generate --language french  --text "chaud" --output /tmp/squid-tts-warm-fr.wav >/dev/null 2>&1 || true
  else
    "$VENV/bin/pocket-tts" generate --language english --text "warm" --output /tmp/squid-tts-warm-en.wav >/dev/null 2>&1 || true
    "$VENV/bin/pocket-tts" generate --language french  --text "chaud" --output /tmp/squid-tts-warm-fr.wav >/dev/null 2>&1 || true
  fi
  echo done > "$PRELOG"
) >"$PRELOG".run 2>&1 &
PRE_PID=$!
info "preload started (pid $PRE_PID) — first run downloads ~700 MB of weights"

echo "→ Enabling + starting squid-tts service..."
systemctl --user enable squid-tts
systemctl --user restart squid-tts || warn "service start reported an error — checking health below"

echo "→ Waiting for readiness (models load at boot; up to 5 min on first run)..."
READY=0
for _ in $(seq 1 300); do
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
    # Smoke test: one line per language, default voices.
    curl -fsS -X POST "http://127.0.0.1:$PORT/tts" \
        -d '{"text":"Hello, this is the English voice.","language":"english","voice":"anna"}' \
        -o /tmp/squid-tts-smoke-en.wav && info "EN smoke test → /tmp/squid-tts-smoke-en.wav"
    curl -fsS -X POST "http://127.0.0.1:$PORT/tts" \
        -d '{"text":"Bonjour, voici la voix française.","language":"french","voice":"bill_boerst"}' \
        -o /tmp/squid-tts-smoke-fr.wav && info "FR smoke test → /tmp/squid-tts-smoke-fr.wav"
else
    warn "server not ready yet — models may still be downloading."
    warn "Check: journalctl --user -u squid-tts -n 30   and   curl localhost:$PORT/health"
fi

echo
echo "═══════════════════════════════════════════════"
echo "  squid-tts ready"
echo "  API:      http://127.0.0.1:$PORT/tts  (POST {text,language,voice})"
echo "  Health:   http://127.0.0.1:$PORT/health"
echo "  Voices:   female=anna  male=bill_boerst  (+ any wav path)"
echo "  Service:  systemctl --user status squid-tts"
echo "═══════════════════════════════════════════════"
