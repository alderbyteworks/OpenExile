"""Economy Engine (PLT-06): league market data, conversion, history, valuation and flipping maths.

GTK-free, stdlib only. All network access goes through :mod:`core.net`; preferences through
:mod:`core.storage` settings; the price history lives in its own SQLite file in the XDG cache.
API notes, provider research and failure behaviour: ``docs/dev/economy.md``.

Vocabulary
    *sample*   one observed price of one item (:class:`MarketSample`), quoted in a currency
    *snapshot* all samples one provider returned for one league + category at one time
    *quote*    the newest known sample of an item in the selected league (:class:`Quote`)
    *divine*   every sample also carries its value in Divine Orbs, computed with the exchange rates
               of its own snapshot, so stacks are valued at one common basis

Every call that touches the network blocks; from GTK use ``Engine.refresh_async`` /
``Engine.start_auto_refresh`` (plain threads, results handed to a callback through ``dispatch``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import statistics
import threading
import time
from dataclasses import dataclass, field, replace
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from core import net, storage

log = logging.getLogger(__name__)

REALM = "poe2"
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "economy"

HOUR = 3600
DAY = 86400
REFRESH_INTERVAL = HOUR          # provider cadence: GGG publishes hourly digests, poe.ninja ~hourly
MIN_REFETCH = 55 * 60            # a category fetched less than this ago is not fetched again
STALE_AFTER = 3 * HOUR           # a quote older than this is flagged stale
QUOTE_LOOKBACK = 24 * HOUR       # hourly digests only list traded pairs: merge this much history
KEEP_HOURLY_DAYS = 14            # prune(): keep every hourly snapshot this long ...
KEEP_DAILY_DAYS = 180            # ... then one per day this long

KIND_EXCHANGE = "exchange"       # in-game Currency Exchange ratio (instant, anonymous)
KIND_LISTING = "listing"         # asking price of trade-site listings (not a completed sale)
KIND_MANUAL = "manual"           # a price the user observed and entered (Engine.add_manual_quote)
MANUAL = "manual"                # provider name of manual observations
UNITS = "quote_per_item"         # MarketSample.price = units of `quote` for ONE item

DIVINE, EXALTED, CHAOS, ANNUL = "divine", "exalted", "chaos", "annul"
CORE_CURRENCIES = (DIVINE, EXALTED, CHAOS, ANNUL)
ALIASES = {
    "div": DIVINE, "divs": DIVINE, "divine": DIVINE, "divines": DIVINE,
    "ex": EXALTED, "exa": EXALTED, "exalt": EXALTED, "exalts": EXALTED, "exalted": EXALTED,
    "c": CHAOS, "chaos": CHAOS,
    "annul": ANNUL, "annuls": ANNUL, "annulment": ANNUL,
}

_ZERO = Decimal(0)
_ONE = Decimal(1)


class EconomyError(Exception):
    """Base class for errors raised on purpose by this module."""


class ProviderError(EconomyError):
    """A provider could not deliver usable data (network failure, empty or unexpected payload)."""


class DirectionError(EconomyError, ValueError):
    """Two rates do not describe the same item/currency pair, or a direction is unknown."""


# --------------------------------------------------------------------------------------- helpers

def to_decimal(value: Any) -> Decimal | None:
    """Exact Decimal from a JSON number / string; None for None, NaN, infinities and junk."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        number = Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _dec_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def slug(text: str) -> str:
    """``"Hinekora's Lock"`` -> ``"hinekoras-lock"`` (the id scheme of the trade API / poe.ninja)."""
    text = re.sub(r"['’]", "", str(text).strip().lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def fmt_amount(value: Decimal | None, places: int = 2, unknown: str = "?") -> str:
    """Display helper: fixed decimals with thousands separators, ``unknown`` for None."""
    if value is None:
        return unknown
    return f"{value:,.{places}f}"


def _iso_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


# ------------------------------------------------------------------------------------ categories

@dataclass(frozen=True)
class Category:
    id: str                     # stable id used by this module
    label: str                  # display name
    group: str                  # "exchange" (Currency Exchange goods) or "uniques" (trade listings)
    ninja_type: str | None      # `type=` value of the poe.ninja exchange overview, if it has one
    scout_id: str | None        # poe2scout category ApiId

    @property
    def kind(self) -> str:
        return KIND_LISTING if self.group == "uniques" else KIND_EXCHANGE


# ninja types and poe2scout ApiIds verified live on 2026-11-29 (see docs/dev/economy.md).
CATEGORIES: tuple[Category, ...] = (
    Category("currency", "Currency", "exchange", "Currency", "currency"),
    Category("fragments", "Fragments", "exchange", "Fragments", "fragments"),
    Category("runes", "Runes", "exchange", "Runes", "runes"),
    Category("essences", "Essences", "exchange", "Essences", "essences"),
    Category("soulcores", "Soul Cores", "exchange", "SoulCores", "ultimatum"),
    Category("expedition", "Expedition Coinage & Artifacts", "exchange", "Expedition", "expedition"),
    Category("omens", "Ritual Omens", "exchange", "Ritual", "ritual"),
    Category("breach", "Breach", "exchange", "Breach", "breach"),
    Category("abyss", "Abyssal Bones", "exchange", "Abyss", "abyss"),
    Category("uncutgems", "Uncut Gems", "exchange", "UncutGems", "uncutgems"),
    Category("lineagegems", "Lineage Support Gems", "exchange", "LineageSupportGems", "lineagesupportgems"),
    Category("delirium", "Delirium", "exchange", "Delirium", "delirium"),
    Category("idols", "Idols", "exchange", "Idols", "idol"),
    Category("verisium", "Verisium", "exchange", "Verisium", "verisium"),
    Category("reliquarykeys", "Reliquary Keys", "exchange", None, "vaultkeys"),
    Category("incursion", "Incursion", "exchange", None, "incursion"),
    Category("vaal", "Vaal", "exchange", None, "vaal"),
    Category("unique-accessory", "Unique Accessories", "uniques", None, "accessory"),
    Category("unique-armour", "Unique Armour", "uniques", None, "armour"),
    Category("unique-flask", "Unique Flasks", "uniques", None, "flask"),
    Category("unique-jewel", "Unique Jewels", "uniques", None, "jewel"),
    Category("unique-map", "Unique Maps", "uniques", None, "map"),
    Category("unique-weapon", "Unique Weapons", "uniques", None, "weapon"),
    Category("unique-sanctum", "Unique Sanctum Research", "uniques", None, "sanctum"),
)
_CATEGORY_BY_ID = {c.id: c for c in CATEGORIES}
_CATEGORY_BY_SCOUT = {c.scout_id: c for c in CATEGORIES if c.group == "exchange"}


def category(category_id: str | Category) -> Category:
    """Look up a category by id (KeyError with the valid ids when unknown)."""
    if isinstance(category_id, Category):
        return category_id
    try:
        return _CATEGORY_BY_ID[category_id]
    except KeyError:
        raise KeyError(f"unknown economy category {category_id!r}; valid: {', '.join(_CATEGORY_BY_ID)}") from None


def expand_categories(spec: str | Category | Iterable[str | Category] | None) -> list[Category]:
    """``None`` -> every exchange category; ``"exchange"`` / ``"uniques"`` / ``"all"`` -> that group;
    otherwise one id or an iterable of ids/groups. Order follows :data:`CATEGORIES`, no duplicates."""
    if spec is None:
        spec = ["exchange"]
    elif isinstance(spec, (str, Category)):
        spec = [spec]
    wanted: set[str] = set()
    for entry in spec:
        if isinstance(entry, Category):
            wanted.add(entry.id)
        elif entry == "all":
            wanted.update(_CATEGORY_BY_ID)
        elif entry in ("exchange", "uniques"):
            wanted.update(c.id for c in CATEGORIES if c.group == entry)
        else:
            wanted.add(category(entry).id)
    return [c for c in CATEGORIES if c.id in wanted]


# ---------------------------------------------------------------------------------- data classes

@dataclass(frozen=True)
class League:
    id: str                     # exact league name as the game / trade API spells it
    label: str = ""
    hardcore: bool = False
    current: bool | None = None  # provider says it is an active challenge league (None = not stated)
    source: str = ""            # provider that listed it, or "bundled"

    def __post_init__(self):
        if not self.label:
            object.__setattr__(self, "label", self.id)

    @property
    def private(self) -> bool:
        """Private leagues carry GGG's ``(PL12345)`` suffix; provider coverage of them is partial."""
        return bool(_PRIVATE_LEAGUE.search(self.id))

    @property
    def group(self) -> str:
        return LEAGUE_PRIVATE if self.private else LEAGUE_OFFICIAL


LEAGUE_OFFICIAL, LEAGUE_PRIVATE = "official", "private"
_PRIVATE_LEAGUE = re.compile(r"\(PL\d+\)\s*$", re.IGNORECASE)


def group_leagues(leagues: Iterable[League], selected: str | None = None) -> dict[str, list[League]]:
    """``{"official": [...], "private": [...]}`` as the Windows league picker groups them
    (OFFICIAL / PRIVATE LEAGUES). Order within a group is kept, duplicates dropped. A ``selected``
    league no provider lists (a private league typed by the user) is added to its group, labelled
    ``source="custom"``, so the picker can always show the current choice."""
    groups: dict[str, list[League]] = {LEAGUE_OFFICIAL: [], LEAGUE_PRIVATE: []}
    seen: set[str] = set()
    for league in leagues:
        if league.id in seen:
            continue
        seen.add(league.id)
        groups[league.group].append(league)
    if selected and selected not in seen:
        custom = League(selected, selected, selected.startswith("HC ") or "hardcore" in selected.lower(),
                        None, "custom")
        groups[custom.group].append(custom)
    return groups


@dataclass(frozen=True)
class MarketSample:
    """One observed price. ``price`` is ``quote`` units for ONE item (:data:`UNITS`)."""
    provider: str               # "ggg-exchange" | "poe.ninja" | "poe2scout" | "manual"
    realm: str
    league: str
    item_id: str                # canonical id, e.g. "divine", "greater-rune-of-...", slug of a unique
    name: str
    category: str               # Category.id
    kind: str                   # KIND_EXCHANGE or KIND_LISTING: never mix them up in the UI
    quote: str                  # quote currency item id
    price: Decimal              # quote units per item
    divine: Decimal | None      # value of one item in Divine Orbs at this snapshot's own rates
    timestamp: float            # when the market was observed (epoch s; end of the hour for digests)
    fetched_at: float           # when we obtained it
    provenance: str             # URL, or "bundled:<date>" / "manual"
    volume: Decimal | None = None       # activity in the provider's window, see volume_unit
    volume_unit: str = ""               # "divine" (value traded), "items", "listings"
    low: Decimal | None = None          # lowest / highest price seen in the window (quote per item)
    high: Decimal | None = None
    depth: Decimal | None = None        # market depth: fewest items on offer during the window (GGG only)
    change_pct: Decimal | None = None   # provider-reported trend over change_days (may be absent)
    change_days: int = 0
    spark: tuple[float, ...] = ()       # provider sparkline: cumulative % change, oldest first
    variant: str = ""                   # base type of a unique, else ""
    bundled: bool = False
    units: str = UNITS


@dataclass
class Snapshot:
    provider: str
    league: str
    category: str
    timestamp: float
    fetched_at: float
    provenance: str
    samples: list[MarketSample] = field(default_factory=list)
    bundled: bool = False
    realm: str = REALM
    unmapped: int = 0           # provider rows dropped because the item could not be identified


@dataclass(frozen=True)
class Quote:
    """Newest known sample of an item in the selected league plus its freshness."""
    sample: MarketSample
    age: float                  # seconds since sample.timestamp
    stale: bool                 # older than STALE_AFTER, or bundled

    item_id = property(lambda self: self.sample.item_id)
    name = property(lambda self: self.sample.name)
    category = property(lambda self: self.sample.category)
    kind = property(lambda self: self.sample.kind)
    provider = property(lambda self: self.sample.provider)
    league = property(lambda self: self.sample.league)
    timestamp = property(lambda self: self.sample.timestamp)
    price = property(lambda self: self.sample.price)            # units of `currency` for ONE item
    currency = property(lambda self: self.sample.quote)         # the quote currency of `price`
    divine = property(lambda self: self.sample.divine)
    volume = property(lambda self: self.sample.volume)
    bundled = property(lambda self: self.sample.bundled)

    @property
    def source_label(self) -> str:
        """``"poe.ninja, 12 min ago"`` / ``"Bundled snapshot (poe.ninja, 2026-11-29)"``."""
        if self.sample.bundled:
            return f"Bundled snapshot ({self.sample.provider}, {_iso_day(self.sample.timestamp)})"
        return f"{self.sample.provider}, {storage.format_age(self.age)}"


@dataclass(frozen=True)
class Change:
    """Percentage change of an item against one identified earlier observation of the same league."""
    item_id: str
    percent: Decimal
    current: Decimal            # price now, in `quote`
    reference: Decimal          # price then, in `quote`
    quote: str
    timestamp: float
    reference_timestamp: float  # the observation the change is measured against
    source: str                 # "history" (own snapshots) or "provider" (provider-reported trend)
    approximate: bool = False   # provider trends: reference time is nominal (now - N days)

    @property
    def direction(self) -> int:
        return (self.percent > 0) - (self.percent < 0)


@dataclass(frozen=True)
class Sparkline:
    values: tuple[float, ...]   # oldest first; prices in `quote`, or index (100 = start) if provider
    source: str                 # "history" | "provider" | "none"
    start: float = 0.0
    end: float = 0.0
    quote: str = DIVINE


@dataclass(frozen=True)
class Valuation:
    """Result of :meth:`Engine.value_of`. ``total`` is None, never 0, when there is no quote."""
    name: str
    quantity: Decimal
    currency: str
    known: bool
    item_id: str | None = None
    unit_price: Decimal | None = None
    total: Decimal | None = None
    quote: Quote | None = None
    reason: str = ""            # why it is unknown: "no quote" | "no <currency> rate" | "bad quantity"

    @property
    def stale(self) -> bool:
        return bool(self.quote and self.quote.stale)


@dataclass(frozen=True)
class StackValuation:
    """Result of :meth:`Engine.value_stack`: the known total plus an explicit unknown count."""
    currency: str
    total: Decimal              # sum of the KNOWN lines only
    lines: tuple[Valuation, ...]
    known_count: int
    unknown_count: int
    as_of: float | None         # oldest quote timestamp used (None when nothing was known)
    stale_count: int

    @property
    def unknown_names(self) -> tuple[str, ...]:
        return tuple(line.name for line in self.lines if not line.known)

    @property
    def complete(self) -> bool:
        return self.unknown_count == 0


@dataclass(frozen=True)
class Status:
    league: str
    state: str                  # "live" | "stale" | "bundled" | "empty"
    updated_at: float | None    # newest observation in the league
    age: float | None
    providers: tuple[str, ...]
    samples: int
    last_error: str = ""
    last_attempt: float | None = None

    @property
    def label(self) -> str:
        if self.state == "empty":
            return "No market data"
        when = storage.format_age(self.age or 0)
        src = ", ".join(self.providers)
        if self.state == "bundled":
            return f"Bundled offline snapshot from {_iso_day(self.updated_at or 0)} ({src})"
        if self.state == "stale":
            return f"Stale: last updated {when} ({src})"
        return f"Updated {when} ({src})"


@dataclass
class CategoryResult:
    category: str
    provider: str = ""          # provider that delivered, "" if none
    samples: int = 0
    skipped: bool = False       # fetched recently enough, nothing requested
    errors: dict[str, str] = field(default_factory=dict)    # provider -> message

    @property
    def ok(self) -> bool:
        return self.skipped or bool(self.provider)


@dataclass
class RefreshReport:
    league: str
    started: float
    finished: float = 0.0
    results: dict[str, CategoryResult] = field(default_factory=dict)
    discarded: bool = False     # the league changed while this refresh was running

    @property
    def ok(self) -> bool:
        return not self.discarded and bool(self.results) and all(r.ok for r in self.results.values())

    @property
    def updated(self) -> int:
        return sum(r.samples for r in self.results.values())

    @property
    def errors(self) -> dict[str, dict[str, str]]:
        return {cid: r.errors for cid, r in self.results.items() if not r.ok}

    @property
    def message(self) -> str:
        if self.discarded:
            return f"Discarded: league changed away from {self.league}"
        failed = [cid for cid, r in self.results.items() if not r.ok]
        if not failed:
            return f"{self.updated} prices updated"
        first = next(iter(self.results[failed[0]].errors.values()), "no provider")
        return f"{len(failed)} of {len(self.results)} categories failed ({first})"


# ------------------------------------------------------------------------------------ item index

class ItemIndex:
    """Bundled id <-> name <-> game metadata id table (``data/economy/items.json``).

    Needed to read GGG's exchange digests (they identify items by ``Metadata/Items/...`` paths) and
    to resolve names typed or parsed elsewhere to canonical ids even before any price is known.
    """

    def __init__(self, rows: Iterable[Mapping[str, Any]] = ()):
        self.by_id: dict[str, dict] = {}
        self.by_metadata: dict[str, dict] = {}
        self.by_name: dict[str, dict] = {}
        for row in rows:
            self.add(row)

    def add(self, row: Mapping[str, Any]) -> None:
        item_id, name = str(row.get("id") or ""), str(row.get("name") or "")
        if not item_id or not name:
            return
        entry = {"id": item_id, "name": name, "category": str(row.get("category") or ""),
                 "metadata": str(row.get("metadata") or "")}
        self.by_id.setdefault(item_id, entry)
        self.by_name.setdefault(name.lower(), entry)
        if entry["metadata"]:
            self.by_metadata.setdefault(entry["metadata"], entry)

    def __len__(self) -> int:
        return len(self.by_id)

    @classmethod
    def load(cls, path: Path | None = None) -> "ItemIndex":
        path = path or DATA_DIR / "items.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            return cls(doc.get("items", []))
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("economy: item index %s unavailable: %s", path, exc)
            return cls()


_ITEM_INDEX: ItemIndex | None = None
_ITEM_INDEX_LOCK = threading.Lock()


def item_index() -> ItemIndex:
    """The shared bundled :class:`ItemIndex` (loaded once)."""
    global _ITEM_INDEX
    with _ITEM_INDEX_LOCK:
        if _ITEM_INDEX is None:
            _ITEM_INDEX = ItemIndex.load()
        return _ITEM_INDEX


# ------------------------------------------------------------------------------------- providers

def _learn_icons(client: Any, payload: Any) -> None:
    """Remember the item-art URL of everything a live feed just listed (``core.icons``). Skipped for
    offline / fixture clients so tests and replayed data never write to the user's cache."""
    if getattr(client, "offline", None) or net.is_offline():
        return
    try:
        from core import icons
        icons.default_store().remember_many(icons.harvest(payload))
    except Exception as exc:                                   # art is optional; prices must still load
        log.debug("economy: icon harvest skipped: %s", exc)


class Provider:
    """Adapter interface. Implementations must be stateless enough to be called from any thread."""
    name = ""
    kinds: tuple[str, ...] = (KIND_EXCHANGE,)

    def supports(self, cat: Category) -> bool:
        raise NotImplementedError

    def leagues(self, client: net.Client) -> list[League]:
        """Leagues this provider knows, best first. Raise ProviderError / net.NetError on failure."""
        raise NotImplementedError

    def fetch(self, league: str, cat: Category, *, client: net.Client, now: float,
              force: bool = False) -> Snapshot:
        """One snapshot. Must raise (ProviderError or net.NetError) rather than return nothing."""
        raise NotImplementedError


def _live(result: net.Result, what: str) -> net.Result:
    """Refuse cached-because-the-refresh-failed copies: the history store is our fallback, and a
    stale copy must not be recorded as a new observation."""
    if result.stale:
        raise ProviderError(f"{what}: {result.error or 'stale copy only'}")
    return result


class PoeNinjaProvider(Provider):
    """poe.ninja PoE2 Currency Exchange overview (unofficial JSON behind its own site)."""
    name = "poe.ninja"
    BASE = "https://poe.ninja/poe2/api"

    def supports(self, cat: Category) -> bool:
        return cat.ninja_type is not None

    def leagues(self, client: net.Client) -> list[League]:
        res = _live(client.get_json(f"{self.BASE}/data/index-state", provider=self.name, ttl=HOUR), self.name)
        rows = (res.data or {}).get("economyLeagues") if isinstance(res.data, dict) else None
        if not isinstance(rows, list):
            raise ProviderError("poe.ninja: unexpected index-state payload")
        # `indexed` is not an "is current" flag (only one league carries it), so current stays None.
        return [League(str(r["name"]), str(r.get("displayName") or r["name"]), bool(r.get("hardcore")),
                       None, self.name) for r in rows if isinstance(r, dict) and r.get("name")]

    def overview_url(self, league: str, cat: Category) -> str:
        return net.build_url(f"{self.BASE}/economy/exchange/current/overview",
                             {"league": league, "type": cat.ninja_type})

    def fetch(self, league, cat, *, client, now, force=False):
        url = self.overview_url(league, cat)
        res = _live(client.get_json(url, provider=self.name, ttl=MIN_REFETCH, force=force), self.name)
        _learn_icons(client, res.data)
        return self.parse(res.data, league, cat, timestamp=res.fetched_at, fetched_at=res.fetched_at, url=url)

    def parse(self, data: Any, league: str, cat: Category, *, timestamp: float, fetched_at: float,
              url: str) -> Snapshot:
        try:
            core, lines = data["core"], data["lines"]
            names = {str(i["id"]): str(i["name"]) for i in list(data.get("items") or []) + list(core.get("items") or [])}
            primary = str(core["primary"])
            rates = {str(k): to_decimal(v) for k, v in (core.get("rates") or {}).items()}
        except (KeyError, TypeError, AttributeError) as exc:
            raise ProviderError(f"poe.ninja: unexpected overview payload ({exc!r})") from exc
        if not lines:
            # An unknown league or type answers 200 with empty lists.
            raise ProviderError(f"poe.ninja has no {cat.label} data for league {league!r}")
        # rates[x] = units of x per ONE primary. Divine value of the primary itself:
        if primary == DIVINE:
            primary_div: Decimal | None = _ONE
        else:
            primary_div = rates.get(DIVINE)
        snap = Snapshot(self.name, league, cat.id, timestamp, fetched_at, url)
        for line in lines:
            item_id = str(line.get("id") or "")
            price = to_decimal(line.get("primaryValue"))
            if not item_id or price is None or price <= 0:
                snap.unmapped += 1
                continue
            spark = line.get("sparkline") or {}
            points = tuple(float(p) for p in spark.get("data") or () if isinstance(p, (int, float)))
            snap.samples.append(MarketSample(
                provider=self.name, realm=REALM, league=league, item_id=item_id,
                name=names.get(item_id) or item_id, category=cat.id, kind=KIND_EXCHANGE,
                quote=primary, price=price,
                divine=None if primary_div is None else price * primary_div,
                timestamp=timestamp, fetched_at=fetched_at, provenance=url,
                volume=None if primary_div is None or to_decimal(line.get("volumePrimaryValue")) is None
                else to_decimal(line.get("volumePrimaryValue")) * primary_div,
                volume_unit=DIVINE, change_pct=to_decimal(spark.get("totalChange")) if points else None,
                change_days=7 if points else 0, spark=points))
        if not snap.samples:
            raise ProviderError(f"poe.ninja returned no usable {cat.label} lines for {league!r}")
        return snap


class Poe2ScoutProvider(Provider):
    """poe2scout.com public API (MIT-licensed project, OpenAPI at api.poe2scout.com/swagger)."""
    name = "poe2scout"
    BASE = "https://api.poe2scout.com"
    kinds = (KIND_EXCHANGE, KIND_LISTING)
    PER_PAGE = 250
    MAX_PAGES = 12

    def supports(self, cat: Category) -> bool:
        return cat.scout_id is not None

    def leagues_url(self) -> str:
        return f"{self.BASE}/{REALM}/Leagues"

    def _league_rows(self, client: net.Client) -> list[dict]:
        res = _live(client.get_json(self.leagues_url(), provider=self.name, ttl=MIN_REFETCH), self.name)
        if not isinstance(res.data, list):
            raise ProviderError("poe2scout: unexpected Leagues payload")
        return [r for r in res.data if isinstance(r, dict) and r.get("Value")]

    def leagues(self, client: net.Client) -> list[League]:
        rows = self._league_rows(client)
        rows.sort(key=lambda r: not r.get("IsCurrent"))       # stable: current leagues first
        return [League(str(r["Value"]), str(r["Value"]), str(r["Value"]).startswith("HC ") or r["Value"] == "Hardcore",
                       bool(r.get("IsCurrent")), self.name) for r in rows]

    def category_url(self, league: str, cat: Category, page: int = 1) -> str:
        section = "Uniques" if cat.group == "uniques" else "Currencies"
        return net.build_url(f"{self.BASE}/{REALM}/Leagues/{league}/{section}/ByCategory",
                             {"category": cat.scout_id, "referenceCurrency": EXALTED,
                              "perPage": self.PER_PAGE, "page": page})

    def fetch(self, league, cat, *, client, now, force=False):
        row = next((r for r in self._league_rows(client) if r["Value"] == league), None)
        if row is None:
            raise ProviderError(f"poe2scout does not list league {league!r}")
        exalted_per_divine = to_decimal(row.get("DivinePrice"))
        pages, items, first = 1, [], None
        page = 1
        while page <= min(pages, self.MAX_PAGES):
            url = self.category_url(league, cat, page)
            res = _live(client.get_json(url, provider=self.name, ttl=MIN_REFETCH, force=force), self.name)
            first = first or (url, res)
            if not isinstance(res.data, dict) or not isinstance(res.data.get("Items"), list):
                raise ProviderError("poe2scout: unexpected ByCategory payload")
            items.extend(res.data["Items"])
            pages = int(res.data.get("Pages") or 1)
            page += 1
        url, res = first
        _learn_icons(client, items)
        return self.parse(items, league, cat, exalted_per_divine=exalted_per_divine,
                          timestamp=res.fetched_at, fetched_at=res.fetched_at, url=url)

    def parse(self, items: list, league: str, cat: Category, *, exalted_per_divine: Decimal | None,
              timestamp: float, fetched_at: float, url: str) -> Snapshot:
        """``items`` = concatenated ``Items`` arrays; prices are Exalted Orbs per item."""
        snap = Snapshot(self.name, league, cat.id, timestamp, fetched_at, url)
        usable_rate = exalted_per_divine is not None and exalted_per_divine > 0
        for row in items:
            if not isinstance(row, dict):
                continue
            price = to_decimal(row.get("CurrentPrice"))
            unique = cat.group == "uniques"
            name = str(row.get("Name") or "") if unique else str(row.get("Text") or "")
            item_id = slug(name) if unique else str(row.get("ApiId") or "")
            if not item_id or not name or price is None or price <= 0:
                snap.unmapped += 1
                continue
            logs = [(to_decimal(e.get("Price")), e.get("Time")) for e in row.get("PriceLogs") or () if isinstance(e, dict)]
            series = [p for p, _ in reversed(logs) if p is not None and p > 0]     # oldest first
            spark = tuple(float((p / series[0] - 1) * 100) for p in series) if len(series) >= 2 else ()
            snap.samples.append(MarketSample(
                provider=self.name, realm=REALM, league=league, item_id=item_id, name=name,
                category=cat.id, kind=cat.kind, quote=EXALTED, price=price,
                divine=price / exalted_per_divine if usable_rate else None,
                timestamp=timestamp, fetched_at=fetched_at, provenance=url,
                volume=to_decimal(row.get("CurrentQuantity")),
                volume_unit="listings" if unique else "items",
                change_pct=(price / series[0] - 1) * 100 if len(series) >= 2 else None,
                change_days=len(series) if len(series) >= 2 else 0, spark=spark,
                variant=str(row.get("Type") or "") if unique else ""))
        if not snap.samples:
            raise ProviderError(f"poe2scout has no {cat.label} prices for league {league!r}")
        return snap


class GGGExchangeProvider(Provider):
    """GGG's public Currency Exchange history: one hourly digest of traded pairs for all leagues.

    Official and exact (integer volumes and ratios), but it only lists pairs traded in that hour and
    identifies items by metadata path, so it needs the bundled :class:`ItemIndex`.
    """
    name = "ggg-exchange"
    BASE = "https://web.poecdn.com/api/currency-exchange"
    MEMO = 3

    MISSING_RETRY = 300              # an hour answered 404 (not yet published) is not asked again sooner
    LOOK_BACK_HOURS = 3              # how many complete hours fetch() tries, newest first

    def __init__(self, index: ItemIndex | None = None):
        self._index = index
        self._memo: dict[int, tuple[dict, float]] = {}
        self._missing: dict[int, float] = {}
        self._lock = threading.Lock()

    @property
    def index(self) -> ItemIndex:
        return self._index if self._index is not None else item_index()

    def supports(self, cat: Category) -> bool:
        return cat.group == "exchange"

    def leagues(self, client: net.Client) -> list[League]:
        return []

    @staticmethod
    def latest_hour(now: float) -> int:
        """Start of the newest *complete* hour: the current hour is never published."""
        return (int(now) // HOUR - 1) * HOUR

    def digest_url(self, hour: int) -> str:
        return f"{self.BASE}/{REALM}/{int(hour)}"

    def digest(self, hour: int, client: net.Client) -> tuple[dict, float]:
        """The digest of the hour starting at ``hour`` (memoised: one download serves all categories).

        An hour that is not published yet answers ``404`` with ``{"next_change_id": .., "markets": []}``;
        that raises :class:`ProviderError` and is remembered for :attr:`MISSING_RETRY` seconds so the
        other categories of the same refresh do not ask again.
        """
        with self._lock:
            if hour in self._memo:
                return self._memo[hour]
            missing = self._missing.get(hour)
            if missing is not None and time.monotonic() - missing < self.MISSING_RETRY:
                raise ProviderError(f"GGG exchange: hour {hour} not published yet")
            # ttl=None: 1.4 MB per hour and immutable; the history store keeps what we need.
            try:
                res = client.get_json(self.digest_url(hour), provider=self.name, ttl=None)
            except net.HttpError as exc:
                if exc.status == 404:
                    self._missing[hour] = time.monotonic()
                    raise ProviderError(f"GGG exchange: hour {hour} not published yet") from exc
                raise
            data = res.data
            if not isinstance(data, dict) or not isinstance(data.get("markets"), list):
                raise ProviderError("GGG exchange: unexpected digest payload")
            self._memo[hour] = (data, res.fetched_at)
            for old in sorted(self._memo)[:-self.MEMO]:
                del self._memo[old]
            return self._memo[hour]

    def fetch(self, league, cat, *, client, now, force=False, hour: int | None = None):
        if not len(self.index):
            raise ProviderError("GGG exchange: bundled item index missing (data/economy/items.json)")
        newest = self.latest_hour(now)
        hours = [hour] if hour is not None else [newest - i * HOUR for i in range(self.LOOK_BACK_HOURS)]
        last_error: Exception | None = None
        for used in hours:                 # the newest hour is published a few minutes after it ends
            try:
                data, fetched_at = self.digest(used, client)
            except ProviderError as exc:
                last_error = exc
                continue
            if data["markets"]:
                return self.parse(data, league, cat, hour=used, fetched_at=fetched_at)
            last_error = ProviderError(f"GGG exchange: digest for hour {used} is empty")
        raise last_error or ProviderError("GGG exchange: no digest available")

    def parse(self, data: dict, league: str, cat: Category, *, hour: int, fetched_at: float) -> Snapshot:
        url = self.digest_url(hour)
        snap = Snapshot(self.name, league, cat.id, float(hour + HOUR), fetched_at, url)
        markets = [m for m in data.get("markets") or () if isinstance(m, dict) and m.get("league") == league]
        if not markets:
            raise ProviderError(f"GGG exchange: no trades for league {league!r} in the hour of "
                                f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(hour))} UTC")
        index = self.index
        meta = {cid: (index.by_id.get(cid) or {}).get("metadata") for cid in (DIVINE, EXALTED, CHAOS)}
        if not all(meta.values()):
            raise ProviderError("GGG exchange: item index lacks the core currencies")
        pairs: dict[frozenset, dict] = {}
        for m in markets:
            pair, vol = m.get("market_pair"), m.get("volume_traded") or {}
            if isinstance(pair, list) and len(pair) == 2 and all(int(vol.get(p) or 0) > 0 for p in pair):
                pairs[frozenset(pair)] = m

        def implied(item: str, other: str) -> Decimal | None:
            """Volume-weighted price of `item` in `other` over the hour, from their direct market."""
            m = pairs.get(frozenset((item, other)))
            return None if m is None else Decimal(m["volume_traded"][other]) / Decimal(m["volume_traded"][item])

        # Divine value of the three hub currencies (divine itself, then direct, then via exalted).
        hub_div: dict[str, Decimal] = {meta[DIVINE]: _ONE}
        for cid in (EXALTED, CHAOS):
            direct = implied(meta[cid], meta[DIVINE])
            if direct is not None:
                hub_div[meta[cid]] = direct
        if meta[CHAOS] not in hub_div and meta[EXALTED] in hub_div:
            via = implied(meta[CHAOS], meta[EXALTED])
            if via is not None:
                hub_div[meta[CHAOS]] = via * hub_div[meta[EXALTED]]
        hub_id = {meta[cid]: cid for cid in (DIVINE, EXALTED, CHAOS)}

        seen: set[str] = set()
        for m in markets:
            seen.update(p for p in m.get("market_pair") or () if isinstance(p, str))
        for path in sorted(seen):
            entry = index.by_metadata.get(path)
            if entry is None:
                snap.unmapped += 1
                continue
            if entry["category"] != cat.id:
                continue
            best, volume_div, units = None, _ZERO, _ZERO
            for hub, hub_value in hub_div.items():
                m = pairs.get(frozenset((path, hub)))
                if m is None or hub == path:
                    continue
                traded = Decimal(m["volume_traded"][hub]) * hub_value       # divine value traded
                volume_div += traded
                units += Decimal(m["volume_traded"][path])
                if best is None or traded > best[0]:
                    best = (traded, hub, m)
            if path == meta[DIVINE]:
                # Divine is the unit; quote it against exalted so low/high and volume are real.
                m = pairs.get(frozenset((path, meta[EXALTED])))
                ex_div = hub_div.get(meta[EXALTED])
                snap.samples.append(self._sample(entry, league, cat, EXALTED if m else DIVINE,
                                                 _ONE / ex_div if m and ex_div else _ONE, _ONE, m, path,
                                                 meta[EXALTED], volume_div if volume_div else None, snap))
                continue
            if best is None:
                continue                       # only traded against non-hub items this hour
            _, hub, m = best
            price = Decimal(m["volume_traded"][hub]) / Decimal(m["volume_traded"][path])
            snap.samples.append(self._sample(entry, league, cat, hub_id[hub], price, price * hub_div[hub],
                                             m, path, hub, volume_div, snap))
        if not snap.samples:
            raise ProviderError(f"GGG exchange: no {cat.label} trades for {league!r} in that hour")
        return snap

    def _sample(self, entry, league, cat, quote, price, divine, market, path, hub, volume, snap) -> MarketSample:
        low = high = depth = None
        if market is not None:
            stock = to_decimal((market.get("lowest_stock") or {}).get(path))
            depth = stock if stock is not None and stock >= 0 else None
            ratios = []
            for key in ("lowest_ratio", "highest_ratio"):
                r = market.get(key) or {}
                if int(r.get(path) or 0) > 0 and int(r.get(hub) or 0) > 0:
                    ratios.append(Decimal(r[hub]) / Decimal(r[path]))
            if ratios:
                low, high = min(ratios), max(ratios)
        return MarketSample(provider=self.name, realm=REALM, league=league, item_id=entry["id"],
                            name=entry["name"], category=cat.id, kind=KIND_EXCHANGE, quote=quote,
                            price=price, divine=divine, timestamp=snap.timestamp, fetched_at=snap.fetched_at,
                            provenance=snap.provenance, volume=volume, volume_unit=DIVINE, low=low, high=high,
                            depth=depth)


PROVIDERS: dict[str, Callable[[], Provider]] = {
    PoeNinjaProvider.name: PoeNinjaProvider,
    Poe2ScoutProvider.name: Poe2ScoutProvider,
}
DEFAULT_PROVIDER_ORDER = (PoeNinjaProvider.name, Poe2ScoutProvider.name)
# Without headers to learn from, space requests ourselves (seconds between requests).
PROVIDER_SPACING = {GGGExchangeProvider.name: 1.0, PoeNinjaProvider.name: 0.5, Poe2ScoutProvider.name: 1.0}


# --------------------------------------------------------------------------------- history store

_MIGRATIONS = [
    storage.Migration(1, """
        CREATE TABLE IF NOT EXISTS economy_snapshots(
            id INTEGER PRIMARY KEY,
            realm TEXT NOT NULL, league TEXT NOT NULL, epoch INTEGER NOT NULL DEFAULT 0,
            provider TEXT NOT NULL, category TEXT NOT NULL,
            bucket INTEGER NOT NULL,              -- observation hour (ts // 3600)
            ts REAL NOT NULL, fetched_at REAL NOT NULL, provenance TEXT NOT NULL DEFAULT '',
            bundled INTEGER NOT NULL DEFAULT 0,
            UNIQUE(realm, league, epoch, provider, category, bucket, bundled));
        CREATE INDEX IF NOT EXISTS economy_snapshots_league ON economy_snapshots(realm, league, epoch, ts);
        CREATE TABLE IF NOT EXISTS economy_samples(
            snapshot_id INTEGER NOT NULL REFERENCES economy_snapshots(id) ON DELETE CASCADE,
            item_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, quote TEXT NOT NULL,
            price TEXT NOT NULL, divine TEXT, volume TEXT, volume_unit TEXT NOT NULL DEFAULT '',
            low TEXT, high TEXT, extra TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(snapshot_id, item_id)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS economy_samples_item ON economy_samples(item_id, snapshot_id);
        CREATE TABLE IF NOT EXISTS economy_epochs(
            realm TEXT NOT NULL, league TEXT NOT NULL, epoch INTEGER NOT NULL,
            started_at REAL NOT NULL, reason TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(realm, league, epoch));
        CREATE TABLE IF NOT EXISTS economy_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """, "snapshots, samples, league epochs"),
]

_SAMPLE_COLUMNS = ("s.item_id, s.name, s.kind, s.quote, s.price, s.divine, s.volume, s.volume_unit, s.low, "
                   "s.high, s.extra, n.provider, n.realm, n.league, n.category, n.ts, n.fetched_at, "
                   "n.provenance, n.bundled")


def history_path() -> Path:
    """``<XDG cache>/poe2-multitool/economy/history.sqlite3`` (replaceable, never in a user backup)."""
    return storage.cache_dir() / "economy" / "history.sqlite3"


class HistoryStore:
    """SQLite store of snapshots. Thread-safe (one connection guarded by a lock).

    A *league epoch* separates data before and after a reset of a league that keeps its name; a
    different league name is always separate. No query ever combines two epochs or two leagues.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = ":memory:" if path == ":memory:" else str(path or history_path())
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = self._open()

    def _open(self) -> sqlite3.Connection:
        try:
            return self._connect()
        except (sqlite3.DatabaseError, storage.StorageError) as exc:
            if self.path == ":memory:":
                raise
            # It is a cache: a damaged or newer-schema file is set aside and rebuilt.
            aside = f"{self.path}.unusable-{int(time.time())}"
            log.warning("economy: history store unusable (%s); moved to %s", exc, aside)
            try:
                Path(self.path).replace(aside)
            except OSError:
                self.path = ":memory:"
            return self._connect()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if self.path != ":memory:":
                db.execute("PRAGMA journal_mode=WAL")
            storage.migrate(db, "economy", _MIGRATIONS)
        except Exception:
            db.close()
            raise
        return db

    def close(self) -> None:
        with self._lock:
            self.db.close()

    # ---- meta
    def meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self.db.execute("SELECT value FROM economy_meta WHERE key=?", (key,)).fetchone()
        try:
            return json.loads(row[0]) if row else default
        except ValueError:
            return default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT INTO economy_meta(key, value) VALUES(?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    # ---- epochs
    def epochs(self, league: str, realm: str = REALM) -> list[tuple[int, float, str]]:
        with self._lock:
            rows = self.db.execute("SELECT epoch, started_at, reason FROM economy_epochs WHERE realm=? AND league=? "
                                   "ORDER BY epoch", (realm, league)).fetchall()
        return [(int(e), float(s), str(r)) for e, s, r in rows]

    def current_epoch(self, league: str, realm: str = REALM) -> int:
        rows = self.epochs(league, realm)
        return rows[-1][0] if rows else 0

    def epoch_for(self, league: str, ts: float, realm: str = REALM) -> int:
        """Epoch an observation at ``ts`` belongs to (0 = before any recorded reset)."""
        epoch = 0
        for number, started, _ in self.epochs(league, realm):
            if ts >= started:
                epoch = number
        return epoch

    def mark_reset(self, league: str, at: float, reason: str = "", realm: str = REALM) -> int:
        """Record that ``league`` restarted at ``at``; later data forms a new epoch. Returns it."""
        with self._lock, self.db:
            epoch = self.current_epoch(league, realm) + 1
            self.db.execute("INSERT INTO economy_epochs(realm, league, epoch, started_at, reason) VALUES(?,?,?,?,?)",
                            (realm, league, epoch, float(at), reason))
        return epoch

    # ---- writes
    def save(self, snap: Snapshot, *, merge: bool = False) -> int:
        """Insert a snapshot, replacing one of the same league/provider/category/hour. Returns its id.

        ``merge=True`` keeps that existing snapshot and adds/replaces only the given items (used for
        manual observations, which arrive one item at a time)."""
        epoch = self.epoch_for(snap.league, snap.timestamp, snap.realm)
        bucket = int(snap.timestamp // HOUR)
        key = (snap.realm, snap.league, epoch, snap.provider, snap.category, bucket, int(snap.bundled))
        with self._lock, self.db:
            existing = None
            if merge:
                existing = self.db.execute(
                    "SELECT id FROM economy_snapshots WHERE realm=? AND league=? AND epoch=? AND provider=? "
                    "AND category=? AND bucket=? AND bundled=?", key).fetchone()
            if existing is not None:
                sid = int(existing[0])
                self.db.execute("UPDATE economy_snapshots SET ts=MAX(ts, ?), fetched_at=MAX(fetched_at, ?) WHERE id=?",
                                (float(snap.timestamp), float(snap.fetched_at), sid))
            else:
                self.db.execute("DELETE FROM economy_snapshots WHERE realm=? AND league=? AND epoch=? AND provider=? "
                                "AND category=? AND bucket=? AND bundled=?", key)
                cur = self.db.execute(
                    "INSERT INTO economy_snapshots(realm, league, epoch, provider, category, bucket, ts, fetched_at, "
                    "provenance, bundled) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (snap.realm, snap.league, epoch, snap.provider, snap.category, bucket, float(snap.timestamp),
                     float(snap.fetched_at), snap.provenance, int(snap.bundled)))
                sid = int(cur.lastrowid)
            rows = {}
            for s in snap.samples:
                extra = {}
                if s.change_pct is not None:
                    extra["chg"], extra["days"] = _dec_text(s.change_pct), s.change_days
                if s.spark:
                    extra["spark"] = list(s.spark)
                if s.variant:
                    extra["variant"] = s.variant
                if s.depth is not None:
                    extra["depth"] = _dec_text(s.depth)
                rows[s.item_id] = (sid, s.item_id, s.name, s.kind, s.quote, _dec_text(s.price), _dec_text(s.divine),
                                   _dec_text(s.volume), s.volume_unit, _dec_text(s.low), _dec_text(s.high),
                                   json.dumps(extra, separators=(",", ":")) if extra else "")
            self.db.executemany("INSERT OR REPLACE INTO economy_samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                list(rows.values()))
        return sid

    def delete_bundled(self) -> int:
        with self._lock, self.db:
            return self.db.execute("DELETE FROM economy_snapshots WHERE bundled=1").rowcount

    def prune(self, now: float | None = None, keep_hourly_days: int = KEEP_HOURLY_DAYS,
              keep_daily_days: int = KEEP_DAILY_DAYS) -> int:
        """Thin old live snapshots: hourly -> the first of each day -> gone. Returns rows removed."""
        now = time.time() if now is None else now
        hourly_cut, daily_cut = now - keep_hourly_days * DAY, now - keep_daily_days * DAY
        with self._lock, self.db:
            gone = self.db.execute("DELETE FROM economy_snapshots WHERE bundled=0 AND ts < ?", (daily_cut,)).rowcount
            gone += self.db.execute(
                "DELETE FROM economy_snapshots WHERE bundled=0 AND ts < ? AND id NOT IN ("
                " SELECT id FROM (SELECT id, MIN(ts) FROM economy_snapshots WHERE bundled=0 AND ts < ?"
                " GROUP BY realm, league, epoch, provider, category, CAST(ts / 86400 AS INTEGER)))",
                (hourly_cut, hourly_cut)).rowcount
        return gone

    # ---- reads
    @staticmethod
    def _sample(row: Sequence[Any]) -> MarketSample:
        (item_id, name, kind, quote, price, divine, volume, volume_unit, low, high, extra,
         provider, realm, league, cat, ts, fetched_at, provenance, bundled) = row
        try:
            more = json.loads(extra) if extra else {}
        except ValueError:
            more = {}
        return MarketSample(
            provider=provider, realm=realm, league=league, item_id=item_id, name=name, category=cat, kind=kind,
            quote=quote, price=to_decimal(price) or _ZERO, divine=to_decimal(divine), timestamp=float(ts),
            fetched_at=float(fetched_at), provenance=provenance, volume=to_decimal(volume),
            volume_unit=volume_unit, low=to_decimal(low), high=to_decimal(high),
            change_pct=to_decimal(more.get("chg")), change_days=int(more.get("days") or 0),
            spark=tuple(more.get("spark") or ()), variant=str(more.get("variant") or ""),
            depth=to_decimal(more.get("depth")), bundled=bool(bundled))

    def latest(self, league: str, lookback: float = QUOTE_LOOKBACK, realm: str = REALM) -> dict[str, MarketSample]:
        """Newest sample per item in the league's current epoch.

        Considers the newest snapshot of every provider/category plus everything observed within
        ``lookback`` of the league's newest observation, so items an hourly digest happened not to
        list keep their last price (with its own, older timestamp).
        """
        epoch = self.current_epoch(league, realm)
        with self._lock:
            newest = self.db.execute("SELECT MAX(ts) FROM economy_snapshots WHERE realm=? AND league=? AND epoch=?",
                                     (realm, league, epoch)).fetchone()[0]
            if newest is None:
                return {}
            rows = self.db.execute(
                f"SELECT {_SAMPLE_COLUMNS} FROM economy_samples s JOIN economy_snapshots n ON n.id = s.snapshot_id "
                "WHERE n.realm=? AND n.league=? AND n.epoch=? AND (n.ts >= ? OR n.id IN ("
                " SELECT id FROM (SELECT id, MAX(ts) FROM economy_snapshots WHERE realm=? AND league=? AND epoch=?"
                " GROUP BY provider, category, bundled))) ORDER BY n.bundled DESC, n.ts ASC, n.id ASC",
                (realm, league, epoch, float(newest) - lookback, realm, league, epoch)).fetchall()
        out: dict[str, MarketSample] = {}
        for row in rows:                    # bundled first, then oldest to newest: later rows win
            sample = self._sample(row)
            previous = out.get(sample.item_id)
            if previous is not None and not previous.bundled and sample.timestamp < previous.timestamp:
                continue
            out[sample.item_id] = sample
        return out

    def series(self, league: str, item_id: str, since: float | None = None, until: float | None = None,
               realm: str = REALM, include_bundled: bool = True) -> list[MarketSample]:
        """All samples of one item in the league's current epoch, oldest first."""
        epoch = self.current_epoch(league, realm)
        sql = (f"SELECT {_SAMPLE_COLUMNS} FROM economy_samples s JOIN economy_snapshots n ON n.id = s.snapshot_id "
               "WHERE s.item_id=? AND n.realm=? AND n.league=? AND n.epoch=?")
        args: list[Any] = [item_id, realm, league, epoch]
        if since is not None:
            sql, args = sql + " AND n.ts >= ?", args + [float(since)]
        if until is not None:
            sql, args = sql + " AND n.ts <= ?", args + [float(until)]
        if not include_bundled:
            sql += " AND n.bundled=0"
        with self._lock:
            rows = self.db.execute(sql + " ORDER BY n.ts ASC, n.id ASC", args).fetchall()
        return [self._sample(r) for r in rows]

    def last_fetch(self, league: str, category_id: str, realm: str = REALM) -> float | None:
        """When live data for this league/category was last obtained (None = never)."""
        with self._lock:
            row = self.db.execute("SELECT MAX(fetched_at) FROM economy_snapshots WHERE realm=? AND league=? AND "
                                  "category=? AND bundled=0 AND epoch=?",
                                  (realm, league, category_id, self.current_epoch(league, realm))).fetchone()
        return None if row[0] is None else float(row[0])

    def newest_live(self, league: str, realm: str = REALM) -> float | None:
        """Timestamp of the league's newest live (not bundled) observation in any epoch."""
        with self._lock:
            row = self.db.execute("SELECT MAX(ts) FROM economy_snapshots WHERE realm=? AND league=? AND bundled=0",
                                  (realm, league)).fetchone()
        return None if row[0] is None else float(row[0])

    def leagues_with_data(self, realm: str = REALM) -> list[str]:
        with self._lock:
            rows = self.db.execute("SELECT league, MAX(ts) FROM economy_snapshots WHERE realm=? GROUP BY league "
                                   "ORDER BY 2 DESC", (realm,)).fetchall()
        return [r[0] for r in rows]

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {"snapshots": self.db.execute("SELECT COUNT(*) FROM economy_snapshots").fetchone()[0],
                    "samples": self.db.execute("SELECT COUNT(*) FROM economy_samples").fetchone()[0]}


# -------------------------------------------------------------------------------- bundled dataset

@dataclass
class Bundle:
    """The dated offline dataset shipped in ``data/economy`` (snapshot.json + manifest.json)."""
    available: bool
    reason: str = ""
    fetched_at: float = 0.0
    date: str = ""
    checksum: str = ""
    leagues: list[League] = field(default_factory=list)
    snapshots: list[Snapshot] = field(default_factory=list)
    manifest: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"Bundled offline snapshot from {self.date}" if self.available else "No bundled snapshot"


def load_bundle(directory: Path | None = None, *, meta_only: bool = False) -> Bundle:
    """Read and verify the bundled dataset. Never raises: ``available=False`` + ``reason`` instead."""
    directory = directory or DATA_DIR
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        entry = manifest["files"]["snapshot.json"]
        raw = (directory / "snapshot.json").read_bytes()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return Bundle(False, f"bundled snapshot unreadable: {exc}")
    checksum = hashlib.sha256(raw).hexdigest()
    if checksum != entry.get("sha256"):
        return Bundle(False, "bundled snapshot does not match its manifest checksum", manifest=manifest)
    try:
        doc = json.loads(raw)
        fetched_at = float(doc["fetched_at"])
        bundle = Bundle(True, "", fetched_at, _iso_day(fetched_at), checksum, manifest=manifest,
                        leagues=[League(l["id"], l.get("label") or l["id"], bool(l.get("hardcore")),
                                        l.get("current"), "bundled") for l in doc.get("leagues", [])])
        if meta_only:
            return bundle
        for block in doc["snapshots"]:
            snap = Snapshot(block["provider"], block["league"], block["category"], float(block["timestamp"]),
                            float(block["timestamp"]), f"bundled:{bundle.date}", bundled=True)
            kind = category(block["category"]).kind
            for row in block["samples"]:
                snap.samples.append(MarketSample(
                    provider=snap.provider, realm=REALM, league=snap.league, item_id=row["id"], name=row["name"],
                    category=snap.category, kind=kind, quote=row["quote"], price=Decimal(row["price"]),
                    divine=to_decimal(row.get("divine")), timestamp=snap.timestamp, fetched_at=snap.timestamp,
                    provenance=snap.provenance, volume=to_decimal(row.get("volume")),
                    volume_unit=row.get("volume_unit", ""), low=to_decimal(row.get("low")),
                    high=to_decimal(row.get("high")), change_pct=to_decimal(row.get("chg")),
                    change_days=int(row.get("days") or 0), spark=tuple(row.get("spark") or ()),
                    variant=row.get("variant", ""), depth=to_decimal(row.get("depth")), bundled=True))
            bundle.snapshots.append(snap)
        return bundle
    except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
        return Bundle(False, f"bundled snapshot malformed: {exc!r}", manifest=manifest)


def _snapshot_block(snap: Snapshot) -> dict:
    rows = []
    for s in sorted(snap.samples, key=lambda s: s.item_id):
        row: dict[str, Any] = {"id": s.item_id, "name": s.name, "quote": s.quote, "price": _dec_text(s.price)}
        for key, value in (("divine", _dec_text(s.divine)), ("volume", _dec_text(s.volume)),
                           ("volume_unit", s.volume_unit), ("low", _dec_text(s.low)), ("high", _dec_text(s.high)),
                           ("chg", _dec_text(s.change_pct)), ("days", s.change_days or None),
                           ("spark", list(s.spark) or None), ("variant", s.variant),
                           ("depth", _dec_text(s.depth))):
            if value not in (None, ""):
                row[key] = value
        rows.append(row)
    return {"provider": snap.provider, "league": snap.league, "category": snap.category,
            "timestamp": snap.timestamp, "samples": rows}


# ---------------------------------------------------------------------------------------- engine

SETTINGS_DEFAULTS = {"league": "", "providers": list(DEFAULT_PROVIDER_ORDER)}


class Engine:
    """Facade used by tools. One shared instance per process: :func:`get_engine`.

    Thread-safe. Reads (``quotes``, ``value_of``, ``convert`` ...) never touch the network and always
    answer for the *selected* league from the history store (live data, else the bundled snapshot).
    """

    def __init__(self, *, store: HistoryStore | None = None, client: net.Client | None = None,
                 providers: Sequence[Provider] | None = None, settings: Any = None,
                 bundle_dir: Path | None | bool = None, clock: Callable[[], float] = time.time):
        self.clock = clock
        self.store = store or HistoryStore()
        self._client = client
        self._settings = settings if settings is not None else storage.get_settings().namespace("economy", SETTINGS_DEFAULTS)
        if providers is None:
            order = [n for n in self._settings.get_list("providers") if n in PROVIDERS] or list(DEFAULT_PROVIDER_ORDER)
            providers = [PROVIDERS[name]() for name in order]
        self.providers: list[Provider] = list(providers)
        self._lock = threading.RLock()
        self._generation = 0
        self._quotes_cache: tuple[Any, dict[str, MarketSample]] | None = None
        self._names: dict[str, str] | None = None
        self._configured: set[int] = set()
        self._leagues: list[League] | None = None
        self._last_error = ""
        self._last_attempt: float | None = None
        self._scheduler: RefreshScheduler | None = None
        self.discarded_refreshes = 0
        self.bundle = Bundle(False, "disabled") if bundle_dir is False else load_bundle(bundle_dir or None, meta_only=True)
        self._bundle_dir = bundle_dir
        self._import_bundle()

    # ---- plumbing
    @property
    def client(self) -> net.Client:
        client = self._client or net.default_client()
        if id(client) not in self._configured:
            self._configured.add(id(client))
            for name, spacing in PROVIDER_SPACING.items():
                client.configure_provider(name, min_interval=spacing, max_concurrent=2)
        return client

    def _import_bundle(self) -> None:
        """Copy the bundled snapshot into the store once per bundle version (rows flagged bundled)."""
        if not self.bundle.available or self.store.meta("bundle_checksum") == self.bundle.checksum:
            return
        full = load_bundle(self._bundle_dir or None)
        if not full.available:
            self.bundle = full
            return
        self.store.delete_bundled()
        for snap in full.snapshots:
            self.store.save(snap)
        self.store.set_meta("bundle_checksum", full.checksum)
        self._invalidate()

    def _invalidate(self) -> None:
        with self._lock:
            self._quotes_cache = None
            self._names = None

    def close(self) -> None:
        self.stop_auto_refresh()
        self.store.close()

    # ---- leagues
    def leagues(self, refresh: bool = False) -> list[League]:
        """Known leagues, best source first: trade API, poe.ninja, poe2scout, last stored list, bundle.

        ``refresh=False`` never touches the network (stored list or bundle). ``refresh=True`` blocks.
        """
        if refresh:
            errors = []
            for source in self.providers:
                try:
                    found = source.leagues(self.client)
                except (net.NetError, EconomyError) as exc:
                    errors.append(f"{source.name}: {exc}")
                    continue
                if found:
                    self._detect_resets(found)
                    self.store.set_meta("leagues", [[l.id, l.label, l.hardcore, l.current, l.source] for l in found])
                    with self._lock:
                        self._leagues = found
                    return list(found)
            self._last_error = "; ".join(errors) or "no provider lists leagues"
        with self._lock:
            if self._leagues is None:
                stored = self.store.meta("leagues") or []
                try:
                    self._leagues = [League(*row) for row in stored] or list(self.bundle.leagues)
                except TypeError:
                    self._leagues = list(self.bundle.leagues)
            return list(self._leagues)

    def _detect_resets(self, found: Sequence[League]) -> None:
        """A league name that vanished from the provider's list and is listed again (event rerun,
        recreated private league) is a new league instance: start a new epoch for it so history and
        trends never span both.

        Conservative on purpose: only lists from the same source are compared (providers list
        different sets of leagues), and the league's newest live observation must be more than a
        day old, so a provider hiccup that drops a league for one refresh cannot split its history.
        """
        previous = self.store.meta("leagues")
        if not previous or not found:
            return
        source = found[0].source
        before = {row[0] for row in previous if isinstance(row, list) and len(row) >= 5 and row[4] == source}
        if not before:
            return
        now = self.clock()
        for league in found:
            if league.id in before:
                continue
            newest = self.store.newest_live(league.id)
            if newest is not None and now - newest > DAY:
                self.store.mark_reset(league.id, now, f"league listed again by {source} after it had ended")
                self._invalidate()

    def league_groups(self, refresh: bool = False) -> dict[str, list[League]]:
        """Known leagues grouped official / private, the selected league always included."""
        return group_leagues(self.leagues(refresh), self._settings.get_str("league") or None)

    @property
    def league(self) -> str:
        """Selected league: the saved preference, else the first known league, else ``"Standard"``."""
        saved = self._settings.get_str("league")
        if saved:
            return saved
        known = self.leagues()
        return known[0].id if known else "Standard"

    def set_league(self, league: str) -> bool:
        """Select and persist a league. Outstanding refreshes for the old league are discarded when
        they finish; the auto-refresh thread is woken to fetch the new league. Returns True if changed."""
        league = str(league).strip()
        if not league:
            raise ValueError("league must not be empty")
        with self._lock:
            if league == self.league:
                return False
            self._generation += 1
            self._settings.set("league", league)
            self._invalidate()
            scheduler = self._scheduler
        if scheduler is not None:
            scheduler.wake()
        return True

    def mark_league_reset(self, league: str | None = None, at: float | None = None, reason: str = "") -> int:
        """Declare that a league keeping its name restarted (private league, event rerun). Trends,
        history and quotes from before ``at`` are no longer combined with newer data."""
        epoch = self.store.mark_reset(league or self.league, self.clock() if at is None else at, reason)
        self._invalidate()
        return epoch

    @staticmethod
    def categories(group: str | None = None) -> list[Category]:
        return [c for c in CATEGORIES if group is None or c.group == group]

    # ---- refresh
    def refresh(self, categories: Any = None, *, force: bool = False, league: str | None = None) -> RefreshReport:
        """Blocking. Fetch the given categories (default: every exchange category) for the selected
        league, trying providers in order, and store the snapshots.

        If the selected league changes while this runs, nothing is stored and ``report.discarded`` is
        True. A category fetched less than :data:`MIN_REFETCH` ago is skipped unless ``force``.
        """
        with self._lock:
            generation = self._generation
            league = league or self.league
            explicit = league != self.league
        report = RefreshReport(league, self.clock())
        pending: list[Snapshot] = []
        client = self.client
        for cat in expand_categories(categories):
            result = report.results[cat.id] = CategoryResult(cat.id)
            last = self.store.last_fetch(league, cat.id)
            if not force and last is not None and 0 <= report.started - last < MIN_REFETCH:
                result.skipped = True
                continue
            for source in self.providers:
                if not source.supports(cat):
                    continue
                try:
                    snap = source.fetch(league, cat, client=client, now=self.clock(), force=force)
                except (net.NetError, EconomyError) as exc:
                    result.errors[source.name] = str(exc) or type(exc).__name__
                    continue
                except Exception as exc:  # a provider changed shape: degrade, never crash the thread
                    log.exception("economy: %s failed on %s/%s", source.name, league, cat.id)
                    result.errors[source.name] = f"unexpected payload ({type(exc).__name__})"
                    continue
                result.provider, result.samples = source.name, len(snap.samples)
                pending.append(snap)
                break
            else:
                if not result.errors:
                    result.errors["-"] = "no provider covers this category"
        report.finished = self.clock()
        with self._lock:
            if not explicit and generation != self._generation:
                report.discarded = True
                self.discarded_refreshes += 1
                return report
            for snap in pending:
                self.store.save(snap)
            self._last_attempt = report.finished
            self._last_error = "" if report.ok else report.message
            if pending:
                self._invalidate()
        return report

    def backfill(self, hours: int = 24, *, league: str | None = None) -> int:
        """Blocking, explicit: load up to ``hours`` (max 72) earlier hourly GGG digests (about 1.5 MB
        each) into the history of the selected league. Returns the number of snapshots stored."""
        source = next((p for p in self.providers if isinstance(p, GGGExchangeProvider)), None)
        if source is None:
            raise ProviderError("backfill needs the ggg-exchange provider")
        with self._lock:
            generation, league = self._generation, league or self.league
        stored, newest = 0, source.latest_hour(self.clock())
        for step in range(max(0, min(int(hours), 72))):
            hour = newest - step * HOUR
            for cat in self.categories("exchange"):
                try:
                    snap = source.fetch(league, cat, client=self.client, now=self.clock(), hour=hour)
                except ProviderError:
                    continue
                with self._lock:
                    if generation != self._generation:
                        return stored
                    self.store.save(snap)
                stored += 1
        self._invalidate()
        return stored

    def refresh_async(self, callback: Callable[[RefreshReport], Any] | None = None, categories: Any = None, *,
                      force: bool = False, dispatch: Callable[..., Any] | None = None) -> threading.Thread:
        """Run :meth:`refresh` on a daemon thread. ``callback(report)`` is delivered through
        ``dispatch`` (pass ``GLib.idle_add`` from GTK code) and is NOT called for a discarded refresh."""
        def work():
            try:
                report = self.refresh(categories, force=force)
            except Exception:
                log.exception("economy: refresh failed")
                return
            if callback is not None and not report.discarded:
                _deliver(dispatch, callback, report)
        thread = threading.Thread(target=work, name="economy-refresh", daemon=True)
        thread.start()
        return thread

    def start_auto_refresh(self, callback: Callable[[RefreshReport], Any] | None = None, *,
                           interval: float = REFRESH_INTERVAL, categories: Any = None,
                           dispatch: Callable[..., Any] | None = None, immediate: bool = True) -> "RefreshScheduler":
        """Start (or replace) the background scheduler; see :class:`RefreshScheduler`."""
        self.stop_auto_refresh()
        scheduler = RefreshScheduler(self, callback, interval=interval, categories=categories,
                                     dispatch=dispatch, immediate=immediate)
        with self._lock:
            self._scheduler = scheduler
        scheduler.start()
        return scheduler

    def stop_auto_refresh(self) -> None:
        with self._lock:
            scheduler, self._scheduler = self._scheduler, None
        if scheduler is not None:
            scheduler.stop()

    # ---- quotes
    def _samples(self) -> dict[str, MarketSample]:
        with self._lock:
            key = (self.league, self._generation)
            if self._quotes_cache is None or self._quotes_cache[0] != key:
                self._quotes_cache = (key, self.store.latest(self.league))
                self._names = None
            return self._quotes_cache[1]

    def _quote(self, sample: MarketSample) -> Quote:
        age = max(0.0, self.clock() - sample.timestamp)
        return Quote(sample, age, sample.bundled or age > STALE_AFTER)

    def resolve(self, name: str) -> str | None:
        """Canonical item id for an id, display name or common short form (``"div"``, ``"ex"``).
        None when the item is unknown to both the current quotes and the bundled item index."""
        if not name:
            return None
        text = str(name).strip()
        samples = self._samples()
        if text in samples:
            return text
        lowered = text.lower()
        with self._lock:
            if self._names is None:
                names: dict[str, str] = {}
                for sample in samples.values():
                    names.setdefault(sample.name.lower(), sample.item_id)
                    if sample.variant:
                        names.setdefault(f"{sample.name} {sample.variant}".lower(), sample.item_id)
                self._names = names
            names = self._names
        if lowered in names:
            return names[lowered]
        if lowered in ALIASES:
            return ALIASES[lowered]
        index = item_index()
        if lowered in index.by_name:
            return index.by_name[lowered]["id"]
        if lowered in index.by_id or lowered in samples:
            return lowered
        slugged = slug(text)
        return slugged if slugged in samples or slugged in index.by_id else None

    def quote(self, name: str) -> Quote | None:
        """Newest quote of an item in the selected league, or None."""
        item_id = self.resolve(name)
        sample = self._samples().get(item_id) if item_id else None
        return self._quote(sample) if sample is not None else None

    def quotes(self, category_id: str | None = None, kind: str | None = None) -> list[Quote]:
        """All current quotes of the selected league, optionally one category / kind, by name."""
        wanted = {c.id for c in expand_categories(category_id)} if category_id else None
        out = [self._quote(s) for s in self._samples().values()
               if (wanted is None or s.category in wanted) and (kind is None or s.kind == kind)]
        return sorted(out, key=lambda q: q.name.lower())

    def status(self) -> Status:
        """Freshness of the selected league's data, with a ready-made ``label`` for the page header."""
        samples = self._samples()
        if not samples:
            return Status(self.league, "empty", None, None, (), 0, self._last_error, self._last_attempt)
        live = [s for s in samples.values() if not s.bundled]
        pool = live or list(samples.values())
        newest = max(s.timestamp for s in pool)
        age = max(0.0, self.clock() - newest)
        state = "bundled" if not live else ("stale" if age > STALE_AFTER else "live")
        providers = tuple(sorted({s.provider for s in pool}))
        return Status(self.league, state, newest, age, providers, len(samples), self._last_error, self._last_attempt)

    # ---- conversion and valuation
    def price_in(self, name: str, currency: str = DIVINE) -> Decimal | None:
        """Value of ONE ``name`` expressed in ``currency`` (any quoted item), or None if unknown."""
        item_id, currency_id = self.resolve(name), self.resolve(currency)
        if item_id is None or currency_id is None:
            return None
        if item_id == currency_id:
            return _ONE
        samples = self._samples()
        item, unit = samples.get(item_id), samples.get(currency_id)
        item_div = _ONE if item_id == DIVINE else (item.divine if item else None)
        unit_div = _ONE if currency_id == DIVINE else (unit.divine if unit else None)
        if item_div is None or unit_div is None or unit_div <= 0:
            return None
        return item_div / unit_div

    def convert(self, amount: Any, from_: str, to: str) -> Decimal | None:
        """``amount`` of ``from_`` expressed in ``to``; None (never 0) when either side has no quote."""
        qty, rate = to_decimal(amount), self.price_in(from_, to)
        return None if qty is None or rate is None else qty * rate

    def rates(self) -> dict[str, Decimal | None]:
        """Units of each core currency per ONE Divine Orb: ``{"divine": 1, "exalted": 536.6, ...}``."""
        return {cid: self.price_in(DIVINE, cid) for cid in CORE_CURRENCIES}

    def value_of(self, name: str, qty: Any = 1, currency: str = DIVINE) -> Valuation:
        """Value of a stack. Unknown items give ``known=False, total=None`` and a ``reason``."""
        quantity = to_decimal(qty)
        if quantity is None or quantity < 0:
            return Valuation(str(name), _ZERO, currency, False, reason="bad quantity")
        item_id = self.resolve(name)
        quote = self.quote(item_id) if item_id else None
        if quote is None and item_id != DIVINE:
            return Valuation(str(name), quantity, currency, False, item_id, reason="no quote")
        unit = self.price_in(item_id, currency)
        if unit is None:
            return Valuation(str(name), quantity, currency, False, item_id, quote=quote, reason=f"no {currency} rate")
        return Valuation(str(name), quantity, currency, True, item_id, unit, unit * quantity, quote)

    def value_stack(self, lines: Iterable[Any], currency: str = DIVINE) -> StackValuation:
        """Value many ``(name, quantity)`` lines (or a ``{name: quantity}`` mapping) at the current
        common snapshot. Unknown lines are counted, never added as zero."""
        if isinstance(lines, Mapping):
            lines = lines.items()
        valued = tuple(self.value_of(name, qty, currency) for name, qty in lines)
        known = [v for v in valued if v.known]
        stamps = [v.quote.timestamp for v in known if v.quote is not None]
        return StackValuation(currency, sum((v.total for v in known), _ZERO), valued, len(known),
                              len(valued) - len(known), min(stamps) if stamps else None,
                              sum(1 for v in known if v.stale))

    def add_manual_quote(self, name: str, price: Any, quote: str = DIVINE, *, at: float | None = None,
                         category_id: str | None = None) -> MarketSample:
        """Record a price the user observed (e.g. a rare sold through trade) for the selected league.

        Stored as provider ``"manual"``, kind :data:`KIND_MANUAL`, so it is never mistaken for an
        exchange or listing quote; it becomes the item's quote until a newer observation arrives.
        Raises ``ValueError`` for a non-positive price or a quote currency without a known rate.
        """
        value = to_decimal(price)
        if value is None or value <= 0:
            raise ValueError(f"price must be a positive number, got {price!r}")
        quote_id = self.resolve(quote)
        quote_div = self.price_in(quote_id, DIVINE) if quote_id else None
        if quote_id is None or quote_div is None:
            raise ValueError(f"no known rate for quote currency {quote!r}")
        text = str(name).strip()
        if not text:
            raise ValueError("name must not be empty")
        item_id = self.resolve(text) or slug(text)
        known = self._samples().get(item_id)
        index_entry = item_index().by_id.get(item_id) or {}
        cat = category_id or (known.category if known else "") or index_entry.get("category") or "other"
        display = known.name if known else index_entry.get("name") or text
        ts = self.clock() if at is None else float(at)
        with self._lock:
            league = self.league
        sample = MarketSample(provider=MANUAL, realm=REALM, league=league, item_id=item_id, name=display,
                              category=cat, kind=KIND_MANUAL, quote=quote_id, price=value,
                              divine=value * quote_div, timestamp=ts, fetched_at=self.clock(), provenance=MANUAL)
        snap = Snapshot(MANUAL, league, cat, ts, sample.fetched_at, MANUAL, [sample])
        self.store.save(snap, merge=True)
        self._invalidate()
        return sample

    # ---- history, trends, rankings
    def history(self, name: str, hours: float | None = None, quote: str | None = None) -> list[tuple[float, Decimal]]:
        """``(timestamp, price in quote)`` points of the selected league's current epoch, oldest first.
        ``quote`` defaults to divine (exalted for the Divine Orb itself). Points without a rate for the
        quote currency at that time are left out."""
        item_id = self.resolve(name)
        if item_id is None:
            return []
        quote_id = self._default_quote(item_id, quote)
        since = None if hours is None else self.clock() - hours * HOUR
        own = self.store.series(self.league, item_id, since)
        if quote_id == DIVINE:
            return [(s.timestamp, s.divine) for s in own if s.divine is not None]
        ref = [(s.timestamp, s.divine) for s in self.store.series(self.league, quote_id) if s.divine]
        out, cursor = [], 0
        for s in own:
            while cursor + 1 < len(ref) and ref[cursor + 1][0] <= s.timestamp:
                cursor += 1
            if s.divine is None or not ref:
                continue
            # nearest quote-currency observation at or before the point (else the first after it)
            out.append((s.timestamp, s.divine / ref[cursor][1]))
        return out

    def _default_quote(self, item_id: str, quote: str | None) -> str:
        if quote:
            return self.resolve(quote) or quote
        return EXALTED if item_id == DIVINE else DIVINE

    def change(self, name: str, hours: float = 24, quote: str | None = None) -> Change | None:
        """Percentage change over roughly ``hours``.

        Measured against the stored observation of the SAME league and epoch nearest to
        ``now - hours`` (accepted within half the window either side, at least 90 minutes); its exact
        time is returned as ``reference_timestamp``. When our own history cannot provide one, a
        provider-reported trend is returned instead (``source="provider"``); otherwise None.
        Bundled rows are never used as the reference for live data.
        """
        item_id = self.resolve(name)
        current = self._samples().get(item_id) if item_id else None
        if current is None:
            return None
        quote_id = self._default_quote(item_id, quote)
        points = self.history(item_id, None, quote_id)
        if not current.bundled:
            bundled_times = {s.timestamp for s in self.store.series(self.league, item_id) if s.bundled}
            points = [p for p in points if p[0] not in bundled_times]
        if points:
            now_ts, now_price = points[-1]
            target = now_ts - hours * HOUR
            tolerance = max(hours * HOUR / 2, 1.5 * HOUR)
            earlier = [p for p in points[:-1] if abs(p[0] - target) <= tolerance and p[0] < now_ts]
            if earlier:
                ref_ts, ref_price = min(earlier, key=lambda p: abs(p[0] - target))
                if ref_price > 0:
                    return Change(item_id, (now_price / ref_price - 1) * 100, now_price, ref_price, quote_id,
                                  now_ts, ref_ts, "history")
        if current.change_pct is not None and current.change_days and quote is None:
            price = current.divine if quote_id == DIVINE else self.price_in(item_id, quote_id)
            factor = 1 + current.change_pct / 100
            reference_ts = current.timestamp - current.change_days * DAY
            epochs = self.store.epochs(self.league)
            if epochs and reference_ts < epochs[-1][1]:
                return None         # the provider's window reaches back across a league reset
            if price is not None and factor > 0:
                return Change(item_id, current.change_pct, price, price / factor, quote_id, current.timestamp,
                              reference_ts, "provider", approximate=True)
        return None

    def sparkline(self, name: str, points: int = 24, hours: float = 7 * 24, quote: str | None = None) -> Sparkline:
        """Up to ``points`` values for a small chart: own history when it has at least 3 points in the
        window, else the provider's sparkline (as an index, 100 = start), else ``source="none"``."""
        item_id = self.resolve(name)
        current = self._samples().get(item_id) if item_id else None
        if current is None:
            return Sparkline((), "none")
        quote_id = self._default_quote(item_id, quote)
        series = self.history(item_id, hours, quote_id)
        if len(series) >= 3:
            start, end = series[0][0], series[-1][0]
            span = max(end - start, 1.0)
            buckets: dict[int, Decimal] = {}
            for ts, price in series:            # last value in each bucket wins
                buckets[min(points - 1, int((ts - start) / span * points))] = price
            return Sparkline(tuple(float(buckets[i]) for i in sorted(buckets)), "history", start, end, quote_id)
        epochs = self.store.epochs(self.league)
        spans_reset = bool(epochs) and current.timestamp - current.change_days * DAY < epochs[-1][1]
        if current.spark and not spans_reset:
            values = tuple(100.0 + p for p in current.spark)
            return Sparkline(values, "provider", current.timestamp - current.change_days * DAY, current.timestamp, quote_id)
        return Sparkline((), "none", quote=quote_id)

    def volatility(self, name: str, hours: float = 7 * 24) -> Decimal | None:
        """Standard deviation of step-to-step relative price changes in the window (0.05 = 5 %).
        None with fewer than 4 history points and no provider sparkline."""
        item_id = self.resolve(name)
        if item_id is None:
            return None
        series = [float(p) for _, p in self.history(item_id, hours)]
        if len(series) < 4:
            current = self._samples().get(item_id)
            series = [100.0 + p for p in current.spark] if current is not None and len(current.spark) >= 4 else []
        return volatility(series)

    def rankings(self, by: str = "value", category_id: str | None = None, *, limit: int | None = None,
                 descending: bool = True, hours: float = 24, kind: str | None = None) -> list[tuple[Quote, Decimal | None]]:
        """Quotes sorted by a metric: ``"value"`` (divine), ``"volume"``, ``"change"`` (percent over
        ``hours``), ``"volatility"`` or ``"name"``. Returns ``(quote, metric)``; unknown metrics last."""
        metrics: dict[str, Callable[[Quote], Any]] = {
            "value": lambda q: q.divine,
            "volume": lambda q: q.volume if q.sample.volume_unit == DIVINE else None,
            "change": lambda q: getattr(self.change(q.item_id, hours), "percent", None),
            "volatility": lambda q: self.volatility(q.item_id),
            "name": lambda q: None,
        }
        if by not in metrics:
            raise ValueError(f"unknown ranking {by!r}; valid: {', '.join(metrics)}")
        rows = [(q, metrics[by](q)) for q in self.quotes(category_id, kind)]
        if by == "name":
            rows.sort(key=lambda r: r[0].name.lower(), reverse=not descending)
        else:
            known = sorted((r for r in rows if r[1] is not None), key=lambda r: r[1], reverse=descending)
            rows = known + [r for r in rows if r[1] is None]
        return rows[:limit] if limit else rows

    def opportunities(self, budget: Any, currency: str = EXALTED, category_id: str | None = None, *,
                      limit: int | None = 20, min_return: Decimal = _ZERO) -> list["Opportunity"]:
        """Rank exchange quotes whose hourly low/high range leaves room for a flip.

        Buys at the window's lowest price and sells at its highest, both converted to ``currency``,
        with whole-unit lots, never more items than the market depth (fewest items on offer in the
        window) when it is known. This is a range of *completed* exchange ratios within one hour, not
        an order book: treat the result as a screening list (see docs/dev/economy.md for the score).

        Ranges with an end further than :data:`MAX_RANGE_FACTOR` from the hour's volume-weighted
        price are skipped: GGG's digests record single extreme trades (a Divine Orb exchanged 1:1
        for an Exalted Orb in the 2026-11-30 01:00 UTC digest), which are not repeatable prices.
        """
        funds = to_decimal(budget)
        if funds is None or funds <= 0:
            return []
        currency_id = self.resolve(currency) or currency
        found = []
        for q in self.quotes(category_id, KIND_EXCHANGE):
            s = q.sample
            if s.low is None or s.high is None or s.high <= s.low or s.item_id == currency_id:
                continue
            if s.low * MAX_RANGE_FACTOR < s.price or s.high > s.price * MAX_RANGE_FACTOR:
                continue
            rate = self.price_in(s.quote, currency_id)
            if rate is None:
                continue
            buy = Rate(s.item_id, currency_id, s.low * rate)
            sell = Rate(s.item_id, currency_id, s.high * rate)
            result = flip(funds, buy, sell, max_quantity=s.depth if s.depth else None)
            if result.quantity <= 0 or result.return_pct is None or result.return_pct < min_return:
                continue
            volume_value = None if s.volume is None or s.volume_unit != DIVINE else self.convert(s.volume, DIVINE, currency_id)
            vol = self.volatility(s.item_id)
            liq = liquidity(volume_value, result.spent)
            found.append(Opportunity(q, result, liq, vol, opportunity_score(result.return_pct, liq, vol), s.depth))
        found.sort(key=lambda o: o.score, reverse=True)
        return found[:limit] if limit else found

    def investments(self, category_id: str | None = None, *, limit: int | None = 50, hours: float = 72,
                    position: Any = 10, kind: str | None = KIND_EXCHANGE) -> list["Investment"]:
        """"Top 50 Early League Investment": quotes that are appreciating, ranked by
        :func:`investment_score` (trend x liquidity x stability, see docs/dev/economy.md).

        ``hours`` is the trend window (own history first, else the provider trend; never across a
        league reset). ``position`` is the notional stake in Divine Orbs used for the liquidity
        factor. Items without a known upward trend are left out, never ranked as zero-change."""
        stake = to_decimal(position) or _ONE
        found = []
        for q in self.quotes(category_id, kind):
            if q.divine is None or q.item_id == DIVINE:
                continue
            change = self.change(q.item_id, hours)
            if change is None or change.percent <= 0:
                continue
            volume = q.volume if q.sample.volume_unit == DIVINE else None
            liq = liquidity(volume, stake)
            vol = self.volatility(q.item_id)
            found.append(Investment(q, change, liq, vol, investment_score(change.percent, liq, vol)))
        found.sort(key=lambda i: (i.score, i.change.percent), reverse=True)
        return found[:limit] if limit else found


def _deliver(dispatch: Callable[..., Any] | None, callback: Callable[..., Any], *args: Any) -> None:
    def run() -> bool:
        try:
            callback(*args)
        except Exception:
            log.exception("economy: callback failed")
        return False                      # GLib.idle_add: run once
    if dispatch is None:
        run()
    else:
        dispatch(run)


class RefreshScheduler:
    """Background refresh loop: refresh now (optional), then every ``interval`` seconds, and at once
    when the selected league changes. GTK-free: pass ``dispatch=GLib.idle_add`` so ``callback(report)``
    runs on the main loop. Reports of refreshes overtaken by a league change are never delivered."""

    def __init__(self, engine: Engine, callback: Callable[[RefreshReport], Any] | None = None, *,
                 interval: float = REFRESH_INTERVAL, categories: Any = None,
                 dispatch: Callable[..., Any] | None = None, immediate: bool = True):
        self.engine, self.callback, self.dispatch = engine, callback, dispatch
        self.interval, self.categories, self.immediate = max(1.0, float(interval)), categories, immediate
        self.runs = 0
        self.last_report: RefreshReport | None = None
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._loop, name="economy-scheduler", daemon=True)

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> None:
        """Refresh as soon as possible (used on league change and by a manual Refresh button)."""
        self._wake.set()

    def stop(self, timeout: float | None = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout)

    def _loop(self) -> None:
        if not self.immediate:
            self._wake.wait(self.interval)
        while not self._stop.is_set():
            self._wake.clear()
            try:
                report = self.engine.refresh(self.categories)
            except Exception:
                log.exception("economy: scheduled refresh failed")
                report = None
            self.runs += 1
            if report is not None:
                self.last_report = report
                if self.callback is not None and not report.discarded and not self._stop.is_set():
                    _deliver(self.dispatch, self.callback, report)
                if report.discarded:
                    continue              # the league changed mid-flight: fetch the new one now
            self._wake.wait(self.interval)


_ENGINE: Engine | None = None
_ENGINE_LOCK = threading.Lock()


def get_engine() -> Engine:
    """The process-wide :class:`Engine` (created on first use; cheap, no network)."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = Engine()
        return _ENGINE


def set_engine(engine: Engine | None) -> Engine | None:
    """Swap the shared engine (tests). Returns the previous one."""
    global _ENGINE
    with _ENGINE_LOCK:
        previous, _ENGINE = _ENGINE, engine
        return previous


# -------------------------------------------------------------------------- flipping / investment

ITEM_PRICE = "currency_per_item"     # e.g. "10 exalted for 1 item"
ITEMS_PER_CURRENCY = "items_per_currency"   # the reverse way round: "0.1 item for 1 exalted"


@dataclass(frozen=True)
class Rate:
    """A directed exchange rate: ``price`` units of ``quote`` for ONE ``base``."""
    base: str
    quote: str
    price: Decimal

    def __post_init__(self):
        price = to_decimal(self.price)
        if price is None or price <= 0:
            raise DirectionError(f"rate {self.base}/{self.quote} needs a positive price, got {self.price!r}")
        object.__setattr__(self, "price", price)

    def inverse(self) -> "Rate":
        return Rate(self.quote, self.base, _ONE / self.price)

    def oriented(self, base: str, quote: str) -> "Rate":
        """This rate expressed as ``quote`` per ``base``; DirectionError if it is another pair."""
        if (self.base, self.quote) == (base, quote):
            return self
        if (self.base, self.quote) == (quote, base):
            return self.inverse()
        raise DirectionError(f"rate {self.base}/{self.quote} is not a {base}/{quote} quote")


@dataclass(frozen=True)
class FlipResult:
    """Outcome of buying with a budget and selling everything bought. Amounts are in ``currency``."""
    item: str
    currency: str
    budget: Decimal
    buy_price: Decimal          # currency paid per item (normalised direction)
    sell_price: Decimal         # currency received per item (normalised direction)
    lot_size: Decimal
    lots: Decimal
    quantity: Decimal           # items bought = lots * lot_size
    spent: Decimal
    leftover: Decimal           # budget not spent because lots are whole
    proceeds: Decimal
    profit: Decimal             # gross: proceeds - spent
    return_pct: Decimal | None  # gross profit / spent * 100; None when nothing was affordable
    gold_cost: Decimal | None   # reported separately, never netted against profit
    inverted: tuple[str, ...]   # which inputs arrived in the reverse direction: "buy", "sell"

    @property
    def profitable(self) -> bool:
        return self.profit > 0


def flip(budget: Any, buy: Rate, sell: Rate, *, lot_size: Any = 1, gold_per_item: Any = None,
         max_quantity: Any = None) -> FlipResult:
    """Flip maths with explicit direction.

    The pair is defined by ``buy``: its quote currency if it is priced per item. ``sell`` may arrive
    either way round (``Rate(item, currency, 12)`` or ``Rate(currency, item, 1/12)``); it is put
    into the same orientation before anything is computed, so a reverse quote cannot flip the sign of
    the projected profit. A ``sell`` for a different pair raises :class:`DirectionError`.
    To pass a *buy* quote the reverse way round use :func:`flip_profit` with ``buy_direction``.

    ``max_quantity`` caps the items bought (market depth); the cap is rounded down to whole lots.
    ``gold_per_item`` is reported as ``gold_cost`` and never subtracted from the currency profit.
    """
    funds, lot = to_decimal(budget), to_decimal(lot_size)
    cap = to_decimal(max_quantity)
    if max_quantity is not None and (cap is None or cap < 0):
        raise ValueError(f"max_quantity must be a non-negative number, got {max_quantity!r}")
    if funds is None or funds < 0:
        raise ValueError(f"budget must be a non-negative number, got {budget!r}")
    if lot is None or lot <= 0:
        raise ValueError(f"lot_size must be positive, got {lot_size!r}")
    item, currency = buy.base, buy.quote
    if item == currency:
        raise DirectionError("buy rate must name two different items")
    inverted = () if (sell.base, sell.quote) == (item, currency) else ("sell",)
    sell_price = sell.oriented(item, currency).price
    lots = (funds / (buy.price * lot)).to_integral_value(rounding=ROUND_FLOOR)
    if cap is not None:
        lots = min(lots, (cap / lot).to_integral_value(rounding=ROUND_FLOOR))
    quantity = lots * lot
    spent = quantity * buy.price
    proceeds = quantity * sell_price
    gold = to_decimal(gold_per_item)
    return FlipResult(item, currency, funds, buy.price, sell_price, lot, lots, quantity, spent, funds - spent,
                      proceeds, proceeds - spent, (proceeds - spent) / spent * 100 if spent > 0 else None,
                      None if gold is None else gold * quantity, inverted)


def flip_profit(budget: Any, buy_price: Any, sell_price: Any, *, lot_size: Any = 1,
                buy_direction: str = ITEM_PRICE, sell_direction: str = ITEM_PRICE,
                item: str = "item", currency: str = "currency", gold_per_item: Any = None,
                max_quantity: Any = None) -> FlipResult:
    """:func:`flip` for bare numbers. Each price states its direction: :data:`ITEM_PRICE` (currency
    per item, the default) or :data:`ITEMS_PER_CURRENCY`. ``flip_profit(1000, 10, 12)`` -> quantity
    100, proceeds 1200, profit 200, return 20 %."""
    def rate(price: Any, direction: str, label: str) -> tuple[Rate, bool]:
        if direction == ITEM_PRICE:
            return Rate(item, currency, price), False
        if direction == ITEMS_PER_CURRENCY:
            return Rate(currency, item, price).inverse(), True
        raise DirectionError(f"{label}_direction must be {ITEM_PRICE!r} or {ITEMS_PER_CURRENCY!r}")
    buy, buy_inverted = rate(buy_price, buy_direction, "buy")
    sell, sell_inverted = rate(sell_price, sell_direction, "sell")
    result = flip(budget, buy, sell, lot_size=lot_size, gold_per_item=gold_per_item, max_quantity=max_quantity)
    flags = tuple(n for n, f in (("buy", buy_inverted), ("sell", sell_inverted)) if f)
    return replace(result, inverted=flags)


def affordable_quantity(budget: Any, price: Any, lot_size: Any = 1) -> Decimal:
    """Whole lots a budget buys, in items: ``floor(budget / (price * lot)) * lot``."""
    return flip_profit(budget, price, price, lot_size=lot_size).quantity


def liquidity(volume_value: Decimal | None, position_value: Decimal | None) -> Decimal | None:
    """How many times the observed window's traded value covers a position, capped at 1.
    1 = the market traded at least the position's value in the window; None when unknown."""
    if volume_value is None or position_value is None or position_value <= 0:
        return None
    return max(_ZERO, min(_ONE, volume_value / position_value))


def volatility(series: Sequence[Any]) -> Decimal | None:
    """Population standard deviation of step-to-step relative changes of a price series
    (0.05 = prices typically move 5 % between observations). None with fewer than 4 points."""
    values = [float(v) for v in series if v is not None and float(v) > 0]
    if len(values) < 4:
        return None
    steps = [b / a - 1 for a, b in zip(values, values[1:])]
    result = statistics.pstdev(steps)
    return to_decimal(round(result, 6)) if math.isfinite(result) else None


MAX_RANGE_FACTOR = Decimal(2)        # opportunities(): low/high further than 2x from the price = outlier trade
SCORE_RETURN_CAP = Decimal(20)       # a 20 % gross return already earns the full return factor
SCORE_UNKNOWN_FACTOR = Decimal("0.5")   # unknown liquidity / volatility: neither rewarded nor zeroed
SCORE_VOLATILITY_HALF = Decimal("0.10")  # 10 % step volatility halves the stability factor
RISK_VOLATILITY_HIGH, RISK_VOLATILITY_LOW = Decimal("0.15"), Decimal("0.05")
RISK_LIQUIDITY_LOW, RISK_LIQUIDITY_HIGH = Decimal("0.25"), Decimal("0.75")


def opportunity_score(return_pct: Decimal | None, liquidity_ratio: Decimal | None,
                      volatility_value: Decimal | None) -> Decimal:
    """Screening score 0-100 = 100 x R x L x S (our own documented formula, not the Windows one).

    * R = min(return %, 20) / 20, 0 for a loss
    * L = liquidity ratio (:func:`liquidity`), 0.5 when unknown
    * S = 1 / (1 + volatility / 0.10), 0.5 when unknown
    """
    if return_pct is None or return_pct <= 0:
        return _ZERO
    r = min(return_pct, SCORE_RETURN_CAP) / SCORE_RETURN_CAP
    l = SCORE_UNKNOWN_FACTOR if liquidity_ratio is None else liquidity_ratio
    s = SCORE_UNKNOWN_FACTOR if volatility_value is None else _ONE / (_ONE + volatility_value / SCORE_VOLATILITY_HALF)
    return (100 * r * l * s).quantize(Decimal("0.1"))


@dataclass(frozen=True)
class Opportunity:
    quote: Quote
    flip: FlipResult
    liquidity: Decimal | None
    volatility: Decimal | None
    score: Decimal
    depth: Decimal | None = None        # fewest items on offer in the window, when the provider says

    @property
    def risk(self) -> str:
        """"high" when the price moves a lot (volatility >= 0.15) or the market traded less than a
        quarter of the position (liquidity < 0.25); "unknown" when neither is known; else "low"
        (volatility < 0.05 and liquidity >= 0.75) or "medium"."""
        if self.volatility is None and self.liquidity is None:
            return "unknown"
        if (self.volatility is not None and self.volatility >= RISK_VOLATILITY_HIGH) or                 (self.liquidity is not None and self.liquidity < RISK_LIQUIDITY_LOW):
            return "high"
        if self.volatility is not None and self.volatility < RISK_VOLATILITY_LOW and                 self.liquidity is not None and self.liquidity >= RISK_LIQUIDITY_HIGH:
            return "low"
        return "medium"

    @property
    def confidence(self) -> str:
        """"high" when liquidity and volatility are both known and the quote is fresh, "low" when the
        quote is stale/bundled or both are unknown, else "medium"."""
        known = (self.liquidity is not None) + (self.volatility is not None)
        if self.quote.stale or known == 0:
            return "low"
        return "high" if known == 2 else "medium"


INVEST_TREND_CAP = Decimal(50)       # +50 % over the window already earns the full trend factor


def investment_score(change_pct: Decimal | None, liquidity_ratio: Decimal | None,
                     volatility_value: Decimal | None) -> Decimal:
    """Investment score 0-100 = 100 x T x L x S (our own documented formula).

    * T = min(change %, 50) / 50, 0 for a flat or falling price
    * L = :func:`liquidity` of the window's traded value against the stake, 0.5 when unknown
    * S = 1 / (1 + volatility / 0.10), 0.5 when unknown (a steady climb beats a spike)
    """
    if change_pct is None or change_pct <= 0:
        return _ZERO
    t = min(change_pct, INVEST_TREND_CAP) / INVEST_TREND_CAP
    l = SCORE_UNKNOWN_FACTOR if liquidity_ratio is None else liquidity_ratio
    s = SCORE_UNKNOWN_FACTOR if volatility_value is None else _ONE / (_ONE + volatility_value / SCORE_VOLATILITY_HALF)
    return (100 * t * l * s).quantize(Decimal("0.1"))


@dataclass(frozen=True)
class Investment:
    quote: Quote
    change: Change
    liquidity: Decimal | None
    volatility: Decimal | None
    score: Decimal


# ------------------------------------------------------------------------- maintenance (dev only)

def build_item_index(client: net.Client, league: str) -> list[dict]:
    """Live: id/name/category/metadata rows for every exchange item poe2scout lists in ``league``."""
    scout, rows = Poe2ScoutProvider(), {}
    for cat in CATEGORIES:
        if cat.group != "exchange":
            continue
        page, pages = 1, 1
        while page <= pages:
            data = client.get_json(scout.category_url(league, cat, page), provider=scout.name, ttl=HOUR).data
            pages = int(data.get("Pages") or 1)
            for item in data["Items"]:
                if item.get("ApiId") and item.get("Text"):
                    rows.setdefault(item["ApiId"], {"id": item["ApiId"], "name": item["Text"], "category": cat.id,
                                                    "metadata": item.get("BaseItemTypeId") or ""})
            page += 1
    return sorted(rows.values(), key=lambda r: (r["category"], r["id"]))


def build_bundle(directory: Path, leagues: Sequence[str], *, client: net.Client | None = None,
                 patch: str = "", now: float | None = None) -> dict:
    """Live (dev tool, ``python3 -m core.economy bundle``): fetch every category for ``leagues`` and
    write items.json, snapshot.json and manifest.json into ``directory``. Returns the manifest."""
    client = client or net.default_client()
    for name, spacing in PROVIDER_SPACING.items():
        client.configure_provider(name, min_interval=spacing, max_concurrent=1)
    now = time.time() if now is None else now
    directory.mkdir(parents=True, exist_ok=True)
    ninja, scout = PoeNinjaProvider(), Poe2ScoutProvider()
    items = build_item_index(client, leagues[0])
    index = {r["id"] for r in items}
    known = ninja.leagues(client)
    blocks, failures = [], []
    for league in leagues:
        for cat in CATEGORIES:
            for source in (ninja, scout):
                if not source.supports(cat):
                    continue
                try:
                    snap = source.fetch(league, cat, client=client, now=now)
                except (net.NetError, EconomyError) as exc:
                    failures.append(f"{league}/{cat.id}/{source.name}: {exc}")
                    continue
                for s in snap.samples:      # names for items only poe.ninja lists
                    if cat.group == "exchange" and s.item_id not in index:
                        index.add(s.item_id)
                        items.append({"id": s.item_id, "name": s.name, "category": cat.id, "metadata": ""})
                blocks.append(_snapshot_block(snap))
                break
    files = {}
    payloads = {
        "items.json": {"format": 1, "fetched_at": now, "league": leagues[0],
                       "items": sorted(items, key=lambda r: (r["category"], r["id"]))},
        "snapshot.json": {"format": 1, "fetched_at": now, "realm": REALM,
                          "leagues": [{"id": l.id, "label": l.label, "hardcore": l.hardcore} for l in known],
                          "snapshots": blocks},
    }
    for filename, payload in payloads.items():
        raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        storage.atomic_write(directory / filename, raw)
        files[filename] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    manifest = {
        "area": "economy", "format": 1, "realm": REALM, "locale": "en", "patch": patch,
        "fetched": _iso_day(now), "fetched_at": now, "leagues": list(leagues), "files": files,
        "sources": [
            {"name": "poe.ninja", "url": "https://poe.ninja/poe2/api/economy/exchange/current/overview",
             "use": "exchange categories in snapshot.json"},
            {"name": "poe2scout", "url": "https://api.poe2scout.com/swagger",
             "use": "items.json (ids, names, metadata ids), uniques and categories poe.ninja lacks"},
            {"name": "poe.ninja", "url": f"{ninja.BASE}/data/index-state", "use": "league list"},
        ],
        "redistribution": "Market prices are facts aggregated by third parties from GGG's Currency Exchange and "
                          "trade listings; item names are (c) Grinding Gear Games. Bundled as a dated offline "
                          "fallback with attribution; neither site publishes a licence for its data, so remove or "
                          "replace on request. poe2scout's code is MIT. Not affiliated with GGG.",
        "failures": failures,
    }
    storage.atomic_write_json(directory / "manifest.json", manifest)
    return manifest


def _main(argv: Sequence[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="python3 -m core.economy", description="Economy engine dev tool")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bundle", help="LIVE: rebuild data/economy (items, snapshot, manifest)")
    b.add_argument("leagues", nargs="+")
    b.add_argument("--patch", default="")
    b.add_argument("--dir", default=str(DATA_DIR))
    r = sub.add_parser("refresh", help="LIVE: refresh the selected league and print the status")
    r.add_argument("--league")
    r.add_argument("--force", action="store_true")
    sub.add_parser("status", help="offline: selected league, status and core rates")
    args = parser.parse_args(argv)
    if args.cmd == "bundle":
        manifest = build_bundle(Path(args.dir), args.leagues, patch=args.patch)
        print(json.dumps({k: manifest[k] for k in ("fetched", "leagues", "files", "failures")}, indent=1))
        return 0
    engine = get_engine()
    if args.cmd == "refresh":
        if args.league:
            engine.set_league(args.league)
        report = engine.refresh(force=args.force)
        print(report.message)
        for cid, result in report.results.items():
            print(f"  {cid:14} {result.provider or '-':13} {result.samples:4}  {result.errors or ''}")
    print(engine.league, "|", engine.status().label)
    print({k: fmt_amount(v) for k, v in engine.rates().items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
