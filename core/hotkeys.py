"""Global shortcut backends and the unified HotkeyManager (PLT-02).  GTK-free: GLib/Gio + python-xlib.

Three backends turn the effective bindings of ``core.commands`` into command activations on the GLib
main loop.  Each reports a capability state (available / user action required / denied / temporarily
unavailable / unsupported) per backend and per binding.

* ``X11GrabBackend``      XGrabKey on a chosen display's root window, CapsLock/NumLock permutations,
                          BadAccess handled per binding, regrab after a keyboard-layout change,
                          autorepeat filtered, "game" commands only grabbed while the game is focused.
* ``PortalBackend``       xdg-desktop-portal ``org.freedesktop.portal.GlobalShortcuts`` over D-Bus
                          (CreateSession, BindShortcuts, Activated/Deactivated, rebind after Closed).
* ``DesktopShortcutBackend``  last resort: the user binds a key in their desktop settings to a command
                          line that pokes the single-instance application (``gapplication action``).

    from core.commands import registry
    from core.hotkeys import HotkeyManager
    manager = HotkeyManager(registry())
    manager.connect("price.check", lambda activation: open_price_checker())
    manager.start()

See docs/dev/input.md.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Optional

from gi.repository import Gio, GLib

from core.commands import (SCOPE_GLOBAL, Accelerator, Capability, CapabilityState, CommandRegistry,
                           _KEY_LABELS, _NAMED_KEYS)

__all__ = [
    "Activation", "BindRequest", "BindingStatus", "HotkeyBackend", "X11GrabBackend", "X11Keymap",
    "PortalBackend", "DesktopShortcutBackend", "HotkeyManager", "default_backends", "x11_modmask",
    "is_game_window", "find_game_displays", "install_command_action", "remote_activate", "command_line_for",
    "attach_local_shortcuts", "accelerator_from_gdk", "APP_ID", "GAME_STEAM_APP_ID", "PHASE_PRESSED",
    "PHASE_RELEASED", "main",
]

log = logging.getLogger(__name__)

APP_ID = "local.poe2.Multitool"            # Gtk.Application id in multitool.py; must match the .desktop file
GAME_STEAM_APP_ID = "2694490"              # Path of Exile 2 on Steam (also used by game-session.py)
COMMAND_ACTION = "command"                 # Gio action name installed by install_command_action()

PHASE_PRESSED = "pressed"
PHASE_RELEASED = "released"

# X11 core modifier masks (X.h); kept as literals so this module imports without python-xlib.
SHIFT_MASK, LOCK_MASK, CONTROL_MASK, MOD1_MASK, MOD2_MASK, MOD4_MASK = 1, 2, 4, 8, 16, 64
_X11_MOD = {"shift": SHIFT_MASK, "ctrl": CONTROL_MASK, "alt": MOD1_MASK, "super": MOD4_MASK}
_RELEVANT_MODS = SHIFT_MASK | CONTROL_MASK | MOD1_MASK | MOD4_MASK


def x11_modmask(accelerator: Accelerator) -> int:
    """Core X11 modifier mask for an accelerator (Alt = Mod1, Super = Mod4)."""
    mask = 0
    for mod in accelerator.mods:
        mask |= _X11_MOD[mod]
    return mask


# --------------------------------------------------------------------------------------------------
# Shared value types
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Activation:
    """A command was triggered.  Handlers always run on the GLib main loop."""
    command_id: str
    phase: str = PHASE_PRESSED          # PHASE_PRESSED or PHASE_RELEASED (hold/release commands)
    source: str = "dashboard"           # backend name, "dashboard" or "cli"
    timestamp: int = 0                  # milliseconds, backend-defined base
    token: Optional[str] = None         # Wayland activation token when the portal supplied one


@dataclass(frozen=True)
class BindRequest:
    command_id: str
    accelerator: Accelerator
    title: str = ""
    when: str = "game"                  # "always" or "game" (see core.commands.Command.when)


@dataclass(frozen=True)
class BindingStatus:
    """The state of one command's binding in one backend."""
    command_id: str
    accelerator: Optional[Accelerator]
    backend: str
    state: CapabilityState
    detail: str = ""
    trigger: str = ""                   # what the user must press, as the backend describes it

    @property
    def ok(self) -> bool:
        return self.state is CapabilityState.AVAILABLE


class HotkeyBackend:
    """Interface every backend implements.  All methods are called on the GLib main loop."""

    name = "backend"
    #: additive backends (an extra game display) receive every request and never stop later backends
    additive = False

    def __init__(self) -> None:
        self.on_activation: Optional[Callable[[Activation], None]] = None
        self.on_change: Optional[Callable[["HotkeyBackend"], None]] = None

    def start(self) -> None:
        """Connect.  May finish asynchronously; ``on_change`` fires when the capability settles."""

    def capability(self) -> Capability:
        raise NotImplementedError

    def bind(self, requests: dict) -> dict:
        """Replace the whole set of bindings.  Returns ``{command_id: BindingStatus}`` (may be provisional)."""
        raise NotImplementedError

    def status(self) -> dict:
        raise NotImplementedError

    def close(self) -> None:
        """Release every binding and disconnect."""

    # helpers for subclasses
    def _emit(self, command_id: str, phase: str, timestamp: int = 0, token: Optional[str] = None) -> None:
        if self.on_activation:
            self.on_activation(Activation(command_id, phase, self.name, int(timestamp), token))

    def _changed(self) -> None:
        if self.on_change:
            self.on_change(self)


# --------------------------------------------------------------------------------------------------
# X11
# --------------------------------------------------------------------------------------------------
def is_game_window(wm_class: tuple, title: str) -> bool:
    """Default focus matcher: Path of Exile 2 under Proton/Steam, or one of MultiTool's own windows."""
    classes = " ".join(part or "" for part in wm_class).lower()
    text = (title or "").lower()
    return ("steam_app_" + GAME_STEAM_APP_ID in classes or "pathofexile" in classes.replace(" ", "")
            or text.strip() == "path of exile 2" or "multitool" in classes)


def find_game_displays(proc_root: "str | Path" = "/proc", steam_app_id: str = GAME_STEAM_APP_ID) -> list:
    """X display names of nested Gamescope sessions running the game (generalises game-session.py).

    Looks for ``gamescopereaper`` processes whose environment has ``SteamAppId=<id>`` and returns their
    ``DISPLAY`` values, de-duplicated, skipping the display this process itself uses.
    """
    found: list = []
    own = os.environ.get("DISPLAY")
    for comm in sorted(Path(proc_root).glob("[0-9]*/comm")):
        try:
            if comm.read_text().strip() != "gamescopereaper":
                continue
            raw = comm.with_name("environ").read_bytes()
        except OSError:
            continue
        env = dict(item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)
        if env.get(b"SteamAppId", b"").decode(errors="replace") != steam_app_id:
            continue
        target = env.get(b"DISPLAY", b"").decode(errors="replace")
        if target and target != own and target not in found:
            found.append(target)
    return found


def _load_xlib():
    from Xlib import XK, X, display, error       # noqa: WPS433 (lazy: optional dependency)
    for group in ("xkb", "xf86"):
        try:
            XK.load_keysym_group(group)
        except (ImportError, ValueError):
            pass
    return X, XK, display, error


_keysym_names: Optional[dict] = None


def _keysym_name_table(XK) -> dict:
    """keysym int -> preferred name, built once from python-xlib's tables."""
    global _keysym_names
    if _keysym_names is None:
        preferred = set(_KEY_LABELS) | set(_NAMED_KEYS.values())
        table: dict = {}
        for attr, value in vars(XK).items():
            if not attr.startswith("XK_") or not isinstance(value, int):
                continue
            name = attr[3:]
            if value not in table or name in preferred:
                table[value] = name
        _keysym_names = table
    return _keysym_names


def keysym_from_name(XK, name: str) -> int:
    """X keysym for a ``core.commands`` key name, including ``Uxxxx`` unicode names.  0 when unknown."""
    keysym = XK.string_to_keysym(name)
    if keysym:
        return keysym
    if len(name) >= 5 and name[0] == "U":
        try:
            code = int(name[1:], 16)
        except ValueError:
            return 0
        return code if code < 0x100 else 0x01000000 + code
    return 0


def keysym_to_name(XK, keysym: int) -> Optional[str]:
    if not keysym:
        return None
    name = _keysym_name_table(XK).get(keysym)
    if name:
        return name
    if keysym >= 0x01000000:
        return "U%04X" % (keysym - 0x01000000)
    return None


class X11Keymap:
    """``core.commands.Keymap`` for a live X display: what the current layout puts on each key.

    Build one from a backend (``backend.keymap``) or directly: ``X11Keymap.open(":0")``.
    """

    def __init__(self, connection, XK=None):
        self._conn = connection
        self._XK = XK or _load_xlib()[1]

    @classmethod
    def open(cls, display_name: Optional[str] = None) -> "X11Keymap":
        X, XK, display, _error = _load_xlib()
        return cls(display.Display(display_name), XK)

    def keysym_for_keycode(self, keycode: int) -> Optional[str]:
        return keysym_to_name(self._XK, self._conn.keycode_to_keysym(keycode, 0))

    def keycode_for_keysym(self, name: str) -> Optional[int]:
        resolved = self.resolve(name)
        return resolved[0] if resolved else None

    def resolve(self, name: str) -> Optional[tuple]:
        """``(keycode, needs_shift)`` for a keysym name on this layout, or None when no key produces it."""
        keysym = keysym_from_name(self._XK, name)
        if not keysym:
            return None
        codes = list(self._conn.keysym_to_keycodes(keysym))
        if not codes:
            return None
        keycode, index = min(codes, key=lambda pair: (pair[1], pair[0]))
        if index > 1:
            return None                       # only reachable through AltGr/level 3: not grabbable as a chord
        return keycode, index == 1


class X11GrabBackend(HotkeyBackend):
    """Passive key grabs on one X display's root window.

    display_name   the display to grab on (None = ``$DISPLAY``).  Use a second instance (``additive=True``)
                   for a nested Gamescope display from ``find_game_displays()``.
    focus_gating   hold grabs of ``when="game"`` commands only while ``game_matcher`` accepts the active
                   window, so Ctrl+E or F5 keep working in a browser.  Displays without an EWMH window
                   manager (Gamescope's nested X server, bare Xvfb) have no active-window property and
                   are treated as always in-game.
    """

    RECONNECT_SECONDS = 3
    #: while a grabbed key is held, how often the real keyboard state is checked for a release that was
    #: delivered to another client (the passive grab ends when the *first* grabbed key comes up)
    HELD_POLL_MS = 50

    def __init__(self, display_name: Optional[str] = None, *, name: str = "x11", additive: bool = False,
                 focus_gating: bool = True, game_matcher: Callable[[tuple, str], bool] = is_game_window):
        super().__init__()
        self.name = name
        self.additive = additive
        self.display_name = display_name
        self.focus_gating = focus_gating
        self.game_matcher = game_matcher
        self._conn = None
        self._watch = 0
        self._retry = 0
        self._regrab_idle = 0
        self._held_timer = 0
        self._kick_idle = 0
        self._requests: dict = {}
        self._status: dict = {}
        self._grabbed: dict = {}            # command_id -> (keycode, mask, [lock masks grabbed])
        self._lookup: dict = {}             # (keycode, mask) -> command_id
        self._down: dict = {}               # keycode -> command_id currently held
        self._capability = Capability(CapabilityState.TEMPORARILY_UNAVAILABLE, "not started", name)
        self._game_focused = True
        self._closed = False
        self.keymap: Optional[X11Keymap] = None

    # ---- lifecycle ------------------------------------------------------------------------------
    def start(self) -> None:
        """Connect and grab.  Idempotent: a second call while connected (or reconnecting) does nothing."""
        self._closed = False
        if self._conn is not None or self._retry:
            return
        self._connect()

    def _target(self) -> str:
        return self.display_name or os.environ.get("DISPLAY") or ""

    def _connect(self) -> bool:
        try:
            X, XK, display, error = _load_xlib()
        except ImportError:
            self._set_capability(CapabilityState.UNSUPPORTED, "python-xlib is not installed")
            return False
        if not self._target():
            self._set_capability(CapabilityState.UNSUPPORTED, "no X display (DISPLAY is not set)")
            return False
        try:
            conn = display.Display(self._target())
        except Exception as exc:              # python-xlib raises several unrelated types here
            self._set_capability(CapabilityState.TEMPORARILY_UNAVAILABLE,
                                 f"cannot open X display {self._target()}: {exc}")
            self._schedule_reconnect()
            return False
        self._X, self._XK, self._error = X, XK, error
        self._conn = conn
        self._root = conn.screen().root
        self.keymap = X11Keymap(conn, XK)
        self._active_atom = conn.intern_atom("_NET_ACTIVE_WINDOW")
        self._name_atom = conn.intern_atom("_NET_WM_NAME")
        self._utf8_atom = conn.intern_atom("UTF8_STRING")
        try:
            self._root.change_attributes(event_mask=X.PropertyChangeMask)
            conn.sync()
        except Exception:
            pass
        self._watch = GLib.io_add_watch(conn.fileno(), GLib.PRIORITY_DEFAULT,
                                        GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._on_io)
        detail = f"key grabs on X display {self._target()}"
        if os.environ.get("WAYLAND_DISPLAY") and not self.additive:
            detail += " (XWayland: only fires while the game or another X11 window has focus)"
        self._capability = Capability(CapabilityState.AVAILABLE, detail, self.name)
        self._game_focused = self._compute_game_focus()
        self._apply()
        self._kick()
        self._changed()
        return True

    def _schedule_reconnect(self) -> None:
        if self._closed or self._retry:
            return

        def retry() -> bool:
            self._retry = 0
            if not self._closed and self._conn is None:
                self._connect()
            return GLib.SOURCE_REMOVE
        self._retry = GLib.timeout_add_seconds(self.RECONNECT_SECONDS, retry)

    def _lost(self, reason: str) -> None:
        if self._watch:
            GLib.source_remove(self._watch)
            self._watch = 0
        for source in ("_held_timer", "_kick_idle", "_regrab_idle"):
            if getattr(self, source):
                GLib.source_remove(getattr(self, source))
                setattr(self, source, 0)
        for command_id in list(self._down.values()):  # nobody will ever see these keys come up
            self._emit(command_id, PHASE_RELEASED, 0)
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._conn = None
        self.keymap = None
        self._grabbed.clear()
        self._lookup.clear()
        self._down.clear()
        self._status = {cid: BindingStatus(cid, req.accelerator, self.name,
                                           CapabilityState.TEMPORARILY_UNAVAILABLE, reason)
                        for cid, req in self._requests.items()}
        self._set_capability(CapabilityState.TEMPORARILY_UNAVAILABLE, reason)
        self._schedule_reconnect()

    def close(self) -> None:
        self._closed = True
        for source in ("_retry", "_regrab_idle", "_watch", "_held_timer", "_kick_idle"):
            if getattr(self, source):
                GLib.source_remove(getattr(self, source))
                setattr(self, source, 0)
        if self._conn is not None:
            try:
                self._ungrab_all()
                self._conn.sync()
                self._conn.close()
            except Exception:
                pass
        self._conn = None
        self.keymap = None
        self._grabbed.clear()
        self._lookup.clear()
        self._down.clear()
        self._requests, self._status = {}, {}
        self._capability = Capability(CapabilityState.TEMPORARILY_UNAVAILABLE, "stopped", self.name)

    def _set_capability(self, state: CapabilityState, detail: str) -> None:
        capability = Capability(state, detail, self.name)
        if capability != self._capability:
            self._capability = capability
            self._changed()

    def capability(self) -> Capability:
        return self._capability

    def status(self) -> dict:
        return dict(self._status)

    @property
    def game_focused(self) -> bool:
        return self._game_focused

    # ---- binding --------------------------------------------------------------------------------
    def bind(self, requests: dict) -> dict:
        self._requests = dict(requests)
        if self._conn is None:
            state = self._capability.state
            if state is CapabilityState.AVAILABLE:
                state = CapabilityState.TEMPORARILY_UNAVAILABLE
            self._status = {cid: BindingStatus(cid, req.accelerator, self.name, state, self._capability.detail)
                            for cid, req in self._requests.items()}
            return self.status()
        try:
            self._apply()
            self._kick()
        except Exception as exc:
            self._lost(f"X connection lost: {exc}")
        return self.status()

    def _lock_masks(self) -> list:
        """The CapsLock / NumLock combinations a grab must cover (the real NumLock modifier is looked up)."""
        numlock = MOD2_MASK
        try:
            code = self._conn.keysym_to_keycode(self._XK.string_to_keysym("Num_Lock"))
            mapping = self._conn.get_modifier_mapping()
            for index, codes in enumerate(mapping):
                if code and code in list(codes):
                    numlock = 1 << index
        except Exception:
            pass
        return [0, LOCK_MASK, numlock, LOCK_MASK | numlock]

    def _ungrab(self, command_id: str) -> None:
        keycode, mask, locks = self._grabbed.pop(command_id)
        self._lookup.pop((keycode, mask), None)
        ignore = self._error.CatchError()
        for lock in locks:
            self._root.ungrab_key(keycode, mask | lock, onerror=ignore)

    def _ungrab_all(self) -> None:
        for command_id in list(self._grabbed):
            self._ungrab(command_id)

    def _apply(self) -> None:
        """Bring the server's grabs in line with the requests, the keyboard layout and game focus."""
        X = self._X
        locks = self._lock_masks()
        wanted: dict = {}
        status: dict = {}
        for cid, req in self._requests.items():
            accel = req.accelerator
            mask = x11_modmask(accel)
            if accel.keycode is not None:
                keycode = accel.keycode
                if not self._conn.keycode_to_keysym(keycode, 0):
                    status[cid] = BindingStatus(cid, accel, self.name, CapabilityState.UNSUPPORTED,
                                                "this keyboard has no key at that position")
                    continue
            else:
                resolved = self.keymap.resolve(accel.key)
                if resolved is None:
                    status[cid] = BindingStatus(cid, accel, self.name, CapabilityState.UNSUPPORTED,
                                                f"the current keyboard layout has no '{accel.key}' key")
                    continue
                keycode, shifted = resolved
                if shifted:
                    mask |= SHIFT_MASK
            clash = next((other for other, slot in wanted.items() if slot == (keycode, mask)), None)
            if clash is not None:
                status[cid] = BindingStatus(cid, accel, self.name, CapabilityState.DENIED,
                                            f"same physical key and modifiers as {clash}")
                continue
            wanted[cid] = (keycode, mask)
        # drop grabs that are no longer wanted (or wanted on a different key, or out of focus scope)
        for cid in list(self._grabbed):
            keycode, mask, _locks = self._grabbed[cid]
            if wanted.get(cid) != (keycode, mask) or not self._should_hold(cid):
                self._ungrab(cid)
        for cid, (keycode, mask) in wanted.items():
            req = self._requests[cid]
            # a physical binding is named by what that key produces here; a symbolic one by its keysym
            trigger = (req.accelerator.label(self._local_label(keycode)) if req.accelerator.keycode is not None
                       else req.accelerator.label())
            if cid in self._grabbed:
                status[cid] = BindingStatus(cid, req.accelerator, self.name, CapabilityState.AVAILABLE,
                                            self._detail(cid), trigger)
                continue
            if not self._should_hold(cid):
                status[cid] = BindingStatus(cid, req.accelerator, self.name, CapabilityState.AVAILABLE,
                                            "active while the game is focused", trigger)
                continue
            catch = self._error.CatchError(self._error.BadAccess, self._error.BadValue)
            for lock in locks:
                self._root.grab_key(keycode, mask | lock, False, X.GrabModeAsync, X.GrabModeAsync,
                                    onerror=catch)
            self._conn.sync()
            failure = catch.get_error()
            if failure is not None:
                ignore = self._error.CatchError()
                for lock in locks:
                    self._root.ungrab_key(keycode, mask | lock, onerror=ignore)
                self._conn.sync()
                reason = ("another program already grabbed this key combination"
                          if isinstance(failure, self._error.BadAccess) else "the X server rejected this key")
                status[cid] = BindingStatus(cid, req.accelerator, self.name, CapabilityState.DENIED,
                                            reason, trigger)
                continue
            self._grabbed[cid] = (keycode, mask, list(locks))
            self._lookup[(keycode, mask)] = cid
            status[cid] = BindingStatus(cid, req.accelerator, self.name, CapabilityState.AVAILABLE,
                                        self._detail(cid), trigger)
        self._conn.sync()
        self._status = status

    def _detail(self, command_id: str) -> str:
        return f"grabbed on {self._target()}"

    def _local_label(self, keycode: int) -> Optional[str]:
        from core.commands import keysym_label
        name = self.keymap.keysym_for_keycode(keycode) if self.keymap else None
        return keysym_label(name) if name else None

    def _should_hold(self, command_id: str) -> bool:
        req = self._requests.get(command_id)
        if req is None:
            return False
        return req.when == "always" or not self.focus_gating or self._game_focused

    # ---- focus tracking -------------------------------------------------------------------------
    def _compute_game_focus(self) -> bool:
        """True when the active window is the game (or ours).  No EWMH window manager -> True."""
        X = self._X
        try:
            prop = self._root.get_full_property(self._active_atom, X.AnyPropertyType)
            if prop is None or not len(prop.value):
                return True
            xid = int(prop.value[0])
            if not xid:
                return False                         # desktop / nothing focused
            window = self._conn.create_resource_object("window", xid)
            wm_class = window.get_wm_class() or ()
            title = ""
            name = window.get_full_property(self._name_atom, self._utf8_atom)
            if name is not None:
                value = name.value
                title = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
            else:
                title = window.get_wm_name() or ""
                if isinstance(title, bytes):
                    title = title.decode("latin-1", "replace")
            return bool(self.game_matcher(tuple(wm_class), title))
        except (self._error.BadWindow, self._error.BadAtom, self._error.BadValue):
            return False                             # the active window vanished mid-query
        except (TypeError, ValueError):
            return True

    # ---- events ---------------------------------------------------------------------------------
    def _on_io(self, _fd, condition) -> bool:
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            self._watch = 0
            self._lost("X display closed")
            return GLib.SOURCE_REMOVE
        try:
            self._drain()
        except Exception as exc:               # ConnectionClosedError, socket errors, XError subclasses
            self._watch = 0
            self._lost(f"X connection lost: {exc}")
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def poll(self) -> None:
        """Process pending X events now (tests and callers without a running main loop)."""
        if self._conn is not None:
            try:
                self._drain()
            except Exception as exc:
                self._lost(f"X connection lost: {exc}")

    def _drain(self) -> None:
        X = self._X
        conn = self._conn
        held_release = None                       # a KeyRelease waiting to see whether it is autorepeat
        while conn is not None and self._conn is conn:
            if not conn.pending_events():
                if held_release is None:
                    break
                conn.sync()                       # round trip: an autorepeat KeyPress is already queued
                if not conn.pending_events():
                    self._release(held_release)
                    held_release = None
                    break
            event = conn.next_event()
            if held_release is not None:
                if (event.type == X.KeyPress and event.detail == held_release.detail
                        and event.time - held_release.time <= 1):
                    held_release = None           # autorepeat pair: swallow both
                    continue
                self._release(held_release)
                held_release = None
            if event.type == X.KeyPress:
                self._press(event)
            elif event.type == X.KeyRelease:
                held_release = event
            elif event.type == X.MappingNotify:
                conn.refresh_keyboard_mapping(event)
                self._queue_regrab()
            elif event.type == X.PropertyNotify and event.atom == self._active_atom:
                focused = self._compute_game_focus()
                if focused != self._game_focused:
                    self._game_focused = focused
                    self._apply()
                    self._changed()

    def _press(self, event) -> None:
        command_id = self._lookup.get((event.detail, event.state & _RELEVANT_MODS))
        if command_id is None or event.detail in self._down:
            return
        self._down[event.detail] = command_id
        self._emit(command_id, PHASE_PRESSED, event.time)
        self._watch_held()

    def _release(self, event) -> None:
        command_id = self._down.pop(event.detail, None)
        if command_id is not None:
            self._emit(command_id, PHASE_RELEASED, event.time)

    def _watch_held(self) -> None:
        """Poll the keyboard while a grabbed key is down.  X ends the active grab when the key that
        started it comes up, so a second grabbed key released later sends its KeyRelease to the focused
        window, not to us; without this a hold-to-show wheel would stay open and the next press of that
        key would be swallowed as autorepeat."""
        if self._held_timer or not self._down:
            return
        self._held_timer = GLib.timeout_add(self.HELD_POLL_MS, self._check_held)

    def _check_held(self) -> bool:
        conn = self._conn
        if conn is None or not self._down:
            self._held_timer = 0
            return GLib.SOURCE_REMOVE
        try:
            keys = conn.query_keymap()
            self._drain()                          # real releases that arrived meanwhile win
        except Exception as exc:
            self._held_timer = 0
            self._lost(f"X connection lost: {exc}")
            return GLib.SOURCE_REMOVE
        for keycode in list(self._down):
            if not (keys[keycode // 8] >> (keycode % 8)) & 1:
                self._emit(self._down.pop(keycode), PHASE_RELEASED, 0)
        if self._down:
            return GLib.SOURCE_CONTINUE
        self._held_timer = 0
        return GLib.SOURCE_REMOVE

    def _kick(self) -> None:
        """python-xlib may have queued events while we waited for a reply (grab, sync): those never make
        the socket readable again, so process them from an idle callback."""
        conn = self._conn
        if conn is None or self._kick_idle:
            return
        queue = getattr(getattr(conn, "display", None), "event_queue", None)
        if queue is not None and not queue:
            return

        def run() -> bool:
            self._kick_idle = 0
            self.poll()
            return GLib.SOURCE_REMOVE
        self._kick_idle = GLib.idle_add(run)

    def _queue_regrab(self) -> None:
        if self._regrab_idle:
            return

        def regrab() -> bool:
            self._regrab_idle = 0
            if self._conn is not None:
                try:
                    self._ungrab_all()
                    self._apply()
                    self._kick()
                except Exception as exc:
                    self._lost(f"X connection lost: {exc}")
                    return GLib.SOURCE_REMOVE
                self._changed()
            return GLib.SOURCE_REMOVE
        self._regrab_idle = GLib.idle_add(regrab)


# --------------------------------------------------------------------------------------------------
# xdg-desktop-portal GlobalShortcuts
# --------------------------------------------------------------------------------------------------
PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_IFACE = "org.freedesktop.portal.GlobalShortcuts"
PORTAL_REQUEST_IFACE = "org.freedesktop.portal.Request"
PORTAL_SESSION_IFACE = "org.freedesktop.portal.Session"
PORTAL_REGISTRY_PATH = "/org/freedesktop/host/portal/Registry"
PORTAL_REGISTRY_IFACE = "org.freedesktop.host.portal.Registry"


def _remote_error_name(error: GLib.Error) -> str:
    """D-Bus error name of a failed call (``org.freedesktop.DBus.Error.UnknownMethod``), or ""."""
    try:
        return Gio.DBusError.get_remote_error(error) or ""
    except Exception:
        match = re.search(r"GDBus\.Error:([\w.]+)", error.message or "")
        return match.group(1) if match else ""


class PortalBackend(HotkeyBackend):
    """``org.freedesktop.portal.GlobalShortcuts`` client (interface versions 1 and 2).

    The portal owns the real key choice: we send our effective binding as ``preferred_trigger`` and show
    the ``trigger_description`` it returns.  A session can be bound only once, so every change of the
    binding set closes the session and creates a new one.  A session closed by the compositor, or a
    restarted portal, is rebound automatically with exponential backoff.

    A dedicated bus connection is used so that ``org.freedesktop.host.portal.Registry.Register`` (which
    ties this unsandboxed process to ``app_id`` and must precede every other portal call) is always first.
    ``address`` overrides the bus address (tests); ``parent_window`` is an optional portal window
    identifier (``x11:<xid hex>`` / ``wayland:<handle>``) for the permission dialog.
    """

    MAX_BACKOFF_SECONDS = 30

    def __init__(self, app_id: str = APP_ID, *, name: str = "portal", address: Optional[str] = None,
                 parent_window: str = "", bus_name: str = PORTAL_BUS_NAME):
        super().__init__()
        self.name = name
        self.app_id = app_id
        self.parent_window = parent_window
        self._bus_name = bus_name
        self._address = address
        self._bus: Optional[Gio.DBusConnection] = None
        self._capability = Capability(CapabilityState.TEMPORARILY_UNAVAILABLE, "not started", name)
        self._requests: dict = {}
        self._status: dict = {}
        self._session: Optional[str] = None
        self._bound_key = None                 # signature of the request set bound in the live session
        self._generation = 0                   # bumps on every (re)bind; stale replies are ignored
        self._subs: list = []                  # persistent signal subscriptions
        self._request_subs: dict = {}          # request path -> subscription id
        self._session_sub = 0
        self._retry = 0
        self._backoff = 1
        self._counter = 0
        self._ready = False
        self._closed = False
        self._connecting = False
        self.version = 0

    # ---- lifecycle ------------------------------------------------------------------------------
    def start(self) -> None:
        """Connect to the portal (asynchronous).  Idempotent while connected or connecting."""
        self._closed = False
        if self._bus is not None or self._connecting:
            return
        try:
            address = self._address or Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            self._fail_all(CapabilityState.UNSUPPORTED, f"no D-Bus session bus: {exc.message}")
            return
        flags = (Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                 | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION)
        self._connecting = True
        Gio.DBusConnection.new_for_address(address, flags, None, None, self._on_connected)

    def _on_connected(self, _source, result) -> None:
        self._connecting = False
        try:
            bus = Gio.DBusConnection.new_for_address_finish(result)
        except GLib.Error as exc:
            self._fail_all(CapabilityState.UNSUPPORTED, f"no D-Bus session bus: {exc.message}")
            return
        if self._closed:
            bus.close(None, None)
            return
        self._bus = bus
        bus.set_exit_on_close(False)
        self._subs.append(bus.signal_subscribe(
            "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged", "/org/freedesktop/DBus",
            self._bus_name, Gio.DBusSignalFlags.NONE, self._on_owner_changed))
        for member, handler in (("Activated", self._on_activated), ("Deactivated", self._on_deactivated),
                                ("ShortcutsChanged", self._on_shortcuts_changed)):
            self._subs.append(bus.signal_subscribe(self._bus_name, PORTAL_IFACE, member, PORTAL_PATH, None,
                                                   Gio.DBusSignalFlags.NONE, handler))
        self._register()

    def _call(self, path: str, iface: str, method: str, params: Optional[GLib.Variant], callback) -> None:
        def done(bus, result):
            try:
                reply = bus.call_finish(result)
            except GLib.Error as exc:
                callback(None, exc)
                return
            callback(reply, None)
        self._bus.call(self._bus_name, path, iface, method, params, None, Gio.DBusCallFlags.NONE, 15000,
                       None, done)

    def _register(self) -> None:
        """Associate this connection with the application ID, then probe the interface version."""
        def registered(_reply, _error):       # failure is fine: old portals have no Registry
            self._probe()
        self._call(PORTAL_REGISTRY_PATH, PORTAL_REGISTRY_IFACE, "Register",
                   GLib.Variant("(sa{sv})", (self.app_id, {})), registered)

    def _probe(self) -> None:
        def probed(reply, error):
            if self._closed:
                return
            if error is not None:
                self._ready = False
                self._fail_all(CapabilityState.UNSUPPORTED,
                               "this desktop's portal has no GlobalShortcuts interface")
                return
            self.version = int(reply.unpack()[0])
            self._ready = True
            self._backoff = 1
            self._capability = Capability(CapabilityState.AVAILABLE,
                                          f"GlobalShortcuts portal version {self.version}", self.name)
            if self._requests:
                self._rebind()
            self._changed()
        self._call(PORTAL_PATH, "org.freedesktop.DBus.Properties", "Get",
                   GLib.Variant("(ss)", (PORTAL_IFACE, "version")), probed)

    def close(self) -> None:
        self._closed = True
        self._generation += 1
        if self._retry:
            GLib.source_remove(self._retry)
            self._retry = 0
        if self._bus is not None:
            self._close_session()
            for sub in self._subs + list(self._request_subs.values()):
                self._bus.signal_unsubscribe(sub)
            self._subs, self._request_subs = [], {}
            try:
                self._bus.flush_sync(None)
                self._bus.close_sync(None)
            except GLib.Error:
                pass
            self._bus = None
        self._ready = False
        self._requests, self._status = {}, {}
        self._capability = Capability(CapabilityState.TEMPORARILY_UNAVAILABLE, "stopped", self.name)

    def capability(self) -> Capability:
        return self._capability

    def status(self) -> dict:
        return dict(self._status)

    def _set_capability(self, state: CapabilityState, detail: str) -> None:
        capability = Capability(state, detail, self.name)
        if capability != self._capability:
            self._capability = capability
            self._changed()

    def _fail_all(self, state: CapabilityState, detail: str) -> None:
        self._status = {cid: BindingStatus(cid, req.accelerator, self.name, state, detail)
                        for cid, req in self._requests.items()}
        self._capability = Capability(state, detail, self.name)
        self._changed()

    # ---- binding --------------------------------------------------------------------------------
    @staticmethod
    def _signature(requests: dict) -> tuple:
        return tuple(sorted((cid, req.accelerator.to_portal(), req.title) for cid, req in requests.items()))

    def bind(self, requests: dict) -> dict:
        requests = dict(requests)
        unchanged = self._signature(requests) == self._bound_key and self._session is not None
        self._requests = requests
        if unchanged:
            return self.status()
        state = self._capability.state
        if state is CapabilityState.UNSUPPORTED:
            self._status = {cid: BindingStatus(cid, req.accelerator, self.name, state, self._capability.detail)
                            for cid, req in requests.items()}
            return self.status()
        self._status = {cid: BindingStatus(cid, req.accelerator, self.name,
                                           CapabilityState.USER_ACTION_REQUIRED,
                                           "waiting for the desktop's shortcut dialog")
                        for cid, req in requests.items()}
        if self._ready:
            self._rebind()
        return self.status()

    def _token(self) -> str:
        self._counter += 1
        return f"poe2mt_{os.getpid()}_{self._counter}"

    def _request_path(self, token: str) -> str:
        sender = self._bus.get_unique_name()[1:].replace(".", "_")
        return f"{PORTAL_PATH}/request/{sender}/{token}"

    def _await_response(self, path: str, callback) -> None:
        def on_response(_bus, _sender, object_path, _iface, _signal, params):
            sub = self._request_subs.pop(object_path, None)
            if sub:
                self._bus.signal_unsubscribe(sub)
            code, results = params.unpack()
            callback(int(code), results)
        self._request_subs[path] = self._bus.signal_subscribe(
            self._bus_name, PORTAL_REQUEST_IFACE, "Response", path, None, Gio.DBusSignalFlags.NONE,
            on_response)

    def _drop_request(self, path: str) -> None:
        sub = self._request_subs.pop(path, None)
        if sub and self._bus is not None:
            self._bus.signal_unsubscribe(sub)

    def _close_session(self) -> None:
        if self._session_sub and self._bus is not None:
            self._bus.signal_unsubscribe(self._session_sub)
        self._session_sub = 0
        if self._session and self._bus is not None:
            self._bus.call(self._bus_name, self._session, PORTAL_SESSION_IFACE, "Close", None, None,
                           Gio.DBusCallFlags.NONE, 5000, None, None)
        self._session = None
        self._bound_key = None

    def _rebind(self) -> None:
        """Close any session and bind the current request set in a fresh one."""
        if self._bus is None or self._closed:
            return
        self._generation += 1
        generation = self._generation
        self._close_session()
        requests = dict(self._requests)
        if not requests:
            self._status = {}
            self._changed()
            return
        token = self._token()
        path = self._request_path(token)

        def created(code: int, results: dict) -> None:
            if generation != self._generation:
                return
            handle = results.get("session_handle")
            if code != 0 or not handle:
                self._bind_failed(code, "the portal refused to create a shortcut session")
                return
            self._session = str(handle)
            self._session_sub = self._bus.signal_subscribe(
                self._bus_name, PORTAL_SESSION_IFACE, "Closed", self._session, None,
                Gio.DBusSignalFlags.NONE, self._on_session_closed)
            self._bind_shortcuts(generation, requests)

        def called(_reply, error) -> None:
            if error is not None and generation == self._generation:
                self._drop_request(path)
                self._call_failed(error)
        self._await_response(path, created)
        options = {"handle_token": GLib.Variant("s", token),
                   "session_handle_token": GLib.Variant("s", self._token())}
        self._call(PORTAL_PATH, PORTAL_IFACE, "CreateSession", GLib.Variant("(a{sv})", (options,)), called)

    def _bind_shortcuts(self, generation: int, requests: dict) -> None:
        token = self._token()
        path = self._request_path(token)
        shortcuts = [(cid, {"description": GLib.Variant("s", req.title or cid),
                            "preferred_trigger": GLib.Variant("s", req.accelerator.to_portal())})
                     for cid, req in sorted(requests.items())]

        def bound(code: int, results: dict) -> None:
            if generation != self._generation:
                return
            if code != 0:
                self._bind_failed(code, "the shortcut request was not approved")
                return
            self._bound_key = self._signature(requests)
            self._backoff = 1
            granted = {cid: info for cid, info in results.get("shortcuts", [])}
            self._apply_granted(requests, granted)

        def called(_reply, error) -> None:
            if error is not None and generation == self._generation:
                self._drop_request(path)
                self._call_failed(error)
        self._await_response(path, bound)
        params = GLib.Variant("(oa(sa{sv})sa{sv})", (self._session, shortcuts, self.parent_window,
                                                      {"handle_token": GLib.Variant("s", token)}))
        self._call(PORTAL_PATH, PORTAL_IFACE, "BindShortcuts", params, called)

    def _apply_granted(self, requests: dict, granted: dict) -> None:
        status = {}
        for cid, req in requests.items():
            if cid in granted:
                trigger = str(granted[cid].get("trigger_description", "") or "")
                status[cid] = BindingStatus(cid, req.accelerator, self.name, CapabilityState.AVAILABLE,
                                            "bound through the desktop portal",
                                            trigger or req.accelerator.label())
            else:
                status[cid] = BindingStatus(cid, req.accelerator, self.name, CapabilityState.DENIED,
                                            "not assigned in the desktop's shortcut dialog")
        self._status = status
        self._capability = Capability(CapabilityState.AVAILABLE,
                                      f"GlobalShortcuts portal version {self.version}", self.name)
        self._changed()

    def _bind_failed(self, code: int, detail: str) -> None:
        # Response codes: 1 = the user cancelled the interaction, 2 = ended some other way.
        if code == 1:
            detail = "the shortcut request was cancelled in the desktop dialog"
        self._close_session()
        self._status = {cid: BindingStatus(cid, req.accelerator, self.name, CapabilityState.DENIED, detail)
                        for cid, req in self._requests.items()}
        self._capability = Capability(CapabilityState.DENIED, detail, self.name)
        self._changed()

    def _call_failed(self, error: GLib.Error) -> None:
        remote = _remote_error_name(error)
        if remote.rsplit(".", 1)[-1] in ("UnknownMethod", "UnknownInterface", "UnknownObject", "ServiceUnknown",
                                         "NameHasNoOwner"):
            self._ready = False
            self._fail_all(CapabilityState.UNSUPPORTED, "this desktop's portal has no GlobalShortcuts interface")
            return
        self._session = None
        self._bound_key = None
        self._fail_all(CapabilityState.TEMPORARILY_UNAVAILABLE,
                       f"portal call failed: {remote or error.message}")
        self._schedule_rebind()

    def _schedule_rebind(self) -> None:
        if self._retry or self._closed:
            return
        delay = self._backoff
        self._backoff = min(self._backoff * 2, self.MAX_BACKOFF_SECONDS)

        def retry() -> bool:
            self._retry = 0
            if not self._closed and self._bus is not None:
                if self._ready:
                    self._rebind()
                else:
                    self._probe()
            return GLib.SOURCE_REMOVE
        self._retry = GLib.timeout_add(int(delay * 1000), retry)

    def configure(self, parent_window: str = "", activation_token: str = "") -> bool:
        """Ask the desktop to show its shortcut configuration UI (interface version 2).  False if not possible."""
        if self._bus is None or not self._session or self.version < 2:
            return False
        options = {"activation_token": GLib.Variant("s", activation_token)} if activation_token else {}
        self._bus.call(self._bus_name, PORTAL_PATH, PORTAL_IFACE, "ConfigureShortcuts",
                       GLib.Variant("(osa{sv})", (self._session, parent_window or self.parent_window, options)),
                       None, Gio.DBusCallFlags.NONE, 15000, None, None)
        return True

    # ---- signals --------------------------------------------------------------------------------
    def _on_activated(self, _bus, _sender, _path, _iface, _signal, params) -> None:
        self._signal(params, PHASE_PRESSED)

    def _on_deactivated(self, _bus, _sender, _path, _iface, _signal, params) -> None:
        self._signal(params, PHASE_RELEASED)

    def _signal(self, params: GLib.Variant, phase: str) -> None:
        session, command_id, timestamp, options = params.unpack()
        if session != self._session or command_id not in self._requests:
            return
        status = self._status.get(command_id)
        if status is None or not status.ok:
            return
        self._emit(command_id, phase, timestamp, options.get("activation_token"))

    def _on_shortcuts_changed(self, _bus, _sender, _path, _iface, _signal, params) -> None:
        session, shortcuts = params.unpack()
        if session == self._session:
            self._apply_granted(self._requests, {cid: info for cid, info in shortcuts})

    def _on_session_closed(self, _bus, _sender, path, _iface, _signal, _params) -> None:
        if path != self._session:
            return
        if self._session_sub:
            self._bus.signal_unsubscribe(self._session_sub)
            self._session_sub = 0
        self._session = None
        self._bound_key = None
        self._generation += 1
        self._fail_all(CapabilityState.TEMPORARILY_UNAVAILABLE,
                       "the desktop closed the shortcut session; rebinding")
        self._schedule_rebind()

    def _on_owner_changed(self, _bus, _sender, _path, _iface, _signal, params) -> None:
        _name, _old, new = params.unpack()
        self._session = None
        self._bound_key = None
        self._generation += 1
        if self._session_sub:
            self._bus.signal_unsubscribe(self._session_sub)
            self._session_sub = 0
        if not new:
            self._ready = False
            self._fail_all(CapabilityState.TEMPORARILY_UNAVAILABLE, "the desktop portal service stopped")
        elif not self._closed:
            self._register()                  # a restarted portal forgot our application ID and session


# --------------------------------------------------------------------------------------------------
# Desktop-configured shortcut fallback + single-instance entry point
# --------------------------------------------------------------------------------------------------
def command_line_for(command_id: str, app_id: str = APP_ID) -> list:
    """argv a desktop shortcut should run to trigger a command in the running MultiTool."""
    return ["gapplication", "action", app_id, COMMAND_ACTION, f'"{command_id}"']       # GVariant text string


def install_command_action(app: Gio.Application, manager: "HotkeyManager") -> Gio.SimpleAction:
    """Add the ``command`` action (string parameter = command ID) to the single-instance application.

    After this, ``gapplication action local.poe2.Multitool command '"price.check"'`` — or any process
    calling ``remote_activate("price.check")`` — runs the command in the primary instance.
    """
    action = Gio.SimpleAction.new(COMMAND_ACTION, GLib.VariantType.new("s"))

    def activated(_action, parameter) -> None:
        command_id = parameter.get_string()
        if not manager.activate(command_id, source="cli"):
            log.warning("ignored unknown command %r from the command line", command_id)
    action.connect("activate", activated)
    app.add_action(action)
    return action


def remote_activate(command_id: str, app_id: str = APP_ID, timeout_ms: int = 2000) -> bool:
    """Trigger a command in the already-running primary instance over D-Bus.  Blocking; for helper
    processes and CLIs, not for the GTK thread.  Returns False when no instance answers."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(app_id, "/" + app_id.replace(".", "/"), "org.freedesktop.Application",
                      "ActivateAction",
                      GLib.Variant("(sava{sv})", (COMMAND_ACTION, [GLib.Variant("s", command_id)], {})),
                      None, Gio.DBusCallFlags.NO_AUTO_START, timeout_ms, None)
        return True
    except GLib.Error:
        return False


class DesktopShortcutBackend(HotkeyBackend):
    """Nothing can be registered programmatically: tell the user what to bind in their desktop settings.

    Every binding is reported as *user action required* with the exact command line.  The dashboard and
    ``HotkeyManager.activate`` keep working regardless.
    """

    def __init__(self, app_id: str = APP_ID, *, name: str = "desktop"):
        super().__init__()
        self.name = name
        self.app_id = app_id
        self._status: dict = {}

    def capability(self) -> Capability:
        return Capability(CapabilityState.USER_ACTION_REQUIRED,
                          "add custom shortcuts in your desktop's keyboard settings", self.name)

    def command_line(self, command_id: str) -> str:
        return shlex.join(command_line_for(command_id, self.app_id))

    def bind(self, requests: dict) -> dict:
        self._status = {
            cid: BindingStatus(cid, req.accelerator, self.name, CapabilityState.USER_ACTION_REQUIRED,
                               f"In your desktop's keyboard settings, bind {req.accelerator.label()} to: "
                               f"{self.command_line(cid)}", req.accelerator.label())
            for cid, req in requests.items()}
        return self.status()

    def status(self) -> dict:
        return dict(self._status)

    def close(self) -> None:
        self._status = {}


def default_backends(app_id: str = APP_ID, environ: Optional[dict] = None) -> list:
    """Backends for this session, best first.

    * Wayland session: portal, then XGrabKey on XWayland (fires while the game — an XWayland client under
      Proton — is focused), then the desktop-shortcut fallback.
    * X11 session: XGrabKey, then the fallback.
    """
    env = os.environ if environ is None else environ
    backends: list = []
    if env.get("WAYLAND_DISPLAY"):
        backends.append(PortalBackend(app_id))
    if env.get("DISPLAY"):
        backends.append(X11GrabBackend(env.get("DISPLAY")))
    backends.append(DesktopShortcutBackend(app_id))
    return backends


# --------------------------------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------------------------------
class HotkeyManager:
    """Binds every SCOPE_GLOBAL command through the first backend that accepts it and fans activations
    out to handlers on the GLib main loop.

    A backend *claims* a command unless it reports DENIED or UNSUPPORTED for it; unclaimed commands fall
    through to the next backend, ending at the desktop-shortcut instructions.  Registry changes rebind
    automatically.  ``activate()`` is the same entry point for dashboard buttons and the CLI action.
    """

    def __init__(self, registry: CommandRegistry, backends: Optional[Iterable[HotkeyBackend]] = None, *,
                 command_enabled=lambda command: True):
        self.command_enabled = command_enabled
        self.registry = registry
        self._backends: list = list(backends) if backends is not None else default_backends()
        self._handlers: list = []           # (command_id or None, phase or None, callback)
        self._status_listeners: list = []
        self._given: dict = {}              # backend -> signature of the last request set handed to it
        self._started = False
        self._suspended = False
        self._unsubscribe = None
        self._rebind_idle = 0
        self._notify_idle = 0
        self._cascading = False
        self._cascade_again = False

    # ---- lifecycle ------------------------------------------------------------------------------
    @property
    def backends(self) -> list:
        return list(self._backends)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._unsubscribe = self.registry.subscribe(lambda _ids: self.rebind())
        for backend in self._backends:
            self._wire(backend)
            backend.start()
        self._cascade()

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        for source in ("_rebind_idle", "_notify_idle"):
            if getattr(self, source):
                GLib.source_remove(getattr(self, source))
                setattr(self, source, 0)
        for backend in self._backends:
            backend.on_activation = backend.on_change = None
            backend.close()
        self._given.clear()

    def _wire(self, backend: HotkeyBackend) -> None:
        backend.on_activation = self._dispatch
        backend.on_change = self._backend_changed

    def add_backend(self, backend: HotkeyBackend, index: Optional[int] = None) -> HotkeyBackend:
        self._backends.insert(len(self._backends) if index is None else index, backend)
        if self._started:
            self._wire(backend)
            backend.start()
            self._cascade()
        return backend

    def remove_backend(self, backend: HotkeyBackend) -> None:
        if backend in self._backends:
            self._backends.remove(backend)
            self._given.pop(backend, None)
            backend.on_activation = backend.on_change = None
            backend.close()
            if self._started:
                self._cascade()

    def attach_display(self, display_name: str) -> X11GrabBackend:
        """Also grab every global shortcut on another X display (a nested Gamescope session)."""
        for backend in self._backends:
            if isinstance(backend, X11GrabBackend) and backend.additive and backend.display_name == display_name:
                return backend
        backend = X11GrabBackend(display_name, name=f"x11{display_name}", additive=True, focus_gating=False)
        return self.add_backend(backend, 0)

    def detach_display(self, display_name: str) -> None:
        for backend in list(self._backends):
            if isinstance(backend, X11GrabBackend) and backend.additive and backend.display_name == display_name:
                self.remove_backend(backend)

    def suspend(self) -> None:
        """Release every binding (while a settings page records a new shortcut)."""
        if not self._suspended:
            self._suspended = True
            self._cascade()

    def resume(self) -> None:
        if self._suspended:
            self._suspended = False
            self._cascade()

    @property
    def suspended(self) -> bool:
        return self._suspended

    # ---- binding --------------------------------------------------------------------------------
    def _requests(self) -> dict:
        if self._suspended:
            return {}
        requests = {}
        for command in self.registry.commands(SCOPE_GLOBAL):
            accel = self.registry.binding(command.id)
            if accel is not None and self.command_enabled(command):
                requests[command.id] = BindRequest(command.id, accel, command.title, command.when)
        return requests

    def rebind(self) -> None:
        """Re-read the registry and rebind (coalesced to one pass per main-loop iteration)."""
        if not self._started or self._rebind_idle:
            return

        def run() -> bool:
            self._rebind_idle = 0
            if self._started:
                self._cascade()
            return GLib.SOURCE_REMOVE
        self._rebind_idle = GLib.idle_add(run)

    def rebind_now(self) -> None:
        if self._rebind_idle:
            GLib.source_remove(self._rebind_idle)
            self._rebind_idle = 0
        if self._started:
            self._cascade()

    def _cascade(self) -> None:
        """Hand requests down the backend chain.  A backend that reports a change synchronously from
        inside ``bind`` does not recurse: the pass is simply repeated (bounded)."""
        if self._cascading:
            self._cascade_again = True
            return
        self._cascading = True
        try:
            for _attempt in range(5):
                self._cascade_again = False
                self._cascade_once()
                if not self._cascade_again:
                    break
        finally:
            self._cascading = False

    def _cascade_once(self) -> None:
        remaining = self._requests()
        everything = dict(remaining)
        for backend in self._backends:
            given = everything if backend.additive else remaining
            signature = tuple(sorted((cid, req.accelerator.to_text(), req.title, req.when)
                                     for cid, req in given.items()))
            if self._given.get(backend) != signature:
                self._given[backend] = signature
                statuses = backend.bind(dict(given))
            else:
                statuses = backend.status()
            if backend.additive:
                continue
            remaining = {cid: req for cid, req in remaining.items()
                         if cid not in statuses or statuses[cid].state in (CapabilityState.DENIED,
                                                                           CapabilityState.UNSUPPORTED)}
        self._record_grants()
        self._notify()

    def _backend_changed(self, _backend: HotkeyBackend) -> None:
        if self._started:
            self._cascade()

    def _record_grants(self) -> None:
        for cid, status in self.status().items():
            if status.ok and status.trigger and status.backend != "dashboard":
                self.registry.record_grant(cid, status.backend, status.trigger)

    # ---- state ----------------------------------------------------------------------------------
    def status(self) -> dict:
        """``{command_id: BindingStatus}`` for every global command: the claiming backend's view."""
        result: dict = {}
        wanted = self._requests()
        for backend in self._backends:
            if backend.additive:
                continue
            for cid, status in backend.status().items():
                if cid not in wanted:
                    continue
                current = result.get(cid)
                if current is None or current.state in (CapabilityState.DENIED, CapabilityState.UNSUPPORTED):
                    # keep the first refusal's reason visible when only the fallback picked it up
                    if current is not None and status.state is CapabilityState.USER_ACTION_REQUIRED:
                        reason = current.detail[:1].upper() + current.detail[1:]
                        status = replace(status, detail=f"{reason} ({current.backend}). {status.detail}")
                    result[cid] = status
        for command in self.registry.commands(SCOPE_GLOBAL):
            if command.id not in result:
                accel = self.registry.binding(command.id)
                if accel is None:
                    detail = "no shortcut assigned"
                elif self._suspended:
                    detail = "shortcuts are paused"
                else:
                    detail = "no shortcut backend is running"
                result[command.id] = BindingStatus(command.id, accel, "", CapabilityState.TEMPORARILY_UNAVAILABLE
                                                   if accel is not None else CapabilityState.UNSUPPORTED, detail)
        return result

    def extra_status(self) -> dict:
        """``{backend name: {command_id: BindingStatus}}`` for additive backends (attached game displays)."""
        return {backend.name: backend.status() for backend in self._backends if backend.additive}

    def capabilities(self) -> dict:
        """``{backend name: Capability}`` in priority order."""
        return {backend.name: backend.capability() for backend in self._backends}

    def capability(self) -> Capability:
        """One overall verdict for the header indicator ("Hotkeys enabled")."""
        statuses = [s for s in self.status().values() if s.accelerator is not None]
        if self._suspended:
            return Capability(CapabilityState.TEMPORARILY_UNAVAILABLE, "shortcuts are paused", "")
        if not statuses:
            return Capability(CapabilityState.UNSUPPORTED, "no shortcuts are assigned", "")
        working = [s for s in statuses if s.ok]
        if len(working) == len(statuses):
            return Capability(CapabilityState.AVAILABLE, f"{len(working)} global shortcuts active",
                              working[0].backend)
        if working:
            return Capability(CapabilityState.AVAILABLE,
                              f"{len(working)} of {len(statuses)} global shortcuts active", working[0].backend)
        order = (CapabilityState.USER_ACTION_REQUIRED, CapabilityState.TEMPORARILY_UNAVAILABLE,
                 CapabilityState.DENIED, CapabilityState.UNSUPPORTED)
        worst = min(statuses, key=lambda s: order.index(s.state))
        return Capability(worst.state, worst.detail, worst.backend)

    @property
    def keymap(self) -> Optional[X11Keymap]:
        """Keymap of the first connected X11 backend, for ``registry.label(id, manager.keymap)``."""
        for backend in self._backends:
            if isinstance(backend, X11GrabBackend) and backend.keymap is not None:
                return backend.keymap
        return None

    def subscribe_status(self, callback: Callable[[], None]) -> Callable[[], None]:
        """``callback()`` on the main loop after binding states or capabilities change."""
        self._status_listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self._status_listeners:
                self._status_listeners.remove(callback)
        return unsubscribe

    def _notify(self) -> None:
        if self._notify_idle or not self._status_listeners:
            return

        def run() -> bool:
            self._notify_idle = 0
            for callback in list(self._status_listeners):
                callback()
            return GLib.SOURCE_REMOVE
        self._notify_idle = GLib.idle_add(run)

    # ---- activation -----------------------------------------------------------------------------
    def connect(self, command_id: Optional[str], handler: Callable[[Activation], None],
                phase: Optional[str] = PHASE_PRESSED) -> Callable[[], None]:
        """Call ``handler(activation)`` when a command fires.

        ``command_id=None`` receives every command; ``phase=None`` receives presses and releases
        (hold/release commands).  Returns a disconnect function.
        """
        if command_id is not None:
            self.registry.get(command_id)               # KeyError for an unknown id: fail at wiring time
        if phase not in (None, PHASE_PRESSED, PHASE_RELEASED):
            raise ValueError(f"unknown phase {phase!r}")
        if not callable(handler):
            raise TypeError("handler must be callable")
        entry = (command_id, phase, handler)
        self._handlers.append(entry)

        def disconnect() -> None:
            if entry in self._handlers:
                self._handlers.remove(entry)
        return disconnect

    def activate(self, command_id: str, source: str = "dashboard", phase: str = PHASE_PRESSED) -> bool:
        """Trigger a command without a key press (dashboard button, wheel sector, CLI).  Thread-safe.

        Returns False for an unknown command ID (nothing is dispatched)."""
        if command_id not in self.registry:
            return False
        self._dispatch(Activation(command_id, phase, source, int(time.monotonic() * 1000)))
        return True

    def _dispatch(self, activation: Activation) -> None:
        if threading.current_thread() is not threading.main_thread():
            GLib.idle_add(lambda: self._deliver(activation) and False)
            return
        self._deliver(activation)

    def _deliver(self, activation: Activation) -> bool:
        if not self.command_enabled(self.registry.get(activation.command_id)):
            return False
        for command_id, phase, handler in list(self._handlers):
            if command_id not in (None, activation.command_id):
                continue
            if phase not in (None, activation.phase):
                continue
            try:
                handler(activation)
            except Exception:                  # one faulty tool must not break every other shortcut
                log.exception("handler for %s failed", activation.command_id)
        return False


# --------------------------------------------------------------------------------------------------
# Window-local (SCOPE_APP) shortcuts — GTK is imported lazily so this module stays GTK-free
# --------------------------------------------------------------------------------------------------
def accelerator_from_gdk(keyval: int, state: int) -> Optional[Accelerator]:
    """Accelerator for a Gtk.EventControllerKey ``key-pressed`` (keyval, state); None for bare modifiers."""
    import gi
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk
    from core.commands import AcceleratorError, _MODIFIER_KEYSYMS, _canonical_key
    name = Gdk.keyval_name(Gdk.keyval_to_lower(keyval))
    if not name or name in _MODIFIER_KEYSYMS or name.startswith("ISO_"):
        return None
    mods = set()
    for flag, mod in ((Gdk.ModifierType.CONTROL_MASK, "ctrl"), (Gdk.ModifierType.SHIFT_MASK, "shift"),
                      (Gdk.ModifierType.ALT_MASK, "alt"), (Gdk.ModifierType.SUPER_MASK, "super")):
        if state & flag:
            mods.add(mod)
    try:
        return Accelerator(_canonical_key(name), frozenset(mods))
    except AcceleratorError:
        return None


def attach_local_shortcuts(widget, registry: CommandRegistry, dispatch: Callable[[str], bool],
                           command_ids: Optional[Iterable[str]] = None):
    """Route SCOPE_APP shortcuts typed inside ``widget`` (usually a window) to ``dispatch(command_id)``.

    ``dispatch`` returns True when it handled the command (the key press is then consumed).  Bindings are
    looked up at key time, so rebinding in settings takes effect immediately.  Returns the controller.
    """
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    from core.commands import SCOPE_APP
    allowed = set(command_ids) if command_ids is not None else None
    controller = Gtk.EventControllerKey()
    controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

    def pressed(_controller, keyval, _keycode, state) -> bool:
        accel = accelerator_from_gdk(keyval, state)
        if accel is None:
            return False
        command = registry.match(accel, SCOPE_APP)
        if command is None or (allowed is not None and command.id not in allowed):
            return False
        return bool(dispatch(command.id))
    controller.connect("key-pressed", pressed)
    widget.add_controller(controller)
    return controller


# --------------------------------------------------------------------------------------------------
# Command line: python3 -m core.hotkeys price.check
# --------------------------------------------------------------------------------------------------
def main(argv: Optional[list] = None) -> int:
    """Trigger a command in the running MultiTool (an alternative to ``gapplication action``).

    ``python3 -m core.hotkeys <command-id>`` exits 0 when the running instance accepted it, 1 when no
    instance answered, 2 for usage errors.  ``--list`` prints the known command IDs and bindings.
    """
    import sys
    from core.commands import registry as shared_registry
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--list"]:
        reg = shared_registry()
        for command in reg.commands():
            print(f"{command.id:20} {reg.label(command.id):16} {command.title}")
        return 0
    if len(args) != 1 or args[0].startswith("-"):
        print("usage: python3 -m core.hotkeys <command-id> | --list", file=sys.stderr)
        return 2
    if args[0] not in shared_registry():
        print(f"unknown command {args[0]!r} (see --list)", file=sys.stderr)
        return 2
    if remote_activate(args[0]):
        return 0
    print("OpenExile is not running", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
