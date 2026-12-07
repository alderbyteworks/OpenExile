"""Community destinations over ``core.community``.

* **Service Board** (COM-01 / WEB-05): browse, filter and run player services (the 12 service categories plus
  guild recruitment, streamer events and private leagues); create / edit / join / leave / close, payment preview
  before joining, My services / Joined views, contact copy, history, blocking, bundle import and export.
* **Player Card** (COM-02 / WEB-03): banner, nickname gradient, trust rank, XP level, daily claim + streak,
  MT Coins, Community Shop, leaderboards, cosmetics and the reward ledger.
* **MTX Hideouts** (COM-03): hideout template catalogue, preview, SHA-256 checked download, and import into the
  game's hideout folder found through ``core.platform``.

Every page talks to ``community.get_backend``: the ``LocalBackend`` by default (this installation's own records,
other players arrive as shareable bundles) or the ``RemoteBackend`` seam for an operator-hosted service.
The GTK-free helpers at the top are covered by ``tests/test_community_ui.py``.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from core import community, storage, ui
from core.community import (
    LISTING_CATEGORIES, CommunityError, Listing, ListingEvent, PlayerCard, ShopItem,
)

KEYS = ("Player Card", "Service Board", "MTX Hideouts")

# =================================================================================================
# GTK-free logic
# =================================================================================================

SERVICE_CATEGORIES = LISTING_CATEGORIES[:12]           # the 12 service categories of the original board
GROUP_CATEGORIES = LISTING_CATEGORIES[12:]             # guild recruitment, streamer events, private leagues
DEFAULT_LEAGUES = ("Runes of Aldur", "Hardcore Runes of Aldur", "Standard", "Hardcore")
CURRENCIES = (("divine", "Divine Orb"), ("exalted", "Exalted Orb"), ("chaos", "Chaos Orb"), ("gold", "Gold"),
              ("regal", "Regal Orb"), ("annul", "Orb of Annulment"))
BOARD_VIEWS = (("all", "All"), ("offers", "Offers"), ("requests", "Requests"), ("mine", "My Services"),
               ("joined", "Joined"))
STATUS_LABELS = {"open": "Open", "in_progress": "In Progress", "completed": "Completed", "cancelled": "Cancelled"}
STATUS_BADGE = {"open": "success", "in_progress": "info", "completed": "neutral", "cancelled": "error"}
KIND_TAGS = {"offer": "WTS", "request": "WTB"}
KIND_LABELS = {"offer": "Offer / WTS", "request": "Request / WTB"}
PARTICIPANT_BADGE = {"joined": "info", "confirmed": "success", "left": "neutral", "removed": "error"}
LEADERBOARD_LABELS = {"xp": "XP", "coins": "MT Coins", "trust": "Trust", "streak": "Best streak"}
LEDGER_LABELS = {"daily": "Daily claim", "listing_created": "Service created", "listing_completed": "Service completed",
                 "listing_joined": "Joined a service", "craft_published": "Craft published", "craft_rated": "Craft rated",
                 "run_submitted": "Run submitted", "hideout_published": "Hideout published", "purchase": "Shop purchase",
                 "trust": "Trust change"}
SLOT_LABELS = {"gradient": "Nickname gradient", "banner": "Card banner", "title": "Title"}
DEFAULT_GRADIENT = ("#efe6d2", "#d8b65a")
BANNER_COLORS = {                                      # banner style -> (top, bottom, accent)
    "": ("#3a2f22", "#17140f", "#8a6a3a"),
    "bronze-filigree": ("#6b4b25", "#211810", "#d8b65a"),
    "obsidian": ("#1d1f26", "#08090c", "#6f7a96"),
}


def currency_label(code: str) -> str:
    return dict(CURRENCIES).get((code or "").lower(), code or "")


def price_text(listing: Listing) -> str:
    """``"12 Divine Orb"`` or ``"Free"``."""
    if not listing.price:
        return "Free"
    return f"{ui.format_number(listing.price)} {currency_label(listing.currency)}".strip()


def capacity_text(listing: Listing) -> str:
    """Joined / slots, e.g. ``"1/5"``; unlimited listings read ``"1/∞"``."""
    slots = "∞" if not listing.capacity else str(listing.capacity)
    return f"{len(listing.active_participants)}/{slots}"


def view_matches(listing: Listing, view: str) -> bool:
    if view == "offers":
        return listing.kind == "offer"
    if view == "requests":
        return listing.kind == "request"
    if view == "mine":
        return listing.is_owner
    if view == "joined":
        return listing.my_status in ("joined", "confirmed")
    return True


def filter_listings(listings: Iterable[Listing], *, view: str = "all", category: str = "", league: str = "",
                    kind: str = "", query: str = "") -> list[Listing]:
    """Apply the board's view tab and filter column. Every search word must appear somewhere."""
    words = [w.casefold() for w in (query or "").split()]
    out = []
    for listing in listings:
        if not view_matches(listing, view):
            continue
        if category and listing.category != category:
            continue
        if league and listing.league != league:
            continue
        if kind and listing.kind != kind:
            continue
        if words:
            hay = " ".join((listing.title, listing.description, listing.owner_name, listing.category,
                            listing.contact, listing.league)).casefold()
            if not all(w in hay for w in words):
                continue
        out.append(listing)
    return out


def board_counts(listings: Iterable[Listing]) -> dict[str, int]:
    """Counts for the view tabs and the "Board status" line."""
    items = list(listings)
    counts = {view: sum(1 for item in items if view_matches(item, view)) for view, _ in BOARD_VIEWS}
    counts["players"] = sum(len(item.active_participants) for item in items)
    return counts


def board_status_text(counts: Mapping[str, int]) -> str:
    def plural(n: int, word: str) -> str:
        return f"{n} {word}{'' if n == 1 else 's'}"
    return " · ".join((plural(counts.get("offers", 0), "offer"), plural(counts.get("requests", 0), "request"),
                       plural(counts.get("players", 0), "joined player")))


def parse_listing_form(values: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Turn the create/edit form's raw values into a listing payload plus ``{field: problem}``.

    ``capacity`` 0 or empty means unlimited (``None``); price is optional, a positive price needs a currency.
    """
    errors: dict[str, str] = {}
    title = str(values.get("title") or "").strip()
    if not title:
        errors["title"] = "is required"
    elif len(title) > 120:
        errors["title"] = "is longer than 120 characters"
    category = str(values.get("category") or "")
    if category not in LISTING_CATEGORIES:
        errors["category"] = "pick a category"
    league = str(values.get("league") or "").strip()
    if not league:
        errors["league"] = "is required"
    raw_price = str(values.get("price") if values.get("price") is not None else "").strip().replace(",", ".")
    price = 0.0
    if raw_price:
        try:
            price = float(raw_price)
            if not math.isfinite(price) or price < 0:
                raise ValueError
        except ValueError:
            errors["price"] = "must be a number of 0 or more"
            price = 0.0
    currency = str(values.get("currency") or "").strip()
    if price and not currency:
        errors["currency"] = "is required when a price is set"
    raw_capacity = values.get("capacity")
    capacity = None
    try:
        number = int(float(raw_capacity)) if str(raw_capacity or "").strip() else 0
        if number < 0 or number > 1000:
            raise ValueError
        capacity = number or None
    except (TypeError, ValueError):
        errors["capacity"] = "must be between 0 and 1000"
    payload = {"title": title, "category": category, "league": league,
               "kind": values.get("kind") if values.get("kind") in KIND_TAGS else "offer",
               "description": str(values.get("description") or "").strip(),
               "price": price, "currency": currency if price else "",
               "contact": str(values.get("contact") or "").strip().lstrip("@"), "capacity": capacity}
    return payload, errors


def listing_form_values(listing: Listing) -> dict[str, Any]:
    """The edit form prefilled from a listing (inverse of :func:`parse_listing_form`)."""
    return {"title": listing.title, "category": listing.category, "league": listing.league, "kind": listing.kind,
            "description": listing.description, "price": ui.format_number(listing.price) if listing.price else "",
            "currency": listing.currency or "divine", "contact": listing.contact, "capacity": listing.capacity or 0}


def join_state(listing: Listing) -> tuple[bool, str]:
    """Whether the signed-in player can join, and why not."""
    if listing.is_owner:
        return False, "This is your own service."
    if listing.my_status in ("joined", "confirmed"):
        return False, "You already joined."
    if listing.my_status == "removed":
        return False, "The owner removed you from this service."
    if not listing.is_open:
        return False, f"This service is {STATUS_LABELS.get(listing.status, listing.status).lower()}."
    if listing.capacity and len(listing.active_participants) >= listing.capacity:
        return False, "All player slots are taken."
    return True, ""


def event_sentence(event: ListingEvent) -> str:
    """One line of history: ``"Wex joined"`` / ``"Wex edited title, price"``."""
    who = event.actor_name or "Someone"
    detail = event.detail or {}
    action = event.action
    if action == "created":
        return f"{who} created the service"
    if action == "updated":
        fields = ", ".join(detail.get("fields") or []) or "details"
        return f"{who} edited {fields}"
    if action == "started":
        return f"{who} marked it in progress"
    if action == "reopened":
        return f"{who} reopened it"
    if action == "joined":
        return f"{who} joined" + (" (bundle)" if detail.get("via") == "bundle" else "")
    if action == "left":
        return f"{who} left"
    if action in ("confirmed", "removed"):
        target = detail.get("name") or "a player"
        suffix = " (blocked)" if detail.get("reason") == "blocked" else ""
        return f"{who} {action} {target}{suffix}"
    if action in ("completed", "cancelled"):
        people = detail.get("participants")
        tail = f" with {people} player{'s' if people != 1 else ''}" if isinstance(people, int) and people else ""
        return f"{who} {action} it{tail}"
    if action == "imported":
        return f"Imported revision {detail.get('revision', '?')} shared by {who}"
    return f"{who}: {action}"


def xp_fraction(card: PlayerCard) -> float:
    span = max(1, card.xp_next_level - card.xp_level_start)
    return ui.clamp((card.xp - card.xp_level_start) / span, 0.0, 1.0)


def countdown_text(seconds: float | None) -> str:
    """``"5 h 12 min"`` / ``"12 min"`` / ``"under a minute"``."""
    if seconds is None:
        return ui.DASH
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min"
    return "under a minute"


def _mix(a: str, b: str, t: float) -> str:
    ra, ga, ba = ui.hex_to_rgb(a)
    rb, gb, bb = ui.hex_to_rgb(b)
    return "#{:02x}{:02x}{:02x}".format(*(round((x + (y - x) * t) * 255) for x, y in ((ra, rb), (ga, gb), (ba, bb))))


def gradient_color(colors: Sequence[str], t: float) -> str:
    """Colour at ``t`` (0..1) along a multi-stop gradient."""
    stops = [c for c in colors if isinstance(c, str) and c.startswith("#")] or list(DEFAULT_GRADIENT)
    if len(stops) == 1:
        return stops[0]
    t = ui.clamp(t, 0.0, 1.0) * (len(stops) - 1)
    index = min(int(t), len(stops) - 2)
    return _mix(stops[index], stops[index + 1], t - index)


def gradient_markup(text: str, colors: Sequence[str], phase: float = 0.0) -> str:
    """Pango markup painting ``text`` with a per-letter gradient. ``phase`` (0..1) shifts it for animation;
    the gradient runs there and back so the shift loops without a seam."""
    letters = list(text or "")
    count = max(1, len(letters) - 1)
    parts = []
    for i, char in enumerate(letters):
        t = (i / count * 0.5 + phase) % 1.0
        wave = 1.0 - abs(2.0 * t - 1.0)                 # 0 -> 1 -> 0
        parts.append(f'<span foreground="{gradient_color(colors, wave)}">{html.escape(char, quote=False)}</span>')
    return "".join(parts)


def cosmetic_look(card: PlayerCard, items: Iterable[ShopItem] = ()) -> dict[str, Any]:
    """What the card shows for its equipped cosmetics: gradient colours, banner style, title text."""
    catalogue = {item["id"]: item for item in community.LOCAL_SHOP}
    catalogue.update({item.id: {"slot": item.slot, "data": item.data, "name": item.name} for item in items})
    look = {"colors": list(DEFAULT_GRADIENT), "banner": "", "title": "", "names": {}}
    for slot, item_id in (card.cosmetics or {}).items():
        item = catalogue.get(item_id)
        if not item:
            continue
        data = item.get("data") or {}
        look["names"][slot] = item.get("name", item_id)
        if slot == "gradient" and data.get("colors"):
            look["colors"] = list(data["colors"])
        elif slot == "banner":
            look["banner"] = str(data.get("style") or "")
        elif slot == "title":
            look["title"] = str(data.get("text") or "")
    return look


def split_list(text: str) -> list[str]:
    """``"a, b ,,c"`` -> ``["a", "b", "c"]`` (comma or newline separated, duplicates dropped)."""
    seen: dict[str, None] = {}
    for part in (text or "").replace("\n", ",").split(","):
        part = part.strip()
        if part and part.casefold() not in {k.casefold() for k in seen}:
            seen[part] = None
    return list(seen)


class _Pairs(list):
    """JSON object kept as ordered (key, value) pairs so duplicate keys survive (hideout doodads)."""


def doodad_breakdown(content: bytes, limit: int = 8) -> list[tuple[str, int]]:
    """Most used decorations in a hideout export, ``[(name, count)]`` most first. Best effort: an export whose
    layout is not recognised returns ``[]`` (the template itself stays opaque and is never rewritten)."""
    try:
        doc = json.loads(content.decode("utf-8-sig"), object_pairs_hook=_Pairs)
    except (UnicodeDecodeError, ValueError):
        return []
    doodads = None
    if isinstance(doc, _Pairs):
        doodads = next((value for key, value in doc if key == "doodads"), None)
    counts: dict[str, int] = {}
    if isinstance(doodads, _Pairs):
        names = [key for key, _value in doodads]
    elif isinstance(doodads, list):
        names = []
        for entry in doodads:
            if isinstance(entry, _Pairs):
                fields = dict(entry)
                names.append(str(fields.get("name") or fields.get("hash") or "Unknown"))
    else:
        return []
    for name in names:
        name = str(name).strip() or "Unknown"
        counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].casefold()))
    if limit and len(ranked) > limit:
        rest = sum(n for _, n in ranked[limit - 1:])
        ranked = ranked[:limit - 1] + [("Other", rest)]
    return ranked


def format_bytes(size: Any) -> str:
    try:
        size = float(size)
    except (TypeError, ValueError):
        return ui.DASH
    if size < 1024:
        return f"{int(size)} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / 1024 / 1024:.1f} MiB"


def short_hash(sha: str) -> str:
    return f"{sha[:10]}…{sha[-6:]}" if sha and len(sha) > 20 else (sha or ui.DASH)


def hideout_folder_from(installation: Any) -> Path | None:
    """The folder the game imports hideout files from: ``<Documents>/My Games/Path of Exile 2``."""
    folder = getattr(installation, "game_documents_dir", None)
    return Path(folder) if folder else None


def detect_hideout_folder() -> tuple[Path | None, str]:
    """Blocking (file scans): find the selected or most plausible installation's hideout folder.
    Returns ``(folder | None, explanation)``. Run through ``ui.run_async``."""
    from core import platform as plat
    config = plat.load_config()
    report = plat.discover(config=config)
    inst = report.find(config.selected) if config.selected else None
    inst = inst or report.best()
    if inst is None:
        return None, "Path of Exile 2 was not found on this computer. Choose the folder by hand."
    folder = hideout_folder_from(inst)
    if folder is None:
        return None, f"Found {inst.label}, but not its Documents folder. Start the game once, or choose the folder."
    note = "" if inst.game_documents_confirmed else " (not yet confirmed by the game: start it once)"
    return folder, f"{inst.label}{note}"


def error_text(exc: BaseException) -> tuple[str, str]:
    """``(title, message)`` for a community error, suitable for a banner or toast."""
    titles = {"not_configured": "Community service not configured", "not_signed_in": "Sign in first",
              "session_expired": "Session expired", "forbidden": "Not allowed",
              "not_found": "Not found", "invalid": "Check the form",
              "conflict": "Not possible right now", "integrity": "Checksum mismatch",
              "unavailable": "Service unreachable", "unsupported": "Not supported here"}
    if isinstance(exc, CommunityError):
        message = str(exc)
        fields = getattr(exc, "fields", None) or {}
        if fields and isinstance(fields, Mapping):
            message += " (" + "; ".join(f"{k} {v}" for k, v in fields.items()) + ")"
        if getattr(exc, "retry_after", None):
            message += f" Try again in {int(exc.retry_after)} s."
        return titles.get(getattr(exc, "code", ""), "Community error"), message
    if isinstance(exc, OSError):
        return "File problem", str(exc)
    return "Unexpected error", f"{type(exc).__name__}: {exc}"


# =================================================================================================
# GTK
# =================================================================================================

from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

PREFS_DEFAULTS = {"hideout_dir": "", "board_league": "", "board_view": "all"}


class Service:
    """Backend + drafts shared by the three pages of one window; pages subscribe to changes
    (sign-in, new listing, purchase) so the others refresh."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        try:
            self.prefs = storage.get_settings().namespace("community_ui", dict(PREFS_DEFAULTS))
        except Exception:                                   # settings unreadable: run with defaults
            self.prefs = None
        self._listeners: list[Callable[[str], None]] = []
        self.reload_backend()

    def reload_backend(self) -> None:
        self.backend = community.get_backend(self.ctx.db)
        self.drafts = community.Drafts(self.ctx.db)

    @property
    def remote(self) -> bool:
        return isinstance(self.backend, community.RemoteBackend)

    @property
    def local(self) -> bool:
        return isinstance(self.backend, community.LocalBackend)

    def account_name(self) -> str:
        """Signed-in local profile name (prefills the contact field); "" otherwise or for the remote backend."""
        try:
            session = self.backend.session() if self.local else None
            return session.identity.name if session else ""
        except Exception:                                   # noqa: BLE001
            return ""

    def pref(self, key: str) -> Any:
        try:
            return self.prefs.get(key, PREFS_DEFAULTS.get(key)) if self.prefs else PREFS_DEFAULTS.get(key)
        except Exception:
            return PREFS_DEFAULTS.get(key)

    def set_pref(self, key: str, value: Any) -> None:
        try:
            if self.prefs:
                self.prefs.set(key, value)
        except Exception as exc:
            print(f"community: could not save {key}: {exc}", file=sys.stderr)

    def call(self, fn: Callable[[], Any], done: Callable[[Any], None] | None = None,
             fail: Callable[[BaseException], None] | None = None, token: ui.Token | None = None) -> None:
        """Local backend: run now on the GTK thread (it owns ``ctx.db``). Remote: worker thread."""
        if self.remote:
            ui.run_async(fn, done, fail or _report, token=token)
            return
        try:
            result = fn()
        except Exception as exc:                            # noqa: BLE001 - every failure is shown
            (fail or _report)(exc)
            return
        if done is not None:
            done(result)

    def subscribe(self, callback: Callable[[str], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def changed(self, what: str) -> None:
        for callback in list(self._listeners):
            try:
                callback(what)
            except Exception:                               # noqa: BLE001
                traceback.print_exc()


_SERVICES: dict[int, Service] = {}


def service_for(ctx: Any) -> Service:
    key = id(ctx.db)
    if key not in _SERVICES:
        _SERVICES[key] = Service(ctx)
    return _SERVICES[key]


def _report(exc: BaseException) -> None:
    print("community:", "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)), file=sys.stderr)


# ------------------------------------------------------------------------------------------- helpers

def _initial(name: str) -> str:
    return (name or "?").strip()[:1].upper() or "?"


def avatar(name: str, size: int = 36, colors: Sequence[str] | None = None) -> Gtk.DrawingArea:
    """Round avatar with the player's initial; colour derived from the name when no gradient is given."""
    area = Gtk.DrawingArea()
    area.set_content_width(size)
    area.set_content_height(size)
    area.set_valign(Gtk.Align.CENTER)
    digest = hashlib.sha1((name or "").encode("utf-8")).digest()
    palette = list(colors or ()) or [ui.series_color(digest[0] % 6), ui.PALETTE["bronze"]]

    def draw(_area: Gtk.DrawingArea, cr: Any, w: int, h: int) -> None:
        import cairo
        radius = min(w, h) / 2
        gradient = cairo.LinearGradient(0, 0, w, h)
        gradient.add_color_stop_rgb(0, *ui.hex_to_rgb(palette[0]))
        gradient.add_color_stop_rgb(1, *ui.hex_to_rgb(palette[-1]))
        cr.arc(w / 2, h / 2, radius - 1, 0, 2 * math.pi)
        cr.set_source(gradient)
        cr.fill_preserve()
        cr.set_source_rgba(*ui.rgba("gold", .55))
        cr.set_line_width(1.2)
        cr.stroke()
        cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(radius * 1.05)
        letter = _initial(name)
        ext = cr.text_extents(letter)
        cr.move_to(w / 2 - ext.width / 2 - ext.x_bearing, h / 2 - ext.height / 2 - ext.y_bearing)
        cr.set_source_rgba(0.08, 0.06, 0.04, .92)
        cr.show_text(letter)

    area.set_draw_func(draw)
    return area


def _root_window(widget: Gtk.Widget) -> Gtk.Window | None:
    root = widget.get_root() if widget is not None else None
    return root if isinstance(root, Gtk.Window) else None


class Dialog(Gtk.Window):
    """Modal panel in the app's dialog style: title, body, button row; Escape closes."""

    def __init__(self, parent: Gtk.Widget, title: str, subtitle: str = "", *, width: int = 520) -> None:
        super().__init__(modal=True, resizable=True, decorated=False, title=title)
        self.add_css_class("mt-dialog")
        root = _root_window(parent)
        if root is not None:
            self.set_transient_for(root)
            self.set_destroy_with_parent(True)
            if root.get_application() is not None:
                self.set_application(root.get_application())
        outer = ui.vbox(12, margin=22)
        outer.set_size_request(width, -1)
        head = ui.hbox(8)
        titles = ui.vbox(2)
        titles.set_hexpand(True)
        titles.append(ui.label(title, "mt-dialog-title", wrap=True))
        if subtitle:
            titles.append(ui.label(subtitle, "mt-caption", wrap=True))
        head.append(titles)
        head.append(ui.icon_button("window-close-symbolic", self.close, "Close"))
        outer.append(head)
        self.notice = ui.Banner("", "error")
        self.notice.set_visible(False)
        outer.append(self.notice)
        self.body = ui.vbox(10)
        outer.append(self.body)
        self.buttons = ui.hbox(8)
        self.buttons.set_halign(Gtk.Align.END)
        self.buttons.set_margin_top(6)
        outer.append(self.buttons)
        self.set_child(outer)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, keyval, *_: (self.close(), True)[1] if keyval == Gdk.KEY_Escape else False)
        self.add_controller(keys)

    def show_error(self, exc_or_text: Any, kind: str = "error") -> None:
        if isinstance(exc_or_text, BaseException):
            title, text = error_text(exc_or_text)
        else:
            title, text = str(exc_or_text), None
        self.notice.update(title, text, kind)
        self.notice.set_visible(True)

    def clear_error(self) -> None:
        self.notice.set_visible(False)


def text_view(text: str = "", *, height: int = 110, mono: bool = False) -> tuple[Gtk.TextView, Gtk.Widget]:
    view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=6, bottom_margin=6, left_margin=8,
                        right_margin=8, monospace=mono)
    view.get_buffer().set_text(text or "")
    frame = ui.scrolled(view, css="mt-textframe", min_height=height)
    return view, frame


def view_text(view: Gtk.TextView) -> str:
    buffer = view.get_buffer()
    return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)


def field(title: str, control: Gtk.Widget, hint: str = "") -> Gtk.Box:
    box = ui.vbox(4)
    box.append(ui.label(title, "mt-strong"))
    box.append(control)
    if hint:
        box.append(ui.caption(hint, wrap=True))
    control.set_hexpand(True)
    return box


def choose_file(parent: Gtk.Widget, title: str, on_path: Callable[[Path], None], *, mode: str = "open",
                initial_name: str = "", patterns: Sequence[tuple[str, str]] = ()) -> None:
    """Portal-friendly file chooser (``Gtk.FileDialog``). ``mode``: open | save | folder."""
    dialog = Gtk.FileDialog(title=title, modal=True)
    if initial_name:
        dialog.set_initial_name(initial_name)
    if patterns:
        store = Gio.ListStore.new(Gtk.FileFilter)
        for name, pattern in patterns:
            flt = Gtk.FileFilter()
            flt.set_name(name)
            flt.add_pattern(pattern)
            store.append(flt)
        dialog.set_filters(store)
    finish_name = {"open": "open_finish", "save": "save_finish", "folder": "select_folder_finish"}[mode]

    def finished(dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            chosen = getattr(dlg, finish_name)(result)
        except GLib.Error:                                  # cancelled
            return
        if chosen is not None and chosen.get_path():
            on_path(Path(chosen.get_path()))

    starter = {"open": dialog.open, "save": dialog.save, "folder": dialog.select_folder}[mode]
    starter(_root_window(parent), None, finished)


def open_folder(widget: Gtk.Widget, folder: Path) -> None:
    try:
        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(str(folder)))
        launcher.launch(_root_window(widget), None, None)
    except Exception:                                       # noqa: BLE001 - older GTK: plain URI launch
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(str(folder)).get_uri(), None)
        except GLib.Error as exc:
            ui.toast(widget, f"Could not open the folder: {exc.message}", "error")


# ------------------------------------------------------------------------------------- account bar

class AccountBar(Gtk.Box):
    """Who is signed in and which backend answers."""

    def __init__(self, service: Service) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        ui.add_classes(self, "mt-card raised")
        self.service = service
        self.avatar_slot = ui.hbox(0)
        self.append(self.avatar_slot)
        text = ui.vbox(2)
        text.set_hexpand(True)
        text.set_valign(Gtk.Align.CENTER)
        self.pill = ui.status_pill("Checking account…", "neutral")
        self.detail = ui.caption("", wrap=True)
        text.append(self.pill)
        text.append(self.detail)
        self.append(text)
        self.controls = ui.hbox(8)
        self.controls.set_valign(Gtk.Align.CENTER)
        self.append(self.controls)
        self.status: community.BackendStatus | None = None
        self.refresh()

    def refresh(self) -> None:
        self.service.call(self.service.backend.status, self._show,
                          lambda exc: self._show(community.BackendStatus(
                              "remote" if self.service.remote else "local", True, False, None, error_text(exc)[1])))

    def _show(self, status: community.BackendStatus) -> None:
        self.status = status
        ui.clear(self.controls)
        ui.clear(self.avatar_slot)
        name = status.identity.name if status.identity else ""
        self.avatar_slot.append(avatar(name or "?", 40))
        self.detail.set_text(status.detail)
        if not status.configured:
            self.pill.set_status("Community service not configured", "warning")
            self.detail.set_text("The remote backend is selected but has no URL (setting community.remote_url or "
                                 "$POE2MT_COMMUNITY_URL). Nothing was sent.")
            self.controls.append(ui.button("Use local profile", self._use_local, kind="primary"))
        elif status.signed_in:
            where = "Local profile" if status.name == "local" else "Signed in"
            self.pill.set_status(f"{name} · {where}", "success")
            self.controls.append(ui.button("Sign out", self._sign_out, kind="flat", small=True))
        elif status.name == "local":
            self.pill.set_status("Signed out", "neutral")
            self.name_entry = Gtk.Entry(placeholder_text="Profile name")
            self.name_entry.set_size_request(170, -1)
            self.name_entry.connect("activate", lambda *_: self._sign_in())
            self.controls.append(self.name_entry)
            self.controls.append(ui.button("Sign in", self._sign_in, kind="primary"))
        else:
            self.pill.set_status("Signed out", "neutral")
            self.code_entry = Gtk.Entry(placeholder_text="One-time code")
            self.code_entry.set_size_request(150, -1)
            self.controls.append(ui.button("Open sign-in page", self._open_sign_in))
            self.controls.append(self.code_entry)
            self.controls.append(ui.button("Sign in", self._sign_in_remote, kind="primary"))

    def _sign_in(self) -> None:
        name = self.name_entry.get_text().strip() if hasattr(self, "name_entry") else ""
        self.service.call(lambda: self.service.backend.sign_in(name=name or None),
                          lambda _s: self.service.changed("session"), self._failed)

    def _open_sign_in(self) -> None:
        try:
            Gtk.UriLauncher.new(self.service.backend.sign_in_url()).launch(_root_window(self), None, None)
        except Exception as exc:                            # noqa: BLE001
            self._failed(exc)

    def _sign_in_remote(self) -> None:
        code = self.code_entry.get_text().strip()
        if not code:
            self.code_entry.add_css_class("error")
            return
        self.service.call(lambda: self.service.backend.sign_in(code=code),
                          lambda _s: self.service.changed("session"), self._failed)

    def _sign_out(self) -> None:
        self.service.call(self.service.backend.sign_out, lambda _r: self.service.changed("session"), self._failed)

    def _use_local(self) -> None:
        try:
            storage.get_settings().namespace(community.SETTINGS_NAMESPACE,
                                             dict(community.SETTINGS_DEFAULTS)).set("backend", "local")
        except Exception as exc:                            # noqa: BLE001
            self._failed(exc)
            return
        self.service.reload_backend()
        self.service.changed("backend")

    def _failed(self, exc: BaseException) -> None:
        title, text = error_text(exc)
        ui.toast(self, f"{title}: {text}", "error", timeout=5)


def share_dialog(parent: Gtk.Widget, service: Service, kind: str, object_id: str | None, title: str,
                 *, note: str = "") -> None:
    """Show the one-line paste form of a bundle with Copy and Save-as-file."""
    try:
        text = service.backend.export_text(kind, object_id)
    except Exception as exc:                                # noqa: BLE001
        title_text, message = error_text(exc)
        ui.toast(parent, f"{title_text}: {message}", "error", timeout=5)
        return
    dialog = Dialog(parent, title, note or "Paste this line in chat or send the file. The receiver imports it "
                    "with “Import bundle”. Bundles are checksummed, not signed.", width=560)
    shown = ui.label(text if len(text) < 1800 else text[:1800] + "…", "mt-mono mt-caption", wrap=True,
                     selectable=True)
    shown.set_wrap_mode(Pango.WrapMode.CHAR)
    dialog.body.append(ui.well(ui.scrolled(shown, max_height=180)))
    dialog.body.append(ui.caption(f"{len(text):,} characters · kind “{kind.replace('_', ' ')}”"))

    def save() -> None:
        def write(path: Path) -> None:
            try:
                service.backend.export_file(kind, object_id, path)
                ui.toast(dialog, f"Saved {path.name}", "success")
            except Exception as exc:                        # noqa: BLE001
                dialog.show_error(exc)
        choose_file(dialog, "Save bundle", write, mode="save", initial_name=f"{kind}-{(object_id or 'me')[:8]}.json")

    dialog.buttons.append(ui.button("Save as file…", save, icon_name="document-save-symbolic"))
    dialog.buttons.append(ui.CopyButton(text, "Copy text", kind="primary"))
    dialog.present()


def import_dialog(parent: Gtk.Widget, service: Service, on_done: Callable[[community.ImportResult], None],
                  *, expect: str = "") -> None:
    """Paste a ``POE2MT1:`` line or pick a bundle file; any bundle kind is accepted."""
    if not service.local:
        ui.toast(parent, "Bundle import works with the local profile only; the remote service syncs by itself.",
                 "warning", timeout=5)
        return
    what = expect.replace("_", " ") or "listing, player card, hideout, craft or run"
    dialog = Dialog(parent, "Import bundle", f"Paste a shared {what} (POE2MT1:… line or JSON) or open a "
                    "bundle file. The checksum is verified before anything is stored.", width=560)
    view, frame = text_view("", height=140, mono=True)
    dialog.body.append(frame)
    source: dict[str, Any] = {"bytes": None}
    file_label = ui.caption("")
    dialog.body.append(file_label)

    def pick() -> None:
        def chosen(path: Path) -> None:
            try:
                data = path.read_bytes()
            except OSError as exc:
                dialog.show_error(exc)
                return
            source["bytes"] = data
            file_label.set_text(f"File: {path.name} ({format_bytes(len(data))})")
            view.get_buffer().set_text("")
        choose_file(dialog, "Open bundle", chosen, patterns=(("Bundles", "*.json"), ("All files", "*")))

    def run() -> None:
        pasted = view_text(view).strip()
        payload = pasted or source["bytes"]
        if not payload:
            dialog.show_error("Paste a bundle or choose a file first.", "warning")
            return
        try:
            result = service.backend.import_bundle(payload)
        except Exception as exc:                            # noqa: BLE001
            dialog.show_error(exc)
            return
        dialog.close()
        verb = "Added" if result.created else ("Updated" if result.updated else "Already up to date:")
        ui.toast(parent, f"{verb} {result.kind.replace('_', ' ')}. {result.detail}".strip(), "success", timeout=5)
        on_done(result)

    dialog.buttons.append(ui.button("Open file…", pick, icon_name="document-open-symbolic"))
    dialog.buttons.append(ui.button("Import", run, kind="primary"))
    dialog.present()


# =================================================================================================
# Service Board
# =================================================================================================

class ServiceBoard(Gtk.Box):
    def __init__(self, ctx: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add_css_class("mt-page")
        self.service = service_for(ctx)
        self.token = ui.Token()
        self.listings: list[Listing] = []
        self.selected_id: str | None = None
        self.view = str(self.service.pref("board_view") or "all")
        self.loaded_at: float | None = None

        self.account = AccountBar(self.service)
        self.append(self.account)
        self.notice = ui.Banner("", "info")
        self.notice.set_visible(False)
        self.append(self.notice)

        columns = ui.hbox(14)
        columns.set_vexpand(True)
        columns.append(self._build_filters())
        columns.append(self._build_list())
        columns.append(self._build_details())
        self.append(columns)

        self._unsubscribe = self.service.subscribe(self._on_service_changed)
        self.connect("destroy", lambda *_: (self._unsubscribe(), self.token.cancel()))
        self.reload()

    # ---------------------------------------------------------------- layout
    def _build_filters(self) -> Gtk.Widget:
        side = ui.Card(title="Filters", subtitle="Find the right service quickly.", kind="raised")
        side.set_size_request(236, -1)
        self.search = ui.search_entry("Title, player, contact…", lambda _t: self.apply(), width=200)
        side.add(field("Search", self.search))
        self.kind_filter = ui.dropdown([("", "All types"), ("offer", "Offers / WTS"), ("request", "Requests / WTB")],
                                       0, lambda _v: self.apply())
        side.add(field("Type", self.kind_filter))
        cats = [("", "All categories")] + [(c, c) for c in SERVICE_CATEGORIES] + [(c, c) for c in GROUP_CATEGORIES]
        self.category_filter = ui.dropdown(cats, 0, lambda _v: self.apply(), searchable=True)
        side.add(field("Category", self.category_filter))
        saved = self.service.pref("board_league") or ""
        leagues = list(DEFAULT_LEAGUES) + ([saved] if saved and saved not in DEFAULT_LEAGUES else [])
        self.league_filter = ui.dropdown([("", "All leagues")] + [(l, l) for l in leagues], saved,
                                         lambda v: (self.service.set_pref("board_league", v or ""), self.apply()))
        side.add(field("League", self.league_filter))
        self.closed_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.closed_switch.connect("notify::active", lambda *_: self.reload())
        row = ui.hbox(8)
        lab = ui.label("Show closed", "mt-strong")
        lab.set_hexpand(True)
        row.append(lab)
        row.append(self.closed_switch)
        side.add(row)
        side.add(ui.button("Clear filters", self.clear_filters, kind="flat"))
        side.add(ui.separator())
        side.add(ui.kicker("Guilds & events"))
        for category in GROUP_CATEGORIES:
            side.add(ui.button(category, lambda c=category: self.category_filter.set_value(c), kind="flat", small=True))
        side.add(ui.separator())
        side.add(ui.kicker("Board status"))
        self.status_label = ui.caption("—", wrap=True)
        side.add(self.status_label)
        self.source_label = ui.caption("", wrap=True)
        side.add(self.source_label)
        return ui.scrolled(side, hexpand=False)

    def _build_list(self) -> Gtk.Widget:
        box = ui.vbox(10)
        box.set_hexpand(True)
        head = ui.hbox(8)
        title = ui.label("Live service list", "mt-section-title")
        head.append(title)
        self.count_label = ui.caption("")
        self.count_label.set_valign(Gtk.Align.END)
        head.append(self.count_label)
        box.append(head)
        actions = ui.hbox(6)
        actions.append(ui.button("Create Service", self.create, kind="primary", icon_name="list-add-symbolic"))
        actions.append(ui.icon_button("view-refresh-symbolic", self.reload, "Refresh"))
        self.views = ui.SegmentedControl(BOARD_VIEWS, [v for v, _ in BOARD_VIEWS].index(self.view)
                                         if self.view in dict(BOARD_VIEWS) else 0, self._set_view)
        actions.append(self.views)
        actions.append(ui.spacer())
        actions.append(ui.button("Import", self.import_bundle, kind="flat", icon_name="document-open-symbolic"))
        actions.append(ui.button("History", self.show_history, kind="flat", icon_name="document-open-recent-symbolic"))
        actions.append(ui.button("Blocked", self.show_blocked, kind="flat", icon_name="action-unavailable-symbolic"))
        box.append(actions)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("mt-list")
        self.listbox.connect("row-selected", self._row_selected)
        self.states = ui.StateStack(ui.scrolled(self.listbox))
        self.states.set_vexpand(True)
        box.append(self.states)
        return box

    def _build_details(self) -> Gtk.Widget:
        self.details = ui.vbox(10)
        card = ui.Card(self.details, title="Service details", kind="raised")
        scroller = ui.scrolled(card, hexpand=False)
        scroller.set_size_request(350, -1)
        self._show_details(None)
        return scroller

    # ---------------------------------------------------------------- data
    def _on_service_changed(self, what: str) -> None:
        if what in ("session", "backend", "listings"):
            self.account.refresh()
            self.reload()

    def reload(self) -> None:
        if not self.listings:
            self.states.show_loading("Loading services…")
        status = None if self.closed_switch.get_active() else "active"
        backend = self.service.backend
        self.service.call(lambda: backend.list_listings(status=status, limit=500), self._loaded, self._failed,
                          token=self.token.renew())

    def _loaded(self, listings: list[Listing]) -> None:
        self.listings = list(listings)
        self.loaded_at = time.time()
        leagues = sorted({l.league for l in self.listings if l.league} - set(DEFAULT_LEAGUES))
        current = self.league_filter.get_value()
        self.league_filter.set_options([("", "All leagues")] + [(l, l) for l in (*DEFAULT_LEAGUES, *leagues)],
                                       current or "")
        if self.service.remote:
            info = self.service.backend.last_read
            if info.stale:
                self.notice.update("Service unreachable - showing the last copy", f"updated "
                                   f"{ui.format_since(info.fetched_at)} · {info.error}", "warning")
                self.notice.set_visible(True)
            else:
                self.notice.set_visible(False)
            self.source_label.set_text("Remote community service · live")
        else:
            self.notice.set_visible(False)
            self.source_label.set_text("Local community: services you create plus bundles you import. Coins and "
                                       "trust are this installation's own records.")
        self.apply()

    def _failed(self, exc: BaseException) -> None:
        title, text = error_text(exc)
        if self.listings:                                   # keep the last good list visible with its age
            self.notice.update(f"Refresh failed - showing services from {ui.format_since(self.loaded_at)}", text,
                               "warning")
            self.notice.set_action(ui.button("Retry", self.reload, small=True))
            self.notice.set_visible(True)
            return
        if isinstance(exc, community.NotConfigured):
            self.states.show_error(title, text + " Switch to the local profile in the bar above, or configure the "
                                   "remote URL.", on_retry=self.reload)
        else:
            self.states.show_error(title, text, on_retry=self.reload)

    def clear_filters(self) -> None:
        self.search.set_text("")
        self.kind_filter.set_value("")
        self.category_filter.set_value("")
        self.league_filter.set_value("")

    def _set_view(self, view: str) -> None:
        self.view = view
        self.service.set_pref("board_view", view)
        self.apply()

    def apply(self) -> None:
        counts = board_counts(self.listings)
        for index, (view, label) in enumerate(BOARD_VIEWS):
            self.views.buttons[index].set_label(f"{label}  {counts.get(view, 0)}")
        self.status_label.set_text(board_status_text(counts))
        shown = filter_listings(self.listings, view=self.view, category=self.category_filter.get_value() or "",
                                league=self.league_filter.get_value() or "", kind=self.kind_filter.get_value() or "",
                                query=self.search.get_text())
        self.count_label.set_text(f"{len(shown)} of {len(self.listings)} listings")
        ui.clear(self.listbox)
        keep = None
        for listing in shown:
            row = Gtk.ListBoxRow()
            row.listing = listing                                  # type: ignore[attr-defined]
            row.set_child(self._listing_row(listing))
            self.listbox.append(row)
            if listing.id == self.selected_id:
                keep = row
        if not self.listings:
            create = ui.button("Create Service", self.create, kind="primary")
            self.states.show_empty("No services yet", "Create the first one, or import a listing someone shared "
                                   "with you (Import).", icon_name="system-users-symbolic", action=create)
        elif not shown:
            self.states.show_empty("Nothing matches", "No service matches this view and these filters.",
                                   action=ui.button("Clear filters", self.clear_filters))
        else:
            self.states.show_content()
        if keep is not None:
            self.listbox.select_row(keep)
            self._show_details(keep.listing)                       # type: ignore[attr-defined]
        else:
            fresh = next((l for l in self.listings if l.id == self.selected_id), None)
            self._show_details(fresh)

    def _listing_row(self, listing: Listing) -> Gtk.Widget:
        row = ui.hbox(12, css="mt-card")
        ui.set_margins(row, 3, 2)
        row.append(avatar(listing.owner_name, 38))
        main = ui.vbox(3)
        main.set_hexpand(True)
        top = ui.hbox(8)
        top.append(ui.badge(KIND_TAGS.get(listing.kind, "?"), "accent" if listing.kind == "offer" else "info"))
        top.append(ui.label(listing.title, "mt-strong", ellipsize=True))
        if listing.origin == "import":
            top.append(ui.badge("Imported", "plain", tooltip="Shared by its owner as a bundle"))
        main.append(top)
        bits = [listing.owner_name or "?", ui.format_since(listing.created_at)]
        if listing.my_status in ("joined", "confirmed"):
            bits.append(f"you {listing.my_status}")
        main.append(ui.caption("  ·  ".join(bits), ellipsize=True))
        row.append(main)
        where = ui.vbox(1)
        where.set_size_request(150, -1)
        where.append(ui.label(listing.category, "mt-gold", ellipsize=True))
        where.append(ui.caption(listing.league, ellipsize=True))
        row.append(where)
        players = ui.vbox(1)
        players.set_size_request(64, -1)
        players.append(ui.kicker("Players"))
        players.append(ui.label(capacity_text(listing), "mt-value", xalign=0.5))
        row.append(players)
        price = ui.vbox(1)
        price.set_size_request(110, -1)
        price.append(ui.kicker("Price"))
        if listing.price:
            amount = ui.CurrencyAmount(listing.price, listing.currency)
            amount.set_tooltip_text(price_text(listing))
            price.append(amount)
        else:
            price.append(ui.label("Free", "mt-muted"))
        row.append(price)
        row.append(ui.badge(STATUS_LABELS.get(listing.status, listing.status), STATUS_BADGE.get(listing.status, "")))
        return row

    def _row_selected(self, _box: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        self.selected_id = row.listing.id                          # type: ignore[attr-defined]
        self._show_details(row.listing)                            # type: ignore[attr-defined]

    # ---------------------------------------------------------------- details
    def _show_details(self, listing: Listing | None) -> None:
        box = self.details
        ui.clear(box)
        if listing is None:
            box.append(ui.empty_view("Select a service", "Pick a listing to see its details, contact and players.",
                                     icon_name="view-list-symbolic"))
            return
        owner = ui.hbox(10)
        owner.append(avatar(listing.owner_name, 42))
        who = ui.vbox(1)
        who.append(ui.label(listing.owner_name or "?", "mt-strong"))
        origin = {"local": "Created here", "import": "Shared by this player (bundle, not verified)",
                  "remote": "Community service"}.get(listing.origin, listing.origin)
        who.append(ui.caption("You" if listing.is_owner else origin))
        owner.append(who)
        box.append(owner)
        box.append(ui.label(listing.title, "mt-h2", wrap=True))
        box.append(ui.caption(f"{KIND_LABELS.get(listing.kind, listing.kind)} · {listing.category} · {listing.league}",
                              wrap=True))
        stats = ui.hbox(18)
        price = ui.vbox(2)
        price.append(ui.kicker("Price / payment"))
        price.append(ui.CurrencyAmount(listing.price, listing.currency, large=True) if listing.price
                     else ui.label("Free", "mt-value"))
        stats.append(price)
        players = ui.vbox(2)
        players.append(ui.kicker("Players"))
        players.append(ui.label(capacity_text(listing), "mt-value"))
        stats.append(players)
        state = ui.vbox(2)
        state.append(ui.kicker("Status"))
        state.append(ui.badge(STATUS_LABELS.get(listing.status, listing.status), STATUS_BADGE.get(listing.status, "")))
        stats.append(state)
        box.append(stats)
        box.append(ui.caption(f"Posted {ui.format_since(listing.created_at)} · updated "
                              f"{ui.format_since(listing.updated_at)} · revision {listing.revision}"))

        box.append(ui.kicker("Description"))
        box.append(ui.well(ui.label(listing.description or "No description.",
                                    None if listing.description else "mt-muted", wrap=True, selectable=True)))

        box.append(ui.kicker("Contact"))
        contact = ui.hbox(8)
        whisper = community.contact_text(listing)
        text = ui.vbox(2)
        text.set_hexpand(True)
        text.append(ui.label(f"@{listing.contact}" if listing.contact else "No contact given", "mt-gold"
                             if listing.contact else "mt-muted", selectable=True))
        if whisper:
            text.append(ui.caption(whisper, wrap=True))
        contact.append(text)
        if whisper:
            contact.append(ui.CopyButton(whisper, "Copy", small=True, tooltip="Copy the in-game whisper"))
        box.append(ui.well(contact))

        people = listing.participants
        box.append(ui.kicker(f"Joined players ({len(listing.active_participants)})"))
        if not people:
            box.append(ui.caption("No players joined yet."))
        for person in people:
            line = ui.hbox(8)
            line.append(avatar(person.name, 26))
            info = ui.vbox(1)
            info.set_hexpand(True)
            info.append(ui.label(person.name, "mt-strong", ellipsize=True))
            extra = " · ".join(x for x in (f"@{person.contact}" if person.contact else "", person.note) if x)
            if extra:
                info.append(ui.caption(extra, wrap=True))
            line.append(info)
            line.append(ui.badge(person.status.title(), PARTICIPANT_BADGE.get(person.status, "")))
            if listing.is_owner and listing.is_open and person.active:
                if person.status == "joined":
                    line.append(ui.icon_button("object-select-symbolic",
                                               lambda p=person: self._participant(listing, p.profile_id, "confirmed"),
                                               "Confirm player", small=True))
                line.append(ui.icon_button("list-remove-symbolic",
                                           lambda p=person: self._participant(listing, p.profile_id, "removed"),
                                           "Remove player", small=True))
            box.append(line)

        box.append(ui.separator())
        if listing.is_owner:
            box.append(ui.kicker("Your service"))
            if listing.is_open:
                box.append(ui.button("Edit Service", lambda: self.edit(listing), icon_name="document-edit-symbolic"))
            options = [(s, STATUS_LABELS[s]) for s in community.LISTING_STATUSES]
            self._status_guard = True
            status = ui.dropdown(options, listing.status, lambda v: self._owner_status(listing, v, status))
            self._status_guard = False
            status.set_sensitive(listing.is_open)
            box.append(field("Owner status", status, "Completed and Cancelled close the service for good."
                             if listing.is_open else "This service is closed."))
            if listing.origin == "local" and people:
                box.append(ui.caption("Players who joined through a bundle get your updates when you share it again."))
        else:
            can, why = join_state(listing)
            actions = ui.hbox(8)
            if listing.my_status in ("joined", "confirmed") and listing.is_open:
                actions.append(ui.button("Leave service", lambda: self._leave(listing), kind="danger"))
            else:
                join = ui.button("Join Service", lambda: self._join(listing), kind="primary")
                join.set_sensitive(can)
                if why:
                    join.set_tooltip_text(why)
                actions.append(join)
            actions.append(ui.button("Block player", lambda: self._block(listing), kind="flat",
                                     icon_name="action-unavailable-symbolic"))
            box.append(actions)
            if not can and why and listing.my_status not in ("joined", "confirmed"):
                box.append(ui.caption(why))
            if listing.origin == "import" and listing.my_status in ("joined", "confirmed"):
                box.append(ui.inline_notice("Send your copy back so the owner sees that you joined: Share → Copy "
                                            "text, then paste it to them.", "info", dismissible=False))
        share = ui.hbox(8)
        share.append(ui.button("Share", lambda: share_dialog(self, self.service, "listing", listing.id,
                                                              f"Share “{listing.title}”"), icon_name="send-to-symbolic"))
        share.append(ui.button("History", lambda: self.show_history(listing), kind="flat"))
        box.append(share)

    # ---------------------------------------------------------------- actions
    def _done(self, message: str, kind: str = "success") -> Callable[[Any], None]:
        def done(result: Any) -> None:
            if isinstance(result, Listing):
                self.selected_id = result.id
            ui.toast(self, message, kind)
            self.service.changed("listings")
        return done

    def _fail(self, exc: BaseException) -> None:
        title, text = error_text(exc)
        ui.toast(self, f"{title}: {text}", "error", timeout=6)
        if isinstance(exc, (community.NotFound, community.Conflict, community.PermissionDenied)):
            self.reload()

    def _participant(self, listing: Listing, profile_id: str, status: str) -> None:
        self.service.call(lambda: self.service.backend.set_participant_status(listing.id, profile_id, status),
                          self._done(f"Player {status}"), self._fail)

    def _owner_status(self, listing: Listing, value: str, widget: Gtk.DropDown) -> None:
        if getattr(self, "_status_guard", False) or value == listing.status:
            return
        backend = self.service.backend
        if value in ("open", "in_progress"):
            self.service.call(lambda: backend.update_listing(listing.id, {"status": value}),
                              self._done(f"Marked {STATUS_LABELS[value]}"), self._fail)
            return

        def revert() -> None:
            self._status_guard = True
            widget.set_value(listing.status)
            self._status_guard = False

        body = (f"“{listing.title}” will be closed as {value}. "
                + ("Completing a service with players adds trust. " if value == "completed" else "")
                + "This cannot be undone.")
        ui.confirm(self, f"{STATUS_LABELS[value]} this service?", body,
                   lambda: self.service.call(lambda: backend.close_listing(listing.id, outcome=value),
                                             self._done(f"Service {value}"), self._fail),
                   confirm_label=STATUS_LABELS[value], destructive=value == "cancelled", on_cancel=revert)

    def _join(self, listing: Listing) -> None:
        if not self._signed_in():
            return
        terms = community.join_terms(listing)
        dialog = Dialog(self, f"Join “{listing.title}”", f"{listing.category} · {listing.league} · hosted by "
                        f"{listing.owner_name}", width=460)
        kind = {"pay": "warning", "receive": "success", "free": "info"}[terms["direction"]]
        heading = {"pay": "Payment", "receive": "Receipt", "free": "No payment"}[terms["direction"]]
        dialog.body.append(ui.Banner(f"{heading}: {terms['text']}", kind,
                                     detail="Payment happens in game between you and the other player; the board "
                                            "only records who joined."))
        contact = Gtk.Entry(placeholder_text="Your character name (for the owner to whisper)")
        note = Gtk.Entry(placeholder_text="Optional note, e.g. available after 20:00 UTC")
        dialog.body.append(field("Your contact", contact))
        dialog.body.append(field("Note", note))
        request_id = community.new_request_id()               # one per user action, reused on retry

        def confirm() -> None:
            dialog.clear_error()

            def joined(result: Listing) -> None:
                dialog.close()
                self._done("Joined. Whisper the owner to arrange the service.")(result)
            self.service.call(lambda: self.service.backend.join_listing(
                listing.id, note=note.get_text().strip(), contact=contact.get_text().strip().lstrip("@"),
                request_id=request_id), joined, dialog.show_error)

        dialog.buttons.append(ui.button("Cancel", dialog.close))
        dialog.buttons.append(ui.button("Confirm join", confirm, kind="primary"))
        dialog.present()

    def _leave(self, listing: Listing) -> None:
        ui.confirm(self, "Leave this service?", f"You will be removed from “{listing.title}”.",
                   lambda: self.service.call(lambda: self.service.backend.leave_listing(listing.id),
                                             self._done("You left the service", "info"), self._fail),
                   confirm_label="Leave", destructive=True)

    def _block(self, listing: Listing) -> None:
        def go() -> None:
            self.service.call(lambda: self.service.backend.block(listing.owner_id, name=listing.owner_name,
                                                                 reason=f"from service “{listing.title}”"),
                              self._done(f"Blocked {listing.owner_name}", "info"), self._fail)
        ui.confirm(self, f"Block {listing.owner_name}?", "Their services, crafts, hideouts and cards are hidden and "
                   "their bundles refused. You can unblock under Blocked.", go, confirm_label="Block", destructive=True)

    def _signed_in(self) -> bool:
        if self.account.status and self.account.status.signed_in:
            return True
        ui.toast(self, "Sign in first (bar at the top).", "warning")
        return False

    def create(self) -> None:
        if self._signed_in():
            ListingDialog(self, self.service, None, lambda listing: self._done("Service published")(listing)).present()

    def edit(self, listing: Listing) -> None:
        ListingDialog(self, self.service, listing, lambda saved: self._done("Service updated")(saved)).present()

    def import_bundle(self) -> None:
        import_dialog(self, self.service, lambda _r: self.service.changed("listings"), expect="listing")

    def show_history(self, listing: Listing | None = None) -> None:
        backend = self.service.backend
        target = listing.id if listing else None

        def show(events: list[ListingEvent]) -> None:
            dialog = Dialog(self, f"History · {listing.title}" if listing else "My service history",
                            "Newest first." if events else "", width=640)
            table = ui.DataTable([
                ui.Column("at", "When", format=lambda v: ui.format_datetime(v), width=140),
                ui.Column(lambda e: e.title or ui.DASH, "Service", expand=True),
                ui.Column(event_sentence, "What happened", expand=True),
            ], events, sort=("at", True), empty_text="No history yet", min_height=320)
            dialog.body.append(table)
            dialog.buttons.append(ui.button("Close", dialog.close, kind="primary"))
            dialog.present()
        self.service.call(lambda: backend.listing_history(target, limit=200), show, self._fail)

    def show_blocked(self) -> None:
        backend = self.service.backend

        def show(blocks: list[community.Block]) -> None:
            dialog = Dialog(self, "Blocked players", "Blocked players' content is hidden everywhere and their "
                            "bundles are refused.", width=480)
            if not blocks:
                dialog.body.append(ui.empty_view("Nobody is blocked", None, icon_name="emblem-ok-symbolic"))
            for block in blocks:
                line = ui.hbox(10)
                line.append(avatar(block.name, 28))
                info = ui.vbox(1)
                info.set_hexpand(True)
                info.append(ui.label(block.name or block.profile_id[:8], "mt-strong"))
                info.append(ui.caption(f"{block.reason or 'No reason'} · {ui.format_since(block.created_at)}"))
                line.append(info)

                def unblock(b: community.Block = block, row: Gtk.Widget = line) -> None:
                    self.service.call(lambda: backend.unblock(b.profile_id),
                                      lambda _ok: (row.set_sensitive(False), self.service.changed("listings")),
                                      dialog.show_error)
                line.append(ui.button("Unblock", unblock, small=True))
                dialog.body.append(line)
            dialog.buttons.append(ui.button("Close", dialog.close, kind="primary"))
            dialog.present()
        self.service.call(backend.blocked, show, self._fail)


class ListingDialog(Dialog):
    """Create or edit a service. New services go through ``community.publish`` so a failed publish keeps a
    draft with its request id (no double post on retry)."""

    def __init__(self, parent: Gtk.Widget, service: Service, listing: Listing | None,
                 on_saved: Callable[[Listing], None]) -> None:
        super().__init__(parent, "Edit service" if listing else "Create service",
                         "One listing on the Service Board. Required fields are marked *.", width=620)
        self.service, self.listing, self.on_saved = service, listing, on_saved
        self.draft_id: str | None = None
        values = listing_form_values(listing) if listing else {"kind": "offer", "category": SERVICE_CATEGORIES[0],
                                                               "currency": "divine", "capacity": 0}
        if listing is None:
            drafts = service.drafts.list("listing")
            if drafts:
                draft = drafts[0]
                self.draft_id = draft.id
                values.update({k: v for k, v in draft.payload.items() if v is not None})
                if values.get("capacity") is None:
                    values["capacity"] = 0
                self.notice.update("Restored an unsent draft", f"Saved {ui.format_since(draft.updated_at)}"
                                   + (f" · last error: {draft.last_error}" if draft.last_error else ""), "info")
                self.notice.set_action(ui.button("Discard draft", self._discard, small=True))
                self.notice.set_visible(True)
            if not values.get("contact") and service.account_name():
                values["contact"] = service.account_name()
            if not values.get("league"):
                values["league"] = service.pref("board_league") or DEFAULT_LEAGUES[0]
        grid = Gtk.Grid(column_spacing=14, row_spacing=10, column_homogeneous=True)
        self.kind = ui.dropdown(list(KIND_LABELS.items()), values.get("kind", "offer"))
        self.category = ui.dropdown([(c, c) for c in LISTING_CATEGORIES], values.get("category"), searchable=True)
        self.title_entry = Gtk.Entry(text=values.get("title", ""), placeholder_text="e.g. Arbiter of Ash carry")
        self.contact = Gtk.Entry(text=values.get("contact", ""), placeholder_text="Character to whisper")
        leagues = list(DEFAULT_LEAGUES)
        if values.get("league") and values["league"] not in leagues:
            leagues.append(values["league"])
        self.league = ui.dropdown(leagues, values.get("league") or leagues[0])
        self.capacity = Gtk.SpinButton.new_with_range(0, 1000, 1)
        self.capacity.set_value(float(values.get("capacity") or 0))
        self.price = Gtk.Entry(text=str(values.get("price") or ""), placeholder_text="0 = free",
                               input_purpose=Gtk.InputPurpose.NUMBER)
        currencies = list(CURRENCIES)
        if values.get("currency") and values["currency"] not in dict(currencies):
            currencies.append((values["currency"], values["currency"]))
        self.currency = ui.dropdown(currencies, values.get("currency") or "divine")
        self.description, description_frame = text_view(values.get("description", ""), height=96)
        self.fields = {"kind": self.kind, "category": self.category, "title": self.title_entry,
                       "contact": self.contact, "league": self.league, "capacity": self.capacity,
                       "price": self.price, "currency": self.currency}
        grid.attach(field("Type", self.kind), 0, 0, 1, 1)
        grid.attach(field("Category *", self.category), 1, 0, 1, 1)
        grid.attach(field("Title *", self.title_entry), 0, 1, 2, 1)
        grid.attach(field("Your PoE2 nickname", self.contact, "Shown as the whisper target."), 0, 2, 1, 1)
        grid.attach(field("League *", self.league), 1, 2, 1, 1)
        grid.attach(field("Description", description_frame), 0, 3, 2, 1)
        grid.attach(field("Player slots", self.capacity, "0 = no limit. The host never takes a slot."), 0, 4, 1, 1)
        grid.attach(field("Price / payment", self.price), 1, 4, 1, 1)
        grid.attach(field("Currency", self.currency, "Used when a price is set."), 1, 5, 1, 1)
        self.body.append(grid)
        if listing is None:
            self.body.append(ui.caption(f"Creating a service awards {community.LISTING_COINS:g} MT Coin (up to "
                                        f"{community.LISTING_REWARDS_PER_DAY} a day) and "
                                        f"{community.XP_RULES['listing_created']} XP on the local profile."))
        self.buttons.append(ui.button("Cancel", self.close))
        self.buttons.append(ui.button("Save changes" if listing else "Publish Service", self.save, kind="primary"))

    def _discard(self) -> None:
        if self.draft_id:
            self.service.drafts.delete(self.draft_id)
            self.draft_id = None
        self.clear_error()

    def values(self) -> dict[str, Any]:
        return {"kind": self.kind.get_value(), "category": self.category.get_value(),
                "title": self.title_entry.get_text(), "contact": self.contact.get_text(),
                "league": self.league.get_value(), "capacity": self.capacity.get_value_as_int(),
                "price": self.price.get_text(), "currency": self.currency.get_value(),
                "description": view_text(self.description)}

    def mark(self, errors: Mapping[str, str]) -> None:
        for name, widget in self.fields.items():
            (widget.add_css_class if name in errors else widget.remove_css_class)("error")

    def save(self) -> None:
        payload, errors = parse_listing_form(self.values())
        self.mark(errors)
        if errors:
            self.notice.update("Check the form", "; ".join(f"{k} {v}" for k, v in errors.items()), "warning")
            self.notice.set_visible(True)
            return
        self.clear_error()
        backend = self.service.backend
        if self.listing is not None:
            changes = dict(payload)
            self.service.call(lambda: backend.update_listing(self.listing.id, changes), self._saved, self._failed)
            return
        drafts = self.service.drafts
        self.service.call(lambda: community.publish(backend, drafts, "listing", payload, draft_id=self.draft_id),
                          self._saved, self._failed)

    def _saved(self, listing: Listing) -> None:
        self.close()
        self.on_saved(listing)

    def _failed(self, exc: BaseException) -> None:
        draft_id = getattr(exc, "draft_id", None)
        if draft_id:
            self.draft_id = draft_id
        self.mark(getattr(exc, "fields", None) or {})
        self.show_error(exc)
        if draft_id:
            title, text = error_text(exc)
            self.notice.update(title, f"{text} Your draft is kept; Publish again retries it safely.", "error")


# =================================================================================================
# Player Card
# =================================================================================================

class CardBanner(Gtk.DrawingArea):
    """Card banner painted for the equipped banner style (bronze filigree, obsidian or the default)."""

    def __init__(self, style: str = "") -> None:
        super().__init__()
        self.style = style
        self.set_content_height(118)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def set_style(self, style: str) -> None:
        self.style = style
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: Any, w: int, h: int) -> None:
        import cairo
        top, bottom, accent = BANNER_COLORS.get(self.style, BANNER_COLORS[""])
        radius = 8
        cr.new_sub_path()
        cr.arc(w - radius, radius, radius, -math.pi / 2, 0)
        cr.line_to(w, h)
        cr.line_to(0, h)
        cr.arc(radius, radius, radius, math.pi, 3 * math.pi / 2)
        cr.close_path()
        cr.save()
        cr.clip()
        gradient = cairo.LinearGradient(0, 0, w * .35, h)
        gradient.add_color_stop_rgb(0, *ui.hex_to_rgb(top))
        gradient.add_color_stop_rgb(1, *ui.hex_to_rgb(bottom))
        cr.set_source(gradient)
        cr.paint()
        r, g, b = ui.hex_to_rgb(accent)
        if self.style == "bronze-filigree":
            cr.set_line_width(1.0)
            for i in range(-6, 28):                       # filigree: two families of thin arcs
                cr.set_source_rgba(r, g, b, .16 if i % 2 else .09)
                cr.arc(i * 34, h * 1.25, 70, math.pi * 1.1, math.pi * 1.9)
                cr.stroke()
        elif self.style == "obsidian":
            sheen = cairo.LinearGradient(0, 0, w, h)
            sheen.add_color_stop_rgba(0.35, 1, 1, 1, 0)
            sheen.add_color_stop_rgba(0.5, r, g, b, .22)
            sheen.add_color_stop_rgba(0.65, 1, 1, 1, 0)
            cr.set_source(sheen)
            cr.paint()
        else:
            glow = cairo.RadialGradient(w * .8, h * .1, 4, w * .8, h * .1, w * .6)
            glow.add_color_stop_rgba(0, r, g, b, .35)
            glow.add_color_stop_rgba(1, r, g, b, 0)
            cr.set_source(glow)
            cr.paint()
        cr.restore()
        cr.set_source_rgba(*ui.rgba("gold", .5))
        cr.set_line_width(1)
        cr.move_to(0, h - .5)
        cr.line_to(w, h - .5)
        cr.stroke()


class PlayerCardPage(Gtk.Box):
    def __init__(self, ctx: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add_css_class("mt-page")
        self.service = service_for(ctx)
        self.card: PlayerCard | None = None
        self.viewing: str | None = None                    # profile id of an imported card being viewed
        self.shop: list[ShopItem] = []
        self.phase = 0.0
        self.look = cosmetic_look(PlayerCard())

        self.account = AccountBar(self.service)
        self.append(self.account)
        self.states = ui.StateStack()
        self.states.set_vexpand(True)
        self.append(self.states)

        content = ui.hbox(16)
        content.set_vexpand(True)
        left = ui.vbox(12)
        left.set_size_request(440, -1)
        left.append(self._build_card())
        left.append(self._build_daily())
        left.append(self._build_tiles())
        content.append(ui.scrolled(left, hexpand=False))
        right = ui.vbox(10)
        right.set_hexpand(True)
        self.tabs = ui.SegmentedControl([("shop", "Community Shop"), ("leaderboard", "Leaderboard"),
                                         ("cosmetics", "Cosmetics & profile"), ("activity", "Activity")], 0,
                                        lambda v: self.stack.set_visible_child_name(v))
        right.append(self.tabs)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.stack.add_named(self._build_shop(), "shop")
        self.stack.add_named(self._build_leaderboard(), "leaderboard")
        self.stack.add_named(self._build_cosmetics(), "cosmetics")
        self.stack.add_named(self._build_activity(), "activity")
        right.append(self.stack)
        content.append(right)
        self.states.set_content(content)

        self._tick_id = 0
        self._minute = 0
        self.connect("map", self._start_ticks)
        self.connect("unmap", self._stop_ticks)
        self._unsubscribe = self.service.subscribe(self._on_service_changed)
        self.connect("destroy", lambda *_: self._unsubscribe())
        self.reload()

    # ---------------------------------------------------------------- layout
    def _build_card(self) -> Gtk.Widget:
        frame = ui.vbox(0, css="mt-card flush raised")
        overlay = Gtk.Overlay()
        self.banner = CardBanner()
        overlay.set_child(self.banner)
        self.avatar_slot = ui.hbox(0)
        self.avatar_slot.set_halign(Gtk.Align.START)
        self.avatar_slot.set_valign(Gtk.Align.END)
        ui.set_margins(self.avatar_slot, 0, 0, 12, 18)
        overlay.add_overlay(self.avatar_slot)
        self.viewing_badge = ui.badge("", "warning")
        self.viewing_badge.set_halign(Gtk.Align.END)
        self.viewing_badge.set_valign(Gtk.Align.START)
        ui.set_margins(self.viewing_badge, 10)
        self.viewing_badge.set_visible(False)
        overlay.add_overlay(self.viewing_badge)
        frame.append(overlay)
        body = ui.vbox(10, margin=16)
        head = ui.hbox(14)
        names = ui.vbox(2)
        names.set_hexpand(True)
        self.name_label = Gtk.Label(xalign=0, use_markup=True)
        self.name_label.add_css_class("mt-h1")
        self.title_label = ui.label("", "mt-kicker")
        names.append(self.name_label)
        names.append(self.title_label)
        head.append(names)
        self.level_badge = ui.badge("Level 1", "accent")
        head.append(self.level_badge)
        body.append(head)
        ranks = ui.hbox(8)
        self.trust_badge = ui.badge("Newcomer", "info")
        ranks.append(self.trust_badge)
        self.provider_badge = ui.badge("Local profile", "plain",
                                       tooltip="Values are this installation's own records, not the official "
                                               "community's.")
        ranks.append(self.provider_badge)
        self.since_label = ui.caption("")
        ranks.append(self.since_label)
        body.append(ranks)
        self.xp_bar = Gtk.ProgressBar(show_text=True)
        body.append(self.xp_bar)
        actions = ui.hbox(8)
        actions.append(ui.button("Share card", self.share, icon_name="send-to-symbolic", small=True))
        actions.append(ui.button("Import card", self.import_card, kind="flat", icon_name="document-open-symbolic",
                                 small=True))
        self.back_button = ui.button("Back to my card", self.back, kind="flat", small=True)
        self.back_button.set_visible(False)
        actions.append(self.back_button)
        self.block_button = ui.button("Block player", self.block_viewed, kind="flat", small=True)
        self.block_button.set_visible(False)
        actions.append(self.block_button)
        body.append(actions)
        frame.append(body)
        return frame

    def _build_daily(self) -> Gtk.Widget:
        card = ui.Card(title="Daily reward", subtitle="Resets at midnight UTC.", kind="accent")
        row = ui.hbox(12)
        self.daily_text = ui.vbox(2)
        self.daily_text.set_hexpand(True)
        self.daily_main = ui.label("", "mt-strong", wrap=True)
        self.daily_note = ui.caption("", wrap=True)
        self.daily_text.append(self.daily_main)
        self.daily_text.append(self.daily_note)
        row.append(self.daily_text)
        self.claim_button = ui.button("Claim", self.claim, kind="primary", icon_name="emblem-favorite-symbolic")
        row.append(self.claim_button)
        card.add(row)
        card.add(ui.caption(f"{community.DAILY_COINS:g} MT Coin + {community.DAILY_XP} XP a day; every "
                            f"{community.STREAK_BONUS_EVERY}th day in a row adds {community.STREAK_BONUS_COINS:g} "
                            "bonus coins. Missing a day restarts the streak.", wrap=True))
        return card

    def _build_tiles(self) -> Gtk.Widget:
        grid = Gtk.Grid(column_spacing=10, row_spacing=10, column_homogeneous=True)
        self.tiles = {
            "coins": ui.StatTile("MT Coins", ui.DASH),
            "trust": ui.StatTile("Trust", ui.DASH),
            "streak": ui.StatTile("Streak", ui.DASH),
            "services": ui.StatTile("Services", ui.DASH),
        }
        for i, tile in enumerate(self.tiles.values()):
            grid.attach(tile, i % 2, i // 2, 1, 1)
        return grid

    def _build_shop(self) -> Gtk.Widget:
        box = ui.vbox(10)
        self.shop_caption = ui.caption("Spend MT Coins on cosmetics for your card. Items are this build's own "
                                       "catalogue (the original shop list is not public).", wrap=True)
        box.append(self.shop_caption)
        self.shop_flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=3,
                                     min_children_per_line=1, column_spacing=10, row_spacing=10, homogeneous=True)
        box.append(ui.scrolled(self.shop_flow))
        return box

    def _build_leaderboard(self) -> Gtk.Widget:
        box = ui.vbox(10)
        head = ui.hbox(10)
        self.board_kind = ui.SegmentedControl([(k, LEADERBOARD_LABELS[k]) for k in community.LEADERBOARD_KINDS], 0,
                                              lambda _v: self.load_leaderboard())
        head.append(self.board_kind)
        self.board_caption = ui.caption("", wrap=True)
        self.board_caption.set_hexpand(True)
        head.append(self.board_caption)
        box.append(head)
        self.board_table = ui.DataTable([
            ui.Column("rank", "#", numeric=True, width=50),
            ui.Column("name", "Player", expand=True,
                      render=lambda e: self._board_name(e)),
            ui.Column("value", "Value", numeric=True, width=120,
                      format=lambda v: ui.format_number(v, 2 if self.board_kind.value == "coins" else 0)),
        ], sort=("rank", False), empty_text="Nobody on this board yet", on_activate=self.view_player,
            min_height=300)
        box.append(ui.Card(self.board_table, kind="flush"))
        box.append(ui.caption("Double-click a player to view their card. Others appear after you import the card "
                              "they share.", wrap=True))
        return box

    def _board_name(self, entry: community.LeaderboardEntry) -> Gtk.Widget:
        row = ui.hbox(6)
        row.append(ui.label(entry.name, "mt-gold" if entry.is_self else None, ellipsize=True))
        if entry.is_self:
            row.append(ui.badge("You", "accent"))
        return row

    def _build_cosmetics(self) -> Gtk.Widget:
        self.cosmetics_box = ui.vbox(12)
        return ui.scrolled(self.cosmetics_box)

    def _build_activity(self) -> Gtk.Widget:
        box = ui.vbox(10)
        self.activity_caption = ui.caption("Every coin, XP and trust change of the local profile, newest first.",
                                           wrap=True)
        box.append(self.activity_caption)
        self.ledger_table = ui.DataTable([
            ui.Column("at", "When", format=lambda v: ui.format_datetime(v), width=150),
            ui.Column(lambda r: LEDGER_LABELS.get(r.get("kind"), str(r.get("kind", "")).replace("_", " ").title()),
                      "Reason", expand=True),
            ui.Column("coins", "Coins", numeric=True, format=lambda v: ui.format_number(v, sign=True) if v else "",
                      css=lambda r: "mt-up" if (r.get("coins") or 0) > 0 else ("mt-down" if (r.get("coins") or 0) < 0
                                                                               else None)),
            ui.Column("xp", "XP", numeric=True, format=lambda v: f"+{v}" if v else ""),
            ui.Column("trust", "Trust", numeric=True, format=lambda v: ui.format_number(v, sign=True) if v else ""),
        ], sort=("at", True), empty_text="No activity yet: claim the daily reward or create a service", min_height=300)
        box.append(ui.Card(self.ledger_table, kind="flush"))
        return box

    # ---------------------------------------------------------------- data
    def _on_service_changed(self, what: str) -> None:
        self.account.refresh()
        self.reload()

    def reload(self) -> None:
        backend = self.service.backend
        target = self.viewing
        if self.card is None:
            self.states.show_loading("Loading your card…")
        self.service.call(lambda: backend.player_card(target), self._loaded, self._failed)

    def _failed(self, exc: BaseException) -> None:
        title, text = error_text(exc)
        if isinstance(exc, community.NotSignedIn):
            self.states.show_empty("Sign in to see your Player Card",
                                   "Choose a profile name in the bar above. A local profile keeps coins, XP, "
                                   "streak and cosmetics on this computer.", icon_name="avatar-default-symbolic")
            self.card = None
        elif isinstance(exc, community.NotFound) and self.viewing:
            ui.toast(self, text, "warning")
            self.back()
        elif self.card is not None:
            ui.toast(self, f"{title}: {text}", "error", timeout=5)
        else:
            self.states.show_error(title, text, on_retry=self.reload)

    def _loaded(self, card: PlayerCard) -> None:
        self.card = card
        self.states.show_content()
        backend = self.service.backend
        self.service.call(backend.shop_items, self._shop_loaded, lambda exc: self._shop_loaded([]))
        self.look = cosmetic_look(card, self.shop)
        self._render_card()
        self.load_leaderboard()
        self._load_ledger()
        self._render_cosmetics()

    def _render_card(self) -> None:
        card = self.card
        if card is None:
            return
        self.banner.set_style(self.look["banner"])
        ui.clear(self.avatar_slot)
        self.avatar_slot.append(avatar(card.name, 76, self.look["colors"]))
        self._paint_name()
        self.title_label.set_text(self.look["title"] or ("Exile" if card.is_self else "Imported card"))
        self.level_badge.set_text(f"Level {card.level}")
        self.trust_badge.set_text(f"{card.trust_rank} · trust {card.trust}")
        if card.snapshot_at:
            self.provider_badge.set_text("Imported card")
            self.since_label.set_text(f"snapshot from {ui.format_datetime(card.snapshot_at)}")
        else:
            self.provider_badge.set_text("Local profile" if card.provider == "local" else card.provider.title())
            self.since_label.set_text(f"since {ui.format_datetime(card.created_at, '%d %b %Y')}"
                                      if card.created_at else "")
        self.xp_bar.set_fraction(xp_fraction(card))
        self.xp_bar.set_text(f"{card.xp:,} XP · {max(0, card.xp_next_level - card.xp):,} to level {card.level + 1}")
        self.tiles["coins"].update(ui.format_number(card.coins, 2 if card.coins % 1 else 0), note="MT Coins")
        self.tiles["trust"].update(str(card.trust), note=card.trust_rank)
        self.tiles["streak"].update(f"{card.streak} d", note=f"best {card.best_streak} d")
        stats = card.stats or {}
        self.tiles["services"].update(str(stats.get("listings_created", 0)) if stats else ui.DASH,
                                      note=f"{stats.get('listings_completed', 0)} completed · "
                                           f"{stats.get('listings_joined', 0)} joined" if stats else "not shared")
        viewing = self.viewing is not None
        self.viewing_badge.set_text(f"Viewing {card.name}")
        self.viewing_badge.set_visible(viewing)
        self.back_button.set_visible(viewing)
        self.block_button.set_visible(viewing and not card.is_self)
        self._render_daily()

    def _paint_name(self) -> None:
        if self.card is not None:
            self.name_label.set_markup(gradient_markup(self.card.name, self.look["colors"], self.phase))

    def _render_daily(self) -> None:
        card = self.card
        if card is None:
            return
        if not card.is_self:
            self.daily_main.set_text("Daily rewards belong to each player's own profile.")
            self.daily_note.set_text(f"Streak {card.streak} · best {card.best_streak}")
            self.claim_button.set_sensitive(False)
            return
        if card.can_claim:
            nxt = card.streak + 1
            bonus = nxt % community.STREAK_BONUS_EVERY == 0
            self.daily_main.set_text("Today's reward is ready.")
            self.daily_note.set_text(f"Claiming makes a {nxt}-day streak" + (" and pays the 7-day bonus." if bonus
                                                                            else "."))
            self.claim_button.set_sensitive(True)
            self.claim_button.set_label("Claim")
        else:
            left = (card.next_claim_at or time.time()) - time.time()
            self.daily_main.set_text(f"Claimed today · {card.streak}-day streak")
            self.daily_note.set_text(f"Next reward in {countdown_text(left)}")
            self.claim_button.set_sensitive(False)
            self.claim_button.set_label("Claimed")

    def _shop_loaded(self, items: list[ShopItem]) -> None:
        self.shop = list(items)
        self.look = cosmetic_look(self.card, self.shop) if self.card else self.look
        ui.clear(self.shop_flow)
        if not self.shop:
            self.shop_flow.append(ui.empty_view("Shop unavailable", "The backend did not return shop items."))
            return
        coins = self.card.coins if self.card and self.card.is_self else 0.0
        for item in self.shop:
            self.shop_flow.append(self._shop_tile(item, coins))
        self._render_cosmetics()

    def _shop_tile(self, item: ShopItem, coins: float) -> Gtk.Widget:
        tile = ui.Card(kind="raised")
        preview = ui.well()
        preview.set_size_request(-1, 64)
        name = self.card.name if self.card else "Exile"
        if item.slot == "gradient":
            sample = Gtk.Label(use_markup=True)
            sample.set_markup(gradient_markup(name, item.data.get("colors") or DEFAULT_GRADIENT))
            sample.add_css_class("mt-h2")
            preview.append(sample)
        elif item.slot == "banner":
            mini = CardBanner(str(item.data.get("style") or ""))
            mini.set_content_height(52)
            preview.append(mini)
        else:
            preview.append(ui.label(name, "mt-strong", xalign=0.5))
            preview.append(ui.label(str(item.data.get("text") or ""), "mt-kicker", xalign=0.5))
        tile.add(preview)
        head = ui.hbox(6)
        head.append(ui.label(item.name, "mt-strong", ellipsize=True, tooltip=item.name))
        head.append(ui.spacer())
        head.append(ui.badge(SLOT_LABELS.get(item.slot, item.slot), "plain"))
        tile.add(head)
        tile.add(ui.caption(item.description, wrap=True))
        foot = ui.hbox(8)
        price = ui.label(f"{item.price:g} MT", "mt-gold mt-numeric")
        price.set_hexpand(True)
        foot.append(price)
        is_self = bool(self.card and self.card.is_self and self.viewing is None)
        if item.equipped:
            foot.append(ui.button("Unequip", lambda i=item: self.equip(i.slot, None), small=True))
        elif item.owned:
            foot.append(ui.button("Equip", lambda i=item: self.equip(i.slot, i.id), small=True, kind="primary"))
        else:
            buy = ui.button("Buy", lambda i=item: self.buy(i), small=True, kind="primary")
            if not is_self:
                buy.set_sensitive(False)
                buy.set_tooltip_text("Sign in and open your own card to buy")
            elif coins + 1e-9 < item.price:
                buy.set_sensitive(False)
                buy.set_tooltip_text(f"Needs {item.price - coins:g} more MT Coins")
            foot.append(buy)
        tile.add(foot)
        return tile

    def load_leaderboard(self) -> None:
        kind = self.board_kind.value or "xp"
        backend = self.service.backend
        self.board_caption.set_text("Your profile plus every player card you imported."
                                    if self.service.local else "Community leaderboard.")

        self.service.call(lambda: backend.leaderboard(kind, limit=100), self.board_table.set_rows,
                          lambda exc: self.board_table.set_empty_text(error_text(exc)[1]))

    def _load_ledger(self) -> None:
        backend = self.service.backend
        if not self.service.local or self.viewing:
            self.ledger_table.set_rows([])
            self.ledger_table.set_empty_text("The reward ledger is available for your own local profile."
                                             if self.viewing or self.service.local else
                                             "The remote service does not expose a reward ledger.")
            return
        self.ledger_table.set_empty_text("No activity yet: claim the daily reward or create a service")
        self.service.call(lambda: backend.ledger(limit=200), self.ledger_table.set_rows,
                          lambda exc: self.ledger_table.set_empty_text(error_text(exc)[1]))

    def _render_cosmetics(self) -> None:
        box = self.cosmetics_box
        ui.clear(box)
        card = self.card
        if card is None or not card.is_self or self.viewing:
            box.append(ui.empty_view("Your own card only", "Cosmetics and the profile name belong to your profile.",
                                     icon_name="avatar-default-symbolic"))
            return
        group = ui.Card(title="Equipped cosmetics", subtitle="Only items you own can be equipped.", kind="raised")
        for slot in community.COSMETIC_SLOTS:
            owned = [(i.id, i.name) for i in self.shop if i.slot == slot and i.owned]
            options = [("", "None")] + owned
            current = (card.cosmetics or {}).get(slot) or ""
            drop = ui.dropdown(options, current, lambda v, s=slot: self.equip(s, v or None)
                               if v != ((self.card.cosmetics or {}).get(s) or "") else None)
            drop.set_sensitive(bool(owned))
            group.add(ui.form_row(SLOT_LABELS[slot], drop, None if owned else "Buy one in the Community Shop"))
        box.append(group)
        profile = ui.Card(title="Profile", subtitle="The name shown on your card, services and shared bundles.",
                          kind="raised")
        entry = Gtk.Entry(text=card.name, max_length=40)
        entry.set_hexpand(True)
        row = ui.hbox(8)
        row.append(entry)
        row.append(ui.button("Rename", lambda: self.rename(entry.get_text()), kind="primary"))
        profile.add(row)
        box.append(profile)

    # ---------------------------------------------------------------- actions
    def _ok(self, message: str) -> Callable[[Any], None]:
        def done(_result: Any) -> None:
            ui.toast(self, message, "success")
            self.service.changed("card")
        return done

    def _err(self, exc: BaseException) -> None:
        title, text = error_text(exc)
        ui.toast(self, f"{title}: {text}", "error", timeout=6)

    def claim(self) -> None:
        def done(reward: community.DailyReward) -> None:
            if reward.claimed:
                bonus = f" (incl. {reward.bonus_coins:g} streak bonus)" if reward.bonus_coins else ""
                ui.toast(self, f"+{reward.coins:g} MT Coins{bonus}, +{reward.xp} XP · {reward.streak}-day streak",
                         "success", timeout=5)
            else:
                ui.toast(self, "Already claimed today. Come back after midnight UTC.", "info")
            self.service.changed("card")
        self.service.call(self.service.backend.claim_daily, done, self._err)

    def buy(self, item: ShopItem) -> None:
        request_id = community.new_request_id()
        backend = self.service.backend
        ui.confirm(self, f"Buy {item.name}?", f"{item.price:g} MT Coins will be spent. You can equip it right away.",
                   lambda: self.service.call(lambda: backend.purchase(item.id, request_id=request_id),
                                             self._ok(f"Bought {item.name}"), self._err), confirm_label="Buy")

    def equip(self, slot: str, item_id: str | None) -> None:
        self.service.call(lambda: self.service.backend.update_profile(cosmetics={slot: item_id}),
                          self._ok("Cosmetics updated" if item_id else "Unequipped"), self._err)

    def rename(self, name: str) -> None:
        self.service.call(lambda: self.service.backend.update_profile(name=name),
                          lambda _c: (ui.toast(self, "Profile renamed", "success"), self.service.changed("session")),
                          self._err)

    def share(self) -> None:
        if self.card is None:
            return
        share_dialog(self, self.service, "player_card", None if self.card.is_self else self.card.profile_id,
                     f"Share {self.card.name}'s card")

    def import_card(self) -> None:
        def done(result: community.ImportResult) -> None:
            if result.kind == "player_card":
                self.view_player_id(result.id)
            else:
                self.service.changed("listings")
        import_dialog(self, self.service, done, expect="player card")

    def view_player(self, entry: community.LeaderboardEntry) -> None:
        self.view_player_id(None if entry.is_self else entry.profile_id)

    def view_player_id(self, profile_id: str | None) -> None:
        self.viewing = profile_id
        self.reload()

    def back(self) -> None:
        self.viewing = None
        self.reload()

    def block_viewed(self) -> None:
        card = self.card
        if card is None or card.is_self:
            return

        def go() -> None:
            self.service.call(lambda: self.service.backend.block(card.profile_id, name=card.name,
                                                                 reason="from Player Card"),
                              lambda _b: (ui.toast(self, f"Blocked {card.name}", "info"), self.back(),
                                          self.service.changed("listings")), self._err)
        ui.confirm(self, f"Block {card.name}?", "They disappear from leaderboards, services and catalogues.", go,
                   confirm_label="Block", destructive=True)

    # ---------------------------------------------------------------- animation + countdown
    def _start_ticks(self, *_: Any) -> None:
        if not self._tick_id:
            self._tick_id = GLib.timeout_add(140, self._tick)
            self._minute = 0

    def _stop_ticks(self, *_: Any) -> None:
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0

    def _tick(self) -> bool:
        self.phase = (self.phase + 0.012) % 1.0          # animated nickname gradient
        self._paint_name()
        self._minute += 1
        if self._minute >= 400:                          # ~ once a minute: countdown, midnight roll-over
            self._minute = 0
            if self.card and self.card.is_self and not self.card.can_claim and self.card.next_claim_at \
                    and time.time() >= self.card.next_claim_at:
                self.reload()
            else:
                self._render_daily()
        return True


# =================================================================================================
# MTX Hideouts
# =================================================================================================

class HideoutsPage(Gtk.Box):
    def __init__(self, ctx: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add_css_class("mt-page")
        self.service = service_for(ctx)
        self.templates: list[community.HideoutTemplate] = []
        self.selected: community.HideoutTemplate | None = None
        self.folder: Path | None = None
        self.folder_token = ui.Token()
        self.loaded_at: float | None = None

        self.account = AccountBar(self.service)
        self.append(self.account)

        self.search = ui.search_entry("Name, base hideout, author, tag…", lambda _t: self.reload(), width=260)
        self.tag = ui.dropdown([("", "All tags")], 0, lambda _v: self.reload())
        self.mine = Gtk.ToggleButton(label="Mine")
        self.mine.connect("toggled", lambda *_: self.reload())
        bar = ui.Toolbar(self.search, self.tag, self.mine,
                         end=[ui.button("Import bundle", self.import_bundle, kind="flat",
                                        icon_name="document-open-symbolic"),
                              ui.icon_button("view-refresh-symbolic", self.reload, "Refresh"),
                              ui.button("Publish hideout", self.publish, kind="primary", icon_name="list-add-symbolic")])
        self.append(bar)
        self.append(self._build_folder())

        self.table = ui.DataTable([
            ui.Column("name", "Template", expand=True),
            ui.Column(lambda t: t.hideout_type or ui.DASH, "Base hideout", width=150),
            ui.Column(lambda t: ", ".join(t.tags) or ui.DASH, "Tags", width=150),
            ui.Column("size", "Size", numeric=True, format=format_bytes, width=80),
            ui.Column("downloads", "Downloads", numeric=True, width=90),
            ui.Column(lambda t: "Yours" if t.is_owner else ("Imported" if t.origin == "import" else t.origin.title()),
                      "Origin", width=90),
        ], sort=("name", False), on_select=self._select, empty_text="No template matches")
        self.states = ui.StateStack(self.table)
        self.preview = ui.vbox(10)
        preview_card = ui.Card(self.preview, title="Preview", kind="raised")
        side = ui.scrolled(preview_card, hexpand=False)
        side.set_size_request(380, -1)
        columns = ui.hbox(14)
        columns.set_vexpand(True)
        self.states.set_hexpand(True)
        columns.append(self.states)
        columns.append(side)
        self.append(columns)
        self._show_preview(None)

        self._unsubscribe = self.service.subscribe(self._on_service_changed)
        self.connect("destroy", lambda *_: (self._unsubscribe(), self.folder_token.cancel()))
        self._load_folder()
        self.reload()

    # ---------------------------------------------------------------- folder
    def _build_folder(self) -> Gtk.Widget:
        card = ui.hbox(12, css="mt-card")
        card.append(ui.icon("folder-symbolic", 22, "mt-gold"))
        text = ui.vbox(2)
        text.set_hexpand(True)
        text.append(ui.kicker("Game hideout folder"))
        self.folder_label = ui.label("Looking for Path of Exile 2…", "mt-mono", ellipsize=True, selectable=True)
        self.folder_note = ui.caption("", wrap=True)
        text.append(self.folder_label)
        text.append(self.folder_note)
        card.append(text)
        card.append(ui.button("Detect", self._detect, kind="flat", small=True, icon_name="edit-find-symbolic"))
        card.append(ui.button("Choose…", self._choose_folder, small=True, icon_name="folder-open-symbolic"))
        self.open_button = ui.button("Open", lambda: self.folder and open_folder(self, self.folder), small=True,
                                     kind="flat")
        card.append(self.open_button)
        return card

    def _load_folder(self) -> None:
        saved = self.service.pref("hideout_dir")
        if saved:
            self._set_folder(Path(saved), "Chosen by you")
        else:
            self._detect()

    def _detect(self) -> None:
        self.folder_label.set_text("Looking for Path of Exile 2…")
        self.folder_note.set_text("")
        ui.run_async(detect_hideout_folder, self._detected,
                     lambda exc: self._set_folder(None, f"Detection failed: {exc}"), token=self.folder_token.renew())

    def _detected(self, result: tuple[Path | None, str]) -> None:
        folder, note = result
        if folder is not None:
            self.service.set_pref("hideout_dir", "")      # detected, not pinned
        self._set_folder(folder, note)

    def _set_folder(self, folder: Path | None, note: str) -> None:
        self.folder = folder
        if folder is None:
            self.folder_label.set_text("No folder yet")
            self.folder_note.set_text(note + " The game imports hideouts from Documents/My Games/Path of Exile 2 "
                                      "inside its Wine/Proton prefix.")
        else:
            exists = folder.is_dir()
            self.folder_label.set_text(str(folder))
            self.folder_note.set_text(note + ("" if exists else " · folder does not exist yet (it is created on "
                                                                 "download)"))
        self.open_button.set_sensitive(bool(folder and folder.is_dir()))
        self._show_preview(self.selected)

    def _choose_folder(self) -> None:
        def chosen(path: Path) -> None:
            self.folder_token.cancel()
            self.service.set_pref("hideout_dir", str(path))
            self._set_folder(path, "Chosen by you")
        choose_file(self, "Choose the game hideout folder", chosen, mode="folder")

    # ---------------------------------------------------------------- data
    def _on_service_changed(self, what: str) -> None:
        if what in ("session", "backend", "hideouts", "listings"):
            self.account.refresh()
            self.reload()

    def reload(self) -> None:
        backend = self.service.backend
        query = self.search.get_text()
        tag = self.tag.get_value() or None
        mine = self.mine.get_active()
        if not self.templates:
            self.states.show_loading("Loading hideout templates…")
        self.service.call(lambda: backend.list_hideouts(query=query, tag=tag, mine=mine, limit=500),
                          self._loaded, self._failed)

    def _loaded(self, templates: list[community.HideoutTemplate]) -> None:
        self.templates = list(templates)
        self.loaded_at = time.time()
        tags = sorted({t for item in self.templates for t in item.tags}, key=str.casefold)
        current = self.tag.get_value() or ""
        self.tag.set_options([("", "All tags")] + [(t, t) for t in tags] +
                             ([(current, current)] if current and current not in tags else []), current)
        self.table.set_rows(self.templates)
        if self.templates:
            self.states.show_content()
            keep = next((t for t in self.templates if self.selected and t.id == self.selected.id), None)
            if keep:
                self.table.select(keep)
            self._show_preview(keep)
        elif self.search.get_text() or self.tag.get_value() or self.mine.get_active():
            self.states.show_empty("No template matches", "Change the search or tag filter.")
            self._show_preview(None)
        else:
            self.states.show_empty(
                "No hideout templates yet",
                "Publish a .hideout file you exported in game, or import a template someone shared with you. "
                + ("" if self.service.remote else "The catalogue lives on this computer; a community service can "
                   "be connected through the remote backend."),
                icon_name="go-home-symbolic", action=ui.button("Publish hideout", self.publish, kind="primary"))
            self._show_preview(None)

    def _failed(self, exc: BaseException) -> None:
        title, text = error_text(exc)
        if self.templates:
            ui.toast(self, f"Refresh failed ({text}); showing the list from {ui.format_since(self.loaded_at)}",
                     "warning", timeout=6)
        else:
            self.states.show_error(title, text, on_retry=self.reload)

    def _select(self, template: community.HideoutTemplate | None) -> None:
        self._show_preview(template)

    # ---------------------------------------------------------------- preview
    def _show_preview(self, template: community.HideoutTemplate | None) -> None:
        self.selected = template
        box = self.preview
        ui.clear(box)
        if template is None:
            box.append(ui.empty_view("Select a template", "Details, decorations and the download appear here.",
                                     icon_name="go-home-symbolic"))
            return
        box.append(ui.label(template.name, "mt-h2", wrap=True))
        by = "Yours" if template.is_owner else f"Shared by {template.owner_name or 'unknown'}"
        if template.origin == "import":
            by += " · imported bundle (not verified)"
        box.append(ui.caption(by, wrap=True))
        badges = ui.hbox(6)
        for tag in template.tags[:6]:
            badges.append(ui.badge(tag, "plain"))
        if badges.get_first_child() is not None:
            box.append(badges)
        grid = ui.KeyValueGrid([("Base hideout", template.hideout_type or "Not stated"),
                                ("Size", format_bytes(template.size)),
                                ("Downloads", str(template.downloads)),
                                ("Updated", ui.format_since(template.updated_at))])
        sha = ui.label(short_hash(template.sha256), "mt-mono", selectable=True, tooltip=template.sha256)
        grid.add("SHA-256", sha)
        box.append(grid)
        if template.requires_mtx:
            box.append(ui.kicker("Requires MTX"))
            flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=3, column_spacing=6,
                               row_spacing=6)
            for item in template.requires_mtx:
                flow.append(ui.badge(item, "warning", tooltip="Decoration packs the author says are needed; "
                                                              "missing ones are skipped by the game"))
            box.append(flow)
        if template.description:
            box.append(ui.well(ui.label(template.description, wrap=True, selectable=True)))

        decor = ui.vbox(6)
        box.append(ui.kicker("Decorations"))
        box.append(decor)
        self.service.call(lambda: self.service.backend.hideout_content(template.id),
                          lambda content: self._fill_decor(decor, template, content),
                          lambda exc: self._decor_failed(decor, exc))

        actions = ui.vbox(6)
        primary = ui.button("Download to game folder", lambda: self.download(template, self.folder), kind="primary",
                            icon_name="folder-download-symbolic")
        primary.set_sensitive(self.folder is not None)
        if self.folder is None:
            primary.set_tooltip_text("Choose the game hideout folder first")
        actions.append(primary)
        row = ui.hbox(6)
        save = ui.button("Save to…", lambda: choose_file(self, "Save hideout into folder",
                                                         lambda p: self.download(template, p), mode="folder"))
        row.append(save)
        row.append(ui.button("Share", lambda: share_dialog(self, self.service, "hideout", template.id,
                                                            f"Share “{template.name}”"), icon_name="send-to-symbolic"))
        if template.is_owner:
            row.append(ui.button("Delete", lambda: self.delete(template), kind="danger"))
        actions.append(row)
        actions.append(ui.caption("In game: open the hideout menu → Import, then pick the downloaded file. "
                                  "Decorations you do not own are skipped.", wrap=True))
        box.append(actions)
        self.result_slot = ui.vbox(6)
        box.append(self.result_slot)
        last = getattr(self, "last_download", None)
        if last and last[0] == template.id:
            result = last[1]
            banner = ui.Banner(f"Saved {Path(result.path).name}", "success",
                               detail=f"{result.path} · {format_bytes(result.size)} · SHA-256 verified. "
                                      "Import it from the hideout menu in game.")
            banner.set_action(ui.button("Open folder", lambda: open_folder(self, Path(result.path).parent),
                                        small=True))
            self.result_slot.append(banner)

    def _fill_decor(self, decor: Gtk.Box, template: community.HideoutTemplate, content: bytes) -> None:
        if self.selected is None or self.selected.id != template.id:
            return
        ui.clear(decor)
        sniff = community.sniff_hideout(content)
        line = ui.hbox(6)
        line.append(ui.badge("Integrity verified", "success", tooltip=f"SHA-256 {template.sha256}"))
        count = sniff.get("doodads")
        line.append(ui.caption(f"{sniff['format'].upper()} export · "
                               + (f"{count} placed decorations" if count is not None else "decoration count unknown")))
        decor.append(line)
        breakdown = doodad_breakdown(content)
        if breakdown:
            chart = ui.BarChart(breakdown, horizontal=True, height=max(90, 24 * len(breakdown) + 20),
                                value_format=lambda v: f"{v:g}")
            decor.append(chart)
        else:
            decor.append(ui.caption("This export's layout is not one this build can list; the file is still "
                                    "imported unchanged.", wrap=True))

    def _decor_failed(self, decor: Gtk.Box, exc: BaseException) -> None:
        ui.clear(decor)
        title, text = error_text(exc)
        decor.append(ui.Banner(title, "error", detail=text))

    # ---------------------------------------------------------------- actions
    def download(self, template: community.HideoutTemplate, folder: Path | None) -> None:
        if folder is None:
            ui.toast(self, "Choose the game hideout folder first.", "warning")
            return
        backend = self.service.backend

        def work() -> community.HideoutDownload:
            Path(folder).mkdir(parents=True, exist_ok=True)
            return backend.download_hideout(template.id, folder)

        def done(result: community.HideoutDownload) -> None:
            self.last_download = (template.id, result)
            ui.toast(self, "Hideout saved and verified", "success")
            self.reload()                                   # download counter; the preview re-shows the result

        def failed(exc: BaseException) -> None:
            ui.clear(self.result_slot)
            title, text = error_text(exc)
            if isinstance(exc, community.IntegrityError):
                text += " Nothing was written. Download or import it again."
            banner = ui.Banner(title, "error", detail=text)
            banner.set_action(ui.button("Retry", lambda: self.download(template, folder), small=True))
            self.result_slot.append(banner)
        self.service.call(work, done, failed)

    def delete(self, template: community.HideoutTemplate) -> None:
        ui.confirm(self, "Delete this template?", f"“{template.name}” is removed from the catalogue. Files you "
                   "already downloaded stay.",
                   lambda: self.service.call(lambda: self.service.backend.delete_hideout(template.id),
                                             lambda _r: (ui.toast(self, "Template deleted", "info"),
                                                         self.service.changed("hideouts")),
                                             lambda exc: ui.toast(self, " - ".join(error_text(exc)), "error")),
                   confirm_label="Delete", destructive=True)

    def import_bundle(self) -> None:
        import_dialog(self, self.service, lambda _r: self.service.changed("hideouts"), expect="hideout")

    def publish(self) -> None:
        if not (self.account.status and self.account.status.signed_in):
            ui.toast(self, "Sign in first (bar at the top).", "warning")
            return
        PublishHideoutDialog(self, self.service, lambda _t: (ui.toast(self, "Template published", "success"),
                                                             self.service.changed("hideouts"))).present()


class PublishHideoutDialog(Dialog):
    def __init__(self, parent: Gtk.Widget, service: Service, on_done: Callable[[Any], None]) -> None:
        super().__init__(parent, "Publish hideout template", "Export your hideout in game (hideout menu → Export), "
                         "then pick the .hideout file here.", width=560)
        self.service, self.on_done = service, on_done
        self.content: bytes | None = None
        self.draft_id: str | None = None
        pick = ui.hbox(8)
        self.file_label = ui.label("No file chosen", "mt-muted", ellipsize=True)
        self.file_label.set_hexpand(True)
        pick.append(self.file_label)
        pick.append(ui.button("Choose .hideout…", self.pick, icon_name="document-open-symbolic"))
        self.body.append(ui.well(pick))
        self.sniff_label = ui.caption("", wrap=True)
        self.body.append(self.sniff_label)
        self.name = Gtk.Entry(placeholder_text="Template name")
        self.base = Gtk.Entry(placeholder_text="e.g. Kingsmarch Hideout")
        self.tags = Gtk.Entry(placeholder_text="cozy, crafting, compact")
        self.mtx = Gtk.Entry(placeholder_text="Decoration packs needed, comma separated")
        self.description, frame = text_view("", height=80)
        grid = Gtk.Grid(column_spacing=14, row_spacing=10, column_homogeneous=True)
        grid.attach(field("Name *", self.name), 0, 0, 1, 1)
        grid.attach(field("Base hideout", self.base, "Tag the base so others know what fits."), 1, 0, 1, 1)
        grid.attach(field("Tags", self.tags), 0, 1, 1, 1)
        grid.attach(field("Requires MTX", self.mtx), 1, 1, 1, 1)
        grid.attach(field("Description", frame), 0, 2, 2, 1)
        self.body.append(grid)
        self.buttons.append(ui.button("Cancel", self.close))
        self.buttons.append(ui.button("Publish", self.save, kind="primary"))

    def pick(self) -> None:
        def chosen(path: Path) -> None:
            try:
                data = path.read_bytes()
            except OSError as exc:
                self.show_error(exc)
                return
            if len(data) > community.MAX_HIDEOUT_BYTES:
                self.show_error(f"{path.name} is larger than {community.MAX_HIDEOUT_BYTES // 1024} KiB.")
                return
            self.load_content(path.name, data)
        choose_file(self, "Choose hideout export", chosen, patterns=(("Hideout exports", "*.hideout"),
                                                                     ("All files", "*")))

    def load_content(self, filename: str, data: bytes) -> None:
        self.content = data
        self.clear_error()
        sniff = community.sniff_hideout(data)
        self.file_label.set_text(f"{filename} · {format_bytes(len(data))}")
        self.file_label.remove_css_class("mt-muted")
        count = sniff.get("doodads")
        self.sniff_label.set_text(f"{sniff['format'].upper()} export"
                                  + (f" · {count} decorations" if count is not None else "")
                                  + f" · SHA-256 {short_hash(hashlib.sha256(data).hexdigest())}")
        if sniff.get("name") and not self.name.get_text().strip():
            self.name.set_text(sniff["name"])

    def save(self) -> None:
        if not self.content:
            self.show_error("Choose the exported .hideout file first.", "warning")
            return
        payload = {"name": self.name.get_text().strip(), "hideout_type": self.base.get_text().strip(),
                   "description": view_text(self.description).strip(), "tags": split_list(self.tags.get_text()),
                   "requires_mtx": split_list(self.mtx.get_text()),
                   "content_base64": base64.b64encode(self.content).decode("ascii"),
                   "sha256": hashlib.sha256(self.content).hexdigest()}
        backend, drafts = self.service.backend, self.service.drafts

        def failed(exc: BaseException) -> None:
            self.draft_id = getattr(exc, "draft_id", None) or self.draft_id
            self.show_error(exc)
            if "name" in (getattr(exc, "fields", None) or {}):
                self.name.add_css_class("error")

        def done(template: Any) -> None:
            self.close()
            self.on_done(template)
        self.service.call(lambda: community.publish(backend, drafts, "hideout", payload, draft_id=self.draft_id),
                          done, failed)


# =================================================================================================
# entry point
# =================================================================================================

def build(ctx: Any, key: str) -> Gtk.Widget:
    if key == "Service Board":
        return ServiceBoard(ctx)
    if key == "Player Card":
        return PlayerCardPage(ctx)
    if key == "MTX Hideouts":
        return HideoutsPage(ctx)
    raise KeyError(key)
