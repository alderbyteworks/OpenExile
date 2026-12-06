"""Passive tree planner, class / ascendancy picker and Atlas tree (BLD-04, BLD-05, AUX-08).

Three destinations share one Cairo tree canvas built on ``core.trees``:

* **Build Planner** - zoom / pan passive tree, click to allocate with cheapest-path pathing, hover
  preview of the route (or of what a removal would take with it), search highlight, class and
  ascendancy start, point counters at a chosen level, weapon-set points, validation, stat summary,
  undo, a saved-build library in ``ctx.db``, share codes / JSON / PoB code import, and the
  "GGG Build Planner" file import into the game's ``BuildPlanner`` folder (as the Windows tool does).
* **Ascendancy** - radial class wheel (the Shift+K "Class Wheel"): class portraits on an inner ring,
  the chosen class's ascendancies on an outer arc, descriptions, key notables, a preview of the
  ascendancy tree and a hand-off to the Build Planner.
* **Atlas** - Atlas passive tree with its mechanic subtrees (Abyss, Breach, Delirium, Expedition,
  Incursion, Ritual), per-subtree point counts, saved Atlas builds and guide links.

Everything above the "GTK" banner is GTK-free and covered by ``tests/test_tree_tools.py``.
The tree data is a dated offline snapshot (no network at runtime) and is labelled as such.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import sqlite3
import time
import zlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from core import storage
from core import trees as T

KEYS = ("Build Planner", "Passive Tree", "Ascendancy", "Atlas")
DESTINATIONS = {"Passive Tree": ("Passive tree", "Progression", "tree", "Browse and search the passive skill tree")}

# ============================================================================== GTK-free logic

#: Web resources. Checked reachable on 2026-11-30. Opened in the browser; never fetched by the app.
PLANNER_LINKS: tuple[tuple[str, str, str], ...] = (
    ("Path of Exile 2 - official site", "https://pathofexile2.com/", "News, patch notes and the in-game Build Planner"),
    ("PoE2DB passive skill tree", "https://poe2db.tw/us/passive-skill-tree", "Web passive tree with search and node data"),
    ("PoE2 Wiki - passive skill tree", "https://www.poe2wiki.net/wiki/Passive_skill_tree", "How allocation, weapon sets and respecs work"),
    ("PoE2 Wiki - Build Planner", "https://www.poe2wiki.net/wiki/Build_Planner", "GGG's in-game planner and .build files"),
    ("PoE2MT.com web tools", "https://poe2mt.com", "Original MultiTool site: guides, trees and builds"),
)
ASCENDANCY_LINKS: tuple[tuple[str, str, str], ...] = (
    ("PoE2DB ascendancy classes", "https://poe2db.tw/us/Ascendancy_class", "Every ascendancy with full node text"),
    ("PoE2 Wiki - ascendancy class", "https://www.poe2wiki.net/wiki/Ascendancy_class", "Trials, points and unlocks"),
)
ATLAS_LINKS: tuple[tuple[str, str, str], ...] = (
    ("PoE2 Wiki - Atlas passive tree", "https://www.poe2wiki.net/wiki/Atlas_passive_tree", "Points, subtrees and respecs"),
    ("PoE2DB Atlas skill tree", "https://poe2db.tw/us/atlas-skill-tree", "Web Atlas tree with node text"),
    ("PoE2 Wiki - Atlas", "https://www.poe2wiki.net/wiki/Atlas", "Endgame map system overview"),
)

#: Atlas subtrees: accent colour, one-line summary and guide link.
SUBTREE_INFO: dict[str, tuple[str, str, str]] = {
    "Atlas": ("#d0a96d", "Generic endgame passives: maps, waystones, bosses and map modifiers.",
              "https://www.poe2wiki.net/wiki/Atlas_passive_tree"),
    "Abyss": ("#6fcf8e", "Abyssal pits and their monsters, Abyssal rewards and modifiers.",
              "https://www.poe2wiki.net/wiki/Abyss"),
    "Breach": ("#b48cf0", "Breaches, Breach hands, splinters and Breach bosses.",
               "https://www.poe2wiki.net/wiki/Breach"),
    "Delirium": ("#cfd6dc", "Mirror of Delirium fog, Simulacrum and Delirium rewards.",
                 "https://www.poe2wiki.net/wiki/Delirium"),
    "Expedition": ("#5fc0b5", "Expedition explosives, remnants, logbooks and the Expedition traders.",
                   "https://www.poe2wiki.net/wiki/Expedition"),
    "Incursion": ("#e76624", "Incursion / Temple encounters and their rewards.",
                  "https://www.poe2wiki.net/wiki/Atlas_passive_tree"),
    "Ritual": ("#ec6f66", "Ritual altars, tribute, deferred rewards and Ritual bosses.",
               "https://www.poe2wiki.net/wiki/Ritual"),
}
DEFAULT_SUBTREE_COLOR = "#d0a96d"

#: Drawn node radius in tree units, by node type.
NODE_RADIUS: dict[str, float] = {
    "normal": 19.0, "notable": 31.0, "keystone": 46.0, "jewel_socket": 30.0, "mastery": 24.0,
    "ascendancy_start": 34.0, "class_start": 62.0, "root": 52.0,
}

CLASS_ORDER = ("Witch", "Sorceress", "Ranger", "Huntress", "Warrior", "Mercenary", "Monk", "Druid")


def node_radius(node: T.Node) -> float:
    """Drawn radius of ``node`` in tree units (ascendancy notables are drawn a little larger)."""
    radius = NODE_RADIUS.get(node.type, 19.0)
    if node.is_ascendancy and node.type == "normal":
        radius = 22.0
    return radius


def subtree_color(name: Optional[str]) -> str:
    return SUBTREE_INFO.get(name or "", (DEFAULT_SUBTREE_COLOR,))[0]


def subtree_name(tree: T.Tree, node: T.Node) -> Optional[str]:
    """Name of the Atlas subtree ``node`` belongs to (None for the passive tree)."""
    if not node.subtree:
        return None
    sub = tree.subtree(node.subtree)
    return sub.name if sub else str(node.subtree)


def visible_nodes(tree: T.Tree, ascendancy: Optional[str] = None, *, only: Optional[Iterable[int]] = None) -> frozenset[int]:
    """Ids the canvas draws.

    Passive tree: the main tree plus the chosen ascendancy only (other ascendancy clusters sit at the edge
    of the tree in the export and would only clutter it); anoint-only notables are never drawn.
    ``only`` restricts the set (e.g. one ascendancy for a preview)."""
    if only is not None:
        return frozenset(n for n in only if n in tree.nodes and not tree.nodes[n].anoint_only)
    asc = tree.ascendancy(ascendancy) if ascendancy else None
    keep = set()
    asc_nodes = asc.nodes if asc else frozenset()
    for node in tree:
        if node.anoint_only:
            continue
        if node.is_ascendancy or node.type == "ascendancy_start":
            if node.id in asc_nodes:
                keep.add(node.id)
            continue
        keep.add(node.id)
    return frozenset(keep)


@dataclass(frozen=True)
class EdgeGeom:
    """A connector, flattened to a polyline, with its bounding box (tree units)."""
    a: int
    b: int
    points: tuple[tuple[float, float], ...]
    box: T.BBox


_EDGE_CACHE: dict[int, tuple[EdgeGeom, ...]] = {}


def edge_geometry(tree: T.Tree) -> tuple[EdgeGeom, ...]:
    """Every drawable connector of ``tree`` (cached per tree). Hidden connections, links to mastery
    emblems and links between an ascendancy and the main tree are left out."""
    key = id(tree)
    cached = _EDGE_CACHE.get(key)
    if cached is not None:
        return cached
    out = []
    for edge in tree.edges:
        na, nb = tree.nodes.get(edge.a), tree.nodes.get(edge.b)
        if na is None or nb is None:
            continue
        if na.hide_connection or nb.hide_connection or na.is_mastery or nb.is_mastery:
            continue
        if bool(na.ascendancy) != bool(nb.ascendancy):
            continue
        if na.is_start and nb.is_start:
            continue
        pts = tuple(tree.edge_points(edge, step=60))
        if len(pts) < 2:
            continue
        out.append(EdgeGeom(edge.a, edge.b, pts, T.BBox.around(pts)))
    result = tuple(out)
    _EDGE_CACHE[key] = result
    return result


# ---- stat summary

_NUM = re.compile(r"[-+]?\d+(?:\.\d+)?")


@dataclass(frozen=True)
class StatSum:
    text: str
    count: int


def summarise_stats(lines: Iterable[str]) -> list[StatSum]:
    """Add up allocated stat lines that differ only in their numbers.

    ``["10% increased maximum Life", "8% increased maximum Life"]`` -> ``"18% increased maximum Life" x2``.
    Lines are grouped by their template (numbers replaced); numbers are summed position by position.
    Sorted by how often the line occurs, then alphabetically."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for line in lines:
        line = (line or "").strip()
        if not line:
            continue
        template = _NUM.sub("#", line)
        numbers = [float(n) for n in _NUM.findall(line)]
        entry = groups.get(template)
        if entry is None:
            groups[template] = [numbers, 1, line]
            order.append(template)
        else:
            if len(entry[0]) == len(numbers):
                entry[0] = [a + b for a, b in zip(entry[0], numbers)]
            entry[1] += 1
    out = []
    for template in order:
        numbers, count, first = groups[template]
        if count == 1:
            out.append(StatSum(first, 1))
            continue
        values = iter(numbers)

        def fill(match: re.Match) -> str:
            value = next(values, None)
            if value is None:
                return match.group(0)
            text = f"{value:g}" if value != int(value) else str(int(value))
            return ("+" + text) if match.group(0).startswith("+") and value >= 0 else text

        out.append(StatSum(_NUM.sub(fill, first), count))
    out.sort(key=lambda s: (-s.count, s.text.casefold()))
    return out


# ---- import

class BuildImportError(ValueError):
    """Pasted text is not a build this tool can read. ``str()`` is a user-facing sentence."""


@dataclass
class ImportResult:
    allocation: T.Allocation
    source: str                       # "MultiTool code" | "JSON" | "node list" | "Path of Building"
    notes: list[str] = field(default_factory=list)


_ID_LIST = re.compile(r"^[\s\[\]\d,;]+$")


def _decode_pob(text: str) -> Optional[str]:
    """Path of Building export code (base64url of zlib-compressed XML) -> XML text, or None."""
    body = re.sub(r"\s+", "", text)
    if len(body) < 16 or not re.fullmatch(r"[A-Za-z0-9_\-+/=]+", body):
        return None
    try:
        raw = base64.b64decode(body.replace("-", "+").replace("_", "/") + "=" * (-len(body) % 4))
        xml = zlib.decompress(raw).decode("utf-8")
    except (ValueError, zlib.error, UnicodeDecodeError):
        return None
    return xml if xml.lstrip().startswith("<") else None


def _from_pob_xml(tree: T.Tree, xml: str) -> ImportResult:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise BuildImportError(f"The Path of Building data is damaged ({exc}).") from exc
    tree_el = root if root.tag == "Tree" else root.find(".//Tree")
    specs = (tree_el.findall("Spec") if tree_el is not None else []) or root.findall(".//Spec")
    if not specs:
        raise BuildImportError("This Path of Building build has no passive tree.")
    active = 1
    if tree_el is not None:
        try:
            active = int(tree_el.get("activeSpec", "1"))
        except ValueError:
            active = 1
    spec = specs[min(max(active, 1), len(specs)) - 1]
    ids = [part for part in re.split(r"[,\s]+", spec.get("nodes", "")) if part]
    if tree.kind != T.PASSIVE:
        raise BuildImportError("Path of Building builds hold a passive tree, not an Atlas tree.")
    notes = []
    alloc = T.Allocation.from_nodes(tree, ids)
    if alloc.cls is None:
        try:
            cls = tree.get_class(int(spec.get("classId", "")))
        except ValueError:
            cls = None
        if cls is not None:
            alloc = T.Allocation.from_nodes(tree, ids, class_name=cls.name)
            notes.append(f"Class taken from the build: {cls.name}")
    if spec.get("treeVersion"):
        notes.append(f"Path of Building tree version {spec.get('treeVersion')}")
    if len(specs) > 1:
        title = spec.get("title") or f"tree {active}"
        notes.append(f"Imported the active tree ({title}) of {len(specs)}")
    return ImportResult(alloc, "Path of Building", notes)


def parse_import(tree: T.Tree, text: str) -> ImportResult:
    """Read a pasted build: a MultiTool tree code, an exported JSON document, a bare list of node ids,
    or a Path of Building export code / XML. Raises :class:`BuildImportError` with a readable reason."""
    text = (text or "").strip()
    if not text:
        raise BuildImportError("Paste a build code, JSON document, Path of Building code or node list.")
    try:
        if text.startswith(T.CODE_PREFIX):
            result = ImportResult(T.Allocation.from_code(tree, text), "MultiTool code")
        elif text.startswith("{"):
            try:
                doc = json.loads(text)
            except ValueError as exc:
                raise BuildImportError(f"The JSON could not be read ({exc}).") from exc
            if not isinstance(doc, dict) or "nodes" not in doc:
                raise BuildImportError("The JSON has no \"nodes\" list.")
            result = ImportResult(T.Allocation.from_dict(tree, doc), "JSON")
        elif text.startswith("<"):
            result = _from_pob_xml(tree, text)
        elif _ID_LIST.match(text):
            ids = re.findall(r"\d+", text)
            if not ids:
                raise BuildImportError("The node list is empty.")
            result = ImportResult(T.Allocation.from_nodes(tree, ids), "node list")
        elif re.match(r"^https?://", text, re.I):
            raise BuildImportError("Links cannot be opened here. Paste the build code itself "
                                   "(Path of Building: Export > Generate code).")
        else:
            xml = _decode_pob(text)
            if xml is None:
                raise BuildImportError("Not a recognised build. Paste an OpenExile tree code, exported JSON, "
                                       "a Path of Building code or a list of node ids.")
            result = _from_pob_xml(tree, xml)
    except T.TreeError as exc:
        raise BuildImportError(str(exc)) from exc
    alloc = result.allocation
    if alloc.unknown_nodes:
        result.notes.append(f"{len(alloc.unknown_nodes)} node ids are not in patch {tree.version}; "
                            "they are kept and exported again")
    if alloc.imported_version:
        result.notes.append(f"Made for patch {alloc.imported_version} (this tree is {tree.version})")
    if tree.kind == T.PASSIVE and alloc.cls is None:
        result.notes.append("No class could be inferred: choose one")
    return result


# ---- undo

class History:
    """Undo stack of allocation snapshots (``Allocation.to_dict()`` documents)."""

    def __init__(self, limit: int = 60):
        self.limit = limit
        self._items: list[dict] = []

    def push(self, snapshot: dict) -> None:
        if self._items and self._items[-1] == snapshot:
            return
        self._items.append(snapshot)
        del self._items[:-self.limit]

    def pop(self) -> Optional[dict]:
        return self._items.pop() if self._items else None

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)

    @property
    def can_undo(self) -> bool:
        return bool(self._items)


# ---- saved builds (ctx.db)

MIGRATIONS = (
    storage.Migration(1, """
        CREATE TABLE IF NOT EXISTS trees_builds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            data TEXT NOT NULL,
            created REAL NOT NULL,
            updated REAL NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS trees_builds_kind_name ON trees_builds(kind, name);
    """, "saved passive / atlas allocations"),
)


@dataclass(frozen=True)
class SavedBuild:
    id: int
    kind: str
    name: str
    doc: dict
    created: float
    updated: float

    @property
    def summary(self) -> str:
        parts = []
        if self.doc.get("ascendancy"):
            parts.append(str(self.doc["ascendancy"]))
        elif self.doc.get("class"):
            parts.append(str(self.doc["class"]))
        nodes = len(self.doc.get("nodes") or [])
        parts.append(f"{nodes} passives")
        if self.doc.get("version"):
            parts.append(f"patch {self.doc['version']}")
        return " · ".join(parts)


class BuildLibrary:
    """Named allocations per tree kind, in the shared database (table ``trees_builds``)."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        storage.migrate(db, "trees", MIGRATIONS)

    @staticmethod
    def _row(row: Sequence[Any]) -> SavedBuild:
        try:
            doc = json.loads(row[3])
        except ValueError:
            doc = {}
        return SavedBuild(int(row[0]), row[1], row[2], doc if isinstance(doc, dict) else {}, float(row[4]), float(row[5]))

    def list(self, kind: str) -> list[SavedBuild]:
        rows = self.db.execute("SELECT id, kind, name, data, created, updated FROM trees_builds "
                               "WHERE kind = ? ORDER BY updated DESC, id DESC", (kind,)).fetchall()
        return [self._row(r) for r in rows]

    def get(self, build_id: int) -> Optional[SavedBuild]:
        row = self.db.execute("SELECT id, kind, name, data, created, updated FROM trees_builds WHERE id = ?",
                              (build_id,)).fetchone()
        return self._row(row) if row else None

    def save(self, kind: str, name: str, doc: dict, *, now: Optional[float] = None) -> SavedBuild:
        """Insert, or overwrite the build of the same kind and name. Returns the stored build."""
        name = " ".join((name or "").split())
        if not name:
            raise ValueError("Give the build a name")
        if len(name) > 80:
            raise ValueError("Build names are limited to 80 characters")
        stamp = time.time() if now is None else now
        data = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        with storage.transaction(self.db):
            existing = self.db.execute("SELECT id FROM trees_builds WHERE kind = ? AND name = ?",
                                       (kind, name)).fetchone()
            if existing:
                self.db.execute("UPDATE trees_builds SET data = ?, updated = ? WHERE id = ?",
                                (data, stamp, existing[0]))
                build_id = existing[0]
            else:
                cur = self.db.execute("INSERT INTO trees_builds(kind, name, data, created, updated) "
                                      "VALUES (?, ?, ?, ?, ?)", (kind, name, data, stamp, stamp))
                build_id = cur.lastrowid
        saved = self.get(int(build_id))
        assert saved is not None
        return saved

    def delete(self, build_id: int) -> bool:
        with storage.transaction(self.db):
            cur = self.db.execute("DELETE FROM trees_builds WHERE id = ?", (build_id,))
        return cur.rowcount > 0


# ---- in-game Build Planner files

BUILD_SUFFIX = ".build"
MAX_BUILD_FILE = 4 * 1024 * 1024
BUILD_PLANNER_FOLDER = "BuildPlanner"


@dataclass(frozen=True)
class BuildFile:
    name: str
    path: Path
    size: int
    modified: float


@dataclass(frozen=True)
class PlannerFolder:
    """Where GGG's in-game Build Planner reads ``.build`` files from."""
    path: Optional[Path]
    source: str                        # "custom" | "game" | "none"
    message: str


def list_build_files(folder: Optional[os.PathLike | str]) -> list[BuildFile]:
    """``.build`` files in ``folder``, newest first ([] when the folder is missing)."""
    if not folder:
        return []
    out = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return []
    for entry in entries:
        if entry.name.lower().endswith(BUILD_SUFFIX) and entry.is_file():
            try:
                st = entry.stat()
            except OSError:
                continue
            out.append(BuildFile(entry.name, Path(entry.path), st.st_size, st.st_mtime))
    out.sort(key=lambda f: (-f.modified, f.name.casefold()))
    return out


def install_build_file(source: os.PathLike | str, folder: os.PathLike | str) -> Path:
    """Copy one ``.build`` file into the Build Planner folder (atomic, same name; an existing file with
    the same name is replaced). The folder is created when its parent (the game's Documents folder)
    exists. Raises ``ValueError`` (not a .build file, too large, empty) or ``OSError``."""
    src, folder = Path(source), Path(folder)
    if src.suffix.lower() != BUILD_SUFFIX:
        raise ValueError(f"{src.name} is not a .build file")
    size = src.stat().st_size
    if size == 0:
        raise ValueError(f"{src.name} is empty")
    if size > MAX_BUILD_FILE:
        raise ValueError(f"{src.name} is larger than 4 MB; Build Planner files are a few KB")
    if not folder.is_dir():
        if not folder.parent.is_dir():
            raise OSError(f"{folder.parent} does not exist. Start the game once so it creates its folders.")
        folder.mkdir(exist_ok=True)
    existing = {p.name.casefold(): p for p in folder.iterdir()} if folder.is_dir() else {}
    dest = existing.get(src.name.casefold(), folder / src.name)
    return storage.atomic_write(dest, src.read_bytes())


def resolve_planner_folder(custom: Optional[str] = None, *, platform: Any = None) -> PlannerFolder:
    """Find the ``BuildPlanner`` folder: a user-chosen folder wins, then the selected game installation
    (``core.platform``), then the best discovered one. Slow (scans Steam libraries): run in a worker."""
    if custom:
        path = Path(custom).expanduser()
        if path.is_dir():
            return PlannerFolder(path, "custom", "Folder chosen by you")
        return PlannerFolder(None, "none", f"The chosen folder {path} is missing. Choose it again.")
    if platform is None:
        from core import platform as platform_module
        platform = platform_module
    try:
        config = platform.load_config()
        if config.selected is not None:
            validation = platform.revalidate(config.selected, require_writable=False, config=config)
            if validation.filter_dir:
                return PlannerFolder(Path(validation.filter_dir) / BUILD_PLANNER_FOLDER, "game",
                                     validation.explanation or "Selected game installation")
            return PlannerFolder(None, "none", validation.explanation or "The selected game installation is unavailable.")
        report = platform.discover(config=config)
        best = report.best()
        if best is not None and best.filter_dir:
            return PlannerFolder(Path(best.filter_dir) / BUILD_PLANNER_FOLDER, "game",
                                 f"Found {best.label or 'Path of Exile 2'}")
        reason = "; ".join(str(p) for p in (report.problems or [])[:2])
        return PlannerFolder(None, "none", "Path of Exile 2 was not found. Choose the BuildPlanner folder "
                                           "(Documents/My Games/Path of Exile 2/BuildPlanner in the game's "
                                           "Proton prefix)." + (f" {reason}" if reason else ""))
    except Exception as exc:                                  # discovery must never break the page
        return PlannerFolder(None, "none", f"Game discovery failed: {exc}")


# ---- ascendancy picker geometry and content

def class_portrait(root: os.PathLike | str, class_name: str) -> Optional[Path]:
    path = Path(root) / "artwork" / "classes" / f"{(class_name or '').lower()}.png"
    return path if path.is_file() else None


def picker_classes(tree: T.Tree) -> list[T.ClassInfo]:
    """Playable classes in wheel order (known order first, any newer class appended)."""
    by_name = {c.name: c for c in tree.classes}
    ordered = [by_name[n] for n in CLASS_ORDER if n in by_name]
    ordered += [c for c in tree.classes if c.name not in CLASS_ORDER]
    return ordered


def ring_angles(count: int, start: float = -math.pi / 2) -> list[float]:
    """Angles (radians, clockwise from ``start``; screen y grows down) of ``count`` evenly spaced slots."""
    if count <= 0:
        return []
    return [start + 2 * math.pi * i / count for i in range(count)]


def ring_point(cx: float, cy: float, radius: float, angle: float) -> tuple[float, float]:
    return cx + radius * math.cos(angle), cy + radius * math.sin(angle)


def _angle_diff(a: float, b: float) -> float:
    """Signed smallest difference a - b in (-pi, pi]."""
    d = (a - b + math.pi) % (2 * math.pi) - math.pi
    return math.pi if d == -math.pi else d


def arc_sectors(centre_angle: float, count: int, span: float = 0.62, gap: float = 0.035) -> list[tuple[float, float]]:
    """``count`` adjacent sectors (start, end angles) centred on ``centre_angle``."""
    if count <= 0:
        return []
    total = count * span
    first = centre_angle - total / 2
    return [(first + i * span + gap / 2, first + (i + 1) * span - gap / 2) for i in range(count)]


def sector_hit(x: float, y: float, cx: float, cy: float, inner: float, outer: float,
               sectors: Sequence[tuple[float, float]]) -> Optional[int]:
    """Index of the sector under ``(x, y)`` inside the annulus ``inner..outer``, or None."""
    dist = math.hypot(x - cx, y - cy)
    if not inner <= dist <= outer:
        return None
    angle = math.atan2(y - cy, x - cx)
    for index, (a0, a1) in enumerate(sectors):
        mid, half = (a0 + a1) / 2, (a1 - a0) / 2
        if abs(_angle_diff(angle, mid)) <= half:
            return index
    return None


def medallion_hit(x: float, y: float, centres: Sequence[tuple[float, float]], radius: float) -> Optional[int]:
    """Index of the circle (``centres``, ``radius``) containing ``(x, y)``; nearest wins."""
    best, best_d = None, radius
    for index, (mx, my) in enumerate(centres):
        d = math.hypot(x - mx, y - my)
        if d <= best_d:
            best, best_d = index, d
    return best


def ascendancy_key_nodes(tree: T.Tree, asc: T.Ascendancy) -> list[T.Node]:
    """The ascendancy's notables (its defining choices), sorted by position on its tree (top first)."""
    nodes = [tree.nodes[n] for n in asc.nodes if n in tree.nodes]
    notables = [n for n in nodes if n.is_notable or n.is_keystone]
    notables.sort(key=lambda n: (n.y, n.x))
    return notables


def class_attributes(cls: T.ClassInfo) -> list[tuple[str, int]]:
    return [("Strength", cls.base_str), ("Dexterity", cls.base_dex), ("Intelligence", cls.base_int)]


def node_kind_label(node: T.Node) -> str:
    if node.is_ascendancy and node.type == "notable":
        return "Ascendancy notable"
    if node.is_ascendancy and node.type == "normal":
        return "Ascendancy passive"
    return {"class_start": "Class start", "ascendancy_start": "Ascendancy start", "root": "Subtree root",
            "keystone": "Keystone", "notable": "Notable", "jewel_socket": "Jewel socket",
            "mastery": "Mastery", "normal": "Passive"}.get(node.type, node.type.replace("_", " ").title())


def start_labels(tree: T.Tree) -> dict[int, str]:
    """Label per class start node ("Witch / Sorceress" for a shared start)."""
    out: dict[int, str] = {}
    for node_id in tree.start_nodes if tree.kind == T.PASSIVE else ():
        classes = tree.classes_at(node_id)
        if classes:
            out[node_id] = " / ".join(c.name for c in classes)
    return out


# ============================================================================== GTK

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from core import ui  # noqa: E402

_LIVE_PLANNERS: dict[int, "PlannerPage"] = {}
_PORTRAITS: dict[str, Optional[cairo.ImageSurface]] = {}
_SPRITES: dict[str, Any] = {}


def build(ctx, key):
    if key == "Ascendancy":
        return AscendancyPage(ctx)
    if key == "Atlas":
        return PlannerPage(ctx, T.ATLAS)
    return PlannerPage(ctx, T.PASSIVE)        # "Build Planner" and "Passive Tree" share the passive planner


# ---- small helpers

def _rgba(color: str, alpha: float = 1.0) -> tuple[float, float, float, float]:
    return ui.rgba(color, alpha)


def open_uri(widget: Gtk.Widget, uri: str) -> None:
    """Open a web link or folder in the desktop's default handler; failures become a toast."""
    root = widget.get_root() if widget is not None else None
    parent = root if isinstance(root, Gtk.Window) else None

    def done(launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error as exc:
            ui.toast(widget, f"Could not open {uri}: {exc.message}", "error")

    try:
        Gtk.UriLauncher.new(uri).launch(parent, None, done)
    except (AttributeError, TypeError):
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as exc:
            ui.toast(widget, f"Could not open {uri}: {exc.message}", "error")


def link_row(widget_for_toast: Callable[[], Gtk.Widget], title: str, url: str, detail: str = "") -> Gtk.Widget:
    row = ui.hbox(8)
    text = ui.vbox(1)
    text.set_hexpand(True)
    text.append(ui.label(title, "mt-strong", ellipsize=True))
    text.append(ui.label(detail or url, "mt-caption mt-muted", ellipsize=True, tooltip=url))
    row.append(text)
    row.append(ui.CopyButton(url, icon_only=True, tooltip="Copy link", small=True))
    row.append(ui.icon_button("web-browser-symbolic", lambda: open_uri(widget_for_toast(), url),
                              f"Open {url}", small=True))
    return row


def load_sprite_sheet(tree: T.Tree) -> Optional[dict]:
    """Bundled passive icon sheet as a cairo surface (Pillow decodes the WebP). None when unavailable."""
    if tree.kind != T.PASSIVE:
        return None
    probe = next((n for n in tree if n.is_keystone), None)
    sprite = tree.sprite(probe) if probe else None
    if sprite is None:
        return None
    key = str(sprite.path)
    if key in _SPRITES:
        return _SPRITES[key]
    sheet = None
    try:
        import numpy as np
        from PIL import Image
        image = Image.open(sprite.path).convert("RGBA")
        arr = np.asarray(image, dtype=np.uint16)
        alpha = arr[..., 3:4]
        rgb = (arr[..., :3] * alpha // 255).astype(np.uint8)
        bgra = np.dstack([rgb[..., 2], rgb[..., 1], rgb[..., 0], alpha[..., 0].astype(np.uint8)])
        width, height = image.size
        stride = cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_ARGB32, width)
        buf = bytearray(stride * height)
        view = np.frombuffer(buf, dtype=np.uint8).reshape(height, stride)
        view[:, :width * 4] = bgra.reshape(height, width * 4)
        surface = cairo.ImageSurface.create_for_data(buf, cairo.FORMAT_ARGB32, width, height, stride)
        sheet = {"surface": surface, "buffer": buf}
    except Exception:                                  # Pillow / numpy missing or unreadable sheet
        sheet = None
    _SPRITES[key] = sheet
    return sheet


def load_portrait(path: Optional[Path]) -> Optional[cairo.ImageSurface]:
    if path is None:
        return None
    key = str(path)
    if key not in _PORTRAITS:
        try:
            _PORTRAITS[key] = cairo.ImageSurface.create_from_png(key)
        except (cairo.Error, OSError, MemoryError):
            _PORTRAITS[key] = None
    return _PORTRAITS[key]


def _text(cr: cairo.Context, text: str, x: float, y: float, size: float, color: tuple, *,
          serif: bool = True, bold: bool = False, align: str = "center", shadow: bool = True) -> float:
    cr.select_font_face("Serif" if serif else "Sans", cairo.FONT_SLANT_NORMAL,
                        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    ext = cr.text_extents(text)
    tx = x - ext.width / 2 - ext.x_bearing if align == "center" else (x - ext.width if align == "right" else x)
    if shadow:
        cr.set_source_rgba(0, 0, 0, 0.85)
        cr.move_to(tx + size * 0.06, y + size * 0.08)
        cr.show_text(text)
    cr.set_source_rgba(*color)
    cr.move_to(tx, y)
    cr.show_text(text)
    return ext.width


# ============================================================================== tree canvas

class TreeCanvas(Gtk.Overlay):
    """Zoom / pan Cairo view of a ``core.trees.Tree`` with an allocation.

    Left click: ``on_click(node, 1)``; right click: ``on_click(node, 3)``. Hover: ``on_hover(node | None)``.
    Drag pans, wheel zooms at the pointer, +/- / 0 zoom and fit from the keyboard.
    The static scene is rendered once into an image cache; hover, the path preview and drags only
    repaint on top of it.
    """

    def __init__(self, tree: T.Tree, allocation: T.Allocation, *, on_click=None, on_hover=None,
                 visible: Optional[frozenset] = None, interactive: bool = True, controls: bool = True,
                 caption: Optional[str] = None, zoom_needs_ctrl: bool = False):
        super().__init__()
        self.tree, self.alloc = tree, allocation
        self.on_click, self.on_hover = on_click, on_hover
        self.interactive = interactive
        #: Embedded in a scrolling page: the wheel scrolls the page and only Ctrl + wheel zooms the tree.
        self.zoom_needs_ctrl = zoom_needs_ctrl
        self.visible_ids = visible if visible is not None else visible_nodes(tree)
        self.geoms = edge_geometry(tree)
        self.sprites = load_sprite_sheet(tree)
        self.labels = start_labels(tree)
        self.vp = T.Viewport(min_scale=0.004, max_scale=2.5)
        self.fitted = False
        self.fit_ids: Optional[Iterable[int]] = None
        self.search_ids: frozenset[int] = frozenset()
        self.hover: Optional[T.Node] = None
        self.preview: list[int] = []
        self.preview_remove: list[int] = []
        self.preview_reason = ""
        self.version = 0
        self._cache: Optional[cairo.ImageSurface] = None
        self._cache_key: Any = None
        self._drag: Optional[tuple[float, float]] = None
        self._drag_offset = (0.0, 0.0)
        self._dragging = False
        self._pointer = (0.0, 0.0)

        self.area = Gtk.DrawingArea()
        self.area.set_hexpand(True)
        self.area.set_vexpand(True)
        self.area.set_focusable(True)
        self.area.set_draw_func(self._draw)
        self.area.connect("resize", lambda *_: self._invalidate())
        self.set_child(self.area)

        drag = Gtk.GestureDrag()
        drag.set_button(Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", self._drag_end)
        self.area.add_controller(drag)
        right = Gtk.GestureClick()
        right.set_button(Gdk.BUTTON_SECONDARY)
        right.connect("pressed", lambda _g, _n, x, y: self._click(x, y, 3))
        self.area.add_controller(right)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._scroll)
        self.area.add_controller(scroll)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_hover(None))
        self.area.add_controller(motion)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.area.add_controller(keys)

        if controls:
            box = ui.vbox(4)
            box.set_halign(Gtk.Align.END)
            box.set_valign(Gtk.Align.END)
            ui.set_margins(box, 12)
            box.append(ui.icon_button("zoom-in-symbolic", lambda: self.zoom(1.35), "Zoom in (+)", kind="default"))
            box.append(ui.icon_button("zoom-out-symbolic", lambda: self.zoom(1 / 1.35), "Zoom out (-)", kind="default"))
            box.append(ui.icon_button("zoom-fit-best-symbolic", self.fit, "Fit to view (0)", kind="default"))
            self.add_overlay(box)
        self.caption = None
        if caption:
            self.caption = ui.label(caption, "mt-caption mt-dim", ellipsize=True)
            self.caption.set_halign(Gtk.Align.START)
            self.caption.set_valign(Gtk.Align.END)
            self.caption.set_can_target(False)
            ui.set_margins(self.caption, 0, 0, 10, 14)
            self.add_overlay(self.caption)

    # ---- public
    def set_allocation(self, alloc: T.Allocation) -> None:
        self.alloc = alloc
        self.refresh()

    def set_visible_ids(self, ids: frozenset) -> None:
        self.visible_ids = ids
        self.refresh()

    def set_search(self, ids: Iterable[int]) -> None:
        self.search_ids = frozenset(ids)
        self.refresh()

    def refresh(self) -> None:
        """The allocation, search or visible set changed: rebuild the scene and the hover preview."""
        self.version += 1
        self._update_preview()
        self._invalidate()

    def fit(self, ids: Optional[Iterable[int]] = None) -> None:
        self.fit_ids = list(ids) if ids is not None else None
        width, height = self.area.get_width(), self.area.get_height()
        if width <= 1 or height <= 1:
            self.fitted = False
            self.area.queue_draw()
            return
        ids = self.fit_ids if self.fit_ids is not None else self.visible_ids
        box = self.tree.bounds(ids, pad=80) if ids else self.tree.bounds(pad=80)
        self.vp.fit(box, width, height, padding=28)
        self.fitted = True
        self._invalidate()

    def focus_node(self, node_id: int, scale: Optional[float] = None) -> None:
        node = self.tree.get(node_id)
        if node is None:
            return
        width, height = self.area.get_width(), self.area.get_height()
        if scale is not None:
            self.vp.scale = self.vp._clamp(scale)
        elif self.vp.scale < 0.18:
            self.vp.scale = 0.28
        self.vp.centre_on(node.x, node.y, max(width, 1), max(height, 1))
        self.fitted = True
        self._invalidate()

    def zoom(self, factor: float) -> None:
        width, height = self.area.get_width(), self.area.get_height()
        self.vp.zoom_at(width / 2, height / 2, factor)
        self._invalidate()

    # ---- input
    def _hit(self, sx: float, sy: float) -> Optional[T.Node]:
        wx, wy = self.vp.to_world(sx, sy)
        node = self.tree.node_at(wx, wy, max_distance=max(64.0, 9.0 / self.vp.scale))
        if node is None or node.id not in self.visible_ids:
            return None
        if math.hypot(node.x - wx, node.y - wy) > max(node_radius(node) * 1.35, 9.0 / self.vp.scale):
            return None
        return node

    def _drag_begin(self, _gesture, x, y):
        self.area.grab_focus()
        self._drag = (x, y)
        self._dragging = False
        self._drag_offset = (0.0, 0.0)

    def _drag_update(self, _gesture, dx, dy):
        if self._drag is None:
            return
        if not self._dragging and math.hypot(dx, dy) > 4:
            self._dragging = True
            self._set_hover(None)
        if self._dragging:
            self._drag_offset = (dx, dy)
            self.area.queue_draw()

    def _drag_end(self, _gesture, dx, dy):
        start = self._drag
        self._drag = None
        if self._dragging:
            self._dragging = False
            self._drag_offset = (0.0, 0.0)
            self.vp.pan(dx, dy)
            self._invalidate()
        elif start is not None:
            self._click(start[0], start[1], 1)

    def _click(self, x, y, button):
        self.area.grab_focus()
        node = self._hit(x, y)
        if node is not None and self.on_click is not None and self.interactive:
            self.on_click(node, button)

    def _scroll(self, _ctrl, _dx, dy):
        if self.zoom_needs_ctrl and not (_ctrl.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK):
            return False
        factor = 1.2 ** (-dy) if dy else 1.0
        if factor != 1.0:
            self.vp.zoom_at(self._pointer[0], self._pointer[1], factor)
            self._invalidate()
        return True

    def _motion(self, _ctrl, x, y):
        self._pointer = (x, y)
        if self._dragging:
            return
        self._set_hover(self._hit(x, y))

    def _key(self, _ctrl, keyval, _code, _state):
        name = Gdk.keyval_name(keyval) or ""
        step = 80
        if name in ("plus", "equal", "KP_Add"):
            self.zoom(1.35)
        elif name in ("minus", "KP_Subtract"):
            self.zoom(1 / 1.35)
        elif name in ("0", "KP_0", "Home"):
            self.fit(self.fit_ids)
        elif name in ("Left", "Right", "Up", "Down"):
            dx = step if name == "Left" else -step if name == "Right" else 0
            dy = step if name == "Up" else -step if name == "Down" else 0
            self.vp.pan(dx, dy)
            self._invalidate()
        else:
            return False
        return True

    def _set_hover(self, node: Optional[T.Node]) -> None:
        if (node.id if node else None) == (self.hover.id if self.hover else None):
            return
        self.hover = node
        self._update_preview()
        self.area.queue_draw()
        if self.on_hover is not None:
            self.on_hover(node)

    def _update_preview(self) -> None:
        self.preview, self.preview_remove, self.preview_reason = [], [], ""
        node = self.hover
        if node is None or not self.interactive:
            return
        if node.id in self.alloc.nodes:
            if node.id not in self.alloc.starts:
                self.preview_remove = [node.id] + self.alloc.dependents(node.id)
            return
        try:
            self.preview = self.alloc.path_to(node.id)
        except T.AllocationError as exc:
            self.preview_reason = str(exc)

    # ---- drawing
    def _invalidate(self) -> None:
        self._cache_key = None
        self.area.queue_draw()

    def _draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        if width <= 1 or height <= 1:
            return
        if not self.fitted:
            ids = self.fit_ids if self.fit_ids is not None else self.visible_ids
            box = self.tree.bounds(ids, pad=80) if ids else self.tree.bounds(pad=80)
            self.vp.fit(box, width, height, padding=28)
            self.fitted = True
            self._cache_key = None
        key = (width, height, round(self.vp.scale, 7), round(self.vp.x, 3), round(self.vp.y, 3), self.version)
        if self._dragging and self._cache is not None:
            self._paint_background(cr, width, height)
            cr.set_source_surface(self._cache, *self._drag_offset)
            cr.paint()
            return
        if self._cache_key != key or self._cache is None:
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
            sc = cairo.Context(surface)
            self._paint_background(sc, width, height)
            self._paint_scene(sc, width, height)
            self._cache, self._cache_key = surface, key
        cr.set_source_surface(self._cache, 0, 0)
        cr.paint()
        self._paint_overlay(cr, width, height)

    def _paint_background(self, cr, width, height) -> None:
        cr.set_source_rgb(*ui.hex_to_rgb("#0a0b0c"))
        cr.paint()
        key = id(self.visible_ids)
        if getattr(self, "_centre_key", None) != key:
            self._centre_key = key
            self._centre = self.tree.bounds(self.visible_ids).centre if self.visible_ids else None
        cx, cy = self.vp.to_screen(*self._centre) if self._centre else (width / 2, height / 2)
        radius = max(width, height) * 0.9
        grad = cairo.RadialGradient(cx, cy, 0, cx, cy, radius)
        grad.add_color_stop_rgba(0, *ui.hex_to_rgb("#24211e"), 0.35)
        grad.add_color_stop_rgba(0.45, *ui.hex_to_rgb("#121110"), 0.25)
        grad.add_color_stop_rgba(1, 0, 0, 0, 0)
        cr.set_source(grad)
        cr.paint()

    def _node_color(self, node: T.Node) -> str:
        if self.tree.kind == T.ATLAS:
            return subtree_color(subtree_name(self.tree, node))
        if node.is_ascendancy or node.type == "ascendancy_start":
            return "#e8b65a"
        return ui.PALETTE["gold"]

    def _paint_scene(self, cr: cairo.Context, width: int, height: int) -> None:
        vp, tree, alloc = self.vp, self.tree, self.alloc
        scale = vp.scale
        px = 1.0 / scale
        view = vp.visible(width, height, pad=120)
        cr.save()
        cr.scale(scale, scale)
        cr.translate(-vp.x, -vp.y)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        allocated = alloc.nodes
        visible = self.visible_ids

        # connectors
        plain, taken = [], []
        for geom in self.geoms:
            if geom.a not in visible or geom.b not in visible or not geom.box.intersects(view):
                continue
            (taken if geom.a in allocated and geom.b in allocated else plain).append(geom)

        def stroke(geoms, color, alpha, width_px):
            if not geoms:
                return
            cr.new_path()
            for geom in geoms:
                pts = geom.points
                cr.move_to(*pts[0])
                for point in pts[1:]:
                    cr.line_to(*point)
            cr.set_source_rgba(*_rgba(color, alpha))
            cr.set_line_width(width_px * px)
            cr.stroke()

        thin = 1.0 if scale < 0.03 else 1.6 if scale < 0.12 else 2.4
        stroke(plain, "#6d5a3f", 0.55, thin)
        if taken:
            if tree.kind == T.ATLAS:
                by_colour: dict[str, list] = {}
                for geom in taken:
                    by_colour.setdefault(self._node_color(tree.nodes[geom.a]), []).append(geom)
                for colour, geoms in by_colour.items():
                    stroke(geoms, colour, 0.25, thin * 4.5)
                    stroke(geoms, colour, 0.95, thin * 1.9)
            else:
                stroke(taken, "#f6d79d", 0.22, thin * 4.5)
                stroke(taken, "#e9c27f", 0.95, thin * 1.9)

        # nodes
        nodes = [n for n in tree.nodes_in(view) if n.id in visible]
        tiny = scale * 19.0 < 2.2
        fills: dict[tuple, list] = {}
        rings: dict[tuple, list] = {}
        icons: list[tuple[T.Node, float, bool]] = []
        for node in nodes:
            r = node_radius(node)
            is_taken = node.id in allocated
            colour = self._node_color(node)
            if node.is_mastery:
                if scale > 0.05:
                    fills.setdefault((("#2a241c", 0.55)), []).append((node.x, node.y, r))
                continue
            if tiny and node.type == "normal":
                key = (colour, 0.95) if is_taken else ("#8a7a5c", 0.65)
                fills.setdefault(key, []).append((node.x, node.y, max(r, 2.4 * px)))
                continue
            fills.setdefault((colour, 0.95) if is_taken else ("#17140f", 0.96), []).append((node.x, node.y, r))
            if node.is_jewel_socket:
                ring = ("#7fb2e5", 1.0 if is_taken else 0.7, 2.4)
            elif node.is_keystone:
                ring = ("#f6d79d" if is_taken else "#a98a55", 1.0, 3.2)
            elif node.is_notable:
                ring = ("#f6d79d" if is_taken else "#8f7448", 1.0, 2.6)
            elif node.is_start:
                ring = (colour, 0.9 if is_taken else 0.55, 3.0)
            else:
                ring = ("#f3e2bd" if is_taken else "#6f5f45", 1.0, 1.6)
            rings.setdefault(ring, []).append((node.x, node.y, r))
            if self.sprites and node.icon and not node.is_start and (
                    (node.is_notable or node.is_keystone) and scale >= 0.06 or scale >= 0.16):
                icons.append((node, r, is_taken))

        for (colour, alpha), circles in fills.items():
            cr.new_path()
            for x, y, r in circles:
                cr.new_sub_path()
                cr.arc(x, y, r, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba(colour, alpha))
            cr.fill()

        if icons and self.sprites:
            sheet = self.sprites["surface"]
            for node, r, is_taken in icons:
                sprite = tree.sprite(node)
                if sprite is None:
                    continue
                size = r * 1.62
                factor = size / max(sprite.w, sprite.h)
                cr.save()
                cr.new_path()
                cr.arc(node.x, node.y, r * 0.86, 0, 2 * math.pi)
                cr.clip()
                cr.translate(node.x - sprite.w * factor / 2, node.y - sprite.h * factor / 2)
                cr.scale(factor, factor)
                cr.set_source_surface(sheet, -sprite.x, -sprite.y)
                cr.paint_with_alpha(1.0 if is_taken else 0.42)
                cr.restore()

        for (colour, alpha, width_px), circles in rings.items():
            cr.new_path()
            for x, y, r in circles:
                cr.new_sub_path()
                cr.arc(x, y, r, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba(colour, alpha))
            cr.set_line_width(max(width_px * px, r * 0.08) if scale > 0.05 else width_px * px)
            cr.stroke()

        # search halos
        hits = [n for n in nodes if n.id in self.search_ids]
        if hits:
            cr.new_path()
            for node in hits:
                cr.new_sub_path()
                cr.arc(node.x, node.y, node_radius(node) + max(10 * px, 14), 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("#e8b65a", 0.16))
            cr.fill_preserve()
            cr.set_source_rgba(*_rgba("#ffd36b", 0.95))
            cr.set_line_width(2.4 * px)
            cr.stroke()

        # labels (screen-size fonts)
        if scale >= 0.22:
            for node in nodes:
                if (node.is_notable or node.is_keystone) and node.name:
                    size = (12.5 if node.is_keystone else 10.5) * px
                    colour = _rgba("ivory" if node.id in allocated else "muted", 0.95)
                    _text(cr, node.name, node.x, node.y + node_radius(node) + 15 * px, size, colour, bold=node.is_keystone)
        elif hits and scale >= 0.05:
            for node in hits:
                _text(cr, node.name or str(node.id), node.x, node.y + node_radius(node) + 18 * px, 11 * px,
                      _rgba("#ffd36b"), bold=True)
        for node_id, text in self.labels.items():
            node = tree.nodes.get(node_id)
            if node is None or node_id not in visible or not view.contains(node.x, node.y):
                continue
            taken = node_id in alloc.starts
            if scale < 0.05 and not taken:          # starts sit close together: only the class in use
                continue
            _text(cr, text.upper(), node.x, node.y - node_radius(node) - 12 * px, 12.5 * px,
                  _rgba("gold_bright" if taken else "dim", 1.0 if taken else 0.85), bold=True)
        if tree.kind == T.ATLAS:
            for sub in tree.subtrees:
                node = tree.nodes.get(sub.start_node)
                if node is None or node.id not in visible or not view.contains(node.x, node.y):
                    continue
                _text(cr, sub.name.upper(), node.x, node.y - node_radius(node) - 14 * px, 14 * px,
                      _rgba(subtree_color(sub.name)), bold=True)
        if tree.kind == T.PASSIVE and alloc.ascendancy is not None:
            start = tree.nodes.get(alloc.ascendancy.start_node)
            if start is not None and start.id in visible and view.contains(start.x, start.y):
                _text(cr, alloc.ascendancy.name.upper(), start.x, start.y - node_radius(start) - 14 * px,
                      14 * px, _rgba("#e8b65a"), bold=True)
        cr.restore()

    def _paint_overlay(self, cr: cairo.Context, width: int, height: int) -> None:
        if self.hover is None and not self.preview:
            return
        vp, tree = self.vp, self.tree
        px = 1.0 / vp.scale
        cr.save()
        cr.scale(vp.scale, vp.scale)
        cr.translate(-vp.x, -vp.y)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)

        def path_edges(ids: Sequence[int], extra: Iterable[int]):
            chain = set(ids) | set(extra)
            cr.new_path()
            for geom in self.geoms:
                if geom.a in chain and geom.b in chain and (geom.a in ids or geom.b in ids):
                    cr.move_to(*geom.points[0])
                    for point in geom.points[1:]:
                        cr.line_to(*point)

        if self.preview:
            path_edges(self.preview, self.alloc.nodes)
            cr.set_source_rgba(*_rgba("#7fb2e5", 0.9))
            cr.set_line_width(3.0 * px)
            cr.stroke()
            cr.new_path()
            for node_id in self.preview:
                node = tree.nodes[node_id]
                cr.new_sub_path()
                cr.arc(node.x, node.y, node_radius(node) + 3 * px, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("#7fb2e5", 0.95))
            cr.set_line_width(2.4 * px)
            cr.stroke()
        if self.preview_remove:
            cr.new_path()
            for node_id in self.preview_remove:
                node = tree.nodes.get(node_id)
                if node is None:
                    continue
                cr.new_sub_path()
                cr.arc(node.x, node.y, node_radius(node) + 3 * px, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("#ec6f66", 0.95))
            cr.set_line_width(2.6 * px)
            cr.stroke()
        if self.hover is not None:
            node = self.hover
            cr.new_path()
            cr.arc(node.x, node.y, node_radius(node) + 7 * px, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("#f6d79d", 0.95))
            cr.set_line_width(2.2 * px)
            cr.stroke()
        cr.restore()
        # cursor read-out
        if self.hover is not None:
            node = self.hover
            sx, sy = vp.to_screen(node.x, node.y)
            title = node.name or node_kind_label(node)
            if self.preview:
                sub = f"+{len(self.preview)} point{'s' if len(self.preview) != 1 else ''}"
            elif self.preview_remove:
                sub = f"-{len(self.preview_remove)} on removal"
            elif self.preview_reason:
                sub = self.preview_reason
            else:
                sub = node_kind_label(node)
            cr.select_font_face("Serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(13)
            w1 = cr.text_extents(title).x_advance
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(11)
            sub = sub if len(sub) <= 70 else sub[:69] + "…"
            w2 = cr.text_extents(sub).x_advance
            box_w, box_h = max(w1, w2) + 22, 42
            bx = min(max(8, sx + 18), width - box_w - 8)
            by = min(max(8, sy - box_h - 14), height - box_h - 8)
            cr.new_path()
            radius = 6
            cr.arc(bx + box_w - radius, by + radius, radius, -math.pi / 2, 0)
            cr.arc(bx + box_w - radius, by + box_h - radius, radius, 0, math.pi / 2)
            cr.arc(bx + radius, by + box_h - radius, radius, math.pi / 2, math.pi)
            cr.arc(bx + radius, by + radius, radius, math.pi, 1.5 * math.pi)
            cr.close_path()
            cr.set_source_rgba(*_rgba("#0c0d0e", 0.92))
            cr.fill_preserve()
            cr.set_source_rgba(*_rgba("border_strong"))
            cr.set_line_width(1)
            cr.stroke()
            _text(cr, title, bx + 11, by + 18, 13, _rgba("gold_bright"), bold=True, align="left", shadow=False)
            colour = "#7fb2e5" if self.preview else "#ec6f66" if self.preview_remove else "#b8a588"
            _text(cr, sub, bx + 11, by + 34, 11, _rgba(colour), serif=False, align="left", shadow=False)


# ============================================================================== planner page

class PlannerPage(Gtk.Box):
    """Passive (Build Planner) or Atlas tree planner."""

    def __init__(self, ctx, kind: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.ctx, self.kind = ctx, kind
        self.passive = kind == T.PASSIVE
        self.tree: Optional[T.Tree] = None
        self.alloc: Optional[T.Allocation] = None
        self.canvas: Optional[TreeCanvas] = None
        self.history = History()
        self.focus: Optional[T.Node] = None
        self.selected: Optional[T.Node] = None
        self.subtree_filter = "All"
        self._syncing = False
        self.token = ui.Token()
        self.kv = None
        self.library = None
        try:
            self.kv = storage.KV(ctx.db, "trees")
            self.library = BuildLibrary(ctx.db)
        except Exception as exc:                       # database locked / read-only: page still works
            self.storage_error = str(exc)
        else:
            self.storage_error = ""
        self.level = int(self._kv_get("passive.level", 100) or 100)
        self._persist = ui.Debouncer(600, self._save_current)
        self.states = ui.StateStack()
        self.states.set_vexpand(True)
        self.append(self.states)
        self.states.show_loading("Loading the passive tree…" if self.passive else "Loading the Atlas tree…",
                                 "Bundled offline snapshot")
        if self.passive:
            _LIVE_PLANNERS[id(ctx)] = self
        self.connect("destroy", lambda *_: self._teardown())
        self._load()

    # ---- kv helpers
    def _kv_get(self, key, default=None):
        if self.kv is None:
            return default
        try:
            return self.kv.get(key, default)
        except Exception:
            return default

    def _kv_set(self, key, value) -> None:
        if self.kv is None:
            return
        try:
            self.kv.set(key, value)
        except Exception as exc:
            print(f"trees: could not save {key}: {exc}")

    def _teardown(self):
        self.token.cancel()
        if _LIVE_PLANNERS.get(id(self.ctx)) is self:
            _LIVE_PLANNERS.pop(id(self.ctx), None)

    # ---- loading
    def _load(self):
        kind = self.kind

        def work():
            tree = T.load(kind)
            edge_geometry(tree)
            load_sprite_sheet(tree)
            return tree

        ui.run_async(work, self._loaded, self._failed, token=self.token.renew())

    def _failed(self, error):
        self.states.show_error("The tree data could not be loaded", str(error), on_retry=self._load,
                               detail="Refresh the snapshot with: python3 dev/fetch_trees.py")

    def _loaded(self, tree: T.Tree):
        self.tree = tree
        self.alloc = self._restore()
        self._build_ui()
        self.states.set_content(self.content)
        self.states.show_content()
        if self.passive:
            self.apply_request()
        self._sync_all()

    def _restore(self) -> T.Allocation:
        doc = self._kv_get(f"{self.kind}.current")
        if isinstance(doc, dict):
            try:
                return T.Allocation.from_dict(self.tree, doc)
            except T.TreeError:
                pass
        if self.passive:
            first = picker_classes(self.tree)[0]
            return self.tree.new_allocation(first.name)
        return self.tree.new_allocation()

    def _save_current(self):
        if self.alloc is not None:
            self._kv_set(f"{self.kind}.current", self.alloc.to_dict())

    # ---- ui construction
    def _build_ui(self):
        tree = self.tree
        self.content = ui.vbox(10)
        bar = ui.Toolbar()
        if self.passive:
            classes = picker_classes(tree)
            self.class_dd = ui.dropdown([(c.name, c.name) for c in classes],
                                        self.alloc.class_name or classes[0].name, self._class_changed, width=150)
            self.asc_dd = ui.dropdown(self._asc_options(), self.alloc.ascendancy_name or "", self._asc_changed, width=190)
            bar.add(self.class_dd)
            bar.add(self.asc_dd)
        else:
            names = ["All"] + [s.name for s in tree.subtrees]
            self.subtree_dd = ui.dropdown(names, 0, self._subtree_changed, width=150)
            bar.add(self.subtree_dd)
        self.search = ui.search_entry("Search passives (name or stat)", self._search_changed, width=260,
                                      on_activate=self._search_activate)
        bar.add(self.search)
        self.search_count = ui.label("", "mt-caption mt-muted")
        bar.add(self.search_count)
        self.undo_btn = ui.button("Undo", self.undo, icon_name="edit-undo-symbolic", tooltip="Undo (Ctrl+Z)")
        bar.add_end(self.undo_btn)
        bar.add_end(ui.button("Reset", self._confirm_reset, icon_name="edit-clear-all-symbolic",
                              tooltip="Remove every allocated passive"))
        if self.passive:
            bar.add_end(ui.button("Ascendancy", self._jump_ascendancy, icon_name="find-location-symbolic",
                                  tooltip="Centre on the ascendancy tree"))
        self.content.append(bar)

        caption = (f"Offline snapshot · patch {tree.version} · fetched {ui.format_datetime(tree.fetched_at, '%d %b %Y')}"
                   f" ({ui.format_since(tree.fetched_at)}) · not live")
        self.canvas = TreeCanvas(tree, self.alloc, on_click=self._node_clicked, on_hover=self._node_hovered,
                                 visible=self._visible(), caption=caption)
        self.canvas.set_size_request(420, 360)
        frame = ui.vbox(0, css="mt-well")
        frame.set_overflow(Gtk.Overflow.HIDDEN)
        frame.append(self.canvas)
        frame.set_hexpand(True)
        frame.set_vexpand(True)

        side = self._build_side()
        pane = ui.TwoPane(side, frame, side_width=360, side_end=True)
        self.content.append(pane)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._page_key)
        self.add_controller(keys)

    def _build_side(self) -> Gtk.Widget:
        side = ui.vbox(12)
        ui.set_margins(side, 2, 6, 12, 4)
        tabs = [("build", "Build"), ("library", "Library")]
        tabs.append(("game", "In-game") if self.passive else ("guide", "Guides"))
        self.side_stack = Gtk.Stack()
        self.side_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        seg = ui.SegmentedControl(tabs, 0, self.side_stack.set_visible_child_name)
        seg.set_halign(Gtk.Align.FILL)
        side.append(seg)
        side.append(self.side_stack)
        self.side_stack.add_named(self._build_tab(), "build")
        self.side_stack.add_named(self._library_tab(), "library")
        if self.passive:
            self.side_stack.add_named(self._game_tab(), "game")
        else:
            self.side_stack.add_named(self._guide_tab(), "guide")
        return side

    def _build_tab(self) -> Gtk.Widget:
        box = ui.vbox(12)
        # points
        self.points_card = ui.Card(title="Points")
        grid = Gtk.Grid(column_spacing=10, row_spacing=10, column_homogeneous=True)
        if self.passive:
            self.tile_passive = ui.StatTile("Passive")
            self.tile_asc = ui.StatTile("Ascendancy")
            self.tile_ws1 = ui.StatTile("Weapon set I")
            self.tile_ws2 = ui.StatTile("Weapon set II")
            grid.attach(self.tile_passive, 0, 0, 1, 1)
            grid.attach(self.tile_asc, 1, 0, 1, 1)
            grid.attach(self.tile_ws1, 0, 1, 1, 1)
            grid.attach(self.tile_ws2, 1, 1, 1, 1)
            self.points_card.add(grid)
            self.points_card.add(ui.spin_row("Character level", 1, 100, self.level, self._level_changed,
                                             hint="Point limit = level - 1 + 24 quest points"))
            self.weapon_seg = ui.SegmentedControl([(0, "Main"), (1, "Set I"), (2, "Set II")], 0)
            self.points_card.add(ui.form_row("New points go to", self.weapon_seg))
        else:
            self.tile_total = ui.StatTile("Allocated")
            grid.attach(self.tile_total, 0, 0, 2, 1)
            self.points_card.add(grid)
            self.subtree_rows = ui.vbox(4)
            self.points_card.add(self.subtree_rows)
        box.append(self.points_card)

        # inspector
        self.inspect_card = ui.Card(title="Passive")
        self.inspect_body = ui.vbox(6)
        self.inspect_card.add(self.inspect_body)
        box.append(self.inspect_card)

        # search results
        self.results_card = ui.Card(title="Search results")
        self.results_box = ui.vbox(2)
        self.results_card.add(self.results_box)
        self.results_card.set_visible(False)
        box.append(self.results_card)

        # validation
        self.problems_card = ui.Card(title="Checks")
        self.problems_box = ui.vbox(6)
        self.problems_card.add(self.problems_box)
        box.append(self.problems_card)

        # stat summary
        self.stats_card = ui.Card(title="Stat summary", subtitle="Allocated lines, added up")
        self.stats_box = ui.vbox(3)
        self.stats_card.add(self.stats_box)
        box.append(self.stats_card)
        return box

    def _library_tab(self) -> Gtk.Widget:
        box = ui.vbox(12)
        save = ui.Card(title="Save this tree")
        row = ui.hbox(8)
        self.name_entry = Gtk.Entry(placeholder_text="Build name")
        self.name_entry.set_hexpand(True)
        self.name_entry.connect("activate", lambda *_: self._save_build())
        row.append(self.name_entry)
        row.append(ui.button("Save", self._save_build, kind="primary", icon_name="document-save-symbolic"))
        save.add(row)
        if self.storage_error:
            save.add(ui.Banner("Saved builds are unavailable: " + self.storage_error, "warning"))
        box.append(save)

        self.saved_card = ui.Card(title="Saved builds")
        self.saved_box = ui.vbox(6)
        self.saved_card.add(self.saved_box)
        box.append(self.saved_card)

        share = ui.Card(title="Share", subtitle="Code for OpenExile, or JSON")
        self.code_label = ui.label("", "mt-mono mt-caption", wrap=True, selectable=True)
        self.code_label.set_wrap_mode(Pango.WrapMode.CHAR)
        share.add(ui.well(self.code_label))
        buttons = ui.hbox(8)
        buttons.append(ui.CopyButton(lambda: self.alloc.to_code() if self.alloc else "", "Copy code"))
        buttons.append(ui.button("Export JSON…", self._export_json, icon_name="document-save-as-symbolic"))
        share.add(buttons)
        box.append(share)

        imp = ui.Card(title="Import", subtitle="OpenExile code, JSON, Path of Building code or node ids")
        self.import_view = Gtk.TextView()
        self.import_view.set_wrap_mode(Gtk.WrapMode.CHAR)
        self.import_view.set_size_request(-1, 90)
        self.import_view.set_monospace(True)
        imp.add(ui.scrolled(self.import_view, css="mt-textframe", min_height=90, max_height=160))
        self.import_notice = ui.vbox(4)
        imp.add(self.import_notice)
        buttons = ui.hbox(8)
        buttons.append(ui.button("Import", self._import_text, kind="primary", icon_name="document-open-symbolic"))
        buttons.append(ui.button("From file…", self._import_file, icon_name="folder-open-symbolic"))
        imp.add(buttons)
        box.append(imp)
        return box

    def _game_tab(self) -> Gtk.Widget:
        box = ui.vbox(12)
        card = ui.Card(title="GGG Build Planner",
                       subtitle="Import build planner files into the game's BuildPlanner folder")
        self.folder_pill = ui.status_pill("Looking for the game folder…", "neutral")
        card.add(self.folder_pill)
        self.folder_label = ui.label("", "mt-mono mt-caption", wrap=True, selectable=True)
        card.add(self.folder_label)
        drop = ui.vbox(4, css="mt-well")
        drop.set_size_request(-1, 92)
        drop.set_valign(Gtk.Align.START)
        title = ui.label("Drop build planner file here", "mt-h3", xalign=0.5)
        drop.append(title)
        drop.append(ui.label("or use Upload Build Planner File", "mt-caption mt-muted", xalign=0.5))
        self.drop_status = ui.label("No file selected", "mt-caption mt-dim", xalign=0.5)
        drop.append(self.drop_status)
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect("drop", self._files_dropped)
        drop.add_controller(target)
        card.add(drop)
        buttons = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=6, row_spacing=6,
                              max_children_per_line=3)
        buttons.append(ui.button("Upload Build Planner File", self._upload_build_files, kind="primary", small=True))
        buttons.append(ui.button("Open Folder", self._open_planner_folder, small=True))
        buttons.append(ui.button("Choose folder…", self._choose_planner_folder, small=True))
        card.add(buttons)
        card.add(ui.label("Imported build planner files", "mt-kicker"))
        self.build_files_box = ui.vbox(4)
        card.add(self.build_files_box)
        card.add(ui.caption("In game: Passive Skills > Build Planner lists these files. "
                            "OpenExile copies them; it does not read or change their contents."))
        box.append(card)

        links = ui.Card(title="Planner links")
        for title, url, detail in PLANNER_LINKS:
            links.add(link_row(lambda: self, title, url, detail))
        box.append(links)
        self.planner_folder: Optional[PlannerFolder] = None
        self._refresh_planner_folder()
        return box

    def _guide_tab(self) -> Gtk.Widget:
        box = ui.vbox(12)
        self.guide_card = ui.Card(title="Atlas subtrees")
        self.guide_box = ui.vbox(10)
        self.guide_card.add(self.guide_box)
        box.append(self.guide_card)
        links = ui.Card(title="Atlas guides")
        for title, url, detail in ATLAS_LINKS:
            links.add(link_row(lambda: self, title, url, detail))
        box.append(links)
        self._fill_guides()
        return box

    def _fill_guides(self):
        ui.clear(self.guide_box)
        tree = self.tree
        for sub in tree.subtrees:
            if self.subtree_filter not in ("All", sub.name):
                continue
            colour, summary, url = SUBTREE_INFO.get(sub.name, (DEFAULT_SUBTREE_COLOR, "", ""))
            block = ui.vbox(4)
            head = ui.hbox(8)
            dot = Gtk.DrawingArea()
            dot.set_size_request(12, 12)
            dot.set_valign(Gtk.Align.CENTER)
            dot.set_draw_func(lambda _a, cr, w, h, c=colour: (cr.arc(w / 2, h / 2, min(w, h) / 2, 0, 2 * math.pi),
                                                              cr.set_source_rgba(*_rgba(c)), cr.fill()))
            head.append(dot)
            name = ui.label(sub.name, "mt-h3")
            name.set_hexpand(True)
            head.append(name)
            head.append(ui.button("Show", lambda s=sub.name: self._show_subtree(s), small=True, kind="flat"))
            if url:
                head.append(ui.icon_button("web-browser-symbolic", lambda u=url: open_uri(self, u), f"Open {url}", small=True))
            block.append(head)
            if summary:
                block.append(ui.label(summary, "mt-muted", wrap=True))
            keystones = sorted(tree.nodes[n].name for n in sub.nodes if n in tree.nodes and tree.nodes[n].is_keystone)
            counts = sum(1 for n in sub.nodes if n in tree.nodes and tree.nodes[n].is_notable)
            block.append(ui.label(f"{len(sub.nodes)} nodes · {counts} notables · {len(keystones)} keystones",
                                  "mt-caption mt-dim"))
            if keystones:
                block.append(ui.label("Keystones: " + ", ".join(keystones), "mt-caption", wrap=True))
            self.guide_box.append(block)

    # ---- state sync
    def _visible(self) -> frozenset:
        if self.passive:
            return visible_nodes(self.tree, self.alloc.ascendancy.id if self.alloc.ascendancy else None)
        return visible_nodes(self.tree)

    def _asc_options(self) -> list:
        opts = [("", "No ascendancy")]
        if self.alloc is not None and self.alloc.class_name:
            opts += [(a.name, a.name) for a in self.tree.ascendancies(self.alloc.class_name)]
        return opts

    def _sync_all(self):
        self._sync_controls()
        self.canvas.set_visible_ids(self._visible())
        self._sync_points()
        self._sync_problems()
        self._sync_stats()
        self._sync_inspector()
        self._sync_saved()
        self._sync_code()
        self.undo_btn.set_sensitive(self.history.can_undo)

    def _sync_controls(self):
        if not self.passive:
            return
        self._syncing = True
        try:
            if self.alloc.class_name:
                self.class_dd.set_value(self.alloc.class_name)
            self.asc_dd.set_options(self._asc_options(), self.alloc.ascendancy_name or "")
        finally:
            self._syncing = False

    def _sync_points(self):
        if self.passive:
            pts = self.alloc.points(level=self.level)
            left = pts.passive_left
            note = (f"{left} left at level {self.level}" if left is not None and left >= 0
                    else f"{-left} over the level {self.level} limit" if left is not None else None)
            self.tile_passive.update(f"{pts.passive} / {pts.passive_limit}", note=note)
            if left is not None and left < 0:
                self.tile_passive.note_label.add_css_class("mt-down")
            self.tile_asc.update(f"{pts.ascendancy} / {pts.ascendancy_limit}",
                                 note=self.alloc.ascendancy_name or "Choose an ascendancy")
            self.tile_ws1.update(f"{pts.weapon_set_1} / {pts.weapon_set_limit}")
            self.tile_ws2.update(f"{pts.weapon_set_2} / {pts.weapon_set_limit}",
                                 note=f"{pts.jewel_sockets} jewel socket{'s' if pts.jewel_sockets != 1 else ''}")
        else:
            pts = self.alloc.points()
            self.tile_total.update(str(pts.total), note="Atlas points spent (roots are free)")
            ui.clear(self.subtree_rows)
            for sub in self.tree.subtrees:
                count = pts.by_subtree.get(sub.name, pts.by_subtree.get(sub.id, 0))
                row = ui.hbox(8)
                swatch = ui.label("●", css=None)
                swatch.set_markup(f"<span foreground='{subtree_color(sub.name)}'>●</span>")
                row.append(swatch)
                name = ui.label(sub.name)
                name.set_hexpand(True)
                row.append(name)
                row.append(ui.label(str(count), "mt-numeric mt-strong" if count else "mt-numeric mt-dim"))
                self.subtree_rows.append(row)

    def _sync_problems(self):
        ui.clear(self.problems_box)
        problems = self.alloc.validate(level=self.level if self.passive else None)
        if not problems:
            self.problems_box.append(ui.status_pill("Tree is valid", "success"))
            return
        for problem in problems[:8]:
            kind = "warning" if problem.code in ("over-budget", "unknown-node") else "error"
            self.problems_box.append(ui.Banner(problem.message, kind))
        if len(problems) > 8:
            self.problems_box.append(ui.caption(f"{len(problems) - 8} more"))

    def _sync_stats(self):
        ui.clear(self.stats_box)
        sums = summarise_stats(line for _node, line in self.alloc.stat_lines())
        if not sums:
            self.stats_box.append(ui.label("Allocate passives to see their combined stats.", "mt-muted", wrap=True))
            return
        for item in sums[:60]:
            row = ui.hbox(8)
            text = ui.label(item.text, wrap=True)
            text.set_hexpand(True)
            row.append(text)
            if item.count > 1:
                row.append(ui.label(f"×{item.count}", "mt-caption mt-dim"))
            self.stats_box.append(row)
        if len(sums) > 60:
            self.stats_box.append(ui.caption(f"{len(sums) - 60} more lines"))

    def _sync_code(self):
        code = self.alloc.to_code()
        self.code_label.set_text(code if len(code) < 400 else code[:400] + "…")

    def _sync_saved(self):
        ui.clear(self.saved_box)
        if self.library is None:
            self.saved_box.append(ui.label("Saved builds need the database.", "mt-muted"))
            return
        try:
            builds = self.library.list(self.kind)
        except sqlite3.Error as exc:
            self.saved_box.append(ui.Banner(f"Could not read saved builds: {exc}", "error"))
            return
        if not builds:
            self.saved_box.append(ui.label("No saved trees yet. Name this one and press Save.", "mt-muted", wrap=True))
            return
        for saved in builds:
            row = ui.hbox(6)
            text = ui.vbox(1)
            text.set_hexpand(True)
            text.append(ui.label(saved.name, "mt-strong", ellipsize=True))
            text.append(ui.label(f"{saved.summary} · {ui.format_since(saved.updated)}", "mt-caption mt-muted",
                                 ellipsize=True))
            row.append(text)
            row.append(ui.button("Load", lambda s=saved: self._load_build(s), small=True))
            row.append(ui.icon_button("user-trash-symbolic", lambda s=saved: self._delete_build(s),
                                      f"Delete {saved.name}", small=True))
            self.saved_box.append(row)

    def _sync_inspector(self):
        ui.clear(self.inspect_body)
        node = self.focus or self.selected
        if node is None:
            hint = ("Hover a passive to inspect it. Click to allocate it with the cheapest path; "
                    "click an allocated passive or right-click to remove it.")
            self.inspect_body.append(ui.label(hint, "mt-muted", wrap=True))
            return
        node = self.alloc.node(node.id)
        head = ui.hbox(8)
        name = ui.label(node.name or node_kind_label(node), "mt-h3", wrap=True)
        name.set_hexpand(True)
        head.append(name)
        badge_kind = "accent" if node.is_keystone else "info" if node.is_notable else "neutral"
        head.append(ui.badge(node_kind_label(node), badge_kind))
        self.inspect_body.append(head)
        if not self.passive:
            sub = subtree_name(self.tree, node)
            if sub:
                self.inspect_body.append(ui.label(sub, "mt-caption mt-gold"))
        elif node.is_ascendancy:
            asc = next((a for a in self.tree.ascendancies() if node.id in a.nodes), None)
            if asc:
                self.inspect_body.append(ui.label(asc.name, "mt-caption mt-gold"))
        for line in node.stats:
            self.inspect_body.append(ui.label(line, wrap=True))
        if node.granted_skill:
            self.inspect_body.append(ui.label(f"Grants skill: {node.granted_skill}", "mt-gold", wrap=True))
        for line in node.reminder:
            self.inspect_body.append(ui.label(line, "mt-caption mt-dim", wrap=True))
        if node.flavour:
            self.inspect_body.append(ui.label(node.flavour, "mt-caption mt-muted", wrap=True))
        state = ui.label("", "mt-caption", wrap=True)
        if node.id in self.alloc.nodes:
            if node.id in self.alloc.starts:
                state.set_text("Starting node")
            else:
                deps = self.alloc.dependents(node.id)
                state.set_text("Allocated" + (f" · removing it also removes {len(deps)}" if deps else ""))
                state.add_css_class("mt-success")
        else:
            try:
                path = self.alloc.path_to(node.id)
                state.set_text(f"Click to allocate · {len(path)} point{'s' if len(path) != 1 else ''}")
            except T.AllocationError as exc:
                state.set_text(str(exc))
                state.add_css_class("mt-down")
        self.inspect_body.append(state)
        if self.passive and node.attribute and node.id in self.alloc.nodes:
            current = self.alloc.attributes.get(node.id)
            seg = ui.SegmentedControl([("str", "Str"), ("dex", "Dex"), ("int", "Int")],
                                      ["str", "dex", "int"].index(current) if current in ("str", "dex", "int") else 0,
                                      lambda v, n=node.id: self._set_attribute(n, v))
            self.inspect_body.append(ui.form_row("Attribute", seg))
        if self.passive and node.recipe:
            names = ", ".join(self.tree.emotion_name(e) for e in node.recipe)
            self.inspect_body.append(ui.label(f"Instil: {names}", "mt-caption mt-dim", wrap=True))
        self.inspect_body.append(ui.label(f"Node id {node.id}", "mt-caption mt-dim", selectable=True))

    # ---- user actions
    def _changed(self, before: dict, *, refit=False):
        if before != self.alloc.to_dict():
            self.history.push(before)
        self.canvas.set_allocation(self.alloc)
        if refit:
            self.canvas.set_visible_ids(self._visible())
        self._sync_points()
        self._sync_problems()
        self._sync_stats()
        self._sync_inspector()
        self._sync_code()
        self.undo_btn.set_sensitive(self.history.can_undo)
        self._persist()

    def _node_clicked(self, node: T.Node, button: int):
        before = self.alloc.to_dict()
        self.selected = node
        try:
            if button == 3 or node.id in self.alloc.nodes:
                if node.id in self.alloc.starts:
                    ui.toast(self, "Starting nodes cannot be removed", "warning")
                    return
                removed = self.alloc.deallocate(node.id)
                if len(removed) > 1:
                    ui.toast(self, f"Removed {len(removed)} passives", "info")
            else:
                weapon = self.weapon_seg.value if self.passive else 0
                try:
                    self.alloc.allocate(node.id, weapon_set=weapon or 0)
                except T.AllocationError as exc:
                    if exc.code == "weapon-set":
                        self.alloc.allocate(node.id)
                    else:
                        raise
        except T.AllocationError as exc:
            ui.toast(self, str(exc), "warning")
            self._sync_inspector()
            return
        self._changed(before)

    def _node_hovered(self, node: Optional[T.Node]):
        self.focus = node
        self._sync_inspector()

    def _set_attribute(self, node_id: int, value: str):
        before = self.alloc.to_dict()
        try:
            self.alloc.set_attribute(node_id, value)
        except T.AllocationError as exc:
            ui.toast(self, str(exc), "warning")
            return
        self._changed(before)

    def _class_changed(self, name):
        if self._syncing or self.alloc is None or name == self.alloc.class_name:
            return
        self.set_class(name, None)

    def _asc_changed(self, name):
        if self._syncing or self.alloc is None or (name or None) == self.alloc.ascendancy_name:
            return
        before = self.alloc.to_dict()
        try:
            dropped = self.alloc.set_ascendancy(name or None)
        except T.AllocationError as exc:
            ui.toast(self, str(exc), "error")
            return
        if dropped:
            ui.toast(self, f"Removed {len(dropped)} passives of the previous ascendancy", "info")
        self._changed(before, refit=True)
        if name:
            self._jump_ascendancy()

    def set_class(self, class_name: str, ascendancy: Optional[str]):
        """Switch class (and ascendancy); used by the dropdowns and the Ascendancy picker."""
        before = self.alloc.to_dict()
        try:
            dropped = []
            if class_name != self.alloc.class_name:
                dropped += self.alloc.set_class(class_name)
            if (ascendancy or None) != self.alloc.ascendancy_name:
                dropped += self.alloc.set_ascendancy(ascendancy or None)
        except T.AllocationError as exc:
            ui.toast(self, str(exc), "error")
            return
        if dropped:
            ui.toast(self, f"Removed {len(dropped)} passives that no longer connect", "info")
        self._sync_controls()
        self._changed(before, refit=True)
        start = self.alloc.cls.start_node if self.alloc.cls else None
        if start:
            self.canvas.focus_node(start, scale=max(self.canvas.vp.scale, 0.09))

    def apply_request(self):
        req = self._kv_get("passive.request")
        if not isinstance(req, dict):
            return
        self._kv_set("passive.request", None)
        if isinstance(req.get("allocation"), dict):
            self.load_allocation(req["allocation"], req.get("label") or "")
            return
        cls = req.get("class")
        if cls and self.tree.get_class(cls):
            self.set_class(cls, req.get("ascendancy"))
            if req.get("ascendancy"):
                self._jump_ascendancy()

    def load_allocation(self, doc: dict, label: str = "") -> bool:
        """Replace the planner's tree with an exported allocation document (``Allocation.to_dict()``),
        e.g. the tree of an imported build. The previous tree goes on the undo stack. Returns False (with
        a toast) when the document cannot be read."""
        try:
            alloc = T.Allocation.from_dict(self.tree, doc)
        except (T.TreeError, ValueError, TypeError) as exc:
            ui.toast(self, f"Could not load the tree: {exc}", "error")
            return False
        before = self.alloc.to_dict()
        self.alloc = alloc
        self.history.push(before)
        self.canvas.set_allocation(alloc)
        self.canvas.set_visible_ids(self._visible())
        self._sync_all()
        self.canvas.fit(self.alloc.nodes or None)
        self._persist()
        ui.toast(self, f"Loaded {label or 'the tree'} ({len(alloc.nodes)} nodes). Undo restores your previous tree.", "info")
        return True

    def _jump_ascendancy(self):
        if not self.passive or self.alloc.ascendancy is None:
            ui.toast(self, "Choose an ascendancy first", "info")
            return
        self.canvas.fit(self.alloc.ascendancy.nodes)
        self.canvas.fit_ids = None

    def _subtree_changed(self, name):
        self.subtree_filter = name
        self._fill_guides()
        self._show_subtree(name, set_dropdown=False)

    def _show_subtree(self, name, set_dropdown=True):
        if set_dropdown and self.subtree_dd.get_value() != name:
            self.subtree_dd.set_value(name)
            return
        sub = self.tree.subtree(name) if name != "All" else None
        self.canvas.fit(sub.nodes if sub else None)
        self.canvas.fit_ids = None

    def _level_changed(self, value):
        self.level = int(value)
        self._kv_set("passive.level", self.level)
        self._sync_points()
        self._sync_problems()

    def _search_changed(self, text):
        text = (text or "").strip()
        self.selected_result = None
        ui.clear(self.results_box)
        if len(text) < 2:
            self.canvas.set_search(())
            self.results_card.set_visible(False)
            self.search_count.set_text("")
            return
        asc = self.alloc.ascendancy.id if self.passive and self.alloc.ascendancy else None
        visible = self.canvas.visible_ids
        found = [n for n in self.tree.search(text, limit=400) if n.id in visible]
        if self.passive and asc:
            found += [n for n in self.tree.search(text, ascendancy=asc, limit=50) if n.id in visible and n not in found]
        self.canvas.set_search(n.id for n in found)
        self.search_count.set_text(f"{len(found)} match{'es' if len(found) != 1 else ''}")
        self.results_card.set_visible(True)
        if not found:
            self.results_box.append(ui.label(f"Nothing matches “{text}”.", "mt-muted", wrap=True))
            return
        for node in found[:40]:
            btn = Gtk.Button()
            btn.add_css_class("flat")
            inner = ui.hbox(8)
            label = ui.label(node.name or node_kind_label(node), "mt-gold" if node.id in self.alloc.nodes else None,
                             ellipsize=True)
            label.set_hexpand(True)
            inner.append(label)
            inner.append(ui.label(node_kind_label(node), "mt-caption mt-dim"))
            btn.set_child(inner)
            btn.set_tooltip_text("\n".join(node.stats) or None)
            btn.connect("clicked", lambda _b, n=node: self._goto(n))
            self.results_box.append(btn)
        if len(found) > 40:
            self.results_box.append(ui.caption(f"{len(found) - 40} more highlighted on the tree"))

    def _search_activate(self, text):
        hits = sorted(self.canvas.search_ids)
        if hits:
            found = self.tree.search(text, limit=1)
            self._goto(found[0] if found and found[0].id in self.canvas.visible_ids else self.tree.nodes[hits[0]])

    def _goto(self, node: T.Node):
        self.selected = node
        self.canvas.focus_node(node.id, scale=max(self.canvas.vp.scale, 0.3))
        self._sync_inspector()

    def undo(self):
        snapshot = self.history.pop()
        if snapshot is None:
            return
        try:
            self.alloc = T.Allocation.from_dict(self.tree, snapshot)
        except T.TreeError as exc:
            ui.toast(self, f"Undo failed: {exc}", "error")
            return
        self.canvas.set_allocation(self.alloc)
        self._sync_all()
        self._persist()

    def _confirm_reset(self):
        if len(self.alloc.nodes - set(self.alloc.starts)) == 0:
            return
        ui.confirm(self, "Reset the tree?", "Every allocated passive is removed. Undo brings them back.",
                   self._reset, confirm_label="Reset", destructive=True)

    def _reset(self):
        before = self.alloc.to_dict()
        self.alloc.reset()
        self._changed(before)

    def _page_key(self, _ctrl, keyval, _code, state):
        if state & Gdk.ModifierType.CONTROL_MASK and Gdk.keyval_name(keyval) in ("z", "Z"):
            self.undo()
            return True
        if state & Gdk.ModifierType.CONTROL_MASK and Gdk.keyval_name(keyval) in ("f", "F"):
            self.search.grab_focus()
            return True
        return False

    # ---- library
    def _save_build(self):
        if self.library is None:
            ui.toast(self, "Saved builds are unavailable", "error")
            return
        name = self.name_entry.get_text().strip()
        if not name:
            if self.passive:
                name = f"{self.alloc.ascendancy_name or self.alloc.class_name or 'Build'} {time.strftime('%d %b %H:%M')}"
            else:
                name = f"Atlas {time.strftime('%d %b %H:%M')}"
        try:
            saved = self.library.save(self.kind, name, self.alloc.to_dict())
        except (ValueError, sqlite3.Error) as exc:
            self.name_entry.add_css_class("error")
            ui.toast(self, str(exc), "error")
            return
        self.name_entry.remove_css_class("error")
        self.name_entry.set_text("")
        self._sync_saved()
        ui.toast(self, f"Saved “{saved.name}”", "success")

    def _load_build(self, saved: SavedBuild):
        before = self.alloc.to_dict()
        try:
            self.alloc = T.Allocation.from_dict(self.tree, saved.doc)
        except T.TreeError as exc:
            ui.toast(self, f"Could not load {saved.name}: {exc}", "error")
            return
        self.history.push(before)
        self._sync_all()
        self.canvas.set_allocation(self.alloc)
        self._persist()
        ui.toast(self, f"Loaded “{saved.name}”", "success")

    def _delete_build(self, saved: SavedBuild):
        def go():
            try:
                self.library.delete(saved.id)
            except sqlite3.Error as exc:
                ui.toast(self, str(exc), "error")
                return
            self._sync_saved()
            ui.toast(self, f"Deleted “{saved.name}”", "info")
        ui.confirm(self, "Delete saved tree?", f"“{saved.name}” will be removed.", go,
                   confirm_label="Delete", destructive=True)

    def _apply_import(self, text: str):
        ui.clear(self.import_notice)
        try:
            result = parse_import(self.tree, text)
        except BuildImportError as exc:
            self.import_notice.append(ui.Banner(str(exc), "error"))
            return
        before = self.alloc.to_dict()
        self.alloc = result.allocation
        self.history.push(before)
        self._sync_all()
        self.canvas.set_allocation(self.alloc)
        self._persist()
        problems = self.alloc.validate(level=self.level if self.passive else None)
        source = "OpenExile code" if result.source == "MultiTool code" else result.source
        msg = f"Imported {len(self.alloc.nodes)} nodes via {source}"
        self.import_notice.append(ui.Banner(msg, "success" if not problems else "warning",
                                            detail="\n".join(result.notes) or None))
        if problems:
            self.import_notice.append(ui.caption(f"{len(problems)} problem(s): see Checks on the Build tab."))

    def _import_text(self):
        buf = self.import_view.get_buffer()
        self._apply_import(buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))

    def _file_dialog(self, title: str) -> Optional[Any]:
        try:
            return Gtk.FileDialog(title=title, modal=True)
        except (AttributeError, TypeError):
            ui.toast(self, "File dialogs need GTK 4.10 or newer", "error")
            return None

    def _parent_window(self):
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    def _import_file(self):
        dialog = self._file_dialog("Import tree")
        if dialog is None:
            return

        def done(dlg, result):
            try:
                gfile = dlg.open_finish(result)
            except GLib.Error:
                return
            path = gfile.get_path() if gfile else None
            if not path:
                return
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")[:2_000_000]
            except OSError as exc:
                ui.toast(self, f"Could not read {path}: {exc}", "error")
                return
            buf = self.import_view.get_buffer()
            buf.set_text(text[:20000])
            self._apply_import(text)

        dialog.open(self._parent_window(), None, done)

    def _export_json(self):
        dialog = self._file_dialog("Export tree as JSON")
        if dialog is None:
            return
        base = (self.alloc.ascendancy_name or self.alloc.class_name or "atlas").lower().replace(" ", "-")
        dialog.set_initial_name(f"{base}-tree.json")

        def done(dlg, result):
            try:
                gfile = dlg.save_finish(result)
            except GLib.Error:
                return
            path = gfile.get_path() if gfile else None
            if not path:
                return
            try:
                storage.atomic_write_json(path, self.alloc.to_dict())
            except OSError as exc:
                ui.toast(self, f"Could not write {path}: {exc}", "error")
                return
            ui.toast(self, f"Exported to {Path(path).name}", "success")

        dialog.save(self._parent_window(), None, done)

    # ---- in-game Build Planner folder
    def _refresh_planner_folder(self):
        custom = self._kv_get("passive.planner_dir") or None
        self.folder_pill.set_status("Looking for the game folder…", "neutral")
        ui.run_async(lambda: resolve_planner_folder(custom), self._planner_folder_found,
                     lambda exc: self._planner_folder_found(PlannerFolder(None, "none", str(exc))))

    def _planner_folder_found(self, folder: PlannerFolder):
        self.planner_folder = folder
        if folder.path is None:
            self.folder_pill.set_status("Game folder not found", "warning")
            self.folder_label.set_text(folder.message)
        else:
            exists = folder.path.is_dir()
            self.folder_pill.set_status("Target folder ready" if exists else "Folder will be created on import",
                                        "success" if exists else "info")
            self.folder_label.set_text(f"Target folder: {folder.path}")
        self._sync_build_files()

    def _sync_build_files(self):
        ui.clear(self.build_files_box)
        folder = self.planner_folder.path if self.planner_folder else None
        files = list_build_files(folder)
        if not files:
            self.build_files_box.append(ui.label("None yet." if folder else "Choose the folder first.", "mt-muted"))
            return
        for item in files[:20]:
            row = ui.hbox(6)
            name = ui.label("• " + item.name, ellipsize=True, tooltip=str(item.path))
            name.set_hexpand(True)
            row.append(name)
            row.append(ui.label(ui.format_datetime(item.modified, "%Y-%m-%d %H:%M"), "mt-caption mt-dim"))
            self.build_files_box.append(row)

    def _install_files(self, paths: list[str]):
        folder = self.planner_folder.path if self.planner_folder else None
        if folder is None:
            ui.toast(self, "Choose the BuildPlanner folder first", "warning")
            return
        done, errors = [], []
        for path in paths:
            try:
                install_build_file(path, folder)
                done.append(Path(path).name)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        if done:
            self.drop_status.set_text(f"Imported {', '.join(done)}")
            ui.toast(self, f"Imported {len(done)} build planner file{'s' if len(done) != 1 else ''}", "success")
        if errors:
            self.drop_status.set_text(errors[0])
            ui.toast(self, errors[0], "error")
        self._planner_folder_found(self.planner_folder)

    def _files_dropped(self, _target, value, _x, _y):
        try:
            files = value.get_files()
        except AttributeError:
            return False
        self._install_files([f.get_path() for f in files if f.get_path()])
        return True

    def _upload_build_files(self):
        dialog = self._file_dialog("Upload Build Planner File")
        if dialog is None:
            return
        filt = Gtk.FileFilter()
        filt.set_name("Build Planner files (*.build)")
        filt.add_pattern("*.build")
        filt.add_pattern("*.BUILD")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filt)
        dialog.set_filters(filters)

        def done(dlg, result):
            try:
                files = dlg.open_multiple_finish(result)
            except GLib.Error:
                return
            paths = [files.get_item(i).get_path() for i in range(files.get_n_items())]
            self._install_files([p for p in paths if p])

        dialog.open_multiple(self._parent_window(), None, done)

    def _open_planner_folder(self):
        folder = self.planner_folder.path if self.planner_folder else None
        if folder is None:
            ui.toast(self, "No BuildPlanner folder yet", "warning")
            return
        target = folder if folder.is_dir() else folder.parent
        open_uri(self, Gio.File.new_for_path(str(target)).get_uri())

    def _choose_planner_folder(self):
        dialog = self._file_dialog("Choose the BuildPlanner folder")
        if dialog is None:
            return

        def done(dlg, result):
            try:
                gfile = dlg.select_folder_finish(result)
            except GLib.Error:
                return
            path = gfile.get_path() if gfile else None
            if path:
                self._kv_set("passive.planner_dir", path)
                self._refresh_planner_folder()

        dialog.select_folder(self._parent_window(), None, done)


def plan_ascendancy(ctx, class_name: str, ascendancy: Optional[str]) -> None:
    """Hand a class / ascendancy choice to the Build Planner and open it."""
    planner = _LIVE_PLANNERS.get(id(ctx))
    if planner is not None and planner.alloc is not None:
        planner.set_class(class_name, ascendancy)
        if ascendancy:
            planner._jump_ascendancy()
    else:
        try:
            storage.KV(ctx.db, "trees").set("passive.request", {"class": class_name, "ascendancy": ascendancy})
        except Exception as exc:
            print(f"trees: could not hand over the class choice: {exc}")
    ctx.open_tool("Build Planner")


def plan_allocation(ctx, doc: dict, label: str = "") -> None:
    """Hand a whole tree (``Allocation.to_dict()`` document, e.g. an imported build's) to the Build
    Planner and open it. A planner that is already open loads it at once; otherwise it is picked up
    when the planner page is built."""
    planner = _LIVE_PLANNERS.get(id(ctx))
    if planner is not None and planner.alloc is not None:
        planner.load_allocation(doc, label)
    else:
        try:
            storage.KV(ctx.db, "trees").set("passive.request", {"allocation": doc, "label": label})
        except Exception as exc:
            print(f"trees: could not hand over the tree: {exc}")
    ctx.open_tool("Build Planner")


# ============================================================================== ascendancy picker

class ClassWheel(Gtk.DrawingArea):
    """Radial class / ascendancy picker. ``on_change(class_name, ascendancy_name | None)``;
    ``on_activate(class_name, ascendancy_name | None)`` on double click / Enter."""

    def __init__(self, tree: T.Tree, root: Path, on_change, on_activate):
        super().__init__()
        self.tree, self.root = tree, root
        self.on_change, self.on_activate = on_change, on_activate
        self.classes = picker_classes(tree)
        self.class_index: Optional[int] = None
        self.asc_index: Optional[int] = None
        self.hover_class: Optional[int] = None
        self.hover_asc: Optional[int] = None
        self.geom: dict = {}
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_size_request(460, 460)
        self.set_focusable(True)
        self.set_draw_func(self._draw)
        click = Gtk.GestureClick()
        click.connect("pressed", self._pressed)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_hover(None, None))
        self.add_controller(motion)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

    @property
    def current_class(self) -> Optional[T.ClassInfo]:
        return self.classes[self.class_index] if self.class_index is not None else None

    @property
    def current_asc(self) -> Optional[T.Ascendancy]:
        cls = self.current_class
        if cls is None or self.asc_index is None:
            return None
        ascs = cls.ascendancies
        return ascs[self.asc_index] if 0 <= self.asc_index < len(ascs) else None

    def select(self, class_name: Optional[str], asc_name: Optional[str] = None, *, notify: bool = True) -> None:
        self.class_index = next((i for i, c in enumerate(self.classes) if c.name == class_name), None)
        self.asc_index = None
        cls = self.current_class
        if cls is not None and asc_name:
            self.asc_index = next((i for i, a in enumerate(cls.ascendancies) if a.name == asc_name), None)
        self.queue_draw()
        if notify:
            self.on_change(cls.name if cls else None, self.current_asc.name if self.current_asc else None)

    # geometry
    def _layout(self, width: int, height: int) -> dict:
        cx, cy = width / 2, height / 2
        radius = max(120.0, min(width, height) / 2 - 18)
        ring = radius * 0.55
        medal = radius * 0.135
        angles = ring_angles(len(self.classes))
        centres = [ring_point(cx, cy, ring, a) for a in angles]
        inner, outer = radius * 0.76, radius * 0.995
        sectors = []
        if self.class_index is not None:
            count = len(self.classes[self.class_index].ascendancies)
            sectors = arc_sectors(angles[self.class_index], count, span=min(0.7, 2.6 / max(count, 1)))
        return {"cx": cx, "cy": cy, "radius": radius, "ring": ring, "medal": medal, "angles": angles,
                "centres": centres, "inner": inner, "outer": outer, "sectors": sectors}

    def _hit(self, x, y):
        g = self.geom
        if not g:
            return None, None
        asc = sector_hit(x, y, g["cx"], g["cy"], g["inner"], g["outer"], g["sectors"])
        if asc is not None:
            return self.class_index, asc
        cls = medallion_hit(x, y, g["centres"], g["medal"] * 1.15)
        return cls, None

    def _pressed(self, gesture, n_press, x, y):
        self.grab_focus()
        cls, asc = self._hit(x, y)
        if cls is None:
            dist = math.hypot(x - self.geom.get("cx", 0), y - self.geom.get("cy", 0))
            if self.geom and dist < self.geom["medal"] * 1.6 and n_press >= 2 and self.current_class:
                self._activate()
            return
        if asc is not None:
            self.asc_index = asc
        else:
            if cls != self.class_index:
                self.asc_index = None
            self.class_index = cls
        self.queue_draw()
        self._notify()
        if n_press >= 2:
            self._activate()

    def _motion(self, _ctrl, x, y):
        self._set_hover(*self._hit(x, y))

    def _set_hover(self, cls, asc):
        if (cls, asc) != (self.hover_class, self.hover_asc):
            self.hover_class, self.hover_asc = cls, asc
            self.set_cursor(Gdk.Cursor.new_from_name("pointer" if cls is not None else "default", None))
            self.queue_draw()

    def _notify(self):
        cls, asc = self.current_class, self.current_asc
        self.on_change(cls.name if cls else None, asc.name if asc else None)

    def _activate(self):
        cls, asc = self.current_class, self.current_asc
        if cls is not None:
            self.on_activate(cls.name, asc.name if asc else None)

    def _key(self, _ctrl, keyval, _code, _state):
        name = Gdk.keyval_name(keyval) or ""
        count = len(self.classes)
        if name in ("Right", "Left"):
            step = 1 if name == "Right" else -1
            self.class_index = 0 if self.class_index is None else (self.class_index + step) % count
            self.asc_index = None
        elif name in ("Up", "Down") and self.current_class is not None:
            n = len(self.current_class.ascendancies)
            if n:
                step = 1 if name == "Down" else -1
                self.asc_index = 0 if self.asc_index is None else (self.asc_index + step) % n
        elif name in ("Return", "KP_Enter", "space"):
            self._activate()
            return True
        elif name == "Escape":
            if self.asc_index is not None:
                self.asc_index = None
            elif self.class_index is not None:
                self.class_index = None
            else:
                return False
        else:
            return False
        self.queue_draw()
        self._notify()
        return True

    # drawing
    def _portrait(self, cr, surface, x, y, r, alpha=1.0):
        cr.save()
        cr.new_path()
        cr.arc(x, y, r, 0, 2 * math.pi)
        cr.clip()
        grad = cairo.RadialGradient(x, y - r * 0.2, r * 0.1, x, y, r)
        grad.add_color_stop_rgb(0, *ui.hex_to_rgb("#262422"))
        grad.add_color_stop_rgb(1, *ui.hex_to_rgb("#0c0c0b"))
        cr.set_source(grad)
        cr.paint()
        if surface is not None:
            w, h = surface.get_width(), surface.get_height()
            factor = (2.25 * r) / max(w, h)
            cr.translate(x - w * factor / 2, y - h * factor * 0.44)
            cr.scale(factor, factor)
            cr.set_source_surface(surface, 0, 0)
            cr.paint_with_alpha(alpha)
        cr.restore()

    def _draw(self, _area, cr, width, height):
        g = self.geom = self._layout(width, height)
        cx, cy, radius = g["cx"], g["cy"], g["radius"]
        # backdrop
        grad = cairo.RadialGradient(cx, cy, radius * 0.05, cx, cy, radius * 1.15)
        grad.add_color_stop_rgba(0, *ui.hex_to_rgb("#23211d"), 0.85)
        grad.add_color_stop_rgba(0.55, *ui.hex_to_rgb("#100f0e"), 0.9)
        grad.add_color_stop_rgba(1, *ui.hex_to_rgb("#0c0d0e"), 0.0)
        cr.set_source(grad)
        cr.arc(cx, cy, radius * 1.15, 0, 2 * math.pi)
        cr.fill()
        for frac, alpha in ((1.0, 0.55), (0.755, 0.35), (0.34, 0.45), (0.3, 0.2)):
            cr.new_path()
            cr.arc(cx, cy, radius * frac, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("bronze", alpha))
            cr.set_line_width(1.2)
            cr.stroke()
        for i in range(72):
            a = i * math.pi / 36
            r0 = radius * (0.975 if i % 3 else 0.955)
            cr.move_to(*ring_point(cx, cy, r0, a))
            cr.line_to(*ring_point(cx, cy, radius, a))
        cr.set_source_rgba(*_rgba("bronze", 0.45))
        cr.set_line_width(1)
        cr.stroke()
        # spokes
        for (mx, my) in g["centres"]:
            cr.move_to(*ring_point(cx, cy, radius * 0.34, math.atan2(my - cy, mx - cx)))
            cr.line_to(*ring_point(cx, cy, g["ring"] - g["medal"], math.atan2(my - cy, mx - cx)))
        cr.set_source_rgba(*_rgba("bronze", 0.35))
        cr.stroke()

        # ascendancy arcs
        cls = self.current_class
        if cls is not None:
            for index, (a0, a1) in enumerate(g["sectors"]):
                selected = index == self.asc_index
                hover = index == self.hover_asc and self.hover_class == self.class_index
                cr.new_path()
                cr.arc(cx, cy, g["outer"], a0, a1)
                cr.arc_negative(cx, cy, g["inner"], a1, a0)
                cr.close_path()
                fill = cairo.RadialGradient(cx, cy, g["inner"], cx, cy, g["outer"])
                top = "#5a4321" if selected else "#3a2e1e" if hover else "#231d15"
                fill.add_color_stop_rgba(0, *ui.hex_to_rgb(top), 0.97)
                fill.add_color_stop_rgba(1, *ui.hex_to_rgb("#0e0d0d"), 0.97)
                cr.set_source(fill)
                cr.fill_preserve()
                cr.set_source_rgba(*_rgba("gold_bright" if selected else "gold" if hover else "border_strong"))
                cr.set_line_width(2.4 if selected else 1.4)
                cr.stroke()
                asc = cls.ascendancies[index]
                mid = (a0 + a1) / 2
                tx, ty = ring_point(cx, cy, (g["inner"] + g["outer"]) / 2, mid)
                size = max(10.5, min(15.0, radius * 0.052))
                words = asc.name.split()
                lines = [asc.name] if len(asc.name) <= 13 or len(words) == 1 else \
                    [" ".join(words[:len(words) // 2]), " ".join(words[len(words) // 2:])]
                for li, text in enumerate(lines):
                    offset = (li - (len(lines) - 1) / 2) * size * 1.15
                    _text(cr, text, tx, ty + offset + size * 0.35, size,
                          _rgba("gold_bright" if selected or hover else "text"), bold=selected)
            # connector from class medallion to arc
            a = g["angles"][self.class_index]
            cr.move_to(*ring_point(cx, cy, g["ring"] + g["medal"] + 2, a))
            cr.line_to(*ring_point(cx, cy, g["inner"] - 2, a))
            cr.set_source_rgba(*_rgba("gold", 0.8))
            cr.set_line_width(2)
            cr.stroke()

        # class medallions
        for index, (klass, (mx, my), angle) in enumerate(zip(self.classes, g["centres"], g["angles"])):
            selected = index == self.class_index
            hover = index == self.hover_class and self.hover_asc is None
            r = g["medal"] * (1.12 if selected else 1.05 if hover else 1.0)
            if selected or hover:
                glow = cairo.RadialGradient(mx, my, r * 0.8, mx, my, r * 1.6)
                glow.add_color_stop_rgba(0, *ui.hex_to_rgb("#f6d79d"), 0.35 if selected else 0.18)
                glow.add_color_stop_rgba(1, *ui.hex_to_rgb("#f6d79d"), 0)
                cr.set_source(glow)
                cr.arc(mx, my, r * 1.6, 0, 2 * math.pi)
                cr.fill()
            dim = self.class_index is not None and not selected and not hover
            self._portrait(cr, load_portrait(class_portrait(self.root, klass.name)), mx, my, r, 0.55 if dim else 1.0)
            cr.new_path()
            cr.arc(mx, my, r, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("gold_bright" if selected else "gold" if hover else "bronze"))
            cr.set_line_width(3 if selected else 2)
            cr.stroke()
            cr.arc(mx, my, r + 4, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("bronze", 0.4))
            cr.set_line_width(1)
            cr.stroke()
            # name plate
            size = max(10.5, min(14.0, radius * 0.048))
            ly = my + r + size + 6
            _text(cr, klass.name.upper(), mx, ly, size, _rgba("gold_bright" if selected else "text" if not dim else "dim"),
                  bold=True)

        # centre medallion
        cr_r = radius * 0.3
        if cls is not None:
            self._portrait(cr, load_portrait(class_portrait(self.root, cls.name)), cx, cy, cr_r, 1.0)
            shade = cairo.LinearGradient(cx, cy, cx, cy + cr_r)
            shade.add_color_stop_rgba(0, 0, 0, 0, 0)
            shade.add_color_stop_rgba(1, 0, 0, 0, 0.85)
            cr.save()
            cr.arc(cx, cy, cr_r, 0, 2 * math.pi)
            cr.clip()
            cr.set_source(shade)
            cr.paint()
            cr.restore()
            asc = self.current_asc
            _text(cr, (asc.name if asc else cls.name), cx, cy + cr_r * 0.62, max(13, radius * 0.06),
                  _rgba("gold_bright"), bold=True)
            _text(cr, cls.name if asc else "Choose an ascendancy", cx, cy + cr_r * 0.84,
                  max(10, radius * 0.036), _rgba("muted"), serif=False)
        else:
            cr.arc(cx, cy, cr_r, 0, 2 * math.pi)
            cr.set_source_rgba(*_rgba("#0c0d0e", 0.6))
            cr.fill()
            _text(cr, "CLASS WHEEL", cx, cy - 4, max(14, radius * 0.065), _rgba("gold_bright"), bold=True)
            _text(cr, "Choose a class", cx, cy + max(16, radius * 0.07), max(10, radius * 0.038), _rgba("muted"),
                  serif=False)
        cr.new_path()
        cr.arc(cx, cy, cr_r, 0, 2 * math.pi)
        cr.set_source_rgba(*_rgba("gold"))
        cr.set_line_width(2.5)
        cr.stroke()


class AscendancyPage(Gtk.Box):
    """BLD-05 Class Ascendancy Picker."""

    def __init__(self, ctx):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.ctx = ctx
        self.tree: Optional[T.Tree] = None
        self.preview: Optional[TreeCanvas] = None
        self.token = ui.Token()
        try:
            self.kv = storage.KV(ctx.db, "trees")
        except Exception:
            self.kv = None
        self.states = ui.StateStack()
        self.states.set_vexpand(True)
        self.append(self.states)
        self.states.show_loading("Loading classes and ascendancies…", "Bundled offline snapshot")
        self.connect("destroy", lambda *_: self.token.cancel())
        self._load()

    def _load(self):
        ui.run_async(lambda: T.load(T.PASSIVE), self._loaded,
                     lambda exc: self.states.show_error("Class data could not be loaded", str(exc), on_retry=self._load,
                                                        detail="Refresh the snapshot with: python3 dev/fetch_trees.py"),
                     token=self.token.renew())

    def _loaded(self, tree: T.Tree):
        self.tree = tree
        content = ui.vbox(10)
        bar = ui.Toolbar()
        hint = ui.hbox(6)
        hint.append(ui.label("Open anywhere with", "mt-caption mt-muted"))
        hint.append(ui.shortcut(self._hotkey_label()))
        hint.append(ui.label("· arrows move · Enter plans · Esc steps back", "mt-caption mt-muted"))
        bar.add(hint)
        bar.add_end(ui.label(f"Offline snapshot · patch {tree.version} · {ui.format_since(tree.fetched_at)}",
                             "mt-caption mt-dim"))
        content.append(bar)
        self.wheel = ClassWheel(tree, Path(self.ctx.root), self._changed, self._plan)
        wheel_frame = ui.vbox(0)
        wheel_frame.append(self.wheel)
        self.details = ui.vbox(12)
        ui.set_margins(self.details, 2, 6, 12, 4)
        pane = ui.TwoPane(self.details, wheel_frame, side_width=400, side_end=True)
        content.append(pane)
        self.states.set_content(content)
        self.states.show_content()
        last = self.kv.get("ascendancy.last", None) if self.kv else None
        if isinstance(last, dict) and tree.get_class(last.get("class") or ""):
            self.wheel.select(last.get("class"), last.get("ascendancy"))
        else:
            self._changed(None, None)
        self.wheel.grab_focus()

    def _hotkey_label(self) -> str:
        try:
            from core.commands import registry
            return registry().label("ascendancy.picker") or "Shift+K"
        except Exception:
            return "Shift+K"

    def _changed(self, class_name: Optional[str], asc_name: Optional[str]):
        if self.kv is not None and class_name:
            try:
                self.kv.set("ascendancy.last", {"class": class_name, "ascendancy": asc_name})
            except Exception:
                pass
        ui.clear(self.details)
        tree = self.tree
        if class_name is None:
            intro = ui.Card(title="Choose your class", kind="accent")
            intro.add(ui.label("Pick a class on the wheel to see its ascendancies, their key passives and a preview "
                               "of each ascendancy tree. Double-click or press Enter to plan it in the Build Planner.",
                               "mt-muted", wrap=True))
            self.details.append(intro)
            overview = ui.Card(title="Classes")
            for cls in picker_classes(tree):
                row = ui.hbox(8)
                btn = ui.button(cls.name, lambda c=cls.name: self.wheel.select(c), kind="flat", small=True)
                row.append(btn)
                row.append(ui.label(", ".join(a.name for a in cls.ascendancies), "mt-caption mt-muted", wrap=True))
                overview.add(row)
            self.details.append(overview)
            self._links()
            return
        cls = tree.get_class(class_name)
        asc = tree.ascendancy(asc_name) if asc_name else None
        head = ui.Card(kind="accent")
        head.add(ui.kicker(cls.name if asc else "Class"))
        head.add(ui.heading(asc.name if asc else cls.name, 1))
        text = (asc.description if asc else cls.description) or ""
        if text:
            head.add(ui.label(text, "mt-muted", wrap=True))
        actions = ui.hbox(8)
        actions.append(ui.button("Plan in Build Planner", lambda: self._plan(cls.name, asc.name if asc else None),
                                 kind="primary", icon_name="go-next-symbolic"))
        head.add(actions)
        self.details.append(head)

        if asc is None:
            stats = ui.Card(title="Starting attributes")
            for name, value in class_attributes(cls):
                stats.add(ui.stat_row(name, str(value)))
            self.details.append(stats)
            ascs = ui.Card(title="Ascendancies", subtitle="Pick one on the outer ring")
            for a in cls.ascendancies:
                block = ui.vbox(2)
                block.append(ui.button(a.name, lambda n=a.name: self.wheel.select(cls.name, n), kind="flat", small=True))
                if a.description:
                    block.append(ui.label(a.description, "mt-caption mt-muted", wrap=True))
                notable_names = [n.name for n in ascendancy_key_nodes(tree, a)][:6]
                if notable_names:
                    block.append(ui.label(" · ".join(notable_names), "mt-caption", wrap=True))
                ascs.add(block)
            self.details.append(ascs)
        else:
            preview_card = ui.Card(title="Ascendancy tree", kind="flush")
            alloc = tree.new_allocation(cls.name, asc.name)
            self.preview_caption = ui.label("Hover a passive for its text", "mt-caption mt-muted", wrap=True)
            self.preview = TreeCanvas(tree, alloc, visible=visible_nodes(tree, only=asc.nodes), interactive=False,
                                      controls=False, on_hover=self._preview_hover)
            self.preview.set_size_request(-1, 250)
            preview_card.add(self.preview)
            caption_box = ui.vbox(0)
            ui.set_margins(caption_box, 0, 12, 10, 12)
            caption_box.append(self.preview_caption)
            preview_card.add(caption_box)
            self.details.append(preview_card)
            keys = ui.Card(title="Key passives", subtitle=f"{len(asc.nodes)} nodes · 8 ascendancy points")
            for node in ascendancy_key_nodes(tree, asc):
                block = ui.vbox(2)
                block.append(ui.label(node.name, "mt-strong mt-gold"))
                for line in node.stats[:6]:
                    block.append(ui.label(line, "mt-caption", wrap=True))
                keys.add(block)
            self.details.append(keys)
        self._links()

    def _preview_hover(self, node: Optional[T.Node]):
        if node is None:
            self.preview_caption.set_text("Hover a passive for its text")
            return
        text = (node.name or node_kind_label(node)) + (": " + "; ".join(node.stats) if node.stats else "")
        self.preview_caption.set_text(text)

    def _links(self):
        card = ui.Card(title="Guides")
        for title, url, detail in ASCENDANCY_LINKS:
            card.add(link_row(lambda: self, title, url, detail))
        self.details.append(card)
        if self.wheel.current_asc is not None or self.wheel.current_class is not None:
            card.add(ui.caption("Class art by OpenExile. Ascendancy portraits are not available yet."))

    def _plan(self, class_name: str, asc_name: Optional[str]):
        plan_ascendancy(self.ctx, class_name, asc_name)
