#!/usr/bin/env python3
"""squid-gateway — remote voice control over squid-core.

A tiny HTTP daemon (stdlib only) that lets a remote client (the deck
a remote client, a phone, curl) dictate into Squid-OS:

    POST /start          → hex dictation start (live mic)
    POST /stop           → hex dictation stop --print; transcript is
                           delivered to the live Squid-OS TUI via the
                           squid-os input gateway (squid-core pipeline)
    POST /message        → typed text (+ optional attachment ids) delivered
                           through the same pipeline, no Hex/WAV
    GET  /status         → {"state": "idle"|"recording", ...}
    POST /outbox/purge   → drop terminal (done / rejected:*) outbox entries;
                           {"dry_run": bool, "older_than": seconds}

WS control channel ({"cmd":"start"|"stop"|"status"}) plus STREAMED audio:
{"cmd":"stream_start"} begins a streamed capture (binary PCM frames are
accumulated), {"cmd":"stream_stop"} transcribes the finished WAV via
squid-core (hex transcribe) and delivers through the same pipeline as
/start — no sponge, no inbox, no xdotool. No virtual sinks or chord presses:
nothing audio-stack-specific, so this ports anywhere.

Design rules (see DESIGN.md):
  - Thin orchestrator: moves bytes, calls two engines (Hex STT, squid-os
    delivery). No DSP, no audio math.
  - Reuses squid-core's single pipeline: `hex dictation` / `hex transcribe`
    + squid-os delivery. No duplicated pipeline logic, no sponge needed.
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
# Bind address. Default loopback-only: remote access goes through an SSH
# tunnel (ssh -L 8820:localhost:8820), so the gateway never accepts a
# direct connection from the LAN or tailnet. There is no auth on the
# endpoints — the tunnel is the perimeter. Override with
# SQUID_GATEWAY_HOST only if you add real authentication.
HOST = os.environ.get('SQUID_GATEWAY_HOST', '127.0.0.1')
PORT = int(os.environ.get('SQUID_GATEWAY_PORT', '8820'))
STOP_TIMEOUT = 20        # ceiling for `hex dictation stop --print` (s)
START_TIMEOUT = 15       # ceiling for `hex dictation start` (s)
LOG_PREFIX = 'voice-gw'

# squid-core: the shared pipeline (Hex capture + Squid-OS delivery).
# Resolution order: SQUID_CORE_PATH env, ~/.local/share/squid-core (installed
# layout), sibling checkout squid-core/ next to this file. The gateway is a
# skin: it owns transport only; transcription/delivery live in squid-core.
_VC_CANDIDATES = [
    os.environ.get('SQUID_CORE_PATH', ''),
    str(Path.home() / '.local' / 'share' / 'squid-core'),
    str(Path(__file__).resolve().parents[1] / 'squid-core'),
]
for _vc in _VC_CANDIDATES:
    if _vc and Path(_vc).is_dir() and _vc not in sys.path:
        sys.path.insert(0, _vc)
try:
    from squid_core import (Coordinator, CaptureError, Delivery, HexCapture,
                            purge_outbox, STATE_DIR, DEFAULT_OUTBOX,
                            DEFAULT_CONSUMED)
except ImportError:  # pragma: no cover - squid-core not installed yet
    Coordinator = CaptureError = Delivery = HexCapture = None
    STATE_DIR = Path.home() / '.local' / 'state' / 'squid-gateway'
    DEFAULT_OUTBOX = DEFAULT_CONSUMED = None

# ── squid-core (single pipeline; no sponge, no xdotool) ─────────────────────
# The gateway drives squid-core directly. /start -> Coordinator.start()
# (hex dictation start on the default mic); /stop -> Coordinator.stop()
# (hex dictation stop --print -> delivery). Streamed audio -> Coordinator
# .transcribe_bytes() (hex transcribe --json -> delivery). Uploads are held
# in the gateway's own store and passed to delivery as resolved paths.
# Mode authority: a headless server has no tray/mode file, so remote delivery
# is allowed by config (mode_check always True). The desktop sponge keeps
# its SQUID-mode gate in its own skin.
def _make_core():
    if Coordinator is None:
        raise RuntimeError('squid-core not importable — install squid-core '
                           '(see squid-gateway install)')
    return Coordinator(hex_capture=HexCapture(), delivery=Delivery(),
                       mode_check=lambda: True, log=lambda m: print(
                           f'{LOG_PREFIX}: {m}', flush=True))


try:
    CORE = _make_core()
except Exception as _exc:  # gateway still starts; capture calls report it
    CORE = None
    _CORE_ERROR = str(_exc)
else:
    _CORE_ERROR = None


# ── capture state ────────────────────────────────────────────────────────────
class Capture:
    """One-at-a-time capture state, backed by squid-core.

    idle -> recording -> idle. Start/stop run synchronously through the
    coordinator; the lock guards the flag, Hex/CLI work runs outside it.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.state = 'idle'          # idle | recording
        self.started_at = None
        self.last_transcript = None
        self.last_delivery = None
        self.last_error = None

    def try_start(self):
        if CORE is None:
            with self._lock:
                self.last_error = _CORE_ERROR or 'squid-core unavailable'
            return False
        with self._lock:
            if self.state != 'idle':
                return False
            self.state = 'starting'
        try:
            CORE.start()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.state = 'idle'
                self.last_error = str(exc)
            return False
        with self._lock:
            self.state = 'recording'
            self.started_at = time.time()
            self.last_error = None
        return True

    def stop(self, instance=None):
        """Stop the capture, transcribe, deliver. Returns (ok, detail).

        `instance` pins the target TUI (skips auto-discovery)."""
        with self._lock:
            if self.state != 'recording':
                return True, 'not recording; nothing to stop'
            self.state = 'stopping'
        try:
            result = CORE.stop(instance=instance)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.state = 'idle'
                self.last_error = str(exc)
            return False, str(exc)
        with self._lock:
            self.state = 'idle'
            self.last_transcript = result.transcript
            self.last_delivery = result.label
            self.last_error = result.error if not result.ok else None
        return result.ok, result.label or result.error or 'done'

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


# ── Audio IN — streamed mic → WAV → squid-core ────────────────────────────
# The client streams mic PCM as binary WS frames. The gateway accumulates
# them, builds a WAV in memory, and hands it to squid-core
# (Coordinator.transcribe_bytes: hex transcribe --json -> delivery).
# Uploads for THIS capture are resolved from the gateway's own upload store
# and passed to delivery as paths — no inbox, no sidecars, no polling.
# No virtual sinks or chord presses: nothing audio-stack-specific, so this
# ports anywhere.
AUDIO_RATE = 48000
AUDIO_CHANNELS = 1
AUDIO_MAX_FRAME = 48000 * 2 * 4  # 4 s of mono s16le


def wav_bytes(pcm: bytes, rate=AUDIO_RATE, channels=AUDIO_CHANNELS):
    """Wrap raw s16le PCM in a minimal WAV container (stdlib struct only)."""
    byte_rate = rate * channels * 2
    return (b'RIFF' + struct.pack('<I', 36 + len(pcm)) + b'WAVE'
            + b'fmt ' + struct.pack('<IHHIIHH', 16, 1, channels, rate,
                                    byte_rate, channels * 2, 16)
            + b'data' + struct.pack('<I', len(pcm)) + pcm)


UPLOAD_MAX_BYTES = 10 * 1024 * 1024  # 10 MB per file, mirrored client-side


class UploadStore:
    """Gateway-owned upload files, keyed by client-supplied id.

    The client uploads files out of band (POST /uploads) and lists their ids
    on stream_stop. Only ids listed for THIS capture are attached — never a
    directory sweep — so one session can never grab another's files.
    """

    def __init__(self, root=None):
        # Same state root as squid-core's outbox/consumed: STATE_DIR.
        self.root = Path(root) if root else STATE_DIR / 'uploads'
        self._lock = threading.Lock()

    def save(self, uid, filename, data: bytes):
        """Store bytes under upload-<uid>.<ext>; returns the path."""
        safe = Path(filename or 'file').name
        ext = Path(safe).suffix or '.bin'
        dest = self.root / f'upload-{uid}{ext}'
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        return dest

    def resolve(self, ids):
        """Return existing upload paths for the given ids (missing skipped)."""
        found = []
        for uid in ids or []:
            matches = sorted(self.root.glob(f'upload-{uid}.*'))
            found.extend(matches)
        return found

    def remove(self, uid):
        """Delete every file for one uid; returns the count removed."""
        with self._lock:
            matches = sorted(self.root.glob(f'upload-{uid}.*')) if self.root.is_dir() else []
            for m in matches:
                try:
                    m.unlink()
                except OSError:
                    pass
        return len(matches)


UPLOADS = UploadStore()


class AudioIn:
    """Accumulates streamed mic PCM for ONE active capture. On finish(),
    transcribes + delivers via squid-core and returns the reply dict."""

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

    def finish(self, attachments=None, instance=None, region=None, when='step'):
        """Transcribe the accumulated WAV via squid-core, then deliver.

        `attachments` lists upload ids for THIS capture (resolved from the
        gateway's UploadStore, never a directory sweep). `instance` pins
        the target TUI. `region` is panel-drawn geometry on the displayed
        image, attached as JSON on the last line of the delivered text.
        Returns the reply dict with transcript + delivery label;
        empty/short captures are a clean no-op.
        """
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
        if CORE is None:
            return {'ok': False, 'error': _CORE_ERROR or 'squid-core unavailable'}
        uploads = UPLOADS.resolve(attachments)
        if attachments and not uploads:
            print(f'{LOG_PREFIX}: attachments listed {len(attachments)} id(s) '
                  f'but none found in upload store; attaching nothing',
                  flush=True)
        result = CORE.transcribe_bytes(wav_bytes(pcm), attachments=uploads,
                                       instance=instance, region=region,
                                       when=when)
        return {'ok': result.ok, 'captured': True,
                'transcript': result.transcript,
                'label': result.label, 'error': result.error}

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
        inst = cmd_obj.get('instance')
        if not isinstance(inst, str) or not inst.strip():
            inst = None
        # Panel-drawn region: forward verbatim; squid-core validates
        # shape (path + >= 1 stroke of >= 2 points) and drops bad ones.
        region = cmd_obj.get('region')
        if not isinstance(region, dict):
            region = None
        when = cmd_obj.get('when', 'step')
        if when not in ('step', 'turn'):
            return {'ok': False, 'cmd': 'stream_stop',
                    'error': "when must be 'step' or 'turn'"}
        reply = AUDIO.finish(attachments=atts, instance=inst, region=region,
                             when=when)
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
        inst = cmd_obj.get('instance')
        if not isinstance(inst, str) or not inst.strip():
            inst = None
        ok, detail = CAPTURE.stop(instance=inst)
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
    server_version = 'squid-gateway/0.1'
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
        # No CORS: the only browser path is the Vite dev proxy (/gw → :8820,
        # same-origin). A request carrying an Origin header is a direct
        # cross-origin call from another page — refuse it outright.
        if self.headers.get('Origin') is not None:
            self.send_response(403)
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'cross-origin requests refused')
            return
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # No CORS preflight handling: same-origin (proxy) calls never send
        # one, and a browser Origin header is refused by _json anyway.
        self.send_response(204)
        self.end_headers()

    def _ws_worker(self, conn):
        """WS worker: serve the connection, then signal handle() to unblock."""
        try:
            ws_serve(conn, self.client_address)
        finally:
            self._ws_done.set()

    def do_DELETE(self):
        if self.headers.get('Origin') is not None:
            self._json({'error': 'cross-origin requests refused'}, 403)
            return
        # Only /uploads/<uid> is deletable; everything else is 405.
        if not self.path.split('?')[0].startswith('/uploads/'):
            self._json({'error': 'method not allowed'}, 405)
            return
        self.do_POST()

    def do_GET(self):
        # Origin gate first (same as _json): a browser Origin header means a
        # direct cross-origin call — refuse before any handler, including
        # the WS upgrade below. The Vite proxy forwards without Origin.
        if self.headers.get('Origin') is not None:
            self._json({'error': 'cross-origin requests refused'}, 403)
            return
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
        if self.headers.get('Origin') is not None:
            self._json({'error': 'cross-origin requests refused'}, 403)
            return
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
        if path == '/uploads':
            # Store one uploaded file under the client's uid; stream_stop
            # lists uids so delivery attaches only THIS capture's files.
            length = int(self.headers.get('Content-Length', 0))
            uid = (self.headers.get('X-Upload-Id') or '').strip()
            if not uid or length <= 0:
                self._json({'ok': False, 'error': 'X-Upload-Id and body required'}, 400)
                return
            if length > UPLOAD_MAX_BYTES:
                self._json({'ok': False, 'error': f'file too large (max {UPLOAD_MAX_BYTES} bytes)'}, 413)
                return
            data = self.rfile.read(length)
            dest = UPLOADS.save(uid, self.headers.get('X-Filename'), data)
            self._json({'ok': True, 'id': uid, 'path': str(dest)})
            return
        if path.startswith('/uploads/'):
            # DELETE /uploads/<uid> — remove only upload-<uid>.* from the
            # store (never arbitrary paths). Mirrors the old spec-server
            # chip ✕ behaviour, now gateway-owned.
            if self.command != 'DELETE':
                self._json({'error': 'method not allowed'}, 405)
                return
            uid = path.split('/', 2)[-1]
            if not uid or '/' in uid or uid in ('.', '..'):
                self._json({'ok': False, 'error': 'invalid id'}, 400)
                return
            removed = UPLOADS.remove(uid)
            if not removed:
                self._json({'ok': False, 'error': 'not found'}, 404)
                return
            self._json({'ok': True, 'deleted': removed})
            return
        if path == '/outbox/purge':
            # Drop terminal entries (done / rejected:*) from the squid-core
            # outbox. Body: {"dry_run": bool, "older_than": seconds}.
            # In-flight (sending / uncertain) and legacy entries are kept.
            # A purge is permanent: no backup copy is kept.
            try:
                length = int(self.headers.get('Content-Length', 0))
                body = json.loads(self.rfile.read(length) or b'{}')
                if not isinstance(body, dict):
                    raise ValueError('body must be an object')
            except (json.JSONDecodeError, ValueError):
                self._json({'ok': False, 'error': 'invalid JSON'}, 400)
                return
            dry_run = bool(body.get('dry_run', False))
            older_than = body.get('older_than')
            if older_than is not None and not isinstance(older_than, (int, float)):
                self._json({'ok': False, 'error': 'older_than must be a number'}, 400)
                return
            if purge_outbox is None:
                self._json({'ok': False, 'error': 'squid-core unavailable'}, 503)
                return
            result = purge_outbox(dry_run=dry_run, older_than=older_than)
            print(f'{LOG_PREFIX}: outbox purge dry_run={dry_run} '
                  f'older_than={older_than} -> {result}', flush=True)
            self._json({'ok': True, 'dry_run': dry_run, **result})
            return
        if path == '/message':
            # Typed text, no capture: resolve attachment ids from the
            # upload store, then deliver through the shared squid-core
            # tail (source='panel'). No Hex, no WAV, no capture state.
            try:
                length = int(self.headers.get('Content-Length', 0))
                body = json.loads(self.rfile.read(length) or b'{}')
                if not isinstance(body, dict):
                    raise ValueError('body must be an object')
            except (json.JSONDecodeError, ValueError):
                self._json({'ok': False, 'error': 'invalid JSON'}, 400)
                return
            # Typed text is multiline: trim only the OUTER whitespace so
            # interior line feeds (Enter in the composer) survive. Voice
            # transcripts stay one line, as before.
            text = str(body.get('text') or '').strip()
            if not text:
                self._json({'ok': False, 'error': 'empty text'}, 400)
                return
            atts = body.get('attachments')
            if atts is not None and not isinstance(atts, list):
                self._json({'ok': False, 'error': 'attachments must be a list'},
                           400)
                return
            inst = body.get('instance')
            if not isinstance(inst, str) or not inst.strip():
                inst = None
            # Boundary for the Squid-OS queue: 'step' (default, steer the
            # current turn) or 'turn' (wait for the current turn to end).
            # Anything else is a client error, never silently coerced.
            when = body.get('when', 'step')
            if when not in ('step', 'turn'):
                self._json({'ok': False,
                            'error': "when must be 'step' or 'turn'"}, 400)
                return
            if CORE is None:
                self._json({'ok': False,
                            'error': _CORE_ERROR or 'squid-core unavailable'},
                           503)
                return
            uploads = UPLOADS.resolve(atts)
            if atts and not uploads:
                print(f'{LOG_PREFIX}: /message attachments listed '
                      f'{len(atts)} id(s) but none found in upload store; '
                      f'attaching nothing', flush=True)
            try:
                # Panel-drawn region: forward verbatim; squid-core validates
                # shape (path + >= 1 stroke of >= 2 points) and drops bad ones.
                region = body.get('region')
                if not isinstance(region, dict):
                    region = None
                result = CORE.deliver_text(text, attachments=uploads,
                                           instance=inst, source='panel',
                                           region=region, when=when)
            except Exception as exc:  # noqa: BLE001
                self._json({'ok': False, 'error': str(exc)}, 500)
                return
            self._json({'ok': result.ok, 'label': result.label,
                        'text': result.transcript, 'error': result.error})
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
            inst = self.headers.get('X-Instance')
            if not inst:
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
                    inst = body.get('instance')
                except (json.JSONDecodeError, ValueError):
                    inst = None
            if not isinstance(inst, str) or not inst.strip():
                inst = None
            ok, detail = CAPTURE.stop(instance=inst)
            snap = CAPTURE.snapshot()
            self._json({'ok': ok, 'transcript': snap['last_transcript'],
                        'delivery': snap['last_delivery'],
                        'detail': detail})
            return
        self._json({'error': 'not found'}, 404)


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f'{LOG_PREFIX}: listening on http://{HOST}:{PORT} '
          f'(start/stop/message/status/health/outbox-purge)', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
