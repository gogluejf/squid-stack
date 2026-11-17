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
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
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


if __name__ == '__main__':
    unittest.main()
