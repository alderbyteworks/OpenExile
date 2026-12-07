"""Progression and reference content (PRG-01, AUX-09, AUX-12, UI-08).

Destinations served here:

* **Campaign Overlay** - act / area checklist with route notes and quest rewards, follows the current area
  from the game log (``core.gamelog``), per-profile progress with resume, and a compact pinned overlay with
  a drag handle (``core.overlay.OverlayPanel``).
* **Guide Library**, **Alt Leveling**, **Farming**, **Gamble**, **Gear**, **Stronghold** - one reader over the
  versioned local Markdown guides in ``data/guides``: table of contents, full-text search, anchors,
  back / forward, favourite links, offline status.
* **1.0 Copium** - the 1.0 release index with a countdown and user-added entries.
* **MultiTool Tips** - live shortcut bindings from ``core.commands``, workflows and an interactive tour.

The top half of this module is GTK-free (parsing, search, history, route matching, progress storage) and
is covered by ``tests/test_guides.py``.  The GTK pages below only wire those pieces to ``core.ui``.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

KEYS = ("Campaign Overlay", "Alt Leveling", "Farming", "Gamble", "Gear", "Stronghold", "Guide Library",
        "1.0 Copium", "MultiTool Tips")

ROOT = Path(__file__).resolve().parent.parent
GUIDES_DIR = ROOT / "data" / "guides"
TOOL = "guides"

#: Which guide each reader destination opens on.
GUIDE_FOR_KEY = {
    "Guide Library": "beginners",
    "Alt Leveling": "alt-leveling",
    "Farming": "farming",
    "Gamble": "gamble",
    "Gear": "gear",
    "Stronghold": "strongholds",
}

CATEGORY_ORDER = ("Getting started", "Campaign", "Endgame", "Mechanics")


# ==========================================================================================================
# Markdown guides (GTK-free)
# ==========================================================================================================

def slugify(text: str) -> str:
    """Anchor id for a heading: lower-case words joined by '-' (``"Tablets and stacking"`` -> ``tablets-and-stacking``)."""
    text = re.sub(r"[*_`~\[\]()]", "", text or "").casefold()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-") or "section"


def parse_front_matter(text: str) -> tuple[dict, str]:
    """Split ``---`` front matter (simple ``key: value`` lines) from the Markdown body."""
    text = (text or "").lstrip("﻿")
    meta: dict = {}
    if text.startswith("---"):
        lines = text.splitlines()
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                for line in lines[1:index]:
                    if ":" in line:
                        key, value = line.split(":", 1)
                        meta[key.strip().lower()] = value.strip()
                return meta, "\n".join(lines[index + 1:]).strip("\n")
    return meta, text


@dataclass(frozen=True)
class Block:
    """One renderable piece of a guide body."""
    kind: str                       # "heading" | "text" | "table" | "placeholder"
    text: str = ""                  # heading title / markdown chunk / placeholder name
    level: int = 0                  # heading level (2 or 3)
    anchor: str = ""                # heading anchor
    rows: tuple = ()                # table rows (tuples of cell text); first row is the header


_TABLE_SEP = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$")
_PLACEHOLDER = re.compile(r"^\{\{\s*([a-z_]+)\s*\}\}$")


def _table_cells(line: str) -> tuple:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return tuple(cell.strip() for cell in line.split("|"))


def parse_blocks(body: str) -> list[Block]:
    """Split a body into headings (``##`` / ``###``; ``#`` is treated as ``##``), Markdown text chunks,
    pipe tables and ``{{placeholder}}`` lines.  Anchors are unique within the body."""
    blocks: list[Block] = []
    seen: dict[str, int] = {}
    chunk: list[str] = []
    lines = (body or "").splitlines()

    def flush() -> None:
        text = "\n".join(chunk).strip("\n")
        chunk.clear()
        if text.strip():
            blocks.append(Block("text", text))

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        heading = re.match(r"^(#{1,3})\s+(.+?)\s*#*\s*$", stripped)
        if heading:
            flush()
            title = heading.group(2)
            base = slugify(title)
            count = seen.get(base, 0)
            seen[base] = count + 1
            anchor = base if count == 0 else f"{base}-{count + 1}"
            blocks.append(Block("heading", title, max(2, len(heading.group(1))), anchor))
            i += 1
            continue
        placeholder = _PLACEHOLDER.match(stripped)
        if placeholder:
            flush()
            blocks.append(Block("placeholder", placeholder.group(1)))
            i += 1
            continue
        if stripped.startswith(">"):
            flush()
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(lines[i])
                i += 1
            blocks.append(Block("text", "\n".join(quote)))
            continue
        if stripped.startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1].strip()):
            flush()
            rows = [_table_cells(stripped)]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_table_cells(lines[i]))
                i += 1
            blocks.append(Block("table", rows=tuple(rows)))
            continue
        chunk.append(line)
        i += 1
    flush()
    return blocks


def plain_text(markdown: str) -> str:
    """Markdown without markup, for search and snippets."""
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", markdown or "")
    text = re.sub(r"[*_`~>#|]", "", text)
    text = re.sub(r"^\s*[-*]\s+", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True)
class Section:
    anchor: str
    title: str
    level: int
    text: str                       # plain text of the section body (for search)


@dataclass(frozen=True)
class Guide:
    slug: str
    title: str
    category: str
    order: int
    patch: str
    updated: str
    summary: str
    body: str
    path: Optional[Path] = None
    blocks: tuple = ()
    sections: tuple = ()            # Section, in order; "" anchor = the introduction
    sources: tuple = ()             # (text, url) parsed from the "Sources" section

    @property
    def updated_date(self) -> Optional[_dt.date]:
        try:
            return _dt.date.fromisoformat(self.updated)
        except (TypeError, ValueError):
            return None

    def has_anchor(self, anchor: str) -> bool:
        return not anchor or any(section.anchor == anchor for section in self.sections)

    def section_title(self, anchor: str) -> str:
        for section in self.sections:
            if section.anchor == anchor:
                return section.title
        return ""


def parse_guide(text: str, slug: str, path: Optional[Path] = None) -> Guide:
    meta, body = parse_front_matter(text)
    blocks = parse_blocks(body)
    sections: list[Section] = []
    current_anchor, current_title, current_level, parts = "", "Introduction", 1, []
    sources: list[tuple[str, str]] = []
    in_sources = False
    for block in blocks:
        if block.kind == "heading":
            sections.append(Section(current_anchor, current_title, current_level, plain_text("\n".join(parts))))
            current_anchor, current_title, current_level, parts = block.anchor, block.text, block.level, []
            in_sources = block.text.strip().casefold() == "sources"
        elif block.kind == "text":
            parts.append(block.text)
            if in_sources:
                for line in block.text.splitlines():
                    link = re.search(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", line)
                    item = re.sub(r"^\s*[-*]\s+", "", line).strip()
                    if link:
                        sources.append((link.group(1), link.group(2)))
                    elif item:
                        sources.append((item, ""))
        elif block.kind == "table":
            parts.append(" ".join(" ".join(row) for row in block.rows))
    sections.append(Section(current_anchor, current_title, current_level, plain_text("\n".join(parts))))
    if sections and not sections[0].text and sections[0].anchor == "":
        sections = sections[1:] if len(sections) > 1 else sections
    try:
        order = int(meta.get("order", "999"))
    except ValueError:
        order = 999
    return Guide(slug=slug, title=meta.get("title") or slug.replace("-", " ").title(),
                 category=meta.get("category") or "Guides", order=order, patch=meta.get("patch", ""),
                 updated=meta.get("updated", ""), summary=meta.get("summary", ""), body=body, path=path,
                 blocks=tuple(blocks), sections=tuple(sections), sources=tuple(sources))


def category_rank(category: str) -> int:
    return CATEGORY_ORDER.index(category) if category in CATEGORY_ORDER else len(CATEGORY_ORDER)


@dataclass
class Library:
    guides: list
    errors: list = field(default_factory=list)
    manifest: dict = field(default_factory=dict)

    def get(self, slug: str) -> Optional[Guide]:
        for guide in self.guides:
            if guide.slug == slug:
                return guide
        return None

    def by_category(self) -> list[tuple[str, list]]:
        groups: dict[str, list] = {}
        for guide in self.guides:
            groups.setdefault(guide.category, []).append(guide)
        return sorted(groups.items(), key=lambda item: (category_rank(item[0]), item[0]))

    @property
    def written(self) -> str:
        return str(self.manifest.get("written") or "")

    @property
    def revision(self) -> str:
        return str(self.manifest.get("revision") or "")

    @property
    def patch(self) -> str:
        return str(self.manifest.get("game_patch") or "")


def load_library(directory: Path = GUIDES_DIR) -> Library:
    """Every ``*.md`` guide in ``directory`` (sorted by category then order) plus ``manifest.json``.
    Unreadable files are listed in ``errors`` and skipped; a missing directory gives an empty library."""
    guides, errors, manifest = [], [], {}
    directory = Path(directory)
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        errors.append("manifest.json is missing")
    except (OSError, ValueError) as exc:
        errors.append(f"manifest.json: {exc}")
    for path in sorted(directory.glob("*.md")) if directory.is_dir() else ():
        try:
            guides.append(parse_guide(path.read_text(encoding="utf-8"), path.stem, path))
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{path.name}: {exc}")
    guides.sort(key=lambda g: (category_rank(g.category), g.order, g.title))
    return Library(guides, errors, manifest if isinstance(manifest, dict) else {})


@dataclass(frozen=True)
class SearchHit:
    slug: str
    anchor: str
    guide_title: str
    section_title: str
    snippet: str
    score: float


def _snippet(text: str, terms: Sequence[str], width: int = 150) -> str:
    low = text.casefold()
    position = min((low.find(term) for term in terms if low.find(term) >= 0), default=0)
    start = max(0, position - width // 3)
    snippet = text[start:start + width].strip()
    return ("…" if start else "") + snippet + ("…" if start + width < len(text) else "")


def search_guides(library: Library | Iterable[Guide], query: str, limit: int = 40) -> list[SearchHit]:
    """Rank sections by how many query words they contain (all words must match somewhere in the guide).
    Title hits weigh most, then section titles, then body text."""
    terms = [t for t in re.split(r"\s+", (query or "").casefold().strip()) if t]
    if not terms:
        return []
    guides = library.guides if isinstance(library, Library) else list(library)
    hits: list[SearchHit] = []
    for guide in guides:
        whole = f"{guide.title} {guide.summary} {guide.category} " + " ".join(
            f"{s.title} {s.text}" for s in guide.sections)
        if not all(term in whole.casefold() for term in terms):
            continue
        title_low = guide.title.casefold()
        for section in guide.sections:
            text_low, head_low = section.text.casefold(), section.title.casefold()
            score = 0.0
            for term in terms:
                score += 6 if term in title_low else 0
                score += 4 if term in head_low else 0
                score += min(text_low.count(term), 5)
            if score <= 0:
                continue
            hits.append(SearchHit(guide.slug, section.anchor, guide.title, section.title,
                                  _snippet(section.text, terms), score))
    hits.sort(key=lambda h: (-h.score, h.guide_title, h.section_title))
    return hits[:limit]


def parse_link(uri: str) -> Optional[tuple]:
    """``poe2mt:guide/<slug>#<anchor>`` -> ("guide", slug, anchor); ``poe2mt:tool/<Key>`` -> ("tool", key);
    ``#anchor`` -> ("anchor", anchor); anything else -> None (the browser handles http links)."""
    if not uri:
        return None
    if uri.startswith("#"):
        return ("anchor", uri[1:])
    if not uri.lower().startswith("poe2mt:"):
        return None
    rest = uri[len("poe2mt:"):].lstrip("/")
    try:
        from urllib.parse import unquote
        rest = unquote(rest)
    except Exception:
        pass
    if rest.startswith("guide/"):
        target = rest[len("guide/"):]
        slug, _, anchor = target.partition("#")
        return ("guide", slug.strip(), anchor.strip())
    if rest.startswith("tool/"):
        return ("tool", rest[len("tool/"):].strip())
    return None


def guide_link(slug: str, anchor: str = "") -> str:
    return f"poe2mt:guide/{slug}" + (f"#{anchor}" if anchor else "")


@dataclass(frozen=True)
class Location:
    slug: str
    anchor: str = ""


class History:
    """Browser-style back / forward over :class:`Location` values."""

    def __init__(self, limit: int = 100):
        self.limit = limit
        self._back: list = []
        self._forward: list = []
        self.current: Optional[Location] = None

    def visit(self, location: Location) -> None:
        if location == self.current:
            return
        if self.current is not None:
            self._back.append(self.current)
            del self._back[:-self.limit]
        self.current = location
        self._forward.clear()

    @property
    def can_back(self) -> bool:
        return bool(self._back)

    @property
    def can_forward(self) -> bool:
        return bool(self._forward)

    def back(self) -> Optional[Location]:
        if not self._back:
            return None
        self._forward.append(self.current)
        self.current = self._back.pop()
        return self.current

    def forward(self) -> Optional[Location]:
        if not self._forward:
            return None
        self._back.append(self.current)
        self.current = self._forward.pop()
        return self.current


class Favourites:
    """Favourite guide links stored in the shared ``kv`` table (namespace ``guides``)."""

    KEY = "favourites"

    def __init__(self, kv: Any):
        self.kv = kv

    def items(self) -> list[dict]:
        try:
            value = self.kv.get(self.KEY, []) if self.kv is not None else []
        except Exception:
            value = []
        return [v for v in value if isinstance(v, dict) and v.get("slug")] if isinstance(value, list) else []

    def contains(self, slug: str, anchor: str = "") -> bool:
        return any(f["slug"] == slug and f.get("anchor", "") == anchor for f in self.items())

    def toggle(self, slug: str, anchor: str, title: str) -> bool:
        """Add or remove; returns True when the link is now a favourite."""
        items = self.items()
        kept = [f for f in items if not (f["slug"] == slug and f.get("anchor", "") == anchor)]
        added = len(kept) == len(items)
        if added:
            kept.append({"slug": slug, "anchor": anchor, "title": title, "added": time.time()})
        if self.kv is not None:
            self.kv.set(self.KEY, kept)
        return added


def quest_reward_rows(rewards: Iterable[Any]) -> list[tuple]:
    """(Act label, area, source, area level, reward text) rows from ``core.gamedata.quest_rewards()``."""
    rows = []
    for reward in rewards:
        text = getattr(reward, "reward", "") or ""
        options = tuple(getattr(reward, "options", ()) or ())
        if not text and options:
            text = "Choice: " + " / ".join(option.replace("\n", ", ") for option in options)
        rows.append((getattr(reward, "label", ""), getattr(reward, "area", ""), getattr(reward, "source", ""),
                     getattr(reward, "area_level", None), text))
    return rows


# ==========================================================================================================
# Campaign route (GTK-free)
# ==========================================================================================================

STEP_KINDS = {
    "route": ("Route", "neutral", "go-next-symbolic"),
    "waypoint": ("Waypoint", "info", "mark-location-symbolic"),
    "boss": ("Boss", "error", "dialog-warning-symbolic"),
    "optional": ("Optional", "success", "starred-symbolic"),
    "quest": ("Quest", "accent", "emblem-documents-symbolic"),
    "town": ("Town", "neutral", "go-home-symbolic"),
    "trial": ("Trial", "warning", "emblem-important-symbolic"),
}


@dataclass(frozen=True)
class Step:
    id: str
    kind: str
    text: str
    reward: str = ""
    hint: str = ""


@dataclass(frozen=True)
class Area:
    id: str
    name: str
    act_id: str
    act_title: str
    level: Optional[int]
    steps: tuple
    area_ids: tuple = ()
    town: bool = False
    index: int = 0                  # position in the whole route


@dataclass(frozen=True)
class Act:
    id: str
    title: str
    subtitle: str
    levels: str
    areas: tuple


def normalise_area_name(name: str) -> str:
    name = re.sub(r"[’`]", "'", (name or "").casefold()).strip()
    name = re.sub(r"^the\s+", "", name)
    return re.sub(r"\s+", " ", name)


@dataclass
class Route:
    acts: list
    revision: str = ""
    patch: str = ""
    updated: str = ""
    note: str = ""
    sources: list = field(default_factory=list)

    @property
    def areas(self) -> list:
        return [area for act in self.acts for area in act.areas]

    def area(self, area_id: str) -> Optional[Area]:
        for area in self.areas:
            if area.id == area_id:
                return area
        return None

    def act(self, act_id: str) -> Optional[Act]:
        for act in self.acts:
            if act.id == act_id:
                return act
        return None

    def step(self, step_id: str) -> Optional[Step]:
        area = self.area(step_id.split(":", 1)[0])
        if area:
            for step in area.steps:
                if step.id == step_id:
                    return step
        return None

    def neighbour(self, area_id: str, delta: int) -> Optional[Area]:
        areas = self.areas
        for index, area in enumerate(areas):
            if area.id == area_id:
                target = index + delta
                return areas[target] if 0 <= target < len(areas) else None
        return areas[0] if areas else None

    def match(self, name: str = "", area_id: str = "", current: Optional[str] = None) -> Optional[Area]:
        """The route area the game just entered.  ``area_id`` (internal id from the log) wins over the
        display name.  Names that occur twice (Kingsmarch in Act 4 and the Epilogue) resolve to the first
        occurrence at or after ``current`` - the area the player was on - so progress moves forward."""
        candidates: list[Area] = []
        if area_id:
            wanted = {area_id.casefold(), area_id.casefold().removeprefix("c_")}
            candidates = [a for a in self.areas if any(i.casefold() in wanted for i in a.area_ids)]
        if not candidates and name:
            key = normalise_area_name(name)
            candidates = [a for a in self.areas if normalise_area_name(a.name) == key]
        if not candidates:
            return None
        if len(candidates) == 1 or current is None:
            return candidates[0]
        here = self.area(current)
        start = here.index if here else 0
        later = [a for a in candidates if a.index >= start]
        return later[0] if later else candidates[-1]


def load_route(path: Path = GUIDES_DIR / "campaign.json") -> Route:
    """Parse the campaign route.  Step ids are ``<area id>:<n>`` (1-based) and stay stable within a route
    revision.  Raises ``OSError`` / ``ValueError`` for a missing or malformed file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("acts"), list):
        raise ValueError("campaign.json: 'acts' list missing")
    acts, index = [], 0
    for raw_act in data["acts"]:
        act_id, act_title = str(raw_act.get("id")), str(raw_act.get("title") or raw_act.get("id"))
        areas = []
        for raw in raw_act.get("areas", []):
            area_id = str(raw["id"])
            steps = tuple(Step(f"{area_id}:{n}", str(s.get("kind", "route")), str(s.get("text", "")),
                               str(s.get("reward", "")), str(s.get("hint", "")))
                          for n, s in enumerate(raw.get("steps", []), 1))
            level = raw.get("level")
            areas.append(Area(area_id, str(raw["name"]), act_id, act_title,
                              int(level) if isinstance(level, (int, float)) else None, steps,
                              tuple(str(i) for i in raw.get("area_ids", [])), bool(raw.get("town")), index))
            index += 1
        acts.append(Act(act_id, act_title, str(raw_act.get("subtitle", "")), str(raw_act.get("levels", "")),
                        tuple(areas)))
    return Route(acts, str(data.get("route_revision", "")), str(data.get("patch", "")),
                 str(data.get("updated", "")), str(data.get("note", "")), list(data.get("sources", [])))


def _migration_v1(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS guides_campaign_steps(
                      profile TEXT NOT NULL, step_id TEXT NOT NULL, route TEXT NOT NULL DEFAULT '',
                      done_at REAL NOT NULL, PRIMARY KEY(profile, step_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS guides_copium_user(
                      id INTEGER PRIMARY KEY, date TEXT, title TEXT NOT NULL, url TEXT, stamp TEXT,
                      note TEXT, created REAL NOT NULL)""")


def migrations():
    from core import storage
    return [storage.Migration(1, _migration_v1, "campaign progress and copium entries")]


class CampaignProgress:
    """Ticked steps per profile in ``guides_campaign_steps`` plus an undo stack for this session."""

    def __init__(self, db, profile: str = "Default", route_revision: str = ""):
        self.db = db
        self.profile = profile or "Default"
        self.route_revision = route_revision
        self._undo: list[str] = []

    def done(self) -> set:
        rows = self.db.execute("SELECT step_id FROM guides_campaign_steps WHERE profile=?", (self.profile,))
        return {row[0] for row in rows}

    def is_done(self, step_id: str) -> bool:
        row = self.db.execute("SELECT 1 FROM guides_campaign_steps WHERE profile=? AND step_id=?",
                              (self.profile, step_id)).fetchone()
        return row is not None

    def set_done(self, step_id: str, done: bool = True, *, record: bool = True) -> None:
        with self.db:
            if done:
                self.db.execute("INSERT OR REPLACE INTO guides_campaign_steps(profile, step_id, route, done_at) "
                                "VALUES(?,?,?,?)", (self.profile, step_id, self.route_revision, time.time()))
            else:
                self.db.execute("DELETE FROM guides_campaign_steps WHERE profile=? AND step_id=?",
                                (self.profile, step_id))
        if record and done:
            self._undo.append(step_id)
        elif not done and step_id in self._undo:
            self._undo.remove(step_id)

    def complete_next(self, area: Area) -> Optional[Step]:
        """Tick the first open step of ``area``; returns it, or None when the area is finished."""
        done = self.done()
        for step in area.steps:
            if step.id not in done:
                self.set_done(step.id, True)
                return step
        return None

    def undo(self) -> Optional[str]:
        """Untick the most recently ticked step (this session first, else the newest stored one)."""
        step_id = self._undo.pop() if self._undo else None
        if step_id is None:
            row = self.db.execute("SELECT step_id FROM guides_campaign_steps WHERE profile=? "
                                  "ORDER BY done_at DESC LIMIT 1", (self.profile,)).fetchone()
            step_id = row[0] if row else None
        if step_id:
            self.set_done(step_id, False, record=False)
        return step_id

    def reset(self) -> int:
        with self.db:
            cursor = self.db.execute("DELETE FROM guides_campaign_steps WHERE profile=?", (self.profile,))
        self._undo.clear()
        return cursor.rowcount

    def profiles(self) -> list[str]:
        rows = self.db.execute("SELECT DISTINCT profile FROM guides_campaign_steps ORDER BY profile")
        return [row[0] for row in rows]

    @staticmethod
    def counts(area_or_act: Any, done: set) -> tuple[int, int]:
        steps = area_or_act.steps if isinstance(area_or_act, Area) else [s for a in area_or_act.areas for s in a.steps]
        return sum(1 for s in steps if s.id in done), len(steps)

    @staticmethod
    def first_open_area(route: Route, done: set) -> Optional[Area]:
        for area in route.areas:
            if any(step.id not in done for step in area.steps):
                return area
        return route.areas[-1] if route.areas else None


def keyboard_hint(labels: dict) -> str:
    """Footer line for the compact overlay, from live binding labels."""
    parts = []
    for command_id, text in (("campaign.complete", "Complete step"), ("campaign.undo", "Undo"),
                             ("campaign.overlay", "Toggle overlay")):
        key = labels.get(command_id) or "Unbound"
        parts.append(f"{key} {text}")
    return "  ·  ".join(parts)


class AreaFollower:
    """Turns ``core.gamelog`` events into "the player is now in <area>" decisions (GTK-free).

    ``feed(events)`` returns the matched :class:`Area` for the newest area change in ``events`` (or None).
    The display name may arrive one event after the area id (``AreaNameResolved``)."""

    def __init__(self, route: Route):
        self.route = route
        self.current: Optional[str] = None
        self.last_name = ""
        self.last_id = ""

    def feed(self, events: Iterable[Any]) -> Optional[Area]:
        matched = None
        for event in events:
            kind = getattr(event, "kind", "")
            if kind == "area_entered":
                self.last_id = getattr(event, "area_id", "") or ""
                self.last_name = getattr(event, "name", "") or ""
            elif kind == "area_name":
                self.last_name = getattr(event, "name", "") or self.last_name
            elif kind in ("client_started", "log_reset"):
                continue
            else:
                continue
            area = self.route.match(self.last_name, self.last_id, self.current)
            if area is not None:
                self.current = area.id
                matched = area
        return matched


def resolve_log_path(settings_value: str = "", env: Optional[dict] = None) -> tuple[Optional[Path], str]:
    """Where Client.txt is: explicit setting, ``$POE2MT_CLIENT_LOG``, then game discovery (blocking - call
    from a worker).  Returns (path or None, human-readable source / reason)."""
    env = os.environ if env is None else env
    for value, source in ((settings_value, "chosen file"), (env.get("POE2MT_CLIENT_LOG", ""), "$POE2MT_CLIENT_LOG")):
        if value:
            path = Path(value).expanduser()
            return (path, source) if path.exists() else (None, f"{source} not found: {path}")
    try:
        from core import platform as plat
        report = plat.discover(config=plat.load_config())
        inst = report.best()
        if inst is not None and inst.log_path:
            return Path(inst.log_path), f"{inst.label or 'game install'}"
        if inst is not None:
            return None, "Path of Exile 2 is installed but has no logs/Client.txt yet: start the game once."
    except Exception as exc:                       # discovery never should, but the page must survive it
        return None, f"Game discovery failed: {exc}"
    return None, "Path of Exile 2 was not found on this computer."


# ==========================================================================================================
# 1.0 Copium and tips (GTK-free)
# ==========================================================================================================

def load_json(name: str, directory: Path = GUIDES_DIR) -> dict:
    data = json.loads((Path(directory) / name).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{name}: expected an object")
    return data


def countdown(release: str, today: Optional[_dt.date] = None) -> tuple[Optional[int], str]:
    """(days left, sentence) until an ISO release date; negative days mean it is out."""
    try:
        day = _dt.date.fromisoformat(release)
    except (TypeError, ValueError):
        return None, "Release date unknown"
    today = today or _dt.date.today()
    days = (day - today).days
    if days > 1:
        return days, f"{days} days to go"
    if days == 1:
        return days, "Tomorrow"
    if days == 0:
        return days, "Release day"
    return days, f"Released {-days} day{'s' if days != -1 else ''} ago"


def filter_entries(entries: Iterable[dict], category: str = "All", query: str = "") -> list[dict]:
    terms = [t for t in (query or "").casefold().split() if t]
    out = []
    for entry in entries:
        if category not in ("", "All") and entry.get("category") != category:
            continue
        haystack = " ".join(str(entry.get(k, "")) for k in ("title", "summary", "category", "note")).casefold()
        if all(term in haystack for term in terms):
            out.append(entry)
    return sorted(out, key=lambda e: str(e.get("date", "")), reverse=True)


def expand_step(step: str, labels: dict) -> list[tuple[str, str]]:
    """Split a workflow step into ("text", ...) and ("key", label) parts; ``{command.id}`` becomes the live
    binding label (or "Unbound")."""
    parts: list[tuple[str, str]] = []
    position = 0
    for m in re.finditer(r"\{([a-z][a-z0-9_.]*)\}", step):
        if m.start() > position:
            parts.append(("text", step[position:m.start()]))
        parts.append(("key", labels.get(m.group(1)) or "Unbound"))
        position = m.end()
    if position < len(step):
        parts.append(("text", step[position:]))
    return [(k, v.strip()) for k, v in parts if v.strip()]


CAMPAIGN_COMMANDS = (
    ("campaign.complete", "Campaign: complete step", "Ctrl+grave", "Tick the next open step of the current area."),
    ("campaign.undo", "Campaign: undo step", "Ctrl+Q", "Untick the step you ticked last."),
    ("campaign.overlay", "Campaign: toggle overlay", "F2", "Show or hide the pinned campaign overlay."),
)


def ensure_commands(reg) -> list[str]:
    """Register the Campaign Overlay commands once; returns the ids that were added."""
    from core.commands import Command, SCOPE_GLOBAL
    added = []
    for command_id, title, default, description in CAMPAIGN_COMMANDS:
        if command_id in reg:
            continue
        try:
            reg.register(Command(command_id, title, default, SCOPE_GLOBAL, description,
                                 destination=None, category="Campaign"))
        except ValueError:
            reg.register(Command(command_id, title, None, SCOPE_GLOBAL, description, category="Campaign"))
        added.append(command_id)
    return added


def binding_labels(reg) -> dict:
    labels = {}
    for command in reg.commands():
        try:
            labels[command.id] = reg.label(command.id)
        except Exception:
            labels[command.id] = "Unbound"
    return labels


# ==========================================================================================================
# GTK pages
# ==========================================================================================================

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango  # noqa: E402

from core import storage, ui  # noqa: E402

try:                                     # Graphene is only needed to scroll to anchors
    gi.require_version("Graphene", "1.0")
    from gi.repository import Graphene  # noqa: E402
except (ImportError, ValueError):        # pragma: no cover
    Graphene = None


def build(ctx, key):
    try:
        storage.migrate(ctx.db, TOOL, migrations())
    except storage.MigrationError as exc:
        return ui.error_view("Guide storage is unavailable", str(exc))
    kv = storage.KV(ctx.db, TOOL)
    if key == "Campaign Overlay":
        return CampaignPage(ctx, kv)
    if key == "1.0 Copium":
        return CopiumPage(ctx)
    if key == "MultiTool Tips":
        return TipsPage(ctx, kv)
    return GuideReader(ctx, kv, GUIDE_FOR_KEY.get(key, "beginners"), key)


def _open_tool(ctx, key: str) -> None:
    try:
        ctx.open_tool(key)
    except Exception as exc:              # navigation must never take the page down
        print(f"guides: cannot open {key}: {exc}")


# ----------------------------------------------------------------------------------------------------------
# Guide reader
# ----------------------------------------------------------------------------------------------------------

class GuideReader(ui.Page):
    """Library sidebar, article with anchors and TOC, search, back / forward and favourites."""

    def __init__(self, ctx, kv, slug: str, key: str):
        self.ctx, self.kv, self.key = ctx, kv, key
        self.history = History()
        self.favourites = Favourites(kv)
        self.library = Library([])
        self.guide: Optional[Guide] = None
        self.anchor_widgets: dict[str, Gtk.Widget] = {}
        self.token = ui.Token()

        self.back_button = ui.icon_button("go-previous-symbolic", self.go_back, "Back")
        self.forward_button = ui.icon_button("go-next-symbolic", self.go_forward, "Forward")
        self.search = ui.search_entry("Search all guides", self.on_search, width=260)
        self.fav_button = ui.button("Favourite", self.toggle_favourite, icon_name="non-starred-symbolic",
                                    tooltip="Add this page or section to your favourite links")
        self.copy_button = ui.CopyButton(self.current_link, "Copy link", tooltip="Copy an in-app link to this section")
        super().__init__(toolbar=ui.Toolbar(self.back_button, self.forward_button, self.search,
                                            end=[self.fav_button, self.copy_button]))
        self.status = self.add(ui.StaleBanner("bundled", None, fresh=30 * 86400, stale=120 * 86400))

        self.nav = ui.NavList(on_select=self.on_nav)
        self.article = ui.vbox(10, css="mt-guide-article")
        ui.set_margins(self.article, 4, 18, 24, 4)
        self.article_scroll = ui.scrolled(ui.Clamp(self.article, max_width=820))
        self.toc = ui.vbox(2)
        self.meta = ui.vbox(6)
        toc_card = ui.Card(self.toc, title="On this page", kind="raised")
        toc_card.add(ui.separator())
        toc_card.add(self.meta)
        toc_side = ui.scrolled(toc_card, hexpand=False)
        toc_side.set_size_request(230, -1)
        reading = ui.hbox(14)
        reading.append(self.article_scroll)
        reading.append(toc_side)
        self.article_scroll.set_hexpand(True)

        self.results = Gtk.ListBox()
        self.results.add_css_class("mt-list")
        self.results.set_selection_mode(Gtk.SelectionMode.NONE)
        self.results.connect("row-activated", self.on_result)
        self.results_box = ui.vbox(8)
        self.results_title = ui.heading("", 3)
        self.results_box.append(self.results_title)
        self.results_box.append(ui.scrolled(self.results))

        self.main = Gtk.Stack()
        self.main.add_named(reading, "article")
        self.main.add_named(self.results_box, "results")
        self.states = ui.StateStack(self.main)
        self.add(ui.TwoPane(self.nav, self.states, side_width=250))
        self.states.show_loading("Opening the guide library…")
        self.initial = Location(slug, "")
        ui.run_async(lambda: load_library(GUIDES_DIR), self.loaded, self.failed, token=self.token)
        self._update_nav_buttons()

    # -- loading
    def loaded(self, library: Library) -> None:
        self.library = library
        written = library.written or None
        detail = f"Revision {library.revision} · patch {library.patch} · stored on this computer, works offline"
        self.status.set_state("bundled", written)
        self.status.update(detail=detail)
        if not library.guides:
            self.states.show_error("No guides found", f"Nothing was readable in {GUIDES_DIR}.",
                                   on_retry=self.retry, detail="\n".join(library.errors) or None)
            return
        if library.errors:
            ui.toast(self, f"{len(library.errors)} guide file(s) could not be read", "warning")
        self.rebuild_nav()
        start = self.initial if library.get(self.initial.slug) else Location(library.guides[0].slug)
        last = None
        try:
            last = self.kv.get(f"last.{self.key}")
        except Exception:
            pass
        if isinstance(last, dict) and library.get(str(last.get("slug"))) and self.key == "Guide Library":
            start = Location(str(last["slug"]), str(last.get("anchor", "")))
        self.navigate(start)
        self.states.show_content()

    def failed(self, error: Exception) -> None:
        self.states.show_error("Could not open the guide library", str(error), on_retry=self.retry)

    def retry(self) -> None:
        self.states.show_loading("Opening the guide library…")
        ui.run_async(lambda: load_library(GUIDES_DIR), self.loaded, self.failed, token=self.token.renew())

    def rebuild_nav(self) -> None:
        selected = self.guide.slug if self.guide else None
        self.nav.clear_items()
        favourites = self.favourites.items()
        if favourites:
            self.nav.add_section("Favourites")
            for index, fav in enumerate(favourites):
                guide = self.library.get(fav["slug"])
                if guide is None:
                    continue
                self.nav.add_item(("fav", index), fav.get("title") or guide.title, None,
                                  icon_name="starred-symbolic", tooltip=guide_link(fav["slug"], fav.get("anchor", "")))
        for category, guides in self.library.by_category():
            self.nav.add_section(category)
            for guide in guides:
                self.nav.add_item(guide.slug, guide.title, None, tooltip=guide.summary or None)
        if selected:
            self.nav.select(selected)

    # -- navigation
    def navigate(self, location: Location, *, record: bool = True) -> None:
        guide = self.library.get(location.slug)
        if guide is None:
            ui.toast(self, f"No guide called “{location.slug}”", "warning")
            return
        if record:
            self.history.visit(location)
        if self.guide is None or guide.slug != self.guide.slug:
            self.render(guide)
        self.main.set_visible_child_name("article")
        self.nav.select(guide.slug)
        self._update_nav_buttons()
        self._update_fav_button()
        try:
            self.kv.set(f"last.{self.key}", {"slug": location.slug, "anchor": location.anchor})
        except Exception:
            pass
        GLib.timeout_add(60, self.scroll_to, location.anchor)

    def go_back(self) -> None:
        location = self.history.back()
        if location:
            self.navigate(location, record=False)

    def go_forward(self) -> None:
        location = self.history.forward()
        if location:
            self.navigate(location, record=False)

    def on_nav(self, key) -> None:
        if isinstance(key, tuple) and key[0] == "fav":
            items = self.favourites.items()
            if key[1] < len(items):
                fav = items[key[1]]
                self.navigate(Location(fav["slug"], fav.get("anchor", "")))
            return
        self.search.set_text("")
        self.navigate(Location(key))

    def on_link(self, uri: str) -> bool:
        link = parse_link(uri)
        if link is None:
            return False
        if link[0] == "anchor" and self.guide:
            self.navigate(Location(self.guide.slug, link[1]))
        elif link[0] == "guide":
            self.navigate(Location(link[1], link[2]))
        elif link[0] == "tool":
            _open_tool(self.ctx, link[1])
        return True

    def current_link(self) -> str:
        location = self.history.current
        return guide_link(location.slug, location.anchor) if location else ""

    def scroll_to(self, anchor: str) -> bool:
        adjustment = self.article_scroll.get_vadjustment()
        widget = self.anchor_widgets.get(anchor) if anchor else None
        if widget is None or Graphene is None:
            adjustment.set_value(0)
            return False
        ok, point = widget.compute_point(self.article, Graphene.Point().init(0, 0))
        if ok:
            adjustment.set_value(max(0.0, point.y - 6))
        return False

    def _update_nav_buttons(self) -> None:
        self.back_button.set_sensitive(self.history.can_back)
        self.forward_button.set_sensitive(self.history.can_forward)

    def _update_fav_button(self) -> None:
        location = self.history.current
        on = bool(location) and self.favourites.contains(location.slug, location.anchor)
        self.fav_button.set_icon_name("starred-symbolic" if on else "non-starred-symbolic")
        self.fav_button.set_label("Favourited" if on else "Favourite")
        self.fav_button.set_tooltip_text("Remove from favourite links" if on else
                                         "Add this page or section to your favourite links")

    def _update_fav_button_label(self) -> None:
        self._update_fav_button()

    def toggle_favourite(self) -> None:
        location = self.history.current
        if location is None or self.guide is None:
            return
        section = self.guide.section_title(location.anchor) if location.anchor else ""
        title = f"{self.guide.title}: {section}" if section else self.guide.title
        try:
            added = self.favourites.toggle(location.slug, location.anchor, title)
        except Exception as exc:
            ui.toast(self, f"Could not save the favourite: {exc}", "error")
            return
        ui.toast(self, "Added to favourite links" if added else "Removed from favourite links", "success")
        self.rebuild_nav()
        self._update_fav_button()

    # -- search
    def on_search(self, text: str) -> None:
        if not text.strip():
            if self.guide:
                self.main.set_visible_child_name("article")
            self.states.show_content()
            return
        hits = search_guides(self.library, text)
        ui.clear(self.results)
        if not hits:
            self.states.show_empty("No matches", f"No guide mentions “{text.strip()}”. Try fewer or shorter words.")
            return
        self.results_title.set_text(f"{len(hits)} result{'s' if len(hits) != 1 else ''} for “{text.strip()}”")
        for hit in hits:
            row = Gtk.ListBoxRow()
            row.hit = hit
            box = ui.vbox(2)
            ui.set_margins(box, 8, 10)
            top = ui.hbox(8)
            top.append(ui.label(hit.guide_title, "mt-strong"))
            if hit.anchor:
                top.append(ui.label(f"› {hit.section_title}", "mt-gold"))
            box.append(top)
            box.append(ui.label(hit.snippet, "mt-muted", wrap=True))
            row.set_child(box)
            self.results.append(row)
        self.main.set_visible_child_name("results")
        self.states.show_content()

    def on_result(self, _box, row) -> None:
        hit = getattr(row, "hit", None)
        if hit:
            self.navigate(Location(hit.slug, hit.anchor))

    # -- rendering
    def render(self, guide: Guide) -> None:
        self.guide = guide
        self.anchor_widgets = {}
        ui.clear(self.article)
        ui.clear(self.toc)
        ui.clear(self.meta)
        head = ui.vbox(6)
        head.append(ui.kicker(guide.category))
        title = ui.heading(guide.title, 1)
        head.append(title)
        self.anchor_widgets[""] = title
        if guide.summary:
            head.append(ui.label(guide.summary, "mt-subtitle", wrap=True))
        badges = ui.hbox(6)
        if guide.patch:
            badges.append(ui.badge(f"Patch {guide.patch}", "accent"))
        if guide.updated_date:
            badges.append(ui.badge(f"Written {guide.updated_date.strftime('%d %b %Y')}", "neutral"))
        badges.append(ui.badge("Offline", "success", tooltip="Stored with the app; no network needed"))
        head.append(badges)
        self.article.append(head)
        self.article.append(ui.separator())
        for block in guide.blocks:
            self.article.append(self._block_widget(guide, block))
        self._toc_button("Top", "", 0)
        for section in guide.sections:
            if section.anchor:
                self._toc_button(section.title, section.anchor, section.level)
        self.meta.append(ui.kicker("About this guide"))
        self.meta.append(ui.caption(f"{len(guide.sources)} source{'s' if len(guide.sources) != 1 else ''} cited · "
                                    f"library revision {self.library.revision or '—'}"))
        if guide.updated_date:
            age = (_dt.date.today() - guide.updated_date).days
            self.meta.append(ui.caption(f"Written {ui.format_age(age * 86400) if age > 0 else 'today'}; "
                                        "mechanics change every patch."))

    def _toc_button(self, title: str, anchor: str, level: int) -> None:
        button = ui.button(title, lambda a=anchor: self.navigate(Location(self.guide.slug, a)), kind="flat", small=True)
        button.set_halign(Gtk.Align.FILL)
        child = button.get_child()
        if isinstance(child, Gtk.Label):
            child.set_xalign(0)
            child.set_ellipsize(Pango.EllipsizeMode.END)
        button.set_margin_start(12 if level >= 3 else 0)
        button.set_tooltip_text(title)
        self.toc.append(button)

    def _block_widget(self, guide: Guide, block: Block) -> Gtk.Widget:
        if block.kind == "heading":
            widget = ui.heading(block.text, 2 if block.level <= 2 else 3)
            widget.set_margin_top(10 if block.level <= 2 else 4)
            self.anchor_widgets[block.anchor] = widget
            return widget
        if block.kind == "table":
            return self._table(block.rows)
        if block.kind == "placeholder":
            if block.text == "quest_rewards":
                return self._quest_rewards()
            return ui.inline_notice(f"Unknown section “{block.text}” in this guide.", "warning", dismissible=False)
        text = block.text
        if re.match(r"^\s*>\s*\*\*(warning|tip|note)", text, re.I):
            kind = "warning" if re.match(r"^\s*>\s*\*\*warning", text, re.I) else "info"
            inner = re.sub(r"^\s*>\s?", "", text, flags=re.M)
            card = ui.Card(ui.rich_text(inner, on_link=self.on_link), kind="accent" if kind == "info" else "raised")
            if kind == "warning":
                card.add_css_class("mt-guide-warning")
            return card
        return ui.rich_text(text, on_link=self.on_link)

    def _table(self, rows: Sequence[tuple], *, numeric_cols: Iterable[int] = ()) -> Gtk.Widget:
        grid = Gtk.Grid(column_spacing=18, row_spacing=6)
        numeric = set(numeric_cols)
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                if r == 0:
                    widget = ui.label(str(cell), "mt-kicker")
                else:
                    widget = ui.rich_text(str(cell), selectable=True, on_link=self.on_link)
                    if c in numeric:
                        widget.set_xalign(1.0)
                        widget.add_css_class("mt-numeric")
                widget.set_hexpand(c == len(row) - 1)
                grid.attach(widget, c, r, 1, 1)
        card = ui.Card(grid, kind="raised")
        return card

    def _quest_rewards(self) -> Gtk.Widget:
        try:
            from core import gamedata
            rewards = gamedata.quest_rewards()
            caption = gamedata.revision().label()
        except Exception as exc:
            return ui.inline_notice(f"Bundled quest-reward data is unavailable: {exc}", "warning", dismissible=False)
        rows = quest_reward_rows(rewards)
        if not rows:
            return ui.inline_notice("The bundled game data has no quest rewards.", "warning", dismissible=False)
        box = ui.vbox(8)
        table = ui.DataTable([ui.Column(0, "Act", width=96), ui.Column(1, "Area", width=170),
                              ui.Column(2, "From", width=170), ui.Column(3, "Lvl", numeric=True, width=56),
                              ui.Column(4, "Reward", expand=True, css="mt-gold")],
                             rows, compact=True, selectable=False, min_height=min(640, 32 + 30 * len(rows)))
        box.append(ui.Card(table, kind="flush"))
        box.append(ui.caption(caption))
        return box


# ----------------------------------------------------------------------------------------------------------
# Campaign Overlay
# ----------------------------------------------------------------------------------------------------------

class CampaignPage(ui.Page):
    POLL_MS = 1000

    def __init__(self, ctx, kv):
        self.ctx, self.kv = ctx, kv
        self.prefs = storage.get_settings().namespace(
            "guides.campaign", {"follow": True, "client_log": "", "opacity": 0.92, "language": "en",
                                "profile": "Default"})
        self.route: Optional[Route] = None
        self.progress: Optional[CampaignProgress] = None
        self.area: Optional[Area] = None
        self.game_area_id: Optional[str] = None
        self.follower: Optional[AreaFollower] = None
        self.tailer = None
        self.log_path: Optional[Path] = None
        self.poll_busy = False
        self.poll_source = 0
        self.overlay = None
        self.overlay_is_panel = False
        self.compact = None
        self.token = ui.Token()
        try:
            from core.commands import registry
            self.registry = registry()
            ensure_commands(self.registry)
        except Exception:
            self.registry = None

        profiles = self._profiles()
        self.profile_menu = ui.dropdown(profiles, profiles.index(self.prefs.get_str("profile"))
                                        if self.prefs.get_str("profile") in profiles else 0,
                                        self.on_profile, width=150)
        self.follow = Gtk.Switch(active=self.prefs.get_bool("follow"), valign=Gtk.Align.CENTER)
        self.follow.connect("notify::active", lambda *_: self.on_follow())
        follow_box = ui.hbox(6)
        follow_box.append(ui.label("Follow game", "mt-muted"))
        follow_box.append(self.follow)
        toolbar = ui.Toolbar(ui.label("Profile", "mt-muted"), self.profile_menu,
                             ui.icon_button("list-add-symbolic", self.new_profile, "New profile (a character or run)"),
                             follow_box,
                             end=[ui.icon_button("go-previous-symbolic", lambda: self.step_area(-1), "Previous area"),
                                  ui.icon_button("go-next-symbolic", lambda: self.step_area(1), "Next area"),
                                  ui.button("Undo", self.undo, icon_name="edit-undo-symbolic", tooltip="Untick the last step"),
                                  ui.button("Pinned overlay", self.toggle_overlay, kind="primary",
                                            icon_name="view-pin-symbolic",
                                            tooltip="Compact always-on-top overlay with a drag handle"),
                                  ui.icon_button("view-refresh-symbolic", self.confirm_reset, "Reset this profile")])
        super().__init__(toolbar=toolbar)
        self.log_banner = self.add(ui.Banner("Looking for the game log…", "info", icon_name="document-open-symbolic"))
        self.log_banner.set_action(ui.button("Choose Client.txt…", self.choose_log, small=True))

        self.nav = ui.NavList(on_select=self.on_nav)
        self.content = ui.vbox(12)
        ui.set_margins(self.content, 2, 12, 18, 2)
        self.states = ui.StateStack(ui.scrolled(self.content))
        self.add(ui.TwoPane(self.nav, self.states, side_width=270))
        self.states.show_loading("Loading the campaign route…")
        self._install_shortcuts()
        self.connect("map", lambda *_: self.start_polling())
        self.connect("unmap", lambda *_: self.stop_polling())
        ui.run_async(lambda: load_route(GUIDES_DIR / "campaign.json"), self.route_loaded, self.route_failed,
                     token=self.token)

    # -- data
    def _profiles(self) -> list[str]:
        names = ["Default"]
        try:
            stored = self.kv.get("campaign.profiles", [])
            names += [n for n in stored if isinstance(n, str) and n not in names]
            names += [n for n in CampaignProgress(self.ctx.db).profiles() if n not in names]
        except Exception:
            pass
        current = self.prefs.get_str("profile")
        if current and current not in names:
            names.append(current)
        return names

    def route_loaded(self, route: Route) -> None:
        self.route = route
        self.follower = AreaFollower(route)
        self.progress = CampaignProgress(self.ctx.db, self.prefs.get_str("profile") or "Default", route.revision)
        saved = None
        try:
            saved = self.kv.get(f"campaign.area.{self.progress.profile}")
        except Exception:
            pass
        area = route.area(saved) if isinstance(saved, str) else None
        self.area = area or CampaignProgress.first_open_area(route, self.progress.done())
        self.follower.current = self.area.id if self.area else None
        self.rebuild_nav()
        self.render()
        self.states.show_content()
        self.locate_log()

    def route_failed(self, error: Exception) -> None:
        self.states.show_error("The campaign route could not be loaded", str(error),
                               on_retry=lambda: ui.run_async(lambda: load_route(GUIDES_DIR / "campaign.json"),
                                                             self.route_loaded, self.route_failed,
                                                             token=self.token.renew()))

    # -- navigation
    def rebuild_nav(self) -> None:
        if not self.route or not self.progress:
            return
        done = self.progress.done()
        self.nav.clear_items()
        for act in self.route.acts:
            got, total = CampaignProgress.counts(act, done)
            self.nav.add_section(f"{act.title} · {got}/{total}")
            for area in act.areas:
                a_got, a_total = CampaignProgress.counts(area, done)
                trailing = "✓" if a_total and a_got == a_total else (f"{a_got}/{a_total}" if a_got else
                                                                     (f"L{area.level}" if area.level else ""))
                icon = "mark-location-symbolic" if area.id == self.game_area_id else None
                self.nav.add_item(area.id, area.name, trailing, icon_name=icon,
                                  tooltip=f"{act.title} · recommended level {area.level or '—'}")
        if self.area:
            self.nav.select(self.area.id)

    def on_nav(self, area_id) -> None:
        if self.route:
            self.select_area(self.route.area(area_id), manual=True)

    def select_area(self, area: Optional[Area], *, manual: bool = False) -> None:
        if area is None:
            return
        self.area = area
        if self.follower and manual:
            self.follower.current = area.id
        try:
            self.kv.set(f"campaign.area.{self.progress.profile}", area.id)
        except Exception:
            pass
        self.nav.select(area.id)
        self.render()

    def step_area(self, delta: int) -> None:
        if self.route and self.area:
            self.select_area(self.route.neighbour(self.area.id, delta), manual=True)

    # -- progress actions
    def toggle_step(self, step: Step, active: bool) -> None:
        if not self.progress or self.progress.is_done(step.id) == active:
            return
        self.progress.set_done(step.id, active)
        self.refresh()

    def complete_next(self) -> None:
        if not self.progress or not self.area:
            return
        step = self.progress.complete_next(self.area)
        if step is None:
            following = self.route.neighbour(self.area.id, 1) if self.route else None
            if following:
                self.select_area(following, manual=True)
                ui.toast(self, f"Area done - on to {following.name}", "success")
            return
        self.refresh()

    def undo(self) -> None:
        if not self.progress:
            return
        step_id = self.progress.undo()
        if step_id is None:
            ui.toast(self, "Nothing to undo", "info")
            return
        step = self.route.step(step_id) if self.route else None
        ui.toast(self, f"Unticked: {step.text if step else step_id}", "info")
        self.refresh()

    def confirm_reset(self) -> None:
        if not self.progress:
            return
        ui.confirm(self, "Reset campaign progress?",
                   f"All ticked steps of the profile “{self.progress.profile}” will be cleared.",
                   self.reset, confirm_label="Reset", destructive=True)

    def reset(self) -> None:
        count = self.progress.reset() if self.progress else 0
        if self.route:
            self.area = self.route.areas[0]
        ui.toast(self, f"Cleared {count} step{'s' if count != 1 else ''}", "success")
        self.refresh()

    def on_profile(self, name: str) -> None:
        if not name or (self.progress and name == self.progress.profile):
            return
        self.prefs.set("profile", name)
        if self.route:
            self.route_loaded(self.route)

    def new_profile(self) -> None:
        dialog = Gtk.Window(title="New campaign profile", modal=True, default_width=360)
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            dialog.set_transient_for(root)
        box = ui.vbox(10, margin=16)
        entry = Gtk.Entry(placeholder_text="Character or run name")
        box.append(ui.heading("New profile", 3))
        box.append(ui.caption("Each profile keeps its own ticked steps and resume point."))
        box.append(entry)

        def save(*_):
            name = entry.get_text().strip()
            if not name:
                entry.add_css_class("error")
                return
            stored = [n for n in self.kv.get("campaign.profiles", []) if isinstance(n, str)]
            if name not in stored:
                self.kv.set("campaign.profiles", stored + [name])
            names = self._profiles()
            self.profile_menu.set_options(names, names.index(name))
            dialog.close()
            self.on_profile(name)

        entry.connect("activate", save)
        buttons = ui.hbox(8, halign=Gtk.Align.END)
        buttons.append(ui.button("Cancel", dialog.close))
        buttons.append(ui.button("Create", save, kind="primary"))
        box.append(buttons)
        dialog.set_child(box)
        dialog.present()

    def on_follow(self) -> None:
        self.prefs.set("follow", self.follow.get_active())
        if self.follow.get_active() and self.follower and self.follower.current and self.route:
            self.select_area(self.route.area(self.follower.current))

    # -- rendering
    def refresh(self) -> None:
        self.rebuild_nav()
        self.render()

    def render(self) -> None:
        ui.clear(self.content)
        if not self.route or not self.area or not self.progress:
            return
        area, done = self.area, self.progress.done()
        act = self.route.act(area.act_id)
        got, total = CampaignProgress.counts(area, done)
        rewards = sum(1 for s in area.steps if s.reward)
        position = [a.id for a in act.areas].index(area.id) + 1 if act else 0

        header = ui.Card(kind="accent", spacing=6)
        top = ui.hbox(8)
        top.append(ui.kicker(f"{area.act_title} · area {position} of {len(act.areas) if act else '—'}"))
        top.append(ui.spacer())
        if area.id == self.game_area_id:
            top.append(ui.status_pill("You are here", "success"))
        elif area.town:
            top.append(ui.badge("Town", "neutral"))
        header.add(top)
        title_row = ui.hbox(10)
        title_row.append(ui.heading(f"{area.name}", 2))
        title_row.append(ui.spacer())
        title_row.append(ui.label(f"Recommended level {area.level}" if area.level else "", "mt-muted"))
        header.add(title_row)
        bar = Gtk.ProgressBar(fraction=(got / total) if total else 0.0, hexpand=True)
        bar_row = ui.hbox(10)
        bar_row.append(bar)
        bar_row.append(ui.label(f"{got}/{total} · {rewards} reward{'s' if rewards != 1 else ''}", "mt-numeric"))
        header.add(bar_row)
        if act and act.subtitle:
            header.add(ui.caption(f"{act.subtitle} · levels {act.levels}"))
        self.content.append(header)

        steps_box = ui.vbox(8)
        for step in area.steps:
            steps_box.append(self._step_row(step, step.id in done))
        self.content.append(steps_box)

        nav_row = ui.hbox(8)
        previous = self.route.neighbour(area.id, -1)
        following = self.route.neighbour(area.id, 1)
        if previous and previous.id != area.id:
            nav_row.append(ui.button(f"← {previous.name}", lambda: self.step_area(-1), kind="flat"))
        nav_row.append(ui.spacer())
        nav_row.append(ui.button("Complete next step", self.complete_next, icon_name="object-select-symbolic"))
        if following and following.id != area.id:
            nav_row.append(ui.button(f"{following.name} →", lambda: self.step_area(1), kind="flat"))
        self.content.append(nav_row)

        self.content.append(self._act_rewards(area))
        self.content.append(ui.caption(f"Route revision {self.route.revision} for patch {self.route.patch}, "
                                       f"written {self.route.updated}. {self.route.note}"))
        if self.compact is not None:
            self.compact.update()

    def _step_row(self, step: Step, done: bool) -> Gtk.Widget:
        label, badge_kind, icon_name = STEP_KINDS.get(step.kind, ("Step", "neutral", "go-next-symbolic"))
        row = ui.Card(kind="raised" if not done else "", spacing=4)
        row.add_css_class("mt-campaign-step")
        if done:
            row.set_opacity(0.6)
        line = ui.hbox(10)
        check = Gtk.CheckButton(active=done, valign=Gtk.Align.START)
        check.connect("toggled", lambda b, s=step: self.toggle_step(s, b.get_active()))
        line.append(check)
        texts = ui.vbox(3, hexpand=True)
        title = ui.label(step.text, "mt-strong" if not done else "mt-muted", wrap=True)
        texts.append(title)
        if step.reward:
            texts.append(ui.label(f"Reward: {step.reward}", "mt-gold", wrap=True))
        if step.hint:
            texts.append(ui.label(f"Hint: {step.hint}", "mt-muted", wrap=True))
        line.append(texts)
        line.append(ui.badge(label, badge_kind))
        row.add(line)
        return row

    def _act_rewards(self, area: Area) -> Gtk.Widget:
        act_number = {"act1": 1, "act2": 2, "act3": 3, "act4": 4, "interludes": 5, "epilogue": 6}.get(area.act_id)
        try:
            from core import gamedata
            rewards = gamedata.quest_rewards(act_number) if act_number else ()
            caption = gamedata.revision().label()
        except Exception as exc:
            return ui.inline_notice(f"Quest rewards unavailable: {exc}", "warning", dismissible=False)
        card = ui.Card(title=f"Permanent rewards · {area.act_title}",
                       subtitle="From the bundled game data; ticked when the matching step is done", kind="raised")
        rows = quest_reward_rows(rewards)
        if not rows:
            card.add(ui.caption("No permanent rewards in this part of the campaign."))
        done = self.progress.done() if self.progress else set()
        reward_done = {normalise_area_name(a.name) for a in self.route.areas for s in a.steps
                       if s.reward and s.id in done} if self.route else set()
        for act_label, area_name, source, level, text in rows:
            line = ui.hbox(10)
            ok = normalise_area_name(area_name) in reward_done
            line.append(ui.icon("object-select-symbolic" if ok else "radio-symbolic", 14,
                                css="mt-success" if ok else "mt-dim"))
            line.append(ui.label(f"{area_name}", "mt-strong", width_chars=18, xalign=0))
            line.append(ui.label(source, "mt-muted", width_chars=20, ellipsize=True))
            line.append(ui.label(text, "mt-gold", wrap=True, hexpand=True))
            card.add(line)
        card.add(ui.caption(caption))
        return card

    # -- shortcuts
    def labels(self) -> dict:
        return binding_labels(self.registry) if self.registry else {}

    def _install_shortcuts(self) -> None:
        actions = {"campaign.complete": self.complete_next, "campaign.undo": self.undo,
                   "campaign.overlay": self.toggle_overlay}
        hotkeys = getattr(self.ctx.app, "hotkeys", None)
        controller = Gtk.ShortcutController()
        controller.set_scope(Gtk.ShortcutScope.MANAGED)
        for command_id, fn in actions.items():
            if hotkeys is not None:
                try:
                    hotkeys.connect(command_id, lambda _a, f=fn: f())
                except Exception:
                    pass
            accel = self.registry.binding(command_id) if self.registry else None
            if accel is None:
                continue
            try:
                trigger = Gtk.ShortcutTrigger.parse_string(accel.to_gtk())
            except Exception:
                trigger = None
            if trigger is None:
                continue
            action = Gtk.CallbackAction.new(lambda *_a, f=fn: self._run_shortcut(f))
            controller.add_shortcut(Gtk.Shortcut.new(trigger, action))
        self.add_controller(controller)

    def _run_shortcut(self, fn) -> bool:
        if not self.get_mapped():           # cached page hidden behind another tool: let the key through
            return False
        fn()
        return True

    # -- game log
    def locate_log(self) -> None:
        self.log_banner.update("Looking for the game log…", detail=None, kind="info")
        value = self.prefs.get_str("client_log")
        ui.run_async(lambda: resolve_log_path(value), self.log_located, self.log_failed)

    def log_located(self, result) -> None:
        path, source = result
        if path is None:
            self.log_path = None
            self.tailer = None
            self.log_banner.update("Manual mode: the game log was not found",
                                   detail=f"{source} Tick steps by hand, or choose Client.txt to follow areas automatically.",
                                   kind="warning")
            return
        from core import gamelog
        self.log_path = path
        self.tailer = gamelog.LogTailer(path, gamelog.LogParser(), start="end")
        self.log_banner.update(f"Following {path.name}", detail=f"{source}: {path}", kind="success")
        self.start_polling()

    def log_failed(self, error) -> None:
        self.log_banner.update("Manual mode: the game log could not be opened", detail=str(error), kind="warning")

    def choose_log(self) -> None:
        dialog = Gtk.FileDialog(title="Choose Path of Exile 2 Client.txt")

        def done(dlg, result):
            try:
                file = dlg.open_finish(result)
            except GLib.Error:
                return
            if file is not None and file.get_path():
                self.prefs.set("client_log", file.get_path())
                self.locate_log()

        root = self.get_root()
        dialog.open(root if isinstance(root, Gtk.Window) else None, None, done)

    def start_polling(self) -> None:
        if self.poll_source or self.tailer is None or not self.get_mapped():
            return
        self.poll_source = GLib.timeout_add(self.POLL_MS, self._poll_tick)

    def stop_polling(self) -> None:
        if self.poll_source:
            GLib.source_remove(self.poll_source)
            self.poll_source = 0

    def _poll_tick(self) -> bool:
        if self.tailer is None:
            self.poll_source = 0
            return False
        if not self.poll_busy:
            self.poll_busy = True
            tailer = self.tailer
            ui.run_async(tailer.poll, self._events, self._poll_error)
        return True

    def _poll_error(self, error) -> None:
        self.poll_busy = False

    def _events(self, events) -> None:
        self.poll_busy = False
        if not events or not self.follower:
            if self.tailer is not None and not self.tailer.exists:
                self.log_banner.update("Waiting for the game log", detail=self.tailer.last_error or str(self.log_path),
                                       kind="warning")
            return
        area = self.follower.feed(events)
        if area is None:
            return
        self.game_area_id = area.id
        if self.follow.get_active():
            self.select_area(area)
        self.rebuild_nav()
        if self.compact is not None:
            self.compact.update()

    # -- compact pinned overlay
    def toggle_overlay(self) -> None:
        if self.overlay is not None:
            visible = self.overlay.visible if self.overlay_is_panel else self.overlay.get_visible()
            if visible:
                self._hide_overlay()
            else:
                self._show_overlay()
            return
        self.compact = CompactCampaign(self)
        try:
            from core.overlay import OverlayPanel, Placement
            manager = getattr(self.ctx.app, "overlays", None)
            options = dict(default=Placement("top-left", dx=24, dy=150), click_through=False,
                           title="Campaign Overlay")
            panel = (manager.create("campaign", self.compact, **options) if manager is not None
                     else OverlayPanel("campaign", self.compact, app=self.ctx.app, **options))
            panel.attach_drag_handle(self.compact.handle)
            panel.add_interactive_widget(self.compact)
            panel.set_pinned(True)
            panel.set_opacity(self.prefs.get_float("opacity"))
            self.overlay, self.overlay_is_panel = panel, True
        except Exception as exc:              # no X11 / overlay backend: ordinary window, labelled
            window = Gtk.Window(title="Campaign Overlay (window mode)", default_width=380, default_height=460)
            window.set_application(self.ctx.app)
            window.set_hide_on_close(True)
            self.compact.set_reduced(f"Window mode: {exc}")
            window.set_child(self.compact)
            self.overlay, self.overlay_is_panel = window, False
        self._show_overlay()

    def _show_overlay(self) -> None:
        if self.overlay_is_panel:
            self.overlay.show()
        else:
            self.overlay.present()
        self.compact.update()

    def _hide_overlay(self) -> None:
        if self.overlay is None:
            return
        if self.overlay_is_panel:
            self.overlay.hide(force=True)
        else:
            self.overlay.set_visible(False)


class CompactCampaign(Gtk.Box):
    """The pinned overlay body: drag handle with actions, area header, next steps, key hints."""

    MAX_STEPS = 4

    def __init__(self, page: CampaignPage):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.page = page
        self.set_size_request(360, -1)
        ui.set_margins(self, 8)
        self.handle = ui.hbox(4)
        self.handle.add_css_class("mt-campaign-handle")
        grip = ui.icon("list-drag-handle-symbolic", 16, css="mt-dim")
        grip.set_tooltip_text("Drag to move")
        self.handle.append(grip)
        self.handle.append(ui.label("Campaign", "mt-kicker", hexpand=True))
        for icon_name, tip, fn in (("list-remove-symbolic", "Previous area", lambda: page.step_area(-1)),
                                   ("list-add-symbolic", "Next area", lambda: page.step_area(1)),
                                   ("object-select-symbolic", "Complete next step", page.complete_next),
                                   ("edit-undo-symbolic", "Undo", page.undo),
                                   ("window-close-symbolic", "Hide overlay", page._hide_overlay)):
            self.handle.append(ui.icon_button(icon_name, fn, tip, small=True))
        self.append(self.handle)
        self.title = ui.label("", "mt-strong", ellipsize=True)
        self.sub = ui.hbox(6)
        self.level = ui.label("", "mt-muted")
        self.count = ui.label("", "mt-caption")
        self.sub.append(self.level)
        self.sub.append(ui.spacer())
        self.sub.append(self.count)
        self.bar = Gtk.ProgressBar()
        self.append(self.title)
        self.append(self.sub)
        self.append(self.bar)
        self.steps = ui.vbox(4)
        self.append(self.steps)
        self.notice = ui.label("", "mt-caption", wrap=True)
        self.notice.set_visible(False)
        self.append(self.notice)
        self.hint = ui.label("", "mt-caption", wrap=True)
        self.append(self.hint)

    def set_reduced(self, text: str) -> None:
        self.notice.set_text(text + " - stays on top only where the desktop allows it.")
        self.notice.set_visible(True)

    def update(self) -> None:
        page = self.page
        area, progress = page.area, page.progress
        ui.clear(self.steps)
        if area is None or progress is None:
            self.title.set_text("No route loaded")
            return
        done = progress.done()
        got, total = CampaignProgress.counts(area, done)
        here = "  ●" if area.id == page.game_area_id else ""
        self.title.set_text(f"{area.name}  |  {area.act_title}{here}")
        self.level.set_text(f"Recommended level {area.level}" if area.level else "")
        rewards = sum(1 for s in area.steps if s.reward and s.id not in done)
        self.count.set_text(f"{got}/{total} · {rewards} reward{'s' if rewards != 1 else ''}")
        self.bar.set_fraction(got / total if total else 0)
        open_steps = [s for s in area.steps if s.id not in done][:self.MAX_STEPS]
        if not open_steps:
            self.steps.append(ui.label("Area complete. Use + for the next area.", "mt-success", wrap=True))
        for step in open_steps:
            label, kind, _icon = STEP_KINDS.get(step.kind, ("Step", "neutral", ""))
            row = ui.hbox(6)
            check = Gtk.CheckButton(valign=Gtk.Align.START)
            check.connect("toggled", lambda b, s=step: page.toggle_step(s, b.get_active()))
            row.append(check)
            texts = ui.vbox(1, hexpand=True)
            texts.append(ui.label(step.text, wrap=True))
            if step.reward:
                texts.append(ui.label(f"Reward: {step.reward}", "mt-gold", wrap=True))
            row.append(texts)
            row.append(ui.badge(label, kind))
            self.steps.append(row)
        self.hint.set_text(keyboard_hint(page.labels()))


# ----------------------------------------------------------------------------------------------------------
# 1.0 Copium
# ----------------------------------------------------------------------------------------------------------

STATUS_BADGES = {"confirmed": ("Confirmed", "success"), "reported": ("Reported", "info"),
                 "interview": ("Interview", "accent"), "speculation": ("Speculation", "warning"),
                 "yours": ("Your entry", "neutral")}


class CopiumPage(ui.Page):
    def __init__(self, ctx):
        self.ctx = ctx
        self.data: dict = {}
        self.category = "All"
        self.query = ""
        self.category_menu = ui.dropdown(["All"], 0, self.on_category, width=150)
        self.search = ui.search_entry("Search the index", self.on_search)
        super().__init__(toolbar=ui.Toolbar(self.category_menu, self.search,
                                            end=[ui.button("Add entry", self.add_entry, icon_name="list-add-symbolic",
                                                           tooltip="Add a timestamped link or note of your own")]))
        self.status = self.add(ui.StaleBanner("bundled", None, fresh=7 * 86400, stale=30 * 86400))
        self.body_box = ui.vbox(12)
        ui.set_margins(self.body_box, 0, 6, 18, 0)
        self.states = self.add(ui.StateStack(ui.scrolled(ui.Clamp(self.body_box, max_width=900))))
        self.states.show_loading("Loading the 1.0 index…")
        ui.run_async(lambda: load_json("copium.json"), self.loaded, self.failed)

    def loaded(self, data: dict) -> None:
        self.data = data
        self.status.set_state("bundled", data.get("updated"))
        self.status.update(detail="Curated index stored with the app; each line links its source. Works offline.")
        categories = ["All"] + list(data.get("categories", []))
        if self.user_entries():
            categories.append("Yours")
        self.category_menu.set_options(categories, 0)
        self.render()
        self.states.show_content()

    def failed(self, error) -> None:
        self.states.show_error("The 1.0 index could not be loaded", str(error),
                               on_retry=lambda: ui.run_async(lambda: load_json("copium.json"), self.loaded, self.failed))

    def user_entries(self) -> list[dict]:
        try:
            rows = self.ctx.db.execute("SELECT id, date, title, url, stamp, note FROM guides_copium_user ORDER BY date DESC")
        except Exception:
            return []
        return [{"id": f"user-{r[0]}", "db_id": r[0], "date": r[1] or "", "title": r[2], "category": "Yours",
                 "status": "yours", "summary": r[5] or "", "stamp": r[4] or "",
                 "source": {"name": "Your link", "url": r[3] or ""}} for r in rows]

    def on_category(self, value) -> None:
        self.category = value or "All"
        self.render()

    def on_search(self, text: str) -> None:
        self.query = text
        self.render()

    def render(self) -> None:
        ui.clear(self.body_box)
        release = self.data.get("release", {})
        days, text = countdown(str(release.get("date", "")))
        hero = ui.Card(kind="accent", spacing=6)
        hero.add(ui.kicker(release.get("label", "Path of Exile 2 1.0")))
        row = ui.hbox(16)
        big = ui.label(str(days) if days is not None and days > 0 else "1.0", "mt-h1")
        big.add_css_class("mt-value")
        row.append(big)
        col = ui.vbox(2)
        col.append(ui.heading(text, 2))
        try:
            day = _dt.date.fromisoformat(str(release.get("date")))
            when = day.strftime("%A %d %B %Y")
        except (TypeError, ValueError):
            when = "date unknown"
        tz = release.get("timezone", "")
        col.append(ui.label(f"{when} ({tz}{', launch time not announced' if not release.get('time_known') else ''})",
                            "mt-muted", wrap=True))
        row.append(col)
        hero.add(row)
        if self.data.get("note"):
            hero.add(ui.caption(self.data["note"]))
        self.body_box.append(hero)

        entries = list(self.data.get("entries", [])) + self.user_entries()
        if self.category == "Yours":
            shown = filter_entries([e for e in entries if e.get("status") == "yours"], "All", self.query)
        else:
            shown = filter_entries(entries, self.category, self.query)
        if not shown:
            self.body_box.append(ui.empty_view("Nothing matches", "Try another category or search word."))
            return
        self.body_box.append(ui.section_header(f"{len(shown)} item{'s' if len(shown) != 1 else ''}",
                                               "Newest first"))
        for entry in shown:
            self.body_box.append(self._entry_card(entry))

    def _entry_card(self, entry: dict) -> Gtk.Widget:
        card = ui.Card(kind="raised", spacing=4)
        top = ui.hbox(8)
        top.append(ui.kicker(f"{entry.get('date', '')} · {entry.get('category', '')}"))
        top.append(ui.spacer())
        name, kind = STATUS_BADGES.get(entry.get("status", ""), ("Note", "neutral"))
        top.append(ui.badge(name, kind))
        if entry.get("db_id"):
            top.append(ui.icon_button("user-trash-symbolic", lambda e=entry: self.delete_entry(e), "Delete your entry",
                                      small=True))
        card.add(top)
        card.add(ui.heading(entry.get("title", ""), 3))
        if entry.get("summary"):
            card.add(ui.label(entry["summary"], wrap=True))
        source = entry.get("source") or {}
        bits = []
        if entry.get("stamp"):
            bits.append(f"at {entry['stamp']}")
        if source.get("url"):
            bits.append(f"[{source.get('name') or 'Source'}]({source['url']})")
        elif source.get("name"):
            bits.append(source["name"])
        if bits:
            card.add(ui.rich_text("Source: " + " · ".join(bits), css="mt-caption"))
        return card

    def delete_entry(self, entry: dict) -> None:
        def go():
            with self.ctx.db:
                self.ctx.db.execute("DELETE FROM guides_copium_user WHERE id=?", (entry["db_id"],))
            self.render()
        ui.confirm(self, "Delete this entry?", entry.get("title", ""), go, confirm_label="Delete", destructive=True)

    def add_entry(self) -> None:
        dialog = Gtk.Window(title="Add 1.0 entry", modal=True, default_width=440)
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            dialog.set_transient_for(root)
        fields = {
            "title": ui.entry_row("Title", "", placeholder="What was said or shown"),
            "date": ui.entry_row("Date", _dt.date.today().isoformat(), placeholder="YYYY-MM-DD"),
            "url": ui.entry_row("Link", "", placeholder="https://… (video, post, article)"),
            "stamp": ui.entry_row("Timestamp", "", placeholder="e.g. 1:02:33"),
            "note": ui.entry_row("Note", "", placeholder="Your summary"),
        }
        box = ui.vbox(10, margin=16)
        box.append(ui.heading("Add an entry", 3))
        box.append(ui.caption("Saved on this computer only, shown as “Your entry”."))
        for row in fields.values():
            box.append(row)

        def save():
            values = {k: str(row.get_value() or "").strip() for k, row in fields.items()}
            if not values["title"]:
                ui.toast(dialog, "A title is required", "warning")
                return
            if values["url"] and not re.match(r"^https?://", values["url"]):
                ui.toast(dialog, "Links must start with http:// or https://", "warning")
                return
            with self.ctx.db:
                self.ctx.db.execute("INSERT INTO guides_copium_user(date, title, url, stamp, note, created) "
                                    "VALUES(?,?,?,?,?,?)", (values["date"], values["title"], values["url"],
                                                            values["stamp"], values["note"], time.time()))
            dialog.close()
            self.loaded(self.data)
            ui.toast(self, "Entry added", "success")

        buttons = ui.hbox(8, halign=Gtk.Align.END)
        buttons.append(ui.button("Cancel", dialog.close))
        buttons.append(ui.button("Save", save, kind="primary"))
        box.append(buttons)
        dialog.set_child(box)
        dialog.present()


# ----------------------------------------------------------------------------------------------------------
# MultiTool Tips
# ----------------------------------------------------------------------------------------------------------

class TipsPage(ui.Page):
    def __init__(self, ctx, kv):
        self.ctx, self.kv = ctx, kv
        self.data: dict = {}
        self.filter = ""
        self.unsubscribe = None
        try:
            from core.commands import registry
            self.registry = registry()
            ensure_commands(self.registry)
        except Exception as exc:
            self.registry = None
            self.registry_error = str(exc)
        self.search = ui.search_entry("Filter shortcuts", self.on_filter)
        super().__init__(toolbar=ui.Toolbar(self.search, end=[ui.button("Start tour", self.restart_tour, kind="primary",
                                                                         icon_name="media-playback-start-symbolic")]))
        self.body_box = ui.vbox(14)
        ui.set_margins(self.body_box, 0, 6, 18, 0)
        self.states = self.add(ui.StateStack(ui.scrolled(ui.Clamp(self.body_box, max_width=980))))
        self.states.show_loading("Loading tips…")
        if self.registry is not None:
            self.unsubscribe = self.registry.subscribe(lambda _ids: GLib.idle_add(self._rerender))
            self.connect("destroy", lambda *_: self.unsubscribe and self.unsubscribe())
        ui.run_async(lambda: load_json("tour.json"), self.loaded, self.failed)

    def _rerender(self) -> bool:
        self.render()
        return False

    def loaded(self, data: dict) -> None:
        self.data = data
        self.render()
        self.states.show_content()

    def failed(self, error) -> None:
        self.data = {"tour": [], "workflows": []}
        self.render()
        self.states.show_content()
        ui.toast(self, f"Tour data unavailable: {error}", "warning")

    def on_filter(self, text: str) -> None:
        self.filter = text.casefold().strip()
        self.render()

    def labels(self) -> dict:
        return binding_labels(self.registry) if self.registry else {}

    def tour_index(self) -> int:
        try:
            return int(self.kv.get("tour.step", 0))
        except Exception:
            return 0

    def set_tour_index(self, index: int) -> None:
        steps = self.data.get("tour", [])
        index = max(0, min(index, len(steps) - 1)) if steps else 0
        try:
            self.kv.set("tour.step", index)
            if steps and index == len(steps) - 1:
                self.kv.set("tour.completed", True)
        except Exception:
            pass
        self.render()

    def restart_tour(self) -> None:
        self.set_tour_index(0)
        ui.toast(self, "Tour started", "info")

    def render(self) -> None:
        ui.clear(self.body_box)
        labels = self.labels()
        if not self.filter:
            self.body_box.append(self._tour_card(labels))
            self.body_box.append(self._workflows(labels))
        self.body_box.append(self._shortcuts())

    def _tour_card(self, labels: dict) -> Gtk.Widget:
        steps = self.data.get("tour", [])
        card = ui.Card(kind="accent", spacing=8)
        if not steps:
            card.add(ui.caption("No tour steps are bundled."))
            return card
        index = min(self.tour_index(), len(steps) - 1)
        step = steps[index]
        top = ui.hbox(8)
        top.append(ui.kicker(f"Interactive tour · step {index + 1} of {len(steps)}"))
        top.append(ui.spacer())
        done = False
        try:
            done = bool(self.kv.get("tour.completed", False))
        except Exception:
            pass
        if done:
            top.append(ui.badge("Completed once", "success"))
        card.add(top)
        card.add(ui.heading(step.get("title", ""), 2))
        card.add(ui.label(step.get("body", ""), wrap=True))
        command = step.get("command")
        if command:
            row = ui.hbox(8)
            row.append(ui.label("Your shortcut:", "mt-muted"))
            key = labels.get(command)
            row.append(ui.shortcut(key) if key and key != "Unbound" else ui.badge("Unbound", "warning"))
            card.add(row)
        dots = ui.hbox(4)
        for i in range(len(steps)):
            dot = ui.label("●" if i == index else "○", "mt-gold" if i <= index else "mt-dim")
            dots.append(dot)
        buttons = ui.hbox(8)
        buttons.append(dots)
        buttons.append(ui.spacer())
        back = ui.button("Back", lambda: self.set_tour_index(index - 1), kind="flat")
        back.set_sensitive(index > 0)
        buttons.append(back)
        tool = step.get("tool")
        if tool:
            buttons.append(ui.button(f"Open {tool if tool != 'Home' else 'dashboard'}",
                                     lambda t=tool: _open_tool(self.ctx, t)))
        if index < len(steps) - 1:
            buttons.append(ui.button("Next", lambda: self.set_tour_index(index + 1), kind="primary"))
        else:
            buttons.append(ui.button("Finish", lambda: (self.set_tour_index(index),
                                                        ui.toast(self, "Tour complete", "success")), kind="primary"))
        card.add(buttons)
        return card

    def _workflows(self, labels: dict) -> Gtk.Widget:
        box = ui.vbox(8)
        box.append(ui.section_header("Workflows", "Common jobs, with your current keys"))
        grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2, min_children_per_line=1,
                           column_spacing=10, row_spacing=10, homogeneous=True)
        for flow in self.data.get("workflows", []):
            card = ui.Card(kind="raised", spacing=6)
            head = ui.hbox(8)
            head.append(ui.label(flow.get("title", ""), "mt-strong", hexpand=True))
            if flow.get("tool"):
                head.append(ui.button("Open", lambda t=flow["tool"]: _open_tool(self.ctx, t), kind="link", small=True))
            card.add(head)
            for n, raw in enumerate(flow.get("steps", []), 1):
                row = ui.hbox(6)
                row.append(ui.label(f"{n}.", "mt-dim"))
                for kind, value in expand_step(raw, labels):
                    if kind == "key":
                        row.append(ui.shortcut(value) if value != "Unbound" else ui.badge("Unbound", "warning"))
                    else:
                        row.append(ui.label(value, wrap=True))
                card.add(row)
            grid.append(card)
        box.append(grid)
        return box

    def _shortcuts(self) -> Gtk.Widget:
        box = ui.vbox(8)
        box.append(ui.section_header("Shortcuts", "Live from your hotkey settings; changes show up here at once"))
        if self.registry is None:
            box.append(ui.inline_notice(f"Shortcut settings could not be read: {getattr(self, 'registry_error', '')}",
                                        "warning", dismissible=False))
            return box
        try:
            rows = self.registry.describe()
        except Exception as exc:
            box.append(ui.inline_notice(f"Shortcut settings could not be read: {exc}", "warning", dismissible=False))
            return box
        if self.filter:
            rows = [r for r in rows if self.filter in f"{r['title']} {r['description']} {r['effective']} "
                                                      f"{r['category']}".casefold()]
        if not rows:
            box.append(ui.empty_view("No shortcut matches", "Try another word."))
            return box
        groups: dict[str, list] = {}
        for row in rows:
            groups.setdefault(row["category"], []).append(row)
        for category, items in groups.items():
            card = ui.Card(title=category, kind="raised", spacing=6)
            for row in items:
                line = ui.hbox(10)
                texts = ui.vbox(1, hexpand=True)
                texts.append(ui.label(row["title"], "mt-strong"))
                if row["description"]:
                    texts.append(ui.label(row["description"], "mt-muted", wrap=True))
                line.append(texts)
                if row.get("conflicts"):
                    line.append(ui.badge("Conflict", "error", tooltip="\n".join(row["conflicts"])))
                if row.get("custom"):
                    line.append(ui.badge("Custom", "accent", tooltip=f"Default: {row['suggested'] or 'unbound'}"))
                scope = {"app": "In OpenExile", "observe": "Game key", "global": "Over the game"}.get(row["scope"], "")
                line.append(ui.label(scope, "mt-caption"))
                effective = row.get("effective")
                line.append(ui.shortcut(effective) if effective else ui.badge("Unbound", "warning"))
                card.add(line)
            box.append(card)
        return box
