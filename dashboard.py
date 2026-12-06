"""Native GTK dashboard: destination library, persistent workspace tabs with per-tab history (AUX-11),
group banners and the header status strip.

``TabSession`` at the top is GTK-free (tested in tests/test_shell.py). Everything below builds widgets.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import cairo
from gi.repository import GLib, Gtk

from catalog import DESTINATIONS, GROUP_DETAILS, GROUPS, available, banner_path, title, visible_in_mode
from radial import emblem, ring

STYLE = b"""
window {background:#0e0f11;color:#f3eee4;}
headerbar {background:#101113;color:#ebe5d8;border-bottom:1px solid #383734;}
.sidebar {background:#111214;border-right:1px solid #373634;padding:17px 12px;}
.brand {font-family:serif;font-size:24px;font-weight:700;color:#edcc91;}
.railhead,.kicker {font-size:11px;font-weight:700;letter-spacing:1.3px;color:#b8a588;}
.nav {background:transparent;border:1px solid transparent;box-shadow:none;padding:6px 9px;color:#d4cfc4;}
.nav:hover {background:#242322;}
.nav.current {background:#272624;border-color:#4c473f;color:#f6d79d;}
.banner {border:1px solid #4f4a45;border-radius:5px;}
.hero-title {font-family:serif;font-size:40px;color:#fff2d5;font-weight:700;text-shadow:0 2px 5px #0a0d10;}
.hero-sub {font-size:14px;color:#e4ded1;text-shadow:0 1px 3px black;}
.hero-shade {background:linear-gradient(90deg, rgba(10,9,8,0.82) 0%, rgba(10,9,8,0.35) 55%, rgba(10,9,8,0) 100%);}
.library-title {font-family:serif;font-size:26px;font-weight:700;color:#f4e5c9;}
.module-card {background:#191818;color:#f1dfbf;border:1px solid #49453f;padding:0;box-shadow:none;border-radius:4px;}
.module-card:hover {border-color:#d0a96d;background:#232120;}
.module-name {font-family:serif;font-size:16px;font-weight:700;}
.caption {font-size:11px;color:#c6baa8;}
.crumb {color:#c4ae8e;}
.tabbar {background:#0f0f0e;border-bottom:1px solid #37332f;padding:5px 8px 0 8px;}
.ws-tab {background:#141413;border:1px solid #2b2926;border-bottom:none;border-radius:5px 5px 0 0;
         padding:0;margin-right:3px;}
.ws-tab button.ws-tab-main {background:transparent;border:none;box-shadow:none;padding:5px 4px 5px 11px;
         color:#cfc3ad;min-height:0;}
.ws-tab button.ws-tab-close {background:transparent;border:none;box-shadow:none;padding:2px 6px;min-height:0;
         min-width:0;color:#9c8f79;}
.ws-tab button.ws-tab-close:hover {color:#f6d79d;background:#272523;}
.ws-tab.current {background:#1c1b19;border-color:#8a6d3f;}
.ws-tab.current button.ws-tab-main {color:#f6d79d;}
.tabnav {background:transparent;border:1px solid transparent;box-shadow:none;padding:3px 7px;min-height:0;}
.tabnav:hover {background:#1e1d1b;border-color:#3f3a34;}
.status-strip {margin-right:6px;}
.status-chip {background:transparent;border:1px solid #2f2d2a;border-radius:12px;padding:2px 9px;min-height:0;
         box-shadow:none;font-size:12px;color:#d9ccb3;}
.status-chip:hover {border-color:#ae8852;background:#1c1b19;}
.status-chip.ok {color:#a9dcb6;border-color:#3d5b44;}
.status-chip.warn {color:#ecc77d;border-color:#484236;}
.status-chip.off {color:#9e978a;}
"""

HOME_ENTRY = "library:All tools"
MAX_HISTORY = 50
MAX_CLOSED = 10


# ===================================================================================== GTK-free model

def entry_for(key: str) -> str:
    """History entry for a destination key ("Home" and "Favourites" are library views)."""
    if key == "Home":
        return HOME_ENTRY
    if key == "Favourites":
        return "library:Favourites"
    return "tool:" + key


def parse_entry(entry: str) -> tuple[str, str]:
    kind, _, value = (entry or "").partition(":")
    if kind in ("library", "tool") and value:
        return kind, value
    return "library", "All tools"


def entry_label(entry: str) -> str:
    kind, value = parse_entry(entry)
    if kind == "library":
        return "Tool library" if value == "All tools" else value
    return DESTINATIONS[value].title if value in DESTINATIONS else value


def entry_valid(entry: str) -> bool:
    kind, value = parse_entry(entry)
    if kind == "library":
        return value in ("All tools", "Favourites", *GROUPS)
    return value in DESTINATIONS and available(value)


@dataclass
class Tab:
    history: list = field(default_factory=lambda: [HOME_ENTRY])
    index: int = 0

    @property
    def current(self) -> str:
        return self.history[self.index]

    def to_dict(self) -> dict:
        return {"history": list(self.history), "index": self.index}

    @classmethod
    def from_dict(cls, data: Any, valid: Callable[[str], bool] = entry_valid) -> Optional["Tab"]:
        if not isinstance(data, dict):
            return None
        raw = data.get("history")
        index = data.get("index", 0)
        if not isinstance(raw, list):
            return None
        if not isinstance(index, int):
            index = len(raw) - 1
        history, new_index = [], 0
        for i, entry in enumerate(raw):
            if isinstance(entry, str) and valid(entry) and not (history and history[-1] == entry):
                history.append(entry)
            if i <= index and history:
                new_index = len(history) - 1      # last surviving entry at or before the saved position
        if not history:
            return None
        drop = max(0, len(history) - MAX_HISTORY)
        return cls(history[drop:], max(0, new_index - drop))


class TabSession:
    """Workspace tabs, each with its own back/forward history, and a stack of closed tabs to reopen."""

    def __init__(self, tabs: Optional[Iterable[Tab]] = None, active: int = 0, closed: Iterable[Tab] = ()):
        self.tabs: list[Tab] = list(tabs or []) or [Tab()]
        self.active = max(0, min(active, len(self.tabs) - 1))
        self.closed: list[Tab] = list(closed)[-MAX_CLOSED:]

    @property
    def tab(self) -> Tab:
        return self.tabs[self.active]

    @property
    def current(self) -> str:
        return self.tab.current

    def navigate(self, entry: str) -> bool:
        """Open ``entry`` in the active tab; forward history is dropped. False when already there."""
        tab = self.tab
        if tab.current == entry:
            return False
        del tab.history[tab.index + 1:]
        tab.history.append(entry)
        if len(tab.history) > MAX_HISTORY:
            del tab.history[:len(tab.history) - MAX_HISTORY]
        tab.index = len(tab.history) - 1
        return True

    def can_back(self) -> bool:
        return self.tab.index > 0

    def can_forward(self) -> bool:
        return self.tab.index < len(self.tab.history) - 1

    def back(self) -> Optional[str]:
        if not self.can_back():
            return None
        self.tab.index -= 1
        return self.tab.current

    def forward(self) -> Optional[str]:
        if not self.can_forward():
            return None
        self.tab.index += 1
        return self.tab.current

    def new_tab(self, entry: str = HOME_ENTRY) -> int:
        self.tabs.insert(self.active + 1, Tab([entry], 0))
        self.active += 1
        return self.active

    def select(self, index: int) -> bool:
        if 0 <= index < len(self.tabs) and index != self.active:
            self.active = index
            return True
        return False

    def close_tab(self, index: Optional[int] = None) -> bool:
        """Close a tab (default: the active one). The last tab is replaced by a fresh library tab."""
        index = self.active if index is None else index
        if not 0 <= index < len(self.tabs):
            return False
        tab = self.tabs.pop(index)
        self.closed.append(tab)
        del self.closed[:-MAX_CLOSED]
        if not self.tabs:
            self.tabs.append(Tab())
            self.active = 0
        elif index < self.active or self.active >= len(self.tabs):
            self.active = max(0, self.active - 1)
        return True

    def restore_tab(self) -> bool:
        if not self.closed:
            return False
        tab = self.closed.pop()
        self.tabs.insert(self.active + 1, tab)
        self.active += 1
        return True

    def to_dict(self) -> dict:
        return {"tabs": [t.to_dict() for t in self.tabs], "active": self.active,
                "closed": [t.to_dict() for t in self.closed]}

    @classmethod
    def from_dict(cls, data: Any, valid: Callable[[str], bool] = entry_valid) -> "TabSession":
        if not isinstance(data, dict):
            return cls()
        tabs = [t for t in (Tab.from_dict(x, valid) for x in data.get("tabs") or []) if t]
        closed = [t for t in (Tab.from_dict(x, valid) for x in data.get("closed") or []) if t]
        active = data.get("active", 0)
        return cls(tabs, active if isinstance(active, int) else 0, closed)


# ====================================================================================== GTK widgets

def column(gap=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=gap)


def margins(widget, amount):
    for edge in ("top", "bottom", "start", "end"):
        getattr(widget, "set_margin_" + edge)(amount)


def label(value, style):
    child = Gtk.Label(label=value, xalign=0)
    child.add_css_class(style)
    return child


PLATE_TINTS = {"Regex": (.32, .19, .39), "Vendor": (.38, .28, .12), "Campaign": (.32, .22, .13),
               "Relic": (.4, .13, .12), "Tablet": (.11, .32, .31), "Waystone": (.12, .22, .37),
               "Speedrun": (.38, .26, .12), "Notes": (.30, .16, .12), "Whiteboard": (.13, .27, .22)}
GROUP_TINTS = {"Economy": (.36, .29, .11), "Crafting": (.33, .17, .12), "Progression": (.15, .23, .33),
               "Workspace": (.24, .22, .17), "Community": (.17, .27, .2), "Regex": (.27, .17, .33)}


def plate(cr, w, h, key):
    """Engraved circular setting and corner cuts behind each individual emblem."""
    ready = available(key)
    cr.set_source_rgb(*((.115, .102, .083) if ready else (.115, .12, .12)))
    cr.paint()
    cx, cy = w / 2, h * .52
    group = DESTINATIONS[key].group if key in DESTINATIONS else ""
    tint = PLATE_TINTS.get(key) or GROUP_TINTS.get(group, (.3, .24, .13))
    glow = cairo.RadialGradient(cx, cy, 0, cx, cy, max(w * .6, h * .75))
    glow.add_color_stop_rgba(0, *tint, .9 if ready else .35)
    glow.add_color_stop_rgba(1, .065, .067, .07, 1)
    cr.set_source(glow)
    cr.paint()
    shade = (.68, .52, .31, .32) if ready else (.5, .5, .48, .22)
    for fraction in (.4, .44):
        ring(cr, cx, cy, h * fraction, shade, .8)
    cr.set_source_rgba(*shade)
    for i in range(24):
        angle = i * math.tau / 24
        dx, dy = math.cos(angle), math.sin(angle)
        cr.move_to(cx + dx * h * .44, cy + dy * h * .44)
        cr.line_to(cx + dx * h * (.48 if i % 3 == 0 else .46), cy + dy * h * (.48 if i % 3 == 0 else .46))
    for x, dx in ((5, 1), (w - 5, -1)):
        for y, dy in ((5, 1), (h - 5, -1)):
            cr.move_to(x + 14 * dx, y)
            cr.line_to(x, y)
            cr.line_to(x, y + 9 * dy)
    cr.stroke()
    emblem(cr, key, cx, cy, h * (.91 if ready else .46))


def _theme():
    try:
        from core import theme
        return theme
    except Exception:          # pragma: no cover - theme module missing in a stripped install
        return None


class Dashboard:
    """Library + tool pages in one stack, navigated through workspace tabs.

    Public attributes kept for core.theme.DashboardAdapter: ``flow``, ``cards``, ``library_scroll``.
    The app supplies ``app.build_tool_page(key) -> Gtk.Widget`` and ``app.db``.
    """

    def __init__(self, app, root):
        self.app = app
        self.root = Path(root)
        self.group = "All tools"
        self.cards: dict[str, Gtk.Button] = {}
        self.app.db.execute("CREATE TABLE IF NOT EXISTS favourite_tools(destination TEXT PRIMARY KEY)")
        self.app.db.commit()
        self.favourites = {row[0] for row in self.app.db.execute("SELECT destination FROM favourite_tools")}
        self.pin_buttons: dict[str, Gtk.ToggleButton] = {}
        self.navigation: dict[str, Gtk.Button] = {}
        self.views: dict[str, Gtk.Widget] = {}
        self.view_errors: dict[str, str] = {}
        self._workspace = self._workspace_prefs()
        self.session = self._load_session()

        shell = Gtk.Box()
        app.home.set_child(shell)
        self.sidebar = self._build_sidebar()
        shell.append(self.sidebar)
        self.chrome = True

        main = column()
        main.set_hexpand(True)
        shell.append(main)
        self.tabbar = self._build_tabbar()
        main.append(self.tabbar)
        self.stack = Gtk.Stack(hexpand=True, vexpand=True)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(90)
        main.append(self.stack)
        self._build_library()
        theme = _theme()
        if theme is not None:
            try:
                self._unlisten_theme = theme.add_listener(lambda _prefs: GLib.idle_add(self._refresh_banner))
            except Exception:
                pass
        self.refresh_mode_navigation()
        self.show(self.session.current)
        self._refresh_tabbar()

    # ------------------------------------------------------------------------------------- building
    def _build_sidebar(self) -> Gtk.Widget:
        rail = column(5)
        rail.add_css_class("sidebar")
        side = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_width=184)
        side.set_child(rail)
        rail.append(label("OpenExile", "brand"))
        rail.append(Gtk.Separator(margin_top=10, margin_bottom=10))

        def add_nav(key, text, icon, fn):
            control = Gtk.Button()
            control.add_css_class("nav")
            row = Gtk.Box(spacing=9)
            row.append(Gtk.Image.new_from_icon_name(icon))
            row.append(Gtk.Label(label=text, xalign=0))
            control.set_child(row)
            control.connect("clicked", lambda *_: fn())
            rail.append(control)
            self.navigation[key] = control

        rail.append(label("LIBRARY", "railhead"))
        icons = ("view-grid-symbolic", "edit-find-symbolic", "document-edit-symbolic", "view-statistics-symbolic",
                 "applications-engineering-symbolic", "mark-location-symbolic", "system-users-symbolic")
        for group, icon in zip(("All tools", *GROUPS), icons):
            add_nav("library:" + group, group, icon, lambda g=group: self.library(g))
        add_nav("library:Favourites", "Favourites", "starred-symbolic", lambda: self.library("Favourites"))
        rail.append(Gtk.Separator(margin_top=8, margin_bottom=8))
        rail.append(label("QUICK ACCESS", "railhead"))
        for key, icon in (("Regex", "edit-find-symbolic"), ("Notes", "document-edit-symbolic"),
                          ("Speedrun", "preferences-system-time-symbolic"), ("Whiteboard", "draw-freehand-symbolic"),
                          ("Assistant", "dialog-question-symbolic"), ("Loot Filter", "view-filter-symbolic"),
                          ("Campaign Overlay", "mark-location-symbolic"), ("Price Checker", "edit-find-symbolic")):
            if key in DESTINATIONS:
                add_nav("tool:" + key, DESTINATIONS[key].title, icon, lambda k=key: self.app.select_tool(k))
        rail.append(Gtk.Box(vexpand=True))
        for key, icon in (("Onboarding", "help-about-symbolic"), ("Settings", "emblem-system-symbolic")):
            if key in DESTINATIONS and available(key):
                add_nav("tool:" + key, DESTINATIONS[key].title, icon, lambda k=key: self.app.select_tool(k))
        return side

    def refresh_mode_navigation(self):
        for entry, button in self.navigation.items():
            kind, value = parse_entry(entry)
            if kind == "tool":
                visible = visible_in_mode(value, self.app.interface_mode)
            else:
                visible = self.group_visible(value)
            button.set_visible(visible)

    def group_visible(self, group):
        return group in ("All tools", "Favourites") or any(
            dest.group == group and visible_in_mode(key, self.app.interface_mode) for key, dest in DESTINATIONS.items())

    def switch_workspace(self):
        # Remap even a page open in both workspaces so its mode-specific controls refresh.
        self.stack.set_visible(False)
        self.session = self._load_session()
        self.refresh_mode_navigation()
        self.search.set_text("")
        self.show(self.session.current)
        self.stack.set_visible(True)
        self._refresh_tabbar()

    def _build_tabbar(self) -> Gtk.Widget:
        bar = Gtk.Box(spacing=4)
        bar.add_css_class("tabbar")
        self.back_button = self._tabnav("go-previous-symbolic", "Back (Alt+Left)", self.go_back)
        self.forward_button = self._tabnav("go-next-symbolic", "Forward (Alt+Right)", self.go_forward)
        bar.append(self.back_button)
        bar.append(self.forward_button)
        self.tab_box = Gtk.Box(spacing=0)
        self.tab_box.set_valign(Gtk.Align.END)
        scroller = Gtk.ScrolledWindow(hexpand=True, vscrollbar_policy=Gtk.PolicyType.NEVER,
                                      hscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        scroller.set_child(self.tab_box)
        bar.append(scroller)
        bar.append(self._tabnav("tab-new-symbolic", "New tab (Ctrl+T)", self.new_tab))
        self.restore_button = self._tabnav("edit-undo-symbolic", "Reopen closed tab (Ctrl+Shift+T)", self.restore_tab)
        bar.append(self.restore_button)
        return bar

    @staticmethod
    def _tabnav(icon, tooltip, fn):
        button = Gtk.Button.new_from_icon_name(icon)
        button.add_css_class("tabnav")
        button.set_tooltip_text(tooltip)
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: fn())
        return button

    def _build_library(self) -> None:
        self.library_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.stack.add_named(self.library_scroll, "library")
        page = column(16)
        margins(page, 18)
        self.library_scroll.set_child(page)
        hero = Gtk.Overlay()
        hero.set_overflow(Gtk.Overflow.HIDDEN)
        hero.add_css_class("banner")
        hero.set_child(Gtk.DrawingArea(content_height=158))
        theme = _theme()
        hero_file = theme.hero_banner() if theme else self.root / "artwork/citadel.jpg"
        self.hero_picture = Gtk.Picture.new_for_filename(str(hero_file))
        self.hero_picture.set_content_fit(Gtk.ContentFit.COVER)
        hero.add_overlay(self.hero_picture)
        shade = Gtk.Box()
        shade.add_css_class("hero-shade")
        hero.add_overlay(shade)
        hero_copy = column(4)
        hero_copy.set_valign(Gtk.Align.CENTER)
        margins(hero_copy, 22)
        self.hero_kicker = label("PATH OF EXILE II", "kicker")
        self.hero_title = label("OpenExile", "hero-title")
        self.hero_sub = label("Linux companion", "hero-sub")
        self.hero_sub.set_wrap(True)
        self.hero_sub.set_max_width_chars(70)
        for child in (self.hero_kicker, self.hero_title, self.hero_sub):
            hero_copy.append(child)
        hero.add_overlay(hero_copy)
        page.append(hero)

        bar = Gtk.Box(spacing=10)
        self.heading = label("Tool library", "library-title")
        self.heading.set_hexpand(True)
        bar.append(self.heading)
        self.count_label = label("", "caption")
        self.count_label.set_valign(Gtk.Align.CENTER)
        bar.append(self.count_label)
        self.search = Gtk.SearchEntry(placeholder_text="Search tools")
        self.search.set_size_request(180, -1)
        self.search.connect("search-changed", lambda *_: self.filter())
        bar.append(self.search)
        page.append(bar)

        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=1,
                                max_children_per_line=6, column_spacing=9, row_spacing=9)
        page.append(self.flow)
        keys = list(DESTINATIONS)
        if theme is not None:
            try:
                keys = theme.ordered_keys(keys, theme.load().tile_order)
            except Exception:
                pass
        for key in keys:
            self._add_card(key)
        self.empty = label("No matching tools", "caption")
        page.append(self.empty)

    def _add_card(self, key: str) -> None:
        dest = DESTINATIONS[key]
        card = Gtk.Button()
        card.add_css_class("module-card")
        card.set_tooltip_text(dest.detail or dest.title)
        body = column()
        graphic = Gtk.DrawingArea(content_width=142, content_height=105)
        graphic.set_draw_func(lambda _a, cr, w, h, k=key: plate(cr, w, h, k))
        body.append(graphic)
        footer = column(2)
        margins(footer, 8)
        name = label(dest.title, "module-name")
        name.set_wrap(True)
        footer.append(name)
        meta = Gtk.Box(spacing=6)
        caption = label(dest.group, "caption")
        caption.set_hexpand(True)
        meta.append(caption)
        footer.append(meta)
        body.append(footer)
        card.set_child(body)
        card.connect("clicked", lambda _b, k=key: self.app.select_tool(k))
        self.flow.append(card)
        self.cards[key] = card

    # ------------------------------------------------------------------------------- library views
    def _hidden_tiles(self) -> set:
        theme = _theme()
        try:
            return set(theme.active().hidden_tiles) if theme else set()
        except Exception:
            return set()

    def filter(self):
        query = self.search.get_text().strip().casefold()
        hidden = self._hidden_tiles() if not query else set()
        shown = 0
        for key, card in self.cards.items():
            dest = DESTINATIONS[key]
            in_group = (self.group == "All tools" or self.group == dest.group
                        or (self.group == "Favourites" and key in self.favourites))
            text = (key + " " + dest.title + " " + dest.group + " " + dest.detail).casefold()
            visible = in_group and visible_in_mode(key, self.app.interface_mode) and query in text and key not in hidden
            card.get_parent().set_visible(visible)
            shown += visible
        if self.group == "Favourites" and not self.favourites:
            self.empty.set_text("No favourites yet. Open a tool and choose Add to favourites.")
        else:
            self.empty.set_text("No matching tools")
        self.empty.set_visible(shown == 0)
        self.count_label.set_text(f"{shown} tool{'s' if shown != 1 else ''}")

    def _refresh_banner(self) -> bool:
        group = self.group
        theme = _theme()
        if group == "All tools":
            path = theme.hero_banner() if theme else self.root / "artwork/citadel.jpg"
            kicker, heading, sub = "PATH OF EXILE II", "OpenExile", "Linux companion"
        elif group == "Favourites":
            path = banner_path("Workspace") or self.root / "artwork/citadel.jpg"
            kicker, heading, sub = "YOUR LIBRARY", "Favourites", "Tools you pinned with Add to favourites."
        else:
            path = banner_path(group) or (theme.hero_banner() if theme else self.root / "artwork/citadel.jpg")
            kicker, heading, sub = "LIBRARY", group, GROUP_DETAILS.get(group, "")
        try:
            self.hero_picture.set_filename(str(path))
        except Exception:
            pass
        self.hero_kicker.set_text(kicker)
        self.hero_title.set_text(heading)
        self.hero_sub.set_text(sub)
        return False

    def _show_library(self, group: str) -> None:
        if not self.group_visible(group):
            group = "All tools"
        changed = group != self.group
        self.group = group
        if changed:
            self.search.set_text("")
        self.heading.set_text("Tool library" if group == "All tools" else group)
        self._refresh_banner()
        self.filter()
        self.mark("library:" + group)
        self.stack.set_visible_child_name("library")
        if changed:
            self.library_scroll.get_vadjustment().set_value(0)

    def mark(self, entry):
        for dest, button in self.navigation.items():
            if dest == entry:
                button.add_css_class("current")
            else:
                button.remove_css_class("current")

    # ---------------------------------------------------------------------------------- tool pages
    def section(self, key, build):
        if key not in self.views:
            self._add_view(key, build)
        self.stack.set_visible_child_name(key)
        self.mark("tool:" + key)

    def prebuild(self, key, build) -> bool:
        """Build a tool page without showing it (background services such as pinned notes)."""
        if key in self.views:
            return False
        self._add_view(key, build)
        return True

    def _add_view(self, key, build) -> None:
        page = column(6)
        margins(page, 12)
        header = self._section_header(key)
        page.append(header)
        content = build()
        content.set_vexpand(True)
        page.append(content)
        page.chrome_widgets = [header]
        title_label = content.get_first_child() if hasattr(content, "get_first_child") else None
        if title_label is not None and title_label.has_css_class("title"):
            page.chrome_widgets.append(title_label)        # the big page title: the overlay bar carries it
        for widget in page.chrome_widgets:
            widget.set_visible(self.chrome)
        self.stack.add_named(page, key)
        self.views[key] = page

    def set_chrome(self, visible: bool) -> None:
        """Show or hide everything that is dashboard, not tool: sidebar, tab bar, breadcrumb rows and
        page titles. Overlay view turns it off."""
        self.chrome = bool(visible)
        self.sidebar.set_visible(self.chrome)
        self.tabbar.set_visible(self.chrome)
        for page in self.views.values():
            for widget in getattr(page, "chrome_widgets", ()):
                widget.set_visible(self.chrome)

    def _section_header(self, key) -> Gtk.Widget:
        actions = Gtk.Box(spacing=6)
        dest = DESTINATIONS.get(key)
        library = Gtk.Button(label="Tool library")
        library.add_css_class("nav")
        library.connect("clicked", lambda *_: self.library("All tools"))
        actions.append(library)
        if dest is not None and dest.group:
            actions.append(label("›", "crumb"))
            group = Gtk.Button(label=dest.group)
            group.add_css_class("nav")
            group.connect("clicked", lambda *_: self.library(dest.group))
            actions.append(group)
        actions.append(Gtk.Box(hexpand=True))
        pin = Gtk.ToggleButton(label="Add to favourites", active=key in self.favourites)
        pin.set_label("In favourites" if pin.get_active() else "Add to favourites")
        pin.destination = key
        self.pin_buttons[key] = pin

        def toggle_favourite(widget):
            target = widget.destination
            selected = widget.get_active()
            with self.app.db:
                if selected:
                    self.app.db.execute("INSERT OR IGNORE INTO favourite_tools VALUES (?)", (target,))
                else:
                    self.app.db.execute("DELETE FROM favourite_tools WHERE destination=?", (target,))
            if selected:
                self.favourites.add(target)
            else:
                self.favourites.discard(target)
            widget.set_label("In favourites" if selected else "Add to favourites")
            self.filter()

        pin.toggle_handler = pin.connect("toggled", toggle_favourite)
        actions.append(pin)
        return actions

    def pin_target(self, view_key, destination):
        pin = self.pin_buttons[view_key]
        pin.destination = destination
        pin.handler_block(pin.toggle_handler)
        pin.set_active(destination in self.favourites)
        pin.handler_unblock(pin.toggle_handler)
        pin.set_label("In favourites" if pin.get_active() else "Add to favourites")

    # --------------------------------------------------------------------------------- navigation
    def show(self, entry: str) -> None:
        kind, value = parse_entry(entry)
        if kind == "library":
            self._show_library(value)
        else:
            self.section(value, lambda: self.app.build_tool_page(value))
        self.current_entry = entry

    def go(self, entry: str) -> None:
        """Navigate the active tab to ``entry`` (recorded in its history)."""
        self.session.navigate(entry)
        self.show(entry)
        self._changed()

    def library(self, group: str) -> None:
        self.go("library:" + group)

    def go_back(self) -> bool:
        entry = self.session.back()
        if entry is None:
            return False
        self.show(entry)
        self._changed()
        return True

    def go_forward(self) -> bool:
        entry = self.session.forward()
        if entry is None:
            return False
        self.show(entry)
        self._changed()
        return True

    def new_tab(self, entry: str = HOME_ENTRY) -> None:
        self.session.new_tab(entry)
        self.show(entry)
        self._changed()

    def close_tab(self, index: Optional[int] = None) -> None:
        if self.session.close_tab(index):
            self.show(self.session.current)
            self._changed()

    def restore_tab(self) -> bool:
        if not self.session.restore_tab():
            return False
        self.show(self.session.current)
        self._changed()
        return True

    def select_tab(self, index: int) -> None:
        if self.session.select(index):
            self.show(self.session.current)
            self._changed()

    def _changed(self) -> None:
        self._refresh_tabbar()
        self._save_session()

    def _refresh_tabbar(self) -> None:
        child = self.tab_box.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            self.tab_box.remove(child)
            child = following
        for index, tab in enumerate(self.session.tabs):
            holder = Gtk.Box(spacing=0)
            holder.add_css_class("ws-tab")
            if index == self.session.active:
                holder.add_css_class("current")
            main = Gtk.Button(label=entry_label(tab.current))
            main.add_css_class("ws-tab-main")
            main.set_tooltip_text(f"{entry_label(tab.current)} · {len(tab.history)} in history")
            main.connect("clicked", lambda _b, i=index: self.select_tab(i))
            middle = Gtk.GestureClick(button=2)
            middle.connect("released", lambda *_a, i=index: self.close_tab(i))
            main.add_controller(middle)
            holder.append(main)
            close = Gtk.Button.new_from_icon_name("window-close-symbolic")
            close.add_css_class("ws-tab-close")
            close.set_tooltip_text("Close tab (Ctrl+W)")
            close.connect("clicked", lambda _b, i=index: self.close_tab(i))
            holder.append(close)
            self.tab_box.append(holder)
        self.back_button.set_sensitive(self.session.can_back())
        self.forward_button.set_sensitive(self.session.can_forward())
        self.restore_button.set_sensitive(bool(self.session.closed))

    # -------------------------------------------------------------------------------- persistence
    @staticmethod
    def _workspace_prefs():
        try:
            from core import storage
            return storage.get_settings().namespace("workspace", {"session": {}, "restore_tabs": True})
        except Exception:
            return None

    def _load_session(self) -> TabSession:
        prefs = self._workspace
        if prefs is None:
            return TabSession()
        try:
            if not prefs.get_bool("restore_tabs"):
                return TabSession()
            def valid(entry):
                kind, key = parse_entry(entry)
                return entry_valid(entry) and (self.group_visible(key) if kind == "library"
                                               else visible_in_mode(key, self.app.interface_mode))
            return TabSession.from_dict(prefs.get_dict(self._session_key()), valid)
        except Exception:
            return TabSession()

    def _session_key(self):
        return "beginner_session" if self.app.interface_mode == "beginner" else "session"

    def _save_session(self) -> None:
        if self._workspace is not None:
            try:
                self._workspace.set(self._session_key(), self.session.to_dict())
            except Exception:
                pass


class StatusStrip(Gtk.Box):
    """Header indicators: hotkeys, Scroll Click, league, Divine:Exalted ratio and economy data age.

    Reads services through ``app`` (``hotkeys``, ``ctx.economy``); each chip opens the page that fixes or
    explains it. Refreshes every 60 s, on hotkey status changes and when economy/scroll settings change.
    """

    def __init__(self, app):
        super().__init__(spacing=6)
        self.add_css_class("status-strip")
        self.app = app
        self.chips = {}
        for key, target, tip in (("hotkeys", "Settings", "Global shortcut status - open Settings → Hotkeys"),
                                 ("league", "Settings", "League used for prices - change in Settings"),
                                 ("ratio", "Economy Overlay", "Divine Orb in Exalted Orbs (selected league)"),
                                 ("age", "Economy Overlay", "Age of the price data")):
            chip = Gtk.Button(label="…")
            chip.add_css_class("status-chip")
            chip.set_tooltip_text(tip)
            chip.connect("clicked", lambda _b, k=key, t=target: self._open(k, t))
            self.append(chip)
            self.chips[key] = chip
        self._unsubs = []
        GLib.timeout_add_seconds(60, self._tick)
        GLib.idle_add(self.refresh)

    def watch(self) -> None:
        hotkeys = getattr(self.app, "hotkeys", None)
        if hotkeys is not None:
            try:
                self._unsubs.append(hotkeys.subscribe_status(lambda *_: GLib.idle_add(self.refresh)))
            except Exception:
                pass
        try:
            from core import storage
            settings = storage.get_settings()
            self._unsubs.append(settings.subscribe("economy", lambda *_: GLib.idle_add(self.refresh)))
        except Exception:
            pass

    def _open(self, key, target):
        if key in ("hotkeys", "league"):
            page = "hotkeys" if key == "hotkeys" else "economy"
            try:
                import tools.settings as settings_tool
                settings_tool.request_section(page)
            except Exception:
                pass
        self.app.select_tool(target)

    def _tick(self):
        self.refresh()
        return True

    @staticmethod
    def _set(chip, text, state):
        chip.set_label(text)
        for css in ("ok", "warn", "off"):
            chip.remove_css_class(css)
        if state:
            chip.add_css_class(state)

    def refresh(self) -> bool:
        hotkeys = getattr(self.app, "hotkeys", None)
        if hotkeys is None:
            self._set(self.chips["hotkeys"], "Hotkeys off", "off")
        else:
            try:
                cap = hotkeys.capability()
                state = getattr(cap.state, "value", str(cap.state))
                text = {"available": "Hotkeys on", "user-action-required": "Hotkeys: action needed",
                        "denied": "Hotkeys denied", "temporarily-unavailable": "Hotkeys paused",
                        "unsupported": "Hotkeys unsupported"}.get(state, "Hotkeys")
                self._set(self.chips["hotkeys"], text, "ok" if state == "available" else "warn")
                self.chips["hotkeys"].set_tooltip_text(f"{cap.detail}\nOpen Settings → Hotkeys")
            except Exception as exc:
                self._set(self.chips["hotkeys"], "Hotkeys ?", "warn")
                self.chips["hotkeys"].set_tooltip_text(repr(exc))
        engine = None
        ctx = getattr(self.app, "ctx", None)
        if ctx is not None:
            engine = ctx.economy
        if engine is None:
            for key in ("league", "ratio", "age"):
                self._set(self.chips[key], "—", "off")
            return False
        try:
            self._set(self.chips["league"], engine.league, None)
        except Exception:
            self._set(self.chips["league"], "League ?", "warn")
        try:
            ratio = engine.convert(1, "divine", "exalted")
            text = f"1 div = {float(ratio):,.0f} ex" if ratio is not None else "div:ex —"
            self._set(self.chips["ratio"], text, None if ratio is not None else "off")
        except Exception:
            self._set(self.chips["ratio"], "div:ex —", "off")
        try:
            status = engine.status()
            state = getattr(status, "state", "")
            short = {"live": "Prices live", "stale": "Prices stale", "bundled": "Bundled prices",
                     "empty": "No prices"}.get(state, "Prices")
            self._set(self.chips["age"], short, {"live": "ok", "stale": "warn", "bundled": "warn"}.get(state, "off"))
            self.chips["age"].set_tooltip_text(getattr(status, "label", ""))
        except Exception as exc:
            self._set(self.chips["age"], "Prices ?", "warn")
            self.chips["age"].set_tooltip_text(repr(exc))
        return False
