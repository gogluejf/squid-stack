# EPIC: Squid Voice Gateway — headless remote voice box for Squid-OS
Why: Today voice control of Squid-OS is desktop-only: sponge needs X11 hotkey + physical mic, and squid-tts output only plays locally. We want a server-side voice bridge: remote audio in via Hex (virtual PipeWire mic), transcripts delivered to Squid-OS through the existing gateway, TTS tee'd back to remote listeners, full remote control over one authenticated WebSocket — with zero duplicated pipeline code.
Outcomes: One new systemd unit (squid-voice-gateway) alongside the three existing ones; shared voice-core lib used by both sponge and gateway; remote clients (Android first) can dictate into and hear from Squid-OS over Tailscale; per-client token auth with route policy; capture ownership, leases and idempotency inherited from the companion design.

## MILESTONE: 1 - Voice Core Library
Pattern: Shared Kernel, Port & Adapter
Objective: Extract Hex capture, Squid-OS delivery, and the capture coordinator out of sponge into a pip-installable voice-core package. Sponge becomes a thin skin over it with zero behavior change.
Success: Sponge dictation works identically after the refactor; all coordinator/delivery semantics covered by fake-hex-CLI tests that run without a mic or display.
Diagram: graph TD
  A[squid-sponge main.py] --> B[voice-core]
  C[squid-voice-gateway] --> B
  B --> D[hex_capture — hex CLI adapter]
  B --> E[delivery — Squid-OS gateway + outbox]
  B --> F[coordinator — ownership state machine]
  B --> G[config — mode files, hot-reload]
  D --> H[(Hex CLI)]
  E --> I[(Squid-OS input gateway)]

### TASK: 1.1 - Scaffold voice-core package and move delivery + config
Type: refactor
What: Create voice-core/ as an installable local package; move squid_client.py delivery logic (receipts, outbox, retryable statuses, legacy-status never-replay) and sponge's hotkey/mode-file hot-reload into it.
Why: Delivery semantics must live in exactly one place — divergence between sponge and gateway means lost or double-delivered transcripts.
Files: + voice-core/pyproject.toml
Files: + voice-core/voice_core/delivery.py
Files: + voice-core/voice_core/config.py
Files: ~ squid-sponge/squid_client.py
Snippet: # voice_core/delivery.py\nclass Delivery:\n    # owns: request ids, outbox jsonl, receipt checking\n    def deliver(self, transcript: str, request_id: str) -> Receipt: ...\n    # RETRYABLE = {'sending', 'uncertain'}  # same id, server dedup\n    # LEGACY never replayed — manual review only\n# voice_core/config.py\ndef load_hot_reloaded(path: Path, parser) -> value: ...  # sponge hotkey pattern
Acceptance: pip install -e voice-core succeeds from a clean venv
Acceptance: Outbox/receipt/retry behavior is byte-identical to current sponge (existing sponge tests pass against the moved code)
Acceptance: No delivery logic remains duplicated in squid-sponge/
Verification: cd voice-core && python -m pytest
Verification: grep -rn 'outbox' squid-sponge/*.py | wc -l  # expect 0 ownership of outbox there

### TASK: 1.2 - Extract Hex capture adapter with fake-CLI test harness
Type: refactor
What: Move hex dictation start/stop/cancel handling (stop --print transcript, exit-4 no-speech, stop-timeout ceiling, custom-mic detection) from squid_sponge.py into voice_core.hex_capture behind an injectable runner.
Why: Both skins need identical Hex behavior; the fake-CLI harness makes coordinator logic testable without a mic, display, or running Hex.
Files: + voice-core/voice_core/hex_capture.py
Files: + voice-core/tests/fake_hex.py
Snippet: # voice_core/hex_capture.py\nclass HexCapture:\n    def __init__(self, runner=subprocess.run): ...  # injectable for tests\n    def start(self, raw: bool = False) -> None: ...\n    def stop_and_transcribe(self) -> Transcript: ...   # text + empty flag (exit 4)\n    def cancel(self) -> None: ...\n    def uses_custom_microphone(self) -> bool: ...      # hex settings.json check\n# tests/fake_hex.py — scripted hex responses, records calls
Acceptance: No-speech (exit 4) is a normal empty Transcript, not an exception
Acceptance: Stop round-trip respects the short fire-and-forget timeout ceiling even when the CLI wedges
Acceptance: All existing sponge hex-interaction paths are covered by fake-CLI tests
Verification: cd voice-core && python -m pytest tests/test_hex_capture.py

### TASK: 1.3 - Capture coordinator state machine with leases and idempotency
Type: feature
What: Implement voice_core.coordinator: idle→starting→recording→stopping→transcribing→submitting→accepted/error, one capture at a time (busy to others), 5s lease renewed 1s on host monotonic time, command_id/capture_id idempotency with tombstones.
Why: This is the companion design's ownership contract folded into the shared core — it is what lets sponge hotkey and remote clients coexist without double recordings or partial-speech submissions.
Files: + voice-core/voice_core/coordinator.py
Files: + voice-core/tests/test_coordinator.py
Snippet: # voice_core/coordinator.py\nclass Coordinator:\n    def submit(self, cmd: Command) -> Result: ...   # start/stop/cancel, idempotent\n    # states serialized; second controller gets busy\n    # lease expiry during recording → cancel + discard, never auto-submit\n    # stop/cancel before start → short-lived tombstone blocks late start\n    # mode left SQUID mid-capture → cancel owned capture, no submission\n@dataclass\nclass Command:\n    version: int; op: str; device_id: str\n    capture_id: str; command_id: str; sequence: int
Acceptance: Duplicate command returns existing result; changed payload with same ID rejects
Acceptance: Lease expiry discards audio and never submits partial speech
Acceptance: Two concurrent controllers: exactly one records, other receives busy
Acceptance: Restart does not resume any capture; reconciliation is conservative
Verification: cd voice-core && python -m pytest tests/test_coordinator.py

### TASK: 1.4 - Re-skin sponge onto voice-core with zero behavior change
Type: refactor
What: Rewrite squid_sponge.py as a thin trigger: X11 chord poll + GTK tray call coordinator.submit; delete its inline hex/delivery code.
Why: Proves the extraction is lossless before the gateway exists — sponge is the reference implementation and must stay identical.
Files: ~ squid-sponge/squid_sponge.py
Files: ~ squid-sponge/squid_client.py
Files: + squid-sponge/main.py
Snippet: # squid-sponge/main.py (skin only)\ncoordinator = Coordinator(delivery=Delivery(), hexc=HexCapture())\n# on chord down  → coordinator.submit(start, device_id='laptop-sponge')\n# on chord up    → coordinator.submit(stop, ...)\n# mode OFF/ENTER → reject with clear reason; SQUID accepts\n# no X11/GTK code may appear in voice-core/
Acceptance: Sponge hotkey dictation delivers to Squid-OS exactly as before (manual check)
Acceptance: Custom-mic warning still prints when Hex uses a non-default microphone
Acceptance: grep confirms no hex subprocess or outbox writes remain in squid-sponge/
Verification: cd voice-core && python -m pytest
Verification: systemctl restart squid-sponge && journalctl -u squid-sponge -n 20

## MILESTONE: 2 - Gateway Transport & Auth
Pattern: Port & Adapter, Token Auth
Objective: Stand up squid-voice-gateway as one WebSocket service: per-client bearer tokens with route policy, multiplexed audio/control frames, coordinator wired behind the control channel.
Success: Two authenticated fake clients can drive captures end-to-end against fake Hex; unauthenticated or over-policy requests are rejected; no ports exposed beyond tailnet/loopback.
Diagram: sequenceDiagram
  participant C as Remote client
  participant G as voice-gateway WS
  participant A as Auth — token + routes
  participant K as voice-core Coordinator
  C->>G: connect — bearer token
  G->>A: validate token and allowed routes
  A-->>G: client profile ok
  C->>G: cmd start
  G->>K: submit start
  K-->>G: recording
  G-->>C: state event
  C->>G: audio frames PCM
  Note over G: piped to PipeWire virtual source
  C->>G: cmd stop
  G->>K: submit stop
  K-->>G: transcript + receipt
  G-->>C: transcript event

### TASK: 2.1 - Gateway skeleton — WS listener, token auth, client management CLI
Type: feature
What: Create squid_voice_gateway.py: single WebSocket server (tailnet/loopback bind only), bearer-token check against hot-reloaded clients.json, per-client route policy, and the client add/revoke CLI.
Why: Identity and exposure are the foundation — everything else multiplexes over this socket, and capability must be a function of the client from day one.
Files: + squid-voice-gateway/squid_voice_gateway.py
Files: + squid-voice-gateway/install.sh
Snippet: # clients.json (hot-reloaded)\n# {"android-companion": {"token": "<64-char>", "routes": ["remote"]}}\nclass Gateway:\n    def on_connect(self, ws, token) -> ClientProfile: ...   # reject unknown/revoked\n    def allowed_route(self, client, route) -> bool: ...\n# CLI: squid-voice-gateway client add <name> / client revoke <name>\n# bind: tailscale interface or 127.0.0.1 + Tailscale Serve — never 0.0.0.0\n# allowlisted ops, size/deadline/rate limits, no shell exec, no prompt endpoint
Acceptance: Unknown/revoked token → connection rejected, logged without the token value
Acceptance: Revoke takes effect on the next hot-reload without restart
Acceptance: install.sh reports missing prereqs (hex, pipewire, tailscale, squid-tts health) and never sudo-installs or opens ports
Verification: python -m pytest squid-voice-gateway/tests/test_auth.py

### TASK: 2.2 - Control channel — commands and events over the multiplexed socket
Type: feature
What: Implement the JSON control protocol (start/stop/cancel/tts/set_route/status) and event stream (state/transcript/tts_start/tts_done) mapped onto coordinator.submit, with the open socket as the listening registration.
Why: This is the remote-control surface: one socket does capture control, TTS requests, and status — no second API to maintain.
Files: + squid-voice-gateway/squid_voice_gateway.py
Files: + squid-voice-gateway/tests/test_control.py
Snippet: # text frames = JSON, binary frames = audio\n# up:   {"cmd":"start|stop|cancel", "capture_id","command_id","sequence"}\n# up:   {"cmd":"tts","text":...,"route":...}  {"cmd":"set_route"}  {"cmd":"status"}\n# down: {"event":"state|transcript|tts_start|tts_done", ...}\n# disconnect → lease stops renewing → coordinator cancels owned capture\n# set_route validated against client policy; mode changes NEVER accepted remotely
Acceptance: Full start→stop cycle returns transcript event with Squid-OS receipt id
Acceptance: Duplicate/out-of-order commands behave per coordinator idempotency rules
Acceptance: Remote cannot change mode or trigger ops outside its allowlist
Verification: python -m pytest squid-voice-gateway/tests/test_control.py

### TASK: 2.3 - Two-client concurrency and failure tests against fake Hex
Type: test
What: Add integration tests: two clients racing for the lock, disconnect mid-recording (lease expiry), restart reconciliation, no-speech outcome, delivery-unavailable outbox retention.
Why: These are exactly the failure modes that will bite on a real phone over Tailscale — they must be proven fixed in the harness before any device work.
Files: + squid-voice-gateway/tests/test_concurrency.py
Snippet: # scenarios (fake hex + fake squid gateway):\n# 1. client A start → client B start → B gets busy\n# 2. A disconnects mid-recording → cancel+discard, nothing submitted\n# 3. stop --print exit 4 → empty transcript event, not error\n# 4. squid delivery uncertain → outbox retains, no second submission uuid\n# 5. gateway restart → no auto-resume, conservative reconcile
Acceptance: No scenario submits partial speech or double-delivers
Acceptance: All five scenarios pass headless (no mic, display, or running Hex)
Verification: python -m pytest squid-voice-gateway/tests/

## MILESTONE: 3 - Remote Audio In — Virtual Mic Path
Pattern: Adapter, Pipeline
Objective: Get real remote audio into Hex: gateway pipes incoming WS PCM into a PipeWire virtual source that Hex records from, completing the speech-in half of the box.
Success: Speaking into a test client produces a real transcript delivered to Squid-OS with a receipt, while sponge keeps working in parallel against the physical mic.
Diagram: graph LR
  A[Remote client WS audio] --> B[Gateway ingest]
  B --> C[PipeWire null sink link]
  C --> D[PipeWire virtual source]
  D --> E[Hex dictation — mic set to virtual source]
  E --> F[Transcript]
  F --> G[voice-core delivery]
  G --> H[Squid-OS input gateway]
  I[hex transcribe file.wav] -.batch fallback.-> F

### TASK: 3.1 - PipeWire virtual source plumbing and Hex mic targeting
Type: feature
What: Implement the ingest leg: create/link a PipeWire virtual source (null sink ↔ source), stream WS PCM into it, and an install/setup step that points Hex's microphone setting at the virtual device.
Why: Hex has no stream-ingest API but enumerates all PipeWire capture sources — this is the trick that makes remote audio look like a local mic to the STT engine.
Files: + squid-voice-gateway/pipewire_link.py
Files: + squid-voice-gateway/install.sh
Snippet: # pipewire_link.py\n# ensure_virtual_source() -> node_name   # idempotent, pw-link based\n# feed(node_name, pcm_iter)              # raw bytes in, no DSP\n# setup: hex settings microphone = virtual source (one-time, documented)\n# chunking: silence-detect or fixed window decides stop boundaries —\n# never call dictation stop mid-word
Acceptance: Virtual source appears in hex devices output after setup
Acceptance: PCM fed to the link is audible as Hex input (verified by transcribing a known phrase)
Acceptance: Setup is idempotent and reports (not silently fixes) when Hex already uses another custom mic
Verification: hex devices | grep -i virtual
Verification: python -m pytest squid-voice-gateway/tests/test_pipewire_link.py

### TASK: 3.2 - End-to-end remote dictation with batch fallback
Type: feature
What: Wire the full path: WS audio → virtual source → coordinator-driven hex dictation → transcript event with receipt; expose the hex transcribe file.wav batch mode as an alternate client op.
Why: This is the milestone's vertical slice — the moment a remote voice becomes a Squid-OS input, and the batch path keeps file-based clients first-class.
Files: + squid-voice-gateway/squid_voice_gateway.py
Files: + squid-voice-gateway/tests/test_e2e_remote_dictation.py
Snippet: # flow: connect+auth → cmd start → audio frames (fed to virtual source)\n#       → cmd stop → coordinator stop_and_transcribe → delivery\n#       → down transcript event {text, receipt}\n# batch op: {"cmd":"transcribe_file","uri":...} → hex transcribe --json\n# concurrency rule: one recording per Hex instance — sponge hotkey and\n# remote serialize via coordinator busy + Hex recording lock
Acceptance: Test client speaking a phrase receives transcript event with non-empty text and Squid-OS receipt
Acceptance: Sponge physical-mic dictation still works while gateway is running
Acceptance: Batch transcribe op returns model output without touching the live recording lock
Verification: python -m pytest squid-voice-gateway/tests/test_e2e_remote_dictation.py

## MILESTONE: 4 - TTS Routing & Remote Voice Out
Pattern: Fan-out, Policy
Objective: Route squid-tts output to speaker, remote, or both: gateway tees the chunked TTS stream to registered listeners, with per-client route policy and guard rails.
Success: All three routes verified; a dropped remote never kills local playback; a remote-only client cannot force speaker output.
Diagram: graph TD
  A[tts command from client] --> B{route resolution}
  B --> C[client policy check — token routes]
  C --> D[sink list]
  D --> E[local player — loopback squid-tts HTTP]
  D --> F[remote tee — WS audio frames]
  G[no listener + remote in route] --> H[fall back local + log]
  I[remote drops mid-stream] --> J[stop tee, keep other sinks]

### TASK: 4.1 - TTS tee with routes setting, per-call override, and guard rails
Type: feature
What: Implement the tts command handler: call squid-tts POST /tts on loopback, stream chunks to the resolved sink list (local player and/or remote WS), honor settings-file route + per-call override + client policy, and apply both guard rails.
Why: This completes the voice box — Squid-OS responses become audible remotely, and routing is just config, matching the 'voice router' design.
Files: + squid-voice-gateway/tts_route.py
Files: + squid-voice-gateway/tests/test_tts_route.py
Snippet: # route: speaker | remote | both  (settings.json, hot-reloaded)\n# per-call {"route": ...} overrides; client policy caps it\n# sinks = [local_player] + [remote_session if registered]\n# guard 1: remote in route but no listener → local + log, never silent death\n# guard 2: remote disconnect mid-stream → stop tee, keep other sinks\n# format v1: WAV-over-WS acceptable; Opus wrap later for latency\n# squid-tts down → error event, STT unaffected
Acceptance: speaker/remote/both each deliver audio to exactly the right sinks
Acceptance: remote-only client requesting speaker is rejected or capped with a clear event
Acceptance: Killing the remote mid-TTS leaves local playback running
Verification: python -m pytest squid-voice-gateway/tests/test_tts_route.py

### TASK: 4.2 - Service unit, install script finalization, and ops docs
Type: chore
What: Ship squid-voice-gateway.service (After hex + squid-tts, restart=on-failure), finalize install.sh prereq checks, and write the README: setup, client minting, route config, failure table.
Why: The whole point is ONE new unit that a future-you can deploy on a headless server in one command and understand from the README.
Files: + squid-voice-gateway/squid-voice-gateway.service
Files: + squid-voice-gateway/install.sh
Files: + squid-voice-gateway/README.md
Snippet: # systemd: After=pipewire.hex.service squid-tts.service\n#          Restart=on-failure, no display required\n# install.sh checks: hex CLI, pipewire, tailscale up, squid-tts :8811 health\n# README: architecture diagram, client add/revoke, routes, virtual-mic setup,\n#         failure behavior table, latency targets to measure
Acceptance: systemctl enable --now squid-voice-gateway survives reboot headless
Acceptance: install.sh on a box missing Tailscale reports the gap and exits non-zero without installing anything
Acceptance: Unit list stays at four services total
Verification: systemctl status squid-voice-gateway hex squid-tts squid-sponge

## MILESTONE: 5 - Android Companion Client
Pattern: Thin Client, Relay
Objective: Build the Android phone app as a thin gateway client (mic in, TTS out, control over one WSS connection through Tailscale), with the watch as an optional later remote control.
Success: Phone dictates into and hears from Squid-OS over Tailscale with screen off; measured start/stop ACK p95 ≤ 500 ms warm; companion doc's robustness matrix passes.
Diagram: graph TD
  A[Pixel Watch — optional hold-to-talk] --> B[Wear Data Layer]
  B --> C[Phone app — Kotlin]
  D[AudioRecord mic] --> C
  C --> E[One WSS socket — tailnet IP]
  E --> F[squid-voice-gateway]
  F --> G[TTS audio frames back]
  G --> C
  C --> H[Playback]
  C --> I[Foreground presentation service — explicit start/end]

### TASK: 5.1 - Phone app vertical spike — one WSS client, screen-off relay
Type: feature
What: Build the minimal Kotlin phone app: AudioRecord → Opus/PCM over one WSS to the gateway tailnet IP, TTS playback from the same socket, push-to-talk control, explicit foreground presentation session with start/end.
Why: This is the companion doc's gate-3 vertical spike, now aimed at the gateway instead of a bespoke bridge — proves the whole box works from a real device before any UI polish.
Files: + squid-companion/android/phone/
Snippet: // PhoneClient (Kotlin skeleton)\n// connect: wss://gateway.tailnet-ip — bearer token (Keystore-protected)\n// up:   AudioRecord chunks while PTT held; cmd start on press, stop on release\n// down: TTS audio frames → AudioTrack; transcript/state events → status line\n// presentation session: user-visible foreground service, Stop action,\n//       NOT labeled microphone-recording; no silent always-running service\n// disconnect → server lease handles cancel; app never auto-resumes capture
Acceptance: Press/release on phone produces transcript receipt in Squid-OS, phone screen off
Acceptance: TTS response audible on phone speaker within measured latency budget
Acceptance: App kill mid-recording → server cancels, nothing submitted
Verification: adb logcat + journalctl -u squid-voice-gateway during 30-gesture run

### TASK: 5.2 - Real-device robustness matrix and latency measurement
Type: test
What: Run the companion doc's robustness matrix against the gateway (screen off, LTE Tailscale, disconnects, rapid tap/release, two controllers, native Hex busy) and record start/stop ACK p95 over 30 gestures.
Why: Targets are acceptance targets, not guarantees — this is the stop gate that decides whether the box is presentation-ready, and failures point at connection reuse/wake path, not UI optimism.
Files: + squid-companion/android/tests/device-matrix.md
Snippet: # matrix rows: phone screen off / watch BT vs Wi-Fi / phone LTE+Tailscale /\n#   transient disconnect / Tailscale disabled / app killed / laptop suspend /\n#   locked laptop / rapid tap-release / duplicate + out-of-order cmds /\n#   two controllers / native Hex busy\n# measure separately: press→start ACK, release→stop ACK, stop→queue receipt\n# target warm local-WiFi: start ACK p95 <= 500ms, stop ACK p95 <= 500ms\n# report direct vs relayed path + phone screen state; no transcript/token logs
Acceptance: Every matrix row has a recorded outcome (pass or documented limitation)
Acceptance: Latency numbers recorded per path, transcription measured separately
Acceptance: Locked-laptop behavior declared and gated if not reliably detectable
Verification: cat squid-companion/android/tests/device-matrix.md
