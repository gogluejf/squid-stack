# Hex Companion — design

Status: planned, not implemented or device-tested. 2026-11-17.
Location: squid-stack repository; proposed app folder `squid-companion/`.
Owner devices: Pixel Watch 2 paired to Android Pixel phone; phone and laptop use Tailscale. Watch has no cellular requirement. Laptop microphone captures the speaker; no watch/phone audio recording or streaming.

## Goal

Hold the octopus on the watch to start laptop Hex recording. Release to transcribe and enqueue the result into the running Squid-OS TUI at the next safe step (or submit normally when idle). No unwanted paste, clipboard modification, focus stealing or terminal keystroke injection.

This is practical native Android/Wear OS development, but NOT a one-script deployment. Two companion APKs, laptop bridge and a one-time pairing/setup are required. Reliability/latency must be measured on the actual watch/phone; do not promise instant operation under all Android background states.

## Architecture

Watch app (Kotlin, Compose for Wear OS) → Wear OS Data Layer MessageClient → paired phone app (Kotlin) → authenticated HTTPS over phone Tailscale → laptop bridge → LOCAL squid-tray capture coordinator → Hex CLI → shared Squid submission client.

Use the supported Wear Data Layer APIs; verify current SDK/library versions and lifecycle requirements against official documentation during implementation. Message delivery/task success is NOT acknowledgement that laptop recording started. Applications on watch and phone must share package identity/signing requirements for Data Layer communication; two modules/variants installed on different devices with matching application ID and signing certificate. Verify this in the first device spike.

No Tailscale install required on watch. No Internet-facing forwarding. Phone relay is essential: do not assume a watch HTTP client automatically uses the paired phone's VPN. Validate phone-app network traffic actually traverses Tailscale. Do not bind sockets explicitly to Wi-Fi/mobile Network objects in a way that bypasses the VPN.

Laptop API: bridge binds LOOPBACK only. Preferred TLS exposure is Tailscale Serve, private to the tailnet, never Funnel. Setup checks Serve/HTTPS support on this tailnet; if unavailable report missing prerequisite, do not silently fall back to 0.0.0.0, plaintext or invalid-certificate acceptance. Tailnet access rules restrict the phone to this service, plus app token authentication (defense in depth). No claim that local Squid Unix socket is remotely exposed: it remains local.

## Shared capture ownership — prerequisite

Keyboard and remote control must call ONE squid-tray capture coordinator, not independent `hex dictation start/stop` subprocesses. Extract reusable operations from `squid-tray/squid_sponge.py`; bridge is a transport adapter only. Suggested new local control socket owned by squid-tray with UID/file permissions; no external HTTP goroutine manipulates GTK.

Coordinator owns a capture ID, owner device/client, lifecycle, terminal outcome and pending submission UUID. States: idle → starting → recording → stopping → transcribing → submitting → accepted/error; cancel is explicit. Serialize transitions. Never allow two recordings at once; return busy to the other controller. Observe native Hex activity and refuse to take over another recording. Stop/cancel can affect ONLY the matching owned capture, never an unrelated native Hex session.

Current inspected prototype uses X11 targeted delivery, which failed to reach Squid. DO NOT reuse it. Depend on the shared queue/local-input implementation in sibling squid-os `.squid-os/plans/queued-input-design.md` and `queued-input/queued-input.md`. Until available, return delivery-unavailable and retain transcript locally; no alternate fake typing path.

Verified Hex CLI supports `dictation start`, `dictation stop --print` (text instead of paste), `dictation cancel`; stop --print exits 4 on no speech. Treat output of this specific stop invocation as the recording's transcript; don't match latest history ID. Normal Hex shortcut remains unchanged.

Tray is authority: OFF and ENTER reject watch-start with clear mode response; SQUID accepts owned remote capture. Remote commands never change mode or authorize tools. Changing away from SQUID cancels active companion capture without submission. Keep the established smooth orange squid icon, without green hex background. Badge remains optional visual feedback and non-focusable; it is not needed to suppress paste when using --print.

## Watch experience and presentation mode

Watch foreground screen: big octopus press-and-hold target, connection indicator, laptop label, explicit states Ready / Starting / Listening / Transcribing / Queued / Error. On press-down send start immediately, not after a long-click threshold. On release send stop. Show Listening and start vibration ONLY after laptop ack. A short press released while start is in flight must not start a forgotten recording: coordinator handles stop intent during starting. Interrupted gestures (touch cancellation/activity background) send cancel, not submit.

Phone screen has explicit **Start presentation session / End session**. Start while phone activity is foreground; run an ongoing user-visible foreground service with Stop action for the session. Select the appropriate foreground-service type and permissions based on actual target SDK eligibility; never label it microphone when it does not record audio. Verify Wear listener delivery and current Android background-start restrictions. Do not rely on a silent always-running service or blanket battery-optimization exemptions. If reliable screen-off relay needs a device setting, document the minimal setting and test it.

Watch activity should remain awake only during an active interaction/session as appropriate. No permanently held wake locks. Loss of watch UI/phone service/network cancels the owned capture through lease expiry. Receiver does not record indefinitely after a missing release. Re-arm requires a fresh gesture after reconnection.

Haptics: short ack-start; distinct accepted-by-Squid cue; error cue. No success cue based merely on network send. Accepted means queued, not assistant finished. Show step/turn pending receipt metadata where available, but v1 sends `when=step` only. Release ends recording; do not make user hold until transcription completes.

## Protocol and failure behavior

Suggested versioned JSON operations: hello/status, start, renew, stop, cancel. Each carries protocol version, paired device ID, session nonce, capture UUID and command UUID; monotonically increasing sequence within capture. Example schema (proposed, not an existing API):

```json
{"version":1,"op":"start","device_id":"paired-watch","session_id":"presentation-nonce","capture_id":"uuid","command_id":"uuid","sequence":1}
```

Application replies echo identifiers and report starting/recording/transcribing/accepted/cancelled/rejected, reason, lease expiry and queue receipt ID when available. Separate immediate stop acceptance from later transcript/Squid acceptance; asynchronous status polling is enough for v1, no streaming framework needed. Phone keeps outstanding state and forwards status updates to watch. Stop retries preserve IDs; start is NOT automatically replayed after reconnection.

- Idempotent duplicate command returns existing result; changed payload with same ID rejects. Stop/cancel before start leaves a short-lived tombstone so late start cannot begin recording.
- Capture lease proposed 5 seconds, renewed every 1 second while held, based on LAPTOP monotonic time. Maximum recording 120 seconds configurable. Validate/tune on device; short transient packet delay should not trigger random cancellation. Only matching authenticated owner renews.
- Lease expiry/disconnection during recording: CANCEL and discard audio; never automatically submit partial speech. Notify on reconnection. Lease is for recording, not slow transcription; separate bounded processing timeout applies after valid stop.
- Don't buffer or replay start/renew controls as durable Wear data items. MessageClient transient commands + explicit ack/status/IDs. Delayed stop from capture A must not stop B. No-speech is a normal empty outcome, not submission.
- Once transcript exists, laptop's durable outbox/shared Squid receipts handle delivery retry. Phone/watch do not store transcript by default; acknowledgements contain state/IDs only. Do not log words or bearer tokens.
- Transcription/Squid availability failure: explicit error/pending state, preserved laptop transcript, manual retry; no second submission UUID on uncertain ack. Normal-TUI auto-start reuses the queued-input project's tested launcher, not a second competing launcher.
- On process restart never automatically restart mic recording. Reconcile known ownership safely; do not cancel a potentially unrelated native recording based solely on stale state. Test whether Hex status provides enough identity; if not, make owner lifecycle/stop handling conservative and document limitations.

Security: explicit phone pairing in laptop setup; high-entropy revocable bearer credential stored privately on laptop and protected with Android Keystore-backed encryption. Do not ship credential in APK or logs; no plaintext sync to watch needed because phone is authenticated relay. Accept Wear messages only from selected paired node/capability and matching app identity, not arbitrary discovered nodes. API has allowlisted operations, strict sizes/deadlines/rate limits, and no shell execution or arbitrary prompt endpoint. Verify TLS normally. Token rotation/revocation ends companion session.

## Responsiveness targets (acceptance targets, NOT guarantees)

Measure actual press → laptop recording ACK, release → stop ACK, and stop → queue acceptance separately. Warm presentation-session local-Wi-Fi target: start ACK p95 <= 500 ms, stop-control ACK p95 <= 500 ms across 30 gestures. Transcription time is measured separately and model-dependent. Report direct versus relayed Tailscale path and phone-screen state. If targets fail, investigate connection reuse and phone wake path, not optimistic UI success. Cold startup may be slower; display Starting until acknowledged.

Robustness matrix: phone screen off, watch Bluetooth vs Wi-Fi connectivity, phone LTE with Tailscale, temporary disconnect, Tailscale disabled, phone app killed, laptop suspend, locked laptop, rapid tap/release, duplicate/out-of-order commands, two controllers, native Hex busy. Default reject capture when laptop is locked if lock state can be reliably determined; otherwise declare and gate the limitation before presentation use.

## Repository and deployment

Proposed layout:
```
squid-companion/
  README.md
  android/
    settings.gradle.kts
    build.gradle.kts
    gradlew + gradle/wrapper/
    wear/       # watch app
    phone/      # phone relay/settings app
    protocol/   # shared models and validation
  bridge/       # loopback HTTP adapter, no duplicate capture engine
  install.sh    # laptop setup; checks deps and uses documented Serve setup
  tests/
```

Use pinned compatible Kotlin/AGP/SDK versions verified at implementation time, Gradle wrapper and dependency checksums. Native device networking needs INTERNET; no RECORD_AUDIO permission on watch or phone. Keep signing material out of repository. Same application ID/certificate across companion builds; version them together.

Observed environment: Java is on PATH; adb and gradle were NOT found on PATH. Android SDK availability not established. Phone was offline in Tailscale status at inspection, so no reachability or latency claim has been tested. Do not hardcode observed addresses/device IDs into source.

First deployment: install Android Studio/SDK/platform-tools as needed, enable developer mode/ADB on phone and wireless debugging on watch. Pair each via its current UI, select explicit adb serial, install phone and watch APKs separately. Wireless-debug pairing and install ports can differ/change; never hardcode them. Android Studio or documented `adb -s SERIAL install -r APK` is sufficient for personal sideloading; Play Store publication unnecessary. Preserve signing key for upgrades; debug builds first, private signed release later. Keep both installed apps matched on updates.

Laptop setup remains separate `squid-companion/install.sh`, integrating with existing squid-tray install instead of duplicating files. Configure endpoint/credential once in phone, select paired watch, start presentation mode, then verify start/stop/ack. Auto-reconnect transport but do not auto-resume mic capture. Setup reports missing SDK/Tailscale/Hex prerequisites, never silently sudo-installs or exposes ports.

## Implementation sequence / stop gates

1. Establish shared local coordinator and fake-CLI tests; don't change existing ENTER behavior.
2. Secure loopback bridge + leases/idempotency; fake client testing, no watch needed.
3. Phone/watch vertical spike on real devices: press/release + acknowledged recording, phone screen off. Verify current Android service restrictions and Data Layer pairing rules before expanding UI.
4. Finish state UI, outbox receipt feedback, terminal auto-launch reuse, deployment scripts/docs and failure testing.

No large framework, no audio transport, no assistant agent on phone/watch, no bypassing Squid authorization. This plan creates no APK or running listener now. Implementation is not done until repeated real-device testing passes. Preserve current uncommitted squid-tray work and require explicit permission before commits.
