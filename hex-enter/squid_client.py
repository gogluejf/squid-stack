#!/usr/bin/env python3
"""Local client for the squid-os input gateway.

Pure stdlib, importable and testable without a live TUI. Talks to the
`squid-os input ...` CLI: text goes on stdin only (Unicode/newline safe),
replies are JSON on stdout, exit codes classify the outcome:

    0  accepted / pending / injected / paused   -> delivery acknowledged
    1  uncertain / unavailable                  -> retry with the SAME id
    2  permanent rejection                      -> do NOT retry

Live sockets live at <runtime-dir>/<instance>.sock; a socket is live iff it
is connectable (stale files fail connect). The runtime dir is
$XDG_RUNTIME_DIR/squid-os, falling back to ~/.run/squid-os.

Overridable via environment for tests: SQUID_OS_BIN, SQUID_RUNTIME_DIR.
"""
import json
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

PROTOCOL_VERSION = 1
DEFAULT_TIMEOUT = 15.0
SOURCE = 'hex-sponge'

# Exit-code classification
OK = 0            # accepted / pending / injected / paused
UNCERTAIN = 1     # timeout / unavailable — retry with the same id
REJECTED = 2      # permanent rejection — never retry

# Discovery outcomes for discover_and_send
DISCOVER_OK = 'ok'
DISCOVER_NONE = 'no_tui'
DISCOVER_AMBIGUOUS = 'ambiguous'


def default_bin():
    """Resolve the squid-os binary: PATH first, then the known source build."""
    found = shutil.which('squid-os')
    if found:
        return found
    return '/home/goglue/src/squid-os/bin/squid-os'


BIN = os.environ.get('SQUID_OS_BIN') or default_bin()


def runtime_dir():
    override = os.environ.get('SQUID_RUNTIME_DIR')
    if override:
        return Path(override)
    xdg = os.environ.get('XDG_RUNTIME_DIR')
    if xdg:
        return Path(xdg) / 'squid-os'
    return Path.home() / '.run' / 'squid-os'


def _parse_reply(stdout):
    """Parse the JSON reply from CLI stdout; None when absent/malformed."""
    text = (stdout or '').strip()
    if not text:
        return None
    try:
        data = json.loads(text.splitlines()[-1])
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _run_cli(args, stdin_text=None, timeout=DEFAULT_TIMEOUT):
    """Run one squid-os CLI command. Returns (exit_code, reply, error).

    A timeout or missing binary counts as UNCERTAIN (retryable, same id).
    """
    cmd = [BIN] + args
    try:
        proc = subprocess.run(cmd, input=stdin_text, capture_output=True,
                              text=True, timeout=timeout)
    except FileNotFoundError:
        return UNCERTAIN, None, f'squid-os binary not found: {BIN}'
    except subprocess.TimeoutExpired:
        return UNCERTAIN, None, f'timeout after {timeout}s'
    reply = _parse_reply(proc.stdout)
    error = proc.stderr.strip()
    if proc.returncode == OK and reply is None:
        # Accepted-class exit but no parseable receipt: treat as uncertain.
        return UNCERTAIN, None, error or 'no JSON reply'
    return proc.returncode, reply, error


def find_instances(runtime_dir=None):
    """Dial-probe the runtime dir; return sorted live instance ids.

    A descriptor file counts as live only if its .sock is actually
    connectable — stale files left by dead TUIs fail the probe.
    """
    base = Path(runtime_dir) if runtime_dir is not None else runtime_dir()
    live = []
    if not base.is_dir():
        return live
    for entry in sorted(base.iterdir()):
        if not entry.name.endswith('.sock'):
            continue
        instance = entry.name[:-len('.sock')]
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(entry))
            live.append(instance)
        except OSError:
            continue
        finally:
            probe.close()
    return live


def resolve_instance(instances):
    """Map a discovery list to an outcome + explicit instance id."""
    if len(instances) == 1:
        return DISCOVER_OK, instances[0]
    if len(instances) == 0:
        return DISCOVER_NONE, None
    return DISCOVER_AMBIGUOUS, None


def send(text, request_id=None, when='step', session=None, instance=None,
         source=SOURCE, timeout=DEFAULT_TIMEOUT):
    """Submit one transcript via `input send`. Text goes on stdin only.

    Returns (exit_code, reply, error). Never raises for protocol outcomes.
    """
    args = ['input', 'send', '--when', when, '--source', source, '--json']
    if request_id:
        args += ['--id', str(request_id)]
    if session:
        args += ['--session', str(session)]
    if instance:
        args += ['--instance', str(instance)]
    return _run_cli(args, stdin_text=text, timeout=timeout)


def status(request_id=None, session=None, instance=None,
          timeout=DEFAULT_TIMEOUT):
    """Query receipts via `input status`. Returns (exit_code, reply, error)."""
    args = ['input', 'status', '--json']
    if request_id:
        args += ['--id', str(request_id)]
    if session:
        args += ['--session', str(session)]
    if instance:
        args += ['--instance', str(instance)]
    return _run_cli(args, timeout=timeout)


def current_session(instance=None, timeout=DEFAULT_TIMEOUT):
    """Best-effort live session id from `input status`; None when unknown."""
    code, reply, _error = status(instance=instance, timeout=timeout)
    if code != OK or not isinstance(reply, dict):
        return None
    session = reply.get('session_id')
    return session if isinstance(session, str) and session else None


def discover_and_send(text, request_id=None, when='step', session=None,
                      instance=None, source=SOURCE, timeout=DEFAULT_TIMEOUT,
                      runtime_dir=None):
    """Resolve the target instance, then send.

    Single live instance auto-targets; zero live returns DISCOVER_NONE and
    sends nothing; multiple live returns DISCOVER_AMBIGUOUS and sends
    nothing (never guess a window). An explicit instance skips discovery.

    Returns (outcome, exit_code, reply, error) where outcome is one of
    DISCOVER_OK / DISCOVER_NONE / DISCOVER_AMBIGUOUS.
    """
    if instance is None:
        instances = find_instances(runtime_dir)
        outcome, resolved = resolve_instance(instances)
        if outcome != DISCOVER_OK:
            label = {'no_tui': 'no running TUI found',
                     'ambiguous': 'multiple live TUI instances; select one explicitly'}
            return outcome, REJECTED, None, label[outcome]
        instance = resolved
    code, reply, error = send(text, request_id=request_id, when=when,
                              session=session, instance=instance,
                              source=source, timeout=timeout)
    return DISCOVER_OK, code, reply, error


def launch(argv, cwd=None):
    """Launch a normal TUI (task 3.2 seam); detached, transcript-free argv."""
    fd = os.open(os.devnull, os.O_RDWR)
    with open(os.devnull, 'wb') as devnull_out:
        proc = subprocess.Popen(list(argv), stdin=fd, stdout=devnull_out,
                                stderr=devnull_out, cwd=cwd,
                                start_new_session=True)
    os.close(fd)
    return proc.pid
