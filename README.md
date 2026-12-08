# squid-stack

**Your voice is a first-class input to your OS.** squid-stack is the voice companion for
[Squid-OS](https://github.com/gogluejf/squid-os) — hold a hotkey, speak, and command your entire
machine without ever leaving what you're doing. Paired with **OS-Voice** on the Squid-OS side,
the loop closes: you talk, the harness acts, and it talks back.

No cloud. No API keys. No accounts. Every byte of speech is captured, transcribed, synthesized
and reasoned about on your own hardware, under systemd, surviving reboots.

What makes it more than a dictation script is the loop it closes. Speech becomes text, text
becomes an instruction to the OS, the OS acts, and the result is spoken back — with the same
pipeline reachable three ways (keyboard hotkey, HTTP/WebSocket control API, streamed audio) and
never duplicated between them.

## Architecture

![Voice Flow](docs/voice-flow.svg)

The full loop: capture paths, STT, transcript correction, delivery into Squid-OS, and speech
out. Solid lines are the live path, dashed ones conditional.

One rule the diagram encodes: **local speech never depends on the gateway.** `squid-tts-say`
always plays to the desktop speaker; the `/tee` to connected listeners is a fire-and-forget
addition, never the only route.

## What it enables

- **Full OS control by voice.** Your speech reaches the Squid-OS harness as if you typed it —
  so it can drive files, tools, terminals and the whole machine. Speak instead of switching
  windows.
- **A real conversation, not a one-way pipe.** OS-Voice speaks the harness's responses back, so
  you get status and results audibly while your eyes stay on the work.
- **Dictation that respects your context.** Hold a chord, speak, release. The transcript lands in
  the live TUI — no paste, no focus stealing, no clipboard damage, and delivery mid-stream or
  mid-tool-call.
- **Voice from anywhere on the tailnet.** The gateway exposes start/stop/status and a WebSocket
  control channel, so a phone or a companion device is just another client.
- **Headless and reboot-safe.** Every piece is a systemd unit. No interactive setup after install.

## Components

| Component | Folder | Role |
|-----------|--------|------|
| **Hex** | — | STT engine (external). Parakeet v3, 25 EU languages, Vulkan iGPU. |
| **OpenCode + Ollama** | `systemd/` | Context-aware transcript correction. qwen3:1.7b on CPU. |
| **squid-tts** | `squid-tts/` | TTS server. EN+FR resident in RAM, auto language detect, pluggable backend. → [its README](squid-tts/README.md) |
| **squid-voice-gateway** | `squid-voice-gateway/` | Control plane: HTTP + WebSocket, streamed audio, TTS tee. → [its DESIGN.md](squid-voice-gateway/DESIGN.md) |
| **squid-sponge** | `squid-sponge/` | Desktop skin — hotkey capture and delivery. The proven path the others reuse. |
| **hex-enter** | `hex-enter/` | Small daemon: presses Enter after each Hex dictation. |
| **squid-tray** | `squid-tray/` | Top-bar icon; toggles the services above. |
| **squid-companion** | `squid-companion/` | Wear OS watch control. **Design only, not implemented.** |

Two rules keep this from sprawling. The gateway is a **thin orchestrator** — it moves bytes and
calls engines, it never does audio math. And capture/delivery logic lives in exactly one place;
sponge, the gateway, and the companion are all skins over it.

## Surfaces

**Desktop** — hold **Ctrl+Shift+Space**, speak, release. `hex-enter` fires the confirming
Enter; `squid-tray` toggles things from the top bar.

**Server / remote** — the gateway on `:8820`:

```
POST /start · /stop          drive dictation
GET  /status · /health       state and readiness
POST /tee                    listen-check + TTS tee on an HTTP ping
WS   /ws                     {"cmd":"start"|"stop"|"status"|"stream_start"|"stream_stop"}
POST /audio · /audio-end     streamed PCM → WAV → sponge inbox
```

Streamed audio is transcribed by sponge through its own pipeline — the gateway deliberately
calls no STT and no delivery code of its own.

**Speaking** — `squid-tts-say "bonjour"` on a laptop, or let the gateway tee it out to
connected listeners.

## TTS backends

The server picks a provider from `~/.config/squid-tts/settings.json`. **Pocket** (Kyutai) is the
default: CPU-only, ~85M params, no VRAM. **Supertonic 3** is the alternative: one multilingual
ONNX model, 44.1 kHz, built-in voices M1–M5 / F1–F5. Both stream chunked WAV, so audio starts
while synthesis continues.

## Install

```sh
bash squid-stack.sh          # STT stack — idempotent, skips what's installed
bash squid-tts/install.sh    # TTS server (default backend: pocket)
bash squid-sponge/install.sh # desktop hotkey path (needs GUI)
bash squid-tray/install.sh   # top-bar icon (needs GUI)
```

No installer ever invokes sudo. Then configure Hex by hand: shortcut, language, vocabulary
terms (`hex vocabulary add "Squid-OS" --sounds-like "squid os, skwid os"`).

## Requirements

- Ubuntu 24.04+ — glibc ≥ 2.36. **22.04 has 2.35 and cannot run Hex.**
- AVX2 CPU (Ryzen 7 7840U) and a Vulkan iGPU driver (Radeon 780M); iGPU is STT-only, TTS stays on CPU.
- Python 3.10–3.14, PyTorch 2.5+ (CPU build), ~4 GiB free RAM for the correction LLM.

## Tests

```sh
python3 -m unittest discover -s squid-sponge -p "test_*.py"
```

Headless-safe: no model calls, no keystroke injection, no GTK. The integration suite drives the
real delivery controller against a fake `squid-os` CLI shim and real Unix sockets, covering the
happy path and every failure mode (retry, permanent rejection, ambiguous target, launch timeout,
session mismatch, outbox persistence).

Manual acceptance items that cannot be automated are tracked in `squid-sponge` — editor/clipboard
integrity, delivery mid-stream and mid-tool-call, batch ordering, and queue survival across a TUI
restart.

## Known limits

- Two live TUI instances → delivery refuses rather than guessing a target.
- The sponge needs a graphical X11 session and `python3-xlib`.
- `squid-companion` (watch) and the `voice-core` shared-lib refactor are still design-stage.
- The gateway binds `0.0.0.0` by default (`VOICE_GATEWAY_HOST`); reach it over Tailscale, not the open internet.

## Links

- **Hex:** https://github.com/anomalyco/hex · **OpenCode:** https://github.com/anomalyco/opencode
- **Ollama:** https://ollama.com (`qwen3:1.7b`)
- **Pocket TTS:** https://github.com/kyutai-labs/pocket-tts · voices: `kyutai/tts-voices`
- **Supertonic:** https://github.com/supertone-inc — model downloads on first run (~400 MB)

## Provenance

Rejected alternatives (Nov 7 session): Whisper large-v3 (~3 GB, slower) and Qwen 2.5 7B
(~4.7 GB, overkill for sentence cleanup). The 22.04 → 24.04 upgrade was driven entirely by
glibc and Hex.