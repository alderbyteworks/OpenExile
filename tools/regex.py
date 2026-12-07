"""Regex system (RGX-01..03, AUX-05): five builders, the preset library and the quick-copy overlay.

Destinations
    Regex          preset library: profiles x numbered slots, copy / open / history / clear
    Campaign, Vendor, Waystone, Tablet, Relic
                   builders: pick wanted / unwanted modifiers, filters and thresholds; the optimiser in
                   core/regex.py emits the shortest game-dialect expression; live length meter
    Regex Overlay  compact quick-copy page (click a row or Shift+1..0), can pop out over the game

All compiling, parsing and storage lives in core/regex.py (tested in tests/test_regex.py); this module
only wires widgets.
"""
from __future__ import annotations

import textwrap
import time
from typing import Any, Callable, Optional

from gi.repository import Gdk, GLib, Gtk, Pango

from core import regex as rx
from core import ui

KEYS = ("Regex", "Campaign", "Vendor", "Waystone", "Tablet", "Relic", "Regex Overlay")
DESTINATIONS = {"Regex Overlay": ("Regex overlay", "Regex", "book", "Quick-copy saved expressions")}

BUILDER_ICONS = {"Campaign": "map", "Vendor": "balance", "Waystone": "crystal", "Tablet": "tablet", "Relic": "gem"}


# ==================================================================================================
# Shared state per application context
# ==================================================================================================
class Shared:
    """One per Context: the preset store, preferences, and the bridge between pages."""

    def __init__(self, ctx):
        from core import storage
        import regex_presets
        self.ctx = ctx
        self.store = rx.PresetStore(ctx.db, starters=regex_presets.STARTERS,
                                    legacy_slot_names=regex_presets.LEGACY_SLOT_NAMES)
        self.prefs = storage.get_settings().namespace("regex", {"active_profile": "Campaign",
                                                                "overlay_profile": ""})
        self.builders: dict[str, "BuilderPage"] = {}
        self.pending_open: dict[str, int] = {}
        self.pending_target: dict[str, tuple[str, int]] = {}
        self.backfill_running = False
        self.backfill_error: Optional[str] = None

    # ---- navigation between pages ------------------------------------------------------------
    def open_preset(self, preset: rx.Preset) -> None:
        page = self.builders.get(preset.builder)
        if page is not None:
            page.request_preset(preset.id)
        else:
            self.pending_open[preset.builder] = preset.id
        self.ctx.open_tool(preset.builder)

    def open_builder_for_slot(self, builder: str, profile: str, slot: int) -> None:
        page = self.builders.get(builder)
        if page is not None:
            page.target_slot(profile, slot)
        else:
            self.pending_target[builder] = (profile, slot)
        self.ctx.open_tool(builder)

    @property
    def active_profile(self) -> str:
        profiles = self.store.profiles()
        name = self.prefs.get_str("active_profile")
        return name if name in profiles else (profiles[0] if profiles else "Campaign")

    # ---- starter expressions are compiled off the GTK thread ---------------------------------
    def backfill(self) -> None:
        pending = self.store.pending_expressions()
        if not pending or self.backfill_running:
            return
        self.backfill_running = True
        jobs = [(p.id, p.model) for p in pending]

        def work():
            out = []
            for preset_id, model in jobs:
                try:
                    m = rx.BuilderModel.from_dict(model)
                    out.append((preset_id, rx.compile_model(m, rx.load_catalog(m.builder)).expression, None))
                except Exception as exc:               # damaged data: leave empty, say why
                    out.append((preset_id, "", str(exc)))
            return out

        def done(results):
            self.backfill_running = False
            errors = [e for _, _, e in results if e]
            self.backfill_error = errors[0] if errors else None
            self.store.set_expressions([(pid, expression) for pid, expression, _ in results if expression])

        def failed(exc):
            self.backfill_running = False
            self.backfill_error = str(exc)
            self.store._changed()

        ui.run_async(work, done, failed)


_SHARED: dict[int, Shared] = {}


def shared(ctx) -> Shared:
    key = id(ctx)
    if key not in _SHARED:
        _SHARED[key] = Shared(ctx)
    return _SHARED[key]


def copy_expression(widget: Gtk.Widget, ctx, text: str) -> bool:
    """Clipboard of this display + the game session display (as the legacy builder did)."""
    ok = ui.copy_text(widget, text)
    app = getattr(ctx, "app", None)
    if app is not None and getattr(app, "game_session", False) and getattr(app, "game_target", None):
        try:
            if not getattr(app, "game_display", None):
                app.game_display = Gdk.Display.open(app.game_target)
            if not app.game_display:
                return False
            app.game_display.get_clipboard().set(text)
            return True
        except Exception:
            return False
    return ok


def slot_feedback(preset):
    return f"{preset.profile} · Slot {preset.slot} · {preset.name} copied · Ctrl+V to paste"


def coalesced(fn: Callable[[], Any]) -> Callable[[], None]:
    """Run ``fn`` once on the next idle, however often the store notifies before then."""
    pending = {"id": 0}

    def run():
        pending["id"] = 0
        fn()
        return False

    def schedule():
        if not pending["id"]:
            pending["id"] = GLib.idle_add(run)
    return schedule


def short_source(label: str) -> str:
    """"Bundled game data 0.5.5.10, fetched 2026-11-29 (1 day old)" -> "Bundled 0.5.5.10 · 1 day old"."""
    import re
    patch = re.search(r"\d+\.\d+\.\d+(?:\.\d+)?", label)
    age = re.search(r"\(([^)]*)\)", label)
    if not patch:
        return label[:40]
    return f"Bundled {patch.group(0)}" + (f" · {age.group(1)}" if age else "")


def ask_text(anchor: Gtk.Widget, title: str, initial: str, on_ok: Callable[[str], Optional[str]],
             ok_label: str = "Save") -> Gtk.Popover:
    """Small popover with one entry.  ``on_ok(text)`` returns an error message or None to close."""
    pop = Gtk.Popover()
    pop.set_parent(anchor)
    box = ui.vbox(8, margin=12)
    box.append(ui.label(title, "mt-h3"))
    entry = Gtk.Entry(text=initial)
    entry.set_size_request(240, -1)
    error = ui.caption("")
    error.add_css_class("mt-down")
    error.set_visible(False)

    def submit(*_):
        message = on_ok(entry.get_text())
        if message:
            error.set_text(message)
            error.set_visible(True)
            entry.add_css_class("error")
        else:
            pop.popdown()

    entry.connect("activate", submit)
    box.append(entry)
    box.append(error)
    box.append(ui.toolbar(end=[ui.button("Cancel", pop.popdown, kind="flat"),
                               ui.button(ok_label, submit, kind="primary")]))
    pop.set_child(box)
    pop.connect("closed", lambda *_: GLib.idle_add(pop.unparent))
    pop.popup()
    entry.grab_focus()
    return pop


def build(ctx, key):
    try:
        state = shared(ctx)
    except Exception as exc:                     # database trouble: a page that says so
        import traceback
        traceback.print_exc()
        page = ui.Page(subtitle="Regex presets")
        page.add(ui.error_view("Preset storage could not be opened", str(exc)))
        return page
    if key == "Regex":
        return LibraryPage(state)
    if key == "Regex Overlay":
        return OverlayPage(state)
    return BuilderPage(state, key)


# ==================================================================================================
# Builder page
# ==================================================================================================
class ValueEntry(Gtk.Entry):
    """Narrow numeric entry ("min" placeholder); a SpinButton's +/- buttons take half the row."""

    def __init__(self, high: int, tooltip: str):
        super().__init__(placeholder_text="min", width_chars=3, max_width_chars=4, xalign=1.0)
        self.high = high
        self.set_input_purpose(Gtk.InputPurpose.DIGITS)
        self.set_tooltip_text(tooltip)
        self.set_valign(Gtk.Align.CENTER)
        self.add_css_class("small")

    def get_value_as_int(self) -> int:
        digits = "".join(c for c in self.get_text() if c.isdigit())
        value = int(digits) if digits else 0
        return min(value, self.high)

    def set_value(self, value: int) -> None:
        self.set_text(str(int(value)) if value else "")


class ModRow(Gtk.ListBoxRow):
    def __init__(self, option: rx.Option, on_change: Callable[["ModRow"], None]):
        super().__init__()
        self.option = option
        self.set_activatable(False)
        self.on_change = on_change
        self.quiet = False
        box = ui.hbox(8)
        ui.set_margins(box, 3, 6)
        text = ui.vbox(0)
        # wrapped in Python, not by Pango: Pango-wrapped labels make GTK measure ~100 rows
        # height-for-width on every layout (seconds on the first frame)
        title = ui.label(textwrap.fill(option.label, 25, break_long_words=False))
        title.set_hexpand(True)
        text.append(title)
        text.set_hexpand(True)
        box.append(text)
        self.set_tooltip_text(option.label + ("\n" + option.detail if option.detail else ""))
        self.spin: Optional[ValueEntry] = None
        if option.has_value:
            high = max(10, (option.cap or 100) * 3)
            self.spin = ValueEntry(high, "Minimum value of the first number (empty = any)."
                                   + (f" Highest roll: {option.cap}." if option.cap else ""))
            self.spin.connect("changed", self._spin)
            box.append(self.spin)
        self.want = Gtk.ToggleButton(icon_name="object-select-symbolic", tooltip_text="Want: item must have this")
        self.avoid = Gtk.ToggleButton(icon_name="action-unavailable-symbolic", tooltip_text="Avoid: hide items with this")
        for button, kind in ((self.want, "want"), (self.avoid, "avoid")):
            button.add_css_class("small")
            button.set_valign(Gtk.Align.CENTER)
            button.connect("toggled", self._toggled, kind)
            box.append(button)
        self.set_child(box)
        self.search_text = (option.label + " " + option.affix + " " + option.detail).casefold()

    def _toggled(self, button, kind):
        if self.quiet:
            return
        if button.get_active():
            other = self.avoid if kind == "want" else self.want
            self.quiet = True
            other.set_active(False)
            self.quiet = False
        self.on_change(self)

    def _spin(self, *_):
        if self.quiet:
            return
        if self.spin.get_value_as_int() > 0 and not self.want.get_active():
            self.quiet = True
            self.want.set_active(True)
            self.avoid.set_active(False)
            self.quiet = False
        self.on_change(self)

    @property
    def state(self) -> str:
        return "want" if self.want.get_active() else "avoid" if self.avoid.get_active() else ""

    def set_state(self, state: str, value: int = 0) -> None:
        self.quiet = True
        self.want.set_active(state == "want")
        self.avoid.set_active(state == "avoid")
        if self.spin is not None:
            self.spin.set_value(value)
        self.quiet = False


class BuilderPage(ui.Page):
    def __init__(self, state: Shared, builder: str):
        self.state = state
        self.builder = builder
        self.catalog: Optional[rx.Catalog] = None
        self.model = rx.BuilderModel(builder)
        self.result: Optional[rx.CompileResult] = None
        self.editing: Optional[rx.Preset] = None
        self.syncing = False
        self.token = ui.Token()
        self.load_token = ui.Token()
        self.compile_later = ui.Debouncer(120, self.compile)
        nav = []
        for name in rx.BUILDERS:
            button = ui.button(name, (lambda n=name: state.ctx.open_tool(n)), kind="primary" if name == builder else "flat",
                               small=True)
            button.set_sensitive(name != builder)
            nav.append(button)
        self.data_badge = ui.badge("Game data", "neutral")
        super().__init__(subtitle="", toolbar=ui.Toolbar(*nav, end=[self.data_badge,
                         ui.button("Presets", lambda: state.ctx.open_tool("Regex"), kind="flat", small=True,
                                   icon_name="view-list-symbolic")]))
        self.states = self.add(ui.StateStack())
        self.states.set_vexpand(True)
        state.builders[builder] = self
        self.unsubscribe = state.store.subscribe(self.store_changed)
        self.load()

    # ---- loading -----------------------------------------------------------------------------
    def load(self) -> None:
        self.states.show_loading(f"Loading {self.builder} modifiers…", "Reading bundled game data")
        ui.run_async(lambda: rx.load_catalog(self.builder), self.loaded, self.failed, token=self.load_token.renew())

    def failed(self, exc) -> None:
        self.states.show_error("Builder data could not be loaded", str(exc), on_retry=self.load,
                               detail="Game data damaged? Reinstall or run dev/fetch_gamedata.py.")

    def loaded(self, catalog: rx.Catalog) -> None:
        self.catalog = catalog
        self.set_subtitle(catalog.subtitle)
        self.data_badge.set_text(short_source(catalog.source))
        self.data_badge.set_tooltip_text(catalog.source + ". Modifier wording and roll ranges come from this bundled "
                                         "snapshot (not live).")
        self.model = rx.BuilderModel(self.builder, mode=catalog.defaults.get("mode", "any"))
        self.states.set_content(self.build_content())
        self.states.show_content()
        pending = self.state.pending_open.pop(self.builder, None)
        target = self.state.pending_target.pop(self.builder, None)
        if pending is not None:
            self.request_preset(pending)
        elif target is not None:
            self.target_slot(*target)
        self.compile()

    # ---- layout ------------------------------------------------------------------------------
    def build_content(self) -> Gtk.Widget:
        cat = self.catalog
        columns = ui.hbox(12)
        columns.set_vexpand(True)

        # left: filters & rules
        left = ui.vbox(14)
        left.append(ui.kicker("Filters & rules"))
        left.append(ui.label("Condition", "mt-strong"))
        self.mode_control = ui.SegmentedControl([("any", "Any · OR"), ("all", "All · AND")],
                                                0 if self.model.mode == "any" else 1, self.mode_changed)
        left.append(self.mode_control)
        left.append(ui.caption("Applies to wanted modifiers. Filters below always narrow the search (AND).", wrap=True))
        self.filter_checks: dict[tuple[str, str], Gtk.CheckButton] = {}
        for group in cat.filters:
            left.append(ui.label(group.title, "mt-strong"))
            grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2,
                               min_children_per_line=1, homogeneous=True, column_spacing=6, row_spacing=0)
            for option in group.options:
                check = Gtk.CheckButton(label=option.label)
                check.set_tooltip_text(("Excludes: " if option.negate else "Matches: ") + " / ".join(option.texts))
                check.connect("toggled", self.filter_toggled, group.id, option.id)
                self.filter_checks[(group.id, option.id)] = check
                grid.append(check)
            left.append(grid)
        self.number_widgets: dict[str, Any] = {}
        if cat.numbers:
            left.append(ui.label("Thresholds", "mt-strong"))
            for spec in cat.numbers:
                if spec.kind == "range":
                    lo = Gtk.SpinButton.new_with_range(spec.low, spec.high, 1)
                    hi = Gtk.SpinButton.new_with_range(spec.low, spec.high, 1)
                    lo.set_value(spec.low)
                    hi.set_value(spec.high)
                    for caption, spin in ((f"{spec.label} from", lo), ("to", hi)):
                        spin.set_width_chars(2)
                        spin.connect("value-changed", self.number_changed)
                        row = ui.hbox(6)
                        row.append(ui.label(caption, hexpand=True, wrap=True))
                        row.append(spin)
                        left.append(row)
                    self.number_widgets[spec.id] = (lo, hi)
                else:
                    spin = Gtk.SpinButton.new_with_range(spec.low, spec.high, 1)
                    spin.set_width_chars(4)
                    spin.connect("value-changed", self.number_changed)
                    row = ui.hbox(6)
                    label = ui.label(spec.label, hexpand=True, wrap=True)
                    row.append(label)
                    row.append(spin)
                    row.set_tooltip_text((spec.hint + ". " if spec.hint else "") + "0 = off. Matches: " + spec.template)
                    self.number_widgets[spec.id] = spin
                    left.append(row)
        left.append(ui.label("Value matching", "mt-strong"))
        self.round_switch = self.switch(left, "Round down to nearest 10", "Shorter number patterns: 37 matches 30 and up")
        self.ranges_switch = self.switch(left, "Values shown with ranges",
                                         "Match rolled values written as 2(1-3), as advanced item text shows them")
        self.ranges_switch.set_active(bool(cat.defaults.get("ranges_shown")))
        left.append(ui.label("Custom terms", "mt-strong"))
        self.custom_view = self.text_area(left, "One raw term per line, added as is (e.g. \"!corr\")")
        phrases = Gtk.Expander(label="Exact phrases")
        inner = ui.vbox(6)
        self.phrase_in = self.text_area(inner, "Wanted phrases, one per line (escaped)")
        self.phrase_out = self.text_area(inner, "Unwanted phrases, one per line (escaped)")
        phrases.set_child(inner)
        self.phrases_expander = phrases
        left.append(phrases)
        left_card = ui.Card(ui.scrolled(left, min_height=200), kind="", css="mt-regex-filters")
        left_card.set_size_request(260, -1)
        left_card.set_hexpand(False)
        columns.append(left_card)

        # middle: modifier list
        middle = ui.vbox(8)
        head = ui.hbox(8)
        head.append(ui.kicker("Modifiers"))
        head.append(ui.spacer())
        self.view_control = ui.SegmentedControl([("all", "All"), ("selected", "Selected")], 0,
                                                lambda _v: self.refilter())
        head.append(self.view_control)
        middle.append(head)
        self.search = ui.search_entry("Search modifiers", self.search_changed, width=160)
        self.search.set_hexpand(True)
        middle.append(self.search)
        self.count_label = ui.caption("")
        middle.append(self.count_label)
        self.mod_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.mod_list.add_css_class("mt-list")
        self.rows: dict[str, ModRow] = {}
        self.headers: list[tuple[Gtk.ListBoxRow, list[ModRow]]] = []
        for title, options in cat.groups:
            header = Gtk.ListBoxRow(selectable=False, activatable=False)
            header_label = ui.label(title, "mt-h3")
            ui.set_margins(header_label, 10, 6, 2, 6)
            header.set_child(header_label)
            self.mod_list.append(header)
            members = []
            for option in options:
                row = ModRow(option, self.row_changed)
                self.rows[option.id] = row
                members.append(row)
                self.mod_list.append(row)
            self.headers.append((header, members))
        self.visible_rows: set = set(self.rows)
        self.mod_list.set_filter_func(self.filter_row)
        self.mod_states = ui.StateStack(ui.scrolled(self.mod_list))
        self.mod_states.set_vexpand(True)
        middle.append(self.mod_states)
        if cat.warnings:
            middle.append(ui.inline_notice(f"{len(cat.warnings)} catalog option(s) skipped: " + "; ".join(cat.warnings),
                                           "warning"))
        mid_card = ui.Card(middle)
        mid_card.set_hexpand(True)
        columns.append(mid_card)

        # right: generated regex, meter, save, copy
        right = ui.vbox(10)
        right.append(ui.kicker("Generated regex"))
        self.summary = ui.caption("", wrap=True)
        right.append(self.summary)
        self.expression = ui.label("", "mt-mono", selectable=True, wrap=True)
        self.expression.set_wrap_mode(Pango.WrapMode.CHAR)
        self.expression.set_valign(Gtk.Align.START)
        self.expr_states = ui.StateStack(self.expression)
        self.expr_states.show_empty("Nothing selected", "Pick wanted or unwanted modifiers, filters or thresholds.",
                                    icon_name="edit-find-symbolic")
        well = ui.well(self.expr_states)
        well.set_size_request(-1, 110)
        right.append(well)
        meter_row = ui.hbox(8)
        self.meter = Gtk.ProgressBar()
        self.meter.set_hexpand(True)
        self.meter.set_valign(Gtk.Align.CENTER)
        meter_row.append(self.meter)
        self.meter_label = ui.label("0 / 250", "mt-numeric")
        meter_row.append(self.meter_label)
        right.append(meter_row)
        actions = ui.hbox(8)
        self.copy_button = ui.button("Copy", self.copy, kind="primary", icon_name="edit-copy-symbolic")
        self.copy_button.set_hexpand(True)
        actions.append(self.copy_button)
        reset = ui.button("Reset", self.reset, icon_name="edit-clear-symbolic")
        reset.set_hexpand(True)
        actions.append(reset)
        right.append(actions)
        self.limit_note = ui.caption(rx.dialect().get("field_limit_note", ""), wrap=True)
        self.limit_note.set_visible(False)
        right.append(self.limit_note)
        self.notices = ui.vbox(6)
        right.append(self.notices)
        self.terms_box = ui.vbox(4)
        terms = Gtk.Expander(label="How it matches")
        terms.set_child(self.terms_box)
        right.append(terms)
        tester = Gtk.Expander(label="Test against an item")
        test_box = ui.vbox(6)
        self.test_view = self.text_area(test_box, "Paste copied item text (Ctrl+C in game)", rows=4)
        self.test_result = ui.label("", wrap=True)
        test_box.append(self.test_result)
        tester.set_child(test_box)
        right.append(tester)

        right.append(ui.separator())
        right.append(ui.kicker("Save to preset"))
        self.editing_label = ui.caption("New search — not saved yet", wrap=True)
        right.append(self.editing_label)
        profile_row = ui.hbox(6)
        self.profile_menu = ui.dropdown(self.state.store.profiles() or ["Campaign"], self.state.active_profile,
                                        lambda _v: self.refresh_slots())
        self.profile_menu.set_hexpand(True)
        profile_row.append(self.profile_menu)
        self.slot_menu = ui.dropdown([(1, "#1")], 1, None, width=110)
        profile_row.append(self.slot_menu)
        new_profile = ui.icon_button("list-add-symbolic", None, "New profile")
        new_profile.connect("clicked", lambda b: ask_text(b, "New profile", "", self.create_profile, "Create"))
        profile_row.append(new_profile)
        right.append(profile_row)
        self.name_entry = Gtk.Entry(placeholder_text="Preset name (e.g. Act II boots)")
        self.name_entry.connect("changed", lambda *_: self.update_actions())
        right.append(self.name_entry)
        if self.builder == "Vendor":
            def pick_act(act):
                if act:
                    self.editing = None
                    self.update_editing_label()
                    if act == 4 and not self.model.include and not self.model.exclude:
                        starter = self.model.copy()
                        starter.include = [k for k in ("movement_speed", "minion_skills", "cast_speed")
                                           if k in self.catalog.options]
                        self.apply_model(starter)
                    self.slot_menu.set_value(act)
                    self.name_entry.set_text(f"Act {act} vendor")
            right.append(ui.form_row("Campaign act", ui.dropdown(
                [(0, "Choose act")] + [(n, f"Act {n} · slot {n}") for n in range(1, 5)], 0, pick_act)))
        self.save_button = ui.button("Save regex to selected preset slot", self.save, icon_name="document-save-symbolic")
        right.append(self.save_button)
        right_card = ui.Card(ui.scrolled(right))
        right_card.set_size_request(290, -1)
        right_card.set_hexpand(False)
        columns.append(right_card)
        self.refresh_slots()
        self.update_counts()
        return columns

    def switch(self, parent, title, hint) -> Gtk.Switch:
        row = ui.hbox(8)
        text = ui.vbox(0)
        text.append(ui.label(title))
        text.append(ui.caption(hint, wrap=True))
        text.set_hexpand(True)
        row.append(text)
        sw = Gtk.Switch(valign=Gtk.Align.CENTER)
        sw.connect("notify::active", lambda *_: self.options_changed())
        row.append(sw)
        parent.append(row)
        return sw

    def text_area(self, parent, placeholder, rows=2) -> Gtk.TextView:
        view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True, top_margin=4, bottom_margin=4,
                            left_margin=6, right_margin=6)
        view.set_tooltip_text(placeholder)
        frame = ui.scrolled(view, min_height=22 * rows + 10, css="mt-textframe")
        parent.append(ui.caption(placeholder, wrap=True))
        parent.append(frame)
        view.get_buffer().connect("changed", lambda *_: self.text_changed(view))
        return view

    # ---- model <-> widgets -------------------------------------------------------------------
    @staticmethod
    def lines(view: Gtk.TextView) -> list[str]:
        buf = view.get_buffer()
        return [x.strip() for x in buf.get_text(*buf.get_bounds(), True).splitlines() if x.strip()]

    @staticmethod
    def set_lines(view: Gtk.TextView, lines: list[str]) -> None:
        view.get_buffer().set_text("\n".join(lines))

    def mode_changed(self, value) -> None:
        if not self.syncing:
            self.model.mode = value
            self.changed()

    def filter_toggled(self, check, group_id, option_id) -> None:
        if self.syncing:
            return
        chosen = self.model.filters.setdefault(group_id, [])
        if check.get_active() and option_id not in chosen:
            chosen.append(option_id)
        elif not check.get_active() and option_id in chosen:
            chosen.remove(option_id)
        self.changed()

    def number_changed(self, *_):
        if self.syncing:
            return
        for spec in self.catalog.numbers:
            widget = self.number_widgets[spec.id]
            if spec.kind == "range":
                lo, hi = widget[0].get_value_as_int(), widget[1].get_value_as_int()
                self.model.numbers[spec.id] = [lo, hi] if (lo, hi) != (spec.low, spec.high) else None
            else:
                value = widget.get_value_as_int()
                self.model.numbers[spec.id] = value if value > spec.low else None
        self.model.numbers = {k: v for k, v in self.model.numbers.items() if v}
        self.changed()

    def options_changed(self):
        if self.syncing:
            return
        self.model.round10 = self.round_switch.get_active()
        shown = self.ranges_switch.get_active()
        self.model.ranges_shown = None if shown == bool(self.catalog.defaults.get("ranges_shown")) else shown
        self.changed()

    def text_changed(self, view):
        if self.syncing or view is self.test_view:
            if view is self.test_view:
                self.run_test()
            return
        self.model.custom = self.lines(self.custom_view)
        self.model.literal_include = self.lines(self.phrase_in)
        self.model.literal_exclude = self.lines(self.phrase_out)
        self.changed()

    def row_changed(self, row: ModRow) -> None:
        oid = row.option.id
        for bucket in (self.model.include, self.model.exclude):
            if oid in bucket:
                bucket.remove(oid)
        if row.state == "want":
            self.model.include.append(oid)
        elif row.state == "avoid":
            self.model.exclude.append(oid)
        value = row.spin.get_value_as_int() if row.spin is not None else 0
        if value > 0 and row.state == "want":
            self.model.values[oid] = value
        else:
            self.model.values.pop(oid, None)
        self.update_counts()
        if self.view_control.value == "selected":
            self.refilter()
        self.changed()

    def apply_model(self, model: rx.BuilderModel) -> None:
        """Push a model into every widget without triggering recompiles, then compile once."""
        self.syncing = True
        try:
            self.model = model.copy()
            self.mode_control.set_value(model.mode)
            for (gid, oid), check in self.filter_checks.items():
                check.set_active(oid in model.filters.get(gid, []))
            for spec in self.catalog.numbers:
                widget = self.number_widgets[spec.id]
                value = model.numbers.get(spec.id)
                if spec.kind == "range":
                    lo, hi = value if isinstance(value, (list, tuple)) and len(value) == 2 else (spec.low, spec.high)
                    widget[0].set_value(lo)
                    widget[1].set_value(hi)
                else:
                    widget.set_value(value or spec.low)
            for oid, row in self.rows.items():
                state = "want" if oid in model.include else "avoid" if oid in model.exclude else ""
                row.set_state(state, model.values.get(oid, 0))
            self.round_switch.set_active(model.round10)
            default_rs = bool(self.catalog.defaults.get("ranges_shown"))
            self.ranges_switch.set_active(default_rs if model.ranges_shown is None else model.ranges_shown)
            self.set_lines(self.custom_view, model.custom)
            self.set_lines(self.phrase_in, model.literal_include)
            self.set_lines(self.phrase_out, model.literal_exclude)
            self.phrases_expander.set_expanded(bool(model.literal_include or model.literal_exclude))
        finally:
            self.syncing = False
        self.update_counts()
        self.refilter()
        self.compile()

    # ---- list filtering ----------------------------------------------------------------------
    def search_changed(self, text: str) -> None:
        self.refilter()

    def refilter(self) -> None:
        if not hasattr(self, "rows"):
            return
        needle = self.search.get_text().casefold().strip()
        selected_only = self.view_control.value == "selected"
        words = needle.split()
        self.visible_rows = {oid for oid, row in self.rows.items()
                             if all(w in row.search_text for w in words) and (not selected_only or row.state)}
        self.mod_list.invalidate_filter()
        if not self.visible_rows:
            if selected_only and not needle:
                self.mod_states.show_empty("No modifiers selected", "Switch to All and mark modifiers Want or Avoid.")
            else:
                self.mod_states.show_empty("No modifier matches", f"Nothing contains “{needle}”.")
        else:
            self.mod_states.show_content()

    def filter_row(self, row) -> bool:
        if isinstance(row, ModRow):
            return row.option.id in self.visible_rows
        for header, members in self.headers:
            if header is row:
                return any(m.option.id in self.visible_rows for m in members)
        return True

    def update_counts(self) -> None:
        if hasattr(self, "count_label"):
            self.count_label.set_text(f"{len(self.model.include)} wanted · {len(self.model.exclude)} unwanted · "
                                      f"{len(self.rows)} available")

    # ---- compile -----------------------------------------------------------------------------
    def changed(self) -> None:
        self.compile_later()

    def compile(self) -> None:
        if self.catalog is None:
            return
        model, catalog = self.model.copy(), self.catalog
        ui.run_async(lambda: rx.compile_model(model, catalog), self.compiled, self.compile_failed,
                     token=self.token.renew())

    def compile_failed(self, exc) -> None:
        self.result = None
        ui.clear(self.notices)
        self.notices.append(ui.Banner(str(exc), "error", icon_name="dialog-error-symbolic"))
        self.expr_states.show_error("Cannot build this search", str(exc))
        self.update_actions()

    def compiled(self, result: rx.CompileResult) -> None:
        self.result = result
        self.summary.set_text(result.summary())
        self.expression.set_text(result.expression)
        if result.empty:
            self.expr_states.show_empty("Nothing selected", "Pick wanted or unwanted modifiers, filters or thresholds.",
                                        icon_name="edit-find-symbolic")
        else:
            self.expr_states.show_content()
        fraction = min(1.0, result.length / max(1, result.limit))
        self.meter.set_fraction(fraction)
        self.meter_label.set_text(f"{result.length} / {result.limit}")
        for css in ("mt-down", "mt-up", "mt-gold"):
            self.meter_label.remove_css_class(css)
        self.meter_label.add_css_class("mt-down" if result.over_limit else "mt-gold" if fraction > 0.8 else "mt-up")
        self.limit_note.set_visible(result.over_limit)
        ui.clear(self.notices)
        if result.over_limit:
            self.notices.append(ui.Banner(f"Too long for the game field by {result.length - result.limit} characters",
                                          "error", detail="Remove modifiers, use Round down, or split over two slots."))
        for warning in result.warnings:
            if "characters: the game search field" in warning:
                continue
            self.notices.append(ui.Banner(warning, "warning"))
        if self.editing and self.editing.expression and not result.empty and \
                self.editing.expression != result.expression and rx.BuilderModel.from_dict(self.editing.model).to_dict() == self.model.to_dict():
            self.notices.append(ui.Banner("Saved expression differs from today's output", "info",
                                          detail=f"Saved: {self.editing.expression}\nGame data or optimiser changed since "
                                                 "revision {0}. Save again to update the slot.".format(self.editing.revision)))
        ui.clear(self.terms_box)
        if not result.terms:
            self.terms_box.append(ui.caption("No terms yet."))
        for term in result.terms:
            row = ui.hbox(8)
            kind = {"include": ("Wanted", "success"), "exclude": ("Unwanted", "error"), "filter": ("Filter", "info"),
                    "number": ("Threshold", "accent"), "custom": ("Custom", "neutral")}.get(term.kind, ("Term", "neutral"))
            row.append(ui.badge(kind[0], kind[1]))
            col = ui.vbox(0)
            col.append(ui.caption(term.label or kind[0]))
            code = ui.label(term.text, "mt-mono", selectable=True, wrap=True)
            code.set_wrap_mode(Pango.WrapMode.CHAR)
            col.append(code)
            col.set_hexpand(True)
            row.append(col)
            self.terms_box.append(row)
        self.update_actions()
        self.run_test()

    def run_test(self) -> None:
        if not hasattr(self, "test_view"):
            return
        text = "\n".join(self.lines(self.test_view))
        if not text or self.result is None or self.result.empty:
            self.test_result.set_text("Paste an item to see whether the game would highlight it." if not text else
                                      "Build a search first.")
            self.test_result.set_css_classes(["mt-muted"])
            return
        try:
            ok, terms = rx.evaluate(self.result.expression, text)
        except rx.RegexError as exc:
            self.test_result.set_text(str(exc))
            return
        failed = [t for t, hit in terms if not hit]
        self.test_result.set_text("Highlighted — every term matches." if ok else
                                  "Not highlighted — failing: " + ", ".join(failed))
        self.test_result.set_css_classes(["mt-up" if ok else "mt-down"])

    def update_actions(self) -> None:
        has = self.result is not None and not self.result.empty
        self.copy_button.set_sensitive(has)
        self.save_button.set_sensitive(has and bool(self.name_entry.get_text().strip()))

    # ---- presets -----------------------------------------------------------------------------
    def refresh_slots(self) -> None:
        if not hasattr(self, "profile_menu"):
            return
        profiles = self.state.store.profiles() or ["Campaign"]
        current = self.profile_menu.get_value()
        self.profile_menu.set_options(profiles, current if current in profiles else self.state.active_profile)
        profile = self.profile_menu.get_value()
        taken = self.state.store.slot_map(profile)
        selected = self.slot_menu.get_value() or 1
        options = [(n, f"#{n} · {taken[n].name}" if n in taken else f"#{n} · empty") for n in range(1, rx.SLOTS + 1)]
        self.slot_menu.set_options(options, selected)

    def store_changed(self) -> None:
        self.refresh_slots()
        if self.editing is not None:
            fresh = self.state.store.get(self.editing.id)
            self.editing = fresh
            self.update_editing_label()

    def create_profile(self, name: str) -> Optional[str]:
        try:
            self.state.store.add_profile(name)
        except rx.RegexError as exc:
            return str(exc)
        self.profile_menu.set_value(name.strip())
        self.refresh_slots()
        return None

    def update_editing_label(self) -> None:
        if self.editing is None:
            self.editing_label.set_text("New search — not saved yet")
        else:
            p = self.editing
            self.editing_label.set_text(f"Editing {p.profile} #{p.slot} “{p.name}” · revision {p.revision} · "
                                        f"saved {ui.format_since(p.updated_at)}")

    def request_preset(self, preset_id: int) -> None:
        if self.catalog is None:
            self.state.pending_open[self.builder] = preset_id
            return
        preset = self.state.store.get(preset_id)
        if preset is None:
            ui.toast(self, "That preset no longer exists", "warning")
            return
        try:
            model = preset.builder_model()
        except rx.RegexError as exc:
            ui.toast(self, f"Preset cannot be opened: {exc}", "error")
            return
        self.editing = preset
        self.profile_menu.set_value(preset.profile)
        self.refresh_slots()
        self.slot_menu.set_value(preset.slot)
        self.name_entry.set_text(preset.name)
        self.update_editing_label()
        self.apply_model(model)

    def target_slot(self, profile: str, slot: int) -> None:
        if self.catalog is None:
            self.state.pending_target[self.builder] = (profile, slot)
            return
        self.editing = None
        self.update_editing_label()
        self.profile_menu.set_value(profile)
        self.refresh_slots()
        self.slot_menu.set_value(slot)
        self.name_entry.grab_focus()

    def save(self) -> None:
        if self.catalog is None:
            return
        try:
            result = rx.compile_model(self.model, self.catalog)       # milliseconds once the catalog is loaded
        except rx.RegexError as exc:
            ui.toast(self, str(exc), "error")
            return
        if result.empty:
            return
        if result.length > 50:
            ui.toast(self, f"Preset slots hold 50 characters. Shorten this search by {result.length - 50} or use Copy.", "warning")
            return
        profile = self.profile_menu.get_value() or self.state.active_profile
        slot = int(self.slot_menu.get_value() or 1)
        name = self.name_entry.get_text().strip()
        expected = self.editing.id if self.editing else None

        def store(replace: bool) -> None:
            try:
                preset = self.state.store.save(profile, slot, name, self.model, result.expression,
                                               replace=replace, expected_id=expected)
            except rx.SlotOccupied as occupied:
                old = occupied.preset
                ui.confirm(self, f"Replace slot #{old.slot}?",
                           f"{old.profile} #{old.slot} holds “{old.name}” ({old.builder} builder, revision "
                           f"{old.revision}). Its current version stays in the slot history.",
                           lambda: store(True), confirm_label="Replace", destructive=True)
                return
            except rx.RegexError as exc:
                ui.toast(self, str(exc), "error")
                return
            self.editing = preset
            self.update_editing_label()
            ui.toast(self, f"Saved to {preset.profile} #{preset.slot} · revision {preset.revision}", "success")

        store(False)

    def copy(self) -> None:
        if self.result is None or self.result.empty:
            return
        if copy_expression(self, self.state.ctx, self.result.expression):
            extra = " — longer than the game field!" if self.result.over_limit else ""
            ui.toast(self, f"Copied {self.result.length} characters{extra}", "warning" if extra else "success")
        else:
            ui.toast(self, "Clipboard unavailable", "error")

    def reset(self) -> None:
        previous, editing = self.model.copy(), self.editing
        self.editing = None
        self.name_entry.set_text("")
        self.update_editing_label()
        self.apply_model(rx.BuilderModel(self.builder, mode=self.catalog.defaults.get("mode", "any")))

        def undo():
            self.editing = editing
            if editing:
                self.name_entry.set_text(editing.name)
            self.update_editing_label()
            self.apply_model(previous)
        ui.toast(self, "Builder cleared", "info", action=("Undo", undo))


# ==================================================================================================
# Preset library ("Regex")
# ==================================================================================================
class LibraryPage(ui.Page):
    def __init__(self, state: Shared):
        self.state = state
        store = state.store
        self.active = ui.dropdown(store.profiles() or ["Campaign"], state.active_profile, self.set_active, width=220)
        new_profile = ui.button("New profile", None, icon_name="list-add-symbolic")
        new_profile.connect("clicked", lambda b: ask_text(b, "New profile", "", self.create_profile, "Create"))
        builders = [ui.button(name, (lambda n=name: state.ctx.open_tool(n)), kind="flat", small=True)
                    for name in rx.BUILDERS]
        super().__init__(subtitle="Named searches in numbered slots. Copy them here, from the Regex overlay, "
                                  "or reopen them in their builder.",
                         toolbar=ui.Toolbar(ui.label("Active profile", "mt-muted"), self.active, new_profile,
                                            end=builders + [ui.button("Regex overlay",
                                                                      lambda: state.ctx.open_tool("Regex Overlay"),
                                                                      icon_name="view-paged-symbolic")]))
        self.nav = ui.NavList(on_select=self.show_profile)
        self.detail = ui.vbox(10)
        self.add(ui.TwoPane(self.nav, ui.scrolled(self.detail), side_width=260))
        self.selected: Optional[str] = None
        self.unsubscribe = store.subscribe(coalesced(self.refresh))
        self.refresh()
        state.backfill()
        GLib.timeout_add_seconds(60, self.tick)

    def tick(self) -> bool:
        if self.get_mapped():
            self.refresh()
        return True

    def set_active(self, profile) -> None:
        if profile:
            self.state.prefs.set("active_profile", profile)

    def create_profile(self, name: str) -> Optional[str]:
        try:
            created = self.state.store.add_profile(name)
        except rx.RegexError as exc:
            return str(exc)
        self.selected = created
        self.refresh()
        return None

    def refresh(self) -> bool:
        profiles = self.state.store.profiles()
        self.active.set_options(profiles or ["Campaign"], self.state.active_profile)
        self.nav.clear_items()
        self.nav.add_section("Profiles")
        for profile in profiles:
            count = len(self.state.store.slots(profile))
            self.nav.add_item(profile, profile, str(count) if count else None,
                              icon_name="starred-symbolic" if profile == self.state.active_profile else None)
        if self.selected not in profiles:
            self.selected = self.state.active_profile if self.state.active_profile in profiles else (profiles[0] if profiles else None)
        if self.selected:
            self.nav.select(self.selected)
        self.render()
        return False

    def show_profile(self, profile) -> None:
        self.selected = profile
        self.render()

    def render(self) -> None:
        ui.clear(self.detail)
        store = self.state.store
        if not self.selected:
            self.detail.append(ui.empty_view("No profiles yet", "Create a profile, then save searches from a builder.",
                                             action=ui.button("New profile", lambda: ask_text(self.detail, "New profile", "",
                                                                                              self.create_profile, "Create"),
                                                              kind="primary")))
            return
        profile = self.selected
        rename = ui.button("Rename", None, small=True, icon_name="document-edit-symbolic")
        rename.connect("clicked", lambda b: ask_text(b, "Rename profile", profile, self.rename_profile))
        delete = ui.button("Delete", self.delete_profile, kind="danger", small=True, icon_name="user-trash-symbolic")
        make_active = ui.button("Set active", lambda: (self.state.prefs.set("active_profile", profile), self.refresh()),
                                small=True, icon_name="starred-symbolic")
        make_active.set_sensitive(profile != self.state.active_profile)
        popout = ui.button("Pop out overlay", lambda: pop_out_overlay(self, self.state, profile), small=True,
                           icon_name="window-new-symbolic")
        self.detail.append(ui.section_header(profile, "Active profile — shown first in the overlay"
                                             if profile == self.state.active_profile else "Profile"))
        actions = ui.Toolbar(make_active, popout, end=[rename, delete])
        self.detail.append(actions)
        if self.state.backfill_running:
            self.detail.append(ui.inline_notice("Compiling starter searches from bundled game data…", "info",
                                                dismissible=False))
        elif self.state.backfill_error:
            self.detail.append(ui.Banner("Some starter searches could not be compiled", "error",
                                         detail=self.state.backfill_error,
                                         action=ui.button("Retry", self.state.backfill, small=True)))
        taken = store.slot_map(profile)
        if not taken:
            self.detail.append(ui.empty_view("This profile is empty",
                                             "Open a builder, build a search and save it to a slot of this profile.",
                                             action=ui.button("Open Vendor builder",
                                                              lambda: self.state.open_builder_for_slot("Vendor", profile, 1),
                                                              kind="primary")))
        listing = ui.vbox(8)
        for slot in range(1, rx.SLOTS + 1):
            listing.append(self.slot_card(profile, slot, taken.get(slot)))
        self.detail.append(listing)

    def slot_card(self, profile: str, slot: int, preset: Optional[rx.Preset]) -> Gtk.Widget:
        row = ui.hbox(12)
        number = ui.label(f"#{slot}", "mt-h2")
        number.set_size_request(44, -1)
        number.set_valign(Gtk.Align.CENTER)
        row.append(number)
        body = ui.vbox(4)
        body.set_hexpand(True)
        row.append(body)
        edit = ui.button("Edit text" if preset else "Enter regex", small=True)
        def edit_text():
            def save_text(value):
                if not value.strip() or len(value) > 50:
                    return "Enter a search between 1 and 50 characters."
                model = rx.BuilderModel("Vendor", custom=[value])
                try:
                    self.state.store.save(profile, slot, preset.name if preset else f"Slot {slot}", model,
                                          value, expected_id=preset.id if preset else None)
                except (rx.RegexError, rx.SlotOccupied) as error:
                    return str(error)
            ask_text(edit, f"Slot {slot} · 50-character preset", preset.expression if preset else "", save_text)
        edit.connect("clicked", lambda *_: edit_text())
        row.append(edit)
        if preset is None:
            body.append(ui.label("Empty slot", "mt-muted"))
            menu = Gtk.MenuButton(label="New in builder")
            menu.add_css_class("small")
            pop = Gtk.Popover()
            choices = ui.vbox(4, margin=8)
            for name in rx.BUILDERS:
                choices.append(ui.button(f"{name} builder", (lambda n=name: (pop.popdown(), self.state.open_builder_for_slot(n, profile, slot))),
                                         kind="flat"))
            pop.set_child(choices)
            menu.set_popover(pop)
            menu.set_valign(Gtk.Align.CENTER)
            row.append(menu)
            card = ui.Card(row, css="mt-regex-slot")
            card.set_opacity(0.7)
            return card
        title = ui.hbox(8)
        parts = [ui.label(preset.name, "mt-strong"), ui.badge(preset.builder, "accent"),
                 ui.caption(f"rev {preset.revision} · {len(preset.expression)} chars · "
                            f"updated {ui.format_since(preset.updated_at)}", wrap=False, ellipsize=True)]
        if preset.expression and len(preset.expression) > rx.field_limit():
            parts.append(ui.badge("Too long", "error"))
        for part in parts:
            part.set_valign(Gtk.Align.CENTER)
            title.append(part)
        body.append(title)
        if preset.expression:
            code = ui.label(preset.expression, "mt-mono", selectable=True, ellipsize=True, tooltip=preset.expression)
        else:
            code = ui.label("Compiling…" if self.state.backfill_running else "No expression yet — open in builder",
                            "mt-muted")
        body.append(code)
        copy = ui.CopyButton(lambda p=preset: p.expression, small=True,
                             on_copied=lambda text: copy_expression(self, self.state.ctx, text))
        copy.set_sensitive(bool(preset.expression))
        open_button = ui.button("Open", lambda p=preset: self.state.open_preset(p), small=True,
                                icon_name="document-open-symbolic", tooltip=f"Edit in the {preset.builder} builder")
        history = Gtk.MenuButton(icon_name="document-open-recent-symbolic", tooltip_text="Revision history")
        history.add_css_class("small")
        history.set_popover(self.history_popover(preset))
        clear = ui.icon_button("user-trash-symbolic", lambda p=preset: self.clear_slot(p), "Clear slot")
        for widget in (copy, open_button, history, clear):
            widget.set_valign(Gtk.Align.CENTER)
            row.append(widget)
        return ui.Card(row, css="mt-regex-slot")

    def history_popover(self, preset: rx.Preset) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = ui.vbox(6, margin=10)
        box.set_size_request(380, -1)
        box.append(ui.label(f"“{preset.name}” revisions", "mt-h3"))
        box.append(ui.caption(f"Current: revision {preset.revision}, {ui.format_datetime(preset.updated_at)}"))
        entries = self.state.store.history(preset.id)
        if not entries:
            box.append(ui.caption("No earlier revisions. Each save to this slot keeps the previous one here."))
        for entry in entries[:8]:
            line = ui.hbox(6)
            info = ui.vbox(0)
            info.append(ui.caption(f"rev {entry['revision']} · {entry['name']} · {ui.format_datetime(entry['saved_at'])}"))
            info.append(ui.label(entry["expression"] or "—", "mt-mono", ellipsize=True, tooltip=entry["expression"]))
            info.set_hexpand(True)
            line.append(info)
            line.append(ui.CopyButton(entry["expression"], icon_only=True, small=True))
            line.append(ui.button("Restore", (lambda e=entry: (pop.popdown(), self.restore(preset, e))), small=True))
            box.append(line)
        pop.set_child(box)
        return pop

    def restore(self, preset: rx.Preset, entry: dict) -> None:
        def go():
            try:
                model = rx.BuilderModel.from_dict(entry["model"])
                self.state.store.save(preset.profile, preset.slot, entry["name"], model, entry["expression"],
                                      expected_id=preset.id)
                ui.toast(self, f"Restored revision {entry['revision']} as a new revision", "success")
            except rx.RegexError as exc:
                ui.toast(self, str(exc), "error")
        ui.confirm(self, f"Restore revision {entry['revision']}?",
                   f"#{preset.slot} “{preset.name}” gets the older search back; the current one stays in history.",
                   go, confirm_label="Restore")

    def clear_slot(self, preset: rx.Preset) -> None:
        ui.confirm(self, f"Clear slot #{preset.slot}?",
                   f"“{preset.name}” and its revision history will be removed from {preset.profile}.",
                   lambda: self.state.store.clear(preset.id), confirm_label="Clear slot", destructive=True)

    def rename_profile(self, name: str) -> Optional[str]:
        old = self.selected
        try:
            self.state.store.rename_profile(old, name)
        except rx.RegexError as exc:
            return str(exc)
        if self.state.prefs.get_str("active_profile") == old:
            self.state.prefs.set("active_profile", name.strip())
        self.selected = name.strip()
        self.refresh()
        return None

    def delete_profile(self) -> None:
        profile = self.selected
        count = len(self.state.store.slots(profile))
        ui.confirm(self, f"Delete profile “{profile}”?",
                   f"{count} saved search(es) and their history will be removed." if count else "The profile is empty.",
                   lambda: self.state.store.delete_profile(profile), confirm_label="Delete profile", destructive=True)


# ==================================================================================================
# Regex overlay (compact quick-copy page; can pop out over the game)
# ==================================================================================================
class SlotList(Gtk.Box):
    """Compact list of one profile's slots.  Click a row or press Shift+N (N = slot, 0 = #10) to copy."""

    def __init__(self, state: Shared, profile: Optional[str] = None, *, compact: bool = False,
                 on_copied: Optional[Callable[[rx.Preset], None]] = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.state = state
        self.profile = profile
        self.compact = compact
        self.on_copied = on_copied
        self.feedback = ui.caption("Click a title to copy it for pasting into the game search")
        self.rows = ui.vbox(4)
        self.title = ui.label("", "mt-h3")
        self.append(self.title)
        self.append(self.feedback)
        self.append(self.rows)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.key)
        self.add_controller(keys)
        self.set_focusable(True)
        self.unsubscribe = state.store.subscribe(coalesced(self.refresh))
        self.refresh()

    def set_profile(self, profile: str) -> None:
        self.profile = profile
        self.refresh()

    def refresh(self) -> bool:
        ui.clear(self.rows)
        profile = self.profile or self.state.active_profile
        self.title.set_text(profile)
        presets = self.state.store.slots(profile)
        if not presets:
            self.rows.append(ui.caption("No saved searches in this profile yet."))
            return False
        for preset in presets:
            button = Gtk.Button()
            button.add_css_class("flat")
            line = ui.hbox(8)
            line.append(ui.label(f"#{preset.slot}", "mt-gold"))
            name = ui.label(preset.name, "mt-strong", ellipsize=True)
            name.set_hexpand(True)
            line.append(name)
            if not self.compact:
                line.append(ui.caption(f"{preset.builder} · {len(preset.expression)} ch"))
            line.append(ui.shortcut(f"Shift+{preset.slot % 10}"))
            button.set_child(line)
            button.set_tooltip_text(preset.expression or "Not compiled yet")
            button.set_sensitive(bool(preset.expression))
            button.connect("clicked", lambda _b, p=preset: self.copy(p))
            self.rows.append(button)
        return False

    def copy(self, preset: rx.Preset) -> None:
        if not preset.expression:
            return
        if copy_expression(self, self.state.ctx, preset.expression):
            message = slot_feedback(preset)
            self.feedback.set_text(message)
            app = self.state.ctx.app
            if getattr(app, "game_session", False):
                app.show_regex_feedback(message)
            self.feedback.set_css_classes(["mt-caption", "mt-up"])
            if self.on_copied:
                self.on_copied(preset)
        else:
            self.feedback.set_text("Clipboard unavailable")
            self.feedback.set_css_classes(["mt-caption", "mt-down"])

    def key(self, _controller, keyval, _code, modifiers) -> bool:
        if not modifiers & Gdk.ModifierType.SHIFT_MASK:
            return False
        digits = {getattr(Gdk, f"KEY_{n}"): n for n in range(10)}
        shifted = {Gdk.KEY_exclam: 1, Gdk.KEY_at: 2, Gdk.KEY_numbersign: 3, Gdk.KEY_dollar: 4, Gdk.KEY_percent: 5,
                   Gdk.KEY_asciicircum: 6, Gdk.KEY_ampersand: 7, Gdk.KEY_asterisk: 8, Gdk.KEY_parenleft: 9,
                   Gdk.KEY_parenright: 0}
        number = digits.get(keyval, shifted.get(keyval))
        if number is None:
            return False
        slot = 10 if number == 0 else number
        preset = self.state.store.find(self.profile or self.state.active_profile, slot)
        if preset:
            self.copy(preset)
        return True


_POPOUTS: dict[str, Any] = {}


def pop_out_overlay(anchor: Gtk.Widget, state: Shared, profile: str) -> None:
    """Separate always-on-top quick-copy panel for one profile (core.overlay).  On Wayland without
    layer-shell it is an ordinary window; the toast says so."""
    try:
        from core import overlay
        existing = _POPOUTS.get(profile)
        if existing is not None:
            existing.show(interactive=True)
            return
        body = ui.vbox(6, margin=10)
        header = ui.hbox(6)
        header.append(ui.label("Drag here · Esc returns to the game", "mt-caption"))
        body.append(header)
        slots = SlotList(state, profile, compact=True)
        body.append(slots)
        panel = overlay.OverlayPanel(f"regex-{profile}", body, app=state.ctx.app, click_through=False,
                                     title=f"Regex · {profile}",
                                     default=overlay.Placement("top-right", dx=-40, dy=140))
        panel.attach_drag_handle(header)
        panel.add_interactive_widget(body)
        panel.window.connect("close-request", lambda *_: (_POPOUTS.pop(profile, None), False)[1])
        _POPOUTS[profile] = panel
        panel.show(interactive=True)
        cap = overlay.overlay_capability()
        state_name = getattr(getattr(cap, "state", None), "name", "")
        if state_name and state_name != "AVAILABLE":
            ui.toast(anchor, f"Overlay opened as an ordinary window ({getattr(cap, 'detail', '') or state_name})", "warning")
    except Exception as exc:
        ui.toast(anchor, f"Overlay unavailable: {exc}", "error")


class OverlayPage(ui.Page):
    def __init__(self, state: Shared):
        self.state = state
        start = state.prefs.get_str("overlay_profile") or state.active_profile
        self.picker = ui.dropdown(state.store.profiles() or ["Campaign"], start, self.pick, width=240)
        super().__init__(subtitle="Quick-copy your saved searches. Click a title (or press Shift+number) and paste "
                                  "into the stash, vendor or map device search.",
                         toolbar=ui.Toolbar(ui.label("Profile", "mt-muted"), self.picker,
                                            end=[ui.button("Pop out over game", lambda: pop_out_overlay(
                                                self, state, self.picker.get_value() or state.active_profile),
                                                kind="primary", icon_name="window-new-symbolic"),
                                                 ui.button("Manage presets", lambda: state.ctx.open_tool("Regex"),
                                                           icon_name="view-list-symbolic")]))
        columns = ui.hbox(16)
        columns.set_valign(Gtk.Align.START)
        self.slots = SlotList(state, start)
        slot_card = ui.Card(self.slots, title=None)
        slot_card.set_size_request(380, -1)
        columns.append(slot_card)
        self.profiles_box = ui.vbox(4)
        prof_card = ui.Card(self.profiles_box, title="Regex Presets", subtitle="Click a profile to show it")
        prof_card.set_size_request(320, -1)
        columns.append(prof_card)
        self.add(columns)
        self.add(ui.caption("Shift+1 … Shift+0 copy slots #1 … #10 while this page or a popped-out panel has focus. "
                            "In game, press the slot shortcut, focus the search box and paste with Ctrl+V.", wrap=True))
        self.unsubscribe = state.store.subscribe(coalesced(self.refresh))
        self.refresh()
        state.backfill()

    def pick(self, profile) -> None:
        if profile:
            self.state.prefs.set("overlay_profile", profile)
            self.slots.set_profile(profile)

    def refresh(self) -> bool:
        profiles = self.state.store.profiles()
        current = self.picker.get_value()
        self.picker.set_options(profiles or ["Campaign"], current if current in profiles else self.state.active_profile)
        ui.clear(self.profiles_box)
        for index, profile in enumerate(profiles, 1):
            presets = self.state.store.slots(profile)
            button = Gtk.Button()
            button.add_css_class("flat")
            box = ui.vbox(0)
            head = ui.hbox(6)
            head.append(ui.label(f"#{index}", "mt-gold"))
            head.append(ui.label(profile, "mt-strong", ellipsize=True))
            box.append(head)
            box.append(ui.caption(" • ".join(p.name for p in presets[:4]) + (" …" if len(presets) > 4 else "")
                                  if presets else "empty", ellipsize=True))
            button.set_child(box)
            button.connect("clicked", lambda _b, p=profile: self.picker.set_value(p))
            self.profiles_box.append(button)
        return False
