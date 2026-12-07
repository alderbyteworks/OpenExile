"""PoE2 in-game search regex: builder catalogs, compiler, optimiser, evaluator and preset store.

GTK-free, stdlib + ``core.gamedata`` + ``core.storage``.  Used by ``tools/regex.py`` (RGX-01..03, AUX-05).

Game search dialect (what the stash / vendor / inventory search box understands):

* The whole item text is searched, case-insensitively.
* Space-separated terms must *all* match (AND).  A term in double quotes may contain spaces.
* Inside a term ``a|b`` is OR, ``.`` ``*`` ``+`` ``?`` ``[]`` ``()`` ``\\d`` behave like a regular
  expression, and a leading ``!`` negates the whole term (``"!a|b"`` = neither a nor b).
* The field holds at most ``field_limit()`` characters (250, see ``data/regex/manifest.json``).

Pipeline (spec 5.2)::

    BuilderModel --(catalog: option -> modifier text templates)--> wanted / unwanted lines
      --(optimiser: shortest substring unique against the builder's text universe, set cover,
         common prefix/suffix factoring, numeric ranges)--> Terms --> expression --> validation

Everything is deterministic: the same model + catalog revision always yields the same expression,
which is what lets a saved preset be reopened unchanged.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "regex"
BUILDERS = ("Campaign", "Vendor", "Waystone", "Tablet", "Relic")
SPECIAL = frozenset("\\.^$*+?{}[]|()")
DEFAULT_FIELD_LIMIT = 250
SLOTS = 10                     # slots per profile (#1..#10, Shift+1..Shift+0 in the overlay)

__all__ = [
    "BUILDERS", "SLOTS", "field_limit", "dialect", "escape", "int_range", "at_least", "number_regex",
    "atoms", "compress", "cover", "value_fragment", "range_fragment", "Option", "FilterGroup",
    "NumberSpec", "Catalog", "load_catalog", "BuilderModel", "Term", "CompileResult", "compile_model",
    "parse_expression", "evaluate", "validate_expression", "legacy_expression", "model_from_legacy",
    "compile_literal",
    "Preset", "PresetStore", "SlotOccupied", "RegexError",
]


class RegexError(ValueError):
    """Invalid input to the compiler (bad custom term, unknown builder ...)."""


# ==================================================================================================
# Dialect
# ==================================================================================================
@lru_cache(maxsize=1)
def dialect() -> Mapping[str, Any]:
    """``data/regex/manifest.json`` (field limit, verification notes).  Missing file -> defaults."""
    try:
        data = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("field_limit", DEFAULT_FIELD_LIMIT)
    return data


def field_limit() -> int:
    try:
        return int(dialect().get("field_limit", DEFAULT_FIELD_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_FIELD_LIMIT


def escape(text: str) -> str:
    """Escape regex metacharacters (the game dialect uses the usual set)."""
    return "".join("\\" + c if c in SPECIAL else c for c in text)


# ==================================================================================================
# Numbers
# ==================================================================================================
def _cls(a: int, b: int) -> str:
    if a == b:
        return str(a)
    if (a, b) == (0, 9):
        return r"\d"
    if b == a + 1:
        return f"[{a}{b}]"
    return f"[{a}-{b}]"


def _digits(n: int) -> str:
    return r"\d" * n if n <= 2 else r"\d{%d}" % n


def _same_len(a: str, b: str) -> list[str]:
    """Patterns matching every integer string between a and b (same length, a <= b)."""
    if a == b:
        return [a]
    if len(a) == 1:
        return [_cls(int(a), int(b))]
    if a[0] == b[0]:
        return [a[0] + p for p in _same_len(a[1:], b[1:])]
    n = len(a) - 1
    out: list[str] = []
    lo_full = a[1:] == "0" * n
    hi_full = b[1:] == "9" * n
    start = int(a[0]) if lo_full else int(a[0]) + 1
    end = int(b[0]) if hi_full else int(b[0]) - 1
    if not lo_full:
        out += [a[0] + p for p in _same_len(a[1:], "9" * n)]
    if start <= end:
        out.append(_cls(start, end) + _digits(n))
    if not hi_full:
        out += [b[0] + p for p in _same_len("0" * n, b[1:])]
    return out


def int_range(lo: int, hi: int) -> Optional[str]:
    """Regex alternation matching exactly the integers lo..hi (when delimited on both sides)."""
    lo, hi = max(0, int(lo)), int(hi)
    if hi < lo:
        return None
    parts: list[str] = []
    a = lo
    while a <= hi:
        top = 10 ** len(str(a)) - 1
        b = min(hi, top)
        parts += _same_len(str(a), str(b))
        a = b + 1
    return "|".join(parts)


def at_least(n: int) -> str:
    """Regex matching any integer >= n when only the left edge of the number is delimited.

    A longer number always contains a match of the extra ``\\d{k}`` alternative; a suffix of a number is
    never larger than the number, so an unanchored match can only over-approve numbers that are >= n."""
    n = int(n)
    if n <= 1:
        return r"\d" if n <= 0 else "[1-9]"
    length = len(str(n))
    parts = _same_len(str(n), "9" * length)
    if n != 10 ** (length - 1):
        parts.append(_digits(length + 1))
    return "|".join(parts)


def number_regex(value: int, cap: Optional[int] = None) -> str:
    """Shortest of ``at_least(value)`` and ``int_range(value, cap)`` (cap = highest possible roll)."""
    open_ended = at_least(value)
    if cap is not None and cap >= value:
        capped = int_range(value, cap)
        if capped is not None and len(capped) < len(open_ended):
            return capped
    return open_ended


def _group(rx: str) -> str:
    return f"({rx})" if "|" in rx else rx


# ==================================================================================================
# Alternation factoring
# ==================================================================================================
def atoms(rx: str) -> list[str]:
    """Split a regex fragment into atoms (escape, class, group, char) with their quantifier."""
    out: list[str] = []
    i = 0
    while i < len(rx):
        c = rx[i]
        if c == "\\":
            tok, i = rx[i:i + 2], i + 2
        elif c == "[":
            j = i + 1
            while j < len(rx) and rx[j] != "]":
                j += 2 if rx[j] == "\\" else 1
            tok, i = rx[i:j + 1], j + 1
        elif c == "(":
            depth, j = 0, i
            while j < len(rx):
                if rx[j] == "\\":
                    j += 2
                    continue
                if rx[j] == "(":
                    depth += 1
                elif rx[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            tok, i = rx[i:j + 1], j + 1
        else:
            tok, i = c, i + 1
        if i < len(rx) and rx[i] in "*+?":
            tok, i = tok + rx[i], i + 1
        elif i < len(rx) and rx[i] == "{":
            j = rx.find("}", i)
            if j > 0:
                tok, i = tok + rx[i:j + 1], j + 1
        out.append(tok)
    return out


def compress(alternatives: Iterable[str]) -> str:
    """Join alternatives with ``|``, factoring common prefixes / suffixes whenever that is shorter.

    ``["re res", "d res", "g res"]`` -> ``"(re|d|g) res"``."""
    alts = tuple(sorted({tuple(atoms(a)) for a in alternatives if a}))
    return _compress(alts)


@lru_cache(maxsize=8192)
def _compress(alts: tuple) -> str:
    plain = "|".join("".join(a) for a in alts)
    if len(alts) < 2:
        return plain
    best = plain
    for side in ("suffix", "prefix"):
        members_of: dict[tuple, set] = {}
        for a in alts:
            for k in range(1, len(a)):
                affix = a[-k:] if side == "suffix" else a[:k]
                members_of.setdefault(affix, set()).add(a)
        scored = []
        for affix, members in members_of.items():
            if len(members) < 2:
                continue
            saving = (len(members) - 1) * len("".join(affix)) - 2
            if saving > 0:
                scored.append((-saving, "".join(affix), affix, members))
        scored.sort(key=lambda s: (s[0], s[1]))
        for _, text, affix, members in scored[:4]:
            k = len(affix)
            heads = tuple(sorted(m[:-k] if side == "suffix" else m[k:] for m in members))
            inner = _compress(heads)
            grouped = f"({inner}){text}" if side == "suffix" else f"{text}({inner})"
            rest = tuple(a for a in alts if a not in members)
            if rest:
                candidate = _compress(tuple(sorted(rest + (tuple(atoms(grouped)),))))
            else:
                candidate = grouped
            if len(candidate) < len(best) or (len(candidate) == len(best) and candidate < best):
                best = candidate
    return best


# ==================================================================================================
# Fragment optimiser
# ==================================================================================================
MAX_FRAGMENT = 32
SLACK = 3


def _usable(s: str) -> bool:
    return bool(s.strip()) and "#" not in s and "\n" not in s and '"' not in s and not s.startswith("!")


def _candidates(line: str, blob: str) -> dict[str, int]:
    """Substrings of ``line`` that occur nowhere in ``blob`` -> escaped length.  Lengths up to the
    shortest such substring + SLACK, so the set cover can trade length for coverage."""
    found: dict[str, int] = {}
    best: Optional[int] = None
    n = len(line)
    for length in range(1, min(n, MAX_FRAGMENT) + 1):
        if best is not None and length > best + SLACK:
            break
        for i in range(n - length + 1):
            s = line[i:i + length]
            if s in found or not _usable(s) or s in blob:
                continue
            found[s] = len(escape(s))
            if best is None:
                best = length
    return found


@dataclass
class Cover:
    fragments: list[str]                   # escaped regex fragments, OR-able
    uncovered: list[str]                   # wanted lines that no fragment could single out
    collisions: dict[str, list[str]]       # uncovered line -> other lines it cannot be told apart from


def _literal_rx(line: str) -> str:
    return r"\d+".join(escape(part) for part in line.split("#"))


@lru_cache(maxsize=2048)
def _cover_cached(wanted: tuple, others: tuple) -> Cover:
    blob = "\n".join(others)
    candidates: dict[str, int] = {}
    uncovered: list[str] = []
    for w in wanted:
        found = _candidates(w, blob)
        if not found:
            uncovered.append(w)
        for s, cost in found.items():
            candidates.setdefault(s, cost)
    coverage = {s: frozenset(i for i, w in enumerate(wanted) if s in w) for s in candidates}
    remaining = {i for i, w in enumerate(wanted) if w not in uncovered}
    chosen: list[str] = []
    while remaining:
        pick = min(candidates, key=lambda s: (-len(coverage[s] & remaining) / (candidates[s] + 1),
                                               candidates[s], s))
        if not coverage[pick] & remaining:
            break
        chosen.append(pick)
        remaining -= coverage[pick]
    for s in sorted(chosen, key=lambda s: (-candidates[s], s)):          # drop redundant fragments
        rest = set().union(*(coverage[o] for o in chosen if o != s)) if len(chosen) > 1 else set()
        if coverage[s] <= rest:
            chosen.remove(s)
    fragments = [escape(s) for s in chosen]
    collisions: dict[str, list[str]] = {}
    for w in uncovered:
        fragments.append(_literal_rx(w))
        collisions[w] = [o for o in others if w in o][:3]
    return Cover(sorted(fragments), uncovered, collisions)


def cover(wanted: Iterable[str], universe: Iterable[str]) -> Cover:
    """Shortest set of fragments that together match every ``wanted`` line and no other universe line.

    Lines are lowercase text templates with ``#`` for numbers.  Fragments never span a ``#``, so they
    match the rolled text whatever the numbers are."""
    wanted_t = tuple(sorted({w.lower() for w in wanted if w}))
    wanted_set = set(wanted_t)
    others = tuple(sorted({u.lower() for u in universe} - wanted_set))
    return _cover_cached(wanted_t, others)


def _tails(others: Iterable[str], head: str) -> list[str]:
    """Text following every occurrence of ``head`` in the other lines."""
    out = []
    for o in others:
        start = o.find(head)
        while start >= 0:
            out.append(o[start + len(head):])
            start = o.find(head, start + 1)
    return out


def value_fragment(template: str, value: int, others: Iterable[str], *, cap: Optional[int] = None,
                   ranges_shown: bool = False) -> tuple[str, Optional[str]]:
    """Fragment matching ``template`` only when its first number is >= ``value``.

    Returns ``(regex, warning)``.  Candidates (shortest wins, each checked against ``others``):

    * suffix of the text before the number + number (``"rs [2-3]"``)
    * number + shortest unique continuation (``"(2[5-9]|30)% i"``)
    * number + short continuation + ``.*`` + a later unique piece (``"30% i.*mov"``)
    * with ``ranges_shown`` (the game prints ``2(1-3)``): number + ``\\(.*`` + unique later piece
    """
    t = template.lower()
    k = t.find("#")
    others = [o.lower() for o in others]
    if k < 0:
        raise RegexError(f"'{template}' has no number to compare")
    num = _group(number_regex(value, cap))
    before, rest = t[:k], t[k + 1:]
    stop = rest.find("#")
    literal_rest = rest if stop < 0 else rest[:stop]
    found: list[str] = []
    for i in range(1, len(before) + 1):                   # A: "...before" + number
        s = before[-i:]
        if not _usable(s):
            continue
        if not any(s + "#" in o for o in others):
            found.append(escape(s) + num)
            break
    if ranges_shown:
        tails = _tails(others, "#")
        best = None
        for length in range(2, 13):
            for a in range(0, len(rest) - length + 1):
                s = rest[a:a + length]
                if _usable(s) and not any(s in tail for tail in tails):
                    best = num + r"\(.*" + escape(s)
                    break
            if best:
                break
        if best:
            found.append(best)
    else:
        for i in range(1, len(literal_rest) + 1):           # B: number + continuation
            p = literal_rest[:i]
            if not any(("#" + p) in o for o in others):
                found.append(num + escape(p))
                break
        for i in range(1, min(4, len(literal_rest)) + 1):   # C: number + continuation .* piece
            p = literal_rest[:i]
            tails = _tails(others, "#" + p)
            done = False
            for length in range(2, 9):
                for a in range(i, len(rest) - length + 1):
                    s = rest[a:a + length]
                    if _usable(s) and not any(s in tail for tail in tails):
                        found.append(num + escape(p) + ".*" + escape(s))
                        done = True
                        break
                if done:
                    break
    if found:
        return min(found, key=lambda f: (len(f), f)), None
    fallback = num + escape(literal_rest[:16]) if not ranges_shown else num + r"\(.*" + escape(literal_rest[:16])
    return fallback, f"'{template}' could not be told apart from similar modifiers"


def range_fragment(template: str, lo: int, hi: int, others: Iterable[str]) -> tuple[str, Optional[str]]:
    """Fragment for a number delimited on both sides, e.g. ``Waystone (Tier #)`` with 13..16 ->
    ``r 1[3-6]\\)``."""
    t = template.lower()
    k = t.find("#")
    if k < 0:
        raise RegexError(f"'{template}' has no number")
    rx = int_range(lo, hi)
    if rx is None:
        raise RegexError(f"empty range {lo}..{hi}")
    num = _group(rx)
    before, after = t[:k], t[k + 1:k + 2]
    others = [o.lower() for o in others]
    for i in range(1, len(before) + 1):
        s = before[-i:]
        if _usable(s) and not any(s + "#" in o for o in others):
            return escape(s) + num + escape(after), None
    return escape(before) + num + escape(after), f"'{template}' is not unique in this data"


# ==================================================================================================
# Catalogs
# ==================================================================================================
@dataclass(frozen=True)
class Option:
    id: str
    label: str
    group: str
    texts: tuple[str, ...]                 # templates ("#" for numbers), original case
    cap: Optional[int] = None              # highest roll of the first number, when known
    affix: str = ""                        # PREFIX / SUFFIX / IMPLICIT (gamedata options)
    detail: str = ""                       # tooltip (tier ranges)
    negate: bool = False                   # filter option emitted as "!..."

    @property
    def has_value(self) -> bool:
        return any("#" in t for t in self.texts)


@dataclass(frozen=True)
class FilterGroup:
    id: str
    title: str
    options: tuple[Option, ...]


@dataclass(frozen=True)
class NumberSpec:
    id: str
    label: str
    template: str
    kind: str                              # "range" | "at_least"
    low: int = 0
    high: int = 100
    hint: str = ""


@dataclass
class Catalog:
    builder: str
    title: str
    subtitle: str
    groups: list[tuple[str, list[Option]]]          # modifier groups in display order
    options: dict[str, Option]
    filters: list[FilterGroup]
    numbers: list[NumberSpec]
    universe: tuple[str, ...]
    defaults: dict
    source: str                                     # "Bundled game data 0.5.5.10, fetched ..." / data note
    warnings: list[str] = field(default_factory=list)

    def option(self, option_id: str) -> Optional[Option]:
        found = self.options.get(option_id)
        if found:
            return found
        for group in self.filters:
            for option in group.options:
                if option.id == option_id:
                    return option
        return None


_NUM = re.compile(r"\(?(-?\d+(?:\.\d+)?)(?:-(-?\d+(?:\.\d+)?))?\)?")


def _first_cap(line: str) -> Optional[int]:
    m = _NUM.search(line)
    if not m:
        return None
    try:
        return int(float(m.group(2) or m.group(1)))
    except ValueError:
        return None


def _gamedata_lines(gd, classes: Sequence[str] = (), domains: Sequence[str] = ()) -> dict[str, dict]:
    """template line -> {"cap", "affix", "ranges"} for every spawnable mod line of these classes, or for
    every prefix/suffix of these mod domains (a fast superset: per-class eligibility is slow)."""
    out: dict[str, dict] = {}
    pools = []
    for cls in classes:
        try:
            pools.append(gd.spawnable_mods(cls))
        except Exception:                                   # unknown class in this revision
            continue
    for domain in domains:
        for generation in ("prefix", "suffix"):
            try:
                pools.append(gd.mods(domain, generation))
            except Exception:
                continue
    for mods in pools:
        for m in mods:
            texts = [x.strip() for x in m.text.split("\n")]
            temps = [x.strip() for x in m.template.split("\n")]
            for text, temp in zip(texts, temps):
                if not temp:
                    continue
                info = out.setdefault(temp, {"cap": None, "affix": set(), "ranges": set()})
                cap = _first_cap(text) if "#" in temp else None
                if cap is not None:
                    info["cap"] = cap if info["cap"] is None else max(info["cap"], cap)
                info["affix"].add((m.affix or m.generation or "").upper())
                info["ranges"].add(text)
    return out


def _option_from(spec: Mapping, group: str, lines: Mapping[str, dict]) -> Option:
    texts = tuple(spec.get("texts") or ([spec["text"]] if "text" in spec else []))
    caps = [lines[t]["cap"] for t in texts if t in lines and lines[t]["cap"] is not None]
    return Option(spec["id"], spec.get("label", spec["id"]), group, texts,
                  spec.get("cap", max(caps) if caps else None), negate=bool(spec.get("negate")),
                  detail=spec.get("detail", ""))


def _read_spec(builder: str) -> dict:
    path = DATA_DIR / f"{builder.lower()}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RegexError(f"Builder data missing: {path.name} ({exc.strerror})") from exc
    except ValueError as exc:
        raise RegexError(f"Builder data damaged: {path.name} ({exc})") from exc


_CATALOGS: dict[tuple, Catalog] = {}


def load_catalog(builder: str, gd=None) -> Catalog:
    """Build (and cache) the catalog of one builder from ``data/regex/<builder>.json`` + game data.

    Raises ``RegexError`` for an unknown builder or damaged builder data, and lets
    ``core.gamedata.GameDataError`` through when the game data itself is damaged."""
    if builder not in BUILDERS:
        raise RegexError(f"Unknown builder '{builder}'")
    if gd is None:
        from core import gamedata
        gd = gamedata.default()                          # one instance: module functions re-resolve paths
    key = (builder, id(gd), gd.revision().revision)
    if key in _CATALOGS:
        return _CATALOGS[key]
    spec = _read_spec(builder)
    try:
        source = gd.revision().label()
    except Exception:
        source = "Bundled game data"
    disk_key = _disk_key(builder, gd, spec)
    cached = _from_disk(disk_key, source)
    if cached is not None:
        _CATALOGS[key] = cached
        return cached
    lines = _gamedata_lines(gd, spec.get("universe", {}).get("classes", []),
                            spec.get("universe", {}).get("domains", []))
    universe: set[str] = set(lines)
    warnings: list[str] = []
    implicit_ids: set[str] = set()
    for cls in spec.get("universe", {}).get("base_names_of", []):
        try:
            for base in gd.bases(cls, tradeable_only=True):
                universe.add(base.name)
                implicit_ids.update(base.implicits)
        except Exception:
            continue
    for mod_id in sorted(implicit_ids):
        try:
            universe.update(x.strip() for x in gd.mod(mod_id).template.split("\n") if x.strip())
        except Exception:
            continue
    universe.update(spec.get("universe", {}).get("extra", []))

    groups: list[tuple[str, list[Option]]] = []
    options: dict[str, Option] = {}
    mods = spec.get("mods", {})
    if mods.get("source") == "gamedata":
        by_affix: dict[str, list[Option]] = {}
        for temp in sorted(lines, key=str.casefold):
            info = lines[temp]
            affix = "/".join(sorted(a for a in info["affix"] if a)) or "MOD"
            affix = {"UNIQUE": "IMPLICIT"}.get(affix, affix)
            ranges = sorted(info["ranges"], key=lambda r: (_first_cap(r) or 0, r))
            detail = "Rolls: " + " · ".join(ranges[:6]) + (" …" if len(ranges) > 6 else "")
            option = Option(temp, temp, affix.title(), (temp,), info["cap"], affix, detail)
            by_affix.setdefault(option.group, []).append(option)
            options[option.id] = option
        order = {"Prefix": 0, "Suffix": 1, "Implicit": 2}
        groups = sorted(by_affix.items(), key=lambda kv: (order.get(kv[0], 3), kv[0]))
    for group in mods.get("groups", []):
        items = []
        for spec_opt in group.get("options", []):
            option = _option_from(spec_opt, group["title"], lines)
            present = tuple(t for t in option.texts if t in universe)
            if not present and not spec_opt.get("allow_missing"):
                warnings.append(f"{option.label}: not in this game data revision ({option.texts[0]})")
                continue
            if present and len(present) < len(option.texts) and not spec_opt.get("allow_missing"):
                option = Option(option.id, option.label, option.group, present, option.cap,
                                option.affix, option.detail, option.negate)
            items.append(option)
            options[option.id] = option
        if items:
            groups.append((group["title"], items))
    filters = []
    for group in spec.get("filters", []):
        opts = tuple(_option_from(o, group["title"], lines) for o in group.get("options", []))
        for option in opts:
            universe.update(option.texts)
        filters.append(FilterGroup(group["id"], group["title"], opts))
    numbers = []
    for n in spec.get("numbers", []):
        numbers.append(NumberSpec(n["id"], n["label"], n["template"], n.get("kind", "at_least"),
                                  int(n.get("low", 0)), int(n.get("high", 100)), n.get("hint", "")))
        universe.add(n["template"])
    for option in options.values():
        universe.update(option.texts)
    catalog = Catalog(builder, spec.get("title", f"{builder} Regex Builder"), spec.get("subtitle", ""),
                      groups, options, filters, numbers, tuple(sorted(universe, key=str.casefold)),
                      dict(spec.get("defaults", {})), source, warnings)
    _CATALOGS[key] = catalog
    _to_disk(disk_key, catalog)
    return catalog


# A built catalog is cached in XDG cache (keyed by game data revision + builder file content): building
# it parses the whole modifier pool, which holds the GIL for about a second on first use.
CATALOG_FORMAT = 1


def _disk_key(builder: str, gd, spec: dict) -> str:
    import hashlib
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    try:
        revision = gd.revision().revision
    except Exception:
        revision = "unknown"
    return f"catalog-v{CATALOG_FORMAT}-{builder}-{revision}-{digest}"


def _option_dict(o: Option) -> dict:
    return {"id": o.id, "label": o.label, "group": o.group, "texts": list(o.texts), "cap": o.cap,
            "affix": o.affix, "detail": o.detail, "negate": o.negate}


def _option_load(d: dict) -> Option:
    return Option(d["id"], d["label"], d["group"], tuple(d["texts"]), d.get("cap"), d.get("affix", ""),
                  d.get("detail", ""), bool(d.get("negate")))


def _to_disk(key: str, catalog: Catalog) -> None:
    try:
        from core import storage
        storage.Cache("regex").put_json(key, {
            "builder": catalog.builder, "title": catalog.title, "subtitle": catalog.subtitle,
            "groups": [[title, [_option_dict(o) for o in opts]] for title, opts in catalog.groups],
            "filters": [{"id": g.id, "title": g.title, "options": [_option_dict(o) for o in g.options]}
                        for g in catalog.filters],
            "numbers": [{"id": n.id, "label": n.label, "template": n.template, "kind": n.kind, "low": n.low,
                         "high": n.high, "hint": n.hint} for n in catalog.numbers],
            "universe": list(catalog.universe), "defaults": catalog.defaults, "warnings": catalog.warnings})
    except Exception:                       # cache is best effort
        pass


def _from_disk(key: str, source: str) -> Optional[Catalog]:
    try:
        from core import storage
        data = storage.Cache("regex").get_json(key)
        if not data:
            return None
        groups = [(title, [_option_load(o) for o in opts]) for title, opts in data["groups"]]
        options = {o.id: o for _, opts in groups for o in opts}
        filters = [FilterGroup(g["id"], g["title"], tuple(_option_load(o) for o in g["options"])) for g in data["filters"]]
        numbers = [NumberSpec(**n) for n in data["numbers"]]
        return Catalog(data["builder"], data["title"], data["subtitle"], groups, options, filters, numbers,
                       tuple(data["universe"]), dict(data["defaults"]), source, list(data.get("warnings", [])))
    except Exception:                       # damaged entry: rebuild
        return None


# ==================================================================================================
# Builder model and compiler
# ==================================================================================================
MODEL_VERSION = 1


@dataclass
class BuilderModel:
    builder: str
    include: list[str] = field(default_factory=list)          # option ids
    exclude: list[str] = field(default_factory=list)
    mode: str = "any"                                          # any (OR) | all (AND)
    values: dict[str, int] = field(default_factory=dict)      # option id -> minimum first number
    filters: dict[str, list[str]] = field(default_factory=dict)   # filter group id -> option ids
    numbers: dict[str, Any] = field(default_factory=dict)     # number spec id -> int | [lo, hi]
    literal_include: list[str] = field(default_factory=list)  # plain phrases (legacy four-field presets)
    literal_exclude: list[str] = field(default_factory=list)
    custom: list[str] = field(default_factory=list)           # raw extra terms, emitted first, verbatim
    round10: bool = False
    ranges_shown: Optional[bool] = None                        # None = builder default
    version: int = MODEL_VERSION

    def to_dict(self) -> dict:
        return {"builder": self.builder, "include": list(self.include), "exclude": list(self.exclude),
                "mode": self.mode, "values": dict(self.values),
                "filters": {k: list(v) for k, v in self.filters.items() if v},
                "numbers": dict(self.numbers), "literal_include": list(self.literal_include),
                "literal_exclude": list(self.literal_exclude), "custom": list(self.custom),
                "round10": self.round10, "ranges_shown": self.ranges_shown, "version": self.version}

    @classmethod
    def from_dict(cls, data: Mapping) -> "BuilderModel":
        if not isinstance(data, Mapping) or data.get("builder") not in BUILDERS:
            raise RegexError("Not a regex builder model")

        def strings(key):
            value = data.get(key) or []
            return [str(x) for x in value] if isinstance(value, (list, tuple)) else []
        values = {}
        for k, v in (data.get("values") or {}).items():
            try:
                values[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
        filters = {str(k): [str(x) for x in v] for k, v in (data.get("filters") or {}).items()
                   if isinstance(v, (list, tuple))}
        mode = data.get("mode") if data.get("mode") in ("any", "all") else "any"
        rs = data.get("ranges_shown")
        return cls(data["builder"], strings("include"), strings("exclude"), mode, values, filters,
                   dict(data.get("numbers") or {}), strings("literal_include"), strings("literal_exclude"),
                   strings("custom"), bool(data.get("round10")), rs if isinstance(rs, bool) else None,
                   int(data.get("version") or MODEL_VERSION))

    def copy(self) -> "BuilderModel":
        return BuilderModel.from_dict(self.to_dict())

    @property
    def selected_count(self) -> int:
        return (len(self.include) + len(self.exclude) + sum(len(v) for v in self.filters.values())
                + len(self.literal_include) + len(self.literal_exclude) + len(self.custom)
                + sum(1 for v in self.numbers.values() if v))


@dataclass(frozen=True)
class Term:
    regex: str
    negate: bool = False
    label: str = ""
    kind: str = ""                       # custom | filter | number | include | exclude
    raw: bool = False                    # custom term emitted verbatim

    @property
    def text(self) -> str:
        if self.raw:
            return self.regex
        return '"' + ("!" if self.negate else "") + self.regex + '"'


@dataclass
class CompileResult:
    expression: str
    terms: list[Term]
    warnings: list[str]
    limit: int
    mode: str = "any"
    selected: int = 0

    @property
    def length(self) -> int:
        return len(self.expression)

    @property
    def over_limit(self) -> bool:
        return self.length > self.limit

    @property
    def empty(self) -> bool:
        return not self.expression

    def summary(self) -> str:
        return (f"Selected modifiers: {self.selected}. Regex length: {self.length}. "
                f"Match mode: {'ANY / OR' if self.mode == 'any' else 'ALL / AND'}.")


def _join(fragments: Sequence[str], literals: Sequence[str]) -> str:
    """Optimised fragments first, then the user's literal phrases in their own order."""
    return "|".join(([compress(fragments)] if fragments else []) + list(literals))


def _literal(term: str) -> str:
    if '"' in term:
        raise RegexError("Terms cannot contain double quotes.")
    return re.sub(r'([\\.^$*+?{}\[\]|()])', r'\\\1', term)


def _custom_term(line: str) -> Term:
    line = line.strip()
    body = line[1:-1] if len(line) >= 2 and line[0] == line[-1] == '"' else line
    if '"' in body:
        raise RegexError(f"Custom term {line!r}: quotes only around the whole term")
    try:
        re.compile(body.lstrip("!"))
    except re.error as exc:
        raise RegexError(f"Custom term {line!r}: {exc}") from exc
    text = line if (line.startswith('"') or " " not in line) else f'"{line}"'
    return Term(text, kind="custom", label="Custom", raw=True)


def compile_model(model: BuilderModel, catalog: Catalog) -> CompileResult:
    """Model -> expression.  Raises ``RegexError`` for invalid custom/literal input; unknown option ids
    (from an older data revision) become warnings."""
    warnings: list[str] = []
    terms: list[Term] = []
    universe = catalog.universe
    ranges_shown = catalog.defaults.get("ranges_shown", False) if model.ranges_shown is None else model.ranges_shown

    def value_of(option: Option) -> int:
        v = int(model.values.get(option.id) or 0)
        if v > 0 and model.round10 and v >= 10:
            v = v // 10 * 10
        return v if option.has_value else 0

    def fragments_for(options: Sequence[Option], others_extra: Iterable[str] = ()) -> list[str]:
        """OR-able fragments: plain options through the set cover, valued ones one by one."""
        plain = [t for o in options if not value_of(o) for t in o.texts]
        out: list[str] = []
        if plain:
            result = cover(plain, list(universe) + list(others_extra))
            out += result.fragments
            for line, hits in result.collisions.items():
                warnings.append(f"'{line}' also matches: " + "; ".join(hits) if hits else
                                f"'{line}' could not be singled out")
        for o in options:
            v = value_of(o)
            if not v:
                continue
            own = {t.lower() for t in o.texts}
            others = [u for u in universe if u.lower() not in own]
            for t in o.texts:
                if "#" not in t:
                    continue
                cap = o.cap if o.cap is not None else None
                frag, warn = value_fragment(t, v, others, cap=cap, ranges_shown=ranges_shown)
                out.append(frag)
                if warn:
                    warnings.append(warn)
        return out

    for line in model.custom:
        if line.strip():
            terms.append(_custom_term(line))

    for group in catalog.filters:
        chosen = set(model.filters.get(group.id, []))
        positive = [o for o in group.options if o.id in chosen and not o.negate]
        total = len([o for o in group.options if not o.negate])
        if positive and (len(positive) < total or total == 1):       # all of several = no constraint
            terms.append(Term(compress(fragments_for(positive)), label=group.title, kind="filter"))
        for o in group.options:
            if o.id in chosen and o.negate:
                terms.append(Term(compress(fragments_for([o])), True, f"{group.title}: {o.label}", "filter"))

    for spec in catalog.numbers:
        value = model.numbers.get(spec.id)
        others = [u for u in universe if u.lower() != spec.template.lower()]
        if spec.kind == "range" and isinstance(value, (list, tuple)) and len(value) == 2:
            lo, hi = sorted(int(v) for v in value)
            lo, hi = max(lo, spec.low), min(hi, spec.high)
            if (lo, hi) != (spec.low, spec.high) and lo <= hi:
                frag, warn = range_fragment(spec.template, lo, hi, others)
                terms.append(Term(frag, label=f"{spec.label} {lo}-{hi}", kind="number"))
                if warn:
                    warnings.append(warn)
        elif spec.kind == "at_least" and isinstance(value, (int, float)) and value > spec.low:
            v = int(value)
            if model.round10 and v >= 10:
                v = v // 10 * 10
            frag, warn = value_fragment(spec.template, v, others, cap=None)
            terms.append(Term(frag, label=f"{spec.label} ≥ {v}", kind="number"))
            if warn:
                warnings.append(warn)

    include = []
    for oid in model.include:
        option = catalog.options.get(oid)
        if option is None:
            warnings.append(f"Saved modifier not in this data revision: {oid}")
        else:
            include.append(option)
    literals = [_literal(t) for t in model.literal_include if t.strip()]
    if model.mode == "all":
        for option in include:
            terms.append(Term(compress(fragments_for([option])), label=option.label, kind="include"))
        terms += [Term(rx, label="Phrase", kind="include") for rx in literals]
    elif include or literals:
        terms.append(Term(_join(fragments_for(include), literals), label="Wanted", kind="include"))

    exclude = []
    for oid in model.exclude:
        option = catalog.options.get(oid)
        if option is None:
            warnings.append(f"Saved modifier not in this data revision: {oid}")
        elif oid in model.include:
            warnings.append(f"'{option.label}' is both wanted and unwanted; it was left out of the exclusion")
        else:
            exclude.append(option)
    excluded_literals = [_literal(t) for t in model.literal_exclude if t.strip()]
    if exclude or excluded_literals:
        plain = [t for o in exclude for t in o.texts]
        frags = []
        if plain:
            result = cover(plain, universe)
            frags += result.fragments
            for line, hits in result.collisions.items():
                warnings.append(f"Unwanted '{line}' also matches: " + "; ".join(hits))
        terms.append(Term(_join(frags, excluded_literals), True, "Unwanted", "exclude"))

    expression = " ".join(t.text for t in terms)
    limit = field_limit()
    if len(expression) > limit:
        warnings.append(f"{len(expression)} characters: the game search field holds {limit}. "
                        "Remove modifiers or split the search over two slots.")
    return CompileResult(expression, terms, warnings, limit, model.mode, model.selected_count)


# ==================================================================================================
# Parsing, validation and a local evaluator (what would the game highlight?)
# ==================================================================================================
def parse_expression(expression: str) -> list[tuple[bool, str]]:
    """``'"a|b" "!c" d'`` -> ``[(False, "a|b"), (True, "c"), (False, "d")]``.  Raises RegexError on an
    unbalanced quote."""
    out: list[tuple[bool, str]] = []
    i, n = 0, len(expression)
    while i < n:
        if expression[i].isspace():
            i += 1
            continue
        if expression[i] == '"':
            j = expression.find('"', i + 1)
            if j < 0:
                raise RegexError("Unbalanced double quote")
            body, i = expression[i + 1:j], j + 1
        else:
            j = i
            while j < n and not expression[j].isspace():
                j += 1
            body, i = expression[i:j], j
        negate = body.startswith("!")
        out.append((negate, body[1:] if negate else body))
    return out


def validate_expression(expression: str, limit: Optional[int] = None) -> list[str]:
    """Problems that would stop the game search from working ([] = fine)."""
    problems = []
    limit = field_limit() if limit is None else limit
    if len(expression) > limit:
        problems.append(f"{len(expression)} / {limit} characters")
    try:
        for _, body in parse_expression(expression):
            try:
                re.compile(body)
            except re.error as exc:
                problems.append(f"'{body}': {exc}")
    except RegexError as exc:
        problems.append(str(exc))
    return problems


def evaluate(expression: str, item_text: str) -> tuple[bool, list[tuple[str, bool]]]:
    """Would the game highlight an item with this text?  Returns (match, [(term, term_ok)])."""
    results = []
    ok = True
    for negate, body in parse_expression(expression):
        try:
            hit = re.search(body, item_text, re.IGNORECASE) is not None
        except re.error:
            hit = False
        term_ok = (not hit) if negate else hit
        results.append((("!" if negate else "") + body, term_ok))
        ok = ok and term_ok
    return ok and bool(results), results


# ==================================================================================================
# Legacy four-field presets (the old multitool.py build_editor)
# ==================================================================================================
def legacy_expression(includes: str, excludes: str, mode: str = "OR", category: Optional[str] = None) -> str:
    """Byte-for-byte the old ``multitool.compile_terms``; used to check migrated presets."""
    def patterns(value):
        terms = dict.fromkeys(x.strip() for x in value.splitlines() if x.strip())
        return [_literal(term) for term in terms]
    wanted, denied = patterns(includes), patterns(excludes)
    parts = ['"' + '|'.join(wanted) + '"'] if wanted else []
    if mode == "AND":
        parts = ['"' + term + '"' for term in wanted]
    if denied:
        parts.append('"!' + '|'.join(denied) + '"')
    if parts and category in ('Tablet', 'Waystone', 'Relic'):
        parts.insert(0, f'"{category.lower()}"')
    return ' '.join(parts)


def compile_literal(model: BuilderModel) -> str:
    """Expression of a model holding only literal phrases and custom terms (no catalog needed)."""
    if model.include or model.exclude or any(model.filters.values()) or any(model.numbers.values()):
        raise RegexError("Model needs its builder catalog")
    empty = Catalog(model.builder, "", "", [], {}, [], [], (), {}, "")
    return compile_model(model, empty).expression


def model_from_legacy(values: Sequence) -> BuilderModel:
    """``[builder_index, includes, excludes, condition_index]`` -> model reproducing the same expression."""
    index = int(values[0]) if values and str(values[0]).lstrip("-").isdigit() else 1
    builder = BUILDERS[index] if 0 <= index < len(BUILDERS) else "Vendor"
    inc = str(values[1]) if len(values) > 1 else ""
    exc = str(values[2]) if len(values) > 2 else ""
    cond = int(values[3]) if len(values) > 3 and str(values[3]).isdigit() else 0
    lines = lambda text: list(dict.fromkeys(x.strip() for x in text.splitlines() if x.strip()))  # noqa: E731
    model = BuilderModel(builder, mode="all" if cond == 1 else "any",
                         literal_include=lines(inc), literal_exclude=lines(exc))
    if (model.literal_include or model.literal_exclude) and builder in ("Tablet", "Waystone", "Relic"):
        model.custom = [f'"{builder.lower()}"']
    return model


# ==================================================================================================
# Preset store (profiles x slots, revisions)
# ==================================================================================================
@dataclass(frozen=True)
class Preset:
    id: int
    profile: str
    slot: int
    name: str
    builder: str
    model: dict
    expression: str
    revision: int
    created_at: float
    updated_at: float

    def builder_model(self) -> BuilderModel:
        return BuilderModel.from_dict(self.model)


class SlotOccupied(RuntimeError):
    def __init__(self, preset: Preset):
        super().__init__(f"Slot #{preset.slot} of {preset.profile} holds '{preset.name}'")
        self.preset = preset


_SCHEMA = """
CREATE TABLE IF NOT EXISTS regex_profiles(
    name TEXT PRIMARY KEY, position INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS regex_presets(
    id INTEGER PRIMARY KEY, profile TEXT NOT NULL, slot INTEGER NOT NULL, name TEXT NOT NULL,
    builder TEXT NOT NULL, model TEXT NOT NULL, expression TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    UNIQUE(profile, slot));
CREATE TABLE IF NOT EXISTS regex_revisions(
    preset_id INTEGER NOT NULL, revision INTEGER NOT NULL, name TEXT NOT NULL, model TEXT NOT NULL,
    expression TEXT NOT NULL, saved_at REAL NOT NULL, PRIMARY KEY(preset_id, revision));
"""

Starter = tuple  # (profile, slot_name, model_dict)


def _seed(db: sqlite3.Connection, starters: Sequence[Starter], legacy_slot_names: Mapping[str, Sequence[str]]) -> None:
    """Starter searches and legacy rows are stored with an empty expression: compiling needs the game
    data (seconds), so ``PresetStore.pending_expressions`` + ``set_expression`` fill them in later,
    off the GTK thread.  Legacy rows get their old expression right away (cheap, exact)."""
    now = time.time()
    profiles: list[str] = []
    rows: dict[tuple, tuple] = {}
    for profile, slot_name, model_dict in starters:
        if profile not in profiles:
            profiles.append(profile)
        slot = 1 + sum(1 for (p, _s) in rows if p == profile)
        rows[(profile, slot)] = (slot_name, BuilderModel.from_dict(model_dict))
    legacy = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='presets'").fetchone():
        legacy = db.execute("SELECT name, data FROM presets ORDER BY name").fetchall()
    for name, data in legacy:
        try:
            values = json.loads(data)
            model = model_from_legacy(values)
        except (ValueError, TypeError, IndexError):
            continue
        profile, _, slot_name = name.partition(" / ")
        if not slot_name:
            profile, slot_name = "Imported", name
        if profile not in profiles:
            profiles.append(profile)
        slot = None
        names = list(legacy_slot_names.get(profile, ()))
        if slot_name in names and names.index(slot_name) < SLOTS:
            slot = names.index(slot_name) + 1
        else:
            used = {s for (p, s) in rows if p == profile}
            free = [s for s in range(1, SLOTS + 1) if s not in used]
            if not free:
                continue
            slot = free[0]
        rows[(profile, slot)] = (slot_name, model)
    for position, profile in enumerate(profiles):
        db.execute("INSERT OR IGNORE INTO regex_profiles(name, position, created_at) VALUES (?,?,?)",
                   (profile, position, now))
    for (profile, slot), (slot_name, model) in sorted(rows.items()):
        expression = ""
        if model.literal_include or model.literal_exclude:
            try:
                expression = compile_literal(model)
            except RegexError:
                expression = ""
        db.execute("INSERT OR IGNORE INTO regex_presets(profile, slot, name, builder, model, expression,"
                   " revision, created_at, updated_at) VALUES (?,?,?,?,?,?,1,?,?)",
                   (profile, slot, slot_name, model.builder, json.dumps(model.to_dict(), sort_keys=True),
                    expression, now, now))


class PresetStore:
    """Named profiles, each with ``SLOTS`` numbered slots holding a preset (name, source builder,
    model, emitted expression, revision).  Every overwrite of a slot keeps the previous revision in
    ``regex_revisions``.  Listeners (``subscribe``) run after each change."""

    COMPONENT = "regex"

    def __init__(self, db: sqlite3.Connection, *, starters: Sequence[Starter] = (),
                 legacy_slot_names: Mapping[str, Sequence[str]] = {}):
        from core import storage
        self.db = db
        self._listeners: list[Callable[[], None]] = []
        self.migration = storage.migrate(db, self.COMPONENT, [
            storage.Migration(1, _SCHEMA, "profiles, presets, revisions"),
            storage.Migration(2, lambda c: _seed(c, starters, legacy_slot_names),
                              "twelve starter searches + import of legacy four-field presets"),
        ])

    # ---- listeners ----------------------------------------------------------------------------
    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def _changed(self) -> None:
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:                    # a broken page must not stop the others
                import traceback
                traceback.print_exc()

    # ---- reads --------------------------------------------------------------------------------
    @staticmethod
    def _row(r) -> Preset:
        try:
            model = json.loads(r[5])
        except ValueError:
            model = {"builder": r[4]}
        return Preset(r[0], r[1], r[2], r[3], r[4], model, r[6], r[7], r[8], r[9])

    _COLS = "id, profile, slot, name, builder, model, expression, revision, created_at, updated_at"

    def profiles(self) -> list[str]:
        names = [r[0] for r in self.db.execute("SELECT name FROM regex_profiles ORDER BY position, name")]
        for (p,) in self.db.execute("SELECT DISTINCT profile FROM regex_presets ORDER BY profile"):
            if p not in names:
                names.append(p)
        return names

    def slots(self, profile: str) -> list[Preset]:
        return [self._row(r) for r in self.db.execute(
            f"SELECT {self._COLS} FROM regex_presets WHERE profile=? ORDER BY slot", (profile,))]

    def slot_map(self, profile: str) -> dict[int, Preset]:
        return {p.slot: p for p in self.slots(profile)}

    def get(self, preset_id: int) -> Optional[Preset]:
        r = self.db.execute(f"SELECT {self._COLS} FROM regex_presets WHERE id=?", (preset_id,)).fetchone()
        return self._row(r) if r else None

    def find(self, profile: str, slot: int) -> Optional[Preset]:
        r = self.db.execute(f"SELECT {self._COLS} FROM regex_presets WHERE profile=? AND slot=?",
                            (profile, slot)).fetchone()
        return self._row(r) if r else None

    def all(self) -> list[Preset]:
        return [self._row(r) for r in self.db.execute(
            f"SELECT {self._COLS} FROM regex_presets ORDER BY profile, slot")]

    def history(self, preset_id: int) -> list[dict]:
        return [{"revision": r[0], "name": r[1], "model": json.loads(r[2]), "expression": r[3], "saved_at": r[4]}
                for r in self.db.execute("SELECT revision, name, model, expression, saved_at FROM regex_revisions"
                                         " WHERE preset_id=? ORDER BY revision DESC", (preset_id,))]

    # ---- writes -------------------------------------------------------------------------------
    def save(self, profile: str, slot: int, name: str, model: BuilderModel, expression: str, *,
             replace: bool = False, expected_id: Optional[int] = None) -> Preset:
        """Store into ``profile`` / ``slot``.  An occupied slot raises ``SlotOccupied`` unless
        ``replace`` is true or it holds ``expected_id`` (the preset being edited).  Overwriting bumps
        the revision and archives the previous one."""
        profile, name = profile.strip(), name.strip()
        if not profile or not name:
            raise RegexError("Profile and preset name are required")
        if not 1 <= int(slot) <= SLOTS:
            raise RegexError(f"Slot must be 1..{SLOTS}")
        if '"' in name:
            name = name.replace('"', "'")
        now = time.time()
        current = self.find(profile, slot)
        if current and not replace and current.id != expected_id:
            raise SlotOccupied(current)
        data = json.dumps(model.to_dict(), sort_keys=True)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO regex_profiles(name, position, created_at) VALUES "
                            "(?, (SELECT COALESCE(MAX(position), -1) + 1 FROM regex_profiles), ?)", (profile, now))
            if current:
                self.db.execute("INSERT OR REPLACE INTO regex_revisions VALUES (?,?,?,?,?,?)",
                                (current.id, current.revision, current.name,
                                 json.dumps(current.model, sort_keys=True), current.expression, current.updated_at))
                self.db.execute("UPDATE regex_presets SET name=?, builder=?, model=?, expression=?, revision=?,"
                                " updated_at=? WHERE id=?",
                                (name, model.builder, data, expression, current.revision + 1, now, current.id))
                preset_id = current.id
            else:
                cur = self.db.execute("INSERT INTO regex_presets(profile, slot, name, builder, model, expression,"
                                      " revision, created_at, updated_at) VALUES (?,?,?,?,?,?,1,?,?)",
                                      (profile, slot, name, model.builder, data, expression, now, now))
                preset_id = cur.lastrowid
        self._changed()
        return self.get(preset_id)

    def pending_expressions(self) -> list[Preset]:
        """Presets stored without an expression (fresh starters): compile them off-thread."""
        return [p for p in self.all() if not p.expression]

    def set_expression(self, preset_id: int, expression: str) -> None:
        """Fill in a missing expression without bumping the revision (the model did not change)."""
        self.set_expressions([(preset_id, expression)])

    def set_expressions(self, pairs: Iterable[tuple[int, str]]) -> None:
        """Several ``set_expression`` in one transaction and one change notification."""
        with self.db:
            for preset_id, expression in pairs:
                self.db.execute("UPDATE regex_presets SET expression=? WHERE id=? AND expression=''",
                                (expression, preset_id))
        self._changed()

    def rename(self, preset_id: int, name: str) -> None:
        name = name.strip().replace('"', "'")
        if not name:
            raise RegexError("Name is required")
        with self.db:
            self.db.execute("UPDATE regex_presets SET name=?, updated_at=? WHERE id=?", (name, time.time(), preset_id))
        self._changed()

    def clear(self, preset_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM regex_presets WHERE id=?", (preset_id,))
            self.db.execute("DELETE FROM regex_revisions WHERE preset_id=?", (preset_id,))
        self._changed()

    def move(self, preset_id: int, slot: int) -> None:
        """Move (or swap) a preset to another slot of its profile."""
        preset = self.get(preset_id)
        if preset is None or not 1 <= slot <= SLOTS or slot == preset.slot:
            return
        other = self.find(preset.profile, slot)
        with self.db:
            self.db.execute("UPDATE regex_presets SET slot=-1 WHERE id=?", (preset.id,))
            if other:
                self.db.execute("UPDATE regex_presets SET slot=? WHERE id=?", (preset.slot, other.id))
            self.db.execute("UPDATE regex_presets SET slot=? WHERE id=?", (slot, preset.id))
        self._changed()

    def add_profile(self, name: str) -> str:
        name = name.strip()
        if not name:
            raise RegexError("Profile name is required")
        if name in self.profiles():
            raise RegexError(f"A profile named '{name}' exists")
        with self.db:
            self.db.execute("INSERT INTO regex_profiles(name, position, created_at) VALUES "
                            "(?, (SELECT COALESCE(MAX(position), -1) + 1 FROM regex_profiles), ?)", (name, time.time()))
        self._changed()
        return name

    def rename_profile(self, old: str, new: str) -> None:
        new = new.strip()
        if not new:
            raise RegexError("Profile name is required")
        if new != old and new in self.profiles():
            raise RegexError(f"A profile named '{new}' exists")
        with self.db:
            self.db.execute("UPDATE regex_profiles SET name=? WHERE name=?", (new, old))
            self.db.execute("UPDATE regex_presets SET profile=? WHERE profile=?", (new, old))
        self._changed()

    def delete_profile(self, name: str) -> int:
        ids = [p.id for p in self.slots(name)]
        with self.db:
            for pid in ids:
                self.db.execute("DELETE FROM regex_revisions WHERE preset_id=?", (pid,))
            self.db.execute("DELETE FROM regex_presets WHERE profile=?", (name,))
            self.db.execute("DELETE FROM regex_profiles WHERE name=?", (name,))
        self._changed()
        return len(ids)
