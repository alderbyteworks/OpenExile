"""Official Path of Exile 2 trade integration (ECO-07 price checking, ECO-08 custom trade links, AUX-02).

GTK-free. Network access goes through :mod:`core.net` only, so rate limits, caching, offline and
fixture replay behave like everywhere else. Every call that talks to the trade site **blocks**: run it
through the async helper of ``core/ui.py`` from GTK code.

Layers, bottom to top (see ``docs/dev/trade.md`` for the full API and examples):

* :class:`TradeData` - leagues / stats / items / static / filters datasets: network -> disk cache ->
  bundled snapshot in ``data/trade``. :class:`StatIndex` and :class:`ItemIndex` are built from it.
* :func:`map_modifier` / :func:`map_item` - parsed item modifiers -> trade stat ids, pseudo totals.
* :class:`TradeQuery` (+ :class:`StatGroup`, :class:`StatFilter`) - editable query model that serialises
  to the API payload and to a shareable trade-site URL; :func:`build_query` derives one from an item.
* :class:`TradeClient` - search, fetch, bulk exchange; :class:`SearchResult`, :class:`Listing`,
  :func:`price_stats`.
* :class:`SavedSearches` - persistence of named trade links / queries in folders.
* :func:`whisper_message`, :func:`thank_you_message`, :func:`render_template` - chat templates.

Facts about the live service were observed on 2026-11-29 and are recorded in ``docs/dev/trade.md``.
"""
from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import json
import math
import re
import sqlite3
import statistics
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from core import net

__all__ = [
    "API_BASE", "SITE_BASE", "PROVIDER", "REALM", "DATASETS", "DEFAULT_LEAGUE", "STATUS_OPTIONS",
    "LISTED_OPTIONS", "GROUP_TYPES", "FILTER_GROUPS", "CLASS_CATEGORY", "DEFAULT_TEMPLATES",
    "TradeError", "TradeData", "Dataset", "StatEntry", "StatMatch", "StatIndex", "ItemIndex", "ItemEntry",
    "MappedStat", "PseudoStat", "ItemStats", "map_modifier", "map_item",
    "StatFilter", "StatGroup", "FilterValue", "TradeQuery", "build_query", "relaxed_bound",
    "simplify_payload", "payload_complexity_hint",
    "search_url", "query_url", "exchange_url", "parse_trade_url", "TradeLink",
    "Price", "ListedItem", "Listing", "SearchResult", "parse_listing", "strip_markup",
    "PriceStats", "PriceCluster", "price_stats", "StaticRates",
    "ExchangeOffer", "ExchangeResult", "TradeClient",
    "SavedSearch", "SavedSearches", "HistoryEntry", "QueryHistory", "render_template", "whisper_message", "thank_you_message",
    "update_bundle", "bundle_dir",
]

API_BASE = "https://www.pathofexile.com/api/trade2"
SITE_BASE = "https://www.pathofexile.com/trade2"
PROVIDER = "poe-trade"          #: core.net scheduler bucket shared by every trade endpoint
REALM = "poe2"
DEFAULT_LEAGUE = "Standard"
DATASETS = ("leagues", "stats", "items", "static", "filters")
DATA_TTL = 24 * 3600            #: datasets change with patches only; the CDN itself caches them for 4 h
SEARCH_TTL = 120                #: identical search / fetch within two minutes is answered from cache
FETCH_CHUNK = 10                #: the fetch endpoint accepts at most 10 ids per call
MAX_RESULT_IDS = 100            #: a search returns at most 100 ids (of ``total`` matches)

#: ``status`` options of a search, in the order the trade site lists them.
STATUS_OPTIONS = {
    "available": "Instant Buyout and In Person",
    "securable": "Instant Buyout",
    "onlineleague": "In Person (Online in League)",
    "online": "In Person (Online)",
    "any": "Any",
}
#: ``trade_filters.indexed`` options (listing age).
LISTED_OPTIONS = {
    "1hour": "Up to an Hour Ago", "3hours": "Up to 3 Hours Ago", "12hours": "Up to 12 Hours Ago",
    "1day": "Up to a Day Ago", "3days": "Up to 3 Days Ago", "1week": "Up to a Week Ago",
    "2weeks": "Up to 2 Weeks Ago", "1month": "Up to 1 Month Ago", "2months": "Up to 2 Months Ago",
}
_LISTED_SECONDS = {"1hour": 3600, "3hours": 3 * 3600, "12hours": 12 * 3600, "1day": 86400, "3days": 3 * 86400,
                   "1week": 7 * 86400, "2weeks": 14 * 86400, "1month": 30 * 86400, "2months": 60 * 86400}
#: Stat group types the search API accepts.
GROUP_TYPES = ("and", "not", "if", "count", "weight", "weight2")

#: filter id -> filter group, from ``/api/trade2/data/filters`` (2026-11-29). ``TradeData.filter_groups()``
#: gives the live mapping; this copy lets :class:`TradeQuery` work without any dataset loaded.
FILTER_GROUPS = {
    "category": "type_filters", "rarity": "type_filters", "ilvl": "type_filters", "quality": "type_filters",
    "damage": "equipment_filters", "aps": "equipment_filters", "crit": "equipment_filters",
    "dps": "equipment_filters", "pdps": "equipment_filters", "edps": "equipment_filters",
    "reload_time": "equipment_filters", "ar": "equipment_filters", "ev": "equipment_filters",
    "es": "equipment_filters", "ward": "equipment_filters", "block": "equipment_filters",
    "spirit": "equipment_filters", "rune_sockets": "equipment_filters",
    "total_augment_sockets": "equipment_filters",
    "lvl": "req_filters", "str": "req_filters", "dex": "req_filters", "int": "req_filters",
    "map_tier": "map_filters", "map_packsize": "map_filters", "map_magic_monsters": "map_filters",
    "map_iir": "map_filters", "map_rare_monsters": "map_filters", "map_revives": "map_filters",
    "map_bonus": "map_filters", "map_gold": "map_filters", "map_experience": "map_filters",
    "ultimatum_hint": "map_filters",
    "gem_level": "misc_filters", "gem_sockets": "misc_filters", "area_level": "misc_filters",
    "stack_size": "misc_filters", "identified": "misc_filters", "fractured_item": "misc_filters",
    "corrupted": "misc_filters", "sanctified": "misc_filters", "twice_corrupted": "misc_filters",
    "mutated": "misc_filters", "veiled": "misc_filters", "desecrated": "misc_filters",
    "crafted": "misc_filters", "foreseeing": "misc_filters", "mirrored": "misc_filters",
    "sanctum_gold": "misc_filters", "unidentified_tier": "misc_filters",
    "account": "trade_filters", "collapse": "trade_filters", "indexed": "trade_filters",
    "sale_type": "trade_filters", "fee": "trade_filters", "price": "trade_filters",
}

#: English item class (as the game prints it) -> trade ``category`` option.
CLASS_CATEGORY = {
    "One Hand Maces": "weapon.onemace", "Two Hand Maces": "weapon.twomace",
    "One Hand Swords": "weapon.onesword", "Two Hand Swords": "weapon.twosword",
    "One Hand Axes": "weapon.oneaxe", "Two Hand Axes": "weapon.twoaxe", "Daggers": "weapon.dagger",
    "Claws": "weapon.claw", "Flails": "weapon.flail", "Spears": "weapon.spear",
    "Quarterstaves": "weapon.warstaff", "Bows": "weapon.bow", "Crossbows": "weapon.crossbow",
    "Wands": "weapon.wand", "Sceptres": "weapon.sceptre", "Staves": "weapon.staff",
    "Talismans": "weapon.talisman", "Fishing Rods": "weapon.rod",
    "Shields": "armour.shield", "Bucklers": "armour.buckler", "Foci": "armour.focus",
    "Quivers": "armour.quiver", "Helmets": "armour.helmet", "Body Armours": "armour.chest",
    "Gloves": "armour.gloves", "Boots": "armour.boots",
    "Amulets": "accessory.amulet", "Rings": "accessory.ring", "Belts": "accessory.belt",
    "Life Flasks": "flask.life", "Mana Flasks": "flask.mana", "Charms": "flask.charm", "Jewels": "jewel",
    "Skill Gems": "gem.activegem", "Support Gems": "gem.supportgem", "Meta Gems": "gem.metagem",
    "Spirit Gems": "gem.metagem",
    "Waystones": "map.waystone", "Tablet": "map.tablet", "Tablets": "map.tablet",
    "Map Fragments": "map.fragment", "Pinnacle Keys": "map.bosskey", "Expedition Logbooks": "map.logbook",
    "Inscribed Ultimatum": "map.ultimatum", "Trial Coins": "map.barya", "Relics": "sanctum.relic",
    "Omen": "currency.omen", "Omens": "currency.omen", "Augment": "currency.socketable",
    "Socketable": "currency.socketable", "Stackable Currency": "currency",
}

_RARITY_OPTION = {"Normal": "normal", "Magic": "magic", "Rare": "rare", "Unique": "unique"}


# --------------------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------------------

class TradeError(Exception):
    """A trade request that could not be answered.

    ``kind`` is stable and meant for the UI to branch on:

    ============== ==================================================================================
    ``offline``    offline / fixture mode and nothing cached
    ``rate_limited`` the scheduler or the server asked us to wait; ``retry_after`` seconds
    ``blocked``    403 / Cloudflare challenge: automated access refused, use ``browser_url``
    ``auth``       401: the supplied POESESSID is not accepted
    ``complexity`` "Query is too complex" even after simplification
    ``invalid``    the server rejected the query (``message`` is the server's text)
    ``not_found``  unknown league / expired search id (404)
    ``network``    timeout, connection failure, 5xx, undecodable answer
    ============== ==================================================================================

    ``browser_url`` (when set) opens the same search on the trade site, so a page can always offer
    "Open in browser" instead of a dead end.
    """

    def __init__(self, kind: str, message: str, *, retry_after: float | None = None,
                 browser_url: str | None = None, status: int | None = None, code: int | None = None,
                 cause: BaseException | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retry_after = retry_after
        self.browser_url = browser_url
        self.status = status
        self.code = code
        self.cause = cause

    @property
    def retryable(self) -> bool:
        """True when the same request may succeed later without changing it."""
        return self.kind in ("offline", "rate_limited", "network")


def _server_error(exc: net.HttpError) -> tuple[int | None, str]:
    """(code, message) from GGG's ``{"error": {"code": 2, "message": "..."}}`` body."""
    try:
        err = exc.json().get("error") or {}
        return err.get("code"), str(err.get("message") or "")
    except Exception:
        return None, ""


def _is_complexity(message: str) -> bool:
    """GGG answers an over-large query with HTTP 400 and a message like "Query is too complex." The exact
    wording was not reproduced live (it needs a deliberately abusive query), so match loosely."""
    return "complex" in message.lower()


def _wrap_net_error(exc: net.NetError, browser_url: str | None = None) -> TradeError:
    if isinstance(exc, net.RateLimited):
        wait = float(exc.retry_after or 0)
        return TradeError("rate_limited", f"The trade site asked us to wait {math.ceil(wait)} s.",
                          retry_after=wait, browser_url=browser_url, status=exc.status, cause=exc)
    if isinstance(exc, net.Offline):
        return TradeError("offline", "Offline and no cached copy of this trade request.",
                          browser_url=browser_url, cause=exc)
    if isinstance(exc, net.HttpError):
        code, message = _server_error(exc)
        if exc.status == 403:
            return TradeError("blocked", "The trade site refused automated access (HTTP 403). "
                              "Open the search in your browser instead.",
                              browser_url=browser_url, status=403, code=code, cause=exc)
        if exc.status == 401:
            return TradeError("auth", message or "The trade site rejected the session (HTTP 401).",
                              browser_url=browser_url, status=401, code=code, cause=exc)
        if exc.status == 404:
            return TradeError("not_found", message or "League or search not found (HTTP 404).",
                              browser_url=browser_url, status=404, code=code, cause=exc)
        if 400 <= exc.status < 500:
            kind = "complexity" if _is_complexity(message) else "invalid"
            return TradeError(kind, message or f"The trade site rejected the query (HTTP {exc.status}).",
                              browser_url=browser_url, status=exc.status, code=code, cause=exc)
        return TradeError("network", f"The trade site answered HTTP {exc.status}.",
                          browser_url=browser_url, status=exc.status, cause=exc)
    return TradeError("network", str(exc) or exc.__class__.__name__, browser_url=browser_url, cause=exc)


# --------------------------------------------------------------------------------------------------
# Datasets: network -> cache -> bundled snapshot
# --------------------------------------------------------------------------------------------------

def bundle_dir() -> Path:
    """``data/trade`` of this checkout / install."""
    return Path(__file__).resolve().parent.parent / "data" / "trade"


def _data_url(name: str) -> str:
    return f"{API_BASE}/data/{name}"


@dataclass
class Dataset:
    """One trade dataset and where it came from."""
    name: str
    result: list                    #: the ``result`` array of the API answer
    source: str                     #: "network" | "cache" | "fixture" | "bundled" | "empty"
    fetched_at: float               #: epoch seconds the data was last confirmed by the server
    stale: bool = False             #: older than its ttl and could not be refreshed
    error: Optional[str] = None     #: why a refresh failed (text), when it did

    @property
    def bundled(self) -> bool:
        return self.source == "bundled"

    def age_text(self) -> str:
        return _age_text(time.time() - self.fetched_at) if self.fetched_at else "unknown age"

    def label(self) -> str:
        """Short provenance text for the UI ("bundled snapshot of 2026-11-29", "updated 3 h ago")."""
        if self.source == "empty":
            return "not available"
        day = time.strftime("%Y-%m-%d", time.gmtime(self.fetched_at)) if self.fetched_at else "unknown date"
        if self.source == "bundled":
            return f"bundled snapshot of {day}"
        if self.stale:
            return f"offline copy, updated {self.age_text()}"
        return f"updated {self.age_text()}"


def _age_text(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 2 * 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} days ago"


def _load_bundled(name: str, directory: Path | None = None) -> Dataset | None:
    directory = directory or bundle_dir()
    path = directory / f"{name}.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    fetched = 0.0
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        fetched = float(manifest.get("files", {}).get(f"{name}.json", {}).get("fetched_at")
                        or manifest.get("fetched_at") or 0.0)
    except (OSError, ValueError, TypeError):
        pass
    result = doc.get("result") if isinstance(doc, dict) else None
    if not isinstance(result, list):
        return None
    return Dataset(name, result, "bundled", fetched)


class TradeData:
    """The five trade datasets plus the indexes built from them.

    ``TradeData.load()`` never raises for network trouble: each dataset independently falls back from
    the network to the disk cache (any age) to the bundled snapshot, and says so in
    ``data.datasets[name].source`` / ``.label()``. ``TradeData.bundled()`` touches neither network
    nor cache.
    """

    def __init__(self, datasets: Mapping[str, Dataset]):
        self.datasets: dict[str, Dataset] = dict(datasets)
        for name in DATASETS:
            self.datasets.setdefault(name, Dataset(name, [], "empty", 0.0))
        self._stats: StatIndex | None = None
        self._items: ItemIndex | None = None
        self._currencies: dict[str, dict] | None = None

    # ---- construction
    @classmethod
    def bundled(cls, directory: str | Path | None = None) -> "TradeData":
        directory = Path(directory) if directory else None
        return cls({name: ds for name in DATASETS if (ds := _load_bundled(name, directory))})

    @classmethod
    def load(cls, client: net.Client | None = None, *, ttl: float = DATA_TTL, force: bool = False,
             names: Sequence[str] = DATASETS, bundle: str | Path | None = None,
             max_wait: float | None = 10) -> "TradeData":
        """Load datasets, preferring fresh data. Blocks on the network (unless cached and fresh)."""
        if client is None:
            return cls.bundled(bundle)
        out: dict[str, Dataset] = {}
        for name in DATASETS:
            ds: Dataset | None = None
            error: str | None = None
            if name in names:
                try:
                    res = client.get_json(_data_url(name), ttl=ttl, force=force, provider=PROVIDER,
                                          max_wait=max_wait)
                    result = res.data.get("result") if isinstance(res.data, dict) else None
                    if isinstance(result, list) and result:
                        ds = Dataset(name, result, res.source, res.fetched_at, bool(res.stale),
                                     str(res.error) if res.error else None)
                    else:
                        error = "unexpected answer shape"
                except net.NetError as exc:
                    error = str(exc) or exc.__class__.__name__
            if ds is None:
                ds = _load_bundled(name, Path(bundle) if bundle else None)
                if ds is not None:
                    ds.error = error
            if ds is None:
                ds = Dataset(name, [], "empty", 0.0, error=error)
            out[name] = ds
        return cls(out)

    # ---- provenance
    @property
    def offline(self) -> bool:
        """True when nothing came fresh from the network (all datasets bundled, stale or empty)."""
        return all(ds.source in ("bundled", "empty") or ds.stale for ds in self.datasets.values())

    def label(self) -> str:
        """One line for the page footer describing the stats dataset's provenance."""
        return f"Trade data: {self.datasets['stats'].label()}"

    # ---- leagues
    def leagues(self) -> list[dict]:
        """``[{"id": "Standard", "realm": "poe2", "text": "Standard"}, ...]`` (PoE2 realm only)."""
        return [dict(e) for e in self.datasets["leagues"].result
                if isinstance(e, dict) and e.get("realm", REALM) == REALM and e.get("id")]

    def league_ids(self) -> list[str]:
        return [e["id"] for e in self.leagues()]

    def default_league(self) -> str:
        """First listed league (GGG lists the current challenge league first), else ``Standard``."""
        ids = self.league_ids()
        return ids[0] if ids else DEFAULT_LEAGUE

    # ---- indexes
    @property
    def stats(self) -> "StatIndex":
        if self._stats is None:
            self._stats = StatIndex(self.datasets["stats"].result)
        return self._stats

    @property
    def items(self) -> "ItemIndex":
        if self._items is None:
            self._items = ItemIndex(self.datasets["items"].result)
        return self._items

    # ---- static (exchange) data
    def currencies(self) -> dict[str, dict]:
        """Exchange item id -> ``{"id", "text", "image", "group"}`` for everything tradeable in bulk."""
        if self._currencies is None:
            out: dict[str, dict] = {}
            for group in self.datasets["static"].result:
                for entry in (group.get("entries") or []) if isinstance(group, dict) else []:
                    ident = entry.get("id")
                    if not ident or ident == "sep" or not entry.get("text"):
                        continue
                    out.setdefault(ident, {"id": ident, "text": entry["text"], "image": entry.get("image"),
                                           "group": group.get("id")})
            self._currencies = out
        return self._currencies

    def currency_text(self, ident: str) -> str:
        """Display name of an exchange id (``"exalted"`` -> ``"Exalted Orb"``); the id when unknown."""
        entry = self.currencies().get(ident)
        return entry["text"] if entry else ident

    def currency_id(self, text: str) -> str | None:
        """Exchange id for a display name or id, case-insensitive (``"Divine Orb"`` -> ``"divine"``)."""
        wanted = text.strip().lower()
        table = self.currencies()
        if wanted in table:
            return wanted
        for ident, entry in table.items():
            if entry["text"].lower() == wanted:
                return ident
        return None

    def currency_image(self, ident: str) -> str | None:
        """Absolute image URL for an exchange id, or None."""
        entry = self.currencies().get(ident)
        image = entry.get("image") if entry else None
        if not image:
            return None
        return image if image.startswith("http") else "https://web.poecdn.com" + image

    def price_options(self) -> list[str]:
        """Currency ids accepted by the ``price`` filter's ``option`` (plus None = exalted equivalent)."""
        for group in self.datasets["filters"].result:
            for flt in (group.get("filters") or []) if isinstance(group, dict) else []:
                if flt.get("id") == "price":
                    return [o["id"] for o in flt.get("option", {}).get("options", []) if o.get("id")]
        return ["exalted_divine", "aug", "transmute", "exalted", "regal", "chaos", "vaal", "alch", "divine",
                "annul", "mirror"]

    def filter_groups(self) -> dict[str, str]:
        """filter id -> group id from the live ``filters`` dataset, falling back to :data:`FILTER_GROUPS`."""
        out = dict(FILTER_GROUPS)
        for group in self.datasets["filters"].result:
            if not isinstance(group, dict) or group.get("id") == "status_filters":
                continue
            for flt in group.get("filters") or []:
                if flt.get("id"):
                    out[flt["id"]] = group["id"]
        return out

    def filter_options(self, filter_id: str) -> list[tuple[Any, str]]:
        """``[(option id, label), ...]`` of an option filter (``category``, ``rarity``, ``indexed`` ...)."""
        for group in self.datasets["filters"].result:
            for flt in (group.get("filters") or []) if isinstance(group, dict) else []:
                if flt.get("id") == filter_id:
                    return [(o.get("id"), o.get("text", "")) for o in flt.get("option", {}).get("options", [])]
        return []


def update_bundle(directory: str | Path | None = None, client: net.Client | None = None) -> dict:
    """Download all datasets and rewrite the bundled snapshot + ``manifest.json``. Developer tool:
    ``python3 -m core.trade update-bundle``. Returns the manifest."""
    directory = Path(directory) if directory else bundle_dir()
    directory.mkdir(parents=True, exist_ok=True)
    client = client or net.default_client()
    files: dict[str, dict] = {}
    now = time.time()
    for name in DATASETS:
        res = client.get_json(_data_url(name), ttl=0, force=True, stale_on_error=False, provider=PROVIDER)
        raw = json.dumps(res.data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        (directory / f"{name}.json").write_bytes(raw)
        result = res.data.get("result", [])
        files[f"{name}.json"] = {
            "url": _data_url(name), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
            "fetched_at": res.fetched_at,
            "fetched_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(res.fetched_at)),
            "entries": sum(len(g.get("entries") or g.get("filters") or []) if isinstance(g, dict) and
                           ("entries" in g or "filters" in g) else 1 for g in result),
        }
    leagues = json.loads((directory / "leagues.json").read_text(encoding="utf-8")).get("result", [])
    manifest = {
        "area": "trade",
        "source": "Official Path of Exile 2 trade API (Grinding Gear Games), " + API_BASE + "/data/*",
        "game": "Path of Exile 2", "realm": REALM, "locale": "en",
        "patch": None,
        "patch_note": "The trade API does not expose the game patch. Leagues listed at fetch time: "
                      + ", ".join(e.get("id", "") for e in leagues),
        "fetched_at": now,
        "fetched": time.strftime("%Y-%m-%d", time.gmtime(now)),
        "files": files,
        "redistribution": "Game data (c) Grinding Gear Games, served publicly and unauthenticated by the "
                          "trade site. Bundled unmodified as an offline fallback; confirm redistribution "
                          "terms with GGG before a public release.",
        "update": "bash dev/wsl.sh \"python3 -m core.trade update-bundle\"",
    }
    try:                                              # keep the hand-maintained fixtures section
        previous = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if isinstance(previous, dict) and "fixtures" in previous:
            manifest["fixtures"] = previous["fixtures"]
    except (OSError, ValueError):
        pass
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                             encoding="utf-8")
    return manifest


# --------------------------------------------------------------------------------------------------
# Stat index: modifier text -> trade stat id
# --------------------------------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\+?#|[+-]?\d+(?:\.\d+)?")
_QUALIFIER_RE = re.compile(r"\s*\(([A-Za-z ]+)\)\s*$")
_PLURAL_RE = re.compile(r"\b([a-z]{3,}?)s\b")
_RANGE_RE = re.compile(r"# to #")

#: parsed-item modifier kind -> trade stat groups to try, in order.
_KIND_GROUPS = {
    "explicit": ("explicit",),
    "implicit": ("implicit", "explicit"),
    "fractured": ("fractured", "explicit"),
    "desecrated": ("desecrated", "explicit"),
    "crafted": ("crafted", "explicit"),
    "enchant": ("enchant",),
    "rune": ("rune",),
    "augment": ("rune",),
    "skill": ("skill",),
    "sanctum": ("sanctum", "explicit"),
    "pseudo": ("pseudo",),
}
_SWAPS = (("increased", "reduced"), ("reduced", "increased"), ("more", "less"), ("less", "more"))


def _key_and_slots(text: str) -> tuple[str, tuple[bool, ...]]:
    """Normalised lookup key of a stat text and, per number position, whether it is a rolled value.

    ``"#% increased Spell Damage per 10 Spirit"`` -> ``("#% increased spell damage per # spirit",
    (True, False))``: the item parser turns every number into ``#``, so literal numbers of the trade
    text must be matched as placeholders and then skipped when values are read.
    """
    slots: list[bool] = []

    def repl(match: re.Match) -> str:
        slots.append("#" in match.group(0))
        return "#"

    key = _TOKEN_RE.sub(repl, text)
    return " ".join(key.lower().split()), tuple(slots)


def _loose(key: str) -> str:
    """Even more forgiving key: punctuation dropped, plural ``s`` removed, the article "a"/"an"
    treated as a number ("Loads an additional bolt" == "Loads # additional bolts")."""
    key = re.sub(r"[^a-z0-9#% ]+", " ", key)
    key = re.sub(r"\ban?\b", "#", key)
    return " ".join(_PLURAL_RE.sub(r"\1", key).split())


@dataclass(frozen=True)
class StatEntry:
    """One searchable stat of the trade site."""
    id: str                         #: "explicit.stat_3299347043"
    text: str                       #: text as the trade site shows it ("# to maximum Life")
    group: str                      #: id prefix: pseudo explicit implicit fractured crafted enchant rune desecrated sanctum skill
    type: str                       #: the API's ``type`` ("augment" for the rune group)
    qualifier: Optional[str] = None  #: "local", "jewel", "charm" ... from a trailing "(Local)"

    @property
    def local(self) -> bool:
        return self.qualifier == "local"

    @property
    def label(self) -> str:
        """Single-line display text."""
        return self.text.replace("\n", " / ")


@dataclass
class StatMatch:
    """Result of mapping one modifier line to a trade stat."""
    entry: StatEntry
    value: Optional[float]          #: the number to search with (average for "# to #", sign applied); None = no number
    inverted: bool = False          #: matched through increased<->reduced / more<->less, value negated
    exact: bool = True              #: False when only the loose (plural-insensitive) key matched
    partial: bool = False           #: matched one line of a multi-line trade stat
    alternatives: tuple[StatEntry, ...] = ()   #: other stats with the same text (ambiguous ids)

    @property
    def id(self) -> str:
        return self.entry.id


class StatIndex:
    """Lookup of trade stats by normalised text. Built from the ``stats`` dataset."""

    def __init__(self, groups: Iterable[Mapping[str, Any]]):
        self.entries: list[StatEntry] = []
        self._by_id: dict[str, StatEntry] = {}
        #: (group, key) -> [(entry, slots, line_index, line_count)]
        self._exact: dict[tuple[str, str], list[tuple[StatEntry, tuple[bool, ...], int, int]]] = {}
        self._loose: dict[tuple[str, str], list[tuple[StatEntry, tuple[bool, ...], int, int]]] = {}
        self.group_labels: dict[str, str] = {}
        for group in groups or []:
            if not isinstance(group, Mapping):
                continue
            for raw in group.get("entries") or []:
                ident, text = raw.get("id"), raw.get("text")
                if not ident or not isinstance(text, str):
                    continue
                gid = ident.split(".", 1)[0]
                self.group_labels.setdefault(gid, str(group.get("label") or gid))
                qualifier = None
                match = _QUALIFIER_RE.search(text) if "\n" not in text else None
                bare = text
                if match:
                    qualifier = match.group(1).strip().lower()
                    bare = text[:match.start()]
                entry = StatEntry(ident, text, gid, str(raw.get("type") or gid), qualifier)
                self.entries.append(entry)
                self._by_id.setdefault(ident, entry)
                lines = bare.split("\n")
                variants = [(" ".join(lines), -1)] if len(lines) > 1 else []
                variants += [(line, i) for i, line in enumerate(lines)]
                for line, index in variants:
                    key, slots = _key_and_slots(line)
                    if not key:
                        continue
                    record = (entry, slots, index if len(lines) > 1 else 0, len(lines))
                    self._exact.setdefault((gid, key), []).append(record)
                    self._loose.setdefault((gid, _loose(key)), []).append(record)
                    if gid == "skill" and "level # " in key:
                        # tooltips often omit the level ("Grants Skill: Raise Shield")
                        short = key.replace("level # ", "", 1)
                        record = (entry, slots[1:], record[2], record[3])
                        self._exact.setdefault((gid, short), []).append(record)
                        self._loose.setdefault((gid, _loose(short)), []).append(record)

    def __len__(self) -> int:
        return len(self.entries)

    def by_id(self, stat_id: str) -> StatEntry | None:
        return self._by_id.get(stat_id)

    def text(self, stat_id: str) -> str:
        entry = self._by_id.get(stat_id)
        return entry.label if entry else stat_id

    def groups(self) -> list[str]:
        return list(self.group_labels)

    def search(self, text: str, *, group: str | None = None, limit: int = 30) -> list[StatEntry]:
        """Stats whose text contains every word of ``text`` (for a "add modifier rule" picker)."""
        words = [w for w in re.sub(r"[#+%]", " ", text.lower()).split() if w]
        out: list[StatEntry] = []
        seen: set[str] = set()
        for entry in self.entries:
            if group and entry.group != group:
                continue
            hay = entry.text.lower()
            if entry.id not in seen and all(w in hay for w in words):
                seen.add(entry.id)
                out.append(entry)
        out.sort(key=lambda e: (len(e.text), e.text))
        return out[:limit]

    # ---- lookup
    def lookup(self, template: str, kind: str = "explicit", values: Sequence[Any] = (), *,
               category: str | None = None) -> StatMatch | None:
        """Map normalised modifier text to a trade stat.

        ``template`` is ``Modifier.template`` (or any stat text; numbers and ``#`` are both fine),
        ``kind`` a parsed-item modifier kind or a trade group id, ``values`` the rolled numbers in text
        order, ``category`` the item's coarse category (``ParsedItem.category``) used to choose between
        local and global stats of the same text.
        """
        groups = _KIND_GROUPS.get(kind, (kind,))
        if category == "relic" and kind in ("explicit", "implicit"):
            groups = ("sanctum",) + groups
        key, _ = _key_and_slots(template)
        if not key:
            return None
        for inverted, candidate in self._key_variants(key):
            for exact, table, probe in ((True, self._exact, candidate), (False, self._loose, _loose(candidate))):
                for group in groups:
                    records = table.get((group, probe))
                    if records:
                        return self._choose(records, values, category, inverted, exact)
        return None

    @staticmethod
    def _key_variants(key: str) -> list[tuple[bool, str]]:
        out = [(False, key)]
        for a, b in _SWAPS:
            swapped = re.sub(rf"\b{a}\b", b, key)
            if swapped != key:
                out.append((True, swapped))
        return out

    @staticmethod
    def _choose(records, values, category, inverted, exact) -> StatMatch:
        def rank(record) -> tuple:
            entry, _slots, line, _count = record
            # an applicable qualified twin ("(Local)" on armour) beats the plain stat, which beats a
            # qualified one that does not apply; full-text and first-line matches before continuations
            if entry.qualifier is None:
                fit = 1
            else:
                fit = 0 if _qualifier_applies(entry, category) else 2
            return (fit, 0 if line <= 0 else 1)

        ordered = sorted(records, key=rank)        # stable: dataset order breaks ties
        entry, slots, line, count = ordered[0]
        alternatives = tuple(dict.fromkeys(r[0] for r in ordered[1:] if r[0].id != entry.id))
        value = _trade_value(values, slots, entry.text if count == 1 else entry.text.split("\n")[max(line, 0)])
        if inverted and value is not None:
            value = -value
        return StatMatch(entry, value, inverted, exact, partial=count > 1 and line >= 0, alternatives=alternatives)


def _qualifier_applies(entry: StatEntry, category: str | None) -> bool:
    """Whether a "(Local)" / "(Jewel)" / "(Charm)" stat is the right one for an item of ``category``."""
    q = entry.qualifier
    if q is None:
        return True
    if q == "local":
        low = entry.text.lower()
        defence = any(w in low for w in ("armour", "evasion", "energy shield", "ward", "block"))
        if category == "weapon":
            return not defence
        return category in ("armour", "offhand") and defence
    if q == "jewel":
        return category == "jewel"
    if q == "charm":
        return category == "charm"
    if q == "flask":
        return category == "flask"
    if q == "tablets":
        return category == "tablet"
    return False                     # "(Global)", "(Gold Piles)" ...: only when nothing else matches


def _trade_value(values: Sequence[Any], slots: Sequence[bool], text: str) -> float | None:
    numbers = list(values or ())
    if len(numbers) == len(slots):
        numbers = [v for v, rolled in zip(numbers, slots) if rolled]
    numbers = [float(v) for v in numbers if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not numbers:
        return None
    if len(numbers) >= 2 and _RANGE_RE.search(text):
        return (numbers[0] + numbers[1]) / 2.0      # the trade site searches "Adds # to #" by its average
    return numbers[0]


# --------------------------------------------------------------------------------------------------
# Item index
# --------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ItemEntry:
    type: str                        #: base type
    group: str                       #: accessory armour currency flask gem jewel map weapon sanctum ...
    name: Optional[str] = None       #: unique name
    text: Optional[str] = None       #: "Andvarius Gold Ring"
    disc: Optional[str] = None       #: discriminator ("legacy")
    unique: bool = False


class ItemIndex:
    """Base types and unique names known to the trade site. Built from the ``items`` dataset."""

    def __init__(self, groups: Iterable[Mapping[str, Any]]):
        self.entries: list[ItemEntry] = []
        self._bases: dict[str, ItemEntry] = {}
        self._uniques: dict[str, list[ItemEntry]] = {}
        for group in groups or []:
            if not isinstance(group, Mapping):
                continue
            for raw in group.get("entries") or []:
                base = raw.get("type")
                if not base:
                    continue
                entry = ItemEntry(base, str(group.get("id") or ""), raw.get("name"), raw.get("text"),
                                  raw.get("disc"), bool((raw.get("flags") or {}).get("unique")))
                self.entries.append(entry)
                if entry.name:
                    self._uniques.setdefault(entry.name.lower(), []).append(entry)
                else:
                    self._bases.setdefault(base.lower(), entry)

    def __len__(self) -> int:
        return len(self.entries)

    def base(self, base_type: str | None) -> ItemEntry | None:
        return self._bases.get(base_type.lower()) if base_type else None

    def is_base(self, base_type: str | None) -> bool:
        return self.base(base_type) is not None

    def base_names(self, group: str | None = None) -> list[str]:
        """All base type names (feed ``ParsedItem.resolve_base_type`` with this)."""
        return [e.type for e in self._bases.values() if group is None or e.group == group]

    def unique(self, name: str | None, base_type: str | None = None) -> ItemEntry | None:
        """The unique called ``name`` (current version preferred over ``disc`` variants)."""
        if not name:
            return None
        found = self._uniques.get(name.lower()) or []
        if base_type:
            found = [e for e in found if e.type.lower() == base_type.lower()] or found
        found = sorted(found, key=lambda e: e.disc is not None)
        return found[0] if found else None

    def uniques_of_base(self, base_type: str) -> list[ItemEntry]:
        return [e for group in self._uniques.values() for e in group if e.type.lower() == base_type.lower()]

    def search(self, text: str, limit: int = 30) -> list[ItemEntry]:
        words = text.lower().split()
        out = [e for e in self.entries if all(w in (e.text or e.type).lower() for w in words)]
        out.sort(key=lambda e: len(e.text or e.type))
        return out[:limit]


# --------------------------------------------------------------------------------------------------
# Mapping a parsed item
# --------------------------------------------------------------------------------------------------

@dataclass
class MappedStat:
    """A modifier of the item together with its trade stat."""
    id: str
    text: str                        #: trade text ("# to maximum Life")
    kind: str                        #: the modifier's kind on the item (explicit, implicit, rune ...)
    value: Optional[float]
    display: str = ""                #: the item's own line ("+90 to maximum Life")
    inverted: bool = False
    exact: bool = True
    alternatives: tuple[str, ...] = ()
    tier: Optional[int] = None
    range: Optional[tuple[float, float]] = None   #: roll range from advanced text, when known


@dataclass
class PseudoStat:
    id: str                          #: "pseudo.pseudo_total_life"
    text: str
    value: float
    sources: tuple[str, ...] = ()    #: ids of the mapped stats that contribute
    default: bool = False            #: one of the pseudo stats :func:`build_query` substitutes by default


@dataclass
class ItemStats:
    matched: list[MappedStat] = field(default_factory=list)
    unmatched: list[Any] = field(default_factory=list)       #: Modifier objects without a trade stat
    pseudo: list[PseudoStat] = field(default_factory=list)

    def by_id(self, stat_id: str) -> MappedStat | None:
        return next((m for m in self.matched if m.id == stat_id), None)

    def pseudo_by_id(self, stat_id: str) -> PseudoStat | None:
        return next((p for p in self.pseudo if p.id == stat_id), None)

    @property
    def coverage(self) -> float:
        """Share of modifier lines that found a trade stat (1.0 when the item has none)."""
        total = len(self.matched) + len(self.unmatched)
        return len(self.matched) / total if total else 1.0


def map_modifier(mod: Any, stats: StatIndex, category: str | None = None) -> StatMatch | None:
    """Map one ``core.item.Modifier`` (or any object with ``template``, ``kind``, ``values``)."""
    template = getattr(mod, "template", None) or getattr(mod, "text", "") or ""
    kind = getattr(mod, "kind", "explicit") or "explicit"
    values = getattr(mod, "values", None) or ()
    if kind == "skill" and not template.lower().startswith("grants skill"):
        template = "Grants Skill: " + template
    match = stats.lookup(template, kind, values, category=category)
    if match is None and kind == "skill" and not re.match(r"(?i)grants skill:\s*level", template):
        # the trade site lists granted skills as "Grants Skill: Level # <name>"; newer copies omit the level
        match = stats.lookup(re.sub(r"(?i)^grants skill:\s*", "Grants Skill: Level # ", template), kind, (),
                             category=category)
        if match is not None:
            match.value = None
    return match


# stat key (unsigned, lower-case) -> components it adds to, with multipliers
_ELEMENTS = ("fire", "cold", "lightning")
_ATTRS = {"strength": "str", "dexterity": "dex", "intelligence": "int"}
_COMPONENTS: dict[str, dict[str, int]] = {
    "#% to all elemental resistances": {e: 1 for e in _ELEMENTS},
    "#% to chaos resistance": {"chaos": 1},
    "# to all attributes": {"str": 1, "dex": 1, "int": 1},
    "# to maximum life": {"life": 1},
    "# to maximum mana": {"mana": 1},
    "# to maximum energy shield": {"es": 1},
    "#% increased movement speed": {"ms": 1},
}
for _e in _ELEMENTS:
    _COMPONENTS[f"#% to {_e} resistance"] = {_e: 1}
    _COMPONENTS[f"#% to {_e} and chaos resistances"] = {_e: 1, "chaos": 1}
for _a, _b in (("fire", "cold"), ("fire", "lightning"), ("cold", "lightning")):
    _COMPONENTS[f"#% to {_a} and {_b} resistances"] = {_a: 1, _b: 1}
for _name, _short in _ATTRS.items():
    _COMPONENTS[f"# to {_name}"] = {_short: 1}
for _a, _b in (("strength", "dexterity"), ("strength", "intelligence"), ("dexterity", "intelligence")):
    _COMPONENTS[f"# to {_a} and {_b}"] = {_ATTRS[_a]: 1, _ATTRS[_b]: 1}

# pseudo stat id suffix -> (components summed, substituted by default in build_query)
_PSEUDO = (
    ("pseudo_total_elemental_resistance", _ELEMENTS, True),
    ("pseudo_total_chaos_resistance", ("chaos",), True),
    ("pseudo_total_life", ("life",), True),
    ("pseudo_total_mana", ("mana",), True),
    ("pseudo_total_strength", ("str",), True),
    ("pseudo_total_dexterity", ("dex",), True),
    ("pseudo_total_intelligence", ("int",), True),
    ("pseudo_total_resistance", _ELEMENTS + ("chaos",), False),
    ("pseudo_total_fire_resistance", ("fire",), False),
    ("pseudo_total_cold_resistance", ("cold",), False),
    ("pseudo_total_lightning_resistance", ("lightning",), False),
    ("pseudo_total_attributes", ("str", "dex", "int"), False),
    ("pseudo_total_energy_shield", ("es",), False),
    ("pseudo_increased_movement_speed", ("ms",), False),
)
_PSEUDO_KINDS = ("explicit", "implicit", "fractured", "desecrated", "crafted", "rune", "augment", "enchant")


def map_item(item: Any, data: "TradeData | StatIndex") -> ItemStats:
    """Map every modifier of a ``core.item.ParsedItem`` to trade stats and compute pseudo totals.

    Lines of one multi-line trade stat collapse into a single :class:`MappedStat`. The same stat rolled
    twice with the same kind (two runes of a kind) is summed, as the trade site does.
    """
    stats = data.stats if isinstance(data, TradeData) else data
    category = getattr(item, "category", None)
    out = ItemStats()
    seen: dict[tuple[str, str], MappedStat] = {}
    for mod in getattr(item, "modifiers", None) or []:
        match = map_modifier(mod, stats, category)
        if match is None:
            out.unmatched.append(mod)
            continue
        kind = getattr(mod, "kind", "explicit")
        rng = None
        ranges = [r for r in (getattr(mod, "ranges", None) or []) if r]
        if len(ranges) == 1 and match.value is not None and not match.inverted:
            rng = (float(min(ranges[0])), float(max(ranges[0])))
        previous = seen.get((match.id, kind))
        if previous is not None:
            if match.partial:
                if previous.value is None:
                    previous.value = match.value
            elif match.value is not None:
                previous.value = (previous.value or 0.0) + match.value
                previous.range = None
            previous.display = f"{previous.display} / {getattr(mod, 'text', '')}".strip(" /")
            continue
        mapped = MappedStat(match.id, match.entry.label, kind, match.value, getattr(mod, "text", ""),
                            match.inverted, match.exact, tuple(a.id for a in match.alternatives),
                            getattr(mod, "tier", None), rng)
        seen[(match.id, kind)] = mapped
        out.matched.append(mapped)

    totals: dict[str, float] = {}
    sources: dict[str, list[str]] = {}
    for mapped in out.matched:
        if mapped.kind not in _PSEUDO_KINDS or mapped.value is None:
            continue
        entry = stats.by_id(mapped.id)
        if entry is None:
            continue
        key = _key_and_slots(_QUALIFIER_RE.sub("", entry.text) if entry.qualifier else entry.text)[0]
        if entry.local:
            continue                                  # local defences are part of the item's own property
        for component, mult in (_COMPONENTS.get(key) or {}).items():
            totals[component] = totals.get(component, 0.0) + mapped.value * mult
            sources.setdefault(component, []).append(mapped.id)
    for suffix, components, default in _PSEUDO:
        ident = "pseudo." + suffix
        entry = stats.by_id(ident)
        present = [c for c in components if c in totals]
        if entry is None or not present:
            continue
        value = sum(totals[c] for c in present)
        if value == 0:
            continue
        ids = tuple(dict.fromkeys(i for c in present for i in sources[c]))
        out.pseudo.append(PseudoStat(ident, entry.text, value, ids, default))
    return out


# --------------------------------------------------------------------------------------------------
# Query model
# --------------------------------------------------------------------------------------------------

def _num(value: Any) -> Any:
    """Whole floats as ints so payloads (and their cache keys) are stable: 81.0 -> 81."""
    if isinstance(value, float) and math.isfinite(value) and value == int(value):
        return int(value)
    return value


def relaxed_bound(value: float | None, relax: float = 0.9) -> float | None:
    """Default search bound for a rolled value: 90 % of it, rounded towards "easier to match".

    Positive values give a minimum (``90`` -> ``81``); integers stay integers, small decimals keep two
    places. A negative value (a "reduced" roll searched as negative "increased") is scaled the same
    way and is meant to be used as a *maximum*.
    """
    if value is None:
        return None
    scaled = value * relax
    if float(value).is_integer():
        return float(math.floor(scaled)) if value >= 0 else float(math.ceil(scaled))
    return math.floor(scaled * 100) / 100.0 if value >= 0 else math.ceil(scaled * 100) / 100.0


@dataclass
class StatFilter:
    """One stat row of a query."""
    id: str
    min: Optional[float] = None
    max: Optional[float] = None
    enabled: bool = True
    weight: Optional[float] = None       #: for ``weight`` / ``weight2`` groups
    option: Any = None                   #: for option stats
    text: str = ""                       #: display text (not sent)
    value: Optional[float] = None        #: the item's own roll (not sent)
    kind: str = ""                       #: explicit / implicit / pseudo ... (not sent)

    def to_payload(self) -> dict:
        out: dict[str, Any] = {"id": self.id}
        value: dict[str, Any] = {}
        if self.min is not None:
            value["min"] = _num(self.min)
        if self.max is not None:
            value["max"] = _num(self.max)
        if self.weight is not None:
            value["weight"] = _num(self.weight)
        if self.option is not None:
            value["option"] = self.option
        if value:
            out["value"] = value
        if not self.enabled:
            out["disabled"] = True
        return out

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> "StatFilter":
        value = raw.get("value") or {}
        return cls(str(raw.get("id", "")), value.get("min"), value.get("max"), not raw.get("disabled", False),
                   value.get("weight"), value.get("option"))

    def to_dict(self) -> dict:
        out = self.to_payload()
        for name in ("text", "value", "kind"):
            if getattr(self, name) not in ("", None):
                out["_" + name] = getattr(self, name)
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StatFilter":
        flt = cls.from_payload(raw)
        flt.text, flt.value, flt.kind = raw.get("_text", ""), raw.get("_value"), raw.get("_kind", "")
        return flt


@dataclass
class StatGroup:
    """A group of stat rows.

    ``type``: ``and`` (all match), ``not`` (none match), ``if`` (bounds apply only when present),
    ``count`` (between ``min`` and ``max`` of the rows match), ``weight`` / ``weight2`` (sum of
    ``roll * weight`` between ``min`` and ``max``).
    """
    type: str = "and"
    filters: list[StatFilter] = field(default_factory=list)
    min: Optional[float] = None
    max: Optional[float] = None
    enabled: bool = True

    def __post_init__(self):
        if self.type not in GROUP_TYPES:
            raise ValueError(f"unknown stat group type {self.type!r}; expected one of {GROUP_TYPES}")

    def add(self, stat_id: str, min: float | None = None, max: float | None = None, **kw) -> StatFilter:
        flt = StatFilter(stat_id, min, max, **kw)
        self.filters.append(flt)
        return flt

    def find(self, stat_id: str) -> StatFilter | None:
        return next((f for f in self.filters if f.id == stat_id), None)

    def to_payload(self, include_disabled: bool = False) -> dict | None:
        if not self.enabled and not include_disabled:
            return None
        filters = [f.to_payload() for f in self.filters if f.enabled or include_disabled]
        if not filters and self.type != "and":
            return None
        out: dict[str, Any] = {"type": self.type, "filters": filters}
        value: dict[str, Any] = {}
        if self.min is not None:
            value["min"] = _num(self.min)
        if self.max is not None:
            value["max"] = _num(self.max)
        if value:
            out["value"] = value
        if not self.enabled:
            out["disabled"] = True
        return out

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any], factory=StatFilter.from_payload) -> "StatGroup":
        value = raw.get("value") or {}
        kind = raw.get("type", "and")
        return cls(kind if kind in GROUP_TYPES else "and", [factory(f) for f in raw.get("filters") or []],
                   value.get("min"), value.get("max"), not raw.get("disabled", False))


@dataclass
class FilterValue:
    """Value of one non-stat filter (item level, pDPS, corrupted, price ...)."""
    min: Optional[float] = None
    max: Optional[float] = None
    option: Any = None
    input: Optional[str] = None          #: free text filters (seller ``account``)
    enabled: bool = True

    def to_payload(self) -> dict:
        out: dict[str, Any] = {}
        if self.min is not None:
            out["min"] = _num(self.min)
        if self.max is not None:
            out["max"] = _num(self.max)
        if self.option is not None:
            out["option"] = self.option
        if self.input is not None:
            out["input"] = self.input
        return out

    @property
    def empty(self) -> bool:
        return self.min is None and self.max is None and self.option is None and not self.input


def _option(value: Any) -> Any:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return value


@dataclass
class TradeQuery:
    """An editable trade search. Serialise with :meth:`to_payload` (API) or :meth:`url` (browser).

    Typical use::

        q = TradeQuery(league="Standard")
        q.set_option("category", "accessory.ring"); q.set_option("rarity", "nonunique")
        q.add_stat("pseudo.pseudo_total_life", min=80)
        q.set_price("exalted", max=50); q.set_listed("3days")
        payload = q.to_payload(); link = q.url()
    """
    league: str = DEFAULT_LEAGUE
    name: Optional[str] = None               #: unique name
    type: Optional[str] = None               #: exact base type
    term: Optional[str] = None               #: free-text search
    disc: Optional[str] = None               #: discriminator for name/type variants ("legacy")
    status: str = "available"                #: one of :data:`STATUS_OPTIONS`
    groups: list[StatGroup] = field(default_factory=list)
    filters: dict[str, FilterValue] = field(default_factory=dict)   #: filter id -> value
    sort: dict[str, str] = field(default_factory=lambda: {"price": "asc"})
    filter_groups: dict[str, str] = field(default_factory=lambda: dict(FILTER_GROUPS), repr=False)

    # ---- stats
    def group(self, kind: str = "and", *, create: bool = True) -> StatGroup | None:
        """The first group of that type (created on demand)."""
        for group in self.groups:
            if group.type == kind:
                return group
        if not create:
            return None
        group = StatGroup(kind)
        self.groups.append(group)
        return group

    def add_group(self, kind: str, *, min: float | None = None, max: float | None = None) -> StatGroup:
        """Append a new group (``count`` and weighted groups usually come in several)."""
        group = StatGroup(kind, [], min, max)
        self.groups.append(group)
        return group

    def add_stat(self, stat_id: str, min: float | None = None, max: float | None = None, *,
                 enabled: bool = True, group: str | StatGroup = "and", **kw) -> StatFilter:
        target = group if isinstance(group, StatGroup) else self.group(group)
        return target.add(stat_id, min, max, enabled=enabled, **kw)

    def add_weighted(self, weights: Mapping[str, float], *, min: float | None = None,
                     max: float | None = None, kind: str = "weight2") -> StatGroup:
        """Weighted-sum group: ``sum(roll * weight) >= min``."""
        group = self.add_group(kind, min=min, max=max)
        for stat_id, weight in weights.items():
            group.add(stat_id, weight=weight)
        return group

    def add_count(self, stat_ids: Iterable[str | StatFilter], *, min: int | None = 1,
                  max: int | None = None) -> StatGroup:
        """Count group: at least ``min`` (at most ``max``) of the rows must match."""
        group = self.add_group("count", min=min, max=max)
        for item in stat_ids:
            group.filters.append(item if isinstance(item, StatFilter) else StatFilter(item))
        return group

    def stat_filters(self) -> list[StatFilter]:
        return [f for g in self.groups for f in g.filters]

    def find_stat(self, stat_id: str) -> StatFilter | None:
        return next((f for f in self.stat_filters() if f.id == stat_id), None)

    # ---- other filters
    def set_filter(self, filter_id: str, value: FilterValue | None) -> None:
        if value is None:
            self.filters.pop(filter_id, None)
        else:
            self.filters[filter_id] = value

    def set_range(self, filter_id: str, min: float | None = None, max: float | None = None, *,
                  enabled: bool = True) -> FilterValue:
        """Numeric filter: ``ilvl quality pdps edps dps ar ev es ward block spirit rune_sockets
        gem_level map_tier lvl str dex int`` ... (ids of :data:`FILTER_GROUPS`)."""
        value = FilterValue(min, max, enabled=enabled)
        self.filters[filter_id] = value
        return value

    def set_option(self, filter_id: str, option: Any, *, enabled: bool = True) -> FilterValue | None:
        """Option filter: ``category rarity corrupted identified mirrored fractured_item sale_type
        collapse`` ... Booleans become "true"/"false"; ``None`` removes the filter (= Any)."""
        if option is None:
            self.filters.pop(filter_id, None)
            return None
        value = FilterValue(option=_option(option), enabled=enabled)
        self.filters[filter_id] = value
        return value

    def set_price(self, currency: str | None = None, min: float | None = None, max: float | None = None, *,
                  enabled: bool = True) -> FilterValue | None:
        """Buyout price limits. ``currency`` None = "exalted orb equivalent"; otherwise a price option
        id (``exalted``, ``divine``, ``chaos``, ``exalted_divine`` ...)."""
        if currency is None and min is None and max is None:
            self.filters.pop("price", None)
            return None
        value = FilterValue(min, max, option=currency, enabled=enabled)
        self.filters["price"] = value
        return value

    def set_listed(self, option: str | None) -> None:
        """Listing age: a key of :data:`LISTED_OPTIONS` or None for any time."""
        if option is not None and option not in LISTED_OPTIONS:
            raise ValueError(f"unknown listing age {option!r}; expected one of {tuple(LISTED_OPTIONS)}")
        self.set_option("indexed", option)

    def set_status(self, status: str) -> None:
        if status not in STATUS_OPTIONS:
            raise ValueError(f"unknown status {status!r}; expected one of {tuple(STATUS_OPTIONS)}")
        self.status = status

    def set_account(self, account: str | None) -> None:
        if account:
            self.filters["account"] = FilterValue(input=account)
        else:
            self.filters.pop("account", None)

    # ---- serialisation
    def to_payload(self, *, include_disabled: bool = False) -> dict:
        """The JSON body for ``POST /api/trade2/search/poe2/<league>``.

        Disabled rows are left out by default (they only add to the query's complexity);
        ``include_disabled=True`` keeps them with ``"disabled": true`` the way the trade site does,
        which is what :meth:`url` uses so unticked rows survive a round trip through the browser.
        """
        query: dict[str, Any] = {"status": {"option": self.status}}
        if self.name:
            query["name"] = {"option": self.name, "discriminator": self.disc} if self.disc else self.name
        if self.type:
            query["type"] = ({"option": self.type, "discriminator": self.disc}
                             if self.disc and not self.name else self.type)
        if self.term:
            query["term"] = self.term
        groups = [p for g in self.groups if (p := g.to_payload(include_disabled)) is not None]
        query["stats"] = groups or [{"type": "and", "filters": []}]
        filters: dict[str, Any] = {}
        for filter_id, value in self.filters.items():
            if value.empty or (not value.enabled and not include_disabled):
                continue
            group_id = self.filter_groups.get(filter_id) or FILTER_GROUPS.get(filter_id) or "misc_filters"
            payload = value.to_payload()
            if not value.enabled:
                payload["disabled"] = True
            filters.setdefault(group_id, {"filters": {}})["filters"][filter_id] = payload
        if filters:
            query["filters"] = filters
        return {"query": query, "sort": dict(self.sort)}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], league: str = DEFAULT_LEAGUE) -> "TradeQuery":
        """Rebuild a query from an API payload / the ``q`` JSON of a trade URL (unknown keys ignored)."""
        return cls._from(payload, league, StatFilter.from_payload)

    @classmethod
    def _from(cls, payload: Mapping[str, Any], league: str, factory) -> "TradeQuery":
        query = payload.get("query", payload) or {}
        out = cls(league=league)
        for attr in ("name", "type"):
            raw = query.get(attr)
            if isinstance(raw, Mapping):
                setattr(out, attr, raw.get("option"))
                out.disc = raw.get("discriminator") or out.disc
            elif raw:
                setattr(out, attr, str(raw))
        out.term = query.get("term") or None
        status = (query.get("status") or {}).get("option")
        if status in STATUS_OPTIONS:
            out.status = status
        out.groups = [StatGroup.from_payload(g, factory) for g in query.get("stats") or []
                      if isinstance(g, Mapping)]
        for group_id, group in (query.get("filters") or {}).items():
            for filter_id, raw in ((group or {}).get("filters") or {}).items():
                if not isinstance(raw, Mapping):
                    continue
                out.filters[filter_id] = FilterValue(raw.get("min"), raw.get("max"), raw.get("option"),
                                                     raw.get("input"), not raw.get("disabled", False))
                out.filter_groups[filter_id] = group_id
        sort = payload.get("sort")
        if isinstance(sort, Mapping) and sort:
            out.sort = {str(k): str(v) for k, v in sort.items()}
        return out

    def to_dict(self) -> dict:
        """JSON-safe form that also keeps display text and item rolls (for history / saved searches)."""
        payload = self.to_payload(include_disabled=True)
        payload["query"]["stats"] = [
            {**(g.to_payload(True) or {"type": g.type, "filters": []}), "filters": [f.to_dict() for f in g.filters]}
            for g in self.groups]
        return {"version": 1, "league": self.league, "payload": payload}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TradeQuery":
        return cls._from(raw.get("payload") or {}, raw.get("league") or DEFAULT_LEAGUE, StatFilter.from_dict)

    def copy(self) -> "TradeQuery":
        return copy.deepcopy(self)

    def url(self) -> str:
        """Shareable trade-site URL carrying the whole query (``?q=<json>``)."""
        return query_url(self.league, self.to_payload(include_disabled=True))

    def describe(self) -> str:
        """Short human summary ("Rare Ring, 3 stats, <= 50 exalted")."""
        parts = [self.name or self.type or self.term
                 or (self.filters["category"].option if "category" in self.filters else "Any item")]
        active = [f for g in self.groups if g.enabled for f in g.filters if f.enabled]
        if active:
            parts.append(f"{len(active)} stat{'s' if len(active) != 1 else ''}")
        price = self.filters.get("price")
        if price and price.enabled and (price.min is not None or price.max is not None):
            bound = f"{_num(price.min) if price.min is not None else ''}-{_num(price.max) if price.max is not None else ''}"
            parts.append(f"{bound.strip('-') if price.min is None or price.max is None else bound} "
                         f"{price.option or 'exalted eq.'}")
        return ", ".join(str(p) for p in parts)


# ---- simplification (complexity errors) -----------------------------------------------------------

def payload_complexity_hint(payload: Mapping[str, Any]) -> int:
    """Rough local size of a query (stat rows + groups + filters). The server's own number is returned
    as ``SearchResult.complexity``; this is only for ordering simplification steps and for tests."""
    query = payload.get("query", payload)
    groups = query.get("stats") or []
    rows = sum(len(g.get("filters") or []) for g in groups)
    filters = sum(len((g or {}).get("filters") or {}) for g in (query.get("filters") or {}).values())
    return rows + len(groups) + filters


_SIMPLIFY_KEEP = {2: 4, 3: 2}       # level -> stat rows kept in "and" groups


def simplify_payload(payload: Mapping[str, Any], level: int = 1) -> tuple[dict, list[str]]:
    """A simpler copy of ``payload`` for retrying after "Query is too complex".

    * level 1: disabled rows/groups removed; ``count`` / ``weight`` / ``weight2`` / ``if`` groups dropped
    * level 2: additionally only the first four stat rows are kept (the builder orders by importance)
    * level 3: only the first two stat rows; ``not`` groups, requirement and equipment filters dropped

    Returns ``(payload, dropped)`` where ``dropped`` lists what was removed in readable form (stat ids,
    ``"group:weight2"``, ``"filter:pdps"``). The original is not modified.
    """
    out = copy.deepcopy(dict(payload))
    query = out.get("query", out)
    dropped: list[str] = []
    groups = []
    for group in query.get("stats") or []:
        kind = group.get("type", "and")
        if group.get("disabled"):
            continue
        rows = [f for f in group.get("filters") or [] if not f.get("disabled")]
        if kind not in ("and", "not") or (kind == "not" and level >= 3):
            dropped.append(f"group:{kind}")
            continue
        groups.append({**group, "filters": rows})
    keep = _SIMPLIFY_KEEP.get(level)
    if level > 3:
        keep = 1
    if keep is not None:
        budget = keep
        for group in groups:
            if group.get("type", "and") != "and":
                continue
            kept, extra = group["filters"][:budget], group["filters"][budget:]
            budget -= len(kept)
            dropped.extend(str(f.get("id")) for f in extra)
            group["filters"] = kept
    groups = [g for g in groups if g["filters"] or g.get("type", "and") == "and"]
    query["stats"] = groups or [{"type": "and", "filters": []}]
    filters = query.get("filters") or {}
    for group_id in list(filters):
        rows = {k: v for k, v in (filters[group_id].get("filters") or {}).items()
                if not (isinstance(v, Mapping) and v.get("disabled"))}
        if level >= 3 and group_id in ("req_filters", "equipment_filters"):
            dropped.extend(f"filter:{k}" for k in rows)
            rows = {}
        if rows:
            filters[group_id] = {"filters": rows}
        else:
            del filters[group_id]
    if not filters:
        query.pop("filters", None)
    return out, dropped


# ---- building a query from a parsed item -----------------------------------------------------------

_DEFAULT_ON_KINDS = ("explicit", "fractured", "desecrated", "crafted")


def build_query(item: Any, data: TradeData, league: str | None = None, *, relax: float = 0.9,
                exact_base: bool | None = None, use_pseudo: bool = True, status: str = "available",
                stats: ItemStats | None = None) -> TradeQuery:
    """Derive an editable :class:`TradeQuery` from a ``core.item.ParsedItem``.

    Defaults (everything stays editable; rows that are not searched by default are present but disabled
    so the UI can offer them):

    * Unique: name + base, rarity ``unique``; all stat rows disabled.
    * Rare / magic / normal: item category from the class (or the exact base when ``exact_base`` is
      true; default true only for normal items), rarity ``nonunique``.
    * Explicit-type modifiers enabled with ``min = relaxed_bound(roll, relax)``; implicit, enchant,
      rune and skill rows disabled.
    * ``use_pseudo``: life, mana, attribute, elemental and chaos resistance rows are replaced by their
      pseudo totals (the individual rows stay in the query, disabled).
    * Weapons get ``pdps`` / ``edps`` rows, armour ``ar`` / ``ev`` / ``es`` (normalised to 20 % quality
      like the trade site does), both relaxed; corrupted / mirrored / unidentified items search for the same
      state; rune sockets, item level and quality are added disabled.
    * Gems: gem level (min) and the name; waystones: tier; stackables: exact type.
    """
    league = league or data.default_league()
    query = TradeQuery(league=league, status=status, filter_groups=data.filter_groups())
    stats = stats if stats is not None else map_item(item, data)
    rarity = getattr(item, "rarity", None) or ""
    category = getattr(item, "category", None)
    base = getattr(item, "base_type", None)
    if base and not getattr(item, "base_type_resolved", True):
        resolver = getattr(item, "resolve_base_type", None)
        resolved = resolver(data.items.base_names()) if callable(resolver) else None
        base = resolved if isinstance(resolved, str) and resolved else base
    known_base = data.items.is_base(base)
    is_unique = rarity == "Unique"

    if is_unique:
        name = getattr(item, "name", None)
        if name:
            query.name = name
            entry = data.items.unique(name, base)
            query.type = entry.type if entry else base
        elif base:
            query.type = base
        query.set_option("rarity", "unique")
    elif category in ("gem", "currency", "socketable", "fragment", "logbook", "trial") or rarity in ("Gem", "Currency"):
        query.type = base or getattr(item, "name", None)
        level = getattr(item, "gem_level", None)
        if query.type and level and query.type.lower().startswith("uncut "):
            # the trade site lists each uncut gem level as its own base: "Uncut Skill Gem (Level 19)"
            levelled = f"{query.type} (Level {level})"
            if data.items.is_base(levelled):
                query.type = levelled
    else:
        if exact_base is None:
            exact_base = rarity == "Normal"
        option = CLASS_CATEGORY.get(getattr(item, "item_class", None) or "")
        if (exact_base or option is None) and base and (known_base or option is None):
            query.type = base
        elif option:
            query.set_option("category", option)
        if base and not query.type:
            query.filters["category"].enabled = True
        if rarity in _RARITY_OPTION:
            query.set_option("rarity", "nonunique")

    flags = getattr(item, "flags", None)
    if getattr(flags, "corrupted", False):
        query.set_option("corrupted", True)
    if getattr(flags, "mirrored", False):
        query.set_option("mirrored", True)
    if getattr(flags, "unidentified", False):
        query.set_option("identified", False)
    if getattr(flags, "sanctified", False):
        query.set_option("sanctified", True)

    ilvl = getattr(item, "item_level", None)
    if ilvl and category not in ("gem", "currency"):
        query.set_range("ilvl", min=ilvl, enabled=False)
    quality = getattr(item, "quality", None)
    if quality:
        query.set_range("quality", min=quality, enabled=False)
    sockets = len(getattr(item, "sockets", None) or [])
    if sockets and category != "gem":
        query.set_range("rune_sockets", min=sockets, enabled=False)
    if category == "gem" and getattr(item, "gem_level", None) and not (query.type or "").lower().startswith("uncut "):
        query.set_range("gem_level", min=item.gem_level)
        if sockets:
            query.set_range("gem_sockets", min=sockets, enabled=False)
    if category == "waystone" and getattr(item, "waystone_tier", None):
        query.set_range("map_tier", min=item.waystone_tier, max=item.waystone_tier)

    quality_scale = 1.0
    if quality is not None and 0 <= quality < 20:
        quality_scale = 1.2 / (1.0 + quality / 100.0)
    elif quality is None:
        quality_scale = 1.2
    if category == "weapon":
        for filter_id, attr in (("pdps", "pdps"), ("edps", "edps")):
            value = getattr(item, attr, None)
            if value:
                scaled = value * (quality_scale if filter_id == "pdps" else 1.0)
                query.set_range(filter_id, min=relaxed_bound(float(round(scaled)), relax))
    elif category in ("armour", "offhand"):
        for filter_id, attr in (("ar", "armour"), ("ev", "evasion"), ("es", "energy_shield")):
            value = getattr(item, attr, None)
            if value:
                query.set_range(filter_id, min=relaxed_bound(float(round(value * quality_scale)), relax))

    replaced: set[str] = set()
    group = query.group("and")
    if use_pseudo and not is_unique:
        for pseudo in stats.pseudo:
            if not pseudo.default or pseudo.value <= 0:
                continue
            group.add(pseudo.id, min=relaxed_bound(pseudo.value, relax), text=pseudo.text, value=pseudo.value,
                      kind="pseudo")
            replaced.update(pseudo.sources)
    for mapped in stats.matched:
        enabled = (mapped.kind in _DEFAULT_ON_KINDS and not is_unique and mapped.id not in replaced
                   and mapped.value is not None)
        flt = StatFilter(mapped.id, enabled=enabled, text=mapped.text, value=mapped.value, kind=mapped.kind)
        if mapped.value is not None:
            bound = relaxed_bound(mapped.value, relax)
            if mapped.value >= 0:
                flt.min = bound
            else:
                flt.max = bound
        elif mapped.kind in _DEFAULT_ON_KINDS and not is_unique:
            flt.enabled = True               # stats without a number ("Monsters are Armoured")
        group.filters.append(flt)
    return query


# --------------------------------------------------------------------------------------------------
# URLs
# --------------------------------------------------------------------------------------------------

def _league_path(league: str) -> str:
    return urllib.parse.quote(league or DEFAULT_LEAGUE, safe="")


def search_url(league: str, search_id: str | None = None) -> str:
    """``https://www.pathofexile.com/trade2/search/poe2/<league>[/<id>]``."""
    url = f"{SITE_BASE}/search/{REALM}/{_league_path(league)}"
    return f"{url}/{urllib.parse.quote(search_id, safe='')}" if search_id else url


def query_url(league: str, payload: Mapping[str, Any]) -> str:
    """Trade-site URL that carries the query itself: ``.../search/poe2/<league>?q=<url-encoded JSON>``."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return f"{search_url(league)}?q={urllib.parse.quote(text, safe='')}"


def exchange_url(league: str, exchange_id: str | None = None) -> str:
    """``https://www.pathofexile.com/trade2/exchange/poe2/<league>[/<id>]``."""
    url = f"{SITE_BASE}/exchange/{REALM}/{_league_path(league)}"
    return f"{url}/{urllib.parse.quote(exchange_id, safe='')}" if exchange_id else url


@dataclass
class TradeLink:
    """A parsed trade-site URL."""
    kind: str                        #: "search" | "exchange"
    league: str
    id: Optional[str] = None         #: server-side search id, when the URL has one
    payload: Optional[dict] = None   #: query JSON from ``?q=``, when present
    realm: str = REALM
    url: str = ""

    def query(self) -> TradeQuery | None:
        return TradeQuery.from_payload(self.payload, self.league) if self.payload and self.kind == "search" else None


_TRADE_PATH_RE = re.compile(r"^/(?:api/)?(trade2?)/(search|exchange)/(.+)$")


def parse_trade_url(url: str) -> TradeLink | None:
    """Understand a pathofexile.com trade link (PoE2 ``/trade2/...`` and the older ``/trade/...`` form).

    Returns None for anything that is not a trade search / exchange URL.
    """
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except (ValueError, AttributeError):
        return None
    if parts.scheme not in ("http", "https") or not (parts.hostname or "").endswith("pathofexile.com"):
        return None
    match = _TRADE_PATH_RE.match(parts.path.rstrip("/"))
    if not match:
        return None
    site, kind, rest = match.groups()
    segments = [urllib.parse.unquote(s) for s in rest.split("/") if s]
    realm = "pc"
    if site == "trade2":
        realm = REALM
        if segments and segments[0] == REALM:
            segments = segments[1:]
    if not segments:
        return None
    payload = None
    raw = urllib.parse.parse_qs(parts.query).get("q")
    if raw:
        try:
            parsed = json.loads(raw[0])
            payload = parsed if isinstance(parsed, dict) else None
        except ValueError:
            payload = None
    return TradeLink(kind, segments[0], segments[1] if len(segments) > 1 else None, payload, realm, url.strip())


# --------------------------------------------------------------------------------------------------
# Listings
# --------------------------------------------------------------------------------------------------

_MARKUP_RE = re.compile(r"\[([^\[\]|]*)(?:\|([^\[\]]*))?\]")


def strip_markup(text: str) -> str:
    """``"+24% to [Resistances|Fire Resistance]"`` -> ``"+24% to Fire Resistance"`` (``[Attack]`` -> ``Attack``)."""
    return _MARKUP_RE.sub(lambda m: m.group(2) if m.group(2) is not None else m.group(1), text or "")


def _parse_time(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class Price:
    amount: float
    currency: str                    #: exchange id ("exalted", "divine")
    type: str = "~b/o"               #: "~b/o" buyout or "~price" fixed
    normalized: Optional[float] = None       #: value in the converter's reference currency
    reference: Optional[str] = None          #: the reference currency of ``normalized``

    def text(self) -> str:
        return f"{_num(float(self.amount)):g} {self.currency}" if isinstance(self.amount, (int, float)) \
            else f"{self.amount} {self.currency}"


@dataclass
class ListedItem:
    """Summary of the item of a listing (enough for a comparable-item preview)."""
    id: str = ""
    name: str = ""
    type_line: str = ""
    base_type: str = ""
    rarity: str = ""
    ilvl: Optional[int] = None
    identified: bool = True
    corrupted: bool = False
    icon: Optional[str] = None
    league: str = ""
    stack_size: Optional[int] = None
    note: Optional[str] = None
    properties: list[tuple[str, str]] = field(default_factory=list)     #: (name, value text)
    requirements: list[tuple[str, str]] = field(default_factory=list)
    sockets: int = 0
    mods: dict[str, list[str]] = field(default_factory=dict)   #: kind -> lines (implicit explicit rune enchant fractured desecrated crafted ...)
    stat_ids: dict[str, list[str]] = field(default_factory=dict)   #: kind -> trade stat ids, when the API reports them

    @property
    def display_name(self) -> str:
        return f"{self.name} {self.type_line}".strip() if self.name else self.type_line

    def lines(self, *kinds: str) -> list[str]:
        """Modifier lines of the given kinds (all kinds when none given), display order."""
        order = kinds or ("enchant", "rune", "implicit", "fractured", "explicit", "desecrated", "crafted")
        seen = [k for k in order if k in self.mods] + ([k for k in self.mods if k not in order] if not kinds else [])
        return [line for kind in seen for line in self.mods[kind]]

    def prop(self, name: str) -> str | None:
        return next((v for n, v in self.properties if n.lower() == name.lower()), None)


@dataclass
class Listing:
    id: str
    price: Optional[Price]
    account: str = ""
    character: Optional[str] = None      #: last character name, for whispers (in-person listings only)
    online: Optional[bool] = None        #: None = not reported (instant-buyout listings)
    status: Optional[str] = None         #: seller presence when online: "online" | "afk" | "dnd" ...
    online_league: Optional[str] = None  #: league the seller is online in, when reported
    indexed: Optional[str] = None        #: ISO time the listing was indexed
    indexed_at: Optional[float] = None   #: the same as epoch seconds
    whisper: Optional[str] = None        #: ready-made whisper from the API, when present
    whisper_token: Optional[str] = None
    method: Optional[str] = None         #: "psapi" ...
    stash: Optional[dict] = None         #: {"name", "x", "y"}
    fee: Optional[int] = None            #: gold fee of an instant buyout
    instant: bool = False                #: can be bought without the seller (merchant tab / async trade)
    item: ListedItem = field(default_factory=ListedItem)
    raw: dict = field(default_factory=dict, repr=False)

    def age(self, now: float | None = None) -> float | None:
        """Seconds since the listing was indexed."""
        if self.indexed_at is None:
            return None
        return max(0.0, (time.time() if now is None else now) - self.indexed_at)

    def age_text(self, now: float | None = None) -> str:
        age = self.age(now)
        return _age_text(age) if age is not None else "unknown"


def _prop_rows(raw: Any) -> list[tuple[str, str]]:
    rows = []
    for prop in raw or []:
        if not isinstance(prop, Mapping):
            continue
        values = ", ".join(str(v[0]) for v in prop.get("values") or [] if isinstance(v, (list, tuple)) and v)
        rows.append((strip_markup(str(prop.get("name", ""))), strip_markup(values)))
    return rows


def _mod_lines(raw: Any) -> list[str]:
    lines = []
    for mod in raw or []:
        if isinstance(mod, str):
            text = mod
        elif isinstance(mod, Mapping):
            text = mod.get("description") or mod.get("text") or ""
        else:
            continue
        lines.extend(strip_markup(part) for part in str(text).split("\n") if part)
    return lines


def _presence(account: Mapping[str, Any]) -> tuple[Optional[bool], Optional[str], Optional[str]]:
    """(online, status, league) from an ``account`` object.

    Observed shapes (2026-11-29): ``"online": null`` for instant-buyout / offline sellers and
    ``"online": {"league": "Standard", "status": "afk"}`` for in-person sellers; ``status`` is absent
    when the seller is simply online. A bare boolean is accepted too.
    """
    online = account.get("online") if isinstance(account, Mapping) else None
    if online is None:
        return None, None, None
    if isinstance(online, Mapping):
        return True, str(online.get("status") or "online"), online.get("league")
    return bool(online), ("online" if online else None), None


def parse_listing(raw: Mapping[str, Any], converter: Any = None) -> Listing:
    """Turn one entry of a fetch answer into a :class:`Listing`. Tolerant of missing keys; modifier
    arrays may be plain strings (older shape) or objects with ``description`` (shape seen 2026-11)."""
    listing = raw.get("listing") or {}
    item = raw.get("item") or {}
    account = listing.get("account") or {}
    price_raw = listing.get("price")
    price = None
    if isinstance(price_raw, Mapping) and price_raw.get("amount") is not None and price_raw.get("currency"):
        price = Price(price_raw["amount"], str(price_raw["currency"]), str(price_raw.get("type") or "~b/o"))
        _normalise(price, converter)
    online, status, online_league = _presence(account)
    mods: dict[str, list[str]] = {}
    for key, value in item.items():
        if key.endswith("Mods") and isinstance(value, list):
            lines = _mod_lines(value)
            if lines:
                mods[key[:-4].lower()] = lines
    skills = [strip_markup(str(s.get("values", [[""]])[0][0] if s.get("values") else s.get("name", "")))
              for s in item.get("grantedSkills") or [] if isinstance(s, Mapping)]
    if skills:
        mods["skill"] = [f"Grants Skill: {s}" for s in skills if s]
    hashes = ((item.get("extended") or {}).get("hashes") or {})
    stat_ids = {kind: [h[0] for h in rows if isinstance(h, (list, tuple)) and h]
                for kind, rows in hashes.items() if isinstance(rows, list)}
    indexed = listing.get("indexed")
    listed = ListedItem(
        id=str(item.get("id") or raw.get("id") or ""), name=strip_markup(item.get("name") or ""),
        type_line=strip_markup(item.get("typeLine") or ""),
        base_type=strip_markup(item.get("baseType") or item.get("typeLine") or ""),
        rarity=str(item.get("rarity") or item.get("frameTypeId") or ""), ilvl=item.get("ilvl"),
        identified=bool(item.get("identified", True)), corrupted=bool(item.get("corrupted", False)),
        icon=item.get("icon"), league=str(item.get("league") or ""), stack_size=item.get("stackSize"),
        note=item.get("note"), properties=_prop_rows(item.get("properties")),
        requirements=_prop_rows(item.get("requirements")), sockets=len(item.get("sockets") or []),
        mods=mods, stat_ids=stat_ids)
    return Listing(
        id=str(raw.get("id") or listed.id), price=price, account=str(account.get("name") or ""),
        character=account.get("lastCharacterName"),
        online=online, status=status, online_league=online_league,
        indexed=indexed, indexed_at=_parse_time(indexed),
        whisper=listing.get("whisper"), whisper_token=listing.get("whisper_token"),
        method=listing.get("method"), stash=listing.get("stash") if isinstance(listing.get("stash"), dict) else None,
        fee=listing.get("fee"), instant=listing.get("fee") is not None or bool(listing.get("hideout_token")),
        item=listed, raw=dict(raw))


def _convert(converter: Any, amount: float, currency: str) -> float | None:
    if converter is None:
        return None
    func = getattr(converter, "convert", converter)
    try:
        value = func(amount, currency)
    except Exception:
        return None
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None


def _normalise(price: Price, converter: Any) -> None:
    if converter is None or not isinstance(price.amount, (int, float)):
        return
    price.normalized = _convert(converter, float(price.amount), price.currency)
    price.reference = getattr(converter, "reference", None) if price.normalized is not None else None


class StaticRates:
    """Minimal price converter from a fixed table: ``StaticRates({"divine": 400, "chaos": 12}, "exalted")``
    values every currency in ``reference`` units. The economy module supplies a live one with the same
    shape: ``convert(amount, currency_id) -> float | None`` and a ``reference`` attribute."""

    def __init__(self, rates: Mapping[str, float], reference: str = "exalted"):
        self.reference = reference
        self.rates = {str(k): float(v) for k, v in rates.items()}
        self.rates.setdefault(reference, 1.0)

    def convert(self, amount: float, currency: str) -> float | None:
        rate = self.rates.get(currency)
        return None if rate is None else amount * rate

    __call__ = convert


# ---- price statistics -----------------------------------------------------------------------------

@dataclass
class PriceCluster:
    low: float
    high: float
    count: int
    median: float


@dataclass
class PriceStats:
    """Statistics over the priced listings of a result, in ``currency`` units."""
    currency: Optional[str] = None   #: reference currency of every number below; None when nothing is priced
    count: int = 0                   #: listings that entered the statistics
    unpriced: int = 0                #: listings without a usable price (or not convertible)
    min: Optional[float] = None
    max: Optional[float] = None
    mean: Optional[float] = None
    median: Optional[float] = None
    trimmed_mean: Optional[float] = None      #: mean after cutting ``trim`` of each tail
    suggested: Optional[float] = None         #: recommended price, see :func:`price_stats`
    clusters: list[PriceCluster] = field(default_factory=list)
    mixed: bool = False              #: several currencies without a converter: only the most common one counted
    by_currency: dict[str, int] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return self.count == 0


def price_stats(listings: Iterable[Listing], converter: Any = None, *, trim: float = 0.1,
                cluster_ratio: float = 1.5, collapse_accounts: bool = True) -> PriceStats:
    """Price statistics and a suggested price for a list of listings.

    * With a ``converter`` (or listings already normalised) all prices are compared in the reference
      currency. Without one only the most common listing currency is used and ``mixed`` is set when
      others were ignored.
    * ``collapse_accounts`` keeps the cheapest listing per account so one seller cannot dominate.
    * Clusters: sorted prices are split wherever the next price is more than ``cluster_ratio`` times
      the previous one.
    * ``suggested`` is the median of the cheapest cluster that holds at least ``max(2, 20 %)`` of the
      listings, which skips lone bait prices at the bottom; with fewer than three prices, or no such
      cluster, it is the overall median.
    """
    out = PriceStats()
    rows: list[tuple[float, str, str]] = []          # value, currency label, account
    priced: list[Listing] = []
    for listing in listings:
        price = listing.price
        if price is None or not isinstance(price.amount, (int, float)) or price.amount <= 0:
            out.unpriced += 1
            continue
        out.by_currency[price.currency] = out.by_currency.get(price.currency, 0) + 1
        priced.append(listing)
    reference = getattr(converter, "reference", None) if converter is not None else None
    if converter is None and priced and all(l.price.normalized is not None for l in priced):
        refs = {l.price.reference for l in priced}
        reference = refs.pop() if len(refs) == 1 else None
        for l in priced:
            rows.append((l.price.normalized, reference or "", l.account))
    elif converter is not None:
        for l in priced:
            value = _convert(converter, float(l.price.amount), l.price.currency)
            if value is None or value <= 0:
                out.unpriced += 1
            else:
                rows.append((value, reference or "", l.account))
    elif priced:
        reference = max(out.by_currency, key=lambda c: (out.by_currency[c], c == "exalted"))
        out.mixed = len(out.by_currency) > 1
        for l in priced:
            if l.price.currency == reference:
                rows.append((float(l.price.amount), reference, l.account))
            else:
                out.unpriced += 1
    if collapse_accounts:
        cheapest: dict[str, tuple[float, str, str]] = {}
        anonymous = []
        for row in rows:
            if not row[2]:
                anonymous.append(row)
            elif row[2] not in cheapest or row[0] < cheapest[row[2]][0]:
                cheapest[row[2]] = row
        rows = list(cheapest.values()) + anonymous
    values = sorted(r[0] for r in rows)
    if not values:
        return out
    out.currency = reference
    out.count = len(values)
    out.min, out.max = values[0], values[-1]
    out.mean = statistics.fmean(values)
    out.median = statistics.median(values)
    cut = int(len(values) * max(0.0, min(trim, 0.49)))
    core = values[cut:len(values) - cut] or values
    out.trimmed_mean = statistics.fmean(core)
    cluster: list[float] = [values[0]]
    groups: list[list[float]] = []
    for value in values[1:]:
        if value > cluster[-1] * cluster_ratio:
            groups.append(cluster)
            cluster = [value]
        else:
            cluster.append(value)
    groups.append(cluster)
    out.clusters = [PriceCluster(g[0], g[-1], len(g), statistics.median(g)) for g in groups]
    out.suggested = out.median
    if len(values) >= 3:
        need = max(2, math.ceil(len(values) * 0.2))
        for found in out.clusters:
            if found.count >= need:
                out.suggested = found.median
                break
    return out


# ---- search result ----------------------------------------------------------------------------------

@dataclass
class SearchResult:
    """Answer of :meth:`TradeClient.search`."""
    league: str
    id: Optional[str]                    #: server-side search id (valid for fetches and for the URL)
    total: int                           #: matches on the server (ids are capped at 100)
    ids: list[str] = field(default_factory=list)          #: result ids in sort order
    listings: list[Listing] = field(default_factory=list)  #: fetched so far, in order
    payload: dict = field(default_factory=dict)            #: the payload that was actually searched
    complexity: Optional[int] = None     #: the server's complexity score of the query
    inexact: bool = False                #: server flag: results are approximate
    simplified: bool = False             #: the query had to be simplified after a complexity error
    dropped: list[str] = field(default_factory=list)      #: what simplification removed
    fetched_at: float = 0.0              #: when the server answered the search (epoch)
    stale: bool = False                  #: an older cached answer shown because the refresh failed
    source: str = "network"              #: network | cache | fixture
    error: Optional[TradeError] = None   #: why the refresh / a later fetch failed, when it did
    converter: Any = field(default=None, repr=False)

    @property
    def url(self) -> str:
        """Trade-site URL of this search (by id when the server gave one, else carrying the query)."""
        return search_url(self.league, self.id) if self.id else query_url(self.league, self.payload)

    @property
    def query_url(self) -> str:
        """URL that carries the query JSON (does not depend on the server-side id staying alive)."""
        return query_url(self.league, self.payload)

    @property
    def empty(self) -> bool:
        return self.total == 0 and not self.ids

    @property
    def remaining(self) -> list[str]:
        """Ids not fetched yet."""
        have = {l.id for l in self.listings}
        return [i for i in self.ids if i not in have]

    @property
    def has_more(self) -> bool:
        return bool(self.remaining)

    def stats(self, converter: Any = None, **kw) -> PriceStats:
        return price_stats(self.listings, converter or self.converter, **kw)

    def age_text(self) -> str:
        return _age_text(time.time() - self.fetched_at) if self.fetched_at else "unknown"


# ---- exchange ---------------------------------------------------------------------------------------

@dataclass
class ExchangeOffer:
    """One bulk offer: the seller gives ``get_amount`` of ``get_currency`` per ``pay_amount`` of ``pay_currency``."""
    id: str
    account: str
    character: Optional[str]
    online: Optional[bool]
    pay_currency: str                #: what you pay (the query's "have")
    pay_amount: float
    get_currency: str                #: what you receive (the query's "want")
    get_amount: float
    stock: Optional[int] = None      #: how much of ``get_currency`` the seller holds
    indexed: Optional[str] = None
    indexed_at: Optional[float] = None
    whisper: Optional[str] = None    #: whisper template of the API ("{0}" / "{1}" amounts), when present
    status: Optional[str] = None     #: "online" | "afk" ... when the seller is online
    get_whisper: Optional[str] = None    #: API fragment for the received side, e.g. "{0} Divine Orb"
    pay_whisper: Optional[str] = None    #: API fragment for the paid side, e.g. "{0} Exalted Orb"
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def ratio(self) -> float | None:
        """Price of one unit of ``get_currency`` in ``pay_currency``."""
        return self.pay_amount / self.get_amount if self.get_amount else None

    def age_text(self, now: float | None = None) -> str:
        if self.indexed_at is None:
            return "unknown"
        return _age_text((time.time() if now is None else now) - self.indexed_at)


@dataclass
class ExchangeResult:
    league: str
    id: Optional[str]
    total: int
    have: list[str]
    want: list[str]
    offers: list[ExchangeOffer] = field(default_factory=list)
    payload: dict = field(default_factory=dict)
    fetched_at: float = 0.0
    stale: bool = False
    source: str = "network"
    error: Optional[TradeError] = None

    @property
    def url(self) -> str:
        return exchange_url(self.league, self.id)

    @property
    def empty(self) -> bool:
        return not self.offers

    def best(self) -> ExchangeOffer | None:
        """Cheapest offer per unit received."""
        rated = [o for o in self.offers if o.ratio is not None]
        return min(rated, key=lambda o: o.ratio) if rated else None

    def median_ratio(self, top: int | None = 10) -> float | None:
        """Median price per unit over the first ``top`` offers (they arrive cheapest first)."""
        ratios = [o.ratio for o in (self.offers[:top] if top else self.offers) if o.ratio is not None]
        return statistics.median(ratios) if ratios else None

    def age_text(self) -> str:
        return _age_text(time.time() - self.fetched_at) if self.fetched_at else "unknown"


def _parse_exchange(raw: Any) -> list[ExchangeOffer]:
    entries = list(raw.values()) if isinstance(raw, Mapping) else list(raw or [])
    out: list[ExchangeOffer] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        listing = entry.get("listing") or {}
        account = listing.get("account") or {}
        online, status, _league = _presence(account)
        for index, offer in enumerate(listing.get("offers") or []):
            pay, get = offer.get("exchange") or {}, offer.get("item") or {}
            try:
                pay_amount, get_amount = float(pay.get("amount")), float(get.get("amount"))
            except (TypeError, ValueError):
                continue
            out.append(ExchangeOffer(
                id=str(get.get("id") or f"{entry.get('id', '')}:{index}"), account=str(account.get("name") or ""),
                character=account.get("lastCharacterName"), online=online,
                pay_currency=str(pay.get("currency") or ""), pay_amount=pay_amount,
                get_currency=str(get.get("currency") or ""), get_amount=get_amount, stock=get.get("stock"),
                indexed=listing.get("indexed"), indexed_at=_parse_time(listing.get("indexed")),
                whisper=listing.get("whisper"), status=status, get_whisper=get.get("whisper"),
                pay_whisper=pay.get("whisper"), raw=dict(entry)))
    return out


# --------------------------------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------------------------------

class TradeClient:
    """Search, fetch and bulk exchange against the official trade API.

    ``client``     a ``core.net.Client`` (default: the shared one).
    ``converter``  optional price converter: ``convert(amount, currency_id) -> float | None`` (or a plain
                   callable) plus an optional ``reference`` attribute; listings then carry
                   ``price.normalized``.
    ``max_wait``   longest rate-limit wait per request before ``TradeError("rate_limited")``.
    """

    def __init__(self, client: net.Client | None = None, *, converter: Any = None,
                 max_wait: float | None = 10, cache_ttl: float | None = SEARCH_TTL):
        self._client = client
        self.converter = converter
        self.max_wait = max_wait
        self.cache_ttl = cache_ttl

    @property
    def client(self) -> net.Client:
        return self._client or net.default_client()

    # ---- plumbing
    def _kw(self, **extra) -> dict:
        kw: dict[str, Any] = {"provider": PROVIDER, "max_wait": self.max_wait, "ttl": self.cache_ttl}
        kw.update(extra)
        return kw

    def leagues(self, *, ttl: float = 3600, force: bool = False) -> list[dict]:
        """Current PoE2 trade leagues; falls back to cache, then the bundled list (never raises)."""
        return TradeData.load(self.client, ttl=ttl, force=force, names=("leagues",),
                              max_wait=self.max_wait).leagues()

    # ---- search
    def search(self, query: TradeQuery | Mapping[str, Any], league: str | None = None, *, fetch: int = 10,
               simplify: int = 2, force: bool = False) -> SearchResult:
        """Run a search and fetch the first ``fetch`` listings (0 = ids only).

        ``query`` is a :class:`TradeQuery` or a raw API payload (then ``league`` is required).
        On "Query is too complex" the query is retried up to ``simplify`` times with
        :func:`simplify_payload` levels 1, 2 ...; the result then has ``simplified=True`` and
        ``dropped``. Raises :class:`TradeError` (always with ``browser_url``) when no answer, fresh or
        cached, is available. If the search succeeded but fetching listings failed, the result is
        returned with ``error`` set and the listings fetched so far.
        """
        if isinstance(query, TradeQuery):
            league = league or query.league
            payload = query.to_payload()
        else:
            payload = copy.deepcopy(dict(query))
            if "query" not in payload:
                payload = {"query": payload, "sort": {"price": "asc"}}
        if not league:
            raise ValueError("league is required when searching with a raw payload")
        url = f"{API_BASE}/search/{REALM}/{_league_path(league)}"
        browser = query_url(league, payload)
        attempt, dropped, simplified = payload, [], False
        level = 0
        while True:
            try:
                res = self.client.post_json(url, attempt, **self._kw(force=force, retries=1))
                break
            except net.NetError as exc:
                error = _wrap_net_error(exc, browser)
                if error.kind != "complexity" or level >= simplify:
                    raise error from exc
                # walk the levels until the payload actually gets smaller
                while level < max(simplify, 0):
                    level += 1
                    candidate, removed = simplify_payload(payload, level)
                    if net.canonical_json(candidate) != net.canonical_json(attempt):
                        attempt, dropped, simplified = candidate, removed, True
                        break
                else:
                    raise error from exc
        data = res.data if isinstance(res.data, dict) else {}
        if "error" in data and "result" not in data:
            err = data.get("error") or {}
            raise TradeError("invalid", str(err.get("message") or "The trade site rejected the query."),
                             browser_url=browser, code=err.get("code"))
        ids = [str(i) for i in data.get("result") or [] if i]
        result = SearchResult(
            league=league, id=data.get("id"), total=int(data.get("total") or 0), ids=ids, payload=attempt,
            complexity=data.get("complexity"), inexact=bool(data.get("inexact", False)),
            simplified=simplified, dropped=dropped, fetched_at=res.fetched_at, stale=bool(res.stale),
            source=res.source, error=_wrap_net_error(res.error, browser) if res.error else None,
            converter=self.converter)
        if fetch > 0 and ids:
            self.fetch_more(result, fetch, force=force and not result.stale)
        return result

    def fetch_more(self, result: SearchResult, count: int = 10, *, force: bool = False) -> list[Listing]:
        """Fetch the next ``count`` listings of a result and append them. Returns the new ones.

        A failure does not raise: what was fetched stays, ``result.error`` says why the rest is missing.
        """
        wanted = result.remaining[:max(0, count)]
        new: list[Listing] = []
        if not wanted or not result.id:
            return new
        result.error = None if not result.stale else result.error
        try:
            new = self.fetch(wanted, result.id, force=force)
        except TradeError as exc:
            exc.browser_url = exc.browser_url or result.url
            result.error = exc
            new = getattr(exc, "partial", [])
        result.listings.extend(new)
        return new

    def fetch(self, ids: Sequence[str], search_id: str, *, force: bool = False) -> list[Listing]:
        """Fetch listings by id (chunks of ten). Raises :class:`TradeError`; listings fetched before the
        failure are on the exception as ``partial``."""
        out: list[Listing] = []
        ids = [i for i in ids if i]
        for start in range(0, len(ids), FETCH_CHUNK):
            chunk = ids[start:start + FETCH_CHUNK]
            url = f"{API_BASE}/fetch/{','.join(urllib.parse.quote(i, safe='') for i in chunk)}"
            try:
                res = self.client.get_json(url, params={"query": search_id, "realm": REALM},
                                           **self._kw(force=force))
            except net.NetError as exc:
                error = _wrap_net_error(exc)
                error.partial = out
                raise error from exc
            for raw in (res.data or {}).get("result") or []:
                if isinstance(raw, Mapping):          # delisted items come back as null
                    out.append(parse_listing(raw, self.converter))
        return out

    # ---- bulk exchange
    def exchange(self, league: str, have: str | Sequence[str], want: str | Sequence[str], *,
                 minimum: int | None = None, status: str = "online", force: bool = False) -> ExchangeResult:
        """Bulk exchange offers: sellers of ``want`` who accept ``have``, cheapest first.

        ``have`` / ``want`` are exchange ids from the ``static`` dataset (``"exalted"``, ``"divine"`` ...).
        ``minimum`` = least stock of ``want`` a seller must hold. ``status``: ``online`` or ``any``.
        Raises :class:`TradeError` when there is no fresh or cached answer.
        """
        have = [have] if isinstance(have, str) else list(have)
        want = [want] if isinstance(want, str) else list(want)
        inner: dict[str, Any] = {"status": {"option": status}, "have": have, "want": want}
        if minimum:
            inner["minimum"] = int(minimum)
        payload = {"query": inner, "sort": {"have": "asc"}, "engine": "new"}
        url = f"{API_BASE}/exchange/{REALM}/{_league_path(league)}"
        try:
            res = self.client.post_json(url, payload, **self._kw(force=force, retries=1))
        except net.NetError as exc:
            raise _wrap_net_error(exc, exchange_url(league)) from exc
        data = res.data if isinstance(res.data, dict) else {}
        offers = _parse_exchange(data.get("result"))
        return ExchangeResult(league, data.get("id"), int(data.get("total") or len(offers)), have, want, offers,
                              payload, res.fetched_at, bool(res.stale), res.source,
                              _wrap_net_error(res.error, exchange_url(league)) if res.error else None)


# --------------------------------------------------------------------------------------------------
# Saved searches (ECO-08 custom trade links)
# --------------------------------------------------------------------------------------------------

_SAVED_SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_saved_searches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'search',
    league TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    query TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS trade_saved_searches_folder ON trade_saved_searches(folder, position);
"""

_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    item_text TEXT NOT NULL DEFAULT '',
    league TEXT NOT NULL DEFAULT '',
    query TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS trade_history_item ON trade_history(item_key);
"""


def _trade_migrations() -> list:
    """Every schema step of the ``trade`` component. All classes pass the full list, so whichever opens
    the database first brings it to the newest version and none sees a "schema too new" error."""
    from core import storage
    return [storage.Migration(1, _SAVED_SCHEMA, "saved trade searches"),
            storage.Migration(2, _HISTORY_SCHEMA, "price check history")]


@dataclass
class SavedSearch:
    id: int
    name: str
    folder: str = ""
    kind: str = "search"             #: "search" | "exchange" | "link" (any other URL)
    league: str = ""
    url: str = ""
    query: Optional[dict] = None     #: ``TradeQuery.to_dict()`` when saved from a query
    position: int = 0
    created: float = 0.0
    updated: float = 0.0

    def trade_query(self) -> TradeQuery | None:
        """The stored query, re-targeted at ``league`` (editable copy), or None for plain links."""
        if not self.query:
            link = parse_trade_url(self.url)
            return link.query() if link else None
        query = TradeQuery.from_dict(self.query)
        if self.league:
            query.league = self.league
        return query

    def open_url(self, league: str | None = None) -> str:
        """URL to open in the browser; with ``league`` the link is re-pointed at that league when the
        query itself is known (a server-side search id is league-bound and is kept as is)."""
        if league and league != self.league:
            query = self.trade_query()
            if query is not None:
                query.league = league
                return query.url()
        return self.url


class SavedSearches:
    """Named trade links / queries in folders, stored in the shared user database.

    ``SavedSearches(ctx.db)`` creates its table through ``core.storage.migrate`` (component ``trade``).
    All methods are short synchronous SQLite calls; use them from the thread that owns the connection.
    """

    COMPONENT = "trade"

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        from core import storage                     # late import keeps this module usable without it
        storage.migrate(db, self.COMPONENT, _trade_migrations())

    @staticmethod
    def _row(row: Sequence[Any]) -> SavedSearch:
        query = None
        if row[6]:
            try:
                query = json.loads(row[6])
            except ValueError:
                query = None
        return SavedSearch(row[0], row[1], row[2], row[3], row[4], row[5], query, row[7], row[8], row[9])

    _COLUMNS = "id, name, folder, kind, league, url, query, position, created, updated"

    def add(self, name: str, *, url: str | None = None, query: TradeQuery | None = None, folder: str = "",
            league: str | None = None) -> SavedSearch:
        """Save a link (``url``) or a query. With a query the URL is derived from it. A pasted trade
        URL is recognised (kind, league); any other http(s) URL is stored as kind ``link``."""
        name = (name or "").strip()
        if not name:
            raise ValueError("a saved search needs a name")
        kind, stored_query = "link", None
        if query is not None:
            kind, league = "search", league or query.league
            url = url or query.url()
            stored_query = json.dumps(query.to_dict(), ensure_ascii=False, sort_keys=True)
        elif url:
            url = url.strip()
            if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
                raise ValueError("only http(s) links can be saved")
            link = parse_trade_url(url)
            if link:
                kind, league = link.kind, league or link.league
        else:
            raise ValueError("a saved search needs a url or a query")
        folder = (folder or "").strip()
        now = time.time()
        with self.db:
            position = self.db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM trade_saved_searches "
                                       "WHERE folder = ?", (folder,)).fetchone()[0]
            cur = self.db.execute(
                "INSERT INTO trade_saved_searches(name, folder, kind, league, url, query, position, created, updated)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, folder, kind, league or "", url, stored_query, position, now, now))
        return self.get(cur.lastrowid)

    def get(self, search_id: int) -> SavedSearch | None:
        row = self.db.execute(f"SELECT {self._COLUMNS} FROM trade_saved_searches WHERE id = ?",
                              (search_id,)).fetchone()
        return self._row(row) if row else None

    def list(self, folder: str | None = None) -> list[SavedSearch]:
        """All saved searches (of one folder), ordered by folder, position."""
        sql = f"SELECT {self._COLUMNS} FROM trade_saved_searches"
        args: tuple = ()
        if folder is not None:
            sql, args = sql + " WHERE folder = ?", (folder,)
        rows = self.db.execute(sql + " ORDER BY folder COLLATE NOCASE, position, id", args).fetchall()
        return [self._row(r) for r in rows]

    def folders(self) -> list[str]:
        """Folder names in use ('' = top level), sorted."""
        rows = self.db.execute("SELECT DISTINCT folder FROM trade_saved_searches "
                               "ORDER BY folder COLLATE NOCASE").fetchall()
        return [r[0] for r in rows]

    def update(self, search_id: int, *, name: str | None = None, folder: str | None = None,
               url: str | None = None, query: TradeQuery | None = None, league: str | None = None) -> SavedSearch | None:
        current = self.get(search_id)
        if current is None:
            return None
        fields: dict[str, Any] = {}
        if name is not None:
            if not name.strip():
                raise ValueError("a saved search needs a name")
            fields["name"] = name.strip()
        if folder is not None and folder.strip() != current.folder:
            fields["folder"] = folder.strip()
            fields["position"] = self.db.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM trade_saved_searches WHERE folder = ?",
                (fields["folder"],)).fetchone()[0]
        if query is not None:
            fields.update(kind="search", league=league or query.league, url=url or query.url(),
                          query=json.dumps(query.to_dict(), ensure_ascii=False, sort_keys=True))
        elif url is not None:
            url = url.strip()
            if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
                raise ValueError("only http(s) links can be saved")
            link = parse_trade_url(url)
            fields.update(url=url, query=None, kind=link.kind if link else "link")
            if link or league:
                fields["league"] = league or link.league
        elif league is not None:
            fields["league"] = league
        if fields:
            fields["updated"] = time.time()
            sets = ", ".join(f"{k} = ?" for k in fields)
            with self.db:
                self.db.execute(f"UPDATE trade_saved_searches SET {sets} WHERE id = ?",
                                (*fields.values(), search_id))
        return self.get(search_id)

    def delete(self, search_id: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM trade_saved_searches WHERE id = ?", (search_id,)).rowcount > 0

    def rename_folder(self, old: str, new: str) -> int:
        with self.db:
            return self.db.execute("UPDATE trade_saved_searches SET folder = ?, updated = ? WHERE folder = ?",
                                   (new.strip(), time.time(), old)).rowcount

    def reorder(self, folder: str, ordered_ids: Sequence[int]) -> None:
        """Set the order inside a folder; ids not listed keep their relative order after the listed ones."""
        rest = [s.id for s in self.list(folder) if s.id not in set(ordered_ids)]
        with self.db:
            for position, search_id in enumerate([*ordered_ids, *rest]):
                self.db.execute("UPDATE trade_saved_searches SET position = ? WHERE id = ? AND folder = ?",
                                (position, search_id, folder))

    def export(self) -> list[dict]:
        """JSON-safe dump (for backup / sharing)."""
        return [{"name": s.name, "folder": s.folder, "kind": s.kind, "league": s.league, "url": s.url,
                 "query": s.query} for s in self.list()]

    def import_(self, rows: Iterable[Mapping[str, Any]]) -> int:
        """Add entries from :meth:`export` output. Invalid rows are skipped. Returns the number added."""
        added = 0
        for row in rows or []:
            try:
                query = TradeQuery.from_dict(row["query"]) if row.get("query") else None
                self.add(str(row.get("name") or ""), url=row.get("url") or None, query=query,
                         folder=str(row.get("folder") or ""), league=row.get("league") or None)
                added += 1
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        return added


@dataclass
class HistoryEntry:
    """One price-checked item with the query choices the user made for it."""
    id: int
    label: str                       #: display name ("Storm Core Gemini Crossbow")
    item_text: str                   #: the item as copied from the game (re-parse with core.item.parse_item)
    league: str
    query: Optional[dict]            #: ``TradeQuery.to_dict()``
    pinned: bool = False
    created: float = 0.0
    updated: float = 0.0             #: last time it was checked

    def trade_query(self) -> TradeQuery | None:
        return TradeQuery.from_dict(self.query) if self.query else None


def _item_key(item_text: str) -> str:
    """Identity of an item copy: whitespace-normalised text, so re-copying the same item updates its entry."""
    text = "\n".join(line.strip() for line in (item_text or "").replace("\r", "\n").split("\n") if line.strip())
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class QueryHistory:
    """The last ``limit`` price-checked items (spec 4.1 "ten-item history"), newest first.

    Re-checking the same item (same text) moves it to the top and replaces its query, so reopening an
    old ring, adjusting one range and rerunning keeps every other choice. Pinned entries are never
    evicted and do not count towards ``limit``.
    """

    COMPONENT = "trade"

    def __init__(self, db: sqlite3.Connection, limit: int = 10):
        from core import storage
        self.db = db
        self.limit = max(1, int(limit))
        storage.migrate(db, self.COMPONENT, _trade_migrations())

    _COLUMNS = "id, label, item_text, league, query, pinned, created, updated"

    @staticmethod
    def _row(row: Sequence[Any]) -> HistoryEntry:
        try:
            query = json.loads(row[4]) if row[4] else None
        except ValueError:
            query = None
        return HistoryEntry(row[0], row[1], row[2], row[3], query, bool(row[5]), row[6], row[7])

    def add(self, item_text: str, query: TradeQuery | None = None, *, label: str = "",
            league: str | None = None) -> HistoryEntry:
        """Record a check (insert or move to top) and evict the oldest unpinned entries past ``limit``."""
        if not (item_text or "").strip():
            raise ValueError("history entries need the item text")
        key = _item_key(item_text)
        now = time.time()
        stored = json.dumps(query.to_dict(), ensure_ascii=False, sort_keys=True) if query is not None else None
        league = league or (query.league if query is not None else "")
        with self.db:
            self.db.execute(
                "INSERT INTO trade_history(item_key, label, item_text, league, query, created, updated)"
                " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(item_key) DO UPDATE SET label = excluded.label,"
                " item_text = excluded.item_text, league = excluded.league,"
                " query = COALESCE(excluded.query, trade_history.query), updated = excluded.updated",
                (key, label or "", item_text, league or "", stored, now, now))
            extra = self.db.execute(
                "SELECT id FROM trade_history WHERE pinned = 0 ORDER BY updated DESC, id DESC LIMIT -1 OFFSET ?",
                (self.limit,)).fetchall()
            self.db.executemany("DELETE FROM trade_history WHERE id = ?", extra)
        row = self.db.execute(f"SELECT {self._COLUMNS} FROM trade_history WHERE item_key = ?", (key,)).fetchone()
        return self._row(row)

    def list(self) -> list[HistoryEntry]:
        """Pinned first, then newest first."""
        rows = self.db.execute(f"SELECT {self._COLUMNS} FROM trade_history "
                               "ORDER BY pinned DESC, updated DESC, id DESC").fetchall()
        return [self._row(r) for r in rows]

    def get(self, entry_id: int) -> HistoryEntry | None:
        row = self.db.execute(f"SELECT {self._COLUMNS} FROM trade_history WHERE id = ?", (entry_id,)).fetchone()
        return self._row(row) if row else None

    def update_query(self, entry_id: int, query: TradeQuery) -> HistoryEntry | None:
        """Store edited query choices without moving the entry."""
        with self.db:
            self.db.execute("UPDATE trade_history SET query = ?, league = ? WHERE id = ?",
                            (json.dumps(query.to_dict(), ensure_ascii=False, sort_keys=True), query.league,
                             entry_id))
        return self.get(entry_id)

    def pin(self, entry_id: int, pinned: bool = True) -> None:
        with self.db:
            self.db.execute("UPDATE trade_history SET pinned = ? WHERE id = ?", (1 if pinned else 0, entry_id))

    def delete(self, entry_id: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM trade_history WHERE id = ?", (entry_id,)).rowcount > 0

    def clear(self, *, keep_pinned: bool = True) -> int:
        with self.db:
            sql = "DELETE FROM trade_history" + (" WHERE pinned = 0" if keep_pinned else "")
            return self.db.execute(sql).rowcount


# --------------------------------------------------------------------------------------------------
# Chat message templates (AUX-02)
# --------------------------------------------------------------------------------------------------

#: Editable defaults. Placeholders: {character} {account} {item} {price} {amount} {currency} {league}
#: {stash} {left} {top}; unknown or empty ones render as nothing.
DEFAULT_TEMPLATES = {
    "whisper": "@{character} Hi, I would like to buy your {item} listed for {price} in {league}{stash_note}",
    "whisper_unpriced": "@{character} Hi, I would like to buy your {item} in {league}{stash_note}",
    "bulk": "@{character} Hi, I'd like to buy your {get_amount} {get_currency} for my {pay_amount} "
            "{pay_currency} in {league}",
    "thanks": "@{character} Thank you, good luck!",
    "wait": "@{character} One moment please, I'm busy right now.",
    "sold": "@{character} Sorry, that item is already sold.",
    "invite": "/invite {character}",
    "kick": "/kick {character}",
    "hideout": "/hideout {character}",
}
MAX_CHAT_LENGTH = 500

_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")


def render_template(template: str, **fields: Any) -> str:
    """Fill ``{placeholders}``; unknown / None ones become empty. The result is one chat-safe line:
    control characters and line breaks removed, spaces collapsed, at most :data:`MAX_CHAT_LENGTH`."""
    def repl(match: re.Match) -> str:
        value = fields.get(match.group(1))
        if value is None:
            return ""
        if isinstance(value, float):
            return f"{_num(value):g}" if isinstance(_num(value), float) else str(_num(value))
        return str(value)

    text = _PLACEHOLDER_RE.sub(repl, template or "")
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(text.split())[:MAX_CHAT_LENGTH]


def whisper_message(listing: Listing, league: str | None = None, template: str | None = None, *,
                    currency_text: Callable[[str], str] | None = None, prefer_api: bool = True) -> str | None:
    """Whisper for a listing.

    The API's own ``whisper`` text is used when present (``prefer_api``) and no custom template is
    given. Returns None when the seller cannot be whispered: instant-buyout listings carry no
    character name (buy them from the seller's merchant tab in game).
    """
    if template is None and prefer_api and listing.whisper:
        return render_template(listing.whisper)
    target = listing.character
    if not target:
        return None
    price = listing.price
    stash = listing.stash or {}
    stash_note = ""
    if stash.get("name") is not None and stash.get("x") is not None and stash.get("y") is not None:
        stash_note = f' (stash tab "{stash["name"]}"; position: left {int(stash["x"]) + 1}, top {int(stash["y"]) + 1})'
    currency = price.currency if price else None
    shown = currency_text(currency) if (currency_text and currency) else currency
    if template is None:
        template = DEFAULT_TEMPLATES["whisper" if price else "whisper_unpriced"]
    amount = _num(float(price.amount)) if price and isinstance(price.amount, (int, float)) else None
    return render_template(
        template, character=target, account=listing.account, item=listing.item.display_name,
        price=f"{amount:g} {shown}" if amount is not None else None, amount=amount, currency=shown,
        league=league or listing.item.league, stash=stash.get("name"), stash_note=stash_note,
        left=int(stash["x"]) + 1 if stash.get("x") is not None else None,
        top=int(stash["y"]) + 1 if stash.get("y") is not None else None)


def bulk_whisper_message(offer: ExchangeOffer, league: str, units: float | None = None,
                         template: str | None = None, *, currency_text: Callable[[str], str] | None = None) -> str | None:
    """Whisper for a bulk offer, buying ``units`` lots (default one) of the offer.

    Without a custom ``template`` the API's own whisper is used when the offer carries one (observed
    shape: ``"@Char Hi, I'd like to buy your {0} for my {1} in League"`` with per-side fragments
    ``"{0} Divine Orb"`` / ``"{0} Exalted Orb"``); otherwise :data:`DEFAULT_TEMPLATES` ``["bulk"]``.
    """
    if not offer.character:
        return None
    lots = units or 1
    if template is None and offer.whisper and offer.get_whisper and offer.pay_whisper:
        def amount(value: float) -> str:
            return f"{_num(float(value)):g}"
        get_text = offer.get_whisper.replace("{0}", amount(offer.get_amount * lots))
        pay_text = offer.pay_whisper.replace("{0}", amount(offer.pay_amount * lots))
        return render_template(offer.whisper.replace("{0}", get_text).replace("{1}", pay_text))
    name = currency_text or (lambda c: c)
    return render_template(template or DEFAULT_TEMPLATES["bulk"], character=offer.character, account=offer.account,
                           get_amount=float(offer.get_amount * lots), get_currency=name(offer.get_currency),
                           pay_amount=float(offer.pay_amount * lots), pay_currency=name(offer.pay_currency),
                           league=league)


def thank_you_message(character: str, template: str | None = None, **fields: Any) -> str:
    """Thank-you (or any other templated) message to a trade partner: ``thank_you_message("Name")`` ->
    ``"@Name Thank you, good luck!"``. Pass ``template=DEFAULT_TEMPLATES["wait"]`` etc. for the others."""
    return render_template(template or DEFAULT_TEMPLATES["thanks"], character=character, **fields)


__all__.append("bulk_whisper_message")
__all__.append("MAX_CHAT_LENGTH")


# --------------------------------------------------------------------------------------------------
# Developer CLI
# --------------------------------------------------------------------------------------------------

def _main(argv: Sequence[str]) -> int:
    if len(argv) >= 1 and argv[0] == "update-bundle":
        manifest = update_bundle(argv[1] if len(argv) > 1 else None)
        for name, info in manifest["files"].items():
            print(f"{name}: {info['bytes']} bytes, {info['entries']} entries, sha256 {info['sha256'][:12]}")
        return 0
    if len(argv) >= 1 and argv[0] == "url":
        from core.item import parse_item
        text = Path(argv[1]).read_text(encoding="utf-8")
        data = TradeData.bundled()
        query = build_query(parse_item(text), data, argv[2] if len(argv) > 2 else None)
        print(json.dumps(query.to_payload(), indent=1))
        print(query.url())
        return 0
    print("usage: python3 -m core.trade update-bundle [dir] | url <item.txt> [league]")
    return 2


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
