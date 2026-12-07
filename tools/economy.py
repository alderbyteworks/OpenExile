"""Economy family: Economy Overlay (ECO-02), PoE2MT.com Economy, Heatmap (ECO-06) and
Investment / Currency Flipping (ECO-05, AUX-03).

All prices come from the shared Economy Engine (``core.economy``): live provider data when a refresh has
succeeded, else the bundled offline snapshot, always labelled with its source and age. The top half of
this module is GTK-free (rows, rankings, heatmap aggregation, market analysis, links) and is tested in
``tests/test_economy_ui.py``; the bottom half holds the four pages.

Economy Overlay and Investment follow the Windows overlays: wrapping category chips, a slim one-line data
status next to Refresh, item pictures, a footer with the show / hide key. Nothing here calls GGG: prices
come from poe.ninja and PoE2Scout (plus this app's stored snapshots), so the screens show what those feeds
really carry:

* Chips: one per engine category that has prices in the league, plus three that the feeds do not serve
  as a category (``SUBSETS``): Alloys (part of Verisium), Unique Charms (part of Unique Flasks) and Vaal
  Currency (PoE2Scout's Vaal + Incursion, which poe.ninja files under Currency). Non-unique Precursor
  Tablets have no price source and therefore no chip.
* Volume is the provider's own figure with its unit: Divine value traded in poe.ninja's latest window
  (length not published), items in PoE2Scout's current daily log, or listings for uniques. There is no
  separate hourly / 24 h volume in what the engine stores, so there is one Volume column.
* 30 d change exists only from our own history (the feeds carry 7 daily points); the Investment table
  shows the 30d column once any row has it.

Own formulas (documented here because the Windows ones are not published):

* 24 h / 7 d / 30 d change: the engine's own-history change when it has an identified reference
  observation; otherwise the provider trend (7 d) and, for 24 h, the last step of the provider's daily
  sparkline. Every derived value is flagged in ``EcoRow.change_sources``.
* Liquidity 0-100: ``100 x log10(1 + traded divines) / log10(1 + 500)`` for exchange data (500 div traded
  in the provider window = fully liquid); for unique listings ``80 x log10(1 + listings) / log10(1 + 200)``
  (listings are offers, not trades, so they never reach 100).
* Risk 0-100: ``100 x (0.65 x min(volatility / 0.25, 1) + 0.35 x (1 - liquidity/100))``; unknown parts
  count as 0.5.
* Confidence 0-100: ``100 x (0.4 x freshness + 0.35 x liquidity/100 + 0.25 x history)`` with freshness
  1 live / 0.6 stale / 0.4 bundled and history 1 for >= 7 points, 0.5 for some, 0 for none.
* Score 0-100: ``100 x (0.40 x T7 + 0.10 x T24 + 0.30 x liquidity + 0.20 x (1 - risk))`` where
  ``T7 = (clamp(7d %, -50, 50) / 50 + 1) / 2`` and ``T24`` the same with +-20 %.
* Conclusion: risk >= 70 -> Risky (Weak candidate below score 30); score >= 75 with confidence >= 60 ->
  Strong candidate; score >= 60 -> Worth watching; score < 40 or 7 d <= -20 % -> Weak candidate; else
  Neutral. Lists sort by conclusion, then score (descending), as on Windows.
* Heatmap tile colour: volume-weighted mean of item changes (each clipped to +-200 % so a single
  thin-market spike cannot paint a whole category); tile area ~ sqrt(traded volume).
"""
from __future__ import annotations

import math
import threading
import time
import urllib.parse
import weakref
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Iterable, Sequence

from core import economy as eco

KEYS = ("Economy Overlay", "PoE2MT.com Economy", "Heatmap", "Investment")

POE2MT_ECONOMY_URL = "https://poe2mt.com/economy"
POE2DB_BASE = "https://poe2db.tw/us/"

UNIT_OPTIONS = (("adaptive", "Adaptive"), ("divine", "Divine"), ("exalted", "Exalted"), ("chaos", "Chaos"))
UNIT_SHORT = {eco.DIVINE: "div", eco.EXALTED: "ex", eco.CHAOS: "chaos"}
UNIT_ORDER = (eco.DIVINE, eco.CHAOS, eco.EXALTED)      # most valuable first (PoE2: 1 div > 1 chaos > 1 ex)

SCOPE_ITEMS, SCOPE_UNIQUES, SCOPE_ALL, SCOPE_INVEST = "item-ranking", "unique-ranking", "all", "investment"
SCOPE_TITLES = {
    SCOPE_ITEMS: ("Item Ranking", "All non-currency and non-unique categories combined"),
    SCOPE_UNIQUES: ("Unique Ranking", "All unique categories combined"),
    SCOPE_ALL: ("All", "Every priced item across all categories"),
    SCOPE_INVEST: ("Top 50 Early League Investment", "Appreciating items ranked by trend, liquidity and stability"),
}
TOP_OPTIONS = ((50, "Top 50"), (100, "Top 100"), (300, "Top 300"), (0, "All"))
TIMEFRAMES = (("24h", "24 h"), ("7d", "7 days"), ("30d", "30 days"))

CONCLUSIONS = ("Strong candidate", "Worth watching", "Neutral", "Risky", "Weak candidate")
CONCLUSION_RANK = {name: index for index, name in enumerate(CONCLUSIONS)}

LIQ_FULL_DIVINE = 500.0
LIQ_FULL_LISTINGS = 200.0
HEAT_CLIP = 200.0


# ------------------------------------------------------------------------------------- helpers

def _f(value: Any) -> float | None:
    """Decimal / number -> finite float, else None (missing is never 0)."""
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def category_label(category_id: str) -> str:
    try:
        return eco.category(category_id).label
    except KeyError:
        return category_id


def poe2db_url(name: str) -> str:
    """PoE2DB page of an item: ``https://poe2db.tw/us/Divine_Orb``."""
    text = (name or "").strip().replace(" ", "_")
    return POE2DB_BASE + urllib.parse.quote(text, safe="_'-")


def trade_url(league: str, row: "EcoRow") -> str:
    """Official trade site: a name search for uniques, the Currency Exchange for exchange goods."""
    from core import trade
    if row.kind == eco.KIND_LISTING:
        query: dict[str, Any] = {"status": {"option": "online"}, "name": row.name}
        if row.variant:
            query["type"] = row.variant
        return trade.query_url(league, {"query": query, "sort": {"price": "asc"}})
    return trade.exchange_url(league)


def adaptive_unit(divine: float | None, rates: dict[str, Any]) -> str:
    """Largest core currency in which the price is at least 1 (div, then chaos, then ex)."""
    if divine is None:
        return eco.DIVINE
    for unit in UNIT_ORDER:
        rate = _f(rates.get(unit)) if unit != eco.DIVINE else 1.0
        if rate and divine * rate >= 1:
            return unit
    return eco.EXALTED


def price_in_unit(row: "EcoRow", unit: str) -> float | None:
    return {eco.DIVINE: row.divine, eco.EXALTED: row.exalted, eco.CHAOS: row.chaos}.get(unit)


def display_price(row: "EcoRow", unit_mode: str, rates: dict[str, Any]) -> tuple[float | None, str]:
    """(amount, unit id) for the Value column under the Adaptive / Divine / Exalted / Chaos switch."""
    unit = adaptive_unit(row.divine, rates) if unit_mode == "adaptive" else unit_mode
    return price_in_unit(row, unit), unit


def spark_step_change(spark: Sequence[float]) -> float | None:
    """Last step of a provider sparkline of cumulative % changes (daily points): the 24 h move."""
    if len(spark) < 2:
        return None
    before, after = 100.0 + spark[-2], 100.0 + spark[-1]
    if before <= 0:
        return None
    return (after / before - 1.0) * 100.0


# ----------------------------------------------------------------------------------------- rows

@dataclass
class EcoRow:
    """One priced item of the selected league, flattened for tables and charts."""
    item_id: str
    name: str
    category: str
    category_label: str
    kind: str
    group: str
    divine: float | None
    exalted: float | None
    chaos: float | None
    change_24h: float | None = None
    change_7d: float | None = None
    change_30d: float | None = None
    change_sources: dict[str, str] = field(default_factory=dict)   # window -> "history" | "provider" | "spark"
    spark: tuple[float, ...] = ()
    spark_source: str = "none"
    volume: float | None = None
    volume_unit: str = ""
    stale: bool = False
    bundled: bool = False
    source_label: str = ""
    timestamp: float = 0.0
    provider: str = ""
    variant: str = ""
    low: float | None = None
    high: float | None = None
    depth: float | None = None
    history_points: int = 0

    def change(self, timeframe: str) -> float | None:
        return {"24h": self.change_24h, "7d": self.change_7d, "30d": self.change_30d}.get(timeframe)

    @property
    def volume_divine(self) -> float | None:
        return self.volume if self.volume_unit == eco.DIVINE else None

    @property
    def volume_text(self) -> str:
        if self.volume is None:
            return "—"
        unit = {"divine": "div", "items": "items", "listings": "listed"}.get(self.volume_unit, self.volume_unit)
        number = f"{self.volume:,.0f}" if self.volume >= 100 else f"{self.volume:,.2f}".rstrip("0").rstrip(".")
        return f"{number} {unit}".strip()


def row_from_quote(engine: Any, quote: Any, rates: dict[str, Any], *, history: bool = True) -> EcoRow:
    s = quote.sample
    divine = 1.0 if quote.item_id == eco.DIVINE else _f(quote.divine)
    ex_rate, chaos_rate = _f(rates.get(eco.EXALTED)), _f(rates.get(eco.CHAOS))
    row = EcoRow(
        item_id=quote.item_id, name=quote.name, category=quote.category,
        category_label=category_label(quote.category), kind=quote.kind,
        group="uniques" if quote.kind == eco.KIND_LISTING else "exchange",
        divine=divine,
        exalted=None if divine is None or ex_rate is None else divine * ex_rate,
        chaos=None if divine is None or chaos_rate is None else divine * chaos_rate,
        volume=_f(s.volume), volume_unit=s.volume_unit, stale=quote.stale, bundled=quote.bundled,
        source_label=quote.source_label, timestamp=quote.timestamp, provider=quote.provider,
        variant=s.variant, low=_f(s.low), high=_f(s.high), depth=_f(s.depth),
    )
    sources: dict[str, str] = {}
    if history:
        week = engine.change(quote.item_id, 7 * 24)
        if week is not None:
            row.change_7d = _f(week.percent)
            sources["7d"] = week.source
        row.history_points = len(engine.history(quote.item_id, 30 * 24))
        if row.history_points >= 2:            # own history can answer shorter / longer windows
            day = engine.change(quote.item_id, 24)
            if day is not None and day.source == "history":
                row.change_24h = _f(day.percent)
                sources["24h"] = "history"
            month = engine.change(quote.item_id, 30 * 24)
            if month is not None and month.source == "history":
                row.change_30d = _f(month.percent)
                sources["30d"] = "history"
        spark = engine.sparkline(quote.item_id, points=24)
        row.spark, row.spark_source = tuple(spark.values), spark.source
    else:
        if s.change_pct is not None:
            row.change_7d = _f(s.change_pct)
            sources["7d"] = "provider"
        row.spark, row.spark_source = (tuple(100.0 + p for p in s.spark), "provider") if s.spark else ((), "none")
    if row.change_24h is None and s.spark:
        step = spark_step_change(s.spark)
        if step is not None:
            row.change_24h = step
            sources["24h"] = "spark"
    row.change_sources = sources
    return row


def build_rows(engine: Any, categories: Any = "all", *, history: bool = True) -> list[EcoRow]:
    """Every quote of the selected league in ``categories`` as :class:`EcoRow`. No network."""
    rates = engine.rates()
    spec = None if categories in (None, "all") else categories
    quotes = engine.quotes(spec) if spec else engine.quotes()
    return [row_from_quote(engine, q, rates, history=history) for q in quotes]


def scope_rows(rows: Iterable[EcoRow], scope: str) -> list[EcoRow]:
    """Rows of a chip: Item Ranking (exchange goods except Currency), Unique Ranking, All, one category
    id, or a :data:`SUBSETS` id (part of a category)."""
    rows = list(rows)
    subset = SUBSETS.get(scope)
    if subset is not None:
        return [r for r in rows if subset.match(r)]
    if scope == SCOPE_ITEMS:
        return [r for r in rows if r.group == "exchange" and r.category != "currency"]
    if scope == SCOPE_UNIQUES:
        return [r for r in rows if r.group == "uniques"]
    if scope in (SCOPE_ALL, SCOPE_INVEST):
        return rows
    return [r for r in rows if r.category == scope]


def search_rows(rows: Iterable[EcoRow], text: str) -> list[EcoRow]:
    """Case-insensitive match on name, base type and category ("Search works across all categories")."""
    needle = (text or "").strip().casefold()
    if not needle:
        return list(rows)
    words = needle.split()
    out = []
    for r in rows:
        hay = f"{r.name} {r.variant} {r.category_label}".casefold()
        if all(w in hay for w in words):
            out.append(r)
    return out


def rank_rows(rows: Iterable[EcoRow], limit: int = 0) -> list[EcoRow]:
    """Most valuable first, unknown prices last; ``limit`` 0 = all."""
    ordered = sorted(rows, key=lambda r: (r.divine is None, -(r.divine or 0.0), r.name.lower()))
    return ordered[:limit] if limit else ordered


def ranking_is_ranked(scope: str) -> bool:
    return scope in (SCOPE_ITEMS, SCOPE_UNIQUES, SCOPE_ALL)


# --------------------------------------------------------------------------------- price series

def price_series(engine: Any, row: EcoRow, quote: str = eco.DIVINE, hours: float = 30 * 24) -> tuple[list[tuple[float, float]], str]:
    """Points for a history chart in ``quote``: own snapshots when there are at least three
    ("history"), else the provider's 7-day trend re-scaled to today's price ("provider", approximate),
    else two own snapshots, else ``([], "none")``."""
    points = [(ts, float(p)) for ts, p in engine.history(row.item_id, hours, quote)]
    if len(points) >= 3:
        return points, "history"
    current = price_in_unit(row, quote)
    if row.item_id == quote:
        current = 1.0
    spark = [v for v in row.spark] if row.spark_source == "provider" else []
    if current is None or len(spark) < 2 or spark[-1] <= 0:
        # two own observations still beat nothing (e.g. the bundled snapshot and one live refresh)
        return (points, "history") if len(points) == 2 else ([], "none")
    end = row.timestamp or time.time()
    start = end - 7 * 86400
    step = (end - start) / (len(spark) - 1)
    return [(start + i * step, current * v / spark[-1]) for i, v in enumerate(spark)], "provider"


# ------------------------------------------------------------------------------------- heatmap

@dataclass
class HeatSummary:
    key: str                      # category id (overview) or item id (drill-down)
    label: str
    change: float | None          # % over the timeframe (weighted mean for a category)
    weight: float                 # tile area weight (already sqrt-scaled)
    count: int = 0
    priced: int = 0               # rows with a known change
    gainers: int = 0
    losers: int = 0
    volume: float | None = None   # divine traded (sum), None when no row has divine volume
    best: EcoRow | None = None
    worst: EcoRow | None = None
    detail: str = ""


def _weighted_change(rows: Sequence[EcoRow], timeframe: str) -> tuple[float | None, int]:
    total = weight_sum = 0.0
    known = 0
    for r in rows:
        value = r.change(timeframe)
        if value is None:
            continue
        known += 1
        w = r.volume_divine if r.volume_divine and r.volume_divine > 0 else 1.0
        total += clamp(value, -HEAT_CLIP, HEAT_CLIP) * w
        weight_sum += w
    return (total / weight_sum if weight_sum else None), known


def _area(volume: float | None, fallback: float, weight_by: str) -> float:
    if weight_by == "equal":
        return 1.0
    if weight_by == "count":
        return math.sqrt(max(fallback, 1.0))
    return math.sqrt(volume) if volume and volume > 0 else math.sqrt(max(fallback, 1.0)) * 0.25


def category_heat(rows: Iterable[EcoRow], timeframe: str = "7d", weight_by: str = "volume") -> list[HeatSummary]:
    """One tile per category: colour = weighted % change, area = sqrt(traded divines) (``weight_by``:
    "volume" | "count" | "equal"). Categories without any priced row are left out."""
    groups: dict[str, list[EcoRow]] = {}
    for r in rows:
        groups.setdefault(r.category, []).append(r)
    out = []
    for cid, members in groups.items():
        change, known = _weighted_change(members, timeframe)
        volumes = [r.volume_divine for r in members if r.volume_divine is not None]
        volume = sum(volumes) if volumes else None
        movers = [r for r in members if r.change(timeframe) is not None]
        best = max(movers, key=lambda r: r.change(timeframe), default=None)
        worst = min(movers, key=lambda r: r.change(timeframe), default=None)
        gainers = sum(1 for r in movers if (r.change(timeframe) or 0) > 0.05)
        losers = sum(1 for r in movers if (r.change(timeframe) or 0) < -0.05)
        lines = [f"{len(members)} items · {gainers} up · {losers} down"]
        if volume is not None:
            lines.append(f"{volume:,.0f} div traded")
        elif weight_by == "volume":
            lines.append("no volume data: sized by item count")
        if best is not None:
            lines.append(f"Top: {best.name} {best.change(timeframe):+.1f}%")
        if worst is not None and worst is not best:
            lines.append(f"Worst: {worst.name} {worst.change(timeframe):+.1f}%")
        out.append(HeatSummary(cid, category_label(cid), change, _area(volume, len(members), weight_by),
                               len(members), known, gainers, losers, volume, best, worst, "\n".join(lines)))
    out.sort(key=lambda h: -h.weight)
    return out


def item_heat(rows: Iterable[EcoRow], timeframe: str = "7d", weight_by: str = "volume",
              limit: int = 60) -> list[HeatSummary]:
    """One tile per item of a category (largest ``limit`` by weight)."""
    out = []
    for r in rows:
        change = r.change(timeframe)
        if weight_by == "value":
            area = math.sqrt(r.divine) if r.divine and r.divine > 0 else 0.05
        else:
            area = _area(r.volume_divine, r.volume or 1.0 if weight_by == "count" else 1.0, weight_by)
        price = "—" if r.divine is None else f"{r.divine:,.4g} div"
        detail = f"{price} · volume {r.volume_text}"
        source = r.change_sources.get(timeframe)
        if source and source != "history":
            detail += f"\n{timeframe} change from provider trend (approximate)"
        out.append(HeatSummary(r.item_id, r.name, change, area, 1, int(change is not None),
                               int((change or 0) > 0.05), int((change or 0) < -0.05), r.volume_divine,
                               r, r, detail))
    out.sort(key=lambda h: -h.weight)
    return out[:limit] if limit else out


def movers(rows: Iterable[EcoRow], timeframe: str = "7d", count: int = 8, *, min_volume: float = 0.0,
           gainers: bool = True) -> list[EcoRow]:
    """Biggest gainers (or losers) with a known change; ``min_volume`` filters thin divine markets."""
    pool = [r for r in rows if r.change(timeframe) is not None
            and (min_volume <= 0 or (r.volume_divine or 0) >= min_volume)]
    pool.sort(key=lambda r: r.change(timeframe), reverse=gainers)
    if gainers:
        pool = [r for r in pool if r.change(timeframe) > 0]
    else:
        pool = [r for r in pool if r.change(timeframe) < 0]
    return pool[:count]


# ------------------------------------------------------------------------------ market analysis

def liquidity_score(row: EcoRow) -> int | None:
    if row.volume is None or row.volume < 0:
        return None
    if row.volume_unit == eco.DIVINE:
        return round(100 * clamp(math.log10(1 + row.volume) / math.log10(1 + LIQ_FULL_DIVINE), 0, 1))
    return round(80 * clamp(math.log10(1 + row.volume) / math.log10(1 + LIQ_FULL_LISTINGS), 0, 1))


def risk_score(volatility: float | None, liquidity: int | None) -> int:
    vol_part = 0.5 if volatility is None else clamp(volatility / 0.25, 0, 1)
    liq_part = 0.5 if liquidity is None else 1 - liquidity / 100
    return round(100 * (0.65 * vol_part + 0.35 * liq_part))


def confidence_score(row: EcoRow, liquidity: int | None) -> int:
    fresh = 0.4 if row.bundled else (0.6 if row.stale else 1.0)
    points = max(row.history_points, len(row.spark))
    hist = 1.0 if points >= 7 else (0.5 if points >= 2 else 0.0)
    liq = 0.5 if liquidity is None else liquidity / 100
    return round(100 * (0.4 * fresh + 0.35 * liq + 0.25 * hist))


def trend_word(change: float | None, *, strong: float = 10.0, weak: float = 1.5) -> str:
    if change is None:
        return "Unknown"
    if change >= strong:
        return "Rising"
    if change >= weak:
        return "Slightly rising"
    if change <= -strong:
        return "Falling"
    if change <= -weak:
        return "Slightly falling"
    return "Stable"


@dataclass
class Analysis:
    row: EcoRow
    liquidity: int | None
    volatility: float | None
    risk: int
    confidence: int
    score: int
    conclusion: str
    short_term: str
    long_term: str
    reasons: list[str]
    relative_strength: int | None = None    # percentile of the 7 d change within the category
    spread: Any = None                      # eco.Opportunity when hourly low/high data exists

    @property
    def sort_key(self) -> tuple[int, int, str]:
        return (CONCLUSION_RANK[self.conclusion], -self.score, self.row.name.lower())

    @property
    def risk_band(self) -> str:
        return "low" if self.risk <= 33 else ("medium" if self.risk <= 66 else "high")


def conclude(score: int, risk: int, confidence: int, change_7d: float | None) -> str:
    if risk >= 70:
        return "Weak candidate" if score < 30 else "Risky"
    if score >= 75 and confidence >= 60:
        return "Strong candidate"
    if score >= 60:
        return "Worth watching"
    if score < 40 or (change_7d is not None and change_7d <= -20):
        return "Weak candidate"
    return "Neutral"


def analyse(row: EcoRow, volatility: float | None = None) -> Analysis:
    """Market analysis of one item (formulas in the module docstring)."""
    liq = liquidity_score(row)
    risk = risk_score(volatility, liq)
    conf = confidence_score(row, liq)
    t7 = (clamp(row.change_7d, -50, 50) / 50 + 1) / 2 if row.change_7d is not None else 0.5
    t24 = (clamp(row.change_24h, -20, 20) / 20 + 1) / 2 if row.change_24h is not None else 0.5
    liq_part = 0.5 if liq is None else liq / 100
    score = round(100 * (0.40 * t7 + 0.10 * t24 + 0.30 * liq_part + 0.20 * (1 - risk / 100)))
    conclusion = conclude(score, risk, conf, row.change_7d)
    reasons: list[str] = []
    if liq is None:
        reasons.append("No volume data - liquidity unknown.")
    elif liq >= 70:
        reasons.append("High volume - easy to buy and sell.")
    elif liq >= 40:
        reasons.append("Medium volume - selling may require patience.")
    else:
        reasons.append("Low volume - hard to exit a position quickly.")
    c7, c24 = row.change_7d, row.change_24h
    if c7 is not None and c24 is not None:
        if c7 > 1.5 and c24 < -1.5:
            reasons.append("The longer trend is positive, but the last 24h brought a pullback.")
        elif c7 > 1.5 and c24 > 1.5:
            reasons.append("Rising both over the week and the last 24h.")
        elif c7 < -1.5 and c24 > 1.5:
            reasons.append("Falling over the week, but the last 24h shows a rebound.")
        elif c7 < -1.5 and c24 < -1.5:
            reasons.append("Falling over the week and still falling in the last 24h.")
        else:
            reasons.append("No clear direction over the week.")
    elif c7 is not None:
        reasons.append(f"7-day trend {c7:+.1f}% ({trend_word(c7).lower()}).")
    else:
        reasons.append("No price trend recorded yet.")
    if volatility is None:
        reasons.append("Not enough history to judge stability.")
    elif volatility < 0.05:
        reasons.append("Price is stable, which lowers risk.")
    elif volatility < 0.15:
        reasons.append("Price moves moderately between observations.")
    else:
        reasons.append("Price swings strongly - high risk.")
    if row.bundled:
        reasons.append("Based on the bundled offline snapshot - refresh before trading.")
    elif row.stale:
        reasons.append("Quote is more than 3 hours old.")
    return Analysis(row, liq, volatility, risk, conf, score, conclusion, trend_word(c24, strong=5, weak=1),
                    trend_word(c7), reasons)


def analyse_rows(rows: Sequence[EcoRow], volatility: Callable[[str], Any] | None = None,
                 spreads: dict[str, Any] | None = None) -> list[Analysis]:
    """Analyse every row; adds relative strength (7 d percentile within category) and sorts by
    conclusion, then score."""
    out = []
    for row in rows:
        vol = _f(volatility(row.item_id)) if volatility else None
        a = analyse(row, vol)
        if spreads:
            a.spread = spreads.get(row.item_id)
        out.append(a)
    by_cat: dict[str, list[float]] = {}
    for a in out:
        if a.row.change_7d is not None:
            by_cat.setdefault(a.row.category, []).append(a.row.change_7d)
    for a in out:
        pool = by_cat.get(a.row.category)
        if a.row.change_7d is not None and pool and len(pool) > 1:
            below = sum(1 for v in pool if v < a.row.change_7d)
            a.relative_strength = round(100 * below / (len(pool) - 1))
    out.sort(key=lambda a: a.sort_key)
    return out


@dataclass
class AnalysisFilter:
    text: str = ""
    category: str = "all"
    risk: str = "any"                 # any | low | medium | high
    min_value: float | None = None    # divine
    max_value: float | None = None
    min_volume: float | None = None
    min_change_7d: float | None = None
    max_risk: float | None = None


def filter_analyses(items: Iterable[Analysis], f: AnalysisFilter) -> list[Analysis]:
    words = f.text.strip().casefold().split()
    out = []
    for a in items:
        r = a.row
        if words and not all(w in f"{r.name} {r.variant} {r.category_label}".casefold() for w in words):
            continue
        if f.category not in ("all", "", None):
            if f.category in ("exchange", "uniques"):
                if r.group != f.category:
                    continue
            elif r.category != f.category:
                continue
        if f.risk != "any" and a.risk_band != f.risk:
            continue
        if f.min_value is not None and (r.divine is None or r.divine < f.min_value):
            continue
        if f.max_value is not None and (r.divine is None or r.divine > f.max_value):
            continue
        if f.min_volume is not None and (r.volume is None or r.volume < f.min_volume):
            continue
        if f.min_change_7d is not None and (r.change_7d is None or r.change_7d < f.min_change_7d):
            continue
        if f.max_risk is not None and a.risk > f.max_risk:
            continue
        out.append(a)
    return out


PRESETS = (("best", "Best opportunities"), ("rising", "Rising"), ("liquid", "Most liquid"), ("lowrisk", "Low risk"))


def apply_preset(items: Iterable[Analysis], preset: str) -> list[Analysis]:
    items = list(items)
    if preset == "rising":
        pool = [a for a in items if a.row.change_7d is not None and a.row.change_7d > 0]
        return sorted(pool, key=lambda a: (-a.row.change_7d, a.sort_key))
    if preset == "liquid":
        return sorted(items, key=lambda a: (a.liquidity is None, -(a.liquidity or 0), a.sort_key))
    if preset == "lowrisk":
        return sorted([a for a in items if a.risk <= 33], key=lambda a: a.sort_key)
    return sorted(items, key=lambda a: a.sort_key)


# ------------------------------------------------------------------------------- profit maths

@dataclass
class Scenario:
    quantity: float
    buy_price: float
    increase_pct: float
    cost: float
    value_after: float
    profit: float


def scenario(quantity: Any, buy_price: Any, increase_pct: Any) -> Scenario | None:
    """Hold-and-sell scenario: buy ``quantity`` at ``buy_price`` and sell after a ``increase_pct`` move."""
    q, p, inc = _f(_num(quantity)), _f(_num(buy_price)), _f(_num(increase_pct))
    if q is None or p is None or inc is None or q <= 0 or p <= 0:
        return None
    cost = q * p
    after = cost * (1 + inc / 100)
    return Scenario(q, p, inc, cost, after, after - cost)


def _num(text: Any) -> Any:
    if isinstance(text, str):
        text = text.strip().replace(",", ".").replace(" ", "")
        if not text:
            return None
    return text


def flip_calc(budget: Any, buy: Any, sell: Any, lot: Any = 1, gold: Any = None, max_qty: Any = None,
              item: str = "item", currency: str = "exalted") -> tuple[Any, str]:
    """``eco.flip_profit`` with user text; returns (FlipResult | None, error message)."""
    values = [_num(v) for v in (budget, buy, sell, lot)]
    if any(v is None for v in values):
        return None, "Enter budget, buy price, sell price and lot size."
    try:
        result = eco.flip_profit(values[0], values[1], values[2], lot_size=values[3], item=item,
                                 currency=currency, gold_per_item=_num(gold) or None,
                                 max_quantity=_num(max_qty) or None)
    except (eco.EconomyError, ValueError, ArithmeticError) as exc:
        return None, str(exc) or "Invalid numbers"
    if result.quantity <= 0:
        return result, "The budget does not cover one lot at that buy price."
    return result, ""


def fmt_amount(value: Any, unit: str = "") -> str:
    v = _f(value)
    if v is None:
        return "—"
    a = abs(v)
    if a >= 1000:
        text = f"{v:,.0f}"
    elif a >= 100:
        text = f"{v:,.1f}".rstrip("0").rstrip(".")
    elif a >= 1:
        text = f"{v:,.2f}".rstrip("0").rstrip(".")
    elif a == 0:
        text = "0"
    else:
        text = f"{v:.3g}"
    return f"{text} {UNIT_SHORT.get(unit, unit)}".strip()


def change_decimals(value: Any) -> int:
    """One decimal for ordinary moves, none from 100 % up (``+139.7 %`` -> ``+140%``) so cells stay narrow."""
    v = _f(value)
    return 0 if v is not None and abs(v) >= 99.95 else 1


def fmt_pct(value: Any) -> str:
    v = _f(value)
    return "—" if v is None else f"{v:+.1f}%"


def league_options(engine: Any) -> list[tuple[str, str]]:
    """(value, label) pairs for the league picker, official leagues first then private ones."""
    groups = engine.league_groups()
    out = [(lg.id, lg.label) for lg in groups.get("official", [])]
    out += [(lg.id, f"{lg.label}  (private)") for lg in groups.get("private", [])]
    return out or [(engine.league, engine.league)]


def status_source(state: str) -> str:
    """Engine status state -> StaleBanner source."""
    return {"live": "live", "stale": "cache", "bundled": "bundled"}.get(state, "cache")


# ------------------------------------------------------------------ overlay chips, status, footers

def home_category(row: "EcoRow") -> str:
    """Category the bundled item index files an item under, else the row's own. poe.ninja lists the
    Vaal and Incursion currencies inside Currency, so the feed's category alone would lose them."""
    entry = eco.item_index().by_id.get(row.item_id)
    return (entry or {}).get("category") or row.category


@dataclass(frozen=True)
class Subset:
    """A chip the providers do not serve as one category: a part of one, or two merged."""
    id: str
    label: str
    match: Callable[["EcoRow"], bool]
    note: str


SUBSETS: dict[str, Subset] = {s.id: s for s in (
    Subset("alloys", "Alloys", lambda r: r.category == "verisium" and r.name.casefold().endswith(" alloy"),
           "the Alloy entries of the Verisium category"),
    Subset("vaal-currency", "Vaal Currency", lambda r: home_category(r) in ("vaal", "incursion"),
           "Vaal and Incursion currency, wherever the price source files it"),
    Subset("unique-charm", "Unique Charms",
           lambda r: r.category == "unique-flask" and r.variant.casefold().endswith("charm"),
           "the charm base types of the Unique Flasks category"),
)}

#: Chip captions as on the Windows overlay where they differ from the engine's category labels.
CHIP_LABELS = {"expedition": "Expedition", "omens": "Ritual", "abyss": "Abyss", "lineagegems": "Lineage Supports",
               "unique-armour": "Unique Armours", "unique-sanctum": "Unique Relics", "unique-map": "Unique Tablets"}
#: Chip order of the Windows overlay; categories it does not have follow where they belong.
CHIP_ORDER = ("currency", "runes", "fragments", "essences", "expedition", "delirium", "breach", "omens", "abyss",
              "uncutgems", "lineagegems", "verisium", "alloys", "idols", "vaal-currency", "reliquarykeys",
              "soulcores", "unique-weapon", "unique-armour", "unique-accessory", "unique-flask", "unique-charm",
              "unique-jewel", "unique-sanctum", "unique-map")
#: Engine categories shown through a merged chip instead of their own ("Vaal Currency").
CHIP_MERGED = ("vaal", "incursion")
CHIP_SCOPES = (SCOPE_ITEMS, SCOPE_UNIQUES, SCOPE_ALL)


def scope_label(scope: str) -> str:
    """Short name of a scope for chips and the footer ("Breach", "Unique Relics", "Item Ranking")."""
    if scope in SCOPE_TITLES:
        return SCOPE_TITLES[scope][0]
    if scope in SUBSETS:
        return SUBSETS[scope].label
    return CHIP_LABELS.get(scope) or category_label(scope)


def scope_chips(rows: Iterable[EcoRow], current: str | None = None) -> list[tuple[str, str, str]]:
    """``(scope, label, tooltip)`` for the chip rows: the three rankings, then every category (and
    subset) that has at least one priced row in this league. A category without rows gets no chip, except
    ``current`` so the selected chip never disappears under the user."""
    rows = list(rows)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.category] = counts.get(r.category, 0) + 1
    known = [c.id for c in eco.CATEGORIES]
    ordered = [s for s in CHIP_ORDER if s in known or s in SUBSETS]
    ordered += [c for c in known if c not in CHIP_ORDER and (c not in CHIP_MERGED or c == current)]
    out = [(s, SCOPE_TITLES[s][0], SCOPE_TITLES[s][1]) for s in CHIP_SCOPES]
    for scope in ordered:
        subset = SUBSETS.get(scope)
        count = sum(1 for r in rows if subset.match(r)) if subset else counts.get(scope, 0)
        if not count and scope != current:
            continue
        tip = f"{count} priced {'item' if count == 1 else 'items'}" if count else "No prices in this league yet"
        if subset:
            tip += f" · {subset.note}"
        elif scope == "unique-flask":
            tip += " · flasks and charms"
        out.append((scope, scope_label(scope), tip))
    return out


def approx_items(row: EcoRow) -> float | None:
    """Items traded, derived as value traded / price, for exchange volume reported in Divine Orbs."""
    if row.volume is None or row.volume_unit != eco.DIVINE or not row.divine or row.divine <= 0:
        return None
    return row.volume / row.divine


VOLUME_HELP = ("What the price source reports, never converted between units:\n"
               "· div = value traded on the Currency Exchange in the source's latest window (poe.ninja does not "
               "publish the window length)\n"
               "· items = items traded in PoE2Scout's current daily log\n"
               "· listed = trade-site listings of a unique (offers, not sales)")


def volume_tooltip(row: EcoRow) -> str | None:
    """Full volume figure with its unit and origin, for the Volume cell."""
    if row.volume is None:
        return "The price source reports no volume for this item"
    source = row.provider or "the price source"
    if row.volume_unit == eco.DIVINE:
        text = f"{row.volume:,.4g} Divine Orbs traded in {source}'s latest window"
        items = approx_items(row)
        if items is not None:
            text += f" (about {items:,.4g} items at the current price)"
        return text + ". The window length is not published."
    if row.volume_unit == "items":
        return f"{row.volume:,.0f} items traded in {source}'s current daily log (the UTC day so far)"
    if row.volume_unit == "listings":
        return f"{row.volume:,.0f} listings on the trade site ({source}): offers, not sales"
    return row.volume_text


def conversions_text(row: EcoRow) -> str:
    """``"13.67 div · 5,317 ex · 181.6 chaos"`` - the price in all three reference currencies."""
    return " · ".join(fmt_amount(price_in_unit(row, u), u) for u in (eco.DIVINE, eco.EXALTED, eco.CHAOS))


def fmt_axis(value: Any) -> str:
    """Compact number for the narrow axis of a mini chart: ``2,495,916 -> "2.5M"``, ``0.0123 -> "0.0123"``."""
    v = _f(value)
    if v is None:
        return "—"
    a = abs(v)
    for limit, suffix, unit in ((1e9, "B", 1e9), (1e6, "M", 1e6), (1e4, "k", 1e3)):
        if a >= limit:
            scaled = v / unit
            return (f"{scaled:.1f}".rstrip("0").rstrip(".") if abs(scaled) < 10 else f"{scaled:.0f}") + suffix
    text = fmt_amount(v)
    return text.rstrip("0").rstrip(".") if "." in text else text


def axis_dates(points: Sequence[tuple[float, float]]) -> Callable[[float], str]:
    """x-axis formatter for a narrow chart: the first label is the day alone (``"22"``), later ones
    carry the month (``"29 Nov"``), so the two end labels fit next to each other."""
    start = points[0][0] if points else 0.0

    def text(value: float) -> str:
        stamp = time.localtime(value)
        return time.strftime("%d", stamp) if value <= start + 1 else time.strftime("%d %b", stamp)
    return text


def _age_text(seconds: float | None) -> str:
    if seconds is None:
        return "age unknown"
    seconds = max(0.0, seconds)
    if seconds < 90:
        return "just now"
    if seconds < 90 * 60:
        return f"{seconds / 60:.0f} min ago"
    if seconds < 36 * 3600:
        return f"{seconds / 3600:.0f} h ago"
    return f"{seconds / 86400:.0f} d ago"


def status_line(status: Any, error: str | None = None, *, now: float | None = None) -> tuple[str, str, str]:
    """One-line data status ``(text, kind, tooltip)`` replacing the full-width freshness banner.

    ``kind`` is success | warning | error. Bundled data is always called a snapshot with its date and
    "not live"; a failed refresh says so and keeps naming what is still on screen."""
    now = time.time() if now is None else now
    providers = ", ".join(getattr(status, "providers", ()) or ())
    updated = getattr(status, "updated_at", None)
    age = None if updated is None else now - updated
    state = getattr(status, "state", "empty")
    if state == "empty":
        base, kind = "No market data for this league yet", "warning"
    elif state == "bundled":
        day = time.strftime("%Y-%m-%d", time.gmtime(updated or 0))
        base, kind = f"Bundled snapshot from {day} (not live)", "warning"
    elif state == "stale":
        base, kind = f"Stale data · last updated {_age_text(age)}", "warning"
    else:
        base, kind = f"Live data · updated {_age_text(age)}", "success"
    if providers and state != "empty":
        base += f" · {providers}"
    tip = getattr(status, "label", "") or base
    if error:
        return f"Refresh failed · showing {base[0].lower() + base[1:]}", "error", f"{error}\n{tip}"
    if state in ("bundled", "empty", "stale"):
        tip += "\nRefresh to fetch live prices."
    return base, kind, tip


def overlay_footer(count: int, scope: str, league: str, source: str, *, search: str = "", ranked: bool = False) -> str:
    """Footer line of the Economy Overlay: ``"28 entries · Breach · Forbidden Rites · <data source>"``."""
    noun = "entry" if count == 1 else "entries"
    if search.strip():
        head = f"{count} {'match' if count == 1 else 'matches'} for “{search.strip()}” · all categories"
    elif ranked:
        head = f"Top {count} · {scope_label(scope)}"
    else:
        head = f"{count} {noun} · {scope_label(scope)}"
    return " · ".join(part for part in (head, league, source) if part)


def shortcut_hint(registry: Any, command_id: str, keymap: Any = None) -> str:
    """``"Ctrl+Caps Lock — show / hide"`` for a toggle command, ``""`` when unbound or unavailable."""
    if registry is None:
        return ""
    try:
        text = registry.label(command_id, keymap, unbound="")
    except Exception:
        return ""
    return f"{text} — show / hide" if text else ""


# ------------------------------------------------------------------------- investment presentation

CONCLUSION_DOT = {"Strong candidate": "success", "Worth watching": "info", "Neutral": "neutral",
                  "Risky": "warning", "Weak candidate": "error"}

METRIC_HELP = {
    "liq": "Liquidity 0-100: how easily a position can be bought and sold. From the traded value the price "
           "source reports (500 div traded = 100); unique listings are offers, not trades, and stop at 80.",
    "risk": "Higher means more risk. Volatility between observations, weak activity and incomplete history "
            "increase this value.",
    "conf": "Confidence 0-100 %: how much the analysis can be trusted. Live data, high liquidity and a full "
            "week of history raise it; a bundled snapshot or thin trading lowers it.",
    "rs": "Relative strength 0-100: where this item's 7-day change ranks among the items of its own category "
          "(100 = strongest riser).",
}


def metric_tone(metric: str, value: float | None) -> str:
    """Colour kind of a metric tile: success | warning | error | neutral (missing). Risk is inverted."""
    if value is None:
        return "neutral"
    if metric == "risk":
        return "success" if value <= 33 else ("warning" if value <= 66 else "error")
    if metric == "rs":
        return "success" if value >= 60 else ("warning" if value >= 30 else "error")
    return "success" if value >= 70 else ("warning" if value >= 40 else "error")


def analysis_summary(a: Analysis, rates: dict[str, Any] | None = None) -> str:
    """One line under the item name in the Investment detail pane."""
    r = a.row
    amount, unit = display_price(r, "adaptive", rates or {})
    parts = [r.category_label + (f" · {r.variant}" if r.variant else ""), fmt_amount(amount, unit),
             f"volume {r.volume_text}"]
    if r.source_label:
        parts.append(r.source_label)
    return " · ".join(parts)


def has_change(items: Iterable[Any], timeframe: str) -> bool:
    """True when at least one row (EcoRow or Analysis) has a known change for ``timeframe``."""
    for item in items:
        row = getattr(item, "row", item)
        if row.change(timeframe) is not None:
            return True
    return False


def volume_short(row: EcoRow) -> str:
    """Volume for a narrow column: ``"10,806 div" -> "11k div"``; the tooltip carries the full figure."""
    if row.volume is None:
        return "—"
    if row.volume < 10_000:
        return row.volume_text
    unit = {"divine": "div", "items": "items", "listings": "listed"}.get(row.volume_unit, row.volume_unit)
    return f"{fmt_axis(row.volume)} {unit}".strip()


def source_note(status: Any) -> str:
    """Where the listed prices come from, for a footer. Uses the observation time, not an age, so the
    text stays true between renders: ``"bundled snapshot 2026-11-30, not live (poe.ninja)"``."""
    state = getattr(status, "state", "empty")
    updated = getattr(status, "updated_at", None)
    providers = ", ".join(getattr(status, "providers", ()) or ())
    src = f" ({providers})" if providers else ""
    if state == "empty" or updated is None:
        return "no market data"
    if state == "bundled":
        return f"bundled snapshot {time.strftime('%Y-%m-%d', time.gmtime(updated))}, not live{src}"
    stamp = time.strftime("%d %b %H:%M", time.localtime(updated))
    return f"{'stale prices' if state == 'stale' else 'live prices'} from {stamp}{src}"


def investment_footer(shown: int, total: int, preset: str, league: str, has_30d: bool = True) -> str:
    """Footer of the Investment page; says why there is no 30d column when our history is too short."""
    text = f"Showing {shown:,} of {total:,} · {preset} · {league}"
    return text if has_30d else f"{text} · no 30d column yet: it needs about two weeks of own snapshots"


NARROW_TABLE = 640


def table_is_narrow(width: int) -> bool:
    """Below this table width the Investment list hides its 24h and Volume columns so item names
    stay readable (both figures remain in the detail pane)."""
    return 0 < width < NARROW_TABLE


def split_position(width: int, ratio: float, min_start: int = 420, min_end: int = 400) -> int:
    """Pixel position of the table / detail divider: ``ratio`` of the width, both panes kept usable."""
    if width <= 0:
        return min_start
    position = int(round(width * ratio))
    position = min(position, width - min_end)
    return max(position, min(min_start, width))


THIRTY_DAY_NOTE = ("30d appears once this app has stored its own snapshots for about two weeks or more: "
                   "the price feeds only carry a 7-day trend")


# =================================================================================== GTK views

from core import ui  # noqa: E402  (selects GTK 4 before gi.repository is used)
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402


class _Hub:
    """Shared league / refresh plumbing for the four pages of this module."""

    def __init__(self) -> None:
        self.pages: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self.started = False
        self.pending: dict[str, Any] = {}      # cross-page navigation (scope / search for the overlay)
        self.last_report: Any = None
        self._rows_lock = threading.Lock()
        self._rows_key: Any = None
        self._rows: list[EcoRow] = []

    def rows(self, engine: Any) -> list[EcoRow]:
        """All rows of the selected league, computed once per data version and shared by the pages
        (worker threads only)."""
        with self._rows_lock:
            status = engine.status()
            key = (engine.league, status.updated_at, status.samples, getattr(engine, "_generation", 0))
            if key != self._rows_key:
                eco.item_index()                    # read the bundled index here, not on the GTK thread
                self._rows = build_rows(engine, "all")
                self._rows_key = key
            return list(self._rows)

    @property
    def engine(self) -> Any:
        return eco.get_engine()

    def register(self, page: Any) -> None:
        self.pages.add(page)
        self.ensure_scheduler()

    def ensure_scheduler(self) -> None:
        if self.started:
            return
        self.started = True
        engine = self.engine
        if getattr(engine, "_scheduler", None) is not None:
            return                              # another tool runs the hourly refresh; we poll status
        try:
            engine.start_auto_refresh(self.reported, dispatch=GLib.idle_add)
        except Exception as exc:                # never let background refresh break a page
            print("economy: auto refresh not started:", exc)

    def reported(self, report: Any) -> None:
        self.last_report = report
        for page in list(self.pages):
            try:
                page.on_report(report)
            except Exception:
                import traceback
                traceback.print_exc()

    def set_league(self, league: str, origin: Any = None) -> None:
        if not league or not self.engine.set_league(league):
            return
        for page in list(self.pages):
            try:
                page.on_league_changed(origin)
            except Exception:
                import traceback
                traceback.print_exc()

    def refresh(self, categories: Any = None, *, force: bool = True) -> None:
        self.engine.refresh_async(self.reported, categories, force=force, dispatch=GLib.idle_add)


HUB = _Hub()


def open_uri(widget: Gtk.Widget, url: str) -> None:
    """Open ``url`` in the desktop browser; on failure copy it and say so."""
    def fallback(error: Any = None) -> None:
        ui.copy_text(widget, url)
        ui.toast(widget, "Could not open a browser - link copied to the clipboard", "warning")

    launcher_cls = getattr(Gtk, "UriLauncher", None)
    if launcher_cls is not None:
        launcher = launcher_cls.new(url)

        def done(source: Any, result: Any) -> None:
            try:
                source.launch_finish(result)
            except GLib.Error as exc:
                fallback(exc)
        root = widget.get_root()
        launcher.launch(root if isinstance(root, Gtk.Window) else None, None, done)
        return
    try:
        Gio.AppInfo.launch_default_for_uri(url, None)
    except GLib.Error as exc:
        fallback(exc)


def change_label(value: float | None, source: str | None = None, *, compact: bool = False) -> Gtk.Label:
    """Coloured % change; ``compact`` drops the decimal from 100 % up for narrow columns."""
    info = ui.format_change(value, change_decimals(value) if compact else 1)
    lab = ui.label(info.text, f"mt-numeric {info.css_class}", xalign=1.0)
    if value is not None:
        exact = f"{value:+,.2f}%"
        lab.set_tooltip_text(f"{exact} · approximate: derived from the provider's trend, not our own history"
                             if source and source != "history" else exact)
    return lab


def item_cell(row: EcoRow, *, show_category: bool = True, icon: int = 0) -> Gtk.Widget:
    """Name (+ category line); ``icon`` > 0 puts the item picture of that size in front."""
    box = ui.vbox(0)
    box.set_valign(Gtk.Align.CENTER)
    box.set_hexpand(True)
    rarity = "rarity-unique" if row.kind == eco.KIND_LISTING else "rarity-currency"
    name = ui.label(row.name, f"mt-strong {rarity}", ellipsize=True, tooltip=row.name)
    box.append(name)
    if show_category:
        sub = row.category_label + (f" · {row.variant}" if row.variant else "")
        box.append(ui.label(sub, "mt-caption mt-dim", ellipsize=True))
    if not icon:
        return box
    outer = ui.hbox(9)
    outer.append(ui.ItemIcon(row.item_id, icon, fallback=row.name))
    outer.append(box)
    return outer


def currency_icon(unit: str, size: int = 16) -> Gtk.Widget:
    """Orb picture of a reference currency (a drawn coin with its initial until the art is cached)."""
    name = {"divine": "Divine Orb", "exalted": "Exalted Orb", "chaos": "Chaos Orb"}.get(unit, unit)
    return ui.ItemIcon(ui.currency_icon_key(unit) or unit, size, placeholder="coin", letter=name[:1].upper(),
                       tooltip=name)


def value_cell(row: EcoRow, unit_mode: str, rates: dict) -> Gtk.Widget:
    """Amount in the chosen denomination with that currency's picture; all three in the tooltip."""
    amount, unit = display_price(row, unit_mode, rates)
    box = ui.hbox(6)
    box.set_halign(Gtk.Align.END)
    box.append(ui.label(fmt_amount(amount), "mt-value mt-numeric", xalign=1.0))
    box.append(currency_icon(unit, 16))
    box.set_tooltip_text(conversions_text(row))
    return box


def volume_cell(row: EcoRow) -> Gtk.Widget:
    return ui.label(row.volume_text, "mt-numeric mt-muted", xalign=1.0, tooltip=volume_tooltip(row))


def spark_cell(row: EcoRow, width: int = 86) -> Gtk.Widget:
    if len(row.spark) < 2:
        return ui.label("—", "mt-dim")
    spark = ui.Sparkline(row.spark, width=width, height=24)
    spark.set_tooltip_text("Own price history" if row.spark_source == "history" else "Provider 7-day trend")
    return spark


def set_header_tooltips(table: Any, tips: dict[int, str]) -> None:
    """Tooltips on column headers of a ``ui.DataTable`` (by column position), applied once it is mapped."""
    def apply(*_: Any) -> None:
        header = table.view.get_first_child()
        title = header.get_first_child() if header is not None else None
        index = 0
        while title is not None:
            if index in tips:
                title.set_tooltip_text(tips[index])
            title = title.get_next_sibling()
            index += 1
    table.view.connect("map", apply)


class StatusLine(Gtk.Box):
    """Slim data status: a coloured dot and one line (source, age, error), full detail in the tooltip."""

    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.add_css_class("mt-status")
        self.set_valign(Gtk.Align.CENTER)
        self.kind = ""
        self.append(ui.label("●", "mt-dot"))
        self.text = ui.label("", ellipsize=True)
        self.append(self.text)

    def set(self, text: str, kind: str, tooltip: str | None = None) -> None:
        if self.kind:
            self.remove_css_class(self.kind)
        self.kind = kind
        self.add_css_class(kind)
        self.text.set_text(text)
        self.set_tooltip_text(tooltip or text)


class UnitSwitch(Gtk.Box):
    """Adaptive toggle plus Divine / Exalted / Chaos buttons that carry the orb pictures."""

    def __init__(self, value: str = "adaptive", on_change: Callable[[str], None] | None = None) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.set_valign(Gtk.Align.CENTER)
        self.value, self.on_change = value, on_change
        self.buttons: dict[str, Gtk.ToggleButton] = {}
        first: Gtk.ToggleButton | None = None
        for unit, title in UNIT_OPTIONS:
            toggle = Gtk.ToggleButton()
            toggle.add_css_class("mt-chip")
            if unit == "adaptive":
                toggle.set_label(title)
                toggle.set_tooltip_text("Adaptive: each value in the largest currency in which it is at least 1")
            else:
                toggle.set_child(ui.ItemIcon(unit, 18, placeholder="coin", letter=title[:1]))
                toggle.set_tooltip_text(f"Show every value in {title} Orbs")
            if first is None:
                first = toggle
            else:
                toggle.set_group(first)
            toggle.set_active(unit == value)
            toggle.connect("toggled", self._toggled, unit)
            self.buttons[unit] = toggle
            self.append(toggle)

    def _toggled(self, toggle: Gtk.ToggleButton, unit: str) -> None:
        if toggle.get_active() and unit != self.value:
            self.value = unit
            if self.on_change is not None:
                self.on_change(unit)

    def set_value(self, unit: str) -> None:
        if unit in self.buttons:
            self.buttons[unit].set_active(True)


def footer_bar(hint: str = "") -> tuple[Gtk.Widget, Gtk.Label, Gtk.Label]:
    """``(bar, text label, shortcut label)``: what is listed on the left, the show / hide key on the right."""
    bar = ui.hbox(12, css="mt-footer")
    text = ui.label("", ellipsize=True)
    text.set_hexpand(True)
    key = ui.label(hint, "mt-footer-hint", xalign=1.0)
    key.set_visible(bool(hint))
    bar.append(text)
    bar.append(key)
    return bar, text, key


class EconomyBase(ui.Page):
    """League picker, data status and status polling shared by the four pages.

    ``slim=True`` (Economy Overlay, Investment) shows the data status as one line next to the Refresh
    button; otherwise the full-width ``StaleBanner`` is used."""

    refresh_categories: Any = None
    toggle_command = ""                       # global command that shows / hides this page

    def __init__(self, ctx: Any, *, toolbar_start: Sequence[Gtk.Widget] = (), toolbar_end: Sequence[Gtk.Widget] = (),
                 refresh_text: str = "Refresh", scroll: bool = False, slim: bool = False, spacing: int = 12) -> None:
        self.ctx = ctx
        self.engine = HUB.engine
        self.token = ui.Token()
        self._quiet = False
        self.slim = slim
        self._refresh_error: str | None = None
        self.league_menu = ui.dropdown(league_options(self.engine), self.engine.league, self._league_picked,
                                       searchable=True, width=220)
        self.league_menu.set_tooltip_text("League (applies to every economy page)")
        self.refresh_button = ui.button(refresh_text, self.hard_refresh, icon_name="view-refresh-symbolic")
        self.status_line = StatusLine()
        start = [self.league_menu, self.refresh_button, *toolbar_start]
        if slim:
            start.append(self.status_line)
        super().__init__(toolbar=ui.Toolbar(*start, end=list(toolbar_end)), scroll=scroll, spacing=spacing)
        self.fresh = ui.StaleBanner(on_refresh=self.hard_refresh)
        self.fresh_box = ui.vbox(6)
        if not slim:
            self.fresh_box.append(self.fresh)
        self.private_note = ui.Banner("Private league coverage is partial: some categories may have no prices.",
                                      "info", dismissible=True)
        self.private_note.set_visible(False)
        self.fresh_box.append(self.private_note)
        self.fresh_box.set_visible(not slim)
        self.add(self.fresh_box)
        self._seen_update: Any = None
        self._busy = False
        self._poll = 0
        self.connect("map", self._mapped)
        self.connect("unmap", self._unmapped)
        HUB.register(self)

    # ---- league and refresh
    def _league_picked(self, league: Any) -> None:
        if not self._quiet and league:
            HUB.set_league(league, origin=self)

    def on_league_changed(self, origin: Any) -> None:
        self._quiet = True
        try:
            self.league_menu.set_options(league_options(self.engine), self.engine.league)
        finally:
            self._quiet = False
        self._refresh_error = None
        self.reload()

    def hard_refresh(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        HUB.refresh(self.refresh_categories, force=True)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.fresh.set_busy(busy)
        self.refresh_button.set_sensitive(not busy)
        self.refresh_button.set_tooltip_text("Refreshing market data…" if busy else "Fetch fresh prices now")
        if busy and self.slim:
            self.status_line.set("Refreshing market data…", self.status_line.kind or "warning",
                                 "Fetching prices; what is on screen stays until the new data arrives.")

    def _refresh_text(self) -> str:
        return "Refresh"

    def on_report(self, report: Any) -> None:
        was_busy = self._busy
        self._set_busy(False)
        self.update_banner(report)
        if report.updated or was_busy:
            if self.slim and report.updated:       # the list still shows the old rows until reload() is done
                self.status_line.set("Applying the new prices…", self.status_line.kind,
                                     "The refresh finished; the list is being rebuilt from the new prices.")
            self.reload()
        if was_busy and self.get_mapped():
            ui.toast(self, report.message, "success" if report.ok else "warning")

    def status_prefix(self) -> str:
        """Text put in front of the slim status line (a page's dataset description)."""
        return ""

    def update_banner(self, report: Any = None) -> None:
        status = self.engine.status()
        self._seen_update = status.updated_at
        league = self.engine.league
        private = " (PL" in league or league.endswith(")")
        self.private_note.set_visible(private)
        if self.slim:
            self.fresh_box.set_visible(private)
        if report is not None and not getattr(report, "discarded", False):
            self._refresh_error = None if report.ok else report.message
        error = self._refresh_error
        if error is None and status.last_error and status.state != "live":
            error = status.last_error
        if status.state == "empty":
            self.fresh.set_state("cache", None, error=error or "no market data for this league yet")
        else:
            self.fresh.set_state(status_source(status.state), status.updated_at, error=error)
        self.fresh.set_tooltip_text(status.label)
        if self.slim and not self._busy:
            text, kind, tip = status_line(status, error)
            prefix = self.status_prefix()
            self.status_line.set(f"{prefix} · {text}" if prefix else text, kind, tip)

    def show_data_error(self, message: str) -> None:
        """A read failed while older rows stay on screen: say so without hiding them."""
        self.fresh.set_state(self.fresh.source, self.fresh.fetched_at, error=message)
        if self.slim:
            self.status_line.set(f"Could not read market data · {message}", "error", message)

    def shortcut_text(self) -> str:
        """``"F3 — show / hide"`` for this page's global command (empty when unbound or unavailable)."""
        if not self.toggle_command:
            return ""
        hotkeys = getattr(getattr(self.ctx, "app", None), "hotkeys", None)
        return shortcut_hint(getattr(self.ctx, "registry", None), self.toggle_command,
                             getattr(hotkeys, "keymap", None))

    def _mapped(self, *_: Any) -> None:
        changed = self.engine.status().updated_at != self._seen_update
        self.update_banner()
        if changed:
            self.reload()
        self.shortcut_changed(self.shortcut_text())
        if not self._poll:
            self._poll = GLib.timeout_add_seconds(60, self._tick)

    def shortcut_changed(self, text: str) -> None:
        """Hook: the show / hide key may have been rebound since the page was built."""

    def _unmapped(self, *_: Any) -> None:
        if self._poll:
            GLib.source_remove(self._poll)
            self._poll = 0

    def _tick(self) -> bool:
        changed = self.engine.status().updated_at != self._seen_update
        self.update_banner()                    # also keeps the "updated n min ago" text current
        if changed:
            self.reload()
        return True

    def reload(self) -> None:
        raise NotImplementedError


# ------------------------------------------------------------------------------ Economy Overlay

class EconomyOverlayPage(EconomyBase):
    toggle_command = "economy.toggle"

    def __init__(self, ctx: Any) -> None:
        self.scope = HUB.pending.pop("scope", SCOPE_ITEMS)
        self._list_scope = SCOPE_ITEMS if self.scope == SCOPE_INVEST else self.scope
        self.unit_mode = "adaptive"
        self.top = 100
        self.search_text = ""
        self.all_rows: list[EcoRow] = []
        self.rates: dict = {}
        self.invest: list = []
        self._by_id: dict[str, EcoRow] = {}
        self._loaded_once = False
        self._syncing = False
        self._chip_options: tuple = ()
        self.selected: EcoRow | None = None
        super().__init__(ctx, refresh_text="Refresh Economy", slim=True, spacing=8)
        self._set_busy(False)

        # category chips (wrapping rows) in place of a side list
        self._chip_options = tuple(scope_chips((), None if self.scope == SCOPE_INVEST else self.scope))
        self.chips = ui.ChipGroup(self._chip_options, None if self.scope == SCOPE_INVEST else self.scope,
                                  self._chip_picked, allow_none=True)
        self.add(self.chips)

        # search on the left; ranking size, investment list and denomination on the right
        self.search = ui.search_entry("Search items", self._searched, width=300)
        left = ui.vbox(3)
        left.append(self.search)
        left.append(ui.label("Search works across all categories", "mt-caption mt-dim"))
        self.top_menu = ui.dropdown([(v, t) for v, t in TOP_OPTIONS], self.top, self._top_changed, width=104)
        self.top_menu.set_tooltip_text("How many of the most valuable entries a ranking lists")
        self.invest_btn = Gtk.ToggleButton(label=SCOPE_TITLES[SCOPE_INVEST][0])
        self.invest_btn.add_css_class("mt-chip")
        self.invest_btn.set_tooltip_text(SCOPE_TITLES[SCOPE_INVEST][1] + " (trend over 72 h, else the provider's 7 days)")
        self.invest_btn.set_active(self.scope == SCOPE_INVEST)
        self.invest_btn.connect("toggled", self._invest_toggled)
        self.units = UnitSwitch(self.unit_mode, self._unit_changed)
        right = ui.hbox(6)
        right.set_valign(Gtk.Align.START)
        for widget in (self.top_menu, self.invest_btn, self.units):
            widget.set_valign(Gtk.Align.CENTER)
            right.append(widget)
        controls = ui.hbox(12)
        controls.append(left)
        controls.append(ui.spacer())
        controls.append(right)
        self.add(controls)

        self.table = ui.DataTable([
            ui.Column(lambda r: r.name, "Item", expand=True, render=lambda r: item_cell(r, icon=30)),
            ui.Column(lambda r: r.divine, "Value", numeric=True, width=132,
                      render=lambda r: value_cell(r, self.unit_mode, self.rates)),
            ui.Column(lambda r: r.change_7d, "Trend", width=110, render=spark_cell, sortable=False),
            ui.Column(lambda r: r.change_7d, "7D", numeric=True, width=84,
                      render=lambda r: change_label(r.change_7d, r.change_sources.get("7d"))),
            ui.Column(lambda r: r.volume, "Volume", numeric=True, width=112, format=lambda _v: "",
                      render=volume_cell),
        ], sort=(1, True), on_select=self._row_selected, empty_text="No items match")
        set_header_tooltips(self.table, {
            1: "Price in the denomination chosen on the right; hover a value for all three currencies",
            2: "7-day price trend (own snapshots when we have them, else the provider's)",
            3: "Price change over 7 days",
            4: VOLUME_HELP})
        self.states = ui.StateStack(self.table)

        self.invest_table = ui.DataTable([
            ui.Column(lambda i: i.quote.name, "Item", expand=True,
                      render=lambda i: item_cell(self._row_for(i.quote.item_id) or _row_stub(i), icon=30)),
            ui.Column(lambda i: _f(i.quote.divine), "Value", numeric=True, width=132,
                      render=lambda i: value_cell(self._row_for(i.quote.item_id) or _row_stub(i),
                                                  self.unit_mode, self.rates)),
            ui.Column(lambda i: _f(i.change.percent), "Trend", numeric=True, width=90,
                      render=lambda i: change_label(_f(i.change.percent), i.change.source)),
            ui.Column(lambda i: _f(i.liquidity), "Liquidity", numeric=True, width=90,
                      format=lambda v: "—" if v is None else f"{v * 100:.0f}%"),
            ui.Column(lambda i: _f(i.volatility), "Volatility", numeric=True, width=90,
                      format=lambda v: "—" if v is None else f"{v * 100:.1f}%"),
            ui.Column(lambda i: _f(i.score), "Score", numeric=True, width=80, format=lambda v: f"{v:.0f}",
                      css="mt-gold mt-strong"),
        ], sort=(5, True), on_select=lambda i: self._row_selected(self._row_for(i.quote.item_id) if i else None),
            empty_text="No appreciating items yet")
        set_header_tooltips(self.invest_table, {
            2: "Price change over the last 72 h (own snapshots), else the provider's 7-day trend",
            3: "Traded value compared with a 10 div position (100 % = the position trades within the window)",
            4: "Standard deviation of step-to-step price changes",
            5: "100 x trend x liquidity x stability"})
        self.invest_states = ui.StateStack(self.invest_table)
        self.main_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.main_stack.add_named(self.states, "ranking")
        self.main_stack.add_named(self.invest_states, "invest")
        self.add(self.main_stack)

        self.detail = self._build_detail()
        self.detail.set_visible(False)            # takes no room until a row is selected
        self.add(self.detail)
        bar, self.footer, self.footer_hint = footer_bar(self.shortcut_text())
        self.add(bar)

        self.update_banner()
        pending_search = HUB.pending.pop("search", "")
        if pending_search:
            self.search.set_text(pending_search)
            self.search_text = pending_search
        self._sync_scope_widgets()
        self.reload()

    def _refresh_text(self) -> str:
        return "Refresh Economy"

    def shortcut_changed(self, text: str) -> None:
        if hasattr(self, "footer_hint"):
            self.footer_hint.set_text(text)
            self.footer_hint.set_visible(bool(text))

    @property
    def refresh_categories(self) -> Any:                  # type: ignore[override]
        if self.scope in (SCOPE_UNIQUES, SCOPE_ALL) or self.scope.startswith("unique-"):
            return "all"
        return None

    # ---- detail strip (hidden until a row is selected)
    def _build_detail(self) -> Gtk.Widget:
        card = ui.Card(kind="raised", spacing=6)
        body = ui.hbox(16)
        self.d_icon = ui.ItemIcon(None, 44)
        self.d_icon.set_valign(Gtk.Align.START)
        info = ui.vbox(4)
        info.set_size_request(300, -1)
        self.d_name = ui.label("", "mt-h3", ellipsize=True)
        self.d_kind = ui.label("", "mt-caption mt-muted", ellipsize=True)
        prices = ui.hbox(14)
        self.d_prices = {unit: ui.CurrencyAmount(None, UNIT_SHORT[unit], size=16)
                         for unit in (eco.DIVINE, eco.EXALTED, eco.CHAOS)}
        for amount in self.d_prices.values():
            prices.append(amount)
        self.d_changes = ui.label("", "mt-caption", wrap=True)
        self.d_source = ui.label("", "mt-caption mt-dim", wrap=True)
        for w in (self.d_name, self.d_kind, prices, self.d_changes, self.d_source):
            info.append(w)
        self.d_chart = ui.LineChart(height=112, empty_text="No price history yet")
        self.d_chart.set_hexpand(True)
        chart_box = ui.vbox(2)
        chart_box.set_hexpand(True)
        self.d_chart_caption = ui.caption("")
        chart_box.append(self.d_chart)
        chart_box.append(self.d_chart_caption)
        actions = ui.vbox(6)
        actions.set_valign(Gtk.Align.CENTER)
        actions.append(ui.button("PoE2DB", lambda: self.selected and open_uri(self, poe2db_url(self.selected.name)),
                                 icon_name="help-browser-symbolic", small=True))
        actions.append(ui.button("Trade site", lambda: self.selected and open_uri(self, trade_url(self.engine.league, self.selected)),
                                 icon_name="emblem-shared-symbolic", small=True))
        actions.append(ui.CopyButton(lambda: self.selected.name if self.selected else "", "Copy name", small=True))
        actions.append(ui.button("Close", self.close_detail, icon_name="window-close-symbolic", kind="flat", small=True,
                                 tooltip="Hide the details"))
        body.append(self.d_icon)
        body.append(info)
        body.append(chart_box)
        body.append(actions)
        card.add(body)
        return card

    def close_detail(self) -> None:
        self.table.select(None)
        self.invest_table.select(None)
        self._row_selected(None)

    def _row_selected(self, row: EcoRow | None) -> None:
        self.selected = row
        self.detail.set_visible(row is not None)
        if row is None:
            return
        self.d_icon.set_key(row.item_id, fallback=row.name)
        self.d_name.set_text(row.name)
        self.d_name.set_tooltip_text(row.name)
        kind = "Trade listings (asking prices)" if row.kind == eco.KIND_LISTING else "Currency Exchange"
        self.d_kind.set_text(f"{row.category_label}{' · ' + row.variant if row.variant else ''} · {kind}")
        for unit, amount in self.d_prices.items():
            amount.set_value(price_in_unit(row, unit))
        parts = [f"24h {fmt_pct(row.change_24h)}", f"7d {fmt_pct(row.change_7d)}"]
        if row.change_30d is not None:
            parts.append(f"30d {fmt_pct(row.change_30d)}")
        parts.append(f"volume {row.volume_text}")
        self.d_changes.set_text("   ".join(parts))
        self.d_changes.set_tooltip_text(volume_tooltip(row))
        self.d_source.set_text(row.source_label)
        unit = self.unit_mode if self.unit_mode != "adaptive" else adaptive_unit(row.divine, self.rates)
        if row.item_id == unit:
            unit = eco.EXALTED
        points, source = price_series(self.engine, row, unit)
        self.d_chart.options["y_format"] = lambda v, u=unit: fmt_amount(v, u)
        self.d_chart.set_series({row.name: points} if points else None)
        self.d_chart_caption.set_text({"history": f"30-day history in {UNIT_SHORT.get(unit, unit)} (own snapshots)",
                                       "provider": f"7-day provider trend in {UNIT_SHORT.get(unit, unit)} (approximate)",
                                       "none": "No history recorded for this item yet"}[source])

    # ---- scope: chips, investment toggle, programmatic picks
    def pick_scope(self, scope: Any) -> None:
        """Show a ranking, a category, a subset or the investment list (also used by other pages and
        ``dev/refcheck.py``). Leaves the global search, as picking a chip does."""
        if not scope:
            return
        self.scope = scope
        if scope != SCOPE_INVEST:
            self._list_scope = scope
        if self.search_text or self.search.get_text():
            self.search_text = ""
            self.search.set_text("")
        self._sync_scope_widgets()
        self.render()

    _scope_picked = pick_scope

    def _sync_scope_widgets(self) -> None:
        """Make the chips and the investment toggle show ``self.scope`` without re-entering the handlers."""
        self._syncing = True
        try:
            chip = None if self.scope == SCOPE_INVEST else self.scope
            options = tuple(scope_chips(self.all_rows, chip))
            if options != self._chip_options:
                self._chip_options = options
                self.chips.set_options(options, chip)
            self.chips.set_value(chip)
            self.invest_btn.set_active(self.scope == SCOPE_INVEST)
        finally:
            self._syncing = False

    def _chip_picked(self, scope: Any) -> None:
        if self._syncing:
            return
        if scope is None:                       # the active chip was clicked again: it stays selected
            if self.scope != SCOPE_INVEST:
                self._sync_scope_widgets()
            return
        self.pick_scope(scope)

    def _invest_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._syncing:
            return
        self.pick_scope(SCOPE_INVEST if button.get_active() else self._list_scope)

    def _top_changed(self, top: Any) -> None:
        self.top = int(top)
        self.render()

    def _unit_changed(self, unit: Any) -> None:
        self.unit_mode = unit
        keep = self.selected
        self.table.refresh()                       # re-renders the value cells; drops the selection
        self.invest_table.refresh()
        self._reselect(keep)

    def _reselect(self, keep: EcoRow | None) -> None:
        """Select the row of ``keep``'s item again after the table was refilled (details stay open)."""
        target: Any = None
        if keep is not None:
            if self.main_stack.get_visible_child_name() == "invest":
                target = next((i for i in self.invest if i.quote.item_id == keep.item_id), None)
                table = self.invest_table
            else:
                target = next((r for r in self.table.rows if r.item_id == keep.item_id), None)
                table = self.table
            if target is not None and table.select(target):
                return
        if self.selected is not None:
            self._row_selected(None)

    def _searched(self, text: str) -> None:
        if (text or "") == self.search_text:
            return
        self.search_text = text or ""
        self.render()

    def _row_for(self, item_id: str) -> EcoRow | None:
        return self._by_id.get(item_id)

    # ---- data
    def reload(self) -> None:
        if not self._loaded_once:
            self.states.show_loading("Loading prices…", self.engine.league)
            self.invest_states.show_loading("Loading prices…", self.engine.league)
        engine = self.engine
        league = engine.league

        def work() -> tuple:
            rows = HUB.rows(engine)
            invest = engine.investments(limit=50)
            return league, rows, engine.rates(), invest

        ui.run_async(work, self._loaded, self._failed, token=self.token.renew())

    def _loaded(self, result: tuple) -> None:
        league, rows, rates, invest = result
        if league != self.engine.league:
            return
        self._loaded_once = True
        self.all_rows, self.rates, self.invest = rows, rates, invest
        self._by_id = {r.item_id: r for r in rows}
        self._sync_scope_widgets()
        self.update_banner()
        self.render()

    def _failed(self, error: Exception) -> None:
        if self._loaded_once:
            self.show_data_error(str(error))
        else:
            self.states.show_error("Could not read market data", str(error), on_retry=self.reload)
            self.invest_states.show_error("Could not read market data", str(error), on_retry=self.reload)

    def render(self) -> None:
        if not self._loaded_once:
            return                                 # first load still running
        league = self.engine.league
        source = source_note(self.engine.status())
        searching = bool(self.search_text.strip())
        ranked = ranking_is_ranked(self.scope) and not searching
        self.top_menu.set_visible(ranked)
        if searching:
            rows = rank_rows(search_rows(self.all_rows, self.search_text))
            self.main_stack.set_visible_child_name("ranking")
            self._show_rows(rows, overlay_footer(len(rows), self.scope, league, source, search=self.search_text),
                            "No item matches", "Try another name, base type or category.")
            return
        if self.scope == SCOPE_INVEST:
            self.main_stack.set_visible_child_name("invest")
            items = self.invest
            keep = self.selected
            self.invest_table.set_rows(items)
            if items:
                self.invest_states.show_content()
            else:
                self.invest_states.show_empty("No appreciating items yet",
                                              "Rankings need a known upward trend; refresh to collect live data.",
                                              icon_name="view-refresh-symbolic",
                                              action=ui.button("Refresh now", self.hard_refresh, kind="primary"))
            self.footer.set_text(overlay_footer(len(items), self.scope, league, source))
            self.footer.set_tooltip_text(self.footer.get_text())
            self._reselect(keep)
            return
        self.main_stack.set_visible_child_name("ranking")
        rows = scope_rows(self.all_rows, self.scope)
        if ranked:
            rows = rank_rows(rows, self.top)
        empty_text = "Unique prices are fetched on demand: press Refresh Economy." if self.scope.startswith("unique") \
            else "No provider has prices for this category in this league yet."
        self._show_rows(rows, overlay_footer(len(rows), self.scope, league, source, ranked=ranked),
                        "No prices in this category", empty_text)

    def _show_rows(self, rows: list[EcoRow], footer: str, empty_title: str, empty_text: str) -> None:
        keep = self.selected
        self.table.set_rows(rows)
        self.footer.set_text(footer)
        self.footer.set_tooltip_text(footer)
        if rows:
            self.states.show_content()
        elif self.all_rows:
            self.states.show_empty(empty_title, empty_text)
        else:
            self.states.show_empty("No market data", "No live or bundled prices exist for this league.",
                                   icon_name="network-offline-symbolic",
                                   action=ui.button("Refresh now", self.hard_refresh, kind="primary"))
        self._reselect(keep)                       # keeps the details open across refreshes and re-sorts


def _row_stub(inv: Any) -> EcoRow:
    q = inv.quote
    return EcoRow(q.item_id, q.name, q.category, category_label(q.category), q.kind, "exchange",
                  _f(q.divine), None, None)


# --------------------------------------------------------------------------- PoE2MT.com Economy

class SiteEconomyPage(EconomyBase):
    def __init__(self, ctx: Any) -> None:
        self._loaded_once = False
        open_btn = ui.button("Open poe2mt.com/economy", lambda: open_uri(self, POE2MT_ECONOMY_URL),
                             kind="primary", icon_name="web-browser-symbolic")
        copy_btn = ui.CopyButton(POE2MT_ECONOMY_URL, "Copy link", small=True)
        self.timeframe = "7d"
        self.tf_seg = ui.SegmentedControl([("24h", "24 h"), ("7d", "7 days")], 1, self._tf_changed)
        super().__init__(ctx, toolbar_start=[self.tf_seg], toolbar_end=[copy_btn, open_btn], scroll=True)
        self.rows: list[EcoRow] = []
        self.rates: dict = {}
        self.divine_hist: list = []

        tiles = ui.hbox(10, homogeneous=True)
        self.t_divine = ui.StatTile("Divine Orb", note="in Exalted Orbs")
        self.t_chaos = ui.StatTile("Divine Orb", note="in Chaos Orbs")
        self.t_items = ui.StatTile("Items priced")
        self.t_breadth = ui.StatTile("Market breadth")
        self.t_volume = ui.StatTile("Traded volume")
        for t in (self.t_divine, self.t_chaos, self.t_items, self.t_breadth, self.t_volume):
            tiles.append(t)
        self.add(tiles)

        self.divine_chart = ui.LineChart(height=320, empty_text="No Divine Orb history yet")
        self.divine_caption = ui.caption("")
        self.breadth_chart = ui.BarChart(height=360, horizontal=True, signed=True,
                                         value_format=lambda v: f"{v:+.1f}%", on_click=self._bar_category)
        row1 = ui.hbox(12, homogeneous=True)
        row1.append(ui.Card(self.divine_chart, self.divine_caption, title="Divine Orb", subtitle="price in Exalted Orbs"))
        row1.append(ui.Card(self.breadth_chart, title="Categories", subtitle="weighted % change · click to browse"))
        self.add(row1)

        self.gainers = ui.BarChart(height=230, horizontal=True, signed=True, value_format=lambda v: f"{v:+.1f}%",
                                   on_click=self._bar_item)
        self.losers = ui.BarChart(height=230, horizontal=True, signed=True, value_format=lambda v: f"{v:+.1f}%",
                                  on_click=self._bar_item)
        row2 = ui.hbox(12, homogeneous=True)
        row2.append(ui.Card(self.gainers, title="Biggest gainers", subtitle="items with at least 1 div traded"))
        row2.append(ui.Card(self.losers, title="Biggest losers", subtitle="items with at least 1 div traded"))
        self.add(row2)

        def small_table() -> ui.DataTable:
            return ui.DataTable([
                ui.Column(lambda r: r.name, "Item", expand=True, render=item_cell),
                ui.Column(lambda r: r.divine, "Value", numeric=True, width=90, format=lambda v: fmt_amount(v, "divine")),
                ui.Column(lambda r: r.change(self.timeframe), "Change", numeric=True, width=80,
                          render=lambda r: change_label(r.change(self.timeframe), r.change_sources.get(self.timeframe))),
                ui.Column(lambda r: r.change_7d, "Trend", width=100, render=spark_cell, sortable=False),
            ], sort=(1, True), on_activate=self._open_item, compact=True, min_height=380, empty_text="No prices yet")
        self.item_table = small_table()
        self.unique_table = small_table()
        row3 = ui.hbox(12, homogeneous=True)
        row3.append(ui.Card(self.item_table, title="Item Ranking", subtitle="top 25 non-currency goods · double-click to open",
                            action=ui.button("Open all", lambda: self._open_scope(SCOPE_ITEMS), kind="flat", small=True)))
        row3.append(ui.Card(self.unique_table, title="Unique Ranking", subtitle="top 25 uniques by asking price",
                            action=ui.button("Open all", lambda: self._open_scope(SCOPE_UNIQUES), kind="flat", small=True)))
        self.add(row3)

        self.cat_flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, max_children_per_line=4,
                                    min_children_per_line=2, column_spacing=10, row_spacing=10)
        self.add(ui.Card(self.cat_flow, title="Browse categories", subtitle="opens the Economy Overlay"))
        self.add(ui.caption("PoE2MT.com publishes the same economy online; this page is built locally from the "
                            "shared economy engine (poe.ninja and poe2scout)."))
        self.update_banner()
        self.reload()

    def _tf_changed(self, tf: Any) -> None:
        self.timeframe = tf
        self.render()

    def _open_scope(self, scope: str, search: str = "") -> None:
        HUB.pending["scope"] = scope
        if search:
            HUB.pending["search"] = search
        page = _OVERLAY_PAGE() if _OVERLAY_PAGE else None
        if page is not None:
            page.consume_pending()
        self.ctx.open_tool("Economy Overlay")

    def _open_item(self, row: EcoRow) -> None:
        if row is not None:
            self._open_scope(row.category, row.name)

    def _bar_category(self, bar: Any) -> None:
        cid = next((c.id for c in eco.CATEGORIES if c.label == bar.label), None)
        if cid:
            self._open_scope(cid)

    def _bar_item(self, bar: Any) -> None:
        row = next((r for r in self.rows if r.name == bar.label), None)
        self._open_item(row)

    def reload(self) -> None:
        engine = self.engine
        league = engine.league

        def work() -> tuple:
            return league, HUB.rows(engine), engine.rates(), engine.history(eco.DIVINE, 30 * 24, eco.EXALTED)

        ui.run_async(work, self._loaded, lambda e: self.fresh.set_state("cache", None, error=str(e)),
                     token=self.token.renew())

    def _loaded(self, result: tuple) -> None:
        league, rows, rates, divine_hist = result
        if league != self.engine.league:
            return
        self.rows, self.rates, self.divine_hist = rows, rates, divine_hist
        self._loaded_once = True
        self.update_banner()
        self.render()

    def render(self) -> None:
        if not self._loaded_once:
            return
        rows, tf = self.rows, self.timeframe
        by_id = {r.item_id: r for r in rows}
        div = by_id.get(eco.DIVINE)
        self.t_divine.update(fmt_amount(self.rates.get(eco.EXALTED)),
                             change=div.change(tf) if div else None, note="Exalted per Divine")
        self.t_chaos.update(fmt_amount(self.rates.get(eco.CHAOS)), note="Chaos Orbs per Divine")
        cats = len({r.category for r in rows})
        self.t_items.update(f"{len(rows):,}", note=f"{cats} categories")
        known = [r.change(tf) for r in rows if r.change(tf) is not None]
        up = sum(1 for v in known if v > 0.05)
        down = sum(1 for v in known if v < -0.05)
        self.t_breadth.update(f"{up} / {down}" if known else "—", note=f"rising / falling ({tf})")
        vol = sum(r.volume_divine or 0 for r in rows)
        self.t_volume.update(fmt_amount(vol, "div") if vol else "—", note="exchange goods")

        points = [(ts, float(p)) for ts, p in getattr(self, "divine_hist", [])]
        source = "history"
        if len(points) < 2 and div is not None and len(div.spark) >= 2 and self.rates.get(eco.EXALTED):
            ex_rate = float(self.rates[eco.EXALTED])
            # Divine priced in exalted moves inversely to Exalted priced in divine: use the Exalted trend
            ex_row = by_id.get(eco.EXALTED)
            if ex_row is not None and len(ex_row.spark) >= 2 and ex_row.spark_source == "provider":
                end = ex_row.timestamp
                step = 7 * 86400 / (len(ex_row.spark) - 1)
                points = [(end - 7 * 86400 + i * step, ex_rate * ex_row.spark[-1] / v)
                          for i, v in enumerate(ex_row.spark) if v > 0]
                source = "provider"
        self.divine_chart.options["y_format"] = lambda v: fmt_amount(v, "ex")
        self.divine_chart.set_series({"Divine Orb": points} if len(points) >= 2 else None)
        hours = (points[-1][0] - points[0][0]) / 3600 if len(points) >= 2 else 0
        span = f"{hours / 24:.1f} days" if hours >= 48 else f"{hours:.0f} h"
        self.divine_caption.set_text(f"Own snapshots over the last {span} (up to 30 days kept)"
                                     if source == "history" and len(points) >= 2
                                     else "7-day trend derived from the provider's Exalted Orb series (approximate)"
                                     if len(points) >= 2 else "History appears after a few live refreshes")

        heat = sorted(category_heat(rows, tf), key=lambda h: -(h.change or -1e9))
        self.breadth_chart.set_items([(h.label, h.change) for h in heat if h.change is not None])
        self.gainers.set_items([(r.name, r.change(tf)) for r in movers(rows, tf, 8, min_volume=1.0)])
        self.losers.set_items([(r.name, r.change(tf)) for r in movers(rows, tf, 8, min_volume=1.0, gainers=False)])
        self.item_table.set_rows(rank_rows(scope_rows(rows, SCOPE_ITEMS), 25))
        self.unique_table.set_rows(rank_rows(scope_rows(rows, SCOPE_UNIQUES), 25))

        ui.clear(self.cat_flow)
        for h in sorted(category_heat(rows, tf, "count"), key=lambda h: category_order(h.key)):
            self.cat_flow.append(self._category_button(h))

    def _category_button(self, h: HeatSummary) -> Gtk.Widget:
        btn = Gtk.Button()
        btn.add_css_class("flat")
        box = ui.vbox(2)
        box.append(ui.label(h.label, "mt-strong", ellipsize=True))
        info = ui.format_change(h.change)
        line = ui.hbox(6)
        line.append(ui.label(f"{h.count} items", "mt-caption mt-muted"))
        line.append(ui.label(info.text, f"mt-caption {info.css_class}"))
        box.append(line)
        btn.set_child(box)
        btn.set_tooltip_text(h.detail)
        btn.connect("clicked", lambda *_: self._open_scope(h.key))
        return ui.add_classes(btn, "mt-card") or btn


def category_order(cid: str) -> int:
    for index, c in enumerate(eco.CATEGORIES):
        if c.id == cid:
            return index
    return 999


# ----------------------------------------------------------------------------------------- Heatmap

class HeatmapPage(EconomyBase):
    def __init__(self, ctx: Any) -> None:
        self._loaded_once = False
        self.timeframe = "7d"
        self.mode = "treemap"
        self.weight_by = "volume"
        self.group = "exchange"
        self.drill: str | None = None
        self.tf_seg = ui.SegmentedControl([(v, t) for v, t in TIMEFRAMES], 1, self._tf_changed)
        self.mode_seg = ui.SegmentedControl([("treemap", "Treemap"), ("grid", "Grid")], 0, self._mode_changed)
        self.weight_menu = ui.dropdown([("volume", "Size: volume"), ("count", "Size: item count"),
                                        ("value", "Size: item value"), ("equal", "Size: equal")], 0,
                                       self._weight_changed, width=150)
        self.group_seg = ui.SegmentedControl([("exchange", "Exchange"), ("uniques", "Uniques"), ("all", "All")], 0,
                                             self._group_changed)
        super().__init__(ctx, toolbar_start=[self.tf_seg, self.group_seg])
        self.rows: list[EcoRow] = []
        self.back = ui.button("All categories", self._go_up, icon_name="go-previous-symbolic", kind="flat", small=True)
        self.back.set_visible(False)
        self.crumb = ui.label("", "mt-h3")
        self.crumb_note = ui.caption("")
        head = ui.hbox(10)
        head.append(self.back)
        head.append(self.crumb)
        head.append(self.crumb_note)
        head.append(ui.spacer())
        head.append(self.weight_menu)
        head.append(self.mode_seg)
        self.crumb_note.set_ellipsize(Pango.EllipsizeMode.END)
        self.crumb_note.set_hexpand(False)
        self.heat = ui.HeatGrid(mode="treemap", height=440, on_click=self._clicked,
                                value_format=lambda v: f"{v:+.1f}%", empty_text="No price changes for this timeframe")
        self.heat.set_vexpand(True)
        self.heat_states = ui.StateStack(self.heat)
        self.heat_states.set_vexpand(True)
        left = ui.vbox(8)
        left.set_hexpand(True)
        self.coverage = ui.Banner("", "info", icon_name="dialog-information-symbolic")
        self.coverage.set_visible(False)
        left.append(head)
        left.append(self.coverage)
        left.append(self.heat_states)

        self.side_title = ui.label("Top movers", "mt-h3")
        self.side_up = ui.vbox(4)
        self.side_down = ui.vbox(4)
        self.side_note = ui.caption("", wrap=True)
        side = ui.Card(title="Movers", spacing=6)
        side.add(ui.kicker("Gainers"))
        side.add(self.side_up)
        side.add(ui.separator())
        side.add(ui.kicker("Losers"))
        side.add(self.side_down)
        side.add(ui.separator())
        side.add(self.side_note)
        side.set_size_request(270, -1)
        body = ui.hbox(12)
        body.set_vexpand(True)
        body.append(left)
        body.append(ui.scrolled(side, min_height=200))
        self.add(body)
        self.update_banner()
        self.reload()

    def _tf_changed(self, tf: Any) -> None:
        self.timeframe = tf
        self.render()

    def _mode_changed(self, mode: Any) -> None:
        self.mode = mode
        self.heat.set_mode(mode)

    def _weight_changed(self, weight: Any) -> None:
        self.weight_by = weight
        self.render()

    def _group_changed(self, group: Any) -> None:
        self.group = group
        self.drill = None
        self.render()

    @property
    def refresh_categories(self) -> Any:                  # type: ignore[override]
        return "all" if self.group != "exchange" else None

    def _go_up(self) -> None:
        self.drill = None
        self.render()

    def _clicked(self, cell: Any) -> None:
        summary = cell.data
        if self.drill is None and isinstance(summary, HeatSummary):
            self.drill = summary.key
            self.render()
        elif isinstance(summary, HeatSummary) and summary.best is not None:
            HUB.pending["scope"] = summary.best.category
            HUB.pending["search"] = summary.best.name
            page = _OVERLAY_PAGE() if _OVERLAY_PAGE else None
            if page is not None:
                page.consume_pending()
            self.ctx.open_tool("Economy Overlay")

    def reload(self) -> None:
        engine = self.engine
        league = engine.league
        if not self.rows:
            self.heat_states.show_loading("Building heatmap…", league)
        ui.run_async(lambda: (league, HUB.rows(engine)), self._loaded,
                     lambda e: self.heat_states.show_error("Could not read market data", str(e), on_retry=self.reload),
                     token=self.token.renew())

    def _loaded(self, result: tuple) -> None:
        league, rows = result
        if league != self.engine.league:
            return
        self._loaded_once = True
        self.rows = rows
        self.update_banner()
        self.render()

    def render(self) -> None:
        if not self._loaded_once:
            return
        tf = self.timeframe
        pool = self.rows if self.group == "all" else [r for r in self.rows if r.group == self.group]
        if self.drill is not None:
            members = [r for r in pool if r.category == self.drill]
            weight = self.weight_by
            cells = item_heat(members, tf, weight, limit=80 if self.mode == "treemap" else 120)
            self.back.set_visible(True)
            self.crumb.set_text(category_label(self.drill))
            self.crumb_note.set_text(f"{len(members)} items · click a tile to open it in the Economy Overlay")
            scope_rows_ = members
        else:
            weight = "volume" if self.weight_by == "value" else self.weight_by
            cells = category_heat(pool, tf, weight)
            self.back.set_visible(False)
            self.crumb.set_text("All categories")
            self.crumb_note.set_text("Colour: weighted % change · area: √ traded volume · click to drill in")
            scope_rows_ = pool
        known = [c for c in cells if c.change is not None]
        with_change = sum(1 for r in scope_rows_ if r.change(tf) is not None)
        thin = bool(scope_rows_) and with_change < 0.3 * len(scope_rows_)
        self.coverage.set_visible(thin)
        if thin:
            self.coverage.update(f"Only {with_change} of {len(scope_rows_)} items have a known {tf} change.",
                                 "Live exchange digests carry no trend: changes appear as our own hourly snapshots "
                                 "accumulate (a 24 h change needs a day of history). Grey tiles have no data, not 0 %.")
        self.heat.set_items([ui.HeatCell(c.label, c.change, max(c.weight, 0.01), c.detail, c) for c in cells])
        if not self.rows:
            self.heat_states.show_empty("No market data", "No live or bundled prices for this league.",
                                        action=ui.button("Refresh now", self.hard_refresh, kind="primary"))
        elif not known:
            note = "30-day changes need 30 days of own snapshots; try 7 days." if tf == "30d" else \
                "No item in this view has a known change for this timeframe."
            self.heat_states.show_empty("No changes to show", note, icon_name="view-grid-symbolic")
        else:
            self.heat_states.show_content()
        self._fill_side(scope_rows_, tf)

    def _fill_side(self, rows: list[EcoRow], tf: str) -> None:
        for box, gain in ((self.side_up, True), (self.side_down, False)):
            ui.clear(box)
            found = movers(rows, tf, 6, min_volume=0.5 if self.group == "exchange" else 0.0, gainers=gain)
            if not found:
                box.append(ui.caption("—"))
            for r in found:
                line = ui.hbox(6)
                name = ui.label(r.name, "mt-strong" if gain else "", ellipsize=True, max_chars=24, tooltip=r.name)
                name.set_hexpand(True)
                line.append(name)
                line.append(change_label(r.change(tf), r.change_sources.get(tf)))
                box.append(line)
        approx = sum(1 for r in rows if r.change_sources.get(tf) not in (None, "history"))
        note = f"{approx} of {len(rows)} changes come from provider trends (approximate)." if approx else \
            "All changes measured against our own stored snapshots."
        self.side_note.set_text(note + " Thin markets (< 0.5 div traded) are left out of the mover lists.")


# ------------------------------------------------------------------------------------ Investment

class MetricTile(Gtk.Box):
    """Colour-coded score tile (Liquidity, Risk, ...): tinted by ``metric_tone``, explained on hover."""

    def __init__(self, key: str, title: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        self.key, self.kind = key, "neutral"
        self.add_css_class("mt-banner")
        self.add_css_class(self.kind)
        self.set_hexpand(True)
        self.append(ui.label(title, "mt-caption mt-muted", xalign=0.5))
        self.value = ui.label("—", "mt-strong mt-numeric", xalign=0.5)
        self.append(self.value)
        self.set_tooltip_text(METRIC_HELP[key])

    def update(self, text: str, value: float | None, detail: str = "") -> None:
        kind = metric_tone(self.key, value)
        self.remove_css_class(self.kind)
        self.kind = kind
        self.add_css_class(kind)
        self.value.set_text(text)
        self.set_tooltip_text(METRIC_HELP[self.key] + (f"\n{detail}" if detail else ""))


class MiniChart(Gtk.Box):
    """One price series in a reference currency: name, % change over the range, small chart."""

    def __init__(self, unit: str, title: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("mt-card")
        self.add_css_class("flush")
        self.set_hexpand(True)
        self.unit, self.title = unit, title
        inner = ui.vbox(0)
        ui.set_margins(inner, 5, 6, 2, 6)
        head = ui.hbox(5)
        name = ui.label(title, "mt-caption mt-muted", ellipsize=True)
        name.set_hexpand(True)
        head.append(name)
        self.delta = ui.label("", "mt-caption mt-numeric", xalign=1.0)
        head.append(self.delta)
        inner.append(head)
        self.chart = ui.LineChart(height=88, empty_text="No history", y_format=fmt_axis)
        inner.append(self.chart)
        self.append(inner)

    def set_data(self, name: str, points: list, source: str, same_item: bool) -> None:
        change = ui.percent_change(points[0][1], points[-1][1]) if len(points) >= 2 else None
        info = ui.format_change(change)
        for css in ("mt-up", "mt-down", "mt-flat"):
            self.delta.remove_css_class(css)
        self.delta.add_css_class(info.css_class)
        self.delta.set_text("" if same_item else info.text)
        self.chart.options["empty_text"] = "Same currency" if same_item else "No history"
        color = "green" if (change or 0) > 0 else ("red" if (change or 0) < 0 else "muted")
        self.chart.options["x_format"] = axis_dates(points)
        self.chart.set_series(ui.Series(name, points, color) if points else None)
        self.set_tooltip_text({"history": f"Price in {self.title} Orbs from this app's own stored snapshots",
                               "provider": f"Price in {self.title} Orbs: the provider's 7-day trend re-scaled "
                                           "to today's price (approximate)",
                               "none": f"The item is the {self.title} Orb itself" if same_item
                               else "No price history for this item yet"}[source])


class InvestmentPage(EconomyBase):
    toggle_command = "invest.toggle"
    SPLIT = 0.58                               # table share of the table / detail split

    def __init__(self, ctx: Any) -> None:
        self.filter = AnalysisFilter()
        self._loaded_once = False
        self.preset = "best"
        self.analyses: list[Analysis] = []
        self.rates: dict = {}
        self.selected: Analysis | None = None
        self._restoring = False
        self._detail_item: str | None = None
        self._split_ratio = self.SPLIT
        self._split_width = 0
        self._split_dragging = False
        super().__init__(ctx, refresh_text="Refresh Economy", slim=True, spacing=8)
        self._set_busy(False)

        # filters: one row at overlay width, wrapping to two when the page is narrower
        self.e_search = ui.search_entry("Search item", self._search, width=176)
        cats = [("all", "All"), ("exchange", "All exchange"), ("uniques", "All uniques")]
        cats += [(c.id, c.label) for c in eco.CATEGORIES]
        self.e_cat = ui.dropdown(cats, 0, self._set("category"), width=168, searchable=True)
        self.e_risk = ui.dropdown([("any", "Any"), ("low", "Low"), ("medium", "Medium"), ("high", "High")],
                                  0, self._set("risk"), width=104)
        filters = ui.WrapBox(spacing=10, line_spacing=6)
        filters.append(self._field("Search item", self.e_search))
        filters.append(self._field("Category", self.e_cat))
        filters.append(self._field("Risk", self.e_risk))
        self.num_entries: dict[str, Gtk.Entry] = {}
        for key, title, tip, hint in (
                ("min_value", "Min value (div)", "Lowest price in Divine Orbs", "any"),
                ("max_value", "Max value (div)", "Highest price in Divine Orbs", "any"),
                ("min_volume", "Min volume", "Lowest volume, in the unit the source reports (see the Volume column)", "any"),
                ("min_change_7d", "Min 7d change %", "Lowest 7-day price change in percent", "any"),
                ("max_risk", "Max risk", "Highest risk score, 0-100", "0-100")):
            entry = Gtk.Entry(width_chars=8, max_width_chars=8, placeholder_text=hint)
            entry.add_css_class("small")
            entry.set_tooltip_text(tip)
            entry.connect("changed", self._num_changed, key)
            self.num_entries[key] = entry
            filters.append(self._field(title, entry))
        self.add(filters)

        self.presets = ui.ChipGroup([(v, t) for v, t in PRESETS], self.preset, self._preset_changed)
        self.presets.set_hexpand(False)
        self.spread_note = ui.label("", "mt-caption mt-dim", xalign=1.0, ellipsize=True)
        self.spread_note.set_hexpand(True)
        self.spread_note.set_tooltip_text(
            "Scores come from price, trend and volume. A live buy / sell spread would need GGG's hourly "
            "Currency Exchange data, which this app does not request.")
        prow = ui.hbox(12)
        prow.append(self.presets)
        prow.append(self.spread_note)
        self.add(prow)

        self.table = ui.DataTable([
            ui.Column(lambda a: a.row.name, "Item", expand=True,
                      render=lambda a: item_cell(a.row, show_category=False, icon=22)),
            ui.Column(lambda a: a.row.divine, "Price", numeric=True, width=72, render=self._price_cell),
            ui.Column(lambda a: a.row.change_24h, "24h", numeric=True, width=60,
                      render=lambda a: change_label(a.row.change_24h, a.row.change_sources.get("24h"),
                                               compact=True)),
            ui.Column(lambda a: a.row.change_7d, "7d", numeric=True, width=60,
                      render=lambda a: change_label(a.row.change_7d, a.row.change_sources.get("7d"),
                                               compact=True)),
            ui.Column(lambda a: a.row.change_30d, "30d", numeric=True, width=60,
                      render=lambda a: change_label(a.row.change_30d, a.row.change_sources.get("30d"),
                                               compact=True)),
            ui.Column(lambda a: a.row.volume, "Volume", numeric=True, width=76, format=lambda _v: "",
                      render=lambda a: ui.label(volume_short(a.row), "mt-numeric mt-muted", xalign=1.0,
                                                tooltip=volume_tooltip(a.row))),
            ui.Column(lambda a: (len(CONCLUSIONS) - CONCLUSION_RANK[a.conclusion]) * 1000 + a.score, "Conclusion",
                      width=130, render=lambda a: ui.status_pill(a.conclusion, CONCLUSION_DOT[a.conclusion])),
            ui.Column(lambda a: a.score, "Score", numeric=True, width=48, css="mt-strong mt-gold"),
            ui.Column(lambda a: a.risk, "Risk", numeric=True, width=44,
                      css=lambda a: {"low": "mt-up", "medium": "mt-flat", "high": "mt-down"}[a.risk_band]),
        ], on_select=self._on_select, empty_text="No items match the filters", compact=True)
        set_header_tooltips(self.table, {
            1: "Current price, in the largest currency in which it is at least 1",
            2: "Change over 24 h (own snapshots, else the last step of the provider's daily trend)",
            3: "Change over 7 days (own snapshots, else the provider's trend)",
            4: "Change over 30 days, from this app's own stored snapshots",
            5: VOLUME_HELP,
            6: "Strong candidate, Worth watching, Neutral, Risky or Weak candidate (from score, risk and confidence)",
            7: "0-100 from 7-day trend, 24 h trend, liquidity and risk",
            8: METRIC_HELP["risk"]})
        columns = self.table.view.get_columns()
        self.col_30d = columns.get_item(4)
        self.narrow_columns = (columns.get_item(2), columns.get_item(5))     # 24h and Volume go first
        self._narrow = False
        self.states = ui.StateStack(self.table)
        self.states.set_vexpand(True)
        self.states.set_size_request(420, -1)
        self.detail = self._build_detail()
        detail_scroll = ui.scrolled(self.detail)
        detail_scroll.set_size_request(400, -1)
        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=True, vexpand=True)
        self.paned.set_start_child(self.states)
        self.paned.set_end_child(detail_scroll)
        self.paned.set_resize_start_child(True)
        self.paned.set_resize_end_child(True)
        self.paned.set_shrink_start_child(False)
        self.paned.set_shrink_end_child(False)
        self.paned.connect("notify::max-position", self._split_resized)
        self.paned.connect("notify::position", self._split_moved)
        presses = Gtk.EventControllerLegacy()
        presses.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        presses.connect("event", self._split_event)
        self.paned.add_controller(presses)
        self.add(self.paned)
        bar, self.footer, self.footer_hint = footer_bar(self.shortcut_text())
        self.add(bar)
        self.update_banner()
        self.reload()

    def _refresh_text(self) -> str:
        return "Refresh Economy"

    def shortcut_changed(self, text: str) -> None:
        if hasattr(self, "footer_hint"):
            self.footer_hint.set_text(text)
            self.footer_hint.set_visible(bool(text))

    def status_prefix(self) -> str:
        count = len(self.analyses)
        return f"{count:,} items" if count else ""

    # ---- table / detail split: keeps its proportion on resize, follows the user's drag
    def _split_resized(self, paned: Gtk.Paned, _param: Any) -> None:
        width = paned.get_width()
        if width <= 0 or width == self._split_width:
            return
        self._split_width = width

        def apply() -> bool:                       # not inside the allocation that told us the width
            paned.set_position(split_position(paned.get_width(), self._split_ratio))
            return False
        GLib.idle_add(apply)

    def _split_moved(self, paned: Gtk.Paned, _param: Any) -> None:
        # GTK also moves the divider itself (resize, minimum sizes): only a pointer drag sets the ratio
        if self._split_dragging and paned.get_width() > 0:
            self._split_ratio = clamp(paned.get_position() / paned.get_width(), 0.3, 0.75)
        narrow = table_is_narrow(paned.get_position())
        if narrow != self._narrow:                 # a narrow table drops 24h and Volume, never the names
            self._narrow = narrow
            for column in self.narrow_columns:
                column.set_visible(not narrow)

    def _split_event(self, _controller: Any, event: Any) -> bool:
        if event is None:                          # synthetic activation (no pointer event behind it)
            return False
        kind = event.get_event_type()
        if kind == Gdk.EventType.BUTTON_PRESS:
            self._split_dragging = True
        elif kind in (Gdk.EventType.BUTTON_RELEASE, Gdk.EventType.TOUCH_END, Gdk.EventType.TOUCH_CANCEL):
            self._split_dragging = False
        return False                               # never consume: the divider handles the drag itself

    @staticmethod
    def _field(title: str, widget: Gtk.Widget) -> Gtk.Widget:
        box = ui.vbox(2)
        box.append(ui.label(title, "mt-caption mt-muted"))
        box.append(widget)
        return box

    def _price_cell(self, a: Analysis) -> Gtk.Widget:
        amount, unit = display_price(a.row, "adaptive", self.rates)
        box = ui.hbox(5)
        box.set_halign(Gtk.Align.END)
        box.append(ui.label(fmt_amount(amount), "mt-numeric", xalign=1.0))
        box.append(currency_icon(unit, 14))
        box.set_tooltip_text(conversions_text(a.row))
        return box

    def _set(self, attr: str) -> Callable[[Any], None]:
        def handler(value: Any) -> None:
            setattr(self.filter, attr, value)
            self.render()
        return handler

    def _search(self, text: str) -> None:
        self.filter.text = text or ""
        self.render()

    def _num_changed(self, entry: Gtk.Entry, key: str) -> None:
        text = entry.get_text().strip()
        value = _f(_num(text)) if text else None
        entry.remove_css_class("error")
        if text and value is None:
            entry.add_css_class("error")
            return
        setattr(self.filter, key, value)
        self.render()

    def _preset_changed(self, preset: Any) -> None:
        self.preset = preset
        self.render()

    # ---- detail panel
    def _build_detail(self) -> Gtk.Widget:
        box = ui.vbox(10)
        ui.set_margins(box, 0, 6, 10, 10)
        self.d_empty = ui.vbox(4)                  # narrow on purpose: it must not push the divider
        self.d_empty.set_valign(Gtk.Align.CENTER)
        self.d_empty.set_vexpand(True)
        self.d_empty.append(ui.label("Select an item", "mt-h3", xalign=0.5))
        self.d_empty.append(ui.label("Its price history, scores and a profit simulation appear here.",
                                     "mt-caption mt-muted", xalign=0.5, wrap=True))
        box.append(self.d_empty)
        self.d_box = ui.vbox(8)
        self.d_box.set_visible(False)
        box.append(self.d_box)

        # title + one-line summary
        head = ui.hbox(10)
        self.d_icon = ui.ItemIcon(None, 38)
        head.append(self.d_icon)
        names = ui.vbox(1)
        names.set_hexpand(True)
        self.d_name = ui.label("", "mt-h2", ellipsize=True)
        self.d_sub = ui.label("", "mt-caption mt-muted", ellipsize=True)
        names.append(self.d_name)
        names.append(self.d_sub)
        head.append(names)
        self.d_box.append(head)

        # verdict card with the score
        self.d_verdict = ui.hbox(12, css="mt-banner neutral")
        self._verdict_kind = "neutral"
        words = ui.vbox(1)
        words.set_hexpand(True)
        words.set_valign(Gtk.Align.CENTER)
        self.d_conclusion = ui.label("", "mt-h3")
        self.d_terms = ui.label("", "mt-caption mt-muted", ellipsize=True)
        words.append(self.d_conclusion)
        words.append(self.d_terms)
        score = ui.vbox(0)
        score.set_valign(Gtk.Align.CENTER)
        score.append(ui.label("Score", "mt-kicker", xalign=1.0))
        self.d_score = ui.label("", "mt-h2 mt-gold mt-numeric", xalign=1.0)
        score.append(self.d_score)
        self.d_verdict.append(words)
        self.d_verdict.append(score)
        self.d_verdict.set_tooltip_text("Score 0-100 from the 7-day trend (40 %), the 24 h trend (10 %), liquidity "
                                        "(30 %) and low risk (20 %). A screening aid, not advice.")
        self.d_box.append(self.d_verdict)

        # price history: range picker + three mini charts
        hist_head = ui.hbox(10)
        hist_head.append(ui.kicker("Price history"))
        self.d_range = ui.SegmentedControl([(168, "7 days"), (720, "30 days")], 1, lambda _v: self._fill_charts())
        hist_head.append(self.d_range)
        self.d_hist_note = ui.label("", "mt-caption mt-dim", ellipsize=True, xalign=1.0)
        self.d_hist_note.set_hexpand(True)
        hist_head.append(self.d_hist_note)
        self.d_box.append(hist_head)
        charts = ui.hbox(8, homogeneous=True)
        self.d_charts: dict[str, MiniChart] = {}
        for unit, title in ((eco.DIVINE, "Divine"), (eco.EXALTED, "Exalted"), (eco.CHAOS, "Chaos")):
            self.d_charts[unit] = MiniChart(unit, title)
            charts.append(self.d_charts[unit])
        self.d_box.append(charts)

        # four colour-coded metric tiles
        tiles = ui.hbox(8)                         # natural widths: "Relative strength" must not be cut
        self.d_tiles = {k: MetricTile(k, t) for k, t in (("liq", "Liquidity"), ("risk", "Risk"),
                                                         ("conf", "Confidence"), ("rs", "Relative strength"))}
        for tile in self.d_tiles.values():
            tiles.append(tile)
        self.d_box.append(tiles)

        # why
        why = ui.vbox(3)
        why.append(ui.kicker("Why?"))
        self.d_why = ui.vbox(2)
        why.append(self.d_why)
        self.d_box.append(why)

        # profit simulation
        sim = ui.vbox(4)
        sim.append(ui.kicker("Profit simulation"))
        sim.append(ui.label("Scenario calculator only: live spread is not connected.", "mt-caption mt-dim",
                            tooltip="Hold-and-sell maths on your own numbers. A live buy / sell spread would "
                                    "need GGG's hourly Currency Exchange data, which this app does not request."))
        grid = Gtk.Grid(column_spacing=8, row_spacing=2)
        self.s_qty = self._entry("5")
        self.s_buy = self._entry("")
        self.s_inc = self._entry("5")
        for i, (t, e) in enumerate((("Quantity", self.s_qty), ("Buy price / item (div)", self.s_buy),
                                    ("Expected increase %", self.s_inc))):
            grid.attach(ui.label(t, "mt-caption mt-muted"), i, 0, 1, 1)
            grid.attach(e, i, 1, 1, 1)
            e.connect("changed", lambda *_: self._simulate())
        sim.append(grid)
        self.s_result = ui.label("", "mt-strong", wrap=True)
        sim.append(self.s_result)
        self.d_box.append(sim)

        # further tools, below the fold
        self.d_spread = ui.Card(title="Live spread", spacing=4)
        self.d_spread_text = ui.label("", "mt-caption", wrap=True)
        self.d_spread.add(self.d_spread_text)
        self.d_spread.set_visible(False)
        self.d_box.append(self.d_spread)

        flip = ui.Card(title="Flip calculator", subtitle="buy with a budget, sell everything (gross)", spacing=8)
        fgrid = Gtk.Grid(column_spacing=8, row_spacing=4)
        self.f_budget = self._entry("1000")
        self.f_buy = self._entry("")
        self.f_sell = self._entry("")
        self.f_lot = self._entry("1")
        self.f_gold = self._entry("")
        self.f_cur = ui.dropdown([(eco.EXALTED, "Exalted"), (eco.DIVINE, "Divine"), (eco.CHAOS, "Chaos")], 0,
                                 lambda _v: self._prefill_flip(), width=110)
        fields = (("Budget", self.f_budget), ("Currency", self.f_cur), ("Buy / item", self.f_buy),
                  ("Sell / item", self.f_sell), ("Lot size", self.f_lot), ("Gold / item", self.f_gold))
        for i, (t, e) in enumerate(fields):
            fgrid.attach(ui.label(t, "mt-caption mt-muted"), i % 3, (i // 3) * 2, 1, 1)
            fgrid.attach(e, i % 3, (i // 3) * 2 + 1, 1, 1)
            if isinstance(e, Gtk.Entry):
                e.connect("changed", lambda *_: self._flip())
        flip.add(fgrid)
        self.f_result = ui.KeyValueGrid(columns=1)
        for k in ("Quantity", "Spent", "Proceeds", "Profit", "Return", "Leftover", "Gold cost"):
            self.f_result.add(k, "—")
        flip.add(self.f_result)
        self.f_note = ui.label("", "mt-caption mt-muted", wrap=True)
        flip.add(self.f_note)
        self.d_box.append(flip)
        self.d_box.append(ui.caption("Screening aid, not advice. Scores use this tool's documented formulas; "
                                     "execution, gold cost and market movement are not included."))
        return box

    @staticmethod
    def _entry(text: str) -> Gtk.Entry:
        e = Gtk.Entry(text=text, width_chars=8)
        e.add_css_class("small")
        return e

    def _on_select(self, a: Analysis | None) -> None:
        if not self._restoring:
            self._selected(a)

    def _selected(self, a: Analysis | None) -> None:
        self.selected = a
        self.d_empty.set_visible(a is None)
        self.d_box.set_visible(a is not None)
        if a is None:
            self._detail_item = None
            return
        r = a.row
        self.d_icon.set_key(r.item_id, fallback=r.name)
        self.d_name.set_text(r.name)
        self.d_name.set_tooltip_text(r.name)
        summary = analysis_summary(a, self.rates)
        self.d_sub.set_text(summary)
        self.d_sub.set_tooltip_text(f"{summary}\n{conversions_text(r)}\n{volume_tooltip(r)}")
        kind = CONCLUSION_DOT[a.conclusion]
        self.d_verdict.remove_css_class(self._verdict_kind)
        self._verdict_kind = kind
        self.d_verdict.add_css_class(kind)
        self.d_conclusion.set_text(a.conclusion)
        self.d_score.set_text(f"{a.score}/100")
        self.d_terms.set_text(f"24h {fmt_pct(r.change_24h)} {a.short_term.lower()}  ·  "
                              f"7d {fmt_pct(r.change_7d)} {a.long_term.lower()}"
                              + ("" if r.change_30d is None else f"  ·  30d {fmt_pct(r.change_30d)}"))
        self.d_terms.set_tooltip_text(f"Short term (24 h): {a.short_term}. Week: {a.long_term}.")
        self.d_tiles["liq"].update("—" if a.liquidity is None else f"{a.liquidity}/100", a.liquidity,
                                   "This item: " + (volume_tooltip(r) or "no volume reported"))
        self.d_tiles["risk"].update(f"{a.risk}/100", a.risk,
                                    f"This item: {a.risk_band} risk"
                                    + ("" if a.volatility is None else f", volatility {a.volatility * 100:.1f} % per step"))
        self.d_tiles["conf"].update(f"{a.confidence}%", a.confidence,
                                    "This item: " + ("bundled snapshot" if r.bundled else "stale quote" if r.stale
                                                     else "live quote")
                                    + f", {max(r.history_points, len(r.spark))} trend points")
        self.d_tiles["rs"].update("—" if a.relative_strength is None else f"{a.relative_strength}/100",
                                  a.relative_strength, f"This item: 7d {fmt_pct(r.change_7d)} within {r.category_label}")
        ui.clear(self.d_why)
        for reason in a.reasons:
            self.d_why.append(ui.label("•  " + reason, "mt-caption", wrap=True))
        self.d_spread.set_visible(a.spread is not None)
        if a.spread is not None:
            f = a.spread.flip
            self.d_spread_text.set_text(
                f"Hourly exchange range: buy at {fmt_amount(f.buy_price, f.currency)}, sell at "
                f"{fmt_amount(f.sell_price, f.currency)} → {fmt_pct(f.return_pct)} gross on "
                f"{fmt_amount(f.quantity)} items (depth {fmt_amount(a.spread.depth) if a.spread.depth else '—'}), "
                f"score {a.spread.score}, risk {a.spread.risk}, confidence {a.spread.confidence}. "
                "A range of completed trades, not an order book.")
        if self._detail_item != r.item_id:         # a new item: start the calculators from its price
            self._detail_item = r.item_id
            self.s_buy.set_text(f"{r.divine:.4g}" if r.divine else "")
            self._prefill_flip()
        self._fill_charts()
        self._simulate()

    def _fill_charts(self) -> None:
        a = self.selected
        if a is None:
            return
        hours = self.d_range.value
        sources = set()
        for unit, chart in self.d_charts.items():
            same = a.row.item_id == unit
            points, source = ([], "none") if same else price_series(self.engine, a.row, unit, hours)
            chart.set_data(a.row.name, points, source, same)
            if not same:
                sources.add(source)
        if "history" in sources:
            note = "own snapshots"
        elif "provider" in sources:
            note = "provider 7d, approx."
        else:
            note = "no history yet"
        self.d_hist_note.set_text(note)
        self.d_hist_note.set_tooltip_text(
            "Charts use this app's own stored snapshots when it has at least two; otherwise the provider's "
            "7-day trend re-scaled to today's price, whatever range is picked.")

    def _prefill_flip(self) -> None:
        a = self.selected
        if a is None:
            return
        cur = self.f_cur.get_value()
        if a.spread is not None:
            rate = self.engine.price_in(a.spread.flip.currency, cur)
            buy = _f(a.spread.flip.buy_price * rate) if rate else None
            sell = _f(a.spread.flip.sell_price * rate) if rate else None
        else:
            buy = price_in_unit(a.row, cur)
            sell = buy * 1.05 if buy else None
        self.f_buy.set_text(f"{buy:.4g}" if buy else "")
        self.f_sell.set_text(f"{sell:.4g}" if sell else "")
        self.f_note.set_text("Prefilled from the hourly range." if a.spread is not None
                             else "Prefilled with the current price and a 5 % higher sell price - edit to your quotes.")
        self._flip()

    def _flip(self) -> None:
        cur = self.f_cur.get_value()
        item = self.selected.row.item_id if self.selected else "item"
        result, error = flip_calc(self.f_budget.get_text(), self.f_buy.get_text(), self.f_sell.get_text(),
                                  self.f_lot.get_text(), self.f_gold.get_text(),
                                  self.selected.spread.depth if self.selected and self.selected.spread else None,
                                  item=item, currency=cur)
        unit = UNIT_SHORT.get(cur, cur)
        if result is None:
            for k in ("Quantity", "Spent", "Proceeds", "Profit", "Return", "Leftover", "Gold cost"):
                self.f_result.set(k, "—")
            self.f_note.set_text(error)
            return
        profit_css = "mt-up" if result.profit > 0 else ("mt-down" if result.profit < 0 else "mt-flat")
        self.f_result.set("Quantity", f"{result.quantity:,.0f} ({result.lots:,.0f} lots)")
        self.f_result.set("Spent", fmt_amount(result.spent, unit))
        self.f_result.set("Proceeds", fmt_amount(result.proceeds, unit))
        self.f_result.set("Profit", fmt_amount(result.profit, unit))
        profit = self.f_result.get_widget("Profit")
        for c in ("mt-up", "mt-down", "mt-flat"):
            profit.remove_css_class(c)
        profit.add_css_class(profit_css)
        profit.add_css_class("mt-strong")
        self.f_result.set("Return", fmt_pct(result.return_pct))
        self.f_result.set("Leftover", fmt_amount(result.leftover, unit))
        self.f_result.set("Gold cost", "—" if result.gold_cost is None else f"{result.gold_cost:,.0f} gold")
        if error:
            self.f_note.set_text(error)

    def _simulate(self) -> None:
        s = scenario(self.s_qty.get_text(), self.s_buy.get_text(), self.s_inc.get_text())
        for c in ("mt-up", "mt-down", "mt-flat"):
            self.s_result.remove_css_class(c)
        if s is None:
            self.s_result.set_text("Enter a quantity, a buy price and the expected move.")
            return
        self.s_result.set_text(f"Cost {fmt_amount(s.cost, 'div')} → worth {fmt_amount(s.value_after, 'div')}: "
                               f"{'+' if s.profit >= 0 else ''}{fmt_amount(s.profit, 'div')} "
                               f"({s.increase_pct:+.1f}%)")
        self.s_result.add_css_class("mt-up" if s.profit > 0 else "mt-down" if s.profit < 0 else "mt-flat")

    # ---- data
    def reload(self) -> None:
        engine = self.engine
        league = engine.league
        if not self._loaded_once:
            self.states.show_loading("Analysing the market…", league)

        def work() -> tuple:
            rows = HUB.rows(engine)
            spreads = {o.quote.item_id: o for o in engine.opportunities(1000, eco.EXALTED, limit=None)}
            return league, analyse_rows(rows, engine.volatility, spreads), spreads, engine.rates()

        ui.run_async(work, self._loaded, self._failed, token=self.token.renew())

    def _loaded(self, result: tuple) -> None:
        league, analyses, spreads, rates = result
        if league != self.engine.league:
            return
        self._loaded_once = True
        self.analyses, self.rates = analyses, rates
        self.spread_note.set_text(f"Market analysis · {len(spreads)} live hourly spreads" if spreads
                                  else "Market analysis · live spread not connected (needs GGG hourly exchange data)")
        self.update_banner()
        self.render()

    def _failed(self, error: Exception) -> None:
        if self._loaded_once:
            self.show_data_error(str(error))
        else:
            self.states.show_error("Could not analyse the market", str(error), on_retry=self.reload)

    def render(self) -> None:
        if not self._loaded_once:
            return
        shown = apply_preset(filter_analyses(self.analyses, self.filter), self.preset)
        keep = self.selected.row.item_id if self.selected is not None else None
        self._restoring = True                     # refilling the table drops its selection
        try:
            self.table.set_rows(shown)
        finally:
            self._restoring = False
        show_30d = has_change(self.analyses, "30d")
        self.col_30d.set_visible(show_30d)
        footer = investment_footer(len(shown), len(self.analyses), dict(PRESETS)[self.preset], self.engine.league,
                                   show_30d)
        self.footer.set_text(footer)
        self.footer.set_tooltip_text(footer if show_30d else f"{footer}\n{THIRTY_DAY_NOTE}.")
        if shown:
            self.states.show_content()
        elif self.analyses:
            self.states.show_empty("No items match the filters", "Loosen a filter or pick another preset.")
        else:
            self.states.show_empty("No market data", "No live or bundled prices for this league.",
                                   action=ui.button("Refresh now", self.hard_refresh, kind="primary"))
        # keep the same item selected across refreshes and filter edits; otherwise open the first row so
        # the detail pane is never an empty half of the window
        visible = self.table.visible_rows
        target = next((a for a in visible if a.row.item_id == keep), None) or (visible[0] if visible else None)
        if target is None or not self.table.select(target):
            self._selected(None)


# --------------------------------------------------------------------------------------- entry

_OVERLAY_PAGE: Callable[[], Any] | None = None


def _consume_pending(page: EconomyOverlayPage) -> None:
    """Apply a scope / search another page asked for (heatmap tile, category button)."""
    scope = HUB.pending.pop("scope", None)
    search = HUB.pending.pop("search", None)
    if scope:
        page.scope = scope
        if scope != SCOPE_INVEST:
            page._list_scope = scope
    page.search_text = search or ""
    page.search.set_text(page.search_text)
    page._sync_scope_widgets()
    page.render()


EconomyOverlayPage.consume_pending = _consume_pending   # type: ignore[attr-defined]


def build(ctx: Any, key: str) -> Gtk.Widget:
    global _OVERLAY_PAGE
    if key == "Economy Overlay":
        page = EconomyOverlayPage(ctx)
        _OVERLAY_PAGE = weakref.ref(page)
        return page
    if key == "PoE2MT.com Economy":
        return SiteEconomyPage(ctx)
    if key == "Heatmap":
        return HeatmapPage(ctx)
    if key == "Investment":
        return InvestmentPage(ctx)
    raise KeyError(key)
