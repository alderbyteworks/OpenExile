"""Text and icon recognition for scanned game panels (PLT-04). GTK-free.

Pipeline:  crop -> upscale -> contrast/threshold (``preprocess``)
           -> tesseract CLI, TSV with per-word confidence (``recognize``)
           -> fuzzy match against a supplied, versioned ``Dictionary`` (``match_lines``)
           -> ``MatchResult`` with *accepted* and *uncertain* matches kept apart.

The contract every scan feature relies on: an uncertain recognition is never reported as confirmed.
Only ``Match.confirmed`` rows (accepted by policy, or corrected by the user) may be valued or counted.

Everything here is blocking (subprocess + numpy); call it through the async helper, never on the GTK thread.
See docs/dev/capture.md.
"""
from __future__ import annotations

import difflib
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

import numpy as np

try:  # OpenCV is installed on the dev box; Pillow covers the same steps (slower) when it is absent.
    import cv2
except Exception:  # pragma: no cover - exercised only on machines without OpenCV
    cv2 = None

__all__ = [
    "OcrError", "TesseractMissing", "tesseract_path", "tesseract_available", "tesseract_version",
    "tesseract_languages",
    "PreprocessOptions", "DEFAULT_VARIANTS", "to_rgb", "preprocess",
    "Word", "Line", "OcrResult", "parse_tsv", "recognize",
    "Dictionary", "normalize", "similarity",
    "MatchStatus", "MatchPolicy", "Candidate", "Match", "MatchResult",
    "match_text", "match_lines", "scan", "ScanResult", "REFINE_VARIANTS",
    "compare_icons", "match_icon",
]

Box = tuple[int, int, int, int]  # x, y, w, h in source-image pixels


# --------------------------------------------------------------------------------------------- engine

class OcrError(RuntimeError):
    """Recognition could not run (engine failure, timeout, unreadable image)."""


class TesseractMissing(OcrError):
    """The tesseract CLI is not installed. Scans are unavailable; manual entry still works."""


def tesseract_path() -> Optional[str]:
    """Path of the tesseract binary (``POE2MT_TESSERACT`` overrides the PATH lookup), or None."""
    override = os.environ.get("POE2MT_TESSERACT")
    if override:
        return override if (os.path.isfile(override) or shutil.which(override)) else None
    return shutil.which("tesseract")


def tesseract_available() -> bool:
    return tesseract_path() is not None


@functools.lru_cache(maxsize=4)
def _version_of(path: str) -> str:
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    first = (out.stdout or out.stderr).splitlines()[:1]
    return first[0].replace("tesseract", "").strip() if first else ""


def tesseract_version() -> str:
    """e.g. ``"5.3.4"``; empty string when the engine is missing."""
    path = tesseract_path()
    return _version_of(path) if path else ""


@functools.lru_cache(maxsize=4)
def _languages_of(path: str) -> tuple[str, ...]:
    try:
        out = subprocess.run([path, "--list-langs"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ()
    lines = (out.stdout or "").splitlines()
    return tuple(sorted(ln.strip() for ln in lines[1:] if ln.strip() and not ln.startswith("List of")))


def tesseract_languages() -> tuple[str, ...]:
    """Installed tesseract language packs (``("eng", "osd")``); empty when the engine is missing."""
    path = tesseract_path()
    return _languages_of(path) if path else ()


def _check_language(lang: str) -> None:
    installed = tesseract_languages()
    missing = [code for code in lang.split("+") if code and code not in installed]
    if installed and missing:
        raise OcrError(f"tesseract has no language data for {'+'.join(missing)} "
                       f"(installed: {', '.join(installed)}); Debian/Ubuntu: apt install "
                       + " ".join(f"tesseract-ocr-{code.lower().replace('_', '-')}" for code in missing))


# ----------------------------------------------------------------------------------------- preprocess

@dataclass(frozen=True)
class PreprocessOptions:
    """How a crop is prepared for the engine. The output is always dark text on a light background.

    scale      upscale factor (game text is 12-20 px tall; tesseract wants roughly 30+ px capitals)
    polarity   "auto" | "light-on-dark" | "dark-on-light" (what the *source* looks like)
    channel    "auto" | "luma" | "max" | "min"  ("max" keeps coloured text bright on dark panels)
    threshold  "none" (stretched greyscale) | "otsu" | "adaptive"
    stretch    low/high percentiles used for the contrast stretch
    denoise    median blur kernel (0 = off) applied after upscaling
    border     light padding added around the result, in output pixels
    """
    scale: float = 3.0
    polarity: str = "auto"
    channel: str = "auto"
    threshold: str = "none"
    stretch: tuple[float, float] = (2.0, 98.0)
    denoise: int = 0
    border: int = 12
    max_side: int = 6000
    name: str = ""

    def __post_init__(self):
        if self.polarity not in ("auto", "light-on-dark", "dark-on-light"):
            raise ValueError(f"unknown polarity: {self.polarity!r}")
        if self.channel not in ("auto", "luma", "max", "min"):
            raise ValueError(f"unknown channel: {self.channel!r}")
        if self.threshold not in ("none", "otsu", "adaptive"):
            raise ValueError(f"unknown threshold mode: {self.threshold!r}")
        if not (np.isfinite(self.scale) and self.scale > 0):
            raise ValueError("scale must be a positive number")
        if self.max_side < 16:
            raise ValueError("max_side must be at least 16")
        lo, hi = self.stretch
        if not (0 <= lo < hi <= 100):
            raise ValueError("stretch must be two percentiles 0 <= low < high <= 100")

    @property
    def label(self) -> str:
        return self.name or f"{self.threshold}@{self.scale:g}x"


#: Variants tried by ``recognize`` when none are given; the best-scoring result wins.
DEFAULT_VARIANTS: tuple[PreprocessOptions, ...] = (
    PreprocessOptions(threshold="none", name="grey"),
    PreprocessOptions(threshold="otsu", name="otsu"),
)


def _to_uint8(arr: np.ndarray) -> np.ndarray:
    """uint8 from any numeric array: floats in 0..1 are scaled to 0..255, 16-bit values shifted down,
    the rest clipped (never wrapped). Same rule as ``core.capture.Frame``."""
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
    if not np.issubdtype(arr.dtype, np.number):
        raise OcrError(f"unsupported pixel type: {arr.dtype}")
    return np.clip(arr, 0, 255).astype(np.uint8)


def _pil_rgb(im) -> np.ndarray:
    """RGB array of a PIL image; 16/32-bit greyscale keeps its range (PIL's ``convert`` saturates it)."""
    if im.mode in ("I;16", "I;16B", "I;16L", "I;16N", "I", "F"):
        arr = np.asarray(im).astype(np.float64)
        if im.mode != "F":
            peak = 65535.0 if im.mode.startswith("I;16") or (arr.size and arr.max() > 255) else 255.0
            arr = arr / peak
        grey = _to_uint8(arr)
        return np.repeat(grey[:, :, None], 3, axis=2)
    return np.asarray(im.convert("RGB"))


def to_rgb(image: Any) -> np.ndarray:
    """Coerce a capture ``Frame``, numpy array (grey / RGB / RGBA), PIL image, path or encoded bytes
    into an ``HxWx3 uint8`` RGB array."""
    if hasattr(image, "pixels"):
        image = image.pixels
    if isinstance(image, (str, Path)):
        from PIL import Image
        try:
            with Image.open(image) as im:
                image = _pil_rgb(im)
        except Exception as exc:
            raise OcrError(f"cannot read image {image}: {exc}") from exc
    elif isinstance(image, (bytes, bytearray, memoryview)):
        import io
        from PIL import Image
        try:
            with Image.open(io.BytesIO(bytes(image))) as im:
                image = _pil_rgb(im)
        except Exception as exc:
            raise OcrError(f"cannot decode image bytes: {exc}") from exc
    elif not isinstance(image, np.ndarray):
        if hasattr(image, "convert"):  # PIL.Image
            image = _pil_rgb(image)
        else:
            raise OcrError(f"unsupported image type: {type(image).__name__}")
    arr = _to_uint8(np.asarray(image))
    if arr.ndim == 2:
        arr = np.repeat(arr[:, :, None], 3, axis=2)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, :3]
    elif arr.ndim != 3 or arr.shape[2] != 3:
        raise OcrError(f"unsupported image shape: {arr.shape}")
    if arr.shape[0] == 0 or arr.shape[1] == 0:
        raise OcrError("empty image")
    return arr


def _clip_box(region: Optional[Sequence[int]], width: int, height: int) -> Box:
    if region is None:
        return (0, 0, width, height)
    if hasattr(region, "as_tuple"):
        region = region.as_tuple()
    x, y, w, h = (int(round(v)) for v in region)
    x0, y0 = max(0, min(x, width)), max(0, min(y, height))
    x1, y1 = max(0, min(x + w, width)), max(0, min(y + h, height))
    if x1 - x0 < 2 or y1 - y0 < 2:
        raise OcrError(f"region {tuple(region)} lies outside the {width}x{height} image")
    return (x0, y0, x1 - x0, y1 - y0)


def _otsu_threshold(grey: np.ndarray) -> float:
    hist = np.bincount(grey.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    levels = np.arange(256)
    w0 = np.cumsum(hist)
    w1 = total - w0
    m0 = np.cumsum(hist * levels)
    mu0 = np.divide(m0, w0, out=np.zeros(256), where=w0 > 0)
    mu1 = np.divide(m0[-1] - m0, w1, out=np.zeros(256), where=w1 > 0)
    return float(np.argmax(w0 * w1 * (mu0 - mu1) ** 2))


def _resize(grey: np.ndarray, width: int, height: int) -> np.ndarray:
    if cv2 is not None:
        interp = cv2.INTER_CUBIC if width >= grey.shape[1] else cv2.INTER_AREA
        return cv2.resize(grey, (width, height), interpolation=interp)
    from PIL import Image
    return np.asarray(Image.fromarray(grey).resize((width, height), Image.BICUBIC))


def preprocess(image: Any, options: Optional[PreprocessOptions] = None, *,
               region: Optional[Sequence[int]] = None) -> np.ndarray:
    """crop -> greyscale -> polarity fix -> upscale -> contrast stretch -> optional threshold.

    Returns a 2-D uint8 array, dark text on light, padded by ``options.border``. Use
    ``preprocess_info`` semantics via ``recognize`` when boxes must map back to the source."""
    return _preprocess(image, options or PreprocessOptions(), region)[0]


def _preprocess(image: Any, opt: PreprocessOptions, region) -> tuple[np.ndarray, Box, float]:
    rgb = to_rgb(image)
    box = _clip_box(region, rgb.shape[1], rgb.shape[0])
    x, y, w, h = box
    crop = rgb[y:y + h, x:x + w].astype(np.uint8)

    luma = (crop[:, :, 0] * 0.299 + crop[:, :, 1] * 0.587 + crop[:, :, 2] * 0.114).astype(np.uint8)
    polarity = opt.polarity
    if polarity == "auto":
        # Text is the minority class: mostly-dark crop => light text on a dark panel.
        cut = _otsu_threshold(luma)
        polarity = "light-on-dark" if float((luma > cut).mean()) < 0.5 else "dark-on-light"
    channel = opt.channel
    if channel == "auto":
        channel = "max" if polarity == "light-on-dark" else "min"
    if channel == "max":
        grey = crop.max(axis=2)
    elif channel == "min":
        grey = crop.min(axis=2)
    else:
        grey = luma
    if polarity == "light-on-dark":
        grey = 255 - grey

    scale = max(0.25, float(opt.scale))
    scale = min(scale, opt.max_side / max(w, h))
    out_w, out_h = max(2, int(round(w * scale))), max(2, int(round(h * scale)))
    grey = _resize(np.ascontiguousarray(grey), out_w, out_h)

    lo, hi = np.percentile(grey, opt.stretch)
    if hi - lo >= 8:
        grey = np.clip((grey.astype(np.float32) - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
    else:  # a flat crop holds no text; hand the engine a clean page instead of a grey slab with a frame
        grey = np.full_like(grey, 255)
    if opt.denoise and opt.denoise >= 3 and cv2 is not None:
        grey = cv2.medianBlur(grey, opt.denoise | 1)

    if opt.threshold == "otsu":
        grey = np.where(grey > _otsu_threshold(grey), 255, 0).astype(np.uint8)
    elif opt.threshold == "adaptive":
        if cv2 is not None:
            block = max(15, (int(min(out_w, out_h) / 6) | 1))
            grey = cv2.adaptiveThreshold(grey, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block, 12)
        else:
            grey = np.where(grey > _otsu_threshold(grey), 255, 0).astype(np.uint8)
    elif opt.threshold != "none":
        raise OcrError(f"unknown threshold mode: {opt.threshold}")

    if opt.border > 0:
        grey = np.pad(grey, opt.border, mode="constant", constant_values=255)
    return grey, box, scale


def _encode_png(grey: np.ndarray) -> bytes:
    if cv2 is not None:
        ok, buf = cv2.imencode(".png", grey)
        if ok:
            return buf.tobytes()
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.fromarray(grey).save(out, format="PNG")
    return out.getvalue()


# ---------------------------------------------------------------------------------------- recognition

@dataclass(frozen=True)
class Word:
    text: str
    conf: float          # 0..1 (tesseract's 0-100 divided by 100)
    box: Box             # source-image pixels


@dataclass(frozen=True)
class Line:
    words: tuple[Word, ...]
    box: Box

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def conf(self) -> float:
        """Character-weighted mean word confidence, 0..1."""
        weight = sum(len(w.text) for w in self.words)
        return sum(w.conf * len(w.text) for w in self.words) / weight if weight else 0.0

    @property
    def min_conf(self) -> float:
        return min((w.conf for w in self.words), default=0.0)


@dataclass(frozen=True)
class OcrResult:
    lines: tuple[Line, ...]
    engine: str = "tesseract"
    engine_version: str = ""
    variant: str = ""
    region: Box = (0, 0, 0, 0)
    elapsed_ms: float = 0.0

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    @property
    def conf(self) -> float:
        weight = sum(len(w.text) for line in self.lines for w in line.words)
        total = sum(w.conf * len(w.text) for line in self.lines for w in line.words)
        return total / weight if weight else 0.0

    @property
    def score(self) -> float:
        """Used to pick between preprocessing variants: confident characters count, noise does not."""
        return sum(max(0.0, w.conf - 0.3) * len(w.text) for line in self.lines for w in line.words)


def _union(boxes: Iterable[Box]) -> Box:
    boxes = list(boxes)
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    return (x0, y0, x1 - x0, y1 - y0)


def parse_tsv(tsv: str, *, scale: float = 1.0, border: int = 0, offset: tuple[int, int] = (0, 0)) -> tuple[Line, ...]:
    """Parse ``tesseract ... tsv`` output into lines of words. Boxes are mapped back to source pixels:
    ``source = (tsv - border) / scale + offset``. Rows without text or with conf -1 are structure rows."""
    grouped: dict[tuple[int, int, int, int], list[Word]] = {}
    for row in tsv.splitlines():
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        text = "\t".join(cols[11:]).strip()
        if not text:
            continue
        try:
            page, block, par, line = (int(c) for c in cols[1:5])
            left, top, width, height = (int(c) for c in cols[6:10])
            conf = float(cols[10])
        except ValueError:
            continue
        if conf < 0:
            continue
        box = (max(0, int(round((left - border) / scale))) + offset[0],
               max(0, int(round((top - border) / scale))) + offset[1],
               max(1, int(round(width / scale))), max(1, int(round(height / scale))))
        grouped.setdefault((page, block, par, line), []).append(Word(text, min(1.0, conf / 100.0), box))
    lines = [Line(tuple(words), _union(w.box for w in words)) for words in grouped.values()]
    lines.sort(key=lambda ln: (ln.box[1] + ln.box[3] / 2, ln.box[0]))
    return tuple(_reading_order(lines))


def _reading_order(lines: list[Line]) -> list[Line]:
    """Top-to-bottom, then left-to-right for lines that share a row (tesseract block order can interleave)."""
    rows: list[list[Line]] = []
    for line in lines:
        mid = line.box[1] + line.box[3] / 2
        if rows:
            last = rows[-1][-1]
            if abs(mid - (last.box[1] + last.box[3] / 2)) < 0.5 * min(line.box[3], last.box[3]):
                rows[-1].append(line)
                continue
        rows.append([line])
    return [line for row in rows for line in sorted(row, key=lambda ln: ln.box[0])]


def _run_tesseract(png: bytes, psm: int, lang: str, whitelist: Optional[str], timeout: float) -> str:
    path = tesseract_path()
    if not path:
        raise TesseractMissing("tesseract is not installed (Debian/Ubuntu: apt install tesseract-ocr)")
    cmd = [path, "stdin", "stdout", "--psm", str(psm), "--oem", "1", "-l", lang, "--dpi", "300"]
    if whitelist:
        cmd += ["-c", f"tessedit_char_whitelist={whitelist}"]
    cmd += ["-c", "tessedit_create_tsv=1"]
    env = dict(os.environ, OMP_THREAD_LIMIT="1")  # several scans may run side by side
    try:
        proc = subprocess.run(cmd, input=png, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise OcrError(f"tesseract timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise TesseractMissing(f"tesseract could not be started: {exc}") from exc
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["unknown error"]
        raise OcrError(f"tesseract failed ({proc.returncode}): {message[0]}")
    return proc.stdout.decode("utf-8", "replace")


def recognize(image: Any, *, region: Optional[Sequence[int]] = None,
              variants: Optional[Sequence[PreprocessOptions]] = None, psm: int = 6, lang: str = "eng",
              whitelist: Optional[str] = None, timeout: float = 20.0, good_enough: float = 0.90) -> OcrResult:
    """Recognise the text in ``image`` (or in ``region`` = x, y, w, h source pixels of it).

    Each preprocessing variant is run until one reaches a mean confidence of ``good_enough``; otherwise
    the best-scoring variant is returned. ``psm``: 6 = block of text, 7 = single line, 11 = sparse text.
    Raises ``TesseractMissing`` / ``OcrError``; an image without text returns an empty result."""
    rgb = to_rgb(image)
    if not tesseract_path():
        raise TesseractMissing("tesseract is not installed (Debian/Ubuntu: apt install tesseract-ocr)")
    _check_language(lang)
    variants = tuple(variants) if variants else DEFAULT_VARIANTS
    started = time.monotonic()
    best: Optional[OcrResult] = None
    for opt in variants:
        grey, box, scale = _preprocess(rgb, opt, region)
        tsv = _run_tesseract(_encode_png(grey), psm, lang, whitelist, timeout)
        lines = parse_tsv(tsv, scale=scale, border=opt.border, offset=(box[0], box[1]))
        result = OcrResult(lines, "tesseract", tesseract_version(), opt.label, box)
        if best is None or result.score > best.score:
            best = result
        if result.lines and result.conf >= good_enough:
            break
    assert best is not None
    return replace(best, elapsed_ms=(time.monotonic() - started) * 1000.0)


# ----------------------------------------------------------------------------------------- dictionary

_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                         "×": "x"})
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_RANGE = re.compile(r"\(\s*#\s*-\s*#\s*\)")
_KEEP = re.compile(r"[^a-z0-9#%+\- ]+")
# Glyphs tesseract commonly swaps in small-caps game fonts; folded only for a secondary comparison.
_CONFUSABLE = str.maketrans({"0": "o", "1": "l", "i": "l", "|": "l", "5": "s", "8": "b", "6": "g", "2": "z"})


def normalize(text: str, *, numbers_to_hash: bool = False) -> str:
    """Comparison form: NFKC, case-folded, punctuation dropped, whitespace collapsed.
    With ``numbers_to_hash`` every number (and ``(a-b)`` range) becomes ``#`` to match mod templates."""
    text = unicodedata.normalize("NFKC", text).translate(_QUOTES).casefold()
    if numbers_to_hash:
        text = _RANGE.sub("#", _NUMBER.sub("#", text))
    text = text.replace("'", "")
    return " ".join(_KEEP.sub(" ", text).split())


def similarity(a: str, b: str) -> float:
    """0..1 similarity of two *normalised* strings (difflib ratio, with a small credit for
    look-alike glyph swaps such as 0/O and 1/l)."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    plain = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    fa, fb = a.translate(_CONFUSABLE), b.translate(_CONFUSABLE)
    if fa == a and fb == b:
        return plain
    folded = difflib.SequenceMatcher(None, fa, fb, autojunk=False).ratio()
    return max(plain, min(0.99, folded) - 0.02)


def _trigrams(text: str) -> set[str]:
    padded = f"  {text} "
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


@dataclass(frozen=True)
class Dictionary:
    """A versioned list of recognisable names, supplied by the feature (item names, mod templates...).

    entries   canonical display strings. An entry containing ``#`` is a template: numbers in the
              scanned text are matched against the ``#`` placeholders and returned as ``Match.values``.
    aliases   alternative spelling -> canonical entry (old names, abbreviations).
    version   dataset revision / game patch; stored on every result so stale scans can be detected.
    """
    name: str
    version: str
    entries: tuple[str, ...]
    locale: str = "en"
    aliases: Mapping[str, str] = field(default_factory=dict)
    source: str = ""

    def __post_init__(self):
        if isinstance(self.entries, (str, bytes)) or not isinstance(self.entries, Iterable):
            raise ValueError(f"dictionary {self.name}: entries must be a list of strings")
        entries = tuple(self.entries)
        if not all(isinstance(e, str) for e in entries):
            raise ValueError(f"dictionary {self.name}: every entry must be a string")
        if not isinstance(self.aliases, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in self.aliases.items()):
            raise ValueError(f"dictionary {self.name}: aliases must map strings to entries")
        object.__setattr__(self, "entries", tuple(dict.fromkeys(e.strip() for e in entries if e.strip())))
        known = set(self.entries)
        bad = sorted(v for v in self.aliases.values() if v not in known)
        if bad:
            raise ValueError(f"dictionary {self.name}: alias targets not in entries: {bad[:3]}")
        object.__setattr__(self, "aliases", dict(self.aliases))

    # -- construction -------------------------------------------------------------------------
    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Dictionary":
        missing = [k for k in ("name", "version", "entries") if k not in data]
        if missing:
            raise ValueError(f"dictionary is missing {missing}")
        entries = data["entries"]
        if not isinstance(entries, (list, tuple)):
            raise ValueError("dictionary entries must be a JSON list of strings")
        aliases = data.get("aliases") or {}
        if not isinstance(aliases, Mapping):
            raise ValueError("dictionary aliases must be a JSON object")
        return cls(str(data["name"]), str(data["version"]), tuple(entries), str(data.get("locale", "en")),
                   dict(aliases), str(data.get("source", "")))

    @classmethod
    def load(cls, path: str | os.PathLike) -> "Dictionary":
        """Load ``{"name", "version", "entries": [...], "locale"?, "aliases"?, "source"?}`` from JSON."""
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version, "locale": self.locale, "source": self.source,
                "entries": list(self.entries), "aliases": dict(self.aliases)}

    # -- derived ------------------------------------------------------------------------------
    @functools.cached_property
    def templated(self) -> bool:
        return any("#" in e for e in self.entries)

    @functools.cached_property
    def fingerprint(self) -> str:
        """Short content hash; changes whenever entries/aliases change even if ``version`` was not bumped."""
        blob = json.dumps([self.name, self.version, self.locale, self.entries, sorted(self.aliases.items())])
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]

    @functools.cached_property
    def _index(self) -> tuple[list[tuple[str, str]], dict[str, list[int]]]:
        keys: list[tuple[str, str]] = []  # (normalised form, canonical entry)
        for entry in self.entries:
            keys.append((normalize(entry, numbers_to_hash=self.templated), entry))
        for alias, target in self.aliases.items():
            keys.append((normalize(alias, numbers_to_hash=self.templated), target))
        grams: dict[str, list[int]] = {}
        for i, (norm, _) in enumerate(keys):
            for gram in _trigrams(norm):
                grams.setdefault(gram, []).append(i)
        return keys, grams

    def __hash__(self) -> int:           # usable as a cache key although ``aliases`` is a dict
        return hash(self.fingerprint)

    def __len__(self) -> int:
        return len(self.entries)

    def __contains__(self, entry: object) -> bool:
        return entry in self.entries

    def candidates(self, text: str, limit: int = 5) -> list["Candidate"]:
        """Best ``limit`` distinct entries for ``text`` (raw or normalised), highest score first."""
        query = normalize(text, numbers_to_hash=self.templated)
        if not query:
            return []
        keys, grams = self._index
        if len(keys) <= 400:
            pool: Iterable[int] = range(len(keys))
        else:
            hits: dict[int, int] = {}
            for gram in _trigrams(query):
                for i in grams.get(gram, ()):
                    hits[i] = hits.get(i, 0) + 1
            pool = sorted(hits, key=hits.get, reverse=True)[:60]
        best: dict[str, float] = {}
        for i in pool:
            norm, entry = keys[i]
            score = similarity(query, norm)
            if score > best.get(entry, 0.0):
                best[entry] = score
        ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        return [Candidate(entry, round(score, 4)) for entry, score in ranked]


# -------------------------------------------------------------------------------------------- results

class MatchStatus(str, Enum):
    ACCEPTED = "accepted"      # passed every policy check automatically
    UNCERTAIN = "uncertain"    # plausible, needs the user's eye; never valued or counted
    UNMATCHED = "unmatched"    # text was read but nothing in the dictionary is close
    CORRECTED = "corrected"    # the user chose / typed the entry
    REJECTED = "rejected"      # the user dismissed the row


@dataclass(frozen=True)
class MatchPolicy:
    """Thresholds deciding accepted vs uncertain. All confidences are 0..1."""
    accept_score: float = 0.88     # fuzzy similarity needed to accept
    review_score: float = 0.60     # below this the row is "unmatched"
    min_ocr_conf: float = 0.70     # character-weighted engine confidence needed to accept
    min_margin: float = 0.08       # lead over the runner-up needed to accept an inexact match
    min_value_conf: float = 0.70   # engine confidence needed on quantity / number tokens
    min_chars: int = 3             # shorter fragments are ignored as noise
    require_quantity: bool = False  # True: a row whose stack count was not read stays uncertain
    noise_conf: float = 0.50       # edge words below this engine confidence are treated as stray marks

    def __post_init__(self):
        if not (0 <= self.review_score <= self.accept_score <= 1):
            raise ValueError("need 0 <= review_score <= accept_score <= 1")


@dataclass(frozen=True)
class Candidate:
    entry: str
    score: float


@dataclass
class Match:
    """One recognised row. Mutable so a review UI can ``correct`` / ``reject`` it in place."""
    raw_text: str
    entry: Optional[str]
    status: MatchStatus
    score: float = 0.0                 # fuzzy similarity to ``entry``
    ocr_conf: float = 0.0              # engine confidence of the text
    quantity: Optional[int] = None     # stack count ("3x Exalted Orb"); None = not present / not trusted
    values: tuple[float, ...] = ()     # numbers bound to ``#`` placeholders of a template entry
    candidates: tuple[Candidate, ...] = ()
    reasons: tuple[str, ...] = ()      # why the row is not accepted (shown to the user)
    box: Optional[Box] = None          # where it was read, source pixels
    line_index: int = -1
    original_entry: Optional[str] = None   # the engine's suggestion before a manual correction

    @property
    def confidence(self) -> float:
        """Single 0..1 figure for display: similarity tempered by engine confidence. 1.0 once corrected."""
        if self.status is MatchStatus.CORRECTED:
            return 1.0
        return round(self.score * (0.5 + 0.5 * self.ocr_conf), 4)

    @property
    def confirmed(self) -> bool:
        """True only for accepted or user-corrected rows: the only rows that may be valued/counted."""
        return self.status in (MatchStatus.ACCEPTED, MatchStatus.CORRECTED)

    @property
    def needs_review(self) -> bool:
        return self.status in (MatchStatus.UNCERTAIN, MatchStatus.UNMATCHED)

    def correct(self, entry: str, quantity: Optional[int] = None, values: Optional[Sequence[float]] = None) -> "Match":
        """Record the user's decision. ``entry`` may be a suggestion or free text typed by the user."""
        entry = (entry or "").strip()
        if not entry:
            raise ValueError("a correction needs a non-empty entry")
        if quantity is not None and quantity < 0:
            raise ValueError("quantity cannot be negative")
        if self.original_entry is None and self.status is not MatchStatus.CORRECTED:
            self.original_entry = self.entry
        self.entry = entry
        if quantity is not None:
            self.quantity = int(quantity)
        if values is not None:
            self.values = tuple(float(v) for v in values)
        self.status = MatchStatus.CORRECTED
        self.reasons = ()
        return self

    def confirm(self) -> "Match":
        """The user agrees with the suggested entry of an uncertain row."""
        if not self.entry:
            raise ValueError("nothing to confirm: this row has no suggested entry")
        return self.correct(self.entry, self.quantity, self.values)

    def reject(self) -> "Match":
        self.status = MatchStatus.REJECTED
        return self

    def to_dict(self) -> dict[str, Any]:
        return {"raw_text": self.raw_text, "entry": self.entry, "status": self.status.value, "score": self.score,
                "ocr_conf": self.ocr_conf, "quantity": self.quantity, "values": list(self.values),
                "candidates": [[c.entry, c.score] for c in self.candidates], "reasons": list(self.reasons),
                "box": list(self.box) if self.box else None, "line_index": self.line_index,
                "original_entry": self.original_entry}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Match":
        """Inverse of ``to_dict``. Raises ``ValueError`` for a malformed record (types are coerced)."""
        try:
            quantity = data.get("quantity")
            return cls(str(data["raw_text"]), None if data.get("entry") is None else str(data["entry"]),
                       MatchStatus(data["status"]), float(data.get("score", 0)), float(data.get("ocr_conf", 0)),
                       None if quantity is None else int(quantity),
                       tuple(float(v) for v in data.get("values") or ()),
                       tuple(Candidate(str(e), float(s)) for e, s in data.get("candidates") or ()),
                       tuple(str(r) for r in data.get("reasons") or ()),
                       tuple(int(v) for v in data["box"]) if data.get("box") else None,
                       int(data.get("line_index", -1)),
                       None if data.get("original_entry") is None else str(data["original_entry"]))
        except (KeyError, TypeError) as exc:
            raise ValueError(f"malformed match record: {exc}") from exc


@dataclass
class MatchResult:
    """All rows of one scan, in reading order, with the buckets as live views (they follow corrections)."""
    matches: list[Match]
    dictionary: str = ""
    dictionary_version: str = ""
    dictionary_fingerprint: str = ""

    def _with(self, *statuses: MatchStatus) -> list[Match]:
        return [m for m in self.matches if m.status in statuses]

    @property
    def accepted(self) -> list[Match]:
        return self._with(MatchStatus.ACCEPTED)

    @property
    def uncertain(self) -> list[Match]:
        return self._with(MatchStatus.UNCERTAIN)

    @property
    def unmatched(self) -> list[Match]:
        return self._with(MatchStatus.UNMATCHED)

    @property
    def corrected(self) -> list[Match]:
        return self._with(MatchStatus.CORRECTED)

    @property
    def rejected(self) -> list[Match]:
        return self._with(MatchStatus.REJECTED)

    @property
    def confirmed(self) -> list[Match]:
        """Accepted + corrected: the only rows a feature may price, count or store as inventory."""
        return [m for m in self.matches if m.confirmed]

    @property
    def needs_review(self) -> list[Match]:
        return [m for m in self.matches if m.needs_review]

    def totals(self) -> dict[str, int]:
        """entry -> summed quantity over *confirmed* rows only (a row without a quantity counts as 1)."""
        out: dict[str, int] = {}
        for m in self.confirmed:
            out[m.entry] = out.get(m.entry, 0) + (1 if m.quantity is None else m.quantity)
        return out

    def is_stale(self, dictionary: Dictionary) -> bool:
        """True when this result was produced with a different dictionary revision."""
        return (self.dictionary, self.dictionary_version, self.dictionary_fingerprint) != (
            dictionary.name, dictionary.version, dictionary.fingerprint)

    def to_dict(self) -> dict[str, Any]:
        return {"dictionary": self.dictionary, "dictionary_version": self.dictionary_version,
                "dictionary_fingerprint": self.dictionary_fingerprint, "matches": [m.to_dict() for m in self.matches]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MatchResult":
        """Inverse of ``to_dict`` (a saved review session). Raises ``ValueError`` when malformed."""
        return cls([Match.from_dict(m) for m in data.get("matches", ())], str(data.get("dictionary", "")),
                   str(data.get("dictionary_version", "")), str(data.get("dictionary_fingerprint", "")))


# ------------------------------------------------------------------------------------------- matching

# "3x Exalted Orb", "3 x Exalted Orb", "Exalted Orb x3", "840 Tribute"
_QTY_LEAD = re.compile(r"^\s*(\S{1,6}?)\s*[xX×]\s+(.+)$")
_QTY_TRAIL = re.compile(r"^(.+?)\s+(?:[xX×]\s*(\d{1,6})|(\d{1,6})\s*[xX×])\s*$")
_QTY_BARE = re.compile(r"^\s*(\d{1,3}(?:[,.]\d{3})*|\d{1,7})\s+(\D.+)$")
_DIGIT_LOOKALIKE = str.maketrans({"l": "1", "I": "1", "|": "1", "i": "1", "O": "0", "o": "0", "S": "5", "s": "5",
                                  "B": "8", "Z": "2", "z": "2"})


def _split_quantity(text: str) -> tuple[str, Optional[int], bool, str]:
    """-> (name part, quantity, quantity_is_exact, quantity token). ``exact`` is False when the count had to
    be inferred from look-alike glyphs ("lx" read for "1x")."""
    text = text.lstrip("'\"`‘’“”.,:;|_~ ")   # stray marks glued to the count
    m = _QTY_LEAD.match(text)
    if m:
        token, rest = m.group(1), m.group(2)
        if token.isdigit():
            return rest, int(token), True, token
        guess = token.translate(_DIGIT_LOOKALIKE)
        if guess.isdigit():
            return rest, int(guess), False, token
    m = _QTY_TRAIL.match(text)
    if m:
        token = m.group(2) or m.group(3)
        return m.group(1), int(token), True, token
    m = _QTY_BARE.match(text)
    if m:
        return m.group(2), int(re.sub(r"[,.]", "", m.group(1))), True, m.group(1)
    return text, None, True, ""


def _numbers(text: str) -> tuple[float, ...]:
    out = []
    for token in _NUMBER.findall(unicodedata.normalize("NFKC", text)):
        try:
            out.append(float(token.replace(",", "")))
        except ValueError:
            continue
    return tuple(out)


def _is_mark(word: Word) -> bool:
    return not any(ch.isalnum() for ch in word.text)


def _trim_noise(words: Sequence[Word], noise_conf: float) -> tuple[tuple[Word, ...], tuple[str, ...]]:
    """Drop stray marks at both ends of a line (frame ornaments, icons and borders read as glyphs).

    Punctuation-only words go silently. Low-confidence or one/two-letter fragments are dropped too but
    reported, so the row is held for review: real ink was ignored."""
    def noisy(w: Word) -> bool:
        letters = [ch for ch in w.text if ch.isalnum()]
        if not letters:
            return True
        if any(ch.isdigit() for ch in letters) and w.conf >= noise_conf:
            return False
        return w.conf < noise_conf or (len(letters) <= 2 and w.conf < 0.80)

    start, end = 0, len(words)
    while start < end and noisy(words[start]):
        start += 1
    while end > start and noisy(words[end - 1]):
        end -= 1
    if end - start == 0:  # everything looked like noise: keep the line, the policy will hold it back
        return tuple(words), ()
    dropped = tuple(w.text for w in (*words[:start], *words[end:]) if not _is_mark(w))
    return tuple(words[start:end]), dropped


def _token_conf(words: Sequence[Word], predicate) -> Optional[float]:
    confs = [w.conf for w in words if predicate(w.text)]
    return min(confs) if confs else None


def match_text(text: str, dictionary: Dictionary, *, ocr_conf: float = 1.0, policy: Optional[MatchPolicy] = None,
               words: Sequence[Word] = (), parse_quantity: bool = True, box: Optional[Box] = None,
               line_index: int = -1) -> Optional[Match]:
    """Match one piece of text (an OCR line, or text the user pasted). Returns None for noise shorter than
    ``policy.min_chars``. ``ocr_conf`` is the engine confidence of ``text`` (1.0 for typed/pasted text)."""
    policy = policy or MatchPolicy()
    raw = " ".join(text.split())
    if len(normalize(raw)) < policy.min_chars:
        return None
    core, dropped = raw, ()
    if words:
        words, dropped = _trim_noise(words, policy.noise_conf)
        core = " ".join(w.text for w in words)
        weight = sum(len(w.text) for w in words)
        ocr_conf = sum(w.conf * len(w.text) for w in words) / weight if weight else 0.0
        if box is not None and words:
            box = _union(w.box for w in words)

    name, quantity, qty_exact, qty_token = core, None, True, ""
    best = dictionary.candidates(core)
    if parse_quantity and not dictionary.templated:
        rest, qty, exact, token = _split_quantity(core)
        if qty is not None:
            alt = dictionary.candidates(rest)
            # Prefer the stripped name unless the full line (e.g. an entry that starts with a digit) fits better.
            if alt and (not best or alt[0].score >= best[0].score):
                name, quantity, qty_exact, qty_token, best = rest, qty, exact, token, alt

    reasons: list[str] = []
    top = best[0] if best else None
    values = _numbers(core) if dictionary.templated else ()

    if top is None or top.score < policy.review_score:
        return Match(raw, None, MatchStatus.UNMATCHED, top.score if top else 0.0, ocr_conf, None, values,
                     tuple(best), ("no dictionary entry is close to this text",), box, line_index)

    if top.score < policy.accept_score:
        reasons.append(f"only {top.score:.0%} similar to the closest entry")
    if ocr_conf < policy.min_ocr_conf:
        reasons.append(f"low text confidence ({ocr_conf:.0%})")
    if top.score < 1.0 and len(best) > 1 and top.score - best[1].score < policy.min_margin:
        reasons.append(f"ambiguous with “{best[1].entry}”")   # an exact read needs no margin
    if dropped:
        reasons.append("unclear text ignored: " + " ".join(dropped))
    if policy.require_quantity and quantity is None and not dictionary.templated:
        reasons.append("quantity not read")

    if quantity is not None:
        qty_conf = _token_conf(words, lambda t: t.startswith(qty_token) or qty_token in t) if qty_token else None
        if not qty_exact:
            reasons.append(f"quantity inferred from “{qty_token}”")
        if quantity == 0:
            reasons.append("a quantity of 0 is not a real stack")
        elif qty_conf is not None and qty_conf < policy.min_value_conf:
            reasons.append(f"low confidence on the quantity ({qty_conf:.0%})")
    if dictionary.templated:
        expected = top.entry.count("#")
        if expected and len(values) != expected:
            reasons.append(f"expected {expected} number(s), read {len(values)}")
        num_conf = _token_conf(words, lambda t: any(ch.isdigit() for ch in t))
        if num_conf is not None and num_conf < policy.min_value_conf:
            reasons.append(f"low confidence on a number ({num_conf:.0%})")

    status = MatchStatus.UNCERTAIN if reasons else MatchStatus.ACCEPTED
    return Match(raw, top.entry, status, top.score, ocr_conf, quantity, values, tuple(best), tuple(reasons), box,
                 line_index)


def match_lines(lines: OcrResult | Iterable[Line | str], dictionary: Dictionary, *,
                policy: Optional[MatchPolicy] = None, parse_quantity: bool = True) -> MatchResult:
    """Match every recognised line against ``dictionary`` and bucket the rows.

    ``lines`` is an ``OcrResult``, an iterable of ``Line`` objects, or plain strings (manual paste, treated
    as fully confident text). Rows keep reading order; noise fragments are dropped."""
    if isinstance(lines, OcrResult):
        lines = lines.lines
    matches: list[Match] = []
    for index, line in enumerate(lines):
        if isinstance(line, str):
            match = match_text(line, dictionary, policy=policy, parse_quantity=parse_quantity, line_index=index)
        else:
            match = match_text(line.text, dictionary, ocr_conf=line.conf, policy=policy, words=line.words,
                               parse_quantity=parse_quantity, box=line.box, line_index=index)
        if match is not None:
            matches.append(match)
    return MatchResult(matches, dictionary.name, dictionary.version, dictionary.fingerprint)


@dataclass
class ScanResult:
    ocr: OcrResult
    result: MatchResult

    # convenience pass-throughs
    @property
    def accepted(self) -> list[Match]:
        return self.result.accepted

    @property
    def uncertain(self) -> list[Match]:
        return self.result.uncertain

    @property
    def confirmed(self) -> list[Match]:
        return self.result.confirmed

    @property
    def needs_review(self) -> list[Match]:
        return self.result.needs_review


#: Preprocessing used for the single-line second look at rows the first pass left uncertain.
REFINE_VARIANTS: tuple[PreprocessOptions, ...] = (
    PreprocessOptions(scale=4.0, threshold="none", name="line-grey"),
    PreprocessOptions(scale=4.0, threshold="otsu", name="line-otsu"),
)


def _second_look(rgb: np.ndarray, result: MatchResult, dictionary: Dictionary, policy: Optional[MatchPolicy],
                 parse_quantity: bool, options: Mapping[str, Any]) -> None:
    """Re-read each uncertain row on its own (tight crop, single-line mode, larger upscale).

    The row is promoted only when the second read passes the policy by itself *and* agrees with the
    first read on the entry, the quantity and the numbers. A disagreement is recorded as a reason, so
    the review UI can show both readings; nothing is ever promoted on the strength of one doubtful read."""
    passthrough = {k: options[k] for k in ("lang", "whitelist", "timeout") if k in options}

    def reread(match: Match, variants: Sequence[PreprocessOptions]) -> tuple[Optional[Match], str]:
        x, y, w, h = match.box
        pad = max(4, h // 3)
        try:
            ocr = recognize(rgb, region=(x - pad, y - pad, w + 2 * pad, h + 2 * pad), psm=7,
                            variants=variants, **passthrough)
        except TesseractMissing:
            raise
        except OcrError:
            return None, ""
        words = tuple(sorted((w_ for line in ocr.lines for w_ in line.words), key=lambda w_: w_.box[0]))
        if not words:
            return None, ocr.variant
        return (match_text(" ".join(w_.text for w_ in words), dictionary, policy=policy, words=words,
                           parse_quantity=parse_quantity, box=match.box, line_index=match.line_index),
                ocr.variant)

    for index, match in enumerate(result.matches):
        if match.status is not MatchStatus.UNCERTAIN or not match.entry or match.box is None:
            continue
        again, variant = reread(match, REFINE_VARIANTS)
        if again is None or again.entry != match.entry:
            continue
        if match.quantity is not None and again.quantity != match.quantity:
            if again.quantity is not None:
                match.reasons += (f"a second read says {again.quantity}",)
            continue
        if match.values and again.values != match.values:
            match.reasons += ("a second read gives different numbers",)
            continue
        if again.status is not MatchStatus.ACCEPTED:
            continue
        # A count or number the first pass did not read at all rests on this one read so far: promote
        # only when an independent read (the other preprocessing) gives exactly the same answer.
        if (again.quantity is not None and match.quantity is None) or len(again.values) != len(match.values):
            others = tuple(v for v in REFINE_VARIANTS if v.label != variant) or REFINE_VARIANTS
            third, _ = reread(match, others[:1])
            if third is None or (third.entry, third.quantity, third.values) != (
                    again.entry, again.quantity, again.values):
                match.reasons += ("the second read could not be confirmed by a third",)
                continue
        result.matches[index] = again


def scan(image: Any, dictionary: Dictionary, *, region: Optional[Sequence[int]] = None,
         policy: Optional[MatchPolicy] = None, parse_quantity: bool = True, refine: bool = True,
         **recognize_options: Any) -> ScanResult:
    """One call for the whole pipeline: ``recognize``, ``match_lines``, then (``refine``) a second,
    single-line look at every uncertain row. ``recognize_options`` are passed to ``recognize``."""
    rgb = to_rgb(image)
    ocr = recognize(rgb, region=region, **recognize_options)
    result = match_lines(ocr, dictionary, policy=policy, parse_quantity=parse_quantity)
    if refine:
        _second_look(rgb, result, dictionary, policy, parse_quantity, recognize_options)
    return ScanResult(ocr, result)


# ---------------------------------------------------------------------------------------------- icons

def _icon_tile(image: Any, side: int) -> np.ndarray:
    rgb = to_rgb(image)
    if cv2 is not None:
        interp = cv2.INTER_AREA if rgb.shape[0] > side else cv2.INTER_CUBIC
        tile = cv2.resize(rgb, (side, side), interpolation=interp)
    else:
        from PIL import Image
        tile = np.asarray(Image.fromarray(rgb).resize((side, side), Image.BICUBIC))
    return tile.astype(np.float32)


def compare_icons(a: Any, b: Any, *, size: int = 40, slack: int = 4) -> float:
    """0..1 visual similarity of two icon crops (any sizes, e.g. captured at different resolutions).

    Zero-mean normalised cross-correlation on colour, tolerant to ``slack`` pixels of misalignment
    (at the comparison size). 1.0 = identical, about 0 = unrelated."""
    if size < 8 or slack < 0 or slack > size // 2:
        raise ValueError("compare_icons needs size >= 8 and 0 <= slack <= size / 2")
    big = _icon_tile(a, size + 2 * slack)
    small = _icon_tile(b, size + 2 * slack)[slack:-slack, slack:-slack] if slack else _icon_tile(b, size)
    if cv2 is not None:
        scores = cv2.matchTemplate(big, np.ascontiguousarray(small), cv2.TM_CCOEFF_NORMED)
        best = float(np.nanmax(scores)) if scores.size else 0.0
    else:
        best = -1.0
        t = small - small.mean()
        tn = float(np.sqrt((t * t).sum())) or 1.0
        for dy in range(0, 2 * slack + 1):
            for dx in range(0, 2 * slack + 1):
                w = big[dy:dy + size, dx:dx + size]
                w = w - w.mean()
                wn = float(np.sqrt((w * w).sum())) or 1.0
                best = max(best, float((w * t).sum()) / (wn * tn))
    if not np.isfinite(best):
        return 0.0
    return max(0.0, min(1.0, best))


def match_icon(image: Any, templates: Mapping[str, Any], *, policy: Optional[MatchPolicy] = None,
               box: Optional[Box] = None, limit: int = 5) -> Match:
    """Classify an icon crop against named template images, with the same accepted/uncertain contract as
    text. ``templates`` maps entry name -> image. The default policy for icons is
    ``MatchPolicy(accept_score=0.80, review_score=0.50, min_margin=0.08)``."""
    policy = policy or MatchPolicy(accept_score=0.80, review_score=0.50, min_margin=0.08)
    ranked = sorted((Candidate(name, round(compare_icons(image, tpl), 4)) for name, tpl in templates.items()),
                    key=lambda c: (-c.score, c.entry))[:limit]
    top = ranked[0] if ranked else None
    if top is None or top.score < policy.review_score:
        return Match("", None, MatchStatus.UNMATCHED, top.score if top else 0.0, 1.0, None, (), tuple(ranked),
                     ("no template resembles this icon",), box)
    reasons = []
    if top.score < policy.accept_score:
        reasons.append(f"only {top.score:.0%} similar to the closest icon")
    if len(ranked) > 1 and top.score - ranked[1].score < policy.min_margin:
        reasons.append(f"ambiguous with “{ranked[1].entry}”")
    status = MatchStatus.UNCERTAIN if reasons else MatchStatus.ACCEPTED
    return Match("", top.entry, status, top.score, 1.0, None, (), tuple(ranked), tuple(reasons), box)
