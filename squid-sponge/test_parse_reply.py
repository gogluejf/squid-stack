#!/usr/bin/env python3
"""_parse_reply must handle pretty-printed multi-line JSON receipts."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'stack-core'))
import squid_client  # noqa: E402


class ParseReplyTests(unittest.TestCase):
    def test_pretty_printed_multiline_receipt(self):
        stdout = '''{
  "version": 1,
  "request_id": "abc",
  "status": "accepted",
  "queue_counts": {
    "step": 1,
    "turn": 0
  }
}
'''
        reply = squid_client._parse_reply(stdout)
        self.assertEqual(reply['status'], 'accepted')
        self.assertEqual(reply['request_id'], 'abc')
        self.assertEqual(reply['queue_counts']['step'], 1)

    def test_single_line_json(self):
        reply = squid_client._parse_reply('{"version": 1, "status": "pending"}')
        self.assertEqual(reply['status'], 'pending')

    def test_empty_stdout_is_none(self):
        self.assertIsNone(squid_client._parse_reply(''))
        self.assertIsNone(squid_client._parse_reply(None))

    def test_non_json_noise_is_none(self):
        self.assertIsNone(squid_client._parse_reply('unknown flag: --when'))


if __name__ == '__main__':
    unittest.main()
