#!/usr/bin/env python3
"""Ctrl+Shift+Space in SQUID mode: Hex CLI capture, no paste, targeted X11 delivery.
Hex's own shortcut is untouched. Failed deliveries are saved, never replayed.
"""
import json
import math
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
        self.meter = None
        self.audio_target = 0.0
        self.audio_level = 0.0
        self.ripples = []
        self.last_ripple = 0.0
        self.win = Gtk.Window(title='Hex Sponge')
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.set_keep_above(True)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)
        self.win.set_accept_focus(False)
        self.win.set_focus_on_map(False)
        self.win.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        # RGBA surface keeps the rounded corners genuinely transparent.
        self.win.set_app_paintable(True)
        visual = self.win.get_screen().get_rgba_visual()
        if visual is not None:
            self.win.set_visual(visual)
        self.win.set_name('hex-sponge')
        self.win.connect('draw', self.draw_card)
        css = Gtk.CssProvider()
        css.load_from_data(b'''
            #hex-sponge { background-color: transparent; }
            #hex-sponge label {
                color: #f5e8d5;
                font-size: 12px;
                font-weight: 600;
            }
        ''')
        Gtk.StyleContext.add_provider_for_screen(
            self.win.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_border_width(40)
        box.set_size_request(192, -1)
        box.add(Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_size(str(ICON), 96, 96)))
        self.label = Gtk.Label(label='Listening')
        box.add(self.label)
        self.win.add(box)
        self.win.connect('delete-event', lambda *_: True)
        GLib.timeout_add(20, self.poll)
        GLib.timeout_add(33, self.animate)
        print('Ready: SQUID mode / Ctrl+Shift+Space / Hex stop --print / no focus changes', flush=True)

    def draw_card(self, widget, cr):
        import cairo
        import math
        width, height = widget.get_allocated_width(), widget.get_allocated_height()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        def rounded(inset, radius=22.0):
            cr.new_path()
            for cx, cy, start in (
                (width-inset-radius, inset+radius, -math.pi/2),
                (width-inset-radius, height-inset-radius, 0),
                (inset+radius, height-inset-radius, math.pi/2),
                (inset+radius, inset+radius, math.pi),
            ):
                cr.arc(cx, cy, radius, start, start+math.pi/2)
            cr.close_path()
        now = time.monotonic()
        # Speech launches softly expanding rounded-square rings.
        for born, strength in self.ripples:
            progress = min(1.0, (now-born)/0.85)
            rounded(20.0 - 16.0*progress, 22.0 + 8.0*progress)
            cr.set_source_rgba(1.0, 0.55+0.15*strength, 0.12,
                               (1.0-progress)**2 * strength * 0.6)
            cr.set_line_width(1.2 + 1.6*(1-progress))
            cr.stroke()
        for spread in (12, 8, 4):
            rounded(20-spread/2)
            cr.set_source_rgba(1.0, 0.58, 0.14, self.audio_level*0.035)
            cr.set_line_width(spread)
            cr.stroke()
        rounded(20)
        cr.set_source_rgba(0.09, 0.095, 0.12, 0.97)
        cr.fill_preserve()
        cr.set_source_rgba(1.0, 0.65+0.15*self.audio_level, 0.18,
                           0.70+0.30*self.audio_level)
        cr.set_line_width(2.0+self.audio_level)
        cr.stroke()
        return False

    def start_meter(self):
        # Meter the same default source configured in Hex. Never save audio.
        try:
            settings = json.loads((HOME / '.local/share/hex/settings.json').read_text())
            if settings.get('microphone') is not None:
                print('Voice glow unavailable: Hex uses a custom microphone', flush=True)
                return
            gi.require_version('Gst', '1.0')
            from gi.repository import Gst
            Gst.init(None)
            self.meter = Gst.parse_launch(
                'pulsesrc ! audioconvert ! level interval=33000000 post-messages=true ! fakesink sync=false')
            bus = self.meter.get_bus()
            bus.add_signal_watch()
            bus.connect('message', self.meter_message)
            self.meter.set_state(Gst.State.PLAYING)
        except Exception as exc:
            print('Voice glow unavailable: ' + str(exc), flush=True)
            self.stop_meter()

    def meter_message(self, bus, message):
        from gi.repository import Gst
        if message.type == Gst.MessageType.ERROR:
            print('Voice meter error: ' + str(message.parse_error()[0]), flush=True)
            self.stop_meter()
            return
        structure = message.get_structure()
        if structure and structure.get_name() == 'level':
            values = structure.get_value('rms')
            db = max(values) if values else -100.0
            self.audio_target = min(1.0, max(0.0, (db+48.0)/36.0)) if math.isfinite(db) else 0.0

    def stop_meter(self):
        if self.meter is not None:
            from gi.repository import Gst
            self.meter.set_state(Gst.State.NULL)
            self.meter.get_bus().remove_signal_watch()
            self.meter = None
        self.audio_target = 0.0

    def animate(self):
        if not self.win.get_visible():
            return True
        target = self.audio_target if self.state == 'recording' else 0.0
        self.audio_level += (target-self.audio_level)*(0.5 if target>self.audio_level else 0.12)
        now = time.monotonic()
        self.ripples = [(t,v) for t,v in self.ripples if now-t < 0.85]
        if self.state == 'recording' and self.audio_level > 0.12 and now-self.last_ripple > 0.22:
            self.ripples.append((now,self.audio_level))
            self.last_ripple = now
        self.win.queue_draw()
        return True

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
            self.stop_meter()
            self.label.set_text('Transcribing…')
            self.command('stop', self.stopped)
        self.held = held
        return True

    def begin(self):
        self.state = 'starting'
        self.label.set_text('Listening')
        self.win.show_all()
        d = Gdk.Display.get_default()
        screen = self.win.get_screen()
        # Select the built-in panel, not the external primary display.
        panel = next((i for i in range(screen.get_n_monitors())
                      if (screen.get_monitor_plug_name(i) or '').lower().startswith(
                          ('edp', 'lvds', 'dsi'))), None)
        if panel is not None:
            g = screen.get_monitor_geometry(panel)
        else:
            monitor = d.get_primary_monitor() or d.get_monitor(0)
            g = monitor.get_geometry()
        width, height = self.win.get_size()
        self.win.move(g.x + (g.width-width)//2, g.y + (g.height-height)//2)
        self.command('start', self.started)

    def started(self, ok, detail):
        if ok:
            self.state = 'recording'
            self.start_meter()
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
        self.stop_meter()
        self.audio_level = 0.0
        self.ripples.clear()
        self.win.hide()
        self.state = 'idle'
        return False


if __name__ == '__main__':
    app = Sponge()
    Gtk.main()
