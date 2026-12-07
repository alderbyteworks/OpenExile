"""Display the selection wheel above Gamescope / the game using the desktop compositor (layer-shell).

GTK 3 helper process: one process cannot load GTK 3 and GTK 4, and only GTK 3 has the GtkLayerShell
typelib. It draws the user's saved wheel layout (catalog.load_wheel_layout), prints the chosen
destination key on stdout and exits; multitool.py opens that destination.
Keys: sector shortcuts, Left/Right to move, Enter to open, Escape or ` to dismiss.
"""
from radial import WheelRenderer, hit
from catalog import available, load_wheel_layout, step_available
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gtk, Gdk, GtkLayerShell


def main():
    if not GtkLayerShell.is_supported():
        return 1
    layout = load_wheel_layout()
    sectors = layout.sectors
    window = Gtk.Window()
    GtkLayerShell.init_for_window(window)
    GtkLayerShell.set_layer(window, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_keyboard_mode(window, GtkLayerShell.KeyboardMode.EXCLUSIVE)
    window.set_name("poe-wheel")
    css = Gtk.CssProvider()
    css.load_from_data(b"#poe-wheel { background-color: transparent; }")
    window.get_style_context().add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    window.set_visual(window.get_screen().get_rgba_visual())
    window.set_app_paintable(True)
    monitor = Gdk.Display.get_default().get_primary_monitor() or Gdk.Display.get_default().get_monitor(0)
    geometry = monitor.get_geometry() if monitor else None
    size = int(min(geometry.width, geometry.height) * .76) if geometry else 780
    active = None
    area = Gtk.DrawingArea()
    area.set_size_request(size, size)
    renderer = WheelRenderer(layout)
    destination = None

    def choose(key):
        nonlocal destination
        if key is None or available(key):
            destination = key
            window.hide()
            Gtk.main_quit()

    def paint(widget, cr):
        renderer.draw(cr, widget.get_allocated_width(), widget.get_allocated_height(),
                      widget.get_scale_factor(), active)
        return True

    def highlight(index):
        nonlocal active
        if index != active:
            active = index
            area.queue_draw()

    def sector_at(x, y):
        return hit(x, y, area.get_allocated_width(), area.get_allocated_height(), layout)

    def select(_, _clicks, x, y):
        index = sector_at(x, y)
        choose(sectors[index] if index is not None else None)

    area.connect("draw", paint)
    area.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
    area.connect("motion-notify-event", lambda _, event: highlight(sector_at(event.x, event.y)))
    area.connect("leave-notify-event", lambda *_: highlight(None))
    click = Gtk.GestureMultiPress.new(area)
    click.set_button(Gdk.BUTTON_PRIMARY)
    click.connect("released", select)

    def key(_, event):
        if event.keyval in (Gdk.KEY_Escape, Gdk.KEY_grave):
            choose(None)
        elif event.keyval in (Gdk.KEY_Right, Gdk.KEY_Left):
            highlight(step_available(active, 1 if event.keyval == Gdk.KEY_Right else -1, layout))
        elif event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and active is not None:
            choose(sectors[active])
        else:
            char = chr(Gdk.keyval_to_unicode(event.keyval) or 0)
            target = layout.target_for_shortcut(char) if char.strip() else None
            if not target:
                return False
            choose(target)
        return True

    window.connect("key-press-event", key)
    window.add(area)
    window.show_all()
    Gtk.main()
    window.destroy()
    if destination is not None:
        print(destination, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
