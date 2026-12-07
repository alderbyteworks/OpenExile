"""OpenExile widget kit and design system (GTK 4).

Everything a tool page needs to look and behave like the rest of the app:

* ``STYLE``            - the global CSS (bytes); ``multitool.py`` loads it after its own styles.
* layout scaffolds     - ``Page``, ``Toolbar``, ``TwoPane``, ``form_page``, ``form_group``, ``Card``.
* content widgets      - headings, stat rows, key/value grids, badges, ``ItemCard``, ``DataTable``,
                         ``CurrencyAmount``, ``ImageViewer``, ``rich_text``, ``CopyButton``, ``keycap``.
* state views          - ``StateStack`` (loading / empty / error / content), ``Banner``, ``StaleBanner``,
                         ``ToastHost`` / ``toast``, ``InlineNotice``, ``confirm``.
* inputs               - ``SegmentedControl``, ``search_entry``, ``slider_row``, ``spin_row``,
                         ``switch_row``, ``dropdown_row``, ``entry_row``.
* Cairo charts         - ``LineChart``, ``Sparkline``, ``BarChart``, ``HeatGrid`` (+ ``draw_*`` functions
                         that render to any cairo context, e.g. an ImageSurface in a test).
* plumbing             - ``run_async`` + ``Token``, ``Debouncer``, formatters, chart maths.

The first half of this module (down to the "GTK widgets" banner) only needs the standard library and
is unit-tested without a display.  API notes and examples: ``docs/dev/ui.md``.
"""
from __future__ import annotations

import bisect
import datetime as _dt
import html
import math
import re
import sys
import threading
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Optional, Sequence

DASH = "—"  # shown for missing values (never "0": a missing value is not zero)

# ---------------------------------------------------------------------------------------------------------
# Palette (single source of truth for CSS *and* Cairo drawing)
# ---------------------------------------------------------------------------------------------------------

PALETTE: dict[str, str] = {
    "bg": "#0e0f11",
    "bg_deep": "#08090a",
    "surface": "#151516",
    "surface_2": "#1b1b1c",
    "surface_3": "#272624",
    "border": "#2e2d2b",
    "border_strong": "#4b463e",
    "bronze": "#8a6d3f",
    "gold": "#c9a366",
    "gold_bright": "#f2d7a0",
    "ivory": "#f1ece2",
    "text": "#dbd6cb",
    "muted": "#a99d87",
    "dim": "#7d786e",
    "green": "#6fcf8e",
    "red": "#ec6f66",
    "amber": "#e8b65a",
    "blue": "#7fb2e5",
    "ember": "#b8443b",
}

#: Categorical series colours, in fixed assignment order.  Validated for the dark surface
#: (lightness band, chroma floor, colour-vision-deficiency separation, >= 3:1 contrast).
#: Never cycle: a seventh series is drawn in ``OTHER_SERIES_COLOR``.
SERIES_COLORS: tuple[str, ...] = ("#d28e05", "#338ced", "#e24d8b", "#0aac23", "#9887ef", "#e76624")
OTHER_SERIES_COLOR = "#8c8577"

#: In-game item-name colours by rarity (the values the game itself uses in tooltips and filters).
RARITY_COLORS: dict[str, str] = {
    "normal": "#c8c8c8",
    "magic": "#8888ff",
    "rare": "#ffff77",
    "unique": "#af6025",
    "currency": "#aa9e82",
    "gem": "#1ba29b",
    "quest": "#4ae63a",
}


def hex_to_rgb(color: str) -> tuple[float, float, float]:
    """``"#rrggbb"`` (or ``"#rgb"``, or a ``PALETTE`` key) -> floats in 0..1 for cairo."""
    color = PALETTE.get(color, color).lstrip("#")
    if len(color) == 3:
        color = "".join(ch * 2 for ch in color)
    if len(color) != 6:
        raise ValueError(f"not a colour: {color!r}")
    return tuple(int(color[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def rgba(color: str, alpha: float = 1.0) -> tuple[float, float, float, float]:
    """Palette key or hex -> ``(r, g, b, a)`` for ``cr.set_source_rgba(*rgba("gold", .5))``."""
    return (*hex_to_rgb(color), alpha)


def series_color(index: int) -> str:
    """Colour for the n-th series: fixed order, grey 'other' beyond the validated six."""
    return SERIES_COLORS[index] if 0 <= index < len(SERIES_COLORS) else OTHER_SERIES_COLOR


# ---------------------------------------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------------------------------------

def _missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        number = float(value)
    except (TypeError, ValueError):
        return True
    return math.isnan(number) or math.isinf(number)


def _trim(text: str) -> str:
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def format_number(value: Any, decimals: Optional[int] = None, *, sign: bool = False) -> str:
    """Thousands-separated number.  ``decimals=None`` picks a sensible precision:
    integers stay integers, >= 10,000 -> 0 dp, >= 100 -> 1 dp, >= 1 -> 2 dp, below 1 -> 3 significant figures.

    >>> format_number(1234567), format_number(12.3456), format_number(0.01234), format_number(None)
    ('1,234,567', '12.35', '0.0123', '—')
    """
    if _missing(value):
        return DASH
    number = float(value)
    if decimals is None:
        size = abs(number)
        if size == int(size):
            places = 0
        elif size >= 10000:
            places = 0
        elif size >= 100:
            places = 1
        elif size >= 1:
            places = 2
        else:
            places = min(8, 2 - math.floor(math.log10(size)))
        text = _trim(f"{number:,.{places}f}")
    else:
        text = f"{number:,.{max(0, decimals)}f}"
        if float(text.replace(",", "")) == 0:
            text = text.lstrip("-")
    if sign and number > 0 and text.strip("0.,") != "":
        text = "+" + text
    return text


_COMPACT_UNITS = ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "k"))


def format_compact(value: Any, digits: int = 1, *, sign: bool = False) -> str:
    """Short magnitude form: ``1234 -> "1.2k"``, ``2_500_000 -> "2.5M"``; below 1000 as ``format_number``."""
    if _missing(value):
        return DASH
    number = float(value)
    size = abs(number)
    if size < 999.5:
        return format_number(number, sign=sign)
    prefix = "-" if number < 0 else ("+" if sign else "")
    for position, (divisor, suffix) in enumerate(_COMPACT_UNITS):
        if size >= divisor or position == len(_COMPACT_UNITS) - 1:
            text = _trim(f"{size / divisor:.{max(0, digits)}f}")
            if float(text) >= 1000 and position > 0:      # 999.96k rounds up into the next unit
                divisor, suffix = _COMPACT_UNITS[position - 1]
                text = _trim(f"{size / divisor:.{max(0, digits)}f}")
            return f"{prefix}{text}{suffix}"
    return format_number(number, sign=sign)  # pragma: no cover


def format_currency(value: Any, unit: str = "", *, decimals: Optional[int] = None,
                    compact_from: float = 1_000_000) -> str:
    """Price with an optional unit: ``format_currency(1234.5, "ex") -> "1,234.5 ex"``.
    Values at or above ``compact_from`` are abbreviated (``2.5M ex``)."""
    if _missing(value):
        return DASH
    number = float(value)
    text = format_compact(number) if abs(number) >= compact_from else format_number(number, decimals)
    return f"{text} {unit}".strip()


def format_percent(value: Any, decimals: int = 1, *, ratio: bool = False, sign: bool = False) -> str:
    """``format_percent(12.345) -> "12.3%"``; ``ratio=True`` treats the input as 0..1."""
    if _missing(value):
        return DASH
    number = float(value) * (100 if ratio else 1)
    return format_number(number, decimals, sign=sign) + "%"


class Change(NamedTuple):
    """Result of :func:`format_change`."""
    text: str        # "+12.3%"
    css_class: str   # "mt-up" | "mt-down" | "mt-flat"  (green / red / muted in STYLE)
    direction: int   # 1, -1, 0


def percent_change(old: Any, new: Any) -> Optional[float]:
    """Percentage change from ``old`` to ``new``; ``None`` when it is undefined (missing or zero base)."""
    if _missing(old) or _missing(new) or float(old) == 0:
        return None
    return (float(new) - float(old)) / abs(float(old)) * 100.0


def format_change(percent: Any, decimals: int = 1, *, flat_below: float = 0.05) -> Change:
    """Signed percentage plus the CSS class that colours it.

    >>> format_change(12.34)
    Change(text='+12.3%', css_class='mt-up', direction=1)
    """
    if _missing(percent):
        return Change(DASH, "mt-flat", 0)
    number = float(percent)
    decimals = max(0, int(decimals))
    size = abs(number)
    body = format_compact(size) if size >= 10_000 else f"{size:,.{0 if size >= 1000 else decimals}f}"
    if size < flat_below or float(body.rstrip("kMBT").replace(",", "")) == 0:   # "+0.0%" would lie
        return Change(f"{0:.{decimals}f}%", "mt-flat", 0)
    if number > 0:
        return Change(f"+{body}%", "mt-up", 1)
    return Change(f"-{body}%", "mt-down", -1)


def to_timestamp(when: Any) -> Optional[float]:
    """Epoch seconds from a datetime (naive = local time), epoch seconds/milliseconds, or ISO-8601 text."""
    if when is None or when == "" or isinstance(when, bool):
        return None
    if isinstance(when, _dt.datetime):
        return when.timestamp()
    if isinstance(when, _dt.date):
        return _dt.datetime(when.year, when.month, when.day).timestamp()
    if isinstance(when, (int, float)):
        if math.isnan(when) or math.isinf(when):
            return None
        return when / 1000.0 if abs(when) > 1e11 else float(when)
    if isinstance(when, str):
        text = when.strip()
        try:
            return to_timestamp(float(text))
        except ValueError:
            pass
        try:
            parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None and text.endswith("Z"):
            parsed = parsed.replace(tzinfo=_dt.timezone.utc)
        return parsed.timestamp()
    return None


def format_age(seconds: Any, *, short: bool = False) -> str:
    """Human age of data: ``format_age(3 * 3600) -> "3 h ago"`` (``short=True`` -> ``"3h"``).
    ``None`` -> ``"never"``; negative ages (clock skew) read as ``"just now"``."""
    if _missing(seconds):
        return "never"
    age = max(0.0, float(seconds))
    if age < 60:
        return "now" if short else "just now"
    for limit, size, unit, tiny in (
        (3600, 60, "min", "m"), (86400, 3600, "h", "h"), (14 * 86400, 86400, "d", "d"),
        (60 * 86400, 7 * 86400, "wk", "w"), (730 * 86400, 30 * 86400, "mo", "mo"),
        (math.inf, 365 * 86400, "y", "y"),
    ):
        if age < limit:
            count = int(age // size)
            return f"{count}{tiny}" if short else f"{count} {unit} ago"
    return "never"  # pragma: no cover


def format_since(when: Any, now: Any = None, *, short: bool = False) -> str:
    """:func:`format_age` for a point in time (anything :func:`to_timestamp` accepts)."""
    stamp = to_timestamp(when)
    if stamp is None:
        return "never"
    current = to_timestamp(now) if now is not None else _dt.datetime.now().timestamp()
    return format_age((current or 0) - stamp, short=short)


def format_duration(seconds: Any, *, tenths: bool = False) -> str:
    """Clock-style duration: ``75 -> "1:15"``, ``3723 -> "1:02:03"`` (``tenths=True`` -> ``"1:15.0"``)."""
    if _missing(seconds):
        return DASH
    total = float(seconds)
    negative = total < 0
    total = abs(total)
    if tenths:
        total = round(total, 1)
        whole = int(total)
        fraction = f".{int(round((total - whole) * 10)) % 10}"
    else:
        whole = int(round(total))
        fraction = ""
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    text = f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
    if negative and not whole and fraction.strip(".0") == "":
        negative = False                                 # never print "-0:00"
    return ("-" if negative else "") + text + fraction


def _local_time(stamp: float) -> Optional[_dt.datetime]:
    """``datetime.fromtimestamp`` that returns None instead of raising for out-of-range stamps."""
    try:
        return _dt.datetime.fromtimestamp(stamp)
    except (OverflowError, OSError, ValueError):
        return None


def format_datetime(when: Any, pattern: str = "%d %b %Y %H:%M") -> str:
    """Local date/time for a timestamp, e.g. ``"29 Nov 2026 14:05"``.  Unusable input -> ``DASH``."""
    stamp = to_timestamp(when)
    moment = None if stamp is None else _local_time(stamp)
    return DASH if moment is None else moment.strftime(pattern)


def staleness(age_seconds: Any, *, fresh: float = 3600, stale: float = 86400) -> str:
    """Classify data age: ``"fresh"`` (< fresh), ``"aging"``, ``"stale"`` (>= stale) or ``"unknown"``."""
    if _missing(age_seconds):
        return "unknown"
    age = float(age_seconds)
    return "fresh" if age < fresh else ("aging" if age < stale else "stale")


# ---------------------------------------------------------------------------------------------------------
# Sorting helpers (used by DataTable)
# ---------------------------------------------------------------------------------------------------------

def _rank(value: Any) -> tuple[int, Any]:
    if isinstance(value, bool):
        return (0, int(value))
    if isinstance(value, (int, float)):
        return (0, value)
    return (1, str(value).casefold())


def compare_values(a: Any, b: Any, descending: bool = False) -> int:
    """Three-way compare for *ascending* order where missing values (None / NaN) always end up last,
    even after the caller reverses the order for a descending sort (pass ``descending=True`` then)."""
    a_missing = a is None or (isinstance(a, float) and math.isnan(a))
    b_missing = b is None or (isinstance(b, float) and math.isnan(b))
    if a_missing or b_missing:
        if a_missing and b_missing:
            return 0
        last = -1 if descending else 1
        return last if a_missing else -last
    ka, kb = _rank(a), _rank(b)
    return (ka > kb) - (ka < kb)


def sort_rows(rows: Iterable[Any], key: Callable[[Any], Any], descending: bool = False) -> list:
    """Stable sort of ``rows`` by ``key(row)`` with numbers before text and missing values last."""
    present, missing = [], []
    for row in rows:
        value = key(row)
        if value is None or (isinstance(value, float) and math.isnan(value)):
            missing.append(row)
        else:
            present.append(row)
    present.sort(key=lambda row: _rank(key(row)), reverse=descending)
    return present + missing


@dataclass
class Column:
    """One :class:`DataTable` column.

    key       mapping key / attribute name / sequence index, or ``callable(row) -> value``
    title     header text
    numeric   right-align with tabular figures; numbers are formatted with :func:`format_number`
    format    ``callable(value) -> str`` overriding the default text
    css       CSS class(es) for the cell, or ``callable(row) -> str | None`` (e.g. ``"mt-up"``)
    sort      ``callable(row) -> sortable value`` (defaults to the raw value)
    render    ``callable(row) -> Gtk.Widget`` for a custom cell (sparkline, badge, currency amount ...)
    width     fixed width in px;  expand: take the remaining width;  sortable: header click sorts
    tooltip   ``callable(row) -> str | None``
    """
    key: Any
    title: str = ""
    numeric: bool = False
    format: Optional[Callable[[Any], str]] = None
    css: Any = None
    sort: Optional[Callable[[Any], Any]] = None
    render: Optional[Callable[[Any], Any]] = None
    width: Optional[int] = None
    expand: bool = False
    sortable: bool = True
    tooltip: Optional[Callable[[Any], Optional[str]]] = None

    def value(self, row: Any) -> Any:
        key = self.key
        if callable(key):
            return key(row)
        if isinstance(row, Mapping):
            return row.get(key)
        if isinstance(key, int) and isinstance(row, Sequence):
            return row[key] if -len(row) <= key < len(row) else None
        return getattr(row, key, None)

    def text(self, row: Any) -> str:
        value = self.value(row)
        if self.format is not None:
            return str(self.format(value))
        if value is None:
            return DASH
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return format_number(value)
        return str(value)

    def sort_value(self, row: Any) -> Any:
        return self.sort(row) if self.sort is not None else self.value(row)

    def css_for(self, row: Any) -> str:
        css = self.css(row) if callable(self.css) else self.css
        return css or ""


# ---------------------------------------------------------------------------------------------------------
# Chart maths
# ---------------------------------------------------------------------------------------------------------

def nice_step(span: float, target: int = 5) -> float:
    """A 1/2/5 x 10^n step that splits ``span`` into roughly ``target`` intervals."""
    if not span or span <= 0 or math.isnan(span) or math.isinf(span):
        return 1.0
    raw = span / max(1, target)
    magnitude = 10 ** math.floor(math.log10(raw))
    ratio = raw / magnitude
    factor = 1 if ratio < 1.5 else 2 if ratio < 3 else 5 if ratio < 7 else 10
    return factor * magnitude


def nice_ticks(low: float, high: float, target: int = 5) -> list[float]:
    """Evenly spaced round tick values whose first/last enclose ``[low, high]``.

    >>> nice_ticks(3, 97)
    [0.0, 20.0, 40.0, 60.0, 80.0, 100.0]
    """
    if not (math.isfinite(low) and math.isfinite(high)):
        finite = [v for v in (low, high) if math.isfinite(v)]
        low = high = finite[0] if finite else 0.0
    if low > high:
        low, high = high, low
    if low == high:
        pad = abs(low) * 0.1 or 1.0
        low, high = low - pad, high + pad
    step = nice_step(high - low, target)
    start = math.floor(low / step + 1e-9) * step
    end = math.ceil(high / step - 1e-9) * step
    count = int(round((end - start) / step))
    places = max(0, -math.floor(math.log10(step)) + 2)
    return [round(start + index * step, places) + 0.0 for index in range(count + 1)]


def tick_format(step: float) -> Callable[[float], str]:
    """Formatter matching a tick step: enough decimals to tell ticks apart, compact for thousands."""
    if step >= 1000:
        return lambda value: format_compact(value, 2)
    places = max(0, -math.floor(math.log10(step))) if step > 0 else 0
    return lambda value: format_number(value, places)


@dataclass(frozen=True)
class LinearScale:
    """Maps a data domain onto a pixel range: ``scale(value) -> px`` and ``scale.invert(px) -> value``."""
    d0: float
    d1: float
    r0: float
    r1: float

    def __call__(self, value: float) -> float:
        span = self.d1 - self.d0
        if span == 0:
            return (self.r0 + self.r1) / 2
        return self.r0 + (value - self.d0) / span * (self.r1 - self.r0)

    def invert(self, position: float) -> float:
        span = self.r1 - self.r0
        if span == 0:
            return self.d0
        return self.d0 + (position - self.r0) / span * (self.d1 - self.d0)


def value_scale(low: float, high: float, r0: float, r1: float, *, target: int = 5,
                include_zero: bool = False) -> tuple[LinearScale, list[float]]:
    """Y-axis helper: a scale over a nice domain enclosing ``[low, high]`` plus its tick values."""
    if include_zero:
        low, high = min(low, 0.0), max(high, 0.0)
    ticks = nice_ticks(low, high, target)
    return LinearScale(ticks[0], ticks[-1], r0, r1), ticks


def nearest_index(sorted_values: Sequence[float], value: float) -> int:
    """Index of the element of an ascending sequence closest to ``value`` (-1 when empty)."""
    if not sorted_values:
        return -1
    position = bisect.bisect_left(sorted_values, value)
    if position <= 0:
        return 0
    if position >= len(sorted_values):
        return len(sorted_values) - 1
    before, after = sorted_values[position - 1], sorted_values[position]
    return position if after - value < value - before else position - 1


def downsample(points: Sequence[tuple[float, float]], max_points: int) -> list[tuple[float, float]]:
    """Reduce a long series for drawing while keeping each bucket's minimum and maximum (peaks survive)."""
    count = len(points)
    if max_points < 4 or count <= max_points:
        return list(points)
    buckets = max_points // 2
    size = count / buckets
    out: list[tuple[float, float]] = []
    for bucket in range(buckets):
        chunk = points[int(bucket * size):max(int(bucket * size) + 1, int((bucket + 1) * size))]
        lowest = min(chunk, key=lambda p: p[1])
        highest = max(chunk, key=lambda p: p[1])
        out.extend(sorted({lowest, highest}, key=lambda p: p[0]))
    return out


class Rect(NamedTuple):
    x: float
    y: float
    w: float
    h: float

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h


def squarify(values: Sequence[float], x: float, y: float, w: float, h: float) -> list[Rect]:
    """Squarified treemap layout.  Returns one :class:`Rect` per input value, in input order; areas are
    proportional to the values and fill the given rectangle.  Non-positive values get an empty rect."""
    out = [Rect(x, y, 0.0, 0.0)] * len(values)
    items = sorted(((float(v), i) for i, v in enumerate(values) if not _missing(v) and float(v) > 0),
                   key=lambda item: -item[0])
    total = sum(v for v, _ in items)
    if not items or w <= 0 or h <= 0 or total <= 0:
        return out
    scale = w * h / total
    areas = [(v * scale, i) for v, i in items]
    box = [x, y, w, h]

    def worst(row: list, side: float) -> float:
        row_sum = sum(a for a, _ in row)
        largest = max(a for a, _ in row)
        smallest = min(a for a, _ in row)
        return max(side * side * largest / (row_sum * row_sum), row_sum * row_sum / (side * side * smallest))

    def place(row: list) -> None:
        row_sum = sum(a for a, _ in row)
        bx, by, bw, bh = box
        if bw >= bh:                                   # column on the left
            thickness = row_sum / bh if bh else 0
            cursor = by
            for area, index in row:
                length = area / thickness if thickness else 0
                out[index] = Rect(bx, cursor, thickness, length)
                cursor += length
            box[0], box[2] = bx + thickness, bw - thickness
        else:                                          # row on the top
            thickness = row_sum / bw if bw else 0
            cursor = bx
            for area, index in row:
                length = area / thickness if thickness else 0
                out[index] = Rect(cursor, by, length, thickness)
                cursor += length
            box[1], box[3] = by + thickness, bh - thickness

    row: list = []
    for item in areas:
        side = min(box[2], box[3])
        if not row or worst(row + [item], side) <= worst(row, side):
            row.append(item)
        else:
            place(row)
            row = [item]
    if row:
        place(row)
    return out


def grid_cells(count: int, x: float, y: float, w: float, h: float, *, aspect: float = 1.7,
               columns: Optional[int] = None) -> list[Rect]:
    """Uniform heatmap grid: ``count`` equal cells, row-major, filling the rectangle.  The column count is
    chosen so cells are close to ``aspect`` (width / height) unless ``columns`` is given."""
    if count <= 0 or w <= 0 or h <= 0:
        return []
    if columns is None:
        best, best_error = 1, math.inf
        for cols in range(1, count + 1):
            rows = math.ceil(count / cols)
            error = abs(math.log(((w / cols) / (h / rows)) / aspect))
            if error < best_error:
                best, best_error = cols, error
        columns = best
    columns = max(1, columns)
    rows = math.ceil(count / columns)
    cw, ch = w / columns, h / rows
    return [Rect(x + (i % columns) * cw, y + (i // columns) * ch, cw, ch) for i in range(count)]


_DIVERGE_NEUTRAL = (0.165, 0.160, 0.152)   # neutral grey midpoint: no hue at zero
_DIVERGE_UP = (0.110, 0.560, 0.330)
_DIVERGE_DOWN = (0.760, 0.215, 0.195)


def diverging_rgb(value: float, limit: float = 1.0) -> tuple[float, float, float]:
    """Green/red diverging colour for a signed value: ``-limit`` -> red, 0 -> neutral grey, ``+limit`` ->
    green.  Values beyond the limit are clamped."""
    if _missing(value) or _missing(limit) or not limit:
        return _DIVERGE_NEUTRAL
    t = max(-1.0, min(1.0, float(value) / abs(limit)))
    strength = abs(t) ** 0.65            # lift small moves so +/-2% is still readable
    pole = _DIVERGE_UP if t > 0 else _DIVERGE_DOWN
    return tuple(n + (p - n) * strength for n, p in zip(_DIVERGE_NEUTRAL, pole))  # type: ignore[return-value]


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def fit_zoom(image_w: float, image_h: float, view_w: float, view_h: float, *, upscale: bool = False) -> float:
    """Zoom factor that fits an image inside a viewport (never above 1.0 unless ``upscale``)."""
    if image_w <= 0 or image_h <= 0 or view_w <= 0 or view_h <= 0:
        return 1.0
    zoom = min(view_w / image_w, view_h / image_h)
    return zoom if upscale else min(1.0, zoom)


ZOOM_STEPS = (0.1, 0.25, 0.33, 0.5, 0.67, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0)


def step_zoom(zoom: float, direction: int) -> float:
    """Next/previous stop on the zoom ladder (``direction`` +1 / -1)."""
    if direction > 0:
        return next((z for z in ZOOM_STEPS if z > zoom * 1.001), ZOOM_STEPS[-1])
    return next((z for z in reversed(ZOOM_STEPS) if z < zoom * 0.999), ZOOM_STEPS[0])


# ---------------------------------------------------------------------------------------------------------
# Markdown-ish text -> Pango markup
# ---------------------------------------------------------------------------------------------------------

_MD_LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_MD_RULES = (
    (re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*"), r"<b>\1</b>"),
    (re.compile(r"__(?=\S)(.+?)(?<=\S)__"), r"<b>\1</b>"),
    (re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])"), r"<i>\1</i>"),
    (re.compile(r"(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])"), r"<i>\1</i>"),
    (re.compile(r"~~(?=\S)(.+?)(?<=\S)~~"), r"<s>\1</s>"),
)
_SAFE_LINK = re.compile(r"^(https?://|mailto:|poe2mt:)", re.I)


def _md_inline(text: str) -> str:
    parts = text.split("`")
    if len(parts) % 2 == 0:                 # unbalanced back-tick: treat the last one literally
        parts[-2:] = [parts[-2] + "`" + parts[-1]]
    out = []
    for index, part in enumerate(parts):
        escaped = html.escape(part, quote=False)
        if index % 2:
            out.append(f'<span font_family="monospace" foreground="{PALETTE["gold_bright"]}" '
                       f'background="#1e1e1d"> {escaped} </span>')
            continue

        links: list[str] = []

        def link(match: re.Match) -> str:
            target = html.unescape(match.group(2))
            if not _SAFE_LINK.match(target):
                return match.group(0)
            # The finished <a> element is parked behind a placeholder so the emphasis rules below can
            # neither touch the URL (``_a_`` in a path) nor open a tag inside it and close it outside.
            links.append(f'<a href="{html.escape(target, quote=True)}">{_md_emphasis(match.group(1))}</a>')
            return f"\x00{len(links) - 1}\x00"

        escaped = _md_emphasis(_MD_LINK.sub(link, escaped))
        out.append(re.sub("\x00(\\d+)\x00", lambda m: links[int(m.group(1))], escaped))
    return "".join(out)


def _md_emphasis(text: str) -> str:
    for pattern, replacement in _MD_RULES:
        text = pattern.sub(replacement, text)
    return text


def markdown_to_pango(text: str) -> str:
    """Convert a small, safe Markdown subset to Pango markup for a ``Gtk.Label``.

    Supported: ``#``/``##``/``###`` headings, ``-``/``*`` bullets, ``1.`` lists, ``>`` quotes, ``---`` rules,
    ``**bold**``, ``*italic*``, ``~~strike~~``, `` `code` `` and ``[text](https://link)``.
    Everything else is escaped, so arbitrary (model- or user-supplied) text can never break the markup.
    """
    lines = []
    text = str(text or "").replace("\x00", "")         # NUL is the link placeholder marker
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        stripped = line.lstrip()
        indent = "  " * ((len(line) - len(stripped)) // 2)
        heading = re.match(r"(#{1,3})\s+(.*)", stripped)
        if heading:
            level = len(heading.group(1))
            size = {1: "x-large", 2: "large", 3: "medium"}[level]
            lines.append(f'<span font_family="serif" weight="bold" size="{size}" '
                         f'foreground="{PALETTE["gold_bright"]}">{_md_inline(heading.group(2))}</span>')
        elif re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            lines.append(f'<span foreground="{PALETTE["border_strong"]}">{"─" * 32}</span>')
        elif re.match(r"[-*+]\s+", stripped):
            body = re.sub(r"^[-*+]\s+", "", stripped)
            lines.append(f'{indent} <span foreground="{PALETTE["gold"]}">•</span>  {_md_inline(body)}')
        elif re.match(r"\d+[.)]\s+", stripped):
            number, body = re.match(r"(\d+)[.)]\s+(.*)", stripped).groups()
            lines.append(f'{indent} <span foreground="{PALETTE["gold"]}">{number}.</span> {_md_inline(body)}')
        elif stripped.startswith(">"):
            lines.append(f'<span foreground="{PALETTE["muted"]}"><i>│ '
                         f'{_md_inline(stripped[1:].lstrip())}</i></span>')
        else:
            lines.append(indent + _md_inline(stripped))
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------------
# Keyboard shortcut text
# ---------------------------------------------------------------------------------------------------------

_KEY_NAMES = {
    "control": "Ctrl", "ctrl": "Ctrl", "primary": "Ctrl", "shift": "Shift", "alt": "Alt", "mod1": "Alt",
    "super": "Super", "meta": "Meta", "grave": "`", "quoteleft": "`", "escape": "Esc", "esc": "Esc",
    "return": "Enter", "enter": "Enter", "kp_enter": "Enter", "space": "Space", "tab": "Tab",
    "backspace": "Backspace", "delete": "Del", "insert": "Ins", "page_up": "PgUp", "page_down": "PgDn",
    "prior": "PgUp", "next": "PgDn", "caps_lock": "Caps Lock", "capslock": "Caps Lock", "up": "↑",
    "down": "↓", "left": "←", "right": "→", "plus": "+", "minus": "-", "comma": ",",
    "period": ".", "slash": "/", "backslash": "\\", "home": "Home", "end": "End",
}


def split_shortcut(shortcut: str) -> list[str]:
    """Key names for display from ``"Ctrl+Shift+D"`` or a GTK accelerator such as ``"<Control><Shift>d"``.

    >>> split_shortcut("<Control>grave"), split_shortcut("ctrl + caps lock")
    (['Ctrl', '`'], ['Ctrl', 'Caps Lock'])
    """
    text = (shortcut or "").strip()
    if not text:
        return []
    if "<" in text:
        parts = re.findall(r"<([^>]+)>", text) + [re.sub(r"<[^>]+>", "", text)]
    elif text == "+":
        parts = ["+"]
    else:
        parts = [p for p in re.split(r"\s*\+\s*(?=.)", text)]
    keys = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        lookup = part.lower().replace(" ", "_")
        name = _KEY_NAMES.get(lookup) or _KEY_NAMES.get(lookup.replace("_", ""))
        if name is None:
            name = part.upper() if len(part) == 1 or re.fullmatch(r"[fF]\d{1,2}", part) else part[:1].upper() + part[1:]
        keys.append(name)
    return keys


# ---------------------------------------------------------------------------------------------------------
# Item tooltip model
# ---------------------------------------------------------------------------------------------------------

def normalize_rarity(rarity: Any, item_class: Any = None) -> str:
    """Lower-case rarity key used for CSS classes and colours (``rarity-rare`` ...).  Unknown -> normal."""
    text = str(getattr(rarity, "value", rarity) or "").strip().lower()
    if text in RARITY_COLORS:
        return text
    cls = str(item_class or "").lower()
    if "currency" in cls or "currency" in text:
        return "currency"
    if "gem" in cls or "gem" in text:
        return "gem"
    if "quest" in cls:
        return "quest"
    return "normal"


def rarity_class(rarity: Any) -> str:
    """CSS class that colours an item name: ``rarity_class("Rare") -> "rarity-rare"``."""
    return "rarity-" + normalize_rarity(rarity)


@dataclass
class ItemLine:
    """One line of an item tooltip.  ``style`` is one of: prop, requirement, enchant, rune, implicit, skill,
    explicit, crafted, fractured, desecrated, unknown, corrupted, flag, description, flavour, note."""
    text: str
    style: str = "explicit"
    label: Optional[str] = None      # "Armour" for a property line "Armour: 123"
    tag: Optional[str] = None        # small trailing tag, e.g. modifier tier "T2"
    augmented: bool = False          # property value modified by quality/mods (drawn blue like in game)


@dataclass
class ItemCardModel:
    name: str
    base: str
    rarity: str
    item_class: str = ""
    sections: list[list[ItemLine]] = field(default_factory=list)

    @property
    def lines(self) -> list[ItemLine]:
        return [line for section in self.sections for line in section]


def _pick(source: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(source, Mapping):
            if name in source and source[name] is not None:
                return source[name]
        else:
            value = getattr(source, name, None)
            if value is not None and not callable(value):
                return value
    return default


def _as_list(value: Any) -> list:
    if value is None or value == "":
        return []
    if isinstance(value, (str, bytes)):
        return [line for line in str(value).splitlines() if line.strip()]
    if isinstance(value, Mapping):
        return [value]
    try:
        return list(value)
    except TypeError:
        return [value]


_MOD_STYLES = {
    "explicit": "explicit", "prefix": "explicit", "suffix": "explicit", "implicit": "implicit",
    "rune": "rune", "enchant": "enchant", "enchantment": "enchant", "crafted": "crafted",
    "fractured": "fractured", "desecrated": "desecrated", "unknown": "unknown", "unresolved": "unknown",
    "skill": "skill",
}


def _mod_line(mod: Any, default_style: str) -> Optional[ItemLine]:
    if isinstance(mod, str):
        text, kind, tier = mod, None, None
    else:
        text = _pick(mod, "text", "raw", "line", "display", "name")
        kind = _pick(mod, "kind", "type", "mod_type", "source")
        tier = _pick(mod, "tier", "tier_label")
        if text is None and isinstance(mod, (tuple, list)) and mod:
            text = mod[0]
    if text is None or not str(text).strip():
        return None
    kind_text = str(getattr(kind, "value", kind) or "").lower()
    style = _MOD_STYLES.get(kind_text, default_style)
    tag = None
    if tier not in (None, ""):
        tag = str(tier) if str(tier).upper().startswith(("T", "P", "S")) else f"T{tier}"
    text = str(text).strip()
    if style == "skill":   # "Grants Skill: Level 18 Cackling Companions" -> grey label, white value
        head, colon, rest = text.partition(":")
        if colon and rest.strip():
            return ItemLine(rest.strip(), style, label=head.strip(), tag=tag)
    return ItemLine(text, style, tag=tag)


_REQUIREMENT_FIELDS = (("strength", "Str"), ("dexterity", "Dex"), ("intelligence", "Int"))


def _requirement_text(requirements: Any) -> str:
    """One display line from text, a list, a mapping, or an object with level/strength/... fields
    (``core.item.Requirements``)."""
    if isinstance(requirements, str):
        text = requirements.strip()
    elif isinstance(requirements, Mapping):
        text = ", ".join(f"Level {v}" if str(k).lower() == "level" else f"{v} {k}"
                         for k, v in requirements.items() if v not in (None, "", 0))
    elif isinstance(requirements, (list, tuple, set, frozenset)):
        text = ", ".join(str(part) for part in requirements)
    else:
        parts = []
        level = _pick(requirements, "level")
        if level not in (None, "", 0):
            parts.append(f"Level {level}")
        for name, short in _REQUIREMENT_FIELDS:
            value = _pick(requirements, name, short.lower())
            if value not in (None, "", 0):
                parts.append(f"{value} {short}")
        parts.extend(str(part) for part in _as_list(_pick(requirements, "other")))
        if not parts:   # nothing structured: fall back to the lines as copied
            parts = [re.sub(r"^[^:]*:\s*", "", str(line)) for line in _as_list(_pick(requirements, "raw"))]
        text = ", ".join(part for part in parts if part)
    return re.sub(r"^requires:?\s*", "", text, flags=re.I)


def _line_sections(value: Any, style: str) -> list[list[ItemLine]]:
    """Text, a list of lines, or a list of line-lists (one tooltip section each) -> sections."""
    sections: list[list[ItemLine]] = []
    flat: list[ItemLine] = []
    for entry in _as_list(value):
        if isinstance(entry, (list, tuple)):
            lines = [ItemLine(str(line), style) for line in entry if str(line).strip()]
            if lines:
                sections.append(lines)
        elif str(entry).strip():
            flat.append(ItemLine(str(entry), style))
    return ([flat] if flat else []) + sections


def _prop_line(prop: Any) -> Optional[ItemLine]:
    augmented = False
    if isinstance(prop, str):
        label, _, value = prop.partition(":")
        if not _:
            return ItemLine(prop.strip(), "prop") if prop.strip() else None
        label, value = label.strip(), value.strip()
    elif isinstance(prop, (tuple, list)):
        if not prop:
            return None
        label = str(prop[0])
        value = "" if len(prop) < 2 or prop[1] is None else str(prop[1])
        augmented = bool(prop[2]) if len(prop) > 2 else False
    else:
        label = _pick(prop, "name", "label", "key")
        value = _pick(prop, "text", "display", "value", default="")
        augmented = bool(_pick(prop, "augmented", default=False))
        if label is None:
            return None
        label, value = str(label), str(value)
    value = str(value)
    if value.endswith("(augmented)"):
        value, augmented = value[:-len("(augmented)")].strip(), True
    if not value:
        return ItemLine(label, "prop")
    if value.lower().startswith(label.lower() + " "):   # sentence-style line ("Recovers 920 Life over 3 Seconds")
        return ItemLine(value, "prop")
    return ItemLine(value, "prop", label=label, augmented=augmented)


def item_card_model(item: Any) -> ItemCardModel:
    """Normalise a parsed item (mapping or object, snake_case or camelCase) into tooltip sections.

    Recognised fields (all optional): ``name``, ``base`` / ``base_type`` / ``baseType`` / ``type_line``,
    ``rarity``, ``item_class`` / ``itemClass``, ``properties`` (``(label, value[, augmented])`` tuples,
    ``{"name", "value"}`` mappings, ``"Label: value"`` text, or one ``{label: value}`` mapping), ``quality``, ``item_level`` / ``itemLevel``,
    ``sockets``, ``stack_size``, ``requirements`` (text, list or mapping), ``enchants``, ``runes`` /
    ``rune_mods``, ``implicits`` / ``implicit_mods``, ``explicits`` / ``explicit_mods``, ``modifiers`` /
    ``mods`` (mixed list whose entries carry ``type``/``kind`` and ``text``/``raw``, optional ``tier``),
    ``unknown`` / ``unresolved`` / ``unknown_lines`` / ``unresolved_lines`` / ``unknown_sections`` (kept
    and shown dimmed, never dropped), ``corrupted``, ``twice_corrupted``, ``mirrored``, ``sanctified``,
    ``unidentified`` (or ``identified=False``) - top level or inside ``flags`` -, ``description`` (lines
    or a list of line-lists), ``flavour`` / ``flavour_text`` / ``flavourText``, ``help_text``, ``note``.

    A ``core.item.ParsedItem`` is accepted as is: ``ui.ItemCard(parse_item(text))``.
    """
    item_class = str(_pick(item, "item_class", "itemClass", "class_name", default="") or "")
    rarity = normalize_rarity(_pick(item, "rarity", default=""), item_class or _pick(item, "category", default=""))
    name = str(_pick(item, "name", "title", default="") or "").strip()
    base = str(_pick(item, "base", "base_type", "baseType", "type_line", "typeLine", default="") or "").strip()
    if not name:
        name, base = base, ""
    if base == name:
        base = ""
    sections: list[list[ItemLine]] = []

    props: list[ItemLine] = []
    if item_class:
        props.append(ItemLine(item_class, "prop"))
    raw_props = _pick(item, "properties", "props")
    if isinstance(raw_props, Mapping) and _pick(raw_props, "name", "label", "key") is None:
        raw_props = list(raw_props.items())          # {"Armour": "123", "Belt": None} (poe2scout metadata)
    for prop in _as_list(raw_props):
        line = _prop_line(prop)
        if line:
            props.append(line)
    listed = {(line.label or "").lower() for line in props}
    quality = _pick(item, "quality")
    if quality not in (None, "", 0) and "quality" not in listed:
        text = str(quality)
        if isinstance(quality, (int, float)):
            text = f"+{format_number(quality)}%"
        props.append(ItemLine(text, "prop", label="Quality", augmented=True))
    sockets = _pick(item, "sockets")
    if sockets not in (None, "", [], ()) and "sockets" not in listed:
        text = sockets if isinstance(sockets, str) else " ".join(str(s) for s in _as_list(sockets))
        props.append(ItemLine(text, "prop", label="Sockets"))
    stack = _pick(item, "stack_size", "stackSize", "stack")
    if stack not in (None, "") and "stack size" not in listed:
        props.append(ItemLine(str(stack), "prop", label="Stack Size"))
    level = _pick(item, "item_level", "itemLevel", "ilvl")
    if level not in (None, "") and "item level" not in listed:
        props.append(ItemLine(str(level), "prop", label="Item Level"))
    if props:
        sections.append(props)

    requirements = _pick(item, "requirements", "requires")
    if requirements:
        text = _requirement_text(requirements)
        if text:
            sections.append([ItemLine(text, "requirement", label="Requires")])

    # Objects already listed in the mixed ``modifiers`` list are not repeated when the item also offers
    # per-kind views of the same objects (``core.item.ParsedItem.implicits`` ...).
    mixed_source = _as_list(_pick(item, "modifiers", "mods"))
    seen = {id(mod) for mod in mixed_source if not isinstance(mod, str)}

    def mods(default_style: str, *names: str) -> list[ItemLine]:
        source = [m for m in _as_list(_pick(item, *names)) if id(m) not in seen]
        return [line for line in (_mod_line(m, default_style) for m in source) if line]

    mixed = [line for line in (_mod_line(m, "explicit") for m in mixed_source) if line]
    by_style: dict[str, list[ItemLine]] = {}
    for line in mixed:
        by_style.setdefault("explicit" if line.style in ("crafted", "fractured", "desecrated") else line.style,
                            []).append(line)
    groups = (
        ("enchant", mods("enchant", "enchants", "enchant_mods", "enchantMods")),
        ("rune", mods("rune", "runes", "rune_mods", "runeMods")),
        ("implicit", mods("implicit", "implicits", "implicit_mods", "implicitMods")),
        ("skill", []),   # "Grants Skill: ..." lines arrive through the mixed ``modifiers`` list
        ("explicit", mods("explicit", "explicits", "explicit_mods", "explicitMods")),
        ("unknown", mods("unknown", "unknown", "unresolved", "unknown_lines", "unknownLines",
                         "unresolved_lines", "unresolvedLines")),
    )
    for style, direct in groups:
        lines = direct + by_style.get(style, [])
        if lines:
            sections.append(lines)
    sections.extend(_line_sections(_pick(item, "unknown_sections", "unknownSections"), "unknown"))

    nested_flags = _pick(item, "flags")
    if isinstance(nested_flags, (str, bytes, list, tuple)):
        nested_flags = None

    def flag(*names: str) -> bool:
        return bool(_pick(item, *names, default=False)) or \
            (nested_flags is not None and bool(_pick(nested_flags, *names, default=False)))

    flags: list[ItemLine] = []
    identified = _pick(item, "identified")
    if flag("unidentified") or identified is False:
        flags.append(ItemLine("Unidentified", "corrupted"))
    if flag("mirrored"):
        flags.append(ItemLine("Mirrored", "flag"))
    if flag("sanctified"):
        flags.append(ItemLine("Sanctified", "flag"))
    if flag("twice_corrupted", "twiceCorrupted"):
        flags.append(ItemLine("Twice Corrupted", "corrupted"))
    elif flag("corrupted"):
        flags.append(ItemLine("Corrupted", "corrupted"))
    if flags:
        sections.append(flags)

    sections.extend(_line_sections(_pick(item, "description", "desc"), "description"))
    flavour = _pick(item, "flavour", "flavour_text", "flavourText", "flavor", "flavor_text")
    if flavour:
        sections.append([ItemLine(str(line), "flavour") for line in _as_list(flavour)])
    sections.extend(_line_sections(_pick(item, "help_text", "helpText"), "description"))
    note = _pick(item, "note")
    if note:
        sections.append([ItemLine(str(note), "note")])
    return ItemCardModel(name=name or "Unknown item", base=base, rarity=rarity, item_class=item_class,
                         sections=sections)


# ---------------------------------------------------------------------------------------------------------
# Cancellation: Token / Ticket
# ---------------------------------------------------------------------------------------------------------

class Token:
    """Generation counter used to discard late results.

    Keep one per "thing the user can change" (the selected league, the item being priced, a search box).
    Every time the selection changes call :meth:`renew` and pass the token to :func:`run_async`; results
    that were requested for an older generation are dropped silently.

        self.token = ui.Token()
        ui.run_async(lambda: fetch(league), self.show, self.failed, token=self.token.renew())
    """

    def __init__(self) -> None:
        self._generation = 0
        self._lock = threading.Lock()

    @property
    def generation(self) -> int:
        return self._generation

    def cancel(self) -> None:
        """Invalidate every ticket issued so far (pending results will be discarded)."""
        with self._lock:
            self._generation += 1

    def renew(self) -> "Token":
        """Cancel everything in flight and return ``self`` (handy inline in a ``run_async`` call)."""
        self.cancel()
        return self

    def ticket(self) -> "Ticket":
        """Snapshot of the current generation; ``ticket.valid`` turns False after cancel()/renew()."""
        return Ticket(self, self._generation)


class Ticket:
    """A claim on one generation of a :class:`Token`.  Truthy while still current.  Worker code may poll
    ``ticket.valid`` to stop early."""
    __slots__ = ("token", "generation")

    def __init__(self, token: Token, generation: int) -> None:
        self.token = token
        self.generation = generation

    @property
    def valid(self) -> bool:
        return self.token.generation == self.generation

    def __bool__(self) -> bool:
        return self.valid

    def __repr__(self) -> str:
        return f"<Ticket gen={self.generation} valid={self.valid}>"


@dataclass
class Series:
    """One line of a :class:`LineChart`: ``points`` are ``(x, y)`` pairs sorted by x."""
    name: str = ""
    points: list = field(default_factory=list)
    color: Optional[str] = None


_POINT_X = ("x", "t", "time", "timestamp", "date")
_POINT_Y = ("y", "value", "price", "rate")


def _pick_ci(source: Mapping, names: Sequence[str]) -> Any:
    """First non-None value among ``names`` in a mapping, matching keys case-insensitively."""
    lowered = {str(key).lower(): value for key, value in source.items()}
    for name in names:
        value = lowered.get(name)
        if value is not None:
            return value
    return None


def normalize_series(data: Any) -> list[Series]:
    """Accepts what callers naturally have and returns clean :class:`Series` objects.

    * ``[1, 2, 3]``                              one unnamed series, x = 0, 1, 2
    * ``[(x, y), ...]``                          one unnamed series
    * ``{"name": ..., "points": [...], "color": ...}`` or a :class:`Series`
    * a list of any of the above                  several series
    * ``{"Divine": [...], "Chaos": [...]}``      several named series

    * ``[{"time": "2026-11-25T00:00:00Z", "price": 4.2}, ...]``  point mappings (API history rows)

    Point mappings are read case-insensitively: x from ``x`` / ``t`` / ``time`` / ``timestamp`` / ``date``,
    y from ``y`` / ``value`` / ``price`` / ``rate``.  An x that is ISO-8601 text or a datetime becomes epoch
    seconds (so the axis is labelled as dates).  Points whose x or y is missing are dropped; points are
    sorted by x.
    """
    def x_of(value: Any) -> Optional[float]:
        if isinstance(value, (str, _dt.date)):
            try:
                return float(value)          # numeric text
            except (TypeError, ValueError):
                return to_timestamp(value)
        return None if _missing(value) or isinstance(value, bool) else float(value)

    def points_of(values: Any) -> list:
        out = []
        if isinstance(values, (str, bytes, Mapping)) or values is None:
            return out
        try:
            entries = list(values)
        except TypeError:
            return out
        for index, entry in enumerate(entries):
            if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                x, y = entry[0], entry[1]
            elif isinstance(entry, Mapping):
                x, y = _pick_ci(entry, _POINT_X), _pick_ci(entry, _POINT_Y)
            else:
                x, y = index, entry
            x = x_of(x)
            if x is None or _missing(y) or isinstance(y, bool):
                continue
            out.append((x, float(y)))
        out.sort(key=lambda p: p[0])
        return out

    def one(entry: Any, name: str = "") -> Series:
        if isinstance(entry, Series):
            return Series(entry.name, points_of(entry.points), entry.color)
        if isinstance(entry, Mapping):
            return Series(str(entry.get("name", name) or ""), points_of(entry.get("points", entry.get("values"))),
                          entry.get("color"))
        return Series(name, points_of(entry))

    if data is None:
        return []
    if isinstance(data, Series):
        return [one(data)]
    if isinstance(data, Mapping):
        if "points" in data or "values" in data:
            return [one(data)]
        return [one(values, str(name)) for name, values in data.items()]
    if isinstance(data, (str, bytes)):
        return []
    try:
        items = list(data)
    except TypeError:
        return []
    if not items:
        return []
    first = items[0]
    if isinstance(first, Mapping) and "points" not in first and "values" not in first \
            and _pick_ci(first, _POINT_Y) is not None:
        return [one(items)]                                         # one series of point mappings
    if isinstance(first, (Series, Mapping)):
        return [one(entry) for entry in items]
    if isinstance(first, (list, tuple)) and first and isinstance(first[0], (list, tuple, Mapping)):
        return [one(entry) for entry in items]
    if isinstance(first, (list, tuple)) and len(first) != 2:      # list of plain y-lists
        return [one(entry) for entry in items]
    return [one(items)]


# =========================================================================================================
# GTK widgets
# =========================================================================================================

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
import cairo  # noqa: E402
from gi.repository import Gdk, Gio, GLib, GObject, Graphene, Gsk, Gtk, Pango  # noqa: E402

STYLE = b"""
@define-color mt_bg #0e0f11;
@define-color mt_bg_deep #08090a;
@define-color mt_surface #151516;
@define-color mt_surface_2 #1b1b1c;
@define-color mt_surface_3 #272624;
@define-color mt_border #2e2d2b;
@define-color mt_border_strong #4b463e;
@define-color mt_bronze #8a6d3f;
@define-color mt_gold #c9a366;
@define-color mt_gold_bright #f2d7a0;
@define-color mt_ivory #f1ece2;
@define-color mt_text #dbd6cb;
@define-color mt_muted #a99d87;
@define-color mt_dim #7d786e;
@define-color mt_green #6fcf8e;
@define-color mt_red #ec6f66;
@define-color mt_amber #e8b65a;
@define-color mt_ember #b8443b;
@define-color mt_blue #7fb2e5;

/* ---- base ------------------------------------------------------------------------------------------ */
selection {background-color:alpha(@mt_gold,.36);color:@mt_ivory;}
label link, link {color:#e9c47f;}
label link:hover, link:hover {color:#fff2d5;}
separator {background:alpha(@mt_gold,.16);min-width:1px;min-height:1px;}
paned > separator {background-color:transparent;background-image:image(@mt_border);}
spinner {color:@mt_gold;}
scrolledwindow > overshoot, scrolledwindow > undershoot {background:none;border:none;box-shadow:none;}

/* ---- typography ------------------------------------------------------------------------------------ */
.mt-h1 {font-family:serif;font-size:26px;font-weight:700;color:#f4e5c9;}
.mt-h2 {font-family:serif;font-size:19px;font-weight:700;color:#edd5a6;}
.mt-h3 {font-family:serif;font-size:15px;font-weight:700;color:#e6c48c;}
.mt-kicker {font-size:11px;font-weight:700;letter-spacing:1.3px;color:@mt_muted;text-transform:uppercase;}
.mt-subtitle {font-size:13px;color:#c6baa8;}
.mt-caption {font-size:12px;color:#c6baa8;}
.mt-muted {color:@mt_muted;}
.mt-dim {color:@mt_dim;}
.mt-strong {font-weight:700;color:@mt_ivory;}
.mt-mono {font-family:monospace;}
.mt-numeric {font-feature-settings:"tnum";}
.mt-up {color:@mt_green;}
.mt-down {color:@mt_red;}
.mt-flat {color:@mt_dim;}
.mt-gold {color:@mt_gold_bright;}
.mt-rich {color:@mt_text;}

/* ---- buttons --------------------------------------------------------------------------------------- */
button {background-color:#181716;background-image:linear-gradient(to bottom,#1f1e1d,#171716);color:#eadfc9;
  border:1px solid #3b3833;border-radius:4px;padding:5px 12px;min-height:22px;
  box-shadow:inset 0 1px rgba(255,235,190,.05);transition:all 120ms ease-out;outline-color:transparent;}
button:hover {background-image:linear-gradient(to bottom,#282624,#1f1e1c);border-color:#ae8852;color:#fff2d5;}
button:active, button:checked {background-image:linear-gradient(to bottom,#252320,#2a2824);border-color:@mt_gold;
  color:@mt_gold_bright;box-shadow:inset 0 1px 3px rgba(0,0,0,.45);}
button:disabled {opacity:.45;}
button:focus-visible, switch:focus-visible, checkbutton:focus-visible > check, checkbutton:focus-visible > radio,
scale:focus-visible > trough > slider, expander-widget > box > title:focus-visible,
row:focus-visible, flowboxchild:focus-visible {outline:2px solid alpha(@mt_gold_bright,.75);outline-offset:1px;}
button.primary, button.suggested-action {background-image:linear-gradient(to bottom,#c39a57,#96733c);
  color:#0e0d0c;border-color:#e2c084;font-weight:700;box-shadow:inset 0 1px rgba(255,255,255,.22);}
button.primary:hover, button.suggested-action:hover {background-image:linear-gradient(to bottom,#dbb26c,#ab8547);
  color:#090807;border-color:#ffe6b3;}
button.primary:active, button.suggested-action:active {background-image:linear-gradient(to bottom,#93703a,#a9834a);}
button.danger, button.destructive-action {background-image:linear-gradient(to bottom,#84302a,#5f211d);color:#ffe4df;
  border-color:#b9574d;}
button.danger:hover, button.destructive-action:hover {background-image:linear-gradient(to bottom,#a23c34,#752923);
  border-color:#ef8d82;color:#ffffff;}
button.flat {background:none;border-color:transparent;box-shadow:none;}
button.flat:hover {background:rgba(255,235,190,.08);border-color:transparent;}
button.flat:active, button.flat:checked {background:rgba(255,235,190,.14);border-color:alpha(@mt_gold,.5);}
button.small {padding:2px 9px;min-height:18px;font-size:12px;}
button.mt-icon {padding:5px 7px;min-width:20px;}
button.small.mt-icon {padding:2px 5px;}
button.mt-linkish {background:none;border-color:transparent;box-shadow:none;color:#e9c47f;padding:2px 4px;}
button.mt-linkish:hover {color:#fff2d5;background:rgba(255,235,190,.06);}
button.mt-success {border-color:@mt_green;color:@mt_green;}
button > box > image, button > image {-gtk-icon-size:15px;}

/* ---- text inputs ----------------------------------------------------------------------------------- */
entry, spinbutton {background:#0b0b0b;color:#f0e3ce;border:1px solid #34322e;border-radius:4px;
  min-height:32px;caret-color:@mt_gold_bright;box-shadow:inset 0 1px 2px rgba(0,0,0,.5);
  outline-color:transparent;transition:border-color 120ms ease-out, box-shadow 120ms ease-out;}
entry {padding:0 9px;}
entry:hover, spinbutton:hover {border-color:#4d4941;}
entry:focus-within, spinbutton:focus-within {border-color:@mt_gold;
  box-shadow:inset 0 1px 2px rgba(0,0,0,.5), 0 0 0 2px alpha(@mt_gold,.22);outline-color:transparent;}
entry:disabled, spinbutton:disabled {opacity:.5;}
entry > text > placeholder, text > placeholder {color:#767066;}
entry > image {color:@mt_muted;-gtk-icon-size:15px;margin:0 2px;}
entry > image:hover {color:@mt_gold_bright;}
entry.error {border-color:@mt_red;box-shadow:0 0 0 2px alpha(@mt_red,.2);}
entry.small {min-height:26px;font-size:12px;}
spinbutton > text {padding:0 9px;min-width:44px;background:none;color:#f0e3ce;}
spinbutton > button {background:none;border:none;border-left:1px solid #302f2d;border-radius:0;box-shadow:none;
  padding:0 8px;min-height:0;color:@mt_muted;}
spinbutton > button:hover {background:rgba(255,235,190,.08);color:@mt_gold_bright;}
spinbutton > button:disabled {opacity:.35;}
textview {background:#0b0b0b;color:#f0e3ce;caret-color:@mt_gold_bright;}
textview > text {background:#0b0b0b;color:#f0e3ce;}
.mt-textframe {border:1px solid #34322e;border-radius:4px;background:#0b0b0b;}
.mt-textframe:focus-within {border-color:@mt_gold;box-shadow:0 0 0 2px alpha(@mt_gold,.22);}

/* ---- dropdown + popovers --------------------------------------------------------------------------- */
dropdown {min-height:32px;}
dropdown > button {padding:3px 10px;min-height:24px;}
dropdown > button > box {border-spacing:8px;}
dropdown arrow, combobox arrow {color:@mt_gold;min-width:14px;min-height:14px;}
popover {background:none;}
popover > contents {background:#151414;color:@mt_text;border:1px solid @mt_border_strong;border-radius:6px;
  padding:4px;box-shadow:0 6px 18px rgba(0,0,0,.6);}
popover > arrow {background:#151414;border:1px solid @mt_border_strong;}
popover listview, popover list, popover scrolledwindow {background:none;color:@mt_text;}
popover listview > row, popover list > row {padding:6px 10px;border-radius:4px;min-height:20px;color:@mt_text;}
popover listview > row:hover, popover list > row:hover {background:rgba(255,235,190,.08);}
popover listview > row:selected, popover list > row:selected {background:#272624;color:@mt_gold_bright;}
popover listview > row image {margin-left:12px;color:@mt_gold_bright;}
popover modelbutton {padding:6px 10px;border-radius:4px;color:@mt_text;min-height:20px;}
popover modelbutton:hover {background:rgba(255,235,190,.08);color:@mt_ivory;}
popover entry {margin:2px 2px 6px;}

/* ---- switch / check / radio ------------------------------------------------------------------------ */
switch {background:#1e1e1d;background-image:none;border:1px solid #3b3833;border-radius:14px;min-width:42px;
  min-height:22px;padding:0;outline-color:transparent;transition:all 140ms ease-out;}
switch:hover {border-color:#ae8852;}
switch:checked {background-image:linear-gradient(to bottom,#c39a57,#8e6c38);border-color:#e2c084;}
switch:disabled {opacity:.45;}
switch > slider {background:#cfc6b4;border:none;border-radius:50%;min-width:18px;min-height:18px;margin:2px;
  box-shadow:0 1px 2px rgba(0,0,0,.55);}
switch:checked > slider {background:#fff6df;}
switch > image {color:transparent;}
checkbutton {padding:3px 0;color:@mt_text;outline-color:transparent;}
checkbutton > label {margin-left:7px;}
check, radio {background:#0b0b0b;border:1px solid #4d4941;min-width:16px;min-height:16px;border-radius:3px;
  color:transparent;-gtk-icon-size:14px;box-shadow:inset 0 1px 2px rgba(0,0,0,.5);}
radio {border-radius:50%;}
checkbutton:hover > check, checkbutton:hover > radio {border-color:@mt_gold;}
check:checked, check:indeterminate, radio:checked {background:#b88e4d;border-color:#e9c47f;color:#0e0d0c;}
check:disabled, radio:disabled {opacity:.45;}

/* ---- scale ----------------------------------------------------------------------------------------- */
scale {min-height:18px;padding:8px 6px;outline-color:transparent;}
scale > trough {background:#282624;border:none;border-radius:3px;min-height:5px;min-width:5px;}
scale > trough > highlight {background-image:linear-gradient(to right,#a8803f,#e9c47f);border-radius:3px;
  min-height:5px;min-width:5px;}
scale > trough > slider {background:#f1d18f;border:1px solid #3e3931;border-radius:3px;
  box-shadow:0 1px 3px rgba(0,0,0,.6);transition:background 100ms;}
scale.horizontal > trough > slider {min-width:9px;min-height:17px;margin:-7px 0;}
scale.vertical > trough > slider {min-width:17px;min-height:9px;margin:0 -7px;}
scale > trough > slider:hover, scale > trough > slider:active {background:#fff2d5;}
scale:disabled {opacity:.45;}
scale > value {color:@mt_gold_bright;font-feature-settings:"tnum";}
scale marks, scale mark > indicator {color:@mt_dim;}
progressbar > trough {background:#1e1e1d;border:1px solid #302f2d;border-radius:4px;min-height:8px;}
progressbar > trough > progress {background-color:#c39a57;background-image:linear-gradient(to right,#a8803f,#e9c47f);
  border:none;box-shadow:none;border-radius:3px;min-height:8px;margin:0;}
progressbar > text {color:@mt_muted;font-size:11px;}
levelbar > trough {background:#1e1e1d;border-radius:4px;padding:1px;}
levelbar > trough > block.filled {background:#c39a57;border-radius:3px;min-height:6px;}
levelbar > trough > block.empty {background:none;}

/* ---- scrollbars ------------------------------------------------------------------------------------ */
scrollbar {background:transparent;border:none;}
scrollbar > range > trough {background:transparent;border:none;}
scrollbar > range > trough > slider {background-color:#3f3b34;border:3px solid transparent;
  background-clip:padding-box;border-radius:8px;min-width:6px;min-height:6px;transition:background-color 120ms;}
scrollbar.vertical > range > trough > slider {min-height:36px;}
scrollbar.horizontal > range > trough > slider {min-width:36px;}
scrollbar > range > trough > slider:hover {background-color:#8a6d3f;}
scrollbar > range > trough > slider:active {background-color:@mt_gold;}

/* ---- tooltips -------------------------------------------------------------------------------------- */
tooltip, tooltip.background {background:#100f0e;color:#eadfc9;border:1px solid #4d4941;border-radius:5px;
  padding:5px 9px;box-shadow:0 4px 12px rgba(0,0,0,.6);}
tooltip label {color:#eadfc9;font-size:12px;}

/* ---- expander / lists ------------------------------------------------------------------------------ */
expander-widget > box > title {padding:4px 2px;color:#e6c48c;font-weight:700;border-radius:4px;}
expander-widget > box > title:hover {color:#fff2d5;}
expander-widget expander {color:@mt_gold;min-width:14px;min-height:14px;}
.mt-list, list.mt-list {background:none;color:@mt_text;}
.mt-list > row {padding:7px 10px;border-radius:4px;color:@mt_text;}
.mt-list > row:hover {background:rgba(255,235,190,.06);}
.mt-list > row:selected {background:#272624;color:@mt_gold_bright;}
.mt-nav {padding:6px;}
.mt-nav > row {padding:7px 10px 7px 12px;margin:1px 0;}
.mt-nav > row:selected {box-shadow:inset 3px 0 0 @mt_gold;}
.mt-nav > row:selected label {color:@mt_gold_bright;}
.mt-nav > row:focus-visible {outline:1px solid @mt_gold;outline-offset:-1px;}
.mt-nav > row.mt-nav-section {padding:12px 10px 4px 12px;background:none;box-shadow:none;}
.mt-nav > row.mt-nav-section:first-child {padding-top:4px;}
.mt-nav .mt-nav-trailing {color:@mt_dim;font-size:11px;font-feature-settings:"tnum";}
.mt-nav > row:selected .mt-nav-trailing {color:@mt_gold;}

/* ---- layout scaffolds ------------------------------------------------------------------------------ */
.mt-page {background:none;}
.mt-toolbar {min-height:34px;}
.mt-side {background:#121211;border:1px solid @mt_border;border-radius:6px;}
.mt-card {background:@mt_surface;border:1px solid @mt_border;border-radius:6px;padding:14px;}
.mt-card.raised {background-image:linear-gradient(to bottom,#1b1a19,#151514);border-color:@mt_border_strong;
  box-shadow:0 2px 8px rgba(0,0,0,.35);}
.mt-card.flush {padding:0;}
.mt-card.accent {border-top:2px solid @mt_bronze;}
.mt-well {background:@mt_bg_deep;border:1px solid #201f1e;border-radius:5px;padding:10px;}
.mt-section-title {font-family:serif;font-size:17px;font-weight:700;color:#edd5a6;}
.mt-section-rule {background-image:linear-gradient(to right,alpha(@mt_gold,.45),alpha(@mt_gold,0));min-height:1px;}

/* ---- stats ----------------------------------------------------------------------------------------- */
.mt-stat-row {padding:3px 0;}
.mt-stat-label {color:@mt_muted;}
.mt-stat-value {color:@mt_ivory;font-weight:600;font-feature-settings:"tnum";}
.mt-tile {background-image:linear-gradient(to bottom,#1b1a19,#151514);border:1px solid @mt_border_strong;
  border-radius:6px;padding:12px 14px;}
.mt-tile-value {font-family:serif;font-size:25px;font-weight:700;color:#fff2d5;font-feature-settings:"tnum";}
.mt-tile-note {font-size:12px;}

/* ---- badges / pills -------------------------------------------------------------------------------- */
.mt-badge {font-size:10px;font-weight:700;letter-spacing:.8px;padding:1px 8px;border-radius:10px;
  border:1px solid @mt_border_strong;color:@mt_muted;background:#1a1919;text-transform:uppercase;}
.mt-badge.accent {color:#0e0d0c;background:#c9a15f;border-color:#e9c47f;}
.mt-badge.success {color:#8fe0a6;border-color:#2f6b45;background:#13271b;}
.mt-badge.warning {color:#f0c676;border-color:#7a5a1f;background:#2b2010;}
.mt-badge.error {color:#ff9d94;border-color:#8a3530;background:#2e1513;}
.mt-badge.info {color:#9cc6ee;border-color:#2f567a;background:#13202d;}
.mt-badge.plain {text-transform:none;letter-spacing:0;font-size:11px;font-weight:600;}
.mt-status {font-size:12px;color:@mt_text;}
.mt-dot {font-size:9px;}
.mt-dot.success, .mt-status.success > .mt-dot {color:@mt_green;}
.mt-dot.warning, .mt-status.warning > .mt-dot {color:@mt_amber;}
.mt-dot.error, .mt-status.error > .mt-dot {color:@mt_red;}
.mt-dot.info, .mt-status.info > .mt-dot {color:@mt_blue;}
.mt-dot.neutral, .mt-status.neutral > .mt-dot {color:@mt_dim;}
.rarity-normal {color:#c8c8c8;}
.rarity-magic {color:#8888ff;}
.rarity-rare {color:#ffff77;}
.rarity-unique {color:#af6025;}
.rarity-currency {color:#aa9e82;}
.rarity-gem {color:#1ba29b;}
.rarity-quest {color:#4ae63a;}
.mt-keycap {font-family:monospace;font-size:11px;font-weight:700;color:#eadfc9;
  background-image:linear-gradient(to bottom,#282726,#1b1a19);border:1px solid #44413d;border-bottom-width:2px;
  border-radius:4px;padding:1px 6px;min-width:10px;}
.mt-keyplus {color:@mt_dim;font-size:11px;}

/* ---- currency -------------------------------------------------------------------------------------- */
.mt-currency-value {font-weight:600;color:@mt_ivory;font-feature-settings:"tnum";}
.mt-currency-unit {color:@mt_muted;font-size:12px;}
.mt-currency.large .mt-currency-value {font-family:serif;font-size:20px;font-weight:700;color:#fff2d5;}

/* ---- item tooltip card ----------------------------------------------------------------------------- */
.mt-item {background:rgba(8,7,6,.97);border:1px solid #433e39;border-radius:2px;
  box-shadow:0 3px 14px rgba(0,0,0,.55);}
.mt-item-header {padding:7px 18px 6px;border-bottom:1px solid #433e39;}
.mt-item-name {font-family:serif;font-size:17px;font-weight:700;}
.mt-item-base {font-family:serif;font-size:15px;}
.mt-item-body {padding:7px 16px 10px;}
.mt-item-line {font-size:13px;}
.mt-item-sep {min-height:1px;margin:5px 22px;}
.mt-item.rarity-normal {border-color:#77746e;}
.mt-item.rarity-magic {border-color:#5a5aa8;}
.mt-item.rarity-rare {border-color:#9b9740;}
.mt-item.rarity-unique {border-color:#8c4d1e;}
.mt-item.rarity-currency {border-color:#7b7260;}
.mt-item.rarity-gem {border-color:#177c77;}
.mt-item.rarity-quest {border-color:#2f8f27;}
.mt-item.rarity-normal .mt-item-header {background-image:linear-gradient(to bottom,rgba(200,200,200,.20),rgba(200,200,200,.06));border-color:#77746e;}
.mt-item.rarity-magic .mt-item-header {background-image:linear-gradient(to bottom,rgba(110,110,255,.26),rgba(110,110,255,.08));border-color:#5a5aa8;}
.mt-item.rarity-rare .mt-item-header {background-image:linear-gradient(to bottom,rgba(230,220,90,.22),rgba(230,220,90,.06));border-color:#9b9740;}
.mt-item.rarity-unique .mt-item-header {background-image:linear-gradient(to bottom,rgba(175,96,37,.38),rgba(175,96,37,.12));border-color:#8c4d1e;}
.mt-item.rarity-currency .mt-item-header {background-image:linear-gradient(to bottom,rgba(170,158,130,.24),rgba(170,158,130,.07));border-color:#7b7260;}
.mt-item.rarity-gem .mt-item-header {background-image:linear-gradient(to bottom,rgba(27,162,155,.28),rgba(27,162,155,.08));border-color:#177c77;}
.mt-item.rarity-quest .mt-item-header {background-image:linear-gradient(to bottom,rgba(74,230,58,.22),rgba(74,230,58,.06));border-color:#2f8f27;}
.mt-item.rarity-normal .mt-item-sep {background-image:linear-gradient(to right,rgba(200,200,200,0),rgba(200,200,200,.55),rgba(200,200,200,0));}
.mt-item.rarity-magic .mt-item-sep {background-image:linear-gradient(to right,rgba(136,136,255,0),rgba(136,136,255,.6),rgba(136,136,255,0));}
.mt-item.rarity-rare .mt-item-sep {background-image:linear-gradient(to right,rgba(255,255,119,0),rgba(255,255,119,.5),rgba(255,255,119,0));}
.mt-item.rarity-unique .mt-item-sep {background-image:linear-gradient(to right,rgba(175,96,37,0),rgba(175,96,37,.8),rgba(175,96,37,0));}
.mt-item.rarity-currency .mt-item-sep {background-image:linear-gradient(to right,rgba(170,158,130,0),rgba(170,158,130,.6),rgba(170,158,130,0));}
.mt-item.rarity-gem .mt-item-sep {background-image:linear-gradient(to right,rgba(27,162,155,0),rgba(27,162,155,.7),rgba(27,162,155,0));}
.mt-item.rarity-quest .mt-item-sep {background-image:linear-gradient(to right,rgba(74,230,58,0),rgba(74,230,58,.6),rgba(74,230,58,0));}
.mt-item .prop-label {color:#7f7f7f;}
.mt-item .prop-value {color:#ffffff;}
.mt-item .prop-value.augmented {color:#8888ff;}
.mt-item .explicit, .mt-item .implicit {color:#8888ff;}
.mt-item .enchant, .mt-item .crafted {color:#b4b4ff;}
.mt-item .rune {color:#a8d8ff;}
.mt-item .fractured {color:#a29162;}
.mt-item .desecrated {color:#6ccf5c;}
.mt-item .unknown {color:#8c8577;font-style:italic;}
.mt-item .corrupted {color:#d20000;}
.mt-item .flag, .mt-item .skill {color:#aa9e82;}
.mt-item .description {color:#7f7f7f;font-style:italic;}
.mt-item .flavour {color:#af6025;font-style:italic;}
.mt-item .note {color:#aa9e82;}
.mt-item .mt-item-tag {font-size:9px;font-weight:700;color:#b8a588;border:1px solid #3b3833;border-radius:3px;
  padding:0 4px;}

/* ---- data table ------------------------------------------------------------------------------------ */
columnview {background:@mt_surface;color:@mt_text;border:1px solid @mt_border;border-radius:5px;}
columnview > header {background:#171716;border-bottom:1px solid #3b3833;}
columnview > header > button {background:none;border:none;border-radius:0;box-shadow:none;padding:7px 10px;
  font-size:11px;font-weight:700;letter-spacing:1px;color:@mt_muted;text-transform:uppercase;min-height:18px;}
columnview > header > button:hover {color:@mt_gold_bright;background:rgba(255,235,190,.05);}
columnview > header > button sort-indicator {color:@mt_gold;min-width:12px;min-height:12px;}
columnview > listview {background:none;color:@mt_text;}
columnview > listview > row {padding:0;background:none;color:@mt_text;border-bottom:1px solid rgba(255,235,190,.05);}
columnview > listview > row:hover {background:rgba(255,235,190,.05);}
columnview > listview > row:selected {background:#21201d;color:@mt_ivory;}
columnview > listview > row > cell {padding:7px 10px;}
columnview.compact > listview > row > cell {padding:3px 8px;}
columnview.compact > header > button {padding:4px 8px;}
.mt-table-empty {color:@mt_dim;}

/* ---- state views / banners / toasts ---------------------------------------------------------------- */
.mt-state {padding:28px;}
.mt-state-icon {color:#655e4f;-gtk-icon-size:44px;}
.mt-state-icon.error {color:#b9574d;}
.mt-state-title {font-family:serif;font-size:19px;font-weight:700;color:#e8d5ae;}
.mt-state-text {color:@mt_muted;}
.mt-state-detail {color:@mt_dim;font-family:monospace;font-size:11px;}
.mt-banner {border:1px solid @mt_border_strong;border-left-width:3px;border-radius:4px;padding:6px 12px;
  background:#171716;color:@mt_text;}
.mt-banner image {-gtk-icon-size:15px;}
.mt-banner.info {border-color:#2f567a;background:#131c26;}
.mt-banner.info image {color:@mt_blue;}
.mt-banner.success {border-color:#2f6b45;background:#12211a;}
.mt-banner.success image {color:@mt_green;}
.mt-banner.warning {border-color:#8a6520;background:#261d0e;}
.mt-banner.warning image {color:@mt_amber;}
.mt-banner.error {border-color:#8a3530;background:#281412;}
.mt-banner.error image {color:@mt_red;}
.mt-banner.neutral image {color:@mt_muted;}
.mt-banner-detail {color:@mt_muted;font-size:12px;}
.mt-toast {background:#1c1b19;color:@mt_ivory;border:1px solid @mt_bronze;border-radius:6px;padding:7px 8px 7px 14px;
  box-shadow:0 6px 20px rgba(0,0,0,.65);}
.mt-toast.success {border-color:#3f8f5d;}
.mt-toast.success image.mt-toast-icon {color:@mt_green;}
.mt-toast.warning {border-color:#a67a26;}
.mt-toast.warning image.mt-toast-icon {color:@mt_amber;}
.mt-toast.error {border-color:#b9574d;}
.mt-toast.error image.mt-toast-icon {color:@mt_red;}
.mt-toast.info image.mt-toast-icon {color:@mt_gold;}
window.mt-dialog {background:#121111;color:@mt_text;border:1px solid @mt_bronze;}
.mt-dialog-title {font-family:serif;font-size:20px;font-weight:700;color:#f4e5c9;}
.mt-dialog-body {color:#d6cdbc;}

/* ---- segmented control ----------------------------------------------------------------------------- */
.mt-segmented {background:#0b0b0b;border:1px solid #34322e;border-radius:5px;padding:2px;}
.mt-segmented > button {background:none;border:1px solid transparent;box-shadow:none;border-radius:3px;
  padding:3px 12px;color:@mt_muted;min-height:20px;}
.mt-segmented > button:hover {color:@mt_ivory;background:rgba(255,235,190,.07);}
.mt-segmented > button:checked {background-image:linear-gradient(to bottom,#36332d,#252320);border-color:@mt_bronze;
  color:@mt_gold_bright;box-shadow:inset 0 1px rgba(255,235,190,.08);}

/* ---- form rows ------------------------------------------------------------------------------------- */
.mt-form-group {padding:0;}
.mt-form-row {padding:9px 14px;min-height:34px;}
.mt-form-row.divided {border-top:1px solid rgba(255,235,190,.07);}
.mt-form-title {color:@mt_ivory;}
.mt-form-hint {font-size:12px;color:@mt_dim;}
.mt-value {font-feature-settings:"tnum";color:@mt_gold_bright;}

/* ---- charts / viewer ------------------------------------------------------------------------------- */
.mt-chart {background:none;}
.mt-viewer {background:@mt_bg_deep;border:1px solid @mt_border;border-radius:5px;}

/* ---- refresh: flat obsidian surfaces, thin gold outlines, lighter headings ------------------------- */
.mt-h1 {font-size:22px;font-weight:600;letter-spacing:.3px;}
.mt-h2 {font-size:17px;font-weight:600;letter-spacing:.2px;}
.mt-h3 {font-size:14px;font-weight:600;}
.mt-section-title {font-size:15px;font-weight:600;}
.mt-state-title {font-size:17px;font-weight:600;}
.mt-dialog-title {font-size:18px;font-weight:600;}
button {background-image:none;background-color:#17171a;border-color:#35332f;border-radius:3px;box-shadow:none;}
button:hover {background-image:none;background-color:#232327;border-color:@mt_bronze;}
button:active, button:checked {background-image:none;background-color:#2b261a;border-color:@mt_gold;box-shadow:none;}
button.primary, button.suggested-action {background-color:#b48d4e;background-image:linear-gradient(to bottom,#c9a366,#a07c42);
  border-color:#dcbb80;box-shadow:none;}
button.primary:hover, button.suggested-action:hover {background-image:linear-gradient(to bottom,#dcb774,#b08a4c);}
button.danger, button.destructive-action {background-color:#5f211d;}
button.flat, button.mt-linkish {background-color:transparent;}
button.flat:hover {background-color:rgba(255,235,190,.08);}
button.flat:active, button.flat:checked {background-color:rgba(255,235,190,.14);}
entry, spinbutton, .mt-textframe {border-radius:3px;box-shadow:none;}
entry:focus-within, spinbutton:focus-within {box-shadow:0 0 0 1px alpha(@mt_gold,.35);}
popover > contents {border-radius:4px;}
.mt-card {border-radius:4px;}
.mt-card.raised {background-image:none;background-color:@mt_surface_2;box-shadow:none;}
.mt-well {border-radius:3px;}
.mt-side {border-radius:4px;}
.mt-tile {background-image:none;background-color:@mt_surface;border-color:@mt_border;border-radius:4px;padding:10px 12px;}
.mt-tile-value {font-size:21px;font-weight:600;}
.mt-banner {border-radius:3px;padding:5px 11px;}
.mt-segmented {border-radius:3px;}
.mt-segmented > button {border-radius:2px;}
.mt-segmented > button:checked {background-image:none;background-color:#2b261a;border-color:@mt_bronze;}
columnview {border-radius:3px;background:@mt_bg_deep;}
columnview > header {background:#131314;border-bottom-color:@mt_border;}
columnview > listview > row:selected {background:#262118;box-shadow:inset 2px 0 0 @mt_gold;}

/* ---- chips (wrapping one-of-many rows) ------------------------------------------------------------- */
button.mt-chip {padding:3px 10px;min-height:20px;font-size:12px;border-radius:2px;color:@mt_text;
  background-color:#141416;border-color:#35332f;}
button.mt-chip:hover {border-color:@mt_bronze;color:@mt_ivory;}
button.mt-chip:checked {background-color:#2e2718;border-color:@mt_gold;color:@mt_gold_bright;}

/* ---- overlay chrome: title bar, footer -------------------------------------------------------------- */
.mt-shellbar {padding:7px 12px 6px 14px;min-height:30px;border-bottom:1px solid alpha(@mt_gold,.14);}
.mt-shell-title {font-family:serif;font-weight:600;font-size:14px;color:#f3dfb6;letter-spacing:.4px;}
.mt-overlay-title {font-size:16px;font-weight:700;letter-spacing:1.8px;color:@mt_gold;}
.mt-footer {font-size:11px;color:@mt_dim;padding:2px 2px 0;}
.mt-footer .mt-footer-hint {color:@mt_gold;}
windowcontrols > button {background:none;border:1px solid #35332f;border-radius:2px;min-width:24px;min-height:22px;
  padding:1px 4px;margin-left:5px;color:@mt_text;}
windowcontrols > button:hover {border-color:@mt_gold;color:@mt_gold_bright;background-color:#232327;}
windowcontrols > button > image {-gtk-icon-size:13px;}
.mt-item-icon {min-width:0;min-height:0;}
"""


def load_css(css: bytes | str) -> Gtk.CssProvider:
    """New ``Gtk.CssProvider`` holding ``css``.  Uses ``load_from_string`` (GTK >= 4.12) and falls back to
    the deprecated ``load_from_data`` on older GTK, so callers never see the deprecation warning."""
    provider = Gtk.CssProvider()
    text = css.decode("utf-8") if isinstance(css, (bytes, bytearray)) else str(css)
    if hasattr(provider, "load_from_string"):
        provider.load_from_string(text)
    else:  # pragma: no cover - GTK < 4.12
        provider.load_from_data(text.encode("utf-8"))
    return provider


def install_style(display: Optional[Gdk.Display] = None, extra: bytes = b"", *,
                  prefer_dark: bool = True) -> Optional[Gtk.CssProvider]:
    """Load ``STYLE`` for a display.  The main app already does this; call it yourself only from standalone
    windows (dev galleries, helper processes).  ``extra`` CSS is loaded before the kit's.  With
    ``prefer_dark`` GTK is also asked for the dark variant of the base theme, so stock widgets the kit does
    not restyle start from dark defaults.  Returns the provider (``None`` without a display)."""
    display = display or Gdk.Display.get_default()
    if display is None:
        return None
    if prefer_dark:
        settings = Gtk.Settings.get_for_display(display)
        if settings is not None:
            settings.set_property("gtk-application-prefer-dark-theme", True)
    provider = load_css(extra + STYLE)
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    return provider


# ---------------------------------------------------------------------------------------------------------
# Async + debounce
# ---------------------------------------------------------------------------------------------------------

class Task:
    """Handle returned by :func:`run_async`."""

    def __init__(self, ticket: Optional[Ticket]) -> None:
        self._ticket = ticket
        self._cancelled = False
        self.finished = False      # the worker function returned or raised
        self.delivered = False     # a callback ran on the GTK thread

    def cancel(self) -> None:
        """Drop the result of this one task (the worker thread itself runs to completion)."""
        self._cancelled = True

    @property
    def cancelled(self) -> bool:
        """True when the result will be / was discarded (task cancelled or its token moved on)."""
        return self._cancelled or (self._ticket is not None and not self._ticket.valid)


def run_async(fn: Callable[[], Any], on_done: Optional[Callable[[Any], None]] = None,
              on_error: Optional[Callable[[BaseException], None]] = None,
              token: Optional[Token] = None) -> Task:
    """Run ``fn()`` in a daemon worker thread and deliver the outcome on the GTK main loop.

    ``on_done(result)`` or ``on_error(exception)`` is called from the main loop, never from the worker,
    so callbacks may touch widgets freely.  If ``token`` is given, the token's generation is captured now;
    when it has changed by the time the worker finishes (``token.cancel()`` / ``token.renew()``), the
    result - success or failure - is discarded.  Without ``on_error`` an exception is printed to stderr.
    Exceptions raised inside the callbacks are printed and never kill the main loop.
    """
    task = Task(token.ticket() if token is not None else None)

    def deliver(callback: Optional[Callable[[Any], None]], payload: Any) -> bool:
        if not task.cancelled and callback is not None:
            task.delivered = True
            try:
                callback(payload)
            except Exception:
                traceback.print_exc()
        return GLib.SOURCE_REMOVE

    def work() -> None:
        try:
            result = fn()
        except BaseException as error:  # noqa: BLE001 - reported to the caller on the main thread
            if on_error is None:
                if not task.cancelled:
                    traceback.print_exception(type(error), error, error.__traceback__, file=sys.stderr)
                task.finished = True
                return
            task.finished = True
            GLib.idle_add(deliver, on_error, error)
            return
        task.finished = True
        GLib.idle_add(deliver, on_done, result)

    threading.Thread(target=work, name="mt-async", daemon=True).start()
    return task


class Debouncer:
    """Trailing-edge debounce on the GLib main loop.

        self.search = ui.Debouncer(250, self.run_search)
        entry.connect("search-changed", lambda e: self.search(e.get_text()))

    Each call restarts the timer; ``fn`` runs once with the latest arguments after ``delay_ms`` of quiet.
    """

    def __init__(self, delay_ms: int, fn: Callable[..., Any]) -> None:
        self.delay_ms = max(0, int(delay_ms))
        self.fn = fn
        self._source = 0
        self._args: tuple = ()
        self._kwargs: dict = {}

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        self._args, self._kwargs = args, kwargs
        if self._source:
            GLib.source_remove(self._source)
        self._source = GLib.timeout_add(self.delay_ms, self._fire)

    call = __call__

    @property
    def pending(self) -> bool:
        return bool(self._source)

    def cancel(self) -> None:
        """Forget the pending call."""
        if self._source:
            GLib.source_remove(self._source)
            self._source = 0

    def flush(self) -> None:
        """Run the pending call now (no-op when nothing is pending)."""
        if self._source:
            GLib.source_remove(self._source)
            self._fire()

    def _fire(self) -> bool:
        self._source = 0
        args, kwargs = self._args, self._kwargs
        self._args, self._kwargs = (), {}
        self.fn(*args, **kwargs)
        return GLib.SOURCE_REMOVE


def debounce(delay_ms: int) -> Callable[[Callable[..., Any]], Debouncer]:
    """Decorator form of :class:`Debouncer`: ``@ui.debounce(200)`` above a plain function."""
    return lambda fn: Debouncer(delay_ms, fn)


# ---------------------------------------------------------------------------------------------------------
# Small building blocks
# ---------------------------------------------------------------------------------------------------------

def add_classes(widget: Gtk.Widget, css: Any) -> Gtk.Widget:
    """Add CSS classes given as ``"a b"`` or an iterable; returns the widget for chaining."""
    if css:
        for name in (css.split() if isinstance(css, str) else css):
            if name:
                widget.add_css_class(name)
    return widget


def set_margins(widget: Gtk.Widget, top: int = 0, end: Optional[int] = None, bottom: Optional[int] = None,
                start: Optional[int] = None) -> Gtk.Widget:
    """CSS-like shorthand: ``set_margins(w, 12)`` all sides, ``set_margins(w, 8, 12)`` vertical/horizontal."""
    end = top if end is None else end
    bottom = top if bottom is None else bottom
    start = end if start is None else start
    widget.set_margin_top(top)
    widget.set_margin_end(end)
    widget.set_margin_bottom(bottom)
    widget.set_margin_start(start)
    return widget


def vbox(spacing: int = 8, margin: int = 0, css: Any = None, **props: Any) -> Gtk.Box:
    """Vertical ``Gtk.Box``."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing, **props)
    if margin:
        set_margins(box, margin)
    return add_classes(box, css)


def hbox(spacing: int = 8, margin: int = 0, css: Any = None, **props: Any) -> Gtk.Box:
    """Horizontal ``Gtk.Box``."""
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing, **props)
    if margin:
        set_margins(box, margin)
    return add_classes(box, css)


def spacer() -> Gtk.Box:
    """Expanding filler for toolbars and rows."""
    return Gtk.Box(hexpand=True)


def clear(container: Gtk.Widget) -> None:
    """Remove every child of a Box / ListBox / FlowBox-like container."""
    child = container.get_first_child()
    while child is not None:
        following = child.get_next_sibling()
        container.remove(child)
        child = following


def label(text: Any = "", css: Any = None, *, wrap: bool = False, selectable: bool = False,
          xalign: float = 0.0, markup: bool = False, ellipsize: bool = False,
          max_chars: Optional[int] = None, tooltip: Optional[str] = None, **props: Any) -> Gtk.Label:
    """Left-aligned ``Gtk.Label`` with the options tools need most."""
    widget = Gtk.Label(xalign=xalign, **props)
    if markup:
        widget.set_markup(str(text))
    else:
        widget.set_text("" if text is None else str(text))
    if wrap:
        widget.set_wrap(True)
        widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if ellipsize:
        widget.set_ellipsize(Pango.EllipsizeMode.END)
    if max_chars:
        widget.set_max_width_chars(max_chars)
    if selectable:
        widget.set_selectable(True)
    if tooltip:
        widget.set_tooltip_text(tooltip)
    return add_classes(widget, css)


def heading(text: str, level: int = 1) -> Gtk.Label:
    """Serif heading: level 1 (page), 2 (section) or 3 (sub-section)."""
    return label(text, f"mt-h{clamp(level, 1, 3):.0f}", wrap=True)


def kicker(text: str) -> Gtk.Label:
    """Small upper-case tracking label (``FILTERS & RULES``)."""
    return label(text, "mt-kicker")


def caption(text: str, **kwargs: Any) -> Gtk.Label:
    """Small secondary text."""
    return label(text, "mt-caption", wrap=kwargs.pop("wrap", True), **kwargs)


def separator(vertical: bool = False) -> Gtk.Separator:
    return Gtk.Separator(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL)


def icon(name: str, size: Optional[int] = None, css: Any = None) -> Gtk.Image:
    """Symbolic icon by name (``"view-refresh-symbolic"``)."""
    image = Gtk.Image.new_from_icon_name(name)
    if size:
        image.set_pixel_size(size)
    return add_classes(image, css)


def scrolled(child: Optional[Gtk.Widget] = None, *, horizontal: bool = False, vertical: bool = True,
             min_height: Optional[int] = None, max_height: Optional[int] = None,
             css: Any = None, **props: Any) -> Gtk.ScrolledWindow:
    """``Gtk.ScrolledWindow`` that expands, with the scroll directions you ask for."""
    props.setdefault("hexpand", True)
    props.setdefault("vexpand", max_height is None)
    window = Gtk.ScrolledWindow(**props)
    window.set_policy(Gtk.PolicyType.AUTOMATIC if horizontal else Gtk.PolicyType.NEVER,
                      Gtk.PolicyType.AUTOMATIC if vertical else Gtk.PolicyType.NEVER)
    if min_height:
        window.set_min_content_height(min_height)
    if max_height:
        window.set_max_content_height(max_height)
        window.set_propagate_natural_height(True)
    if child is not None:
        window.set_child(child)
    return add_classes(window, css)


_BUTTON_KINDS = {"default": "", "primary": "primary", "danger": "danger", "flat": "flat", "link": "mt-linkish"}


def button(text: Optional[str] = None, on_click: Optional[Callable[[], Any]] = None, *, kind: str = "default",
           icon_name: Optional[str] = None, tooltip: Optional[str] = None, small: bool = False,
           css: Any = None) -> Gtk.Button:
    """Themed button.  ``kind``: ``default`` | ``primary`` (gold call-to-action) | ``danger`` | ``flat`` |
    ``link``.  ``on_click`` is called without arguments."""
    widget = Gtk.Button()
    if icon_name and text:
        content = hbox(6)
        content.set_halign(Gtk.Align.CENTER)
        content.append(icon(icon_name))
        content.append(Gtk.Label(label=text))
        widget.set_child(content)
    elif icon_name:
        widget.set_child(icon(icon_name))
        widget.add_css_class("mt-icon")
    else:
        widget.set_label(text or "")
    add_classes(widget, _BUTTON_KINDS.get(kind, kind))
    if small:
        widget.add_css_class("small")
    if tooltip:
        widget.set_tooltip_text(tooltip)
    if on_click is not None:
        widget.connect("clicked", lambda *_: on_click())
    return add_classes(widget, css)


def icon_button(icon_name: str, on_click: Optional[Callable[[], Any]] = None, tooltip: Optional[str] = None,
                *, kind: str = "flat", small: bool = False) -> Gtk.Button:
    """Square icon-only button (always give it a tooltip: it doubles as the accessible name)."""
    widget = button(None, on_click, kind=kind, icon_name=icon_name, tooltip=tooltip, small=small)
    if tooltip:
        widget.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])
    return widget


def copy_text(widget: Gtk.Widget, text: str) -> bool:
    """Put ``text`` on the clipboard of the widget's display and run every hook in ``CLIPBOARD_HOOKS``
    (the platform layer registers the game-session clipboard bridge there).  Returns False when the
    widget has no display yet."""
    text = "" if text is None else str(text)
    ok = False
    try:
        widget.get_clipboard().set(text)
        ok = True
    except Exception:
        traceback.print_exc()
    for hook in list(CLIPBOARD_HOOKS):
        try:
            hook(text)
        except Exception:
            traceback.print_exc()
    return ok


#: Callables ``hook(text)`` run after every :func:`copy_text` (e.g. mirror to the game's X display).
CLIPBOARD_HOOKS: list[Callable[[str], None]] = []


class CopyButton(Gtk.Button):
    """Button that copies text and confirms it in place ("Copied") for a moment.

    ``source`` is the text itself or a zero-argument callable evaluated at click time.
    ``on_copied(text)`` runs after a successful copy.
    """

    def __init__(self, source: Any, text: str = "Copy", *, copied_text: str = "Copied",
                 icon_only: bool = False, tooltip: Optional[str] = None, kind: str = "default",
                 small: bool = False, on_copied: Optional[Callable[[str], None]] = None) -> None:
        super().__init__()
        self.source = source
        self._text, self._copied_text, self._icon_only = text, copied_text, icon_only
        self._on_copied = on_copied
        self._reset_source = 0
        self._icon = icon("edit-copy-symbolic")
        self._label = Gtk.Label(label=text)
        content = hbox(6)
        content.set_halign(Gtk.Align.CENTER)
        content.append(self._icon)
        if icon_only:
            self.add_css_class("mt-icon")
        else:
            content.append(self._label)
        self.set_child(content)
        add_classes(self, _BUTTON_KINDS.get(kind, kind))
        if small:
            self.add_css_class("small")
        self.set_tooltip_text(tooltip or (text if icon_only else None))
        self.connect("clicked", self._clicked)

    def _clicked(self, *_: Any) -> None:
        value = self.source() if callable(self.source) else self.source
        if value is None or value == "":
            return
        if not copy_text(self, str(value)):
            return
        self.show_copied()
        if self._on_copied:
            self._on_copied(str(value))

    def show_copied(self) -> None:
        """Flash the confirmation state (called automatically after a copy)."""
        self._icon.set_from_icon_name("object-select-symbolic")
        self._label.set_text(self._copied_text)
        self.add_css_class("mt-success")
        if self._reset_source:
            GLib.source_remove(self._reset_source)
        self._reset_source = GLib.timeout_add(1400, self._reset)

    def _reset(self) -> bool:
        self._reset_source = 0
        self._icon.set_from_icon_name("edit-copy-symbolic")
        self._label.set_text(self._text)
        self.remove_css_class("mt-success")
        return GLib.SOURCE_REMOVE


def keycap(key: str) -> Gtk.Label:
    """A single keyboard key, drawn as a key cap."""
    widget = Gtk.Label(label=key)
    widget.add_css_class("mt-keycap")
    widget.set_valign(Gtk.Align.CENTER)
    return widget


def shortcut(keys: str) -> Gtk.Box:
    """Key caps for a combination: ``shortcut("Ctrl+Shift+D")`` or a GTK accelerator ``"<Control>grave"``."""
    box = hbox(3)
    box.set_valign(Gtk.Align.CENTER)
    for index, name in enumerate(split_shortcut(keys)):
        if index:
            box.append(label("+", "mt-keyplus"))
        box.append(keycap(name))
    return box


def rich_text(markdown: str, *, selectable: bool = True, css: Any = None,
              on_link: Optional[Callable[[str], Any]] = None) -> Gtk.Label:
    """Wrapping label rendered from the Markdown subset of :func:`markdown_to_pango`.  Use
    ``set_rich_text(label, text)`` to update it later.

    Links: ``on_link(uri)`` runs first for every clicked link; when it returns a truthy value the click is
    handled.  Otherwise ``http(s):`` / ``mailto:`` links open in the desktop browser, and in-app
    ``poe2mt:`` links (which a browser cannot open) do nothing."""
    widget = Gtk.Label(xalign=0, yalign=0, wrap=True, selectable=selectable)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    widget.add_css_class("mt-rich")
    set_rich_text(widget, markdown)

    def activate(_label: Gtk.Label, uri: str) -> bool:
        if on_link is not None:
            try:
                if on_link(uri):
                    return True
            except Exception:
                traceback.print_exc()
                return True
        return uri.lower().startswith("poe2mt:")      # True stops GTK handing it to the browser
    widget.connect("activate-link", activate)
    return add_classes(widget, css)


_A_OPEN = re.compile("<a( [^>]*)?>")


def set_rich_text(widget: Gtk.Label, markdown: str) -> None:
    """Re-render a :func:`rich_text` label.  Markup that would not parse falls back to plain text."""
    markup = markdown_to_pango(markdown)
    try:
        # Pango has no <a>; check it as a <span> so a mis-nested link is caught too.
        Pango.parse_markup(_A_OPEN.sub("<span>", markup).replace("</a>", "</span>"), -1, chr(0))
        widget.set_markup(markup)
    except GLib.Error:                       # never show a blank label because of odd input
        widget.set_text(markdown or "")


# ---------------------------------------------------------------------------------------------------------
# Page scaffolds
# ---------------------------------------------------------------------------------------------------------

class Toolbar(Gtk.Box):
    """Horizontal control row: ``add()`` packs from the left, ``add_end()`` from the right."""

    def __init__(self, *start: Gtk.Widget, end: Sequence[Gtk.Widget] = ()) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.add_css_class("mt-toolbar")
        self._start = hbox(8)
        self._end = hbox(8)
        self._start.set_valign(Gtk.Align.CENTER)
        self._end.set_valign(Gtk.Align.CENTER)
        self.append(self._start)
        self.append(spacer())
        self.append(self._end)
        for widget in start:
            self.add(widget)
        for widget in end:
            self.add_end(widget)

    def add(self, widget: Gtk.Widget) -> Gtk.Widget:
        widget.set_valign(Gtk.Align.CENTER)
        self._start.append(widget)
        return widget

    def add_end(self, widget: Gtk.Widget) -> Gtk.Widget:
        widget.set_valign(Gtk.Align.CENTER)
        self._end.append(widget)
        return widget


def toolbar(*start: Gtk.Widget, end: Sequence[Gtk.Widget] = ()) -> Toolbar:
    return Toolbar(*start, end=end)


class Page(Gtk.Box):
    """Standard tool page: optional title block, optional toolbar row, then the body.

        page = ui.Page(subtitle="Prices from the bundled snapshot", toolbar=[league_menu, refresh])
        page.add(banner); page.add(table)          # body children
        return page

    The app shell already prints the destination title above a tool, so ``title`` is normally omitted.
    ``scroll=True`` wraps the body in a vertical scroller.  Attributes: ``header``, ``toolbar``, ``body``.
    """

    def __init__(self, title: Optional[str] = None, subtitle: Optional[str] = None, *,
                 toolbar: Any = None, scroll: bool = False, spacing: int = 12) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
        self.add_css_class("mt-page")
        self.header = vbox(2)
        self.title_label = heading(title or "", 1)
        self.subtitle_label = label(subtitle or "", "mt-subtitle", wrap=True)
        self.header.append(self.title_label)
        self.header.append(self.subtitle_label)
        self.title_label.set_visible(bool(title))
        self.subtitle_label.set_visible(bool(subtitle))
        self.header.set_visible(bool(title or subtitle))
        self.append(self.header)
        if isinstance(toolbar, Toolbar):
            self.toolbar = toolbar
        else:
            self.toolbar = Toolbar(*(toolbar or ()))
            self.toolbar.set_visible(bool(toolbar))
        self.append(self.toolbar)
        self.body = vbox(spacing)
        self.body.set_vexpand(True)
        if scroll:
            self.scroller = scrolled(self.body)
            self.append(self.scroller)
        else:
            self.scroller = None
            self.append(self.body)

    def add(self, widget: Gtk.Widget) -> Gtk.Widget:
        """Append a widget to the body and return it."""
        self.body.append(widget)
        return widget

    def set_subtitle(self, text: str) -> None:
        self.subtitle_label.set_text(text or "")
        self.subtitle_label.set_visible(bool(text))
        self.header.set_visible(bool(text) or self.title_label.get_visible())


class TwoPane(Gtk.Paned):
    """Resizable side list + main content.  ``side`` is wrapped in a framed scroller unless
    ``side_scroll=False``.  Attributes: ``side``, ``main``."""

    def __init__(self, side: Gtk.Widget, main: Gtk.Widget, *, side_width: int = 280,
                 side_scroll: bool = True, side_end: bool = False) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL)
        self.side, self.main = side, main
        holder: Gtk.Widget
        if side_scroll:
            holder = scrolled(side, hexpand=False)
            holder.add_css_class("mt-side")
        else:
            holder = side
        holder.set_size_request(min(side_width, 180), -1)
        main.set_hexpand(True)
        if side_end:
            self.set_start_child(main)
            self.set_end_child(holder)
            self.set_resize_start_child(True)
            self.set_resize_end_child(False)
            self.set_shrink_start_child(False)
            self.set_shrink_end_child(False)
            holder.set_size_request(side_width, -1)
            main.set_margin_end(10)
        else:
            self.set_start_child(holder)
            self.set_end_child(main)
            self.set_resize_start_child(False)
            self.set_resize_end_child(True)
            self.set_shrink_start_child(False)
            self.set_shrink_end_child(False)
            self.set_position(side_width)
            main.set_margin_start(10)
        self.set_wide_handle(False)
        self.set_hexpand(True)
        self.set_vexpand(True)


def two_pane(side: Gtk.Widget, main: Gtk.Widget, **kwargs: Any) -> TwoPane:
    return TwoPane(side, main, **kwargs)


class NavList(Gtk.ListBox):
    """Sidebar navigation (categories, presets, guide chapters) for the side of a :class:`TwoPane`.

    ``items`` entries: ``"key"``, ``(key, label)`` or ``(key, label, trailing)`` where ``trailing`` is a
    short right-aligned note (a count, "T2", a date).  A string starting with ``"# "`` adds a section
    kicker instead of an item.  ``on_select(key)`` fires on the GTK thread when the user picks a row (and on
    ``select(key, notify=True)``).  Keys may be any hashable value; labels default to ``str(key)``.

        nav = ui.NavList(["# Currency", ("currency", "Currency", "312"), "# Uniques", "Unique Weapons"],
                         on_select=self.show_category, selected="currency")
    """

    def __init__(self, items: Iterable[Any] = (), on_select: Optional[Callable[[Any], None]] = None, *,
                 selected: Any = None, css: Any = None) -> None:
        super().__init__()
        self.add_css_class("mt-list")
        self.add_css_class("mt-nav")
        add_classes(self, css)
        self.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.on_select = on_select
        self._rows: dict[Any, Gtk.ListBoxRow] = {}
        self._keys: dict[Gtk.ListBoxRow, Any] = {}
        self._trailing: dict[Any, Gtk.Label] = {}
        self._quiet = False
        for entry in items:
            if isinstance(entry, str) and entry.startswith("# "):
                self.add_section(entry[2:])
            elif isinstance(entry, (tuple, list)):
                self.add_item(*entry)
            else:
                self.add_item(entry)
        self.connect("row-selected", self._on_row_selected)
        if selected is not None:
            self.select(selected)

    @property
    def keys(self) -> list:
        """Item keys in display order (sections excluded)."""
        return list(self._rows)

    @property
    def selected(self) -> Any:
        """Key of the selected item, or ``None``."""
        row = self.get_selected_row()
        return self._keys.get(row) if row is not None else None

    def add_section(self, title: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(selectable=False, activatable=False, focusable=False)
        row.add_css_class("mt-nav-section")
        row.set_child(kicker(title))
        self.append(row)
        return row

    def add_item(self, key: Any, text: Optional[str] = None, trailing: Any = None, *,
                 icon_name: Optional[str] = None, tooltip: Optional[str] = None) -> Gtk.ListBoxRow:
        """Append an item; re-adding an existing key raises ``ValueError``."""
        if key in self._rows:
            raise ValueError(f"duplicate NavList key: {key!r}")
        box = hbox(8)
        if icon_name:
            box.append(icon(icon_name, 16))
        name = label(str(key) if text is None else text, ellipsize=True, hexpand=True)
        box.append(name)
        note = label("" if trailing is None else str(trailing), "mt-nav-trailing", xalign=1.0)
        note.set_visible(trailing is not None and str(trailing) != "")
        box.append(note)
        row = Gtk.ListBoxRow()
        row.set_child(box)
        if tooltip:
            row.set_tooltip_text(tooltip)
        self.append(row)
        self._rows[key], self._keys[row], self._trailing[key] = row, key, note
        return row

    def set_trailing(self, key: Any, value: Any) -> None:
        """Update (or hide, with ``None``/``""``) the right-aligned note of ``key``."""
        note = self._trailing.get(key)
        if note is None:
            return
        text = "" if value is None else str(value)
        note.set_text(text)
        note.set_visible(bool(text))

    def select(self, key: Any, *, notify: bool = False) -> bool:
        """Select ``key`` (``None`` clears).  ``on_select`` runs only with ``notify=True``.  Returns False for
        an unknown key (selection unchanged)."""
        if key is None:
            self._quiet = not notify
            try:
                self.unselect_all()
            finally:
                self._quiet = False
            return True
        row = self._rows.get(key)
        if row is None:
            return False
        if self.get_selected_row() is row:
            if notify and self.on_select is not None:
                self.on_select(key)
            return True
        self._quiet = not notify
        try:
            self.select_row(row)
        finally:
            self._quiet = False
        return True

    def clear_items(self) -> None:
        """Remove every row and section."""
        self._quiet = True
        try:
            clear(self)
        finally:
            self._quiet = False
        self._rows.clear()
        self._keys.clear()
        self._trailing.clear()

    def _on_row_selected(self, _box: Gtk.ListBox, row: Optional[Gtk.ListBoxRow]) -> None:
        if self._quiet or row is None or self.on_select is None:
            return
        if row in self._keys:
            self.on_select(self._keys[row])


class Card(Gtk.Box):
    """Bordered panel.  ``title`` adds a serif header (with optional ``subtitle`` and trailing ``action``
    widget).  ``kind``: ``""`` | ``"raised"`` | ``"accent"`` | ``"flush"`` (no padding, for tables).
    Use ``add()`` for content; ``body`` is the content box."""

    def __init__(self, *children: Gtk.Widget, title: Optional[str] = None, subtitle: Optional[str] = None,
                 action: Optional[Gtk.Widget] = None, kind: str = "", spacing: int = 8, css: Any = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add_css_class("mt-card")
        add_classes(self, kind)
        add_classes(self, css)
        self.header: Optional[Gtk.Widget] = None
        if title or action is not None:
            self.header = section_header(title or "", subtitle, action, rule=False)
            self.append(self.header)
        self.body = vbox(spacing)
        self.append(self.body)
        for child in children:
            self.body.append(child)

    def add(self, widget: Gtk.Widget) -> Gtk.Widget:
        self.body.append(widget)
        return widget


def card(*children: Gtk.Widget, **kwargs: Any) -> Card:
    return Card(*children, **kwargs)


def well(child: Optional[Gtk.Widget] = None, css: Any = None) -> Gtk.Box:
    """Recessed dark panel (for previews, generated text, chart plots)."""
    box = vbox(6, css="mt-well")
    if child is not None:
        box.append(child)
    return add_classes(box, css)


def section_header(title: str, subtitle: Optional[str] = None, action: Optional[Gtk.Widget] = None, *,
                   rule: bool = True) -> Gtk.Box:
    """Serif section title, optional subtitle underneath, optional trailing widget, fading gold rule."""
    outer = vbox(5)
    row = hbox(10)
    text = vbox(1)
    text.set_hexpand(True)
    text.set_valign(Gtk.Align.CENTER)
    text.append(label(title, "mt-section-title", ellipsize=True))
    if subtitle:
        text.append(label(subtitle, "mt-caption", wrap=True))
    row.append(text)
    if action is not None:
        action.set_valign(Gtk.Align.CENTER)
        row.append(action)
    outer.append(row)
    if rule:
        line = Gtk.Box()
        line.add_css_class("mt-section-rule")
        outer.append(line)
    return outer


# ---------------------------------------------------------------------------------------------------------
# Stats, badges, pills
# ---------------------------------------------------------------------------------------------------------

def stat_row(name: str, value: Any, css: Any = None, *, tooltip: Optional[str] = None) -> Gtk.Box:
    """``name ........ value`` line.  ``value`` may be text or a widget.  The value label is ``row.value``."""
    row = hbox(12, css="mt-stat-row")
    left = label(name, "mt-stat-label", ellipsize=True)
    left.set_hexpand(True)
    row.append(left)
    if isinstance(value, Gtk.Widget):
        right = value
    else:
        right = label("" if value is None else str(value), "mt-stat-value", xalign=1.0, selectable=False)
        add_classes(right, css)
    right.set_halign(Gtk.Align.END)
    row.append(right)
    row.value = right  # type: ignore[attr-defined]
    if tooltip:
        row.set_tooltip_text(tooltip)
    return row


class KeyValueGrid(Gtk.Grid):
    """Aligned key/value pairs in one or more column pairs.

        grid = ui.KeyValueGrid([("League", "Standard"), ("Updated", "3 h ago")], columns=2)
        grid.set("Updated", "just now")
    """

    def __init__(self, pairs: Iterable[tuple] = (), *, columns: int = 1, row_spacing: int = 6,
                 column_spacing: int = 14) -> None:
        super().__init__(row_spacing=row_spacing, column_spacing=column_spacing)
        self.columns = max(1, columns)
        self._values: dict[str, Gtk.Widget] = {}
        self._count = 0
        for pair in pairs:
            self.add(*pair)

    def add(self, key: str, value: Any, css: Any = None) -> Gtk.Widget:
        row, slot = divmod(self._count, self.columns)
        self._count += 1
        name = label(key, "mt-stat-label")
        name.set_valign(Gtk.Align.START)
        if slot:
            name.set_margin_start(18)
        if isinstance(value, Gtk.Widget):
            shown = value
        else:
            shown = label("" if value is None else str(value), "mt-stat-value", wrap=True, selectable=True)
            add_classes(shown, css)
        shown.set_hexpand(True)
        self.attach(name, slot * 2, row, 1, 1)
        self.attach(shown, slot * 2 + 1, row, 1, 1)
        self._values[key] = shown
        return shown

    def set(self, key: str, value: Any) -> None:
        widget = self._values.get(key)
        if isinstance(widget, Gtk.Label):
            widget.set_text("" if value is None else str(value))
        elif widget is None:
            self.add(key, value)

    def get_widget(self, key: str) -> Optional[Gtk.Widget]:
        return self._values.get(key)


class StatTile(Gtk.Box):
    """Headline number: kicker label, big serif value, optional change/note line."""

    def __init__(self, name: str, value: Any = DASH, *, change: Any = None, note: Optional[str] = None,
                 widget: Optional[Gtk.Widget] = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.add_css_class("mt-tile")
        self.append(kicker(name))
        self.value_label = label("", "mt-tile-value", ellipsize=True)
        self.append(self.value_label)
        self.note_label = label("", "mt-tile-note mt-muted", ellipsize=True)
        self.append(self.note_label)
        if widget is not None:
            self.append(widget)
        self.update(value, change=change, note=note)

    def update(self, value: Any, *, change: Any = None, note: Optional[str] = None) -> None:
        self.value_label.set_text(value if isinstance(value, str) else format_number(value))
        for name in ("mt-up", "mt-down", "mt-flat", "mt-muted"):
            self.note_label.remove_css_class(name)
        if change is not None:
            info = change if isinstance(change, Change) else format_change(change)
            self.note_label.set_text(f"{info.text}  {note}" if note else info.text)
            self.note_label.add_css_class(info.css_class)
        else:
            self.note_label.set_text(note or "")
            self.note_label.add_css_class("mt-muted")
        self.note_label.set_visible(bool(self.note_label.get_text()))


def badge(text: str, kind: str = "neutral", *, tooltip: Optional[str] = None) -> Gtk.Label:
    """Small pill.  ``kind``: neutral | accent | success | warning | error | info | plain."""
    widget = Gtk.Label(label=text)
    widget.add_css_class("mt-badge")
    add_classes(widget, kind)
    widget.set_halign(Gtk.Align.START)
    widget.set_valign(Gtk.Align.CENTER)
    if tooltip:
        widget.set_tooltip_text(tooltip)
    return widget


def status_pill(text: str, status: str = "neutral") -> Gtk.Box:
    """Coloured dot + text.  ``status``: success | warning | error | info | neutral.
    ``pill.set_status(text, status)`` updates it."""
    box = hbox(6, css="mt-status")
    box.set_valign(Gtk.Align.CENTER)
    dot = label("●", "mt-dot")
    text_label = Gtk.Label(label=text)
    box.append(dot)
    box.append(text_label)
    state = {"status": None}

    def set_status(new_text: Optional[str] = None, new_status: Optional[str] = None) -> None:
        if new_text is not None:
            text_label.set_text(new_text)
        if new_status is not None:
            if state["status"]:
                box.remove_css_class(state["status"])
            box.add_css_class(new_status)
            state["status"] = new_status

    set_status(None, status)
    box.set_status = set_status  # type: ignore[attr-defined]
    return box


def rarity_label(name: str, rarity: Any = "normal", css: Any = None, **kwargs: Any) -> Gtk.Label:
    """Item name in its in-game rarity colour (Normal / Magic / Rare / Unique / Currency / Gem / Quest)."""
    widget = label(name, rarity_class(rarity), **kwargs)
    return add_classes(widget, css)


# ---------------------------------------------------------------------------------------------------------
# Currency amount
# ---------------------------------------------------------------------------------------------------------

_COIN_COLORS = {
    "exalted": "#c9a15f", "ex": "#c9a15f", "divine": "#e7c56b", "div": "#e7c56b", "chaos": "#b8894a",
    "c": "#b8894a", "mirror": "#8fc7e8", "gold": "#e0b84f", "regal": "#b99ad6", "vaal": "#c8544a",
    "alch": "#d9a441", "alchemy": "#d9a441", "annul": "#d8d8d8", "aug": "#7fa8e0", "transmute": "#7fa8e0",
}


def draw_coin(cr: cairo.Context, size: float, letter: str, color: str) -> None:
    """Placeholder currency token (a struck coin with an initial) used when no icon image is supplied."""
    r, g, b = hex_to_rgb(color)
    radius = size / 2 - 0.5
    cr.arc(size / 2, size / 2, radius, 0, math.tau)
    gradient = cairo.RadialGradient(size * 0.38, size * 0.32, 0, size / 2, size / 2, radius)
    gradient.add_color_stop_rgb(0, min(1, r * 1.25 + .1), min(1, g * 1.25 + .1), min(1, b * 1.25 + .1))
    gradient.add_color_stop_rgb(1, r * 0.55, g * 0.55, b * 0.55)
    cr.set_source(gradient)
    cr.fill_preserve()
    cr.set_source_rgba(0, 0, 0, 0.55)
    cr.set_line_width(1)
    cr.stroke()
    cr.arc(size / 2, size / 2, radius - 2, 0, math.tau)
    cr.set_source_rgba(1, 1, 1, 0.22)
    cr.set_line_width(0.8)
    cr.stroke()
    if letter and size >= 14:
        cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(size * 0.56)
        extents = cr.text_extents(letter)
        cr.move_to(size / 2 - extents.x_bearing - extents.width / 2,
                   size / 2 - extents.y_bearing - extents.height / 2)
        cr.set_source_rgba(0.07, 0.05, 0.02, 0.85)
        cr.show_text(letter)


def compact_number(value: Any) -> str:
    """Short form for big numbers: 9,999 → ``9,999``, 14,970 → ``15k``, 1,234,567 → ``1.2M``.

    >>> compact_number(14970), compact_number(1234567), compact_number(-25000), compact_number(950)
    ('15k', '1.2M', '-25k', '950')
    """
    v = float(value)
    a = abs(v)
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if a >= limit:
            scaled = v / limit
            return (f"{scaled:.1f}".rstrip("0").rstrip(".") if abs(scaled) < 10 else f"{scaled:.0f}") + suffix
    return f"{v:,.0f}"


# ---------------------------------------------------------------------------------------------------------
# Item icons (core.icons: URL index + disk cache; pictures load on a small worker pool)
# ---------------------------------------------------------------------------------------------------------

#: Unit spellings -> economy item id of the three reference currencies.
_CURRENCY_KEYS = {"div": "divine", "divine": "divine", "divines": "divine", "divine orb": "divine",
                  "ex": "exalted", "exalt": "exalted", "exalted": "exalted", "exalted orb": "exalted",
                  "c": "chaos", "chaos": "chaos", "chaos orb": "chaos"}
_ICON_TEXTURES: dict[str, Any] = {}
_ICON_TEXTURE_LIMIT = 800
_ICON_QUEUE: Any = None
_ICON_WAITING: dict[str, list] = {}
_ICON_LOCK = threading.Lock()
_ICON_WORKERS = 4


def currency_icon_key(unit: Any) -> Optional[str]:
    """``"div"`` / ``"Divine Orb"`` / ``"ex"`` / ``"c"`` -> the item id whose art represents that unit."""
    return _CURRENCY_KEYS.get(str(unit or "").strip().lower())


def _icon_store():
    from core import icons
    return icons.default_store()


def _icon_fetch_allowed() -> bool:
    """No downloads from unit tests or when the app is offline; cached files still show."""
    import os
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("POE2MT_NO_ICON_FETCH") == "1":
        return False
    try:
        from core import net
        return not net.is_offline()
    except Exception:
        return False


def _icon_texture(path: Any) -> Any:
    """Decoded texture for a cached file, shared between all widgets showing it."""
    key = str(path)
    texture = _ICON_TEXTURES.get(key)
    if texture is None:
        try:
            texture = Gdk.Texture.new_from_filename(key)
        except GLib.Error:
            return None
        if len(_ICON_TEXTURES) >= _ICON_TEXTURE_LIMIT:
            for old in list(_ICON_TEXTURES)[:_ICON_TEXTURE_LIMIT // 4]:
                _ICON_TEXTURES.pop(old, None)
        _ICON_TEXTURES[key] = texture
    return texture


def _icon_worker() -> None:
    while True:
        key = _ICON_QUEUE.get()
        try:
            path = _icon_store().fetch(key)
        except Exception:
            path = None
        with _ICON_LOCK:
            callbacks = _ICON_WAITING.pop(key, [])

        def deliver(path=path, callbacks=callbacks):
            for callback in callbacks:
                try:
                    callback(path)
                except Exception:
                    traceback.print_exc()
            return False
        GLib.idle_add(deliver)


def request_icon(key: str, callback: Callable[[Any], None]) -> None:
    """Fetch the picture for ``key`` in the background and call ``callback(path | None)`` on the GTK loop.
    Requests for the same key share one download; the newest request is served first, so rows scrolled
    into view win over rows that already left the screen."""
    global _ICON_QUEUE
    import queue
    with _ICON_LOCK:
        if _ICON_QUEUE is None:
            _ICON_QUEUE = queue.LifoQueue()
            for n in range(_ICON_WORKERS):
                threading.Thread(target=_icon_worker, name=f"mt-icon-{n}", daemon=True).start()
        waiting = _ICON_WAITING.get(key)
        if waiting is not None:
            waiting.append(callback)
            return
        _ICON_WAITING[key] = [callback]
    _ICON_QUEUE.put(key)


def draw_icon_slot(cr: cairo.Context, size: float, letter: str = "", color: str = "#605b52") -> None:
    """Placeholder for an item picture that is not available: a quiet rounded slot with an initial."""
    r, g, b = hex_to_rgb(color)
    inset, radius = 1.0, max(2.0, size * 0.16)
    x0, y0, x1, y1 = inset, inset, size - inset, size - inset
    cr.new_sub_path()
    cr.arc(x1 - radius, y0 + radius, radius, -math.pi / 2, 0)
    cr.arc(x1 - radius, y1 - radius, radius, 0, math.pi / 2)
    cr.arc(x0 + radius, y1 - radius, radius, math.pi / 2, math.pi)
    cr.arc(x0 + radius, y0 + radius, radius, math.pi, 1.5 * math.pi)
    cr.close_path()
    cr.set_source_rgba(r, g, b, 0.16)
    cr.fill_preserve()
    cr.set_source_rgba(r, g, b, 0.55)
    cr.set_line_width(1)
    cr.stroke()
    if letter and size >= 16:
        cr.select_font_face("sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(size * 0.46)
        extents = cr.text_extents(letter)
        cr.move_to(size / 2 - extents.x_bearing - extents.width / 2, size / 2 - extents.y_bearing - extents.height / 2)
        cr.set_source_rgba(r, g, b, 0.9)
        cr.show_text(letter)


class ItemIcon(Gtk.Box):
    """Picture of an item by economy id, name or image URL (``core.icons``), ``size`` px square.

        ui.ItemIcon("Divine Orb", 28)          ui.ItemIcon(row.item_id, 30, fallback=row.name)

    A cached picture shows at once. An unknown or not yet downloaded one shows a placeholder (a coin for
    ``placeholder="coin"``, otherwise a quiet slot with the item's initial) and is replaced when the
    download finishes; offline or without art the placeholder simply stays. ``set_key`` retargets the
    widget (late results for the previous key are dropped), so it is safe in recycled list rows.
    """

    def __init__(self, key: Any = None, size: int = 28, *, fallback: Any = None, placeholder: str = "slot",
                 letter: Optional[str] = None, color: Optional[str] = None, tooltip: Optional[str] = None) -> None:
        super().__init__()
        self.add_css_class("mt-item-icon")
        self.set_valign(Gtk.Align.CENTER)
        self.set_halign(Gtk.Align.CENTER)
        self.size, self.placeholder, self._letter, self._color = int(size), placeholder, letter, color
        self.set_size_request(self.size, self.size)
        self._generation = 0
        self.key: Any = None
        self.loaded = False
        if tooltip:
            self.set_tooltip_text(tooltip)
        self.set_key(key, fallback=fallback)

    def _show_placeholder(self, name: Any) -> None:
        clear(self)
        self.loaded = False
        letter = self._letter if self._letter is not None else str(name or "")[:1].upper()
        area = Gtk.DrawingArea(content_width=self.size, content_height=self.size)
        if self.placeholder == "coin":
            color = self._color or "#a08a63"
            area.set_draw_func(lambda _a, cr, w, h: draw_coin(cr, min(w, h), letter, color))
        else:
            color = self._color or "#605b52"
            area.set_draw_func(lambda _a, cr, w, h: draw_icon_slot(cr, min(w, h), letter, color))
        self.append(area)

    def _show_file(self, path: Any) -> bool:
        texture = _icon_texture(path) if path else None
        if texture is None:
            return False
        clear(self)
        image = Gtk.Image.new_from_paintable(texture)
        image.set_pixel_size(self.size)
        self.append(image)
        self.loaded = True
        return True

    def set_key(self, key: Any, *, fallback: Any = None) -> None:
        """Show the picture for ``key``; ``fallback`` is a second key tried when the first is unknown."""
        self._generation += 1
        generation = self._generation
        self.key = key
        if not key and not fallback:
            self._show_placeholder("")
            return
        try:
            store = _icon_store()
        except Exception:
            self._show_placeholder(fallback or key)
            return
        chosen = None
        for candidate in (key, fallback):
            if candidate and store.url_for(candidate):
                chosen = candidate
                break
        if chosen is None:
            self._show_placeholder(fallback or key)
            return
        if self._show_file(store.cached(chosen)):
            return
        self._show_placeholder(fallback or key)
        if not _icon_fetch_allowed():
            return

        def arrived(path: Any) -> None:
            if generation == self._generation and path is not None:
                self._show_file(path)
        request_icon(str(chosen), arrived)


def item_icon(key: Any, size: int = 28, **kw: Any) -> ItemIcon:
    """Shorthand for :class:`ItemIcon`."""
    return ItemIcon(key, size, **kw)


class CurrencyAmount(Gtk.Box):
    """Icon slot + amount (+ optional unit text), e.g. a coin and ``1,234.5``.

    ``icon``: a file path, ``Gdk.Paintable``/``Gdk.Texture`` or ``None``.  Without an icon a neutral
    placeholder coin bearing the unit's initial is drawn - pass real art from the data layer when you
    have it.  ``show_unit=True`` appends the unit name after the number.  ``compact=True`` shortens values
    of 10,000 and more to ``15k`` / ``1.2M`` for narrow columns.  The tooltip always carries the
    unrounded value.
    """

    def __init__(self, value: Any = None, unit: str = "", *, icon: Any = None, decimals: Optional[int] = None,
                 size: int = 18, show_unit: bool = False, large: bool = False, prefix: str = "",
                 compact: bool = False) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.add_css_class("mt-currency")
        if large:
            self.add_css_class("large")
            size = max(size, 24)
        self.set_valign(Gtk.Align.CENTER)
        self.unit, self.decimals, self.size, self.prefix = unit, decimals, size, prefix
        self.compact = compact
        self.value: Any = None
        self._slot = Gtk.Box()
        self._slot.set_valign(Gtk.Align.CENTER)
        self.append(self._slot)
        self.value_label = label("", "mt-currency-value")
        self.append(self.value_label)
        self.unit_label = label(unit, "mt-currency-unit")
        self.unit_label.set_visible(bool(show_unit and unit))
        self.append(self.unit_label)
        self.set_icon(icon)
        self.set_value(value)

    def set_icon(self, source: Any) -> None:
        clear(self._slot)
        paintable = None
        if isinstance(source, Gdk.Paintable):
            paintable = source
        elif source:
            try:
                paintable = Gdk.Texture.new_from_filename(str(source))
            except GLib.Error:
                paintable = None
        if paintable is not None:
            picture = Gtk.Picture.new_for_paintable(paintable)
            picture.set_size_request(self.size, self.size)
            picture.set_can_shrink(True)
            self._slot.append(picture)
            return
        unit = (self.unit or "").strip()
        color = _COIN_COLORS.get(unit.lower().split()[0] if unit else "", "#a08a63")
        letter = unit[:1].upper()
        key = currency_icon_key(unit)
        if key:                 # divine / exalted / chaos: the real orb, the drawn coin until it is cached
            self._slot.append(ItemIcon(key, self.size, placeholder="coin", letter=letter, color=color))
            return
        area = Gtk.DrawingArea(content_width=self.size, content_height=self.size)
        area.set_draw_func(lambda _a, cr, w, h: draw_coin(cr, min(w, h), letter, color))
        self._slot.append(area)

    def set_value(self, value: Any, unit: Optional[str] = None) -> None:
        self.value = value
        if unit is not None and unit != self.unit:
            self.unit = unit
            self.unit_label.set_text(unit)
            self.set_icon(None)
        text = compact_number(value) if self.compact and not _missing(value) and abs(float(value)) >= 10_000             else format_currency(value, decimals=self.decimals)
        self.value_label.set_text(self.prefix + text)
        if _missing(value):
            self.set_tooltip_text(None)
        else:
            self.set_tooltip_text(f"{float(value):,.4f}".rstrip("0").rstrip(".") + (f" {self.unit}" if self.unit else ""))


# ---------------------------------------------------------------------------------------------------------
# Item tooltip card
# ---------------------------------------------------------------------------------------------------------

class ItemCard(Gtk.Box):
    """Renders a parsed item like the in-game tooltip: rarity-coloured header (name + base), property
    lines, requirements, modifier groups split by thin rules, corrupted / flavour lines.

    ``item`` is anything :func:`item_card_model` understands (or an :class:`ItemCardModel`).
    ``set_item(item)`` swaps the content; ``set_item(None)`` shows a neutral "No item" placeholder.
    """

    def __init__(self, item: Any = None, *, width: int = 320) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("mt-item")
        self.set_halign(Gtk.Align.START)
        self.set_valign(Gtk.Align.START)
        self.set_size_request(width, -1)
        self.model: Optional[ItemCardModel] = None
        self._rarity: Optional[str] = None
        self.set_item(item)

    def set_item(self, item: Any) -> None:
        clear(self)
        if self._rarity:
            self.remove_css_class("rarity-" + self._rarity)
        if item is None:
            self.model = None
            self._rarity = "normal"
            self.add_css_class("rarity-normal")
            body = vbox(2, css="mt-item-body")
            body.append(label("No item", "mt-item-line unknown", xalign=0.5))
            self.append(body)
            return
        model = item if isinstance(item, ItemCardModel) else item_card_model(item)
        self.model = model
        self._rarity = model.rarity
        self.add_css_class("rarity-" + model.rarity)
        header = vbox(0, css="mt-item-header")
        name = label(model.name, f"mt-item-name rarity-{model.rarity}", xalign=0.5, wrap=True, selectable=True)
        name.set_justify(Gtk.Justification.CENTER)
        header.append(name)
        if model.base:
            base = label(model.base, f"mt-item-base rarity-{model.rarity}", xalign=0.5, wrap=True, selectable=True)
            base.set_justify(Gtk.Justification.CENTER)
            header.append(base)
        self.append(header)
        if not model.sections:
            return
        body = vbox(1, css="mt-item-body")
        for index, section in enumerate(model.sections):
            if index:
                rule = Gtk.Box()
                rule.add_css_class("mt-item-sep")
                body.append(rule)
            for line in section:
                body.append(self._line(line))
        self.append(body)

    @staticmethod
    def _line(line: ItemLine) -> Gtk.Widget:
        escape = GLib.markup_escape_text
        if line.label:
            value_color = "#8888ff" if line.augmented else "#ffffff"
            markup = (f'<span foreground="#7f7f7f">{escape(line.label)}: </span>'
                      f'<span foreground="{value_color}">{escape(line.text)}</span>')
            widget = Gtk.Label(xalign=0.5, wrap=True, use_markup=True, label=markup)
            widget.add_css_class("mt-item-line")
        else:
            widget = Gtk.Label(xalign=0.5, wrap=True, label=line.text)
            add_classes(widget, f"mt-item-line {'prop-label' if line.style == 'prop' else line.style}")
        widget.set_justify(Gtk.Justification.CENTER)
        widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        widget.set_selectable(True)
        if not line.tag:
            return widget
        row = hbox(6)
        row.set_halign(Gtk.Align.CENTER)
        row.append(widget)
        tag = label(line.tag, "mt-item-tag")
        tag.set_valign(Gtk.Align.CENTER)
        row.append(tag)
        return row


# ---------------------------------------------------------------------------------------------------------
# Data table
# ---------------------------------------------------------------------------------------------------------

class _RowObject(GObject.Object):
    """GObject wrapper so arbitrary Python rows can live in a Gio.ListStore."""

    def __init__(self, data: Any) -> None:
        super().__init__()
        self.data = data


class DataTable(Gtk.Box):
    """Sortable table over ``Gtk.ColumnView``.

        table = ui.DataTable(
            [ui.Column("name", "Item", expand=True),
             ui.Column("price", "Value", numeric=True),
             ui.Column("change", "7d", numeric=True, format=lambda v: ui.format_change(v).text,
                       css=lambda row: ui.format_change(row["change"]).css_class)],
            rows, sort=("price", True), on_activate=self.open_row)

    Rows are any Python objects (dicts, dataclasses, tuples).  Clicking a header sorts (numbers before
    text, missing values last in both directions).  ``set_rows`` replaces the data and keeps the sort;
    ``set_filter(predicate)`` hides rows; ``selected`` is the highlighted row or ``None``.
    An empty table shows ``empty_text`` under the header instead of a blank area.
    """

    def __init__(self, columns: Sequence[Column], rows: Iterable[Any] = (), *,
                 on_activate: Optional[Callable[[Any], None]] = None,
                 on_select: Optional[Callable[[Any], None]] = None,
                 sort: Optional[tuple] = None, empty_text: str = "Nothing to show",
                 selectable: bool = True, compact: bool = False, single_click: bool = False,
                 min_height: Optional[int] = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.columns = list(columns)
        self.on_activate, self.on_select = on_activate, on_select
        self._predicate: Optional[Callable[[Any], bool]] = None
        self._view_columns: dict[int, Gtk.ColumnViewColumn] = {}
        self.store = Gio.ListStore(item_type=_RowObject)
        self.view = Gtk.ColumnView(show_row_separators=False, show_column_separators=False,
                                   reorderable=False, single_click_activate=single_click)
        if compact:
            self.view.add_css_class("compact")
        self._filter = Gtk.CustomFilter.new(self._match)
        filtered = Gtk.FilterListModel(model=self.store, filter=self._filter)
        self.model = Gtk.SortListModel(model=filtered, sorter=self.view.get_sorter())
        if selectable:
            self.selection: Any = Gtk.SingleSelection(model=self.model, autoselect=False, can_unselect=True)
            self.selection.connect("notify::selected-item", self._selected)
        else:
            self.selection = Gtk.NoSelection(model=self.model)
        self.view.set_model(self.selection)
        self.view.connect("activate", self._activated)
        self.view.connect("map", self._align_headers)
        for index, column in enumerate(self.columns):
            view_column = Gtk.ColumnViewColumn(title=column.title, factory=self._factory(column))
            view_column.set_expand(column.expand)
            view_column.set_resizable(True)
            if column.width:
                view_column.set_fixed_width(column.width)
            if column.sortable:
                view_column.set_sorter(Gtk.CustomSorter.new(self._comparer(column)))
            self.view.append_column(view_column)
            self._view_columns[index] = view_column
        self.scroller = scrolled(self.view, horizontal=True)
        if min_height:
            self.scroller.set_min_content_height(min_height)
        overlay = Gtk.Overlay(vexpand=True, hexpand=True)
        overlay.set_child(self.scroller)
        self.empty_label = label(empty_text, "mt-table-empty", xalign=0.5)
        self.empty_label.set_halign(Gtk.Align.CENTER)
        self.empty_label.set_valign(Gtk.Align.CENTER)
        self.empty_label.set_margin_top(28)
        self.empty_label.set_can_target(False)
        overlay.add_overlay(self.empty_label)
        self.append(overlay)
        self.model.connect("items-changed", lambda *_: self._update_empty())
        if sort:
            self.sort_by(sort[0], bool(sort[1]) if len(sort) > 1 else False)
        self.set_rows(rows)

    # -- data ------------------------------------------------------------------------------------------
    @property
    def rows(self) -> list:
        """All rows in insertion order (ignores filter and sort)."""
        return [self.store.get_item(i).data for i in range(self.store.get_n_items())]

    @property
    def visible_rows(self) -> list:
        """Rows as displayed: filtered and sorted."""
        return [self.model.get_item(i).data for i in range(self.model.get_n_items())]

    def set_rows(self, rows: Iterable[Any]) -> None:
        self.store.splice(0, self.store.get_n_items(), [_RowObject(row) for row in rows or ()])
        self._update_empty()

    def add_row(self, row: Any) -> None:
        self.store.append(_RowObject(row))

    def refresh(self) -> None:
        """Re-read every cell after rows were mutated in place (also re-sorts and re-filters)."""
        self.set_rows(self.rows)

    def set_filter(self, predicate: Optional[Callable[[Any], bool]]) -> None:
        self._predicate = predicate
        self._filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_empty()

    def set_empty_text(self, text: str) -> None:
        self.empty_label.set_text(text)

    # -- selection / sorting ---------------------------------------------------------------------------
    @property
    def selected(self) -> Any:
        if not isinstance(self.selection, Gtk.SingleSelection):
            return None
        item = self.selection.get_selected_item()
        return item.data if item is not None else None

    def select(self, row: Any) -> bool:
        """Select the first displayed row that is (or equals) ``row``."""
        if not isinstance(self.selection, Gtk.SingleSelection):
            return False
        for index in range(self.model.get_n_items()):
            data = self.model.get_item(index).data
            if data is row or data == row:
                self.selection.set_selected(index)
                return True
        self.selection.set_selected(Gtk.INVALID_LIST_POSITION)
        return False

    def sort_by(self, key: Any, descending: bool = False) -> None:
        """Sort by a column (its ``key`` or its position)."""
        for index, column in enumerate(self.columns):
            if (column.key == key or index == key) and column.sortable:
                self.view.sort_by_column(self._view_columns[index],
                                         Gtk.SortType.DESCENDING if descending else Gtk.SortType.ASCENDING)
                return
        self.view.sort_by_column(None, Gtk.SortType.ASCENDING)

    # -- internals -------------------------------------------------------------------------------------
    def _match(self, item: _RowObject, *_: Any) -> bool:
        if self._predicate is None:
            return True
        try:
            return bool(self._predicate(item.data))
        except Exception:
            traceback.print_exc()
            return True

    def _descending(self) -> bool:
        sorter = self.view.get_sorter()
        try:
            return sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
        except AttributeError:
            return False

    def _comparer(self, column: Column) -> Callable[..., int]:
        def compare(a: _RowObject, b: _RowObject, *_: Any) -> int:
            try:
                return compare_values(column.sort_value(a.data), column.sort_value(b.data), self._descending())
            except Exception:
                return 0
        return compare

    def _factory(self, column: Column) -> Gtk.SignalListItemFactory:
        factory = Gtk.SignalListItemFactory()

        def setup(_factory: Any, list_item: Gtk.ListItem) -> None:
            if column.render is not None:
                holder = Gtk.Box()
                holder.set_valign(Gtk.Align.CENTER)
                if column.numeric:
                    holder.set_halign(Gtk.Align.END)
                list_item.set_child(holder)
                return
            cell = Gtk.Label(xalign=1.0 if column.numeric else 0.0)
            cell.set_ellipsize(Pango.EllipsizeMode.END)
            if column.numeric:
                cell.add_css_class("mt-numeric")
            list_item.set_child(cell)

        def bind(_factory: Any, list_item: Gtk.ListItem) -> None:
            row = list_item.get_item().data
            child = list_item.get_child()
            try:
                if column.render is not None:
                    clear(child)
                    widget = column.render(row)
                    if widget is not None:
                        child.append(widget)
                else:
                    child.set_text(column.text(row))
                    for name in getattr(child, "_mt_dynamic", ()):
                        child.remove_css_class(name)
                    dynamic = column.css_for(row).split()
                    for name in dynamic:
                        child.add_css_class(name)
                    child._mt_dynamic = dynamic
                if column.tooltip is not None:
                    child.set_tooltip_text(column.tooltip(row))
            except Exception:
                traceback.print_exc()

        def unbind(_factory: Any, list_item: Gtk.ListItem) -> None:
            if column.render is not None:
                clear(list_item.get_child())

        factory.connect("setup", setup)
        factory.connect("bind", bind)
        factory.connect("unbind", unbind)
        return factory

    def _align_headers(self, *_: Any) -> None:
        """Right-align the header text of numeric columns so it sits above the figures."""
        header = self.view.get_first_child()
        title = header.get_first_child() if header is not None else None
        index = 0
        while title is not None and index < len(self.columns):
            content = title.get_first_child()
            if self.columns[index].numeric and content is not None:
                content.set_halign(Gtk.Align.END)
            title = title.get_next_sibling()
            index += 1

    def _selected(self, *_: Any) -> None:
        if self.on_select is not None:
            self.on_select(self.selected)

    def _activated(self, _view: Any, position: int) -> None:
        item = self.model.get_item(position)
        if item is not None and self.on_activate is not None:
            self.on_activate(item.data)

    def _update_empty(self) -> None:
        self.empty_label.set_visible(self.model.get_n_items() == 0)


# ---------------------------------------------------------------------------------------------------------
# State views
# ---------------------------------------------------------------------------------------------------------

def _state_view(icon_name: Optional[str], title: str, text: Optional[str], *, css: str = "",
                extra: Sequence[Gtk.Widget] = ()) -> Gtk.Box:
    box = vbox(8, css="mt-state")
    box.set_halign(Gtk.Align.CENTER)
    box.set_valign(Gtk.Align.CENTER)
    if icon_name:
        image = icon(icon_name, 44, f"mt-state-icon {css}")
        image.set_margin_bottom(4)
        box.append(image)
    if title:
        heading_label = label(title, "mt-state-title", xalign=0.5, wrap=True)
        heading_label.set_justify(Gtk.Justification.CENTER)
        box.append(heading_label)
    if text:
        body = label(text, "mt-state-text", xalign=0.5, wrap=True, max_chars=64)
        body.set_justify(Gtk.Justification.CENTER)
        box.append(body)
    for widget in extra:
        widget.set_halign(Gtk.Align.CENTER)
        box.append(widget)
    return box


def loading_view(text: str = "Loading…", detail: Optional[str] = None) -> Gtk.Box:
    """Centered spinner with a message."""
    box = vbox(10, css="mt-state")
    box.set_halign(Gtk.Align.CENTER)
    box.set_valign(Gtk.Align.CENTER)
    spinner = Gtk.Spinner(spinning=True)
    spinner.set_size_request(34, 34)
    box.append(spinner)
    message = label(text, "mt-state-title", xalign=0.5)
    box.append(message)
    detail_label = label(detail or "", "mt-state-text", xalign=0.5, wrap=True, max_chars=64)
    detail_label.set_visible(bool(detail))
    box.append(detail_label)
    box.spinner, box.message, box.detail = spinner, message, detail_label  # type: ignore[attr-defined]
    return box


def empty_view(title: str = "Nothing here yet", text: Optional[str] = None, *,
               icon_name: str = "edit-find-symbolic", action: Optional[Gtk.Widget] = None) -> Gtk.Box:
    """Centered empty state: icon, serif title, hint and an optional action button (the clear next step)."""
    return _state_view(icon_name, title, text, extra=[action] if action is not None else [])


def error_view(title: str = "Something went wrong", text: Optional[str] = None, *,
               on_retry: Optional[Callable[[], Any]] = None, retry_label: str = "Retry",
               detail: Optional[str] = None, icon_name: str = "dialog-warning-symbolic") -> Gtk.Box:
    """Centered recoverable failure with a Retry button and an optional technical detail line."""
    extra: list[Gtk.Widget] = []
    if detail:
        extra.append(label(detail, "mt-state-detail", xalign=0.5, wrap=True, selectable=True, max_chars=72))
    retry = None
    if on_retry is not None:
        retry = button(retry_label, on_retry, kind="primary", icon_name="view-refresh-symbolic")
        retry.set_margin_top(6)
        extra.append(retry)
    box = _state_view(icon_name, title, text, css="error", extra=extra)
    box.retry_button = retry  # type: ignore[attr-defined]
    return box


class StateStack(Gtk.Stack):
    """One place for a page's four states.  Put the real content in with ``set_content`` and switch with
    ``show_loading`` / ``show_empty`` / ``show_error`` / ``show_content``.  ``state`` names the current one.

        self.states = ui.StateStack(self.table)
        self.states.show_loading("Fetching prices…")
        ui.run_async(fetch, self.loaded, lambda e: self.states.show_error("Could not load prices",
                     str(e), on_retry=self.reload), token=self.token.renew())

    Keep showing content (plus a :class:`StaleBanner`) when a refresh fails but older data exists;
    ``show_error`` is for when there is nothing to show at all.
    """

    def __init__(self, content: Optional[Gtk.Widget] = None, *, state: str = "content") -> None:
        super().__init__(hexpand=True, vexpand=True)
        self.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.set_transition_duration(140)
        self._slots: dict[str, Gtk.Box] = {}
        for name in ("content", "loading", "empty", "error"):
            slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.add_named(slot, name)
            self._slots[name] = slot
        self.content: Optional[Gtk.Widget] = None
        if content is not None:
            self.set_content(content)
        self._loading = loading_view()
        self._fill("loading", self._loading)
        self._fill("empty", empty_view())
        self._fill("error", error_view())
        self.retry_button: Optional[Gtk.Button] = None
        self.state = "content"
        self._show(state)

    def _fill(self, name: str, widget: Gtk.Widget) -> None:
        slot = self._slots[name]
        clear(slot)
        widget.set_hexpand(True)
        widget.set_vexpand(True)
        slot.append(widget)

    def _show(self, name: str) -> None:
        self.state = name
        self._loading.spinner.set_spinning(name == "loading")
        self.set_visible_child_name(name)

    def set_content(self, widget: Gtk.Widget) -> None:
        self.content = widget
        self._fill("content", widget)

    def show_content(self) -> None:
        self._show("content")

    def show_loading(self, text: str = "Loading…", detail: Optional[str] = None) -> None:
        self._loading.message.set_text(text)
        self._loading.detail.set_text(detail or "")
        self._loading.detail.set_visible(bool(detail))
        self._show("loading")

    def show_empty(self, title: str = "Nothing here yet", text: Optional[str] = None, *,
                   icon_name: str = "edit-find-symbolic", action: Optional[Gtk.Widget] = None) -> None:
        self._fill("empty", empty_view(title, text, icon_name=icon_name, action=action))
        self._show("empty")

    def show_error(self, title: str = "Something went wrong", text: Optional[str] = None, *,
                   on_retry: Optional[Callable[[], Any]] = None, retry_label: str = "Retry",
                   detail: Optional[str] = None) -> None:
        view = error_view(title, text, on_retry=on_retry, retry_label=retry_label, detail=detail)
        self.retry_button = view.retry_button
        self._fill("error", view)
        self._show("error")


_KIND_ICONS = {
    "info": "dialog-information-symbolic", "success": "object-select-symbolic",
    "warning": "dialog-warning-symbolic", "error": "dialog-error-symbolic",
    "neutral": "dialog-information-symbolic", "offline": "network-offline-symbolic",
}


class Banner(Gtk.Box):
    """Inline message bar: icon, text, optional detail, optional action button, optional dismiss.
    ``kind``: info | success | warning | error | neutral.  ``update(text, detail, kind)`` changes it."""

    def __init__(self, text: str = "", kind: str = "info", *, detail: Optional[str] = None,
                 action: Optional[Gtk.Widget] = None, dismissible: bool = False,
                 icon_name: Optional[str] = None) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.add_css_class("mt-banner")
        self.kind = ""
        self._icon = Gtk.Image()
        self._icon.set_valign(Gtk.Align.CENTER)
        self.append(self._icon)
        text_box = hbox(10)
        text_box.set_hexpand(True)
        self.text_label = label(text, wrap=True)
        self.detail_label = label(detail or "", "mt-banner-detail", wrap=True)
        text_box.append(self.text_label)
        text_box.append(self.detail_label)
        self.append(text_box)
        self._actions = hbox(6)
        self._actions.set_valign(Gtk.Align.CENTER)
        self.append(self._actions)
        if dismissible:
            close = icon_button("window-close-symbolic", lambda: self.set_visible(False), "Dismiss", small=True)
            close.set_valign(Gtk.Align.CENTER)
            self.append(close)
        self.set_action(action)
        self.update(text, detail, kind, icon_name=icon_name)

    def set_action(self, action: Optional[Gtk.Widget]) -> None:
        clear(self._actions)
        if action is not None:
            action.add_css_class("small")
            self._actions.append(action)

    def update(self, text: Optional[str] = None, detail: Optional[str] = None, kind: Optional[str] = None, *,
               icon_name: Optional[str] = None) -> None:
        if text is not None:
            self.text_label.set_text(text)
        if detail is not None:
            self.detail_label.set_text(detail)
        self.detail_label.set_visible(bool(self.detail_label.get_text()))
        if kind is not None and kind != self.kind:
            if self.kind:
                self.remove_css_class(self.kind)
            self.kind = kind
            self.add_css_class(kind)
        self._icon.set_from_icon_name(icon_name or _KIND_ICONS.get(self.kind, _KIND_ICONS["info"]))


def inline_notice(text: str, kind: str = "info", *, dismissible: bool = True) -> Banner:
    """Dismissible one-line notification to place inside a page."""
    return Banner(text, kind, dismissible=dismissible)


_SOURCE_TEXT = {
    "live": "Live data", "cache": "Cached data", "cached": "Cached data",
    "bundled": "Bundled snapshot", "snapshot": "Bundled snapshot", "manual": "Imported data",
}


def stale_message(source: str = "live", age_seconds: Any = None, *, offline: bool = False,
                  error: Optional[str] = None, fresh: float = 3600, stale: float = 86400) -> tuple[str, str, str]:
    """Wording for :class:`StaleBanner`: returns ``(text, detail, kind)``.

    >>> stale_message("cache", 3 * 3600, offline=True)
    ('Offline - showing cached data', 'updated 3 h ago', 'warning')
    """
    name = _SOURCE_TEXT.get(source, source or "Data")
    age = "age unknown" if _missing(age_seconds) else "updated " + format_age(age_seconds)
    level = staleness(age_seconds, fresh=fresh, stale=stale)
    if error:
        return (f"Refresh failed - showing {name.lower()}", f"{age} · {error}", "error")
    if offline:
        return (f"Offline - showing {name.lower()}", age, "warning")
    if source in ("bundled", "snapshot"):
        return (name + " (not live)", age, "warning" if level in ("stale", "unknown") else "neutral")
    if level == "stale" or level == "unknown":
        return (name + " may be out of date", age, "warning")
    if source == "live" and level == "fresh":
        return (name, age, "success")
    return (name, age, "neutral")


class StaleBanner(Banner):
    """Data-freshness bar for every page that shows fetched data.

        self.fresh = ui.StaleBanner(on_refresh=self.reload)
        self.fresh.set_state("cache", fetched_at=meta.fetched_at, offline=True)
        self.fresh.set_state("live", fetched_at=time.time())          # after a successful fetch
        self.fresh.set_state("cache", fetched_at=old, error="HTTP 429")  # failed refresh, old data kept

    ``source``: live | cache | bundled | manual.  The age text keeps itself current (re-rendered each
    minute while visible).  ``on_refresh`` adds a Refresh button; ``set_busy(True)`` disables it.
    """

    def __init__(self, source: str = "live", fetched_at: Any = None, *, offline: bool = False,
                 on_refresh: Optional[Callable[[], Any]] = None, fresh: float = 3600,
                 stale: float = 86400) -> None:
        self.refresh_button: Optional[Gtk.Button] = None
        if on_refresh is not None:
            self.refresh_button = button("Refresh", on_refresh, icon_name="view-refresh-symbolic", small=True)
        super().__init__("", "neutral", action=self.refresh_button)
        self._fresh, self._stale = fresh, stale
        self._state: tuple = (source, fetched_at, offline, None)
        self._timer = 0
        self.connect("map", self._start)
        self.connect("unmap", self._stop)
        self.set_state(source, fetched_at, offline=offline)

    def set_state(self, source: str = "live", fetched_at: Any = None, *, offline: bool = False,
                  error: Optional[str] = None) -> None:
        self._state = (source, fetched_at, offline, error)
        self._render()

    @property
    def source(self) -> str:
        """Source passed to the last ``set_state`` (live | cache | bundled | manual)."""
        return self._state[0]

    @property
    def fetched_at(self) -> Any:
        """Timestamp passed to the last ``set_state`` - reuse it when a refresh fails:
        ``banner.set_state("cache", banner.fetched_at, error=str(exc))``."""
        return self._state[1]

    def set_busy(self, busy: bool) -> None:
        if self.refresh_button is not None:
            self.refresh_button.set_sensitive(not busy)

    def _render(self) -> bool:
        source, fetched_at, offline, error = self._state
        stamp = to_timestamp(fetched_at)
        age = None if stamp is None else _dt.datetime.now().timestamp() - stamp
        text, detail, kind = stale_message(source, age, offline=offline, error=error,
                                           fresh=self._fresh, stale=self._stale)
        self.update(text, detail, kind, icon_name=_KIND_ICONS["offline"] if offline else None)
        self.set_tooltip_text(None if stamp is None else "Data from " + format_datetime(stamp))
        return GLib.SOURCE_CONTINUE

    def _start(self, *_: Any) -> None:
        if not self._timer:
            self._timer = GLib.timeout_add_seconds(60, self._render)
        self._render()

    def _stop(self, *_: Any) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0


class ToastHost(Gtk.Overlay):
    """Overlay that shows transient toasts at the bottom centre of its child.

    Wrap a page (or the whole window content) once; then ``host.toast("Saved")`` or, from anywhere
    inside it, ``ui.toast(widget, "Saved")``.
    """
    MAX_TOASTS = 4

    def __init__(self, child: Optional[Gtk.Widget] = None) -> None:
        super().__init__()
        if child is not None:
            self.set_child(child)
        self._stack = vbox(6)
        self._stack.set_halign(Gtk.Align.CENTER)
        self._stack.set_valign(Gtk.Align.END)
        self._stack.set_margin_bottom(20)
        self.add_overlay(self._stack)
        self.toasts: list[Gtk.Revealer] = []

    def toast(self, text: str, kind: str = "info", *, timeout: float = 3.0,
              action: Optional[tuple] = None) -> Gtk.Revealer:
        """Show a toast.  ``kind``: info | success | warning | error.  ``timeout`` seconds (0 = until
        dismissed).  ``action=("Undo", callback)`` adds a button that runs the callback and dismisses."""
        revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=160)
        revealer.set_halign(Gtk.Align.CENTER)
        box = hbox(10, css=f"mt-toast {kind}")
        box.append(icon(_KIND_ICONS.get(kind, _KIND_ICONS["info"]), 15, "mt-toast-icon"))
        message = label(text, wrap=True, max_chars=60)
        box.append(message)
        if action:
            caption_text, callback = action
            box.append(button(caption_text, lambda: (callback(), self.dismiss(revealer)), kind="link", small=True))
        box.append(icon_button("window-close-symbolic", lambda: self.dismiss(revealer), "Dismiss", small=True))
        revealer.set_child(box)
        revealer.message = message  # type: ignore[attr-defined]
        self._stack.append(revealer)
        self.toasts.append(revealer)
        while len(self.toasts) > self.MAX_TOASTS:
            self._remove(self.toasts[0])
        revealer.set_reveal_child(True)
        if timeout and timeout > 0:
            GLib.timeout_add(int(timeout * 1000), self._expire, revealer)
        return revealer

    def dismiss(self, revealer: Gtk.Revealer) -> None:
        if revealer in self.toasts:
            self.toasts.remove(revealer)
            revealer.set_reveal_child(False)
            GLib.timeout_add(200, self._remove, revealer)

    def _expire(self, revealer: Gtk.Revealer) -> bool:
        self.dismiss(revealer)
        return GLib.SOURCE_REMOVE

    def _remove(self, revealer: Gtk.Revealer) -> bool:
        if revealer in self.toasts:
            self.toasts.remove(revealer)
        if revealer.get_parent() is self._stack:
            self._stack.remove(revealer)
        return GLib.SOURCE_REMOVE


def find_toast_host(widget: Gtk.Widget, *, create: bool = True) -> Optional[ToastHost]:
    """Nearest :class:`ToastHost` above ``widget``.  With ``create`` (default) the window's content is
    wrapped in one on first use, so toasts work in any window without setup."""
    node: Optional[Gtk.Widget] = widget
    while node is not None:
        if isinstance(node, ToastHost):
            return node
        node = node.get_parent()
    root = widget.get_root() if widget is not None else None
    if not isinstance(root, Gtk.Window):
        return None
    child = root.get_child()
    if isinstance(child, ToastHost):
        return child
    if not create or child is None:
        return None
    focus = root.get_focus()
    root.set_child(None)
    host = ToastHost(child)
    root.set_child(host)
    if focus is not None:
        root.set_focus(focus)
    return host


def toast(widget: Gtk.Widget, text: str, kind: str = "info", *, timeout: float = 3.0,
          action: Optional[tuple] = None) -> Optional[Gtk.Revealer]:
    """Show a toast in the window that contains ``widget``.  Falls back to stderr (and returns ``None``)
    when the widget is not in a window yet, so a message is never silently lost."""
    host = find_toast_host(widget)
    if host is None:
        print(f"[toast:{kind}] {text}", file=sys.stderr)
        return None
    return host.toast(text, kind, timeout=timeout, action=action)


def confirm(parent: Optional[Gtk.Widget], title: str, body: str = "",
            on_confirm: Optional[Callable[[], Any]] = None, *, confirm_label: str = "Confirm",
            cancel_label: str = "Cancel", destructive: bool = False,
            on_cancel: Optional[Callable[[], Any]] = None) -> Gtk.Window:
    """Modal confirmation.  Exactly one of ``on_confirm`` / ``on_cancel`` runs: Enter or the confirm button
    confirms; Escape, the cancel button or closing the window cancels.  ``destructive=True`` paints the
    confirm button red and moves the default to Cancel.  Returns the dialog window (already presented);
    it exposes ``confirm_button`` and ``cancel_button``.

        ui.confirm(self, "Delete preset?", f"“{name}” will be removed.", lambda: self.delete(name),
                   confirm_label="Delete", destructive=True)
    """
    root = parent.get_root() if parent is not None else None
    dialog = Gtk.Window(modal=True, resizable=False, decorated=False, title=title)
    dialog.add_css_class("mt-dialog")
    if isinstance(root, Gtk.Window):
        dialog.set_transient_for(root)
        dialog.set_destroy_with_parent(True)
        application = root.get_application()
        if application is not None:
            dialog.set_application(application)
    answered = {"done": False}

    def finish(callback: Optional[Callable[[], Any]]) -> None:
        if answered["done"]:
            return
        answered["done"] = True
        dialog.close()
        if callback is not None:
            callback()

    content = vbox(12, margin=22)
    content.set_size_request(380, -1)
    content.append(label(title, "mt-dialog-title", wrap=True))
    if body:
        content.append(label(body, "mt-dialog-body", wrap=True, max_chars=56))
    buttons = hbox(8)
    buttons.set_halign(Gtk.Align.END)
    buttons.set_margin_top(8)
    cancel_button = button(cancel_label, lambda: finish(on_cancel))
    confirm_button = button(confirm_label, lambda: finish(on_confirm), kind="danger" if destructive else "primary")
    buttons.append(cancel_button)
    buttons.append(confirm_button)
    content.append(buttons)
    dialog.set_child(content)
    dialog.confirm_button, dialog.cancel_button = confirm_button, cancel_button  # type: ignore[attr-defined]
    dialog.set_default_widget(cancel_button if destructive else confirm_button)
    dialog.set_focus(cancel_button if destructive else confirm_button)

    keys = Gtk.EventControllerKey()

    def pressed(_controller: Any, keyval: int, *_rest: Any) -> bool:
        if keyval == Gdk.KEY_Escape:
            finish(on_cancel)
            return True
        return False

    keys.connect("key-pressed", pressed)
    dialog.add_controller(keys)

    def closing(*_: Any) -> bool:
        if not answered["done"]:
            answered["done"] = True
            if on_cancel is not None:
                on_cancel()
        return False

    dialog.connect("close-request", closing)
    dialog.present()
    return dialog


# ---------------------------------------------------------------------------------------------------------
# Inputs and form rows
# ---------------------------------------------------------------------------------------------------------

class SegmentedControl(Gtk.Box):
    """Mutually exclusive choice shown as joined toggle buttons (``Top 50 | Top 100 | Top 300``).

    ``options``: strings, or ``(value, label)`` pairs.  ``on_change(value)`` fires on user or programmatic
    changes.  ``value`` / ``selected`` (index) read the state; ``set_value`` / ``set_selected`` change it.
    """

    def __init__(self, options: Sequence[Any], selected: int = 0,
                 on_change: Optional[Callable[[Any], None]] = None) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self.add_css_class("mt-segmented")
        self.set_halign(Gtk.Align.START)
        self.set_valign(Gtk.Align.CENTER)
        self.on_change = on_change
        self.values: list = []
        self.buttons: list[Gtk.ToggleButton] = []
        self._selected = -1
        for option in options:
            value, text = option if isinstance(option, (tuple, list)) else (option, str(option))
            toggle = Gtk.ToggleButton(label=str(text))
            if self.buttons:
                toggle.set_group(self.buttons[0])
            toggle.connect("toggled", self._toggled, len(self.buttons))
            self.values.append(value)
            self.buttons.append(toggle)
            self.append(toggle)
        if self.buttons:
            index = int(clamp(selected, 0, len(self.buttons) - 1))
            self._selected = index
            self.buttons[index].set_active(True)

    def _toggled(self, toggle: Gtk.ToggleButton, index: int) -> None:
        if toggle.get_active() and index != self._selected:
            self._selected = index
            if self.on_change is not None:
                self.on_change(self.values[index])

    @property
    def selected(self) -> int:
        return self._selected

    @property
    def value(self) -> Any:
        return self.values[self._selected] if 0 <= self._selected < len(self.values) else None

    def set_selected(self, index: int) -> None:
        if 0 <= index < len(self.buttons):
            self.buttons[index].set_active(True)

    def set_value(self, value: Any) -> None:
        if value in self.values:
            self.set_selected(self.values.index(value))


class WrapBox(Gtk.Widget):
    """Children laid out left to right at their natural width, wrapping onto new lines (a flow layout).

    ``Gtk.FlowBox`` aligns its children in columns; this does not, which is what a row of tags or filter
    chips wants. ``append`` / ``remove`` like a ``Gtk.Box``; hidden children take no room.
    """

    __gtype_name__ = "MtWrapBox"

    def __init__(self, spacing: int = 6, line_spacing: int = 6, css: Any = None) -> None:
        super().__init__()
        self.spacing, self.line_spacing = spacing, line_spacing
        self._items: list[Gtk.Widget] = []
        self.set_hexpand(True)
        add_classes(self, css)
        self.connect("destroy", lambda *_: self.clear())

    def append(self, child: Gtk.Widget) -> None:
        child.set_parent(self)
        self._items.append(child)
        self.queue_resize()

    def remove(self, child: Gtk.Widget) -> None:
        if child in self._items:
            self._items.remove(child)
            child.unparent()
            self.queue_resize()

    def clear(self) -> None:
        for child in list(self._items):
            child.unparent()
        self._items = []
        self.queue_resize()

    @property
    def children(self) -> list:
        return list(self._items)

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def _place(self, width: int) -> tuple[list, int]:
        """``[(child, x, y, w, h)]`` and the total height for a given width."""
        placed, x, y, line_height = [], 0, 0, 0
        for child in self._items:
            if not child.should_layout():
                continue
            _minimum, natural, _b, _nb = child.measure(Gtk.Orientation.HORIZONTAL, -1)
            w = min(natural, width) if width > 0 else natural
            _hmin, h, _b, _nb = child.measure(Gtk.Orientation.VERTICAL, w)
            if x > 0 and x + w > width:
                x, y, line_height = 0, y + line_height + self.line_spacing, 0
            placed.append((child, x, y, w, h))
            x += w + self.spacing
            line_height = max(line_height, h)
        return placed, y + line_height

    def do_measure(self, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        widths = [child.measure(Gtk.Orientation.HORIZONTAL, -1) for child in self._items if child.should_layout()]
        if orientation == Gtk.Orientation.HORIZONTAL:
            minimum = max((w[0] for w in widths), default=0)
            natural = sum(w[1] for w in widths) + self.spacing * max(0, len(widths) - 1)
            return minimum, max(minimum, natural), -1, -1
        width = for_size if for_size >= 0 else sum(w[1] for w in widths) + self.spacing * max(0, len(widths) - 1)
        _placed, height = self._place(width)
        return height, height, -1, -1

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        placed, _height = self._place(width)
        for child, x, y, w, h in placed:
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = x, y, w, h
            child.size_allocate(rect, -1)


class ChipGroup(WrapBox):
    """One-of-many choice shown as wrapping chips (category rows, preset rows).

        chips = ui.ChipGroup([("currency", "Currency"), ("breach", "Breach")], "currency", self.pick)
        chips.set_options([...], keep=True)        # replace the chips, keeping the selection when possible

    ``options``: strings, ``(value, label)`` or ``(value, label, tooltip)``. ``on_change(value)`` fires on
    user and programmatic changes, never while options are being replaced. ``allow_none=True`` lets the
    user clear the selection by clicking the active chip (``value`` is then ``None``).
    """

    def __init__(self, options: Sequence[Any] = (), selected: Any = None,
                 on_change: Optional[Callable[[Any], None]] = None, *, allow_none: bool = False,
                 spacing: int = 5, css: Any = None) -> None:
        super().__init__(spacing, spacing, css)
        self.add_css_class("mt-chips")
        self.on_change, self.allow_none = on_change, allow_none
        self.values: list = []
        self.buttons: list[Gtk.ToggleButton] = []
        self._value: Any = None
        self._quiet = False
        self.set_options(options, selected)

    @property
    def value(self) -> Any:
        return self._value

    def set_options(self, options: Sequence[Any], selected: Any = None, *, keep: bool = False) -> None:
        wanted = self._value if keep and selected is None else selected
        self._quiet = True
        self.clear()
        self.values, self.buttons = [], []
        for option in options:
            parts = option if isinstance(option, (tuple, list)) else (option, str(option))
            value, text = parts[0], parts[1]
            chip = Gtk.ToggleButton(label=str(text))
            chip.add_css_class("mt-chip")
            if len(parts) > 2 and parts[2]:
                chip.set_tooltip_text(str(parts[2]))
            chip.connect("toggled", self._toggled, len(self.buttons))
            self.values.append(value)
            self.buttons.append(chip)
            self.append(chip)
        if wanted not in self.values:
            wanted = None if self.allow_none or not self.values else self.values[0]
        self._value = wanted
        for value, chip in zip(self.values, self.buttons):
            chip.set_active(value == wanted)
        self._quiet = False

    def _toggled(self, chip: Gtk.ToggleButton, index: int) -> None:
        if self._quiet:
            return
        value = self.values[index]
        if chip.get_active():
            if value == self._value:
                return
            self._quiet = True
            for other in self.buttons:
                if other is not chip:
                    other.set_active(False)
            self._quiet = False
            self._value = value
        elif value == self._value:
            if not self.allow_none:
                self._quiet = True
                chip.set_active(True)              # one chip always stays selected
                self._quiet = False
                return
            self._value = None
        else:
            return
        if self.on_change is not None:
            self.on_change(self._value)

    def set_value(self, value: Any) -> None:
        if value == self._value:
            return
        if value in self.values:
            self.buttons[self.values.index(value)].set_active(True)
        elif value is None and self.allow_none and self._value in self.values:
            self.buttons[self.values.index(self._value)].set_active(False)


def search_entry(placeholder: str = "Search", on_change: Optional[Callable[[str], None]] = None, *,
                 debounce_ms: int = 200, width: int = 220,
                 on_activate: Optional[Callable[[str], None]] = None) -> Gtk.SearchEntry:
    """Themed search box.  ``on_change(text)`` is debounced; Enter calls ``on_activate(text)`` (and
    flushes a pending change first).  Escape clears the text."""
    entry = Gtk.SearchEntry(placeholder_text=placeholder)
    entry.set_size_request(width, -1)
    entry.set_search_delay(0)
    pending = Debouncer(debounce_ms, lambda: on_change(entry.get_text())) if on_change else None
    if pending is not None:
        entry.connect("search-changed", lambda *_: pending())
        entry.debouncer = pending  # type: ignore[attr-defined]

    def activated(*_: Any) -> None:
        if pending is not None:
            pending.flush()
        if on_activate is not None:
            on_activate(entry.get_text())

    entry.connect("activate", activated)
    entry.connect("stop-search", lambda *_: entry.set_text(""))
    return entry


def dropdown(options: Sequence[Any], selected: Any = 0, on_change: Optional[Callable[[Any], None]] = None, *,
             searchable: bool = False, width: Optional[int] = None) -> Gtk.DropDown:
    """Themed ``Gtk.DropDown``.  ``options``: strings or ``(value, label)`` pairs; ``selected`` is an index
    or a value.  ``on_change(value)`` gets the option's value.  Helpers on the widget: ``get_value()``,
    ``set_value(v)``, ``set_options(options, selected)``."""
    widget = Gtk.DropDown()
    state: dict[str, Any] = {"values": [], "quiet": False}

    def set_options(new_options: Sequence[Any], new_selected: Any = 0) -> None:
        pairs = [o if isinstance(o, (tuple, list)) else (o, str(o)) for o in new_options]
        state["values"] = [value for value, _ in pairs]
        state["quiet"] = True
        widget.set_model(Gtk.StringList.new([str(text) for _, text in pairs]))
        if isinstance(new_selected, int) and not isinstance(new_selected, bool) and new_selected not in state["values"]:
            index = new_selected
        else:
            index = state["values"].index(new_selected) if new_selected in state["values"] else 0
        if pairs:
            widget.set_selected(int(clamp(index, 0, len(pairs) - 1)))
        state["quiet"] = False

    def get_value() -> Any:
        index = widget.get_selected()
        return state["values"][index] if 0 <= index < len(state["values"]) else None

    def set_value(value: Any) -> None:
        if value in state["values"]:
            widget.set_selected(state["values"].index(value))

    def changed(*_: Any) -> None:
        if not state["quiet"] and on_change is not None:
            on_change(get_value())

    if searchable:
        widget.set_enable_search(True)
        widget.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
    if width:
        widget.set_size_request(width, -1)
    widget.set_valign(Gtk.Align.CENTER)
    widget.get_value, widget.set_value, widget.set_options = get_value, set_value, set_options  # type: ignore
    set_options(options, selected)
    widget.connect("notify::selected", changed)
    return widget


class FormRow(Gtk.Box):
    """Label (+ hint) on the left, control on the right.  ``control`` is the input widget;
    ``get_value()`` / ``set_value()`` work for the rows built by the ``*_row`` helpers."""

    def __init__(self, title: str, control: Optional[Gtk.Widget] = None, hint: Optional[str] = None, *,
                 expand_control: bool = False) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.add_css_class("mt-form-row")
        text = vbox(1)
        text.set_valign(Gtk.Align.CENTER)
        self.title_label = label(title, "mt-form-title", wrap=True)
        text.append(self.title_label)
        self.hint_label = label(hint or "", "mt-form-hint", wrap=True)
        self.hint_label.set_visible(bool(hint))
        text.append(self.hint_label)
        if expand_control:
            text.set_size_request(170, -1)
        else:
            text.set_hexpand(True)
        self.append(text)
        self.control = control
        self._getter: Callable[[], Any] = lambda: None
        self._setter: Callable[[Any], None] = lambda value: None
        if control is not None:
            control.set_valign(Gtk.Align.CENTER)
            if expand_control:
                control.set_hexpand(True)
            else:
                control.set_halign(Gtk.Align.END)
            self.append(control)
            control.update_property([Gtk.AccessibleProperty.LABEL], [title])

    def get_value(self) -> Any:
        return self._getter()

    def set_value(self, value: Any) -> None:
        self._setter(value)

    def bind(self, getter: Callable[[], Any], setter: Callable[[Any], None]) -> "FormRow":
        self._getter, self._setter = getter, setter
        return self


def form_row(title: str, control: Gtk.Widget, hint: Optional[str] = None, **kwargs: Any) -> FormRow:
    """Row for any control you built yourself."""
    return FormRow(title, control, hint, **kwargs)


def slider_row(title: str, low: float, high: float, value: float, on_change: Optional[Callable[[float], None]] = None,
               *, step: float = 1, fmt: Optional[Callable[[float], str]] = None, hint: Optional[str] = None,
               marks: Sequence[float] = ()) -> FormRow:
    """Label, full-width slider and a live value read-out (``75%``), like the Windows settings pages.
    ``fmt(value) -> str`` formats the read-out.  ``on_change`` receives the value snapped to
    ``low + n * step`` and fires once per distinct stepped value."""
    digits = max(0, -math.floor(math.log10(step))) if 0 < step < 1 else 0
    fmt = fmt or (lambda v: format_number(v, digits))
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, step)
    scale.set_draw_value(False)
    scale.set_digits(digits)
    scale.set_size_request(160, -1)
    for mark in marks:
        scale.add_mark(mark, Gtk.PositionType.BOTTOM, None)
    step = abs(step) if step else 1
    readout = label(fmt(value), "mt-value", xalign=1.0)
    readout.set_width_chars(max(len(fmt(low)), len(fmt(high))) + 1)
    holder = hbox(10)
    scale.set_hexpand(True)
    holder.append(scale)
    holder.append(readout)
    row = FormRow(title, holder, hint, expand_control=True)
    row.scale, row.readout = scale, readout  # type: ignore[attr-defined]

    def stepped(raw: float) -> float:
        """Snap to ``low + n * step`` inside the range (a drag yields arbitrary positions)."""
        snapped = low + round((raw - low) / step) * step if step > 0 else raw
        snapped = clamp(snapped, min(low, high), max(low, high))
        return round(snapped, digits) if digits else float(round(snapped))

    scale.set_value(value)
    state = {"last": stepped(scale.get_value())}

    def changed(*_: Any) -> None:
        current = stepped(scale.get_value())
        readout.set_text(fmt(current))
        if current == state["last"]:
            return                                   # same stepped value: no duplicate callbacks while dragging
        state["last"] = current
        if on_change is not None:
            on_change(current)

    scale.connect("value-changed", changed)
    scale.update_property([Gtk.AccessibleProperty.LABEL], [title])
    return row.bind(lambda: stepped(scale.get_value()), lambda v: scale.set_value(float(v)))


def spin_row(title: str, low: float, high: float, value: float, on_change: Optional[Callable[[float], None]] = None,
             *, step: float = 1, digits: int = 0, hint: Optional[str] = None) -> FormRow:
    """Numeric stepper row."""
    spin = Gtk.SpinButton.new_with_range(low, high, step)
    spin.set_digits(digits)
    spin.set_numeric(True)
    spin.set_value(value)
    if on_change is not None:
        spin.connect("value-changed", lambda *_: on_change(spin.get_value()))
    return FormRow(title, spin, hint).bind(spin.get_value, lambda v: spin.set_value(float(v)))


def switch_row(title: str, active: bool = False, on_change: Optional[Callable[[bool], None]] = None, *,
               hint: Optional[str] = None) -> FormRow:
    """On/off row."""
    switch = Gtk.Switch(active=bool(active))
    if on_change is not None:
        switch.connect("notify::active", lambda *_: on_change(switch.get_active()))
    return FormRow(title, switch, hint).bind(switch.get_active, lambda v: switch.set_active(bool(v)))


def dropdown_row(title: str, options: Sequence[Any], selected: Any = 0,
                 on_change: Optional[Callable[[Any], None]] = None, *, hint: Optional[str] = None,
                 searchable: bool = False, width: int = 200) -> FormRow:
    """Choice row; see :func:`dropdown` for ``options`` / ``selected``."""
    menu = dropdown(options, selected, on_change, searchable=searchable, width=width)
    return FormRow(title, menu, hint).bind(menu.get_value, menu.set_value)


def entry_row(title: str, text: str = "", on_change: Optional[Callable[[str], None]] = None, *,
              placeholder: str = "", hint: Optional[str] = None, width: int = 240, password: bool = False,
              debounce_ms: int = 0) -> FormRow:
    """Text row.  ``password=True`` hides the text (for API keys typed at runtime; never store them in the repo)."""
    entry = Gtk.PasswordEntry(show_peek_icon=True) if password else Gtk.Entry()
    if placeholder and not password:
        entry.set_placeholder_text(placeholder)
    entry.set_text(text or "")
    entry.set_size_request(width, -1)
    if on_change is not None:
        fire = Debouncer(debounce_ms, lambda: on_change(entry.get_text())) if debounce_ms else None
        entry.connect("changed", (lambda *_: fire()) if fire else (lambda *_: on_change(entry.get_text())))
    return FormRow(title, entry, hint).bind(entry.get_text, lambda v: entry.set_text("" if v is None else str(v)))


def form_group(title: Optional[str] = None, *rows: Gtk.Widget, description: Optional[str] = None) -> Gtk.Box:
    """Titled card of form rows separated by hairlines.  ``group.add_row(row)`` appends more."""
    outer = vbox(8)
    if title:
        outer.append(section_header(title, description, rule=False))
    frame = vbox(0, css="mt-card mt-form-group")
    outer.append(frame)

    def add_row(row: Gtk.Widget) -> Gtk.Widget:
        if frame.get_first_child() is not None:
            row.add_css_class("divided")
        if not row.has_css_class("mt-form-row"):
            row.add_css_class("mt-form-row")
        frame.append(row)
        return row

    for row in rows:
        add_row(row)
    outer.add_row = add_row  # type: ignore[attr-defined]
    outer.frame = frame  # type: ignore[attr-defined]
    return outer


class Clamp(Gtk.Box):
    """Single-child container that stops its child growing wider than ``max_width`` (left-aligned by
    default, ``center=True`` to centre).  Keeps forms readable in wide windows."""

    __gtype_name__ = "MtClamp"

    def __init__(self, child: Optional[Gtk.Widget] = None, max_width: int = 760, *, center: bool = False) -> None:
        super().__init__()
        self.set_layout_manager(None)          # sizes come from do_measure / do_size_allocate below
        self.max_width = max_width
        self.center = center
        self.set_hexpand(True)
        if child is not None:
            self.set_child(child)

    def set_child(self, child: Optional[Gtk.Widget]) -> None:
        clear(self)
        if child is not None:
            self.append(child)

    def get_child(self) -> Optional[Gtk.Widget]:
        return self.get_first_child()

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: Gtk.Orientation, for_size: int) -> tuple:
        child = self.get_first_child()
        if child is None or not child.get_visible():
            return (0, 0, -1, -1)
        if orientation == Gtk.Orientation.HORIZONTAL:
            minimum, natural, _b1, _b2 = child.measure(orientation, -1)
            return (minimum, max(minimum, min(natural, self.max_width)), -1, -1)
        child_minimum = child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        width = -1 if for_size < 0 else max(child_minimum, min(for_size, self.max_width))
        minimum, natural, _b1, _b2 = child.measure(orientation, width)
        return (minimum, natural, -1, -1)

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        child = self.get_first_child()
        if child is None or not child.get_visible():
            return
        minimum = child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        child_width = max(minimum, min(width, self.max_width))
        allocation = Gdk.Rectangle()
        allocation.x = max(0, (width - child_width) // 2) if self.center else 0
        allocation.y, allocation.width, allocation.height = 0, child_width, height
        child.size_allocate(allocation, -1)


def form_page(*groups: Gtk.Widget, max_width: int = 760, center: bool = False) -> Gtk.ScrolledWindow:
    """Scrolling settings-style page: a column of :func:`form_group` blocks capped at ``max_width`` so rows
    stay readable on wide windows.  ``page.box`` is the column; append more groups to it later."""
    column = vbox(18, margin=4)
    for group in groups:
        column.append(group)
    window = scrolled(Clamp(column, max_width, center=center))
    window.box = column  # type: ignore[attr-defined]
    return window


def snapshot_widget(widget: Gtk.Widget, path: Any) -> bool:
    """Save a PNG of a realised, laid-out widget (or whole window) - the approach ``dev/smoke.py`` uses.
    Returns False when there is nothing to render yet (not mapped / zero size)."""
    width, height = widget.get_width(), widget.get_height()
    native = widget.get_native()
    if native is None or width <= 0 or height <= 0:
        return False
    paintable = Gtk.WidgetPaintable.new(widget)
    snapshot = Gtk.Snapshot()
    paintable.snapshot(snapshot, width, height)
    node = snapshot.to_node()
    if node is None:
        return False
    texture = native.get_renderer().render_texture(node, Graphene.Rect().init(0, 0, width, height))
    texture.save_to_png(str(path))
    return True


# ---------------------------------------------------------------------------------------------------------
# Cairo charts: drawing functions (usable on any cairo context) + widgets
# ---------------------------------------------------------------------------------------------------------

def _set_font(cr: cairo.Context, size: float, bold: bool = False, serif: bool = False) -> None:
    cr.select_font_face("serif" if serif else "sans", cairo.FONT_SLANT_NORMAL,
                        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)


def _text_width(cr: cairo.Context, text: str) -> float:
    return cr.text_extents(text).x_advance


def _fit_text(cr: cairo.Context, text: str, max_width: float) -> str:
    """Ellipsise ``text`` to fit ``max_width`` with the current font ("" if not even one glyph fits)."""
    if _text_width(cr, text) <= max_width:
        return text
    for length in range(len(text) - 1, 0, -1):
        candidate = text[:length].rstrip() + "…"
        if _text_width(cr, candidate) <= max_width:
            return candidate
    return ""


def _draw_text(cr: cairo.Context, text: str, x: float, y: float, *, size: float = 10.5, color: str = "muted",
               alpha: float = 1.0, align: str = "left", bold: bool = False, serif: bool = False) -> float:
    """Draw text with its baseline at ``y``; returns the advance width."""
    _set_font(cr, size, bold, serif)
    width = _text_width(cr, text)
    if align == "right":
        x -= width
    elif align == "center":
        x -= width / 2
    cr.set_source_rgba(*rgba(color, alpha))
    cr.move_to(round(x), round(y))
    cr.show_text(text)
    return width


def _rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, radius: float,
                  corners: tuple = (True, True, True, True)) -> None:
    """Path for a rectangle with selected rounded corners (top-left, top-right, bottom-right, bottom-left)."""
    radius = max(0.0, min(radius, w / 2, h / 2))
    tl, tr, br, bl = (radius if flag else 0.0 for flag in corners)
    cr.new_sub_path()
    cr.arc(x + w - tr, y + tr, tr, -math.pi / 2, 0)
    cr.arc(x + w - br, y + h - br, br, 0, math.pi / 2)
    cr.arc(x + bl, y + h - bl, bl, math.pi / 2, math.pi)
    cr.arc(x + tl, y + tl, tl, math.pi, 1.5 * math.pi)
    cr.close_path()


def _empty_chart(cr: cairo.Context, width: float, height: float, text: str) -> None:
    if text and width > 30 and height > 14:
        _draw_text(cr, text, width / 2, height / 2 + 4, size=11.5, color="dim", align="center")


def _tooltip_box(cr: cairo.Context, lines: Sequence[tuple], anchor_x: float, top: float,
                 bounds: Rect) -> None:
    """Hover read-out.  ``lines``: ``(swatch_color | None, text, value_text | None)``; first line is the title."""
    _set_font(cr, 11)
    pad, row_h, swatch = 8, 16, 14
    widths = []
    for color, text, value in lines:
        _set_font(cr, 11, bold=color is None)
        left = (swatch if color else 0) + _text_width(cr, text)
        _set_font(cr, 11, bold=True)
        widths.append(left + (18 + _text_width(cr, value) if value else 0))
    box_w = max(widths) + pad * 2
    box_h = len(lines) * row_h + pad * 2 - 3
    x = anchor_x + 12
    if x + box_w > bounds.x + bounds.w:
        x = anchor_x - 12 - box_w
    x = max(bounds.x, x)
    y = clamp(top, bounds.y, max(bounds.y, bounds.y + bounds.h - box_h))
    _rounded_rect(cr, x + 0.5, y + 0.5, box_w, box_h, 5)
    cr.set_source_rgba(0.09, 0.075, 0.06, 0.96)
    cr.fill_preserve()
    cr.set_source_rgba(*rgba("#6a583c"))
    cr.set_line_width(1)
    cr.stroke()
    baseline = y + pad + 10
    for color, text, value in lines:
        tx = x + pad
        if color:
            cr.set_source_rgba(*rgba(color))
            cr.arc(tx + 4, baseline - 4, 4, 0, math.tau)
            cr.fill()
            tx += swatch
        _draw_text(cr, text, tx, baseline, size=11, color="ivory" if color is None else "text", bold=color is None)
        if value:
            _draw_text(cr, value, x + box_w - pad, baseline, size=11, color="ivory", align="right", bold=True)
        baseline += row_h


def default_x_format(low: float, high: float) -> Callable[[float], str]:
    """Axis label formatter chosen from the x range: epoch seconds become times/dates, anything else numbers."""
    if low > 1e8:
        span = high - low
        pattern = "%H:%M" if span < 2 * 86400 else ("%d %b" if span < 300 * 86400 else "%b %Y")
        return lambda value: format_datetime(value, pattern)
    step = nice_step(high - low, 5) if high > low else 1
    whole = step >= 1
    return lambda value: format_number(round(value) if whole else value)


def draw_line_chart(cr: cairo.Context, width: float, height: float, series: Any, *,
                    hover_x: Optional[float] = None, x_format: Optional[Callable[[float], str]] = None,
                    y_format: Optional[Callable[[float], str]] = None, area: Optional[bool] = None,
                    include_zero: bool = False, legend: Optional[bool] = None,
                    empty_text: str = "No data") -> dict:
    """Line/area chart with a value axis, x labels, optional legend and a hover crosshair.

    ``series`` is anything :func:`normalize_series` accepts.  ``hover_x`` is a pointer x in pixels.
    One y-axis only: plot measures of different scale in separate charts.  Returns
    ``{"plot": Rect, "hover": None | {"x": value, "values": [(name, y), ...]}}``.
    """
    info: dict = {"plot": Rect(0, 0, 0, 0), "hover": None}
    lines = [s for s in normalize_series(series) if s.points]
    if not lines or width < 60 or height < 50:
        _empty_chart(cr, width, height, empty_text if not lines else "")
        return info
    xs = [p[0] for s in lines for p in s.points]
    ys = [p[1] for s in lines for p in s.points]
    x0, x1 = min(xs), max(xs)
    show_legend = legend if legend is not None else len(lines) >= 2
    top = 8 + (20 if show_legend else 0)
    bottom, right = 22, 14
    plot_h = height - top - bottom
    _unused, ticks = value_scale(min(ys), max(ys), 0, 1, target=int(clamp(plot_h // 44, 2, 6)),
                                 include_zero=include_zero)
    y_text = y_format or tick_format(ticks[1] - ticks[0])
    _set_font(cr, 10.5)
    left = max(_text_width(cr, y_text(t)) for t in ticks) + 14
    plot = Rect(left, top, width - left - right, plot_h)
    info["plot"] = plot
    if plot.w < 20 or plot.h < 20:
        return info
    sy = LinearScale(ticks[0], ticks[-1], plot.y + plot.h, plot.y)
    sx = LinearScale(x0, x1, plot.x, plot.x + plot.w) if x1 > x0 else LinearScale(x0 - 1, x0 + 1, plot.x,
                                                                                   plot.x + plot.w)
    # recessive grid + value axis
    cr.set_line_width(1)
    for index, tick in enumerate(ticks):
        y = round(sy(tick)) + 0.5
        cr.set_source_rgba(1, 0.92, 0.75, 0.20 if index == 0 else 0.06)
        cr.move_to(plot.x, y)
        cr.line_to(plot.x + plot.w, y)
        cr.stroke()
        _draw_text(cr, y_text(tick), plot.x - 8, y + 3.5, align="right")
    # x labels
    x_text = x_format or default_x_format(x0, x1)
    if x1 > x0:
        count = int(clamp(plot.w // 96, 2, 7))
        seen = set()
        for index in range(count):
            value = x0 + (x1 - x0) * index / (count - 1)
            text = x_text(value)
            if text in seen:
                continue
            seen.add(text)
            align = "left" if index == 0 else ("right" if index == count - 1 else "center")
            _draw_text(cr, text, sx(value), plot.y + plot.h + 15, align=align)
    else:
        _draw_text(cr, x_text(x0), sx(x0), plot.y + plot.h + 15, align="center")
    # marks
    fill = area if area is not None else len(lines) == 1
    cr.save()
    cr.rectangle(plot.x - 4, plot.y - 4, plot.w + 8, plot.h + 8)
    cr.clip()
    for index, line in enumerate(lines):
        color = line.color or series_color(index)
        points = [(sx(x), sy(y)) for x, y in downsample(line.points, max(8, int(plot.w * 2)))]
        if fill and len(points) > 1:
            cr.move_to(points[0][0], plot.y + plot.h)
            for px, py in points:
                cr.line_to(px, py)
            cr.line_to(points[-1][0], plot.y + plot.h)
            cr.close_path()
            gradient = cairo.LinearGradient(0, plot.y, 0, plot.y + plot.h)
            gradient.add_color_stop_rgba(0, *rgba(color, 0.30))
            gradient.add_color_stop_rgba(1, *rgba(color, 0.02))
            cr.set_source(gradient)
            cr.fill()
        cr.set_source_rgba(*rgba(color))
        cr.set_line_width(2)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        if len(points) == 1:
            cr.arc(points[0][0], points[0][1], 4, 0, math.tau)
            cr.fill()
        else:
            cr.move_to(*points[0])
            for point in points[1:]:
                cr.line_to(*point)
            cr.stroke()
            cr.set_source_rgba(*rgba("surface"))          # end marker with a surface ring
            cr.arc(points[-1][0], points[-1][1], 5, 0, math.tau)
            cr.fill()
            cr.set_source_rgba(*rgba(color))
            cr.arc(points[-1][0], points[-1][1], 3, 0, math.tau)
            cr.fill()
    cr.restore()
    if show_legend:
        x = plot.x
        for index, line in enumerate(lines):
            color = line.color or series_color(index)
            cr.set_source_rgba(*rgba(color))
            cr.set_line_width(2)
            cr.move_to(x, 11.5)
            cr.line_to(x + 14, 11.5)
            cr.stroke()
            x += 20
            x += _draw_text(cr, line.name or f"Series {index + 1}", x, 15, size=11, color="text") + 18
    # hover layer
    if hover_x is not None and plot.x - 6 <= hover_x <= plot.x + plot.w + 6:
        primary = max(lines, key=lambda s: len(s.points))
        primary_xs = [p[0] for p in primary.points]
        snapped = primary_xs[nearest_index(primary_xs, sx.invert(hover_x))]
        px = round(sx(snapped)) + 0.5
        cr.set_source_rgba(1, 0.92, 0.75, 0.35)
        cr.set_line_width(1)
        cr.move_to(px, plot.y)
        cr.line_to(px, plot.y + plot.h)
        cr.stroke()
        hover_title = x_format(snapped) if x_format else (
            format_datetime(snapped) if x0 > 1e8 else x_text(snapped))
        rows: list[tuple] = [(None, hover_title, None)]
        values = []
        value_text = y_format or format_number
        for index, line in enumerate(lines):
            color = line.color or series_color(index)
            line_xs = [p[0] for p in line.points]
            point = line.points[nearest_index(line_xs, snapped)]
            values.append((line.name, point[1]))
            cr.set_source_rgba(*rgba("surface"))
            cr.arc(sx(point[0]), sy(point[1]), 6, 0, math.tau)
            cr.fill()
            cr.set_source_rgba(*rgba(color))
            cr.arc(sx(point[0]), sy(point[1]), 4, 0, math.tau)
            cr.fill()
            rows.append((color, line.name or ("Value" if len(lines) == 1 else f"Series {index + 1}"),
                         value_text(point[1])))
        _tooltip_box(cr, rows, px, plot.y + 4, Rect(0, 0, width, height))
        info["hover"] = {"x": snapped, "values": values}
    return info


def draw_sparkline(cr: cairo.Context, width: float, height: float, values: Sequence[Any], *,
                   color: Optional[str] = None, fill: bool = True) -> None:
    """Tiny trend line without axes.  Colour defaults to the trend: green when the last value is at or
    above the first, red when below (as in the Windows economy tables)."""
    points = [float(v) for v in values or () if not _missing(v)]
    if len(points) < 2 or width < 6 or height < 6:
        if len(points) == 1:
            cr.set_source_rgba(*rgba("dim"))
            cr.arc(width / 2, height / 2, 1.5, 0, math.tau)
            cr.fill()
        return
    if color is None:
        color = "green" if points[-1] > points[0] else ("red" if points[-1] < points[0] else "dim")
    low, high = min(points), max(points)
    pad = 2.5
    sx = LinearScale(0, len(points) - 1, pad, width - pad)
    sy = LinearScale(low, high, height - pad, pad) if high > low else LinearScale(low - 1, low + 1, height - pad, pad)
    coords = [(sx(i), sy(v)) for i, v in enumerate(points)]
    if fill:
        cr.move_to(coords[0][0], height)
        for point in coords:
            cr.line_to(*point)
        cr.line_to(coords[-1][0], height)
        cr.close_path()
        gradient = cairo.LinearGradient(0, 0, 0, height)
        gradient.add_color_stop_rgba(0, *rgba(color, 0.26))
        gradient.add_color_stop_rgba(1, *rgba(color, 0.0))
        cr.set_source(gradient)
        cr.fill()
    cr.set_source_rgba(*rgba(color))
    cr.set_line_width(1.5)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.move_to(*coords[0])
    for point in coords[1:]:
        cr.line_to(*point)
    cr.stroke()


class Bar(NamedTuple):
    label: str
    value: float
    color: Optional[str] = None


def normalize_bars(items: Any) -> list[Bar]:
    """``{"label": value}``, ``[(label, value[, color])]`` or ``[{"label", "value", "color"}]`` -> bars.
    Entries without a numeric value, and malformed entries, are dropped."""
    if items is None:
        return []
    if isinstance(items, Mapping):
        items = list(items.items())
    bars = []
    for entry in items:
        if isinstance(entry, Mapping):
            name, value, color = _pick(entry, "label", "name"), _pick(entry, "value", "y"), entry.get("color")
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            name, value = entry[0], entry[1]
            color = entry[2] if len(entry) > 2 else None
        else:
            continue                                     # malformed entry: skipped, never a crash
        if _missing(value) or isinstance(value, bool):
            continue
        bars.append(Bar(str(name), float(value), color))
    return bars


def draw_bar_chart(cr: cairo.Context, width: float, height: float, items: Any, *, horizontal: bool = False,
                   value_format: Optional[Callable[[float], str]] = None, color: Optional[str] = None,
                   signed: bool = False, hover_index: Optional[int] = None,
                   show_values: Optional[bool] = None, empty_text: str = "No data") -> list[Rect]:
    """Bar chart anchored at zero.  ``signed=True`` paints positive bars green and negative red.
    ``horizontal=True`` suits long category names.  Returns one hit rectangle per bar (in input order)."""
    bars = normalize_bars(items)
    if not bars or width < 60 or height < 50:
        _empty_chart(cr, width, height, empty_text if not bars else "")
        return []
    values = [bar.value for bar in bars]
    text = value_format or format_compact
    base_color = color or SERIES_COLORS[0]
    if show_values is None:
        show_values = len(bars) <= 14

    def bar_color(bar: Bar) -> str:
        if bar.color:
            return bar.color
        if signed:
            return "green" if bar.value >= 0 else "red"
        return base_color

    hits: list[Rect] = []
    if horizontal:
        _set_font(cr, 11)
        label_w = min(max(_text_width(cr, bar.label) for bar in bars), width * 0.38) + 10
        _set_font(cr, 10.5, bold=True)
        value_w = max(_text_width(cr, text(v)) for v in values) + 10 if show_values else 6
        bottom = 20
        plot = Rect(label_w, 4, width - label_w - value_w, height - 4 - bottom)
        if plot.w < 20 or plot.h < 10:
            return []
        scale, ticks = value_scale(min(values), max(values), plot.x, plot.x + plot.w,
                                   target=int(clamp(plot.w // 90, 2, 6)), include_zero=True)
        tick_text = value_format or tick_format(ticks[1] - ticks[0])
        cr.set_line_width(1)
        for tick in ticks:
            x = round(scale(tick)) + 0.5
            cr.set_source_rgba(1, 0.92, 0.75, 0.20 if tick == 0 else 0.06)
            cr.move_to(x, plot.y)
            cr.line_to(x, plot.y + plot.h)
            cr.stroke()
            _draw_text(cr, tick_text(tick), x, plot.y + plot.h + 14, align="center")
        row_h = plot.h / len(bars)
        bar_h = clamp(row_h - 2, 2, 22) if row_h < 8 else clamp(row_h * 0.62, 4, 22)
        zero = scale(0)
        for index, bar in enumerate(bars):
            y = plot.y + index * row_h + (row_h - bar_h) / 2
            end = scale(bar.value)
            x, w = min(zero, end), max(1.0, abs(end - zero))
            positive = bar.value >= 0
            _rounded_rect(cr, x, y, w, bar_h, 4, (not positive, positive, positive, not positive))
            cr.set_source_rgba(*rgba(bar_color(bar), 1.0 if hover_index in (None, index) else 0.55))
            cr.fill()
            _set_font(cr, 11)
            _draw_text(cr, _fit_text(cr, bar.label, label_w - 10), label_w - 8, y + bar_h / 2 + 4, size=11,
                       color="ivory" if hover_index == index else "text", align="right")
            if show_values:
                if positive:
                    _draw_text(cr, text(bar.value), end + 6, y + bar_h / 2 + 4, size=10.5, color="ivory", bold=True)
                else:
                    _draw_text(cr, text(bar.value), zero + 6, y + bar_h / 2 + 4, size=10.5, color="ivory", bold=True)
            hits.append(Rect(0, plot.y + index * row_h, width, row_h))
        return hits
    top, bottom, right = (18 if show_values else 8), 22, 10
    plot_h = height - top - bottom
    scale, ticks = value_scale(min(values), max(values), top + plot_h, top,
                               target=int(clamp(plot_h // 44, 2, 6)), include_zero=True)
    tick_text = value_format or tick_format(ticks[1] - ticks[0])
    _set_font(cr, 10.5)
    left = max(_text_width(cr, tick_text(t)) for t in ticks) + 14
    plot = Rect(left, top, width - left - right, plot_h)
    if plot.w < 20 or plot.h < 20:
        return []
    cr.set_line_width(1)
    for tick in ticks:
        y = round(scale(tick)) + 0.5
        cr.set_source_rgba(1, 0.92, 0.75, 0.20 if tick == 0 else 0.06)
        cr.move_to(plot.x, y)
        cr.line_to(plot.x + plot.w, y)
        cr.stroke()
        _draw_text(cr, tick_text(tick), plot.x - 8, y + 3.5, align="right")
    band = plot.w / len(bars)
    bar_w = clamp(band - 2, 1, 46) if band < 8 else clamp(band * 0.68, 4, 46)
    zero = scale(0)
    _set_font(cr, 10.5)
    widest = max(_text_width(cr, bar.label) for bar in bars)
    every = 1 if widest + 6 <= band else max(1, math.ceil(min(widest, 70) / max(band, 1)))
    for index, bar in enumerate(bars):
        x = plot.x + index * band + (band - bar_w) / 2
        end = scale(bar.value)
        y, h = min(zero, end), max(1.0, abs(end - zero))
        positive = bar.value >= 0
        _rounded_rect(cr, x, y, bar_w, h, 4, (positive, positive, not positive, not positive))
        cr.set_source_rgba(*rgba(bar_color(bar), 1.0 if hover_index in (None, index) else 0.55))
        cr.fill()
        if index % every == 0:
            _set_font(cr, 10.5)
            shown = _fit_text(cr, bar.label, band * every - 4)
            _draw_text(cr, shown, x + bar_w / 2, plot.y + plot.h + 15, align="center",
                       color="ivory" if hover_index == index else "muted")
        if show_values:
            _set_font(cr, 10, bold=True)
            value_text = text(bar.value)
            if _text_width(cr, value_text) <= band + 6:
                _draw_text(cr, value_text, x + bar_w / 2, (end - 5) if positive else (end + 13), size=10,
                           color="ivory", align="center", bold=True)
        hits.append(Rect(plot.x + index * band, 0, band, height))
    return hits


@dataclass
class HeatCell:
    """One tile of a :class:`HeatGrid`.  ``value`` drives the colour (signed, usually a % change);
    ``weight`` drives the area in treemap mode; ``detail`` is extra tooltip text; ``data`` is yours."""
    label: str
    value: Optional[float] = None
    weight: float = 1.0
    detail: str = ""
    data: Any = None


def normalize_heat(items: Any) -> list[HeatCell]:
    """``[(label, value[, weight])]``, ``{"label": value}``, mappings with label/value/weight/detail, or
    :class:`HeatCell` objects -> cells.  A missing value stays ``None`` (drawn neutral, labelled "—");
    malformed entries are dropped."""
    if items is None:
        return []
    if isinstance(items, Mapping):
        items = list(items.items())
    cells = []
    for entry in items:
        if isinstance(entry, HeatCell):
            cells.append(entry)
            continue
        if isinstance(entry, Mapping):
            name = _pick(entry, "label", "name", default="")
            value = _pick(entry, "value", "change")
            weight = _pick(entry, "weight", "size", "volume", default=1.0)
            detail = _pick(entry, "detail", default="")
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            name, value = entry[0], entry[1]
            weight = entry[2] if len(entry) > 2 else 1.0
            detail = entry[3] if len(entry) > 3 else ""
        else:
            continue                                     # malformed entry: skipped, never a crash
        cells.append(HeatCell(str(name), None if _missing(value) else float(value),
                              1.0 if _missing(weight) else max(0.0, float(weight)), str(detail or ""), entry))
    return cells


HEAT_LEGEND_HEIGHT = 26


def heat_layout(cells: Sequence[HeatCell], width: float, height: float, *, mode: str = "treemap",
                legend: bool = True, columns: Optional[int] = None) -> list[Rect]:
    """Cell rectangles for :func:`draw_heat_grid`: ``mode="treemap"`` (area = weight) or ``"grid"``."""
    usable = height - (HEAT_LEGEND_HEIGHT if legend else 0)
    if mode == "grid":
        return grid_cells(len(cells), 0, 0, width, usable, columns=columns)
    return squarify([cell.weight for cell in cells], 0, 0, width, usable)


def auto_heat_limit(cells: Sequence[HeatCell], floor: float = 5.0) -> float:
    """Symmetric colour limit: the 90th percentile of |value| rounded up to a nice number (>= ``floor``),
    so one outlier does not wash out every other tile."""
    sizes = sorted(abs(cell.value) for cell in cells if cell.value is not None)
    if not sizes:
        return floor
    pick = sizes[min(len(sizes) - 1, int(math.ceil(0.9 * len(sizes))) - 1)]
    for nice in (5, 10, 20, 25, 50, 100, 200, 500, 1000):
        if pick <= nice:
            return float(max(floor, nice))
    return float(max(floor, pick))


def draw_heat_grid(cr: cairo.Context, width: float, height: float, cells: Sequence[HeatCell],
                   rects: Sequence[Rect], *, limit: float = 10.0, hover_index: Optional[int] = None,
                   value_format: Optional[Callable[[float], str]] = None, legend: bool = True,
                   empty_text: str = "No data") -> None:
    """Green/red diverging heat tiles (neutral grey at zero) with name + value labels where they fit."""
    if not cells:
        _empty_chart(cr, width, height, empty_text)
        return
    text = value_format or (lambda v: format_change(v).text)
    for index, (cell, rect) in enumerate(zip(cells, rects)):
        if rect.w < 1 or rect.h < 1:
            continue
        x, y, w, h = rect.x + 1, rect.y + 1, max(0.5, rect.w - 2), max(0.5, rect.h - 2)   # 2px surface gap
        _rounded_rect(cr, x, y, w, h, 3)
        cr.set_source_rgb(*diverging_rgb(cell.value if cell.value is not None else 0.0, limit))
        cr.fill()
        if index == hover_index:
            _rounded_rect(cr, x + 0.75, y + 0.75, w - 1.5, h - 1.5, 3)
            cr.set_source_rgba(*rgba("gold_bright"))
            cr.set_line_width(1.5)
            cr.stroke()
        if w < 30 or h < 16:
            continue
        size = clamp(min(w / 6.5, h * 0.30), 9, 15)
        _set_font(cr, size, bold=True)
        name = _fit_text(cr, cell.label, w - 8)
        two_lines = h >= size * 2 + 12
        centre = y + h / 2
        if name:
            _draw_text(cr, name, x + w / 2, centre + (-1 if two_lines else size * 0.36), size=size,
                       color="ivory", align="center", bold=True)
        if two_lines:
            value_text = DASH if cell.value is None else text(cell.value)
            _set_font(cr, size - 1)
            if _text_width(cr, value_text) <= w - 6:
                _draw_text(cr, value_text, x + w / 2, centre + size + 2, size=size - 1, color="ivory",
                           alpha=0.88, align="center")
    if legend and height > HEAT_LEGEND_HEIGHT + 20:
        bar_w, bar_h = min(200.0, width * 0.5), 6
        x, y = (width - bar_w) / 2, height - 14
        gradient = cairo.LinearGradient(x, 0, x + bar_w, 0)
        for step in range(11):
            t = step / 10
            gradient.add_color_stop_rgb(t, *diverging_rgb((t * 2 - 1) * limit, limit))
        _rounded_rect(cr, x, y, bar_w, bar_h, 3)
        cr.set_source(gradient)
        cr.fill()
        _draw_text(cr, text(-limit), x - 8, y + 7, align="right")
        _draw_text(cr, text(limit), x + bar_w + 8, y + 7)


class _HoverArea(Gtk.DrawingArea):
    """Drawing area that tracks the pointer and redraws on hover."""

    def __init__(self, height: int = 200, width: int = -1) -> None:
        super().__init__()
        self.add_css_class("mt-chart")
        self.set_hexpand(True)
        self.set_content_height(height)
        if width > 0:
            self.set_content_width(width)
        self.pointer: Optional[tuple[float, float]] = None
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._moved)
        motion.connect("leave", self._left)
        self.add_controller(motion)
        self.set_draw_func(self._draw_safely)

    def _moved(self, _controller: Any, x: float, y: float) -> None:
        self.pointer = (x, y)
        self.pointer_changed()

    def _left(self, *_: Any) -> None:
        self.pointer = None
        self.pointer_changed()

    def pointer_changed(self) -> None:
        self.queue_draw()

    def _draw_safely(self, _area: Any, cr: cairo.Context, width: int, height: int) -> None:
        try:
            self.draw(cr, width, height)
        except Exception:                      # a drawing bug must not spam or kill the frame clock
            traceback.print_exc()

    def draw(self, cr: cairo.Context, width: int, height: int) -> None:  # pragma: no cover - abstract
        raise NotImplementedError


class LineChart(_HoverArea):
    """Line/area chart widget with axes and a hover crosshair + read-out.

        chart = ui.LineChart(height=220, y_format=lambda v: ui.format_currency(v, "ex"))
        chart.set_series([(timestamp, price), ...])                      # one series
        chart.set_series({"Divine": [...], "Chaos": [...]})              # several, with a legend

    Options mirror :func:`draw_line_chart`.  ``hover`` holds the last hovered ``{"x", "values"}`` or None.
    """

    def __init__(self, series: Any = None, *, height: int = 220, x_format: Optional[Callable] = None,
                 y_format: Optional[Callable] = None, area: Optional[bool] = None, include_zero: bool = False,
                 legend: Optional[bool] = None, empty_text: str = "No data") -> None:
        super().__init__(height)
        self.options = dict(x_format=x_format, y_format=y_format, area=area, include_zero=include_zero,
                            legend=legend, empty_text=empty_text)
        self.series: list[Series] = []
        self.hover: Optional[dict] = None
        self.set_series(series)

    def set_series(self, series: Any) -> None:
        self.series = normalize_series(series)
        self.queue_draw()

    def draw(self, cr: cairo.Context, width: int, height: int) -> None:
        info = draw_line_chart(cr, width, height, self.series,
                               hover_x=self.pointer[0] if self.pointer else None, **self.options)
        self.hover = info["hover"]


class Sparkline(Gtk.DrawingArea):
    """Inline trend line for table cells and tiles.  ``set_values`` updates it."""

    def __init__(self, values: Sequence[Any] = (), *, width: int = 96, height: int = 26,
                 color: Optional[str] = None, fill: bool = True) -> None:
        super().__init__(content_width=width, content_height=height)
        self.values = list(values or ())
        self.color, self.fill = color, fill
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(lambda _a, cr, w, h: draw_sparkline(cr, w, h, self.values, color=self.color,
                                                               fill=self.fill))

    def set_values(self, values: Sequence[Any]) -> None:
        self.values = list(values or ())
        self.queue_draw()


class BarChart(_HoverArea):
    """Bar chart widget (vertical, or ``horizontal=True``).  Hovering a bar highlights it and shows a
    themed tooltip; ``on_click(Bar)`` is optional.  Options mirror :func:`draw_bar_chart`."""

    def __init__(self, items: Any = None, *, height: int = 220, horizontal: bool = False,
                 value_format: Optional[Callable[[float], str]] = None, color: Optional[str] = None,
                 signed: bool = False, show_values: Optional[bool] = None, empty_text: str = "No data",
                 on_click: Optional[Callable[[Bar], None]] = None) -> None:
        super().__init__(height)
        self.options = dict(horizontal=horizontal, value_format=value_format, color=color, signed=signed,
                            show_values=show_values, empty_text=empty_text)
        self.bars: list[Bar] = []
        self.hits: list[Rect] = []
        self.hover_index: Optional[int] = None
        self.on_click = on_click
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)
        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        self.add_controller(click)
        self.set_items(items)

    def set_items(self, items: Any) -> None:
        self.bars = normalize_bars(items)
        self.queue_draw()

    def index_at(self, x: float, y: float) -> Optional[int]:
        for index, rect in enumerate(self.hits):
            if rect.contains(x, y):
                return index
        return None

    def pointer_changed(self) -> None:
        index = self.index_at(*self.pointer) if self.pointer else None
        if index != self.hover_index:
            self.hover_index = index
            self.queue_draw()

    def draw(self, cr: cairo.Context, width: int, height: int) -> None:
        self.hits = draw_bar_chart(cr, width, height, self.bars, hover_index=self.hover_index, **self.options)

    def _tooltip(self, _widget: Any, x: int, y: int, _keyboard: bool, tooltip: Gtk.Tooltip) -> bool:
        index = self.index_at(x, y)
        if index is None:
            return False
        bar = self.bars[index]
        text = self.options["value_format"] or format_number
        tooltip.set_text(f"{bar.label}: {text(bar.value)}")
        return True

    def _clicked(self, _gesture: Any, _count: int, x: float, y: float) -> None:
        index = self.index_at(x, y)
        if index is not None and self.on_click is not None:
            self.on_click(self.bars[index])


class HeatGrid(_HoverArea):
    """Treemap / heatmap of signed values on a green-red diverging scale with a neutral midpoint.

        heat = ui.HeatGrid(mode="treemap", on_click=self.open_item)
        heat.set_items([("Divine Orb", +4.2, volume), ("Chaos Orb", -1.3, volume), ...])

    ``mode``: ``"treemap"`` (tile area = weight) or ``"grid"`` (equal tiles).  ``limit`` is the value that
    maps to full colour (default: automatic, see :func:`auto_heat_limit`).  Every tile has a tooltip with
    its exact value, so colour is never the only carrier.  ``on_click(HeatCell)`` is optional.
    """

    def __init__(self, items: Any = None, *, mode: str = "treemap", height: int = 280,
                 limit: Optional[float] = None, value_format: Optional[Callable[[float], str]] = None,
                 legend: bool = True, columns: Optional[int] = None, empty_text: str = "No data",
                 on_click: Optional[Callable[[HeatCell], None]] = None) -> None:
        super().__init__(height)
        self.mode, self.limit, self.value_format = mode, limit, value_format
        self.legend, self.columns, self.empty_text, self.on_click = legend, columns, empty_text, on_click
        self.cells: list[HeatCell] = []
        self.rects: list[Rect] = []
        self.hover_index: Optional[int] = None
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)
        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        self.add_controller(click)
        self.set_items(items)

    def set_items(self, items: Any) -> None:
        self.cells = normalize_heat(items)
        self.queue_draw()

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self.queue_draw()

    def index_at(self, x: float, y: float) -> Optional[int]:
        for index, rect in enumerate(self.rects):
            if rect.w > 0 and rect.h > 0 and rect.contains(x, y):
                return index
        return None

    def pointer_changed(self) -> None:
        index = self.index_at(*self.pointer) if self.pointer else None
        if index != self.hover_index:
            self.hover_index = index
            self.queue_draw()

    def draw(self, cr: cairo.Context, width: int, height: int) -> None:
        self.rects = heat_layout(self.cells, width, height, mode=self.mode, legend=self.legend,
                                 columns=self.columns)
        draw_heat_grid(cr, width, height, self.cells, self.rects,
                       limit=self.limit or auto_heat_limit(self.cells), hover_index=self.hover_index,
                       value_format=self.value_format, legend=self.legend, empty_text=self.empty_text)

    def _tooltip(self, _widget: Any, x: int, y: int, _keyboard: bool, tooltip: Gtk.Tooltip) -> bool:
        index = self.index_at(x, y)
        if index is None:
            return False
        cell = self.cells[index]
        text = self.value_format or (lambda v: format_change(v).text)
        value = "no data" if cell.value is None else text(cell.value)
        tooltip.set_text(f"{cell.label}: {value}" + (f"\n{cell.detail}" if cell.detail else ""))
        return True

    def _clicked(self, _gesture: Any, _count: int, x: float, y: float) -> None:
        index = self.index_at(x, y)
        if index is not None and self.on_click is not None:
            self.on_click(self.cells[index])


# ---------------------------------------------------------------------------------------------------------
# Image / guide viewer
# ---------------------------------------------------------------------------------------------------------

class _ZoomImage(Gtk.Widget):
    """Draws a texture at an exact pixel size (Gtk.Picture would stretch to its allocation)."""

    __gtype_name__ = "MtZoomImage"

    def __init__(self) -> None:
        super().__init__()
        self.texture: Optional[Gdk.Texture] = None
        self.size = (1, 1)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)

    def set_texture(self, texture: Optional[Gdk.Texture], width: int, height: int) -> None:
        self.texture = texture
        self.size = (int(width), int(height))
        self.queue_resize()
        self.queue_draw()

    def do_measure(self, orientation: Gtk.Orientation, for_size: int) -> tuple:
        value = self.size[0 if orientation == Gtk.Orientation.HORIZONTAL else 1]
        return (value, value, -1, -1)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        if self.texture is None:
            return
        bounds = Graphene.Rect().init(0, 0, self.get_width(), self.get_height())
        try:
            snapshot.append_scaled_texture(self.texture, Gsk.ScalingFilter.TRILINEAR, bounds)
        except AttributeError:                                  # GTK < 4.10
            snapshot.append_texture(self.texture, bounds)


class ImageViewer(Gtk.Box):
    """Zoomable image / multi-page guide viewer.

        viewer = ui.ImageViewer(sorted(folder.glob("*.png")))      # one file or many pages
        viewer.set_files(paths, titles=[...]); viewer.show_page(2); viewer.set_zoom(1.5); viewer.zoom_fit()

    Toolbar: previous / page picker / next (only with several pages), zoom out / percentage / zoom in,
    Fit, 1:1.  Ctrl+scroll (or pinch-free plain scroll with ``scroll_zoom=True``) zooms, dragging pans.
    Starts in fit mode and re-fits when the viewport is resized.  A missing or unreadable file shows an
    error state instead of a blank area.
    """

    def __init__(self, files: Any = None, *, titles: Optional[Sequence[str]] = None, fit: bool = True,
                 scroll_zoom: bool = False, show_toolbar: bool = True) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.files: list = []
        self.titles: list[str] = []
        self.index = 0
        self.zoom = 1.0
        self.fit = fit
        self.scroll_zoom = scroll_zoom
        self.texture: Optional[Gdk.Texture] = None
        self._last_view = (0, 0)
        self._drag_origin = (0.0, 0.0)

        self.previous_button = icon_button("go-previous-symbolic", lambda: self.show_page(self.index - 1), "Previous page")
        self.next_button = icon_button("go-next-symbolic", lambda: self.show_page(self.index + 1), "Next page")
        self.page_menu = dropdown([], 0, lambda value: self.show_page(value) if value is not None else None,
                                  width=220)
        self.zoom_label = label("100%", "mt-value", xalign=0.5)
        self.zoom_label.set_width_chars(5)
        self.fit_button = button("Fit", self.zoom_fit, small=True, tooltip="Fit the image to the view")
        self.actual_button = button("1:1", lambda: self.set_zoom(1.0), small=True, tooltip="Actual size")
        self.bar = Toolbar(self.previous_button, self.page_menu, self.next_button,
                           end=[icon_button("zoom-out-symbolic", lambda: self.set_zoom(step_zoom(self.zoom, -1)), "Zoom out"),
                                self.zoom_label,
                                icon_button("zoom-in-symbolic", lambda: self.set_zoom(step_zoom(self.zoom, +1)), "Zoom in"),
                                self.fit_button, self.actual_button])
        self.bar.set_visible(show_toolbar)
        self.append(self.bar)

        self.picture = _ZoomImage()
        self.scroller = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.scroller.add_css_class("mt-viewer")
        self.scroller.set_child(self.picture)
        self.states = StateStack(self.scroller)
        self.append(self.states)

        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        wheel.connect("scroll", self._scrolled)
        self.scroller.add_controller(wheel)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        self.scroller.add_controller(drag)
        self.scroller.add_tick_callback(self._tick)
        self.set_files(files, titles=titles)

    # -- pages -----------------------------------------------------------------------------------------
    def set_files(self, files: Any, *, titles: Optional[Sequence[str]] = None) -> None:
        if files is None:
            files = []
        elif isinstance(files, (str, bytes)) or not isinstance(files, Iterable):
            files = [files]
        self.files = list(files)
        self.titles = list(titles) if titles else [getattr(f, "stem", None) or str(f).rsplit("/", 1)[-1]
                                                   for f in self.files]
        several = len(self.files) > 1
        for widget in (self.previous_button, self.next_button, self.page_menu):
            widget.set_visible(several)
        self.page_menu.set_options(list(enumerate(self.titles)), 0)
        self.show_page(0)

    def show_page(self, index: int) -> None:
        if not self.files:
            self.texture = None
            self.picture.set_texture(None, 1, 1)
            self.states.show_empty("No image", "There is nothing to display here yet.",
                                   icon_name="image-x-generic-symbolic")
            return
        self.index = int(clamp(index, 0, len(self.files) - 1))
        if self.page_menu.get_selected() != self.index:
            self.page_menu.set_selected(self.index)
        self.previous_button.set_sensitive(self.index > 0)
        self.next_button.set_sensitive(self.index < len(self.files) - 1)
        source = self.files[self.index]
        try:
            self.texture = source if isinstance(source, Gdk.Texture) else Gdk.Texture.new_from_filename(str(source))
        except GLib.Error as error:
            self.texture = None
            self.picture.set_texture(None, 1, 1)
            self.states.show_error("Image could not be opened", str(source), detail=error.message,
                                   on_retry=lambda: self.show_page(self.index))
            return
        self.states.show_content()
        if self.fit:
            self._last_view = (0, 0)       # force a re-fit on the next frame
        self._apply()

    # -- zoom ------------------------------------------------------------------------------------------
    def set_zoom(self, zoom: float) -> None:
        """Set an explicit zoom factor (1.0 = actual pixels) and leave fit mode."""
        self.fit = False
        self.zoom = clamp(zoom, ZOOM_STEPS[0], ZOOM_STEPS[-1])
        self._apply()

    def zoom_fit(self) -> None:
        """Fit the whole image in the viewport and keep it fitted on resize."""
        self.fit = True
        self._last_view = (0, 0)
        self._refit()

    def _refit(self) -> None:
        width, height = self.scroller.get_width(), self.scroller.get_height()
        if self.texture is None or width <= 2 or height <= 2:
            return
        self._last_view = (width, height)
        self.zoom = clamp(fit_zoom(self.texture.get_width(), self.texture.get_height(), width - 4, height - 4),
                          0.02, ZOOM_STEPS[-1])
        self._apply()

    def _apply(self) -> None:
        if self.texture is not None:
            self.picture.set_texture(self.texture, max(1, round(self.texture.get_width() * self.zoom)),
                                     max(1, round(self.texture.get_height() * self.zoom)))
        self.zoom_label.set_text(f"{self.zoom * 100:.0f}%")

    def _tick(self, *_: Any) -> bool:
        if self.fit and self.texture is not None:
            view = (self.scroller.get_width(), self.scroller.get_height())
            if view != self._last_view:
                self._refit()
        return GLib.SOURCE_CONTINUE

    # -- input -----------------------------------------------------------------------------------------
    def _scrolled(self, controller: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        state = controller.get_current_event_state()
        if not (self.scroll_zoom or state & Gdk.ModifierType.CONTROL_MASK) or dy == 0:
            return False
        self.set_zoom(step_zoom(self.zoom, -1 if dy > 0 else 1))
        return True

    def _drag_begin(self, *_: Any) -> None:
        self._drag_origin = (self.scroller.get_hadjustment().get_value(),
                             self.scroller.get_vadjustment().get_value())

    def _drag_update(self, _gesture: Any, dx: float, dy: float) -> None:
        self.scroller.get_hadjustment().set_value(self._drag_origin[0] - dx)
        self.scroller.get_vadjustment().set_value(self._drag_origin[1] - dy)


# ---------------------------------------------------------------------------------------------------------
# Window frame ornaments (vector, palette driven; drawn above the content, never in its way)
# ---------------------------------------------------------------------------------------------------------

FRAME_INSET = 10          # px ring the ornaments occupy; give framed content at least this much margin


def _diamond(cr: cairo.Context, cx: float, cy: float, r: float) -> None:
    cr.move_to(cx, cy - r)
    cr.line_to(cx + r, cy)
    cr.line_to(cx, cy + r)
    cr.line_to(cx - r, cy)
    cr.close_path()


def draw_frame(cr: cairo.Context, width: float, height: float, *, color: Optional[str] = None,
               accent: Optional[str] = None, strength: float = 1.0) -> None:
    """The "Exile" frame: two hairlines, cut corners carrying a gold diamond and bracket, and an ember pip
    with fading rules at the middle of each long edge. Everything stays inside ``FRAME_INSET`` px of the
    edge; only the corner diamonds reach a little further, inside a 20 px square at each corner."""
    if width < 120 or height < 90:
        return
    gold = hex_to_rgb(color or PALETTE["gold"])
    bright = hex_to_rgb(PALETTE["gold_bright"]) if color is None else gold
    deep = hex_to_rgb(PALETTE["bronze"])
    ember = hex_to_rgb(accent or PALETTE.get("ember", "#b8443b"))
    a = max(0.2, min(1.0, strength))
    o, i, cut, arm = 3.5, 7.5, 9.0, 26.0
    cr.set_line_cap(cairo.LINE_CAP_BUTT)
    cr.set_line_join(cairo.LINE_JOIN_MITER)

    def chamfered(inset: float, c: float) -> None:
        x0, y0, x1, y1 = inset, inset, width - inset, height - inset
        cr.move_to(x0 + c, y0)
        cr.line_to(x1 - c, y0)
        cr.line_to(x1, y0 + c)
        cr.line_to(x1, y1 - c)
        cr.line_to(x1 - c, y1)
        cr.line_to(x0 + c, y1)
        cr.line_to(x0, y1 - c)
        cr.line_to(x0, y0 + c)
        cr.close_path()

    cr.set_line_width(1)
    chamfered(o, cut)
    cr.set_source_rgba(*gold, 0.62 * a)
    cr.stroke()
    chamfered(i, cut - 2)
    cr.set_source_rgba(*deep, 0.50 * a)
    cr.stroke()

    for sx, sy in ((0, 0), (1, 0), (1, 1), (0, 1)):                      # corners
        cx, cy = (o if sx == 0 else width - o), (o if sy == 0 else height - o)
        dx, dy = (1 if sx == 0 else -1), (1 if sy == 0 else -1)
        cr.set_line_width(2)
        cr.set_source_rgba(*bright, 0.95 * a)
        cr.move_to(cx + dx * (cut + arm), cy + dy * 0.5)                 # bracket hugging the outer rule
        cr.line_to(cx + dx * cut, cy + dy * 0.5)
        cr.line_to(cx + dx * 0.5, cy + dy * cut)
        cr.line_to(cx + dx * 0.5, cy + dy * (cut + arm))
        cr.stroke()
        px, py = cx + dx * (cut * 0.5 + 6.5), cy + dy * (cut * 0.5 + 6.5)
        _diamond(cr, px, py, 3.6)
        cr.set_source_rgba(*bright, a)
        cr.fill()
        cr.set_line_width(1)
        cr.set_source_rgba(*gold, 0.7 * a)
        cr.move_to(cx + dx * (cut + arm + 5), cy + dy * 0.5)             # short detached tick
        cr.line_to(cx + dx * (cut + arm + 13), cy + dy * 0.5)
        cr.move_to(cx + dx * 0.5, cy + dy * (cut + arm + 5))
        cr.line_to(cx + dx * 0.5, cy + dy * (cut + arm + 13))
        cr.stroke()

    def pip(px: float, py: float, horizontal: bool) -> None:
        span = 54.0
        for sign in (-1, 1):
            if horizontal:
                grad = cairo.LinearGradient(px + sign * 9, py, px + sign * span, py)
            else:
                grad = cairo.LinearGradient(px, py + sign * 9, px, py + sign * span)
            grad.add_color_stop_rgba(0, *bright, 0.9 * a)
            grad.add_color_stop_rgba(1, *bright, 0)
            cr.set_source(grad)
            cr.set_line_width(2)
            if horizontal:
                cr.move_to(px + sign * 9, py)
                cr.line_to(px + sign * span, py)
            else:
                cr.move_to(px, py + sign * 9)
                cr.line_to(px, py + sign * span)
            cr.stroke()
        _diamond(cr, px, py, 5.2)
        cr.set_source_rgba(0.03, 0.03, 0.03, 1)
        cr.fill_preserve()
        cr.set_source_rgba(*bright, 0.95 * a)
        cr.set_line_width(1)
        cr.stroke()
        _diamond(cr, px, py, 2.6)
        cr.set_source_rgba(*ember, a)
        cr.fill()

    if width >= 420:
        pip(width / 2, o, True)
        pip(width / 2, height - o, True)
    if height >= 420:
        pip(o, height / 2, False)
        pip(width - o, height / 2, False)


class FrameOverlay(Gtk.Overlay):
    """Content with the Exile frame drawn above it. The ornament layer never takes input.

        framed = ui.FrameOverlay(content)        framed.set_frame("exile" | "none", color="#c9a366")
    """

    def __init__(self, child: Optional[Gtk.Widget] = None, *, style: str = "exile") -> None:
        super().__init__()
        self.style, self.color, self.strength = style, None, 1.0
        self._art = Gtk.DrawingArea()
        self._art.set_can_target(False)
        self._art.set_can_focus(False)
        self._art.set_draw_func(self._draw)
        self.add_overlay(self._art)
        if child is not None:
            self.set_child(child)

    def set_frame(self, style: str, color: Optional[str] = None, strength: float = 1.0) -> None:
        self.style, self.color, self.strength = style, color or None, strength
        self._art.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        if self.style == "exile":
            draw_frame(cr, width, height, color=self.color, strength=self.strength)


__all__ = [name for name in dir() if not name.startswith("_") and name not in (
    "annotations", "bisect", "html", "math", "re", "sys", "threading", "traceback", "dataclass", "field",
    "Any", "Callable", "Iterable", "Mapping", "NamedTuple", "Optional", "Sequence", "gi", "cairo",
    "Gdk", "Gio", "GLib", "GObject", "Graphene", "Gsk", "Gtk", "Pango")]
