#!/usr/bin/env bash
set -euo pipefail

# ─── Hex + OpenCode + Ollama stack installer ───────────────────────────────
# Installs: Ollama, Qwen3 1.7B model, OpenCode (V2), Hex
# Configures: OpenCode to use local Ollama, starts services
# You still need to: set your Hex vocabulary + shortcut after this runs.

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()  { echo -e "${GREEN}✓${NC} $*"; }
warn()  { echo -e "${YELLOW}⚠${NC} $*"; }
fail()  { echo -e "${RED}✗${NC} $*" >&2; exit 1; }

echo "═══════════════════════════════════════════"
echo "  Hex + OpenCode + Ollama — one-shot setup"
echo "═══════════════════════════════════════════"
echo

# ─── 1. Ollama ──────────────────────────────────────────────────────────────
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
OPENCODE_CONFIG_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/opencode"
mkdir -p "$OPENCODE_CONFIG_DIR"

# OpenCode auto-discovers Ollama at localhost:11434 — no config needed for local.
# But let's make sure there's a valid opencode.jsonc in case of issues.
OPENCODE_JSONC="$HOME/.config/opencode/opencode.jsonc"
mkdir -p "$(dirname "$OPENCODE_JSONC")"

if [[ ! -f "$OPENCODE_JSONC" ]]; then
    cat > "$OPENCODE_JSONC" <<'EOF'
{
  "$schema": "https://opencode.ai/config.json",
  "model": "ollama/qwen3:1.7b",
  "providers": {
    "ollama": {
      "settings": {
        "baseURL": "http://127.0.0.1:11434/v1"
      }
    }
  }
}
EOF
    info "OpenCode configured → $OPENCODE_JSONC"
else
    info "OpenCode config already exists at $OPENCODE_JSONC (leaving as-is)"
fi

# ─── 5. Hex ─────────────────────────────────────────────────────────────────
if command -v hex &>/dev/null || [[ -f "$HOME/.local/bin/hex" ]]; then
    info "Hex already installed"
else
    echo "→ Installing Hex..."
    curl -fsSL https://anoma.ly/hex/files/install-linux.sh | sh
    info "Hex installed"
fi

# Download the speech model
echo "→ Downloading Hex speech model (Parakeet v3)..."
~/.local/bin/hex model install 2>/dev/null || \
    warn "Model download may need to happen on first Hex launch (GUI)"

# ─── 6. Vulkan check ────────────────────────────────────────────────────────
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
   • Language (English or French)
   • Model (Parakeet v3 should be auto-selected)

3. Add your vocabulary terms (CLI or GUI):
   hex vocabulary add "Squid-OS" --sounds-like "squid os, skwid os"
   hex vocabulary add "petal-panic" --sounds-like "petal panic"
   hex vocabulary add "anomalyco" --sounds-like "anomaly co"
   ... etc

4. Test dictation:
   Hold your shortcut, speak a sentence, release.
   Text should appear in ~3-5 seconds (ASR + LLM correction).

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
