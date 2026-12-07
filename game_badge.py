"""Small pointer-only Wayland launcher owned by the attached game session."""
from pathlib import Path
import json
import os
import sys
import threading

import cairo
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, GtkLayerShell, Pango


def inventory_shortcuts(tooltip):
    """Compact markup for the inventory frame, using the same bindings as the badge tooltip."""
    parts = []
    for line in tooltip.splitlines():
        key, separator, action = line.partition(" · ")
        if separator and action in ("Quick price", "Full price checker"):
            parts.append(f'<span foreground="#ead29e" weight="bold">{GLib.markup_escape_text(key)}</span>'
                         f'  {action}')
    return '   <span foreground="#967746">│</span>   '.join(parts)


def overlay_monitor(display):
    if display.get_n_monitors():
        return display.get_primary_monitor() or display.get_monitor(0)
    return None


def overlay_size(window, monitor):
    if monitor is not None:
        geometry = monitor.get_geometry()
        return geometry.width, geometry.height
    # Some Wayland sessions expose layer-shell without advertising wl_output to GTK.
    from contextlib import closing
    from Xlib.display import Display
    target = os.environ.get("POE2MT_GAME_DISPLAY")
    if target:
        try:
            with closing(Display(target)) as conn:
                screen = conn.screen()
                scale = max(1, window.get_scale_factor())
                return screen.width_in_pixels // scale, screen.height_in_pixels // scale
        except Exception:
            pass
    return 1920, 1080


def main():
    if not GtkLayerShell.is_supported():
        return 1
    window = Gtk.Window()
    window.set_name("poe-launcher")
    window.set_visual(window.get_screen().get_rgba_visual())
    GtkLayerShell.init_for_window(window)
    GtkLayerShell.set_namespace(window, "poe2-multitool-launcher")
    GtkLayerShell.set_layer(window, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_keyboard_mode(window, GtkLayerShell.KeyboardMode.NONE)
    for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.RIGHT):
        GtkLayerShell.set_anchor(window, edge, True)
        GtkLayerShell.set_margin(window, edge, 9)
    css = Gtk.CssProvider()
    css.load_from_data(b"""
        #poe-launcher {background-color: transparent;}
        #poe-launcher button {padding: 2px; border-radius: 11px;
            border-color: transparent; box-shadow: none; background: transparent;}
        #inventory-shortcuts {background: linear-gradient(to bottom, rgba(27,23,17,.86), rgba(16,14,11,.90));
            color:#d0bd98; font-family:serif; font-size:12px; padding:3px 10px;
            border-top:1px solid rgba(151,123,72,.65); border-bottom:1px solid rgba(103,82,50,.78);}
        #regex-notice {background: rgba(24,18,13,.95); color: #f7e4bf; padding: 7px 11px;
            border: 1px solid #816d54; border-radius: 4px;}
        #poe-launcher button:hover {background: rgba(40,23,14,.8); border-color:#ac773e;}
    """)
    Gtk.StyleContext.add_provider_for_screen(window.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    button = Gtk.Button()
    button.set_valign(Gtk.Align.START)
    button.set_tooltip_text(os.environ.get("POE2MT_LAUNCHER_HINT", "Click to open the selection wheel."))
    button.get_accessible().set_name("OpenExile selection wheel")
    button.connect("clicked", lambda *_: print("wheel", flush=True))
    image = Path(__file__).resolve().parent / "artwork" / "game-launcher.png"
    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(image), 44, 44, True)
    button.add(Gtk.Image.new_from_pixbuf(pixbuf))
    row = Gtk.Box(spacing=6)
    status = Gtk.Label()
    status.set_no_show_all(True)
    status.set_line_wrap(True)
    status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    status.set_width_chars(42)
    status.set_max_width_chars(52)
    status.set_name("regex-notice")
    status.set_valign(Gtk.Align.CENTER)
    inventory = Gtk.Label()
    inventory.set_name("inventory-shortcuts")
    inventory.set_no_show_all(True)
    inventory.set_valign(Gtk.Align.START)
    monitor = overlay_monitor(window.get_display())
    inventory.set_margin_top(max(0, round(overlay_size(window, monitor)[1] * .032) - 9))
    row.pack_start(inventory, False, False, 0)
    row.pack_start(status, False, False, 0)
    row.pack_end(button, False, False, 0)
    window.add(row)

    def button_input_region(*_):
        surface = window.get_window()
        if surface:
            rect = button.get_allocation()
            surface.input_shape_combine_region(cairo.Region(cairo.RectangleInt(rect.x, rect.y, rect.width, rect.height)), 0, 0)
    window.connect("map", button_input_region)
    window.connect_after("size-allocate", button_input_region)
    pending = bytearray()
    timer = 0

    inventory_open = False
    stopped = threading.Event()

    def show_inventory_hint(visible):
        nonlocal inventory_open
        inventory_open = visible
        markup = inventory_shortcuts(button.get_tooltip_text())
        inventory.set_markup(markup)
        inventory.set_visible(visible and bool(markup) and not timer)
        return GLib.SOURCE_REMOVE

    game_display = os.environ.get("POE2MT_GAME_DISPLAY")
    if game_display:
        from core.inventory_hint import watch_inventory
        threading.Thread(target=watch_inventory, args=(game_display, stopped,
                         lambda opened: GLib.idle_add(show_inventory_hint, opened),
                         os.environ.get("POE2MT_GAME_SOCKET", "")), daemon=True).start()

    def hide_notice():
        nonlocal timer
        timer = 0
        status.hide()
        show_inventory_hint(inventory_open)
        return GLib.SOURCE_REMOVE

    def read_notices(fd, condition):
        nonlocal timer
        data = os.read(fd, 4096)
        if not data:
            return parent_exited()
        pending.extend(data)
        while b"\n" in pending:
            line, _, rest = pending.partition(b"\n")
            pending[:] = rest
            message = json.loads(line)
            if isinstance(message, dict):
                button.set_tooltip_text(message["hint"])
                show_inventory_hint(inventory_open)
                continue
            inventory.hide()
            status.set_text(message)
            status.show()
            if timer:
                GLib.source_remove(timer)
            timer = GLib.timeout_add(3000, hide_notice)
        return GLib.SOURCE_CONTINUE

    def parent_exited(*_):
        Gtk.main_quit()
        return GLib.SOURCE_REMOVE

    GLib.io_add_watch(sys.stdin.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, read_notices)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    Gtk.main()
    stopped.set()
    return 0


def load_price_card():
    """tools/price_card.py by path: its cairo renderer is GTK-free, and loading it this way skips the
    ``tools`` package scan that a normal import would run in this short-lived helper."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "openexile_price_card", Path(__file__).resolve().parent / "tools" / "price_card.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module          # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


def parse_card(text):
    """The price-card payload multitool.py passes (JSON made by ``price_card.card_view``), or None."""
    try:
        view = json.loads(text) if text else None
    except ValueError:
        return None
    return view if isinstance(view, dict) and view.get("rows") and view.get("columns") else None


def render_card(view, path, scale=1):
    """Draw the price card exactly as the popup does into a PNG. Needs no display (dev/check_price_card.py)."""
    return load_price_card().render_png(view, path, scale=scale)


CARD_BUTTON_CSS = b"""
button {min-height:0; padding:5px 9px; background-image:none; background-color:#1b1b1c; color:#f2d7a0;
    border:1px solid #8a6d3f; border-radius:3px; box-shadow:none; text-shadow:none; -gtk-icon-shadow:none;}
button:hover {background-color:#272624; border-color:#c9a366;}
button label {color:#f2d7a0; font-size:11.5px; font-weight:600;}
"""


def market_content(name, card, scale=1):
    """Build the market popup and return its search and dismiss controls."""
    widget = Gtk.Button(label="Search market · " + name) if name else Gtk.Label(label="Hover an item and retry, or press Ctrl+C and choose Read clipboard.")
    close = Gtk.Button(label="Close")
    row = Gtk.Box(spacing=4)
    row.pack_start(widget, True, True, 0)
    row.pack_end(close, False, False, 0)
    provider = Gtk.CssProvider()
    provider.load_from_data(CARD_BUTTON_CSS)
    for target in (widget, close, close.get_child()):
        target.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    if name:
        widget.get_child().get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    if not card:
        return row, widget if name else None, close
    painter = load_price_card()
    canvas = Gtk.DrawingArea()
    extra = 0
    if name:
        widget.get_child().set_ellipsize(Pango.EllipsizeMode.END)     # a long name must not widen the card
        row.set_valign(Gtk.Align.END)
        row.set_margin_start(painter.PAD_X)
        row.set_margin_end(painter.PAD_X)
        row.set_margin_bottom(painter.PAD_BOTTOM)
        row.show_all()
        extra = row.get_preferred_height()[1] + 6
    canvas.set_size_request(painter.CARD_WIDTH, painter.card_height(card, extra))

    def draw(_canvas, cr):
        painter.draw_card(cr, card, painter.CARD_WIDTH, scale=scale, extra=extra)
        return False
    canvas.connect("draw", draw)
    content = Gtk.Overlay()
    content.add(canvas)
    if name:
        content.add_overlay(row)
    return content, widget if name else None, close


def button_rect(button, window):
    """The button's rectangle in ``window`` coordinates. A Gtk.Overlay child has its own GdkWindow, so its
    allocation alone starts at 0,0."""
    origin = button.translate_coordinates(window, 0, 0)
    if origin is None:
        return None
    rect = button.get_allocation()
    return origin[0], origin[1], rect.width, rect.height


def clear_window(window):
    """Transparent window background, so the card's rounded gold outline sits on the game picture."""
    visual = window.get_screen().get_rgba_visual()
    if visual is not None:
        window.set_visual(visual)
    window.set_app_paintable(True)


def render_popup(name, card, path):
    """Dev check (needs an X or Wayland display, not layer-shell): the popup's real GTK 3 widget tree,
    drawn off screen into a PNG. Returns ``(width, height, search and close rectangles)``."""
    window = Gtk.OffscreenWindow()
    clear_window(window)
    content, button, close = market_content(name, card, window.get_scale_factor())
    window.add(content)
    window.show_all()
    for _ in range(200):
        if not Gtk.events_pending():
            break
        Gtk.main_iteration_do(False)
    pixbuf = window.get_pixbuf()
    pixbuf.savev(str(path), "png", [], [])
    return pixbuf.get_width(), pixbuf.get_height(), button_rect(button, window) if button is not None else None, button_rect(close, window)


def market_link(name, x_fraction, y_fraction, card=None):
    """Popup beside the cursor: the "Search market" button, plus the price card when the main process found
    a market price for the copied item. Only the action buttons take input, so clicks on the card
    reach the game. Closes itself after 12 s."""
    display = Gdk.Display.get_default()
    if not display or not GtkLayerShell.is_supported():
        return 1
    monitor = overlay_monitor(display)
    window = Gtk.Window(title="OpenExile item market")
    GtkLayerShell.init_for_window(window)
    GtkLayerShell.set_namespace(window, "openexile-market-link")
    if monitor is not None:
        GtkLayerShell.set_monitor(window, monitor)
    GtkLayerShell.set_layer(window, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_keyboard_mode(window, GtkLayerShell.KeyboardMode.NONE)
    if card:
        clear_window(window)
    widget, button, close = market_content(name, card, window.get_scale_factor())
    def button_input_region(*_):
        surface = window.get_window()
        if surface:
            region = cairo.Region()
            for control in (button, close):
                if control is not None and control.get_mapped():
                    rect = button_rect(control, window)
                    if rect:
                        region.union(cairo.RectangleInt(*rect))
            surface.input_shape_combine_region(region, 0, 0)
    window.connect("map", button_input_region)
    window.connect_after("size-allocate", button_input_region)
    close.connect("clicked", lambda *_: Gtk.main_quit())
    window.add(widget)
    widget.show_all()
    natural = widget.get_preferred_size()[1]
    width, height = overlay_size(window, monitor)
    if card:                                         # beside the pointer, flipped at the screen edges
        left, top = load_price_card().place_near(x_fraction * width, y_fraction * height,
                                                 natural.width, natural.height, width, height)
    else:
        left, top = (max(0, min(int(fraction * span) + 10, span - size))
                     for fraction, span, size in ((x_fraction, width, natural.width),
                                                  (y_fraction, height, natural.height)))
    for edge, margin in ((GtkLayerShell.Edge.LEFT, left), (GtkLayerShell.Edge.TOP, top)):
        GtkLayerShell.set_anchor(window, edge, True)
        GtkLayerShell.set_margin(window, edge, margin)
    if button is not None:
        def clicked(*_):
            print("open", flush=True)
            Gtk.main_quit()
        button.connect("clicked", clicked)
    GLib.timeout_add_seconds(12, Gtk.main_quit)
    window.show_all()
    Gtk.main()
    window.destroy()
    return 0


if __name__ == "__main__":
    if len(sys.argv) in (5, 6) and sys.argv[1] == "--market":
        raise SystemExit(market_link(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]),
                                     parse_card(sys.argv[5]) if len(sys.argv) == 6 else None))
    if len(sys.argv) == 4 and sys.argv[1] == "--render-card":      # dev: <out.png> <card json>, no display
        view = parse_card(sys.argv[3])
        if view is None:
            raise SystemExit("game_badge: --render-card needs a price-card payload")
        print("%dx%d" % render_card(view, sys.argv[2]), flush=True)
        raise SystemExit(0)
    if len(sys.argv) in (4, 5) and sys.argv[1] == "--render-popup":   # dev: <out.png> <name> [card json]
        print(json.dumps(render_popup(sys.argv[3], parse_card(sys.argv[4]) if len(sys.argv) == 5 else None,
                                      sys.argv[2])), flush=True)
        raise SystemExit(0)
    raise SystemExit(main())
