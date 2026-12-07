"""In-game Notes (UI-03): several notes, checklists with saved checkbox state, Markdown-ish formatting,
pin as an overlay over the game (optional click-through "checkbox-only" mode), Ctrl+Shift+X.

Overrides the legacy ``panels.notes`` page and imports its single ``notes(id=1, body)`` row once.

Layout: GTK-free note model and store first (tested in tests/test_workspace.py), GTK page below.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

KEYS = ("Notes",)

TOGGLE_COMMAND = "notes.toggle"              # Ctrl+Shift+X, registered by core.commands
HOVER_COMMAND = "notes.toggle_hovered"       # optional, unbound by default (Live settings/07)

# --------------------------------------------------------------------------------------------------------
# Note text model (GTK-free)
# --------------------------------------------------------------------------------------------------------

_CHECK_RE = re.compile(r"^(?P<indent>\s*)[-*+] \[(?P<mark>[ xX])\](?: (?P<text>.*))?$")
_HEADING_RE = re.compile(r"^\s*(#{1,3})\s+(.*)$")


@dataclass(frozen=True)
class Block:
    """One rendered piece of a note. ``kind``: ``check`` (one checklist line) or ``text`` (a run of
    ordinary Markdown lines). ``line`` is the 0-based line of a check item in the body."""
    kind: str
    text: str
    line: int = -1
    checked: bool = False
    indent: int = 0


def parse_note(body: str) -> list[Block]:
    """Split a note body into checklist items and runs of other text (kept in order)."""
    blocks: list[Block] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            text = "\n".join(pending).strip("\n")
            if text.strip():
                blocks.append(Block("text", text))
            pending.clear()

    for index, line in enumerate((body or "").replace("\r\n", "\n").split("\n")):
        match = _CHECK_RE.match(line)
        if match:
            flush()
            blocks.append(Block("check", (match.group("text") or "").strip(), index,
                                match.group("mark") in "xX", len(match.group("indent").expandtabs(2)) // 2))
        else:
            pending.append(line)
    flush()
    return blocks


def toggle_check(body: str, line: int, checked: Optional[bool] = None) -> str:
    """Flip (or set) the checkbox on ``line``. Lines that are not checklist items are left unchanged."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    if not 0 <= line < len(lines):
        return body
    match = _CHECK_RE.match(lines[line])
    if not match:
        return body
    now = match.group("mark") in "xX"
    target = (not now) if checked is None else bool(checked)
    start, end = match.span("mark")
    lines[line] = lines[line][:start] + ("x" if target else " ") + lines[line][end:]
    return "\n".join(lines)


def checklist_progress(body: str) -> tuple[int, int]:
    """(done, total) checklist items."""
    items = [b for b in parse_note(body) if b.kind == "check"]
    return sum(1 for b in items if b.checked), len(items)


def reset_checks(body: str) -> str:
    """Untick every checklist item (for reusing a per-run checklist)."""
    out = []
    for line in (body or "").split("\n"):
        match = _CHECK_RE.match(line)
        if match and match.group("mark") in "xX":
            start, end = match.span("mark")
            line = line[:start] + " " + line[end:]
        out.append(line)
    return "\n".join(out)


def derive_title(body: str, fallback: str = "Untitled note") -> str:
    """First heading, else first non-empty line, stripped of Markdown markers."""
    for line in (body or "").split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        heading = _HEADING_RE.match(stripped)
        if heading:
            stripped = heading.group(2)
        check = _CHECK_RE.match(stripped)
        if check:
            stripped = check.group("text") or ""
        stripped = re.sub(r"^[-*+>]\s+", "", stripped).replace("**", "").replace("~~", "").strip("*_` ")
        if stripped:
            return stripped[:60]
    return fallback


def prefix_lines(text: str, start: int, end: int, prefix: str) -> tuple[str, int, int]:
    """Toggle ``prefix`` (e.g. ``"- [ ] "``) on every line touched by the [start, end) selection.
    Returns the new text and the new selection. All lines already prefixed → prefix removed."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", max(end - 1, start))
    line_end = len(text) if line_end < 0 else line_end
    lines = text[line_start:line_end].split("\n")
    all_have = all(line.startswith(prefix) for line in lines if line.strip()) and any(l.strip() for l in lines)
    if all_have:
        new = [line[len(prefix):] if line.startswith(prefix) else line for line in lines]
    else:
        new = [prefix + line if (line.strip() or len(lines) == 1) else line for line in lines]
    chunk = "\n".join(new)
    return text[:line_start] + chunk + text[line_end:], line_start, line_start + len(chunk)


def wrap_selection(text: str, start: int, end: int, marker: str = "**") -> tuple[str, int, int]:
    """Wrap (or unwrap) the selection in an inline marker such as ``**``; empty selection inserts a pair."""
    inner = text[start:end]
    n = len(marker)
    if inner.startswith(marker) and inner.endswith(marker) and len(inner) >= 2 * n:
        inner = inner[n:-n]
        return text[:start] + inner + text[end:], start, start + len(inner)
    if text[max(0, start - n):start] == marker and text[end:end + n] == marker:
        return text[:start - n] + inner + text[end + n:], start - n, start - n + len(inner)
    return text[:start] + marker + inner + marker + text[end:], start + n, start + n + len(inner)


# --------------------------------------------------------------------------------------------------------
# Storage (GTK-free)
# --------------------------------------------------------------------------------------------------------

@dataclass
class Note:
    id: int
    title: str
    body: str
    pinned: bool
    position: int
    created: float
    updated: float

    @property
    def display_title(self) -> str:
        return self.title.strip() or derive_title(self.body)


WELCOME = """# Campaign checklist
- [ ] Pick up the first support gem
- [ ] Unlock the waypoint in Clearfell
- [x] Read these notes
Notes understand **bold**, *italic*, `code`, headings and `- [ ]` checklists.
Pin a note to keep it over the game; Ctrl+Shift+X shows or hides pinned notes."""


class NotesStore:
    """Notes in the shared SQLite database (table ``notes_docs``). Call from the GTK thread."""

    COMPONENT = "notes"

    def __init__(self, db: sqlite3.Connection):
        from core import storage
        self.db = db
        storage.migrate(db, self.COMPONENT, [
            storage.Migration(1, """
                CREATE TABLE IF NOT EXISTS notes_docs(
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '',
                    pinned INTEGER NOT NULL DEFAULT 0, position INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, updated REAL NOT NULL);
            """, "multiple notes with pin state"),
        ])
        self.kv = storage.KV(db, "notes")
        self.imported_legacy = self._import_legacy()

    def _import_legacy(self) -> bool:
        """Copy the legacy single note (``notes`` table of panels.py, id=1) once. The old row is kept."""
        if self.kv.get("legacy_imported"):
            return False
        body = None
        try:
            row = self.db.execute("SELECT body FROM notes WHERE id=1").fetchone()
            body = row[0] if row else None
        except sqlite3.Error:
            body = None
        imported = False
        empty = self.db.execute("SELECT COUNT(*) FROM notes_docs").fetchone()[0] == 0
        if body and body.strip():
            self.create("Field notes (imported)", body)
            imported = True
        elif empty:
            self.create("", WELCOME)
        self.kv.set("legacy_imported", True)
        return imported

    def _row(self, row) -> Note:
        return Note(row[0], row[1], row[2], bool(row[3]), row[4], row[5], row[6])

    def list(self) -> list[Note]:
        return [self._row(r) for r in self.db.execute(
            "SELECT id,title,body,pinned,position,created,updated FROM notes_docs ORDER BY position, id")]

    def get(self, note_id: int) -> Optional[Note]:
        row = self.db.execute("SELECT id,title,body,pinned,position,created,updated FROM notes_docs WHERE id=?",
                              (note_id,)).fetchone()
        return self._row(row) if row else None

    def create(self, title: str = "", body: str = "") -> Note:
        now = time.time()
        position = (self.db.execute("SELECT COALESCE(MAX(position), -1) FROM notes_docs").fetchone()[0]) + 1
        with self.db:
            cur = self.db.execute(
                "INSERT INTO notes_docs(title, body, pinned, position, created, updated) VALUES(?,?,0,?,?,?)",
                (title, body, position, now, now))
        return self.get(cur.lastrowid)

    def update(self, note_id: int, *, title: Optional[str] = None, body: Optional[str] = None) -> None:
        sets, args = [], []
        if title is not None:
            sets.append("title=?")
            args.append(title)
        if body is not None:
            sets.append("body=?")
            args.append(body)
        if not sets:
            return
        with self.db:
            self.db.execute(f"UPDATE notes_docs SET {', '.join(sets)}, updated=? WHERE id=?",
                            (*args, time.time(), note_id))

    def set_pinned(self, note_id: int, pinned: bool) -> None:
        with self.db:
            self.db.execute("UPDATE notes_docs SET pinned=? WHERE id=?", (1 if pinned else 0, note_id))

    def delete(self, note_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM notes_docs WHERE id=?", (note_id,))

    def pinned(self) -> list[Note]:
        return [n for n in self.list() if n.pinned]


# --------------------------------------------------------------------------------------------------------
# GTK page
# --------------------------------------------------------------------------------------------------------

def _overlays(ctx):
    """The shell's OverlayManager, or one owned by the workspace tools when the shell has none yet."""
    manager = getattr(ctx.app, "overlays", None) or getattr(ctx.app, "_workspace_overlays", None)
    if manager is None:
        from core.overlay import OverlayManager
        manager = OverlayManager(ctx.app)
        try:
            ctx.app._workspace_overlays = manager
        except Exception:
            pass
    return manager


def _register_commands():
    from core.commands import Command, SCOPE_GLOBAL, registry
    reg = registry()
    if HOVER_COMMAND not in {c.id for c in reg.commands()}:
        reg.register(Command(HOVER_COMMAND, "Toggle hovered note", None, SCOPE_GLOBAL,
                             "Collapse or expand the pinned note under the mouse pointer.", category="Overlays"))
    return reg


def build(ctx, key):
    return NotesPage(ctx)


_PAGE_CSS = b"""
.notes-check label { font-size: 1.02em; }
.notes-check.done label { color: @mt_dim; text-decoration-line: line-through; }
.notes-overlay { padding: 4px 6px; min-width: 240px; }
.notes-overlay .notes-handle { color: @mt_gold; font-family: serif; font-weight: bold; }
.notes-editor text { font-family: monospace; }
"""


class NotesPage:
    """Factory object: builds the page widget (returned by build via __new__)."""

    def __new__(cls, ctx):
        from core import storage, ui
        from gi.repository import Gtk, Gdk, GLib

        _install_css(_PAGE_CSS)
        try:
            store = NotesStore(ctx.db)
        except storage.MigrationError as exc:
            page = ui.Page(subtitle="Notes could not open their storage")
            page.add(ui.error_view("Notes storage unavailable", str(exc)))
            return page
        return _NotesView(ctx, store).page


_CSS_DONE: set = set()


def _install_css(css: bytes) -> None:
    if css in _CSS_DONE:
        return
    from core import ui
    from gi.repository import Gdk, Gtk
    display = Gdk.Display.get_default()
    if display is None:
        return
    Gtk.StyleContext.add_provider_for_display(display, ui.load_css(css), 700)
    _CSS_DONE.add(css)


def set_button_content(button, text: str, icon_name: Optional[str] = None) -> None:
    """Icon + text child for a Gtk.Button / ToggleButton (set_label/set_icon_name replace each other)."""
    from core import ui
    from gi.repository import Gtk
    if not icon_name:
        button.set_label(text)
        return
    content = ui.hbox(6)
    content.set_halign(Gtk.Align.CENTER)
    content.append(ui.icon(icon_name))
    content.append(Gtk.Label(label=text))
    button.set_child(content)


def render_blocks(container, blocks: list[Block], on_toggle: Callable[[int, bool], None], *,
                  interactive: list | None = None, compact: bool = False) -> None:
    """Fill ``container`` (a vertical Gtk.Box) with labels and check buttons for ``blocks``."""
    from core import ui
    from gi.repository import Gtk
    ui.clear(container)
    if not blocks:
        container.append(ui.label("Empty note - start typing on the left.", "mt-dim"))
        return
    for block in blocks:
        if block.kind == "text":
            container.append(ui.label(ui.markdown_to_pango(block.text), markup=True, wrap=True,
                                      selectable=not compact))
            continue
        check = Gtk.CheckButton()
        text = ui.label(ui.markdown_to_pango(block.text or " "), markup=True, wrap=True)
        check.set_child(text)
        check.set_active(block.checked)
        check.add_css_class("notes-check")
        if block.checked:
            check.add_css_class("done")
        check.set_margin_start(block.indent * 18)
        check.connect("toggled", lambda b, line=block.line: on_toggle(line, b.get_active()))
        container.append(check)
        if interactive is not None:
            interactive.append(check)


class _NotesView:
    def __init__(self, ctx, store: NotesStore):
        from core import storage, ui
        from gi.repository import Gtk, Gdk

        self.ctx, self.store = ctx, store
        self.prefs = storage.get_settings().namespace("notes", {"checkbox_only": False})
        self.reg = _register_commands()
        self.current: Optional[Note] = None
        self.loading = False
        self.panels: dict[int, Any] = {}           # note id -> (OverlayPanel, refresh)
        self.save_later = ui.Debouncer(350, self._save_now)

        # --- side list
        self.nav = ui.NavList(on_select=self._open)
        side = ui.vbox(8)
        side.append(self.nav)
        self.nav.set_vexpand(True)

        # --- toolbar
        self.new_button = ui.button("New note", self._new, kind="primary", icon_name="list-add-symbolic")
        self.pin_button = Gtk.ToggleButton()
        set_button_content(self.pin_button, "Pin over game", "view-pin-symbolic")
        self.pin_button.set_tooltip_text("Show this note as an overlay above the game")
        self.pin_button.connect("toggled", self._pin_toggled)
        self.delete_button = ui.icon_button("user-trash-symbolic", self._delete, "Delete this note")
        self.reset_button = ui.button("Untick all", self._untick, icon_name="edit-undo-symbolic",
                                      tooltip="Clear every checkbox in this note")
        self.shortcut_box = ui.hbox(6)
        self._render_shortcut()
        toolbar = ui.Toolbar(self.new_button, self.reset_button, end=[self.shortcut_box, self.pin_button,
                                                                     self.delete_button])
        self.page = ui.Page(subtitle="Notes and checklists that stay with you in game. Saved as you type.",
                            toolbar=toolbar)
        self.page.add_css_class("notes-page")

        # overlay capability notice
        from core.overlay import overlay_capability
        cap = overlay_capability()
        if not cap.ok:
            self.page.add(ui.Banner("Pinned notes: " + cap.detail, "warning",
                                    detail="Pinning still works as an ordinary window on this desktop."))

        # --- editor + preview
        self.title_entry = Gtk.Entry(placeholder_text="Title (optional - the first line is used otherwise)")
        self.title_entry.add_css_class("mt-h2")
        self.title_entry.connect("changed", lambda *_: None if self.loading else self.save_later())

        fmt = ui.hbox(4)
        for icon, tip, fn in (("format-text-bold-symbolic", "Bold (Ctrl+B)", lambda: self._wrap("**")),
                              ("format-text-italic-symbolic", "Italic (Ctrl+I)", lambda: self._wrap("*")),
                              ("format-text-strikethrough-symbolic", "Strike", lambda: self._wrap("~~"))):
            fmt.append(ui.icon_button(icon, fn, tip, small=True))
        fmt.append(ui.separator(vertical=True))
        fmt.append(ui.button("Heading", lambda: self._prefix("## "), small=True, kind="flat"))
        fmt.append(ui.button("Bullet", lambda: self._prefix("- "), small=True, kind="flat"))
        fmt.append(ui.button("Checkbox", lambda: self._prefix("- [ ] "), small=True, kind="flat",
                             icon_name="checkbox-checked-symbolic"))

        self.view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=10, bottom_margin=10,
                                 left_margin=12, right_margin=12, vexpand=True)
        self.view.add_css_class("notes-editor")
        self.buffer = self.view.get_buffer()
        self.buffer.connect("changed", self._changed)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._editor_key)
        self.view.add_controller(keys)
        editor = ui.vbox(8)
        editor.append(fmt)
        editor.append(ui.scrolled(self.view, css="mt-textframe", min_height=260))

        self.progress_label = ui.label("", "mt-muted")
        self.progress = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
        progress_row = ui.hbox(10)
        progress_row.append(self.progress)
        progress_row.append(self.progress_label)
        self.preview = ui.vbox(6)
        preview_card = ui.Card(progress_row, ui.scrolled(self.preview, min_height=220), title="Preview",
                               subtitle="Tick boxes here or in the pinned overlay")
        preview_card.set_hexpand(True)
        preview_card.set_vexpand(True)

        split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=False, vexpand=True)
        editor.set_size_request(320, -1)
        split.set_start_child(editor)
        split.set_end_child(preview_card)
        split.set_resize_start_child(True)
        split.set_shrink_start_child(False)
        split.set_shrink_end_child(False)
        split.set_position(470)
        preview_card.set_margin_start(10)

        main = ui.vbox(10)
        main.append(self.title_entry)
        main.append(split)
        self.empty = ui.StateStack(main)
        settings = self._settings_card()
        main_col = ui.vbox(12)
        main_col.append(self.empty)
        main_col.append(settings)
        self.page.add(ui.TwoPane(side, main_col, side_width=240))

        self._reload_list()
        notes = self.store.list()
        last = self.store.kv.get("last_note")
        chosen = next((n for n in notes if n.id == last), notes[0] if notes else None)
        if chosen:
            self.nav.select(chosen.id)
            self._open(chosen.id)
        else:
            self._show_empty()
        if self.store.imported_legacy:
            ui.toast(self.page, "Your old field notes were imported as a note", "success")

        # global command wiring (only when the shell runs a HotkeyManager)
        hotkeys = getattr(ctx.app, "hotkeys", None)
        if hotkeys is not None:
            try:
                hotkeys.connect(TOGGLE_COMMAND, lambda _a: self.toggle_overlays())
                hotkeys.connect(HOVER_COMMAND, lambda _a: self.toggle_hovered())
            except Exception as exc:                 # never let wiring break the page
                print("notes: hotkey wiring failed:", exc)
        self.unsubscribe = self.reg.subscribe(lambda _ids: self._render_shortcut())
        self.page.connect("destroy", lambda *_: self.unsubscribe())
        # app-local Ctrl+Shift+X while the dashboard has focus
        page_keys = Gtk.EventControllerKey()
        page_keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        page_keys.connect("key-pressed", self._page_key)
        self.page.add_controller(page_keys)
        # restore pinned overlays from the last session
        for note in self.store.pinned():
            self._show_overlay(note.id)

    # -- settings card ---------------------------------------------------------------------------------
    def _settings_card(self):
        from core import ui
        from gi.repository import Gtk
        checkbox_only = ui.switch_row(
            "Only toggle notes by clicking the checkbox", self.prefs.get_bool("checkbox_only"),
            self._set_checkbox_only,
            hint="Clicks on note text pass through to the game; only the boxes, the handle and collapse react.")
        self.hover_label = ui.label("", "mt-gold")
        bind = ui.button("Bind", self._bind_hover, small=True)
        clear = ui.button("Clear", self._clear_hover, small=True)
        hover_ctrl = ui.hbox(8)
        hover_ctrl.append(self.hover_label)
        hover_ctrl.append(bind)
        hover_ctrl.append(clear)
        hover_row = ui.form_row("Toggle hovered note", hover_ctrl,
                                "Collapses or expands the pinned note under the mouse pointer.")
        self._render_hover()
        group = ui.form_group("In-game notes", checkbox_only, hover_row)
        expander = Gtk.Expander(label="Overlay settings")
        expander.set_child(group)
        return expander

    def _render_hover(self):
        self.hover_label.set_text(self.reg.label(HOVER_COMMAND))

    def _render_shortcut(self):
        from core import ui
        ui.clear(self.shortcut_box)
        label = self.reg.label(TOGGLE_COMMAND)
        if label and label != "Unbound":
            self.shortcut_box.append(ui.shortcut(label))
            self.shortcut_box.append(ui.caption("show / hide pinned"))
        if hasattr(self, "hover_label"):
            self._render_hover()

    def _bind_hover(self):
        from tools.keyboard import capture_binding
        capture_binding(self.page, self.reg, HOVER_COMMAND, getattr(self.ctx.app, "hotkeys", None),
                        on_done=lambda: self._render_hover())

    def _clear_hover(self):
        self.reg.clear_binding(HOVER_COMMAND)
        self._render_hover()

    def _set_checkbox_only(self, value: bool):
        if self.prefs.get_bool("checkbox_only") == value:
            return
        self.prefs.set("checkbox_only", value)
        for note_id in list(self.panels):          # rebuild with the new input model
            self._hide_overlay(note_id, unpin=False)
            self._show_overlay(note_id)

    # -- list / selection ------------------------------------------------------------------------------
    def _reload_list(self):
        self.nav.clear_items()
        notes = self.store.list()
        self.nav.add_section(f"{len(notes)} note{'s' if len(notes) != 1 else ''}")
        for note in notes:
            done, total = checklist_progress(note.body)
            trailing = f"{done}/{total}" if total else None
            self.nav.add_item(note.id, note.display_title, trailing,
                              icon_name="view-pin-symbolic" if note.pinned else "text-x-generic-symbolic")

    def _show_empty(self):
        from core import ui
        self.current = None
        self.empty.show_empty("No notes yet", "Create a note for routes, checklists or league goals.",
                              icon_name="document-edit-symbolic",
                              action=ui.button("New note", self._new, kind="primary"))
        for w in (self.pin_button, self.delete_button, self.reset_button):
            w.set_sensitive(False)

    def _open(self, note_id):
        self.save_later.flush()
        note = self.store.get(note_id)
        if note is None:
            return
        self.current = note
        self.loading = True
        self.title_entry.set_text(note.title)
        self.buffer.set_text(note.body)
        self.pin_button.set_active(note.pinned)
        self.loading = False
        self.store.kv.set("last_note", note.id)
        for w in (self.pin_button, self.delete_button, self.reset_button):
            w.set_sensitive(True)
        self.empty.show_content()
        self._render_preview()

    def _new(self):
        from core import ui
        self.save_later.flush()
        note = self.store.create("", "# New note\n- [ ] ")
        self._reload_list()
        self.nav.select(note.id)
        self._open(note.id)
        self.view.grab_focus()
        self.buffer.place_cursor(self.buffer.get_end_iter())

    def _delete(self):
        from core import ui
        if not self.current:
            return
        note = self.current

        def really():
            self._hide_overlay(note.id)
            self.store.delete(note.id)
            self._reload_list()
            notes = self.store.list()
            if notes:
                self.nav.select(notes[0].id)
                self._open(notes[0].id)
            else:
                self._show_empty()
            ui.toast(self.page, f"Deleted “{note.display_title}”", "info")
        ui.confirm(self.page, "Delete note?", f"“{note.display_title}” will be removed permanently.", really,
                   confirm_label="Delete", destructive=True)

    def _untick(self):
        if not self.current:
            return
        self._set_body(reset_checks(self._text()))

    # -- editing ---------------------------------------------------------------------------------------
    def _text(self) -> str:
        return self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), True)

    def _selection(self) -> tuple[int, int]:
        bounds = self.buffer.get_selection_bounds()
        if bounds:
            return bounds[0].get_offset(), bounds[1].get_offset()
        cursor = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_offset()
        return cursor, cursor

    def _apply(self, text: str, start: int, end: int):
        self.buffer.set_text(text)
        self.buffer.select_range(self.buffer.get_iter_at_offset(start), self.buffer.get_iter_at_offset(end))
        self.view.grab_focus()

    def _wrap(self, marker: str):
        self._apply(*wrap_selection(self._text(), *self._selection(), marker))

    def _prefix(self, prefix: str):
        self._apply(*prefix_lines(self._text(), *self._selection(), prefix))

    def _editor_key(self, _ctrl, keyval, _code, state):
        from gi.repository import Gdk
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl and keyval in (Gdk.KEY_b, Gdk.KEY_B):
            self._wrap("**")
            return True
        if ctrl and keyval in (Gdk.KEY_i, Gdk.KEY_I):
            self._wrap("*")
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not state & Gdk.ModifierType.SHIFT_MASK:
            # continue a checklist / bullet on Enter; an empty item ends the list
            it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
            start = it.copy()
            start.set_line_offset(0)
            line = self.buffer.get_text(start, it, True)
            match = re.match(r"^(\s*)([-*+] \[[ xX]\] |[-*+] )(.*)$", line)
            if match:
                if not match.group(3).strip():
                    self.buffer.delete(start, it)
                    return True
                marker = match.group(2)
                marker = re.sub(r"\[[xX]\]", "[ ]", marker)
                self.buffer.insert_at_cursor("\n" + match.group(1) + marker)
                return True
        return False

    def _page_key(self, _ctrl, keyval, _code, state):
        from gi.repository import Gdk
        from core.hotkeys import accelerator_from_gdk
        accel = accelerator_from_gdk(keyval, state)
        binding = self.reg.binding(TOGGLE_COMMAND)
        if accel is not None and binding is not None and accel.same_chord(binding) \
                and getattr(self.ctx.app, "hotkeys", None) is None:
            self.toggle_overlays()
            return True
        return False

    def _changed(self, *_):
        if self.loading:
            return
        self.save_later()
        self._render_preview()

    def _save_now(self):
        if not self.current:
            return
        body, title = self._text(), self.title_entry.get_text()
        if body == self.current.body and title == self.current.title:
            return
        self.store.update(self.current.id, title=title, body=body)
        self.current.body, self.current.title = body, title
        done, total = checklist_progress(body)
        try:
            self.nav.set_trailing(self.current.id, f"{done}/{total}" if total else None)
            row = self._nav_row(self.current.id)
            if row is not None:
                self._set_row_title(row, self.current.display_title)
        except Exception:
            pass
        self._refresh_overlay(self.current.id)

    def _nav_row(self, note_id):
        rows = getattr(self.nav, "_rows", None)
        return rows.get(note_id) if isinstance(rows, dict) else None

    @staticmethod
    def _set_row_title(row, text):
        from gi.repository import Gtk
        child = row.get_child().get_first_child() if row.get_child() else None
        while child is not None:
            if isinstance(child, Gtk.Label):
                child.set_text(text)
                return
            child = child.get_next_sibling()

    def _set_body(self, body: str):
        """Replace the body (checkbox toggles), keeping the cursor line roughly where it was."""
        cursor = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_offset()
        self.loading = True
        self.buffer.set_text(body)
        self.buffer.place_cursor(self.buffer.get_iter_at_offset(min(cursor, len(body))))
        self.loading = False
        self._render_preview()
        self.save_later()
        self.save_later.flush()

    def _render_preview(self):
        body = self._text()
        render_blocks(self.preview, parse_note(body), self._toggle_from_preview)
        done, total = checklist_progress(body)
        self.progress.set_visible(bool(total))
        self.progress.set_fraction(done / total if total else 0)
        self.progress_label.set_text(f"{done} of {total} done" if total else "No checklist items")

    def _toggle_from_preview(self, line: int, checked: bool):
        from gi.repository import GLib
        body = toggle_check(self._text(), line, checked)
        GLib.idle_add(lambda: (self._set_body(body), False)[1])   # not inside the button's own signal

    # -- overlays --------------------------------------------------------------------------------------
    def _pin_toggled(self, button):
        if self.loading or not self.current:
            return
        if button.get_active():
            self.store.set_pinned(self.current.id, True)
            self._show_overlay(self.current.id)
        else:
            self._hide_overlay(self.current.id)
        self._reload_list()
        self.nav.select(self.current.id)

    def _overlay_widget(self, note_id: int, checkbox_only: bool):
        from core import ui
        from gi.repository import Gtk
        interactive: list = []
        box = ui.vbox(6, css="notes-overlay")
        head = ui.hbox(6)
        handle = ui.label("", "notes-handle", ellipsize=True, hexpand=True)
        handle.set_tooltip_text("Drag to move")
        collapse = ui.icon_button("pan-up-symbolic", None, "Collapse", small=True)
        unpin = ui.icon_button("window-close-symbolic", None, "Unpin", small=True)
        head.append(handle)
        head.append(collapse)
        head.append(unpin)
        content = ui.vbox(4)
        box.append(head)
        box.append(content)
        interactive.extend([handle, collapse, unpin])
        state = {"collapsed": False}

        def refresh():
            note = self.store.get(note_id)
            if note is None:
                return
            done, total = checklist_progress(note.body)
            handle.set_text(note.display_title + (f"  ·  {done}/{total}" if total else ""))
            checks: list = []
            render_blocks(content, parse_note(note.body), lambda line, value: self._toggle_from_overlay(
                note_id, line, value), interactive=checks, compact=True)
            content.set_visible(not state["collapsed"])
            panel = self.panels.get(note_id, (None,))[0]
            if panel is not None and checkbox_only:
                for widget in checks:
                    panel.add_interactive_widget(widget)

        def toggle_collapse():
            state["collapsed"] = not state["collapsed"]
            content.set_visible(not state["collapsed"])
            collapse.set_icon_name("pan-down-symbolic" if state["collapsed"] else "pan-up-symbolic")

        collapse.connect("clicked", lambda *_: toggle_collapse())
        unpin.connect("clicked", lambda *_: self._unpin(note_id))
        return box, handle, refresh, toggle_collapse, interactive

    def _show_overlay(self, note_id: int):
        from core.overlay import Placement
        if note_id in self.panels:
            self.panels[note_id][0].show()
            return
        checkbox_only = self.prefs.get_bool("checkbox_only")
        widget, handle, refresh, collapse, interactive = self._overlay_widget(note_id, checkbox_only)
        manager = _overlays(self.ctx)
        name = f"notes-{note_id}"
        try:
            if name in manager:
                manager.remove(name)
            offset = 40 * (len(self.panels) % 6)
            panel = manager.create(name, widget, default=Placement("left", dx=24 + offset, dy=-120 + offset),
                                   click_through=checkbox_only, title="Note")
        except Exception as exc:
            from core import ui
            ui.toast(self.page, f"Could not open the note overlay: {exc}", "error")
            return
        for w in interactive:
            panel.add_interactive_widget(w)
        panel.attach_drag_handle(handle)
        panel.set_pinned(True)
        self.panels[note_id] = (panel, refresh, collapse)
        refresh()
        panel.show()

    def _hide_overlay(self, note_id: int, unpin: bool = True):
        entry = self.panels.pop(note_id, None)
        if entry is not None:
            try:
                _overlays(self.ctx).remove(f"notes-{note_id}")
            except Exception:
                entry[0].destroy()
        if unpin:
            self.store.set_pinned(note_id, False)

    def _unpin(self, note_id: int):
        from gi.repository import GLib

        def later():
            self._hide_overlay(note_id)
            self._reload_list()
            if self.current:
                self.nav.select(self.current.id)
                if self.current.id == note_id:
                    self.loading = True
                    self.pin_button.set_active(False)
                    self.loading = False
            return False
        GLib.idle_add(later)

    def _refresh_overlay(self, note_id: int):
        entry = self.panels.get(note_id)
        if entry is not None:
            entry[1]()

    def _toggle_from_overlay(self, note_id: int, line: int, value: bool):
        from gi.repository import GLib

        def later():
            note = self.store.get(note_id)
            if note is None:
                return False
            body = toggle_check(note.body, line, value)
            if self.current and self.current.id == note_id:
                self._set_body(body)
            else:
                self.store.update(note_id, body=body)
                self._refresh_overlay(note_id)
                done, total = checklist_progress(body)
                self.nav.set_trailing(note_id, f"{done}/{total}" if total else None)
            return False
        GLib.idle_add(later)

    def toggle_overlays(self):
        """Ctrl+Shift+X: show/hide every pinned note (pins survive)."""
        from core import ui
        if not self.panels:
            pinned = self.store.pinned()
            if not pinned and self.current:
                self.store.set_pinned(self.current.id, True)
                pinned = [self.current]
                self.loading = True
                self.pin_button.set_active(True)
                self.loading = False
                self._reload_list()
            for note in pinned:
                self._show_overlay(note.id)
            return
        visible = any(entry[0].visible for entry in self.panels.values())
        for entry in self.panels.values():
            if visible:
                entry[0].hide(force=True)
            else:
                entry[0].show()

    def toggle_hovered(self):
        """Collapse/expand the pinned note under the pointer (pointer read with xdotool, off-thread)."""
        from core import ui
        import subprocess

        def pointer():
            out = subprocess.run(["xdotool", "getmouselocation", "--shell"], capture_output=True, text=True,
                                 timeout=1).stdout
            vals = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            return int(vals["X"]), int(vals["Y"])

        def done(pos):
            x, y = pos
            for panel, _refresh, collapse in self.panels.values():
                at = panel.position()
                if not at or not panel.visible:
                    continue
                w, h = panel.window.get_width(), panel.window.get_height()
                if at[0] <= x <= at[0] + w and at[1] <= y <= at[1] + h:
                    collapse()
                    return
        ui.run_async(pointer, done, lambda exc: print("notes: pointer position unavailable:", exc))
