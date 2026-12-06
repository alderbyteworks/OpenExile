"""Overlay windows: geometry, state machines, focus return and the GTK 4 panel helper (PLT-02, spec 8.2).

The top half is pure Python (no GTK, no X): rectangles, monitor identity, anchored placement with
re-clamp, the passive/interactive overlay state machine, the wheel lifecycle
(Hidden -> Open -> Highlighted -> Dispatched -> Hidden) and the placement store.  It is unit-tested
without a display.

The bottom half talks to the desktop and imports GTK / python-xlib lazily, so ``import core.overlay``
never needs a display:

* ``OverlayPanel``    transparent, undecorated, always-on-top GTK 4 window; click-through via an empty
                      input region; temporary interactive mode with Escape back to passive; opacity,
                      pin and compact states; position persisted as anchor + monitor identity + offset.
* ``OverlayManager``  named panels, hide-all, monitor hot-plug re-clamp.
* ``FocusReturn``     remember the game window and pointer, give them back (xdotool).
* ``HelperProcess``   seam for the GTK 3 + gtk-layer-shell helper that Wayland needs (see
                      ``wheel_overlay.py``): GTK 4 cannot place an always-on-top surface on Wayland itself.

See docs/dev/input.md.
"""
from __future__ import annotations

import math
import os
import re
import subprocess
import threading
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from core.commands import (MODE_HOLD, MODE_TOGGLE, Capability, CapabilityState, config_dir, read_json,
                           write_json_atomic)

__all__ = [
    "Rect", "MonitorInfo", "Placement", "ResolvedPlacement", "ANCHORS", "clamp_rect", "anchor_point",
    "match_monitor", "monitor_for_rect", "resolve_placement", "placement_from_rect", "PlacementStore",
    "OverlayMode", "OverlayState", "WheelState", "WheelLifecycle", "sector_at", "FocusReturn",
    "FocusSnapshot", "find_game_window", "window_geometry", "display_backend", "layer_shell_available",
    "overlay_capability", "HelperProcess", "launch_layer_shell_helper", "OverlayPanel", "OverlayManager",
    "monitors_from_gdk", "GAME_WINDOW_CLASS", "GAME_WINDOW_TITLE",
]

GAME_WINDOW_CLASS = "steam_app_2694490"     # WM_CLASS Proton gives Path of Exile 2 (Steam app 2694490)
GAME_WINDOW_TITLE = "Path of Exile 2"


# ==================================================================================================
# Pure geometry
# ==================================================================================================
@dataclass(frozen=True)
class Rect:
    """Integer rectangle in logical (application) pixels of the global desktop."""
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    @property
    def center(self) -> tuple:
        return (self.x + self.width / 2, self.y + self.height / 2)

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.right and self.y <= y < self.bottom

    def intersection_area(self, other: "Rect") -> int:
        width = min(self.right, other.right) - max(self.x, other.x)
        height = min(self.bottom, other.bottom) - max(self.y, other.y)
        return max(0, width) * max(0, height)

    def inset(self, margin: int) -> "Rect":
        margin = max(0, min(margin, self.width // 2, self.height // 2))
        return Rect(self.x + margin, self.y + margin, self.width - 2 * margin, self.height - 2 * margin)


@dataclass(frozen=True)
class MonitorInfo:
    """One output.  ``identity`` survives reboots and cable swaps better than an index does."""
    connector: str
    geometry: Rect
    manufacturer: str = ""
    model: str = ""
    scale: float = 1.0
    primary: bool = False

    @property
    def identity(self) -> str:
        return f"{self.manufacturer}|{self.model}|{self.connector}"


ANCHORS = ("top-left", "top", "top-right", "left", "center", "right", "bottom-left", "bottom",
           "bottom-right")


def _anchor_fraction(anchor: str) -> tuple:
    if anchor not in ANCHORS:
        raise ValueError(f"unknown anchor {anchor!r}")
    fx = 0.0 if "left" in anchor else 1.0 if "right" in anchor else 0.5
    fy = 0.0 if "top" in anchor else 1.0 if "bottom" in anchor else 0.5
    return fx, fy


def anchor_point(rect: Rect, anchor: str) -> tuple:
    """The anchor's point on a rectangle (``top-right`` -> its top-right corner)."""
    fx, fy = _anchor_fraction(anchor)
    return (rect.x + rect.width * fx, rect.y + rect.height * fy)


def clamp_rect(rect: Rect, bounds: Rect, margin: int = 0) -> Rect:
    """Move (and only if unavoidable shrink) ``rect`` so it lies fully inside ``bounds``."""
    area = bounds.inset(margin) if margin else bounds
    width = max(0, min(rect.width, area.width))
    height = max(0, min(rect.height, area.height))
    x = min(max(rect.x, area.x), area.right - width)
    y = min(max(rect.y, area.y), area.bottom - height)
    return Rect(x, y, width, height)


@dataclass(frozen=True)
class Placement:
    """Where a panel lives: an anchor on a named monitor plus a logical offset and size.

    ``dx``/``dy`` run from the monitor's anchor point to the panel's same anchor point (right/down
    positive), so a panel docked 24 px inside the top-right corner is ``("top-right", -24, 24)`` on any
    resolution.  ``width``/``height`` of 0 mean "the panel's natural size".
    """
    anchor: str = "top-right"
    monitor: str = ""              # MonitorInfo.identity; "" = primary / game monitor
    dx: int = 0
    dy: int = 0
    width: int = 0
    height: int = 0

    def __post_init__(self):
        _anchor_fraction(self.anchor)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict, default: Optional["Placement"] = None) -> "Placement":
        base = default or cls()
        try:
            return cls(anchor=str(data.get("anchor", base.anchor)), monitor=str(data.get("monitor", base.monitor)),
                       dx=int(data.get("dx", base.dx)), dy=int(data.get("dy", base.dy)),
                       width=max(0, int(data.get("width", base.width))),
                       height=max(0, int(data.get("height", base.height))))
        except (TypeError, ValueError, AttributeError, OverflowError):   # OverflowError: JSON "Infinity"
            return base


@dataclass(frozen=True)
class ResolvedPlacement:
    rect: Rect
    monitor: MonitorInfo
    relocated: bool        # the saved monitor is gone; the panel was moved to another one
    clamped: bool          # the saved position did not fit and was pulled back on screen


def match_monitor(identity: str, monitors: Sequence[MonitorInfo]) -> Optional[MonitorInfo]:
    """Find a saved monitor: exact identity, else same make+model on another port, else same port."""
    if not identity:
        return None
    for monitor in monitors:
        if monitor.identity == identity:
            return monitor
    parts = (identity.split("|") + ["", "", ""])[:3]
    manufacturer, model, connector = parts
    if manufacturer or model:
        same = [m for m in monitors if (m.manufacturer, m.model) == (manufacturer, model)]
        if len(same) == 1:
            return same[0]
        return None            # a different screen now sits on that port: do not pretend it is the same
    for monitor in monitors:
        if connector and monitor.connector == connector:
            return monitor
    return None


def monitor_for_rect(rect: Rect, monitors: Sequence[MonitorInfo]) -> Optional[MonitorInfo]:
    """The monitor showing most of ``rect`` (e.g. the game window), else the nearest one."""
    if not monitors:
        return None
    best = max(monitors, key=lambda m: m.geometry.intersection_area(rect))
    if best.geometry.intersection_area(rect) > 0:
        return best
    cx, cy = rect.center
    return min(monitors, key=lambda m: math.hypot(m.geometry.center[0] - cx, m.geometry.center[1] - cy))


def _fallback_monitor(monitors: Sequence[MonitorInfo], prefer: Optional[MonitorInfo]) -> MonitorInfo:
    if prefer is not None:
        found = match_monitor(prefer.identity, monitors)
        if found is not None:
            return found
    return next((m for m in monitors if m.primary), monitors[0])


def resolve_placement(placement: Placement, monitors: Sequence[MonitorInfo], natural_size: tuple = (0, 0),
                      prefer: Optional[MonitorInfo] = None, margin: int = 0) -> ResolvedPlacement:
    """Turn a saved placement into a concrete on-screen rectangle.

    When the saved monitor has disappeared the panel keeps its anchor and offset on ``prefer`` (the game
    monitor) or the primary monitor, and is re-clamped so it is fully visible.  Raises ValueError when
    there are no monitors at all.
    """
    if not monitors:
        raise ValueError("no monitors")
    monitor = match_monitor(placement.monitor, monitors)
    relocated = bool(placement.monitor) and monitor is None
    if monitor is None:
        monitor = _fallback_monitor(monitors, prefer)
    width = placement.width or int(natural_size[0])
    height = placement.height or int(natural_size[1])
    fx, fy = _anchor_fraction(placement.anchor)
    ax, ay = anchor_point(monitor.geometry, placement.anchor)
    wanted = Rect(int(round(ax + placement.dx - width * fx)), int(round(ay + placement.dy - height * fy)),
                  width, height)
    rect = clamp_rect(wanted, monitor.geometry, margin)
    return ResolvedPlacement(rect, monitor, relocated, rect != wanted)


def placement_from_rect(rect: Rect, monitors: Sequence[MonitorInfo], keep_size: bool = True) -> Placement:
    """Describe a rectangle (after the user dragged a panel) as the nearest anchor on its monitor."""
    monitor = monitor_for_rect(rect, monitors)
    if monitor is None:
        raise ValueError("no monitors")
    best = None
    for anchor in ANCHORS:
        mx, my = anchor_point(monitor.geometry, anchor)
        px, py = anchor_point(rect, anchor)
        distance = math.hypot(px - mx, py - my)
        if best is None or distance < best[0] - 1e-9:
            best = (distance, anchor, int(round(px - mx)), int(round(py - my)))
    _distance, anchor, dx, dy = best
    return Placement(anchor, monitor.identity, dx, dy, rect.width if keep_size else 0,
                     rect.height if keep_size else 0)


# ==================================================================================================
# Persistence (tiny JSON file under XDG config, with a seam for core.storage settings)
# ==================================================================================================
class PlacementStore:
    """Per-panel saved state: ``{name: {"placement": {...}, "opacity": 0.9, "pinned": false, ...}}``.

    Default file: ``$XDG_CONFIG_HOME/poe2-multitool/overlays.json``.  To keep it in ``core.storage``
    settings instead pass ``loader``/``saver`` callables (``lambda: settings.get_dict("overlays")``,
    ``lambda d: settings.set("overlays", d)``).
    """

    def __init__(self, path: "Path | str | None" = None, *, loader: Optional[Callable[[], dict]] = None,
                 saver: Optional[Callable[[dict], None]] = None):
        self.path = Path(path) if path else config_dir() / "overlays.json"
        self._loader, self._saver = loader, saver
        self._data: Optional[dict] = None
        self.last_error: Optional[str] = None        # why the last write failed (None = written)

    def _load(self) -> dict:
        if self._data is None:
            try:
                data = self._loader() if self._loader else read_json(self.path)
            except Exception:
                data = {}
            panels = data.get("panels") if isinstance(data, dict) else None
            self._data = {k: dict(v) for k, v in panels.items() if isinstance(v, dict)} \
                if isinstance(panels, dict) else {}
        return self._data

    def get(self, name: str) -> dict:
        return dict(self._load().get(name, {}))

    def update(self, name: str, **values) -> None:
        """Merge values into a panel's record and write through (failures are swallowed: a read-only
        config dir must not break the overlay)."""
        data = self._load()
        record = dict(data.get(name, {}))
        record.update(values)
        if data.get(name) == record:
            return
        data[name] = record
        payload = {"version": 1, "panels": data}
        try:
            if self._saver:
                self._saver(payload)
            else:
                write_json_atomic(self.path, payload)
            self.last_error = None
        except Exception as exc:                    # full disk, read-only config, a settings backend error
            self.last_error = f"overlay settings could not be saved: {exc}"

    def placement(self, name: str, default: Optional[Placement] = None) -> Placement:
        record = self.get(name).get("placement")
        base = default or Placement()
        return Placement.from_dict(record, base) if isinstance(record, dict) else base

    def opacity(self, name: str, default: float = 1.0) -> float:
        """Saved opacity clamped to 0.1 - 1.0; ``default`` when missing or not a number."""
        return _clamp_opacity(self.get(name).get("opacity", default), default)

    def flag(self, name: str, key: str, default: bool = False) -> bool:
        """A saved boolean (``pinned``, ``compact``); anything but a real JSON true/false is ``default``."""
        value = self.get(name).get(key, default)
        return value if isinstance(value, bool) else default

    def names(self) -> list:
        return sorted(self._load())


def _clamp_opacity(value, default: float = 1.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if not math.isfinite(number):
        number = default
    return min(1.0, max(0.1, number))


# ==================================================================================================
# Overlay state machine (pure)
# ==================================================================================================
class OverlayMode(str, Enum):
    HIDDEN = "hidden"
    PASSIVE = "passive"            # visible; never takes keyboard focus; clicks pass through if click_through
    INTERACTIVE = "interactive"    # temporarily takes pointer + keyboard (editing a note, dragging)


class OverlayState:
    """Visibility / input ownership of one overlay panel.

    Hidden -> Passive (show) -> Interactive (enter_interactive) -> Passive (Escape) -> Hidden (hide).
    A pinned panel survives ``hide()`` unless forced, and Escape never hides it.
    ``on_change(old_mode, new_mode, reason)`` fires after every mode change.
    """

    def __init__(self, *, click_through: bool = True, pinned: bool = False, compact: bool = False,
                 escape_hides: bool = False, on_change: Optional[Callable] = None):
        self.mode = OverlayMode.HIDDEN
        self.click_through = click_through
        self.pinned = pinned
        self.compact = compact
        self.escape_hides = escape_hides
        self.on_change = on_change

    @property
    def visible(self) -> bool:
        return self.mode is not OverlayMode.HIDDEN

    @property
    def interactive(self) -> bool:
        return self.mode is OverlayMode.INTERACTIVE

    @property
    def passes_input(self) -> bool:
        """True when every pointer event must reach the game (empty input region)."""
        return self.mode is OverlayMode.PASSIVE and self.click_through

    def _set(self, mode: OverlayMode, reason: str) -> bool:
        if mode is self.mode:
            return False
        old, self.mode = self.mode, mode
        if self.on_change:
            self.on_change(old, mode, reason)
        return True

    def show(self, interactive: bool = False, reason: str = "show") -> bool:
        return self._set(OverlayMode.INTERACTIVE if interactive else OverlayMode.PASSIVE, reason)

    def hide(self, force: bool = False, reason: str = "hide") -> bool:
        """Hide.  A pinned panel only hides with ``force=True`` (the user closed it explicitly)."""
        if self.pinned and not force:
            if self.mode is OverlayMode.INTERACTIVE:
                self._set(OverlayMode.PASSIVE, reason)
            return False
        return self._set(OverlayMode.HIDDEN, reason)

    def toggle(self) -> bool:
        return self.hide(force=True, reason="toggle") if self.visible else self.show(reason="toggle")

    def enter_interactive(self, reason: str = "edit") -> bool:
        return self._set(OverlayMode.INTERACTIVE, reason)

    def leave_interactive(self, reason: str = "done") -> bool:
        if self.mode is OverlayMode.INTERACTIVE:
            return self._set(OverlayMode.PASSIVE, reason)
        return False

    def escape(self) -> bool:
        """Escape: interactive -> passive; passive -> hidden only if ``escape_hides`` and not pinned."""
        if self.mode is OverlayMode.INTERACTIVE:
            return self._set(OverlayMode.PASSIVE, "escape")
        if self.mode is OverlayMode.PASSIVE and self.escape_hides and not self.pinned:
            return self._set(OverlayMode.HIDDEN, "escape")
        return False

    def focus_lost(self) -> bool:
        """The panel lost keyboard focus while interactive: fall back to passive."""
        return self.leave_interactive("focus-lost")


# ==================================================================================================
# Wheel lifecycle (pure)
# ==================================================================================================
class WheelState(str, Enum):
    HIDDEN = "hidden"
    OPEN = "open"
    HIGHLIGHTED = "highlighted"
    DISPATCHED = "dispatched"


def sector_at(x: float, y: float, cx: float, cy: float, count: int, inner_radius: float,
              outer_radius: Optional[float] = None, start_turn: float = 0.0) -> Optional[int]:
    """Which of ``count`` equal sectors the point is in, or None inside the dead zone / outside the ring.

    Angles are resolved with atan2 around the actual wheel centre ``(cx, cy)``.  Sector 0 starts at twelve
    o'clock (plus ``start_turn`` turns clockwise) and indices increase clockwise, matching ``radial.hit``.
    """
    if count <= 0:
        return None
    if not all(math.isfinite(value) for value in (x, y, cx, cy)):
        return None
    dx, dy = x - cx, y - cy
    radius = math.hypot(dx, dy)
    if radius < inner_radius or (outer_radius is not None and radius > outer_radius):
        return None
    turn = ((math.atan2(dx, -dy) / math.tau) - start_turn) % 1.0
    return min(int(turn * count), count - 1)


class WheelLifecycle:
    """Hidden -> Open -> Highlighted -> Dispatched -> Hidden, dispatching exactly once per activation.

    Feed it events; it calls ``on_dispatch(sector)`` at most once between two HIDDEN states and
    ``on_state(old, new, reason)`` on every transition.  Cancel paths (Escape, focus loss, game exit, the
    trigger pressed again in toggle mode, release or click on the empty centre) return to HIDDEN without
    dispatching and report the reason through ``on_cancel(reason)``.

    mode       MODE_TOGGLE: trigger press opens, a click/Enter selects, a second trigger press cancels.
               MODE_HOLD:   trigger press opens, releasing the trigger selects the highlighted sector.
    available  optional predicate; an unavailable sector can be highlighted but never dispatched.
    auto_hide  False keeps the DISPATCHED state until ``finish()`` (to play a closing animation).
    """

    CANCEL_REASONS = ("escape", "focus-lost", "game-exit", "empty-selection", "trigger", "cancel")

    def __init__(self, on_dispatch: Callable[[object], None], *, mode: str = MODE_TOGGLE,
                 on_state: Optional[Callable] = None, on_cancel: Optional[Callable[[str], None]] = None,
                 available: Optional[Callable[[object], bool]] = None, auto_hide: bool = True):
        if mode not in (MODE_TOGGLE, MODE_HOLD):
            raise ValueError(f"unknown mode {mode!r}")
        self.mode = mode
        self.state = WheelState.HIDDEN
        self.sector: object = None
        self.activations = 0             # how many times the wheel has been opened
        self.dispatches = 0              # how many of those ended in a dispatch
        self.last_cancel: Optional[str] = None
        self._on_dispatch = on_dispatch
        self._on_state = on_state
        self._on_cancel = on_cancel
        self._available = available
        self._auto_hide = auto_hide

    # ---- helpers -----------------------------------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return self.state in (WheelState.OPEN, WheelState.HIGHLIGHTED)

    def _go(self, state: WheelState, reason: str) -> None:
        old, self.state = self.state, state
        if self._on_state and old is not state:
            self._on_state(old, state, reason)

    def _can_dispatch(self, sector: object) -> bool:
        return sector is not None and (self._available is None or bool(self._available(sector)))

    # ---- events ------------------------------------------------------------------------------------
    def open(self, reason: str = "open") -> bool:
        if self.state is not WheelState.HIDDEN:
            return False
        self.sector = None
        self.last_cancel = None
        self.activations += 1
        self._go(WheelState.OPEN, reason)
        return True

    def trigger_pressed(self) -> None:
        """The wheel shortcut went down (autorepeat presses in hold mode are ignored)."""
        if self.state is WheelState.HIDDEN:
            self.open("trigger")
        elif self.is_open and self.mode == MODE_TOGGLE:
            self.cancel("trigger")

    def trigger_released(self) -> None:
        """The wheel shortcut came up: in hold mode this selects (or cancels on the empty centre)."""
        if self.mode == MODE_HOLD and self.is_open:
            self.select()

    def hover(self, sector: object) -> None:
        """Pointer or arrow keys moved to a sector (None = dead zone / outside)."""
        if not self.is_open:
            return
        self.sector = sector
        target = WheelState.HIGHLIGHTED if sector is not None else WheelState.OPEN
        if target is not self.state:
            self._go(target, "hover")

    def select(self, sector: object = None) -> bool:
        """Click / Enter / hold-release.  Uses the highlighted sector when none is given.

        Returns True when a sector was dispatched.  An empty selection cancels; an unavailable sector
        is ignored and the wheel stays open.
        """
        if not self.is_open:
            return False
        chosen = self.sector if sector is None else sector
        if chosen is None:
            self.cancel("empty-selection")
            return False
        if not self._can_dispatch(chosen):
            if self.mode == MODE_HOLD:
                self.cancel("empty-selection")       # nothing sensible to keep holding for
            return False
        self.sector = chosen
        self._go(WheelState.DISPATCHED, "select")
        self.dispatches += 1
        try:
            self._on_dispatch(chosen)
        finally:
            if self._auto_hide:
                self.finish()
        return True

    def finish(self) -> None:
        """DISPATCHED -> HIDDEN (automatic unless ``auto_hide=False``)."""
        if self.state is WheelState.DISPATCHED:
            self._go(WheelState.HIDDEN, "dispatched")

    def cancel(self, reason: str = "cancel") -> bool:
        """Close without dispatching.  Returns True when an open wheel was cancelled.  Ignored while
        DISPATCHED (the closing animation of ``auto_hide=False`` runs until ``finish()``)."""
        if not self.is_open:
            return False
        self.sector = None
        self.last_cancel = reason
        self._go(WheelState.HIDDEN, reason)
        if self._on_cancel:
            self._on_cancel(reason)
        return True

    def escape(self) -> bool:
        return self.cancel("escape")

    def focus_lost(self) -> bool:
        return self.cancel("focus-lost")

    def game_exited(self) -> bool:
        """The game closed: cancel an open wheel, and also end a pending DISPATCHED closing animation
        (nobody may be left to call ``finish()``).  True only when an open wheel was cancelled."""
        if self.state is WheelState.DISPATCHED:
            self._go(WheelState.HIDDEN, "game-exit")
            return False
        return self.cancel("game-exit")


# ==================================================================================================
# Focus return (xdotool)
# ==================================================================================================
def _run(argv: Sequence[str], timeout: float = 0.6) -> Optional[str]:
    """Run a short helper command; stdout on success, None on any failure."""
    try:
        done = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                              text=True, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _spawn(argv: Sequence[str]) -> bool:
    """Start a helper command without waiting for it (reaped on a daemon thread)."""
    try:
        process = subprocess.Popen(list(argv), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    threading.Thread(target=process.wait, daemon=True).start()
    return True


def _env_prefix(display: Optional[str]) -> list:
    return ["env", f"DISPLAY={display}"] if display else []


@dataclass(frozen=True)
class FocusSnapshot:
    window: Optional[int]          # X window id that had focus
    pointer: Optional[tuple]       # (x, y) in root coordinates
    via: str = "activate"          # "activate" (EWMH window manager) or "focus" (bare X server / Gamescope)


class FocusReturn:
    """Remember who had focus (and where the pointer was) before an overlay took input; give it back.

    Uses ``xdotool`` (works for X11 and for XWayland clients such as the Proton game window).
    ``remember()`` runs one short xdotool call (a few milliseconds); ``restore()`` never blocks.
    ``runner``/``spawner`` are injectable for tests.  ``display`` targets another X display (Gamescope).
    """

    def __init__(self, display: Optional[str] = None, *, runner: Callable = _run, spawner: Callable = _spawn):
        self.display = display
        self._run, self._spawn = runner, spawner
        self.snapshot: Optional[FocusSnapshot] = None
        self.ignore: set = set()       # X window ids that are never worth returning to (our own panels)
        self.last_external: Optional[FocusSnapshot] = None   # most recent focus holder that was not ours

    @staticmethod
    def parse(output: str) -> tuple:
        """``(window, (x, y))`` from ``xdotool getmouselocation --shell getactivewindow`` output
        (``X=..``/``Y=..`` lines, then the focused window id on a line of its own)."""
        window, values = None, {}
        for line in (output or "").splitlines():
            line = line.strip()
            if line.isdigit() and window is None:
                window = int(line)
            elif "=" in line:
                key, _, value = line.partition("=")
                if value.lstrip("-").isdigit():
                    values[key] = int(value)
        pointer = (values["X"], values["Y"]) if "X" in values and "Y" in values else None
        return window, pointer

    def _query(self, exclude: Iterable[int] = ()) -> tuple:
        """``(external FocusSnapshot or None, pointer or None)`` for the current focus holder."""
        prefix = _env_prefix(self.display)
        skip = self.ignore | set(exclude)
        for query, via in (("getactivewindow", "activate"), ("getwindowfocus", "focus")):
            output = self._run(prefix + ["xdotool", "getmouselocation", "--shell", query])
            if output is None:
                continue
            window, pointer = self.parse(output)
            if window in skip or window in (None, 0, 1):
                return None, pointer
            return FocusSnapshot(window, pointer, via), pointer
        return None, None

    def observe(self, exclude: Iterable[int] = ()) -> Optional[FocusSnapshot]:
        """Note who has focus right now without arming ``restore()`` (called when a passive panel maps)."""
        found, _pointer = self._query(exclude)
        if found is not None:
            self.last_external = found
        return found

    def remember(self, exclude: Iterable[int] = ()) -> Optional[FocusSnapshot]:
        """Record the focused window and pointer for ``restore()``.

        Windows in ``exclude`` or ``self.ignore`` (our own panels) are never recorded: when one of them
        already has focus (the user clicked a passive panel), the last external window seen by
        ``observe()``/``remember()`` is used instead, so focus still returns to the game."""
        found, pointer = self._query(exclude)
        if found is not None:
            self.last_external = found
            self.snapshot = found
        elif self.snapshot is None and self.last_external is not None:
            self.snapshot = FocusSnapshot(self.last_external.window, pointer or self.last_external.pointer,
                                          self.last_external.via)
        elif self.snapshot is None and pointer is not None:
            self.snapshot = FocusSnapshot(None, pointer)
        return self.snapshot

    def restore(self, pointer: bool = False, clear: bool = True) -> bool:
        """Give focus back to the remembered window (and optionally put the pointer back)."""
        snapshot = self.snapshot
        if snapshot is None:
            return False
        if clear:
            self.snapshot = None
        prefix = _env_prefix(self.display)
        command = list(prefix) + ["xdotool"]
        if snapshot.window:
            command += ["windowactivate" if snapshot.via == "activate" else "windowfocus", str(snapshot.window)]
        if pointer and snapshot.pointer:
            command += ["mousemove", str(snapshot.pointer[0]), str(snapshot.pointer[1])]
        if len(command) == len(prefix) + 1:
            return False
        return bool(self._spawn(command))

    def focus(self, window: int) -> bool:
        """Activate an arbitrary X window (used to raise our own panel inside a game session)."""
        return bool(self._spawn(_env_prefix(self.display) + ["xdotool", "windowactivate", str(int(window))]))


def find_game_window(display: Optional[str] = None, runner: Optional[Callable] = None) -> Optional[int]:
    """X window id of Path of Exile 2, or None.  Blocking (xdotool search): call it off the GTK thread."""
    prefix = _env_prefix(display)
    runner = runner or (lambda argv: _run(argv, 3.0))
    for args in (["search", "--class", GAME_WINDOW_CLASS], ["search", "--name", f"^{GAME_WINDOW_TITLE}$"]):
        output = runner(prefix + ["xdotool"] + args)
        ids = [int(line) for line in (output or "").split() if line.isdigit()]
        if ids:
            return ids[-1]
    return None


def window_geometry(window: int, display: Optional[str] = None, runner: Callable = _run) -> Optional[Rect]:
    """Root-relative rectangle of an X window in device pixels (xdotool getwindowgeometry --shell)."""
    output = runner(_env_prefix(display) + ["xdotool", "getwindowgeometry", "--shell", str(int(window))])
    values = dict(re.findall(r"^(X|Y|WIDTH|HEIGHT)=(-?\d+)$", output or "", re.MULTILINE))
    if len(values) != 4:
        return None
    return Rect(int(values["X"]), int(values["Y"]), int(values["WIDTH"]), int(values["HEIGHT"]))


# ==================================================================================================
# Platform probing and the Wayland helper seam
# ==================================================================================================
def display_backend(environ: Optional[dict] = None) -> str:
    """``"x11"``, ``"wayland"`` or ``"none"`` — the backend GTK will use in this process."""
    env = os.environ if environ is None else environ
    forced = (env.get("GDK_BACKEND") or "").split(",")[0].strip()
    if forced in ("x11", "wayland"):
        return forced
    if env.get("WAYLAND_DISPLAY"):
        return "wayland"
    return "x11" if env.get("DISPLAY") else "none"


def layer_shell_available() -> bool:
    """True when the GtkLayerShell (GTK 3) typelib is installed, without loading GTK 3 into this process."""
    try:
        import gi
        return bool(gi.Repository.get_default().enumerate_versions("GtkLayerShell"))
    except Exception:
        return False


def overlay_capability(environ: Optional[dict] = None, layer_shell: Optional[bool] = None) -> Capability:
    """Can this session show a real above-game overlay, and through which mechanism?

    * X11 (and XWayland via ``GDK_BACKEND=x11``): ``OverlayPanel`` works directly.
    * Wayland with wlr-layer-shell (KDE Plasma, Sway, Hyprland ...): only through the GTK 3 +
      gtk-layer-shell helper process (``HelperProcess`` / ``wheel_overlay.py``).
    * GNOME on Wayland has no layer-shell protocol: panels are ordinary windows (reduced functionality).
    """
    env = os.environ if environ is None else environ
    backend = display_backend(env)
    if backend == "none":
        return Capability(CapabilityState.UNSUPPORTED, "no display", "")
    if backend == "x11":
        if env.get("WAYLAND_DISPLAY"):
            return Capability(CapabilityState.AVAILABLE,
                              "XWayland panel: stays above X11 windows such as the game, not above native "
                              "Wayland windows", "x11")
        return Capability(CapabilityState.AVAILABLE, "X11 panel above the game with click-through", "x11")
    desktop = (env.get("XDG_CURRENT_DESKTOP") or "").lower()
    if "gnome" in desktop:
        return Capability(CapabilityState.UNSUPPORTED,
                          "GNOME on Wayland has no layer-shell protocol: panels open as ordinary windows "
                          "(reduced functionality). Run OpenExile with GDK_BACKEND=x11 or the game in Gamescope.",
                          "toplevel")
    if layer_shell_available() if layer_shell is None else layer_shell:
        return Capability(CapabilityState.AVAILABLE,
                          "Wayland overlay through the gtk-layer-shell helper process", "layer-shell-helper")
    return Capability(CapabilityState.USER_ACTION_REQUIRED,
                      "install gtk-layer-shell (gir1.2-gtklayershell-0.1) for Wayland overlays; until then "
                      "panels open as ordinary windows (reduced functionality)", "toplevel")


class HelperProcess:
    """A child process that owns a surface this process cannot create (GTK 3 layer-shell on Wayland).

    The helper prints newline-terminated results on stdout (``wheel_overlay.py`` prints the chosen
    destination key).  ``on_line(text)`` and ``on_exit(returncode)`` run on the GLib main loop.
    ``send(text)`` writes a line to the helper's stdin for helpers that take live updates.
    """

    def __init__(self, argv: Sequence[str], *, env: Optional[dict] = None,
                 on_line: Optional[Callable[[str], None]] = None,
                 on_exit: Optional[Callable[[int], None]] = None):
        self.argv = [str(part) for part in argv]
        self.env = dict(env) if env is not None else None
        self.on_line, self.on_exit = on_line, on_exit
        self.process: Optional[subprocess.Popen] = None
        self.lines: list = []
        self.returncode: Optional[int] = None
        self._buffer = b""
        self._watch = 0

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self) -> bool:
        """Launch the helper.  False (and ``on_exit(127)``) when it cannot be started."""
        from gi.repository import GLib
        if self.running:
            return True
        try:
            self.process = subprocess.Popen(self.argv, env=self.env, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE)
        except OSError:
            self.process = None
            self.returncode = 127
            if self.on_exit:
                self.on_exit(127)
            return False
        self.returncode = None
        self._buffer = b""
        os.set_blocking(self.process.stdout.fileno(), False)
        self._watch = GLib.io_add_watch(self.process.stdout.fileno(), GLib.PRIORITY_DEFAULT,
                                        GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._on_output)
        return True

    def _on_output(self, fd, _condition) -> bool:
        from gi.repository import GLib
        closed = False
        try:
            chunk = os.read(fd, 65536)
            closed = chunk == b""
        except BlockingIOError:
            chunk = b""
        except OSError:
            chunk, closed = b"", True
        self._buffer += chunk
        while b"\n" in self._buffer:
            line, _, self._buffer = self._buffer.partition(b"\n")
            self._line(line)
        if not closed:
            return GLib.SOURCE_CONTINUE
        if self._buffer:
            self._line(self._buffer)
            self._buffer = b""
        self._watch = 0
        self._finish()
        return GLib.SOURCE_REMOVE

    def _line(self, raw: bytes) -> None:
        text = raw.decode("utf-8", "replace").rstrip("\r")
        self.lines.append(text)
        if self.on_line:
            self.on_line(text)

    def _finish(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        try:
            self.returncode = process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            self.returncode = process.wait()
        for stream in (process.stdin, process.stdout):
            try:
                stream.close()
            except OSError:
                pass
        if self.on_exit:
            self.on_exit(self.returncode)

    def send(self, text: str) -> bool:
        if not self.running:
            return False
        try:
            self.process.stdin.write((text + "\n").encode("utf-8"))
            self.process.stdin.flush()
            return True
        except OSError:
            return False

    def terminate(self) -> None:
        """Ask the helper to exit; ``on_exit`` still fires from the main loop."""
        if self.running:
            self.process.terminate()


def launch_layer_shell_helper(script: "str | Path", args: Sequence[str] = (), *,
                              on_line: Optional[Callable[[str], None]] = None,
                              on_exit: Optional[Callable[[int], None]] = None,
                              python: Optional[str] = None) -> Optional[HelperProcess]:
    """Start a GTK 3 + gtk-layer-shell helper script on the Wayland compositor.

    Returns None when the session cannot host one (``overlay_capability()`` says why); the caller then
    falls back to an ordinary window and labels it reduced functionality.
    """
    import sys
    if not os.environ.get("WAYLAND_DISPLAY") or not layer_shell_available():
        return None
    helper = HelperProcess([python or sys.executable, str(script), *args],
                           env=dict(os.environ, GDK_BACKEND="wayland"), on_line=on_line, on_exit=on_exit)
    return helper if helper.start() else None


# ==================================================================================================
# GTK 4 panel (lazy GTK / Xlib imports below this line)
# ==================================================================================================
def _gtk():
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GLib, Gtk
    return Gtk, Gdk, GLib


def monitors_from_gdk(display=None) -> list:
    """Current monitors as ``MonitorInfo`` (logical pixels).  The first monitor is treated as primary."""
    _Gtk, Gdk, _GLib = _gtk()
    display = display or Gdk.Display.get_default()
    result = []
    if display is None:
        return result
    monitors = display.get_monitors()
    for index in range(monitors.get_n_items()):
        monitor = monitors.get_item(index)
        geometry = monitor.get_geometry()
        scale = monitor.get_scale() if hasattr(monitor, "get_scale") else monitor.get_scale_factor()
        result.append(MonitorInfo(connector=monitor.get_connector() or f"monitor-{index}",
                                  geometry=Rect(geometry.x, geometry.y, geometry.width, geometry.height),
                                  manufacturer=monitor.get_manufacturer() or "",
                                  model=monitor.get_model() or "", scale=float(scale), primary=index == 0))
    return result


OVERLAY_CSS = """
window.poe-overlay { background: transparent; box-shadow: none; border: none; }
window.poe-overlay .poe-overlay-body {
  background-color: rgba(18, 20, 22, 0.88); color: #e4ded1;
  border: 1px solid #49453f; border-radius: 8px; padding: 10px 12px;
}
window.poe-overlay.interactive .poe-overlay-body { border-color: #d0a96d; box-shadow: 0 0 0 1px rgba(208,169,109,.45); }
window.poe-overlay.compact .poe-overlay-body { padding: 4px 8px; border-radius: 5px; }
window.poe-overlay.pinned .poe-overlay-body { border-style: solid; border-color: #8a6d3f; }
"""

_css_installed: set = set()
_x_connections: dict = {}


def _install_css(display) -> None:
    Gtk, _Gdk, _GLib = _gtk()
    if display in _css_installed:
        return
    provider = Gtk.CssProvider()
    provider.load_from_data(OVERLAY_CSS.encode())
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    _css_installed.add(display)


def _x_connection(display_name: str):
    """A python-xlib connection to the display GTK uses (one per display, opened on first use)."""
    if display_name not in _x_connections:
        from Xlib import display as xdisplay
        _x_connections[display_name] = xdisplay.Display(display_name)
    return _x_connections[display_name]


class OverlayPanel:
    """A transparent, undecorated, always-on-top panel hosting one child widget.

        panel = OverlayPanel("notes", child, app=ctx.app, default=Placement("top-right", dx=-24, dy=120))
        panel.show()                      # passive: visible, never focused, clicks reach the game
        panel.enter_interactive()         # takes pointer + keyboard; Escape returns to passive
        panel.set_opacity(0.8); panel.set_pinned(True); panel.set_compact(True)

    name            stable key for persistence
    click_through   passive mode passes every click to the game (default).  False keeps the panel
                    clickable while still not taking keyboard focus.
    window_type     "utility" (default) or "notification" (_NET_WM_WINDOW_TYPE hint)
    bypass_wm       override-redirect: the window manager never moves, decorates or focuses the panel
                    (best for HUD-style overlays; required on bare X servers for exact placement)
    store           PlacementStore (default: the shared JSON file); None disables persistence
    focus           FocusReturn shared with other panels (default: a private one)
    on_mode         callback(old_mode, new_mode, reason)

    On Wayland the panel is an ordinary top-level: click-through still works, but it cannot be positioned
    or kept above the game (see ``overlay_capability`` and ``launch_layer_shell_helper``).
    """

    def __init__(self, name: str, child=None, *, app=None, default: Optional[Placement] = None,
                 click_through: bool = True, window_type: str = "utility", bypass_wm: bool = False,
                 escape_hides: bool = False, store: "PlacementStore | None | bool" = True,
                 focus: Optional[FocusReturn] = None, on_mode: Optional[Callable] = None,
                 title: Optional[str] = None, margin: int = 0, gamescope_overlay: bool = False, display=None):
        Gtk, Gdk, GLib = _gtk()
        if window_type not in ("utility", "notification"):
            raise ValueError("window_type must be 'utility' or 'notification'")
        self.name = name
        self.window_type = window_type
        self.bypass_wm = bypass_wm
        self.margin = margin
        self.gamescope_overlay = gamescope_overlay
        self.on_mode = on_mode
        self.hint_errors: list = []
        self.prefer_monitor: Optional[MonitorInfo] = None       # e.g. the game's monitor
        self.last_resolved: Optional[ResolvedPlacement] = None
        self._store: Optional[PlacementStore] = PlacementStore() if store is True else (store or None)
        self._default = default or Placement()
        self.placement = self._store.placement(name, self._default) if self._store else self._default
        self._opacity = self._store.opacity(name) if self._store else 1.0
        self._interactive_widgets: list = []
        self._interactive_rects: list = []
        self._position: Optional[tuple] = None                   # last applied (x, y), logical pixels
        self._drag_origin: Optional[tuple] = None
        self._was_active = False
        self._keep_focus = False                                 # leave interactive without focus return
        self.state = OverlayState(click_through=click_through,
                                  pinned=self._store.flag(name, "pinned") if self._store else False,
                                  compact=self._store.flag(name, "compact") if self._store else False,
                                  escape_hides=escape_hides,
                                  on_change=self._mode_changed)
        self.focus = focus or FocusReturn(os.environ.get("DISPLAY"))
        self._guard: Optional[FocusSnapshot] = None              # who had focus when a passive panel mapped
        self._guard_timer = 0

        self.window = Gtk.Window(title=title or f"OpenExile - {name}")
        if display is not None:
            self.window.set_display(display)
        if app is not None:
            self.window.set_application(app)
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_hide_on_close(True)
        self.window.set_focus_visible(False)
        self.window.add_css_class("poe-overlay")
        self.window.add_css_class("poe-overlay-" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"))
        _install_css(self.window.get_display())
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.body.add_css_class("poe-overlay-body")
        self.window.set_child(self.body)
        if child is not None:
            self.set_child(child)
        if self.placement.width or self.placement.height:
            self.window.set_default_size(self.placement.width or -1, self.placement.height or -1)
        self.window.set_opacity(self._opacity)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.window.add_controller(keys)
        self.window.connect("realize", self._on_realize)
        self.window.connect("map", self._on_map)
        self.window.connect("close-request", self._on_close_request)
        self.window.connect("notify::is-active", self._on_active_changed)
        self._monitors_handler = 0
        self._monitor_list = self.window.get_display().get_monitors()
        self._monitors_handler = self._monitor_list.connect("items-changed", lambda *_: self.reclamp())
        self._sync_classes()

    # ---- content -----------------------------------------------------------------------------------
    def set_child(self, child) -> None:
        current = self.body.get_first_child()
        while current is not None:
            following = current.get_next_sibling()
            self.body.remove(current)
            current = following
        if child is not None:
            self.body.append(child)

    def add_interactive_widget(self, widget) -> None:
        """Keep this widget clickable in passive mode ("pointer input only over interactive content")."""
        if widget not in self._interactive_widgets:
            self._interactive_widgets.append(widget)
            self._apply_input_region()

    def set_interactive_rects(self, rects: Iterable[Rect]) -> None:
        """Extra clickable rectangles (window coordinates, logical pixels) in passive mode."""
        self._interactive_rects = list(rects)
        self._apply_input_region()

    # ---- state -------------------------------------------------------------------------------------
    @property
    def mode(self) -> OverlayMode:
        return self.state.mode

    @property
    def visible(self) -> bool:
        return self.state.visible

    @property
    def pinned(self) -> bool:
        return self.state.pinned

    @property
    def compact(self) -> bool:
        return self.state.compact

    @property
    def opacity(self) -> float:
        return self._opacity

    def show(self, interactive: bool = False) -> None:
        """Show passively (or interactively).  Never steals focus in passive mode."""
        if interactive and not self.state.interactive:
            self.focus.remember(exclude=self._own_xids())
        self.state.show(interactive=interactive)

    def hide(self, force: bool = True) -> bool:
        """Hide the panel.  ``force=False`` respects pinning (used by hide-all)."""
        return self.state.hide(force=force)

    def toggle(self) -> None:
        self.hide() if self.visible else self.show()

    def enter_interactive(self) -> None:
        """Take pointer and keyboard input (editing).  Escape, or ``leave_interactive()``, ends it."""
        if not self.state.interactive:
            self.focus.remember(exclude=self._own_xids())
            if not self.state.visible:
                self.state.show(interactive=True)
            else:
                self.state.enter_interactive()

    def leave_interactive(self, restore_focus: bool = True) -> None:
        """Back to passive.  Focus (not the pointer) returns to the window that had it before."""
        self._keep_focus = not restore_focus
        try:
            self.state.leave_interactive()
        finally:
            self._keep_focus = False

    def set_pinned(self, pinned: bool) -> None:
        self.state.pinned = bool(pinned)
        self._sync_classes()
        self._save(pinned=self.state.pinned)

    def set_compact(self, compact: bool) -> None:
        self.state.compact = bool(compact)
        self._sync_classes()
        self._save(compact=self.state.compact)
        self._after_layout()

    def set_opacity(self, opacity: float) -> None:
        """Whole-panel opacity, clamped to 0.1 - 1.0 (a fully invisible panel cannot be found again)."""
        self._opacity = _clamp_opacity(opacity, self._opacity)
        self.window.set_opacity(self._opacity)
        self._save(opacity=round(self._opacity, 3))

    def set_click_through(self, click_through: bool) -> None:
        self.state.click_through = bool(click_through)
        self._apply_input_region()

    # ---- placement ---------------------------------------------------------------------------------
    def set_placement(self, placement: Placement, save: bool = True) -> None:
        self.placement = placement
        if placement.width or placement.height:
            self.window.set_default_size(placement.width or -1, placement.height or -1)
        if save:
            self._save(placement=placement.to_dict())
        self.reclamp()

    def reset_placement(self) -> None:
        self.set_placement(self._default)

    def natural_size(self) -> tuple:
        Gtk, _Gdk, _GLib = _gtk()
        width, height = self.window.get_width(), self.window.get_height()
        if width <= 0 or height <= 0:
            minimum, natural = self.window.get_preferred_size()
            width, height = natural.width, natural.height
        return (self.placement.width or width, self.placement.height or height)

    def reclamp(self) -> Optional[ResolvedPlacement]:
        """Re-resolve the placement against the current monitors and move there (monitor hot-plug,
        resolution change, game moved to another screen)."""
        monitors = monitors_from_gdk(self.window.get_display())
        if not monitors:
            return None
        resolved = resolve_placement(self.placement, monitors, self.natural_size(), self.prefer_monitor,
                                     self.margin)
        self.last_resolved = resolved
        self._move(resolved.rect.x, resolved.rect.y)
        return resolved

    def move_to(self, x: int, y: int, save: bool = True) -> None:
        """Move the panel's top-left corner (logical pixels) and store it as anchor + offset."""
        width, height = self.natural_size()
        monitors = monitors_from_gdk(self.window.get_display())
        if monitors:
            rect = Rect(int(x), int(y), width, height)
            monitor = monitor_for_rect(rect, monitors)
            rect = clamp_rect(rect, monitor.geometry, self.margin)
            keep = bool(self.placement.width or self.placement.height)
            self.placement = placement_from_rect(rect, monitors, keep_size=keep)
            x, y = rect.x, rect.y
            if save:
                self._save(placement=self.placement.to_dict())
        self._move(int(x), int(y))

    def position(self) -> Optional[tuple]:
        """Current top-left corner in logical root coordinates (X11), or the last requested position."""
        xwin = self._xwindow()
        if xwin is not None:
            try:
                conn, window, scale = xwin
                point = conn.screen().root.translate_coords(window, 0, 0)
                return (int(point.x / scale), int(point.y / scale))
            except Exception as exc:
                self._note(f"position: {exc}")
        return self._position

    def attach_drag_handle(self, widget) -> None:
        """Let the user drag the panel by ``widget`` while interactive; the new spot is persisted."""
        Gtk, _Gdk, _GLib = _gtk()
        drag = Gtk.GestureDrag()

        def begin(_gesture, _x, _y):
            self._drag_origin = self.position()

        def update(_gesture, offset_x, offset_y):
            if self._drag_origin is None:
                return
            # the window moves under the pointer, so each offset is relative to the current position
            x, y = self.position() or self._drag_origin
            self.move_to(int(x + offset_x), int(y + offset_y), save=False)

        def end(_gesture, _x, _y):
            self._drag_origin = None
            self._save(placement=self.placement.to_dict())
        drag.connect("drag-begin", begin)
        drag.connect("drag-update", update)
        drag.connect("drag-end", end)
        widget.add_controller(drag)
        self.add_interactive_widget(widget)

    def destroy(self) -> None:
        _Gtk, _Gdk, GLib = _gtk()
        if self._guard_timer:
            GLib.source_remove(self._guard_timer)
            self._guard_timer = 0
        self.focus.ignore.discard(self.xid())
        if self._monitors_handler:
            self._monitor_list.disconnect(self._monitors_handler)
            self._monitors_handler = 0
        self.window.destroy()

    # ---- internals ---------------------------------------------------------------------------------
    def _save(self, **values) -> None:
        if self._store is not None:
            self._store.update(self.name, **values)

    def _note(self, message: str) -> None:
        if message not in self.hint_errors:
            self.hint_errors.append(message)

    def _sync_classes(self) -> None:
        for css, on in (("interactive", self.state.interactive), ("pinned", self.state.pinned),
                        ("compact", self.state.compact)):
            if on:
                self.window.add_css_class(css)
            else:
                self.window.remove_css_class(css)

    def _mode_changed(self, old: OverlayMode, new: OverlayMode, reason: str) -> None:
        self._sync_classes()
        if new is OverlayMode.HIDDEN:
            self.window.set_visible(False)
        else:
            if old is OverlayMode.HIDDEN:
                self._prepare_and_map(passive=new is OverlayMode.PASSIVE)
            self._apply_focus_policy()
            self._apply_input_region()
            if new is OverlayMode.INTERACTIVE:
                self._grab_focus()
        if old is OverlayMode.INTERACTIVE:
            self._was_active = False
            if reason == "focus-lost" or self._keep_focus:
                self.focus.snapshot = None       # the user moved on deliberately: do not pull focus back
            else:
                self.focus.restore()
        if self.on_mode:
            self.on_mode(old, new, reason)

    def _prepare_and_map(self, passive: bool = True) -> None:
        _Gtk, _Gdk, GLib = _gtk()
        if not self.window.get_realized():
            self.window.realize()           # creates the surface so hints can be set before mapping
        guarded = passive and not self.bypass_wm and self.xid() is not None
        if guarded:
            self._no_focus_on_map()
            self._guard = self.focus.observe(exclude=self._own_xids())
        self.window.set_visible(True)
        self._after_layout()
        if guarded and not self._guard_timer:
            def settle() -> bool:
                self._guard_timer = 0
                guard, self._guard = self._guard, None
                if guard is not None and self.state.mode is OverlayMode.PASSIVE and self.window.is_active():
                    # the window manager focused the passive panel anyway: hand focus straight back
                    verb = "windowactivate" if guard.via == "activate" else "windowfocus"
                    _spawn(_env_prefix(self.focus.display) + ["xdotool", verb, str(guard.window)])
                return GLib.SOURCE_REMOVE
            self._guard_timer = GLib.timeout_add(250, settle)

    def _no_focus_on_map(self) -> None:
        """EWMH: a _NET_WM_USER_TIME of 0 asks the window manager not to focus the window when it maps."""
        surface = self.window.get_surface()
        try:
            surface.set_user_time(0)
        except Exception as exc:
            self._note(f"user time: {exc}")

    def _after_layout(self) -> None:
        _Gtk, _Gdk, GLib = _gtk()

        def later() -> bool:
            if self.state.visible:
                self.reclamp()
                self._apply_input_region()
            return GLib.SOURCE_REMOVE
        GLib.idle_add(later)

    def _on_key(self, _controller, keyval, _keycode, _state) -> bool:
        _Gtk, Gdk, _GLib = _gtk()
        if keyval == Gdk.KEY_Escape:
            return self.state.escape()
        return False

    def _on_close_request(self, *_args) -> bool:
        self.state.hide(force=True, reason="closed")
        return True

    def _on_active_changed(self, window, _param) -> None:
        # GTK reports focus loss here.  It also fires before the window has ever been active, so only
        # react once the panel really held focus.
        if window.is_active():
            self._was_active = self.state.interactive
        elif self._was_active:
            self._was_active = False
            self.state.focus_lost()

    def _on_realize(self, _window) -> None:
        xid = self.xid()
        if xid:
            self.focus.ignore.add(xid)
        self._apply_x11_hints()
        surface = self.window.get_surface()
        if surface is not None:
            surface.connect("layout", lambda *_: self._apply_input_region())

    def _on_map(self, _window) -> None:
        self._apply_x11_state_mapped()
        self._apply_focus_policy()               # GDK rewrites WM_HINTS while mapping
        self._apply_input_region()
        self.reclamp()

    def _apply_input_region(self) -> None:
        """Empty input region = every click reaches the game; None = the whole panel takes input."""
        surface = self.window.get_surface()
        if surface is None:
            return
        try:
            import cairo
            if not self.state.passes_input:
                region = cairo.Region(cairo.RectangleInt(0, 0, max(1, surface.get_width()),
                                                         max(1, surface.get_height())))
            else:
                region = cairo.Region()
                for rect in self._passive_rects():
                    region.union(cairo.RectangleInt(rect.x, rect.y, rect.width, rect.height))
            surface.set_input_region(region)
        except Exception as exc:            # missing gi-cairo integration: the panel still works, opaque to clicks
            self._note(f"input region: {exc}")

    def _passive_rects(self) -> list:
        rects = list(self._interactive_rects)
        for widget in self._interactive_widgets:
            if not widget.get_mapped():
                continue
            ok, bounds = widget.compute_bounds(self.window)
            if ok:
                rects.append(Rect(int(math.floor(bounds.get_x())), int(math.floor(bounds.get_y())),
                                  int(math.ceil(bounds.get_width())), int(math.ceil(bounds.get_height()))))
        return rects

    def input_rectangles(self) -> Optional[list]:
        """The X server's actual input shape of the panel as ``[Rect]`` (device pixels); None off X11."""
        xwin = self._xwindow()
        if xwin is None:
            return None
        conn, window, _scale = xwin
        try:
            from Xlib.ext import shape
            reply = window.shape_get_rectangles(shape.SK.Input)
            return [Rect(r.x, r.y, r.width, r.height) for r in reply.rectangles]
        except Exception as exc:
            self._note(f"shape query: {exc}")
            return None

    # ---- X11 ---------------------------------------------------------------------------------------
    def xid(self) -> Optional[int]:
        surface = self.window.get_surface()
        if surface is not None and hasattr(surface, "get_xid"):
            return int(surface.get_xid())
        return None

    def _own_xids(self) -> list:
        xid = self.xid()
        return [xid] if xid else []

    def _xwindow(self):
        """``(xlib connection, xlib window, scale)`` for the panel, or None when not on X11 / not realized."""
        xid = self.xid()
        if not xid:
            return None
        try:
            conn = _x_connection(self.window.get_display().get_name())
            scale = max(1, int(self.window.get_surface().get_scale_factor()))
            return conn, conn.create_resource_object("window", xid), scale
        except Exception as exc:
            self._note(f"xlib: {exc}")
            return None

    def _apply_x11_hints(self) -> None:
        """Before mapping: window type, above / skip-taskbar / skip-pager / sticky, optional bypass."""
        xwin = self._xwindow()
        if xwin is None:
            return
        conn, window, _scale = xwin
        try:
            from Xlib import Xatom
            atom = conn.intern_atom
            kind = "_NET_WM_WINDOW_TYPE_" + self.window_type.upper()
            window.change_property(atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM, 32, [atom(kind)])
            window.change_property(atom("_NET_WM_STATE"), Xatom.ATOM, 32,
                                   [atom(name) for name in self._STATES])
            if self.gamescope_overlay:
                # Gamescope composites windows carrying this property above the game (as MangoApp does).
                window.change_property(atom("GAMESCOPE_EXTERNAL_OVERLAY"), Xatom.CARDINAL, 32, [1])
            if self.bypass_wm:
                window.change_attributes(override_redirect=True)
            conn.sync()
        except Exception as exc:
            self._note(f"x11 hints: {exc}")

    _STATES = ("_NET_WM_STATE_ABOVE", "_NET_WM_STATE_STICKY", "_NET_WM_STATE_SKIP_TASKBAR",
               "_NET_WM_STATE_SKIP_PAGER")

    def _apply_x11_state_mapped(self) -> None:
        """After mapping: GDK has rewritten _NET_WM_STATE, so assert it again.  A window manager wants
        client messages on the root (EWMH); without one (Gamescope, bare X) the property is set directly
        and the window is raised by hand."""
        xwin = self._xwindow()
        if xwin is None:
            return
        conn, window, _scale = xwin
        try:
            from Xlib import X, Xatom
            from Xlib.protocol import event
            atom = conn.intern_atom
            if self.bypass_wm or not self._has_window_manager(conn):
                window.change_property(atom("_NET_WM_STATE"), Xatom.ATOM, 32,
                                       [atom(name) for name in self._STATES])
                window.configure(stack_mode=X.Above)
            else:
                root = conn.screen().root
                for first, second in (self._STATES[:2], self._STATES[2:]):
                    message = event.ClientMessage(window=window, client_type=atom("_NET_WM_STATE"),
                                                  data=(32, [1, atom(first), atom(second), 1, 0]))
                    root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            conn.sync()
        except Exception as exc:
            self._note(f"x11 state: {exc}")

    def _apply_focus_policy(self) -> None:
        """Passive panels must not take keyboard focus when mapped or clicked (ICCCM "No Input" model)."""
        xwin = self._xwindow()
        if xwin is None:
            return
        conn, window, _scale = xwin
        try:
            from Xlib import Xutil
            existing = window.get_wm_hints()
            hints = dict(getattr(existing, "_data", {}) or {})
            hints["flags"] = int(hints.get("flags", 0)) | Xutil.InputHint
            hints["input"] = 1 if self.state.interactive else 0
            window.set_wm_hints(hints)
            # "No Input" focus model while passive: without WM_TAKE_FOCUS a click never focuses the panel
            take_focus = conn.intern_atom("WM_TAKE_FOCUS")
            protocols = [int(value) for value in (window.get_wm_protocols() or [])]
            if self.state.interactive and take_focus not in protocols:
                window.set_wm_protocols(protocols + [take_focus])
            elif not self.state.interactive and take_focus in protocols:
                window.set_wm_protocols([value for value in protocols if value != take_focus])
            conn.sync()
        except Exception as exc:
            self._note(f"focus policy: {exc}")

    def _grab_focus(self) -> None:
        """Interactive mode: bring the panel forward and give it the keyboard."""
        self.window.present()
        xwin = self._xwindow()
        if xwin is None:
            return
        conn, window, _scale = xwin
        try:
            from Xlib import X
            if self.bypass_wm or not self._has_window_manager(conn):
                window.configure(stack_mode=X.Above)
                window.set_input_focus(X.RevertToPointerRoot, X.CurrentTime)
                conn.sync()
            else:
                self.focus.focus(window.id)
        except Exception as exc:
            self._note(f"focus: {exc}")

    @staticmethod
    def _has_window_manager(conn) -> bool:
        try:
            from Xlib import X
            prop = conn.screen().root.get_full_property(conn.intern_atom("_NET_SUPPORTING_WM_CHECK"),
                                                        X.AnyPropertyType)
            return prop is not None and len(prop.value) > 0
        except Exception:
            return False

    def _move(self, x: int, y: int) -> None:
        self._position = (x, y)
        xwin = self._xwindow()
        if xwin is None:
            return                              # Wayland: the compositor places ordinary top-levels
        conn, window, scale = xwin
        try:
            from Xlib import Xutil
            existing = window.get_wm_normal_hints()
            hints = dict(getattr(existing, "_data", {}) or {})
            hints["flags"] = int(hints.get("flags", 0)) | Xutil.USPosition | Xutil.PPosition
            hints["x"], hints["y"] = x * scale, y * scale
            window.set_wm_normal_hints(hints)
            window.configure(x=x * scale, y=y * scale)
            conn.sync()
        except Exception as exc:
            self._note(f"move: {exc}")


class OverlayManager:
    """The set of overlay panels of one application.

        overlays = OverlayManager(app)
        notes = overlays.create("notes", notes_widget, default=Placement("top-right", dx=-24, dy=120))
        overlays.toggle("notes")
        overlays.hide_all()            # leaves pinned panels up
        overlays.game_exited()         # hides everything that is not pinned, drops interactive modes

    All panels share one ``FocusReturn`` (so two overlays never trade focus between themselves) and one
    ``PlacementStore``.
    """

    def __init__(self, app=None, *, store: "PlacementStore | None | bool" = True,
                 focus: Optional[FocusReturn] = None):
        self.app = app
        self.store: Optional[PlacementStore] = PlacementStore() if store is True else (store or None)
        self.focus = focus or FocusReturn(os.environ.get("DISPLAY"))
        self._panels: dict = {}
        self._game_rect: Optional[Rect] = None

    def create(self, name: str, child=None, **options) -> OverlayPanel:
        """Create and register a panel (``options`` as for OverlayPanel).  Names are unique."""
        if name in self._panels:
            raise ValueError(f"overlay {name!r} already exists")
        options.setdefault("app", self.app)
        options.setdefault("store", self.store if self.store is not None else False)
        options.setdefault("focus", self.focus)
        panel = OverlayPanel(name, child, **options)
        self._panels[name] = panel
        self._apply_game_monitor(panel)
        return panel

    def get(self, name: str) -> Optional[OverlayPanel]:
        return self._panels.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._panels

    def panels(self) -> list:
        return list(self._panels.values())

    def remove(self, name: str) -> None:
        panel = self._panels.pop(name, None)
        if panel is not None:
            panel.destroy()

    def show(self, name: str, interactive: bool = False) -> None:
        self._panels[name].show(interactive=interactive)

    def hide(self, name: str) -> None:
        self._panels[name].hide()

    def toggle(self, name: str) -> bool:
        """Toggle a panel; returns True when it is now visible."""
        panel = self._panels[name]
        panel.toggle()
        return panel.visible

    def hide_all(self, include_pinned: bool = False) -> None:
        for panel in self._panels.values():
            panel.hide(force=include_pinned)

    def visible(self) -> list:
        return [name for name, panel in self._panels.items() if panel.visible]

    def escape(self) -> bool:
        """Route a global Escape: the interactive panel (if any) returns to passive."""
        for panel in self._panels.values():
            if panel.state.interactive:
                panel.leave_interactive()
                return True
        return False

    def game_exited(self) -> None:
        self._game_rect = None
        for panel in self._panels.values():
            panel.prefer_monitor = None
            panel.hide(force=False)

    def set_game_rect(self, rect: Optional[Rect]) -> None:
        """Tell the panels where the game window is (logical pixels): panels without a saved monitor, or
        whose monitor vanished, follow the game's monitor."""
        self._game_rect = rect
        for panel in self._panels.values():
            self._apply_game_monitor(panel)
            if panel.visible:
                panel.reclamp()

    def _apply_game_monitor(self, panel: OverlayPanel) -> None:
        if self._game_rect is None:
            panel.prefer_monitor = None
            return
        panel.prefer_monitor = monitor_for_rect(self._game_rect, monitors_from_gdk(panel.window.get_display()))

    def reclamp(self) -> None:
        for panel in self._panels.values():
            if panel.visible:
                panel.reclamp()

    def restore_pinned(self) -> list:
        """Show every pinned panel again after a restart; returns their names."""
        shown = []
        for name, panel in self._panels.items():
            if panel.pinned and not panel.visible:
                panel.show()
                shown.append(name)
        return shown
