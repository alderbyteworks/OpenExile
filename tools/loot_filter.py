"""Loot Filter Editor (CFT-08) and Master Loot Filter with price tiers (AUX-04).

All file-format work lives in ``core/lootfilter.py`` (GTK-free, tested). This module is the view:

* Editor: categories → blocks (variants/tiers) with a live label preview; visibility, font size,
  text/border/background colours, alert sound, minimap icon, beam, tier moves of base types, raw block text.
* Master filter: Items / Categories on the left (search, pictures), the saved master overrides on the right
  as chips painted in their real label style, and the current / with-preference comparison of the selected
  item. Overrides are written as one leading section of the filter (Apply master overrides).
* Tiers: master profile (unit Divine/Exalted/Chaos/Annulment, thresholds, exceptional sockets, levelling),
  prices from ``core.economy`` (live → cache → bundled, age shown), generate or re-tier, automated tiers.
* Test item: paste a copied item; shows which block catches it and the resulting label.
* History: undo/redo of this session and saved versions (backups) with restore and compare.

Above the tabs: the filter picker with back / forward, Scan loot (one screenshot per click), Use copied
item (one clipboard read per click), the filter folder, automated tiers, the options row (Apply master
overrides, master profile, area level read from the game's ``Client.txt``) and a one-line status of the
folder, the game's filter setting and what is open. The line at the bottom says what to do next.

The page never sends input to the game and never watches the screen or the clipboard on its own.
Every save shows a diff and validation first, revalidates the game folder (``core.platform``), keeps a
backup and writes through a temporary sibling. Then the page says how to reload the filter in game.
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import cairo
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from core import lootfilter as lf
from core import storage, ui

KEYS = ("Loot Filter",)

PREFS = storage.get_settings().namespace("loot_filter", {
    "folder_override": "", "last_file": "", "profile": "Regular", "tab": "editor", "auto_retier": False,
    "auto_area": True, "area_level": 70,
})

SAMPLE_KEY = "__sample__"
TABS = (("editor", "Editor"), ("master", "Master filter"), ("tiers", "Tiers"), ("test", "Test item"),
        ("history", "History"))
TAB_HINTS = {
    "editor": "Pick a category, then a block, to edit its look. Edits stay in the working copy until you Save.",
    "master": "Use Search items to configure a master override.",
    "tiers": "Set the price thresholds, then Re-tier the open filter or Preview a base filter.",
    "test": "Paste a copied item and press Find matching block.",
    "history": "Every edit is one undo step; a copy of the previous file is kept before every save.",
}
AREA_POLL_SECONDS = 3
CHIP_SCALE = 0.5
SAMPLE_ITEM = """Item Class: Stackable Currency
Rarity: Currency
Divine Orb
--------
Stack Size: 1/20
--------
Randomises the numeric values of the random modifiers on an item
--------
Right click this item then left click a magic, rare or unique item to apply it."""


def build(ctx, key):
    return LootFilterPage(ctx)


# ------------------------------------------------------------------------------------------------------
# Label preview (Cairo)
# ------------------------------------------------------------------------------------------------------

def _rgba(color: Optional[tuple], fallback: tuple = (0, 0, 0, 0)) -> tuple:
    color = color or fallback
    alpha = color[3] if len(color) > 3 else 255
    return color[0] / 255, color[1] / 255, color[2] / 255, alpha / 255


def _shape_path(cr: cairo.Context, shape: str, cx: float, cy: float, r: float) -> None:
    def poly(points):
        cr.move_to(cx + points[0][0] * r, cy + points[0][1] * r)
        for x, y in points[1:]:
            cr.line_to(cx + x * r, cy + y * r)
        cr.close_path()

    def regular(n, rot=-math.pi / 2, inner=None):
        pts = []
        steps = n * (2 if inner else 1)
        for k in range(steps):
            rad = inner if inner and k % 2 else 1.0
            a = rot + k * 2 * math.pi / steps
            pts.append((math.cos(a) * rad, math.sin(a) * rad))
        poly(pts)

    if shape == "Circle":
        cr.arc(cx, cy, r, 0, 2 * math.pi)
    elif shape == "Diamond":
        poly([(0, -1), (0.8, 0), (0, 1), (-0.8, 0)])
    elif shape == "Hexagon":
        regular(6, 0)
    elif shape == "Square":
        poly([(-0.8, -0.8), (0.8, -0.8), (0.8, 0.8), (-0.8, 0.8)])
    elif shape == "Star":
        regular(5, inner=0.45)
    elif shape == "Triangle":
        regular(3)
    elif shape == "Cross":
        t = 0.3
        poly([(-t, -1), (t, -1), (t, -t), (1, -t), (1, t), (t, t), (t, 1), (-t, 1), (-t, t), (-1, t), (-1, -t), (-t, -t)])
    elif shape == "Moon":
        cr.arc(cx, cy, r, math.pi * 0.35, math.pi * 1.65)
        cr.arc_negative(cx + r * 0.45, cy, r * 0.8, math.pi * 1.45, math.pi * 0.55)
        cr.close_path()
    elif shape == "Raindrop":
        cr.move_to(cx, cy - r)
        cr.curve_to(cx + r * 0.9, cy, cx + r * 0.8, cy + r, cx, cy + r)
        cr.curve_to(cx - r * 0.8, cy + r, cx - r * 0.9, cy, cx, cy - r)
        cr.close_path()
    elif shape == "Kite":
        poly([(0, -1), (0.7, -0.2), (0, 1), (-0.7, -0.2)])
    elif shape == "Pentagon":
        regular(5)
    elif shape == "UpsideDownHouse":
        poly([(-0.8, -0.8), (0.8, -0.8), (0.8, 0.2), (0, 1), (-0.8, 0.2)])
    else:
        cr.arc(cx, cy, r, 0, 2 * math.pi)


def _label_px(style: lf.LabelStyle, resolved: lf.LabelStyle, scale: float) -> float:
    size = resolved.font_size or lf.FONT_DEFAULT
    return max(7.0, (8 + size * 0.5) * scale * (0.8 if style.visibility == "Minimal" else 1.0))


def chip_size(style: lf.LabelStyle, text: str, rarity: str = "Normal") -> tuple[int, int]:
    """Pixel size of a label drawn with ``draw_label(..., chip=True)``: the box hugs the text."""
    px = _label_px(style, style.resolved(rarity), CHIP_SCALE)
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
    cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(px)
    return math.ceil(cr.text_extents(text).x_advance + px * 1.1), math.ceil(px * 1.7)


def draw_label(cr: cairo.Context, width: float, height: float, style: lf.LabelStyle, text: str,
               rarity: str = "Normal", *, compact: bool = False, chip: bool = False) -> None:
    """Draw a drop label as the game would roughly show it, on a dark ground. ``chip`` paints only the
    label box, filling the area (see :func:`chip_size`), for the master override chips."""
    resolved = style.resolved(rarity)
    if chip:
        _draw_chip(cr, width, height, style, resolved, text)
        return
    # ground
    grad = cairo.LinearGradient(0, 0, 0, height)
    grad.add_color_stop_rgb(0, 0.09, 0.08, 0.07)
    grad.add_color_stop_rgb(1, 0.05, 0.045, 0.04)
    cr.set_source(grad)
    cr.rectangle(0, 0, width, height)
    cr.fill()
    if not compact:
        cr.set_source_rgba(1, 1, 1, 0.025)
        for x in range(-int(height), int(width), 18):
            cr.move_to(x, height)
            cr.line_to(x + height, 0)
        cr.set_line_width(1)
        cr.stroke()
    hidden = style.visibility == "Hide"
    minimal = style.visibility == "Minimal"
    size = resolved.font_size or lf.FONT_DEFAULT
    scale = 0.36 if compact else 0.62
    px = max(7.0, (8 + size * 0.5) * scale * (0.8 if minimal else 1.0))
    cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(px)
    extents = cr.text_extents(text)
    room = width - (30 if compact else 70)
    if extents.x_advance + px * 1.1 > room and extents.x_advance > 0:
        px = max(6.0, px * room / (extents.x_advance + px * 1.1))
        cr.set_font_size(px)
        extents = cr.text_extents(text)
    pad_x, pad_y = px * 0.55, px * 0.35
    box_w = min(width - 8, extents.x_advance + pad_x * 2)
    box_h = px + pad_y * 2
    icon_room = 0 if compact else 46
    bx = (width - icon_room - box_w) / 2
    by = (height - box_h) / 2 + (0 if compact else 8)
    alpha_mul = 0.35 if hidden else 1.0
    # beam
    if resolved.effect and not compact:
        rgb = lf.NAMED_RGB.get(resolved.effect[0], (240, 240, 240))
        beam = cairo.LinearGradient(0, 0, 0, by)
        beam.add_color_stop_rgba(0, rgb[0] / 255, rgb[1] / 255, rgb[2] / 255, 0.0)
        beam.add_color_stop_rgba(1, rgb[0] / 255, rgb[1] / 255, rgb[2] / 255, 0.55 * alpha_mul)
        bw = 6 if resolved.effect[1] else 12
        cr.set_source(beam)
        cr.rectangle(bx + box_w / 2 - bw / 2, 0, bw, by)
        cr.fill()
    elif resolved.effect and compact:
        rgb = lf.NAMED_RGB.get(resolved.effect[0], (240, 240, 240))
        cr.set_source_rgba(rgb[0] / 255, rgb[1] / 255, rgb[2] / 255, 0.8 * alpha_mul)
        cr.rectangle(2, 3, 3, height - 6)
        cr.fill()
    # label
    if not minimal:
        r, g, b, a = _rgba(resolved.background)
        cr.set_source_rgba(r, g, b, a * alpha_mul)
        cr.rectangle(bx, by, box_w, box_h)
        cr.fill()
    if resolved.border:
        r, g, b, a = _rgba(resolved.border)
        cr.set_source_rgba(r, g, b, a * alpha_mul)
        cr.set_line_width(1.5 if not compact else 1.0)
        cr.rectangle(bx + 0.75, by + 0.75, box_w - 1.5, box_h - 1.5)
        cr.stroke()
    r, g, b, a = _rgba(resolved.text)
    cr.set_source_rgba(r, g, b, a * alpha_mul)
    cr.save()
    cr.rectangle(bx, by, box_w, box_h)
    cr.clip()
    cr.move_to(bx + (box_w - extents.x_advance) / 2, by + pad_y + px * 0.8)
    cr.show_text(text)
    cr.restore()
    if hidden:
        cr.set_source_rgba(0.85, 0.3, 0.25, 0.9)
        cr.set_line_width(1.2)
        cr.move_to(bx - 2, by + box_h / 2)
        cr.line_to(bx + box_w + 2, by + box_h / 2)
        cr.stroke()
    # minimap icon
    if resolved.minimap:
        size_id, colour, shape = resolved.minimap
        rgb = lf.NAMED_RGB.get(colour, (240, 240, 240))
        if compact:
            radius = 5
            cx, cy = width - 10, height / 2
        else:
            radius = {0: 14, 1: 11, 2: 8}.get(int(size_id), 10)
            cx, cy = width - 26, height / 2 + 8
            cr.set_source_rgba(1, 1, 1, 0.06)
            cr.arc(cx, cy, 20, 0, 2 * math.pi)
            cr.fill()
        _shape_path(cr, shape, cx, cy, radius)
        cr.set_source_rgba(rgb[0] / 255, rgb[1] / 255, rgb[2] / 255, alpha_mul)
        cr.fill_preserve()
        cr.set_source_rgba(0, 0, 0, 0.6)
        cr.set_line_width(1)
        cr.stroke()
    if not compact:
        notes = []
        if hidden:
            notes.append("Hidden" if width < 320 else "Hidden (shown only while holding the highlight key)")
        elif minimal:
            notes.append("Minimal label")
        if resolved.sound:
            notes.append(f"Alert sound {resolved.sound[0]} · volume {resolved.sound[1]}"
                         + (" · positional" if resolved.sound_positional else ""))
        if resolved.custom_sound:
            notes.append(f"Custom sound {resolved.custom_sound}")
        if resolved.drop_sound is False:
            notes.append("Drop sound off")
        cr.select_font_face("sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(11)
        cr.set_source_rgba(0.75, 0.7, 0.62, 0.9)
        cr.move_to(12, height - 10)
        cr.show_text("  ·  ".join(notes) or f"Font size {size}")


def _draw_chip(cr: cairo.Context, width: float, height: float, style: lf.LabelStyle, resolved: lf.LabelStyle,
               text: str) -> None:
    hidden = style.visibility == "Hide"
    alpha_mul = 0.55 if hidden else 1.0
    px = _label_px(style, resolved, CHIP_SCALE)
    cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(px)
    extents = cr.text_extents(text)
    if extents.x_advance + px * 0.6 > width > 0 and extents.x_advance > 0:
        px = max(6.0, px * width / (extents.x_advance + px * 0.6))
        cr.set_font_size(px)
        extents = cr.text_extents(text)
    if style.visibility != "Minimal":
        r, g, b, a = _rgba(resolved.background)
        cr.set_source_rgba(r, g, b, a * alpha_mul)
        cr.rectangle(0, 0, width, height)
        cr.fill()
    if resolved.border:
        r, g, b, a = _rgba(resolved.border)
        cr.set_source_rgba(r, g, b, a * alpha_mul)
        cr.set_line_width(1.5)
        cr.rectangle(0.75, 0.75, width - 1.5, height - 1.5)
        cr.stroke()
    r, g, b, a = _rgba(resolved.text)
    cr.set_source_rgba(r, g, b, a * alpha_mul)
    cr.move_to((width - extents.x_advance) / 2, (height - px) / 2 + px * 0.8)
    cr.show_text(text)
    if hidden:
        cr.set_source_rgba(0.85, 0.3, 0.25, 0.9)
        cr.set_line_width(1.2)
        cr.move_to(2, height / 2)
        cr.line_to(width - 2, height / 2)
        cr.stroke()


def _scan_variants(ocr: Any) -> tuple:
    """Ground labels come as light text on dark boxes and as dark text on bright boxes (high tiers).
    One whole-frame pass can only assume one of the two, so the frame is read once for each."""
    return (ocr.PreprocessOptions(scale=2.0, polarity="light-on-dark", name="light label text"),
            ocr.PreprocessOptions(scale=2.0, polarity="dark-on-light", name="dark label text"))


class LabelPreview(Gtk.DrawingArea):
    def __init__(self, *, compact: bool = False, chip: bool = False, height: Optional[int] = None):
        super().__init__()
        self.compact = compact
        self.chip = chip
        self.style = lf.LabelStyle()
        self.text = "Item"
        self.rarity = "Normal"
        if chip:
            self.set_content_width(40)
            self.set_content_height(20)
        elif compact:
            self.set_content_width(112)
            self.set_content_height(height or 30)
        else:
            self.set_content_height(height or 150)
            self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def set_label(self, style: lf.LabelStyle, text: str, rarity: str = "Normal") -> None:
        self.style, self.text, self.rarity = style, text, rarity
        if self.chip:
            width, height = chip_size(style, text, rarity)
            self.set_content_width(width)
            self.set_content_height(height)
        self.queue_draw()

    def _draw(self, _area, cr, width, height):
        draw_label(cr, width, height, self.style, self.text, self.rarity, compact=self.compact, chip=self.chip)


# ------------------------------------------------------------------------------------------------------
# Diff dialog
# ------------------------------------------------------------------------------------------------------

class DiffDialog(Gtk.Window):
    """Diff + validation before anything is written. ``on_confirm(filename)``."""

    def __init__(self, parent: Gtk.Widget, title: str, summary: list[str], diff: list[str], issues: list,
                 *, filename: Optional[str] = None, target: str = "", on_confirm: Optional[Callable[[str], None]] = None,
                 confirm_label: str = "Save"):
        super().__init__(modal=True, title=title)
        self.add_css_class("mt-dialog")
        root = parent.get_root()
        if isinstance(root, Gtk.Window):
            self.set_transient_for(root)
            self.set_destroy_with_parent(True)
        self.set_default_size(920, 680)
        self.on_confirm = on_confirm
        box = ui.vbox(12, margin=20)
        box.append(ui.label(title, "mt-dialog-title"))
        if target:
            box.append(ui.label(target, "mt-muted", wrap=True, selectable=True))
        errors = [i for i in issues if i.level == "error"]
        warnings = [i for i in issues if i.level == "warning"]
        if errors:
            box.append(ui.Banner(f"{len(errors)} error(s): the game would refuse this filter. Fix them first.", "error",
                                 detail="; ".join(str(e) for e in errors[:4])))
        elif warnings:
            box.append(ui.Banner(f"{len(warnings)} warning(s)", "warning", detail="; ".join(str(w) for w in warnings[:4])))
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        changes = ui.vbox(4)
        for line in summary or ["No changes"]:
            changes.append(ui.label("• " + line, wrap=True, selectable=True))
        paned.set_start_child(ui.scrolled(changes, max_height=180, min_height=90, css="mt-well"))
        view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False)
        view.set_wrap_mode(Gtk.WrapMode.NONE)
        buf = view.get_buffer()
        tags = {
            "+": buf.create_tag("add", foreground="#8fd17a"),
            "-": buf.create_tag("del", foreground="#e07a6a"),
            "@": buf.create_tag("hunk", foreground="#d8b25a"),
        }
        if not diff:
            buf.set_text("No differences.")
        for line in diff[:6000]:
            tag = None if line.startswith(("+++", "---")) else tags.get(line[:1])
            end = buf.get_end_iter()
            if tag:
                buf.insert_with_tags(end, line, tag)
            else:
                buf.insert(end, line)
        if len(diff) > 6000:
            buf.insert(buf.get_end_iter(), f"\n… {len(diff) - 6000} more diff lines\n")
        paned.set_end_child(ui.scrolled(view, horizontal=True, css="mt-textframe"))
        paned.set_position(150)
        box.append(paned)
        self.name_entry = None
        if filename is not None:
            self.name_entry = Gtk.Entry(text=filename, hexpand=True)
            self.name_entry.connect("changed", lambda *_: self._check_name())
            box.append(ui.form_row("File name", self.name_entry, "Saved in the loot filter folder", expand_control=True))
        buttons = ui.hbox(8)
        buttons.set_halign(Gtk.Align.END)
        self.cancel_button = ui.button("Cancel", self.close)
        self.confirm_button = ui.button(confirm_label, self._confirm, kind="primary")
        self.confirm_button.set_sensitive(not errors and on_confirm is not None)
        buttons.append(self.cancel_button)
        buttons.append(self.confirm_button)
        box.append(buttons)
        self.set_child(box)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, keyval, *_: (self.close(), True)[1] if keyval == Gdk.KEY_Escape else False)
        self.add_controller(keys)
        self._errors = bool(errors)
        self._check_name()
        self.present()

    def _check_name(self) -> None:
        if self.name_entry is None:
            return
        name = self.name_entry.get_text().strip()
        ok = name.lower().endswith(".filter") and "/" not in name and "\\" not in name and not name.startswith(".")
        if ok:
            self.name_entry.remove_css_class("error")
        else:
            self.name_entry.add_css_class("error")
        self.confirm_button.set_sensitive(ok and not self._errors and self.on_confirm is not None)

    def _confirm(self) -> None:
        name = self.name_entry.get_text().strip() if self.name_entry else ""
        callback = self.on_confirm
        self.close()
        if callback:
            callback(name)


# ------------------------------------------------------------------------------------------------------
# Block editor
# ------------------------------------------------------------------------------------------------------

def _gdk_rgba(color: tuple) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    r, g, b, a = _rgba(color, (255, 255, 255, 255))
    rgba.red, rgba.green, rgba.blue, rgba.alpha = r, g, b, a
    return rgba


def _from_gdk(rgba: Gdk.RGBA) -> list[int]:
    return [round(rgba.red * 255), round(rgba.green * 255), round(rgba.blue * 255), round(rgba.alpha * 255)]


class ColorRow:
    """Colour button + "not set" state + reset."""

    def __init__(self, title: str, keyword: str, editor: "BlockEditor"):
        self.keyword = keyword
        self.editor = editor
        dialog = Gtk.ColorDialog(with_alpha=True, title=title)
        self.button = Gtk.ColorDialogButton(dialog=dialog)
        self.button.connect("notify::rgba", self._changed)
        self.reset = ui.icon_button("edit-clear-symbolic", self._reset, "Remove this rule (game default)", small=True)
        box = ui.hbox(6)
        box.append(self.button)
        box.append(self.reset)
        self.row = ui.form_row(title, box, "")

    def populate(self, color: Optional[tuple], default: tuple) -> None:
        self.button.set_rgba(_gdk_rgba(color or default))
        self.reset.set_sensitive(color is not None)
        self.row.hint_label.set_text(("R G B A " + " ".join(map(str, color))) if color else "Not set · game default")
        self.row.hint_label.set_visible(True)

    def _changed(self, *_):
        if self.editor.loading:
            return
        values = _from_gdk(self.button.get_rgba())
        self.editor.change(f"{self.keyword} {' '.join(map(str, values))}",
                           lambda b: b.set_rule(self.keyword, values), merge=self.keyword)

    def _reset(self):
        self.editor.change(f"Remove {self.keyword}", lambda b: b.remove(self.keyword))


class BlockEditor(Gtk.Box):
    def __init__(self, page: "LootFilterPage"):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        ui.set_margins(self, 2, 6, 12, 2)
        self.page = page
        self.block: Optional[lf.Block] = None
        self.loading = False

        # header
        self.title = ui.heading("", 2)
        self.title.set_wrap(True)
        self.meta = ui.caption("")
        self.visibility = ui.SegmentedControl([("Show", "Show"), ("Minimal", "Minimal"), ("Hide", "Hide")], 0,
                                              self._visibility)
        head = ui.hbox(12)
        titles = ui.vbox(2)
        titles.set_hexpand(True)
        titles.append(self.title)
        titles.append(self.meta)
        head.append(titles)
        head.append(self.visibility)
        self.append(head)

        self.preview = LabelPreview(height=150)
        frame = ui.well(self.preview)
        self.append(frame)

        # appearance
        self.font = ui.slider_row("Font size", lf.FONT_MIN, lf.FONT_MAX, lf.FONT_DEFAULT, self._font,
                                  fmt=lambda v: f"{v:.0f}", hint="1–45; the game default is 32")
        self.font_reset = ui.icon_button("edit-clear-symbolic", lambda: self.change("Remove SetFontSize",
                                         lambda b: b.remove("SetFontSize")), "Use the game default size", small=True)
        self.font.append(self.font_reset)
        self.colors = [ColorRow("Text colour", "SetTextColor", self), ColorRow("Border colour", "SetBorderColor", self),
                       ColorRow("Background", "SetBackgroundColor", self)]
        self.append(ui.Card(self.font, *[c.row for c in self.colors], title="Label style"))

        # sound / map / beam
        self.sound = ui.dropdown([("none", "No alert sound")] + [(str(i), f"Sound {i}") for i in lf.SOUND_IDS], 0,
                                 self._sound, width=170)
        self.volume = ui.slider_row("Volume", 0, lf.VOLUME_MAX, 300, self._sound_volume, fmt=lambda v: f"{v:.0f}")
        self.positional = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.positional.connect("notify::active", lambda *_: self._sound(self.sound.get_value()))
        self.icon_size = ui.dropdown([("none", "No icon"), ("0", "Large"), ("1", "Medium"), ("2", "Small")], 0,
                                     lambda _v: self._icon(), width=104)
        self.icon_color = ui.dropdown(list(lf.MINIMAP_COLORS), 0, lambda _v: self._icon(), width=100)
        self.icon_shape = ui.dropdown(list(lf.MINIMAP_SHAPES), 0, lambda _v: self._icon(), width=140)
        icon_box = ui.hbox(6)
        for widget in (self.icon_size, self.icon_color, self.icon_shape):
            icon_box.append(widget)
        self.beam = ui.dropdown([("none", "No beam")] + [(c, c) for c in lf.EFFECT_COLORS], 0, lambda _v: self._beam(),
                                width=130)
        self.beam_temp = Gtk.CheckButton(label="Only while dropping", valign=Gtk.Align.CENTER)
        self.beam_temp.connect("toggled", lambda *_: self._beam())
        beam_box = ui.hbox(8)
        beam_box.append(self.beam)
        beam_box.append(self.beam_temp)
        self.append(ui.Card(ui.form_row("Alert sound", self.sound), self.volume,
                            ui.form_row("Positional sound", self.positional, "Sound comes from the drop's direction"),
                            ui.form_row("Minimap icon", icon_box), ui.form_row("Light beam", beam_box),
                            title="Sound, minimap and beam"))

        # conditions + tier editing
        self.conditions = ui.vbox(4)
        self.bases = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=6, row_spacing=4,
                                 column_spacing=4, homogeneous=False)
        self.base_entry = Gtk.Entry(placeholder_text="Add a base type, e.g. Divine Orb", hexpand=True)
        self.base_entry.connect("activate", lambda *_: self._add_base())
        add_box = ui.hbox(6)
        add_box.append(self.base_entry)
        add_box.append(ui.button("Add", self._add_base, small=True))
        self.bases_box = ui.vbox(6)
        self.bases_box.append(ui.label("Base types — use the arrow on a chip to move it to another tier", "mt-caption"))
        self.bases_box.append(self.bases)
        self.bases_box.append(add_box)
        self.append(ui.Card(self.conditions, self.bases_box, title="Conditions and tiers"))

        # raw text
        self.raw = Gtk.TextView(monospace=True)
        self.raw.set_wrap_mode(Gtk.WrapMode.NONE)
        raw_box = ui.vbox(8)
        raw_box.append(ui.scrolled(self.raw, horizontal=True, min_height=160, max_height=320, css="mt-textframe"))
        raw_actions = ui.hbox(8)
        raw_actions.append(ui.caption("Edit the block exactly as it appears in the file. Unknown directives are kept.",
                                      wrap=True, hexpand=True))
        raw_actions.append(ui.button("Apply text", self._apply_raw, small=True))
        raw_box.append(raw_actions)
        expander = Gtk.Expander(label="Block text (advanced)")
        expander.set_child(raw_box)
        self.append(ui.Card(expander))

    # ---- populate
    def populate(self, block: Optional[lf.Block]) -> None:
        self.block = block
        if block is None:
            return
        self.loading = True
        try:
            style = block.style()
            self.title.set_text(block.title)
            flags = []
            if block.continues:
                flags.append("Continue: later blocks may add to this style")
            if block.unknown():
                flags.append(f"{len(block.unknown())} unknown directive(s) kept as written")
            self.meta.set_text(f"Block {block.index + 1} · line {block.line_no}" + ("".join(" · " + f for f in flags)))
            self.visibility.set_value(block.visibility)
            self.preview.set_label(style, block.sample_text(), block.preview_rarity())
            self.font.set_value(style.font_size or lf.FONT_DEFAULT)
            self.font.hint_label.set_text("Set in this block" if style.font_size else "Not set · game default 32")
            self.font_reset.set_sensitive(style.font_size is not None)
            resolved = style.resolved(block.preview_rarity())
            self.colors[0].populate(style.text, resolved.text)
            self.colors[1].populate(style.border, (0, 0, 0, 0))
            self.colors[2].populate(style.background, resolved.background)
            self.sound.set_value(str(style.sound[0]) if style.sound else "none")
            self.volume.set_value(style.sound[1] if style.sound else 300)
            self.positional.set_active(style.sound_positional)
            if style.minimap:
                self.icon_size.set_value(str(style.minimap[0]))
                self.icon_color.set_value(style.minimap[1])
                self.icon_shape.set_value(style.minimap[2])
            else:
                self.icon_size.set_value("none")
            self.icon_color.set_sensitive(style.minimap is not None)
            self.icon_shape.set_sensitive(style.minimap is not None)
            self.beam.set_value(style.effect[0] if style.effect else "none")
            self.beam_temp.set_active(bool(style.effect and style.effect[1]))
            self.beam_temp.set_sensitive(style.effect is not None)
            self.volume.set_sensitive(style.sound is not None)
            self.positional.set_sensitive(style.sound is not None)
            ui.clear(self.conditions)
            conds = block.conditions()
            if not conds:
                self.conditions.append(ui.label("No conditions: this block matches every item that reaches it.", "mt-muted"))
            for line in block.rules():
                if line.is_condition and line.keyword != "BaseType":
                    self.conditions.append(ui.label(line.render().strip(), "mt-mono", selectable=True, wrap=True))
                elif not line.known:
                    self.conditions.append(ui.label(line.render().strip() + "   (unknown, kept)", "mt-mono mt-dim",
                                                    selectable=True, wrap=True))
            self._fill_bases(block)
            self.raw.get_buffer().set_text(block.text().rstrip("\r\n"))
        finally:
            self.loading = False

    def _fill_bases(self, block: lf.Block) -> None:
        while (child := self.bases.get_first_child()) is not None:
            self.bases.remove(child)
        names = [n for n in block.base_types if n != lf.PLACEHOLDER_BASE]
        line = block.get("BaseType")
        if line is not None and line.operator not in ("==", "") and line.operator:
            self.bases_box.set_tooltip_text(f"Operator {line.operator}")
        siblings = [b for b in self.page.session.doc.blocks if b.category == block.category and b is not block]
        for name in names:
            chip = ui.hbox(2)
            chip.append(ui.label(name, "mt-strong"))
            if siblings:
                menu = Gtk.MenuButton(icon_name="go-next-symbolic", tooltip_text=f"Move {name} to another tier")
                menu.add_css_class("flat")
                pop = Gtk.Popover()
                lst = ui.vbox(2, margin=6)
                lst.append(ui.label(f"Move “{name}” to", "mt-caption"))
                for target in siblings:
                    btn = ui.button(target.variant, (lambda t=target, n=name, p=pop: (p.popdown(), self._move(n, t))),
                                    kind="flat", small=True)
                    lst.append(btn)
                pop.set_child(lst)
                menu.set_popover(pop)
                chip.append(menu)
            chip.append(ui.icon_button("window-close-symbolic", (lambda n=name: self._remove_base(n)),
                                       f"Remove {name}", small=True))
            frame = Gtk.Frame(child=chip)
            self.bases.append(frame)
        self.bases_box.set_visible(line is not None or block.category != "Other")

    # ---- changes
    def change(self, label: str, fn: Callable[[lf.Block], Any], merge: Optional[str] = None, full: bool = False) -> None:
        if self.loading or self.block is None:
            return
        index = self.block.index
        self.page.apply_edit(f"{self.block.title}: {label}",
                             lambda doc: fn(doc.blocks[index]), merge_key=f"{index}:{merge}" if merge else None,
                             full=full)

    def _visibility(self, value):
        if value:
            self.change(f"set {value}", lambda b: b.set_visibility(value))

    def _font(self, value):
        self.change(f"font size {int(value)}", lambda b: b.set_rule("SetFontSize", [int(value)]), merge="font")

    def _sound(self, value):
        if self.loading or self.block is None:
            return
        if value in (None, "none"):
            self.change("no alert sound", lambda b: (b.remove("PlayAlertSound"), b.remove("PlayAlertSoundPositional")))
            return
        volume = int(self.volume.get_value())
        keyword = "PlayAlertSoundPositional" if self.positional.get_active() else "PlayAlertSound"
        other = "PlayAlertSound" if keyword != "PlayAlertSound" else "PlayAlertSoundPositional"

        def apply(b):
            b.remove(other)
            b.set_rule(keyword, [value, volume])
        self.change(f"alert sound {value} at {volume}", apply, merge="sound")

    def _sound_volume(self, _value):
        if self.sound.get_value() not in (None, "none"):
            self._sound(self.sound.get_value())

    def _icon(self):
        if self.loading:
            return
        size = self.icon_size.get_value()
        if size in (None, "none"):
            self.change("no minimap icon", lambda b: b.remove("MinimapIcon"))
            return
        values = [size, self.icon_color.get_value(), self.icon_shape.get_value()]
        self.change("minimap icon " + " ".join(values), lambda b: b.set_rule("MinimapIcon", values))

    def _beam(self):
        if self.loading:
            return
        colour = self.beam.get_value()
        if colour in (None, "none"):
            self.change("no beam", lambda b: b.remove("PlayEffect"))
            return
        values = [colour] + (["Temp"] if self.beam_temp.get_active() else [])
        self.change("beam " + " ".join(values), lambda b: b.set_rule("PlayEffect", values))

    def _move(self, name: str, target: lf.Block):
        if self.block is None:
            return
        src, dst = self.block.index, target.index
        self.page.apply_edit(f"Move {name} to {target.title}",
                             lambda doc: lf.move_base_type(doc, name, doc.blocks[src], doc.blocks[dst]), full=True)

    def _remove_base(self, name: str):
        def apply(b):
            rest = [n for n in b.base_types if n != name] or [lf.PLACEHOLDER_BASE]
            line = b.get("BaseType")
            b.set_rule("BaseType", rest, line.operator if line else "==", [True] * len(rest))
        self.change(f"remove {name}", apply, full=True)

    def _add_base(self):
        name = self.base_entry.get_text().strip().strip('"')
        if not name or self.block is None:
            return
        self.base_entry.set_text("")

        def apply(b):
            names = [n for n in b.base_types if n != lf.PLACEHOLDER_BASE]
            if name not in names:
                names.append(name)
            line = b.get("BaseType")
            b.set_rule("BaseType", names, line.operator if line else "==", [True] * len(names))
        self.change(f"add {name}", apply, full=True)

    def _apply_raw(self):
        if self.block is None:
            return
        buf = self.raw.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        index = self.block.index
        parsed = lf.FilterDocument.parse(text)
        if not parsed.blocks:
            ui.toast(self, "The text must start with Show, Hide or Minimal", "error")
            return
        self.page.apply_edit(f"Edit text of block {index + 1}",
                             lambda doc: doc.replace_block(doc.blocks[index], text), full=True)


class StatusPart(Gtk.Box):
    """One segment of the page's status line: coloured dot, short text, dim detail, optional action.

    ``text_label`` / ``detail_label`` always hold the full text; they ellipsize when the line is short of
    room and the tooltip shows everything."""

    def __init__(self, text: str = "", detail: str = "", kind: str = "neutral", *,
                 action: Optional[Gtk.Widget] = None, expand: bool = False):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.add_css_class("mt-status")
        self.set_valign(Gtk.Align.CENTER)
        self.kind = ""
        self.append(ui.label("●", "mt-dot"))
        self.text_label = ui.label("", ellipsize=True)
        self.detail_label = ui.label("", "mt-dim", ellipsize=True)
        self.detail_label.set_hexpand(expand)
        self.append(self.text_label)
        self.append(self.detail_label)
        self._actions = ui.hbox(4)
        self.append(self._actions)
        self.set_hexpand(expand)
        self.set_action(action)
        self.update(text, detail, kind)

    def set_action(self, action: Optional[Gtk.Widget]) -> None:
        ui.clear(self._actions)
        if action is not None:
            action.add_css_class("small")
            action.set_valign(Gtk.Align.CENTER)
            self._actions.append(action)
        self._actions.set_visible(action is not None)

    def update(self, text: Optional[str] = None, detail: Optional[str] = None, kind: Optional[str] = None, *,
               tooltip: Optional[str] = None) -> None:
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
        full = " — ".join(t for t in (self.text_label.get_text(), self.detail_label.get_text()) if t)
        self.set_tooltip_text(tooltip or full or None)
        self.set_visible(bool(full))


class OverrideChip(Gtk.Box):
    """One saved master override: the item's picture and its label painted as the override writes it.
    Click to edit; the small cross removes it."""

    def __init__(self, name: str, style: lf.LabelStyle, *, selected: bool, on_pick: Callable[[str], Any],
                 on_remove: Callable[[str], Any]):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=1)
        self.name = name
        content = ui.hbox(7)
        content.append(ui.ItemIcon(name, 24))
        preview = LabelPreview(chip=True)
        preview.set_label(style, name)
        preview.set_valign(Gtk.Align.CENTER)
        content.append(preview)
        self.button = Gtk.ToggleButton(active=selected)
        self.button.set_child(content)
        self.button.add_css_class("mt-chip")
        look = "hidden" if style.visibility == "Hide" else f"shown, size {style.font_size}"
        self.button.set_tooltip_text(f"{name}: {look} · click to edit")
        self.button.update_property([Gtk.AccessibleProperty.LABEL], [f"Edit the override for {name}"])
        self.button.connect("clicked", lambda *_: on_pick(name))
        self.append(self.button)
        remove = ui.icon_button("window-close-symbolic", lambda: on_remove(name), f"Remove the override for {name}",
                                small=True)
        remove.set_valign(Gtk.Align.CENTER)
        self.append(remove)


class _Selection:
    """The item whose override is being edited. ``set_value(name)`` selects it wherever it came from
    (list, chip, ground scan, copied item)."""

    def __init__(self, on_change: Callable[[str], None]):
        self.value: Optional[str] = None
        self.on_change = on_change

    def get_value(self) -> Optional[str]:
        return self.value

    def set_value(self, name: Optional[str]) -> None:
        if not name:
            return
        self.value = name
        self.on_change(name)


# ------------------------------------------------------------------------------------------------------
# The page
# ------------------------------------------------------------------------------------------------------

class LootFilterPage(ui.Page):
    def __init__(self, ctx):
        self.ctx = ctx
        self.base_dir = Path(ctx.data_dir) / "loot_filter"
        self.backup_dir = self.base_dir / "backups"
        self.profiles_path = self.base_dir / "profiles.json"
        self.location: Optional[lf.FilterLocation] = None
        self.files: list[lf.FilterFileInfo] = []
        self.session = lf.FilterSession("", name="(nothing open)", source="sample", readonly=True)
        self.visits = lf.FilterVisits()
        self.selected_category: Optional[str] = None
        self.selected_index: Optional[int] = None
        self.token = ui.Token()
        self.price_token = ui.Token()
        self.engine = None
        self.priced: list[lf.PricedItem] = []
        self.price_label = ""
        self.retier_source = 0
        self._row_previews: dict[int, tuple] = {}
        self._activating_filter = False
        self._quiet = False                       # True while the page itself moves a control
        self._scanning = False
        self._retier_pending = False
        self._status_default = True
        # master filter
        self.overrides = self._load_overrides()
        self.base_classes: dict[str, str] = {}
        self.names_state = "loading"
        self.catalog: list[lf.CatalogItem] = []
        self._catalog_key: Any = None
        self.item_only: Optional[tuple] = None    # (caption, names, category) while the list is restricted
        self._copied: Optional[tuple] = None      # (base name, parsed item) from the last Use copied item
        self._base_doc_cache: tuple = ("", None)
        self._chips: dict[str, OverrideChip] = {}
        self._categories: dict[str, lf.CategoryInfo] = {}
        self.match_hint = ""
        # area from the game log
        self.area: Optional[lf.AreaState] = None
        self._area_watch: Optional[lf.AreaWatch] = None
        self._area_source = 0
        self._area_busy = False
        self._area_note = ""
        self._area_tip = ""
        self.profiles = lf.load_profiles(self.profiles_path)
        wanted = PREFS.get_str("profile")
        self.profile = next((p for p in self.profiles if p.name == wanted), self.profiles[min(1, len(self.profiles) - 1)])
        self._profile_loading = False

        super().__init__(toolbar=self._build_toolbar(), spacing=8)
        self.add(self._build_options())
        self.add(self._build_status_line())
        self.reload_banner = self.add(ui.Banner("", "success", dismissible=True))
        self.reload_banner.set_visible(False)

        self.tabs = ui.SegmentedControl(list(TABS), 0, self._tab)
        self.stats = ui.label("", "mt-muted")
        self.issue_badge = ui.badge("", "neutral")
        tab_row = ui.hbox(10)
        tab_row.append(self.tabs)
        self.area_label.set_hexpand(True)
        tab_row.append(self.area_label)
        tab_row.append(self.stats)
        tab_row.append(self.issue_badge)
        self.add(tab_row)

        self.stack = Gtk.Stack(vexpand=True, hexpand=True)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.add_named(self._build_editor(), "editor")
        self.stack.add_named(self._build_master(), "master")
        self.stack.add_named(self._build_tiers(), "tiers")
        self.stack.add_named(self._build_test(), "test")
        self.stack.add_named(self._build_history(), "history")
        self.states = self.add(ui.StateStack(self.stack))
        self.states.show_loading("Looking for your loot filters…", "Steam libraries and Wine/Proton prefixes")
        self.add(self._build_footer())

        self._install_shortcuts()
        saved_tab = PREFS.get_str("tab")
        if saved_tab in dict(TABS):
            self.tabs.set_value(saved_tab)
        self._tab_state()
        self._fill_chips()
        self._sync_panel()
        self._sync_tiers_button()
        if PREFS.get_bool("auto_retier"):
            self.retier_source = GLib.timeout_add_seconds(3600, self._hourly)
        self.connect("map", lambda *_: self._area_start())
        self.connect("unmap", lambda *_: self._area_stop())
        self._sync_area_label()
        self._load_names()
        self.rescan()

    # ---------------------------------------------------------------- builders
    def _build_toolbar(self) -> ui.Toolbar:
        self.file_menu = ui.dropdown([(SAMPLE_KEY, "Bundled sample filter")], 0, self._pick_file, width=190)
        self.file_menu.set_tooltip_text("The filter being edited: local filters, the game's online filter cache, "
                                        "the bundled sample")
        self.back_btn = ui.icon_button("go-previous-symbolic", lambda: self.go_visit(-1),
                                       "Back to the filter opened before this one", small=True)
        self.forward_btn = ui.icon_button("go-next-symbolic", lambda: self.go_visit(1),
                                          "Forward to the filter opened after this one", small=True)
        self.more_btn = Gtk.MenuButton(icon_name="view-more-symbolic")
        self.more_btn.set_tooltip_text("Open a file, choose the filter folder, re-scan it")
        self.more_btn.update_property([Gtk.AccessibleProperty.LABEL], ["More filter file actions"])
        inner = self.more_btn.get_first_child()
        if isinstance(inner, Gtk.Button):             # same compact look as the arrows beside it
            ui.add_classes(inner, "flat small mt-icon")
        popover = Gtk.Popover()
        menu = ui.vbox(2, margin=6)

        def entry(text: str, fn: Callable[[], Any]) -> Gtk.Button:
            item = ui.button(text, lambda: (popover.popdown(), fn()), kind="flat", small=True)
            child = item.get_child()
            if isinstance(child, Gtk.Label):
                child.set_xalign(0.0)
            menu.append(item)
            return item

        entry("Open file…", self.open_file)
        entry("Choose folder…", self.choose_folder)
        self.game_folder_item = entry("Use game folder", self.clear_override)
        self.game_folder_item.set_visible(False)
        entry("Re-scan folder and reload from disk", self.rescan)
        popover.set_child(menu)
        self.more_btn.set_popover(popover)

        self.base_btn = ui.button("Back to base filter", self.back_to_base, small=True,
                                  tooltip="Leave the master filter views and return to the blocks of the open "
                                          "(base) filter in the Editor")
        self.scan_btn = ui.button("Scan loot", self.scan_ground, small=True,
                                  tooltip="Takes one screenshot of the game and reads the item labels on the ground. "
                                          "One scan per click; show the labels in game first.")
        self.copied_btn = ui.button("Use copied item", self.use_copied_item, small=True,
                                    tooltip="Reads the clipboard once: hover an item in game, press Ctrl+C, then "
                                            "click here to select that item")
        self.folder_btn = ui.button("Open folder", self.open_folder, small=True,
                                    tooltip="Show the loot filter folder in the file manager")
        self.folder_btn.set_sensitive(False)
        # three labels so that a narrow toolbar shortens the words around the state, never the state itself
        self.tiers_state = Gtk.Label()
        self.tiers_profile = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, max_width_chars=24)
        tiers_content = ui.hbox(4)
        tiers_content.append(Gtk.Label(label="Automated tiers:", ellipsize=Pango.EllipsizeMode.END))
        tiers_content.append(self.tiers_state)
        tiers_content.append(self.tiers_profile)
        self.tiers_btn = Gtk.ToggleButton(active=PREFS.get_bool("auto_retier"))
        self.tiers_btn.set_child(tiers_content)
        self.tiers_btn.add_css_class("small")
        self.tiers_btn.connect("toggled", lambda button: self._set_auto(button.get_active()))

        self.undo_btn = ui.icon_button("edit-undo-symbolic", self.undo, "Undo (Ctrl+Z)")
        self.redo_btn = ui.icon_button("edit-redo-symbolic", self.redo, "Redo (Ctrl+Shift+Z)")
        self.save_btn = ui.button("Save…", self.save, kind="primary", icon_name="document-save-symbolic")
        nav = ui.hbox(2)
        for widget in (self.back_btn, self.forward_btn, self.more_btn):
            widget.set_valign(Gtk.Align.CENTER)
            nav.append(widget)
        return ui.Toolbar(self.file_menu, nav, self.base_btn, self.scan_btn, self.copied_btn, self.folder_btn,
                          self.tiers_btn, end=[self.undo_btn, self.redo_btn, self.save_btn])

    def _build_options(self) -> Gtk.Widget:
        row = ui.hbox(10)
        self.apply_overrides = Gtk.CheckButton(label="Apply master overrides")
        self.apply_overrides.connect("toggled", lambda *_: self._apply_toggled())
        names = [p.name for p in self.profiles]
        self.profile_menu = ui.dropdown(names, names.index(self.profile.name), self._pick_profile, width=190)
        self.profile_menu.set_tooltip_text("Price thresholds and levelling rules used by automated tiers and by "
                                           "Preview base filter (edit them in the Tiers tab)")
        self.auto_area = Gtk.CheckButton(label="Auto area from Client.txt", active=PREFS.get_bool("auto_area", True))
        self.auto_area.set_tooltip_text("Read the current area and its level from the game's own log file while "
                                        "this page is open. Nothing is sent to the game.")
        self.auto_area.connect("toggled", lambda *_: self._area_toggled())
        self.area_level = Gtk.SpinButton.new_with_range(1, 100, 1)
        self.area_level.set_numeric(True)
        self.area_level.set_value(min(100, max(1, PREFS.get_int("area_level", 70) or 70)))
        self.area_level.set_tooltip_text("Area level used for AreaLevel rules in the label previews and in Test item")
        self.area_level.update_property([Gtk.AccessibleProperty.LABEL], ["Area level"])
        self.area_level.connect("value-changed", lambda *_: self._area_level_changed())
        self.online_btn = Gtk.MenuButton(label="My online filters")
        self.online_btn.set_tooltip_text("Filters you follow online, as the game cached them on this computer")
        self.online_popover = Gtk.Popover()
        self.online_list = ui.vbox(2, margin=8)
        self.online_popover.set_child(self.online_list)
        self.online_btn.set_popover(self.online_popover)
        self.area_label = ui.label("", ellipsize=True, xalign=1.0)
        for widget in (self.apply_overrides, ui.label("Master profile", "mt-caption"), self.profile_menu,
                       self.auto_area, ui.label("Area level", "mt-caption"), self.area_level, self.online_btn):
            widget.set_valign(Gtk.Align.CENTER)
            row.append(widget)
        return row

    def _build_status_line(self) -> Gtk.Widget:
        self.location_part = StatusPart("Looking for the loot filter folder…", kind="info")
        self.use_filter = ui.button("Use in PoE2", self.activate_filter, small=True)
        self.use_filter.set_sensitive(False)
        self.game_filter = StatusPart("PoE2 filter setting", kind="neutral", action=self.use_filter, expand=True)
        self.session_part = StatusPart("", kind="neutral")
        line = ui.hbox(16)
        line.append(self.location_part)
        line.append(self.game_filter)
        line.append(self.session_part)
        return line

    def _build_footer(self) -> Gtk.Widget:
        footer = ui.hbox(10, css="mt-footer")
        self.status_pill = ui.hbox(6, css="mt-status neutral")
        self.status_pill.append(ui.label("●", "mt-dot"))
        self.status_label = ui.label("", "mt-caption", ellipsize=True, hexpand=True)
        self.status_pill.append(self.status_label)
        self.status_pill.set_hexpand(True)
        self._status_kind = "neutral"
        footer.append(self.status_pill)
        footer.append(ui.label("Ctrl+S save · Ctrl+Z undo · Ctrl+H hide block", "mt-footer-hint"))
        return footer

    def _build_editor(self) -> Gtk.Widget:
        self.nav = ui.NavList([], self._pick_category)
        self.block_search = ui.search_entry("Filter blocks", lambda _t: self._fill_blocks(), width=200)
        self.block_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.block_list.add_css_class("mt-list")
        self.block_list.connect("row-selected", self._block_row_selected)
        list_box = ui.vbox(6)
        list_box.append(self.block_search)
        self.block_count = ui.caption("")
        list_box.append(self.block_count)
        list_box.append(ui.scrolled(self.block_list, css="mt-well"))
        list_box.set_size_request(290, -1)
        self.editor = BlockEditor(self)
        self.editor_states = ui.StateStack(ui.scrolled(self.editor, horizontal=True))
        self.editor_states.show_empty("Pick a block", "Choose a category on the left, then a block to edit its look.",
                                      icon_name="document-edit-symbolic")
        inner = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=True)
        inner.set_start_child(list_box)
        inner.set_end_child(self.editor_states)
        inner.set_resize_start_child(False)
        inner.set_shrink_start_child(False)
        inner.set_position(300)
        side = ui.vbox(6)
        side.append(ui.kicker("Categories"))
        side.append(self.nav)
        return ui.TwoPane(side, inner, side_width=180)

    def _build_master(self) -> Gtk.Widget:
        # ---- left: Items / Categories
        self.item_mode = ui.SegmentedControl([("items", "Items"), ("categories", "Categories")], 0, self._item_mode)
        self.item_mode.set_halign(Gtk.Align.FILL)
        self.item_mode.set_homogeneous(True)
        for toggle in self.item_mode.buttons:
            toggle.set_hexpand(True)
        self.item_search = ui.search_entry("Search items", lambda _t: self._fill_items(), width=160)
        self.item_note = ui.label("", "mt-caption", ellipsize=True, hexpand=True, max_chars=22)
        self.item_note_row = ui.hbox(6)
        self.item_note_row.append(self.item_note)
        self.item_note_row.append(ui.button("Show all items", self._clear_item_filter, small=True, kind="link"))
        self.item_note_row.set_visible(False)
        self.item_names: list[str] = []
        self._quiet_items = False
        self.item_store = Gtk.StringList()
        self.item_selection = Gtk.SingleSelection(model=self.item_store, autoselect=False, can_unselect=True)
        self.item_selection.connect("notify::selected", self._item_row_selected)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._item_row_setup)
        factory.connect("bind", self._item_row_bind)
        self.item_view = Gtk.ListView(model=self.item_selection, factory=factory)
        self.item_view.add_css_class("mt-list")
        self.item_view.update_property([Gtk.AccessibleProperty.LABEL], ["Items"])
        self.item_states = ui.StateStack(ui.scrolled(self.item_view, css="mt-well"))
        self.item_states.show_loading("Loading item names…")
        self.item_count = ui.label("", "mt-dim", ellipsize=True, max_chars=30)
        items_page = ui.vbox(6)
        items_page.append(self.item_search)
        items_page.append(self.item_note_row)
        items_page.append(self.item_states)
        items_page.append(self.item_count)
        self.category_nav = ui.NavList([], self._category_picked)
        categories_page = ui.vbox(6)
        categories_page.append(ui.caption("Categories of the open filter. Pick one to list the items it names.",
                                          max_chars=38))
        categories_page.append(ui.scrolled(self.category_nav, css="mt-well"))
        self.item_stack = Gtk.Stack(vexpand=True)
        self.item_stack.add_named(items_page, "items")
        self.item_stack.add_named(categories_page, "categories")
        left = ui.vbox(6)
        left.set_size_request(300, -1)
        left.append(self.item_mode)
        left.append(self.item_stack)

        # ---- right: saved overrides as chips
        self.override_name = _Selection(self._item_picked)
        self.override_search = ui.search_entry("Search overrides", lambda _t: self._fill_chips(), width=180)
        self.override_search.set_hexpand(True)
        self.override_count = ui.label("", "mt-muted")
        head = ui.hbox(10)
        head.append(ui.label("Master overrides", "mt-h3"))
        head.append(self.override_search)
        head.append(self.override_count)
        self.chips = ui.WrapBox(10, 8)
        self.chips_empty = ui.label("", "mt-muted", wrap=True)
        chip_box = ui.vbox(6)
        ui.set_margins(chip_box, 4, 2, 4, 2)
        chip_box.append(self.chips)
        chip_box.append(self.chips_empty)

        # ---- right: the selected item's override
        self.sel_icon = ui.ItemIcon(None, 30)
        self.sel_title = ui.label("No item selected", "mt-h3", ellipsize=True)
        self.sel_meta = ui.label("", "mt-caption", ellipsize=True)
        titles = ui.vbox(1)
        titles.set_hexpand(True)
        titles.append(self.sel_title)
        titles.append(self.sel_meta)
        self.preview_filter_name = ui.label("", "mt-muted", ellipsize=True, xalign=1.0)
        chosen = ui.hbox(10)
        chosen.append(self.sel_icon)
        chosen.append(titles)
        chosen.append(self.preview_filter_name)
        self.current_label = LabelPreview(height=92)
        self.proposed_label = LabelPreview(height=92)
        previews = ui.hbox(8)
        previews.set_homogeneous(True)
        for heading, drawing in (("Current label", self.current_label), ("With preference", self.proposed_label)):
            col = ui.vbox(3)
            col.append(ui.caption(heading))
            col.append(drawing)
            previews.append(col)
        self.ov_hidden = Gtk.CheckButton(label="Hide item")
        self.ov_color = Gtk.Entry(text=lf.OVERRIDE_DEFAULTS["color"], placeholder_text="#rrggbb", width_chars=8,
                                  max_width_chars=8)
        self.ov_size = Gtk.SpinButton.new_with_range(lf.OVERRIDE_SIZE_MIN, lf.OVERRIDE_SIZE_MAX, 1)
        self.ov_size.set_numeric(True)
        self.ov_size.set_value(lf.OVERRIDE_DEFAULTS["size"])
        self.ov_background = Gtk.Entry(placeholder_text="default", width_chars=8, max_width_chars=8)
        self.ov_border = Gtk.Entry(placeholder_text="none", width_chars=8, max_width_chars=8)
        self.ov_from_current = ui.button("Use current style", self._draft_from_current, small=True,
                                         tooltip="Start from the label this item has in the open filter, then change "
                                                 "only what you want")
        self._draft_loading = False
        controls = ui.WrapBox(14, 6)
        controls.append(self.ov_hidden)
        for text, widget, tip in (
                ("Text", self.ov_color, "Text colour as #rrggbb"),
                ("Size", self.ov_size, "Label font size, 18 to 45 (the game default is 32)"),
                ("Background", self.ov_background, "Background colour as #rrggbb; empty keeps the game default"),
                ("Border", self.ov_border, "Border colour as #rrggbb; empty draws no border")):
            widget.set_tooltip_text(tip)
            widget.update_property([Gtk.AccessibleProperty.LABEL], [tip])
            field = ui.hbox(6)
            field.append(ui.label(text, "mt-caption"))
            field.append(widget)
            controls.append(field)
        self.ov_color.connect("changed", self._preview_draft)
        self.ov_background.connect("changed", self._preview_draft)
        self.ov_border.connect("changed", self._preview_draft)
        self.ov_size.connect("value-changed", self._preview_draft)
        self.ov_hidden.connect("toggled", self._preview_draft)
        self.override_hint = ui.label("", "mt-caption", ellipsize=True)
        self.override_hint.set_hexpand(True)
        self.ov_save = ui.button("Save item preference", self._save_override)
        self.ov_remove = ui.button("Remove preference", lambda: self._save_override(remove=True))
        self.ov_apply = ui.button("Apply Master Override to open filter", self._apply_and_save, kind="primary",
                                  tooltip="Write every saved override into the open filter and review the diff "
                                          "before saving")
        actions = ui.hbox(8)
        actions.append(self.ov_save)
        actions.append(self.ov_remove)
        actions.append(self.ov_from_current)
        actions.append(self.override_hint)
        actions.append(self.ov_apply)
        self._panel_details = (previews, controls, actions)
        self.override_panel = ui.Card(chosen, previews, controls, actions)

        right = ui.vbox(8)
        right.set_hexpand(True)
        right.append(head)
        right.append(ui.scrolled(chip_box, min_height=64))
        right.append(self.override_panel)
        box = ui.hbox(14)
        box.append(left)
        box.append(right)
        ui.set_margins(box, 2, 2)
        return box

    def _build_tiers(self) -> Gtk.Widget:
        self.profile_name = ui.entry_row("Profile name", self.profile.name, None, width=220)
        self.unit = ui.SegmentedControl([(k, v) for k, v in lf.CURRENCY_UNITS.items()],
                                        list(lf.CURRENCY_UNITS).index(self.profile.unit), self._unit_changed)
        self.thresholds = {}
        rows = []
        for tier in ("s", "a", "b", "c"):
            row = ui.spin_row(f"Tier {tier.upper()} from", 0, 1_000_000, self.profile.thresholds.get(tier, 0),
                              lambda _v: self._retier_preview(), step=0.1, digits=2,
                              hint=lf.TIER_NAMES[tier])
            self.thresholds[tier] = row
            rows.append(row)
        self.hide_low = ui.switch_row("Hide tier D", self.profile.hide_low, lambda _v: self._retier_preview(),
                                      hint="Items worth less than the tier C minimum")
        self.sockets_row = ui.spin_row("Exceptional sockets from", 1, 6, self.profile.exceptional_sockets, None,
                                       hint="Items with at least this many sockets get their own style")
        self.rares_row = ui.switch_row("Show rare gear", self.profile.show_rares, None)
        self.magic_row = ui.spin_row("Show magic gear below area level", 1, 100, self.profile.magic_until_area, None)
        self.normal_row = ui.spin_row("Show normal gear below area level", 1, 100, self.profile.normal_until_area, None)
        self.quality_row = ui.spin_row("Highlight quality from", 1, 30, self.profile.min_quality, None)
        self.filename_row = ui.entry_row("File name", self.profile.filename, None, width=220)
        prof_buttons = ui.hbox(6)
        prof_buttons.append(ui.button("Save profile", self._save_profile, small=True))
        prof_buttons.append(ui.button("Save as new", lambda: self._save_profile(new=True), small=True))
        prof_buttons.append(ui.button("Delete", self._delete_profile, kind="danger", small=True))
        form = ui.vbox(12)
        form.append(ui.form_group("Master profile", self.profile_name, prof_buttons,
                                  description="Pick the profile in the options row above; edit and save it here."))
        form.append(ui.form_group("Price thresholds", ui.form_row("Unit", self.unit), *rows, self.hide_low,
                                  description="Stackable items are sorted into tiers by their market value."))
        form.append(ui.form_group("Other rules", self.sockets_row, self.rares_row, self.magic_row, self.normal_row,
                                  self.quality_row, self.filename_row))
        form.set_size_request(400, -1)

        self.price_banner = ui.StaleBanner("bundled", None, on_refresh=self.refresh_prices)
        self.tier_badges = ui.hbox(6)
        self.price_table = ui.DataTable(
            [ui.Column("name", "Item", expand=True),
             ui.Column("category", "Category", width=110),
             ui.Column("value", "Value", numeric=True, format=lambda v: ui.format_number(v)),
             ui.Column("tier", "Tier", width=60, css=lambda r: "mt-gold" if r["tier"] in ("S", "A") else None)],
            sort=("value", True), empty_text="No prices yet", compact=True, min_height=90)
        self.price_states = ui.StateStack(self.price_table)
        self.price_states.show_loading("Loading prices…", "core.economy: live, then cached, then the bundled snapshot")
        self.auto_switch = Gtk.Switch(active=PREFS.get_bool("auto_retier"), valign=Gtk.Align.CENTER)
        self.auto_switch.connect("notify::active", lambda *_: self._set_auto(self.auto_switch.get_active()))
        actions = ui.hbox(8)
        actions.append(ui.button("Re-tier open filter", self.retier_open, icon_name="view-sort-descending-symbolic"))
        actions.append(ui.spacer())
        actions.append(ui.button("Preview base filter", self.generate, kind="primary", icon_name="document-new-symbolic"))
        auto = ui.form_row("Automated tiers: re-tier hourly while open", self.auto_switch,
                           "Refreshes prices every hour and proposes tier changes for review; never saves on its own")
        right = ui.vbox(8)
        right.set_hexpand(True)
        right.append(self.price_banner)
        right.append(self.tier_badges)
        right.append(ui.Card(self.price_states, title="Tier preview", kind="flush"))
        right.append(auto)
        right.append(actions)
        box = ui.hbox(18)
        box.append(ui.scrolled(form, hexpand=False))
        box.append(right)
        ui.set_margins(box, 2, 2)
        return box

    def _build_test(self) -> Gtk.Widget:
        self.item_view_text = Gtk.TextView(monospace=True)
        self.item_view_text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.item_view_text.get_buffer().set_text(SAMPLE_ITEM)
        self.test_area_note = ui.caption("")
        buttons = ui.hbox(8)
        buttons.append(ui.button("Paste from clipboard", self.paste_item, icon_name="edit-paste-symbolic"))
        buttons.append(ui.button("Find matching block", self.test_item, kind="primary", icon_name="edit-find-symbolic"))
        left = ui.vbox(8)
        left.set_size_request(380, -1)
        left.append(ui.scrolled(self.item_view_text, min_height=140, css="mt-textframe", hexpand=False))
        left.append(self.test_area_note)
        left.append(buttons)
        self.test_preview = LabelPreview(height=130)
        self.test_title = ui.heading("", 3)
        self.test_detail = ui.label("", "mt-muted", wrap=True)
        self.test_uncertain = ui.label("", "mt-dim", wrap=True)
        self.test_open = ui.button("Show in editor", self._open_tested, small=True)
        self.test_open.set_halign(Gtk.Align.START)
        result = ui.vbox(8)
        result.append(ui.well(self.test_preview))
        result.append(self.test_title)
        result.append(self.test_detail)
        result.append(self.test_uncertain)
        result.append(self.test_open)
        self.test_states = ui.StateStack(ui.Card(result, title="Result"))
        self.test_states.show_empty("Test an item", "Paste a copied item and press Find matching block.",
                                    icon_name="edit-find-symbolic")
        self.tested_block: Optional[int] = None
        box = ui.hbox(18)
        box.append(left)
        box.append(self.test_states)
        ui.set_margins(box, 2, 2)
        return box

    def _build_history(self) -> Gtk.Widget:
        self.log_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.log_list.add_css_class("mt-list")
        log_actions = ui.hbox(6)
        log_actions.append(ui.button("Undo", self.undo, small=True, icon_name="edit-undo-symbolic"))
        log_actions.append(ui.button("Redo", self.redo, small=True, icon_name="edit-redo-symbolic"))
        log_card = ui.Card(ui.scrolled(self.log_list, min_height=120), log_actions, title="This session",
                           subtitle="Every edit is one undo step")
        log_card.set_size_request(360, -1)
        self.backup_table = ui.DataTable(
            [ui.Column("label", "Saved", expand=True), ui.Column("size", "Size", numeric=True,
                                                                 format=lambda v: ui.format_compact(v) + "B")],
            empty_text="No saved versions yet", on_select=lambda _r: self._backup_selected(), min_height=120)
        self.backup_restore = ui.button("Restore into editor", self.restore_backup, small=True)
        self.backup_compare = ui.button("Compare with current", self.compare_backup, small=True)
        backup_actions = ui.hbox(6)
        backup_actions.append(self.backup_compare)
        backup_actions.append(self.backup_restore)
        self.backup_note = ui.caption("", wrap=True)
        backup_card = ui.Card(self.backup_table, self.backup_note, backup_actions, title="Saved versions",
                              subtitle="A copy of the previous file is kept before every save")
        backup_card.set_hexpand(True)
        box = ui.hbox(18)
        box.append(log_card)
        box.append(backup_card)
        ui.set_margins(box, 2, 2)
        self._backup_selected()
        return box

    # ---------------------------------------------------------------- status line (bottom left)
    def set_status(self, text: str, kind: str = "neutral", *, default: bool = False) -> None:
        """What to do next, or what the last action did. ``default`` marks the standing hint of a tab,
        which the next tab change replaces; results of actions stay until something else happens."""
        self._status_default = default
        self.status_label.set_text(text)
        self.status_label.set_tooltip_text(text)
        if kind != self._status_kind:
            self.status_pill.remove_css_class(self._status_kind)
            self.status_pill.add_css_class(kind)
            self._status_kind = kind

    def _tab_state(self) -> None:
        tab = self.tabs.value
        self.base_btn.set_sensitive(tab != "editor")
        self.base_btn.set_tooltip_text("You are looking at the base filter's blocks" if tab == "editor" else
                                       "Leave the master filter views and return to the blocks of the open "
                                       "(base) filter in the Editor")
        self.set_status(TAB_HINTS.get(tab, ""), default=True)

    def back_to_base(self) -> None:
        self.tabs.set_value("editor")

    # ---------------------------------------------------------------- visited filters (back / forward)
    def go_visit(self, delta: int) -> None:
        target = self.visits.target(delta)
        if target is None:
            return

        def go():
            self.visits.move(delta)
            self.file_menu.set_options(self._file_options(), target)
            self._open_choice(target)
        self._confirm_discard(go)

    def _sync_visits(self) -> None:
        self.back_btn.set_sensitive(self.visits.can_back)
        self.forward_btn.set_sensitive(self.visits.can_forward)

    # ---------------------------------------------------------------- folder, online filters
    def open_folder(self) -> None:
        folder = self.location.folder if self.location else None
        if folder is None:
            self.set_status("No loot filter folder is known yet. Use Choose folder… first.", "warning")
            return
        gfile = Gio.File.new_for_path(str(folder))

        def failed(message: str) -> None:
            self.set_status(f"Could not open {folder} in the file manager: {message}", "error")

        def launched(launcher, result):
            try:
                launcher.launch_finish(result)
                self.set_status(f"Opened {folder} in the file manager.", "success")
            except GLib.Error as error:
                failed(error.message)
        try:
            root = self.get_root()
            Gtk.FileLauncher.new(gfile).launch(root if isinstance(root, Gtk.Window) else None, None, launched)
        except Exception as error:                    # noqa: BLE001 - older GTK: plain URI launch
            try:
                Gio.AppInfo.launch_default_for_uri(gfile.get_uri(), None)
            except GLib.Error as exc:
                failed(exc.message or str(error))

    def _fill_online(self) -> None:
        ui.clear(self.online_list)
        online = [f for f in self.files if f.online]
        if not online:
            note = ui.label("No online filters are cached on this computer.\nFollow a filter on the official site, "
                            "pick it once in the game's options, and the game keeps a copy in the OnlineFilters "
                            "folder next to your local filters. This app only reads that copy.", "mt-caption",
                            wrap=True, max_chars=46)
            self.online_list.append(note)
            return
        self.online_list.append(ui.label("Cached by the game · opened as read-only copies", "mt-caption"))
        for info in online:
            def pick(path=info.path):
                self.online_popover.popdown()
                self._confirm_discard(lambda: (self.file_menu.set_options(self._file_options(), str(path)),
                                               self._open_choice(str(path))))
            item = ui.button(info.name, pick, kind="flat", small=True)
            child = item.get_child()
            if isinstance(child, Gtk.Label):
                child.set_xalign(0.0)
            self.online_list.append(item)

    # ---------------------------------------------------------------- area and level from the game log
    def _area_level(self) -> int:
        return int(self.area_level.get_value())

    def _area_toggled(self) -> None:
        active = self.auto_area.get_active()
        PREFS.set("auto_area", active)
        if active:
            self._area_note, self._area_tip = "", ""
            self._area_start()
        else:
            self._area_stop()
        self._sync_area_label()
        self._area_views()

    def _area_level_changed(self) -> None:
        if self._quiet:
            return
        PREFS.set("area_level", self._area_level())
        self._sync_area_label()
        self._area_views()

    def _area_views(self) -> None:
        if hasattr(self, "tabs") and self.tabs.value == "master":
            self.refresh_override_preview()

    def _sync_area_label(self) -> None:
        auto = self.auto_area.get_active()
        level = self._area_level()
        known = auto and self.area is not None
        if known and self.area.level:
            text, tip = self.area.label, f"Read from {self._area_watch.path}" if self._area_watch else ""
        elif known and self.area.label:
            text, tip = f"{self.area.label} — level {level} (set by hand)", "The log named the area but not its level"
        elif auto:
            text, tip = (self._area_note or "Reading Client.txt…"), self._area_tip
        else:
            text, tip = f"Area level {level} (set by hand)", "Tick Auto area to read it from the game's log"
        self.area_label.set_text(text)
        self.area_label.set_tooltip_text(tip or None)
        if known and self.area.label:                 # a real area reads as data, a note as a note
            self.area_label.remove_css_class("mt-muted")
        else:
            self.area_label.add_css_class("mt-muted")
        self.area_level.set_sensitive(not (known and self.area.level))
        if hasattr(self, "test_area_note"):
            self.test_area_note.set_text(f"AreaLevel rules use level {level} (options row above).")

    def _area_start(self) -> None:
        if self._area_source or not self.auto_area.get_active() or not self.get_mapped():
            return
        self._area_poll()
        self._area_source = GLib.timeout_add_seconds(AREA_POLL_SECONDS, self._area_poll)

    def _area_stop(self) -> None:
        if self._area_source:
            GLib.source_remove(self._area_source)
            self._area_source = 0

    def _area_poll(self) -> bool:
        """Passive read of the game's log, off the GTK thread, only while the page is on screen."""
        if self._area_busy:
            return True
        self._area_busy = True
        known = self._area_watch

        def work():
            watch = known
            if watch is None:
                path, why = lf.find_client_log()
                if path is None:
                    return None, None, why
                watch = lf.AreaWatch(path)
            return watch, watch.poll(), watch.error

        def done(result):
            self._area_busy = False
            watch, state, note = result
            if not self.auto_area.get_active():
                return
            if watch is None:
                # game discovery is not repeated every few seconds: ticking the box again looks once more
                self._area_note, self._area_tip = "No Client.txt found — area level set by hand", note
                self.area = None
                self._area_stop()
            else:
                self._area_watch = watch
                if state is None:
                    self._area_note = (f"Client.txt unreadable: {note}" if note else
                                       "Client.txt names no area yet — enter one in game" if watch.exists else
                                       "Waiting for Client.txt (start the game)")
                    self._area_tip = str(watch.path)
                changed = state != self.area
                self.area = state
                if state is not None and state.level and state.level != self._area_level():
                    self._quiet = True
                    try:
                        self.area_level.set_value(min(100, max(1, state.level)))
                    finally:
                        self._quiet = False
                    changed = True
                if changed:
                    self._area_views()
            self._sync_area_label()

        def failed(error):
            self._area_busy = False
            self._area_note, self._area_tip = "Client.txt could not be read — area level set by hand", str(error)
            self._sync_area_label()

        ui.run_async(work, done, failed)
        return True

    # ---------------------------------------------------------------- master filter: items and categories
    def _load_names(self) -> None:
        """Base names and their class labels from the bundled game data (worker thread)."""
        self.names_state = "loading"

        def work():
            from core import gamedata
            db = gamedata.default()
            classes = {b.name: db.class_name(b.cls, plural=True) for b in db.bases()}
            classes.update({item.name: db.class_name(item.cls, plural=True) for item in db.items()})
            return classes

        def done(classes):
            self.base_classes = classes
            self.names_state = "ready"
            self._refresh_catalog()
            self._sync_panel()
            if self.tabs.value == "master":
                self.refresh_override_preview()

        def failed(error):
            # the names the open filter lists itself still work; say why the rest is missing
            self.names_state = f"The bundled item names could not be loaded: {error}"
            self._refresh_catalog()
            self._fill_items()

        ui.run_async(work, done, failed)

    @property
    def base_names(self) -> list[str]:
        return [item.name for item in self.catalog]

    def _refresh_catalog(self) -> None:
        doc = self.session.doc
        key = (id(self.base_classes), tuple(lf.filter_base_names(doc)))
        if key != self._catalog_key:
            self._catalog_key = key
            self.catalog = lf.item_catalog(doc, self.base_classes)
            self._fill_items()
        self._fill_categories()

    def _item_row_setup(self, _factory, list_item) -> None:
        box = ui.hbox(9)
        picture = ui.ItemIcon(None, 22)
        name = ui.label("", ellipsize=True, hexpand=True, max_chars=24)
        mark = ui.label("●", "mt-gold")
        mark.set_tooltip_text("Has a master override")
        box.append(picture)
        box.append(name)
        box.append(mark)
        box.parts = (picture, name, mark)
        list_item.set_child(box)

    def _item_row_bind(self, _factory, list_item) -> None:
        text = list_item.get_item().get_string()
        box = list_item.get_child()
        picture, name, mark = box.parts
        picture.set_key(text)
        name.set_text(text)
        box.set_tooltip_text(" · ".join(part for part in (text, self.base_classes.get(text, "")) if part))
        mark.set_visible(text in self.overrides)

    def _item_row_selected(self, selection, _pspec) -> None:
        if self._quiet_items:
            return
        chosen = selection.get_selected_item()
        if chosen is not None and chosen.get_string() != self.override_name.get_value():
            self.override_name.set_value(chosen.get_string())

    def _fill_items(self) -> None:
        if not hasattr(self, "item_store"):
            return
        only = self.item_only
        self.item_note_row.set_visible(only is not None)
        if only is not None:
            self.item_note.set_text(only[0])
            self.item_note.set_tooltip_text(only[0])
        needle = self.item_search.get_text().strip()
        rows = lf.search_catalog(self.catalog, needle, only=only[1] if only is not None else None)
        names = [row.name for row in rows]
        selected = self.override_name.get_value()
        self._quiet_items = True
        try:
            self.item_store.splice(0, self.item_store.get_n_items(), names)
            self.item_selection.set_selected(names.index(selected) if selected in names
                                             else Gtk.INVALID_LIST_POSITION)
        finally:
            self._quiet_items = False
        self.item_names = names
        total = len(self.catalog)
        self.item_count.set_text(f"{len(names):,} of {total:,} items" if len(names) != total else f"{total:,} items")
        if names:
            self.item_states.show_content()
        elif self.names_state == "loading" and only is None:
            self.item_states.show_loading("Loading item names…")
        elif only is not None and not only[1] and only[2]:
            category = only[2]
            self.item_states.show_empty(
                "No named items", f"{category} matches by class, rarity or other rules, not by base name.",
                action=ui.button("Open in Editor", lambda: self._open_category(category), small=True))
        elif needle:
            self.item_states.show_empty("No item matches", "Try fewer letters, or copy the item in game and click "
                                        "Use copied item.")
        elif self.names_state not in ("loading", "ready"):
            self.item_states.show_error("Item names unavailable", self.names_state, on_retry=self._load_names)
        else:
            self.item_states.show_empty("No items", "The open filter names no items.")

    def _fill_categories(self) -> None:
        self.category_nav.clear_items()
        self._categories = {info.name: info for info in lf.category_items(self.session.doc)}
        for info in self._categories.values():
            count = f"{len(info.items)} item{'s' if len(info.items) != 1 else ''}" if info.items else "by rule"
            self.category_nav.add_item(info.name, info.name, count,
                                       tooltip=f"{info.blocks} block(s), {info.hidden} hidden")

    def _item_mode(self, value) -> None:
        if value:
            self.item_stack.set_visible_child_name(value)

    def _category_picked(self, name) -> None:
        info = self._categories.get(name)
        self.category_nav.select(None)                # so the same category can be picked again later
        if info is None:
            return
        self._restrict_items(f"Category · {name} · {len(info.items)} named item(s)", info.items, name)
        if info.items:
            self.set_status(f"{name}: {len(info.items)} named item(s). Pick one to configure its override.")
        else:
            self.set_status(f"{name} has no named items: its blocks match by class, rarity or other rules. "
                            "Edit them in the Editor.", "info")

    def _restrict_items(self, caption: str, names: Sequence[str], category: Optional[str] = None) -> None:
        self.item_only = (caption, tuple(names), category)
        if self.item_search.get_text():
            self.item_search.set_text("")
        self.item_mode.set_value("items")
        self._fill_items()

    def _clear_item_filter(self) -> None:
        self.item_only = None
        self._fill_items()

    def _open_category(self, category: str) -> None:
        self.selected_category = category
        self.selected_index = None
        self.tabs.set_value("editor")
        self.refresh_all()

    # ---------------------------------------------------------------- master filter: overrides
    def _load_overrides(self) -> dict:
        saved = PREFS.get_dict("item_overrides")
        out = {}
        for name, spec in saved.items():
            try:
                out.update(lf.normalize_overrides({name: spec}))
            except (ValueError, AttributeError, TypeError):
                continue                               # a hand-edited bad entry must not break the page
        return out

    def _base_doc(self) -> lf.FilterDocument:
        """The open filter without our override section: what "Current label" compares against."""
        text = self.session.text
        if not lf.has_item_overrides(text):
            return self.session.doc
        if self._base_doc_cache[0] != text or self._base_doc_cache[1] is None:
            try:
                doc = lf.FilterDocument.parse(lf.with_item_overrides(text, {}))
            except ValueError:
                doc = self.session.doc
            self._base_doc_cache = (text, doc)
        return self._base_doc_cache[1]

    def _copied_item(self, name: str) -> Any:
        return self._copied[1] if self._copied is not None and self._copied[0] == name else None

    def _rarity_for(self, name: str) -> str:
        item = self._copied_item(name)
        if item is not None and item.rarity in lf.RARITY_TEXT:
            return item.rarity
        cls = self.base_classes.get(name, "")
        return "Currency" if "Currency" in cls else "Gem" if "Gem" in cls else "Normal"

    def _current_match(self, name: str) -> lf.MatchResult:
        """Which block catches ``name`` today: the copied item itself when that is what was picked,
        otherwise a plain (normal rarity) drop of that base."""
        item = self._copied_item(name)
        if item is not None:
            attrs = lf.item_attributes(item, self._area_level())
        else:
            attrs = lf.item_attributes({"base_type": name, "item_class": self.base_classes.get(name)},
                                       self._area_level())
        return lf.match_item(self._base_doc(), attrs)

    def _draft(self) -> dict:
        spec = {"color": self.ov_color.get_text().strip(), "size": self.ov_size.get_value_as_int(),
                "hide": self.ov_hidden.get_active()}
        for key, entry in (("background", self.ov_background), ("border", self.ov_border)):
            if entry.get_text().strip():
                spec[key] = entry.get_text().strip()
        return spec

    def _load_draft(self, spec: dict) -> None:
        self._draft_loading = True
        try:
            self.ov_color.set_text(str(spec.get("color", lf.OVERRIDE_DEFAULTS["color"])))
            self.ov_size.set_value(spec.get("size", lf.OVERRIDE_DEFAULTS["size"]))
            self.ov_hidden.set_active(bool(spec.get("hide", False)))
            self.ov_background.set_text(str(spec.get("background", "")))
            self.ov_border.set_text(str(spec.get("border", "")))
        finally:
            self._draft_loading = False

    def _item_picked(self, name: str) -> None:
        self._load_draft(self.overrides.get(name) or lf.OVERRIDE_DEFAULTS)
        self._sync_panel()
        self.refresh_override_preview()
        self._sync_chip_selection()
        self._sync_item_selection(scroll=True)
        saved = "Change its override and save it" if name in self.overrides else "Set its look, then Save item preference"
        self.set_status(f"{name}: {saved}.")

    def _sync_panel(self) -> None:
        """Header and button states of the override editor for the current selection."""
        name = self.override_name.get_value()
        for widget in self._panel_details:            # previews, controls and actions need an item
            widget.set_visible(bool(name))
        self.ov_remove.set_sensitive(bool(name) and name in self.overrides)
        self.preview_filter_name.set_text(f"Open filter · {self.session.name}")
        if not name:
            self.sel_icon.set_key(None)
            self.sel_title.set_text("No item selected")
            self.sel_meta.set_text("Pick an item on the left, an override above, Scan loot or Use copied item.")
            return
        self.sel_icon.set_key(name)
        self.sel_title.set_text(name)
        cls = self.base_classes.get(name, "")
        state = "override saved" if name in self.overrides else "no override yet"
        item = self._copied_item(name)
        copied = f"current label is for the copied {(item.rarity or '').lower()} item".replace("  ", " ")             if item is not None else ""
        self.sel_meta.set_text(" · ".join(part for part in (cls, state, copied) if part))

    def _sync_item_selection(self, scroll: bool = False) -> None:
        name = self.override_name.get_value()
        index = self.item_names.index(name) if name in self.item_names else Gtk.INVALID_LIST_POSITION
        self._quiet_items = True
        try:
            self.item_selection.set_selected(index)
        finally:
            self._quiet_items = False
        if scroll and index != Gtk.INVALID_LIST_POSITION and hasattr(self.item_view, "scroll_to"):
            self.item_view.scroll_to(index, Gtk.ListScrollFlags.NONE, None)

    def refresh_override_preview(self) -> None:
        """Current label (the open filter without our overrides, at the chosen area level) next to the draft."""
        name = self.override_name.get_value()
        self.preview_filter_name.set_text(f"Open filter · {self.session.name}")
        if not name:
            self.match_hint = ""
            self.override_hint.set_text("")
            return
        match = self._current_match(name)
        self.current_label.set_label(match.style, name, self._rarity_for(name))
        self.match_hint = "Some rules need additional item or area details." if match.uncertain else ""
        self._preview_draft()

    def _preview_draft(self, *_args) -> None:
        name = self.override_name.get_value()
        if self._draft_loading or not name:
            return
        try:
            style = lf.override_style(self._draft())
        except ValueError as error:
            self.override_hint.set_text(str(error))
            self.override_hint.set_tooltip_text(str(error))
            self.ov_save.set_sensitive(False)
            return
        self.ov_save.set_sensitive(True)
        self.proposed_label.set_label(style, name)
        self.override_hint.set_text(self.match_hint)
        self.override_hint.set_tooltip_text(self.match_hint or None)

    def _draft_from_current(self) -> None:
        name = self.override_name.get_value()
        if not name:
            return
        match = self._current_match(name)
        self._load_draft(lf.override_from_style(match.style, self._rarity_for(name)))
        self._preview_draft()
        where = f"block {match.block.index + 1} ({match.block.title})" if match.block is not None else "the game default"
        self.set_status(f"{name}: draft copied from {where}. Change what you want, then Save item preference.")

    def _fill_chips(self) -> None:
        needle = self.override_search.get_text().strip().casefold()
        self.chips.clear()
        self._chips = {}
        selected = self.override_name.get_value()
        for name in sorted(self.overrides, key=str.casefold):
            if needle and needle not in name.casefold():
                continue
            chip = OverrideChip(name, lf.override_style(self.overrides[name]), selected=name == selected,
                                on_pick=self.override_name.set_value, on_remove=self._remove_override)
            self._chips[name] = chip
            self.chips.append(chip)
        total = len(self.overrides)
        self.override_count.set_text(f"{len(self._chips)} of {total}" if needle else
                                     f"{total} override{'s' if total != 1 else ''}")
        if not total:
            self.chips_empty.set_text("No master overrides yet. Pick an item on the left, set its look below and "
                                      "press Save item preference.")
        elif not self._chips:
            self.chips_empty.set_text("No saved override matches the search.")
        self.chips_empty.set_visible(not self._chips)
        self.chips.set_visible(bool(self._chips))

    def _sync_chip_selection(self) -> None:
        selected = self.override_name.get_value()
        for name, chip in self._chips.items():
            if chip.button.get_active() != (name == selected):
                chip.button.set_active(name == selected)

    def _store_overrides(self, updated: dict, message: str) -> None:
        PREFS.set("item_overrides", updated)
        self.overrides = updated
        self._fill_chips()
        self._fill_items()                            # the "has an override" marks
        self._sync_panel()
        applied = ""
        if lf.has_item_overrides(self.session.text):
            # the working copy carries the override section: keep it in step (one undo step, saved only by you)
            try:
                text = lf.with_item_overrides(self.session.text, updated)
                if self.session.replace_text("Update master overrides", text):
                    self.refresh_all()
                    applied = " The open filter's working copy was updated; Save writes it."
            except ValueError as error:
                applied = f" The open filter was not updated: {error}"
        elif updated:
            applied = " Tick Apply master overrides to put the overrides into the open filter."
        self.set_status(message + applied, "success")

    def _save_override(self, remove: bool = False) -> bool:
        name = self.override_name.get_value()
        if not name:
            self.set_status("Pick an item first.", "warning")
            return False
        updated = dict(self.overrides)
        if remove:
            if name not in updated:
                self.set_status(f"{name} has no saved preference.", "warning")
                return False
            updated.pop(name)
        else:
            try:
                updated.update(lf.normalize_overrides({name: self._draft()}))
            except ValueError as error:
                self.set_status(str(error), "warning")
                ui.toast(self, str(error), "warning")
                return False
        self._store_overrides(updated, f"Removed the preference for {name}." if remove else
                              f"Saved the preference for {name}.")
        if remove:
            self._load_draft(lf.OVERRIDE_DEFAULTS)
            self.refresh_override_preview()
        return True

    def _remove_override(self, name: str) -> None:
        if name not in self.overrides:
            return
        updated = {key: value for key, value in self.overrides.items() if key != name}
        self._store_overrides(updated, f"Removed the override for {name}.")
        if name == self.override_name.get_value():
            self._load_draft(lf.OVERRIDE_DEFAULTS)
            self.refresh_override_preview()

    def _apply_toggled(self) -> None:
        """Apply master overrides: put the saved overrides into (or take them out of) the working copy."""
        if self._quiet:
            return
        want = self.apply_overrides.get_active()
        if want and not self.overrides:
            self.set_status("No master overrides are saved yet: pick an item and press Save item preference.", "warning")
            self._sync_apply()
            return
        try:
            text = lf.with_item_overrides(self.session.text, self.overrides if want else {})
            self.session.replace_text("Apply master overrides" if want else "Remove master overrides", text)
        except ValueError as error:
            ui.toast(self, str(error), "warning")
            self.set_status(str(error), "warning")
            self._sync_apply()
            return
        self.refresh_all()
        count = len(self.overrides)
        self.set_status(f"{count} master override(s) are now in the working copy. Review them, then Save." if want else
                        "Master overrides removed from the working copy: back to the base filter. Save writes it.",
                        "success")

    def _sync_apply(self, text: Optional[str] = None) -> None:
        text = self.session.text if text is None else text
        present = lf.has_item_overrides(text)
        self._quiet = True
        try:
            self.apply_overrides.set_active(present)
        finally:
            self._quiet = False
        if present and lf.applied_item_overrides(text) != self.overrides:
            tip = ("The open filter carries an override section that differs from your saved overrides. Untick and "
                   "tick again (or save a preference) to rewrite it.")
        elif present:
            tip = "The saved overrides are written at the top of the open filter. Untick to take them out."
        else:
            tip = "Write the saved overrides at the top of the open filter (an undoable edit; nothing is saved yet)."
        self.apply_overrides.set_tooltip_text(tip)

    def _apply_and_save(self) -> None:
        name = self.override_name.get_value()
        if name:
            try:
                draft = lf.normalize_override(self._draft())
            except ValueError as error:
                self.set_status(str(error), "warning")
                ui.toast(self, str(error), "warning")
                return
            if draft != self.overrides.get(name, lf.OVERRIDE_DEFAULTS) and not self._save_override():
                return
        if not self.overrides:
            self.set_status("No master overrides are saved yet: pick an item and press Save item preference.", "warning")
            return
        try:
            text = lf.with_item_overrides(self.session.text, self.overrides)
            self.session.replace_text("Apply master item overrides", text)
        except ValueError as error:
            ui.toast(self, str(error), "warning")
            self.set_status(str(error), "warning")
            return
        self.refresh_all()
        self.tabs.set_value("editor")
        self.save()

    # ---------------------------------------------------------------- scan loot / copied item (one read per click)
    def scan_ground(self) -> None:
        """One click = one screenshot of the game = one OCR pass. Nothing repeats and no key is sent."""
        if self._scanning:
            return
        from core import ocr
        from tools.scans import capture_manager
        manager = capture_manager(self.ctx)
        known = self.base_names or list(self.base_classes)
        window = self.get_root()
        self._scanning = True
        self.scan_btn.set_sensitive(False)
        self.set_status("Scanning the game once for ground labels…", "info")
        if isinstance(window, Gtk.Window):
            window.set_visible(False)                 # keep our own window out of the screenshot

        def work():
            state = manager.state()
            if not state.available:
                state = manager.request_access()
            if not state.available:
                raise ValueError(state.detail)
            frame = manager.grab_game()               # the one screenshot of this click
            lines: list[str] = []
            for variant in _scan_variants(ocr):       # the same frame read for light and for dark label text
                lines += [line.text for line in ocr.recognize(frame.pixels, psm=11, variants=[variant]).lines]
            return lf.ground_label_names(lines, known)

        def finish(names, error=None):
            self._scanning = False
            self.scan_btn.set_sensitive(True)
            if isinstance(window, Gtk.Window):
                window.present()
            if error is not None:
                self.set_status(f"Scan failed: {error}", "error")
                return
            if not names:
                self.set_status("No known item labels were recognised. Show the ground labels in game, then press "
                                "Scan loot again.", "warning")
                return
            self.tabs.set_value("master")
            self._restrict_items(f"Scan results · {len(names)} item{'s' if len(names) != 1 else ''}", names)
            shown = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
            self.set_status(f"Scan found {shown}. Pick an item to configure its override.", "success")

        GLib.timeout_add(150, lambda: (ui.run_async(work, finish, lambda e: finish([], e)), False)[1])

    def use_copied_item(self) -> None:
        """One click = one clipboard read. The copied item becomes the selected item."""
        from core import clipboard
        from core.item import try_parse_item
        self.copied_btn.set_sensitive(False)

        def done(read):
            self.copied_btn.set_sensitive(True)
            text = getattr(read, "text", "") or ""
            item = try_parse_item(text) if text else None
            if item is None:
                reason = getattr(read, "error", None) or getattr(read, "prompt", None) or \
                    "The clipboard does not hold a copied item."
                self.set_status(f"{reason} Hover an item in game, press Ctrl+C, then click Use copied item again.",
                                "warning")
                return
            attrs = lf.item_attributes(item, self._area_level())
            name = attrs.get("BaseType") or item.name
            if not name:
                self.set_status("The copied item has no base name to configure.", "warning")
                return
            self.item_view_text.get_buffer().set_text(text)       # ready for Test item as well
            self._copied = (name, item)
            self.tabs.set_value("master")
            self.item_only = None
            if self.item_search.get_text():
                self.item_search.set_text("")
            self.item_mode.set_value("items")
            self._fill_items()
            self.override_name.set_value(name)
            self.set_status(f"Copied item: {name}. Set its look, then Save item preference "
                            "(Test item shows which block catches this exact item).", "success")

        def failed(error):
            self.copied_btn.set_sensitive(True)
            self.set_status(f"Clipboard unavailable: {error}", "error")

        ui.run_async(lambda: clipboard.read_clipboard(source="manual"), done, failed)

    # ---------------------------------------------------------------- automated tiers
    def _sync_tiers_button(self) -> None:
        active = PREFS.get_bool("auto_retier")
        self.tiers_state.set_text("ON" if active else "OFF")
        self.tiers_profile.set_text(f"({self.profile.name})")
        self.tiers_btn.update_property([Gtk.AccessibleProperty.LABEL],
                                       [f"Automated tiers: {'on' if active else 'off'}, profile {self.profile.name}"])
        self.tiers_btn.set_tooltip_text(
            ("On: prices refresh every hour while the app is open and tier moves are proposed in the working copy. "
             "Nothing is saved without your review." if active else
             "Off. Turn on to re-tier the open filter's price blocks from market prices now and every hour.")
            + f" Thresholds: master profile {self.profile.name}.")

    def _set_auto(self, active: bool) -> None:
        if self._quiet:
            return
        self._quiet = True
        try:
            self.tiers_btn.set_active(active)
            if hasattr(self, "auto_switch"):
                self.auto_switch.set_active(active)
        finally:
            self._quiet = False
        PREFS.set("auto_retier", active)
        if self.retier_source:
            GLib.source_remove(self.retier_source)
            self.retier_source = 0
        self._sync_tiers_button()
        if not active:
            self._retier_pending = False
            self.set_status("Automated tiers off. Tiers change only when you press Re-tier open filter.")
            return
        self.retier_source = GLib.timeout_add_seconds(3600, self._hourly)
        if self.priced:
            self._retier_now()
        else:
            self._retier_pending = True
            self.set_status("Automated tiers on: loading prices…", "info")
            self.load_prices()

    def _retier_now(self) -> None:
        self._retier_pending = False
        if not lf.current_tiers(self.session.doc):
            self.set_status("Automated tiers on, but the open filter has no price-tier blocks ($type->value). "
                            "Use Preview base filter in the Tiers tab to generate one.", "warning")
            return
        moved = self.retier_open(quiet=True)
        self.set_status(f"Automated tiers on: {moved} item(s) changed tier in the working copy. Review, then Save."
                        if moved else "Automated tiers on: tiers already match the prices. Rechecked every hour.",
                        "success")

    def _install_shortcuts(self) -> None:
        controller = Gtk.ShortcutController()

        def add(accel, fn):
            controller.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(accel),
                                                     Gtk.CallbackAction.new(lambda *_: (fn(), True)[1])))
        add("<Control>z", self.undo)
        add("<Control><Shift>z", self.redo)
        add("<Control>y", self.redo)
        add("<Control>s", self.save)
        add("<Control>h", self.toggle_hide)
        self.add_controller(controller)

    # ---------------------------------------------------------------- location and files
    def rescan(self) -> None:
        override = PREFS.get_str("folder_override")
        self.location_part.update("Looking for the loot filter folder…", "", "info")
        if self.auto_area.get_active() and self._area_watch is None:
            self._area_note = ""                      # a newly chosen game may have a log now
            self._area_start()

        def work():
            location = lf.locate_filters(override=override or None)
            removed = lf.recover_interrupted(location.folder) if location.folder else []
            files = lf.list_filter_files(location.folder)
            return location, files, removed

        ui.run_async(work, self._located, self._locate_failed, token=self.token.renew())

    def _locate_failed(self, error) -> None:
        self.location = lf.FilterLocation(None, "none", "none", f"Could not search for the game: {error}")
        self._located((self.location, [], []))

    def _located(self, result) -> None:
        location, files, removed = result
        self.location = location
        self.files = files
        try:
            configured = lf.configured_filter(location.folder) if location.folder else ""
        except (OSError, ValueError):
            configured = ""
        self.game_filter.update(f"PoE2 filter setting · {configured or 'No saved selection found'}",
                                "Open a saved local filter, then choose Use in PoE2.", "info" if configured else "neutral")
        action = None
        if not location.writable:
            action = ui.button("Choose folder…", self.choose_folder, small=True)
        elif location.source == "override":
            action = ui.button("Use game folder", self.clear_override, small=True)
        short, explanation, kind = lf.location_summary(location, len([f for f in files if not f.online]))
        if removed:
            explanation += f"\nCleaned {len(removed)} unfinished temporary file(s) left by an interrupted save."
        self.location_part.update(short, "", kind, tooltip=explanation)
        self.location_part.set_action(action)
        self.game_folder_item.set_visible(location.source == "override")
        self.folder_btn.set_sensitive(location.folder is not None)
        self.folder_btn.set_tooltip_text(f"Show {location.folder} in the file manager" if location.folder else
                                         "No loot filter folder is known yet: use Choose folder… first")
        self._fill_online()
        if not location.writable and self._status_default:
            self.set_status(location.explanation, "warning", default=True)
        options = [(str(f.path), f.label) for f in files] + [(SAMPLE_KEY, "Bundled sample filter")]
        current = str(self.session.path) if self.session.path else None
        last = PREFS.get_str("last_file")
        if current is None:
            choice = last if any(str(f.path) == last for f in files) else (
                str(next((f.path for f in files if not f.online), "")) or SAMPLE_KEY)
            if choice == "":
                choice = SAMPLE_KEY
            self.file_menu.set_options(options, choice)
            self._open_choice(choice)
        else:
            if not any(value == current for value, _ in options):
                options.insert(0, (current, Path(current).name + " (opened)"))
            self.file_menu.set_options(options, current)
            if not self.session.dirty:
                self._open_path(Path(current), self.session.source, quiet=True)
        self.states.show_content()

    def clear_override(self) -> None:
        PREFS.set("folder_override", "")
        self.rescan()

    def choose_folder(self) -> None:
        dialog = Gtk.FileDialog(title="Choose the loot filter folder (Documents/My Games/Path of Exile 2)")
        if self.location and self.location.folder:
            dialog.set_initial_folder(Gio.File.new_for_path(str(self.location.folder)))

        def done(dlg, result):
            try:
                folder = dlg.select_folder_finish(result)
            except GLib.Error:
                return
            if folder and folder.get_path():
                PREFS.set("folder_override", folder.get_path())
                self.session = lf.FilterSession("", name="(nothing open)", source="sample", readonly=True)
                self.rescan()

        dialog.select_folder(self.get_root() if isinstance(self.get_root(), Gtk.Window) else None, None, done)

    def open_file(self) -> None:
        dialog = Gtk.FileDialog(title="Open a loot filter")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        flt = Gtk.FileFilter()
        flt.set_name("Loot filters (*.filter)")
        flt.add_pattern("*.filter")
        flt.add_pattern("*.FILTER")
        filters.append(flt)
        dialog.set_filters(filters)
        if self.location and self.location.folder:
            dialog.set_initial_folder(Gio.File.new_for_path(str(self.location.folder)))

        def done(dlg, result):
            try:
                gfile = dlg.open_finish(result)
            except GLib.Error:
                return
            if gfile and gfile.get_path():
                self._confirm_discard(lambda: self._open_path(Path(gfile.get_path()), "file"))

        dialog.open(self.get_root() if isinstance(self.get_root(), Gtk.Window) else None, None, done)

    def _pick_file(self, value) -> None:
        if value is None:
            return
        current = str(self.session.path) if self.session.path else SAMPLE_KEY
        if value == current:
            return

        def go():
            self._open_choice(value)

        def back():
            self.file_menu.set_options(self._file_options(), current)
        self._confirm_discard(go, back)

    def _file_options(self):
        options = [(str(f.path), f.label) for f in self.files] + [(SAMPLE_KEY, "Bundled sample filter")]
        if self.session.path and not any(v == str(self.session.path) for v, _ in options):
            options.insert(0, (str(self.session.path), self.session.name + " (opened)"))
        return options

    def _confirm_discard(self, then: Callable[[], None], otherwise: Optional[Callable[[], None]] = None) -> None:
        if not self.session.dirty:
            then()
            return
        ui.confirm(self, "Discard unsaved changes?", f"Your edits to “{self.session.name}” have not been saved.",
                   then, confirm_label="Discard", destructive=True, on_cancel=otherwise)

    def _open_choice(self, choice: str) -> None:
        if choice == SAMPLE_KEY:
            path = lf.sample_filter_path(self.ctx.root)
            try:
                text, digest = lf.read_filter_file(path)
            except OSError as err:
                self.states.show_error("The bundled sample filter is missing", str(err), on_retry=self.rescan)
                return
            self._set_session(lf.FilterSession(text, name="OpenExile Sample.filter", source="sample", readonly=True,
                                               digest=digest))
            self.visits.visit(SAMPLE_KEY)
            self._sync_visits()
            return
        info = next((f for f in self.files if str(f.path) == choice), None)
        source = "online" if info and info.online else ("game" if self.location and self.location.source == "game" else "file")
        self._open_path(Path(choice), source)

    def _open_path(self, path: Path, source: str, quiet: bool = False) -> None:
        def work():
            return lf.read_filter_file(path)

        def done(result):
            text, digest = result
            if quiet and self.session.path == path and self.session.digest == digest:
                return
            readonly = source == "online"
            session = lf.FilterSession(text, name=path.name, path=None if readonly else path, source=source,
                                       readonly=readonly, digest=digest)
            if readonly:
                session.name = path.stem + " (copy).filter"
            self._set_session(session)
            if not readonly:
                PREFS.set("last_file", str(path))
            self.visits.visit(str(path))
            self._sync_visits()
            if quiet:
                ui.toast(self, f"Reloaded {path.name} from disk (it changed outside the editor)", "info")
                self.set_status(f"Reloaded {path.name} from disk: it changed outside the editor.", "info")

        def failed(err):
            self.visits.forget(str(path))
            self._sync_visits()
            self.states.show_error(f"Could not open {path.name}", str(err), on_retry=lambda: self._open_path(path, source))

        if not quiet:
            self.editor_states.show_loading(f"Opening {path.name}…")
        ui.run_async(work, done, failed)

    def _set_session(self, session: lf.FilterSession) -> None:
        self.session = session
        self.selected_category = None
        self.selected_index = None
        self._base_doc_cache = ("", None)
        self.reload_banner.set_visible(False)         # the save notice belonged to the previous filter
        self.states.show_content()
        self.refresh_all()
        if self.engine is not None:
            self._retier_preview()

    # ---------------------------------------------------------------- refresh views
    def refresh_all(self) -> None:
        doc = self.session.doc
        doc.refresh()
        cats = doc.categories()
        self.nav.clear_items()
        self.nav.add_item("__all__", "All blocks", str(len(doc.blocks)))
        for name, blocks in cats.items():
            hidden = sum(1 for b in blocks if b.visibility == "Hide")
            self.nav.add_item(name, name, f"{len(blocks)}" + (f" · {hidden} hidden" if hidden else ""))
        if self.selected_category not in cats and self.selected_category != "__all__":
            self.selected_category = "__all__"
        self.nav.select(self.selected_category)
        self._fill_blocks()
        self._refresh_catalog()
        self.refresh_status()
        self._fill_log()
        self._load_backups()

    def refresh_status(self) -> None:
        self._sync_panel()
        if self.tabs.value == "master":
            self.refresh_override_preview()
        session = self.session
        self._sync_apply()
        self._sync_visits()
        issues = lf.validate(session.doc)
        errors = sum(1 for i in issues if i.level == "error")
        warnings = len(issues) - errors
        if errors:
            self.issue_badge.set_text(f"{errors} error{'s' if errors != 1 else ''}")
            self._badge_kind("error")
        elif warnings:
            self.issue_badge.set_text(f"{warnings} warning{'s' if warnings != 1 else ''}")
            self._badge_kind("warning")
        else:
            self.issue_badge.set_text("Valid")
            self._badge_kind("success")
        self.issue_badge.set_tooltip_text("\n".join(str(i) for i in issues[:20]) or "No problems found")
        self.undo_btn.set_sensitive(session.can_undo)
        self.redo_btn.set_sensitive(session.can_redo)
        self.save_btn.set_label("Install filter…" if session.source == "generated" else
                                "Save as…" if session.readonly else "Save…")
        self.save_btn.set_sensitive(session.dirty or session.readonly)
        installed = (session.path and self.location and self.location.folder and
                     session.path.resolve().parent == self.location.folder.resolve() and not session.readonly)
        self.use_filter.set_sensitive(bool(installed and not session.dirty and not errors and not self._activating_filter))
        self.use_filter.set_tooltip_text("Save your changes first." if session.dirty else
                                        "With game chat closed, click to switch or reload this filter in PoE2.")
        doc = session.doc
        self.stats.set_text(f"{len(doc.blocks)} blocks · {doc.line_count()} lines"
                            + (" · unsaved changes" if session.dirty else ""))
        short, explanation, kind = lf.session_summary(session)
        self.session_part.update(short, "", kind, tooltip=explanation)

    def _badge_kind(self, kind: str) -> None:
        for k in ("neutral", "success", "warning", "error", "info", "accent"):
            self.issue_badge.remove_css_class(k)
        self.issue_badge.add_css_class(kind)

    def _visible_blocks(self) -> list[lf.Block]:
        doc = self.session.doc
        blocks = doc.blocks if self.selected_category in (None, "__all__") else \
            [b for b in doc.blocks if b.category == self.selected_category]
        needle = self.block_search.get_text().strip().casefold() if hasattr(self, "block_search") else ""
        if needle:
            blocks = [b for b in blocks if needle in b.text().casefold()]
        return blocks

    def _fill_blocks(self) -> None:
        ui.clear(self.block_list)
        self._row_previews.clear()
        blocks = self._visible_blocks()
        self.block_count.set_text(f"{len(blocks)} block(s) · first match wins, top to bottom")
        select_row = None
        for block in blocks:
            row = Gtk.ListBoxRow()
            row.block_index = block.index
            box = ui.hbox(10)
            ui.set_margins(box, 6, 8)
            preview = LabelPreview(compact=True, height=30)
            preview.set_label(block.style(), block.sample_text(), block.preview_rarity())
            box.append(preview)
            text = ui.vbox(2)
            text.set_hexpand(True)
            title = ui.label(block.title if self.selected_category in (None, "__all__") else block.variant,
                             "mt-strong", ellipsize=True, tooltip=block.title)
            text.append(title)
            bottom = ui.hbox(6)
            vis = ui.badge(block.visibility, {"Show": "success", "Hide": "error", "Minimal": "warning"}[block.visibility])
            summary = ", ".join(line.render().strip() for line in block.conditions()
                                if line.keyword != "BaseType")[:80]
            bases = block.base_types
            if bases:
                summary = (f"{len(bases)} base type(s)" + (" · " + summary if summary else ""))
            sub = ui.caption((f"#{block.index + 1} · " + (summary or "matches everything")), ellipsize=True)
            sub.set_hexpand(True)
            bottom.append(vis)
            bottom.append(sub)
            text.append(bottom)
            box.append(text)
            row.set_child(box)
            self.block_list.append(row)
            self._row_previews[block.index] = (preview, title, vis, sub)
            if block.index == self.selected_index:
                select_row = row
        if select_row is not None:
            self.block_list.select_row(select_row)
            self._show_block(self.selected_index)
        elif blocks:
            self.block_list.select_row(self.block_list.get_row_at_index(0))
        else:
            self.editor_states.show_empty("No blocks here", "This filter has no blocks in this category"
                                          + (" matching the search." if self.block_search.get_text() else "."),
                                          icon_name="edit-find-symbolic")

    def _pick_category(self, key) -> None:
        self.selected_category = key
        self._fill_blocks()

    def _block_row_selected(self, _box, row) -> None:
        if row is None:
            return
        self._show_block(row.block_index)

    def _show_block(self, index: Optional[int]) -> None:
        block = self.session.doc.block_at(index) if index is not None else None
        if block is None:
            self.editor_states.show_empty("Pick a block", "Choose a block to edit its look.")
            return
        self.selected_index = index
        self.editor.populate(block)
        self.editor_states.show_content()

    def _update_row(self, index: int) -> None:
        block = self.session.doc.block_at(index)
        parts = self._row_previews.get(index)
        if block is None or parts is None:
            return
        preview, title, vis, _sub = parts
        preview.set_label(block.style(), block.sample_text(), block.preview_rarity())
        title.set_text(block.title if self.selected_category in (None, "__all__") else block.variant)
        vis.set_text(block.visibility)
        for k in ("success", "error", "warning"):
            vis.remove_css_class(k)
        kind = {"Show": "success", "Hide": "error", "Minimal": "warning"}[block.visibility]
        vis.add_css_class(kind)

    def _fill_log(self) -> None:
        ui.clear(self.log_list)
        entries = list(reversed(self.session.log[-200:]))
        for at, text in entries:
            row = ui.hbox(10)
            ui.set_margins(row, 6, 10)
            row.append(ui.label(time.strftime("%H:%M:%S", time.localtime(at)), "mt-mono mt-muted"))
            row.append(ui.label(text, wrap=True, hexpand=True))
            self.log_list.append(row)

    # ---------------------------------------------------------------- editing
    def apply_edit(self, label: str, fn: Callable[[lf.FilterDocument], Any], merge_key: Optional[str] = None,
                   full: bool = False) -> None:
        try:
            changed = self.session.edit(label, fn, merge_key)
        except Exception as err:      # malformed raw text, etc.
            ui.toast(self, f"Edit failed: {err}", "error")
            return
        if not changed:
            return
        if full:
            self.refresh_all()
        else:
            if self.selected_index is not None:
                block = self.session.doc.block_at(self.selected_index)
                if block is not None:
                    self.editor.populate(block)
                self._update_row(self.selected_index)
            self.refresh_status()
            self._fill_log()

    def undo(self) -> None:
        label = self.session.undo()
        if label:
            self.refresh_all()
            ui.toast(self, f"Undid: {label}", "info", timeout=2)

    def redo(self) -> None:
        label = self.session.redo()
        if label:
            self.refresh_all()
            ui.toast(self, f"Redid: {label}", "info", timeout=2)

    def toggle_hide(self) -> None:
        if self.selected_index is None:
            return
        block = self.session.doc.block_at(self.selected_index)
        if block is None:
            return
        target = "Show" if block.visibility == "Hide" else "Hide"
        index = self.selected_index
        self.apply_edit(f"{block.title}: set {target}", lambda doc: doc.blocks[index].set_visibility(target))

    def _tab(self, value) -> None:
        if value:
            self.stack.set_visible_child_name(value)
            PREFS.set("tab", value)
            if value == "master":
                self.refresh_override_preview()
            if value == "tiers" and self.engine is None:
                self.load_prices()
            if value == "history":
                self._load_backups()
            self._tab_state()

    # ---------------------------------------------------------------- save
    def save(self) -> None:
        session = self.session
        if not session.dirty and not session.readonly:
            ui.toast(self, "Nothing to save", "info", timeout=2)
            return
        issues = lf.validate(session.doc)
        needs_name = session.path is None or session.readonly
        if needs_name:
            folder = self.location.folder if self.location and self.location.writable else None
            target = f"Into {folder}" if folder else "No filter folder known yet: you will pick where to save."
            name = session.name if session.name.lower().endswith(".filter") else "OpenExile.filter"
            if session.source == "sample":
                name = "OpenExile Sample.filter"
        else:
            target = f"Overwrite {session.path} (a backup of the current file is kept)"
            name = None
        summary = session.summary() if not needs_name or session.dirty else [f"New file with {len(session.doc.blocks)} blocks"]
        diff = session.diff() if not needs_name else lf.unified_diff("", session.text, "(new file)", "new")
        DiffDialog(self, "Review changes before saving", summary, diff, issues, filename=name, target=target,
                   on_confirm=lambda filename: self._write(filename or None))

    def _write(self, filename: Optional[str], force: bool = False) -> None:
        session = self.session
        text = session.text
        location = self.location
        backup_dir = self.backup_dir

        if filename is None and session.path is not None:
            path = session.path
            identity = location.identity if (location and location.source == "game" and session.source == "game") else None

            def work():
                if identity is not None:
                    return lf.save_to_game(identity, path.name, text, backup_dir=backup_dir,
                                           expected_digest=session.digest, force=force)
                return lf.write_filter(path, text, backup_dir=backup_dir, expected_digest=session.digest, force=force)
        elif location and location.writable and filename:
            folder = location.folder
            identity = location.identity if location.source == "game" else None

            def work():
                if identity is not None:
                    return lf.save_to_game(identity, filename, text, backup_dir=backup_dir, force=force)
                target = folder / filename
                if target.exists() and not force:
                    raise lf.ConflictError(f"{filename} already exists in the folder.")
                return lf.write_filter(target, text, backup_dir=backup_dir, force=True)
        else:
            self._save_with_chooser(filename or "OpenExile.filter")
            return

        self.save_btn.set_sensitive(False)
        ui.run_async(work, self._written, lambda err: self._write_failed(err, filename))

    def _save_with_chooser(self, filename: str) -> None:
        dialog = Gtk.FileDialog(title="Save loot filter", initial_name=filename)
        text = self.session.text

        def done(dlg, result):
            try:
                gfile = dlg.save_finish(result)
            except GLib.Error:
                return
            if gfile and gfile.get_path():
                path = Path(gfile.get_path())
                ui.run_async(lambda: lf.write_filter(path, text, backup_dir=self.backup_dir, force=True),
                             self._written, lambda err: self._write_failed(err, None))

        dialog.save(self.get_root() if isinstance(self.get_root(), Gtk.Window) else None, None, done)

    def activate_filter(self):
        session = self.session
        location = self.location
        if self._activating_filter or session.dirty or not session.path or not location:
            return
        path = session.path
        self._activating_filter = True
        self.use_filter.set_sensitive(False)

        def report(text: str, detail: str, kind: str) -> None:
            self.game_filter.update(text, detail, kind)
            self.set_status(f"{text}. {detail}", kind)

        def done(result):
            name, command, status = result
            self._activating_filter = False
            self.refresh_status()
            if status == "opened":
                report(f"PoE2 opened {name}", "Check the in-game message for filter errors.", "success")
            elif status == "unconfirmed":
                report(f"PoE2 did not open {name}",
                       "For a newly installed file, open and close game Options once so PoE2 "
                       "updates its filter list, then click Use in PoE2 again.", "warning")
            elif status == "sent":
                report(f"Sent to PoE2 · {command}", f"Target filter: {name}", "info")
            elif command:
                from tools.regex import copy_expression
                copied = copy_expression(self, self.ctx, command)
                instruction = ("Paste it into PoE2 chat and press Enter." if copied else
                               "Enter this command in PoE2 chat.")
                report(("Command copied" if copied else "Game command") + f" · {command}",
                       f"{instruction} Target filter: {name}", "info")
            else:
                report(f"PoE2 filter setting · {name}", "PoE2 will load this filter on its next launch.", "success")

        def failed(error):
            self._activating_filter = False
            self.refresh_status()
            report("Could not select this filter", str(error), "warning")

        ui.run_async(lambda: lf.use_installed_filter(location, path), done, failed)

    def _written(self, result: lf.WriteResult) -> None:
        folder = self.location.folder if self.location and self.location.source == "game" else None
        source = "game" if folder and result.path.resolve().parent == Path(folder).resolve() else "file"
        self.session.mark_saved(result.path, result.digest, source)
        PREFS.set("last_file", str(result.path))
        self.refresh_status()
        self._fill_log()
        self._load_backups()
        steps = "With game chat closed, click Use in PoE2 to apply this installed filter." if folder else "Install the filter in your PoE2 documents folder to use it in game."
        self.reload_banner.update(f"Saved to {result.path.name}. Reload this filter in PoE2 to see the change.", steps, "success")
        self.reload_banner.set_visible(True)
        ui.toast(self, f"Saved {result.path.name}", "success")
        self.set_status(f"Saved {result.path.name}. {steps}", "success")
        # refresh the file list without reopening
        ui.run_async(lambda: lf.list_filter_files(self.location.folder if self.location else None),
                     self._files_refreshed)

    def _files_refreshed(self, files) -> None:
        self.files = files
        self.file_menu.set_options(self._file_options(), str(self.session.path) if self.session.path else SAMPLE_KEY)
        self._fill_online()

    def _write_failed(self, err: BaseException, filename: Optional[str]) -> None:
        self.refresh_status()
        if isinstance(err, lf.ConflictError):
            ui.confirm(self, "File changed on disk", f"{err} Overwrite it anyway? A backup of the current file is kept.",
                       lambda: self._write(filename, force=True), confirm_label="Overwrite", destructive=True)
            return
        from core import platform as plat
        if isinstance(err, plat.PlatformError):
            self.location_part.update("Not saved: the game folder needs attention", "", "error",
                                      tooltip=f"{err.validation.explanation} ({err.validation.status.label})")
            self.location_part.set_action(ui.button("Choose folder…", self.choose_folder, small=True))
            ui.toast(self, "Not saved — the game folder needs attention", "error")
            self.set_status(f"Not saved: {err.validation.explanation}", "error")
            return
        ui.toast(self, f"Not saved: {err}", "error", timeout=6)
        self.set_status(f"Not saved: {err}", "error")

    # ---------------------------------------------------------------- history / backups
    def _history_name(self) -> Optional[str]:
        return self.session.path.name if self.session.path else None

    def _load_backups(self) -> None:
        name = self._history_name()
        if not hasattr(self, "backup_table"):
            return
        if name is None:
            self.backup_table.set_rows([])
            self.backup_note.set_text("Saved versions appear after the filter has been saved once.")
            return
        backups = lf.list_backups(self.backup_dir, name)
        self.backup_table.set_rows([{"label": b.label, "size": b.size, "backup": b} for b in backups])
        self.backup_note.set_text(f"{len(backups)} version(s) of {name} in {self.backup_dir / lf.safe_name(name)}")
        self._backup_selected()

    def _backup_selected(self) -> None:
        has = self.backup_table.selected is not None
        self.backup_restore.set_sensitive(has)
        self.backup_compare.set_sensitive(has)

    def _backup_text(self) -> Optional[str]:
        row = self.backup_table.selected
        if row is None:
            return None
        try:
            return lf.read_filter_file(row["backup"].path)[0]
        except OSError as err:
            ui.toast(self, f"Cannot read the backup: {err}", "error")
            return None

    def restore_backup(self) -> None:
        text = self._backup_text()
        if text is None:
            return
        label = self.backup_table.selected["label"]
        if self.session.replace_text(f"Restore version from {label}", text):
            self.refresh_all()
            ui.toast(self, "Restored into the editor — Save to write it back", "info")

    def compare_backup(self) -> None:
        text = self._backup_text()
        if text is None:
            return
        label = self.backup_table.selected["label"]
        DiffDialog(self, f"Saved version {label} → current editor", lf.change_summary(text, self.session.text),
                   lf.unified_diff(text, self.session.text, f"saved {label}", "editor"), [], on_confirm=None,
                   confirm_label="Save")

    # ---------------------------------------------------------------- test item
    def paste_item(self) -> None:
        from core import clipboard

        def done(read):
            if getattr(read, "kind", None) == "item" or getattr(read, "text", ""):
                self.item_view_text.get_buffer().set_text(read.text or "")
                if getattr(read, "kind", "item") != "item":
                    ui.toast(self, getattr(read, "prompt", "Clipboard does not look like an item"), "warning")
            else:
                ui.toast(self, getattr(read, "prompt", "Clipboard is empty"), "warning")

        ui.run_async(lambda: clipboard.read_clipboard(source="manual"), done,
                     lambda err: ui.toast(self, f"Clipboard unavailable: {err}", "error"))

    def test_item(self) -> None:
        from core.item import try_parse_item
        buf = self.item_view_text.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        item = try_parse_item(text)
        if item is None:
            self.test_states.show_error("Not an item", "The text could not be read as a copied item. Copy it in game "
                                        "with Ctrl+C and paste it here.")
            return
        attrs = lf.item_attributes(item, self._area_level())
        result = lf.match_item(self.session.doc, attrs)
        name = attrs.get("BaseType") or item.name or "Item"
        rarity = item.rarity if item.rarity in lf.RARITY_TEXT else "Normal"
        self.test_preview.set_label(result.style, name, rarity)
        if result.block is None:
            self.test_title.set_text("No block matched")
            self.test_detail.set_text("The game shows the item with its default label.")
            self.tested_block = None
        else:
            chain = " → ".join(f"#{b.index + 1}" for b in result.applied)
            self.test_title.set_text(f"Block {result.block.index + 1} · {result.block.title}")
            self.test_detail.set_text(f"{result.style.visibility} · checked {result.checked} block(s)"
                                      + (f" · Continue chain {chain}" if len(result.applied) > 1 else "")
                                      + f" · read as {attrs.get('Class') or 'unknown class'}, {attrs.get('Rarity')}")
            self.tested_block = result.block.index
        if result.uncertain:
            shown = "; ".join(f"#{i + 1} ({kw})" for i, kw in result.uncertain[:6])
            self.test_uncertain.set_text(f"Skipped {len(result.uncertain)} block(s) whose conditions copied text "
                                         f"cannot answer: {shown}")
        else:
            self.test_uncertain.set_text("")
        self.test_open.set_visible(self.tested_block is not None)
        self.test_states.show_content()

    def _open_tested(self) -> None:
        if self.tested_block is None:
            return
        self.selected_category = "__all__"
        self.selected_index = self.tested_block
        self.tabs.set_value("editor")
        self.refresh_all()

    # ---------------------------------------------------------------- master filter / prices
    def load_prices(self, refresh: bool = False) -> None:
        unit = self.unit.value
        categories = list(self.profile.categories)
        if not self.priced:
            self.price_states.show_loading("Loading prices…", "core.economy: live, then cached, then the bundled snapshot")

        def work():
            from core import economy as eco
            engine = eco.get_engine()
            if refresh:
                engine.refresh(categories=[c for c in categories if c in {x.id for x in eco.CATEGORIES}], force=True)
            priced = lf.price_items(engine, unit, categories)
            return engine, priced, engine.status()

        self.price_banner.set_busy(True)
        ui.run_async(work, self._prices_loaded, self._prices_failed, token=self.price_token.renew())

    def refresh_prices(self) -> None:
        self.load_prices(refresh=True)

    def _prices_loaded(self, result) -> None:
        engine, priced, status = result
        self.engine = engine
        self.priced = priced
        self.price_banner.set_busy(False)
        source = {"live": "live", "stale": "cache", "bundled": "bundled"}.get(status.state, "bundled")
        self.price_banner.set_state(source, status.updated_at, error=status.last_error if source != "live" else None)
        self.price_label = status.label
        if not priced:
            self.price_states.show_empty("No prices", "No quotes for these categories in the selected league yet.",
                                         action=ui.button("Refresh prices", self.refresh_prices))
            return
        self.price_states.show_content()
        self._retier_preview()
        if self._retier_pending:
            self._retier_now()

    def _prices_failed(self, err) -> None:
        self.price_banner.set_busy(False)
        if self._retier_pending:
            self._retier_pending = False
            self.set_status(f"Automated tiers: prices could not be loaded ({err}). Retried on the next hourly check.",
                            "warning")
        if self.priced:
            self.price_banner.set_state("cache", self.price_banner.fetched_at, error=str(err))
            ui.toast(self, "Price refresh failed — showing the previous prices", "error")
        else:
            self.price_states.show_error("Could not load prices", str(err), on_retry=self.load_prices)

    def _read_profile(self) -> lf.MasterProfile:
        p = lf.MasterProfile.from_dict(self.profile.to_dict())
        p.name = self.profile_name.get_value().strip() or p.name
        p.unit = self.unit.value
        p.thresholds = {t: float(row.get_value()) for t, row in self.thresholds.items()}
        p.hide_low = bool(self.hide_low.get_value())
        p.exceptional_sockets = int(self.sockets_row.get_value())
        p.show_rares = bool(self.rares_row.get_value())
        p.magic_until_area = int(self.magic_row.get_value())
        p.normal_until_area = int(self.normal_row.get_value())
        p.min_quality = int(self.quality_row.get_value())
        name = self.filename_row.get_value().strip()
        p.filename = name if name.lower().endswith(".filter") else (name + ".filter" if name else p.filename)
        return p

    def _retier_preview(self) -> None:
        if getattr(self, "_profile_loading", False) or not self.priced:
            return
        profile = self._read_profile()
        tiers, unpriced = lf.assign_tiers(self.priced, profile.thresholds)
        where = {n: t for t, names in tiers.items() for n in names}
        rows = [{"name": p.name, "category": p.category, "value": p.value, "tier": where.get(p.name, "—").upper()}
                for p in self.priced]
        self.price_table.set_rows(rows)
        ui.clear(self.tier_badges)
        for tier in lf.TIER_IDS:
            kind = {"s": "error", "a": "warning", "b": "accent", "c": "info", "d": "neutral"}[tier]
            hidden = tier == "d" and profile.hide_low
            self.tier_badges.append(ui.badge(f"{tier.upper()}: {len(tiers[tier])}" + (" hidden" if hidden else ""), kind))
        if unpriced:
            self.tier_badges.append(ui.badge(f"{len(unpriced)} unpriced", "neutral",
                                             tooltip="Quoted without a usable value; left to the other rules"))
        unit = lf.CURRENCY_UNITS[profile.unit]
        self.tier_badges.append(ui.label(f"values in {unit}", "mt-muted"))

    def _unit_changed(self, unit) -> None:
        if getattr(self, "_profile_loading", False) or unit is None:
            return
        old = self.profile.unit
        if self.engine is not None and old != unit:
            rate = self.engine.price_in(old, unit)
            if rate is not None:
                self._profile_loading = True
                for row in self.thresholds.values():
                    row.set_value(round(float(row.get_value()) * float(rate), 2))
                self._profile_loading = False
        self.profile.unit = unit
        if self.engine is not None:
            self.priced = lf.price_items(self.engine, unit, self.profile.categories)
        self._retier_preview()

    def _pick_profile(self, name) -> None:
        profile = next((p for p in self.profiles if p.name == name), None)
        if profile is None:
            return
        self.profile = profile
        PREFS.set("profile", profile.name)
        self._sync_tiers_button()
        if not self._status_default or self.tabs.value in ("master", "tiers"):
            self.set_status(f"Master profile {profile.name}: its thresholds drive automated tiers and Preview base "
                            "filter (Tiers tab).")
        self._profile_loading = True
        try:
            self.profile_name.set_value(profile.name)
            self.unit.set_value(profile.unit)
            for tier, row in self.thresholds.items():
                row.set_value(profile.thresholds.get(tier, 0))
            self.hide_low.set_value(profile.hide_low)
            self.sockets_row.set_value(profile.exceptional_sockets)
            self.rares_row.set_value(profile.show_rares)
            self.magic_row.set_value(profile.magic_until_area)
            self.normal_row.set_value(profile.normal_until_area)
            self.quality_row.set_value(profile.min_quality)
            self.filename_row.set_value(profile.filename)
        finally:
            self._profile_loading = False
        if self.engine is not None:
            self.priced = lf.price_items(self.engine, profile.unit, profile.categories)
        self._retier_preview()

    def _save_profile(self, new: bool = False) -> None:
        profile = self._read_profile()
        if new:
            base = profile.name
            n = 2
            while any(p.name == profile.name for p in self.profiles):
                profile.name = f"{base} {n}"
                n += 1
            self.profiles.append(profile)
        else:
            index = self.profiles.index(self.profile)
            if profile.name != self.profile.name and any(p.name == profile.name for p in self.profiles):
                ui.toast(self, "Another profile already has that name", "error")
                return
            self.profiles[index] = profile
        self.profile = profile
        try:
            lf.save_profiles(self.profiles_path, self.profiles)
        except OSError as err:
            ui.toast(self, f"Profile not saved: {err}", "error")
            return
        PREFS.set("profile", profile.name)
        self.profile_menu.set_options([p.name for p in self.profiles], profile.name)
        self._sync_tiers_button()
        ui.toast(self, f"Profile “{profile.name}” saved", "success")

    def _delete_profile(self) -> None:
        if len(self.profiles) <= 1:
            ui.toast(self, "Keep at least one profile", "warning")
            return

        def go():
            self.profiles.remove(self.profile)
            lf.save_profiles(self.profiles_path, self.profiles)
            self.profile_menu.set_options([p.name for p in self.profiles], 0)
            self._pick_profile(self.profiles[0].name)
        ui.confirm(self, "Delete profile?", f"“{self.profile.name}” will be removed.", go, confirm_label="Delete",
                   destructive=True)

    def generate(self) -> None:
        if not self.priced:
            ui.toast(self, "Prices are still loading", "warning")
            return
        profile = self._read_profile()
        label = self.price_label or "unknown age"
        text = lf.generate_master_filter(profile, self.priced, data_label=label)

        def go():
            session = lf.FilterSession(text, name=profile.filename, source="generated", readonly=True)
            self._set_session(session)
            self.tabs.set_value("editor")
            ui.toast(self, "Master filter generated — review it, then Save as…", "success")
        self._confirm_discard(go)

    def retier_open(self, quiet: bool = False) -> int:
        if not self.priced:
            if not quiet:
                ui.toast(self, "Prices are still loading", "warning")
            return 0
        current = lf.current_tiers(self.session.doc)
        if not current:
            if not quiet:
                ui.toast(self, "The open filter has no price-tier blocks ($type->value). Generate a master filter first.",
                         "warning", timeout=5)
            return 0
        profile = self._read_profile()
        tiers, _ = lf.assign_tiers(self.priced, profile.thresholds)
        moves = lf.tier_moves(current, tiers)
        changed = self.session.edit(f"Re-tier from prices ({len(moves)} item(s) moved)",
                                    lambda doc: lf.apply_tiers(doc, tiers))
        if changed:
            self.refresh_all()
            text = ", ".join(f"{n} {a.upper()}→{b.upper()}" for n, a, b in moves[:6])
            ui.toast(self, f"{len(moves)} item(s) changed tier: {text}" + (" …" if len(moves) > 6 else ""), "info",
                     timeout=6)
        elif not quiet:
            ui.toast(self, "Tiers already match the current prices", "info")
        return len(moves) if changed else 0

    def _hourly(self) -> bool:
        if self.get_root() is None:
            self.retier_source = 0
            return False

        def after(result):
            self._prices_loaded(result)
            moved = self.retier_open(quiet=True)
            if moved:
                self.reload_banner.update(f"Hourly re-tier: {moved} item(s) changed tier", "Review and Save to apply them "
                                          "in game.", "info")
                self.reload_banner.set_visible(True)

        unit, categories = self.unit.value, list(self.profile.categories)

        def work():
            from core import economy as eco
            engine = eco.get_engine()
            engine.refresh(categories=[c for c in categories if c in {x.id for x in eco.CATEGORIES}])
            return engine, lf.price_items(engine, unit, categories), engine.status()

        ui.run_async(work, after, self._prices_failed, token=self.price_token.renew())
        return True
