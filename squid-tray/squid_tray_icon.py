#!/usr/bin/env python3
"""squid-tray-tray: top-bar icon for the squid-tray daemon.

Three modes, selected from the right-click menu:  OFF / ENTER / SQUID
  off    : dark hexagon + red outline — does nothing
  enter  : green hexagon — presses Enter after each dictation
  squid  : orange squid — sponge delivers the transcript to Squid-OS's queue

Mode state lives in ~/.config/squid-tray/mode (single source of truth; the
legacy "enabled" file is only kept in sync for old tooling). The mode file
is polled every second so external changes (CLI, other tools) reflect live.
Right-click menu: status, mode selection, delay presets (ENTER mode), quit.
Icons load by absolute path (GTK ignores bare names from user icon themes).
"""
import os
import sys

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import Gtk, Gdk, AyatanaAppIndicator3, GLib  # noqa: E402

HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, ".config", "squid-tray")
MODE_FILE = os.path.join(STATE_DIR, "mode")
ENABLED_LEGACY = os.path.join(STATE_DIR, "enabled")
DELAY_FILE = os.path.join(STATE_DIR, "delay_ms")
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")

MODES = ("off", "enter", "squid")
LABEL = {"off": "OFF", "enter": "ENTER", "squid": "SQUID"}


def _icon_path(mode: str) -> str:
    name = {"off": "squid-tray-off.svg", "enter": "squid-tray-on.svg",
            "squid": "squid-tray-squid.png"}[mode]
    return os.path.join(ICON_DIR, name)


def get_mode() -> str:
    try:
        m = open(MODE_FILE).read().strip().lower()
        if m in MODES:
            return m
    except OSError:
        pass
    return "enter" if os.path.exists(ENABLED_LEGACY) else "off"


def set_mode(m: str) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(MODE_FILE, "w") as f:
        f.write(m)
    if m == "off":
        try:
            os.remove(ENABLED_LEGACY)
        except FileNotFoundError:
            pass
    else:
        open(ENABLED_LEGACY, "a").close()


def delay_ms() -> int:
    try:
        return max(0, int(open(DELAY_FILE).read().strip()))
    except (OSError, ValueError):
        return 200


class Tray:
    def __init__(self):
        self.indicator = AyatanaAppIndicator3.Indicator.new(
            "squid-tray", "squid-tray", AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS
        )
        self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)

        # NOTE: AppIndicator exposes no reliable left-click signal on this
        # stack, and catching StatusNotifier Activate() via D-Bus is fragile.
        # Mode switching is done from the right-click menu (OFF / ENTER / SQUID).

        self.menu = Gtk.Menu()
        self.status_item = Gtk.MenuItem(label="")
        self.status_item.set_sensitive(False)
        self.menu.append(self.status_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        self.mode_items = {}
        for m in MODES:
            item = Gtk.MenuItem(label=f"{m:>5}")
            item.connect("activate", lambda _i, mm=m: self.set_mode(mm))
            self.menu.append(item)
            self.mode_items[m] = item
        self.menu.append(Gtk.SeparatorMenuItem())

        self.delay_header = Gtk.MenuItem(label="   Delay (ENTER mode)")
        self.delay_header.set_sensitive(False)
        self.menu.append(self.delay_header)
        self.delay_items = {}
        for ms in (200, 400, 800):
            item = Gtk.MenuItem(label=f"Delay {ms} ms")
            item.connect("activate", lambda _i, m=ms: self.set_delay(m))
            self.menu.append(item)
            self.delay_items[ms] = item
        self.menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="   Quit")
        quit_item.connect("activate", Gtk.main_quit)
        self.menu.append(quit_item)
        self.menu.show_all()
        self.indicator.set_menu(self.menu)

        # poll the mode file so external changes (CLI, other tools) reflect live.
        # GLib.timeout_add_seconds keeps firing only while the callback
        # returns True — returning False here would silently kill the poller.
        GLib.timeout_add_seconds(1, self.refresh)
        self.refresh()

    def set_mode(self, m: str):
        set_mode(m)
        self.refresh()

    def refresh(self):
        mode = get_mode()
        self.indicator.set_icon_full(_icon_path(mode), f"squid-tray ({LABEL[mode]})")
        self.indicator.set_label("", "")
        extra = f" · {delay_ms()} ms" if mode == "enter" else ""
        self.status_item.set_label(f"squid-tray: {LABEL[mode]}{extra}")
        for m, item in self.mode_items.items():
            mark = "•  " if m == mode else "   "
            item.set_label(f"{mark}{m.upper():<5}")
        current = delay_ms()
        for ms, item in self.delay_items.items():
            mark = "•  " if ms == current else "   "
            item.set_label(f"{mark}Delay {ms} ms")
        # True keeps the GLib timeout scheduled; False would stop it after
        # the first tick (the historical refresh bug).
        return True

    def set_delay(self, _item, ms: int):
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(DELAY_FILE, "w") as f:
            f.write(str(ms))
        self.refresh()


def main():
    if not Gdk.Display.get_default():
        print("squid-tray-tray: no display available (DISPLAY/WAYLAND_DISPLAY missing)", file=sys.stderr)
        sys.exit(1)
    Gtk.init(None)
    Tray()
    Gtk.main()


if __name__ == "__main__":
    main()
