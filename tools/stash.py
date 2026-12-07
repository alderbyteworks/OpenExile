"""Stash family: Inventory Value (ECO-03), Stash Overlay (ECO-04), Item Trade Links (ECO-07),
Custom Trade Links (ECO-08), plus stash base-name search and trade chat templates (AUX-02).

The top half of this module is GTK-free (stores, parsers, valuation, folder maths) and is tested in
``tests/test_stash.py``. The GTK pages below only wire those functions to widgets.

Data honesty (spec "Data and service contracts"): GGG's stash API is PoE1-only, so PoE2 stash
contents come from manual tab snapshots (pasted item copies / typed quantities) and from items the
user registers by copying them. Every page states that coverage is "what you recorded", never the
whole account.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Mapping, Sequence

from core import storage

KEYS = ("Inventory Value", "Stash Overlay", "Item Trade Links", "Custom Trade Links")

COMPONENT = "stash"

# --------------------------------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------------------------------

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS stash_tabs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    league TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS stash_tabs_league ON stash_tabs(league, profile, position);
CREATE TABLE IF NOT EXISTS stash_snapshots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tab_id INTEGER NOT NULL,
    league TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    observed_at REAL NOT NULL,
    method TEXT NOT NULL,
    complete INTEGER NOT NULL,
    lines TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stash_snapshots_tab ON stash_snapshots(tab_id, observed_at);
CREATE TABLE IF NOT EXISTS stash_lines(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tab_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    quantity TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    item_text TEXT NOT NULL DEFAULT '',
    observed_at REAL NOT NULL,
    snapshot_id INTEGER,
    stale INTEGER NOT NULL DEFAULT 0,
    UNIQUE(tab_id, name)
);
CREATE TABLE IF NOT EXISTS stash_value_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    league TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL,
    total TEXT NOT NULL,
    currency TEXT NOT NULL,
    known INTEGER NOT NULL,
    unknown INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS stash_value_history_at ON stash_value_history(league, profile, at);
CREATE TABLE IF NOT EXISTS stash_registered(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    league TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    name TEXT NOT NULL,
    base TEXT NOT NULL DEFAULT '',
    rarity TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    quantity TEXT NOT NULL,
    item_text TEXT NOT NULL DEFAULT '',
    tab TEXT NOT NULL DEFAULT '',
    registered_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(league, fingerprint)
);
CREATE TABLE IF NOT EXISTS stash_transfers(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    registered_id INTEGER NOT NULL,
    league TEXT NOT NULL,
    name TEXT NOT NULL,
    delta TEXT NOT NULL,
    at REAL NOT NULL,
    source TEXT NOT NULL
);
"""

MIGRATIONS = [storage.Migration(1, _SCHEMA_V1, "stash tabs, snapshots, registered items, value history")]


def migrate(db: sqlite3.Connection) -> None:
    storage.migrate(db, COMPONENT, MIGRATIONS)


# --------------------------------------------------------------------------------------------------
# Quantities
# --------------------------------------------------------------------------------------------------

def to_quantity(value: Any) -> Decimal | None:
    """Parse a stack size typed or pasted by a user: ``"4,025"``, ``"1 200"``, ``"2.5"``, ``12``.

    Returns None for junk, negatives, NaN and infinities (missing is not zero)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        number = Decimal(str(value))
    else:
        text = str(value).strip().replace(" ", "").replace(" ", "").replace("_", "")
        if not text:
            return None
        if "," in text and "." in text:
            text = text.replace(",", "")
        elif "," in text:
            text = text.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", text) else text.replace(",", ".")
        try:
            number = Decimal(text)
        except InvalidOperation:
            return None
    if not number.is_finite() or number < 0:
        return None
    return number


def qty_text(value: Decimal | None) -> str:
    """Compact display of a quantity: ``Decimal("8.000")`` -> ``"8"``, ``2.5`` -> ``"2.5"``."""
    if value is None:
        return "—"
    if value == value.to_integral_value():
        return f"{int(value):,}"
    return f"{value.normalize():f}"


# --------------------------------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------------------------------

@dataclass
class StashLine:
    name: str
    quantity: Decimal
    category: str = ""
    item_text: str = ""
    observed_at: float = 0.0
    stale: bool = False
    id: int | None = None
    tab_id: int | None = None


@dataclass
class StashTab:
    id: int
    league: str
    profile: str
    name: str
    category: str = ""
    position: int = 0
    created: float = 0.0
    observed_at: float | None = None      #: newest observation of any of its lines
    last_method: str = ""                 #: acquisition method of the newest snapshot
    last_complete: bool | None = None     #: completeness of the newest snapshot


@dataclass
class StashSnapshot:
    """One observation of a tab (spec record ``StashSnapshot``)."""
    id: int
    tab_id: int
    league: str
    profile: str
    observed_at: float
    method: str                           #: "paste" | "manual" | "registration" | "transfer"
    complete: bool
    lines: list[StashLine] = field(default_factory=list)


@dataclass
class ValuePoint:
    at: float
    total: Decimal
    currency: str
    known: int
    unknown: int


METHODS = ("paste", "manual", "registration", "transfer")


def merge_lines(lines: Iterable[StashLine]) -> list[StashLine]:
    """Combine lines of the same item (several stacks of Chaos Orbs) into one, keeping first-seen order."""
    merged: dict[str, StashLine] = {}
    for line in lines:
        name = " ".join((line.name or "").split())
        if not name or line.quantity is None:
            continue
        key = name.casefold()
        if key in merged:
            merged[key].quantity += line.quantity
            if not merged[key].category and line.category:
                merged[key].category = line.category
        else:
            merged[key] = StashLine(name, Decimal(line.quantity), line.category, line.item_text)
    return list(merged.values())


# --------------------------------------------------------------------------------------------------
# Stash snapshot store (ECO-03)
# --------------------------------------------------------------------------------------------------

class StashStore:
    """Manual stash tab snapshots in the shared user database.

    * ``commit_snapshot(complete=True)`` replaces every line of the tab in one transaction.
    * ``commit_snapshot(complete=False)`` (partial scan) updates the observed lines and keeps the
      other earlier lines visible, flagged ``stale``.
    * ``set_line`` records a single typed quantity without touching the rest of the tab.
    """

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        migrate(db)

    # ---- tabs
    def tabs(self, league: str, profile: str = "") -> list[StashTab]:
        rows = self.db.execute(
            "SELECT t.id, t.league, t.profile, t.name, t.category, t.position, t.created,"
            " (SELECT MAX(observed_at) FROM stash_lines l WHERE l.tab_id = t.id),"
            " (SELECT method FROM stash_snapshots s WHERE s.tab_id = t.id ORDER BY observed_at DESC, id DESC LIMIT 1),"
            " (SELECT complete FROM stash_snapshots s WHERE s.tab_id = t.id ORDER BY observed_at DESC, id DESC LIMIT 1)"
            " FROM stash_tabs t WHERE t.league = ? AND t.profile = ? ORDER BY t.position, t.id",
            (league, profile)).fetchall()
        return [StashTab(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8] or "",
                         None if r[9] is None else bool(r[9])) for r in rows]

    def tab(self, tab_id: int) -> StashTab | None:
        row = self.db.execute("SELECT league, profile FROM stash_tabs WHERE id = ?", (tab_id,)).fetchone()
        if not row:
            return None
        return next((t for t in self.tabs(row[0], row[1]) if t.id == tab_id), None)

    def add_tab(self, league: str, profile: str, name: str, category: str = "") -> StashTab:
        name = " ".join((name or "").split())
        if not name:
            raise ValueError("A tab needs a name")
        if not league:
            raise ValueError("Choose a league first")
        with self.db:
            if self.db.execute("SELECT 1 FROM stash_tabs WHERE league = ? AND profile = ? AND name = ? COLLATE NOCASE",
                               (league, profile, name)).fetchone():
                raise ValueError(f"A tab called “{name}” already exists in {league}")
            position = self.db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM stash_tabs WHERE league = ? AND profile = ?",
                                       (league, profile)).fetchone()[0]
            cur = self.db.execute("INSERT INTO stash_tabs(league, profile, name, category, position, created) VALUES (?,?,?,?,?,?)",
                                  (league, profile, name, category or "", position, time.time()))
        return self.tab(cur.lastrowid)

    def rename_tab(self, tab_id: int, name: str, category: str | None = None) -> StashTab | None:
        name = " ".join((name or "").split())
        if not name:
            raise ValueError("A tab needs a name")
        with self.db:
            if category is None:
                self.db.execute("UPDATE stash_tabs SET name = ? WHERE id = ?", (name, tab_id))
            else:
                self.db.execute("UPDATE stash_tabs SET name = ?, category = ? WHERE id = ?", (name, category, tab_id))
        return self.tab(tab_id)

    def delete_tab(self, tab_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM stash_lines WHERE tab_id = ?", (tab_id,))
            self.db.execute("DELETE FROM stash_snapshots WHERE tab_id = ?", (tab_id,))
            self.db.execute("DELETE FROM stash_tabs WHERE id = ?", (tab_id,))

    # ---- lines
    def lines(self, tab_id: int) -> list[StashLine]:
        rows = self.db.execute("SELECT id, tab_id, name, quantity, category, item_text, observed_at, stale FROM stash_lines"
                               " WHERE tab_id = ? ORDER BY stale, name COLLATE NOCASE", (tab_id,)).fetchall()
        return [StashLine(r[2], to_quantity(r[3]) or Decimal(0), r[4], r[5], r[6], bool(r[7]), r[0], r[1]) for r in rows]

    def all_lines(self, league: str, profile: str = "") -> list[tuple[StashTab, StashLine]]:
        return [(tab, line) for tab in self.tabs(league, profile) for line in self.lines(tab.id)]

    def commit_snapshot(self, tab_id: int, lines: Iterable[StashLine], *, method: str = "paste",
                        complete: bool = True, observed_at: float | None = None) -> StashSnapshot:
        """Record one observation of a tab. A complete snapshot replaces the tab atomically; a partial
        one updates the observed lines and marks every other earlier line stale."""
        if method not in METHODS:
            raise ValueError(f"unknown acquisition method {method!r}")
        tab = self.db.execute("SELECT league, profile FROM stash_tabs WHERE id = ?", (tab_id,)).fetchone()
        if tab is None:
            raise ValueError("That tab no longer exists")
        merged = merge_lines(lines)
        now = time.time() if observed_at is None else float(observed_at)
        payload = json.dumps([{"name": l.name, "quantity": str(l.quantity), "category": l.category} for l in merged],
                             ensure_ascii=False)
        with storage.transaction(self.db):
            cur = self.db.execute("INSERT INTO stash_snapshots(tab_id, league, profile, observed_at, method, complete, lines)"
                                  " VALUES (?,?,?,?,?,?,?)", (tab_id, tab[0], tab[1], now, method, int(complete), payload))
            snapshot_id = cur.lastrowid
            if complete:
                self.db.execute("DELETE FROM stash_lines WHERE tab_id = ?", (tab_id,))
            else:
                self.db.execute("UPDATE stash_lines SET stale = 1 WHERE tab_id = ?", (tab_id,))
            for line in merged:
                self.db.execute(
                    "INSERT INTO stash_lines(tab_id, name, quantity, category, item_text, observed_at, snapshot_id, stale)"
                    " VALUES (?,?,?,?,?,?,?,0) ON CONFLICT(tab_id, name) DO UPDATE SET quantity = excluded.quantity,"
                    " category = CASE WHEN excluded.category != '' THEN excluded.category ELSE stash_lines.category END,"
                    " item_text = excluded.item_text, observed_at = excluded.observed_at,"
                    " snapshot_id = excluded.snapshot_id, stale = 0",
                    (tab_id, line.name, str(line.quantity), line.category or "", line.item_text or "", now, snapshot_id))
        return StashSnapshot(snapshot_id, tab_id, tab[0], tab[1], now, method, complete, merged)

    def set_line(self, tab_id: int, name: str, quantity: Any, category: str = "", *, method: str = "manual") -> StashLine:
        """Typed quantity for one item: an observation of that line only (other lines untouched)."""
        name = " ".join((name or "").split())
        qty = to_quantity(quantity)
        if not name:
            raise ValueError("Enter an item name")
        if qty is None:
            raise ValueError("Enter a quantity of 0 or more")
        tab = self.db.execute("SELECT league, profile FROM stash_tabs WHERE id = ?", (tab_id,)).fetchone()
        if tab is None:
            raise ValueError("That tab no longer exists")
        now = time.time()
        line = StashLine(name, qty, category)
        payload = json.dumps([{"name": name, "quantity": str(qty), "category": category}], ensure_ascii=False)
        with storage.transaction(self.db):
            snapshot_id = self.db.execute(
                "INSERT INTO stash_snapshots(tab_id, league, profile, observed_at, method, complete, lines) VALUES (?,?,?,?,?,0,?)",
                (tab_id, tab[0], tab[1], now, method, payload)).lastrowid
            self.db.execute(
                "INSERT INTO stash_lines(tab_id, name, quantity, category, item_text, observed_at, snapshot_id, stale)"
                " VALUES (?,?,?,?,'',?,?,0) ON CONFLICT(tab_id, name) DO UPDATE SET quantity = excluded.quantity,"
                " category = CASE WHEN excluded.category != '' THEN excluded.category ELSE stash_lines.category END,"
                " observed_at = excluded.observed_at, snapshot_id = excluded.snapshot_id, stale = 0",
                (tab_id, name, str(qty), category or "", now, snapshot_id))
        row = self.db.execute("SELECT id FROM stash_lines WHERE tab_id = ? AND name = ?", (tab_id, name)).fetchone()
        line.id, line.tab_id, line.observed_at = row[0], tab_id, now
        return line

    def remove_line(self, line_id: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM stash_lines WHERE id = ?", (line_id,)).rowcount > 0

    def snapshots(self, tab_id: int, limit: int = 20) -> list[StashSnapshot]:
        rows = self.db.execute("SELECT id, tab_id, league, profile, observed_at, method, complete, lines FROM stash_snapshots"
                               " WHERE tab_id = ? ORDER BY observed_at DESC, id DESC LIMIT ?", (tab_id, limit)).fetchall()
        out = []
        for r in rows:
            try:
                raw = json.loads(r[7])
            except ValueError:
                raw = []
            lines = [StashLine(str(x.get("name", "")), to_quantity(x.get("quantity")) or Decimal(0), str(x.get("category") or ""))
                     for x in raw if isinstance(x, dict)]
            out.append(StashSnapshot(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6]), lines))
        return out

    # ---- value history
    def record_value(self, league: str, profile: str, total: Decimal, currency: str, known: int, unknown: int,
                     at: float | None = None) -> ValuePoint:
        at = time.time() if at is None else float(at)
        with self.db:
            self.db.execute("INSERT INTO stash_value_history(league, profile, at, total, currency, known, unknown)"
                            " VALUES (?,?,?,?,?,?,?)", (league, profile, at, str(total), currency, known, unknown))
        return ValuePoint(at, Decimal(total), currency, known, unknown)

    def value_history(self, league: str, profile: str = "", currency: str = "divine", limit: int = 500) -> list[ValuePoint]:
        rows = self.db.execute("SELECT at, total, currency, known, unknown FROM stash_value_history"
                               " WHERE league = ? AND profile = ? AND currency = ? ORDER BY at DESC LIMIT ?",
                               (league, profile, currency, limit)).fetchall()
        points = [ValuePoint(r[0], to_quantity(r[1]) or Decimal(0), r[2], r[3], r[4]) for r in rows]
        return list(reversed(points))

    def clear_history(self, league: str, profile: str = "") -> int:
        with self.db:
            return self.db.execute("DELETE FROM stash_value_history WHERE league = ? AND profile = ?",
                                   (league, profile)).rowcount


def should_record(last: ValuePoint | None, total: Decimal, unknown: int, now: float | None = None, *,
                  min_interval: float = 3600, min_change: float = 0.005) -> bool:
    """Record a history point when nothing is recorded yet, the unknown count changed, the total moved
    by more than ``min_change`` (relative), or ``min_interval`` passed since the last point."""
    now = time.time() if now is None else now
    if last is None:
        return True
    if last.unknown != unknown:
        return True
    if now - last.at >= min_interval:
        return True
    base = abs(last.total)
    if base == 0:
        return total != 0
    return abs(total - last.total) / base > Decimal(str(min_change))


def history_change(points: Sequence[ValuePoint], hours: float = 24, now: float | None = None) -> tuple[Decimal, float] | None:
    """Change of the newest point against the point nearest to ``now - hours`` (at least half the window
    old). Returns ``(absolute change, percent)`` or None when there is no suitable reference."""
    if len(points) < 2:
        return None
    now = time.time() if now is None else now
    newest = points[-1]
    target = now - hours * 3600
    candidates = [p for p in points[:-1] if newest.at - p.at >= hours * 1800]
    if not candidates:
        return None
    ref = min(candidates, key=lambda p: abs(p.at - target))
    diff = newest.total - ref.total
    if ref.total == 0:
        return diff, None  # type: ignore[return-value]
    return diff, float(diff / ref.total * 100)


# --------------------------------------------------------------------------------------------------
# Pasted text -> lines
# --------------------------------------------------------------------------------------------------

_HEADER_RE = re.compile(r"^\s*(Item Class|Rarity)\s*:", re.I)
_QTY_FIRST_RE = re.compile(r"^\s*(?P<q>\d[\d,.  ]*?)\s*(?:[x×]\s*|\s+)(?P<n>[^\d\s].*?)\s*$", re.I)
_QTY_LAST_RE = re.compile(r"^\s*(?P<n>.*?[^\d\s])\s*(?:[x×:=\t,;]\s*|\s+)(?P<q>\d[\d,.]*)\s*$", re.I)

CATEGORY_TITLES = {
    "currency": "Currency", "fragment": "Fragments", "socketable": "Socketables", "gem": "Gems",
    "waystone": "Waystones", "tablet": "Tablets", "relic": "Relics", "jewel": "Jewels", "flask": "Flasks",
    "charm": "Charms", "weapon": "Gear", "armour": "Gear", "accessory": "Gear", "offhand": "Gear",
    "logbook": "Expedition", "trial": "Fragments",
}


def split_item_blocks(text: str) -> list[tuple[str, str]]:
    """Split pasted text into ``("item", block)`` game item copies and ``("line", text)`` free lines.

    An item copy starts at ``Item Class:`` (or a ``Rarity:`` line not preceded by one) and runs to the
    next header or a blank line (the game never writes blank lines inside a copy)."""
    out: list[tuple[str, str]] = []
    block: list[str] | None = None
    lines = (text or "").replace("﻿", "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for raw in lines:
        line = raw.rstrip()
        is_class = bool(re.match(r"^\s*Item Class\s*:", line, re.I))
        is_rarity = bool(re.match(r"^\s*Rarity\s*:", line, re.I))
        starts = is_class or (is_rarity and not (block and len(block) == 1 and re.match(r"^\s*Item Class\s*:", block[0], re.I)))
        if starts:
            if block:
                out.append(("item", "\n".join(block)))
            block = [line]
            continue
        if block is not None:
            if not line.strip():
                out.append(("item", "\n".join(block)))
                block = None
            else:
                block.append(line)
            continue
        if line.strip():
            out.append(("line", line.strip()))
    if block:
        out.append(("item", "\n".join(block)))
    return out


def item_line_name(item: Any) -> str:
    """Name used to price / show a copied item: unique and currency names, gem names, else the base."""
    rarity = getattr(item, "rarity", "") or ""
    name, base = getattr(item, "name", None), getattr(item, "base_type", None)
    if rarity == "Rare" and name and base:
        return f"{name} {base}"
    return name or base or "Unknown item"


def line_from_item(item: Any) -> StashLine:
    qty = getattr(item, "stack_size", None)
    category = CATEGORY_TITLES.get(getattr(item, "category", None) or "", "")
    return StashLine(item_line_name(item), Decimal(qty if qty else 1), category, getattr(item, "raw", "") or "")


def parse_free_line(text: str) -> StashLine | None:
    """``"Divine Orb x8"``, ``"8 Divine Orb"``, ``"Exalted Orb: 4,025"``, ``"Divine Orb\\t8"``, or a bare
    name (quantity 1). None for lines that are only numbers / punctuation."""
    text = " ".join(text.replace("\t", " \t ").split(" ")).strip()
    if not text or not re.search(r"[^\W\d_]", text):
        return None
    for pattern in (_QTY_LAST_RE, _QTY_FIRST_RE):
        match = pattern.match(text)
        if match:
            qty = to_quantity(match.group("q"))
            name = " ".join(match.group("n").strip(" \t-–:,;").split())
            if qty is not None and name:
                return StashLine(name, qty)
    return StashLine(" ".join(text.split()), Decimal(1))


def parse_stash_text(text: str) -> tuple[list[StashLine], list[str]]:
    """Turn pasted text (item copies and/or "name quantity" lines) into stash lines.

    Returns ``(lines, problems)``; duplicates are NOT merged here (the preview shows what was read)."""
    from core.item import try_parse_item
    lines: list[StashLine] = []
    problems: list[str] = []
    for kind, chunk in split_item_blocks(text):
        if kind == "item":
            item = try_parse_item(chunk)
            if item is None:
                problems.append(f"Could not read an item copy starting “{chunk.splitlines()[0][:40]}”")
                continue
            lines.append(line_from_item(item))
        else:
            if set(chunk) <= set("-– "):
                continue
            line = parse_free_line(chunk)
            if line is None:
                problems.append(f"Skipped “{chunk[:40]}”")
            else:
                lines.append(line)
    return lines, problems


# --------------------------------------------------------------------------------------------------
# Valuation
# --------------------------------------------------------------------------------------------------

@dataclass
class ValueInput:
    """One line to value: a stash tab line or a registered item."""
    group: str                 #: tab name / "Registered"
    name: str
    quantity: Decimal
    category: str = ""
    stale: bool = False
    observed_at: float | None = None
    group_id: int | None = None
    line_id: int | None = None


@dataclass
class ValuedLine:
    input: ValueInput
    known: bool
    unit: Decimal | None = None
    total: Decimal | None = None
    category: str = "Other"
    quote_stale: bool = False
    source: str = ""
    reason: str = ""
    kind: str = ""

    # shortcuts for tables
    name = property(lambda self: self.input.name)
    group = property(lambda self: self.input.group)
    quantity = property(lambda self: self.input.quantity)
    stale = property(lambda self: self.input.stale)


@dataclass
class InventoryValue:
    currency: str
    lines: list[ValuedLine]
    total: Decimal
    known_count: int
    unknown_count: int
    stale_count: int
    as_of: float | None
    by_group: dict[str, Decimal]
    by_category: dict[str, Decimal]
    priced: bool = True                  #: False when no pricer was available at all

    @property
    def unknown_names(self) -> list[str]:
        return [line.name for line in self.lines if not line.known]

    @property
    def complete(self) -> bool:
        return self.unknown_count == 0


def category_label(category_id: str | None) -> str:
    if not category_id:
        return ""
    try:
        from core import economy
        for cat in economy.CATEGORIES:
            if cat.id == category_id:
                return cat.label
    except Exception:  # pragma: no cover - economy optional at import
        pass
    return category_id.replace("-", " ").title()


def value_inventory(entries: Sequence[ValueInput], pricer: Any, currency: str = "divine") -> InventoryValue:
    """Value every entry at one common market snapshot (``pricer.value_stack``).

    ``V = sum(quantity_i * price_i)`` over KNOWN lines; unknown lines are counted, never added as zero.
    ``pricer`` is the economy engine or anything with ``value_stack(lines, currency)`` returning an
    object with ``lines`` of ``Valuation``-like rows (``known``, ``unit_price``, ``total``, ``quote``,
    ``reason``). ``pricer=None`` gives an all-unknown result with ``priced=False``."""
    valued: list[ValuedLine] = []
    stack_lines: Sequence[Any] = ()
    if pricer is not None and entries:
        stack = pricer.value_stack([(e.name, e.quantity) for e in entries], currency)
        stack_lines = list(getattr(stack, "lines", ()) or ())
    for index, entry in enumerate(entries):
        v = stack_lines[index] if index < len(stack_lines) else None
        quote = getattr(v, "quote", None) if v is not None else None
        known = bool(v is not None and getattr(v, "known", False) and getattr(v, "total", None) is not None)
        category = (category_label(getattr(quote, "category", None)) if quote is not None else "") \
            or entry.category or "Other"
        valued.append(ValuedLine(
            entry, known,
            unit=getattr(v, "unit_price", None) if known else None,
            total=Decimal(v.total) if known else None,
            category=category,
            quote_stale=bool(quote is not None and getattr(quote, "stale", False)),
            source=getattr(quote, "source_label", "") if quote is not None else "",
            reason="" if known else (getattr(v, "reason", "") if v is not None else "not priced") or "no quote",
            kind=getattr(quote, "kind", "") if quote is not None else ""))
    total = sum((line.total for line in valued if line.known), Decimal(0))
    by_group: dict[str, Decimal] = {}
    by_category: dict[str, Decimal] = {}
    for line in valued:
        by_group.setdefault(line.group, Decimal(0))
        if line.known:
            by_group[line.group] += line.total
            by_category[line.category] = by_category.get(line.category, Decimal(0)) + line.total
    by_category = dict(sorted(by_category.items(), key=lambda kv: (-kv[1], kv[0])))
    stamps = [getattr(getattr(stack_lines[i], "quote", None), "timestamp", None)
              for i, line in enumerate(valued) if line.known and i < len(stack_lines)]
    stamps = [s for s in stamps if s]
    return InventoryValue(currency, valued, total, sum(1 for l in valued if l.known),
                          sum(1 for l in valued if not l.known), sum(1 for l in valued if l.input.stale),
                          min(stamps) if stamps else None, by_group, by_category, priced=pricer is not None)


def entries_from_tabs(rows: Iterable[tuple[StashTab, StashLine]]) -> list[ValueInput]:
    return [ValueInput(tab.name, line.name, line.quantity, line.category or tab.category, line.stale, line.observed_at,
                       tab.id, line.id) for tab, line in rows]


def convert_total(total: Decimal | None, pricer: Any, currencies: Sequence[str] = ("divine", "chaos", "exalted"),
                  base: str = "divine") -> dict[str, Decimal | None]:
    """The same amount in several currencies via ``pricer.convert`` (None where no rate is known)."""
    out: dict[str, Decimal | None] = {}
    for cur in currencies:
        if total is None:
            out[cur] = None
        elif cur == base:
            out[cur] = total
        else:
            try:
                out[cur] = pricer.convert(total, base, cur) if pricer is not None else None
            except Exception:
                out[cur] = None
    return out


def donut_slices(by_category: Mapping[str, Decimal], max_slices: int = 6) -> list[tuple[str, float]]:
    """Largest ``max_slices - 1`` categories plus one "Other" slice for the rest (positive values only)."""
    items = [(k, float(v)) for k, v in by_category.items() if v and float(v) > 0]
    items.sort(key=lambda kv: -kv[1])
    if len(items) <= max_slices:
        return items
    head, tail = items[:max_slices - 1], items[max_slices - 1:]
    rest = sum(v for _, v in tail)
    merged: dict[str, float] = dict(head)
    merged["Other"] = merged.get("Other", 0.0) + rest
    return sorted(merged.items(), key=lambda kv: -kv[1])


# --------------------------------------------------------------------------------------------------
# Registered items (ECO-04 Stash Overlay)
# --------------------------------------------------------------------------------------------------

@dataclass
class RegisteredItem:
    id: int
    league: str
    fingerprint: str
    name: str
    base: str
    rarity: str
    category: str
    quantity: Decimal
    item_text: str
    tab: str
    registered_at: float
    updated_at: float

    def age(self, now: float | None = None) -> float:
        return max(0.0, (time.time() if now is None else now) - self.updated_at)

    def is_stale(self, max_age_hours: float, now: float | None = None) -> bool:
        return max_age_hours > 0 and self.age(now) > max_age_hours * 3600


def is_stackable(item: Any) -> bool:
    return getattr(item, "stack_size", None) is not None or getattr(item, "rarity", "") == "Currency"


def item_fingerprint(item: Any) -> str:
    """Identity of a copied item for registration. Stackables are identified by name (the newest copy
    sets the stack size); other items by rarity, names, item level, modifiers and flags."""
    if is_stackable(item):
        key = "stack|" + item_line_name(item).casefold()
    else:
        mods = "\n".join(getattr(m, "text", str(m)) for m in (getattr(item, "modifiers", None) or []))
        flags = getattr(item, "flags", None)
        active = ",".join(flags.active()) if flags is not None and hasattr(flags, "active") else ""
        key = "|".join(str(x) for x in ("item", getattr(item, "rarity", ""), getattr(item, "name", ""),
                                         getattr(item, "base_type", ""), getattr(item, "item_level", ""),
                                         getattr(item, "quality", ""), mods, active))
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]


class RegistrationStore:
    """Items registered from Ctrl+C copies, per league (they survive restarts and league switches)."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        migrate(db)

    _COLS = "id, league, fingerprint, name, base, rarity, category, quantity, item_text, tab, registered_at, updated_at"

    @staticmethod
    def _row(r: Sequence[Any]) -> RegisteredItem:
        return RegisteredItem(r[0], r[1], r[2], r[3], r[4], r[5], r[6], to_quantity(r[7]) or Decimal(0), r[8], r[9],
                              r[10], r[11])

    def register(self, league: str, item: Any, *, now: float | None = None, tab: str = "") -> tuple[RegisteredItem, bool]:
        """Register (or refresh) a copied item. Returns ``(item, created)``."""
        if not league:
            raise ValueError("Choose a league first")
        now = time.time() if now is None else now
        fp = item_fingerprint(item)
        qty = Decimal(getattr(item, "stack_size", None) or 1)
        category = CATEGORY_TITLES.get(getattr(item, "category", None) or "", "")
        existing = self.db.execute("SELECT id FROM stash_registered WHERE league = ? AND fingerprint = ?",
                                   (league, fp)).fetchone()
        with self.db:
            if existing:
                self.db.execute("UPDATE stash_registered SET quantity = ?, item_text = ?, updated_at = ?,"
                                " tab = CASE WHEN ? != '' THEN ? ELSE tab END WHERE id = ?",
                                (str(qty), getattr(item, "raw", "") or "", now, tab, tab, existing[0]))
                reg_id = existing[0]
            else:
                reg_id = self.db.execute(
                    "INSERT INTO stash_registered(league, fingerprint, name, base, rarity, category, quantity, item_text, tab,"
                    " registered_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (league, fp, item_line_name(item), getattr(item, "base_type", "") or "", getattr(item, "rarity", "") or "",
                     category, str(qty), getattr(item, "raw", "") or "", tab, now, now)).lastrowid
        return self.get(reg_id), not existing

    def get(self, reg_id: int) -> RegisteredItem | None:
        row = self.db.execute(f"SELECT {self._COLS} FROM stash_registered WHERE id = ?", (reg_id,)).fetchone()
        return self._row(row) if row else None

    def list(self, league: str) -> list[RegisteredItem]:
        rows = self.db.execute(f"SELECT {self._COLS} FROM stash_registered WHERE league = ? ORDER BY updated_at DESC, id DESC",
                               (league,)).fetchall()
        return [self._row(r) for r in rows]

    def remove(self, reg_id: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM stash_registered WHERE id = ?", (reg_id,)).rowcount > 0

    def reset(self, league: str) -> int:
        """"Reset registered economy": forget every registered item of the league."""
        with self.db:
            self.db.execute("DELETE FROM stash_transfers WHERE league = ?", (league,))
            return self.db.execute("DELETE FROM stash_registered WHERE league = ?", (league,)).rowcount

    def set_quantity(self, reg_id: int, quantity: Any) -> RegisteredItem | None:
        qty = to_quantity(quantity)
        if qty is None:
            raise ValueError("Enter a quantity of 0 or more")
        with self.db:
            self.db.execute("UPDATE stash_registered SET quantity = ?, updated_at = ? WHERE id = ?",
                            (str(qty), time.time(), reg_id))
        return self.get(reg_id)

    def set_tab(self, reg_id: int, tab: str) -> RegisteredItem | None:
        with self.db:
            self.db.execute("UPDATE stash_registered SET tab = ? WHERE id = ?", ((tab or "").strip(), reg_id))
        return self.get(reg_id)

    def record_transfer(self, reg_id: int, delta: Any, *, source: str = "manual") -> RegisteredItem | None:
        """Apply an observed move (negative = taken out of the stash). Quantity never goes below zero.

        ``source="ctrl-click"`` is what the input-observer seam will pass once Ctrl+Left-click
        observation exists on Linux; ``"manual"`` is the button on the page."""
        try:
            change = Decimal(str(delta))
        except InvalidOperation:
            raise ValueError("Enter a number") from None
        if not change.is_finite():
            raise ValueError("Enter a number")
        current = self.get(reg_id)
        if current is None:
            return None
        new_qty = max(Decimal(0), current.quantity + change)
        now = time.time()
        with self.db:
            self.db.execute("UPDATE stash_registered SET quantity = ?, updated_at = ? WHERE id = ?", (str(new_qty), now, reg_id))
            self.db.execute("INSERT INTO stash_transfers(registered_id, league, name, delta, at, source) VALUES (?,?,?,?,?,?)",
                            (reg_id, current.league, current.name, str(new_qty - current.quantity), now, source))
        return self.get(reg_id)

    def transfers(self, league: str, limit: int = 20) -> list[dict]:
        rows = self.db.execute("SELECT name, delta, at, source FROM stash_transfers WHERE league = ? ORDER BY at DESC, id DESC"
                               " LIMIT ?", (league, limit)).fetchall()
        return [{"name": r[0], "delta": to_quantity(r[1].lstrip("-")) * (-1 if r[1].startswith("-") else 1),
                 "at": r[2], "source": r[3]} for r in rows]


def entries_from_registered(items: Iterable[RegisteredItem], stale_hours: float, now: float | None = None) -> list[ValueInput]:
    return [ValueInput(it.tab or "Registered", it.name, it.quantity, it.category, it.is_stale(stale_hours, now),
                       it.updated_at, None, it.id) for it in items]


# --------------------------------------------------------------------------------------------------
# Stash Overlay preferences (mutually exclusive capture modes, as on Windows)
# --------------------------------------------------------------------------------------------------

PREF_DEFAULTS = {
    "profile": "Local",
    "register_on_copy": False,
    "track_transfers": False,
    "show_total_arrow": True,
    "ctrl_f_macro": False,
    "quick_preview": True,
    "stale_hours": 24,
    "view_mode": "full",
    "templates": {},
    "thanks_enabled": True,
    "character": "",
    "link_folders": [],
}


def apply_capture_toggle(prefs: Mapping[str, Any], key: str, value: bool) -> dict[str, Any]:
    """Quick Price Preview and Ctrl+C registration are mutually exclusive: turning one on turns the
    other off. Returns the changed keys only."""
    changes: dict[str, Any] = {key: bool(value)}
    if value and key == "register_on_copy":
        changes["quick_preview"] = False
    elif value and key == "quick_preview":
        changes["register_on_copy"] = False
    return {k: v for k, v in changes.items() if prefs.get(k) != v}


def capture_mode(prefs: Mapping[str, Any]) -> str:
    """``"register"`` | ``"preview"`` | ``"off"`` — what a Ctrl+C copy does."""
    if prefs.get("register_on_copy"):
        return "register"
    if prefs.get("quick_preview"):
        return "preview"
    return "off"


# --------------------------------------------------------------------------------------------------
# AUX-02: stash base-name search and trade chat messages
# --------------------------------------------------------------------------------------------------

STASH_SEARCH_MAX = 50
_QUALITY_PREFIX_RE = re.compile(r"^(?:Superior|Exceptional)\s+", re.I)


def stash_search_term(item: Any, base_names: Sequence[str] = ()) -> str | None:
    """Text for the in-game stash search that highlights items of the same base: the base type in quotes
    (exact match), e.g. ``"Gemini Crossbow"``. Magic items from plain Ctrl+C are resolved against
    ``base_names`` when given. None when the item has no usable base."""
    base = getattr(item, "base_type", None) or getattr(item, "name", None)
    if getattr(item, "rarity", "") == "Magic" and not getattr(item, "base_type_resolved", True) and base_names:
        try:
            resolved = item.resolve_base_type(list(base_names))
        except Exception:
            resolved = None
        if resolved:
            base = resolved
    if not base:
        return None
    base = _QUALITY_PREFIX_RE.sub("", " ".join(str(base).split()))
    base = re.sub(r"\s*\((?:Tier|Level)\s*\d+\)\s*$", "", base)
    term = f'"{base}"'
    return term if len(term) <= STASH_SEARCH_MAX else base[:STASH_SEARCH_MAX]


MESSAGE_KEYS = ("thanks", "wait", "sold", "invite", "hideout", "kick")
MESSAGE_LABELS = {"thanks": "Thank you", "wait": "One moment", "sold": "Already sold", "invite": "Party invite",
                  "hideout": "Visit hideout", "kick": "Kick from party"}


def effective_templates(overrides: Mapping[str, Any] | None) -> dict[str, str]:
    from core import trade
    out = {key: trade.DEFAULT_TEMPLATES.get(key, "") for key in MESSAGE_KEYS}
    for key, value in (overrides or {}).items():
        if key in out and isinstance(value, str) and value.strip():
            out[key] = value
    return out


def render_message(key: str, templates: Mapping[str, str], character: str = "", **fields: Any) -> str:
    """Fill a chat template; with no character name a leading ``@`` whisper target is dropped so the
    text still reads well in local / party chat."""
    from core import trade
    character = (character or "").strip().lstrip("@")
    text = trade.render_template(templates.get(key) or "", character=character or None, **fields)
    if not character:
        text = re.sub(r"^@\s+", "", text)
        text = re.sub(r"^/(invite|kick|hideout)\s*$", r"/\1", text)
    return text


# --------------------------------------------------------------------------------------------------
# ECO-07 / ECO-08: trade links and nested folders
# --------------------------------------------------------------------------------------------------

ITEM_LINK_FOLDER = "Item Trade Links"
ALL_FOLDERS = "\x00all"


def normalize_folder(path: Any) -> str:
    """``" Builds / Ranger/ "`` -> ``"Builds/Ranger"``; ``""`` is the top level."""
    parts = [" ".join(p.split()) for p in str(path or "").replace("\\", "/").split("/")]
    return "/".join(p for p in parts if p)


def folder_name(path: str) -> str:
    return path.rsplit("/", 1)[-1] if path else "Unfiled"


def folder_parent(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def in_folder(folder: str, root: str, recursive: bool = True) -> bool:
    if root == ALL_FOLDERS:
        return True
    if folder == root:
        return True
    return recursive and bool(root) and folder.startswith(root + "/")


def folder_tree(paths: Iterable[str]) -> list[tuple[str, str, int]]:
    """Every folder (implicit parents included) as ``(path, name, depth)``, parents before children,
    siblings sorted case-insensitively. The top level ``""`` is not listed."""
    found: set[str] = set()
    for raw in paths:
        path = normalize_folder(raw)
        parts = path.split("/") if path else []
        for i in range(1, len(parts) + 1):
            found.add("/".join(parts[:i]))
    ordered = sorted(found, key=lambda p: [s.casefold() for s in p.split("/")])
    return [(p, folder_name(p), p.count("/")) for p in ordered]


def rename_folder_tree(saved: Any, old: str, new: str) -> int:
    """Rename/move a folder with all its sub-folders in a ``core.trade.SavedSearches``. Returns rows moved."""
    old, new = normalize_folder(old), normalize_folder(new)
    if not old:
        raise ValueError("The top level cannot be renamed")
    if not new:
        raise ValueError("Enter a folder name")
    if new == old:
        return 0
    if new.startswith(old + "/"):
        raise ValueError("A folder cannot be moved into itself")
    moved = 0
    for folder in saved.folders():
        if folder == old or folder.startswith(old + "/"):
            moved += saved.rename_folder(folder, new + folder[len(old):])
    return moved


def rename_folder_list(folders: Iterable[str], old: str, new: str) -> list[str]:
    """Same rename applied to the stored list of (possibly empty) folders."""
    out = []
    for f in folders:
        f = normalize_folder(f)
        if f == old or f.startswith(old + "/"):
            f = new + f[len(old):]
        if f and f not in out:
            out.append(f)
    return out


def reorder_ids(ids: Sequence[int], moved: int, target: int, after: bool = False) -> list[int]:
    """Move ``moved`` next to ``target`` (before it, or after it with ``after=True``)."""
    order = [i for i in ids if i != moved]
    if moved not in ids or target not in order:
        return list(ids)
    index = order.index(target) + (1 if after else 0)
    order.insert(index, moved)
    return order


def item_link_name(item: Any) -> str:
    """Saved-link name for a copied item: ``"Storm Core Gemini Crossbow"``, ``"Divine Orb"``."""
    name = item_line_name(item)
    tier = getattr(item, "waystone_tier", None)
    if tier and "Tier" not in name:
        name = f"{name} (Tier {tier})"
    return name


def link_kind_label(kind: str) -> str:
    return {"search": "Trade search", "exchange": "Bulk exchange", "link": "Web link"}.get(kind, kind or "Link")


# ==================================================================================================
# GTK pages
# ==================================================================================================

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from core import ui  # noqa: E402

UNIT = "div"


def _prefs():
    return storage.get_settings().namespace("stash", PREF_DEFAULTS)


def _fmt_div(value: Any, decimals: int | None = 2) -> str:
    if value is None:
        return ui.DASH
    return ui.format_currency(float(value), UNIT, decimals=decimals)


def _text_area(placeholder: str = "", height: int = 160, monospace: bool = True) -> tuple[Gtk.Widget, Gtk.TextView]:
    view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=monospace)
    view.set_top_margin(8)
    view.set_bottom_margin(8)
    view.set_left_margin(10)
    view.set_right_margin(10)
    if placeholder:
        view.set_tooltip_text(placeholder)
    frame = ui.scrolled(view, css="mt-textframe", min_height=height)
    frame.set_vexpand(True)
    return frame, view


def _buffer_text(view: Gtk.TextView) -> str:
    buf = view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)


def _set_buffer(view: Gtk.TextView, text: str) -> None:
    view.get_buffer().set_text(text or "")


def _window_of(widget: Gtk.Widget) -> Gtk.Window | None:
    root = widget.get_root() if widget is not None else None
    return root if isinstance(root, Gtk.Window) else None


def form_dialog(parent: Gtk.Widget, title: str, body: Gtk.Widget, on_submit: Callable[[], Any], *,
                submit_label: str = "Save", subtitle: str | None = None, width: int = 440,
                destructive: bool = False) -> Gtk.Window:
    """Modal form in the app's dialog style. ``on_submit`` may raise ``ValueError`` to show the message
    inline and keep the dialog open; returning ``False`` also keeps it open."""
    dialog = Gtk.Window(modal=True, resizable=False, decorated=False, title=title)
    dialog.add_css_class("mt-dialog")
    root = _window_of(parent)
    if root is not None:
        dialog.set_transient_for(root)
        dialog.set_destroy_with_parent(True)
        if root.get_application() is not None:
            dialog.set_application(root.get_application())
    content = ui.vbox(12, margin=22)
    content.set_size_request(width, -1)
    content.append(ui.label(title, "mt-dialog-title", wrap=True))
    if subtitle:
        content.append(ui.label(subtitle, "mt-dialog-body", wrap=True, max_chars=64))
    content.append(body)
    error = ui.label("", "mt-down", wrap=True)
    error.set_visible(False)
    content.append(error)
    buttons = ui.hbox(8)
    buttons.set_halign(Gtk.Align.END)
    buttons.set_margin_top(6)

    def submit() -> None:
        try:
            result = on_submit()
        except ValueError as exc:
            error.set_text(str(exc))
            error.set_visible(True)
            return
        if result is not False:
            dialog.close()

    cancel = ui.button("Cancel", dialog.close)
    ok = ui.button(submit_label, submit, kind="danger" if destructive else "primary")
    buttons.append(cancel)
    buttons.append(ok)
    content.append(buttons)
    dialog.set_child(content)
    dialog.submit_button, dialog.cancel_button, dialog.error_label = ok, cancel, error  # type: ignore[attr-defined]
    keys = Gtk.EventControllerKey()

    def pressed(_c: Any, keyval: int, *_rest: Any) -> bool:
        if keyval == Gdk.KEY_Escape:
            dialog.close()
            return True
        return False

    keys.connect("key-pressed", pressed)
    dialog.add_controller(keys)
    dialog.present()
    return dialog


def _entry(text: str = "", placeholder: str = "", width: int = 260) -> Gtk.Entry:
    entry = Gtk.Entry(text=text or "", placeholder_text=placeholder)
    entry.set_size_request(width, -1)
    entry.set_hexpand(True)
    return entry


def _field(title: str, widget: Gtk.Widget, hint: str | None = None) -> Gtk.Box:
    box = ui.vbox(4)
    box.append(ui.label(title, "mt-caption"))
    box.append(widget)
    if hint:
        box.append(ui.label(hint, "mt-dim", wrap=True))
    return box


def open_in_browser(widget: Gtk.Widget, url: str) -> None:
    """Open ``url`` with the desktop's default browser; on failure the link is copied instead."""
    def failed(message: str) -> None:
        ui.copy_text(widget, url)
        ui.toast(widget, f"Could not open a browser ({message}). The link was copied instead.", "warning", timeout=5)

    launcher_cls = getattr(Gtk, "UriLauncher", None)
    if launcher_cls is not None:
        launcher = launcher_cls.new(url)

        def done(source: Any, result: Any, *_: Any) -> None:
            try:
                source.launch_finish(result)
                ui.toast(widget, "Opened in your browser", "success")
            except GLib.Error as exc:
                failed(exc.message)

        try:
            launcher.launch(_window_of(widget), None, done)
            return
        except Exception as exc:  # noqa: BLE001
            failed(str(exc))
            return
    try:
        Gio.AppInfo.launch_default_for_uri(url, None)
    except GLib.Error as exc:
        failed(exc.message)


def _economy_banner_state(status: Any) -> tuple[str, Any]:
    state = getattr(status, "state", "empty")
    source = {"live": "live", "stale": "cache", "bundled": "bundled"}.get(state, "manual")
    return source, getattr(status, "updated_at", None)


def _coverage_note(text: str) -> Gtk.Widget:
    note = ui.label(text, "mt-dim", wrap=True)
    note.set_margin_top(2)
    return note


class Donut(Gtk.DrawingArea):
    """Ring chart of the value breakdown with the total in the middle (as on the Windows page)."""

    def __init__(self, size: int = 210) -> None:
        super().__init__()
        self.set_content_width(size)
        self.set_content_height(size)
        self.set_halign(Gtk.Align.CENTER)
        self.slices: list[tuple[str, float]] = []
        self.center = ("TOTAL", ui.DASH)
        self.set_draw_func(self._draw)

    def set_data(self, slices: list[tuple[str, float]], value_text: str, caption: str = "TOTAL") -> None:
        self.slices, self.center = slices, (caption, value_text)
        self.queue_draw()

    def _draw(self, _area: Any, cr: cairo.Context, width: int, height: int) -> None:
        cx, cy = width / 2, height / 2
        radius = min(width, height) / 2 - 4
        thickness = radius * 0.34
        cr.set_line_width(thickness)
        mid = radius - thickness / 2
        total = sum(v for _, v in self.slices)
        if total <= 0:
            cr.set_source_rgba(*ui.rgba("surface_3", 1))
            cr.arc(cx, cy, mid, 0, 2 * math.pi)
            cr.stroke()
        else:
            angle = -math.pi / 2
            for index, (_name, value) in enumerate(self.slices):
                sweep = 2 * math.pi * value / total
                cr.set_source_rgba(*ui.rgba(ui.series_color(index), 1))
                cr.arc(cx, cy, mid, angle, angle + sweep)
                cr.stroke()
                if len(self.slices) > 1:  # thin gap between slices
                    cr.set_source_rgba(*ui.rgba("bg_deep", 1))
                    cr.set_line_width(2)
                    cr.move_to(cx + (radius - thickness) * math.cos(angle), cy + (radius - thickness) * math.sin(angle))
                    cr.line_to(cx + radius * math.cos(angle), cy + radius * math.sin(angle))
                    cr.stroke()
                    cr.set_line_width(thickness)
                angle += sweep
        caption, value = self.center
        cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(11)
        cr.set_source_rgba(*ui.rgba("muted", 1))
        ext = cr.text_extents(caption)
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy - 10)
        cr.show_text(caption)
        cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        size = 24.0
        cr.set_font_size(size)
        ext = cr.text_extents(value)
        while ext.width > (radius - thickness) * 1.7 and size > 11:
            size -= 1
            cr.set_font_size(size)
            ext = cr.text_extents(value)
        cr.set_source_rgba(*ui.rgba("ivory", 1))
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy + ext.height / 2 + 6)
        cr.show_text(value)


def _legend(slices: list[tuple[str, float]], total: float) -> Gtk.Widget:
    grid = Gtk.Grid(column_spacing=10, row_spacing=6)
    grid.set_valign(Gtk.Align.CENTER)
    for row, (name, value) in enumerate(slices):
        color = ui.series_color(row)
        dot = ui.label(f'<span foreground="{color}">●</span>', markup=True)
        grid.attach(dot, 0, row, 1, 1)
        grid.attach(ui.label(name, ellipsize=True, max_chars=22, hexpand=True), 1, row, 1, 1)
        grid.attach(ui.label(_fmt_div(value), "mt-numeric mt-strong", xalign=1.0), 2, row, 1, 1)
        share = value / total * 100 if total else None
        grid.attach(ui.label(ui.format_percent(share, 0), "mt-dim mt-numeric", xalign=1.0), 3, row, 1, 1)
    return grid


# --------------------------------------------------------------------------------------------------
# Inventory Value page
# --------------------------------------------------------------------------------------------------

ALL_TABS = -1


class InventoryValuePage(ui.Page):
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.prefs = _prefs()
        self.store = StashStore(ctx.db)
        self.engine: Any = None
        self.league = ""
        self.token = ui.Token()
        self.result: InventoryValue | None = None
        self.selected_tab = ALL_TABS
        self.filter_text = ""
        self.inventory_snapshot_pending = False

        self.league_menu = ui.dropdown([("", "Loading leagues…")], 0, self._league_changed, width=200)
        self.league_menu.set_sensitive(False)
        self.search = ui.search_entry("Filter items", self._filter_changed, width=200)
        self.refresh_button = ui.button("Refresh prices", self.refresh_prices, icon_name="view-refresh-symbolic")
        add_tab = ui.button("Add tab", self.add_tab_dialog, icon_name="list-add-symbolic")
        snapshot = ui.button("Paste tab snapshot", self.snapshot_dialog, kind="primary", icon_name="edit-paste-symbolic")
        super().__init__(subtitle=None, toolbar=ui.Toolbar(self.league_menu, self.search,
                                                          end=[add_tab, self.refresh_button, snapshot]))
        self.market = self.add(ui.StaleBanner("manual", None, on_refresh=self.refresh_prices))
        self.market.set_visible(False)

        # --- top: value over time + breakdown
        self.total_label = ui.label(ui.DASH, "mt-h1 mt-gold mt-numeric")
        self.change_label = ui.label("", "mt-flat mt-caption")
        self.unknown_badge = ui.badge("", "warning")
        self.unknown_badge.set_visible(False)
        totals = ui.hbox(10)
        totals.append(self.total_label)
        side = ui.vbox(2)
        side.set_valign(Gtk.Align.CENTER)
        side.append(self.change_label)
        side.append(self.unknown_badge)
        totals.append(side)
        self.chart = ui.LineChart(height=190, y_format=lambda v: f"{v:,.2f}", include_zero=True,
                                  empty_text="Commit a tab snapshot to start the history")
        self.history_card = ui.Card(totals, self.chart, title="Stash value over time",
                                    subtitle="One point per committed snapshot or price refresh (Divine Orbs)")
        self.history_card.set_hexpand(True)
        self.donut = Donut(200)
        self.legend_box = ui.vbox(0)
        self.legend_box.set_hexpand(True)
        self.legend_box.set_valign(Gtk.Align.CENTER)
        breakdown_row = ui.hbox(18)
        breakdown_row.append(self.donut)
        breakdown_row.append(self.legend_box)
        self.breakdown_mode = ui.SegmentedControl([("category", "Category"), ("tab", "Tab")], 0,
                                                  lambda _v: self._render_breakdown())
        self.breakdown_sub = ui.label("Latest valuation by item category", "mt-caption")
        self.breakdown_card = ui.Card(self.breakdown_sub, breakdown_row, title="Value breakdown",
                                      action=self.breakdown_mode)
        self.breakdown_card.set_hexpand(True)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, homogeneous=True)
        top.append(self.history_card)
        top.append(self.breakdown_card)

        # --- bottom: tabs + lines
        self.tab_list = ui.NavList([], self._tab_selected)
        tab_actions = ui.hbox(6)
        tab_actions.append(ui.icon_button("document-edit-symbolic", self.rename_tab_dialog, "Rename tab"))
        tab_actions.append(ui.icon_button("user-trash-symbolic", self.delete_tab, "Delete tab"))
        tab_actions.append(ui.spacer())
        tab_actions.append(ui.icon_button("document-open-recent-symbolic", self.snapshot_log, "Snapshot log"))
        tab_side = ui.vbox(8)
        tab_side.append(ui.kicker("Tracked tabs"))
        tab_side.append(ui.scrolled(self.tab_list, min_height=180))
        tab_side.append(tab_actions)
        tab_side.set_size_request(230, -1)

        self.table = ui.DataTable([
            ui.Column("name", "Item", expand=True, render=self._name_cell, sort=lambda r: r["name"].casefold()),
            ui.Column("tab", "Tab", width=120),
            ui.Column("qty", "Stock", numeric=True, format=qty_text, width=80),
            ui.Column("unit", "Unit", numeric=True, format=lambda v: _fmt_div(v, None), width=96),
            ui.Column("total", "Total", numeric=True, format=lambda v: _fmt_div(v), width=110, css="mt-strong"),
            ui.Column("seen", "Observed", format=lambda v: ui.format_since(v, short=True) if v else ui.DASH, width=84),
            ui.Column("status", "Market", render=self._status_cell, sortable=False, width=150),
        ], sort=("total", True), empty_text="No lines in this tab yet", on_activate=lambda _r: self.edit_line_dialog(),
            min_height=260)
        line_actions = ui.hbox(6)
        line_actions.append(ui.button("Add line", self.add_line_dialog, icon_name="list-add-symbolic", small=True))
        line_actions.append(ui.button("Edit quantity", self.edit_line_dialog, small=True))
        line_actions.append(ui.button("Set manual price", self.manual_price_dialog, small=True))
        line_actions.append(ui.button("Remove line", self.remove_line, kind="flat", small=True))
        line_actions.append(ui.spacer())
        self.counts_label = ui.label("", "mt-caption")
        line_actions.append(self.counts_label)
        self.snapshot_sub = ui.label("", "mt-caption", wrap=True)
        self.snapshot_card = ui.Card(self.snapshot_sub, self.table, line_actions, title="Latest snapshot")
        self.snapshot_card.set_hexpand(True)
        bottom = ui.hbox(12)
        bottom.append(ui.Card(tab_side))
        bottom.append(self.snapshot_card)

        content = ui.vbox(12)
        content.append(top)
        content.append(bottom)
        content.append(_coverage_note(
            "Coverage: only the tabs you snapshot here (paste item copies or type quantities). Automatic PoE2 "
            "stash sync is not available — GGG's stash API covers PoE1 only — so this is never your whole account. "
            "Prices use the same reference Divine rates as the Economy Engine."))
        self.states = self.add(ui.StateStack(ui.scrolled(content)))
        self.states.show_loading("Loading market data…", "Opening the economy engine")
        self.reload_engine()

    # ---- engine / league
    def reload_engine(self) -> None:
        def work():
            from core import economy
            engine = economy.get_engine()
            leagues = [l.id for l in engine.leagues()]
            return engine, leagues, engine.league, engine.status()
        ui.run_async(work, self._engine_ready, self._engine_failed)

    def _engine_ready(self, result: Any) -> None:
        self.engine, leagues, league, status = result
        if league not in leagues:
            leagues = [league, *leagues]
        self.league = league
        self.league_menu.set_options([(l, l) for l in leagues], leagues.index(league))
        self.league_menu.set_sensitive(True)
        self._set_market(status)
        self.reload()
        if self.inventory_snapshot_pending:
            self.open_inventory_snapshot()

    def _engine_failed(self, error: Exception) -> None:
        self.engine = None
        self.league = self.league or "Standard"
        self.league_menu.set_options([(self.league, self.league)], 0)
        self.market.set_visible(True)
        self.market.update(f"Market data unavailable: {error}", "Quantities are kept; values show as unknown.", "error")
        self.reload()
        if self.inventory_snapshot_pending:
            self.open_inventory_snapshot()

    def _set_market(self, status: Any) -> None:
        self.market.set_visible(True)
        if getattr(status, "state", "empty") == "empty":
            self.market.update("No market data for this league yet",
                               "Values show as unknown until the Economy Engine has prices. Use Refresh prices.", "warning")
            return
        source, at = _economy_banner_state(status)
        self.market.set_state(source, at, error=getattr(status, "last_error", "") or None)

    def _league_changed(self, league: Any) -> None:
        if not league or league == self.league:
            return
        self.league = league
        if self.engine is not None:
            try:
                self.engine.set_league(league)
            except ValueError:
                pass
        self.selected_tab = ALL_TABS
        self.reload()

    @property
    def profile(self) -> str:
        return self.prefs.get_str("profile") or "Local"

    # ---- data
    def reload(self, *, record: bool = False) -> None:
        tabs = self.store.tabs(self.league, self.profile)
        self._fill_tabs(tabs)
        if not tabs:
            self.result = None
            self.states.show_empty("No tracked tabs yet",
                                   "Add a tab, then paste the items copied from it (Ctrl+C in game) or type quantities. "
                                   "Its value is tracked over time.", icon_name="folder-new-symbolic",
                                   action=ui.button("Add first tab", self.add_tab_dialog, kind="primary"))
            self._render_history()
            return
        rows = self.store.all_lines(self.league, self.profile)
        entries = entries_from_tabs(rows)
        engine, league = self.engine, self.league
        if self.result is None:
            self.states.show_loading("Valuing your stash…", f"{len(entries)} lines in {len(tabs)} tabs")
        self.refresh_button.set_sensitive(False)

        def work():
            return value_inventory(entries, engine), (engine.status() if engine is not None else None)
        ui.run_async(work, lambda res: self._valued(res, league, record), self._value_failed,
                     token=self.token.renew())

    def _valued(self, result: Any, league: str, record: bool) -> None:
        value, status = result
        self.refresh_button.set_sensitive(True)
        self.result = value
        if status is not None:
            self._set_market(status)
        if value.priced and value.lines:
            last = (self.store.value_history(league, self.profile) or [None])[-1]
            if record or should_record(last, value.total, value.unknown_count):
                self.store.record_value(league, self.profile, value.total, value.currency, value.known_count,
                                        value.unknown_count)
        self.states.show_content()
        self._render()

    def _value_failed(self, error: Exception) -> None:
        self.refresh_button.set_sensitive(True)
        if self.result is not None:
            self.market.set_state("cache", self.market.fetched_at, error=str(error))
            ui.toast(self, "Valuation failed — showing the last result", "error")
            return
        self.states.show_error("Could not value the stash", str(error), on_retry=self.reload)

    def refresh_prices(self) -> None:
        if self.engine is None:
            self.reload_engine()
            return
        self.market.set_busy(True)
        self.refresh_button.set_sensitive(False)

        def done(report: Any) -> None:
            self.market.set_busy(False)
            self.refresh_button.set_sensitive(True)
            if not getattr(report, "ok", False):
                ui.toast(self, getattr(report, "message", "Refresh failed"), "warning", timeout=5)
            self.reload()
        try:
            self.engine.refresh_async(done, force=True, dispatch=GLib.idle_add)
        except Exception as exc:  # noqa: BLE001
            self.market.set_busy(False)
            self.refresh_button.set_sensitive(True)
            ui.toast(self, f"Refresh failed: {exc}", "error")

    # ---- rendering
    def _fill_tabs(self, tabs: list[StashTab]) -> None:
        values = self.result.by_group if self.result else {}
        self.tab_list.clear_items()
        self.tab_list.add_item(ALL_TABS, "All tabs", f"{len(tabs)}", icon_name="view-grid-symbolic")
        for tab in tabs:
            note = _fmt_div(values.get(tab.name)) if tab.name in values else ""
            tip = (f"Last observed {ui.format_since(tab.observed_at)}" if tab.observed_at else "Never observed") + \
                  ("" if tab.last_complete in (None, True) else " · partial scan")
            self.tab_list.add_item(tab.id, tab.name, note, icon_name="folder-symbolic", tooltip=tip)
        if self.selected_tab not in self.tab_list.keys:
            self.selected_tab = ALL_TABS
        self.tab_list.select(self.selected_tab)
        self._tabs = {t.id: t for t in tabs}

    def _render(self) -> None:
        value = self.result
        if value is None:
            return
        self._fill_tabs(list(self._tabs.values()))
        self.total_label.set_text(_fmt_div(value.total))
        self.unknown_badge.set_visible(value.unknown_count > 0)
        self.unknown_badge.set_text(f"{value.unknown_count} unpriced" if value.unknown_count else "")
        self.unknown_badge.set_tooltip_text(", ".join(value.unknown_names[:12]) or None)
        self._render_history()
        self._render_breakdown()
        self._render_lines()

    def _render_history(self) -> None:
        points = self.store.value_history(self.league, self.profile) if self.league else []
        self.chart.set_series([(p.at, float(p.total)) for p in points] if len(points) >= 1 else [])
        change = history_change(points)
        if change is None or change[1] is None:
            self.change_label.set_text("24h: not enough history" if points else "")
            self.change_label.set_css_classes(["mt-flat", "mt-caption"])
        else:
            diff, pct = change
            ch = ui.format_change(pct)
            self.change_label.set_text(f"24h: {float(diff):+,.2f} ({ch.text})")
            self.change_label.set_css_classes([ch.css_class, "mt-caption"])

    def _render_breakdown(self) -> None:
        value = self.result
        ui.clear(self.legend_box)
        if value is None:
            return
        by = value.by_category if self.breakdown_mode.value == "category" else \
            dict(sorted(((k, v) for k, v in value.by_group.items() if v), key=lambda kv: -kv[1]))
        slices = donut_slices(by)
        self.breakdown_sub.set_text("Latest valuation by item category" if self.breakdown_mode.value == "category"
                                    else "Latest valuation by stash tab")
        self.donut.set_data(slices, f"{float(value.total):,.2f}", "TOTAL DIV")
        if slices:
            self.legend_box.append(_legend(slices, float(value.total)))
        else:
            self.legend_box.append(ui.label("Nothing priced yet", "mt-muted"))

    def _render_lines(self) -> None:
        value = self.result
        if value is None:
            return
        rows = []
        for line in value.lines:
            if self.selected_tab != ALL_TABS and line.input.group_id != self.selected_tab:
                continue
            rows.append({"name": line.name, "tab": line.group, "qty": line.quantity, "unit": line.unit,
                         "total": line.total, "seen": line.input.observed_at, "line": line})
        self.table.set_rows(rows)
        self._apply_filter()
        tab = self._tabs.get(self.selected_tab)
        if tab is None:
            self.snapshot_sub.set_text(f"All tabs · {value.known_count} priced, {value.unknown_count} unknown"
                                       + (f", {value.stale_count} stale" if value.stale_count else ""))
        else:
            when = ui.format_datetime(tab.observed_at) if tab.observed_at else "never"
            how = {"paste": "pasted items", "manual": "typed quantity", "registration": "registration",
                   "transfer": "transfer"}.get(tab.last_method, "—")
            scope = "" if tab.last_complete in (None, True) else " · partial scan, older lines marked stale"
            self.snapshot_sub.set_text(f"{tab.name} · observed {when} via {how}{scope}")
        tabs_n = len(self._tabs)
        self.counts_label.set_text(f"Tracked tabs: {tabs_n} · Lines: {len(value.lines)}")

    def _name_cell(self, row: dict) -> Gtk.Widget:
        box = ui.hbox(6)
        box.append(ui.label(row["name"], "mt-dim" if row["line"].stale else None, ellipsize=True))
        return box

    def _status_cell(self, row: dict) -> Gtk.Widget:
        line: ValuedLine = row["line"]
        box = ui.hbox(4)
        if line.stale:
            box.append(ui.badge("Stale", "warning", tooltip="Not seen in the latest partial scan of this tab"))
        if not line.known:
            box.append(ui.badge("No quote", "error", tooltip=line.reason or "No market price for this item"))
        elif line.kind == "manual":
            box.append(ui.badge("Manual", "info", tooltip=line.source))
        elif line.quote_stale:
            box.append(ui.badge("Old price", "neutral", tooltip=line.source))
        else:
            box.append(ui.badge("Priced", "success", tooltip=line.source))
        return box

    def _filter_changed(self, text: str) -> None:
        self.filter_text = text.casefold().strip()
        self._apply_filter()

    def _apply_filter(self) -> None:
        needle = self.filter_text
        self.table.set_filter((lambda r: needle in r["name"].casefold() or needle in r["tab"].casefold()) if needle else None)

    def _tab_selected(self, key: Any) -> None:
        self.selected_tab = key
        self._render_lines()

    # ---- actions
    def _selected_line(self) -> ValuedLine | None:
        row = self.table.selected
        if row is None:
            ui.toast(self, "Select a line first", "info")
            return None
        return row["line"]

    def _tab_dropdown(self) -> tuple[Gtk.DropDown, list[StashTab]]:
        tabs = list(self._tabs.values()) if getattr(self, "_tabs", None) else self.store.tabs(self.league, self.profile)
        selected = self.selected_tab if self.selected_tab in [t.id for t in tabs] else (tabs[0].id if tabs else None)
        menu = ui.dropdown([(t.id, t.name) for t in tabs] or [(None, "No tabs")], selected or 0, width=260)
        return menu, tabs

    def add_tab_dialog(self) -> None:
        name = _entry(placeholder="e.g. Currency, Trade 1, Fragments")
        category = ui.dropdown(["", "Currency", "Fragments", "Essences", "Runes", "Gems", "Socketables", "Waystones",
                                "Expedition", "Delirium", "Breach", "Ritual", "Abyss", "Uniques", "Gear", "Other"], 0)
        body = ui.vbox(10)
        body.append(_field("Tab name", name))
        body.append(_field("Default category", category, "Used for lines the market does not classify."))

        def submit():
            tab = self.store.add_tab(self.league, self.profile, name.get_text(), category.get_value() or "")
            self.selected_tab = tab.id
            self.reload()
            ui.toast(self, f"Tab “{tab.name}” added", "success")
        form_dialog(self, "Add stash tab", body, submit, submit_label="Add tab",
                    subtitle=f"League {self.league} · profile {self.profile}")

    def rename_tab_dialog(self) -> None:
        tab = self._tabs.get(self.selected_tab) if getattr(self, "_tabs", None) else None
        if tab is None:
            ui.toast(self, "Select a tab in the list first", "info")
            return
        name = _entry(tab.name)
        body = _field("Tab name", name)
        form_dialog(self, "Rename tab", body, lambda: (self.store.rename_tab(tab.id, name.get_text()), self.reload()))

    def delete_tab(self) -> None:
        tab = self._tabs.get(self.selected_tab) if getattr(self, "_tabs", None) else None
        if tab is None:
            ui.toast(self, "Select a tab in the list first", "info")
            return

        def go():
            self.store.delete_tab(tab.id)
            self.selected_tab = ALL_TABS
            self.reload(record=True)
        ui.confirm(self, "Delete tab?", f"“{tab.name}” and its snapshot log will be removed. Value history stays.", go,
                   confirm_label="Delete", destructive=True)

    def open_inventory_snapshot(self) -> None:
        """F10 offers a clipboard-backed snapshot even when market startup is still running."""
        self.inventory_snapshot_pending = not self.league
        if self.inventory_snapshot_pending:
            return
        app = getattr(self.ctx, "app", None)
        display = app.game_clipboard_display() if hasattr(app, "game_clipboard_display") else None
        self.snapshot_dialog(clipboard_display=display, inventory=True)

    def snapshot_dialog(self, *, clipboard_display=None, inventory: bool = False) -> None:
        if not self.league:
            ui.toast(self, "Market data is still loading", "info")
            return
        tabs = self.store.tabs(self.league, self.profile)
        options = [(t.id, t.name) for t in tabs] + [(0, "New tab…")]
        if inventory:
            selected = next((tab.id for tab in tabs if tab.name.casefold() == "inventory"), 0)
        else:
            selected = self.selected_tab if self.selected_tab in [t.id for t in tabs] else (tabs[0].id if tabs else 0)
        tab_menu = ui.dropdown(options, selected, width=220)
        new_name = _entry(placeholder="New tab name")
        if inventory:
            new_name.set_text("Inventory")
        new_field = _field("New tab name", new_name)
        new_field.set_visible(selected == 0)
        tab_menu.connect("notify::selected", lambda *_: new_field.set_visible(tab_menu.get_value() == 0))
        complete = Gtk.CheckButton(label="Complete tab (replace every line)")
        complete.set_active(not inventory)
        frame, view = _text_area("Paste item copies (Ctrl+C in game) or lines like “Divine Orb x8”", 200)
        preview = ui.label("Paste item copies (Ctrl+C on each stack in game) and/or lines such as "
                           "“Divine Orb x8”, “120 Chaos Orb”, “Exalted Orb: 4,025”.", "mt-dim", wrap=True)

        def update(*_a):
            lines, problems = parse_stash_text(_buffer_text(view))
            merged = merge_lines(lines)
            if not lines:
                preview.set_text("Nothing recognised yet.")
            else:
                head = ", ".join(f"{qty_text(l.quantity)} × {l.name}" for l in merged[:6])
                more = f" and {len(merged) - 6} more" if len(merged) > 6 else ""
                preview.set_text(f"{len(merged)} items read: {head}{more}"
                                 + (f"\n{len(problems)} skipped: {problems[0]}" if problems else ""))
        view.get_buffer().connect("changed", update)
        paste = ui.button("Paste from clipboard", lambda: self._paste_into(view, clipboard_display), icon_name="edit-paste-symbolic", small=True)
        row = ui.hbox(10)
        row.append(_field("Tab", tab_menu))
        row.append(new_field)
        body = ui.vbox(10)
        body.append(row)
        body.append(complete)
        body.append(ui.label("A partial scan keeps lines it did not see, marked stale.", "mt-dim", wrap=True))
        head = ui.hbox(8)
        head.append(ui.label("Items", "mt-caption"))
        head.append(ui.spacer())
        head.append(paste)
        body.append(head)
        body.append(frame)
        body.append(preview)

        def submit():
            lines, _problems = parse_stash_text(_buffer_text(view))
            if not lines:
                raise ValueError("Paste at least one item or “name quantity” line")
            tab_id = tab_menu.get_value()
            if not tab_id:
                tab_id = self.store.add_tab(self.league, self.profile, new_name.get_text()).id
            snap = self.store.commit_snapshot(tab_id, lines, method="paste", complete=complete.get_active())
            self.selected_tab = tab_id
            self.reload(record=True)
            ui.toast(self, f"Snapshot saved: {len(snap.lines)} items" + ("" if snap.complete else " (partial)"), "success")
        form_dialog(self, "Tab snapshot", body, submit, submit_label="Commit snapshot", width=620,
                    subtitle=f"{self.league} · {self.profile}. Committed as one transaction.")
        if inventory:
            self._paste_into(view, clipboard_display)

    def _paste_into(self, view: Gtk.TextView, display=None) -> None:
        clip = display.get_clipboard() if display is not None else view.get_clipboard()

        def done(source: Any, result: Any) -> None:
            try:
                text = source.read_text_finish(result)
            except GLib.Error as exc:
                ui.toast(self, f"Clipboard unavailable: {exc.message}", "warning")
                return
            if text:
                buf = view.get_buffer()
                end = buf.get_end_iter()
                buf.insert(end, ("\n\n" if buf.get_char_count() else "") + text)
            else:
                ui.toast(self, "The clipboard is empty", "info")
        clip.read_text_async(None, done)

    def add_line_dialog(self) -> None:
        tab_menu, tabs = self._tab_dropdown()
        if not tabs:
            self.add_tab_dialog()
            return
        name = _entry(placeholder="e.g. Divine Orb")
        qty = _entry("1", width=120)
        body = ui.vbox(10)
        body.append(_field("Tab", tab_menu))
        body.append(_field("Item", name))
        body.append(_field("Quantity", qty))

        def submit():
            self.store.set_line(tab_menu.get_value(), name.get_text(), qty.get_text())
            self.reload(record=True)
        form_dialog(self, "Add line", body, submit, submit_label="Add",
                    subtitle="A typed quantity is recorded as a manual observation of that line only.")

    def edit_line_dialog(self) -> None:
        line = self._selected_line()
        if line is None:
            return
        qty = _entry(qty_text(line.quantity).replace(",", ""), width=140)
        body = _field(f"Quantity of {line.name}", qty)

        def submit():
            self.store.set_line(line.input.group_id, line.name, qty.get_text())
            self.reload(record=True)
        form_dialog(self, "Edit quantity", body, submit, subtitle=f"Tab {line.group}")

    def remove_line(self) -> None:
        line = self._selected_line()
        if line is None or line.input.line_id is None:
            return
        self.store.remove_line(line.input.line_id)
        self.reload(record=True)
        ui.toast(self, f"Removed {line.name}", "info")

    def manual_price_dialog(self) -> None:
        line = self._selected_line()
        if line is None:
            return
        if self.engine is None:
            ui.toast(self, "Market engine unavailable", "error")
            return
        price = _entry(placeholder="e.g. 0.25", width=140)
        currency = ui.dropdown([("divine", "Divine Orb"), ("exalted", "Exalted Orb"), ("chaos", "Chaos Orb")], 0)
        body = ui.hbox(10)
        body.append(_field("Price for one", price))
        body.append(_field("In", currency))
        engine = self.engine

        def submit():
            value = to_quantity(price.get_text())
            if value is None or value <= 0:
                raise ValueError("Enter a price above 0")
            ui.run_async(lambda: engine.add_manual_quote(line.name, value, currency.get_value()),
                         lambda _r: (self.reload(record=True), ui.toast(self, f"Manual price saved for {line.name}", "success")),
                         lambda e: ui.toast(self, f"Could not save the price: {e}", "error"))
        form_dialog(self, "Manual price", body, submit,
                    subtitle=f"Your own observation for {line.name}. It is used until newer market data arrives "
                             "and is labelled “Manual”.")

    def snapshot_log(self) -> None:
        tab = self._tabs.get(self.selected_tab) if getattr(self, "_tabs", None) else None
        if tab is None:
            ui.toast(self, "Select a tab to see its snapshot log", "info")
            return
        snaps = self.store.snapshots(tab.id)
        table = ui.DataTable([
            ui.Column("at", "Observed", format=lambda v: ui.format_datetime(v), width=150),
            ui.Column("method", "Method", width=100),
            ui.Column("complete", "Scope", format=lambda v: "Complete" if v else "Partial", width=90),
            ui.Column("lines", "Lines", numeric=True, width=60),
        ], [{"at": s.observed_at, "method": s.method, "complete": s.complete, "lines": len(s.lines)} for s in snaps],
            sort=("at", True), empty_text="No snapshots yet", min_height=220, compact=True)
        form_dialog(self, f"Snapshot log · {tab.name}", table, lambda: None, submit_label="Close", width=480)


# --------------------------------------------------------------------------------------------------
# Stash Overlay page
# --------------------------------------------------------------------------------------------------

class StashOverlayPage(ui.Page):
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.prefs = _prefs()
        self.store = RegistrationStore(ctx.db)
        self.engine: Any = None
        self.league = ""
        self.token = ui.Token()
        self.panel: Any = None
        self.result: InventoryValue | None = None

        self.section = ui.SegmentedControl([("items", "Registered items"), ("aux", "Search & messages"),
                                            ("settings", "Settings")], 0, self._section_changed)
        self.view_mode = ui.SegmentedControl([("full", "Full"), ("compact", "Compact"), ("hidden", "Hidden")],
                                             ["full", "compact", "hidden"].index(self.prefs.get_str("view_mode") or "full")
                                             if (self.prefs.get_str("view_mode") or "full") in ("full", "compact", "hidden") else 0,
                                             self._view_mode_changed)
        self.view_mode.set_tooltip_text("In-game panel size (F7 cycles on Windows)")
        self.ingame_button = ui.button("Show in-game", self.toggle_ingame, icon_name="view-reveal-symbolic")
        super().__init__(toolbar=ui.Toolbar(self.section, end=[self.view_mode, self.ingame_button]))

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.stack.add_named(self._build_items(), "items")
        self.stack.add_named(ui.scrolled(self._build_aux()), "aux")
        self.stack.add_named(self._build_settings(), "settings")
        self.add(self.stack)
        self._update_capture_banner()
        self.reload_engine()

    # ---- layout
    def _build_items(self) -> Gtk.Widget:
        box = ui.vbox(12)
        self.capture_banner = ui.Banner("", "info")
        box.append(self.capture_banner)
        self.market = ui.StaleBanner("manual", None)
        self.market.set_visible(False)
        box.append(self.market)

        self.amount_div = ui.CurrencyAmount(None, "div", show_unit=True, large=True)
        self.amount_chaos = ui.CurrencyAmount(None, "chaos", show_unit=True)
        self.amount_ex = ui.CurrencyAmount(None, "ex", show_unit=True)
        amounts = ui.hbox(22)
        for title, widget in (("Divine", self.amount_div), ("Chaos", self.amount_chaos), ("Exalted", self.amount_ex)):
            col = ui.vbox(2)
            col.append(ui.kicker(title))
            col.append(widget)
            amounts.append(col)
        self.reg_counts = ui.label("", "mt-caption", wrap=True)
        total_card = ui.Card(amounts, self.reg_counts, title="Registered Economy Value",
                             subtitle="Items you registered by copying them, valued at the current reference rates")
        total_card.set_hexpand(True)

        # Quick Price Preview: the same price card the in-game market popup shows (tools/price_card.py),
        # filled only from an item the user pasted here - nothing is read from the clipboard on its own.
        self.preview_token = ui.Token()
        self.preview_name = ui.label("Copy an item in game (Ctrl+C), then choose Paste item…", "mt-strong", wrap=True)
        self.preview_note = ui.label("Shows Divine, Chaos and Exalted value, the 7-day trend and volume for "
                                     "stackables and uniques a market feed prices.", "mt-dim", wrap=True)
        self.preview_slot = ui.vbox(0)
        self.preview_slot.set_visible(False)
        preview_paste = ui.button("Paste item…", lambda: self.paste_item_dialog(preview=True), small=True)
        self.preview_card = ui.Card(self.preview_name, self.preview_slot, self.preview_note,
                                    title="Quick Price Preview", action=preview_paste)
        self.preview_card.set_size_request(300, -1)
        top = ui.hbox(12)
        top.append(total_card)
        top.append(self.preview_card)
        box.append(top)

        self.table = ui.DataTable([
            ui.Column("name", "Item", expand=True, render=self._name_cell, sort=lambda r: r["name"].casefold()),
            ui.Column("tab", "Tab", width=110),
            ui.Column("qty", "Stock", numeric=True, format=qty_text, width=80),
            ui.Column("unit", "Unit", numeric=True, format=lambda v: _fmt_div(v, None), width=96),
            ui.Column("total", "Total", numeric=True, format=lambda v: _fmt_div(v), width=110, css="mt-strong"),
            ui.Column("updated", "Registered", format=lambda v: ui.format_since(v, short=True), width=96),
            ui.Column("status", "Status", render=self._status_cell, sortable=False, width=130),
        ], sort=("total", True), empty_text="No registered items in this league", min_height=240,
            on_activate=lambda _r: self.quantity_dialog())
        actions = ui.hbox(6)
        actions.append(ui.button("Register item…", self.paste_item_dialog, icon_name="list-add-symbolic", small=True))
        actions.append(ui.button("Set quantity", self.quantity_dialog, small=True))
        actions.append(ui.button("Record transfer", self.transfer_dialog, small=True))
        actions.append(ui.button("Set tab", self.tab_dialog, small=True))
        actions.append(ui.button("Remove", self.remove_selected, kind="flat", small=True,
                                 tooltip="Remove registered slot (Ctrl+Z on Windows)"))
        actions.append(ui.spacer())
        actions.append(ui.button("Reset registered economy", self.reset_dialog, kind="danger", small=True))
        self.states = ui.StateStack(self.table)
        self.items_sub = ui.label("", "mt-caption")
        self.items_card = ui.Card(self.items_sub, self.states, actions, title="Registered items")
        box.append(self.items_card)
        self.transfer_log = ui.label("", "mt-dim", wrap=True)
        box.append(self.transfer_log)
        box.append(_coverage_note("Coverage: only items you registered. Stackables are identified by name (the newest "
                                  "copy sets the stack size); other items by their exact text. Lines older than the "
                                  "stale limit (Settings) are marked stale but still counted."))
        return ui.scrolled(box)

    def _build_aux(self) -> Gtk.Widget:
        box = ui.vbox(12)
        # base-name search
        frame, self.search_view = _text_area("Paste an item copy", 120)
        self.search_term = ui.label(ui.DASH, "mt-h2 mt-gold mt-mono", selectable=True)
        self.search_hint = ui.label("Paste an item copy (or read the clipboard) to get its base-name search.", "mt-dim", wrap=True)
        self.search_view.get_buffer().connect("changed", lambda *_: self._update_search_term())
        read = ui.button("Read clipboard", self._read_clipboard_for_search, icon_name="edit-paste-symbolic", small=True)
        copy = ui.CopyButton(lambda: self._search_term_text or "", "Copy search text", small=True)
        term_row = ui.hbox(10)
        term_row.append(ui.well(self.search_term))
        term_row.append(copy)
        macro = ui.label("The Ctrl+F macro (focus the stash search and type this) needs the in-game input bridge, which "
                         "this Linux build does not ship yet: click in the stash search box and paste (Ctrl+V).",
                         "mt-dim", wrap=True)
        self._search_term_text = ""
        search_card = ui.Card(frame, self.search_hint, term_row, macro, title="Stash base-name search",
                              subtitle="Highlights every item of the same base type in the stash (exact match)",
                              action=read)
        box.append(search_card)

        # messages
        self.character = _entry(self.prefs.get_str("character"), "Trade partner's character name", 260)
        self.character.connect("changed", lambda e: (self.prefs.set("character", e.get_text().strip()),
                                                     self._render_messages()))
        thanks_switch = Gtk.Switch(active=self.prefs.get_bool("thanks_enabled"), valign=Gtk.Align.CENTER)
        thanks_switch.connect("notify::active", lambda s, _p: (self.prefs.set("thanks_enabled", s.get_active()),
                                                               self._render_messages()))
        head = ui.hbox(10)
        head.append(_field("Character", self.character))
        head.append(ui.spacer())
        sw = ui.hbox(8)
        sw.set_valign(Gtk.Align.END)
        sw.append(ui.label("Thanks action enabled", "mt-caption"))
        sw.append(thanks_switch)
        head.append(sw)
        self.message_rows = ui.vbox(10)
        reset = ui.button("Reset to defaults", self._reset_templates, kind="flat", small=True)
        msg_card = ui.Card(head, self.message_rows, title="Trade messages",
                           subtitle="Edit the templates; placeholders such as {character} are filled in. Copy a "
                                    "message and paste it into the game chat.", action=reset)
        box.append(msg_card)
        self._build_message_rows()
        return box

    def _build_settings(self) -> Gtk.Widget:
        self.switches: dict[str, Any] = {}

        def row(key: str, title: str, hint: str) -> Gtk.Widget:
            r = ui.switch_row(title, self.prefs.get_bool(key), lambda v, k=key: self._pref_toggled(k, v), hint=hint)
            self.switches[key] = r
            return r

        group = ui.form_group(
            "Stash Overlay",
            ui.caption("Move items in game, then use Record transfer to update the tracked quantity.", wrap=True),
            row("show_total_arrow", "Show Total Stash Value arrow",
                "Shows the movable Total Stash Value panel when you open it in game."),
            description="Configure stash item registration for the selected league.")
        stale = ui.spin_row("Mark registered lines stale after (hours)", 0, 720, self.prefs.get_int("stale_hours"),
                            lambda v: (self.prefs.set("stale_hours", int(v)), self._render()), hint="0 = never")
        profile = ui.entry_row("Stash owner / profile", self.prefs.get_str("profile"),
                               lambda t: self.prefs.set("profile", t.strip() or "Local"),
                               hint="Inventory Value keeps tabs per league and profile.", debounce_ms=500)
        group2 = ui.form_group("Tracking", stale, profile)
        keys = ui.vbox(6)
        for keys_text, what in (("Ctrl+Shift+R", "Reset registered economy"), ("Ctrl+Z", "Remove hovered registered slot"),
                                ("F7", "Cycle Full / Compact / Hidden"),):
            line = ui.hbox(10)
            line.append(ui.shortcut(keys_text))
            line.append(ui.label(what, "mt-muted"))
            keys.append(line)
        keys.append(ui.label("These in-game chords are observed by the game-session bridge on Windows; on Linux the "
                             "same actions are the buttons on the Registered items view.", "mt-dim", wrap=True))
        group3 = ui.form_group("Shortcuts", keys)
        try:
            from core.overlay import overlay_capability
            cap = overlay_capability()
            group3.append(ui.label(f"In-game panel: {cap.detail}", "mt-dim", wrap=True))
        except Exception:  # noqa: BLE001
            pass
        return ui.form_page(group, group2, group3)

    # ---- engine
    def reload_engine(self) -> None:
        def work():
            from core import economy
            engine = economy.get_engine()
            return engine, engine.league, engine.status()

        def ready(res):
            self.engine, self.league, status = res
            self.market.set_visible(True)
            if status.state == "empty":
                self.market.update("No market data for this league yet", "Registered items show as unknown value.", "warning")
            else:
                source, at = _economy_banner_state(status)
                self.market.set_state(source, at)
            self.reload()

        def failed(err):
            self.engine, self.league = None, self.league or "Standard"
            self.market.set_visible(True)
            self.market.update(f"Market data unavailable: {err}", "Registered quantities are still kept.", "error")
            self.reload()
        self.states.show_loading("Loading registered items…")
        ui.run_async(work, ready, failed)

    def reload(self) -> None:
        if self.engine is not None:
            self.league = self.engine.league
        items = self.store.list(self.league)
        self._items = {it.id: it for it in items}
        self.items_sub.set_text(f"League {self.league}")
        if not items:
            self.result = None
            self._render()
            text = "Choose Register item and paste its text."
            self.states.show_empty("No registered items", text, icon_name="edit-copy-symbolic",
                                   action=ui.button("Register item…", self.paste_item_dialog, kind="primary"))
            return
        entries = entries_from_registered(items, self.prefs.get_int("stale_hours"))
        engine = self.engine

        def work():
            value = value_inventory(entries, engine)
            return value, convert_total(value.total, engine)
        ui.run_async(work, self._valued, lambda e: self.states.show_error("Could not value registered items", str(e),
                                                                          on_retry=self.reload),
                     token=self.token.renew())

    def _valued(self, res: Any) -> None:
        self.result, self.converted = res
        self.states.show_content()
        self._render()

    def _render(self) -> None:
        value = self.result
        conv = getattr(self, "converted", {}) if value else {}
        self.amount_div.set_value(float(conv["divine"]) if conv.get("divine") is not None else None)
        self.amount_chaos.set_value(float(conv["chaos"]) if conv.get("chaos") is not None else None)
        self.amount_ex.set_value(float(conv["exalted"]) if conv.get("exalted") is not None else None)
        if value is None:
            self.reg_counts.set_text("Nothing registered yet.")
            self.table.set_rows([])
        else:
            parts = [f"{value.known_count} priced", f"{value.unknown_count} unknown"]
            if value.stale_count:
                parts.append(f"{value.stale_count} stale")
            self.reg_counts.set_text(" · ".join(parts) + (f" — unknown: {', '.join(value.unknown_names[:5])}"
                                                          if value.unknown_count else ""))
            self.table.set_rows([{"name": l.name, "tab": l.group, "qty": l.quantity, "unit": l.unit, "total": l.total,
                                  "updated": l.input.observed_at, "line": l, "id": l.input.line_id}
                                 for l in value.lines])
        log = self.store.transfers(self.league, 5) if self.league else []
        self.transfer_log.set_text("Recent transfers: " + "; ".join(
            f"{qty_text(abs(t['delta']))} {t['name']} {'in' if t['delta'] >= 0 else 'out'} ({ui.format_since(t['at'], short=True)})"
            for t in log) if log else "")
        self._refresh_overlay_widget()

    def _name_cell(self, row: dict) -> Gtk.Widget:
        it = self._items.get(row["id"]) if getattr(self, "_items", None) else None
        rarity = it.rarity if it else "normal"
        return ui.rarity_label(row["name"], rarity or "normal", ellipsize=True)

    def _status_cell(self, row: dict) -> Gtk.Widget:
        line: ValuedLine = row["line"]
        box = ui.hbox(4)
        if line.stale:
            box.append(ui.badge("Stale", "warning", tooltip="Registered longer ago than the stale limit"))
        box.append(ui.badge("Priced", "success", tooltip=line.source) if line.known else
                   ui.badge("No quote", "error", tooltip=line.reason))
        return box

    # ---- capture (Ctrl+C)
    def _update_capture_banner(self) -> None:
        self.capture_banner.update("Manual item capture", "Paste a copied item to register or preview it.", "info")
        self.preview_card.set_visible(True)

    def handle_item_text(self, text: str, *, force_register: bool = False, preview: bool = False) -> bool:
        from core.item import try_parse_item
        item = try_parse_item(text)
        if item is None:
            return False
        mode = "register" if force_register else ("preview" if preview else capture_mode(self.prefs.as_dict()))
        if mode == "register":
            if not self.league:
                ui.toast(self, "Market data is still loading; try again in a moment", "info")
                return False
            reg, created = self.store.register(self.league, item)
            ui.toast(self, f"{'Registered' if created else 'Updated'} {reg.name} ×{qty_text(reg.quantity)}", "success")
            self.reload()
        elif mode == "preview":
            self._show_preview(item)
        return True

    def _show_preview(self, item: Any) -> None:
        """Quick Price Preview for a pasted item: the price card when a market feed prices it, else a plain
        "no market price" note (no card, never a zero)."""
        from tools import price_card
        name = item_line_name(item)
        qty = Decimal(getattr(item, "stack_size", None) or 1)
        title = f"{name}" + (f" ×{qty_text(qty)}" if qty != 1 else "")
        ui.clear(self.preview_slot)
        self.preview_slot.set_visible(False)
        self.preview_name.set_visible(True)
        self.preview_name.set_text(title)
        self.preview_note.set_visible(True)
        engine = self.engine
        if engine is None:
            self.preview_note.set_text("Market data unavailable")
            return
        self.preview_note.set_text("Looking up the market price…")

        def done(view: Any) -> None:
            if view is None:
                self.preview_note.set_text("No market price for this item. Rares and unpriced items: use the "
                                           "Price Checker for listings.")
                return
            self.preview_slot.append(price_card.card_widget(view, framed=False, width=272))
            self.preview_slot.set_visible(True)
            self.preview_name.set_visible(False)       # the card carries name and stack size itself
            self.preview_note.set_visible(False)       # ... and league, snapshot time and source
        ui.run_async(lambda: price_card.view_for_item(item, engine), done,
                     lambda e: self.preview_note.set_text(f"Price lookup failed: {e}"),
                     token=self.preview_token.renew())

    def _pref_toggled(self, key: str, value: bool) -> None:
        self.prefs.set(key, bool(value))
        self._update_capture_banner()

    # ---- item actions
    def paste_item_dialog(self, preview: bool = False) -> None:
        frame, view = _text_area("Item text", 200)
        status = ui.label("Paste the text the game copies with Ctrl+C.", "mt-dim", wrap=True)

        def changed(*_):
            from core.item import try_parse_item
            item = try_parse_item(_buffer_text(view))
            status.set_text(f"Recognised: {item_line_name(item)}" + (f" ×{item.stack_size}" if item and item.stack_size else "")
                            if item else "Not an item copy yet.")
        view.get_buffer().connect("changed", changed)
        body = ui.vbox(8)
        body.append(frame)
        body.append(status)

        def submit():
            if not self.handle_item_text(_buffer_text(view), force_register=not preview, preview=preview):
                raise ValueError("That text is not an item copied from the game")
        form_dialog(self, "Price preview" if preview else "Register item", body, submit,
                    submit_label="Preview" if preview else "Register", width=520,
                    subtitle=None if preview else f"Adds the item to the registered economy of {self.league or 'the league'}.")

    def _selected(self) -> RegisteredItem | None:
        row = self.table.selected
        if row is None:
            ui.toast(self, "Select a registered item first", "info")
            return None
        return self.store.get(row["id"])

    def quantity_dialog(self) -> None:
        it = self._selected()
        if it is None:
            return
        qty = _entry(qty_text(it.quantity).replace(",", ""), width=140)
        form_dialog(self, "Set quantity", _field(it.name, qty),
                    lambda: (self.store.set_quantity(it.id, qty.get_text()), self.reload()))

    def transfer_dialog(self) -> None:
        it = self._selected()
        if it is None:
            return
        amount = _entry("1", width=120)
        direction = ui.SegmentedControl([("out", "Taken out"), ("in", "Put in")], 0)
        body = ui.vbox(10)
        body.append(_field(f"{it.name} — now {qty_text(it.quantity)}", amount))
        body.append(direction)

        def submit():
            qty = to_quantity(amount.get_text())
            if qty is None or qty == 0:
                raise ValueError("Enter how many were moved")
            self.store.record_transfer(it.id, -qty if direction.value == "out" else qty, source="manual")
            self.reload()
        form_dialog(self, "Record transfer", body, submit, submit_label="Record",
                    subtitle="Manual stand-in for Ctrl+Left-click tracking: the same transfer log is used.")

    def tab_dialog(self) -> None:
        it = self._selected()
        if it is None:
            return
        tab = _entry(it.tab, "e.g. Currency", 220)
        form_dialog(self, "Set stash tab", _field(f"Tab holding {it.name}", tab),
                    lambda: (self.store.set_tab(it.id, tab.get_text()), self.reload()))

    def remove_selected(self) -> None:
        it = self._selected()
        if it is None:
            return
        self.store.remove(it.id)
        self.reload()
        ui.toast(self, f"Removed {it.name}", "info", action=("Undo", lambda: self._undo_remove(it)))

    def _undo_remove(self, it: RegisteredItem) -> None:
        from core.item import try_parse_item
        item = try_parse_item(it.item_text)
        if item is not None:
            reg, _ = self.store.register(it.league, item, tab=it.tab)
            self.store.set_quantity(reg.id, it.quantity)
        self.reload()

    def reset_dialog(self) -> None:
        def go():
            n = self.store.reset(self.league)
            self.reload()
            ui.toast(self, f"Registered economy reset ({n} items removed)", "success")
        ui.confirm(self, "Reset registered economy?", f"Every registered item of {self.league} will be forgotten.", go,
                   confirm_label="Reset", destructive=True)

    # ---- aux
    def _update_search_term(self) -> None:
        from core.item import try_parse_item
        item = try_parse_item(_buffer_text(self.search_view))
        term = None
        if item is not None:
            bases: Sequence[str] = ()
            if item.rarity == "Magic" and not item.base_type_resolved:
                try:
                    from core import trade
                    bases = trade.TradeData.bundled().items.base_names()
                except Exception:  # noqa: BLE001
                    bases = ()
            term = stash_search_term(item, bases)
        self._search_term_text = term or ""
        self.search_term.set_text(term or ui.DASH)
        self.search_hint.set_text(f"Base of {item_line_name(item)}" if term else
                                  ("No base type in that item" if item else
                                   "Paste an item copy (or read the clipboard) to get its base-name search."))

    def _read_clipboard_for_search(self) -> None:
        def work():
            from core import clipboard
            return clipboard.read_clipboard(source="manual")

        def done(read):
            if read.kind == "item":
                _set_buffer(self.search_view, read.text)
            else:
                ui.toast(self, read.prompt or "No item on the clipboard", "info", timeout=5)
        ui.run_async(work, done, lambda e: ui.toast(self, f"Clipboard unavailable: {e}", "warning"))

    def _build_message_rows(self) -> None:
        ui.clear(self.message_rows)
        templates = effective_templates(self.prefs.get_dict("templates"))
        self._message_widgets: dict[str, tuple[Gtk.Entry, Gtk.Label]] = {}
        for key in MESSAGE_KEYS:
            entry = _entry(templates[key], width=320)
            preview = ui.label("", "mt-mono mt-muted", ellipsize=True, selectable=True)
            entry.connect("changed", lambda e, k=key: self._template_changed(k, e.get_text()))
            copy = ui.CopyButton(lambda k=key: self._message(k), "Copy", small=True)
            row = Gtk.Grid(column_spacing=12, row_spacing=2)
            title = ui.label(MESSAGE_LABELS[key], "mt-strong")
            title.set_size_request(120, -1)
            row.attach(title, 0, 0, 1, 1)
            row.attach(entry, 1, 0, 1, 1)
            row.attach(copy, 2, 0, 1, 1)
            row.attach(preview, 1, 1, 2, 1)
            self._message_widgets[key] = (entry, preview, copy)
            self.message_rows.append(row)
        self._render_messages()

    def _template_changed(self, key: str, text: str) -> None:
        overrides = dict(self.prefs.get_dict("templates"))
        if text.strip() and text != effective_templates({}).get(key):
            overrides[key] = text
        else:
            overrides.pop(key, None)
        self.prefs.set("templates", overrides)
        self._render_messages()

    def _message(self, key: str) -> str:
        return render_message(key, effective_templates(self.prefs.get_dict("templates")), self.character.get_text())

    def _render_messages(self) -> None:
        enabled = self.prefs.get_bool("thanks_enabled")
        for key, (entry, preview, copy) in getattr(self, "_message_widgets", {}).items():
            preview.set_text("→ " + (self._message(key) or ui.DASH))
            if key == "thanks":
                entry.set_sensitive(enabled)
                copy.set_sensitive(enabled)
                if not enabled:
                    preview.set_text("Thanks action disabled")

    def _reset_templates(self) -> None:
        self.prefs.set("templates", {})
        self._build_message_rows()
        ui.toast(self, "Templates reset to defaults", "info")

    # ---- view switching / in-game panel
    def _section_changed(self, value: Any) -> None:
        self.stack.set_visible_child_name(value)

    def _view_mode_changed(self, mode: Any) -> None:
        self.prefs.set("view_mode", mode)
        if self.panel is not None:
            if mode == "hidden":
                self.panel.hide()
            else:
                self._refresh_overlay_widget()
                try:
                    self.panel.set_compact(mode == "compact")
                except Exception:  # noqa: BLE001
                    pass

    def _overlay_text(self) -> tuple[str, str]:
        value = self.result
        conv = getattr(self, "converted", {}) if value else {}
        head = "Registered Economy Value"
        if value is None:
            return head, "Nothing registered"
        line = " · ".join(f"{label}: {ui.format_number(float(conv[k]), 1) if conv.get(k) is not None else ui.DASH}"
                          for k, label in (("divine", "Divine"), ("chaos", "Chaos"), ("exalted", "Exalted")))
        if self.prefs.get_str("view_mode") == "full":
            top = sorted((l for l in value.lines if l.known), key=lambda l: -l.total)[:5]
            line += "".join(f"\n{qty_text(l.quantity)} × {l.name}: {_fmt_div(l.total)}" for l in top)
        if value.unknown_count:
            line += f"\n{value.unknown_count} unpriced"
        return head, line

    def _refresh_overlay_widget(self) -> None:
        if getattr(self, "_overlay_labels", None):
            head, body = self._overlay_text()
            self._overlay_labels[0].set_text(head)
            self._overlay_labels[1].set_text(body)

    def toggle_ingame(self) -> None:
        if self.prefs.get_str("view_mode") == "hidden":
            self.view_mode.set_value("full")
        if self.panel is None:
            head, body = self._overlay_text()
            box = ui.vbox(4, margin=10)
            title = ui.label(head, "mt-kicker")
            text = ui.label(body, "mt-numeric", wrap=True)
            box.append(title)
            box.append(text)
            self._overlay_labels = (title, text)
            try:
                from core.overlay import OverlayPanel, Placement
                manager = getattr(self.ctx.app, "overlays", None)
                default = Placement("top-left", dx=24, dy=140)
                if manager is not None:
                    self.panel = manager.create("stash-overlay", box, default=default, title="Stash Overlay")
                else:
                    self.panel = OverlayPanel("stash-overlay", box, app=self.ctx.app, default=default, title="Stash Overlay")
                self.panel.set_compact(self.prefs.get_str("view_mode") == "compact")
            except Exception as exc:  # noqa: BLE001
                self.panel = None
                ui.toast(self, f"In-game panel unavailable: {exc}", "error", timeout=6)
                return
        try:
            self.panel.toggle()
            visible = bool(getattr(self.panel, "visible", True))
            self.ingame_button.set_label("Hide in-game" if visible else "Show in-game")
        except Exception as exc:  # noqa: BLE001
            ui.toast(self, f"In-game panel unavailable: {exc}", "error", timeout=6)


# --------------------------------------------------------------------------------------------------
# Item Trade Links page (ECO-07)
# --------------------------------------------------------------------------------------------------

# Categories and stat IDs correspond to the bundled trade definitions.
PHYSICAL_WEAPONS = {
    "Physical bow": "bow", "Physical crossbow": "crossbow", "Physical spear": "spear",
    "Physical quarterstaff": "warstaff", "Physical one-handed mace": "onemace",
    "Physical two-handed mace": "twomace", "Physical talisman": "talisman",
}
TRADE_PRESETS = {
    "Headhunter · uncorrupted": ("Belts", "Headhunter"),
    "Headhunter · corrupted": ("Belts", "Headhunter"),
    "Rarity boots": ("Rarity gear", ""),
    "Unidentified Prism of Belief": ("Gamble", "Prism of Belief"),
    "Guiding Palm (legacy)": ("Gamble", "Guiding Palm"),
    **{name: ("Gamble", name) for name in ("Guiding Palm of the Eye", "Guiding Palm of the Heart",
                                          "Guiding Palm of the Mind")},
    **{name: ("Weapons", "") for name in PHYSICAL_WEAPONS},
}


def prepared_query(name, league, level=26):
    from core.trade import TradeQuery
    group, unique = TRADE_PRESETS[name]
    q = TradeQuery(league=league)
    if unique:
        q.name = unique
        q.set_option("rarity", "unique")
        if unique == "Guiding Palm":
            q.disc = "legacy"
        if unique == "Headhunter":
            q.set_option("corrupted", "true" if name.endswith("· corrupted") else "false")
            if name.endswith("· corrupted"):
                q.add_weighted({"implicit.stat_3917489142": 1, "implicit.stat_1416292992": 10}, min=1)
                q.sort = {"statgroup.0": "desc"}
        if unique == "Prism of Belief":
            q.set_option("identified", "false")
    elif group == "Weapons":
        q.set_option("category", "weapon." + PHYSICAL_WEAPONS[name])
        q.set_option("rarity", "nonunique")
        q.set_range("lvl", max=level)
        q.set_range("pdps", min=1)
        q.sort = {"pdps": "desc"}
    else:
        q.set_option("category", "armour.boots")
        q.add_weighted({"explicit.stat_3917489142": 1, "pseudo.pseudo_total_elemental_resistance": 0.25,
                        "pseudo.pseudo_increased_movement_speed": 0.5}, min=1)
        q.sort = {"statgroup.0": "desc"}
    return q


class ItemTradeLinkPage(ui.Page):
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        from core import trade
        self.trade = trade
        self.saved = trade.SavedSearches(ctx.db)
        self.data: Any = None
        self.item: Any = None
        self.query: Any = None
        self.token = ui.Token()

        self.league_menu = ui.dropdown([("", "Loading leagues…")], 0, lambda _v: self._rebuild_link(), width=220)
        self.league_menu.set_sensitive(False)
        read = ui.button("Read clipboard", self.read_clipboard, kind="primary", icon_name="edit-paste-symbolic")
        manage = ui.button("All saved links", lambda: ctx.open_tool("Custom Trade Links"), icon_name="folder-symbolic")
        super().__init__(toolbar=ui.Toolbar(self.league_menu, end=[manage, read]))
        self.connect("map", lambda *_: manage.set_visible(getattr(ctx.app, "interface_mode", "advanced") != "beginner"))
        self.fresh = self.add(ui.StaleBanner("bundled", None, on_refresh=lambda: self.load_data(force=True)))
        self.fresh.set_visible(False)

        # left: item
        frame, self.view = _text_area("Paste the item text copied with Ctrl+C", 150)
        self.view.get_buffer().connect("changed", lambda *_: self._parse_debounced(None))
        self._parse_debounced = ui.Debouncer(250, lambda _x: self._parse())
        self.card = ui.ItemCard(None, width=330)
        self.card.set_halign(Gtk.Align.CENTER)
        self.parse_note = ui.label("Copy an item in game (Ctrl+C), then Read clipboard — or paste its text here.",
                                   "mt-dim", wrap=True)
        left = ui.Card(frame, self.parse_note, self.card, title="Copied item")
        left.set_size_request(380, -1)

        # right: link
        self.name_entry = _entry(placeholder="Link name")
        self.folder_entry = _entry(ITEM_LINK_FOLDER, "Folder (use / for sub-folders)")
        self.describe = ui.label("", "mt-muted", wrap=True)
        self.url_label = ui.label("", "mt-mono mt-caption", selectable=True, wrap=True)
        self.url_label.set_wrap_mode(Pango.WrapMode.CHAR)
        self.save_button = ui.button("Save to quick access", self.save_link, kind="primary", icon_name="starred-symbolic")
        self.open_button = ui.button("Open in browser", lambda: open_in_browser(self, self.query.url()) if self.query else None,
                                     icon_name="web-browser-symbolic")
        self.copy_button = ui.CopyButton(lambda: self.query.url() if self.query else "", "Copy link")
        buttons = ui.hbox(8)
        for b in (self.save_button, self.open_button, self.copy_button):
            buttons.append(b)
        form = ui.vbox(10)
        form.append(_field("Name", self.name_entry))
        form.append(_field("Folder", self.folder_entry, "Saved links appear in Custom Trade Links and Favourites."))
        form.append(ui.kicker("Search"))
        form.append(self.describe)
        form.append(ui.well(self.url_label))
        form.append(buttons)
        self.link_states = ui.StateStack(form)
        self.link_states.show_empty("No item yet", "The trade search is built from the copied item: name and base for "
                                    "uniques, relaxed minimum rolls for the other modifiers.", icon_name="emblem-shared-symbolic")
        right = ui.Card(self.link_states, title="Trade link")
        right.set_hexpand(True)
        row = ui.hbox(12)
        row.append(left)
        row.append(right)

        self.table = ui.DataTable([
            ui.Column("name", "Name", expand=True),
            ui.Column("folder", "Folder", width=150),
            ui.Column("league", "League", width=150),
            ui.Column("updated", "Saved", format=lambda v: ui.format_since(v, short=True), width=80),
        ], sort=("updated", True), empty_text="No item links saved yet", min_height=160,
            on_activate=lambda r: open_in_browser(self, r["obj"].url))
        actions = ui.hbox(6)
        actions.append(ui.button("Open", self._open_selected, small=True, icon_name="web-browser-symbolic"))
        actions.append(ui.CopyButton(lambda: (self.table.selected or {}).get("obj").url if self.table.selected else "",
                                     "Copy link", small=True))
        actions.append(ui.button("Delete", self._delete_selected, kind="flat", small=True))
        saved_card = ui.Card(self.table, actions, title="Saved item links", subtitle="Newest first · double-click opens")
        content = ui.vbox(12)
        content.append(self._preset_browser())
        content.append(row)
        content.append(saved_card)
        self.add(ui.scrolled(content))
        self._refresh_saved()
        self._set_link_sensitive(False)
        self.load_data()

    def _preset_browser(self):
        rows = ui.vbox(4)
        level = Gtk.SpinButton.new_with_range(1, 100, 1)
        level.set_value(26)

        def launch(name, keep=False, database=False):
            from urllib.parse import quote
            if database:
                unique = TRADE_PRESETS[name][1]
                if unique:
                    open_in_browser(self, "https://poe2db.tw/us/" + quote(unique.replace(" ", "_")))
                return
            url = prepared_query(name, self.league_menu.get_value() or self.trade.DEFAULT_LEAGUE,
                                 level.get_value_as_int()).url()
            open_in_browser(self, url)
            if not keep and isinstance(self.get_root(), Gtk.Window):
                self.get_root().set_visible(False)

        def filter_rows(term):
            ui.clear(rows)
            for name, (group, unique) in TRADE_PRESETS.items():
                if term.casefold() not in f"{group} {name}".casefold():
                    continue
                button = ui.button(f"{group} · {name}", lambda n=name: launch(n), kind="flat")
                gesture = Gtk.GestureClick(button=0)
                gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
                def click(g, count, x, y, n=name, u=unique):
                    shifted = bool(g.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK)
                    if g.get_current_button() == 3 or (shifted and u):
                        g.set_state(Gtk.EventSequenceState.CLAIMED)
                        launch(n, keep=True, database=shifted and bool(u))
                gesture.connect("pressed", click)
                button.add_controller(gesture)
                rows.append(button)
            if rows.get_first_child() is None:
                rows.append(ui.caption("No matching presets"))
        find = ui.search_entry("Find an item or category", filter_rows)
        filter_rows("")
        return ui.Card(find, ui.form_row("Maximum required weapon level", level), rows,
                       title="Trade presets", subtitle="Click to open and hide. Right-click keeps this page open. Shift-click a unique for PoE2DB.")

    def load_data(self, force: bool = False) -> None:
        self.fresh.set_busy(True)
        trade = self.trade
        ui.run_async(lambda: trade.TradeData.load(force=force), self._data_loaded, self._data_failed)

    def _data_loaded(self, data: Any) -> None:
        self.data = data
        self.fresh.set_busy(False)
        self.fresh.set_visible(True)
        leagues = data.league_ids() or [self.trade.DEFAULT_LEAGUE]
        current = self.league_menu.get_value() or data.default_league()
        self.league_menu.set_options([(l, l) for l in leagues], current if current in leagues else leagues[0])
        self.league_menu.set_sensitive(True)
        ds = data.datasets.get("stats")
        if data.offline:
            self.fresh.set_state("bundled", getattr(ds, "fetched_at", None))
        else:
            stale = any(getattr(d, "stale", False) for d in data.datasets.values())
            self.fresh.set_state("cache" if stale else "live", getattr(ds, "fetched_at", None),
                                 error=next((d.error for d in data.datasets.values() if getattr(d, "error", None)), None))
        self._rebuild_link()

    def _data_failed(self, error: Exception) -> None:
        self.fresh.set_busy(False)
        self.fresh.set_visible(True)
        self.fresh.update(f"Trade data unavailable: {error}", "Links cannot be built until the bundled data loads.", "error")

    def read_clipboard(self) -> None:
        def work():
            from core import clipboard
            return clipboard.read_clipboard(source="manual")

        def done(read):
            if read.kind == "item":
                _set_buffer(self.view, read.text)
                self._parse()
            else:
                self.parse_note.set_text(read.prompt or "No item on the clipboard. Paste the text instead.")
        ui.run_async(work, done, lambda e: self.parse_note.set_text(f"Clipboard unavailable ({e}). Paste the text instead."))

    def _parse(self) -> None:
        from core.item import try_parse_item
        text = _buffer_text(self.view)
        item = try_parse_item(text) if text.strip() else None
        self.item = item
        self.card.set_item(item)
        if item is None:
            self.parse_note.set_text("Not an item copy yet." if text.strip() else
                                     "Copy an item in game (Ctrl+C), then Read clipboard — or paste its text here.")
            self.query = None
            self.link_states.show_empty("No item yet", "Paste or read an item to build its trade search.",
                                        icon_name="emblem-shared-symbolic")
            self._set_link_sensitive(False)
            return
        self.parse_note.set_text(f"{item.rarity} {item.item_class or ''}".strip())
        self.name_entry.set_text(item_link_name(item))
        self._rebuild_link()

    def _rebuild_link(self) -> None:
        if self.item is None:
            return
        if self.data is None:
            self.link_states.show_loading("Loading trade data…", "Stat ids and leagues (cached / bundled)")
            return
        league = self.league_menu.get_value() or self.data.default_league()
        try:
            self.query = self.trade.build_query(self.item, self.data, league=league)
        except Exception as exc:  # noqa: BLE001
            self.query = None
            self.link_states.show_error("Could not build a trade search", str(exc), on_retry=self._rebuild_link)
            self._set_link_sensitive(False)
            return
        self.describe.set_text(self.query.describe() or "Search by item type")
        self.url_label.set_text(self.query.url())
        self.link_states.show_content()
        self._set_link_sensitive(True)

    def _set_link_sensitive(self, on: bool) -> None:
        for b in (self.save_button, self.open_button, self.copy_button):
            b.set_sensitive(on)

    def save_link(self) -> None:
        if self.query is None:
            return
        name = self.name_entry.get_text().strip() or (item_link_name(self.item) if self.item else "")
        try:
            saved = self.saved.add(name, query=self.query, folder=normalize_folder(self.folder_entry.get_text()))
        except ValueError as exc:
            ui.toast(self, str(exc), "error")
            return
        self._refresh_saved()
        ui.toast(self, f"Saved “{saved.name}” to {saved.folder or 'quick access'}", "success",
                 action=(("Open list", lambda: self.ctx.open_tool("Custom Trade Links"))
                         if getattr(self.ctx.app, "interface_mode", "advanced") != "beginner" else None))

    def _refresh_saved(self) -> None:
        rows = [s for s in self.saved.list() if s.kind == "search" and s.query]
        self.table.set_rows([{"name": s.name, "folder": s.folder or "Unfiled", "league": s.league, "updated": s.updated,
                              "obj": s} for s in rows])

    def _open_selected(self) -> None:
        row = self.table.selected
        if row is None:
            ui.toast(self, "Select a saved link first", "info")
            return
        open_in_browser(self, row["obj"].url)

    def _delete_selected(self) -> None:
        row = self.table.selected
        if row is None:
            ui.toast(self, "Select a saved link first", "info")
            return
        s = row["obj"]
        ui.confirm(self, "Delete link?", f"“{s.name}” will be removed.",
                   lambda: (self.saved.delete(s.id), self._refresh_saved()), confirm_label="Delete", destructive=True)


# --------------------------------------------------------------------------------------------------
# Custom Trade Links page (ECO-08)
# --------------------------------------------------------------------------------------------------

class CustomTradeLinksPage(ui.Page):
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        from core import trade
        self.trade = trade
        self.saved = trade.SavedSearches(ctx.db)
        self.prefs = _prefs()
        self.folder = ALL_FOLDERS
        self.needle = ""
        self.leagues: list[str] = []

        self.search = ui.search_entry("Search links", self._search_changed, width=220)
        self.league_menu = ui.dropdown([("", "Open in saved league")], 0, width=210)
        self.league_menu.set_tooltip_text("Re-point stored trade queries at another league when opening")
        add = ui.button("Add link", self.add_dialog, kind="primary", icon_name="list-add-symbolic")
        new_folder = ui.button("New folder", self.new_folder_dialog, icon_name="folder-new-symbolic")
        export = ui.button("Export", self.export_links, icon_name="document-save-symbolic",
                           kind="flat")
        imp = ui.button("Import", self.import_dialog, icon_name="document-open-symbolic", kind="flat")
        super().__init__(toolbar=ui.Toolbar(self.search, self.league_menu, end=[imp, export, new_folder, add]))

        self.nav = ui.NavList([], self._folder_selected)
        folder_actions = ui.hbox(4)
        folder_actions.append(ui.icon_button("folder-new-symbolic", self.new_folder_dialog, "New sub-folder"))
        folder_actions.append(ui.icon_button("document-edit-symbolic", self.rename_folder_dialog, "Rename / move folder"))
        folder_actions.append(ui.icon_button("user-trash-symbolic", self.delete_folder, "Delete folder"))
        side = ui.vbox(8)
        side.append(ui.kicker("Folders"))
        side.append(ui.scrolled(self.nav, min_height=200))
        side.append(folder_actions)
        side.append(ui.label("Drag a link onto a folder to move it; drag within a folder to reorder.", "mt-dim", wrap=True))

        self.list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list_box.add_css_class("mt-list")
        self.main_title = ui.label("All links", "mt-h2")
        self.main_sub = ui.label("", "mt-caption")
        self.states = ui.StateStack(ui.scrolled(self.list_box, min_height=320))
        main = ui.vbox(8)
        head = ui.vbox(2)
        head.append(self.main_title)
        head.append(self.main_sub)
        main.append(head)
        main.append(self.states)
        main.set_hexpand(True)
        self.add(ui.TwoPane(side, ui.Card(main), side_width=260))
        self.add(_coverage_note("Links are stored locally (shared with Item Trade Links). Trade searches saved from a "
                                "query can be re-opened in another league; server search ids stay league-bound."))
        self.refresh()
        ui.run_async(lambda: self.trade.TradeData.bundled().league_ids(), self._leagues_loaded, lambda _e: None)

    # ---- data
    def _leagues_loaded(self, leagues: list[str]) -> None:
        self.leagues = leagues
        self.league_menu.set_options([("", "Open in saved league")] + [(l, f"Open in {l}") for l in leagues], 0)

    def _stored_folders(self) -> list[str]:
        return [normalize_folder(f) for f in self.prefs.get_list("link_folders") if normalize_folder(f)]

    def _all_folders(self) -> list[str]:
        return [p for p, _n, _d in folder_tree([*self.saved.folders(), *self._stored_folders()])]

    def refresh(self) -> None:
        links = self.saved.list()
        counts: dict[str, int] = {}
        for s in links:
            counts[s.folder] = counts.get(s.folder, 0) + 1
        self.nav.clear_items()
        row = self.nav.add_item(ALL_FOLDERS, "All links", str(len(links)), icon_name="view-list-symbolic")
        row = self.nav.add_item("", "Unfiled", str(counts.get("", 0)) if counts.get("") else None,
                                icon_name="folder-symbolic")
        self._attach_folder_drop(row, "")
        for path, name, depth in folder_tree([*self.saved.folders(), *self._stored_folders()]):
            total = sum(c for f, c in counts.items() if in_folder(f, path))
            row = self.nav.add_item(path, ("    " * depth) + name, str(total) if total else None,
                                    icon_name="folder-symbolic", tooltip=path)
            self._attach_folder_drop(row, path)
        if self.folder not in self.nav.keys:
            self.folder = ALL_FOLDERS
        self.nav.select(self.folder)
        self._render(links)

    def _render(self, links: list | None = None) -> None:
        links = self.saved.list() if links is None else links
        needle = self.needle
        shown = [s for s in links if in_folder(s.folder, self.folder, recursive=self.folder != "")
                 and (not needle or needle in s.name.casefold() or needle in s.url.casefold() or needle in s.folder.casefold())]
        if self.folder not in (ALL_FOLDERS,):
            shown.sort(key=lambda s: (s.folder != self.folder, s.folder.casefold(), s.position, s.id))
        self.main_title.set_text("All links" if self.folder == ALL_FOLDERS else folder_name(self.folder))
        reorder = self.folder != ALL_FOLDERS and not needle
        self.main_sub.set_text(f"{len(shown)} link{'s' if len(shown) != 1 else ''}"
                               + (" · drag to reorder" if reorder and len(shown) > 1 else "")
                               + (f" · in {self.folder}" if self.folder not in (ALL_FOLDERS, "") and "/" in self.folder else ""))
        ui.clear(self.list_box)
        if not links:
            self.states.show_empty("No saved links yet", "Add a trade search URL (or any web link), or save one from "
                                   "Item Trade Links.", icon_name="emblem-shared-symbolic",
                                   action=ui.button("Add link", self.add_dialog, kind="primary"))
            return
        if not shown:
            self.states.show_empty("Nothing here", "No links match the search." if needle else "This folder is empty — "
                                   "drag links onto it or add one.", icon_name="folder-symbolic",
                                   action=ui.button("Add link here", self.add_dialog))
            return
        for s in shown:
            self.list_box.append(self._link_row(s, reorder and s.folder == self.folder))
        self.states.show_content()

    def _link_row(self, s: Any, draggable: bool) -> Gtk.Widget:
        row = Gtk.ListBoxRow(activatable=False)
        box = ui.hbox(10, margin=8)
        handle = ui.icon("list-drag-handle-symbolic" if draggable else "emblem-shared-symbolic", 16, "mt-dim")
        box.append(handle)
        text = ui.vbox(2)
        text.set_hexpand(True)
        title = ui.hbox(8)
        title.append(ui.label(s.name, "mt-strong", ellipsize=True))
        title.append(ui.badge(link_kind_label(s.kind), "accent" if s.kind == "search" else "neutral"))
        if s.league:
            title.append(ui.badge(s.league, "plain"))
        text.append(title)
        sub = s.url if self.folder == s.folder else f"{s.folder or 'Unfiled'} · {s.url}"
        text.append(ui.label(sub, "mt-dim mt-caption", ellipsize=True, tooltip=s.url))
        box.append(text)
        box.append(ui.button("Open", lambda s=s: self.open_link(s), small=True, icon_name="web-browser-symbolic"))
        box.append(ui.CopyButton(lambda s=s: self._link_url(s), "", icon_only=True, small=True, tooltip="Copy link"))
        box.append(ui.icon_button("document-edit-symbolic", lambda s=s: self.edit_dialog(s), "Edit", small=True))
        box.append(ui.icon_button("user-trash-symbolic", lambda s=s: self.delete_link(s), "Delete", small=True))
        row.set_child(box)
        row.link = s  # type: ignore[attr-defined]
        source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        source.connect("prepare", lambda _src, _x, _y, sid=s.id: Gdk.ContentProvider.new_for_value(str(sid)))
        row.add_controller(source)
        if draggable:
            target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
            target.connect("drop", lambda _t, value, _x, y, target_id=s.id, r=row: self._drop_on_row(value, target_id, y, r))
            row.add_controller(target)
        return row

    def _attach_folder_drop(self, row: Gtk.Widget, folder: str) -> None:
        target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
        target.connect("drop", lambda _t, value, _x, _y, f=folder: self._drop_on_folder(value, f))
        row.add_controller(target)

    def _drop_on_row(self, value: Any, target_id: int, y: float, row: Gtk.Widget) -> bool:
        try:
            moved = int(value)
        except (TypeError, ValueError):
            return False
        if moved == target_id:
            return False
        moved_link = self.saved.get(moved)
        if moved_link is None:
            return False
        if moved_link.folder != self.folder:
            self.saved.update(moved, folder=self.folder)
        ids = [s.id for s in self.saved.list(self.folder)]
        after = y > row.get_height() / 2
        self.saved.reorder(self.folder, reorder_ids(ids, moved, target_id, after))
        self.refresh()
        return True

    def _drop_on_folder(self, value: Any, folder: str) -> bool:
        try:
            moved = int(value)
        except (TypeError, ValueError):
            return False
        link = self.saved.get(moved)
        if link is None or link.folder == folder:
            return False
        self.saved.update(moved, folder=folder)
        self.refresh()
        ui.toast(self, f"Moved “{link.name}” to {folder or 'Unfiled'}", "success")
        return True

    # ---- navigation
    def _folder_selected(self, key: Any) -> None:
        self.folder = key
        self._render()

    def _search_changed(self, text: str) -> None:
        self.needle = text.casefold().strip()
        self._render()

    # ---- link actions
    def _link_url(self, s: Any) -> str:
        league = self.league_menu.get_value()
        return s.open_url(league or None)

    def open_link(self, s: Any) -> None:
        open_in_browser(self, self._link_url(s))

    def _link_form(self, s: Any = None) -> tuple[Gtk.Widget, Callable[[], tuple[str, str, str]]]:
        name = _entry(s.name if s else "", "e.g. Cheap life rings")
        url = _entry(s.url if s else "", "https://www.pathofexile.com/trade2/search/poe2/…")
        default_folder = s.folder if s else ("" if self.folder == ALL_FOLDERS else self.folder)
        folders = [("", "Unfiled")] + [(f, f) for f in self._all_folders()]
        folder_menu = ui.dropdown(folders, default_folder if default_folder in [f for f, _ in folders] else "", width=260,
                                  searchable=True)
        detected = ui.label("", "mt-dim", wrap=True)

        def detect(*_):
            link = self.trade.parse_trade_url(url.get_text().strip())
            detected.set_text(f"{link_kind_label(link.kind)} · {link.league}" if link else
                              ("Any web link is fine too." if url.get_text().strip() else ""))
        url.connect("changed", detect)
        detect()
        body = ui.vbox(10)
        body.append(_field("Name", name))
        body.append(_field("URL", url))
        body.append(detected)
        body.append(_field("Folder", folder_menu))
        return body, lambda: (name.get_text(), url.get_text(), folder_menu.get_value() or "")

    def add_dialog(self) -> None:
        body, values = self._link_form()

        def submit():
            name, url, folder = values()
            if not url.strip():
                raise ValueError("Enter a URL")
            s = self.saved.add(name, url=url, folder=folder)
            self.refresh()
            ui.toast(self, f"Saved “{s.name}”", "success")
        form_dialog(self, "Add trade link", body, submit, submit_label="Save link", width=520)

    def edit_dialog(self, s: Any) -> None:
        body, values = self._link_form(s)

        def submit():
            name, url, folder = values()
            changed_url = url.strip() != s.url
            self.saved.update(s.id, name=name, folder=folder, url=url if changed_url else None)
            self.refresh()
        form_dialog(self, "Edit link", body, submit, width=520,
                    subtitle="Changing the URL replaces a stored query with the plain link." if s.query else None)

    def delete_link(self, s: Any) -> None:
        def go():
            self.saved.delete(s.id)
            self.refresh()
            ui.toast(self, f"Deleted “{s.name}”", "info", action=("Undo", lambda: self._restore(s)))
        ui.confirm(self, "Delete link?", f"“{s.name}” will be removed.", go, confirm_label="Delete", destructive=True)

    def _restore(self, s: Any) -> None:
        query = self.trade.TradeQuery.from_dict(s.query) if s.query else None
        self.saved.add(s.name, url=s.url if query is None else None, query=query, folder=s.folder, league=s.league or None)
        self.refresh()

    # ---- folder actions
    def new_folder_dialog(self) -> None:
        parent = "" if self.folder == ALL_FOLDERS else self.folder
        name = _entry(placeholder="Folder name")
        body = _field("Name" + (f" (inside {parent})" if parent else ""), name, "Use / to create nested folders at once.")

        def submit():
            leaf = normalize_folder(name.get_text())
            if not leaf:
                raise ValueError("Enter a folder name")
            path = normalize_folder(f"{parent}/{leaf}" if parent else leaf)
            if path in self._all_folders():
                raise ValueError("That folder already exists")
            self.prefs.set("link_folders", [*self._stored_folders(), path])
            self.folder = path
            self.refresh()
        form_dialog(self, "New folder", body, submit, submit_label="Create")

    def rename_folder_dialog(self) -> None:
        if self.folder in (ALL_FOLDERS, ""):
            ui.toast(self, "Select a folder to rename", "info")
            return
        old = self.folder
        path = _entry(old)
        body = _field("Folder path", path, "Rename it, or change the path to move it (with its sub-folders).")

        def submit():
            new = normalize_folder(path.get_text())
            if new != old and new in self._all_folders():
                raise ValueError("A folder with that path already exists")
            rename_folder_tree(self.saved, old, new)
            self.prefs.set("link_folders", rename_folder_list(self._stored_folders(), old, new))
            self.folder = new
            self.refresh()
        form_dialog(self, "Rename folder", body, submit, submit_label="Rename")

    def delete_folder(self) -> None:
        if self.folder in (ALL_FOLDERS, ""):
            ui.toast(self, "Select a folder to delete", "info")
            return
        folder = self.folder
        inside = [s for s in self.saved.list() if in_folder(s.folder, folder)]
        parent = folder_parent(folder)

        def go():
            for s in inside:
                rest = s.folder[len(folder):].lstrip("/")
                self.saved.update(s.id, folder=normalize_folder(f"{parent}/{rest}" if rest else parent))
            self.prefs.set("link_folders", [f for f in self._stored_folders() if not in_folder(f, folder)])
            self.folder = parent or ALL_FOLDERS
            self.refresh()
        body = (f"Its {len(inside)} link{'s' if len(inside) != 1 else ''} move to {parent or 'Unfiled'}." if inside
                else "The folder is empty.")
        ui.confirm(self, f"Delete folder “{folder_name(folder)}”?", body, go, confirm_label="Delete", destructive=True)

    # ---- import / export
    def export_links(self) -> None:
        payload = json.dumps({"format": "poe2mt-trade-links", "version": 1, "links": self.saved.export(),
                              "folders": self._stored_folders()}, ensure_ascii=False, indent=1)
        if ui.copy_text(self, payload):
            ui.toast(self, f"{len(self.saved.export())} links copied to the clipboard as JSON", "success")
        else:
            ui.toast(self, "Clipboard unavailable", "error")

    def import_dialog(self) -> None:
        frame, view = _text_area("Paste exported JSON", 180)
        body = ui.vbox(8)
        body.append(frame)
        body.append(ui.label("Paste the JSON produced by Export (or a list of {name, url, folder}). Links are added; "
                             "nothing is replaced.", "mt-dim", wrap=True))

        def submit():
            try:
                data = json.loads(_buffer_text(view))
            except ValueError:
                raise ValueError("That is not valid JSON") from None
            rows = data.get("links") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                raise ValueError("No links found in that JSON")
            added = self.saved.import_(rows)
            if isinstance(data, dict) and isinstance(data.get("folders"), list):
                self.prefs.set("link_folders", sorted({*self._stored_folders(),
                                                       *(normalize_folder(f) for f in data["folders"] if normalize_folder(f))}))
            self.refresh()
            ui.toast(self, f"Imported {added} of {len(rows)} links", "success" if added else "warning")
        form_dialog(self, "Import links", body, submit, submit_label="Import", width=520)


# --------------------------------------------------------------------------------------------------
# Background registration: Ctrl+C copies register items even while the Stash Overlay page is closed
# --------------------------------------------------------------------------------------------------



def register_copy(db: sqlite3.Connection, prefs: Mapping[str, Any], league: str, text: str) -> RegisteredItem | None:
    """GTK-free core of ``handle_copy``: register ``text`` when registration is on and it is an item."""
    if capture_mode(prefs) != "register" or not league:
        return None
    from core.item import try_parse_item
    item = try_parse_item(text)
    if item is None:
        return None
    reg, _created = RegistrationStore(db).register(league, item)
    return reg


# --------------------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------------------

_PAGES = {"Inventory Value": InventoryValuePage, "Stash Overlay": StashOverlayPage,
          "Item Trade Links": ItemTradeLinkPage, "Custom Trade Links": CustomTradeLinksPage}


def build(ctx: Any, key: str) -> Gtk.Widget:
    try:
        return _PAGES[key](ctx)
    except storage.SchemaTooNewError as exc:
        return ui.error_view("Stash data was written by a newer version", str(exc))
    except storage.MigrationError as exc:
        return ui.error_view("Could not open the stash database", str(exc), detail=getattr(exc, "backup", None))
