#!/usr/bin/env python3
"""Ctrl+Shift+Space in SQUID mode: Hex CLI capture, no paste, targeted X11 delivery.
Hex's own shortcut is untouched. Failed deliveries are saved, never replayed.
"""
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gtk, Gdk, GdkPixbuf, GLib
from Xlib import display, XK

HOME = Path.home()
MODE = HOME / '.config/hex-enter/mode'
OUTBOX = HOME / '.local/state/hex-enter/squid-outbox.jsonl'
ICON = Path(__file__).resolve().parent / 'icons/hex-enter-squid.png'


def squid_mode():
    try:
        return MODE.read_text().strip() == 'squid'
    except OSError:
        return False


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=120, **kwargs)


def deliver(text):
    """Send X events directly to one visible Squid terminal, without activation.
    Command success means X events sent, not application acknowledgement.
    Refuse ambiguous targets rather than guessing a window.
    """
    result = run(['xdotool', 'search', '--onlyvisible', '--name', 'squid-os'])
    candidates = []
    for wid in result.stdout.split():
        cls = run(['xprop', '-id', wid, 'WM_CLASS']).stdout.lower()
        if 'gnome-terminal' in cls:
            candidates.append(wid)
    if len(candidates) != 1:
        raise RuntimeError(f'Expected one visible Squid terminal; found {len(candidates)}')
    wid = candidates[0]
    result = run(['xdotool', 'type', '--window', wid, '--delay', '1', '--file', '-'], input=text)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    result = run(['xdotool', 'key', '--window', wid, 'Return'])
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return wid


class Sponge:
    def __init__(self):
        self.x = display.Display()
        self.codes = {n: self.x.keysym_to_keycode(XK.string_to_keysym(n))
                      for n in ('Control_L', 'Control_R', 'Shift_L', 'Shift_R', 'space')}
        self.state = 'idle'
        self.held = False
        self.win = Gtk.Window(title='Hex Sponge')
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.set_keep_above(True)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)
        self.win.set_accept_focus(False)
        self.win.set_focus_on_map(False)
        self.win.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_border_width(12)
        box.add(Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_size(str(ICON), 96, 96)))
        self.label = Gtk.Label(label='Listening')
        box.add(self.label)
        self.win.add(box)
        self.win.connect('delete-event', lambda *_: True)
        GLib.timeout_add(20, self.poll)
        print('Ready: SQUID mode / Ctrl+Shift+Space / Hex stop --print / no focus changes', flush=True)

    def command(self, action, callback):
        def worker():
            try:
                cmd = ['hex', 'dictation', action]
                if action == 'stop':
                    cmd.append('--print')
                r = run(cmd)
                ok = r.returncode == 0
                detail = r.stdout if ok and action == 'stop' else r.stderr.strip()
            except (OSError, subprocess.TimeoutExpired) as exc:
                ok, detail = False, str(exc)
            GLib.idle_add(callback, ok, detail)
        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        bits = self.x.query_keymap()
        def down(n):
            c = self.codes[n]
            return bool(c and bits[c // 8] & (1 << (c % 8)))
        held = (down('Control_L') or down('Control_R')) and (down('Shift_L') or down('Shift_R')) and down('space')
        if held and not self.held and self.state == 'idle' and squid_mode():
            self.begin()
        if self.state == 'recording' and not held:
            self.state = 'finishing'
            self.label.set_text('Transcribing…')
            self.command('stop', self.stopped)
        self.held = held
        return True

    def begin(self):
        self.state = 'starting'
        self.label.set_text('Listening')
        self.win.show_all()
        d = Gdk.Display.get_default()
        monitor = d.get_primary_monitor() or d.get_monitor(0)
        g = monitor.get_geometry()
        width, height = self.win.get_size()
        self.win.move(g.x + (g.width-width)//2, g.y + (g.height-height)//2)
        self.command('start', self.started)

    def started(self, ok, detail):
        if ok:
            self.state = 'recording'
            print('Recording started', flush=True)
        else:
            print('Hex start failed: ' + detail, flush=True)
            self.close()
        return False

    def stopped(self, ok, detail):
        text = detail.rstrip('\n')
        if not ok or not text:
            print('No transcript / stop failed: ' + detail, flush=True)
            self.close()
            return False
        self.state = 'delivering'
        self.label.set_text('Sending…')
        def worker():
            status, error = 'x-events-sent', ''
            try:
                wid = deliver(text)
                print('Targeted text + Enter sent to window ' + wid, flush=True)
            except Exception as exc:
                status, error = 'pending-squid-delivery', str(exc)
                print('Delivery failed: ' + error, flush=True)
            OUTBOX.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(OUTBOX, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, 'a') as f:
                f.write(json.dumps({'timestamp': time.time(), 'text': text,
                                    'status': status, 'error': error}, ensure_ascii=False) + '\n')
            GLib.idle_add(self.close)
        threading.Thread(target=worker, daemon=True).start()
        return False

    def close(self):
        self.win.hide()
        self.state = 'idle'
        return False


if __name__ == '__main__':
    app = Sponge()
    Gtk.main()
