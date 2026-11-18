# EPIC: Hex Companion — Wear OS presentation remote
Why: Control laptop microphone dictation from Pixel Watch through paired phone and Tailscale.
Outcomes: Acknowledged hold-to-record, no paste/focus stealing, shared Squid queue delivery, safe disconnects, documented two-APK deployment. Design: ../../../squid-companion/DESIGN.md.

## MILESTONE: 1 - Safe laptop capture gateway
Pattern: Shared coordinator with authenticated transport adapter
Objective: Give keyboard and remote controls one capture owner and safe control protocol.
Success: Fake clients prove ownership, cancellation and retry semantics before device integration.
Diagram: flowchart LR
Client --> Bridge
Bridge --> Coordinator
Coordinator --> HexCLI
Coordinator --> SquidQueue

### TASK: 1.1 - Extract shared capture ownership
Type: feature
What: Move reusable capture operations into a local coordinator shared by Sponge and Companion.
Why: Implement the verified contract in ../../../squid-companion/DESIGN.md without duplicated capture or unsafe delivery.
Files: ~ squid-tray/squid_sponge.py
Files: + squid-tray/capture_control.py
Files: + squid-tray/test_capture_control.py
Snippet: // See squid-companion/DESIGN.md; API names are proposed until implemented.
Acceptance: Keep native Hex shortcut and ENTER behavior unchanged; remote start only in SQUID mode.
Acceptance: One capture owner, stable IDs, start/stop/cancel serialization; reject unrelated native Hex activity.
Acceptance: stop --print returns exact invocation transcript; no watch audio, history matching, paste or xdotool SQUID delivery.
Acceptance: Use queued-input project client for durable acknowledged submission; block release until that dependency exists.
Acceptance: Mode changes, repeated gestures, no speech, start/stop failure and shutdown tested with fake Hex CLI.
Verification: python3 -m unittest discover -s squid-tray -p "test_*.py"

### TASK: 1.2 - Implement private bridge with lease-safe protocol
Type: feature
What: Add loopback-only control API and authenticated Tailscale Serve setup with explicit receipts.
Why: Implement the verified contract in ../../../squid-companion/DESIGN.md without duplicated capture or unsafe delivery.
Files: + squid-companion/bridge/server.py
Files: + squid-companion/tests/test_bridge.py
Files: + squid-companion/install.sh
Snippet: // See squid-companion/DESIGN.md; API names are proposed until implemented.
Acceptance: Strict version/IDs/size/rate/deadline validation; revocable token and private files; normal certificate validation.
Acceptance: No Funnel or public binding; tailnet allowlist plus application credential; explicit missing-Serve error.
Acceptance: Duplicate commands idempotent; late start after stop tombstone rejected; old stop cannot affect new capture.
Acceptance: Lease expiry cancels owned recording without submission; max duration and separate processing timeout enforced.
Acceptance: Restart never restarts mic automatically; unrelated native capture is not cancelled.
Acceptance: Real-time ack reflects laptop state, not merely relay receipt; metadata logs exclude transcript/token.
Verification: python3 -m unittest discover -s squid-companion/tests -p "test_*.py"
Verification: bash -n squid-companion/install.sh

## MILESTONE: 2 - Wear OS companion and deployment
Pattern: Native paired applications and explicit presentation session
Objective: Deliver press-and-hold control through a reliable phone relay with honest feedback.
Success: Real Pixel Watch and phone complete repeated acknowledged captures with phone screen off.
Diagram: flowchart LR
Watch --> WearDataLayer
WearDataLayer --> PhoneRelay
PhoneRelay --> Tailscale
Tailscale --> LaptopAck
LaptopAck --> Watch

### TASK: 2.1 - Build paired apps and presentation relay spike
Type: feature
What: Create phone/wear/protocol Gradle modules and prove Data Layer plus Tailscale relay on actual devices.
Why: Implement the verified contract in ../../../squid-companion/DESIGN.md without duplicated capture or unsafe delivery.
Files: + squid-companion/android/
Files: + squid-companion/README.md
Snippet: // See squid-companion/DESIGN.md; API names are proposed until implemented.
Acceptance: Verify current official Wear/Android SDK documentation before selecting versions and foreground-service type.
Acceptance: Pin wrapper/dependencies; matching application ID/signing per Data Layer requirements; signing secrets excluded.
Acceptance: Phone foreground-started presentation service with visible notification/Stop; screen-off relay tested within background restrictions.
Acceptance: Only selected paired watch messages accepted; token protected on phone; no microphone permission/audio capture.
Acceptance: Phone VPN traffic reaches loopback bridge through private HTTPS Serve; do not assume watch inherits VPN.
Acceptance: ADB/SDK prerequisites and explicit device pairing documented; no unsupported guessed API calls.
Verification: cd squid-companion/android && ./gradlew test assembleDebug
Verification: Manual: paired watch/phone relay with phone screen off and laptop fake capture

### TASK: 2.2 - Add hold gesture and acknowledged watch states
Type: feature
What: Implement octopus press/release UI, haptics and correlation-safe state updates.
Why: Implement the verified contract in ../../../squid-companion/DESIGN.md without duplicated capture or unsafe delivery.
Files: ~ squid-companion/android/wear/
Files: ~ squid-companion/android/phone/
Files: ~ squid-companion/android/protocol/
Snippet: // See squid-companion/DESIGN.md; API names are proposed until implemented.
Acceptance: Press-down starts immediately; release stops; touch cancellation/background cancels; quick release during starting is safe.
Acceptance: Show Starting until laptop recording ack, then Listening; distinct accepted/error haptics.
Acceptance: Lease renew only while held; reconnect never replays start or revives recording.
Acceptance: Release does not wait for transcription; watch shows Transcribing/Sending/Queued state with matching IDs.
Acceptance: Stale status cannot overwrite new capture; empty/no-speech outcome sends nothing.
Acceptance: No permanent wake lock; screen-off/interruption and two-controller cases tested.
Verification: cd squid-companion/android && ./gradlew test assembleDebug
Verification: Manual: 30 gestures including short tap, cancellation and disconnect

### TASK: 2.3 - Connect Squid receipts and finish deployment
Type: feature
What: Integrate existing queue client outcomes and document personal two-APK installation and upgrades.
Why: Implement the verified contract in ../../../squid-companion/DESIGN.md without duplicated capture or unsafe delivery.
Files: ~ squid-companion/bridge/server.py
Files: ~ squid-companion/android/phone/
Files: ~ squid-companion/android/wear/
Files: ~ squid-companion/install.sh
Files: ~ squid-companion/README.md
Snippet: // See squid-companion/DESIGN.md; API names are proposed until implemented.
Acceptance: Reuse queued-input normal-TUI launcher and exact target policy; no second launcher or terminal title matching.
Acceptance: Success means durable accepted/queued receipt, not assistant finished; failures retain laptop outbox with same UUID.
Acceptance: No transcript on phone/watch by default; explicit endpoint/token pairing and revocation documented.
Acceptance: Install phone/watch separately by explicit adb serial; preserve signing identity; verify paired versions.
Acceptance: Laptop setup checks dependencies before starting, uses existing coordinator and never silently sudo-installs or exposes public ports.
Acceptance: Sponge and keyboard behavior still work; remote failures never paste anywhere.
Verification: python3 -m unittest discover -s squid-companion/tests -p "test_*.py"
Verification: bash -n squid-companion/install.sh
Verification: cd squid-companion/android && ./gradlew test assembleDebug

### TASK: 2.4 - Validate presentation reliability and document measured limits
Type: feature
What: Run the real-device latency and failure matrix and record results before calling the tool presentation-ready.
Why: Implement the verified contract in ../../../squid-companion/DESIGN.md without duplicated capture or unsafe delivery.
Files: + squid-companion/VALIDATION.md
Files: ~ squid-companion/tests/
Files: ~ squid-companion/android/
Snippet: // See squid-companion/DESIGN.md; API names are proposed until implemented.
Acceptance: Measure warm press/start ack and release/stop ack separately from transcription; target p95 <=500 ms over 30 gestures, report actual results.
Acceptance: Test phone screen off, Bluetooth/Wi-Fi watch paths, LTE/Tailscale, VPN disabled, service killed, laptop suspend and lock.
Acceptance: Disconnect never leaves indefinite recording; late/duplicate commands never submit twice; no auto-resume mic.
Acceptance: Email/editor content, focus and clipboard unchanged; Squid busy/auth-pending uses queues without answering permissions.
Acceptance: Document SDK/service limitations and configuration requirements honestly; no guarantee based only on emulator tests.
Acceptance: No paid model calls needed for protocol tests; no automatic commits.
Verification: python3 -m unittest discover -s squid-companion/tests -p "test_*.py"
Verification: cd squid-companion/android && ./gradlew test assembleDebug
Verification: Manual: execute DESIGN.md real-device matrix and record measured outcomes
