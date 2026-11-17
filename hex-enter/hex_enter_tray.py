#!/usr/bin/env python3
"""hex-enter-tray: top-bar icon for the hex-enter daemon.

Green enter-key = ON, red outlined = OFF. Left-click toggles instantly
(flips the same state file the daemon watches — no restart). Right-click
menu: status, delay presets, quit.
"""
import os
import shutil
import sys

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import Gtk, Gdk, AyatanaAppIndicator3, GLib  # noqa: E402

HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, ".config", "hex-enter")
ENABLED = os.path.join(STATE_DIR, "enabled")
DELAY_FILE = os.path.join(STATE_DIR, "delay_ms")
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")


def _icon_path(on: bool) -> str:
    """Absolute path to our icon — bypasses GTK icon-theme lookup entirely
    (user themes in ~/.icons are not searched by the shell's theme chain,
    and bare-name overrides of known names are ignored by GtkIconTheme)."""
    name = "hex-enter-on.svg" if on else "hex-enter-off.svg"
    return os.path.join(ICON_DIR, name)


def _ensure_icon_theme() -> None:
    """Self-contained icon install: put our SVGs where the *active* icon
    theme can find them, with an index.theme that inherits the user's
    current theme. Re-run on every start so theme switches stay working."""
    import subprocess
    active = "Adwaita"
    try:
        active = subprocess.check_output(
            ["gsettings", "get", "org.gnome.desktop.interface", "icon-theme"],
            text=True,
        ).strip().strip("'\"") or "Adwaita"
    except Exception:
        pass
    theme_dir = os.path.join(HOME, ".local", "share", "icons", "hex-enter")
    actions_dir = os.path.join(theme_dir, "scalable", "actions")
    os.makedirs(actions_dir, exist_ok=True)
    for name in ("hex-enter-on.svg", "hex-enter-off.svg"):
        src = os.path.join(ICON_DIR, name)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(actions_dir, name))
    index = os.path.join(theme_dir, "index.theme")
    content = (
        "[Icon Theme]\n"
        "Name=Hex Enter\n"
        "DisplayName=Hex Enter\n"
        "Directories=scalable/actions\n"
        f"Inherits={active}\n"
    )
    if not os.path.exists(index) or open(index).read() != content:
        with open(index, "w") as f:
            f.write(content)
        try:
            from gi.repository import Gtk
            Gtk.IconTheme.get_default().rescan()
        except Exception:
            pass


def is_enabled() -> bool:
    return os.path.exists(ENABLED)


def set_enabled(on: bool) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    if on:
        open(ENABLED, "w").close()
    else:
        try:
            os.remove(ENABLED)
        except FileNotFoundError:
            pass


def delay_ms() -> int:
    try:
        return max(0, int(open(DELAY_FILE).read().strip()))
    except (OSError, ValueError):
        return 400


class Tray:
    def __init__(self):
        self.indicator = AyatanaAppIndicator3.Indicator.new(
            "hex-enter", "hex-enter", AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS
        )
        self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self.menu = Gtk.Menu()
        self.status_item = Gtk.MenuItem(label="")
        self.status_item.set_sensitive(False)
        self.menu.append(self.status_item)
        self.menu.append(Gtk.SeparatorMenuItem())
        self.toggle_item = Gtk.MenuItem(label="   Toggle")
        self.toggle_item.connect("activate", lambda *_: self.toggle())
        self.menu.append(self.toggle_item)
        self.menu.append(Gtk.SeparatorMenuItem())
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
        self.refresh()

    def refresh(self):
        on = is_enabled()
        self.indicator.set_icon_full(_icon_path(on), "hex-enter auto-Enter")
        self.indicator.set_label("", "")
        state = "ON" if on else "OFF"
        self.status_item.set_label(f"hex-enter: {state} · {delay_ms()} ms")
        self.toggle_item.set_label("   Disable" if on else "   Enable")
        current = delay_ms()
        for ms, item in self.delay_items.items():
            mark = "•  " if ms == current else "   "
            item.set_label(f"{mark}Delay {ms} ms")

    def toggle(self):
        set_enabled(not is_enabled())
        self.refresh()

    def set_delay(self, _item, ms: int):
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(DELAY_FILE, "w") as f:
            f.write(str(ms))
        self.refresh()


def main():
    if not Gdk.Display.get_default():
        print("hex-enter-tray: no display available (DISPLAY/WAYLAND_DISPLAY missing)", file=sys.stderr)
        sys.exit(1)
    Gtk.init(None)
    _ensure_icon_theme()
    Tray()
    Gtk.main()


if __name__ == "__main__":
    main()
