"""Handle given to every tool plug-in's build(ctx, key).

The shell (multitool.py) creates exactly one Context. Shared services hang off it so tools never build
their own copies: one HotkeyManager, one OverlayManager, one CaptureManager, one economy engine, the
shared settings object and command registry. Every service attribute may be None when it could not be
started on this machine (no display, no X server, missing typelib); tools must keep a fallback path.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
import sqlite3


@dataclass
class Context:
    app: Any                      # the Gtk.Application (MultiTool)
    db: sqlite3.Connection        # shared user database (XDG data dir); use `with ctx.db:` for writes
    root: Path                    # checkout / install root (artwork/, data/, Installed tutorials/ ...)
    data_dir: Path                # XDG data dir for user-authored files
    open_tool: Callable[[str], None]   # navigate to another destination key
    hotkeys: Any = None           # core.hotkeys.HotkeyManager (also ctx.app.hotkeys)
    overlays: Any = None          # core.overlay.OverlayManager (also ctx.app.overlays)
    settings: Any = None          # core.storage.Settings (the shared instance)
    registry: Any = None          # core.commands.CommandRegistry (the shared instance)
    _services: dict = field(default_factory=dict, repr=False)

    @property
    def window(self):
        return self.app.home

    # Lazily created services: built on first use so start-up stays fast and a failure in one service
    # never stops the app. The result (or None after a failure) is cached; ``service_error(name)`` says why.

    def _lazy(self, name: str, factory: Callable[[], Any]) -> Any:
        if name not in self._services:
            try:
                self._services[name] = factory()
            except Exception as exc:          # pragma: no cover - depends on the machine
                self._services[name] = None
                self._services[name + ".error"] = repr(exc)
        return self._services[name]

    def service_error(self, name: str) -> Optional[str]:
        return self._services.get(name + ".error")

    @property
    def capture(self) -> Any:
        """One shared core.capture.CaptureManager."""
        def make():
            from core.capture import CaptureManager
            return CaptureManager()
        return self._lazy("capture", make)

    @property
    def economy(self) -> Any:
        """The process-wide core.economy Engine (no network on creation)."""
        def make():
            from core import economy
            return economy.get_engine()
        return self._lazy("economy", make)
