"""Command registry, accelerators and shortcut settings (PLT-02).  GTK-free, stdlib only.

Every user-triggerable action has a stable command ID (``wheel.open``, ``price.check`` ...).  A command
carries a *suggested* trigger (the application default from spec section 8.6).  The *effective* binding
(what is really in force: the default, a user override, or "unbound") is stored separately, so a changed
default never silently rewrites a user's choice and a user's choice never hides a new default.

    from core.commands import registry
    reg = registry()                       # process-wide registry backed by the JSON settings file
    reg.binding("price.check")             # -> Accelerator(Ctrl+E)
    reg.set_binding("price.check", "Ctrl+Alt+E")
    reg.label("wheel.open", keymap)        # -> "^" on a German layout, "`" on a US one

See docs/dev/input.md for the full API.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional, Protocol

__all__ = [
    "Accelerator", "AcceleratorError", "parse_accelerator", "format_accelerator", "keysym_label",
    "KeyRendering", "render_key_name", "Keymap", "Command", "Conflict", "BindingConflict",
    "CommandRegistry", "BindingStore", "JsonBindingStore", "CallbackBindingStore", "SettingsBindingStore",
    "MemoryBindingStore", "SettingsFileError",
    "CapabilityState", "Capability", "DEFAULT_COMMANDS", "RESERVED_CHORDS", "config_dir", "registry",
    "SCOPE_GLOBAL", "SCOPE_APP", "SCOPE_OBSERVE", "MODE_TOGGLE", "MODE_HOLD", "GRAVE_KEYCODE",
]

log = logging.getLogger(__name__)

APP_DIR_NAME = "poe2-multitool"
SETTINGS_VERSION = 1

SCOPE_GLOBAL = "global"    # works while the game has focus: needs a grab / portal / desktop shortcut
SCOPE_APP = "app"          # only inside a focused MultiTool window (never grabbed)
SCOPE_OBSERVE = "observe"  # a chord the game itself consumes (Ctrl+C); we react to its effect, never grab it

MODE_TOGGLE = "toggle"     # press opens, press again closes
MODE_HOLD = "hold"         # hold to show, release to select

#: X11 keycode (evdev 41 + 8) of the key left of "1" on ANSI/ISO keyboards: the physical grave position.
GRAVE_KEYCODE = 49


# --------------------------------------------------------------------------------------------------
# Capability vocabulary shared by every platform adapter (spec: "Platform adapter")
# --------------------------------------------------------------------------------------------------
class CapabilityState(str, Enum):
    AVAILABLE = "available"
    USER_ACTION_REQUIRED = "user-action-required"
    DENIED = "denied"
    TEMPORARILY_UNAVAILABLE = "temporarily-unavailable"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class Capability:
    """What an adapter can do right now, with a sentence a settings page can show verbatim."""
    state: CapabilityState
    detail: str = ""
    backend: str = ""

    @property
    def ok(self) -> bool:
        return self.state is CapabilityState.AVAILABLE

    def __str__(self) -> str:
        text = self.state.value.replace("-", " ")
        return f"{text}: {self.detail}" if self.detail else text


# --------------------------------------------------------------------------------------------------
# Accelerators
# --------------------------------------------------------------------------------------------------
class AcceleratorError(ValueError):
    """The text is not a usable key chord."""


MODIFIERS = ("ctrl", "alt", "shift", "super")          # canonical names, also the display order
_MOD_ALIASES = {
    "ctrl": "ctrl", "control": "ctrl", "ctl": "ctrl", "primary": "ctrl",
    "shift": "shift",
    "alt": "alt", "mod1": "alt", "option": "alt",
    "super": "super", "win": "super", "windows": "super", "logo": "super", "mod4": "super",
    "meta": "super", "cmd": "super",
}
_MOD_LABEL = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "super": "Super"}
_MOD_GTK = {"ctrl": "<Control>", "alt": "<Alt>", "shift": "<Shift>", "super": "<Super>"}
_MOD_PORTAL = {"ctrl": "CTRL", "alt": "ALT", "shift": "SHIFT", "super": "LOGO"}   # freedesktop shortcuts-spec

# Printable characters -> X keysym names.
_CHAR_KEYS = {
    "`": "grave", "~": "grave",   # the spec's "~" default means the physical grave/tilde key, unshifted
    "-": "minus", "=": "equal", "[": "bracketleft", "]": "bracketright", ";": "semicolon",
    "'": "apostrophe", ",": "comma", ".": "period", "/": "slash", "\\": "backslash", " ": "space",
    "+": "plus", "*": "asterisk", "#": "numbersign", "<": "less", ">": "greater", "^": "asciicircum",
    "!": "exclam", "@": "at", "$": "dollar", "%": "percent", "&": "ampersand", "(": "parenleft",
    ")": "parenright", "_": "underscore", ":": "colon", '"': "quotedbl", "?": "question", "|": "bar",
    "{": "braceleft", "}": "braceright",
}
# Case-insensitive friendly names -> X keysym names.
_NAMED_KEYS = {
    "esc": "Escape", "escape": "Escape", "enter": "Return", "return": "Return", "tab": "Tab",
    "space": "space", "spacebar": "space", "backspace": "BackSpace", "del": "Delete", "delete": "Delete",
    "ins": "Insert", "insert": "Insert", "home": "Home", "end": "End",
    "pgup": "Page_Up", "pageup": "Page_Up", "page_up": "Page_Up", "prior": "Page_Up",
    "pgdn": "Page_Down", "pgdown": "Page_Down", "pagedown": "Page_Down", "page_down": "Page_Down",
    "next": "Page_Down",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "pause": "Pause", "break": "Pause", "print": "Print", "printscreen": "Print", "prtsc": "Print",
    "scrolllock": "Scroll_Lock", "scroll_lock": "Scroll_Lock", "menu": "Menu",
    "capslock": "Caps_Lock", "caps_lock": "Caps_Lock", "numlock": "Num_Lock", "num_lock": "Num_Lock",
    "grave": "grave", "tilde": "grave", "backtick": "grave", "backquote": "grave",
    "asciitilde": "asciitilde", "plus": "plus", "minus": "minus", "comma": "comma", "period": "period",
}
_MODIFIER_KEYSYMS = {
    "Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Super_L", "Super_R", "Meta_L",
    "Meta_R", "Hyper_L", "Hyper_R", "ISO_Level3_Shift", "Caps_Lock", "Num_Lock",
}
# Keysym name -> what is printed on the key cap / what a user would call it.
_KEY_LABELS = {
    "grave": "`", "asciitilde": "~", "asciicircum": "^", "minus": "-", "equal": "=", "bracketleft": "[",
    "bracketright": "]", "semicolon": ";", "apostrophe": "'", "comma": ",", "period": ".", "slash": "/",
    "backslash": "\\", "plus": "+", "asterisk": "*", "numbersign": "#", "less": "<", "greater": ">",
    "exclam": "!", "at": "@", "dollar": "$", "percent": "%", "ampersand": "&", "parenleft": "(",
    "parenright": ")", "underscore": "_", "colon": ":", "quotedbl": '"', "question": "?", "bar": "|",
    "braceleft": "{", "braceright": "}",
    "space": "Space", "Escape": "Esc", "Return": "Enter", "BackSpace": "Backspace", "Delete": "Del",
    "Insert": "Ins", "Page_Up": "PgUp", "Page_Down": "PgDn", "Prior": "PgUp", "Next": "PgDn",
    "Print": "PrtSc", "Scroll_Lock": "ScrLk", "Up": "↑", "Down": "↓", "Left": "←",
    "Right": "→",
    "twosuperior": "²", "threesuperior": "³", "section": "§", "degree": "°", "onehalf": "½",
    "masculine": "º", "ordfeminine": "ª", "ccedilla": "ç", "ntilde": "ñ", "adiaeresis": "ä",
    "odiaeresis": "ö", "udiaeresis": "ü", "ssharp": "ß", "eacute": "é", "egrave": "è", "agrave": "à",
    "ugrave": "ù", "oslash": "ø", "aring": "å", "ae": "æ", "guillemotleft": "«", "guillemotright": "»",
    "dead_grave": "`", "dead_acute": "´", "dead_circumflex": "^", "dead_tilde": "~",
    "dead_diaeresis": "¨", "dead_cedilla": "¸", "dead_caron": "ˇ", "dead_abovering": "°",
}
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_GTK_RE = re.compile(r"<([^<>]+)>")


def _canonical_key(token: str) -> str:
    """Return the X keysym name for one key token, or raise AcceleratorError."""
    if token == "":
        raise AcceleratorError("no key given")
    if len(token) == 1:
        if token in _CHAR_KEYS:
            return _CHAR_KEYS[token]
        if token.isalpha() and token.isascii():
            return token.lower()
        if token.isdigit() and token.isascii():
            return token
        if token.isprintable() and not token.isspace():
            return "U%04X" % ord(token.lower())        # X11 unicode keysym name
        raise AcceleratorError(f"unsupported key {token!r}")
    low = token.lower()
    if low in _NAMED_KEYS:
        return _NAMED_KEYS[low]
    if re.fullmatch(r"f([1-9]|[12][0-9]|3[0-5])", low):
        return low.upper()
    if re.fullmatch(r"f[0-9]+", low):
        raise AcceleratorError(f"{token} does not exist (function keys are F1-F35)")
    if re.fullmatch(r"(kp|numpad|num)[ _]?[0-9]", low):
        return "KP_" + low[-1]
    if re.fullmatch(r"u[0-9a-f]{4,6}", low):
        return "U" + low[1:].upper()
    if _KEY_RE.match(token):
        if token in _MODIFIER_KEYSYMS:
            raise AcceleratorError(f"{token} is a modifier, not a key")
        return token                                    # raw keysym name; the backend validates it
    raise AcceleratorError(f"unsupported key {token!r}")


@dataclass(frozen=True)
class Accelerator:
    """One key chord: a set of modifiers plus one key.

    ``key`` is an X keysym name (``grave``, ``e``, ``F5``, ``Return``).  ``keycode`` is optional: when set
    the chord is bound by *physical position* (X11 keycode) and ``key`` is that position's name on a US
    layout, used only for text and comparison.  The text form is ``Ctrl+Shift+X`` or ``grave@49``.
    """
    key: str
    mods: frozenset = field(default_factory=frozenset)
    keycode: Optional[int] = None

    def __post_init__(self):
        unknown = set(self.mods) - set(MODIFIERS)
        if unknown:
            raise AcceleratorError(f"unknown modifier(s): {sorted(unknown)}")
        object.__setattr__(self, "mods", frozenset(self.mods))

    # identity used for conflict detection: the physical-position hint does not make a chord different
    @property
    def chord(self) -> tuple:
        return (tuple(m for m in MODIFIERS if m in self.mods), self.key)

    def same_chord(self, other: Optional["Accelerator"]) -> bool:
        return other is not None and self.chord == other.chord

    @property
    def ordered_mods(self) -> tuple:
        return tuple(m for m in MODIFIERS if m in self.mods)

    def to_text(self) -> str:
        """Stable settings/text form; ``parse_accelerator(a.to_text()) == a``."""
        key = self.key if self.keycode is None else f"{self.key}@{self.keycode}"
        if len(self.key) == 1 and self.key.isalpha():
            key = key.upper() if self.keycode is None else key
        return "+".join([_MOD_LABEL[m] for m in self.ordered_mods] + [key])

    def to_gtk(self) -> str:
        """GTK accelerator string (``<Control><Shift>x``) for Gtk.Application.set_accels_for_action."""
        return "".join(_MOD_GTK[m] for m in self.ordered_mods) + self.key

    def to_portal(self) -> str:
        """freedesktop shortcuts-spec trigger (``CTRL+SHIFT+x``) for GlobalShortcuts preferred_trigger."""
        return "+".join([_MOD_PORTAL[m] for m in self.ordered_mods] + [self.key])

    def label(self, key_label: Optional[str] = None) -> str:
        """Human text (``Ctrl+Shift+X``).  Pass ``key_label`` to substitute a locally rendered key name."""
        return "+".join([_MOD_LABEL[m] for m in self.ordered_mods] + [key_label or keysym_label(self.key)])

    def __str__(self) -> str:
        return self.label()


def _upper_char(char: str) -> str:
    """Key caps show capitals, but never turn one key into two letters (``ß`` stays ``ß``, not ``SS``)."""
    upper = char.upper()
    return upper if len(upper) == 1 else char


def keysym_label(name: str) -> str:
    """Key-cap text for an X keysym name: ``grave`` -> `` ` ``, ``e`` -> ``E``, ``Escape`` -> ``Esc``."""
    if name in _KEY_LABELS:
        return _KEY_LABELS[name]
    if len(name) == 1:
        return _upper_char(name)
    match = re.fullmatch(r"U([0-9A-Fa-f]{4,6})", name)
    if match:
        try:
            return _upper_char(chr(int(match.group(1), 16)))
        except (ValueError, OverflowError):
            return name
    if name.startswith("KP_"):
        return "Num " + name[3:].replace("_", " ")
    if name.startswith("dead_"):
        return name[5:].replace("_", " ")
    return name.replace("_", " ")


def parse_accelerator(text: str) -> Accelerator:
    """Parse ``Ctrl+Shift+X``, ``ctrl-e``, ``<Control><Shift>x``, ``CTRL+SHIFT+x``, ``~``, ``F5``, ``grave@49``.

    Raises AcceleratorError for empty text, modifier-only chords, duplicate keys or unknown tokens.
    """
    if not isinstance(text, str):
        raise AcceleratorError("accelerator must be text")
    raw = text.strip() if text.strip() else text    # a lone space is the Space key
    if raw == "":
        raise AcceleratorError("empty accelerator")
    tokens: list[str] = []
    if "<" in raw and ">" in raw and _GTK_RE.search(raw):
        tokens = _GTK_RE.findall(raw)
        rest = _GTK_RE.sub("", raw).strip()
        if rest:
            tokens.append(rest)
    elif raw in ("+", "-"):
        tokens = [raw]
    else:
        separator = "+"
        if "+" not in raw and "-" in raw and len(raw) > 1:
            separator = "-"                          # "ctrl-shift-x"
        body = raw
        trailing = None
        if len(body) > 1 and body.endswith(separator * 2):   # "Ctrl++" / "ctrl--": the key is the separator
            trailing, body = separator, body[:-2]
        elif len(body) > 1 and body.endswith(separator) and separator == "+":
            raise AcceleratorError(f"{text!r} ends with a separator")
        tokens = [part.strip() if part.strip() else part for part in body.split(separator)] if body else []
        if trailing:
            tokens.append(trailing)
    mods: set[str] = set()
    key: Optional[str] = None
    keycode: Optional[int] = None
    for index, token in enumerate(tokens):
        last = index == len(tokens) - 1
        low = token.lower()
        if not last:
            if low not in _MOD_ALIASES:
                raise AcceleratorError(f"{token!r} is not a modifier (only the last part may be a key)")
            name = _MOD_ALIASES[low]
            if name in mods:
                raise AcceleratorError(f"modifier {token!r} repeated")
            mods.add(name)
            continue
        if low in _MOD_ALIASES:
            raise AcceleratorError(f"{text!r} has modifiers but no key")
        if "@" in token and len(token) > 1 and not token.startswith("@"):
            token, _, code = token.rpartition("@")
            if not code.isdigit() or not 8 <= int(code) <= 255:
                raise AcceleratorError(f"bad keycode in {text!r} (expected 8-255)")
            keycode = int(code)
        key = _canonical_key(token)
    if key is None:
        raise AcceleratorError(f"{text!r} has no key")
    return Accelerator(key=key, mods=frozenset(mods), keycode=keycode)


def _coerce(value: "Accelerator | str | None") -> Optional[Accelerator]:
    if value is None or isinstance(value, Accelerator):
        return value
    if isinstance(value, str) and value.strip() == "" and value != " ":
        return None
    return parse_accelerator(value)


def format_accelerator(value: "Accelerator | str | None", keymap: "Keymap | None" = None,
                       unbound: str = "Unbound") -> str:
    """Display text for an accelerator (or ``unbound`` for None), with the locally correct key name."""
    accel = _coerce(value)
    if accel is None:
        return unbound
    return render_key_name(accel, keymap).label


class Keymap(Protocol):
    """What the current keyboard layout produces.  ``core.hotkeys.X11Keymap`` implements this."""

    def keysym_for_keycode(self, keycode: int) -> Optional[str]:
        """Unshifted keysym name the physical key produces, or None."""

    def keycode_for_keysym(self, name: str) -> Optional[int]:
        """Keycode that produces the keysym on this layout (any level), or None."""


@dataclass(frozen=True)
class KeyRendering:
    label: str                 # full chord, e.g. "Ctrl+^"
    key_label: str             # just the key as the local layout names it, e.g. "^"
    keysym: str                # local keysym name, e.g. "dead_circumflex"
    physical: bool             # bound by physical position
    dead: bool = False         # the local key is a dead key (composes accents when typing)
    missing: bool = False      # the key does not exist on this layout
    note: str = ""             # sentence for the setup page


_PHYSICAL_HINT = {GRAVE_KEYCODE: "the key left of 1, under Esc"}


def render_key_name(accel: Accelerator, keymap: "Keymap | None" = None) -> KeyRendering:
    """Describe an accelerator in terms of the user's keyboard layout.

    For a physical binding (``grave@49``) the label is whatever that key produces locally (``^`` on a German
    layout, ``²`` on French AZERTY).  For a symbolic binding it reports when the key is absent.
    Without a keymap the US name is used.
    """
    keysym, dead, missing, notes = accel.key, False, False, []
    if accel.keycode is not None:
        hint = _PHYSICAL_HINT.get(accel.keycode)
        if hint:
            notes.append(f"Physical key: {hint}.")
        if keymap is not None:
            local = keymap.keysym_for_keycode(accel.keycode)
            if local:
                keysym = local
            else:
                missing = True
                notes.append("This keyboard has no key at that position.")
    elif keymap is not None and keymap.keycode_for_keysym(accel.key) is None:
        missing = True
        notes.append(f"The current keyboard layout has no {keysym_label(accel.key)} key.")
    if keysym.startswith("dead_"):
        dead = True
        notes.append("On this layout it is a dead key: it works as a shortcut, but typing the character "
                     "takes two presses.")
    key_label = keysym_label(keysym)
    return KeyRendering(label=accel.label(key_label), key_label=key_label, keysym=keysym,
                        physical=accel.keycode is not None, dead=dead, missing=missing, note=" ".join(notes))


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Command:
    """A stable, user-triggerable action.

    id           stable dotted identifier; never shown, never renamed
    title        short name for settings and the portal dialog
    default      suggested trigger text (see parse_accelerator) or None for "unbound by default"
    scope        SCOPE_GLOBAL / SCOPE_APP / SCOPE_OBSERVE
    destination  catalog destination key this command opens, if it is a plain "open tool" command
    when         "always" or "game": global grabs for "game" commands are only held while the game is focused
    hold_capable the command supports hold-to-show / release-to-select as well as press-to-toggle
    """
    id: str
    title: str
    default: Optional[str] = None
    scope: str = SCOPE_GLOBAL
    description: str = ""
    destination: Optional[str] = None
    when: str = "game"
    hold_capable: bool = False
    category: str = "Overlays"

    def __post_init__(self):
        if not re.fullmatch(r"[a-z][a-z0-9]*(\.[a-z][a-z0-9_]*)+", self.id):
            raise ValueError(f"command id {self.id!r} must look like 'area.action'")
        if self.scope not in (SCOPE_GLOBAL, SCOPE_APP, SCOPE_OBSERVE):
            raise ValueError(f"unknown scope {self.scope!r}")
        if self.when not in ("always", "game"):
            raise ValueError(f"unknown 'when' {self.when!r}")
        if self.default is not None:
            parse_accelerator(self.default)             # fail at registration, not at first use

    @property
    def suggested(self) -> Optional[Accelerator]:
        return parse_accelerator(self.default) if self.default else None


#: Defaults from Linux-Technical-Specification.md section 8.6 (Windows build 1.2.0.7).  ``item.info`` has no
#: documented default and ships unbound.  ``dashboard.toggle`` (Ctrl+Space) is named only by the Windows
#: settings text "Ctrl+Space and Selection Wheel will take focus" (Live settings/02 MultiTool).
DEFAULT_COMMANDS: tuple = (
    Command("wheel.open", "Selection Wheel", f"grave@{GRAVE_KEYCODE}", SCOPE_GLOBAL,
            "Open the radial tool menu over the game.", when="always", hold_capable=True),
    Command("dashboard.toggle", "Show OpenExile", "Ctrl+Space", SCOPE_GLOBAL,
            "Show or hide the OpenExile dashboard.", destination="Home", when="always"),
    Command("price.check", "Price Checker", "Ctrl+E", SCOPE_GLOBAL,
            "Price the item under the cursor.", destination="Price Checker"),
    Command("price.market", "Show item market link", "Ctrl+Shift+E", SCOPE_GLOBAL,
            "Show a market search beside the cursor for the item you copied.", destination="Price Checker"),
    Command("item.copy", "Copy item / quick preview", "Ctrl+C", SCOPE_OBSERVE,
            "The game's own copy shortcut. OpenExile reads the copied text; it never grabs this key.",
            category="Game"),
    Command("item.info", "Item Info", None, SCOPE_GLOBAL,
            "Explain the copied item's modifiers and tiers.", destination="Item Info"),
    Command("ascendancy.picker", "Class Ascendancy Picker", "Shift+K", SCOPE_GLOBAL,
            "Open the ascendancy picker.", destination="Ascendancy"),
    Command("ritual.scan", "Ritual Loot", "F5", SCOPE_GLOBAL,
            "Scan the Ritual favour window.", destination="Ritual Loot"),
    Command("runes.scan", "Rune Rewards", "F6", SCOPE_GLOBAL,
            "Read one frame of the Runeshape Combinations panel.", destination="Rune Rewards"),
    Command("well.scan", "Well of Souls", "F8", SCOPE_GLOBAL,
            "Scan the Well of Souls choices.", destination="Well of Souls"),
    Command("mods.scan", "Revealed Mods", "F9", SCOPE_GLOBAL,
            "Scan revealed modifiers.", destination="Revealed Mods"),
    Command("inventory.value", "Inventory Value", "F10", SCOPE_GLOBAL,
            "Value the open inventory.", destination="Inventory Value"),
    Command("notes.toggle", "In-game Notes", "Ctrl+Shift+X", SCOPE_GLOBAL,
            "Show or hide the notes overlay.", destination="Notes"),
    Command("whiteboard.undo", "Whiteboard undo", "Ctrl+Z", SCOPE_APP,
            "Undo the last stroke.", category="Whiteboard"),
    Command("whiteboard.redo", "Whiteboard redo", "Ctrl+Y", SCOPE_APP,
            "Redo the last undone stroke.", category="Whiteboard"),
    Command("tab.new", "New workspace tab", "Ctrl+T", SCOPE_APP, "Open a new workspace tab.",
            category="Workspace"),
    Command("tab.close", "Close workspace tab", "Ctrl+W", SCOPE_APP, "Close the current workspace tab.",
            category="Workspace"),
    Command("tab.restore", "Restore workspace tab", "Ctrl+Shift+T", SCOPE_APP,
            "Reopen the last closed workspace tab.", category="Workspace"),
)

#: Chords other software on a gaming desktop takes by default.  Binding one is allowed but warned about.
RESERVED_CHORDS: dict = {
    "Shift+Tab": "Steam Overlay (Steam default)",
    "F12": "Steam screenshot (Steam default)",
}


@dataclass(frozen=True)
class Conflict:
    """Two commands on one chord (``kind="duplicate"``) or a chord other software owns (``"reserved"``)."""
    kind: str
    accelerator: Accelerator
    command_ids: tuple
    severity: str            # "error": cannot both work; "warning": works but surprising
    detail: str

    def __str__(self) -> str:
        return self.detail


class BindingConflict(ValueError):
    """Raised by CommandRegistry.set_binding when the chord is taken (pass force=True to bind anyway)."""

    def __init__(self, conflicts: list):
        self.conflicts = conflicts
        super().__init__("; ".join(c.detail for c in conflicts))


# --------------------------------------------------------------------------------------------------
# Settings storage seam
# --------------------------------------------------------------------------------------------------
def config_dir() -> Path:
    """``$XDG_CONFIG_HOME/poe2-multitool`` (not created)."""
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP_DIR_NAME


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON through a temp file + rename so a crash never leaves a half-written settings file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True, ensure_ascii=False)
            stream.write("\n")
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


class SettingsFileError(OSError):
    """A settings file exists but could not be used (raised only by ``read_json(..., strict=True)``)."""


def read_json(path: Path, strict: bool = False) -> dict:
    """Read a JSON object.  A missing file yields ``{}``.

    A corrupt file (bad JSON, bad UTF-8, or not an object) is moved aside to ``*.corrupt`` so the next save
    starts clean and the user's data is kept for inspection.  A file that exists but cannot be *read*
    (permissions, I/O error, a directory) is left untouched.  ``strict=False`` returns ``{}`` in both
    cases; ``strict=True`` raises ``SettingsFileError`` with a sentence fit for the user.
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        if strict:
            raise SettingsFileError(f"{path} could not be read: {exc.strerror or exc}") from exc
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("the top level is not a JSON object")
    except ValueError as exc:                     # JSONDecodeError and UnicodeDecodeError are ValueErrors
        backup = path.with_name(path.name + ".corrupt")
        try:
            os.replace(path, backup)
            where = f"; it was kept as {backup.name}"
        except OSError:
            where = ""
        if strict:
            raise SettingsFileError(f"{path.name} was damaged ({exc}){where}. Defaults are in use.") from exc
        return {}
    return data


class BindingStore(Protocol):
    """Where shortcut settings live.  Swap JsonBindingStore for a core.storage-backed one without touching
    the registry: ``CommandRegistry(store=CallbackBindingStore(settings.get_json, settings.set_json))``."""

    def load(self) -> dict: ...
    def save(self, data: dict) -> None: ...


class JsonBindingStore:
    """Default store: ``$XDG_CONFIG_HOME/poe2-multitool/shortcuts.json``."""

    def __init__(self, path: "Path | str | None" = None):
        self.path = Path(path) if path else config_dir() / "shortcuts.json"
        self._unreadable = False

    def load(self) -> dict:
        """Raises SettingsFileError for a damaged (moved aside) or unreadable file."""
        self._unreadable = False
        try:
            return read_json(self.path, strict=True)
        except SettingsFileError:
            # a damaged file has been moved aside and may be replaced; an unreadable one must not be
            self._unreadable = self.path.exists()
            raise

    def save(self, data: dict) -> None:
        if self._unreadable:
            raise SettingsFileError(f"{self.path} exists but could not be read; not overwriting it")
        write_json_atomic(self.path, data)


class CallbackBindingStore:
    """Adapter seam for ``core.storage`` settings: give it a getter returning a dict (or None) and a setter."""

    def __init__(self, getter: Callable[[], Optional[dict]], setter: Callable[[dict], None]):
        self._get, self._set = getter, setter

    def load(self) -> dict:
        data = self._get()
        return data if isinstance(data, dict) else {}

    def save(self, data: dict) -> None:
        self._set(data)


class SettingsBindingStore:
    """Keep the shortcut document inside ``core.storage.Settings`` under one key::

        CommandRegistry(store=SettingsBindingStore(settings))      # key "input.shortcuts"

    Duck-typed: anything with ``get_dict(key)`` and ``set(key, value)`` works.
    """

    def __init__(self, settings: Any, key: str = "input.shortcuts"):
        self.settings, self.key = settings, key

    def load(self) -> dict:
        data = self.settings.get_dict(self.key)
        return dict(data) if isinstance(data, dict) else {}

    def save(self, data: dict) -> None:
        self.settings.set(self.key, data)


class MemoryBindingStore:
    """Non-persistent store for tests and throwaway sessions."""

    def __init__(self, data: Optional[dict] = None):
        self.data = dict(data or {})
        self.saves = 0

    def load(self) -> dict:
        return json.loads(json.dumps(self.data))

    def save(self, data: dict) -> None:
        self.data = json.loads(json.dumps(data))
        self.saves += 1


# --------------------------------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------------------------------
_UNSET = object()


class CommandRegistry:
    """Commands, their effective bindings, conflict detection and persistence.

    Stored document (version 1)::

        {"version": 1,
         "bindings": {"price.check": {"suggested": "Ctrl+E", "effective": "Ctrl+Alt+E"},
                      "ritual.scan": {"suggested": "F5", "effective": null}},      # null = unbound
         "modes":    {"wheel.open": "hold"},
         "granted":  {"wheel.open": {"backend": "portal", "trigger": "Meta+`"}}}

    Only customised commands appear under ``bindings``; everything else follows the current default.
    """

    def __init__(self, store: Optional[BindingStore] = None, commands: Iterable[Command] = DEFAULT_COMMANDS):
        self._store: BindingStore = store if store is not None else MemoryBindingStore()
        self._commands: dict[str, Command] = {}
        self._overrides: dict[str, Optional[Accelerator]] = {}       # id -> user's binding (None = unbound)
        self._override_base: dict[str, Optional[str]] = {}           # id -> suggested text when customised
        self._orphans: dict[str, dict] = {}                          # entries for commands not registered yet
        self._modes: dict[str, str] = {}
        self._granted: dict[str, dict] = {}
        self._listeners: list[Callable[[tuple], None]] = []
        self.load_errors: list[str] = []
        self.save_error: Optional[str] = None       # why the last save failed (None = saved fine)
        for command in commands:
            self._commands[command.id] = command
        self.load()

    # ---- commands -------------------------------------------------------------------------------
    def register(self, command: Command, replace: bool = False) -> Command:
        """Add a command (tools may register their own).  Stored bindings for its id are honoured."""
        if command.id in self._commands and not replace:
            if self._commands[command.id] == command:
                return command
            raise ValueError(f"command {command.id!r} is already registered")
        self._commands[command.id] = command
        if command.id in self._orphans:
            self._adopt(command.id, self._orphans.pop(command.id))
        self._emit((command.id,))
        return command

    def get(self, command_id: str) -> Command:
        try:
            return self._commands[command_id]
        except KeyError:
            raise KeyError(f"unknown command {command_id!r}") from None

    def __contains__(self, command_id: object) -> bool:
        return command_id in self._commands

    def __iter__(self) -> Iterator[Command]:
        return iter(self._commands.values())

    def __len__(self) -> int:
        return len(self._commands)

    def commands(self, scope: Optional[str] = None) -> list:
        return [c for c in self._commands.values() if scope is None or c.scope == scope]

    def for_destination(self, destination: str) -> Optional[Command]:
        """The command that opens a catalog destination key, if any (for showing shortcuts on tiles)."""
        return next((c for c in self._commands.values() if c.destination == destination), None)

    # ---- bindings -------------------------------------------------------------------------------
    def suggested(self, command_id: str) -> Optional[Accelerator]:
        return self.get(command_id).suggested

    def binding(self, command_id: str) -> Optional[Accelerator]:
        """The effective binding: the user's override when customised, else the suggested trigger."""
        command = self.get(command_id)
        if command_id in self._overrides:
            return self._overrides[command_id]
        return command.suggested

    def is_custom(self, command_id: str) -> bool:
        self.get(command_id)
        return command_id in self._overrides

    def bindings(self, scope: Optional[str] = None) -> dict:
        """``{command_id: Accelerator}`` for every bound command (optionally of one scope)."""
        result = {}
        for command in self.commands(scope):
            accel = self.binding(command.id)
            if accel is not None:
                result[command.id] = accel
        return result

    def conflicts_for(self, accelerator: "Accelerator | str | None", exclude: Optional[str] = None) -> list:
        """Conflicts that binding ``accelerator`` to command ``exclude`` would create."""
        accel = _coerce(accelerator)
        if accel is None:
            return []
        found = []
        own = self._commands.get(exclude) if exclude else None
        for command in self._commands.values():
            if command.id == exclude or not accel.same_chord(self.binding(command.id)):
                continue
            found.append(self._duplicate(accel, own, command))
        for text, owner in RESERVED_CHORDS.items():
            if accel.same_chord(parse_accelerator(text)) and (own is None or own.scope == SCOPE_GLOBAL):
                ids = (exclude,) if exclude else ()
                found.append(Conflict("reserved", accel, ids, "warning",
                                      f"{accel.label()} is normally used by {owner}."))
        return found

    def _duplicate(self, accel: Accelerator, own: Optional[Command], other: Command) -> Conflict:
        ids = tuple(i for i in ((own.id if own else None), other.id) if i)
        mine = f"{own.title} and " if own else ""
        if other.scope == SCOPE_OBSERVE or (own is not None and own.scope == SCOPE_OBSERVE):
            game = other if other.scope == SCOPE_OBSERVE else own
            return Conflict("duplicate", accel, ids, "warning",
                            f"{accel.label()} is the game's own shortcut for {game.title}; grabbing it "
                            f"would stop it reaching the game.")
        if own is not None and own.scope != other.scope:
            return Conflict("duplicate", accel, ids, "warning",
                            f"{mine}{other.title} both use {accel.label()}; the global shortcut wins even "
                            f"inside OpenExile windows.")
        return Conflict("duplicate", accel, ids, "error",
                        f"{mine}{other.title} both use {accel.label()}.")

    def conflicts(self) -> list:
        """Every conflict among the current effective bindings (each pair reported once)."""
        found, seen = [], set()
        for command in self._commands.values():
            accel = self.binding(command.id)
            if accel is None:
                continue
            for conflict in self.conflicts_for(accel, exclude=command.id):
                key = (conflict.kind, conflict.accelerator.chord, tuple(sorted(conflict.command_ids)))
                if key not in seen:
                    seen.add(key)
                    found.append(conflict)
        return found

    def set_binding(self, command_id: str, accelerator: "Accelerator | str | None", *, force: bool = False,
                    save: bool = True) -> list:
        """Set the effective binding (None or "" unbinds).  Returns the non-fatal conflicts (warnings).

        Raises BindingConflict when another command of an overlapping scope already uses the chord,
        unless ``force=True`` (the caller has shown the conflict and the user insisted).
        Raises AcceleratorError for unparsable text.  SCOPE_OBSERVE commands cannot be rebound.
        """
        command = self.get(command_id)
        if command.scope == SCOPE_OBSERVE:
            raise ValueError(f"{command.title} is the game's own shortcut; change it in the game.")
        accel = _coerce(accelerator)
        conflicts = self.conflicts_for(accel, exclude=command_id)
        errors = [c for c in conflicts if c.severity == "error"]
        if errors and not force:
            raise BindingConflict(errors)
        suggested = command.suggested
        if accel == suggested:
            changed = self._overrides.pop(command_id, _UNSET) is not _UNSET
            self._override_base.pop(command_id, None)
        else:
            changed = self._overrides.get(command_id, _UNSET) != accel
            self._overrides[command_id] = accel
            self._override_base[command_id] = command.default
        if changed:
            self._granted.pop(command_id, None)
            if save:
                self.save()
            self._emit((command_id,))
        return conflicts

    def clear_binding(self, command_id: str) -> None:
        """Unbind the command (it stays unbound even if the default changes)."""
        self.set_binding(command_id, None, force=True)

    def reset(self, command_id: str) -> list:
        """Return to the suggested trigger.  Returns conflicts the default now has (never raises)."""
        return self.set_binding(command_id, self.get(command_id).suggested, force=True)

    def reset_all(self) -> None:
        changed = tuple(self._overrides)
        self._overrides.clear()
        self._override_base.clear()
        self._modes.clear()
        self._granted.clear()
        self.save()
        if changed:
            self._emit(changed)

    def match(self, accelerator: "Accelerator | str", scope: Optional[str] = SCOPE_APP) -> Optional[Command]:
        """The command bound to a chord (for window-local key handlers)."""
        accel = _coerce(accelerator)
        for command in self.commands(scope):
            if accel is not None and accel.same_chord(self.binding(command.id)):
                return command
        return None

    def label(self, command_id: str, keymap: "Keymap | None" = None, unbound: str = "Unbound") -> str:
        """Display text of the effective binding with the locally correct key name."""
        return format_accelerator(self.binding(command_id), keymap, unbound)

    # ---- activation mode (press-to-toggle vs hold/release) -----------------------------------------
    def mode(self, command_id: str) -> str:
        command = self.get(command_id)
        return self._modes.get(command_id, MODE_TOGGLE) if command.hold_capable else MODE_TOGGLE

    def set_mode(self, command_id: str, mode: str) -> None:
        command = self.get(command_id)
        if mode not in (MODE_TOGGLE, MODE_HOLD):
            raise ValueError(f"unknown mode {mode!r}")
        if mode == MODE_HOLD and not command.hold_capable:
            raise ValueError(f"{command.title} does not support hold/release")
        if self.mode(command_id) != mode:
            if mode == MODE_TOGGLE:
                self._modes.pop(command_id, None)
            else:
                self._modes[command_id] = mode
            self.save()
            self._emit((command_id,))

    # ---- what a backend actually granted (portal trigger description etc.) -------------------------
    def record_grant(self, command_id: str, backend: str, trigger: str) -> None:
        """Remember the trigger a backend really assigned (the portal may differ from what we asked)."""
        entry = {"backend": backend, "trigger": trigger}
        if command_id in self._commands and self._granted.get(command_id) != entry:
            self._granted[command_id] = entry
            self.save()

    def granted(self, command_id: str) -> Optional[dict]:
        entry = self._granted.get(command_id)
        return dict(entry) if entry else None

    # ---- change notification -----------------------------------------------------------------------
    def subscribe(self, callback: Callable[[tuple], None]) -> Callable[[], None]:
        """``callback(changed_command_ids)`` after bindings/modes change.  Returns an unsubscribe function."""
        self._listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)
        return unsubscribe

    def _emit(self, ids: tuple) -> None:
        for callback in list(self._listeners):
            try:
                callback(ids)
            except Exception:                           # one broken listener must not stop the others
                log.exception("shortcut settings listener failed")

    # ---- persistence -------------------------------------------------------------------------------
    def _adopt(self, command_id: str, entry: dict) -> None:
        if not isinstance(entry, dict) or "effective" not in entry:
            return
        effective = entry.get("effective")
        try:
            accel = None if effective in (None, "") else parse_accelerator(effective)
        except AcceleratorError as exc:
            self.load_errors.append(f"{command_id}: {exc}")
            return
        if accel == self._commands[command_id].suggested:
            return
        self._overrides[command_id] = accel
        self._override_base[command_id] = entry.get("suggested")

    def load(self) -> None:
        """(Re)read the store.  Unknown ids are kept for commands registered later; bad entries are skipped."""
        self._overrides.clear()
        self._override_base.clear()
        self._orphans.clear()
        self.load_errors = []
        try:
            data = self._store.load() or {}
        except Exception as exc:                        # a broken store must not stop the app starting
            self.load_errors.append(f"settings could not be read: {exc}")
            data = {}
        if not isinstance(data, dict):
            self.load_errors.append("settings could not be read: the stored document is not an object")
            data = {}
        bindings = data.get("bindings") if isinstance(data.get("bindings"), dict) else {}
        for command_id, entry in bindings.items():
            if command_id in self._commands:
                self._adopt(command_id, entry)
            elif isinstance(entry, dict):
                self._orphans[command_id] = entry
        modes = data.get("modes") if isinstance(data.get("modes"), dict) else {}
        self._modes = {k: v for k, v in modes.items() if v in (MODE_TOGGLE, MODE_HOLD)}
        granted = data.get("granted") if isinstance(data.get("granted"), dict) else {}
        self._granted = {k: {"backend": str(v.get("backend") or ""), "trigger": str(v.get("trigger") or "")}
                         for k, v in granted.items() if isinstance(v, dict)}

    def to_dict(self) -> dict:
        bindings = dict(self._orphans)
        for command_id, accel in self._overrides.items():
            bindings[command_id] = {"suggested": self._override_base.get(command_id),
                                    "effective": accel.to_text() if accel else None}
        return {"version": SETTINGS_VERSION, "bindings": bindings, "modes": dict(self._modes),
                "granted": {k: dict(v) for k, v in self._granted.items()}}

    def save(self) -> bool:
        """Write the document.  Never raises: a failure (full disk, read-only config) is logged and kept in
        ``save_error`` while the in-memory bindings stay in force.  Returns True when written."""
        try:
            self._store.save(self.to_dict())
        except Exception as exc:
            self.save_error = f"shortcut settings could not be saved: {exc}"
            log.warning("%s", self.save_error)
            return False
        self.save_error = None
        return True

    def describe(self, keymap: "Keymap | None" = None) -> list:
        """Rows for a settings page: one dict per command with suggested/effective text and conflicts."""
        rows = []
        for command in self._commands.values():
            accel = self.binding(command.id)
            rows.append({
                "id": command.id, "title": command.title, "description": command.description,
                "category": command.category, "scope": command.scope,
                "suggested": format_accelerator(command.suggested, keymap),
                "effective": format_accelerator(accel, keymap),
                "custom": command.id in self._overrides, "mode": self.mode(command.id),
                "granted": self.granted(command.id),
                "conflicts": [c.detail for c in self.conflicts_for(accel, exclude=command.id)],
            })
        return rows


_default_registry: Optional[CommandRegistry] = None


def registry() -> CommandRegistry:
    """The process-wide registry, backed by the JSON settings file under XDG config."""
    global _default_registry
    if _default_registry is None:
        _default_registry = CommandRegistry(store=JsonBindingStore())
    return _default_registry
