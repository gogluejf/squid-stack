#!/usr/bin/env python3
"""Configurable hotkey (default Ctrl+Shift+Super) in SQUID mode: Hex CLI
capture, acknowledged queue delivery. The chord is read from
~/.config/squid-sponge/hotkey and hot-reloaded on change — no restart needed.
Hex's own shortcut is untouched. Delivery goes through the squid-os input
gateway (application receipt proves admission — never X events). Failed or
uncertain deliveries are saved to a private outbox, never replayed automatically.
"""
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

# voice-core is a sibling repo package; resolve it relative to this file
# (installed layout: ~/.local/bin/squid_sponge.py + voice-core on sys.path,
# or the checkout). Falls back to the shim import when unavailable.
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'voice-core'))
try:
    from voice_core import Delivery, HexCapture, Coordinator, NO_SPEECH_EXIT
    from voice_core import client as squid_client  # noqa: F401  (re-export)
except ImportError:  # pragma: no cover - only when voice-core isn't installed
    import squid_client  # noqa: F401

HOME = Path.home()
MODE = HOME / '.config/squid-sponge/enabled'
ICON = Path(__file__).resolve().parent / 'icons/squid-tray-squid.png'
HOTKEY_FILE = HOME / '.config/squid-sponge/hotkey'
# Default chord: Ctrl+Shift+Super (Windows key). Override via
# ~/.config/squid-sponge/hotkey. Format: one line per required slot; a slot may
# list several keysym names separated by '|' meaning ANY of them satisfies the
# slot. Modifier slots list both L/R variants for layout safety.
DEFAULT_HOTKEY = ('Control_L|Control_R', 'Shift_L|Shift_R', 'Super_L|Super_R')


# ── system-audio mute while the hotkey is held ───────────────────────────────
# Mutes the default sink on key-DOWN and restores it exactly (mute state AND
# volume) on key-UP. Pure pactl — no GNOME UI, no notifications, background.
def _pactl(*args):
    # Local helper: the module-level run() already captures output.
    return subprocess.run(['pactl'] + list(args), capture_output=True, text=True)


def resolve_default_sink():
    r = _pactl('get-default-sink')
    return r.stdout.strip() if r.returncode == 0 else None


def snapshot_sink(sink):
    """Capture current mute + volume so key-up can restore them exactly."""
    r = _pactl('get-sink-mute', sink)
    muted = r.returncode == 0 and 'yes' in r.stdout
    v = _pactl('get-sink-volume', sink)
    import re
    m = re.search(r'(\d+)%', v.stdout or '')
    volume = m.group(1) if m else None
    return muted, volume


def mute_default_sink():
    """Mute the default SINK and every loopback/monitor source.

    Muting the sink alone is not enough: a monitor source (e.g. the
    Bluetooth output's .monitor) keeps capturing whatever was playing,
    and if the mic picks up room echo of that audio it leaks into the
    recording as ghost words. Monitor sources are pure loopbacks —
    muting them never affects real microphone input.
    Returns (sink, snap, monitors) for restore.
    """
    sink = resolve_default_sink()
    if not sink:
        print('Audio mute skipped: no default sink', flush=True)
        return None
    snap = snapshot_sink(sink)
    _pactl('set-sink-mute', sink, '1')
    monitors = []
    m = subprocess.run(['pactl', 'list', 'short', 'sources'],
                       capture_output=True, text=True)
    for line in (m.stdout or '').splitlines():
        parts = line.split('\t')
        if len(parts) >= 2 and '.monitor' in parts[1]:
            _pactl('set-source-mute', parts[0], '1')
            monitors.append(parts[0])
    print(f'Audio muted: {sink} + {len(monitors)} monitor source(s)', flush=True)
    return sink, snap, monitors


def restore_sink(mute_state):
    if not mute_state:
        return
    sink, (was_muted, volume), monitors = mute_state
    for mon in monitors:
        _pactl('set-source-mute', mon, '0')
    if volume:
        _pactl('set-sink-volume', sink, f'{volume}%')
    _pactl('set-sink-mute', sink, '1' if was_muted else '0')
    print(f'Audio restored: {sink}', flush=True)


# UI click feedback: Hex's own start sound is emitted through the system
# audio path, which is muted while the hotkey is held — so it is inaudible.
# We play Hex's own start WAV (extracted from the hex binary) BEFORE the
# mute, so the user still gets the familiar cue. Best-effort: a failure
# must never block capture.
import subprocess as _sp
CLICK_WAV_CANDIDATES = (
    Path.home() / '.local/share/squid-sponge/assets/click.wav',
    Path(__file__).resolve().parent / 'assets/click.wav',
)


def play_click():
    for wav in CLICK_WAV_CANDIDATES:
        if wav.exists():
            try:
                _sp.run(['paplay', str(wav)], capture_output=True, timeout=2)
            except (OSError, _sp.TimeoutExpired):
                pass
            return



def load_hotkey():
    """Read the trigger chord from the settings file; fall back to default.

    Returns a tuple of slots; each slot is a tuple of alternate keysym names.
    A slot is satisfied when ANY of its alternates is down.
    """
    raw = None
    try:
        lines = [ln.strip() for ln in HOTKEY_FILE.read_text().splitlines()
                 if ln.strip() and not ln.startswith('#')]
        if lines:
            raw = lines
    except OSError:
        pass
    if raw is None:
        raw = list(DEFAULT_HOTKEY)
    return tuple(tuple(part.strip() for part in slot.split('|') if part.strip())
                 for slot in raw)


def squid_mode():
    try:
        return MODE.exists()
    except OSError:
        return False


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=120, **kwargs)


# Voice barge-in (voice-mode 2.4): the stop round-trip is fire-and-forget —
# a short ceiling keeps a wedged CLI from ever blocking capture start.
VOICE_STOP_TIMEOUT = 1.0


def default_voice_stop():
    """Silence the live TUI's speech group via `squid-os voice stop`.

    No-op (no error) when nothing is playing or no TUI is live — both are
    normal states at key-down time and must never spam or block capture.
    """
    r = subprocess.run(
        ['squid-os', 'voice', 'stop'],
        capture_output=True, text=True, timeout=VOICE_STOP_TIMEOUT)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or '').strip()
        raise RuntimeError(f'exit {r.returncode}: {detail}')


def _lazy_gi():
    """Import GTK/Xlib only at runtime so the module stays importable in
    headless/CI environments (tests exercise voice_core instead)."""
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    from gi.repository import Gtk, Gdk, GdkPixbuf, GLib
    from Xlib import display, XK
    return Gtk, Gdk, GdkPixbuf, GLib, display, XK


class Sponge:
    """Desktop skin: X11 chord poll + GTK card. All capture/transcription/
    delivery goes through voice_core — this class only observes the chord,
    mutes audio, and paints feedback."""

    def __init__(self):
        Gtk, Gdk, GdkPixbuf, GLib, xdisplay, XK = _lazy_gi()
        self.Gtk, self.Gdk, self.GLib = Gtk, Gdk, GLib
        self.XK = XK
        self.x = xdisplay.Display()
        self.hotkey = load_hotkey()
        self._hotkey_mtime = self._hotkey_file_mtime()
        self._hotkey_check_at = 0.0
        # Flatten every alternate across all slots into one keysym->code map.
        self.codes = {n: self.x.keysym_to_keycode(XK.string_to_keysym(n))
                      for slot in self.hotkey for n in slot}
        self.state = 'idle'
        self.held = False
        self.audio_mute = None  # (sink, (was_muted, volume)) while hotkey held
        self.meter = None
        self.audio_target = 0.0
        self.audio_level = 0.0
        self.ripples = []
        self.last_ripple = 0.0
        self.delivery = Delivery(
            on_state=lambda label: self.GLib.idle_add(
                lambda: (self.label.set_text(label), False)[1]),
            on_close=lambda: self.GLib.idle_add(self.close),
            log=lambda msg: print(msg, flush=True))
        self.core = Coordinator(
            hex_capture=HexCapture(), delivery=self.delivery,
            mode_check=squid_mode,
            log=lambda msg: print(msg, flush=True))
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
        self.win.set_name('squid-sponge')
        self.win.connect('draw', self.draw_card)
        css = Gtk.CssProvider()
        css.load_from_data(b'''
            #squid-sponge { background-color: transparent; }
            #squid-sponge label {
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
        hot = '+'.join('/'.join(n.split('_')[-1] for n in slot)
                       for slot in self.hotkey
                       if not any('Control' in n or 'Shift' in n for n in slot))
        print(f'Ready: SQUID mode / Ctrl+Shift+{hot} / Hex stop --print / '
              'acknowledged queue delivery / no focus changes', flush=True)

    def draw_card(self, widget, cr):
        import cairo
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
            mic = settings.get('microphone')
            # Voice glow fix (2026-12-08): the old guard bailed out whenever
            # ANY 'microphone' key was present, so Hex's default "auto" value
            # killed the meter — audio_level stayed 0 and the ripple effect
            # never fired. Now we only skip when Hex is pinned to a specific
            # non-auto source; "auto"/empty/absent means the default source,
            # which pulsesrc meters correctly.
            if mic not in (None, 'auto', ''):
                print('Voice glow unavailable: Hex uses a custom microphone', flush=True)
                return
            gi = __import__('gi')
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

    def _hotkey_file_mtime(self):
        try:
            return HOTKEY_FILE.stat().st_mtime_ns
        except OSError:
            return 0

    def _reload_hotkey_if_changed(self):
        """Hot-reload the chord when the settings file changes (no restart).

        The mtime stat is throttled to at most once per second — the 20ms key
        poll must not pay a filesystem cost 50x/sec for a file that only
        changes when hand-edited.
        """
        XK = self.XK
        now = time.monotonic()
        if now - self._hotkey_check_at < 1.0:
            return
        self._hotkey_check_at = now
        mtime = self._hotkey_file_mtime()
        if mtime == self._hotkey_mtime:
            return
        self._hotkey_mtime = mtime
        new_hotkey = load_hotkey()
        new_codes = {n: self.x.keysym_to_keycode(XK.string_to_keysym(n))
                     for slot in new_hotkey for n in slot}
        bad = [n for n, c in new_codes.items() if not c]
        if bad:
            print(f'Hotkey reload ignored — unresolved keysyms: {bad}', flush=True)
            return
        self.hotkey = new_hotkey
        self.codes = new_codes
        hot = '+'.join('/'.join(n.split('_')[-1] for n in slot)
                       for slot in new_hotkey
                       if not any('Control' in n or 'Shift' in n for n in slot))
        print(f'Hotkey reloaded: Ctrl+Shift+{hot}', flush=True)

    def poll(self):
        self._reload_hotkey_if_changed()
        bits = self.x.query_keymap()
        def down(n):
            c = self.codes[n]
            return bool(c and bits[c // 8] & (1 << (c % 8)))
        # A slot is satisfied when ANY of its alternate keysyms is down.
        held = all(any(down(n) for n in slot) for slot in self.hotkey)
        if held and not self.held and self.state == 'idle' and squid_mode():
            # Show the sponge UI immediately (synchronous — paints as soon
            # as the poll thread returns to the GTK main loop).
            self.win.show_all()
            self._center_window()
            self.state = 'starting'
            self.label.set_text('Listening')
            # Everything else runs on a worker thread so the GTK main loop
            # is never blocked and the window keeps animating.
            threading.Thread(target=self._start_sequence, daemon=True).start()
        if self.state == 'recording' and not held:
            self.state = 'finishing'
            self.stop_meter()
            self.label.set_text('Transcribing…')
            # Unmute BEFORE stopping Hex so its end click plays un-muted.
            if self.audio_mute is not None:
                try:
                    restore_sink(self.audio_mute)
                except Exception as exc:  # noqa: BLE001
                    print(f'Audio restore failed (ignored): {exc}', flush=True)
                self.audio_mute = None
            threading.Thread(target=self._finish_sequence, daemon=True).start()
        elif not held and self.audio_mute is not None:
            # Key released in any other state: restore exactly what was playing.
            try:
                restore_sink(self.audio_mute)
            except Exception as exc:  # noqa: BLE001
                print(f'Audio restore failed (ignored): {exc}', flush=True)
            self.audio_mute = None
        self.held = held
        return True

    def _start_sequence(self):
        """Worker: start Hex NOW (plays its own click) -> wait 200 ms -> mute.
        Voice silence runs in parallel — it must never delay the click."""
        threading.Thread(target=self._silence_best_effort, daemon=True).start()
        try:
            self.core.start()
            self.GLib.idle_add(self.started, True, '', False)
        except Exception as exc:  # noqa: BLE001
            self.GLib.idle_add(self.started, False, str(exc), False)
        time.sleep(0.2)
        try:
            self.audio_mute = mute_default_sink()
        except Exception as exc:  # noqa: BLE001
            print(f'Audio mute failed (ignored): {exc}', flush=True)

    def _silence_best_effort(self):
        try:
            default_voice_stop()
        except Exception as exc:  # noqa: BLE001
            print(f'Voice silence failed (ignored): {exc}', flush=True)

    def _finish_sequence(self):
        """Worker: stop Hex via voice-core and deliver the transcript."""
        result = self.core.stop()
        self.GLib.idle_add(self.stopped, result, False)

    def _center_window(self):
        """Position the window centered on the built-in panel."""
        d = self.Gdk.Display.get_default()
        screen = self.win.get_screen()
        panel = next((i for i in range(screen.get_n_monitors())
                      if (screen.get_monitor_plug_name(i) or '').lower().startswith(
                          ('edp', 'lvds', 'dsi'))), None)
        if panel is not None:
            g = screen.get_monitor_geometry(panel)
        else:
            monitor = d.get_primary_monitor() or d.get_monitor(0)
            g = monitor.get_geometry()
        width, height = self.win.get_size()
        self.win.move(g.x + (g.width - width) // 2, g.y + (g.height - height) // 2)

    def started(self, ok, detail, _unused=False):
        if ok:
            self.state = 'recording'
            self.start_meter()
            print('Recording started', flush=True)
        else:
            print('Hex start failed: ' + str(detail), flush=True)
            self.close()
        return False

    def stopped(self, result, _unused=False):
        if not result.ok:
            print('Stop failed: ' + (result.error or result.label), flush=True)
            self.close()
            return False
        if not result.transcript.strip():
            print('Empty transcript', flush=True)
            self.close()
            return False
        self.state = 'delivering'
        self.label.set_text('Sending…')
        # Delivery already happened inside core.stop(); just reflect the
        # label on the card and close.
        self.label.set_text(result.label or 'Queued')
        print(f'Delivered: {result.label}', flush=True)
        self.close()
        return False

    def close(self):
        self.stop_meter()
        self.audio_level = 0.0
        self.ripples.clear()
        # Safety net: if we ever close while still muted (e.g. key-up missed),
        # never leave the system silent.
        if self.audio_mute is not None:
            try:
                restore_sink(self.audio_mute)
            except Exception as exc:  # noqa: BLE001
                print(f'Audio restore failed (ignored): {exc}', flush=True)
            self.audio_mute = None
        self.win.hide()
        self.state = 'idle'
        return False


if __name__ == '__main__':
    app = Sponge()
    app.Gtk.main()
