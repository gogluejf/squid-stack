# tts-sst

Local speech-to-text dictation stack. No cloud, no API keys — everything runs on this machine.

## The Stack (3 pieces)

| Piece | Role | Model |
|-------|------|-------|
| **Hex** (anomalyco) | Voice dictation app — captures audio, transcribes, pastes text at your cursor | Parakeet v3 (EN/FR, ~274 MB–1 GB, Vulkan iGPU or CPU) |
| **OpenCode V2** (anomalyco) | LLM service that Hex talks to for context-aware text correction/rewriting | — |
| **Ollama** | Local model runtime that serves the correction LLM to OpenCode | qwen3:1.7b (~1.2 GB, CPU) |

## Flow

```
speak → [Hex / Parakeet v3] → raw transcript
      → [OpenCode → Ollama / qwen3:1.7b] → corrected text
      → pasted at cursor (~0.5s ASR + 0.5–1s correction)
```

Plus Hex's own vocabulary list (`hex vocabulary add "Squid-OS" --sounds-like "squid os, skwid os"`) biases transcription toward your terms.

## Requirements

- Ubuntu 24.04 (glibc ≥ 2.36 — **22.04 has 2.35 and won't run Hex**)
- AVX2 CPU ✓ (Ryzen 7 7840U)
- Vulkan iGPU driver ✓ (Radeon 780M) or CPU fallback
- ~4 GiB free RAM for the LLM

## Models

| Model | Size | Runs on | Job |
|-------|------|---------|-----|
| **Parakeet v3 (Unified)** — NVIDIA/Hex default | ~274 MB–1 GB | iGPU via Vulkan (CPU fallback) | Speech-to-text, EN+FR in one model, streams live (~55 ms release-to-text on GPU) |
| **qwen3:1.7b** (Ollama) | ~1.2 GB | CPU | LLM correction pass — fixes ASR mistakes using context (~0.5–1 s per sentence) |

Rejected alternatives (from the Nov 7 session): Whisper large-v3 (~3 GB, slower), Qwen 2.5 7B (~4.7 GB, overkill for sentence cleanup).

## Install

```sh
bash install-hex-stack.sh   # idempotent — skips what's already installed
```

Then manually in Hex: set shortcut (hold Alt), language, add vocabulary terms.

## Notes

- Plan originated in session `2026-11-07_20-18-30-stt`
- OS upgrade decision (22.04 → 24.04 for glibc) in session `2026-11-08_14-50-18-upgrade-linux`
