# squid-stack

Local voice stack — **STT** (speech-to-text) and **TTS** (text-to-speech). No cloud, no API keys — everything runs on this machine.

## STT — Speech to Text (dictation)

Speak → text appears at your cursor.

| Piece | Role | Model |
|-------|------|-------|
| **Hex** (anomalyco) | Voice dictation app — captures audio, transcribes, pastes text | Parakeet v3 (25 EU languages, ~739 MB, Vulkan iGPU or CPU) |
| **OpenCode V2** (anomalyco) | LLM service Hex talks to for context-aware correction | — |
| **Ollama** | Local runtime serving the correction LLM to OpenCode | qwen3:1.7b (~1.2 GB, CPU) |

```
speak → [Hex / Parakeet v3] → raw transcript
      → [OpenCode → Ollama / qwen3:1.7b] → corrected text
      → pasted at cursor (~0.5s ASR + 0.5–1s correction)
```

Plus Hex's vocabulary list (`hex vocabulary add "Squid-OS" --sounds-like "squid os, skwid os"`) biases transcription toward your terms.

## TTS — Text to Speech

Text → natural audio, locally.

| Piece | Role | Model |
|-------|------|-------|
| **Pocket TTS** (Kyutai) | Lightweight TTS app + CLI + local HTTP server — **CPU-only by design**, does NOT use VRAM | default ~85M params; tiny variants down to 1.9M (`english_2m_2026-10`) |

```
text → [pocket-tts / CPU, 2 cores] → wav/mp3 (~200ms to first chunk, ~6x real-time)
```

Quick start:

```bash
uvx pocket-tts generate                                    # zero-install one-shot
uvx pocket-tts generate --text "hello" --voice estelle     # French voice
uvx pocket-tts serve                                       # local HTTP server
# voice cloning: --voice my-recording.wav
```

Languages: EN, FR, DE, PT, IT, ES, NL (+ more planned). Voices catalog on Hugging Face (`kyutai/tts-voices`). Code MIT, weights CC-BY-4.0.

## Models Summary

| Model | Direction | Size | Runs on | Job |
|-------|-----------|------|---------|-----|
| **Parakeet v3** (25 European languages) | ~739 MB | iGPU via Vulkan (CPU fallback) | Speech-to-text, EN+FR auto-detected per utterance, streams live. NOT "Unified English" (that one is EN-only) |
| **qwen3:1.7b** (Ollama) | STT | ~1.2 GB | CPU | LLM correction of transcripts |
| **Pocket TTS** (default / 2M–85M) | TTS | ~0.1–0.5 GB | CPU only (2 cores) | Text-to-speech, 7+ languages, voice cloning |

Rejected alternatives (Nov 7 session): Whisper large-v3 (~3 GB, slower), Qwen 2.5 7B (~4.7 GB, overkill for sentence cleanup).

## Requirements

- Ubuntu 24.04 (glibc ≥ 2.36 — **22.04 has 2.35 and won't run Hex**)
- AVX2 CPU ✓ (Ryzen 7 7840U)
- Vulkan iGPU driver ✓ (Radeon 780M) — used by STT only; TTS stays on CPU
- Python 3.10–3.14 + PyTorch 2.5+ (CPU build) for Pocket TTS
- ~4 GiB free RAM for the LLM

## Install

```sh
bash squid-stack.sh   # STT stack — idempotent, skips what's installed
uvx pocket-tts generate     # TTS — nothing to install, uv handles it
```

Then manually in Hex: set shortcut (hold Alt), language, add vocabulary terms.

## Links

- **Hex:** https://github.com/anomalyco/hex (local voice dictation, by anomalyco)
- **OpenCode:** https://github.com/anomalyco/opencode
- **Ollama:** https://ollama.com · model: `qwen3:1.7b`
- **Pocket TTS:** https://github.com/kyutai-labs/pocket-tts · blog: kyutai.org/blog/2026-05-04-pocket-tts-multilingual

## Notes

- STT plan originated in session `2026-11-07_20-18-30-stt`
- OS upgrade decision (22.04 → 24.04 for glibc) in session `2026-11-08_14-50-18-upgrade-linux`
- Pocket TTS: https://github.com/kyutai-labs/pocket-tts · blog: kyutai.org/blog/2026-05-04-pocket-tts-multilingual

### Hex Sponge SQUID delivery — launch when Squid is absent

When no live `squid-os` TUI instance is discovered, the sponge does not send
blind: it takes a per-user flock (`tui-launch.lock` in the squid-os runtime
dir), rechecks for live instances under the lock (two simultaneous senders
therefore launch exactly one terminal), then spawns the configured terminal
argv detached running `squid-os tui --input-instance <fresh-uuid>` — no
transcript in argv, no `run`/prompt prefill, standard auth/configuration
inherited. Readiness is proven by a real `input status` roundtrip against the
new instance (socket publication alone is not enough), polled with bounded
backoff until `READY_TIMEOUT` (15 s). The session identity captured at
readiness is revalidated before submit; a changed session rejects visibly
rather than rerouting. Any launch failure or timeout keeps the original UUID
and transcript in the outbox (`~/.local/state/squid-tray/squid-outbox.jsonl`)
with a visible error badge. The terminal argv is configurable via the
`SQUID_OS_TERMINAL` environment variable (shell-style string); the binary
resolves via `SQUID_OS_BIN` / PATH / the known source build.

## Squid Tray — voice-to-Squid delivery (squid-tray/)

Hold **Ctrl+Shift+Space** to dictate into a floating sponge card; on release
the transcript is delivered to a running `squid-os` TUI's input queue. This is
a separate stack from the STT/TTS pieces above — it captures with Hex and
delivers through the `squid-os input` gateway (never X key events).

### Modes

The top-bar tray icon (right-click menu) and the `squid-tray-toggle` CLI both
drive a single mode file, `~/.config/squid-tray/mode`:

| Mode | Behaviour |
|------|-----------|
| `off`   | Sponge inert — the chord does nothing. |
| `enter` | Legacy daemon presses **Enter** after each dictation (no Squid delivery). |
| `squid` | Sponge soaks Hex's paste and delivers the transcript to Squid-OS's queue. |

`squid-tray-toggle [off\|enter\|squid\|status\|delay <ms>]` sets/reads the mode
without restarting anything. The legacy `enabled` file is kept in sync only so
old tooling keeps working; the mode file is the source of truth.

### Delivery states

Each capture gets a stable request id and a badge that walks through:
`Transcribing… → Sending… → Queued` (or a visible `Failed: …`). The outbox
records the final state per entry:

- `queued` — gateway acknowledged admission (accepted/pending/injected/paused).
- `rejected:<code>` — permanent rejection (e.g. `queue_full`, `ambiguous_target`,
  `launch_timeout`, `session_changed`). Never auto-retried.
- `uncertain` — retries exhausted and no confirmed receipt; kept for review.
- `mode-changed` — mode left `squid` mid-capture; transcript kept, not sent.
- Legacy statuses (`x-events-sent`, `pending-squid-delivery`) belong to the old
  xdotool prototype and pass through the outbox byte-for-byte, untouched.

Uncertain sends retry up to 3× with the **same** id (server-side dedup keeps
them unique), then query the receipt once before giving up. A permanent
rejection is final — querying it could resurrect a discarded entry as accepted.

### Outbox location & manual review

Outbox: `~/.local/state/squid-tray/squid-outbox.jsonl` (created `0600`). Entries
are appended before any send (a crash never loses a capture) and updated in
place by request id; nothing is ever deleted. **Legacy entries require manual
review** — they have no stable id/receipt and are never replayed automatically.
To inspect: `cat ~/.local/state/squid-tray/squid-outbox.jsonl`.

### Environment overrides

- `SQUID_OS_BIN` — explicit path to the `squid-os` binary (else PATH, else the
  known source build `/home/goglue/src/squid-os/bin/squid-os`).
- `SQUID_OS_TERMINAL` — shell-style argv prefix for the launch-when-absent
  terminal (else the first of `x-terminal-emulator`, `gnome-terminal`,
  `xfce4-terminal`, `konsole`, `xterm` found on PATH).
- `SQUID_RUNTIME_DIR` — override the runtime dir where `<instance>.sock` files
  live (default `$XDG_RUNTIME_DIR/squid-os`, fallback `~/.run/squid-os`).

### Install

```sh
bash squid-tray/install.sh   # dependency checks BEFORE deploy; no sudo; deploys squid_client.py
```

Checks python3, the `hex` CLI, the `squid-os` binary, and a terminal candidate
before deploying anything; fails loudly if a hard dependency is missing. It
deploys the scripts + icons + systemd user units and explicitly restarts the
services (user-level only — no silent sudo). `python3-xlib` is optional-checked
with an explicit install command (the script will not run sudo for you).

### Running the tests

```sh
cd squid-stack && python3 -m unittest discover -s squid-tray -p "test_*.py"
```

Headless-safe: no paid model calls, no live keystroke injection, no GTK. The
integration suite drives the real `DeliveryController` + `squid_client` against
a fake `squid-os` CLI subprocess shim and real Unix sockets in a temp runtime
dir, covering the capture-to-queue happy path and every error path (uncertain→
retry→receipt, permanent rejection, ambiguous multi-instance, zero-instance→
launch→ready→send, launch timeout, session mismatch, outbox persistence/perms).

### Known limitations

- Two live TUI instances → delivery refuses (`ambiguous_target`) rather than
  guessing a window; pick one explicitly.
- Launch-when-absent opens a real terminal; readiness is capped at 15 s.
- Legacy xdotool outbox entries are preserved but never replayed.
- The sponge needs a graphical session (X11) and `python3-xlib`.

### Manual acceptance checklist (real-TUI items that can't be automated)

Run these by hand against a live `squid-os` TUI; none are covered by the
automated suite:

- [ ] Editor focus and clipboard are unchanged after a SQUID capture/delivery.
- [ ] A real TUI receives the message while it is streaming a response.
- [ ] A real TUI receives the message while it is executing a tool.
- [ ] Batched captures show correct counters and preserve ordering.
- [ ] An approval-pending TUI accepts the queued message without dropping it.
- [ ] With two live instances, delivery refuses visibly (no guessed target).
- [ ] Restart/retry: a failed capture stays in the outbox and can be re-sent.
- [ ] Queue persists across a TUI restart (entries survive, ids stay stable).
