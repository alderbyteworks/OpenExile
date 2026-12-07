"""Screen capture for scan features (PLT-04). GTK-free; Gio/GLib are imported lazily for the portal only.

Sources, all returning a ``Frame`` (RGB pixels + provenance):

* ``X11Capture``     root / region / window grab through python-xlib (ImageMagick ``import`` fallback)
* ``PortalCapture``  Wayland xdg-desktop-portal: ScreenCast session (consent, restore token, revocation)
                     with the one-shot Screenshot portal as fallback
* ``load_image`` / ``frame_from_bytes`` / ``paste_image``   manual sources, so every scan works by hand

``CaptureManager`` picks the right backend for the session, reports capability states, notifies listeners
when a grant is lost and hides the tool's own overlay before sampling.

Geometry helpers keep crop rectangles normalised to the game content (``detect_content``, ``Region``)
and ``CalibrationStore`` persists per resolution / scale / locale / UI-scale profiles.

All grabs block (X round trips, D-Bus, subprocesses): call them through the async helper, never on the
GTK thread. See docs/dev/capture.md.
"""
from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence
from urllib.parse import unquote, urlparse

import numpy as np

__all__ = [
    "Capability", "CapabilityState", "CaptureError", "CaptureUnavailable", "CaptureDenied", "CaptureRevoked",
    "Rect", "Frame", "load_image", "frame_from_bytes", "paste_image", "clipboard_state",
    "detect_content", "fit_aspect", "COMMON_ASPECTS", "Region", "ProfileKey", "CalibrationProfile", "CalibrationStore",
    "default_state_dir", "detect_session", "X11Capture", "PortalCapture", "GioPortalTransport", "PortalError",
    "PortalNoAnswer", "gst_stream_reader",
    "CaptureManager", "GAME_WINDOW_PATTERN",
]

APP_DIR = "poe2-multitool"
#: The game's X11 window: the exact title "Path of Exile 2" (Path of Exile 1 is titled "Path of Exile"),
#: or the Proton window class "steam_app_2694490" (Steam app id of Path of Exile 2). A plain substring
#: would also match a browser tab such as "Path of Exile 2 trade - Firefox". The Windows executable name
#: is not used: Path of Exile 1 and 2 ship executables with the same names.
GAME_WINDOW_PATTERN = r"^\s*Path of Exile 2\s*$|\bsteam_app_2694490\b"


# ------------------------------------------------------------------------------------------ capability

class Capability(str, Enum):
    """The five states every platform operation reports (spec: platform adapter)."""
    AVAILABLE = "available"
    USER_ACTION_REQUIRED = "user-action-required"      # consent not asked yet, or the grant was revoked
    DENIED = "denied"                                  # the user said no
    TEMPORARILY_UNAVAILABLE = "temporarily-unavailable"  # should work, failed right now; retry later
    UNSUPPORTED = "unsupported"                        # cannot work in this session


@dataclass(frozen=True)
class CapabilityState:
    state: Capability
    backend: str = ""
    detail: str = ""     # one sentence for the user: what is going on
    hint: str = ""       # the next step ("Press Allow in the system dialog", "apt install ...")

    @property
    def available(self) -> bool:
        return self.state is Capability.AVAILABLE

    def to_dict(self) -> dict[str, str]:
        return {"state": self.state.value, "backend": self.backend, "detail": self.detail, "hint": self.hint}


class CaptureError(RuntimeError):
    """A grab failed. ``state`` says which capability state the backend is now in."""
    state = Capability.TEMPORARILY_UNAVAILABLE

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


class CaptureUnavailable(CaptureError):
    """No working backend (unsupported session, missing helper). Manual image sources still work."""
    state = Capability.UNSUPPORTED


class CaptureDenied(CaptureError):
    """The user declined the consent dialog."""
    state = Capability.DENIED


class CaptureRevoked(CaptureError):
    """A previously granted session was closed; ask again before scanning."""
    state = Capability.USER_ACTION_REQUIRED


# -------------------------------------------------------------------------------------------- geometry

@dataclass(frozen=True)
class Rect:
    """Integer pixel rectangle. Iterable as ``x, y, w, h`` so it can be passed as an OCR ``region``."""
    x: int
    y: int
    w: int
    h: int

    def __iter__(self) -> Iterator[int]:
        return iter((self.x, self.y, self.w, self.h))

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def empty(self) -> bool:
        return self.w <= 0 or self.h <= 0

    def intersect(self, other: "Rect") -> "Rect":
        x0, y0 = max(self.x, other.x), max(self.y, other.y)
        x1, y1 = min(self.right, other.right), min(self.bottom, other.bottom)
        return Rect(x0, y0, max(0, x1 - x0), max(0, y1 - y0))

    def intersects(self, other: "Rect") -> bool:
        return not self.intersect(other).empty

    def translate(self, dx: int, dy: int) -> "Rect":
        return Rect(self.x + dx, self.y + dy, self.w, self.h)

    def scaled(self, factor: float) -> "Rect":
        """Logical -> buffer pixels (fractional desktop scale): edges are rounded outwards-consistent."""
        x0, y0 = round(self.x * factor), round(self.y * factor)
        return Rect(x0, y0, round(self.right * factor) - x0, round(self.bottom * factor) - y0)

    @classmethod
    def of(cls, value: Any) -> "Rect":
        """Coerce a ``Rect`` or any ``(x, y, w, h)`` sequence of finite numbers; ``ValueError`` otherwise."""
        if isinstance(value, Rect):
            return value
        try:
            x, y, w, h = value
            return cls(int(round(x)), int(round(y)), int(round(w)), int(round(h)))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"not an (x, y, w, h) rectangle: {value!r}") from exc


@dataclass
class Frame:
    """One captured image. ``pixels`` is ``HxWx3 uint8`` RGB in buffer pixels."""
    pixels: np.ndarray
    source: str = ""                 # "x11", "portal-screencast", "portal-screenshot", "file", "clipboard", ...
    captured_at: float = 0.0         # epoch seconds
    monotonic: float = 0.0           # time.monotonic() at capture, for freshness checks
    scale: float = 1.0               # buffer pixels per logical pixel (fractional scaling)
    origin: tuple[int, int] = (0, 0)  # screen position of pixel (0, 0), buffer pixels
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        arr = np.asarray(self.pixels)
        if arr.ndim == 2:
            arr = np.repeat(arr[:, :, None], 3, axis=2)
        if arr.ndim != 3 or arr.shape[2] not in (3, 4) or arr.shape[0] == 0 or arr.shape[1] == 0:
            raise CaptureError(f"not an image: shape {arr.shape}")
        self.pixels = np.ascontiguousarray(_to_uint8(arr[:, :, :3]))
        if not self.captured_at:
            self.captured_at = time.time()
        if not self.monotonic:
            self.monotonic = time.monotonic()

    @property
    def width(self) -> int:
        return int(self.pixels.shape[1])

    @property
    def height(self) -> int:
        return int(self.pixels.shape[0])

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)

    @property
    def bounds(self) -> Rect:
        return Rect(0, 0, self.width, self.height)

    @property
    def manual(self) -> bool:
        """True for images supplied by the user (file / paste) rather than grabbed live."""
        return self.source in ("file", "clipboard", "bytes")

    def crop(self, rect: Any) -> "Frame":
        try:
            wanted = Rect.of(rect)
        except ValueError as exc:
            raise CaptureError(str(exc)) from exc
        r = wanted.intersect(self.bounds)
        if r.empty:
            raise CaptureError(f"crop {tuple(wanted)} lies outside the {self.width}x{self.height} frame")
        return Frame(self.pixels[r.y:r.bottom, r.x:r.right].copy(), self.source, self.captured_at, self.monotonic,
                     self.scale, (self.origin[0] + r.x, self.origin[1] + r.y), dict(self.meta))

    def content(self) -> Rect:
        """The game picture inside this frame (black letterbox / pillarbox bars removed)."""
        return detect_content(self.pixels)

    def profile_key(self, locale: str = "en", ui_scale: float = 1.0) -> "ProfileKey":
        return ProfileKey(self.width, self.height, self.scale, locale, ui_scale)

    def to_pil(self):
        from PIL import Image
        return Image.fromarray(self.pixels, "RGB")

    def png_bytes(self) -> bytes:
        out = io.BytesIO()
        self.to_pil().save(out, format="PNG")
        return out.getvalue()

    def save(self, path: str | os.PathLike) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.to_pil().save(path)
        return path


def _to_uint8(arr: np.ndarray) -> np.ndarray:
    """uint8 pixels from any numeric array: floats in 0..1 are scaled to 0..255, 16-bit values are
    shifted down, everything else is clipped (never wrapped)."""
    if arr.dtype == np.uint8:
        return arr
    if arr.dtype == np.bool_:
        return arr.astype(np.uint8) * 255
    if np.issubdtype(arr.dtype, np.floating):
        arr = np.nan_to_num(arr.astype(np.float64), nan=0.0, posinf=255.0, neginf=0.0)
        if arr.size and arr.max() <= 1.0:
            arr = arr * 255.0
        return np.clip(np.rint(arr), 0, 255).astype(np.uint8)
    if arr.dtype == np.uint16:
        return (arr >> 8).astype(np.uint8)
    return np.clip(arr, 0, 255).astype(np.uint8)


def _pil_rgb(im) -> np.ndarray:
    """RGB array of a PIL image, keeping 16-bit / 32-bit greyscale modes in range (PIL's own
    ``convert("RGB")`` saturates them to white)."""
    if im.mode in ("I;16", "I;16B", "I;16L", "I;16N", "I", "F"):
        arr = np.asarray(im)
        if im.mode != "F":
            peak = 65535.0 if im.mode.startswith("I;16") or (arr.size and arr.max() > 255) else 255.0
            arr = arr.astype(np.float64) / peak
        grey = _to_uint8(arr.astype(np.float64) if im.mode != "F" else arr)
        return np.repeat(grey[:, :, None], 3, axis=2)
    return np.asarray(im.convert("RGB"))


# ---------------------------------------------------------------------------------------- manual input

def frame_from_bytes(data: bytes, source: str = "bytes", **meta: Any) -> Frame:
    """Decode PNG/JPEG/BMP/WebP bytes (a pasted image, a drag-and-drop payload, a texture download)."""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as im:
            pixels = _pil_rgb(im)
    except Exception as exc:
        raise CaptureError(f"not a readable image: {exc}", "Use a PNG or JPEG screenshot.") from exc
    return Frame(pixels, source, meta=dict(meta))


def load_image(path: str | os.PathLike) -> Frame:
    """Load a screenshot file chosen by the user. Raises ``CaptureError`` with a readable message."""
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise CaptureError(f"cannot open {path.name}: {exc.strerror or exc}", "Choose another image file.") from exc
    return frame_from_bytes(data, "file", path=str(path))


_CLIPBOARD_TYPES = ("image/png", "image/jpeg", "image/bmp", "image/webp")
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".webp")


def _clipboard_commands(env: Mapping[str, str]) -> list[tuple[str, list[str], list[str]]]:
    """[(name, list-types command, read command prefix)] in preference order for this session."""
    out = []
    if env.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        out.append(("wl-paste", ["wl-paste", "--list-types"], ["wl-paste", "--no-newline", "--type"]))
    if env.get("DISPLAY") and shutil.which("xclip"):
        out.append(("xclip", ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
                    ["xclip", "-selection", "clipboard", "-o", "-t"]))
    return out


def clipboard_state(env: Optional[Mapping[str, str]] = None) -> CapabilityState:
    env = os.environ if env is None else env
    if _clipboard_commands(env):
        return CapabilityState(Capability.AVAILABLE, "clipboard", "Paste a screenshot from the clipboard.")
    return CapabilityState(Capability.UNSUPPORTED, "clipboard", "No clipboard helper found.",
                           "Install wl-clipboard (Wayland) or xclip (X11), or load an image file instead.")


def paste_image(env: Optional[Mapping[str, str]] = None, timeout: float = 4.0) -> Frame:
    """Read an image from the clipboard (wl-paste, then xclip). Raises ``CaptureError`` when the clipboard
    holds no image, with a hint the page can show next to its Paste button."""
    env = dict(os.environ if env is None else env)
    commands = _clipboard_commands(env)
    if not commands:
        raise CaptureUnavailable("No clipboard helper found.",
                                 "Install wl-clipboard or xclip, or load an image file instead.")
    for name, list_cmd, read_cmd in commands[:1]:
        try:
            listing = subprocess.run(list_cmd, capture_output=True, timeout=timeout, env=env)
        except (OSError, subprocess.SubprocessError):
            continue
        offered = listing.stdout.decode("utf-8", "replace").split()
        for mime in _CLIPBOARD_TYPES:
            if mime not in offered:
                continue
            try:
                got = subprocess.run(read_cmd + [mime], capture_output=True, timeout=timeout, env=env)
            except (OSError, subprocess.SubprocessError) as exc:
                raise CaptureError("Could not read the clipboard image.", "Press Paste again.") from exc
            if got.returncode == 0 and got.stdout:
                return frame_from_bytes(got.stdout, "clipboard", helper=name, mime=mime)
            raise CaptureError("Could not read the clipboard image.", "Press Paste again.")
        # A screenshot *file* copied in a file manager arrives as a URI list, not as pixels.
        if "text/uri-list" in offered:
            try:
                got = subprocess.run(read_cmd + ["text/uri-list"], capture_output=True, timeout=timeout, env=env)
            except (OSError, subprocess.SubprocessError):
                continue
            for uri in got.stdout.decode("utf-8", "replace").splitlines():
                parsed = urlparse(uri.strip())
                if uri.startswith("#") or parsed.scheme != "file" or not parsed.path:
                    continue
                path = Path(unquote(parsed.path))
                if path.suffix.lower() in _IMAGE_SUFFIXES and path.is_file():
                    frame = load_image(path)
                    frame.source = "clipboard"
                    frame.meta.update(helper=name, mime="text/uri-list")
                    return frame
    raise CaptureError("The clipboard does not hold an image.",
                       "Take a screenshot (Print Screen), copy it, then paste again.")


# ------------------------------------------------------------------------------- content + calibration

#: Picture shapes a game renders at; a detected crop of any other shape is a dark scene, not bars.
COMMON_ASPECTS: tuple[float, ...] = (5 / 4, 4 / 3, 3 / 2, 16 / 10, 16 / 9, 64 / 27, 43 / 18, 12 / 5, 32 / 9)


def detect_content(pixels: Any, *, threshold: int = 14, min_fraction: float = 0.4,
                   aspects: Optional[Sequence[float]] = COMMON_ASPECTS) -> Rect:
    """The game picture inside a frame that has black letterbox *or* pillarbox bars.

    A row or column counts as bar when 99.5 % of its pixels are darker than ``threshold``. Bars are
    only believed when they look like scaling bars: on one axis, the same size on both sides, and
    leaving a picture of a common aspect ratio (``aspects``; None disables that check). Anything else
    (a dark cave, a lit panel on a black loading screen) returns the full frame, because a wrong crop
    would shift every calibrated region. A calibration profile can pin the content explicitly."""
    arr = pixels.pixels if hasattr(pixels, "pixels") else np.asarray(pixels)
    h, w = arr.shape[:2]
    full = Rect(0, 0, w, h)
    luma = arr.max(axis=2) if arr.ndim == 3 else arr
    lit = luma > threshold
    rows = lit.mean(axis=1) > 0.005
    cols = lit.mean(axis=0) > 0.005
    if not rows.any() or not cols.any():
        return full
    top, bottom = int(np.argmax(rows)), int(np.argmax(rows[::-1]))
    left, right = int(np.argmax(cols)), int(np.argmax(cols[::-1]))
    slack_x, slack_y = max(2, round(w * 0.004)), max(2, round(h * 0.004))
    pillar = left + right > 2 * slack_x
    letter = top + bottom > 2 * slack_y
    if pillar == letter:                      # no bars, or dark on all four sides: not a scaling artefact
        return full
    if pillar:
        if abs(left - right) > slack_x:
            return full
        rect = Rect(left, 0, w - left - right, h)
    else:
        if abs(top - bottom) > slack_y:
            return full
        rect = Rect(0, top, w, h - top - bottom)
    if rect.w < w * min_fraction or rect.h < h * min_fraction:
        return full
    if aspects and min(abs(rect.w / rect.h - a) / a for a in aspects) > 0.012:
        return full
    return rect


def fit_aspect(size: tuple[int, int], aspect: float) -> Rect:
    """Centred rectangle of the given aspect ratio inside ``size`` (where a scaled game picture sits
    when the output is letterboxed or pillarboxed)."""
    w, h = size
    if not aspect > 0:
        raise ValueError("aspect must be positive")
    if w <= 0 or h <= 0:
        raise ValueError("size must be positive")
    if w / h > aspect:
        cw = int(round(h * aspect))
        return Rect((w - cw) // 2, 0, cw, h)
    ch = int(round(w / aspect))
    return Rect(0, (h - ch) // 2, w, ch)


_ANCHORS = ("left", "center", "right", "stretch")


@dataclass(frozen=True)
class Region:
    """A crop rectangle normalised to the game content, independent of resolution.

    ``y`` and ``h`` are fractions of the content height. For the anchored kinds ``x`` and ``w`` are
    *also* in units of content height, with ``x`` measured from the anchor line to the region's left
    edge (the content's left edge, vertical centre line, or right edge; negative = left of the line).
    That matches a HUD that scales with vertical resolution and pins panels to an edge, so one region
    serves 16:9, 16:10 and ultrawide. ``anchor="stretch"`` makes ``x`` / ``w`` fractions of the width.
    """
    x: float
    y: float
    w: float
    h: float
    anchor: str = "left"

    def __post_init__(self):
        if self.anchor not in _ANCHORS:
            raise ValueError(f"anchor must be one of {_ANCHORS}")
        try:
            finite = all(np.isfinite(float(v)) for v in (self.x, self.y, self.w, self.h))
        except (TypeError, ValueError):
            finite = False
        if not finite:
            raise ValueError("region coordinates must be finite numbers")
        if self.w <= 0 or self.h <= 0:
            raise ValueError("region needs a positive size")

    def resolve(self, content: Any) -> Rect:
        """Pixel rectangle for a content rectangle (``Frame.content()`` or the whole frame), clipped to it."""
        c = Rect.of(content.bounds if isinstance(content, Frame) else content)
        unit = c.w if self.anchor == "stretch" else c.h
        base = {"left": c.x, "stretch": c.x, "center": c.x + c.w / 2.0, "right": c.right}[self.anchor]
        x0, x1 = base + self.x * unit, base + (self.x + self.w) * unit
        y0, y1 = c.y + self.y * c.h, c.y + (self.y + self.h) * c.h
        rect = Rect(round(x0), round(y0), max(1, round(x1) - round(x0)), max(1, round(y1) - round(y0)))
        return rect.intersect(c)

    @classmethod
    def from_pixels(cls, rect: Any, content: Any, anchor: str = "left") -> "Region":
        """Inverse of ``resolve``: what a calibration UI calls after the user drags a box."""
        r, c = Rect.of(rect), Rect.of(content.bounds if isinstance(content, Frame) else content)
        if c.empty:
            raise ValueError("content rectangle is empty")
        unit = c.w if anchor == "stretch" else c.h
        base = {"left": c.x, "stretch": c.x, "center": c.x + c.w / 2.0, "right": c.right}.get(anchor)
        if base is None:
            raise ValueError(f"anchor must be one of {_ANCHORS}")
        return cls((r.x - base) / unit, (r.y - c.y) / c.h, r.w / unit, r.h / c.h, anchor)

    def to_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h, "anchor": self.anchor}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Region":
        return cls(float(data["x"]), float(data["y"]), float(data["w"]), float(data["h"]),
                   str(data.get("anchor", "left")))


@dataclass(frozen=True)
class ProfileKey:
    """What a calibration is valid for: capture resolution, desktop scale, game locale, in-game UI scale."""
    width: int
    height: int
    scale: float = 1.0
    locale: str = "en"
    ui_scale: float = 1.0

    def __post_init__(self):
        # "/" separates the slug's fields, so a locale such as "zh/TW" is stored as "zh-TW".
        locale = re.sub(r"[/\\\s]+", "-", str(self.locale or "en").strip()) or "en"
        object.__setattr__(self, "locale", locale)
        try:
            width, height = int(self.width), int(self.height)
            # 4 decimals keep the slug free of exponents and make 1.25 == 1.2500001 the same profile.
            scale, ui_scale = round(float(self.scale), 4), round(float(self.ui_scale), 4)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"bad profile key fields: {exc}") from exc
        if width <= 0 or height <= 0:
            raise ValueError("profile key needs a positive width and height")
        if not (0 < scale <= 16 and 0 < ui_scale <= 16):
            raise ValueError("profile key scale and ui_scale must be in (0, 16]")
        for name, value in (("width", width), ("height", height), ("scale", scale), ("ui_scale", ui_scale)):
            object.__setattr__(self, name, value)

    @property
    def slug(self) -> str:
        return f"{self.width}x{self.height}@{self.scale:g}/{self.locale}/ui{self.ui_scale:g}"

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 0.0

    @classmethod
    def from_slug(cls, slug: str) -> "ProfileKey":
        m = re.fullmatch(r"(\d+)x(\d+)@([\d.]+)/([^/]+)/ui([\d.]+)", slug)
        if not m:
            raise ValueError(f"bad profile key: {slug!r}")
        return cls(int(m[1]), int(m[2]), float(m[3]), m[4], float(m[5]))


@dataclass
class CalibrationProfile:
    key: ProfileKey
    regions: dict[str, Region] = field(default_factory=dict)   # "<tool>.<panel>" -> Region
    content: Optional[Rect] = None       # manual override of the game picture inside the capture
    updated: float = 0.0                 # epoch seconds of the last save
    note: str = ""

    def region(self, name: str, default: Optional[Region] = None) -> Optional[Region]:
        return self.regions.get(name, default)

    def to_dict(self) -> dict[str, Any]:
        return {"regions": {k: v.to_dict() for k, v in sorted(self.regions.items())},
                "content": list(self.content.as_tuple()) if self.content else None,
                "updated": self.updated, "note": self.note}

    @classmethod
    def from_dict(cls, key: ProfileKey, data: Mapping[str, Any]) -> "CalibrationProfile":
        """Tolerant of hand-edited or damaged entries: whatever is unreadable is skipped, the rest kept."""
        regions = {}
        raw_regions = data.get("regions")
        for name, raw in (raw_regions.items() if isinstance(raw_regions, Mapping) else ()):
            try:
                regions[str(name)] = Region.from_dict(raw)
            except (KeyError, TypeError, ValueError):
                continue  # one damaged region must not lose the rest of the profile
        content = None
        with contextlib.suppress(TypeError, ValueError):
            content = Rect.of(data["content"]) if data.get("content") else None
            if content is not None and content.empty:
                content = None
        try:
            updated = float(data.get("updated") or 0)
        except (TypeError, ValueError):
            updated = 0.0
        return cls(key, regions, content, updated, str(data.get("note") or ""))


def default_state_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """``$XDG_DATA_HOME/poe2-multitool/capture`` (same data root the shell uses for ``ctx.data_dir``)."""
    env = os.environ if env is None else env
    base = env.get("XDG_DATA_HOME") or str(Path(env.get("HOME") or Path.home()) / ".local/share")
    return Path(base) / APP_DIR / "capture"


class CalibrationStore:
    """Calibration profiles in one JSON file (``<state dir>/calibration.json``), written atomically.

    A corrupt or missing file reads as "no profiles"; the damaged file is kept as ``*.corrupt`` so
    nothing the user tuned is silently destroyed."""
    VERSION = 1

    def __init__(self, path: Optional[str | os.PathLike] = None):
        self.path = Path(path) if path else default_state_dir() / "calibration.json"
        self._lock = threading.RLock()
        self.load_error: str = ""

    def _read(self) -> dict[str, Any]:
        self.load_error = ""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.setdefault("profiles", {}), dict):
                raise ValueError("unexpected structure")
            version = data.get("version", 1)
            if isinstance(version, bool) or not isinstance(version, int):
                raise ValueError(f"bad version field ({version!r})")
            if version > self.VERSION:
                raise ValueError(f"written by a newer version ({version})")
            return data
        except FileNotFoundError:
            return {"version": self.VERSION, "profiles": {}}
        except (OSError, ValueError) as exc:
            self.load_error = f"calibration file unreadable: {exc}"
            self._keep_backup()
            return {"version": self.VERSION, "profiles": {}}

    def _keep_backup(self) -> None:
        """Copy the unreadable file to ``*.corrupt`` before the next save replaces it. An older backup
        with different content is never overwritten (it gets a timestamped sibling instead)."""
        with contextlib.suppress(OSError):
            data = self.path.read_bytes()
            backup = self.path.with_suffix(self.path.suffix + ".corrupt")
            if backup.exists():
                if backup.read_bytes() == data:
                    return
                backup = self.path.with_suffix(f"{self.path.suffix}.corrupt-{int(time.time())}")
            backup.write_bytes(data)

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name, suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=1, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def keys(self) -> list[ProfileKey]:
        with self._lock:
            out = []
            for slug in self._read()["profiles"]:
                with contextlib.suppress(ValueError):
                    out.append(ProfileKey.from_slug(slug))
            return out

    def _get(self, key: ProfileKey) -> Optional[CalibrationProfile]:
        raw = self._read()["profiles"].get(key.slug)
        return CalibrationProfile.from_dict(key, raw) if isinstance(raw, dict) else None

    def get(self, key: ProfileKey) -> Optional[CalibrationProfile]:
        with self._lock:
            return self._get(key)

    def lookup(self, key: ProfileKey) -> tuple[Optional[CalibrationProfile], bool]:
        """-> (profile, exact). Falls back to a profile with the same aspect ratio, locale and UI scale
        (regions are normalised, so they carry across resolutions); ``exact`` is False then and the UI
        should say the calibration is borrowed and offer to re-calibrate."""
        exact = self.get(key)
        if exact is not None:
            return exact, True
        near = [k for k in self.keys() if k.locale == key.locale and abs(k.ui_scale - key.ui_scale) < 1e-6
                and abs(k.aspect - key.aspect) < 0.01]
        if not near:
            return None, False
        near.sort(key=lambda k: (abs(k.scale - key.scale), abs(k.height - key.height)))
        return self.get(near[0]), False

    def _save(self, profile: CalibrationProfile) -> CalibrationProfile:
        data = self._read()
        profile.updated = time.time()
        data["version"] = self.VERSION
        data["profiles"][profile.key.slug] = profile.to_dict()
        self._write(data)
        return profile

    def save(self, profile: CalibrationProfile) -> CalibrationProfile:
        """Write the whole profile (replaces what was stored under its key). Raises ``OSError`` when the
        state directory is not writable."""
        with self._lock:
            return self._save(profile)

    def set_region(self, key: ProfileKey, name: str, region: Region) -> CalibrationProfile:
        """Add or replace one region of a profile (read-modify-write under the store lock, so tools
        calibrating at the same time do not lose each other's regions)."""
        with self._lock:
            profile = self._get(key) or CalibrationProfile(key)
            profile.regions[name] = region
            return self._save(profile)

    def remove_region(self, key: ProfileKey, name: str) -> bool:
        """Forget one calibrated region ("Reset to default" in a calibration UI). -> whether it existed."""
        with self._lock:
            profile = self._get(key)
            if profile is None or profile.regions.pop(name, None) is None:
                return False
            self._save(profile)
            return True

    def delete(self, key: ProfileKey) -> bool:
        with self._lock:
            data = self._read()
            if data["profiles"].pop(key.slug, None) is None:
                return False
            self._write(data)
            return True


# --------------------------------------------------------------------------------------------- session

def detect_session(env: Optional[Mapping[str, str]] = None) -> str:
    """"wayland", "x11" or "none" for the *desktop session* (a Wayland session usually also has
    ``DISPLAY`` through XWayland; that is still "wayland")."""
    env = os.environ if env is None else env
    if env.get("WAYLAND_DISPLAY") or env.get("XDG_SESSION_TYPE") == "wayland":
        return "wayland"
    if env.get("DISPLAY"):
        return "x11"
    return "none"


# ------------------------------------------------------------------------------------------------- X11

def _reconnecting(method):
    """Run an ``X11Capture`` method under its lock and, when the server connection turns out to be dead
    (X server or nested Gamescope restarted), reconnect and run it once more. Anything python-xlib
    raises is reported as ``CaptureError``, never as a raw Xlib exception."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            try:
                result = method(self, *args, **kwargs)
                if not self._lost():
                    return result
            except Exception as exc:
                if not self._lost(exc):
                    if isinstance(exc, CaptureError):
                        raise
                    raise CaptureError(f"X11 request failed: {exc or type(exc).__name__}", "Retry the scan.") from exc
            self._reset()
            try:
                return method(self, *args, **kwargs)
            except CaptureError:
                raise
            except Exception as exc:
                self._reset()
                raise CaptureError(f"lost the X display {self.display_name}: {exc or type(exc).__name__}",
                                   "Check that the display is running, then retry.") from exc
    return wrapper


class X11Capture:
    """Grab the X11 root, a region of it, or one window. Works on X11 desktops, Xvfb and against a
    nested Gamescope / XWayland display (pass its ``display`` name).

    In a Wayland session the XWayland root only shows X11 clients, so ``CaptureManager`` prefers the
    portal there and uses this backend only when asked to grab an X11 game window."""
    name = "x11"

    def __init__(self, display: Optional[str] = None, env: Optional[Mapping[str, str]] = None):
        self._env = dict(os.environ if env is None else env)
        self.display_name = display or self._env.get("DISPLAY") or ""
        self._dpy = None
        self._lock = threading.RLock()
        self._error = ""

    # -- connection ---------------------------------------------------------------------------
    def _connect(self):
        if self._dpy is not None:
            return self._dpy
        if not self.display_name:
            raise CaptureUnavailable("No X11 display in this session.", "Use the portal, or load / paste an image.")
        try:
            from Xlib import display as xdisplay
        except ImportError as exc:
            raise CaptureUnavailable("python-xlib is not installed.", "apt install python3-xlib") from exc
        try:
            self._dpy = xdisplay.Display(self.display_name)
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            raise CaptureError(f"cannot connect to X display {self.display_name}: {self._error}",
                               "Check that the display is running, then retry.") from exc
        self._error = ""
        return self._dpy

    def close(self) -> None:
        with self._lock:
            if self._dpy is not None:
                with contextlib.suppress(Exception):
                    self._dpy.close()
                self._dpy = None

    def _reset(self) -> None:
        self.close()

    def _lost(self, exc: Optional[BaseException] = None) -> bool:
        """True when the cached server connection is dead (python-xlib keeps raising on it forever)."""
        dpy = self._dpy
        if dpy is not None and getattr(getattr(dpy, "display", None), "socket_error", None) is not None:
            return True
        if exc is None or isinstance(exc, CaptureError):
            return False
        return type(exc).__name__ == "ConnectionClosedError" or isinstance(exc, (OSError, EOFError))

    def state(self) -> CapabilityState:
        if not self.display_name:
            return CapabilityState(Capability.UNSUPPORTED, self.name, "No X11 display in this session.",
                                   "Load or paste a screenshot instead.")
        with self._lock:
            try:
                self.screen_rect()       # one round trip: a cached but dead connection is noticed and reopened
            except CaptureUnavailable as exc:
                if shutil.which("import"):
                    return CapabilityState(Capability.AVAILABLE, self.name, "Using ImageMagick for X11 capture.")
                return CapabilityState(Capability.UNSUPPORTED, self.name, str(exc), exc.hint)
            except CaptureError as exc:
                return CapabilityState(Capability.TEMPORARILY_UNAVAILABLE, self.name, str(exc), exc.hint)
        detail = f"X11 display {self.display_name}"
        if self._env.get("WAYLAND_DISPLAY"):
            detail += " (XWayland: only X11 windows are visible)"
        return CapabilityState(Capability.AVAILABLE, self.name, detail)

    # -- geometry / windows -------------------------------------------------------------------
    @_reconnecting
    def screen_rect(self) -> Rect:
        geo = self._connect().screen().root.get_geometry()
        return Rect(0, 0, geo.width, geo.height)

    def _window(self, window: Any):
        dpy = self._connect()
        return dpy.create_resource_object("window", int(window)) if isinstance(window, int) else window

    @_reconnecting
    def window_rect(self, window: int) -> Rect:
        """Absolute rectangle of a window on the root (client area, without WM decorations)."""
        with self._lock:
            dpy = self._connect()
            win = self._window(window)
            try:
                geo = win.get_geometry()
                pos = dpy.screen().root.translate_coords(win, 0, 0)
            except Exception as exc:
                raise CaptureError(f"window 0x{int(window):x} is gone", "Select the game window again.") from exc
            return Rect(pos.x, pos.y, geo.width, geo.height)

    def _title(self, win) -> str:
        dpy = self._dpy
        for atom_name, kind in (("_NET_WM_NAME", "UTF8_STRING"), ("WM_NAME", None)):
            try:
                prop = win.get_full_property(dpy.intern_atom(atom_name),
                                             dpy.intern_atom(kind) if kind else 0)  # 0 = AnyPropertyType
            except Exception:
                prop = None
            if prop is not None and prop.value is not None:
                value = prop.value
                if isinstance(value, bytes):
                    return value.decode("utf-8", "replace")
                if isinstance(value, str):
                    return value
        return ""

    @_reconnecting
    def list_windows(self) -> list[dict[str, Any]]:
        """Viewable top-level client windows: ``{"id", "title", "class", "rect"}``, bottom to top."""
        from Xlib import X
        with self._lock:
            dpy = self._connect()
            root = dpy.screen().root
            ids: list[int] = []
            with contextlib.suppress(Exception):
                prop = root.get_full_property(dpy.intern_atom("_NET_CLIENT_LIST_STACKING"), X.AnyPropertyType) \
                    or root.get_full_property(dpy.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
                if prop is not None:
                    ids = [int(v) for v in prop.value]
            if not ids:  # no EWMH window manager (Xvfb, bare Gamescope): walk the tree
                def walk(win, depth):
                    try:
                        children = win.query_tree().children
                    except Exception:
                        return
                    for child in children:
                        ids.append(child.id)
                        if depth < 2:
                            walk(child, depth + 1)
                walk(root, 0)
            out = []
            for wid in ids:
                win = dpy.create_resource_object("window", wid)
                try:
                    attrs = win.get_attributes()
                    if attrs.map_state != X.IsViewable:
                        continue
                    title = self._title(win)
                    cls = win.get_wm_class() or ()
                    rect = self.window_rect(wid)
                except Exception:
                    continue
                if not title and not cls:
                    continue
                out.append({"id": wid, "title": title, "class": "/".join(cls), "rect": rect})
            return out

    def find_window(self, pattern: str = GAME_WINDOW_PATTERN) -> Optional[int]:
        """Id of the topmost viewable window whose title or class matches ``pattern`` (regex, case-insensitive)."""
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise CaptureError(f"bad window pattern {pattern!r}: {exc}", "Fix the game window pattern.") from exc
        matches = [w for w in self.list_windows() if rx.search(w["title"]) or rx.search(w["class"])]
        return matches[-1]["id"] if matches else None

    @_reconnecting
    def occluders(self, window: int) -> list[Rect]:
        """Rectangles of viewable windows stacked above ``window`` that overlap it (own overlay, a
        browser, a notification). Empty list = the grab shows only the window."""
        from Xlib import X
        with self._lock:
            dpy = self._connect()
            root = dpy.screen().root
            target = self.window_rect(window)
            # Find the root child that is, or contains, the window (reparenting WMs wrap clients).
            top = self._window(window)
            try:
                while True:
                    tree = top.query_tree()
                    if tree.parent is None or tree.parent.id == root.id or tree.parent == 0:
                        break
                    top = tree.parent
                siblings = root.query_tree().children  # bottom-most first
            except Exception as exc:
                raise CaptureError(f"window 0x{int(window):x} is gone", "Select the game window again.") from exc
            above, seen = [], False
            for sib in siblings:
                if sib.id == top.id:
                    seen = True
                    continue
                if not seen:
                    continue
                try:
                    attrs = sib.get_attributes()
                    if attrs.map_state != X.IsViewable or getattr(attrs, "win_class", X.InputOutput) == X.InputOnly:
                        continue
                    geo = sib.get_geometry()
                except Exception:
                    continue
                overlap = Rect(geo.x, geo.y, geo.width, geo.height).intersect(target)
                if not overlap.empty:
                    above.append(overlap)
            return above

    # -- grabbing -----------------------------------------------------------------------------
    def grab(self, rect: Optional[Any] = None, window: Optional[int] = None) -> Frame:
        """Capture ``rect`` (root coordinates; default the whole screen) or ``window`` (its visible
        rectangle on the root, so child surfaces are included). A window frame carries
        ``meta["window"]``, ``meta["window_rect"]`` and ``meta["occluded"]``."""
        with self._lock:
            meta: dict[str, Any] = {"display": self.display_name}
            try:
                screen = self.screen_rect()
            except CaptureUnavailable:
                if not self.display_name:
                    raise
                return self._grab_import(Rect.of(rect) if rect is not None else None, meta)
            if window is not None:
                wrect = self.window_rect(window)
                area = wrect if rect is None else Rect.of(rect).translate(wrect.x, wrect.y).intersect(wrect)
                meta.update(window=int(window), window_rect=wrect.as_tuple(),
                            occluded=bool(self.occluders(window)))
            else:
                area = screen if rect is None else Rect.of(rect)
            area = area.intersect(screen)
            if area.empty:
                raise CaptureError("The requested area is off screen.", "Move the game onto a monitor and retry.")
            try:
                pixels = self._get_image(area)
            except CaptureError:
                raise
            except Exception as exc:
                self._reset()
                raise CaptureError(f"X11 grab failed: {exc or type(exc).__name__}", "Retry the scan.") from exc
            return Frame(pixels, "x11", origin=(area.x, area.y), meta=meta)

    def _get_image(self, area: Rect) -> np.ndarray:
        from Xlib import X
        dpy = self._connect()
        root = dpy.screen().root
        raw = root.get_image(area.x, area.y, area.w, area.h, X.ZPixmap, 0xFFFFFFFF)
        data = raw.data if isinstance(raw.data, (bytes, bytearray)) else raw.data.encode("latin-1")
        bpp = len(data) // (area.w * area.h) if area.w * area.h else 0
        if bpp == 4:
            arr = np.frombuffer(data, dtype=np.uint8, count=area.w * area.h * 4).reshape(area.h, area.w, 4)
            if dpy.display.info.image_byte_order == X.MSBFirst:
                return arr[:, :, (1, 2, 3)].copy()   # XRGB
            return arr[:, :, (2, 1, 0)].copy()       # BGRX
        if bpp == 3:
            arr = np.frombuffer(data, dtype=np.uint8, count=area.w * area.h * 3).reshape(area.h, area.w, 3)
            return arr[:, :, ::-1].copy()
        raise RuntimeError(f"unsupported X image layout ({bpp} bytes per pixel, depth {raw.depth})")

    def _grab_import(self, area: Optional[Rect], meta: dict[str, Any]) -> Frame:
        """ImageMagick fallback for unusual visuals or a missing python-xlib."""
        if not shutil.which("import"):
            raise CaptureUnavailable("X11 capture needs python-xlib or ImageMagick.",
                                     "apt install python3-xlib (or imagemagick)")
        cmd = ["import", "-silent", "-window", "root"]
        if area is not None:
            cmd += ["-crop", f"{area.w}x{area.h}+{area.x}+{area.y}", "+repage"]
        cmd.append("png:-")
        env = dict(self._env, DISPLAY=self.display_name)
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=15, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CaptureError(f"ImageMagick grab failed: {exc}", "Retry the scan.") from exc
        if proc.returncode != 0 or not proc.stdout:
            message = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
            raise CaptureError(f"ImageMagick grab failed: {message[0]}", "Retry the scan.")
        frame = frame_from_bytes(proc.stdout, "x11", **meta, helper="import")
        frame.origin = (area.x, area.y) if area is not None else (0, 0)
        return frame


# ---------------------------------------------------------------------------------------------- portal

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"
SCREENSHOT = "org.freedesktop.portal.Screenshot"
SOURCE_MONITOR, SOURCE_WINDOW = 1, 2
CURSOR_HIDDEN = 1
PERSIST_UNTIL_REVOKED = 2


class PortalError(CaptureError):
    """D-Bus level failure talking to the portal."""


class PortalNoAnswer(PortalError):
    """The consent dialog was left unanswered or dismissed without a choice."""


class GioPortalTransport:
    """The D-Bus side of the portal, isolated so the state machine can be tested without a desktop.

    Every ``request`` performs the portal Request/Response handshake: subscribe to the predicted
    request path, call the method, then wait for ``Response(code, results)``. It runs a private
    GLib main context, so it may be called from a worker thread and never re-enters the GTK loop."""

    def __init__(self, bus_address: Optional[str] = None):
        self._address = bus_address
        self._conn = None
        self._lock = threading.Lock()

    def _connection(self):
        with self._lock:
            if self._conn is not None and not self._conn.is_closed():
                return self._conn
            try:
                import gi
                gi.require_version("Gio", "2.0")
                from gi.repository import Gio
            except (ImportError, ValueError) as exc:
                raise CaptureUnavailable("PyGObject (Gio) is not available.", "apt install python3-gi") from exc
            try:
                if self._address:
                    flags = (Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                             | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION)
                    self._conn = Gio.DBusConnection.new_for_address_sync(self._address, flags, None, None)
                else:
                    self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except Exception as exc:
                raise CaptureUnavailable(f"No D-Bus session bus: {_gerror(exc)}",
                                         "Screen capture through the portal needs a desktop session.") from exc
            return self._conn

    # -- queries ------------------------------------------------------------------------------
    def property(self, interface: str, name: str) -> Any:
        """A portal interface property (``version``, ``AvailableSourceTypes``...), or None when the
        portal service or that interface is missing."""
        from gi.repository import Gio, GLib
        try:
            conn = self._connection()
            reply = conn.call_sync(PORTAL_BUS, PORTAL_PATH, "org.freedesktop.DBus.Properties", "Get",
                                   GLib.Variant("(ss)", (interface, name)), GLib.VariantType("(v)"),
                                   Gio.DBusCallFlags.NONE, 3000, None)
            return reply.unpack()[0]
        except CaptureError:
            return None
        except Exception:
            return None

    # -- calls --------------------------------------------------------------------------------
    def request(self, interface: str, method: str, signature: str, args: tuple,
                options: Mapping[str, tuple[str, Any]], timeout: float = 120.0) -> tuple[int, dict]:
        """Call a Request-returning portal method. ``signature`` describes ``args`` only (the trailing
        ``a{sv}`` options are appended). ``options`` maps name -> (variant signature, value).
        Returns ``(response code, results)``: 0 success, 1 cancelled by the user, 2 ended otherwise."""
        from gi.repository import Gio, GLib
        conn = self._connection()
        token = "poe2mt_" + uuid.uuid4().hex[:16]
        sender = (conn.get_unique_name() or ":0").lstrip(":").replace(".", "_")
        path = f"{PORTAL_PATH}/request/{sender}/{token}"
        opts = {key: GLib.Variant(sig, value) for key, (sig, value) in options.items()}
        opts["handle_token"] = GLib.Variant("s", token)
        params = GLib.Variant(f"({signature}a{{sv}})", (*args, opts))

        box: dict[str, Any] = {}
        context = GLib.MainContext.new()
        context.push_thread_default()
        subs: list[int] = []

        def on_response(_conn, _sender, _path, _iface, _signal, parameters, *_):
            code, results = parameters.unpack()
            box.setdefault("response", (int(code), dict(results)))

        def subscribe(object_path: str) -> None:
            subs.append(conn.signal_subscribe(PORTAL_BUS, "org.freedesktop.portal.Request", "Response",
                                              object_path, None, Gio.DBusSignalFlags.NONE, on_response))
        try:
            subscribe(path)
            try:
                reply = conn.call_sync(PORTAL_BUS, PORTAL_PATH, interface, method, params,
                                       GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, 30000, None)
            except Exception as exc:
                raise PortalError(f"{interface.rsplit('.', 1)[-1]}.{method} failed: {_gerror(exc)}",
                                  "Check that xdg-desktop-portal and a desktop backend are running.") from exc
            handle = reply.unpack()[0]
            if handle != path:  # portals older than 0.9 pick their own path
                subscribe(handle)
            tick = GLib.timeout_source_new(100)
            tick.set_callback(lambda *_: True)
            tick.attach(context)
            deadline = time.monotonic() + timeout
            try:
                while "response" not in box:
                    if time.monotonic() > deadline:
                        with contextlib.suppress(Exception):
                            conn.call_sync(PORTAL_BUS, handle, "org.freedesktop.portal.Request", "Close", None,
                                           None, Gio.DBusCallFlags.NONE, 2000, None)
                        raise PortalNoAnswer(f"No answer from the portal after {timeout:g}s.",
                                          "Look for a system dialog asking to share the screen, then retry.")
                    context.iteration(True)
            finally:
                tick.destroy()
            return box["response"]
        finally:
            for sub in subs:
                conn.signal_unsubscribe(sub)
            context.pop_thread_default()

    def open_pipewire_remote(self, session: str) -> int:
        from gi.repository import Gio, GLib
        conn = self._connection()
        try:
            reply, fds = conn.call_with_unix_fd_list_sync(
                PORTAL_BUS, PORTAL_PATH, SCREENCAST, "OpenPipeWireRemote", GLib.Variant("(oa{sv})", (session, {})),
                GLib.VariantType("(h)"), Gio.DBusCallFlags.NONE, 10000, None, None)
            return fds.get(reply.unpack()[0])
        except Exception as exc:
            raise PortalError(f"OpenPipeWireRemote failed: {_gerror(exc)}", "Start screen sharing again.") from exc

    def watch_session(self, session: str, callback: Callable[[], None]) -> Callable[[], None]:
        """Call ``callback`` when the portal closes the session (user pressed Stop, compositor restart).
        The signal is delivered by the main context that is current here: the GTK loop in the app."""
        from gi.repository import Gio
        conn = self._connection()

        def on_closed(*_):
            callback()
        sub = conn.signal_subscribe(PORTAL_BUS, "org.freedesktop.portal.Session", "Closed", session, None,
                                    Gio.DBusSignalFlags.NONE, on_closed)
        return lambda: conn.signal_unsubscribe(sub)

    def close_session(self, session: str) -> None:
        from gi.repository import Gio
        with contextlib.suppress(Exception):
            self._connection().call_sync(PORTAL_BUS, session, "org.freedesktop.portal.Session", "Close", None,
                                         None, Gio.DBusCallFlags.NONE, 3000, None)


def _gerror(exc: Exception) -> str:
    text = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    return re.sub(r"^GDBus\.Error:[\w.]+:\s*", "", text)


def gst_stream_reader(fd: int, node: int, timeout: float = 8.0, serial: Optional[int] = None) -> bytes:
    """Read one frame of PipeWire node ``node`` through ``gst-launch-1.0`` and return it PNG-encoded.
    ``serial`` is the stream's ``pipewire-serial`` (ScreenCast v6+), preferred over the reusable node id.

    Adapter seam: needs ``gstreamer1.0-tools`` + ``gstreamer1.0-pipewire`` (not on the dev box, so this
    path is exercised only through an injected reader in tests). Raises ``CaptureUnavailable`` when the
    helper is missing so ``PortalCapture`` can fall back to the Screenshot portal."""
    tool = shutil.which("gst-launch-1.0")
    if not tool:
        raise CaptureUnavailable("GStreamer is needed to read the shared screen.",
                                 "apt install gstreamer1.0-tools gstreamer1.0-pipewire")
    target = f"target-object={serial}" if serial is not None else f"path={node}"
    cmd = [tool, "-q", "pipewiresrc", f"fd={fd}", target, "num-buffers=1", "!", "videoconvert", "!",
           "pngenc", "snapshot=false", "!", "fdsink", "fd=1"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, pass_fds=(fd,))
    except subprocess.TimeoutExpired as exc:
        raise CaptureError("The shared screen produced no frame in time.", "Retry the scan.") from exc
    except OSError as exc:
        raise CaptureUnavailable(f"GStreamer could not be started: {exc}") from exc
    data = proc.stdout
    if proc.returncode != 0 or not data:
        message = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no frame"]
        if b"no element" in proc.stderr.lower():
            raise CaptureUnavailable("The GStreamer PipeWire plug-in is missing.",
                                     "apt install gstreamer1.0-pipewire")
        raise CaptureError(f"Reading the shared screen failed: {message[0]}", "Retry the scan.")
    return data


def stream_reader_available() -> bool:
    return shutil.which("gst-launch-1.0") is not None


class PortalCapture:
    """xdg-desktop-portal capture with explicit consent.

    ``request_access()`` runs ScreenCast ``CreateSession -> SelectSources -> Start ->
    OpenPipeWireRemote`` (the system dialog appears during ``Start``), remembers the restore token so
    the next launch does not ask again, and watches for the session being closed. When the ScreenCast
    interface or the PipeWire reader is missing it switches to the Screenshot portal: one request per
    grab, no session.

    States: UNSUPPORTED (no portal) -> USER_ACTION_REQUIRED (ask) -> AVAILABLE; DENIED when the user
    cancels; TEMPORARILY_UNAVAILABLE on portal errors; back to USER_ACTION_REQUIRED on revocation.
    """
    name = "portal"

    def __init__(self, transport: Any = None, *, state_path: Optional[str | os.PathLike] = None,
                 stream_reader: Optional[Callable[[int, int], bytes]] = None,
                 reader_available: Optional[Callable[[], bool]] = None):
        self.transport = transport if transport is not None else GioPortalTransport()
        self.state_path = Path(state_path) if state_path else default_state_dir() / "portal.json"
        self._reader = stream_reader or gst_stream_reader
        self._reader_available = reader_available or (stream_reader_available if stream_reader is None
                                                      else (lambda: True))
        self._lock = threading.RLock()
        self._listeners: list[Callable[[CapabilityState], None]] = []
        self._state: Optional[CapabilityState] = None
        self.mode: str = ""                # "screencast" | "screenshot" once access was requested
        self.session: Optional[str] = None
        self.streams: list[tuple[int, dict]] = []
        self._fd: Optional[int] = None
        self._unwatch: Optional[Callable[[], None]] = None
        self._revoked = False              # Closed signal seen while a grab held the lock

    # -- state --------------------------------------------------------------------------------
    def subscribe(self, callback: Callable[[CapabilityState], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def _set(self, state: Capability, detail: str = "", hint: str = "") -> CapabilityState:
        new = CapabilityState(state, self.name, detail, hint)
        changed = new != self._state
        self._state = new
        if changed:
            for callback in list(self._listeners):
                with contextlib.suppress(Exception):
                    callback(new)
        return new

    def probe(self) -> CapabilityState:
        """Query the portal (cheap, a couple of property reads) and return the current state."""
        # Decisions and live sessions stand until request_access()/close() change them; only
        # "unknown", "unsupported" and "temporarily unavailable" are worth asking the bus again.
        # That answer needs no lock, so polling the state never waits for a grab in flight.
        def settled() -> Optional[CapabilityState]:
            current = self._state
            if current and (self.session or current.state in (
                    Capability.DENIED, Capability.USER_ACTION_REQUIRED, Capability.AVAILABLE)):
                return current
            return None
        self._try_finish_revocation()
        known = settled()
        if known is not None:
            return known
        with self._lock:
            known = settled()
            if known is not None:
                return known
            cast = self.transport.property(SCREENCAST, "version")
            shot = self.transport.property(SCREENSHOT, "version")
            if cast is None and shot is None:
                return self._set(Capability.UNSUPPORTED, "No screen-capture portal in this session.",
                                 "Install xdg-desktop-portal and your desktop's backend, or load / paste an image.")
            how = "screen sharing" if cast is not None and self._reader_available() else "screenshots"
            return self._set(Capability.USER_ACTION_REQUIRED, f"Permission is needed for {how}.",
                             "Press Enable capture and allow it in the system dialog.")

    def state(self) -> CapabilityState:
        self._try_finish_revocation()
        return self._state or self.probe()

    def _try_finish_revocation(self) -> None:
        """Apply a revocation seen while a grab held the lock, if the lock is free now (never waits)."""
        if self._revoked and self._lock.acquire(blocking=False):
            try:
                if self._revoked:
                    self._finish_revocation()
            finally:
                self._lock.release()

    @property
    def active(self) -> bool:
        return self.session is not None or (self.mode == "screenshot" and bool(self._state)
                                            and self._state.state is Capability.AVAILABLE)

    # -- persistence of the restore token -----------------------------------------------------
    def _load_token(self) -> str:
        try:
            return str(json.loads(self.state_path.read_text(encoding="utf-8")).get("restore_token") or "")
        except (OSError, ValueError, AttributeError):
            return ""

    def _save_token(self, token: str) -> None:
        with contextlib.suppress(OSError):
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            # The token re-opens screen sharing without a dialog: readable by this user only.
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"restore_token": token}))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_path)

    def forget(self) -> None:
        """Drop the stored grant so the next request shows the system dialog again."""
        with contextlib.suppress(OSError):
            self.state_path.unlink()

    # -- consent ------------------------------------------------------------------------------
    def request_access(self, *, source_types: int = SOURCE_MONITOR | SOURCE_WINDOW, parent_window: str = "",
                       timeout: float = 120.0, prefer: Optional[str] = None) -> CapabilityState:
        """Ask the user for capture permission. Blocks while the system dialog is open.
        ``prefer="screenshot"`` skips ScreenCast. Returns the resulting state (never raises for a refusal)."""
        with self._lock:
            self._teardown()
            self._revoked = False
            cast = self.transport.property(SCREENCAST, "version")
            shot = self.transport.property(SCREENSHOT, "version")
            if cast is None and shot is None:
                return self._set(Capability.UNSUPPORTED, "No screen-capture portal in this session.",
                                 "Install xdg-desktop-portal and your desktop's backend, or load / paste an image.")
            use_cast = cast is not None and prefer != "screenshot" and self._reader_available()
            if not use_cast:
                if shot is None:
                    return self._set(Capability.UNSUPPORTED, "Screen sharing needs the GStreamer PipeWire plug-in.",
                                     "apt install gstreamer1.0-tools gstreamer1.0-pipewire")
                self.mode = "screenshot"
                return self._set(Capability.AVAILABLE, "Using one-shot screenshots; the desktop may ask each time.")
            try:
                return self._start_screencast(int(cast), source_types, parent_window, timeout)
            except CaptureDenied as exc:
                return self._set(Capability.DENIED, str(exc), exc.hint)
            except PortalNoAnswer as exc:
                return self._set(Capability.TEMPORARILY_UNAVAILABLE, str(exc), exc.hint)
            except CaptureError as exc:
                self._teardown()
                if shot is not None:   # the ScreenCast machinery itself failed: screenshots still work
                    self.mode = "screenshot"
                    return self._set(Capability.AVAILABLE, f"Screen sharing failed ({exc}); using screenshots.")
                return self._set(Capability.TEMPORARILY_UNAVAILABLE, str(exc), exc.hint or "Retry in a moment.")

    def _start_screencast(self, version: int, source_types: int, parent: str, timeout: float) -> CapabilityState:
        t = self.transport
        session_token = "poe2mt_" + uuid.uuid4().hex[:16]
        code, results = t.request(SCREENCAST, "CreateSession", "", (),
                                  {"session_handle_token": ("s", session_token)}, timeout=30.0)
        if code != 0 or not results.get("session_handle"):
            raise PortalError("The portal refused to create a capture session.", "Retry in a moment.")
        session = str(results["session_handle"])
        token = ""
        try:
            available = t.property(SCREENCAST, "AvailableSourceTypes")
            types = source_types & int(available) if available else source_types
            options: dict[str, tuple[str, Any]] = {"types": ("u", types or SOURCE_MONITOR), "multiple": ("b", False)}
            if version >= 2:
                modes = t.property(SCREENCAST, "AvailableCursorModes")
                if modes is None or int(modes) & CURSOR_HIDDEN:
                    options["cursor_mode"] = ("u", CURSOR_HIDDEN)
            if version >= 4:
                options["persist_mode"] = ("u", PERSIST_UNTIL_REVOKED)
                token = self._load_token()
                if token:
                    options["restore_token"] = ("s", token)
            code, _ = t.request(SCREENCAST, "SelectSources", "o", (session,), options, timeout=30.0)
            if code != 0:
                raise PortalError("The portal rejected the source selection.", "Retry in a moment.")
            code, results = t.request(SCREENCAST, "Start", "os", (session, parent), {}, timeout=timeout)
            if token and not results.get("restore_token"):
                self.forget()        # restore tokens are single-use: ours is spent and was not replaced
            if code == 1:
                raise CaptureDenied("Screen sharing was declined.",
                                    "Press Enable capture to ask again, or load / paste a screenshot.")
            if code != 0:
                raise PortalNoAnswer("The screen-sharing dialog was closed without a choice.",
                                     "Press Enable capture to ask again.")
            streams = [(int(node), dict(props)) for node, props in (results.get("streams") or ())]
            if not streams:
                raise PortalError("The portal returned no stream.", "Pick a monitor or window in the dialog.")
            fd = t.open_pipewire_remote(session)
        except BaseException:
            with contextlib.suppress(Exception):
                t.close_session(session)
            raise
        if results.get("restore_token"):
            self._save_token(str(results["restore_token"]))
        self.session, self.streams, self._fd, self.mode = session, streams, fd, "screencast"
        self._unwatch = t.watch_session(session, self._on_closed)
        size = streams[0][1].get("size")
        what = {SOURCE_MONITOR: "monitor", SOURCE_WINDOW: "window"}.get(streams[0][1].get("source_type"), "screen")
        detail = f"Sharing a {what}" + (f" ({size[0]}x{size[1]})" if size else "")
        return self._set(Capability.AVAILABLE, detail)

    # -- revocation ---------------------------------------------------------------------------
    def _teardown(self) -> None:
        if self._unwatch:
            with contextlib.suppress(Exception):
                self._unwatch()
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
        self._unwatch, self._fd, self.session, self.streams = None, None, None, []

    def _on_closed(self) -> None:
        """The portal ended the session: stop the stream and tell listeners scans are off.

        This runs on the GTK loop, so it never waits for the capture lock: when a grab is in flight
        on a worker thread, the flag is left for that grab to finish the teardown (it then raises
        ``CaptureRevoked``) instead of freezing the UI for the length of the read."""
        self._revoked = True
        self._try_finish_revocation()

    def _finish_revocation(self) -> None:
        self._revoked = False
        if self.session is None:
            return
        self._teardown()
        self._set(Capability.USER_ACTION_REQUIRED, "Screen sharing was stopped.",
                  "Press Enable capture to share again. Text tools keep working.")

    def close(self) -> None:
        """Stop capturing on the user's request (also called at shutdown)."""
        with self._lock:
            session = self.session
            self._teardown()
            if session:
                self.transport.close_session(session)
            if self._state and self._state.state is not Capability.UNSUPPORTED:
                self.mode = ""
                self._set(Capability.USER_ACTION_REQUIRED, "Capture is off.", "Press Enable capture to turn it on.")

    # -- grabbing -----------------------------------------------------------------------------
    def grab(self, rect: Optional[Any] = None, *, timeout: float = 60.0) -> Frame:
        """One fresh frame of the shared monitor/window (cropped to ``rect`` in stream pixels)."""
        with self._lock:
            if self.mode == "screencast":
                if self._revoked:
                    self._finish_revocation()
                if self.session is None or self._fd is None:
                    raise CaptureRevoked("Screen sharing was stopped.", "Press Enable capture to share again.")
                node, props = self.streams[0]
                try:
                    if self._reader is gst_stream_reader and props.get("pipewire-serial") is not None:
                        data = gst_stream_reader(self._fd, node, serial=int(props["pipewire-serial"]))
                    else:
                        data = self._reader(self._fd, node)
                except CaptureUnavailable as exc:
                    # The stream cannot be read on this machine at all (GStreamer PipeWire plug-in
                    # missing): keep scans working through the Screenshot portal instead of failing forever.
                    self._reader_fallback(exc)
                except CaptureError as exc:
                    if self._revoked:
                        self._finish_revocation()
                        raise CaptureRevoked("Screen sharing was stopped.",
                                             "Press Enable capture to share again.") from exc
                    raise
                except Exception as exc:
                    if self._revoked:
                        self._finish_revocation()
                        raise CaptureRevoked("Screen sharing was stopped.",
                                             "Press Enable capture to share again.") from exc
                    raise CaptureError(f"Reading the shared screen failed: {exc}", "Retry the scan.") from exc
                if self._revoked:            # the user pressed Stop while this frame was being read
                    self._finish_revocation()
                    raise CaptureRevoked("Screen sharing was stopped.", "Press Enable capture to share again.")
                frame = frame_from_bytes(data, "portal-screencast", node=node, stream=_plain(props))
                size = props.get("size")
                with contextlib.suppress(TypeError, ValueError, IndexError, ZeroDivisionError):
                    # stream "size" is in compositor (logical) pixels; the buffer may be larger
                    scale = frame.width / float(size[0])
                    if 0.25 <= scale <= 8:
                        frame.scale = round(scale, 4)
            elif self.mode == "screenshot":
                frame = self._screenshot(timeout)
            else:
                raise CaptureRevoked("Capture permission has not been granted.", "Press Enable capture first.")
        return frame.crop(rect) if rect is not None else frame

    def _reader_fallback(self, exc: CaptureError) -> None:
        session = self.session
        self._teardown()
        if session:
            self.transport.close_session(session)
        if self.transport.property(SCREENSHOT, "version") is None:
            self.mode = ""
            self._set(Capability.UNSUPPORTED, str(exc), exc.hint or "Load or paste a screenshot instead.")
            raise exc
        self.mode = "screenshot"
        self._reader_available = lambda: False      # do not start another unreadable ScreenCast session
        self._set(Capability.AVAILABLE, f"Screen sharing cannot be read here ({exc}); using screenshots.", exc.hint)
        raise CaptureError("Screen capture switched to screenshots.", "Press Scan again.") from exc

    def _screenshot(self, timeout: float) -> Frame:
        try:
            code, results = self.transport.request(SCREENSHOT, "Screenshot", "s", ("",),
                                                   {"interactive": ("b", False), "modal": ("b", False)},
                                                   timeout=timeout)
        except CaptureError as exc:
            self._set(Capability.TEMPORARILY_UNAVAILABLE, str(exc), exc.hint or "Retry in a moment.")
            raise
        if code == 1:
            self._set(Capability.DENIED, "The screenshot was declined.",
                      "Allow screenshots for this app in the system settings, or load / paste an image.")
            raise CaptureDenied("The screenshot was declined.", self._state.hint)
        uri = str(results.get("uri") or "")
        if code != 0 or not uri:
            self._set(Capability.TEMPORARILY_UNAVAILABLE, "The desktop did not return a screenshot.", "Retry the scan.")
            raise CaptureError("The desktop did not return a screenshot.", "Retry the scan.")
        parsed = urlparse(uri)
        if parsed.scheme not in ("file", "") or not parsed.path:
            self._set(Capability.TEMPORARILY_UNAVAILABLE, "The desktop returned a screenshot this app cannot read.",
                      "Retry the scan, or load / paste a screenshot.")
            raise CaptureError(f"The desktop returned an unsupported screenshot location ({parsed.scheme}).",
                               "Retry the scan, or load / paste a screenshot.")
        path = Path(unquote(parsed.path))
        try:
            frame = frame_from_bytes(path.read_bytes(), "portal-screenshot", uri=uri)
        except OSError as exc:
            raise CaptureError(f"The screenshot file could not be read: {exc.strerror or exc}", "Retry the scan.") from exc
        finally:
            with contextlib.suppress(OSError):
                path.unlink()  # the portal wrote this file for this request only; do not litter ~/Pictures
        if not (self._state and self._state.state is Capability.AVAILABLE):
            self._set(Capability.AVAILABLE, "Using one-shot screenshots; the desktop may ask each time.")
        return frame


def _plain(value: Any) -> Any:
    """Make portal results JSON-friendly (tuples -> lists, unknown objects -> str)."""
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# --------------------------------------------------------------------------------------------- manager

class CaptureManager:
    """What tools use. Chooses the live backend for the session, exposes capability states, tells
    listeners when scanning becomes (un)available and hides the tool's own overlay before sampling.

        manager = CaptureManager()
        if not manager.state().available:
            manager.request_access()          # worker thread: may show the system consent dialog
        frame = manager.grab()                # raises CaptureError (with .hint) on failure
        frame = manager.load("shot.png")      # manual path, always available
    """

    def __init__(self, *, env: Optional[Mapping[str, str]] = None, state_dir: Optional[str | os.PathLike] = None,
                 x11: Optional[X11Capture] = None, portal: Optional[PortalCapture] = None,
                 settle: float = 0.08):
        self.env = dict(os.environ if env is None else env)
        self.state_dir = Path(state_dir) if state_dir else default_state_dir(self.env)
        self.session = detect_session(self.env)
        self.x11 = x11 if x11 is not None else X11Capture(env=self.env)
        self.portal = portal if portal is not None else PortalCapture(state_path=self.state_dir / "portal.json")
        self.gamescope_socket = ""
        self.calibration = CalibrationStore(self.state_dir / "calibration.json")
        self.settle = settle
        self._hooks: list[tuple[Callable[[], Any], Callable[[], Any]]] = []
        self._listeners: list[Callable[[CapabilityState], None]] = []
        self._last: Optional[CapabilityState] = None
        self._announced: Optional[CapabilityState] = None
        self._notify_lock = threading.RLock()
        self._lock = threading.RLock()
        self.portal.subscribe(lambda _state: self._notify())

    # -- capability ---------------------------------------------------------------------------
    def capabilities(self) -> dict[str, CapabilityState]:
        """State per source: ``x11``, ``portal``, ``clipboard``, ``file`` (always available)."""
        portal = self.portal.probe() if self.session == "wayland" or self.portal.active else CapabilityState(
            Capability.UNSUPPORTED, "portal", "Not used in an X11 session.")
        return {"x11": self.x11.state(), "portal": portal, "clipboard": clipboard_state(self.env),
                "file": CapabilityState(Capability.AVAILABLE, "file", "Load a screenshot from disk.")}

    def set_gamescope_socket(self, socket: str) -> None:
        self.gamescope_socket = socket
        self._notify()

    def live_backend(self) -> str:
        """Choose the capture source for the attached game or desktop session."""
        if self.gamescope_socket and shutil.which("gamescopectl"):
            return "gamescope"
        if self.session == "wayland":
            return "portal"
        return "x11" if self.session == "x11" else ""

    def state(self) -> CapabilityState:
        """State of live capture. Not AVAILABLE => disable scan buttons and offer load / paste."""
        backend = self.live_backend()
        if backend == "gamescope":
            state = CapabilityState(Capability.AVAILABLE, "gamescope", "Capture the frame rendered by Gamescope.")
        elif backend == "portal":
            state = self.portal.probe()
            if state.state is Capability.UNSUPPORTED and self.x11.display_name:
                x = self.x11.state()
                if x.available:  # no portal at all (bare compositor, Gamescope): XWayland is what we have
                    state = x
        elif backend == "x11":
            state = self.x11.state()
        else:
            state = CapabilityState(Capability.UNSUPPORTED, "", "No graphical session found.",
                                    "Load a screenshot file instead.")
        self._last = state
        return state

    @property
    def last_state(self) -> Optional[CapabilityState]:
        """The state from the most recent ``state()`` / notification, without asking any backend
        (None before the first check). Safe to read on the GTK thread; ``state()`` may block briefly."""
        return self._last

    @property
    def scans_enabled(self) -> bool:
        return self.state().available

    def subscribe(self, callback: Callable[[CapabilityState], None]) -> Callable[[], None]:
        """``callback(state)`` runs whenever live capture changes state (grant, denial, revocation).
        It is called on whichever thread noticed the change: marshal to the GTK thread before touching widgets."""
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def _notify(self) -> None:
        # Compared with what listeners were last told (not with ``_last``, which any poller of
        # ``state()`` refreshes), so a concurrent ``state()`` call cannot swallow a change.
        state = self.state()      # outside the lock: it may wait for a backend lock (no lock-order cycle)
        with self._notify_lock:
            if state == self._announced:
                return
            self._announced = state
            for callback in list(self._listeners):
                with contextlib.suppress(Exception):
                    callback(state)

    def request_access(self, **options: Any) -> CapabilityState:
        """Ask for capture permission where the session needs it (portal). X11 needs none."""
        if self.live_backend() == "portal" and self.portal.probe().state is not Capability.UNSUPPORTED:
            self.portal.request_access(**options)
        self._notify()
        return self.state()

    def stop(self) -> None:
        """Stop any capture session (user turned scanning off, or the app is closing)."""
        self.portal.close()
        self.x11.close()
        self._notify()

    # -- own overlay --------------------------------------------------------------------------
    def add_overlay_hook(self, hide: Callable[[], Any], show: Callable[[], Any]) -> Callable[[], None]:
        """Register callbacks that hide / re-show the tool's own overlay around a grab, so a monitor
        capture never reads our own panel. They run on the grabbing thread; GTK callers should wrap
        them to hop to the main loop and return once the surface is unmapped."""
        pair = (hide, show)
        self._hooks.append(pair)
        return lambda: self._hooks.remove(pair) if pair in self._hooks else None

    @contextlib.contextmanager
    def overlay_hidden(self) -> Iterator[float]:
        """Hide own overlays, wait ``settle`` seconds for the compositor to present a clean frame, yield
        the monotonic time after which a frame is guaranteed fresh, and always show the overlays again."""
        hidden: list[Callable[[], Any]] = []
        try:
            for hide, show in list(self._hooks):
                hidden.append(show)
                hide()
            if hidden and self.settle > 0:
                time.sleep(self.settle)
            yield time.monotonic()
        finally:
            for show in reversed(hidden):
                with contextlib.suppress(Exception):
                    show()

    # -- grabbing -----------------------------------------------------------------------------
    def grab(self, rect: Optional[Any] = None, *, window: Optional[int] = None, hide_overlay: bool = True) -> Frame:
        """Capture now. ``rect`` is in the captured surface's pixels; ``window`` (X11 id) grabs that
        window instead of the screen. Raises ``CaptureRevoked`` / ``CaptureDenied`` /
        ``CaptureUnavailable`` / ``CaptureError``; every error carries a ``hint`` for the page."""
        with self._lock:
            # An explicit X11 window is grabbed through X11 whatever the portal's consent state is.
            state = self.x11.state() if window is not None else self.state()
            if not state.available:
                error = {Capability.DENIED: CaptureDenied, Capability.USER_ACTION_REQUIRED: CaptureRevoked,
                         Capability.UNSUPPORTED: CaptureUnavailable}.get(state.state, CaptureError)
                raise error(state.detail or "Screen capture is not available.", state.hint)
            if state.backend == "gamescope":
                frame = self._grab_gamescope(self.gamescope_socket, hide_overlay)
                return frame if rect is None else frame.crop(rect)
            use_x11 = state.backend == "x11" or window is not None
            ctx = self.overlay_hidden() if hide_overlay else contextlib.nullcontext(time.monotonic())
            try:
                with ctx as fresh_after:
                    frame = self.x11.grab(rect, window=window) if use_x11 else self.portal.grab(rect)
                    if frame.monotonic < fresh_after:
                        raise CaptureError("The frame was stale.", "Press Scan again.")
            finally:
                self._notify()
            return frame

    def _grab_gamescope(self, socket: str, hide_overlay: bool) -> Frame:
        """Ask Gamescope to capture its own composition, including HDR/direct scanout."""
        with tempfile.TemporaryDirectory(prefix="poe2mt-capture-") as directory:
            path = Path(directory) / "game.png"
            context = self.overlay_hidden() if hide_overlay else contextlib.nullcontext()
            with self._lock, context:
                try:
                    subprocess.run(["gamescopectl", "screenshot", str(path)], check=True, timeout=3,
                                   capture_output=True, env=dict(self.env, GAMESCOPE_WAYLAND_DISPLAY=socket))
                except (OSError, subprocess.SubprocessError) as exc:
                    raise CaptureError("Gamescope could not start the screenshot.", "Retry the scan.") from exc
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        frame = frame_from_bytes(path.read_bytes(), "gamescope", display=socket)
                        return frame
                    except (OSError, CaptureError):
                        pass  # Gamescope may still be writing its PNG.
                    time.sleep(.05)
        raise CaptureError("Gamescope did not finish the screenshot.", "Retry the scan or load an image.")

    def grab_game(self, pattern: str = GAME_WINDOW_PATTERN, *, hide_overlay: bool = True) -> Frame:
        """Capture the game: its X11 window when one is found (native X11, XWayland, Gamescope display),
        otherwise whatever the user shared through the portal / the whole X screen."""
        if self.live_backend() == "gamescope":
            return self.grab(hide_overlay=hide_overlay)
        window = None
        if self.x11.display_name:
            with contextlib.suppress(CaptureError):
                window = self.x11.find_window(pattern)
        if window is not None:
            return self.grab(window=window, hide_overlay=hide_overlay)
        return self.grab(hide_overlay=hide_overlay)

    # -- manual sources -----------------------------------------------------------------------
    def load(self, path: str | os.PathLike) -> Frame:
        return load_image(path)

    def from_bytes(self, data: bytes) -> Frame:
        return frame_from_bytes(data)

    def paste(self) -> Frame:
        return paste_image(self.env)

    # -- calibration convenience --------------------------------------------------------------
    def region_for(self, frame: Frame, name: str, default: Region, *, locale: str = "en",
                   ui_scale: float = 1.0) -> tuple[Rect, str]:
        """Pixel rectangle of calibrated region ``name`` in ``frame`` -> (rect, origin) where origin is
        "calibrated", "borrowed" (profile of another resolution with the same aspect) or "default"."""
        profile, exact = self.calibration.lookup(frame.profile_key(locale, ui_scale))
        region = profile.region(name) if profile else None
        origin = "default" if region is None else ("calibrated" if exact else "borrowed")
        content = profile.content if (profile and exact and profile.content) else frame.content()
        return (region or default).resolve(content), origin
