"""Whiteboard (UI-02): pens, colours, widths, highlighter, arrows, lines, boxes, text and an eraser; undo/redo
(Ctrl+Z / Ctrl+Y), saved boards, a transparent annotation overlay above the game (core.overlay) with explicit
input ownership, and collapse.

Overrides the legacy ``panels.whiteboard`` canvas (which kept nothing). GTK-free board model first (tested in
tests/test_workspace.py), GTK page below.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

KEYS = ("Whiteboard",)

TOOLS = ("pen", "highlighter", "arrow", "line", "rect", "text", "eraser")
TOOL_LABELS = {"pen": "Pen", "highlighter": "Highlighter", "arrow": "Arrow", "line": "Line", "rect": "Box",
               "text": "Text", "eraser": "Eraser"}
TOOL_ICONS = {"pen": "document-edit-symbolic", "highlighter": "format-text-underline-symbolic",
              "arrow": "go-next-symbolic", "line": "list-remove-symbolic", "rect": "media-playback-stop-symbolic",
              "text": "insert-text-symbolic", "eraser": "edit-clear-symbolic"}
COLOURS = (("Gold", "#e3b860"), ("Ivory", "#efe6d2"), ("Red", "#e0533d"), ("Green", "#5fbf6a"),
           ("Blue", "#5aa0e6"), ("Violet", "#b07ce8"))
FORMAT_VERSION = 1

# --------------------------------------------------------------------------------------------------------
# Board model (GTK-free)
# --------------------------------------------------------------------------------------------------------


@dataclass
class Stroke:
    tool: str
    color: str
    width: float
    points: list = field(default_factory=list)       # [(x, y), ...] logical pixels; shapes use [start, end]
    text: str = ""

    @property
    def alpha(self) -> float:
        return 0.35 if self.tool == "highlighter" else 1.0

    def bbox(self) -> tuple[float, float, float, float]:
        if self.tool == "text" and self.points:
            x, y = self.points[0]
            size = max(12.0, self.width * 4)
            return x, y - size, x + 0.6 * size * max(1, len(self.text)), y + size * 0.3
        xs = [p[0] for p in self.points] or [0]
        ys = [p[1] for p in self.points] or [0]
        pad = self.width / 2
        return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad

    def to_dict(self) -> dict:
        d = asdict(self)
        d["points"] = [[round(x, 1), round(y, 1)] for x, y in self.points]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Stroke":
        tool = d.get("tool") if d.get("tool") in TOOLS else "pen"
        pts = [(float(p[0]), float(p[1])) for p in d.get("points", []) if isinstance(p, (list, tuple)) and len(p) >= 2]
        return cls(tool, str(d.get("color") or "#e3b860"), float(d.get("width") or 3), pts, str(d.get("text") or ""))


def _segment_distance(px, py, ax, ay, bx, by) -> float:
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def rect_outline(stroke: Stroke) -> list:
    (x0, y0), (x1, y1) = stroke.points[0], stroke.points[-1]
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def hit_test(stroke: Stroke, x: float, y: float, radius: float) -> bool:
    """True when the point is within ``radius`` (+ half the stroke width) of the stroke."""
    if not stroke.points:
        return False
    if stroke.tool == "text":
        x0, y0, x1, y1 = stroke.bbox()
        return x0 - radius <= x <= x1 + radius and y0 - radius <= y <= y1 + radius
    reach = radius + stroke.width / 2
    pts = rect_outline(stroke) if stroke.tool == "rect" and len(stroke.points) >= 2 else stroke.points
    if len(pts) == 1:
        return math.hypot(x - pts[0][0], y - pts[0][1]) <= reach
    return any(_segment_distance(x, y, *pts[i], *pts[i + 1]) <= reach for i in range(len(pts) - 1))


def arrow_head(x0: float, y0: float, x1: float, y1: float, size: float) -> tuple:
    """The two barb end points of an arrow from (x0, y0) to (x1, y1)."""
    angle = math.atan2(y1 - y0, x1 - x0)
    spread = math.radians(28)
    return ((x1 - size * math.cos(angle - spread), y1 - size * math.sin(angle - spread)),
            (x1 - size * math.cos(angle + spread), y1 - size * math.sin(angle + spread)))


class Board:
    """Strokes plus undo/redo history. Every change is an operation that can be reversed:
    ``("add", stroke)``, ``("erase", [(index, stroke), ...])``, ``("clear", [strokes])``."""

    def __init__(self, strokes: Optional[list] = None, limit: int = 200):
        self.strokes: list[Stroke] = list(strokes or [])
        self.undo_stack: list = []
        self.redo_stack: list = []
        self.limit = limit
        self.revision = 0              # bumps on every change (for dirty tracking)

    def _push(self, op) -> None:
        self.undo_stack.append(op)
        del self.undo_stack[:-self.limit]
        self.redo_stack.clear()
        self.revision += 1

    def add(self, stroke: Stroke) -> None:
        if not stroke.points or (stroke.tool == "text" and not stroke.text.strip()):
            return
        self.strokes.append(stroke)
        self._push(("add", stroke))

    def erase_at(self, x: float, y: float, radius: float = 8.0) -> int:
        hits = [(i, s) for i, s in enumerate(self.strokes) if hit_test(s, x, y, radius)]
        if not hits:
            return 0
        for i, _s in reversed(hits):
            del self.strokes[i]
        self._push(("erase", hits))
        return len(hits)

    def clear(self) -> bool:
        if not self.strokes:
            return False
        removed, self.strokes = self.strokes, []
        self._push(("clear", removed))
        return True

    @property
    def can_undo(self) -> bool:
        return bool(self.undo_stack)

    @property
    def can_redo(self) -> bool:
        return bool(self.redo_stack)

    def undo(self) -> bool:
        if not self.undo_stack:
            return False
        op = self.undo_stack.pop()
        kind, data = op
        if kind == "add":
            if data in self.strokes:
                idx = max(i for i, s in enumerate(self.strokes) if s is data)
                del self.strokes[idx]
        elif kind == "erase":
            for i, s in data:
                self.strokes.insert(min(i, len(self.strokes)), s)
        elif kind == "clear":
            self.strokes = list(data) + self.strokes
        self.redo_stack.append(op)
        self.revision += 1
        return True

    def redo(self) -> bool:
        if not self.redo_stack:
            return False
        op = self.redo_stack.pop()
        kind, data = op
        if kind == "add":
            self.strokes.append(data)
        elif kind == "erase":
            for _i, s in reversed(data):
                if s in self.strokes:
                    self.strokes.remove(s)
        elif kind == "clear":
            self.strokes = [s for s in self.strokes if all(s is not d for d in data)]
        self.undo_stack.append(op)
        self.revision += 1
        return True

    def to_json(self) -> str:
        return json.dumps({"version": FORMAT_VERSION, "strokes": [s.to_dict() for s in self.strokes]},
                          separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> "Board":
        """Load a saved board; unknown fields are ignored, a broken document raises ``ValueError``."""
        try:
            data = json.loads(text or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"board data is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("board data must be an object")
        return cls([Stroke.from_dict(s) for s in data.get("strokes", []) if isinstance(s, dict)])


class BoardStore:
    """Named boards in ``whiteboard_boards``; the working board autosaves to the ``kv`` table."""

    def __init__(self, db: sqlite3.Connection):
        from core import storage
        self.db = db
        storage.migrate(db, "whiteboard", [storage.Migration(1, """
            CREATE TABLE IF NOT EXISTS whiteboard_boards(
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, data TEXT NOT NULL, updated REAL NOT NULL);
        """, "saved boards")])
        self.kv = storage.KV(db, "whiteboard")

    def names(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT name FROM whiteboard_boards ORDER BY updated DESC")]

    def save(self, name: str, board: Board) -> None:
        name = name.strip()
        if not name:
            raise ValueError("a board needs a name")
        with self.db:
            self.db.execute("INSERT INTO whiteboard_boards(name, data, updated) VALUES(?,?,?) "
                            "ON CONFLICT(name) DO UPDATE SET data=excluded.data, updated=excluded.updated",
                            (name, board.to_json(), time.time()))

    def load(self, name: str) -> Optional[Board]:
        row = self.db.execute("SELECT data FROM whiteboard_boards WHERE name=?", (name,)).fetchone()
        return Board.from_json(row[0]) if row else None

    def delete(self, name: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM whiteboard_boards WHERE name=?", (name,))

    def autosave(self, board: Board, name: str) -> None:
        self.kv.set_many({"working": board.to_json(), "working_name": name})

    def restore(self) -> tuple[Board, str]:
        try:
            return Board.from_json(self.kv.get("working") or "{}"), self.kv.get("working_name") or ""
        except ValueError:
            return Board(), ""


# --------------------------------------------------------------------------------------------------------
# Drawing (cairo, shared by page and overlay)
# --------------------------------------------------------------------------------------------------------

def draw_board(cr, width: float, height: float, strokes, *, transparent: bool = False, preview=None) -> None:
    from core import ui
    if not transparent:
        cr.set_source_rgba(*ui.rgba("bg_deep"))
        cr.paint()
        cr.set_source_rgba(*ui.rgba("border", 0.35))
        cr.set_line_width(1)
        step = 32
        x = step
        while x < width:
            cr.move_to(x + .5, 0)
            cr.line_to(x + .5, height)
            x += step
        y = step
        while y < height:
            cr.move_to(0, y + .5)
            cr.line_to(width, y + .5)
            y += step
        cr.stroke()
    for stroke in list(strokes) + ([preview] if preview else []):
        _draw_stroke(cr, stroke)


def _draw_stroke(cr, s: Stroke) -> None:
    import cairo
    from core import ui
    if not s.points:
        return
    r, g, b = ui.hex_to_rgb(s.color)
    cr.set_source_rgba(r, g, b, s.alpha)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_width(s.width)
    if s.tool == "text":
        x, y = s.points[0]
        cr.select_font_face("serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(max(12.0, s.width * 4))
        cr.move_to(x, y)
        cr.show_text(s.text)
        return
    if s.tool == "rect" and len(s.points) >= 2:
        (x0, y0), (x1, y1) = s.points[0], s.points[-1]
        cr.rectangle(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        cr.stroke()
        return
    if s.tool in ("arrow", "line") and len(s.points) >= 2:
        (x0, y0), (x1, y1) = s.points[0], s.points[-1]
        cr.move_to(x0, y0)
        cr.line_to(x1, y1)
        cr.stroke()
        if s.tool == "arrow":
            (ax, ay), (bx, by) = arrow_head(x0, y0, x1, y1, max(10.0, s.width * 3.5))
            cr.move_to(ax, ay)
            cr.line_to(x1, y1)
            cr.line_to(bx, by)
            cr.stroke()
        return
    if len(s.points) == 1:
        x, y = s.points[0]
        cr.arc(x, y, s.width / 2, 0, 2 * math.pi)
        cr.fill()
        return
    cr.move_to(*s.points[0])
    for p in s.points[1:]:
        cr.line_to(*p)
    cr.stroke()


# --------------------------------------------------------------------------------------------------------
# GTK page
# --------------------------------------------------------------------------------------------------------

_CSS = b"""
.wb-swatch { min-width: 22px; min-height: 22px; padding: 0; border-radius: 11px; border: 2px solid transparent; }
.wb-swatch:checked { border-color: @mt_ivory; }
.wb-tool:checked { background: alpha(@mt_gold, .25); border-color: @mt_gold; color: @mt_gold_bright; }
.wb-canvas-frame { border: 1px solid @mt_border; border-radius: 8px; }
.wb-collapsed { padding: 8px 12px; }
.poe-overlay.wb-transparent .poe-overlay-body { background: transparent; border-color: alpha(@mt_gold, .25);
                                                box-shadow: none; }
.poe-overlay.wb-transparent.interactive .poe-overlay-body { border-color: @mt_gold; }
.wb-overlay-bar { background: alpha(@mt_bg_deep, .88); border-radius: 8px; padding: 4px 6px; }
"""


def build(ctx, key):
    from core import storage, ui
    from tools.notes import _install_css
    _install_css(_CSS)
    try:
        store = BoardStore(ctx.db)
    except storage.MigrationError as exc:
        page = ui.Page(subtitle="Whiteboard storage could not be opened")
        page.add(ui.error_view("Whiteboard storage unavailable", str(exc)))
        return page
    return _WhiteboardView(ctx, store).page


class _Canvas:
    """A DrawingArea bound to the shared view state (page canvas or overlay canvas)."""

    def __init__(self, view: "_WhiteboardView", *, transparent: bool = False, size=(None, None)):
        from gi.repository import Gtk
        self.view, self.transparent = view, transparent
        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        if size[0]:
            self.area.set_content_width(size[0])
            self.area.set_content_height(size[1])
        self.area.set_draw_func(self._draw)
        self.preview: Optional[Stroke] = None
        self.erasing = False
        self.origin = (0.0, 0.0)
        drag = Gtk.GestureDrag(button=0)
        drag.connect("drag-begin", self._begin)
        drag.connect("drag-update", self._update)
        drag.connect("drag-end", self._end)
        self.area.add_controller(drag)
        self.drag = drag
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_cursor_pos(None))
        self.area.add_controller(motion)
        self.cursor_pos = None

    def _set_cursor_pos(self, pos):
        self.cursor_pos = pos
        if self.view.tool == "eraser":
            self.area.queue_draw()

    def _motion(self, _c, x, y):
        self._set_cursor_pos((x, y))

    def _draw(self, _area, cr, width, height):
        draw_board(cr, width, height, self.view.board.strokes, transparent=self.transparent, preview=self.preview)
        if self.view.tool == "eraser" and self.cursor_pos:
            from core import ui
            cr.set_source_rgba(*ui.rgba("ivory", .6))
            cr.set_line_width(1)
            cr.arc(*self.cursor_pos, self.view.eraser_radius(), 0, 2 * math.pi)
            cr.stroke()

    def _begin(self, gesture, x, y):
        button = gesture.get_current_button()
        self.origin = (x, y)
        tool = "eraser" if button == 3 else self.view.tool
        if tool == "eraser":
            self.erasing = True
            self.view.erase(x, y)
            return
        if tool == "text":
            self.view.ask_text(self, x, y)
            return
        self.preview = Stroke(tool, self.view.color, self.view.width_for(tool), [(x, y)])
        if tool in ("arrow", "line", "rect"):
            self.preview.points.append((x, y))
        self.area.queue_draw()

    def _update(self, _g, dx, dy):
        x, y = self.origin[0] + dx, self.origin[1] + dy
        self.cursor_pos = (x, y)
        if self.erasing:
            self.view.erase(x, y)
            return
        if self.preview is None:
            return
        if self.preview.tool in ("arrow", "line", "rect"):
            self.preview.points[-1] = (x, y)
        else:
            last = self.preview.points[-1]
            if math.hypot(x - last[0], y - last[1]) >= 1.5:
                self.preview.points.append((x, y))
        self.area.queue_draw()

    def _end(self, _g, dx, dy):
        if self.erasing:
            self.erasing = False
            self.view.changed()
            return
        stroke, self.preview = self.preview, None
        if stroke is None:
            return
        if stroke.tool in ("arrow", "line", "rect") and math.hypot(dx, dy) < 4:
            self.area.queue_draw()
            return
        self.view.board.add(stroke)
        self.view.changed()


class _WhiteboardView:
    def __init__(self, ctx, store: BoardStore):
        from core import ui
        from core.commands import registry
        from core.hotkeys import attach_local_shortcuts
        from gi.repository import Gtk

        self.ctx, self.store = ctx, store
        self.reg = registry()
        self.board, self.board_name = store.restore()
        self.saved_revision = self.board.revision if self.board_name else -1
        self.tool, self.color, self.width = "pen", COLOURS[0][1], 4.0
        self.canvases: list[_Canvas] = []
        self.panel = None
        self.autosave = ui.Debouncer(600, lambda: self.store.autosave(self.board, self.board_name))

        # -- tool row
        tools = ui.hbox(2)
        self.tool_buttons = {}
        first = None
        for tool in TOOLS:
            b = Gtk.ToggleButton()
            b.set_child(ui.icon(TOOL_ICONS[tool], 16))
            b.set_tooltip_text(TOOL_LABELS[tool] + ("  (right-drag erases with any tool)" if tool == "eraser" else ""))
            b.add_css_class("wb-tool")
            if first:
                b.set_group(first)
            first = first or b
            b.connect("toggled", lambda btn, t=tool: btn.get_active() and self.set_tool(t))
            tools.append(b)
            self.tool_buttons[tool] = b
        self.tool_label = ui.label("Pen", "mt-gold")
        tools.append(self.tool_label)
        self.tool_label.set_margin_start(6)

        swatches = ui.hbox(4)
        firsts = None
        self.swatch_buttons = []
        for name, hexcol in COLOURS:
            s = Gtk.ToggleButton()
            s.add_css_class("wb-swatch")
            s.set_tooltip_text(name)
            area = Gtk.DrawingArea(content_width=16, content_height=16)
            area.set_draw_func(lambda _a, cr, w, h, c=hexcol: (cr.set_source_rgb(*ui.hex_to_rgb(c)),
                                                                cr.arc(w / 2, h / 2, min(w, h) / 2, 0, 6.3),
                                                                cr.fill()))
            s.set_child(area)
            if firsts:
                s.set_group(firsts)
            firsts = firsts or s
            s.connect("toggled", lambda btn, c=hexcol: btn.get_active() and self.set_color(c))
            swatches.append(s)
            self.swatch_buttons.append(s)

        self.width_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 1, 24, 1)
        self.width_scale.set_value(self.width)
        self.width_scale.set_size_request(120, -1)
        self.width_scale.set_draw_value(False)
        self.width_scale.connect("value-changed", lambda s: self.set_width(s.get_value()))
        self.width_label = ui.label("4 px", "mt-muted mt-numeric")
        width_box = ui.hbox(6)
        width_box.append(ui.icon("format-justify-fill-symbolic", 16))
        width_box.append(self.width_scale)
        width_box.append(self.width_label)

        self.undo_button = ui.icon_button("edit-undo-symbolic", self.undo, "Undo (Ctrl+Z)")
        self.redo_button = ui.icon_button("edit-redo-symbolic", self.redo, "Redo (Ctrl+Y)")
        clear = ui.icon_button("edit-delete-symbolic", self.clear, "Clear board")
        history = ui.hbox(2)
        for b in (self.undo_button, self.redo_button, clear):
            history.append(b)

        row1 = ui.Toolbar(tools, ui.separator(vertical=True), swatches, ui.separator(vertical=True), width_box,
                          end=[history])

        # -- board row
        self.boards = ui.dropdown([("", "Unsaved board")], 0, self._pick_board, width=200)
        self.dirty_badge = ui.badge("Unsaved changes", "warning")
        save = ui.button("Save", self.save, icon_name="document-save-symbolic")
        save_as = ui.button("Save as…", self.save_as, kind="flat")
        new = ui.button("New", self.new_board, kind="flat", icon_name="document-new-symbolic")
        self.delete_button = ui.icon_button("user-trash-symbolic", self.delete_board, "Delete saved board")
        from tools.notes import set_button_content
        self.overlay_button = Gtk.ToggleButton()
        set_button_content(self.overlay_button, "Annotate over game", "view-pin-symbolic")
        self.overlay_button.set_tooltip_text("Open the board as a transparent overlay above the game")
        self.overlay_button.connect("toggled", self._overlay_toggled)
        collapse = ui.button("Collapse", self.collapse, kind="flat", icon_name="pan-up-symbolic",
                             tooltip="Fold the whiteboard away to free the screen")
        row2 = ui.Toolbar(self.boards, self.dirty_badge, save, save_as, new, self.delete_button,
                          end=[self.overlay_button, collapse])

        self.page = ui.Page(subtitle="Sketch routes and mechanics. Right-drag erases; Ctrl+Z / Ctrl+Y undo and redo.",
                            toolbar=row2)
        from core.overlay import overlay_capability
        cap = overlay_capability()
        if not cap.ok:
            self.page.add(ui.Banner("Overlay mode: " + cap.detail, "warning",
                                    detail="The overlay opens as an ordinary window on this desktop."))
        self.expanded = ui.vbox(10)
        self.expanded.append(row1)
        canvas = _Canvas(self)
        self.canvases.append(canvas)
        frame = ui.vbox(0, css="wb-canvas-frame")
        frame.append(canvas.area)
        frame.set_vexpand(True)
        frame.set_overflow(Gtk.Overflow.HIDDEN)
        self.expanded.append(frame)
        self.status = ui.label("", "mt-caption")
        self.expanded.append(self.status)
        self.collapsed = ui.hbox(10, css="mt-card wb-collapsed")
        self.collapsed.append(ui.icon("draw-freehand-symbolic", 18))
        self.collapsed_label = ui.label("Whiteboard collapsed", "mt-muted", hexpand=True)
        self.collapsed.append(self.collapsed_label)
        self.collapsed.append(ui.button("Expand", self.expand, kind="primary", icon_name="pan-down-symbolic"))
        self.collapsed.set_visible(False)
        self.expanded.set_vexpand(True)
        self.page.add(self.collapsed)
        self.page.add(self.expanded)

        attach_local_shortcuts(self.page, self.reg, self._dispatch, ["whiteboard.undo", "whiteboard.redo"])
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.page.add_controller(keys)

        self.tool_buttons["pen"].set_active(True)
        self.swatch_buttons[0].set_active(True)
        self._refresh_boards()
        self.update_state()

    # -- state -----------------------------------------------------------------------------------------
    def width_for(self, tool: str) -> float:
        return self.width * 4 if tool == "highlighter" else self.width

    def eraser_radius(self) -> float:
        return max(8.0, self.width * 2)

    def set_tool(self, tool):
        self.tool = tool
        self.tool_label.set_text(TOOL_LABELS[tool])
        for c in self.canvases:
            c.area.queue_draw()

    def set_color(self, color):
        self.color = color

    def set_width(self, value):
        self.width = float(value)
        self.width_label.set_text(f"{value:.0f} px")

    def changed(self):
        for c in self.canvases:
            c.area.queue_draw()
        self.autosave()
        self.update_state()

    def update_state(self):
        self.undo_button.set_sensitive(self.board.can_undo)
        self.redo_button.set_sensitive(self.board.can_redo)
        dirty = self.board.revision != self.saved_revision and (self.board.strokes or self.board_name)
        self.dirty_badge.set_visible(bool(dirty))
        self.delete_button.set_sensitive(bool(self.board_name))
        n = len(self.board.strokes)
        name = self.board_name or "Unsaved board"
        self.status.set_text(f"{name} · {n} mark{'s' if n != 1 else ''} · autosaved")
        self.collapsed_label.set_text(f"Whiteboard collapsed · {name} · {n} marks")
        if hasattr(self, "overlay_undo"):
            self.overlay_undo.set_sensitive(self.board.can_undo)
            self.overlay_redo.set_sensitive(self.board.can_redo)

    def erase(self, x, y):
        if self.board.erase_at(x, y, self.eraser_radius()):
            for c in self.canvases:
                c.area.queue_draw()
            self.update_state()

    def undo(self):
        if self.board.undo():
            self.changed()

    def redo(self):
        if self.board.redo():
            self.changed()

    def clear(self):
        from core import ui
        if self.board.clear():
            self.changed()
            ui.toast(self.page, "Board cleared", "info", action=("Undo", self.undo))

    def _dispatch(self, command_id: str) -> bool:
        if command_id == "whiteboard.undo":
            self.undo()
            return True
        if command_id == "whiteboard.redo":
            self.redo()
            return True
        return False

    def _key(self, _c, keyval, _code, state):
        from gi.repository import Gdk
        # Ctrl+Shift+Z as a second redo chord (common in drawing tools)
        if state & Gdk.ModifierType.CONTROL_MASK and state & Gdk.ModifierType.SHIFT_MASK and keyval in (Gdk.KEY_Z, Gdk.KEY_z):
            self.redo()
            return True
        return False

    def ask_text(self, canvas: _Canvas, x: float, y: float):
        from core import ui
        from gi.repository import Gtk, Gdk
        pop = Gtk.Popover()
        pop.set_parent(canvas.area)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        entry = Gtk.Entry(placeholder_text="Label text, Enter to place")
        entry.set_size_request(220, -1)

        def place(*_):
            text = entry.get_text().strip()
            if text:
                self.board.add(Stroke("text", self.color, self.width, [(x, y)], text))
                self.changed()
            pop.popdown()
        entry.connect("activate", place)
        pop.set_child(entry)
        pop.connect("closed", lambda p: p.unparent())
        pop.popup()
        entry.grab_focus()

    # -- boards ----------------------------------------------------------------------------------------
    def _refresh_boards(self):
        names = self.store.names()
        options = [("", "Unsaved board")] + [(n, n) for n in names]
        self.boards.set_options(options, self.board_name if self.board_name in names else "")

    def _pick_board(self, name):
        from core import ui
        if name == self.board_name:
            return
        if not name:
            return
        try:
            board = self.store.load(name)
        except ValueError as exc:
            ui.toast(self.page, f"“{name}” could not be read: {exc}", "error")
            return
        if board is None:
            ui.toast(self.page, f"“{name}” no longer exists", "warning")
            self._refresh_boards()
            return
        self.board, self.board_name = board, name
        self.saved_revision = board.revision
        self.changed()
        ui.toast(self.page, f"Opened “{name}”", "success")

    def save(self):
        if not self.board_name:
            self.save_as()
            return
        self._save_named(self.board_name)

    def _save_named(self, name):
        from core import ui
        try:
            self.store.save(name, self.board)
        except (ValueError, sqlite3.Error) as exc:
            ui.toast(self.page, f"Could not save: {exc}", "error")
            return
        self.board_name = name
        self.saved_revision = self.board.revision
        self._refresh_boards()
        self.store.autosave(self.board, self.board_name)
        self.update_state()
        ui.toast(self.page, f"Saved “{name}”", "success")

    def save_as(self):
        from core import ui
        from gi.repository import Gtk
        root = self.page.get_root()
        win = Gtk.Window(title="Save board", modal=True, resizable=False, default_width=360)
        if isinstance(root, Gtk.Window):
            win.set_transient_for(root)
        box = ui.vbox(10, margin=18)
        box.append(ui.heading("Save board as", 3))
        entry = Gtk.Entry(placeholder_text="Board name, e.g. Act 3 route")
        entry.set_text(self.board_name)
        box.append(entry)
        note = ui.caption("A board with the same name is replaced.")
        box.append(note)
        row = ui.hbox(8)
        row.set_halign(Gtk.Align.END)

        def ok(*_):
            name = entry.get_text().strip()
            if not name:
                entry.add_css_class("error")
                return
            win.destroy()
            self._save_named(name)
        row.append(ui.button("Cancel", win.destroy))
        row.append(ui.button("Save", ok, kind="primary"))
        box.append(row)
        entry.connect("activate", ok)
        win.set_child(box)
        win.present()

    def new_board(self):
        from core import ui

        def go():
            self.board, self.board_name = Board(), ""
            self.saved_revision = -1
            self._refresh_boards()
            self.changed()
        if self.board.strokes and self.board.revision != self.saved_revision:
            ui.confirm(self.page, "Start a new board?", "Unsaved marks on this board will be lost.", go,
                       confirm_label="New board", destructive=True)
        else:
            go()

    def delete_board(self):
        from core import ui
        name = self.board_name
        if not name:
            return

        def go():
            self.store.delete(name)
            self.board_name = ""
            self.saved_revision = -1
            self._refresh_boards()
            self.store.autosave(self.board, "")
            self.update_state()
            ui.toast(self.page, f"Deleted saved board “{name}” (marks stay on screen)", "info")
        ui.confirm(self.page, "Delete saved board?", f"“{name}” will be removed.", go, confirm_label="Delete",
                   destructive=True)

    # -- collapse --------------------------------------------------------------------------------------
    def collapse(self):
        self.expanded.set_visible(False)
        self.collapsed.set_visible(True)
        self.update_state()

    def expand(self):
        self.collapsed.set_visible(False)
        self.expanded.set_visible(True)

    # -- overlay ---------------------------------------------------------------------------------------
    def _overlay_toggled(self, button):
        if button.get_active():
            self.open_overlay()
        else:
            self.close_overlay()

    def open_overlay(self):
        from core import ui
        from core.overlay import Placement
        from core.hotkeys import attach_local_shortcuts
        from gi.repository import Gtk
        from tools.notes import _overlays
        manager = _overlays(self.ctx)
        if "whiteboard" in manager:
            manager.remove("whiteboard")
        canvas = _Canvas(self, transparent=True, size=(960, 560))
        bar = ui.hbox(4, css="wb-overlay-bar")
        handle = ui.label("Whiteboard", "notes-handle")
        handle.set_tooltip_text("Drag to move")
        self.overlay_mode = ui.label("Pass-through", "mt-caption")
        draw = Gtk.ToggleButton(label="Draw")
        draw.set_tooltip_text("Take the mouse to draw; Escape gives it back to the game")
        self.overlay_undo = ui.icon_button("edit-undo-symbolic", self.undo, "Undo", small=True)
        self.overlay_redo = ui.icon_button("edit-redo-symbolic", self.redo, "Redo", small=True)
        clear = ui.icon_button("edit-delete-symbolic", self.clear, "Clear", small=True)
        fold = ui.icon_button("pan-up-symbolic", None, "Collapse", small=True)
        close = ui.icon_button("window-close-symbolic", lambda: self.overlay_button.set_active(False), "Close",
                               small=True)
        for w in (handle, self.overlay_mode, draw, self.overlay_undo, self.overlay_redo, clear, fold, close):
            bar.append(w)
        box = ui.vbox(4)
        box.append(bar)
        box.append(canvas.area)

        def on_mode(_old, new, _reason):
            interactive = getattr(new, "value", str(new)) == "interactive"
            self.overlay_mode.set_text("Drawing - Esc to release" if interactive else "Pass-through")
            if draw.get_active() != interactive:
                draw.set_active(interactive)
        try:
            panel = manager.create("whiteboard", box, default=Placement("center"), click_through=True,
                                   on_mode=on_mode, title="Whiteboard")
        except Exception as exc:
            ui.toast(self.page, f"Overlay unavailable: {exc}", "error")
            self.overlay_button.set_active(False)
            return
        panel.window.add_css_class("wb-transparent")
        for w in (handle, draw, self.overlay_undo, self.overlay_redo, clear, fold, close):
            panel.add_interactive_widget(w)
        panel.attach_drag_handle(handle)
        attach_local_shortcuts(panel.window, self.reg, self._dispatch, ["whiteboard.undo", "whiteboard.redo"])

        def draw_toggled(btn):
            if btn.get_active() and panel.mode.value != "interactive":
                panel.enter_interactive()
            elif not btn.get_active() and panel.mode.value == "interactive":
                panel.leave_interactive()
        draw.connect("toggled", draw_toggled)

        def fold_toggle():
            canvas.area.set_visible(not canvas.area.get_visible())
            fold.set_icon_name("pan-down-symbolic" if not canvas.area.get_visible() else "pan-up-symbolic")
        fold.connect("clicked", lambda *_: fold_toggle())
        self.canvases.append(canvas)
        self.overlay_canvas = canvas
        self.panel = panel
        panel.show()
        self.update_state()

    def close_overlay(self):
        from tools.notes import _overlays
        if self.panel is not None:
            if getattr(self, "overlay_canvas", None) in self.canvases:
                self.canvases.remove(self.overlay_canvas)
            try:
                _overlays(self.ctx).remove("whiteboard")
            except Exception:
                self.panel.destroy()
            self.panel = None
