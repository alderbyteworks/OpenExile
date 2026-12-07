"""Template plug-in (ignored by the scanner because of the leading underscore). Copy, rename, edit."""
from gi.repository import Gtk

KEYS = ("MultiTool Tips",)


def build(ctx, key):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.append(Gtk.Label(label=f"{key} lives in {__name__}", xalign=0))
    return box
