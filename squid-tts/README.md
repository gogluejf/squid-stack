# squid-tts — local multilingual TTS server

One systemd service, both languages resident in RAM. Built on
[Kyutai Pocket TTS](https://github.com/kyutai-labs/pocket-tts) (CPU-only,
no cloud, no API keys). Part of the [squid-stack](../README.md) family.

```
client (curl / sponge / future Squid-OS module)
   │  POST /tts {text, language:"auto", voice?}
   ▼
squid_tts_server.py            ← OUR code · systemd: squid-tts · 127.0.0.1:8811
   │  • loads english + french models ONCE at boot (~0.6 s warm)
   │  • auto-detects FR/EN from text (deterministic scorer)
   │  • caches voice states per (language, voice)
   ▼
pocket_tts library (uv tool env) → flow LM → Mimi decoder → audio chunks
   ▼
chunked WAV stream back (play live OR save to file — same bytes)
```

## ⚠️ The one rule that matters

**Voices are passed as bare catalog NAMES — never resolved `hf://` paths.**

```python
model.get_state_for_audio_prompt("estelle")        # ✅ correct
model.get_state_for_audio_prompt(get_predefined_voice("english", "estelle"))  # ❌ GIBBERISH
```

Passing a pre-resolved `hf://…embeddings/<name>.safetensors` string yields a
*degraded* voice state that EOS-outs after one phrase (audio comes out as
scary noise or truncates to ~3 s). Discovered 2026-11-17; it cost an evening.
If you ever "refactor" `resolve_voice`, keep names verbatim for catalog voices.
Local `.wav` files (custom cloning) ARE passed as paths — that form is what
cloning expects, and it requires HF auth (`uvx hf auth login`).

## API (loopback only, no auth)

| Endpoint | Purpose |
|---|---|
| `POST /tts` | Synthesize. Body: `{"text","language":"auto\|english\|french","voice"?}` → **streaming** `audio/wav` (chunked). Headers: `X-Tts-Language`, `X-Tts-Detected`. |
| `GET /tts?text=..&language=auto&voice=..` | Same, shell-friendly. |
| `POST /detect` | `{"text"}` → `{"language":"fr\|en\|null","scores":{...}}` |
| `GET /health` | Readiness per language + defaults. |
| `GET /voices` | Per-language default voices + full catalog. |

Save-to-file needs no special mode — the stream IS the file:

```bash
curl -sX POST localhost:8811/tts -d '{"text":"bonjour","language":"auto"}' \
     -o out.wav
# play live instead:
curl -sX POST localhost:8811/tts -d '{...}' | aplay -r 24000 -f S16_LE -c 1
```

## Language detection

Deterministic 2-language scorer in `detect_language()` (same text → same
answer, no model): function-word lists (backbone) + accents & apostrophe
elision (+2, decisively French) + `-ing/-ed` morphology (+2, English).
Winner must lead by ≥2 points, else `null` → falls back to
`--default-language` (default: english). Tests: `test_detect.py`
(seeded with real session dictations). Extend the word lists when you hear
a misfire — they're plain sets at the top of the file.

## Voices

Per-language defaults: **anna (EN)**, **estelle (FR)** — estelle is
French-native so auto-detected French never gets an English accent. Catalog
(26 voices) includes other FR-native options: `cosette`, `marius`.
Cross-language cloning works but carries the source accent (jane→FR =
English accent; bill_boerst→FR = bad). Custom voice: drop a clean `.wav`
in `voices/` and pass its stem.

## Layout

```
squid-tts/
├── install.sh             # idempotent setup: uv/pip install (CPU torch index),
│                          #   voices, unit deploy (renders __TTS_PY__), enable,
│                          #   background weight preload, smoke tests. No sudo.
├── squid_tts_server.py    # the server (this README describes it)
├── squid-tts.service      # unit template; ExecStart interpreter rendered at install
├── test_detect.py         # detector tests (pure python, no pocket-tts needed)
├── examples/
│   ├── save_wav.py        # synthesize → valid WAV file (stock writer)
│   └── stream_play.py     # synthesize → aplay live, first audio <0.5 s
└── voices/                # optional custom .wav reference samples
```

Run examples with the pocket-tts interpreter:
`~/.local/share/uv/tools/pocket-tts/bin/python examples/stream_play.py "bonjour"`

## Ops

```bash
systemctl --user status squid-tts          # running?
journalctl --user -u squid-tts -n 30       # logs
curl -s localhost:8811/health              # readiness
bash install.sh                            # reinstall/update (idempotent)
```

Boots with the machine (user linger is enabled). Models load from the
Hugging Face cache at every start (~0.6 s warm); weights download exactly
once, ever (~700 MB total for EN+FR). Deleting `~/.cache/huggingface`
forces a re-download.

## Performance (measured, this laptop — CPU only, 2 cores)

- Short phrase (3.3 s audio): ~1× real-time (overhead-dominated)
- Long poem (24.5 s audio): ~1.9× real-time
- Streaming: first chunk ~0.2 s after request; generation runs ahead of playback
- GPU: not worth it (85M params, AMD iGPU) — see session notes if curious
