"""Versioned PoE2 game data: base types, modifier pool, currency, augments, essences, emotions,
instilling recipes, uniques, gems, quest rewards.  GTK-free, stdlib only, offline.

The data lives in ``data/game`` (built by ``dev/fetch_gamedata.py``; sources, patch, date and checksums
are in ``data/game/manifest.json``).  Everything is loaded lazily, one dataset at a time, verified
against the manifest checksum and cached for the life of the process.  See ``docs/dev/gamedata.md``.

    from core import gamedata as gd

    bow = gd.find_base("Dualstring Bow")
    for mod in gd.eligible_mods(bow, item_level=75, affix_type="prefix"):
        print(mod.name, mod.text, mod.level)
    gd.revision().label()          # "Bundled game data 0.5.5.10, fetched 2026-11-29 (today)"

Returned objects are immutable and shared between callers: never mutate them.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import gzip
import hashlib
import json
import os
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping, NamedTuple, Optional, Sequence, Union

__all__ = [
    "GameData", "GameDataError", "Revision", "Base", "Mod", "Stat", "ModTier", "ModMatch", "Item",
    "Augment", "AugmentSlot", "Essence", "Emotion", "Anoint", "Unique", "Gem", "QuestReward",
    "SearchHit", "SCHEMA", "DATASETS", "data_dir", "default", "use", "revision", "manifest",
    "available", "verify", "limitations", "item_classes", "class_name", "tags", "bases", "base",
    "find_base", "find_bases", "resolve_base", "mods", "mod", "eligible_mods", "spawn_weight",
    "mod_tiers", "tier_of", "mods_by_tag", "mods_by_group", "find_mods", "spawnable_mods",
    "mod_texts", "implicits", "items", "item", "find_item", "currency", "catalysts", "omens",
    "augments", "find_augment", "augment_effect", "essences", "find_essence", "essence_mod",
    "emotions", "find_emotion", "emotion_mods", "anoints", "find_anoint", "anoint_for",
    "anoints_using", "anoint_emotions", "uniques", "find_unique", "uniques_for_base", "gems",
    "find_gem", "quest_rewards", "search", "stat_template", "stat_key", "generation_types", "slot_terms",
    "ENV_DIR",
]

SCHEMA = 1
DATASETS = ("classes", "tags", "bases", "mods", "items", "augments", "essences", "emotions", "anoints",
            "uniques", "gems", "quest_rewards")
ENV_DIR = "POE2MT_GAMEDATA_DIR"
AFFIXES = ("prefix", "suffix")


class GameDataError(RuntimeError):
    """A dataset is missing, corrupt, fails its checksum or has an unsupported schema.

    ``dataset`` names the dataset (or ``"manifest"``); the message says what to do."""

    def __init__(self, dataset: str, message: str):
        super().__init__(f"game data '{dataset}': {message}")
        self.dataset = dataset


# --------------------------------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------------------------------
_RANGE_RE = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")
_NUMBER_RE = re.compile(r"(?<![\w.#])\d+(?:\.\d+)?")
_VALUE_RE = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)|(?<![\w.#])(\d+(?:\.\d+)?)")
_SIGN_RE = re.compile(r"(?<![\w#)])[+\-−]#")
_ROLL_RANGE_RE = re.compile(r"(?<=\d)\(-?\d+(?:\.\d+)?-{1,2}\d+(?:\.\d+)?\)")
_ROLLED_NUMBER_RE = re.compile(r"(?<![\w.])[+\-−]?\d+(?:\.\d+)?")
_MARKER_RE = re.compile(r"\s*\((?:implicit|enchant|rune|crafted|fractured|desecrated|augmented)\)\s*$")


def stat_template(text: str) -> str:
    """Numbers and ``(a-b)`` ranges become ``#``; a leading sign becomes ``+#``.

    ``"+(10-19) to maximum Life"`` and ``"+17 to maximum Life"`` both give ``"+# to maximum Life"``;
    ``"Adds (7-11) to (13-19) Fire Damage"`` gives ``"Adds # to # Fire Damage"``.  Works on game data
    text and on item text (advanced ranges like ``17(10-19)`` and trailing ``(rune)`` markers are
    dropped), compatible with ``core.item.normalize_stat_text``."""
    text = _MARKER_RE.sub("", text.strip())
    text = _ROLL_RANGE_RE.sub("", text)
    text = _RANGE_RE.sub("#", text)
    text = _NUMBER_RE.sub("#", text)
    return _SIGN_RE.sub("+#", text)


def stat_key(template: str) -> str:
    """Lookup key of a template or raw line: lower-case, unsigned, single spaces
    (same convention as ``core.item.stat_key``)."""
    if any(ch.isdigit() for ch in template):
        template = stat_template(template)
    return " ".join(template.replace("+#", "#").lower().split())


def _fold(text: str) -> str:
    """Search normalisation: case-folded, accents removed, punctuation -> space."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    text = text.replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _placeholders(line: str) -> tuple[tuple[float, float], ...]:
    """(lo, hi) for every ``#`` of ``stat_template(line)``, in order."""
    out = []
    for m in _VALUE_RE.finditer(line):
        if m.group(3) is not None:
            v = float(m.group(3))
            out.append((v, v))
        else:
            a, b = float(m.group(1)), float(m.group(2))
            out.append((min(a, b), max(a, b)))
    return tuple(out)


_EMOTION_WORDS = ("ancient", "diluted", "concentrated", "potent", "liquid", "distilled")


def _emotion_key(name: str) -> str:
    return " ".join(w for w in _fold(name).split() if w not in _EMOTION_WORDS)


# --------------------------------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------------------------------
class Stat(NamedTuple):
    id: str
    min: float
    max: float


@dataclass(frozen=True, slots=True, eq=False)
class Revision:
    """Which data this is; show ``label()`` wherever bundled data is displayed (BUILD-RULES rule 5)."""
    revision: str               # "0.5.5.10+20261129"
    game_patch: str             # "0.5.5.10"
    locale: str                 # "en"
    fetched: str                # ISO date the sources were downloaded
    schema: int
    path: Path
    sources: Mapping[str, Mapping[str, Any]]

    @property
    def fetched_date(self) -> Optional[_dt.date]:
        try:
            return _dt.date.fromisoformat(self.fetched)
        except ValueError:
            return None

    def age_days(self, today: Optional[_dt.date] = None) -> Optional[int]:
        d = self.fetched_date
        return None if d is None else max(0, ((today or _dt.date.today()) - d).days)

    def label(self, today: Optional[_dt.date] = None) -> str:
        age = self.age_days(today)
        if age is None:
            when = ""
        elif age == 0:
            when = " (today)"
        elif age == 1:
            when = " (1 day old)"
        else:
            when = f" ({age} days old)"
        return f"Bundled game data {self.game_patch}, fetched {self.fetched}{when}"


@dataclass(frozen=True, slots=True, eq=False)
class Mod:
    """One modifier tier.  Tiers of the same modifier share ``type`` (see ``mod_tiers``)."""
    id: str
    name: str                           # affix name ("Hale", "of the Lynx"); "" for implicits etc.
    domain: str                         # item, misc (jewels), flask, desecrated, area, tablet, sanctum_relic ...
    generation: str                     # prefix, suffix, corrupted, unique (implicits, waystone mods) ...
    type: str                           # tier family, e.g. "IncreasedLife"
    groups: tuple[str, ...]             # mod groups: an item cannot hold two mods sharing a group
    level: int                          # required item level
    tags: tuple[str, ...]               # modifier tags ("life", "fire", "attack" ...)
    stats: tuple[Stat, ...]             # stat id + roll range per stat
    weights: tuple[tuple[str, int], ...]  # ordered (tag, weight); first tag the item has decides
    text: str                           # display text with ranges, "" when the game has none
    template: str                       # text with numbers as "#"
    adds_tags: tuple[str, ...] = ()     # tags the item gains while it has this mod
    essence_only: bool = False

    @property
    def affix(self) -> Optional[str]:
        """"prefix" / "suffix", else None."""
        return self.generation if self.generation in AFFIXES else None

    @property
    def key(self) -> str:
        return stat_key(self.template)

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(self.text.split("\n")) if self.text else ()

    @property
    def ranges(self) -> tuple[tuple[float, float], ...]:
        """(min, max) per stat, in stat order."""
        return tuple((s.min, s.max) for s in self.stats)

    @property
    def has_range(self) -> bool:
        return any(s.min != s.max for s in self.stats)

    def spawn_weight(self, tags: Iterable[str]) -> int:
        """Weight on an item with these tags: the first weight entry whose tag the item has wins.
        PoE2 client data only carries 0 or 1 here (eligible or not)."""
        have = tags if isinstance(tags, (set, frozenset)) else set(tags)
        for tag, weight in self.weights:
            if tag in have:
                return weight
        return 0

    def __repr__(self) -> str:
        return f"<Mod {self.id} {self.generation} L{self.level} {self.text!r}>"


class ModTier(NamedTuple):
    tier: int       # 1 = best (highest required level) among the tiers this base can roll
    mod: Mod


class ModMatch(NamedTuple):
    mod: Mod
    in_range: bool      # the rolled numbers fit this tier's ranges
    line: int           # index of the matching line inside mod.lines


@dataclass(frozen=True, slots=True, eq=False)
class Base:
    id: str
    name: str
    cls: str                        # item class id ("Body Armour", "Bow", "Map", "TowerAugmentation" ...)
    domain: str                     # mod domain of the base (item, flask, misc, area, tablet, sanctum_relic)
    tags: tuple[str, ...]
    drop_level: int
    req_level: int
    req_str: int
    req_dex: int
    req_int: int
    implicits: tuple[str, ...]      # mod ids; resolve with gamedata.implicits(base)
    props: Mapping[str, Any]        # raw properties (armour, evasion, physical_damage_min ...)
    width: int
    height: int
    skills: tuple[str, ...]         # granted skill gem ids
    state: str                      # "released" or "unique_only" / "legacy"
    tradeable: bool                 # listed as a base type by the official trade site

    def _prop(self, key: str) -> Optional[Any]:
        return self.props.get(key)

    @property
    def armour(self) -> Optional[Any]:
        return self._prop("armour")

    @property
    def evasion(self) -> Optional[Any]:
        return self._prop("evasion")

    @property
    def energy_shield(self) -> Optional[Any]:
        return self._prop("energy_shield")

    @property
    def block(self) -> Optional[Any]:
        return self._prop("block")

    @property
    def physical_damage(self) -> Optional[tuple[int, int]]:
        lo, hi = self._prop("physical_damage_min"), self._prop("physical_damage_max")
        return None if lo is None or hi is None else (lo, hi)

    @property
    def attacks_per_second(self) -> Optional[float]:
        t = self._prop("attack_time")
        return round(1000.0 / t, 2) if t else None

    @property
    def crit_chance(self) -> Optional[float]:
        """Base critical hit chance in percent."""
        c = self._prop("critical_strike_chance")
        return None if c is None else c / 100.0

    @property
    def physical_dps(self) -> Optional[float]:
        dmg, aps = self.physical_damage, self.attacks_per_second
        return None if not dmg or not aps else round((dmg[0] + dmg[1]) / 2.0 * aps, 1)

    @property
    def is_weapon(self) -> bool:
        return "weapon" in self.tags or self.cls in ("Wand", "Staff", "Sceptre")

    @property
    def is_martial_weapon(self) -> bool:
        return "one_hand_weapon" in self.tags or "two_hand_weapon" in self.tags

    @property
    def is_armour(self) -> bool:
        return "armour" in self.tags

    def __repr__(self) -> str:
        return f"<Base {self.name!r} {self.cls}>"


@dataclass(frozen=True, slots=True, eq=False)
class Item:
    """Currency or another stackable / non-equipment item."""
    id: str
    name: str
    cls: str
    kind: str                       # currency essence catalyst emotion omen rune soul_core idol fragment uncut_gem ...
    tags: tuple[str, ...]
    drop_level: int
    description: str
    directions: str
    stack_size: int
    tradeable: bool
    exchange_id: str                # id on the official currency exchange ("exalted"), "" when absent
    exchange_category: str

    def __repr__(self) -> str:
        return f"<Item {self.name!r} {self.kind}>"


@dataclass(frozen=True, slots=True, eq=False)
class AugmentSlot:
    slot: str                       # game slot category: "Martial Weapon", "Armour", "Helmet", "Wand or Staff" ...
    targets: tuple[str, ...]        # display text of the category
    text: tuple[str, ...]           # effect lines
    stats: tuple[str, ...]          # stat ids
    bonded: tuple[str, ...]         # extra lines when Bonded (may be empty)
    bonded_stats: tuple[str, ...]


@dataclass(frozen=True, slots=True, eq=False)
class Augment:
    """Socketable: rune, soul core, idol, abyssal eye ..."""
    id: str
    name: str
    kind: str                       # rune, soul_core, idol, abyssal_eye, congealed_mist
    type_name: str                  # in-game type line ("Rune", "Soul Core", "Idol")
    level: int                      # required level
    drop_level: int
    tags: tuple[str, ...]
    limit: str                      # e.g. "1", "1 Ancient Augment"; "" = unlimited
    slots: tuple[AugmentSlot, ...]
    tradeable: bool

    def __repr__(self) -> str:
        return f"<Augment {self.name!r} {self.kind}>"


@dataclass(frozen=True, slots=True, eq=False)
class Essence:
    id: str
    name: str
    type: str                       # "Life", "Fire" ...
    tier: str                       # lesser, normal, greater, perfect, corrupted
    tier_level: int
    mods: Mapping[str, str]         # item class id -> mod id
    description: str
    drop_level: int

    def __repr__(self) -> str:
        return f"<Essence {self.name!r}>"


@dataclass(frozen=True, slots=True, eq=False)
class Emotion:
    """Liquid emotion (the instilling / jewel crafting currency; "Distilled" in older patches)."""
    id: str
    name: str                       # "Diluted Liquid Ire"
    emotion: str                    # "Ire" - the word instilling recipes use
    ancient: bool                   # "Ancient ..." variant for Time-Lost jewels
    tier_level: int
    jewel_mods: Mapping[str, Mapping[str, str]]   # jewel base name -> {"prefix"|"suffix": mod id}
    description: str
    directions: str

    def __repr__(self) -> str:
        return f"<Emotion {self.name!r}>"


@dataclass(frozen=True, slots=True, eq=False)
class Anoint:
    """A notable passive that can be instilled on an amulet, with its three-emotion recipe."""
    id: int                         # passive skill hash
    name: str
    recipe: tuple[str, ...]         # emotion words in recipe order, e.g. ("Paranoia", "Greed", "Isolation")
    emotion_ids: tuple[str, ...]    # matching Emotion ids
    stats: tuple[str, ...]          # the notable's stat lines
    kind: str                       # "notable"

    def __repr__(self) -> str:
        return f"<Anoint {self.name!r} {'+'.join(self.recipe)}>"


@dataclass(frozen=True, slots=True, eq=False)
class Unique:
    name: str
    base: str                       # base type name
    cls: str                        # item class id, "" when unknown
    category: str                   # trade site category (accessory, armour, weapon ...), "" when unlisted
    tradeable: bool
    has_detail: bool                # False: only name/base are known (no modifier text source yet)
    implicits: tuple[str, ...]
    mods: tuple[str, ...]           # explicit lines of the current variant, with ranges
    variants: tuple[str, ...]
    league: str
    source: str
    req_level: int

    def __repr__(self) -> str:
        return f"<Unique {self.name!r} {self.base!r}>"


@dataclass(frozen=True, slots=True, eq=False)
class Gem:
    id: str
    name: str
    type: str                       # active, support, spirit (meta gems)
    color: str                      # r (str), g (dex), b (int), w
    tags: tuple[str, ...]
    tier: int                       # uncut gem level / support tier needed to engrave it (0 = n/a)
    attr: tuple[int, int, int]      # requirement weights str, dex, int (percent)
    skills: tuple[str, ...]
    lineage: bool
    text: str                       # support gem description
    weapons: tuple[str, ...]        # weapon restrictions of the skill
    tradeable: bool

    @property
    def is_spirit(self) -> bool:
        """Reserves Spirit: meta gems and persistent buff skills."""
        return self.type == "spirit" or "persistent" in self.tags

    def __repr__(self) -> str:
        return f"<Gem {self.name!r} {self.type}>"


@dataclass(frozen=True, slots=True, eq=False)
class QuestReward:
    act: int
    label: str                      # "Act 1", "Interlude" ...
    area: str
    source: str                     # boss / quest item
    area_level: int
    reward: str                     # fixed reward, "" when it is a choice
    options: tuple[str, ...]        # choices
    weapon_set_points: int


class SearchHit(NamedTuple):
    kind: str           # base, item, unique, gem, anoint, mod
    name: str
    score: float        # 100 exact .. ~40 fuzzy
    obj: Any


# --------------------------------------------------------------------------------------------------
# Augment slot categories
# --------------------------------------------------------------------------------------------------
_SLOT_CLASSES: dict[str, tuple[str, ...]] = {
    "Body Armour": ("Body Armour",), "Helmet": ("Helmet",), "Gloves": ("Gloves",), "Boots": ("Boots",),
    "Shield": ("Shield",), "Buckler": ("Buckler",), "Focus": ("Focus",), "Sceptre": ("Sceptre",),
    "Wand": ("Wand",), "Staff": ("Staff",), "Bow": ("Bow",), "Crossbow": ("Crossbow",),
    "Spear": ("Spear",), "Talisman": ("Talisman",), "Quarterstaff": ("Warstaff",),
    "One Hand Mace": ("One Hand Mace",), "Two Hand Mace": ("Two Hand Mace",),
    "Maces": ("One Hand Mace", "Two Hand Mace"), "Caster Weapon": ("Wand", "Staff"),
}
_SLOT_GROUPS = ("Martial Or Caster Weapon", "Martial Weapon", "Armour", "All")
_SLOT_TERM_RE = re.compile(
    r"\b(" + "|".join(sorted(map(re.escape, list(_SLOT_CLASSES) + list(_SLOT_GROUPS)), key=len, reverse=True))
    + r")\b")


def slot_terms(slot: str) -> tuple[str, ...]:
    """``"Martial Weapon Wand or Staff"`` -> ``("Martial Weapon", "Wand", "Staff")``."""
    return tuple(_SLOT_TERM_RE.findall(slot))


def _term_matches(term: str, cls: str, martial: bool, armour: bool) -> int:
    """0 = no match, else specificity (higher = more specific)."""
    classes = _SLOT_CLASSES.get(term)
    if classes is not None:
        return (4 if len(classes) == 1 else 3) if cls in classes else 0
    if term == "Martial Weapon":
        return 2 if martial else 0
    if term == "Martial Or Caster Weapon":
        return 2 if martial or cls in ("Wand", "Staff") else 0
    if term == "Armour":
        return 2 if armour else 0
    if term == "All":
        return 1
    return 0


# --------------------------------------------------------------------------------------------------
# The database
# --------------------------------------------------------------------------------------------------
def data_dir() -> Path:
    """``$POE2MT_GAMEDATA_DIR`` when set, else the bundled ``data/game`` next to ``core/``."""
    env = os.environ.get(ENV_DIR)
    return Path(env) if env else Path(__file__).resolve().parent.parent / "data" / "game"


BaseRef = Union[Base, str]


class GameData:
    """One data directory.  Use the module-level functions for the default one."""

    def __init__(self, path: Union[str, Path, None] = None, check_hashes: bool = True):
        self.path = Path(path) if path is not None else data_dir()
        self.check_hashes = check_hashes
        self._lock = threading.RLock()
        self._manifest: Optional[dict] = None
        self._raw: dict[str, Any] = {}
        self._built: dict[str, Any] = {}
        self._cache: dict[Any, Any] = {}

    # ---- loading ---------------------------------------------------------------------------------
    def manifest(self) -> dict:
        """The parsed ``manifest.json`` (treat as read-only)."""
        if self._manifest is None:
            with self._lock:
                if self._manifest is None:
                    file = self.path / "manifest.json"
                    try:
                        data = json.loads(file.read_text(encoding="utf-8"))
                    except FileNotFoundError:
                        raise GameDataError("manifest", f"{file} is missing; run dev/fetch_gamedata.py "
                                                        "or reinstall the app") from None
                    except (OSError, ValueError) as exc:
                        raise GameDataError("manifest", f"{file} is unreadable ({exc})") from None
                    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
                        raise GameDataError("manifest", f"unsupported schema {data.get('schema') if isinstance(data, dict) else '?'!r} "
                                                        f"(this build reads schema {SCHEMA})")
                    self._manifest = data
        return self._manifest

    def revision(self) -> Revision:
        m = self.manifest()
        sources = {k: MappingProxyType({kk: vv for kk, vv in v.items() if kk != "files"})
                   for k, v in (m.get("sources") or {}).items()}
        return Revision(str(m.get("revision", "")), str(m.get("game_patch", "")), str(m.get("locale", "")),
                        str(m.get("fetched", "")), int(m.get("schema", 0)), self.path, MappingProxyType(sources))

    def limitations(self) -> tuple[str, ...]:
        """Known gaps of this data revision, as sentences for a details/about panel."""
        return tuple(self.manifest().get("limitations") or ())

    def available(self, dataset: str) -> bool:
        """True when the dataset loads (present, checksum ok).  Never raises."""
        try:
            self._load(dataset)
            return True
        except GameDataError:
            return False

    def verify(self) -> list[str]:
        """Check every dataset file against the manifest; returns problems (empty = all good)."""
        problems = []
        try:
            entries = self.manifest().get("datasets") or {}
        except GameDataError as exc:
            return [str(exc)]
        for name in DATASETS:
            if not isinstance(entries, dict) or name not in entries:
                problems.append(f"game data '{name}': not listed in the manifest")
                continue
            if not isinstance(entries[name], dict):
                problems.append(f"game data '{name}': manifest entry is malformed")
                continue
            try:
                self._read(name, entries[name], True)
            except GameDataError as exc:
                problems.append(str(exc))
        return problems

    def _read(self, name: str, entry: dict, check: bool) -> Any:
        file = self.path / str(entry.get("file", ""))
        try:
            payload = file.read_bytes()
        except OSError as exc:
            raise GameDataError(name, f"cannot read {file} ({exc.__class__.__name__})") from None
        if check and entry.get("sha256") and hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            raise GameDataError(name, f"{file.name} does not match the manifest checksum (partial update "
                                      "or edited file); re-run dev/fetch_gamedata.py")
        try:
            if file.name.endswith(".gz"):
                payload = gzip.decompress(payload)
            return json.loads(payload.decode("utf-8"))
        except (OSError, EOFError, ValueError) as exc:
            raise GameDataError(name, f"{file.name} is corrupt ({exc.__class__.__name__})") from None

    def _load(self, name: str) -> Any:
        raw = self._raw.get(name)
        if raw is None:
            with self._lock:
                raw = self._raw.get(name)
                if raw is None:
                    entries = self.manifest().get("datasets") or {}
                    entry = entries.get(name) if isinstance(entries, dict) else None
                    if not entry:
                        raise GameDataError(name, "not part of this data revision")
                    if not isinstance(entry, dict):
                        raise GameDataError(name, "manifest entry is malformed; re-run dev/fetch_gamedata.py")
                    raw = self._raw[name] = self._read(name, entry, self.check_hashes)
        return raw

    def _once(self, key: str, build, dataset: Optional[str] = None):
        """Build once per instance.  With ``dataset``, a record of an unexpected shape (an upstream
        format change that slipped past the fetcher, or a file loaded with ``check_hashes=False``)
        becomes a ``GameDataError`` for that dataset instead of a stray KeyError/TypeError."""
        value = self._built.get(key)
        if value is None:
            with self._lock:
                value = self._built.get(key)
                if value is None:
                    if dataset is None:
                        value = build()
                    else:
                        try:
                            value = build()
                        except GameDataError:
                            raise
                        except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
                            raise GameDataError(dataset, f"unexpected record shape ({exc.__class__.__name__}: "
                                                         f"{exc}); re-run dev/fetch_gamedata.py") from None
                    self._built[key] = value
        return value

    def _memo(self, key: Any, build):
        try:
            return self._cache[key]
        except KeyError:
            pass
        value = build()
        if len(self._cache) > 8192:
            self._cache.clear()
        self._cache[key] = value
        return value

    # ---- classes and tags ------------------------------------------------------------------------
    def item_classes(self) -> Mapping[str, Mapping[str, str]]:
        """class id -> {"name": plural display name, "category": singular}."""
        return self._once("classes", lambda: MappingProxyType(
            {k: MappingProxyType(dict(v)) for k, v in self._load("classes").items()}), "classes")

    def class_name(self, cls: str, plural: bool = False) -> str:
        """Display name of an item class id (``"Warstaff"`` -> ``"Quarterstaff"``)."""
        info = self.item_classes().get(cls)
        if not info:
            return cls
        return info["name"] if plural else info.get("category") or info["name"]

    def tags(self) -> frozenset[str]:
        return self._once("tags", lambda: frozenset(self._load("tags")), "tags")

    # ---- bases -----------------------------------------------------------------------------------
    def _bases(self) -> dict:
        def build():
            all_bases = []
            for r in self._load("bases"):
                req = r.get("req") or {}
                size = r.get("size") or [1, 1]
                all_bases.append(Base(
                    r["id"], r["name"], r["cls"], r["domain"], tuple(r.get("tags", ())), r.get("drop", 0),
                    req.get("lvl", 0), req.get("str", 0), req.get("dex", 0), req.get("int", 0),
                    tuple(r.get("impl", ())), MappingProxyType(dict(r.get("props") or {})), size[0], size[1],
                    tuple(r.get("skills", ())), r.get("state", "released"), bool(r.get("trade"))))
            by_id = {b.id: b for b in all_bases}
            by_name: dict[str, list[Base]] = {}
            for b in all_bases:
                by_name.setdefault(_fold(b.name), []).append(b)
            for group in by_name.values():       # preferred first: tradeable, released, then file order
                group.sort(key=lambda b: (not b.tradeable, b.state != "released"))
            by_cls: dict[str, list[Base]] = {}
            for b in all_bases:
                by_cls.setdefault(b.cls, []).append(b)
            words = sorted(by_name, key=len, reverse=True)
            return {"all": tuple(all_bases), "id": by_id, "name": by_name,
                    "cls": {k: tuple(v) for k, v in by_cls.items()}, "words": words}
        return self._once("bases", build, "bases")

    def bases(self, cls: Optional[str] = None, *, tag: Optional[str] = None,
              tradeable_only: bool = False) -> tuple[Base, ...]:
        """Base types, optionally of one item class id and/or carrying a tag."""
        idx = self._bases()
        out = idx["all"] if cls is None else idx["cls"].get(cls, ())
        if tag is not None or tradeable_only:
            out = tuple(b for b in out if (tag is None or tag in b.tags) and (b.tradeable or not tradeable_only))
        return out

    def base(self, base_id: str) -> Base:
        """By metadata id; ``KeyError`` when unknown."""
        return self._bases()["id"][base_id]

    def find_bases(self, name: str) -> tuple[Base, ...]:
        """Every base with exactly this name (case/accents ignored), preferred first."""
        return tuple(self._bases()["name"].get(_fold(name), ()))

    def find_base(self, name: str) -> Optional[Base]:
        """Exact name or metadata id -> Base, else None.  Use ``resolve_base`` for full item names."""
        idx = self._bases()
        hit = idx["id"].get(name)
        if hit is not None:
            return hit
        group = idx["name"].get(_fold(name))
        return group[0] if group else None

    def resolve_base(self, text: str) -> Optional[Base]:
        """Base type inside a longer item name (``"Sturdy Vile Robe of the Lynx"`` -> Vile Robe).
        The longest base name contained as whole words wins."""
        exact = self.find_base(text)
        if exact is not None:
            return exact
        folded = f" {_fold(text)} "
        idx = self._bases()

        def build():
            for words in idx["words"]:
                if f" {words} " in folded:
                    return idx["name"][words][0]
            return None
        return self._memo(("resolve", folded), build)

    def _base(self, ref: BaseRef) -> Base:
        if isinstance(ref, Base):
            return ref
        found = self.find_base(ref) or self.resolve_base(ref)
        if found is None:
            raise LookupError(f"unknown base type: {ref!r}")
        return found

    # ---- mods ------------------------------------------------------------------------------------
    def _mods(self) -> dict:
        def build():
            all_mods = []
            for r in self._load("mods"):
                text = r.get("text", "")
                all_mods.append(Mod(
                    r["id"], r.get("name", ""), r["dom"], r["gen"], r.get("type", ""),
                    tuple(r.get("groups", ())), r.get("lvl", 0), tuple(r.get("tags", ())),
                    tuple(Stat(s[0], s[1], s[2]) for s in r.get("stats", ())),
                    tuple((w[0], w[1]) for w in r.get("w", ())), text, stat_template(text) if text else "",
                    tuple(r.get("adds", ())), bool(r.get("ess"))))
            by_id = {m.id: m for m in all_mods}
            by_domain: dict[str, list[Mod]] = {}
            family: dict[tuple[str, str, str], list[Mod]] = {}
            by_group: dict[str, list[Mod]] = {}
            by_tag: dict[str, list[Mod]] = {}
            by_key: dict[str, list[tuple[Mod, int]]] = {}
            for m in all_mods:
                by_domain.setdefault(m.domain, []).append(m)
                family.setdefault((m.domain, m.generation, m.type), []).append(m)
                for g in m.groups:
                    by_group.setdefault(g, []).append(m)
                for t in m.tags:
                    by_tag.setdefault(t, []).append(m)
                if m.text:
                    by_key.setdefault(stat_key(m.template), []).append((m, -1))
                    lines = m.template.split("\n")
                    if len(lines) > 1:
                        for n, line in enumerate(lines):
                            by_key.setdefault(stat_key(line), []).append((m, n))
            for fam in family.values():
                fam.sort(key=lambda m: (-m.level, m.id))
            return {"all": tuple(all_mods), "id": by_id, "gens": frozenset(m.generation for m in all_mods),
                    "domain": {k: tuple(v) for k, v in by_domain.items()},
                    "family": {k: tuple(v) for k, v in family.items()},
                    "group": {k: tuple(v) for k, v in by_group.items()},
                    "tag": {k: tuple(v) for k, v in by_tag.items()}, "key": by_key}
        return self._once("mods", build, "mods")

    def generation_types(self) -> frozenset[str]:
        """Every generation type in the modifier pool (``prefix suffix corrupted unique instilled``)."""
        return self._mods()["gens"]

    def _gens(self, affix_type: Union[str, Sequence[str], None],
              default: tuple[str, ...] = AFFIXES) -> tuple[str, ...]:
        """Normalise an ``affix_type`` argument; unknown names raise ``ValueError`` (a typo such as
        ``"prefixes"`` must not silently return nothing)."""
        if affix_type is None:
            return default
        gens = (affix_type,) if isinstance(affix_type, str) else tuple(affix_type)
        unknown = [g for g in gens if g not in self._mods()["gens"]]
        if unknown:
            raise ValueError(f"unknown affix/generation type(s) {unknown}; "
                             f"use {sorted(self._mods()['gens'])}")
        return gens

    def mods(self, domain: Optional[str] = None, generation: Union[str, Sequence[str], None] = None,
             *, type: Optional[str] = None) -> tuple[Mod, ...]:
        """The modifier pool, filtered by domain, generation type(s) and/or tier family ``type``."""
        idx = self._mods()
        out = idx["all"] if domain is None else idx["domain"].get(domain, ())
        if generation is not None or type is not None:
            gens = None if generation is None else self._gens(generation)
            out = tuple(m for m in out if (gens is None or m.generation in gens) and (type is None or m.type == type))
        return out

    def mod(self, mod_id: str) -> Mod:
        """By id; ``KeyError`` when unknown."""
        return self._mods()["id"][mod_id]

    def spawn_weight(self, mod: Union[Mod, str], base: BaseRef, extra_tags: Iterable[str] = ()) -> int:
        m = mod if isinstance(mod, Mod) else self.mod(mod)
        return m.spawn_weight(set(self._base(base).tags) | set(extra_tags))

    def eligible_mods(self, base: BaseRef, item_level: int = 100,
                      affix_type: Union[str, Sequence[str], None] = None, *, domain: Optional[str] = None,
                      extra_tags: Iterable[str] = (), include_essence_only: bool = False) -> tuple[Mod, ...]:
        """Modifiers that can roll on ``base`` at ``item_level``.

        ``affix_type``: ``"prefix"``, ``"suffix"``, ``None`` (both) or any generation type(s) such as
        ``"corrupted"`` or ``("prefix", "suffix", "unique")`` (waystone modifiers are type ``unique``).
        ``domain`` defaults to the base's own; pass ``"desecrated"`` for Abyss modifiers on equipment.
        ``extra_tags`` are tags the item gained from mods it already has (``Mod.adds_tags``).
        Essence-only modifiers are left out unless asked for.  Sorted by generation, family, level.
        Raises ``LookupError`` for an unknown base name and ``ValueError`` for an unknown
        ``affix_type``."""
        b = self._base(base)
        gens = self._gens(affix_type)
        item_level = int(item_level)
        extra = tuple(sorted(set(extra_tags)))
        dom = domain or b.domain
        key = ("elig", b.id, int(item_level), gens, dom, extra, include_essence_only)

        def build():
            have = set(b.tags) | set(extra)
            out = [m for m in self._mods()["domain"].get(dom, ())
                   if m.generation in gens and m.level <= item_level
                   and (include_essence_only or not m.essence_only) and m.spawn_weight(have) > 0]
            out.sort(key=lambda m: (m.generation, m.type, m.level, m.id))
            return tuple(out)
        return self._memo(key, build)

    def mod_tiers(self, mod: Union[Mod, str], base: Optional[BaseRef] = None,
                  item_level: Optional[int] = None) -> tuple[ModTier, ...]:
        """All tiers of a modifier family, best first (tier 1 = highest level requirement).

        ``mod`` is a Mod, a mod id or a family ``type`` name.  With ``base`` only the tiers that base can
        roll are counted (so tier numbers match what the game shows on that item); ``item_level``
        additionally drops tiers above it."""
        idx = self._mods()
        if isinstance(mod, Mod):
            families = [(mod.domain, mod.generation, mod.type)]
        elif mod in idx["id"]:
            m = idx["id"][mod]
            families = [(m.domain, m.generation, m.type)]
        else:
            families = sorted(k for k in idx["family"] if k[2] == mod)
            if base is not None:
                dom = self._base(base).domain
                families = [k for k in families if k[0] == dom] or families
            families = [k for k in families if k[1] in AFFIXES] or families
        tiers: list[Mod] = []
        for fam in families[:1] if families else []:
            tiers = list(idx["family"].get(fam, ()))
        if base is not None:
            have = set(self._base(base).tags)
            tiers = [m for m in tiers if m.spawn_weight(have) > 0]
        if item_level is not None:
            tiers = [m for m in tiers if m.level <= item_level]
        return tuple(ModTier(n, m) for n, m in enumerate(tiers, 1))

    def tier_of(self, mod: Union[Mod, str], base: Optional[BaseRef] = None) -> Optional[int]:
        """Tier number of this mod (1 = best) among the tiers ``base`` can roll; None if it cannot."""
        m = mod if isinstance(mod, Mod) else self.mod(mod)
        for t in self.mod_tiers(m, base):
            if t.mod is m:
                return t.tier
        return None

    def mods_by_tag(self, tag: str, *, domain: Optional[str] = "item",
                    affix_type: Union[str, Sequence[str], None] = None) -> tuple[Mod, ...]:
        """Modifiers carrying a modifier tag (``"life"``, ``"fire"``, ``"attack"``, ``"caster"`` ...).
        Defaults to equipment prefixes and suffixes; ``domain=None`` searches every domain."""
        gens = self._gens(affix_type)
        return tuple(m for m in self._mods()["tag"].get(tag, ())
                     if m.generation in gens and (domain is None or m.domain == domain))

    def mods_by_group(self, group: str) -> tuple[Mod, ...]:
        """Modifiers sharing a mod group (mutually exclusive on one item)."""
        return self._mods()["group"].get(group, ())

    def find_mods(self, line: str, base: Optional[BaseRef] = None, *,
                  domain: Optional[str] = None, affix_only: bool = False) -> tuple[ModMatch, ...]:
        """Which modifier tiers could have produced an item text line.

        ``line`` is a rolled line (``"+85 to maximum Life"``), a template (``"+# to maximum Life"``) or a
        ``core.item`` ``Modifier.template``/``key``.  With ``base`` only modifiers that base can roll (any
        item level) are returned.  Matches whose ranges contain the rolled numbers come first, then by
        level descending.  One line of a multi-line (hybrid) modifier matches too (``line`` >= 0)."""
        key = stat_key(line)
        candidates = self._mods()["key"].get(key, ())
        if not candidates:
            return ()
        cleaned = _ROLL_RANGE_RE.sub("", _MARKER_RE.sub("", line.strip()))
        values = [abs(float(v.replace("−", "-"))) for v in _ROLLED_NUMBER_RE.findall(cleaned)] \
            if any(ch.isdigit() for ch in cleaned) else None
        b = self._base(base) if base is not None else None
        have = set(b.tags) if b is not None else None
        dom = domain or (b.domain if b is not None else None)
        out = []
        for m, n in candidates:
            if dom is not None and m.domain != dom and not (dom == "item" and m.domain == "desecrated"):
                continue
            if affix_only and m.generation not in AFFIXES:
                continue
            if have is not None and m.generation in AFFIXES and m.domain == b.domain and m.spawn_weight(have) <= 0:
                continue
            if have is not None and m.generation not in AFFIXES and m.id not in b.implicits \
                    and m.weights and m.spawn_weight(have) <= 0:
                continue
            ok = True
            if values is not None:
                spans = _placeholders(m.text if n < 0 else m.text.split("\n")[n])
                ok = len(spans) == len(values) and all(lo - 1e-9 <= v <= hi + 1e-9 or lo - 1e-9 <= -v <= hi + 1e-9
                                                       for v, (lo, hi) in zip(values, spans))
            out.append(ModMatch(m, ok, n))
        out.sort(key=lambda t: (not t.in_range, t.line >= 0, t.mod.generation not in AFFIXES, -t.mod.level, t.mod.id))
        return tuple(out)

    def spawnable_mods(self, cls: str, item_level: int = 100,
                       affix_type: Union[str, Sequence[str], None] = ("prefix", "suffix", "unique")
                       ) -> tuple[Mod, ...]:
        """Union of the modifiers any base of an item class can roll (``"Map"``, ``"TowerAugmentation"``,
        ``"Relic"``, ``"Ring"`` ...).  Includes generation type ``unique`` by default because waystone
        modifiers use it.  Unknown class id -> ``ValueError``."""
        self._check_class(cls)

        def build():
            seen: dict[str, Mod] = {}
            for b in self.bases(cls):
                for m in self.eligible_mods(b, item_level, affix_type):
                    seen.setdefault(m.id, m)
            return tuple(sorted(seen.values(), key=lambda m: (m.generation, m.type, m.level, m.id)))
        gens = self._gens(affix_type)
        item_level = int(item_level)
        return self._memo(("spawnable", cls, item_level, gens), build)

    def _check_class(self, cls: str) -> None:
        if cls not in self._bases()["cls"]:
            raise ValueError(f"no base types of item class {cls!r}; use a class id from item_classes() "
                             f"or one of {sorted(self._TEXT_KINDS)}")

    _TEXT_KINDS = {"waystone": "Map", "map": "Map", "tablet": "TowerAugmentation", "relic": "Relic"}

    def mod_texts(self, kind: str, *, templates: bool = False) -> tuple[str, ...]:
        """Distinct modifier text lines for a regex builder: ``kind`` is ``"waystone"``, ``"tablet"``,
        ``"relic"`` or any item class id.  Lines keep their ranges (``"(15-25)% increased ..."``) unless
        ``templates`` is true (``"#% increased ..."``).  Sorted alphabetically.  An unknown ``kind``
        raises ``ValueError``."""
        cls = self._TEXT_KINDS.get(kind.lower(), kind)
        self._check_class(cls)

        def build():
            lines = set()
            for m in self.spawnable_mods(cls):
                for line in (m.template if templates else m.text).split("\n"):
                    if line.strip():
                        lines.add(line.strip())
            return tuple(sorted(lines, key=str.casefold))
        return self._memo(("texts", cls, templates), build)

    def implicits(self, base: BaseRef) -> tuple[Mod, ...]:
        """The implicit modifiers of a base type."""
        idx = self._mods()["id"]
        return tuple(idx[i] for i in self._base(base).implicits if i in idx)

    # ---- items (currency and other stackables) ---------------------------------------------------
    def _items(self) -> dict:
        def build():
            all_items = []
            for r in self._load("items"):
                ex = r.get("exchange") or {}
                all_items.append(Item(r["id"], r["name"], r["cls"], r["kind"], tuple(r.get("tags", ())),
                                      r.get("drop", 0), r.get("desc", ""), r.get("dir", ""), r.get("stack", 0),
                                      bool(r.get("trade")), ex.get("id", ""), ex.get("category", "")))
            by_name: dict[str, list[Item]] = {}
            by_kind: dict[str, list[Item]] = {}
            for i in all_items:
                by_name.setdefault(_fold(i.name), []).append(i)
                by_kind.setdefault(i.kind, []).append(i)
            return {"all": tuple(all_items), "id": {i.id: i for i in all_items}, "name": by_name,
                    "kind": {k: tuple(v) for k, v in by_kind.items()}}
        return self._once("items", build, "items")

    def items(self, kind: Optional[str] = None) -> tuple[Item, ...]:
        """Currency and other stackables.  Kinds: currency, essence, catalyst, emotion, omen, rune,
        soul_core, idol, abyssal_eye, congealed_mist, fragment, uncut_gem."""
        idx = self._items()
        return idx["all"] if kind is None else idx["kind"].get(kind, ())

    def item(self, item_id: str) -> Item:
        return self._items()["id"][item_id]

    def find_item(self, name: str) -> Optional[Item]:
        idx = self._items()
        hit = idx["id"].get(name)
        if hit is not None:
            return hit
        group = idx["name"].get(_fold(name))
        return group[0] if group else None

    def currency(self) -> tuple[Item, ...]:
        return self.items("currency")

    def catalysts(self) -> tuple[Item, ...]:
        return self.items("catalyst")

    def omens(self) -> tuple[Item, ...]:
        return self.items("omen")

    # ---- augments --------------------------------------------------------------------------------
    def _augments(self) -> dict:
        def build():
            out = []
            for r in self._load("augments"):
                slots = tuple(AugmentSlot(s["slot"], tuple(s.get("targets", ())), tuple(s.get("text", ())),
                                          tuple(s.get("stats", ())), tuple(s.get("bonded", ())),
                                          tuple(s.get("bonded_stats", ()))) for s in r.get("slots", ()))
                out.append(Augment(r["id"], r["name"], r["kind"], r.get("type_name", ""), r.get("lvl", 0),
                                   r.get("drop", 0), tuple(r.get("tags", ())), r.get("limit", ""), slots,
                                   bool(r.get("trade"))))
            by_name: dict[str, list[Augment]] = {}
            for a in out:
                by_name.setdefault(_fold(a.name), []).append(a)
            return {"all": tuple(out), "id": {a.id: a for a in out}, "name": by_name}
        return self._once("augments", build, "augments")

    def augments(self, kind: Optional[str] = None, *, for_base: Optional[BaseRef] = None) -> tuple[Augment, ...]:
        """Runes, soul cores, idols ...; ``for_base`` keeps those with an effect on that base type."""
        out = self._augments()["all"]
        if kind is not None:
            out = tuple(a for a in out if a.kind == kind)
        if for_base is not None:
            b = self._base(for_base)
            out = tuple(a for a in out if self.augment_effect(a, b) is not None)
        return out

    def find_augment(self, name: str) -> Optional[Augment]:
        idx = self._augments()
        hit = idx["id"].get(name)
        if hit is not None:
            return hit
        group = idx["name"].get(_fold(name))
        return group[0] if group else None

    def augment_effect(self, augment: Union[Augment, str], base: BaseRef) -> Optional[AugmentSlot]:
        """The effect an augment has when socketed into ``base`` (a Base, base name or item class id);
        None when it has no effect there.  The most specific slot category wins
        (``Helmet`` over ``Armour`` over ``All``)."""
        aug = augment if isinstance(augment, Augment) else self.find_augment(augment)
        if aug is None:
            raise LookupError(f"unknown augment: {augment!r}")
        cls, martial, armour = self._slot_traits(base)
        best, best_score = None, 0
        for slot in aug.slots:
            score = max((_term_matches(t, cls, martial, armour) for t in slot_terms(slot.slot)), default=0)
            if score > best_score:
                best, best_score = slot, score
        return best

    def _slot_traits(self, base: BaseRef) -> tuple[str, bool, bool]:
        if isinstance(base, str) and base in self._bases()["cls"]:
            sample = self._bases()["cls"][base][0]
        else:
            sample = self._base(base)
        return sample.cls, sample.is_martial_weapon, sample.is_armour

    # ---- essences --------------------------------------------------------------------------------
    def _essences(self) -> dict:
        def build():
            out = tuple(Essence(r["id"], r["name"], r.get("type", ""), r.get("tier", ""), r.get("tier_level", 0),
                                MappingProxyType(dict(r.get("mods") or {})), r.get("desc", ""), r.get("drop", 0))
                        for r in self._load("essences"))
            return {"all": out, "id": {e.id: e for e in out}, "name": {_fold(e.name): e for e in out}}
        return self._once("essences", build, "essences")

    def essences(self, type: Optional[str] = None, tier: Optional[str] = None) -> tuple[Essence, ...]:
        out = self._essences()["all"]
        if type is not None or tier is not None:
            out = tuple(e for e in out if (type is None or e.type.lower() == type.lower())
                        and (tier is None or e.tier == tier))
        return out

    def find_essence(self, name: str) -> Optional[Essence]:
        idx = self._essences()
        return idx["id"].get(name) or idx["name"].get(_fold(name))

    def essence_mod(self, essence: Union[Essence, str], base: BaseRef) -> Optional[Mod]:
        """The modifier an essence guarantees on ``base`` (Base, base name or item class id); None when
        the essence cannot be used on that item class."""
        ess = essence if isinstance(essence, Essence) else self.find_essence(essence)
        if ess is None:
            raise LookupError(f"unknown essence: {essence!r}")
        cls = base if isinstance(base, str) and base in ess.mods else None
        if cls is None:
            if isinstance(base, str) and base in self._bases()["cls"]:
                cls = base
            else:
                cls = self._base(base).cls
        mod_id = ess.mods.get(cls)
        return self._mods()["id"].get(mod_id) if mod_id else None

    # ---- emotions and instilling -----------------------------------------------------------------
    def _emotions(self) -> dict:
        def build():
            out = tuple(Emotion(r["id"], r["name"], r["emotion"], bool(r.get("ancient")), r.get("tier_level", 0),
                                MappingProxyType({k: MappingProxyType(dict(v)) for k, v in (r.get("jewel_mods") or {}).items()}),
                                r.get("desc", ""), r.get("dir", "")) for r in self._load("emotions"))
            by_key: dict[tuple[str, bool], Emotion] = {}
            for e in out:
                by_key.setdefault((_emotion_key(e.name), e.ancient), e)
            return {"all": out, "id": {e.id: e for e in out}, "name": {_fold(e.name): e for e in out}, "key": by_key}
        return self._once("emotions", build, "emotions")

    def emotions(self, ancient: Optional[bool] = False) -> tuple[Emotion, ...]:
        """Liquid emotions in tier order.  ``ancient=True`` for the Ancient variants, ``None`` for both."""
        out = self._emotions()["all"]
        return out if ancient is None else tuple(e for e in out if e.ancient == ancient)

    def find_emotion(self, name: str, ancient: Optional[bool] = None) -> Optional[Emotion]:
        """By full name (``"Diluted Liquid Ire"``), short word (``"Ire"``), old name (``"Distilled Ire"``)
        or id.  A short word resolves to the normal variant unless ``ancient=True`` or the name says so."""
        idx = self._emotions()
        hit = idx["id"].get(name) or idx["name"].get(_fold(name))
        if hit is not None and (ancient is None or hit.ancient == ancient):
            return hit
        want = ancient if ancient is not None else _fold(name).startswith("ancient ")
        return idx["key"].get((_emotion_key(name), want))

    def emotion_mods(self, emotion: Union[Emotion, str], jewel: Optional[str] = None) -> dict[str, dict[str, Mod]]:
        """Jewel modifiers an emotion crafts: ``{jewel name: {"prefix"|"suffix": Mod}}``."""
        emo = emotion if isinstance(emotion, Emotion) else self.find_emotion(emotion)
        if emo is None:
            raise LookupError(f"unknown emotion: {emotion!r}")
        idx = self._mods()["id"]
        return {j: {slot: idx[mid] for slot, mid in slots.items() if mid in idx}
                for j, slots in emo.jewel_mods.items() if jewel is None or _fold(j) == _fold(jewel)}

    def _anoints(self) -> dict:
        def build():
            out = tuple(Anoint(r["id"], r["name"], tuple(r["recipe"]), tuple(x or "" for x in r.get("emotions", ())),
                               tuple(r.get("stats", ())), r.get("kind", "notable")) for r in self._load("anoints"))
            by_name: dict[str, list[Anoint]] = {}
            by_recipe: dict[tuple[str, ...], Anoint] = {}
            using: dict[str, list[Anoint]] = {}
            for a in out:
                by_name.setdefault(_fold(a.name), []).append(a)
                by_recipe.setdefault(tuple(_fold(x) for x in a.recipe), a)
                for word in set(a.recipe):
                    using.setdefault(_fold(word), []).append(a)
            return {"all": out, "id": {a.id: a for a in out}, "name": by_name, "recipe": by_recipe,
                    "using": {k: tuple(v) for k, v in using.items()}}
        return self._once("anoints", build, "anoints")

    def anoints(self) -> tuple[Anoint, ...]:
        """Every notable with an instilling recipe, by name."""
        return self._anoints()["all"]

    def find_anoint(self, name: str) -> Optional[Anoint]:
        group = self._anoints()["name"].get(_fold(name))
        return group[0] if group else None

    def _emotion_word(self, emotion: Union[Emotion, str]) -> str:
        if isinstance(emotion, Emotion):
            return _fold(emotion.emotion)
        found = self.find_emotion(emotion)
        return _fold(found.emotion) if found else _emotion_key(emotion)

    def anoint_for(self, first: Union[Emotion, str, Sequence[Union[Emotion, str]]],
                   second: Union[Emotion, str, None] = None,
                   third: Union[Emotion, str, None] = None, *, any_order: bool = False) -> Optional[Anoint]:
        """The notable three emotions instil.  **Order matters** (the same three emotions in another
        order give a different notable); pass ``any_order=True`` to get the first notable that uses
        exactly these three in any order.  Accepts three arguments or one sequence of three."""
        seq = list(first) if second is None and not isinstance(first, (str, Emotion)) else [first, second, third]
        if len(seq) != 3 or any(x is None for x in seq):
            raise ValueError("anoint_for needs exactly three emotions")
        words = tuple(self._emotion_word(x) for x in seq)
        idx = self._anoints()
        hit = idx["recipe"].get(words)
        if hit is None and any_order:
            want = sorted(words)
            for a in idx["using"].get(words[0], ()):
                if sorted(_fold(x) for x in a.recipe) == want:
                    return a
        return hit

    def anoints_using(self, *emotions: Union[Emotion, str]) -> tuple[Anoint, ...]:
        """Notables whose recipe contains all the given emotions (any position)."""
        if not emotions:
            return self.anoints()
        words = [self._emotion_word(e) for e in emotions]
        return tuple(a for a in self._anoints()["using"].get(words[0], ())
                     if all(w in [_fold(x) for x in a.recipe] for w in words))

    def anoint_emotions(self, anoint: Union[Anoint, str]) -> tuple[Emotion, ...]:
        """The three Emotion items of a recipe, in order."""
        a = anoint if isinstance(anoint, Anoint) else self.find_anoint(anoint)
        if a is None:
            raise LookupError(f"unknown notable: {anoint!r}")
        idx = self._emotions()["id"]
        return tuple(idx[i] for i in a.emotion_ids if i in idx)

    # ---- uniques ---------------------------------------------------------------------------------
    def _uniques(self) -> dict:
        def build():
            out = tuple(Unique(r["name"], r.get("base", ""), r.get("cls", ""), r.get("category", ""),
                               bool(r.get("trade")), bool(r.get("detail")), tuple(r.get("implicits", ())),
                               tuple(r.get("mods", ())), tuple(r.get("variants", ())), r.get("league", ""),
                               r.get("source", ""), r.get("req_level", 0)) for r in self._load("uniques"))
            by_name: dict[str, list[Unique]] = {}
            by_base: dict[str, list[Unique]] = {}
            for u in out:
                by_name.setdefault(_fold(u.name), []).append(u)
                by_base.setdefault(_fold(u.base), []).append(u)
            return {"all": out, "name": by_name, "base": {k: tuple(v) for k, v in by_base.items()}}
        return self._once("uniques", build, "uniques")

    def uniques(self, cls: Optional[str] = None) -> tuple[Unique, ...]:
        out = self._uniques()["all"]
        return out if cls is None else tuple(u for u in out if u.cls == cls)

    def find_unique(self, name: str, base: Optional[str] = None) -> Optional[Unique]:
        group = self._uniques()["name"].get(_fold(name), ())
        if base is not None:
            group = [u for u in group if _fold(u.base) == _fold(base)]
        return group[0] if group else None

    def uniques_for_base(self, base: BaseRef) -> tuple[Unique, ...]:
        name = base.name if isinstance(base, Base) else base
        return self._uniques()["base"].get(_fold(name), ())

    # ---- gems ------------------------------------------------------------------------------------
    def _gems(self) -> dict:
        def build():
            out = tuple(Gem(r["id"], r["name"], r.get("type", ""), r.get("color", ""), tuple(r.get("tags", ())),
                            r.get("tier", 0), tuple(r.get("attr", (0, 0, 0))), tuple(r.get("skills", ())),
                            bool(r.get("lineage")), r.get("text", ""), tuple(r.get("weapons", ())),
                            bool(r.get("trade"))) for r in self._load("gems"))
            by_name: dict[str, list[Gem]] = {}
            for g in out:
                by_name.setdefault(_fold(g.name), []).append(g)
            for group in by_name.values():
                group.sort(key=lambda g: not g.tradeable)
            return {"all": out, "id": {g.id: g for g in out}, "name": by_name}
        return self._once("gems", build, "gems")

    def gems(self, type: Optional[str] = None, *, tag: Optional[str] = None,
             tradeable_only: bool = False) -> tuple[Gem, ...]:
        """Gems; ``type`` is ``"active"``, ``"support"`` or ``"spirit"`` (meta gems)."""
        out = self._gems()["all"]
        if type is not None or tag is not None or tradeable_only:
            out = tuple(g for g in out if (type is None or g.type == type) and (tag is None or tag in g.tags)
                        and (g.tradeable or not tradeable_only))
        return out

    def find_gem(self, name: str) -> Optional[Gem]:
        idx = self._gems()
        hit = idx["id"].get(name)
        if hit is not None:
            return hit
        group = idx["name"].get(_fold(name))
        return group[0] if group else None

    # ---- quest rewards ---------------------------------------------------------------------------
    def quest_rewards(self, act: Optional[int] = None) -> tuple[QuestReward, ...]:
        """Permanent character bonuses from the campaign, in route order."""
        out = self._once("quests", lambda: tuple(
            QuestReward(r.get("act") or 0, r.get("label", ""), r.get("area", ""), r.get("source", ""),
                        r.get("area_level", 0), r.get("reward", ""), tuple(r.get("options", ())),
                        r.get("weapon_set_points", 0)) for r in self._load("quest_rewards")), "quest_rewards")
        return out if act is None else tuple(q for q in out if q.act == act)

    # ---- search ----------------------------------------------------------------------------------
    _SEARCH_KINDS = ("base", "item", "unique", "gem", "anoint")

    def _search_index(self, kind: str) -> tuple[tuple[str, str, Any, bool], ...]:
        def build():
            if kind == "base":
                rows = [(b.name, b, b.tradeable) for b in self.bases()]
            elif kind == "item":
                rows = [(i.name, i, i.tradeable) for i in self.items()]
            elif kind == "unique":
                rows = [(u.name, u, u.tradeable) for u in self.uniques()]
            elif kind == "gem":
                rows = [(g.name, g, g.tradeable) for g in self.gems()]
            elif kind == "anoint":
                rows = [(a.name, a, True) for a in self.anoints()]
            elif kind == "mod":
                rows = [(m.text.replace("\n", " / "), m, m.generation in AFFIXES) for m in self.mods() if m.text]
            else:
                raise ValueError(f"unknown search kind {kind!r}; use one of "
                                 f"{self._SEARCH_KINDS + ('mod',)}")
            seen, out = set(), []
            for name, obj, preferred in sorted(rows, key=lambda r: not r[2]):
                folded = _fold(name)
                if kind != "mod" and folded in seen:
                    continue
                seen.add(folded)
                out.append((folded, name, obj, preferred))
            return tuple(out)
        return self._once("search:" + kind, build)

    def search(self, query: str, kinds: Union[str, Sequence[str], None] = None, limit: int = 20) -> tuple[SearchHit, ...]:
        """Ranked name search with typo tolerance.

        ``kinds``: any of ``base item unique gem anoint mod`` (default: all but ``mod``; ``mod`` searches
        modifier text).  Scores: 100 exact, 90 prefix, 80 every word starts a word of the name, 70
        substring, 40-60 fuzzy (``difflib``).  Names the trade site lists rank first within a score."""
        q = _fold(query)
        if not q or limit <= 0:
            return ()
        wanted = self._SEARCH_KINDS if kinds is None else ((kinds,) if isinstance(kinds, str) else tuple(kinds))

        def build():
            q_words = q.split()
            hits: list[tuple[float, int, str, SearchHit]] = []
            weak: list[tuple[str, str, str, Any]] = []
            for order, kind in enumerate(wanted):
                for folded, name, obj, preferred in self._search_index(kind):
                    if folded == q:
                        score = 100.0
                    elif folded.startswith(q):
                        score = 90.0
                    else:
                        words = folded.split()
                        if all(any(w.startswith(qw) for w in words) for qw in q_words):
                            score = 80.0
                        elif q in folded:
                            score = 70.0
                        else:
                            if kind != "mod":
                                weak.append((folded, name, kind, obj))
                            continue
                    score -= min(len(folded) - len(q), 40) / 20.0 + (0.0 if preferred else 0.5)
                    hits.append((-score, order, name, SearchHit(kind, name, round(score, 2), obj)))
            if len(hits) < limit and weak and len(q) >= 3:
                lookup: dict[str, list[tuple[str, str, Any]]] = {}
                for folded, name, kind, obj in weak:
                    lookup.setdefault(folded, []).append((name, kind, obj))
                matcher = difflib.SequenceMatcher(None, "", q)
                for folded in difflib.get_close_matches(q, list(lookup), n=limit, cutoff=0.72):
                    matcher.set_seq1(folded)
                    score = round(40.0 + 20.0 * matcher.ratio(), 2)
                    for name, kind, obj in lookup[folded]:
                        hits.append((-score, wanted.index(kind), name, SearchHit(kind, name, score, obj)))
            hits.sort(key=lambda h: h[:3])
            return tuple(h[3] for h in hits[:limit])
        return self._memo(("search", q, wanted, limit), build)


# --------------------------------------------------------------------------------------------------
# Default instance and module-level API
# --------------------------------------------------------------------------------------------------
_default: Optional[GameData] = None
_default_lock = threading.Lock()


def default() -> GameData:
    """The shared instance for ``data_dir()`` (re-created when ``$POE2MT_GAMEDATA_DIR`` changes)."""
    global _default
    path = data_dir()
    inst = _default
    if inst is None or inst.path != path:
        with _default_lock:
            if _default is None or _default.path != path:
                _default = GameData(path)
            inst = _default
    return inst


def use(path: Union[str, Path, None]) -> GameData:
    """Point the module-level API at another data directory (an updated revision, a test folder);
    ``None`` goes back to ``$POE2MT_GAMEDATA_DIR`` / the bundled data.  Returns the new instance.
    The manifest is read first, so a broken directory raises ``GameDataError`` and the previous
    data stays active."""
    global _default
    if path is None:
        os.environ.pop(ENV_DIR, None)
        with _default_lock:
            _default = None
        return default()
    inst = GameData(path)
    inst.manifest()
    os.environ[ENV_DIR] = str(inst.path)
    with _default_lock:
        _default = inst
    return inst


def _export(name: str):
    method = getattr(GameData, name)

    def call(*args, **kwargs):
        return getattr(default(), name)(*args, **kwargs)
    call.__name__ = name
    call.__qualname__ = name
    call.__doc__ = method.__doc__
    call.__wrapped__ = method
    return call


for _name in ("revision", "manifest", "available", "verify", "limitations", "item_classes", "class_name",
              "tags", "bases", "base", "find_base", "find_bases", "resolve_base", "mods", "mod",
              "eligible_mods", "generation_types", "spawn_weight", "mod_tiers", "tier_of", "mods_by_tag", "mods_by_group",
              "find_mods", "spawnable_mods", "mod_texts", "implicits", "items", "item", "find_item",
              "currency", "catalysts", "omens", "augments", "find_augment", "augment_effect", "essences",
              "find_essence", "essence_mod", "emotions", "find_emotion", "emotion_mods", "anoints",
              "find_anoint", "anoint_for", "anoints_using", "anoint_emotions", "uniques", "find_unique",
              "uniques_for_base", "gems", "find_gem", "quest_rewards", "search"):
    globals()[_name] = _export(_name)
del _name
