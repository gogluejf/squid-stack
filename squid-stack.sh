#!/usr/bin/env bash
set -euo pipefail

# ─── squid-stack installer ──────────────────────────────────────────────────
# Installs: Hex (+ Parakeet models) on every profile; on --desktop also the
# GUI skins (squid-sponge, squid-tray, hex-enter); on --server the voice
# gateway (headless, no display). Ollama + OpenCode (the Hex transcript
# "correction" / cleanup pass) are opt-in via --with-correction.
# You still need to: set your Hex vocabulary + shortcut after this runs.
#
# Usage:
#   bash squid-stack.sh [--server|--desktop] [--with-correction|--no-correction]
#                       [--with-tts|--no-tts]
#
# Defaults: --server --no-correction --no-tts
#   server : hex + voice-gateway (+ optional squid-tts). No sponge/tray/hex-enter.
#   desktop: server set + sponge/tray/hex-enter (needs a graphical session).
# Correction (--with-correction): Ollama + qwen3:1.7b + OpenCode serve.
#   Hex shells out to the local OpenCode/Ollama stack to clean transcripts.
#   Off by default — raw STT (hex transcribe / dictation --print) needs none.
# TTS (--with-tts): squid-tts server on 127.0.0.1:8811 (Supertonic 3 by default).

MODE="server"
WITH_CORRECTION=0
WITH_TTS=0

usage() {
    sed -n '/^# ─── squid-stack installer/,/^TTS (--with-tts)/p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

while [ $# -gt 0 ]; do
    case "$1" in
        --server)          MODE="server" ;;
        --desktop)         MODE="desktop" ;;
        --with-correction) WITH_CORRECTION=1 ;;
        --no-correction)   WITH_CORRECTION=0 ;;
        --with-tts)        WITH_TTS=1 ;;
        --no-tts)          WITH_TTS=0 ;;
        -h|--help)         usage ;;
        *) echo "unknown argument: $1" >&2; usage ;;
    esac
    shift
done

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()  { echo -e "${GREEN}✓${NC} $*"; }
warn()  { echo -e "${YELLOW}⚠${NC} $*"; }
fail()  { echo -e "${RED}✗${NC} $*" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "═══════════════════════════════════════════"
echo "  squid-stack — $MODE profile"
echo "  correction (Ollama/OpenCode): $([ $WITH_CORRECTION = 1 ] && echo ON || echo off)"
echo "  squid-tts: $([ $WITH_TTS = 1 ] && echo ON || echo off)"
echo "═══════════════════════════════════════════"
echo

# ─── Correction stack (Ollama + OpenCode): opt-in only ──────────────────────
if [ $WITH_CORRECTION = 1 ]; then

if command -v ollama &>/dev/null; then
    info "Ollama already installed ($(ollama --version 2>/dev/null | head -1))"
else
    echo "→ Installing Ollama..."
    curl -fsSL https://ollama.com/install.sh | sh
    info "Ollama installed"
fi

# Start Ollama service if not running
if ! pgrep -x ollama &>/dev/null; then
    echo "→ Starting Ollama..."
    systemctl start ollama 2>/dev/null || sudo systemctl start ollama 2>/dev/null || \
        (ollama serve &>/dev/null &) 
    sleep 2
    info "Ollama running"
fi

# ─── 1b. Enable Ollama iGPU (Vulkan) via systemd drop-in ────────────────────
# Ollama drops integrated GPUs by default; this opts in so qwen3 runs on the iGPU.
# Template: systemd/ollama-igpu.conf in this project. Idempotent: skips if unchanged.
OLLAMA_UNIT_SRC="$SCRIPT_DIR/systemd/ollama-igpu.conf"
OLLAMA_UNIT_DST="/etc/systemd/system/ollama.service.d/igpu.conf"

if [ ! -f "$OLLAMA_UNIT_SRC" ]; then
    warn "Ollama drop-in template not found at $OLLAMA_UNIT_SRC — skipping iGPU enable"
else
    if [ ! -f "$OLLAMA_UNIT_DST" ] || ! diff -q "$OLLAMA_UNIT_SRC" "$OLLAMA_UNIT_DST" >/dev/null 2>&1; then
        if sudo -n true 2>/dev/null; then
            sudo mkdir -p /etc/systemd/system/ollama.service.d
            sudo install -Dm644 "$OLLAMA_UNIT_SRC" "$OLLAMA_UNIT_DST"
            sudo systemctl daemon-reload
            sudo systemctl restart ollama
            info "Ollama iGPU drop-in deployed + restarted"
        else
            warn "Sudo needed to deploy Ollama iGPU drop-in. Run manually:"
            echo "       sudo mkdir -p /etc/systemd/system/ollama.service.d"
            echo "       sudo install -Dm644 $OLLAMA_UNIT_SRC $OLLAMA_UNIT_DST"
            echo "       sudo systemctl daemon-reload && sudo systemctl restart ollama"
        fi
    else
        info "Ollama iGPU drop-in already deployed (up to date)"
    fi
fi

# ─── 2. Pull Qwen3 1.7B ─────────────────────────────────────────────────────
MODEL="qwen3:1.7b"
if ollama list 2>/dev/null | grep -q "$MODEL"; then
    info "Model $MODEL already pulled"
else
    echo "→ Pulling $MODEL (~1.2 GB)..."
    ollama pull "$MODEL"
    info "Model $MODEL ready"
fi

# Quick sanity check
echo "→ Verifying model responds..."
RESULT=$(ollama run "$MODEL" "Say OK" 2>/dev/null)
if [[ "$RESULT" == *"OK"* ]]; then
    info "Model responds correctly"
else
    warn "Model responded: '$RESULT' (should be fine, just checking)"
fi

# ─── 3. OpenCode V2 ─────────────────────────────────────────────────────────
if command -v opencode &>/dev/null; then
    info "OpenCode already installed"
else
    echo "→ Installing OpenCode V2..."
    curl -fsSL https://opencode.ai/v2/install | bash
    # Ensure it's on PATH
    export PATH="$HOME/.opencode/bin:$PATH"
    if ! command -v opencode &>/dev/null; then
        warn "OpenCode installed but not on PATH. Add ~/.opencode/bin to your PATH."
    else
        info "OpenCode installed"
    fi
fi

# ─── 4. Configure OpenCode for Ollama ───────────────────────────────────────
# Template: config/opencode.jsonc in this project. Deployed only if absent —
# never clobber a user-customized config.
OPENCODE_JSONC="$HOME/.config/opencode/opencode.jsonc"
OPENCODE_JSONC_SRC="$SCRIPT_DIR/config/opencode.jsonc"

if [ ! -f "$OPENCODE_JSONC_SRC" ]; then
    warn "OpenCode config template not found at $OPENCODE_JSONC_SRC — skipping"
elif [ -f "$OPENCODE_JSONC" ]; then
    info "OpenCode config already exists at $OPENCODE_JSONC (leaving as-is)"
else
    mkdir -p "$(dirname "$OPENCODE_JSONC")"
    install -Dm644 "$OPENCODE_JSONC_SRC" "$OPENCODE_JSONC"
    info "OpenCode configured → $OPENCODE_JSONC (model: ollama/qwen3:1.7b, local Ollama)"
fi

# ─── 4b. Deploy + start OpenCode as a systemd user service ──────────────────
# Hex needs OpenCode RUNNING for the LLM correction pass; config alone isn't enough.
# Template lives in this project: systemd/opencode-serve.service (idempotent deploy).
UNIT_SRC="$SCRIPT_DIR/systemd/opencode-serve.service"
UNIT_DST="$HOME/.config/systemd/user/opencode-serve.service"

if [ ! -f "$UNIT_SRC" ]; then
    warn "Unit template not found at $UNIT_SRC — skipping OpenCode service deploy"
else
    # Only rewrite the unit if it actually changed (don't bounce a running service needlessly)
    if [ ! -f "$UNIT_DST" ] || ! diff -q "$UNIT_SRC" "$UNIT_DST" >/dev/null 2>&1; then
        mkdir -p "$HOME/.config/systemd/user"
        install -Dm644 "$UNIT_SRC" "$UNIT_DST"
        systemctl --user daemon-reload
        info "OpenCode unit deployed → $UNIT_DST"
    else
        info "OpenCode unit already deployed (up to date)"
    fi

    if systemctl --user is-active --quiet opencode-serve 2>/dev/null; then
        info "OpenCode service already running"
    else
        echo "→ Enabling + starting OpenCode service..."
        systemctl --user enable --now opencode-serve 2>/dev/null || \
            warn "Failed to start opencode-serve — check: journalctl --user -u opencode-serve"
    fi

    # Linger: keep the user manager (and this service) alive across logout/headless
    if ! loginctl show-user "$USER" 2>/dev/null | grep -q "^Linger=yes"; then
        loginctl enable-linger "$USER" 2>/dev/null && \
            info "Linger enabled (service survives logout)" || \
            warn "Could not enable linger (needs polkit) — run manually: loginctl enable-linger $USER"
    fi
fi

else
    info "Skipping Ollama + OpenCode (correction pass) — raw STT only."
    info "Re-run with --with-correction to add the transcript cleanup pass."
fi

# ─── 5. Hex ─────────────────────────────────────────────────────────────────
if command -v hex &>/dev/null || [[ -f "$HOME/.local/bin/hex" ]]; then
    info "Hex already installed"
else
    echo "→ Installing Hex..."
    curl -fsSL https://anoma.ly/hex/files/install-linux.sh | sh
    info "Hex installed"
fi

# Download the speech models (both):
#  - parakeet_v3: 25 European languages, EN+FR auto-detected per utterance (daily driver)
#  - parakeet_unified_en: English-only, tuned for pure-EN dictation (A/B fallback)
# Switch between them anytime with: hex model use <name>
echo "→ Downloading Hex speech models (Parakeet v3 + Unified English)..."
~/.local/bin/hex model install parakeet_v3 2>/dev/null || \
    warn "parakeet_v3 download failed — do it in Hex's model picker (Settings → Model)"
~/.local/bin/hex model install parakeet_unified_en 2>/dev/null || \
    warn "parakeet_unified_en download failed — do it in Hex's model picker"

# Hex defaults to GPU (Vulkan) when present. The GPU is reserved for the LLM
# here, so pin Hex to the CPU. Safe to re-run (idempotent setting).
if command -v ~/.local/bin/hex >/dev/null 2>&1 || [ -x "$HOME/.local/bin/hex" ]; then
    "$HOME/.local/bin/hex" settings set transcription_device cpu 2>/dev/null && \
        info "Hex pinned to CPU (transcription_device=cpu; GPU stays free for the LLM)" || \
        warn "Could not set Hex transcription_device=cpu — set it: hex settings set transcription_device cpu"
fi

# ─── 5b. Desktop skins: hex-enter + squid-sponge + squid-tray icon ───────────
# Desktop-only: they need X11/GTK. --server skips all three.
if [ "$MODE" = "desktop" ]; then
    if [ -f "$SCRIPT_DIR/hex-enter/install.sh" ]; then
        bash "$SCRIPT_DIR/hex-enter/install.sh" || \
            warn "hex-enter install failed — run manually: $SCRIPT_DIR/hex-enter/install.sh"
    else
        warn "hex-enter/install.sh not found — skipping"
    fi

    if [ -f "$SCRIPT_DIR/squid-sponge/install.sh" ]; then
        bash "$SCRIPT_DIR/squid-sponge/install.sh" || \
            warn "squid-sponge install failed — run manually: $SCRIPT_DIR/squid-sponge/install.sh"
    else
        warn "squid-sponge/install.sh not found — skipping"
    fi

    if [ -f "$SCRIPT_DIR/squid-tray/install.sh" ]; then
        bash "$SCRIPT_DIR/squid-tray/install.sh" || \
            warn "squid-tray install failed — run manually: $SCRIPT_DIR/squid-tray/install.sh"
    else
        warn "squid-tray/install.sh not found — skipping"
    fi
else
    info "Server profile: skipping hex-enter, squid-sponge, squid-tray (GUI skins)."
fi

# ─── 5b2. Voice gateway (all profiles; headless, no display) ────────────────
if [ -f "$SCRIPT_DIR/squid-voice-gateway/install.sh" ]; then
    bash "$SCRIPT_DIR/squid-voice-gateway/install.sh" || \
        warn "squid-voice-gateway install failed — run manually: $SCRIPT_DIR/squid-voice-gateway/install.sh"
else
    warn "squid-voice-gateway/install.sh not found — skipping"
fi

# ─── 5c. squid-tts local TTS server (Pocket TTS, EN+FR) ─────────────────────
# Opt-in only (--with-tts). Delegated to its own setup script (also runnable
# standalone). First run downloads model weights (~700 MB) — the script
# reports progress and never blocks the rest of the stack on failure.
if [ $WITH_TTS = 1 ] && [ -f "$SCRIPT_DIR/squid-tts/install.sh" ]; then
    bash "$SCRIPT_DIR/squid-tts/install.sh" || \
        warn "squid-tts install failed — run manually: $SCRIPT_DIR/squid-tts/install.sh"
else
    warn "squid-tts/install.sh not found — skipping TTS server install"
fi

# ─── 6. Vulkan check ────────────────────────────────────────────────────────
if ! command -v vulkaninfo &>/dev/null; then
    echo "→ Installing vulkan-tools + mesa-utils (GPU diagnostics)..."
    sudo apt install -y vulkan-tools mesa-utils || \
        warn "Could not install vulkan-tools/mesa-utils — run: sudo apt install vulkan-tools mesa-utils"
fi
if command -v vulkaninfo &>/dev/null; then
    if vulkaninfo --summary 2>/dev/null | grep -q "GPU"; then
        info "Vulkan GPU driver detected"
    else
        warn "Vulkan present but no GPU listed — Hex will fall back to CPU inference"
    fi
elif command -v vulkan-info &>/dev/null; then
    if vulkan-info --summary 2>/dev/null | grep -q "GPU"; then
        info "Vulkan GPU driver detected"
    else
        warn "Vulkan present but no GPU listed — Hex will fall back to CPU inference"
    fi
else
    warn "vulkaninfo not found. Install mesa-utils or mesa-vulkan-drivers for GPU inference."
    warn "Hex will still work on CPU, just slower."
fi

# ─── Done ───────────────────────────────────────────────────────────────────
echo
echo "═══════════════════════════════════════════"
echo "  All installed. Next steps:"
echo "═══════════════════════════════════════════"
cat <<'STEPS'

1. Launch Hex:
   hex

2. In the Hex window, set your:
   • Shortcut (default: hold Option / Alt)
   • Model: **Parakeet v3** is the default (25 EU languages, EN+FR auto-detected).
     Unified English is also installed for pure-EN dictation — switch anytime:
     hex model use parakeet_unified_en / hex model use parakeet_v3

3. Add your vocabulary terms (CLI or GUI):
   hex vocabulary add "Squid-OS" --sounds-like "squid os, skwid os"
   hex vocabulary add "petal-panic" --sounds-like "petal panic"
   hex vocabulary add "anomalyco" --sounds-like "anomaly co"
   ... etc

4. Test dictation:
   Hold your shortcut, speak a sentence, release.
   Text should appear in ~3-5 seconds (ASR; + LLM correction if --with-correction was used).

5. If you want raw transcription without LLM (faster):
   Bind a second shortcut in Output > "Dictate without processing"

6. To stop/restart services:
   ollama serve          # Ollama (usually auto-starts)
   hex restart           # Hex
   opencode              # OpenCode (interactive) — or leave it as a service

Troubleshooting:
   journalctl --user -u hex.service   # Hex logs
   ollama ps                          # which models are loaded
   hex status                         # Hex health

STEPS
