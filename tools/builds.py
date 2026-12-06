"""Character builds: PoB import + character library, Compare Item, Quick Upgrade.

Catalog IDs: BLD-03 / AUX-07 (Build / Character), BLD-02 (Compare Item), BLD-01 (Quick Upgrade).
Spec sections 6.1-6.3; behaviour notes from docs/dev/poe2mt-site-reference.md "Quick Upgrade / builds".

* **Build / Character** imports a pobb.in / poe.ninja / Maxroll / poe2db link, a raw PoB2 code, PoB XML or a
  public poe.ninja character (search by account) into the shared build library (``core.pob.BuildLibrary``),
  and shows the selected build as one scrolling builder page: header (class portrait, name, level / class /
  league), three overview columns (More stats, the equipment paper doll, Stats), the allocated passive tree
  (read-only ``tools.trees.TreeCanvas`` with the point bars and a hand-off to the Build Planner), the skill
  grid, ascendancy and keystone cards, notes. "Calculations" lists every statistic, "All modifiers" every
  modifier line of gear, jewels and passives, and "Configure" edits Path of Building's calculation options
  (definitions read from the installed PoB2 runtime's ``ConfigOptions.lua``) and recalculates with the
  headless engine. Every number is either saved in the build code or returned by that engine; a value
  neither carries is shown as a dash or left out. Item and gem pictures come from ``core.icons`` (uniques
  and traded gems by name); everything else gets a slot placeholder in its rarity / gem colour.
* **Compare Item** puts a copied item (clipboard / paste / Quick Upgrade result) next to the equipped item of
  a slot, runs ``core.pob.calculate`` (engine, or the labelled approximation) and shows the stat delta table
  with requirements; "Insert into build" adds a library revision with Undo.
* **Quick Upgrade** builds a weighted trade search for one slot of the active build: profiles Damage /
  Defence / Rarity Balanced / Rarity Focused (weights editable, saved per profile), "better roll of the same
  unique", the equipped item's own score as the minimum, a simpler retry (fewer weighted rows) when the trade
  site says the query is too complex, and a results list with score, price, whisper and compare.

Everything above the "GTK view" banner is GTK-free and tested in tests/test_builds.py.
"""
from __future__ import annotations

import math
import re
import threading
import time
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

KEYS = ("Build / Character", "Compare Item", "Quick Upgrade")

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = ROOT / "data" / "pob" / "fixtures"

# ---------------------------------------------------------------------------------------------------
# Preferences (namespace "builds")
# ---------------------------------------------------------------------------------------------------

DEFAULTS: dict[str, Any] = {
    "use_engine": True,             # Compare Item / Stats: try the headless PoB2 engine first
    "follow_clipboard": True,       # Compare Item reacts to new item copies while visible
    "qu_profile": "damage",
    "qu_improve": 10,               # minimum improvement over the equipped item's weighted score (%)
    "qu_wearable": True,            # level / attribute requirements capped at the build's values
    "qu_sort": "score",             # "score" | "price"
    "qu_max_price": 0.0,            # exalted; 0 = no limit
    "qu_status": "available",
    "qu_league": "",
    "qu_weights": {},               # profile key -> {ref: weight} overrides
}


def _prefs():
    from core import storage
    return storage.get_settings().namespace("builds", DEFAULTS)


# ---------------------------------------------------------------------------------------------------
# Equipment layout and summaries
# ---------------------------------------------------------------------------------------------------

#: Paper-doll layout in grid units: (slot, column, row, width, height) on an 8 x 6 grid, laid out like the
#: in-game inventory doll (weapons at the sides, helmet / body / belt down the middle, jewellery beside
#: the body). Flasks and charms sit in their own row underneath (``CONSUMABLE_ROW``).
PAPERDOLL: tuple[tuple[str, int, int, int, int], ...] = (
    ("Weapon 1", 0, 0, 2, 4), ("Helmet", 3, 0, 2, 2), ("Weapon 2", 6, 0, 2, 4),
    ("Amulet", 5, 1, 1, 1), ("Ring 1", 2, 2, 1, 1), ("Body Armour", 3, 2, 2, 3), ("Ring 2", 5, 2, 1, 1),
    ("Gloves", 1, 4, 2, 2), ("Belt", 3, 5, 2, 1), ("Boots", 5, 4, 2, 2),
)
DOLL_COLUMNS, DOLL_ROWS = 8, 6
CONSUMABLE_SLOTS = ("Flask 1", "Flask 2", "Charm 1", "Charm 2", "Charm 3")
#: Left-to-right order of the consumables row: flasks at the ends, charms between them.
CONSUMABLE_ROW = ("Flask 1", "Charm 1", "Charm 2", "Charm 3", "Flask 2")
GEAR_SLOTS = ("Weapon 1", "Helmet", "Amulet", "Weapon 2", "Body Armour", "Ring 1", "Gloves", "Belt", "Ring 2", "Boots")

#: Item class to search when a slot is empty (weapons cannot be guessed).
SLOT_CLASS = {
    "Helmet": "Helmets", "Body Armour": "Body Armours", "Gloves": "Gloves", "Boots": "Boots",
    "Amulet": "Amulets", "Ring 1": "Rings", "Ring 2": "Rings", "Belt": "Belts",
    "Flask 1": "Life Flasks", "Flask 2": "Mana Flasks", "Charm 1": "Charms", "Charm 2": "Charms", "Charm 3": "Charms",
}
CLASS_GROUP = {"Helmets": "armour", "Body Armours": "armour", "Gloves": "armour", "Boots": "armour",
               "Shields": "offhand", "Bucklers": "offhand", "Foci": "offhand", "Quivers": "offhand",
               "Amulets": "accessory", "Rings": "accessory", "Belts": "accessory",
               "Life Flasks": "flask", "Mana Flasks": "flask", "Charms": "charm"}

RARITY_CSS = {"NORMAL": "normal", "MAGIC": "magic", "RARE": "rare", "UNIQUE": "unique", "RELIC": "unique"}


@dataclass
class SlotView:
    slot: str
    item: Any = None                 # core.pob.BuildItem or None
    name: str = ""
    base: str = ""
    rarity: str = "normal"           # css rarity key
    lines: int = 0

    @property
    def empty(self) -> bool:
        return self.item is None

    @property
    def icon_key(self) -> Optional[str]:
        """Name the icon index may know a picture for. Only uniques have a picture of their own; a rare
        or magic item shares its base's art, which no provider lists by base name."""
        if self.item is None or self.rarity != "unique":
            return None
        return self.name or None

    @property
    def caption(self) -> str:
        """Short text for a slot without a picture: the base type (or the name of a magic item)."""
        return self.base or self.name


def slot_views(snapshot: Any, item_set_id: Optional[int] = None, weapon_set: Optional[int] = None) -> dict[str, SlotView]:
    """Every equipment slot of the snapshot (empty ones included), keyed by slot name."""
    try:
        eq = snapshot.equipment(item_set_id, weapon_set) if snapshot is not None else {}
    except Exception:
        eq = {}
    out: dict[str, SlotView] = {}
    for slot in GEAR_SLOTS + CONSUMABLE_SLOTS:
        item = eq.get(slot)
        if item is None:
            out[slot] = SlotView(slot)
            continue
        rare_like = item.rarity in ("RARE", "UNIQUE", "RELIC")
        out[slot] = SlotView(slot, item, item.name or item.base, item.base if rare_like and item.base != item.name else "",
                             RARITY_CSS.get(item.rarity, "normal"), len(item.lines))
    return out


def card_item(item: Any) -> Any:
    """What ``ui.ItemCard`` should show for a ``BuildItem``: the parsed game rendering when the parser takes
    it, else a mapping built from the PoB lines (never loses a line)."""
    if item is None:
        return None
    try:
        parsed = item.parsed()
    except Exception:
        parsed = None
    if parsed is not None:
        return parsed
    return {"name": item.name, "base": item.base if item.base != item.name else "", "rarity": item.rarity_title,
            "item_level": item.item_level, "quality": item.quality,
            "modifiers": [{"kind": ln.kind if ln.kind != "custom" else "explicit", "text": ln.text} for ln in item.lines],
            "corrupted": item.corrupted}


#: Gem colours as the game groups them: red (strength), green (dexterity), blue (intelligence), white.
GEM_COLOURS = {"r": "#d9655a", "g": "#72c37c", "b": "#6fa4e8", "w": "#cfcabd"}


@dataclass
class GemView:
    name: str
    level: Optional[int]
    quality: Optional[int]
    support: bool
    enabled: bool
    colour: str = "w"                # r / g / b / w (core.gamedata), "w" when the gem is unknown
    kind: str = "active"             # active / support / spirit
    text: str = ""                   # support gem description from the bundled game data
    count: int = 1

    @property
    def detail(self) -> str:
        bits = []
        if self.level:
            bits.append(f"Lv {self.level}")
        if self.quality:
            bits.append(f"{self.quality}%")
        return " · ".join(bits)

    @property
    def colour_hex(self) -> str:
        return GEM_COLOURS.get(self.colour, GEM_COLOURS["w"])

    @property
    def tooltip(self) -> str:
        """Name, level / quality and (supports) what the gem does."""
        head = self.name + (f" ×{self.count}" if self.count > 1 else "")
        lines = [head]
        if self.detail:
            lines.append(self.detail.replace("Lv ", "Level ").replace("%", "% quality"))
        if self.text:
            lines.append(self.text)
        if not self.enabled:
            lines.append("Disabled in this build")
        return "\n".join(lines)


@dataclass
class SkillView:
    name: str
    slot: str
    enabled: bool
    main: bool
    full_dps: bool
    gems: list[GemView] = field(default_factory=list)
    source: str = ""                 # "From <item>" for item / tree granted skills, else ""
    value: str = ""                  # headline number the build carries for this skill ("1.18M DPS"), else ""
    value_tooltip: str = ""

    @property
    def support_count(self) -> int:
        return sum(1 for g in self.gems if g.support)

    @property
    def supports(self) -> list[GemView]:
        return [g for g in self.gems if g.support]

    @property
    def actives(self) -> list[GemView]:
        return [g for g in self.gems if not g.support]

    @property
    def lead(self) -> Optional[GemView]:
        """The gem the card is named after (the group's selected active skill)."""
        actives = self.actives
        for g in actives:
            if g.name == self.name:
                return g
        return actives[0] if actives else (self.gems[0] if self.gems else None)

    @property
    def detail(self) -> str:
        """``Level 21 · Quality 20%`` of the lead gem."""
        g = self.lead
        if g is None:
            return ""
        bits = []
        if g.level:
            bits.append(f"Level {g.level}")
        if g.quality:
            bits.append(f"Quality {g.quality}%")
        return " · ".join(bits)


def _gem_info(name: str, gem_id: str = ""):
    """Bundled game data for a gem (colour, type, description) or None; never raises."""
    try:
        from core import gamedata
        return (gamedata.find_gem(gem_id) if gem_id else None) or gamedata.find_gem(name)
    except Exception:
        return None


def skill_source_text(source: str, tree: Any = None) -> str:
    """``From <item>`` / ``From <passive>`` for a socket group PoB marked as granted (``Item:3:Name``,
    ``Tree:11641``); empty for ordinary gem sockets."""
    source = (source or "").strip()
    if not source:
        return ""
    kind, _, rest = source.partition(":")
    if kind == "Item":
        name = rest.partition(":")[2].strip() or rest.strip()
        return f"From {name}" if name else "From an item"
    if kind == "Tree":
        node = tree.get(rest.strip()) if tree is not None else None
        return f"From {node.name} (passive)" if node is not None and node.name else "From the passive tree"
    return f"From {source}"


def main_skill_value(stats: Mapping[str, float]) -> tuple[str, str]:
    """``("43.0k DPS", tooltip)`` for the main socket group from the given statistics, or two empty
    strings when they carry no DPS."""
    for key in ("CombinedDPS", "TotalDPS", "FullDPS"):
        v = stats.get(key) if stats else None
        if isinstance(v, (int, float)) and v:
            return f"{compact_number(v)} DPS", f"Combined DPS of the main skill: {v:,.1f}"
    return "", ""


def skill_views(snapshot: Any, tree: Any = None, stats: Optional[Mapping[str, float]] = None) -> list[SkillView]:
    """Skill groups of the active skill set, main skill first, empty groups dropped.

    ``stats`` (default: the stats saved with the build) supplies the only per-skill number a build code
    carries: the DPS of the main socket group. Other groups get no number."""
    if snapshot is None:
        return []
    groups = list(getattr(snapshot, "skill_groups", []) or [])
    main = getattr(snapshot, "main_skill_group", None)
    stats = stats if stats is not None else (getattr(snapshot, "player_stats", None) or {})
    out: list[SkillView] = []
    for g in groups:
        if not g.gems:
            continue
        gems = []
        for x in g.gems:
            info = _gem_info(x.name, getattr(x, "gem_id", ""))
            gems.append(GemView(x.name, x.level, x.quality, x.is_support, x.enabled,
                                colour=getattr(info, "color", "w") or "w",
                                kind="support" if x.is_support else (getattr(info, "type", "") or "active"),
                                text=getattr(info, "text", "") or "", count=getattr(x, "count", 1) or 1))
        gems.sort(key=lambda x: x.support)
        view = SkillView(g.display_name, g.slot or "", g.enabled, g is main, g.include_in_full_dps, gems,
                         source=skill_source_text(getattr(g, "source", ""), tree))
        if view.main:
            view.value, view.value_tooltip = main_skill_value(stats)
        out.append(view)
    out.sort(key=lambda s: (not s.main, not s.enabled, not s.full_dps))
    return out


@dataclass
class PointBar:
    key: str                         # passive / weapon1 / weapon2 / ascendancy
    label: str
    used: int
    limit: Optional[int]

    @property
    def fraction(self) -> float:
        if not self.limit or self.limit <= 0:
            return 0.0
        return max(0.0, min(1.0, self.used / self.limit))

    @property
    def over(self) -> bool:
        return self.limit is not None and self.used > self.limit

    @property
    def text(self) -> str:
        return f"{self.used} / {self.limit}" if self.limit is not None else str(self.used)


@dataclass
class PassiveCard:
    node_id: int
    name: str
    kind: str                        # "Keystone" | "Ascendancy"
    stats: tuple[str, ...] = ()


@dataclass
class PassiveSummary:
    total: int = 0
    keystones: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    notables: list[str] = field(default_factory=list)
    ascendancy: list[str] = field(default_factory=list)
    small: int = 0
    unknown: int = 0
    jewels: int = 0
    tree_version: str = ""
    tree_label: str = ""
    points: list[PointBar] = field(default_factory=list)       # empty without tree data
    cards: list[PassiveCard] = field(default_factory=list)     # keystones, then ascendancy notables
    allocation: Any = None                                      # core.trees.Allocation of the build
    problems: list[str] = field(default_factory=list)


def build_allocation(snapshot: Any, tree: Any) -> Any:
    """``core.trees.Allocation`` of the build's active passive spec: class from the build, weapon-set
    passives and attribute choices as Path of Building saved them. None without a tree or a spec."""
    if snapshot is None or tree is None:
        return None
    from core import trees as T
    nodes = list(getattr(snapshot, "passive_nodes", []) or [])
    alloc = None
    for cls in (getattr(snapshot, "class_name", "") or None, None):
        try:
            alloc = T.Allocation.from_nodes(tree, nodes, class_name=cls)
            break
        except T.TreeError:
            continue
    if alloc is None:
        return None
    spec = getattr(snapshot, "active_spec", None)
    for number, ids in (getattr(spec, "weapon_set_nodes", None) or {}).items():
        for nid in ids:
            node = tree.get(nid)
            if node is not None and nid in alloc.nodes and not node.ascendancy and number in (1, 2):
                alloc.weapon_sets[nid] = number
    for attr, ids in (getattr(spec, "attribute_overrides", None) or {}).items():
        for nid in ids:
            if nid in alloc.nodes and attr in ("str", "dex", "int"):
                alloc.attributes[nid] = attr
    return alloc


def passive_summary(snapshot: Any, tree: Any = None) -> PassiveSummary:
    """Allocated passives grouped by kind, point usage and the keystone / ascendancy cards.
    ``tree`` is ``core.trees`` passive tree (None: counts only)."""
    s = PassiveSummary()
    if snapshot is None:
        return s
    nodes = list(getattr(snapshot, "passive_nodes", []) or [])
    s.total = len(nodes)
    s.tree_version = getattr(snapshot, "tree_version", "") or ""
    try:
        s.jewels = len(snapshot.jewels())
    except Exception:
        s.jewels = 0
    if tree is None:
        s.unknown = s.total
        return s
    s.tree_label = getattr(tree, "version", "") or ""
    try:
        alloc = build_allocation(snapshot, tree)
    except Exception:
        alloc = None
    s.allocation = alloc
    asc_cards: list[PassiveCard] = []
    key_cards: list[PassiveCard] = []
    for nid in nodes:
        node = tree.get(nid)
        if node is None:
            s.unknown += 1
            continue
        if getattr(node, "is_start", False):
            s.total -= 1
            continue
        shown = node
        if alloc is not None:
            try:
                shown = alloc.node(node.id)
            except Exception:
                shown = node
        if node.ascendancy:
            if node.type in ("notable", "keystone"):
                s.ascendancy.append(node.name)
                asc_cards.append(PassiveCard(node.id, shown.name, "Ascendancy",
                                             tuple(clean_passive_text(x) for x in shown.stats)))
            continue
        if node.type == "keystone":
            s.keystones.append((node.name, tuple(node.stats)))
            key_cards.append(PassiveCard(node.id, shown.name, "Keystone",
                                         tuple(clean_passive_text(x) for x in shown.stats)))
        elif node.type == "notable":
            s.notables.append(node.name)
        else:
            s.small += 1
    s.notables.sort()
    s.keystones.sort()
    s.cards = sorted(key_cards, key=lambda c: c.name) + sorted(asc_cards, key=lambda c: c.name)
    if alloc is not None:
        try:
            pts = alloc.points(level=getattr(snapshot, "level", None) or None)
            s.points = [PointBar("passive", "Skill points", pts.passive, pts.passive_limit),
                        PointBar("weapon1", "Weapon set 1", pts.weapon_set_1, pts.weapon_set_limit),
                        PointBar("weapon2", "Weapon set 2", pts.weapon_set_2, pts.weapon_set_limit),
                        PointBar("ascendancy", "Ascendancy", pts.ascendancy, pts.ascendancy_limit)]
        except Exception:
            s.points = []
    return s


#: Stat sheet sections (PoB PlayerStat names). Unknown stats are not shown; missing ones are skipped.
STAT_SECTIONS: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...] = (
    ("Offence", (("CombinedDPS", "Combined DPS", ".1f"), ("TotalDPS", "Hit DPS", ".1f"), ("FullDPS", "Full DPS", ".1f"),
                 ("TotalDotDPS", "Damage over Time DPS", ".1f"), ("AverageHit", "Average Hit", ".1f"),
                 ("Speed", "Attack/Cast Rate", ".2f"), ("CritChance", "Crit Chance", ".2f%"),
                 ("CritMultiplier", "Crit Multiplier", "%"), ("HitChance", "Hit Chance", "d%"),
                 ("ManaCost", "Mana Cost", "d"))),
    ("Defence", (("Life", "Life", "d"), ("EnergyShield", "Energy Shield", "d"), ("Mana", "Mana", "d"),
                 ("Spirit", "Spirit", "d"), ("SpiritUnreserved", "Available Spirit", "d"), ("TotalEHP", "Effective Hit Pool", "d"), ("Armour", "Armour", "d"),
                 ("Evasion", "Evasion", "d"), ("Ward", "Ward", "d"), ("BlockChance", "Block Chance", "d%"),
                 ("LifeRegenRecovery", "Life Regen", ".1f"), ("MovementSpeedMod", "Movement Speed", "%"))),
    ("Resistances", (("FireResist", "Fire", "d%"), ("ColdResist", "Cold", "d%"),
                     ("LightningResist", "Lightning", "d%"), ("ChaosResist", "Chaos", "d%"))),
    ("Attributes", (("Str", "Strength", "d"), ("Dex", "Dexterity", "d"), ("Int", "Intelligence", "d"))),
)


def stat_sections(stats: Mapping[str, float]) -> list[tuple[str, list[tuple[str, str]]]]:
    """``[(section, [(label, text)])]`` for the stats present. Resistances show over-cap in brackets."""
    from core import pob
    out = []
    for section, rows in STAT_SECTIONS:
        items = []
        for key, label, fmt in rows:
            value = stats.get(key)
            if value is None:
                continue
            text = pob.format_stat(value, fmt)
            over = stats.get(key + "OverCap")
            if section == "Resistances" and over:
                text += f"  (+{over:,.0f}% over cap)"
            items.append((label, text))
        if items:
            out.append((section, items))
    return out


def headline_stats(stats: Mapping[str, float]) -> list[tuple[str, str]]:
    """Four headline tiles: DPS, Life, Energy Shield, EHP (missing ones skipped)."""
    from core import pob
    picks = (("CombinedDPS", "DPS", ".1f"), ("Life", "Life", "d"), ("EnergyShield", "Energy Shield", "d"),
             ("TotalEHP", "Effective HP", "d"), ("Spirit", "Spirit", "d"))
    out = []
    for key, label, fmt in picks:
        v = stats.get(key)
        if v is None or (key == "EnergyShield" and not v):
            continue
        out.append((label, pob.format_stat(v, fmt)))
    return out[:4]


def input_hint(text: str) -> tuple[str, bool]:
    """What the paste box holds, for the caption under it: ``(text, importable)``."""
    from core import pob
    kind = pob.classify_input(text)
    if kind == "empty":
        return "Paste a pobb.in / poe.ninja / Maxroll / poe2db link, a Path of Building code or XML.", False
    if kind == "link":
        link = pob.parse_build_link(text)
        what = "poe.ninja character" if link and link.is_character else "shared build"
        return f"Recognised: {link.label if link else 'link'} {what} - downloaded when you import.", True
    if kind == "code":
        return f"Recognised: Path of Building code ({len(text.strip()):,} characters).", True
    if kind == "xml":
        return "Recognised: Path of Building XML.", True
    return "Not a build code, XML or supported link. Copy it again from Path of Building or the site.", False


def source_status(entry: Any, now: Optional[float] = None) -> str:
    """One line about where a library build came from and how old the download is."""
    from core import pob
    label = pob.SITE_LABELS.get(entry.source, entry.source)
    if entry.source in ("code", "xml", "file"):
        text = f"Imported from a {('PoB code' if entry.source == 'code' else 'PoB XML' if entry.source == 'xml' else 'file')}"
        return text + f" · {pob.data_age_text(entry.imported_at, now)}"
    fetched = entry.fetched_at or entry.imported_at
    return f"{label} · downloaded {pob.data_age_text(fetched, now)}"


def reimport_source(entry: Any, original_text: Optional[str]) -> Optional[str]:
    """Link to download a library build again from, or None (imported from a code / XML)."""
    from core import pob
    if entry is not None and entry.source_url:
        return entry.source_url
    if original_text and pob.classify_input(original_text) == "link":
        return original_text.strip()
    return None


def reimport_build(lib: Any, build_id: int, imported: Any) -> Optional[int]:
    """Store a fresh download as a new revision of ``build_id`` (keeps id, name, history and the original
    text). Returns the new revision, or None when the download equals the current code."""
    fn = getattr(lib, "reimport", None)
    if callable(fn):
        return fn(build_id, imported)
    current = lib.code(build_id)
    if current and current == imported.code:
        with lib.db:
            lib.db.execute("UPDATE pob_builds SET fetched_at = ? WHERE id = ?", (imported.fetched_at or time.time(), build_id))
        return None
    snap = imported.snapshot
    now = time.time()
    with lib.db:
        rev = (lib.db.execute("SELECT MAX(rev) FROM pob_build_revisions WHERE build_id = ?", (build_id,)).fetchone()[0] or 0) + 1
        lib.db.execute("INSERT INTO pob_build_revisions(build_id, rev, code, reason, created_at) VALUES(?,?,?,?,?)",
                       (build_id, rev, imported.code, f"re-imported from {imported.source_label}", now))
        lib.db.execute("UPDATE pob_builds SET class_name = ?, ascendancy = ?, level = ?, main_skill = ?, updated_at = ?,"
                       " fetched_at = ? WHERE id = ?",
                       (snap.class_name, snap.ascendancy, snap.level, snap.main_skill, now, imported.fetched_at or now, build_id))
    return rev


def example_builds() -> list[tuple[str, Path]]:
    """Bundled public build codes (labelled as examples): ``[(label, path)]``."""
    import json
    try:
        manifest = json.loads((FIXTURE_DIR.parent / "manifest.json").read_text("utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for fx in manifest.get("fixtures", []):
        path = FIXTURE_DIR / fx.get("file", "")
        if path.is_file():
            out.append((f"Level {fx.get('level', '?')} {fx.get('ascendancy') or fx.get('class', '')} - {fx.get('main_skill', '')}", path))
    return out


def character_rows(chars: Iterable[Any]) -> list[dict]:
    rows = []
    for ch in chars:
        rows.append({"name": ch.name, "level": ch.level, "class": ch.class_name, "league": ch.league,
                     "updated": ch.updated, "current": ch.is_current, "char": ch,
                     "skills": ", ".join(s for s in ch.skills[:3] if s)})
    return rows


# ---------------------------------------------------------------------------------------------------
# Single-page builder: header, overview columns, modifiers
# ---------------------------------------------------------------------------------------------------

DASH = "–"


def compact_number(value: Optional[float]) -> str:
    """``950`` -> ``950``, ``6232`` -> ``6.2k``, ``210520`` -> ``211k``, ``1184397`` -> ``1.18M``."""
    if value is None:
        return DASH
    a = abs(value)
    if a < 1000:
        return f"{value:,.0f}"
    for div, suffix, small in ((1e9, "B", 2), (1e6, "M", 2), (1e3, "k", 1)):
        if a >= div:
            x = value / div
            digits = small if abs(x) < 10 else 1 if abs(x) < 100 else 0
            return f"{x:.{digits}f}{suffix}"
    return f"{value:,.0f}"


def clean_notes(text: Optional[str]) -> str:
    """Build notes as plain text: Path of Building's colour codes (``^7``, ``^xRRGGBB``) removed."""
    return _POB_COLOUR.sub("", text or "").strip()


def slot_kind(slot: str) -> str:
    """Item type drawn in a small slot without a picture: ring amulet belt flask charm jewel."""
    word = (slot or "").split(" ")[0].lower()
    return word if word in ("ring", "amulet", "belt", "flask", "charm", "jewel") else "charm"


_TREE_MARKUP = re.compile(r"<[a-zA-Z]+>\{([^{}]*)\}")


def clean_passive_text(line: str) -> str:
    """Passive stat line without the export's inline markup (``<underline>{Virtuous Barrier}``)."""
    return _TREE_MARKUP.sub(r"\1", line or "")


def build_headline(snapshot: Any, league: str = "") -> str:
    """``Level 97 – Sorceress Stormweaver – Forbidden Rites`` from what the build carries (the league is
    only known for poe.ninja characters)."""
    if snapshot is None:
        return ""
    cls = getattr(snapshot, "class_name", "") or ""
    asc = getattr(snapshot, "ascendancy", "") or ""
    if asc == "None":
        asc = ""
    bits = [f"Level {snapshot.level}", " ".join(x for x in (cls, asc) if x)]
    if league:
        bits.append(league)
    return "  –  ".join(b for b in bits if b)


@dataclass
class StatLine:
    key: str
    label: str
    icon: str                                   # glyph the view draws: heart shield drop flame ...
    parts: list[tuple[str, str]]                # (text, colour key); several parts render as "a / b / c"
    tooltip: str = ""

    @property
    def text(self) -> str:
        return " / ".join(p for p, _ in self.parts)


RESISTS = (("FireResist", "fire", "Fire"), ("ColdResist", "cold", "Cold"),
           ("LightningResist", "lightning", "Lightning"), ("ChaosResist", "chaos", "Chaos"))
MAX_HITS = (("PhysicalMaximumHitTaken", "phys", "Physical"), ("FireMaximumHitTaken", "fire", "Fire"),
            ("ColdMaximumHitTaken", "cold", "Cold"), ("LightningMaximumHitTaken", "lightning", "Lightning"),
            ("ChaosMaximumHitTaken", "chaos", "Chaos"))
ATTRIBUTES = (("Str", "str", "Strength"), ("Dex", "dex", "Dexterity"), ("Int", "int", "Intelligence"))
CHARGES = (("EnduranceChargesMax", "str", "Endurance"), ("FrenzyChargesMax", "dex", "Frenzy"),
           ("PowerChargesMax", "int", "Power"))

#: PoB output values the saved build does not always carry; asked from the engine when it recalculates.
ENGINE_EXTRA_STATS = ("EnergyShieldRecharge", "EnergyShieldRechargeDelay", "LootRarity", "EffectiveLootRarityMod",
                      "PhysicalMaximumHitTaken", "FireMaximumHitTaken", "ColdMaximumHitTaken",
                      "LightningMaximumHitTaken", "ChaosMaximumHitTaken", "LifeRegenRecovery", "ManaRegenRecovery",
                      "EnergyShieldRegenRecovery", "EffectiveMovementSpeedMod", "PowerChargesMax", "FrenzyChargesMax",
                      "EnduranceChargesMax", "FireResistOverCap", "ColdResistOverCap", "LightningResistOverCap",
                      "ChaosResistOverCap", "SpiritUnreserved", "LifeUnreserved", "ManaUnreserved", "CritChance",
                      "CritMultiplier", "HitChance", "Speed", "AverageHit", "TotalDotDPS", "EvadeChance",
                      "PhysicalDamageReduction", "Ward")


def _value(stats: Mapping[str, float], key: str) -> Optional[float]:
    v = stats.get(key) if stats else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _group_parts(stats: Mapping[str, float], spec, fmt: Callable[[float], str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Coloured parts and tooltip lines for a stat family; a member the build lacks shows a dash."""
    parts, tips = [], []
    for key, colour, name in spec:
        v = _value(stats, key)
        parts.append((fmt(v) if v is not None else DASH, colour if v is not None else "dim"))
        if v is not None:
            tips.append(f"{name}: {fmt(v)}")
    return parts, tips


def overview_stats(stats: Mapping[str, float]) -> list[StatLine]:
    """Rows of the "Stats" column, always the same eight; a value the build does not carry is a dash."""
    stats = stats or {}

    def one(key: str, label: str, icon: str, colour: str = "", tip: str = "") -> StatLine:
        v = _value(stats, key)
        return StatLine(key, label, icon, [(f"{v:,.0f}" if v is not None else DASH, colour if v is not None else "dim")], tip)

    def pool_tip(key: str, name: str) -> str:
        total, free = _value(stats, key), _value(stats, key + "Unreserved")
        if total is None or free is None or free == total:
            return ""
        return f"{free:,.0f} of {total:,.0f} {name} unreserved"

    rows = [one("Life", "Life", "heart", "life", pool_tip("Life", "life")),
            one("EnergyShield", "Energy shield", "shield", "es"),
            one("Mana", "Mana", "drop", "mana", pool_tip("Mana", "mana")),
            one("Spirit", "Spirit", "flame", "spirit", pool_tip("Spirit", "spirit")),
            one("Armour", "Armour", "armour"),
            one("Evasion", "Evasion rating", "eye")]
    parts, tips = [], []
    for key, colour, name in RESISTS:
        v = _value(stats, key)
        parts.append((f"{v:,.0f}%" if v is not None else DASH, colour if v is not None else "dim"))
        if v is not None:
            over = _value(stats, key + "OverCap")
            tips.append(f"{name}: {v:,.0f}%" + (f" (+{over:,.0f}% over cap)" if over else ""))
    rows.append(StatLine("Resistances", "Resistances", "resist", parts, "\n".join(tips)))
    ehp = _value(stats, "TotalEHP")
    rows.append(StatLine("TotalEHP", "Effective health pool", "heart",
                         [(compact_number(ehp) if ehp is not None else DASH, "" if ehp is not None else "dim")],
                         f"Effective hit pool: {ehp:,.0f}" if ehp is not None else ""))
    return rows


def more_stats(stats: Mapping[str, float]) -> list[StatLine]:
    """Rows of the "More stats" column. Only rows the statistics actually carry are returned."""
    stats = stats or {}
    rows: list[StatLine] = []
    dps = _value(stats, "CombinedDPS") or _value(stats, "TotalDPS") or _value(stats, "FullDPS")
    if dps:
        rows.append(StatLine("CombinedDPS", "Main skill DPS", "sword", [(compact_number(dps), "gold")],
                             f"Combined DPS of the main skill: {dps:,.1f}"))
    if any(_value(stats, k) is not None for k, *_ in ATTRIBUTES):
        parts, tips = _group_parts(stats, ATTRIBUTES, lambda v: f"{v:,.0f}")
        rows.append(StatLine("Attributes", "Attributes", "attributes", parts, "\n".join(tips)))
    move = _value(stats, "EffectiveMovementSpeedMod")
    if move is None:
        move = _value(stats, "MovementSpeedMod")
    if move is not None:
        rows.append(StatLine("MovementSpeed", "Movement speed", "boot", [(f"{move * 100:,.0f}%", "")],
                             "Effective movement speed; 100% is the base speed"))
    rarity = _value(stats, "LootRarity")
    if rarity is None and _value(stats, "EffectiveLootRarityMod") is not None:
        rarity = (_value(stats, "EffectiveLootRarityMod") - 1) * 100
    if rarity is not None:
        rows.append(StatLine("LootRarity", "Item rarity", "star", [(f"{rarity:,.0f}%", "")],
                             "Increased rarity of items found"))
    if any(_value(stats, k) is not None for k, *_ in CHARGES):
        parts, tips = _group_parts(stats, CHARGES, lambda v: f"{v:,.0f}")
        rows.append(StatLine("Charges", "Maximum charges", "star", parts, "\n".join(tips)))
    if any(_value(stats, k) is not None for k, *_ in MAX_HITS):
        parts, tips = _group_parts(stats, MAX_HITS, compact_number)
        rows.append(StatLine("MaxHit", "Max hit", "swords", parts,
                             "Largest single hit survived, by damage type\n" + "\n".join(tips)))
    for key, label, icon, unit in (("LifeRegenRecovery", "Life regen", "cycle", "/s"),
                                   ("ManaRegenRecovery", "Mana regen", "cycle", "/s"),
                                   ("EnergyShieldRegenRecovery", "Energy shield regen", "cycle", "/s"),
                                   ("EnergyShieldRecharge", "Energy shield recharge", "cycle", "/s")):
        v = _value(stats, key)
        if v:
            rows.append(StatLine(key, label, icon, [(f"{v:,.0f}{unit}" if abs(v) >= 100 else f"{v:,.1f}{unit}", "")]))
    delay = _value(stats, "EnergyShieldRechargeDelay")
    if delay and _value(stats, "EnergyShield"):
        rows.append(StatLine("EnergyShieldRechargeDelay", "Recharge delay", "cycle", [(f"{delay:.2f}s", "")]))
    crit = _value(stats, "CritChance")
    if crit:
        rows.append(StatLine("CritChance", "Critical hit chance", "sword", [(f"{crit:,.1f}%", "")]))
    return rows


@dataclass
class ModRow:
    group: str                       # "Equipment" | "Jewels" | "Passive tree"
    source: str                      # slot + item name, or the passive tree
    text: str
    kind: str = "explicit"           # item line kind, or "passive"
    count: int = 1


def modifier_rows(snapshot: Any, allocation: Any = None, item_set_id: Optional[int] = None,
                  weapon_set: Optional[int] = None) -> list[ModRow]:
    """Every modifier line the build's gear, jewels and allocated passives carry, as written on them
    (not evaluated). Passive lines with the same wording are summed by ``tools.trees.summarise_stats``."""
    rows: list[ModRow] = []
    if snapshot is None:
        return rows
    views = slot_views(snapshot, item_set_id, weapon_set)
    for slot in GEAR_SLOTS + CONSUMABLE_SLOTS:
        view = views.get(slot)
        if view is None or view.empty:
            continue
        for line in view.item.lines:
            if line.text.strip():
                rows.append(ModRow("Equipment", f"{slot}: {view.name}", line.text.strip(), line.kind))
    try:
        jewels = snapshot.jewels()
    except Exception:
        jewels = {}
    for item in jewels.values():
        for line in item.lines:
            if line.text.strip():
                rows.append(ModRow("Jewels", item.name or item.base, line.text.strip(), line.kind))
    if allocation is not None:
        try:
            lines = [line for _node, line in allocation.stat_lines()]
        except Exception:
            lines = []
        try:
            from tools.trees import summarise_stats
            for item in summarise_stats(lines):
                rows.append(ModRow("Passive tree", "Allocated passives", item.text, "passive", item.count))
        except Exception:
            for line in lines:
                rows.append(ModRow("Passive tree", "Allocated passives", line, "passive"))
    return rows


def filter_modifiers(rows: Iterable[ModRow], query: str) -> list[ModRow]:
    """Rows whose text or source contains every word of ``query`` (case-insensitive)."""
    words = [w for w in (query or "").lower().split() if w]
    if not words:
        return list(rows)
    return [r for r in rows if all(w in (r.text + " " + r.source).lower() for w in words)]


# ---- every statistic, for the Calculations window ----------------------------------------------------

_POB_FMT = re.compile(r"^(\+)?(?:(d)|\.(\d)f)(.*)$")
_NEUTRAL_LABELS = {"Speed": "Attack / cast rate", "LifeRegenRecovery": "Life regen / recovery",
                   "ManaRegenRecovery": "Mana regen / recovery", "EnergyShieldRegenRecovery": "ES regen / recovery",
                   "WardRegenRecovery": "Runic Ward regen / recovery", "LightningMaximumHitTaken": "Lightning Max Hit",
                   "HitChance": "Hit Chance", "TotalDPS": "Hit DPS", "AverageDamage": "Average Damage",
                   "MirageDPS": "Mirage / Wisp DPS", "ImpaleDPS": "Impale DPS", "WithImpaleDPS": "DPS inc. Impale"}
_DISPLAY_STAT = re.compile(r"\{\s*stat\s*=\s*\"([^\"]+)\"\s*,\s*label\s*=\s*\"([^\"]*)\"(.*)$")


def format_pob_value(value: Optional[float], fmt: str = "d", pc: bool = False, mod: bool = False) -> str:
    """Format a number with one of Path of Building's sidebar formats (``d``, ``.1f``, ``d%%``, ``.2fs``,
    ``+.1f``, ``.1fm``) the way its ``FormatStat`` does: ``pc`` shows a fraction as a percentage and
    ``mod`` shows a multiplier as its change in percent (1.277 -> +27.7%)."""
    if value is None:
        return DASH
    if fmt == "%":                                   # core.pob's own shorthand: multiplier shown as percent
        return f"{value * 100:,.0f}%"
    if pc or mod:
        value = value * 100 - (100 if mod else 0)
    m = _POB_FMT.match(fmt or "d")
    if not m:
        return f"{value:,.2f}"
    sign, integer, digits, suffix = m.groups()
    text = f"{value:,.0f}" if integer else f"{value:,.{int(digits)}f}"
    if sign and value > 0:
        text = "+" + text
    return text + suffix.replace("%%", "%")


def parse_display_stats(lua_text: str) -> list[dict[str, Any]]:
    """Stat name, label and format of every row of Path of Building's sidebar list
    (``Modules/BuildDisplayStats.lua``); the first definition of a stat wins, child stats are skipped."""
    out: list[dict[str, Any]] = []
    by_stat: dict[str, dict[str, Any]] = {}
    for line in lua_text.splitlines():
        m = _DISPLAY_STAT.search(line)
        if not m:
            continue
        stat, label, rest = m.group(1), m.group(2), m.group(3)
        if stat in by_stat:
            # PoB picks one of several labels by skill flags ("Attack Rate" / "Cast Rate"), which a saved
            # build does not carry: such a stat gets a neutral name instead of a possibly wrong one.
            if label != by_stat[stat]["label"]:
                by_stat[stat]["ambiguous"] = True
            continue
        fm = re.search(r"fmt\s*=\s*\"([^\"]*)\"", rest)
        by_stat[stat] = {"stat": stat, "label": label, "fmt": fm.group(1) if fm else "d",
                         "pc": bool(re.search(r"\bpc\s*=\s*true", rest)),
                         "mod": bool(re.search(r"\bmod\s*=\s*true", rest)),
                         "lower_is_better": bool(re.search(r"lowerIsBetter\s*=\s*true", rest))}
        out.append(by_stat[stat])
    for row in out:
        if row.pop("ambiguous", False):
            row["label"] = _NEUTRAL_LABELS.get(row["stat"]) or humanise_stat(row["stat"])
    return out


_DISPLAY_CACHE: dict[str, list[dict[str, Any]]] = {}


def display_stat_meta() -> list[dict[str, Any]]:
    """PoB's own stat labels when its runtime is installed, else ``core.pob.STAT_META``."""
    from core import pob
    try:
        path = pob.runtime_root() / "src" / "Modules" / "BuildDisplayStats.lua"
        key = str(path)
        if key not in _DISPLAY_CACHE:
            _DISPLAY_CACHE[key] = parse_display_stats(path.read_text("utf-8", errors="replace"))
        if _DISPLAY_CACHE[key]:
            return _DISPLAY_CACHE[key]
    except Exception:
        pass
    return [dict(m) for m in pob.STAT_META]


def humanise_stat(name: str) -> str:
    """``PhysicalMaximumHitTaken`` -> ``Physical Maximum Hit Taken`` for stats PoB lists no label for."""
    text = re.sub(r"^Spec:", "Tree: ", name)
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text).strip()


#: Section of the Calculations window a stat belongs to, by name pattern (first match wins).
_CALC_SECTIONS: tuple[tuple[str, "re.Pattern"], ...] = (
    ("Offence", re.compile(r"Cost$|DPS")),
    ("Resistances and max hit", re.compile(r"Resist|MaximumHitTaken")),
    ("Attributes and charges", re.compile(r"^(Str|Dex|Int|ReqStr|ReqDex|ReqInt|Devotion|Tribute)$|Charges")),
    ("Life, mana and spirit", re.compile(r"^(Life|Mana|Spirit|Rage|Darkness|ReservedDarkness)|^Spec:(Life|Mana)|NetLife|NetMana|TotalNetRegen|TotalBuildDegen")),
    ("Defences", re.compile(r"EnergyShield|^ES|Armour|Evasion|Evade|Ward|Block|Dodge|Suppression|Deflect|EHP|DamageReduction|MovementSpeed|Presence")),
    ("Offence", re.compile(r".")),
)
CALC_SECTION_ORDER = ("Offence", "Defences", "Life, mana and spirit", "Resistances and max hit", "Attributes and charges")


def calculation_sections(stats: Mapping[str, float], meta: Optional[Sequence[Mapping[str, Any]]] = None,
                         *, hide_zero: bool = True) -> list[tuple[str, list[tuple[str, str]]]]:
    """``[(section, [(label, text)])]`` for **every** statistic in ``stats`` (the saved PlayerStats or an
    engine result), labelled and formatted by ``meta`` (PoB's sidebar list). Zero values are left out
    unless ``hide_zero`` is False; over-cap companions are folded into their resistance row."""
    meta_by = {m["stat"]: m for m in (meta if meta is not None else display_stat_meta()) if m.get("stat")}
    order = {name: i for i, name in enumerate(meta_by)}
    buckets: dict[str, list[tuple[int, str, str]]] = {name: [] for name in CALC_SECTION_ORDER}
    for key in stats:
        value = _value(stats, key)
        if value is None or key.endswith("OverCap") or (hide_zero and value == 0):
            continue
        m = meta_by.get(key, {})
        text = format_pob_value(value, m.get("fmt") or ("d" if float(value).is_integer() else ".2f"),
                                bool(m.get("pc")), bool(m.get("mod")))
        over = _value(stats, key + "OverCap") if key.endswith("Resist") else None
        if over:
            text += f"  (+{over:,.0f}% over cap)"
        section = next(name for name, pattern in _CALC_SECTIONS if pattern.search(key))
        buckets[section].append((order.get(key, 10_000), m.get("label") or humanise_stat(key), text))
    out = []
    for name in CALC_SECTION_ORDER:
        rows = sorted(buckets[name], key=lambda r: (r[0], r[1]))
        if rows:
            out.append((name, [(label, text) for _o, label, text in rows]))
    return out


# ---- Path of Building configuration options ---------------------------------------------------------

_CFG_SECTION = re.compile(r"\{\s*section\s*=\s*\"([^\"]+)\"\s*,\s*col\s*=\s*(\d+)")
_CFG_VAR = re.compile(r"^\s*\{\s*var\s*=\s*\"([^\"]+)\"\s*,(.*)$")
_CFG_STRING = r"\"((?:[^\"\\]|\\.)*)\""
_CFG_CHOICE = re.compile(r"\{\s*val\s*=\s*(\"(?:[^\"\\]|\\.)*\"|-?\d+(?:\.\d+)?|true|false)\s*,\s*label\s*=\s*" + _CFG_STRING + r"\s*\}")
_CFG_COND = re.compile(r"\b(if[A-Z]\w*)\s*=\s*(?:" + _CFG_STRING + r"|\{([^{}]*)\})")
_POB_COLOUR = re.compile(r"\^x[0-9A-Fa-f]{6}|\^\d")
CONFIG_TYPES = ("check", "count", "countAllowZero", "integer", "float", "list", "text")
NUMERIC_CONFIG_TYPES = ("count", "countAllowZero", "integer", "float")


def _lua_text(raw: str) -> str:
    """A Lua string literal's content as plain text: escapes resolved, PoB colour codes removed."""
    text = (raw.replace("\\n", "\n").replace("\\t", "  ").replace("\\\"", "\"").replace("\\'", "'")
            .replace("\\\\", "\\"))
    return _POB_COLOUR.sub("", text).strip()


def _lua_scalar(raw: str) -> Any:
    raw = raw.strip()
    if raw in ("true", "false"):
        return raw == "true"
    if raw.startswith("\""):
        return _lua_text(raw[1:-1])
    try:
        number = float(raw)
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


@dataclass(frozen=True)
class ConfigOption:
    """One option of Path of Building's Configuration tab, as defined in ``Modules/ConfigOptions.lua``."""
    var: str
    type: str                                        # one of CONFIG_TYPES
    label: str
    section: str = ""
    column: int = 1
    default: Any = None                              # PoB's default value (False / None / a list value)
    placeholder: Any = None                          # literal ``defaultPlaceholderState`` when PoB gives one
    choices: tuple[tuple[Any, str], ...] = ()        # list options: (value, label)
    conditions: tuple[tuple[str, tuple[str, ...]], ...] = ()     # ("ifSkill", ("Spark",)), ...
    tooltip: str = ""

    @property
    def conditional(self) -> bool:
        return bool(self.conditions)

    @property
    def editable(self) -> bool:
        """False for a list whose choices PoB builds at run time (they cannot be read from the file)."""
        return self.type != "list" or bool(self.choices)

    def condition(self, name: str) -> tuple[str, ...]:
        return next((values for key, values in self.conditions if key == name), ())


def parse_config_options(lua_text: str) -> list[ConfigOption]:
    """Read the option table of PoB's ``ConfigOptions.lua`` without running it.

    Each option is one ``{ var = "...", type = "...", label = "...", ... apply = function`` entry; the
    part before ``apply`` holds everything the Configuration tab shows. Options PoB generates in a loop
    (quest rewards) have no literal ``var`` and are not returned."""
    options: list[ConfigOption] = []
    section, column = "", 1
    lines = lua_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        vm = _CFG_VAR.match(line)
        if not vm:
            sm = _CFG_SECTION.search(line)
            if sm:
                section, column = sm.group(1), int(sm.group(2))
            continue
        var, head = vm.group(1), vm.group(2)
        extra = 0
        while "apply = function" not in head and extra < 40 and i < len(lines) and not _CFG_VAR.match(lines[i]) \
                and not _CFG_SECTION.search(lines[i]):
            head += " " + lines[i].strip()            # multi-line entries (long lists)
            i += 1
            extra += 1
        head = head.split("apply = function", 1)[0]
        tm = re.search(r"\btype\s*=\s*\"(\w+)\"", head)
        lm = re.search(r"\blabel\s*=\s*" + _CFG_STRING, head)
        if not tm or tm.group(1) not in CONFIG_TYPES or not lm:
            continue
        kind = tm.group(1)
        choices = tuple((_lua_scalar(v), _lua_text(text)) for v, text in _CFG_CHOICE.findall(head)) if kind == "list" else ()
        conditions = []
        for name, single, many in _CFG_COND.findall(head):
            values = (single,) if single else tuple(re.findall(r"\"([^\"]*)\"", many))
            if values:
                conditions.append((name, values))
        default: Any = False if kind == "check" else None
        dm = re.search(r"\bdefaultState\s*=\s*(true|false|-?\d+(?:\.\d+)?)", head)
        if dm:
            default = _lua_scalar(dm.group(1))
        if kind == "list" and choices:
            im = re.search(r"\bdefaultIndex\s*=\s*(\d+)", head)
            index = int(im.group(1)) if im else 1
            default = choices[min(max(index, 1), len(choices)) - 1][0]
        pm = re.search(r"\bdefaultPlaceholderState\s*=\s*(-?\d+(?:\.\d+)?)\s*[,}]", head)
        tip = re.search(r"\btooltip\s*=\s*" + _CFG_STRING + r"\s*(\.\.)?", head)
        options.append(ConfigOption(
            var=var, type=kind, label=_lua_text(lm.group(1)).rstrip(":").strip(), section=section, column=column,
            default=default, placeholder=_lua_scalar(pm.group(1)) if pm else None, choices=choices,
            conditions=tuple(conditions), tooltip=_lua_text(tip.group(1)) if tip and not tip.group(2) else ""))
    return options


_CONFIG_CACHE: dict[str, tuple[float, list[ConfigOption]]] = {}


def load_config_options(root: Optional[Path] = None) -> tuple[list[ConfigOption], str]:
    """``(options, note)`` from the installed PoB runtime. Without a runtime (or an unreadable file) the
    list is empty and ``note`` says why, so the Configure window can fall back to the build's saved inputs."""
    from core import pob
    try:
        base = Path(root) if root is not None else pob.runtime_root()
    except Exception as exc:
        return [], f"Path of Building runtime not found ({exc})"
    path = base / "src" / "Modules" / "ConfigOptions.lua"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return [], "Path of Building 2 is not installed, so its option list is unavailable"
    cached = _CONFIG_CACHE.get(str(path))
    if cached and cached[0] == mtime:
        options = cached[1]
    else:
        try:
            options = parse_config_options(path.read_text("utf-8", errors="replace"))
        except OSError as exc:
            return [], f"Could not read Path of Building's option list ({exc})"
        _CONFIG_CACHE[str(path)] = (mtime, options)
    if not options:
        return [], "Path of Building's option list could not be understood"
    return options, f"{len(options)} options read from Path of Building 2 (ConfigOptions.lua)"


def config_value_changed(option: ConfigOption, value: Any) -> bool:
    """Whether ``value`` (None = not set) differs from PoB's default for the option."""
    if value is None:
        return False
    if option.type == "check":
        return bool(value) != bool(option.default)
    if option.type in NUMERIC_CONFIG_TYPES:
        if option.default is None:
            return not (option.type != "countAllowZero" and value == 0)
        return value != option.default
    if option.type == "text":
        return bool(str(value).strip())
    return value != option.default


def config_coerce(option: ConfigOption, raw: Any) -> Any:
    """Turn what a widget holds (bool, text, a list value) into the value PoB stores; ``None`` means
    "use the default". Raises ``ValueError`` with a readable message for a bad number."""
    if option.type == "check":
        return bool(raw)
    if option.type in NUMERIC_CONFIG_TYPES:
        text = str(raw if raw is not None else "").strip().replace(",", "")
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            raise ValueError(f"“{option.label}” takes a number") from None
        if not math.isfinite(number):
            raise ValueError(f"“{option.label}” takes a finite number")
        if option.type in ("count", "countAllowZero") and number < 0:
            raise ValueError(f"“{option.label}” cannot be negative")
        if option.type != "float":
            number = round(number)
        return int(number) if float(number).is_integer() else number
    if option.type == "text":
        return str(raw or "")
    return raw


@dataclass
class ConfigRow:
    option: ConfigOption
    value: Any                       # the build's current value, None when it uses the default
    changed: bool                    # differs from PoB's default
    relevant: bool                   # shown without "all options": unconditional, set, or its skill is in the build
    placeholder: Any = None          # PoB's computed default for this build (saved <Placeholder>), else the literal


def config_rows(options: Sequence[ConfigOption], inputs: Mapping[str, Any],
                placeholders: Optional[Mapping[str, Any]] = None, skill_names: Iterable[str] = ()) -> list[ConfigRow]:
    """One row per option with the build's value. PoB shows a conditional option only when the build
    uses the matching condition, which needs its calculation; here an option counts as relevant when it
    has no condition, when the build sets it, or when it names a skill gem the build has."""
    placeholders = placeholders or {}
    skills = {s.strip().lower() for s in skill_names if s}
    rows = []
    for opt in options:
        value = inputs.get(opt.var)
        if opt.type == "check" and value is not None:
            value = bool(value)
        named = [s.lower() for s in opt.condition("ifSkill")]
        only_skill = bool(named) and all(key == "ifSkill" for key, _ in opt.conditions)
        relevant = not opt.conditional or opt.var in inputs or (only_skill and any(n in skills for n in named))
        rows.append(ConfigRow(opt, value, config_value_changed(opt, value), relevant,
                              placeholders.get(opt.var, opt.placeholder)))
    return rows


def config_undefined_inputs(options: Sequence[ConfigOption], inputs: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """Inputs the build saved that have no definition in the parsed list (quest reward choices and
    other options PoB generates at run time), sorted by name."""
    known = {o.var for o in options}
    return sorted(((k, v) for k, v in inputs.items() if k not in known), key=lambda kv: kv[0].lower())


def config_delta(options: Sequence[ConfigOption], inputs: Mapping[str, Any], edited: Mapping[str, Any]) -> dict[str, Any]:
    """What to write so the build's ``inputs`` become ``edited`` (``var -> value``, None = default):
    ``{var: value}`` to set and ``{var: None}`` to remove, only for entries that really differ.
    A value equal to PoB's default removes a saved input instead of storing the default."""
    by_var = {o.var: o for o in options}
    out: dict[str, Any] = {}
    for var, value in edited.items():
        opt = by_var.get(var)
        if opt is not None and value is not None and not config_value_changed(opt, value):
            value = None
        if value is None:
            if var in inputs:
                out[var] = None
        elif var not in inputs or inputs[var] != value or isinstance(inputs[var], bool) != isinstance(value, bool):
            out[var] = value
    return out


def effective_inputs(inputs: Mapping[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    """The build's saved inputs with this session's ``overrides`` (``config_delta`` output) applied."""
    out = dict(inputs)
    for var, value in overrides.items():
        if value is None:
            out.pop(var, None)
        else:
            out[var] = value
    return out


# ---------------------------------------------------------------------------------------------------
# Compare Item
# ---------------------------------------------------------------------------------------------------

@dataclass
class CompareRow:
    label: str
    before: str
    after: str
    change: str
    better: Optional[bool]
    approximate: bool
    percent: Optional[float] = None


def compare_rows(result: Any, swap_index: int = 0, *, only_changed: bool = False) -> list[CompareRow]:
    """Delta table rows from a ``core.pob.CalcResult``."""
    from core import pob
    rows = []
    if result is None or not getattr(result, "swaps", None):
        return rows
    for d in result.deltas(swap_index, only_changed=only_changed):
        rows.append(CompareRow(d.label, pob.format_stat(d.before, d.fmt), pob.format_stat(d.after, d.fmt),
                               d.delta_text(), d.better, d.approximate, d.percent))
    return rows


def requirement_text(swap: Any, level: Optional[int] = None) -> tuple[str, str]:
    """``(text, kind)`` describing whether the build can wear the item (kind: success / warning / info)."""
    reqs = getattr(swap, "requirements", None)
    met = getattr(swap, "requirements_met", None)
    if not reqs:
        return "No requirements read from the item.", "info"
    parts = []
    if reqs.get("level"):
        parts.append(f"Level {reqs['level']}")
    for key, name in (("str", "Str"), ("dex", "Dex"), ("int", "Int")):
        if reqs.get(key):
            parts.append(f"{reqs[key]} {name}")
    need = ", ".join(parts) or "none"
    if met is False:
        return f"Requirements not met by this build (needs {need}).", "warning"
    if met is True:
        return f"Requirements met (needs {need}).", "success"
    return f"Requires {need}.", "info"


def summary_line(result: Any, swap_index: int = 0) -> str:
    """Headline of a comparison: the biggest relative changes of the key stats."""
    rows = compare_rows(result, swap_index, only_changed=True)
    if not rows:
        return "No change to the tracked statistics."
    keys = ("Combined DPS", "Life", "Energy Shield", "Effective Hit Pool")
    picked = [r for r in rows if r.label in keys] or rows[:3]
    return " · ".join(f"{r.label} {r.change}" for r in picked[:4])


# ---------------------------------------------------------------------------------------------------
# Quick Upgrade: profiles, weights, queries, scoring
# ---------------------------------------------------------------------------------------------------

#: A weight ref is ``"pseudo.<id>"`` (trade pseudo stat) or ``"explicit:<stat text>"`` resolved through
#: ``core.trade.StatIndex.lookup`` with the slot's category (local twins on weapons / armour).
PROFILES: dict[str, dict[str, Any]] = {
    "damage": {
        "label": "Damage", "icon": "weapon",
        "detail": "Added and increased damage, attack / cast speed, critical hits and skill levels.",
        "weights": {
            "explicit:#% increased Physical Damage": 3, "explicit:Adds # to # Physical Damage": 3,
            "explicit:Adds # to # Physical Damage to Attacks": 3,
            "explicit:Adds # to # Fire Damage": 2.8, "explicit:Adds # to # Cold Damage": 2.8,
            "explicit:Adds # to # Lightning Damage": 2.8,
            "explicit:Adds # to # Fire damage to Attacks": 2.8, "explicit:Adds # to # Cold damage to Attacks": 2.8,
            "explicit:Adds # to # Lightning damage to Attacks": 2.8,
            "explicit:#% increased Attack Speed": 2, "explicit:#% increased Cast Speed": 2,
            "explicit:#% increased Critical Hit Chance": 2, "explicit:#% increased Critical Damage Bonus": 2,
            "explicit:#% increased Spell Damage": 2, "explicit:#% increased Elemental Damage with Attacks": 2,
            "explicit:+# to Level of all Spell Skills": 20, "explicit:+# to Level of all Melee Skills": 20,
            "explicit:+# to Level of all Projectile Skills": 20, "explicit:+# to Level of all Minion Skills": 20,
            "explicit:+# to Accuracy Rating": 0.1, "pseudo.pseudo_total_life": 0.3,
        },
    },
    "defence": {
        "label": "Defence", "icon": "shield",
        "detail": "Life, energy shield, armour / evasion, resistances, spirit and movement speed.",
        "weights": {
            "pseudo.pseudo_total_life": 1, "explicit:+# to maximum Energy Shield": 1,
            "explicit:#% increased Energy Shield": 1, "explicit:#% increased Armour": 1,
            "explicit:#% increased Evasion Rating": 1, "explicit:+# to Armour": 0.2, "explicit:+# to Evasion Rating": 0.2,
            "pseudo.pseudo_total_elemental_resistance": 1, "pseudo.pseudo_total_chaos_resistance": 1.5,
            "explicit:+# to Spirit": 1, "pseudo.pseudo_total_attributes": 0.5,
            "pseudo.pseudo_increased_movement_speed": 3,
        },
    },
    "rarity_balanced": {
        "label": "Rarity Balanced", "icon": "gem",
        "detail": "Item rarity first, but keeps life, resistances and movement speed in the score.",
        "weights": {
            "explicit:#% increased Rarity of Items found": 4, "pseudo.pseudo_total_life": 0.5,
            "pseudo.pseudo_total_elemental_resistance": 0.5, "pseudo.pseudo_total_chaos_resistance": 0.5,
            "pseudo.pseudo_increased_movement_speed": 4, "explicit:+# to maximum Energy Shield": 0.3,
        },
    },
    "rarity_focused": {
        "label": "Rarity Focused", "icon": "gem",
        "detail": "Item rarity above everything else (magic find gear swaps).",
        "weights": {
            "explicit:#% increased Rarity of Items found": 10, "pseudo.pseudo_increased_movement_speed": 3,
            "pseudo.pseudo_total_life": 0.2, "pseudo.pseudo_total_elemental_resistance": 0.2,
        },
    },
}
PROFILE_ORDER = ("damage", "defence", "rarity_balanced", "rarity_focused")

#: Rows kept on each simpler retry after "Query is too complex".
SIMPLER_ROWS = (8, 4)
MAX_WEIGHT_ROWS = 16


def profile_weights(profile: str, overrides: Optional[Mapping[str, Mapping[str, float]]] = None) -> dict[str, float]:
    """Profile weights with the user's saved edits applied (weight 0 = row switched off)."""
    base = dict(PROFILES.get(profile, PROFILES["damage"])["weights"])
    for ref, w in ((overrides or {}).get(profile) or {}).items():
        try:
            base[ref] = float(w)
        except (TypeError, ValueError):
            continue
    return base


def ref_text(ref: str) -> str:
    """Readable text of a weight ref."""
    if ref.startswith("explicit:"):
        return ref.split(":", 1)[1]
    if ref.startswith("pseudo."):
        return "Total " + ref.split("pseudo_", 1)[-1].replace("total_", "").replace("increased_", "increased ").replace("_", " ")
    return ref


@dataclass
class ResolvedWeight:
    ref: str
    weight: float
    stat_id: Optional[str]
    text: str


def resolve_weights(weights: Mapping[str, float], stat_index: Any, category: Optional[str] = None) -> list[ResolvedWeight]:
    """Map weight refs to trade stat ids (``stat_id`` None when the trade site has no such stat).
    Duplicate stat ids keep the larger weight; zero weights are kept (shown off) but never searched."""
    out: list[ResolvedWeight] = []
    seen: dict[str, ResolvedWeight] = {}
    for ref, weight in weights.items():
        stat_id, text = None, ref_text(ref)
        if ref.startswith("pseudo."):
            entry = stat_index.by_id(ref) if stat_index is not None else None
            if entry is not None:
                stat_id, text = entry.id, entry.label
        elif ref.startswith("explicit:") and stat_index is not None:
            match = stat_index.lookup(ref.split(":", 1)[1], "explicit", category=category)
            if match is not None and not match.inverted:
                stat_id, text = match.id, match.entry.label
        rw = ResolvedWeight(ref, float(weight), stat_id, text)
        if stat_id and stat_id in seen:
            if abs(rw.weight) > abs(seen[stat_id].weight):
                seen[stat_id].weight = rw.weight
            continue
        if stat_id:
            seen[stat_id] = rw
        out.append(rw)
    return out


def active_weights(resolved: Iterable[ResolvedWeight], limit: Optional[int] = MAX_WEIGHT_ROWS) -> dict[str, float]:
    """``{stat_id: weight}`` that will be searched: resolved, non-zero, heaviest first, capped at ``limit``."""
    rows = [r for r in resolved if r.stat_id and r.weight]
    rows.sort(key=lambda r: -abs(r.weight))
    if limit:
        rows = rows[:limit]
    return {r.stat_id: r.weight for r in rows}


def stat_values(item_stats: Any) -> dict[str, float]:
    """``{trade stat id: value}`` from ``core.trade.ItemStats`` (matched + pseudo totals)."""
    values: dict[str, float] = {}
    if item_stats is None:
        return values
    for m in getattr(item_stats, "matched", []) or []:
        if m.value is not None:
            values[m.id] = values.get(m.id, 0.0) + float(m.value)
    for p in getattr(item_stats, "pseudo", []) or []:
        values[p.id] = float(p.value)
    return values


def weighted_score(values: Mapping[str, float], weights: Mapping[str, float]) -> float:
    """``sum(weight_i * value_i)`` over the weighted stats the item has (the trade site's weight2 sum)."""
    return float(sum(w * values[sid] for sid, w in weights.items() if sid in values))


_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


def _line_modifier(line: str, kind: str):
    from core.item import normalize_stat_text
    return SimpleNamespace(text=line, template=normalize_stat_text(line), kind=kind,
                           values=[float(x) for x in _NUM_RE.findall(line)], ranges=[], tier=None)


def listing_stats(listing: Any, data: Any, category: Optional[str] = None) -> Any:
    """``core.trade.ItemStats`` of a trade listing's item (its modifier lines mapped back to stat ids)."""
    from core import trade
    mods = []
    for kind, lines in (getattr(listing.item, "mods", None) or {}).items():
        k = kind if kind in ("implicit", "explicit", "rune", "enchant", "fractured", "desecrated", "crafted") else "explicit"
        mods.extend(_line_modifier(line, k) for line in lines)
    return trade.map_item(SimpleNamespace(category=category, modifiers=mods), data)


def listing_score(listing: Any, weights: Mapping[str, float], data: Any, category: Optional[str] = None) -> float:
    return weighted_score(stat_values(listing_stats(listing, data, category)), weights)


@dataclass
class UpgradePlan:
    """Everything a Quick Upgrade search needs, built GTK-free."""
    slot: str
    mode: str                                   # "weighted" | "unique"
    profile: str
    league: str
    item_class: Optional[str]
    category: Optional[str]                     # core.item coarse category (weapon armour accessory ...)
    query: Any = None                           # core.trade.TradeQuery
    weights: dict[str, float] = field(default_factory=dict)
    resolved: list[ResolvedWeight] = field(default_factory=list)
    current_score: Optional[float] = None
    min_score: Optional[float] = None
    equipped_name: str = ""
    notes: list[str] = field(default_factory=list)
    error: Optional[str] = None
    values: dict[str, float] = field(default_factory=dict)     # equipped item's trade stat values
    improve: float = 0.0

    @property
    def unresolved(self) -> list[ResolvedWeight]:
        return [r for r in self.resolved if not r.stat_id]


def slot_item_class(slot: str, parsed: Any = None) -> Optional[str]:
    cls = getattr(parsed, "item_class", None) if parsed is not None else None
    return cls or SLOT_CLASS.get(slot)


def _coarse_category(item_class: Optional[str], parsed: Any = None) -> Optional[str]:
    cat = getattr(parsed, "category", None) if parsed is not None else None
    if cat:
        return cat
    if item_class in CLASS_GROUP:
        return CLASS_GROUP[item_class]
    return "weapon" if item_class else None


def build_upgrade_plan(slot: str, equipped: Any, snapshot: Any, data: Any, league: str, *, profile: str = "damage",
                       weights: Optional[Mapping[str, float]] = None, mode: str = "weighted", improve: float = 10,
                       wearable: bool = True, max_price: Optional[float] = None, sort: str = "score",
                       status: str = "available", row_limit: Optional[int] = MAX_WEIGHT_ROWS) -> UpgradePlan:
    """Per-slot weighted search (or better roll of the equipped unique) as an editable ``TradeQuery``.

    ``equipped`` is the slot's ``core.pob.BuildItem`` (None for an empty slot); ``data`` is
    ``core.trade.TradeData``. The equipped item's weighted score times ``1 + improve/100`` becomes the weight
    group's minimum, so only listings that beat the current item are returned."""
    from core import trade
    parsed = equipped.parsed() if equipped is not None else None
    item_class = slot_item_class(slot, parsed)
    category = _coarse_category(item_class, parsed)
    plan = UpgradePlan(slot, mode, profile, league, item_class, category,
                       equipped_name=(equipped.display_name if equipped is not None else ""), improve=float(improve or 0))
    if item_class is None:
        plan.error = f"{slot} is empty and its item type cannot be guessed - equip a weapon in the build first."
        return plan
    q = trade.TradeQuery(league=league, status=status, filter_groups=data.filter_groups())
    current_stats = trade.map_item(parsed, data) if parsed is not None else None
    values = stat_values(current_stats)
    plan.values = values
    if mode == "unique":
        if parsed is None or getattr(parsed, "rarity", "") != "Unique":
            plan.error = "Better roll needs a unique item in this slot."
            return plan
        q.name = parsed.name
        entry = data.items.unique(parsed.name, parsed.base_type)
        q.type = entry.type if entry else parsed.base_type
        q.set_option("rarity", "unique")
        own = {}
        for m in current_stats.matched if current_stats else []:
            if m.kind in ("explicit", "fractured", "desecrated", "crafted") and m.value:
                own[m.id] = round(100.0 / m.value, 4)          # each current roll scores exactly 100
        if not own:
            plan.error = "This unique has no variable modifiers the trade site can search - every copy is the same."
            return plan
        plan.weights = own
        plan.resolved = [ResolvedWeight(sid, w, sid, data.stats.text(sid) or sid) for sid, w in own.items()]
        plan.current_score, plan.min_score = thresholds(plan, own)
        q.add_weighted(own, min=plan.min_score)
        plan.notes.append("Each of the equipped unique's rolls scores 100; listings must beat the total.")
    else:
        option = trade.CLASS_CATEGORY.get(item_class)
        if option:
            q.set_option("category", option)
        elif parsed is not None and parsed.base_type:
            q.type = parsed.base_type
        q.set_option("rarity", "nonunique")
        plan.resolved = resolve_weights(weights if weights is not None else profile_weights(profile), data.stats, category)
        plan.weights = active_weights(plan.resolved, row_limit)
        if not plan.weights:
            plan.error = "None of the profile's stats exist on the trade site for this slot - add weights."
            return plan
        if parsed is not None:
            plan.current_score, plan.min_score = thresholds(plan, plan.weights)
        q.add_weighted(plan.weights, min=plan.min_score)
    if wearable and snapshot is not None:
        q.set_range("lvl", max=getattr(snapshot, "level", None) or None)
        stats = getattr(snapshot, "player_stats", {}) or {}
        for fid, key in (("str", "Str"), ("dex", "Dex"), ("int", "Int")):
            if stats.get(key) is not None:
                q.set_range(fid, max=int(stats[key]))
        plan.notes.append("Requirements capped at the build's level and attributes.")
    if max_price:
        q.set_price("exalted", max=float(max_price))
    q.sort = {"statgroup.0": "desc"} if sort == "score" else {"price": "asc"}
    plan.query = q
    return plan


def thresholds(plan: UpgradePlan, weights: Mapping[str, float]) -> tuple[Optional[float], Optional[float]]:
    """``(equipped score, minimum score)`` for ``weights``. Unique mode: each current roll is worth 100 and
    a listing must beat the total (by ``improve`` %, or by at least 1 point)."""
    if plan.mode == "unique":
        current = 100.0 * len(weights)
        bonus = current * plan.improve / 100.0 if plan.improve > 0 else 1.0
        return current, round(current + bonus, 2)
    current = round(weighted_score(plan.values, weights), 2)
    if current <= 0:
        return current, None
    return current, round(current * (1 + max(plan.improve, 0) / 100.0), 2)


def simpler_plan(plan: UpgradePlan, rows: int) -> Optional[UpgradePlan]:
    """The same search with only the ``rows`` heaviest weights (None when it would not be simpler)."""
    if plan.query is None or len(plan.weights) <= rows:
        return None
    import copy
    keep = dict(sorted(plan.weights.items(), key=lambda kv: -abs(kv[1]))[:rows])
    new = copy.copy(plan)
    new.query = plan.query.copy()
    new.query.groups = [g for g in new.query.groups if g.type not in ("weight", "weight2")]
    new.weights = keep
    new.notes = list(plan.notes) + [f"Simpler retry: searched the {rows} heaviest weights only."]
    if plan.current_score is not None:
        # the dropped rows no longer count, so the threshold is recomputed from the kept ones
        new.current_score, new.min_score = thresholds(plan, keep)
    new.query.groups.insert(0, _weight_group(new.query, keep, new.min_score))
    return new


def _weight_group(query: Any, weights: Mapping[str, float], min_score: Optional[float]):
    from core import trade
    group = trade.StatGroup("weight2", [], min_score, None)
    for sid, w in weights.items():
        group.add(sid, weight=w)
    return group


def run_upgrade_search(plan: UpgradePlan, client: Any, data: Any, *, fetch: int = 10) -> tuple[Any, UpgradePlan, list[dict]]:
    """Search, retrying with fewer weighted rows on "Query is too complex". Returns
    ``(SearchResult, plan actually searched, result rows)``. Raises ``core.trade.TradeError``."""
    from core import trade
    attempt = plan
    tried = [plan]
    while True:
        try:
            res = client.search(attempt.query, fetch=fetch, simplify=0)
            break
        except trade.TradeError as exc:
            if exc.kind != "complexity":
                raise
            nxt = None
            for rows in SIMPLER_ROWS:
                nxt = simpler_plan(plan, rows)
                if nxt is not None and all(len(nxt.weights) < len(t.weights) for t in tried):
                    break
                nxt = None
            if nxt is None:
                raise
            attempt = nxt
            tried.append(nxt)
    return res, attempt, result_rows(res.listings, attempt, data)


def result_rows(listings: Iterable[Any], plan: UpgradePlan, data: Any) -> list[dict]:
    rows = []
    for listing in listings:
        if listing is None:
            continue
        score = listing_score(listing, plan.weights, data, plan.category)
        gain = None
        if plan.current_score:
            gain = (score - plan.current_score) / abs(plan.current_score) * 100.0
        price = listing.price
        rows.append({
            "name": listing.item.display_name or listing.item.type_line, "rarity": listing.item.rarity or "Rare",
            "score": round(score, 1), "gain": gain,
            "price": price.normalized if price is not None and price.normalized is not None else None,
            "price_text": price.text() if price is not None else "no price",
            "seller": listing.account or "", "online": listing.online, "age": listing.age_text(),
            "instant": listing.instant, "listing": listing,
        })
    return rows


_REQ_ABBR = {"level": "Level", "strength": "Str", "str": "Str", "dexterity": "Dex", "dex": "Dex",
             "intelligence": "Int", "int": "Int"}
_KIND_SUFFIX = {"implicit": " (implicit)", "rune": " (rune)", "enchant": " (enchant)", "fractured": " (fractured)",
                "desecrated": " (desecrated)", "crafted": " (crafted)"}


def listing_game_text(listing: Any, item_class: Optional[str]) -> str:
    """Rebuild the game's Ctrl+C text of a trade listing so Compare Item can calculate it."""
    it = listing.item
    rarity = (it.rarity or "Rare").title()
    head = [f"Item Class: {item_class}" if item_class else "", f"Rarity: {rarity}"]
    if it.name:
        head.append(it.name)
    head.append(it.type_line or it.base_type)
    sections = ["\n".join(x for x in head if x)]
    props = [f"{n}: {v}" if v else n for n, v in it.properties if n]
    if props:
        sections.append("\n".join(props))
    reqs = []
    for name, value in it.requirements:
        key = _REQ_ABBR.get(name.strip().lower())
        if not key or not value:
            continue
        reqs.append(f"Level {value}" if key == "Level" else f"{value} {key}")
    if reqs:
        sections.append("Requires: " + ", ".join(reqs))
    if it.ilvl:
        sections.append(f"Item Level: {it.ilvl}")
    for kinds in (("enchant",), ("rune",), ("implicit",), ("fractured", "explicit", "desecrated", "crafted")):
        lines = [line + _KIND_SUFFIX.get(k, "") for k in kinds for line in it.mods.get(k, [])]
        if lines:
            sections.append("\n".join(lines))
    if it.corrupted:
        sections.append("Corrupted")
    return "\n--------\n".join(sections) + "\n"


# ---------------------------------------------------------------------------------------------------
# Shared state between the three pages (GTK thread)
# ---------------------------------------------------------------------------------------------------

class _Events:
    def __init__(self):
        self._subs: dict[str, list[Callable]] = {}

    def subscribe(self, name: str, fn: Callable) -> None:
        self._subs.setdefault(name, []).append(fn)

    def emit(self, name: str, *args) -> None:
        for fn in list(self._subs.get(name, [])):
            try:
                fn(*args)
            except Exception as exc:          # one broken page never stops the others
                print(f"builds: {name} subscriber failed: {exc}")


EVENTS = _Events()
_PENDING: dict[str, Any] = {}
_PAGES: dict[str, "weakref.WeakSet"] = {k: weakref.WeakSet() for k in KEYS}


def send_to_compare(ctx: Any, item_text: str, slot: Optional[str] = None, source: str = "Quick Upgrade") -> None:
    pages = list(_PAGES["Compare Item"])
    if pages:
        for p in pages:
            p.load_item(item_text, source, slot=slot)
    else:
        _PENDING["compare"] = (item_text, source, slot)
    if ctx is not None:
        ctx.open_tool("Compare Item")


def send_to_upgrade(ctx: Any, slot: str) -> None:
    pages = list(_PAGES["Quick Upgrade"])
    if pages:
        for p in pages:
            p.select_slot(slot)
    else:
        _PENDING["upgrade"] = slot
    if ctx is not None:
        ctx.open_tool("Quick Upgrade")


def _library(ctx: Any):
    from core import pob
    return pob.BuildLibrary(ctx.db)


def _tree():
    try:
        from core import trees
        return trees.load_passive()
    except Exception:
        return None


# ---------------------------------------------------------------------------------------------------
# GTK view
# ---------------------------------------------------------------------------------------------------

try:
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GLib, Gtk
    from core import ui
except Exception:                      # pragma: no cover - logic above stays importable
    Gtk = None

_CSS = """
.bld-name { font-family: serif; font-size: 24px; font-weight: 700; color: @mt_gold; }
.bld-headline { font-size: 14px; font-weight: 600; color: @mt_ivory; }
.bld-portrait { border: 1px solid @mt_bronze; border-radius: 4px; background-color: @mt_bg_deep; }
.bld-col-title { font-family: serif; font-size: 15px; font-weight: 700; color: @mt_gold; padding: 2px 0; }
.bld-col-rule { min-height: 1px; background-color: @mt_border_strong; }
.bld-statrow { padding: 8px 4px; border-bottom: 1px solid @mt_border; }
.bld-section { font-size: 12px; font-weight: 700; letter-spacing: 1.2px; color: @mt_gold; }
button.bld-slot { padding: 0; min-width: 0; min-height: 0; border-radius: 3px; border: 1px solid @mt_border_strong;
  background-image: none; background-color: alpha(@mt_bg_deep, 0.9); box-shadow: none; }
button.bld-slot:hover { border-color: @mt_gold; background-color: alpha(@mt_gold, 0.07); }
button.bld-slot.selected { border-color: @mt_gold_bright; background-color: alpha(@mt_gold, 0.12); }
button.bld-slot.empty { border-style: dashed; border-color: @mt_border; }
button.bld-slot.rarity-normal { border-color: #77746e; background-color: rgba(200,200,200,0.05); }
button.bld-slot.rarity-magic { border-color: #5a5aa8; background-color: rgba(110,110,255,0.08); }
button.bld-slot.rarity-rare { border-color: #9b9740; background-color: rgba(230,220,90,0.06); }
button.bld-slot.rarity-unique { border-color: #8c4d1e; background-color: rgba(175,96,37,0.12); }
button.bld-slot.rarity-normal:hover, button.bld-slot.rarity-magic:hover, button.bld-slot.rarity-rare:hover,
button.bld-slot.rarity-unique:hover { border-color: @mt_gold; }
.bld-slot-text { font-size: 10px; padding: 0 3px; }
.bld-slot-letter { font-family: serif; font-size: 15px; font-weight: 700; }
.bld-skill { padding: 8px 10px; border-radius: 4px; border: 1px solid @mt_border; background-color: @mt_surface; }
.bld-skill.main { border-color: @mt_bronze; background-color: alpha(@mt_gold, 0.05); }
.bld-skill-name { font-size: 13px; font-weight: 700; color: @mt_ivory; }
.bld-skill-detail { font-size: 11px; color: @mt_muted; }
.bld-skill-value { font-size: 11px; font-weight: 600; color: @mt_text; }
.bld-mod { font-size: 12px; color: @mt_blue; }
.bld-points { padding: 10px 12px; border-radius: 4px; border: 1px solid @mt_border_strong;
  background-color: alpha(@mt_bg_deep, 0.9); }
.bld-tree { padding: 0; }
.bld-cfg-changed, checkbutton.bld-cfg-changed > label { color: @mt_red; }
flowbox.bld-flow > flowboxchild { padding: 0; }
.bld-profile { padding: 10px 12px; border-radius: 8px; min-width: 140px; }
.bld-profile:checked { background-color: alpha(@mt_gold, 0.14); border-color: @mt_gold; }
.bld-score { font-family: serif; font-size: 1.5em; font-weight: bold; color: @mt_gold_bright; }
"""
_css_done = False


def _install_css():
    global _css_done
    if _css_done or Gtk is None:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    Gtk.StyleContext.add_provider_for_display(display, ui.load_css(_CSS), Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    _css_done = True


def build(ctx, key):
    _install_css()
    if key == "Compare Item":
        page = ComparePage(ctx)
    elif key == "Quick Upgrade":
        page = UpgradePage(ctx)
    else:
        page = CharacterPage(ctx)
    _PAGES[key].add(page)
    return page


def _text_view(placeholder_height: int = 110) -> tuple[Any, Any]:
    view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True, top_margin=8, bottom_margin=8,
                        left_margin=10, right_margin=10)
    frame = ui.scrolled(view, css="mt-textframe", min_height=placeholder_height)
    return view, frame


def _buffer_text(view) -> str:
    buf = view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)


def _read_clipboard_async(widget, on_text: Callable[[str], None], kinds=("item",), label="item"):
    """Read the clipboard in a worker; ``on_text(text)`` on success, a toast otherwise."""
    def work():
        from core import clipboard
        return clipboard.read_clipboard(source="manual")

    def done(read):
        if read.kind in kinds or (kinds == ("any",) and read.text):
            on_text(read.text)
        else:
            ui.toast(widget, read.prompt or read.error or f"No {label} on the clipboard", "warning")
    ui.run_async(work, done, lambda e: ui.toast(widget, f"Clipboard unavailable: {e}", "error"))


def _build_dropdown(on_change):
    dd = ui.dropdown([(0, "No builds imported")], 0, on_change, width=260)
    return dd


def _fill_build_dropdown(dd, lib) -> Optional[int]:
    """Refill a build picker from the library; returns the selected (active) build id."""
    try:
        entries = lib.list() if lib is not None else []
    except Exception:
        entries = []
    if not entries:
        dd.set_options([(0, "No builds imported")], 0)
        return None
    active = next((e for e in entries if e.active), entries[0])
    dd.set_options([(e.id, f"{e.name}  ·  Lv {e.level}") for e in entries], active.id)
    return active.id


def _error_message(exc: BaseException) -> str:
    msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    return msg[:1].upper() + msg[1:]


# ---------------------------------------------------------------------------------------------------
# Build / Character
# ---------------------------------------------------------------------------------------------------

if Gtk is not None:
    import cairo

    #: Data colours for numbers and glyphs (elements, attributes, pools). They follow the game's own
    #: conventions and have no counterpart in the kit palette; everything else uses kit classes.
    DATA_COLOURS = {
        "fire": "#f08a5d", "cold": "#7cc0f0", "lightning": "#f0dc6a", "chaos": "#d086e8", "phys": "#d2ccbf",
        "str": "#e8756a", "dex": "#7ccf88", "int": "#7fb2e5",
        "life": "#e8756a", "es": "#9bdcec", "mana": "#7fa6f0", "spirit": "#ead29a",
        "gold": "#f2d7a0", "dim": "#7d786e", "muted": "#a99d87", "": "#f1ece2",
    }
    GLYPH_COLOURS = {"heart": "life", "shield": "es", "drop": "mana", "flame": "spirit"}
    POINT_COLOURS = {"passive": "muted", "weapon1": "fire", "weapon2": "dex", "ascendancy": "gold"}
    DOLL_UNIT, DOLL_GAP = 40, 4
    SKILL_CARD_WIDTH = 188
    _PORTRAITS: dict[str, Any] = {}

    def _span(text: str, colour: str) -> str:
        return f'<span foreground="{DATA_COLOURS.get(colour, DATA_COLOURS[""])}">{GLib.markup_escape_text(text)}</span>'

    def _parts_markup(parts) -> str:
        return _span(" / ", "dim").join(_span(text, colour) for text, colour in parts)

    def _fmt_number(value: Any) -> str:
        if isinstance(value, bool) or value is None:
            return ""
        if isinstance(value, (int, float)):
            return f"{value:g}"
        return str(value)

    def draw_glyph(cr, size: float, kind: str, colour: str) -> None:
        """Small line icon for a statistic row (heart, shield, drop, flame, ...)."""
        cr.save()
        cr.scale(size, size)
        cr.set_source_rgba(*ui.hex_to_rgb(colour), 0.95)
        cr.set_line_width(0.085)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        def poly(points, close=True):
            cr.move_to(*points[0])
            for p in points[1:]:
                cr.line_to(*p)
            if close:
                cr.close_path()
            cr.stroke()

        def shield():
            cr.move_to(0.5, 0.12)
            cr.line_to(0.84, 0.24)
            cr.curve_to(0.84, 0.56, 0.72, 0.76, 0.5, 0.90)
            cr.curve_to(0.28, 0.76, 0.16, 0.56, 0.16, 0.24)
            cr.close_path()
            cr.stroke()

        if kind == "heart":
            cr.move_to(0.5, 0.86)
            cr.curve_to(0.06, 0.56, 0.10, 0.18, 0.32, 0.18)
            cr.curve_to(0.42, 0.18, 0.5, 0.26, 0.5, 0.36)
            cr.curve_to(0.5, 0.26, 0.58, 0.18, 0.68, 0.18)
            cr.curve_to(0.90, 0.18, 0.94, 0.56, 0.5, 0.86)
            cr.stroke()
        elif kind == "shield":
            shield()
        elif kind == "resist":
            shield()
            cr.arc(0.5, 0.46, 0.10, 0, 2 * math.pi)
            cr.fill()
        elif kind == "armour":
            poly([(0.24, 0.14), (0.40, 0.14), (0.5, 0.26), (0.60, 0.14), (0.76, 0.14), (0.92, 0.36), (0.76, 0.46),
                  (0.76, 0.88), (0.24, 0.88), (0.24, 0.46), (0.08, 0.36)])
        elif kind == "drop":
            cr.move_to(0.5, 0.10)
            cr.curve_to(0.30, 0.36, 0.20, 0.50, 0.20, 0.64)
            cr.curve_to(0.20, 0.80, 0.34, 0.90, 0.5, 0.90)
            cr.curve_to(0.66, 0.90, 0.80, 0.80, 0.80, 0.64)
            cr.curve_to(0.80, 0.50, 0.70, 0.36, 0.5, 0.10)
            cr.stroke()
        elif kind == "flame":
            cr.move_to(0.5, 0.08)
            cr.curve_to(0.62, 0.30, 0.82, 0.42, 0.78, 0.64)
            cr.curve_to(0.76, 0.80, 0.64, 0.90, 0.5, 0.90)
            cr.curve_to(0.34, 0.90, 0.22, 0.80, 0.22, 0.64)
            cr.curve_to(0.22, 0.52, 0.30, 0.46, 0.36, 0.36)
            cr.curve_to(0.40, 0.46, 0.44, 0.50, 0.48, 0.50)
            cr.curve_to(0.44, 0.34, 0.44, 0.22, 0.5, 0.08)
            cr.stroke()
        elif kind == "eye":
            cr.move_to(0.08, 0.5)
            cr.curve_to(0.26, 0.20, 0.74, 0.20, 0.92, 0.5)
            cr.curve_to(0.74, 0.80, 0.26, 0.80, 0.08, 0.5)
            cr.stroke()
            cr.arc(0.5, 0.5, 0.11, 0, 2 * math.pi)
            cr.fill()
        elif kind == "sword":
            poly([(0.18, 0.82), (0.84, 0.16)], close=False)
            poly([(0.20, 0.54), (0.46, 0.80)], close=False)
        elif kind == "swords":
            poly([(0.14, 0.86), (0.84, 0.16)], close=False)
            poly([(0.86, 0.86), (0.16, 0.16)], close=False)
            poly([(0.16, 0.60), (0.40, 0.84)], close=False)
            poly([(0.84, 0.60), (0.60, 0.84)], close=False)
        elif kind == "attributes":
            for cx, cy in ((0.5, 0.26), (0.24, 0.72), (0.76, 0.72)):
                cr.arc(cx, cy, 0.14, 0, 2 * math.pi)
                cr.stroke()
        elif kind == "boot":
            poly([(0.16, 0.22), (0.44, 0.5), (0.16, 0.78)], close=False)
            poly([(0.52, 0.22), (0.80, 0.5), (0.52, 0.78)], close=False)
        elif kind == "star":
            points = []
            for i in range(10):
                radius = 0.42 if i % 2 == 0 else 0.18
                angle = -math.pi / 2 + i * math.pi / 5
                points.append((0.5 + radius * math.cos(angle), 0.52 + radius * math.sin(angle)))
            poly(points)
        else:                                                   # "cycle": recovery per second
            cr.arc(0.5, 0.5, 0.33, 0.30 * math.pi, 1.85 * math.pi)
            cr.stroke()
            end = (0.5 + 0.33 * math.cos(1.85 * math.pi), 0.5 + 0.33 * math.sin(1.85 * math.pi))
            poly([(end[0] - 0.20, end[1] - 0.02), end, (end[0] + 0.02, end[1] + 0.20)], close=False)
        cr.restore()

    def draw_slot_glyph(cr, size: float, kind: str, colour: str, alpha: float = 0.95) -> None:
        """Line drawing of a small equipment slot's item type, for slots whose item has no picture."""
        cr.save()
        cr.scale(size, size)
        cr.set_source_rgba(*ui.hex_to_rgb(colour), alpha)
        cr.set_line_width(0.075)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        def poly(points):
            cr.move_to(*points[0])
            for p in points[1:]:
                cr.line_to(*p)
            cr.close_path()
            cr.stroke()

        if kind == "ring":
            cr.arc(0.5, 0.60, 0.27, 0, 2 * math.pi)
            cr.stroke()
            poly([(0.5, 0.10), (0.63, 0.23), (0.5, 0.36), (0.37, 0.23)])
        elif kind == "amulet":
            cr.move_to(0.20, 0.10)
            cr.curve_to(0.22, 0.38, 0.40, 0.48, 0.5, 0.50)
            cr.curve_to(0.60, 0.48, 0.78, 0.38, 0.80, 0.10)
            cr.stroke()
            cr.arc(0.5, 0.70, 0.18, 0, 2 * math.pi)
            cr.stroke()
        elif kind == "belt":
            cr.rectangle(0.08, 0.38, 0.84, 0.24)
            cr.stroke()
            cr.rectangle(0.38, 0.30, 0.24, 0.40)
            cr.stroke()
        elif kind == "flask":
            poly([(0.40, 0.08), (0.60, 0.08), (0.60, 0.32), (0.78, 0.54), (0.78, 0.92), (0.22, 0.92), (0.22, 0.54),
                  (0.40, 0.32)])
            cr.move_to(0.22, 0.66)
            cr.line_to(0.78, 0.66)
            cr.stroke()
        elif kind == "jewel":
            poly([(0.5, 0.10), (0.86, 0.42), (0.5, 0.90), (0.14, 0.42)])
            cr.move_to(0.14, 0.42)
            cr.line_to(0.86, 0.42)
            cr.stroke()
        else:                                                   # charm
            poly([(0.5 + 0.36 * math.cos(math.pi / 6 + i * math.pi / 3), 0.5 + 0.36 * math.sin(math.pi / 6 + i * math.pi / 3))
                  for i in range(6)])
            cr.arc(0.5, 0.5, 0.10, 0, 2 * math.pi)
            cr.stroke()
        cr.restore()

    def _slot_glyph(kind: str, size: int, colour: str, alpha: float = 0.95) -> Gtk.DrawingArea:
        area = Gtk.DrawingArea(content_width=size, content_height=size)
        area.set_halign(Gtk.Align.CENTER)
        area.set_valign(Gtk.Align.CENTER)
        area.set_draw_func(lambda _a, cr, w, h: draw_slot_glyph(cr, min(w, h), kind, colour, alpha))
        return area

    def _glyph(kind: str, size: int = 18) -> Gtk.DrawingArea:
        colour = DATA_COLOURS[GLYPH_COLOURS.get(kind, "muted")]
        area = Gtk.DrawingArea(content_width=size, content_height=size)
        area.set_valign(Gtk.Align.CENTER)
        area.set_draw_func(lambda _a, cr, w, h: draw_glyph(cr, min(w, h), kind, colour))
        return area

    def _stat_line_row(line: StatLine) -> Gtk.Box:
        row = ui.hbox(10, css="bld-statrow")
        row.append(_glyph(line.icon))
        name = ui.label(line.label, "mt-stat-label", ellipsize=True)
        name.set_hexpand(True)
        row.append(name)
        value = Gtk.Label(xalign=1.0, use_markup=True, label=_parts_markup(line.parts))
        value.add_css_class("mt-numeric")
        row.append(value)
        if line.tooltip:
            row.set_tooltip_text(line.tooltip)
        return row

    def _column(title: str, action: Optional[Gtk.Widget] = None) -> tuple[Gtk.Box, Gtk.Box]:
        """One of the three overview columns: centred serif title over a rule, then the body."""
        col = ui.vbox(8)
        head = Gtk.CenterBox()
        head.set_center_widget(ui.label(title, "bld-col-title", xalign=0.5))
        if action is not None:
            head.set_end_widget(action)
        col.append(head)
        rule = Gtk.Box()
        rule.add_css_class("bld-col-rule")
        col.append(rule)
        body = ui.vbox(0)
        col.append(body)
        return col, body

    def _section_title(text: str, trailing: Optional[Gtk.Widget] = None) -> Gtk.Box:
        row = ui.hbox(10)
        title = ui.label(text.upper(), "bld-section")
        title.set_hexpand(True)
        row.append(title)
        if trailing is not None:
            trailing.set_valign(Gtk.Align.CENTER)
            row.append(trailing)
        return row

    def _modal(parent, title: str, width: int, height: int = -1) -> tuple[Any, Gtk.Box, Gtk.Box]:
        """Undecorated modal window in the kit's dialog style: ``(window, body, header_row)``.
        Escape and the close button close it."""
        root = parent.get_root() if parent is not None else None
        win = Gtk.Window(modal=True, decorated=False, title=title)
        win.add_css_class("mt-dialog")
        if isinstance(root, Gtk.Window):
            win.set_transient_for(root)
            win.set_destroy_with_parent(True)
            application = root.get_application()
            if application is not None:
                win.set_application(application)
            if height > 0:
                height = min(height, max(360, root.get_height() - 80))
            width = min(width, max(420, root.get_width() - 80))
        win.set_default_size(width, height)
        outer = ui.vbox(12, margin=18)
        head = ui.hbox(10)
        title_label = ui.label(title, "mt-dialog-title", ellipsize=True)
        title_label.set_hexpand(True)
        head.append(title_label)
        close = ui.icon_button("window-close-symbolic", win.close, "Close (Esc)")
        head.append(close)
        outer.append(head)
        body = ui.vbox(10)
        body.set_vexpand(True)
        outer.append(body)
        win.set_child(outer)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, keyval, *_r: (win.close(), True)[1] if keyval == Gdk.KEY_Escape else False)
        win.add_controller(keys)
        win.header_row = head            # type: ignore[attr-defined]
        return win, body, head

    def _portrait(class_name: str, size: int = 64) -> Gtk.Widget:
        """Class bust from ``artwork/classes`` in a small frame; a lettered slot when there is no art."""
        frame = Gtk.Box()
        frame.add_css_class("bld-portrait")
        frame.set_size_request(size, size)
        frame.set_valign(Gtk.Align.CENTER)
        frame.set_overflow(Gtk.Overflow.HIDDEN)
        path = ROOT / "artwork" / "classes" / f"{(class_name or '').lower()}.png"
        texture = None
        if path.is_file():
            key = str(path)
            if key not in _PORTRAITS:
                try:
                    _PORTRAITS[key] = Gdk.Texture.new_from_filename(key)
                except GLib.Error:
                    _PORTRAITS[key] = None
            texture = _PORTRAITS[key]
        if texture is not None:
            picture = Gtk.Picture.new_for_paintable(texture)
            picture.set_content_fit(Gtk.ContentFit.COVER)
            picture.set_can_shrink(True)
            picture.set_size_request(size, size)
            frame.append(picture)
            frame.set_tooltip_text(class_name)
        else:
            frame.append(ui.ItemIcon(None, size - 2, letter=(class_name or "?")[:1].upper(), color=DATA_COLOURS["muted"]))
            frame.set_tooltip_text(f"{class_name or 'Unknown class'} (no portrait bundled)")
        return frame

    def _node_sprite(tree, node_id: int, size: int, letter: str = "") -> Gtk.DrawingArea:
        """A passive's own artwork from the bundled sprite sheet (a lettered slot when it has none)."""
        sheet = sprite = None
        try:
            from tools import trees as trees_tool
            node = tree.get(node_id) if tree is not None else None
            sprite = tree.sprite(node) if node is not None else None
            sheet = trees_tool.load_sprite_sheet(tree) if sprite is not None else None
        except Exception:
            sheet = sprite = None
        area = Gtk.DrawingArea(content_width=size, content_height=size)
        area.set_valign(Gtk.Align.START)

        def draw(_area, cr, width, height):
            side = min(width, height)
            if sheet and sprite is not None and sprite.w > 0 and sprite.h > 0:
                factor = side / max(sprite.w, sprite.h)
                cr.translate((width - sprite.w * factor) / 2, (height - sprite.h * factor) / 2)
                cr.scale(factor, factor)
                cr.set_source_surface(sheet["surface"], -sprite.x, -sprite.y)
                cr.rectangle(0, 0, sprite.w, sprite.h)
                cr.fill()
            else:
                ui.draw_icon_slot(cr, side, letter, DATA_COLOURS["gold"])
        area.set_draw_func(draw)
        return area

    def _icon_known(key: Optional[str]) -> bool:
        if not key:
            return False
        try:
            from core import icons
            return icons.default_store().url_for(key) is not None
        except Exception:
            return False

    class CardGrid(Gtk.Widget):
        """Equal-width cards in rows: as many per row as fit at ``min_width`` each, never more than
        ``max_columns``. Unlike ``Gtk.FlowBox`` the column count follows the width that is available,
        not the cards' natural width, and the grid never asks for more than one card's width."""

        __gtype_name__ = "MtBuildCardGrid"

        def __init__(self, min_width: int = 196, max_columns: int = 5, spacing: int = 8) -> None:
            super().__init__()
            self.min_width, self.max_columns, self.spacing = min_width, max_columns, spacing
            self._items: list[Gtk.Widget] = []
            self.set_hexpand(True)
            self.connect("destroy", lambda *_: self.clear())

        def append(self, child: Gtk.Widget) -> None:
            child.set_parent(self)
            self._items.append(child)
            self.queue_resize()

        def clear(self) -> None:
            for child in list(self._items):
                child.unparent()
            self._items = []
            self.queue_resize()

        @property
        def children(self) -> list:
            return list(self._items)

        def _shown(self) -> list:
            return [c for c in self._items if c.should_layout()]

        def _item_min(self, items) -> int:
            return max([self.min_width] + [c.measure(Gtk.Orientation.HORIZONTAL, -1)[0] for c in items])

        def columns_for(self, width: int) -> int:
            item = self._item_min(self._shown())
            return int(max(1, min(self.max_columns, (width + self.spacing) // (item + self.spacing))))

        def _place(self, width: int) -> tuple[list, int]:
            items = self._shown()
            if not items:
                return [], 0
            columns = self.columns_for(width)
            cell = max(1, (width - (columns - 1) * self.spacing) // columns)
            placed, y = [], 0
            for start in range(0, len(items), columns):
                row = items[start:start + columns]
                height = max(c.measure(Gtk.Orientation.VERTICAL, cell)[1] for c in row)
                for index, child in enumerate(row):
                    placed.append((child, index * (cell + self.spacing), y, cell, height))
                y += height + self.spacing
            return placed, y - self.spacing

        def do_get_request_mode(self) -> Gtk.SizeRequestMode:
            return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

        def do_measure(self, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
            item = self._item_min(self._shown())
            natural = item * self.max_columns + self.spacing * (self.max_columns - 1)
            if orientation == Gtk.Orientation.HORIZONTAL:
                return item, natural, -1, -1
            _placed, height = self._place(max(item, for_size) if for_size >= 0 else natural)
            return height, height, -1, -1

        def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
            placed, _height = self._place(width)
            for child, x, y, w, h in placed:
                rect = Gdk.Rectangle()
                rect.x, rect.y, rect.width, rect.height = x, y, w, h
                child.size_allocate(rect, -1)

    class SlotCell(Gtk.Button):
        """One paper-doll slot. Shows the item's picture when the icon index knows one (uniques by name);
        otherwise a slot tinted in the rarity colour with the base type written in it. Hovering shows the
        in-game style item card, clicking opens it with the slot actions."""

        def __init__(self, view: SlotView, width: int, height: int, on_pick: Callable[["SlotCell"], None],
                     label: Optional[str] = None):
            super().__init__()
            self.view, self.slot = view, view.slot
            self._card = None
            self.add_css_class("bld-slot")
            self.set_size_request(width, height)
            self.set_halign(Gtk.Align.CENTER)
            self.set_valign(Gtk.Align.CENTER)
            small = width < 2 * DOLL_UNIT
            title = label or view.slot
            kind = slot_kind(view.slot)
            if view.empty:
                self.add_css_class("empty")
                if small:
                    self.set_child(_slot_glyph(kind, min(width, height) - 14, DATA_COLOURS["dim"], 0.55))
                else:
                    text = ui.label(title, "bld-slot-text mt-dim", xalign=0.5, wrap=True)
                    text.set_justify(Gtk.Justification.CENTER)
                    self.set_child(text)
                self.set_tooltip_text(f"{title}: nothing equipped")
            else:
                self.add_css_class(f"rarity-{view.rarity}")
                if small:
                    self.set_child(_slot_glyph(kind, min(width, height) - 12,
                                               ui.RARITY_COLORS.get(view.rarity, ui.RARITY_COLORS["normal"])))
                else:
                    text = ui.label(view.caption or title, "bld-slot-text", xalign=0.5, wrap=True, ellipsize=True)
                    text.set_justify(Gtk.Justification.CENTER)
                    text.set_lines(max(2, height // 16 - 1))
                    text.set_max_width_chars(max(6, width // 7))
                    text.set_width_chars(1)
                    self.set_child(text)
                self.set_has_tooltip(True)
                self.connect("query-tooltip", self._query_tooltip)
                if _icon_known(view.icon_key):
                    self._load_picture(view.icon_key, width - 8, height - 8)
            self.update_property([Gtk.AccessibleProperty.LABEL],
                                 [f"{title}: {view.name}" if not view.empty else f"{title}: empty"])
            self.connect("clicked", lambda *_: on_pick(self))

        def _load_picture(self, key: str, width: int, height: int) -> None:
            """Replace the placeholder with the item's real picture: at once when it is on disk, otherwise
            when the kit's icon workers have downloaded it (never offline; the placeholder then stays)."""
            try:
                from core import icons
                path = icons.default_store().cached(key)
            except Exception:
                path = None
            if path is not None:
                self._show_picture(path, width, height)
                return
            allowed = getattr(ui, "_icon_fetch_allowed", None)
            if not callable(allowed) or not allowed():
                return
            ref = weakref.ref(self)

            def arrived(found):
                cell = ref()
                if cell is not None and found is not None:
                    cell._show_picture(found, width, height)
            ui.request_icon(str(key), arrived)

        def _show_picture(self, path: Any, width: int, height: int) -> None:
            try:
                from gi.repository import GdkPixbuf
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), width, height, True)
                picture = Gtk.Picture.new_for_paintable(Gdk.Texture.new_for_pixbuf(pixbuf))
            except Exception:
                return                                  # unreadable picture: the placeholder stays
            picture.set_can_shrink(False)
            picture.set_halign(Gtk.Align.CENTER)
            picture.set_valign(Gtk.Align.CENTER)
            self.set_child(picture)

        def _query_tooltip(self, _widget, _x, _y, _keyboard, tooltip) -> bool:
            if self._card is None:
                self._card = ui.ItemCard(card_item(self.view.item), width=300)
            tooltip.set_custom(self._card)
            return True

        def set_selected(self, on: bool) -> None:
            (self.add_css_class if on else self.remove_css_class)("selected")

    class CharacterPage(ui.Page):
        """Build / Character: one scrolling builder page for the selected build of My Characters."""

        def __init__(self, ctx):
            self.ctx = ctx
            self.lib = None
            self.lib_error = None
            try:
                self.lib = _library(ctx)
            except Exception as exc:
                self.lib_error = str(exc)
            self.kv = None
            try:
                from core import storage
                self.kv = storage.KV(ctx.db, "builds")
            except Exception:
                self.kv = None
            self.token = ui.Token()
            self.calc_token = ui.Token()
            self.ninja_token = ui.Token()
            self.build_id: Optional[int] = None
            self.entry = None
            self.base_xml: Optional[str] = None        # the stored build
            self.xml: Optional[str] = None             # working copy: selected sets + session config changes
            self.snapshot = None
            self.base_inputs: dict[str, Any] = {}      # inputs of the selected config set, as stored
            self.selection: dict[str, Any] = {"equipment": None, "spec": None, "config": None}
            self.overrides: dict[str, Any] = {}        # session config changes (config_delta output)
            self.weapon_set: Optional[int] = None
            self.tree = None
            self.passives = PassiveSummary()
            self.skills: list[SkillView] = []
            self.mods: list[ModRow] = []
            self.stats: dict[str, float] = {}
            self.calc_result = None
            self.calc_cancel = None
            self.calc_busy = False
            self.stat_meta: Optional[list] = None
            self.config_options: list[ConfigOption] = []
            self.config_note = ""
            self.slot_cells: dict[str, SlotCell] = {}
            self._popover = None
            self._filling = False
            self._reopen_configure = False
            self.original_text: Optional[str] = None
            self.league = ""

            super().__init__()
            if self.lib_error:
                self.add(ui.Banner("The build library is unavailable: " + self.lib_error, "error"))
            self.main = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, hexpand=True, vexpand=True)
            self.main.add_named(self._import_view(), "import")
            self.build_states = ui.StateStack(ui.scrolled(self._build_view()))
            self.main.add_named(self.build_states, "build")
            self.add(self.main)
            EVENTS.subscribe("library", self._library_changed)
            self.reload_library(select_active=True)

        # ---- library
        def _entries(self) -> list:
            if self.lib is None:
                return []
            try:
                return self.lib.list()
            except Exception as exc:
                ui.toast(self, f"Could not read the build library: {exc}", "error")
                return []

        def reload_library(self, select_active: bool = False, select: Optional[int] = None):
            entries = self._entries()
            self.empty_intro.set_visible(not entries)
            self.back_button.set_visible(bool(entries))
            target = select
            if target is None and select_active and entries:
                target = next((e.id for e in entries if e.active), entries[0].id)
            if target is None and self.build_id is not None and any(e.id == self.build_id for e in entries):
                target = self.build_id
            self._filling = True
            try:
                if entries:
                    options = [(e.id, self._picker_label(e)) for e in entries]
                    chosen = target if target is not None and any(e.id == target for e in entries) else entries[0].id
                    self.picker.set_options(options, chosen)
                else:
                    self.picker.set_options([(0, "No builds imported")], 0)
            finally:
                self._filling = False
            if not entries:
                self.build_id = None
                self.show_import()
            elif target is not None and any(e.id == target for e in entries):
                self.open_build(target)

        @staticmethod
        def _picker_label(e) -> str:
            name = e.name if len(e.name) <= 34 else e.name[:33].rstrip() + "…"
            return f"{'★ ' if e.active else ''}{name}  ·  Lv {e.level}"

        def _picked(self, build_id):
            if self._filling or not build_id or build_id == self.build_id:
                return
            self.open_build(build_id)

        def _library_changed(self, source=None):
            if source is not self:
                self.reload_library(select=self.build_id)

        # ---- import view (also the empty state)
        def _import_view(self):
            col = ui.vbox(14)
            ui.set_margins(col, 4, 6, 12, 6)
            self.empty_intro = ui.vbox(4)
            self.empty_intro.append(ui.label("No builds yet", "mt-h2"))
            self.empty_intro.append(ui.label(
                "Import a Path of Building 2 build - a link, a build code, an exported file or a public poe.ninja "
                "character - to see it here: equipment, statistics, passive tree, skills and PoB's configuration.",
                "mt-muted", wrap=True, max_chars=72))
            col.append(self.empty_intro)
            self.back_button = ui.button("Back to the build", self.show_build, icon_name="go-previous-symbolic", kind="flat")
            self.back_button.set_halign(Gtk.Align.START)
            col.append(self.back_button)

            self.paste_view, frame = _text_view(120)
            self.paste_view.get_buffer().connect("changed", lambda *_: self._paste_changed())
            self.hint = ui.label("", "mt-caption", wrap=True, max_chars=72)
            self.name_entry = Gtk.Entry(placeholder_text="Name in My Characters (optional)", hexpand=True)
            self.import_go = ui.button("Import", self.do_import, kind="primary", icon_name="document-save-symbolic")
            self.import_status = ui.label("", "mt-muted", wrap=True, max_chars=72)
            self.import_spinner = Gtk.Spinner()
            self.import_error = ui.Banner("", "error", action=ui.button("Retry", self.do_import, small=True))
            self.import_error.set_visible(False)
            actions = ui.hbox(8)
            actions.append(self.import_go)
            actions.append(ui.button("Paste clipboard", self.paste_clipboard, icon_name="edit-paste-symbolic"))
            actions.append(ui.button("From file…", self.import_file, icon_name="document-open-symbolic"))
            actions.append(ui.spacer())
            actions.append(self.import_spinner)
            col.append(ui.Card(frame, self.hint, self.name_entry, actions, self.import_status, self.import_error,
                               title="Import from Path of Building",
                               subtitle="pobb.in, poe.ninja (shared code or character), Maxroll, poe2db, Pastebin, a PoB code or XML"))

            # poe.ninja search
            self.account_entry = Gtk.Entry(placeholder_text="poe.ninja account (Name#1234)", hexpand=True)
            self.account_entry.connect("activate", lambda *_: self.search_ninja())
            row = ui.hbox(8)
            row.append(self.account_entry)
            row.append(ui.button("Search account", self.search_ninja, icon_name="system-search-symbolic"))

            def browse_character():
                from urllib.parse import urlencode
                from tools.stash import open_in_browser
                name = self.account_entry.get_text().strip()
                if not name:
                    ui.toast(self, "Enter a character name first.", "warning")
                    return
                query = urlencode({"q": f'site:poe.ninja/poe2/builds/ "{name}"'})
                open_in_browser(self, "https://duckduckgo.com/?" + query)
            row.append(ui.button("Find character on web", browse_character,
                                 tooltip="Find an indexed character by name, then paste the poe.ninja character URL above."))
            self.ninja_banner = ui.StaleBanner(on_refresh=self.search_ninja)
            self.ninja_banner.set_visible(False)
            self.ninja_table = ui.DataTable(
                [ui.Column("name", "Character", expand=True),
                 ui.Column("level", "Level", numeric=True, width=70),
                 ui.Column("class", "Class", width=150),
                 ui.Column("league", "League", width=150),
                 ui.Column("skills", "Skills", width=200)],
                on_activate=lambda r: self.import_character(r), empty_text="No public characters", min_height=180)
            self.ninja_states = ui.StateStack(self.ninja_table)
            self.ninja_states.show_empty("Find a public character",
                                         "poe.ninja lists characters of accounts with a public profile.",
                                         icon_name="system-search-symbolic")
            self.ninja_import = ui.button("Import selected character", lambda: self.import_character(self.ninja_table.selected))
            col.append(ui.Card(row, self.ninja_banner, self.ninja_states, self.ninja_import,
                               title="Search poe.ninja", subtitle="Double-click an account result to import it, or paste a character URL above."))

            ex_box = ui.vbox(6)
            for label, path in example_builds()[:4]:
                b = ui.button(label, lambda p=path, l=label: self.import_example(p, l), kind="flat")
                b.set_halign(Gtk.Align.START)
                ex_box.append(b)
            if ex_box.get_first_child() is not None:
                col.append(ui.Card(ui.label("Public builds bundled with the app for trying the tools offline. "
                                            "They are saved as \"Example: …\".", "mt-muted", wrap=True, max_chars=72), ex_box,
                                   title="Example builds", action=ui.badge("Bundled", "warning")))
            self._paste_changed()
            return ui.scrolled(col)

        def _paste_changed(self):
            text, ok = input_hint(_buffer_text(self.paste_view))
            self.hint.set_text(text)
            self.import_go.set_sensitive(ok)

        def show_import(self):
            self.main.set_visible_child_name("import")

        def show_build(self):
            if self.build_id is not None:
                self.main.set_visible_child_name("build")

        def paste_clipboard(self):
            _read_clipboard_async(self, lambda t: self.paste_view.get_buffer().set_text(t.strip()), kinds=("any",), label="text")

        def _set_importing(self, text: Optional[str]):
            busy = text is not None
            self.import_spinner.set_spinning(busy)
            self.import_go.set_sensitive(not busy)
            self.import_status.set_text(text or "")
            if busy:
                self.import_error.set_visible(False)

        def do_import(self, text: Optional[str] = None, name: Optional[str] = None):
            from core import pob
            text = text if isinstance(text, str) else _buffer_text(self.paste_view)
            name = name if name is not None else self.name_entry.get_text().strip()
            kind = pob.classify_input(text)
            link = pob.parse_build_link(text) if kind == "link" else None
            self.show_import()
            self._set_importing(f"Downloading from {link.label}…" if link else "Reading the build…")
            ui.run_async(lambda: pob.import_build(text), lambda imp: self._imported(imp, name), self._import_failed,
                         token=self.token.renew())

        def import_example(self, path: Path, label: str):
            try:
                text = path.read_text("utf-8")
            except OSError as exc:
                ui.toast(self, f"Example missing: {exc}", "error")
                return
            self.do_import(text, f"Example: {label}")

        def import_file(self):
            dialog = Gtk.FileDialog(title="Import a Path of Building export")
            filt = Gtk.FileFilter()
            filt.set_name("PoB code or XML")
            for pat in ("*.xml", "*.txt", "*.pob"):
                filt.add_pattern(pat)
            store = Gio_list(filt)
            if store is not None:
                dialog.set_filters(store)

            def done(dlg, result):
                try:
                    f = dlg.open_finish(result)
                except GLib.Error:
                    return
                path = f.get_path()
                if not path:
                    return
                try:
                    data = Path(path).read_text("utf-8", errors="replace")
                except OSError as exc:
                    ui.toast(self, f"Could not read {path}: {exc}", "error")
                    return
                self.do_import(data, Path(path).stem)
            root = self.get_root()
            dialog.open(root if isinstance(root, Gtk.Window) else None, None, done)

        def _imported(self, imp, name, league: str = ""):
            self._set_importing(None)
            if self.lib is None:
                self._import_failed(RuntimeError(self.lib_error or "build library unavailable"))
                return
            try:
                bid = self.lib.save(imp, name or None)
            except Exception as exc:
                self._import_failed(exc)
                return
            if league:
                self._kv_set(f"league.{bid}", league)
            self.paste_view.get_buffer().set_text("")
            self.name_entry.set_text("")
            msg = f"Imported {imp.snapshot.title}" + (f" - {imp.status_text()}" if imp.link else "")
            ui.toast(self, msg, "warning" if imp.stale else "success")
            for w in imp.snapshot.warnings[:2]:
                ui.toast(self, w, "warning")
            self.reload_library(select=bid)
            EVENTS.emit("library", self)

        def _import_failed(self, exc):
            self._set_importing(None)
            self.show_import()
            self.import_error.update(f"Import failed: {_error_message(exc)}", kind="error")
            self.import_error.set_visible(True)

        def _kv_get(self, key, default=None):
            try:
                return self.kv.get(key, default) if self.kv is not None else default
            except Exception:
                return default

        def _kv_set(self, key, value):
            try:
                if self.kv is not None:
                    self.kv.set(key, value)
            except Exception as exc:
                print(f"builds: could not save {key}: {exc}")

        # ---- poe.ninja
        def search_ninja(self, account: Optional[str] = None):
            from core import pob
            if isinstance(account, str):
                self.account_entry.set_text(account)
            account = self.account_entry.get_text().strip()
            self.show_import()
            if not account:
                self.account_entry.add_css_class("error")
                ui.toast(self, "Type an account name first (Name#1234)", "warning")
                return
            self.account_entry.remove_css_class("error")
            if not self.ninja_table.rows:
                self.ninja_states.show_loading("Asking poe.ninja…", pob.normalize_account(account))
            self.ninja_banner.set_busy(True)

            def work():
                result = pob.ninja_list_characters(account)
                try:                                   # poe.ninja lists a picture for each character's skills
                    from core import icons, net
                    if not net.is_offline() and not net.fixture_dirs():
                        pairs = [(url, (skill,)) for ch in result[0] for skill, url in ch.skill_icons.items()]
                        if pairs:
                            icons.default_store().remember_many(pairs)
                except Exception:
                    pass
                return result
            ui.run_async(work, self._ninja_loaded, self._ninja_failed, token=self.ninja_token.renew())

        def _ninja_loaded(self, result):
            chars, fetched_at, stale = result
            self.ninja_banner.set_busy(False)
            self.ninja_banner.set_visible(True)
            self.ninja_banner.set_state("cache" if stale else "live", fetched_at,
                                        error="poe.ninja did not answer" if stale else None)
            self.ninja_table.set_rows(character_rows(chars))
            if chars:
                self.ninja_states.show_content()
            else:
                self.ninja_states.show_empty("No public characters", "The profile exists but lists no characters.")

        def _ninja_failed(self, exc):
            self.ninja_banner.set_busy(False)
            if self.ninja_table.rows:
                self.ninja_banner.set_state("cache", self.ninja_banner.fetched_at, error=_error_message(exc))
            else:
                self.ninja_states.show_error("poe.ninja search failed", _error_message(exc), on_retry=self.search_ninja)

        def import_character(self, row):
            from core import pob
            if not row:
                ui.toast(self, "Select a character first", "warning")
                return
            ch = row["char"]
            self._set_importing(f"Downloading {ch.name} from poe.ninja…")
            ui.run_async(lambda: pob.ninja_character_build(ch.account, ch.name, ch.league_url),
                         lambda imp: self._imported(imp, ch.name, ch.league or ""), self._import_failed,
                         token=self.token.renew())

        # ---- builder page
        def _build_view(self):
            col = ui.vbox(16)
            ui.set_margins(col, 2, 14, 18, 6)

            # header: portrait, name, "Level N - Class Ascendancy - League", build actions
            head = ui.hbox(14)
            self.portrait_box = Gtk.Box()
            head.append(self.portrait_box)
            text = ui.vbox(2)
            text.set_valign(Gtk.Align.CENTER)
            text.set_hexpand(True)
            self.title = ui.label("", "bld-name", ellipsize=True)
            self.headline = ui.label("", "bld-headline", ellipsize=True)
            self.badges = ui.hbox(6)
            text.append(self.title)
            text.append(self.headline)
            text.append(self.badges)
            head.append(text)
            actions = ui.WrapBox(6, 6)
            actions.set_hexpand(False)
            actions.set_valign(Gtk.Align.CENTER)
            self.active_button = ui.button("Set active", self.set_active, icon_name="starred-symbolic", small=True,
                                           tooltip="Use this build in Compare Item and Quick Upgrade")
            self.copy_button = ui.CopyButton(lambda: self.lib.code(self.build_id) if self.lib and self.build_id else "",
                                             "Copy PoB code", small=True,
                                             tooltip="Paste into Path of Building 2: Import / Export Build")
            self.reimport_button = ui.button("Re-import", self.reimport, icon_name="view-refresh-symbolic", small=True,
                                             tooltip="Download the build again from its link")
            self.undo_button = ui.button("Undo", self.undo, icon_name="edit-undo-symbolic", small=True,
                                         tooltip="Drop the newest revision (an inserted item or a re-import)")
            for widget in (self.active_button, self.copy_button,
                           ui.button("Rename", self.rename, icon_name="document-edit-symbolic", small=True),
                           self.reimport_button, self.undo_button,
                           ui.button("Delete", self.delete, kind="danger", icon_name="user-trash-symbolic", small=True)):
                actions.append(widget)
            head.append(actions)
            col.append(head)

            # toolbar: My Characters picker and the import entries
            bar = ui.hbox(8)
            self.picker = ui.dropdown([(0, "No builds imported")], 0, self._picked, width=250)
            self.picker.set_tooltip_text("My Characters: imported builds, the active one first")
            bar.append(self.picker)
            self.source_label = ui.label("", "mt-caption mt-muted", ellipsize=True)
            self.source_label.set_hexpand(True)
            bar.append(self.source_label)
            self.quick_account = Gtk.Entry(placeholder_text="poe.ninja account (Name#1234)")
            self.quick_account.set_size_request(210, -1)
            self.quick_account.connect("activate", lambda *_: self.search_ninja(self.quick_account.get_text()))
            bar.append(self.quick_account)
            bar.append(ui.icon_button("system-search-symbolic", lambda: self.search_ninja(self.quick_account.get_text()),
                                      "Search this account's public characters on poe.ninja", kind="default"))
            bar.append(ui.button("Import PoB", self.show_import, kind="primary",
                                 tooltip="Import a Path of Building link, code or XML"))
            bar.append(ui.button("Import file…", self.import_file, tooltip="Import a saved PoB code or XML file"))
            col.append(bar)

            self.edited_banner = ui.Banner("Items were inserted by OpenExile - the statistics saved with the build "
                                           "predate them. Recalculate with the PoB engine for current numbers.", "warning")
            self.warning_banner = ui.Banner("", "warning")
            col.append(self.edited_banner)
            col.append(self.warning_banner)

            # three columns
            overview = ui.hbox(20)
            left, self.more_box = _column("More stats")
            buttons = ui.WrapBox(6, 6)
            buttons.set_margin_top(4)
            buttons.set_margin_bottom(6)
            self.mods_count = ui.label("", "mt-caption mt-dim")
            mods_button = Gtk.Button()
            mods_content = ui.hbox(6)
            mods_content.append(Gtk.Label(label="All modifiers"))
            mods_content.append(self.mods_count)
            mods_button.set_child(mods_content)
            mods_button.add_css_class("small")
            mods_button.set_tooltip_text("Every modifier line on the gear, jewels and allocated passives")
            mods_button.connect("clicked", lambda *_: self.show_modifiers())
            buttons.append(ui.button("Calculations", self.show_calculations, small=True,
                                     tooltip="Every statistic Path of Building reports for this build"))
            buttons.append(mods_button)
            self.configure_button = ui.button("Configure", self.show_configure, small=True,
                                              tooltip="Path of Building's calculation options (enemy, combat conditions, ...)")
            buttons.append(self.configure_button)
            self.more_box.append(buttons)
            self.more_rows = ui.vbox(0)
            self.more_box.append(self.more_rows)

            centre, self.equip_box = _column("Equipment")
            centre.set_hexpand(False)
            self.set_dd = ui.dropdown([(0, "Item set")], 0, self._item_set_changed, width=180)
            self.weapon_seg = ui.SegmentedControl([(1, "I"), (2, "II")], 0, self._weapon_set_changed)
            self.weapon_seg.set_tooltip_text("Weapon set I / II")
            sets_row = ui.hbox(8)
            sets_row.set_halign(Gtk.Align.CENTER)
            sets_row.set_margin_top(4)
            sets_row.append(self.weapon_seg)
            sets_row.append(self.set_dd)
            self.sets_row = sets_row
            self.equip_box.append(sets_row)
            self.doll = Gtk.Grid(column_spacing=DOLL_GAP, row_spacing=DOLL_GAP)
            self.doll.set_halign(Gtk.Align.CENTER)
            self.doll.set_margin_top(8)
            self.equip_box.append(self.doll)
            self.consumables = ui.hbox(DOLL_GAP + 2)
            self.consumables.set_halign(Gtk.Align.CENTER)
            self.consumables.set_margin_top(8)
            self.equip_box.append(self.consumables)
            self.jewel_title = ui.label("", "mt-kicker")
            self.jewel_title.set_margin_top(10)
            self.equip_box.append(self.jewel_title)
            self.jewel_row = ui.WrapBox(DOLL_GAP + 2, DOLL_GAP + 2)
            self.jewel_row.set_margin_top(4)
            self.equip_box.append(self.jewel_row)

            right, self.stats_rows = _column("Stats")
            left.set_hexpand(True)
            right.set_hexpand(True)
            group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
            group.add_widget(left)
            group.add_widget(right)
            self._column_group = group
            overview.append(left)
            overview.append(centre)
            overview.append(right)
            col.append(overview)

            # where the numbers come from, and the engine
            calc = ui.hbox(10)
            self.calc_pill = ui.status_pill("", "neutral")
            self.calc_note = ui.label("", "mt-caption mt-muted", ellipsize=True)
            self.calc_note.set_hexpand(True)
            self.calc_spinner = Gtk.Spinner()
            self.recalc_button = ui.button("Recalculate with PoB engine", self._recalc_clicked, small=True,
                                           icon_name="system-run-symbolic")
            calc.append(self.calc_pill)
            calc.append(self.calc_note)
            calc.append(self.calc_spinner)
            calc.append(self.recalc_button)
            col.append(calc)

            # passive tree strip
            self.spec_dd = ui.dropdown([(1, "Passive tree")], 0, self._spec_changed, width=240)
            self.planner_button = ui.button("Open in Build Planner", self.open_planner, small=True,
                                            icon_name="go-next-symbolic",
                                            tooltip="Load this build's tree into the Build Planner to edit it")
            tree_tools = ui.hbox(8)
            tree_tools.append(self.spec_dd)
            tree_tools.append(self.planner_button)
            col.append(_section_title("Passive tree", tree_tools))
            self.tree_box = ui.vbox(6)
            col.append(self.tree_box)

            self.skills_meta = ui.label("", "mt-caption mt-muted")
            col.append(_section_title("Skills", self.skills_meta))
            self.skills_box = CardGrid(SKILL_CARD_WIDTH, 5, 8)
            col.append(self.skills_box)

            self.cards_title = _section_title("Ascendancy & keystones")
            col.append(self.cards_title)
            self.cards_box = CardGrid(SKILL_CARD_WIDTH, 5, 8)
            col.append(self.cards_box)
            self.cards_note = ui.label("", "mt-caption mt-muted", wrap=True)
            col.append(self.cards_note)

            col.append(_section_title("Notes"))
            self.notes_label = ui.label("", "mt-muted", wrap=True, selectable=True)
            self.notes_label.set_width_chars(20)
            self.notes_label.set_valign(Gtk.Align.START)
            notes = ui.scrolled(self.notes_label, max_height=260, css="mt-well")
            col.append(notes)
            return col

        # ---- opening a build
        def open_build(self, build_id):
            if build_id is None or self.lib is None:
                return
            entry = self.lib.entry(build_id)
            if entry is None:
                return
            changed = build_id != self.build_id
            self.build_id, self.entry = build_id, entry
            if changed:
                self.selection = {"equipment": None, "spec": None, "config": None}
                self.overrides = {}
                self.weapon_set = None
            self.main.set_visible_child_name("build")
            self._cancel_calc()
            self.build_states.show_loading("Opening build…", entry.name)
            code = self.lib.code(build_id)
            self.original_text = self.lib.original_text(build_id)
            self.league = self._kv_get(f"league.{build_id}", "") or ""

            sel, overrides = dict(self.selection), dict(self.overrides)

            def work():
                from core import pob
                return self._prepare(pob.decode_build_code(code), sel, overrides)
            ui.run_async(work, self._opened, lambda e: self.build_states.show_error(
                "Could not open this build", _error_message(e), on_retry=lambda: self.open_build(build_id)),
                token=self.token.renew())

        def _prepare(self, base_xml: str, sel: dict, overrides: dict) -> dict:
            """Worker: the working copy (selected sets, session config changes) and everything the page
            shows that takes parsing or file reads."""
            from core import pob
            xml = base_xml
            if any(v is not None for v in sel.values()):
                xml = pob.calculation_xml(xml, equipment=sel["equipment"], spec=sel["spec"], configuration=sel["config"])
            snap = pob.parse_build_xml(xml)
            base_inputs = snap.config
            if overrides:
                xml = pob.apply_config_inputs(xml, overrides)
                snap = pob.parse_build_xml(xml)
            tree = self.tree or _tree()
            if tree is not None:
                try:                                   # warm the caches the tree strip draws from
                    from tools import trees as trees_tool
                    trees_tool.edge_geometry(tree)
                    trees_tool.load_sprite_sheet(tree)
                except Exception:
                    pass
            passives = passive_summary(snap, tree)
            options, note = (self.config_options, self.config_note) if self.config_options else load_config_options()
            return {"base_xml": base_xml, "xml": xml, "snapshot": snap, "base_inputs": base_inputs, "tree": tree,
                    "passives": passives, "skills": skill_views(snap, tree),
                    "mods": modifier_rows(snap, passives.allocation), "options": options, "options_note": note,
                    "stat_meta": self.stat_meta or display_stat_meta(), "selection": sel, "overrides": overrides}

        @property
        def modified(self) -> bool:
            """The page shows other sets or options than the ones the build's saved statistics describe."""
            return bool(self.overrides) or any(v is not None for v in self.selection.values())

        def _opened(self, data: dict):
            self.base_xml, self.xml, self.snapshot = data["base_xml"], data["xml"], data["snapshot"]
            self.base_inputs, self.tree = data["base_inputs"], data["tree"]
            self.passives, self.skills, self.mods = data["passives"], data["skills"], data["mods"]
            self.config_options, self.config_note, self.stat_meta = data["options"], data["options_note"], data["stat_meta"]
            self.calc_result = None
            self._render_header()
            self._render_equipment()
            self._render_tree()
            self._render_cards()
            self.notes_label.set_text(clean_notes(self.snapshot.notes) or "This build has no notes.")
            self.mods_count.set_text(str(len(self.mods)))
            self.build_states.show_content()
            if self.modified:
                self._show_stats(self.snapshot.player_stats, stale=True)
                self.recalculate(auto=True)
            else:
                self._show_stats(self.snapshot.player_stats)
            if self._reopen_configure:
                self._reopen_configure = False
                self.show_configure()

        def _reload_working(self):
            """A set or option changed: rebuild the working copy and everything derived from it."""
            if self.base_xml is None:
                return
            self._cancel_calc()
            base, sel, overrides = self.base_xml, dict(self.selection), dict(self.overrides)
            ui.run_async(lambda: self._prepare(base, sel, overrides), self._opened,
                         lambda e: ui.toast(self, f"Could not apply the change: {_error_message(e)}", "error"),
                         token=self.token.renew())

        # ---- header
        def _render_header(self):
            e, snap = self.entry, self.snapshot
            ui.clear(self.portrait_box)
            self.portrait_box.append(_portrait(snap.class_name))
            self.title.set_text(e.name)
            self.title.set_tooltip_text(e.name)
            self.headline.set_text(build_headline(snap, self.league))
            ui.clear(self.badges)
            if e.active:
                self.badges.append(ui.badge("Active build", "accent", tooltip="Used by Compare Item and Quick Upgrade"))
            if e.name.startswith("Example:"):
                self.badges.append(ui.badge("Bundled example", "warning"))
            if e.revisions > 1:
                self.badges.append(ui.badge(f"{e.revisions} revisions", "neutral"))
            if snap.target_version:
                self.badges.append(ui.badge(f"PoB target {snap.target_version}", "plain"))
            self.source_label.set_text(source_status(e))
            self.source_label.set_tooltip_text(source_status(e))
            self.reimport_button.set_visible(reimport_source(e, self.original_text) is not None)
            self.active_button.set_visible(not e.active)
            self.undo_button.set_visible(e.revisions > 1)
            self.edited_banner.set_visible(snap.edited_by_multitool)
            self.warning_banner.set_visible(bool(snap.warnings))
            if snap.warnings:
                self.warning_banner.update(snap.warnings[0], "; ".join(snap.warnings[1:4]) or "", "warning")

        # ---- statistics
        def _show_stats(self, stats, result=None, *, stale: bool = False, error: Optional[str] = None):
            self.stats = dict(stats or {})
            ui.clear(self.stats_rows)
            for line in overview_stats(self.stats):
                self.stats_rows.append(_stat_line_row(line))
            ui.clear(self.more_rows)
            more = more_stats(self.stats)
            for line in more:
                self.more_rows.append(_stat_line_row(line))
            if not more:
                self.more_rows.append(ui.label("The build carries no further statistics.", "mt-muted", wrap=True))
            for box in (self.stats_rows, self.more_rows):
                box.set_opacity(0.55 if stale else 1.0)
            for view in self.skills:
                if view.main:
                    view.value, view.value_tooltip = main_skill_value(self.stats)
                    break
            self._render_skills()
            changed = len(self.overrides)
            if result is not None and result.mode == "engine":
                text = result.mode_label
                if changed:
                    text += f" · {changed} configuration change{'s' if changed != 1 else ''} applied"
                self.calc_pill.set_status("Recalculated", "success")
            elif stale:
                text = ("These numbers were saved with the build for its own sets and options; they do not reflect "
                        "the selection on this page until Path of Building recalculates.")
                self.calc_pill.set_status("Saved statistics", "warning")
            else:
                text = "Saved by Path of Building when the build was exported (not recalculated here)."
                if not self.stats:
                    text = "The build carries no saved statistics. Recalculate with the PoB engine."
                self.calc_pill.set_status("Saved statistics", "neutral")
            if error:
                text = f"{error} {text}"
                self.calc_pill.set_status("Saved statistics", "warning")
            self.calc_note.set_text(text)
            self.calc_note.set_tooltip_text(text)

        def _set_calc_busy(self, busy: bool):
            self.calc_busy = busy
            self.calc_spinner.set_spinning(busy)
            child = self.recalc_button.get_child()
            label = child.get_last_child() if isinstance(child, Gtk.Box) else None
            if isinstance(label, Gtk.Label):
                label.set_text("Cancel" if busy else "Recalculate with PoB engine")
            if busy:
                self.calc_pill.set_status("Recalculating…", "info")
                self.calc_note.set_text("Path of Building 2 is recalculating this build (headless)…")

        def _cancel_calc(self):
            self.calc_token.cancel()
            if self.calc_cancel is not None:
                self.calc_cancel.set()
            if self.calc_busy:
                self._set_calc_busy(False)

        def _recalc_clicked(self):
            if self.calc_busy:
                self._cancel_calc()
                self._show_stats(self.snapshot.player_stats if self.calc_result is None else self.stats,
                                 self.calc_result, stale=self.modified and self.calc_result is None)
            else:
                self.recalculate()

        def recalculate(self, auto: bool = False):
            from core import pob
            if self.snapshot is None:
                return
            self._cancel_calc()
            self.calc_cancel = threading.Event()
            cancel, snap, xml = self.calc_cancel, self.snapshot, self.xml
            self._set_calc_busy(True)

            def done(res):
                self._set_calc_busy(False)
                if res.mode == "engine" and res.ok:
                    self.calc_result = res
                    self._show_stats(res.base, res)
                    return
                if res.error == "cancelled":
                    return
                reason = res.engine_error or res.error or "the PoB engine did not return a result"
                self.calc_result = None
                self._show_stats(snap.player_stats, None, stale=self.modified,
                                 error=f"Not recalculated ({reason}).")
                if not auto:
                    ui.toast(self, f"Path of Building could not recalculate: {reason}", "warning")

            def failed(exc):
                self._set_calc_busy(False)
                self.calc_result = None
                self._show_stats(snap.player_stats, None, stale=self.modified,
                                 error=f"Not recalculated ({_error_message(exc)}).")
            ui.run_async(lambda: pob.calculate(snap, [], xml=xml, cancel=cancel, extra_stats=ENGINE_EXTRA_STATS),
                         done, failed, token=self.calc_token.renew())

        # ---- equipment
        def _render_equipment(self):
            snap = self.snapshot
            self._close_popover()
            sets = snap.item_sets
            self._filling = True
            try:
                self.set_dd.set_options([(s.id, s.title or f"Item set {s.id}") for s in sets] or [(0, "Default items")],
                                        snap.active_item_set_id or (sets[0].id if sets else 0))
            finally:
                self._filling = False
            self.set_dd.set_visible(len(sets) > 1)
            try:
                ws = snap.weapon_sets()
            except Exception:
                ws = {}
            has_second = any(v for v in (ws.get(2) or {}).values())
            self.weapon_seg.set_visible(has_second)
            self.sets_row.set_visible(has_second or len(sets) > 1)
            if has_second:
                self._filling = True
                self.weapon_seg.set_value(self.weapon_set or snap.weapon_set)
                self._filling = False
            views = slot_views(snap, None, self.weapon_set)
            ui.clear(self.doll)
            ui.clear(self.consumables)
            self.slot_cells = {}
            for slot, c, r, w, h in PAPERDOLL:
                cell = SlotCell(views[slot], w * DOLL_UNIT + (w - 1) * DOLL_GAP, h * DOLL_UNIT + (h - 1) * DOLL_GAP,
                                self.pick_slot)
                self.doll.attach(cell, c, r, w, h)
                self.slot_cells[slot] = cell
            for slot in CONSUMABLE_ROW:
                flask = slot.startswith("Flask")
                cell = SlotCell(views[slot], DOLL_UNIT, DOLL_UNIT * 2 + DOLL_GAP if flask else DOLL_UNIT, self.pick_slot)
                self.consumables.append(cell)
                self.slot_cells[slot] = cell
            self.jewel_row.clear()
            try:
                jewels = list(snap.jewels().values())
            except Exception:
                jewels = []
            self.jewel_title.set_text(f"Jewels ({len(jewels)})")
            self.jewel_title.set_visible(bool(jewels))
            self.jewel_row.set_visible(bool(jewels))
            for index, item in enumerate(jewels, 1):
                rare_like = item.rarity in ("RARE", "UNIQUE", "RELIC")
                view = SlotView(f"Jewel {index}", item, item.name or item.base,
                                item.base if rare_like and item.base != item.name else "",
                                RARITY_CSS.get(item.rarity, "normal"), len(item.lines))
                self.jewel_row.append(SlotCell(view, DOLL_UNIT - 6, DOLL_UNIT - 6, self.pick_slot, label="Jewel"))

        def _item_set_changed(self, value):
            if self._filling or self.snapshot is None or not value or value == self.snapshot.active_item_set_id:
                return
            stored = self._stored_active("Items", "activeItemSet")
            self.selection["equipment"] = None if str(value) == stored else value
            self.weapon_set = None
            self._reload_working()

        def _stored_active(self, section: str, attr: str) -> Optional[str]:
            m = re.search(rf"<{section}\b[^>]*\b{attr}=\"([^\"]*)\"", self.base_xml or "")
            return m.group(1) if m else None

        def _weapon_set_changed(self, value):
            if self._filling or self.snapshot is None:
                return
            self.weapon_set = value
            self._render_equipment()

        def _close_popover(self):
            pop, self._popover = self._popover, None
            if pop is not None:
                pop.popdown()
                if pop.get_parent() is not None:
                    pop.unparent()

        def pick_slot(self, cell: SlotCell):
            """Open the item card with the slot's actions next to the clicked slot."""
            self._close_popover()
            view = cell.view
            box = ui.vbox(8, margin=6)
            box.append(ui.label(view.slot, "mt-h3"))
            if view.empty:
                box.append(ui.label("Nothing equipped in this slot.", "mt-muted"))
            else:
                box.append(ui.ItemCard(card_item(view.item), width=320))
            if view.slot in GEAR_SLOTS + CONSUMABLE_SLOTS:
                row = ui.hbox(6)
                row.append(ui.button("Quick Upgrade", lambda: (self._close_popover(), send_to_upgrade(self.ctx, view.slot)),
                                     icon_name="go-up-symbolic", small=True))
                row.append(ui.button("Compare a copied item", lambda: (self._close_popover(), self._compare_slot(view.slot)),
                                     icon_name="object-flip-horizontal-symbolic", small=True))
                box.append(row)
            pop = Gtk.Popover()
            pop.set_child(ui.scrolled(box, max_height=560, hexpand=False))
            pop.set_parent(cell)
            pop.set_position(Gtk.PositionType.RIGHT)
            cell.set_selected(True)

            def closed(p):
                cell.set_selected(False)
                if self._popover is p:
                    self._popover = None

                def drop():
                    if p.get_parent() is not None:
                        p.unparent()
                    return False
                GLib.idle_add(drop)
            pop.connect("closed", closed)
            self._popover = pop
            pop.popup()

        def _compare_slot(self, slot: str):
            pages = list(_PAGES["Compare Item"])
            for p in pages:
                p.preset_slot(slot)
            if not pages:
                _PENDING["compare_slot"] = slot
            self.ctx.open_tool("Compare Item")

        # ---- passive tree strip
        def _render_tree(self):
            ui.clear(self.tree_box)
            snap, s = self.snapshot, self.passives
            specs = snap.specs
            self._filling = True
            try:
                self.spec_dd.set_options(
                    [(i, self._spec_label(sp, i)) for i, sp in enumerate(specs, 1)] or [(1, "Passive tree")],
                    snap.active_spec_index + 1)
            finally:
                self._filling = False
            self.spec_dd.set_visible(len(specs) > 1)
            alloc = s.allocation
            self.planner_button.set_sensitive(alloc is not None)
            if self.tree is None or alloc is None:
                self.tree_box.append(ui.Banner("Passive tree data is unavailable - the tree cannot be drawn. "
                                               f"The build allocates {s.total} passives.", "warning"))
                return
            from tools import trees as trees_tool
            caption = (f"Read-only · drag to pan · Ctrl + scroll to zoom · hover a passive for its text · tree data: "
                       f"offline snapshot, patch {s.tree_label}"
                       + (f" (build made for {s.tree_version.replace('_', '.')})" if s.tree_version else ""))
            hover = ui.label(caption, "mt-caption mt-muted", ellipsize=True)

            def hovered(node):
                if node is None:
                    hover.set_text(caption)
                    return
                try:
                    node = alloc.node(node.id)
                except Exception:
                    pass
                state = "allocated" if node.id in alloc.nodes else "not allocated"
                hover.set_text(f"{node.name} ({state})" + (": " + "; ".join(node.stats) if node.stats else ""))

            canvas = trees_tool.TreeCanvas(self.tree, alloc, on_hover=hovered,
                                           visible=trees_tool.visible_nodes(self.tree, alloc.ascendancy_name),
                                           interactive=False, zoom_needs_ctrl=True)
            canvas.set_size_request(-1, 320)
            spent = [n for n in alloc.nodes if n in self.tree and not self.tree.nodes[n].ascendancy
                     and self.tree.nodes[n].type != "ascendancy_start"]
            if len(spent) > 1:
                canvas.fit(spent)
            panel = ui.vbox(6, css="bld-points")
            panel.set_halign(Gtk.Align.START)
            panel.set_valign(Gtk.Align.START)
            ui.set_margins(panel, 10)
            panel.append(ui.kicker("Passive points"))
            grid = Gtk.Grid(column_spacing=10, row_spacing=5)
            for row, bar in enumerate(s.points):
                name = Gtk.Label(xalign=0, use_markup=True, label=_span(bar.label, POINT_COLOURS.get(bar.key, "")))
                grid.attach(name, 0, row, 1, 1)
                progress = Gtk.ProgressBar(fraction=bar.fraction)
                progress.set_size_request(80, -1)
                progress.set_valign(Gtk.Align.CENTER)
                grid.attach(progress, 1, row, 1, 1)
                value = ui.label(bar.text, "mt-numeric" + (" mt-down" if bar.over else ""), xalign=1.0)
                if bar.over:
                    value.set_tooltip_text(f"More than a level {snap.level} character has ({bar.limit}).")
                grid.attach(value, 2, row, 1, 1)
            panel.append(grid)
            panel.append(ui.label(f"{len(s.keystones)} keystones · {len(s.notables)} notables · {s.jewels} jewels",
                                  "mt-caption mt-muted"))
            canvas.add_overlay(panel)
            frame = ui.vbox(0, css="mt-well bld-tree")
            frame.set_overflow(Gtk.Overflow.HIDDEN)
            frame.append(canvas)
            self.tree_box.append(frame)
            self.tree_box.append(hover)
            if s.unknown:
                self.tree_box.append(ui.Banner(
                    f"{s.unknown} allocated node(s) are not in the bundled tree (patch {s.tree_label}); the build uses "
                    f"tree {s.tree_version or '?'}. They are not drawn.", "warning"))

        @staticmethod
        def _spec_label(spec, index: int) -> str:
            title = spec.title or f"Tree {index}"
            title = title if len(title) <= 30 else title[:29].rstrip() + "…"
            return f"{title} · {(spec.tree_version or '?').replace('_', '.')}"

        def _spec_changed(self, value):
            if self._filling or self.snapshot is None or not value or value == self.snapshot.active_spec_index + 1:
                return
            stored = self._stored_active("Tree", "activeSpec") or "1"
            self.selection["spec"] = None if str(value) == stored else value
            self._reload_working()

        def open_planner(self):
            alloc = self.passives.allocation
            if alloc is None:
                return
            try:
                from tools import trees as trees_tool
                trees_tool.plan_allocation(self.ctx, alloc.to_dict(), self.entry.name if self.entry else "the build")
            except Exception as exc:
                ui.toast(self, f"Could not open the Build Planner: {_error_message(exc)}", "error")

        # ---- skills
        def _render_skills(self):
            self.skills_box.clear()
            groups = self.skills
            stats = self.stats
            bits = [f"{name} {stats[key]:,.0f}" for key, name in (("Str", "STR"), ("Dex", "DEX"), ("Int", "INT"))
                    if isinstance(stats.get(key), (int, float))]
            count = len(groups)
            bits.append(f"{count} skill{'s' if count != 1 else ''}")
            self.skills_meta.set_text("   ".join(bits))
            if not groups:
                self.skills_box.append(ui.label("This build has no socket groups.", "mt-muted"))
                return
            for g in groups:
                self.skills_box.append(self._skill_card(g))

        def _skill_card(self, g: SkillView) -> Gtk.Widget:
            card = ui.vbox(5, css="bld-skill")
            lead = g.lead
            top = ui.hbox(8)
            top.append(ui.ItemIcon(lead.name if lead else g.name, 34, letter=(g.name or "?")[:1].upper(),
                                   color=lead.colour_hex if lead else GEM_COLOURS["w"]))
            text = ui.vbox(0)
            text.set_hexpand(True)
            head = ui.hbox(6)
            name = ui.label(g.name, "bld-skill-name", ellipsize=True)
            name.set_width_chars(6)
            name.set_max_width_chars(10)
            name.set_hexpand(True)
            head.append(name)
            if g.main:
                card.add_css_class("main")
                head.append(ui.label("★", "mt-gold", tooltip="Main skill: its DPS is the one Path of Building "
                                                                "saved with the build"))
            elif not g.enabled:
                head.append(ui.badge("Off", "neutral", tooltip="Disabled in this build"))
            text.append(head)
            second = ui.hbox(6)
            detail = ui.label(g.detail or ("Support only" if not g.actives else ""), "bld-skill-detail", ellipsize=True)
            detail.set_max_width_chars(12)
            detail.set_hexpand(True)
            detail.set_tooltip_text(g.detail)
            second.append(detail)
            if g.value:
                second.append(ui.label(g.value, "bld-skill-value mt-numeric", xalign=1.0, tooltip=g.value_tooltip))
            text.append(second)
            top.append(text)
            card.append(top)
            others = [x for x in g.gems if x is not lead]
            if others:
                gems = ui.hbox(4)
                gems.set_margin_start(42)
                for gem in others[:5]:
                    icon = ui.ItemIcon(gem.name, 22, letter=gem.name[:1].upper(), color=gem.colour_hex, tooltip=gem.tooltip)
                    if not gem.enabled:
                        icon.set_opacity(0.4)
                    gems.append(icon)
                if len(others) > 5:
                    gems.append(ui.label(f"+{len(others) - 5}", "mt-caption mt-dim",
                                         tooltip="\n".join(x.name for x in others[5:])))
                card.append(gems)
            if g.source:
                source = ui.label(g.source, "bld-skill-detail", ellipsize=True, tooltip=g.source)
                source.set_max_width_chars(18)
                source.set_margin_start(42)
                card.append(source)
            tip = [g.name + (" (main skill)" if g.main else "")]
            if g.slot:
                tip.append(f"Socketed in: {g.slot}")
            if g.full_dps:
                tip.append("Included in Full DPS")
            if not g.enabled:
                tip.append("Disabled in this build")
            name.set_tooltip_text("\n".join(tip))
            if not g.enabled:
                card.set_opacity(0.55)
            return card

        # ---- ascendancy & keystones
        def _render_cards(self):
            self.cards_box.clear()
            s = self.passives
            for c in s.cards:
                card = ui.hbox(10, css="bld-skill")
                card.append(_node_sprite(self.tree, c.node_id, 38, c.name[:1].upper()))
                text = ui.vbox(2)
                text.set_hexpand(True)
                name = ui.label(c.name, "bld-skill-name", ellipsize=True, tooltip=c.name)
                name.set_width_chars(6)
                name.set_max_width_chars(12)
                text.append(name)
                text.append(ui.label(c.kind, "bld-skill-detail"))
                body = ui.label("\n".join(c.stats) or "No description in the tree data.",
                                "bld-mod" if c.stats else "bld-skill-detail", wrap=True, ellipsize=True)
                body.set_lines(5)
                body.set_width_chars(8)
                body.set_max_width_chars(20)
                body.set_tooltip_text("\n".join(c.stats))
                text.append(body)
                card.append(text)
                self.cards_box.append(card)
            self.cards_box.set_visible(bool(s.cards))
            if self.tree is None:
                self.cards_note.set_text("Passive tree data is unavailable - node names cannot be shown.")
            elif not s.cards:
                self.cards_note.set_text("No keystones or ascendancy notables allocated.")
            else:
                self.cards_note.set_text(f"Names and descriptions from the bundled tree, patch {s.tree_label}.")

        # ---- Calculations window
        def show_calculations(self):
            if self.snapshot is None:
                return
            win, body, _head = _modal(self, "Calculations", 900, 640)
            result = self.calc_result
            meta = list(self.stat_meta or [])               # PoB's own list (labels, formats, pc / mod flags)
            if result is not None and result.mode == "engine":
                known = {m.get("stat") for m in meta}
                meta += [m for m in result.meta() if m.get("stat") not in known]
            note = self.calc_note.get_text()
            banner = ui.Banner(note, "success" if result is not None else ("warning" if self.modified else "info"))
            banner.set_action(ui.button("Recalculate with PoB engine", lambda: (win.close(), self.recalculate()), small=True))
            body.append(banner)
            sections = calculation_sections(self.stats, meta)
            if not sections:
                body.append(ui.empty_view("No statistics", "The build carries no saved statistics. "
                                          "Recalculate with the PoB engine."))
            else:
                columns = ui.hbox(14)
                columns.set_homogeneous(True)
                boxes = [ui.vbox(12), ui.vbox(12)]
                heights = [0, 0]
                for title, rows in sections:
                    target = heights.index(min(heights))
                    boxes[target].append(ui.Card(ui.KeyValueGrid(rows), title=f"{title} ({len(rows)})"))
                    heights[target] += len(rows) + 3
                if result is None and self.snapshot.minion_stats:
                    rows = calculation_sections(self.snapshot.minion_stats, meta)
                    flat = [r for _t, rr in rows for r in rr]
                    if flat:
                        boxes[heights.index(min(heights))].append(
                            ui.Card(ui.KeyValueGrid(flat), title=f"Minion, saved with the build ({len(flat)})"))
                for b in boxes:
                    b.set_valign(Gtk.Align.START)
                    columns.append(b)
                body.append(ui.scrolled(columns))
            body.append(ui.caption("Every value Path of Building reports for this build; zero values are left out. "
                                   "Labels come from PoB's own sidebar list."))
            win.present()
            self._calc_window = win
            return win

        # ---- All modifiers window
        def show_modifiers(self):
            if self.snapshot is None:
                return
            win, body, _head = _modal(self, "All modifiers", 760, 640)
            rows_all = modifier_rows(self.snapshot, self.passives.allocation, None, self.weapon_set)
            count = ui.label("", "mt-caption mt-muted")
            listing = ui.vbox(4)

            def fill(query: str = ""):
                ui.clear(listing)
                rows = filter_modifiers(rows_all, query)
                count.set_text(f"{len(rows)} of {len(rows_all)} lines")
                source = None
                for row in rows[:600]:
                    if row.source != source:
                        source = row.source
                        title = ui.label(source, "mt-h3", ellipsize=True)
                        title.set_margin_top(8)
                        listing.append(title)
                    line = ui.hbox(8)
                    text = ui.label(row.text, "bld-mod" if row.kind not in ("implicit", "rune", "enchant") else "mt-muted",
                                    wrap=True)
                    text.set_hexpand(True)
                    line.append(text)
                    if row.count > 1:
                        line.append(ui.label(f"×{row.count}", "mt-caption mt-dim", tooltip=f"From {row.count} passives"))
                    elif row.kind not in ("explicit", "passive"):
                        line.append(ui.label(row.kind, "mt-caption mt-dim"))
                    listing.append(line)
                if len(rows) > 600:
                    listing.append(ui.caption(f"{len(rows) - 600} more lines - narrow the search."))
                if not rows:
                    listing.append(ui.label("No modifier matches the search.", "mt-muted"))
            top = ui.hbox(10)
            search = ui.search_entry("Search modifiers (text or source)", fill, width=320)
            top.append(search)
            top.append(ui.spacer())
            top.append(count)
            body.append(top)
            body.append(ui.scrolled(listing))
            body.append(ui.caption("Lines as written on the equipped items, socketed jewels and allocated passives "
                                   "(identical passive lines are added up). They are listed, not evaluated: "
                                   "the totals are in Calculations."))
            fill("")
            win.present()
            self._mods_window = win
            return win

        # ---- Configure window
        def show_configure(self):
            if self.snapshot is None:
                return
            snap = self.snapshot
            options = self.config_options
            win, body, _head = _modal(self, "Configure", 940, 660)
            inputs = snap.config
            placeholders = snap.active_config.placeholders if snap.active_config else {}
            rows = config_rows(options, inputs, placeholders, [g.name for v in self.skills for g in v.gems])
            undefined = config_undefined_inputs(options, inputs)
            controls: dict[str, dict] = {}
            state = {"all": False, "query": ""}
            changed_label = ui.label("", "mt-caption")

            def current(var: str):
                c = controls[var]
                raw = c["get"]()
                return config_coerce(c["option"], raw) if c["option"] is not None else c["coerce"](raw)

            def mark(var: str):
                c = controls[var]
                try:
                    value = current(var)
                    c["error"] = None
                except ValueError as exc:
                    value, c["error"] = None, str(exc)
                opt = c["option"]
                c["changed"] = config_value_changed(opt, value) if opt is not None else value != c["initial"]
                (c["mark"].add_css_class if c["changed"] else c["mark"].remove_css_class)("bld-cfg-changed")
                entry = c.get("entry")
                if entry is not None:
                    (entry.add_css_class if c["error"] else entry.remove_css_class)("error")

            def count_changed():
                total = sum(1 for x in controls.values() if x.get("changed") and x["option"] is not None)
                changed_label.set_text(f"{total} option{'s' if total != 1 else ''} changed from PoB's default")

            def refresh(var: str):
                mark(var)
                count_changed()

            def wrap_check(check: Gtk.CheckButton):
                child = check.get_last_child()
                if isinstance(child, Gtk.Label):
                    child.set_wrap(True)
                    child.set_xalign(0.0)

            def make_row(row: ConfigRow) -> Gtk.Widget:
                opt = row.option
                tip = opt.tooltip or None
                if opt.type == "check":
                    check = Gtk.CheckButton(label=opt.label)
                    check.set_active(bool(row.value) if row.value is not None else bool(opt.default))
                    wrap_check(check)
                    if tip:
                        check.set_tooltip_text(tip)
                    controls[opt.var] = {"option": opt, "get": check.get_active, "mark": check, "widget": check, "row": row}
                    check.connect("toggled", lambda *_: refresh(opt.var))
                    return check
                line = ui.hbox(10)
                name = ui.label(opt.label, wrap=True)
                name.set_hexpand(True)
                name.set_width_chars(12)
                line.append(name)
                if tip:
                    line.set_tooltip_text(tip)
                if opt.type == "list" and opt.editable:
                    dd = ui.dropdown([(v, text) for v, text in opt.choices],
                                     row.value if row.value is not None else opt.default, lambda *_: refresh(opt.var), width=170)
                    line.append(dd)
                    controls[opt.var] = {"option": opt, "get": dd.get_value, "mark": name, "widget": line, "row": row}
                elif opt.type == "list":
                    line.append(ui.label(_fmt_number(row.value) or "set in Path of Building", "mt-dim"))
                    line.set_tooltip_text("Path of Building builds this list while it runs; it cannot be edited here.")
                    statics.append((line, row))
                    return line
                else:
                    entry = Gtk.Entry(text=_fmt_number(row.value), xalign=1.0)
                    entry.set_width_chars(7)
                    entry.set_max_width_chars(7)
                    entry.set_valign(Gtk.Align.CENTER)
                    if row.placeholder is not None:
                        entry.set_placeholder_text(_fmt_number(row.placeholder))
                    entry.connect("changed", lambda *_: refresh(opt.var))
                    line.append(entry)
                    controls[opt.var] = {"option": opt, "get": entry.get_text, "mark": name, "widget": line,
                                         "row": row, "entry": entry}
                return line

            def make_undefined(var: str, value: Any) -> Gtk.Widget:
                label = "Custom modifiers" if var == "customMods" else var
                if isinstance(value, bool):
                    check = Gtk.CheckButton(label=label)
                    check.set_active(value)
                    wrap_check(check)
                    controls[var] = {"option": None, "get": check.get_active, "coerce": bool, "initial": value,
                                     "mark": check, "widget": check, "row": None}
                    check.connect("toggled", lambda *_: refresh(var))
                    return check
                line = ui.vbox(3)
                name = ui.label(label, "mt-caption", wrap=True)
                entry = Gtk.Entry(text=_fmt_number(value), hexpand=True)
                number = isinstance(value, (int, float))

                def coerce(raw, number=number):
                    if not number:
                        return str(raw)
                    try:
                        parsed = float(str(raw).strip())
                    except ValueError:
                        raise ValueError(f"“{label}” takes a number") from None
                    return int(parsed) if parsed.is_integer() else parsed
                controls[var] = {"option": None, "get": entry.get_text, "coerce": coerce,
                                 "initial": (int(value) if number and float(value).is_integer() else value),
                                 "mark": name, "widget": line, "row": None, "entry": entry}
                entry.connect("changed", lambda *_: refresh(var))
                line.append(name)
                line.append(entry)
                return line

            statics: list[tuple[Gtk.Widget, ConfigRow]] = []
            columns = [ui.vbox(6), ui.vbox(6)]
            sections: list[tuple[Gtk.Widget, list[str]]] = []
            order: list[str] = []
            for row in rows:
                if row.option.section not in order:
                    order.append(row.option.section)
            for section in order:
                members = [r for r in rows if r.option.section == section]
                target = columns[0 if members[0].option.column == 1 else 1]
                title = ui.label(section, "mt-h3")
                title.set_margin_top(8)
                target.append(title)
                names = []
                for r in members:
                    target.append(make_row(r))
                    if r.option.var in controls:
                        names.append(r.option.var)
                sections.append((title, names))
            if undefined:
                target = columns[1] if options else columns[0]
                title = ui.label("Saved in this build", "mt-h3")
                title.set_margin_top(8)
                target.append(title)
                target.append(ui.caption(
                    "Options Path of Building generates while it runs (quest rewards, custom modifiers). They have "
                    "no definition in its option file; the values are the ones this build saved." if options else
                    "The inputs this build saved, by Path of Building's internal names. Labels, defaults and the "
                    "options the build left at their default come from Path of Building's own files."))
                names = []
                for var, value in undefined:
                    target.append(make_undefined(var, value))
                    names.append(var)
                sections.append((title, names))
            elif not options:
                columns[0].append(ui.label("This build saved no configuration inputs.", "mt-muted"))

            def apply_filter():
                words = [w for w in state["query"].lower().split() if w]
                for widget, row in statics:
                    widget.set_visible((state["all"] or row.relevant) and all(w in row.option.label.lower() for w in words))
                for title, names in sections:
                    shown = 0
                    for var in names:
                        c = controls[var]
                        row = c["row"]
                        text = (row.option.label if row is not None else var).lower()
                        visible = (row is None or state["all"] or row.relevant or c.get("changed", False)) \
                            and all(w in text for w in words)
                        c["widget"].set_visible(visible)
                        shown += visible
                    title.set_visible(shown > 0)

            top = ui.hbox(10)
            if len(snap.config_sets) > 1:
                def pick_set(value):
                    if not value or value == snap.active_config_set_id:
                        return
                    stored = self._stored_active("Config", "activeConfigSet")
                    self.selection["config"] = None if str(value) == stored else value
                    self.overrides = {}
                    self._reopen_configure = True
                    win.close()
                    self._reload_working()
                top.append(ui.dropdown([(s.id, s.title or f"Configuration {s.id}") for s in snap.config_sets],
                                       snap.active_config_set_id, pick_set, width=220))

            def searched(text):
                state["query"] = text
                apply_filter()
            top.append(ui.search_entry("Search options", searched, width=220))
            show_all = Gtk.CheckButton(label=f"Show all {len(rows)} options")
            show_all.set_tooltip_text("Also list the options tied to a condition this build may not use")

            def toggled(*_):
                state["all"] = show_all.get_active()
                apply_filter()
            show_all.connect("toggled", toggled)
            top.append(show_all)
            top.append(ui.spacer())
            top.append(changed_label)
            show_all.set_visible(bool(options))
            changed_label.set_visible(bool(options))
            body.append(top)
            if not options:
                banner = ui.Banner(f"{self.config_note}. Only the inputs this build saved can be edited, and they "
                                   "cannot be recalculated until Path of Building 2 is downloaded (Settings, or "
                                   "Compare Item: “Download Path of Building 2”).", "warning")
                banner.set_action(ui.button("Open Settings", lambda: (win.close(), self.ctx.open_tool("Settings")), small=True))
                body.append(banner)
            holder = ui.hbox(22)
            holder.set_homogeneous(bool(options))
            for column in (columns if options else columns[:1]):
                column.set_valign(Gtk.Align.START)
                column.set_hexpand(True)
                holder.append(column)
            ui.set_margins(holder, 0, 12, 8, 2)
            body.append(ui.scrolled(holder))
            body.append(ui.caption(
                self.config_note + ". Path of Building shows a conditional option only when the build uses it, which "
                "takes its calculation; here those are under “Show all”. Red marks a value that differs from PoB's "
                "default. Changes apply to this session's calculation, not to the stored build." if options else
                "Changes apply to this session's calculation, not to the stored build."))
            foot = ui.hbox(8)
            revert = ui.button("Revert to the build's saved options", None,
                               tooltip="Drop this session's changes and use what the build saved")
            revert.set_sensitive(bool(self.overrides))
            foot.append(revert)
            foot.append(ui.spacer())
            foot.append(ui.button("Cancel", win.close))
            apply_button = ui.button("Apply and recalculate", None, kind="primary")
            foot.append(apply_button)
            body.append(foot)

            def do_revert():
                self.overrides = {}
                win.close()
                self._reload_working()

            def do_apply():
                edited = {}
                for var, c in controls.items():
                    try:
                        edited[var] = current(var)
                    except ValueError as exc:
                        ui.toast(win.get_child(), str(exc), "warning")
                        if c.get("entry") is not None:
                            c["entry"].grab_focus()
                        return
                delta = config_delta(options, self.base_inputs, edited)
                win.close()
                if delta == self.overrides:
                    if self.calc_result is None:
                        self.recalculate()
                    return
                self.overrides = delta
                self._reload_working()
            revert.connect("clicked", lambda *_: do_revert())
            apply_button.connect("clicked", lambda *_: do_apply())
            for var in list(controls):
                mark(var)
            count_changed()
            apply_filter()
            win.config_controls = controls            # type: ignore[attr-defined]
            win.config_apply = do_apply               # type: ignore[attr-defined]
            win.config_show_all = show_all            # type: ignore[attr-defined]
            win.present()
            self._config_window = win
            return win

        # ---- actions
        def set_active(self):
            if self.lib and self.build_id:
                self.lib.set_active(self.build_id)
                self.reload_library(select=self.build_id)
                EVENTS.emit("library", self)
                ui.toast(self, "Active build for Compare Item and Quick Upgrade", "success")

        def rename(self):
            if not (self.lib and self.entry):
                return
            win, body, _head = _modal(self, "Rename build", 420)
            entry = Gtk.Entry(text=self.entry.name, hexpand=True)
            body.append(entry)
            row = ui.hbox(8)
            row.append(ui.spacer())

            def save(*_):
                name = entry.get_text().strip()
                if not name:
                    entry.add_css_class("error")
                    return
                self.lib.rename(self.build_id, name)
                win.close()
                self.reload_library(select=self.build_id)
                EVENTS.emit("library", self)
            entry.connect("activate", save)
            row.append(ui.button("Cancel", win.close))
            row.append(ui.button("Rename", save, kind="primary"))
            body.append(row)
            win.present()
            entry.grab_focus()

        def undo(self):
            if not (self.lib and self.build_id):
                return
            rev = self.lib.undo(self.build_id)
            if rev is None:
                ui.toast(self, "Nothing to undo - the imported revision is kept", "info")
            else:
                ui.toast(self, f"Restored revision {rev}", "success")
            self.reload_library(select=self.build_id)
            EVENTS.emit("library", self)

        def delete(self):
            if not (self.lib and self.entry):
                return
            bid, name = self.build_id, self.entry.name

            def go():
                self.lib.delete(bid)
                self._kv_set(f"league.{bid}", None)
                self.build_id = None
                self.reload_library(select_active=True)
                EVENTS.emit("library", self)
                ui.toast(self, f"Deleted {name}", "info")
            ui.confirm(self, "Delete build?", f"“{name}” and its revisions will be removed from My Characters.",
                       go, confirm_label="Delete", destructive=True)

        def reimport(self):
            from core import pob
            if not (self.lib and self.entry):
                return
            src = reimport_source(self.entry, self.original_text)
            if not src:
                return
            bid = self.build_id
            self.reimport_button.set_sensitive(False)
            self.source_label.set_text("Downloading the latest version…")

            def done(imp):
                self.reimport_button.set_sensitive(True)
                rev = reimport_build(self.lib, bid, imp)
                if imp.stale:
                    ui.toast(self, f"Site unreachable - kept the offline copy ({imp.status_text()})", "warning")
                elif rev is None:
                    ui.toast(self, "Already up to date", "info")
                else:
                    ui.toast(self, f"Re-imported as revision {rev} (Undo restores the previous one)", "success")
                self.reload_library(select=bid)
                EVENTS.emit("library", self)

            def failed(exc):
                self.reimport_button.set_sensitive(True)
                self.source_label.set_text(f"Re-import failed: {_error_message(exc)} - showing the stored copy · "
                                           f"{source_status(self.entry)}")
                ui.toast(self, f"Re-import failed: {_error_message(exc)}", "error")
            ui.run_async(lambda: pob.import_build(src, force=True), done, failed, token=self.token.renew())


    def Gio_list(filt):
        try:
            from gi.repository import Gio
            store = Gio.ListStore.new(Gtk.FileFilter)
            store.append(filt)
            return store
        except Exception:
            return None

    # -----------------------------------------------------------------------------------------------
    # Compare Item
    # -----------------------------------------------------------------------------------------------

    class ComparePage(ui.Page):
        def __init__(self, ctx):
            self.ctx = ctx
            self.prefs = None
            try:
                self.prefs = _prefs()
            except Exception:
                pass
            self.lib = None
            try:
                self.lib = _library(ctx)
            except Exception as exc:
                print("builds: library unavailable:", exc)
            self.token = ui.Token()
            self.build_id = None
            self.snapshot = None
            self.xml = None
            self.item_text = None
            self.item = None
            self.result = None
            self.cancel_event = None
            self.install_cancel = None

            self.build_dd = _build_dropdown(self._build_changed)
            self.gear_set = ui.dropdown([], 0, self._gear_set_changed, width=150)
            self.slot_dd = ui.dropdown([("", "Slot")], 0, self._slot_changed, width=150)
            read = ui.button("Read clipboard", self.read_clipboard, icon_name="edit-paste-symbolic",
                             tooltip="Compare the item on the clipboard (Ctrl+C on an item in game)")
            super().__init__(subtitle="What a copied item would change in your build",
                             toolbar=ui.Toolbar(ui.label("Build", "mt-muted"), self.build_dd, self.gear_set, ui.label("Slot", "mt-muted"),
                                                self.slot_dd, end=[read]))
            self.no_build = ui.Banner("No build imported yet - Compare Item needs a build to compare against.", "warning",
                                      action=ui.button("Import a build", lambda: ctx.open_tool("Build / Character"), small=True))
            self.add(self.no_build)

            cols = ui.hbox(14)
            cols.set_homogeneous(True)
            self.equipped_card = ui.ItemCard(None, width=320)
            self.new_card = ui.ItemCard(None, width=320)
            self.equipped_title = ui.label("Equipped", "mt-section-title")
            self.new_title = ui.label("Copied item", "mt-section-title")
            self.new_source = ui.label("nothing copied yet", "mt-caption")
            self.equipped_wrap = ui.Card(self.equipped_title, self.equipped_card)
            self.new_wrap = ui.Card(self.new_title, self.new_source, self.new_card)
            cols.append(self.equipped_wrap)
            cols.append(self.new_wrap)

            # paste box
            self.paste_view, frame = _text_view(90)
            paste_row = ui.hbox(8)
            paste_row.append(ui.button("Compare pasted text", self.compare_pasted, small=True))
            paste_row.append(ui.spacer())
            expander = Gtk.Expander(label="Paste item text")
            pbox = ui.vbox(8)
            pbox.append(frame)
            pbox.append(paste_row)
            expander.set_child(pbox)

            # results
            self.mode_banner = ui.Banner("", "info")
            self.summary = ui.label("", "mt-h3", wrap=True, max_chars=72)
            self.req_banner = ui.Banner("", "info")
            self.table = ui.DataTable(
                [ui.Column("label", "Statistic", expand=True),
                 ui.Column("before", "Current", numeric=True, width=120, sortable=False),
                 ui.Column("after", "With new item", numeric=True, width=130, sortable=False),
                 ui.Column("change", "Change", numeric=True, width=150, sortable=False,
                           css=lambda r: ("mt-up" if r.better else "mt-down" if r.better is False else "mt-flat")
                           + (" mt-dim" if r.approximate else ""))],
                empty_text="No statistic changes", selectable=False, min_height=260)
            self.only_changed = Gtk.CheckButton(label="Only changed statistics", active=True)
            self.only_changed.connect("toggled", lambda *_: self._render_result())
            self.ignored = ui.label("", "mt-caption", wrap=True, max_chars=72)
            self.ignored_exp = Gtk.Expander(label="Lines the approximation ignored")
            self.ignored_exp.set_child(self.ignored)
            self.calc_spinner = Gtk.Spinner()
            self.cancel_button = ui.button("Cancel", self.cancel_calc, small=True)
            self.cancel_button.set_visible(False)
            self.insert_button = ui.button("Insert into build", self.insert, kind="primary", icon_name="list-add-symbolic")
            self.undo_button = ui.button("Undo insert", self.undo_insert, icon_name="edit-undo-symbolic")
            top = ui.hbox(8)
            top.append(self.summary)
            top.append(ui.spacer())
            top.append(self.calc_spinner)
            top.append(self.cancel_button)
            act = ui.hbox(8)
            act.append(self.only_changed)
            act.append(ui.spacer())
            act.append(self.undo_button)
            act.append(self.insert_button)
            self.results_card = ui.Card(top, self.mode_banner, self.req_banner, self.table, self.ignored_exp, act,
                                        title="Statistic changes")

            # engine
            self.engine_label = ui.label("", "mt-caption", wrap=True, max_chars=72)
            self.engine_switch = Gtk.Switch(active=self.prefs.get_bool("use_engine", True) if self.prefs else True,
                                            valign=Gtk.Align.CENTER)
            self.engine_switch.connect("notify::active", lambda s, _p: self._engine_toggled(s.get_active()))
            self.install_button = ui.button("Download Path of Building 2 (≈800 MB)", self.install_engine, small=True)
            self.install_progress = Gtk.ProgressBar(show_text=True, hexpand=True)
            self.install_progress.set_visible(False)
            erow = ui.hbox(10)
            erow.append(ui.label("Use the PoB engine", "mt-strong"))
            erow.append(self.engine_switch)
            erow.append(self.engine_label)
            erow.append(ui.spacer())
            erow.append(self.install_button)
            engine_card = ui.Card(erow, self.install_progress, title="Calculator")

            body = ui.vbox(14)
            body.append(cols)
            body.append(expander)
            self.result_states = ui.StateStack(self.results_card)
            self.result_states.set_vhomogeneous(False)
            self.result_states.show_empty("Copy an item to compare",
                                          "Hover an item in game and press Ctrl+C, then Read clipboard - or paste its text.",
                                          action=ui.button("Read clipboard", self.read_clipboard, kind="primary"))
            body.append(self.result_states)
            body.append(engine_card)
            self.add(ui.scrolled(body))

            EVENTS.subscribe("library", lambda src=None: self.reload_builds())
            self.reload_builds()
            self._refresh_engine()
            pending = _PENDING.pop("compare", None)
            if pending:
                self.load_item(pending[0], pending[1], slot=pending[2])
            slot = _PENDING.pop("compare_slot", None)
            if slot:
                self.preset_slot(slot)

        # ---- builds
        def reload_builds(self):
            bid = _fill_build_dropdown(self.build_dd, self.lib)
            self.no_build.set_visible(bid is None)
            self._load_build(bid)

        def _build_changed(self, value):
            if value and value != self.build_id:
                self._load_build(value)

        def _load_build(self, bid):
            self.build_id = bid
            if not bid or self.lib is None:
                self.snapshot = self.xml = None
                self._update_cards()
                return
            code = self.lib.code(bid)

            def work():
                from core import pob
                xml = pob.decode_build_code(code)
                return xml, pob.parse_build_xml(xml)

            def done(res):
                self.xml, self.snapshot = res
                self.gear_set.set_options([(s.id, s.title or f"Gear set {s.id}") for s in self.snapshot.item_sets],
                                          self.snapshot.active_item_set_id)
                self._update_slots()
                self.recalculate()
            ui.run_async(work, done, lambda e: ui.toast(self, f"Could not open the build: {_error_message(e)}", "error"),
                         token=self.token.renew())

        def _gear_set_changed(self, value):
            from core import pob
            if self.xml and value:
                self.xml = pob.calculation_xml(self.xml, equipment=value)
                self.snapshot = pob.parse_build_xml(self.xml)
                self.result = None
                self._update_slots()
                self.recalculate()

        # ---- item
        def read_clipboard(self):
            _read_clipboard_async(self, lambda t: self.load_item(t, "clipboard"))

        def compare_pasted(self):
            text = _buffer_text(self.paste_view).strip()
            if not text:
                ui.toast(self, "Paste an item's text first", "warning")
                return
            self.load_item(text, "pasted text")

        def preset_slot(self, slot):
            self._wanted_slot = slot
            if slot in [v for v, _ in getattr(self, "_slot_options", [])]:
                self.slot_dd.set_value(slot)       # fires _slot_changed -> cards + recalculation

        def load_item(self, text, source="clipboard", slot=None):
            from core.item import try_parse_item
            from core import pob
            item = try_parse_item(text)
            if item is None:
                ui.toast(self, "That is not item text - copy an item with Ctrl+C in game", "warning")
                return
            self.item_text, self.item = text, item
            self.new_source.set_text(f"from {source}")
            self.new_card.set_item(item)
            if slot:
                self._wanted_slot = slot
            self._update_slots()
            if not pob.candidate_slots(item):
                self.result_states.show_empty("This item does not go in an equipment slot",
                                              "Compare Item works with weapons, armour, jewellery, flasks and charms. "
                                              "Jewels go into passive tree sockets.")
                return
            self.recalculate()

        def _update_slots(self):
            from core import pob
            slots = pob.candidate_slots(self.item) if self.item is not None else []
            if not slots:
                slots = [s for s in GEAR_SLOTS]
            self._slot_options = [(s, s) for s in slots]
            want = getattr(self, "_wanted_slot", None)
            current = self.slot_dd.get_value() if hasattr(self.slot_dd, "get_value") else None
            pick = want if want in slots else current if current in slots else slots[0]
            self.slot_dd.set_options(self._slot_options, pick)
            self._update_cards()

        def _slot_changed(self, value):
            if not value:
                return
            self._wanted_slot = value
            self._update_cards()
            self.recalculate()

        def _update_cards(self):
            slot = self.slot_dd.get_value()
            eq = None
            if self.snapshot is not None and slot:
                try:
                    eq = self.snapshot.equipment().get(slot)
                except Exception:
                    eq = None
            self.equipped_wrap_title(slot)
            self.equipped_card.set_item(card_item(eq) if eq is not None else None)

        def equipped_wrap_title(self, slot):
            self.equipped_title.set_text(f"Equipped - {slot}" if slot else "Equipped")

        # ---- calculation
        def recalculate(self):
            from core import pob
            if self.item_text is None:
                return
            if self.snapshot is None:
                self.result_states.show_empty("Import a build first", "Compare Item compares against a build from "
                                              "Build / Character.", action=ui.button(
                                                  "Open Build / Character", lambda: self.ctx.open_tool("Build / Character"), kind="primary"))
                return
            slot = self.slot_dd.get_value()
            if not slot:
                return
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.cancel_event = threading.Event()
            cancel = self.cancel_event
            use_engine = self.engine_switch.get_active()
            snap, xml, text = self.snapshot, self.xml, self.item_text
            if self.result is None:
                self.result_states.show_loading("Recalculating with Path of Building 2…" if use_engine else "Comparing…",
                                                "The first calculation loads PoB and can take a few seconds")
            self.calc_spinner.set_spinning(True)
            self.cancel_button.set_visible(use_engine)
            self.summary.set_text("Recalculating…")
            ui.run_async(lambda: pob.calculate(snap, [pob.SwapRequest(slot, text)], xml=xml, use_engine=use_engine,
                                               cancel=cancel),
                         self._calculated, self._calc_failed, token=self.token.renew())

        def cancel_calc(self):
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.token.cancel()
            self.calc_spinner.set_spinning(False)
            self.cancel_button.set_visible(False)
            self.summary.set_text("Calculation cancelled")
            if self.result is None:
                self.result_states.show_error("Calculation cancelled", None, on_retry=self.recalculate,
                                              retry_label="Calculate again")

        def _calculated(self, res):
            self.calc_spinner.set_spinning(False)
            self.cancel_button.set_visible(False)
            if res.error == "cancelled":
                return
            if not res.ok:
                self.result = None
                self.result_states.show_error("Could not compare", res.error or "the calculator failed",
                                              on_retry=self.recalculate, detail=res.log_tail[-2000:] or None)
                return
            self.result = res
            self._render_result()
            self.result_states.show_content()

        def _calc_failed(self, exc):
            self.calc_spinner.set_spinning(False)
            self.cancel_button.set_visible(False)
            self.result_states.show_error("Could not compare", _error_message(exc), on_retry=self.recalculate)

        def _render_result(self):
            res = self.result
            if res is None or not res.swaps:
                return
            sw = res.swaps[0]
            mode = res.mode_label
            if res.mode != "engine" and res.engine_error:
                mode += f" · engine: {res.engine_error}"
            self.mode_banner.update(mode, kind="success" if res.mode == "engine" else "warning")
            if not sw.ok:
                self.summary.set_text(sw.error or "This item could not be calculated")
                self.table.set_rows([])
                return
            self.summary.set_text(summary_line(res))
            text, kind = requirement_text(sw, self.snapshot.level if self.snapshot else None)
            if sw.stats.get("SpiritUnreserved", 0) < 0:
                text += f" · Available Spirit {sw.stats['SpiritUnreserved']:g}. The equipped setup exceeds reservation capacity."
                kind = "warning"
            self.req_banner.update(text, kind=kind)
            self.table.set_rows(compare_rows(res, 0, only_changed=self.only_changed.get_active()))
            self.ignored.set_text("\n".join(sw.ignored_lines) or "None")
            self.ignored_exp.set_visible(bool(sw.approximate and sw.ignored_lines))
            entry = self.lib.entry(self.build_id) if self.lib and self.build_id else None
            self.undo_button.set_visible(bool(entry and entry.revisions > 1))
            self.insert_button.set_sensitive(True)

        # ---- insert / undo
        def insert(self):
            slot = self.slot_dd.get_value()
            if not (self.lib and self.build_id and self.item_text and slot):
                return
            bid = self.build_id
            try:
                rev = self.lib.insert_item(bid, slot, self.item_text, item_set_id=self.gear_set.get_value())
            except Exception as exc:
                ui.toast(self, f"Could not insert the item: {_error_message(exc)}", "error")
                return
            name = self.item.display_name if self.item is not None else "item"
            self.result = None
            ui.toast(self, f"{name} equipped in {slot} (revision {rev})", "success", timeout=8,
                     action=("Undo", lambda: self._undo(bid)))
            EVENTS.emit("library", self)
            self._load_build(bid)

        def undo_insert(self):
            if self.build_id:
                self._undo(self.build_id)

        def _undo(self, bid):
            rev = self.lib.undo(bid) if self.lib else None
            if rev is None:
                ui.toast(self, "Nothing to undo - the imported revision is kept", "info")
                return
            ui.toast(self, f"Restored revision {rev}: previous equipment and weapon set", "success")
            self.result = None
            EVENTS.emit("library", self)
            self._load_build(bid)

        # ---- engine
        def _engine_toggled(self, on):
            if self.prefs:
                self.prefs.set("use_engine", bool(on))
            self.recalculate()

        def _refresh_engine(self):
            def work():
                from core import pob
                return pob.runtime_status()

            def done(st):
                self.engine_label.set_text(st.label)
                self.install_button.set_visible(not st.available)
                if not st.available and not st.git:
                    self.install_button.set_sensitive(False)
                    self.install_button.set_tooltip_text("git is required to download Path of Building 2")
            ui.run_async(work, done, lambda e: self.engine_label.set_text(f"Engine status unknown: {e}"))

        def install_engine(self):
            from core import pob
            if self.install_cancel is not None:
                self.install_cancel.set()
                return
            self.install_cancel = threading.Event()
            cancel = self.install_cancel
            self.install_button.set_label("Cancel download")
            self.install_progress.set_visible(True)
            self.install_progress.set_text("Starting…")
            self.install_progress.pulse()

            def progress(msg):
                GLib.idle_add(lambda: (self.install_progress.set_text(str(msg)[:120]), self.install_progress.pulse(), False)[-1])

            def finished(st):
                self.install_cancel = None
                self.install_button.set_label("Download Path of Building 2 (≈800 MB)")
                self.install_progress.set_visible(False)
                ui.toast(self, st.label, "success" if st.available else "warning")
                self._refresh_engine()
                self.recalculate()

            def failed(exc):
                self.install_cancel = None
                self.install_button.set_label("Download Path of Building 2 (≈800 MB)")
                self.install_progress.set_visible(False)
                ui.toast(self, f"Download failed: {_error_message(exc)}", "error")
            ui.run_async(lambda: pob.install_runtime(progress=progress, cancel=cancel), finished, failed)

    # -----------------------------------------------------------------------------------------------
    # Quick Upgrade
    # -----------------------------------------------------------------------------------------------

    class UpgradePage(ui.Page):
        def __init__(self, ctx):
            self.ctx = ctx
            self.prefs = None
            try:
                self.prefs = _prefs()
            except Exception:
                pass
            self.lib = None
            try:
                self.lib = _library(ctx)
            except Exception as exc:
                print("builds: library unavailable:", exc)
            self.data = None
            self.build_token = ui.Token()
            self.snapshot = None
            self.build_id = None
            self.slot = _PENDING.pop("upgrade", None) or "Body Armour"
            self.plan: Optional[UpgradePlan] = None
            self.weight_rows: dict[str, Any] = {}

            self.build_dd = _build_dropdown(self._build_changed)
            self.league_dd = ui.dropdown([("", "Loading leagues…")], 0, self._league_changed, width=190)
            self.search_button = ui.button("Search in browser", self.search, kind="primary", icon_name="system-search-symbolic")
            super().__init__(subtitle="Weighted trade search for a better item in one slot of your build",
                             toolbar=ui.Toolbar(ui.label("Build", "mt-muted"), self.build_dd, self.league_dd,
                                                end=[self.search_button]))
            self.no_build = ui.Banner("No build imported yet - Quick Upgrade scores items against the equipped gear "
                                      "of a build.", "warning",
                                      action=ui.button("Import a build", lambda: ctx.open_tool("Build / Character"), small=True))
            self.add(self.no_build)
            self.data_banner = ui.StaleBanner(on_refresh=lambda: self._load_data(force=True))
            self.add(self.data_banner)

            # side: slots
            self.slot_nav = ui.NavList(on_select=self.select_slot)
            side = ui.vbox(10)
            side.append(ui.section_header("Slot", "Equipped item of the active build"))
            side.append(self.slot_nav)

            main = ui.vbox(14)
            ui.set_margins(main, 0, 4, 16, 4)
            # profile
            self.mode_seg = ui.SegmentedControl([("weighted", "Weighted upgrade"), ("unique", "Better roll of this unique")],
                                                0, self._mode_changed)
            prof = self.prefs.get_str("qu_profile", "damage") if self.prefs else "damage"
            self.profile_seg = ui.SegmentedControl([(k, PROFILES[k]["label"]) for k in PROFILE_ORDER],
                                                   PROFILE_ORDER.index(prof) if prof in PROFILE_ORDER else 0,
                                                   self._profile_changed)
            self.profile_detail = ui.label("", "mt-muted", wrap=True, max_chars=72)
            self.improve = Gtk.SpinButton.new_with_range(0, 200, 5)
            self.improve.set_value(self.prefs.get_float("qu_improve", 10) if self.prefs else 10)
            self.improve.connect("value-changed", lambda *_: self._option_changed("qu_improve", self.improve.get_value()))
            self.max_price = Gtk.SpinButton.new_with_range(0, 100000, 1)
            self.max_price.set_value(self.prefs.get_float("qu_max_price", 0) if self.prefs else 0)
            self.max_price.set_tooltip_text("Exalted Orbs; 0 = no limit")
            self.max_price.connect("value-changed", lambda *_: self._option_changed("qu_max_price", self.max_price.get_value()))
            self.wearable = Gtk.Switch(active=self.prefs.get_bool("qu_wearable", True) if self.prefs else True, valign=Gtk.Align.CENTER)
            self.wearable.connect("notify::active", lambda s, _p: self._option_changed("qu_wearable", s.get_active()))
            self.sort_dd = ui.dropdown([("score", "Best score first"), ("price", "Cheapest first")],
                                       self.prefs.get_str("qu_sort", "score") if self.prefs else "score",
                                       lambda v: self._option_changed("qu_sort", v), width=170)
            opts = Gtk.Grid(column_spacing=14, row_spacing=8)
            for i, (label, w, hint) in enumerate((
                    ("Better than equipped by", self.improve, "% of the equipped item's weighted score"),
                    ("Max price", self.max_price, "Exalted Orbs, 0 = any"),
                    ("Wearable by this build", self.wearable, "caps level and attribute requirements"),
                    ("Order", self.sort_dd, ""))):
                opts.attach(ui.label(label, "mt-strong"), (i % 2) * 3, i // 2, 1, 1)
                opts.attach(w, (i % 2) * 3 + 1, i // 2, 1, 1)
                if hint:
                    opts.attach(ui.label(hint, "mt-caption", wrap=True, max_chars=26), (i % 2) * 3 + 2, i // 2, 1, 1)
            main.append(ui.Card(self.mode_seg, self.profile_seg, self.profile_detail, opts, title="Profile"))

            # current item + weights
            row = ui.hbox(14)
            self.current_card = ui.ItemCard(None, width=300)
            self.score_label = ui.label("—", "bld-score")
            self.score_note = ui.label("", "mt-caption", wrap=True, max_chars=72)
            cur = ui.Card(self.current_card, ui.label("Weighted score", "mt-kicker"), self.score_label, self.score_note,
                          title="Equipped")
            row.append(cur)
            self.weights_box = ui.vbox(4)
            self.unresolved_label = ui.label("", "mt-caption mt-dim", wrap=True, max_chars=72)
            reset = ui.button("Reset weights", self.reset_weights, small=True, kind="flat")
            self.weights_card = ui.Card(ui.scrolled(self.weights_box, min_height=220, max_height=360), self.unresolved_label,
                                        title="Weights", subtitle="Trade-site weighted sum: roll × weight", action=reset)
            self.weights_card.set_hexpand(True)
            row.append(self.weights_card)
            main.append(row)

            self.add(ui.TwoPane(side, ui.scrolled(main), side_width=250))
            EVENTS.subscribe("library", lambda src=None: self.reload_builds())
            self._update_profile_detail()
            self.reload_builds()
            self._load_data()

        # ---- data
        def _load_data(self, force=False):
            self.data_banner.set_busy(True)

            def work():
                from core import trade
                from tools import price_checker as pc
                data = trade.TradeData.load(force=force)
                return data, pc.current_league(data)

            def done(res):
                self.data, league = res
                self.data_banner.set_busy(False)
                ds = self.data.datasets.get("stats")
                src = {"network": "live", "bundled": "bundled"}.get(ds.source, "cache") if ds is not None else "bundled"
                self.data_banner.set_state(src, ds.fetched_at if ds else None, error=ds.error if ds is not None and ds.stale else None)
                saved = self.prefs.get_str("qu_league", "") if self.prefs else ""
                ids = self.data.league_ids() or [league]
                pick = saved if saved in ids else league if league in ids else ids[0]
                self.league_dd.set_options([(i, i) for i in ids], pick)
                self.rebuild_plan()

            def failed(exc):
                self.data_banner.set_busy(False)
                self.data_banner.set_state("cache", None, error=_error_message(exc))
            ui.run_async(work, done, failed)

        def _league_changed(self, value):
            if value and self.prefs:
                self.prefs.set("qu_league", value)

        # ---- builds / slots
        def reload_builds(self):
            bid = _fill_build_dropdown(self.build_dd, self.lib)
            self.no_build.set_visible(bid is None)
            self._load_build(bid)

        def _build_changed(self, value):
            if value and value != self.build_id:
                self._load_build(value)

        def _load_build(self, bid):
            self.build_id = bid
            if not bid or self.lib is None:
                self.snapshot = None
                self._fill_slots()
                self.rebuild_plan()
                return
            code = self.lib.code(bid)

            def work():
                from core import pob
                return pob.parse_build_xml(pob.decode_build_code(code))

            def done(snap):
                self.snapshot = snap
                self._fill_slots()
                self.rebuild_plan()
            ui.run_async(work, done, lambda e: ui.toast(self, f"Could not open the build: {_error_message(e)}", "error"),
                         token=self.build_token.renew())

        def _fill_slots(self):
            self.slot_nav.clear_items()
            views = slot_views(self.snapshot) if self.snapshot is not None else {}
            for slot in GEAR_SLOTS + CONSUMABLE_SLOTS:
                v = views.get(slot)
                name = (v.name if v and not v.empty else "empty") if views else None
                if name and len(name) > 16:
                    name = name[:15].rstrip() + "…"
                self.slot_nav.add_item(slot, slot, name, tooltip=(v.name if v and not v.empty else None))
            self._views = views
            self.slot_nav.select(self.slot)

        def select_slot(self, slot):
            if not slot:
                return
            self.slot = slot
            self.slot_nav.select(slot)
            self.rebuild_plan()

        def _equipped(self):
            v = getattr(self, "_views", {}).get(self.slot)
            return v.item if v is not None and not v.empty else None

        # ---- options
        def _mode_changed(self, value):
            self.profile_seg.set_sensitive(value == "weighted")
            self.rebuild_plan()

        def _profile_changed(self, value):
            if self.prefs:
                self.prefs.set("qu_profile", value)
            self._update_profile_detail()
            self.rebuild_plan()

        def _update_profile_detail(self):
            self.profile_detail.set_text(PROFILES[self.profile_seg.value]["detail"])

        def _option_changed(self, key, value):
            if self.prefs:
                self.prefs.set("" + key, value)
            self.rebuild_plan()

        def _overrides(self) -> dict:
            return dict(self.prefs.get_dict("qu_weights", {}) if self.prefs else {})

        def _set_weight(self, ref, value):
            ov = self._overrides()
            prof = self.profile_seg.value
            cur = dict(ov.get(prof) or {})
            cur[ref] = float(value)
            ov[prof] = cur
            if self.prefs:
                self.prefs.set("qu_weights", ov)
            self.rebuild_plan(keep_weights_ui=True)

        def reset_weights(self):
            ov = self._overrides()
            ov.pop(self.profile_seg.value, None)
            if self.prefs:
                self.prefs.set("qu_weights", ov)
            self.rebuild_plan()
            ui.toast(self, f"{PROFILES[self.profile_seg.value]['label']} weights reset", "info")

        def rebuild_plan(self, keep_weights_ui: bool = False):
            equipped = self._equipped()
            self.current_card.set_item(card_item(equipped) if equipped is not None else None)
            is_unique = equipped is not None and equipped.rarity in ("UNIQUE", "RELIC")
            self.mode_seg.set_sensitive(is_unique)
            if not is_unique and self.mode_seg.value != "weighted":
                self.mode_seg.set_value("weighted")
            if self.data is None:
                self.score_label.set_text("—")
                self.score_note.set_text("Loading trade data…")
                self.search_button.set_sensitive(False)
                return
            mode = self.mode_seg.value if is_unique else "weighted"
            prof = self.profile_seg.value
            weights = profile_weights(prof, self._overrides())
            try:
                plan = build_upgrade_plan(
                    self.slot, equipped, self.snapshot, self.data, self.league_dd.get_value() or self.data.default_league(),
                    profile=prof, weights=weights, mode=mode, improve=self.improve.get_value(),
                    wearable=self.wearable.get_active(), max_price=self.max_price.get_value() or None,
                    sort=self.sort_dd.get_value() or "score",
                    status=self.prefs.get_str("qu_status", "available") if self.prefs else "available")
            except Exception as exc:
                plan = UpgradePlan(self.slot, mode, prof, "", None, None, error=f"Could not build the search: {exc}")
            self.plan = plan
            self.search_button.set_sensitive(plan.error is None and self.snapshot is not None)
            if plan.current_score is not None:
                self.score_label.set_text(ui.format_number(plan.current_score, 1))
                self.score_note.set_text(f"Listings need at least {ui.format_number(plan.min_score, 1)}"
                                         if plan.min_score else "Any listing with these stats qualifies.")
            else:
                self.score_label.set_text("—")
                self.score_note.set_text(plan.error or ("Nothing equipped - every listing qualifies."
                                                        if equipped is None else "The equipped item has none of the weighted stats."))
            if not keep_weights_ui:
                self._render_weights(plan, weights)

        def _render_weights(self, plan: UpgradePlan, weights: Mapping[str, float]):
            ui.clear(self.weights_box)
            self.weight_rows = {}
            if plan.mode == "unique":
                self.weights_card.set_sensitive(False)
                for r in plan.resolved:
                    row = ui.hbox(8)
                    row.append(ui.label(r.text, ellipsize=True, hexpand=True))
                    row.append(ui.label(f"× {r.weight:g}", "mt-caption mt-numeric"))
                    self.weights_box.append(row)
                self.unresolved_label.set_text("Weights make each current roll worth 100 (computed, not editable).")
                return
            self.weights_card.set_sensitive(True)
            searched = set(plan.weights)
            for r in plan.resolved:
                row = ui.hbox(8)
                lab = ui.label(r.text, ellipsize=True, hexpand=True,
                               css=None if r.stat_id in searched else "mt-dim",
                               tooltip=(r.stat_id or "Not a trade-site stat for this slot"))
                spin = Gtk.SpinButton.new_with_range(0, 100, 0.1)
                spin.set_digits(1)
                spin.set_value(r.weight)
                spin.set_sensitive(r.stat_id is not None)
                spin.connect("value-changed", lambda s, ref=r.ref: self._set_weight(ref, s.get_value()))
                row.append(lab)
                row.append(spin)
                self.weights_box.append(row)
                self.weight_rows[r.ref] = spin
            missing = plan.unresolved
            capped = [r for r in plan.resolved if r.stat_id and r.weight and r.stat_id not in searched]
            notes = []
            if missing:
                notes.append(f"{len(missing)} stat(s) cannot roll / are unknown for {plan.item_class or 'this slot'} "
                             "on the trade site and are skipped.")
            if capped:
                notes.append(f"{len(capped)} light weight(s) left out to keep the query small (max {MAX_WEIGHT_ROWS}).")
            self.unresolved_label.set_text(" ".join(notes))

        # ---- search
        def search(self, force: bool = False):
            if self.plan and self.plan.query and not self.plan.error:
                self.plan.query.league = self.league_dd.get_value() or self.plan.query.league
                from tools import price_checker
                price_checker.open_link(self, self.plan.query.url())
