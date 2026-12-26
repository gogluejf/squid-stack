"""Squid-OS delivery + outbox — the one implementation of the pipeline.

Moved verbatim from squid-sponge's DeliveryController: persist-before-send,
acknowledged queue delivery, same-id retries on uncertain, permanent
rejections never retried, legacy entries never replayed. The outbox is
append-only JSONL (0600); entries are updated in place, never deleted.

`deliver()` also accepts `attachments`: already-resolved upload paths for
THIS capture. They are moved to `consumed/` FIRST (so the @file: ref points
where squid-os will actually find them), then appended to the transcript as
` ; Attachments: @file:...`. Missing uploads attach nothing — no sweep.
"""
import json
import os
import re
import time
import uuid as uuidlib
from pathlib import Path

from . import client

# Outbox statuses that belong to the old xdotool prototype. They lack stable
# request IDs and receipts; they require manual review and are NEVER replayed.
LEGACY_STATUSES = {'x-events-sent', 'pending-squid-delivery'}
# Statuses safe to retry with the SAME id (server-side dedup keeps them unique).
RETRYABLE_STATUSES = {'sending', 'uncertain'}
# Terminal statuses: delivery is finished (acked, or permanently rejected).
# Only these may be purged — in-flight / unconfirmed entries stay for review.
TERMINAL_STATUSES = {'done'}


def _is_terminal(status):
    return status in TERMINAL_STATUSES or str(status).startswith('rejected:')

# State lives under voice-core's own namespace: both skins share it, and a
# headless server has no sponge. (Legacy ~/.local/state/squid-sponge/outbox.jsonl
# entries are still readable by update_outbox when an explicit path is given.)
DEFAULT_OUTBOX = Path.home() / '.local/state/voice-core/outbox.jsonl'
DEFAULT_CONSUMED = Path.home() / '.local/state/voice-core/consumed'


def append_outbox(entry, path=None):
    """Append one JSONL entry atomically enough for our purposes (0600 file)."""
    path = Path(path) if path else DEFAULT_OUTBOX
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, 'a') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')


def update_outbox(request_id, status, error='', path=None):
    """Rewrite the outbox, updating the entry with this request id in place.

    Entries are never deleted; legacy entries pass through byte-for-byte.
    """
    path = Path(path) if path else DEFAULT_OUTBOX
    lines = []
    if path.exists():
        lines = [ln for ln in path.read_text().splitlines() if ln.strip()]
    updated = False
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            out.append(line)
            continue
        if isinstance(entry, dict) and entry.get('request_id') == request_id \
                and not updated:
            entry['status'] = status
            entry['error'] = error
            entry['updated_at'] = time.time()
            updated = True
        out.append(json.dumps(entry, ensure_ascii=False))
    lines = out
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        for line in lines:
            f.write(line + '\n')
    return updated


def purge_outbox(path=None, dry_run=False, older_than=None):
    """Drop terminal entries (done / rejected:*) from the outbox.

    In-flight and unconfirmed entries (sending / uncertain) and legacy
    entries without a request_id are never purged. `older_than` (seconds)
    additionally requires the entry to be that old. Before rewriting,
    the current file is rotated to `outbox.jsonl.<ts>.bak` (0600) so a
    purge is reversible. Returns {'purged': N, 'kept': M} (dry_run:
    counts only, nothing written).
    """
    path = Path(path) if path else DEFAULT_OUTBOX
    if not path.exists():
        return {'purged': 0, 'kept': 0}
    lines = [ln for ln in path.read_text().splitlines() if ln.strip()]
    now = time.time()
    keep, purged = [], 0
    for line in lines:
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            keep.append(line)  # unparseable: never touch
            continue
        status = entry.get('status') if isinstance(entry, dict) else None
        age_ok = older_than is None or \
            (isinstance(entry.get('timestamp'), (int, float))
             and now - entry['timestamp'] >= older_than)
        if _is_terminal(status) and age_ok:
            purged += 1
        else:
            keep.append(line)
    if not dry_run and purged:
        backup = path.with_name(f'{path.name}.{int(now)}.bak')
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(path.read_text())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            for line in keep:
                f.write(line + '\n')
    return {'purged': purged, 'kept': len(keep)}


class Delivery:
    """Deliver one finished transcript. Returns the final badge label.

    Testable without GTK or a live TUI: `client` is any object exposing
    find_instances/resolve_instance/current_session/send/status and the
    launch seams (launch_tui, wait_for_ready, deliver_and_launch).
    """

    MAX_ATTEMPTS = 3
    LAUNCH_BADGE = 'Starting Squid…'

    def __init__(self, client=None, outbox_path=None, consumed_dir=None,
                 on_state=None, on_close=None, log=None):
        self.client = client or client_module()
        self.outbox_path = Path(outbox_path) if outbox_path else DEFAULT_OUTBOX
        self.consumed_dir = Path(consumed_dir) if consumed_dir else DEFAULT_CONSUMED
        self.on_state = on_state or (lambda _label: None)
        self.on_close = on_close or (lambda: None)
        self.log = log or (lambda msg: print(msg, flush=True))
        self.last_session = None

    def _entry(self, request_id, text, status, error=''):
        return {'timestamp': time.time(), 'request_id': request_id,
                'text': text, 'status': status, 'error': error}

    def _persist(self, request_id, text, status, error=''):
        append_outbox(self._entry(request_id, text, status, error),
                      self.outbox_path)

    def _update(self, request_id, status, error=''):
        update_outbox(request_id, status, error, self.outbox_path)

    # -- attachments -------------------------------------------------------
    def attach(self, text, uploads):
        """Consume upload paths for this capture and append @file: refs.

        Moves each file to consumed/ FIRST, then references the consumed
        path — the ref must point where the file actually lives when
        squid-os resolves it. None/empty uploads leave the text untouched.
        """
        if not uploads:
            return text
        self.consumed_dir.mkdir(parents=True, exist_ok=True)
        consumed_paths = []
        for u in uploads:
            u = Path(u)
            try:
                dest = self.consumed_dir / u.name
                u.rename(dest)
                consumed_paths.append(dest)
            except OSError:
                self.log(f'Could not move upload to consumed: {u}; '
                         f'referencing in place')
                consumed_paths.append(u)  # fall back to in-place path
        refs = ' '.join(f'@file:{p}' for p in consumed_paths)
        self.log(f'Attached {len(consumed_paths)} upload(s) to transcript')
        # The refs stay on the LAST line of the message (one line only for
        # the attachment suffix): interior newlines in typed text are kept,
        # and `squid-os input send` now reads all of stdin, so the refs
        # survive even for multiline messages.
        return f'{text.rstrip()} ; Attachments: {refs}'

    def _attach_region(self, text, region):
        """Append a panel-drawn region as compact JSON on the LAST line.

        The region is `{'specId', 'path', 'width', 'height', 'strokes',
        'outlines'}`: one entry per frame, `outlines` holds ONE polygon
        per stroke (real-image pixels, pro-rata from the panel's
        normalized strokes) — disjoint second draws keep their own
        polygons. `outline` (singular, union) is still accepted for
        older panels. Only valid shapes are attached: non-empty path,
        positive dims, and >= 1 outline of >= 3 points. Invalid regions
        are dropped (logged), never block delivery. `squid-os input
        send` reads all of stdin, so a multiline body survives."""
        try:
            if not isinstance(region, dict):
                return text
            path = region.get('path')
            width = region.get('width')
            height = region.get('height')
            outlines = region.get('outlines')
            if outlines is None and isinstance(region.get('outline'), dict):
                outlines = [region['outline']]
            def valid_outline(o):
                pts = o.get('points') if isinstance(o, dict) else None
                return isinstance(pts, list) and len(pts) >= 3
            if (not isinstance(path, str) or not path.strip()
                    or not isinstance(width, (int, float)) or width <= 0
                    or not isinstance(height, (int, float)) or height <= 0
                    or not isinstance(outlines, list)
                    or not any(valid_outline(o) for o in outlines)):
                self.log('Region dropped: missing path/dims or outline < 3 points')
                return text
            payload = {
                'specId': region.get('specId'),
                'path': path,
                'width': width,
                'height': height,
                'strokes': region.get('strokes'),
                'outlines': outlines,
            }
            self.log(f'Region attached: {path} {width}x{height} '
                     f'({len(outlines)} outline(s))')
            return f'{text.rstrip()} ; Region: {json.dumps(payload, separators=(",", ":"))}'
        except Exception as exc:  # noqa: BLE001 - region must never block delivery
            self.log(f'Region dropped: {exc}')
            return text

    # -- delivery pipeline ---------------------------------------------------
    def deliver(self, text, runtime_dir=None, attachments=None, launch=None,
                wait_ready=None, instance=None, source=None, region=None):
        """Deliver one finished transcript. Returns the final badge label.

        `instance` (a TUI instance id) pins the target explicitly — the CLI
        gets --instance and discovery is skipped. None = auto-discover:
        single live instance wins, zero launches, 2+ is ambiguous.
        `source` is the provenance label passed to `input send --source`
        (default: the client's voice default). `region` (panel-drawn
        geometry on the displayed image) is serialized as compact JSON on
        the LAST line, after the attachment suffix, so multiline text
        survives and the region rides along for a later edit/crop pass."""
        text = text.rstrip('\n')
        if not text.strip():
            self.on_close()
            return 'idle'
        text = self.attach(text, attachments)
        if region:
            text = self._attach_region(text, region)
        request_id = str(uuidlib.uuid4())
        # Persist BEFORE any send so a crash can never lose the capture.
        self._persist(request_id, text, 'sending')

        # Resolve the target instance explicitly — never guess between live
        # TUIs. A pinned `instance` skips discovery entirely. Single ->
        # auto-target; multiple -> visible ambiguous rejection, no send;
        # zero -> launch a terminal TUI, wait, send.
        if instance:
            outcome = self.client.DISCOVER_OK
        else:
            instances = self.client.find_instances(runtime_dir)
            outcome, instance = self.client.resolve_instance(instances)
        if outcome == self.client.DISCOVER_AMBIGUOUS:
            reason = 'ambiguous_target'
            error = ('multiple live TUI instances; select an instance '
                     'explicitly to deliver this transcript')
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        if outcome != self.client.DISCOVER_OK:
            return self._launch_and_deliver(request_id, text, runtime_dir,
                                            launch, wait_ready, source=source)

        self.on_state('Sending…')

        session = self.client.current_session(instance=instance,
                                              timeout=self.client.DEFAULT_TIMEOUT)
        if session:
            self.last_session = session

        reply = None
        code = self.client.UNCERTAIN
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            code, reply, error = self.client.send(
                text, request_id=request_id, when='step',
                session=self.last_session, instance=instance, source=source)
            if code == self.client.OK:
                break
            if code == self.client.REJECTED:
                break
            if attempt < self.MAX_ATTEMPTS:
                self.log(f'Send uncertain (attempt {attempt}): {error}; '
                         f'retrying with same id {request_id}')
        if code != self.client.OK and code != self.client.REJECTED:
            # Uncertain only: the gateway may have admitted, so query the
            # receipt before giving up. A permanent rejection is final.
            code, reply, error = self.client.status(request_id=request_id,
                                                    instance=instance)
        return self._finalize(request_id, text, code, reply)

    def _launch_and_deliver(self, request_id, text, runtime_dir=None,
                            launch=None, wait_ready=None, source=None):
        """Zero live instances: serialized terminal launch, bounded readiness
        polling, session revalidation, then send to the new instance."""
        c = self.client
        # Bind the client methods explicitly. A bare attribute reference
        # (c.wait_for_ready) would be None when a test fake only defines
        # some of the seams, and `None or x` does NOT fall through to x.
        _launch = c.launch_tui if hasattr(c, 'launch_tui') else None
        _wait = c.wait_for_ready if hasattr(c, 'wait_for_ready') else None
        launch = launch or (_launch and (lambda rd: _launch(runtime_dir=rd)))
        wait_ready = wait_ready or (_wait and (lambda tok: _wait(tok)))
        self.on_state(self.LAUNCH_BADGE)
        try:
            token, pid = launch(runtime_dir)
        except Exception as exc:
            reason = 'launch_failed'
            error = f'terminal launch failed: {exc}'
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        self.log(f'{request_id}: launched TUI instance {token} (pid {pid}); '
                 f'waiting for admission readiness')
        if wait_ready is None:
            reason = 'launch_failed'
            error = 'no readiness probe available (client.wait_for_ready missing)'
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        ready = wait_ready(token)
        if not ready:
            reason = 'launch_timeout'
            error = (f'instance {token} not admission-ready within '
                     f'{c.READY_TIMEOUT}s')
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {error}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        session = c.current_session(instance=token,
                                    timeout=c.DEFAULT_TIMEOUT)
        if session:
            self.last_session = session
        self.on_state('Sending…')
        try:
            code, reply, error = c.deliver_and_launch(
                text, request_id=request_id, session=session, source=source)
        except c.SessionMismatchError as exc:
            reason = 'session_changed'
            error = f'session changed after launch: {exc}; transcript kept for review'
            self._update(request_id, f'rejected:{reason}', error)
            self.log(f'{request_id}: {exc}; transcript kept for review')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        if code != c.OK and code != c.REJECTED:
            code, reply, error = c.status(request_id=request_id,
                                          instance=token)
        return self._finalize(request_id, text, code, reply)

    def _finalize(self, request_id, text, code, reply):
        # Any OK code is an ack from squid-os. Voice-core does not care how
        # squid-os stored / queued / injected it — received is received.
        # The raw receipt status stays in the log only.
        if code == self.client.OK:
            reply = reply if isinstance(reply, dict) else {}
            self._update(request_id, 'done')
            self.log(f'{request_id}: {reply.get("status", "?")} (session '
                     f'{reply.get("session_id", "?")})')
            self.on_state('Done')
            self.on_close()
            return 'Done'
        if code == self.client.REJECTED:
            reason = reply.get('code') or (reply.get('message') or '').strip() \
                or 'rejected'
            reason = re.sub(r'\s+', ' ', reason)[:80]
            self._update(request_id, f'rejected:{reason}', '')
            self.log(f'{request_id}: permanent rejection: {reason}')
            self.on_state('Failed: ' + reason)
            self.on_close()
            return 'failed'
        # Uncertain after retries AND receipt query: keep visible, no replay.
        self._update(request_id, 'uncertain', 'no confirmed receipt')
        self.log(f'{request_id}: no confirmed receipt; kept in outbox for review')
        self.on_state('Failed: no receipt')
        self.on_close()
        return 'failed'


def client_module():
    """The real squid-os client module (alias kept for readable call sites)."""
    return client
