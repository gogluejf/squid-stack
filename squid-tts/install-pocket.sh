#!/usr/bin/env bash
# ─── squid-tts: pocket-tts provider install ──────────────────────────────────
# Installs pocket-tts (CPU-only PyTorch) + downloads voice samples + preloads models.
# Called by install.sh. Safe to run standalone.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$HOME/.local/share/squid-tts/venv"
HF_VOICES="https://huggingface.co/kyutai/tts-voices/resolve/main"

info() { echo "  ✔ $*"; }
warn() { echo "  ⚠ $*" >&2; }
die()  { echo "✘ $*" >&2; exit 1; }

echo "→ Installing pocket-tts (CPU-only PyTorch index)..."
PYVER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
python3 - "$PYVER" <<'EOF' || die "pocket-tts needs Python 3.10–3.14 (found $PYVER)"
import sys
v = tuple(map(int, sys.argv[1].split(".")))
sys.exit(0 if (3, 10) <= v <= (3, 14) else 1)
EOF

USE_UV=0
if command -v uv >/dev/null 2>&1; then USE_UV=1; fi

if [ "$USE_UV" = 1 ]; then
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

echo "→ Fetching voice reference samples..."
mkdir -p "$SCRIPT_DIR/voices"
fetch_voice() {
    local dst="$SCRIPT_DIR/voices/$1.wav"
    [ -f "$dst" ] && { info "$1 already present"; return; }
    curl -fsSL --max-time 60 "$HF_VOICES/$2" -o "$dst" || {
        warn "voice $1 download failed — server will use model defaults"
        rm -f "$dst"; return; }
    info "voice $1 downloaded"
}
fetch_voice anna       "vctk/p228_023_enhanced.wav"
fetch_voice bill_boerst "voice-zero/bill_boerst.wav"

echo "→ Pre-downloading model weights (one-time, ~700 MB)..."
PRELOG="/tmp/squid-tts-preload.log"
(
  if [ "$USE_UV" = 1 ]; then
    pocket-tts generate --language english --text "warm" --output /tmp/squid-tts-warm-en.wav >/dev/null 2>&1 || true
    pocket-tts generate --language french  --text "chaud" --output /tmp/squid-tts-warm-fr.wav >/dev/null 2>&1 || true
  else
    "$VENV/bin/pocket-tts" generate --language english --text "warm" --output /tmp/squid-tts-warm-en.wav >/dev/null 2>&1 || true
    "$VENV/bin/pocket-tts" generate --language french  --text "chaud" --output /tmp/squid-tts-warm-fr.wav >/dev/null 2>&1 || true
  fi
  echo done > "$PRELOG"
) >"$PRELOG".run 2>&1 &
info "preload started (pid $!) — first run downloads ~700 MB of weights"
