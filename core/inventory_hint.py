"""Recognise the English inventory title in the upper-right strip of the attached game."""
import logging
import time
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image


@lru_cache(maxsize=1)
def _title():
    with Image.open(Path(__file__).resolve().parents[1] / "data/ocr/inventory-title.png") as image:
        return image.convert("L")


def inventory_visible(strip, screen_height):
    # Compare at a fixed display height so desktop resolution does not change the search cost.
    scale = 660 / screen_height
    image = Image.fromarray(strip).convert("L")
    image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                         Image.Resampling.BILINEAR)
    pixels = np.asarray(image, dtype=np.float32)
    # Dark lettering on a bright plaque. Use a pair of contrasting strokes to shortlist positions.
    for width in range(42, 118, 2):
        height = max(5, round(width * _title().height / _title().width))
        if width > image.width or height > image.height:
            break
        template = np.asarray(_title().resize((width, height), Image.Resampling.BILINEAR), dtype=np.float32)
        dark = np.unravel_index(template.argmin(), template.shape)
        light = np.unravel_index(template.argmax(), template.shape)
        rows, cols = image.height - height + 1, image.width - width + 1
        bright = pixels[light[0]:light[0]+rows, light[1]:light[1]+cols]
        dim = pixels[dark[0]:dark[0]+rows, dark[1]:dark[1]+cols]
        ys, xs = np.where((bright > 65) & (bright - dim > 25))
        if not len(xs):
            continue
        patches = np.lib.stride_tricks.sliding_window_view(pixels, template.shape)
        template = template - template.mean()
        norm = np.linalg.norm(template)
        for start in range(0, len(xs), 128):
            samples = patches[ys[start:start+128], xs[start:start+128]]
            samples -= samples.mean(axis=(1, 2), keepdims=True)
            scores = (samples * template).sum(axis=(1, 2))
            if np.any(scores > .78 * norm * np.sqrt((samples * samples).sum(axis=(1, 2)))):
                return True
    return False


def _watch_gamescope(display, socket, stopped, changed):
    """Sample the compositor after panel controls settle, with an occasional resync for custom bindings."""
    from contextlib import closing
    from Xlib import X, XK, display as x11
    from core.capture import CaptureManager

    manager = CaptureManager()
    manager.set_gamescope_socket(socket)
    with closing(x11.Display(display)) as conn:
        root = conn.screen().root
        geometry = root.get_geometry()
        keys = [conn.keysym_to_keycode(XK.string_to_keysym(name)) for name in ("i", "b", "Escape", "space")]
        last_input = False
        visible = False
        next_check = time.monotonic()
        last_error = None
        while not stopped.is_set():
            pressed = conn.query_keymap()
            pointer = root.query_pointer()
            key_down = any(key and pressed[key // 8] & (1 << (key % 8)) for key in keys)
            close_click = (pointer.mask & X.Button1Mask and pointer.root_x > geometry.width * .92
                           and pointer.root_y < geometry.height * .16)
            active = bool(key_down or close_click)
            now = time.monotonic()
            if active and not last_input:
                next_check = now + .35
            last_input = active
            if now >= next_check:
                try:
                    frame = manager.grab(hide_overlay=False)
                    h, w = frame.pixels.shape[:2]
                    opened = inventory_visible(frame.pixels[:h // 5, max(0, w - round(.85 * h)):], h)
                    if opened != visible:
                        changed(opened)
                        visible = opened
                    last_error = None
                except Exception as exc:
                    if str(exc) != last_error:
                        logging.getLogger(__name__).warning("Inventory hint on %s: %s", display, exc)
                        last_error = str(exc)
                next_check = time.monotonic() + 15
            stopped.wait(.05)


def watch_inventory(display, stopped, changed, socket=""):
    from core.capture import X11Capture

    if not (Path(__file__).resolve().parents[1] / "data/ocr/inventory-title.png").is_file():
        return
    if socket:
        _watch_gamescope(display, socket, stopped, changed)
        return
    capture = X11Capture(display)
    previous = False
    try:
        while not stopped.is_set():
            try:
                screen = capture.screen_rect()
                width = min(screen.w, round(screen.h * .85))
                strip = capture.grab((screen.w - width, 0, width, max(1, screen.h // 5)))
                visible = inventory_visible(strip.pixels, screen.h)
            except Exception:
                visible = False
            if visible != previous:
                changed(visible)
                previous = visible
            stopped.wait(.8)
    finally:
        capture.close()
