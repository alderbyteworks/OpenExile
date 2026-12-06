"""Path of Building 2 integration (BLD-03, spec section 6.1).

GTK-free. Everything here blocks: call it from a worker thread (``core.ui`` async helper).

* Build codes: ``decode_build_code`` / ``encode_build_code`` (url-safe base64 of zlib-compressed XML).
* Links: ``parse_build_link`` recognises pobb.in, poe.ninja (shared codes and character profiles),
  maxroll, poe2db, pastebin, rentry and ``pob2://`` URIs; ``fetch_build`` downloads them through
  ``core.net`` (cached, offline fallback with the data age).
* poe.ninja characters: ``ninja_build_leagues``, ``ninja_list_characters`` and
  ``ninja_character_build`` (the same export PoB2 opens from a poe.ninja profile).
* ``parse_build_xml`` turns the XML into a ``BuildSnapshot``: class/ascendancy, level, item sets and
  weapon sets, equipment per slot (raw PoB item text plus a ``core.item`` parse of a game-format
  rendering), skill groups and gems, passive specs, jewels, config sets and the embedded PlayerStat
  values. The original input is kept verbatim (``ImportedBuild.original_text``).
* Headless calculation: ``calculate`` runs ``dev/pob_bridge/multitool_bridge.lua`` with luajit inside a
  PathOfBuilding-PoE2 checkout (``install_runtime`` clones the pinned revision into the XDG cache), in a
  private per-job directory with time and output limits, and returns a ``CalcResult`` for the build and
  for each item swap. When the engine is unavailable or fails, ``approximate_swaps`` gives a transparent,
  clearly labelled delta for simple stats on top of the embedded PlayerStats.
* ``BuildLibrary`` stores imports and item insertions (with undo) in the shared SQLite database.

See docs/dev/pob.md.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from core import net

__all__ = [
    "PobError", "BuildCodeError", "UnsupportedBuild", "FetchError", "RuntimeUnavailable", "Busy",
    "decode_build_code", "encode_build_code", "classify_input", "parse_build_link", "BuildLink",
    "fetch_build", "import_build", "ImportedBuild", "parse_build_xml", "BuildSnapshot", "BuildItem",
    "ItemLine", "Gem", "SkillGroup", "SkillSet", "PassiveSpec", "ItemSet", "ConfigSet",
    "pob_item_to_game_text", "candidate_slots", "insert_item", "ninja_build_leagues",
    "ninja_list_characters", "ninja_character_build", "normalize_account", "NinjaCharacter",
    "runtime_status", "RuntimeStatus", "install_runtime", "doctor", "calculate", "run_bridge",
    "CalcResult", "SwapRequest", "SwapResult", "approximate_swaps", "stat_deltas", "StatDelta",
    "STAT_META", "format_stat", "BuildLibrary", "LibraryEntry", "data_age_text",
]

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data" / "pob"
BRIDGE_PATH = REPO_ROOT / "dev" / "pob_bridge" / "multitool_bridge.lua"
BRIDGE_PROTOCOL = 1

POB_REPO_URL = "https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git"
#: Revision the bridge was verified against (PoB2 v0.23.1, 2026-11-10). See data/pob/manifest.json.
POB_PINNED_COMMIT = "601768bd105869618c3d6581b883e5d7aeec91b2"
POB_PINNED_VERSION = "0.23.1"

MAX_CODE_CHARS = 4 * 1024 * 1024
MAX_XML_BYTES = 32 * 1024 * 1024
DEFAULT_CALC_TIMEOUT = 120.0
MAX_RESULT_BYTES = 16 * 1024 * 1024
LOG_TAIL_BYTES = 64 * 1024

BUILD_CODE_TTL = 30 * 86400        # shared codes never change; keep a month
CHARACTER_TTL = 10 * 60            # live characters change; refresh after 10 minutes
LEAGUES_TTL = 6 * 3600


# ----------------------------------------------------------------------------------------------
# errors
# ----------------------------------------------------------------------------------------------

class PobError(Exception):
    """Base class of every error raised on purpose by this module."""


class BuildCodeError(PobError):
    """The text is not a valid PoB build code / XML."""


class UnsupportedBuild(PobError):
    """Valid PoB data this app cannot use (PoE1 build, unknown format)."""


class FetchError(PobError):
    """A build link could not be downloaded. ``cause`` is the ``net`` error when there is one."""

    def __init__(self, message: str, cause: Optional[BaseException] = None):
        super().__init__(message)
        self.cause = cause


class RuntimeUnavailable(PobError):
    """The headless PoB engine is not installed or cannot start here."""


class Busy(PobError):
    """Too many calculations queued; try again shortly."""


# ----------------------------------------------------------------------------------------------
# build codes
# ----------------------------------------------------------------------------------------------

_B64_CLEAN = re.compile(r"\s+")


def _inflate_limited(data: bytes, limit: int = MAX_XML_BYTES) -> bytes:
    for wbits in (15 + 32, -15):          # zlib/gzip auto-detect, then raw deflate
        d = zlib.decompressobj(wbits)
        try:
            out = d.decompress(data, limit + 1)
        except zlib.error:
            continue
        if len(out) > limit or d.unconsumed_tail:
            raise BuildCodeError(f"build is larger than {limit // (1024 * 1024)} MB once decompressed")
        if not d.eof:
            raise BuildCodeError("build code is truncated (incomplete zlib stream) - copy it again")
        return out
    raise BuildCodeError("not a Path of Building code (data is not zlib-compressed)")


def decode_build_code(code: str) -> str:
    """Build code -> XML text. Accepts url-safe and standard base64, with or without padding."""
    if not isinstance(code, str):
        raise BuildCodeError("build code must be text")
    text = _B64_CLEAN.sub("", code)
    if not text:
        raise BuildCodeError("build code is empty")
    if len(text) > MAX_CODE_CHARS:
        raise BuildCodeError("build code is too long")
    if not re.fullmatch(r"[A-Za-z0-9+/_\-]+=*", text):
        raise BuildCodeError("not a Path of Building code (unexpected characters)")
    text = text.rstrip("=")
    text = text.replace("+", "-").replace("/", "_")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise BuildCodeError(f"not a Path of Building code ({exc})") from None
    xml = _inflate_limited(raw)
    try:
        out = xml.decode("utf-8")
    except UnicodeDecodeError:
        out = xml.decode("latin-1")
    out = out.lstrip("﻿")
    _check_xml_root(out)
    return out


def encode_build_code(xml: str) -> str:
    """XML text -> build code exactly as PoB2 exports it (zlib level 9, url-safe base64, padded)."""
    if not isinstance(xml, str) or not xml.strip():
        raise BuildCodeError("nothing to encode")
    return base64.urlsafe_b64encode(zlib.compress(xml.encode("utf-8"), 9)).decode("ascii")


def _check_xml_root(xml: str) -> str:
    head = xml[:4096]
    if re.search(r"<!DOCTYPE|<!ENTITY", head, re.I):
        raise BuildCodeError("build XML with a DOCTYPE/ENTITY declaration is refused")
    m = re.search(r"<(PathOfBuilding2?|[A-Za-z_][\w.-]*)[\s>/]", head)
    if not m:
        raise BuildCodeError("not a Path of Building build (no XML root element)")
    root = m.group(1)
    if root == "PathOfBuilding":
        raise UnsupportedBuild("this is a Path of Exile 1 build (Path of Building 1); PoE2 builds only")
    if root != "PathOfBuilding2":
        raise UnsupportedBuild(f"unknown XML document <{root}>, expected a Path of Building 2 build")
    return root


# ----------------------------------------------------------------------------------------------
# links and input classification
# ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class BuildLink:
    """A recognised build link. ``raw_url`` returns the build code (or XML) as plain text."""

    site: str                 # pobbin | poeninja | poeninja-character | maxroll | poe2db | pastebin | rentry
    id: str
    url: str                  # canonical page link
    raw_url: str
    account: Optional[str] = None
    league: Optional[str] = None
    character: Optional[str] = None

    @property
    def label(self) -> str:
        return SITE_LABELS.get(self.site, self.site)

    @property
    def is_character(self) -> bool:
        return self.site == "poeninja-character"


SITE_LABELS = {
    "pobbin": "pobb.in", "poeninja": "poe.ninja", "poeninja-character": "poe.ninja character",
    "maxroll": "Maxroll", "poe2db": "poe2db.tw", "pastebin": "Pastebin", "rentry": "Rentry",
    "code": "Build code", "xml": "Build XML", "file": "File",
}

_SEG = r"([^/?#\s]+)"
_LINK_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("poeninja-character", re.compile(r"^(?:https?://)?(?:www\.)?poe\.ninja/poe2/profile/" + _SEG + "/" + _SEG + r"/character/" + _SEG, re.I)),
    ("poeninja-character-b", re.compile(r"^(?:https?://)?(?:www\.)?poe\.ninja/poe2/builds/" + _SEG + r"/character/" + _SEG + "/" + _SEG, re.I)),
    ("poeninja-code-profile", re.compile(r"^(?:https?://)?(?:www\.)?poe\.ninja/poe2/pob/(?:raw/)?profile/code/" + _SEG + "/" + _SEG + "/" + _SEG, re.I)),
    ("poeninja", re.compile(r"^(?:https?://)?(?:www\.)?poe2?\.ninja/(?:poe2/)?pob/(?:raw/)?([A-Za-z0-9]+)/?(?:[?#].*)?$", re.I)),
    ("pobbin", re.compile(r"^(?:https?://)?(?:www\.)?pobb\.in/(?:pob/)?([A-Za-z0-9_\-]+)(?:/raw)?/?(?:[?#].*)?$", re.I)),
    ("maxroll", re.compile(r"^(?:https?://)?(?:www\.)?maxroll\.gg/poe2/(?:api/)?pob/([A-Za-z0-9_\-]+)", re.I)),
    ("poe2db", re.compile(r"^(?:https?://)?(?:www\.)?poe2db\.tw/pob/([A-Za-z0-9_\-]+)", re.I)),
    ("pastebin", re.compile(r"^(?:https?://)?(?:www\.)?pastebinp?\.com/(?:raw/)?([A-Za-z0-9]+)/?$", re.I)),
    ("rentry", re.compile(r"^(?:https?://)?(?:www\.)?rentry\.(?:co|org)/(?:paste/)?([A-Za-z0-9_\-]+)(?:/raw)?/?$", re.I)),
]


def normalize_account(account: str) -> str:
    """``Name#1234`` (in-game form) -> ``Name-1234`` (poe.ninja URL form)."""
    account = (account or "").strip()
    return re.sub(r"#(\d{4})$", r"-\1", account)


def _q(segment: str) -> str:
    return urllib.parse.quote(urllib.parse.unquote(segment), safe="")


def ninja_character_link(account: str, league_url: str, character: str) -> BuildLink:
    account, league_url, character = normalize_account(account), league_url.strip(), character.strip()
    a, l, c = _q(account), _q(league_url), _q(character)
    return BuildLink(
        site="poeninja-character", id=f"{account}/{league_url}/{character}",
        url=f"https://poe.ninja/poe2/profile/{a}/{l}/character/{c}",
        raw_url=f"https://poe.ninja/poe2/pob/raw/profile/code/{a}/{l}/{c}",
        account=urllib.parse.unquote(account), league=urllib.parse.unquote(league_url),
        character=urllib.parse.unquote(character))


def parse_build_link(text: str) -> Optional[BuildLink]:
    """Recognise a build link (or a ``pob2://site/id`` URI). Returns None for anything else."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    m = re.match(r"^pob2?:[/\\]*([a-z0-9]+)[/\\]+(.+)$", s, re.I)
    if m:
        site, rest = m.group(1).lower(), m.group(2).replace("\\", "/")
        mapping = {"pobbin": "https://pobb.in/", "poeninja": "https://poe.ninja/poe2/pob/",
                   "maxroll": "https://maxroll.gg/poe2/pob/", "poe2db": "https://poe2db.tw/pob/",
                   "pastebin": "https://pastebin.com/", "rentry": "https://rentry.co/"}
        if site not in mapping:
            return None
        s = mapping[site] + rest
    for kind, pattern in _LINK_PATTERNS:
        m = pattern.match(s)
        if not m:
            continue
        if kind == "poeninja-character":
            return ninja_character_link(m.group(1), m.group(2), m.group(3))
        if kind == "poeninja-character-b":
            return ninja_character_link(m.group(2), m.group(1), m.group(3))
        if kind == "poeninja-code-profile":
            return ninja_character_link(m.group(1), m.group(2), m.group(3))
        bid = m.group(1)
        if kind == "poeninja":
            return BuildLink("poeninja", bid, f"https://poe.ninja/poe2/pob/{bid}", f"https://poe.ninja/poe2/pob/raw/{bid}")
        if kind == "pobbin":
            if bid.lower() in {"u", "pob", "api", "about", "login"}:
                return None
            return BuildLink("pobbin", bid, f"https://pobb.in/{bid}", f"https://pobb.in/{bid}/raw")
        if kind == "maxroll":
            return BuildLink("maxroll", bid, f"https://maxroll.gg/poe2/pob/{bid}", f"https://maxroll.gg/poe2/api/pob/{bid}")
        if kind == "poe2db":
            return BuildLink("poe2db", bid, f"https://poe2db.tw/pob/{bid}", f"https://poe2db.tw/pob/{bid}/raw")
        if kind == "pastebin":
            return BuildLink("pastebin", bid, f"https://pastebin.com/{bid}", f"https://pastebin.com/raw/{bid}")
        if kind == "rentry":
            return BuildLink("rentry", bid, f"https://rentry.co/{bid}", f"https://rentry.co/paste/{bid}/raw")
    return None


def classify_input(text: Any) -> str:
    """``"empty" | "link" | "xml" | "code" | "unknown"`` for whatever the user pasted."""
    if not isinstance(text, str) or not text.strip():
        return "empty"
    s = text.strip()
    if parse_build_link(s):
        return "link"
    if s.startswith("<") or s.startswith("﻿<"):
        return "xml"
    compact = _B64_CLEAN.sub("", s)
    if len(compact) >= 40 and re.fullmatch(r"[A-Za-z0-9+/_\-]+=*", compact):
        return "code"
    return "unknown"


def data_age_text(epoch: Optional[float], now: Optional[float] = None) -> str:
    if not epoch:
        return "unknown age"
    secs = max(0.0, (now or time.time()) - epoch)
    if secs < 90:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 48 * 3600:
        return f"{int(secs // 3600)} h ago"
    return f"{int(secs // 86400)} days ago"


# ----------------------------------------------------------------------------------------------
# PoB item text
# ----------------------------------------------------------------------------------------------

_POB_KEYS = {
    "unique id", "item level", "quality", "sockets", "rune", "levelreq", "implicits", "variant",
    "selected variant", "selected alt variant", "selected alt variant two", "selected alt variant three",
    "has alt variant", "has alt variant two", "has alt variant three", "crafted", "prefix", "suffix",
    "league", "source", "upgrade", "catalyst", "catalystquality", "talisman tier", "radius",
    "limited to", "armour", "evasion", "energy shield", "ward", "runic ward", "spirit", "charm slots",
    "armourbasepercentile", "evasionbasepercentile", "energyshieldbasepercentile", "wardbasepercentile",
    "requires level", "requires", "item class", "rarity", "cluster jewel skill", "cluster jewel node count",
    "has variants", "foulborn", "split", "mirrored", "quality (attribute modifiers)", "corrupted",
    "unreleased", "item class:",
}
_FLAG_LINES = {"corrupted", "mirrored", "unidentified", "fractured item", "sanctified", "split",
               "twice corrupted", "unmodifiable", "synthesised item", "foulborn"}
_RANGE_RE = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")
_TAG_RE = re.compile(r"^\{([a-z]+)(?::([^}]*))?\}")


@dataclass
class ItemLine:
    """One modifier line of a PoB item, with PoB's markup resolved."""

    text: str                       # rolled text, ranges resolved: "+70 to maximum Life"
    raw: str                        # line as stored by PoB, markup included
    kind: str                       # enchant | rune | implicit | explicit | crafted | fractured | desecrated | custom
    variants: tuple[int, ...] = ()
    range: Optional[float] = None
    tags: tuple[str, ...] = ()


@dataclass
class BuildItem:
    """One item of the build (``<Item>``)."""

    id: int
    raw: str                                  # PoB item text, verbatim (without ModRange children)
    rarity: str = "NORMAL"                    # NORMAL MAGIC RARE UNIQUE RELIC
    name: str = ""
    base: str = ""
    item_level: Optional[int] = None
    quality: Optional[int] = None
    level_req: Optional[int] = None
    sockets: str = ""
    runes: list[str] = field(default_factory=list)
    properties: dict[str, str] = field(default_factory=dict)
    lines: list[ItemLine] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    affixes: list[tuple[str, str]] = field(default_factory=list)   # ("prefix", "IncreasedLife7")
    variant: Optional[int] = None
    variants: list[str] = field(default_factory=list)

    @property
    def display_name(self) -> str:
        if self.rarity in ("RARE", "UNIQUE", "RELIC") and self.base and self.base != self.name:
            return f"{self.name}, {self.base}"
        return self.name or self.base

    @property
    def rarity_title(self) -> str:
        return self.rarity.title()

    def mods(self, *kinds: str) -> list[ItemLine]:
        return [ln for ln in self.lines if not kinds or ln.kind in kinds]

    @property
    def implicits(self) -> list[ItemLine]:
        return self.mods("implicit")

    @property
    def explicits(self) -> list[ItemLine]:
        return self.mods("explicit", "crafted", "fractured", "desecrated", "custom")

    @property
    def corrupted(self) -> bool:
        return "corrupted" in self.flags

    def game_text(self, item_class: Optional[str] = None) -> str:
        return pob_item_to_game_text(self, item_class=item_class)

    def parsed(self, item_class: Optional[str] = None):
        """``core.item.ParsedItem`` of the game-format rendering, or None if the parser refuses it."""
        try:
            from core.item import try_parse_item
        except Exception:      # pragma: no cover - core.item is part of the app
            return None
        return try_parse_item(self.game_text(item_class=item_class))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["display_name"] = self.display_name
        return d


def _resolve_ranges(text: str, rng: Optional[float]) -> str:
    if rng is None:
        rng = 0.5

    def sub(m: re.Match) -> str:
        lo_s, hi_s = m.group(1), m.group(2)
        lo, hi = float(lo_s), float(hi_s)
        val = lo + (hi - lo) * rng
        decimals = max(len(lo_s.split(".")[1]) if "." in lo_s else 0, len(hi_s.split(".")[1]) if "." in hi_s else 0)
        if decimals == 0:
            # PoB rounds rolled integers half away from zero
            return str(int(math.floor(val + 0.5)) if val >= 0 else -int(math.floor(-val + 0.5)))
        return f"{round(val, decimals):.{decimals}f}"

    return _RANGE_RE.sub(sub, text)


def parse_pob_item(raw: str, item_id: int = 0, mod_ranges: Optional[Mapping[int, float]] = None,
                   variant: Optional[int] = None) -> BuildItem:
    """Parse PoB's own item text (as stored in ``<Item>``). Never raises on odd lines.
    ``variant`` (the ``<Item variant="">`` attribute) is used when the text has no "Selected Variant"."""
    lines = [ln.strip() for ln in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if ln]
    item = BuildItem(id=item_id, raw=raw.strip())
    if not lines:
        return item
    idx = 0
    if lines[0].lower().startswith("item class:"):
        item.properties["Item Class"] = lines[0].split(":", 1)[1].strip()
        idx = 1
    if idx < len(lines) and lines[idx].lower().startswith("rarity:"):
        item.rarity = lines[idx].split(":", 1)[1].strip().upper()
        idx += 1
    name_lines: list[str] = []
    while idx < len(lines) and len(name_lines) < 2:
        ln = lines[idx]
        key = ln.split(":", 1)[0].strip().lower() if ":" in ln else None
        if key in _POB_KEYS or ln.startswith("{") or ln == "--------":
            break
        name_lines.append(ln)
        idx += 1
        if item.rarity in ("NORMAL", "MAGIC"):
            break
    if name_lines:
        item.name = name_lines[0]
        item.base = name_lines[1] if len(name_lines) > 1 else name_lines[0]
    implicit_count: Optional[int] = None
    mod_lines: list[str] = []
    for ln in lines[idx:]:
        if ln == "--------":
            continue
        if implicit_count is None:
            low = ln.lower()
            key, _, value = ln.partition(":")
            k = key.strip().lower()
            if ":" in ln and k in _POB_KEYS and not ln.startswith("{"):
                value = value.strip()
                if k == "implicits":
                    try:
                        implicit_count = int(value)
                    except ValueError:
                        implicit_count = 0
                elif k == "item level":
                    item.item_level = _to_int(value)
                elif k == "quality":
                    item.quality = _to_int(value.lstrip("+").rstrip("%").split(" ")[0])
                elif k in ("levelreq", "requires level"):
                    item.level_req = _to_int(value)
                elif k == "sockets":
                    item.sockets = value
                elif k == "rune":
                    item.runes.append(value)
                elif k == "variant":
                    item.variants.append(value)
                elif k == "selected variant":
                    item.variant = _to_int(value)
                elif k in ("prefix", "suffix"):
                    mod_id = re.sub(r"^\{range:[^}]*\}", "", value)
                    if mod_id and mod_id.lower() != "none":
                        item.affixes.append((k, mod_id))
                else:
                    item.properties[key.strip()] = value
                continue
            if low in _FLAG_LINES:
                item.flags.append(low)
                continue
            # no "Implicits:" line (game-format paste stored by PoB): everything else is a mod
            implicit_count = 0
        low = ln.lower()
        if low in _FLAG_LINES:
            item.flags.append(low)
            continue
        mod_lines.append(ln)
    if item.variants and item.variant is None:
        item.variant = variant if variant else len(item.variants)
    ranges = dict(mod_ranges or {})
    for pos, ln in enumerate(mod_lines, start=1):
        rest = ln
        kind_tags: list[str] = []
        variants: tuple[int, ...] = ()
        rng: Optional[float] = ranges.get(pos)
        tags: tuple[str, ...] = ()
        while True:
            m = _TAG_RE.match(rest)
            if not m:
                break
            tag, arg = m.group(1), m.group(2)
            rest = rest[m.end():]
            if tag == "variant" and arg:
                variants = tuple(v for v in (_to_int(x) for x in arg.split(",")) if v is not None)
            elif tag == "range" and arg:
                try:
                    rng = float(arg)
                except ValueError:
                    pass
            elif tag == "tags" and arg:
                tags = tuple(arg.split(","))
            else:
                kind_tags.append(tag)
        if variants and item.variant is not None and item.variant not in variants:
            continue
        is_implicit = implicit_count is not None and pos <= implicit_count
        if "rune" in kind_tags:
            kind = "rune"
        elif "enchant" in kind_tags:
            kind = "enchant"
        elif is_implicit:
            kind = "implicit"
        elif "fractured" in kind_tags:
            kind = "fractured"
        elif "desecrated" in kind_tags:
            kind = "desecrated"
        elif "crafted" in kind_tags:
            kind = "crafted"
        elif "custom" in kind_tags:
            kind = "custom"
        else:
            kind = "explicit"
        item.lines.append(ItemLine(text=_resolve_ranges(rest, rng), raw=ln, kind=kind,
                                   variants=variants, range=rng, tags=tags))
    return item


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


_SLOT_CLASS = {
    "Helmet": "Helmets", "Body Armour": "Body Armours", "Gloves": "Gloves", "Boots": "Boots",
    "Amulet": "Amulets", "Ring": "Rings", "Belt": "Belts", "Charm": "Charms", "Jewel": "Jewels",
}


def _item_class_for(item: BuildItem, slot: Optional[str] = None) -> Optional[str]:
    if item.properties.get("Item Class"):
        return item.properties["Item Class"]
    try:
        from core import gamedata
        base = gamedata.find_base(item.base) or gamedata.find_base(item.name)
        if base is not None:
            classes = gamedata.item_classes()
            info = classes.get(base.cls) if hasattr(classes, "get") else None
            if info and info.get("name"):
                return info["name"]
    except Exception:
        pass
    if slot:
        for prefix, cls in _SLOT_CLASS.items():
            if slot.startswith(prefix):
                return cls
        if slot.startswith("Flask"):
            return "Mana Flasks" if "Mana" in (item.base or item.name) else "Life Flasks"
    return None


def pob_item_to_game_text(item: BuildItem | str, item_class: Optional[str] = None, slot: Optional[str] = None) -> str:
    """Render a PoB item in the format the game copies with Ctrl+C (what ``core.item`` parses and
    what PoB itself accepts when pasted)."""
    if isinstance(item, str):
        item = parse_pob_item(item)
    out: list[str] = []
    cls = item_class or _item_class_for(item, slot)
    if cls:
        out.append(f"Item Class: {cls}")
    out.append(f"Rarity: {item.rarity.title()}")
    if item.rarity in ("RARE", "UNIQUE", "RELIC") and item.base and item.name != item.base:
        out += [item.name, item.base]
    else:
        out.append(item.name or item.base or "Unknown Item")
    sections: list[list[str]] = []
    props = []
    if item.quality:
        props.append(f"Quality: +{item.quality}% (augmented)")
    for key in ("Armour", "Evasion", "Energy Shield", "Spirit", "Charm Slots", "Radius", "Limited to"):
        if key in item.properties:
            label = "Evasion Rating" if key == "Evasion" else key
            props.append(f"{label}: {item.properties[key]}")
    if props:
        sections.append(props)
    if item.level_req:
        sections.append([f"Requires: Level {item.level_req}"])
    if item.sockets:
        sections.append([f"Sockets: {item.sockets}"])
    if item.item_level:
        sections.append([f"Item Level: {item.item_level}"])
    groups: dict[str, list[str]] = {}
    order = ["enchant", "rune", "implicit", "skill", "explicit"]
    for ln in item.lines:
        text = ln.text
        if ln.kind == "implicit" and text.startswith("Grants Skill:"):
            groups.setdefault("skill", []).append(text)
        elif ln.kind in ("enchant", "rune", "implicit"):
            groups.setdefault(ln.kind, []).append(f"{text} ({ln.kind})")
        elif ln.kind in ("crafted", "fractured", "desecrated"):
            groups.setdefault("explicit", []).append(f"{text} ({ln.kind})")
        else:
            groups.setdefault("explicit", []).append(text)
    for key in order:
        if groups.get(key):
            sections.append(groups[key])
    for flag in item.flags:
        sections.append([flag.title() if flag != "fractured item" else "Fractured Item"])
    for sec in sections:
        out.append("--------")
        out += sec
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------------------------------
# snapshot model
# ----------------------------------------------------------------------------------------------

@dataclass
class Gem:
    name: str
    skill_id: str = ""
    gem_id: str = ""
    level: Optional[int] = None
    quality: Optional[int] = None
    enabled: bool = True
    count: int = 1

    @property
    def is_support(self) -> bool:
        return "Support" in self.gem_id.rsplit("/", 1)[-1] or self.skill_id.startswith("Support")


@dataclass
class SkillGroup:
    label: str = ""
    slot: str = ""
    enabled: bool = True
    include_in_full_dps: bool = False
    main_active_skill: Optional[int] = None
    source: str = ""
    gems: list[Gem] = field(default_factory=list)

    @property
    def active_gems(self) -> list[Gem]:
        return [g for g in self.gems if not g.is_support]

    @property
    def supports(self) -> list[Gem]:
        return [g for g in self.gems if g.is_support]

    @property
    def display_name(self) -> str:
        if self.label:
            return self.label
        actives = self.active_gems
        if actives:
            idx = (self.main_active_skill or 1) - 1
            return actives[idx].name if 0 <= idx < len(actives) else actives[0].name
        return self.gems[0].name if self.gems else "(empty group)"


@dataclass
class SkillSet:
    id: int
    title: str = ""
    groups: list[SkillGroup] = field(default_factory=list)


@dataclass
class ItemSet:
    id: int
    title: str = ""
    use_second_weapon_set: bool = False
    slots: dict[str, int] = field(default_factory=dict)            # slot name -> item id (0 = empty)
    active_flags: dict[str, bool] = field(default_factory=dict)    # flask/charm "active"
    socket_nodes: dict[int, int] = field(default_factory=dict)     # jewel socket node -> item id (from SocketIdURL, ids may be absent)


@dataclass
class PassiveSpec:
    title: str = ""
    tree_version: str = ""
    class_id: Optional[int] = None
    ascend_class_id: Optional[int] = None
    ascendancy_internal_id: str = ""
    nodes: list[int] = field(default_factory=list)
    mastery_effects: str = ""
    jewel_sockets: dict[int, int] = field(default_factory=dict)    # node id -> item id
    url: str = ""
    attribute_overrides: dict[str, list[int]] = field(default_factory=dict)
    weapon_set_nodes: dict[int, list[int]] = field(default_factory=dict)   # 1 / 2 -> nodes paid with that set's points


@dataclass
class ConfigSet:
    id: int
    title: str = ""
    inputs: dict[str, Any] = field(default_factory=dict)
    placeholders: dict[str, Any] = field(default_factory=dict)


@dataclass
class BuildSnapshot:
    """Everything the app uses from a PoB2 build. Built by ``parse_build_xml``."""

    class_name: str = ""
    ascendancy: str = ""
    level: int = 1
    target_version: str = ""
    tree_version: str = ""
    main_socket_group: int = 1
    level_auto: bool = False
    player_stats: dict[str, float] = field(default_factory=dict)
    minion_stats: dict[str, float] = field(default_factory=dict)
    items: dict[int, BuildItem] = field(default_factory=dict)
    item_sets: list[ItemSet] = field(default_factory=list)
    active_item_set_id: Optional[int] = None
    skill_sets: list[SkillSet] = field(default_factory=list)
    active_skill_set_id: Optional[int] = None
    specs: list[PassiveSpec] = field(default_factory=list)
    active_spec_index: int = 0
    config_sets: list[ConfigSet] = field(default_factory=list)
    active_config_set_id: Optional[int] = None
    notes: str = ""
    edited_by_multitool: bool = False
    warnings: list[str] = field(default_factory=list)

    # ---- convenience views
    @property
    def ascendancy_or_class(self) -> str:
        return self.ascendancy if self.ascendancy and self.ascendancy != "None" else self.class_name

    @property
    def title(self) -> str:
        return f"Level {self.level} {self.ascendancy_or_class}".strip()

    @property
    def active_item_set(self) -> Optional[ItemSet]:
        for s in self.item_sets:
            if s.id == self.active_item_set_id:
                return s
        return self.item_sets[0] if self.item_sets else None

    @property
    def weapon_set(self) -> int:
        s = self.active_item_set
        return 2 if s and s.use_second_weapon_set else 1

    def equipment(self, item_set_id: Optional[int] = None, weapon_set: Optional[int] = None) -> dict[str, BuildItem]:
        """Slot -> item for an item set (default: active). Weapon slots follow the weapon set
        (``Weapon 1``/``Weapon 2`` show the swap items when weapon set 2 is active)."""
        s = next((x for x in self.item_sets if x.id == item_set_id), None) if item_set_id else self.active_item_set
        if s is None:
            return {}
        ws = weapon_set or (2 if s.use_second_weapon_set else 1)
        out: dict[str, BuildItem] = {}
        for slot, item_id in s.slots.items():
            if not item_id or item_id not in self.items:
                continue
            if slot.endswith(" Swap"):
                continue
            if slot.startswith("Weapon ") and ws == 2:
                swap_id = s.slots.get(slot + " Swap")
                if swap_id and swap_id in self.items:
                    out[slot] = self.items[swap_id]
                continue
            out[slot] = self.items[item_id]
        return out

    def weapon_sets(self, item_set_id: Optional[int] = None) -> dict[int, dict[str, Optional[BuildItem]]]:
        s = next((x for x in self.item_sets if x.id == item_set_id), None) if item_set_id else self.active_item_set
        res: dict[int, dict[str, Optional[BuildItem]]] = {1: {}, 2: {}}
        if s is None:
            return res
        for n in (1, 2):
            for hand in ("Weapon 1", "Weapon 2"):
                key = hand + (" Swap" if n == 2 else "")
                iid = s.slots.get(key)
                res[n][hand] = self.items.get(iid) if iid else None
        return res

    @property
    def active_spec(self) -> Optional[PassiveSpec]:
        if not self.specs:
            return None
        return self.specs[min(max(self.active_spec_index, 0), len(self.specs) - 1)]

    @property
    def passive_nodes(self) -> list[int]:
        spec = self.active_spec
        return list(spec.nodes) if spec else []

    def jewels(self) -> dict[int, BuildItem]:
        """Jewel socket node id -> socketed jewel of the active passive spec."""
        spec = self.active_spec
        out: dict[int, BuildItem] = {}
        if spec:
            for node, iid in spec.jewel_sockets.items():
                if iid and iid in self.items:
                    out[node] = self.items[iid]
        return out

    @property
    def active_skill_set(self) -> Optional[SkillSet]:
        for s in self.skill_sets:
            if s.id == self.active_skill_set_id:
                return s
        return self.skill_sets[0] if self.skill_sets else None

    @property
    def skill_groups(self) -> list[SkillGroup]:
        s = self.active_skill_set
        return list(s.groups) if s else []

    @property
    def main_skill_group(self) -> Optional[SkillGroup]:
        groups = self.skill_groups
        idx = self.main_socket_group - 1
        return groups[idx] if 0 <= idx < len(groups) else None

    @property
    def main_skill(self) -> str:
        g = self.main_skill_group
        return g.display_name if g else ""

    @property
    def active_config(self) -> Optional[ConfigSet]:
        for c in self.config_sets:
            if c.id == self.active_config_set_id:
                return c
        return self.config_sets[0] if self.config_sets else None

    @property
    def config(self) -> dict[str, Any]:
        c = self.active_config
        return dict(c.inputs) if c else {}

    def stat(self, name: str, default: Optional[float] = None) -> Optional[float]:
        return self.player_stats.get(name, default)

    def summary(self) -> dict[str, Any]:
        eq = self.equipment()
        return {
            "title": self.title, "class": self.class_name, "ascendancy": self.ascendancy,
            "level": self.level, "main_skill": self.main_skill, "weapon_set": self.weapon_set,
            "tree_version": self.tree_version, "target_version": self.target_version,
            "items": len(eq), "passives": len(self.passive_nodes), "jewels": len(self.jewels()),
            "skill_groups": len(self.skill_groups),
            "life": self.stat("Life"), "energy_shield": self.stat("EnergyShield"),
            "dps": self.stat("CombinedDPS") or self.stat("TotalDPS") or self.stat("FullDPS"),
        }

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["items"] = {str(k): v.to_dict() for k, v in self.items.items()}
        return d


def _attr_bool(el: ET.Element, name: str, default: bool = False) -> bool:
    v = el.get(name)
    if v is None or v == "nil":
        return default
    return v.lower() == "true"


def _attr_int(el: ET.Element, name: str) -> Optional[int]:
    v = el.get(name)
    if v is None or v == "nil":
        return None
    return _to_int(v)


def _attr_num(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def parse_build_xml(xml: str) -> BuildSnapshot:
    """Parse PoB2 build XML. Raises ``BuildCodeError``/``UnsupportedBuild`` for unusable input;
    odd or missing sections only add ``warnings``."""
    if not isinstance(xml, str) or not xml.strip():
        raise BuildCodeError("build XML is empty")
    if len(xml.encode("utf-8", "replace")) > MAX_XML_BYTES:
        raise BuildCodeError("build XML is too large")
    xml = xml.lstrip("﻿")
    _check_xml_root(xml)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise BuildCodeError(f"build XML is malformed ({exc})") from None
    snap = BuildSnapshot()
    build = root.find("Build")
    if build is None:
        raise BuildCodeError("build XML has no <Build> section")
    snap.class_name = build.get("className", "")
    snap.ascendancy = build.get("ascendClassName", "") or ""
    snap.level = _attr_int(build, "level") or 1
    snap.target_version = build.get("targetVersion", "")
    snap.main_socket_group = _attr_int(build, "mainSocketGroup") or 1
    snap.level_auto = _attr_bool(build, "characterLevelAutoMode")
    snap.edited_by_multitool = _attr_bool(build, "multitoolEdited")
    for ps in build.findall("PlayerStat"):
        val = _attr_num(ps.get("value"))
        if ps.get("stat") and val is not None:
            snap.player_stats[ps.get("stat")] = val
    for ms in build.findall("MinionStat"):
        val = _attr_num(ms.get("value"))
        if ms.get("stat") and val is not None:
            snap.minion_stats[ms.get("stat")] = val
    if not snap.player_stats:
        snap.warnings.append("The build has no saved statistics (PlayerStat); open it in PoB2 once or use the calculator.")

    items_el = root.find("Items")
    if items_el is not None:
        for it in items_el.findall("Item"):
            iid = _attr_int(it, "id")
            if iid is None:
                continue
            ranges = {}
            for mr in it.findall("ModRange"):
                rid, rv = _attr_int(mr, "id"), _attr_num(mr.get("range"))
                if rid is not None and rv is not None:
                    ranges[rid] = rv
            raw = (it.text or "")
            try:
                snap.items[iid] = parse_pob_item(raw, iid, ranges, _attr_int(it, "variant"))
            except Exception as exc:   # never lose the import over one odd item
                snap.items[iid] = BuildItem(id=iid, raw=raw.strip())
                snap.warnings.append(f"Item {iid} could not be read ({exc}).")
        snap.active_item_set_id = _attr_int(items_el, "activeItemSet")
        top_second = _attr_bool(items_el, "useSecondWeaponSet")
        sets = items_el.findall("ItemSet")
        if not sets:   # very old layout: slots directly under <Items>
            sets = [items_el]
        for idx, s in enumerate(sets, start=1):
            iset = ItemSet(id=_attr_int(s, "id") or idx, title=s.get("title", "") or "",
                           use_second_weapon_set=_attr_bool(s, "useSecondWeaponSet", top_second))
            for slot in s.findall("Slot"):
                name = slot.get("name")
                if not name:
                    continue
                iset.slots[name] = _attr_int(slot, "itemId") or 0
                if slot.get("active") is not None:
                    iset.active_flags[name] = _attr_bool(slot, "active")
            for sock in s.findall("SocketIdURL"):
                node = _attr_int(sock, "nodeId")
                if node is not None:
                    iset.socket_nodes[node] = _attr_int(sock, "itemId") or 0
            snap.item_sets.append(iset)
        if snap.active_item_set_id is None and snap.item_sets:
            snap.active_item_set_id = snap.item_sets[0].id
    else:
        snap.warnings.append("The build has no items section.")

    skills_el = root.find("Skills")
    if skills_el is not None:
        snap.active_skill_set_id = _attr_int(skills_el, "activeSkillSet")
        sets = skills_el.findall("SkillSet") or [skills_el]
        for idx, ss in enumerate(sets, start=1):
            sset = SkillSet(id=_attr_int(ss, "id") or idx, title=ss.get("title", "") or "")
            for sk in ss.findall("Skill"):
                grp = SkillGroup(label=sk.get("label", "") or "", slot=sk.get("slot", "") or "",
                                 enabled=_attr_bool(sk, "enabled", True),
                                 include_in_full_dps=_attr_bool(sk, "includeInFullDPS"),
                                 main_active_skill=_attr_int(sk, "mainActiveSkill"),
                                 source=sk.get("source", "") or "")
                for g in sk.findall("Gem"):
                    grp.gems.append(Gem(name=g.get("nameSpec") or g.get("skillId") or "?",
                                        skill_id=g.get("skillId", "") or "", gem_id=g.get("gemId", "") or "",
                                        level=_attr_int(g, "level"), quality=_attr_int(g, "quality"),
                                        enabled=_attr_bool(g, "enabled", True), count=_attr_int(g, "count") or 1))
                sset.groups.append(grp)
            snap.skill_sets.append(sset)
        if snap.active_skill_set_id is None and snap.skill_sets:
            snap.active_skill_set_id = snap.skill_sets[0].id

    tree_el = root.find("Tree")
    if tree_el is not None:
        active = _attr_int(tree_el, "activeSpec") or 1
        for sp in tree_el.findall("Spec"):
            spec = PassiveSpec(title=sp.get("title", "") or "", tree_version=sp.get("treeVersion", "") or "",
                               class_id=_attr_int(sp, "classId"), ascend_class_id=_attr_int(sp, "ascendClassId"),
                               ascendancy_internal_id=sp.get("ascendancyInternalId", "") or "",
                               mastery_effects=sp.get("masteryEffects", "") or "")
            spec.nodes = [n for n in (_to_int(x) for x in (sp.get("nodes") or "").split(",") if x.strip()) if n is not None]
            url = sp.find("URL")
            spec.url = (url.text or "").strip() if url is not None else ""
            socks = sp.find("Sockets")
            if socks is not None:
                for so in socks.findall("Socket"):
                    node, iid = _attr_int(so, "nodeId"), _attr_int(so, "itemId")
                    if node is not None:
                        spec.jewel_sockets[node] = iid or 0
            ov = sp.find("Overrides")
            if ov is not None:
                for ao in ov.findall("AttributeOverride"):
                    for key in ("strNodes", "dexNodes", "intNodes"):
                        vals = [n for n in (_to_int(x) for x in (ao.get(key) or "").split(",") if x.strip()) if n is not None]
                        if vals:
                            spec.attribute_overrides[key[:3]] = vals
            for number in (1, 2):
                ws = sp.find(f"WeaponSet{number}")
                if ws is not None:
                    vals = [n for n in (_to_int(x) for x in (ws.get("nodes") or "").split(",") if x.strip()) if n is not None]
                    if vals:
                        spec.weapon_set_nodes[number] = vals
            snap.specs.append(spec)
        snap.active_spec_index = active - 1
        if snap.active_spec:
            snap.tree_version = snap.active_spec.tree_version
    if not snap.specs:
        snap.warnings.append("The build has no passive tree.")

    cfg_el = root.find("Config")
    if cfg_el is not None:
        snap.active_config_set_id = _attr_int(cfg_el, "activeConfigSet")
        sets = cfg_el.findall("ConfigSet") or [cfg_el]
        for idx, cs in enumerate(sets, start=1):
            cset = ConfigSet(id=_attr_int(cs, "id") or idx, title=cs.get("title", "") or "")
            for tag, target in (("Input", cset.inputs), ("Placeholder", cset.placeholders)):
                for inp in cs.findall(tag):
                    name = inp.get("name")
                    if not name:
                        continue
                    if inp.get("boolean") is not None:
                        target[name] = inp.get("boolean") == "true"
                    elif inp.get("number") is not None:
                        target[name] = _attr_num(inp.get("number"))
                    else:
                        target[name] = inp.get("string", "")
            snap.config_sets.append(cset)
        if snap.active_config_set_id is None and snap.config_sets:
            snap.active_config_set_id = snap.config_sets[0].id

    notes = root.find("Notes")
    snap.notes = (notes.text or "").strip() if notes is not None else ""
    return snap


# ----------------------------------------------------------------------------------------------
# equipment helpers
# ----------------------------------------------------------------------------------------------

EQUIPMENT_SLOTS = ("Weapon 1", "Weapon 2", "Helmet", "Body Armour", "Gloves", "Boots", "Amulet",
                   "Ring 1", "Ring 2", "Belt", "Flask 1", "Flask 2", "Charm 1", "Charm 2", "Charm 3")

_CLASS_SLOTS = [
    (("ring",), ("Ring 1", "Ring 2")),
    (("amulet",), ("Amulet",)),
    (("belt",), ("Belt",)),
    (("helmet",), ("Helmet",)),
    (("body armour",), ("Body Armour",)),
    (("glove",), ("Gloves",)),
    (("boot",), ("Boots",)),
    (("charm",), ("Charm 1", "Charm 2", "Charm 3")),
    (("flask",), ("Flask 1", "Flask 2")),
    (("shield", "buckler", "focus", "foci", "quiver"), ("Weapon 2",)),
]


def candidate_slots(item: Any) -> list[str]:
    """Slots a copied item (``core.item.ParsedItem`` or game text) can go into, best first."""
    if isinstance(item, str):
        from core.item import try_parse_item
        item = try_parse_item(item)
    if item is None:
        return []
    cls = (getattr(item, "item_class", None) or "").lower()
    category = (getattr(item, "category", None) or "").lower()
    for keys, slots in _CLASS_SLOTS:
        if any(k in cls for k in keys):
            return list(slots)
    if category == "weapon" or any(k in cls for k in ("bow", "staff", "staves", "wand", "sceptre", "mace",
                                                       "sword", "axe", "claw", "dagger", "spear", "flail",
                                                       "crossbow", "quarterstaff", "talisman", "trap")):
        return ["Weapon 1", "Weapon 2"] if "one hand" in cls or cls in ("wands", "sceptres", "daggers", "claws", "spears", "flails") else ["Weapon 1"]
    if category == "offhand":
        return ["Weapon 2"]
    if category == "jewel" or "jewel" in cls:
        return []   # jewels go into tree sockets; not supported for comparison yet
    return []


def calculation_xml(xml: str, *, equipment=None, spec=None, configuration=None, inputs=None) -> str:
    """Prepare a temporary build for PoB, preserving the imported build and its other sets."""
    _check_xml_root(xml)
    root = ET.fromstring(xml)
    for section, attr, value in (("Items", "activeItemSet", equipment), ("Tree", "activeSpec", spec),
                                 ("Config", "activeConfigSet", configuration)):
        node = root.find(section)
        if node is not None and value is not None:
            node.set(attr, str(value))
    cfg = root.find("Config")
    if cfg is not None and inputs:
        sets = cfg.findall("ConfigSet")
        current = next((s for s in sets if s.get("id") == cfg.get("activeConfigSet")), sets[0] if sets else cfg)
        for node in current.findall("Input"):
            name = node.get("name")
            if name in inputs:
                attr = next((key for key in ("boolean", "number", "string") if key in node.attrib), "string")
                value = inputs[name]
                if attr == "number":
                    float(value)
                if attr == "boolean" and value not in ("true", "false"):
                    raise ValueError(f"{name} takes true or false")
                node.set(attr, value)
    return ET.tostring(root, encoding="unicode")


def apply_config_inputs(xml: str, values: Mapping[str, Any]) -> str:
    """Return build XML whose active configuration set has ``values`` applied: ``name -> True / False /
    number / text`` writes that ``<Input>`` (added when the build did not save it), ``None`` removes it so
    Path of Building uses the option's default. Other sets and sections are untouched. Raises
    ``ValueError`` for a value that is not a bool, finite number, string or None."""
    _check_xml_root(xml)
    root = ET.fromstring(xml)
    cfg = root.find("Config")
    if cfg is None:
        cfg = ET.SubElement(root, "Config")
    sets = cfg.findall("ConfigSet")
    current = next((s for s in sets if s.get("id") == cfg.get("activeConfigSet")), sets[0] if sets else cfg)
    existing = {node.get("name"): node for node in current.findall("Input")}
    for name, value in values.items():
        node = existing.get(name)
        if value is None:
            if node is not None:
                current.remove(node)
            continue
        if isinstance(value, bool):
            attr, text = "boolean", "true" if value else "false"
        elif isinstance(value, (int, float)):
            if not math.isfinite(value):
                raise ValueError(f"{name} takes a finite number")
            attr, text = "number", repr(int(value)) if float(value).is_integer() else repr(float(value))
        elif isinstance(value, str):
            attr, text = "string", value
        else:
            raise ValueError(f"{name} takes true / false, a number or text")
        if node is None:
            node = ET.SubElement(current, "Input", {"name": name})
        for key in ("boolean", "number", "string"):
            node.attrib.pop(key, None)
        node.set(attr, text)
    return ET.tostring(root, encoding="unicode")


def insert_item(xml: str, slot: str, item_text: str, *, item_set_id: Optional[int] = None,
                weapon_set: Optional[int] = None) -> str:
    """Return new build XML with ``item_text`` (game copy or PoB text) equipped in ``slot`` of the
    active item set (weapon slots follow the active weapon set). The previous item stays in the
    item list, so PoB's own undo/compare still sees it. Marks the build ``multitoolEdited``."""
    if not item_text or not item_text.strip():
        raise PobError("no item text to insert")
    _check_xml_root(xml)
    root = ET.fromstring(xml)
    items_el = root.find("Items")
    if items_el is None:
        items_el = ET.SubElement(root, "Items", {"activeItemSet": "1", "useSecondWeaponSet": "false"})
    ids = [_attr_int(i, "id") or 0 for i in items_el.findall("Item")]
    new_id = max(ids + [0]) + 1
    new_el = ET.Element("Item", {"id": str(new_id)})
    new_el.text = "\n" + item_text.strip() + "\n"
    new_el.tail = "\n"
    pos = len(items_el.findall("Item"))
    items_el.insert(pos, new_el)
    sets = items_el.findall("ItemSet")
    target = None
    wanted = item_set_id or _attr_int(items_el, "activeItemSet")
    for s in sets:
        if _attr_int(s, "id") == wanted:
            target = s
    if target is None:
        target = sets[0] if sets else items_el
    use_second = _attr_bool(target, "useSecondWeaponSet", _attr_bool(items_el, "useSecondWeaponSet"))
    ws = weapon_set or (2 if use_second else 1)
    slot_name = slot + " Swap" if slot.startswith("Weapon ") and not slot.endswith("Swap") and ws == 2 else slot
    slot_el = next((s for s in target.findall("Slot") if s.get("name") == slot_name), None)
    if slot_el is None:
        slot_el = ET.SubElement(target, "Slot", {"name": slot_name, "itemPbURL": ""})
    slot_el.set("itemId", str(new_id))
    build = root.find("Build")
    if build is not None:
        build.set("multitoolEdited", "true")
    out = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + out


# ----------------------------------------------------------------------------------------------
# fetching and importing
# ----------------------------------------------------------------------------------------------

@dataclass
class ImportedBuild:
    """Result of ``import_build``: the original text the user gave, plus what it resolved to."""

    original_text: str
    source: str                       # site key (pobbin, poeninja, ..., code, xml, file)
    code: str
    xml: str
    snapshot: BuildSnapshot
    link: Optional[BuildLink] = None
    fetched_at: Optional[float] = None
    from_cache: bool = False
    stale: bool = False
    error: Optional[str] = None       # refresh failure while an older copy was used

    @property
    def source_label(self) -> str:
        return self.link.label if self.link else SITE_LABELS.get(self.source, self.source)

    def age_text(self) -> str:
        return data_age_text(self.fetched_at)

    def status_text(self) -> str:
        if self.link is None:
            return f"Imported from {self.source_label}"
        text = f"{self.source_label} - fetched {self.age_text()}"
        if self.stale:
            text += " (offline copy"
            text += f": {self.error})" if self.error else ")"
        return text


def _clean_downloaded(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("<!DOCTYPE html") or s.lower().startswith("<html"):
        raise FetchError("the site returned a web page instead of a build code (link expired or wrong)")
    return s


def fetch_build(link: BuildLink | str, *, force: bool = False, client: Optional[net.Client] = None) -> tuple[str, net.Result]:
    """Download the build code behind ``link``. Returns ``(code_or_xml_text, net.Result)``."""
    if isinstance(link, str):
        parsed = parse_build_link(link)
        if parsed is None:
            raise FetchError("not a supported build link")
        link = parsed
    ttl = CHARACTER_TTL if link.is_character else BUILD_CODE_TTL
    c = client or net.default_client()
    try:
        res = c.get_text(link.raw_url, ttl=ttl, force=force, provider=urllib.parse.urlsplit(link.raw_url).hostname,
                         max_wait=20, timeout=20)
    except net.HttpError as exc:
        if exc.status == 404:
            if link.is_character:
                raise FetchError(f"poe.ninja has no public character {link.character!r} on {link.account} in {link.league} "
                                 "(private profile, wrong name or league)", exc) from None
            raise FetchError(f"{link.label} has no build with id {link.id!r} (deleted or mistyped)", exc) from None
        raise FetchError(f"{link.label} answered HTTP {exc.status}", exc) from None
    except net.RateLimited as exc:
        raise FetchError(f"{link.label} is rate limiting us - retry in {exc.retry_after:.0f}s", exc) from None
    except net.Offline as exc:
        raise FetchError("offline and this link was never downloaded before", exc) from None
    except net.NetError as exc:
        raise FetchError(f"could not reach {link.label}: {exc}", exc) from None
    return _clean_downloaded(res.data), res


def import_build(text: str, *, force: bool = False, client: Optional[net.Client] = None) -> ImportedBuild:
    """Import whatever the user pasted: a link, a build code or raw XML."""
    kind = classify_input(text)
    if kind == "empty":
        raise BuildCodeError("paste a Path of Building code or a pobb.in / poe.ninja link")
    original = text
    link = None
    fetched_at = None
    from_cache = stale = False
    error = None
    if kind == "link":
        link = parse_build_link(text)
        body, res = fetch_build(link, force=force, client=client)
        fetched_at, from_cache, stale = res.fetched_at, res.from_cache, res.stale
        error = str(res.error) if res.error else None
        payload = body
    elif kind == "unknown":
        raise BuildCodeError("this does not look like a Path of Building code, XML or a supported link")
    else:
        payload = text.strip()
    if payload.lstrip("﻿").startswith("<"):
        xml = payload.lstrip("﻿")
        _check_xml_root(xml)
        code = encode_build_code(xml)
        source = link.site if link else "xml"
    else:
        xml = decode_build_code(payload)
        code = _B64_CLEAN.sub("", payload)
        source = link.site if link else "code"
    snap = parse_build_xml(xml)
    return ImportedBuild(original_text=original, source=source, code=code, xml=xml, snapshot=snap, link=link,
                         fetched_at=fetched_at, from_cache=from_cache, stale=stale, error=error)


# ----------------------------------------------------------------------------------------------
# poe.ninja characters
# ----------------------------------------------------------------------------------------------

NINJA = "https://poe.ninja"


@dataclass
class NinjaLeague:
    name: str
    url: str
    hardcore: bool = False
    indexed: bool = False


@dataclass
class NinjaCharacter:
    account: str
    name: str
    level: Optional[int]
    league: str
    league_url: str
    class_name: str
    updated: str = ""
    is_current: bool = False
    skills: list[str] = field(default_factory=list)
    skill_icons: dict[str, str] = field(default_factory=dict)      # skill name -> picture URL, as poe.ninja lists it

    def link(self) -> BuildLink:
        return ninja_character_link(self.account, self.league_url, self.name)


def ninja_build_leagues(*, client: Optional[net.Client] = None, force: bool = False) -> tuple[list[NinjaLeague], net.Result]:
    """Leagues poe.ninja indexes characters for (``/poe2/api/data/index-state``)."""
    c = client or net.default_client()
    try:
        res = c.get_json(f"{NINJA}/poe2/api/data/index-state", ttl=LEAGUES_TTL, force=force, provider="poe.ninja")
    except net.NetError as exc:
        raise FetchError(f"poe.ninja leagues unavailable: {exc}", exc) from None
    data = res.data or {}
    out = [NinjaLeague(name=e.get("name", ""), url=e.get("url", ""), hardcore=bool(e.get("hardcore")),
                       indexed=bool(e.get("indexed")))
           for e in data.get("buildLeagues", []) if isinstance(e, dict) and not e.get("isPrivate")]
    return out, res


def _sse_first_data(url: str, timeout: float = 10.0, client: Optional[net.Client] = None) -> tuple[str, str]:
    """First ``(event, data)`` of a server-sent-events stream. poe.ninja keeps the stream open, so
    this reads only the first message. In fixture/offline mode it goes through ``core.net`` so tests
    replay a recorded message."""
    if net.fixture_dirs() or net.is_offline() or (client is not None and client.offline):
        c = client or net.default_client()
        res = c.get_text(url, ttl=None if net.fixture_dirs() else 3600)
        text = res.data
    else:
        req = urllib.request.Request(url, headers={
            "User-Agent": os.environ.get("POE2MT_USER_AGENT") or net.USER_AGENT,
            "Accept": "text/event-stream"})
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raise FetchError(f"poe.ninja answered HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise FetchError(f"could not reach poe.ninja: {getattr(exc, 'reason', exc)}") from None
        lines: list[str] = []
        try:
            read = 0
            for raw in resp:
                read += len(raw)
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                lines.append(line)
                if line.startswith("data:") or read > 65536:
                    break
        finally:
            resp.close()
        text = "\n".join(lines)
    event, data = "message", ""
    for line in text.splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data = line[5:].strip()
            break
    return event, data


class _ProfileNotFound(Exception):
    pass


def _ninja_list_cache(account: str) -> Path:
    from core import storage
    d = storage.cache_dir() / "pob"
    d.mkdir(parents=True, exist_ok=True)
    return d / ("ninja-chars-" + hashlib.sha256(account.lower().encode()).hexdigest()[:20] + ".json")


def ninja_list_characters(account: str, *, client: Optional[net.Client] = None) -> tuple[list[NinjaCharacter], float, bool]:
    """Public characters of a poe.ninja account. Returns ``(characters, fetched_at, stale)``.

    Two steps, as poe.ninja's own profile page does: the account event stream gives the current list
    version, then ``/poe2/api/profile/characters/{account}/{version}`` gives the list. A failed refresh
    returns the last list seen for this account with ``stale=True``."""
    acct = normalize_account(account)
    if not re.fullmatch(r"[^/#?\s]+-\d{4}", acct):
        raise PobError("account names look like Name#1234 (the number is shown on your pathofexile.com profile)")
    cache = _ninja_list_cache(acct)
    try:
        event, data = _sse_first_data(f"{NINJA}/poe2/api/events/characters/{_q(acct)}", client=client)
        if event == "notfound":
            raise _ProfileNotFound(f"poe.ninja has no public profile for {acct} (private, or never indexed)")
        try:
            version = json.loads(data)["version"]
        except (ValueError, KeyError, TypeError):
            raise FetchError("poe.ninja sent an unexpected profile answer") from None
        c = client or net.default_client()
        res = c.get_json(f"{NINJA}/poe2/api/profile/characters/{_q(acct)}/{int(version)}", ttl=CHARACTER_TTL, provider="poe.ninja")
        rows = res.data if isinstance(res.data, list) else []
        fetched_at = res.fetched_at
        try:
            from core import storage
            storage.atomic_write_json(cache, {"fetched_at": fetched_at, "rows": rows})
        except Exception:
            pass
        stale = res.stale
    except _ProfileNotFound as exc:
        raise FetchError(str(exc)) from None
    except (FetchError, net.NetError) as exc:
        saved = None
        try:
            saved = json.loads(cache.read_text("utf-8"))
        except (OSError, ValueError):
            pass
        if not saved:
            if isinstance(exc, net.NetError):
                raise FetchError(f"could not load the poe.ninja profile: {exc}", exc) from None
            raise exc
        rows, fetched_at, stale = saved["rows"], saved["fetched_at"], True
    chars = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        chars.append(NinjaCharacter(
            account=acct, name=r.get("name", ""), level=_to_int(r.get("level")), league=r.get("league", ""),
            league_url=r.get("leagueUrl", "") or "", class_name=r.get("className", "") or "",
            updated=r.get("updated", "") or "", is_current=bool(r.get("isCurrent")),
            skills=[s.get("name", "") for s in r.get("skills", []) if isinstance(s, dict)],
            skill_icons={s["name"]: s["icon"] for s in r.get("skills", []) if isinstance(s, dict)
                         and isinstance(s.get("name"), str) and isinstance(s.get("icon"), str) and s["name"] and s["icon"]}))
    chars.sort(key=lambda ch: (not ch.is_current, -(ch.level or 0), ch.name.lower()))
    return chars, fetched_at, stale


def ninja_character_build(account: str, character: str, league_url: Optional[str] = None, *,
                          client: Optional[net.Client] = None, force: bool = False) -> ImportedBuild:
    """Import a public poe.ninja character as a PoB2 build. Without ``league_url`` the account's
    character list is used to find the league."""
    acct = normalize_account(account)
    if not league_url:
        chars, _, _ = ninja_list_characters(acct, client=client)
        match = next((ch for ch in chars if ch.name.lower() == character.strip().lower()), None)
        if match is None:
            raise FetchError(f"{character!r} is not among the public characters of {acct}")
        league_url, character = match.league_url, match.name
    link = ninja_character_link(acct, league_url, character)
    return import_build(link.url, force=force, client=client)


# ----------------------------------------------------------------------------------------------
# statistics: labels, formatting, deltas
# ----------------------------------------------------------------------------------------------

#: Default display list (used when the engine does not provide PoB's own sidebar metadata).
STAT_META: list[dict[str, Any]] = [
    {"stat": "CombinedDPS", "label": "Combined DPS", "fmt": ".1f", "lower_is_better": False},
    {"stat": "TotalDPS", "label": "Hit DPS", "fmt": ".1f", "lower_is_better": False},
    {"stat": "FullDPS", "label": "Full DPS", "fmt": ".1f", "lower_is_better": False},
    {"stat": "AverageHit", "label": "Average Hit", "fmt": ".1f", "lower_is_better": False},
    {"stat": "Speed", "label": "Attack/Cast Rate", "fmt": ".2f", "lower_is_better": False},
    {"stat": "CritChance", "label": "Crit Chance", "fmt": ".2f%", "lower_is_better": False},
    {"stat": "Life", "label": "Life", "fmt": "d", "lower_is_better": False},
    {"stat": "EnergyShield", "label": "Energy Shield", "fmt": "d", "lower_is_better": False},
    {"stat": "Mana", "label": "Mana", "fmt": "d", "lower_is_better": False},
    {"stat": "SpiritUnreserved", "label": "Available Spirit", "fmt": "d", "lower_is_better": False},
    {"stat": "Spirit", "label": "Spirit", "fmt": "d", "lower_is_better": False},
    {"stat": "TotalEHP", "label": "Effective Hit Pool", "fmt": "d", "lower_is_better": False},
    {"stat": "Armour", "label": "Armour", "fmt": "d", "lower_is_better": False},
    {"stat": "Evasion", "label": "Evasion", "fmt": "d", "lower_is_better": False},
    {"stat": "FireResist", "label": "Fire Resistance", "fmt": "d%", "lower_is_better": False},
    {"stat": "ColdResist", "label": "Cold Resistance", "fmt": "d%", "lower_is_better": False},
    {"stat": "LightningResist", "label": "Lightning Resistance", "fmt": "d%", "lower_is_better": False},
    {"stat": "ChaosResist", "label": "Chaos Resistance", "fmt": "d%", "lower_is_better": False},
    {"stat": "Str", "label": "Strength", "fmt": "d", "lower_is_better": False},
    {"stat": "Dex", "label": "Dexterity", "fmt": "d", "lower_is_better": False},
    {"stat": "Int", "label": "Intelligence", "fmt": "d", "lower_is_better": False},
    {"stat": "MovementSpeedMod", "label": "Movement Speed", "fmt": "%", "lower_is_better": False},
    {"stat": "ManaCost", "label": "Mana Cost", "fmt": "d", "lower_is_better": True},
]
_META_BY_STAT = {m["stat"]: m for m in STAT_META}


def format_stat(value: Optional[float], fmt: str = "d") -> str:
    """Format like PoB's sidebar: ``d`` integer with separators, ``.1f``, ``%`` multiplier as percent."""
    if value is None:
        return "-"
    if fmt == "%":                       # 1.26 -> 126%
        return f"{value * 100:,.0f}%"
    suffix = "%" if fmt.endswith("%") else ""
    core_fmt = fmt.rstrip("%") or "d"
    if core_fmt == "d":
        return f"{value:,.0f}{suffix}"
    m = re.fullmatch(r"\.(\d)f", core_fmt)
    if m:
        return f"{value:,.{int(m.group(1))}f}{suffix}"
    return f"{value:,.2f}{suffix}"


@dataclass
class StatDelta:
    stat: str
    label: str
    before: Optional[float]
    after: Optional[float]
    fmt: str = "d"
    lower_is_better: bool = False
    approximate: bool = False

    @property
    def delta(self) -> Optional[float]:
        if self.before is None or self.after is None:
            return None
        return self.after - self.before

    @property
    def percent(self) -> Optional[float]:
        d = self.delta
        if d is None or not self.before:
            return None
        return d / abs(self.before) * 100.0

    @property
    def better(self) -> Optional[bool]:
        d = self.delta
        if d is None or abs(d) < 1e-9:
            return None
        return (d < 0) if self.lower_is_better else (d > 0)

    def delta_text(self) -> str:
        d = self.delta
        if d is None:
            return "-"
        if abs(d) < 1e-9:
            return "0"
        sign = "+" if d > 0 else "-"
        body = format_stat(abs(d), self.fmt)
        pct = self.percent
        txt = f"{sign}{body}"
        if pct is not None and self.fmt not in ("d%", "%"):
            txt += f" ({pct:+.1f}%)"
        return ("~" if self.approximate else "") + txt


def stat_deltas(before: Mapping[str, float], after: Mapping[str, float], meta: Optional[Sequence[Mapping[str, Any]]] = None,
                *, only_changed: bool = False, approximate: bool = False, include: Optional[Iterable[str]] = None) -> list[StatDelta]:
    """Rows for a comparison table, in display order."""
    rows: list[StatDelta] = []
    seen: set[str] = set()
    order = list(meta or STAT_META)
    if include:
        order = [m for m in order if m["stat"] in set(include)]
    for m in order:
        s = m["stat"]
        if s in seen:
            continue
        seen.add(s)
        b, a = before.get(s), after.get(s)
        if b is None and a is None:
            continue
        row = StatDelta(stat=s, label=m.get("label") or s, before=b, after=a, fmt=m.get("fmt") or "d",
                        lower_is_better=bool(m.get("lower_is_better")), approximate=approximate)
        if only_changed and (row.delta is None or abs(row.delta) < 1e-6):
            continue
        rows.append(row)
    return rows


# ----------------------------------------------------------------------------------------------
# approximate deltas (no engine)
# ----------------------------------------------------------------------------------------------

#: What the approximate calculator understands. Everything else needs the PoB engine.
APPROXIMATE_RULES: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to maximum life$", re.I), "Life", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to maximum energy shield$", re.I), "EnergyShield", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to maximum mana$", re.I), "Mana", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to spirit$", re.I), "Spirit", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to armour$", re.I), "Armour", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to evasion rating$", re.I), "Evasion", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to strength$", re.I), "Str", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to dexterity$", re.I), "Dex", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to intelligence$", re.I), "Int", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to all attributes$", re.I), "Str,Dex,Int", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to strength and dexterity$", re.I), "Str,Dex", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to strength and intelligence$", re.I), "Str,Int", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?) to dexterity and intelligence$", re.I), "Dex,Int", "flat"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to fire resistance$", re.I), "FireResist", "res"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to cold resistance$", re.I), "ColdResist", "res"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to lightning resistance$", re.I), "LightningResist", "res"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to chaos resistance$", re.I), "ChaosResist", "res"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to all elemental resistances$", re.I), "FireResist,ColdResist,LightningResist", "res"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to fire and cold resistances$", re.I), "FireResist,ColdResist", "res"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to fire and lightning resistances$", re.I), "FireResist,LightningResist", "res"),
    (re.compile(r"^\+?(-?\d+(?:\.\d+)?)% to cold and lightning resistances$", re.I), "ColdResist,LightningResist", "res"),
    (re.compile(r"^(-?\d+(?:\.\d+)?)% increased movement speed$", re.I), "MovementSpeedMod", "ms"),
]
APPROXIMATE_STATS = ("Life", "EnergyShield", "Mana", "Spirit", "Armour", "Evasion", "Str", "Dex", "Int",
                     "FireResist", "ColdResist", "LightningResist", "ChaosResist", "MovementSpeedMod")
APPROXIMATE_NOTE = ("Approximate: adds or removes the flat values of the two items (life, energy shield, "
                    "mana, spirit, armour, evasion, attributes, resistances with the current cap, movement "
                    "speed). Percentage increases, local defences, DPS and EHP are not estimated - install "
                    "the PoB engine for exact numbers.")


def _item_line_texts(item: Any) -> list[str]:
    """Modifier texts of a BuildItem, a ParsedItem or raw item text."""
    if item is None:
        return []
    if isinstance(item, BuildItem):
        return [ln.text for ln in item.lines]
    if isinstance(item, str):
        from core.item import try_parse_item
        parsed = try_parse_item(item)
        if parsed is None:
            built = parse_pob_item(item)
            return [ln.text for ln in built.lines]
        item = parsed
    return [m.text for m in getattr(item, "modifiers", []) if getattr(m, "kind", "") != "skill" and not getattr(m, "target", None)]


def item_simple_stats(item: Any) -> tuple[dict[str, float], list[str]]:
    """Flat stat totals the approximate calculator understands, plus the lines it ignored."""
    totals: dict[str, float] = {}
    ignored: list[str] = []
    for text in _item_line_texts(item):
        t = re.sub(r"\s*\((?:implicit|enchant|rune|crafted|fractured|desecrated)\)$", "", text.strip())
        for pattern, stats, kind in APPROXIMATE_RULES:
            m = pattern.match(t)
            if m:
                val = float(m.group(1))
                for s in stats.split(","):
                    totals[s] = totals.get(s, 0.0) + (val / 100.0 if kind == "ms" else val)
                break
        else:
            ignored.append(t)
    return totals, ignored


@dataclass
class SwapRequest:
    """One "what if" for the calculator: put ``item_text`` (game copy or PoB text) into ``slot``;
    ``item_text=None`` empties the slot."""

    slot: str
    item_text: Optional[str]
    id: str = ""


@dataclass
class SwapResult:
    id: str
    slot: str
    ok: bool
    stats: dict[str, float] = field(default_factory=dict)
    approximate: bool = False
    error: Optional[str] = None
    item: Optional[dict[str, Any]] = None
    replaced: Optional[dict[str, Any]] = None
    requirements: Optional[dict[str, int]] = None
    requirements_met: Optional[bool] = None
    ignored_lines: list[str] = field(default_factory=list)
    note: str = ""


def _item_requirements(item_text: Optional[str]) -> Optional[dict[str, int]]:
    if not item_text:
        return None
    from core.item import try_parse_item
    parsed = try_parse_item(item_text)
    if parsed is None:
        pi = parse_pob_item(item_text)
        return {"level": pi.level_req or 0, "str": 0, "dex": 0, "int": 0}
    r = parsed.requirements
    return {"level": r.level or 0, "str": r.strength or 0, "dex": r.dexterity or 0, "int": r.intelligence or 0}


def approximate_swaps(snapshot: BuildSnapshot, swaps: Sequence[SwapRequest]) -> tuple[dict[str, float], list[SwapResult]]:
    """Transparent fallback when the engine cannot run: base = embedded PlayerStats; each swap
    removes the flat stats of the equipped item in that slot and adds the new item's."""
    base = dict(snapshot.player_stats)
    eq = snapshot.equipment()
    results: list[SwapResult] = []
    for i, sw in enumerate(swaps):
        res = SwapResult(id=sw.id or str(i + 1), slot=sw.slot, ok=True, approximate=True, note=APPROXIMATE_NOTE)
        old = eq.get(sw.slot)
        old_totals, _ = item_simple_stats(old)
        new_totals, ignored = item_simple_stats(sw.item_text) if sw.item_text else ({}, [])
        res.ignored_lines = ignored
        if old is not None:
            res.replaced = {"name": old.display_name, "base": old.base, "rarity": old.rarity}
        if sw.item_text:
            from core.item import try_parse_item
            p = try_parse_item(sw.item_text)
            pi = None if p is not None else parse_pob_item(sw.item_text)
            res.item = {"name": (p.display_name if p else pi.display_name), "base": (p.base_type if p else pi.base),
                        "rarity": (p.rarity if p else pi.rarity_title)}
        stats = dict(base)
        for s in APPROXIMATE_STATS:
            d = new_totals.get(s, 0.0) - old_totals.get(s, 0.0)
            if abs(d) < 1e-9 or s not in base:
                continue
            if s == "Life" and base[s] <= 1:      # Chaos Inoculation: life is fixed at 1
                continue
            if s in ("FireResist", "ColdResist", "LightningResist", "ChaosResist"):
                over = base.get(s + "OverCap", 0.0) or 0.0
                cap = base[s] if over > 0 else max(base[s], 75.0)
                uncapped = base[s] + over + d
                stats[s] = min(cap, uncapped)
                stats[s + "OverCap"] = max(0.0, uncapped - cap)
            else:
                stats[s] = base[s] + d
        res.stats = stats
        reqs = _item_requirements(sw.item_text)
        if reqs:
            res.requirements = reqs
            res.requirements_met = (reqs["level"] <= snapshot.level
                                    and reqs["str"] <= stats.get("Str", 0) and reqs["dex"] <= stats.get("Dex", 0)
                                    and reqs["int"] <= stats.get("Int", 0)) if "Str" in stats else (reqs["level"] <= snapshot.level)
        results.append(res)
    return base, results


# ----------------------------------------------------------------------------------------------
# headless PoB runtime
# ----------------------------------------------------------------------------------------------

@dataclass
class RuntimeStatus:
    available: bool
    reason: str = ""
    root: Optional[Path] = None
    luajit: Optional[str] = None
    revision: Optional[str] = None
    version: Optional[str] = None
    pinned: bool = False
    git: Optional[str] = None

    @property
    def label(self) -> str:
        if not self.available:
            return f"PoB engine unavailable: {self.reason}"
        rev = (self.revision or "?")[:8]
        pin = "" if self.pinned else " (not the pinned revision)"
        return f"Path of Building 2 v{self.version or '?'} ({rev}){pin}"


def runtime_root() -> Path:
    """Where the PathOfBuilding-PoE2 checkout lives (``$POE2MT_POB_DIR`` overrides)."""
    env = os.environ.get("POE2MT_POB_DIR")
    if env:
        return Path(env).expanduser()
    from core import storage
    return storage.cache_dir(create=False) / "pob2" / "PathOfBuilding-PoE2"


def _find_luajit() -> Optional[str]:
    env = os.environ.get("POE2MT_LUAJIT")
    if env:
        return env if Path(env).exists() else None
    return shutil.which("luajit")


def _read_revision(root: Path) -> Optional[str]:
    marker = root / ".multitool-runtime.json"
    try:
        return json.loads(marker.read_text("utf-8")).get("commit")
    except Exception:
        pass
    head = root / ".git" / "HEAD"
    try:
        ref = head.read_text().strip()
        if ref.startswith("ref:"):
            ref_path = root / ".git" / ref[4:].strip()
            if ref_path.exists():
                return ref_path.read_text().strip()
            packed = root / ".git" / "packed-refs"
            for line in packed.read_text().splitlines():
                if line.endswith(ref[4:].strip()):
                    return line.split()[0]
            return None
        return ref
    except Exception:
        return None


def _read_version(root: Path) -> Optional[str]:
    try:
        text = (root / "manifest.xml").read_text("utf-8", "replace")[:4000]
        m = re.search(r'<Version\s+number="([^"]+)"', text)
        return m.group(1) if m else None
    except Exception:
        return None


def runtime_status() -> RuntimeStatus:
    root = runtime_root()
    luajit = _find_luajit()
    git = shutil.which("git")
    st = RuntimeStatus(available=False, root=root, luajit=luajit, git=git)
    if not BRIDGE_PATH.exists():
        st.reason = "bridge script dev/pob_bridge/multitool_bridge.lua is missing"
        return st
    if luajit is None:
        st.reason = "luajit is not installed (sudo apt install luajit)"
        return st
    if not (root / "src" / "HeadlessWrapper.lua").exists():
        st.reason = "Path of Building 2 is not downloaded yet"
        return st
    st.revision = _read_revision(root)
    st.version = _read_version(root)
    st.pinned = st.revision == POB_PINNED_COMMIT
    st.available = True
    return st


def install_runtime(*, commit: str = POB_PINNED_COMMIT, progress: Optional[Callable[[str], None]] = None,
                    cancel: Optional[threading.Event] = None, timeout: float = 1800.0) -> RuntimeStatus:
    """Shallow-clone PathOfBuilding-PoE2 at ``commit`` into the XDG cache (about 800 MB on disk).

    Downloads into ``<root>.partial`` and renames when complete, so an interrupted download never
    leaves a half checkout in place. Requires ``git``."""
    git = shutil.which("git")
    if not git:
        raise RuntimeUnavailable("git is not installed (sudo apt install git)")
    root = runtime_root()
    root.parent.mkdir(parents=True, exist_ok=True)
    partial = root.with_name(root.name + ".partial")
    if partial.exists():
        shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    say = progress or (lambda _msg: None)
    steps = [
        (["init", "-q"], "Preparing download"),
        (["remote", "add", "origin", POB_REPO_URL], "Preparing download"),
        (["-c", "protocol.version=2", "fetch", "--depth", "1", "--no-tags", "origin", commit], f"Downloading Path of Building 2 ({commit[:8]})"),
        (["-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"], "Unpacking"),
    ]
    deadline = time.monotonic() + timeout
    for args, msg in steps:
        say(msg)
        proc = subprocess.Popen([git, *args], cwd=partial, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                start_new_session=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        while True:
            try:
                _, err = proc.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if (cancel is not None and cancel.is_set()) or time.monotonic() > deadline:
                    _kill_group(proc)
                    shutil.rmtree(partial, ignore_errors=True)
                    raise RuntimeUnavailable("download cancelled" if cancel is not None and cancel.is_set() else "download timed out")
        if proc.returncode != 0:
            shutil.rmtree(partial, ignore_errors=True)
            detail = (err or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or ["unknown error"]
            raise RuntimeUnavailable(f"git {args[0] if args[0] != '-c' else args[2]} failed: {detail[0]}")
    (partial / ".multitool-runtime.json").write_text(json.dumps(
        {"commit": commit, "installed_at": time.time(), "repo": POB_REPO_URL}), "utf-8")
    if root.exists():
        old = root.with_name(root.name + ".old")
        shutil.rmtree(old, ignore_errors=True)
        root.rename(old)
        shutil.rmtree(old, ignore_errors=True)
    partial.rename(root)
    say("Path of Building 2 ready")
    return runtime_status()


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


@dataclass
class CalcResult:
    """Outcome of one calculation job (engine or approximate)."""

    ok: bool
    mode: str                                   # "engine" | "approximate" | "embedded"
    base: dict[str, float] = field(default_factory=dict)
    stat_meta: list[dict[str, Any]] = field(default_factory=list)
    swaps: list[SwapResult] = field(default_factory=list)
    engine: dict[str, Any] = field(default_factory=dict)
    build: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    error: Optional[str] = None
    stage: Optional[str] = None
    timing_ms: dict[str, Any] = field(default_factory=dict)
    log_tail: str = ""
    request_id: Any = None
    engine_error: Optional[str] = None          # why the engine was not used (approximate mode)

    @property
    def approximate(self) -> bool:
        return self.mode != "engine"

    @property
    def mode_label(self) -> str:
        if self.mode == "engine":
            v = self.engine.get("version", "?")
            return f"Calculated by Path of Building 2 v{v} (headless)"
        if self.mode == "approximate":
            return "Approximate - saved build statistics plus simple item stats (PoB engine not used)"
        return "Saved build statistics (from the build code; not recalculated)"

    def meta(self) -> list[dict[str, Any]]:
        return self.stat_meta or STAT_META

    def deltas(self, swap_index: int = 0, *, only_changed: bool = False) -> list[StatDelta]:
        if not self.swaps:
            return []
        sw = self.swaps[swap_index]
        return stat_deltas(self.base, sw.stats, self.meta(), only_changed=only_changed, approximate=sw.approximate)


_JOB_LOCK = threading.BoundedSemaphore(1)
_QUEUE_LOCK = threading.Lock()
_QUEUED = 0
MAX_QUEUED_JOBS = 4


def _jobs_dir() -> Path:
    from core import storage
    d = storage.cache_dir() / "pob-jobs"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _tail(path: Path, limit: int = LOG_TAIL_BYTES) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > limit:
                fh.seek(size - limit)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def run_bridge(xml: str, swaps: Sequence[SwapRequest] = (), *, timeout: float = DEFAULT_CALC_TIMEOUT,
               cancel: Optional[threading.Event] = None, extra_stats: Sequence[str] = (),
               request_id: Any = None, status: Optional[RuntimeStatus] = None) -> CalcResult:
    """Run one headless PoB2 job. Raises ``RuntimeUnavailable`` if the engine cannot run at all and
    ``Busy`` when too many jobs are queued; engine-side failures come back as ``ok=False``."""
    global _QUEUED
    st = status or runtime_status()
    if not st.available:
        raise RuntimeUnavailable(st.reason)
    with _QUEUE_LOCK:
        if _QUEUED >= MAX_QUEUED_JOBS:
            raise Busy("the PoB calculator is busy - try again in a moment")
        _QUEUED += 1
    try:
        while not _JOB_LOCK.acquire(timeout=0.25):
            if cancel is not None and cancel.is_set():
                return CalcResult(ok=False, mode="engine", error="cancelled", stage="queue", request_id=request_id)
        try:
            return _run_bridge_locked(xml, swaps, timeout, cancel, extra_stats, request_id, st)
        finally:
            _JOB_LOCK.release()
    finally:
        with _QUEUE_LOCK:
            _QUEUED -= 1


def _run_bridge_locked(xml, swaps, timeout, cancel, extra_stats, request_id, st: RuntimeStatus) -> CalcResult:
    job_dir = Path(tempfile.mkdtemp(prefix="job-", dir=_jobs_dir()))
    try:
        os.chmod(job_dir, 0o700)
        user_dir = job_dir / "user"
        user_dir.mkdir()
        xml_path = job_dir / "build.xml"
        xml_path.write_text(xml, "utf-8")
        job = {
            "protocol": BRIDGE_PROTOCOL, "xml_path": str(xml_path), "user_dir": str(user_dir),
            "swaps": [{"id": sw.id or str(i + 1), "slot": sw.slot, "item_text": sw.item_text} for i, sw in enumerate(swaps)],
            "extra_stats": list(extra_stats),
        }
        job_path = job_dir / "job.json"
        result_path = job_dir / "result.json"
        log_path = job_dir / "output.log"
        job_path.write_text(json.dumps(job), "utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LUA_")}
        env["HOME"] = str(user_dir)
        t0 = time.monotonic()
        with open(log_path, "wb") as log:
            proc = subprocess.Popen([st.luajit, str(BRIDGE_PATH), str(job_path), str(result_path)],
                                    cwd=str(st.root / "src"), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    env=env, start_new_session=True)
            killed = None
            while True:
                try:
                    proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if cancel is not None and cancel.is_set():
                        killed = "cancelled"
                    elif time.monotonic() - t0 > timeout:
                        killed = f"timed out after {timeout:.0f}s"
                    elif log_path.stat().st_size > MAX_RESULT_BYTES:
                        killed = "produced too much output"
                    if killed:
                        _kill_group(proc)
                        break
        wall = int((time.monotonic() - t0) * 1000)
        tail = _tail(log_path)
        warnings = _log_warnings(tail)
        if killed:
            return CalcResult(ok=False, mode="engine", error=f"PoB calculation {killed}", stage="limit",
                              log_tail=tail, request_id=request_id, warnings=warnings, timing_ms={"wall": wall})
        if not result_path.exists():
            return CalcResult(ok=False, mode="engine", error=f"PoB exited with status {proc.returncode} without a result",
                              stage="crash", log_tail=tail, request_id=request_id, warnings=warnings, timing_ms={"wall": wall})
        if result_path.stat().st_size > MAX_RESULT_BYTES:
            return CalcResult(ok=False, mode="engine", error="PoB result is too large", stage="limit", log_tail=tail,
                              request_id=request_id, timing_ms={"wall": wall})
        try:
            data = json.loads(result_path.read_text("utf-8"))
        except ValueError as exc:
            return CalcResult(ok=False, mode="engine", error=f"PoB result is not valid JSON ({exc})", stage="result",
                              log_tail=tail, request_id=request_id, timing_ms={"wall": wall})
        return _calc_from_json(data, tail, warnings, request_id, wall)
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


def _log_warnings(log: str) -> list[str]:
    """User-relevant warnings from PoB's console output. PoB prints "missing node N" while it
    processes its own tree data (14 lines for 0_5 at the pinned revision, for every build), so those
    are not build problems and are left in ``log_tail`` only."""
    out = []
    for m in re.finditer(r"^(?:Warning|WARNING):\s*(.+)$", log, re.M):
        out.append(m.group(1).strip()[:300])
    return out[:10]


def _clean_stats(d: Any) -> dict[str, float]:
    if not isinstance(d, dict):
        return {}
    return {str(k): float(v) for k, v in d.items() if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)}


def _calc_from_json(data: Mapping[str, Any], tail: str, warnings: list[str], request_id: Any, wall: int) -> CalcResult:
    if data.get("protocol") != BRIDGE_PROTOCOL:
        return CalcResult(ok=False, mode="engine", error=f"bridge protocol {data.get('protocol')} not supported",
                          stage="result", log_tail=tail, request_id=request_id)
    timing = dict(data.get("timing_ms") or {})
    timing["wall"] = wall
    if not data.get("ok"):
        err = re.sub(r"\^\d", "", str(data.get("error") or "unknown error"))
        err = re.sub(r"Press (Enter|CTRL).*", "", err, flags=re.S).strip()
        return CalcResult(ok=False, mode="engine", error=err, stage=data.get("stage"), log_tail=tail,
                          request_id=request_id, warnings=warnings, timing_ms=timing)
    swaps = []
    for s in data.get("swaps") or []:
        if not isinstance(s, dict):
            continue
        swaps.append(SwapResult(id=str(s.get("id", "")), slot=str(s.get("slot") or ""), ok=bool(s.get("ok")),
                                stats=_clean_stats(s.get("stats")), error=s.get("error"), item=s.get("item"),
                                replaced=s.get("replaced"), requirements=s.get("requirements"),
                                requirements_met=s.get("requirements_met")))
    meta = [m for m in (data.get("stat_meta") or []) if isinstance(m, dict) and m.get("stat")]
    return CalcResult(ok=True, mode="engine", base=_clean_stats(data.get("base")), stat_meta=_merge_meta(meta),
                      swaps=swaps, engine=dict(data.get("engine") or {}), build=dict(data.get("build") or {}),
                      warnings=warnings + [str(w) for w in data.get("warnings") or []], timing_ms=timing,
                      log_tail=tail, request_id=request_id)


def _merge_meta(engine_meta: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """PoB's sidebar list first, then our defaults that PoB did not list (attributes, resistances)."""
    out = [dict(m) for m in engine_meta]
    have = {m["stat"] for m in out}
    for m in STAT_META:
        if m["stat"] not in have:
            out.append(dict(m))
    return out


def _merge_requirements(res: CalcResult, swaps: Sequence[SwapRequest], level: int) -> None:
    """PoB derives attribute requirements from the base; the copied text may state more (the game
    prints the real numbers). Take the larger of both and re-check against the swapped stats."""
    for sw, out in zip(swaps, res.swaps):
        if not out.ok or not sw.item_text:
            continue
        ours = _item_requirements(sw.item_text) or {}
        merged = {k: max(int((out.requirements or {}).get(k, 0) or 0), int(ours.get(k, 0) or 0))
                  for k in ("level", "str", "dex", "int")}
        out.requirements = merged
        st = out.stats
        out.requirements_met = (merged["level"] <= level and merged["str"] <= st.get("Str", 0)
                                and merged["dex"] <= st.get("Dex", 0) and merged["int"] <= st.get("Int", 0))


def calculate(build: BuildSnapshot | str, swaps: Sequence[SwapRequest] = (), *, xml: Optional[str] = None,
              use_engine: bool = True, timeout: float = DEFAULT_CALC_TIMEOUT, cancel: Optional[threading.Event] = None,
              request_id: Any = None, extra_stats: Sequence[str] = ()) -> CalcResult:
    """Recalculate a build and the given swaps. ``build`` is XML or a snapshot (then pass ``xml`` too
    for the engine). Falls back to ``approximate_swaps`` - labelled - when the engine is unavailable
    or fails; ``engine_error`` says why. ``extra_stats`` names further PoB output values the engine
    should report (ignored by the fallback)."""
    if isinstance(build, str):
        xml = build
        snapshot = parse_build_xml(build)
    else:
        snapshot = build
    engine_error = None
    if use_engine and xml:
        try:
            res = run_bridge(xml, swaps, timeout=timeout, cancel=cancel, request_id=request_id,
                             extra_stats=extra_stats)
            if res.ok:
                _merge_requirements(res, swaps, snapshot.level)
            if res.ok or res.error == "cancelled":
                return res
            engine_error = res.error
        except (RuntimeUnavailable, Busy) as exc:
            engine_error = str(exc)
    elif use_engine:
        engine_error = "no build XML given"
    else:
        engine_error = "engine disabled"
    base, swap_results = approximate_swaps(snapshot, swaps)
    mode = "approximate" if swaps else "embedded"
    warns = list(snapshot.warnings)
    if snapshot.edited_by_multitool:
        warns.append("Saved statistics predate items inserted by OpenExile.")
    return CalcResult(ok=bool(base), mode=mode, base=base, stat_meta=list(STAT_META), swaps=swap_results,
                      build=snapshot.summary(), warnings=warns, request_id=request_id, engine_error=engine_error,
                      error=None if base else "the build has no saved statistics and the PoB engine is unavailable")


def doctor(timeout: float = 60.0) -> dict[str, Any]:
    """Compile every PoB2 Lua file with the bridge's syntax shims (``--check``). Diagnostics only."""
    st = runtime_status()
    if not st.available:
        return {"ok": False, "error": st.reason}
    out = Path(tempfile.mkdtemp(prefix="check-", dir=_jobs_dir()))
    try:
        res_path = out / "check.json"
        proc = subprocess.run([st.luajit, str(BRIDGE_PATH), "--check", str(res_path)], cwd=str(st.root / "src"),
                              capture_output=True, timeout=timeout)
        try:
            data = json.loads(res_path.read_text("utf-8"))
        except Exception:
            data = {"ok": False, "error": proc.stderr.decode("utf-8", "replace")[-2000:]}
        data["runtime"] = st.label
        return data
    finally:
        shutil.rmtree(out, ignore_errors=True)


# ----------------------------------------------------------------------------------------------
# library (shared SQLite)
# ----------------------------------------------------------------------------------------------

def _migration_1(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS pob_builds(
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        source TEXT NOT NULL,
        source_url TEXT,
        original_text TEXT NOT NULL,
        class_name TEXT, ascendancy TEXT, level INTEGER, main_skill TEXT,
        imported_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        fetched_at REAL,
        active INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS pob_build_revisions(
        id INTEGER PRIMARY KEY,
        build_id INTEGER NOT NULL REFERENCES pob_builds(id) ON DELETE CASCADE,
        rev INTEGER NOT NULL,
        code TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(build_id, rev))""")
    db.execute("CREATE INDEX IF NOT EXISTS pob_build_revisions_build ON pob_build_revisions(build_id, rev)")


def _migrations():
    from core import storage
    return [storage.Migration(1, _migration_1, "PoB build library with revisions")]


@dataclass
class LibraryEntry:
    id: int
    name: str
    source: str
    source_url: Optional[str]
    class_name: str
    ascendancy: str
    level: int
    main_skill: str
    imported_at: float
    updated_at: float
    fetched_at: Optional[float]
    active: bool
    revisions: int = 1

    @property
    def title(self) -> str:
        cls = self.ascendancy if self.ascendancy and self.ascendancy != "None" else self.class_name
        return f"Level {self.level} {cls}"


class BuildLibrary:
    """Imported builds in ``ctx.db`` (tables ``pob_builds`` / ``pob_build_revisions``).

    Revision 1 is always the code as imported (the original text is kept verbatim too); every
    ``insert_item`` adds a revision and ``undo`` drops the newest one."""

    def __init__(self, db: sqlite3.Connection):
        from core import storage
        self.db = db
        storage.migrate(db, "pob", _migrations())

    def _row(self, r) -> LibraryEntry:
        return LibraryEntry(id=r[0], name=r[1], source=r[2], source_url=r[3], class_name=r[4] or "",
                            ascendancy=r[5] or "", level=r[6] or 1, main_skill=r[7] or "", imported_at=r[8],
                            updated_at=r[9], fetched_at=r[10], active=bool(r[11]), revisions=r[12] if len(r) > 12 else 1)

    _COLS = "b.id, b.name, b.source, b.source_url, b.class_name, b.ascendancy, b.level, b.main_skill, b.imported_at, b.updated_at, b.fetched_at, b.active"

    def save(self, imported: ImportedBuild, name: Optional[str] = None, *, make_active: bool = True) -> int:
        snap = imported.snapshot
        now = time.time()
        title = (name or "").strip() or snap.title
        with self.db:
            cur = self.db.execute(
                "INSERT INTO pob_builds(name, source, source_url, original_text, class_name, ascendancy, level, main_skill,"
                " imported_at, updated_at, fetched_at, active) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (title, imported.source, imported.link.url if imported.link else None, imported.original_text,
                 snap.class_name, snap.ascendancy, snap.level, snap.main_skill, now, now, imported.fetched_at))
            bid = cur.lastrowid
            self.db.execute("INSERT INTO pob_build_revisions(build_id, rev, code, reason, created_at) VALUES(?,?,?,?,?)",
                            (bid, 1, imported.code, "imported", now))
            if make_active:
                self.db.execute("UPDATE pob_builds SET active = (id = ?)", (bid,))
        return bid

    def list(self) -> list[LibraryEntry]:
        rows = self.db.execute(
            f"SELECT {self._COLS}, (SELECT COUNT(*) FROM pob_build_revisions r WHERE r.build_id = b.id)"
            " FROM pob_builds b ORDER BY b.active DESC, b.updated_at DESC").fetchall()
        return [self._row(r) for r in rows]

    def entry(self, build_id: int) -> Optional[LibraryEntry]:
        r = self.db.execute(f"SELECT {self._COLS}, (SELECT COUNT(*) FROM pob_build_revisions r WHERE r.build_id = b.id)"
                            " FROM pob_builds b WHERE b.id = ?", (build_id,)).fetchone()
        return self._row(r) if r else None

    def active(self) -> Optional[LibraryEntry]:
        r = self.db.execute(f"SELECT {self._COLS}, (SELECT COUNT(*) FROM pob_build_revisions r WHERE r.build_id = b.id)"
                            " FROM pob_builds b WHERE b.active = 1 LIMIT 1").fetchone()
        return self._row(r) if r else None

    def set_active(self, build_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE pob_builds SET active = (id = ?)", (build_id,))

    def rename(self, build_id: int, name: str) -> None:
        name = name.strip()
        if not name:
            raise PobError("name cannot be empty")
        with self.db:
            self.db.execute("UPDATE pob_builds SET name = ?, updated_at = ? WHERE id = ?", (name, time.time(), build_id))

    def delete(self, build_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM pob_build_revisions WHERE build_id = ?", (build_id,))
            self.db.execute("DELETE FROM pob_builds WHERE id = ?", (build_id,))

    def original_text(self, build_id: int) -> Optional[str]:
        r = self.db.execute("SELECT original_text FROM pob_builds WHERE id = ?", (build_id,)).fetchone()
        return r[0] if r else None

    def code(self, build_id: int, rev: Optional[int] = None) -> Optional[str]:
        if rev is None:
            r = self.db.execute("SELECT code FROM pob_build_revisions WHERE build_id = ? ORDER BY rev DESC LIMIT 1", (build_id,)).fetchone()
        else:
            r = self.db.execute("SELECT code FROM pob_build_revisions WHERE build_id = ? AND rev = ?", (build_id, rev)).fetchone()
        return r[0] if r else None

    def xml(self, build_id: int, rev: Optional[int] = None) -> Optional[str]:
        code = self.code(build_id, rev)
        return decode_build_code(code) if code else None

    def snapshot(self, build_id: int, rev: Optional[int] = None) -> Optional[BuildSnapshot]:
        x = self.xml(build_id, rev)
        return parse_build_xml(x) if x else None

    def revisions(self, build_id: int) -> list[tuple[int, str, float]]:
        return [(r[0], r[1], r[2]) for r in self.db.execute(
            "SELECT rev, reason, created_at FROM pob_build_revisions WHERE build_id = ? ORDER BY rev", (build_id,))]

    def insert_item(self, build_id: int, slot: str, item_text: str, *, reason: Optional[str] = None, item_set_id: Optional[int] = None) -> int:
        """Equip ``item_text`` in ``slot`` as a new revision. Returns the new revision number."""
        x = self.xml(build_id)
        if x is None:
            raise PobError("unknown build")
        new_xml = insert_item(x, slot, item_text, item_set_id=item_set_id)
        from core.item import try_parse_item
        parsed = try_parse_item(item_text)
        label = reason or f"{slot}: {parsed.display_name if parsed else 'item'}"
        now = time.time()
        with self.db:
            rev = (self.db.execute("SELECT MAX(rev) FROM pob_build_revisions WHERE build_id = ?", (build_id,)).fetchone()[0] or 0) + 1
            self.db.execute("INSERT INTO pob_build_revisions(build_id, rev, code, reason, created_at) VALUES(?,?,?,?,?)",
                            (build_id, rev, encode_build_code(new_xml), label, now))
            self.db.execute("UPDATE pob_builds SET updated_at = ? WHERE id = ?", (now, build_id))
        return rev

    def undo(self, build_id: int) -> Optional[int]:
        """Drop the newest revision (never the imported one). Returns the revision now current, or
        None when there was nothing to undo."""
        with self.db:
            rev = self.db.execute("SELECT MAX(rev) FROM pob_build_revisions WHERE build_id = ?", (build_id,)).fetchone()[0]
            if not rev or rev <= 1:
                return None
            self.db.execute("DELETE FROM pob_build_revisions WHERE build_id = ? AND rev = ?", (build_id, rev))
            self.db.execute("UPDATE pob_builds SET updated_at = ? WHERE id = ?", (time.time(), build_id))
        return rev - 1


# ----------------------------------------------------------------------------------------------
# command line (diagnostics): python3 -m core.pob status|install|doctor|calc <code-or-link>
# ----------------------------------------------------------------------------------------------

def _main(argv: Sequence[str]) -> int:
    import sys
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        print(runtime_status().label)
        return 0
    if cmd == "install":
        st = install_runtime(progress=lambda m: print(m, file=sys.stderr))
        print(st.label)
        return 0 if st.available else 1
    if cmd == "doctor":
        print(json.dumps(doctor(), indent=1))
        return 0
    if cmd == "calc" and len(argv) > 1:
        imp = import_build(argv[1])
        res = calculate(imp.snapshot, xml=imp.xml)
        print(res.mode_label)
        if res.error:
            print("error:", res.error)
        if res.engine_error:
            print("engine:", res.engine_error)
        for row in stat_deltas(imp.snapshot.player_stats, res.base, res.meta()):
            print(f"{row.label:24} saved {format_stat(row.before, row.fmt):>14}  recalculated {format_stat(row.after, row.fmt):>14}")
        return 0 if res.ok else 1
    print("usage: python3 -m core.pob status|install|doctor|calc <code-or-link>", file=sys.stderr)
    return 2


if __name__ == "__main__":   # pragma: no cover
    import sys
    raise SystemExit(_main(sys.argv[1:]))
