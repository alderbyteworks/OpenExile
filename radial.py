"""Paint dashboard insignia and the transparent, two-ring selection wheel.

The wheel follows the saved ``catalog.WheelLayout``: any number of sectors per ring, either ring may be
empty, and sector art / labels scale with the sector size. Sector indices are ``layout.sectors`` indices
(outer ring, inner ring, Home), the same convention as ``core.overlay.sector_at`` (twelve o'clock,
clockwise). GTK-free apart from Cairo, so the GTK 3 Wayland helper can import it too.
"""
import math
from functools import lru_cache
from pathlib import Path
import cairo
from catalog import DESTINATIONS, WheelLayout, art_path, available, default_wheel_layout, title
from catalog import BUILDERS, OUTER, SECTORS  # noqa: F401 - default layout, kept for older importers

ROOT = Path(__file__).resolve().parent / "artwork"
GOLD = (.85, .67, .39, 1)
IVORY = (.98, .91, .77, 1)
ASH = (.64, .63, .60, 1)
CENTRE = .19          # Home disc radius (fraction of the wheel radius)


def rings(layout):
    """[(keys, inner_radius, outer_radius, index_offset)] for the layout's non-empty rings."""
    outer, inner = tuple(layout.outer), tuple(layout.inner)
    if outer and inner:
        return [(outer, .51, 1.0, 0), (inner, .23, .49, len(outer))]
    if outer:
        return [(outer, .23, 1.0, 0)]
    if inner:
        return [(inner, .23, 1.0, 0)]
    return []


def hit(x, y, width, height, layout=None):
    """Sector index under (x, y), or None outside the wheel / in a gap."""
    layout = layout or default_wheel_layout()
    dx, dy = x - width / 2, y - height / 2
    radius = math.hypot(dx, dy) / (min(width, height) * .48)
    turn = (math.atan2(dx, -dy) % math.tau) / math.tau
    if radius <= CENTRE:
        return layout.home_index
    for keys, r0, r1, offset in rings(layout):
        if r0 <= radius <= r1:
            return offset + min(int(turn * len(keys)), len(keys) - 1)
    return None


def sector_metrics(count, r0, r1):
    """Emblem size, label size and label radius for ``count`` sectors in the ring r0..r1."""
    count = max(1, count)
    mid = (r0 + r1) / 2
    arc = mid * math.tau / count                  # chord-ish width of one sector at mid radius
    thickness = r1 - r0
    emblem_size = min(.096, arc * .55, thickness * .42)
    text_size = max(.012, min(.026, arc * .16))
    distance = r0 + thickness * (.58 if r1 >= .99 else .5)
    return emblem_size, text_size, distance, arc


@lru_cache(maxsize=None)
def illustration(key):
    path = art_path(key) if key in DESTINATIONS else None
    return cairo.ImageSurface.create_from_png(str(path)) if path else None


def text(cr, value, x, y, size, color, family="Liberation Serif", max_width=None):
    cr.select_font_face(family, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(size)
    bounds = cr.text_extents(value)
    if max_width and bounds.width > max_width:
        cr.set_font_size(size * max_width / bounds.width)
        bounds = cr.text_extents(value)
    cr.set_source_rgba(*color)
    cr.move_to(x - bounds.width / 2 - bounds.x_bearing, y - bounds.height / 2 - bounds.y_bearing)
    cr.show_text(value)
    cr.new_path()


def ring(cr, x, y, r, color, width):
    cr.new_path()
    cr.arc(x, y, r, 0, math.tau)
    cr.set_source_rgba(*color)
    cr.set_line_width(width)
    cr.stroke()


# Paths in a 2 × 2 design square keep roadmap symbols crisp even at wheel size.
PATHS = {
    'chart': [[(-1, .8), (-1, -.85)], [(-1, .8), (1, .8)], [(-.8, .45), (-.28, -.1), (.1, .15), (.95, -.8)]],
    'hammer': [[(-.8, .88), (.36, -.32), (.65, -.05), (.95, -.4), (.15, -1), (-.25, -.6), (.06, -.38), (-.97, .68), (-.8, .88)]],
    'filter': [[(-1, -.8), (1, -.8), (.23, .12), (.23, .85), (-.2, .62), (-.2, .12), (-1, -.8)]],
    'shield': [[(-.85, -.7), (0, -.98), (.85, -.7), (.75, .2), (0, .95), (-.75, .2), (-.85, -.7)]],
    'gem': [[(0, -1), (.8, 0), (0, 1), (-.8, 0), (0, -1)], [(-.8, 0), (.8, 0)]],
    'star': [[(0, -1), (.3, -.28), (1, -.28), (.45, .17), (.64, .91), (0, .48), (-.64, .91), (-.45, .17), (-1, -.28), (-.3, -.28), (0, -1)]],
    'flask': [[(-.36, -.9), (.36, -.9), (.25, -.78), (.25, -.3), (.83, .62), (.6, .88), (-.6, .88), (-.83, .62), (-.25, -.3), (-.25, -.78), (-.36, -.9)], [(-.54, .3), (.54, .3)]],
    'grid': [[(-1, -.7), (1, -.7), (1, .7), (-1, .7), (-1, -.7)], [(-.33, -.7), (-.33, .7)], [(.33, -.7), (.33, .7)], [(-1, 0), (1, 0)]],
    'arrow': [[(-.8, .15), (0, -.85), (.8, .15), (.32, .15), (.32, .85), (-.32, .85), (-.32, .15), (-.8, .15)]],
    'crown': [[(-.95, -.5), (-.45, -.05), (0, -.9), (.45, -.05), (.95, -.5), (.72, .62), (-.72, .62), (-.95, -.5)], [(-.72, .86), (.72, .86)]],
    'map': [[(-1, -.6), (-.35, -.85), (.35, -.55), (1, -.8), (1, .65), (.35, .9), (-.35, .6), (-1, .85), (-1, -.6)], [(-.35, -.85), (-.35, .6)], [(.35, -.55), (.35, .9)]],
    'chest': [[(-.95, -.2), (-.65, -.7), (.65, -.7), (.95, -.2), (.95, .68), (-.95, .68), (-.95, -.2), (.95, -.2)], [(0, -.35), (0, .17)]],
    'tree': [[(-.8, .85), (0, 0), (.85, .85)], [(0, .85), (0, -.85)], [(-.65, -.52), (0, -.05), (.65, -.52)]],
    'rune': [[(-.6, .9), (-.6, -.9), (.65, -.45), (-.6, 0), (.68, .82)]],
    'slate': [[(-1, -.7), (1, -.7), (1, .7), (-1, .7), (-1, -.7)], [(-.64, .34), (-.14, -.15), (.22, .1), (.7, -.4)]],
    'book': [[(-1, -.76), (0, -.44), (1, -.76), (1, .62), (0, .9), (-1, .62), (-1, -.76)], [(0, -.44), (0, .9)]],
    'tower': [[(-.7, .9), (-.7, -.9), (-.3, -.9), (-.3, -.5), (.3, -.5), (.3, -.9), (.7, -.9), (.7, .9), (-.7, .9)]],
    'balance': [[(-.9, -.45), (.9, -.45)], [(0, -.8), (0, .8)], [(-.6, .8), (.6, .8)], [(-.65, -.4), (-1, .28), (-.3, .28), (-.65, -.4)], [(.65, -.4), (.3, .28), (1, .28), (.65, -.4)]],
    'gear': [[(-.5, -.5), (.5, -.5), (.5, .5), (-.5, .5), (-.5, -.5)], [(0, -1), (0, -.5)], [(0, .5), (0, 1)], [(-1, 0), (-.5, 0)], [(.5, 0), (1, 0)]],
}


def emblem(cr, key, x, y, size):
    cr.save()
    cr.translate(x, y)
    image = illustration(key)
    if image is not None:
        ratio = size / max(image.get_width(), image.get_height())
        cr.scale(ratio, ratio)
        left, top = -image.get_width() / 2, -image.get_height() / 2
        cr.set_source_surface(image, left, top)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.rectangle(left, top, image.get_width(), image.get_height())
        cr.fill()
    else:
        cr.scale(size * .43, size * .43)
        icon = DESTINATIONS[key].icon if key in DESTINATIONS else "slate"
        cr.set_line_width(.11)
        cr.set_source_rgba(*(GOLD if available(key) else ASH))
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for path in PATHS.get(icon, []):
            cr.move_to(*path[0])
            for point in path[1:]:
                cr.line_to(*point)
            cr.stroke()
        if icon in ("coins", "globe", "lens", "chain"):
            for cx, cy, r in {"coins": [(-.2, .22, .62), (.25, -.25, .62)], "globe": [(0, 0, .9), (0, 0, .4)],
                              "lens": [(-.2, -.2, .64)], "chain": [(-.34, .25, .51), (.34, -.25, .51)]}[icon]:
                ring(cr, cx, cy, r, ASH, .12)
            if icon == "lens":
                cr.move_to(.23, .23)
                cr.line_to(.96, .96)
                cr.stroke()
    cr.restore()


def _label_lines(key):
    if key == "MultiTool Tips":
        key = title(key)
    words = key.replace("PoE2MT.com", "PoE2MT").split()
    return [key] if len(key) <= 12 or len(words) == 1 else [" ".join(words[:-1]), words[-1]]


def _shortcut_badge(cr, char, x, y, size):
    cr.new_path()
    cr.arc(x, y, size, 0, math.tau)
    cr.set_source_rgba(.07, .06, .05, .92)
    cr.fill_preserve()
    cr.set_source_rgba(*GOLD)
    cr.set_line_width(size * .14)
    cr.stroke()
    text(cr, char.upper(), x, y, size * 1.15, IVORY, family="Liberation Sans")


def _draw_rings(cr, width, height, layout):
    cr.save()
    cr.set_operator(cairo.OPERATOR_CLEAR)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)
    cr.translate(width / 2, height / 2)
    radius = min(width, height) * .48
    cr.scale(radius, radius)
    for keys, inner, outer, _offset in rings(layout):
        count = len(keys)
        step = math.tau / count
        emblem_size, text_size, dist, arc = sector_metrics(count, inner, outer)
        for i, key in enumerate(keys):
            enabled = available(key)
            start = i * step - math.pi / 2
            end = start + step
            cr.new_path()
            if count == 1:
                cr.arc(0, 0, outer, 0, math.tau)
                cr.new_sub_path()
                cr.arc_negative(0, 0, inner, math.tau, 0)
            else:
                cr.arc(0, 0, outer, start, end)
                cr.arc_negative(0, 0, inner, end, start)
            cr.close_path()
            fill = cairo.RadialGradient(0, 0, inner, 0, 0, outer)
            fill.add_color_stop_rgba(0, .05, .045, .04, .73)
            color = (.24, .18, .11, .91) if enabled else (.105, .101, .10, .79)
            fill.add_color_stop_rgba(1, *color)
            cr.set_source(fill)
            cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
            cr.fill_preserve()
            cr.set_source_rgba(*((.79, .61, .35, .88) if enabled else (.46, .43, .39, .58)))
            cr.set_line_width(.0018)
            cr.stroke()
            angle = (start + end) / 2 if count > 1 else -math.pi / 2
            x, y = dist * math.cos(angle), dist * math.sin(angle)
            emblem(cr, key, x, y - text_size * .75, emblem_size if enabled else emblem_size * .56)
            lines = _label_lines(layout.label(key) if layout.mode == "beginner" else key)
            for j, line in enumerate(lines):
                text(cr, line.upper(), x, y + emblem_size * .55 + j * text_size * .95, text_size,
                     IVORY if enabled else ASH, max_width=min(.205, arc * .9))
            char = layout.shortcut_for(key)
            if char:
                bx = (outer - .035) * math.cos(angle + min(step * .32, .25))
                by = (outer - .035) * math.sin(angle + min(step * .32, .25))
                _shortcut_badge(cr, char, bx, by, min(.022, arc * .12))
    ring_radii = [CENTRE + .006] + [r for _keys, r0, r1, _o in rings(layout) for r in (r0, r1)]
    for r in ring_radii:
        ring(cr, 0, 0, r, (.85, .67, .4, .74), .002)
    cr.restore()


def _draw_selection(cr, width, height, active, layout):
    cr.save()
    cr.set_operator(cairo.OPERATOR_OVER)
    cr.translate(width / 2, height / 2)
    radius = min(width, height) * .48
    cr.scale(radius, radius)
    sectors = layout.sectors
    if active is not None and not 0 <= active < len(sectors):
        active = None
    key = sectors[active] if active is not None else "Home"
    if active is not None and key != "Home" and available(key):
        for keys, inner, outer, offset in rings(layout):
            if offset <= active < offset + len(keys):
                step = math.tau / len(keys)
                start = (active - offset) * step - math.pi / 2
                cr.new_path()
                cr.arc(0, 0, outer, start, start + step)
                cr.arc_negative(0, 0, inner, start + step, start)
                cr.close_path()
                cr.set_source_rgba(.91, .59, .24, .16)
                cr.fill_preserve()
                cr.set_line_width(.004)
                cr.set_source_rgba(*GOLD)
                cr.stroke()
                break
    cr.arc(0, 0, CENTRE, 0, math.tau)
    cr.set_source_rgba(.06, .055, .047, .94)
    cr.fill()
    text(cr, "OpenExile", 0, -.045, .064, GOLD, max_width=.315)
    text(cr, layout.label(key).upper(), 0, .046, .028, IVORY, max_width=.315)
    char = layout.shortcut_for(key)
    hint = f"KEY {char.upper()}" if char else ("← → ENTER" if key == "Home" else "")
    if hint:
        text(cr, hint, 0, .10, .019, ASH, family="Liberation Sans")
    cr.restore()


def draw(cr, width, height, active, layout=None):
    layout = layout or default_wheel_layout()
    _draw_rings(cr, width, height, layout)
    _draw_selection(cr, width, height, active, layout)


class WheelRenderer:
    """Cache the expensive artwork, gradients and labels for one open wheel."""
    def __init__(self, layout):
        self.layout = layout
        self.surface = None
        self.geometry = None

    def draw(self, cr, width, height, scale, active):
        geometry = (width, height, scale)
        if self.geometry != geometry:
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width * scale, height * scale)
            surface.set_device_scale(scale, scale)
            _draw_rings(cairo.Context(surface), width, height, self.layout)
            self.surface = surface
            self.geometry = geometry
        cr.save()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_surface(self.surface)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        _draw_selection(cr, width, height, active, self.layout)
        cr.restore()
