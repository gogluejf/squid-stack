#!/usr/bin/env python3
"""Local client for the squid-os input gateway.

Pure stdlib, importable and testable without a live TUI. Talks to the
`squid-os input ...` CLI: text goes on stdin only (Unicode/newline safe),
replies are JSON on stdout, exit codes classify the outcome:

    0  squid-os acked (any receipt status)      -> delivery acknowledged
    1  uncertain / unavailable                  -> retry with the SAME id
    2  permanent rejection                      -> do NOT retry

Live sockets live at <runtime-dir>/<instance>.sock; a socket is live iff it
is connectable (stale files fail connect). The runtime dir is
$XDG_RUNTIME_DIR/squid-os, falling back to ~/.run/squid-os.

Overridable via environment for tests: SQUID_OS_BIN, SQUID_RUNTIME_DIR.
"""
import fcntl
import json
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
import uuid as uuidlib
from pathlib import Path

PROTOCOL_VERSION = 1
DEFAULT_TIMEOUT = 15.0
SOURCE = 'voice'

# Launch/readiness tuning (task 3.2) — no magic numbers at call sites.
LAUNCH_LOCK_NAME = 'tui-launch.lock'   # per-user flock inside the runtime dir
READY_INITIAL_DELAY = 0.25             # first readiness probe delay, seconds
READY_MAX_DELAY = 1.0                  # backoff cap between probes, seconds
READY_TIMEOUT = 15.0                   # total budget to wait for admission
DEFAULT_LAUNCH_CWD = None              # explicit cwd; None = inherit (no guess)

# Terminal argv candidates that run a command after `--`. The first one on
# PATH wins; SQUID_OS_TERMINAL overrides the whole list (shell-style string).
TERMINAL_CANDIDATES = (
    ['x-terminal-emulator', '--'],
    ['gnome-terminal', '--'],
    ['xfce4-terminal', '-x'],
    ['konsole', '-e'],
    ['xterm', '-e'],
)

# Exit-code classification
OK = 0            # squid-os acked (receipt status is squid-os's business)
UNCERTAIN = 1     # timeout / unavailable — retry with the same id
REJECTED = 2      # permanent rejection — never retry

# Discovery outcomes for discover_and_send
DISCOVER_OK = 'ok'
DISCOVER_NONE = 'no_tui'
DISCOVER_AMBIGUOUS = 'ambiguous'


def default_bin():
    """Resolve the squid-os binary on PATH only — never a hardcoded path."""
    found = shutil.which('squid-os')
    if found:
        return found
    raise FileNotFoundError('squid-os not found on PATH')


BIN = os.environ.get('SQUID_OS_BIN') or default_bin()


def runtime_dir():
    override = os.environ.get('SQUID_RUNTIME_DIR')
    if override:
        return Path(override)
    xdg = os.environ.get('XDG_RUNTIME_DIR')
    if xdg:
        return Path(xdg) / 'squid-os'
    return Path.home() / '.run' / 'squid-os'


def _resolve_runtime_dir(override=None):
    """Resolve the runtime dir for discovery.

    Accepts an explicit path (str/Path) or falls back to the default
    location. Never calls the override — a None or malformed value degrades
    to the default instead of crashing the delivery worker.
    """
    if override:
        return Path(override)
    return runtime_dir()


def _parse_reply(stdout):
    """Parse the JSON reply from CLI stdout; None when absent/malformed.

    The CLI pretty-prints receipts across many lines, so parse the whole
    payload (falling back to the last line for any trailing non-JSON noise).
    """
    text = (stdout or '').strip()
    if not text:
        return None
    for candidate in (text, text.splitlines()[-1]):
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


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
    base = _resolve_runtime_dir(runtime_dir)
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
         source=None, timeout=DEFAULT_TIMEOUT):
    """Submit one transcript via `input send`. Text goes on stdin only.

    Returns (exit_code, reply, error). Never raises for protocol outcomes.
    `source=None` falls back to the module default (voice).
    """
    args = ['input', 'send', '--when', when, '--source', source or SOURCE,
            '--json']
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


class LaunchError(Exception):
    """Terminal spawn failed; the capture must be retained for retry."""


class LaunchTimeout(LaunchError):
    """Instance never became admission-ready within READY_TIMEOUT."""


class SessionMismatchError(Exception):
    """Session identity changed after launch; reject rather than reroute."""

    def __init__(self, expected, actual):
        super().__init__(f'session changed: {expected!r} -> {actual!r}')
        self.expected = expected
        self.actual = actual


def terminal_argv():
    """Resolve the configured terminal argv prefix that runs `squid-os tui`.

    SQUID_OS_TERMINAL (shell-style string) overrides everything; otherwise
    the first candidate whose binary is on PATH wins. The result ends with
    the separator (`--` or `-e`) so the TUI command can be appended — and
    the transcript is NEVER part of this argv.
    """
    override = os.environ.get('SQUID_OS_TERMINAL')
    if override:
        return shlex.split(override)
    for candidate in TERMINAL_CANDIDATES:
        if shutil.which(candidate[0]):
            return list(candidate)
    # Nothing found: default to x-terminal-emulator anyway so the failure
    # surfaces as a clean LaunchError instead of a silent no-op.
    return list(TERMINAL_CANDIDATES[0])


def _default_spawn(argv, cwd=None):
    return launch(argv, cwd=cwd)


def _lock_path(runtime_dir=None):
    base = _resolve_runtime_dir(runtime_dir)
    base.mkdir(parents=True, exist_ok=True)
    return base / LAUNCH_LOCK_NAME


def _default_recheck(runtime_dir=None):
    return find_instances(runtime_dir)


def launch_tui(spawn=None, recheck=None, runtime_dir=None, cwd=None):
    """Serialized terminal launch of a normal `squid-os tui`.

    Steps: mint a fresh uuid instance token -> take the per-user flock ->
    RECHECK live instances under the lock (another sender may have launched
    meanwhile) -> spawn the configured terminal argv detached running
    `squid-os tui --input-instance <token>`. No transcript in argv, no run/
    prompt prefill; the child inherits standard auth/configuration.

    Returns (token, pid). Raises LaunchError when the spawn fails or the
    recheck finds an existing instance (nothing to launch).
    """
    spawn = spawn or _default_spawn
    recheck = recheck or _default_recheck
    token = str(uuidlib.uuid4())
    lock_file = open(_lock_path(runtime_dir), 'a+')
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        instances = recheck(runtime_dir)
        if len(instances) >= 1:
            raise LaunchError(
                f'live instance(s) appeared while waiting for the launch '
                f'lock: {instances}; refusing to open a duplicate terminal')
        argv = terminal_argv() + [BIN, 'tui', '--input-instance', token]
        pid = spawn(argv, cwd=cwd if cwd is not None else DEFAULT_LAUNCH_CWD)
        if not pid:
            raise LaunchError(f'terminal spawn returned no pid: {argv[0]}')
        return token, pid
    except FileNotFoundError as exc:
        raise LaunchError(f'terminal spawn failed: {exc}') from exc
    finally:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


def _default_probe(instance, timeout=DEFAULT_TIMEOUT):
    """One readiness probe: a real `input status` roundtrip against the
    instance. Socket publication alone is NOT proof of admission readiness."""
    code, reply, error = status(instance=instance, timeout=timeout)
    if code == OK and isinstance(reply, dict):
        return True
    return False


def wait_for_ready(instance, probe=None, deadline=None, sleep=None,
                   monotonic=None, initial_delay=READY_INITIAL_DELAY,
                   max_delay=READY_MAX_DELAY):
    """Bounded readiness polling with exponential backoff.

    Probes until the instance answers an `input status` roundtrip OK or the
    deadline passes. `deadline` is a monotonic timestamp (defaults to now +
    READY_TIMEOUT); `probe`, `sleep` and `monotonic` are injectable for
    tests. Returns True when ready, False on timeout.
    """
    probe = probe or _default_probe
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    if deadline is None:
        deadline = monotonic() + READY_TIMEOUT
    delay = initial_delay
    while True:
        if probe(instance):
            return True
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        sleep(min(delay, remaining))
        delay = min(delay * 2, max_delay)


def deliver_and_launch(text, request_id, session=None, when='step',
                       source=None, send=None, status_query=None,
                       timeout=DEFAULT_TIMEOUT):
    """Submit to an already-launched, ready instance with identity checks.

    Revalidates the session identity before submit: if the instance reports
    a different live session than the one captured at launch time, raises
    SessionMismatchError instead of silently rerouting. Sends with the SAME
    stable request id; on uncertain, queries the receipt once.

    Returns (code, reply, error).
    """
    send = send or globals()['send']
    status_query = status_query or globals()['status']
    # Revalidate: the caller passes the expected session captured right
    # after readiness; compare against what the instance reports now.
    if session is not None:
        code_chk, reply_chk, _err = status_query(instance=request_id,
                                                 timeout=timeout)
        if code_chk == OK and isinstance(reply_chk, dict):
            live_session = reply_chk.get('session_id')
            if isinstance(live_session, str) and live_session \
                    and live_session != session:
                raise SessionMismatchError(session, live_session)
    code, reply, error = send(text, request_id=request_id, when=when,
                              session=session, instance=request_id,
                              source=source, timeout=timeout)
    if code == UNCERTAIN:
        code, reply, error = status_query(request_id=request_id,
                                          instance=request_id,
                                          timeout=timeout)
    return code, reply, error
