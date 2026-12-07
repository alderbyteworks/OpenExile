"""System clipboard access for item copies (PLT-03).

GTK-free at import time. Three ways in, all producing the same :class:`ClipboardRead` record:

* command-line backends for worker threads: ``wl-paste``/``wl-copy`` (Wayland), ``xclip`` then ``xsel``
  (X11, which is also what Wine/Proton games under XWayland write to);
* :class:`GdkClipboard`, an asynchronous wrapper around ``Gdk.Clipboard`` for code already on the GTK thread;
* :class:`MemoryBackend` for tests and for the "paste into this panel" fallback.

    from core import clipboard

    read = clipboard.read_clipboard(source="hotkey")      # blocking, call from a worker thread
    if read.kind == "item": ...                            # "item" | "empty" | "unrelated"

    watcher = clipboard.ClipboardWatcher(on_copy, dispatch=GLib.idle_add)
    watcher.start()                                        # reports every new copy, also identical ones
                                                           # where the backend can tell (see docs)

Every read carries a wall-clock timestamp, the action that caused it (``source``) and the backend name, so
a UI can say "copied 3 s ago via hotkey" and can refuse to act on a stale clipboard.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from core.item import classify_text

__all__ = [
    "ClipboardRead", "ClipboardBackend", "CommandBackend", "MemoryBackend", "GdkClipboard", "ClipboardWatcher",
    "detect_backend", "available_backends", "read_clipboard", "write_clipboard", "capture_copy", "classify_text",
    "COPY_PROMPTS",
]

_log = logging.getLogger(__name__)

#: Seconds a clipboard helper may take before it is treated as hung.
DEFAULT_TIMEOUT = 1.5

#: Short user-facing prompts per classification, for pages that wait for an item copy.
COPY_PROMPTS = {
    "empty": "Clipboard is empty. Hover an item in game and press Ctrl+C.",
    "unrelated": "Clipboard does not hold an item. Hover an item in game and press Ctrl+C.",
    "error": "Clipboard is unavailable. Paste the item text here instead.",
}


@dataclass(frozen=True)
class ClipboardRead:
    """One observation of the clipboard."""
    text: str                    #: clipboard text ("" when empty or unreadable)
    kind: str                    #: "item" | "empty" | "unrelated" | "error"
    timestamp: float             #: time.time() when the read completed
    source: str                  #: what triggered the read: "manual", "hotkey", "poll", "paste", "gtk" ...
    backend: str                 #: "wl-clipboard" | "xclip" | "xsel" | "gdk" | "memory" | "none"
    sequence: int = 0            #: watcher-local counter of reported copies (0 for one-off reads)
    error: Optional[str] = None  #: why the read failed, when kind == "error"

    @property
    def is_item(self) -> bool:
        return self.kind == "item"

    @property
    def prompt(self) -> Optional[str]:
        """Copy prompt to show, or None when an item was read."""
        return COPY_PROMPTS.get(self.kind)

    def age(self, now: Optional[float] = None) -> float:
        """Seconds since the read."""
        return max(0.0, (time.time() if now is None else now) - self.timestamp)


def _make_read(text: Optional[str], source: str, backend: str, sequence: int = 0,
               error: Optional[str] = None) -> ClipboardRead:
    text = text or ""
    kind = "error" if error else classify_text(text)
    return ClipboardRead(text=text, kind=kind, timestamp=time.time(), source=source, backend=backend,
                         sequence=sequence, error=error)


class ClipboardError(RuntimeError):
    """The backend could not be used (helper missing, timed out, no display)."""


# --------------------------------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------------------------------
class ClipboardBackend:
    """Interface of a blocking clipboard backend."""

    name = "none"

    def available(self) -> bool:
        return False

    def read(self) -> str:
        """Current clipboard text; "" when the clipboard is empty. Raises ClipboardError on failure."""
        raise ClipboardError("no clipboard backend available")

    def write(self, text: str) -> None:
        raise ClipboardError("no clipboard backend available")

    def clear(self) -> None:
        """Empty the clipboard so that a following ``read()`` returns "". Raises ClipboardError on failure."""
        self.write("")

    def change_token(self) -> Optional[Any]:
        """A value that changes whenever something is copied, even identical text; None if unsupported."""
        return None

    def close(self) -> None:
        """Release helpers started for change tracking."""


class MemoryBackend(ClipboardBackend):
    """In-process clipboard: tests, and panels that accept an explicit paste."""

    name = "memory"

    def __init__(self, text: str = ""):
        self._text = text
        self._serial = 0
        self._lock = threading.Lock()

    def available(self) -> bool:
        return True

    def read(self) -> str:
        with self._lock:
            return self._text

    def write(self, text: str) -> None:
        with self._lock:
            self._text = text
            self._serial += 1

    def change_token(self) -> int:
        with self._lock:
            return self._serial


class CommandBackend(ClipboardBackend):
    """Clipboard through command-line helpers.

    ``env`` replaces the helper's environment (used to aim at a specific display); by default the
    process environment is inherited.
    """

    name = "command"
    read_cmd: Sequence[str] = ()
    write_cmd: Sequence[str] = ()
    #: stderr fragments that mean "nothing is on the clipboard" rather than a failure
    empty_markers: Sequence[str] = ()

    def __init__(self, env: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT):
        self.env = dict(env) if env is not None else None
        self.timeout = timeout

    def _environ(self) -> Mapping[str, str]:
        return self.env if self.env is not None else os.environ

    def _which(self, program: str) -> Optional[str]:
        return shutil.which(program, path=self._environ().get("PATH"))

    def available(self) -> bool:
        return bool(self.read_cmd) and self._which(self.read_cmd[0]) is not None and self._display_present()

    def _display_present(self) -> bool:
        return True

    def read(self) -> str:
        try:
            done = subprocess.run(list(self.read_cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=self.timeout, env=self.env)
        except FileNotFoundError as exc:
            raise ClipboardError(f"{self.read_cmd[0]} is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise ClipboardError(f"{self.read_cmd[0]} timed out") from exc
        except (OSError, IndexError) as exc:                 # not executable, or a backend without a command
            raise ClipboardError(f"clipboard helper could not be started: {exc}") from exc
        if done.returncode != 0:
            message = done.stderr.decode("utf-8", "replace").strip()
            if not done.stdout and (not message or any(marker in message for marker in self.empty_markers)):
                return ""
            raise ClipboardError(message or f"{self.read_cmd[0]} exited with {done.returncode}")
        return done.stdout.decode("utf-8", "replace")

    def write(self, text: str) -> None:
        self._feed(self.write_cmd, text.encode("utf-8"))

    def _feed(self, command: Sequence[str], data: bytes) -> None:
        # The helpers fork and keep serving the selection, so their stdout/stderr must not be pipes we
        # wait on: communicate() would block until another program takes the clipboard.
        if not command:
            raise ClipboardError("no clipboard backend available")
        try:
            process = subprocess.Popen(list(command), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, env=self.env)
        except FileNotFoundError as exc:
            raise ClipboardError(f"{command[0]} is not installed") from exc
        except OSError as exc:
            raise ClipboardError(f"{command[0]} could not be started: {exc}") from exc
        try:
            process.communicate(data, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.wait()
            raise ClipboardError(f"{command[0]} timed out") from exc
        if process.returncode not in (0, None):
            raise ClipboardError(f"{command[0]} exited with {process.returncode}")


class WlClipboardBackend(CommandBackend):
    """Wayland through wl-clipboard.

    Change tracking runs ``wl-paste --watch``, which the compositor notifies on every new selection,
    including a repeated identical copy. That needs the data-control protocol (KDE Plasma, wlroots
    compositors, GNOME 47+); without it ``change_token()`` stays None and only text changes are seen.
    """

    name = "wl-clipboard"
    read_cmd = ("wl-paste", "--no-newline", "--type", "text")
    write_cmd = ("wl-copy", "--type", "text/plain;charset=utf-8")
    empty_markers = ("Nothing is copied", "No selection", "No suitable type")
    clear_cmd = ("wl-copy", "--clear")

    def __init__(self, env: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT):
        super().__init__(env, timeout)
        self._watch: Optional[subprocess.Popen] = None
        self._events = 0
        self._watch_failed = False
        self._lock = threading.Lock()           # guards _events (pump thread)
        self._state = threading.RLock()         # guards _watch: watchers sharing this backend may close() it

    def _display_present(self) -> bool:
        return bool(self._environ().get("WAYLAND_DISPLAY"))

    def clear(self) -> None:
        # wl-copy has a dedicated switch; feeding it empty input is not portable across versions
        self._feed(self.clear_cmd, b"")

    def change_token(self) -> Optional[int]:
        with self._state:
            return self._change_token()

    def _change_token(self) -> Optional[int]:
        if self._watch_failed:
            return None
        if self._watch is None:
            try:
                self._watch = subprocess.Popen(["wl-paste", "--type", "text", "--watch", "echo", "copied"],
                                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL, env=self.env)
            except OSError:
                self._watch_failed = True
                return None
            threading.Thread(target=self._pump, args=(self._watch,), name="wl-paste-watch", daemon=True).start()
            # wl-paste announces the selection that already exists right after start; let that land so
            # the caller's first token already includes it and old content is not taken for a new copy
            time.sleep(0.25)
        elif self._watch.poll() is not None:        # helper died: protocol unsupported or compositor gone
            self._watch_failed = True
            self._watch = None
            return None
        with self._lock:
            return self._events

    def _pump(self, process: subprocess.Popen) -> None:
        assert process.stdout is not None
        for _line in process.stdout:
            with self._lock:
                self._events += 1

    def close(self) -> None:
        with self._state:
            watch, self._watch = self._watch, None
        if watch is not None:
            watch.terminate()
            try:
                watch.wait(timeout=1)
            except subprocess.TimeoutExpired:
                watch.kill()
                watch.wait()


class _X11Backend(CommandBackend):
    """Shared X11 behaviour: XFixes ownership notifications as the change token (needs python-xlib)."""

    def __init__(self, env: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT):
        super().__init__(env, timeout)
        self._display = None
        self._events = 0
        self._xfixes_failed = False
        self._lock = threading.RLock()      # the Xlib connection is not thread-safe; watchers may share us

    def _display_present(self) -> bool:
        return bool(self._environ().get("DISPLAY"))

    def change_token(self) -> Optional[int]:
        with self._lock:
            if self._xfixes_failed:
                return None
            try:
                if self._display is None:
                    self._open_xfixes()
                display = self._display
                wanted = display.extension_event.SetSelectionOwnerNotify      # (event code, sub code)
                while display.pending_events():
                    event = display.next_event()
                    if (event.type, getattr(event, "sub_code", None)) == wanted:
                        self._events += 1
                return self._events
            except Exception:               # python-xlib missing, no XFixes, connection lost
                self._xfixes_failed = True
                self.close()
                return None

    def _open_xfixes(self) -> None:
        from Xlib import X, display as xdisplay           # optional dependency
        from Xlib.ext import xfixes
        conn = xdisplay.Display(self._environ().get("DISPLAY"))
        if not conn.has_extension("XFIXES"):
            conn.close()
            raise ClipboardError("XFIXES extension missing")
        conn.xfixes_query_version()
        root = conn.screen().root
        window = root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        conn.xfixes_select_selection_input(window, conn.intern_atom("CLIPBOARD"),
                                           xfixes.XFixesSetSelectionOwnerNotifyMask)
        conn.sync()
        self._display = conn

    def close(self) -> None:
        with self._lock:
            if self._display is not None:
                try:
                    self._display.close()
                except Exception:
                    pass
                self._display = None


class XclipBackend(_X11Backend):
    name = "xclip"
    read_cmd = ("xclip", "-selection", "clipboard", "-out", "-target", "UTF8_STRING")
    write_cmd = ("xclip", "-selection", "clipboard", "-in", "-target", "UTF8_STRING")
    empty_markers = ("not available", "There is no owner")   # xclip: "Error: target STRING not available"


class XselBackend(_X11Backend):
    name = "xsel"
    read_cmd = ("xsel", "--clipboard", "--output")
    write_cmd = ("xsel", "--clipboard", "--input")


def available_backends(env: Optional[Mapping[str, str]] = None) -> list[ClipboardBackend]:
    """Usable command backends for this session, best first.

    On Wayland the native clipboard comes first; the X11 helpers follow because XWayland mirrors the
    same clipboard and they still work when the compositor lacks data-control.
    """
    environ = env if env is not None else os.environ
    order: list[ClipboardBackend] = []
    if environ.get("WAYLAND_DISPLAY"):
        order.append(WlClipboardBackend(env))
    if environ.get("DISPLAY"):
        order.extend((XclipBackend(env), XselBackend(env)))
    return [backend for backend in order if backend.available()]


def detect_backend(env: Optional[Mapping[str, str]] = None) -> Optional[ClipboardBackend]:
    """Best command backend for this session, or None when no helper/display is present."""
    found = available_backends(env)
    return found[0] if found else None


_default_backend: Optional[ClipboardBackend] = None
_default_lock = threading.Lock()


def _resolve(backend: Optional[ClipboardBackend]) -> Optional[ClipboardBackend]:
    global _default_backend
    if backend is not None:
        return backend
    with _default_lock:
        if _default_backend is None:
            _default_backend = detect_backend()
        return _default_backend


def read_clipboard(source: str = "manual", backend: Optional[ClipboardBackend] = None) -> ClipboardRead:
    """Read the clipboard once. Blocking (spawns a helper): call it from a worker thread, not GTK's.

    Never raises: failures come back as ``kind == "error"`` with ``error`` set, so the caller can show
    the paste fallback.
    """
    chosen = _resolve(backend)
    if chosen is None:
        return _make_read("", source, "none", error="no clipboard helper found (install wl-clipboard or xclip)")
    try:
        return _make_read(chosen.read(), source, chosen.name)
    except ClipboardError as exc:
        return _make_read("", source, chosen.name, error=str(exc))


def write_clipboard(text: str, backend: Optional[ClipboardBackend] = None) -> bool:
    """Put text on the clipboard. Returns False (never raises) when no backend works."""
    chosen = _resolve(backend)
    if chosen is None:
        return False
    try:
        chosen.write(text)
        return True
    except ClipboardError:
        return False


def read_text(text: Optional[str], source: str = "paste") -> ClipboardRead:
    """Wrap text the user pasted into a panel in the same record type as a clipboard read."""
    return _make_read(text, source, "memory")


def capture_copy(trigger: Callable[[], Any], timeout: float = 1.0, poll: float = 0.02,
                 source: str = "hotkey", backend: Optional[ClipboardBackend] = None,
                 restore: bool = False) -> ClipboardRead:
    """Run ``trigger`` (which makes the game copy, e.g. sends Ctrl+C) and return what it copied.

    Works for a repeated identical item on every backend: the clipboard is emptied first, so any text
    that appears afterwards is a fresh copy. Returns ``kind == "empty"`` when nothing arrives within
    ``timeout``; with ``restore=True`` the previous clipboard text is then put back. Blocking.
    An exception raised by ``trigger`` propagates (after the same restore).
    """
    chosen = _resolve(backend)
    if chosen is None:
        return _make_read("", source, "none", error="no clipboard helper found (install wl-clipboard or xclip)")
    try:
        previous = chosen.read()
    except ClipboardError:
        previous = ""
    try:
        chosen.clear()
    except ClipboardError as exc:
        return _make_read("", source, chosen.name, error=str(exc))
    try:
        trigger()
    except Exception:
        if restore and previous:            # do not leave the user's clipboard wiped because the trigger broke
            try:
                chosen.write(previous)
            except ClipboardError:
                pass
        raise
    deadline = time.monotonic() + timeout
    while True:
        try:
            text = chosen.read()
        except ClipboardError:
            text = ""
        if text.strip():
            return _make_read(text, source, chosen.name)
        if time.monotonic() >= deadline:
            break
        time.sleep(poll)
    if restore and previous:
        try:
            chosen.write(previous)
        except ClipboardError:
            pass
    return _make_read("", source, chosen.name)


# --------------------------------------------------------------------------------------------------
# Watcher
# --------------------------------------------------------------------------------------------------
class ClipboardWatcher:
    """Poll the clipboard on a background thread and report each new copy.

    ``callback(read)`` receives a :class:`ClipboardRead` for every new copy, whatever its kind, so the
    UI can switch between the item and the copy prompt. It runs on the watcher thread unless
    ``dispatch`` is given: pass ``GLib.idle_add`` to have it called on the GTK thread.

    A copy counts as new when the backend's change token moved (X11 with python-xlib, Wayland with
    data-control: also catches the same item copied twice) or, without a token, when the text differs
    from the previous observation. ``identical_copies`` tells which of the two applies after the first
    poll. Clipboard content present at start is not reported unless ``emit_initial`` is set.
    """

    def __init__(self, callback: Callable[[ClipboardRead], Any], backend: Optional[ClipboardBackend] = None,
                 interval: float = 0.25, source: str = "poll", emit_initial: bool = False,
                 dispatch: Optional[Callable[..., Any]] = None):
        self.callback = callback
        self.backend = backend
        self.interval = interval
        self.source = source
        self.emit_initial = emit_initial
        self.dispatch = dispatch
        self.identical_copies: Optional[bool] = None
        self.last: Optional[ClipboardRead] = None
        self._sequence = 0
        self._primed = False
        self._last_text: Optional[str] = None
        self._last_token: Any = None
        self._last_error: Optional[str] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> "ClipboardWatcher":
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="clipboard-watcher", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        backend = self.backend
        if backend is not None:
            backend.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:               # a raising callback or backend bug must not end the watcher
                _log.exception("clipboard watcher: poll failed")
            self._stop.wait(self.interval)

    def poll_once(self) -> Optional[ClipboardRead]:
        """One polling step; returns the read it reported, if any. Public for tests and manual pumping."""
        if self.backend is None:
            self.backend = _resolve(None)
        backend = self.backend
        if backend is None:
            return self._report_error("none", "no clipboard helper found (install wl-clipboard or xclip)")
        token = backend.change_token()
        self.identical_copies = token is not None
        if self._primed and token is not None and token == self._last_token and self._last_error is None:
            return None                                   # nothing was copied since the last poll
        try:
            text = backend.read()
        except ClipboardError as exc:
            self._last_token = token
            return self._report_error(backend.name, str(exc))
        self._last_error = None
        first = not self._primed
        changed = text != self._last_text or (token is not None and token != self._last_token)
        self._primed = True
        self._last_text, self._last_token = text, token
        if first and not self.emit_initial:
            return None
        if not changed and not first:
            return None
        self._sequence += 1
        return self._emit(_make_read(text, self.source, backend.name, self._sequence))

    def _report_error(self, backend_name: str, message: str) -> Optional[ClipboardRead]:
        if message == self._last_error:
            return None                                   # say it once, not every tick
        self._last_error = message
        return self._emit(_make_read("", self.source, backend_name, self._sequence, error=message))

    def _emit(self, read: ClipboardRead) -> ClipboardRead:
        self.last = read
        if self.dispatch is not None:
            self.dispatch(self.callback, read)
        else:
            self.callback(read)
        return read


# --------------------------------------------------------------------------------------------------
# GTK path
# --------------------------------------------------------------------------------------------------
class GdkClipboard:
    """``Gdk.Clipboard`` wrapper for code on the GTK main thread (no subprocess, never blocks).

        clip = GdkClipboard()                       # default display
        clip.read(lambda read: ..., source="paste-button")
        clip.watch(lambda read: ...)                # every clipboard change
        clip.write("text")

    GTK is imported on construction, so importing this module stays GTK-free. On X11 ``watch`` fires for
    every new copy including identical text. On Wayland a regular window only learns about clipboard
    changes while it has keyboard focus (core protocol rule), so an unfocused dashboard should use
    :class:`ClipboardWatcher` instead.
    """

    name = "gdk"

    def __init__(self, display: Any = None):
        import gi
        gi.require_version("Gdk", "4.0")
        from gi.repository import Gdk
        display = display or Gdk.Display.get_default()
        if display is None:
            raise ClipboardError("no GDK display")
        self._clipboard = display.get_clipboard()
        self._handler: Optional[int] = None
        self._sequence = 0

    def read(self, callback: Callable[[ClipboardRead], Any], source: str = "gtk", sequence: int = 0) -> None:
        """Asynchronously read text and call ``callback(read)`` on the GTK thread."""
        def done(clipboard: Any, result: Any) -> None:
            try:
                text = clipboard.read_text_finish(result)
            except Exception as exc:                      # GLib.Error: empty clipboard or no text format
                message = str(exc)
                if "No compatible" in message or "empty" in message.lower() or "not available" in message:
                    callback(_make_read("", source, self.name, sequence))
                else:
                    callback(_make_read("", source, self.name, sequence, error=message))
                return
            callback(_make_read(text, source, self.name, sequence))
        self._clipboard.read_text_async(None, done)

    def write(self, text: str) -> None:
        self._clipboard.set(text)

    def watch(self, callback: Callable[[ClipboardRead], Any], source: str = "gtk-changed") -> None:
        """Call ``callback(read)`` whenever the clipboard changes. One watcher per instance."""
        self.unwatch()

        def changed(_clipboard: Any) -> None:
            self._sequence += 1
            self.read(callback, source, self._sequence)
        self._handler = self._clipboard.connect("changed", changed)

    def unwatch(self) -> None:
        if self._handler is not None:
            self._clipboard.disconnect(self._handler)
            self._handler = None


def copy_hovered_game_item(display_name: str, binding) -> bool:
    """Send one Ctrl+C to focused PoE2 and wait for a fresh clipboard owner. Worker thread only."""
    from contextlib import closing
    from Xlib import X, XK, display
    from Xlib.ext import xfixes
    from core.overlay import GAME_WINDOW_CLASS, GAME_WINDOW_TITLE

    with closing(display.Display(display_name)) as conn:
        root = conn.screen().root
        focus = conn.get_input_focus().focus
        window = focus
        while getattr(window, "id", None) and window.id != root.id:
            classes = [name.lower() for name in (window.get_wm_class() or ())]
            if GAME_WINDOW_CLASS in classes or window.get_wm_name() == GAME_WINDOW_TITLE:
                break
            window = window.query_tree().parent
        else:
            return False

        trigger_key = binding.key if binding else ""
        keys = [conn.keysym_to_keycode(XK.string_to_keysym(name)) for name in
                (trigger_key, "Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Super_L", "Super_R")]
        if binding and binding.keycode:
            keys[0] = binding.keycode
        deadline = time.monotonic() + 2
        while True:
            pressed = conn.query_keymap()
            if not any(code and pressed[code // 8] & (1 << (code % 8)) for code in keys):
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(.02)

        conn.xfixes_query_version()
        selection = conn.intern_atom("CLIPBOARD")
        conn.xfixes_select_selection_input(root, selection, xfixes.XFixesSetSelectionOwnerNotifyMask)
        conn.sync()
        while conn.pending_events():
            conn.next_event()
        if conn.get_input_focus().focus != focus:
            return False
        ctrl, c = keys[1], conn.keysym_to_keycode(XK.XK_c)
        for kind, code in ((X.KeyPress, ctrl), (X.KeyPress, c), (X.KeyRelease, c), (X.KeyRelease, ctrl)):
            conn.xtest_fake_input(kind, code)
        conn.flush()
        deadline = time.monotonic() + 1.25
        while time.monotonic() < deadline:
            while conn.pending_events():
                event = conn.next_event()
                if getattr(event, "selection", None) == selection and getattr(event, "owner", None):
                    return True
            time.sleep(.015)
        return False
