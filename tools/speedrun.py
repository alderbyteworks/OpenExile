"""Speedrun Timer (PRG-02 / AUX-10): run identity (route + revision, character, league), act and area splits to
hundredths, automatic splits from Client.txt area changes (core.gamelog) with a manual fallback, personal best,
history, run comparison, practice vs competitive flags, delete run, the optional 1.0 route, and a pinned
timer overlay.

Route data: data/campaign/routes.json + world_areas.json (see data/campaign/manifest.json).
Overrides the legacy ``panels.speedrun`` page; its ``splits(id, title, seconds)`` rows stay readable as
"Legacy timer splits" in the history.

GTK-free model first (tested in tests/test_workspace.py), GTK page below.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

KEYS = ("Speedrun",)

SPLIT_COMMAND = "speedrun.split"
TOGGLE_COMMAND = "speedrun.toggle"
MODES = ("practice", "competitive")

# --------------------------------------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------------------------------------


def format_time(seconds: Optional[float], *, hundredths: bool = True) -> str:
    """``3723.456`` → ``1:02:03.45``; ``184.2`` → ``3:04.20``; ``None`` → ``—``. Truncates, never rounds up."""
    if seconds is None:
        return "—"
    negative = seconds < 0
    total_cs = int(abs(seconds) * 100 + 1e-6)
    cs = total_cs % 100
    s = total_cs // 100
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    text = f"{h}:{m:02}:{sec:02}" if h else f"{m}:{sec:02}"
    if hundredths:
        text += f".{cs:02}"
    return ("-" if negative else "") + text


def format_delta(seconds: Optional[float]) -> str:
    """Signed comparison text: ``+0:05.10`` (behind) / ``−1:02.30`` (ahead)."""
    if seconds is None:
        return "—"
    sign = "+" if seconds > 0 else ("−" if seconds < 0 else "±")
    return sign + format_time(abs(seconds))


# --------------------------------------------------------------------------------------------------------
# Routes (GTK-free)
# --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Segment:
    key: str
    title: str
    areas: tuple
    act: Optional[int] = None
    interlude: Optional[int] = None
    any_prefix: str = ""

    def contains(self, area_id: str) -> bool:
        low = area_id.casefold()
        if any(a.casefold() == low for a in self.areas):
            return True
        return bool(self.any_prefix) and low.startswith(self.any_prefix.casefold()) and not low.endswith("_town")


@dataclass(frozen=True)
class Route:
    id: str
    revision: int
    title: str
    description: str
    provisional: bool
    segments: tuple

    def segment_index(self, area_id: str) -> Optional[int]:
        for index, segment in enumerate(self.segments):
            if segment.contains(area_id):
                return index
        return None

    @property
    def area_ids(self) -> list:
        return [a for s in self.segments for a in s.areas]


def _data_dir(root) -> Path:
    return Path(root) / "data" / "campaign"


def load_routes(root) -> tuple[dict, str]:
    """``({route id: Route}, default id)`` from ``data/campaign/routes.json``. Raises on a missing file."""
    data = json.loads((_data_dir(root) / "routes.json").read_text(encoding="utf-8"))
    routes = {}
    for r in data.get("routes", []):
        segs = tuple(Segment(s["key"], s["title"], tuple(s.get("areas", ())), s.get("act"), s.get("interlude"),
                             s.get("any_prefix", "")) for s in r.get("segments", []))
        routes[r["id"]] = Route(r["id"], int(r.get("revision", 1)), r.get("title", r["id"]),
                                r.get("description", ""), bool(r.get("provisional")), segs)
    default = data.get("default") if data.get("default") in routes else next(iter(routes), "")
    return routes, default


def load_area_table(root) -> dict:
    """``{area id: {name, act, level, ...}}`` from ``data/campaign/world_areas.json`` ({} when missing)."""
    try:
        return json.loads((_data_dir(root) / "world_areas.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def data_fetched(root) -> Optional[str]:
    try:
        return json.loads((_data_dir(root) / "manifest.json").read_text(encoding="utf-8")).get("fetched")
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------------------------------------
# Clock and split tracking (GTK-free)
# --------------------------------------------------------------------------------------------------------


class RunClock:
    """Start / pause / resume stopwatch on a monotonic clock (injectable for tests)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, offset: float = 0.0):
        self.clock = clock
        self.base = float(offset)
        self.started_at: Optional[float] = None
        self.paused_ever = False
        self.ever_started = offset > 0

    @property
    def running(self) -> bool:
        return self.started_at is not None

    def start(self) -> None:
        if self.started_at is None:
            if self.ever_started:
                self.paused_ever = True     # resuming after a pause
            self.started_at = self.clock()
            self.ever_started = True

    def pause(self) -> None:
        if self.started_at is not None:
            self.base += self.clock() - self.started_at
            self.started_at = None
            self.paused_ever = True

    def elapsed(self) -> float:
        return self.base + (self.clock() - self.started_at if self.started_at is not None else 0.0)

    def reset(self) -> None:
        self.base, self.started_at, self.paused_ever, self.ever_started = 0.0, None, False, False


@dataclass
class Split:
    kind: str            # "area" | "act"
    key: str             # area id, or segment key
    name: str
    segment: int
    t: float
    source: str = "auto"  # "auto" | "manual"


class SplitTracker:
    """Turns first entries into route areas into area splits, and moving into a later segment into act splits.

    * An area splits once, on its first entry (re-entries, towns, hideouts and off-route areas are ignored).
    * Entering an area of segment k completes every earlier, unfinished segment at that moment.
    * ``finish`` completes the current segment; ``manual_split`` / ``manual_next_act`` are the fallback when
      no game log is available.
    """

    def __init__(self, route: Route, names: Optional[dict] = None, splits: Optional[list] = None):
        self.route = route
        self.names = {k.casefold(): (v.get("name") if isinstance(v, dict) else v) for k, v in (names or {}).items()}
        self.splits: list[Split] = []
        self.area_done: set = set()
        self.segments_done: set = set()
        self.current = 0
        for split in splits or ():
            self._restore(split)

    def _restore(self, split: Split) -> None:
        self.splits.append(split)
        if split.kind == "area":
            self.area_done.add(split.key.casefold())
            self.current = max(self.current, split.segment)
        else:
            self.segments_done.add(split.segment)
            self.current = max(self.current, min(split.segment + 1, len(self.route.segments) - 1))

    def name_of(self, area_id: str) -> str:
        return self.names.get(area_id.casefold()) or area_id

    @property
    def finished(self) -> bool:
        return len(self.segments_done) >= len(self.route.segments)

    def _complete_until(self, index: int, t: float, source: str) -> list:
        out = []
        for k in range(index):
            if k not in self.segments_done:
                self.segments_done.add(k)
                seg = self.route.segments[k]
                split = Split("act", seg.key, seg.title, k, t, source)
                self.splits.append(split)
                out.append(split)
        return out

    def feed_area(self, area_id: str, t: float, source: str = "auto") -> list:
        """New splits caused by entering ``area_id`` at run time ``t``."""
        from core.gamelog import classify_area
        canonical = classify_area(area_id).canonical_id if area_id else ""
        if not canonical or self.finished:
            return []
        index = self.route.segment_index(canonical)
        if index is None or index in self.segments_done:
            return []
        out = self._complete_until(index, t, source)
        self.current = max(self.current, index)
        key = canonical.casefold()
        if key not in self.area_done:
            self.area_done.add(key)
            split = Split("area", canonical, self.name_of(canonical), index, t, source)
            self.splits.append(split)
            out.append(split)
        return out

    def next_area(self) -> Optional[str]:
        """The next route area of the current segment that has not split yet."""
        if self.finished:
            return None
        for area in self.route.segments[self.current].areas:
            if area.casefold() not in self.area_done:
                return area
        return None

    def manual_split(self, t: float) -> list:
        area = self.next_area()
        if area is not None:
            return self.feed_area(area, t, "manual")
        return self.manual_next_act(t)

    def manual_next_act(self, t: float) -> list:
        if self.finished:
            return []
        out = self._complete_until(self.current + 1, t, "manual")
        if self.current + 1 < len(self.route.segments):
            self.current += 1
        return out

    def finish(self, t: float, source: str = "manual") -> list:
        return self._complete_until(len(self.route.segments), t, source)

    def segment_times(self) -> dict:
        """``{segment index: duration}`` for completed segments."""
        acts = sorted((s for s in self.splits if s.kind == "act"), key=lambda s: s.segment)
        out, prev = {}, 0.0
        for s in acts:
            out[s.segment] = s.t - prev
            prev = s.t
        return out


# --------------------------------------------------------------------------------------------------------
# Storage (GTK-free)
# --------------------------------------------------------------------------------------------------------


@dataclass
class Run:
    id: int
    route_id: str
    route_rev: int
    route_title: str
    character: str
    league: str
    mode: str
    status: str            # active | finished | abandoned
    started_at: float
    ended_at: Optional[float]
    elapsed: float
    paused: bool
    autosplit: bool
    note: str = ""

    @property
    def finished(self) -> bool:
        return self.status == "finished"


class SpeedrunStore:
    COLUMNS = "id,route_id,route_rev,route_title,character,league,mode,status,started_at,ended_at,elapsed,paused,autosplit,note"

    def __init__(self, db: sqlite3.Connection):
        from core import storage
        self.db = db
        storage.migrate(db, "speedrun", [storage.Migration(1, """
            CREATE TABLE IF NOT EXISTS speedrun_runs(
                id INTEGER PRIMARY KEY, route_id TEXT NOT NULL, route_rev INTEGER NOT NULL, route_title TEXT NOT NULL,
                character TEXT NOT NULL DEFAULT '', league TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'practice', status TEXT NOT NULL DEFAULT 'active',
                started_at REAL NOT NULL, ended_at REAL, elapsed REAL NOT NULL DEFAULT 0,
                paused INTEGER NOT NULL DEFAULT 0, autosplit INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS speedrun_splits(
                id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES speedrun_runs(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL, segment INTEGER NOT NULL,
                t REAL NOT NULL, source TEXT NOT NULL DEFAULT 'auto');
            CREATE INDEX IF NOT EXISTS speedrun_splits_run ON speedrun_splits(run_id);
        """, "runs with route identity and splits")])

    def _run(self, row) -> Run:
        return Run(row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9], row[10],
                   bool(row[11]), bool(row[12]), row[13])

    def create_run(self, route: Route, character: str, league: str, mode: str) -> Run:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO speedrun_runs(route_id, route_rev, route_title, character, league, mode, status, started_at)"
                " VALUES(?,?,?,?,?,?,'active',?)",
                (route.id, route.revision, route.title, character.strip(), league.strip(),
                 mode if mode in MODES else "practice", time.time()))
        return self.get(cur.lastrowid)

    def get(self, run_id: int) -> Optional[Run]:
        row = self.db.execute(f"SELECT {self.COLUMNS} FROM speedrun_runs WHERE id=?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def runs(self, route_id: Optional[str] = None) -> list[Run]:
        sql = f"SELECT {self.COLUMNS} FROM speedrun_runs"
        args: tuple = ()
        if route_id:
            sql += " WHERE route_id=?"
            args = (route_id,)
        return [self._run(r) for r in self.db.execute(sql + " ORDER BY started_at DESC, id DESC", args)]

    def active_run(self) -> Optional[Run]:
        row = self.db.execute(f"SELECT {self.COLUMNS} FROM speedrun_runs WHERE status='active' "
                              "ORDER BY started_at DESC LIMIT 1").fetchone()
        return self._run(row) if row else None

    def add_splits(self, run_id: int, splits: list, elapsed: float) -> None:
        with self.db:
            self.db.executemany("INSERT INTO speedrun_splits(run_id, kind, key, name, segment, t, source) "
                                "VALUES(?,?,?,?,?,?,?)",
                                [(run_id, s.kind, s.key, s.name, s.segment, s.t, s.source) for s in splits])
            self.db.execute("UPDATE speedrun_runs SET elapsed=? WHERE id=?", (elapsed, run_id))

    def update_progress(self, run_id: int, elapsed: float, *, paused: Optional[bool] = None,
                        autosplit: Optional[bool] = None) -> None:
        sets, args = ["elapsed=?"], [elapsed]
        if paused:
            sets.append("paused=1")
        if autosplit:
            sets.append("autosplit=1")
        with self.db:
            self.db.execute(f"UPDATE speedrun_runs SET {', '.join(sets)} WHERE id=?", (*args, run_id))

    def end_run(self, run_id: int, elapsed: float, status: str) -> None:
        with self.db:
            self.db.execute("UPDATE speedrun_runs SET status=?, elapsed=?, ended_at=? WHERE id=?",
                            (status, elapsed, time.time(), run_id))

    def splits(self, run_id: int) -> list[Split]:
        return [Split(r[0], r[1], r[2], r[3], r[4], r[5]) for r in self.db.execute(
            "SELECT kind, key, name, segment, t, source FROM speedrun_splits WHERE run_id=? ORDER BY t, id",
            (run_id,))]

    def delete_run(self, run_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM speedrun_splits WHERE run_id=?", (run_id,))
            self.db.execute("DELETE FROM speedrun_runs WHERE id=?", (run_id,))

    def personal_best(self, route_id: str, route_rev: Optional[int] = None) -> Optional[Run]:
        sql = f"SELECT {self.COLUMNS} FROM speedrun_runs WHERE route_id=? AND status='finished'"
        args: list = [route_id]
        if route_rev is not None:
            sql += " AND route_rev=?"
            args.append(route_rev)
        row = self.db.execute(sql + " ORDER BY elapsed ASC LIMIT 1", args).fetchone()
        return self._run(row) if row else None

    def best_segments(self, route_id: str) -> dict:
        """``{segment index: best duration}`` over finished runs of a route (sum of best)."""
        best: dict = {}
        for run in self.runs(route_id):
            if not run.finished:
                continue
            tracker_times = segment_durations(self.splits(run.id))
            for seg, dur in tracker_times.items():
                if dur > 0 and (seg not in best or dur < best[seg]):
                    best[seg] = dur
        return best

    def legacy_splits(self) -> list[tuple[str, float]]:
        """Rows of the legacy panels.py ``splits`` table (read-only), oldest first."""
        try:
            return [(r[0], float(r[1])) for r in self.db.execute("SELECT title, seconds FROM splits ORDER BY id")]
        except sqlite3.Error:
            return []


def segment_durations(splits: list) -> dict:
    acts = sorted((s for s in splits if s.kind == "act"), key=lambda s: s.segment)
    out, prev = {}, 0.0
    for s in acts:
        out[s.segment] = s.t - prev
        prev = s.t
    return out


def compare_splits(current: list, reference: list) -> dict:
    """``{(kind, key lower): delta seconds}`` of ``current`` against ``reference`` (missing → absent)."""
    ref = {(s.kind, s.key.casefold()): s.t for s in reference}
    return {(s.kind, s.key.casefold()): s.t - ref[(s.kind, s.key.casefold())]
            for s in current if (s.kind, s.key.casefold()) in ref}


def eligibility(run: Run, route: Optional[Route], *, identity_linked: bool = False) -> tuple[bool, list[str]]:
    """Leaderboard eligibility per the documented rules: competitive, never paused, auto-split, finished,
    non-provisional route, linked identity. Returns (eligible, reasons it is not)."""
    reasons = []
    if run.mode != "competitive":
        reasons.append("Practice run")
    if run.paused:
        reasons.append("Paused at least once")
    if not run.autosplit:
        reasons.append("No automatic splits (game log)")
    if not run.finished:
        reasons.append("Not finished")
    if route is None or route.provisional or route.revision != run.route_rev:
        reasons.append("Route is provisional or changed since")
    if not identity_linked:
        reasons.append("Leaderboard identity not linked")
    return not reasons, reasons


# --------------------------------------------------------------------------------------------------------
# Auto-split source (worker thread, no GTK)
# --------------------------------------------------------------------------------------------------------


class AutoSplitter:
    """Follows Client.txt in a daemon thread and reports area entries. ``on_area(event)`` and
    ``on_status(state, text)`` are called from the worker thread."""

    def __init__(self, log_path: Optional[str], names: dict, on_area: Callable, on_status: Callable):
        self.log_path, self.names = log_path, names
        self.on_area, self.on_status = on_area, on_status
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="speedrun-log", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _resolve_path(self) -> Optional[Path]:
        if self.log_path:
            return Path(self.log_path)
        try:
            from core import platform as plat
            inst = plat.discover(config=plat.load_config()).best()
            return Path(inst.log_path) if inst and inst.log_path else None
        except Exception:
            return None

    def _run(self) -> None:
        from core import gamelog
        path = self._resolve_path()
        if path is None:
            self.on_status("missing", "Game log not found - choose Client.txt or split manually.")
            return
        tailer = gamelog.LogTailer(path, gamelog.LogParser(area_names=self.names), start="end")
        announced = None
        while not self._stop.is_set():
            events = tailer.poll()
            state = ("watching", f"Auto-split: watching {path}") if tailer.exists else \
                ("waiting", f"Waiting for {path} (start the game)")
            if tailer.last_error:
                state = ("error", f"Game log unreadable: {tailer.last_error}")
            if state != announced:
                self.on_status(*state)
                announced = state
            for event in events:
                if isinstance(event, gamelog.AreaEntered) and event.area_id:
                    self.on_area(event)
            self._stop.wait(0.1)


# --------------------------------------------------------------------------------------------------------
# GTK page
# --------------------------------------------------------------------------------------------------------

_CSS = b"""
.sr-clock { font-family: monospace; font-size: 46px; font-weight: bold; color: @mt_ivory; }
.sr-clock.running { color: @mt_gold_bright; }
.sr-clock.paused { color: @mt_amber; }
.sr-clock.finished { color: @mt_green; }
.sr-clock-small { font-family: monospace; font-size: 26px; font-weight: bold; color: @mt_gold_bright; }
.sr-where { font-family: serif; font-size: 1.15em; color: @mt_gold; }
"""


def build(ctx, key):
    from core import storage, ui
    from tools.notes import _install_css
    _install_css(_CSS)
    try:
        store = SpeedrunStore(ctx.db)
        routes, default = load_routes(ctx.root)
    except storage.MigrationError as exc:
        page = ui.Page(subtitle="Speedrun storage could not be opened")
        page.add(ui.error_view("Speedrun storage unavailable", str(exc)))
        return page
    except (OSError, ValueError, KeyError) as exc:
        page = ui.Page(subtitle="Route data missing")
        page.add(ui.error_view("Campaign route data could not be read", f"data/campaign/routes.json: {exc}"))
        return page
    return _SpeedrunView(ctx, store, routes, default).page


def _register_commands():
    from core.commands import Command, SCOPE_GLOBAL, registry
    reg = registry()
    for cid, title, desc in ((SPLIT_COMMAND, "Speedrun split", "Record the next split (manual fallback)."),
                             (TOGGLE_COMMAND, "Speedrun start / pause", "Start, pause or resume the run timer.")):
        if cid not in {c.id for c in reg.commands()}:
            reg.register(Command(cid, title, None, SCOPE_GLOBAL, desc, destination=None, category="Speedrun"))
    return reg


class _SpeedrunView:
    def __init__(self, ctx, store: SpeedrunStore, routes: dict, default_route: str):
        from core import storage, ui
        from gi.repository import Gtk, GLib

        self.ctx, self.store, self.routes = ctx, store, routes
        self.areas = load_area_table(ctx.root)
        self.prefs = storage.get_settings().namespace("speedrun", {
            "route": default_route, "character": "", "league": "", "mode": "practice", "log_path": "",
            "support_1_0": False, "compare": "pb"})
        self.reg = _register_commands()
        self.run: Optional[Run] = None
        self.clock = RunClock()
        self.tracker: Optional[SplitTracker] = None
        self.reference: list = []
        self.autosplit: Optional[AutoSplitter] = None
        self.auto_state = ("idle", "")
        self.selected_history: Optional[Run] = None
        self.tick_source = None
        self.overlay_panel = None
        self.last_save = 0.0

        route_id = self.prefs.get_str("route")
        if route_id not in routes:
            route_id = default_route
        self.route_menu = ui.dropdown([(r.id, r.title) for r in routes.values()], route_id, self._route_changed,
                                      width=260)
        self.char_entry = Gtk.Entry(placeholder_text="Character", text=self.prefs.get_str("character"))
        self.char_entry.set_width_chars(14)
        self.char_entry.connect("changed", lambda e: self.prefs.set("character", e.get_text()))
        self.league_entry = Gtk.Entry(placeholder_text="League", text=self.prefs.get_str("league"))
        self.league_entry.set_width_chars(12)
        self.league_entry.connect("changed", lambda e: self.prefs.set("league", e.get_text()))
        self.mode = ui.SegmentedControl([("practice", "Practice"), ("competitive", "Competitive")],
                                        MODES.index(self.prefs.get_str("mode")) if self.prefs.get_str("mode") in MODES else 0,
                                        lambda v: self.prefs.set("mode", v))
        pin = ui.button("Pin timer", self._toggle_overlay, icon_name="view-pin-symbolic",
                        tooltip="Show a compact timer over the game")
        self.page = ui.Page(subtitle="Campaign timer with act and area splits to hundredths. Splits follow your "
                                     "area changes in the game log; buttons work as a manual fallback.",
                            toolbar=ui.Toolbar(self.route_menu, self.char_entry, self.league_entry, self.mode,
                                               end=[pin]))
        self.route_note = ui.Banner("", "info")
        self.page.add(self.route_note)

        # -- timer card
        self.clock_label = ui.label("0:00.00", "sr-clock")
        self.where = ui.label("Ready", "sr-where")
        self.delta_label = ui.label("", "mt-muted")
        self.auto_pill = ui.status_pill("Auto-split idle", "neutral")
        info = ui.vbox(4)
        info.append(self.where)
        info.append(self.delta_label)
        info.append(self.auto_pill)
        info.set_valign(Gtk.Align.CENTER)
        top = ui.hbox(28)
        top.append(self.clock_label)
        top.append(info)
        self.start_button = ui.button("Start run", self._start_pause, kind="primary",
                                      icon_name="media-playback-start-symbolic")
        self.split_button = ui.button("Split", self._manual_split, icon_name="media-skip-forward-symbolic",
                                      tooltip="Record the next area (manual fallback)")
        self.act_button = ui.button("Next act", self._manual_act, icon_name="go-last-symbolic",
                                    tooltip="Close the current act now")
        self.finish_button = ui.button("Finish", self._finish, icon_name="emblem-ok-symbolic")
        self.abandon_button = ui.button("Abandon", self._abandon, kind="flat", icon_name="process-stop-symbolic")
        controls = ui.hbox(8)
        for b in (self.start_button, self.split_button, self.act_button, self.finish_button, self.abandon_button):
            controls.append(b)
        self.eligible_label = ui.label("", "mt-caption", wrap=True)
        timer_card = ui.Card(top, controls, self.eligible_label, kind="accent")

        # -- current splits table
        self.split_table = ui.DataTable([
            ui.Column(lambda r: r["name"], "Split", expand=True,
                      css=lambda r: "mt-strong mt-gold" if r["kind"] == "act" else None),
            ui.Column(lambda r: r["segment_title"], "Act", width=110),
            ui.Column(lambda r: r["t"], "Time", numeric=True, format=format_time, width=110),
            ui.Column(lambda r: r["seg"], "Segment", numeric=True, format=format_time, width=100),
            ui.Column(lambda r: r["delta"], "vs ref", numeric=True, format=format_delta, width=100,
                      css=lambda r: None if r["delta"] is None else ("mt-up" if r["delta"] < 0 else "mt-down")),
            ui.Column(lambda r: r["source"], "Source", width=80),
        ], sort=None, empty_text="No splits yet - start a run and enter an area", compact=True, selectable=False)
        self.split_states = ui.StateStack(self.split_table)
        self.compare_menu = ui.dropdown([("pb", "Compare: personal best"), ("selected", "Compare: selected run"),
                                         ("none", "No comparison")], self.prefs.get_str("compare") or "pb",
                                        self._compare_changed, width=220)
        splits_card = ui.Card(self.split_states, title="Splits", action=self.compare_menu, kind="")
        splits_card.set_vexpand(True)

        left = ui.vbox(12)
        left.append(timer_card)
        left.append(splits_card)
        left.set_hexpand(True)

        # -- right column: PB, history, comparison, leaderboard
        self.pb_tiles = ui.hbox(10)
        self.pb_total = ui.StatTile("Personal best")
        self.sob = ui.StatTile("Sum of best")
        self.runs_tile = ui.StatTile("Finished runs")
        for t in (self.pb_total, self.sob, self.runs_tile):
            t.set_hexpand(True)
            self.pb_tiles.append(t)
        self.history = ui.DataTable([
            ui.Column(lambda r: r.started_at, "Date", format=lambda v: ui.format_datetime(v, "%d %b %H:%M"), width=110),
            ui.Column(lambda r: r.character or "—", "Character", expand=True),
            ui.Column(lambda r: r.league or "—", "League", width=90),
            ui.Column(lambda r: r.elapsed, "Time", numeric=True, format=format_time, width=96),
            ui.Column(lambda r: r.status, "Status", width=80,
                      css=lambda r: {"finished": "mt-success", "abandoned": "mt-dim"}.get(r.status)),
            ui.Column(lambda r: "Comp." if r.mode == "competitive" else "Practice", "Mode", width=76),
        ], sort=None, empty_text="No runs on this route yet", on_select=self._history_selected, compact=True,
            min_height=200)
        self.delete_button = ui.button("Delete run", self._delete_run, kind="danger", small=True,
                                       icon_name="user-trash-symbolic")
        self.delete_button.set_sensitive(False)
        history_card = ui.Card(self.history, title="History", action=self.delete_button, kind="flush")
        self.compare_box = ui.vbox(6)
        compare_card = ui.Card(self.compare_box, title="Selected run")
        self.legacy_box = ui.vbox(4)
        self.board_card = ui.Card(title="Leaderboard")
        self.board_card.add(ui.label("Leaderboard submission needs a linked poe2mt.com identity and the recording-"
                                     "link review service. That service is not available to the Linux build, so "
                                     "runs stay local; eligibility is still checked for each run.", "mt-muted",
                                     wrap=True))
        self.board_card.add(ui.badge("Submission seam: service not connected", "warning"))

        right = ui.vbox(12)
        right.append(self.pb_tiles)
        right.append(history_card)
        right.append(compare_card)
        right.append(self.legacy_box)
        right.append(self.board_card)
        right.append(self._settings())
        right.set_size_request(460, -1)

        body = ui.hbox(14)
        body.append(left)
        body.append(ui.scrolled(right, min_height=200))
        body.set_vexpand(True)
        self.page.add(body)

        GLib.idle_add(self._start_autosplit)
        self.page.connect("map", lambda *_: self._ensure_tick())
        self.page.connect("unmap", lambda *_: self._stop_tick())
        self.page.connect("destroy", lambda *_: self.autosplit and self.autosplit.stop())
        hotkeys = getattr(ctx.app, "hotkeys", None)
        if hotkeys is not None:
            try:
                hotkeys.connect(SPLIT_COMMAND, lambda _a: self._manual_split())
                hotkeys.connect(TOGGLE_COMMAND, lambda _a: self._start_pause())
            except Exception as exc:
                print("speedrun: hotkey wiring failed:", exc)

        self._restore_active()
        self._route_refresh()
        self._legacy()

    # -- settings --------------------------------------------------------------------------------------
    def _settings(self):
        from core import ui
        from gi.repository import Gtk
        support = ui.switch_row("Support 1.0 update", self.prefs.get_bool("support_1_0"), self._support_1_0,
                                hint="Uses Acts 5 and 6 instead of the interludes. Until the 1.0 route data is "
                                     "available this route tracks practice runs locally. Applies to the next run.")
        self.log_entry = Gtk.Entry(placeholder_text="Auto-detect from the Steam / Proton install",
                                   text=self.prefs.get_str("log_path"))
        self.log_entry.set_hexpand(True)
        browse = ui.button("Browse…", self._browse_log, small=True)
        apply = ui.button("Apply", self._apply_log, small=True)
        row = ui.hbox(6)
        row.append(self.log_entry)
        row.append(browse)
        row.append(apply)
        log_row = ui.form_row("Client.txt", row, "Leave empty to find <game>/logs/Client.txt automatically.",
                              expand_control=True)
        group = ui.form_group(None, support, log_row)
        exp = Gtk.Expander(label="Speedrun settings")
        exp.set_child(group)
        return exp

    def _support_1_0(self, value: bool):
        if self.prefs.get_bool("support_1_0") == value:
            return
        self.prefs.set("support_1_0", value)
        target = "campaign-1.0" if value else "campaign-ea"
        if target in self.routes and (self.run is None):
            self.route_menu.set_value(target)

    def _browse_log(self):
        from gi.repository import Gtk, Gio
        dialog = Gtk.FileDialog(title="Choose Client.txt")
        filt = Gtk.FileFilter()
        filt.add_pattern("*.txt")
        filt.set_name("Game log")
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(filt)
        dialog.set_filters(store)

        def done(dlg, result):
            try:
                f = dlg.open_finish(result)
            except Exception:
                return
            if f is not None and f.get_path():
                self.log_entry.set_text(f.get_path())
                self._apply_log()
        root = self.page.get_root()
        dialog.open(root if isinstance(root, Gtk.Window) else None, None, done)

    def _apply_log(self):
        self.prefs.set("log_path", self.log_entry.get_text().strip())
        if self.autosplit:
            self.autosplit.stop()
        self._start_autosplit()

    # -- auto split ------------------------------------------------------------------------------------
    def _start_autosplit(self):
        from gi.repository import GLib
        names = {k: v.get("name") for k, v in self.areas.items() if isinstance(v, dict)}
        self.autosplit = AutoSplitter(self.prefs.get_str("log_path") or None, names,
                                      lambda ev: GLib.idle_add(self._area_event, ev),
                                      lambda st, text: GLib.idle_add(self._auto_status, st, text))
        self.autosplit.start()
        return False

    def _auto_status(self, state, text):
        self.auto_state = (state, text)
        kind = {"watching": "success", "waiting": "warning", "missing": "warning", "error": "error"}.get(state, "neutral")
        short = {"watching": "Auto-split on", "waiting": "Waiting for game log", "missing": "Manual splits only",
                 "error": "Game log error"}.get(state, state)
        self.auto_pill.set_status(short, kind)
        self.auto_pill.set_tooltip_text(text)
        return False

    def _area_event(self, event):
        if self.run is None or self.tracker is None or not self.clock.running:
            return False
        if event.is_reentry:
            return False
        new = self.tracker.feed_area(event.area_id, self.clock.elapsed(), "auto")
        if new:
            if not self.run.autosplit:
                self.run.autosplit = True
                self.store.update_progress(self.run.id, self.clock.elapsed(), autosplit=True)
            self._record(new)
        return False

    # -- run lifecycle ---------------------------------------------------------------------------------
    @property
    def route(self) -> Route:
        return self.routes.get(self.route_menu.get_value()) or next(iter(self.routes.values()))

    def _route_changed(self, route_id):
        self.prefs.set("route", route_id)
        self._route_refresh()

    def _route_refresh(self):
        from core import ui
        route = self.route
        fetched = data_fetched(self.ctx.root)
        text = route.description
        self.route_note.update(f"{route.title} · revision {route.revision}",
                               text + (f"  Area data: bundled snapshot from {fetched}." if fetched else ""),
                               "warning" if route.provisional else "info")
        self.route_menu.set_sensitive(self.run is None)
        self._load_reference()
        self._refresh_history()
        self._render_splits()
        self._update_controls()

    def _restore_active(self):
        from core import ui
        run = self.store.active_run()
        if run is None:
            return
        route = self.routes.get(run.route_id)
        if route is None:
            self.store.end_run(run.id, run.elapsed, "abandoned")
            return
        self.run = run
        self.route_menu.set_value(run.route_id)
        self.clock = RunClock(offset=run.elapsed)
        self.tracker = SplitTracker(route, self.areas, self.store.splits(run.id))
        self.where.set_text(f"Resumable run · {run.character or 'no character'} (paused)")
        ui.toast(self.page, "An unfinished run was restored paused. Resuming marks it as paused.", "info", timeout=6)

    def _start_pause(self):
        from core import ui
        if self.run is None:
            route = self.route
            mode = self.mode.value
            if route.provisional and mode == "competitive":
                mode = "practice"
                self.mode.set_value("practice")
                ui.toast(self.page, "The 1.0 route is practice-only until its route data exists", "warning")
            self.run = self.store.create_run(route, self.char_entry.get_text(), self.league_entry.get_text(), mode)
            self.clock = RunClock()
            self.tracker = SplitTracker(route, self.areas)
            self.clock.start()
            self.route_menu.set_sensitive(False)
            self._load_reference()
        elif self.clock.running:
            self.clock.pause()
            self.run.paused = True
            self.store.update_progress(self.run.id, self.clock.elapsed(), paused=True)
        else:
            self.clock.start()
            if self.clock.paused_ever:
                self.run.paused = True
                self.store.update_progress(self.run.id, self.clock.elapsed(), paused=True)
        self._ensure_tick()
        self._update_controls()
        self._render_splits()
        self._refresh_history()

    def _manual_split(self):
        if self.run is None or self.tracker is None:
            return
        if not self.clock.running:
            self.clock.start()
        new = self.tracker.manual_split(self.clock.elapsed())
        self._record(new)

    def _manual_act(self):
        if self.run is None or self.tracker is None:
            return
        new = self.tracker.manual_next_act(self.clock.elapsed())
        self._record(new)

    def _record(self, new: list):
        if not new or self.run is None:
            return
        self.store.add_splits(self.run.id, new, self.clock.elapsed())
        self._render_splits()
        if self.tracker.finished:
            self._complete("finished")
        self._update_controls()

    def _finish(self):
        if self.run is None or self.tracker is None:
            return
        t = self.clock.elapsed()
        new = self.tracker.finish(t)
        if new:
            self.store.add_splits(self.run.id, new, t)
        self._complete("finished")

    def _abandon(self):
        from core import ui
        if self.run is None:
            return
        ui.confirm(self.page, "Abandon this run?", "It stays in the history as abandoned; delete it there if you "
                   "want it gone.", lambda: self._complete("abandoned"), confirm_label="Abandon", destructive=True)

    def _complete(self, status: str):
        from core import ui
        if self.run is None:
            return
        if self.clock.running:                       # stop without counting it as a pause
            self.clock.base, self.clock.started_at = self.clock.elapsed(), None
        elapsed = self.clock.elapsed()
        pb_before = self.store.personal_best(self.run.route_id)
        self.store.end_run(self.run.id, elapsed, status)
        finished = self.store.get(self.run.id)
        self.run = None
        self.tracker_final = self.tracker
        self.route_menu.set_sensitive(True)
        self._update_controls(final=finished)
        self._refresh_history()
        self._load_reference()
        if status == "finished":
            if pb_before is None or elapsed < pb_before.elapsed:
                ui.toast(self.page, f"New personal best: {format_time(elapsed)}", "success", timeout=6)
            else:
                ui.toast(self.page, f"Run finished in {format_time(elapsed)} "
                                    f"({format_delta(elapsed - pb_before.elapsed)} vs PB)", "info", timeout=6)
            self.clock_label.add_css_class("finished")
        self._render_splits(final=finished)

    # -- reference / rendering -------------------------------------------------------------------------
    def _compare_changed(self, value):
        self.prefs.set("compare", value)
        self._load_reference()
        self._render_splits()

    def _load_reference(self):
        mode = self.compare_menu.get_value() if hasattr(self, "compare_menu") else "pb"
        ref_run = None
        if mode == "pb":
            ref_run = self.store.personal_best(self.route.id)
        elif mode == "selected":
            ref_run = self.selected_history
        if ref_run is not None and self.run is not None and ref_run.id == self.run.id:
            ref_run = None
        self.reference_run = ref_run
        self.reference = self.store.splits(ref_run.id) if ref_run else []

    def _rows_for(self, splits: list, route: Route) -> list:
        deltas = compare_splits(splits, self.reference) if self.reference else {}
        rows, prev_area, prev_act = [], 0.0, 0.0
        for s in splits:
            seg_title = route.segments[s.segment].title if 0 <= s.segment < len(route.segments) else "—"
            if s.kind == "act":
                seg, prev_act = s.t - prev_act, s.t
            else:
                seg, prev_area = s.t - prev_area, s.t
            rows.append({"name": ("✓ " + s.name + " complete") if s.kind == "act" else s.name, "kind": s.kind,
                         "segment_title": seg_title, "t": s.t, "seg": seg,
                         "delta": deltas.get((s.kind, s.key.casefold())), "source": s.source})
        rows.reverse()                       # newest first
        return rows

    def _render_splits(self, final: Optional[Run] = None):
        if self.run is not None and self.tracker is not None:
            splits, route = self.tracker.splits, self.tracker.route
        elif final is not None:
            splits, route = self.store.splits(final.id), self.routes.get(final.route_id, self.route)
        else:
            splits, route = [], self.route
        rows = self._rows_for(splits, route)
        self.split_table.set_rows(rows)
        if rows:
            self.split_states.show_content()
        else:
            self.split_states.show_empty("No splits yet", "Press Start, then play: each first entry into a route area "
                                         "splits automatically. Split / Next act record splits by hand.",
                                         icon_name="preferences-system-time-symbolic")
        last = next((r for r in rows if r["delta"] is not None), None)
        if last is not None and self.reference_run is not None:
            self.delta_label.set_text(f"{format_delta(last['delta'])} vs "
                                      f"{'PB' if self.compare_menu.get_value() == 'pb' else 'selected run'} at "
                                      f"{last['name']}")
        else:
            self.delta_label.set_text("No reference run yet" if self.reference_run is None else "")
        self._refresh_overlay()

    def _update_controls(self, final: Optional[Run] = None):
        active = self.run is not None
        running = active and self.clock.running
        from tools.notes import set_button_content
        set_button_content(self.start_button, "Pause" if running else ("Resume" if active else "Start run"),
                           "media-playback-pause-symbolic" if running else "media-playback-start-symbolic")
        for b in (self.split_button, self.act_button, self.finish_button, self.abandon_button):
            b.set_sensitive(active)
        for css in ("running", "paused", "finished"):
            self.clock_label.remove_css_class(css)
        if running:
            self.clock_label.add_css_class("running")
        elif active:
            self.clock_label.add_css_class("paused")
        self.mode.set_sensitive(not active)
        self.char_entry.set_sensitive(not active)
        self.league_entry.set_sensitive(not active)
        if active and self.tracker:
            seg = self.tracker.route.segments[min(self.tracker.current, len(self.tracker.route.segments) - 1)]
            nxt = self.tracker.next_area()
            self.where.set_text(f"{seg.title}" + (f" · next: {self.tracker.name_of(nxt)}" if nxt else ""))
            ok, reasons = eligibility(self.run, self.routes.get(self.run.route_id))
            self.eligible_label.set_text(("Competitive · " if self.run.mode == "competitive" else "Practice · ") +
                                         ("leaderboard-eligible" if ok else "not eligible: " + ", ".join(reasons)))
        elif final is not None:
            self.where.set_text(f"Finished · {format_time(final.elapsed)}" if final.finished else "Run abandoned")
            self.clock_label.set_text(format_time(final.elapsed))
            ok, reasons = eligibility(final, self.routes.get(final.route_id))
            self.eligible_label.set_text("Eligible" if ok else "Not eligible: " + ", ".join(reasons))
        else:
            self.where.set_text("Ready")
            self.clock_label.set_text("0:00.00")
            self.eligible_label.set_text("Competitive runs must not be paused and need automatic splits from the "
                                         "game log. Practice runs are never submitted.")

    def _refresh_history(self):
        from core import ui
        route = self.route
        runs = self.store.runs(route.id)
        self.history.set_rows(runs)
        pb = self.store.personal_best(route.id)
        finished = [r for r in runs if r.finished]
        self.pb_total.update(format_time(pb.elapsed) if pb else ui.DASH,
                             note=(f"{pb.character or '—'} · {ui.format_datetime(pb.started_at, '%d %b %Y')}" if pb
                                   else "Finish a run to set one"))
        best = self.store.best_segments(route.id)
        sob = sum(best.values()) if best and len(best) == len(route.segments) else None
        self.sob.update(format_time(sob) if sob else ui.DASH,
                        note="Best act times combined" if sob else "Needs every act completed once")
        self.runs_tile.update(str(len(finished)), note=f"{len(runs)} total on this route")
        self._render_compare()

    def _history_selected(self, run):
        self.selected_history = run
        self.delete_button.set_sensitive(run is not None and (self.run is None or run.id != self.run.id))
        if self.compare_menu.get_value() == "selected":
            self._load_reference()
            self._render_splits()
        self._render_compare()

    def _render_compare(self):
        from core import ui
        ui.clear(self.compare_box)
        run = self.selected_history
        if run is None:
            self.compare_box.append(ui.label("Select a run in the history to see its acts and compare it with "
                                             "your personal best.", "mt-muted", wrap=True))
            return
        route = self.routes.get(run.route_id)
        splits = self.store.splits(run.id)
        pb = self.store.personal_best(run.route_id)
        pb_splits = self.store.splits(pb.id) if pb and pb.id != run.id else []
        grid = ui.KeyValueGrid(columns=2)
        grid.add("Route", f"{run.route_title} r{run.route_rev}")
        grid.add("Mode", run.mode.title())
        grid.add("Character", run.character or "—")
        grid.add("League", run.league or "—")
        grid.add("Time", format_time(run.elapsed))
        grid.add("Splits", f"{sum(1 for s in splits if s.kind == 'area')} areas")
        self.compare_box.append(grid)
        durations = segment_durations(splits)
        pb_dur = segment_durations(pb_splits)
        if durations and route:
            items = []
            for idx, dur in sorted(durations.items()):
                title = route.segments[idx].title if idx < len(route.segments) else f"#{idx}"
                items.append((title, dur))
            chart = ui.BarChart(items, height=150, horizontal=True, value_format=format_time)
            self.compare_box.append(chart)
            if pb_dur:
                lines = []
                for idx, dur in sorted(durations.items()):
                    if idx in pb_dur:
                        title = route.segments[idx].title if idx < len(route.segments) else f"#{idx}"
                        d = dur - pb_dur[idx]
                        lines.append(ui.stat_row(f"{title} vs PB", format_delta(d), "mt-up" if d < 0 else "mt-down"))
                for line in lines:
                    self.compare_box.append(line)
        ok, reasons = eligibility(run, route)
        self.compare_box.append(ui.badge("Leaderboard-eligible" if ok else "Not eligible", "success" if ok else "neutral",
                                         tooltip=", ".join(reasons) or None))

    def _delete_run(self):
        from core import ui
        run = self.selected_history
        if run is None:
            return

        def go():
            self.store.delete_run(run.id)
            self.selected_history = None
            self.delete_button.set_sensitive(False)
            self._load_reference()
            self._refresh_history()
            self._render_splits()
            ui.toast(self.page, "Run deleted", "info")
        ui.confirm(self.page, "Delete run?", f"{format_time(run.elapsed)} on {ui.format_datetime(run.started_at)} "
                   "and its splits will be removed permanently.", go, confirm_label="Delete", destructive=True)

    def _legacy(self):
        from core import ui
        from gi.repository import Gtk
        rows = self.store.legacy_splits()
        ui.clear(self.legacy_box)
        if not rows:
            return
        inner = ui.vbox(2)
        for title, seconds in rows[-30:]:
            inner.append(ui.stat_row(title, format_time(seconds)))
        exp = Gtk.Expander(label=f"Legacy timer splits ({len(rows)}, read-only)")
        exp.set_child(inner)
        self.legacy_box.append(exp)

    # -- ticking ---------------------------------------------------------------------------------------
    def _ensure_tick(self):
        from gi.repository import GLib
        if self.tick_source is None:
            self.tick_source = GLib.timeout_add(33, self._tick)

    def _stop_tick(self):
        from gi.repository import GLib
        if self.tick_source is not None and self.overlay_panel is None:
            GLib.source_remove(self.tick_source)
            self.tick_source = None

    def _tick(self):
        if self.run is not None:
            text = format_time(self.clock.elapsed())
            self.clock_label.set_text(text)
            if self.overlay_panel is not None:
                self.overlay_clock.set_text(text)
            now = time.monotonic()
            if self.clock.running and now - self.last_save > 5:
                self.last_save = now
                self.store.update_progress(self.run.id, self.clock.elapsed())
        return True

    # -- overlay ---------------------------------------------------------------------------------------
    def _toggle_overlay(self):
        from core import ui
        from core.overlay import Placement
        from tools.notes import _overlays
        manager = _overlays(self.ctx)
        if self.overlay_panel is not None:
            manager.remove("speedrun")
            self.overlay_panel = None
            return
        box = ui.vbox(2, css="notes-overlay")
        head = ui.hbox(6)
        handle = ui.label("Speedrun", "notes-handle", hexpand=True)
        close = ui.icon_button("window-close-symbolic", self._toggle_overlay, "Close", small=True)
        head.append(handle)
        head.append(close)
        self.overlay_clock = ui.label(self.clock_label.get_text(), "sr-clock-small")
        self.overlay_where = ui.label("", "mt-caption")
        self.overlay_delta = ui.label("", "mt-caption")
        for w in (head, self.overlay_clock, self.overlay_where, self.overlay_delta):
            box.append(w)
        try:
            panel = manager.create("speedrun", box, default=Placement("top-right", dx=-24, dy=200),
                                   click_through=True, title="Speedrun")
        except Exception as exc:
            ui.toast(self.page, f"Overlay unavailable: {exc}", "error")
            return
        panel.add_interactive_widget(close)
        panel.add_interactive_widget(handle)
        panel.attach_drag_handle(handle)
        self.overlay_panel = panel
        self._refresh_overlay()
        self._ensure_tick()
        panel.show()

    def _refresh_overlay(self):
        if self.overlay_panel is None:
            return
        self.overlay_where.set_text(self.where.get_text())
        self.overlay_delta.set_text(self.delta_label.get_text())
