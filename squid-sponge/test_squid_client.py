#!/usr/bin/env python3
"""Tests for squid_client using a fake squid-os executable and real unix sockets.

No live TUI, no paid model calls, no keystroke injection. The fake CLI is a
small Python script that echoes its argv to a log file, reads stdin, and
returns canned JSON + exit codes based on the request id it sees.
"""
import json
import os
import socket
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'stack-core'))
import squid_client  # noqa: E402

FAKE_CLI = '''#!/usr/bin/env python3
import json, os, sys

log_path = os.environ["FAKE_LOG"]
text = sys.stdin.read()
with open(log_path, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": text}) + "\\n")

args = sys.argv[1:]
if "status" in args:
    print(json.dumps({"version": 1, "request_id": "r-unknown",
                      "status": "pending", "session_id": "sess-live"}))
    sys.exit(0)
if "send" in args:
    rid = None
    if "--id" in args:
        rid = args[args.index("--id") + 1]
    if rid == "uncertain-id":
        print("gateway unavailable", file=sys.stderr)
        sys.exit(1)
    if rid == "reject-id":
        print(json.dumps({"version": 1, "request_id": rid,
                          "status": "rejected", "code": "queue_full"}))
        sys.exit(2)
    print(json.dumps({"version": 1, "request_id": rid, "status": "accepted",
                      "durability": "disk", "session_id": "sess-abc",
                      "when": "step", "sequence": 7,
                      "queue_counts": {"step": 1, "turn": 0}}))
    sys.exit(0)
print(json.dumps({"version": 1, "status": "error", "code": "bad_command"}))
sys.exit(2)
'''


class FakeCliMixin:
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory(prefix='squid-cli-test-')
        self.addCleanup(self.tmp.cleanup)
        # chmod 700: the interpreter refuses to run scripts from a private
        # (0700) temp dir, so the dir itself must stay group/other-readable.
        os.chmod(self.tmp.name, 0o755)
        root = Path(self.tmp.name)
        self.bin_path = root / 'squid-os'
        self.bin_path.write_text(FAKE_CLI)
        self.bin_path.chmod(self.bin_path.stat().st_mode | stat.S_IEXEC)
        self.log_path = root / 'cli-log.jsonl'
        # The fake CLI records argv+stdin via FAKE_LOG; export it so the
        # subprocess inherits it (subprocess.run uses the parent environment).
        os.environ['FAKE_LOG'] = str(self.log_path)
        self.addCleanup(lambda: os.environ.pop('FAKE_LOG', None))
        env = dict(os.environ)
        env['SQUID_OS_BIN'] = str(self.bin_path)
        env.pop('SQUID_RUNTIME_DIR', None)
        self._old_bin = squid_client.BIN
        squid_client.BIN = str(self.bin_path)
        self.addCleanup(lambda: setattr(squid_client, 'BIN', self._old_bin))
        self.env = env

    def cli_calls(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines()
                if line.strip()]


class SendTests(FakeCliMixin, unittest.TestCase):
    def test_stdin_passthrough_unicode_newlines(self):
        text = 'héllo wörld\nline two — ünïcode ✓\ntrailing newline\n'
        code, reply, error = squid_client.send(text, request_id='r-1',
                                               when='step', session='sess-abc')
        self.assertEqual(code, 0)
        self.assertFalse(error)
        self.assertEqual(reply['status'], 'accepted')
        calls = self.cli_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['stdin'], text)
        # Text must never appear on argv.
        self.assertNotIn('héllo', ' '.join(calls[0]['argv']))
        # Flags carry when/session/source/id.
        argv = calls[0]['argv']
        self.assertIn('--when', argv)
        self.assertEqual(argv[argv.index('--when') + 1], 'step')
        self.assertIn('--session', argv)
        self.assertEqual(argv[argv.index('--session') + 1], 'sess-abc')
        self.assertIn('--id', argv)
        self.assertEqual(argv[argv.index('--id') + 1], 'r-1')

    def test_exit_code_classification_rejected(self):
        code, reply, _ = squid_client.send('x', request_id='reject-id')
        self.assertEqual(code, 2)
        self.assertEqual(reply['status'], 'rejected')
        self.assertEqual(reply['code'], 'queue_full')

    def test_exit_code_classification_uncertain(self):
        code, reply, error = squid_client.send('x', request_id='uncertain-id')
        self.assertEqual(code, 1)
        self.assertIsNone(reply)
        self.assertIn('unavailable', error)

    def test_missing_binary_is_uncertain(self):
        old = squid_client.BIN
        squid_client.BIN = '/nonexistent/squid-os-binary'
        try:
            code, reply, error = squid_client.send('x', request_id='r-9')
        finally:
            squid_client.BIN = old
        self.assertEqual(code, 1)
        self.assertIsNone(reply)
        self.assertIn('not found', error)

    def test_timeout_is_uncertain(self):
        slow = Path(self.tmp.name) / 'slow-squid-os'
        slow.write_text('#!/bin/sh\nsleep 5\n')
        slow.chmod(slow.stat().st_mode | stat.S_IEXEC)
        old = squid_client.BIN
        squid_client.BIN = str(slow)
        try:
            code, reply, error = squid_client.send('x', request_id='r-9', timeout=0.5)
        finally:
            squid_client.BIN = old
        self.assertEqual(code, 1)
        self.assertIsNone(reply)
        self.assertIn('timeout', error)


class DiscoveryTests(FakeCliMixin, unittest.TestCase):
    def make_socket(self, name, live=True):
        base = Path(self.tmp.name) / 'runtime'
        base.mkdir(exist_ok=True)
        sock_path = base / (name + '.sock')
        if live:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(sock_path))
            server.listen(1)
            self.addCleanup(server.close)
        else:
            # Stale file: exists but nothing listens -> connect fails.
            sock_path.touch()
        return base

    def test_find_instances_dial_probe(self):
        base = self.make_socket('inst-a', live=True)
        self.make_socket('inst-b', live=False)   # stale
        (base / 'notes.txt').write_text('not a socket')
        instances = squid_client.find_instances(base)
        self.assertEqual(instances, ['inst-a'])

    def test_resolve_instance_outcomes(self):
        self.assertEqual(squid_client.resolve_instance([]), ('no_tui', None))
        self.assertEqual(squid_client.resolve_instance(['only']), ('ok', 'only'))
        self.assertEqual(squid_client.resolve_instance(['a', 'b']),
                         ('ambiguous', None))

    def test_discover_and_send_none(self):
        empty = Path(self.tmp.name) / 'empty-runtime'
        outcome, code, reply, error = squid_client.discover_and_send(
            'text', request_id='r-1', runtime_dir=empty)
        self.assertEqual(outcome, 'no_tui')
        self.assertIsNone(reply)
        self.assertIn('no running TUI', error)
        self.assertEqual(self.cli_calls(), [])  # nothing sent

    def test_discover_and_send_ambiguous(self):
        base = self.make_socket('inst-a', live=True)
        self.make_socket('inst-b', live=True)
        outcome, code, reply, error = squid_client.discover_and_send(
            'text', request_id='r-1', runtime_dir=base)
        self.assertEqual(outcome, 'ambiguous')
        self.assertIn('multiple', error)
        self.assertEqual(self.cli_calls(), [])  # never guess a target

    def test_discover_and_send_single_auto_target(self):
        base = self.make_socket('inst-a', live=True)
        outcome, code, reply, error = squid_client.discover_and_send(
            'text', request_id='r-1', runtime_dir=base)
        self.assertEqual(outcome, 'ok')
        self.assertEqual(code, 0)
        self.assertEqual(reply['status'], 'accepted')
        argv = self.cli_calls()[0]['argv']
        self.assertIn('--instance', argv)
        self.assertEqual(argv[argv.index('--instance') + 1], 'inst-a')

    def test_explicit_instance_skips_discovery(self):
        outcome, code, reply, _ = squid_client.discover_and_send(
            'text', request_id='r-1', instance='explicit-1',
            runtime_dir=Path(self.tmp.name) / 'does-not-exist')
        self.assertEqual(outcome, 'ok')
        self.assertEqual(code, 0)


class StatusTests(FakeCliMixin, unittest.TestCase):
    def test_status_returns_session_identity(self):
        code, reply, _ = squid_client.status(request_id='r-1')
        self.assertEqual(code, 0)
        self.assertEqual(reply['session_id'], 'sess-live')

    def test_current_session_helper(self):
        self.assertEqual(squid_client.current_session(), 'sess-live')


class TerminalArgvTests(unittest.TestCase):
    def setUp(self):
        self._old_env = os.environ.pop('SQUID_OS_TERMINAL', None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._old_env is not None:
            os.environ['SQUID_OS_TERMINAL'] = self._old_env
        else:
            os.environ.pop('SQUID_OS_TERMINAL', None)

    def test_env_override_wins_and_is_shell_split(self):
        os.environ['SQUID_OS_TERMINAL'] = '/usr/bin/my-term --title sponge --'
        self.assertEqual(squid_client.terminal_argv(),
                         ['/usr/bin/my-term', '--title', 'sponge', '--'])

    def test_candidate_selection_prefers_first_on_path(self):
        # x-terminal-emulator and gnome-terminal are both on this machine;
        # the candidate order must pick x-terminal-emulator first.
        argv = squid_client.terminal_argv()
        self.assertEqual(argv[0], 'x-terminal-emulator')
        self.assertEqual(argv[-1], '--')

    def test_no_transcript_or_prefill_in_default_argv(self):
        argv = squid_client.terminal_argv()
        joined = ' '.join(argv)
        self.assertNotIn('run', argv)          # no `squid-os run` workaround
        self.assertNotIn('-p', argv)           # no prompt prefill flag
        self.assertNotIn('transcript', joined)


class LaunchTuiTests(FakeCliMixin, unittest.TestCase):
    def make_runtime(self):
        base = Path(self.tmp.name) / 'launch-runtime'
        base.mkdir(exist_ok=True)
        return base

    def test_launch_mints_uuid_token_and_builds_tui_argv(self):
        base = self.make_runtime()
        spawned = []

        def spawn(argv, cwd=None):
            spawned.append((list(argv), cwd))
            return 777
        token, pid = squid_client.launch_tui(spawn=spawn, runtime_dir=base)
        self.assertEqual(pid, 777)
        # Fresh uuid4 token per launch.
        import uuid as u
        parsed = u.UUID(token)
        self.assertEqual(parsed.version, 4)
        argv, cwd = spawned[0]
        # TUI command carries the token; transcript never appears in argv.
        self.assertIn('--input-instance', argv)
        self.assertEqual(argv[argv.index('--input-instance') + 1], token)
        self.assertIn('tui', argv)
        self.assertNotIn('secret-transcript-text', ' '.join(argv))
        self.assertIsNone(cwd)  # DEFAULT_LAUNCH_CWD is None (no guessed repo)
        # Lockfile exists in the runtime dir after the serialized launch.
        self.assertTrue((base / squid_client.LAUNCH_LOCK_NAME).exists())

    def test_launch_rechecks_after_lock_and_refuses_duplicate(self):
        """Recheck under the lock sees a live instance -> LaunchError, no
        spawn. This is what makes two simultaneous senders launch once."""
        base = self.make_runtime()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(base / 'other-inst.sock'))
        sock.listen(1)
        self.addCleanup(sock.close)
        spawned = []
        with self.assertRaises(squid_client.LaunchError) as ctx:
            squid_client.launch_tui(spawn=lambda a, c=None: spawned.append(a),
                                    runtime_dir=base)
        self.assertIn('refusing to open a duplicate terminal', str(ctx.exception))
        self.assertEqual(spawned, [])

    def test_spawn_failure_raises_launch_error(self):
        base = self.make_runtime()

        def boom(argv, cwd=None):
            raise FileNotFoundError('x-terminal-emulator not found')
        with self.assertRaises(squid_client.LaunchError) as ctx:
            squid_client.launch_tui(spawn=boom, runtime_dir=base)
        self.assertIn('not found', str(ctx.exception))

    def test_zero_instance_recheck_spawns_exactly_once(self):
        """Two callers racing for the lock: the recheck runs AFTER the lock,
        so with no instances either caller would spawn — but once the first
        caller's instance appears, the second refuses. Simulate the race by
        having the recheck create the socket on its first call only."""
        base = self.make_runtime()
        calls = {'recheck': 0}
        spawned = []

        def recheck(runtime_dir=None):
            calls['recheck'] += 1
            if calls['recheck'] == 1:
                # First caller wins: nothing live yet, it spawns.
                return []
            # Second caller: the first one's socket now exists.
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(base / 'first-token.sock'))
            sock.listen(1)
            self.addCleanup(sock.close)
            return ['first-token']
        t1, p1 = squid_client.launch_tui(spawn=lambda a, **kw: 111,
                                         recheck=recheck, runtime_dir=base)
        with self.assertRaises(squid_client.LaunchError):
            squid_client.launch_tui(spawn=lambda a, **kw: 222,
                                    recheck=recheck, runtime_dir=base)
        self.assertEqual(calls['recheck'], 2)
        import uuid as u
        self.assertTrue(u.UUID(t1).version == 4)
        self.assertEqual(p1, 111)


class ReadinessTests(FakeCliMixin, unittest.TestCase):
    def test_ready_immediately_true(self):
        sleeps = []
        self.assertTrue(squid_client.wait_for_ready(
            'tok', probe=lambda inst: True, sleep=sleeps.append))
        self.assertEqual(sleeps, [])

    def test_backoff_sequence_until_ready(self):
        """Probe fails twice then succeeds; sleep gets the capped backoff
        sequence 0.25, 0.5 (exact named constants, no magic numbers)."""
        probes = iter([False, False, True])
        seen_instances = []
        sleeps = []
        ready = squid_client.wait_for_ready(
            'tok-x', probe=lambda inst: (seen_instances.append(inst),
                                         next(probes))[1],
            sleep=sleeps.append,
            deadline=time.monotonic() + 60.0)
        self.assertTrue(ready)
        self.assertEqual(seen_instances, ['tok-x', 'tok-x', 'tok-x'])
        self.assertEqual(sleeps, [squid_client.READY_INITIAL_DELAY,
                                  squid_client.READY_INITIAL_DELAY * 2])

    def test_timeout_returns_false_at_deadline(self):
        sleeps = []
        ready = squid_client.wait_for_ready(
            'tok', probe=lambda inst: False, sleep=sleeps.append,
            deadline=time.monotonic() + 0.0)
        self.assertFalse(ready)
        self.assertEqual(sleeps, [])  # no sleep past the deadline

    def test_backoff_capped_at_max_delay(self):
        """After enough failures the delay saturates at READY_MAX_DELAY.
        Uses a fake monotonic clock (injected, not monkeypatched)."""
        clock = {'t': 0.0}
        sleeps = []

        def fake_sleep(d):
            sleeps.append(d)
            clock['t'] += d
        ready = squid_client.wait_for_ready(
            'tok', probe=lambda inst: False, sleep=fake_sleep,
            monotonic=lambda: clock['t'],
            deadline=squid_client.READY_TIMEOUT)
        self.assertFalse(ready)
        # Delays: .25, .5, 1.0, 1.0, ... capped at READY_MAX_DELAY.
        self.assertGreater(len(sleeps), 3)
        self.assertEqual(max(sleeps), squid_client.READY_MAX_DELAY)
        self.assertTrue(all(d <= squid_client.READY_MAX_DELAY for d in sleeps))
        # Bounded: total simulated time stayed within the deadline budget.
        self.assertLessEqual(clock['t'], squid_client.READY_TIMEOUT + 0.001)


class DeliverAndLaunchTests(FakeCliMixin, unittest.TestCase):
    def test_send_carries_stable_id_and_session(self):
        code, reply, error = squid_client.deliver_and_launch(
            'hello new tui', request_id='r-stable', session='sess-live')
        self.assertEqual(code, 0)
        self.assertEqual(reply['status'], 'accepted')
        calls = self.cli_calls()
        # One status revalidation + one send (+ receipt query only on UNCERTAIN).
        sends = [c for c in calls if 'send' in c['argv']]
        self.assertEqual(len(sends), 1)
        argv = sends[0]['argv']
        self.assertEqual(argv[argv.index('--id') + 1], 'r-stable')
        self.assertEqual(argv[argv.index('--session') + 1], 'sess-live')
        self.assertEqual(sends[0]['stdin'], 'hello new tui')

    def test_uncertain_triggers_receipt_query_same_id(self):
        # The fake CLI exits 1 (uncertain) for `send --id uncertain-id` and
        # answers OK for `status`; deliver_and_launch must fall back to the
        # receipt query with the SAME id.
        code, reply, error = squid_client.deliver_and_launch(
            'flaky', request_id='uncertain-id', session=None)
        self.assertEqual(code, 0)
        self.assertEqual(reply['status'], 'pending')
        calls = self.cli_calls()
        sends = [c for c in calls if 'send' in c['argv']]
        statuses = [c for c in calls if 'status' in c['argv']]
        # No revalidation status (session=None); exactly one send and one
        # post-failure receipt query carrying the same stable id.
        self.assertEqual(len(sends), 1)
        self.assertEqual(len(statuses), 1)
        argv = statuses[0]['argv']
        self.assertIn('--id', argv)
        self.assertEqual(argv[argv.index('--id') + 1], 'uncertain-id')


class RuntimeDirResolutionTests(unittest.TestCase):
    """find_instances must never crash the delivery worker on odd overrides."""

    def test_none_override_uses_default_dir(self):
        # No crash, returns a list (empty is fine in the test env).
        instances = squid_client.find_instances(None)
        self.assertIsInstance(instances, list)

    def test_explicit_temp_dir_returns_empty_list(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(squid_client.find_instances(tmp), [])

    def test_resolve_helper_prefers_override(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            self.assertEqual(squid_client._resolve_runtime_dir(tmp), Path(tmp))


if __name__ == '__main__':
    unittest.main()
