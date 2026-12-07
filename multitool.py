#!/usr/bin/env python3
"""OpenExile - the application shell. Requires GTK 4 and PyGObject.

Owns the shared services every tool uses (database, settings, command registry, HotkeyManager,
OverlayManager, capture and economy through ``ctx``), the dashboard with persistent workspace tabs, the
selection wheel (in-app window or the layer-shell helper on Wayland), the game-session attach/detach
entry points used by game-session.py, and first-run onboarding.

    ./multitool.py                         open the dashboard (single instance)
    ./multitool.py attach-game :1          game-session.py: game started on nested display :1
    ./multitool.py detach-game :1          game-session.py: game ended
    gapplication action local.poe2.Multitool command '"price.check"'    run any command
"""
import os
import json
from pathlib import Path
import subprocess
import sys
import threading
import traceback

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from catalog import APP_ID, DESTINATIONS, VERSION, available, command_in_mode, interface_mode, visible_in_mode, load_wheel_layout, step_available, title
from dashboard import STYLE as DASHBOARD_STYLE, Dashboard, StatusStrip, entry_for
from radial import WheelRenderer, hit
import tools
from core.context import Context

ROOT = Path(__file__).resolve().parent
STYLE = b"""
window {background:#0e0f11;color:#e9dfcb;}
.title {font-family:serif;font-size:22px;font-weight:600;letter-spacing:.3px;color:#e6c48c;}
.section {font-family:serif;font-size:15px;font-weight:600;color:#e6c48c;}
.column {background:#111010;border:1px solid #36332f;padding:12px;border-radius:4px;}
entry, dropdown {min-height:34px;}
textview,textview text,entry {background:#0c0c0b;color:#f0e3ce;}
.game-panel {background:rgba(14,15,17,0.92);}
.wheel {background:transparent;box-shadow:none;}
window.overlay-view {background:rgba(11,12,13,0.965);}
"""

#: Tools built in the background at start-up so their services run without opening the page:
#: pinned notes, the Scroll Click wheel engine and the speedrun auto-split watcher.
BACKGROUND_TOOLS = ("Notes", "Speedrun")
#: Commands that must not open their destination page (the tool's own handler does the work).
NO_PAGE_COMMANDS = {"notes.toggle"}
REGEX_SLOTS = 10


def box(vertical=False, gap=8, margin=0):
    widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL, spacing=gap)
    for edge in ("top", "bottom", "start", "end"):
        getattr(widget, "set_margin_" + edge)(margin)
    return widget


def label(value, style=None):
    widget = Gtk.Label(label=value, xalign=0, wrap=True)
    if style:
        widget.add_css_class(style)
    return widget


def button(name, action):
    widget = Gtk.Button(label=name)
    widget.connect("clicked", lambda *_: action())
    return widget


def shell_prefs():
    from core import storage
    return storage.get_settings().namespace("shell", {"onboarded": False, "close_to_background": False,
                                                      "start_hidden": False, "prune_cache_days": 30,
                                                      "overlay_first": True})


class MultiTool(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.interface_mode = interface_mode()
        self.game_session = False
        self.game_target = None
        self.game_display = None
        self.game_badge = None
        self.hover_copy_pending = False
        self.market_request = 0
        self.market_panel = None
        self.market_process = None
        self.market_timer = 0
        self.regex_notice_timer = 0
        self.overlay_process = None
        self.windows_by_name = {}
        self.tool_errors = {}
        self.hotkeys = None
        self.overlays = None
        self.registry = None
        self.service_errors = {}
        self._background_hold = False
        self._connected_commands = set()
        self.price_checker_page = None
        self.inventory_page = None

    # ------------------------------------------------------------------------------------ start-up
    def do_startup(self):
        Gtk.Application.do_startup(self)
        for name, handler, param in (("wheel", lambda *_: self.toggle_wheel(), None),
                                     ("detach", lambda _a, value: self.detach_game(value.get_string()), "s"),
                                     ("open", lambda _a, value: self.select_tool(value.get_string()), "s"),
                                     ("quit", lambda *_: self.quit_app(), None)):
            action = Gio.SimpleAction.new(name, GLib.VariantType.new(param) if param else None)
            action.connect("activate", handler)
            self.add_action(action)
        self._start_services()

    def _start_services(self):
        """Command registry, HotkeyManager and OverlayManager (docs/dev/input.md). Failures are recorded and
        shown in Settings; the app keeps working without global shortcuts or overlays."""
        try:
            from core.commands import Command, SCOPE_GLOBAL, registry
            self.registry = registry()
            self._register_extra_commands(Command, SCOPE_GLOBAL)
        except Exception as exc:
            self.service_errors["registry"] = repr(exc)
            print("multitool: command registry unavailable:", exc, file=sys.stderr)
        if self.registry is not None and os.environ.get("POE2MT_NO_HOTKEYS") != "1":
            try:
                from core.hotkeys import HotkeyManager, install_command_action
                self.hotkeys = HotkeyManager(self.registry, command_enabled=lambda c: command_in_mode(c, self.interface_mode))
                install_command_action(self, self.hotkeys)
            except Exception as exc:
                self.hotkeys = None
                self.service_errors["hotkeys"] = repr(exc)
                print("multitool: hotkeys unavailable:", exc, file=sys.stderr)
        try:
            from core.overlay import OverlayManager
            self.overlays = OverlayManager(self)
        except Exception as exc:
            self.overlays = None
            self.service_errors["overlays"] = repr(exc)
            print("multitool: overlays unavailable:", exc, file=sys.stderr)

    def _register_extra_commands(self, Command, SCOPE_GLOBAL):
        reg = self.registry
        from tools.guides import ensure_commands
        ensure_commands(reg)
        for n in range(1, REGEX_SLOTS + 1):
            command_id = f"regex.slot{n}"
            if command_id not in reg:
                reg.register(Command(command_id, f"Regex: copy slot {n}", f"Shift+{n % 10}", SCOPE_GLOBAL,
                                     f"Copy slot {n} of the active regex profile to the game clipboard.",
                                     category="Regex"))
        for command_id, name, default, destination, text in (
                ("economy.toggle", "Economy Overlay", "Ctrl+Caps_Lock", "Economy Overlay",
                 "Show or hide the economy overlay."),
                ("invest.toggle", "Investment / currency flipping", "F3", "Investment",
                 "Show or hide the investment overlay."),
                ("lootfilter.toggle", "Loot Filter editor", None, "Loot Filter",
                 "Show or hide the loot filter editor."),
                ("builder.toggle", "Build / Character", None, "Build / Character",
                 "Show or hide the build overlay.")):
            if command_id not in reg and destination in DESTINATIONS:
                reg.register(Command(command_id, name, default, SCOPE_GLOBAL, text, destination=destination))
        if "regex.groups" not in reg:
            reg.register(Command("regex.groups", "Regex: choose active group", "Shift+grave@49", SCOPE_GLOBAL,
                                 "Select the profile used by the numbered regex shortcuts.", category="Regex"))
        if "regex.overlay" not in reg:
            reg.register(Command("regex.overlay", "Regex: pop-out overlay", None, SCOPE_GLOBAL,
                                 "Show the quick-copy regex panel of the active profile over the game.",
                                 category="Regex"))

    def _wire_commands(self):
        if self.hotkeys is None:
            return
        hk = self.hotkeys
        from core.commands import MODE_HOLD
        from core.hotkeys import PHASE_RELEASED
        hk.connect("wheel.open", lambda _a: self.toggle_wheel())

        def release_wheel(_activation):
            if self.registry.mode("wheel.open") == MODE_HOLD:
                self.dismiss_wheel()
        hk.connect("wheel.open", release_wheel, phase=PHASE_RELEASED)
        hk.connect("dashboard.toggle", lambda _a: self.toggle_dashboard())
        hk.connect("ascendancy.picker", lambda _a: self.toggle_destination("Ascendancy"))
        hk.connect("price.check", self.open_price_checker)
        hk.connect("price.market", self.show_market_link)
        hk.connect("inventory.value", self.open_inventory_value)
        hk.connect("regex.groups", lambda _a: self.choose_regex_profile())
        hk.connect("regex.overlay", lambda _a: self.regex_overlay())
        for n in range(1, REGEX_SLOTS + 1):
            hk.connect(f"regex.slot{n}", lambda _a, slot=n: self.copy_regex_slot(slot))
        self._connected_commands |= {"wheel.open", "dashboard.toggle", "ascendancy.picker", "price.check", "price.market", "inventory.value"}
        def scan_runes(_activation):
            self._prebuild("Rune Rewards")
            page = getattr(self, "rune_rewards_page", None)
            if page:
                page.scan_from_game()
        hk.connect("runes.scan", scan_runes)
        self._connected_commands.add("runes.scan")
        self._wire_destinations()

        def bindings_changed(ids):
            GLib.idle_add(self._wire_destinations)
            if {"price.market", "price.check"}.intersection(ids):
                GLib.idle_add(self.refresh_badge_hint)

        self.registry.subscribe(bindings_changed)

    def _wire_destinations(self):
        """Every command with a catalog destination opens that destination (once per command id)."""
        for command in self.registry.commands():
            if (command.destination and command.id not in self._connected_commands
                    and command.id not in NO_PAGE_COMMANDS):
                self.hotkeys.connect(command.id, lambda _a, key=command.destination: self.open_overlay(key))
                self._connected_commands.add(command.id)
        return False

    def do_command_line(self, command):
        args = command.get_arguments()[1:]
        if args and (len(args) != 2 or args[0] not in ("attach-game", "detach-game")):
            return 2
        first = not hasattr(self, "home")
        if first:
            self.build_dashboard()
        if not args:
            if not (first and self.prefs.get_bool("start_hidden") and self.prefs.get_bool("close_to_background")):
                self.present_home()
            else:
                self.hold_in_background()
        elif args[0] == "attach-game":
            self.attach_game(args[1])
        else:
            self.detach_game(args[1])
        return 0

    def do_activate(self):
        if not hasattr(self, "home"):
            self.build_dashboard()
        self.present_home()

    # ---------------------------------------------------------------------------------- game session
    def attach_game(self, target):
        if not self.game_session:
            self.hold()
        self.game_session = True
        self.game_target = target
        self.home.set_hide_on_close(True)
        self.connection_status.set_status("Game connected", "success")
        from core.platform import find_game_processes
        capture = self.ctx.capture
        if capture is not None:
            capture.set_gamescope_socket(next(
                (process.gamescope_socket for process in find_game_processes()[0]
                 if process.is_gamescope and process.display == target), ""))
        self.start_game_badge()
        if self.hotkeys is not None:
            try:
                self.hotkeys.attach_display(target)
            except Exception as exc:
                print("multitool: could not grab shortcuts on", target, exc, file=sys.stderr)

    def refresh_badge_hint(self):
        self.send_badge_message({"hint": self.launcher_hint()})
        return GLib.SOURCE_REMOVE

    def launcher_hint(self):
        lines = ["Click to open the selection wheel.", "Hover an inventory item, then press and release:"]
        if self.registry:
            for command, description in (("price.market", "Quick price"), ("price.check", "Full price checker")):
                key = self.registry.label(command, unbound="")
                lines.append(f"{key} · {description}" if key else f"{description} · assign a shortcut in Hotkeys")
        return "\n".join(lines)

    def start_game_badge(self):
        if not os.getenv("WAYLAND_DISPLAY") or self.game_badge is not None:
            return
        if not (ROOT / "artwork" / "game-launcher.png").is_file():
            return
        proc = subprocess.Popen([sys.executable, str(ROOT / "game_badge.py")],
                                env=dict(os.environ, GDK_BACKEND="wayland", POE2MT_GAME_DISPLAY=self.game_target,
                                         POE2MT_GAME_SOCKET=getattr(self.ctx.capture, "gamescope_socket", ""),
                                         POE2MT_LAUNCHER_HINT=self.launcher_hint()),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.game_badge = proc

        def clicked(_, condition):
            if condition & GLib.IO_IN and proc.stdout.readline().strip() == "wheel":
                if self.game_badge is proc:
                    self.toggle_wheel()
            if condition & (GLib.IO_HUP | GLib.IO_ERR):
                proc.stdout.close()
                proc.stdin.close()
                proc.wait()
                if self.game_badge is proc:
                    self.game_badge = None
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        GLib.io_add_watch(proc.stdout, GLib.PRIORITY_DEFAULT,
                          GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, clicked)

    def stop_game_badge(self):
        if self.game_badge is not None:
            self.game_badge.stdin.close()
            self.game_badge = None

    def detach_game(self, target):
        if self.game_session and self.game_target == target:
            self.stop_game_badge()
            self.dismiss_market_link()
            self.dismiss_wheel()
            if self.hotkeys is not None:
                try:
                    self.hotkeys.detach_display(target)
                except Exception:
                    pass
            if self.overlays is not None:
                try:
                    self.overlays.game_exited()
                except Exception:
                    pass
            if self.ctx.capture is not None:
                self.ctx.capture.set_gamescope_socket("")
            self.game_session = False
            self.game_target = None
            self.game_display = None
            self.home.set_hide_on_close(self.prefs.get_bool("close_to_background"))
            self.connection_status.set_status("Desktop mode", "neutral")
            self.release()
            if not self.home.get_visible() and not self.prefs.get_bool("close_to_background"):
                self.home.close()

    # ------------------------------------------------------------------------------------ windows
    def present_home(self):
        self.home.present()
        if self.game_session:
            surface = self.home.get_surface()
            if surface and hasattr(surface, "get_xid"):
                subprocess.Popen(["xdotool", "windowactivate", str(surface.get_xid())])

    def toggle_home(self):
        if self.home.get_visible() and self.home.is_active():
            if self.game_session or self.prefs.get_bool("close_to_background"):
                self.home.set_visible(False)
                if not self.game_session:
                    self.hold_in_background()
            else:
                self.home.minimize()
        else:
            self.present_home()

    def toggle_dashboard(self):
        """Ctrl+Space: from an overlay it opens the full dashboard; otherwise it shows or hides the window."""
        if self.overlay_view and self.home.get_visible():
            self.set_overlay_view(False)
            self.present_home()
        else:
            self.toggle_home()

    def toggle_destination(self, key):
        """Hotkey that opens a destination and closes it again when pressed while it is focused (Class Wheel)."""
        current = getattr(self.dashboard, "current_entry", "")
        if self.home.get_visible() and self.home.is_active() and current == entry_for(key):
            if not self.dashboard.go_back():
                self.dashboard.library("All tools")
            if self.game_session:
                self.home.set_visible(False)
            return
        self.select_tool(key)

    def hold_in_background(self):
        if not self._background_hold:
            self.hold()
            self._background_hold = True

    def quit_app(self):
        self.stop_game_badge()
        self.dismiss_market_link()
        self.dismiss_wheel()
        if self._background_hold:
            self._background_hold = False
            self.release()
        if self.hotkeys is not None:
            try:
                self.hotkeys.stop()
            except Exception:
                pass
        self.quit()

    def _close_request(self, *_):
        if self.game_session:
            return False          # hide_on_close keeps it alive
        if self.prefs.get_bool("close_to_background"):
            self.home.set_visible(False)
            self.hold_in_background()
            return True
        return False

    def build_dashboard(self):
        from core import storage
        self.prefs = shell_prefs()
        data = storage.data_dir()
        self.db = storage.open_database()
        from core import ui
        css = ui.load_css(STYLE + DASHBOARD_STYLE + ui.STYLE)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, 600)
        self.ctx = Context(app=self, db=self.db, root=ROOT, data_dir=data, open_tool=self.select_tool,
                           hotkeys=self.hotkeys, overlays=self.overlays, settings=storage.get_settings(),
                           registry=self.registry)
        self.home = Gtk.ApplicationWindow(application=self, title="OpenExile", default_width=1290,
                                          default_height=820)
        self.home.set_icon_name(APP_ID)
        self.home.set_hide_on_close(self.prefs.get_bool("close_to_background"))
        self.home.connect("close-request", self._close_request)
        # No GTK title bar: the shell draws its own bar inside the content so the frame ornaments can
        # surround the whole window. A hidden title-bar widget keeps client-side resize borders.
        self.home.set_titlebar(Gtk.Box(visible=False))
        self.shellbar = self._build_header()
        self.dashboard = Dashboard(self, ROOT)
        shell = self.home.get_child()
        self.home.set_child(None)
        root = box(True, 0, ui.FRAME_INSET - 1)
        root.append(self.shellbar)
        shell.set_vexpand(True)
        root.append(shell)
        self.frame = ui.FrameOverlay(root)
        self.home.set_child(self.frame)
        try:
            from core import theme
            theme.install(self)
            follow = lambda prefs: self.frame.set_frame(prefs.frame, prefs.frame_color or None)
            theme.add_listener(follow)
            follow(theme.active())
        except Exception as exc:
            self.service_errors["theme"] = repr(exc)
            print("multitool: theme not applied:", exc, file=sys.stderr)
        self.overlay_view = False
        self.overlay_key = None
        self._dashboard_size = None
        self._install_keys()
        self.status_strip.watch()
        GLib.idle_add(self._after_start)

    def _change_interface_mode(self, action, state):
        mode = state.get_string()
        if mode not in ("beginner", "advanced") or mode == self.interface_mode:
            return
        self.dashboard._save_session()
        self.dismiss_wheel()
        self.prefs.set("interface_mode", mode)
        self.interface_mode = mode
        action.set_state(state)
        if self.hotkeys is not None:
            self.hotkeys.rebind_now()
        if self.overlays is not None:
            self.overlays.hide_all(include_pinned=True)
        self.dashboard.switch_workspace()

    def _build_header(self):
        """The shell bar (drag handle + title + controls). It has two faces: the dashboard bar, and the slim
        overlay bar shown while a tool is open in overlay view (gold caps title, Dashboard, close)."""
        from core import ui
        bar = Gtk.Box(spacing=8)
        bar.add_css_class("mt-shellbar")
        handle = Gtk.WindowHandle(child=bar)
        self.connection_status = ui.status_pill("Desktop mode", "neutral")
        self.connection_status.set_tooltip_text("Desktop mode: no Gamescope game session attached. "
                                                "game-session.py attaches automatically when PoE2 starts.")
        bar.append(self.connection_status)
        self.overlay_title = Gtk.Label(label="", xalign=0, visible=False)
        self.overlay_title.add_css_class("mt-overlay-title")
        bar.append(self.overlay_title)
        self.overlay_hint = Gtk.Label(label="", xalign=0, visible=False)
        self.overlay_hint.add_css_class("mt-dim")
        bar.append(self.overlay_hint)
        self.shell_title = Gtk.Label(label="OpenExile", hexpand=True)
        self.shell_title.add_css_class("mt-shell-title")
        bar.append(self.shell_title)
        self.overlay_spacer = Gtk.Box(hexpand=True, visible=False)
        bar.append(self.overlay_spacer)
        menu = Gio.Menu()
        action = Gio.SimpleAction.new_stateful("interface-mode", GLib.VariantType.new("s"),
                                               GLib.Variant.new_string(self.interface_mode))
        action.connect("change-state", self._change_interface_mode)
        self.add_action(action)
        modes = Gio.Menu()
        modes.append("Beginner", "app.interface-mode::beginner")
        modes.append("Advanced", "app.interface-mode::advanced")
        menu.append_section("Interface mode", modes)
        for text, action in (("Settings", "app.open::Settings"), ("Hotkeys", "app.open::Hotkeys"),
                             ("Backup and restore", "app.open::Backup"), ("Take the tour", "app.open::Onboarding"),
                             ("Quit", "app.quit")):
            menu.append(text, action)
        self.status_strip = StatusStrip(self)
        bar.append(self.status_strip)
        wheel = Gtk.Button(label="Selection wheel")
        wheel.set_has_tooltip(True)

        def wheel_hint(_widget, _x, _y, _keyboard, tooltip):
            tooltip.set_text(self.launcher_hint())
            return True

        wheel.connect("query-tooltip", wheel_hint)
        wheel.connect("clicked", lambda *_: self.wheel())
        bar.append(wheel)
        pause = Gtk.ToggleButton(icon_name="media-playback-pause-symbolic", tooltip_text="Suspend or resume game shortcuts")

        def toggle_pause(button):
            if self.hotkeys is not None:
                if button.get_active():
                    self.hotkeys.suspend()
                else:
                    self.hotkeys.resume()
                ui.toast(self.home, "Shortcuts suspended" if button.get_active() else "Shortcuts active")
        pause.connect("toggled", toggle_pause)
        bar.append(pause)
        full = ui.icon_button("view-fullscreen-symbolic",
                              lambda: self.home.unfullscreen() if self.home.is_fullscreen() else self.home.fullscreen(),
                              "Toggle fullscreen")
        bar.append(full)
        more = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        more.set_tooltip_text("Menu")
        bar.append(more)
        self.to_dashboard = ui.button("Dashboard", lambda: self.set_overlay_view(False), small=True,
                                      icon_name="view-grid-symbolic", tooltip="Open the full dashboard (Ctrl+Space)")
        self.to_dashboard.set_visible(False)
        bar.append(self.to_dashboard)
        self.window_controls = Gtk.WindowControls(side=Gtk.PackType.END)
        bar.append(self.window_controls)
        self.overlay_close = ui.icon_button("window-close-symbolic", self.close_overlay_view, "Close (Esc)")
        self.overlay_close.set_visible(False)
        bar.append(self.overlay_close)
        self._dashboard_bar = (self.connection_status, self.shell_title, self.status_strip, wheel, pause, full, more,
                               self.window_controls)
        self._overlay_bar = (self.overlay_title, self.overlay_hint, self.overlay_spacer, self.to_dashboard,
                             self.overlay_close)
        return handle

    # --------------------------------------------------------------------------------- overlay view
    def set_overlay_view(self, on, key=None):
        """Overlay view shows one tool without the dashboard chrome (sidebar, tabs, breadcrumb, page title):
        a framed panel with a gold caps title, as the tools appear over the game. The page widgets are the
        same instances the dashboard shows, so shortcuts and background state keep working."""
        if not hasattr(self, "dashboard"):
            return
        on = bool(on)
        if on:
            self.overlay_key = key or self.overlay_key
            self.overlay_title.set_label(title(self.overlay_key).upper() if self.overlay_key else "")
            hint = ""
            if self.registry is not None and self.overlay_key:
                command = next((c for c in self.registry.commands() if c.destination == self.overlay_key
                                and c.id not in ("price.market",)), None)
                if command is not None:
                    try:
                        keymap = self.hotkeys.keymap if self.hotkeys is not None else None
                        text = self.registry.label(command.id, keymap)
                    except Exception:
                        text = ""
                    bound = bool(self.registry.binding(command.id)) if hasattr(self.registry, "binding") else bool(text)
                    hint = f"{text} — show / hide" if text and bound else ""
            self.overlay_hint.set_label(hint)
            self.overlay_hint.set_visible(self.overlay_view and bool(hint))
        if on == self.overlay_view:
            return
        self.overlay_view = on
        for widget in self._dashboard_bar:
            widget.set_visible(not on)
        for widget in self._overlay_bar:
            widget.set_visible(on)
        self.overlay_hint.set_visible(on and bool(self.overlay_hint.get_label()))
        self.dashboard.set_chrome(not on)
        if on:
            self.home.add_css_class("overlay-view")
            if not self.home.is_maximized() and not self.home.is_fullscreen():
                # The default size, not the allocated one: the allocation excludes the client-side
                # borders, so restoring from it would shrink the window a little on every round trip.
                saved = self.home.get_default_size()
                if not (saved[0] > 0 and saved[1] > 0):
                    saved = (self.home.get_width(), self.home.get_height())
                self._dashboard_size = (saved[0], saved[1])
                self.home.set_default_size(*self.overlay_size())
        else:
            self.home.remove_css_class("overlay-view")
            self.overlay_key = None
            if self._dashboard_size and not self.home.is_maximized() and not self.home.is_fullscreen():
                width, height = self._dashboard_size
                if width > 0 and height > 0:
                    self.home.set_default_size(width, height)
            self._dashboard_size = None

    def overlay_size(self):
        """Overlay panels take about three quarters of the screen they are on, capped to a readable size."""
        width, height = 1360, 820
        try:
            display = self.home.get_display()
            surface = self.home.get_surface()
            monitor = display.get_monitor_at_surface(surface) if surface else None
            if monitor is None and display.get_monitors().get_n_items():
                monitor = display.get_monitors().get_item(0)
            if monitor is not None:
                geo = monitor.get_geometry()
                width = max(900, min(1500, int(geo.width * 0.78)))
                height = max(600, min(900, int(geo.height * 0.82)))
        except Exception:
            pass
        return width, height

    def close_overlay_view(self):
        """Close button / Escape of an overlay: back to the game when one is attached, else to the dashboard."""
        if self.game_session:
            self.home.set_visible(False)
        else:
            self.set_overlay_view(False)

    def open_overlay(self, key):
        """Global shortcut or wheel pick: show ``key`` in overlay view; the same shortcut hides it again."""
        if (self.overlay_view and self.overlay_key == key and self.home.get_visible()
                and (self.home.is_active() or not self.game_session)):
            self.close_overlay_view()
            return
        self.select_tool(key, overlay=True)

    def _install_keys(self):
        keys = Gtk.EventControllerKey()

        def key(_c, keyval, _code, state):
            alt = bool(state & Gdk.ModifierType.ALT_MASK)
            ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
            if keyval == Gdk.KEY_Escape and (self.game_session or self.overlay_view):
                if self.overlays is not None and self.overlays.escape():
                    return True
                if self.game_session:
                    self.home.set_visible(False)
                else:
                    self.set_overlay_view(False)
                return True
            if alt and keyval == Gdk.KEY_Left:
                return self.dashboard.go_back()
            if alt and keyval == Gdk.KEY_Right:
                return self.dashboard.go_forward()
            if ctrl and keyval in (Gdk.KEY_Page_Down, Gdk.KEY_Page_Up):
                count = len(self.dashboard.session.tabs)
                step = 1 if keyval == Gdk.KEY_Page_Down else -1
                self.dashboard.select_tab((self.dashboard.session.active + step) % count)
                return True
            return False
        keys.connect("key-pressed", key)
        self.home.add_controller(keys)
        if self.registry is not None:
            try:
                from core.hotkeys import attach_local_shortcuts
                attach_local_shortcuts(self.home, self.registry, self._local_command,
                                       ("tab.new", "tab.close", "tab.restore"))
            except Exception as exc:
                print("multitool: tab shortcuts unavailable:", exc, file=sys.stderr)

    def _local_command(self, command_id):
        if command_id == "tab.new":
            self.dashboard.new_tab()
        elif command_id == "tab.close":
            self.dashboard.close_tab()
        elif command_id == "tab.restore":
            self.dashboard.restore_tab()
        else:
            return False
        return True

    def _after_start(self):
        if self.hotkeys is not None:
            try:
                self._wire_commands()
                self.hotkeys.start()
            except Exception as exc:
                self.service_errors["hotkeys"] = repr(exc)
                print("multitool: hotkeys did not start:", exc, file=sys.stderr)
            self.status_strip.refresh()
        for key in BACKGROUND_TOOLS:
            if key in tools.MODULES and available(key):
                GLib.idle_add(self._prebuild, key)
        threading.Thread(target=self._prune_caches, daemon=True).start()
        if not self.prefs.get_bool("onboarded") and "Onboarding" in tools.MODULES \
                and os.environ.get("POE2MT_NO_ONBOARDING") != "1":
            self.dashboard.new_tab(entry_for("Onboarding"))
        return False

    def _prebuild(self, key):
        try:
            self.dashboard.prebuild(key, lambda: self.build_tool_page(key))
        except Exception:
            self.tool_errors[key] = traceback.format_exc()
        return False

    def _prune_caches(self):
        try:
            from core import net
            days = max(1, int(self.prefs.get_int("prune_cache_days") or 30))
            net.default_client().prune_cache(max_age=days * 86400)
        except Exception as exc:
            print("multitool: cache prune skipped:", exc, file=sys.stderr)

    # ------------------------------------------------------------------------------------ tool pages
    def build_tool_page(self, name):
        from core import ui
        panel = box(True, 10, 12)
        panel.append(label(title(name), "title"))
        if name not in tools.MODULES:
            panel.append(ui.empty_view("No page for this destination", f"{name} has no tool module installed.",
                                       icon_name="dialog-question-symbolic"))
            return panel
        try:
            content = tools.build(name, self.ctx)
            if name == "Price Checker":
                self.price_checker_page = content
            elif name == "Rune Rewards":
                self.rune_rewards_page = content
            elif name == "Inventory Value":
                self.inventory_page = content
            content.set_vexpand(True)
            panel.append(content)
            self.tool_errors.pop(name, None)
        except Exception:
            self.tool_errors[name] = traceback.format_exc()
            print(self.tool_errors[name], file=sys.stderr, flush=True)
            last = self.tool_errors[name].strip().splitlines()[-1]
            panel.append(ui.error_view("This tool failed to open", last, on_retry=lambda: self.rebuild_tool(name),
                                       detail=self.tool_errors[name]))
        return panel

    def rebuild_tool(self, name):
        if name == "Price Checker":
            self.price_checker_page = None
        elif name == "Inventory Value":
            self.inventory_page = None
        view = self.dashboard.views.pop(name, None)
        if view is not None:
            self.dashboard.stack.remove(view)
        self.dashboard.pin_buttons.pop(name, None)
        self.dashboard.show(entry_for(name))

    def read_price_item(self, activation, source, callback):
        from core import clipboard, ui
        display = self.game_clipboard_display()
        if display is None:
            ui.run_async(lambda: clipboard.read_clipboard(source=source), callback)
            return
        clip = clipboard.GdkClipboard(display)
        if not self.game_session or activation.source == "dashboard":
            clip.read(callback, source=source)
            return
        if self.hover_copy_pending:
            return
        self.hover_copy_pending = True
        binding = self.registry.binding(activation.command_id)

        def finished(fresh):
            self.hover_copy_pending = False
            if self.game_display is not display:
                return
            if fresh:
                clip.read(callback, source=source)
            else:
                callback(clipboard.read_text("", source))

        ui.run_async(lambda: clipboard.copy_hovered_game_item(display.get_name(), binding),
                     finished, lambda _error: finished(False))

    def open_price_checker(self, activation):
        def present(read):
            self.select_tool("Price Checker", overlay=True)
            if self.price_checker_page is not None:
                self.price_checker_page._clipboard_read(read)

        self.read_price_item(activation, "price-check", present)

    def dismiss_market_link(self):
        self.market_request += 1
        if self.market_process is not None:
            self.market_process.force_exit()
            self.market_process = None
        if self.market_timer:
            GLib.source_remove(self.market_timer)
            self.market_timer = 0
        if self.market_panel is not None:
            self.market_panel.destroy()
            self.market_panel = None

    def show_market_link(self, activation):
        if self.hover_copy_pending:
            return
        from contextlib import closing
        from Xlib.display import Display
        from core import clipboard, item
        from core.overlay import FocusReturn, OverlayPanel, Placement
        display = self.game_clipboard_display()
        if display is None:
            self.open_price_checker(activation)
            return
        self.dismiss_market_link()
        request = self.market_request
        try:
            with closing(Display(display.get_name())) as conn:
                screen = conn.screen()
                width, height = screen.width_in_pixels, screen.height_in_pixels
                pointer = screen.root.query_pointer()
                x, y = pointer.root_x, pointer.root_y
        except Exception:
            self.open_price_checker(activation)
            return

        def copied(read):
            if request != self.market_request:
                return
            parsed = item.parse_item(read.text) if read.is_item else None
            if parsed is None:
                present(None, None)
                return
            # Price card for items a market feed prices (tools/price_card.py). The lookup opens the economy
            # store, so it runs off the GTK thread; it uses the text of this one read and no network.
            from core import ui
            from tools import price_card
            ui.run_async(lambda: price_card.view_for_item(parsed), lambda card: present(parsed, card),
                         lambda _error: present(parsed, None))

        def present(parsed, card):
            if request != self.market_request:
                return
            if os.getenv("WAYLAND_DISPLAY"):
                launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDOUT_PIPE)
                launcher.setenv("GDK_BACKEND", "wayland", True)
                launcher.setenv("POE2MT_GAME_DISPLAY", display.get_name(), True)
                try:
                    proc = launcher.spawnv([sys.executable, str(ROOT / "game_badge.py"), "--market",
                                            parsed.display_name if parsed else "", str(x / width), str(y / height)]
                                           + ([json.dumps(card)] if card else []))
                except GLib.Error:
                    pass
                else:
                    self.market_process = proc

                    def finished(child, result):
                        _, output, _ = child.communicate_utf8_finish(result)
                        if self.market_process is not child:
                            return
                        self.market_process = None
                        if not child.get_successful():
                            show_x11(parsed, card)
                        elif parsed and output.strip() == "open":
                            self.open_item_market(parsed)
                    proc.communicate_utf8_async(None, None, finished)
                    return
            show_x11(parsed, card)

        def show_x11(parsed, card=None):
            from tools import price_card
            price_card.install_css(display)          # the game's display has no app stylesheet of its own
            action = None
            if parsed is None:
                child = label("Hover an item and retry, or press Ctrl+C and choose Read clipboard.", "pc-hint")
            else:
                def search():
                    self.dismiss_market_link()
                    self.open_item_market(parsed)
                child = action = button("Search market · " + parsed.display_name, search)
                action.add_css_class("pc-action")
            actions = box(gap=4)
            child.set_hexpand(True)
            if card and action:
                caption = action.get_child()
                caption.set_ellipsize(Pango.EllipsizeMode.END)
                caption.set_max_width_chars(12)
            actions.append(child)
            close = button("Close", self.dismiss_market_link)
            close.add_css_class("pc-action")
            actions.append(close)
            child = price_card.card_widget(card, actions, display=display) if card else actions
            monitors = display.get_monitors()
            scale = monitors.get_item(0).get_scale_factor() if monitors.get_n_items() else 1
            self.market_panel = OverlayPanel(
                "item-market", child, display=display, store=False, title="OpenExile item market",
                default=Placement("top-left", dx=x // scale + 10, dy=y // scale + 10),
                click_through=True, gamescope_overlay=True, bypass_wm=True,
                focus=FocusReturn(display.get_name()))
            self.market_panel.add_interactive_widget(close)
            if action:
                self.market_panel.add_interactive_widget(action)
            if card:
                self.market_panel.window.add_css_class("pc-panel")
            natural = self.market_panel.natural_size()
            left, top = price_card.place_near(x // scale, y // scale, natural[0], natural[1],
                                              width // scale, height // scale)
            self.market_panel.set_placement(Placement("top-left", dx=left, dy=top), save=False)
            self.market_panel.show()

            def expire():
                self.market_timer = 0
                self.dismiss_market_link()
                return GLib.SOURCE_REMOVE
            self.market_timer = GLib.timeout_add_seconds(12, expire)

        self.read_price_item(activation, "market-link", copied)

    def open_item_market(self, item):
        from core import ui
        from tools import item_info, price_checker
        league = price_checker.current_league()
        ui.run_async(lambda: item_info.trade_link(item, league=league),
                     lambda result: price_checker.open_link(self.home, result[0]),
                     lambda error: self.show_regex_feedback(f"Market search unavailable: {error}", "warning"))

    def open_inventory_value(self, _activation):
        self.select_tool("Inventory Value", overlay=True)
        if self.inventory_page is not None:
            self.inventory_page.open_inventory_snapshot()

    def game_clipboard_display(self):
        if self.game_target and self.game_display is None:
            self.game_display = Gdk.Display.open(self.game_target)
        return self.game_display

    def _open_settings(self, section):
        try:
            import tools.settings as settings_tool
            settings_tool.request_section(section)
        except Exception:
            pass
        self.select_tool("Settings")

    def select_tool(self, name, overlay=False):
        """Open a destination. ``overlay=True`` (global shortcuts, the wheel) shows it in overlay view;
        dashboard navigation keeps whichever view is current."""
        if (name != "Home" and name not in DESTINATIONS) or not available(name):
            return
        if not hasattr(self, "dashboard"):
            return
        if not visible_in_mode(name, self.interface_mode):
            from core import ui
            ui.toast(self.home, f"{title(name)} is available in Advanced mode.")
            return
        self.dashboard.go(entry_for(name))
        if name in ("Home", "Favourites"):
            self.set_overlay_view(False)
        elif overlay and self.prefs.get_bool("overlay_first"):
            self.set_overlay_view(True, name)
        elif self.overlay_view:
            self.set_overlay_view(True, name)          # stay in overlay view, retitle
        self.present_home()

    # ------------------------------------------------------------------------------- regex hotkeys
    def copy_regex_slot(self, slot):
        try:
            import tools.regex as regex_tool
            state = regex_tool.shared(self.ctx)
            profile = state.active_profile
            preset = state.store.find(profile, slot)
        except Exception as exc:
            print("multitool: regex slot unavailable:", exc, file=sys.stderr)
            return
        if preset is None or not getattr(preset, "expression", ""):
            self.show_regex_feedback(f"{profile} · Slot {slot} is empty", "warning")
            return
        if not regex_tool.copy_expression(self.home, self.ctx, preset.expression):
            self.show_regex_feedback("Could not copy the preset to the game clipboard.", "warning")
            return
        self.show_regex_feedback(regex_tool.slot_feedback(preset))

    def send_badge_message(self, message):
        if self.game_badge is not None and self.game_badge.poll() is None:
            try:
                self.game_badge.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self.game_badge.stdin.flush()
                return True
            except (OSError, ValueError):
                pass
        return False

    def show_regex_feedback(self, message, kind="success"):
        from core import ui
        if not self.game_session:
            ui.toast(self.home, message, kind)
            return
        if self.send_badge_message(message[:400]):
            return
        if self.regex_notice_timer:
            GLib.source_remove(self.regex_notice_timer)
        panel = None
        if self.overlays is not None:
            from core.overlay import Placement
            panel = self.overlays.get("regex-slot-notice")
            if panel is None:
                panel = self.overlays.create("regex-slot-notice", default=Placement("top-right", dx=-20, dy=68),
                                             click_through=True, window_type="notification", store=False)
            panel.set_child(ui.label(message, "mt-strong", wrap=True, max_chars=55))
            panel.show()
        else:
            self.send_notification("regex-slot", Gio.Notification.new(message))

        def dismiss():
            self.regex_notice_timer = 0
            if panel:
                panel.hide()
            else:
                self.withdraw_notification("regex-slot")
            return False
        self.regex_notice_timer = GLib.timeout_add(3000, dismiss)

    def choose_regex_profile(self):
        from core import ui
        from tools.regex import shared

        state = shared(self.ctx)
        window = getattr(self, "regex_picker", None)
        if window and window.get_visible():
            window.close()
            return
        window = Gtk.Window(application=self, title="Active regex group", default_width=300)
        self.regex_picker = window
        if self.game_session and self.game_clipboard_display():
            window.set_display(self.game_display)
        else:
            window.set_transient_for(self.home)
        choices = ui.vbox(6, margin=12)

        def select(profile):
            state.prefs.set("active_profile", profile)
            window.close()

        for profile in state.store.profiles():
            button = Gtk.Button(label=profile)
            if profile == state.active_profile:
                button.add_css_class("suggested-action")
            button.connect("clicked", lambda _, name=profile: select(name))
            choices.append(button)
        choices.append(ui.button("Cancel", window.close))
        window.set_child(ui.scrolled(choices, min_height=200))
        window.present()

    def regex_overlay(self):
        try:
            import tools.regex as regex_tool
            state = regex_tool.shared(self.ctx)
            regex_tool.pop_out_overlay(self.home, state, state.active_profile)
        except Exception as exc:
            print("multitool: regex overlay unavailable:", exc, file=sys.stderr)

    # ------------------------------------------------------------------------------- selection wheel
    def dismiss_wheel(self):
        if self.overlay_process is not None:
            proc, self.overlay_process = self.overlay_process, None
            proc.force_exit()
        win = self.windows_by_name.get("Selection wheel")
        if win is not None:
            win.close()

    def toggle_wheel(self):
        if self.overlay_process is not None or "Selection wheel" in self.windows_by_name:
            self.dismiss_wheel()
        elif self.game_session and os.getenv("WAYLAND_DISPLAY"):
            self.open_game_wheel()
        else:
            self.wheel()
        return GLib.SOURCE_CONTINUE

    def open_game_wheel(self):
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDOUT_PIPE)
        launcher.setenv("GDK_BACKEND", "wayland", True)
        try:
            proc = launcher.spawnv([sys.executable, str(ROOT / "wheel_overlay.py")])
        except GLib.Error as exc:
            print(f"Could not start game wheel: {exc.message}", file=sys.stderr)
            self.wheel()
            return
        self.overlay_process = proc

        def finished(child, result):
            try:
                _, output, _ = child.communicate_utf8_finish(result)
            except GLib.Error as exc:
                output = ""
                print(f"Could not read wheel selection: {exc.message}", file=sys.stderr)
            if self.overlay_process is not child:
                return
            self.overlay_process = None
            destination = (output or "").strip()
            if child.get_successful() and destination and available(destination):
                self.select_tool(destination, overlay=True)
            elif not child.get_successful():
                self.wheel()

        proc.communicate_utf8_async(None, None, finished)

    def popup(self, name, width, height):
        if name in self.windows_by_name:
            self.windows_by_name[name].present()
            return None
        win = Gtk.Window(application=self, title=name, transient_for=self.home, destroy_with_parent=True,
                         default_width=width, default_height=height)
        self.windows_by_name[name] = win

        def closing(*_):
            self.windows_by_name.pop(name, None)
            return False
        win.connect("close-request", closing)
        keys = Gtk.EventControllerKey()

        def key(_, keyval, *args):
            if keyval == Gdk.KEY_Escape:
                win.close()
                return True
            return False
        keys.connect("key-pressed", key)
        if self.game_session:
            win.add_css_class("game-panel")

            def raise_panel(*_):
                surface = win.get_surface()
                if surface and hasattr(surface, "get_xid"):
                    subprocess.Popen(["xdotool", "windowactivate", str(surface.get_xid())])
                return False
            win.connect("map", lambda *_: GLib.idle_add(raise_panel))
        win.add_controller(keys)
        return win

    def gallery(self, name, files):
        from core import ui
        win = self.popup(name, 900, 600)
        if not win:
            return
        viewer = ui.ImageViewer(list(files), titles=[Path(p).stem for p in files])
        win.set_child(viewer)
        win.present()

    def wheel(self):
        win = self.popup("Selection wheel", 780, 780)
        if not win:
            return
        layout = load_wheel_layout()
        sectors = layout.sectors
        win.set_decorated(False)
        win.add_css_class("wheel")
        ring = Gtk.DrawingArea()
        active = None
        renderer = WheelRenderer(layout)
        ring.set_draw_func(lambda widget, cr, w, h: renderer.draw(cr, w, h, widget.get_scale_factor(), active))
        win.set_child(ring)

        def open_key(key):
            if key and available(key):
                win.close()
                self.select_tool(key, overlay=self.game_session)

        def highlight(index):
            nonlocal active
            if index != active:
                active = index
                ring.queue_draw()

        def hover(_, x, y):
            highlight(hit(x, y, ring.get_width(), ring.get_height(), layout))

        def choose(_, clicks, x, y):
            index = hit(x, y, ring.get_width(), ring.get_height(), layout)
            if index is None:
                win.close()
            else:
                open_key(sectors[index])
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect("released", choose)
        ring.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", hover)
        motion.connect("leave", lambda *_: highlight(None))
        ring.add_controller(motion)
        keys = Gtk.EventControllerKey()

        def navigate(_, keyval, *args):
            if keyval in (Gdk.KEY_Left, Gdk.KEY_Right):
                highlight(step_available(active, 1 if keyval == Gdk.KEY_Right else -1, layout))
            elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and active is not None:
                open_key(sectors[active])
            elif keyval == Gdk.KEY_grave:
                win.close()
            else:
                char = chr(Gdk.keyval_to_unicode(keyval) or 0)
                target = layout.target_for_shortcut(char) if char.strip() else None
                if not target:
                    return False
                open_key(target)
            return True
        keys.connect("key-pressed", navigate)
        win.add_controller(keys)
        win.present()


if __name__ == "__main__":
    GLib.set_application_name("OpenExile")
    raise SystemExit(MultiTool().run(sys.argv))
