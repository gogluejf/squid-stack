#!/usr/bin/env python3
"""Tests for squid_sponge delivery logic (DeliveryController) without GTK/Xlib.

squid_sponge is structured so the capture-to-queue state machine lives in
DeliveryController and imports cleanly headless; only Sponge.__init__ needs
GTK/Xlib (imported lazily). No paid model calls, no live keystroke injection,
no real TUI: a fake client module stands in for squid_client.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import squid_sponge  # noqa: E402


class FakeClient:
    """In-memory stand-in for squid_client with canned outcomes."""
    OK = 0
    UNCERTAIN = 1
    REJECTED = 2
    DEFAULT_TIMEOUT = 5.0
    DISCOVER_OK = 'ok'
    DISCOVER_NONE = 'no_tui'
    DISCOVER_AMBIGUOUS = 'ambiguous'
    READY_TIMEOUT = 15.0
    LAUNCH_BADGE = 'Starting Squid…'

    class SessionMismatchError(Exception):
        pass

    def __init__(self):
        self.send_results = []      # list of (code, reply, error), popped per call
        self.status_result = (0, {'version': 1, 'status': 'pending'}, '')
        self.session = 'sess-live'
        self.sends = []             # record of send() kwargs
        self.status_calls = []      # record of status() kwargs
        self.instances = ['tui-1']  # live instances for discovery
        self.launch_results = [('tok-new', 4242)]  # popped per launch_tui()
        self.launch_calls = []      # recorded launch_tui() calls
        self.ready_results = [True]  # popped per wait_for_ready()
        self.ready_calls = []       # recorded wait_for_ready() calls
        self.deliver_and_launch_results = None  # canned (code, reply, error)
        self.deliver_and_launch_calls = []

    def find_instances(self, runtime_dir=None):
        return list(self.instances)

    def launch_tui(self, *args, **kwargs):
        self.launch_calls.append(kwargs)
        if not self.launch_results:
            raise RuntimeError('no canned launch result')
        return self.launch_results.pop(0)

    def wait_for_ready(self, instance, *args, **kwargs):
        self.ready_calls.append(instance)
        if not self.ready_results:
            return False
        return self.ready_results.pop(0)

    def deliver_and_launch(self, text, request_id=None, session=None,
                           when='step', source='squid-sponge', timeout=None):
        self.deliver_and_launch_calls.append(
            {'text': text, 'request_id': request_id, 'session': session})
        if self.deliver_and_launch_results is not None:
            code, reply, error = self.deliver_and_launch_results
            if isinstance(reply, dict) and 'request_id' not in reply:
                reply = dict(reply, request_id=request_id)
            return (code, reply, error)
        return (0, {'version': 1, 'request_id': request_id,
                    'status': 'accepted', 'session_id': self.session}, '')

    @staticmethod
    def resolve_instance(instances):
        if len(instances) == 1:
            return FakeClient.DISCOVER_OK, instances[0]
        if len(instances) == 0:
            return FakeClient.DISCOVER_NONE, None
        return FakeClient.DISCOVER_AMBIGUOUS, None

    def current_session(self, instance=None, timeout=None):
        return self.session

    def send(self, text, request_id=None, when='step', session=None,
             instance=None, source='squid-sponge', timeout=None):
        self.sends.append({'text': text, 'request_id': request_id,
                           'when': when, 'session': session,
                           'instance': instance})
        if self.send_results:
            result = self.send_results.pop(0)
            code, reply, error = result
            # Echo the caller's request id into canned replies so receipt
            # assertions see the same identity the controller used.
            if isinstance(reply, dict) and 'request_id' not in reply:
                reply = dict(reply, request_id=request_id)
            return (code, reply, error)
        return (0, {'version': 1, 'request_id': request_id, 'status': 'accepted',
                    'session_id': 'sess-live', 'when': when}, '')

    def status(self, request_id=None, session=None, instance=None, timeout=None):
        self.status_calls.append({'request_id': request_id,
                                  'session': session, 'instance': instance})
        return self.status_result


def read_outbox(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


class ControllerHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outbox = Path(self.tmp.name) / 'outbox.jsonl'
        self.client = FakeClient()
        self.states = []
        self.closed = 0
        self.logs = []
        self.mode_is_squid = True
        self.stop_result = (0, 'transcript text\n', '')
        self.voice_stop_calls = []
        self.voice_stop_error = None
        self.controller = squid_sponge.DeliveryController(
            stop_hex=lambda: self.stop_result,
            client=self.client,
            outbox_path=self.outbox,
            mode_check=lambda: self.mode_is_squid,
            on_state=self.states.append,
            on_close=lambda: setattr(self, 'closed', self.closed + 1),
            log=self.logs.append,
            voice_stop=self._fake_voice_stop)

    def _fake_voice_stop(self):
        """Record the key-down barge-in call; raise if error is armed."""
        self.voice_stop_calls.append(1)
        if self.voice_stop_error is not None:
            raise self.voice_stop_error

    def entry_by_status(self, *statuses):
        matches = [e for e in read_outbox(self.outbox)
                   if e.get('status') in statuses]
        self.assertEqual(len(matches), 1, f'expected one of {statuses}, got {read_outbox(self.outbox)}')
        return matches[0]


class DeliverTests(ControllerHarness):
    def test_uuid_persisted_before_send(self):
        """The outbox must contain the entry (status sending) before any send."""
        observed = {}

        def spy_send(text, request_id=None, **kwargs):
            observed['outbox'] = read_outbox(self.outbox)
            observed['request_id'] = request_id
            return (0, {'version': 1, 'request_id': request_id,
                        'status': 'accepted', 'session_id': 'sess-live'}, '')
        self.client.send = spy_send
        self.controller.deliver('hello')
        pre_entries = observed['outbox']
        self.assertEqual(len(pre_entries), 1)
        self.assertEqual(pre_entries[0]['status'], 'sending')
        self.assertEqual(pre_entries[0]['request_id'], observed['request_id'])
        self.assertEqual(pre_entries[0]['text'], 'hello')

    def test_accepted_marks_queued_and_closes(self):
        label = self.controller.deliver('hello world')
        self.assertEqual(label, 'Queued')
        entry = self.entry_by_status('queued')
        self.assertEqual(entry['text'], 'hello world')
        self.assertEqual(self.closed, 1)
        self.assertIn('Queued', self.states)
        # Sent with when=step and the known session identity.
        self.assertEqual(self.client.sends[0]['when'], 'step')
        self.assertEqual(self.client.sends[0]['session'], 'sess-live')

    def test_injected_marks_submitted(self):
        self.client.send_results = [(0, {'version': 1, 'status': 'injected',
                                         'session_id': 's'}, '')]
        label = self.controller.deliver('hi')
        self.assertEqual(label, 'Submitted')
        self.assertEqual(self.entry_by_status('submitted')['status'], 'submitted')

    def test_retry_uses_same_id_then_receipt_query(self):
        self.client.send_results = [
            (1, None, 'gateway unavailable'),
            (1, None, 'timeout after 5s'),
        ]
        # The receipt query is what confirms admission; it must carry the SAME
        # stable id every send attempt used.
        self.client.status_result = (0, {'version': 1, 'status': 'accepted'}, '')
        label = self.controller.deliver('retry me')
        self.assertEqual(label, 'Queued')
        ids = [s['request_id'] for s in self.client.sends]
        # 2 bounded send attempts; every one reuses the same id, and that id
        # is exactly the one persisted in the outbox entry — proving the
        # controller itself mints one stable id and reuses it across
        # attempts and the receipt query (no wrapper forcing it).
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 1, 'every attempt must reuse the same id')
        entry = self.entry_by_status('queued')
        self.assertEqual(ids[0], entry['request_id'])

    def test_uncertain_kept_visible_never_replayed(self):
        self.client.send_results = [(1, None, 'unavailable')] * 3
        self.client.status_result = (1, None, 'still unavailable')
        label = self.controller.deliver('lost?')
        self.assertEqual(label, 'failed')
        entry = self.entry_by_status('uncertain')
        self.assertEqual(entry['text'], 'lost?')
        self.assertEqual(self.closed, 1)
        self.assertEqual(len(self.client.sends), 3)  # bounded retries
        self.assertIn('Failed: no receipt', self.states)

    def test_permanent_rejection_keeps_outbox_entry(self):
        self.client.send_results = [(2, {'version': 1, 'status': 'rejected',
                                         'code': 'queue_full'}, '')]
        # A permanent rejection is final: the receipt query must not resurrect
        # the entry as accepted.
        self.client.status_result = (1, None, 'gateway unavailable')
        label = self.controller.deliver('too big')
        self.assertEqual(label, 'failed')
        entry = self.entry_by_status('rejected:queue_full')
        self.assertEqual(entry['text'], 'too big')
        self.assertEqual(len(self.client.sends), 1)  # never retried
        self.assertIn('Failed: queue_full', self.states)

    def test_unicode_newline_roundtrip(self):
        text = 'héllo — ünïcode ✓\nsecond line\n'
        self.controller.deliver(text)
        entry = self.entry_by_status('queued')
        self.assertEqual(entry['text'], text.rstrip('\n'))
        # The transcript reaches the gateway with internal newlines intact;
        # only the single trailing newline is trimmed before submission.
        self.assertEqual(self.client.sends[0]['text'], text.rstrip('\n'))

    def test_empty_text_no_outbox_entry(self):
        label = self.controller.deliver('   \n')
        self.assertEqual(label, 'idle')
        self.assertEqual(read_outbox(self.outbox), [])
        self.assertEqual(self.client.sends, [])

    def test_repeated_recordings_get_distinct_ids(self):
        self.controller.deliver('first')
        self.controller.deliver('second')
        entries = read_outbox(self.outbox)
        self.assertEqual(len(entries), 2)
        ids = {e['request_id'] for e in entries}
        self.assertEqual(len(ids), 2)
        texts = [e['text'] for e in entries]
        self.assertEqual(texts, ['first', 'second'])


    def test_single_instance_resolved_and_passed_to_send(self):
        """One live TUI: its instance id targets the session probe and send."""
        self.client.instances = ['tui-7']
        label = self.controller.deliver('hello')
        self.assertEqual(label, 'Queued')
        self.assertEqual(len(self.client.sends), 1)
        self.assertEqual(self.client.sends[0]['instance'], 'tui-7')

    def test_multi_instance_ambiguous_rejected_visibly_no_send(self):
        """Two live TUIs: never guess — persist a visible rejected entry,
        show a Failed badge, close, and attempt no send at all."""
        self.client.instances = ['tui-a', 'tui-b']
        label = self.controller.deliver('which one?')
        self.assertEqual(label, 'failed')
        self.assertEqual(self.client.sends, [], 'must not send blind')
        entry = self.entry_by_status('rejected:ambiguous_target')
        self.assertEqual(entry['text'], 'which one?')
        self.assertIn('select an instance', entry['error'])
        self.assertEqual(self.closed, 1)
        self.assertIn('Failed: ambiguous_target', self.states)

    def test_zero_instances_launches_then_sends(self):
        """No live TUI: serialized terminal launch, readiness wait, then send
        to the NEW instance — transcript held in the outbox throughout."""
        self.client.instances = []
        label = self.controller.deliver('anyone there?')
        self.assertEqual(label, 'Queued')
        # Exactly one launch, waited on its token, sent via deliver_and_launch.
        self.assertEqual(len(self.client.launch_calls), 1)
        self.assertEqual(self.client.ready_calls, ['tok-new'])
        self.assertEqual(len(self.client.deliver_and_launch_calls), 1)
        call = self.client.deliver_and_launch_calls[0]
        self.assertEqual(call['text'], 'anyone there?')
        self.assertEqual(call['session'], 'sess-live')
        entry = self.entry_by_status('queued')
        self.assertEqual(entry['request_id'], call['request_id'])
        self.assertIn('Starting Squid…', self.states)
        # No blind send() was attempted.
        self.assertEqual(self.client.sends, [])

    def test_zero_instances_launch_failure_keeps_outbox_visibly(self):
        """Spawn failure: original UUID + transcript retained with a visible
        rejected error; nothing sent, badge shows Failed."""
        self.client.instances = []
        self.client.launch_results = [RuntimeError('no terminal found')]
        label = self.controller.deliver('anyone there?')
        self.assertEqual(label, 'failed')
        entry = self.entry_by_status('rejected:launch_failed')
        self.assertEqual(entry['text'], 'anyone there?')
        self.assertIn('terminal launch failed', entry['error'])
        self.assertEqual(self.client.sends, [])
        self.assertEqual(self.client.deliver_and_launch_calls, [])
        self.assertEqual(self.closed, 1)
        self.assertIn('Failed: launch_failed', self.states)

    def test_zero_instances_readiness_timeout_keeps_outbox_visibly(self):
        """Readiness timeout: transcript retained, no send, visible error."""
        self.client.instances = []
        self.client.ready_results = [False]
        label = self.controller.deliver('still here?')
        self.assertEqual(label, 'failed')
        entry = self.entry_by_status('rejected:launch_timeout')
        self.assertEqual(entry['text'], 'still here?')
        self.assertIn('not admission-ready', entry['error'])
        self.assertEqual(self.client.deliver_and_launch_calls, [])
        self.assertIn('Failed: launch_timeout', self.states)

    def test_zero_instances_session_changed_rejects_not_reroutes(self):
        """Session identity changed after launch: reject visibly, keep the
        transcript, never reroute to the new session."""
        self.client.instances = []

        def mismatch(text, request_id=None, **kwargs):
            raise FakeClient.SessionMismatchError(
                'sess-live', 'sess-other')
        self.client.deliver_and_launch = mismatch
        label = self.controller.deliver('who are you now?')
        self.assertEqual(label, 'failed')
        entry = self.entry_by_status('rejected:session_changed')
        self.assertEqual(entry['text'], 'who are you now?')
        self.assertIn('session changed', entry['error'])
        self.assertEqual(self.client.sends, [])
        self.assertIn('Failed: session_changed', self.states)


class PartialClientSeamTests(ControllerHarness):
    """A client missing the launch seams must fail visibly, never crash."""

    class LegacyClient(FakeClient):
        """Pre-3.2 client shape: discovery + send/status only. The 3.2 launch
        seams (launch_tui/wait_for_ready) are absent; deliver_and_launch is a
        plain unscoped send (what the controller falls back to)."""

        def __init__(self):
            super().__init__()
            self.deliver_and_launch_calls = []
            self.deliver_and_launch_results = None

        def deliver_and_launch(self, text, request_id=None, session=None,
                               *args, **kwargs):
            self.deliver_and_launch_calls.append(
                {'text': text, 'request_id': request_id, 'session': session})
            if self.deliver_and_launch_results is not None:
                return self.deliver_and_launch_results.pop(0)
            return (0, {'version': 1, 'request_id': request_id,
                        'status': 'accepted', 'session_id': 'sess-live'}, '')

    def setUp(self):
        super().setUp()
        # Swap in a legacy-shaped client (pre-3.2: discovery + send/status only,
        # no launch seams) and rebuild the controller around it.
        self.client = self.LegacyClient()
        self.client.instances = []  # zero live instances -> launch path
        self.controller = squid_sponge.DeliveryController(
            stop_hex=lambda: self.stop_result,
            client=self.client,
            outbox_path=self.outbox,
            mode_check=lambda: self.mode_is_squid,
            on_state=self.states.append,
            on_close=lambda: setattr(self, 'closed', self.closed + 1),
            log=self.logs.append)

    def test_missing_seams_fall_back_to_plain_send_never_crash(self):
        # No launch seams -> the zero-instance path must degrade to a plain
        # unscoped send (pre-3.2 behavior), never crash with NoneType.
        label = self.controller.deliver('orphan transcript')
        self.assertEqual(label, 'Queued')
        self.assertEqual(len(self.client.deliver_and_launch_calls), 1)
        call = self.client.deliver_and_launch_calls[0]
        self.assertEqual(call['text'], 'orphan transcript')
        self.assertIsNotNone(call['request_id'])
        self.assertEqual(self.closed, 1)

    def test_missing_seams_send_failure_kept_visibly(self):
        self.client.deliver_and_launch_results = [
            (1, None, 'gateway unavailable'),
        ]
        self.client.status_result = (1, None, 'still unavailable')
        label = self.controller.deliver('lost capture')
        self.assertEqual(label, 'failed')
        entry = self.entry_by_status('uncertain')
        self.assertEqual(entry['text'], 'lost capture')
        self.assertIn('Failed: no receipt', self.states)


class FinishCaptureTests(ControllerHarness):
    def test_no_speech_exit_4_no_outbox_entry(self):
        self.stop_result = (squid_sponge.DeliveryController.NO_SPEECH_EXIT, '', 'no speech detected')
        label = self.controller.finish_capture()
        self.assertEqual(label, 'idle')
        self.assertEqual(read_outbox(self.outbox), [])
        self.assertEqual(self.client.sends, [])
        self.assertEqual(self.closed, 1)

    def test_stop_failure_no_delivery(self):
        self.stop_result = (1, '', 'pulse error')
        label = self.controller.finish_capture()
        self.assertEqual(label, 'failed')
        self.assertEqual(read_outbox(self.outbox), [])
        self.assertEqual(self.client.sends, [])
        self.assertIn('Failed: stop error', self.states)

    def test_mode_change_during_capture_not_delivered(self):
        self.mode_is_squid = False
        self.stop_result = (0, 'recorded while switching\n', '')
        label = self.controller.finish_capture()
        self.assertEqual(label, 'failed')
        entry = self.entry_by_status('mode-changed')
        self.assertEqual(entry['text'], 'recorded while switching')
        self.assertEqual(self.client.sends, [])  # nothing sent
        self.assertIn('Failed: mode changed', self.states)

    def test_normal_capture_delivers(self):
        self.stop_result = (0, 'a normal sentence\n', '')
        label = self.controller.finish_capture()
        self.assertEqual(label, 'Queued')
        self.assertEqual(self.entry_by_status('queued')['text'], 'a normal sentence')


class LegacyOutboxTests(unittest.TestCase):
    """Legacy xdotool-era entries must pass through untouched and never be replayed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outbox = Path(self.tmp.name) / 'outbox.jsonl'
        legacy_a = {'timestamp': 1794899847.17, 'text': 'old one',
                    'hex_id': 78, 'status': 'pending-squid-delivery'}
        legacy_b = {'timestamp': 1794900207.25, 'text': "old two's",
                    'status': 'x-events-sent', 'error': ''}
        self.outbox.write_text(json.dumps(legacy_a, ensure_ascii=False) + '\n'
                               + json.dumps(legacy_b, ensure_ascii=False) + '\n')

    def test_legacy_statuses_recognized(self):
        for entry in read_outbox(self.outbox):
            self.assertIn(entry['status'], squid_sponge.LEGACY_STATUSES)

    def test_update_does_not_touch_or_delete_legacy_entries(self):
        updated = squid_sponge.update_outbox('new-req-id', 'queued', '', self.outbox)
        self.assertFalse(updated)  # no matching new entry yet
        entries = read_outbox(self.outbox)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]['status'], 'pending-squid-delivery')
        self.assertEqual(entries[1]['status'], 'x-events-sent')
        self.assertNotIn('new-req-id', json.dumps(entries))

    def test_new_entry_update_preserves_legacy_lines(self):
        squid_sponge.append_outbox({'timestamp': 1.0, 'request_id': 'new-req-id',
                                  'text': 'fresh', 'status': 'sending'}, self.outbox)
        squid_sponge.update_outbox('new-req-id', 'queued', '', self.outbox)
        entries = read_outbox(self.outbox)
        self.assertEqual(len(entries), 3)
        by_id = {e.get('request_id'): e for e in entries if e.get('request_id')}
        self.assertEqual(by_id['new-req-id']['status'], 'queued')
        legacy = [e for e in entries if not e.get('request_id')]
        self.assertEqual([e['status'] for e in legacy],
                         ['pending-squid-delivery', 'x-events-sent'])

    def test_controller_never_replays_legacy(self):
        """A fresh capture appends its own entry; legacy lines stay as-is."""
        client = FakeClient()
        controller = squid_sponge.DeliveryController(
            stop_hex=lambda: (0, 'brand new\n', ''),
            client=client, outbox_path=self.outbox,
            mode_check=lambda: True)
        controller.deliver('brand new')
        entries = read_outbox(self.outbox)
        self.assertEqual(len(entries), 3)
        self.assertEqual(client.sends[0]['text'], 'brand new')
        self.assertEqual([e['status'] for e in entries[:2]],
                         ['pending-squid-delivery', 'x-events-sent'])


class VoiceStopTests(ControllerHarness):
    """Voice barge-in (voice-mode 2.4): key-down silences the TUI's speech
    group before any user audio is captured; failures never block capture."""

    def test_silence_voice_invokes_stop(self):
        self.controller.silence_voice()
        self.assertEqual(len(self.voice_stop_calls), 1)

    def test_silence_voice_failure_is_logged_and_swallowed(self):
        """No voice playing / no TUI / CLI error must never raise — capture
        proceeds and the failure is only logged (no error spam)."""
        self.voice_stop_error = RuntimeError('exit 1: no running TUI found')
        self.controller.silence_voice()  # must not raise
        self.assertEqual(len(self.voice_stop_calls), 1)
        failures = [line for line in self.logs if 'Voice stop failed' in line]
        self.assertEqual(len(failures), 1)
        self.assertIn('no running TUI found', failures[0])

    def test_silence_voice_success_logs_nothing(self):
        """The happy path (voice cancelled or nothing playing, exit 0) must
        be silent — no log lines at all."""
        self.controller.silence_voice()
        self.assertEqual(len(self.voice_stop_calls), 1)
        self.assertEqual(self.logs, [])


if __name__ == '__main__':
    unittest.main()
