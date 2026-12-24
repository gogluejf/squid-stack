#!/usr/bin/env python3
"""End-to-end integration tests: real voice_core Coordinator/Delivery + real squid-os client
against a fake `squid-os` CLI subprocess shim and real Unix sockets.

Covers capture-to-queue happy path and error paths WITHOUT paid model calls,
without live keystroke injection, and without GTK (headless-safe). The fake
CLI is a stub script on the client's BIN path; discovery uses real socket
dial-probes in a temp runtime dir.

The controller is always driven with an explicit ``runtime_dir`` (the temp
dir) so discovery never touches the user's real runtime dir. The
launch-when-absent flow wires the real ``launch_tui`` / ``wait_for_ready`` /
``deliver_and_launch`` seams but injects the OS-level boundaries that would
touch a real terminal/process: spawn, recheck and the readiness probe.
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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'voice-core'))
import squid_sponge  # noqa: E402
import squid_client  # noqa: E402
from voice_core import Delivery, HexCapture  # noqa: E402

# Fake CLI: canned outcomes keyed by request id. Replies use protocol
# statuses the controller's _finalize actually accepts ('accepted' for the
# happy path; 'rejected' + code for permanent rejection).
FAKE_CLI = '''#!/usr/bin/env python3
import json, os, sys

log_path = os.environ["FAKE_LOG"]
text = sys.stdin.read()
with open(log_path, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": text}) + "\\n")

args = sys.argv[1:]
def flag(name):
    if name in args:
        return args[args.index(name) + 1]
    return None

if "status" in args:
    print(json.dumps({"version": 1, "request_id": flag("--id"),
                      "status": "pending", "session_id": "sess-live"}))
    sys.exit(0)
if "send" in args:
    rid = flag("--id")
    if rid == "reject-id":
        print(json.dumps({"version": 1, "request_id": rid,
                          "status": "rejected", "code": "queue_full"}))
        sys.exit(2)
    print(json.dumps({"version": 1, "request_id": rid, "status": "accepted",
                      "durability": "disk", "session_id": "sess-live",
                      "when": "step", "sequence": 7,
                      "queue_counts": {"step": 1, "turn": 0}}))
    sys.exit(0)
print(json.dumps({"version": 1, "status": "error", "code": "bad_command"}))
sys.exit(2)
'''


class _R:
    def __init__(self, returncode, stdout, stderr):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class IntegrationHarness(unittest.TestCase):
    """Real squid_client pointed at a fake CLI binary + temp runtime dir."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory(prefix='sponge-int-test-')
        self.addCleanup(self.tmp.cleanup)
        # chmod 700 dirs make the interpreter refuse to run scripts inside;
        # keep the tree group/other-readable like test_squid_client does.
        os.chmod(self.tmp.name, 0o755)
        root = Path(self.tmp.name)
        self.bin_path = root / 'squid-os'
        self.bin_path.write_text(FAKE_CLI)
        self.bin_path.chmod(self.bin_path.stat().st_mode | stat.S_IEXEC)
        self.log_path = root / 'cli-log.jsonl'
        os.environ['FAKE_LOG'] = str(self.log_path)
        self.addCleanup(lambda: os.environ.pop('FAKE_LOG', None))
        self.runtime = root / 'runtime'
        self.runtime.mkdir()
        old_bin = squid_client.BIN
        squid_client.BIN = str(self.bin_path)
        self.addCleanup(lambda: setattr(squid_client, 'BIN', old_bin))

        self.outbox = root / 'outbox.jsonl'
        self.states = []
        self.closed = 0
        self.logs = []
        self.stop_result = (0, 'integration transcript\n', '')
        self.controller = Delivery(
            client=squid_client,          # REAL client, fake CLI behind it
            outbox_path=self.outbox,
            on_state=self.states.append,
            on_close=lambda: setattr(self, 'closed', self.closed + 1),
            log=self.logs.append)

    # -- helpers ---------------------------------------------------------
    def cli_calls(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text()
                .splitlines() if line.strip()]

    def read_outbox(self):
        if not self.outbox.exists():
            return []
        return [json.loads(line) for line in self.outbox.read_text()
                .splitlines() if line.strip()]

    def live_socket(self, name):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self.runtime / (name + '.sock')))
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock

    def deliver(self, text, **kwargs):
        """Deliver against the temp runtime dir (never the real one)."""
        return self.controller.deliver(text, runtime_dir=self.runtime, **kwargs)

    def finish_capture(self):
        from voice_core import Coordinator

        def runner(args, **kw):
            if tuple(args) == ('hex', 'dictation', 'start'):
                return _R(0, '', '')
            return _R(self.stop_result[0], self.stop_result[1],
                      self.stop_result[2])

        core = Coordinator(hex_capture=HexCapture(runner=runner),
                           delivery=self.controller,
                           mode_check=lambda: True,
                           log=self.logs.append)
        core.start()
        return core.stop(runtime_dir=self.runtime).label


class CaptureToQueueTests(IntegrationHarness):
    """Full finish_capture -> deliver pipeline against the fake CLI."""

    def test_happy_path_single_instance_accepted(self):
        self.live_socket('inst-a')
        label = self.finish_capture()
        self.assertEqual(label, 'Queued')
        entries = self.read_outbox()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['status'], 'queued')
        self.assertEqual(entries[0]['text'], 'integration transcript')
        # Exactly one send, targeted at the discovered instance, when=step,
        # transcript only on stdin (never argv).
        sends = [c for c in self.cli_calls() if 'send' in c['argv']]
        self.assertEqual(len(sends), 1)
        argv = sends[0]['argv']
        self.assertEqual(argv[argv.index('--instance') + 1], 'inst-a')
        self.assertEqual(argv[argv.index('--when') + 1], 'step')
        self.assertEqual(sends[0]['stdin'], 'integration transcript')
        self.assertNotIn('integration', ' '.join(argv))
        self.assertEqual(self.closed, 1)
        self.assertIn('Queued', self.states)

    def test_unicode_newline_reaches_gateway_intact(self):
        self.live_socket('inst-a')
        self.stop_result = (0, 'héllo — ünïcode ✓\nsecond line\n', '')
        label = self.finish_capture()
        self.assertEqual(label, 'Queued')
        sends = [c for c in self.cli_calls() if 'send' in c['argv']]
        self.assertEqual(sends[0]['stdin'], 'héllo — ünïcode ✓\nsecond line')

    def test_no_speech_exit_4_sends_nothing(self):
        self.live_socket('inst-a')
        self.stop_result = (4, '',
                            'no speech detected')
        label = self.finish_capture()
        self.assertEqual(label, 'idle')
        self.assertEqual(self.read_outbox(), [])
        self.assertEqual(self.cli_calls(), [])

    def test_uncertain_retry_same_id_then_receipt_confirms(self):
        """Send exits 1 (uncertain) every attempt; bounded retries reuse the
        SAME id; the receipt query then confirms admission -> Queued."""
        self.live_socket('inst-a')
        # Force every send of this capture to be uncertain by patching the
        # client's send to report UNCERTAIN while recording the id.
        real_send = squid_client.send
        seen_ids = []

        def flaky_send(text, request_id=None, **kwargs):
            seen_ids.append(request_id)
            return (squid_client.UNCERTAIN, None, 'gateway unavailable')
        squid_client.send = flaky_send
        self.addCleanup(lambda: setattr(squid_client, 'send', real_send))
        label = self.deliver('flaky capture')
        self.assertEqual(label, 'Queued')  # receipt query confirmed it
        self.assertEqual(len(seen_ids), Delivery.MAX_ATTEMPTS)
        self.assertEqual(len(set(seen_ids)), 1, 'every retry reuses one stable id')
        entry = self.read_outbox()[0]
        self.assertEqual(entry['status'], 'queued')
        self.assertEqual(entry['request_id'], seen_ids[0])
        # Receipt query carried the same id through the real CLI.
        statuses = [c for c in self.cli_calls() if 'status' in c['argv']]
        self.assertTrue(statuses)
        last = statuses[-1]['argv']
        self.assertEqual(last[last.index('--id') + 1], seen_ids[0])

    def test_permanent_rejection_not_retried_entry_kept(self):
        self.live_socket('inst-a')
        real_send = squid_client.send

        def reject_send(text, request_id=None, **kwargs):
            return (squid_client.REJECTED,
                    {'version': 1, 'request_id': request_id,
                     'status': 'rejected', 'code': 'queue_full'}, '')
        squid_client.send = reject_send
        self.addCleanup(lambda: setattr(squid_client, 'send', real_send))
        label = self.deliver('too big')
        self.assertEqual(label, 'failed')
        entry = self.read_outbox()[0]
        self.assertEqual(entry['status'], 'rejected:queue_full')
        self.assertEqual(entry['text'], 'too big')
        sends = [c for c in self.cli_calls() if 'send' in c['argv']]
        self.assertEqual(len(sends), 0, 'rejection is final — no CLI send at all')
        self.assertIn('Failed: queue_full', self.states)

    def test_ambiguous_multi_instance_no_send_visible_failure(self):
        self.live_socket('inst-a')
        self.live_socket('inst-b')
        label = self.deliver('which terminal?')
        self.assertEqual(label, 'failed')
        entry = self.read_outbox()[0]
        self.assertEqual(entry['status'], 'rejected:ambiguous_target')
        self.assertEqual(entry['text'], 'which terminal?')
        self.assertEqual(self.cli_calls(), [], 'never guess between instances')
        self.assertEqual(self.closed, 1)
        self.assertIn('Failed: ambiguous_target', self.states)


class LaunchWhenAbsentTests(IntegrationHarness):
    """Zero live instances: real deliver_and_launch seam driven by injected
    spawn/recheck/probe (no real terminal opened, no real readiness sleep)."""

    def _controller_with_launch_seams(self, token='tok-new', ready=True,
                                      session='sess-live'):
        """Wire the real client but inject the OS-level seams that would
        touch a real terminal/process or block on readiness: the launch call
        (which internally uses injected spawn + recheck) and the readiness
        wait (which internally uses an injected probe).

        The controller's ``deliver`` is given explicit ``launch`` /
        ``wait_ready`` callbacks so the flow runs through the REAL
        ``launch_tui`` and ``wait_for_ready`` logic with those boundaries
        faked — no real terminal, no real sleep.
        """
        session_val = session
        # No live instances anywhere: discovery finds nothing, so the
        # controller takes the launch path.
        real_find = squid_client.find_instances
        squid_client.find_instances = lambda runtime_dir=None: []
        self.addCleanup(lambda: setattr(squid_client, 'find_instances', real_find))

        # Deterministic token instead of a fresh uuid each call.
        real_uuid = squid_client.uuidlib.uuid4
        squid_client.uuidlib.uuid4 = lambda: token
        self.addCleanup(lambda: setattr(squid_client.uuidlib, 'uuid4', real_uuid))

        # Spawn seam: pretend a terminal process came up (pid 9999).
        real_spawn = squid_client._default_spawn
        squid_client._default_spawn = lambda argv, cwd=None: 9999
        self.addCleanup(lambda: setattr(squid_client, '_default_spawn', real_spawn))

        # Recheck under the lock: still zero instances (nothing appeared).
        real_recheck = squid_client._default_recheck
        squid_client._default_recheck = lambda runtime_dir=None: []
        self.addCleanup(lambda: setattr(squid_client, '_default_recheck', real_recheck))

        # Readiness probe: only our token answers, and only when ready.
        real_probe = squid_client._default_probe
        squid_client._default_probe = lambda instance, timeout=None: \
            instance == token and ready
        self.addCleanup(lambda: setattr(squid_client, '_default_probe', real_probe))

        # Status: our token reports the post-launch session identity.
        real_status = squid_client.status

        def scoped_status(request_id=None, session=None, instance=None,
                          timeout=None):
            if instance == token:
                return (0, {'version': 1, 'request_id': request_id,
                            'status': 'pending', 'session_id': session_val}, '')
            return real_status(request_id=request_id, session=session,
                               instance=instance, timeout=timeout)
        squid_client.status = scoped_status
        self.addCleanup(lambda: setattr(squid_client, 'status', real_status))

        # Route the controller's launch path through the real launch/readiness
        # functions with the injected boundaries above. These callbacks are
        # returned so each test can hand them to deliver() explicitly.
        def launch(rd):
            return squid_client.launch_tui(runtime_dir=rd)
        def wait_ready(inst):
            return squid_client.wait_for_ready(inst)
        return launch, wait_ready

    def test_zero_instance_launch_ready_send_accepted(self):
        launch, wait_ready = self._controller_with_launch_seams(
            token='tok-new', ready=True)
        label = self.deliver('anyone there?', launch=launch, wait_ready=wait_ready)
        self.assertEqual(label, 'Queued')
        entry = self.read_outbox()[0]
        self.assertEqual(entry['status'], 'queued')
        self.assertEqual(entry['text'], 'anyone there?')
        # The send went to the NEWLY launched instance token, with the
        # revalidated session, and the transcript stayed on stdin only.
        sends = [c for c in self.cli_calls() if 'send' in c['argv']]
        self.assertEqual(len(sends), 1)
        argv = sends[0]['argv']
        self.assertEqual(argv[argv.index('--instance') + 1], 'tok-new')
        self.assertEqual(argv[argv.index('--session') + 1], 'sess-live')
        self.assertEqual(sends[0]['stdin'], 'anyone there?')
        self.assertIn('Starting Squid…', self.states)
        # Serialized-launch lock was actually taken in the runtime dir.
        self.assertTrue((self.runtime / squid_client.LAUNCH_LOCK_NAME).exists())

    def test_launch_timeout_keeps_transcript_visibly(self):
        launch, wait_ready = self._controller_with_launch_seams(
            token='tok-new', ready=False)
        # Fast-forward the readiness clock so the timeout is instant instead
        # of a real 15s sleep: probe always fails, monotonic jumps past the
        # deadline on the first remaining-check.
        import time as _time
        fast_mono = [0.0]

        def jump_monotonic():
            fast_mono[0] += squid_client.READY_TIMEOUT + 1
            return fast_mono[0]
        fast_wait = lambda inst: squid_client.wait_for_ready(
            inst, monotonic=jump_monotonic, sleep=lambda _s: None)
        label = self.deliver('still here?', launch=launch, wait_ready=fast_wait)
        self.assertEqual(label, 'failed')
        entry = self.read_outbox()[0]
        self.assertEqual(entry['status'], 'rejected:launch_timeout')
        self.assertEqual(entry['text'], 'still here?')
        self.assertIn('not admission-ready', entry['error'])
        self.assertEqual([c for c in self.cli_calls() if 'send' in c['argv']], [])
        self.assertIn('Failed: launch_timeout', self.states)

    def test_session_mismatch_after_launch_rejects_not_reroutes(self):
        """Instance reports a different live session than captured at
        readiness: SessionMismatchError -> visible rejection, no send."""
        launch, wait_ready = self._controller_with_launch_seams(
            token='tok-new', ready=True, session='sess-live')
        real_status = squid_client.status
        # Stateful: first call (current_session at readiness) sees sess-live;
        # second call (revalidation inside deliver_and_launch) sees sess-other.
        calls = {'n': 0}

        def mismatch_status(request_id=None, session=None, instance=None,
                            timeout=None):
            if instance == 'tok-new':
                calls['n'] += 1
                sid = 'sess-live' if calls['n'] == 1 else 'sess-other'
                return (0, {'version': 1, 'request_id': request_id,
                            'status': 'pending', 'session_id': sid}, '')
            return real_status(request_id=request_id, session=session,
                               instance=instance, timeout=timeout)
        squid_client.status = mismatch_status
        self.addCleanup(lambda: setattr(squid_client, 'status', real_status))
        label = self.deliver('who are you now?', launch=launch,
                             wait_ready=wait_ready)
        self.assertEqual(label, 'failed')
        entry = self.read_outbox()[0]
        self.assertEqual(entry['status'], 'rejected:session_changed')
        self.assertEqual(entry['text'], 'who are you now?')
        self.assertEqual([c for c in self.cli_calls() if 'send' in c['argv']], [])
        self.assertIn('Failed: session_changed', self.states)


class OutboxPersistenceTests(IntegrationHarness):
    def test_legacy_entries_pass_through_untouched(self):
        legacy = {'timestamp': 1794899847.17, 'text': 'old xdotool entry',
                  'status': 'x-events-sent', 'error': ''}
        self.outbox.write_text(json.dumps(legacy, ensure_ascii=False) + '\n')
        self.live_socket('inst-a')
        label = self.deliver('new capture')
        self.assertEqual(label, 'Queued')
        entries = self.read_outbox()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0], legacy, 'legacy line must survive byte-for-byte')
        self.assertEqual(entries[1]['status'], 'queued')

    def test_outbox_file_is_private_0600(self):
        self.live_socket('inst-a')
        self.deliver('perm check')
        mode = self.outbox.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)


if __name__ == '__main__':
    unittest.main()
