#!/usr/bin/env python3
"""Tests for stack-core: HexCapture, Delivery, Coordinator.

Headless-safe: fake Hex runner + fake squid-os client, no display, no
microphone, no real binaries.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from stack_core import (Coordinator, Delivery, HexCapture, purge_outbox,  # noqa: E402
                        STATE_DIR, DEFAULT_OUTBOX, DEFAULT_CONSUMED)
from stack_core.hex_capture import NO_SPEECH_EXIT  # noqa: E402
import fake_hex  # noqa: E402


class FakeClient:
    OK = 0
    UNCERTAIN = 1
    REJECTED = 2
    DEFAULT_TIMEOUT = 5.0
    DISCOVER_OK = 'ok'
    DISCOVER_NONE = 'no_tui'
    DISCOVER_AMBIGUOUS = 'ambiguous'
    READY_TIMEOUT = 15.0

    class SessionMismatchError(Exception):
        pass

    def __init__(self, instances=('tui-1',)):
        self.instances = list(instances)
        self.sends = []
        self.status_calls = []
        self.send_result = (0, {'version': 1, 'status': 'accepted',
                                'session_id': 'sess-1'}, '')
        self.status_result = (0, {'version': 1, 'status': 'pending'}, '')

    def find_instances(self, runtime_dir=None):
        return list(self.instances)

    @staticmethod
    def resolve_instance(instances):
        if len(instances) == 1:
            return FakeClient.DISCOVER_OK, instances[0]
        if not instances:
            return FakeClient.DISCOVER_NONE, None
        return FakeClient.DISCOVER_AMBIGUOUS, None

    def current_session(self, instance=None, timeout=None):
        return 'sess-1'

    def send(self, text, request_id=None, when='step', session=None,
             instance=None, source=None):
        self.sends.append({'text': text, 'request_id': request_id, 'when': when,
                           'instance': instance, 'source': source})
        return self.send_result

    def status(self, request_id=None, instance=None, timeout=None):
        self.status_calls.append(request_id)
        return self.status_result


def make_delivery(tmp, **kw):
    return Delivery(client=FakeClient(**kw.pop('client_kw', {})),
                    outbox_path=Path(tmp) / 'outbox.jsonl',
                    consumed_dir=Path(tmp) / 'consumed',
                    log=lambda _m: None)


class TestHexCapture(unittest.TestCase):
    def test_start_stop_live_mic(self):
        runner = fake_hex.FakeRunner({
            fake_hex.hex_dictation_start(): (0, '', ''),
            fake_hex.hex_dictation_stop_print(): (0, 'hello world', ''),
        })
        hexc = HexCapture(runner=runner)
        hexc.start()
        rc, stdout, _ = hexc.stop()
        self.assertEqual((rc, stdout), (0, 'hello world'))
        self.assertEqual(runner.calls, [fake_hex.hex_dictation_start(),
                                         fake_hex.hex_dictation_stop_print()])

    def test_start_failure_raises(self):
        runner = fake_hex.FakeRunner({fake_hex.hex_dictation_start():
                                      (1, '', 'boom')})
        with self.assertRaises(RuntimeError):
            HexCapture(runner=runner).start()
        self.assertEqual(runner.calls, [fake_hex.hex_dictation_start()])

    def test_not_listening_restarts_hex_and_retries(self):
        # Boot race: hex.service started before X11, listener stuck
        # 'waiting'. First start fails 'not listening'; restart revives
        # it and the retry must succeed.
        runner = fake_hex.FakeRunner({
            fake_hex.hex_dictation_start(): [
                (1, '', 'hex: Hex is not listening; enable it in Settings'),
                (0, '', ''),
            ],
            fake_hex.hex_restart(): (0, '', ''),
        })
        self.assertEqual(HexCapture(runner=runner).start(), '')
        self.assertEqual(runner.calls, [fake_hex.hex_dictation_start(),
                                        fake_hex.hex_restart(),
                                        fake_hex.hex_dictation_start()])

    def test_not_listening_retry_failure_still_raises(self):
        runner = fake_hex.FakeRunner({
            fake_hex.hex_dictation_start(): [
                (1, '', 'hex: Hex is not listening'),
                (1, '', 'hex: Hex is not listening'),
            ],
            fake_hex.hex_restart(): (0, '', ''),
        })
        with self.assertRaisesRegex(RuntimeError, 'after restart'):
            HexCapture(runner=runner).start()

    def test_no_speech_exit_4_is_normal(self):
        runner = fake_hex.FakeRunner({fake_hex.hex_dictation_stop_print():
                                      (NO_SPEECH_EXIT, '', 'no speech')})
        rc, _, _ = HexCapture(runner=runner).stop()
        self.assertEqual(rc, NO_SPEECH_EXIT)

    def test_transcribe_file_json_and_raw_fallback(self):
        runner = fake_hex.FakeRunner()
        hexc = HexCapture(runner=runner)
        runner.responses[fake_hex.hex_transcribe('/tmp/a.wav')] = \
            (0, fake_hex.json_transcript('bonjour'), '')
        self.assertEqual(hexc.parse_transcript(0, fake_hex.json_transcript('x')), 'x')
        rc, out, _ = hexc.transcribe_file('/tmp/a.wav')
        self.assertEqual((rc, HexCapture.parse_transcript(rc, out)), (0, 'bonjour'))
        self.assertEqual(HexCapture.parse_transcript(0, 'plain text'), 'plain text')
        self.assertEqual(HexCapture.parse_transcript(1, 'err'), '')

    def test_default_runner_accepts_explicit_timeout(self):
        # Regression: _default_runner used to hardcode timeout=120 AND accept
        # **kwargs, so every HexCapture call passing timeout= crashed with
        # "multiple values for keyword argument 'timeout'".
        import subprocess
        from stack_core.hex_capture import _default_runner
        try:
            _default_runner(['false'], timeout=5)
        except TypeError as e:
            self.fail(f'default runner rejected explicit timeout: {e}')
        except subprocess.CalledProcessError:
            pass

    def test_cancel_never_raises(self):
        def boom(*a, **k):
            raise OSError('hex gone')
        HexCapture(runner=boom).cancel()  # must not raise


class TestDelivery(unittest.TestCase):
    def test_deliver_persists_before_send_and_queues(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = make_delivery(tmp)
            self.assertEqual(d.deliver('hello'), 'Done')
            entries = [json.loads(ln) for ln in
                       Path(tmp, 'outbox.jsonl').read_text().splitlines()]
            self.assertEqual(entries[-1]['status'], 'done')
            self.assertEqual(d.client.sends[0]['text'], 'hello')

    def test_attach_consumes_first_and_refs_consumed_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp, 'upload-1.png')
            src.write_bytes(b'x')
            d = make_delivery(tmp)
            out = d.attach('hello', [src])
            self.assertFalse(src.exists())
            self.assertEqual(out, 'hello ; Attachments: @file:'
                             + str(Path(tmp, 'consumed', 'upload-1.png')))
            self.assertTrue(Path(tmp, 'consumed', 'upload-1.png').exists())

    def test_attach_none_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = make_delivery(tmp)
            self.assertEqual(d.attach('hello', None), 'hello')
            self.assertEqual(d.attach('hello', []), 'hello')

    def test_ambiguous_target_rejected_without_send(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = make_delivery(tmp, client_kw={'instances': ('a', 'b')})
            self.assertEqual(d.deliver('hi'), 'failed')
            self.assertEqual(d.client.sends, [])

    def test_uncertain_retries_same_id_then_queries_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = make_delivery(tmp)
            d.client.send_result = (FakeClient.UNCERTAIN, None, 'timeout')
            d.client.status_result = (0, {'version': 1, 'status': 'pending'}, '')
            label = d.deliver('retry me')
            self.assertEqual(label, 'Done')
            self.assertEqual(len(d.client.sends), Delivery.MAX_ATTEMPTS)
            self.assertEqual(len({s['request_id'] for s in d.client.sends}), 1)


class TestDeliveryInstancePin(unittest.TestCase):
    def test_pinned_instance_skips_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = make_delivery(tmp, client_kw={'instances': ('a', 'b')})
            # Two live instances would be ambiguous; a pin bypasses that.
            self.assertEqual(d.deliver('pinned', instance='b'), 'Done')
            self.assertEqual(d.client.sends[0]['text'], 'pinned')

    def test_unpinned_two_instances_still_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = make_delivery(tmp, client_kw={'instances': ('a', 'b')})
            self.assertEqual(d.deliver('unpinned'), 'failed')
            self.assertEqual(d.client.sends, [])


class TestPurgeOutbox(unittest.TestCase):
    def _write(self, tmp, entries):
        p = Path(tmp, 'outbox.jsonl')
        p.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n'
                             for e in entries))
        return p

    def test_purges_terminal_keeps_inflight_and_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._write(tmp, [
                {'request_id': 'a', 'status': 'done', 'text': 'x', 'timestamp': 1.0},
                {'request_id': 'b', 'status': 'rejected:queue_full', 'text': 'y', 'timestamp': 2.0},
                {'request_id': 'c', 'status': 'sending', 'text': 'z', 'timestamp': 3.0},
                {'request_id': 'd', 'status': 'uncertain', 'text': 'w', 'timestamp': 4.0},
                {'status': 'pending-squid-delivery', 'text': 'legacy'},
            ])
            self.assertEqual(purge_outbox(path=p), {'purged': 2, 'kept': 3})
            remaining = [json.loads(l) for l in p.read_text().splitlines()]
            self.assertEqual([e.get('request_id') for e in remaining],
                             ['c', 'd', None])
            self.assertEqual(list(Path(tmp).glob('*.bak')), [],
                             'purge must not keep a backup copy')

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._write(tmp, [
                {'request_id': 'a', 'status': 'done', 'text': 'x', 'timestamp': 1.0},
            ])
            self.assertEqual(purge_outbox(path=p, dry_run=True),
                             {'purged': 1, 'kept': 0})
            self.assertEqual(len(p.read_text().splitlines()), 1)
            self.assertEqual(list(Path(tmp).glob('*.bak')), [])

    def test_older_than_filters_by_age(self):
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            p = self._write(tmp, [
                {'request_id': 'old', 'status': 'done', 'text': 'x',
                 'timestamp': _time.time() - 7200},
                {'request_id': 'new', 'status': 'done', 'text': 'y',
                 'timestamp': _time.time()},
            ])
            self.assertEqual(purge_outbox(path=p, older_than=3600),
                             {'purged': 1, 'kept': 1})
            self.assertEqual(
                json.loads(p.read_text())['request_id'], 'new')

    def test_missing_file_is_empty_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(purge_outbox(path=Path(tmp, 'nope.jsonl')),
                             {'purged': 0, 'kept': 0})


class TestStatePaths(unittest.TestCase):
    """All skins share one state root: ~/.local/state/squid-gateway/."""

    def test_defaults_live_under_squid_gateway(self):
        self.assertEqual(STATE_DIR, Path.home() / '.local/state/squid-gateway')
        self.assertEqual(DEFAULT_OUTBOX, STATE_DIR / 'outbox.jsonl')
        self.assertEqual(DEFAULT_CONSUMED, STATE_DIR / 'consumed')

    def test_delivery_defaults_to_shared_state(self):
        d = Delivery()
        self.assertEqual(d.outbox_path, DEFAULT_OUTBOX)
        self.assertEqual(d.consumed_dir, DEFAULT_CONSUMED)


class TestCoordinator(unittest.TestCase):
    def _core(self, tmp, runner, mode_check=None):
        return Coordinator(
            hex_capture=HexCapture(runner=runner),
            delivery=make_delivery(tmp),
            mode_check=mode_check or (lambda: True),
            log=lambda _m: None)

    def test_start_stop_delivers(self):
        runner = fake_hex.FakeRunner({
            fake_hex.hex_dictation_start(): (0, '', ''),
            fake_hex.hex_dictation_stop_print(): (0, 'dictated', ''),
        })
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, runner)
            core.start()
            self.assertTrue(core.recording)
            result = core.stop()
            self.assertTrue(result.ok)
            self.assertEqual(result.transcript, 'dictated')
            self.assertEqual(core.delivery.client.sends[0]['text'], 'dictated')

    def test_double_start_raises_and_stop_when_idle_raises(self):
        runner = fake_hex.FakeRunner({fake_hex.hex_dictation_start(): (0, '', '')})
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, runner)
            core.start()
            with self.assertRaises(Exception):
                core.start()
            core.stop()
            with self.assertRaises(Exception):
                core.stop()

    def test_no_speech_stop_is_idle_and_delivers_nothing(self):
        runner = fake_hex.FakeRunner({
            fake_hex.hex_dictation_start(): (0, '', ''),
            fake_hex.hex_dictation_stop_print(): (NO_SPEECH_EXIT, '', ''),
        })
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, runner)
            core.start()
            result = core.stop()
            self.assertEqual((result.ok, result.label), (True, 'idle'))
            self.assertEqual(core.delivery.client.sends, [])

    def test_transcribe_bytes_end_to_end_with_attachments(self):
        class CapturingRunner(fake_hex.FakeRunner):
            def __call__(self, args, **kwargs):
                if tuple(args)[:2] == ('hex', 'transcribe'):
                    assert Path(args[2]).exists(), 'wav temp file must exist'
                    return _ok(fake_hex.json_transcript('from stream'))
                return super().__call__(args, **kwargs)

        def _ok(out):
            class R:
                returncode = 0
                stdout = out
                stderr = ''
            return R()

        with tempfile.TemporaryDirectory() as tmp:
            upload = Path(tmp, 'upload-9.txt')
            upload.write_text('data')
            core = self._core(tmp, CapturingRunner())
            result = core.transcribe_bytes(b'\x00\x01' * 100,
                                           attachments=[upload])
            self.assertTrue(result.ok)
            sent = core.delivery.client.sends[0]['text']
            self.assertIn('from stream', sent)
            self.assertIn('@file:', sent)
            self.assertFalse(upload.exists())  # consumed

    def test_deliver_text_skips_hex_and_uses_panel_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            result = core.deliver_text('typed hello')
            self.assertTrue(result.ok)
            self.assertEqual(result.transcript, 'typed hello')
            self.assertEqual(core.delivery.client.sends[0]['text'],
                             'typed hello')
            self.assertEqual(core.delivery.client.sends[0]['source'],
                             'panel')

    def test_deliver_text_when_turn_passes_through(self):
        # Question answers queue after the current turn (when='turn');
        # typed text defaults to 'step'. The boundary must reach the CLI.
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            result = core.deliver_text('answer', when='turn')
            self.assertTrue(result.ok)
            self.assertEqual(core.delivery.client.sends[0]['when'], 'turn')
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            core.deliver_text('typed')
            self.assertEqual(core.delivery.client.sends[0]['when'], 'step')
        with tempfile.TemporaryDirectory() as tmp:
            upload = Path(tmp, 'upload-7.png')
            upload.write_bytes(b'x')
            core = self._core(tmp, fake_hex.FakeRunner())
            result = core.deliver_text('look at this', attachments=[upload])
            self.assertTrue(result.ok)
            sent = core.delivery.client.sends[0]['text']
            self.assertIn('look at this ; Attachments: @file:', sent)
            self.assertIn('consumed', sent)
            self.assertFalse(upload.exists())  # consumed

    def test_deliver_text_multiline_preserved(self):
        # Panel composer: Enter = line feed, so a multiline message must
        # reach the queue verbatim (no truncation at the first newline).
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            result = core.deliver_text('line one\nline two')
            self.assertTrue(result.ok)
            self.assertEqual(core.delivery.client.sends[0]['text'],
                             'line one\nline two')

    def test_deliver_text_multiline_with_attachment_refs_on_last_line(self):
        # Attachment refs are appended to the LAST line only; the body keeps
        # its newlines.
        with tempfile.TemporaryDirectory() as tmp:
            upload = Path(tmp, 'upload-9.png')
            upload.write_bytes(b'x')
            core = self._core(tmp, fake_hex.FakeRunner())
            result = core.deliver_text('first\nsecond', attachments=[upload])
            self.assertTrue(result.ok)
            sent = core.delivery.client.sends[0]['text']
            self.assertTrue(sent.startswith('first\nsecond ; Attachments: @file:'))
            self.assertIn('consumed', sent)

    def test_deliver_text_with_region_appended_as_json_on_last_line(self):
        # Strokes-only region: {path, strokes} appended as compact JSON
        # on the LAST line, after any attachment suffix; body newlines
        # kept. No outlines/dims/specId.
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            region = {
                'path': '/home/goglue/src/samples/assets/cat.png',
                'strokes': [{'id': 0, 'width': 0.045,
                             'points': [{'x': 0.1, 'y': 0.1},
                                        {'x': 0.5, 'y': 0.5}]}],
            }
            result = core.deliver_text('edit this\nsecond line',
                                       region=region)
            self.assertTrue(result.ok)
            sent = core.delivery.client.sends[0]['text']
            self.assertTrue(sent.startswith('edit this\nsecond line ; Region: {'))
            payload = json.loads(sent.split(' ; Region: ', 1)[1])
            self.assertEqual(payload, region)

    def test_deliver_text_multiple_strokes_kept(self):
        # Two disjoint draws on the same image: every stroke rides along.
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            region = {
                'path': '/home/goglue/src/samples/assets/cat.png',
                'strokes': [
                    {'id': 0, 'width': 0.09, 'points': [{'x': 0.1, 'y': 0.1}, {'x': 0.4, 'y': 0.4}]},
                    {'id': 1, 'width': 0.09, 'points': [{'x': 0.6, 'y': 0.6}, {'x': 0.9, 'y': 0.9}]},
                ],
            }
            result = core.deliver_text('two regions', region=region)
            self.assertTrue(result.ok)
            sent = core.delivery.client.sends[0]['text']
            payload = json.loads(sent.split(' ; Region: ', 1)[1])
            self.assertEqual(len(payload['strokes']), 2)
            self.assertEqual(payload['strokes'][1]['id'], 1)

    def test_deliver_text_invalid_region_dropped_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            result = core.deliver_text('hello', region={'path': 'x.png'})
            self.assertTrue(result.ok)
            self.assertEqual(core.delivery.client.sends[0]['text'], 'hello')

    def test_deliver_text_empty_is_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, fake_hex.FakeRunner())
            result = core.deliver_text('   ')
            self.assertEqual((result.ok, result.label), (True, 'idle'))
            self.assertEqual(core.delivery.client.sends, [])

    def test_voice_stop_still_uses_voice_source(self):
        runner = fake_hex.FakeRunner({
            fake_hex.hex_dictation_start(): (0, '', ''),
            fake_hex.hex_dictation_stop_print(): (0, 'dictated', ''),
        })
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, runner)
            core.start()
            core.stop()
            self.assertEqual(core.delivery.client.sends[0]['source'],
                             'voice')

    def test_mode_changed_persists_and_does_not_deliver(self):
        runner = fake_hex.FakeRunner({
            fake_hex.hex_dictation_start(): (0, '', ''),
            fake_hex.hex_dictation_stop_print(): (0, 'lost', ''),
        })
        with tempfile.TemporaryDirectory() as tmp:
            core = self._core(tmp, runner, mode_check=lambda: False)
            core.start()
            result = core.stop()
            self.assertFalse(result.ok)
            self.assertEqual(core.delivery.client.sends, [])
            entry = json.loads(Path(tmp, 'outbox.jsonl').read_text().strip())
            self.assertEqual(entry['status'], 'mode-changed')


if __name__ == '__main__':
    unittest.main()
