"""Settings (PLT-05 / AUX-11 / UI-04): every application preference in one destination.

Sections (as in the Windows Settings window: nav list + search, form pages): General, Hotkeys (editor
with conflict banner, backend status, rebinding via tools.keyboard.capture_binding), Selection wheel
(layout editor with live preview), Game installation (core.platform discovery, selection, custom prefix,
capability report), Economy & trade, AI assistant, Community service, Backup & restore (core.storage
archives), Data & cache, About.

"Hotkeys" and "Backup" are extra destinations that open the same page on that section.
GTK-free helpers at the top are tested in tests/test_shell.py.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

KEYS = ("Settings", "Hotkeys", "Backup")
DESTINATIONS = {
    "Settings": ("Settings", "Workspace", "gear", "League, hotkeys, wheel, game folder, backups and data"),
    "Hotkeys": ("Hotkeys", "Workspace", "grid", "Every global and in-app shortcut, with conflicts"),
    "Backup": ("Backup and restore", "Workspace", "chest", "Export and import settings, layouts and data"),
}

#: (id, title, icon, search keywords)
SECTIONS = (
    ("general", "General", "emblem-system-symbolic", "league private window close background tray tabs startup"),
    ("hotkeys", "Hotkeys", "input-keyboard-symbolic", "shortcut key binding conflict wheel hold toggle grab portal"),
    ("wheel", "Selection wheel", "view-app-grid-symbolic", "wheel sector ring layout shortcut order"),
    ("game", "Game installation", "applications-games-symbolic",
     "steam proton prefix wine heroic lutris filter folder client.txt capability overlay capture clipboard"),
    ("economy", "Economy & trade", "view-statistics-symbolic", "league price provider poe.ninja poe2scout trade refresh"),
    ("assistant", "AI assistant", "dialog-question-symbolic", "openrouter model api key prompt ai"),
    ("account", "Community service", "avatar-default-symbolic", "account service community backend remote url"),
    ("backup", "Backup & restore", "document-save-symbolic", "export import archive restore backup"),
    ("data", "Data & cache", "drive-harddisk-symbolic", "cache clear prune database pob runtime folder"),
    ("about", "About", "help-about-symbolic", "version paths diagnostics licence reference"),
)
SECTION_FOR_KEY = {"Settings": "general", "Hotkeys": "hotkeys", "Backup": "backup"}
_PENDING: dict = {"section": None}
_PAGES: list = []


# ======================================================================================= GTK-free

def search_sections(query: str, sections: Iterable[tuple] = SECTIONS) -> list[str]:
    """Section ids whose title or keywords contain every word of ``query`` (all when empty)."""
    words = [w for w in (query or "").casefold().split() if w]
    found = []
    for section_id, section_title, _icon, keywords in sections:
        haystack = f"{section_title} {keywords}".casefold()
        if all(w in haystack for w in words):
            found.append(section_id)
    return found


def format_bytes(size: Optional[float]) -> str:
    if size is None:
        return "—"
    size = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def dir_size(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def conflict_groups(conflicts: Iterable[Any]) -> list[dict]:
    """Conflicts as rows for the banner: {"severity", "detail", "ids"} with errors first."""
    rows = [{"severity": getattr(c, "severity", "warning"), "detail": str(getattr(c, "detail", c)),
             "ids": tuple(getattr(c, "command_ids", ()))} for c in conflicts]
    rows.sort(key=lambda r: (r["severity"] != "error", r["detail"]))
    return rows


def request_section(section: str) -> None:
    """Open ``section`` the next time a Settings page is shown (and switch open pages now)."""
    _PENDING["section"] = section
    for page in list(_PAGES):
        try:
            page.show_section(section)
        except Exception:
            pass


def build(ctx, key):
    page = _settings_page_class()(ctx, SECTION_FOR_KEY.get(key, "general"))
    _PAGES.append(page)
    return page


# ======================================================================================= GTK page

def _settings_page_class():
    from gi.repository import Gio, GLib, Gtk
    from core import ui, storage

    class SettingsPage(ui.Page):
        def __init__(self, ctx: Any, section: str):
            self.ctx = ctx
            self.app = ctx.app
            self.settings = storage.get_settings()
            self.search = ui.search_entry("Search settings…", self._filter, width=260)
            super().__init__(subtitle="Preferences are saved as you change them",
                             toolbar=ui.Toolbar(self.search))
            self._ready = False                      # ignore the ListBox's automatic first-row pick
            self.current = section
            self.nav = ui.NavList([], on_select=self._nav_pick)
            self.stack = Gtk.Stack(hexpand=True, vexpand=True)
            self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
            self.built: dict[str, Gtk.Widget] = {}
            self._fill_nav(self.visible_sections(""))
            self.add(ui.TwoPane(self.nav, self.stack, side_width=230))
            self.show_section(_PENDING.pop("section", None) or section)
            self.connect("map", self._on_map)

        # ---- navigation
        def visible_sections(self, text):
            ids = search_sections(text)
            if getattr(self.app, "interface_mode", "advanced") == "beginner":
                return [key for key in ids if key not in ("assistant", "account", "data")]
            return ids

        def _fill_nav(self, ids: list[str]) -> None:
            self.nav.clear_items()
            for section_id, section_title, icon, _kw in SECTIONS:
                if section_id in ids:
                    self.nav.add_item(section_id, section_title, icon_name=icon)

        def _filter(self, text: str) -> None:
            ids = self.visible_sections(text)
            self._fill_nav(ids)
            if ids:
                current = self.current
                self.show_section(current if current in ids else ids[0])

        def _nav_pick(self, section_id: str) -> None:
            if self._ready:
                self.show_section(section_id)

        def _on_map(self, *_):
            self._ready = False
            self._fill_nav(self.visible_sections(self.search.get_text()))
            pending = _PENDING.pop("section", None)
            self.show_section(pending or self.current)
            if not self._ready:
                GLib.timeout_add(300, self._arm)

        def _arm(self) -> bool:
            self._ready = True
            if self.nav.selected != self.current:
                self.nav.select(self.current)
            return False

        def show_section(self, section_id: str) -> None:
            if section_id not in self.visible_sections(""):
                section_id = "general"
            if section_id not in self.built:
                builder = getattr(self, "_build_" + section_id)
                try:
                    widget = builder()
                except Exception as exc:              # one broken section must not hide the others
                    import traceback
                    traceback.print_exc()
                    widget = ui.error_view("This section failed to open", repr(exc),
                                           on_retry=lambda s=section_id: self._rebuild(s))
                self.built[section_id] = widget
                self.stack.add_named(widget, section_id)
            self.stack.set_visible_child_name(section_id)
            self.current = section_id
            if self.nav.selected != section_id:
                self.nav.select(section_id)

        def _rebuild(self, section_id: str) -> None:
            widget = self.built.pop(section_id, None)
            if widget is not None:
                self.stack.remove(widget)
            self.show_section(section_id)

        @staticmethod
        def _header(title: str, subtitle: str) -> Gtk.Widget:
            return ui.section_header(title, subtitle)

        # ================================================================================ general
        def _build_general(self) -> Gtk.Widget:
            shell = self.settings.namespace("shell")
            workspace = self.settings.namespace("workspace")
            groups = [self._header("General", "League and basic application preferences.")]
            groups.append(ui.form_group(
                "Window",
                ui.switch_row("Keep running in the background when closed", shell.get_bool("close_to_background", False),
                              lambda v: self._set_close_to_background(v),
                              hint="Closing the window hides it; Ctrl+Space, the wheel and the dock icon bring it "
                                   "back. Use Menu → Quit to exit."),
                ui.switch_row("Start hidden", shell.get_bool("start_hidden", False),
                              lambda v: shell.set("start_hidden", v),
                              hint="Only with background mode: start without showing the window (for autostart)."),
                ui.switch_row("Restore workspace tabs on start", workspace.get_bool("restore_tabs", True),
                              lambda v: workspace.set("restore_tabs", v),
                              hint="Reopens your tabs and their back/forward history."),
            ))
            tray = ui.Banner("Tray icon: not available in this build", "neutral",
                             detail="GTK 4 has no StatusNotifier API. Background mode above is the replacement; "
                                    "a StatusNotifierItem adapter can plug in here once a D-Bus implementation "
                                    "is added (capability report: Game installation → Desktop capabilities).")
            groups.append(ui.form_group("Tray", tray))
            tour = ui.button("Take the tour again", lambda: self.ctx.open_tool("Onboarding"), icon_name="help-about-symbolic")
            groups.append(ui.form_group("Getting started", ui.form_row("First-run tour", tour,
                                                                       "Walks through the dashboard, wheel and hotkeys.")))
            league = ui.button("Change league", lambda: self.show_section("economy"), kind="link")
            groups.append(ui.form_group("League", ui.form_row("Price league", league,
                                                              "League and private leagues live under Economy & trade.")))
            return ui.form_page(*groups, max_width=820)

        def _set_close_to_background(self, value: bool) -> None:
            self.settings.namespace("shell").set("close_to_background", value)
            try:
                if not getattr(self.app, "game_session", False):
                    self.app.home.set_hide_on_close(bool(value))
            except Exception:
                pass

        # ================================================================================ hotkeys
        def _build_hotkeys(self) -> Gtk.Widget:
            self.hotkey_box = ui.vbox(14, margin=4)
            self.hotkey_rows: dict[str, Gtk.Widget] = {}
            scroller = ui.scrolled(self.hotkey_box)
            reg = self.ctx.registry
            if reg is not None:
                reg.subscribe(lambda _ids: GLib.idle_add(self._fill_hotkeys))
            hotkeys = getattr(self.app, "hotkeys", None)
            if hotkeys is not None:
                try:
                    hotkeys.subscribe_status(lambda *_: GLib.idle_add(self._fill_hotkeys))
                except Exception:
                    pass
            self._fill_hotkeys()
            return scroller

        def _fill_hotkeys(self) -> bool:
            box = self.hotkey_box
            ui.clear(box)
            self.hotkey_rows = {}
            box.append(self._header("Hotkeys", "Changes save immediately. Global shortcuts work over the game; "
                                               "in-app ones only inside OpenExile windows."))
            reg = self.ctx.registry
            if reg is None:
                box.append(ui.error_view("Command registry unavailable",
                                         self.app.service_errors.get("registry", "unknown error")))
                return False
            hotkeys = getattr(self.app, "hotkeys", None)
            if hotkeys is None:
                box.append(ui.Banner("Global shortcuts are not running", "warning",
                                     detail=self.app.service_errors.get("hotkeys", "No hotkey backend could start "
                                                                                   "(POE2MT_NO_HOTKEYS=1 or no display).")))
                status = {}
                keymap = None
            else:
                cap = hotkeys.capability()
                state = getattr(cap.state, "value", str(cap.state))
                kind = {"available": "success", "user-action-required": "warning"}.get(state, "error")
                box.append(ui.Banner(f"Shortcut backend: {cap.backend or 'none'} · {state.replace('-', ' ')}", kind,
                                     detail=cap.detail))
                try:
                    status = hotkeys.status()
                except Exception:
                    status = {}
                keymap = getattr(hotkeys, "keymap", None)
            conflicts = conflict_groups(reg.conflicts())
            if conflicts:
                banner = ui.vbox(6, css="mt-card")
                banner.append(ui.label(f"{len(conflicts)} shortcut conflict{'s' if len(conflicts) != 1 else ''}",
                                       "mt-h3"))
                for row in conflicts:
                    line = ui.hbox(8)
                    line.append(ui.badge("Error" if row["severity"] == "error" else "Warning",
                                         "error" if row["severity"] == "error" else "warning"))
                    line.append(ui.label(row["detail"], wrap=True, hexpand=True))
                    for command_id in row["ids"]:
                        line.append(ui.button(f"Go to {command_id}", lambda c=command_id: self._jump(c),
                                              kind="link", small=True))
                    banner.append(line)
                box.append(banner)
            categories: dict[str, list] = {}
            from catalog import command_in_mode
            for command in reg.commands():
                if not command_in_mode(command, getattr(self.app, "interface_mode", "advanced")):
                    continue
                categories.setdefault(command.category or "Other", []).append(command)
            for category in sorted(categories):
                card = ui.Card(title=category, kind="flush")
                listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
                listbox.add_css_class("mt-list")
                for command in sorted(categories[category], key=lambda c: c.title):
                    listbox.append(self._hotkey_row(reg, command, status.get(command.id), keymap))
                card.add(listbox)
                box.append(card)
            reset = ui.button("Reset all shortcuts", lambda: ui.confirm(self, "Reset every shortcut?",
                                                                       "Custom bindings return to the defaults.",
                                                                       reg.reset_all, confirm_label="Reset all",
                                                                       destructive=True), kind="danger")
            reset.set_halign(Gtk.Align.START)
            box.append(reset)
            return False

        def _hotkey_row(self, reg, command, binding_status, keymap) -> Gtk.Widget:
            from core.commands import SCOPE_APP, SCOPE_OBSERVE
            row = ui.hbox(10, margin=8)
            text = ui.vbox(2)
            text.set_hexpand(True)
            text.append(ui.label(command.title, "mt-strong"))
            scope = {SCOPE_APP: "In-app", SCOPE_OBSERVE: "Game's own key (observed)"}.get(command.scope, "Global")
            detail = command.description or ""
            text.append(ui.label(f"{scope} · {command.id}" + (f" · {detail}" if detail else ""), "mt-caption",
                                 wrap=True))
            row.append(text)
            accel_text = reg.label(command.id, keymap)
            row.append(ui.keycap(accel_text) if accel_text != "Unbound" else ui.badge("Unbound", "neutral"))
            if binding_status is not None:
                state = getattr(binding_status.state, "value", str(binding_status.state))
                kind = {"available": "success", "user-action-required": "warning"}.get(state, "error")
                pill = ui.badge(state.replace("-", " "), kind, tooltip=binding_status.detail or None)
                row.append(pill)
            if reg.is_custom(command.id):
                from core.commands import format_accelerator
                row.append(ui.badge("custom", "accent",
                                    tooltip=f"Default: {format_accelerator(reg.suggested(command.id), keymap)}"))
            if command.scope != SCOPE_OBSERVE:
                if getattr(command, "hold_capable", False):
                    from core.commands import MODE_HOLD, MODE_TOGGLE
                    mode = ui.dropdown([(MODE_TOGGLE, "Press to toggle"), (MODE_HOLD, "Hold and release")],
                                       reg.mode(command.id), lambda v, c=command.id: reg.set_mode(c, v), width=170)
                    row.append(mode)
                row.append(ui.button("Change", lambda c=command.id: self._capture(c), small=True))
                row.append(ui.icon_button("edit-undo-symbolic", lambda c=command.id: reg.reset(c),
                                          "Restore the default", small=True))
            self.hotkey_rows[command.id] = row
            return row

        def _capture(self, command_id: str) -> None:
            try:
                from tools.keyboard import capture_binding
                capture_binding(self, self.ctx.registry, command_id, getattr(self.app, "hotkeys", None),
                                on_done=lambda: GLib.idle_add(self._fill_hotkeys))
            except Exception as exc:
                ui.toast(self, f"Could not open the key recorder: {exc}", "error")

        def _jump(self, command_id: str) -> None:
            row = self.hotkey_rows.get(command_id)
            if row is None:
                return
            row.grab_focus()
            row.add_css_class("mt-card")
            GLib.timeout_add(1600, lambda: (row.remove_css_class("mt-card"), False)[1])
            parent = row.get_parent()
            while parent is not None and not isinstance(parent, Gtk.ScrolledWindow):
                parent = parent.get_parent()
            if parent is not None:
                ok, rect = row.compute_bounds(parent.get_child())
                if ok:
                    parent.get_vadjustment().set_value(max(0, rect.get_y() - 80))

        # ================================================================================ wheel
        def _build_wheel(self) -> Gtk.Widget:
            return _wheel_editor_class()(self.ctx)

        # ================================================================================ game
        def _build_game(self) -> Gtk.Widget:
            from core import platform as plat
            self.game_box = ui.vbox(14, margin=4)
            self.game_box.append(self._header("Game installation",
                                              "Which PoE2 install and Proton/Wine prefix the tools write to "
                                              "(loot filters) and read from (Client.txt)."))
            self.install_states = ui.StateStack()
            self.install_list = ui.vbox(8)
            self.install_states.set_content(self.install_list)
            self.install_states.show_loading("Looking for Path of Exile 2…", "Steam libraries, Flatpak/Snap Steam "
                                                                            "and Wine/Proton prefixes")
            actions = ui.hbox(8)
            actions.append(ui.button("Scan again", self._discover, icon_name="view-refresh-symbolic"))
            self.prefix_entry = Gtk.Entry(placeholder_text="/path/to/prefix (folder containing drive_c)",
                                          hexpand=True)
            actions.append(self.prefix_entry)
            actions.append(ui.button("Add custom prefix", self._add_prefix))
            card = ui.Card(title="Installations", action=None)
            card.add(self.install_states)
            card.add(actions)
            self.game_box.append(card)
            self.cap_states = ui.StateStack()
            self.cap_list = ui.vbox(4)
            self.cap_states.set_content(self.cap_list)
            self.cap_states.show_loading("Probing the desktop session…")
            cap_card = ui.Card(title="Desktop capabilities",
                               subtitle="What this session can do: shortcuts, overlays, capture, clipboard, OCR, tray")
            cap_card.add(self.cap_states)
            cap_card.add(ui.button("Probe again", self._probe, icon_name="view-refresh-symbolic", small=True))
            self.game_box.append(cap_card)
            self._plat = plat
            self._discover()
            self._probe()
            return ui.scrolled(self.game_box)

        def _discover(self) -> None:
            plat = self._plat
            if not self.install_list.get_first_child():
                self.install_states.show_loading("Looking for Path of Exile 2…")
            self._game_token = getattr(self, "_game_token", None) or ui.Token()

            def work():
                config = plat.load_config()
                report = plat.discover(config=config)
                validation = plat.revalidate(config.selected, config=config) if config.selected else None
                return config, report, validation
            ui.run_async(work, self._discovered,
                         lambda e: self.install_states.show_error("Discovery failed", str(e), on_retry=self._discover),
                         token=self._game_token.renew())

        def _discovered(self, result) -> None:
            config, report, validation = result
            ui.clear(self.install_list)
            if validation is not None:
                ok = validation.ok
                self.install_list.append(ui.Banner(
                    ("Selected installation is ready" if ok else f"Selected installation: {validation.status.label}"),
                    "success" if ok else "warning", detail=validation.explanation))
            for problem in report.problems:
                self.install_list.append(ui.inline_notice(problem, "warning", dismissible=False))
            if not report.installations:
                self.install_states.show_empty("Path of Exile 2 was not found",
                                               "Install it through Steam or add the Wine/Proton prefix it runs in "
                                               "below.", icon_name="applications-games-symbolic")
                self.install_states.set_content(self.install_list)
                self.install_list.append(ui.label("No installation found yet.", "mt-muted"))
                return
            selected_id = config.selected.id if config.selected else None
            for inst in report.installations:
                row = ui.hbox(10, css="mt-well")
                text = ui.vbox(2)
                text.set_hexpand(True)
                text.append(ui.label(inst.label or str(inst.install_dir), "mt-strong"))
                text.append(ui.label(f"{inst.kind} · {inst.install_dir or '—'}", "mt-caption", wrap=True))
                text.append(ui.label(f"Prefix: {inst.prefix or 'not created yet (start the game once)'}",
                                     "mt-caption", wrap=True))
                text.append(ui.label(f"Filter folder: {inst.filter_dir or '—'} · Log: {inst.log_path or '—'}",
                                     "mt-caption", wrap=True))
                for problem in inst.problems:
                    text.append(ui.label(problem, "mt-caption mt-down", wrap=True))
                row.append(text)
                if inst.id == selected_id:
                    row.append(ui.badge("Selected", "success"))
                else:
                    use = ui.button("Use this", lambda i=inst: self._select_install(i), small=True,
                                    kind="primary" if inst.usable else "default")
                    row.append(use)
                self.install_list.append(row)
            self.install_states.show_content()

        def _select_install(self, inst) -> None:
            plat = self._plat

            def work():
                config = plat.load_config()
                config.selected = inst.identity
                plat.save_config(config)
                return True
            ui.run_async(work, lambda _r: (ui.toast(self, f"Using {inst.label}", "success"), self._discover()),
                         lambda e: ui.toast(self, f"Could not save: {e}", "error"))

        def _add_prefix(self) -> None:
            text = self.prefix_entry.get_text().strip()
            if not text:
                self.prefix_entry.add_css_class("error")
                return
            self.prefix_entry.remove_css_class("error")
            plat = self._plat

            def work():
                inst = plat.installation_from_prefix(Path(text).expanduser())
                config = plat.load_config()
                entries = [e for e in config.custom_prefixes if e.get("prefix") != str(inst.prefix or text)]
                entries.append({"prefix": str(inst.prefix or text)})
                config.custom_prefixes = entries
                plat.save_config(config)
                return inst
            ui.run_async(work, lambda inst: (ui.toast(self, "Prefix added" + ("" if inst.usable else
                                                                             " - see the problems listed"),
                                                      "success" if inst.usable else "warning"),
                                            self._discover()),
                         lambda e: ui.toast(self, f"Prefix not added: {e}", "error"))

        def _probe(self) -> None:
            plat = self._plat
            ui.run_async(lambda: plat.probe_session(), self._probed,
                         lambda e: self.cap_states.show_error("Probe failed", str(e), on_retry=self._probe))

        def _probed(self, report) -> None:
            ui.clear(self.cap_list)
            self.cap_list.append(ui.label(
                f"Session: {report.session_type} · desktop: {report.desktop}"
                + (" · WSL" if report.wsl else "") + (f" · sandbox: {report.sandbox}" if report.sandbox else "")
                + (" · game running" if report.game_running else ""), "mt-muted", wrap=True))
            for cap_id in plat_ids(self._plat):
                cap = report.get(cap_id)
                row = ui.hbox(10, margin=4)
                status = getattr(cap.status, "value", str(cap.status))
                kind = {"available": "success", "user-action-required": "warning",
                        "temporarily-unavailable": "warning"}.get(status, "error")
                pill = ui.status_pill(cap.status.label, kind)
                pill.set_size_request(170, -1)
                row.append(pill)
                text = ui.vbox(1)
                text.set_hexpand(True)
                text.append(ui.label(cap.title, "mt-strong"))
                text.append(ui.label(cap.explanation + (f" {cap.remedy}" if cap.remedy else ""), "mt-caption",
                                     wrap=True))
                row.append(text)
                self.cap_list.append(row)
            self.cap_states.show_content()

        # ================================================================================ economy
        def _build_economy(self) -> Gtk.Widget:
            self.economy_box = ui.vbox(14, margin=4)
            self.economy_box.append(self._header("Economy & trade", "League used for every price, data "
                                                                    "providers and refresh."))
            engine = self.ctx.economy
            if engine is None:
                self.economy_box.append(ui.error_view("Economy engine unavailable",
                                                      self.ctx.service_error("economy") or ""))
                return ui.scrolled(self.economy_box)
            self.league_group = ui.vbox(10)
            self.economy_box.append(self.league_group)
            self._fill_leagues()
            self.econ_status = ui.StaleBanner(on_refresh=self._refresh_prices)
            self.economy_box.append(self.econ_status)
            self._show_econ_status()
            providers = ", ".join(provider.name for provider in engine.providers)
            self.economy_box.append(ui.form_group(
                "Providers",
                ui.form_row("Order", ui.label(providers or "default", "mt-mono"),
                            "Tried in order per category: poe.ninja and poe2scout. "
                            "Offline the bundled snapshot is used and labelled."),
            ))
            prune = self.settings.namespace("shell")
            self.economy_box.append(ui.form_group(
                "Trade",
                ui.form_row("Trade site", ui.label("Official trade website (opens in your browser)",
                                                   "mt-caption", wrap=True),
                            "Price Checker and Quick Upgrade open the filters you selected on the trade website."),
                ui.button("Price Checker options", lambda: self.ctx.open_tool("Price Checker"), kind="link"),
                description=f"HTTP cache entries older than {prune.get_int('prune_cache_days', 30)} days are "
                            "pruned at start-up (Data & cache).",
            ))
            return ui.scrolled(self.economy_box)

        def _fill_leagues(self) -> None:
            engine = self.ctx.economy
            ui.clear(self.league_group)
            groups = engine.league_groups()
            options = []
            for group_name in ("official", "private"):
                for league in groups.get(group_name, []):
                    name = getattr(league, "name", str(league))
                    suffix = " (private)" if group_name == "private" else ""
                    options.append((name, name + suffix))
            current = engine.league
            if current and current not in [o[0] for o in options]:
                options.insert(0, (current, current))
            league_row = ui.dropdown_row("League", options or [(current, current)], current,
                                         self._set_league, width=280,
                                         hint="Used by every price, value and economy page.")
            self.private_entry = Gtk.Entry(placeholder_text="Format: League Name (PL12345)", hexpand=True)
            private = ui.hbox(8)
            private.append(self.private_entry)
            private.append(ui.button("Use private league", self._use_private))
            detect = ui.button("Refresh league list from GGG", self._refresh_leagues,
                               icon_name="view-refresh-symbolic")
            self.league_group.append(ui.form_group("League", league_row,
                                                   ui.form_row("Private league", private,
                                                               "Provider coverage of private leagues is partial."),
                                                   ui.form_row("League API", detect)))

        def _set_league(self, name: Any) -> None:
            engine = self.ctx.economy
            if name and engine.set_league(str(name)):
                ui.toast(self, f"League: {name}", "success")
                self._show_econ_status()

        def _use_private(self) -> None:
            text = self.private_entry.get_text().strip()
            if not text:
                self.private_entry.add_css_class("error")
                return
            self.private_entry.remove_css_class("error")
            self._set_league(text)
            self._fill_leagues()

        def _refresh_leagues(self) -> None:
            engine = self.ctx.economy
            ui.toast(self, "Fetching the league list…")
            ui.run_async(lambda: engine.leagues(refresh=True), lambda _l: self._fill_leagues(),
                         lambda e: ui.toast(self, f"League list not refreshed: {e}", "error"))

        def _show_econ_status(self) -> None:
            engine = self.ctx.economy
            try:
                status = engine.status()
                source = {"live": "live", "stale": "cache", "bundled": "bundled"}.get(status.state, "cache")
                fetched = getattr(status, "updated_at", None) or getattr(status, "fetched_at", None)
                self.econ_status.set_state(source, fetched)
                self.econ_status.set_tooltip_text(status.label)
            except Exception as exc:
                self.econ_status.set_state("cache", None, error=str(exc))

        def _refresh_prices(self) -> None:
            engine = self.ctx.economy
            self.econ_status.set_busy(True)

            def done(_report):
                self.econ_status.set_busy(False)
                self._show_econ_status()
            try:
                engine.refresh_async(done, force=True, dispatch=GLib.idle_add)
            except Exception as exc:
                self.econ_status.set_busy(False)
                ui.toast(self, f"Refresh failed: {exc}", "error")

        # ================================================================================ assistant
        def _build_assistant(self) -> Gtk.Widget:
            import openrouter
            from tools import assistant
            prefs = assistant.prefs()
            configured = openrouter.configured()
            key_banner = ui.Banner("OpenRouter key found" if configured else "OpenRouter key missing",
                                   "success" if configured else "warning",
                                   detail="The key is read only from OPENROUTER_API_KEY in the environment or the "
                                          ".env file at the checkout root; it is never stored in settings.")
            models = list(assistant.SUGGESTED_MODELS)
            current = prefs.get_str("model") or openrouter.setting("OPENROUTER_MODEL", openrouter.DEFAULT_MODEL)
            if current not in models:
                models.insert(0, current)
            model_row = ui.dropdown_row("Model", models, current, lambda v: prefs.set("model", str(v)), width=300,
                                        hint="Any OpenRouter model id; OPENROUTER_MODEL overrides the default.")
            custom = Gtk.Entry(placeholder_text="custom/model-id", hexpand=True)
            custom_row = ui.hbox(8)
            custom_row.append(custom)
            custom_row.append(ui.button("Use", lambda: custom.get_text().strip() and
                                        (prefs.set("model", custom.get_text().strip()),
                                         ui.toast(self, "Model saved", "success"))))
            history = ui.spin_row("Messages of context", 0, 40, prefs.get_int("history", 20),
                                  lambda v: prefs.set("history", int(v)))
            view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, left_margin=8, right_margin=8)
            view.get_buffer().set_text(prefs.get_str("system_prompt") or assistant.DEFAULT_SYSTEM)
            prompt_frame = ui.scrolled(view, css="mt-textframe", min_height=110)
            save_prompt = ui.button("Save prompt", lambda: (prefs.set("system_prompt", view.get_buffer().get_property("text")),
                                                            ui.toast(self, "System prompt saved", "success")))
            self.ai_result = ui.label("", "mt-caption", wrap=True)
            test = ui.button("Test connection", self._test_ai, icon_name="network-transmit-receive-symbolic")
            test.set_sensitive(configured)
            return ui.form_page(
                self._header("AI assistant", "OpenRouter options for the AI Assistant page."),
                key_banner,
                ui.form_group("Model", model_row, ui.form_row("Custom model", custom_row), history),
                ui.form_group("System prompt", prompt_frame, save_prompt),
                ui.form_group("Check", ui.form_row("Connection", test), self.ai_result),
                max_width=820)

        def _test_ai(self) -> None:
            import openrouter
            from tools import assistant
            model = assistant.prefs().get_str("model") or None
            self.ai_result.set_text("Asking the model to reply with OK…")
            ui.run_async(lambda: openrouter.chat([{"role": "user", "content": "Reply with OK."}], model=model, timeout=30),
                         lambda reply: self.ai_result.set_text(f"Reply: {str(reply)[:200]}"),
                         lambda e: self.ai_result.set_text(f"Failed: {e}"))

        # ================================================================================ account
        def _build_account(self) -> Gtk.Widget:
            community = self.settings.namespace("community", {"backend": "local", "remote_url": ""})
            backend_row = ui.dropdown_row("Community backend", [("local", "Local (this computer only)"),
                                                                ("remote", "Remote service")],
                                          community.get_str("backend", "local"),
                                          lambda v: community.set("backend", str(v)), width=260)
            url_row = ui.entry_row("Remote URL", community.get_str("remote_url", ""),
                                   lambda v: community.set("remote_url", v.strip()), placeholder="https://…",
                                   width=320, debounce_ms=600,
                                   hint="Player Card, Service Board and Community Crafts use it once set; "
                                        "POE2MT_COMMUNITY_URL also works.")
            return ui.form_page(
                self._header("Community service", "Every feature is available to everyone. Community features "
                             "work locally; point them at a shared service here if you run one."),
                ui.form_group("Community", backend_row, url_row),
                max_width=820)

        # ================================================================================ backup
        def _build_backup(self) -> Gtk.Widget:
            self.backup_box = ui.vbox(14, margin=4)
            self.backup_box.append(self._header(
                "Backup & restore", "One archive with settings (theme, workspace tabs, wheel layout, tool "
                "options), the shared database and your files. Cache and secrets are never included."))
            export = ui.button("Export backup…", self._export, kind="primary", icon_name="document-save-symbolic")
            import_ = ui.button("Import backup…", self._import, icon_name="document-open-symbolic")
            row = ui.hbox(8)
            row.append(export)
            row.append(import_)
            self.backup_status = ui.label("", "mt-caption", wrap=True)
            card = ui.Card(title="Archive")
            card.add(row)
            card.add(self.backup_status)
            card.add(ui.caption("The archive also holds shortcut bindings (shortcuts.json) and overlay positions "
                                "(overlays.json). Restart OpenExile after an import so hotkeys re-bind."))
            self.backup_box.append(card)
            self.auto_backups = ui.vbox(6)
            auto = ui.Card(title="Automatic safety copies",
                           subtitle="Written before every import and before irreversible migrations")
            auto.add(self.auto_backups)
            self.backup_box.append(auto)
            self._list_auto_backups()
            return ui.scrolled(self.backup_box)

        def _list_auto_backups(self) -> None:
            ui.clear(self.auto_backups)
            folder = storage.data_dir() / "backups"
            files = sorted(folder.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True) if folder.exists() else []
            if not files:
                self.auto_backups.append(ui.label("None yet.", "mt-muted"))
                return
            for path in files[:8]:
                line = ui.hbox(8)
                line.append(ui.label(path.name, "mt-mono", hexpand=True, ellipsize=True))
                line.append(ui.label(format_bytes(path.stat().st_size), "mt-caption"))
                line.append(ui.button("Restore…", lambda p=path: self._confirm_import(p), small=True))
                self.auto_backups.append(line)

        def _export(self) -> None:
            dialog = Gtk.FileDialog(title="Choose a folder for the backup")
            dialog.select_folder(self.get_root(), None, self._export_chosen)

        def _export_chosen(self, dialog, result) -> None:
            try:
                folder = dialog.select_folder_finish(result)
            except GLib.Error:
                return
            path = Path(folder.get_path())
            self.backup_status.set_text("Writing the backup…")
            db = self.ctx.db
            try:                                   # snapshot on the GTK thread (owner of the connection)
                manifest = storage.export_backup(path, db=db)
            except Exception as exc:
                self.backup_status.set_text(f"Backup failed: {exc}")
                ui.toast(self, "Backup failed", "error")
                return
            self.backup_status.set_text(f"Saved {manifest.path} · {format_bytes(manifest.total_bytes)} · "
                                        f"{len(manifest.files)} files")
            ui.toast(self, "Backup saved", "success")

        def _import(self) -> None:
            dialog = Gtk.FileDialog(title="Choose a backup archive")
            filters = Gio.ListStore.new(Gtk.FileFilter)
            zip_filter = Gtk.FileFilter(name="OpenExile backups (*.zip)")
            zip_filter.add_pattern("*.zip")
            filters.append(zip_filter)
            dialog.set_filters(filters)
            dialog.open(self.get_root(), None, self._import_chosen)

        def _import_chosen(self, dialog, result) -> None:
            try:
                file = dialog.open_finish(result)
            except GLib.Error:
                return
            self._confirm_import(Path(file.get_path()))

        def _confirm_import(self, path: Path) -> None:
            try:
                info = storage.verify_backup(path)
            except Exception as exc:
                self.backup_status.set_text(f"Not a usable backup: {exc}")
                ui.toast(self, "Backup check failed", "error")
                return
            tables = info.counts.get("database_tables", {}) if isinstance(info.counts, dict) else {}
            body = (f"Created {ui.format_datetime(info.created_at)} · {len(tables)} tables · "
                    f"{info.counts.get('user_files', 0) if isinstance(info.counts, dict) else 0} files · "
                    f"settings: {'yes' if info.has_settings else 'no'}.\n\nYour current data is copied to "
                    "backups/ first. Restart OpenExile afterwards so every tool reloads.")
            ui.confirm(self, "Replace settings and data with this backup?", body, lambda: self._do_import(path),
                       confirm_label="Import", destructive=True)

        def _do_import(self, path: Path) -> None:
            try:
                result = storage.import_backup(path, db=self.ctx.db, settings=self.settings)
            except storage.BackupError as exc:
                self.backup_status.set_text(f"Import failed: {exc}")
                ui.toast(self, "Import failed", "error")
                return
            self.backup_status.set_text(f"Imported. Safety copy: {result.safety_backup}. Restart to reload every tool.")
            ui.toast(self, "Backup imported - restart OpenExile", "success", timeout=0)
            self._list_auto_backups()

        # ================================================================================ data
        def _build_data(self) -> Gtk.Widget:
            self.data_box = ui.vbox(14, margin=4)
            self.data_box.append(self._header("Data & cache", "Where things are kept, how big they are, and "
                                                              "what can be cleared safely."))
            self.size_grid = ui.KeyValueGrid(columns=1)
            paths = (("Settings", storage.config_dir(create=False)), ("Your data", storage.data_dir(create=False)),
                     ("Cache", storage.cache_dir(create=False)), ("State / logs", storage.state_dir(create=False)))
            folders = ui.Card(title="Folders")
            for name, path in paths:
                line = ui.hbox(8)
                line.append(ui.label(name, "mt-strong"))
                line.append(ui.label(str(path), "mt-mono mt-caption", hexpand=True, ellipsize=True, selectable=True))
                line.append(ui.button("Open", lambda p=path: self._open_folder(p), small=True, kind="flat"))
                folders.add(line)
            self.data_box.append(folders)
            sizes = ui.Card(title="Sizes")
            sizes.add(self.size_grid)
            self.data_box.append(sizes)
            prune = self.settings.namespace("shell")
            clear_row = ui.hbox(8)
            clear_row.append(ui.button("Clear HTTP cache", self._clear_http, kind="danger"))
            clear_row.append(ui.button("Prune old entries now", self._prune_http))
            cache = ui.Card(title="Cache", subtitle="Downloaded data is fetched again when needed; offline pages "
                                                    "fall back to the bundled snapshots.")
            cache.add(ui.spin_row("Prune HTTP cache older than (days)", 1, 365, prune.get_int("prune_cache_days", 30),
                                  lambda v: prune.set("prune_cache_days", int(v))))
            cache.add(clear_row)
            self.data_box.append(cache)
            self.pob_card = ui.Card(title="Path of Building engine",
                                    subtitle="Headless PoB for exact build calculations (about 800 MB, needs git)")
            self.pob_status = ui.label("Checking…", "mt-caption", wrap=True)
            self.pob_progress = ui.label("", "mt-caption mt-mono", wrap=True)
            self.pob_button = ui.button("Download engine", self._install_pob, icon_name="folder-download-symbolic")
            self.pob_card.add(self.pob_status)
            self.pob_card.add(self.pob_progress)
            self.pob_card.add(self.pob_button)
            self.data_box.append(self.pob_card)
            self._measure()
            self._pob_check()
            return ui.scrolled(self.data_box)

        def _measure(self) -> None:
            def work():
                cache = storage.cache_dir(create=False)
                rows = [("Database", storage.db_path(create_dir=False).stat().st_size
                         if storage.db_path(create_dir=False).exists() else 0),
                        ("Your files", dir_size(storage.data_dir(create=False))),
                        ("Cache (all)", dir_size(cache))]
                if cache.exists():
                    for child in sorted(p for p in cache.iterdir() if p.is_dir()):
                        rows.append((f"  cache/{child.name}", dir_size(child)))
                return rows, None
            ui.run_async(work, self._measured, lambda e: self.size_grid.add("Sizes", f"unavailable: {e}"))

        def _measured(self, result) -> None:
            rows, _counts = result
            for name, size in rows:
                if self.size_grid.get_widget(name) is not None:
                    self.size_grid.set(name, format_bytes(size))
                else:
                    self.size_grid.add(name, format_bytes(size))

        def _clear_http(self) -> None:
            def go():
                from core import net
                ui.run_async(lambda: net.default_client().clear_cache(),
                             lambda n: (ui.toast(self, f"Removed {n} cached responses", "success"), self._measure()),
                             lambda e: ui.toast(self, f"Not cleared: {e}", "error"))
            ui.confirm(self, "Clear the HTTP cache?", "Pages fetch fresh data next time; offline you get the "
                       "bundled snapshots until then.", go, confirm_label="Clear", destructive=True)

        def _prune_http(self) -> None:
            from core import net
            days = self.settings.namespace("shell").get_int("prune_cache_days", 30)
            ui.run_async(lambda: net.default_client().prune_cache(max_age=days * 86400),
                         lambda n: (ui.toast(self, f"Pruned {n} old entries", "success"), self._measure()),
                         lambda e: ui.toast(self, f"Not pruned: {e}", "error"))

        def _pob_check(self) -> None:
            from core import pob
            ui.run_async(pob.runtime_status, self._pob_show, lambda e: self.pob_status.set_text(f"Unknown: {e}"))

        def _pob_show(self, st) -> None:
            if st.available:
                self.pob_status.set_text(f"Installed at {st.root} · revision {st.revision or '—'}")
                self.pob_button.set_label("Re-check")
                self.pob_button.set_sensitive(True)
            else:
                self.pob_status.set_text(f"Not installed: {st.reason or 'engine missing'}. Without it builds use "
                                         "the built-in estimate (labelled as such).")

        def _install_pob(self) -> None:
            from core import pob
            self.pob_button.set_sensitive(False)
            self.pob_progress.set_text("Starting download…")

            def progress(message):
                GLib.idle_add(self.pob_progress.set_text, str(message)[-300:])
            ui.run_async(lambda: pob.install_runtime(progress=progress),
                         lambda st: (self._pob_show(st), self.pob_button.set_sensitive(True)),
                         lambda e: (self.pob_progress.set_text(f"Download failed: {e}"),
                                    self.pob_button.set_sensitive(True)))

        def _open_folder(self, path: Path) -> None:
            try:
                path.mkdir(parents=True, exist_ok=True)
                Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(self.get_root(), None, None)
            except Exception as exc:
                ui.toast(self, f"Could not open {path}: {exc}", "error")

        # ================================================================================ about
        def _build_about(self) -> Gtk.Widget:
            import platform as stdlib_platform
            import catalog
            gtk = f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}"
            grid = ui.KeyValueGrid([("Version", catalog.VERSION), ("Application id", catalog.APP_ID),
                                    ("Install root", str(self.ctx.root)),
                                    ("Python", stdlib_platform.python_version()), ("GTK", gtk)])
            services = ui.KeyValueGrid()
            errors = dict(getattr(self.app, "service_errors", {}))
            for name, attr in (("Hotkeys", "hotkeys"), ("Overlays", "overlays")):
                running = getattr(self.app, attr, None) is not None
                services.add(name, "running" if running else f"off - {errors.get(attr, 'not started')}",
                             None if running else "mt-down")
            services.add("Theme", "error: " + errors["theme"] if "theme" in errors else "applied")
            ref = ui.button("Windows settings reference…", lambda: self.app.gallery(
                "Windows settings reference", sorted((self.ctx.root / "Live settings").glob("*.png"))), kind="link")
            return ui.form_page(
                self._header("About", "OpenExile - not affiliated with Grinding Gear Games."),
                ui.form_group("Build", grid),
                ui.form_group("Services", services),
                ui.form_group("Reference", ref, ui.caption("Captures of the Windows 1.2.0.7 settings window this page "
                                                           "is modelled on.")),
                max_width=820)

    return SettingsPage


def plat_ids(plat) -> tuple:
    return tuple(getattr(plat, "CAPABILITY_IDS", ()))


# ===================================================================================== wheel editor

def _wheel_editor_class():
    from gi.repository import Gtk
    from core import ui
    import catalog
    import radial

    class WheelEditor(Gtk.Box):
        """Choose and reorder sectors of both rings, set one-key shortcuts, preview, save."""

        def __init__(self, ctx: Any):
            super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            self.ctx = ctx
            self.mode = catalog.interface_mode()
            saved = catalog.load_wheel_layout()
            self.outer = list(saved.outer)
            self.inner = list(saved.inner)
            self.shortcuts = dict(saved.shortcuts)
            self.saved = saved
            self.append(ui.section_header("Selection wheel", "Any number of sectors per ring; sector size follows "
                                          "the count. Shortcut keys work while the wheel is open. Layouts are "
                                          "part of settings backups."))
            body = ui.hbox(18)
            body.set_vexpand(True)
            preview_col = ui.vbox(8)
            self.preview = Gtk.DrawingArea(content_width=380, content_height=380)
            self.preview.set_draw_func(self._draw)
            preview_col.append(ui.well(self.preview))
            self.status = ui.label("", "mt-caption", wrap=True)
            preview_col.append(self.status)
            buttons = ui.hbox(8)
            self.save_button = ui.button("Save layout", self.save, kind="primary")
            buttons.append(self.save_button)
            buttons.append(ui.button("Revert", self.revert))
            buttons.append(ui.button("Default layout", self.reset_default, kind="flat"))
            preview_col.append(buttons)
            preview_col.append(ui.button("Open the wheel", lambda: self.ctx.app.wheel(), kind="link"))
            body.append(preview_col)
            self.lists = ui.vbox(14)
            self.lists.set_hexpand(True)
            body.append(ui.scrolled(self.lists))
            self.append(body)
            self.connect("map", self.sync_mode)
            self.refresh()

        def sync_mode(self, *_):
            mode = catalog.interface_mode()
            if mode != self.mode:
                self.mode = mode
                self.saved = catalog.load_wheel_layout()
                self.revert()

        def layout(self) -> "catalog.WheelLayout":
            return catalog.sanitize_wheel_layout(self.outer, self.inner, self.shortcuts, mode=self.mode)

        def _draw(self, _area, cr, w, h) -> None:
            radial.draw(cr, w, h, None, self.layout())

        def refresh(self) -> None:
            ui.clear(self.lists)
            self.lists.append(self._ring_card("Outer ring", self.outer, self.inner))
            self.lists.append(self._ring_card("Inner ring", self.inner, self.outer))
            dirty = self.layout() != self.saved
            dupes = self._duplicate_shortcuts()
            text = "Unsaved changes." if dirty else "Saved."
            if dupes:
                text += f" Shortcut used twice: {', '.join(sorted(dupes)).upper()} (only the first is kept)."
            self.status.set_text(f"{len(self.outer)} outer · {len(self.inner)} inner sectors. {text}")
            self.save_button.set_sensitive(dirty)
            self.preview.queue_draw()

        def _duplicate_shortcuts(self) -> set:
            seen, dupes = set(), set()
            for key in self.outer + self.inner:
                char = catalog.normalise_shortcut(self.shortcuts.get(key, ""))
                if char:
                    (dupes if char in seen else seen).add(char)
            return dupes

        def _ring_card(self, name: str, keys: list, other: list) -> Gtk.Widget:
            card = ui.Card(title=f"{name} ({len(keys)})", kind="flush")
            listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            listbox.add_css_class("mt-list")
            for index, key in enumerate(keys):
                row = ui.hbox(6, margin=5)
                row.append(ui.label(f"{index + 1}.", "mt-dim mt-numeric"))
                row.append(ui.label(self.saved.label(key), "mt-strong", hexpand=True))
                entry = Gtk.Entry(max_length=1, width_chars=2, max_width_chars=2,
                                  text=self.shortcuts.get(key, "").upper())
                entry.set_tooltip_text("One-key shortcut while the wheel is open")
                entry.add_css_class("small")
                entry.connect("changed", lambda e, k=key: self._set_shortcut(k, e.get_text()))
                row.append(entry)
                row.append(ui.icon_button("go-up-symbolic", lambda k=key, ks=keys: self._move(ks, k, -1), "Move up",
                                          small=True))
                row.append(ui.icon_button("go-down-symbolic", lambda k=key, ks=keys: self._move(ks, k, 1), "Move down",
                                          small=True))
                row.append(ui.icon_button("object-flip-vertical-symbolic",
                                          lambda k=key, ks=keys, o=other: self._swap_ring(ks, o, k),
                                          "Move to the other ring", small=True))
                row.append(ui.icon_button("list-remove-symbolic", lambda k=key, ks=keys: self._remove(ks, k),
                                          "Remove from the wheel", small=True))
                listbox.append(row)
            if not keys:
                listbox.append(ui.label("Empty ring - the other ring fills the wheel.", "mt-muted"))
            card.add(listbox)
            placed = set(self.outer) | set(self.inner)
            choices = [(k, self.saved.label(k)) for k in catalog.DESTINATIONS
                       if k not in placed and catalog.available(k) and catalog.visible_in_mode(k, self.mode)]
            add_row = ui.hbox(8, margin=6)
            if choices:
                picker = ui.dropdown(choices, 0, None, searchable=True, width=260)
                add_row.append(picker)
                add_row.append(ui.button("Add", lambda p=picker, ks=keys: self._add(ks, p.get_value()), small=True))
            else:
                add_row.append(ui.label("Every destination is on the wheel.", "mt-muted"))
            card.add(add_row)
            return card

        def _set_shortcut(self, key: str, text: str) -> None:
            char = catalog.normalise_shortcut(text)
            if char:
                self.shortcuts[key] = char
            else:
                self.shortcuts.pop(key, None)
            dirty = self.layout() != self.saved
            self.save_button.set_sensitive(dirty)
            self.preview.queue_draw()

        def _move(self, keys: list, key: str, delta: int) -> None:
            i = keys.index(key)
            j = max(0, min(len(keys) - 1, i + delta))
            keys.insert(j, keys.pop(i))
            self.refresh()

        def _swap_ring(self, keys: list, other: list, key: str) -> None:
            keys.remove(key)
            other.append(key)
            self.refresh()

        def _remove(self, keys: list, key: str) -> None:
            keys.remove(key)
            self.shortcuts.pop(key, None)
            self.refresh()

        def _add(self, keys: list, key: Any) -> None:
            if key and key not in self.outer and key not in self.inner:
                keys.append(key)
                self.refresh()

        def save(self) -> None:
            layout = self.layout()
            if not layout.outer and not layout.inner:
                ui.toast(self, "Add at least one sector", "warning")
                return
            if catalog.save_wheel_layout(layout):
                self.saved = catalog.load_wheel_layout()
                ui.toast(self, "Wheel layout saved", "success")
            else:
                ui.toast(self, "Saved for this session only - the settings file could not be written", "warning")
                self.saved = layout
            self.refresh()

        def revert(self) -> None:
            self.outer, self.inner = list(self.saved.outer), list(self.saved.inner)
            self.shortcuts = dict(self.saved.shortcuts)
            self.refresh()

        def reset_default(self) -> None:
            default = catalog.default_wheel_layout(self.mode)
            self.outer, self.inner, self.shortcuts = list(default.outer), list(default.inner), dict(default.shortcuts)
            self.refresh()

    return WheelEditor
