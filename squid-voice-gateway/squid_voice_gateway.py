#!/usr/bin/env python3
"""squid-voice-gateway — minimal remote control for squid-sponge.

A tiny HTTP daemon (stdlib only) that lets a remote client (the deck
companion, a phone, curl) start and stop sponge dictation:

    POST /start          → hex dictation start  (sponge begins capture)
    POST /stop           → hex dictation stop --print; transcript is
                           delivered to the live Squid-OS TUI via the
                           squid-os input gateway (same pipeline sponge uses)
    GET  /status         → {"state": "idle"|"recording", ...}

Design rules (see DESIGN.md):
  - Thin orchestrator: moves bytes, calls two engines (Hex STT, squid-os
    delivery). No DSP, no audio math.
  - Reuses sponge's proven primitives: `hex dictation` CLI + squid_client
    delivery. No duplicated pipeline logic.
  - One capture at a time; concurrent /start while recording is a no-op,
    /stop while idle is a clean no-op. Idempotent by construction.
  - Binds 127.0.0.1 only. Remote exposure is Tailscale's job, not this
    daemon's.
"""
import json
import os
import subprocess
import sys
import threading
import time
import uuid as uuidlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ── config ───────────────────────────────────────────────────────────────────
HOST = os.environ.get('VOICE_GATEWAY_HOST', '127.0.0.1')
PORT = int(os.environ.get('VOICE_GATEWAY_PORT', '8820'))
STOP_TIMEOUT = 20        # ceiling for `hex dictation stop --print` (s)
START_TIMEOUT = 15       # ceiling for `hex dictation start` (s)
LOG_PREFIX = 'voice-gw'

# squid_client lives next to the deployed sponge script.
sys.path.insert(0, str(Path.home() / '.local' / 'bin'))
try:
    import squid_client
except ImportError:
    squid_client = None

# ── sponge hotkey triggering ─────────────────────────────────────────────────
# The gateway drives SPONGE, not Hex directly: pressing the real hotkey chord
# makes sponge do its full start sequence (avatar card, mute, hex start) and
# releasing it triggers sponge's stop path. Same UX as a physical press.
HOTKEY_FILE = Path.home() / '.config' / 'squid-sponge' / 'hotkey'
DEFAULT_CHORD = ('Control_L', 'Shift_L', 'Super_L')


def load_chord():
    """Read the trigger chord exactly like sponge does (one line per slot,
    '|' separates alternates; first alternate of each slot is used)."""
    try:
        lines = [l.strip() for l in HOTKEY_FILE.read_text().splitlines()
                 if l.strip()]
        return [l.split('|')[0] for l in lines] or list(DEFAULT_CHORD)
    except OSError:
        return list(DEFAULT_CHORD)


def _xdotool(*args):
    return subprocess.run(['xdotool'] + list(args),
                          capture_output=True, text=True, timeout=5)


def press_chord():
    chord = load_chord()
    for key in chord:
        r = _xdotool('keydown', key)
        if r.returncode != 0:
            # release whatever we already pressed, then report
            for k in chord:
                _xdotool('keyup', k)
            raise RuntimeError(f'xdotool keydown {key} failed: {r.stderr.strip()}')
    print(f'{LOG_PREFIX}: chord pressed ({"+".join(chord)})', flush=True)


def release_chord():
    chord = load_chord()
    for key in reversed(chord):
        _xdotool('keyup', key)
    print(f'{LOG_PREFIX}: chord released', flush=True)


# ── capture state ────────────────────────────────────────────────────────────
class Capture:
    """One-at-a-time capture state machine.

    idle → recording → idle. All transitions happen under the lock; the
    blocking hex/CLI work happens OUTSIDE the lock so /status stays fast.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.state = 'idle'          # idle | recording
        self.started_at = None
        self.last_transcript = None
        self.last_delivery = None    # squid_client receipt or error string
        self.last_error = None

    def try_start(self):
        with self._lock:
            if self.state != 'idle':
                return False
            self.state = 'starting'
        try:
            press_chord()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.state = 'idle'
                self.last_error = str(exc)
            return False
        # Sponge polls the keymap every ~33 ms; give it a moment to pick up
        # the chord and begin its own start sequence (card, mute, hex start).
        time.sleep(0.4)
        with self._lock:
            self.state = 'recording'
            self.started_at = time.time()
            self.last_error = None
        return True

    def stop(self):
        """Stop the capture, transcribe, deliver. Returns (ok, detail)."""
        with self._lock:
            if self.state != 'recording':
                return True, 'not recording; nothing to stop'
            self.state = 'stopping'
        try:
            release_chord()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.state = 'idle'
                self.last_error = str(exc)
            return False, str(exc)
        # Sponge owns the rest: its key-up poll stops hex, transcribes, and
        # delivers the transcript to Squid-OS through its own pipeline. The
        # gateway cannot observe sponge's internals, so success is defined as
        # "chord released cleanly" — sponge always handles (and logs) the
        # stop itself. Brief settle delay keeps /status from racing.
        time.sleep(0.5)
        with self._lock:
            self.state = 'idle'
            self.last_error = None
        return True, 'stop handed to sponge pipeline'

    def snapshot(self):
        with self._lock:
            return {
                'state': self.state,
                'started_at': self.started_at,
                'last_transcript': self.last_transcript,
                'last_delivery': self.last_delivery,
                'last_error': self.last_error,
            }


CAPTURE = Capture()


def _deliver(text):
    """Deliver a transcript to the live Squid-OS TUI (sponge's pipeline)."""
    if squid_client is None:
        return 'delivery unavailable: squid_client not importable'
    try:
        request_id = str(uuidlib.uuid4())
        receipt = squid_client.discover_and_send(
            text, request_id=request_id, when='step')
        return json.dumps(receipt) if isinstance(receipt, dict) else str(receipt)
    except Exception as exc:  # noqa: BLE001 — delivery must never crash the gw
        return f'delivery failed: {exc}'


# ── HTTP ─────────────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    server_version = 'squid-voice-gateway/0.1'

    def log_message(self, fmt, *args):
        print(f'{LOG_PREFIX}: {fmt % args}', flush=True)

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/status':
            self._json(CAPTURE.snapshot())
            return
        if path == '/health':
            self._json({'ok': True})
            return
        self._json({'error': 'not found'}, 404)

    def do_POST(self):
        path = self.path.split('?')[0]
        if path == '/start':
            if CAPTURE.try_start():
                self._json({'ok': True, 'state': 'recording'})
            else:
                snap = CAPTURE.snapshot()
                busy = snap['state'] in ('recording', 'starting', 'stopping')
                self._json({'ok': False, 'busy': busy,
                            'error': snap['last_error']},
                           409 if busy else 500)
            return
        if path == '/stop':
            ok, detail = CAPTURE.stop()
            snap = CAPTURE.snapshot()
            self._json({'ok': ok, 'transcript': snap['last_transcript'],
                        'delivery': snap['last_delivery'],
                        'detail': detail})
            return
        self._json({'error': 'not found'}, 404)


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f'{LOG_PREFIX}: listening on http://{HOST}:{PORT} '
          f'(start/stop/status/health)', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
