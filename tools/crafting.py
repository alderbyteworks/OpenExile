"""Crafting Simulator (CFT-01) and Community Crafts (CFT-02 / WEB-06).

The simulation engine is GTK-free in ``core/craftsim.py``; this module only draws it:

* Crafting: base creation / clipboard import, in-game style item card, currency bar with omens,
  essences, bones, catalysts, socketables and alloys, Hinekora's Lock foresight, modifier pool browser
  with weights, history timeline with branches, Go to step, grouped repeats, Chaos simulation (up to
  1,000 attempts), material cost from ``core.economy``, local saves and publishing to ``core.community``.
* Community Crafts: browse / search as you type / category / sort, 1-5 star rating with hover preview,
  bundle import and share text, step-by-step replay, "Continue crafting" (a credited branch).
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from gi.repository import GLib, Gtk

from core import craftsim as cs
from core.craftsim import gd  # fast facade over core.gamedata
from core import storage, ui

KEYS = ("Crafting", "Community Crafts")

PREFS_DEFAULTS = {"base": "Vile Robe", "item_level": 82, "weights": "estimated", "tab": "currency"}
MIGRATIONS = [
    storage.Migration(1, """
        CREATE TABLE IF NOT EXISTS crafting_saves(
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            base TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            data TEXT NOT NULL);
    """, "saved crafts"),
]

# shared between the two pages of this module (same process, same app)
_SHARED: dict[str, Any] = {"crafting": None, "pending": None, "pricer": None}


def build(ctx, key):
    if key == "Community Crafts":
        return CommunityPage(ctx)
    page = CraftingPage(ctx)
    _SHARED["crafting"] = page
    return page


def prefs():
    return storage.get_settings().namespace("crafting", PREFS_DEFAULTS)


def run_bg(fn, on_done=None, on_error=None, token=None):
    """Like ``ui.run_async`` but delivers at PRIORITY_DEFAULT: an idle-priority delivery can starve
    behind a spinner's frame clock on slow (software-rendered) displays."""
    import threading
    import traceback
    ticket = token.ticket() if token is not None else None

    def deliver(cb, payload):
        if cb is not None and (ticket is None or ticket.valid):
            try:
                cb(payload)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        return GLib.SOURCE_REMOVE

    def work():
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - handed to on_error on the GTK thread
            if on_error is None:
                traceback.print_exc()
            else:
                GLib.idle_add(deliver, on_error, exc, priority=GLib.PRIORITY_DEFAULT)
            return
        GLib.idle_add(deliver, on_done, result, priority=GLib.PRIORITY_DEFAULT)

    threading.Thread(target=work, name="crafting-bg", daemon=True).start()


def open_in_crafting(ctx, session: cs.CraftSession, note: str = "") -> None:
    """Hand a session to the Crafting page (building it first if needed) and navigate there."""
    page = _SHARED.get("crafting")
    if page is not None:
        page.load_session(session, note)
    else:
        _SHARED["pending"] = (session, note)
    try:
        ctx.open_tool("Crafting")
    except Exception as exc:  # noqa: BLE001 - navigation is the shell's; keep the hand-off
        print("crafting: open_tool failed:", exc)


# ---------------------------------------------------------------------------------------------------------
# Prices (core.economy), shared by both pages
# ---------------------------------------------------------------------------------------------------------

class Pricer:
    """Loads the economy engine off the GTK thread once; prices are then quick local reads."""

    def __init__(self):
        self.engine = None
        self.error = ""
        self.loading = False
        self.listeners: list[Callable[[], None]] = []

    @classmethod
    def shared(cls) -> "Pricer":
        if _SHARED["pricer"] is None:
            _SHARED["pricer"] = cls()
        return _SHARED["pricer"]

    def ensure(self, on_ready: Callable[[], None]) -> None:
        if self.engine is not None or self.error:
            on_ready()
            return
        self.listeners.append(on_ready)
        if self.loading:
            return
        self.loading = True

        def load():
            from core import economy
            return economy.get_engine()

        run_bg(load, self._ready, self._failed)

    def _ready(self, engine) -> None:
        self.engine, self.loading = engine, False
        self._notify()

    def _failed(self, exc) -> None:
        self.error, self.loading = str(exc) or exc.__class__.__name__, False
        self._notify()

    def _notify(self) -> None:
        listeners, self.listeners = self.listeners, []
        for fn in listeners:
            fn()

    def price(self, name: str):
        """(unit price in Exalted Orbs, source label) or None."""
        if self.engine is None:
            return None
        try:
            val = self.engine.value_of(name, 1, "exalted")
        except Exception:  # noqa: BLE001
            return None
        if not val.known or val.unit_price is None:
            return None
        return float(val.unit_price), (val.quote.source_label if val.quote else "")

    def divine_rate(self) -> float | None:
        if self.engine is None:
            return None
        try:
            rate = self.engine.price_in("divine", "exalted")
        except Exception:  # noqa: BLE001
            return None
        return float(rate) if rate else None

    def status(self) -> tuple[str, float | None]:
        """("live" | "cache" | "bundled" | "none", fetched_at)."""
        if self.engine is None:
            return "none", None
        try:
            st = self.engine.status()
        except Exception:  # noqa: BLE001
            return "none", None
        if st.state == "empty":
            return "none", None
        return {"live": "live", "stale": "cache", "bundled": "bundled"}.get(st.state, "cache"), st.updated_at

    def league(self) -> str:
        try:
            return self.engine.league if self.engine is not None else ""
        except Exception:  # noqa: BLE001
            return ""


def cost_report(materials, pricer: Pricer) -> cs.CostReport:
    return cs.price_materials(materials, pricer.price if pricer.engine is not None else None, "exalted")


def fmt_ex(value) -> str:
    return ui.format_currency(value, "ex", decimals=None) if value is not None else ui.DASH


def short_omen(name: str) -> str:
    return name.replace("Omen of ", "").replace("the ", "")


# ---------------------------------------------------------------------------------------------------------
# Crafting page
# ---------------------------------------------------------------------------------------------------------

class CraftingPage(Gtk.Box):
    def __init__(self, ctx):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self.prefs = prefs()
        self.session: cs.CraftSession | None = None
        self.save_id: int | None = None
        self.selected_mod: gd.Mod | None = None
        self.preview_outcome: cs.Outcome | None = None
        self.preview_op: cs.Operation | None = None
        self.omen_buttons: dict[str, Gtk.ToggleButton] = {}
        self.currency_buttons: dict[str, Gtk.Button] = {}
        self.sim_token = ui.Token()
        self.last_import_text = ""
        self.pricer = Pricer.shared()
        self.bases: list[gd.Base] = []
        self._db_ok = True
        try:
            storage.migrate(ctx.db, "crafting", MIGRATIONS)
        except Exception as exc:  # noqa: BLE001 - SchemaTooNewError / MigrationError: saves read-only
            self._db_ok = False
            self._db_error = str(exc)

        self.states = ui.StateStack()
        self.append(self.states)
        self.states.set_vexpand(True)
        self.states.show_loading("Loading game data…", "Building modifier pools from the bundled game data")
        run_bg(cs.craftable_bases, self._bases_loaded, self._bases_failed)

        keys = Gtk.ShortcutController()
        keys.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string("<Control>r"),
                                       action=Gtk.CallbackAction.new(lambda *_: (self.import_clipboard(True), True)[1])))
        self.add_controller(keys)

    # ---- start-up
    def _bases_failed(self, exc) -> None:
        self.states.show_error("Game data is damaged", f"{exc}\nReinstall or run dev/fetch_gamedata.py.",
                               on_retry=lambda: run_bg(cs.craftable_bases, self._bases_loaded,
                                                             self._bases_failed))

    def _bases_loaded(self, bases) -> None:
        self.bases = list(bases)
        if not self.bases:
            self.states.show_empty("No craftable bases", "The bundled game data has no affix pools.")
            return
        self.states.set_content(self._build())
        self.states.show_content()
        pending = _SHARED.pop("pending", None)
        _SHARED["pending"] = None
        if pending:
            self.load_session(*pending)
        else:
            self.create_from_toolbar()
        self.pricer.ensure(self.refresh_costs)

    def _build(self) -> Gtk.Widget:
        options = [(b.name, f"{b.name}  ·  {gd.class_name(b.cls)}") for b in self.bases]
        names = [b.name for b in self.bases]
        saved = self.prefs.get_str("base") or "Vile Robe"
        self.base_dd = ui.dropdown(options, saved if saved in names else names[0], searchable=True, width=300)
        self.ilvl = Gtk.SpinButton.new_with_range(1, 100, 1)
        self.ilvl.set_value(self.prefs.get_int("item_level") or 82)
        self.ilvl.set_tooltip_text("Item level: decides which modifier tiers can roll")
        ilvl_box = ui.hbox(6)
        ilvl_box.append(ui.label("iLvl", "mt-muted"))
        ilvl_box.append(self.ilvl)
        self.weights_dd = ui.dropdown([("estimated", "Estimated weights"), ("uniform", "Uniform weights")],
                                      self.prefs.get_str("weights") or "estimated", self._weights_changed, width=190)
        self.weights_dd.set_tooltip_text("PoE2 client data only says whether a modifier can roll. "
                                         "Estimated: lower tiers are more common. Uniform: every eligible tier "
                                         "equally likely.")
        self.saves_btn = Gtk.MenuButton(label="Saves")
        self.saves_btn.set_tooltip_text("Open or delete locally saved crafts")
        self.saves_pop = Gtk.Popover()
        self.saves_btn.set_popover(self.saves_pop)
        self.saves_pop.connect("show", lambda *_: self._fill_saves())
        toolbar = ui.Toolbar(
            self.base_dd, ilvl_box,
            ui.button("New item", self.create_from_toolbar, icon_name="list-add-symbolic",
                      tooltip="Start a fresh Normal item of this base"),
            ui.button("Import item", lambda: self.import_clipboard(False), icon_name="edit-paste-symbolic",
                      tooltip="Read an item copied in game (Ctrl+C). Ctrl+R repeats the last import"),
            end=[self.weights_dd, self.saves_btn,
                 ui.button("Save", self.save, icon_name="document-save-symbolic"),
                 ui.button("Publish", self.publish_dialog, kind="primary", icon_name="send-to-symbolic")])
        page = ui.Page(toolbar=toolbar)
        self.notice = ui.Banner("", "info", dismissible=True)
        self.notice.set_visible(False)
        page.add(self.notice)

        body = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        body.set_vexpand(True)
        body.set_wide_handle(True)
        body.set_start_child(self._build_item_column())
        body.set_resize_start_child(False)
        body.set_shrink_start_child(False)
        body.set_end_child(self._build_tabs())
        body.set_shrink_end_child(False)
        page.add(body)
        return page

    # ---- item column
    def _build_item_column(self) -> Gtk.Widget:
        col = ui.vbox(12)
        col.set_size_request(350, -1)
        head = ui.hbox(8)
        self.step_label = ui.label("", "mt-kicker")
        head.append(self.step_label)
        head.append(ui.spacer())
        self.foresee_badge = ui.badge("Foreseeing", "accent", tooltip="Hinekora's Lock: preview any currency "
                                                                       "before it is used")
        head.append(self.foresee_badge)
        col.append(head)
        self.card = ui.ItemCard(None, width=340)
        self.card.set_halign(Gtk.Align.CENTER)
        col.append(self.card)

        self.reveal_card = ui.Card(title="Reveal desecrated modifier", subtitle="Choose one of the options",
                                   kind="accent")
        self.reveal_box = ui.vbox(6)
        self.reveal_card.add(self.reveal_box)
        col.append(self.reveal_card)

        self.preview_card = ui.Card(title="Foreseen result", kind="accent")
        self.preview_item = ui.ItemCard(None, width=320)
        self.preview_msg = ui.label("", "mt-muted", wrap=True)
        row = ui.hbox(8)
        row.append(ui.button("Use it", self._commit_preview, kind="primary"))
        row.append(ui.button("Discard", self._clear_preview, kind="flat"))
        self.preview_card.add(self.preview_msg)
        self.preview_card.add(self.preview_item)
        self.preview_card.add(row)
        col.append(self.preview_card)

        self.mods_card = ui.Card(title="Modifiers", subtitle="Edit, remove or force-fracture one modifier")
        self.mods_box = ui.vbox(4)
        self.mods_card.add(self.mods_box)
        col.append(self.mods_card)

        self.tips_card = ui.Card(title="Crafting tips")
        self.tips_box = ui.vbox(4)
        self.tips_card.add(self.tips_box)
        col.append(self.tips_card)
        col.append(ui.caption(gd.revision().label(), wrap=True))
        return ui.scrolled(col, min_height=200)

    # ---- currency column
    def _build_currency_column(self) -> Gtk.Widget:
        col = ui.vbox(12)
        col.set_size_request(380, -1)

        bar = ui.Card(title="Currency", subtitle="Click to use. Greyed out: not allowed on this item (hover for why)")
        repeat_row = ui.hbox(8)
        repeat_row.append(ui.label("Repeat", "mt-muted"))
        self.repeat = Gtk.SpinButton.new_with_range(1, cs.MAX_REPEAT, 1)
        self.repeat.set_tooltip_text("Use the currency this many times as one grouped history entry "
                                     "(stops early when it stops being allowed)")
        repeat_row.append(self.repeat)
        repeat_row.append(ui.label("×", "mt-muted"))
        repeat_row.append(ui.spacer())
        self.foresee_switch = Gtk.Switch()
        self.foresee_switch.set_tooltip_text("Foresee: show the result first, then decide (Hinekora's Lock)")
        self.foresee_label = ui.label("Foresee first", "mt-muted")
        repeat_row.append(self.foresee_label)
        repeat_row.append(self.foresee_switch)
        bar.add(repeat_row)
        for title, names in (("Basic", cs.BASIC_CURRENCY), ("Greater", cs.GREATER_CURRENCY),
                             ("Perfect", cs.PERFECT_CURRENCY),
                             ("Special", ("Hinekora's Lock", "Artificer's Orb", "Armourer's Scrap",
                                          "Blacksmith's Whetstone", "Arcanist's Etcher", "Glassblower's Bauble"))):
            bar.add(ui.label(title, "mt-kicker"))
            flow = self._flow()
            for name in names:
                btn = ui.button(name.replace("Orb of ", "").replace(" Orb", "") if title != "Special" else name,
                                lambda n=name: self.use(cs.currency_op(n, self._omens())), small=True)
                self.currency_buttons[name] = btn
                flow.append(btn)
            bar.add(flow)
        col.append(bar)

        omens = ui.Card(title="Omens", subtitle="Active omens change the next matching currency, then are used up")
        flow = self._flow()
        for name in cs.CRAFTING_OMENS:
            toggle = Gtk.ToggleButton(label=short_omen(name))
            toggle.add_css_class("small")
            item = gd.find_item(name)
            affects = ", ".join(cs.OMEN_RULES[name])
            toggle.set_tooltip_text(f"{name}\n{(item.description if item else '').strip()}\nAffects: {affects}")
            toggle.connect("toggled", lambda *_: self._update_currency_state())
            self.omen_buttons[name] = toggle
            flow.append(toggle)
        omens.add(flow)
        omens.add(ui.button("Clear omens", self._clear_omens, kind="flat", small=True))
        col.append(omens)

        items = ui.Card(title="Essences, bones, catalysts, socketables")
        self.essence_dd, self.essence_btn = self._picker_row(items, "Essence", "Use essence", self._use_picker)
        self.bone_dd, self.bone_btn = self._picker_row(items, "Bone", "Desecrate", self._use_picker)
        self.catalyst_dd, self.catalyst_btn = self._picker_row(items, "Catalyst", "Apply max quality",
                                                               self._use_picker)
        self.augment_dd, self.augment_btn = self._picker_row(items, "Rune / Soul Core", "Socket", self._use_picker)
        self.alloy_dd, self.alloy_btn = self._picker_row(items, "Alloy", "Use with selected mod", self._use_picker)
        self.alloy_btn.set_tooltip_text("Alloys add a guaranteed modifier: pick it in the Modifier pool tab first")
        self.skill_dd, self.skill_btn = self._picker_row(items, "Granted skill", "Choose", self._use_picker)
        col.append(items)
        return ui.scrolled(col, min_height=200)

    @staticmethod
    def _flow() -> Gtk.FlowBox:
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_max_children_per_line(4)
        flow.set_min_children_per_line(2)
        flow.set_row_spacing(4)
        flow.set_column_spacing(4)
        flow.set_homogeneous(True)
        return flow

    def _picker_row(self, card, title, action, handler):
        row = ui.hbox(8)
        dd = ui.dropdown([("", "—")], 0, searchable=True, width=210)
        btn = ui.button(action, lambda: handler(dd), small=True)
        lbl = ui.label(title, "mt-muted")
        lbl.set_size_request(118, -1)
        row.append(lbl)
        row.append(dd)
        row.append(btn)
        card.add(row)
        dd.row = row
        dd.connect("notify::selected", lambda *_: self._update_currency_state())
        return dd, btn

    # ---- tabs
    def _build_tabs(self) -> Gtk.Widget:
        box = ui.vbox(10)
        box.set_size_request(560, -1)
        self.tab_stack = Gtk.Stack()
        self.tab_stack.set_vexpand(True)
        self.tab_stack.add_named(self._build_currency_column(), "currency")
        self.tab_stack.add_named(self._build_pool_tab(), "pool")
        self.tab_stack.add_named(self._build_history_tab(), "history")
        self.tab_stack.add_named(self._build_sim_tab(), "simulate")
        self.tab_stack.add_named(self._build_cost_tab(), "cost")
        tab = self.prefs.get_str("tab") or "currency"
        values = ["currency", "pool", "history", "simulate", "cost"]
        self.tabs = ui.SegmentedControl([("currency", "Currency"), ("pool", "Modifier pool"),
                                         ("history", "History"), ("simulate", "Simulate"), ("cost", "Cost")],
                                        values.index(tab) if tab in values else 0, self._tab_changed)
        self.tab_stack.set_visible_child_name(tab if tab in values else "currency")
        box.append(self.tabs)
        box.append(self.tab_stack)
        return box

    def _tab_changed(self, value) -> None:
        self.tab_stack.set_visible_child_name(value)
        self.prefs.set("tab", value)

    def _build_pool_tab(self) -> Gtk.Widget:
        box = ui.vbox(8)
        self.pool_side = ui.SegmentedControl([("all", "All"), ("prefix", "Prefixes"), ("suffix", "Suffixes"),
                                              ("desecrated", "Desecrated")], 0, lambda _v: self.refresh_pool())
        self.pool_search = ui.search_entry("Filter modifiers", lambda _t: self.refresh_pool(), width=200)
        self.pool_blocked = Gtk.CheckButton(label="Show blocked")
        self.pool_blocked.connect("toggled", lambda *_: self.refresh_pool())
        top = ui.hbox(8)
        top.append(self.pool_side)
        top.append(ui.spacer())
        top.append(self.pool_blocked)
        box.append(top)
        box.append(self.pool_search)
        self.pool_info = ui.label("", "mt-caption", wrap=True)
        box.append(self.pool_info)
        self.pool_table = ui.DataTable(
            [ui.Column("affix", "Affix", width=70),
             ui.Column("text", "Modifier", expand=True, tooltip=lambda r: r["tip"]),
             ui.Column("tier", "Tier", numeric=True, width=50, format=lambda v: f"T{v}" if v else ui.DASH),
             ui.Column("level", "Lvl", numeric=True, width=50),
             ui.Column("weight", "Weight", numeric=True, width=70, format=lambda v: ui.format_number(v, 0)),
             ui.Column("chance", "Chance", numeric=True, width=70,
                       format=lambda v: ui.format_percent(v, 2, ratio=True) if v else ui.DASH),
             ui.Column("status", "Status", width=110, css=lambda r: "mt-dim" if r["status"] != "Can roll" else
                       "mt-success")],
            sort=("chance", True), empty_text="No modifier matches", on_select=self._pool_selected, compact=True)
        self.pool_table.set_vexpand(True)
        box.append(self.pool_table)
        actions = ui.hbox(8)
        self.pool_sel_label = ui.label("Select a modifier for manual add or as alloy target", "mt-muted",
                                       ellipsize=True)
        self.pool_sel_label.set_hexpand(True)
        actions.append(self.pool_sel_label)
        actions.append(ui.button("Add selected (manual)", self._manual_add, small=True))
        box.append(actions)
        return box

    def _build_history_tab(self) -> Gtk.Widget:
        box = ui.vbox(8)
        nav = ui.hbox(8)
        nav.append(ui.button("Undo", self._undo, icon_name="edit-undo-symbolic", small=True,
                             tooltip="Go back one step (the later steps stay as a branch)"))
        nav.append(ui.button("Redo", self._redo, icon_name="edit-redo-symbolic", small=True))
        nav.append(ui.spacer())
        nav.append(ui.label("Go to step", "mt-muted"))
        self.goto_spin = Gtk.SpinButton.new_with_range(0, 0, 1)
        nav.append(self.goto_spin)
        nav.append(ui.button("Go", self._goto_spin, small=True))
        box.append(nav)
        self.step_note = Gtk.Entry(placeholder_text="Note for the current step")
        def annotate():
            step = self.session.steps[self.session.current]
            self.session.steps[step.id] = cs.replace(step, note=self.step_note.get_text().strip())
            self._refresh_history()
        box.append(ui.form_row("Step note", self.step_note))
        box.append(ui.button("Apply step note", annotate, small=True))
        self.history_list = Gtk.ListBox()
        self.history_list.add_css_class("mt-list")
        self.history_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.history_list.connect("row-activated", self._history_activated)
        box.append(ui.scrolled(self.history_list, min_height=220))
        box.append(ui.section_header("Branches", "Lines that leave the current one. Applying currency at an "
                                     "earlier step starts a new branch and keeps the old line."))
        self.branch_box = ui.vbox(4)
        box.append(self.branch_box)
        return ui.scrolled(box)

    def _build_sim_tab(self) -> Gtk.Widget:
        box = ui.vbox(10)
        box.append(ui.label("Spam a currency on the current item without touching the history. Chaos-type orbs "
                            "chain each attempt on the previous result; others restart from the current item.",
                            "mt-muted", wrap=True))
        sim_ops = list(cs.BASIC_CURRENCY[:9]) + list(cs.GREATER_CURRENCY) + list(cs.PERFECT_CURRENCY)
        self.sim_op = ui.dropdown(sim_ops, "Chaos Orb", width=220)
        self.sim_attempts = ui.slider_row("Attempts", 10, cs.MAX_SIM_ATTEMPTS, cs.MAX_SIM_ATTEMPTS, step=10,
                                          fmt=lambda v: f"{v:.0f}")
        self.sim_target = ui.dropdown([("", "No target")], 0, searchable=True, width=260)
        self.sim_tier = Gtk.SpinButton.new_with_range(0, 12, 1)
        self.sim_tier.set_tooltip_text("0 = any tier; otherwise the target tier or better")
        self.sim_omens = Gtk.CheckButton(label="Include active omens on every attempt")
        box.append(ui.form_row("Currency", self.sim_op))
        box.append(self.sim_attempts)
        tgt = ui.hbox(8)
        tgt.append(self.sim_target)
        tgt.append(ui.label("tier ≤", "mt-muted"))
        tgt.append(self.sim_tier)
        self.sim_roll = Gtk.SpinButton.new_with_range(0, 10000, 1)
        self.sim_roll.set_tooltip_text("Minimum first numeric roll, e.g. 3 for +3 skill levels. Zero accepts any roll.")
        tgt.append(ui.label("roll ≥", "mt-muted"))
        tgt.append(self.sim_roll)
        box.append(ui.form_row("Target modifier", tgt))
        box.append(self.sim_omens)
        btns = ui.hbox(8)
        self.sim_run = ui.button("Run simulation", self.run_simulation, kind="primary", icon_name="media-playback-start-symbolic")
        btns.append(self.sim_run)
        self.sim_until = ui.button("Craft until target", self.craft_until, tooltip="Apply for real as a grouped "
                                   "repeat, stopping when the target appears (max 500)")
        btns.append(self.sim_until)
        box.append(btns)
        self.trials_count = Gtk.SpinButton.new_with_range(1, 1000, 1)
        self.trials_count.set_value(300)
        self.trial_cap = Gtk.SpinButton.new_with_range(1, 10000, 1)
        self.trial_cap.set_value(2000)
        self.trial_status = ui.caption("", wrap=True)
        self.trial_token = ui.Token()
        self.trial_result = None
        self.trial_accept = ui.button("Accept example run and spend", self.accept_trials)
        self.trial_accept.set_sensitive(False)
        box.append(ui.form_group("Independent target trials", ui.form_row("Trials", self.trials_count),
                                 ui.form_row("Maximum orbs per trial", self.trial_cap),
                                 ui.button("Run until target", self.run_trials),
                                 ui.button("Cancel trials", self.cancel_trials), self.trial_status, self.trial_accept))
        self.sim_states = ui.StateStack()
        tiles = ui.hbox(8)
        self.sim_tiles = {k: ui.StatTile(t) for k, t in (("done", "Attempts"), ("hits", "Target hits"),
                                                          ("rate", "Hit rate"), ("expect", "Expected tries"),
                                                          ("cost", "Expected cost"))}
        for tile in self.sim_tiles.values():
            tile.set_hexpand(True)
            tiles.append(tile)
        res = ui.vbox(10)
        res.append(tiles)
        self.sim_note = ui.label("", "mt-caption", wrap=True)
        res.append(self.sim_note)
        self.sim_chart = ui.BarChart(horizontal=True, height=300, value_format=lambda v: f"{v:.0f}",
                                     empty_text="No modifiers were added")
        res.append(ui.Card(self.sim_chart, title="Most frequent new modifiers"))
        self.tier_chart = ui.BarChart(height=160, value_format=lambda v: f"{v:.0f}", empty_text="No tiers")
        res.append(ui.Card(self.tier_chart, title="Tier distribution of added modifiers"))
        self.sim_states.set_content(res)
        self.sim_states.show_empty("No simulation yet", "Pick a currency and press Run simulation.",
                                   icon_name="media-playback-start-symbolic")
        box.append(self.sim_states)
        return ui.scrolled(box)

    def _build_cost_tab(self) -> Gtk.Widget:
        box = ui.vbox(10)
        self.cost_banner = ui.StaleBanner("bundled", None, on_refresh=self._refresh_prices)
        box.append(self.cost_banner)
        tiles = ui.hbox(8)
        self.cost_total = ui.StatTile("Known cost")
        self.cost_div = ui.StatTile("In Divine Orbs")
        self.cost_missing = ui.StatTile("Without price")
        for tile in (self.cost_total, self.cost_div, self.cost_missing):
            tile.set_hexpand(True)
            tiles.append(tile)
        box.append(tiles)
        self.cost_table = ui.DataTable(
            [ui.Column("name", "Material", expand=True),
             ui.Column("qty", "Qty", numeric=True, width=60),
             ui.Column("unit", "Each", numeric=True, width=90, format=fmt_ex),
             ui.Column("total", "Total", numeric=True, width=100, format=fmt_ex),
             ui.Column("source", "Price source", width=170,
                       css=lambda r: "mt-down" if r["unit"] is None else "mt-dim")],
            sort=("total", True), empty_text="Nothing used yet on this line of the craft", compact=True)
        self.cost_table.set_vexpand(True)
        box.append(self.cost_table)
        box.append(ui.caption("Costs cover the steps from the starting item to the current step. Missing prices "
                              "stay listed and are not counted in the total."))
        return box

    # ---- session handling
    def create_from_toolbar(self) -> None:
        name = self.base_dd.get_value()
        level = int(self.ilvl.get_value())
        self.prefs.set_many({"base": name, "item_level": level})
        try:
            item = cs.create_item(name, level)
        except LookupError as exc:
            self.show_notice(str(exc), "error")
            return
        self.save_id = None
        self.set_session(cs.CraftSession(item, weights=self.weights_dd.get_value()))
        self.show_notice("")

    def load_session(self, session: cs.CraftSession, note: str = "") -> None:
        if not hasattr(self, "card"):
            _SHARED["pending"] = (session, note)
            return
        self.save_id = None
        self.set_session(session)
        self.show_notice(note, "info" if note else "info")

    def set_session(self, session: cs.CraftSession) -> None:
        self.session = session
        self.weights_dd.set_value(session.weights)
        self._clear_preview()
        self._fill_pickers()
        self.refresh()

    def import_clipboard(self, repeat: bool) -> None:
        if repeat and self.last_import_text:
            self._import_text(self.last_import_text, "last import")
            return

        def read():
            from core import clipboard
            return clipboard.read_clipboard(source="manual")

        def done(result):
            if result.kind != "item":
                if repeat and self.last_import_text:
                    self._import_text(self.last_import_text, "last import")
                else:
                    self.show_notice(result.prompt or result.error or "The clipboard holds no item", "warning")
                return
            self._import_text(result.text, "clipboard")

        run_bg(read, done, lambda exc: self.show_notice(f"Clipboard unavailable: {exc}", "error"))

    def _import_text(self, text: str, origin: str) -> None:
        try:
            item, report = cs.item_from_text(text)
        except ValueError as exc:
            self.show_notice(f"Could not import: {exc}", "error")
            return
        self.last_import_text = text
        self.save_id = None
        self.set_session(cs.CraftSession(item, weights=self.weights_dd.get_value()))
        parts = [f"Imported {report.base} from the {origin}: {report.matched} modifier(s) matched"]
        if report.unmatched:
            parts.append(f"{len(report.unmatched)} line(s) kept as unrecognised")
        parts.extend(report.notes)
        self.show_notice(". ".join(parts) + ".", "warning" if report.unmatched else "success")

    def _weights_changed(self, value) -> None:
        self.prefs.set("weights", value)
        if self.session is not None and self.session.weights != value:
            self.session.weights = value
            self.refresh()

    def show_notice(self, text: str, kind: str = "info") -> None:
        if not hasattr(self, "notice"):
            return
        self.notice.update(text or "", kind=kind)
        self.notice.set_visible(bool(text))

    # ---- using currency
    def _omens(self) -> tuple[str, ...]:
        return tuple(n for n, b in self.omen_buttons.items() if b.get_active())

    def _clear_omens(self) -> None:
        for b in self.omen_buttons.values():
            b.set_active(False)

    def use(self, op: cs.Operation) -> None:
        if self.session is None:
            return
        # omens only travel with operations they affect
        op = cs.Operation(op.kind, op.currency, tuple(o for o in op.omens if op.kind in cs.OMEN_RULES[o]),
                          op.target, op.index, op.values)
        reason = self.session.validate(op)
        if reason:
            self.show_notice(f"{op.label}: {reason}", "warning")
            return
        if self.session.item.locked and self.foresee_switch.get_active() and op.kind not in cs.FREE_KINDS \
                and op.kind != "lock":
            try:
                self.preview_outcome = self.session.preview(op)
                self.preview_op = op
            except cs.Ineligible as exc:
                self.show_notice(exc.reason, "warning")
                return
            self.preview_item.set_item(cs.card_data(self.preview_outcome.item))
            self.preview_msg.set_text(f"{op.label}: {self.preview_outcome.message}")
            self.preview_card.set_visible(True)
            return
        times = int(self.repeat.get_value())
        try:
            if times > 1 and op.kind not in ("lock", "choose", "reveal", "skill") \
                    and not op.kind.startswith("manual_"):
                steps = self.session.repeat(op, times)
                msg = f"{op.label} ×{len(steps)}: {steps[-1].message}"
            else:
                step = self.session.apply(op)
                msg = f"{op.label}: {step.message}"
        except cs.Ineligible as exc:
            self.show_notice(f"{op.label}: {exc.reason}", "warning")
            return
        if op.omens:
            for name in op.omens:
                if name in self.omen_buttons:
                    self.omen_buttons[name].set_active(False)
        self._clear_preview()
        self.show_notice(msg, "info")
        self.refresh()

    def _commit_preview(self) -> None:
        if self.preview_op is None:
            return
        op = self.preview_op
        self.foresee_switch.set_active(False)
        self.repeat.set_value(1)
        self.use(op)

    def _clear_preview(self) -> None:
        self.preview_outcome = None
        self.preview_op = None
        if hasattr(self, "preview_card"):
            self.preview_card.set_visible(False)

    def _use_picker(self, dd) -> None:
        value = dd.get_value()
        if not value:
            self.show_notice("Pick an entry from the list first", "warning")
            return
        if dd is self.skill_dd:
            self.use(cs.Operation("skill", target=value))
        elif dd is self.alloy_dd:
            if self.selected_mod is None:
                self.show_notice("Select the guaranteed modifier in the Modifier pool tab first", "warning")
                self.tabs.set_value("pool")
                return
            self.use(cs.Operation("alloy", value, self._omens(), target=self.selected_mod.id))
        else:
            self.use(cs.currency_op(value, self._omens()))

    def _manual_add(self) -> None:
        if self.selected_mod is None:
            self.show_notice("Select a modifier in the pool first", "warning")
            return
        self.use(cs.Operation("manual_add", target=self.selected_mod.id))

    # ---- history navigation
    def _undo(self) -> None:
        if self.session and self.session.steps[self.session.current].parent is not None:
            self.session.goto(self.session.steps[self.session.current].parent)
            self._after_nav()

    def _redo(self) -> None:
        if not self.session:
            return
        kids = self.session.children(self.session.current)
        if kids:
            self.session.goto(max(kids, key=lambda s: s.id).id)
            self._after_nav()

    def _goto_spin(self) -> None:
        if not self.session:
            return
        path = self.session.path(self.session.head().id)
        index = int(self.goto_spin.get_value())
        if 0 <= index < len(path):
            self.session.goto(path[index].id)
            self._after_nav()

    def _history_activated(self, _list, row) -> None:
        step_id = getattr(row, "step_id", None)
        if step_id is not None and self.session:
            self.session.goto(step_id)
            self._after_nav()

    def _after_nav(self) -> None:
        self._clear_preview()
        self.show_notice(f"Now at step {self.session.depth(self.session.current)}. Using currency here starts a "
                         "branch; the later steps stay available under Branches.", "info")
        self.refresh()

    # ---- refresh
    def refresh(self) -> None:
        if self.session is None:
            return
        item = self.session.item
        depth = self.session.depth(self.session.current)
        self.step_label.set_text(f"Step {depth}" + (" of " + str(self.session.depth(self.session.head().id))
                                                    if self.session.head().id != self.session.current else ""))
        self.foresee_badge.set_visible(item.locked)
        self.foresee_switch.set_visible(item.locked)
        self.foresee_label.set_visible(item.locked)
        if not item.locked:
            self.foresee_switch.set_active(False)
        self.card.set_item(cs.card_data(item))
        self._refresh_reveal(item)
        self._refresh_mods(item)
        ui.clear(self.tips_box)
        for tip in cs.tips(item):
            self.tips_box.append(ui.label("• " + tip, "mt-muted", wrap=True))
        self._update_currency_state()
        self.refresh_pool()
        self._refresh_history()
        self._refresh_sim_targets()
        self.refresh_costs()

    def _refresh_reveal(self, item: cs.CraftItem) -> None:
        ui.clear(self.reveal_box)
        self.reveal_card.set_visible(bool(item.reveal_options) or bool(item.unrevealed))
        if item.reveal_options:
            for i, mod_id in enumerate(item.reveal_options):
                mod = gd.mod(mod_id)
                btn = ui.button(mod.text, lambda i=i: self.use(cs.Operation("choose", index=i)))
                btn.set_tooltip_text(f"{mod.name} · level {mod.level}")
                self.reveal_box.append(btn)
            if item.reveal_rerolls:
                self.reveal_box.append(ui.button("Reroll options (Omen of Abyssal Echoes)",
                                                 lambda: self.use(cs.Operation("reroll_reveal")), kind="flat"))
        elif item.unrevealed:
            self.reveal_box.append(ui.label(f"{len(item.unrevealed)} unrevealed modifier(s). Revealing offers "
                                            f"{cs.REVEAL_CHOICES} options (Well of Souls).", "mt-muted", wrap=True))
            self.reveal_box.append(ui.button("Reveal", lambda: self.use(cs.Operation("reveal")), kind="primary"))

    def _refresh_mods(self, item: cs.CraftItem) -> None:
        ui.clear(self.mods_box)
        if not item.explicits:
            self.mods_box.append(ui.label("No explicit modifiers yet.", "mt-dim"))
        for i, rolled in enumerate(item.explicits):
            row = ui.hbox(6)
            css = {"fractured": "mt-gold", "desecrated": "mt-dim"}.get(rolled.kind, "")
            text = ui.label(rolled.text, css, wrap=True)
            text.set_hexpand(True)
            tier = cs._tier(rolled.mod_id, item.base_id) if rolled.mod_id else None
            row.append(ui.badge(rolled.affix[0].upper() + (f"{tier}" if tier else ""),
                                "accent" if rolled.fractured else "neutral",
                                tooltip=f"{rolled.affix.title()}" + (f", tier {tier}" if tier else "")
                                + (", fractured" if rolled.fractured else "")
                                + (", desecrated" if rolled.desecrated else "")))
            row.append(text)
            if not rolled.unrevealed and rolled.mod and rolled.mod.has_range:
                row.append(self._values_button(i, rolled))
            ff = ui.icon_button("view-pin-symbolic", lambda i=i: self.use(cs.Operation("force_fracture", index=i)),
                                "Force Fracture this modifier (uses a Fracturing Orb)", small=True)
            ff.set_sensitive(self.session.validate(cs.Operation("force_fracture", index=i)) is None)
            row.append(ff)
            rm = ui.icon_button("edit-delete-symbolic", lambda i=i: self.use(cs.Operation("manual_remove", index=i)),
                                "Remove (manual edit, no currency)", small=True)
            row.append(rm)
            self.mods_box.append(row)

    def _values_button(self, index: int, rolled: cs.RolledMod) -> Gtk.Widget:
        btn = Gtk.MenuButton(icon_name="document-edit-symbolic")
        btn.add_css_class("flat")
        btn.set_tooltip_text("Set the rolled values (manual edit)")
        pop = Gtk.Popover()
        box = ui.vbox(8, margin=10)
        box.append(ui.label(rolled.mod.text, "mt-muted", wrap=True, max_chars=40))
        spins = []
        for (low, high), value in zip(rolled.mod.ranges, rolled.values):
            lo, hi = min(low, high), max(low, high)
            integer = float(lo).is_integer() and float(hi).is_integer()
            spin = Gtk.SpinButton.new_with_range(lo, hi, 1 if integer else 0.01)
            spin.set_digits(0 if integer else 2)
            spin.set_value(float(value))
            spins.append(spin)
            line = ui.hbox(6)
            line.append(ui.label(f"{ui.format_number(lo)} – {ui.format_number(hi)}", "mt-dim"))
            line.append(spin)
            box.append(line)

        def apply():
            pop.popdown()
            self.use(cs.Operation("manual_values", index=index, values=tuple(s.get_value() for s in spins)))

        box.append(ui.button("Apply", apply, kind="primary", small=True))
        pop.set_child(box)
        btn.set_popover(pop)
        return btn

    def _fill_pickers(self) -> None:
        item = self.session.item
        base = item.base
        ess = [(e.name, e.name) for e in gd.essences()
               if (not e.mods and e.type == "Abyss") or (e.mods and gd.essence_mod(e, base) is not None)]
        self.essence_dd.set_options([("", "—")] + ess, 0)
        bones = [(i.name, i.name) for i in gd.items("currency") if cs.bone_slot(i.name)
                 and cs._bone_fits(cs.bone_slot(i.name), base)]
        self.bone_dd.set_options([("", "—")] + bones, 0)
        cats = [(c.name, c.name) for c in gd.catalysts()] if base.cls in ("Ring", "Amulet") else []
        self.catalyst_dd.set_options([("", "—")] + cats, 0)
        augs = []
        if cs.is_socketable(base):
            for a in gd.augments():
                if a.kind in ("rune", "soul_core") and gd.augment_effect(a, base) is not None:
                    augs.append((a.name, a.name))
        self.augment_dd.set_options([("", "—")] + augs, 0)
        alloys = [(i.name, i.name) for i in gd.items("currency") if i.name.endswith("Alloy")]
        self.alloy_dd.set_options([("", "—")] + alloys, 0)
        skills = [(n, n) for n in cs.granted_skill_choices(base)]
        self.skill_dd.set_options([("", "—")] + skills, 0)
        for dd, options in ((self.essence_dd, ess), (self.bone_dd, bones), (self.catalyst_dd, cats),
                            (self.augment_dd, augs), (self.alloy_dd, alloys), (self.skill_dd, skills)):
            dd.row.set_visible(bool(options))

    def _update_currency_state(self) -> None:
        if self.session is None:
            return
        item = self.session.item
        omens = self._omens()
        for name, btn in self.currency_buttons.items():
            op = cs.currency_op(name)
            op = cs.Operation(op.kind, op.currency, tuple(o for o in omens if op.kind in cs.OMEN_RULES[o]))
            reason = cs.validate(item, op)
            entry = gd.find_item(name)
            desc = entry.description.strip() if entry else ""
            rule = cs.CURRENCY_RULES.get(name, ("", 0))[1]
            extra = f"\nMinimum modifier level {rule} (simulator rule)" if rule else ""
            btn.set_sensitive(reason is None)
            btn.set_tooltip_text(f"{name}\n{desc}{extra}" + (f"\n\nNot now: {reason}" if reason else ""))
        for dd, btn in ((self.essence_dd, self.essence_btn), (self.bone_dd, self.bone_btn),
                        (self.catalyst_dd, self.catalyst_btn), (self.augment_dd, self.augment_btn)):
            value = dd.get_value()
            reason = None if not value else cs.validate(item, cs.currency_op(value, omens))
            btn.set_sensitive(bool(value) and reason is None)
            btn.set_tooltip_text(reason or "")
        for name, toggle in self.omen_buttons.items():
            toggle.set_visible(True)

    def refresh_pool(self) -> None:
        if self.session is None or not hasattr(self, "pool_table"):
            return
        item = self.session.item
        side = self.pool_side.value
        weights = self.session.weights
        probe = item if item.rarity in ("Magic", "Rare") else cs.replace(item, rarity="Magic")
        if side == "desecrated":
            mods = []
            for s in ("prefix", "suffix"):
                try:
                    mods.extend(gd.eligible_mods(item.base, item.item_level, s, domain="desecrated"))
                except (KeyError, LookupError):
                    pass
            entries = [cs.PoolEntry(m, m.affix or "prefix", cs._tier(m.id, item.base_id), 1.0, 1 / max(1, len(mods)))
                       for m in mods]
        else:
            entries = cs.mod_pool(probe, None if side == "all" else side, weights=weights,
                                  include_blocked=self.pool_blocked.get_active())
        needle = (self.pool_search.get_text() or "").casefold()
        rows = []
        for e in entries:
            if needle and needle not in e.mod.text.casefold() and needle not in e.mod.name.casefold():
                continue
            rows.append({"affix": e.affix.title(), "text": e.mod.text, "tier": e.tier, "level": e.mod.level,
                         "weight": e.weight if not e.blocked else None, "chance": e.chance or None,
                         "status": e.blocked or "Can roll", "mod": e.mod,
                         "tip": f"{e.mod.name} ({e.mod.id})\nGroup: {', '.join(e.mod.groups)}\n"
                                f"Tags: {', '.join(e.mod.tags) or '—'}" + (f"\n{e.blocked}" if e.blocked else "")})
        self.pool_table.set_rows(rows)
        summary = cs.pool_summary(probe, weights=weights)
        mode = ("estimated tier weights (assumption)" if weights == "estimated" else "uniform weights")
        cat = f" Catalyst: {item.catalyst} {item.quality}%." if item.catalyst else ""
        self.pool_info.set_text(
            f"iLvl {item.item_level} {item.base.name}: {summary['prefix']['rollable']} prefix / "
            f"{summary['suffix']['rollable']} suffix tiers can roll now. Chances use {mode}; the client data "
            f"only marks modifiers as eligible.{cat}")

    def _pool_selected(self, row) -> None:
        if row is None:
            return
        self.selected_mod = row["mod"]
        self.pool_sel_label.set_text(f"Selected: {row['text']}")

    def _refresh_history(self) -> None:
        ui.clear(self.history_list)
        session = self.session
        head = session.head()
        path = session.path(head.id)
        self.step_note.set_text(session.steps[session.current].note)
        current_depth = session.depth(session.current)
        self.goto_spin.set_range(0, max(0, len(path) - 1))
        self.goto_spin.set_value(current_depth)
        depth = 0
        for group in cs.group_steps(path):
            row = Gtk.ListBoxRow()
            row.step_id = group.last.id
            box = ui.hbox(10, margin=6)
            first_depth = depth
            depth += len(group.steps)
            label_depth = first_depth if len(group.steps) == 1 else f"{first_depth}–{depth - 1}"
            num = ui.label(str(label_depth), "mt-numeric mt-gold")
            num.set_size_request(48, -1)
            box.append(num)
            col = ui.vbox(2)
            col.set_hexpand(True)
            col.append(ui.label(group.label, None, ellipsize=True))
            for step in group.steps:
                if step.note:
                    col.append(ui.label(step.note, "mt-gold", wrap=True))
            col.append(ui.label(group.last.message, "mt-muted", wrap=True))
            box.append(col)
            mats = cs.materials_of(group.steps)
            if mats:
                box.append(ui.label(", ".join(f"{q}× {n}" for n, q in mats.items()), "mt-dim", max_chars=28,
                                    ellipsize=True))
            ids = {s.id for s in group.steps}
            if session.current in ids:
                box.append(ui.badge("current", "accent"))
            elif first_depth > current_depth:
                col.add_css_class("mt-dim")
            row.set_child(box)
            row.set_tooltip_text("Click to go to this step")
            self.history_list.append(row)
        ui.clear(self.branch_box)
        branches = session.branches()
        if not branches:
            self.branch_box.append(ui.label("No other branches.", "mt-dim"))
        for b in branches:
            line = ui.hbox(8)
            leaf = session.steps[b.leaf]
            line.append(ui.label(f"From step {session.depth(b.fork)}: {b.length} step(s), ends with "
                                 f"{leaf.label}", "mt-muted", wrap=True, hexpand=True))
            line.append(ui.button("Open", lambda leaf_id=b.leaf: (session.goto(leaf_id), self._after_nav()),
                                  small=True))
            self.branch_box.append(line)

    # ---- simulation
    def _refresh_sim_targets(self) -> None:
        item = self.session.item
        probe = item if item.rarity == "Rare" else cs.replace(item, rarity="Rare")
        families = {}
        for e in cs.mod_pool(probe, include_blocked=True):
            families.setdefault(e.family, e.mod.template or e.mod.text)
        for rolled in item.explicits:
            if rolled.mod:
                families.setdefault(rolled.mod.type, rolled.mod.template or rolled.mod.text)
        current = self.sim_target.get_value()
        options = [("", "No target")] + sorted(families.items(), key=lambda kv: kv[1])
        index = next((i for i, (k, _v) in enumerate(options) if k == current), 0)
        self.sim_target.set_options(options, index)

    def _sim_params(self):
        name = self.sim_op.get_value()
        omens = self._omens() if self.sim_omens.get_active() else ()
        op = cs.currency_op(name)
        op = cs.Operation(op.kind, op.currency, tuple(o for o in omens if op.kind in cs.OMEN_RULES[o]))
        family = self.sim_target.get_value()
        tier = int(self.sim_tier.get_value()) or None
        target = cs.target_family(family, max_tier=tier, min_roll=self.sim_roll.get_value_as_int() or None) if family else None
        return op, family, target

    def cancel_trials(self):
        self.trial_token.cancel()
        self.trial_result = None
        self.trial_accept.set_sensitive(False)
        self.trial_status.set_text("Cancelled")

    def run_trials(self):
        op, family, target = self._sim_params()
        if not target:
            self.show_notice("Select a target modifier.", "warning")
            return
        source = self.session
        step = source.current
        item, weights = source.item, source.weights
        trials, cap = self.trials_count.get_value_as_int(), self.trial_cap.get_value_as_int()
        ticket = self.trial_token.renew().ticket()
        self.trial_result = None
        self.trial_accept.set_sensitive(False)
        self.trial_status.set_text(f"Running {trials} independent trials, up to {cap} orbs each…")
        def done(result):
            hits, median, example = result
            message = f"{hits}/{trials} reached the target within {cap} attempts."
            if example:
                message += f" Median among successes: {median:g} orbs. Example run: {example.current} orbs."
                self.trial_result = (source, step, example)
                self.trial_accept.set_sensitive(True)
            self.trial_status.set_text(message)
        run_bg(lambda: cs.target_trials(item, op, target, trials, cap, seed=cs.new_seed(), weights=weights,
                                         cancelled=lambda: not ticket.valid),
               done, lambda error: self.trial_status.set_text(str(error)), token=self.trial_token)

    def accept_trials(self):
        if not self.trial_result:
            return
        session, step, example = self.trial_result
        if session is not self.session or session.current != step or example.weights != session.weights:
            self.show_notice("The craft changed. Run the trials again.", "warning")
            return
        session.accept_trial(example)
        self.trial_result = None
        self.trial_accept.set_sensitive(False)
        self.trial_status.set_text("Example run added to history and material costs.")
        self.refresh()

    def run_simulation(self) -> None:
        if self.session is None:
            return
        op, family, target = self._sim_params()
        attempts = int(self.sim_attempts.get_value())
        item = self.session.item
        reason = cs.validate(item, op)
        if reason:
            self.sim_states.show_error("Cannot simulate", f"{op.label}: {reason}")
            return
        self.sim_states.show_loading(f"Simulating {attempts} × {op.label}…")
        self.sim_run.set_sensitive(False)
        ticket = self.sim_token.renew().ticket()
        seed = cs.derive_seed(self.session.root_seed, 10_000_000 + self.session.counter)
        weights = self.session.weights

        def work():
            return cs.simulate(item, op, attempts, seed=seed, target=target, weights=weights,
                               should_stop=lambda: not ticket.valid)

        run_bg(work, lambda r: self._sim_done(r, family), self._sim_failed, token=self.sim_token)

    def _sim_failed(self, exc) -> None:
        self.sim_run.set_sensitive(True)
        self.sim_states.show_error("Simulation failed", str(exc), on_retry=self.run_simulation)

    def _sim_done(self, result: cs.SimResult, family: str) -> None:
        self.sim_run.set_sensitive(True)
        self.sim_tiles["done"].update(ui.format_number(result.completed))
        self.sim_tiles["hits"].update(ui.format_number(result.hits) if family else ui.DASH)
        self.sim_tiles["rate"].update(ui.format_percent(result.hit_rate, 2, ratio=True) if family else ui.DASH)
        self.sim_tiles["expect"].update(ui.format_number(result.expected_attempts, 1) if family and
                                        result.expected_attempts else ui.DASH)
        per_attempt = cost_report({k: v / max(1, result.completed) for k, v in result.materials.items()},
                                  self.pricer)
        exp_cost = None
        if family and result.expected_attempts and per_attempt.complete and per_attempt.lines:
            exp_cost = per_attempt.total * result.expected_attempts
        self.sim_tiles["cost"].update(fmt_ex(exp_cost),
                                      note=("price missing" if not per_attempt.complete else None))
        notes = [f"{'Chained' if result.chained else 'Independent'} attempts, {result.op.label}."]
        if result.first_hit:
            notes.append(f"First hit at attempt {result.first_hit}.")
        elif family:
            notes.append("The target never appeared.")
        if result.stopped:
            notes.append(f"Stopped early: {result.stopped}.")
        notes.append("Probabilities follow the selected weight mode (estimates, not official odds).")
        self.sim_note.set_text(" ".join(notes))
        top = sorted(result.family_counts.items(), key=lambda kv: -kv[1])[:12]
        self.sim_chart.set_items([(result.family_labels.get(k, k).replace("\n", " / ")[:48], v) for k, v in top])
        self.tier_chart.set_items([(f"T{t}", n) for t, n in sorted(result.tier_counts.items())])
        self.sim_states.show_content()

    def craft_until(self) -> None:
        if self.session is None:
            return
        op, family, target = self._sim_params()
        if target is None:
            self.show_notice("Pick a target modifier first", "warning")
            return
        if target(self.session.item):
            self.show_notice("The item already has the target modifier", "info")
            return
        times = max(1, int(self.repeat.get_value()))
        times = cs.MAX_REPEAT if times == 1 else times
        try:
            steps = self.session.repeat(op, times, stop=target)
        except cs.Ineligible as exc:
            self.show_notice(f"{op.label}: {exc.reason}", "warning")
            return
        hit = target(self.session.item)
        self.show_notice(f"{op.label} ×{len(steps)}: " + ("target reached." if hit else "target not reached."),
                         "success" if hit else "warning")
        self.refresh()

    # ---- costs
    def _refresh_prices(self) -> None:
        if self.pricer.engine is None:
            self.pricer.error = ""
            self.pricer.ensure(self.refresh_costs)
            return
        self.cost_banner.set_busy(True)

        def done(report):
            self.cost_banner.set_busy(False)
            self.refresh_costs()
            if not report.ok:
                source, fetched = self.pricer.status()
                self.cost_banner.set_state("cache" if source == "none" else source, fetched, error=report.message)

        def failed(exc):
            self.cost_banner.set_busy(False)
            source, fetched = self.pricer.status()
            self.cost_banner.set_state("cache" if source == "none" else source, fetched, error=str(exc))

        engine = self.pricer.engine
        run_bg(lambda: engine.refresh(None), done, failed)

    def refresh_costs(self) -> None:
        if self.session is None or not hasattr(self, "cost_table"):
            return
        source, fetched = self.pricer.status()
        if self.pricer.engine is None and not self.pricer.error:
            self.cost_banner.set_state("cache", None, error="Loading prices…")
        elif self.pricer.error:
            self.cost_banner.set_state("cache", None, error=f"Prices unavailable: {self.pricer.error}")
        elif source == "none":
            self.cost_banner.set_state("cache", None, error="No price data for this league yet")
        else:
            self.cost_banner.set_state(source, fetched)
        report = cost_report(self.session.materials(), self.pricer)
        self.cost_table.set_rows([{"name": l.name, "qty": l.quantity, "unit": l.unit, "total": l.total,
                                   "source": l.source if l.unit is not None else "no price"} for l in report.lines])
        self.cost_total.update(fmt_ex(report.total if report.lines and report.total else None))
        rate = self.pricer.divine_rate()
        self.cost_div.update(ui.format_currency(report.total / rate, "div", decimals=2)
                             if rate and report.total else ui.DASH)
        self.cost_missing.update(str(len(report.missing)), note=", ".join(report.missing[:3]) or None)

    # ---- saves
    def save(self) -> None:
        if self.session is None:
            return
        if not self._db_ok:
            self.show_notice(f"Saving is unavailable: {self._db_error}", "error")
            return
        data = json.dumps(self.session.to_dict())
        item = self.session.item
        name = self.session.title or f"{item.display_name} ({item.base.name})"
        now = time.time()
        try:
            with self.ctx.db:
                if self.save_id is not None:
                    self.ctx.db.execute("UPDATE crafting_saves SET name=?, base=?, updated_at=?, data=? WHERE id=?",
                                        (name, item.base.name, now, data, self.save_id))
                else:
                    cur = self.ctx.db.execute("INSERT INTO crafting_saves(name, base, created_at, updated_at, data)"
                                              " VALUES (?,?,?,?,?)", (name, item.base.name, now, now, data))
                    self.save_id = cur.lastrowid
        except Exception as exc:  # noqa: BLE001
            self.show_notice(f"Could not save: {exc}", "error")
            return
        ui.toast(self, f"Saved “{name}”", "success")

    def _fill_saves(self) -> None:
        box = ui.vbox(6, margin=10)
        box.set_size_request(360, -1)
        box.append(ui.label("Saved crafts", "mt-h3"))
        rows = []
        if self._db_ok:
            try:
                rows = self.ctx.db.execute("SELECT id, name, base, updated_at FROM crafting_saves "
                                           "ORDER BY updated_at DESC LIMIT 50").fetchall()
            except Exception as exc:  # noqa: BLE001
                box.append(ui.label(f"Cannot read saves: {exc}", "mt-down", wrap=True))
        if not rows:
            box.append(ui.label("Nothing saved yet. Use Save to keep the whole craft tree.", "mt-muted", wrap=True))
        for sid, name, base, updated in rows:
            line = ui.hbox(6)
            col = ui.vbox(0)
            col.set_hexpand(True)
            col.append(ui.label(name, "mt-strong", ellipsize=True))
            col.append(ui.label(f"{base} · {ui.format_since(updated)}", "mt-dim"))
            line.append(col)
            line.append(ui.button("Open", lambda sid=sid: self._open_save(sid), small=True))
            line.append(ui.icon_button("edit-delete-symbolic", lambda sid=sid: self._delete_save(sid), "Delete",
                                       small=True))
            box.append(line)
        self.saves_pop.set_child(ui.scrolled(box, max_height=420))

    def _open_save(self, sid: int) -> None:
        self.saves_pop.popdown()
        row = self.ctx.db.execute("SELECT data FROM crafting_saves WHERE id=?", (sid,)).fetchone()
        if not row:
            self.show_notice("That save no longer exists", "warning")
            return
        try:
            session = cs.CraftSession.from_dict(json.loads(row[0]))
        except (cs.HistoryError, ValueError) as exc:
            self.show_notice(f"Could not open the save: {exc}", "error")
            return
        self.set_session(session)
        self.save_id = sid
        self.show_notice("Opened a saved craft.", "success")

    def _delete_save(self, sid: int) -> None:
        def go():
            with self.ctx.db:
                self.ctx.db.execute("DELETE FROM crafting_saves WHERE id=?", (sid,))
            if self.save_id == sid:
                self.save_id = None
            self._fill_saves()
        self.saves_pop.popdown()
        ui.confirm(self, "Delete saved craft?", "The saved tree is removed from this computer.", go,
                   confirm_label="Delete", destructive=True)

    # ---- publish
    def publish_dialog(self) -> None:
        if self.session is None:
            return
        if len(self.session.path()) < 2:
            self.show_notice("Use at least one currency before publishing a craft", "warning")
            return
        PublishDialog(self).present()


class PublishDialog(Gtk.Window):
    def __init__(self, page: CraftingPage):
        super().__init__(title="Publish craft", modal=True)
        root = page.get_root()
        if isinstance(root, Gtk.Window):
            self.set_transient_for(root)
        self.page = page
        session = page.session
        item = session.item
        self.set_default_size(520, -1)
        box = ui.vbox(12, margin=18)
        box.append(ui.heading("Publish to Community Crafts", 2))
        from core import community
        self.backend = community.get_backend(page.ctx.db)
        status = self.backend.status()
        box.append(ui.Banner(status.detail or status.name, "info"))
        self.title_entry = Gtk.Entry(text=session.title or f"{item.base.name} craft")
        cats = list(cs.CRAFT_CATEGORIES)
        self.category = ui.dropdown(cats, cs.craft_category(item.base))
        self.league = Gtk.Entry(text=page.pricer.league() or "Standard")
        self.notes = Gtk.TextView()
        self.notes.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.notes.get_buffer().set_text(session.notes or "")
        box.append(ui.form_row("Title", self.title_entry, expand_control=True))
        box.append(ui.form_row("Category", self.category))
        box.append(ui.form_row("League", self.league))
        box.append(ui.label("Author notes", "mt-muted"))
        box.append(ui.scrolled(self.notes, min_height=90, css="mt-textframe"))
        steps = len(session.path()) - 1
        extra = f" Branch of craft {session.parent_craft_id} (credited)." if session.parent_craft_id else ""
        box.append(ui.caption(f"Publishes the current line: {steps} step(s), materials and current prices.{extra}",
                              wrap=True))
        self.error = ui.Banner("", "error")
        self.error.set_visible(False)
        box.append(self.error)
        if self.backend.session() is None:
            self.name_entry = Gtk.Entry(placeholder_text="Profile name")
            box.append(ui.form_row("Local profile", self.name_entry,
                                   hint="Not signed in: a local profile is created on this computer"))
        else:
            self.name_entry = None
        row = ui.hbox(8)
        row.set_halign(Gtk.Align.END)
        row.append(ui.button("Cancel", self.close, kind="flat"))
        row.append(ui.button("Publish", self.publish, kind="primary"))
        box.append(row)
        self.set_child(box)

    def publish(self) -> None:
        from core import community
        page, session = self.page, self.page.session
        buf = self.notes.get_buffer()
        notes = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        title = self.title_entry.get_text().strip()
        session.title, session.notes = title, notes
        try:
            if self.backend.session() is None:
                name = (self.name_entry.get_text().strip() if self.name_entry else "") or "Exile"
                self.backend.sign_in(name=name)
            payload = cs.history_payload(session)
            report = cost_report(session.materials(), page.pricer)
            data = {"title": title, "category": self.category.get_value(), "league": self.league.get_text().strip(),
                    "notes": notes, "material_costs": cs.material_costs_payload(report), **payload}
            if session.parent_craft_id:
                data["parent_craft_id"] = session.parent_craft_id
                data["branched_from_step"] = session.branched_from_step
            craft = community.publish(self.backend, community.Drafts(page.ctx.db), "craft", data)
        except community.CommunityError as exc:
            kept = " The draft is kept and can be published again." if getattr(exc, "draft_id", None) else ""
            self.error.update(f"{exc}{kept}", kind="error")
            self.error.set_visible(True)
            return
        self.close()
        ui.toast(page, f"Published “{craft.title}”", "success")


# ---------------------------------------------------------------------------------------------------------
# Community Crafts page
# ---------------------------------------------------------------------------------------------------------

class StarRating(Gtk.Box):
    """Five stars; hovering previews the rating, clicking rates."""

    def __init__(self, on_rate: Callable[[int], None]):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self.on_rate = on_rate
        self.value = 0
        self.buttons = []
        for i in range(1, 6):
            btn = Gtk.Button(label="☆")
            btn.add_css_class("flat")
            btn.set_tooltip_text(f"Rate {i} star{'s' if i > 1 else ''}")
            btn.connect("clicked", lambda _b, i=i: self.on_rate(i))
            motion = Gtk.EventControllerMotion()
            motion.connect("enter", lambda *_a, i=i: self._show(i))
            motion.connect("leave", lambda *_a: self._show(self.value))
            btn.add_controller(motion)
            self.buttons.append(btn)
            self.append(btn)

    def set_value(self, value: int, sensitive: bool = True) -> None:
        self.value = int(value or 0)
        self._show(self.value)
        for b in self.buttons:
            b.set_sensitive(sensitive)

    def _show(self, n: int) -> None:
        for i, b in enumerate(self.buttons, start=1):
            b.set_label("★" if i <= n else "☆")
            if i <= n:
                b.add_css_class("mt-gold")
            else:
                b.remove_css_class("mt-gold")


class CommunityPage(Gtk.Box):
    def __init__(self, ctx):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self.pricer = Pricer.shared()
        self.selected = None
        self.replay_session: cs.CraftSession | None = None
        self.replay_report: cs.ReplayReport | None = None
        from core import community
        self.community = community
        try:
            self.backend = community.get_backend(ctx.db)
        except Exception as exc:  # noqa: BLE001
            self.backend = None
            page = ui.Page()
            page.add(ui.error_view("Community service unavailable", str(exc)))
            self.append(page)
            return

        self.search = ui.search_entry("Search title, base or author", lambda _t: self.reload(), width=260)
        self.category = ui.dropdown([("", "All categories")] + [(c, c) for c in cs.CRAFT_CATEGORIES], 0,
                                    lambda _v: self.reload(), width=180)
        self.sort = ui.SegmentedControl([("recent", "Recent"), ("rating", "Top rated"), ("title", "Title")], 0,
                                        lambda _v: self.reload())
        self.mine = Gtk.CheckButton(label="Mine")
        self.mine.connect("toggled", lambda *_: self.reload())
        toolbar = ui.Toolbar(self.search, self.category, self.sort, self.mine,
                             end=[ui.button("Import shared craft", self.import_dialog, icon_name="document-open-symbolic"),
                                  ui.button("Refresh", self.reload, icon_name="view-refresh-symbolic")])
        page = ui.Page(toolbar=toolbar)
        self.status_banner = ui.Banner("", "info")
        page.add(self.status_banner)
        self.table = ui.DataTable(
            [ui.Column("title", "Craft", expand=True),
             ui.Column("base", "Base", width=120),
             
             ui.Column("author", "Author", width=90),
             ui.Column("rating", "Rating", numeric=True, width=80,
                       format=lambda v: f"★ {v:.1f}" if v else ui.DASH),
             ui.Column("steps", "Steps", numeric=True, width=60)],
            sort=None, empty_text="No crafts match", on_select=self._select, single_click=True)
        self.list_states = ui.StateStack(self.table)
        self.detail_states = ui.StateStack(self._build_detail())
        self.detail_states.show_empty("Pick a craft", "Select a craft on the left to see its steps, materials and "
                                      "rating, replay it, or continue crafting from any step.",
                                      icon_name="view-list-symbolic")
        pane = ui.TwoPane(self.list_states, self.detail_states, side_width=500, side_scroll=False)
        pane.set_vexpand(True)
        page.add(pane)
        self.append(page)
        self.reload()
        self.pricer.ensure(lambda: self.selected and self._show(self.selected))

    # ---- list
    def _update_status(self) -> None:
        st = self.backend.status()
        if st.name == "local" or not st.configured:
            text = ("Local community library: crafts you publish and crafts others share with you as bundles "
                    "(Import shared craft). Ratings are this installation's own.")
            if st.configured and st.name != "local":
                text = st.detail
            self.status_banner.update(text, kind="info", detail=st.detail if st.name == "local" else None)
        else:
            self.status_banner.update(st.detail or f"Connected to {st.name}", kind="info")

    def reload(self) -> None:
        if self.backend is None:
            return
        self._update_status()
        query = self.search.get_text().strip()
        kwargs = {"category": self.category.get_value() or None, "sort": self.sort.value,
                  "mine": self.mine.get_active()}
        if kwargs["mine"] and self.backend.session() is None:
            self.list_states.show_empty("Not signed in", "Publish a craft to create your local profile.")
            return
        if not self.table.rows:
            self.list_states.show_loading("Loading crafts…")

        def work():
            return self.backend.search_crafts(query, **kwargs)

        if isinstance(self.backend, self.community.LocalBackend):
            try:
                self._loaded(work())
            except self.community.CommunityError as exc:
                self._failed(exc)
        else:
            run_bg(work, self._loaded, self._failed)

    def _loaded(self, crafts) -> None:
        rows = [{"title": c.title, "base": c.base_name, "category": c.category or "Other",
                 "author": c.author_name, "rating": c.rating if c.rating_count else None, "steps": len(c.steps),
                 "craft": c} for c in crafts]
        self.table.set_rows(rows)
        if rows:
            self.list_states.show_content()
        else:
            q = self.search.get_text().strip()
            self.list_states.show_empty("No crafts yet" if not q else "No crafts match",
                                        "Publish one from the Crafting Simulator or import a shared craft."
                                        if not q else f"Nothing matches “{q}”.",
                                        action=ui.button("Open Crafting Simulator",
                                                         lambda: self.ctx.open_tool("Crafting")))
        if self.selected is not None:
            fresh = next((r["craft"] for r in rows if r["craft"].id == self.selected.id), None)
            if fresh is not None:
                self._show(fresh)

    def _failed(self, exc) -> None:
        if self.table.rows:
            self.status_banner.update(f"Refresh failed, showing the last list: {exc}", kind="warning")
        else:
            self.list_states.show_error("Could not load crafts", str(exc), on_retry=self.reload)

    def _select(self, row) -> None:
        if row is not None:
            self._show(row["craft"])

    # ---- detail
    def _build_detail(self) -> Gtk.Widget:
        box = ui.vbox(12)
        self.d_title = ui.heading("", 2)
        self.d_meta = ui.label("", "mt-muted", wrap=True)
        self.d_badges = ui.hbox(6)
        rate_row = ui.hbox(8)
        self.stars = StarRating(self._rate)
        self.d_rating = ui.label("", "mt-muted")
        rate_row.append(self.stars)
        rate_row.append(self.d_rating)
        self.d_credits = ui.label("", "mt-caption", wrap=True)
        self.d_notes = ui.label("", "", wrap=True, selectable=True)
        self.d_replay_note = ui.Banner("", "info")
        actions = ui.hbox(8)
        self.share_btn = ui.CopyButton(lambda: self._share_text(), "Copy share text",
                                       tooltip="One line others can paste into Import shared craft")
        actions.append(ui.button("Open in simulator", self._open_full, icon_name="go-next-symbolic",
                                 tooltip="Load the full history (replay) into the Crafting Simulator"))
        actions.append(self.share_btn)
        actions.append(ui.button("Export file…", self._export_file, kind="flat"))
        self.delete_btn = ui.button("Delete", self._delete, kind="danger")
        actions.append(ui.spacer())
        actions.append(self.delete_btn)

        replay = ui.Card(title="Replay", subtitle="Step through the craft. Continue crafting branches from the "
                                                  "shown step and credits the author.")
        self.replay_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.replay_scale.set_digits(0)
        self.replay_scale.set_hexpand(True)
        self.replay_scale.connect("value-changed", lambda *_: self._replay_step())
        srow = ui.hbox(8)
        srow.append(ui.icon_button("go-previous-symbolic", lambda: self._nudge(-1), "Previous step"))
        srow.append(self.replay_scale)
        srow.append(ui.icon_button("go-next-symbolic", lambda: self._nudge(1), "Next step"))
        self.replay_label = ui.label("", "mt-strong", wrap=True)
        self.replay_card = ui.ItemCard(None, width=330)
        replay.add(srow)
        replay.add(self.replay_label)
        replay.add(self.replay_card)
        replay.add(ui.button("Continue crafting from this step", self._continue, kind="primary",
                             icon_name="media-playback-start-symbolic"))

        self.mat_table = ui.DataTable(
            [ui.Column("name", "Material", expand=True), ui.Column("qty", "Qty", numeric=True, width=60),
             ui.Column("published", "At publish", numeric=True, width=100, format=fmt_ex),
             ui.Column("now", "Now", numeric=True, width=100, format=fmt_ex,
                       css=lambda r: "mt-down" if r["now"] is None else None)],
            empty_text="No materials recorded", compact=True, selectable=False)
        self.mat_note = ui.label("", "mt-caption", wrap=True)
        self.steps_list = Gtk.ListBox()
        self.steps_list.add_css_class("mt-list")
        self.steps_list.set_selection_mode(Gtk.SelectionMode.NONE)

        for w in (self.d_title, self.d_meta, self.d_badges, rate_row, self.d_credits):
            box.append(w)
        box.append(ui.Card(self.d_notes, title="Author notes"))
        box.append(actions)
        box.append(self.d_replay_note)
        box.append(replay)
        mats = ui.Card(self.mat_table, title="Materials", subtitle="Current league prices in Exalted Orbs")
        mats.add(self.mat_note)
        box.append(mats)
        box.append(ui.Card(self.steps_list, title="Steps"))
        return ui.scrolled(box)

    def _show(self, craft) -> None:
        self.selected = craft
        self.d_title.set_text(craft.title)
        when = ui.format_since(craft.created_at)
        origin = {"import": "shared with you", "remote": "community service"}.get(craft.origin, "local")
        self.d_meta.set_text(f"by {craft.author_name or 'unknown'} · {craft.base_name or '—'} · {when} · {origin}"
                             + (f" · {craft.league}" if craft.league else ""))
        ui.clear(self.d_badges)
        self.d_badges.append(ui.badge(craft.category or "Other", "accent"))
        self.d_badges.append(ui.badge(f"{len(craft.steps)} steps"))
        if craft.game_version:
            current = gd.revision().game_patch
            self.d_badges.append(ui.badge(f"Patch {craft.game_version}",
                                          "neutral" if craft.game_version == current else "warning",
                                          tooltip=None if craft.game_version == current else
                                          f"Made with game data {craft.game_version}; this build has {current}"))
        if craft.is_author:
            self.d_badges.append(ui.badge("Yours", "success"))
        can_rate = not craft.is_author
        self.stars.set_value(craft.my_rating or round(craft.rating or 0), sensitive=can_rate)
        self.d_rating.set_text((f"{craft.rating:.1f} from {craft.rating_count} rating(s)" if craft.rating_count
                                else "Not rated yet") + ("" if can_rate else " · you cannot rate your own craft"))
        credits = [f"{c.get('name') or 'unknown'}" for c in craft.credits or []]
        self.d_credits.set_text(("Builds on crafts by " + ", ".join(credits) + "."
                                 + (f" Branched after step {craft.branched_from_step}." if craft.branched_from_step
                                    is not None else "")) if credits else "")
        self.d_credits.set_visible(bool(credits))
        self.d_notes.set_text(craft.notes or "No notes.")
        self.delete_btn.set_visible(bool(craft.is_author))
        # replay
        try:
            self.replay_session, self.replay_report = cs.session_from_history(craft.base_item, craft.steps)
            self.d_replay_note.update(self.replay_report.summary,
                                      kind="success" if self.replay_report.exact else "warning")
            self.d_replay_note.set_visible(True)
        except (cs.HistoryError, KeyError, LookupError, TypeError, ValueError) as exc:
            self.replay_session, self.replay_report = None, None
            self.d_replay_note.update(f"This craft cannot be replayed here: {exc}", kind="error")
        n = len(craft.steps)
        self.replay_scale.set_range(0, max(1, n))
        self.replay_scale.set_value(n)
        self._replay_step()
        self._fill_materials(craft)
        self._fill_steps(craft)
        self.detail_states.show_content()

    def _fill_materials(self, craft) -> None:
        rows, missing = [], 0
        for m in craft.material_costs or []:
            name = m.get("name") if isinstance(m, dict) else None
            if not name:
                continue
            qty = int(m.get("quantity") or 0)
            now = self.pricer.price(name)
            now_total = now[0] * qty if now else None
            missing += now is None
            rows.append({"name": name, "qty": qty, "published": m.get("total"), "now": now_total})
        if not rows and self.replay_session is not None:
            for name, qty in self.replay_session.materials().items():
                now = self.pricer.price(name)
                missing += now is None
                rows.append({"name": name, "qty": qty, "published": None, "now": now[0] * qty if now else None})
        self.mat_table.set_rows(rows)
        known = sum(r["now"] for r in rows if r["now"] is not None)
        src, fetched = self.pricer.status()
        age = {"live": "live prices", "cache": "cached prices", "bundled": "bundled price snapshot"}.get(src,
                                                                                                      "no price data")
        when = f", {ui.format_since(fetched)}" if fetched else ""
        self.mat_note.set_text(f"Now: {fmt_ex(known) if rows else ui.DASH} known ({age}{when})."
                               + (f" {missing} material(s) without a current price are not counted." if missing
                                  else ""))

    def _fill_steps(self, craft) -> None:
        ui.clear(self.steps_list)
        for i, step in enumerate(craft.steps, start=1):
            if not isinstance(step, dict):
                continue
            row = ui.hbox(10, margin=4)
            row.append(ui.label(str(i), "mt-numeric mt-gold"))
            col = ui.vbox(0)
            col.set_hexpand(True)
            col.append(ui.label(step.get("label") or (step.get("op") or {}).get("kind", "?"), "mt-strong"))
            col.append(ui.label(step.get("message") or "", "mt-muted", wrap=True))
            row.append(col)
            self.steps_list.append(row)

    def _nudge(self, delta: int) -> None:
        self.replay_scale.set_value(self.replay_scale.get_value() + delta)

    def _replay_step(self) -> None:
        if self.replay_session is None:
            self.replay_card.set_item(None)
            self.replay_label.set_text("")
            return
        k = int(round(self.replay_scale.get_value()))
        path = self.replay_session.path()
        k = max(0, min(k, len(path) - 1))
        step = path[k]
        self.replay_label.set_text(f"Step {k}: {step.label}" + (f" — {step.message}" if step.message else ""))
        if step.note:
            self.replay_label.set_text(self.replay_label.get_text() + "\n" + step.note)
        self.replay_card.set_item(cs.card_data(step.item))

    def _rate(self, stars: int) -> None:
        if self.selected is None:
            return
        try:
            if self.backend.session() is None:
                self.backend.sign_in(name="Exile")
            craft = self.backend.rate_craft(self.selected.id, stars)
        except self.community.CommunityError as exc:
            ui.toast(self, str(exc), "error")
            return
        ui.toast(self, f"Rated {stars}★", "success")
        self.selected = craft
        self.reload()

    def _share_text(self) -> str:
        if self.selected is None:
            return ""
        try:
            return self.backend.export_text("craft", self.selected.id)
        except self.community.CommunityError as exc:
            ui.toast(self, str(exc), "error")
            return ""

    def _export_file(self) -> None:
        if self.selected is None:
            return
        dialog = Gtk.FileDialog(title="Export craft", initial_name=f"{self.selected.title or 'craft'}.json")

        def done(dlg, res):
            try:
                gfile = dlg.save_finish(res)
            except GLib.Error:
                return
            try:
                self.backend.export_file("craft", self.selected.id, gfile.get_path())
                ui.toast(self, "Exported", "success")
            except Exception as exc:  # noqa: BLE001
                ui.toast(self, f"Export failed: {exc}", "error")

        dialog.save(self.get_root(), None, done)

    def _delete(self) -> None:
        craft = self.selected
        if craft is None:
            return

        def go():
            try:
                self.backend.delete_craft(craft.id)
            except self.community.CommunityError as exc:
                ui.toast(self, str(exc), "error")
                return
            self.selected = None
            self.detail_states.show_empty("Craft deleted", "Branches made from it keep their credit line.")
            self.reload()

        ui.confirm(self, "Delete craft?", f"“{craft.title}” is removed from the library.", go,
                   confirm_label="Delete", destructive=True)

    def _open_full(self) -> None:
        if self.replay_session is None or self.selected is None:
            return
        session, _ = cs.session_from_history(self.selected.base_item, self.selected.steps)
        session.title = self.selected.title
        open_in_crafting(self.ctx, session, f"Replaying “{self.selected.title}” by {self.selected.author_name}. "
                         "Use History to step through it; using currency starts your own branch.")

    def _continue(self) -> None:
        craft = self.selected
        if craft is None or self.replay_session is None:
            return
        k = int(round(self.replay_scale.get_value()))
        try:
            payload = self.backend.branch_craft(craft.id, from_step=k)
            session, report = cs.session_from_history(payload["base_item"], payload["steps"])
        except (self.community.CommunityError, cs.HistoryError) as exc:
            ui.toast(self, str(exc), "error")
            return
        session.parent_craft_id = craft.id
        session.branched_from_step = k
        session.title = payload.get("title") or f"{craft.title} (branch)"
        session.credits = list(craft.credits or []) + [{"id": craft.author_id, "name": craft.author_name,
                                                        "craft_id": craft.id}]
        open_in_crafting(self.ctx, session, f"Continuing “{craft.title}” by {craft.author_name} from step {k}. "
                         "Publishing credits the original author.")

    # ---- import
    def import_dialog(self) -> None:
        win = Gtk.Window(title="Import shared craft", modal=True)
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            win.set_transient_for(root)
        win.set_default_size(520, -1)
        box = ui.vbox(12, margin=18)
        box.append(ui.heading("Import shared craft", 2))
        box.append(ui.label("Paste the share text (starts with POE2MT1:) or the JSON of an exported craft. "
                            "The checksum is verified before anything is stored.", "mt-muted", wrap=True))
        view = Gtk.TextView()
        view.set_wrap_mode(Gtk.WrapMode.CHAR)
        box.append(ui.scrolled(view, min_height=140, css="mt-textframe"))
        err = ui.Banner("", "error")
        err.set_visible(False)
        box.append(err)

        def go():
            buf = view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()
            if not text:
                err.update("Paste something first", kind="warning")
                err.set_visible(True)
                return
            try:
                result = self.backend.import_bundle(text)
            except self.community.CommunityError as exc:
                err.update(str(exc), kind="error")
                err.set_visible(True)
                return
            if result.kind != "craft":
                err.update(f"That is a {result.kind} bundle, not a craft. It was imported anyway; open the "
                           "matching tool to see it.", kind="warning")
                err.set_visible(True)
                return
            win.close()
            ui.toast(self, "Craft imported" if result.created else "Craft updated", "success")
            self.reload()
            try:
                self._show(self.backend.get_craft(result.id))
            except self.community.CommunityError:
                pass

        row = ui.hbox(8)
        row.set_halign(Gtk.Align.END)
        row.append(ui.button("Cancel", win.close, kind="flat"))
        row.append(ui.button("Import", go, kind="primary"))
        box.append(row)
        win.set_child(box)
        win.present()
