#!/usr/bin/env bash
# Resolves the Python interpreter that owns the active TTS provider.
# Reads ~/.config/squid-tts/settings.json to pick the right one.
set -euo pipefail

SETTINGS="$HOME/.config/squid-tts/settings.json"
PROVIDER="pocket"
if [ -f "$SETTINGS" ]; then
    PROVIDER=$(python3 -c "import json; print(json.load(open('$SETTINGS')).get('provider','pocket'))")
fi

USE_UV=0
if command -v uv >/dev/null 2>&1; then USE_UV=1; fi

case "$PROVIDER" in
    pocket)
        if [ "$USE_UV" = 1 ] && [ -x "$HOME/.local/share/uv/tools/pocket-tts/bin/python" ]; then
            echo "$HOME/.local/share/uv/tools/pocket-tts/bin/python"
        else
            echo "$HOME/.local/share/squid-tts/venv/bin/python"
        fi
        ;;
    supertonic)
        if [ "$USE_UV" = 1 ] && [ -x "$HOME/.local/share/uv/tools/supertonic/bin/python" ]; then
            echo "$HOME/.local/share/uv/tools/supertonic/bin/python"
        else
            echo "$HOME/.local/share/squid-tts/venv-supertonic/bin/python"
        fi
        ;;
    *)
        echo "python3"
        ;;
esac
