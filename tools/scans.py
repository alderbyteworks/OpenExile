"""Scan and calculator tools: Instilling (CFT-03), Well of Souls (CFT-04, F8), Rune Rewards (CFT-06),
Ritual Loot (CFT-07, F5) and Revealed Mods (AUX-01, F9).

Layout of this module:

* GTK-free logic first (instilling maths, scan dictionaries, desecrated pools, revealed-tier lookup,
  Ritual reward-grid segmentation, the taught icon library). ``tests/test_scans.py`` covers it.
* GTK pages after the ``GTK`` banner. Every page has loading / empty / content / error states, labels its
  data sources with their age, and keeps manual entry available when capture or OCR is unavailable.

The recognition contract from ``core/ocr.py`` holds everywhere: only ``Match.confirmed`` rows are valued,
counted or stored. Uncertain rows are shown separately and can be confirmed, corrected or rejected.
"""
from __future__ import annotations

import io
import json
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import numpy as np

from core import capture, ocr
from core import gamedata as gd

KEYS = ("Instilling", "Well of Souls", "Rune Rewards", "Ritual Loot", "Revealed Mods")

ROOT = Path(__file__).resolve().parent.parent
TUTORIALS = ROOT / "Installed tutorials"
REF_1080 = capture.Rect(0, 0, 1920, 1080)

# ==================================================================================================
# Instilling (CFT-03)
# ==================================================================================================

# A dot colour per emotion word, roughly the liquid's in-game tint (decorative only; the name is always shown).
EMOTION_TINT = {
    "Ire": "#c0443a", "Guilt": "#b0507c", "Greed": "#c9a24a", "Paranoia": "#b6b04a", "Envy": "#58a35a",
    "Disgust": "#7f9a3c", "Despair": "#4d6fb3", "Fear": "#8a5bc4", "Suffering": "#8c8c96",
    "Isolation": "#a7b0bd", "Melancholy": "#c7c7cf", "Ferocity": "#d8d2c0", "Contempt": "#d26a8a",
}


def _emotion_order(emotion) -> tuple:
    order = list(EMOTION_TINT)               # Ire ... Contempt: the reforging ladder, as the game lists it
    rank = order.index(emotion.emotion) if emotion.emotion in order else len(order)
    return (rank, emotion.tier_level, emotion.name)


def emotion_ladder() -> list:
    """Normal (non-Ancient) liquid emotions, cheapest tier first. The reforging bench turns 3 of one tier
    into 1 of the next, so the order matters for availability and cost."""
    return sorted(gd.emotions(ancient=False), key=_emotion_order)


def effective_prices(words: Sequence[str], prices: Mapping[str, Any], bench: bool) -> dict:
    """Unit price per emotion word. With the bench, a tier never costs more than 3x the tier below it.
    Unknown prices stay None (never 0); an unknown lower tier does not cap the next one."""
    out: dict = {}
    previous: Optional[Decimal] = None
    for word in words:
        raw = prices.get(word)
        price = None if raw is None else Decimal(str(raw))
        if bench and previous is not None:
            via = previous * 3
            price = via if price is None else min(price, via)
        out[word] = price
        previous = price
    return out


def plan_recipe(recipe: Sequence[str], stock: Mapping[str, int], words: Sequence[str], bench: bool) -> tuple:
    """(available, missing Counter) for one recipe given tracked quantities.

    With the bench, surplus of a tier is carried upward at 3 -> 1 before the next tier is checked."""
    need = Counter(recipe)
    missing: Counter = Counter()
    carry = 0
    for word in words:
        have = int(stock.get(word, 0) or 0) + (carry if bench else 0)
        wanted = need.get(word, 0)
        if have >= wanted:
            carry = (have - wanted) // 3
        else:
            missing[word] = wanted - have
            carry = 0
    unknown = [w for w in need if w not in words]
    for word in unknown:                                 # an emotion the ladder does not know: never "available"
        missing[word] = need[word]
    return (not missing, missing)


def _sum_prices(words: Iterable[str], prices: Mapping[str, Optional[Decimal]]) -> Optional[Decimal]:
    total = Decimal(0)
    for word in words:
        price = prices.get(word)
        if price is None:
            return None
        total += price
    return total


@dataclass
class RecipeRow:
    name: str
    stats: tuple
    recipe: tuple
    total: Optional[Decimal]
    missing: Counter
    missing_cost: Optional[Decimal]
    available: bool
    tier_sum: int
    blob: str = ""

    @property
    def missing_text(self) -> str:
        return ", ".join(f"{n}× {w}" for w, n in self.missing.items())


def recipe_rows(anoints: Iterable[Any], prices: Mapping[str, Any], stock: Mapping[str, int],
                bench: bool, ladder: Optional[Sequence[Any]] = None) -> list:
    ladder = list(ladder if ladder is not None else emotion_ladder())
    words = [e.emotion for e in ladder]
    tiers = {e.emotion: i + 1 for i, e in enumerate(ladder)}
    unit = effective_prices(words, prices, bench)
    rows = []
    for anoint in anoints:
        recipe = tuple(anoint.recipe)
        ok, missing = plan_recipe(recipe, stock, words, bench)
        missing_words = [w for w, n in missing.items() for _ in range(n)]
        rows.append(RecipeRow(
            name=anoint.name, stats=tuple(anoint.stats), recipe=recipe, total=_sum_prices(recipe, unit),
            missing=missing, missing_cost=_sum_prices(missing_words, unit) if missing else Decimal(0),
            available=ok, tier_sum=sum(tiers.get(w, 99) for w in recipe),
            blob=" ".join((anoint.name, *anoint.stats, *recipe)).casefold()))
    return rows


SORTS = (("price", "Price"), ("missing", "Cost to complete"), ("name", "Name"), ("tier", "Emotion tier"))


def filter_recipes(rows: Sequence[RecipeRow], query: str = "", *, only_available: bool = False,
                   sort: str = "price", descending: bool = True) -> list:
    words = [w for w in (query or "").casefold().split() if w]
    picked = [r for r in rows if (not only_available or r.available) and all(w in r.blob for w in words)]
    key = {"price": lambda r: r.total, "missing": lambda r: r.missing_cost,
           "name": lambda r: r.name.casefold(), "tier": lambda r: r.tier_sum}.get(sort, lambda r: r.total)
    known = [r for r in picked if key(r) is not None]
    unknown = [r for r in picked if key(r) is None]
    known.sort(key=lambda r: (key(r), r.name), reverse=descending)
    return known + sorted(unknown, key=lambda r: r.name)     # missing values last in both directions


def reverse_lookup(emotions: Sequence[str], any_order: bool = False):
    """The notable a three-emotion recipe instils (order matters in game) or None."""
    if len(emotions) != 3 or not all(emotions):
        return None
    try:
        return gd.anoint_for(*emotions, any_order=any_order)
    except LookupError:
        return None


# ==================================================================================================
# Scan dictionaries and shared helpers
# ==================================================================================================

_RANGE_RE = re.compile(r"\(\s*[+-]?\d+(?:\.\d+)?\s*-\s*[+-]?\d+(?:\.\d+)?\s*\)")
_NUM_RE = re.compile(r"(?<![\w#.])\d+(?:\.\d+)?")


def mod_template(line: str) -> str:
    """Game modifier line -> OCR template: ranges and plain numbers become ``#``."""
    text = _RANGE_RE.sub("#", line.strip())
    return _NUM_RE.sub("#", text)


def fill_template(template: str, values: Sequence[float]) -> str:
    """Put recognised numbers back into a template (``#`` in order); unmatched ``#`` stay."""
    out, values = [], list(values)
    for part in re.split(r"(#)", template or ""):
        if part == "#" and values:
            value = values.pop(0)
            out.append(str(int(value)) if float(value).is_integer() else f"{value:g}")
        else:
            out.append(part)
    return "".join(out)


def _version() -> str:
    try:
        rev = gd.revision()
        return f"{rev.game_patch}/{rev.revision}"
    except Exception:                                  # damaged game data: the scan still runs
        return "unknown"


@lru_cache(maxsize=1)
def reward_dictionary() -> ocr.Dictionary:
    """Every stackable and socketable name the game knows (currency, runes, scraps, essences, omens ...)."""
    names = [item.name for item in gd.items() if item.name]
    names += [aug.name for aug in gd.augments() if aug.name]
    return ocr.Dictionary("rewards", _version(), names, source="core.gamedata items + augments")


@lru_cache(maxsize=2)
def mod_dictionary(scope: str = "all") -> ocr.Dictionary:
    """Modifier templates. ``desecrated``: Abyss modifiers only; ``all``: desecrated + equipment pool."""
    domains = ("desecrated",) if scope == "desecrated" else ("desecrated", "item")
    entries: dict = {}
    for domain in domains:
        for mod in gd.mods(domain):
            if mod.affix not in ("prefix", "suffix"):
                continue
            for line in (mod.text or "").splitlines():
                template = mod_template(line)
                if len(template) >= 6:
                    entries[template] = True
    return ocr.Dictionary(f"mods-{scope}", _version(), list(entries), source="core.gamedata mods")


RITUAL_HEADER = ocr.Dictionary("ritual-header", "ui-1", ("Tribute", "Rituals Remaining"),
                               source="Labels of the Ritual Favours window")

# Default regions measured on the 1920x1080 reference captures (left-anchored, normalised to height).
REGIONS = {
    "rune_rewards.list": capture.Region.from_pixels((215, 150, 330, 480), REF_1080, "left"),
    "well.tooltip": capture.Region.from_pixels((775, 255, 645, 320), REF_1080, "left"),
    "well.choices": capture.Region.from_pixels((372, 588, 514, 240), REF_1080, "left"),
    "ritual.header": capture.Region.from_pixels((440, 165, 370, 90), REF_1080, "left"),
    "ritual.grid": capture.Region.from_pixels((310, 268, 630, 525), REF_1080, "left"),
}
RITUAL_COLS, RITUAL_ROWS = 12, 10


def crop(pixels: np.ndarray, rect: Any) -> np.ndarray:
    x, y, w, h = (int(v) for v in rect)
    height, width = pixels.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        return np.zeros((1, 1, 3), dtype=np.uint8)
    return pixels[y0:y1, x0:x1]


def png_bytes(pixels: np.ndarray) -> bytes:
    from PIL import Image
    buffer = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(pixels)).save(buffer, "PNG")
    return buffer.getvalue()


def reference_frames(folder: str) -> list:
    """(path, label) of the supplied reference captures for a tool (Windows tutorial video frames)."""
    base = TUTORIALS / folder
    if not base.is_dir():
        return []
    return [(str(p), f"{folder} · {p.stem}") for p in sorted(base.glob("*.jpg")) + sorted(base.glob("*.png"))]


# ==================================================================================================
# Revealed modifiers and the Well of Souls desecrated pool
# ==================================================================================================

FAMILIES = {"amanamu_mod": "Amanamu", "ulaman_mod": "Ulaman", "kurgal_mod": "Kurgal"}
OMENS = (("", "No omen", "All Abyssal families"), ("amanamu_mod", "Omen of the Liege", "Amanamu"),
         ("ulaman_mod", "Omen of the Sovereign", "Ulaman"), ("kurgal_mod", "Omen of the Blackblood", "Kurgal"))
BONES = {
    "gnawed": ("Gnawed", "Gnawed: for lower-level items; modifier tiers above level 64 are excluded "
                         "(community rule, verify in game).", None, 64),
    "preserved": ("Preserved", "Preserved: no extra currency-level restriction. The item level still limits "
                               "the maximum possible tier.", None, None),
    "ancient": ("Ancient", "Ancient: excludes modifier tiers below level 40. The item level still limits "
                           "the maximum possible tier.", 40, None),
}
_HIDDEN_TAGS = {"unveiled_mod", "default"}


def family_of(mod: Any) -> Optional[str]:
    for tag in getattr(mod, "tags", ()) or ():
        if tag in FAMILIES:
            return FAMILIES[tag]
    return None


def display_tags(mod: Any) -> list:
    """Tags as the overlay shows them: Prefix/Suffix, the Abyssal family, then the modifier's own tags."""
    tags = []
    if getattr(mod, "affix", None):
        tags.append(mod.affix.capitalize())
    family = family_of(mod)
    if family:
        tags.append(family)
    for tag in getattr(mod, "tags", ()) or ():
        if tag in _HIDDEN_TAGS or tag.endswith("_mod") or tag in FAMILIES:
            continue
        tags.append(tag.replace("_", " ").title())
    return list(dict.fromkeys(tags))


@dataclass
class PoolRow:
    tier: Optional[int]
    tags: list
    text: str
    level: int
    chance: Optional[float]
    family: Optional[str]
    mod_id: str
    mod_type: str


def desecrated_pool(base: Any, item_level: int, bone: str = "preserved", omen: str = "") -> list:
    """Desecrated modifiers a bone can reveal on ``base`` at ``item_level``.

    Spawn weights in the client data are 0/1, so the chance is a uniform estimate over the pool."""
    _, _, min_level, cap = BONES.get(bone, BONES["preserved"])
    level = min(int(item_level), cap) if cap else int(item_level)
    mods = gd.eligible_mods(base, level, domain="desecrated")
    rows = []
    for mod in mods:
        if mod.affix not in ("prefix", "suffix"):
            continue
        if min_level and mod.level < min_level:
            continue
        if omen and omen not in mod.tags:
            continue
        rows.append(mod)
    chance = (100.0 / len(rows)) if rows else None
    out = [PoolRow(gd.tier_of(m, base), display_tags(m), (m.text or "").replace("\n", " / "), m.level, chance,
                   family_of(m), m.id, m.type) for m in rows]
    out.sort(key=lambda r: (r.mod_type, r.tier or 99))
    return out


def filter_pool(rows: Sequence[PoolRow], tags: Iterable[str] = (), *, compact: bool = False,
                query: str = "") -> list:
    """Any selected tag matches (OR, as on Windows). ``compact`` keeps the best tier per modifier."""
    wanted = set(tags)
    needle = (query or "").casefold()
    picked = [r for r in rows if (not wanted or wanted.intersection(r.tags)) and needle in r.text.casefold()]
    if compact:
        best: dict = {}
        for row in picked:
            if row.mod_type not in best or (row.tier or 99) < (best[row.mod_type].tier or 99):
                best[row.mod_type] = row
        picked = [r for r in picked if best.get(r.mod_type) is r]
    return picked


@dataclass
class RevealedInfo:
    text: str
    tier: Optional[int] = None
    level: Optional[int] = None
    family: Optional[str] = None
    tags: list = field(default_factory=list)
    mod_id: Optional[str] = None
    in_range: bool = False
    tiers_total: Optional[int] = None

    @property
    def label(self) -> str:
        if self.tier is None:
            return "Tier unknown"
        return f"Tier {self.tier}" + (f" · ilvl {self.level}" if self.level else "")


def describe_revealed(entry: str, values: Sequence[float] = (), base: Any = None) -> RevealedInfo:
    """Tier, level, family and tags of a revealed (or tooltip) modifier line."""
    line = fill_template(entry, values) if "#" in (entry or "") else (entry or "")
    hits: tuple = ()
    for domain in ("desecrated", None):
        try:
            hits = gd.find_mods(line, base, domain=domain) if domain else gd.find_mods(line, base)
        except (LookupError, ValueError):
            hits = ()
        if hits:
            break
    if not hits:
        return RevealedInfo(line)
    hit = next((h for h in hits if h.in_range), hits[0])
    mod = hit.mod
    try:
        tier = gd.tier_of(mod, base)
        total = len(gd.mod_tiers(mod, base))
    except (LookupError, ValueError):
        tier, total = None, None
    return RevealedInfo(line, tier, mod.level, family_of(mod), display_tags(mod), mod.id, bool(hit.in_range), total)


_ILVL_RE = re.compile(r"item\s*level[:\s]*([0-9Il|]{1,3})", re.I)


def parse_tooltip_header(lines: Sequence[str]) -> dict:
    """Base type and item level from OCR'd tooltip lines (the Well shows "Body Armour: Item Level 81")."""
    info: dict = {"base": None, "item_level": None, "item_class": None}
    for text in lines:
        found = _ILVL_RE.search(text)
        if found and info["item_level"] is None:
            digits = found.group(1).translate(str.maketrans("Il|", "111"))
            if digits.isdigit():
                info["item_level"] = int(digits)
            head = text[:found.start()].strip(" :").strip()
            if head:
                info["item_class"] = head.title()
    for text in lines:
        if info["base"] is None and len(text) > 3:
            try:
                base = gd.resolve_base(text.title())
            except Exception:
                base = None
            if base is not None and base.name.casefold() in text.casefold():
                info["base"] = base
    return info


# ==================================================================================================
# Ritual reward grid
# ==================================================================================================

@dataclass
class GridItem:
    col: int
    row: int
    w: int
    h: int
    match: ocr.Match

    def rect(self, cell: float, origin: tuple = (0, 0)) -> tuple:
        ox, oy = origin
        return (round(ox + self.col * cell), round(oy + self.row * cell), round(self.w * cell), round(self.h * cell))


def cell_features(pixels: np.ndarray, cols: int = RITUAL_COLS, rows: int = RITUAL_ROWS) -> np.ndarray:
    """Per cell: (grey standard deviation, blue minus red, mean brightness) of the cell's inner area."""
    height, width = pixels.shape[:2]
    cw, ch = width / cols, height / rows
    out = np.zeros((rows, cols, 3), dtype=np.float32)
    px = pixels.astype(np.float32)
    for r in range(rows):
        for c in range(cols):
            x0, x1 = int(c * cw + cw * 0.18), int((c + 1) * cw - cw * 0.18)
            y0, y1 = int(r * ch + ch * 0.18), int((r + 1) * ch - ch * 0.18)
            inner = px[y0:max(y1, y0 + 1), x0:max(x1, x0 + 1)]
            grey = inner.mean(axis=2)
            out[r, c] = (grey.std(), (inner[..., 2] - inner[..., 0]).mean(), grey.mean())
    return out


def cell_occupancy(pixels: np.ndarray, cols: int = RITUAL_COLS, rows: int = RITUAL_ROWS) -> np.ndarray:
    """True where a reward covers the cell. Empty Ritual cells are near-black with a faint pattern;
    rewards sit on the game's dark-blue item backdrop and carry icon detail."""
    feats = cell_features(pixels, cols, rows)
    std, blue, bright = feats[..., 0], feats[..., 1], feats[..., 2]
    return (blue > 8.0) | (std > 6.0) | (bright > 14.0)


def _component(occ: np.ndarray, taken: np.ndarray, col: int, row: int) -> list:
    stack, seen = [(row, col)], set()
    while stack:
        r, c = stack.pop()
        if (r, c) in seen or not (0 <= r < occ.shape[0] and 0 <= c < occ.shape[1]):
            continue
        if not occ[r, c] or taken[r, c]:
            continue
        seen.add((r, c))
        stack += [(r + 1, c), (r - 1, c), (r, c + 1), (r, c - 1)]
    return sorted(seen)


def segment_rewards(pixels: np.ndarray, templates: Mapping[str, tuple], *, cols: int = RITUAL_COLS,
                    rows: int = RITUAL_ROWS, occupancy: Optional[np.ndarray] = None,
                    accept: float = 0.80, review: float = 0.55, margin: float = 0.06) -> list:
    """Split the reward grid into items and name them from taught icons.

    ``templates``: name -> (image, width_cells, height_cells). Scanning top-left first, every footprint a
    template fits is compared (``ocr.compare_icons``); the best one above ``review`` claims its cells.
    Cells no template claims are grouped into connected blobs and returned UNMATCHED for the user to name."""
    occ = cell_occupancy(pixels, cols, rows) if occupancy is None else occupancy
    taken = np.zeros_like(occ, dtype=bool)
    height, width = pixels.shape[:2]
    cw, ch = width / cols, height / rows
    items = []
    best_guess: dict = {}
    # pass 1: taught icons claim their footprints, top-left first
    for r in range(rows):
        for c in range(cols):
            if not occ[r, c] or taken[r, c]:
                continue
            ranked = []
            for name, (image, tw, th) in templates.items():
                if c + tw > cols or r + th > rows:
                    continue
                footprint = occ[r:r + th, c:c + tw]
                if not footprint.all() or taken[r:r + th, c:c + tw].any():
                    continue
                part = pixels[int(r * ch):int((r + th) * ch), int(c * cw):int((c + tw) * cw)]
                ranked.append((ocr.compare_icons(part, image), name, tw, th))
            ranked.sort(key=lambda t: (-t[0], t[1]))
            candidates = tuple(ocr.Candidate(n, round(s, 4)) for s, n, _, _ in ranked[:5])
            if ranked and ranked[0][0] >= review:
                score, name, tw, th = ranked[0]
                reasons = []
                if score < accept:
                    reasons.append(f"only {score:.0%} similar to the taught icon")
                if len(ranked) > 1 and score - ranked[1][0] < margin:
                    reasons.append(f"ambiguous with “{ranked[1][1]}”")
                status = ocr.MatchStatus.UNCERTAIN if reasons else ocr.MatchStatus.ACCEPTED
                taken[r:r + th, c:c + tw] = True
                box = (int(c * cw), int(r * ch), int(tw * cw), int(th * ch))
                items.append(GridItem(c, r, tw, th, ocr.Match("", name, status, round(score, 4), 1.0, 1, (),
                                                                candidates, tuple(reasons), box)))
                continue
            if ranked:
                best_guess[(r, c)] = (ranked[0], candidates)
    # pass 2: whatever no taught icon claimed becomes a blob for the user to name
    for r in range(rows):
        for c in range(cols):
            if not occ[r, c] or taken[r, c]:
                continue
            guess, candidates = best_guess.get((r, c), (None, ()))
            ranked = [guess] if guess else []
            cells = _component(occ, taken, c, r)
            for rr, cc in cells:
                taken[rr, cc] = True
            c0, c1 = min(x for _, x in cells), max(x for _, x in cells)
            r0, r1 = min(y for y, _ in cells), max(y for y, _ in cells)
            box = (int(c0 * cw), int(r0 * ch), int((c1 - c0 + 1) * cw), int((r1 - r0 + 1) * ch))
            reason = "no taught icon resembles this reward" if templates else "icon library is empty: name it once"
            items.append(GridItem(c0, r0, c1 - c0 + 1, r1 - r0 + 1,
                                  ocr.Match("", ranked[0][1] if ranked else None, ocr.MatchStatus.UNMATCHED,
                                            round(ranked[0][0], 4) if ranked else 0.0, 1.0, 1, (), candidates,
                                            (reason,), box)))
    return items


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-") or "icon"


class IconLibrary:
    """Reward icons the user has named once, reused by later scans (the Windows build ships a reward icon
    cache; no redistributable icon set exists for Linux, so it is learnt from corrections).

    Layout: ``<dir>/index.json`` ({name: {"file", "w", "h", "taught"}}) + one PNG per name."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.index_path = self.dir / "index.json"
        self._lock = threading.Lock()
        self.load_error: Optional[str] = None
        self.index = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict) and "file" in v}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError) as exc:
            self.load_error = f"icon library unreadable ({exc}); starting empty"
            return {}

    def __len__(self) -> int:
        return len(self.index)

    def names(self) -> list:
        return sorted(self.index)

    def templates(self) -> dict:
        from PIL import Image
        out = {}
        for name, meta in self.index.items():
            try:
                image = np.asarray(Image.open(self.dir / meta["file"]).convert("RGB"))
            except (OSError, ValueError):
                continue
            out[name] = (image, int(meta.get("w", 1)), int(meta.get("h", 1)))
        return out

    def teach(self, name: str, image: np.ndarray, w: int, h: int) -> None:
        from core import storage
        name = name.strip()
        if not name:
            raise ValueError("an icon needs a name")
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            file = f"{_slug(name)}.png"
            storage.atomic_write(self.dir / file, png_bytes(image))
            self.index[name] = {"file": file, "w": int(w), "h": int(h), "taught": time.time()}
            storage.atomic_write_json(self.index_path, self.index)

    def forget(self, name: str) -> None:
        from core import storage
        with self._lock:
            meta = self.index.pop(name, None)
            if meta:
                try:
                    (self.dir / meta["file"]).unlink()
                except OSError:
                    pass
                storage.atomic_write_json(self.index_path, self.index)


def parse_tribute(result: ocr.MatchResult) -> dict:
    out = {"tribute": None, "remaining": None}
    for m in result.confirmed:
        if m.entry == "Tribute" and m.quantity is not None:
            out["tribute"] = m.quantity
        elif m.entry == "Rituals Remaining" and m.quantity is not None:
            out["remaining"] = m.quantity
    return out


# ==================================================================================================
# Storage
# ==================================================================================================

def _migrations():
    from core import storage
    return [storage.Migration(1, """
        CREATE TABLE IF NOT EXISTS scans_instilling_stock(
            emotion TEXT PRIMARY KEY, quantity INTEGER NOT NULL DEFAULT 0, updated REAL);
        CREATE TABLE IF NOT EXISTS scans_history(
            id INTEGER PRIMARY KEY, tool TEXT NOT NULL, created REAL NOT NULL, source TEXT,
            summary TEXT, result TEXT);
        CREATE INDEX IF NOT EXISTS scans_history_tool ON scans_history(tool, created);
    """, "instilling stock and confirmed scan history")]


def load_stock(db) -> dict:
    return {row[0]: int(row[1]) for row in db.execute("SELECT emotion, quantity FROM scans_instilling_stock")}


def save_stock(db, emotion: str, quantity: int) -> None:
    with db:
        db.execute("INSERT INTO scans_instilling_stock(emotion, quantity, updated) VALUES(?,?,?) "
                   "ON CONFLICT(emotion) DO UPDATE SET quantity=excluded.quantity, updated=excluded.updated",
                   (emotion, max(0, int(quantity)), time.time()))


def save_history(db, tool: str, source: str, summary: str, result: Mapping[str, Any]) -> None:
    """Store a scan; ``result`` must contain confirmed rows only."""
    with db:
        db.execute("INSERT INTO scans_history(tool, created, source, summary, result) VALUES(?,?,?,?,?)",
                   (tool, time.time(), source, summary, json.dumps(result, default=str)))
        db.execute("DELETE FROM scans_history WHERE tool=? AND id NOT IN "
                   "(SELECT id FROM scans_history WHERE tool=? ORDER BY created DESC LIMIT 50)", (tool, tool))


def recent_history(db, tool: str, limit: int = 5) -> list:
    return [dict(zip(("created", "source", "summary"), row)) for row in db.execute(
        "SELECT created, source, summary FROM scans_history WHERE tool=? ORDER BY created DESC LIMIT ?",
        (tool, limit))]


def prefs():
    from core import storage
    return storage.get_settings().namespace("scans", {
        "ritual_threshold": 50, "ritual_unit": "exalted", "well_bone": "preserved", "well_compact": False,
        "instill_bench": True, "instill_sort": "price", "instill_desc": True, "instill_available": False})


# ==================================================================================================
# Shared services (lazy, process-wide)
# ==================================================================================================

_SHARED: dict = {}
_SHARED_LOCK = threading.Lock()


def capture_manager(ctx=None) -> capture.CaptureManager:
    """The app's CaptureManager when the shell provides one, else one shared by these tools."""
    app_manager = getattr(ctx, "capture", None) or getattr(getattr(ctx, "app", None), "capture", None)
    if isinstance(app_manager, capture.CaptureManager):
        return app_manager
    with _SHARED_LOCK:
        if "capture" not in _SHARED:
            _SHARED["capture"] = capture.CaptureManager()
        return _SHARED["capture"]


def economy_engine():
    with _SHARED_LOCK:
        if "economy" not in _SHARED:
            from core import economy
            _SHARED["economy"] = economy.get_engine()
        return _SHARED["economy"]


def price_source(status: Any) -> tuple:
    """(StaleBanner source, fetched_at) for an economy Status."""
    state = getattr(status, "state", "empty")
    source = {"live": "live", "stale": "cache", "bundled": "bundled"}.get(state, "bundled")
    return source, getattr(status, "updated_at", None)


def value_ex(engine, name: Optional[str], qty: Any = 1) -> Optional[Decimal]:
    if engine is None or not name:
        return None
    try:
        valuation = engine.value_of(name, qty or 1, "exalted")
    except Exception:
        return None
    return valuation.total if getattr(valuation, "known", False) else None


def fmt_ex(value: Any) -> str:
    if value is None:
        return "—"
    v = float(value)
    if v >= 100:
        return f"{v:,.0f} ex"
    if v >= 10:
        return f"{v:.1f} ex"
    if v >= 1:
        return f"{v:.2f} ex"
    return f"{v:.3g} ex"


# ==================================================================================================
# GTK
# ==================================================================================================

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from core import ui  # noqa: E402


def build(ctx, key):
    try:
        from core import storage
        storage.migrate(ctx.db, "scans", _migrations())
    except Exception as exc:                            # schema too new / damaged DB: say so, keep app alive
        page = ui.Page(subtitle=key)
        page.add(ui.error_view("Saved scan data is unavailable", str(exc)))
        return page
    try:
        gd.revision()
    except Exception as exc:
        page = ui.Page(subtitle=key)
        page.add(ui.error_view("Game data is damaged", f"{exc}. Reinstall or run dev/fetch_gamedata.py."))
        return page
    pages = {"Instilling": InstillingPage, "Well of Souls": WellOfSoulsPage, "Rune Rewards": RuneRewardsPage,
             "Ritual Loot": RitualLootPage, "Revealed Mods": RevealedModsPage}
    return pages[key](ctx, key)


def _clear(box: Gtk.Widget) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _dot(color: str, size: int = 12) -> Gtk.DrawingArea:
    area = Gtk.DrawingArea()
    area.set_content_width(size)
    area.set_content_height(size)
    area.set_valign(Gtk.Align.CENTER)

    def draw(_a, cr, w, h):
        cr.arc(w / 2, h / 2, min(w, h) / 2 - 1, 0, 6.2832)
        cr.set_source_rgba(*ui.rgba(color, 1.0))
        cr.fill_preserve()
        cr.set_source_rgba(*ui.rgba("border_strong", 0.9))
        cr.set_line_width(1)
        cr.stroke()
    area.set_draw_func(draw)
    return area


class FramePreview(Gtk.DrawingArea):
    """A captured image scaled to fit, with labelled boxes drawn on top."""

    def __init__(self, height: int = 220):
        super().__init__()
        self.set_content_height(height)
        self.set_hexpand(True)
        self.surface = None
        self.boxes: list = []
        self.empty_text = "No image yet"
        self.set_draw_func(self._draw)

    def set_image(self, png: Optional[bytes], boxes: Sequence[tuple] = ()) -> None:
        self.surface = cairo.ImageSurface.create_from_png(io.BytesIO(png)) if png else None
        self.boxes = list(boxes)
        self.queue_draw()

    def set_boxes(self, boxes: Sequence[tuple]) -> None:
        self.boxes = list(boxes)
        self.queue_draw()

    def _draw(self, _area, cr, width, height):
        cr.set_source_rgba(*ui.rgba("bg_deep", 1))
        cr.rectangle(0, 0, width, height)
        cr.fill()
        if self.surface is None:
            cr.set_source_rgba(*ui.rgba("dim", 1))
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(12)
            ext = cr.text_extents(self.empty_text)
            cr.move_to((width - ext.width) / 2, height / 2)
            cr.show_text(self.empty_text)
            return
        sw, sh = self.surface.get_width(), self.surface.get_height()
        scale = min(width / max(sw, 1), height / max(sh, 1))
        ox, oy = (width - sw * scale) / 2, (height - sh * scale) / 2
        cr.save()
        cr.translate(ox, oy)
        cr.scale(scale, scale)
        cr.set_source_surface(self.surface, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.paint()
        cr.restore()
        cr.set_font_size(10)
        for rect, color, text in self.boxes:
            x, y, w, h = rect
            cr.set_source_rgba(*ui.rgba(color, 0.95))
            cr.set_line_width(2)
            cr.rectangle(ox + x * scale + 1, oy + y * scale + 1, w * scale - 2, h * scale - 2)
            cr.stroke()
            if text:
                cr.set_source_rgba(*ui.rgba("bg_deep", 0.8))
                ext = cr.text_extents(text)
                cr.rectangle(ox + x * scale + 2, oy + y * scale + 2, ext.width + 6, 14)
                cr.fill()
                cr.set_source_rgba(*ui.rgba(color, 1))
                cr.move_to(ox + x * scale + 5, oy + y * scale + 13)
                cr.show_text(text)


STATUS_BADGE = {
    ocr.MatchStatus.ACCEPTED: ("Accepted", "success"), ocr.MatchStatus.CORRECTED: ("Corrected", "info"),
    ocr.MatchStatus.UNCERTAIN: ("Uncertain", "warning"), ocr.MatchStatus.UNMATCHED: ("Unmatched", "error"),
    ocr.MatchStatus.REJECTED: ("Rejected", "neutral"),
}


class ReviewList(Gtk.Box):
    """Recognition results split into Confirmed and Needs review, every row editable.

    ``value_widget(match)`` renders the trailing value cell; ``on_change()`` fires after any decision."""

    def __init__(self, dictionary_fn: Callable[[], ocr.Dictionary], *, quantities: bool = False,
                 value_widget: Optional[Callable[[ocr.Match], Gtk.Widget]] = None,
                 on_change: Optional[Callable[[], None]] = None, add_placeholder: str = "Add a row by name…",
                 confirmed_title: str = "Confirmed", review_title: str = "Needs review",
                 extra_widget: Optional[Callable[[ocr.Match], Optional[Gtk.Widget]]] = None,
                 on_correct: Optional[Callable[[ocr.Match], None]] = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.dictionary_fn = dictionary_fn
        self.quantities = quantities
        self.value_widget = value_widget
        self.extra_widget = extra_widget
        self.on_change = on_change
        self.on_correct = on_correct
        self.result = ocr.MatchResult([])
        self.confirmed_card = ui.Card(title=confirmed_title, subtitle="Accepted by policy or corrected by you; "
                                                                     "only these rows are valued")
        self.review_card = ui.Card(title=review_title, kind="accent",
                                   subtitle="Not counted until you confirm or correct them")
        self.append(self.confirmed_card)
        self.append(self.review_card)
        self.rejected_note = ui.caption("")
        self.append(self.rejected_note)
        adder = ui.hbox(8)
        self.add_entry = Gtk.Entry(placeholder_text=add_placeholder, hexpand=True)
        self.add_entry.connect("activate", lambda *_: self._add_manual())
        adder.append(self.add_entry)
        adder.append(ui.button("Add", self._add_manual, icon_name="list-add-symbolic"))
        self.append(adder)

    # -- data -------------------------------------------------------------------------------
    def set_result(self, result: ocr.MatchResult) -> None:
        self.result = result
        self.refresh()

    def _display(self, match: ocr.Match) -> str:
        if match.entry and "#" in match.entry:
            return fill_template(match.entry, match.values)
        return match.entry or match.raw_text or ""

    def _apply_text(self, match: ocr.Match, text: str, qty: Optional[int]) -> None:
        text = text.strip()
        if not text:
            return
        hit = ocr.match_text(text, self.dictionary_fn(), ocr_conf=1.0)
        if hit is not None and hit.entry and hit.score >= 0.85:
            match.correct(hit.entry, qty if qty is not None else hit.quantity, hit.values or None)
        else:
            match.correct(text, qty)
        if self.on_correct:
            self.on_correct(match)
        self._changed()

    def _add_manual(self) -> None:
        text = self.add_entry.get_text().strip()
        if not text:
            return
        rows = ocr.match_lines([text], self.dictionary_fn()).matches
        if rows:
            row = rows[0]
            if not row.confirmed and row.entry is None:
                row.correct(text)
            self.result.matches.append(row)
        self.add_entry.set_text("")
        self._changed()

    def _changed(self) -> None:
        self.refresh()
        if self.on_change:
            self.on_change()

    # -- view -------------------------------------------------------------------------------
    def refresh(self) -> None:
        for card in (self.confirmed_card, self.review_card):
            _clear(card.body)
        confirmed, review = self.result.confirmed, self.result.needs_review
        for match in confirmed:
            self.confirmed_card.add(self._row(match))
        for match in review:
            self.review_card.add(self._row(match))
        if not confirmed:
            self.confirmed_card.add(ui.caption("Nothing confirmed yet."))
        self.review_card.set_visible(bool(review))
        rejected = len(self.result.rejected)
        self.rejected_note.set_text(f"{rejected} rejected row{'s' if rejected != 1 else ''} hidden" if rejected else "")
        self.rejected_note.set_visible(bool(rejected))

    def _row(self, match: ocr.Match) -> Gtk.Widget:
        row = ui.hbox(10, css="mt-scan-row")
        text, kind = STATUS_BADGE[match.status]
        tip = "; ".join(match.reasons) if match.reasons else f"confidence {match.confidence:.0%}"
        status = ui.badge(text, kind, tooltip=tip)
        status.set_valign(Gtk.Align.CENTER)
        status.set_size_request(92, -1)
        row.append(status)

        middle = ui.vbox(2)
        middle.set_hexpand(True)
        entry = Gtk.Entry(text=self._display(match), hexpand=True)
        entry.set_tooltip_text("Edit and press Enter to correct this row")
        spin = None
        if self.quantities:
            spin = Gtk.SpinButton.new_with_range(0, 99999, 1)
            spin.set_value(match.quantity if match.quantity is not None else 1)
            spin.set_tooltip_text("Quantity")
            spin.set_valign(Gtk.Align.CENTER)

        def apply(*_):
            self._apply_text(match, entry.get_text(), int(spin.get_value()) if spin else None)
        entry.connect("activate", apply)
        middle.append(entry)
        detail = []
        if match.raw_text and match.raw_text != self._display(match):
            detail.append(f"read “{match.raw_text}”")
        if match.reasons:
            detail.append("; ".join(match.reasons))
        if match.original_entry and match.original_entry != match.entry:
            detail.append(f"was “{match.original_entry}”")
        if detail:
            middle.append(ui.caption(" · ".join(detail), ellipsize=True))
        row.append(middle)
        if spin is not None:
            def qty_changed(button):
                match.quantity = int(button.get_value())
                if self.on_change:
                    self.on_change()
            spin.connect("value-changed", qty_changed)
            row.append(spin)
        if self.extra_widget:
            extra = self.extra_widget(match)
            if extra is not None:
                row.append(extra)
        if self.value_widget:
            cell = self.value_widget(match)
            cell.set_valign(Gtk.Align.CENTER)
            row.append(cell)

        if match.candidates and not match.confirmed:
            menu = Gtk.MenuButton(icon_name="view-list-symbolic", tooltip_text="Suggestions")
            menu.add_css_class("flat")
            pop = Gtk.Popover()
            box = ui.vbox(2, margin=6)
            for cand in match.candidates[:6]:
                label = f"{cand.entry}  ({cand.score:.0%})"

                def pick(c=cand):
                    pop.popdown()
                    match.correct(c.entry, int(spin.get_value()) if spin else None)
                    if self.on_correct:
                        self.on_correct(match)
                    self._changed()
                box.append(ui.button(label, pick, kind="flat", small=True))
            pop.set_child(box)
            menu.set_popover(pop)
            menu.set_valign(Gtk.Align.CENTER)
            row.append(menu)
        if match.needs_review and match.entry:
            def confirm():
                match.confirm()
                if spin is not None:
                    match.quantity = int(spin.get_value())
                if self.on_correct:
                    self.on_correct(match)
                self._changed()
            row.append(ui.button("Confirm", confirm, kind="primary", small=True))
        reject = ui.icon_button("edit-delete-symbolic", lambda: (match.reject(), self._changed()),
                                "Reject this row", small=True)
        reject.set_valign(Gtk.Align.CENTER)
        row.append(reject)
        return row


# --------------------------------------------------------------------------------------------------
# Overlay seam
# --------------------------------------------------------------------------------------------------

class OverlaySeam:
    """Presents a compact summary in an above-game panel through ``core.overlay``."""

    def __init__(self, ctx, name: str):
        self.ctx, self.name = ctx, name
        self.panel = None

    def capability(self):
        from core import overlay
        try:
            return overlay.overlay_capability()
        except Exception as exc:                        # pragma: no cover - defensive
            return type("Cap", (), {"state": None, "detail": str(exc), "backend": ""})()

    def show(self, widget: Gtk.Widget, anchor_widget: Gtk.Widget) -> None:
        from core import overlay
        cap = self.capability()
        if getattr(cap, "backend", "") == "" and "no display" in str(getattr(cap, "detail", "")):
            ui.toast(anchor_widget, "No display for an overlay here", "error")
            return
        frame = ui.vbox(6, margin=10, css="mt-card raised")
        frame.append(widget)
        try:
            if self.panel is None:
                manager = getattr(self.ctx.app, "overlays", None)
                options = dict(default=overlay.Placement("top-left", dx=24, dy=140), click_through=False,
                               title=f"OpenExile - {self.name}")
                if manager is not None and hasattr(manager, "create"):
                    self.panel = manager.get(self.name) or manager.create(self.name, frame, **options)
                else:
                    self.panel = overlay.OverlayPanel(self.name, frame, app=self.ctx.app, **options)
                self.panel.set_child(frame)
            else:
                self.panel.set_child(frame)
            self.panel.show()
        except Exception as exc:
            ui.toast(anchor_widget, f"Overlay failed: {exc}", "error")
            return
        detail = getattr(cap, "detail", "")
        ui.toast(anchor_widget, f"Overlay shown · {detail}" if detail else "Overlay shown", "info")

    def hide(self) -> None:
        if self.panel is not None:
            self.panel.hide()


HOTKEY_COMMANDS = {"Ritual Loot": ("ritual.scan", "F5"), "Well of Souls": ("well.scan", "F8"),
                   "Revealed Mods": ("mods.scan", "F9")}
REFERENCE_FOLDERS = {"Rune Rewards": ("rune-rewards-overlay",), "Well of Souls": ("well-of-souls-overlay",),
                     "Revealed Mods": ("well-of-souls-overlay",),
                     "Ritual Loot": ("ritual-loot-overlay", "Ritual Debug")}


# --------------------------------------------------------------------------------------------------
# Base scan page
# --------------------------------------------------------------------------------------------------

class ScanPage(ui.Page):
    """Capture toolbar (live grab, load, paste, reference captures), preview, states, overlay, hotkey."""

    subtitle = ""
    empty_title = "No scan yet"
    empty_text = ""
    uses_prices = True

    def __init__(self, ctx, key):
        self.ctx, self.key = ctx, key
        self.token = ui.Token()
        self.frame: Optional[capture.Frame] = None
        self.analysis: Optional[dict] = None
        self.engine = None
        self.overlay = OverlaySeam(ctx, f"scans-{_slug(key)}")

        self.scan_button = ui.button("Scan game", self.scan_live, kind="primary", icon_name="camera-photo-symbolic",
                                     tooltip="Grab the game window and read the panel")
        load = ui.button("Load image…", self.load_dialog, icon_name="document-open-symbolic")
        paste = ui.button("Paste image", self.paste, icon_name="edit-paste-symbolic",
                          tooltip="Use a screenshot from the clipboard")
        refs = []
        for folder in REFERENCE_FOLDERS.get(key, ()):
            refs += reference_frames(folder)
        start = [self.scan_button, load, paste]
        if refs:
            self.ref_menu = ui.dropdown([("", "Reference capture…")] + refs, 0, self._load_reference, width=230)
            self.ref_menu.set_tooltip_text("Frames of the Windows build's tutorial videos (not live game data)")
            start.append(self.ref_menu)
        end = []
        command = HOTKEY_COMMANDS.get(key)
        if command:
            end.append(self._hotkey_widget(*command))
        self.overlay_button = ui.button("Show overlay", self.show_overlay, icon_name="view-paged-symbolic",
                                        tooltip="Show the result in an above-game panel")
        self.overlay_button.set_sensitive(False)
        end.append(self.overlay_button)
        super().__init__(subtitle=self.subtitle, toolbar=ui.Toolbar(*start, end=end))

        self.capture_pill = ui.status_pill("Checking screen capture…", "neutral")
        self.capture_hint = ui.caption("", wrap=True)
        status_row = ui.hbox(10)
        status_row.append(self.capture_pill)
        status_row.append(self.capture_hint)
        self.add(status_row)
        if self.uses_prices:
            self.price_banner = self.add(ui.StaleBanner("bundled", None, on_refresh=self.refresh_prices))
        self.build_body()
        ui.run_async(lambda: capture_manager(ctx).state(), self._capture_state, lambda e: self._capture_state(None))
        if self.uses_prices:
            ui.run_async(self._load_engine, self._engine_ready, self._engine_failed)

    # -- layout -----------------------------------------------------------------------------
    def build_body(self) -> None:
        main = ui.hbox(14)
        main.set_vexpand(True)
        left = ui.vbox(10)
        left.set_hexpand(False)
        self.preview = FramePreview(230)
        self.preview_info = ui.KeyValueGrid([("Source", "—"), ("Captured", "—"), ("Region", "—")])
        left.append(ui.Card(self.preview, self.preview_info, title="Capture", subtitle="Region read by OCR"))
        self.side_extra = ui.vbox(10)
        left.append(self.side_extra)
        side = ui.scrolled(left, min_height=200)
        side.set_hexpand(False)
        side.set_size_request(380, -1)
        main.append(side)
        self.results = ui.vbox(12)
        self.results.set_hexpand(True)
        self.states = ui.StateStack(ui.scrolled(self.results))
        self.states.set_hexpand(True)
        self.show_empty_state()
        main.append(self.states)
        self.add(main)

    def show_empty_state(self) -> None:
        actions = ui.hbox(8)
        actions.set_halign(Gtk.Align.CENTER)
        actions.append(ui.button("Enter manually", self.manual_entry, icon_name="document-edit-symbolic"))
        self.states.show_empty(self.empty_title, self.empty_text, icon_name="camera-photo-symbolic", action=actions)

    def _hotkey_widget(self, command: str, default: str) -> Gtk.Widget:
        box = ui.hbox(6)
        box.set_valign(Gtk.Align.CENTER)
        box.append(ui.keycap(default))
        hotkeys = getattr(self.ctx.app, "hotkeys", None)
        if hotkeys is not None and hasattr(hotkeys, "connect"):
            try:
                hotkeys.connect(command, lambda *_: GLib.idle_add(self._hotkey_scan))
                box.set_tooltip_text(f"Global shortcut “{command}” starts a live scan")
                return box
            except Exception:                           # shell API changed: fall through to the seam label
                pass
        box.append(ui.badge("not wired", "warning"))
        box.set_tooltip_text(f"{default} is bound by the shell's HotkeyManager (command “{command}”); this build "
                             "has not wired it yet, so use Scan game.")
        return box

    def _hotkey_scan(self) -> bool:
        self.scan_live()
        return False

    # -- capture state ----------------------------------------------------------------------
    def _capture_state(self, state) -> None:
        if state is None:
            self.capture_pill.set_status("Screen capture unavailable", "error")
            self.capture_hint.set_text("Load or paste a screenshot instead.")
            self.scan_button.set_sensitive(False)
            return
        if state.available:
            self.capture_pill.set_status(f"Live capture ready ({state.backend or 'screen'})", "success")
            self.capture_hint.set_text(state.detail or "")
            self.scan_button.set_sensitive(True)
        else:
            name = getattr(state.state, "name", str(state.state)).replace("_", " ").title()
            self.capture_pill.set_status(f"Live capture: {name}", "warning")
            self.capture_hint.set_text(" ".join(x for x in (state.detail, state.hint) if x))
            needs_consent = getattr(state.state, "name", "") in ("USER_ACTION_REQUIRED", "DENIED",
                                                                    "TEMPORARILY_UNAVAILABLE")
            self.scan_button.set_sensitive(needs_consent)
            if needs_consent:
                self.scan_button.set_label("Allow capture & scan")

    # -- prices -----------------------------------------------------------------------------
    def _load_engine(self):
        engine = economy_engine()
        return engine, engine.status()

    def _engine_ready(self, result) -> None:
        self.engine, status = result
        source, at = price_source(status)
        self.price_banner.set_state(source, at)
        self.on_prices()

    def _engine_failed(self, error) -> None:
        self.price_banner.update(f"Prices unavailable: {error}", kind="warning")

    def refresh_prices(self) -> None:
        if self.engine is None:
            return
        self.price_banner.set_busy(True)

        def done(report):
            self.price_banner.set_busy(False)
            source, at = price_source(self.engine.status())
            self.price_banner.set_state(source, at, error=None if report.ok else report.message)
            self.on_prices()
        self.engine.refresh_async(done, self.price_categories(), force=True, dispatch=GLib.idle_add)

    def price_categories(self):
        return None

    def on_prices(self) -> None:
        if self.analysis is not None:
            self.render()

    # -- sources ----------------------------------------------------------------------------
    def scan_live(self) -> None:
        manager = capture_manager(self.ctx)

        def grab():
            state = manager.state()
            if not state.available:
                state = manager.request_access()
                if not state.available:
                    raise capture.CaptureError(state.detail or "Screen capture is not available.", state.hint)
            return manager.grab_game()
        self.start(grab, "Capturing Path of Exile 2")

    def load_dialog(self) -> None:
        dialog = Gtk.FileDialog(title="Load a screenshot")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        images = Gtk.FileFilter()
        images.set_name("Images")
        for mime in ("image/png", "image/jpeg", "image/bmp", "image/webp"):
            images.add_mime_type(mime)
        filters.append(images)
        dialog.set_filters(filters)

        def chosen(dlg, result):
            try:
                file = dlg.open_finish(result)
            except GLib.Error:
                return                                  # cancelled
            if file is not None and file.get_path():
                self.load_path(file.get_path())
        dialog.open(self.get_root() if isinstance(self.get_root(), Gtk.Window) else None, None, chosen)

    def load_path(self, path: str, label: str = "Loading screenshot") -> None:
        self.start(lambda: capture.load_image(path), label)

    def _load_reference(self, path) -> None:
        if path:
            self.load_path(path, "Loading reference capture")

    def paste(self) -> None:
        self.start(lambda: capture.paste_image(), "Reading the clipboard image")

    def manual_entry(self) -> None:
        self.frame = None
        self.analysis = self.empty_analysis()
        self.preview.set_image(None)
        self.preview_info.set("Source", "Manual entry")
        self.render()
        self.states.show_content()

    # -- pipeline ---------------------------------------------------------------------------
    def start(self, producer: Callable[[], capture.Frame], label: str) -> None:
        if self.analysis is None:
            self.states.show_loading(f"{label}…", "Recognising text locally with tesseract")
        else:
            ui.toast(self, f"{label}…", "info", timeout=1.5)
        manager = capture_manager(self.ctx)

        def work():
            frame = producer()
            return frame, self.analyse(frame, manager)
        ui.run_async(work, self._done, self._failed, token=self.token.renew())

    def _done(self, result) -> None:
        self.frame, self.analysis = result
        frame = self.frame
        source = {"file": "Image file", "clipboard": "Clipboard image", "x11": "Live grab (X11)",
                  "portal-screencast": "Live grab (portal)", "portal-screenshot": "Live grab (portal)"}.get(
            frame.source, frame.source)
        if frame.meta.get("path") or getattr(frame, "meta", {}).get("file"):
            source += f" · {Path(frame.meta.get('path') or frame.meta.get('file')).name}"
        self.preview_info.set("Source", source)
        self.preview_info.set("Captured", f"{frame.width}×{frame.height} · {time.strftime('%H:%M:%S')}")
        origins = self.analysis.get("origins", {})
        if origins:
            text = ", ".join(sorted(set(origins.values())))
            self.preview_info.set("Region", {"default": "default (1080p reference)", "calibrated": "calibrated",
                                             "borrowed": "borrowed from another resolution"}.get(text, text))
        self.render()
        self.states.show_content()
        self.overlay_button.set_sensitive(True)

    def _failed(self, error) -> None:
        hint = getattr(error, "hint", "") or ""
        if isinstance(error, ocr.TesseractMissing):
            title, text = "OCR engine missing", "Install tesseract-ocr. Manual entry still works."
        elif isinstance(error, capture.CaptureError):
            title, text = "Capture failed", " ".join(x for x in (str(error), hint) if x)
        else:
            title, text = "Scan failed", str(error)
        if self.analysis is not None:
            ui.toast(self, f"{title}: {text}", "error", timeout=5)
            return
        self.states.show_error(title, text, on_retry=self.scan_live, retry_label="Try live scan again")

    # -- hooks ------------------------------------------------------------------------------
    def analyse(self, frame: capture.Frame, manager: capture.CaptureManager) -> dict:  # worker thread
        raise NotImplementedError

    def empty_analysis(self) -> dict:
        return {"result": ocr.MatchResult([]), "origins": {}}

    def render(self) -> None:
        raise NotImplementedError

    def overlay_summary(self) -> Gtk.Widget:
        return ui.label(self.key)

    def show_overlay(self) -> None:
        self.overlay.show(self.overlay_summary(), self)

    def region(self, frame, manager, name) -> tuple:
        rect, origin = manager.region_for(frame, name, REGIONS[name])
        return tuple(rect), origin

    def store(self, summary: str, rows: list) -> None:
        try:
            save_history(self.ctx.db, self.key, self.preview_info.get_widget("Source").get_text()
                         if self.preview_info.get_widget("Source") else "", summary, {"rows": rows})
        except Exception as exc:                        # storage problems never break a scan
            print("scans: history not saved:", exc)


def _value_cell(text: str, css: str = "mt-value") -> Gtk.Widget:
    label = ui.label(text, f"mt-numeric {css}", xalign=1.0)
    label.set_size_request(90, -1)
    return label


# --------------------------------------------------------------------------------------------------
# Rune Rewards (CFT-06)
# --------------------------------------------------------------------------------------------------

class RuneRewardsPage(ScanPage):
    subtitle = "Read the Runeshape Combinations list and price every reward"
    empty_text = ("Open the Runeshape Combinations panel in game, then press F6 or Scan game, or load / paste a "
                  "screenshot. Rewards are matched against the bundled item list and priced from the economy.")

    def scan_from_game(self):
        self.present_result = True
        self.scan_live()

    def _done(self, result):
        super()._done(result)
        if getattr(self, "present_result", False):
            self.present_result = False
            self.show_overlay()

    def show_overlay(self):
        matches = self.analysis["result"].confirmed if self.analysis else []
        rows = [m for m in matches if m.box]
        if not rows or self.frame is None:
            super().show_overlay()
            return
        # OCR uses frame pixels. GTK placement and row spacing use logical display coordinates.
        scale = self.frame.scale or 1.0
        left, _, width, _ = self.analysis["rect"]
        first_y = min(m.box[1] for m in rows)
        labels = Gtk.Fixed()
        for match in rows:
            label = ui.label(fmt_ex(value_ex(self.engine, match.entry, match.quantity)), "mt-gold mt-numeric")
            label.set_tooltip_text(match.entry)
            labels.put(label, 0, (match.box[1] - first_y) / scale)
        self.overlay.show(labels, self)
        if self.overlay.panel:
            origin_x, origin_y = self.frame.origin
            self.overlay.panel.move_to((origin_x + left + width) / scale,
                                       (origin_y + first_y) / scale - 10, save=False)

    def _failed(self, error):
        if getattr(self, "present_result", False):
            self.present_result = False
            self.ctx.open_tool("Rune Rewards")
        super()._failed(error)

    def build_body(self) -> None:
        super().build_body()
        self.summary = ui.KeyValueGrid([("Best reward", "—"), ("Confirmed total", "—"), ("Unpriced", "—")])
        self.side_extra.append(ui.Card(self.summary, title="Summary"))
        self.chart = ui.BarChart(horizontal=True, height=240, value_format=fmt_ex,
                                 empty_text="Confirm rewards to rank them")
        self.review = ReviewList(reward_dictionary, quantities=True, value_widget=self._value,
                                 on_change=self._changed, add_placeholder="Add a reward, e.g. 2x Exalted Orb")

    def price_categories(self):
        return ["currency", "runes", "essences", "omens", "soulcores"]

    def analyse(self, frame, manager):
        rect, origin = self.region(frame, manager, "rune_rewards.list")
        scan = ocr.scan(frame, reward_dictionary(), region=rect, psm=6,
                        policy=ocr.MatchPolicy(require_quantity=True))
        return {"result": scan.result, "rect": rect, "origins": {"list": origin},
                "crop": png_bytes(crop(frame.pixels, rect))}

    def _value(self, match):
        value = value_ex(self.engine, match.entry, match.quantity)
        return _value_cell(fmt_ex(value), "mt-value" if match.confirmed else "mt-dim")

    def render(self) -> None:
        a = self.analysis
        if a.get("crop"):
            rect = a["rect"]
            boxes = []
            for m in a["result"].matches:
                if m.box:
                    x, y, w, h = m.box
                    color = "green" if m.confirmed else "amber" if m.needs_review else "dim"
                    boxes.append(((x - rect[0], y - rect[1], w, h), color, ""))
            self.preview.set_image(a["crop"], boxes)
        if self.review.get_parent() is None:
            _clear(self.results)
            self.results.append(ui.Card(self.chart, title="Ranking", subtitle="Confirmed rewards by value (Exalted)"))
            self.results.append(self.review)
        self.review.set_result(a["result"])
        self._changed(store=bool(a.get("crop")))

    def _changed(self, store: bool = False) -> None:
        result = self.analysis["result"]
        items, unpriced = [], 0
        for m in result.confirmed:
            value = value_ex(self.engine, m.entry, m.quantity)
            if value is None:
                unpriced += 1
                continue
            items.append((f"{m.quantity or 1}× {m.entry}", float(value)))
        items.sort(key=lambda t: -t[1])
        self.chart.set_items(items[:10])
        total = sum(v for _, v in items)
        self.summary.set("Best reward", f"{items[0][0]} · {fmt_ex(items[0][1])}" if items else "—")
        self.summary.set("Confirmed total", fmt_ex(total) if items else "—")
        self.summary.set("Unpriced", str(unpriced) if result.confirmed else "—")
        if store and result.confirmed:
            self.store(f"{len(result.confirmed)} rewards, best {items[0][0] if items else '—'}",
                       [{"entry": m.entry, "quantity": m.quantity} for m in result.confirmed])

    def overlay_summary(self):
        box = ui.vbox(4)
        box.append(ui.label("Rune rewards", "mt-h3"))
        rows = []
        for m in self.analysis["result"].confirmed:
            rows.append((value_ex(self.engine, m.entry, m.quantity), m))
        rows.sort(key=lambda t: -(float(t[0]) if t[0] is not None else -1))
        for value, m in rows[:10]:
            line = ui.hbox(8)
            line.append(ui.label(f"{m.quantity or 1}× {m.entry}", hexpand=True))
            line.append(ui.label(fmt_ex(value), "mt-gold mt-numeric"))
            box.append(line)
        pending = len(self.analysis["result"].needs_review)
        if pending:
            box.append(ui.caption(f"{pending} row(s) need review in OpenExile"))
        if not rows and not pending:
            box.append(ui.caption("Nothing recognised"))
        return box


# --------------------------------------------------------------------------------------------------
# Revealed Mods (AUX-01)
# --------------------------------------------------------------------------------------------------

def _class_options() -> list:
    options = [("", "Any item class")]
    try:
        classes = gd.item_classes()
        seen = set()
        for cls_id, info in sorted(classes.items(), key=lambda kv: kv[1].get("category", kv[0])):
            bases = gd.bases(cls_id, tradeable_only=True)
            if not bases or cls_id in seen:
                continue
            seen.add(cls_id)
            options.append((cls_id, info.get("category") or cls_id))
    except Exception:
        pass
    return options


def _representative_base(cls_id: str):
    if not cls_id:
        return None
    try:
        bases = gd.bases(cls_id, tradeable_only=True)
    except Exception:
        return None
    return max(bases, key=lambda b: b.drop_level or 0) if bases else None


def tier_widget(info: RevealedInfo) -> Gtk.Widget:
    box = ui.hbox(4)
    kind = "accent" if info.tier == 1 else "info" if info.tier else "neutral"
    box.append(ui.badge(info.label, kind, tooltip=f"{info.tiers_total} tiers on this item" if info.tiers_total else None))
    if info.family:
        box.append(ui.badge(info.family, "warning"))
    for tag in info.tags[:3]:
        if tag != info.family:
            box.append(ui.badge(tag, "plain"))
    return box


class RevealedModsPage(ScanPage):
    subtitle = "Scan the three revealed desecrated modifiers and show their tiers"
    empty_text = ("At the Well of Souls, reveal the modifiers, then press F9 or Scan game. The choice bars are "
                  "matched against the bundled Abyssal modifier pool; tiers come from the game data.")
    uses_prices = False

    def build_body(self) -> None:
        super().build_body()
        self.base_class = ui.dropdown(_class_options(), 0, lambda _v: self._rerender(), searchable=True, width=220)
        form = ui.vbox(6)
        form.append(ui.form_row("Item class", self.base_class, "Narrows tiers to that class (optional)"))
        self.side_extra.append(ui.Card(form, title="Item"))
        self.review = ReviewList(lambda: mod_dictionary("all"), value_widget=self._tier_cell, on_change=self._rerender,
                                 add_placeholder="Type a modifier line, e.g. 10% increased Skill Speed",
                                 confirmed_title="Revealed modifiers")
        self.best = ui.Banner("", "info")

    def analyse(self, frame, manager):
        rect, origin = self.region(frame, manager, "well.choices")
        scan = ocr.scan(frame, mod_dictionary("all"), region=rect, psm=6, parse_quantity=False)
        return {"result": scan.result, "rect": rect, "origins": {"choices": origin},
                "crop": png_bytes(crop(frame.pixels, rect))}

    def base(self):
        return _representative_base(self.base_class.get_value())

    def info(self, match) -> RevealedInfo:
        return describe_revealed(match.entry or match.raw_text, match.values, self.base())

    def _tier_cell(self, match):
        return tier_widget(self.info(match)) if match.entry else ui.badge("—", "neutral")

    def render(self) -> None:
        a = self.analysis
        if a.get("crop"):
            self.preview.set_image(a["crop"])
        if self.review.get_parent() is None:
            _clear(self.results)
            self.results.append(self.best)
            self.results.append(self.review)
        self.review.set_result(a["result"])
        self._update_best()
        if a.get("crop") and a["result"].confirmed:
            self.store(f"{len(a['result'].confirmed)} revealed modifiers",
                       [{"entry": m.entry, "values": list(m.values)} for m in a["result"].confirmed])

    def _rerender(self) -> None:
        if self.analysis is not None:
            self.review.refresh()
            self._update_best()

    def _update_best(self) -> None:
        infos = [(self.info(m), m) for m in self.analysis["result"].confirmed]
        ranked = [t for t in infos if t[0].tier is not None]
        if ranked:
            info, _ = min(ranked, key=lambda t: t[0].tier)
            self.best.update(f"Best tier: {info.text} — {info.label}", kind="success")
        elif infos:
            self.best.update("No tier could be determined; pick the item class or correct the lines.", kind="warning")
        else:
            self.best.update("Nothing confirmed yet.", kind="info")

    def overlay_summary(self):
        box = ui.vbox(6)
        box.append(ui.label("Revealed modifiers", "mt-h3"))
        for m in self.analysis["result"].confirmed:
            info = self.info(m)
            row = ui.hbox(8)
            row.append(ui.badge(info.label, "accent" if info.tier == 1 else "info"))
            row.append(ui.label(info.text, wrap=True, hexpand=True))
            box.append(row)
        if not self.analysis["result"].confirmed:
            box.append(ui.caption("Nothing confirmed yet"))
        return box


# --------------------------------------------------------------------------------------------------
# Well of Souls (CFT-04)
# --------------------------------------------------------------------------------------------------

class WellOfSoulsPage(ScanPage):
    subtitle = "Analyse the item under the cursor and list the desecrated modifiers a bone can reveal"
    empty_text = ("Press F8 over the item in the Well of Souls (or Scan game), paste the item's Ctrl+C text, or "
                  "choose the class and item level by hand.")
    uses_prices = False

    def build_body(self) -> None:
        super().build_body()
        self.base_obj = None
        self.item_level = 81
        p = prefs()
        self.bone = p.get_str("well_bone") or "preserved"
        self.omen = ""
        self.selected_tags: set = set()
        self.pool: list = []

        item = ui.vbox(8)
        self.base_label = ui.label("No item", "mt-strong", wrap=True)
        item.append(self.base_label)
        self.class_menu = ui.dropdown(_class_options()[1:], 0, self._class_picked, searchable=True, width=220)
        self.ilvl = Gtk.SpinButton.new_with_range(1, 100, 1)
        self.ilvl.set_value(self.item_level)
        self.ilvl.connect("value-changed", lambda s: self._set_level(int(s.get_value())))
        item.append(ui.form_row("Item class", self.class_menu))
        item.append(ui.form_row("Item level", self.ilvl))
        item.append(ui.button("Item from clipboard text", self.paste_item_text, icon_name="edit-paste-symbolic",
                              tooltip="Ctrl+C the item in game, then click"))
        self.side_extra.append(ui.Card(item, title="Item"))

        self.choices = ReviewList(lambda: mod_dictionary("all"), value_widget=self._tier_cell,
                                  on_change=lambda: None, confirmed_title="Revealed choices",
                                  add_placeholder="Add a revealed line by hand")
        self.tooltip_mods = ReviewList(lambda: mod_dictionary("all"), on_change=lambda: None,
                                       confirmed_title="Modifiers on the item",
                                       add_placeholder="Add an item modifier by hand")

        self.bones = ui.SegmentedControl([(k, v[0]) for k, v in BONES.items()], list(BONES).index(self.bone),
                                         self._bone_picked)
        self.omens = ui.SegmentedControl([(k, label) for k, label, _ in OMENS], 0, self._omen_picked)
        self.bone_note = ui.caption("", wrap=True)
        self.tag_box = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=14,
                                   column_spacing=4, row_spacing=4)
        self.compact = Gtk.CheckButton(label="Compact list (best tier per modifier)",
                                       active=p.get_bool("well_compact"))
        self.compact.connect("toggled", lambda b: (prefs().set("well_compact", b.get_active()), self._fill_table()))
        self.search = ui.search_entry("Filter modifiers", lambda _t: self._fill_table(), width=240)
        self.table = ui.DataTable([
            ui.Column(lambda r: r.tier, "Tier", numeric=True, width=56, format=lambda v: f"T{v}" if v else "—"),
            ui.Column(lambda r: " ".join(r.tags), "Tags", render=self._tags_cell, width=230),
            ui.Column(lambda r: r.text, "Modifier", expand=True),
            ui.Column(lambda r: r.chance, "Chance", numeric=True, width=78,
                      format=lambda v: f"≈{v:.2f}%" if v is not None else "?",
                      tooltip=lambda r: "Uniform estimate: real spawn weights are not public"),
            ui.Column(lambda r: r.level, "iLvl", numeric=True, width=60, format=lambda v: f"ilv {v}"),
        ], sort=None, empty_text="No desecrated modifier matches the filters", min_height=320, compact=True)
        self.pool_count = ui.caption("")

    def _tags_cell(self, row) -> Gtk.Widget:
        box = ui.hbox(3)
        for tag in row.tags[:4]:
            kind = "info" if tag in ("Prefix", "Suffix") else "warning" if tag in FAMILIES.values() else "plain"
            box.append(ui.badge(tag, kind))
        return box

    def _tier_cell(self, match):
        info = describe_revealed(match.entry or match.raw_text, match.values, self.base_obj)
        return tier_widget(info) if match.entry else ui.badge("—", "neutral")

    def empty_analysis(self) -> dict:
        return {"result": ocr.MatchResult([]), "choices": ocr.MatchResult([]), "header": {}, "origins": {}}

    def analyse(self, frame, manager):
        t_rect, t_origin = self.region(frame, manager, "well.tooltip")
        c_rect, c_origin = self.region(frame, manager, "well.choices")
        tip = ocr.scan(frame, mod_dictionary("all"), region=t_rect, psm=6, parse_quantity=False)
        header = parse_tooltip_header([line.text for line in tip.ocr.lines])
        choices = ocr.scan(frame, mod_dictionary("all"), region=c_rect, psm=6, parse_quantity=False)
        x0, y0 = min(t_rect[0], c_rect[0]), min(t_rect[1], c_rect[1])
        x1 = max(t_rect[0] + t_rect[2], c_rect[0] + c_rect[2])
        y1 = max(t_rect[1] + t_rect[3], c_rect[1] + c_rect[3])
        union = (x0, y0, x1 - x0, y1 - y0)
        return {"result": tip.result, "choices": choices.result, "header": header, "rect": union,
                "t_rect": t_rect, "c_rect": c_rect, "origins": {"tooltip": t_origin, "choices": c_origin},
                "crop": png_bytes(crop(frame.pixels, union))}

    def render(self) -> None:
        a = self.analysis
        if a.get("crop"):
            ux, uy = a["rect"][0], a["rect"][1]
            boxes = [((a["t_rect"][0] - ux, a["t_rect"][1] - uy, a["t_rect"][2], a["t_rect"][3]), "gold", "tooltip"),
                     ((a["c_rect"][0] - ux, a["c_rect"][1] - uy, a["c_rect"][2], a["c_rect"][3]), "blue", "choices")]
            self.preview.set_image(a["crop"], boxes)
        header = a.get("header") or {}
        if header.get("base") is not None:
            self.set_base(header["base"], header.get("item_level"))
        elif header.get("item_level"):
            self._set_level(header["item_level"])
        if self.choices.get_parent() is None:
            _clear(self.results)
            controls = ui.vbox(8)
            controls.append(ui.form_row("Bone", self.bones))
            controls.append(ui.form_row("Optional omen filter", self.omens))
            controls.append(self.bone_note)
            controls.append(ui.label("Filter tags", "mt-kicker"))
            controls.append(self.tag_box)
            row = ui.hbox(12)
            row.append(self.search)
            row.append(self.compact)
            row.append(ui.spacer())
            row.append(self.pool_count)
            controls.append(row)
            self.results.append(ui.Card(controls, title="Available desecrated modifiers"))
            self.results.append(ui.Card(self.table, kind="flush"))
            self.results.append(self.choices)
            self.results.append(self.tooltip_mods)
        self.choices.set_result(a.get("choices") or ocr.MatchResult([]))
        self.tooltip_mods.set_result(a["result"])
        if self.base_obj is None:
            self._class_picked(self.class_menu.get_value(), quiet=True)
        self._recompute()
        if a.get("crop") and (a["choices"].confirmed or header.get("base")):
            self.store(f"{self.base_obj.name if self.base_obj else 'item'} ilvl {self.item_level}",
                       [{"entry": m.entry, "values": list(m.values)} for m in a["choices"].confirmed])

    # -- item ----------------------------------------------------------------------------------
    def set_base(self, base, item_level=None) -> None:
        self.base_obj = base
        if item_level:
            self.item_level = int(item_level)
            self.ilvl.set_value(self.item_level)
        cls = getattr(base, "cls", "")
        if cls:
            self.class_menu.set_value(cls)
        self.base_label.set_text(f"{base.name} · {gd.class_name(base.cls)} · item level {self.item_level}")
        self._recompute()

    def _class_picked(self, cls_id, quiet: bool = False) -> None:
        if self.base_obj is not None and getattr(self.base_obj, "cls", None) == cls_id:
            return
        base = _representative_base(cls_id)
        if base is not None:
            self.base_obj = base
            self.base_label.set_text(f"{gd.class_name(cls_id)} (representative base {base.name}) · "
                                     f"item level {self.item_level}")
            if not quiet:
                self._recompute()

    def _set_level(self, level: int) -> None:
        if level == self.item_level:
            return
        self.item_level = level
        if int(self.ilvl.get_value()) != level:
            self.ilvl.set_value(level)
        if self.base_obj is not None:
            self.base_label.set_text(self.base_label.get_text().rsplit("item level", 1)[0] + f"item level {level}")
        self._recompute()

    def paste_item_text(self) -> None:
        clipboard = self.get_display().get_clipboard()

        def got(cb, result):
            try:
                text = cb.read_text_finish(result)
            except GLib.Error as exc:
                ui.toast(self, f"Clipboard unreadable: {exc.message}", "error")
                return
            from core.item import try_parse_item
            item = try_parse_item(text or "")
            if item is None or not item.base_type:
                ui.toast(self, "The clipboard holds no item text. Hover the item in game and press Ctrl+C.",
                         "warning", timeout=5)
                return
            base = gd.find_base(item.base_type) or gd.resolve_base(item.base_type)
            if base is None:
                ui.toast(self, f"Unknown base “{item.base_type}”", "warning")
                return
            if self.analysis is None:
                self.analysis = self.empty_analysis()
                self.preview_info.set("Source", "Clipboard item text")
            lines = [m.text for m in item.explicits]
            self.analysis["result"] = ocr.match_lines(lines, mod_dictionary("all"))
            self.render()
            self.set_base(base, item.item_level)
            self.states.show_content()
            self.overlay_button.set_sensitive(True)
        clipboard.read_text_async(None, got)

    # -- pool -------------------------------------------------------------------------------
    def _bone_picked(self, bone) -> None:
        self.bone = bone
        prefs().set("well_bone", bone)
        self._recompute()

    def _omen_picked(self, omen) -> None:
        self.omen = omen
        self._recompute()

    def _recompute(self) -> None:
        if self.analysis is None or self.base_obj is None:
            return
        note = BONES[self.bone][1]
        family = next((f for k, _, f in OMENS if k == self.omen), "")
        note += (f" Omen selected: only {family} modifiers are shown." if self.omen else
                 " No Omen selected: exclusive modifiers from Amanamu, Ulaman and Kurgal are all shown.")
        self.bone_note.set_text(note)
        try:
            self.pool = desecrated_pool(self.base_obj, self.item_level, self.bone, self.omen)
        except (LookupError, ValueError) as exc:
            self.pool = []
            self.bone_note.set_text(f"Cannot list modifiers for this base: {exc}")
        tags = sorted({t for r in self.pool for t in r.tags},
                      key=lambda t: (t not in ("Prefix", "Suffix"), t not in FAMILIES.values(), t))
        self.selected_tags &= set(tags)
        _clear(self.tag_box)
        for tag in tags:
            toggle = Gtk.ToggleButton(label=tag, active=tag in self.selected_tags)
            toggle.add_css_class("small")
            toggle.connect("toggled", self._tag_toggled, tag)
            self.tag_box.append(toggle)
        clear = ui.button("Clear", self._clear_tags, kind="flat", small=True)
        self.tag_box.append(clear)
        self._fill_table()
        self.choices.refresh()

    def _tag_toggled(self, button, tag) -> None:
        (self.selected_tags.add if button.get_active() else self.selected_tags.discard)(tag)
        self._fill_table()

    def _clear_tags(self) -> None:
        self.selected_tags.clear()
        self._recompute()

    def _fill_table(self) -> None:
        rows = filter_pool(self.pool, self.selected_tags, compact=self.compact.get_active(),
                           query=self.search.get_text() if hasattr(self.search, "get_text") else "")
        self.table.set_rows(rows)
        mode = "compact list" if self.compact.get_active() else "full list"
        tags = " + ".join(sorted(self.selected_tags)) or "no tag filter"
        self.pool_count.set_text(f"Showing {len(rows)} / {len(self.pool)} · {mode} · {tags}")

    def overlay_summary(self):
        box = ui.vbox(6)
        title = self.base_obj.name if self.base_obj else "Well of Souls"
        box.append(ui.label(f"{title} · ilvl {self.item_level} · {BONES[self.bone][0]}", "mt-h3"))
        for m in (self.analysis.get("choices") or ocr.MatchResult([])).confirmed:
            info = describe_revealed(m.entry, m.values, self.base_obj)
            row = ui.hbox(8)
            row.append(ui.badge(info.label, "accent" if info.tier == 1 else "info"))
            row.append(ui.label(info.text, wrap=True, hexpand=True))
            if info.family:
                row.append(ui.badge(info.family, "warning"))
            box.append(row)
        best = sorted(filter_pool(self.pool, self.selected_tags, compact=True), key=lambda r: (r.tier or 99))[:8]
        if best:
            box.append(ui.label("Top tiers available", "mt-kicker"))
            for r in best:
                box.append(ui.label(f"T{r.tier or '?'}  {r.text}", "mt-caption", wrap=True))
        return box


# --------------------------------------------------------------------------------------------------
# Ritual Loot (CFT-07)
# --------------------------------------------------------------------------------------------------

UNITS = (("exalted", "Exalted Orb"), ("divine", "Divine Orb"), ("chaos", "Chaos Orb"))


@lru_cache(maxsize=1)
def ritual_name_dictionary() -> ocr.Dictionary:
    names = [i.name for i in gd.items() if i.name] + [u.name for u in gd.uniques() if getattr(u, "name", None)]
    names += [b.name for b in gd.bases(tradeable_only=True)]
    return ocr.Dictionary("ritual-rewards", _version(), names, source="core.gamedata items, uniques, bases")


class RitualLootPage(ScanPage):
    subtitle = "Identify and value the rewards in the Ritual Favours window"
    empty_text = ("Open the Ritual Favours window, then press F5 or Scan game. Rewards are found in the grid and "
                  "named from icons you have taught once; values come from the economy.")

    def build_body(self) -> None:
        super().build_body()
        self.library = IconLibrary(Path(self.ctx.data_dir) / "scans" / "ritual-icons")
        p = prefs()
        self.unit = p.get_str("ritual_unit") or "exalted"
        self.threshold = p.get_float("ritual_threshold") or 50.0
        self.header_info = ui.KeyValueGrid([("Tribute", "—"), ("Rituals remaining", "—"), ("Rewards", "—"),
                                            ("Confirmed value", "—"), ("Above threshold", "—")])
        self.side_extra.append(ui.Card(self.header_info, title="Favours"))
        thr = ui.slider_row("Highlight threshold", 1, 1000, self.threshold, self._threshold_changed,
                            fmt=lambda v: f"{v:.0f} {dict(UNITS)[self.unit]}",
                            hint="Rewards below this value stay listed, but their grid cells are not highlighted.")
        unit = ui.dropdown_row("Currency", list(UNITS), self.unit, self._unit_changed)
        lib = ui.vbox(6)
        self.library_note = ui.caption("", wrap=True)
        lib.append(self.library_note)
        lib.append(ui.button("Forget a taught icon…", self._forget_dialog, kind="flat", small=True))
        self.side_extra.append(ui.Card(thr, unit, title="Highlight", subtitle="Equivalent range 1–1000"))
        self.side_extra.append(ui.Card(lib, title="Icon library"))
        self._library_text()
        self.grid_view = FramePreview(360)
        self.grid_view.empty_text = "Reward grid appears here"
        self.review = ReviewList(ritual_name_dictionary, value_widget=self._value, on_change=self._changed,
                                 add_placeholder="Add a reward by name (deferred items, missed cells)",
                                 extra_widget=self._size_widget, on_correct=self._taught,
                                 confirmed_title="Rewards")

    def price_categories(self):
        return "all"

    def _library_text(self) -> None:
        n = len(self.library)
        text = (f"{n} taught icon{'s' if n != 1 else ''}. " if n else "No icons taught yet. ")
        text += ("Name an unmatched reward once and later scans recognise it. The Windows build ships a reward "
                 "icon cache; no redistributable icon set exists for Linux.")
        if self.library.load_error:
            text += f" ({self.library.load_error})"
        self.library_note.set_text(text)

    def empty_analysis(self) -> dict:
        return {"result": ocr.MatchResult([]), "items": [], "header": {}, "origins": {}, "grid": None}

    def analyse(self, frame, manager):
        h_rect, h_origin = self.region(frame, manager, "ritual.header")
        g_rect, g_origin = self.region(frame, manager, "ritual.grid")
        header = {"tribute": None, "remaining": None}
        header_error = None
        try:
            scan = ocr.scan(frame, RITUAL_HEADER, region=h_rect, psm=6)
            header = parse_tribute(scan.result)
            if header["tribute"] is None:
                header = parse_tribute(ocr.scan(frame, RITUAL_HEADER, region=h_rect, psm=7).result) | \
                    {k: v for k, v in header.items() if v is not None}
        except ocr.OcrError as exc:                     # header is optional: the grid still works
            header_error = str(exc)
        grid = np.ascontiguousarray(crop(frame.pixels, g_rect))
        items = segment_rewards(grid, self.library.templates())
        return {"result": ocr.MatchResult([i.match for i in items]), "items": items, "header": header,
                "header_error": header_error, "grid": grid, "rect": g_rect,
                "origins": {"header": h_origin, "grid": g_origin}, "crop": png_bytes(grid)}

    def _item_for(self, match) -> Optional[GridItem]:
        return next((i for i in self.analysis.get("items", ()) if i.match is match), None)

    def _size_widget(self, match):
        item = self._item_for(match)
        if item is None or match.status is ocr.MatchStatus.ACCEPTED:
            return None
        box = ui.hbox(2)
        box.set_valign(Gtk.Align.CENTER)
        for attr, limit in (("w", RITUAL_COLS), ("h", RITUAL_ROWS)):
            spin = Gtk.SpinButton.new_with_range(1, limit, 1)
            spin.set_value(getattr(item, attr))
            spin.set_tooltip_text("Reward width in cells" if attr == "w" else "Reward height in cells")

            def changed(s, a=attr, it=item):
                setattr(it, a, int(s.get_value()))
                self._draw_grid()
            spin.connect("value-changed", changed)
            box.append(spin)
            if attr == "w":
                box.append(ui.label("×", "mt-dim"))
        return box

    def _taught(self, match) -> None:
        item = self._item_for(match)
        grid = self.analysis.get("grid")
        if item is None or grid is None or not match.entry:
            return
        cell = grid.shape[1] / RITUAL_COLS
        x, y, w, h = item.rect(cell)
        try:
            self.library.teach(match.entry, grid[y:y + h, x:x + w], item.w, item.h)
            ui.toast(self, f"Taught icon “{match.entry}” ({item.w}×{item.h})", "success")
        except (OSError, ValueError) as exc:
            ui.toast(self, f"Icon not saved: {exc}", "error")
        self._library_text()

    def rematch(self) -> None:
        grid = self.analysis.get("grid") if self.analysis else None
        if grid is None:
            return
        manual = [m for m in self.analysis["result"].matches if self._item_for(m) is None]
        items = segment_rewards(grid, self.library.templates())
        self.analysis["items"] = items
        self.analysis["result"] = ocr.MatchResult([i.match for i in items] + manual)
        self.render()

    def _forget_dialog(self) -> None:
        names = self.library.names()
        if not names:
            ui.toast(self, "The icon library is empty", "info")
            return
        pop = Gtk.Popover()
        box = ui.vbox(2, margin=6)
        for name in names:
            box.append(ui.button(name, lambda n=name: (pop.popdown(), self.library.forget(n), self._library_text(),
                                                        ui.toast(self, f"Forgot “{n}”", "info")),
                                 kind="flat", small=True))
        pop.set_child(ui.scrolled(box, max_height=300))
        pop.set_parent(self.library_note)
        pop.popup()

    def threshold_ex(self) -> Optional[Decimal]:
        if self.unit == "exalted":
            return Decimal(str(self.threshold))
        if self.engine is None:
            return None
        try:
            return self.engine.convert(self.threshold, self.unit, "exalted")
        except Exception:
            return None

    def _threshold_changed(self, value) -> None:
        self.threshold = float(value)
        prefs().set("ritual_threshold", self.threshold)
        if self.analysis is not None:
            self._changed()

    def _unit_changed(self, unit) -> None:
        self.unit = unit
        prefs().set("ritual_unit", unit)
        if self.analysis is not None:
            self._changed()

    def _value(self, match):
        value = value_ex(self.engine, match.entry, match.quantity)
        thr = self.threshold_ex()
        css = "mt-dim" if not match.confirmed else ("mt-gold" if value is not None and thr is not None and value >= thr
                                                    else "mt-value")
        return _value_cell(fmt_ex(value), css)

    def render(self) -> None:
        a = self.analysis
        if a.get("crop"):
            self.preview.set_image(a["crop"])
            self.grid_view.set_image(a["crop"])
        if self.review.get_parent() is None:
            _clear(self.results)
            tools = ui.hbox(8)
            tools.append(ui.caption("Gold boxes: confirmed rewards above the threshold · amber: needs review",
                                    hexpand=True))
            tools.append(ui.button("Re-match grid", self.rematch, icon_name="view-refresh-symbolic", small=True,
                                   tooltip="Run icon matching again with the icons taught so far"))
            self.results.append(ui.Card(self.grid_view, tools, title="Reward grid"))
            self.results.append(self.review)
        header = a.get("header") or {}
        self.header_info.set("Tribute", f"{header['tribute']:,}" if header.get("tribute") is not None else
                             ("not read" if a.get("crop") else "—"))
        self.header_info.set("Rituals remaining", str(header["remaining"]) if header.get("remaining") is not None
                             else "—")
        self.review.set_result(a["result"])
        self._changed(store=bool(a.get("crop")))

    def _draw_grid(self) -> None:
        a = self.analysis
        grid = a.get("grid")
        if grid is None:
            self.grid_view.set_boxes(())
            return
        cell = grid.shape[1] / RITUAL_COLS
        thr = self.threshold_ex()
        boxes = []
        for item in a.get("items", ()):
            m = item.match
            if m.status is ocr.MatchStatus.REJECTED:
                continue
            value = value_ex(self.engine, m.entry, 1) if m.confirmed else None
            if m.needs_review:
                color, text = "amber", "?"
            elif value is not None and thr is not None and value >= thr:
                color, text = "gold", fmt_ex(value)
            else:
                color, text = "dim", ""
            boxes.append((item.rect(cell), color, text))
        self.grid_view.set_boxes(boxes)

    def _changed(self, store: bool = False) -> None:
        result = self.analysis["result"]
        thr = self.threshold_ex()
        values = [(m, value_ex(self.engine, m.entry, m.quantity)) for m in result.confirmed]
        known = [v for _, v in values if v is not None]
        above = [m for m, v in values if v is not None and thr is not None and v >= thr]
        self.header_info.set("Rewards", f"{len(result.confirmed)} confirmed · {len(result.needs_review)} to review")
        self.header_info.set("Confirmed value", fmt_ex(sum(known)) if known else "—")
        self.header_info.set("Above threshold", str(len(above)) if result.confirmed else "—")
        self._draw_grid()
        if store and result.confirmed:
            self.store(f"{len(result.confirmed)} rewards, {fmt_ex(sum(known)) if known else 'unpriced'}",
                       [{"entry": m.entry} for m in result.confirmed])

    def overlay_summary(self):
        box = ui.vbox(4)
        header = self.analysis.get("header") or {}
        title = "Ritual rewards" + (f" · {header['tribute']:,} tribute" if header.get("tribute") else "")
        box.append(ui.label(title, "mt-h3"))
        thr = self.threshold_ex()
        rows = sorted(((value_ex(self.engine, m.entry, 1), m) for m in self.analysis["result"].confirmed),
                      key=lambda t: -(float(t[0]) if t[0] is not None else -1))
        for value, m in rows[:12]:
            line = ui.hbox(8)
            hot = value is not None and thr is not None and value >= thr
            line.append(ui.label(m.entry, "mt-gold" if hot else None, hexpand=True))
            line.append(ui.label(fmt_ex(value), "mt-numeric"))
            box.append(line)
        if not rows:
            box.append(ui.caption("No confirmed rewards"))
        return box


# --------------------------------------------------------------------------------------------------
# Instilling (CFT-03)
# --------------------------------------------------------------------------------------------------

class InstillingPage(ui.Page):
    PAGE = 30

    def __init__(self, ctx, key):
        self.ctx = ctx
        self.token = ui.Token()
        self.engine = None
        self.prices: dict = {}
        p = prefs()
        self.bench = p.get_bool("instill_bench")
        self.limit = self.PAGE
        self.ladder = emotion_ladder()
        self.words = [e.emotion for e in self.ladder]
        self.stock = load_stock(ctx.db)
        self.anoints = list(gd.anoints())

        refresh = ui.button("Refresh prices", self.refresh_prices, icon_name="view-refresh-symbolic")
        super().__init__(subtitle="Notables an amulet can be instilled with, the liquid emotions they need and "
                                  "what they cost", toolbar=ui.Toolbar(end=[refresh]))
        self.price_banner = self.add(ui.StaleBanner("bundled", None, on_refresh=self.refresh_prices))
        self.states = ui.StateStack()
        self.add(self.states)
        self.price_banner.update("Loading emotion prices…", kind="info")
        self.content = ui.vbox(14)
        self.states.set_content(ui.scrolled(self.content))
        self._build_content()
        self._after_prices(None)                 # recipes and availability work before prices arrive
        ui.run_async(self._load_prices, self._prices_loaded, self._prices_failed, token=self.token.renew())

    # -- layout ---------------------------------------------------------------------------------
    def _build_content(self) -> None:
        grid = Gtk.Grid(column_spacing=12, row_spacing=10, column_homogeneous=True)
        self.price_labels: dict = {}
        self.spins: dict = {}
        for index, emotion in enumerate(self.ladder):
            tile = ui.hbox(8, css="mt-well")
            tile.append(_dot(EMOTION_TINT.get(emotion.emotion, "#888888"), 14))
            body = ui.vbox(2)
            body.set_hexpand(True)
            body.append(ui.label(emotion.name, "mt-strong", ellipsize=True, tooltip=emotion.description))
            line = ui.hbox(6)
            spin = Gtk.SpinButton.new_with_range(0, 9999, 1)
            spin.set_value(self.stock.get(emotion.emotion, 0))
            spin.connect("value-changed", self._stock_changed, emotion.emotion)
            self.spins[emotion.emotion] = spin
            line.append(spin)
            price = ui.label("—", "mt-caption mt-numeric")
            self.price_labels[emotion.emotion] = price
            line.append(price)
            body.append(line)
            tile.append(body)
            grid.attach(tile, index % 3, index // 3, 1, 1)
        bench = Gtk.CheckButton(label="Use reforging bench (3 → 1)", active=self.bench)
        bench.set_tooltip_text("Three of one emotion can be reforged into one of the next tier: lower tiers count "
                               "toward availability and cap the cost of higher ones")
        bench.connect("toggled", self._bench_toggled)
        clear = ui.button("Clear quantities", self._clear_stock, kind="flat", small=True)
        action = ui.hbox(8)
        action.append(bench)
        action.append(clear)
        self.stock_note = ui.caption("Quantities are saved locally. Tracked stash quantities need a stash import "
                                     "(Stash Overlay); until then type what you hold.", wrap=True)
        self.content.append(ui.Card(grid, self.stock_note, title="Liquid emotions", action=action))

        # reverse lookup
        options = [("", "—")] + [(w, w) for w in self.words]
        self.rev_menus = [ui.dropdown(options, 0, lambda _v: self._reverse(), width=150) for _ in range(3)]
        self.any_order = Gtk.CheckButton(label="Any order")
        self.any_order.connect("toggled", lambda *_: self._reverse())
        rev_row = ui.hbox(8)
        for i, menu in enumerate(self.rev_menus):
            if i:
                rev_row.append(ui.label("→", "mt-dim"))
            rev_row.append(menu)
        rev_row.append(self.any_order)
        self.rev_result = ui.vbox(2)
        self.content.append(ui.Card(rev_row, self.rev_result, title="Reverse lookup",
                                    subtitle="Which notable do three emotions instil? Order matters in game."))
        self._reverse()

        # recipes
        p = prefs()
        self.search = ui.search_entry("Search notables or stats, e.g. skill speed", lambda _t: self._reset_list(),
                                      width=300)
        self.only_available = Gtk.CheckButton(label="Show only available", active=p.get_bool("instill_available"))
        self.only_available.connect("toggled", lambda b: (prefs().set("instill_available", b.get_active()),
                                                          self._reset_list()))
        self.sort = ui.dropdown(list(SORTS), p.get_str("instill_sort") or "price", self._sort_changed, width=170)
        self.order = ui.dropdown([("desc", "Descending ↓"), ("asc", "Ascending ↑")],
                                 "desc" if p.get_bool("instill_desc") else "asc", self._order_changed, width=150)
        bar = ui.hbox(10)
        bar.append(self.search)
        bar.append(ui.spacer())
        bar.append(self.only_available)
        bar.append(self.sort)
        bar.append(self.order)
        self.recipe_list = ui.vbox(0)
        self.more = ui.button("Show more", self._show_more, kind="flat")
        self.footer = ui.caption("", wrap=True)
        recipes = ui.Card(bar, self.recipe_list, self.more, title="Recipes")
        self.content.append(recipes)
        self.content.append(self.footer)

    # -- prices ---------------------------------------------------------------------------------
    def _load_prices(self):
        engine = economy_engine()
        prices = {e.emotion: value_ex(engine, e.name, 1) for e in self.ladder}
        return engine, prices, engine.status()

    def _prices_loaded(self, result) -> None:
        self.engine, self.prices, status = result
        source, at = price_source(status)
        self.price_banner.set_state(source, at)
        self._after_prices(status)

    def _prices_failed(self, error) -> None:
        self.prices = {}
        self.price_banner.update(f"Prices unavailable ({error}); recipes and availability still work.",
                                 kind="warning")
        self._after_prices(None)

    def _after_prices(self, status) -> None:
        self.status = status
        unit = effective_prices(self.words, self.prices, self.bench)
        for word, label in self.price_labels.items():
            raw = self.prices.get(word)
            eff = unit.get(word)
            text = fmt_ex(eff)
            if eff is not None and raw is not None and eff < raw:
                text += " (bench)"
            label.set_text(text)
        self._recompute()
        self.states.show_content()

    def refresh_prices(self) -> None:
        if self.engine is None:
            ui.run_async(self._load_prices, self._prices_loaded, self._prices_failed, token=self.token.renew())
            return
        self.price_banner.set_busy(True)

        def done(report):
            self.price_banner.set_busy(False)
            ui.run_async(self._load_prices, lambda r: (self._prices_loaded(r), None if report.ok else
                                                        self.price_banner.set_state(*price_source(r[2]),
                                                                                    error=report.message)),
                         self._prices_failed, token=self.token.renew())
        self.engine.refresh_async(done, ["delirium"], force=True, dispatch=GLib.idle_add)

    # -- state changes --------------------------------------------------------------------------
    def _stock_changed(self, spin, word) -> None:
        self.stock[word] = int(spin.get_value())
        try:
            save_stock(self.ctx.db, word, self.stock[word])
        except Exception as exc:
            ui.toast(self, f"Quantity not saved: {exc}", "error")
        self._recompute()

    def _clear_stock(self) -> None:
        for spin in self.spins.values():
            spin.set_value(0)

    def _bench_toggled(self, button) -> None:
        self.bench = button.get_active()
        prefs().set("instill_bench", self.bench)
        self._after_prices(getattr(self, "status", None))

    def _sort_changed(self, value) -> None:
        prefs().set("instill_sort", value)
        self._reset_list()

    def _order_changed(self, value) -> None:
        prefs().set("instill_desc", value == "desc")
        self._reset_list()

    def _reset_list(self) -> None:
        self.limit = self.PAGE
        self._render_list()

    def _show_more(self) -> None:
        self.limit += self.PAGE
        self._render_list()

    def _recompute(self) -> None:
        self.rows = recipe_rows(self.anoints, self.prices, self.stock, self.bench, self.ladder)
        self._render_list()

    def _render_list(self) -> None:
        if not hasattr(self, "rows"):
            return
        rows = filter_recipes(self.rows, self.search.get_text(), only_available=self.only_available.get_active(),
                              sort=self.sort.get_value() or "price", descending=self.order.get_value() != "asc")
        _clear(self.recipe_list)
        if not rows:
            text = ("No recipe is available with the quantities entered." if self.only_available.get_active()
                    else "No notable matches the search.")
            self.recipe_list.append(ui.empty_view("No recipes", text))
        for row in rows[:self.limit]:
            self.recipe_list.append(self._recipe_row(row))
        self.more.set_visible(len(rows) > self.limit)
        self.more.set_label(f"Show more ({len(rows) - self.limit} left)")
        priced = sum(1 for w in self.words if self.prices.get(w) is not None)
        league = getattr(self.engine, "league", None) or "—"
        data_age = gd.revision().label()
        available = sum(1 for r in self.rows if r.available)
        self.footer.set_text(f"{len(self.rows)} recipes · {available} available now · showing {min(len(rows), self.limit)}"
                             f" of {len(rows)} · prices {priced}/{len(self.words)} ({league}) · {data_age}")

    def _recipe_row(self, row: RecipeRow) -> Gtk.Widget:
        outer = ui.hbox(12, css="mt-scan-recipe")
        ui.set_margins(outer, 8, 4)
        left = ui.vbox(2)
        left.set_hexpand(True)
        left.append(ui.label(row.name, "mt-h3 mt-gold"))
        for stat in row.stats:
            left.append(ui.label(stat, "rarity-magic", wrap=True))
        if row.missing:
            left.append(ui.label("Missing: " + row.missing_text, "mt-down mt-caption", wrap=True))
        outer.append(left)
        right = ui.vbox(4)
        right.set_halign(Gtk.Align.END)
        chips = ui.hbox(4)
        chips.set_halign(Gtk.Align.END)
        for word in row.recipe:
            chip = ui.hbox(4, css="mt-well")
            chip.append(_dot(EMOTION_TINT.get(word, "#888888"), 10))
            chip.append(ui.label(word, "mt-caption"))
            chips.append(chip)
        right.append(chips)
        right.append(ui.label(f"Total: {fmt_ex(row.total)}", "mt-strong mt-numeric", xalign=1.0))
        if row.available:
            right.append(ui.label("Available with current liquids", "mt-up mt-caption", xalign=1.0))
        else:
            cost = f" · {fmt_ex(row.missing_cost)} to complete" if row.missing_cost is not None else ""
            right.append(ui.label("Not currently available" + cost, "mt-dim mt-caption", xalign=1.0))
        outer.append(right)
        frame = ui.vbox(0)
        frame.append(outer)
        frame.append(ui.separator())
        return frame

    def _reverse(self) -> None:
        _clear(self.rev_result)
        chosen = [m.get_value() for m in self.rev_menus]
        if not all(chosen):
            self.rev_result.append(ui.caption("Pick three emotions."))
            return
        anoint = reverse_lookup(chosen, self.any_order.get_active())
        if anoint is None:
            self.rev_result.append(ui.label("No notable uses this combination"
                                            + ("" if self.any_order.get_active() else " in this order"), "mt-down"))
            return
        self.rev_result.append(ui.label(anoint.name, "mt-h3 mt-gold"))
        for stat in anoint.stats:
            self.rev_result.append(ui.label(stat, "rarity-magic", wrap=True))
        if tuple(anoint.recipe) != tuple(chosen):
            self.rev_result.append(ui.caption("Game order: " + " → ".join(anoint.recipe)))
