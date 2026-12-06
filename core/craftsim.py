"""Crafting simulator engine (CFT-01) and craft history / replay (CFT-02, WEB-06).

GTK-free, stdlib only, works offline over :mod:`core.gamedata`. The UI lives in ``tools/crafting.py``.

Model
    ``CraftItem``   immutable item state (base, item level, rarity, rolled modifiers, quality, sockets ...)
    ``RolledMod``   one rolled modifier: gamedata mod id + rolled numbers + flags (fractured, desecrated ...)
    ``Operation``   what the player does (a currency, essence, bone, omens, socketable, manual edit)
    ``Outcome``     result of one operation: new item, consumed materials, message
    ``CraftSession`` a tree of immutable ``Step`` objects: branch by applying from an earlier step,
                    ``goto`` any step, grouped repeats, Hinekora's Lock preview, materials and cost

Every operation runs validate -> resolve -> record -> cost:
    ``validate(item, op)`` returns a reason string when the operation is not allowed (nothing happens),
    ``apply_operation(item, op, seed)`` is a pure function of its inputs (same seed, same result),
    ``CraftSession.apply`` records the step with its seed and resolved result,
    ``price_materials`` values the consumed materials with any price function (``core.economy``).

Determinism: each step's seed is ``derive_seed(root_seed, n)`` where ``n`` counts every roll the session
made. A Hinekora's Lock preview uses the seed the next commit will use, so the preview always matches.
Histories store the resolved result of every step, so a replay reproduces the craft even after the
engine or the game data change; ``replay_history`` re-simulates and reports diverging steps.

Data limits (say so in the UI): the PoE2 client data only says which modifiers *can* roll (spawn weight
0/1). Roll probabilities here use ``estimated`` weights (lower tiers more common, see ``TIER_DECAY``) or
``uniform`` weights. Rules not in the bundled data (minimum modifier levels of Greater/Perfect orbs, Vaal
outcome split, Orb of Chance success rate, catalyst step size) are named constants below.
"""
from __future__ import annotations

import hashlib
import math
import random
import re
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Callable, Iterable, Mapping, Sequence

from core import gamedata as _gamedata


class _FastGameData:
    """Module-API facade over the shared GameData instance. The module-level gamedata functions
    resolve the data directory on every call (about 20 ms on /mnt/c); this reuses the active instance
    (still following ``gamedata.use()``). Classes and constants pass through to the module."""

    def __getattr__(self, name: str):
        value = getattr(_gamedata, name)
        if callable(value) and name[:1].islower() and hasattr(_gamedata.GameData, name):
            inst = _gamedata._default or _gamedata.default()
            return getattr(inst, name)
        return value


gd = _FastGameData()

ENGINE_VERSION = "1.0.0"
HISTORY_FORMAT = "poe2mt-craft"
HISTORY_VERSION = 1
MAX_SIM_ATTEMPTS = 1000
MAX_REPEAT = 500
DEFAULT_ITEM_LEVEL = 82

# ---- rule constants (not in the client data; documented assumptions) ---------------------------------
TIER_DECAY = 0.72              # estimated weight of tier t of n: 1000 * TIER_DECAY ** (n - t)
VAAL_OUTCOMES = (("nothing", 1), ("enchant", 1), ("socket", 1), ("reroll", 1))
CHANCE_UNIQUE_RATE = 0.10      # Orb of Chance: assumed chance of a unique (the rest destroys the item)
CATALYSING_FACTOR = 0.10       # Omen of Catalysing Exaltation: weight x (1 + quality * factor)
CATALYST_QUALITY_STEP = {"normal": 1, "refined": 5}
MAX_QUALITY = 20
QUALITY_STEP = {"Normal": 5, "Magic": 2, "Rare": 1, "Unique": 1}
GNAWED_MAX_ITEM_LEVEL = 64
ANCIENT_MIN_MOD_LEVEL = 40
REVEAL_CHOICES = 3

# currency name -> (operation kind, minimum modifier level)
CURRENCY_RULES: dict[str, tuple[str, int]] = {
    "Orb of Transmutation": ("transmute", 0),
    "Greater Orb of Transmutation": ("transmute", 55),
    "Perfect Orb of Transmutation": ("transmute", 70),
    "Orb of Augmentation": ("augment", 0),
    "Greater Orb of Augmentation": ("augment", 55),
    "Perfect Orb of Augmentation": ("augment", 70),
    "Regal Orb": ("regal", 0),
    "Greater Regal Orb": ("regal", 35),
    "Perfect Regal Orb": ("regal", 50),
    "Exalted Orb": ("exalt", 0),
    "Greater Exalted Orb": ("exalt", 35),
    "Perfect Exalted Orb": ("exalt", 50),
    "Chaos Orb": ("chaos", 0),
    "Greater Chaos Orb": ("chaos", 35),
    "Perfect Chaos Orb": ("chaos", 50),
    "Orb of Annulment": ("annul", 0),
    "Orb of Alchemy": ("alchemy", 0),
    "Divine Orb": ("divine", 0),
    "Vaal Orb": ("vaal", 0),
    "Fracturing Orb": ("fracture", 0),
    "Orb of Chance": ("chance", 0),
    "Hinekora's Lock": ("lock", 0),
    "Artificer's Orb": ("artificer", 0),
    "Armourer's Scrap": ("quality", 0),
    "Blacksmith's Whetstone": ("quality", 0),
    "Arcanist's Etcher": ("quality", 0),
    "Glassblower's Bauble": ("quality", 0),
}

BASIC_CURRENCY = ("Orb of Transmutation", "Orb of Augmentation", "Regal Orb", "Orb of Alchemy", "Exalted Orb",
                  "Chaos Orb", "Orb of Annulment", "Divine Orb", "Vaal Orb", "Fracturing Orb", "Orb of Chance")
GREATER_CURRENCY = ("Greater Orb of Transmutation", "Greater Orb of Augmentation", "Greater Regal Orb",
                    "Greater Exalted Orb", "Greater Chaos Orb")
PERFECT_CURRENCY = ("Perfect Orb of Transmutation", "Perfect Orb of Augmentation", "Perfect Regal Orb",
                    "Perfect Exalted Orb", "Perfect Chaos Orb")

# which operation kinds an omen modifies
OMEN_RULES: dict[str, tuple[str, ...]] = {
    "Omen of Sinistral Exaltation": ("exalt",), "Omen of Dextral Exaltation": ("exalt",),
    "Omen of Greater Exaltation": ("exalt",), "Omen of Homogenising Exaltation": ("exalt",),
    "Omen of Catalysing Exaltation": ("exalt",),
    "Omen of Sinistral Coronation": ("regal",), "Omen of Dextral Coronation": ("regal",),
    "Omen of Homogenising Coronation": ("regal",),
    "Omen of Sinistral Erasure": ("chaos",), "Omen of Dextral Erasure": ("chaos",), "Omen of Whittling": ("chaos",),
    "Omen of Sinistral Annulment": ("annul",), "Omen of Dextral Annulment": ("annul",),
    "Omen of Greater Annulment": ("annul",), "Omen of Light": ("annul",),
    "Omen of Sinistral Alchemy": ("alchemy",), "Omen of Dextral Alchemy": ("alchemy",),
    "Omen of Sinistral Crystallisation": ("essence",), "Omen of Dextral Crystallisation": ("essence",),
    "Omen of Sinistral Necromancy": ("desecrate",), "Omen of Dextral Necromancy": ("desecrate",),
    "Omen of the Sovereign": ("desecrate",), "Omen of the Liege": ("desecrate",),
    "Omen of the Blackblooded": ("desecrate",), "Omen of Putrefaction": ("desecrate",),
    "Omen of Abyssal Echoes": ("desecrate", "reveal"),
    "Omen of the Blessed": ("divine",), "Omen of Sanctification": ("divine",),
    "Omen of Corruption": ("vaal",),
    "Omen of Chance": ("chance",), "Omen of the Ancients": ("chance",),
}
CRAFTING_OMENS = tuple(OMEN_RULES)
LORD_OMENS = {"Omen of the Sovereign": "Ulaman", "Omen of the Liege": "Amanamu", "Omen of the Blackblooded": "Kurgal"}

CATALYST_TAGS: dict[str, tuple[str, ...]] = {
    "Adaptive": ("attribute",), "Flesh": ("life",), "Neural": ("mana",),
    "Carapace": ("defences", "armour", "evasion", "energy_shield"), "Uul-Netol's": ("physical",),
    "Xoph's": ("fire",), "Tul's": ("cold",), "Esh's": ("lightning",), "Chayula's": ("chaos",),
    "Reaver": ("attack",), "Sibilant": ("caster",), "Skittering": ("speed",), "Necrotic": ("minion",),
}

BONE_SLOTS = {"Jawbone": "weapon", "Rib": "armour", "Collarbone": "jewellery", "Cranium": "jewel",
              "Vertebrae": "waystone"}
BONE_GRADES = ("Gnawed", "Preserved", "Ancient", "Altered")

ALDUR_RUNES = {   # rune -> (elements transformed, target element)
    "Breath of Aldur": (("Fire", "Lightning"), "Cold"),
    "Ire of Aldur": (("Fire", "Cold"), "Lightning"),
    "Betrayal of Aldur": (("Fire", "Cold", "Lightning"), "Chaos"),
}

OPERATION_KINDS = (
    "transmute", "augment", "regal", "exalt", "chaos", "annul", "alchemy", "divine", "vaal", "fracture",
    "essence", "chance", "lock", "catalyst", "quality", "artificer", "socket", "desecrate", "reveal", "choose",
    "reroll_reveal", "alloy", "skill", "manual_add", "manual_remove", "manual_values", "force_fracture",
)
FREE_KINDS = ("reveal", "choose", "reroll_reveal", "skill", "manual_add", "manual_remove", "manual_values")

_PREFIX_WORDS = ("Agony", "Apocalypse", "Armageddon", "Beast", "Behemoth", "Blight", "Blood", "Bramble",
                 "Brimstone", "Brood", "Carrion", "Cataclysm", "Chimeric", "Corpse", "Corruption", "Damnation",
                 "Death", "Demon", "Dire", "Dragon", "Dread", "Doom", "Dusk", "Eagle", "Empyrean", "Fate",
                 "Foe", "Gale", "Ghoul", "Gloom", "Glyph", "Golem", "Grim", "Hate", "Havoc", "Honour",
                 "Horror", "Hypnotic", "Kraken", "Loath", "Maelstrom", "Mind", "Miracle", "Morbid", "Oblivion",
                 "Onslaught", "Pain", "Pandemonium", "Phoenix", "Plague", "Rage", "Rapture", "Rune", "Skull",
                 "Sol", "Soul", "Sorrow", "Spirit", "Storm", "Tempest", "Torment", "Vengeance", "Victory",
                 "Viper", "Vortex", "Woe", "Wrath")
_SUFFIX_WORDS = {
    "default": ("Bane", "Bite", "Blast", "Bloom", "Brand", "Call", "Coil", "Crest", "Edge", "Fang", "Grasp",
                "Heart", "Hold", "Knell", "Mark", "Pith", "Roar", "Ruin", "Song", "Spell", "Spiral", "Thirst",
                "Veil", "Ward", "Whorl", "Wind", "Wing"),
}


class Ineligible(ValueError):
    """The operation is not allowed on this item. ``reason`` is shown to the user; nothing changed."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class HistoryError(ValueError):
    """A saved or shared craft history cannot be read."""


# ---------------------------------------------------------------------------------------------------------
# Seeds and rolls
# ---------------------------------------------------------------------------------------------------------

def derive_seed(root: int, counter: int) -> int:
    """Stable 63-bit seed for roll number ``counter`` of a session started with ``root``."""
    digest = hashlib.sha256(f"poe2mt-craft:{int(root)}:{int(counter)}".encode()).digest()
    return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)


def new_seed() -> int:
    return random.SystemRandom().randrange(1, 1 << 31)


def _weighted_choice(rng: random.Random, entries: Sequence[Any], weights: Sequence[float]) -> Any:
    total = float(sum(weights))
    if not entries or total <= 0:
        raise Ineligible("No modifier can roll on this item")
    point = rng.random() * total
    acc = 0.0
    for entry, weight in zip(entries, weights):
        acc += weight
        if point < acc:
            return entry
    return entries[-1]


def _decimals(value: float) -> int:
    text = repr(float(value))
    return 0 if float(value).is_integer() else min(2, len(text.split(".")[1]))


def roll_values(mod: gd.Mod, rng: random.Random) -> tuple:
    values = []
    for low, high in mod.ranges:
        lo, hi = (low, high) if low <= high else (high, low)
        if float(lo).is_integer() and float(hi).is_integer():
            values.append(rng.randint(int(lo), int(hi)))
        else:
            places = max(_decimals(lo), _decimals(hi), 1)
            values.append(round(rng.uniform(lo, hi), places))
    return tuple(values)


_RANGE_RE = re.compile(r"\((-?[\d.]+)-(-?[\d.]+)\)")


def _fmt_value(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


def render_lines(mod: gd.Mod, values: Sequence[Any]) -> tuple[str, ...]:
    """The modifier's lines with rolled numbers substituted for the ``(min-max)`` ranges."""
    lines = list(mod.lines) or [mod.text]
    if not values:
        return tuple(lines)
    count = sum(len(_RANGE_RE.findall(line)) for line in lines)
    if count != len(values):
        return tuple(lines)
    queue = list(values)
    return tuple(_RANGE_RE.sub(lambda _m: _fmt_value(queue.pop(0)), line) for line in lines)


@lru_cache(maxsize=None)
def _tier(mod_id: str, base_id: str) -> int | None:
    try:
        return gd.tier_of(gd.mod(mod_id), gd.base(base_id))
    except (KeyError, LookupError):
        return None


@lru_cache(maxsize=None)
def _tier_count(mod_id: str, base_id: str) -> int:
    try:
        return len(gd.mod_tiers(gd.mod(mod_id), gd.base(base_id))) or 1
    except (KeyError, LookupError):
        return 1


def estimated_weight(mod: gd.Mod, base: gd.Base) -> float:
    """Estimated relative roll weight: the worst tier of a modifier 1000, each better tier x TIER_DECAY."""
    tier = _tier(mod.id, base.id)
    count = _tier_count(mod.id, base.id)
    if tier is None:
        return 1000.0
    return round(1000.0 * TIER_DECAY ** (count - tier), 2)


# ---------------------------------------------------------------------------------------------------------
# Item model
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class RolledMod:
    mod_id: str                       # gamedata mod id; "" for an unrevealed desecrated modifier
    values: tuple = ()
    affix: str = "prefix"             # prefix | suffix | implicit | enchant
    fractured: bool = False
    desecrated: bool = False
    unrevealed: bool = False
    source: str = ""                  # essence | manual | alloy | lord:<name> | import ...

    @property
    def mod(self) -> gd.Mod | None:
        if not self.mod_id:
            return None
        try:
            return gd.mod(self.mod_id)
        except KeyError:
            return None

    def lines(self) -> tuple[str, ...]:
        if self.unrevealed:
            lord = self.source.split(":", 1)[1] + " " if self.source.startswith("lord:") else ""
            return (f"Unrevealed {lord}Desecrated {self.affix.title()}",)
        mod = self.mod
        return render_lines(mod, self.values) if mod else (f"Unknown modifier {self.mod_id}",)

    @property
    def text(self) -> str:
        return " / ".join(self.lines())

    @property
    def level(self) -> int:
        mod = self.mod
        return mod.level if mod else 0

    @property
    def groups(self) -> tuple[str, ...]:
        mod = self.mod
        return mod.groups if mod else ()

    @property
    def kind(self) -> str:
        if self.affix in ("implicit", "enchant"):
            return self.affix
        if self.fractured:
            return "fractured"
        if self.desecrated:
            return "desecrated"
        return "explicit"

    def to_dict(self) -> dict:
        data: dict[str, Any] = {"mod": self.mod_id, "values": list(self.values), "affix": self.affix}
        for name in ("fractured", "desecrated", "unrevealed"):
            if getattr(self, name):
                data[name] = True
        if self.source:
            data["source"] = self.source
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RolledMod":
        return cls(str(data.get("mod") or ""), tuple(data.get("values") or ()), str(data.get("affix") or "prefix"),
                   bool(data.get("fractured")), bool(data.get("desecrated")), bool(data.get("unrevealed")),
                   str(data.get("source") or ""))


@dataclass(frozen=True)
class CraftItem:
    base_id: str
    item_level: int = DEFAULT_ITEM_LEVEL
    rarity: str = "Normal"            # Normal | Magic | Rare | Unique
    explicits: tuple[RolledMod, ...] = ()
    implicits: tuple[RolledMod, ...] = ()
    enchants: tuple[RolledMod, ...] = ()
    quality: int = 0
    catalyst: str = ""                # catalyst name whose quality type the item carries
    sockets: int = 0
    socketed: tuple[str, ...] = ()    # augment names, "" = empty socket
    corrupted: bool = False
    sanctified: bool = False
    locked: bool = False              # Hinekora's Lock: the next result can be foreseen
    destroyed: bool = False
    unique_name: str = ""
    name: str = ""
    granted_skill: str = ""
    reveal_options: tuple[str, ...] = ()
    reveal_index: int = -1
    reveal_rerolls: int = 0
    unresolved: tuple[str, ...] = ()  # imported lines that matched no modifier

    # ---- derived
    @property
    def base(self) -> gd.Base:
        return gd.base(self.base_id)

    @property
    def prefixes(self) -> tuple[RolledMod, ...]:
        return tuple(m for m in self.explicits if m.affix == "prefix")

    @property
    def suffixes(self) -> tuple[RolledMod, ...]:
        return tuple(m for m in self.explicits if m.affix == "suffix")

    def limits(self) -> tuple[int, int]:
        return affix_limits(self.base, self.rarity)

    def open_affixes(self) -> dict[str, int]:
        max_p, max_s = self.limits()
        return {"prefix": max(0, max_p - len(self.prefixes)), "suffix": max(0, max_s - len(self.suffixes))}

    @property
    def fractured(self) -> bool:
        return any(m.fractured for m in self.explicits)

    @property
    def unrevealed(self) -> tuple[int, ...]:
        return tuple(i for i, m in enumerate(self.explicits) if m.unrevealed)

    @property
    def display_name(self) -> str:
        if self.destroyed:
            return "Destroyed item"
        if self.rarity == "Unique" and self.unique_name:
            return self.unique_name
        return self.name or self.base.name

    def to_dict(self) -> dict:
        data: dict[str, Any] = {"base_id": self.base_id, "base": _base_name(self.base_id),
                                "item_level": self.item_level, "rarity": self.rarity,
                                "explicits": [m.to_dict() for m in self.explicits],
                                "implicits": [m.to_dict() for m in self.implicits]}
        if self.enchants:
            data["enchants"] = [m.to_dict() for m in self.enchants]
        for name in ("quality", "catalyst", "sockets", "corrupted", "sanctified", "locked", "destroyed",
                     "unique_name", "name", "granted_skill", "reveal_rerolls"):
            value = getattr(self, name)
            if value:
                data[name] = value
        if self.socketed:
            data["socketed"] = list(self.socketed)
        if self.reveal_options:
            data["reveal_options"] = list(self.reveal_options)
            data["reveal_index"] = self.reveal_index
        if self.unresolved:
            data["unresolved"] = list(self.unresolved)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CraftItem":
        base_id = str(data.get("base_id") or "")
        if not base_id:
            found = gd.find_base(str(data.get("base") or ""))
            if found is None:
                raise HistoryError(f"Unknown base {data.get('base')!r}")
            base_id = found.id
        try:
            gd.base(base_id)
        except KeyError:
            found = gd.find_base(str(data.get("base") or ""))
            if found is None:
                raise HistoryError(f"Unknown base {base_id!r} (game data revision {gd.revision().game_patch})")
            base_id = found.id
        mods = lambda key: tuple(RolledMod.from_dict(m) for m in data.get(key) or ())  # noqa: E731
        return cls(base_id=base_id, item_level=int(data.get("item_level") or DEFAULT_ITEM_LEVEL),
                   rarity=str(data.get("rarity") or "Normal"), explicits=mods("explicits"),
                   implicits=mods("implicits"), enchants=mods("enchants"), quality=int(data.get("quality") or 0),
                   catalyst=str(data.get("catalyst") or ""), sockets=int(data.get("sockets") or 0),
                   socketed=tuple(data.get("socketed") or ()), corrupted=bool(data.get("corrupted")),
                   sanctified=bool(data.get("sanctified")), locked=bool(data.get("locked")),
                   destroyed=bool(data.get("destroyed")), unique_name=str(data.get("unique_name") or ""),
                   name=str(data.get("name") or ""), granted_skill=str(data.get("granted_skill") or ""),
                   reveal_options=tuple(data.get("reveal_options") or ()),
                   reveal_index=int(data.get("reveal_index", -1)),
                   reveal_rerolls=int(data.get("reveal_rerolls") or 0),
                   unresolved=tuple(data.get("unresolved") or ()))


def _base_name(base_id: str) -> str:
    try:
        return gd.base(base_id).name
    except KeyError:
        return base_id


def affix_limits(base: gd.Base, rarity: str) -> tuple[int, int]:
    if rarity == "Magic":
        return (1, 1)
    if rarity == "Rare":
        return (2, 2) if base.cls == "Jewel" else (3, 3)
    return (0, 0)


def max_rarity(base: gd.Base) -> str:
    return "Magic" if base.domain == "flask" else "Rare"


def is_socketable(base: gd.Base) -> bool:
    return "armour" in base.tags or "weapon" in base.tags


def max_sockets(base: gd.Base) -> int:
    if not is_socketable(base):
        return 0
    return 2 if ("body_armour" in base.tags or "twohand" in base.tags or "two_hand_weapon" in base.tags) else 1


def is_craftable(base: gd.Base) -> bool:
    try:
        return bool(gd.eligible_mods(base, 100, "prefix") or gd.eligible_mods(base, 100, "suffix"))
    except (KeyError, LookupError):
        return False


@lru_cache(maxsize=1)
def craftable_bases() -> tuple[gd.Base, ...]:
    """Tradeable, released bases that have an affix pool, sorted by class then name."""
    seen, out = set(), []
    by_class: dict[str, bool] = {}
    for base in gd.bases(tradeable_only=True):
        if base.name in seen or base.cls in ("StackableCurrency", "Map", "TowerAugmentation", "Relic"):
            continue
        if base.cls not in by_class:          # one probe per item class: affix pools follow the class
            by_class[base.cls] = is_craftable(base)
        if by_class[base.cls]:
            seen.add(base.name)
            out.append(base)
    return tuple(sorted(out, key=lambda b: (gd.class_name(b.cls), b.name)))


def craft_category(base: gd.Base | str | None) -> str:
    """Community Crafts category of a base."""
    if base is None:
        return "Other"
    if isinstance(base, str):
        base = gd.find_base(base) or gd.resolve_base(base)
        if base is None:
            return "Other"
    tags = set(base.tags)
    if base.cls in ("Ring", "Amulet", "Belt"):
        return "Jewellery"
    if base.cls == "Jewel":
        return "Jewels"
    if base.domain == "flask" or base.cls in ("LifeFlask", "ManaFlask", "UtilityFlask"):
        return "Flasks & Charms"
    if "weapon" in tags or base.cls in ("Quiver",):
        return "Weapons"
    if "armour" in tags or base.cls in ("Focus", "Shield", "Buckler"):
        return "Armour"
    if base.cls == "Map":
        return "Waystones"
    return "Other"


CRAFT_CATEGORIES = ("Weapons", "Armour", "Jewellery", "Jewels", "Flasks & Charms", "Waystones", "Other")


def create_item(base: gd.Base | str, item_level: int = DEFAULT_ITEM_LEVEL, *, seed: int = 0) -> CraftItem:
    """A fresh Normal item with rolled implicits."""
    if isinstance(base, str):
        found = gd.find_base(base) or gd.resolve_base(base)
        if found is None:
            raise LookupError(f"Unknown base {base!r}")
        base = found
    rng = random.Random(derive_seed(seed, -1))
    implicits = []
    for mod_id in base.implicits:
        try:
            mod = gd.mod(mod_id)
        except KeyError:
            continue
        implicits.append(RolledMod(mod.id, roll_values(mod, rng), "implicit"))
    level = max(1, min(100, int(item_level)))
    return CraftItem(base_id=base.id, item_level=level, implicits=tuple(implicits))


# ---------------------------------------------------------------------------------------------------------
# Modifier pool
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class PoolEntry:
    mod: gd.Mod
    affix: str
    tier: int | None
    weight: float                     # relative weight in the chosen weight mode (0 = blocked)
    chance: float                     # share of all rollable weight of the same pool, 0..1
    blocked: str = ""                 # why it cannot roll right now ("" = can roll)

    @property
    def family(self) -> str:
        return self.mod.type


def _extra_tags(item: CraftItem) -> tuple[str, ...]:
    tags: list[str] = []
    for rolled in item.explicits:
        mod = rolled.mod
        if mod:
            tags.extend(mod.adds_tags)
    return tuple(dict.fromkeys(tags))


def _catalyst_tags(name: str) -> tuple[str, ...]:
    if not name:
        return ()
    core = name.replace("Refined ", "").replace(" Catalyst", "")
    return CATALYST_TAGS.get(core, ())


def mod_pool(item: CraftItem, affix: str | None = None, *, weights: str = "estimated", min_level: int = 0,
             max_level: int | None = None, domain: str | None = None, lord: str = "",
             homogenise: bool = False, catalysing: bool = False, include_blocked: bool = False) -> list[PoolEntry]:
    """Every modifier that could roll on ``item`` (``affix`` None = prefixes and suffixes).

    Blocked entries (group already present, affix side full, level too low) are included with a reason
    when ``include_blocked``; otherwise only rollable ones. ``chance`` is relative to the rollable set.
    """
    base = item.base
    open_slots = item.open_affixes() if item.rarity in ("Magic", "Rare") else {"prefix": 1, "suffix": 1}
    sides = (affix,) if affix else ("prefix", "suffix")
    present = {g for m in item.explicits for g in m.groups}
    homog_tags = set()
    if homogenise:
        for rolled in item.explicits:
            mod = rolled.mod
            if mod:
                homog_tags.update(mod.tags)
    cat_tags = set(_catalyst_tags(item.catalyst))
    out: list[PoolEntry] = []
    for side in sides:
        try:
            mods = gd.eligible_mods(base, item.item_level, side, domain=domain, extra_tags=_extra_tags(item))
        except (KeyError, LookupError):
            mods = ()
        for mod in mods:
            if mod.essence_only:
                continue
            reason = ""
            if present.intersection(mod.groups):
                reason = "Modifier group already on the item"
            elif open_slots.get(side, 0) <= 0:
                reason = f"No open {side} slot"
            elif mod.level < min_level:
                reason = f"Below minimum modifier level {min_level}"
            elif max_level is not None and mod.level > max_level:
                reason = f"Above modifier level {max_level}"
            elif lord and lord.lower() not in mod.name.lower():
                reason = f"Not a {lord} modifier"
            elif homogenise and not homog_tags.intersection(mod.tags):
                reason = "Shares no type with existing modifiers"
            if reason and not include_blocked:
                continue
            weight = 1.0 if weights == "uniform" else estimated_weight(mod, base)
            if cat_tags and cat_tags.intersection(mod.tags) and item.quality:
                factor = (1 + item.quality * CATALYSING_FACTOR) if catalysing else (1 + item.quality / 100)
                weight *= factor
            out.append(PoolEntry(mod, side, _tier(mod.id, base.id), 0.0 if reason else weight, 0.0, reason))
    total = sum(e.weight for e in out)
    return [replace(e, chance=(e.weight / total if total else 0.0)) for e in out]


def pool_summary(item: CraftItem, *, weights: str = "estimated") -> dict[str, Any]:
    """Counts for the pool browser header: rollable families and modifiers per side."""
    entries = mod_pool(item, weights=weights, include_blocked=True)
    out: dict[str, Any] = {}
    for side in ("prefix", "suffix"):
        side_entries = [e for e in entries if e.affix == side]
        out[side] = {"mods": len(side_entries), "rollable": sum(1 for e in side_entries if not e.blocked),
                     "families": len({e.family for e in side_entries})}
    return out


# ---------------------------------------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Operation:
    kind: str
    currency: str = ""                # item consumed ("Greater Chaos Orb", essence, bone, rune, catalyst ...)
    omens: tuple[str, ...] = ()
    target: str = ""                  # mod id (manual/alloy), skill name
    index: int = -1                   # modifier / socket / reveal option index
    values: tuple = ()                # manual values

    @property
    def label(self) -> str:
        names = {"reveal": "Reveal desecrated modifier", "choose": "Choose revealed modifier",
                 "reroll_reveal": "Reroll revealed options (Abyssal Echoes)", "skill": "Choose granted skill",
                 "manual_add": "Manual: add modifier", "manual_remove": "Manual: remove modifier",
                 "manual_values": "Manual: set values", "force_fracture": "Force Fracture"}
        text = names.get(self.kind) or self.currency or self.kind.title()
        if self.kind == "alloy" and self.currency:
            text = self.currency
        if self.omens:
            text += " + " + ", ".join(o.replace("Omen of ", "").replace("the ", "") for o in self.omens)
        return text

    def to_dict(self) -> dict:
        data: dict[str, Any] = {"kind": self.kind}
        if self.currency:
            data["currency"] = self.currency
        if self.omens:
            data["omens"] = list(self.omens)
        if self.target:
            data["target"] = self.target
        if self.index >= 0:
            data["index"] = self.index
        if self.values:
            data["values"] = list(self.values)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Operation":
        kind = str(data.get("kind") or "")
        if kind not in OPERATION_KINDS:
            raise HistoryError(f"Unknown operation {kind!r}")
        return cls(kind, str(data.get("currency") or ""), tuple(data.get("omens") or ()),
                   str(data.get("target") or ""), int(data.get("index", -1)), tuple(data.get("values") or ()))


def currency_op(name: str, omens: Iterable[str] = ()) -> Operation:
    """Operation for a currency item by name (orbs, essences, bones, catalysts, runes, alloys)."""
    omens = tuple(omens)
    if name in CURRENCY_RULES:
        return Operation(CURRENCY_RULES[name][0], name, omens)
    if gd.find_essence(name) is not None:
        return Operation("essence", name, omens)
    if bone_slot(name):
        return Operation("desecrate", name, omens)
    if name.endswith("Catalyst"):
        return Operation("catalyst", name, omens)
    if name.endswith("Alloy"):
        return Operation("alloy", name, omens)
    if gd.find_augment(name) is not None:
        return Operation("socket", name, omens)
    raise LookupError(f"{name!r} is not a crafting item this simulator knows")


def bone_slot(name: str) -> str:
    parts = name.split()
    if len(parts) == 2 and parts[0] in BONE_GRADES and parts[1] in BONE_SLOTS:
        return BONE_SLOTS[parts[1]]
    return ""


def _bone_fits(slot: str, base: gd.Base) -> bool:
    tags = set(base.tags)
    if slot == "weapon":
        return "weapon" in tags or base.cls == "Quiver"
    if slot == "armour":
        return "armour" in tags
    if slot == "jewellery":
        return base.cls in ("Ring", "Amulet", "Belt")
    if slot == "jewel":
        return base.cls == "Jewel"
    if slot == "waystone":
        return base.cls == "Map"
    return False


def _quality_fits(currency: str, base: gd.Base) -> bool:
    if currency == "Armourer's Scrap":
        return "armour" in base.tags
    if currency == "Blacksmith's Whetstone":
        return bool(base.is_martial_weapon)
    if currency == "Arcanist's Etcher":
        return base.cls in ("Wand", "Staff", "Sceptre")
    if currency == "Glassblower's Bauble":
        return base.domain == "flask"
    return False


def quality_currency_for(base: gd.Base) -> str:
    for name in ("Armourer's Scrap", "Blacksmith's Whetstone", "Arcanist's Etcher", "Glassblower's Bauble"):
        if _quality_fits(name, base):
            return name
    return ""


def _min_level(op: Operation) -> int:
    return CURRENCY_RULES.get(op.currency, ("", 0))[1]


def _removable(item: CraftItem, op: Operation) -> list[int]:
    idx = [i for i, m in enumerate(item.explicits) if not m.fractured]
    if "Omen of Light" in op.omens:
        idx = [i for i in idx if item.explicits[i].desecrated]
    if "Omen of Sinistral Annulment" in op.omens or "Omen of Sinistral Erasure" in op.omens \
            or "Omen of Sinistral Crystallisation" in op.omens:
        idx = [i for i in idx if item.explicits[i].affix == "prefix"]
    if "Omen of Dextral Annulment" in op.omens or "Omen of Dextral Erasure" in op.omens \
            or "Omen of Dextral Crystallisation" in op.omens:
        idx = [i for i in idx if item.explicits[i].affix == "suffix"]
    return idx


def _side_filter(op: Operation) -> str | None:
    for omen in op.omens:
        if omen.startswith("Omen of Sinistral") and ("Exaltation" in omen or "Coronation" in omen
                                                     or "Necromancy" in omen):
            return "prefix"
        if omen.startswith("Omen of Dextral") and ("Exaltation" in omen or "Coronation" in omen
                                                   or "Necromancy" in omen):
            return "suffix"
    return None


def validate(item: CraftItem, op: Operation) -> str | None:
    """Why ``op`` cannot be used on ``item`` (``None`` = allowed). Never raises for bad input."""
    try:
        return _validate(item, op)
    except (KeyError, LookupError) as exc:
        return f"Unknown game data: {exc}"


def _validate(item: CraftItem, op: Operation) -> str | None:  # noqa: C901 - one rule table, read top-down
    kind = op.kind
    if kind not in OPERATION_KINDS:
        return f"Unknown operation {kind!r}"
    base = item.base
    if item.destroyed:
        return "The item was destroyed"
    # omens
    seen_sides = set()
    for omen in op.omens:
        kinds = OMEN_RULES.get(omen)
        if kinds is None:
            return f"{omen} does not affect crafting"
        if kind not in kinds:
            return f"{omen} does not affect {op.label.split(' + ')[0]}"
        side = "s" if "Sinistral" in omen else "d" if "Dextral" in omen else ""
        if side:
            seen_sides.add(side)
    if len(seen_sides) > 1:
        return "Sinistral and Dextral omens cancel each other out"
    if len(set(op.omens)) != len(op.omens):
        return "The same omen twice has no extra effect"
    if item.reveal_options and kind not in ("choose", "reroll_reveal"):
        return "Choose one of the revealed modifiers first"
    if kind in ("choose", "reroll_reveal"):
        if not item.reveal_options:
            return "Nothing is being revealed"
        if kind == "choose" and not 0 <= op.index < len(item.reveal_options):
            return "Pick one of the revealed options"
        if kind == "reroll_reveal" and item.reveal_rerolls <= 0:
            return "No reroll available (needs Omen of Abyssal Echoes on the desecration)"
        return None
    if kind == "reveal":
        if not item.unrevealed:
            return "The item has no unrevealed desecrated modifier"
        return None
    if kind.startswith("manual_") or kind == "skill":
        return _validate_manual(item, op)
    if item.sanctified:
        return "Sanctified items cannot be modified"
    if item.corrupted:
        return "Corrupted items cannot be modified"
    if kind == "lock":
        return "The item already foresees its next result" if item.locked else None
    rarity = item.rarity
    unique = rarity == "Unique"
    if unique and kind not in ("divine", "vaal", "quality", "artificer", "socket", "lock"):
        return "Unique items cannot be changed with this"
    open_slots = item.open_affixes()
    side = _side_filter(op)
    if kind == "transmute":
        if rarity != "Normal":
            return "Needs a Normal item"
        return _pool_check(item, op, replace(item, rarity="Magic"), side)
    if kind == "augment":
        if rarity != "Magic":
            return "Needs a Magic item"
        if not any(open_slots.values()):
            return "The item has no open affix"
        return _pool_check(item, op, item, side)
    if kind == "regal":
        if rarity != "Magic":
            return "Needs a Magic item"
        if max_rarity(base) != "Rare":
            return f"{gd.class_name(base.cls)} cannot be Rare"
        return _pool_check(item, op, replace(item, rarity="Rare"), side,
                           homogenise="Omen of Homogenising Coronation" in op.omens)
    if kind == "alchemy":
        if rarity not in ("Normal", "Magic"):
            return "Needs a Normal or Magic item"
        if max_rarity(base) != "Rare":
            return f"{gd.class_name(base.cls)} cannot be Rare"
        return None
    if kind == "exalt":
        if rarity != "Rare":
            return "Needs a Rare item"
        need = 2 if "Omen of Greater Exaltation" in op.omens else 1
        free = open_slots[side] if side else sum(open_slots.values())
        if free < need:
            return "The item has no open affix" if need == 1 else "Needs two open affixes"
        if "Omen of Catalysing Exaltation" in op.omens and not (item.catalyst and item.quality):
            return "Omen of Catalysing Exaltation needs catalyst quality on the item"
        return _pool_check(item, op, item, side, homogenise="Omen of Homogenising Exaltation" in op.omens)
    if kind in ("chaos", "alloy"):
        if rarity != "Rare":
            return "Needs a Rare item"
        if not _removable(item, op):
            return "No modifier can be removed (fractured or filtered by the omen)"
        if kind == "alloy":
            if not op.target:
                return "Pick the guaranteed modifier for this alloy in the modifier pool"
            try:
                gd.mod(op.target)
            except KeyError:
                return "Unknown modifier"
        return None
    if kind == "annul":
        if rarity not in ("Magic", "Rare"):
            return "Needs a Magic or Rare item"
        removable = _removable(item, op)
        if not removable:
            return "No modifier can be removed (fractured or filtered by the omen)"
        if "Omen of Greater Annulment" in op.omens and len(removable) < 2:
            return "Omen of Greater Annulment needs two removable modifiers"
        return None
    if kind == "divine":
        if "Omen of the Blessed" in op.omens:
            return None if any(m.mod and m.mod.has_range for m in item.implicits) else "No implicit with a range"
        if "Omen of Sanctification" in op.omens and rarity != "Rare":
            return "Sanctification needs a Rare item"
        rollable = [m for m in item.explicits + item.implicits if m.mod and m.mod.has_range and not m.fractured]
        if not rollable and not unique:
            return "No modifier has a value range"
        return None
    if kind == "vaal":
        return None
    if kind in ("fracture", "force_fracture"):
        if rarity != "Rare":
            return "Needs a Rare item"
        if item.fractured:
            return "The item already has a fractured modifier"
        if kind == "fracture" and len(item.explicits) < 4:
            return "Needs at least 4 modifiers"
        if kind == "force_fracture":
            if not 0 <= op.index < len(item.explicits) or item.explicits[op.index].unrevealed:
                return "Pick a revealed modifier to fracture"
        return None
    if kind == "essence":
        return _validate_essence(item, op)
    if kind == "chance":
        if rarity != "Normal":
            return "Needs a Normal item"
        if not gd.uniques_for_base(base):
            return "No unique item uses this base"
        return None
    if kind == "catalyst":
        if base.cls not in ("Ring", "Amulet"):
            return "Catalysts work on rings and amulets"
        if not _catalyst_tags(op.currency):
            return f"Unknown catalyst {op.currency!r}"
        if item.catalyst == op.currency and item.quality >= MAX_QUALITY:
            return "Already at maximum catalyst quality"
        return None
    if kind == "quality":
        if not _quality_fits(op.currency, base):
            return f"{op.currency} does not work on {gd.class_name(base.cls, plural=True)}"
        if item.quality >= MAX_QUALITY:
            return "Already at maximum quality"
        return None
    if kind == "artificer":
        if not is_socketable(base):
            return "Only martial weapons, wands, staves and armour take augment sockets"
        if item.sockets >= max_sockets(base):
            return f"Already at the maximum of {max_sockets(base)} socket(s)"
        return None
    if kind == "socket":
        aug = gd.find_augment(op.currency)
        if aug is None:
            return f"Unknown socketable {op.currency!r}"
        if item.sockets <= 0:
            return "The item has no augment socket (use an Artificer's Orb)"
        slot = _socket_index(item, op)
        if slot < 0:
            return "No empty socket"
        if item.socketed[slot:slot + 1] and item.socketed[slot] in ALDUR_RUNES:
            return f"{item.socketed[slot]} cannot be replaced"
        if gd.augment_effect(aug, base) is None:
            return f"{aug.name} has no effect on {gd.class_name(base.cls, plural=True)}"
        if aug.name in ALDUR_RUNES and rarity != "Rare":
            return f"{aug.name} needs a Rare weapon"
        return None
    if kind == "desecrate":
        slot = bone_slot(op.currency)
        if not slot:
            return f"Unknown bone {op.currency!r}"
        if not _bone_fits(slot, base):
            return f"{op.currency} does not fit {gd.class_name(base.cls, plural=True)}"
        if rarity != "Rare":
            return "Needs a Rare item"
        if op.currency.startswith("Gnawed") and item.item_level > GNAWED_MAX_ITEM_LEVEL:
            return f"Gnawed bones work on items up to item level {GNAWED_MAX_ITEM_LEVEL}"
        if any(m.desecrated for m in item.explicits) and "Omen of Putrefaction" not in op.omens:
            return "The item already has a desecrated modifier"
        lord = next((LORD_OMENS[o] for o in op.omens if o in LORD_OMENS), "")
        if lord and not (base.cls in ("Ring", "Amulet", "Belt") or "weapon" in base.tags):
            return "Lord omens work on weapons and jewellery"
        if "Omen of Putrefaction" in op.omens:
            return None
        free = open_slots[side] if side else sum(open_slots.values())
        if free <= 0:
            return "The item has no open affix"
        if not _desecrated_pool(item, side, lord=lord, min_level=_bone_min_level(op)):
            return "No desecrated modifier can roll on this base"
        return None
    return f"Unsupported operation {kind!r}"


def _validate_manual(item: CraftItem, op: Operation) -> str | None:
    kind = op.kind
    if kind == "skill":
        names = granted_skill_choices(item.base)
        if not names:
            return "This base grants no skill choice"
        if op.target not in names:
            return "Pick one of the base's skills"
        return None
    if kind == "manual_add":
        try:
            mod = gd.mod(op.target)
        except KeyError:
            return "Pick a modifier from the pool"
        side = mod.affix
        if side not in ("prefix", "suffix"):
            return "Only prefixes and suffixes can be added"
        probe = item if item.rarity in ("Magic", "Rare") else replace(item, rarity="Magic")
        if probe.rarity == "Magic" and probe.open_affixes()[side] <= 0 and max_rarity(item.base) == "Rare":
            probe = replace(probe, rarity="Rare")
        if probe.open_affixes()[side] <= 0:
            return f"No open {side} slot"
        if {g for m in item.explicits for g in m.groups}.intersection(mod.groups):
            return "Modifier group already on the item"
        eligible = {m.id for m in gd.eligible_mods(item.base, 100, side, extra_tags=_extra_tags(item))} | \
            {m.id for m in gd.eligible_mods(item.base, 100, side, domain="desecrated")}
        if mod.id not in eligible:
            return f"{mod.text} cannot roll on {item.base.name}"
        return None
    if not 0 <= op.index < len(item.explicits):
        return "Pick a modifier"
    if kind == "manual_values":
        rolled = item.explicits[op.index]
        if rolled.unrevealed or not rolled.mod:
            return "Reveal the modifier first"
        if len(op.values) != len(rolled.mod.ranges):
            return f"Needs {len(rolled.mod.ranges)} value(s)"
    return None


def _validate_essence(item: CraftItem, op: Operation) -> str | None:
    essence = gd.find_essence(op.currency)
    if essence is None:
        return f"Unknown essence {op.currency!r}"
    upgrade = essence.tier in ("lesser", "normal", "greater")
    if upgrade and item.rarity != "Magic":
        return "Needs a Magic item"
    if not upgrade and item.rarity != "Rare":
        return "Needs a Rare item"
    if any(o.endswith("Crystallisation") for o in op.omens) and upgrade:
        return "Crystallisation omens only affect Perfect and Corrupted essences"
    if max_rarity(item.base) != "Rare":
        return f"{gd.class_name(item.base.cls)} cannot be Rare"
    if essence.type == "Abyss" or not essence.mods:
        open_after = replace(item, rarity="Rare").open_affixes()
        if upgrade and not any(open_after.values()):
            return "The item has no open affix"
        return None
    mod = gd.essence_mod(essence, item.base)
    if mod is None:
        return f"{essence.name} cannot be used on {gd.class_name(item.base.cls, plural=True)}"
    others = [m for m in item.explicits]
    if upgrade:
        after = replace(item, rarity="Rare")
        if after.open_affixes().get(mod.affix or "prefix", 0) <= 0:
            return f"No open {mod.affix} slot for the essence modifier"
        if {g for m in others for g in m.groups}.intersection(mod.groups):
            return "The item already has a modifier of this group"
        return None
    if not _removable(item, op):
        return "No modifier can be removed"
    return None


def _pool_check(item: CraftItem, op: Operation, probe: CraftItem, side: str | None, *,
                homogenise: bool = False) -> str | None:
    if not mod_pool(probe, side, min_level=_min_level(op), homogenise=homogenise):
        if _min_level(op) > item.item_level:
            return f"Item level {item.item_level} is below the minimum modifier level {_min_level(op)}"
        return "No modifier can roll with these restrictions"
    return None


def _socket_index(item: CraftItem, op: Operation) -> int:
    filled = list(item.socketed) + [""] * (item.sockets - len(item.socketed))
    if 0 <= op.index < item.sockets:
        return op.index
    for i, name in enumerate(filled):
        if not name:
            return i
    return -1


def _bone_min_level(op: Operation) -> int:
    return ANCIENT_MIN_MOD_LEVEL if op.currency.startswith("Ancient") else 0


def _desecrated_pool(item: CraftItem, side: str | None, *, lord: str = "", min_level: int = 0,
                     ignore_open: bool = False) -> list[gd.Mod]:
    present = {g for m in item.explicits for g in m.groups}
    open_slots = item.open_affixes()
    out = []
    for s in ((side,) if side else ("prefix", "suffix")):
        if not ignore_open and open_slots.get(s, 0) <= 0:
            continue
        try:
            mods = gd.eligible_mods(item.base, item.item_level, s, domain="desecrated")
        except (KeyError, LookupError):
            mods = ()
        for mod in mods:
            if present.intersection(mod.groups) or mod.level < min_level:
                continue
            if lord and lord.lower() not in mod.name.lower():
                continue
            out.append(mod)
    return out


def granted_skill_choices(base: gd.Base) -> tuple[str, ...]:
    names = []
    for gem_id in base.skills:
        gem = gd.find_gem(gem_id)
        if gem is not None:
            names.append(gem.name)
    return tuple(names)


@dataclass(frozen=True)
class Outcome:
    item: CraftItem
    consumed: tuple[tuple[str, int], ...]
    message: str
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()


class _Roller:
    """Mutable working copy used while resolving one operation."""

    def __init__(self, item: CraftItem, op: Operation, rng: random.Random, weights: str):
        self.item = item
        self.op = op
        self.rng = rng
        self.weights = weights
        self.added: list[str] = []
        self.removed: list[str] = []

    def roll(self, mod: gd.Mod, **flags: Any) -> RolledMod:
        return RolledMod(mod.id, roll_values(mod, self.rng), mod.affix or "prefix", **flags)

    def add_random(self, side: str | None = None, *, min_level: int = 0, homogenise: bool = False,
                   catalysing: bool = False) -> RolledMod:
        entries = mod_pool(self.item, side, weights=self.weights, min_level=min_level, homogenise=homogenise,
                           catalysing=catalysing)
        entry = _weighted_choice(self.rng, entries, [e.weight for e in entries])
        rolled = self.roll(entry.mod)
        self.item = replace(self.item, explicits=self.item.explicits + (rolled,))
        self.added.append(rolled.text)
        return rolled

    def add(self, mod: gd.Mod, **flags: Any) -> RolledMod:
        rolled = self.roll(mod, **flags)
        self.item = replace(self.item, explicits=self.item.explicits + (rolled,))
        self.added.append(rolled.text)
        return rolled

    def remove_random(self, candidates: Sequence[int] | None = None, *, lowest: bool = False) -> RolledMod:
        idx = list(candidates if candidates is not None else _removable(self.item, self.op))
        if not idx:
            raise Ineligible("No modifier can be removed")
        if lowest:
            low = min(self.item.explicits[i].level for i in idx)
            idx = [i for i in idx if self.item.explicits[i].level == low]
        pick = idx[int(self.rng.random() * len(idx)) % len(idx)]
        rolled = self.item.explicits[pick]
        self.item = replace(self.item, explicits=self.item.explicits[:pick] + self.item.explicits[pick + 1:])
        self.removed.append(rolled.text)
        return rolled

    def name_item(self) -> None:
        item = self.item
        if item.rarity == "Magic":
            pre = next((m.mod.name for m in item.prefixes if m.mod), "")
            suf = next((m.mod.name for m in item.suffixes if m.mod), "")
            self.item = replace(item, name=" ".join(p for p in (pre, item.base.name, suf) if p))
        elif item.rarity == "Rare" and (not item.name or item.name.endswith(item.base.name)):
            first = _PREFIX_WORDS[int(self.rng.random() * len(_PREFIX_WORDS))]
            words = _SUFFIX_WORDS["default"]
            self.item = replace(item, name=f"{first} {words[int(self.rng.random() * len(words))]}")


def apply_operation(item: CraftItem, op: Operation, seed: int, *, weights: str = "estimated") -> Outcome:
    """Resolve ``op`` on ``item`` with a deterministic RNG. Raises :class:`Ineligible` (nothing changed)."""
    reason = validate(item, op)
    if reason:
        raise Ineligible(reason)
    rng = random.Random(seed)
    work = _Roller(item, op, rng, weights)
    message = _resolve(work)
    result = work.item
    if item.locked and op.kind not in ("lock",) and op.kind not in FREE_KINDS:
        result = replace(result, locked=False)
    consumed = _consumed(item, op)
    return Outcome(result, consumed, message, tuple(work.added), tuple(work.removed))


def _consumed(item: CraftItem, op: Operation) -> tuple[tuple[str, int], ...]:
    if op.kind in FREE_KINDS:
        return tuple((o, 1) for o in op.omens)
    out: list[tuple[str, int]] = []
    if op.kind == "quality":
        step = QUALITY_STEP.get(item.rarity, 1)
        out.append((op.currency, max(1, math.ceil((MAX_QUALITY - item.quality) / step))))
    elif op.kind == "catalyst":
        step = CATALYST_QUALITY_STEP["refined" if op.currency.startswith("Refined") else "normal"]
        current = item.quality if item.catalyst == op.currency else 0
        out.append((op.currency, max(1, math.ceil((MAX_QUALITY - current) / step))))
    elif op.kind == "force_fracture":
        out.append(("Fracturing Orb", 1))
    elif op.currency:
        out.append((op.currency, 1))
    out.extend((o, 1) for o in op.omens)
    return tuple(out)


def _resolve(w: _Roller) -> str:  # noqa: C901 - dispatch on operation kind
    op, item = w.op, w.item
    kind = op.kind
    side = _side_filter(op)
    min_level = _min_level(op)
    if kind == "lock":
        w.item = replace(item, locked=True)
        return "The item foresees the result of the next currency"
    if kind == "transmute":
        w.item = replace(item, rarity="Magic")
        w.add_random(side, min_level=min_level)
        w.name_item()
        return "Upgraded to Magic"
    if kind == "augment":
        w.add_random(side, min_level=min_level)
        w.name_item()
        return "Added a modifier"
    if kind == "regal":
        w.item = replace(item, rarity="Rare", name="")
        w.add_random(side, min_level=min_level, homogenise="Omen of Homogenising Coronation" in op.omens)
        w.name_item()
        return "Upgraded to Rare"
    if kind == "alchemy":
        w.item = replace(item, rarity="Rare", name="", explicits=tuple(m for m in item.explicits if m.fractured))
        if item.explicits:
            w.removed.extend(m.text for m in item.explicits if not m.fractured)
        max_p, max_s = w.item.limits()
        if "Omen of Sinistral Alchemy" in op.omens:
            plan = ["prefix"] * max_p + ["suffix"] * (4 - max_p)
        elif "Omen of Dextral Alchemy" in op.omens:
            plan = ["suffix"] * max_s + ["prefix"] * (4 - max_s)
        else:
            plan = [None] * 4
        for wanted in plan:
            target = wanted if wanted and w.item.open_affixes()[wanted] > 0 else None
            if not any(w.item.open_affixes().values()):
                break
            w.add_random(target)
        w.name_item()
        return "Upgraded to Rare with 4 modifiers"
    if kind == "exalt":
        count = 2 if "Omen of Greater Exaltation" in op.omens else 1
        catalysing = "Omen of Catalysing Exaltation" in op.omens
        for _ in range(count):
            w.add_random(side, min_level=min_level, homogenise="Omen of Homogenising Exaltation" in op.omens,
                         catalysing=catalysing)
        if catalysing:
            w.item = replace(w.item, quality=0, catalyst="")
        return "Added two modifiers" if count == 2 else "Added a modifier"
    if kind == "chaos":
        w.remove_random(lowest="Omen of Whittling" in op.omens)
        w.add_random(min_level=min_level)
        return "Rerolled one modifier"
    if kind == "alloy":
        mod = gd.mod(op.target)
        w.remove_random()
        if mod_pool_blocked(w.item, mod):
            raise Ineligible(f"{mod.text} cannot be added after the removal ({mod_pool_blocked(w.item, mod)})")
        w.add(mod, source="alloy")
        return "Removed a modifier and added the guaranteed one"
    if kind == "annul":
        w.remove_random()
        if "Omen of Greater Annulment" in op.omens:
            w.remove_random()
        if w.item.rarity == "Magic":
            w.name_item()
        return "Removed two modifiers" if "Omen of Greater Annulment" in op.omens else "Removed a modifier"
    if kind == "divine":
        blessed = "Omen of the Blessed" in op.omens
        reroll = lambda m: replace(m, values=roll_values(m.mod, w.rng)) if (m.mod and m.mod.has_range and not m.fractured) else m  # noqa: E731,E501
        implicits = tuple(reroll(m) for m in item.implicits)
        explicits = item.explicits if blessed else tuple(reroll(m) for m in item.explicits)
        w.item = replace(item, implicits=implicits, explicits=explicits)
        if "Omen of Sanctification" in op.omens:
            w.item = replace(w.item, sanctified=True)
            return "Rerolled values and Sanctified the item"
        return "Rerolled implicit values" if blessed else "Rerolled modifier values"
    if kind == "vaal":
        return _resolve_vaal(w)
    if kind in ("fracture", "force_fracture"):
        if kind == "fracture":
            candidates = [i for i, m in enumerate(item.explicits) if not m.unrevealed]
            pick = candidates[int(w.rng.random() * len(candidates)) % len(candidates)]
        else:
            pick = op.index
        mods = list(item.explicits)
        mods[pick] = replace(mods[pick], fractured=True)
        w.item = replace(item, explicits=tuple(mods))
        return f"Fractured: {mods[pick].text}"
    if kind == "essence":
        return _resolve_essence(w)
    if kind == "chance":
        if w.rng.random() < CHANCE_UNIQUE_RATE or "Omen of the Ancients" in op.omens:
            uniques = gd.uniques_for_base(item.base) if "Omen of the Ancients" not in op.omens else \
                (gd.uniques(item.base.cls) or gd.uniques_for_base(item.base))
            unique = uniques[int(w.rng.random() * len(uniques)) % len(uniques)]
            w.item = replace(item, rarity="Unique", unique_name=unique.name)
            return f"Upgraded to {unique.name}"
        if "Omen of Chance" in op.omens:
            return "No change (Omen of Chance kept the item)"
        w.item = replace(item, destroyed=True)
        return "The item was destroyed"
    if kind == "catalyst":
        w.item = replace(item, catalyst=op.currency, quality=MAX_QUALITY)
        return f"{MAX_QUALITY}% {op.currency.replace(' Catalyst', '')} quality"
    if kind == "quality":
        w.item = replace(item, quality=MAX_QUALITY, catalyst="")
        return f"Quality raised to {MAX_QUALITY}%"
    if kind == "artificer":
        w.item = replace(item, sockets=item.sockets + 1)
        return "Added an augment socket"
    if kind == "socket":
        return _resolve_socket(w)
    if kind == "desecrate":
        return _resolve_desecrate(w)
    if kind == "reveal":
        index = op.index if op.index in item.unrevealed else item.unrevealed[0]
        options = _reveal_options(w, index)
        w.item = replace(item, reveal_options=options, reveal_index=index)
        return f"Revealed {len(options)} option(s): choose one"
    if kind == "reroll_reveal":
        options = _reveal_options(w, item.reveal_index)
        w.item = replace(item, reveal_options=options, reveal_rerolls=item.reveal_rerolls - 1)
        return "Rerolled the revealed options"
    if kind == "choose":
        mod = gd.mod(item.reveal_options[op.index])
        mods = list(item.explicits)
        old = mods[item.reveal_index]
        mods[item.reveal_index] = RolledMod(mod.id, roll_values(mod, w.rng), old.affix, desecrated=True)
        w.item = replace(item, explicits=tuple(mods), reveal_options=(), reveal_index=-1, reveal_rerolls=0)
        w.added.append(mods[item.reveal_index].text)
        return f"Revealed: {mods[item.reveal_index].text}"
    if kind == "skill":
        w.item = replace(item, granted_skill=op.target)
        return f"Granted skill: {op.target}"
    if kind == "manual_add":
        mod = gd.mod(op.target)
        if w.item.rarity == "Normal":
            w.item = replace(w.item, rarity="Magic")
        if w.item.open_affixes()[mod.affix] <= 0:
            w.item = replace(w.item, rarity="Rare", name="")
        rolled = w.roll(mod, source="manual")
        if op.values and len(op.values) == len(mod.ranges):
            rolled = replace(rolled, values=_clamp_values(mod, op.values))
        if mod.domain == "desecrated":
            rolled = replace(rolled, desecrated=True)
        w.item = replace(w.item, explicits=w.item.explicits + (rolled,))
        w.added.append(rolled.text)
        w.name_item()
        return f"Added: {rolled.text}"
    if kind == "manual_remove":
        rolled = item.explicits[op.index]
        w.item = replace(item, explicits=item.explicits[:op.index] + item.explicits[op.index + 1:])
        w.removed.append(rolled.text)
        return f"Removed: {rolled.text}"
    if kind == "manual_values":
        mods = list(item.explicits)
        mods[op.index] = replace(mods[op.index], values=_clamp_values(mods[op.index].mod, op.values))
        w.item = replace(item, explicits=tuple(mods))
        return f"Set: {mods[op.index].text}"
    raise Ineligible(f"Unsupported operation {kind!r}")


def mod_pool_blocked(item: CraftItem, mod: gd.Mod) -> str:
    if {g for m in item.explicits for g in m.groups}.intersection(mod.groups):
        return "group already present"
    if item.open_affixes().get(mod.affix or "prefix", 0) <= 0:
        return f"no open {mod.affix}"
    return ""


def _clamp_values(mod: gd.Mod, values: Sequence[Any]) -> tuple:
    out = []
    for (low, high), value in zip(mod.ranges, values):
        lo, hi = min(low, high), max(low, high)
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = lo
        number = max(lo, min(hi, number))
        out.append(int(number) if float(lo).is_integer() and float(hi).is_integer() else round(number, 2))
    return tuple(out)


def _resolve_vaal(w: _Roller) -> str:
    item = w.item
    outcomes = list(VAAL_OUTCOMES)
    if "Omen of Corruption" in w.op.omens:
        outcomes = [o for o in outcomes if o[0] != "nothing"]
    result = _weighted_choice(w.rng, [o[0] for o in outcomes], [o[1] for o in outcomes])
    item = replace(item, corrupted=True, locked=False)
    if result == "socket" and not is_socketable(item.base):
        result = "enchant"
    if result == "enchant":
        try:
            pool = [m for m in gd.eligible_mods(item.base, item.item_level, "corrupted")
                    if not {g for e in item.enchants for g in e.groups}.intersection(m.groups)]
        except (KeyError, LookupError):
            pool = []
        if pool:
            mod = _weighted_choice(w.rng, pool, [1.0] * len(pool))
            rolled = RolledMod(mod.id, roll_values(mod, w.rng), "enchant")
            w.item = replace(item, enchants=item.enchants + (rolled,))
            w.added.append(rolled.text)
            return f"Corrupted: added {rolled.text}"
        result = "nothing"
    if result == "socket":
        w.item = replace(item, sockets=item.sockets + 1)
        return "Corrupted: added an extra socket"
    if result == "reroll":
        mods = tuple(replace(m, values=roll_values(m.mod, w.rng)) if (m.mod and m.mod.has_range and not m.fractured)
                     else m for m in item.explicits)
        w.item = replace(item, explicits=mods)
        return "Corrupted: modifier values rerolled"
    w.item = item
    return "Corrupted: no other change"


def _resolve_essence(w: _Roller) -> str:
    item, op = w.item, w.op
    essence = gd.find_essence(op.currency)
    upgrade = essence.tier in ("lesser", "normal", "greater")
    if upgrade:
        w.item = replace(item, rarity="Rare", name="")
    else:
        w.remove_random()
    if essence.type == "Abyss" or not essence.mods:
        open_slots = w.item.open_affixes()
        sides = [s for s in ("prefix", "suffix") if open_slots[s] > 0]
        if not sides:
            raise Ineligible("No open affix for the desecrated modifier")
        side = sides[int(w.rng.random() * len(sides)) % len(sides)]
        w.item = replace(w.item, explicits=w.item.explicits + (RolledMod("", (), side, desecrated=True,
                                                                         unrevealed=True, source="essence"),))
        w.added.append(f"Unrevealed Desecrated {side.title()}")
        w.name_item()
        return "Added an unrevealed desecrated modifier"
    mod = gd.essence_mod(essence, item.base)
    blocked = mod_pool_blocked(w.item, mod)
    if blocked:
        raise Ineligible(f"The essence modifier cannot be added ({blocked})")
    w.add(mod, source="essence")
    w.name_item()
    return f"Essence: {w.added[-1]}"


def _resolve_socket(w: _Roller) -> str:
    item, op = w.item, w.op
    aug = gd.find_augment(op.currency)
    slot = _socket_index(item, op)
    filled = list(item.socketed) + [""] * (item.sockets - len(item.socketed))
    replaced = filled[slot]
    filled[slot] = aug.name
    w.item = replace(item, socketed=tuple(filled))
    message = f"Socketed {aug.name}" + (f" (replaced {replaced})" if replaced else "")
    if aug.name in ALDUR_RUNES:
        changed, kept = _aldur_transform(w, *ALDUR_RUNES[aug.name])
        message += f": transformed {changed} modifier(s)" + (f", {kept} had no equivalent" if kept else "")
    return message


def _aldur_transform(w: _Roller, sources: Sequence[str], target: str) -> tuple[int, int]:
    item = w.item
    mods = list(item.explicits)
    changed = kept = 0
    for i, rolled in enumerate(mods):
        mod = rolled.mod
        if not mod or rolled.desecrated or not any(s in mod.text for s in sources):
            continue
        template = mod.template
        for s in sources:
            template = template.replace(s, target)
        tier = _tier(mod.id, item.base_id)
        matches = [m.mod for m in gd.find_mods(template, item.base, affix_only=True)
                   if m.mod.affix == mod.affix and m.mod.id != mod.id]
        matches = [m for m in matches if gd.stat_template(m.text) == gd.stat_template(template)] or matches
        if not matches:
            kept += 1
            continue
        best = min(matches, key=lambda m: abs((_tier(m.id, item.base_id) or 99) - (tier or 99)))
        values = _relative_values(mod, rolled.values, best)
        mods[i] = replace(rolled, mod_id=best.id, values=values, source="aldur")
        changed += 1
    w.item = replace(item, explicits=tuple(mods))
    return changed, kept


def _relative_values(old: gd.Mod, values: Sequence[Any], new: gd.Mod) -> tuple:
    out = []
    for i, (low, high) in enumerate(new.ranges):
        frac = 0.5
        if i < len(old.ranges) and i < len(values):
            lo, hi = old.ranges[i]
            frac = 0.5 if hi == lo else (float(values[i]) - lo) / (hi - lo)
        number = low + (high - low) * max(0.0, min(1.0, frac))
        out.append(int(round(number)) if float(low).is_integer() and float(high).is_integer() else round(number, 2))
    return tuple(out)


def _resolve_desecrate(w: _Roller) -> str:
    item, op = w.item, w.op
    lord = next((LORD_OMENS[o] for o in op.omens if o in LORD_OMENS), "")
    source = f"lord:{lord}" if lord else ("ancient" if op.currency.startswith("Ancient") else "")
    rerolls = 1 if "Omen of Abyssal Echoes" in op.omens else 0
    if "Omen of Putrefaction" in op.omens:
        max_p, max_s = affix_limits(item.base, "Rare")
        keep = tuple(m for m in item.explicits if m.fractured)
        mods = list(keep)
        for side, limit in (("prefix", max_p), ("suffix", max_s)):
            for _ in range(limit - sum(1 for m in keep if m.affix == side)):
                mods.append(RolledMod("", (), side, desecrated=True, unrevealed=True, source=source))
        w.removed.extend(m.text for m in item.explicits if not m.fractured)
        w.item = replace(item, explicits=tuple(mods), corrupted=True, reveal_rerolls=rerolls)
        return f"Replaced all modifiers with {len(mods) - len(keep)} unrevealed ones and corrupted the item"
    side = _side_filter(op)
    open_slots = item.open_affixes()
    sides = [side] if side else [s for s in ("prefix", "suffix") if open_slots[s] > 0
                                 and _desecrated_pool(item, s, lord=lord, min_level=_bone_min_level(op))]
    if not sides:
        raise Ineligible("No open affix for a desecrated modifier")
    pick = sides[int(w.rng.random() * len(sides)) % len(sides)]
    w.item = replace(item, explicits=item.explicits + (RolledMod("", (), pick, desecrated=True, unrevealed=True,
                                                                 source=source),),
                     reveal_rerolls=rerolls)
    w.added.append(f"Unrevealed Desecrated {pick.title()}")
    return f"Added an unrevealed desecrated {pick} (reveal it at the Well of Souls)"


def _reveal_options(w: _Roller, index: int) -> tuple[str, ...]:
    item = w.item
    rolled = item.explicits[index]
    lord = rolled.source.split(":", 1)[1] if rolled.source.startswith("lord:") else ""
    min_level = ANCIENT_MIN_MOD_LEVEL if rolled.source == "ancient" else 0
    others = replace(item, explicits=item.explicits[:index] + item.explicits[index + 1:])
    pool = _desecrated_pool(others, rolled.affix, lord=lord, min_level=min_level, ignore_open=True)
    if not pool and lord:
        pool = _desecrated_pool(others, rolled.affix, min_level=min_level, ignore_open=True)
    if not pool:   # no desecrated modifier: offer regular ones of that side
        pool = [e.mod for e in mod_pool(others, rolled.affix, weights=w.weights)]
    choices: list[str] = []
    candidates = list(pool)
    while candidates and len(choices) < REVEAL_CHOICES:
        mod = _weighted_choice(w.rng, candidates, [1.0] * len(candidates))
        choices.append(mod.id)
        candidates = [m for m in candidates if not set(m.groups).intersection(mod.groups)]
    return tuple(choices)


# ---------------------------------------------------------------------------------------------------------
# Session: steps, branches, replay
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Step:
    id: int
    parent: int | None
    op: Operation | None              # None for the starting item
    seed: int
    item: CraftItem
    consumed: tuple[tuple[str, int], ...] = ()
    message: str = ""
    group: int = 0                    # steps of one grouped repeat share a group id
    created_at: float = 0.0
    note: str = ""

    @property
    def label(self) -> str:
        return self.op.label if self.op else "Starting item"

    def to_dict(self) -> dict:
        data: dict[str, Any] = {"id": self.id, "parent": self.parent, "seed": self.seed,
                                "item": self.item.to_dict(), "message": self.message}
        if self.note:
            data["note"] = self.note
        if self.op:
            data["op"] = self.op.to_dict()
            data["label"] = self.op.label
        if self.consumed:
            data["consumed"] = [[name, qty] for name, qty in self.consumed]
        if self.group:
            data["group"] = self.group
        if self.created_at:
            data["created_at"] = self.created_at
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Step":
        try:
            op = Operation.from_dict(data["op"]) if data.get("op") else None
            return cls(int(data["id"]), None if data.get("parent") is None else int(data["parent"]), op,
                       int(data.get("seed") or 0), CraftItem.from_dict(data["item"]),
                       tuple((str(n), int(q)) for n, q in data.get("consumed") or ()),
                       str(data.get("message") or ""), int(data.get("group") or 0),
                       float(data.get("created_at") or 0.0), str(data.get("note") or ""))
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, HistoryError):
                raise
            raise HistoryError(f"Damaged step: {exc}") from exc


@dataclass(frozen=True)
class StepGroup:
    """Consecutive steps of one grouped repeat (or a single step) for the history timeline."""
    steps: tuple[Step, ...]

    @property
    def first(self) -> Step:
        return self.steps[0]

    @property
    def last(self) -> Step:
        return self.steps[-1]

    @property
    def label(self) -> str:
        if len(self.steps) == 1:
            return self.first.label
        return f"{self.first.label} ×{len(self.steps)}"


@dataclass(frozen=True)
class Branch:
    fork: int                         # the step the branch leaves the current path at
    leaf: int                         # its newest step
    length: int                       # steps after the fork


class CraftSession:
    """A craft as a tree of immutable steps. Applying from an earlier step creates a branch; the
    original line stays intact and can be returned to with :meth:`goto`."""

    def __init__(self, item: CraftItem, seed: int | None = None, *, weights: str = "estimated",
                 clock: Callable[[], float] = time.time):
        self.root_seed = int(seed if seed is not None else new_seed())
        self.weights = weights
        self.clock = clock
        self.steps: dict[int, Step] = {0: Step(0, None, None, self.root_seed, item, created_at=clock())}
        self.current = 0
        self.counter = 0
        self._next_id = 1
        self._next_group = 1
        self.title = ""
        self.notes = ""
        self.parent_craft_id = ""
        self.branched_from_step: int | None = None
        self.credits: list[dict] = []

    # ---- state
    @property
    def item(self) -> CraftItem:
        return self.steps[self.current].item

    @property
    def root(self) -> Step:
        return self.steps[0]

    def next_seed(self) -> int:
        return derive_seed(self.root_seed, self.counter)

    def validate(self, op: Operation) -> str | None:
        return validate(self.item, op)

    def preview(self, op: Operation) -> Outcome:
        """Hinekora's Lock: the result the next commit of ``op`` will have. Needs a locked item."""
        if not self.item.locked:
            raise Ineligible("Use Hinekora's Lock first to foresee results")
        return apply_operation(self.item, op, self.next_seed(), weights=self.weights)

    def apply(self, op: Operation, *, group: int = 0) -> Step:
        seed = self.next_seed()
        outcome = apply_operation(self.item, op, seed, weights=self.weights)
        self.counter += 1
        step = Step(self._next_id, self.current, op, seed, outcome.item, outcome.consumed, outcome.message, group,
                    self.clock())
        self._next_id += 1
        self.steps[step.id] = step
        self.current = step.id
        return step

    def repeat(self, op: Operation, times: int, *, stop: Callable[[CraftItem], bool] | None = None) -> list[Step]:
        """Apply ``op`` up to ``times`` times as one group. Stops early when it becomes ineligible or
        ``stop(item)`` is true. Raises :class:`Ineligible` only when the first application fails."""
        times = max(1, min(MAX_REPEAT, int(times)))
        group = self._next_group
        self._next_group += 1
        done: list[Step] = []
        for _ in range(times):
            try:
                done.append(self.apply(op, group=group))
            except Ineligible:
                if not done:
                    raise
                break
            if stop is not None and stop(self.item):
                break
        return done

    def accept_trial(self, trial: "CraftSession") -> None:
        """Append the selected simulated run to this branch with its original rolls and costs."""
        if trial.root.item != self.item or trial.weights != self.weights:
            raise HistoryError("The item or weight model has changed. Run the trials again.")
        group = self._next_group
        self._next_group += 1
        for step in trial.path()[1:]:
            stored = replace(step, id=self._next_id, parent=self.current, group=group)
            self.steps[stored.id] = stored
            self.current = stored.id
            self._next_id += 1
            self.counter += 1

    def goto(self, step_id: int) -> Step:
        if step_id not in self.steps:
            raise KeyError(step_id)
        self.current = step_id
        return self.steps[step_id]

    def path(self, step_id: int | None = None) -> list[Step]:
        """Steps from the starting item to ``step_id`` (default: current)."""
        out = []
        node: int | None = self.current if step_id is None else step_id
        while node is not None:
            step = self.steps[node]
            out.append(step)
            node = step.parent
        return out[::-1]

    def children(self, step_id: int) -> list[Step]:
        return [s for s in self.steps.values() if s.parent == step_id]

    def leaves(self) -> list[Step]:
        parents = {s.parent for s in self.steps.values()}
        return [s for s in self.steps.values() if s.id not in parents]

    def head(self) -> Step:
        """Newest step below the current one along the most recently created line (for redo)."""
        node = self.steps[self.current]
        while True:
            kids = self.children(node.id)
            if not kids:
                return node
            node = max(kids, key=lambda s: s.id)

    def branches(self) -> list[Branch]:
        """Every line that leaves the current line (current path extended to its head)."""
        line = {s.id for s in self.path(self.head().id)}
        out = []
        for leaf in self.leaves():
            if leaf.id in line:
                continue
            path = self.path(leaf.id)
            fork = max((s.id for s in path if s.id in line), key=lambda i: self.depth(i), default=0)
            out.append(Branch(fork, leaf.id, len(path) - 1 - self.depth(fork)))
        return sorted(out, key=lambda b: (self.depth(b.fork), b.leaf))

    def depth(self, step_id: int) -> int:
        return len(self.path(step_id)) - 1

    def grouped_path(self, step_id: int | None = None) -> list[StepGroup]:
        return group_steps(self.path(step_id))

    def materials(self, step_id: int | None = None) -> dict[str, int]:
        return materials_of(self.path(step_id))

    # ---- persistence
    def to_dict(self) -> dict:
        """The whole tree (local saves)."""
        return {"format": HISTORY_FORMAT, "version": HISTORY_VERSION, "engine": ENGINE_VERSION,
                "game_patch": gd.revision().game_patch, "root_seed": self.root_seed, "weights": self.weights,
                "counter": self.counter, "current": self.current, "title": self.title, "notes": self.notes,
                "parent_craft_id": self.parent_craft_id, "branched_from_step": self.branched_from_step,
                "credits": list(self.credits), "steps": [s.to_dict() for s in self.steps.values()]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CraftSession":
        if not isinstance(data, Mapping) or data.get("format") != HISTORY_FORMAT:
            raise HistoryError("Not a saved craft")
        if int(data.get("version") or 0) > HISTORY_VERSION:
            raise HistoryError("This craft was saved by a newer version of the tool")
        steps = [Step.from_dict(s) for s in data.get("steps") or ()]
        if not steps or steps[0].id != 0:
            raise HistoryError("The craft has no starting item")
        session = cls(steps[0].item, int(data.get("root_seed") or 0), weights=str(data.get("weights") or "estimated"))
        session.steps = {s.id: s for s in steps}
        for s in steps:
            if s.parent is not None and s.parent not in session.steps:
                raise HistoryError(f"Step {s.id} refers to a missing step {s.parent}")
        session.counter = int(data.get("counter") or len(steps) - 1)
        session.current = int(data.get("current") or 0) if int(data.get("current") or 0) in session.steps else 0
        session._next_id = max(session.steps) + 1
        session._next_group = max([s.group for s in steps] + [0]) + 1
        session.title = str(data.get("title") or "")
        session.notes = str(data.get("notes") or "")
        session.parent_craft_id = str(data.get("parent_craft_id") or "")
        bfs = data.get("branched_from_step")
        session.branched_from_step = None if bfs is None else int(bfs)
        session.credits = list(data.get("credits") or [])
        return session


def group_steps(path: Sequence[Step]) -> list[StepGroup]:
    groups: list[list[Step]] = []
    for step in path:
        if groups and step.group and groups[-1][-1].group == step.group:
            groups[-1].append(step)
        else:
            groups.append([step])
    return [StepGroup(tuple(g)) for g in groups]


def materials_of(steps: Iterable[Step]) -> dict[str, int]:
    out: dict[str, int] = {}
    for step in steps:
        for name, qty in step.consumed:
            out[name] = out.get(name, 0) + int(qty)
    return out


# ---- publishing and replay -------------------------------------------------------------------------------

def history_payload(session: CraftSession, step_id: int | None = None) -> dict:
    """Linear history (starting item -> step) in the shape stored by ``core.community`` crafts."""
    path = session.path(step_id)
    root = path[0]
    final = path[-1].item
    base_item = root.item.to_dict()
    base_item.update({"seed": session.root_seed, "engine": ENGINE_VERSION, "weights": session.weights})
    if root.note:
        base_item["step_note"] = root.note
    final_dict = final.to_dict()
    final_dict["display_name"] = final.display_name
    return {"base_item": base_item, "final_item": final_dict,
            "steps": [s.to_dict() for s in path[1:]], "game_version": gd.revision().game_patch}


@dataclass(frozen=True)
class ReplayReport:
    steps: int
    verified: int
    divergent: tuple[int, ...]        # step ids whose re-simulation differs from the stored result
    skipped: tuple[int, ...]          # steps that could not be re-simulated (unknown data, now ineligible)

    @property
    def exact(self) -> bool:
        return not self.divergent and not self.skipped

    @property
    def summary(self) -> str:
        if self.exact:
            return f"All {self.steps} step(s) reproduce exactly with this engine"
        parts = []
        if self.divergent:
            parts.append(f"{len(self.divergent)} step(s) roll differently with this engine or game data")
        if self.skipped:
            parts.append(f"{len(self.skipped)} step(s) could not be re-simulated")
        return "; ".join(parts) + " - the stored results are shown"


def session_from_history(base_item: Mapping[str, Any], steps: Sequence[Mapping[str, Any]], *,
                         upto: int | None = None, verify: bool = True) -> tuple[CraftSession, ReplayReport]:
    """Rebuild a session from a linear history (``history_payload`` or a community craft).

    Stored results are authoritative; ``verify`` re-simulates each step with its seed and reports
    differences. ``upto`` keeps the first N steps (Continue crafting from step N)."""
    if not isinstance(base_item, Mapping):
        found = gd.find_base(str(base_item))
        if found is None:
            raise HistoryError(f"Unknown base {base_item!r}")
        base_item = create_item(found).to_dict()
    root_item = CraftItem.from_dict(base_item)
    seed = int(base_item.get("seed") or 0)
    session = CraftSession(root_item, seed, weights=str(base_item.get("weights") or "estimated"))
    session.steps[0] = replace(session.root, note=str(base_item.get("step_note") or ""))
    rows = list(steps)[: upto if upto is not None else None]
    divergent, skipped = [], []
    parent = 0
    for i, raw in enumerate(rows, start=1):
        if not isinstance(raw, Mapping):
            raise HistoryError(f"Step {i} is damaged")
        stored = Step.from_dict({**raw, "id": i, "parent": parent})
        if verify and stored.op is not None:
            try:
                outcome = apply_operation(session.steps[parent].item, stored.op, stored.seed, weights=session.weights)
                if outcome.item.to_dict() != stored.item.to_dict():
                    divergent.append(i)
            except (Ineligible, KeyError, LookupError):
                skipped.append(i)
        session.steps[i] = stored
        parent = i
    session.current = parent
    session._next_id = parent + 1
    session.counter = len(rows)
    session._next_group = max([s.group for s in session.steps.values()] + [0]) + 1
    return session, ReplayReport(len(rows), len(rows) - len(divergent) - len(skipped), tuple(divergent),
                                 tuple(skipped))


# ---------------------------------------------------------------------------------------------------------
# Costs
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CostLine:
    name: str
    quantity: int
    unit: float | None                # None = no price known
    total: float | None
    source: str = ""                  # e.g. "poe.ninja, 2 h ago" / "Bundled snapshot ..."


@dataclass(frozen=True)
class CostReport:
    currency: str
    lines: tuple[CostLine, ...]
    total: float                      # sum of the known lines only

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(line.name for line in self.lines if line.unit is None)

    @property
    def complete(self) -> bool:
        return not self.missing


PriceFn = Callable[[str], "tuple[float | None, str] | float | None"]


def price_materials(materials: Mapping[str, int] | Iterable[tuple[str, int]], price: PriceFn | None,
                    currency: str = "exalted") -> CostReport:
    """Value consumed materials. ``price(name)`` returns a unit price (or ``(price, source)``) in
    ``currency`` or None when unknown; unknown lines stay listed and are excluded from the total."""
    items = materials.items() if isinstance(materials, Mapping) else materials
    lines, total = [], 0.0
    for name, qty in sorted(items, key=lambda kv: (-kv[1], kv[0])):
        unit, source = None, ""
        if price is not None:
            try:
                got = price(name)
            except Exception:  # noqa: BLE001 - a pricing failure must not break the craft view
                got = None
            if isinstance(got, tuple):
                unit, source = got[0], str(got[1] or "")
            else:
                unit = got
        unit = None if unit is None else float(unit)
        line_total = None if unit is None else unit * qty
        if line_total is not None:
            total += line_total
        lines.append(CostLine(name, int(qty), unit, line_total, source))
    return CostReport(currency, tuple(lines), total)


def material_costs_payload(report: CostReport) -> list[dict]:
    return [{"name": l.name, "quantity": l.quantity, "unit_price": l.unit, "total": l.total,
             "currency": report.currency, "known": l.unit is not None, "source": l.source} for l in report.lines]


# ---------------------------------------------------------------------------------------------------------
# Simulation (Chaos Orb spam etc.)
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SimResult:
    op: Operation
    attempts: int                     # attempts requested
    completed: int                    # attempts actually resolved
    stopped: str                      # "" | reason it stopped early
    hits: int                         # attempts after which the target was met
    first_hit: int | None             # 1-based attempt of the first hit
    family_counts: Mapping[str, int]  # modifier family (type) -> times it was added
    family_labels: Mapping[str, str]  # family -> readable template
    tier_counts: Mapping[int, int]    # tier of added modifiers -> count
    materials: Mapping[str, int]
    final: CraftItem
    chained: bool

    @property
    def hit_rate(self) -> float | None:
        return None if not self.completed else self.hits / self.completed

    @property
    def expected_attempts(self) -> float | None:
        rate = self.hit_rate
        return None if not rate else 1.0 / rate


def target_family(family: str, *, max_tier: int | None = None, min_roll: int | None = None) -> Callable[[CraftItem], bool]:
    """Target predicate: the item has a modifier of ``family`` (mod type), optionally at tier <= max_tier."""
    def check(item: CraftItem) -> bool:
        for rolled in item.explicits:
            mod = rolled.mod
            if mod and mod.type == family:
                if min_roll is not None and (not rolled.values or rolled.values[0] < min_roll):
                    continue
                if max_tier is None:
                    return True
                tier = _tier(mod.id, item.base_id)
                if tier is not None and tier <= max_tier:
                    return True
        return False
    return check


def target_trials(item: CraftItem, op: Operation, target: Callable[[CraftItem], bool], trials: int,
                  limit: int, *, seed: int, weights: str = "estimated",
                  cancelled: Callable[[], bool] = lambda: False) -> tuple[int, float | None, CraftSession | None]:
    """Independent runs from the same item. Record first-hit costs and replay the median successful run."""
    import statistics
    if not 1 <= trials <= 1000 or not 1 <= limit <= 10000:
        raise ValueError("Choose 1–1000 trials and 1–10000 attempts per trial.")
    if target(item):
        raise ValueError("The starting item already meets the target.")
    reason = validate(item, op)
    if reason:
        raise Ineligible(reason)
    hits = []
    for index in range(trials):
        root = derive_seed(seed, index)
        current = item
        for count in range(1, limit + 1):
            if cancelled():
                raise ValueError("Trials cancelled.")
            try:
                current = apply_operation(current, op, derive_seed(root, count - 1), weights=weights).item
            except Ineligible:
                break
            if target(current):
                hits.append((count, root))
                break
    if not hits:
        return 0, None, None
    hits.sort()
    count, root = hits[(len(hits) - 1) // 2]
    representative = CraftSession(item, root, weights=weights)
    for _ in range(count):
        if cancelled():
            raise ValueError("Trials cancelled.")
        representative.apply(op)
    return len(hits), statistics.median(n for n, _ in hits), representative


def simulate(item: CraftItem, op: Operation, attempts: int = MAX_SIM_ATTEMPTS, *, seed: int = 0,
             target: Callable[[CraftItem], bool] | None = None, chained: bool | None = None,
             weights: str = "estimated", should_stop: Callable[[], bool] | None = None) -> SimResult:
    """Run ``op`` up to ``attempts`` (<= 1000) times. ``chained`` (default for Chaos/Divine/Annul+Exalt
    style rerolls) applies each attempt to the previous result, like spamming the orb; otherwise every
    attempt starts from ``item``. Raises :class:`Ineligible` when the first attempt is not allowed."""
    attempts = max(1, min(MAX_SIM_ATTEMPTS, int(attempts)))
    if chained is None:
        chained = op.kind in ("chaos", "divine", "alloy")
    reason = validate(item, op)
    if reason:
        raise Ineligible(reason)
    families: dict[str, int] = {}
    labels: dict[str, str] = {}
    tiers: dict[int, int] = {}
    materials: dict[str, int] = {}
    hits, first_hit, completed, stopped = 0, None, 0, ""
    current = item
    for n in range(attempts):
        if should_stop is not None and should_stop():
            stopped = "cancelled"
            break
        start = current if chained else item
        try:
            outcome = apply_operation(start, op, derive_seed(seed, n), weights=weights)
        except Ineligible as exc:
            stopped = exc.reason
            break
        completed += 1
        for name, qty in outcome.consumed:
            materials[name] = materials.get(name, 0) + qty
        before = list(start.explicits)
        for rolled in outcome.item.explicits:
            if any(rolled is old for old in before):      # carried over unchanged (same object)
                before = [old for old in before if old is not rolled]
                continue
            if not rolled.mod or op.kind in ("divine", "vaal"):   # value rerolls add nothing new
                continue
            mod = rolled.mod
            families[mod.type] = families.get(mod.type, 0) + 1
            labels.setdefault(mod.type, mod.template or mod.text)
            tier = _tier(mod.id, item.base_id)
            if tier is not None:
                tiers[tier] = tiers.get(tier, 0) + 1
        current = outcome.item
        if target is not None and target(outcome.item):
            hits += 1
            if first_hit is None:
                first_hit = n + 1
    return SimResult(op, attempts, completed, stopped, hits, first_hit, families, labels, tiers, materials,
                     current, chained)


# ---------------------------------------------------------------------------------------------------------
# Import from the game's clipboard text
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ImportReport:
    base: str
    matched: int
    unmatched: tuple[str, ...]
    notes: tuple[str, ...]


def item_from_text(text: str) -> tuple[CraftItem, ImportReport]:
    """Turn a Ctrl+C / Ctrl+Alt+C item copy into a :class:`CraftItem`. Raises ``ValueError`` when the
    text is not an item or its base is unknown. Unmatched lines are kept in ``unresolved``."""
    from core.item import ItemParseError, parse_item
    try:
        parsed = parse_item(text)
    except ItemParseError as exc:
        raise ValueError(str(exc)) from exc
    candidates = [parsed.base_type, parsed.name]
    base = None
    for cand in candidates:
        if cand:
            base = gd.find_base(cand) or gd.resolve_base(cand)
            if base:
                break
    if base is None:
        raise ValueError(f"Unknown base type {parsed.base_type or parsed.name!r}")
    rarity = parsed.rarity if parsed.rarity in ("Normal", "Magic", "Rare", "Unique") else "Normal"
    notes: list[str] = []
    explicits: list[RolledMod] = []
    unmatched: list[str] = []
    used_groups: set[str] = set()
    seen_groups: dict[Any, RolledMod] = {}
    for mod in parsed.explicits:
        kind = mod.kind
        if mod.group is not None and mod.group in seen_groups:
            continue
        match = _match_line(mod.text if not mod.raw else mod.raw, base, kind == "desecrated")
        if match is None:
            unmatched.append(mod.text)
            continue
        if used_groups.intersection(match.groups) and kind != "desecrated":
            # a hybrid modifier's second line, or a duplicate: skip quietly
            continue
        values = tuple(mod.values[: len(match.ranges)]) if mod.values else ()
        if len(values) != len(match.ranges):
            values = tuple(round((lo + hi) / 2) if float(lo).is_integer() else (lo + hi) / 2 for lo, hi in match.ranges)
        rolled = RolledMod(match.id, values, match.affix or "prefix", fractured=kind == "fractured",
                           desecrated=kind == "desecrated" or match.domain == "desecrated", source="import")
        explicits.append(rolled)
        used_groups.update(match.groups)
        if mod.group is not None:
            seen_groups[mod.group] = rolled
    implicits = []
    for mod in parsed.implicits:
        found = gd.find_mods(mod.text, base)
        if found and found[0].mod.id in base.implicits:
            m = found[0].mod
            vals = tuple(mod.values[: len(m.ranges)])
            implicits.append(RolledMod(m.id, vals if len(vals) == len(m.ranges) else roll_values(m, random.Random(0)),
                                       "implicit"))
    if not implicits:
        implicits = list(create_item(base).implicits)
    sockets = len(parsed.sockets or ())
    runes = [m.text for m in parsed.runes]
    if runes:
        notes.append(f"{len(runes)} rune/soul core line(s) kept as text; socket contents are not re-identified")
    if rarity == "Unique":
        notes.append("Unique items can only take quality, sockets, Divine and Vaal Orbs here")
    item = CraftItem(base_id=base.id, item_level=int(parsed.item_level or DEFAULT_ITEM_LEVEL), rarity=rarity,
                     explicits=tuple(explicits), implicits=tuple(implicits), quality=int(parsed.quality or 0),
                     sockets=sockets, socketed=tuple("" for _ in range(sockets)),
                     corrupted=bool(parsed.flags.corrupted), sanctified=bool(parsed.flags.sanctified),
                     unique_name=(parsed.name or "") if rarity == "Unique" else "",
                     name=(parsed.name or "") if rarity == "Rare" else "", unresolved=tuple(unmatched + runes))
    if rarity == "Magic" and not item.name:
        item = replace(item, name=parsed.name or "")
    if parsed.unidentified:
        notes.append("Unidentified item: modifiers are hidden in the copy")
    return item, ImportReport(base.name, len(explicits), tuple(unmatched), tuple(notes))


def _match_line(text: str, base: gd.Base, desecrated: bool) -> gd.Mod | None:
    for domain in (("desecrated", None) if desecrated else (None, "desecrated")):
        try:
            found = gd.find_mods(text, base, domain=domain, affix_only=True)
        except (KeyError, LookupError):
            found = ()
        if found:
            in_range = [m for m in found if m.in_range]
            return (in_range or list(found))[0].mod
    return None


# ---------------------------------------------------------------------------------------------------------
# Presentation helpers (GTK-free): tooltip model and tips
# ---------------------------------------------------------------------------------------------------------

def card_data(item: CraftItem) -> dict:
    """Mapping for ``core.ui.ItemCard`` (in-game tooltip order)."""
    base = item.base
    props: list[tuple] = []
    q = item.quality
    if q:
        label = "Quality"
        if item.catalyst:
            label = f"Quality ({item.catalyst.replace(' Catalyst', '').replace('Refined ', '')} Modifiers)"
        props.append((label, f"+{q}%", True))
    scale = 1 + q / 100 if q and not item.catalyst else 1.0
    p = base.props
    for key, name in (("armour", "Armour"), ("evasion", "Evasion Rating"), ("energy_shield", "Energy Shield")):
        value = p.get(key)
        if isinstance(value, (list, tuple)):
            value = value[-1]
        if value:
            props.append((name, str(round(value * scale)), scale != 1.0))
    if p.get("physical_damage_max"):
        lo, hi = p.get("physical_damage_min", 0), p.get("physical_damage_max", 0)
        props.append(("Physical Damage", f"{round(lo * scale)}-{round(hi * scale)}", scale != 1.0))
    if p.get("critical_strike_chance"):
        props.append(("Critical Hit Chance", f"{p['critical_strike_chance'] / 100:.2f}%", False))
    if p.get("attack_time"):
        props.append(("Attacks per Second", f"{1000 / p['attack_time']:.2f}", False))
    if item.sockets:
        props.append(("Sockets", " ".join("S" for _ in range(item.sockets)), False))
    mods: list[dict] = []
    if item.granted_skill:
        mods.append({"kind": "skill", "text": f"Grants Skill: {item.granted_skill}"})
    for rolled in item.explicits:
        tier = _tier(rolled.mod_id, item.base_id) if rolled.mod_id else None
        for line in rolled.lines():
            mods.append({"kind": rolled.kind, "text": line, "tier": tier})
    runes = []
    filled = list(item.socketed) + [""] * (item.sockets - len(item.socketed))
    for name in filled:
        if not name:
            continue
        aug = gd.find_augment(name)
        slot = gd.augment_effect(aug, base) if aug else None
        runes.extend(slot.text if slot else (name,))
    unique_lines: list[str] = []
    if item.rarity == "Unique" and item.unique_name:
        unique = gd.find_unique(item.unique_name, base)
        if unique is not None:
            unique_lines = [str(line) for line in (unique.mods or ())]
    data: dict[str, Any] = {
        "name": item.display_name, "base": base.name if item.rarity in ("Rare", "Unique") else "",
        "rarity": item.rarity, "item_class": gd.class_name(base.cls), "properties": props,
        "item_level": item.item_level,
        "requirements": {"level": base.req_level, "Str": base.req_str, "Dex": base.req_dex, "Int": base.req_int},
        "enchants": [m.text for m in item.enchants], "runes": runes,
        "implicits": [line for m in item.implicits for line in m.lines()],
        "modifiers": mods + [{"kind": "explicit", "text": t} for t in unique_lines],
        "unresolved": list(item.unresolved), "corrupted": item.corrupted, "sanctified": item.sanctified,
    }
    if item.rarity in ("Normal", "Magic"):
        data["name"] = item.display_name
    if item.destroyed:
        data = {"name": "Destroyed", "base": base.name, "rarity": "Normal",
                "note": "The Orb of Chance destroyed this item. Go back a step to continue."}
    return data


def tips(item: CraftItem) -> list[str]:
    """Short context-sensitive crafting tips for the current item."""
    out: list[str] = []
    if item.destroyed:
        return ["The item is gone: pick an earlier step in the history to continue from there."]
    if item.reveal_options:
        return ["Choose one of the revealed desecrated modifiers below."]
    if item.corrupted:
        return ["Corrupted: only Hinekora previews and history navigation remain. Branch from an earlier step."]
    if item.rarity == "Normal":
        out.append("Transmute then Augment for a controlled magic base, or Alchemy straight to a 4-mod rare.")
        if max_rarity(item.base) == "Rare":
            out.append("An Essence on a Magic item upgrades it to Rare with a guaranteed modifier.")
    elif item.rarity == "Magic":
        out.append("Regal Orb (or a Lesser/normal/Greater Essence) makes it Rare and keeps both modifiers.")
    elif item.rarity == "Rare":
        open_slots = item.open_affixes()
        if sum(open_slots.values()):
            out.append(f"Open affixes: {open_slots['prefix']} prefix, {open_slots['suffix']} suffix. Exalted Orbs fill"
                       " them; Sinistral/Dextral Exaltation choose the side.")
        if len(item.explicits) >= 4 and not item.fractured:
            out.append("4+ modifiers: a Fracturing Orb can lock one in place before further rerolls.")
        if not any(m.desecrated for m in item.explicits):
            out.append("A bone adds an unrevealed desecrated modifier; reveal picks one of three.")
    if item.locked:
        out.append("Hinekora's Lock active: preview any currency before committing it.")
    if is_socketable(item.base) and item.sockets < max_sockets(item.base):
        out.append("Artificer's Orb adds an augment socket for runes and soul cores.")
    return out


def limitations() -> tuple[str, ...]:
    return (
        "Roll chances use estimated tier weights: PoE2 client data only says whether a modifier can roll.",
        "Minimum modifier levels of Greater/Perfect orbs, the Vaal outcome split, the Orb of Chance rate and"
        " catalyst step sizes are simulator assumptions (see core/craftsim.py).",
        "Alloys need their guaranteed modifier picked by hand: the alloy-to-modifier table is not in the data.",
        "Unique items are named but their own modifiers are not simulated.",
    )
