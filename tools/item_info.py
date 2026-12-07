"""Item Info (CFT-05): the copied item as an in-game style tooltip, with derived numbers and modifier tiers.

Input comes from the "Read clipboard"
button / ``item.info`` command, or the paste box. Everything shown is computed locally:

* ``core.item`` parses the text (never loses a line, unknown lines are shown dimmed);
* ``core.gamedata`` (bundled RePoE/PoB data, labelled with its patch and date) supplies modifier tiers,
  tier ladders, roll ranges and affix types when the copy itself does not carry them (plain Ctrl+C);
* derived numbers (DPS, defences, quality projection to 20 %, resistances, free affix slots) come from
  the GTK-free functions at the top of this module, which ``tools.price_checker`` reuses.

Links: official trade search for the item (``core.trade``; bundled stat data when offline), poe2db and
the community wiki, and a hand-over to the Price Checker.
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

KEYS = ("Item Info",)

MAX_QUALITY = 20
EXPLICIT_KINDS = ("explicit", "fractured", "desecrated", "crafted")
QUALITY_CATEGORIES = ("weapon", "armour", "offhand")

# ---------------------------------------------------------------------------------------------------
# GTK-free analysis
# ---------------------------------------------------------------------------------------------------

_RANGE_TEXT_RE = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")


def _num_text(value: float) -> str:
    if value is None:
        return "—"
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def range_text(ranges: Iterable[Optional[tuple[float, float]]]) -> Optional[str]:
    """``[(135, 154)]`` -> ``"135–154"``; ``[(16, 24), (28, 42)]`` -> ``"16–24 / 28–42"``."""
    parts = [f"{_num_text(lo)}–{_num_text(hi)}" for lo, hi in (r for r in ranges if r)]
    return " / ".join(parts) or None


def ranges_from_mod_text(text: str) -> list[tuple[float, float]]:
    """Display ranges written in a gamedata modifier text: ``"Leeches (9-9.9)% of ..."`` -> ``[(9, 9.9)]``."""
    out = []
    for lo, hi in _RANGE_TEXT_RE.findall(text or ""):
        a, b = float(lo), float(hi)
        out.append((min(a, b), max(a, b)))
    return out


def roll_percent(values: Iterable[Any], ranges: Iterable[Optional[tuple[float, float]]]) -> Optional[float]:
    """How good a roll is inside its range, 0-100, averaged over the values of the line.

    Ranges are read in printed order, so a "reduced" stat printed ``48(50-46)`` scores 50 %. Values
    without a range, or a degenerate range, are skipped; None when nothing can be scored."""
    scores = []
    for value, rng in zip(values or (), ranges or ()):
        if rng is None or value is None or not isinstance(value, (int, float)):
            continue
        a, b = float(rng[0]), float(rng[1])
        if a == b:
            continue
        scores.append(max(0.0, min(1.0, (float(value) - a) / (b - a))) * 100)
    return sum(scores) / len(scores) if scores else None


@dataclass
class ModInfo:
    """One modifier line of the item, enriched with game data."""
    text: str
    kind: str
    values: list = field(default_factory=list)
    tier: Optional[int] = None
    tier_source: Optional[str] = None        #: "item" (advanced copy) | "gamedata" | None
    affix: Optional[str] = None              #: "prefix" | "suffix" | None
    name: Optional[str] = None               #: modifier name ("Cruel")
    ranges: list = field(default_factory=list)   #: per value (lo, hi) in display units, or None
    range_source: Optional[str] = None       #: "item" | "gamedata"
    roll: Optional[float] = None             #: 0-100 position inside the range
    tier_count: Optional[int] = None         #: tiers that exist for this modifier on this base
    min_ilvl: Optional[int] = None           #: item level the matched tier needs
    gd_mod: Any = None                       #: core.gamedata Mod of the matched tier
    in_range: Optional[bool] = None          #: the roll fits the matched tier's range
    source: Any = None                       #: the core.item Modifier
    label: Optional[str] = None              #: "Base" for waystone/map base modifiers

    @property
    def tier_label(self) -> Optional[str]:
        return f"T{self.tier}" if self.tier else None

    @property
    def range_label(self) -> Optional[str]:
        return range_text(self.ranges)

    @property
    def is_explicit(self) -> bool:
        return self.kind in EXPLICIT_KINDS


def _gamedata():
    from core import gamedata
    return gamedata


def resolve_base(item: Any) -> Any:
    """``core.gamedata.Base`` of the item, or None (unknown base, gamedata unavailable)."""
    try:
        gd = _gamedata()
        base = item.base_type or ""
        return gd.find_base(base) or (gd.resolve_base(base) if base else None) or \
            (gd.resolve_base(item.name) if getattr(item, "name", None) else None)
    except Exception:          # GameDataError, LookupError: Item Info still works without tiers
        return None


def analyse_mods(item: Any, base: Any = "auto") -> list[ModInfo]:
    """Every modifier of a ``core.item.ParsedItem`` as :class:`ModInfo`, in tooltip order.

    Tier, name and roll ranges from an advanced copy (Ctrl+Alt+C) win; otherwise explicit-type lines
    of non-unique items are matched against the bundled modifier pool of the item's base."""
    if base == "auto":
        base = resolve_base(item)
    unique = getattr(item, "rarity", "") == "Unique"
    waystone = getattr(item, "category", None) == "waystone"
    gd = None
    out: list[ModInfo] = []
    for mod in getattr(item, "modifiers", None) or []:
        info = ModInfo(text=mod.text, kind=mod.kind, values=list(mod.values or []), source=mod,
                       tier=mod.tier, name=mod.name, affix=mod.generation if mod.generation in ("prefix", "suffix") else None)
        if mod.tier:
            info.tier_source = "item"
        item_ranges = list(mod.ranges or [])
        if any(item_ranges):
            info.ranges, info.range_source = item_ranges, "item"
        if waystone and mod.kind == "implicit":
            info.label = "Base"
        if mod.kind in EXPLICIT_KINDS and not unique and base is not None:
            try:
                gd = gd or _gamedata()
                matches = ()
                if mod.kind == "desecrated":
                    matches = gd.find_mods(mod.text, base, domain="desecrated")
                matches = matches or gd.find_mods(mod.text, base)
                matches = [m for m in matches if m.mod.affix in ("prefix", "suffix")]
            except Exception:
                matches = []
            if matches:
                match = matches[0]
                info.gd_mod, info.in_range = match.mod, match.in_range
                info.affix = info.affix or match.mod.affix
                info.name = info.name or match.mod.name or None
                info.min_ilvl = match.mod.level
                try:
                    info.tier_count = len(gd.mod_tiers(match.mod, base)) or None
                    if not info.tier:
                        info.tier, info.tier_source = gd.tier_of(match.mod, base), "gamedata"
                except Exception:
                    pass
                if not info.ranges:
                    gd_ranges = ranges_from_mod_text(match.mod.text if isinstance(match.mod.text, str)
                                                     else " ".join(match.mod.text or ()))
                    if gd_ranges and len(gd_ranges) == len(info.values):
                        info.ranges, info.range_source = gd_ranges, "gamedata"
        info.roll = roll_percent(info.values, info.ranges)
        out.append(info)
    return out


def tier_ladder(info: ModInfo, item: Any) -> list[dict]:
    """All tiers of the modifier on this base, best first: ``{tier, name, level, text, current}``."""
    if info.gd_mod is None:
        return []
    try:
        gd = _gamedata()
        base = resolve_base(item)
        rows = []
        for entry in gd.mod_tiers(info.gd_mod, base):
            text = entry.mod.text if isinstance(entry.mod.text, str) else " / ".join(entry.mod.text or ())
            rows.append({"tier": entry.tier, "name": entry.mod.name, "level": entry.mod.level, "text": text,
                         "current": entry.mod.id == info.gd_mod.id})
        return rows
    except Exception:
        return []


@dataclass
class AffixSlots:
    prefixes: int = 0
    suffixes: int = 0
    max_prefixes: int = 0
    max_suffixes: int = 0
    unknown: int = 0                  #: explicit lines whose side is not known
    crafted: int = 0
    desecrated: int = 0
    fractured: int = 0

    @property
    def free_prefixes(self) -> int:
        return max(0, self.max_prefixes - self.prefixes)

    @property
    def free_suffixes(self) -> int:
        return max(0, self.max_suffixes - self.suffixes)

    @property
    def free(self) -> int:
        return max(0, self.max_prefixes + self.max_suffixes - self.prefixes - self.suffixes - self.unknown)

    @property
    def applicable(self) -> bool:
        return bool(self.max_prefixes or self.max_suffixes)

    def summary(self) -> str:
        if not self.applicable:
            return "No affix slots"
        text = f"{self.prefixes}/{self.max_prefixes} prefixes · {self.suffixes}/{self.max_suffixes} suffixes"
        if self.unknown:
            text += f" · {self.unknown} unknown"
        return text + f" · {self.free} free"


def affix_limits(item: Any) -> tuple[int, int]:
    rarity = getattr(item, "rarity", "")
    category = getattr(item, "category", None)
    if rarity == "Magic":
        return 1, 1
    if rarity == "Rare":
        return (2, 2) if category == "jewel" else (3, 3)
    return 0, 0


def affix_slots(item: Any, infos: Iterable[ModInfo]) -> AffixSlots:
    """Used and free prefix/suffix slots. Crafted, desecrated and fractured modifiers occupy slots too;
    lines of one hybrid modifier (same advanced-header group) count once."""
    max_p, max_s = affix_limits(item)
    slots = AffixSlots(max_prefixes=max_p, max_suffixes=max_s)
    seen_groups: set = set()
    for info in infos:
        if not info.is_explicit:
            continue
        group = getattr(info.source, "group", None)
        if group is not None:
            if group in seen_groups:
                continue
            seen_groups.add(group)
        if info.affix == "prefix":
            slots.prefixes += 1
        elif info.affix == "suffix":
            slots.suffixes += 1
        else:
            slots.unknown += 1
        if info.kind == "crafted":
            slots.crafted += 1
        elif info.kind == "desecrated":
            slots.desecrated += 1
        elif info.kind == "fractured":
            slots.fractured += 1
    return slots


_INCREASED_RE = re.compile(r"^(-?\d+(?:\.\d+)?)% (increased|reduced) (.+)$", re.I)
_NOT_LOCAL_WORDS = ("maximum", "recharge", "rate", " from ", " per ", " with ", " while ", "recovery")
_DEFENCE_NAMES = {"armour": "Armour", "evasion": "Evasion", "energy_shield": "Energy Shield"}


def local_increase(item: Any, target: str) -> float:
    """Sum of local "% increased <target>" modifiers (explicit kinds and runes) of the item.

    ``target``: ``armour`` | ``evasion`` | ``energy_shield`` | ``physical``. Hybrid lines such as
    "increased Armour, Evasion and Energy Shield" count for every defence they name."""
    needle = "Physical Damage" if target == "physical" else _DEFENCE_NAMES[target]
    total = 0.0
    for mod in getattr(item, "modifiers", None) or []:
        if mod.kind not in EXPLICIT_KINDS + ("rune",):
            continue
        match = _INCREASED_RE.match(mod.text or "")
        if not match:
            continue
        rest = " " + match.group(3).lower() + " "
        if any(word in rest for word in _NOT_LOCAL_WORDS):
            continue
        if needle.lower() not in rest:
            continue
        if target == "physical" and rest.strip() != "physical damage":
            continue
        value = float(match.group(1)) * (-1 if match.group(2).lower() == "reduced" else 1)
        total += value
    return total


def can_take_quality(item: Any) -> bool:
    """Quality can still be raised: weapon/armour/shield, not corrupted/mirrored, below 20 %."""
    if getattr(item, "category", None) not in QUALITY_CATEGORIES:
        return False
    flags = getattr(item, "flags", None)
    if getattr(flags, "corrupted", False) or getattr(flags, "mirrored", False) or \
            getattr(flags, "unmodifiable", False):
        return False
    quality = getattr(item, "quality", None) or 0
    return quality < MAX_QUALITY


def project_to_quality(value: float | None, quality: float | None, increased: float = 0.0,
                       target: float = MAX_QUALITY) -> float | None:
    """Value of a local property at ``target`` quality. Quality adds to local "% increased" modifiers:
    ``value = flat × (1 + (inc + q) / 100)`` so the projection is ``value × (100+inc+target)/(100+inc+q)``."""
    if value is None:
        return None
    q = quality or 0
    denominator = 100.0 + increased + q
    if denominator <= 0:
        return None
    return value * (100.0 + increased + target) / denominator


@dataclass
class Projection:
    name: str          #: "Armour" | "Evasion" | "Energy Shield" | "Physical DPS"
    key: str           #: trade filter id: ar ev es pdps
    current: float
    projected: float


def quality_projection(item: Any) -> list[Projection]:
    """Armour / Evasion / Energy Shield / physical DPS projected to 20 % quality.
    Empty when the item cannot take more quality (corrupted, already 20 %, not equipment)."""
    if not can_take_quality(item):
        return []
    quality = getattr(item, "quality", None) or 0
    out = []
    for attr, key in (("armour", "ar"), ("evasion", "ev"), ("energy_shield", "es")):
        value = getattr(item, attr, None)
        if value:
            projected = project_to_quality(value, quality, local_increase(item, attr))
            if projected is not None:
                out.append(Projection(_DEFENCE_NAMES[attr], key, float(value), projected))
    pdps = getattr(item, "pdps", None)
    if pdps:
        projected = project_to_quality(pdps, quality, local_increase(item, "physical"))
        if projected is not None:
            out.append(Projection("Physical DPS", "pdps", float(pdps), projected))
    return out


def derived_stats(item: Any) -> list[tuple[str, Any, Optional[str]]]:
    """``(label, value, note)`` rows for the side panel; only rows that apply to the item."""
    rows: list[tuple[str, Any, Optional[str]]] = []
    projections = {p.key: p for p in quality_projection(item)}

    def note(key: str) -> Optional[str]:
        p = projections.get(key)
        return f"{_num_text(round(p.projected, 1))} at 20% quality" if p else None

    if getattr(item, "dps", None):
        rows.append(("Total DPS", round(item.dps, 1), None))
        rows.append(("Physical DPS", round(item.pdps or 0, 1), note("pdps")))
        if item.edps:
            rows.append(("Elemental DPS", round(item.edps, 1), None))
        if item.chaos_dps:
            rows.append(("Chaos DPS", round(item.chaos_dps, 1), None))
    for label, attr in (("Attacks per Second", "attacks_per_second"), ("Critical Hit Chance", "crit_chance"),
                        ("Reload Time", "reload_time")):
        value = getattr(item, attr, None)
        if value is not None:
            rows.append((label, f"{_num_text(value)}%" if attr == "crit_chance" else _num_text(value), None))
    for label, attr, key in (("Armour", "armour", "ar"), ("Evasion", "evasion", "ev"),
                             ("Energy Shield", "energy_shield", "es")):
        value = getattr(item, attr, None)
        if value:
            rows.append((label, value, note(key)))
    for label, attr in (("Block Chance", "block_chance"), ("Spirit", "spirit"), ("Runic Ward", "runic_ward")):
        value = getattr(item, attr, None)
        if value is not None:
            rows.append((label, f"{_num_text(value)}%" if attr == "block_chance" else value, None))
    try:
        res = item.total_resistances()
    except Exception:
        res = {}
    if res.get("total"):
        parts = [f"{res[k]:g} {k.title()}" for k in ("fire", "cold", "lightning", "chaos") if res.get(k)]
        rows.append(("Total Resistances", f"{res['total']:g}%", ", ".join(parts)))
    try:
        attrs = item.total_attributes()
    except Exception:
        attrs = {}
    if attrs.get("total"):
        parts = [f"{attrs[k]:g} {k[:3].title()}" for k in ("strength", "dexterity", "intelligence") if attrs.get(k)]
        rows.append(("Attributes", f"{attrs['total']:g}", ", ".join(parts)))
    life = item.stat_total("# to maximum Life") if hasattr(item, "stat_total") else None
    if life:
        rows.append(("Maximum Life", life, None))
    return rows


def _wiki_name(item: Any) -> str:
    if getattr(item, "rarity", "") == "Unique" and getattr(item, "name", None):
        return item.name
    return getattr(item, "base_type", None) or getattr(item, "name", None) or ""


def poe2db_url(item: Any) -> Optional[str]:
    """poe2db page of the unique (by name) or of the base type."""
    name = _wiki_name(item)
    if not name:
        return None
    return "https://poe2db.tw/us/" + urllib.parse.quote(name.replace(" ", "_"), safe="_-'")


def wiki_url(item: Any) -> Optional[str]:
    name = _wiki_name(item)
    if not name:
        return None
    return "https://www.poe2wiki.net/wiki/" + urllib.parse.quote(name.replace(" ", "_"), safe="_-'")


def trade_link(item: Any, data: Any = None, league: Optional[str] = None) -> tuple[Optional[str], str]:
    """``(url, data label)`` of an official trade search for the item (blocking: loads stat data)."""
    from core import trade
    data = data or trade.TradeData.load(max_wait=5)
    query = trade.build_query(item, data, league=league or data.default_league())
    return query.url(), data.label()


def tier_tags(infos: Iterable[ModInfo]) -> dict[str, str]:
    """``{mod text: "T2"}`` for the tooltip card."""
    return {info.text: info.tier_label for info in infos if info.tier_label}


def card_model(item: Any, infos: Iterable[ModInfo]):
    """``core.ui.ItemCardModel`` of the item with tier tags filled in from game data."""
    from core import ui
    model = ui.item_card_model(item)
    tags = tier_tags(infos)
    for line in model.lines:
        if line.tag is None and line.style in EXPLICIT_KINDS and line.text in tags:
            line.tag = tags[line.text]
    return model


def data_label() -> str:
    try:
        return _gamedata().revision().label()
    except Exception as exc:          # GameDataError
        return f"Game data unavailable ({exc})"


# ---------------------------------------------------------------------------------------------------
# GTK view
# ---------------------------------------------------------------------------------------------------

try:                                   # the analysis above stays importable without GTK
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk
    from core import ui
except Exception:                      # pragma: no cover
    Gtk = None


def build(ctx, key):
    return ItemInfoPage(ctx)


_TIER_KINDS = {1: "accent", 2: "success", 3: "info"}


def tier_chip(tier: Optional[int], tooltip: Optional[str] = None):
    if not tier:
        return ui.label(ui.DASH, "mt-dim")
    return ui.badge(f"T{tier}", _TIER_KINDS.get(tier, "neutral"), tooltip=tooltip)


if Gtk is not None:
    class ItemInfoPage(ui.Page):
        """Item tooltip + derived numbers + modifier table + tier ladder."""

        def __init__(self, ctx):
            from tools import price_checker as pc
            self.ctx, self.pc = ctx, pc
            self.item = None
            self.text = ""
            self.infos: list[ModInfo] = []
            self.token = ui.Token()
            self.link_token = ui.Token()
            self.trade_url: Optional[str] = None
            self.read_button = ui.button("Read clipboard", self.read_clipboard, icon_name="edit-paste-symbolic")
            self.paste_button = ui.button("Paste item", self.toggle_paste, icon_name="document-edit-symbolic")
            self.price_button = ui.button("Price check", self.price_check, kind="primary",
                                          icon_name="emblem-money-symbolic")
            self.trade_button = ui.button("Trade", self.open_trade, icon_name="web-browser-symbolic",
                                          tooltip="Open an official trade search for this item")
            self.db_button = ui.button("PoE2DB", lambda: self._open(poe2db_url(self.item)),
                                       icon_name="help-browser-symbolic")
            self.wiki_button = ui.button("Wiki", lambda: self._open(wiki_url(self.item)),
                                         icon_name="accessories-dictionary-symbolic")
            ends = [self.trade_button, self.db_button, self.wiki_button]
            self.extra_buttons = []
            for key, label, icon_name in (("Crafting", "Craft", "applications-engineering-symbolic"),
                                          ("Stash Overlay", "Stash", "folder-symbolic")):
                if self._available(key):
                    btn = ui.button(label, lambda k=key: ctx.open_tool(k), icon_name=icon_name,
                                    tooltip=f"Open {key}; the item stays on the clipboard")
                    self.extra_buttons.append(btn)
                    ends.append(btn)
            ends.append(self.price_button)
            super().__init__(subtitle="Hover an item in game and press Ctrl+C, or paste its text.",
                             toolbar=ui.Toolbar(self.read_button, self.paste_button, end=ends))
            def show_mode_actions(*_):
                for shortcut in self.extra_buttons:
                    shortcut.set_visible(getattr(ctx.app, "interface_mode", "advanced") != "beginner")
            self.connect("map", show_mode_actions)
            for b in [self.price_button, self.trade_button, self.db_button, self.wiki_button] + self.extra_buttons:
                b.set_sensitive(False)

            # paste area (revealer)
            self.paste_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True)
            self.paste_view.set_size_request(-1, 120)
            paste_box = ui.vbox(8)
            paste_box.append(ui.scrolled(self.paste_view, css="mt-textframe", min_height=120, max_height=200))
            paste_actions = ui.hbox(8)
            paste_actions.append(ui.button("Show item", self.show_pasted, kind="primary"))
            paste_actions.append(ui.button("Cancel", self.toggle_paste, kind="flat"))
            paste_box.append(paste_actions)
            self.paste_revealer = Gtk.Revealer(child=paste_box, reveal_child=False)
            self.add(self.paste_revealer)

            self.notice = ui.Banner("", "info", dismissible=True)
            self.notice.set_visible(False)
            self.add(self.notice)

            self.content = self._build_content()
            empty_actions = ui.hbox(8)
            empty_actions.set_halign(Gtk.Align.CENTER)
            empty_actions.append(ui.button("Read clipboard", self.read_clipboard, kind="primary"))
            empty_actions.append(ui.button("Paste item text", self.toggle_paste))
            self.states = self.add(ui.StateStack(self.content))
            self.states.show_empty("No item yet",
                                   "Hover an item in Path of Exile 2 and press Ctrl+C (Ctrl+Alt+C adds tiers and "
                                   "ranges), then choose Read clipboard.",
                                   icon_name="edit-paste-symbolic", action=empty_actions)
            self.footer = self.add(ui.caption(data_label()))

            pc.connect_command(ctx, "item.info", self.on_command, "Item Info")

        # ---- layout
        def _build_content(self):
            self.card_holder = ui.vbox(0)
            left = ui.vbox(10)
            left.append(self.card_holder)
            left.set_size_request(380, -1)

            self.stats_grid = ui.KeyValueGrid(columns=1)
            self.stats_card = ui.Card(self.stats_grid, title="Derived", subtitle="Computed from the copy")
            self.slots_label = ui.label("", "mt-muted", wrap=True)
            self.slot_icons = ui.hbox(6)
            self.projection_box = ui.vbox(4)
            self.slots_card = ui.Card(self.slot_icons, self.slots_label, self.projection_box, title="Affixes & quality")

            self.mod_table = ui.DataTable(
                [ui.Column("kind_label", "Kind", width=90, css=lambda r: f"pc-kind-{r['kind']}"),
                 ui.Column("text", "Modifier", expand=True),
                 ui.Column("tier", "Tier", width=64, render=lambda r: tier_chip(r["tier"], r["tier_tip"]),
                           sort=lambda r: r["tier"] or 99),
                 ui.Column("range", "Range", width=110),
                 ui.Column("roll", "Roll", numeric=True, width=64,
                           format=lambda v: ui.DASH if v is None else f"{v:.0f}%"),
                 ui.Column("name", "Name", width=120)],
                empty_text="This item has no modifiers", on_select=self.select_mod, compact=True,
                single_click=False)
            self.mods_card = ui.Card(self.mod_table, title="Modifiers",
                                     subtitle="Tier and range from the copy, else from bundled game data", kind="flush")
            self.ladder_box = ui.vbox(4)
            self.ladder_card = ui.Card(self.ladder_box, title="Tier ladder",
                                       subtitle="Select a modifier to see every tier on this base")
            right = ui.vbox(12)
            top = ui.hbox(12, homogeneous=True)
            top.append(self.stats_card)
            top.append(self.slots_card)
            right.append(top)
            right.append(self.mods_card)
            right.append(self.ladder_card)
            right.set_hexpand(True)
            row = ui.hbox(16)
            row.append(left)
            row.append(right)
            return ui.scrolled(row)

        @staticmethod
        def _available(key):
            try:
                import catalog
                return catalog.available(key)
            except Exception:
                return False

        # ---- input
        def on_command(self, *_):
            self.ctx.open_tool("Item Info")
            self.read_clipboard()

        def read_clipboard(self):
            from core import clipboard
            ui.run_async(lambda: clipboard.read_clipboard(source="item-info"), self._clipboard_read,
                         lambda e: self._note(f"Could not read the clipboard: {e}", "error"))

        def _clipboard_read(self, read):
            if read.is_item:
                self.load_text(read.text, "clipboard")
            else:
                self._note(read.prompt or "The clipboard does not hold an item.", "warning")
                if read.kind == "error":
                    self.paste_revealer.set_reveal_child(True)

        def toggle_paste(self):
            self.paste_revealer.set_reveal_child(not self.paste_revealer.get_reveal_child())
            if self.paste_revealer.get_reveal_child():
                self.paste_view.grab_focus()

        def show_pasted(self):
            buf = self.paste_view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            if self.load_text(text, "paste"):
                self.paste_revealer.set_reveal_child(False)
                buf.set_text("")

        def _note(self, text, kind="info"):
            self.notice.update(text, kind=kind)
            self.notice.set_visible(True)

        def load_text(self, text: str, source: str = "paste") -> bool:
            from core.item import try_parse_item
            item = try_parse_item(text or "")
            if item is None:
                self._note("That text is not a Path of Exile 2 item. Copy it in game with Ctrl+C over the item.",
                           "warning")
                return False
            self.notice.set_visible(False)
            self.text = text
            self.item = item
            if not self.infos:
                self.states.show_loading("Reading item…", "Matching modifiers against game data")
            ui.run_async(lambda: analyse_mods(item), lambda infos: self._show(item, infos),
                         lambda e: self._show(item, []), token=self.token.renew())
            return True

        # ---- render
        def _show(self, item, infos):
            self.infos = infos
            ui.clear(self.card_holder)
            card = ui.ItemCard(card_model(item, infos), width=380)
            self.card_holder.append(card)
            for b in [self.price_button, self.trade_button, self.db_button, self.wiki_button] + self.extra_buttons:
                b.set_sensitive(True)
            self.set_subtitle(f"{item.display_name} · {item.item_class or item.rarity}"
                              + (f" · iLvl {item.item_level}" if item.item_level else ""))
            # derived
            ui.clear(self.stats_grid)
            rows = derived_stats(item)
            if not rows:
                self.stats_grid.add("Numbers", ui.label("Nothing to compute for this item", "mt-dim"))
            for label, value, note in rows:
                box = ui.vbox(0)
                box.append(ui.label(ui.format_number(value) if isinstance(value, (int, float)) else str(value),
                                    "mt-value mt-numeric"))
                if note:
                    box.append(ui.caption(note))
                self.stats_grid.add(label, box)
            # affixes
            slots = affix_slots(item, infos)
            ui.clear(self.slot_icons)
            if slots.applicable:
                for _ in range(slots.prefixes):
                    self.slot_icons.append(ui.badge("P", "accent", tooltip="Used prefix"))
                for _ in range(slots.free_prefixes):
                    self.slot_icons.append(ui.badge("P", "plain", tooltip="Free prefix"))
                for _ in range(slots.suffixes):
                    self.slot_icons.append(ui.badge("S", "info", tooltip="Used suffix"))
                for _ in range(slots.free_suffixes):
                    self.slot_icons.append(ui.badge("S", "plain", tooltip="Free suffix"))
                for kind, count in (("Crafted", slots.crafted), ("Desecrated", slots.desecrated),
                                    ("Fractured", slots.fractured)):
                    if count:
                        self.slot_icons.append(ui.badge(f"{count} {kind}", "neutral"))
            self.slots_label.set_text(slots.summary() if slots.applicable else
                                      "Affix slots apply to magic and rare items.")
            ui.clear(self.projection_box)
            projections = quality_projection(item)
            if projections:
                self.projection_box.append(ui.kicker(f"At 20% quality (now {item.quality or 0}%)"))
                for p in projections:
                    self.projection_box.append(ui.stat_row(
                        p.name, f"{ui.format_number(round(p.current))} → {ui.format_number(round(p.projected))}"))
            elif item.category in QUALITY_CATEGORIES:
                reason = "already 20%" if (item.quality or 0) >= MAX_QUALITY else "corrupted or unmodifiable"
                self.projection_box.append(ui.caption(f"No quality projection: {reason}."))
            # modifiers
            table_rows = []
            for info in infos:
                tip = None
                if info.tier:
                    tip = f"Tier {info.tier}" + (f" of {info.tier_count}" if info.tier_count else "") + \
                          (" (from the copy)" if info.tier_source == "item" else " (bundled game data)")
                    if info.min_ilvl:
                        tip += f" · needs item level {info.min_ilvl}"
                table_rows.append({
                    "info": info, "kind": info.kind,
                    "kind_label": info.label or (info.affix or info.kind).title() if info.is_explicit
                    else (info.label or info.kind.title()),
                    "text": info.text, "tier": info.tier, "tier_tip": tip, "range": info.range_label or ui.DASH,
                    "roll": info.roll, "name": info.name or ui.DASH})
            self.mod_table.set_rows(table_rows)
            self._fill_ladder(None)
            self.states.show_content()
            self.footer.set_text(data_label() + " · parser " + item.parser_version)
            self.trade_url = None

        def select_mod(self, row):
            self._fill_ladder(row["info"] if row else None)

        def _fill_ladder(self, info):
            ui.clear(self.ladder_box)
            if info is None:
                self.ladder_box.append(ui.caption("Select a modifier above."))
                return
            rows = tier_ladder(info, self.item)
            if not rows:
                self.ladder_box.append(ui.caption("No tier data for this line (implicits, runes, uniques and "
                                                  "unknown modifiers have no ladder)."))
                return
            for r in rows:
                line = ui.hbox(10)
                line.append(tier_chip(r["tier"]))
                text = ui.label(r["text"], "mt-strong" if r["current"] else "", wrap=True, xalign=0)
                text.set_hexpand(True)
                line.append(text)
                line.append(ui.label(r["name"] or "", "mt-muted"))
                line.append(ui.label(f"iLvl {r['level']}", "mt-dim mt-numeric"))
                if r["current"]:
                    line.append(ui.badge("This item", "accent"))
                self.ladder_box.append(line)

        # ---- actions
        def price_check(self):
            if self.text:
                self.pc.request_check(self.text, self.ctx)

        def open_trade(self):
            if self.item is None:
                return
            if self.trade_url:
                self._open(self.trade_url)
                return
            self.trade_button.set_sensitive(False)
            item = self.item

            def done(result):
                self.trade_button.set_sensitive(True)
                self.trade_url = result[0]
                self._open(self.trade_url)

            def failed(error):
                self.trade_button.set_sensitive(True)
                self._note(f"Could not build the trade search: {error}", "error")

            ui.run_async(lambda: trade_link(item, league=self.pc.current_league()), done, failed,
                         token=self.link_token.renew())

        def _open(self, url):
            if url:
                self.pc.open_link(self, url)
