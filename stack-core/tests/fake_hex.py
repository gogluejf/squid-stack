"""Fake Hex CLI for stack-core tests — scripted, no real `hex` binary.

FakeRunner maps argv tuples to (rc, stdout, stderr) responses and records
every call, so tests can assert exactly what the adapter invoked.
"""
import json


class FakeRunner:
    def __init__(self, responses=None):
        # responses: dict keyed by argv tuple -> (rc, stdout, stderr)
        self.responses = responses or {}
        self.calls = []
        self.default = (0, '', '')

    def __call__(self, args, **kwargs):
        args = tuple(args)
        self.calls.append(args)
        value = self.responses.get(args, self.default)
        # A list value is a script: pop the next (rc, stdout, stderr) per
        # call, so a retried argv can fail first and succeed second.
        if isinstance(value, list):
            value = value.pop(0) if value else self.default
        rc, stdout, stderr = value
        return _Result(rc, stdout, stderr)


class _Result:
    def __init__(self, returncode, stdout, stderr):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def hex_dictation_start():
    return ('hex', 'dictation', 'start')


def hex_restart():
    return ('hex', 'restart')


def hex_dictation_stop_print():
    return ('hex', 'dictation', 'stop', '--print')


def hex_transcribe(path):
    return ('hex', 'transcribe', str(path), '--json')


def json_transcript(text):
    return json.dumps({'text': text})
