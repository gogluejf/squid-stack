#!/usr/bin/env python3
"""squid-voice-gateway — minimal remote control for squid-sponge.

A tiny HTTP daemon (stdlib only) that lets a remote client (the deck
companion, a phone, curl) start and stop sponge dictation:

    POST /start          → hex dictation start  (sponge begins capture)
    POST /stop           → hex dictation stop --print; transcript is
                           delivered to the live Squid-OS TUI via the
                           squid-os input gateway (same pipeline sponge uses)
    GET  /status         → {"state": "idle"|"recording", ...}

WS control channel ({"cmd":"start"|"stop"|"status"}) plus STREAMED audio:
{"cmd":"stream_start"} begins a streamed capture (binary PCM frames are
accumulated), {"cmd":"stream_stop"} writes the finished WAV into sponge's
inbox. Sponge's watcher transcribes it (`hex transcribe`) and delivers through
its existing pipeline. The gateway calls NO hex and NO squid_client for
streamed audio — sponge owns transcription + delivery (DESIGN.md: no
duplicated pipeline). No virtual sinks or chord presses: nothing
audio-stack-specific, so this ports anywhere.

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
import base64
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import threading
import time
import uuid as uuidlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ── config ───────────────────────────────────────────────────────────────────
# Bind address. Default 0.0.0.0 so the gateway is reachable from the LAN and
# tailnet (phone pane). Access control is deferred to bearer-token auth (see
# DESIGN.md) — on a trusted home/tailnet network this is acceptable interim.
# Override with VOICE_GATEWAY_HOST (e.g. 127.0.0.1 for loopback-only).
HOST = os.environ.get('VOICE_GATEWAY_HOST', '0.0.0.0')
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


# ── Audio IN — streamed mic → WAV → sponge inbox ────────────────────────────
# The pane streams mic PCM as binary WS frames. The gateway accumulates them
# and, on stream_stop, writes a WAV into sponge's inbox (~/.local/state/
# squid-sponge/inbox). Sponge's watcher transcribes it (`hex transcribe`) and
# delivers through its existing pipeline. The gateway calls NO hex and NO
# squid_client: sponge owns transcription + delivery (DESIGN.md: no duplicated
# pipeline). No virtual sinks, no default-source games, no chord presses —
# nothing audio-stack-specific, so this ports anywhere.
AUDIO_RATE = 48000
AUDIO_CHANNELS = 1
AUDIO_MAX_FRAME = 48000 * 2 * 4  # 4 s of mono s16le
SPONGE_INBOX = Path.home() / '.local/state/squid-sponge/inbox'


def wav_bytes(pcm: bytes, rate=AUDIO_RATE, channels=AUDIO_CHANNELS):
    """Wrap raw s16le PCM in a minimal WAV container (stdlib struct only)."""
    byte_rate = rate * channels * 2
    return (b'RIFF' + struct.pack('<I', 36 + len(pcm)) + b'WAVE'
            + b'fmt ' + struct.pack('<IHHIIHH', 16, 1, channels, rate,
                                    byte_rate, channels * 2, 16)
            + b'data' + struct.pack('<I', len(pcm)) + pcm)


class AudioIn:
    """Accumulates streamed mic PCM for ONE active capture. On stop(), writes
    the WAV atomically (*.part → rename) into sponge's inbox."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pcm = []
        self.active = False
        self.frames = 0
        self.bytes_total = 0
        self.error = None

    def start(self):
        with self._lock:
            if self.active:
                return False, 'already streaming'
            self.active = True
            self._pcm = []
            self.frames = 0
            self.bytes_total = 0
            self.error = None
        return True, 'streaming started'

    def feed(self, pcm: bytes):
        with self._lock:
            if not self.active:
                return False
            if len(pcm) > AUDIO_MAX_FRAME or len(pcm) % 2:
                self.error = 'frame too large or malformed'
                return False
            self.frames += 1
            self.bytes_total += len(pcm)
            self._pcm.append(pcm)
            return True

    def finish(self, attachments=None):
        """Write the accumulated WAV into sponge's inbox. Returns the reply
        dict. Atomic: write *.part then rename, so sponge only ever sees
        complete files. `attachments` (optional) lists the server ids of
        files uploaded for THIS capture — written as a .attachments
        sidecar so sponge attaches only those, never sweeps the inbox."""
        with self._lock:
            if not self.active:
                return {'ok': False, 'error': 'not streaming'}
            self.active = False
            pcm = b''.join(self._pcm)
            self._pcm = []
        if not pcm:
            return {'ok': True, 'captured': False,
                    'detail': 'no audio received; nothing dropped'}
        # Minimum capture length: 48kHz mono s16le = 96000 bytes/second.
        # Anything under 1 second is a mistap/fragment — discard it.
        MIN_PCM_BYTES = AUDIO_RATE * AUDIO_CHANNELS * 2
        if len(pcm) < MIN_PCM_BYTES:
            return {'ok': True, 'captured': False,
                    'detail': f'too short ({len(pcm)} bytes < {MIN_PCM_BYTES}); '
                              'nothing dropped'}
        try:
            SPONGE_INBOX.mkdir(parents=True, exist_ok=True)
            name = f'stream-{uuidlib.uuid4().hex[:12]}'
            part = SPONGE_INBOX / f'{name}.part'
            final = SPONGE_INBOX / f'{name}.wav'
            part.write_bytes(wav_bytes(pcm))
            # Publish metadata before the WAV becomes visible to sponge.
            sidecar = SPONGE_INBOX / f'{name}.attachments'
            sidecar_part = sidecar.with_suffix('.attachments.part')
            sidecar_part.write_text('\n'.join(attachments or []))
            sidecar_part.rename(sidecar)
            part.rename(final)
        except OSError as exc:
            return {'ok': False, 'error': f'inbox write failed: {exc}'}
        return {'ok': True, 'captured': True,
                'detail': f'wav dropped for sponge: {final.name}'}

    def snapshot(self):
        with self._lock:
            return {'streaming': self.active, 'frames': self.frames,
                    'bytes': self.bytes_total, 'error': self.error}


AUDIO = AudioIn()

# ── Audio OUT — TTS tee to open sockets ─────────────────────────────────────
# squid-tts serves raw streaming PCM (POST /tts/raw, chunked, sample rate in
# X-Tts-Sample-Rate). The gateway pulls it and re-emits the chunks as binary
# WS frames to every registered client — the socket being open IS the
# "remote is listening" registration (DESIGN.md). No DSP: bytes in, bytes
# out. A client that drops mid-stream simply stops receiving.
TTS_URL = os.environ.get('SQUID_TTS_URL', 'http://127.0.0.1:8811')
TTS_CHUNK = 16384
# Sample rate the pane should expect for Option A relays. The say CLI reads
# the real rate from squid-tts and forwards it in the /audio stream; this is
# only the default announced up-front on the /tee decision.
TTS_SAMPLE_RATE = 24000


def audio_chunk_rate_from_cli(headers):
    try:
        return int(headers.get('X-Tts-Sample-Rate', TTS_SAMPLE_RATE))
    except (TypeError, ValueError):
        return TTS_SAMPLE_RATE


def tts_tee(text: str):
    """Fetch streaming PCM from squid-tts and broadcast it to all clients."""
    import urllib.request
    req = urllib.request.Request(
        f'{TTS_URL}/tts/raw',
        data=json.dumps({'text': text, 'language': 'auto'}).encode(),
        headers={'Content-Type': 'application/json'})
    try:
        with CLIENTS_LOCK:
            n_clients = len(CLIENTS)
        if n_clients == 0:
            print(f'{LOG_PREFIX}: speak skipped — no listening clients',
                  flush=True)
            return
        ws_send_text_all(json.dumps({'cmd': 'tts_start', 'text': text}))
        with urllib.request.urlopen(req, timeout=60) as resp:
            rate = resp.headers.get('X-Tts-Sample-Rate', '44100')
            # Tell clients the format ONCE, before the audio chunks.
            ws_broadcast_text(json.dumps(
                {'cmd': 'tts_format', 'sample_rate': int(rate),
                 'channels': 1, 'format': 's16le'}))
            while True:
                chunk = resp.read(TTS_CHUNK)
                if not chunk:
                    break
                ws_broadcast_binary(chunk)
        ws_broadcast_text(json.dumps({'cmd': 'tts_done'}))
        print(f'{LOG_PREFIX}: tts tee complete ({len(text)} chars)',
              flush=True)
    except Exception as exc:  # noqa: BLE001 — tee must never crash the gw
        print(f'{LOG_PREFIX}: tts tee failed: {exc}', flush=True)
        ws_broadcast_text(json.dumps({'cmd': 'tts_error', 'error': str(exc)}))


def ws_send_text_all(text):
    with CLIENTS_LOCK:
        conns = list(CLIENTS)
    for c in conns:
        try:
            ws_send_text(c, text)
        except OSError:
            pass


def ws_broadcast_text(text):
    ws_send_text_all(text)


# ── WebSocket (control channel) ──────────────────────────────────────────────
# Minimal stdlib WebSocket endpoint for the CONTROL channel: text frames in
# ({"cmd":"start"|"stop"|"status"}), JSON text frames out. Audio streaming
# (binary frames) is a future phase; for now binary frames are rejected.
# Hand-rolled to keep the gateway stdlib-only (its design rule).
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

# Registered control-channel clients. An open socket IS the "remote is
# listening" registration (DESIGN.md): TTS audio is teed to ALL of them as
# binary frames; a client that drops simply stops receiving (the tee loop
# errors out per-connection and moves on).
CLIENTS = []
CLIENTS_LOCK = threading.Lock()


def ws_send_binary(conn, payload: bytes):
    """Send one binary frame (server→client, unmasked per RFC)."""
    header = bytearray([0x82])  # FIN + binary opcode
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack('>H', n))
    else:
        header.append(127)
        header.extend(struct.pack('>Q', n))
    try:
        conn.sendall(bytes(header) + payload)
    except OSError:
        pass  # client gone; the tee loop skips it


def ws_broadcast_binary(payload: bytes):
    with CLIENTS_LOCK:
        conns = list(CLIENTS)
    for c in conns:
        ws_send_binary(c, payload)


def ws_accept_key(client_key):
    digest = hashlib.sha1((client_key + WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def ws_send_text(conn, text):
    """Send one text frame (server→client, unmasked per RFC)."""
    payload = text.encode('utf-8')
    header = bytearray([0x81])  # FIN + text opcode
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack('>H', n))
    else:
        header.append(127)
        header.extend(struct.pack('>Q', n))
    conn.sendall(bytes(header) + payload)


def ws_recv_frame(conn):
    """Read one frame. Returns (opcode, payload) or raises on error/close."""
    def recvn(n):
        buf = b''
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError('connection closed')
            buf += chunk
        return buf

    b1, b2 = recvn(2)
    opcode = b1 & 0x0F
    masked = b2 & 0x80
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack('>H', recvn(2))[0]
    elif length == 127:
        length = struct.unpack('>Q', recvn(8))[0]
    mask = recvn(4) if masked else None
    payload = recvn(length) if length else b''
    if masked and mask:
        payload = bytes(p ^ mask[i % 4] for i, p in enumerate(payload))
    return opcode, payload


def ws_handle_control(conn, cmd_obj):
    """Execute a control command against the shared CAPTURE machine and
    return the JSON reply object."""
    cmd = cmd_obj.get('cmd')
    if cmd == 'stream_start':
        ok, detail = AUDIO.start()
        return {'ok': ok, 'cmd': 'stream_start', 'detail': detail,
                **({'error': detail} if not ok else {})}
    if cmd == 'stream_stop':
        atts = cmd_obj.get('attachments')
        if not isinstance(atts, list):
            atts = None
        reply = AUDIO.finish(attachments=atts)
        reply['cmd'] = 'stream_stop'
        return reply
    if cmd == 'stream_status':
        return {'ok': True, 'cmd': 'stream_status', **AUDIO.snapshot()}
    if cmd == 'speak':
        text = str(cmd_obj.get('text') or '').strip()
        if not text:
            return {'ok': False, 'cmd': 'speak', 'error': 'empty text'}
        threading.Thread(target=tts_tee, args=(text,), daemon=True).start()
        return {'ok': True, 'cmd': 'speak', 'detail': 'tee started'}
    if cmd == 'start':
        if CAPTURE.try_start():
            return {'ok': True, 'cmd': 'start', 'state': 'recording'}
        snap = CAPTURE.snapshot()
        busy = snap['state'] in ('recording', 'starting', 'stopping')
        return {'ok': False, 'cmd': 'start', 'busy': busy,
                'error': snap['last_error']}
    if cmd == 'stop':
        ok, detail = CAPTURE.stop()
        snap = CAPTURE.snapshot()
        return {'ok': ok, 'cmd': 'stop', 'transcript': snap['last_transcript'],
                'delivery': snap['last_delivery'], 'detail': detail}
    if cmd == 'status':
        return {'ok': True, 'cmd': 'status', **CAPTURE.snapshot()}
    return {'ok': False, 'cmd': cmd, 'error': f'unknown command: {cmd}'}


def ws_serve(conn, addr):
    """Handle one WebSocket connection: read control commands, reply JSON."""
    print(f'{LOG_PREFIX}: ws client connected from {addr}', flush=True)
    with CLIENTS_LOCK:
        CLIENTS.append(conn)
    try:
        while True:
            opcode, payload = ws_recv_frame(conn)
            if opcode == 0x8:  # close
                break
            if opcode == 0x9:  # ping → pong
                conn.sendall(bytes([0x8A, len(payload)]) + payload)
                continue
            if opcode == 0x2:  # binary frame = streamed mic PCM
                ok = AUDIO.feed(payload)
                if not ok:
                    ws_send_text(conn, json.dumps(
                        {'ok': False, 'cmd': 'audio', 'error': 'not streaming or bad frame'}))
                continue
            if opcode != 0x1:  # not text
                ws_send_text(conn, json.dumps(
                    {'ok': False, 'error': 'only text frames on the control channel'}))
                continue
            try:
                cmd_obj = json.loads(payload.decode('utf-8'))
            except (json.JSONDecodeError, UnicodeDecodeError):
                ws_send_text(conn, json.dumps({'ok': False, 'error': 'invalid JSON'}))
                continue
            reply = ws_handle_control(conn, cmd_obj)
            ws_send_text(conn, json.dumps(reply))
    except (ConnectionError, OSError) as exc:
        print(f'{LOG_PREFIX}: ws client {addr} gone: {exc}', flush=True)
    finally:
        with CLIENTS_LOCK:
            if conn in CLIENTS:
                CLIENTS.remove(conn)
        try:
            conn.close()
        except OSError:
            pass
        print(f'{LOG_PREFIX}: ws client disconnected from {addr}', flush=True)


# ── HTTP ─────────────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    server_version = 'squid-voice-gateway/0.1'
    # Last sample rate announced for /audio relays (per-handler instance).
    _last_chunk_rate = None
    # Firefox requires HTTP/1.1 for WebSocket upgrades (it rejects the 101
    # switch response if the server announces HTTP/1.0). BaseHTTPRequestHandler
    # defaults to HTTP/1.0; force 1.1 so the /ws handshake is accepted.
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        print(f'{LOG_PREFIX}: {fmt % args}', flush=True)

    def handle(self):
        """Override so a WebSocket upgrade keeps the socket open.

        socketserver closes self.connection after handle() returns. For /ws
        upgrades the worker thread owns the socket, so handle() must block
        until that thread finishes instead of returning immediately.
        """
        self._ws_hijacked = False
        self._ws_done = threading.Event()
        self.handle_one_request()
        if self._ws_hijacked:
            # Block until the WS worker thread closes the connection.
            self._ws_done.wait()
        else:
            self.close_connection = True
            while not self.close_connection:
                self.handle_one_request()

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ws_worker(self, conn):
        """WS worker: serve the connection, then signal handle() to unblock."""
        try:
            ws_serve(conn, self.client_address)
        finally:
            self._ws_done.set()

    def do_GET(self):
        path = self.path.split('?')[0]
        # WebSocket upgrade → hijack the connection into the WS loop.
        if (path == '/ws'
                and self.headers.get('Upgrade', '').lower() == 'websocket'
                and 'sec-websocket-key' in self.headers):
            key = self.headers['sec-websocket-key']
            accept = ws_accept_key(key)
            self.send_response(101, 'Switching Protocols')
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-Websocket-Accept', accept)
            self.end_headers()
            conn = self.connection
            self._ws_hijacked = True
            threading.Thread(target=self._ws_worker, args=(conn,),
                             daemon=True).start()
            return
        if path == '/status':
            self._json(CAPTURE.snapshot())
            return
        if path == '/health':
            self._json({'ok': True})
            return
        self._json({'error': 'not found'}, 404)

    def do_POST(self):
        path = self.path.split('?')[0]
        if path == '/tee':
            # Option A (single generation): the say CLI asks FIRST whether
            # anyone is listening. The reply tells the CLI what to do:
            #   tee=false → CLI streams TTS straight to aplay (normal cost)
            #   tee=true  → CLI still streams to aplay AND forwards the PCM
            #               chunks to /audio, which relays them to sockets.
            # One generation of TTS either way; the gateway never pulls from
            # squid-tts on this path.
            length = int(self.headers.get('Content-Length', 0))
            try:
                body = json.loads(self.rfile.read(length) or b'{}')
                text = str(body.get('text') or '').strip()
            except (json.JSONDecodeError, ValueError):
                self._json({'ok': False, 'error': 'invalid JSON'}, 400)
                return
            if not text:
                self._json({'ok': False, 'error': 'empty text'}, 400)
                return
            with CLIENTS_LOCK:
                listeners = len(CLIENTS)
            if listeners == 0:
                self._json({'ok': True, 'tee': False, 'listeners': 0,
                            'detail': 'no listeners; CLI plays locally only'})
                return
            # Announce the utterance to listeners, then wait for the CLI to
            # forward PCM via /audio. tts_format must precede the chunks.
            ws_broadcast_text(json.dumps(
                {'cmd': 'tts_start', 'text': text}))
            ws_broadcast_text(json.dumps(
                {'cmd': 'tts_format', 'sample_rate': TTS_SAMPLE_RATE,
                 'channels': 1, 'format': 's16le'}))
            self._json({'ok': True, 'tee': True, 'listeners': listeners})
            return
        if path == '/audio':
            # Binary body = one PCM chunk forwarded by the say CLI. Relay it
            # verbatim to every listening socket. No buffering, no DSP.
            # The CLI sends the real sample rate once via X-Tts-Sample-Rate.
            length = int(self.headers.get('Content-Length', 0))
            chunk = self.rfile.read(length) if length else b''
            if chunk:
                rate = audio_chunk_rate_from_cli(self.headers)
                if rate != self._last_chunk_rate:
                    self._last_chunk_rate = rate
                    ws_broadcast_text(json.dumps(
                        {'cmd': 'tts_format', 'sample_rate': rate,
                         'channels': 1, 'format': 's16le'}))
                ws_broadcast_binary(chunk)
            self._json({'ok': True, 'bytes': len(chunk)})
            return
        if path == '/audio-end':
            # The say CLI signals the relayed utterance is complete.
            ws_broadcast_text(json.dumps({'cmd': 'tts_done'}))
            self._json({'ok': True})
            return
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
