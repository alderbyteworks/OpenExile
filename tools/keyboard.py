"""Keyboard Layout (UI-04): a visual keyboard + mouse map of every command binding from core.commands,
modifier layers, conflict highlighting with jump-to, live key/mouse test, and rebinding.

GTK-free layout and mapping helpers first (tested in tests/test_workspace.py), GTK page below.
``capture_binding`` is reused by the Notes and Scroll Click pages.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

KEYS = ("Keyboard",)

# --------------------------------------------------------------------------------------------------------
# Layout model (GTK-free)
# --------------------------------------------------------------------------------------------------------

# (keysym id, label, width in key units). None id = gap.
MAIN_ROWS: tuple = (
    (("Escape", "Esc", 1), (None, "", .6), ("F1", "F1", 1), ("F2", "F2", 1), ("F3", "F3", 1), ("F4", "F4", 1),
     (None, "", .4), ("F5", "F5", 1), ("F6", "F6", 1), ("F7", "F7", 1), ("F8", "F8", 1), (None, "", .4),
     ("F9", "F9", 1), ("F10", "F10", 1), ("F11", "F11", 1), ("F12", "F12", 1)),
    (("grave", "`", 1), ("1", "1", 1), ("2", "2", 1), ("3", "3", 1), ("4", "4", 1), ("5", "5", 1),
     ("6", "6", 1), ("7", "7", 1), ("8", "8", 1), ("9", "9", 1), ("0", "0", 1), ("minus", "-", 1),
     ("equal", "=", 1), ("BackSpace", "Backspace", 2)),
    (("Tab", "Tab", 1.5), ("q", "Q", 1), ("w", "W", 1), ("e", "E", 1), ("r", "R", 1), ("t", "T", 1),
     ("y", "Y", 1), ("u", "U", 1), ("i", "I", 1), ("o", "O", 1), ("p", "P", 1), ("bracketleft", "[", 1),
     ("bracketright", "]", 1), ("backslash", "\\", 1.5)),
    (("Caps_Lock", "Caps", 1.75), ("a", "A", 1), ("s", "S", 1), ("d", "D", 1), ("f", "F", 1), ("g", "G", 1),
     ("h", "H", 1), ("j", "J", 1), ("k", "K", 1), ("l", "L", 1), ("semicolon", ";", 1),
     ("apostrophe", "'", 1), ("Return", "Enter", 2.25)),
    (("Shift_L", "Shift", 2.25), ("z", "Z", 1), ("x", "X", 1), ("c", "C", 1), ("v", "V", 1), ("b", "B", 1),
     ("n", "N", 1), ("m", "M", 1), ("comma", ",", 1), ("period", ".", 1), ("slash", "/", 1),
     ("Shift_R", "Shift", 2.75)),
    (("Control_L", "Ctrl", 1.5), ("Super_L", "Super", 1.25), ("Alt_L", "Alt", 1.25), ("space", "Space", 6.25),
     ("Alt_R", "Alt", 1.25), ("Menu", "Menu", 1.25), ("Control_R", "Ctrl", 1.5)),
)
NAV_ROWS: tuple = (
    (("Print", "PrtSc", 1), ("Scroll_Lock", "ScrLk", 1), ("Pause", "Pause", 1)),
    (("Insert", "Ins", 1), ("Home", "Home", 1), ("Page_Up", "PgUp", 1)),
    (("Delete", "Del", 1), ("End", "End", 1), ("Page_Down", "PgDn", 1)),
    ((None, "", 1), (None, "", 1), (None, "", 1)),
    ((None, "", 1), ("Up", "↑", 1), (None, "", 1)),
    (("Left", "←", 1), ("Down", "↓", 1), ("Right", "→", 1)),
)

MODIFIER_KEYS = {"ctrl": ("Control_L", "Control_R"), "shift": ("Shift_L", "Shift_R"),
                 "alt": ("Alt_L", "Alt_R"), "super": ("Super_L",)}

#: Shifted keysyms live on the same physical key as their unshifted partner (US layout).
SHIFTED = {"asciitilde": "grave", "exclam": "1", "at": "2", "numbersign": "3", "dollar": "4",
           "percent": "5", "asciicircum": "6", "ampersand": "7", "asterisk": "8", "parenleft": "9",
           "parenright": "0", "underscore": "minus", "plus": "equal", "braceleft": "bracketleft",
           "braceright": "bracketright", "bar": "backslash", "colon": "semicolon", "quotedbl": "apostrophe",
           "less": "comma", "greater": "period", "question": "slash"}
ALIASES = {"KP_Enter": "Return", "Prior": "Page_Up", "Next": "Page_Down", "ISO_Left_Tab": "Tab"}

LAYERS: tuple = ("none", "ctrl", "shift", "alt", "ctrl+shift", "ctrl+alt", "other")
LAYER_LABELS = {"none": "No modifier", "ctrl": "Ctrl", "shift": "Shift", "alt": "Alt",
                "ctrl+shift": "Ctrl+Shift", "ctrl+alt": "Ctrl+Alt", "other": "Other"}

ALL_KEY_IDS = frozenset(k for rows in (MAIN_ROWS, NAV_ROWS) for row in rows for k, _l, _w in row if k)


def key_position(accel) -> tuple[str, frozenset]:
    """(physical key id, effective modifiers) for an Accelerator. Shifted symbols move to their base key
    and gain Shift (``Ctrl++`` → ``equal`` with ctrl+shift); a physical binding uses its US key name."""
    key = ALIASES.get(accel.key, accel.key)
    mods = set(accel.mods)
    if key in SHIFTED:
        key = SHIFTED[key]
        mods.add("shift")
    if len(key) == 1 and key.isalpha():
        key = key.lower()
    return key, frozenset(mods)


def layer_name(mods: Iterable[str]) -> str:
    mods = frozenset(mods)
    order = [m for m in ("ctrl", "shift", "alt", "super") if m in mods]
    name = "+".join(order) if order else "none"
    return name if name in LAYERS else "other"


def binding_map(registry) -> dict:
    """``{(layer, key id): [Command, ...]}`` for every command with an effective binding."""
    out: dict = {}
    for command in registry.commands():
        accel = registry.binding(command.id)
        if accel is None:
            continue
        key, mods = key_position(accel)
        out.setdefault((layer_name(mods), key), []).append(command)
    return out


def layer_counts(mapping: dict) -> dict:
    counts = {layer: 0 for layer in LAYERS}
    for (layer, _key), commands in mapping.items():
        counts[layer] += len(commands)
    return counts


def conflicted_ids(registry) -> dict:
    """``{command id: "error" | "warning"}`` for commands involved in any conflict (worst severity)."""
    out: dict = {}
    for conflict in registry.conflicts():
        for command_id in conflict.command_ids:
            if out.get(command_id) != "error":
                out[command_id] = conflict.severity
    return out


def unplaced(mapping: dict) -> list:
    """Bindings on keys the drawn keyboard does not show (media keys, numpad ...)."""
    return [(layer, key, cmds) for (layer, key), cmds in mapping.items() if key not in ALL_KEY_IDS]


def mouse_bindings(scroll_prefs: Optional[dict]) -> list[tuple[str, str, str, bool]]:
    """(control, chord text, action, active) rows for the mouse map, from the Stash base-name search
    (``tools.scroll_click`` namespace) plus the game's own mouse chords."""
    rows = [
        ("left", "Ctrl + Left click", "Game: move item to stash / inventory", True),
        ("left", "Shift + Left click", "Game: apply currency repeatedly", True),
        ("right", "Right click", "Game: pick up currency to apply", True),
        ("middle", "Middle click", "Unbound", False),
    ]
    return rows


# --------------------------------------------------------------------------------------------------------
# Rebinding dialog (shared)
# --------------------------------------------------------------------------------------------------------

def capture_binding(parent, registry, command_id: str, hotkeys=None, on_done: Optional[Callable[[], Any]] = None):
    """Modal "press the new shortcut" window. Esc cancels, Backspace clears, conflicts ask before forcing.
    Global grabs are suspended while recording (when the shell runs a HotkeyManager)."""
    from core import ui
    from core.commands import BindingConflict
    from core.hotkeys import accelerator_from_gdk
    from gi.repository import Gdk, Gtk

    try:
        command = registry.get(command_id)
    except KeyError:
        command = None
    title = command.title if command else command_id
    root = parent.get_root() if parent is not None else None
    win = Gtk.Window(title=f"Bind {title}", modal=True, resizable=False, default_width=440)
    if isinstance(root, Gtk.Window):
        win.set_transient_for(root)
    box = ui.vbox(12, margin=20)
    box.append(ui.heading(f"Bind “{title}”", 2))
    box.append(ui.label(f"Current: {registry.label(command_id)}", "mt-muted"))
    prompt = ui.label("Press the new key combination…", "mt-h3")
    box.append(prompt)
    box.append(ui.caption("Esc cancels · Backspace clears the binding"))
    notice = ui.Banner("", "warning")
    notice.set_visible(False)
    box.append(notice)
    buttons = ui.hbox(8)
    buttons.set_halign(Gtk.Align.END)
    force_button = ui.button("Bind anyway", None, kind="danger")
    force_button.set_visible(False)
    cancel_button = ui.button("Cancel", lambda: finish(False))
    buttons.append(force_button)
    buttons.append(cancel_button)
    box.append(buttons)
    win.set_child(box)
    state = {"pending": None, "done": False}
    if hotkeys is not None:
        try:
            hotkeys.suspend()
        except Exception:
            pass

    def finish(changed: bool):
        if state["done"]:
            return
        state["done"] = True
        if hotkeys is not None:
            try:
                hotkeys.resume()
            except Exception:
                pass
        win.destroy()
        if on_done is not None:
            on_done()
        if changed and parent is not None:
            ui.toast(parent, f"{title}: {registry.label(command_id)}", "success")

    def apply(accel, force=False):
        try:
            warnings = registry.set_binding(command_id, accel, force=force)
        except BindingConflict as exc:
            state["pending"] = accel
            notice.update(f"{accel.label()} is already used", "\n".join(c.detail for c in exc.conflicts), "error")
            notice.set_visible(True)
            force_button.set_visible(True)
            prompt.set_text("Press another combination, or bind anyway (the other command keeps it too).")
            return
        if warnings and parent is not None:
            ui.toast(parent, "; ".join(w.detail for w in warnings), "warning", timeout=6)
        finish(True)

    force_button.connect("clicked", lambda *_: apply(state["pending"], force=True) if state["pending"] else None)

    def pressed(_c, keyval, _code, mods):
        plain = not (mods & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK |
                             Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.SUPER_MASK))
        if keyval == Gdk.KEY_Escape and plain:
            finish(False)
            return True
        if keyval == Gdk.KEY_BackSpace and plain:
            registry.clear_binding(command_id)
            finish(True)
            return True
        accel = accelerator_from_gdk(keyval, mods)
        if accel is None:
            return True                                     # bare modifier: keep waiting
        prompt.set_text(accel.label())
        apply(accel)
        return True

    keys = Gtk.EventControllerKey()
    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect("key-pressed", pressed)
    win.add_controller(keys)
    win.connect("close-request", lambda *_: (finish(False), False)[1])
    win.present()
    return win


# --------------------------------------------------------------------------------------------------------
# GTK page
# --------------------------------------------------------------------------------------------------------

_CSS = b"""
.kb-board { padding: 14px; }
.kb-key { min-height: 46px; padding: 2px 4px; border-radius: 6px; border: 1px solid @mt_border;
          background: @mt_surface; box-shadow: inset 0 -2px 0 alpha(black, .35); }
.kb-key:hover { border-color: @mt_border_strong; }
.kb-key .kb-cap { font-size: .82em; color: @mt_muted; }
.kb-key .kb-cmd { font-size: .72em; color: @mt_gold_bright; }
.kb-key.kb-bound { background: alpha(@mt_gold, .16); border-color: alpha(@mt_gold, .7); }
.kb-key.kb-bound .kb-cap { color: @mt_ivory; font-weight: bold; }
.kb-key.kb-warning { border-color: @mt_amber; background: alpha(@mt_amber, .18); }
.kb-key.kb-conflict { border-color: @mt_red; background: alpha(@mt_red, .22); }
.kb-key.kb-mod { background: alpha(@mt_blue, .22); border-color: @mt_blue; }
.kb-key.kb-pressed { background: alpha(@mt_green, .35); border-color: @mt_green; }
.kb-key.kb-selected { border-color: @mt_gold_bright; border-width: 2px; }
.kb-gap { min-height: 46px; }
.kb-row-title { font-weight: bold; }
.kb-cmd-row { padding: 6px 8px; }
"""

UNIT = 46


def build(ctx, key):
    from tools.notes import _install_css
    _install_css(_CSS)
    return _KeyboardView(ctx).page


class _KeyboardView:
    def __init__(self, ctx):
        from core import ui, storage
        from core.commands import registry
        from gi.repository import Gtk, GLib

        self.ctx = ctx
        self.reg = registry()
        try:                                        # make sure tool commands show up even before those tools open
            from tools.notes import _register_commands
            _register_commands()
        except Exception as exc:
            print("keyboard: optional commands not registered:", exc)
        self.hotkeys = getattr(ctx.app, "hotkeys", None)
        self.layer = "none"
        self.selected_id: Optional[str] = None
        self.key_widgets: dict = {}
        self.cmd_rows: dict = {}

        self.layers = ui.SegmentedControl([(l, LAYER_LABELS[l]) for l in LAYERS], 0, self._set_layer)
        self.search = ui.search_entry("Filter commands", lambda _t: self._fill_commands(), width=200)
        reset_all = ui.button("Reset all", self._reset_all, icon_name="edit-undo-symbolic", kind="flat")
        pin = ui.button("Pin cheat sheet", self._pin, icon_name="view-pin-symbolic",
                        tooltip="Show the current layer's bindings over the game while you test them")
        self.page = ui.Page(subtitle="Every OpenExile shortcut on your keyboard and mouse. Click a key or a command "
                                     "to rebind it; press keys here to test them.",
                            toolbar=ui.Toolbar(self.layers, end=[pin, reset_all]), scroll=True)
        self.conflict_box = ui.vbox(6)
        self.page.add(self.conflict_box)
        self.status_banner = ui.Banner("", "info")
        self.page.add(self.status_banner)

        # keyboard + mouse
        self.board = ui.hbox(18, css="kb-board")
        self.board.append(self._build_rows(MAIN_ROWS))
        self.board.append(self._build_rows(NAV_ROWS))
        self.mouse_area = Gtk.DrawingArea(content_width=96, content_height=150)
        self.mouse_area.set_draw_func(self._draw_mouse)
        self.mouse_pressed: Optional[str] = None
        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self._mouse_click)
        self.mouse_area.add_controller(click)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", lambda *_: (self._flash_mouse("wheel"), True)[1])
        self.mouse_area.add_controller(scroll)
        self.mouse_list = ui.vbox(4)
        self.mouse_area.set_valign(Gtk.Align.CENTER)
        board_card = ui.Card(ui.scrolled(self.board, horizontal=True, vertical=False), title="Layout",
                             subtitle="Gold = bound · red = conflict · amber = warning · blue = held modifiers",
                             kind="flush")
        board_card.set_vexpand(False)
        self.page.add(board_card)

        # lower half: commands | mouse + details
        self.cmd_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.cmd_list.add_css_class("mt-list")
        self.cmd_list.connect("row-selected", self._row_selected)
        cmd_card = ui.Card(ui.scrolled(self.cmd_list, min_height=220), title="Commands",
                           action=self.search, kind="")
        cmd_card.set_hexpand(True)
        self.detail = ui.vbox(8)
        detail_card = ui.Card(self.detail, title="Selected")
        mouse_row = ui.hbox(12)
        mouse_row.append(self.mouse_area)
        self.mouse_list.set_hexpand(True)
        mouse_row.append(self.mouse_list)
        mouse_card = ui.Card(mouse_row, title="Mouse",
                             subtitle="Game mouse controls")
        right = ui.vbox(12)
        right.append(detail_card)
        right.append(mouse_card)
        right.set_size_request(420, -1)
        lower = ui.hbox(12)
        lower.append(cmd_card)
        lower.append(right)
        lower.set_vexpand(True)
        self.page.add(lower)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key_pressed)
        keys.connect("key-released", self._key_released)
        self.page.add_controller(keys)
        self.page.set_focusable(True)

        self.unsubscribe = self.reg.subscribe(lambda _ids: GLib.idle_add(self.refresh))
        self.page.connect("destroy", lambda *_: self.unsubscribe())
        self.refresh()

    # -- construction ----------------------------------------------------------------------------------
    def _build_rows(self, rows):
        from core import ui
        from gi.repository import Gtk, Pango
        col = ui.vbox(5)
        for row in rows:
            line = ui.hbox(5)
            for key_id, cap, width in row:
                px = int(UNIT * width + 5 * (width - 1))
                if key_id is None:
                    gap = ui.vbox(0, css="kb-gap")
                    gap.set_size_request(px, UNIT)
                    line.append(gap)
                    continue
                button = Gtk.Button()
                button.add_css_class("kb-key")
                button.set_size_request(px, UNIT)
                inner = ui.vbox(0)
                cap_label = ui.label(cap, "kb-cap", xalign=0.0)
                cmd_label = ui.label("", "kb-cmd", xalign=0.0, ellipsize=True)
                cmd_label.set_max_width_chars(max(4, int(width * 6)))
                inner.append(cap_label)
                inner.append(cmd_label)
                button.set_child(inner)
                button.connect("clicked", lambda _b, k=key_id: self._key_clicked(k))
                line.append(button)
                self.key_widgets[key_id] = (button, cmd_label)
            col.append(line)
        return col

    # -- refresh ---------------------------------------------------------------------------------------
    def refresh(self):
        self.mapping = binding_map(self.reg)
        self.conflicts = conflicted_ids(self.reg)
        counts = layer_counts(self.mapping)
        for index, layer in enumerate(LAYERS):
            n = counts.get(layer, 0)
            self.layers.buttons[index].set_label(f"{LAYER_LABELS[layer]}" + (f"  {n}" if n else ""))
        self._paint_keys()
        self._fill_conflicts()
        self._fill_commands()
        self._fill_detail()
        self._fill_mouse()
        self._fill_status()
        return False

    def _fill_status(self):
        from core.commands import CapabilityState
        if self.hotkeys is None:
            self.status_banner.update("Global shortcuts are not active in this session",
                                      "Bindings are saved and shown here; the shortcut service "
                                      "(core.hotkeys.HotkeyManager) is started by the app shell. Until then "
                                      "only in-window shortcuts work.", "warning")
            return
        try:
            cap = self.hotkeys.capability()
        except Exception as exc:
            self.status_banner.update(f"Shortcut service error: {exc}", None, "error")
            return
        kind = "success" if cap.state is CapabilityState.AVAILABLE else "warning"
        self.status_banner.update(f"Global shortcuts: {cap.state.value.replace('-', ' ')}", cap.detail, kind)

    def _paint_keys(self):
        mods_of_layer = set() if self.layer in ("none", "other") else set(self.layer.split("+"))
        held_keys = {k for m in mods_of_layer for k in MODIFIER_KEYS.get(m, ())}
        selected_key = None
        if self.selected_id:
            accel = self.reg.binding(self.selected_id)
            if accel is not None:
                key, mods = key_position(accel)
                if layer_name(mods) == self.layer:
                    selected_key = key
        for key_id, (button, cmd_label) in self.key_widgets.items():
            for css in ("kb-bound", "kb-conflict", "kb-warning", "kb-mod", "kb-selected"):
                button.remove_css_class(css)
            commands = self.mapping.get((self.layer, key_id), [])
            if commands:
                button.add_css_class("kb-bound")
                severities = {self.conflicts.get(c.id) for c in commands}
                if "error" in severities or len(commands) > 1:
                    button.add_css_class("kb-conflict")
                elif "warning" in severities:
                    button.add_css_class("kb-warning")
                cmd_label.set_text(" / ".join(c.title for c in commands))
                button.set_tooltip_text("\n".join(
                    f"{c.title} — {self.reg.label(c.id)}" + (f"\n  {c.description}" if c.description else "")
                    for c in commands))
            else:
                cmd_label.set_text("")
                button.set_tooltip_text(None)
            if key_id in held_keys:
                button.add_css_class("kb-mod")
            if key_id == selected_key:
                button.add_css_class("kb-selected")

    def _fill_conflicts(self):
        from core import ui
        ui.clear(self.conflict_box)
        conflicts = self.reg.conflicts()
        for conflict in conflicts[:6]:
            first = conflict.command_ids[0] if conflict.command_ids else None
            jump = ui.button("Show", (lambda cid=first: self._select(cid, jump=True)) if first else None,
                             small=True)
            banner = ui.Banner(conflict.detail, "error" if conflict.severity == "error" else "warning",
                               action=jump)
            self.conflict_box.append(banner)
        if len(conflicts) > 6:
            self.conflict_box.append(ui.caption(f"…and {len(conflicts) - 6} more"))

    def _fill_commands(self):
        from core import ui
        from core.commands import SCOPE_OBSERVE
        from gi.repository import Gtk
        needle = self.search.get_text().casefold() if hasattr(self, "search") else ""
        ui.clear(self.cmd_list)
        self.cmd_rows.clear()
        by_cat: dict = {}
        for command in self.reg.commands():
            hay = f"{command.title} {command.id} {command.description} {self.reg.label(command.id)}".casefold()
            if needle and needle not in hay:
                continue
            by_cat.setdefault(command.category, []).append(command)
        if not by_cat:
            row = Gtk.ListBoxRow(selectable=False, activatable=False)
            row.set_child(ui.label("No command matches the filter", "mt-dim"))
            self.cmd_list.append(row)
            return
        for category in sorted(by_cat):
            head = Gtk.ListBoxRow(selectable=False, activatable=False)
            head.set_child(ui.kicker(category))
            self.cmd_list.append(head)
            for command in by_cat[category]:
                row = Gtk.ListBoxRow()
                line = ui.hbox(10, css="kb-cmd-row")
                text = ui.vbox(0)
                text.append(ui.label(command.title, "kb-row-title"))
                if command.description:
                    text.append(ui.label(command.description, "mt-caption mt-dim", ellipsize=True))
                text.set_hexpand(True)
                line.append(text)
                severity = self.conflicts.get(command.id)
                if severity:
                    line.append(ui.badge("Conflict" if severity == "error" else "Warning",
                                         "error" if severity == "error" else "warning"))
                if self.reg.is_custom(command.id):
                    line.append(ui.badge("Custom", "accent"))
                label = self.reg.label(command.id)
                line.append(ui.shortcut(label) if label != "Unbound" else ui.label("Unbound", "mt-dim"))
                if command.scope == SCOPE_OBSERVE:
                    line.append(ui.badge("Game", "plain", tooltip="The game's own key; observed, never grabbed"))
                row.set_child(line)
                row.command_id = command.id
                self.cmd_list.append(row)
                self.cmd_rows[command.id] = row
        if self.selected_id in self.cmd_rows:
            self.cmd_list.select_row(self.cmd_rows[self.selected_id])

    def _fill_detail(self):
        from core import ui
        from core.commands import SCOPE_OBSERVE
        ui.clear(self.detail)
        try:
            command = self.reg.get(self.selected_id) if self.selected_id else None
        except KeyError:
            command = None
        if command is None:
            self.detail.append(ui.label("Pick a key or a command.", "mt-muted"))
            self.detail.append(ui.caption("Keys show the command bound on the selected modifier layer."))
            return
        self.detail.append(ui.label(command.title, "mt-h3"))
        if command.description:
            self.detail.append(ui.label(command.description, "mt-muted", wrap=True))
        grid = ui.KeyValueGrid()
        grid.add("Shortcut", self.reg.label(command.id))
        from core.commands import format_accelerator
        grid.add("Default", format_accelerator(command.suggested))
        grid.add("Works", {"global": "Over the game", "app": "Inside OpenExile windows",
                           "observe": "Game shortcut (observed)"}.get(command.scope, command.scope))
        if command.destination:
            grid.add("Opens", command.destination)
        if self.hotkeys is not None:
            try:
                status = self.hotkeys.status().get(command.id)
                if status is not None:
                    grid.add("Backend", f"{status.backend or '—'} · {status.state.value.replace('-', ' ')}")
                    if status.detail:
                        grid.add("Detail", status.detail)
            except Exception:
                pass
        self.detail.append(grid)
        for conflict in self.reg.conflicts_for(self.reg.binding(command.id), exclude=command.id):
            self.detail.append(ui.inline_notice(conflict.detail,
                                                "error" if conflict.severity == "error" else "warning",
                                                dismissible=False))
        row = ui.hbox(8)
        editable = command.scope != SCOPE_OBSERVE
        rebind = ui.button("Rebind…", lambda: capture_binding(self.page, self.reg, command.id, self.hotkeys,
                                                               self.refresh), kind="primary")
        rebind.set_sensitive(editable)
        reset = ui.button("Default", lambda: (self.reg.reset(command.id), self.refresh()), small=True)
        reset.set_sensitive(editable and self.reg.is_custom(command.id))
        clear = ui.button("Clear", lambda: (self.reg.clear_binding(command.id), self.refresh()), small=True)
        clear.set_sensitive(editable and self.reg.binding(command.id) is not None)
        for b in (rebind, reset, clear):
            row.append(b)
        self.detail.append(row)
        if not editable:
            self.detail.append(ui.caption("This is the game's own key; OpenExile only reacts to it."))

    def _fill_mouse(self):
        from core import ui
        ui.clear(self.mouse_list)
        for control, chord, action, active in mouse_bindings({}):
            line = ui.hbox(8)
            line.append(ui.label(chord, "mt-gold" if active else "mt-dim"))
            line.append(ui.spacer())
            line.append(ui.label(action, "mt-caption" if active else "mt-caption mt-dim", wrap=True,
                                 xalign=1.0, max_chars=34))
            self.mouse_list.append(line)
        self.mouse_list.append(ui.button("Stash base-name search", lambda: self.ctx.open_tool("Scroll Click"),
                                         kind="link"))
        self.mouse_area.queue_draw()
        return False

    # -- events ----------------------------------------------------------------------------------------
    def _set_layer(self, layer):
        self.layer = layer
        self._paint_keys()

    def _select(self, command_id: Optional[str], jump: bool = False):
        self.selected_id = command_id
        if jump and command_id:
            accel = self.reg.binding(command_id)
            if accel is not None:
                layer = layer_name(key_position(accel)[1])
                if layer != self.layer:
                    self.layers.set_value(layer)
        if command_id in self.cmd_rows and self.cmd_list.get_selected_row() is not self.cmd_rows[command_id]:
            self.cmd_list.select_row(self.cmd_rows[command_id])
        self._paint_keys()
        self._fill_detail()

    def _row_selected(self, _list, row):
        command_id = getattr(row, "command_id", None) if row is not None else None
        if command_id and command_id != self.selected_id:
            self._select(command_id, jump=True)

    def _key_clicked(self, key_id: str):
        commands = self.mapping.get((self.layer, key_id), [])
        if commands:
            current = [c.id for c in commands]
            nxt = current[(current.index(self.selected_id) + 1) % len(current)] if self.selected_id in current \
                else current[0]
            self._select(nxt)
        else:
            from core import ui
            ui.toast(self.page, f"{LAYER_LABELS[self.layer]} · {key_id}: free. Pick a command and Rebind to use it.",
                     "info")

    def _key_pressed(self, _c, keyval, _code, state):
        from gi.repository import Gdk, GLib
        name = Gdk.keyval_name(Gdk.keyval_to_lower(keyval)) or ""
        name = ALIASES.get(name, SHIFTED.get(name, name))
        widget = self.key_widgets.get(name)
        if widget:
            widget[0].add_css_class("kb-pressed")
        return False

    def _key_released(self, _c, keyval, _code, state):
        from gi.repository import Gdk
        name = Gdk.keyval_name(Gdk.keyval_to_lower(keyval)) or ""
        name = ALIASES.get(name, SHIFTED.get(name, name))
        widget = self.key_widgets.get(name)
        if widget:
            widget[0].remove_css_class("kb-pressed")

    def _mouse_click(self, gesture, _n, x, y):
        button = gesture.get_current_button()
        self._flash_mouse({1: "left", 2: "middle", 3: "right", 8: "back", 9: "forward"}.get(button, "left"))

    def _flash_mouse(self, part: str):
        from gi.repository import GLib
        self.mouse_pressed = part
        self.mouse_area.queue_draw()

        def clear():
            self.mouse_pressed = None
            self.mouse_area.queue_draw()
            return False
        GLib.timeout_add(350, clear)

    def _draw_mouse(self, _area, cr, width, height):
        from core import ui
        import math
        active = {c for c, _ch, _a, on in mouse_bindings({}) if on}
        w, h = min(width - 8, 80), min(height - 8, 136)
        x0, y0 = (width - w) / 2, (height - h) / 2
        r = w / 2

        def body():
            cr.new_path()
            cr.arc(x0 + r, y0 + r, r, math.pi, 0)
            cr.line_to(x0 + w, y0 + h - r)
            cr.arc(x0 + r, y0 + h - r, r, 0, math.pi)
            cr.close_path()
        body()
        cr.set_source_rgba(*ui.rgba("surface_2"))
        cr.fill_preserve()
        cr.set_source_rgba(*ui.rgba("border_strong"))
        cr.set_line_width(1.5)
        cr.stroke()
        split = y0 + h * .42

        def fill_part(name):
            if self.mouse_pressed == name:
                cr.set_source_rgba(*ui.rgba("green", .55))
            elif name in active:
                cr.set_source_rgba(*ui.rgba("gold", .35))
            else:
                cr.set_source_rgba(*ui.rgba("surface_3", .9))
        # left / right buttons
        for name, sx in (("left", x0), ("right", x0 + r)):
            cr.new_path()
            if name == "left":
                cr.arc(x0 + r, y0 + r, r - 3, math.pi, 1.5 * math.pi)
                cr.line_to(x0 + r - 2, split)
                cr.line_to(x0 + 3, split)
            else:
                cr.arc(x0 + r, y0 + r, r - 3, 1.5 * math.pi, 2 * math.pi)
                cr.line_to(x0 + w - 3, split)
                cr.line_to(x0 + r + 2, split)
            cr.close_path()
            fill_part(name)
            cr.fill()
        # wheel
        cr.new_path()
        ww, wh = 14, 36
        cr.rectangle(x0 + r - ww / 2, y0 + 22, ww, wh)
        fill_part("wheel")
        cr.fill()
        cr.set_source_rgba(*ui.rgba("ivory", .8))
        cr.set_font_size(11)
        for text, tx, ty in (("L", x0 + r / 2 - 4, y0 + r), ("R", x0 + r * 1.5 - 4, y0 + r),
                             ("⇕", x0 + r - 5, y0 + 22 + wh + 14)):
            cr.move_to(tx, ty)
            cr.show_text(text)

    # -- actions ---------------------------------------------------------------------------------------
    def _reset_all(self):
        from core import ui
        ui.confirm(self.page, "Reset every shortcut?", "All commands go back to their default keys.",
                   lambda: (self.reg.reset_all(), self.refresh()), confirm_label="Reset all", destructive=True)

    def _pin(self):
        from core import ui
        from core.overlay import Placement
        from tools.notes import _overlays
        manager = _overlays(self.ctx)
        name = "keyboard-cheatsheet"
        if name in manager:
            manager.remove(name)
        box = ui.vbox(4, css="notes-overlay")
        head = ui.hbox(6)
        handle = ui.label(f"Shortcuts · {LAYER_LABELS[self.layer]}", "notes-handle", hexpand=True)
        close = ui.icon_button("window-close-symbolic", lambda: manager.remove(name), "Close", small=True)
        head.append(handle)
        head.append(close)
        box.append(head)
        rows = [(cmds, key) for (layer, key), cmds in self.mapping.items() if layer == self.layer]
        if not rows:
            box.append(ui.label("Nothing bound on this layer", "mt-dim"))
        for cmds, key in sorted(rows, key=lambda r: r[1]):
            line = ui.hbox(8)
            line.append(ui.shortcut(self.reg.label(cmds[0].id)))
            line.append(ui.label(" / ".join(c.title for c in cmds), "mt-caption"))
            box.append(line)
        try:
            panel = manager.create(name, box, default=Placement("top-left", dx=24, dy=80), click_through=True)
        except Exception as exc:
            ui.toast(self.page, f"Overlay unavailable: {exc}", "error")
            return
        panel.add_interactive_widget(close)
        panel.add_interactive_widget(handle)
        panel.attach_drag_handle(handle)
        panel.show()
