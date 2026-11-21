#!/usr/bin/env bash
# ─── squid-tts: supertonic provider install ──────────────────────────────────
# Installs the supertonic Python package + downloads ONNX models (~400 MB).
# Called by install.sh. Safe to run standalone.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$HOME/.local/share/squid-tts/venv-supertonic"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

echo "→ Installing supertonic (ONNX Runtime)..."
USE_UV=0
if command -v uv >/dev/null 2>&1; then USE_UV=1; fi

if [ "$USE_UV" = 1 ]; then
    uv tool install --force \
        --python 3.12 \
        supertonic >/dev/null 2>&1 || \
    uv tool install --force supertonic >/dev/null 2>&1 || \
        die "uv tool install supertonic failed"
    info "supertonic installed via uv tool"
else
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install --upgrade pip >/dev/null
    "$VENV/bin/pip" install supertonic >/dev/null || \
        die "pip install supertonic failed"
    info "supertonic installed in $VENV"
fi

echo "→ Pre-downloading ONNX models (one-time, ~400 MB)..."
# First synthesize call triggers auto_download to ~/.cache/supertonic3/
PRELOG="/tmp/squid-tts-supertonic-preload.log"
(
  if [ "$USE_UV" = 1 ]; then
    python3 -c "from supertonic import TTS; tts=TTS(auto_download=True); s=tts.get_voice_style('M1'); wav,d=tts.synthesize('warm up',voice_style=s,lang='en'); print('ok')" \
        >/dev/null 2>&1 || true
  else
    "$VENV/bin/python" -c "from supertonic import TTS; tts=TTS(auto_download=True); s=tts.get_voice_style('M1'); wav,d=tts.synthesize('warm up',voice_style=s,lang='en'); print('ok')" \
        >/dev/null 2>&1 || true
  fi
  echo done > "$PRELOG"
) >"$PRELOG".run 2>&1 &
info "preload started (pid $!) — first run downloads ~400 MB of ONNX models"
