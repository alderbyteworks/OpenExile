"""Customize UI (UI-07) and the appearance part of Workspaces (AUX-11).

Themes, icon modes, text size, decorative window frames, wallpaper / hero banner and dashboard tile order /
visibility, with a live preview: every change is applied to the running app at once, Save keeps it, Revert
puts the saved look back. All logic (colour transforms, CSS, tile ordering, import validation) lives in
``core/theme.py``; this module is the page.
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any, Callable, Optional

import cairo
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

from core import storage, theme, ui
from core.theme import Appearance

KEYS = ("Customize UI",)

SECTIONS = (
    ("themes", "Themes"),
    ("icons", "Icons & text"),
    ("frame", "Window frame"),
    ("backdrop", "Wallpaper & banner"),
    ("tiles", "Dashboard tiles"),
    ("backup", "Backup & reset"),
)

TOOL_CSS = b"""
button.cz-choice {background-color:@mt_surface;background-image:none;border:1px solid @mt_border;border-radius:6px;
  padding:0;box-shadow:none;}
button.cz-choice:hover {border-color:@mt_bronze;background-color:@mt_surface_2;background-image:none;}
button.cz-choice.selected {border-color:@mt_gold;box-shadow:0 0 0 1px @mt_gold, 0 0 14px alpha(@mt_gold,.22);}
.cz-choice-name {font-family:serif;font-size:15px;font-weight:700;color:@mt_ivory;}
.cz-choice-text {font-size:12px;color:@mt_muted;}
.cz-thumb {border-radius:5px 5px 0 0;}
.cz-sample-h {font-family:serif;font-size:21px;font-weight:700;color:#f4e5c9;}
.cz-sample-body {font-size:14px;color:@mt_text;}
.cz-row-title {font-size:14px;color:@mt_ivory;}
.cz-handle {color:@mt_dim;}
.cz-drop {background-color:alpha(@mt_gold,.12);}
"""

# --------------------------------------------------------------------------------------------- drawing

_PIXBUFS: dict[tuple[str, int], Optional[GdkPixbuf.Pixbuf]] = {}


def _pixbuf(path: Optional[Path], width: int = 640) -> Optional[GdkPixbuf.Pixbuf]:
    if path is None:
        return None
    key = (str(path), width)
    if key not in _PIXBUFS:
        try:
            _PIXBUFS[key] = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), width, -1, True)
        except GLib.Error:
            _PIXBUFS[key] = None
    return _PIXBUFS[key]


def _rgb(color: str, alpha: float = 1.0) -> tuple[float, float, float, float]:
    r, g, b = theme.parse_hex(color)
    return r / 255, g / 255, b / 255, alpha


def _cover(cr: cairo.Context, path: Optional[Path], x: float, y: float, w: float, h: float) -> bool:
    pix = _pixbuf(path)
    if pix is None or w <= 0 or h <= 0:
        return False
    scale = max(w / pix.get_width(), h / pix.get_height())
    cr.save()
    cr.rectangle(x, y, w, h)
    cr.clip()
    cr.translate(x + (w - pix.get_width() * scale) / 2, y + (h - pix.get_height() * scale) / 2)
    cr.scale(scale, scale)
    Gdk.cairo_set_source_pixbuf(cr, pix, 0, 0)
    cr.paint()
    cr.restore()
    return True


def _text(cr: cairo.Context, value: str, x: float, y: float, size: float, color: tuple, *, serif: bool = False,
          bold: bool = False, max_width: Optional[float] = None) -> None:
    cr.select_font_face("serif" if serif else "sans", cairo.FONT_SLANT_NORMAL,
                        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    if max_width is not None:
        while value and cr.text_extents(value).x_advance > max_width:
            value = value[:-2] + "…" if len(value) > 2 else ""
    cr.set_source_rgba(*color)
    cr.move_to(x, y)
    cr.show_text(value)


def _round_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def draw_emblem(cr: cairo.Context, key: str, cx: float, cy: float, size: float, mode: str,
                palette: dict[str, str]) -> None:
    if mode == "artwork":
        try:
            from radial import illustration
            image = illustration(key)
        except Exception:
            image = None
        if image is not None:
            ratio = size / max(image.get_width(), image.get_height())
            cr.save()
            cr.translate(cx, cy)
            cr.scale(ratio, ratio)
            cr.set_source_surface(image, -image.get_width() / 2, -image.get_height() / 2)
            cr.get_source().set_filter(cairo.FILTER_GOOD)
            cr.paint()
            cr.restore()
            return
    theme.draw_line_icon(cr, key, cx, cy, size * .62, _rgb(palette["gold"]))


def draw_frame(cr: cairo.Context, w: float, h: float, prefs: Appearance, palette: dict[str, str],
               scale: float = 1.0) -> None:
    if prefs.frame == "none":
        return
    color = prefs.frame_color or palette["gold"]
    t = max(1.0, prefs.frame_thickness * scale)
    r = prefs.frame_radius * scale
    glow = prefs.glow_strength * scale
    if prefs.frame in ("glow", "mt-style") and glow > 0:
        steps = 6
        for i in range(steps):
            inset = t + i * glow / steps
            _round_rect(cr, inset, inset, w - 2 * inset, h - 2 * inset, max(0, r - inset))
            cr.set_source_rgba(*_rgb(color, (.22 if prefs.frame == "glow" else .12) * (1 - i / steps)))
            cr.set_line_width(glow / steps + .5)
            cr.stroke()
    if prefs.frame == "thin":
        _round_rect(cr, .5, .5, w - 1, h - 1, r)
        cr.set_source_rgba(*_rgb(palette["border_strong"]))
        cr.set_line_width(1)
        cr.stroke()
    elif prefs.frame == "gilded":
        width = max(3.0, t + 2)
        _round_rect(cr, width / 2, width / 2, w - width, h - width, r)
        cr.set_source_rgba(*_rgb(palette["bronze"]))
        cr.set_line_width(width)
        cr.stroke()
        _round_rect(cr, width, width, w - 2 * width, h - 2 * width, max(0, r - width))
        cr.set_source_rgba(*_rgb(color, .6))
        cr.set_line_width(1)
        cr.stroke()
    elif prefs.frame == "glow":
        _round_rect(cr, t / 2, t / 2, w - t, h - t, r)
        cr.set_source_rgba(*_rgb(color))
        cr.set_line_width(t)
        cr.stroke()
    else:  # MT Style: double rule + corner diamonds
        for inset, width in ((.5 + t * .3, max(1.0, t * .6)), (t * 1.6 + 1.5, 1.0)):
            _round_rect(cr, inset, inset, w - 2 * inset, h - 2 * inset, max(0, r - inset))
            cr.set_source_rgba(*_rgb(color))
            cr.set_line_width(width)
            cr.stroke()
        size = max(3.0, 4 * scale + t)
        for x, y in ((w / 2, size * .6), (w / 2, h - size * .6)):
            cr.move_to(x, y - size)
            cr.line_to(x + size, y)
            cr.line_to(x, y + size)
            cr.line_to(x - size, y)
            cr.close_path()
            cr.set_source_rgba(*_rgb(color))
            cr.fill()


def draw_mock(cr: cairo.Context, w: float, h: float, prefs: Appearance, tiles: list[str], *,
              detail: bool = True) -> None:
    """Miniature of the main window rendered with ``prefs``: theme colours, wallpaper, banner, tiles, frame."""
    from catalog import DESTINATIONS
    pal = theme.palette_for(prefs)
    tx = lambda hexcolor: theme.transform_hex(hexcolor, prefs.theme_spec)  # noqa: E731 - shell CSS colours
    text_scale = prefs.text_scale / 100
    k = max(.45, min(1.0, w / 900))                       # drawing scale of the miniature
    cr.set_source_rgba(*_rgb(pal["bg"]))
    cr.paint()
    if detail and prefs.wallpaper:
        if _cover(cr, theme.resolve_image(prefs.wallpaper), 0, 0, w, h):
            cr.set_source_rgba(*_rgb(pal["bg"], prefs.wallpaper_dim / 100))
            cr.paint()
    head = 26 * k
    cr.set_source_rgba(*_rgb(tx("#171a1c")))
    cr.rectangle(0, 0, w, head)
    cr.fill()
    _text(cr, "OpenExile", w / 2 - 45 * k, head * .66, 11 * k * text_scale, _rgb(tx("#ebe5d8")), bold=True)
    side = 150 * k
    cr.set_source_rgba(*_rgb(tx("#191b1c"), .94))
    cr.rectangle(0, head, side, h - head)
    cr.fill()
    cr.set_source_rgba(*_rgb(tx("#454137")))
    cr.rectangle(side - 1, head, 1, h - head)
    cr.fill()
    _text(cr, "OpenExile", 12 * k, head + 26 * k, 15 * k * text_scale, _rgb(tx("#edcc91")), serif=True,
          bold=True, max_width=side - 18 * k)
    y = head + 46 * k
    _text(cr, "LIBRARY", 12 * k, y, 8 * k * text_scale, _rgb(tx("#b8a588")), bold=True)
    y += 10 * k
    for i, name in enumerate(("All tools", "Regex", "Workspace", "Economy", "Crafting", "Progression")):
        if y + 18 * k > h:
            break
        if i == 0:
            _round_rect(cr, 8 * k, y, side - 16 * k, 17 * k, 3)
            cr.set_source_rgba(*_rgb(tx("#393225")))
            cr.fill()
        _text(cr, name, 16 * k, y + 12 * k, 9.5 * k * text_scale,
              _rgb(tx("#f6d79d") if i == 0 else tx("#d4cfc4")))
        y += 20 * k
    x0, pad = side + 14 * k, 14 * k
    cw = w - x0 - pad
    hero_h = 68 * k
    if cw > 20:
        hero_y = head + 12 * k
        banner = theme.hero_banner(prefs)
        if not (detail and _cover(cr, banner, x0, hero_y, cw, hero_h)):
            cr.set_source_rgba(*_rgb(pal["surface_2"]))
            cr.rectangle(x0, hero_y, cw, hero_h)
            cr.fill()
        cr.set_source_rgba(*_rgb(tx("#6a5842")))
        cr.set_line_width(1)
        cr.rectangle(x0 + .5, hero_y + .5, cw - 1, hero_h - 1)
        cr.stroke()
        _text(cr, "OpenExile", x0 + 14 * k, hero_y + hero_h * .62, 22 * k * text_scale, _rgb(tx("#fff2d5")),
              serif=True, bold=True)
        ty = hero_y + hero_h + 22 * k
        _text(cr, "Tool library", x0, ty, 14 * k * text_scale, _rgb(tx("#f4e5c9")), serif=True, bold=True)
        tile_w = 104 * k
        gap = 8 * k
        cols = max(1, int((cw + gap) // (tile_w + gap)))
        tile_w = (cw - gap * (cols - 1)) / cols
        tile_h = tile_w * .95
        ty += 10 * k
        index = 0
        while ty + 30 * k < h and index < len(tiles):
            for c in range(cols):
                if index >= len(tiles):
                    break
                key = tiles[index]
                index += 1
                tx0 = x0 + c * (tile_w + gap)
                cr.set_source_rgba(*_rgb(tx("#211f1c")))
                _round_rect(cr, tx0, ty, tile_w, tile_h, 3)
                cr.fill_preserve()
                cr.set_source_rgba(*_rgb(tx("#63513c")))
                cr.set_line_width(1)
                cr.stroke()
                art_h = tile_h * .68
                cr.save()
                cr.rectangle(tx0, ty, tile_w, art_h)
                cr.clip()
                glow = cairo.RadialGradient(tx0 + tile_w / 2, ty + art_h / 2, 0, tx0 + tile_w / 2, ty + art_h / 2,
                                            tile_w * .6)
                glow.add_color_stop_rgba(0, *_rgb(pal["surface_3"], .95))
                glow.add_color_stop_rgba(1, *_rgb(tx("#191818"), 1))
                cr.set_source(glow)
                cr.paint()
                draw_emblem(cr, key, tx0 + tile_w / 2, ty + art_h * .52, art_h * .9, prefs.icon_mode, pal)
                cr.restore()
                title = DESTINATIONS[key].title if key in DESTINATIONS else key
                _text(cr, title, tx0 + 6 * k, ty + art_h + 15 * k, 9.5 * k * text_scale, _rgb(tx("#f1dfbf")),
                      serif=True, bold=True, max_width=tile_w - 10 * k)
            ty += tile_h + gap
    draw_frame(cr, w, h, prefs, pal, scale=max(.5, k))


# --------------------------------------------------------------------------------------------- widgets


class ChoiceCard(Gtk.Button):
    """Selectable gallery card: picture or drawing on top, name and description below."""

    def __init__(self, value: Any, name: str, text: str, graphic: Gtk.Widget,
                 on_pick: Callable[[Any], None]) -> None:
        super().__init__()
        self.value = value
        self.add_css_class("cz-choice")
        box = ui.vbox(0)
        graphic.add_css_class("cz-thumb")
        box.append(graphic)
        caption = ui.vbox(2)
        ui.set_margins(caption, 8, 10, 10, 10)
        self.name_label = ui.label(name, "cz-choice-name", ellipsize=True)
        caption.append(self.name_label)
        if text:
            caption.append(ui.label(text, "cz-choice-text", wrap=True))
        box.append(caption)
        self.set_child(box)
        self.set_tooltip_text(name)
        self.connect("clicked", lambda *_: on_pick(self.value))

    def set_selected(self, selected: bool) -> None:
        (self.add_css_class if selected else self.remove_css_class)("selected")
        self.update_state([Gtk.AccessibleState.PRESSED],
                          [int(Gtk.AccessibleTristate.TRUE if selected else Gtk.AccessibleTristate.FALSE)])


def _gallery(columns: int) -> Gtk.FlowBox:
    flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, column_spacing=12,
                       row_spacing=12, min_children_per_line=1, max_children_per_line=columns)
    flow.set_valign(Gtk.Align.START)
    return flow


def _drawing(width: int, height: int, draw: Callable[[cairo.Context, int, int], None]) -> Gtk.DrawingArea:
    area = Gtk.DrawingArea(content_width=width, content_height=height)
    area.set_hexpand(True)

    def safe(_area: Any, cr: cairo.Context, w: int, h: int) -> None:
        try:
            draw(cr, w, h)
        except Exception as exc:  # never let a drawing bug kill the page
            print(f"customize: drawing failed: {exc!r}")
    area.set_draw_func(safe)
    return area


def _thumbnail(path: Optional[Path], width: int = 200, height: int = 96) -> Gtk.Widget:
    if path is None:
        area = _drawing(width, height, lambda cr, w, h: _none_thumb(cr, w, h))
        return area
    picture = Gtk.Picture()
    pix = _pixbuf(path, 400)
    if pix is not None:
        picture.set_paintable(Gdk.Texture.new_for_pixbuf(pix))
    picture.set_content_fit(Gtk.ContentFit.COVER)
    picture.set_size_request(width, height)
    picture.set_can_shrink(True)
    return picture


def _none_thumb(cr: cairo.Context, w: int, h: int) -> None:
    pal = ui.PALETTE
    cr.set_source_rgba(*_rgb(pal["bg"]))
    cr.paint()
    cr.set_source_rgba(*_rgb(pal["border"]))
    cr.set_line_width(1)
    for i in range(-h, w, 14):
        cr.move_to(i, h)
        cr.line_to(i + h, 0)
    cr.stroke()
    _text(cr, "Theme colour", w / 2 - 38, h / 2 + 4, 12, _rgb(pal["muted"]))


# ------------------------------------------------------------------------------------------------ page


def build(ctx: Any, key: str) -> Gtk.Widget:
    return CustomizePage(ctx)


class CustomizePage(ui.Page):
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.root = Path(getattr(ctx, "root", theme.ROOT))
        try:
            from catalog import DESTINATIONS, available
            self.destinations = DESTINATIONS
            self.available = available
        except Exception:  # pragma: no cover - catalog always ships with the app
            self.destinations, self.available = {}, (lambda _k: True)
        self.keys = list(self.destinations)
        self.saved = theme.load()
        self.draft = self.saved
        self.choice_cards: dict[str, list[ChoiceCard]] = {}
        self.tile_filter = ""
        self.drag_key: Optional[str] = None
        self.apply_soon = ui.Debouncer(90, self._apply_draft)

        theme.register_css(TOOL_CSS)
        self._provider = ui.load_css(TOOL_CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(display, self._provider,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.state_pill = ui.status_pill("Saved", "success")
        self.revert_button = ui.button("Revert", self.revert, icon_name="edit-undo-symbolic")
        self.save_button = ui.button("Save", self.save, kind="primary", icon_name="document-save-symbolic")
        super().__init__(subtitle="Themes, icons, text size, window frame, wallpaper and tile layout. "
                                  "Changes preview live in the whole window; Save keeps them.",
                         toolbar=ui.Toolbar(self.state_pill, end=[self.revert_button, self.save_button]))

        self.notice = self.add(ui.Banner("", "info"))
        self.notice.set_visible(False)

        self.preview = _drawing(860, 210, lambda cr, w, h: draw_mock(cr, w, h, self.draft, self._preview_tiles()))
        self.preview.set_size_request(-1, 210)
        self.preview_card = ui.Card(self.preview, title="Live preview", kind="flush",
                                    action=ui.badge("Draft", "accent"))
        self.add(self.preview_card)

        self.nav = ui.NavList([(k, t) for k, t in SECTIONS], on_select=self.show_section, selected="themes")
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)
        builders = {"themes": self._themes_page, "icons": self._icons_page, "frame": self._frame_page,
                    "backdrop": self._backdrop_page, "tiles": self._tiles_page, "backup": self._backup_page}
        for name, _title in SECTIONS:
            try:
                self.stack.add_named(builders[name](), name)
            except Exception as exc:  # one broken section must not take the page down
                self.stack.add_named(ui.error_view(f"Could not build {_title}", str(exc)), name)
        self.add(ui.TwoPane(self.nav, self.stack, side_width=210))

        try:
            theme.install(getattr(ctx, "app", None), source="customize")
        except Exception as exc:
            self._show_notice("Appearance could not be applied", "error", detail=str(exc))
        self._listener = theme.add_listener(lambda _p: self._refresh_status())
        self.connect("destroy", lambda *_: self._listener())
        self._sync_all()

    # ------------------------------------------------------------------ draft handling

    def set_draft(self, prefs: Appearance) -> None:
        if prefs == self.draft:
            return
        self.draft = prefs
        self.apply_soon()
        self._sync_all()

    def change(self, **changes: Any) -> None:
        self.set_draft(self.draft.with_changes(**changes))

    def _apply_draft(self) -> None:
        try:
            theme.preview(self.draft)
        except Exception as exc:
            self._show_notice("Preview could not be applied", "error", detail=str(exc))

    def save(self) -> None:
        draft = self.draft.with_changes(tile_order=theme.compact_order(self.keys, self.draft.tile_order))
        ok = theme.save(draft)
        self.draft = draft
        self.saved = theme.load()
        if ok:
            self.notice.set_visible(False)
            ui.toast(self, "Appearance saved", "success")
        else:
            settings = storage.get_settings()
            self._show_notice("Could not write the settings file - your choices stay active for this session",
                              "error", detail=str(settings.save_error or ""),
                              action=ui.button("Retry", self._retry_save, small=True))
        self._sync_all()

    def _retry_save(self) -> None:
        try:
            storage.get_settings().flush()
        except storage.StorageError as exc:
            self._show_notice("Settings still cannot be written", "error", detail=str(exc),
                              action=ui.button("Retry", self._retry_save, small=True))
            return
        self.notice.set_visible(False)
        ui.toast(self, "Appearance saved", "success")

    def revert(self) -> None:
        self.set_draft(self.saved)
        ui.toast(self, "Reverted to the saved appearance")

    def _show_notice(self, text: str, kind: str, *, detail: str | None = None, action: Gtk.Widget | None = None) -> None:
        self.notice.update(text, detail or None, kind)
        self.notice.set_action(action)
        self.notice.set_visible(True)

    def _preview_tiles(self) -> list[str]:
        return theme.visible_keys(self.keys, self.draft.tile_order, self.draft.hidden_tiles)

    def _sync_all(self) -> None:
        dirty = self.draft.differs_from(self.saved)
        dirty = [d for d in dirty if d != "tile_order"] + (
            ["tile_order"] if theme.compact_order(self.keys, self.draft.tile_order)
            != theme.compact_order(self.keys, self.saved.tile_order) else [])
        if dirty:
            self.state_pill.set_status(f"Unsaved changes ({len(dirty)})", "warning")
        else:
            self.state_pill.set_status("Saved", "success")
        self.revert_button.set_sensitive(bool(dirty))
        self.save_button.set_sensitive(bool(dirty))
        for group, cards in self.choice_cards.items():
            current = getattr(self.draft, group)
            for card in cards:
                card.set_selected(card.value == current)
        d = self.draft
        self.nav.set_trailing("themes", d.theme_spec.name)
        self.nav.set_trailing("icons", f"{d.text_scale}%")
        self.nav.set_trailing("frame", theme.FRAMES[d.frame][0])
        self.nav.set_trailing("backdrop", "Wallpaper" if d.wallpaper else "")
        self.nav.set_trailing("tiles", f"{len(d.hidden_tiles)} hidden" if d.hidden_tiles else "")
        for sync in getattr(self, "_syncers", []):
            sync()
        self.preview.queue_draw()

    def _syncer(self, fn: Callable[[], None]) -> None:
        if not hasattr(self, "_syncers"):
            self._syncers: list[Callable[[], None]] = []
        self._syncers.append(fn)

    def show_section(self, key: str) -> None:
        self.stack.set_visible_child_name(key)

    @staticmethod
    def _section(title: str, subtitle: str, *children: Gtk.Widget) -> Gtk.Widget:
        box = ui.vbox(14)
        ui.set_margins(box, 2, 6, 18, 2)
        box.append(ui.section_header(title, subtitle))
        for child in children:
            box.append(child)
        return ui.scrolled(box)

    # ------------------------------------------------------------------ themes

    def _themes_page(self) -> Gtk.Widget:
        flow = _gallery(3)
        cards = []
        for spec in theme.THEMES.values():
            sample = Appearance(theme=spec.id, icon_mode="line", frame="thin", banner=self.draft.banner)
            graphic = _drawing(220, 110, lambda cr, w, h, s=sample: draw_mock(
                cr, w, h, s, self.keys[:8], detail=True))
            graphic.set_size_request(220, 110)
            card = ChoiceCard(spec.id, spec.name + ("  ·  default" if spec.id == theme.DEFAULT_THEME else ""),
                              spec.description, graphic, lambda v: self.change(theme=v))
            cards.append(card)
            flow.append(card)
        self.choice_cards["theme"] = cards
        note = ui.label("Themes recolour accents and surfaces only. Gains and losses, warnings, errors, item "
                        "rarity colours and chart series keep their meaning in every theme.", "mt-caption",
                        wrap=True)
        return self._section("Themes", "Pick a look; the whole window previews it immediately.", flow, note)

    # ------------------------------------------------------------------ icons and text

    def _icons_page(self) -> Gtk.Widget:
        flow = _gallery(2)
        cards = []
        sample_keys = [k for k in ("Price Checker", "Regex", "Notes", "Crafting") if k in self.destinations] \
            or self.keys[:4]
        for mode, (name, text) in theme.ICON_MODES.items():
            def paint(cr: cairo.Context, w: int, h: int, m: str = mode) -> None:
                pal = theme.palette_for(self.draft)
                cr.set_source_rgba(*_rgb(pal["surface"]))
                cr.paint()
                step = w / len(sample_keys)
                for i, k in enumerate(sample_keys):
                    draw_emblem(cr, k, step * (i + .5), h / 2, min(step, h) * .82, m, pal)
            graphic = _drawing(260, 96, paint)
            graphic.set_size_request(260, 96)
            card = ChoiceCard(mode, name, text, graphic, lambda v: self.change(icon_mode=v))
            cards.append(card)
            flow.append(card)
        self.choice_cards["icon_mode"] = cards

        scale_row = ui.slider_row("Text size", *theme.TEXT_SCALE_RANGE, self.draft.text_scale,
                                  lambda v: self.change(text_scale=int(v)), step=5, fmt=lambda v: f"{v:.0f}%",
                                  marks=(100,),
                                  hint="Resizes text across OpenExile. Artwork and tiles keep their size; "
                                       "sidebar icons follow at half the rate.")
        reset = ui.button("Reset to 100%", lambda: (scale_row.set_value(100), self.change(text_scale=100)),
                          small=True)
        self._syncer(lambda: scale_row.get_value() != self.draft.text_scale and scale_row.set_value(
            self.draft.text_scale))
        sample = ui.well()
        ui.set_margins(sample, 4)
        sample.append(ui.label("Waystone of the Shrouded Tower", "cz-sample-h"))
        sample.append(ui.label("Body text, buttons and tables scale together so long settings stay readable "
                               "from the couch.", "cz-sample-body", wrap=True))
        sample.append(ui.label("CAPTION · 12 ITEMS · UPDATED 5 MIN AGO", "mt-kicker"))
        text_group = ui.form_group("Text size", scale_row, description="Independent of artwork")
        text_group.add_row(ui.form_row("Sample", sample, expand_control=True))
        text_group.add_row(ui.form_row("Default", reset))
        return self._section("Icons & text", "How tiles are drawn and how large text reads.", flow, text_group)

    # ------------------------------------------------------------------ frame

    def _frame_page(self) -> Gtk.Widget:
        flow = _gallery(2)
        cards = []
        for frame_id, (name, text) in theme.FRAMES.items():
            def paint(cr: cairo.Context, w: int, h: int, f: str = frame_id) -> None:
                prefs = self.draft.with_changes(frame=f)
                pal = theme.palette_for(prefs)
                cr.set_source_rgba(*_rgb(pal["bg"]))
                cr.paint()
                cr.set_source_rgba(*_rgb(pal["surface"]))
                cr.rectangle(w * .1, h * .22, w * .8, h * .56)
                cr.fill()
                _text(cr, "OPENEXILE", w / 2 - 52, h / 2 + 5, 13, _rgb(pal["gold"]), bold=True)
                draw_frame(cr, w, h, prefs, pal, scale=1.0)
            graphic = _drawing(260, 100, paint)
            graphic.set_size_request(260, 100)
            card = ChoiceCard(frame_id, name, text, graphic, lambda v: self.change(frame=v))
            cards.append(card)
            flow.append(card)
        self.choice_cards["frame"] = cards

        color_button = self._color_button()
        theme_gold = ui.button("Use theme gold", lambda: self.change(frame_color=""), small=True)
        color_box = ui.hbox(8)
        color_box.append(color_button)
        color_box.append(theme_gold)
        thickness = ui.slider_row("Thickness", 0, 8, self.draft.frame_thickness,
                                  lambda v: self.change(frame_thickness=int(v)), fmt=lambda v: f"{v:.0f} px")
        radius = ui.slider_row("Corner radius", 0, 24, self.draft.frame_radius,
                               lambda v: self.change(frame_radius=int(v)), fmt=lambda v: f"{v:.0f} px")
        glow = ui.slider_row("Glow strength", 0, 40, self.draft.glow_strength,
                             lambda v: self.change(glow_strength=int(v)), fmt=lambda v: f"{v:.0f}")

        def sync() -> None:
            for row, value in ((thickness, self.draft.frame_thickness), (radius, self.draft.frame_radius),
                               (glow, self.draft.glow_strength)):
                if row.get_value() != value:
                    row.set_value(value)
            theme_gold.set_sensitive(bool(self.draft.frame_color))
            for row in (thickness, radius, glow):
                row.set_sensitive(self.draft.frame != "none")
        self._syncer(sync)
        details = ui.form_group("Border and glow",
                                ui.form_row("Border colour", color_box, "Defaults to the theme's gold"),
                                thickness, radius, glow)
        return self._section("Window frame", "Decorative frame drawn around the main window.", flow, details)

    def _color_button(self) -> Gtk.Widget:
        def to_rgba(hex_color: str) -> Gdk.RGBA:
            rgba = Gdk.RGBA()
            rgba.parse(hex_color or theme.palette_for(self.draft)["gold"])
            return rgba

        def picked(rgba: Gdk.RGBA) -> None:
            value = theme.to_hex((rgba.red * 255, rgba.green * 255, rgba.blue * 255))
            if value != (self.draft.frame_color or theme.palette_for(self.draft)["gold"]):
                self.change(frame_color=value)

        if hasattr(Gtk, "ColorDialogButton"):
            button = Gtk.ColorDialogButton.new(Gtk.ColorDialog(with_alpha=False, title="Frame colour"))
            button.set_rgba(to_rgba(self.draft.frame_color))
            button.connect("notify::rgba", lambda b, _p: picked(b.get_rgba()))
        else:  # GTK < 4.10
            button = Gtk.ColorButton.new_with_rgba(to_rgba(self.draft.frame_color))
            button.connect("color-set", lambda b: picked(b.get_rgba()))

        def sync() -> None:
            want = to_rgba(self.draft.frame_color)
            if not button.get_rgba().equal(want):
                button.set_rgba(want)
        self._syncer(sync)
        return button

    # ------------------------------------------------------------------ wallpaper and banner

    def _backdrop_page(self) -> Gtk.Widget:
        wall_flow = _gallery(4)
        wall_cards = []
        choices = theme.wallpaper_choices(self.root)
        for choice in choices:
            card = ChoiceCard(choice.value, choice.label, "", _thumbnail(choice.path, 180, 84),
                              lambda v: self.change(wallpaper=v))
            wall_cards.append(card)
            wall_flow.append(card)
        self.wall_flow = wall_flow
        self.custom_card: Optional[ChoiceCard] = None
        self.choice_cards["wallpaper"] = wall_cards

        dim = ui.slider_row("Darken picture", 0, 95, self.draft.wallpaper_dim,
                            lambda v: self.change(wallpaper_dim=int(v)), step=5, fmt=lambda v: f"{v:.0f}%",
                            hint="How much theme colour is laid over the wallpaper so text stays readable")
        custom = ui.button("Custom image…", self._choose_wallpaper, icon_name="document-open-symbolic")
        remove = ui.button("Remove wallpaper", lambda: self.change(wallpaper=""), kind="flat")
        self.wall_status = ui.label("", "mt-caption", wrap=True)
        actions = ui.hbox(8)
        actions.append(custom)
        actions.append(remove)
        actions.append(self.wall_status)

        banner_flow = _gallery(4)
        banner_cards = []
        for choice in theme.banner_choices(self.root):
            card = ChoiceCard(choice.value, choice.label, "", _thumbnail(choice.path, 180, 70),
                              lambda v: self.change(banner=v))
            banner_cards.append(card)
            banner_flow.append(card)
        self.choice_cards["banner"] = banner_cards

        def sync() -> None:
            if dim.get_value() != self.draft.wallpaper_dim:
                dim.set_value(self.draft.wallpaper_dim)
            dim.set_sensitive(bool(self.draft.wallpaper))
            remove.set_sensitive(bool(self.draft.wallpaper))
            value = self.draft.wallpaper
            known = {c.value for c in choices}
            if value and value not in known:
                path = theme.resolve_image(value, self.root)
                self.wall_status.set_text(f"Custom: {Path(value).name}" if path else
                                          f"Custom image missing: {value} - showing the theme colour")
                self.wall_status.set_css_classes(["mt-caption"] if path else ["mt-caption", "mt-down"])
            else:
                self.wall_status.set_text("")
        self._syncer(sync)

        if banner_cards:
            banners: Gtk.Widget = banner_flow
        else:
            banners = ui.empty_view("No banner artwork found", "artwork/banners/*.jpg is missing from this "
                                    "install; the dashboard keeps its built-in hero.", icon_name="image-missing-symbolic")
        return self._section(
            "Wallpaper & banner", "Bundled artwork (shipped with the app, works offline).",
            ui.section_header("Window wallpaper", "Shown behind the dashboard and tool pages", rule=False),
            wall_flow, ui.form_group(None, dim), actions,
            ui.section_header("Dashboard banner", "The hero picture at the top of the tool library", rule=False),
            banners)

    def _choose_wallpaper(self) -> None:
        if not hasattr(Gtk, "FileDialog"):
            ui.toast(self, "This GTK version has no file dialog; paste a path into settings instead", "warning")
            return
        dialog = Gtk.FileDialog(title="Choose a wallpaper", modal=True)
        image_filter = Gtk.FileFilter(name="Images (PNG, JPG, WEBP)")
        for mime in ("image/png", "image/jpeg", "image/webp"):
            image_filter.add_mime_type(mime)
        filters = _filter_store(image_filter)
        if filters is not None:
            dialog.set_filters(filters)

        def done(dlg: Gtk.FileDialog, result: Any) -> None:
            try:
                gfile = dlg.open_finish(result)
            except GLib.Error:
                return                                   # cancelled
            path = gfile.get_path() if gfile else None
            if not path or _pixbuf(Path(path)) is None:
                ui.toast(self, "That file could not be read as an image", "error")
                return
            self.change(wallpaper=path)
        dialog.open(self.get_root() if isinstance(self.get_root(), Gtk.Window) else None, None, done)

    # ------------------------------------------------------------------ tiles

    def _tiles_page(self) -> Gtk.Widget:
        self.tile_count = ui.label("", "mt-caption")
        search = ui.search_entry("Filter tiles", self._filter_tiles, width=200)
        show_all = ui.button("Show all", lambda: self.change(hidden_tiles=()), small=True)
        reset = ui.button("Reset layout", self._reset_layout, small=True, icon_name="view-refresh-symbolic")
        bar = ui.Toolbar(search, self.tile_count, end=[show_all, reset])
        self.tile_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.tile_list.add_css_class("mt-list")
        self.tile_states = ui.StateStack(self.tile_list)
        hint = ui.label("Drag a row or use the arrows to reorder; the switch shows or hides the tile on the "
                        "dashboard. Hidden tools stay reachable from search, favourites and the wheel.",
                        "mt-caption", wrap=True)
        self._syncer(self._fill_tiles)

        def sync_buttons() -> None:
            show_all.set_sensitive(bool(self.draft.hidden_tiles))
            reset.set_sensitive(not theme.layout_is_default(self.draft, self.keys))
        self._syncer(sync_buttons)
        return self._section("Dashboard tiles", "Order and visibility of the tool library tiles.",
                             bar, hint, self.tile_states)

    def _filter_tiles(self, text: str) -> None:
        self.tile_filter = text.strip().casefold()
        self._fill_tiles()

    def _reset_layout(self) -> None:
        ui.confirm(self, "Reset tile layout?", "Tiles go back to their natural order and every hidden tile "
                   "is shown again. Save afterwards to keep it.",
                   lambda: self.change(tile_order=(), hidden_tiles=()), confirm_label="Reset")

    def _fill_tiles(self) -> None:
        ui.clear(self.tile_list)
        order = theme.ordered_keys(self.keys, self.draft.tile_order)
        hidden = set(self.draft.hidden_tiles)
        shown = 0
        for position, key in enumerate(order):
            dest = self.destinations[key]
            if self.tile_filter and self.tile_filter not in f"{key} {dest.title} {dest.group}".casefold():
                continue
            self.tile_list.append(self._tile_row(key, dest, position, len(order), key not in hidden))
            shown += 1
        visible = len(order) - len(hidden & set(order))
        self.tile_count.set_text(f"{visible} shown · {len(order) - visible} hidden")
        if shown:
            self.tile_states.show_content()
        else:
            self.tile_states.show_empty("No tiles match", f"Nothing matches “{self.tile_filter}”.")

    def _tile_row(self, key: str, dest: Any, position: int, total: int, visible: bool) -> Gtk.Widget:
        row = Gtk.ListBoxRow(activatable=False)
        box = ui.hbox(10)
        ui.set_margins(box, 4, 8, 4, 8)
        box.append(ui.icon("list-drag-handle-symbolic", css="cz-handle"))
        icon = _drawing(40, 32, lambda cr, w, h, k=key: draw_emblem(
            cr, k, w / 2, h / 2, h * .95, self.draft.icon_mode, theme.palette_for(self.draft)))
        icon.set_hexpand(False)
        icon.set_size_request(40, 32)
        box.append(icon)
        text = ui.vbox(0)
        text.set_hexpand(True)
        text.append(ui.label(dest.title, "cz-row-title" if visible else "cz-row-title mt-dim", ellipsize=True))
        text.append(ui.label(dest.group + ("" if self.available(key) else " · planned"), "mt-caption"))
        box.append(text)
        up = ui.icon_button("go-up-symbolic", lambda k=key: self._move(k, -1), "Move earlier", small=True)
        down = ui.icon_button("go-down-symbolic", lambda k=key: self._move(k, 1), "Move later", small=True)
        up.set_sensitive(position > 0)
        down.set_sensitive(position < total - 1)
        box.append(up)
        box.append(down)
        switch = Gtk.Switch(active=visible, valign=Gtk.Align.CENTER)
        switch.set_tooltip_text("Show on dashboard")
        switch.update_property([Gtk.AccessibleProperty.LABEL], [f"Show {dest.title}"])
        switch.connect("state-set", lambda _s, state, k=key: self._set_visible(k, state) or False)
        box.append(switch)
        row.set_child(box)

        source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        source.connect("prepare", lambda *_a, k=key: Gdk.ContentProvider.new_for_value(k))
        row.add_controller(source)
        target = Gtk.DropTarget.new(str, Gdk.DragAction.MOVE)
        target.connect("enter", lambda *_a: (row.add_css_class("cz-drop"), Gdk.DragAction.MOVE)[1])
        target.connect("leave", lambda *_a: row.remove_css_class("cz-drop"))
        target.connect("drop", lambda _t, value, _x, _y, k=key: self._drop(value, k))
        row.add_controller(target)
        return row

    def _move(self, key: str, delta: int) -> None:
        self.change(tile_order=theme.move_key(self.keys, self.draft.tile_order, key, delta))

    def _drop(self, dragged: Any, target: str) -> bool:
        if not isinstance(dragged, str) or dragged == target:
            return False
        GLib.idle_add(lambda: self.change(tile_order=theme.move_key_to(
            self.keys, self.draft.tile_order, dragged, target)) and False)
        return True

    def _set_visible(self, key: str, visible: bool) -> None:
        hidden = [k for k in self.draft.hidden_tiles if k != key]
        if not visible:
            hidden.append(key)
        GLib.idle_add(lambda: self.change(hidden_tiles=hidden) and False)

    # ------------------------------------------------------------------ backup and status

    def _export_dir(self) -> Path:
        return Path(getattr(self.ctx, "data_dir", storage.data_dir())) / "customize"

    def _backup_page(self) -> Gtk.Widget:
        export = ui.button("Export appearance", self._export, icon_name="document-save-as-symbolic")
        import_button = ui.button("Import file…", self._import_dialog, icon_name="document-open-symbolic")
        actions = ui.hbox(8)
        actions.append(export)
        actions.append(import_button)
        self.export_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.export_list.add_css_class("mt-list")
        self.export_states = ui.StateStack(self.export_list)
        group = ui.form_group("Export and import",
                              ui.form_row("Appearance file", actions,
                                          "Theme, icons, text size, frame, wallpaper, banner and tile layout "
                                          "as JSON"),
                              description="Exports are kept in your data folder")
        reset_look = ui.button("Reset appearance", self._reset_appearance, kind="danger", small=True)
        reset_group = ui.form_group("Defaults", ui.form_row(
            "Reset appearance defaults", reset_look,
            "OpenExile theme, artwork icons, 100% text, MT Style frame, no wallpaper. Tile layout is kept."))

        self.status_grid = ui.KeyValueGrid(columns=1)
        self.status_grid.add("Theme stylesheet", "—")
        self.status_grid.add("Dashboard tiles and banner", "—")
        self.status_grid.add("Start-up", "—")
        self.status_grid.add("Selection wheel overlay", "Separate process; follows the theme after the "
                                                       "shell adopts theme.install()")
        status_card = ui.Card(self.status_grid, title="Integration status",
                              subtitle="Where the appearance is applied in this session")
        self._refresh_exports()
        return self._section("Backup & reset", "Move your look between machines or start over.",
                             group, self.export_states, reset_group, status_card)

    def _refresh_status(self) -> None:
        grid = getattr(self, "status_grid", None)
        if grid is None:
            return
        info = theme.status()
        grid.set("Theme stylesheet", "Active" if info["css_active"] else "Not applied (no display)")
        dash = info["dashboard"]
        if dash.get("attached") and not dash.get("problems"):
            grid.set("Dashboard tiles and banner", "Live (runtime adapter)")
        else:
            grid.set("Dashboard tiles and banner", "Limited: " + "; ".join(dash.get("problems") or ["not attached"]))
        if info.get("installed_by") == "shell":
            grid.set("Start-up", "Applied at start-up by the shell")
        else:
            grid.set("Start-up", "Applied when Customize UI first opens (shell start-up hook "
                                 "core.theme.install(app) not adopted yet)")
        problems = dash.get("problems") or []
        if info["error"]:
            self._show_notice("Appearance could not be fully applied", "error", detail=info["error"])
        elif problems and dash.get("attached"):
            self._show_notice("Some dashboard changes need the shell hook", "warning", detail="; ".join(problems))

    def _export(self) -> None:
        folder = self._export_dir()
        name = time.strftime("appearance-%Y%m%d-%H%M%S.json")
        draft = self.draft.with_changes(tile_order=theme.compact_order(self.keys, self.draft.tile_order))
        try:
            folder.mkdir(parents=True, exist_ok=True)
            storage.atomic_write_json(folder / name, theme.export_payload(draft))
        except OSError as exc:
            self._show_notice("Export failed", "error", detail=str(exc))
            return
        ui.toast(self, f"Exported to {folder / name}", "success", timeout=5)
        self._refresh_exports()

    def _refresh_exports(self) -> None:
        ui.clear(self.export_list)
        try:
            files = sorted(self._export_dir().glob("appearance-*.json"), reverse=True)[:8]
        except OSError:
            files = []
        for path in files:
            row = Gtk.ListBoxRow(activatable=False)
            box = ui.hbox(10)
            ui.set_margins(box, 6, 10, 6, 10)
            text = ui.vbox(0)
            text.set_hexpand(True)
            text.append(ui.label(path.name, "cz-row-title", ellipsize=True))
            try:
                age = ui.format_since(path.stat().st_mtime)
            except OSError:
                age = ui.DASH
            text.append(ui.label(f"Exported {age}", "mt-caption"))
            box.append(text)
            box.append(ui.button("Load", lambda p=path: self._import_path(p), small=True))
            row.set_child(box)
            self.export_list.append(row)
        if files:
            self.export_states.show_content()
        else:
            self.export_states.show_empty("No exports yet", "Export appearance writes a JSON file you can "
                                          "import here or on another machine.",
                                          icon_name="document-save-symbolic")

    def _import_path(self, path: Path) -> None:
        try:
            prefs = theme.parse_payload(Path(path).read_bytes())
        except (OSError, ValueError) as exc:
            self._show_notice(f"Could not import {Path(path).name}", "error", detail=str(exc))
            return
        self.notice.set_visible(False)
        self.set_draft(prefs)
        ui.toast(self, "Imported - previewing now; Save to keep it", "success")

    def _import_dialog(self) -> None:
        if not hasattr(Gtk, "FileDialog"):
            ui.toast(self, "This GTK version has no file dialog; use Load on an export instead", "warning")
            return
        dialog = Gtk.FileDialog(title="Import appearance", modal=True)
        folder = self._export_dir()
        if folder.is_dir():
            from gi.repository import Gio
            dialog.set_initial_folder(Gio.File.new_for_path(str(folder)))

        def done(dlg: Gtk.FileDialog, result: Any) -> None:
            try:
                gfile = dlg.open_finish(result)
            except GLib.Error:
                return
            if gfile and gfile.get_path():
                self._import_path(Path(gfile.get_path()))
        dialog.open(self.get_root() if isinstance(self.get_root(), Gtk.Window) else None, None, done)

    def _reset_appearance(self) -> None:
        def go() -> None:
            self.set_draft(theme.DEFAULT_APPEARANCE.with_changes(tile_order=self.draft.tile_order,
                                                                 hidden_tiles=self.draft.hidden_tiles))
            ui.toast(self, "Defaults previewing - Save to keep them")
        ui.confirm(self, "Reset appearance?", "Theme, icons, text size, frame, wallpaper and banner return to "
                   "their defaults. Your tile layout is kept.", go, confirm_label="Reset", destructive=True)


def _filter_store(*filters: Gtk.FileFilter) -> Any:
    try:
        from gi.repository import Gio
        store = Gio.ListStore.new(Gtk.FileFilter)
        for item in filters:
            store.append(item)
        return store
    except Exception:
        return None
