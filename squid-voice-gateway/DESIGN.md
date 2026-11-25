# squid-voice-gateway — design

Status: designed, not implemented. 2026-11-21.
Location: squid-stack repository; new service folder `squid-voice-gateway/`, new shared lib `voice-core/`.
Relationship to `squid-companion/DESIGN.md` (2026-11-17): **supersedes its transport layer.** The companion's capture-coordinator rules (ownership, leases, idempotency, security) are folded in as this gateway's protocol spec. Watch/phone/laptop become just clients of one gateway. No separate bridge project.

## Goal

One headless voice box on a server (or the laptop itself): remote speech IN, local voice OUT, full remote control — no UI, no 8 billion services.

```
remote client ──▶ voice-gateway ──▶ Hex (STT) ──▶ Squid-OS input gateway
      ▲                                        text
      └──────────── squid-tts (TTS, tee'd) ◀───┘
```

Three existing units stay (`hex.service`, `squid-tts.service`, `squid-sponge.service`); exactly ONE new unit is added: `squid-voice-gateway.service`.

## Non-negotiables

- **Thin orchestrator, never an audio processor.** The gateway moves bytes between endpoints and calls two engines. No DSP, no resampling, no mixing inside it. The moment it does audio math, it becomes the monster service.
- **No duplicated pipeline.** Hex capture + Squid-OS delivery live in exactly one place (`voice-core`). Sponge and gateway are thin skins. Divergent delivery logic = lost or double-delivered transcripts.
- **Sponge keeps working unchanged** on the desktop. The gateway is its server twin, not a replacement. Same delivery semantics, different trigger (network vs keyboard), different mic (virtual vs physical).
- **Loopback/tailnet only.** Nothing binds wide open. Tailscale is the exposure story; tokens are the identity story.

## Architecture

```
squid-stack/
├── voice-core/                  ← NEW shared library (pip-installable, no squid- prefix)
│   ├── hex_capture.py           ← hex dictation start/stop --print, transcript handling
│   ├── delivery.py              ← from squid_client.py: gateway delivery, outbox, retry rules
│   ├── coordinator.py           ← capture ownership state machine (from companion design)
│   └── config.py                ← mode files, hot-reload pattern
│
├── squid-sponge/                ← desktop skin (exists, refactored to import voice-core)
│   └── main.py                  ← X11 chord poll + GTK tray → calls voice-core
│
├── squid-voice-gateway/         ← NEW server skin
│   ├── squid_voice_gateway.py   ← WS listener + PipeWire link + TTS tee + control channel
│   ├── install.sh
│   └── squid-voice-gateway.service
│
└── squid-tts/                   ← exists, untouched except optional route field
```

### Process inventory (final)

| Unit | What | New? |
|---|---|---|
| `hex.service` (`hex service`) | STT engine, headless mode | exists |
| `squid-tts.service` | TTS engine (Pocket default, Supertonic alt) | exists |
| `squid-sponge.service` | desktop hotkey path | exists, refactored onto voice-core |
| `squid-voice-gateway.service` | the server bridge | **the only new one** |

Why squid-tts stays a separate service: heavy (models resident in RAM), useful standalone, loopback HTTP is free. The gateway talks to it over `127.0.0.1:8811`; if that's down, TTS routes degrade to an error event, STT still works.

## Audio in — the virtual mic path

Hex has no "ingest this stream" API, but `hex devices` enumerates ALL ALSA/PipeWire capture sources. So:

1. Gateway creates/links a **PipeWire virtual source** (null sink ↔ virtual source via `pw-link`, or in-process PipeWire client).
2. One-time setup: Hex's microphone setting points at the virtual source (`~/.local/share/hex/settings.json`). Sponge already detects this case ("Voice glow unavailable: Hex uses a custom microphone") — same detection lives in voice-core.
3. Remote PCM arrives over WS → gateway pipes it into the virtual source → `hex dictation start/stop --print` transcribes it like a real mic.

Batch fallback: `hex transcribe file.wav --json` for chunk-based clients that prefer file semantics. Stateless, scriptable, per-call model/language. Not the primary path, always available.

Chunking rule: the ingest side decides stop boundaries (silence detection or fixed windows). `dictation stop --print` waits for full transcription of what was captured — the gateway must not call stop mid-word.

## Audio out — TTS routing

squid-tts already streams PCM chunks over HTTP (`POST /tts`, chunked response, handles client disconnect). Routing is a list of sinks:

```
route: speaker    → [local_player]
route: remote     → [remote_session]
route: both       → [local_player, remote_session]
```

- **Setting level**: `route:` key in `~/.config/squid-voice-gateway/settings.json`, hot-reloaded (same pattern as sponge's hotkey file).
- **Per-call override**: optional `"route"` field in the `/tts` JSON.
- **Per-client policy**: a client's allowed routes come from its token entry (see auth). A `remote`-only client can never force `speaker`.
- **Guard rail**: route includes `remote` but no listener registered → fall back to local + log. TTS never silently dies.
- **Format**: raw PCM from the backend (Pocket rate / Supertonic 44100). For the network leg, wrap in Opus-over-WS for low latency; WAV-over-WS acceptable for v1 between machines we control.
- **Interruption**: remote drops mid-stream → stop the tee, keep local playback. Mirrors squid-tts's existing "client stopped listening" handling.

## Protocol — one WebSocket per client

Multiplexed: binary frames = audio, text frames = JSON control/events.

```
client ────────────────────────▶ gateway
  up:   audio frames (speech PCM/Opus)
  up:   {"cmd":"start"}  {"cmd":"stop"}  {"cmd":"cancel"}
  up:   {"cmd":"tts","text":"...","route":"remote"}
  up:   {"cmd":"set_route","route":"both"}
  up:   {"cmd":"status"}
  down: audio frames (TTS)
  down: {"event":"transcript","text":"what you said","receipt":"..."}
  down: {"event":"tts_start","text":"..."} / {"event":"tts_done"}
  down: {"event":"state","capture":"recording|transcribing|idle", ...}
```

The socket being open IS the "remote is listening" registration. App killed → disconnect → tee stops, lease expires.

### Capture ownership (folded in from companion design)

- Coordinator state machine in voice-core: `idle → starting → recording → stopping → transcribing → submitting → accepted/error`; cancel explicit. Serialized transitions.
- **One recording at a time per Hex instance.** Second controller gets `busy`. Hex's own recording lock is the backstop — sponge hotkey and phone triggering simultaneously serialize correctly by construction.
- **Lease**: proposed 5 s, renewed 1 s while held, LAPTOP monotonic time. Expiry during recording → CANCEL and discard; never auto-submit partial speech. Max recording 120 s configurable.
- **Idempotency**: every command carries `capture_id` + `command_id` + sequence. Duplicate command returns existing result; changed payload with same ID rejects. Stop/cancel before start leaves a short-lived tombstone so a late start cannot begin recording.
- **No auto-resume**: process restart or reconnect never restarts mic capture. Reconcile ownership conservatively; never cancel a possibly-unrelated native recording based on stale state alone.
- **Mode authority**: tray/mode file stays king. OFF/ENTER reject remote capture with a clear reason; leaving SQUID cancels an active remote capture without submission. Remote commands never change mode or authorize tools.

### Delivery (shared, single implementation)

From sponge's `squid_client.py`, verbatim semantics: application receipt proves admission; failed/uncertain deliveries go to the private outbox; legacy x-event statuses are never replayed; retryable statuses reuse the same ID (server-side dedup). Phone/watch/remote do NOT store transcripts by default; acks carry state/IDs only. Do not log words or bearer tokens.

## Auth & exposure

- **Transport**: Tailscale only. Gateway binds tailnet interface (or loopback + Tailscale Serve). Never 0.0.0.0, never Funnel, no plaintext fallback.
- **Identity**: per-client bearer tokens in `~/.config/squid-voice-gateway/clients.json`:

```json
{
  "android-companion": { "token": "<64-char>", "routes": ["remote"], "created": "2026-11-21" },
  "laptop-sponge":     { "token": "...",      "routes": ["speaker"] }
}
```

- CLI: `squid-voice-gateway client add <name>`, `client revoke <name>` — hot-reloaded, instant kill, no restart.
- Capability = f(client): token determines allowed routes and (later) allowed ops. Allowlisted operations only, strict sizes/deadlines/rate limits, no shell execution, no arbitrary prompt endpoint.
- **Later, if wanted**: Tailscale node identity (source IP → device allowlist) augments/replaces tokens. Zero extra infra.
- **Never needed**: public endpoints, TLS termination ceremony beyond Tailscale, OAuth.

## Android companion (client, not a project)

The companion becomes a thin client of the gateway — no separate bridge, no duplicate coordinator:

- Phone app (Kotlin): mic capture (AudioRecord) → Opus/PCM over WSS to `gateway@tailnet-ip`; playback of teed TTS on the same socket; push-to-talk or silence-detected chunks.
- Watch (optional, later): hold-to-talk button that sends `start`/`stop` through the phone relay (Wear Data Layer) — the watch is a remote control, not an audio path. Companion doc's presentation-session rules (foreground service, haptics, lease UX) apply to the app, unchanged.
- Latency targets (measure, don't promise): start ACK p95 ≤ 500 ms, stop-control ACK p95 ≤ 500 ms warm; transcription measured separately (model-dependent).

## Failure behavior

| Failure | Behavior |
|---|---|
| Hex not running / busy | `error` event with reason; capture not started; no retry storm |
| No speech heard (`stop --print` exit 4) | Normal empty outcome, `transcript` event with empty text; not an error |
| squid-tts down | TTS routes → error event; STT unaffected |
| Remote disconnect mid-recording | Lease expiry → cancel + discard; notify on reconnect |
| Remote disconnect mid-TTS | Stop tee, keep other sinks |
| Squid-OS delivery uncertain | Outbox retains transcript; manual review; never auto-replay legacy statuses |
| Mode left SQUID mid-capture | Cancel owned capture, no submission |
| Gateway restart | No auto-resume of capture; reconcile known IDs conservatively |

## Repository & deployment

```
squid-voice-gateway/
  DESIGN.md
  squid_voice_gateway.py
  install.sh               ← checks deps: hex, pipewire, tailscale, squid-tts reachable
  squid-voice-gateway.service
voice-core/
  pyproject.toml
  voice_core/...
  tests/                   ← fake-hex-CLI tests first (no mic, no display)
```

- `install.sh` reports missing prerequisites (hex, PipeWire, Tailscale, squid-tts health) and never silently sudo-installs or exposes ports.
- voice-core installs locally (`pip install ../voice-core` or uv workspace). Sponge's systemd unit gains the dependency; behavior unchanged.
- Tests: fake-hex-CLI harness covers coordinator states, idempotency, lease expiry, outbox semantics BEFORE any real-device work. Real-device pass (phone over Tailscale, screen off) is the final gate, per companion doc.

## Implementation sequence / stop gates

1. **voice-core extraction** — sponge runs on it, zero behavior change, fake-CLI tests green. Gate: sponge dictation works identically after refactor.
2. **Gateway skeleton** — WS listener, token auth, control channel, coordinator wired to fake Hex. Gate: two fake clients, one wins the lock, the other gets `busy`; idempotency holds.
3. **Virtual-mic path** — PipeWire link + Hex pointed at virtual source; real audio in, real transcript out, delivered to Squid-OS. Gate: speak into a test client → receipt in Squid-OS; sponge still works in parallel.
4. **TTS routing** — tee to remote, routes setting + per-client policy, guard rails. Gate: `both`/`remote`/`speaker` all verified; dropped remote doesn't kill local.
5. **Android client spike** — phone app over Tailscale, screen-off relay, latency measurement. Gate: repeated real-device testing passes (companion doc matrix).

Commits: none without explicit user instruction, per standing rule.
