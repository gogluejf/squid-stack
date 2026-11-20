#!/usr/bin/env python3
"""squid-tray: top-bar icon for the voice stack.

Controls hex-enter and squid-sponge via their respective enabled files.
Three states, selected from the right-click menu:  OFF / ENTER / SQUID
  off    : dark hexagon + red outline — nothing active
  enter  : green hexagon — hex-enter fires Enter after each dictation
  squid  : orange squid — squid-sponge delivers transcripts to Squid-OS

State:
  ~/.config/hex-enter/enabled      (file exists = on)
  ~/.config/squid-sponge/enabled   (file exists = on)
  ~/.config/hex-enter/delay_ms     (enter delay)

The icon polls both enabled files every second so external changes
(CLI, other tools) reflect live. Right-click menu: status, mode selection,
delay presets (ENTER mode), quit.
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
HEX_ENTER_ENABLED = os.path.join(HOME, ".config", "hex-enter", "enabled")
SPONGE_ENABLED = os.path.join(HOME, ".config", "squid-sponge", "enabled")
DELAY_FILE = os.path.join(HOME, ".config", "hex-enter", "delay_ms")
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")

MODES = ("off", "enter", "squid")
LABEL = {"off": "OFF", "enter": "ENTER", "squid": "SQUID"}


def _icon_path(mode: str) -> str:
    name = {"off": "squid-tray-off.svg", "enter": "squid-tray-on.svg",
            "squid": "squid-tray-squid.png"}[mode]
    return os.path.join(ICON_DIR, name)


def get_mode() -> str:
    """Derive current mode from the two enabled files."""
    enter_on = os.path.exists(HEX_ENTER_ENABLED)
    sponge_on = os.path.exists(SPONGE_ENABLED)
    if enter_on and not sponge_on:
        return "enter"
    if sponge_on and not enter_on:
        return "squid"
    if enter_on and sponge_on:
        return "enter"  # both on — show enter (sponge also active)
    return "off"


def set_mode(m: str) -> None:
    """Set both enabled files to match the desired mode."""
    os.makedirs(os.path.dirname(HEX_ENTER_ENABLED), exist_ok=True)
    os.makedirs(os.path.dirname(SPONGE_ENABLED), exist_ok=True)
    if m == "off":
        for f in (HEX_ENTER_ENABLED, SPONGE_ENABLED):
            try:
                os.remove(f)
            except FileNotFoundError:
                pass
    elif m == "enter":
        open(HEX_ENTER_ENABLED, "a").close()
        try:
            os.remove(SPONGE_ENABLED)
        except FileNotFoundError:
            pass
    elif m == "squid":
        open(SPONGE_ENABLED, "a").close()
        try:
            os.remove(HEX_ENTER_ENABLED)
        except FileNotFoundError:
            pass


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
        return True

    def set_delay(self, _item, ms: int):
        os.makedirs(os.path.dirname(DELAY_FILE), exist_ok=True)
        with open(DELAY_FILE, "w") as f:
            f.write(str(ms))
        self.refresh()


def main():
    if not Gdk.Display.get_default():
        print("squid-tray: no display available (DISPLAY/WAYLAND_DISPLAY missing)", file=sys.stderr)
        sys.exit(1)
    Gtk.init(None)
    Tray()
    Gtk.main()


if __name__ == "__main__":
    main()
