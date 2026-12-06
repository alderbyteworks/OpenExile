"""Appearance service: themes, text size, window frames, wallpaper / hero banner and dashboard tile layout.

The top half of this module is GTK-free (preferences, colour maths, CSS generation, tile ordering) and is
covered by ``tests/test_theme.py``. The bottom half (``apply`` / ``install`` / ``DashboardAdapter``) imports
GTK lazily and applies the active appearance to the running app through one ``Gtk.CssProvider``.

Preferences live in ``core.storage`` settings under the ``appearance.`` namespace (see ``DEFAULTS``)::

    from core import theme
    prefs = theme.load()                 # Appearance, normalised
    theme.save(prefs.with_changes(theme="ember"))
    theme.install(app)                   # shell start-up: apply saved prefs and follow later changes
    theme.preview(draft)                 # apply without saving (Customize UI live preview)
    theme.ordered_keys(all_keys, prefs.tile_order); prefs.hidden_tiles; theme.hero_banner(prefs)

How themes work: rather than a second hand-written stylesheet per theme, ``restyle_css`` re-emits the app's
own CSS (``core.ui.STYLE`` + dashboard + shell) with every warm accent colour rotated to the theme's accent
hue and every neutral surface re-tinted. Semantic colours (gains/losses, warnings, errors, rarity names,
chart series) are never touched, so meaning survives every theme. Text size works the same way: every
``font-size`` in the app CSS is scaled, artwork sizes are not.
"""
from __future__ import annotations

import colorsys
import json
import re
import sys
import time
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

NAMESPACE = "appearance"
ROOT = Path(__file__).resolve().parent.parent
EXPORT_FORMAT = "poe2mt-appearance"
EXPORT_VERSION = 1

# ---------------------------------------------------------------------------------------------- themes


@dataclass(frozen=True)
class Theme:
    """A colour transform applied to the MultiTool palette.

    ``accent_hue`` (degrees) replaces the hue of warm accent colours (golds, bronzes, warm text);
    ``surface_hue`` re-tints the near-neutral dark surfaces. ``None`` keeps the original hue.
    """

    id: str
    name: str
    description: str
    accent_hue: Optional[float] = None
    accent_sat: float = 1.0
    accent_light: float = 1.0
    surface_hue: Optional[float] = None
    surface_sat: float = 1.0
    surface_sat_add: float = 0.0
    surface_light: float = 1.0

    @property
    def is_identity(self) -> bool:
        return (self.accent_hue is None and self.surface_hue is None and self.accent_sat == 1.0
                and self.accent_light == 1.0 and self.surface_sat == 1.0 and self.surface_sat_add == 0.0
                and self.surface_light == 1.0)


THEMES: dict[str, Theme] = {t.id: t for t in (
    Theme("multitool", "OpenExile", "The default dark bronze, ivory and gold."),
    Theme("ember", "Ember", "Forge-red accents over charred, smouldering surfaces.",
          accent_hue=8, accent_sat=1.05, surface_hue=6, surface_sat=1.0, surface_sat_add=.10),
    Theme("verdigris", "Verdigris", "Aged copper: patina teal on deep slate.",
          accent_hue=166, accent_sat=.78, surface_hue=185, surface_sat=.9, surface_sat_add=.06),
    Theme("frostbound", "Frostbound", "Cold steel blue and silver, like a winter keep.",
          accent_hue=208, accent_sat=.82, surface_hue=214, surface_sat=1.0, surface_sat_add=.08,
          accent_light=1.03),
    Theme("obsidian", "Obsidian", "Neutral graphite and silver with higher contrast.",
          accent_hue=40, accent_sat=.10, accent_light=1.06, surface_hue=0, surface_sat=0.0,
          surface_light=.92),
)}
DEFAULT_THEME = "multitool"

FRAMES: dict[str, tuple[str, str]] = {
    "exile": ("Exile", "Fine double rule, cut corners with gold brackets and ember pips (default)."),
    "mt-style": ("MT Style", "Gilded double rule with a soft inner glow."),
    "glow": ("Glow", "Single coloured line with an adjustable glow."),
    "gilded": ("Gilded", "Heavy engraved bronze bevel."),
    "thin": ("Thin", "A quiet one-pixel hairline."),
    "none": ("None", "No decorative frame."),
}
DEFAULT_FRAME = "exile"

ICON_MODES: dict[str, tuple[str, str]] = {
    "artwork": ("Artwork", "Illustrated emblems on dashboard tiles."),
    "line": ("Line icons", "Compact gold line icons; faster to scan."),
}

TEXT_SCALE_RANGE = (80, 150)
DEFAULT_BANNER = "artwork/citadel.jpg"

DEFAULTS: dict[str, Any] = {
    "theme": DEFAULT_THEME,
    "icon_mode": "artwork",
    "text_scale": 100,
    "frame": DEFAULT_FRAME,
    "frame_color": "",          # "" = the theme's gold
    "frame_thickness": 2,
    "frame_radius": 0,
    "glow_strength": 12,
    "wallpaper": "",            # "" = plain theme background; "artwork/x.jpg" or an absolute path
    "wallpaper_dim": 70,        # percent of theme background laid over the picture
    "banner": DEFAULT_BANNER,
    "tile_order": [],
    "hidden_tiles": [],
}

_HEX = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class Appearance:
    theme: str = DEFAULT_THEME
    icon_mode: str = "artwork"
    text_scale: int = 100
    frame: str = DEFAULT_FRAME
    frame_color: str = ""
    frame_thickness: int = 2
    frame_radius: int = 0
    glow_strength: int = 12
    wallpaper: str = ""
    wallpaper_dim: int = 70
    banner: str = DEFAULT_BANNER
    tile_order: tuple = ()
    hidden_tiles: tuple = ()

    @classmethod
    def from_mapping(cls, data: Optional[Mapping[str, Any]]) -> "Appearance":
        """Build from settings / imported JSON; unknown or invalid values fall back to defaults."""
        data = dict(data or {})

        def num(key: str, low: int, high: int) -> int:
            value = data.get(key, DEFAULTS[key])
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
                value = DEFAULTS[key]
            return int(round(_clamp(float(value), low, high)))

        def text(key: str) -> str:
            value = data.get(key, DEFAULTS[key])
            return value if isinstance(value, str) else DEFAULTS[key]

        def names(key: str) -> tuple:
            value = data.get(key) or ()
            if not isinstance(value, (list, tuple)):
                return ()
            seen: list[str] = []
            for item in value:
                if isinstance(item, str) and item and item not in seen:
                    seen.append(item)
            return tuple(seen)

        theme = text("theme")
        frame = text("frame")
        icon_mode = text("icon_mode")
        color = text("frame_color").strip()
        return cls(
            theme=theme if theme in THEMES else DEFAULT_THEME,
            icon_mode=icon_mode if icon_mode in ICON_MODES else "artwork",
            text_scale=num("text_scale", *TEXT_SCALE_RANGE),
            frame=frame if frame in FRAMES else DEFAULT_FRAME,
            frame_color=color if _HEX.match(color) else "",
            frame_thickness=num("frame_thickness", 0, 8),
            frame_radius=num("frame_radius", 0, 24),
            glow_strength=num("glow_strength", 0, 40),
            wallpaper=text("wallpaper").strip(),
            wallpaper_dim=num("wallpaper_dim", 0, 95),
            banner=text("banner").strip() or DEFAULT_BANNER,
            tile_order=names("tile_order"),
            hidden_tiles=names("hidden_tiles"),
        )

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            out[f.name] = list(value) if isinstance(value, tuple) else value
        return out

    def with_changes(self, **changes: Any) -> "Appearance":
        for key in ("tile_order", "hidden_tiles"):
            if key in changes:
                changes[key] = tuple(changes[key])
        return replace(self, **changes)

    @property
    def theme_spec(self) -> Theme:
        return THEMES.get(self.theme, THEMES[DEFAULT_THEME])

    def differs_from(self, other: "Appearance") -> list[str]:
        return [f.name for f in fields(self) if getattr(self, f.name) != getattr(other, f.name)]


DEFAULT_APPEARANCE = Appearance()

# --------------------------------------------------------------------------------------------- storage


def namespace(settings: Any = None) -> Any:
    """The ``appearance`` settings namespace (defaults registered)."""
    if settings is None:
        from core import storage
        settings = storage.get_settings()
    return settings.namespace(NAMESPACE, DEFAULTS)


def load(settings: Any = None) -> Appearance:
    return Appearance.from_mapping(namespace(settings).as_dict())


def save(prefs: Appearance, settings: Any = None) -> bool:
    """Persist ``prefs`` (one atomic write). False when the file could not be written (value kept in memory)."""
    return namespace(settings).set_many(prefs.to_mapping())


def reset(settings: Any = None) -> bool:
    return namespace(settings).reset()


def export_payload(prefs: Appearance, *, now: Optional[float] = None) -> dict[str, Any]:
    return {"format": EXPORT_FORMAT, "version": EXPORT_VERSION,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now if now is not None else time.time())),
            "appearance": prefs.to_mapping()}


def parse_payload(data: Any) -> Appearance:
    """Validate an exported appearance file (dict, JSON text or bytes). Raises ``ValueError`` with a clear reason."""
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8", "replace")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Not a JSON file ({exc.msg}, line {exc.lineno})") from None
    if not isinstance(data, dict) or data.get("format") != EXPORT_FORMAT:
        raise ValueError("This file is not an OpenExile appearance export")
    version = data.get("version")
    if not isinstance(version, int) or version > EXPORT_VERSION:
        raise ValueError(f"Appearance export version {version!r} is newer than this build understands")
    body = data.get("appearance")
    if not isinstance(body, dict):
        raise ValueError("The export has no appearance section")
    return Appearance.from_mapping(body)

# ------------------------------------------------------------------------------------------ colour maths


def parse_hex(color: str) -> tuple[int, int, int]:
    value = color.strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) != 6:
        raise ValueError(f"bad colour {color!r}")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def to_hex(rgb: Sequence[float]) -> str:
    return "#" + "".join(f"{int(round(_clamp(c, 0, 255))):02x}" for c in rgb[:3])


def transform_rgb(rgb: Sequence[int], theme: Theme) -> tuple[int, int, int]:
    """Map one colour through ``theme``. Warm accents get the accent hue, neutral surfaces the surface tint,
    every other hue (greens, reds, blues: semantic colours) is returned unchanged."""
    r, g, b = (int(c) for c in rgb[:3])
    if theme.is_identity:
        return r, g, b
    h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    deg = h * 360
    if s < .12 or l < .20:                         # neutral / dark surface
        if theme.surface_hue is None and theme.surface_sat == 1 and theme.surface_sat_add == 0 \
                and theme.surface_light == 1:
            return r, g, b
        if theme.surface_hue is not None:
            h = (theme.surface_hue % 360) / 360
        s = _clamp(s * theme.surface_sat + theme.surface_sat_add * (1 - l), 0, 1)
        l = _clamp(l * theme.surface_light, 0, 1)
    elif 12 <= deg <= 62:                          # warm accent: gold, bronze, warm text
        if theme.accent_hue is not None:
            h = ((theme.accent_hue + (deg - 40) * .4) % 360) / 360
        s = _clamp(s * theme.accent_sat, 0, 1)
        l = _clamp(l * theme.accent_light, 0, 1)
    else:
        return r, g, b
    nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
    return int(round(nr * 255)), int(round(ng * 255)), int(round(nb * 255))


def transform_hex(color: str, theme: Theme) -> str:
    return to_hex(transform_rgb(parse_hex(color), theme))


#: Palette keys whose meaning is semantic and that no theme may recolour.
SEMANTIC_KEYS = ("green", "red", "amber", "blue")


def themed_palette(palette: Mapping[str, str], theme: Theme) -> dict[str, str]:
    return {k: (v if k in SEMANTIC_KEYS or not _HEX.match(v) else transform_hex(v, theme))
            for k, v in palette.items()}

# ------------------------------------------------------------------------------------------ CSS rewrite

#: Rules whose selector mentions one of these keep their colours (meaning must survive themes).
SEMANTIC_SELECTOR = re.compile(
    r"warning|error|success|danger|destructive|rarity|mt-up\b|mt-down\b|mt-tier|quest|unique|game-panel")
_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_DEFINE = re.compile(r"@define-color\s+([\w-]+)\s+([^;]+);")
_RULE = re.compile(r"([^{};]+)\{([^{}]*)\}")
_HEX_IN = re.compile(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
_RGBA_IN = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*((?:,\s*[\d.]+\s*)?)\)")
_FONT = re.compile(r"(font-size\s*:\s*)([\d.]+)(px|pt)")
SEMANTIC_DEFINES = tuple(f"mt_{k}" for k in SEMANTIC_KEYS)


def recolor_value(value: str, theme: Theme) -> str:
    value = _HEX_IN.sub(lambda m: transform_hex("#" + m.group(1), theme), value)

    def rgba(m: re.Match) -> str:
        r, g, b = transform_rgb((int(m.group(1)), int(m.group(2)), int(m.group(3))), theme)
        alpha = m.group(4).strip()
        return f"rgba({r},{g},{b}{alpha})" if alpha else f"rgb({r},{g},{b})"

    return _RGBA_IN.sub(rgba, value)


def scale_fonts(value: str, scale: float) -> str:
    def repl(m: re.Match) -> str:
        size = round(float(m.group(2)) * scale, 1)
        return f"{m.group(1)}{size:g}{m.group(3)}"
    return _FONT.sub(repl, value)


def restyle_css(css: str | bytes, theme: Theme, scale: float = 1.0) -> str:
    """Re-emit ``css`` with themed colours and scaled font sizes.

    Identity theme and scale 1 -> ``""``. Identity theme with a scale -> only the ``font-size`` declarations
    (every one of them, so the cascade between rules is preserved). Any other theme -> every rule and every
    ``@define-color``, complete, so that a provider loaded after the original reproduces its cascade exactly.
    """
    if isinstance(css, bytes):
        css = css.decode("utf-8", "replace")
    recolor = not theme.is_identity
    rescale = abs(scale - 1.0) > 1e-6
    if not recolor and not rescale:
        return ""
    css = _COMMENT.sub("", css)
    out: list[str] = []
    if recolor:
        for name, value in _DEFINE.findall(css):
            new = value.strip() if name in SEMANTIC_DEFINES else recolor_value(value.strip(), theme)
            out.append(f"@define-color {name} {new};")
    for selector, body in _RULE.findall(css):
        selector = " ".join(selector.split())
        if not selector or selector.startswith("@"):
            continue
        keep_colours = bool(SEMANTIC_SELECTOR.search(selector))
        decls = []
        for decl in body.split(";"):
            decl = decl.strip()
            if not decl or ":" not in decl:
                continue
            prop = decl.split(":", 1)[0].strip().lower()
            if not recolor and prop != "font-size":
                continue
            if recolor and not keep_colours:
                decl = recolor_value(decl, theme)
            if rescale and prop == "font-size":
                decl = scale_fonts(decl, scale)
            decls.append(decl)
        if decls:
            out.append(f"{selector} {{{';'.join(decls)};}}")
    return "\n".join(out) + ("\n" if out else "")


def _rgba_css(hex_color: str, alpha: float) -> str:
    r, g, b = parse_hex(hex_color)
    return f"rgba({r},{g},{b},{_clamp(alpha, 0, 1):.2f})"


def frame_css(prefs: Appearance, palette: Mapping[str, str], selector: str = "window.mt-framed") -> str:
    """Decorative frame around the main window."""
    if prefs.frame == "none":
        return ""
    color = prefs.frame_color or palette.get("gold", "#d0a96d")
    deep = palette.get("bronze", "#8a6d3f")
    t = prefs.frame_thickness
    radius = prefs.frame_radius
    glow = prefs.glow_strength
    if prefs.frame == "exile":
        # The ornaments are vector art drawn by core.ui.FrameOverlay above the content; the window itself
        # only needs a dark edge for them to sit on.
        return f"{selector} {{border:1px solid rgba(0,0,0,.65);box-shadow:none;border-radius:0;}}\n"
    if prefs.frame == "thin":
        border = f"border:{max(1, min(t, 1))}px solid {palette.get('border_strong', '#63513c')};"
        shadow = "box-shadow:none;"
    elif prefs.frame == "gilded":
        border = f"border:{max(3, t + 2)}px ridge {deep};"
        shadow = f"box-shadow:inset 0 0 0 1px {_rgba_css(color, .55)}, inset 0 0 {glow}px {_rgba_css('#000000', .7)};"
    elif prefs.frame == "glow":
        border = f"border:{max(1, t)}px solid {color};"
        shadow = f"box-shadow:inset 0 0 {glow}px {_rgba_css(color, min(.9, .25 + glow / 60))};"
    else:  # mt-style
        border = f"border:{max(3, t + 2)}px double {color};"
        shadow = (f"box-shadow:inset 0 0 0 1px {_rgba_css(deep, .6)}, "
                  f"inset 0 0 {max(4, glow)}px {_rgba_css(color, .22 + glow / 200)};")
    return f"{selector} {{{border}{shadow}border-radius:{radius}px;}}\n"


def css_url(path: Path) -> str:
    uri = Path(path).resolve().as_uri()
    return 'url("' + uri.replace('"', "%22") + '")'


def wallpaper_css(prefs: Appearance, palette: Mapping[str, str], root: Path = ROOT,
                  selector: str = "window.mt-framed") -> str:
    path = resolve_image(prefs.wallpaper, root)
    if path is None:
        return ""
    veil = _rgba_css(palette.get("bg", "#121416"), prefs.wallpaper_dim / 100)
    return (f"{selector} {{background-color:{palette.get('bg', '#121416')};"
            f"background-image:linear-gradient({veil},{veil}), {css_url(path)};"
            f"background-size:cover;background-position:center;background-repeat:no-repeat;}}\n")


def base_font_css(scale: float, base_points: float = 11.0) -> str:
    if abs(scale - 1.0) < 1e-6:
        return ""
    icon = round(16 * (1 + (scale - 1) * .5))      # sidebar icons follow at half the rate
    return (f"window, popover, tooltip {{font-size:{round(base_points * scale, 1):g}pt;}}\n"
            f".sidebar image, .mt-nav image {{-gtk-icon-size:{icon}px;}}\n")


def build_css(prefs: Appearance, base_css: Iterable[str | bytes] = (), *, palette: Optional[Mapping[str, str]] = None,
              root: Path = ROOT, base_points: float = 11.0) -> str:
    """The complete override stylesheet for ``prefs`` (empty-ish for the defaults)."""
    theme = prefs.theme_spec
    scale = prefs.text_scale / 100
    themed = themed_palette(palette or {}, theme)
    parts = [restyle_css(chunk, theme, scale) for chunk in base_css]
    parts.append(base_font_css(scale, base_points))
    parts.append(wallpaper_css(prefs, themed, root))
    parts.append(frame_css(prefs, themed))
    return "".join(p for p in parts if p)

# ------------------------------------------------------------------------------------------ images


@dataclass(frozen=True)
class ImageChoice:
    value: str      # what is stored in settings ("" for none)
    label: str
    path: Optional[Path]
    kind: str       # "none" | "banner" | "artwork" | "custom"


def _pretty(stem: str) -> str:
    return stem.replace("-", " ").replace("_", " ").strip().title()


def resolve_image(value: str, root: Path = ROOT) -> Optional[Path]:
    """Stored image value -> existing file, or None. Relative values must stay inside ``root``."""
    if not value:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        base = Path(root).resolve()
        candidate = (base / candidate).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
    return candidate if candidate.is_file() else None


def _relative(path: Path, root: Path) -> str:
    return path.resolve().relative_to(Path(root).resolve()).as_posix()


def banner_choices(root: Path = ROOT) -> list[ImageChoice]:
    """Hero-banner pictures: the citadel default, the group banners, then the wide guide artwork."""
    art = Path(root) / "artwork"
    out: list[ImageChoice] = []
    citadel = art / "citadel.jpg"
    if citadel.is_file():
        out.append(ImageChoice(_relative(citadel, root), "Citadel (default)", citadel, "banner"))
    for path in sorted((art / "banners").glob("*.jpg")):
        out.append(ImageChoice(_relative(path, root), _pretty(path.stem), path, "banner"))
    for path in sorted(art.glob("*.jpg")):
        if path.name != "citadel.jpg":
            out.append(ImageChoice(_relative(path, root), _pretty(path.stem), path, "artwork"))
    return out


def wallpaper_choices(root: Path = ROOT) -> list[ImageChoice]:
    """Window wallpapers: none, then every bundled banner / artwork picture."""
    return [ImageChoice("", "None (theme colour)", None, "none")] + banner_choices(root)


def hero_banner(prefs: Optional[Appearance] = None, root: Path = ROOT) -> Path:
    """Dashboard hero picture for ``prefs`` (falls back to the citadel when the choice is missing)."""
    prefs = prefs or load()
    return resolve_image(prefs.banner, root) or Path(root) / DEFAULT_BANNER

# ------------------------------------------------------------------------------------------ tile layout


def ordered_keys(keys: Iterable[str], order: Iterable[str]) -> list[str]:
    """``keys`` arranged by the saved ``order``; keys missing from it keep their natural place after their
    natural predecessor (so a newly installed tool appears next to its neighbours, not at the very end)."""
    natural = list(dict.fromkeys(keys))
    present = set(natural)
    result = [k for k in dict.fromkeys(order) if k in present]
    placed = set(result)
    for index, key in enumerate(natural):
        if key in placed:
            continue
        anchor = next((natural[j] for j in range(index - 1, -1, -1) if natural[j] in placed), None)
        position = result.index(anchor) + 1 if anchor is not None else 0
        result.insert(position, key)
        placed.add(key)
    return result


def visible_keys(keys: Iterable[str], order: Iterable[str], hidden: Iterable[str]) -> list[str]:
    hidden_set = set(hidden)
    return [k for k in ordered_keys(keys, order) if k not in hidden_set]


def move_key(keys: Iterable[str], order: Iterable[str], key: str, delta: int) -> list[str]:
    """Move ``key`` by ``delta`` places within the full ordered list; returns the new full order."""
    full = ordered_keys(keys, order)
    if key not in full:
        return full
    index = full.index(key)
    target = int(_clamp(index + delta, 0, len(full) - 1))
    full.insert(target, full.pop(index))
    return full


def move_key_to(keys: Iterable[str], order: Iterable[str], key: str, target: str) -> list[str]:
    """Drag-and-drop form: put ``key`` where ``target`` is."""
    full = ordered_keys(keys, order)
    if key not in full or target not in full or key == target:
        return full
    destination = full.index(target)
    full.remove(key)
    full.insert(destination, key)
    return full


def compact_order(keys: Iterable[str], order: Iterable[str]) -> list[str]:
    """Stored form of an order: ``[]`` when it equals the natural order."""
    natural = list(dict.fromkeys(keys))
    full = ordered_keys(natural, order)
    return [] if full == natural else full


def layout_is_default(prefs: Appearance, keys: Iterable[str]) -> bool:
    return not prefs.hidden_tiles and not compact_order(keys, prefs.tile_order)

# ======================================================================================== GTK side
# Everything below imports GTK lazily so the module stays importable in tests and worker threads.

_state: dict[str, Any] = {
    "provider": None, "display": None, "app": None, "adapter": None, "unsubscribe": None,
    "active": None, "saved_palette": None, "error": None, "listeners": [], "extra_css": [],
}


def register_css(css: str | bytes) -> None:
    """Add a tool stylesheet to the set that themes recolour and text size rescales (call once per chunk)."""
    chunk = css.encode() if isinstance(css, str) else css
    if chunk not in _state["extra_css"]:
        _state["extra_css"].append(chunk)


def active() -> Appearance:
    """The appearance currently applied (a preview draft while Customize UI previews one)."""
    return _state["active"] or load()


def add_listener(fn: Callable[[Appearance], None]) -> Callable[[], None]:
    """Call ``fn(prefs)`` after every apply (theme previews included). Returns an unsubscribe function."""
    _state["listeners"].append(fn)
    return lambda: fn in _state["listeners"] and _state["listeners"].remove(fn)


def status() -> dict[str, Any]:
    adapter = _state["adapter"]
    return {
        "installed": _state["unsubscribe"] is not None,
        "installed_by": _state.get("installed_by"),
        "css_active": _state["provider"] is not None,
        "dashboard": adapter.report() if adapter else {"attached": False, "problems": ["no dashboard"]},
        "error": _state["error"],
    }


def collect_base_css() -> list[bytes]:
    """The stylesheets the app loaded: core.ui kit, dashboard, and the shell when it is running."""
    chunks: list[bytes] = []
    seen: set[int] = set()
    candidates = []
    for name in ("multitool", "__main__"):
        module = sys.modules.get(name)
        if module is not None and hasattr(module, "MultiTool"):
            candidates.append(module)
            break
    try:
        import dashboard  # noqa: WPS433 - shell module; only its STYLE constant is read
        candidates.append(dashboard)
    except Exception:  # pragma: no cover - dashboard missing in a stripped install
        pass
    try:
        from core import ui
        candidates.append(ui)
    except Exception:  # pragma: no cover
        pass
    for module in candidates:
        style = getattr(module, "STYLE", None)
        if isinstance(style, (bytes, str)) and id(style) not in seen:
            seen.add(id(style))
            chunks.append(style.encode() if isinstance(style, str) else style)
    chunks.extend(_state["extra_css"])
    return chunks


def _base_points() -> float:
    try:
        from gi.repository import Gtk
        name = Gtk.Settings.get_default().get_property("gtk-font-name") or ""
        match = re.search(r"([\d.]+)\s*$", name)
        return float(match.group(1)) if match else 11.0
    except Exception:
        return 11.0


def _apply_palette(theme: Theme) -> dict[str, str]:
    """Theme ``core.ui.PALETTE`` in place so Cairo-drawn widgets follow; returns the themed palette."""
    try:
        from core import ui
    except Exception:
        return themed_palette(DEFAULT_PALETTE, theme)
    if _state["saved_palette"] is None:
        _state["saved_palette"] = dict(ui.PALETTE)
    themed = themed_palette(_state["saved_palette"], theme)
    ui.PALETTE.update(themed)
    return themed


#: Copy of the default kit palette for GTK-free callers (kept in sync with core/ui.py by a test).
DEFAULT_PALETTE: dict[str, str] = {
    "bg": "#0e0f11", "bg_deep": "#08090a", "surface": "#151516", "surface_2": "#1b1b1c",
    "surface_3": "#272624", "border": "#2e2d2b", "border_strong": "#4b463e", "bronze": "#8a6d3f",
    "gold": "#c9a366", "gold_bright": "#f2d7a0", "ivory": "#f1ece2", "text": "#dbd6cb", "muted": "#a99d87",
    "dim": "#7d786e", "green": "#6fcf8e", "red": "#ec6f66", "amber": "#e8b65a", "blue": "#7fb2e5",
    "ember": "#b8443b",
}


def palette_for(prefs: Appearance) -> dict[str, str]:
    """Themed palette for ``prefs`` without touching global state (previews)."""
    return themed_palette(_state["saved_palette"] or DEFAULT_PALETTE, prefs.theme_spec)


def apply(prefs: Optional[Appearance] = None, *, app: Any = None, display: Any = None) -> str:
    """Apply ``prefs`` (default: saved) to the running app. Returns the CSS that was loaded.

    One provider at ``STYLE_PROVIDER_PRIORITY_APPLICATION`` added after the shell's own, so it overrides the
    shell CSS rule for rule while overlay windows (APPLICATION + 1) keep their styling.
    """
    from gi.repository import Gdk, Gtk
    from core import ui

    prefs = prefs or load()
    app = app or _state["app"]
    display = display or _state["display"] or Gdk.Display.get_default()
    _state["error"] = None
    palette = _apply_palette(prefs.theme_spec)
    css = build_css(prefs, collect_base_css(), palette=palette, base_points=_base_points())
    if display is not None:
        old = _state["provider"]
        if old is not None and _state["display"] is not None:
            Gtk.StyleContext.remove_provider_for_display(_state["display"], old)
        provider = ui.load_css(css or "/* default appearance */")
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        _state["provider"], _state["display"] = provider, display
    home = getattr(app, "home", None) if app is not None else None
    if home is not None:
        home.add_css_class("mt-framed")
        dash = getattr(app, "dashboard", None)
        if dash is not None:
            adapter = _state["adapter"]
            if adapter is None or adapter.dashboard is not dash:
                adapter = _state["adapter"] = DashboardAdapter(dash)
            adapter.apply(prefs)
    _state["app"] = app
    _state["active"] = prefs
    for fn in list(_state["listeners"]):
        try:
            fn(prefs)
        except Exception as exc:  # a broken listener must not break theming
            print(f"theme listener failed: {exc!r}", file=sys.stderr)
    return css


def preview(prefs: Appearance) -> str:
    """Apply a draft without saving it (Customize UI live preview)."""
    return apply(prefs)


def apply_saved() -> str:
    return apply(load())


def install(app: Any = None, settings: Any = None, *, source: str = "shell") -> None:
    """Shell hook: apply the saved appearance now and re-apply whenever ``appearance.*`` settings change.
    Idempotent; safe to call from Customize UI too (it does, so the theme is live even before the shell
    adopts the hook)."""
    if app is not None:
        _state["app"] = app
    if _state["unsubscribe"] is None:
        _state["installed_by"] = source
        ns = namespace(settings)

        def reapply() -> bool:
            _state["pending"] = False
            try:
                apply(load(settings))
            except Exception as exc:
                _state["error"] = repr(exc)
            return False

        def changed(*_args: Any) -> None:            # one re-apply per burst (set_many fires per key)
            if _state.get("pending"):
                return
            _state["pending"] = True
            try:
                from gi.repository import GLib
                GLib.idle_add(reapply)
            except Exception:
                reapply()
        _state["unsubscribe"] = ns.subscribe(changed)
    try:
        apply(load(settings), app=app)
    except Exception as exc:
        _state["error"] = repr(exc)
        raise


class DashboardAdapter:
    """Applies tile order / hidden tiles / icon mode / hero banner to a live ``dashboard.Dashboard``.

    Runtime adapter seam: it works on the dashboard's public attributes (``flow``, ``cards``,
    ``library_scroll``) without editing the shell. Every step is guarded; problems are reported by
    ``report()`` and shown in Customize UI. The shell may later read the same prefs natively.
    """

    def __init__(self, dashboard: Any) -> None:
        self.dashboard = dashboard
        self.problems: list[str] = []
        self.prefs = DEFAULT_APPEARANCE
        self.hero: Any = None
        self._installed = False
        self._child_keys: dict[Any, str] = {}

    def report(self) -> dict[str, Any]:
        return {"attached": self._installed, "problems": list(self.problems)}

    def _index(self) -> None:
        self._child_keys = {}
        for key, card in getattr(self.dashboard, "cards", {}).items():
            parent = card.get_parent()
            if parent is not None:
                self._child_keys[parent] = key

    def _install(self) -> None:
        flow = self.dashboard.flow
        self._index()
        flow.set_sort_func(self._sort)
        flow.set_filter_func(self._filter)
        self.hero = self._find_hero()
        self._installed = True

    def _find_hero(self) -> Any:
        from gi.repository import Gtk
        scroll = getattr(self.dashboard, "library_scroll", None)
        stack = [scroll] if scroll is not None else []
        while stack:
            widget = stack.pop()
            if isinstance(widget, Gtk.Picture):
                return widget
            child = widget.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()
        return None

    def _sort(self, a: Any, b: Any, *_: Any) -> int:
        order = self._order
        return order.get(self._child_keys.get(a), 0) - order.get(self._child_keys.get(b), 0)

    def _filter(self, child: Any, *_: Any) -> bool:
        return self._child_keys.get(child) not in self._hidden

    def apply(self, prefs: Appearance) -> None:
        self.problems = []
        self.prefs = prefs
        cards = getattr(self.dashboard, "cards", {})
        keys = list(cards)
        self._order = {k: i for i, k in enumerate(ordered_keys(keys, prefs.tile_order))}
        self._hidden = set(prefs.hidden_tiles)
        try:
            if not self._installed:
                self._install()
            self.dashboard.flow.invalidate_sort()
            self.dashboard.flow.invalidate_filter()
        except Exception as exc:
            self.problems.append(f"tile layout: {exc!r}")
        try:
            self._apply_icons(prefs.icon_mode)
        except Exception as exc:
            self.problems.append(f"icon mode: {exc!r}")
        try:
            if self.hero is not None:
                self.hero.set_filename(str(hero_banner(prefs)))
            else:
                self.problems.append("hero banner: picture not found")
        except Exception as exc:
            self.problems.append(f"hero banner: {exc!r}")

    def _apply_icons(self, mode: str) -> None:
        import dashboard as shell
        for key, card in getattr(self.dashboard, "cards", {}).items():
            body = card.get_child()
            graphic = body.get_first_child() if body is not None else None
            if graphic is None or not hasattr(graphic, "set_draw_func"):
                continue
            if mode == "line":
                graphic.set_draw_func(lambda _a, cr, w, h, k=key: draw_line_plate(cr, w, h, k))
            else:
                graphic.set_draw_func(lambda _a, cr, w, h, k=key: shell.plate(cr, w, h, k))
            graphic.queue_draw()


#: Line insignia the shell's ``radial.PATHS`` lacks (same 2 x 2 design square).
EXTRA_PATHS: dict[str, list] = {
    "quill": [[(-.85, .95), (.55, -.45)], [(.55, -.45), (.95, -.95), (.2, -.75), (-.35, -.2), (-.55, .35),
                                          (-.1, .2), (.4, -.25), (.55, -.45)]],
    "clock": [[(0, -.55), (0, 0), (.42, .3)], [(-.3, -1.15), (.3, -1.15)]],
    "tablet": [[(-.7, -.95), (.7, -.95), (.7, .95), (-.7, .95), (-.7, -.95)], [(-.4, -.55), (.4, -.55)],
               [(-.4, -.15), (.4, -.15)], [(-.4, .25), (.15, .25)]],
    "crystal": [[(0, -1), (.55, -.35), (.35, .95), (-.35, .95), (-.55, -.35), (0, -1)],
                [(-.55, -.35), (.55, -.35)], [(0, -1), (0, .95)]],
}


def draw_line_icon(cr: Any, key: str, x: float, y: float, size: float, rgba: Sequence[float]) -> None:
    """Gold line insignia for a destination (the dashboard's no-artwork drawing, any colour)."""
    import cairo
    from catalog import DESTINATIONS
    from radial import PATHS
    cr.save()
    cr.translate(x, y)
    cr.scale(size * .43, size * .43)
    icon = DESTINATIONS[key].icon if key in DESTINATIONS else "slate"
    cr.set_line_width(.11)
    cr.set_source_rgba(*rgba)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    circle_icons = ("coins", "globe", "lens", "chain", "clock")
    paths = PATHS.get(icon) or EXTRA_PATHS.get(icon) or ([] if icon in circle_icons else PATHS.get("slate", []))
    for path in paths:
        cr.move_to(*path[0])
        for point in path[1:]:
            cr.line_to(*point)
        cr.stroke()
    circles = {"coins": [(-.2, .22, .62), (.25, -.25, .62)], "globe": [(0, 0, .9), (0, 0, .4)],
               "lens": [(-.2, -.2, .64)], "chain": [(-.34, .25, .51), (.34, -.25, .51)],
               "clock": [(0, 0, .92)]}.get(icon, [])
    for cx, cy, r in circles:
        cr.new_sub_path()
        cr.arc(cx, cy, r, 0, 6.2832)
        cr.stroke()
    if icon == "lens":
        cr.move_to(.23, .23)
        cr.line_to(.96, .96)
        cr.stroke()
    cr.restore()


def _rgb01(color: str) -> tuple[float, float, float]:
    r, g, b = parse_hex(color)
    return r / 255, g / 255, b / 255


def draw_line_plate(cr: Any, w: float, h: float, key: str, palette: Optional[Mapping[str, str]] = None) -> None:
    """Tile graphic for icon mode "line": quiet engraved plate with a large line insignia."""
    import math
    import cairo
    try:
        from catalog import available
        ready = available(key)
    except Exception:
        ready = True
    pal = dict(palette or palette_for(_state["active"] or DEFAULT_APPEARANCE))
    cr.set_source_rgb(*_rgb01(pal["surface"]))
    cr.paint()
    cx, cy = w / 2, h * .52
    glow = cairo.RadialGradient(cx, cy, 0, cx, cy, max(w * .55, h * .7))
    glow.add_color_stop_rgba(0, *_rgb01(pal["surface_3"]), .95 if ready else .4)
    glow.add_color_stop_rgba(1, *_rgb01(pal["bg"]), 1)
    cr.set_source(glow)
    cr.paint()
    ring = (*_rgb01(pal["bronze"]), .45 if ready else .25)
    cr.set_source_rgba(*ring)
    cr.set_line_width(.8)
    cr.arc(cx, cy, h * .36, 0, math.tau)
    cr.stroke()
    gold = (*_rgb01(pal["gold"] if ready else pal["dim"]), 1)
    draw_line_icon(cr, key, cx, cy, h * .58, gold)
