"""Hex STT adapter — the only place that shells out to `hex`.

Two entry points, both CLI-only, no display:

  * live mic:   `hex dictation start` … `hex dictation stop --print`
                (Hex opens the default microphone itself; no file arg)
  * file audio: `hex transcribe <file.wav> --json`
                (stateless; per-call model/language)

Exit code 4 = no speech heard: a normal empty result, not an error.
The runner is injectable so tests never touch a real Hex.
"""
import json
import subprocess
import time
from pathlib import Path

NO_SPEECH_EXIT = 4


def _default_runner(args, timeout=120, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          **kwargs)


def uses_custom_microphone():
    """True when Hex is pinned to a specific non-auto microphone.

    'auto'/empty/absent means the default source. Best-effort: an unreadable
    settings file reads as default.
    """
    try:
        settings = json.loads(
            (Path.home() / '.local/share/hex/settings.json').read_text())
    except (OSError, json.JSONDecodeError, ValueError):
        return False
    mic = settings.get('microphone')
    return mic not in (None, 'auto', '')


class HexCapture:
    """One Hex instance's capture handle. Not thread-safe by design:
    the Coordinator serializes captures."""

    def __init__(self, runner=None, timeout=120):
        self.runner = runner or _default_runner
        self.timeout = timeout

    def start(self, raw=False):
        """Start a live dictation capture on Hex's default microphone.

        Raises on CLI failure; callers map this to a capture error.
        Boot race: hex.service can start before X11 exists, leaving its
        listener in 'waiting' state permanently. 'Hex is not listening' is
        that stale-daemon case, so `hex restart` (which waits until it
        answers) and retry once before giving up.
        """
        args = ['hex', 'dictation', 'start']
        if raw:
            args.append('--raw')
        r = self.runner(args, timeout=self.timeout)
        if r.returncode == 0:
            return r.stdout
        detail = r.stderr.strip() or r.stdout.strip()
        if 'not listening' not in detail.lower():
            raise RuntimeError(f'hex dictation start failed: {detail}')
        try:
            self.runner(['hex', 'restart'], timeout=self.timeout)
        except Exception:
            pass  # retry below reports the real failure
        r = self.runner(args, timeout=self.timeout)
        if r.returncode != 0:
            raise RuntimeError(f'hex dictation start failed after restart: '
                               f'{r.stderr.strip() or r.stdout.strip()}')
        return r.stdout

    def stop(self):
        """Stop the live capture and return the transcript.

        Returns (rc, stdout, stderr). rc == NO_SPEECH_EXIT (4) means no
        speech was heard — a normal empty result.
        """
        r = self.runner(['hex', 'dictation', 'stop', '--print'],
                        timeout=self.timeout)
        return r.returncode, r.stdout, r.stderr.strip()

    def cancel(self):
        """Stop without transcribing (best-effort; never raises)."""
        try:
            self.runner(['hex', 'dictation', 'stop'],
                        timeout=self.timeout)
        except Exception:
            pass

    def transcribe_file(self, path, retries=1):
        """Transcribe a finished WAV via the batch path.

        Returns (rc, stdout, stderr). Retries once on a transient failure
        (hex may be briefly busy); exit 0 and exit 4 are both final.
        """
        rc = stdout = stderr = None
        for attempt in range(retries + 1):
            r = self.runner(['hex', 'transcribe', str(path), '--json'],
                            timeout=self.timeout)
            rc, stdout, stderr = r.returncode, r.stdout, r.stderr.strip()
            if rc == 0 or rc == NO_SPEECH_EXIT:
                break
            if attempt < retries:
                time.sleep(1.5)
        return rc, stdout, stderr

    @staticmethod
    def parse_transcript(rc, stdout):
        """Extract transcript text from a `hex transcribe --json` stdout.

        Accepts a JSON object with 'text'/'transcript', or falls back to
        the raw stdout when it isn't JSON. Returns '' when nothing usable.
        """
        if rc != 0:
            return ''
        try:
            reply = json.loads(stdout)
            if isinstance(reply, dict):
                return reply.get('text') or reply.get('transcript') or ''
            return ''
        except (json.JSONDecodeError, ValueError, TypeError):
            return stdout or ''
