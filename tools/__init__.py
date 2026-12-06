"""Tool plug-ins. One module per destination (or family of destinations).

Contract for `tools/<name>.py`:
    KEYS = ("Price Checker",)            # catalog destination keys this module serves (literal tuple)
    DESTINATIONS = {                      # optional, literal dict: only for keys absent from catalog.py
        "New Key": ("Title", "Group", "icon", "One-line detail"),
    }
    def build(ctx, key) -> Gtk.Widget    # called once per key; the result is cached by the dashboard

A module that exists here makes its keys available on the dashboard and wheel automatically.
This file is import-light on purpose: it never imports GTK or the plug-ins until build().
"""
import ast
import importlib
from pathlib import Path

_DIR = Path(__file__).resolve().parent


def _literal(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            try:
                return ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                return None
    return None


def _scan():
    modules, extra = {}, {}
    for path in sorted(_DIR.glob("*.py")):
        if path.name.startswith("_"):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, OSError):
            continue
        keys = _literal(tree, "KEYS") or ()
        if isinstance(keys, str):
            keys = (keys,)
        for key in keys:
            modules[key] = path.stem
        for key, spec in (_literal(tree, "DESTINATIONS") or {}).items():
            extra[key] = tuple(spec)
    return modules, extra


MODULES, EXTRA_DESTINATIONS = _scan()


def build(key, ctx):
    return importlib.import_module("tools." + MODULES[key]).build(ctx, key)
