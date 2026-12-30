"""Capture coordinator — one capture at a time, across any skin.

Skins own triggers only: the desktop chord, the gateway's /start or
stream_stop. This owns the lifecycle:

    start()  -> hex dictation start (live mic)            [HexCapture]
    stop()   -> hex dictation stop --print -> deliver     [HexCapture+Delivery]
    transcribe_bytes(wav) -> hex transcribe -> deliver     [HexCapture+Delivery]

Thread-safe: a lock serializes start/stop; the blocking Hex/CLI work runs
outside the lock where possible. Mode authority (the SQUID-mode file) is
checked at delivery time, not start time — a capture that outlives a mode
change is persisted as 'mode-changed' and never delivered.

The coordinator takes an optional `mode_check` (defaults to always-True
when unset — a headless server has no tray/mode file, so remote delivery
is allowed by config, not by a desktop flag).
"""
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .hex_capture import HexCapture, NO_SPEECH_EXIT


class CaptureError(Exception):
    """A capture operation failed (Hex down, no live capture, busy, ...)."""


@dataclass
class CaptureResult:
    """Outcome of stop()/transcribe_bytes()."""
    ok: bool
    label: str = ''                 # 'done' / 'idle' / 'failed'
    transcript: str = ''
    error: str = ''
    receipt: object = field(default=None, repr=False)  # last delivery reply, if any

    def to_dict(self):
        return {'ok': self.ok, 'label': self.label,
                'transcript': self.transcript, 'error': self.error}


class Coordinator:
    """Serializes captures. One Coordinator per process (one per skin)."""

    def __init__(self, hex_capture=None, delivery=None, mode_check=None,
                 log=None):
        self.hex = hex_capture or HexCapture()
        self.delivery = delivery
        self.mode_check = mode_check or (lambda: True)
        self.log = log or (lambda msg: print(msg, flush=True))
        self._lock = threading.Lock()
        self._recording = False
        self.last_result = None
        self.last_error = None

    # -- introspection ------------------------------------------------------
    @property
    def recording(self):
        with self._lock:
            return self._recording

    def snapshot(self):
        with self._lock:
            return {'state': 'recording' if self._recording else 'idle',
                    'last_error': self.last_error}

    # -- live mic -------------------------------------------------------------
    def start(self):
        """Begin a live capture on Hex's default microphone."""
        with self._lock:
            if self._recording:
                raise CaptureError('already recording')
        try:
            self.hex.start()
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            raise CaptureError(str(exc)) from exc
        with self._lock:
            self._recording = True
            self.last_error = None
        return True

    def stop(self, attachments=None, runtime_dir=None, instance=None,
             region=None):
        """Stop the live capture, then deliver the transcript.

        Returns a CaptureResult; raises CaptureError when not recording.
        """
        with self._lock:
            if not self._recording:
                raise CaptureError('not recording')
            self._recording = False
        try:
            rc, stdout, stderr = self.hex.stop()
        except Exception as exc:
            self.log('Hex stop failed: ' + str(exc))
            return CaptureResult(ok=False, label='failed',
                                 error=f'stop error: {exc}')
        if rc == NO_SPEECH_EXIT:
            self.log('No speech captured; closing')
            return CaptureResult(ok=True, label='idle')
        if rc != 0:
            self.log('Hex stop failed: ' + (stderr or f'exit {rc}'))
            return CaptureResult(ok=False, label='failed',
                                 error=stderr or f'exit {rc}')
        return self._deliver_text(stdout, attachments=attachments,
                                  runtime_dir=runtime_dir, instance=instance,
                                  source='voice', region=region)

    def cancel(self):
        """Discard an in-flight live capture (best-effort, never raises)."""
        with self._lock:
            if not self._recording:
                return
            self._recording = False
        self.hex.cancel()

    # -- file / streamed audio ----------------------------------------------
    def transcribe_bytes(self, wav_bytes, attachments=None, runtime_dir=None,
                         instance=None, region=None, when='step'):
        """Transcribe an in-memory WAV (gateway stream) and deliver it.

        The WAV is written to a temp file for `hex transcribe` and deleted
        afterwards. No inbox, no polling — the caller hands over finished
        audio and gets a receipt.
        """
        if not wav_bytes:
            return CaptureResult(ok=True, label='idle')
        fd, name = tempfile.mkstemp(suffix='.wav', prefix='voice-core-')
        try:
            with open(fd, 'wb') as f:
                f.write(wav_bytes)
            rc, stdout, stderr = self.hex.transcribe_file(name)
        except Exception as exc:
            self.log(f'Transcribe failed: {exc}')
            return CaptureResult(ok=False, label='failed',
                                 error=str(exc))
        finally:
            try:
                Path(name).unlink(missing_ok=True)
            except OSError:
                pass
        if rc == NO_SPEECH_EXIT:
            self.log('No speech in streamed capture; discarding')
            return CaptureResult(ok=True, label='idle')
        if rc != 0:
            self.log(f'Transcribe failed: {stderr or f"exit {rc}"}')
            return CaptureResult(ok=False, label='failed',
                                 error=stderr or f'exit {rc}')
        text = self.hex.parse_transcript(rc, stdout)
        if not text.strip():
            self.log('Empty transcript; closing')
            return CaptureResult(ok=True, label='idle')
        return self._deliver_text(text, attachments=attachments,
                                  runtime_dir=runtime_dir, instance=instance,
                                  source='voice', region=region, when=when)

    # -- typed text (no capture) ----------------------------------------------
    def deliver_text(self, text, attachments=None, runtime_dir=None,
                     instance=None, source='panel', region=None, when='step'):
        """Deliver already-typed text — no Hex, no WAV.

        Same delivery tail as voice (`_deliver_text`); only the source of
        the text differs. `attachments` are already-resolved upload paths.
        `region` is panel-drawn geometry on the displayed image, attached
        as JSON on the last line by Delivery.
        """
        return self._deliver_text(text, attachments=attachments,
                                  runtime_dir=runtime_dir, instance=instance,
                                  source=source, region=region, when=when)

    # -- shared delivery tail --------------------------------------------------
    def _deliver_text(self, text, attachments=None, runtime_dir=None,
                      instance=None, source='voice', region=None, when='step'):
        if not text.strip():
            return CaptureResult(ok=True, label='idle')
        if not self.mode_check():
            # Mode left while audio was in flight: persist for review, never
            # deliver silently.
            from .delivery import append_outbox, DEFAULT_OUTBOX
            import time as _time
            import uuid as _uuid
            rid = str(_uuid.uuid4())
            append_outbox({'timestamp': _time.time(), 'request_id': rid,
                           'text': text.rstrip('\n'),
                           'status': 'mode-changed',
                           'error': 'mode left squid during capture; '
                                    'not delivered'},
                          self.delivery.outbox_path
                          if self.delivery is not None else DEFAULT_OUTBOX)
            self.log('Mode changed during capture; keeping transcript, '
                     'not delivering')
            return CaptureResult(ok=False, label='failed',
                                 transcript=text, error='mode changed')
        if self.delivery is None:
            raise CaptureError('no delivery configured')
        label = self.delivery.deliver(text, runtime_dir=runtime_dir,
                                      attachments=attachments, instance=instance,
                                      source=source, region=region, when=when)
        return CaptureResult(ok=label not in ('failed',),
                             label=label, transcript=text)
