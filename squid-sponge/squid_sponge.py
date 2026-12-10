#!/usr/bin/env python3
"""Configurable hotkey (default Ctrl+Shift+Super) in SQUID mode: Hex CLI
capture, acknowledged queue delivery. The chord is read from
~/.config/squid-sponge/hotkey and hot-reloaded on change — no restart needed.
Hex's own shortcut is untouched. Delivery goes through the squid-os input
gateway (application receipt proves admission — never X events). Failed or
uncertain deliveries are saved to a private outbox, never replayed automatically.
"""
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid as uuidlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import squid_client  # noqa: E402

HOME = Path.home()
MODE = HOME / '.config/squid-sponge/enabled'
OUTBOX = HOME / '.local/state/squid-sponge/outbox.jsonl'
# Streamed-audio inbox: the voice gateway drops finished WAVs here (written
# as *.part, renamed to *.wav atomically). Sponge watches the folder, moves
# each file to processing/ exactly once, transcribes it with `hex transcribe`
# and delivers through the SAME pipeline as the chord path. No sockets, no
# ports — same file-driven pattern as the hotkey file.
INBOX = HOME / '.local/state/squid-sponge/inbox'
INBOX_PROCESSING = HOME / '.local/state/squid-sponge/inbox-processing'
INBOX_POLL_MS = 250
ICON = Path(__file__).resolve().parent / 'icons/squid-tray-squid.png'
HOTKEY_FILE = HOME / '.config/squid-sponge/hotkey'
# Default chord: Ctrl+Shift+Super (Windows key). Override via
# ~/.config/squid-sponge/hotkey. Format: one line per required slot; a slot may
# list several keysym names separated by '|' meaning ANY of them satisfies the
# slot. Modifier slots list both L/R variants for layout safety.
DEFAULT_HOTKEY = ('Control_L|Control_R', 'Shift_L|Shift_R', 'Super_L|Super_R')


# ── system-audio mute while the hotkey is held ───────────────────────────────
# Mutes the default sink on key-DOWN and restores it exactly (mute state AND
# volume) on key-UP. Pure pactl — no GNOME UI, no notifications, background.
def _pactl(*args):
    # Local helper: the module-level run() already captures output.
    return subprocess.run(['pactl'] + list(args), capture_output=True, text=True)


def resolve_default_sink():
    r = _pactl('get-default-sink')
    return r.stdout.strip() if r.returncode == 0 else None


def snapshot_sink(sink):
    """Capture current mute + volume so key-up can restore them exactly."""
    r = _pactl('get-sink-mute', sink)
    muted = r.returncode == 0 and 'yes' in r.stdout
    v = _pactl('get-sink-volume', sink)
    import re
    m = re.search(r'(\d+)%', v.stdout or '')
    volume = m.group(1) if m else None
    return muted, volume


def mute_default_sink():
    """Mute the default SINK and every loopback/monitor source.

    Muting the sink alone is not enough: a monitor source (e.g. the
    Bluetooth output's .monitor) keeps capturing whatever was playing,
    and if the mic picks up room echo of that audio it leaks into the
    recording as ghost words. Monitor sources are pure loopbacks —
    muting them never affects real microphone input.
    Returns (sink, snap, monitors) for restore.
    """
    sink = resolve_default_sink()
    if not sink:
        print('Audio mute skipped: no default sink', flush=True)
        return None
    snap = snapshot_sink(sink)
    _pactl('set-sink-mute', sink, '1')
    monitors = []
    m = subprocess.run(['pactl', 'list', 'short', 'sources'],
                       capture_output=True, text=True)
    for line in (m.stdout or '').splitlines():
        parts = line.split('\t')
        if len(parts) >= 2 and '.monitor' in parts[1]:
            _pactl('set-source-mute', parts[0], '1')
            monitors.append(parts[0])
    print(f'Audio muted: {sink} + {len(monitors)} monitor source(s)', flush=True)
    return sink, snap, monitors


def restore_sink(mute_state):
    if not mute_state:
        return
    sink, (was_muted, volume), monitors = mute_state
    for mon in monitors:
        _pactl('set-source-mute', mon, '0')
    if volume:
        _pactl('set-sink-volume', sink, f'{volume}%')
    _pactl('set-sink-mute', sink, '1' if was_muted else '0')
    print(f'Audio restored: {sink}', flush=True)


# UI click feedback: Hex's own start sound is emitted through the system
# audio path, which is muted while the hotkey is held — so it is inaudible.
# We play Hex's own start WAV (extracted from the hex binary) BEFORE the
# mute, so the user still gets the familiar cue. Best-effort: a failure
# must never block capture.
import subprocess as _sp
CLICK_WAV_CANDIDATES = (
    Path.home() / '.local/share/squid-sponge/assets/click.wav',
    Path(__file__).resolve().parent / 'assets/click.wav',
)


def play_click():
    for wav in CLICK_WAV_CANDIDATES:
        if wav.exists():
            try:
                _sp.run(['paplay', str(wav)], capture_output=True, timeout=2)
            except (OSError, _sp.TimeoutExpired):
                pass
            return



def load_hotkey():
    """Read the trigger chord from the settings file; fall back to default.

    Returns a tuple of slots; each slot is a tuple of alternate keysym names.
    A slot is satisfied when ANY of its alternates is down.
    """
    raw = None
    try:
        lines = [ln.strip() for ln in HOTKEY_FILE.read_text().splitlines()
                 if ln.strip() and not ln.startswith('#')]
        if lines:
            raw = lines
    except OSError:
        pass
    if raw is None:
        raw = list(DEFAULT_HOTKEY)
    return tuple(tuple(part.strip() for part in slot.split('|') if part.strip())
                 for slot in raw)

# Outbox statuses that belong to the old xdotool prototype. They lack stable
# request IDs and receipts; they require manual review and are NEVER replayed.
LEGACY_STATUSES = {'x-events-sent', 'pending-squid-delivery'}
# Statuses safe to retry with the SAME id (server-side dedup keeps them unique).
RETRYABLE_STATUSES = {'sending', 'uncertain'}


def squid_mode():
    try:
        return MODE.exists()
    except OSError:
        return False


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=120, **kwargs)


# Voice barge-in (voice-mode 2.4): the stop round-trip is fire-and-forget —
# a short ceiling keeps a wedged CLI from ever blocking capture start.
VOICE_STOP_TIMEOUT = 1.0


def default_voice_stop():
    """Silence the live TUI's speech group via `squid-os voice stop`.

    No-op (no error) when nothing is playing or no TUI is live — both are
    normal states at key-down time and must never spam or block capture.
    """
    r = subprocess.run(
        ['squid-os', 'voice', 'stop'],
        capture_output=True, text=True, timeout=VOICE_STOP_TIMEOUT)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or '').strip()
        raise RuntimeError(f'exit {r.returncode}: {detail}')


def append_outbox(entry, path=None):
    """Append one JSONL entry atomically enough for our purposes (0600 file)."""
    path = Path(path) if path else OUTBOX
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, 'a') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')


def update_outbox(request_id, status, error='', path=None):
    """Rewrite the outbox, updating the entry with this request id in place.

    Entries are never deleted; legacy entries pass through byte-for-byte.
    """
    path = Path(path) if path else OUTBOX
    lines = []
    if path.exists():
        lines = [ln for ln in path.read_text().splitlines() if ln.strip()]
    updated = False
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            out.append(line)
            continue
        if isinstance(entry, dict) and entry.get('request_id') == request_id \
                and not updated:
            entry['status'] = status
            entry['error'] = error
            entry['updated_at'] = time.time()
            updated = True
        out.append(json.dumps(entry, ensure_ascii=False))
    lines = out
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        for line in lines:
            f.write(line + '\n')
    return updated


class DeliveryController:
    """Capture-to-queue state machine, testable without GTK or a live TUI.

    Callbacks (all optional): on_state(label), on_close(), log(msg).
    All work happens synchronously where called (the sponge runs it in a
    worker thread); nothing here touches the UI thread directly.
    """
    MAX_ATTEMPTS = 3
    NO_SPEECH_EXIT = 4
    # Launch-when-absent tuning (task 3.2); delegated to squid_client seams.
    LAUNCH_BADGE = 'Starting Squid…'

    def __init__(self, stop_hex=None, client=None, outbox_path=None,
                 mode_check=None, on_state=None, on_close=None, log=None,
                 voice_stop=None, transcribe_file=None):
        self.stop_hex = stop_hex or self._default_stop_hex
        self.transcribe_file = transcribe_file or self._default_transcribe_file
        self.client = client or squid_client
        self.outbox_path = Path(outbox_path) if outbox_path else OUTBOX
        self.mode_check = mode_check or squid_mode
        self.on_state = on_state or (lambda _label: None)
        self.on_close = on_close or (lambda: None)
        self.log = log or (lambda msg: print(msg, flush=True))
        # Voice barge-in (voice-mode 2.4): called on shortcut key-DOWN before
        # any capture starts, so the assistant is silent before the user's
        # own audio is recorded. Best-effort — failures are logged and never
        # block capture. Defaults to the real `squid-os voice stop` CLI.
        self.voice_stop = voice_stop or default_voice_stop
        self.last_session = None

    # -- hex capture -----------------------------------------------------

    def silence_voice(self):
        """Kill the live TUI's active speech group NOW (key-down barge-in)."""
        try:
            self.voice_stop()
        except Exception as exc:  # noqa: BLE001 - best-effort, never block capture
            self.log(f'Voice stop failed (ignored): {exc}')

    @staticmethod
    def _default_stop_hex():
        r = run(['hex', 'dictation', 'stop', '--print'])
        return r.returncode, r.stdout, r.stderr.strip()

    @staticmethod
    def _default_transcribe_file(path):
        """Transcribe a finished WAV via hex's batch path (file trigger).

        Same engine, same exit-code semantics as the chord path: exit 4 =
        no speech heard. Returns (rc, stdout, stderr). Retries once on a
        transient failure (hex may be briefly busy)."""
        rc = stdout = stderr = None
        for attempt in range(2):
            r = run(['hex', 'transcribe', str(path), '--json'])
            rc, stdout, stderr = r.returncode, r.stdout, r.stderr.strip()
            if rc == 0 or rc == DeliveryController.NO_SPEECH_EXIT:
                break
            if attempt == 0:
                time.sleep(1.5)
        return rc, stdout, stderr

    CONSUMED = HOME / '.local/state/squid-sponge/consumed'

    def _sidecar_ids(self, wav_path):
        """Read the .attachments sidecar the gateway wrote next to this
        WAV: one server id per line. None when no sidecar exists — the
        caller then attaches nothing (no sweep fallback, by design)."""
        sidecar = wav_path.with_suffix('.attachments')
        try:
            ids = [line.strip() for line in sidecar.read_text().splitlines()
                   if line.strip()]
            return ids or None
        except OSError:
            return None

    def _attach_uploads(self, text, wav_path=None):
        """Append @file: refs for the files uploaded for THIS capture.

        STRICT: only the ids listed in this WAV's .attachments sidecar are
        attached. No sidecar (or empty one) → nothing attached, period.
        There is deliberately NO inbox sweep fallback: a capture without a
        sidecar must never grab files from another session or device."""
        self.CONSUMED.mkdir(parents=True, exist_ok=True)
        ids = self._sidecar_ids(wav_path) if wav_path else None
        if not ids:
            self.log('No attachment sidecar for this capture; attaching nothing')
            return text
        targets = []
        for uid in ids:
            targets.extend(sorted(INBOX.glob(f'upload-{uid}.*')))
        if not targets:
            self.log(f'Sidecar listed {len(ids)} id(s) but none found in inbox; attaching nothing')
            return text
        return self._consume_and_ref(text, targets)

    def _consume_and_ref(self, text, uploads):
        """Move files to consumed/ FIRST, then reference the consumed path —
        the ref must point where the file actually lives when squid-os
        resolves it, not the inbox path it has already left."""
        consumed_paths = []
        for u in uploads:
            try:
                dest = self.CONSUMED / u.name
                u.rename(dest)
                consumed_paths.append(dest)
            except OSError:
                self.log(f'Could not move upload to consumed: {u.name}')
                consumed_paths.append(u)  # fall back to inbox path
        refs = ' '.join(f'@file:{p}' for p in consumed_paths)
        self.log(f'Attached {len(consumed_paths)} upload(s) to transcript')
        # ONE line only: `squid-os input send` reads a single line from
        # stdin — a newline would truncate the refs off the message.
        return f'{text.rstrip()} ; Attachments: {refs}'

    def finish_from_file(self, path, runtime_dir=None):
        """File trigger: transcribe a dropped WAV, then deliver through the
        exact same tail as finish_capture (mode check → deliver → outbox).

        The capture itself happened elsewhere (the voice gateway streamed the
        mic and wrote the WAV); sponge only owns transcription + delivery, so
        hex and the Squid-OS pipeline stay in exactly one place.
        """
        self.on_state('Transcribing…')
        try:
            rc, stdout, stderr = self.transcribe_file(path)
        except Exception as exc:  # noqa: BLE001
            self.log(f'File transcribe failed: {exc}')
            self.on_state('Failed: transcribe error')
            return 'failed'
        if rc == self.NO_SPEECH_EXIT:
            self.log(f'No speech in {path.name}; discarding')
            return 'idle'
        if rc != 0:
            self.log(f'File transcribe failed: {stderr or f"exit {rc}"}')
            self.on_state('Failed: transcribe error')
            return 'failed'
        text = ''
        try:
            reply = json.loads(stdout)
            text = reply.get('text') or reply.get('transcript') or ''
        except (json.JSONDecodeError, ValueError):
            text = stdout
        if not text.strip():
            self.log('Empty transcript; closing')
            return 'idle'
        # Attach any pending uploads from the pane: wait (bounded) for
        # upload-* files to finish landing in the inbox, then append
        # @file: refs so Squid-OS ingests them with this transcript.
        text = self._attach_uploads(text, path)
        # Same mode authority as the chord path: never deliver if the mode
        # changed while the audio was in flight.
        if not self.mode_check():
            request_id = str(uuidlib.uuid4())
            self._persist(request_id, text.rstrip('\n'), 'mode-changed',
                          'mode left squid before file delivery; not delivered')
            self.log('Mode changed; keeping transcript, not delivering')
            return 'failed'
        return self.deliver(text, runtime_dir)

    # -- outbox helpers ----------------------------------------------------
    def _entry(self, request_id, text, status, error=''):
        return {'timestamp': time.time(), 'request_id': request_id,
                'text': text, 'status': status, 'error': error}

    def _persist(self, request_id, text, status, error=''):
        append_outbox(self._entry(request_id, text, status, error),
                      self.outbox_path)

    def _update(self, request_id, status, error=''):
        update_outbox(request_id, status, error, self.outbox_path)

    # -- delivery pipeline ---------------------------------------------------
    def deliver(self, text, runtime_dir=None, launch=None, wait_ready=None):
        """Deliver one finished transcript. Returns the final badge label."""
        text = text.rstrip('\n')
        if not text.strip():
            self.on_close()
            return 'idle'
        request_id = str(uuidlib.uuid4())
        # Persist BEFORE any send so a crash can never lose the capture.
        self._persist(request_id, text, 'sending')

        # Resolve the target instance explicitly — never guess between live
        # TUIs. Single -> auto-target; multiple -> visible ambiguous
        # rejection, no send; zero -> keep legacy behavior (send attempt
        # surfaces the failure as before).
        instances = self.client.find_instances(runtime_dir)
        outcome, instance = self.client.resolve_instance(instances)
        if outcome == self.client.DISCOVER_AMBIGUOUS:
            reason = 'ambiguous_target'
            error = ('multiple live TUI instances; select an instance '
                     'explicitly to deliver this transcript')
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        if outcome != self.client.DISCOVER_OK:
            # No live TUI: launch a normal terminal running `squid-os tui`
            # with a unique instance token, wait for admission readiness,
            # then send to that instance. On any failure the original UUID
            # and transcript stay in the outbox with a visible error.
            return self._launch_and_deliver(request_id, text, runtime_dir,
                                            launch, wait_ready)

        self.on_state('Sending…')

        session = self.client.current_session(instance=instance,
                                              timeout=self.client.DEFAULT_TIMEOUT)
        if session:
            self.last_session = session

        reply = None
        code = self.client.UNCERTAIN
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            code, reply, error = self.client.send(
                text, request_id=request_id, when='step',
                session=self.last_session, instance=instance)
            if code == self.client.OK:
                break
            if code == self.client.REJECTED:
                break
            if attempt < self.MAX_ATTEMPTS:
                self.log(f'Send uncertain (attempt {attempt}): {error}; '
                         f'retrying with same id {request_id}')
        if code != self.client.OK and code != self.client.REJECTED:
            # Uncertain only: the gateway may have admitted, so query the
            # receipt before giving up. A permanent rejection is final —
            # querying it could resurrect a discarded entry as accepted.
            code, reply, error = self.client.status(request_id=request_id,
                                                    instance=instance)
        return self._finalize(request_id, text, code, reply)

    # -- launch-when-absent (task 3.2) --------------------------------------
    def _launch_and_deliver(self, request_id, text, runtime_dir=None,
                            launch=None, wait_ready=None):
        """Zero live instances: serialized terminal launch, bounded readiness
        polling, session revalidation, then send to the new instance."""
        client = self.client
        # NOTE: bind the client methods explicitly. A bare attribute reference
        # (client.wait_for_ready) would be None when a test fake only defines
        # some of the seams, and `None or x` does NOT fall through to x — it
        # keeps the left side. Explicit binding + an is-None check is safe for
        # both real modules and partial fakes.
        _launch = client.launch_tui if hasattr(client, 'launch_tui') else None
        _wait = client.wait_for_ready if hasattr(client, 'wait_for_ready') else None
        launch = launch or (_launch and (lambda rd: _launch(runtime_dir=rd)))
        wait_ready = wait_ready or (_wait and (lambda tok: _wait(tok)))
        self.on_state(self.LAUNCH_BADGE)
        try:
            token, pid = launch(runtime_dir)
        except Exception as exc:
            reason = 'launch_failed'
            error = f'terminal launch failed: {exc}'
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        self.log(f'{request_id}: launched TUI instance {token} (pid {pid}); '
                 f'waiting for admission readiness')
        if wait_ready is None:
            reason = 'launch_failed'
            error = 'no readiness probe available (client.wait_for_ready missing)'
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        ready = wait_ready(token)
        if not ready:
            reason = 'launch_timeout'
            error = (f'instance {token} not admission-ready within '
                     f'{client.READY_TIMEOUT}s')
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        # Session identity captured right after readiness; revalidated again
        # inside deliver_and_launch before submit — a changed session rejects
        # rather than silently rerouting.
        session = client.current_session(instance=token,
                                         timeout=client.DEFAULT_TIMEOUT)
        if session:
            self.last_session = session
        self.on_state('Sending…')
        try:
            code, reply, error = client.deliver_and_launch(
                text, request_id=request_id, session=session)
        except client.SessionMismatchError as exc:
            reason = 'session_changed'
            error = f'session changed after launch: {exc}; transcript kept for review'
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {exc}; transcript kept for review')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        if code != client.OK and code != client.REJECTED:
            code, reply, error = client.status(request_id=request_id,
                                               instance=token)
        return self._finalize(request_id, text, code, reply)

    def _finalize(self, request_id, text, code, reply):
        reply = reply if isinstance(reply, dict) else {}
        status_value = reply.get('status')
        if code == self.client.OK and status_value in ('accepted', 'pending',
                                                       'injected', 'paused'):
            label = {'accepted': 'Queued', 'pending': 'Queued',
                     'injected': 'Submitted', 'paused': 'Queued'}.get(
                status_value, 'Queued')
            detail = ''
            if status_value == 'paused':
                detail = 'queue paused'
            self._update(request_id, label.lower(), detail)
            self.log(f'{request_id}: {status_value} (session '
                     f'{reply.get("session_id", "?")})')
            self.on_state(label)
            self.on_close()
            return label
        if code == self.client.REJECTED:
            reason = reply.get('code') or (reply.get('message') or '').strip() \
                or 'rejected'
            reason = re.sub(r'\s+', ' ', reason)[:80]
            self._update(request_id, f'rejected:{reason}', '')
            self.log(f'{request_id}: permanent rejection: {reason}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        # Uncertain after retries AND receipt query: keep visible, no replay.
        self._update(request_id, 'uncertain', 'no confirmed receipt')
        self.log(f'{request_id}: no confirmed receipt; kept in outbox for review')
        self.on_state('Failed: no receipt')
        self.on_close()
        return 'failed'

    # -- full capture lifecycle ---------------------------------------------
    def finish_capture(self, runtime_dir=None):
        """Stop Hex, then deliver the transcript if we still should."""
        self.on_state('Transcribing…')
        try:
            rc, stdout, stderr = self.stop_hex()
        except Exception as exc:
            self.log('Hex stop failed: ' + str(exc))
            self.on_state('Failed: stop error')
            self.on_close()
            return 'failed'
        if rc == self.NO_SPEECH_EXIT:
            # No speech: close quietly, no outbox entry.
            self.log('No speech captured; closing')
            self.on_close()
            return 'idle'
        if rc != 0:
            self.log('Hex stop failed: ' + (stderr or f'exit {rc}'))
            self.on_state('Failed: stop error')
            self.on_close()
            return 'failed'
        text = stdout
        if not text.strip():
            self.log('Empty transcript; closing')
            self.on_close()
            return 'idle'
        # Mode may have changed while we recorded: don't deliver silently.
        if not self.mode_check():
            # Nothing was persisted yet (we persist inside deliver()), so just
            # record the capture for manual review and do not send it.
            request_id = str(uuidlib.uuid4())
            self._persist(request_id, text.rstrip('\n'), 'mode-changed',
                          'mode left squid during capture; not delivered')
            self.log('Mode changed during capture; keeping transcript, not delivering')
            self.on_state('Failed: mode changed')
            self.on_close()
            return 'failed'
        return self.deliver(text, runtime_dir)


def _lazy_gi():
    """Import GTK/Xlib only at runtime so the module stays importable in
    headless/CI environments (tests exercise DeliveryController instead)."""
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    from gi.repository import Gtk, Gdk, GdkPixbuf, GLib
    from Xlib import display, XK
    return Gtk, Gdk, GdkPixbuf, GLib, display, XK


class Sponge:
    def __init__(self):
        Gtk, Gdk, GdkPixbuf, GLib, xdisplay, XK = _lazy_gi()
        self.Gtk, self.Gdk, self.GLib = Gtk, Gdk, GLib
        self.XK = XK
        self.x = xdisplay.Display()
        self.hotkey = load_hotkey()
        self._hotkey_mtime = self._hotkey_file_mtime()
        self._hotkey_check_at = 0.0
        # Flatten every alternate across all slots into one keysym->code map.
        self.codes = {n: self.x.keysym_to_keycode(XK.string_to_keysym(n))
                      for slot in self.hotkey for n in slot}
        self.state = 'idle'
        self.held = False
        self.audio_mute = None  # (sink, (was_muted, volume)) while hotkey held
        self.meter = None
        self.audio_target = 0.0
        self.audio_level = 0.0
        self.ripples = []
        self.last_ripple = 0.0
        self.delivery = DeliveryController(
            on_state=lambda label: self.GLib.idle_add(
                lambda: (self.label.set_text(label), False)[1]),
            on_close=lambda: self.GLib.idle_add(self.close),
            log=lambda msg: print(msg, flush=True))
        self.win = Gtk.Window(title='Hex Sponge')
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.set_keep_above(True)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)
        self.win.set_accept_focus(False)
        self.win.set_focus_on_map(False)
        self.win.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        # RGBA surface keeps the rounded corners genuinely transparent.
        self.win.set_app_paintable(True)
        visual = self.win.get_screen().get_rgba_visual()
        if visual is not None:
            self.win.set_visual(visual)
        self.win.set_name('squid-sponge')
        self.win.connect('draw', self.draw_card)
        css = Gtk.CssProvider()
        css.load_from_data(b'''
            #squid-sponge { background-color: transparent; }
            #squid-sponge label {
                color: #f5e8d5;
                font-size: 12px;
                font-weight: 600;
            }
        ''')
        Gtk.StyleContext.add_provider_for_screen(
            self.win.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_border_width(40)
        box.set_size_request(192, -1)
        box.add(Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_size(str(ICON), 96, 96)))
        self.label = Gtk.Label(label='Listening')
        box.add(self.label)
        self.win.add(box)
        self.win.connect('delete-event', lambda *_: True)
        GLib.timeout_add(20, self.poll)
        GLib.timeout_add(INBOX_POLL_MS, self._inbox_tick)
        GLib.timeout_add(33, self.animate)
        hot = '+'.join('/'.join(n.split('_')[-1] for n in slot)
                       for slot in self.hotkey
                       if not any('Control' in n or 'Shift' in n for n in slot))
        print(f'Ready: SQUID mode / Ctrl+Shift+{hot} / Hex stop --print / '
              'acknowledged queue delivery / no focus changes', flush=True)

    def draw_card(self, widget, cr):
        import cairo
        width, height = widget.get_allocated_width(), widget.get_allocated_height()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        def rounded(inset, radius=22.0):
            cr.new_path()
            for cx, cy, start in (
                (width-inset-radius, inset+radius, -math.pi/2),
                (width-inset-radius, height-inset-radius, 0),
                (inset+radius, height-inset-radius, math.pi/2),
                (inset+radius, inset+radius, math.pi),
            ):
                cr.arc(cx, cy, radius, start, start+math.pi/2)
            cr.close_path()
        now = time.monotonic()
        # Speech launches softly expanding rounded-square rings.
        for born, strength in self.ripples:
            progress = min(1.0, (now-born)/0.85)
            rounded(20.0 - 16.0*progress, 22.0 + 8.0*progress)
            cr.set_source_rgba(1.0, 0.55+0.15*strength, 0.12,
                               (1.0-progress)**2 * strength * 0.6)
            cr.set_line_width(1.2 + 1.6*(1-progress))
            cr.stroke()
        for spread in (12, 8, 4):
            rounded(20-spread/2)
            cr.set_source_rgba(1.0, 0.58, 0.14, self.audio_level*0.035)
            cr.set_line_width(spread)
            cr.stroke()
        rounded(20)
        cr.set_source_rgba(0.09, 0.095, 0.12, 0.97)
        cr.fill_preserve()
        cr.set_source_rgba(1.0, 0.65+0.15*self.audio_level, 0.18,
                           0.70+0.30*self.audio_level)
        cr.set_line_width(2.0+self.audio_level)
        cr.stroke()
        return False

    def start_meter(self):
        # Meter the same default source configured in Hex. Never save audio.
        try:
            settings = json.loads((HOME / '.local/share/hex/settings.json').read_text())
            mic = settings.get('microphone')
            # Voice glow fix (2026-12-08): the old guard bailed out whenever
            # ANY 'microphone' key was present, so Hex's default "auto" value
            # killed the meter — audio_level stayed 0 and the ripple effect
            # never fired. Now we only skip when Hex is pinned to a specific
            # non-auto source; "auto"/empty/absent means the default source,
            # which pulsesrc meters correctly.
            if mic not in (None, 'auto', ''):
                print('Voice glow unavailable: Hex uses a custom microphone', flush=True)
                return
            gi = __import__('gi')
            gi.require_version('Gst', '1.0')
            from gi.repository import Gst
            Gst.init(None)
            self.meter = Gst.parse_launch(
                'pulsesrc ! audioconvert ! level interval=33000000 post-messages=true ! fakesink sync=false')
            bus = self.meter.get_bus()
            bus.add_signal_watch()
            bus.connect('message', self.meter_message)
            self.meter.set_state(Gst.State.PLAYING)
        except Exception as exc:
            print('Voice glow unavailable: ' + str(exc), flush=True)
            self.stop_meter()

    def meter_message(self, bus, message):
        from gi.repository import Gst
        if message.type == Gst.MessageType.ERROR:
            print('Voice meter error: ' + str(message.parse_error()[0]), flush=True)
            self.stop_meter()
            return
        structure = message.get_structure()
        if structure and structure.get_name() == 'level':
            values = structure.get_value('rms')
            db = max(values) if values else -100.0
            self.audio_target = min(1.0, max(0.0, (db+48.0)/36.0)) if math.isfinite(db) else 0.0

    def stop_meter(self):
        if self.meter is not None:
            from gi.repository import Gst
            self.meter.set_state(Gst.State.NULL)
            self.meter.get_bus().remove_signal_watch()
            self.meter = None
        self.audio_target = 0.0

    def animate(self):
        if not self.win.get_visible():
            return True
        target = self.audio_target if self.state == 'recording' else 0.0
        self.audio_level += (target-self.audio_level)*(0.5 if target>self.audio_level else 0.12)
        now = time.monotonic()
        self.ripples = [(t,v) for t,v in self.ripples if now-t < 0.85]
        if self.state == 'recording' and self.audio_level > 0.12 and now-self.last_ripple > 0.22:
            self.ripples.append((now,self.audio_level))
            self.last_ripple = now
        self.win.queue_draw()
        return True

    def command(self, action, callback):
        import threading

        def worker():
            try:
                cmd = ['hex', 'dictation', action]
                if action == 'stop':
                    cmd.append('--print')
                r = run(cmd)
                ok = r.returncode == 0
                detail = r.stdout if ok and action == 'stop' else r.stderr.strip()
            except (OSError, subprocess.TimeoutExpired) as exc:
                ok, detail = False, str(exc)
            self.GLib.idle_add(callback, ok, detail)
        threading.Thread(target=worker, daemon=True).start()

    def _inbox_tick(self):
        """Poll the streamed-audio inbox. Each complete *.wav is moved to
        processing/ exactly once (atomic rename = no double pickup), then
        transcribed + delivered on a worker thread. Files left in
        processing/ by a crash are swept back on the next tick."""
        try:
            INBOX.mkdir(parents=True, exist_ok=True)
            INBOX_PROCESSING.mkdir(parents=True, exist_ok=True)
        except OSError:
            return True
        # Crash recovery: only files STUCK a long time go back to inbox.
        # Never sweep files being processed right now (that race re-delivers).
        cutoff = time.time() - 300
        for stuck in INBOX_PROCESSING.glob('*.wav'):
            try:
                if stuck.stat().st_mtime > cutoff:
                    continue  # in flight; leave it alone
                sidecar = stuck.with_suffix('.attachments')
                if sidecar.exists():
                    sidecar.rename(INBOX / sidecar.name)
                stuck.rename(INBOX / stuck.name)
                self.delivery.log(f'Recovered stuck capture: {stuck.name}')
            except OSError:
                pass
        for wav in sorted(INBOX.glob('*.wav')):
            try:
                wav.rename(INBOX_PROCESSING / wav.name)
                # The worker reads metadata beside the processing WAV.
                sidecar = wav.with_suffix('.attachments')
                if sidecar.exists():
                    sidecar.rename(INBOX_PROCESSING / sidecar.name)
            except OSError:
                continue  # lost the race; another tick has it
            threading.Thread(target=self._process_inbox_wav,
                             args=(INBOX_PROCESSING / wav.name,),
                             daemon=True).start()
        return True

    def _process_inbox_wav(self, path):
        try:
            result = self.delivery.finish_from_file(path)
            self.delivery.log(f'Inbox capture {path.name}: {result}')
        except Exception as exc:  # noqa: BLE001 — never kill the watcher
            self.delivery.log(f'Inbox capture {path.name} crashed: {exc}')
        finally:
            try:
                path.unlink()
            except OSError:
                pass
            try:
                path.with_suffix('.attachments').unlink(missing_ok=True)
            except OSError:
                pass

    def _hotkey_file_mtime(self):
        try:
            return HOTKEY_FILE.stat().st_mtime_ns
        except OSError:
            return 0

    def _reload_hotkey_if_changed(self):
        """Hot-reload the chord when the settings file changes (no restart).

        The mtime stat is throttled to at most once per second — the 20ms key
        poll must not pay a filesystem cost 50x/sec for a file that only
        changes when hand-edited.
        """
        XK = self.XK
        now = time.monotonic()
        if now - self._hotkey_check_at < 1.0:
            return
        self._hotkey_check_at = now
        mtime = self._hotkey_file_mtime()
        if mtime == self._hotkey_mtime:
            return
        self._hotkey_mtime = mtime
        new_hotkey = load_hotkey()
        new_codes = {n: self.x.keysym_to_keycode(XK.string_to_keysym(n))
                     for slot in new_hotkey for n in slot}
        bad = [n for n, c in new_codes.items() if not c]
        if bad:
            print(f'Hotkey reload ignored — unresolved keysyms: {bad}', flush=True)
            return
        self.hotkey = new_hotkey
        self.codes = new_codes
        hot = '+'.join('/'.join(n.split('_')[-1] for n in slot)
                       for slot in new_hotkey
                       if not any('Control' in n or 'Shift' in n for n in slot))
        print(f'Hotkey reloaded: Ctrl+Shift+{hot}', flush=True)

    def poll(self):
        self._reload_hotkey_if_changed()
        bits = self.x.query_keymap()
        def down(n):
            c = self.codes[n]
            return bool(c and bits[c // 8] & (1 << (c % 8)))
        # A slot is satisfied when ANY of its alternate keysyms is down.
        held = all(any(down(n) for n in slot) for slot in self.hotkey)
        if held and not self.held and self.state == 'idle' and squid_mode():
            # Show the sponge UI immediately (synchronous — paints as soon
            # as the poll thread returns to the GTK main loop).
            self.win.show_all()
            self._center_window()
            self.state = 'starting'
            self.label.set_text('Listening')
            # Everything else runs on a worker thread so the GTK main loop
            # is never blocked and the window keeps animating.
            import threading as _th
            _th.Thread(target=self._start_sequence, daemon=True).start()
        if self.state == 'recording' and not held:
            self.state = 'finishing'
            self.stop_meter()
            self.label.set_text('Transcribing…')
            # Unmute BEFORE stopping Hex so its end click plays un-muted.
            if self.audio_mute is not None:
                try:
                    restore_sink(self.audio_mute)
                except Exception as exc:  # noqa: BLE001
                    print(f'Audio restore failed (ignored): {exc}', flush=True)
                self.audio_mute = None
            self.command('stop', self.stopped)
        elif not held and self.audio_mute is not None:
            # Key released in any other state: restore exactly what was playing.
            try:
                restore_sink(self.audio_mute)
            except Exception as exc:  # noqa: BLE001
                print(f'Audio restore failed (ignored): {exc}', flush=True)
            self.audio_mute = None
        self.held = held
        return True

    def _start_sequence(self):
        """Worker: start Hex NOW (plays its own click) -> wait 200 ms -> mute.
        Voice silence runs in parallel — it must never delay the click."""
        import threading
        threading.Thread(target=self._silence_best_effort, daemon=True).start()
        self.command('start', self.started)
        time.sleep(0.2)
        try:
            self.audio_mute = mute_default_sink()
        except Exception as exc:  # noqa: BLE001
            print(f'Audio mute failed (ignored): {exc}', flush=True)

    def _silence_best_effort(self):
        try:
            self.delivery.silence_voice()
        except Exception as exc:  # noqa: BLE001
            print(f'Voice silence failed (ignored): {exc}', flush=True)

    def _center_window(self):
        """Position the window centered on the built-in panel."""
        d = self.Gdk.Display.get_default()
        screen = self.win.get_screen()
        panel = next((i for i in range(screen.get_n_monitors())
                      if (screen.get_monitor_plug_name(i) or '').lower().startswith(
                          ('edp', 'lvds', 'dsi'))), None)
        if panel is not None:
            g = screen.get_monitor_geometry(panel)
        else:
            monitor = d.get_primary_monitor() or d.get_monitor(0)
            g = monitor.get_geometry()
        width, height = self.win.get_size()
        self.win.move(g.x + (g.width - width) // 2, g.y + (g.height - height) // 2)

    def started(self, ok, detail):
        if ok:
            self.state = 'recording'
            self.start_meter()
            print('Recording started', flush=True)
        else:
            print('Hex start failed: ' + detail, flush=True)
            self.close()
        return False

    def stopped(self, ok, detail):
        # Stop already ran in the key-poll worker; hand the transcript to the
        # delivery controller on its own worker thread (UI stays responsive).
        import threading
        if not ok:
            print('No transcript / stop failed: ' + detail, flush=True)
            self.close()
            return False
        text = detail
        if not text.strip():
            print('Empty transcript', flush=True)
            self.close()
            return False
        self.state = 'delivering'
        self.label.set_text('Sending…')

        def worker():
            # Re-check mode after stop: if it left squid mid-capture, record
            # the entry as mode-changed and do not send it.
            if not squid_mode():
                request_id = str(uuidlib.uuid4())
                self.delivery._persist(request_id, text.rstrip('\n'),
                                       'mode-changed',
                                       'mode left squid during capture; not delivered')
                print('Mode changed during capture; keeping transcript, not delivering',
                      flush=True)
                self.GLib.idle_add(lambda: (self.label.set_text('Failed: mode changed'),
                                            self.close())[1])
                return
            self.delivery.deliver(text)
        threading.Thread(target=worker, daemon=True).start()
        return False

    def close(self):
        self.stop_meter()
        self.audio_level = 0.0
        self.ripples.clear()
        # Safety net: if we ever close while still muted (e.g. key-up missed),
        # never leave the system silent.
        if self.audio_mute is not None:
            try:
                restore_sink(self.audio_mute)
            except Exception as exc:  # noqa: BLE001
                print(f'Audio restore failed (ignored): {exc}', flush=True)
            self.audio_mute = None
        self.win.hide()
        self.state = 'idle'
        return False


if __name__ == '__main__':
    app = Sponge()
    app.Gtk.main()
