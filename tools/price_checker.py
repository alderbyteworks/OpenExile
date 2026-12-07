"""Price Checker: turn a copied item into an editable trade query that opens in the browser, and show the
market feed price (poe.ninja / PoE2Scout through ``core.economy``) for the items a feed prices.

The app never queries the trade site itself: there are no listings here, only the filters you build and
the official trade page they open. GTK-free model first, the GTK view at the end."""
from __future__ import annotations

import hashlib
import math
import re
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from tools import item_info as ii

KEYS = ("Price Checker",)

# ---------------------------------------------------------------------------------------------------
# Preferences (namespace "price_checker"; the Windows "Price Checker: Settings" page + view options)
# ---------------------------------------------------------------------------------------------------

#: One rule per entry. ``action`` "select" auto-selects matching modifiers on a new item, "hide" keeps
#: them out of the automatic search (they stay in the list, disabled, marked Hidden). ``pattern`` is a
#: case-insensitive substring of the modifier/trade text, or a regular expression written ``/like this/``.
DEFAULT_VALUABLE_RULES: list[dict] = [
    {"pattern": "maximum Life", "action": "select"},
    {"pattern": "total Elemental Resistance", "action": "select"},
    {"pattern": "total Chaos Resistance", "action": "select"},
    {"pattern": "maximum Energy Shield", "action": "select"},
    {"pattern": "increased Energy Shield", "action": "select"},
    {"pattern": "Spirit", "action": "select"},
    {"pattern": "increased Movement Speed", "action": "select"},
    {"pattern": "to Level of all", "action": "select"},
    {"pattern": "increased Physical Damage", "action": "select"},
    {"pattern": "Adds # to # Physical Damage", "action": "select"},
    {"pattern": "increased Attack Speed", "action": "select"},
    {"pattern": "Critical Hit Chance", "action": "select"},
    {"pattern": "Critical Damage Bonus", "action": "select"},
    {"pattern": "increased Cast Speed", "action": "select"},
    {"pattern": "increased Spell Damage", "action": "select"},
    {"pattern": "Rarity of Items", "action": "select"},
    {"pattern": "/increased (Armour|Evasion)/", "action": "select"},
    {"pattern": "to all Attributes", "action": "select"},
    {"pattern": "Light Radius", "action": "hide"},
    {"pattern": "Stun Threshold", "action": "hide"},
    {"pattern": "Attribute Requirements", "action": "hide"},
    {"pattern": "on Kill", "action": "hide"},
    {"pattern": "Accuracy Rating", "action": "hide"},
    {"pattern": "Thorns", "action": "hide"},
]

DEFAULTS: dict[str, Any] = {
    "margin": 90,                  # "Default price margin": min = margin % of the roll
    "auto_search": True,           # "Auto Search on Price Check"
    "show_advanced": False,        # show the modifier rows hidden by a Valuable rule
    #: "Show Recommended Price". Windows derives it from listings and ships it off; here it is the market
    #: feed price (poe.ninja / PoE2Scout) of the item itself, shown with its source and age, so it is on.
    "show_recommended": True,
    "show_card": True,             # in-game style item card in the side pane (wide windows only)
    "quick_preview": True,         # Ctrl+C Quick Price Preview
    "compact": False,              # Minimal/Compact vs Normal
    "text_scale": 100,             # 90..125 %
    "pinned": False,
    "valuable_rules": DEFAULT_VALUABLE_RULES,
    "valuable_tier": 2,            # also auto-select explicit modifiers of tier <= N (0 = off)
    "listed": "1week",             # trade listing age filter ("" = any)
    "status": "available",
    "league": "",                  # "" = the economy league / first trade league
    "item_info_follow": True,      # Item Info follows Ctrl+C
}


def _prefs():
    from core import storage
    return storage.get_settings().namespace("price_checker", DEFAULTS)


class _LazyPrefs:
    """Settings namespace created on first use (keeps importing this module side-effect free)."""
    _ns = None

    def __getattr__(self, name):
        if _LazyPrefs._ns is None:
            _LazyPrefs._ns = _prefs()
        return getattr(_LazyPrefs._ns, name)


PREFS = _LazyPrefs()

# ---------------------------------------------------------------------------------------------------
# Valuable rules
# ---------------------------------------------------------------------------------------------------


def _rule_hit(pattern: str, texts: Iterable[str], exact: bool = False) -> bool:
    pattern = (pattern or "").strip()
    if not pattern:
        return False
    if exact:
        needle = pattern.casefold()
        return any(needle == (t or "").strip().casefold() for t in texts)
    if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
        try:
            rx = re.compile(pattern[1:-1], re.I)
        except re.error:
            return False
        return any(rx.search(t or "") for t in texts)
    needle = pattern.casefold()
    return any(needle in (t or "").casefold() for t in texts)


def rule_action(texts: Iterable[str], rules: Iterable[dict]) -> Optional[str]:
    """"hide" if any hide rule matches (hide wins), else "select" if a select rule matches, else None."""
    texts = list(texts)
    action = None
    for rule in rules or ():
        if not isinstance(rule, dict) or rule.get("enabled") is False:
            continue
        if _rule_hit(str(rule.get("pattern", "")), texts, bool(rule.get("exact"))):
            if rule.get("action") == "hide":
                return "hide"
            action = "select"
    return action


def rules_to_text(rules: Iterable[dict]) -> str:
    """Editable text form: ``+ pattern`` selects, ``- pattern`` hides, one per line. ``= `` after the
    sign marks an exact rule (the whole modifier text must equal the pattern, as the row's hide button
    writes them): ``- = #% increased Light Radius``."""
    return "\n".join(("- " if r.get("action") == "hide" else "+ ") + ("= " if r.get("exact") else "")
                     + str(r.get("pattern", ""))
                     for r in rules or () if isinstance(r, dict) and str(r.get("pattern", "")).strip())


def rules_from_text(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        action = "select"
        if line[0] in "+-":
            action = "hide" if line[0] == "-" else "select"
            line = line[1:].strip()
        exact = line.startswith("= ")
        if exact:
            line = line[2:].strip()
        if line:
            rule = {"pattern": line, "action": action}
            if exact:
                rule["exact"] = True
            out.append(rule)
    return out


def hide_rule(row: "ModRow") -> dict:
    """The exact hide rule the row's eye button writes: the modifier's trade text, numbers as ``#``."""
    return {"pattern": (row.filter.text or row.text or "").strip(), "action": "hide", "exact": True}


def row_hide_rules(rules: Iterable[dict], row: "ModRow") -> list[dict]:
    """The enabled hide rules that match this row (the reason it is hidden)."""
    texts = [row.text, row.filter.text]
    return [r for r in rules or () if isinstance(r, dict) and r.get("enabled") is not False
            and r.get("action") == "hide" and _rule_hit(str(r.get("pattern", "")), texts, bool(r.get("exact")))]


def add_hide_rule(rules: Iterable[dict], row: "ModRow") -> list[dict]:
    """``rules`` plus a hide rule for the row (unchanged copy when one already hides it)."""
    rules = [r for r in rules or () if isinstance(r, dict)]
    rule = hide_rule(row)
    if not rule["pattern"] or row_hide_rules(rules, row):
        return rules
    return rules + [rule]


def remove_hide_rules(rules: Iterable[dict], row: "ModRow") -> list[dict]:
    """``rules`` without the hide rules that match the row. A substring rule such as ``Accuracy Rating``
    goes away for every modifier it matched, which is what un-hiding a row means."""
    drop = {id(r) for r in row_hide_rules(rules, row)}
    return [r for r in rules or () if isinstance(r, dict) and id(r) not in drop]


# ---------------------------------------------------------------------------------------------------
# Modifier rows (one per stat filter of the query)
# ---------------------------------------------------------------------------------------------------

KIND_LABELS = {"pseudo": "Pseudo", "implicit": "Implicit", "rune": "Rune", "enchant": "Enchant",
               "crafted": "Crafted", "desecrated": "Desecrated", "fractured": "Fractured", "skill": "Skill",
               "explicit": ""}
_DEFENCE_FILTERS = (("armour", "ar"), ("evasion", "ev"), ("energy shield", "es"))
#: Trade group type of the weighted-sum rows ("Weighted Sum v2" on the trade site).
WEIGHT_GROUP = "weight2"
_WEIGHT_TYPES = ("weight", "weight2")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def parse_bound(text: str) -> Optional[float]:
    """Min/Max entry text -> number. Accepts decimals (``.`` or ``,``) and negatives; "" -> None.
    Raises ValueError for anything else."""
    text = (text or "").strip().replace(",", ".").replace("−", "-")
    if not text:
        return None
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("not a finite number")
    return value


def format_bound(value: Optional[float]) -> str:
    if value is None:
        return ""
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


@dataclass
class ModRow:
    """View model of one stat row. ``filter`` is the live ``core.trade.StatFilter`` inside the query."""
    filter: Any
    text: str                              #: the item's own line (or the pseudo text)
    kind: str
    value: Optional[float] = None          #: trade value of the roll
    range: Optional[tuple[float, float]] = None   #: roll range (trade units), when known
    tier: Optional[int] = None
    info: Any = None                       #: tools.item_info.ModInfo
    label: Optional[str] = None            #: "Base" for waystone base mods
    hidden: bool = False                   #: matched a hide rule
    covered_by: Optional[str] = None       #: "ar"/"ev"/"es": local defence already in a property filter
    default_enabled: bool = False
    default_min: Optional[float] = None
    default_max: Optional[float] = None
    manual_min: bool = False
    manual_max: bool = False
    group: str = "and"                     #: type of the stat group the filter sits in
    replaced: bool = False                 #: its value is already inside a pseudo total of the query
    default_weight: Optional[float] = None

    @property
    def bound_attr(self) -> str:
        """The bound the slider drives: ``min`` for positive rolls, ``max`` for negative ones."""
        return "max" if (self.value is not None and self.value < 0) else "min"

    @property
    def slider(self) -> Optional[tuple[float, float, float]]:
        return slider_bounds(self.value, self.range)

    @property
    def kind_label(self) -> str:
        return self.label or KIND_LABELS.get(self.kind, self.kind.title())

    @property
    def weighted(self) -> bool:
        """The row is part of the weighted-sum group instead of being required on its own."""
        return self.group in _WEIGHT_TYPES

    @property
    def weight(self) -> Optional[float]:
        return self.filter.weight if self.weighted else None

    @property
    def affix(self) -> Optional[str]:
        """"prefix" / "suffix" when the item or the game data tells, else None."""
        return getattr(self.info, "affix", None)

    @property
    def tag(self) -> tuple[str, str]:
        """``(label, style)`` of the coloured kind tag: Pseudo, Implicit, Prefix, Suffix, Fractured,
        Crafted, Desecrated, Rune, Enchant, Skill, Base. Plain explicit lines show their affix side;
        ``Explicit`` when neither the item nor the game data knows it (uniques)."""
        if self.label:
            return self.label, "base"
        if self.kind == "explicit":
            return (self.affix.title(), self.affix) if self.affix else ("Explicit", "explicit")
        return KIND_LABELS.get(self.kind) or self.kind.title(), self.kind

    @property
    def tag_tooltip(self) -> str:
        label, _style = self.tag
        parts = [label]
        if self.kind != "explicit" and self.affix:
            parts.append(self.affix)
        name = getattr(self.info, "name", None)
        text = " ".join(parts) + (f" “{name}”" if name else "")
        if self.tier:
            count = getattr(self.info, "tier_count", None)
            text += f" · tier {self.tier}" + (f" of {count}" if count else "")
        return text

    @property
    def segments(self) -> list[tuple[str, bool]]:
        """The row text cut into ``(text, is_roll_range)`` pieces: ``+163 (150–164) to maximum Mana``."""
        info = self.info
        own = getattr(info, "text", None)
        if self.kind == "pseudo" or not own or not self.text.startswith(own):
            return [(self.text, False)]
        return annotated_text(own, getattr(info, "ranges", None) or []) + \
            ([(self.text[len(own):], False)] if len(self.text) > len(own) else [])


def annotated_text(text: str, ranges: Iterable[Optional[tuple[float, float]]]) -> list[tuple[str, bool]]:
    """``"+163 to maximum Mana", [(150, 164)]`` -> ``[("+163", False), ("150–164", True), (" to maximum
    Mana", False)]``. The n-th number of the text takes the n-th range; fixed ranges (min = max) and
    texts whose number count does not match the ranges are left alone."""
    ranges = list(ranges or [])
    numbers = list(_NUMBER_RE.finditer(text or ""))
    if not ranges or len(numbers) != len(ranges):
        return [(text or "", False)]
    out: list[tuple[str, bool]] = []
    pos = 0
    for match, rng in zip(numbers, ranges):
        if not rng or rng[0] == rng[1]:
            continue
        out.append((text[pos:match.end()], False))
        out.append((f"{format_bound(rng[0])}–{format_bound(rng[1])}", True))
        pos = match.end()
    if pos < len(text):
        out.append((text[pos:], False))
    return out or [(text, False)]


def _decimals(*values: Optional[float]) -> bool:
    return any(v is not None and not float(v).is_integer() for v in values)


def slider_bounds(value: Optional[float], rng: Optional[tuple[float, float]] = None
                  ) -> Optional[tuple[float, float, float]]:
    """``(low, high, step)`` for a roll slider, or None for rows without a number.

    The range covers the modifier's roll range (when known) and the roll itself, extended down to half
    the roll so a looser minimum can be dialled in. Step is 1 for whole numbers, 0.1 / 0.01 for decimals."""
    if value is None:
        return None
    v = float(value)
    lo_r, hi_r = (min(rng), max(rng)) if rng else (v, v)
    if v >= 0:
        low, high = min(lo_r, v * 0.5), max(hi_r, v)
    else:
        low, high = min(lo_r, v), max(hi_r, v * 0.5)
    decimals = _decimals(v, *(rng or ()))
    step = 1.0
    if decimals:
        step = 0.01 if max(abs(low), abs(high)) < 10 else 0.1
    low = math.floor(low / step) * step
    high = math.ceil(high / step) * step
    if high <= low:
        high = low + step
    return (round(low, 4), round(high, 4), step)


def apply_slider(row: ModRow, value: float) -> bool:
    """Slider moved: set the slider's bound unless the user typed that bound by hand."""
    if row.slider is None or row.weighted:
        return False
    attr = row.bound_attr
    if row.manual_min if attr == "min" else row.manual_max:
        return False
    low, high, step = row.slider
    value = min(max(float(value), low), high)
    value = round(round(value / step) * step, 4)
    setattr(row.filter, attr, value)
    return True


def set_manual(row: ModRow, which: str, text: str) -> Optional[float]:
    """User typed a Min/Max. Raises ValueError on bad text (the bound is left unchanged)."""
    value = parse_bound(text)
    setattr(row.filter, which, value)
    if which == "min":
        row.manual_min = True
    else:
        row.manual_max = True
    return value


def reset_row(row: ModRow, check: Optional["Check"] = None) -> None:
    """Right-click on the checkbox: back to the item's defaults (bounds, enabled, manual flags and,
    when the ``check`` is given, the weight)."""
    if check is not None and row.weight != row.default_weight:
        set_weight(check, row, row.default_weight)
    if not row.weighted:
        row.filter.min, row.filter.max = row.default_min, row.default_max
    row.filter.enabled = row.default_enabled
    row.manual_min = row.manual_max = False
    if check is not None:
        sync_weight_group(check)


def nudge(row: ModRow, direction: int) -> bool:
    """Mouse wheel over a row: move its slider by one point (one step for decimal rolls)."""
    if row.slider is None:
        return False
    low, high, step = row.slider
    unit = 1.0 if step >= 1 or (high - low) >= 10 else step
    current = getattr(row.filter, row.bound_attr)
    if current is None:
        current = row.value if row.value is not None else low
    return apply_slider(row, current + unit * (1 if direction > 0 else -1))


def _row_range(info: Any, value: Optional[float]) -> Optional[tuple[float, float]]:
    """Trade-unit range of a mod: one range as is; "Adds # to #" ranges averaged like the trade value."""
    if info is None or not info.ranges:
        return None
    ranges = [r for r in info.ranges if r]
    if not ranges or len(ranges) != len(info.ranges):
        return None
    if len(ranges) == 1:
        lo, hi = ranges[0]
    else:
        lo = sum(min(r) for r in ranges) / len(ranges)
        hi = sum(max(r) for r in ranges) / len(ranges)
    lo, hi = min(lo, hi), max(lo, hi)
    if value is not None and value < 0 < hi:
        lo, hi = -hi, -lo                       # "reduced" searched as negative "increased"
    return (lo, hi)


def build_rows(query: Any, item: Any, infos: list, stats: Any, data: Any, *, rules: Iterable[dict] = (),
               tier_limit: int = 0, apply_rules: bool = True) -> list[ModRow]:
    """Rows for every stat filter of the query, with Valuable rules applied to a new item.

    ``stats`` is ``core.trade.map_item(item, data)``: it links trade stat ids to the item's lines.
    Pseudo rows replace their source lines (those stay disabled). Local defence lines already counted
    in an enabled Armour/Evasion/Energy Shield filter are disabled ("not sent twice")."""
    by_display = {}
    for info in infos:
        by_display.setdefault((info.kind, info.text), info)
        by_display.setdefault((None, info.text), info)
    mapped_by_key = {(m.id, m.kind): m for m in getattr(stats, "matched", [])}
    replaced = {i for p in getattr(stats, "pseudo", []) if p.default and p.value > 0 for i in p.sources}
    has_pseudo = {f.id for g in query.groups for f in g.filters if (f.kind or f.id.split(".", 1)[0]) == "pseudo"}
    rows: list[ModRow] = []
    for group in query.groups:
        for flt in group.filters:
            kind = flt.kind or (flt.id.split(".", 1)[0] if "." in flt.id else "explicit")
            mapped = mapped_by_key.get((flt.id, kind))
            info = None
            if mapped is not None:
                first = (mapped.display or "").split(" / ")[0]
                info = by_display.get((kind, first)) or by_display.get((None, first))
            text = (mapped.display if mapped is not None and mapped.display else flt.text) or flt.id
            row = ModRow(flt, text, kind, flt.value, None, getattr(info, "tier", None), info,
                         getattr(info, "label", None))
            row.group = group.type
            row.replaced = bool(has_pseudo) and kind != "pseudo" and flt.id in replaced
            row.range = _row_range(info, flt.value)
            if kind == "pseudo" and flt.value is not None:
                row.text = (flt.text or flt.id).replace("#", format_bound(round(flt.value, 2)), 1)
            entry = data.stats.by_id(flt.id) if data is not None else None
            if entry is not None and entry.local and kind in ii.EXPLICIT_KINDS + ("rune",):
                low = (entry.text or "").lower()
                for name, fid in _DEFENCE_FILTERS:
                    fv = query.filters.get(fid)
                    if name in low and fv is not None and fv.enabled and not fv.empty:
                        row.covered_by = fid
                        break
            rows.append(row)
    if apply_rules:
        mark_hidden(rows, item, rules)
        for row, enabled in zip(rows, valuable_selection(rows, item, rules, tier_limit)):
            row.filter.enabled = enabled
    for r in rows:
        r.default_enabled, r.default_min, r.default_max = r.filter.enabled, r.filter.min, r.filter.max
        r.default_weight = r.weight
    return rows


# ---------------------------------------------------------------------------------------------------
# Selection presets (Valuable / All / None), price margin, weighted sum
# ---------------------------------------------------------------------------------------------------

PRESETS = (("valuable", "Valuable"), ("all", "All"), ("none", "None"))


def rules_apply(item: Any) -> bool:
    """Valuable rules pick modifiers on rare, magic and normal gear. Uniques and stackables (currency,
    gems, socketables, fragments) are searched by name, so the rules leave them alone."""
    if getattr(item, "rarity", "") == "Unique":
        return False
    return not (getattr(item, "category", None) in ("gem", "currency", "socketable", "fragment") or
                getattr(item, "rarity", "") in ("Gem", "Currency"))


def mark_hidden(rows: Iterable[ModRow], item: Any, rules: Iterable[dict]) -> None:
    """Set ``row.hidden`` for the rows a hide rule matches (never on uniques and stackables)."""
    active = rules_apply(item)
    rules = list(rules or ())
    for row in rows:
        row.hidden = active and rule_action([row.text, row.filter.text], rules) == "hide"


def valuable_selection(rows: list[ModRow], item: Any, rules: Iterable[dict] = (), tier_limit: int = 0
                       ) -> list[bool]:
    """Which rows the "Valuable" preset ticks, in row order.

    Rare / magic / normal gear: explicit-type and pseudo rows that a select rule matches, or whose tier
    is ``tier_limit`` or better; never rows hidden by a rule, already inside a pseudo total, or already
    counted in a defence filter. When nothing qualifies the best three explicit lines are taken so the
    search still means something. Uniques: nothing (the name is the search). Stackables: the query
    builder's own defaults."""
    rules = list(rules or ())
    if not rules_apply(item):
        if getattr(item, "rarity", "") == "Unique":
            return [False] * len(rows)
        return [(r.kind in ii.EXPLICIT_KINDS or r.kind == "pseudo") and not r.replaced and not r.covered_by
                for r in rows]
    out = []
    for row in rows:
        action = rule_action([row.text, row.filter.text], rules)
        if action == "hide" or row.replaced or row.covered_by:
            out.append(False)
        elif row.kind in ii.EXPLICIT_KINDS or row.kind == "pseudo":
            tier_ok = bool(tier_limit) and row.tier is not None and row.tier <= tier_limit and \
                row.kind in ii.EXPLICIT_KINDS
            out.append(action == "select" or tier_ok)
        else:
            out.append(False)
    if rows and not any(out):
        candidates = [i for i, r in enumerate(rows) if r.kind in ii.EXPLICIT_KINDS + ("pseudo",)
                      and rule_action([r.text, r.filter.text], rules) != "hide"
                      and not r.replaced and not r.covered_by]
        candidates.sort(key=lambda i: (rows[i].tier or 99, -(abs(rows[i].value) if rows[i].value is not None else 0)))
        for i in candidates[:3]:
            out[i] = True
    return out


def preset_selection(check: "Check", preset: str, rules: Iterable[dict] = (), tier_limit: int = 0) -> list[bool]:
    """Row ticks of a preset. ``all`` is every distinct modifier: rows hidden by a rule, lines already
    inside a pseudo total and local defence lines already in a defence filter stay out, because sending
    them would ask for the same value twice."""
    rows = check.rows
    if preset == "none":
        return [False] * len(rows)
    if preset == "all":
        return [not (r.hidden or r.replaced or r.covered_by) for r in rows]
    if preset == "valuable":
        return valuable_selection(rows, check.item, rules, tier_limit)
    raise ValueError(f"unknown preset {preset!r}")


def apply_preset(check: "Check", preset: str, rules: Iterable[dict] = (), tier_limit: int = 0) -> int:
    """Tick the rows of a preset; returns how many are selected."""
    for row, enabled in zip(check.rows, preset_selection(check, preset, rules, tier_limit)):
        row.filter.enabled = enabled
    sync_weight_group(check)
    return sum(1 for r in check.rows if r.filter.enabled)


def current_preset(check: "Check", rules: Iterable[dict] = (), tier_limit: int = 0) -> Optional[str]:
    """The preset the current ticks equal, or None for a hand-made selection. Nothing ticked is always
    "none"; otherwise "valuable" wins a tie with "all"."""
    state = [bool(r.filter.enabled) for r in check.rows]
    if not any(state):
        return "none"
    for preset, _label in PRESETS:
        if preset_selection(check, preset, rules, tier_limit) == state:
            return preset
    return None


def selection_counts(rows: Iterable[ModRow]) -> tuple[int, int]:
    """``(selected, total)`` for the "N of M stats" counter."""
    rows = list(rows)
    return sum(1 for r in rows if r.filter.enabled), len(rows)


def apply_margin(check: "Check", margin: float) -> float:
    """Price margin moved: every bound that was not typed by hand becomes ``margin`` % of the roll
    again, the DPS / defence filters are re-derived and the weighted-sum minimum follows."""
    from core import trade
    margin = min(100.0, max(1.0, float(margin)))
    check.margin = margin
    relax = margin / 100.0
    for row in check.rows:
        if row.value is None or row.weighted:
            continue
        attr = row.bound_attr
        bound = trade.relaxed_bound(row.value, relax)
        if attr == "min":
            row.default_min = bound
        else:
            row.default_max = bound
        if not (row.manual_min if attr == "min" else row.manual_max):
            setattr(row.filter, attr, bound)
    check.projections = apply_projection_filters(check.query, check.item, margin)
    edps = check.query.filters.get("edps")
    value = getattr(check.item, "edps", None)
    if edps is not None and value:
        edps.min = trade.relaxed_bound(float(round(value)), relax)
    sync_weight_group(check)
    return margin


def _remove_filter(query: Any, flt: Any) -> None:
    for group in query.groups:
        for index, other in enumerate(group.filters):
            if other is flt:                      # identity: equal rows of two kinds must not be confused
                del group.filters[index]
                return


def set_weight(check: "Check", row: ModRow, weight: Optional[float]) -> bool:
    """Give the row a weight, or take it away with ``None``.

    A weighted row leaves the required ("and") rows and joins one weighted-sum group: the search then
    asks for ``sum(roll x weight) >= margin % of this item's own sum`` instead of a minimum per row, so
    a listing may be weak in one weighted modifier when it is strong in another. Weighted rows carry no
    bounds of their own. Raises ValueError for zero / non-finite weights; False for rows without a
    number."""
    from core import trade
    if row.value is None:
        return False
    query = check.query
    if weight is None:
        if row.weighted:
            _remove_filter(query, row.filter)
            query.group("and").filters.append(row.filter)
            row.group = "and"
            row.filter.weight = None
            row.filter.min = row.filter.max = None
            setattr(row.filter, row.bound_attr, trade.relaxed_bound(row.value, check.margin / 100.0))
            row.manual_min = row.manual_max = False
    else:
        weight = float(weight)
        if not math.isfinite(weight) or weight == 0:
            raise ValueError("a weight is a number other than zero")
        if not row.weighted:
            _remove_filter(query, row.filter)
            target = next((g for g in query.groups if g.type in _WEIGHT_TYPES), None)
            if target is None:
                target = query.add_group(WEIGHT_GROUP)
            target.filters.append(row.filter)
            row.group = target.type
            row.filter.min = row.filter.max = None
            row.manual_min = row.manual_max = False
        row.filter.weight = weight
    sync_weight_group(check)
    return True


def sync_weight_group(check: "Check") -> None:
    """Keep the weighted-sum group's minimum at ``margin`` % of the item's own weighted sum of the
    ticked rows; an emptied group leaves the query."""
    from core import trade
    query = check.query
    relax = check.margin / 100.0
    for group in [g for g in query.groups if g.type in _WEIGHT_TYPES]:
        if not group.filters:
            query.groups[:] = [g for g in query.groups if g is not group]
            continue
        active = [f for f in group.filters if f.enabled and f.value is not None and f.weight]
        total = round(sum(f.value * f.weight for f in active), 2)
        group.max = None
        if not active:
            group.min = None
        elif total >= 0:
            group.min = trade.relaxed_bound(total, relax)
        else:
            group.min = math.floor(total / relax * 100) / 100.0 if relax > 0 else total


def weight_summary(check: "Check") -> Optional[tuple[int, float, Optional[float]]]:
    """``(rows, own_sum, minimum)`` of the ticked weighted rows, or None when no row is weighted."""
    rows = [r for r in check.rows if r.weighted and r.filter.enabled and r.value is not None and r.filter.weight]
    if not rows:
        return None
    group = next((g for g in check.query.groups if g.type in _WEIGHT_TYPES), None)
    return len(rows), round(sum(r.value * r.filter.weight for r in rows), 2), group.min if group else None


# ---------------------------------------------------------------------------------------------------
# Item-level filters: tri-states, quality projection, exact base
# ---------------------------------------------------------------------------------------------------

TRI_FILTERS = (("corrupted", "Corrupted"), ("mirrored", "Mirrored"), ("sanctified", "Sanctified"))
TRI_OPTIONS = (("any", "Any"), ("yes", "Yes"), ("no", "No"))


def default_tri_states(item: Any) -> dict[str, str]:
    """Per-item defaults: the item's own state is searched ("yes"); an uncorrupted unique searches
    uncorrupted copies (corruption changes a unique's value); everything else "any"."""
    flags = getattr(item, "flags", None)
    out = {}
    for fid, _label in TRI_FILTERS:
        if getattr(flags, fid, False):
            out[fid] = "yes"
        elif fid == "corrupted" and getattr(item, "rarity", "") == "Unique":
            out[fid] = "no"
        else:
            out[fid] = "any"
    return out


def apply_tri_state(query: Any, fid: str, state: str) -> None:
    query.set_option(fid, True if state == "yes" else False if state == "no" else None)


def tri_state_of(query: Any, fid: str) -> str:
    value = query.filters.get(fid)
    if value is None or value.option is None:
        return "any"
    return "yes" if value.option == "true" else "no"


def apply_projection_filters(query: Any, item: Any, margin: float) -> list:
    """Re-derive pDPS / Armour / Evasion / ES minimums: the 20 %-quality projection when the item can
    still take quality, else its current value; both times the price margin."""
    from core import trade
    projections = {p.key: p for p in ii.quality_projection(item)}
    relax = margin / 100.0
    for fid, attr in (("pdps", "pdps"), ("ar", "armour"), ("ev", "evasion"), ("es", "energy_shield")):
        existing = query.filters.get(fid)
        if existing is None:
            continue
        value = projections[fid].projected if fid in projections else getattr(item, attr, None)
        if value:
            existing.min = trade.relaxed_bound(float(round(value)), relax)
    return list(projections.values())


def set_exact_base(query: Any, item: Any, exact: bool, data: Any = None) -> None:
    """Search the exact base type, or the item category."""
    from core import trade
    base = getattr(item, "base_type", None)
    if exact and base:
        query.type = base
        if "category" in query.filters:
            query.filters["category"].enabled = False
    else:
        if getattr(item, "rarity", "") != "Unique":
            query.type = None
        option = trade.CLASS_CATEGORY.get(getattr(item, "item_class", None) or "")
        if option:
            query.set_option("category", option)


# ---------------------------------------------------------------------------------------------------
# Currency conversion (Divine converter) — rates from core.economy
# ---------------------------------------------------------------------------------------------------

SHORT_CURRENCY = {"exalted": "ex", "divine": "div", "chaos": "c", "annul": "annul", "mirror": "mirror"}


class EconomyConverter:
    """``core.trade`` price converter backed by the economy engine; values in Exalted Orbs.
    Thread-safe; lookups are memoised for the life of the converter (one search)."""
    reference = "exalted"

    def __init__(self, engine: Any = None):
        self._engine = engine
        self._cache: dict[str, Optional[float]] = {"exalted": 1.0}
        self._lock = threading.Lock()

    @property
    def engine(self):
        if self._engine is None:
            from core import economy
            self._engine = economy.get_engine()
        return self._engine

    def rate(self, currency: str) -> Optional[float]:
        """Exalted per one unit of ``currency``."""
        with self._lock:
            if currency in self._cache:
                return self._cache[currency]
        try:
            value = self.engine.price_in(currency, "exalted")
            value = float(value) if value is not None else None
        except Exception:
            value = None
        with self._lock:
            self._cache[currency] = value
        return value

    def convert(self, amount: float, currency: str) -> Optional[float]:
        rate = self.rate(currency)
        return None if rate is None or amount is None else float(amount) * rate

    __call__ = convert


@dataclass
class Rates:
    """Snapshot of the reference rates for the converter strip and price tooltips (GTK thread safe)."""
    exalted_per_divine: Optional[float] = None
    chaos_per_divine: Optional[float] = None
    label: str = ""                         #: provenance and age ("Bundled offline snapshot from ...")
    bundled: bool = False

    @property
    def known(self) -> bool:
        return bool(self.exalted_per_divine)


def load_rates(engine: Any = None) -> Rates:
    """Blocking (reads the economy store): worker thread only."""
    try:
        if engine is None:
            from core import economy
            engine = economy.get_engine()
        rates = engine.rates()
        status = engine.status()
        ex = rates.get("exalted")
        ch = rates.get("chaos")
        return Rates(float(ex) if ex else None, float(ch) if ch else None, status.label,
                     status.state == "bundled")
    except Exception as exc:
        return Rates(label=f"No currency rates ({exc})")


def conversions(amount_ex: Optional[float], rates: Rates) -> dict[str, Optional[float]]:
    """An Exalted amount in Divine / Exalted / Chaos."""
    if amount_ex is None:
        return {"divine": None, "exalted": None, "chaos": None}
    div = amount_ex / rates.exalted_per_divine if rates.exalted_per_divine else None
    chaos = div * rates.chaos_per_divine if div is not None and rates.chaos_per_divine else None
    return {"divine": div, "exalted": float(amount_ex), "chaos": chaos}


def _fmt(value: Optional[float]) -> str:
    if value is None:
        return "—"
    if abs(value) >= 100:
        return f"{value:,.0f}"
    if abs(value) >= 10:
        return f"{value:,.1f}".rstrip("0").rstrip(".")
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def price_text(amount_ex: Optional[float], rates: Rates) -> str:
    """Main display: Divine when the amount is worth at least 3/4 of a Divine, else Exalted."""
    if amount_ex is None:
        return "—"
    if rates.exalted_per_divine and amount_ex >= 0.75 * rates.exalted_per_divine:
        return f"{_fmt(amount_ex / rates.exalted_per_divine)} div"
    return f"{_fmt(amount_ex)} ex"


def conversion_tooltip(amount_ex: Optional[float], rates: Rates) -> Optional[str]:
    if amount_ex is None:
        return None
    if not rates.known:
        return f"{_fmt(amount_ex)} Exalted · no Divine rate available"
    c = conversions(amount_ex, rates)
    return (f"≈ {_fmt(c['divine'])} Divine · {_fmt(c['exalted'])} Exalted · {_fmt(c['chaos'])} Chaos\n"
            f"Rates: {rates.label}")


def converter_strip_text(rates: Rates) -> str:
    if not rates.known:
        return "No Divine rate"
    text = f"1 div = {_fmt(rates.exalted_per_divine)} ex"
    if rates.chaos_per_divine:
        text += f" = {_fmt(rates.chaos_per_divine)} c"
    return text


# ---------------------------------------------------------------------------------------------------
# Preparing a check
# ---------------------------------------------------------------------------------------------------


def item_key(text: str) -> str:
    """Identity of an item copy (whitespace-normalised), shared by history and observations."""
    norm = "\n".join(line.strip() for line in (text or "").replace("\r", "\n").split("\n") if line.strip())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def economy_name(item: Any) -> Optional[str]:
    """Name the economy engine may know: unique name, or the stackable's type. Uncut gems are priced
    per level, so theirs carries it: ``Uncut Skill Gem (Level 19)``."""
    if getattr(item, "rarity", "") == "Unique":
        return getattr(item, "name", None)
    if getattr(item, "rarity", "") in ("Currency", "Gem") or \
            getattr(item, "category", None) in ("currency", "socketable", "fragment", "gem"):
        name = getattr(item, "base_type", None) or getattr(item, "name", None)
        level = getattr(item, "gem_level", None)
        if name and level and name.lower().startswith("uncut ") and "(level" not in name.lower():
            return f"{name} (Level {level})"
        return name
    return None


def exchange_target(item: Any, data: Any = None) -> Optional[str]:
    """Currency-exchange id for stackables (currency, runes, soul cores, uncut gems ...), else None."""
    if not (getattr(item, "rarity", "") in ("Currency",) or
            getattr(item, "category", None) in ("currency", "socketable", "fragment") or
            (getattr(item, "base_type", "") or "").lower().startswith("uncut ")):
        return None
    names = [n for n in (getattr(item, "base_type", None), getattr(item, "name", None)) if n]
    level = getattr(item, "gem_level", None)
    if level and names and names[0].lower().startswith("uncut "):
        names.insert(0, f"{names[0]} (Level {level})")
    try:
        from core import gamedata
        for name in names:
            found = gamedata.find_item(name)
            if found is not None and getattr(found, "exchange_id", None):
                return found.exchange_id
    except Exception:
        pass
    if data is not None:
        for name in names:
            ident = data.currency_id(name)
            if ident:
                return ident
    return None


@dataclass
class Check:
    """Everything the view shows for one item before searching."""
    text: str
    item: Any
    infos: list
    query: Any
    rows: list
    stats: Any
    projections: list
    slots: Any
    tri: dict
    exchange: Optional[str] = None
    economy: Optional[str] = None
    key: str = ""
    history_id: Optional[int] = None
    margin: float = 90.0                   #: price margin the automatic bounds were derived with

    @property
    def rules_apply(self) -> bool:
        return rules_apply(self.item)


def prepare_check(text: str, data: Any, league: str, *, margin: float = 90, rules: Iterable[dict] = (),
                  tier_limit: int = 0, listed: str = "1week", status: str = "available",
                  saved_query: Any = None) -> Check:
    """Parse + enrich + build the editable query (blocking: game data lookups; worker thread)."""
    from core import trade
    from core.item import parse_item
    item = parse_item(text)
    infos = ii.analyse_mods(item)
    stats = trade.map_item(item, data)
    if saved_query is not None:
        query = saved_query
        query.league = league or query.league
        projections = ii.quality_projection(item)
        rows = build_rows(query, item, infos, stats, data, apply_rules=False)
        mark_hidden(rows, item, rules)
        tri = {fid: tri_state_of(query, fid) for fid, _ in TRI_FILTERS}
    else:
        query = trade.build_query(item, data, league=league, relax=margin / 100.0, stats=stats,
                                  status=status if status in trade.STATUS_OPTIONS else "available")
        projections = apply_projection_filters(query, item, margin)
        if listed and listed in trade.LISTED_OPTIONS:
            query.set_listed(listed)
        tri = default_tri_states(item)
        for fid, state in tri.items():
            apply_tri_state(query, fid, state)
        rows = build_rows(query, item, infos, stats, data, rules=rules, tier_limit=tier_limit)
    slots = ii.affix_slots(item, infos)
    return Check(text, item, infos, query, rows, stats, projections, slots, tri,
                 exchange_target(item, data), economy_name(item), item_key(text), margin=float(margin))


# ---------------------------------------------------------------------------------------------------
# What the header and the result block say about an item
# ---------------------------------------------------------------------------------------------------

_RANGE_LABELS = {"ilvl": "Item level", "quality": "Quality", "rune_sockets": "Rune sockets", "pdps": "Physical DPS",
                 "edps": "Elemental DPS", "ar": "Armour", "ev": "Evasion", "es": "Energy Shield",
                 "gem_level": "Gem level", "map_tier": "Waystone tier", "gem_sockets": "Gem sockets"}
_STATE_LABELS = {"corrupted": ("Corrupted", "Not corrupted"), "mirrored": ("Mirrored", "Not mirrored"),
                 "sanctified": ("Sanctified", "Not sanctified"), "identified": ("Identified", "Unidentified")}


def item_meta(item: Any) -> list[str]:
    """The line under the item name: category, rarity, item level, quality and what else identifies the
    copy (gem level, waystone tier, stack)."""
    out = []
    category = getattr(item, "item_class", None) or (getattr(item, "category", None) or "").title()
    if category:
        out.append(str(category))
    rarity = getattr(item, "rarity", None)
    if rarity and rarity != category:
        out.append(str(rarity))
    if getattr(item, "item_level", None):
        out.append(f"Item level {item.item_level}")
    if getattr(item, "gem_level", None):
        out.append(f"Level {item.gem_level}")
    if getattr(item, "waystone_tier", None):
        out.append(f"Tier {item.waystone_tier}")
    if getattr(item, "quality", None):
        out.append(f"Quality {item.quality:g}%")
    stack = getattr(item, "stack_size", None)
    if stack and stack > 1:
        out.append(f"Stack of {stack}")
    return out


def header_names(item: Any) -> tuple[str, str]:
    """``(name, base)`` for the one-line header; the base is empty when the name already says it."""
    name = getattr(item, "name", None) or getattr(item, "base_type", None) or "Item"
    base = getattr(item, "base_type", None) or ""
    if not base or base.casefold() in name.casefold():
        base = ""
    return name, base


def icon_key(item: Any, known: Callable[[str], Any]) -> Optional[str]:
    """Key of the item's picture: the first of unique name / economy name / base type that ``known``
    (the icon index lookup) recognises, or None when there is no picture of this item."""
    names = [getattr(item, "name", None) if getattr(item, "rarity", "") == "Unique" else None,
             economy_name(item), getattr(item, "base_type", None), getattr(item, "name", None)]
    for name in names:
        try:
            if name and known(name):
                return name
        except Exception:
            return None
    return None


def _bound_text(label: str, low: Optional[float], high: Optional[float]) -> str:
    if low is not None and high is not None:
        return f"{label} {format_bound(low)}" if low == high else f"{label} {format_bound(low)}–{format_bound(high)}"
    if low is not None:
        return f"{label} ≥ {format_bound(low)}"
    return f"{label} ≤ {format_bound(high)}"


def filter_summary(query: Any, data: Any = None) -> list[str]:
    """Readable list of everything the search asks for besides the ticked modifiers: name / base /
    category, the numeric filters (``Armour ≥ 2767``), item states, price limit, listing age."""
    from core import trade
    out = [x for x in (query.name, query.type) if x]
    filters = query.filters

    def active(fid):
        value = filters.get(fid)
        return value if value is not None and value.enabled and not value.empty else None

    category = active("category")
    if category is not None:
        text = None
        try:
            options = dict(data.filter_options("category")) if data is not None else {}
            text = options.get(category.option)
        except Exception:
            text = None
        out.append(str(text or category.option))
    rarity = active("rarity")
    if rarity is not None and rarity.option:
        out.append({"nonunique": "Any non-unique rarity", "unique": "Unique"}.get(rarity.option, str(rarity.option).title()))
    for fid, label in _RANGE_LABELS.items():
        value = active(fid)
        if value is not None and (value.min is not None or value.max is not None):
            out.append(_bound_text(label, value.min, value.max))
    for fid, (yes, no) in _STATE_LABELS.items():
        value = active(fid)
        if value is not None and value.option in ("true", "false"):
            out.append(yes if value.option == "true" else no)
    price = active("price")
    if price is not None and (price.min is not None or price.max is not None):
        out.append(_bound_text("Price", price.min, price.max) + f" {price.option or 'exalted equivalent'}")
    listed = active("indexed")
    if listed is not None and listed.option in trade.LISTED_OPTIONS:
        out.append("Listed " + trade.LISTED_OPTIONS[listed.option].lower())
    if query.status in trade.STATUS_OPTIONS and query.status != "any":
        out.append(trade.STATUS_OPTIONS[query.status])
    return out


# ---------------------------------------------------------------------------------------------------
# Searching
# ---------------------------------------------------------------------------------------------------


@dataclass
class Outcome:
    """Result of one Search, ready for display. Amounts are in Exalted Orbs."""
    kind: str                               #: "listings" | "exchange"
    rows: list = field(default_factory=list)
    total: int = 0
    count: int = 0
    cheapest: Optional[float] = None
    median: Optional[float] = None
    suggested: Optional[float] = None
    unpriced: int = 0
    url: Optional[str] = None
    fetched_at: float = 0.0
    source: str = "network"
    stale: bool = False
    error: Optional[str] = None
    simplified: bool = False
    dropped: list = field(default_factory=list)
    league: str = ""
    raw: Any = None


def listing_rows(listings: Iterable[Any], converter: Any = None) -> list[dict]:
    rows = []
    for listing in listings:
        price = listing.price
        normalized = price.normalized if price is not None else None
        if price is not None and normalized is None and converter is not None:
            try:
                normalized = converter.convert(price.amount, price.currency)
            except Exception:
                normalized = None
        rows.append({
            "listing": listing,
            "price": f"{format_bound(price.amount)} {SHORT_CURRENCY.get(price.currency, price.currency)}"
            if price is not None else "—",
            "ex": normalized,
            "ilvl": listing.item.ilvl,
            "age": listing.age(),
            "age_text": listing.age_text() if listing.indexed_at else "—",
            "seller": listing.account or "—",
            "online": listing.online,
            "status": listing.status,
            "instant": listing.instant,
            "name": listing.item.display_name,
        })
    return rows


def run_search(check: Check, client: Any, converter: Any = None, *, fetch: int = 20) -> Outcome:
    """Blocking. Listings search, or bulk exchange for stackables. Raises ``core.trade.TradeError``."""
    query = check.query
    if check.exchange:
        have = "divine" if check.exchange == "exalted" else "exalted"
        res = client.exchange(query.league, have, check.exchange)
        rows, ratios = [], []
        for offer in res.offers:
            ratio = offer.ratio
            ex_value = None
            if ratio is not None:
                ex_value = ratio if have == "exalted" else (converter.convert(ratio, have) if converter else None)
                ratios.append(ex_value)
            rows.append({"listing": offer, "price": f"{format_bound(offer.pay_amount)} {SHORT_CURRENCY.get(have, have)}"
                         f" → {format_bound(offer.get_amount)}", "ex": ex_value, "ilvl": offer.stock,
                         "age": offer.indexed_at and max(0.0, time.time() - offer.indexed_at),
                         "age_text": offer.age_text(), "seller": offer.account or "—", "online": offer.online,
                         "status": offer.status, "instant": False, "name": check.item.display_name})
        priced = sorted(r for r in ratios if r is not None)
        median = res.median_ratio(10)
        if median is not None and have != "exalted":
            median = converter.convert(median, have) if converter else None
        return Outcome("exchange", rows, res.total, len(rows), priced[0] if priced else None, median, median,
                       len(rows) - len(priced), res.url, getattr(res, "fetched_at", time.time()),
                       getattr(res, "source", "network"), bool(getattr(res, "stale", False)),
                       str(res.error) if getattr(res, "error", None) else None, league=query.league, raw=res)
    res = client.search(query, fetch=fetch)
    stats = res.stats(converter)
    error = None
    if res.error is not None:
        error = getattr(res.error, "message", None) or str(res.error)
    return Outcome("listings", listing_rows(res.listings, converter), res.total, stats.count, stats.min,
                   stats.median, stats.suggested, stats.unpriced, res.url, res.fetched_at, res.source,
                   res.stale, error, res.simplified, list(res.dropped), res.league, raw=res)


def error_text(error: BaseException) -> tuple[str, str]:
    """``(title, detail)`` for a failed search."""
    kind = getattr(error, "kind", None)
    message = getattr(error, "message", None) or str(error)
    titles = {"offline": "You are offline", "rate_limited": "Trade site rate limit reached",
              "blocked": "The trade site refused the request", "auth": "Trade session rejected",
              "complexity": "Query too complex", "invalid": "The trade site rejected the query",
              "not_found": "League not found", "network": "Could not reach the trade site"}
    title = titles.get(kind, "Search failed")
    retry_after = getattr(error, "retry_after", None)
    if kind == "rate_limited" and retry_after:
        message = f"{message} Try again in {math.ceil(retry_after)} s."
    return title, message


# ---------------------------------------------------------------------------------------------------
# Local price observations (7-day chart for items the economy feeds do not price)
# ---------------------------------------------------------------------------------------------------

_OBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS price_checker_observations(
    id INTEGER PRIMARY KEY,
    item_key TEXT NOT NULL,
    league TEXT NOT NULL,
    ts REAL NOT NULL,
    value_ex REAL NOT NULL,
    listings INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS price_checker_observations_key ON price_checker_observations(item_key, league, ts);
"""


class ObservationStore:
    """Suggested/median price of each search of an item, kept 30 days (table in ``ctx.db``)."""

    KEEP_DAYS = 30

    def __init__(self, db):
        from core import storage
        self.db = db
        storage.migrate(db, "price_checker", [storage.Migration(1, _OBS_SCHEMA, "observations")])

    def record(self, key: str, league: str, value_ex: float, listings: int = 0, ts: float | None = None) -> None:
        ts = time.time() if ts is None else ts
        with self.db:
            self.db.execute("INSERT INTO price_checker_observations(item_key, league, ts, value_ex, listings)"
                            " VALUES (?, ?, ?, ?, ?)", (key, league or "", ts, float(value_ex), int(listings)))
            self.db.execute("DELETE FROM price_checker_observations WHERE ts < ?", (ts - self.KEEP_DAYS * 86400,))

    def series(self, key: str, league: str, days: float = 7, now: float | None = None) -> list[tuple[float, float]]:
        now = time.time() if now is None else now
        rows = self.db.execute("SELECT ts, value_ex FROM price_checker_observations WHERE item_key = ? AND "
                               "league = ? AND ts >= ? ORDER BY ts", (key, league or "", now - days * 86400))
        return [(float(t), float(v)) for t, v in rows.fetchall()]


@dataclass
class ChartData:
    points: list
    unit: str              #: "div" | "ex"
    source: str            #: human label: where the numbers come from
    approximate: bool = False


def chart_data(check: Check, league: str, engine: Any = None, store: Optional[ObservationStore] = None,
               *, days: int = 7) -> ChartData:
    """7-day series: economy history (or the provider's trend, scaled to the current price) for items
    the economy feeds price; otherwise this tool's own past searches of the same item."""
    name = check.economy
    if name:
        try:
            if engine is None:
                from core import economy
                engine = economy.get_engine()
            quote = engine.quote(name)
            if quote is not None:
                points = [(t, float(v)) for t, v in engine.history(name, days * 24)]
                if len(points) >= 2:
                    return ChartData(points, "div", f"Economy history · {quote.source_label}")
                spark = engine.sparkline(name, points=24, hours=days * 24)
                now_div = float(quote.divine) if quote.divine is not None else None
                if spark.source == "provider" and spark.values and now_div:
                    last = spark.values[-1] or 100.0
                    n = len(spark.values)
                    span = (spark.end or time.time()) - (spark.start or time.time() - days * 86400)
                    start = spark.end - span if spark.end else time.time() - span
                    pts = [(start + span * i / max(1, n - 1), now_div * v / last) for i, v in enumerate(spark.values)]
                    return ChartData(pts, "div", f"Provider 7-day trend, scaled to the current price · "
                                                 f"{quote.source_label}", approximate=True)
        except Exception:
            pass
    if store is not None:
        points = store.series(check.key, league, days)
        return ChartData(points, "ex", "Your own searches of this item (suggested or median price)")
    return ChartData([], "ex", "No history yet")


# ---------------------------------------------------------------------------------------------------
# Quick Price Preview (Ctrl+C)
# ---------------------------------------------------------------------------------------------------


@dataclass
class Preview:
    title: str
    rarity: str
    known: bool
    divine: Optional[float] = None
    change: Optional[float] = None          #: percent
    change_window: str = ""
    source: str = ""
    message: str = ""


def quick_preview(text: str, engine: Any = None) -> Optional[Preview]:
    """Economy price + trend for a copied item. Never registers it anywhere. None if not an item."""
    from core.item import try_parse_item
    item = try_parse_item(text or "")
    if item is None:
        return None
    title = item.display_name or item.base_type or "Item"
    name = economy_name(item)
    if not name:
        return Preview(title, item.rarity, False, message="No market feed for this item: run a price check to "
                                                          "search similar listings.")
    try:
        if engine is None:
            from core import economy
            engine = economy.get_engine()
        quote = engine.quote(name)
        if quote is None or quote.divine is None:
            return Preview(title, item.rarity, False, message="Not listed in the economy data for this league.")
        change, window = None, ""
        ch = engine.change(name, 168)
        if ch is not None:
            days = round((ch.timestamp - ch.reference_timestamp) / 86400)
            change, window = float(ch.percent), f"{days} d trend"
        return Preview(title, item.rarity, True, float(quote.divine), change, window, quote.source_label)
    except Exception as exc:
        return Preview(title, item.rarity, False, message=f"Economy data unavailable ({exc}).")


# ---------------------------------------------------------------------------------------------------
# Recommended price: the market feed's own price of the item, never anything derived from listings
# ---------------------------------------------------------------------------------------------------


@dataclass
class Recommendation:
    """What the result block may say about an item's price.

    ``known`` only when a market feed (poe.ninja / PoE2Scout through ``core.economy``) holds a price of
    this very item; ``source`` names the feed and the age of its figure. Items no feed prices (rares,
    magic and normal gear, most gems) have no Recommendation at all: :func:`recommend` returns None."""
    name: str
    known: bool
    divine: Optional[float] = None         #: value of ONE item
    exalted: Optional[float] = None
    chaos: Optional[float] = None
    unit: str = ""                         #: headline unit: "divine" | "exalted" | "chaos"
    source: str = ""                       #: "poe.ninja, 12 min ago" / "Bundled snapshot (poe.ninja, 2026-11-30)"
    league: str = ""
    kind: str = ""                         #: "exchange" (currency exchange rate) | "listing"
    stale: bool = False
    bundled: bool = False
    change: Optional[float] = None         #: percent over ``change_window``
    change_window: str = ""
    stack: int = 1
    message: str = ""                      #: why there is no price (``known`` False)

    @property
    def amount(self) -> Optional[float]:
        """Headline amount of one item, in ``unit``."""
        return getattr(self, self.unit, None) if self.unit else None

    @property
    def stack_amount(self) -> Optional[float]:
        return self.amount * self.stack if self.amount is not None and self.stack > 1 else None

    @property
    def basis(self) -> str:
        """What kind of number this is, for the label next to the source."""
        if self.kind == "exchange":
            return "Currency exchange rate"
        if self.kind == "listing":
            return "Market feed price of listed copies, any rolls"
        return "Market feed price"


def _headline_unit(item_id: str, divine: Optional[float], exalted: Optional[float], chaos: Optional[float]) -> str:
    """Divine from 3/4 of a Divine up (never for the Divine Orb itself), else Exalted, else what exists."""
    if item_id != "divine" and divine is not None and divine >= 0.75:
        return "divine"
    if item_id != "exalted" and exalted is not None:
        return "exalted"
    if item_id == "exalted" and chaos is not None:
        return "chaos"
    return "divine" if divine is not None else ""


def recommend(item: Any, engine: Any = None) -> Optional[Recommendation]:
    """Market feed price of the item, or None when no feed prices this kind of item.

    Blocking (reads the economy store): worker thread only. A feed-priced kind the league's data does
    not list comes back with ``known`` False and the reason in ``message``."""
    name = economy_name(item)
    if not name:
        return None
    stack = int(getattr(item, "stack_size", None) or 1)
    try:
        if engine is None:
            from core import economy
            engine = economy.get_engine()
        league = engine.league
        quote = engine.quote(name)
        if quote is None or quote.divine is None:
            return Recommendation(name, False, league=league, stack=stack,
                                  message=f"The market feeds have no price for {name} in {league}.")

        def number(value):
            return float(value) if value is not None else None
        divine = float(quote.divine)
        exalted, chaos = number(engine.price_in(name, "exalted")), number(engine.price_in(name, "chaos"))
        change, window = None, ""
        ch = engine.change(name, 168)
        if ch is not None:
            days = round((ch.timestamp - ch.reference_timestamp) / 86400)
            change, window = float(ch.percent), f"{days} d"
        return Recommendation(name, True, divine, exalted, chaos, _headline_unit(quote.item_id, divine, exalted, chaos),
                              quote.source_label, league, quote.kind, bool(quote.stale), bool(quote.bundled),
                              change, window, stack)
    except Exception as exc:
        return Recommendation(name, False, stack=stack, message=f"Market data unavailable ({exc}).")


def current_league(data: Any = None) -> str:
    """Selected league: the tool's setting, else the economy league, else the first trade league."""
    ids = data.league_ids() if data is not None else []
    chosen = ""
    try:
        chosen = PREFS.get_str("league")
    except Exception:
        pass
    if chosen and (not ids or chosen in ids):
        return chosen
    try:
        from core import economy
        league = economy.get_engine().league
        if league and (not ids or league in ids):
            return league
    except Exception:
        pass
    if data is not None:
        return data.default_league()
    return "Standard"


# ---------------------------------------------------------------------------------------------------
# Shared clipboard watcher, commands, hand-over between tools
# ---------------------------------------------------------------------------------------------------


_CONNECTED: set = set()
_PAGES: "weakref.WeakSet" = weakref.WeakSet()
_PENDING: list = []


def connect_command(ctx: Any, command_id: str, handler: Callable, destination: str) -> bool:
    """Make sure the command exists in the registry and route the shell's hotkey manager to ``handler``.
    Returns False when the shell has no hotkey manager yet (the command then still opens the tool
    through the registry's ``destination`` once the shell wires it)."""
    try:
        from core.commands import Command, registry
        reg = registry()
        if command_id not in reg:
            title = "Price Check" if command_id == "price.check" else "Item Info"
            reg.register(Command(command_id, title, "Ctrl+E" if command_id == "price.check" else None,
                                 destination=destination))
    except Exception as exc:
        print("price_checker: command registry unavailable:", exc)
    hotkeys = getattr(getattr(ctx, "app", None), "hotkeys", None)
    if hotkeys is None or (id(hotkeys), command_id) in _CONNECTED:
        return False
    hotkeys.connect(command_id, handler)
    _CONNECTED.add((id(hotkeys), command_id))
    return True


def request_check(text: str, ctx: Any = None) -> None:
    """Hand an item to the Price Checker (used by Item Info and the wheel/command paths)."""
    pages = list(_PAGES)
    if pages:
        for page in pages:
            page.load_text(text, "Item Info", force=True)
    else:
        _PENDING[:] = [text]
    if ctx is not None:
        ctx.open_tool("Price Checker")


def open_link(widget: Any, url: str) -> None:
    """Open ``url`` in the browser; without one, copy it and say so."""
    from gi.repository import Gio, GLib, Gtk
    from core import ui

    def fallback(reason: str = ""):
        ui.copy_text(widget, url)
        ui.toast(widget, "No browser available here - link copied to the clipboard", "warning")

    try:
        launcher = Gtk.UriLauncher.new(url)

        def done(source, result):
            try:
                source.launch_finish(result)
            except GLib.Error as exc:
                fallback(str(exc))
        root = widget.get_root() if widget is not None else None
        launcher.launch(root if isinstance(root, Gtk.Window) else None, None, done)
    except AttributeError:            # GTK < 4.10
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error as exc:
            fallback(str(exc))


# ---------------------------------------------------------------------------------------------------
# GTK view
# ---------------------------------------------------------------------------------------------------

try:
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, GLib, Gtk
    from core import ui
except Exception:                      # pragma: no cover - logic above stays importable
    Gtk = None

_CSS = """
.pc-scale-90 { font-size: 0.9em; }
.pc-scale-100 { font-size: 1em; }
.pc-scale-110 { font-size: 1.1em; }
.pc-scale-125 { font-size: 1.25em; }
.pc-header-name { font-family: serif; font-size: 1.5em; font-weight: bold; }
.pc-header-base { font-family: serif; font-size: 1.15em; }
.pc-strip > button { padding: 1px 6px; min-height: 24px; }
.pc-strip .mt-currency-value { font-size: 0.92em; }
.pc-arrow { color: @mt_dim; }
.pc-rule { min-height: 1px; background-color: alpha(@mt_gold, 0.16); }
.pc-margin scale { padding: 4px 4px; min-height: 14px; }
.pc-rowhead { padding: 0 6px; }
.pc-counter { font-size: 0.92em; color: @mt_muted; }
.pc-colhead { font-size: 0.74em; font-weight: bold; letter-spacing: 1px; color: @mt_dim; }
.pc-modrow { padding: 1px 6px; min-height: 26px; border-top: 1px solid alpha(@mt_border, 0.7); }
.pc-modrow:hover { background-color: alpha(@mt_gold, 0.07); }
.pc-modrow.off .pc-modtext { color: @mt_muted; }
.pc-modrow.hidden-rule .pc-modtext { font-style: italic; }
.pc-modrow checkbutton { padding: 0; }
.pc-modrow scale { padding: 0 4px; min-height: 12px; }
.pc-modrow scale > marks { margin: 0; }
.pc-modrow scale > marks > mark > indicator { min-height: 3px; min-width: 1px; }
.pc-modrow entry { min-height: 22px; padding: 0 6px; font-size: 0.92em; }
.pc-modrow button.pc-eye { padding: 0; min-height: 22px; min-width: 22px; color: @mt_dim; }
.pc-modrow button.pc-eye:hover { color: @mt_gold_bright; }
.pc-tag { font-size: 0.8em; font-weight: bold; letter-spacing: 0.3px; }
.pc-tag.pseudo, .pc-tag.skill { color: @mt_muted; }
.pc-tag.implicit, .pc-tag.base { color: @mt_ivory; }
.pc-tag.explicit { color: @mt_text; }
.pc-tag.prefix { color: @mt_red; }
.pc-tag.suffix { color: @mt_blue; }
.pc-tag.fractured { color: @mt_gold; }
.pc-tag.crafted { color: mix(@mt_blue, @mt_ivory, 0.55); }
.pc-tag.desecrated { color: @mt_green; }
.pc-tag.rune { color: mix(@mt_blue, @mt_green, 0.5); }
.pc-tag.enchant { color: @mt_amber; }
.pc-result { padding-top: 4px; }
.pc-price { font-family: serif; font-size: 1.6em; font-weight: bold; color: @mt_gold_bright; }
"""
_css_done = False


def _install_css():
    global _css_done
    if _css_done:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = ui.load_css(_CSS)
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    _css_done = True


def build(ctx, key):
    return PriceCheckerPage(ctx)


_TIER_KIND = {1: "accent", 2: "success", 3: "info"}
#: Fixed column widths of a modifier row, so the rows and the column captions line up.
_COL = {"tag": 80, "slider": 128, "tier": 36, "bound": 56, "weight": 46, "eye": 24}
_COVERED = {"ar": "Armour", "ev": "Evasion", "es": "Energy Shield"}
_UNIT_TITLES = {"divine": "Divine", "exalted": "Exalted", "chaos": "Chaos"}

if Gtk is not None:

    def _fixed(widget, width: int):
        widget.set_size_request(width, -1)
        widget.set_hexpand(False)
        widget.set_valign(Gtk.Align.CENTER)
        return widget

    def _reveal(revealer, shown: bool) -> None:
        """A closed revealer still takes a slot of its box's spacing: hide it as well."""
        if shown:
            revealer.set_visible(True)
        revealer.set_reveal_child(shown)
        if not shown:
            revealer.set_visible(False)

    class _SideSplit(Gtk.Widget):
        """Main column plus a side pane that is only laid out when it is wanted *and* the widget is
        wide enough to leave the main column ``main_min`` pixels. ``side_shown`` tells which."""

        __gtype_name__ = "PcSideSplit"

        def __init__(self, main, side, *, side_width: int = 290, gap: int = 12, main_min: int = 760):
            super().__init__()
            self.main_child, self.side_child = main, side
            self.side_width, self.gap, self.main_min = side_width, gap, main_min
            self.wanted = False
            self.side_shown = False
            self.on_shown: Optional[Callable[[bool], None]] = None   #: called (idle) when the pane appears / goes
            self.set_hexpand(True)
            self.set_vexpand(True)
            main.set_parent(self)
            side.set_parent(self)
            side.set_child_visible(False)
            self.connect("destroy", self._dispose)

        def _dispose(self, *_):
            for child in (self.main_child, self.side_child):
                if child is not None and child.get_parent() is self:
                    child.unparent()
            self.main_child = self.side_child = None

        def set_wanted(self, wanted: bool) -> None:
            self.wanted = bool(wanted)
            self.queue_resize()

        def fits(self, width: Optional[int] = None) -> bool:
            width = self.get_width() if width is None else width
            return width >= self.main_min + self.gap + self.side_width

        def do_get_request_mode(self):
            return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

        def do_measure(self, orientation, for_size):
            if self.main_child is None:
                return 0, 0, -1, -1
            if orientation == Gtk.Orientation.HORIZONTAL:
                minimum, natural, _b, _nb = self.main_child.measure(orientation, -1)
                return minimum, natural + (self.gap + self.side_width if self.wanted else 0), -1, -1
            # Height for a width must never grow with the width: GTK's box layout searches the width a
            # given height needs and does not terminate on a function that jumps up where the side pane
            # starts to fit. So while the pane is wanted the height is always that of the main column
            # with the pane's room taken away (a slight over-estimate when the pane is not shown).
            width = for_size
            if width >= 0 and self.wanted:
                floor = self.main_child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
                width = max(floor, width - (self.gap + self.side_width))
            minimum, natural, _b, _nb = self.main_child.measure(orientation, width)
            return minimum, natural, -1, -1

        def do_size_allocate(self, width, height, baseline):
            if self.main_child is None:
                return
            show = self.wanted and self.fits(width)
            main_width = width - (self.gap + self.side_width) if show else width
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = 0, 0, main_width, height
            self.main_child.size_allocate(rect, -1)
            self.side_child.set_child_visible(show)
            if show:
                side = Gdk.Rectangle()
                side.x, side.y, side.width, side.height = main_width + self.gap, 0, self.side_width, height
                self.side_child.size_allocate(side, -1)
            if show != self.side_shown:
                self.side_shown = show
                GLib.idle_add(self._notify)

        def _notify(self):
            if self.on_shown is not None and self.main_child is not None:
                self.on_shown(self.side_shown)
            return False

    class ModRowWidget(Gtk.Box):
        """Checkbox · kind tag · text with its roll range · roll slider · tier · Min · Max · weight · hide.

        ``compact`` drops the slider, weight and hide columns. ``on_hide(row)`` (given when Valuable
        rules apply to the item) adds the hide button."""

        def __init__(self, row: ModRow, model: Check, on_change: Callable[[], None], *, compact: bool = False,
                     on_hide: Optional[Callable[[ModRow], None]] = None):
            super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.row, self.model, self.on_change = row, model, on_change
            self._quiet = False
            self.add_css_class("pc-modrow")
            self.check = Gtk.CheckButton(active=row.filter.enabled, valign=Gtk.Align.CENTER)
            self.check.set_tooltip_text("Include in the search · right-click to reset this row")
            self.check.connect("toggled", self._toggled)
            right = Gtk.GestureClick(button=3)
            right.connect("pressed", lambda *_: self.reset())
            self.check.add_controller(right)
            self.append(self.check)

            tag_text, tag_style = row.tag
            tag = ui.label(tag_text, f"pc-tag {tag_style}", tooltip=row.tag_tooltip)
            self.append(_fixed(tag, _COL["tag"]))

            text = ui.label(self._markup(), "pc-modtext", wrap=True, markup=True)
            text.set_hexpand(True)
            text.set_valign(Gtk.Align.CENTER)
            tip = [row.filter.text or row.filter.id]
            if row.range:
                tip.append(f"Roll range {format_bound(row.range[0])}–{format_bound(row.range[1])}")
            if row.covered_by:
                tip.append(f"Already counted in the {_COVERED[row.covered_by]} filter, so it is not sent twice")
            if row.replaced:
                tip.append("Already inside a pseudo total of this search")
            if row.hidden:
                tip.append("Hidden by a Valuable rule: not searched automatically")
            text.set_tooltip_text("\n".join(tip))
            self.append(text)
            if row.hidden:
                self.append(ui.badge("Hidden", "plain"))
                self.add_css_class("hidden-rule")

            self.scale = None
            bounds = row.slider
            if bounds and not compact:
                low, high, step = bounds
                self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, step)
                self.scale.set_draw_value(False)
                current = getattr(row.filter, row.bound_attr)
                self.scale.set_value(current if current is not None else (row.value or low))
                if row.value is not None:
                    self.scale.add_mark(row.value, Gtk.PositionType.BOTTOM, None)
                self.scale.set_tooltip_text(f"Drag to set the {row.bound_attr}imum · the mouse wheel over the "
                                            f"slider moves it by one point · the mark is this item's roll")
                self.scale.connect("value-changed", self._slid)
                scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
                scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
                scroll.connect("scroll", self._scrolled)
                self.scale.add_controller(scroll)
                self.append(_fixed(self.scale, _COL["slider"]))
            elif not compact:
                self.append(_fixed(Gtk.Box(), _COL["slider"]))

            tier_cell = Gtk.Box(halign=Gtk.Align.CENTER)
            if row.tier:
                tier_tip = f"Tier {row.tier}"
                if row.info is not None and row.info.tier_count:
                    tier_tip += f" of {row.info.tier_count}"
                badge = ui.badge(f"T{row.tier}", _TIER_KIND.get(row.tier, "neutral"), tooltip=tier_tip)
                badge.set_halign(Gtk.Align.CENTER)
                badge.set_hexpand(True)
                tier_cell.append(badge)
            self.append(_fixed(tier_cell, _COL["tier"]))

            self.min_entry = self._entry("min", "min")
            self.max_entry = self._entry("max", "max")
            self.weight_entry = None
            if not compact:
                if row.value is not None:
                    entry = Gtk.Entry(placeholder_text="wt", width_chars=1, max_width_chars=1)
                    entry.set_text(format_bound(row.weight))
                    entry.set_tooltip_text(
                        "Weight. Empty: this modifier is required on its own (Min / Max).\nWith a number it "
                        "joins the weighted-sum group instead: the search asks for the sum of roll × weight "
                        "to reach the price margin of this item's own sum, so a listing may be weaker here "
                        "when it is stronger in another weighted modifier.")
                    entry.connect("changed", self._weight_typed)
                    self.weight_entry = entry
                    self.append(_fixed(entry, _COL["weight"]))
                else:
                    self.append(_fixed(Gtk.Box(), _COL["weight"]))
                if on_hide is not None:
                    if row.hidden:
                        eye = ui.icon_button("view-conceal-symbolic", lambda: on_hide(row),
                                             "Hidden by a Valuable rule. Click to remove the rule and show "
                                             "this modifier again.")
                    else:
                        eye = ui.icon_button("view-reveal-symbolic", lambda: on_hide(row),
                                             "Hide this modifier: adds a Valuable rule, so it is left out of "
                                             "this and every later check.")
                    eye.add_css_class("pc-eye")
                    self.append(_fixed(eye, _COL["eye"]))
            self.sync()

        def _markup(self) -> str:
            escape = GLib.markup_escape_text
            out = []
            for text, is_range in self.row.segments:
                out.append(f'<span alpha="58%"> ({escape(text)})</span>' if is_range else escape(text))
            note = None
            if self.row.covered_by:
                note = f"in {_COVERED[self.row.covered_by]} filter"
            elif self.row.replaced:
                note = "in pseudo total"
            if note:
                out.append(f'<span alpha="58%" size="smaller">  · {escape(note)}</span>')
            return "".join(out)

        def _entry(self, which: str, placeholder: str) -> Gtk.Entry:
            entry = Gtk.Entry(placeholder_text=placeholder, width_chars=1, max_width_chars=1)
            entry.set_text(format_bound(getattr(self.row.filter, which)))
            entry.set_tooltip_text(f"{placeholder.title()}imum (decimals and negatives accepted). Typed values "
                                   f"are never overwritten by the slider or the price margin.")
            entry.connect("changed", lambda e: self._typed(which, e))
            self.append(_fixed(entry, _COL["bound"]))
            return entry

        def _typed(self, which: str, entry: Gtk.Entry):
            if self._quiet:
                return
            try:
                set_manual(self.row, which, entry.get_text())
                entry.remove_css_class("error")
            except ValueError:
                entry.add_css_class("error")
                return
            self.on_change()

        def _weight_typed(self, entry: Gtk.Entry):
            if self._quiet:
                return
            try:
                set_weight(self.model, self.row, parse_bound(entry.get_text()))
                entry.remove_css_class("error")
            except ValueError:
                entry.add_css_class("error")
                return
            if self.row.weighted and not self.row.filter.enabled:
                self.row.filter.enabled = True
                sync_weight_group(self.model)
            self.sync(skip=entry)
            self.on_change()

        def _slid(self, scale):
            if self._quiet:
                return
            if apply_slider(self.row, scale.get_value()):
                self.row.filter.enabled = True
                self.sync(skip=scale)
                self.on_change()

        def _scrolled(self, _ctrl, _dx, dy):
            if self.scale is None or dy == 0:
                return False
            if nudge(self.row, -1 if dy > 0 else 1):
                self.sync()
                self.on_change()
            return True

        def _toggled(self, check):
            if self._quiet:
                return
            self.row.filter.enabled = check.get_active()
            if self.row.weighted:
                sync_weight_group(self.model)
            self._sync_style()
            self.on_change()

        def reset(self):
            reset_row(self.row, self.model)
            self.sync()
            self.on_change()

        def sync(self, skip=None):
            """Show the model's state (after a preset, the margin, a reset ...) without echoing changes."""
            row = self.row
            self._quiet = True
            self.check.set_active(row.filter.enabled)
            for entry, which in ((self.min_entry, "min"), (self.max_entry, "max")):
                if entry is not skip:
                    entry.set_text(format_bound(getattr(row.filter, which)))
                    entry.remove_css_class("error")
                entry.set_sensitive(not row.weighted)
            if self.scale is not None:
                current = getattr(row.filter, row.bound_attr)
                if current is not None and self.scale is not skip:
                    self.scale.set_value(current)
                self.scale.set_sensitive(not row.weighted)
            if self.weight_entry is not None and self.weight_entry is not skip:
                self.weight_entry.set_text(format_bound(row.weight))
                self.weight_entry.remove_css_class("error")
            self._quiet = False
            self._sync_style()

        def _sync_style(self):
            if self.row.filter.enabled:
                self.remove_css_class("off")
            else:
                self.add_css_class("off")

    class PriceCheckerPage(ui.Page):
        """Stat-first price check: item header, exchange strip, presets, margin, modifier rows, then the
        result block (market feed price when one exists, and the browser search)."""

        def __init__(self, ctx):
            _install_css()
            super().__init__(spacing=8)
            self.ctx = ctx
            self.data = None
            self.data_error: Optional[str] = None
            self.check: Optional[Check] = None
            self.rates = Rates()
            self.recommendation: Optional[Recommendation] = None
            self.pending: Optional[tuple[str, str, bool]] = None
            self.prep_token, self.preview_token, self.rec_token = ui.Token(), ui.Token(), ui.Token()
            self.converter = EconomyConverter()
            self.history = None
            self.observations = None
            try:
                from core import trade
                self.history = trade.QueryHistory(ctx.db, limit=10)
                self.observations = ObservationStore(ctx.db)
            except Exception as exc:
                print("price_checker: history unavailable:", exc)
            self.row_widgets: list[ModRowWidget] = []
            self.chart_window = None
            self._quiet = False
            self._scale_class = None
            self._apply_scale(PREFS.get_int("text_scale", 100))

            # ---- top bar: league, input, options
            self.league_dd = ui.dropdown([("", "Loading leagues…")], 0, self._league_changed, width=180)
            self.league_dd.set_tooltip_text("Trade league of the browser search")
            read = ui.button("Read clipboard", self.check_clipboard, icon_name="edit-paste-symbolic",
                             tooltip="Price the item on the clipboard (Ctrl+E in game)")
            paste = ui.button("Paste", self.toggle_paste, icon_name="document-edit-symbolic",
                              tooltip="Paste or type an item's text")
            options = Gtk.MenuButton(icon_name="emblem-system-symbolic", tooltip_text="Price Checker options")
            options.set_popover(self._options_popover())
            self.pin_button = Gtk.ToggleButton(icon_name="view-pin-symbolic", active=PREFS.get_bool("pinned"))
            self.pin_button.set_tooltip_text("Pin: keep this item - new copies only show a quick preview")
            self.pin_button.connect("toggled", lambda b: self._set_pinned(b.get_active()))
            self.bar = ui.Toolbar(self.league_dd, read, paste, end=[options, self.pin_button])

            # ---- quick preview + paste + notices
            self.preview_revealer = Gtk.Revealer(reveal_child=False, visible=False)
            self.paste_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True)
            paste_box = ui.vbox(8)
            paste_box.append(ui.scrolled(self.paste_view, css="mt-textframe", min_height=110, max_height=200))
            actions = ui.hbox(8)
            actions.append(ui.button("Check price", self.check_pasted, kind="primary"))
            actions.append(ui.button("Cancel", self.toggle_paste, kind="flat"))
            paste_box.append(actions)
            self.paste_revealer = Gtk.Revealer(child=paste_box, reveal_child=False, visible=False)
            self.notice = ui.Banner("", "info", dismissible=True)
            self.notice.set_visible(False)

            # ---- main content
            self.content = self._build_content()
            empty_actions = ui.hbox(8)
            empty_actions.set_halign(Gtk.Align.CENTER)
            empty_actions.append(ui.button("Read clipboard", self.check_clipboard, kind="primary"))
            empty_actions.append(ui.button("Paste item text", self.toggle_paste))
            self.states = ui.StateStack(self.content)
            self.states.show_empty(
                "Copy an item to price it",
                "Use the Price Checker shortcut over an item in the attached game, or copy an item and choose Read clipboard.",
                icon_name="edit-paste-symbolic", action=empty_actions)
            self.footer = ui.label("Loading trade data…", ellipsize=True)
            self.footer.set_hexpand(True)
            footer = ui.hbox(12, css="mt-footer")
            footer.append(self.footer)
            self.hint = ui.label("Hover an item and use the Price Checker shortcut", "mt-footer-hint")
            footer.append(self.hint)

            column = ui.vbox(8)
            for widget in (self.bar, self.preview_revealer, self.paste_revealer, self.notice, self.states, footer):
                column.append(widget)
            self.side_box = ui.vbox(10, margin=10)
            side = ui.scrolled(self.side_box, css="mt-side")
            self.split = _SideSplit(column, side)
            self.split.on_shown = self._side_changed
            self.add(self.split)
            self._apply_compact(PREFS.get_bool("compact"))

            _PAGES.add(self)
            if _PENDING:
                text = _PENDING.pop()
                self.load_text(text, "Item Info", force=True)
            self._load_data()

        # =========================================================================== layout
        def _build_content(self):
            box = ui.vbox(6)

            # 1 + 2: one-line item header, exchange strip
            self.icon_slot = ui.hbox(0)
            self.icon_slot.set_visible(False)
            self.item_name = ui.label("", "pc-header-name", ellipsize=True)
            self.item_base = ui.label("", "pc-header-base", ellipsize=True)
            self._rarity_class = None
            names = ui.hbox(10)
            names.set_hexpand(True)
            names.append(self.item_name)
            names.append(self.item_base)
            self.strip_box = ui.hbox(5)
            self.strip_button = Gtk.MenuButton(child=self.strip_box)
            self.strip_button.set_has_frame(False)
            self.strip_button.add_css_class("pc-strip")
            self.strip_button.set_valign(Gtk.Align.CENTER)
            self.strip_button.set_popover(self._converter_popover())
            self.strip_button.set_visible(False)
            header = ui.hbox(10)
            header.append(self.icon_slot)
            header.append(names)
            header.append(self.strip_button)
            box.append(header)

            # 3: category, rarity, item level, quality + item states; item card switch
            self.meta_label = ui.label("", "mt-muted", ellipsize=True)
            self.flag_box = ui.hbox(5)
            self.card_toggle = Gtk.ToggleButton()
            card_face = ui.hbox(5)
            card_face.append(ui.icon("view-dual-symbolic", 14))
            card_face.append(Gtk.Label(label="Item card"))
            self.card_toggle.set_child(card_face)
            self.card_toggle.add_css_class("mt-chip")
            self.card_toggle.set_tooltip_text("The in-game style item card, affix slots and quality projection "
                                              "in a side pane (a pop-up when the window is narrow)")
            self.card_toggle.connect("toggled", self._card_toggled)
            self.card_popover = None
            meta = ui.hbox(8)
            meta.append(self.meta_label)
            meta.append(self.flag_box)
            meta.append(ui.spacer())
            meta.append(self.card_toggle)
            box.append(meta)
            box.append(ui.hbox(0, css="pc-rule"))

            # 4 + 5: presets, compact, price margin
            chips = ui.hbox(5)
            self.preset_buttons: dict[str, Gtk.ToggleButton] = {}
            tips = {"valuable": "Tick the modifiers your Valuable rules pick (options → Edit Valuable Rules)",
                    "all": "Tick every distinct modifier", "none": "Untick every modifier"}
            for key, title in PRESETS:
                chip = Gtk.ToggleButton(label=title)
                chip.add_css_class("mt-chip")
                chip.set_tooltip_text(tips[key])
                chip.connect("clicked", lambda _b, key=key: self.apply_preset(key))
                self.preset_buttons[key] = chip
                chips.append(chip)
            self.compact_chip = Gtk.ToggleButton(label="Compact UI", active=PREFS.get_bool("compact"))
            self.compact_chip.add_css_class("mt-chip")
            self.compact_chip.set_margin_start(8)
            self.compact_chip.set_tooltip_text("Modifiers and bounds only: no sliders, weights or item pane")
            self.compact_chip.connect("toggled", lambda b: self._set_compact(b.get_active()))
            chips.append(self.compact_chip)

            self.margin_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 50, 100, 1)
            self.margin_scale.set_draw_value(False)
            self.margin_scale.set_size_request(130, -1)
            self.margin_scale.set_value(PREFS.get_int("margin", 90))
            self.margin_scale.set_tooltip_text("Automatic bounds are this share of the item's own rolls. "
                                               "100% searches for rolls at least as good as this item's.")
            self.margin_scale.connect("value-changed", self._margin_moved)
            self.margin_label = ui.label(f"{PREFS.get_int('margin', 90)}%", "mt-numeric mt-value")
            self.margin_label.set_size_request(38, -1)
            self.margin_box = ui.hbox(6, css="pc-margin")
            self.margin_box.append(ui.label("Price margin", "mt-muted"))
            self.margin_box.append(self.margin_scale)
            self.margin_box.append(self.margin_label)
            self.margin_box.append(ui.button("Reset", self.reset_margin, small=True,
                                             tooltip="Back to the default price margin (options)"))
            self.controls = ui.hbox(12)
            self.controls.append(chips)
            self.controls.append(ui.spacer())
            self.controls.append(self.margin_box)
            box.append(self.controls)

            # 6: modifier rows under a counter + column captions
            self.counter = ui.label("", "pc-counter", ellipsize=True)
            self.counter.set_hexpand(True)
            self.col_head = ui.hbox(6)
            self.rows_head = ui.hbox(6, css="pc-rowhead")
            self.rows_head.append(self.counter)
            self.rows_head.append(self.col_head)
            box.append(self.rows_head)
            self.rows_box = ui.vbox(0)
            self.mods_scroller = ui.scrolled(self.rows_box, min_height=84, max_height=4000)
            box.append(self.mods_scroller)
            self.rows_note = ui.label("", "mt-muted", wrap=True)
            self.rows_note.set_visible(False)
            box.append(self.rows_note)

            # 7: result block
            result = ui.vbox(6, css="pc-result")
            self.rec_box = ui.vbox(2)
            self.rec_box.append(ui.kicker("Recommended price"))
            self.rec_amount = ui.CurrencyAmount(None, "Divine", large=True, show_unit=True)
            self.rec_conv = ui.hbox(10)
            self.rec_change = ui.label("", "mt-numeric")
            self.spark = ui.Sparkline(width=110, height=28)
            line = ui.hbox(14)
            for widget in (self.rec_amount, self.rec_conv, self.rec_change, ui.spacer(), self.spark):
                line.append(widget)
            self.rec_box.append(line)
            self.rec_source = ui.caption("")
            self.rec_box.append(self.rec_source)
            self.rec_box.set_visible(False)
            result.append(self.rec_box)
            self.no_price = ui.caption("")
            self.no_price.set_visible(False)
            result.append(self.no_price)

            self.summary = ui.WrapBox(spacing=5, line_spacing=4)
            self.summary_row = ui.hbox(8)
            summary_title = ui.kicker("Filters")
            summary_title.set_valign(Gtk.Align.START)
            summary_title.set_margin_top(2)
            summary_title.set_tooltip_text("What the search asks for besides the ticked modifiers "
                                           "(change them under Trade Filters)")
            self.summary_row.append(summary_title)
            self.summary_row.append(self.summary)
            result.append(self.summary_row)

            self.search_button = ui.button("Search in browser", self.search, kind="primary",
                                           tooltip="Open the official trade site with these filters")
            self.filters_button = Gtk.ToggleButton(label="Trade Filters")
            self.filters_button.set_tooltip_text("Item level, quality, defences, corrupted state, price, status")
            self.filters_button.connect("toggled", lambda b: _reveal(self.filters_revealer, b.get_active()))
            self.history_button = Gtk.MenuButton(label="History", tooltip_text="Last ten price checks")
            self.history_button.set_always_show_arrow(True)
            self.history_pop = Gtk.Popover()
            self.history_button.set_popover(self.history_pop)
            self.history_pop.connect("show", lambda *_: self._fill_history())
            self.chart_button = ui.button("7-day chart", self.open_chart,
                                          icon_name="utilities-system-monitor-symbolic",
                                          tooltip="Price history of this item from the market feed")
            self.hidden_button = ui.button("", self._toggle_hidden, kind="link", small=True)
            self.clear_button = ui.button("Reset filters", self.clear, kind="flat", icon_name="edit-clear-symbolic",
                                          tooltip="Back to this item's default selection, bounds and margin")
            buttons = ui.hbox(8)
            for widget in (self.search_button, self.filters_button, self.history_button, self.chart_button,
                           ui.spacer(), self.hidden_button, self.clear_button):
                buttons.append(widget)
            result.append(buttons)
            self.filters_box = ui.vbox(8)
            self.filters_revealer = Gtk.Revealer(child=ui.well(self.filters_box), reveal_child=False, visible=False)
            result.append(self.filters_revealer)
            box.append(result)
            box.append(Gtk.Box(vexpand=True))
            return box

        def _converter_popover(self):
            pop = Gtk.Popover()
            box = ui.vbox(8, margin=10)
            box.append(ui.kicker("Divine converter"))
            entry = Gtk.Entry(placeholder_text="Amount", text="1", width_chars=8)
            unit = ui.dropdown([("divine", "Divine"), ("exalted", "Exalted"), ("chaos", "Chaos")], 0)
            out = ui.label("", "mt-value", wrap=True)
            source = ui.caption("")

            def update(*_):
                try:
                    amount = parse_bound(entry.get_text()) or 0
                except ValueError:
                    out.set_text("Not a number")
                    return
                r = self.rates
                if not r.known:
                    out.set_text("No Divine rate available")
                    return
                per_unit = {"divine": r.exalted_per_divine, "exalted": 1.0,
                            "chaos": r.exalted_per_divine / r.chaos_per_divine if r.chaos_per_divine else None
                            }[unit.get_value()]
                ex = amount * per_unit if per_unit else None
                c = conversions(ex, r)
                out.set_text(f"{_fmt(c['divine'])} div  ·  {_fmt(c['exalted'])} ex  ·  {_fmt(c['chaos'])} c")
                source.set_text(self.rates.label)

            entry.connect("changed", update)
            unit.connect("notify::selected", update)
            pop.connect("show", update)
            row = ui.hbox(8)
            row.append(entry)
            row.append(unit)
            box.append(row)
            box.append(out)
            box.append(source)
            pop.set_child(box)
            return pop

        def _options_popover(self):
            pop = Gtk.Popover()
            box = ui.vbox(4, margin=8)
            box.set_size_request(340, -1)

            def switch(title, key, hint, apply=None):
                def changed(value):
                    PREFS.set(key, bool(value))
                    if apply:
                        apply(bool(value))
                return ui.switch_row(title, PREFS.get_bool(key), changed, hint=hint)

            box.append(switch("Show recommended price", "show_recommended",
                              "Market feed price of currency, uniques and other fed items",
                              lambda v: self._show_recommendation()))
            box.append(switch("Show hidden modifiers", "show_advanced",
                              "Rows a Valuable rule hides stay in the list", lambda v: self._render_rows()))
            box.append(ui.spin_row("Default price margin", 50, 100, PREFS.get_int("margin", 90),
                                   lambda v: PREFS.set("margin", int(v)),
                                   hint="100 = full current roll values"))
            box.append(ui.dropdown_row("Text size", [(90, "90%"), (100, "100%"), (110, "110%"), (125, "125%")],
                                       PREFS.get_int("text_scale", 100),
                                       lambda v: (PREFS.set("text_scale", int(v)), self._apply_scale(int(v))),
                                       width=110))
            box.append(ui.button("Edit Valuable Rules…", lambda: (pop.popdown(), self.edit_rules()),
                                 icon_name="document-properties-symbolic"))
            pop.set_child(box)
            return pop

        # =========================================================================== settings
        def _apply_scale(self, scale: int):
            scale = min((90, 100, 110, 125), key=lambda s: abs(s - scale))
            if self._scale_class:
                self.remove_css_class(self._scale_class)
            self._scale_class = f"pc-scale-{scale}"
            self.add_css_class(self._scale_class)

        def _set_compact(self, compact: bool):
            if self._quiet:
                return
            PREFS.set("compact", bool(compact))
            self._apply_compact(bool(compact))

        def _apply_compact(self, compact: bool):
            self._quiet = True
            self.compact_chip.set_active(compact)
            self._quiet = False
            self.card_toggle.set_visible(not compact)
            self._sync_side()
            self._render_rows()
            self._show_recommendation()

        def _sync_side(self):
            self.split.set_wanted(self.check is not None and self.states.state == "content"
                                  and PREFS.get_bool("show_card") and not PREFS.get_bool("compact"))

        def _side_changed(self, shown: bool):
            """The switch is lit exactly while the side pane is on screen."""
            self._quiet = True
            self.card_toggle.set_active(shown)
            self._quiet = False

        def _card_toggled(self, button):
            if self._quiet:
                return
            if not self.split.fits():
                # no room for a side pane: the card opens as a pop-up and the preference is left alone
                self._side_changed(False)
                self._popup_card()
                return
            PREFS.set("show_card", bool(button.get_active()))
            self._sync_side()

        def _popup_card(self):
            if self.card_popover is None:
                self.card_popover = Gtk.Popover()
                self.card_popover.set_parent(self.card_toggle)
                self.connect("destroy", lambda *_: self.card_popover.unparent())
            holder = ui.vbox(8, margin=6)
            self._fill_item_pane(holder)
            self.card_popover.set_child(ui.scrolled(holder, min_height=360, max_height=560, hexpand=False))
            self.card_popover.popup()

        def _set_pinned(self, pinned: bool):
            PREFS.set("pinned", bool(pinned))
            overlays = getattr(getattr(self.ctx, "app", None), "overlays", None)
            panel = overlays.get("price-checker") if overlays is not None and hasattr(overlays, "get") else None
            if panel is not None:
                panel.set_pinned(bool(pinned))

        def _league_changed(self, league):
            if not league or self.data is None:
                return
            PREFS.set("league", league)
            if self.check is not None:
                self.check.query.league = league
                self._changed()
                self._show_recommendation()

        def _rules(self) -> tuple[list, int]:
            return list(PREFS.get_list("valuable_rules") or []), PREFS.get_int("valuable_tier", 2)

        def edit_rules(self):
            win = Gtk.Window(title="Valuable Rules", modal=True, default_width=520, default_height=480)
            root = self.get_root()
            if isinstance(root, Gtk.Window):
                win.set_transient_for(root)
            box = ui.vbox(10, margin=16)
            box.append(ui.heading("Valuable Rules", 2))
            box.append(ui.label("One rule per line. “+ text” auto-selects matching modifiers on a new item, "
                                "“- text” hides them from the automatic search. Text is matched without case; "
                                "write /regex/ for a regular expression, “- = text” for one exact modifier "
                                "(what a row's hide button writes).", "mt-muted", wrap=True))
            view = Gtk.TextView(monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            view.get_buffer().set_text(rules_to_text(PREFS.get_list("valuable_rules")))
            box.append(ui.scrolled(view, css="mt-textframe", min_height=240))
            tier_row = ui.spin_row("Also select tiers up to", 0, 5, PREFS.get_int("valuable_tier", 2),
                                   hint="Explicit modifiers of this tier or better (0 = off)")
            box.append(tier_row)
            actions = ui.hbox(8)
            actions.set_halign(Gtk.Align.END)

            def save():
                buf = view.get_buffer()
                PREFS.set("valuable_rules", rules_from_text(buf.get_text(buf.get_start_iter(), buf.get_end_iter(),
                                                                         False)))
                PREFS.set("valuable_tier", int(tier_row.get_value()))
                win.close()
                if self.check is not None:
                    mark_hidden(self.check.rows, self.check.item, self._rules()[0])
                    self._render_rows()
                ui.toast(self, "Valuable rules saved - the Valuable preset uses them now", "success")

            def restore():
                view.get_buffer().set_text(rules_to_text(DEFAULT_VALUABLE_RULES))

            actions.append(ui.button("Restore defaults", restore, kind="flat"))
            actions.append(ui.button("Cancel", win.close))
            actions.append(ui.button("Save", save, kind="primary"))
            box.append(actions)
            win.set_child(box)
            win.present()

        # =========================================================================== data loading
        def _load_data(self):
            from core import trade

            def work():
                data = trade.TradeData.load(max_wait=5)
                return data, load_rates()

            ui.run_async(work, self._data_loaded, self._data_failed)

        def _data_loaded(self, result):
            self.data, self.rates = result
            ids = self.data.league_ids() or ["Standard"]
            league = current_league(self.data)
            self.league_dd.set_options([(i, i) for i in ids], league if league in ids else 0)
            self._sync_converter()
            self.footer.set_text(self.data.label())
            if self.pending:
                text, source, auto = self.pending
                self.pending = None
                self._prepare(text, source, auto)

        def _data_failed(self, error):
            self.data_error = str(error)
            self.footer.set_text(f"Trade data unavailable: {error}")
            if self.pending:
                self.states.show_error("Trade data unavailable", str(error), on_retry=self._load_data)

        def _sync_converter(self):
            """Exchange strip: 1 Divine -> N Exalted -> N Chaos with the orb art; hidden without rates."""
            ui.clear(self.strip_box)
            rates = self.rates
            self.strip_button.set_visible(rates.known)
            if not rates.known:
                return
            amounts = [(1, "Divine"), (rates.exalted_per_divine, "Exalted")]
            if rates.chaos_per_divine:
                amounts.append((rates.chaos_per_divine, "Chaos"))
            for index, (value, unit) in enumerate(amounts):
                if index:
                    self.strip_box.append(ui.label("→", "pc-arrow"))
                self.strip_box.append(ui.CurrencyAmount(value, unit, size=18))
            self.strip_button.set_tooltip_text(
                f"1 Divine Orb in Exalted and Chaos Orbs · {rates.label}\nClick for the converter"
                if rates.label else "Divine converter")

        # =========================================================================== input
        def on_copy(self, read):
            """Ctrl+C in game: Quick Price Preview only (the item is not registered anywhere)."""
            if not read.is_item or not PREFS.get_bool("quick_preview"):
                return
            text = read.text
            ui.run_async(lambda: quick_preview(text), lambda p: self._show_preview(p, text),
                         token=self.preview_token.renew())

        def check_clipboard(self):
            from core import clipboard
            app = getattr(self.ctx, "app", None)
            display = app.game_clipboard_display() if hasattr(app, "game_clipboard_display") else None

            def read_desktop():
                ui.run_async(lambda: clipboard.read_clipboard(source="price-check"), self._clipboard_read,
                             lambda e: self._note(f"Could not read the clipboard: {e}", "error"))

            if display is not None:
                clipboard.GdkClipboard(display).read(
                    self._clipboard_read,
                    source="price-check")
            else:
                read_desktop()

        def _clipboard_read(self, read):
            if read.is_item:
                if self.load_text(read.text, "clipboard"):
                    self.on_copy(read)
            else:
                self._note(read.prompt or "The clipboard does not hold an item.", "warning")
                if read.kind == "error":
                    _reveal(self.paste_revealer, True)

        def toggle_paste(self):
            _reveal(self.paste_revealer, not self.paste_revealer.get_reveal_child())
            if self.paste_revealer.get_reveal_child():
                self.paste_view.grab_focus()

        def check_pasted(self):
            buf = self.paste_view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            if self.load_text(text, "paste", force=True):
                buf.set_text("")
                _reveal(self.paste_revealer, False)

        def _note(self, text, kind="info"):
            self.notice.set_action(None)
            self.notice.update(text, kind=kind)
            self.notice.set_visible(True)

        def load_text(self, text: str, source: str = "paste", *, force: bool = False, auto: Optional[bool] = None
                      ) -> bool:
            from core.item import is_item_text
            if not is_item_text(text or ""):
                self._note("That text is not a Path of Exile 2 item. In game, hover the item and press Ctrl+C.",
                           "warning")
                return False
            if PREFS.get_bool("pinned") and self.check is not None and not force and source not in ("paste",):
                self._note("Pinned: unpin (header) to price a new item. Showing a quick preview instead.", "info")
                self.on_copy(_FakeRead(text))
                return False
            self.notice.set_visible(False)
            auto = PREFS.get_bool("auto_search") if auto is None else auto
            if self.data is None:
                self.pending = (text, source, auto)
                self.states.show_loading("Loading trade data…", "Stat ids and leagues (bundled copy when offline)")
                return True
            self._prepare(text, source, auto)
            return True

        def _prepare(self, text, source, auto, saved_query=None, history_id=None):
            if self.check is None:
                self.states.show_loading("Reading item…", "Matching modifiers to trade stats")
            league = self.league_dd.get_value() or current_league(self.data)
            data = self.data
            rules, tier = self._rules()
            opts = dict(margin=PREFS.get_int("margin", 90), rules=rules, tier_limit=tier,
                        listed=PREFS.get_str("listed", "1week"), status=PREFS.get_str("status", "available"))

            def work():
                return prepare_check(text, data, league, saved_query=saved_query, **opts)

            def done(check):
                check.history_id = history_id
                self._show_check(check)

            def failed(error):
                if self.check is None:
                    self.states.show_error("Could not read this item", str(error),
                                           on_retry=lambda: self._prepare(text, source, auto))
                else:
                    self._note(f"Could not read this item: {error}", "error")

            ui.run_async(work, done, failed, token=self.prep_token.renew())

        # =========================================================================== render check
        @staticmethod
        def _icon_known(name: str):
            from core import icons
            return icons.default_store().url_for(name)

        def _show_check(self, check: Check):
            self.check = check
            self.recommendation = None
            item = check.item
            rarity = ui.normalize_rarity(item.rarity, item.item_class)
            name, base = header_names(item)
            for widget in (self.item_name, self.item_base):
                if self._rarity_class:
                    widget.remove_css_class(self._rarity_class)
                widget.add_css_class(f"rarity-{rarity}")
            self._rarity_class = f"rarity-{rarity}"
            self.item_name.set_text(name)
            self.item_name.set_tooltip_text(item.display_name)
            self.item_base.set_text(base)
            self.item_base.set_visible(bool(base))
            ui.clear(self.icon_slot)
            key = icon_key(item, self._icon_known)
            if key:
                self.icon_slot.append(ui.ItemIcon(key, 40, tooltip=key))
            self.icon_slot.set_visible(bool(key))
            self.meta_label.set_text("  ·  ".join(item_meta(item)))
            ui.clear(self.flag_box)
            for flag in item.flags.active():
                kind = "error" if "corrupt" in flag else "warning" if flag in ("mirrored", "sanctified") else "neutral"
                self.flag_box.append(ui.badge(flag.replace("_", " ").title(), kind))
            self._quiet = True
            self.margin_scale.set_value(check.margin)
            self._quiet = False
            self.margin_label.set_text(f"{check.margin:g}%")
            ui.clear(self.side_box)
            self._fill_item_pane(self.side_box)
            self._render_rows()
            self._render_filters()
            self.states.show_content()
            self._sync_side()
            self.hint.set_text("Right-click a checkbox to reset its row" if check.rows else "")
            self.footer.set_text(" · ".join(x for x in (self.data.label() if self.data else "", ii.data_label()) if x))
            self.search_button.set_label("Open bulk exchange in browser" if check.exchange else "Search in browser")
            self.filters_button.set_visible(not check.exchange)
            if check.exchange:
                self.filters_button.set_active(False)
            self.chart_button.set_visible(bool(check.economy))
            self._load_recommendation()

        def _fill_item_pane(self, box):
            """In-game style card, affix slots and the 20 % quality projection of the current item."""
            check = self.check
            if check is None:
                return
            item, slots = check.item, check.slots
            card = ui.ItemCard(ii.card_model(item, check.infos), width=264)
            if not slots.applicable and not check.infos:
                box.append(card)
                return
            box.append(ui.kicker("Modifiers & free affixes"))
            icons_row = ui.hbox(4)
            if slots.applicable:
                for _ in range(slots.prefixes):
                    icons_row.append(ui.badge("P", "accent", tooltip="Prefix"))
                for _ in range(slots.free_prefixes):
                    icons_row.append(ui.badge("P", "plain", tooltip="Free prefix slot"))
                for _ in range(slots.suffixes):
                    icons_row.append(ui.badge("S", "info", tooltip="Suffix"))
                for _ in range(slots.free_suffixes):
                    icons_row.append(ui.badge("S", "plain", tooltip="Free suffix slot"))
                extra = [f"{n} {k}" for k, n in (("crafted", slots.crafted), ("desecrated", slots.desecrated),
                                                 ("fractured", slots.fractured)) if n]
                slot_text = (f"{slots.free} free affix slot{'s' if slots.free != 1 else ''}"
                             + (" · " + ", ".join(extra) if extra else "")
                             + (f" · {slots.unknown} unknown side" if slots.unknown else ""))
            else:
                explicit = sum(1 for i in check.infos if i.is_explicit)
                icons_row.append(ui.badge(f"{explicit} modifiers", "neutral"))
                slot_text = "Affix slots apply to magic and rare items"
            box.append(icons_row)
            box.append(ui.caption(slot_text))
            if check.projections:
                box.append(ui.kicker(f"At 20% quality (now {item.quality or 0:g}%)"))
                for p in check.projections:
                    box.append(ui.stat_row(
                        p.name, f"{ui.format_number(round(p.current))} → {ui.format_number(round(p.projected))}"))
            box.append(card)

        def _render_rows(self):
            ui.clear(self.rows_box)
            ui.clear(self.col_head)
            self.row_widgets = []
            check = self.check
            if check is None:
                return
            compact = PREFS.get_bool("compact")
            advanced = PREFS.get_bool("show_advanced")
            on_hide = self._hide_row if check.rules_apply and not compact else None
            hidden_total = shown = 0
            for row in check.rows:
                if row.hidden:
                    hidden_total += 1
                    if not advanced and not row.filter.enabled:
                        continue
                widget = ModRowWidget(row, check, self._changed, compact=compact, on_hide=on_hide)
                self.row_widgets.append(widget)
                self.rows_box.append(widget)
                shown += 1
            if shown:
                captions = [("Min", "bound"), ("Max", "bound")]
                if not compact:
                    captions.append(("Weight", "weight"))
                    if on_hide is not None:
                        captions.append(("", "eye"))
                for title, column in captions:
                    self.col_head.append(_fixed(ui.label(title.upper(), "pc-colhead", xalign=0.5), _COL[column]))
            has_rows = bool(check.rows)
            self.rows_note.set_text("Searched by name: this item has no modifiers to choose."
                                    if check.item.rarity == "Unique" or check.economy
                                    else "No searchable modifiers on this item.")
            self.rows_note.set_visible(not has_rows)
            for widget in (self.controls, self.rows_head, self.mods_scroller):
                widget.set_visible(has_rows)
            self.clear_button.set_visible(has_rows or not check.exchange)
            concealed = hidden_total - sum(1 for w in self.row_widgets if w.row.hidden)
            self.hidden_button.set_visible(bool(hidden_total))
            self.hidden_button.set_label(f"Show {concealed} hidden" if concealed else f"Conceal {hidden_total} hidden")
            self.hidden_button.set_tooltip_text("Modifiers a Valuable rule hides (the eye on a row, or the rule "
                                                "editor in options)")
            self._sync_selection()

        def _toggle_hidden(self):
            PREFS.set("show_advanced", not PREFS.get_bool("show_advanced"))
            self._render_rows()

        def _hide_row(self, row: ModRow):
            """Eye button: write (or remove) the hide rule of this modifier and apply it to the item."""
            check = self.check
            if check is None:
                return
            rules, _tier = self._rules()
            if row.hidden:
                dropped = row_hide_rules(rules, row)
                rules = remove_hide_rules(rules, row)
                message = "Shown again: removed the rule " + ", ".join(f"“{r.get('pattern')}”" for r in dropped)
            else:
                rules = add_hide_rule(rules, row)
                message = f"Hidden: “{hide_rule(row)['pattern']}” stays out of this and later checks"
            PREFS.set("valuable_rules", rules)
            mark_hidden(check.rows, check.item, rules)
            for other in check.rows:
                if other.hidden:
                    other.filter.enabled = False
            sync_weight_group(check)
            self._render_rows()
            self._changed()
            ui.toast(self, message, "info")

        def _sync_selection(self):
            """Counter, preset chips and the filter chips follow the model."""
            check = self.check
            if check is None:
                return
            selected, total = selection_counts(check.rows)
            text = f"{selected} of {total} stats" if total else ""
            weighted = weight_summary(check)
            if weighted is not None:
                count, own, minimum = weighted
                text += (f"  ·  {count} weighted: sum ≥ {format_bound(minimum)} "
                         f"(this item {format_bound(own)})")
            self.counter.set_text(text)
            rules, tier = self._rules()
            active = current_preset(check, rules, tier) if check.rows else None
            for key, chip in self.preset_buttons.items():
                chip.set_active(key == active)
            self.summary.clear()
            parts = [] if check.exchange else filter_summary(check.query, self.data)
            for part in parts:
                self.summary.append(ui.badge(part, "plain"))
            self.summary_row.set_visible(bool(parts))

        def _changed(self):
            """The query was edited: refresh what is derived from it and keep the history entry current."""
            self._sync_selection()
            if self.check is not None and self.check.history_id and self.history is not None:
                try:
                    self.history.update_query(self.check.history_id, self.check.query)
                except Exception:
                    pass

        def apply_preset(self, preset: str):
            check = self.check
            if check is None:
                return
            rules, tier = self._rules()
            apply_preset(check, preset, rules, tier)
            for widget in self.row_widgets:
                widget.sync()
            self._changed()

        def _margin_moved(self, scale):
            value = int(round(scale.get_value()))
            self.margin_label.set_text(f"{value}%")
            if self._quiet or self.check is None:
                return
            apply_margin(self.check, value)
            for widget in self.row_widgets:
                widget.sync()
            self._render_filters()
            self._changed()

        def reset_margin(self):
            self.margin_scale.set_value(PREFS.get_int("margin", 90))

        def _render_filters(self):
            from core import trade
            box = self.filters_box
            ui.clear(box)
            check = self.check
            if check is None:
                return
            q = check.query
            grid = Gtk.Grid(column_spacing=10, row_spacing=6)
            r = 0
            for fid, title in _RANGE_LABELS.items():
                value = q.filters.get(fid)
                if value is None:
                    continue
                cb = Gtk.CheckButton(label=title, active=value.enabled and not value.empty)
                lo = Gtk.Entry(placeholder_text="Min", width_chars=1, max_width_chars=1, text=format_bound(value.min))
                hi = Gtk.Entry(placeholder_text="Max", width_chars=1, max_width_chars=1, text=format_bound(value.max))
                for e in (lo, hi):
                    e.add_css_class("small")
                    _fixed(e, 84)

                def changed(_w=None, fid=fid, cb=cb, lo=lo, hi=hi):
                    fv = q.filters.get(fid)
                    if fv is None:
                        return
                    try:
                        fv.min, fv.max = parse_bound(lo.get_text()), parse_bound(hi.get_text())
                        lo.remove_css_class("error")
                        hi.remove_css_class("error")
                    except ValueError:
                        (lo if not _ok(lo) else hi).add_css_class("error")
                        return
                    fv.enabled = cb.get_active()
                    self._changed()
                cb.connect("toggled", changed)
                lo.connect("changed", changed)
                hi.connect("changed", changed)
                note = ""
                if fid in ("pdps", "ar", "ev", "es") and any(p.key == fid for p in check.projections):
                    note = "projected to 20% quality"
                grid.attach(cb, 0, r, 1, 1)
                grid.attach(lo, 1, r, 1, 1)
                grid.attach(hi, 2, r, 1, 1)
                grid.attach(ui.caption(note), 3, r, 1, 1)
                r += 1
            if r:
                box.append(grid)
            tri_row = ui.hbox(14)
            for fid, title in TRI_FILTERS:
                dd = ui.dropdown(list(TRI_OPTIONS), tri_state_of(q, fid),
                                 lambda v, fid=fid: (apply_tri_state(q, fid, v), self._changed()), width=90)
                cell = ui.hbox(6)
                cell.append(ui.label(title, "mt-muted"))
                cell.append(dd)
                tri_row.append(cell)
            box.append(tri_row)
            misc = ui.hbox(14)
            status = ui.dropdown(list(trade.STATUS_OPTIONS.items()), q.status, self._set_status, width=230)
            listed_value = (q.filters.get("indexed").option if q.filters.get("indexed") else "") or ""
            listed = ui.dropdown([("", "Any time")] + list(trade.LISTED_OPTIONS.items()), listed_value,
                                 self._set_listed, width=170)
            for title, widget in (("Seller", status), ("Listed", listed)):
                cell = ui.hbox(6)
                cell.append(ui.label(title, "mt-muted"))
                cell.append(widget)
                misc.append(cell)
            box.append(misc)
            price_row = ui.hbox(8)
            price = q.filters.get("price")
            cur = ui.dropdown([("", "Exalted equivalent"), ("exalted", "Exalted"), ("divine", "Divine"),
                               ("chaos", "Chaos")], (price.option if price else "") or "", width=170)
            pmin = Gtk.Entry(placeholder_text="Min", width_chars=1, max_width_chars=1,
                             text=format_bound(price.min if price else None))
            pmax = Gtk.Entry(placeholder_text="Max", width_chars=1, max_width_chars=1,
                             text=format_bound(price.max if price else None))
            for e in (pmin, pmax):
                e.add_css_class("small")
                _fixed(e, 84)

            def price_changed(*_):
                try:
                    lo, hi = parse_bound(pmin.get_text()), parse_bound(pmax.get_text())
                except ValueError:
                    return
                q.set_price(cur.get_value() or None, lo, hi)
                self._changed()
            cur.connect("notify::selected", price_changed)
            pmin.connect("changed", price_changed)
            pmax.connect("changed", price_changed)
            price_row.append(ui.label("Price", "mt-muted"))
            for w in (cur, pmin, pmax):
                price_row.append(w)
            item = check.item
            if item.base_type and item.rarity != "Unique" and not check.exchange:
                exact = Gtk.CheckButton(label=f"Exact base ({item.base_type})", active=bool(q.type))
                exact.connect("toggled", lambda b: (set_exact_base(q, item, b.get_active()), self._changed()))
                price_row.append(ui.spacer())
                price_row.append(exact)
            box.append(price_row)

        def _set_status(self, value):
            if self.check is not None and value:
                self.check.query.set_status(value)
                PREFS.set("status", value)
                self._changed()

        def _set_listed(self, value):
            if self.check is not None:
                self.check.query.set_listed(value or None)
                PREFS.set("listed", value or "")
                self._changed()

        # =========================================================================== recommended price
        def _load_recommendation(self):
            """Ask the economy engine for the item's market feed price (worker thread)."""
            check = self.check
            token = self.rec_token.renew()
            self.recommendation = None
            self.spark.set_values([])
            self._show_recommendation()
            if check is None or not check.economy:
                return
            item = check.item

            def done(result):
                if self.check is not check:
                    return
                self.recommendation, self.rates = result
                self._sync_converter()
                self._show_recommendation()
                self._load_chart(preview_only=True)

            ui.run_async(lambda: (recommend(item), load_rates()), done,
                         lambda error: self._show_recommendation(f"Market data unavailable ({error})."), token=token)

        def _show_recommendation(self, problem: Optional[str] = None):
            """RECOMMENDED PRICE only for an item the market feed prices; otherwise one line saying why
            there is none. Never a number derived from listings."""
            check, rec = self.check, self.recommendation
            self.rec_box.set_visible(False)
            self.no_price.set_visible(False)
            if check is None or not PREFS.get_bool("show_recommended"):
                return
            if rec is None or not rec.known or rec.amount is None:
                if not check.economy:
                    text = ("No market feed prices this kind of item, so no price is shown. Tick the modifiers "
                            "that matter, then search the trade site for comparable listings.")
                elif rec is None and problem is None:
                    text = "Looking up the market feed price…"
                else:
                    text = problem or rec.message
                self.no_price.set_text(text)
                self.no_price.set_visible(True)
                return
            unit = _UNIT_TITLES.get(rec.unit, rec.unit.title())
            self.rec_amount.set_value(rec.amount, unit)
            ui.clear(self.rec_conv)
            for other in ("divine", "exalted", "chaos"):
                value = getattr(rec, other)
                if other != rec.unit and value is not None:
                    self.rec_conv.append(ui.CurrencyAmount(value, _UNIT_TITLES[other], size=16))
            if rec.change is not None:
                change = ui.format_change(rec.change)
                self.rec_change.set_text(f"{change.text} in {rec.change_window}")
                for css in ("mt-up", "mt-down", "mt-flat"):
                    self.rec_change.remove_css_class(css)
                ui.add_classes(self.rec_change, change.css_class)
            self.rec_change.set_visible(rec.change is not None)
            self.spark.set_visible(not PREFS.get_bool("compact"))
            parts = [rec.basis, rec.source, rec.league]
            if rec.stack_amount is not None:
                parts.insert(0, f"Stack of {rec.stack}: {_fmt(rec.stack_amount)} {unit}")
            league = check.query.league
            if rec.league and league and rec.league != league:
                parts.append(f"economy league differs from the trade league {league}")
            if rec.stale and not rec.bundled:
                parts.append("stale")
            self.rec_source.set_text("  ·  ".join(p for p in parts if p))
            self.rec_box.set_visible(True)

        # =========================================================================== actions
        def clear(self):
            if self.check is not None:
                self._prepare(self.check.text, "clear", False)

        def open_trade(self):
            if self.check is None:
                return
            url = self.check.query.url()
            if self.check.exchange:
                from core import trade
                url = trade.exchange_url(self.check.query.league)
            open_link(self, url)

        def search(self):
            check = self.check
            if check is None:
                return
            self.filters_button.set_active(False)
            label = check.item.display_name
            if self.history is not None:
                try:
                    entry = self.history.add(check.text, check.query, label=label, league=check.query.league)
                    check.history_id = entry.id
                except Exception as exc:
                    print("price_checker: history add failed:", exc)
            self.open_trade()

        # =========================================================================== chart
        def _load_chart(self, preview_only=False):
            check = self.check
            if check is None:
                return
            league = check.query.league
            store = self.observations

            def done(data: ChartData):
                if self.check is not check:
                    return
                if not data.points and store is not None:
                    # ctx.db belongs to the GTK thread: read own observations here, not in the worker.
                    own = store.series(check.key, league, 7)
                    if own:
                        data = ChartData(own, "ex", "Your own searches of this item (suggested or median price)")
                values = [v for _t, v in data.points]
                self.spark.set_values(values)
                self.spark.set_tooltip_text(f"7 days · {data.source}" if values else "No 7-day history yet")
                if not preview_only:
                    self._show_chart_window(data)

            ui.run_async(lambda: chart_data(check, league, store=None), done)

        def open_chart(self):
            self._load_chart(preview_only=False)

        def _show_chart_window(self, data: ChartData):
            if self.chart_window is not None:
                self.chart_window.destroy()
            title = self.check.item.display_name if self.check else "Price"
            win = Gtk.Window(title=f"7-day price · {title}", default_width=620, default_height=340)
            root = self.get_root()
            if isinstance(root, Gtk.Window):
                win.set_transient_for(root)
            box = ui.vbox(10, margin=14)
            box.append(ui.heading(title, 2))
            unit = data.unit
            chart = ui.LineChart(height=220, y_format=lambda v: ui.format_currency(v, unit),
                                 empty_text="The market feed has no 7-day history of this item yet")
            if data.points:
                chart.set_series({f"Price ({unit})": data.points})
            box.append(chart)
            note = data.source + (" · approximate" if data.approximate else "")
            box.append(ui.caption(note))
            win.set_child(box)
            win.present()
            self.chart_window = win

        # =========================================================================== history
        def _fill_history(self):
            box = ui.vbox(4, margin=8)
            box.set_size_request(360, -1)
            entries = []
            if self.history is not None:
                try:
                    entries = self.history.list()
                except Exception as exc:
                    box.append(ui.label(f"History unavailable: {exc}", "mt-muted"))
            if not entries:
                box.append(ui.label("No price checks yet. The last ten items you searched appear here.",
                                    "mt-muted", wrap=True))
            for entry in entries:
                row = ui.hbox(6)
                open_btn = Gtk.Button()
                open_btn.add_css_class("flat")
                inner = ui.vbox(0)
                inner.append(ui.label(entry.label or "Item", "mt-strong", ellipsize=True, max_chars=34))
                inner.append(ui.caption(f"{entry.league} · {ui.format_since(entry.updated, short=True)}"))
                open_btn.set_child(inner)
                open_btn.set_hexpand(True)
                open_btn.connect("clicked", lambda _b, e=entry: (self.history_pop.popdown(), self.reopen(e)))
                pin = Gtk.ToggleButton(icon_name="view-pin-symbolic", active=entry.pinned)
                pin.add_css_class("flat")
                pin.set_tooltip_text("Pinned entries are never evicted")
                pin.connect("toggled", lambda b, e=entry: self.history.pin(e.id, b.get_active()))
                row.append(open_btn)
                row.append(pin)
                box.append(row)
            if entries:
                box.append(ui.button("Clear history", lambda: (self.history.clear(), self.history_pop.popdown()),
                                     kind="flat", small=True))
            self.history_pop.set_child(box)

        def reopen(self, entry):
            if self.data is None:
                return
            query = entry.trade_query()
            self._prepare(entry.item_text, "history", False, saved_query=query, history_id=entry.id)

        # =========================================================================== preview
        def _show_preview(self, preview: Optional[Preview], text: str):
            if preview is None:
                return
            card = ui.Card(kind="accent")
            row = ui.hbox(12)
            info = ui.vbox(2)
            info.append(ui.kicker("Quick price preview"))
            info.append(ui.rarity_label(preview.title, preview.rarity, "mt-strong"))
            if preview.known:
                ex = preview.divine * self.rates.exalted_per_divine if self.rates.known else None
                price = ui.label(f"{_fmt(preview.divine)} div" + (f"  ·  {_fmt(ex)} ex" if ex is not None else ""),
                                 "pc-price")
                price.set_tooltip_text(conversion_tooltip(ex, self.rates) if ex is not None else None)
                info.append(price)
                meta = ui.hbox(8)
                if preview.change is not None:
                    change = ui.format_change(preview.change)
                    meta.append(ui.label(f"{change.text} {preview.change_window}", change.css_class))
                meta.append(ui.caption(preview.source))
                info.append(meta)
            else:
                info.append(ui.label(preview.message, "mt-muted", wrap=True))
            info.set_hexpand(True)
            row.append(info)
            actions = ui.vbox(6)
            actions.set_valign(Gtk.Align.CENTER)
            actions.append(ui.button("Price check", lambda: (_reveal(self.preview_revealer, False),
                                                             self.load_text(text, "preview", force=True)),
                                     kind="primary"))
            actions.append(ui.button("Dismiss", lambda: _reveal(self.preview_revealer, False), kind="flat",
                                     small=True))
            row.append(actions)
            card.add(row)
            self.preview_revealer.set_child(card)
            _reveal(self.preview_revealer, True)

    def _ok(entry) -> bool:
        try:
            parse_bound(entry.get_text())
            return True
        except ValueError:
            return False


class _FakeRead:
    """Minimal ``ClipboardRead`` stand-in for routing a pinned command to the preview."""

    def __init__(self, text):
        self.text, self.is_item, self.kind, self.prompt = text, True, "item", None
