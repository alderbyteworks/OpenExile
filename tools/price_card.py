"""Price card: the small market summary shown beside the cursor for a copied item.

Three layers, cheapest first:

* **model** (GTK-free, tested in ``tests/test_price_card.py``): :func:`build_card` turns a copied item
  (text or ``core.item.ParsedItem``) plus the economy engine into a :class:`PriceCard`, or ``None`` when
  no market feed prices the item (rares, most gear) - then no card is shown at all. :func:`card_view`
  flattens a card into a JSON-safe dict of ready-to-draw strings, so every renderer shows the same text.
* **cairo renderer** (:func:`draw_card`, needs only pycairo + Pango): used by the GTK 3 layer-shell helper
  ``game_badge.py``, which cannot import the GTK 4 widget kit, and callable without a display.
* **GTK 4 widget** (:func:`card_widget`, imports ``core.ui`` lazily): the same card from the widget kit
  (``ui.ItemIcon``, orb art, ``ui.Sparkline``) for the X11 overlay panel and the Stash Overlay page.

Nothing here reads the clipboard or the network: the caller hands in the text of ONE explicit read, and
prices come from the engine's stored / bundled snapshots (a bundled snapshot is labelled as such).

This module is not a destination plug-in (it has no ``KEYS``); importing it never loads GTK.
"""
from __future__ import annotations

import io
import math
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Mapping, Optional, Sequence

__all__ = ["PriceCard", "CURRENCIES", "CARD_WIDTH", "DASH", "market_names", "build_card", "card_view",
           "view_for_item", "fmt_amount", "fmt_count", "place_near", "card_height", "draw_card", "render_png",
           "card_widget", "install_css"]

DASH = "—"            # a missing value is never shown as 0
CARD_WIDTH = 280
#: Reference currencies in display order: economy id, column title, coin colour of the placeholder.
CURRENCIES = (("divine", "Divine", "#e7c56b"), ("chaos", "Chaos", "#b8894a"), ("exalted", "Exalted", "#c9a15f"))

#: Categories of a copied item that market feeds may price by name (besides Currency / Gem rarity).
_STACKABLE_CATEGORIES = ("currency", "socketable", "fragment", "gem")
_KIND_NOTES = {"exchange": "exchange rate", "listing": "asking price", "manual": "your own price"}


# ---------------------------------------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class PriceCard:
    """Market summary of one copied item. Money is ``Decimal``; an unknown rate is ``None``, never 0."""
    name: str
    item_id: str
    rarity: str
    quantity: Decimal                       #: stack size from the item text (1 when the item has none)
    category: str                           #: category label of the feed, e.g. "Abyssal Bones"
    kind: str                               #: "exchange" | "listing" | "manual" (never present one as another)
    unit: Mapping[str, Optional[Decimal]]   #: value of ONE item in divine / chaos / exalted
    total: Mapping[str, Optional[Decimal]]  #: value of the whole stack
    change_pct: Optional[float]             #: trend over ``change_days``, None when unknown
    change_days: int
    change_source: str                      #: "history" (own snapshots) | "provider" | ""
    change_quote: str                       #: currency the trend is measured in ("exalted" for the Divine Orb)
    spark: tuple                            #: sparkline points, oldest first; () when unknown
    spark_source: str                       #: "history" | "provider" | "none"
    volume: Optional[Decimal]
    volume_unit: str                        #: "divine" (value traded) | "items" | "listings" | ""
    league: str
    timestamp: float                        #: when the market was observed (epoch seconds)
    provider: str
    bundled: bool                           #: the quote comes from the bundled offline snapshot
    stale: bool
    age: float                              #: seconds between the observation and the engine's clock


def market_names(item: Any) -> list[str]:
    """Names a market feed may list ``item`` under, best first; ``[]`` for items no feed prices by name
    (normal / magic / rare gear, unidentified uniques)."""
    rarity = getattr(item, "rarity", "") or ""
    name, base = getattr(item, "name", None), getattr(item, "base_type", None)
    if rarity == "Unique":
        if not name:
            return []                       # unidentified: the base alone does not identify the unique
        return [f"{name} {base}", name] if base and base != name else [name]
    stackable = (rarity in ("Currency", "Gem") or getattr(item, "stack_size", None) is not None
                 or getattr(item, "category", None) in _STACKABLE_CATEGORIES)
    if not stackable or rarity in ("Rare", "Magic"):
        return []
    out: list[str] = []
    for candidate in (name, base):
        if candidate and candidate not in out:
            out.append(candidate)
    return out


def _category_label(category_id: str) -> str:
    try:
        from core import economy
        return economy.category(category_id).label
    except Exception:  # noqa: BLE001 - manual quotes may carry a free-form category
        return (category_id or "").replace("-", " ").title()


def build_card(source: Any, engine: Any) -> Optional[PriceCard]:
    """Card for a copied item, or ``None`` when ``source`` is not an item or no market feed prices it.

    ``source`` is the copied text or an already parsed item. Reads only what the engine has stored
    (no network). All three currency values go through the engine's own conversion.
    """
    item = source
    if isinstance(source, str):
        from core.item import try_parse_item
        item = try_parse_item(source)
    if item is None or engine is None:
        return None
    unique = (getattr(item, "rarity", "") or "") == "Unique"
    quote = None
    for candidate in market_names(item):
        found = engine.quote(candidate)
        if found is None:
            continue
        if (found.kind == "listing") != unique and found.kind != "manual":
            continue                        # a stackable never takes a unique's listing price, or vice versa
        quote = found
        break
    if quote is None:
        return None
    unit = {cid: engine.price_in(quote.item_id, cid) for cid, _title, _color in CURRENCIES}
    if all(value is None for value in unit.values()):
        return None
    quantity = Decimal(getattr(item, "stack_size", None) or 1)
    total = {cid: (value * quantity if value is not None else None) for cid, value in unit.items()}

    change_pct, change_days, change_source, change_quote = None, 7, "", ""
    change = engine.change(quote.item_id, 7 * 24)
    if change is not None:
        change_pct = float(change.percent)
        change_days = max(1, round((change.timestamp - change.reference_timestamp) / 86400))
        change_source, change_quote = change.source, change.quote
    spark = engine.sparkline(quote.item_id, points=24, hours=7 * 24)
    values = tuple(float(v) for v in spark.values) if spark.source != "none" and len(spark.values) >= 2 else ()
    sample = quote.sample
    return PriceCard(
        name=quote.name or getattr(item, "name", None) or getattr(item, "base_type", "") or "Item",
        item_id=quote.item_id, rarity=getattr(item, "rarity", "") or "", quantity=quantity,
        category=_category_label(quote.category), kind=quote.kind, unit=unit, total=total,
        change_pct=change_pct, change_days=change_days, change_source=change_source, change_quote=change_quote,
        spark=values, spark_source=spark.source if values else "none",
        volume=quote.volume, volume_unit=getattr(sample, "volume_unit", "") or "",
        league=quote.league, timestamp=float(quote.timestamp), provider=quote.provider,
        bundled=bool(quote.bundled), stale=bool(quote.stale), age=float(quote.age))


# ---------------------------------------------------------------------------------------------------------
# Formatting and the renderer-independent view
# ---------------------------------------------------------------------------------------------------------

def _trim(text: str) -> str:
    return text.rstrip("0").rstrip(".") if "." in text else text


def fmt_amount(value: Any) -> str:
    """Compact price: ``None`` -> dash, ``3800`` -> ``3,800``, ``152340`` -> ``152k``, ``17.53`` -> ``17.5``,
    ``0.002571`` -> ``0.0026``. A real value never rounds to ``0``."""
    if value is None:
        return DASH
    number = float(value)
    if not math.isfinite(number):
        return DASH
    size = abs(number)
    if size == 0:
        return "0"
    if size >= 1e6:
        return _trim(f"{number / 1e6:.2f}") + "M"
    if size >= 1e5:
        return f"{number / 1e3:.0f}k"
    if size >= 100:
        return f"{number:,.0f}"
    if size >= 10:
        return _trim(f"{number:.1f}")
    if size >= 1:
        return _trim(f"{number:.2f}")
    digits = min(8, 1 - int(math.floor(math.log10(size))))     # two significant digits
    return _trim(f"{number:.{digits}f}")


def fmt_count(value: Any) -> str:
    """Volume figure: whole numbers with separators, small fractions with two significant digits."""
    if value is None:
        return DASH
    number = float(value)
    return f"{number:,.0f}" if abs(number) >= 100 else fmt_amount(number)


def _volume_text(volume: Any, unit: str) -> str:
    if volume is None:
        return ""
    if unit == "listings":
        return f"Listings: {fmt_count(volume)}"
    suffix = {"divine": " div traded", "items": " items"}.get(unit, "")
    return f"Volume: {fmt_count(volume)}{suffix}"


def _age_text(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"


def _quantity_text(quantity: Decimal) -> str:
    return f"{quantity:,.0f}" if quantity == quantity.to_integral_value() else _trim(f"{quantity:.2f}")


def card_view(card: PriceCard, icons: Optional[Callable[[str], Any]] = None) -> dict:
    """JSON-safe description of the card: every string is final, so the GTK 4 widget and the cairo
    renderer of the layer-shell helper show the same thing. ``icons(key)`` may return a local image
    path (``core.icons.default_store().cached``); the view never triggers a download."""
    def icon(*keys: str) -> Optional[str]:
        if icons is None:
            return None
        for key in keys:
            try:
                path = icons(key) if key else None
            except Exception:  # noqa: BLE001 - art is optional
                path = None
            if path:
                return str(path)
        return None

    stacked = card.quantity != 1
    rows = []
    if stacked:
        rows.append({"label": "stack", "values": [fmt_amount(card.total[cid]) for cid, _t, _c in CURRENCIES]})
    rows.append({"label": "each" if stacked else "", "values": [fmt_amount(card.unit[cid]) for cid, _t, _c in CURRENCIES]})

    change = None
    if card.change_pct is not None:
        pct = card.change_pct
        direction = 0 if abs(pct) < 0.05 else (1 if pct > 0 else -1)
        text = "0.0%" if direction == 0 else f"{pct:+.2f}%" if abs(pct) < 10 else f"{pct:+.1f}%"
        titles = {cid: title for cid, title, _color in CURRENCIES}
        notes = [{"provider": "provider trend", "history": "own history"}.get(card.change_source, ""),
                 # the Divine Orb itself is tracked against Exalted: say so instead of implying Divine
                 f"vs {titles.get(card.change_quote, card.change_quote)}" if card.change_quote not in ("", "divine") else ""]
        change = {"label": f"{card.change_days}d", "text": text, "direction": direction,
                  "note": " · ".join(note for note in notes if note)}

    stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime(card.timestamp)) + " UTC"
    if card.bundled:
        source = f"bundled snapshot · {card.provider}"
    else:
        source = f"{card.provider} · {_age_text(card.age)}" + (" · stale" if card.stale else "")
    note = _KIND_NOTES.get(card.kind, card.kind)
    return {
        "v": 1,
        "name": card.name,
        "rarity": card.rarity,
        "quantity": f"×{_quantity_text(card.quantity)}" if stacked else "",
        "subtitle": " · ".join(part for part in (card.category, note) if part),
        "columns": [{"id": cid, "title": title, "color": color, "icon": icon(cid)} for cid, title, color in CURRENCIES],
        "rows": rows,
        "change": change,
        "spark": [round(float(v), 4) for v in card.spark],
        "volume": _volume_text(card.volume, card.volume_unit),
        "footer": [f"{card.league} · {stamp}", source],
        "warn": bool(card.bundled or card.stale),
        "icon_key": card.item_id,
        "icon": icon(card.item_id, card.name),
    }


def view_for_item(source: Any, engine: Any = None, *, icons: Any = True) -> Optional[dict]:
    """``card_view(build_card(...))`` with the shared engine and icon cache. Blocking (opens the economy
    store on first use): call it from a worker thread. ``None`` = show no card."""
    if isinstance(source, str):
        from core.item import try_parse_item
        source = try_parse_item(source)
    if source is None or not market_names(source):
        return None                         # rares and other gear: answer without opening the economy store
    if engine is None:
        from core import economy
        engine = economy.get_engine()
    card = build_card(source, engine)
    if card is None:
        return None
    lookup = None
    if icons is True:
        try:
            from core import icons as icon_store
            lookup = icon_store.default_store().cached
        except Exception:  # noqa: BLE001
            lookup = None
    elif callable(icons):
        lookup = icons
    return card_view(card, lookup)


def place_near(px: float, py: float, width: float, height: float, screen_w: float, screen_h: float,
               gap: int = 14) -> tuple[int, int]:
    """Top-left corner for a ``width`` x ``height`` popup beside the pointer ``(px, py)``: below-right by
    default, flipped to the other side of the pointer where it would leave the screen, always on screen."""
    x = px + gap
    if x + width > screen_w:
        x = px - gap - width
    y = py + gap
    if y + height > screen_h:
        y = py - gap - height
    x = max(0, min(x, screen_w - width))
    y = max(0, min(y, screen_h - height))
    return int(x), int(y)


# ---------------------------------------------------------------------------------------------------------
# Cairo renderer (GTK 3 layer-shell helper; no display needed)
# ---------------------------------------------------------------------------------------------------------

_COLORS = {
    "panel_top": "#151516", "panel_bottom": "#0e0f11", "gold": "#c9a366", "gold_bright": "#f2d7a0",
    "text": "#dbd6cb", "caption": "#c6baa8", "muted": "#a99d87", "dim": "#7d786e", "green": "#6fcf8e",
    "red": "#ec6f66", "amber": "#e8b65a",
}
_PAD_X, _PAD_TOP, _PAD_BOTTOM = 12, 11, 10
PAD_X, PAD_BOTTOM = _PAD_X, _PAD_BOTTOM      # for callers that lay a widget over the reserved area
_ICON = 30
_ORB = 14
_LABEL_COL = 38           # width of the "stack" / "each" row-label column


def _rgb(color: str) -> tuple[float, float, float]:
    color = _COLORS.get(color, color).lstrip("#")
    return tuple(int(color[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _sections(view: Mapping[str, Any]) -> list[tuple[str, int]]:
    """Vertical layout of the card: ``(section, height)`` in drawing order (shared by measuring and drawing)."""
    out = [("header", _ICON + 2), ("gap", 8), ("rule", 1), ("gap", 8), ("columns", 16)]
    rows = view.get("rows") or []
    for index, _row in enumerate(rows):
        out.append((f"row{index}", 19 if index == 0 else 16))
    out.append(("gap", 7))
    if view.get("change"):
        out.append(("change", 17))
    if len(view.get("spark") or ()) >= 2:
        out += [("spark", 40), ("gap", 5)]
    if view.get("volume"):
        out.append(("volume", 16))
    out.append(("gap", 4))
    out += [(f"footer{index}", 13) for index, _line in enumerate(view.get("footer") or [])]
    return out


def card_height(view: Mapping[str, Any], extra: int = 0) -> int:
    """Height in logical pixels of the card :func:`draw_card` paints. ``extra`` reserves room inside the
    frame, under the footer, for a widget the caller lays over the card (the Search market button)."""
    return _PAD_TOP + sum(height for _name, height in _sections(view)) + _PAD_BOTTOM + max(0, int(extra))


def _pango():
    import gi
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo
    return Pango, PangoCairo


def _text(cr: Any, text: str, x: float, y: float, *, size: float, color: str = "text", bold: bool = False,
          width: Optional[float] = None, align: str = "left", row: float = 0.0) -> float:
    """Draw one line of text with its top at ``y`` (vertically centred in ``row`` when given). ``width``
    ellipsises; ``align`` "right" / "center" positions the text relative to ``x``. Returns its width."""
    Pango, PangoCairo = _pango()
    layout = PangoCairo.create_layout(cr)
    font = Pango.FontDescription()
    font.set_family("sans")
    font.set_absolute_size(size * Pango.SCALE)
    font.set_weight(Pango.Weight.BOLD if bold else Pango.Weight.NORMAL)
    layout.set_font_description(font)
    layout.set_text(str(text), -1)
    if width is not None:
        layout.set_width(int(max(1, width) * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
    text_w, text_h = layout.get_pixel_size()
    if align == "right":
        x -= text_w
    elif align == "center":
        x -= text_w / 2
    if row:
        y += (row - text_h) / 2
    cr.set_source_rgb(*_rgb(color))
    cr.move_to(round(x), round(y))
    PangoCairo.show_layout(cr, layout)
    return text_w


def load_icon(path: Any, size: int, scale: int = 1) -> Any:
    """Cairo surface of an image file scaled to ``size`` logical pixels, or None. Uses GdkPixbuf (no GTK),
    so PNG, JPEG and WebP art from the icon cache all load."""
    if not path:
        return None
    try:
        import cairo
        import gi
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf
        pixels = max(1, int(size * scale))
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), pixels, pixels, True)
        ok, data = pixbuf.save_to_bufferv("png", [], [])
        if not ok:
            return None
        surface = cairo.ImageSurface.create_from_png(io.BytesIO(bytes(data)))
        surface.set_device_scale(scale, scale)
        return surface
    except Exception:  # noqa: BLE001 - missing file / loader: the placeholder is drawn instead
        return None


def _paint_icon(cr: Any, surface: Any, x: float, y: float, size: float) -> None:
    sx, _sy = surface.get_device_scale()
    width, height = surface.get_width() / sx, surface.get_height() / sx
    cr.set_source_surface(surface, x + (size - width) / 2, y + (size - height) / 2)
    cr.paint()


def _coin(cr: Any, x: float, y: float, size: float, color: str) -> None:
    """Placeholder orb when the art is not cached: a small struck coin in the currency's colour."""
    import cairo
    r, g, b = _rgb(color)
    radius = size / 2 - 0.5
    cx, cy = x + size / 2, y + size / 2
    gradient = cairo.RadialGradient(cx - size * 0.12, cy - size * 0.18, 0, cx, cy, radius)
    gradient.add_color_stop_rgb(0, min(1, r * 1.25 + .1), min(1, g * 1.25 + .1), min(1, b * 1.25 + .1))
    gradient.add_color_stop_rgb(1, r * 0.55, g * 0.55, b * 0.55)
    cr.new_sub_path()
    cr.arc(cx, cy, radius, 0, math.tau)
    cr.set_source(gradient)
    cr.fill_preserve()
    cr.set_source_rgba(0, 0, 0, 0.55)
    cr.set_line_width(1)
    cr.stroke()


def _slot(cr: Any, x: float, y: float, size: float, letter: str) -> None:
    """Placeholder for an item picture that is not cached: a quiet slot with the item's initial."""
    r, g, b = _rgb("#605b52")
    _round_rect(cr, x + 1, y + 1, size - 2, size - 2, size * 0.16)
    cr.set_source_rgba(r, g, b, 0.16)
    cr.fill_preserve()
    cr.set_source_rgba(r, g, b, 0.55)
    cr.set_line_width(1)
    cr.stroke()
    if letter:
        _text(cr, letter, x + size / 2, y, size=size * 0.46, color="#8d877b", bold=True, align="center", row=size)


def _round_rect(cr: Any, x: float, y: float, w: float, h: float, radius: float) -> None:
    radius = max(0.0, min(radius, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - radius, y + radius, radius, -math.pi / 2, 0)
    cr.arc(x + w - radius, y + h - radius, radius, 0, math.pi / 2)
    cr.arc(x + radius, y + h - radius, radius, math.pi / 2, math.pi)
    cr.arc(x + radius, y + radius, radius, math.pi, 1.5 * math.pi)
    cr.close_path()


def _spark(cr: Any, x: float, y: float, width: float, height: float, values: Sequence[float]) -> None:
    import cairo
    low, high = min(values), max(values)
    span = (high - low) or 1.0
    pad = 3.0
    step = (width - 2 * pad) / (len(values) - 1)
    points = [(x + pad + index * step,
               y + height - pad - ((value - low) / span if high > low else 0.5) * (height - 2 * pad))
              for index, value in enumerate(values)]
    r, g, b = _rgb("gold")
    cr.move_to(points[0][0], y + height)
    for point in points:
        cr.line_to(*point)
    cr.line_to(points[-1][0], y + height)
    cr.close_path()
    gradient = cairo.LinearGradient(0, y, 0, y + height)
    gradient.add_color_stop_rgba(0, r, g, b, 0.22)
    gradient.add_color_stop_rgba(1, r, g, b, 0.0)
    cr.set_source(gradient)
    cr.fill()
    cr.set_source_rgb(r, g, b)
    cr.set_line_width(1.5)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.move_to(*points[0])
    for point in points[1:]:
        cr.line_to(*point)
    cr.stroke()
    cr.new_sub_path()
    cr.arc(points[-1][0], points[-1][1], 2.2, 0, math.tau)
    cr.fill()


def draw_card(cr: Any, view: Mapping[str, Any], width: float = CARD_WIDTH, *, scale: int = 1, extra: int = 0,
              icon_loader: Optional[Callable[[Any, int, int], Any]] = load_icon) -> int:
    """Paint the card at the origin of ``cr``, ``width`` logical pixels wide; returns its height
    (including ``extra``, see :func:`card_height`). Pure cairo + Pango: works on an ``ImageSurface``
    without any display."""
    import cairo
    height = card_height(view, extra)
    load = icon_loader or (lambda _path, _size, _scale: None)

    # panel: neutral obsidian with a thin gold outline
    _round_rect(cr, 0.5, 0.5, width - 1, height - 1, 4)
    gradient = cairo.LinearGradient(0, 0, 0, height)
    gradient.add_color_stop_rgba(0, *_rgb("panel_top"), 0.97)
    gradient.add_color_stop_rgba(1, *_rgb("panel_bottom"), 0.97)
    cr.set_source(gradient)
    cr.fill_preserve()
    cr.set_source_rgb(*_rgb("gold"))
    cr.set_line_width(1)
    cr.stroke()

    inner = width - 2 * _PAD_X
    rows = view.get("rows") or []
    labelled = any(row.get("label") for row in rows)
    columns = view.get("columns") or []
    col_x = _PAD_X + (_LABEL_COL if labelled else 0)
    col_w = (inner - (_LABEL_COL if labelled else 0)) / max(1, len(columns))
    y = float(_PAD_TOP)
    for name, block in _sections(view):
        if name == "header":
            surface = load(view.get("icon"), _ICON, scale)
            if surface is not None:
                _paint_icon(cr, surface, _PAD_X, y + 1, _ICON)
            else:
                _slot(cr, _PAD_X, y + 1, _ICON, str(view.get("name") or "")[:1].upper())
            text_x = _PAD_X + _ICON + 9
            quantity = view.get("quantity") or ""
            qty_w = _text(cr, quantity, width - _PAD_X, y, size=12.5, color="gold", bold=True, align="right",
                          row=17) if quantity else 0
            name_w = width - _PAD_X - text_x - (qty_w + 8 if qty_w else 0)
            _text(cr, view.get("name") or "", text_x, y, size=13.5, color="gold_bright", bold=True, width=name_w,
                  row=17)
            _text(cr, view.get("subtitle") or "", text_x, y + 17, size=10.5, color="muted",
                  width=width - _PAD_X - text_x, row=14)
        elif name == "rule":
            cr.set_source_rgba(*_rgb("gold"), 0.28)
            cr.rectangle(_PAD_X, y, inner, 1)
            cr.fill()
        elif name == "columns":
            for index, column in enumerate(columns):
                x = col_x + index * col_w
                surface = load(column.get("icon"), _ORB, scale)
                if surface is not None:
                    _paint_icon(cr, surface, x, y + 1, _ORB)
                else:
                    _coin(cr, x, y + 1, _ORB, column.get("color") or "#a08a63")
                _text(cr, column.get("title") or "", x + _ORB + 4, y, size=10.5, color="muted", row=block)
        elif name.startswith("row"):
            row = rows[int(name[3:])]
            main = name == "row0"
            if row.get("label"):
                _text(cr, row["label"], _PAD_X, y, size=10, color="muted", row=block)
            for index, value in enumerate(row.get("values") or []):
                _text(cr, value, col_x + index * col_w, y, size=13 if main else 11.5,
                      color="gold_bright" if main else "caption", bold=main, width=col_w - 4, row=block)
        elif name == "change":
            change = view["change"]
            used = _text(cr, change.get("label") or "", _PAD_X, y, size=11, color="muted", row=block)
            color = {1: "green", -1: "red"}.get(change.get("direction"), "muted")
            _text(cr, change.get("text") or "", _PAD_X + used + 6, y, size=12, color=color, bold=True, row=block)
            if change.get("note"):
                _text(cr, change["note"], width - _PAD_X, y, size=10, color="dim", align="right", row=block)
        elif name == "spark":
            _spark(cr, _PAD_X, y, inner, block, [float(v) for v in view["spark"]])
        elif name == "volume":
            _text(cr, view["volume"], _PAD_X, y, size=11, color="gold", width=inner, row=block)
        elif name.startswith("footer"):
            index = int(name[6:])
            warn = bool(view.get("warn")) and index == len(view["footer"]) - 1
            _text(cr, view["footer"][index], _PAD_X, y, size=10, color="amber" if warn else "dim", width=inner,
                  row=block)
        y += block
    return height


def render_png(view: Mapping[str, Any], path: Any, *, width: int = CARD_WIDTH, scale: int = 1,
               margin: int = 0, backdrop: Optional[str] = None, extra: int = 0) -> tuple[int, int]:
    """Draw the cairo card into a PNG (no display needed). Returns the image size in pixels."""
    import cairo
    height = card_height(view, extra)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, (width + 2 * margin) * scale, (height + 2 * margin) * scale)
    cr = cairo.Context(surface)
    cr.scale(scale, scale)
    if backdrop:
        cr.set_source_rgb(*_rgb(backdrop))
        cr.paint()
    cr.translate(margin, margin)
    draw_card(cr, view, width, scale=scale, extra=extra)
    surface.write_to_png(str(path))
    return surface.get_width(), surface.get_height()


# ---------------------------------------------------------------------------------------------------------
# GTK 4 widget (imported lazily: this module must stay importable from the GTK 3 helper)
# ---------------------------------------------------------------------------------------------------------

CSS = """
.pc-card {background-image:linear-gradient(to bottom, rgba(21,21,22,.97), rgba(14,15,17,.97));
  border:1px solid #c9a366; border-radius:4px; padding:11px 12px 10px 12px; color:#dbd6cb;}
.pc-card.pc-flat {background-image:none; border:none; border-radius:0; padding:0;}
.pc-name {font-size:13.5px; font-weight:700; color:#f2d7a0;}
.pc-qty {font-size:12.5px; font-weight:700; color:#c9a366;}
.pc-sub {font-size:10.5px; color:#a99d87;}
.pc-rule {background-color:rgba(201,163,102,.28); min-height:1px;}
.pc-col {font-size:10.5px; color:#a99d87;}
.pc-rowlabel {font-size:10px; color:#a99d87;}
.pc-value {font-size:13px; font-weight:700; color:#f2d7a0; font-feature-settings:"tnum";}
.pc-each {font-size:11.5px; font-weight:400; color:#c6baa8; font-feature-settings:"tnum";}
.pc-change-label {font-size:11px; color:#a99d87;}
.pc-change {font-size:12px; font-weight:700;}
.pc-up {color:#6fcf8e;} .pc-down {color:#ec6f66;} .pc-flat-trend {color:#a99d87;}
.pc-note {font-size:10px; color:#7d786e;}
.pc-volume {font-size:11px; color:#c9a366;}
.pc-footer {font-size:10px; color:#7d786e;}
.pc-footer.pc-warn {color:#e8b65a;}
button.pc-action {margin-top:6px; min-height:0; padding:5px 9px; font-size:11.5px; font-weight:600;
  color:#f2d7a0; background-image:none; background-color:#1b1b1c; border:1px solid #8a6d3f; border-radius:3px;
  box-shadow:none; text-shadow:none;}
button.pc-action:hover {background-color:#272624; border-color:#c9a366;}
label.pc-hint {color:#dbd6cb; font-size:12px; padding:4px 6px;}
window.poe-overlay.pc-panel .poe-overlay-body {background-color:transparent; border:none; border-radius:0;
  padding:0; box-shadow:none;}
"""

_css_displays: list = []


def install_css(display: Any = None) -> None:
    """Load the card's own stylesheet for ``display`` once. The card does not rely on the app stylesheet,
    because the in-game panel lives on the game's X display where only overlay CSS is installed."""
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, Gtk
    display = display or Gdk.Display.get_default()
    if display is None or display in _css_displays:
        return
    provider = Gtk.CssProvider()
    if hasattr(provider, "load_from_string"):
        provider.load_from_string(CSS)
    else:  # pragma: no cover - GTK < 4.12
        provider.load_from_data(CSS.encode("utf-8"))
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 10)
    _css_displays.append(display)


def card_widget(view: Mapping[str, Any], action: Any = None, *, framed: bool = True,
                width: int = CARD_WIDTH, display: Any = None) -> Any:
    """GTK 4 card for ``view`` (see :func:`card_view`). ``action`` is an optional widget placed under the
    footer (the in-game "Search market" button). ``framed=False`` drops the panel background and gold
    outline for embedding inside another card."""
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk, Pango
    from core import ui

    install_css(display)

    def text(value: Any, css: str, **props: Any) -> Any:
        label = Gtk.Label(label=str(value or ""), xalign=0, **props)
        for name in css.split():
            label.add_css_class(name)
        return label

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    root.add_css_class("pc-card")
    if not framed:
        root.add_css_class("pc-flat")
    root.set_size_request(width, -1)
    root.set_halign(Gtk.Align.START)
    root.set_valign(Gtk.Align.START)

    header = Gtk.Box(spacing=9)
    header.append(ui.ItemIcon(view.get("icon_key"), _ICON, fallback=view.get("name")))
    titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, hexpand=True, valign=Gtk.Align.CENTER)
    top = Gtk.Box(spacing=8)
    name = text(view.get("name"), "pc-name", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
    name.set_tooltip_text(view.get("name") or None)
    top.append(name)
    if view.get("quantity"):
        top.append(text(view["quantity"], "pc-qty"))
    titles.append(top)
    titles.append(text(view.get("subtitle"), "pc-sub", ellipsize=Pango.EllipsizeMode.END))
    header.append(titles)
    root.append(header)

    rule = Gtk.Box(margin_top=8, margin_bottom=8)
    rule.add_css_class("pc-rule")
    root.append(rule)

    rows = view.get("rows") or []
    columns = view.get("columns") or []
    labelled = any(row.get("label") for row in rows)
    inner = width - (2 * _PAD_X + 2 if framed else 0)
    column_width = int((inner - (_LABEL_COL if labelled else 0)) / max(1, len(columns)))
    grid = Gtk.Grid(column_spacing=0, row_spacing=2)
    first = 1 if labelled else 0
    for index, column in enumerate(columns):
        head = Gtk.Box(spacing=4)
        head.set_size_request(column_width, -1)
        head.append(ui.ItemIcon(column.get("id"), _ORB, placeholder="coin", letter="",
                                color=column.get("color") or "#a08a63"))
        head.append(text(column.get("title"), "pc-col"))
        grid.attach(head, first + index, 0, 1, 1)
    for number, row in enumerate(rows):
        if labelled:
            row_label = text(row.get("label"), "pc-rowlabel")
            row_label.set_size_request(_LABEL_COL, -1)
            grid.attach(row_label, 0, number + 1, 1, 1)
        for index, value in enumerate(row.get("values") or []):
            cell = text(value, "pc-value" if number == 0 else "pc-value pc-each",
                        ellipsize=Pango.EllipsizeMode.END, max_width_chars=1)
            cell.set_tooltip_text(value)
            grid.attach(cell, first + index, number + 1, 1, 1)
    root.append(grid)

    change = view.get("change")
    if change:
        line = Gtk.Box(spacing=6, margin_top=7)
        line.append(text(change.get("label"), "pc-change-label"))
        css = {1: "pc-up", -1: "pc-down"}.get(change.get("direction"), "pc-flat-trend")
        line.append(text(change.get("text"), f"pc-change {css}"))
        line.append(Gtk.Box(hexpand=True))
        if change.get("note"):
            line.append(text(change["note"], "pc-note"))
        root.append(line)
    spark = view.get("spark") or []
    if len(spark) >= 2:
        chart = ui.Sparkline(spark, width=inner, height=40, color="gold")
        chart.set_margin_top(0 if change else 7)
        chart.set_hexpand(True)
        root.append(chart)
    if view.get("volume"):
        root.append(text(view["volume"], "pc-volume", margin_top=5, ellipsize=Pango.EllipsizeMode.END))
    footer = view.get("footer") or []
    for index, line_text in enumerate(footer):
        css = "pc-footer pc-warn" if view.get("warn") and index == len(footer) - 1 else "pc-footer"
        root.append(text(line_text, css, margin_top=4 if index == 0 else 0, ellipsize=Pango.EllipsizeMode.END))
    if action is not None:
        action.add_css_class("pc-action")
        caption = action.get_child() if hasattr(action, "get_child") else None
        if isinstance(caption, Gtk.Label):             # a long item name must not widen the card
            caption.set_ellipsize(Pango.EllipsizeMode.END)
            caption.set_max_width_chars(12)            # natural width no longer follows the text
        root.append(action)
    return root
