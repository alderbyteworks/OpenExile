#!/usr/bin/env python3
"""Game-session companion (systemd user service): watch for PoE2 and attach OpenExile to it.

When the game runs inside a nested Gamescope X display, OpenExile is started (or reached, it is a single
instance) with ``attach-game <display>``. The app's HotkeyManager then grabs the wheel key and the other
global shortcuts on that display itself (core.hotkeys ``attach_display``). When the game exits the app
gets ``detach-game <display>``.

Detection uses core.platform.find_game_processes (gamescopereaper with SteamAppId=2694490). A game that
runs directly on the desktop needs no companion: the app's own HotkeyManager covers it.

Fallback: ``POE2MT_SESSION_GRAB=1`` keeps the old behaviour of grabbing the grave key here with
python-xlib and forwarding presses through ``gapplication action local.poe2.Multitool wheel``.
"""
import os
from pathlib import Path
import select
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
APP = ROOT / "multitool.py"
APP_ID = "local.poe2.Multitool"
POLL_SECONDS = 3


def nested_game_display():
    """(pid, display) of a running PoE2 inside nested Gamescope, or None."""
    from core import platform as plat
    processes, _denied = plat.find_game_processes()
    for process in processes:
        if process.is_gamescope and process.display and process.display != os.environ.get("DISPLAY"):
            return process.pid, process.display
    return None


def app_command(*args):
    env = dict(os.environ, GDK_BACKEND="x11")
    return subprocess.Popen([sys.executable, str(APP), *args], env=env)


def grab_loop(target, alive):
    """Legacy fallback: grab ` on the nested display and forward presses to the app's wheel action."""
    from Xlib import X, XK, display
    conn = display.Display(target)
    try:
        root = conn.screen().root
        key = conn.keysym_to_keycode(XK.string_to_keysym("grave"))
        for locks in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
            root.grab_key(key, locks, False, X.GrabModeAsync, X.GrabModeAsync)
        conn.sync()
        while alive():
            if not conn.pending_events() and not select.select([conn], [], [], 1)[0]:
                continue
            if conn.next_event().type == X.KeyPress:
                subprocess.run(["gapplication", "action", APP_ID, "wheel"], check=False)
    finally:
        conn.close()


def session(pid, target):
    print(f"game-session: PoE2 on {target} (pid {pid})", flush=True)
    app_command("attach-game", target)
    proc_dir = Path("/proc") / str(pid)
    alive = proc_dir.exists
    try:
        if os.environ.get("POE2MT_SESSION_GRAB") == "1":
            grab_loop(target, alive)
        else:
            while alive():
                time.sleep(POLL_SECONDS)
    finally:
        app_command("detach-game", target).wait(timeout=8)
        print(f"game-session: {target} ended", flush=True)


def main():
    while True:
        try:
            match = nested_game_display()
            if match:
                session(*match)
        except Exception as exc:          # keep the service alive; systemd logs the message
            print("game-session:", repr(exc), flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
