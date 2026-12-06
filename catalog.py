"""Destination catalog and the editable selection-wheel layout. GTK-free.

The dashboard, the in-app wheel (multitool.py) and the Wayland layer-shell helper (wheel_overlay.py, a
GTK 3 process) all read destination keys and the wheel layout from here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

import tools

APP_ID = "local.poe2.Multitool"      # Gtk.Application id; must match packaging/local.poe2.Multitool.desktop
VERSION = "0.9.0-linux"             # parity target: Windows PoE2 MultiTool 1.2.0.7


@dataclass(frozen=True)
class Destination:
    title: str
    group: str
    icon: str
    detail: str = ""
    available: bool = False


BUILDERS = ["Campaign", "Vendor", "Waystone", "Tablet", "Relic"]
GROUPS = ("Regex", "Workspace", "Economy", "Crafting", "Progression", "Community")
GROUP_DETAILS = {
    "Regex": "Search-string builders and the preset library for every in-game search field.",
    "Workspace": "Notes, timers, boards, keyboard maps and how OpenExile behaves.",
    "Economy": "Prices, market overviews, stash and inventory value, trade links.",
    "Crafting": "Crafting simulator, scans of reward screens, item details and loot filters.",
    "Progression": "Builds, passive and atlas trees, campaign route and guides.",
    "Community": "Player cards, the service board, hideouts and community indexes.",
}

DESTINATIONS: dict[str, Destination] = {
    "Regex": Destination("Regex presets", "Regex", "book", "Saved search strings, profiles and slots"),
    "Notes": Destination("Field notes", "Workspace", "quill", "Notes and checklists you can pin over the game"),
    "Speedrun": Destination("Speedrun timer", "Workspace", "clock", "Act/area splits, PB and auto-splits from the game log"),
    "Favourites": Destination("Favourites", "Workspace", "star", "Your saved tool shortcuts", True),
    "Whiteboard": Destination("Whiteboard", "Workspace", "slate", "Saved boards and a transparent annotation overlay"),
    "Assistant": Destination("AI Assistant", "Workspace", "lens", "Ask an OpenRouter model about builds and crafting"),
}
for key, icon, detail in [
    ("Campaign", "map", "Act and levelling presets"), ("Vendor", "balance", "Equipment and modifier searches"),
    ("Tablet", "tablet", "Tablet modifier searches"), ("Relic", "gem", "Trial relic properties"),
    ("Waystone", "crystal", "Waystone modifier searches"),
]:
    DESTINATIONS[key] = Destination(key + " builder", "Regex", icon, detail)

_GROUP_ENTRIES = {
    "Economy": [
        ("Price Checker", "balance", "Price a copied item against the trade site"),
        ("Economy Overlay", "chart", "Currency and item prices by league"),
        ("PoE2MT.com Economy", "globe", "Market overview, rankings and history"),
        ("Inventory Value", "chest", "Value of your inventory and tracked stashes"),
        ("Stash Overlay", "chest", "Tracked items and prices over your stash"),
        ("Investment", "coins", "Currency flipping and early-league investments"),
        ("Heatmap", "grid", "Market movers as a treemap"),
        ("Item Trade Links", "chain", "Saved trade searches for items"),
        ("Custom Trade Links", "chain", "Your own trade search links"),
    ],
    "Crafting": [
        ("Crafting", "hammer", "Crafting simulator with real mod pools"),
        ("Community Crafts", "hammer", "Browse, rate and replay shared crafts"),
        ("Instilling", "flask", "Instilling and anointment calculator"),
        ("Well of Souls", "flask", "Desecration options for the hovered item"),
        ("Item Info", "lens", "Mod tiers and details of a copied item"),
        ("Rune Rewards", "rune", "Rune reward values from a scan"),
        ("Ritual Loot", "gem", "Ritual tribute rewards priced from a scan"),
        ("Loot Filter", "filter", "Edit and install loot filters"),
        ("Revealed Mods", "lens", "Rank the three revealed modifiers"),
    ],
    "Progression": [
        ("Build / Character", "shield", "Import and keep PoB builds and characters"),
        ("Quick Upgrade", "arrow", "Trade searches for upgrades to your build"),
        ("Compare Item", "balance", "Compare a copied item with your gear"),
        ("Build Planner", "tree", "Passive tree planner and imports"),
        ("Ascendancy", "crown", "Class and ascendancy picker"),
        ("Campaign Overlay", "map", "Auto overlay / route steps"),
        ("Alt Leveling", "map", "Fast route for alternate characters"),
        ("Atlas", "globe", "Atlas passive tree"),
        ("Farming", "tree", "Farming strategies and atlas setups"),
        ("Gamble", "coins", "Gambling odds and vendors"),
        ("Gear", "shield", "Gear progression guide"),
        ("Stronghold", "tower", "Stronghold and hideout guide"),
        ("Guide Library", "book", "Beginners, Atlas, mechanics"),
    ],
    "Workspace": [
        ("Keyboard", "grid", "Keyboard and mouse map of every shortcut"),
        ("Scroll Click", "arrow", "Copy a base name from pasted item text"),
        ("Customize UI", "slate", "Themes, frames, wallpapers and tile layout"),
        ("MultiTool Tips", "book", "Tips and tutorials for every tool"),
    ],
    "Community": [
        ("Player Card", "shield", "Your card, trust and leaderboards"),
        ("Service Board", "slate", "Carries, services and guild listings"),
        ("MTX Hideouts", "tower", "Shared hideout designs"),
        ("1.0 Copium", "book", "1.0 reveal index and timestamps"),
    ],
}
for group, entries in _GROUP_ENTRIES.items():
    for title, icon, detail in entries:
        label = {"MultiTool Tips": "OpenExile Tips", "Scroll Click": "Stash base-name search"}.get(title, title)
        DESTINATIONS[title] = Destination(label, group, icon, detail)

for key, spec in tools.EXTRA_DESTINATIONS.items():
    DESTINATIONS.setdefault(key, Destination(*spec[:4]))

# Beginner exposes everyday shopping, campaign guidance, valuation and filter editing.
BEGINNER_TOOLS = frozenset({
    "Home", "Favourites", "Regex", "Regex Overlay", *BUILDERS, "Campaign Overlay", "Gear", "Guide Library",
    "Loot Filter", "Item Trade Links", "Price Checker", "Inventory Value", "Economy Overlay", "Rune Rewards",
    "Item Info", "Settings", "Onboarding", "Hotkeys", "Backup",
})
BEGINNER_WHEEL_LABELS = {
    "Loot Filter": "Edit loot filter", "Campaign Overlay": "Follow campaign", "Price Checker": "Price an item",
    "Item Trade Links": "Find trade listings", "Inventory Value": "Value inventory", "Economy Overlay": "Browse prices",
    "Rune Rewards": "Price rune rewards", "Guide Library": "Read guides", "Regex": "Copy a search",
    "Campaign": "Build act searches", "Vendor": "Shop a vendor", "Tablet": "Find tablets",
    "Waystone": "Find waystones", "Relic": "Find relics", "Home": "Open dashboard",
    "Gear": "Plan gear", "Item Info": "Inspect an item", "Favourites": "Open favourites",
    "Regex Overlay": "Switch searches", "Settings": "Change settings", "Onboarding": "Take the tour",
    "Hotkeys": "Edit shortcuts", "Backup": "Back up or restore",
}
BEGINNER_OUTER = ("Loot Filter", "Campaign Overlay", "Price Checker", "Item Trade Links", "Inventory Value",
                  "Economy Overlay", "Rune Rewards", "Guide Library")
BEGINNER_INNER = ("Regex", "Campaign", "Vendor", "Tablet")


def interface_mode(settings=None):
    if settings is None:
        from core import storage
        settings = storage.get_settings()
    return "beginner" if settings.namespace("shell").get_str("interface_mode") == "beginner" else "advanced"


def command_in_mode(command, mode):
    destination = command.destination
    if not destination and command.id.startswith(("notes.", "whiteboard.")):
        destination = "Notes" if command.id.startswith("notes.") else "Whiteboard"
    return not destination or visible_in_mode(destination, mode)


def visible_in_mode(key, mode):
    return mode != "beginner" or key in BEGINNER_TOOLS


# Default clockwise order of the Windows capture. The inner ring holds direct builder shortcuts.
OUTER = ("Speedrun", "Notes", "Whiteboard", "Loot Filter", "Keyboard", "PoE2MT.com Economy",
         "Campaign Overlay", "Rune Rewards", "Ascendancy", "Revealed Mods", "Inventory Value", "Investment",
         "Player Card", "Service Board", "Ritual Loot", "Regex", "Economy Overlay", "Quick Upgrade",
         "Build / Character", "Favourites", "Instilling", "Crafting", "Community Crafts", "Heatmap")
SECTORS = OUTER + tuple(BUILDERS) + ("Home",)          # the default layout's sector list
ART_KEYS = ("Regex", "Campaign", "Vendor", "Tablet", "Relic", "Waystone", "Speedrun", "Notes", "Whiteboard")


def slug(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")


def art_path(key: str) -> Optional[Path]:
    """Illustrated emblem for a destination, or None (falls back to the line icon)."""
    path = Path(__file__).resolve().parent / "artwork" / (slug(key) + "-emblem.png")
    return path if path.exists() else None


def banner_path(group: str) -> Optional[Path]:
    """Group banner for a library page (artwork/banners/<group>.jpg), or None."""
    path = Path(__file__).resolve().parent / "artwork" / "banners" / (slug(group) + ".jpg")
    return path if path.exists() else None


def available(key: str) -> bool:
    return key == "Home" or (key in DESTINATIONS and (DESTINATIONS[key].available or key in tools.MODULES))


def title(key: str) -> str:
    return "Dashboard" if key == "Home" else DESTINATIONS[key].title


# ============================================================================== selection wheel layout

WHEEL_NAMESPACE = "wheel"
DEFAULT_SHORTCUTS = {"Regex": "r", "Campaign": "1", "Vendor": "2", "Waystone": "3", "Tablet": "4", "Relic": "5"}
WHEEL_DEFAULTS = {"outer": list(OUTER), "inner": list(BUILDERS), "shortcuts": dict(DEFAULT_SHORTCUTS)}
#: Keys the wheel itself uses; never allowed as sector shortcuts.
RESERVED_SHORTCUT_KEYS = frozenset({"`", "~", " "})


@dataclass(frozen=True)
class WheelLayout:
    """Outer ring, inner ring and one-key shortcuts. Sector indices: outer, then inner, then Home."""
    outer: tuple = OUTER
    inner: tuple = tuple(BUILDERS)
    shortcuts: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_SHORTCUTS))

    mode: str = "advanced"

    def label(self, key):
        if self.mode == "beginner" and key in BEGINNER_WHEEL_LABELS:
            return BEGINNER_WHEEL_LABELS[key]
        return title(key)

    @property
    def sectors(self) -> tuple:
        return tuple(self.outer) + tuple(self.inner) + ("Home",)

    @property
    def home_index(self) -> int:
        return len(self.outer) + len(self.inner)

    def index(self, key: str) -> Optional[int]:
        try:
            return self.sectors.index(key)
        except ValueError:
            return None

    def shortcut_for(self, key: str) -> str:
        return self.shortcuts.get(key, "")

    def target_for_shortcut(self, char: str) -> Optional[str]:
        char = (char or "").lower()
        for key, value in self.shortcuts.items():
            if value == char:
                return key
        return None

    def to_settings(self) -> dict:
        return {"outer": list(self.outer), "inner": list(self.inner), "shortcuts": dict(self.shortcuts)}

    def is_default(self) -> bool:
        return self == default_wheel_layout(self.mode)


def default_wheel_layout(mode="advanced") -> WheelLayout:
    if mode == "beginner":
        return sanitize_wheel_layout(BEGINNER_OUTER, BEGINNER_INNER, DEFAULT_SHORTCUTS, mode=mode)
    return WheelLayout(tuple(OUTER), tuple(BUILDERS), dict(DEFAULT_SHORTCUTS))


def normalise_shortcut(value: Any) -> str:
    """One printable key, lower-cased; "" when unusable."""
    if not isinstance(value, str):
        return ""
    value = value.strip().lower()
    if len(value) != 1 or not value.isprintable() or value in RESERVED_SHORTCUT_KEYS:
        return ""
    return value


def sanitize_wheel_layout(outer: Iterable[Any] = (), inner: Iterable[Any] = (),
                          shortcuts: Optional[Mapping[Any, Any]] = None,
                          known: Optional[Iterable[str]] = None, *, mode="advanced") -> WheelLayout:
    """Drop unknown keys, "Home" (always the centre) and duplicates (a key lives in one ring only, outer
    wins); keep shortcuts that are single printable keys, unique, and point at a placed sector."""
    valid = set(DESTINATIONS if known is None else known)
    seen: set = set()

    def ring(keys: Iterable[Any]) -> tuple:
        result = []
        for key in keys or ():
            if isinstance(key, str) and key in valid and key != "Home" and key not in seen:
                seen.add(key)
                result.append(key)
        return tuple(result)

    outer_t, inner_t = ring(outer), ring(inner)
    placed = set(outer_t) | set(inner_t) | {"Home"}
    keys_used: set = set()
    clean: dict = {}
    for key, value in (shortcuts or {}).items():
        char = normalise_shortcut(value)
        if key in placed and char and char not in keys_used:
            keys_used.add(char)
            clean[key] = char
    return WheelLayout(outer_t, inner_t, clean, mode)


def _wheel_namespace(settings: Any = None) -> Any:
    if settings is None:
        from core import storage
        settings = storage.get_settings()
    mode = interface_mode(settings)
    prefix = "beginner_wheel" if mode == "beginner" else WHEEL_NAMESPACE
    return settings.namespace(prefix, default_wheel_layout(mode).to_settings())


def load_wheel_layout(settings: Any = None) -> WheelLayout:
    """Saved layout (settings namespace "wheel", included in settings backups); default when unreadable."""
    try:
        ns = _wheel_namespace(settings)
        mode = interface_mode(settings)
        return sanitize_wheel_layout(ns.get_list("outer"), ns.get_list("inner"), ns.get_dict("shortcuts"),
                                     BEGINNER_TOOLS if mode == "beginner" else None, mode=mode)
    except Exception:
        return default_wheel_layout()


def save_wheel_layout(layout: WheelLayout, settings: Any = None) -> bool:
    clean = sanitize_wheel_layout(layout.outer, layout.inner, layout.shortcuts,
                                  BEGINNER_TOOLS if interface_mode(settings) == "beginner" else None)
    return bool(_wheel_namespace(settings).set_many(clean.to_settings()))


def reset_wheel_layout(settings: Any = None) -> bool:
    return bool(_wheel_namespace(settings).reset())


def step_available(current: Optional[int], delta: int, layout: Optional[WheelLayout] = None) -> Optional[int]:
    sectors = (layout or default_wheel_layout()).sectors
    start = current if current is not None else (-1 if delta > 0 else 0)
    for offset in range(1, len(sectors) + 1):
        index = (start + delta * offset) % len(sectors)
        if available(sectors[index]):
            return index
    return None
