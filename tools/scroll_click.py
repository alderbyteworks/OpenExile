"""Manual stash base-name lookup for the legacy Scroll Click destination."""
from typing import Optional

KEYS = ("Scroll Click",)


def base_name_for_search(item_text: str, known_bases=None) -> Optional[str]:
    """Base type to type into the stash search for copied item text (``None`` when it is not an item)."""
    from core.item import parse_item
    try:
        item = parse_item(item_text or "")
    except Exception:
        return None
    if item is None:
        return None
    base = getattr(item, "base_type", None)
    if base and not getattr(item, "base_type_resolved", True):
        if known_bases is None:
            try:
                from core import gamedata
                known_bases = [b.name for b in gamedata.default().bases()]
            except Exception:
                known_bases = []
        if known_bases:
            base = item.resolve_base_type(known_bases) or base
    return (base or getattr(item, "name", None) or "").strip() or None


def build(ctx, key):
    from core import ui
    from gi.repository import Gtk

    page = ui.Page(subtitle="Paste copied item text to prepare a stash search.")
    pasted = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
    result = ui.label("", "mt-muted", wrap=True)

    def copy_base():
        buf = pasted.get_buffer()
        base = base_name_for_search(buf.get_text(*buf.get_bounds(), False))
        if not base:
            result.set_text("Paste an item copied from the game.")
        elif ui.copy_text(page, base):
            result.set_text(f"Copied {base}")
        else:
            result.set_text("Clipboard unavailable")

    page.add(ui.form_group("Stash base-name search", ui.scrolled(pasted, min_height=90),
                           ui.button("Copy base name", copy_base), result,
                           description="Paste the copied base name into the in-game search field."))
    return page
