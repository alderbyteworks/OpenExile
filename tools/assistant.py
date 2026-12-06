"""AI Assistant: chat with an OpenRouter model about builds, crafting and regex (replaces panels.assistant).

The key comes only from OPENROUTER_API_KEY in the environment or the checkout's .env (openrouter.py);
the model, system prompt and history length are preferences (Settings → AI assistant). Requests run
through core.ui.run_async; the conversation is kept in memory only.
"""
from __future__ import annotations

from typing import Any

KEYS = ("Assistant",)

PREF_DEFAULTS = {"model": "", "history": 20, "system_prompt": ""}
DEFAULT_SYSTEM = ("You are a concise assistant for Path of Exile 2 players using the OpenExile. "
                  "Answer about builds, crafting, trading, regex search strings and the campaign. "
                  "Say when you are unsure; game data may have changed since your training.")
SUGGESTED_MODELS = ("anthropic/claude-sonnet-4.5", "anthropic/claude-haiku-4.5", "openai/gpt-4o-mini",
                    "google/gemini-2.5-flash", "meta-llama/llama-3.3-70b-instruct")


def prefs():
    from core import storage
    return storage.get_settings().namespace("assistant", dict(PREF_DEFAULTS))


def build_messages(prompt: str, history: list, system: str, keep: int) -> list:
    """System prompt + the last ``keep`` history messages + the new prompt (GTK-free, tested)."""
    keep = max(0, int(keep))
    tail = history[-keep:] if keep else []
    return [{"role": "system", "content": system or DEFAULT_SYSTEM}, *tail, {"role": "user", "content": prompt}]


def build(ctx, key):
    return AssistantPage(ctx)


def _page_class():
    from gi.repository import Gtk
    from core import ui
    import openrouter

    class _AssistantPage(ui.Page):
        def __init__(self, ctx: Any):
            self.ctx = ctx
            self.prefs = prefs()
            self.history: list = []
            self.token = ui.Token()
            model = self.prefs.get_str("model") or openrouter.setting("OPENROUTER_MODEL", openrouter.DEFAULT_MODEL)
            self.model_label = ui.badge(model, "info", tooltip="Model (change in Settings → AI assistant)")
            clear = ui.button("New conversation", self.clear, icon_name="edit-clear-all-symbolic")
            settings = ui.button("Options", lambda: ctx.open_tool("Settings"), icon_name="emblem-system-symbolic",
                                 kind="flat")
            super().__init__(subtitle="Ask an OpenRouter model about builds, crafting, trade and regex",
                             toolbar=ui.Toolbar(self.model_label, end=[clear, settings]))
            from urllib.parse import urlsplit
            host = urlsplit(openrouter.setting("OPENROUTER_BASE_URL", openrouter.DEFAULT_BASE_URL)).hostname
            self.add(ui.label(f"Ask sends your prompt and selected chat history to {host} using your API key.",
                              "mt-muted", wrap=True))
            if not openrouter.configured():
                self.add(ui.Banner("OpenRouter key missing", "warning",
                                   detail="Set OPENROUTER_API_KEY in the environment or in .env at the checkout "
                                          "root, then reopen this page."))
            self.transcript = ui.vbox(10, margin=4)
            self.states = ui.StateStack(ui.scrolled(self.transcript, css="mt-textframe"))
            self.states.show_empty("Start a conversation", "Questions and answers appear here. Nothing is "
                                   "stored after you close the app.", icon_name="dialog-question-symbolic")
            self.states.set_vexpand(True)
            self.add(self.states)
            row = ui.hbox(8)
            self.entry = Gtk.Entry(hexpand=True, placeholder_text="Ask about builds, crafting, regex…")
            self.entry.connect("activate", lambda *_: self.submit())
            self.send = ui.button("Ask", self.submit, kind="primary", icon_name="mail-send-symbolic")
            row.append(self.entry)
            row.append(self.send)
            self.add(row)

        def _bubble(self, who: str, text: str, kind: str = "") -> None:
            card = ui.Card(kind="raised" if who == "You" else "")
            card.add(ui.label(who, "mt-kicker"))
            body = ui.rich_text(text) if who == "AI" else ui.label(text, wrap=True, selectable=True)
            if kind:
                body.add_css_class(kind)
            card.add(body)
            self.transcript.append(card)
            self.states.show_content()

        def clear(self) -> None:
            self.token.cancel()
            self.history.clear()
            ui.clear(self.transcript)
            self._busy(False)
            self.states.show_empty("Start a conversation", "Questions and answers appear here.",
                                   icon_name="dialog-question-symbolic")

        def _busy(self, busy: bool) -> None:
            self.entry.set_sensitive(not busy)
            self.send.set_sensitive(not busy)
            self.send.set_label("Asking…" if busy else "Ask")
            if not busy:
                self.entry.grab_focus()

        def submit(self) -> None:
            prompt = self.entry.get_text().strip()
            if not prompt:
                return
            self.entry.set_text("")
            self._bubble("You", prompt)
            self._busy(True)
            messages = build_messages(prompt, self.history, self.prefs.get_str("system_prompt"),
                                      self.prefs.get_int("history"))
            model = self.prefs.get_str("model") or None
            ui.run_async(lambda: openrouter.chat(messages, model=model),
                         lambda reply: self._done(prompt, reply), self._failed, token=self.token.renew())

        def _done(self, prompt: str, reply: Any) -> None:
            text = reply if isinstance(reply, str) else str(reply)
            self.history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": text}])
            del self.history[:-40]
            self._bubble("AI", text)
            self._busy(False)

        def _failed(self, error: Exception) -> None:
            self._bubble("Error", str(error) or repr(error), "mt-down")
            self._busy(False)

    return _AssistantPage


def AssistantPage(ctx):
    return _page_class()(ctx)
