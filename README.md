# stt-tts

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
bash install-hex-stack.sh   # STT stack — idempotent, skips what's installed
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
and transcript in the outbox (`~/.local/state/hex-enter/squid-outbox.jsonl`)
with a visible error badge. The terminal argv is configurable via the
`SQUID_OS_TERMINAL` environment variable (shell-style string); the binary
resolves via `SQUID_OS_BIN` / PATH / the known source build.
