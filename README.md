# squid-stack

**Your voice, your files, and your media are first-class inputs to your OS.** squid-stack is the
input companion for [Squid-OS](https://github.com/gogluejf/squid-os) — hold a hotkey, speak, and
command your entire machine without ever leaving what you're doing, or attach a file or draw on an
image and let the same pipeline carry it in. Paired with **[os-voice](https://github.com/gogluejf/squid-os/tree/master/defaultconfig/skills/os-voice)** on the Squid-OS side, the
loop closes: you talk, the harness acts, and it talks back.

No cloud. No API keys. No accounts. Every byte of speech, file, and image is captured, transcribed,
synthesized and reasoned about on your own hardware, under systemd, surviving reboots.

What makes it more than a dictation script is the loop it closes. Speech becomes text, text
becomes an instruction to the OS, the OS acts, and the result is spoken back — with the same
pipeline reachable three ways (keyboard hotkey, HTTP/WebSocket control API, streamed audio) and
never duplicated between them.

## Pairs with Squid Panel

Squid-stack works best with [Squid Panel](https://github.com/gogluejf/squid-panel) — its remote front end. The Panel is the eyes: it shows what the harness is doing live and lets you answer from a browser tab. Squid-stack is the voice and the way in — mic captures, typed messages, file uploads and drawn regions flow through the gateway, and speech back rides the same tee. On the desktop alone, squid-stack is a hotkey dictation loop; with the Panel, it becomes a phone-first control surface for a remote machine.

## Architecture

![Squid-Stack Flow](docs/squid-stack-flow.svg)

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
  control channel, so a phone or a remote client is just another client.
- **Headless and reboot-safe.** Every piece is a systemd unit. No interactive setup after install.

## Components

| Component | Folder | Role |
|-----------|--------|------|
| **Hex** | — | STT engine (external). Parakeet v3, 25 EU languages, Vulkan iGPU. |
| **OpenCode + Ollama** | `systemd/` | Context-aware transcript correction. qwen3:1.7b on CPU. |
| **squid-tts** | `squid-tts/` | TTS server. EN+FR resident in RAM, auto language detect, pluggable backend. → [its README](squid-tts/README.md) |
| **squid-gateway** | `squid-gateway/` | Control plane: HTTP + WebSocket, streamed audio, TTS tee. → [its DESIGN.md](squid-gateway/DESIGN.md) |
| **squid-sponge** | `squid-sponge/` | Desktop skin — hotkey capture and delivery. The proven path the others reuse. |
| **hex-enter** | `hex-enter/` | Small daemon: presses Enter after each Hex dictation. |
| **squid-tray** | `squid-tray/` | Top-bar icon; toggles the services above. |

Two rules keep this from sprawling. The gateway is a **thin orchestrator** — it moves bytes and
calls engines, it never does audio math. And capture/delivery logic lives in exactly one place;
sponge and the gateway are skins over it.

## Surfaces

**Desktop** — hold **Ctrl+Shift+Super** (squid-sponge's default chord, hot-reloadable via
`~/.config/squid-sponge/hotkey`), speak, release. The transcript is delivered to the live TUI.
`squid-tray` switches the desktop mode from the top bar: OFF / ENTER (hex-enter fires the
confirming Enter after each dictation) / SQUID (sponge).

**Server / remote** — the gateway on `:8820`:

```
POST /start · /stop          drive live-mic dictation (Hex dictation start / stop --print)
GET  /status · /health       capture state and readiness
POST /tee                    listen-check + announce TTS to open WS clients
POST /audio · /audio-end     TTS-out relay: squid-tts-say forwards PCM chunks
                             to WS listeners, then signals tts_done
POST /uploads                store an attachment file (X-Upload-Id + X-Filename)
DELETE /uploads/<uid>        remove a stored attachment
POST /message                typed text → delivery, no Hex/WAV
                             (attachments + optional region; source='panel';
                              when='step' | 'turn', default 'step')
POST /outbox/purge           drop terminal outbox entries (dry_run / older_than)
WS   /ws                     {"cmd":"start"|"stop"|"status"|"speak"
                             |"stream_start"|"stream_stop"|"stream_status"}
                             binary frames = streamed mic PCM (48 kHz s16le)
```

Streamed mic audio (WS binary frames) is accumulated into a WAV and transcribed by
squid-core's `hex transcribe` — the gateway deliberately calls no STT or delivery code
of its own; both live in squid-core, shared with squid-sponge.

**Attachments and regions** — the same two payloads ride on `/message` and on WS
`stream_stop`. Files are uploaded first, then referenced by id; regions ride inline.
A **region** is an identified part of an image that already exists on the host machine —
drawn in the Panel ([squid-panel](https://github.com/gogluejf/squid-panel)) over a displayed
image, sent as freehand strokes in normalized coordinates, not an uploaded file.

```
POST /uploads   raw bytes, headers: X-Upload-Id: <uid>, X-Filename: <name>  (max 10 MB)
POST /message   {"text": "...", "attachments": ["<uid>", ...],
                 "region": {"path": "/abs/path.png",
                            "strokes": [{"id": 0, "width": 0.045,
                                         "points": [{"x": 0.1, "y": 0.1}, ...]}]},
                 "instance": "<tui-id>"}          # instance optional
WS  stream_stop  {"cmd": "stream_stop", "attachments": ["<uid>", ...],
                  "region": { ... same shape ... }, "instance": "<tui-id>"}
```

`when` picks the Squid-OS queue boundary: `step` (default) steers the current
turn; `turn` waits for it to end. Panel answers use `turn` via the spec
server's `/answer`, which forwards to this endpoint instead of shelling out.

`attachments` lists only upload ids for *this* capture (missing ids are skipped, never
swept from the store). Delivered files are moved to `~/.local/state/squid-gateway/consumed/`
and appended as ` ; Attachments: @file:<path>` on the last line. A `region` is validated
in squid-core (non-empty `path` + ≥1 stroke with ≥2 points); invalid ones are dropped,
never block delivery. Valid ones are appended as ` ; Region: {…}` (compact JSON) on the
last line — strokes only, normalized coordinates; the consumer reads the image's
dimensions from `path` and rasterizes the strokes itself.

**Speaking** — `squid-tts-say "bonjour"` on a laptop, or let the gateway tee it out to
connected listeners.

## TTS backends

The server picks a provider from `~/.config/squid-tts/settings.json`. **Supertonic 3** is the
default: one multilingual ONNX model, 44.1 kHz, built-in voices M1–M5 / F1–F5. **Pocket** (Kyutai)
is the alternative: CPU-only, ~85M params, no VRAM. Both stream chunked WAV, so audio starts
while synthesis continues.

## Install

```sh
bash squid-stack.sh          # STT stack — idempotent, skips what's installed
bash squid-tts/install.sh    # TTS server (default backend: supertonic)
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
- `squid-core` is now implemented; a remote Android/phone client is still design-stage.
- The gateway binds `0.0.0.0` by default (`SQUID_GATEWAY_HOST`); reach it over Tailscale, not the open internet.

## Links

- **Hex:** https://github.com/anomalyco/hex · **OpenCode:** https://github.com/anomalyco/opencode
- **Ollama:** https://ollama.com (`qwen3:1.7b`)
- **Pocket TTS:** https://github.com/kyutai-labs/pocket-tts · voices: `kyutai/tts-voices`
- **Supertonic:** https://github.com/supertone-inc — model downloads on first run (~400 MB)

## Provenance

Rejected alternatives (Nov 7 session): Whisper large-v3 (~3 GB, slower) and Qwen 2.5 7B
(~4.7 GB, overkill for sentence cleanup). The 22.04 → 24.04 upgrade was driven entirely by
glibc and Hex.

## License

[MITNC-1.1](LICENSE) — MIT + No Capture, see
[the-shop/mitnc](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE).

## Trademarks

See [TRADEMARKS.md](TRADEMARKS.md) — the "Squid" / "Squid Stack" name and
logo are trademarks of Jean-Francois Rene. MITNC-1.1 does not grant
permission to use the name or logo for forks, commercial products, or
redistributed products without prior written permission.