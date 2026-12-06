"""Passive skill tree, Atlas tree and class / ascendancy data (GTK-free).

Loads the normalised snapshots that ``dev/fetch_trees.py`` writes to ``data/trees`` and offers what the
tree viewers, Build Planner, Instilling calculator, Ascendancy picker and PoB import need:

* ``load_passive()`` / ``load_atlas()`` -> :class:`Tree` (nodes, edges, classes, ascendancies, subtrees)
* search, name lookup (anoints), neighbours, shortest paths
* :class:`Allocation` - allocate / deallocate with connectivity rules, point counting, validation,
  export / import
* canvas helpers: :class:`BBox`, :class:`Viewport`, hit-testing, arc polylines, icon sprites

Everything here is synchronous and cheap after the first load (about 0.1 s for the passive tree, cached
per process). No network: refreshing the data is the job of ``dev/fetch_trees.py``.
See docs/dev/trees.md.
"""
from __future__ import annotations

import base64
import bisect
import dataclasses
import datetime as _dt
import difflib
import hashlib
import heapq
import json
import math
import os
import re
import threading
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, NamedTuple, Sequence

__all__ = [
    "Tree", "Node", "Edge", "ClassInfo", "Ascendancy", "Subtree", "Allocation", "Points", "Problem",
    "BBox", "Viewport", "Sprite", "TreeError", "TreeDataError", "AllocationError",
    "load", "load_passive", "load_atlas", "manifest", "clear_cache", "bundled_dir", "search_dirs",
    "orbit_position", "passive_points_at_level", "normalise_name",
    "PASSIVE", "ATLAS", "NODE_TYPES", "ATTRIBUTES",
    "MAX_PASSIVE_POINTS", "MAX_ASCENDANCY_POINTS", "MAX_WEAPON_SET_POINTS", "QUEST_PASSIVE_POINTS",
]

SCHEMA = 1
PASSIVE = "passive"
ATLAS = "atlas"
KINDS = (PASSIVE, ATLAS)

#: Every value ``Node.type`` can take.
NODE_TYPES = ("class_start", "ascendancy_start", "root", "keystone", "notable", "jewel_socket",
              "mastery", "normal")
ATTRIBUTES = ("str", "dex", "int")

#: PoE2 budgets: 99 points from levels 2-100 plus 24 from campaign quests; 8 ascendancy points from the
#: four trials; 24 extra points per weapon set.
QUEST_PASSIVE_POINTS = 24
MAX_PASSIVE_POINTS = 99 + QUEST_PASSIVE_POINTS
MAX_ASCENDANCY_POINTS = 8
MAX_WEAPON_SET_POINTS = 24

CODE_PREFIX = "poe2mt-tree:1:"
_ENV_DIR = "POE2MT_TREES_DIR"
_GRID = 400.0                               # spatial index cell size in tree units
_TYPE_RANK = {"keystone": 0, "notable": 1, "ascendancy_start": 2, "class_start": 2, "root": 2,
              "jewel_socket": 3, "normal": 4, "mastery": 5}


class TreeError(Exception):
    """Base class of every error raised by this module."""


class TreeDataError(TreeError):
    """The tree data is missing, corrupt or from a newer schema than this code understands."""


class AllocationError(TreeError):
    """An allocate / deallocate request is not possible. ``code`` is machine readable, ``nodes`` are the
    node ids involved."""

    def __init__(self, code: str, message: str, nodes: Iterable[int] = ()):
        super().__init__(message)
        self.code = code
        self.nodes = tuple(nodes)


# ------------------------------------------------------------------------------------------ helpers

def normalise_name(name: str) -> str:
    """Lower-case and keep only letters and digits: ``"Zarokh's Gift"`` -> ``"zarokhsgift"``.

    Used for forgiving name lookups (typed text, OCR, curly apostrophes)."""
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def orbit_position(gx: float, gy: float, radius: float, index: int, slots: int) -> tuple[float, float]:
    """Position of slot ``index`` (counted clockwise from 12 o'clock) of ``slots`` on a circle of
    ``radius`` around the group centre ``(gx, gy)``. y grows downwards, as on screen."""
    if not radius or not slots:
        return float(gx), float(gy)
    angle = 2.0 * math.pi * index / slots
    return gx + radius * math.sin(angle), gy - radius * math.cos(angle)


def passive_points_at_level(level: int, quest_points: int = QUEST_PASSIVE_POINTS) -> int:
    """Passive points a character of ``level`` (1-100) has: one per level after the first, plus the
    quest rewards collected so far (24 once the campaign is complete)."""
    level = max(1, min(100, int(level)))
    return (level - 1) + max(0, min(QUEST_PASSIVE_POINTS, int(quest_points)))


class BBox(NamedTuple):
    """Axis-aligned rectangle in tree units (y grows downwards)."""
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    @property
    def width(self) -> float:
        return self.max_x - self.min_x

    @property
    def height(self) -> float:
        return self.max_y - self.min_y

    @property
    def centre(self) -> tuple[float, float]:
        return (self.min_x + self.max_x) / 2.0, (self.min_y + self.max_y) / 2.0

    def expand(self, pad: float) -> "BBox":
        return BBox(self.min_x - pad, self.min_y - pad, self.max_x + pad, self.max_y + pad)

    def contains(self, x: float, y: float) -> bool:
        return self.min_x <= x <= self.max_x and self.min_y <= y <= self.max_y

    def intersects(self, other: "BBox") -> bool:
        return not (other.min_x > self.max_x or other.max_x < self.min_x
                    or other.min_y > self.max_y or other.max_y < self.min_y)

    def union(self, other: "BBox") -> "BBox":
        return BBox(min(self.min_x, other.min_x), min(self.min_y, other.min_y),
                    max(self.max_x, other.max_x), max(self.max_y, other.max_y))

    @classmethod
    def around(cls, points: Iterable[tuple[float, float]]) -> "BBox":
        """Smallest box containing ``points``; an empty input gives the zero box."""
        xs, ys = [], []
        for x, y in points:
            xs.append(x)
            ys.append(y)
        if not xs:
            return cls(0.0, 0.0, 0.0, 0.0)
        return cls(min(xs), min(ys), max(xs), max(ys))


@dataclass
class Viewport:
    """World (tree units) <-> screen (pixels) transform for a pan / zoom canvas.

    ``screen = (world - (x, y)) * scale`` where ``(x, y)`` is the world point drawn at the widget's
    top-left corner. In a cairo draw callback: ``cr.scale(vp.scale, vp.scale); cr.translate(-vp.x, -vp.y)``
    and then draw in tree units.
    """
    scale: float = 1.0
    x: float = 0.0
    y: float = 0.0
    min_scale: float = 0.005
    max_scale: float = 4.0

    def to_screen(self, wx: float, wy: float) -> tuple[float, float]:
        return (wx - self.x) * self.scale, (wy - self.y) * self.scale

    def to_world(self, sx: float, sy: float) -> tuple[float, float]:
        return sx / self.scale + self.x, sy / self.scale + self.y

    def visible(self, width: float, height: float, pad: float = 0.0) -> BBox:
        """World rectangle shown by a ``width`` x ``height`` pixel widget (``pad`` in world units)."""
        return BBox(self.x - pad, self.y - pad, self.x + width / self.scale + pad,
                    self.y + height / self.scale + pad)

    def fit(self, box: BBox, width: float, height: float, padding: float = 24.0) -> "Viewport":
        """Centre ``box`` in the widget with ``padding`` pixels spare on each side. Returns self."""
        avail_w, avail_h = max(1.0, width - 2 * padding), max(1.0, height - 2 * padding)
        scale = min(avail_w / box.width if box.width > 0 else self.max_scale,
                    avail_h / box.height if box.height > 0 else self.max_scale)
        self.scale = self._clamp(scale)
        cx, cy = box.centre
        self.x = cx - width / (2.0 * self.scale)
        self.y = cy - height / (2.0 * self.scale)
        return self

    def centre_on(self, wx: float, wy: float, width: float, height: float) -> "Viewport":
        self.x = wx - width / (2.0 * self.scale)
        self.y = wy - height / (2.0 * self.scale)
        return self

    def pan(self, dx: float, dy: float) -> "Viewport":
        """Move the content by ``dx, dy`` screen pixels (drag deltas)."""
        self.x -= dx / self.scale
        self.y -= dy / self.scale
        return self

    def zoom_at(self, sx: float, sy: float, factor: float) -> "Viewport":
        """Zoom by ``factor`` keeping the world point under screen position ``(sx, sy)`` fixed."""
        wx, wy = self.to_world(sx, sy)
        self.scale = self._clamp(self.scale * factor)
        self.x = wx - sx / self.scale
        self.y = wy - sy / self.scale
        return self

    def _clamp(self, scale: float) -> float:
        if not math.isfinite(scale) or scale <= 0:
            return self.min_scale
        return max(self.min_scale, min(self.max_scale, scale))


class Sprite(NamedTuple):
    """Where a node icon lives inside a sprite sheet image (pixels)."""
    path: Path
    x: int
    y: int
    w: int
    h: int


# -------------------------------------------------------------------------------------- data model

@dataclass(frozen=True)
class Node:
    """One passive. ``id`` is the game's skill hash: the id PoB, the trade site and build codes use."""
    id: int
    key: str                    # internal string id, e.g. "passive_keystone_chaos_inoculation"
    name: str
    type: str                   # one of NODE_TYPES
    stats: tuple[str, ...]      # plain-text stat lines (markup removed)
    icon: str                   # game art path, e.g. "Art/2DArt/SkillIcons/passives/KeystoneX.png"
    x: float
    y: float
    group: int
    orbit: int
    orbit_index: int
    ascendancy: str | None = None       # passive tree: owning ascendancy id ("Witch1")
    subtree: str | None = None          # atlas tree: "Generic", "Ritual", "Breach"...
    flavour: str = ""
    reminder: tuple[str, ...] = ()
    recipe: tuple[str, ...] = ()        # anoint recipe: three emotion ids (Tree.emotion_name)
    anoint_only: bool = False           # not on the tree; only obtainable by instilling an amulet
    attribute: bool = False             # "+5 to any Attribute" node (choose str / dex / int)
    free: bool = False                  # costs no point
    multi_choice: bool = False          # has options: exactly one child option may be taken
    choice_of: int | None = None        # this node is an option of that multi-choice node
    granted_points: int = 0             # net change to the passive point budget when allocated
    weapon_points: int = 0              # weapon-set points granted when allocated
    hide_connection: bool = False       # do not draw this node's connectors
    unlock_nodes: tuple[int, ...] = ()  # all of these must be allocated first
    unlock_ascendancy: str | None = None    # ... and this ascendancy must be selected
    granted_skill: str = ""             # skill gem granted by the node, if any

    @property
    def is_start(self) -> bool:
        """Class start, ascendancy start or atlas root: allocated automatically, costs nothing."""
        return self.type in ("class_start", "ascendancy_start", "root")

    @property
    def is_ascendancy(self) -> bool:
        return self.ascendancy is not None

    @property
    def is_notable(self) -> bool:
        return self.type == "notable"

    @property
    def is_keystone(self) -> bool:
        return self.type == "keystone"

    @property
    def is_jewel_socket(self) -> bool:
        return self.type == "jewel_socket"

    @property
    def is_mastery(self) -> bool:
        """Decorative cluster emblem: drawn, never allocated, never part of a path."""
        return self.type == "mastery"

    @property
    def category(self) -> str:
        """Flat classification for legends and filters: ``"ascendancy"`` for every ascendancy passive
        that is not the ascendancy's start, otherwise the same as ``type``."""
        if self.ascendancy is not None and self.type != "ascendancy_start":
            return "ascendancy"
        return self.type

    @property
    def allocatable(self) -> bool:
        """Can a point ever be spent here (masteries and anoint-only notables cannot)."""
        return self.type != "mastery" and not self.anoint_only

    @property
    def anointable(self) -> bool:
        return bool(self.recipe)

    @property
    def text(self) -> str:
        """Stat lines joined with newlines (tooltip body)."""
        return "\n".join(self.stats)


@dataclass(frozen=True)
class Edge:
    """Connection between two nodes. ``arc`` is ``(cx, cy, radius)`` when the connector is drawn as the
    shorter circular arc around that centre, None for a straight line."""
    a: int
    b: int
    arc: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class Ascendancy:
    id: str                     # "Witch1"; variants like "Witch3b" (Abyssal Lich) share a base's nodes
    name: str
    class_name: str
    description: str
    start_node: int
    nodes: frozenset[int]
    base: str | None = None
    overrides: Mapping[int, int] = field(default_factory=dict)
    image: str = ""

    @property
    def owner(self) -> str:
        """The ascendancy id its nodes carry in ``Node.ascendancy`` (the base for variants)."""
        return self.base or self.id


@dataclass(frozen=True)
class ClassInfo:
    id: str
    name: str
    index: int                  # the game's class index
    description: str
    start_node: int
    base_str: int
    base_dex: int
    base_int: int
    ascendancies: tuple[Ascendancy, ...]
    overrides: Mapping[int, int] = field(default_factory=dict)
    image: str = ""


@dataclass(frozen=True)
class Subtree:
    """A separately rooted part of the Atlas tree ("Generic" is the main one)."""
    id: str
    name: str
    start_node: int
    nodes: frozenset[int]
    background: str = ""


@dataclass(frozen=True)
class Points:
    """Point usage of an :class:`Allocation`. Limits are None when unknown (atlas)."""
    passive: int = 0                # ordinary points spent (weapon-set nodes excluded)
    ascendancy: int = 0
    weapon_set_1: int = 0
    weapon_set_2: int = 0
    granted: int = 0                # net extra passive points granted by allocated nodes
    weapon_granted: int = 0         # extra weapon-set points granted by allocated nodes
    jewel_sockets: int = 0
    by_subtree: Mapping[str, int] = field(default_factory=dict)     # atlas: points per subtree
    passive_limit: int | None = None
    ascendancy_limit: int | None = None
    weapon_set_limit: int | None = None

    @property
    def total(self) -> int:
        return self.passive + self.ascendancy + self.weapon_set_1 + self.weapon_set_2

    @property
    def passive_left(self) -> int | None:
        return None if self.passive_limit is None else self.passive_limit - self.passive

    @property
    def ascendancy_left(self) -> int | None:
        return None if self.ascendancy_limit is None else self.ascendancy_limit - self.ascendancy


@dataclass(frozen=True)
class Problem:
    """One finding of :meth:`Allocation.validate`."""
    code: str                   # unknown-node, not-allocatable, disconnected, wrong-ascendancy,
                                # wrong-class, locked, choice-conflict, choice-orphan, over-budget
    message: str
    nodes: tuple[int, ...] = ()


# -------------------------------------------------------------------------------------------- tree

class Tree:
    """An immutable, loaded tree. Create with :func:`load_passive` / :func:`load_atlas`."""

    def __init__(self, data: Mapping[str, Any], *, path: Path | None = None,
                 manifest_data: Mapping[str, Any] | None = None):
        try:
            self._build(data)
        except TreeDataError:
            raise
        except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
            raise TreeDataError(f"malformed tree data: {type(exc).__name__}: {exc}") from exc
        self.path: Path | None = Path(path) if path else None
        self.manifest: Mapping[str, Any] = dict(manifest_data or {})
        self.fetched: str = str(self.manifest.get("fetched") or "")
        self._sprites: dict[str, Any] | None = None
        self._lock = threading.Lock()

    # ---- construction
    def _build(self, data: Mapping[str, Any]) -> None:
        schema = data.get("schema")
        if not isinstance(schema, int) or schema < 1:
            raise TreeDataError("tree data has no schema number")
        if schema > SCHEMA:
            raise TreeDataError(f"tree data schema {schema} is newer than supported ({SCHEMA})")
        kind = data.get("kind")
        if kind not in KINDS:
            raise TreeDataError(f"unknown tree kind {kind!r}")
        self.kind: str = kind
        self.version: str = str(data.get("version") or "")
        self.source: Mapping[str, Any] = dict(data.get("source") or {})
        constants = data.get("constants") or {}
        self.orbit_radii: tuple[float, ...] = tuple(constants.get("orbit_radii") or ())
        self.skills_per_orbit: tuple[int, ...] = tuple(constants.get("skills_per_orbit") or ())
        self.groups: dict[int, tuple[float, float]] = {int(k): (float(v[0]), float(v[1]))
                                                       for k, v in (data.get("groups") or {}).items()}
        self.emotions: dict[str, str] = dict(data.get("emotions") or {})
        self.jewel_slots: tuple[int, ...] = tuple(data.get("jewel_slots") or ())

        nodes: dict[int, Node] = {}
        for raw in data["nodes"]:
            unlock = raw.get("unlock") or {}
            node = Node(
                id=int(raw["id"]), key=raw.get("key") or "", name=raw.get("name") or "",
                type=raw["type"], stats=tuple(raw.get("stats") or ()), icon=raw.get("icon") or "",
                x=float(raw["x"]), y=float(raw["y"]), group=int(raw.get("group", 0)),
                orbit=int(raw.get("orbit", 0)), orbit_index=int(raw.get("orbit_index", 0)),
                ascendancy=raw.get("ascendancy"), subtree=raw.get("subtree"),
                flavour=raw.get("flavour") or "", reminder=tuple(raw.get("reminder") or ()),
                recipe=tuple(raw.get("recipe") or ()), anoint_only=bool(raw.get("anoint_only")),
                attribute=bool(raw.get("attribute")), free=bool(raw.get("free")),
                multi_choice=bool(raw.get("multi_choice")), choice_of=raw.get("choice_of"),
                granted_points=int(raw.get("granted_points") or 0),
                weapon_points=int(raw.get("weapon_points") or 0),
                hide_connection=bool(raw.get("hide_connection")),
                unlock_nodes=tuple(int(n) for n in unlock.get("nodes") or ()),
                unlock_ascendancy=unlock.get("ascendancy"), granted_skill=raw.get("granted_skill") or "",
            )
            if node.type not in NODE_TYPES:
                raise TreeDataError(f"node {node.id} has unknown type {node.type!r}")
            nodes[node.id] = node
        if not nodes:
            raise TreeDataError("tree data contains no nodes")
        self.nodes: dict[int, Node] = nodes

        edges: list[Edge] = []
        adjacency: dict[int, list[int]] = {node_id: [] for node_id in nodes}
        edge_of: dict[tuple[int, int], Edge] = {}
        for raw in data.get("edges") or ():
            a, b = int(raw[0]), int(raw[1])
            if a not in nodes or b not in nodes or a == b:
                continue
            arc = (float(raw[2]), float(raw[3]), float(raw[4])) if len(raw) >= 5 else None
            edge = Edge(a, b, arc)
            edges.append(edge)
            adjacency[a].append(b)
            adjacency[b].append(a)
            edge_of[(min(a, b), max(a, b))] = edge
        self.edges: tuple[Edge, ...] = tuple(edges)
        self._adjacency: dict[int, tuple[int, ...]] = {k: tuple(sorted(v)) for k, v in adjacency.items()}
        self._edge_of = edge_of
        # pathing graph: masteries are decoration and never carry a path
        self._paths: dict[int, tuple[int, ...]] = {
            k: tuple(n for n in v if not nodes[n].is_mastery) if not nodes[k].is_mastery else ()
            for k, v in self._adjacency.items()}

        self.overrides: dict[int, dict[str, Any]] = {int(k): dict(v)
                                                     for k, v in (data.get("overrides") or {}).items()}
        self.attribute_overrides: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (data.get("attribute_overrides") or {}).items()}

        classes: list[ClassInfo] = []
        asc_index: dict[str, Ascendancy] = {}
        for raw in data.get("classes") or ():
            ascendancies = tuple(Ascendancy(
                id=a["id"], name=a["name"], class_name=raw["name"],
                description=a.get("description") or "", start_node=int(a["start_node"]),
                nodes=frozenset(int(n) for n in a.get("nodes") or ()), base=a.get("base"),
                overrides={int(k): int(v) for k, v in (a.get("overrides") or {}).items()},
                image=a.get("image") or "") for a in raw.get("ascendancies") or ())
            classes.append(ClassInfo(
                id=raw.get("id") or raw["name"], name=raw["name"], index=int(raw.get("index", 0)),
                description=raw.get("description") or "", start_node=int(raw["start_node"]),
                base_str=int(raw.get("base_str", 0)), base_dex=int(raw.get("base_dex", 0)),
                base_int=int(raw.get("base_int", 0)), ascendancies=ascendancies,
                overrides={int(k): int(v) for k, v in (raw.get("overrides") or {}).items()},
                image=raw.get("image") or ""))
            for asc in ascendancies:
                asc_index[asc.id] = asc
        self.classes: tuple[ClassInfo, ...] = tuple(classes)
        self._class_lookup = {normalise_name(c.name): c for c in classes}
        self._class_lookup.update({normalise_name(c.id): c for c in classes})
        self._asc_by_id = asc_index
        self._asc_lookup = {normalise_name(a.name): a for a in asc_index.values()}
        self._asc_lookup.update({normalise_name(a.id): a for a in asc_index.values()})

        self.subtrees: tuple[Subtree, ...] = tuple(Subtree(
            id=s["id"], name=s.get("name") or s["id"], start_node=int(s["start_node"]),
            nodes=frozenset(int(n) for n in s.get("nodes") or ()), background=s.get("background") or "")
            for s in data.get("subtrees") or ())
        self._subtree_lookup = {normalise_name(s.id): s for s in self.subtrees}

        self.start_nodes: tuple[int, ...] = tuple(sorted(n.id for n in nodes.values() if n.is_start))
        self._options: dict[int, tuple[int, ...]] = {}
        for node in nodes.values():
            if node.choice_of is not None:
                self._options[node.choice_of] = self._options.get(node.choice_of, ()) + (node.id,)

        # lookups
        by_name: dict[str, list[int]] = {}
        search: dict[int, tuple[str, str]] = {}
        grid: dict[tuple[int, int], list[int]] = {}
        for node in nodes.values():
            by_name.setdefault(normalise_name(node.name), []).append(node.id)
            extra = ""
            if node.ascendancy and node.ascendancy in asc_index:
                extra = asc_index[node.ascendancy].name
            elif node.subtree:
                extra = node.subtree
            search[node.id] = (node.name.lower(),
                               " ".join((node.name, node.text, node.granted_skill, extra)).lower())
            grid.setdefault((int(node.x // _GRID), int(node.y // _GRID)), []).append(node.id)
        self._by_name = {k: tuple(sorted(v)) for k, v in by_name.items()}
        self._search = search
        self._grid = grid
        self._names_sorted = sorted({n.name for n in nodes.values() if n.name})
        bounds = data.get("bounds")
        self._bounds = BBox(*map(float, bounds)) if bounds and len(bounds) == 4 else BBox.around(
            (n.x, n.y) for n in nodes.values())

    # ---- basics
    def __len__(self) -> int:
        return len(self.nodes)

    def __iter__(self) -> Iterator[Node]:
        return iter(self.nodes.values())

    def __contains__(self, node_id: object) -> bool:
        return node_id in self.nodes

    def __repr__(self) -> str:
        return f"<Tree {self.kind} {self.version} nodes={len(self.nodes)} edges={len(self.edges)}>"

    def node(self, node_id: int) -> Node:
        """The node with this id. Raises KeyError for unknown ids (use ``get`` to test)."""
        return self.nodes[int(node_id)]

    def get(self, node_id: Any) -> Node | None:
        try:
            return self.nodes.get(int(node_id))
        except (TypeError, ValueError):
            return None

    def neighbours(self, node_id: int, *, pathable: bool = False) -> tuple[int, ...]:
        """Ids connected to ``node_id`` (sorted). ``pathable=True`` leaves out mastery emblems."""
        graph = self._paths if pathable else self._adjacency
        return graph.get(int(node_id), ())

    def edge(self, a: int, b: int) -> Edge | None:
        return self._edge_of.get((min(a, b), max(a, b)))

    def options(self, node_id: int) -> tuple[int, ...]:
        """Option node ids of a multi-choice node (empty for other nodes)."""
        return self._options.get(int(node_id), ())

    # ---- provenance
    @property
    def fetched_at(self) -> float | None:
        """Epoch seconds the snapshot was downloaded, None when unknown."""
        try:
            return _dt.datetime.fromisoformat(self.fetched.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            return None

    def source_label(self) -> str:
        """One line for the UI, e.g. ``Offline snapshot - patch 0.5.5 - fetched 2026-11-29 - GGG ...``."""
        parts = ["Offline snapshot", f"patch {self.version or 'unknown'}"]
        if self.fetched:
            parts.append(f"fetched {self.fetched[:10]}")
        if self.source.get("name"):
            parts.append(str(self.source["name"]))
        return " - ".join(parts)

    # ---- classes, ascendancies, subtrees
    def get_class(self, name: str | int | None) -> ClassInfo | None:
        """Class by name or id (case-insensitive) or by the game's class index."""
        if name is None:
            return None
        if isinstance(name, int):
            return next((c for c in self.classes if c.index == name), None)
        return self._class_lookup.get(normalise_name(name))

    def ascendancy(self, name: str | None) -> Ascendancy | None:
        """Ascendancy by display name ("Infernalist") or internal id ("Witch1"), case-insensitive."""
        if not name:
            return None
        return self._asc_lookup.get(normalise_name(name))

    def ascendancies(self, class_name: str | None = None) -> tuple[Ascendancy, ...]:
        if class_name is None:
            return tuple(a for c in self.classes for a in c.ascendancies)
        cls = self.get_class(class_name)
        return cls.ascendancies if cls else ()

    def subtree(self, name: str | None) -> Subtree | None:
        return self._subtree_lookup.get(normalise_name(name or ""))

    def classes_at(self, start_node: int) -> tuple[ClassInfo, ...]:
        """Classes that begin at this class-start node (PoE2 starts are shared by two classes)."""
        return tuple(c for c in self.classes if c.start_node == start_node)

    # ---- names and search
    def by_name(self, name: str, *, types: Iterable[str] | None = None) -> list[Node]:
        """Nodes whose name equals ``name`` ignoring case, spaces and punctuation."""
        wanted = set(types) if types else None
        out = [self.nodes[i] for i in self._by_name.get(normalise_name(name), ())]
        if wanted:
            out = [n for n in out if n.type in wanted or n.category in wanted]
        return out

    def find_notable(self, name: str, *, anointable: bool = False) -> Node | None:
        """The main-tree notable called ``name`` (forgiving match), e.g. for an anoint line.

        ``anointable=True`` only returns notables that have an instilling recipe. Ascendancy notables
        are never returned (they cannot be anointed); use ``by_name`` for those.
        """
        for node in self.by_name(name, types=("notable",)):
            if node.ascendancy is None and (node.recipe or not anointable):
                return node
        return None

    def find_keystone(self, name: str) -> Node | None:
        found = self.by_name(name, types=("keystone",))
        return found[0] if found else None

    def notables(self, *, anointable: bool | None = None, ascendancy: bool = False) -> list[Node]:
        """Notables sorted by name. ``anointable`` True/False filters on having a recipe;
        ``ascendancy=True`` includes ascendancy notables."""
        out = [n for n in self.nodes.values() if n.type == "notable"
               and (ascendancy or n.ascendancy is None)
               and (anointable is None or bool(n.recipe) == anointable)]
        return sorted(out, key=lambda n: (n.name, n.id))

    def keystones(self) -> list[Node]:
        return sorted((n for n in self.nodes.values() if n.type == "keystone"), key=lambda n: (n.name, n.id))

    def suggest(self, name: str, n: int = 5, cutoff: float = 0.6) -> list[str]:
        """Closest node names to a misspelt / OCR-damaged ``name``."""
        lowered = {s.lower(): s for s in self._names_sorted}
        return [lowered[m] for m in difflib.get_close_matches(name.lower(), list(lowered), n=n, cutoff=cutoff)]

    def emotion_name(self, emotion_id: str) -> str:
        """Display name of a recipe ingredient id: ``"LiquidEnvy"`` -> ``"Liquid Envy"``."""
        return self.emotions.get(emotion_id) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", emotion_id)

    def anoint_recipe(self, node: Node | int) -> tuple[str, ...]:
        """Display names of the three emotions that instil this notable (empty if not anointable)."""
        node = node if isinstance(node, Node) else self.node(node)
        return tuple(self.emotion_name(e) for e in node.recipe)

    def find_by_recipe(self, emotions: Iterable[str]) -> list[Node]:
        """Notables whose recipe uses exactly these emotions (ids or display names, any order)."""
        wanted = sorted(normalise_name(e) for e in emotions)
        return sorted((n for n in self.nodes.values()
                       if n.recipe and sorted(normalise_name(e) for e in n.recipe) == wanted),
                      key=lambda n: (n.name, n.id))

    def search(self, query: str, *, types: Iterable[str] | None = None, ascendancy: str | None = None,
               subtree: str | None = None, masteries: bool = False, limit: int | None = 50) -> list[Node]:
        """Nodes matching every word of ``query`` in their name, stat text, granted skill or
        ascendancy / subtree name. Best matches first (exact name, name prefix, name, then stat text;
        keystones and notables before small passives).

        ``types`` filters on ``Node.type`` or ``Node.category`` values; ``ascendancy`` takes a name or
        id; an empty query with filters lists everything that passes the filters.
        """
        tokens = [t for t in re.split(r"\s+", (query or "").lower().strip()) if t]
        wanted = set(types) if types else None
        asc = self.ascendancy(ascendancy) if ascendancy else None
        if ascendancy and asc is None:
            return []
        sub = self.subtree(subtree) if subtree else None
        if subtree and sub is None:
            return []
        if not tokens and wanted is None and asc is None and sub is None:
            return []
        phrase = " ".join(tokens)
        scored: list[tuple[int, int, str, int]] = []
        for node in self.nodes.values():
            if node.is_mastery and not masteries and not (wanted and "mastery" in wanted):
                continue
            if wanted and node.type not in wanted and node.category not in wanted:
                continue
            if asc and node.ascendancy != asc.owner:
                continue
            if sub and node.subtree != sub.id:
                continue
            name, blob = self._search[node.id]
            if any(t not in blob for t in tokens):
                continue
            if not tokens or name == phrase:
                score = 0
            elif name.startswith(phrase):
                score = 1
            elif all(t in name for t in tokens):
                score = 2
            else:
                score = 3
            scored.append((score, _TYPE_RANK.get(node.type, 9), node.name, node.id))
        scored.sort()
        if limit is not None:
            scored = scored[:max(0, limit)]
        return [self.nodes[item[3]] for item in scored]

    # ---- overrides
    def effective(self, node: Node | int, class_name: str | None = None, ascendancy: str | None = None,
                  attribute: str | None = None) -> Node:
        """The node as that class / ascendancy sees it.

        Some classes replace nearby small passives (the Witch's versions of the shared Sorceress start),
        ascendancy variants replace ascendancy passives (Abyssal Lich), and ``attribute`` ("str", "dex",
        "int") turns a "+5 to any Attribute" node into the chosen one. Returns the node unchanged when
        nothing applies.
        """
        node = node if isinstance(node, Node) else self.node(node)
        override = None
        asc = self.ascendancy(ascendancy)
        cls = self.get_class(class_name) or (self.get_class(asc.class_name) if asc else None)
        if asc and node.id in asc.overrides:
            override = self.overrides.get(asc.overrides[node.id])
        if override is None and cls and node.id in cls.overrides:
            override = self.overrides.get(cls.overrides[node.id])
        if override is None and attribute and node.attribute:
            override = self.attribute_overrides.get(attribute)
        if not override:
            return node
        return dataclasses.replace(node, name=override.get("name") or node.name,
                                   icon=override.get("icon") or node.icon,
                                   stats=tuple(override.get("stats") or ()))

    # ---- graph
    def shortest_path(self, sources: Iterable[int] | int, target: int, *,
                      blocked: Iterable[int] | None = None, free: Iterable[int] | None = None,
                      can_enter: Any = None) -> list[int] | None:
        """Cheapest walk from any of ``sources`` to ``target`` over the pathing graph.

        Returns the node ids after the source up to and including ``target`` ([] if the target is a
        source, None if unreachable). Entering a node in ``free`` costs nothing, any other node 1; ties
        are broken deterministically. ``blocked`` ids and nodes rejected by ``can_enter(node)`` are never
        entered. This is plain graph search; :meth:`Allocation.path_to` adds the game's rules.
        """
        target = int(target)
        if target not in self.nodes:
            return None
        starts = {int(sources)} if isinstance(sources, int) else {int(s) for s in sources}
        starts &= self.nodes.keys()
        if not starts:
            return None
        if target in starts:
            return []
        blocked_set = set(blocked or ())
        free_set = set(free or ())
        best: dict[int, tuple[int, int]] = {s: (0, 0) for s in starts}
        previous: dict[int, int] = {}
        heap: list[tuple[int, int, int]] = [(0, 0, s) for s in sorted(starts)]
        heapq.heapify(heap)
        while heap:
            cost, hops, current = heapq.heappop(heap)
            if best.get(current, (cost, hops)) < (cost, hops):
                continue
            if current == target:
                break
            for other in self._paths.get(current, ()):
                if other in blocked_set or other in starts:
                    continue
                if can_enter is not None and not can_enter(self.nodes[other]):
                    continue
                candidate = (cost + (0 if other in free_set else 1), hops + 1)
                if other not in best or candidate < best[other]:
                    best[other] = candidate
                    previous[other] = current
                    heapq.heappush(heap, (candidate[0], candidate[1], other))
        if target not in previous:
            return None
        path = [target]
        while path[-1] in previous:
            path.append(previous[path[-1]])
        path.reverse()
        return path[1:]

    def connected(self, node_ids: Iterable[int], roots: Iterable[int]) -> set[int]:
        """The subset of ``node_ids`` reachable from ``roots`` moving only through ``node_ids``."""
        allowed = set(node_ids)
        stack = [r for r in roots if r in allowed]
        seen = set(stack)
        while stack:
            current = stack.pop()
            for other in self._paths.get(current, ()):
                if other in allowed and other not in seen:
                    seen.add(other)
                    stack.append(other)
        return seen

    # ---- geometry
    def bounds(self, node_ids: Iterable[int] | None = None, pad: float = 0.0) -> BBox:
        """Bounding box of the whole tree, or of the given nodes, grown by ``pad`` tree units."""
        if node_ids is None:
            box = self._bounds
        else:
            box = BBox.around((self.nodes[i].x, self.nodes[i].y) for i in node_ids if i in self.nodes)
        return box.expand(pad) if pad else box

    def nodes_in(self, box: BBox) -> list[Node]:
        """Nodes whose centre lies inside ``box`` (use ``Viewport.visible(...)`` for culling)."""
        out: list[Node] = []
        x0, x1 = int(box.min_x // _GRID), int(box.max_x // _GRID)
        y0, y1 = int(box.min_y // _GRID), int(box.max_y // _GRID)
        if (x1 - x0 + 1) * (y1 - y0 + 1) > len(self._grid) * 2:       # huge box: scan the cells we have
            cells = [ids for (cx, cy), ids in self._grid.items() if x0 <= cx <= x1 and y0 <= cy <= y1]
        else:
            cells = [self._grid[(cx, cy)] for cx in range(x0, x1 + 1) for cy in range(y0, y1 + 1)
                     if (cx, cy) in self._grid]
        for ids in cells:
            for node_id in ids:
                node = self.nodes[node_id]
                if box.contains(node.x, node.y):
                    out.append(node)
        return out

    def node_at(self, x: float, y: float, max_distance: float = 60.0, *,
                masteries: bool = False) -> Node | None:
        """Nearest node within ``max_distance`` tree units of a world position (mouse hit-test).
        Pass ``max_distance = pixels / viewport.scale`` for a constant on-screen radius."""
        best: Node | None = None
        best_d = max_distance * max_distance
        for node in self.nodes_in(BBox(x - max_distance, y - max_distance, x + max_distance,
                                       y + max_distance)):
            if node.is_mastery and not masteries:
                continue
            d = (node.x - x) ** 2 + (node.y - y) ** 2
            if d <= best_d and (best is None or d < best_d or node.id < best.id):
                best, best_d = node, d
        return best

    def edge_points(self, edge: Edge, step: float = 40.0) -> list[tuple[float, float]]:
        """Polyline for a connector: two points for a straight edge, or the shorter arc around
        ``edge.arc`` sampled about every ``step`` tree units (always includes both end points)."""
        a, b = self.nodes[edge.a], self.nodes[edge.b]
        if not edge.arc:
            return [(a.x, a.y), (b.x, b.y)]
        cx, cy, radius = edge.arc
        start = math.atan2(a.y - cy, a.x - cx)
        sweep = math.atan2(b.y - cy, b.x - cx) - start
        while sweep > math.pi:
            sweep -= 2 * math.pi
        while sweep < -math.pi:
            sweep += 2 * math.pi
        count = max(2, int(math.ceil(abs(sweep) * radius / max(1.0, step))))
        points = [(a.x, a.y)]
        for i in range(1, count):
            angle = start + sweep * i / count
            points.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
        points.append((b.x, b.y))
        return points

    def orbit_xy(self, node: Node | int) -> tuple[float, float]:
        """Recompute a node's position from its group centre, orbit and slot (the "orbit maths")."""
        node = node if isinstance(node, Node) else self.node(node)
        gx, gy = self.groups[node.group]
        return orbit_position(gx, gy, self.orbit_radii[node.orbit], node.orbit_index,
                              self.skills_per_orbit[node.orbit])

    def sprite(self, icon: str | Node) -> Sprite | None:
        """Location of an icon inside the bundled sprite sheet, or None (no sheet for this tree, or
        the icon is not on it - draw a plain marker instead). The sheet holds the allocated artwork."""
        icon = icon.icon if isinstance(icon, Node) else icon
        if self._sprites is None:
            with self._lock:
                if self._sprites is None:
                    self._sprites = self._load_sprites()
        rect = self._sprites.get("icons", {}).get(icon)
        if not rect:
            return None
        return Sprite(self._sprites["path"], int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))

    def _load_sprites(self) -> dict[str, Any]:
        if not self.path:
            return {}
        index = self.path.parent / "sprites" / f"{self.kind}-skills.json"
        try:
            data = json.loads(index.read_text(encoding="utf-8"))
            image = index.parent / data["image"]
            if not image.is_file():
                return {}
            return {"path": image, "icons": data.get("icons") or {}}
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    # ---- allocations
    def new_allocation(self, class_name: str | None = None, ascendancy: str | None = None) -> "Allocation":
        """An empty allocation (start nodes only) for this tree."""
        return Allocation(self, class_name, ascendancy)


# -------------------------------------------------------------------------------------- allocation

class Allocation:
    """A set of allocated nodes on one tree plus the choices that go with it.

    Passive tree: pick a class (and optionally an ascendancy); their start nodes are allocated for free
    and everything else must stay connected to them. Atlas tree: every subtree root is allocated from
    the start. Not thread-safe; keep one per document and mutate it from one thread.
    """

    def __init__(self, tree: Tree, class_name: str | None = None, ascendancy: str | None = None):
        self.tree = tree
        self.cls: ClassInfo | None = None
        self.ascendancy: Ascendancy | None = None
        self.nodes: set[int] = set()
        self.attributes: dict[int, str] = {}        # attribute node id -> "str" | "dex" | "int"
        self.weapon_sets: dict[int, int] = {}       # node id -> 1 | 2 (absent = both sets)
        self.unknown_nodes: list[Any] = []          # ids an import could not place (kept for re-export)
        self.imported_version: str | None = None    # tree version an import was made for
        if tree.kind == ATLAS:
            self.nodes.update(tree.start_nodes)
        if ascendancy and not class_name:
            asc = tree.ascendancy(ascendancy)
            if asc is None:
                raise AllocationError("unknown-ascendancy", f"Unknown ascendancy: {ascendancy}")
            class_name = asc.class_name
        if class_name:
            self.set_class(class_name)
        if ascendancy:
            self.set_ascendancy(ascendancy)

    # ---- identity
    @property
    def class_name(self) -> str | None:
        return self.cls.name if self.cls else None

    @property
    def ascendancy_name(self) -> str | None:
        return self.ascendancy.name if self.ascendancy else None

    @property
    def starts(self) -> frozenset[int]:
        """Nodes that are allocated for free and anchor connectivity."""
        if self.tree.kind == ATLAS:
            return frozenset(self.tree.start_nodes)
        out = set()
        if self.cls:
            out.add(self.cls.start_node)
        if self.ascendancy:
            out.add(self.ascendancy.start_node)
        return frozenset(out)

    def __contains__(self, node_id: object) -> bool:
        return node_id in self.nodes

    def __len__(self) -> int:
        return len(self.nodes)

    def __repr__(self) -> str:
        return (f"<Allocation {self.tree.kind} class={self.class_name} ascendancy={self.ascendancy_name} "
                f"nodes={len(self.nodes)}>")

    def is_allocated(self, node_id: int) -> bool:
        return node_id in self.nodes

    def copy(self) -> "Allocation":
        other = Allocation(self.tree)
        other.cls, other.ascendancy = self.cls, self.ascendancy
        other.nodes = set(self.nodes)
        other.attributes = dict(self.attributes)
        other.weapon_sets = dict(self.weapon_sets)
        other.unknown_nodes = list(self.unknown_nodes)
        other.imported_version = self.imported_version
        return other

    def reset(self) -> None:
        """Drop every allocated node, keeping the class and ascendancy."""
        self.nodes = set(self.starts)
        self.attributes.clear()
        self.weapon_sets.clear()

    def node(self, node_id: int) -> Node:
        """The node as this build sees it (class / ascendancy overrides and attribute choice applied)."""
        return self.tree.effective(node_id, self.class_name, self.ascendancy.id if self.ascendancy else None,
                                   self.attributes.get(int(node_id)))

    # ---- class and ascendancy
    def set_class(self, name: str | int) -> list[int]:
        """Select a class. Nodes that no longer connect to the new start are dropped and returned.
        Changing to a class with a different ascendancy list clears the ascendancy."""
        if self.tree.kind != PASSIVE:
            raise AllocationError("no-classes", "The Atlas tree has no classes")
        cls = self.tree.get_class(name)
        if cls is None:
            raise AllocationError("unknown-class", f"Unknown class: {name}")
        old_start = self.cls.start_node if self.cls else None
        self.cls = cls
        removed: list[int] = []
        if self.ascendancy and self.ascendancy.class_name != cls.name:
            removed = self._drop_ascendancy_nodes()
            self.ascendancy = None
        if old_start is not None and old_start != cls.start_node:
            self.nodes.discard(old_start)
        self.nodes.add(cls.start_node)
        return removed + self._prune()

    def set_ascendancy(self, name: str | None) -> list[int]:
        """Select (or with None clear) the ascendancy. Passives of the previous ascendancy are dropped
        and returned; switching between variants that share nodes (Lich / Abyssal Lich) keeps them."""
        if self.tree.kind != PASSIVE:
            raise AllocationError("no-classes", "The Atlas tree has no ascendancies")
        if name is None:
            removed = self._drop_ascendancy_nodes()
            self.ascendancy = None
            return removed + self._prune()
        asc = self.tree.ascendancy(name)
        if asc is None:
            raise AllocationError("unknown-ascendancy", f"Unknown ascendancy: {name}")
        if self.cls is None:
            self.set_class(asc.class_name)
        elif asc.class_name != self.cls.name:
            raise AllocationError("wrong-class", f"{asc.name} is a {asc.class_name} ascendancy, "
                                                 f"not {self.cls.name}")
        removed: list[int] = []
        if self.ascendancy and self.ascendancy.owner != asc.owner:
            removed = self._drop_ascendancy_nodes()
        self.ascendancy = asc
        self.nodes.add(asc.start_node)
        return removed + self._prune()

    def _drop_ascendancy_nodes(self) -> list[int]:
        removed = sorted(n for n in self.nodes if self.tree.nodes[n].ascendancy is not None)
        self._remove(removed)
        return removed

    def _remove(self, node_ids: Iterable[int]) -> None:
        for node_id in node_ids:
            self.nodes.discard(node_id)
            self.attributes.pop(node_id, None)
            self.weapon_sets.pop(node_id, None)

    # ---- rules
    def _usable(self, node: Node) -> str | None:
        """Why ``node`` can never be part of this build as it stands (None = fine). Ignores adjacency."""
        if node.is_mastery:
            return "not-allocatable"
        if node.anoint_only:
            return "not-allocatable"
        if node.type == "class_start":
            return None if self.cls and node.id == self.cls.start_node else "wrong-class"
        if node.ascendancy is not None:
            if self.ascendancy is None or node.ascendancy != self.ascendancy.owner:
                return "wrong-ascendancy"
        if node.unlock_ascendancy and (self.ascendancy is None
                                       or node.unlock_ascendancy != self.ascendancy.owner):
            return "locked"
        return None

    def _unlocked(self, node: Node, allocated: set[int]) -> bool:
        return all(n in allocated for n in node.unlock_nodes)

    def _reason_text(self, code: str, node: Node) -> str:
        label = node.name or f"node {node.id}"
        if code == "wrong-ascendancy":
            asc = self.tree._asc_by_id.get(node.ascendancy or "")
            return f"{label} belongs to the {asc.name if asc else node.ascendancy} ascendancy"
        if code == "wrong-class":
            return f"{label} is another class's starting point"
        if code == "locked":
            need = [self.tree.nodes[n].name for n in node.unlock_nodes if n in self.tree.nodes]
            asc = self.tree._asc_by_id.get(node.unlock_ascendancy or "")
            parts = []
            if asc:
                parts.append(f"the {asc.name} ascendancy")
            if need:
                parts.append("allocating " + ", ".join(need))
            return f"{label} is locked: requires " + " and ".join(parts or ["an unmet condition"])
        if code == "not-allocatable":
            return (f"{label} can only be gained by instilling an amulet" if node.anoint_only
                    else f"{label} cannot be allocated")
        return f"{label}: {code}"

    def can_allocate(self, node_id: int) -> tuple[bool, str]:
        """``(True, "")`` when one click allocates the node right now (it touches the allocated set and
        every rule holds), else ``(False, reason)``."""
        node = self.tree.get(node_id)
        if node is None:
            return False, f"Unknown node {node_id}"
        if node.id in self.nodes:
            return False, f"{node.name or node.id} is already allocated"
        code = self._usable(node)
        if code is None and not self._unlocked(node, self.nodes):
            code = "locked"
        if code:
            return False, self._reason_text(code, node)
        if not self.starts:
            return False, "Choose a class first"
        if not any(n in self.nodes for n in self.tree.neighbours(node.id, pathable=True)):
            return False, f"{node.name or node.id} is not next to an allocated passive"
        return True, ""

    def path_to(self, node_id: int) -> list[int]:
        """Nodes that must be allocated, in order, to reach ``node_id`` by the cheapest route from the
        current allocation ([] when it is already allocated).

        Raises :class:`AllocationError` (codes ``unknown-node``, ``no-class``, ``not-allocatable``,
        ``wrong-class``, ``wrong-ascendancy``, ``locked``, ``unreachable``).
        """
        node = self.tree.get(node_id)
        if node is None:
            raise AllocationError("unknown-node", f"Unknown node {node_id}")
        if node.id in self.nodes:
            return []
        if not self.starts:
            raise AllocationError("no-class", "Choose a class first", [node.id])
        code = self._usable(node)
        if code is None and not self._unlocked(node, self.nodes):
            code = "locked"
        if code:
            raise AllocationError(code, self._reason_text(code, node), [node.id])

        def can_enter(other: Node) -> bool:
            if other.id in self.nodes or other.id == node.id:
                return True
            if other.choice_of is not None:               # options are leaves, never a corridor
                return False
            return self._usable(other) is None and self._unlocked(other, self.nodes)

        sources = self.nodes & self.tree.connected(self.nodes, self.starts) or set(self.starts)
        path = self.tree.shortest_path(sources, node.id, can_enter=can_enter,
                                       free={n.id for n in self.tree if n.free})
        if path is None:
            raise AllocationError("unreachable", f"No route to {node.name or node.id} from the "
                                                 f"allocated passives", [node.id])
        return [n for n in path if n not in self.nodes]

    def allocate(self, node_id: int, *, path: bool = True, weapon_set: int = 0) -> list[int]:
        """Allocate ``node_id``. With ``path=True`` (default) the cheapest route to it is allocated too;
        with ``path=False`` the node must already touch the allocation.

        Taking an option of a multi-choice node replaces a previously chosen sibling option.
        ``weapon_set`` 1 or 2 marks the newly added nodes as belonging to that weapon set.
        Returns the newly allocated ids in order. Raises :class:`AllocationError`; nothing changes then.
        """
        if weapon_set not in (0, 1, 2):
            raise ValueError("weapon_set must be 0, 1 or 2")
        if path:
            route = self.path_to(node_id)
        else:
            ok, reason = self.can_allocate(node_id)
            if not ok:
                node = self.tree.get(node_id)
                code = "unknown-node" if node is None else "already-allocated" if node.id in self.nodes \
                    else "not-adjacent"
                raise AllocationError(code, reason, [int(node_id)] if node else [])
            route = [int(node_id)]
        if weapon_set and any(self.tree.nodes[n].ascendancy is not None for n in route):
            raise AllocationError("weapon-set", "Ascendancy passives cannot belong to a weapon set", route)
        for new_id in route:
            node = self.tree.nodes[new_id]
            if node.choice_of is not None:
                for sibling in self.tree.options(node.choice_of):
                    if sibling != new_id and sibling in self.nodes:
                        self._remove([sibling])
            self.nodes.add(new_id)
            if weapon_set:
                self.weapon_sets[new_id] = weapon_set
        return route

    def dependents(self, node_id: int) -> list[int]:
        """Other allocated nodes that would be removed with ``node_id`` (they would lose their
        connection to a start, their unlock condition or their multi-choice parent)."""
        node_id = int(node_id)
        if node_id not in self.nodes or node_id in self.starts:
            return []
        remaining = set(self.nodes) - {node_id}
        return sorted(remaining - self._stable(remaining))

    def deallocate(self, node_id: int, *, cascade: bool = True) -> list[int]:
        """Remove ``node_id``. Nodes that depend on it are removed too when ``cascade`` (default);
        with ``cascade=False`` an :class:`AllocationError` (``has-dependents``) is raised instead.
        Start nodes cannot be removed (``start-node``). Returns every removed id (target first)."""
        node_id = int(node_id)
        if node_id not in self.nodes:
            return []
        if node_id in self.starts:
            raise AllocationError("start-node", "Starting nodes cannot be deallocated", [node_id])
        dependents = self.dependents(node_id)
        if dependents and not cascade:
            raise AllocationError("has-dependents",
                                  f"{len(dependents)} allocated passives depend on this one", dependents)
        self._remove([node_id] + dependents)
        return [node_id] + dependents

    def toggle(self, node_id: int) -> tuple[list[int], list[int]]:
        """Click behaviour: allocate (with path) if free, deallocate (cascading) if taken.
        Returns ``(added, removed)``."""
        if int(node_id) in self.nodes:
            return [], self.deallocate(node_id)
        return self.allocate(node_id), []

    def _stable(self, nodes: set[int]) -> set[int]:
        """Largest subset of ``nodes`` that is connected to the starts and satisfies every rule."""
        current = set(nodes)
        while True:
            keep = self.tree.connected(current, self.starts)
            keep = {n for n in keep
                    if self._unlocked(self.tree.nodes[n], keep)
                    and (self.tree.nodes[n].choice_of is None or self.tree.nodes[n].choice_of in keep)}
            if keep == current:
                return keep
            current = keep

    def _prune(self) -> list[int]:
        removed = sorted(self.nodes - self._stable(self.nodes) - self.starts)
        self._remove(removed)
        return removed

    # ---- choices
    def set_attribute(self, node_id: int, attribute: str | None) -> None:
        """Choose what a "+5 to any Attribute" node grants ("str", "dex", "int"; None = undecided)."""
        node = self.tree.node(node_id)
        if not node.attribute:
            raise AllocationError("not-attribute", f"{node.name or node.id} is not an attribute passive",
                                  [node.id])
        if attribute is None:
            self.attributes.pop(node.id, None)
            return
        if attribute not in ATTRIBUTES:
            raise ValueError(f"attribute must be one of {ATTRIBUTES}")
        self.attributes[node.id] = attribute

    def set_weapon_set(self, node_id: int, weapon_set: int) -> None:
        """Move an allocated main-tree node to weapon set 1 / 2, or back to both sets (0)."""
        node = self.tree.node(node_id)
        if weapon_set not in (0, 1, 2):
            raise ValueError("weapon_set must be 0, 1 or 2")
        if node.id not in self.nodes or node.is_start:
            raise AllocationError("not-allocated", f"{node.name or node.id} is not an allocated passive",
                                  [node.id])
        if weapon_set and node.ascendancy is not None:
            raise AllocationError("weapon-set", "Ascendancy passives cannot belong to a weapon set", [node.id])
        if weapon_set:
            self.weapon_sets[node.id] = weapon_set
        else:
            self.weapon_sets.pop(node.id, None)

    # ---- counting
    def points(self, *, level: int | None = None, quest_points: int = QUEST_PASSIVE_POINTS) -> Points:
        """Points spent and (passive tree) the budgets.

        ``level`` limits the passive budget to what a character of that level has; without it the
        level-100 maximum (123) is used. Start nodes, free nodes and multi-choice options cost nothing.
        """
        passive = ascendancy = ws1 = ws2 = granted = weapon_granted = sockets = 0
        by_subtree: dict[str, int] = {}
        for node_id in self.nodes:
            node = self.tree.nodes.get(node_id)
            if node is None:
                continue
            granted += node.granted_points
            weapon_granted += node.weapon_points
            if node.is_start or node.free or node.choice_of is not None:
                continue
            if node.is_jewel_socket:
                sockets += 1
            if node.ascendancy is not None:
                ascendancy += 1
            elif self.weapon_sets.get(node_id) == 1:
                ws1 += 1
            elif self.weapon_sets.get(node_id) == 2:
                ws2 += 1
            else:
                passive += 1
            if node.subtree:
                by_subtree[node.subtree] = by_subtree.get(node.subtree, 0) + 1
        if self.tree.kind != PASSIVE:
            return Points(passive=passive, jewel_sockets=sockets, by_subtree=by_subtree)
        base = MAX_PASSIVE_POINTS if level is None else passive_points_at_level(level, quest_points)
        return Points(passive=passive, ascendancy=ascendancy, weapon_set_1=ws1, weapon_set_2=ws2,
                      granted=granted, weapon_granted=weapon_granted, jewel_sockets=sockets,
                      passive_limit=base + granted, ascendancy_limit=MAX_ASCENDANCY_POINTS,
                      weapon_set_limit=MAX_WEAPON_SET_POINTS + weapon_granted)

    def stat_lines(self) -> list[tuple[Node, str]]:
        """Every stat line of every allocated node (overrides applied), ordered by node name."""
        out: list[tuple[Node, str]] = []
        for node_id in self.nodes:
            if node_id in self.tree.nodes:
                node = self.node(node_id)
                out.extend((node, line) for line in node.stats)
        out.sort(key=lambda item: (item[0].name, item[0].id))
        return out

    # ---- validation
    def validate(self, *, limits: bool = True, level: int | None = None) -> list[Problem]:
        """Check the allocation against the game's rules. An empty list means it is valid.

        Imports are accepted as-is (see ``from_dict``); call this to tell the user what is wrong with a
        build made for another patch instead of silently changing it.
        """
        problems: list[Problem] = []
        tree = self.tree
        if self.unknown_nodes:
            problems.append(Problem("unknown-node", f"{len(self.unknown_nodes)} node ids do not exist in "
                                    f"tree version {tree.version}", tuple(
                                        n for n in self.unknown_nodes if isinstance(n, int))))
        if tree.kind == PASSIVE and self.cls is None and self.nodes:
            problems.append(Problem("no-class", "No class selected", ()))
        grouped: dict[str, list[int]] = {}
        for node_id in sorted(self.nodes):
            node = tree.nodes.get(node_id)
            if node is None:
                grouped.setdefault("unknown-node", []).append(node_id)
                continue
            code = self._usable(node)
            if code is None and not self._unlocked(node, self.nodes):
                code = "locked"
            if code:
                grouped.setdefault(code, []).append(node_id)
            if node.choice_of is not None and node.choice_of not in self.nodes:
                grouped.setdefault("choice-orphan", []).append(node_id)
        text = {
            "unknown-node": "node ids do not exist in this tree",
            "not-allocatable": "nodes cannot be allocated on the tree",
            "wrong-class": "nodes are another class's starting point",
            "wrong-ascendancy": "ascendancy passives do not belong to the selected ascendancy",
            "locked": "nodes have an unmet unlock requirement",
            "choice-orphan": "options are allocated without their multi-choice passive",
        }
        for code, ids in grouped.items():
            problems.append(Problem(code, f"{len(ids)} {text[code]}", tuple(ids)))
        for parent, options in tree._options.items():
            taken = [o for o in options if o in self.nodes]
            if len(taken) > 1:
                problems.append(Problem("choice-conflict", f"{tree.nodes[parent].name}: only one option "
                                        f"may be allocated", tuple(taken)))
        known = {n for n in self.nodes if n in tree.nodes and not tree.nodes[n].is_mastery}
        loose = sorted(known - tree.connected(known, self.starts) - self.starts)
        if loose:
            problems.append(Problem("disconnected", f"{len(loose)} allocated passives are not connected "
                                    f"to a starting point", tuple(loose)))
        if limits and tree.kind == PASSIVE:
            points = self.points(level=level)
            for used, limit, label in ((points.passive, points.passive_limit, "passive"),
                                       (points.ascendancy, points.ascendancy_limit, "ascendancy"),
                                       (points.weapon_set_1, points.weapon_set_limit, "weapon set I"),
                                       (points.weapon_set_2, points.weapon_set_limit, "weapon set II")):
                if limit is not None and used > limit:
                    problems.append(Problem("over-budget", f"{used} {label} points used, {limit} available"))
        return problems

    @property
    def is_valid(self) -> bool:
        return not self.validate()

    # ---- export / import
    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form: tree kind + version, class, ascendancy and the sorted node id list.

        Start nodes are left out (they follow from class / ascendancy). Unknown ids carried over from an
        import are written back so a round trip never loses data.
        """
        starts = self.starts
        data: dict[str, Any] = {
            "schema": 1, "tree": self.tree.kind,
            "version": self.imported_version or self.tree.version,
            "nodes": sorted(n for n in self.nodes if n not in starts),
        }
        if self.tree.kind == PASSIVE:
            data["class"] = self.class_name
            data["ascendancy"] = self.ascendancy_name
            data["ascendancy_id"] = self.ascendancy.id if self.ascendancy else None
        if self.attributes:
            data["attributes"] = {str(k): v for k, v in sorted(self.attributes.items())}
        if self.weapon_sets:
            data["weapon_sets"] = {str(k): v for k, v in sorted(self.weapon_sets.items())}
        if self.unknown_nodes:
            data["unknown_nodes"] = list(self.unknown_nodes)
        return data

    @classmethod
    def from_dict(cls, tree: Tree, data: Mapping[str, Any]) -> "Allocation":
        """Rebuild an allocation from ``to_dict`` output (or any mapping with the same keys).

        Lenient by design: the node list is taken as given, ids missing from this tree version go to
        ``unknown_nodes`` and nothing is re-pathed, so builds from other patches are preserved. Use
        ``validate()`` afterwards. Raises :class:`TreeError` only for a structurally wrong document
        (wrong tree kind, nodes not a list, unknown class / ascendancy).
        """
        if not isinstance(data, Mapping):
            raise TreeError("allocation document must be an object")
        kind = data.get("tree", tree.kind)
        if kind != tree.kind:
            raise TreeError(f"allocation is for the {kind} tree, not the {tree.kind} tree")
        nodes = data.get("nodes") or []
        if not isinstance(nodes, (list, tuple)):
            raise TreeError("allocation 'nodes' must be a list")
        ascendancy = data.get("ascendancy_id") or data.get("ascendancy")
        alloc = cls.from_nodes(tree, list(nodes) + list(data.get("unknown_nodes") or []),
                               class_name=data.get("class"), ascendancy=ascendancy)
        version = data.get("version")
        alloc.imported_version = str(version) if version and str(version) != tree.version else None
        for key, value in (data.get("attributes") or {}).items():
            node = tree.get(key)
            if node and node.attribute and value in ATTRIBUTES and node.id in alloc.nodes:
                alloc.attributes[node.id] = value
        for key, value in (data.get("weapon_sets") or {}).items():
            node = tree.get(key)
            if node and value in (1, 2) and node.id in alloc.nodes and not node.is_start:
                alloc.weapon_sets[node.id] = value
        return alloc

    @classmethod
    def from_nodes(cls, tree: Tree, node_ids: Iterable[Any], *, class_name: str | int | None = None,
                   ascendancy: str | None = None) -> "Allocation":
        """Allocation from a bare id list (PoB import, pasted build). Class and ascendancy are inferred
        from the nodes when not given: the ascendancy from ascendancy passives present, the class from
        the ascendancy or from a class-start node in the list (a start shared by two classes resolves to
        the first of them). Ids that are not in the tree are collected in ``unknown_nodes``.
        """
        known: list[int] = []
        unknown: list[Any] = []
        for raw in node_ids:
            node = tree.get(raw)
            if node is None:
                unknown.append(raw)
            else:
                known.append(node.id)
        alloc = cls(tree)
        if tree.kind == PASSIVE:
            asc = tree.ascendancy(ascendancy) if ascendancy else None
            if ascendancy and asc is None:
                raise TreeError(f"unknown ascendancy: {ascendancy}")
            chosen = tree.get_class(class_name) if class_name is not None else None
            if class_name is not None and chosen is None:
                raise TreeError(f"unknown class: {class_name}")
            if asc is None:
                owners = {tree.nodes[n].ascendancy for n in known if tree.nodes[n].ascendancy}
                if len(owners) == 1:
                    owner = owners.pop()
                    asc = next((a for a in tree.ascendancies() if a.id == owner
                                and (chosen is None or a.class_name == chosen.name)), None)
            if chosen is None and asc is not None:
                chosen = tree.get_class(asc.class_name)
            if chosen is None:
                for node_id in known:
                    if tree.nodes[node_id].type == "class_start":
                        candidates = tree.classes_at(node_id)
                        if candidates:
                            chosen = candidates[0]
                            break
            if asc is not None and chosen is not None and asc.class_name != chosen.name:
                raise TreeError(f"{asc.name} is not a {chosen.name} ascendancy")
            alloc.cls, alloc.ascendancy = chosen, asc
            alloc.nodes |= alloc.starts
        alloc.nodes.update(known)
        alloc.unknown_nodes = unknown
        return alloc

    def to_code(self) -> str:
        """Compact shareable text form of ``to_dict`` (``poe2mt-tree:1:<base64url>``)."""
        raw = json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True).encode("utf-8")
        return CODE_PREFIX + base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii").rstrip("=")

    @classmethod
    def from_code(cls, tree: Tree, code: str) -> "Allocation":
        """Inverse of ``to_code``. Raises :class:`TreeError` for anything that is not such a code."""
        code = (code or "").strip()
        if not code.startswith(CODE_PREFIX):
            raise TreeError("not an OpenExile tree code")
        body = code[len(CODE_PREFIX):]
        try:
            raw = zlib.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, zlib.error, UnicodeDecodeError) as exc:
            raise TreeError(f"damaged tree code: {exc}") from exc
        return cls.from_dict(tree, data)


# ------------------------------------------------------------------------------------------ loading

_cache: dict[tuple[str, tuple[str, ...]], Tree] = {}
_cache_lock = threading.Lock()


def bundled_dir() -> Path:
    """``data/trees`` of this checkout / install."""
    return Path(__file__).resolve().parent.parent / "data" / "trees"


def _user_dir() -> Path | None:
    try:
        from core import storage
        return storage.data_dir(create=False) / "trees"
    except Exception:  # noqa: BLE001 - storage is optional here; bundled data still works
        return None


def search_dirs() -> list[Path]:
    """Where tree data is looked for, in priority order: ``$POE2MT_TREES_DIR`` (if set), the user's
    data dir ``<XDG data>/trees`` (a newer snapshot written by ``fetch_trees.py --out``), the bundle."""
    dirs: list[Path] = []
    env = os.environ.get(_ENV_DIR)
    if env:
        dirs.append(Path(env).expanduser())
    user = _user_dir()
    if user is not None:
        dirs.append(user)
    dirs.append(bundled_dir())
    return dirs


def manifest(data_dir: str | os.PathLike | None = None) -> dict[str, Any]:
    """``manifest.json`` of ``data_dir`` (default: the bundle). Empty dict when missing / unreadable."""
    path = Path(data_dir) if data_dir else bundled_dir()
    try:
        data = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_from(kind: str, directory: Path, verify: bool) -> Tree:
    path = directory / f"{kind}.json"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise TreeDataError(f"{path}: {exc.strerror or exc}") from exc
    info = manifest(directory)
    expected = ((info.get("files") or {}).get(path.name) or {}).get("sha256")
    if verify and expected and hashlib.sha256(raw).hexdigest() != expected:
        raise TreeDataError(f"{path}: checksum does not match manifest.json (file damaged or edited)")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TreeDataError(f"{path}: not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise TreeDataError(f"{path}: expected a JSON object")
    tree = Tree(data, path=path, manifest_data=info)
    if tree.kind != kind:
        raise TreeDataError(f"{path}: contains a {tree.kind} tree")
    return tree


def load(kind: str = PASSIVE, *, data_dir: str | os.PathLike | None = None, verify: bool = True,
         reload: bool = False) -> Tree:
    """Load (and cache) a tree. ``kind`` is ``"passive"`` or ``"atlas"``.

    With ``data_dir`` only that directory is used. Otherwise every directory of :func:`search_dirs` is
    tried and the newest valid snapshot wins (``$POE2MT_TREES_DIR`` always wins when valid); a damaged
    or too-new user copy silently falls back to the bundled one. ``verify`` checks the file against the
    manifest checksum. Raises :class:`TreeDataError` when nothing usable is found.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    dirs = [Path(data_dir)] if data_dir else search_dirs()
    key = (kind, tuple(str(d) for d in dirs))
    with _cache_lock:
        if not reload and key in _cache:
            return _cache[key]
        errors: list[str] = []
        candidates: list[Tree] = []
        forced = bool(os.environ.get(_ENV_DIR)) and not data_dir
        for index, directory in enumerate(dirs):
            try:
                tree = _load_from(kind, directory, verify)
            except TreeDataError as exc:
                errors.append(str(exc))
                continue
            if forced and index == 0:
                candidates = [tree]
                break
            candidates.append(tree)
        if not candidates:
            raise TreeDataError(f"No usable {kind} tree data. Run `python3 dev/fetch_trees.py`. "
                                + " | ".join(errors))
        best = max(candidates, key=lambda t: t.fetched_at or 0.0)       # ties keep the earlier dir
        _cache[key] = best
        return best


def load_passive(**kwargs: Any) -> Tree:
    """The character passive skill tree with classes and ascendancies."""
    return load(PASSIVE, **kwargs)


def load_atlas(**kwargs: Any) -> Tree:
    """The Atlas passive tree (generic tree plus league subtrees)."""
    return load(ATLAS, **kwargs)


def clear_cache() -> None:
    """Forget loaded trees (tests, or after ``fetch_trees.py`` refreshed the data)."""
    with _cache_lock:
        _cache.clear()


_ = (bisect, Sequence)      # kept importable for callers that star-import typing helpers
