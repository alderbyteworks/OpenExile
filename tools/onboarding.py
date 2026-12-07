"""First-run tour (AUX-12 "MT Guide"): welcome, library and workspace tabs, the selection wheel, hotkeys,
game installation, league, optional extras. Opens by itself on the first start (setting
``shell.onboarded``); Menu → Take the tour reopens it. Each step does real work where it can: the
hotkey step shows live bindings and backend state, the game step runs discovery, the league step sets
the economy league.
"""
from __future__ import annotations

from typing import Any

KEYS = ("Onboarding",)
DESTINATIONS = {"Onboarding": ("Getting started", "Workspace", "book", "Interactive tour of OpenExile")}

#: (id, kicker, title, body)  - GTK-free so tests can check the tour is complete.
STEPS = (
    ("welcome", "WELCOME", "OpenExile",
     "A native companion for Path of Exile 2: prices, crafting, regex searches, builds, guides and in-game "
     "overlays. This short tour sets up the few things that need you. You can leave at any time and come "
     "back through Menu → Take the tour."),
    ("library", "THE DASHBOARD", "Library, favourites and workspace tabs",
     "Every tool is a tile in the library, grouped like the Windows build. Pin tools with Add to favourites. "
     "Work in several tabs at once: Ctrl+T opens a tab, Ctrl+W closes it, Ctrl+Shift+T reopens the last one, "
     "Alt+Left/Right go back and forward. Tabs and their history come back after a restart."),
    ("wheel", "SELECTION WHEEL", "Open any tool from the game",
     "Press ` (the key left of 1) in game to open the wheel; click a sector or press its shortcut letter. "
     "The centre opens the dashboard. Rearrange sectors and shortcuts in Settings → Selection wheel."),
    ("hotkeys", "HOTKEYS", "Global shortcuts",
     "These work while the game has focus. Change any of them in Settings → Hotkeys; conflicts are flagged "
     "there with a jump-to banner."),
    ("game", "GAME", "Find your installation",
     "Loot filters are written to, and the game log read from, the installation selected here."),
    ("league", "PRICES", "Choose your league",
     "Every price, value and economy page uses this league. Offline, the bundled snapshot is used and "
     "labelled with its date."),
    ("done", "READY", "You're set",
     "Optional extras: download the Path of Building engine (Settings → Data & cache) for exact build "
     "numbers, and add an OpenRouter key for the AI Assistant. OpenExile Tips has a tutorial for every tool."),
)


def mark_done(settings: Any = None) -> bool:
    if settings is None:
        from core import storage
        settings = storage.get_settings()
    return bool(settings.namespace("shell").set("onboarded", True))


def build(ctx, key):
    return _page_class()(ctx)


def _page_class():
    from gi.repository import GLib, Gtk
    from core import ui

    class OnboardingPage(ui.Page):
        def __init__(self, ctx: Any):
            self.ctx = ctx
            self.index = 0
            self.dots = ui.hbox(6)
            skip = ui.button("Skip tour", self.finish, kind="flat")
            super().__init__(subtitle="A two-minute setup", toolbar=ui.Toolbar(self.dots, end=[skip]))
            self.stack = Gtk.Stack(vexpand=True, hexpand=True)
            self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
            for step in STEPS:
                self.stack.add_named(self._step(step), step[0])
            self.add(ui.Clamp(self.stack, max_width=920, center=True))
            nav = ui.hbox(8)
            self.back = ui.button("Back", lambda: self.go(self.index - 1), icon_name="go-previous-symbolic")
            self.next = ui.button("Next", lambda: self.go(self.index + 1), kind="primary")
            nav.append(self.back)
            nav.append(ui.spacer())
            nav.append(self.next)
            self.add(nav)
            self.go(0)

        # ---- layout
        def _step(self, step) -> Gtk.Widget:
            step_id, kicker, title, body = step
            card = ui.Card(kind="raised", spacing=14)
            card.set_valign(Gtk.Align.START)
            art = self._art(step_id)
            row = ui.hbox(22)
            if art is not None:
                row.append(art)
            text = ui.vbox(10)
            text.set_hexpand(True)
            text.append(ui.kicker(kicker))
            text.append(ui.heading(title, 1))
            text.append(ui.label(body, wrap=True))
            extra = getattr(self, "_extra_" + step_id, None)
            if extra is not None:
                try:
                    text.append(extra())
                except Exception as exc:
                    text.append(ui.inline_notice(f"This step could not load: {exc}", "warning", dismissible=False))
            row.append(text)
            card.add(row)
            return ui.scrolled(card)

        def _art(self, step_id: str):
            root = self.ctx.root / "artwork"
            files = {"welcome": root / "citadel.jpg", "library": root / "banners" / "workspace.jpg",
                     "game": root / "banners" / "progression.jpg", "league": root / "banners" / "economy.jpg",
                     "done": root / "onboarding-emblem.png", "hotkeys": root / "hotkeys-emblem.png"}
            if step_id == "wheel":
                import radial
                import catalog
                area = Gtk.DrawingArea(content_width=300, content_height=300)
                area.set_draw_func(lambda _a, cr, w, h: radial.draw(cr, w, h, None, catalog.load_wheel_layout()))
                return area
            path = files.get(step_id)
            if path is None or not path.exists():
                return None
            picture = Gtk.Picture.new_for_filename(str(path))
            picture.set_content_fit(Gtk.ContentFit.COVER)
            picture.set_size_request(300, 220)
            picture.add_css_class("banner")
            return picture

        # ---- live extras
        def _extra_hotkeys(self) -> Gtk.Widget:
            box = ui.vbox(6)
            reg = self.ctx.registry
            hotkeys = getattr(self.ctx.app, "hotkeys", None)
            if hotkeys is not None:
                cap = hotkeys.capability()
                state = getattr(cap.state, "value", str(cap.state))
                box.append(ui.Banner(f"Shortcut backend: {cap.backend or 'none'}",
                                     "success" if state == "available" else "warning", detail=cap.detail))
            else:
                box.append(ui.Banner("Global shortcuts are off on this machine", "warning",
                                     detail="Tools still work from the dashboard; see Settings → Hotkeys."))
            if reg is not None:
                grid = ui.KeyValueGrid(columns=2)
                for command_id in ("wheel.open", "dashboard.toggle", "price.check", "ascendancy.picker",
                                   "ritual.scan", "well.scan", "mods.scan", "inventory.value", "notes.toggle"):
                    try:
                        grid.add(reg.get(command_id).title, reg.label(command_id))
                    except KeyError:
                        continue
                box.append(grid)
            box.append(ui.button("Open Settings → Hotkeys", lambda: self._settings("hotkeys"), kind="link"))
            return box

        def _extra_game(self) -> Gtk.Widget:
            box = ui.vbox(6)
            self.game_state = ui.StateStack(ui.vbox())
            self.game_state.show_loading("Looking for Path of Exile 2…")
            box.append(self.game_state)
            box.append(ui.button("Choose or add an installation", lambda: self._settings("game"), kind="link"))

            def work():
                from core import platform as plat
                config = plat.load_config()
                report = plat.discover(config=config)
                if config.selected is None and report.best() is not None:
                    config.selected = report.best().identity
                    plat.save_config(config)
                    return report, report.best(), True
                return report, (report.find(config.selected.id) if config.selected else None), False
            ui.run_async(work, self._game_found,
                         lambda e: self.game_state.show_error("Discovery failed", str(e)))
            return box

        def _game_found(self, result) -> None:
            report, inst, chose = result
            if inst is None:
                self.game_state.show_empty("Not found yet", "Install PoE2 through Steam, or add its Wine/Proton "
                                           "prefix in Settings → Game installation.",
                                           icon_name="applications-games-symbolic")
                return
            detail = f"{inst.install_dir or '—'}\nFilter folder: {inst.filter_dir or 'start the game once'}"
            content = ui.Banner(("Selected " if chose else "Using ") + (inst.label or "Path of Exile 2"),
                                "success" if inst.usable else "warning", detail=detail)
            self.game_state.set_content(content)
            self.game_state.show_content()

        def _extra_league(self) -> Gtk.Widget:
            engine = self.ctx.economy
            if engine is None:
                return ui.inline_notice("Economy engine unavailable", "warning", dismissible=False)
            groups = engine.league_groups()
            options = [(getattr(l, "name", str(l)), getattr(l, "name", str(l)))
                       for g in ("official", "private") for l in groups.get(g, [])]
            current = engine.league
            if current not in [o[0] for o in options]:
                options.insert(0, (current, current))
            row = ui.dropdown_row("League", options, current,
                                  lambda v: v and engine.set_league(str(v)), width=280)
            box = ui.vbox(6)
            box.append(row)
            try:
                box.append(ui.caption(engine.status().label))
            except Exception:
                pass
            return box

        def _extra_done(self) -> Gtk.Widget:
            row = ui.hbox(8)
            for text, key in (("OpenExile Tips", "MultiTool Tips"), ("Settings", "Settings"),
                              ("Price Checker", "Price Checker")):
                row.append(ui.button(text, lambda k=key: self.ctx.open_tool(k)))
            return row

        def _settings(self, section: str) -> None:
            try:
                import tools.settings as settings_tool
                settings_tool.request_section(section)
            except Exception:
                pass
            self.ctx.open_tool("Settings")

        # ---- navigation
        def go(self, index: int) -> None:
            if index >= len(STEPS):
                self.finish()
                return
            self.index = max(0, index)
            self.stack.set_visible_child_name(STEPS[self.index][0])
            self.back.set_sensitive(self.index > 0)
            last = self.index == len(STEPS) - 1
            self.next.set_label("Finish" if last else "Next")
            ui.clear(self.dots)
            for i in range(len(STEPS)):
                dot = ui.label("●" if i == self.index else "○", "mt-gold" if i <= self.index else "mt-dim")
                self.dots.append(dot)
            self.set_subtitle(f"Step {self.index + 1} of {len(STEPS)}")

        def finish(self) -> None:
            mark_done()
            ui.toast(self, "Tour finished - Menu → Take the tour reopens it", "success")
            GLib.idle_add(lambda: (self.ctx.open_tool("Home"), False)[1])

    return OnboardingPage
