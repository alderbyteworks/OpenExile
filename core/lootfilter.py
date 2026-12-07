"""Loot filter engine: parse, edit, validate, diff, write, tier (CFT-08, AUX-04). GTK-free, stdlib only.

The parser turns a Path of Exile 2 ``.filter`` file into an ordered syntax tree that keeps every byte:
comments, blank lines, unknown directives, inline comments, indentation, mixed line endings and a BOM.
``FilterDocument.parse(text).serialise() == text`` for any input. Only lines that were edited are
re-rendered; everything else is emitted from its original text.

    doc = FilterDocument.parse(path.read_text())
    block = doc.blocks[3]
    block.set_action("SetFontSize", [45])
    issues = validate(doc)
    print("".join(unified_diff(original, doc.serialise())))

Writing goes through :func:`write_filter` (backup, conflict check, temporary sibling + ``os.replace`` via
``core.storage.atomic_write``) and, for the game folder, :func:`save_to_game`, which revalidates the
selected installation with ``core.platform.prepare_filter_write`` before every write.

Block categories and tiers come from ``$type->...`` / ``$tier->...`` tags in a block header comment
(NeverSink convention, also produced by :func:`generate_master_filter`), then from the nearest section
heading comment, then from the ``Class`` condition.
"""
from __future__ import annotations

import ctypes
import difflib
import hashlib
import json
import os
import re
import select
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

__all__ = [
    "BLOCK_KEYWORDS", "CONDITIONS", "ACTIONS", "MINIMAP_COLORS", "MINIMAP_SHAPES", "EFFECT_COLORS",
    "Line", "Block", "FilterDocument", "LabelStyle", "Issue", "validate", "unified_diff", "change_summary",
    "FilterSession", "ConflictError", "WriteResult", "write_filter", "save_to_game", "file_digest",
    "read_filter_file", "list_backups", "Backup", "recover_interrupted", "FilterLocation", "FilterFileInfo",
    "locate_filters", "list_filter_files", "match_item", "MatchResult", "item_attributes",
    "CURRENCY_UNITS", "PricedItem", "assign_tiers", "price_items", "MasterProfile", "TierStyle",
    "default_profiles", "generate_master_filter", "apply_tiers", "load_profiles", "save_profiles",
    "RELOAD_STEPS", "sample_filter_path", "safe_name",
    "with_item_overrides", "normalize_override", "normalize_overrides", "override_style", "override_from_style",
    "has_item_overrides", "applied_item_overrides", "OVERRIDE_DEFAULTS", "CatalogItem", "CategoryInfo",
    "filter_base_names", "item_catalog", "search_catalog", "category_items", "ground_label_names",
    "FilterVisits", "AreaState", "AreaWatch", "find_client_log", "location_summary", "session_summary",
]

# ------------------------------------------------------------------------------------------------------
# Vocabulary
# ------------------------------------------------------------------------------------------------------

BLOCK_KEYWORDS = ("Show", "Hide", "Minimal")
TOP_DIRECTIVES = ("Import",)
OPERATORS = ("==", "!=", "<=", ">=", "=", "<", ">", "!")
_OPERATOR_RE = re.compile(r"^(==|!=|<=|>=|=|<|>|!)(\d*)$")

# kind: "str" (list of names, substring or exact), "num" (comparison), "bool", "rarity"
CONDITIONS: dict[str, str] = {
    "Class": "str", "BaseType": "str", "HasExplicitMod": "str", "HasImplicitMod": "str",
    "HasEnchantment": "str", "EnchantmentPassiveNode": "str", "ArchnemesisMod": "str",
    "Rarity": "rarity",
    "ItemLevel": "num", "DropLevel": "num", "AreaLevel": "num", "Quality": "num", "Sockets": "num",
    "LinkedSockets": "num", "SocketGroup": "str", "StackSize": "num", "GemLevel": "num", "MapTier": "num",
    "WaystoneTier": "num", "Width": "num", "Height": "num", "BaseArmour": "num", "BaseEvasion": "num",
    "BaseEnergyShield": "num", "BaseWard": "num", "BaseDefencePercentile": "num",
    "UnidentifiedItemTier": "num", "CorruptedMods": "num", "EnchantmentPassiveNum": "num",
    "Corrupted": "bool", "Identified": "bool", "Mirrored": "bool", "TwiceCorrupted": "bool",
    "AnyEnchantment": "bool", "FracturedItem": "bool", "SynthesisedItem": "bool", "Replica": "bool",
    "ElderItem": "bool", "ShaperItem": "bool", "HasInfluence": "str", "Scourged": "bool",
    "UberBlightedMap": "bool", "BlightedMap": "bool", "Foulborn": "bool", "Sanctified": "bool",
    "HasVaalUniqueMod": "bool", "IsVaalUnique": "bool",
}
ACTIONS: dict[str, str] = {
    "SetFontSize": "font", "SetTextColor": "color", "SetBorderColor": "color", "SetBackgroundColor": "color",
    "PlayAlertSound": "sound", "PlayAlertSoundPositional": "sound", "CustomAlertSound": "custom",
    "CustomAlertSoundOptional": "custom", "DisableDropSound": "flag", "EnableDropSound": "flag",
    "DisableDropSoundIfAlertSound": "flag", "EnableDropSoundIfAlertSound": "flag", "MinimapIcon": "minimap",
    "PlayEffect": "effect", "Continue": "flag",
}
STYLE_ACTIONS = ("SetFontSize", "SetTextColor", "SetBorderColor", "SetBackgroundColor")
RARITIES = ("Normal", "Magic", "Rare", "Unique")
MINIMAP_COLORS = ("Red", "Green", "Blue", "Brown", "White", "Yellow", "Cyan", "Grey", "Orange", "Pink", "Purple")
MINIMAP_SHAPES = ("Circle", "Diamond", "Hexagon", "Square", "Star", "Triangle", "Cross", "Moon", "Raindrop",
                  "Kite", "Pentagon", "UpsideDownHouse")
EFFECT_COLORS = MINIMAP_COLORS
NAMED_RGB = {
    "Red": (235, 64, 52), "Green": (92, 214, 92), "Blue": (80, 140, 255), "Brown": (165, 110, 60),
    "White": (240, 240, 240), "Yellow": (250, 222, 70), "Cyan": (64, 220, 230), "Grey": (150, 150, 150),
    "Orange": (255, 150, 40), "Pink": (255, 120, 200), "Purple": (170, 90, 240),
}
FONT_MIN, FONT_MAX, FONT_DEFAULT = 1, 45, 32
SOUND_IDS = range(1, 17)
VOLUME_MAX = 300
RARITY_TEXT = {"Normal": (200, 200, 200, 255), "Magic": (136, 136, 255, 255), "Rare": (255, 255, 119, 255),
               "Unique": (175, 96, 37, 255), "Currency": (170, 158, 130, 255), "Gem": (27, 162, 155, 255)}
DEFAULT_BACKGROUND = (0, 0, 0, 190)

RELOAD_STEPS = (
    "In Path of Exile 2 press Escape and open Options → Game.",
    "Under Item Filter pick the filter by name (new files appear after reopening the list).",
    "After saving changes to the filter already in use, press the reload button next to the list.",
    "Online filters from pathofexile.com sync on their own; this tool edits local filters only.",
)


# ------------------------------------------------------------------------------------------------------
# Syntax tree
# ------------------------------------------------------------------------------------------------------

def _split_comment(text: str) -> tuple[str, str]:
    """``code``, ``suffix``: suffix is everything from the whitespace before a ``#`` outside quotes."""
    in_quote = False
    for i, ch in enumerate(text):
        if ch == '"':
            in_quote = not in_quote
        elif ch == "#" and not in_quote:
            code = text[:i].rstrip()
            return code, text[len(code):]
    code = text.rstrip()
    return code, text[len(code):]


_TOKEN_RE = re.compile(r'"([^"]*)"|(\S+)')


def _tokenise(code: str) -> tuple[list[str], list[bool], bool]:
    """Tokens, whether each was quoted, and whether the quotes balanced."""
    if code.count('"') % 2:
        return [], [], False
    tokens, quoted = [], []
    for match in _TOKEN_RE.finditer(code):
        if match.group(1) is not None:
            tokens.append(match.group(1))
            quoted.append(True)
        else:
            tokens.append(match.group(2))
            quoted.append(False)
    return tokens, quoted, True


@dataclass(eq=False)
class Line:
    """One physical line. ``raw`` is the text without its line ending, ``eol`` the ending itself."""
    raw: str
    eol: str = "\n"
    kind: str = "blank"            # blank | comment | header | rule | directive | error
    indent: str = ""
    keyword: str = ""
    operator: str = ""
    values: list = field(default_factory=list)
    quoted: list = field(default_factory=list)
    suffix: str = ""               # trailing whitespace + inline comment, kept verbatim
    dirty: bool = False

    @classmethod
    def parse(cls, raw: str, eol: str = "\n") -> "Line":
        stripped = raw.strip()
        indent = raw[:len(raw) - len(raw.lstrip())]
        if not stripped:
            return cls(raw, eol, "blank", indent)
        if stripped.startswith("#"):
            return cls(raw, eol, "comment", indent, suffix=raw[len(indent):])
        code, suffix = _split_comment(raw[len(indent):])
        tokens, quoted, balanced = _tokenise(code)
        if not balanced or not tokens:
            return cls(raw, eol, "error", indent, keyword=code.split()[0] if code.split() else "", suffix=suffix)
        keyword = tokens[0]
        operator, values, vq = "", tokens[1:], quoted[1:]
        if values and not vq[0]:
            match = _OPERATOR_RE.match(values[0])
            if match:
                operator, values, vq = values[0], values[1:], vq[1:]
            else:
                for op in OPERATORS:
                    if values[0].startswith(op) and len(values[0]) > len(op) and keyword in CONDITIONS:
                        operator, values[0] = op, values[0][len(op):]
                        break
        if keyword in BLOCK_KEYWORDS:
            kind = "header"
        elif keyword in TOP_DIRECTIVES:
            kind = "directive"
        else:
            kind = "rule"
        return cls(raw, eol, kind, indent, keyword, operator, list(values), list(vq), suffix)

    @property
    def comment(self) -> str:
        """Inline comment text without ``#`` (or the comment line's text)."""
        text = self.suffix.strip()
        return text[1:].strip() if text.startswith("#") else ""

    @property
    def known(self) -> bool:
        return self.keyword in CONDITIONS or self.keyword in ACTIONS or self.keyword in BLOCK_KEYWORDS \
            or self.keyword in TOP_DIRECTIVES

    @property
    def is_condition(self) -> bool:
        return self.kind == "rule" and self.keyword in CONDITIONS

    @property
    def is_action(self) -> bool:
        return self.kind == "rule" and self.keyword in ACTIONS

    def render(self) -> str:
        if not self.dirty:
            return self.raw
        parts = [self.keyword]
        if self.operator:
            parts.append(self.operator)
        for value, quoted in zip(self.values, self.quoted + [False] * (len(self.values) - len(self.quoted))):
            parts.append(f'"{value}"' if quoted else str(value))
        return self.indent + " ".join(parts) + self.suffix

    def text(self) -> str:
        return self.render() + self.eol

    def set(self, values: Sequence[Any], operator: Optional[str] = None, quoted: Optional[Sequence[bool]] = None) -> None:
        self.values = [str(v) for v in values]
        if quoted is None:
            quoted = [self.keyword in ("BaseType", "Class", "HasExplicitMod", "HasImplicitMod", "HasEnchantment",
                                       "CustomAlertSound", "CustomAlertSoundOptional")] * len(self.values)
        self.quoted = list(quoted)
        if operator is not None:
            self.operator = operator
        self.dirty = True

    def numbers(self) -> list[int]:
        out = []
        for value in self.values:
            try:
                out.append(int(value))
            except (TypeError, ValueError):
                break
        return out


def _tags(comment: str) -> dict[str, str]:
    tags = {}
    for match in re.finditer(r"\$(\w+)->(\S+)", comment):
        tags[match.group(1)] = match.group(2)
    return tags


def _pretty(tag: str) -> str:
    tag = tag.replace("_", " ").replace("->", " · ")
    if re.fullmatch(r"t\d+\w*", tag):
        return "T" + tag[1:]
    return tag[:1].upper() + tag[1:]


@dataclass
class LabelStyle:
    """Resolved look of a drop label (game defaults filled in by :meth:`resolved`)."""
    visibility: str = "Show"
    font_size: Optional[int] = None
    text: Optional[tuple] = None
    border: Optional[tuple] = None
    background: Optional[tuple] = None
    sound: Optional[tuple] = None          # (id, volume)
    sound_positional: bool = False
    custom_sound: Optional[str] = None
    minimap: Optional[tuple] = None        # (size, colour, shape)
    effect: Optional[tuple] = None         # (colour, temp: bool)
    drop_sound: Optional[bool] = None

    def resolved(self, rarity: str = "Normal") -> "LabelStyle":
        copy = LabelStyle(**asdict(self))
        copy.font_size = self.font_size or FONT_DEFAULT
        copy.text = self.text or RARITY_TEXT.get(rarity, RARITY_TEXT["Normal"])
        copy.background = self.background or DEFAULT_BACKGROUND
        return copy


def _color(line: Optional[Line]) -> Optional[tuple]:
    if line is None:
        return None
    nums = line.numbers()
    if len(nums) < 3:
        return None
    return tuple(nums[:3]) + ((nums[3],) if len(nums) > 3 else (255,))


class Block:
    """A ``Show`` / ``Hide`` / ``Minimal`` block: header line plus body lines (rules, comments, blanks)."""

    def __init__(self, header: Line, body: Optional[list] = None):
        self.header = header
        self.body: list[Line] = body or []
        self.index = 0
        self.section = ""
        self.line_no = 0

    # ---- identity
    @property
    def tags(self) -> dict[str, str]:
        return _tags(self.header.comment)

    @property
    def category(self) -> str:
        tags = self.tags
        if "type" in tags:
            return _pretty(tags["type"].split("->")[0])
        if self.section:
            return self.section
        cls = self.get("Class")
        if cls and cls.values:
            return cls.values[0]
        return "Other"

    @property
    def variant(self) -> str:
        tags = self.tags
        if "tier" in tags:
            return _pretty(tags["tier"])
        if "type" in tags and "->" in tags["type"]:
            return _pretty(tags["type"].split("->", 1)[1])
        base = self.get("BaseType")
        if base and base.values:
            more = f" +{len(base.values) - 1}" if len(base.values) > 1 else ""
            return base.values[0] + more
        rarity = self.get("Rarity")
        if rarity and rarity.values:
            return (rarity.operator + " " if rarity.operator else "") + " ".join(rarity.values)
        return f"Block {self.index + 1}"

    @property
    def title(self) -> str:
        return f"{self.category} · {self.variant}"

    # ---- visibility
    @property
    def visibility(self) -> str:
        return self.header.keyword

    def set_visibility(self, keyword: str) -> None:
        if keyword not in BLOCK_KEYWORDS:
            raise ValueError(f"visibility must be one of {BLOCK_KEYWORDS}")
        if keyword != self.header.keyword:
            self.header.keyword = keyword
            self.header.values = []
            self.header.dirty = True

    # ---- lines
    def rules(self) -> list[Line]:
        return [line for line in self.body if line.kind in ("rule", "error")]

    def conditions(self) -> list[Line]:
        return [line for line in self.body if line.is_condition]

    def actions(self) -> list[Line]:
        return [line for line in self.body if line.is_action]

    def unknown(self) -> list[Line]:
        return [line for line in self.body if line.kind == "rule" and not line.known]

    def get(self, keyword: str) -> Optional[Line]:
        """Last rule line with ``keyword`` (later lines win in the game, as for actions)."""
        for line in reversed(self.body):
            if line.kind == "rule" and line.keyword == keyword:
                return line
        return None

    def get_all(self, keyword: str) -> list[Line]:
        return [line for line in self.body if line.kind == "rule" and line.keyword == keyword]

    def _indent(self) -> str:
        for line in self.body:
            if line.kind == "rule" and line.indent:
                return line.indent
        return "    "

    def _eol(self) -> str:
        return self.header.eol or "\n"

    def set_rule(self, keyword: str, values: Sequence[Any], operator: str = "",
                 quoted: Optional[Sequence[bool]] = None) -> Line:
        """Change the rule ``keyword`` or add it (actions after the last action, conditions after the last
        condition). Returns the line."""
        line = self.get(keyword)
        if line is not None:
            if [str(v) for v in values] != line.values or (operator or "") != line.operator \
                    or (quoted is not None and list(quoted) != line.quoted):
                line.set(values, operator, quoted)
            return line
        line = Line("", self._eol(), "rule", self._indent(), keyword)
        line.set(values, operator, quoted)
        anchor = self.actions() if keyword in ACTIONS else self.conditions()
        anchor = anchor or self.rules()
        if anchor:
            position = self.body.index(anchor[-1]) + 1
        else:
            position = 0
        if keyword in CONDITIONS and not self.conditions():
            position = 0
        if keyword in ACTIONS and keyword != "Continue":
            cont = self.get("Continue")
            if cont is not None and self.body.index(cont) < position:
                position = self.body.index(cont)
        self._insert(position, line)
        return line

    set_action = set_rule
    set_condition = set_rule

    def _insert(self, position: int, line: Line) -> None:
        # keep the end-of-file shape: a block that ended without a newline keeps ending without one
        if position >= len(self.body):
            last = self.body[-1] if self.body else self.header
            if not last.eol:
                last.eol, line.eol = line.eol or "\n", ""
        self.body.insert(position, line)

    def remove(self, keyword: str) -> bool:
        lines = self.get_all(keyword)
        for line in lines:
            index = self.body.index(line)
            if not line.eol and index > 0:
                self.body[index - 1].eol = ""
            elif not line.eol and index == 0:
                self.header.eol = ""
            self.body.remove(line)
        return bool(lines)

    # ---- style
    def style(self) -> LabelStyle:
        font = self.get("SetFontSize")
        sound = self.get("PlayAlertSound") or self.get("PlayAlertSoundPositional")
        icon = self.get("MinimapIcon")
        effect = self.get("PlayEffect")
        custom = self.get("CustomAlertSound") or self.get("CustomAlertSoundOptional")
        style = LabelStyle(visibility=self.visibility)
        if font and font.numbers():
            style.font_size = font.numbers()[0]
        style.text = _color(self.get("SetTextColor"))
        style.border = _color(self.get("SetBorderColor"))
        style.background = _color(self.get("SetBackgroundColor"))
        if sound and sound.values:
            nums = sound.numbers()
            sid = sound.values[0]
            style.sound = (int(sid) if sid.isdigit() else sid, nums[1] if len(nums) > 1 else 50)
            style.sound_positional = sound.keyword == "PlayAlertSoundPositional"
        if custom and custom.values:
            style.custom_sound = custom.values[0]
        if icon and len(icon.values) >= 3:
            try:
                style.minimap = (int(icon.values[0]), icon.values[1], icon.values[2])
            except ValueError:
                style.minimap = None
        if effect and effect.values and effect.values[0] != "None":
            style.effect = (effect.values[0], "Temp" in effect.values[1:])
        if self.get("DisableDropSound"):
            style.drop_sound = False
        elif self.get("EnableDropSound"):
            style.drop_sound = True
        return style

    @property
    def continues(self) -> bool:
        return self.get("Continue") is not None

    @property
    def base_types(self) -> list[str]:
        line = self.get("BaseType")
        return list(line.values) if line else []

    def sample_text(self) -> str:
        bases = self.base_types
        if bases:
            return bases[0]
        cls = self.get("Class")
        if cls and cls.values:
            return cls.values[0]
        rarity = self.get("Rarity")
        if rarity and rarity.values:
            return f"{rarity.values[-1]} item"
        return "Item"

    def preview_rarity(self) -> str:
        rarity = self.get("Rarity")
        if rarity and rarity.values and rarity.values[-1] in RARITIES:
            return rarity.values[-1] if rarity.operator not in ("<", "<=") else rarity.values[0]
        cls = self.get("Class")
        if cls and any("Currency" in v for v in cls.values):
            return "Currency"
        if cls and any("Gem" in v for v in cls.values):
            return "Gem"
        return "Normal"

    def lines(self) -> list[Line]:
        return [self.header] + self.body

    def text(self) -> str:
        return "".join(line.text() for line in self.lines())


class FilterDocument:
    """Ordered syntax tree of a whole filter. ``nodes`` holds top-level :class:`Line` s and :class:`Block` s."""

    def __init__(self, nodes: Optional[list] = None, *, bom: bool = False, newline: str = "\n"):
        self.nodes: list = nodes or []
        self.bom = bom
        self.newline = newline
        self._renumber()

    # ---- parsing
    @classmethod
    def parse(cls, text: str) -> "FilterDocument":
        bom = text.startswith("﻿")
        if bom:
            text = text[1:]
        # only \r\n, \n and \r end a line (str.splitlines would also break on \x0c, \x85,   ...)
        parts = re.split(r"(\r\n|\n|\r)", text)
        merged: list[tuple[str, str]] = []
        for i in range(0, len(parts) - 1, 2):
            merged.append((parts[i], parts[i + 1]))
        if parts[-1]:
            merged.append((parts[-1], ""))
        crlf = sum(1 for _, e in merged if e == "\r\n")
        newline = "\r\n" if crlf > len(merged) / 2 else "\n"
        nodes: list = []
        block: Optional[Block] = None
        for raw, eol in merged:
            line = Line.parse(raw, eol)
            if line.kind == "header":
                block = Block(line)
                nodes.append(block)
            elif line.kind == "directive":
                block = None
                nodes.append(line)
            elif block is not None:
                block.body.append(line)
            else:
                nodes.append(line)
        # trailing comments / blanks of a block belong to whatever follows (section headings)
        out: list = []
        for node in nodes:
            out.append(node)
            if isinstance(node, Block):
                tail = []
                while node.body and node.body[-1].kind in ("blank", "comment") and not node.body[-1].indent:
                    tail.append(node.body.pop())
                while node.body and node.body[-1].kind == "blank":
                    tail.append(node.body.pop())
                out.extend(reversed(tail))
        return cls(out, bom=bom, newline=newline)

    # ---- output
    def serialise(self) -> str:
        parts = ["﻿"] if self.bom else []
        for node in self.nodes:
            parts.append(node.text())
        return "".join(parts)

    __str__ = serialise

    def copy(self) -> "FilterDocument":
        return FilterDocument.parse(self.serialise())

    # ---- navigation
    def _renumber(self) -> None:
        section = ""
        number = 1
        index = 0
        for node in self.nodes:
            if isinstance(node, Block):
                node.index = index
                node.section = section
                node.line_no = number
                index += 1
                number += len(node.body) + 1
            else:
                if node.kind == "comment":
                    heading = _heading(node.raw)
                    if heading:
                        section = heading
                number += 1

    def refresh(self) -> None:
        self._renumber()

    @property
    def blocks(self) -> list[Block]:
        return [node for node in self.nodes if isinstance(node, Block)]

    def categories(self) -> dict[str, list[Block]]:
        self._renumber()
        out: dict[str, list[Block]] = {}
        for block in self.blocks:
            out.setdefault(block.category, []).append(block)
        return out

    def block_at(self, index: int) -> Optional[Block]:
        blocks = self.blocks
        return blocks[index] if 0 <= index < len(blocks) else None

    def replace_block(self, block: Block, text: str) -> list[Block]:
        """Replace ``block`` with the blocks parsed from ``text`` (raw block editor). Returns them."""
        if not text.endswith(("\n", "\r")):
            text += block.header.eol or self.newline
        parsed = FilterDocument.parse(text)
        position = self.nodes.index(block)
        self.nodes[position:position + 1] = parsed.nodes
        self._renumber()
        return parsed.blocks

    def insert_nodes(self, position: int, text: str) -> None:
        parsed = FilterDocument.parse(text)
        self.nodes[position:position] = parsed.nodes
        self._renumber()

    def line_count(self) -> int:
        return sum(1 if isinstance(n, Line) else len(n.body) + 1 for n in self.nodes)


_HEADING_RES = (
    re.compile(r"^\s*#\s*\[\[?\s*\d+\s*\]\]?\s*(.+?)\s*$"),                   # NeverSink: # [[0100]] Currency
    re.compile(r"^\s*#\s*(?:={3,}|-{3,}|\*{3,})\s*(.+?)\s*(?:={3,}|-{3,}|\*{3,})\s*$"),   # # ===== Gear =====
    re.compile(r"^\s*#\s*(?:SECTION|Section|section)\s*[:\-]\s*(.+?)\s*$"),
)


def _heading(raw: str) -> str:
    for pattern in _HEADING_RES:
        match = pattern.match(raw)
        if match:
            text = match.group(1).strip(" =-*#[]")
            if text and re.search(r"[A-Za-z]", text):
                return text
    return ""


# ------------------------------------------------------------------------------------------------------
# Validation
# ------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Issue:
    level: str          # "error" (the game would refuse the filter) | "warning"
    line: int           # 1-based line number in the serialised document
    message: str
    block: Optional[int] = None

    def __str__(self) -> str:
        return f"line {self.line}: {self.message}"


def _check_rule(line: Line) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    kw = line.keyword
    if line.kind == "error":
        return [("error", "Unbalanced quotes" if '"' in line.raw else f"Cannot read '{line.raw.strip()}'")]
    if kw in BLOCK_KEYWORDS or kw in TOP_DIRECTIVES:
        return out
    if kw not in CONDITIONS and kw not in ACTIONS:
        return [("warning", f"Unknown keyword '{kw}' (kept as written; the game may reject it)")]
    if line.operator and not _OPERATOR_RE.match(line.operator):
        out.append(("error", f"Invalid operator '{line.operator}'"))
    if kw in ACTIONS and line.operator:
        out.append(("error", f"{kw} does not take an operator"))
    kind = CONDITIONS.get(kw) or ACTIONS.get(kw)
    nums = line.numbers()
    values = line.values
    if kind in ("str",) and not values:
        out.append(("error", f"{kw} needs at least one value"))
    elif kind == "num":
        if not values:
            out.append(("error", f"{kw} needs a number"))
        elif len(nums) != len(values):
            out.append(("error", f"{kw} expects numbers, got '{' '.join(values)}'"))
    elif kind == "bool":
        if len(values) != 1 or values[0] not in ("True", "False"):
            out.append(("error", f"{kw} expects True or False"))
    elif kind == "rarity":
        bad = [v for v in values if v not in RARITIES]
        if not values or bad:
            out.append(("error", f"Rarity expects {', '.join(RARITIES)}" + (f", got {', '.join(bad)}" if bad else "")))
    elif kind == "font":
        if len(nums) != 1 or len(values) != 1:
            out.append(("error", "SetFontSize expects one number"))
        elif not FONT_MIN <= nums[0] <= FONT_MAX:
            out.append(("warning", f"Font size {nums[0]} is outside {FONT_MIN}-{FONT_MAX}; the game clamps it"))
    elif kind == "color":
        if len(values) not in (3, 4) or len(nums) != len(values):
            out.append(("error", f"{kw} expects 3 or 4 numbers (R G B [A])"))
        elif any(not 0 <= n <= 255 for n in nums):
            out.append(("error", f"{kw} values must be 0-255"))
    elif kind == "sound":
        if not values:
            out.append(("error", f"{kw} expects a sound id"))
        else:
            sid = values[0]
            if sid.isdigit() and int(sid) not in SOUND_IDS:
                out.append(("warning", f"Sound id {sid} is outside 1-16"))
            elif not sid.isdigit() and not re.fullmatch(r"Sh\w+", sid):
                out.append(("error", f"Unknown sound id '{sid}'"))
            if len(values) > 1:
                if len(values) > 2 or not values[1].isdigit():
                    out.append(("error", f"{kw} volume must be a number"))
                elif not 0 <= int(values[1]) <= VOLUME_MAX:
                    out.append(("warning", f"Volume {values[1]} is outside 0-{VOLUME_MAX}"))
    elif kind == "custom":
        if not values:
            out.append(("error", f"{kw} expects a file name"))
    elif kind == "minimap":
        if values == ["-1"]:
            pass
        elif len(values) != 3:
            out.append(("error", "MinimapIcon expects size colour shape (e.g. 0 Red Star) or -1"))
        else:
            if values[0] not in ("0", "1", "2"):
                out.append(("error", "MinimapIcon size must be 0 (large), 1 or 2 (small)"))
            if values[1] not in MINIMAP_COLORS:
                out.append(("error", f"MinimapIcon colour '{values[1]}' is not one of {', '.join(MINIMAP_COLORS)}"))
            if values[2] not in MINIMAP_SHAPES:
                out.append(("error", f"MinimapIcon shape '{values[2]}' is unknown"))
    elif kind == "effect":
        if not values or (values[0] not in EFFECT_COLORS and values[0] != "None"):
            out.append(("error", f"PlayEffect expects a colour ({', '.join(EFFECT_COLORS)}) or None"))
        elif len(values) > 2 or (len(values) == 2 and values[1] != "Temp"):
            out.append(("error", "PlayEffect only accepts 'Temp' after the colour"))
    elif kind == "flag":
        if values and kw != "Continue":
            out.append(("warning", f"{kw} takes no values"))
    return out


def validate(doc: FilterDocument) -> list[Issue]:
    """Errors the game would refuse and warnings worth a look. Never raises."""
    issues: list[Issue] = []
    number = 1
    for node in doc.nodes:
        if isinstance(node, Line):
            if node.kind == "error" or (node.kind == "rule"):
                for level, message in _check_rule(node) or [("error", f"'{node.keyword}' outside a block")]:
                    issues.append(Issue(level, number, message))
            elif node.kind == "directive":
                if node.keyword == "Import" and not node.values:
                    issues.append(Issue("error", number, "Import needs a file name"))
            number += 1
            continue
        block = node
        start = number
        if block.header.values:
            issues.append(Issue("error", start, f"{block.visibility} takes no values", block.index))
        number += 1
        seen_continue = False
        rules = 0
        for line in block.body:
            if line.kind in ("rule", "error"):
                rules += 1
                for level, message in _check_rule(line):
                    issues.append(Issue(level, number, message, block.index))
                if line.keyword == "Continue":
                    seen_continue = True
                elif seen_continue and line.kind == "rule":
                    issues.append(Issue("warning", number, "Rule after Continue still applies (Continue usually comes last)",
                                        block.index))
            number += 1
        dup = {}
        for line in block.actions():
            dup[line.keyword] = dup.get(line.keyword, 0) + 1
        for keyword, count in dup.items():
            if count > 1 and keyword != "Continue":
                issues.append(Issue("warning", start, f"{keyword} appears {count} times; the last one wins", block.index))
        if rules == 0:
            issues.append(Issue("warning", start, f"Empty {block.visibility} block matches every item", block.index))
    return issues


# ------------------------------------------------------------------------------------------------------
# Diff
# ------------------------------------------------------------------------------------------------------

def unified_diff(old: str, new: str, fromfile: str = "on disk", tofile: str = "edited", context: int = 3) -> list[str]:
    """Unified diff lines (each ending in a newline)."""
    a = old.lstrip("﻿").splitlines(keepends=True)
    b = new.lstrip("﻿").splitlines(keepends=True)
    out = []
    for line in difflib.unified_diff(a, b, fromfile, tofile, n=context):
        out.append(line if line.endswith(("\n", "\r")) else line + "\n\\ No newline at end of file\n")
    return out


def _rule_map(block: Block) -> dict[str, str]:
    out = {}
    for line in block.rules():
        value = (line.operator + " " if line.operator else "") + " ".join(line.values)
        out[line.keyword] = value.strip()
    return out


def change_summary(old: FilterDocument | str, new: FilterDocument | str, limit: int = 200) -> list[str]:
    """Readable block-level changes: ``Block 12 · Currency · T1: SetFontSize 40 → 45``."""
    old_doc = FilterDocument.parse(old) if isinstance(old, str) else old
    new_doc = FilterDocument.parse(new) if isinstance(new, str) else new
    old_doc.refresh()
    new_doc.refresh()
    a, b = old_doc.blocks, new_doc.blocks
    out: list[str] = []
    matcher = difflib.SequenceMatcher(None, [x.text() for x in a], [x.text() for x in b], autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            continue
        if op == "replace" and i2 - i1 == j2 - j1:
            for ob, nb in zip(a[i1:i2], b[j1:j2]):
                bits = []
                if ob.visibility != nb.visibility:
                    bits.append(f"{ob.visibility} → {nb.visibility}")
                before, after = _rule_map(ob), _rule_map(nb)
                for key in list(before) + [k for k in after if k not in before]:
                    if before.get(key) != after.get(key):
                        if key not in after:
                            bits.append(f"removed {key}")
                        elif key not in before:
                            bits.append(f"added {key} {after[key]}")
                        elif key == "BaseType":
                            gone = set(ob.base_types) - set(nb.base_types)
                            new_ = set(nb.base_types) - set(ob.base_types)
                            text = []
                            if new_:
                                text.append("+" + ", +".join(sorted(new_)))
                            if gone:
                                text.append("−" + ", −".join(sorted(gone)))
                            bits.append("BaseType " + " ".join(text) if text else "BaseType reordered")
                        else:
                            bits.append(f"{key} {before[key]} → {after[key]}")
                if not bits:
                    bits.append("comments or spacing changed")
                out.append(f"Block {nb.index + 1} · {nb.title}: " + "; ".join(bits))
            continue
        for ob in a[i1:i2]:
            out.append(f"Removed block {ob.index + 1} · {ob.title}")
        for nb in b[j1:j2]:
            out.append(f"Added block {nb.index + 1} · {nb.title}")
    old_text, new_text = old_doc.serialise(), new_doc.serialise()
    if not out and old_text != new_text:
        out.append("Comments or blank lines outside blocks changed")
    if len(out) > limit:
        out = out[:limit] + [f"… and {len(out) - limit} more"]
    return out


# ------------------------------------------------------------------------------------------------------
# Editing session: undo / redo / history
# ------------------------------------------------------------------------------------------------------

@dataclass
class HistoryEntry:
    label: str
    text: str
    at: float
    merge_key: Optional[str] = None


class FilterSession:
    """One open filter: document, the text last loaded/saved, undo/redo stacks and target path."""

    MERGE_WINDOW = 2.0

    def __init__(self, text: str, *, name: str = "Untitled.filter", path: Optional[Path] = None,
                 source: str = "file", readonly: bool = False, digest: Optional[str] = None,
                 clock: Callable[[], float] = time.time, max_undo: int = 200):
        self.doc = FilterDocument.parse(text)
        self.saved_text = text
        self.name = name
        self.path = Path(path) if path else None
        self.source = source              # file | game | sample | generated | backup | online
        self.readonly = readonly
        self.digest = digest
        self.clock = clock
        self.max_undo = max_undo
        self.undo_stack: list[HistoryEntry] = []
        self.redo_stack: list[HistoryEntry] = []
        self.log: list[tuple[float, str]] = [(clock(), f"Opened {name}")]

    @property
    def text(self) -> str:
        return self.doc.serialise()

    @property
    def dirty(self) -> bool:
        return self.text != self.saved_text

    @property
    def can_undo(self) -> bool:
        return bool(self.undo_stack)

    @property
    def can_redo(self) -> bool:
        return bool(self.redo_stack)

    def edit(self, label: str, fn: Callable[[FilterDocument], Any], merge_key: Optional[str] = None) -> bool:
        """Apply ``fn(doc)`` as one undoable step. Returns False (and records nothing) if nothing changed.
        Consecutive edits with the same ``merge_key`` within two seconds collapse into one step (sliders)."""
        before = self.text
        try:
            fn(self.doc)
        except Exception:
            self.doc = FilterDocument.parse(before)
            raise
        self.doc.refresh()
        after = self.text
        if after == before:
            return False
        now = self.clock()
        last = self.undo_stack[-1] if self.undo_stack else None
        if merge_key and last and last.merge_key == merge_key and now - last.at < self.MERGE_WINDOW and not self.redo_stack:
            last.at = now
        else:
            self.undo_stack.append(HistoryEntry(label, before, now, merge_key))
            del self.undo_stack[:-self.max_undo]
            self.log.append((now, label))
        self.redo_stack.clear()
        return True

    def replace_text(self, label: str, text: str) -> bool:
        def swap(doc: FilterDocument) -> None:
            fresh = FilterDocument.parse(text)
            doc.nodes, doc.bom, doc.newline = fresh.nodes, fresh.bom, fresh.newline
        return self.edit(label, swap)

    def undo(self) -> Optional[str]:
        if not self.undo_stack:
            return None
        entry = self.undo_stack.pop()
        self.redo_stack.append(HistoryEntry(entry.label, self.text, self.clock()))
        self.doc = FilterDocument.parse(entry.text)
        self.log.append((self.clock(), f"Undo: {entry.label}"))
        return entry.label

    def redo(self) -> Optional[str]:
        if not self.redo_stack:
            return None
        entry = self.redo_stack.pop()
        self.undo_stack.append(HistoryEntry(entry.label, self.text, self.clock()))
        self.doc = FilterDocument.parse(entry.text)
        self.log.append((self.clock(), f"Redo: {entry.label}"))
        return entry.label

    def mark_saved(self, path: Optional[Path] = None, digest: Optional[str] = None, source: Optional[str] = None) -> None:
        self.saved_text = self.text
        if path is not None:
            self.path = Path(path)
            self.name = self.path.name
        if digest is not None:
            self.digest = digest
        if source:
            self.source = source
        self.readonly = False
        self.log.append((self.clock(), f"Saved {self.name}"))

    def diff(self) -> list[str]:
        return unified_diff(self.saved_text, self.text, f"{self.name} (on disk)", f"{self.name} (edited)")

    def summary(self) -> list[str]:
        return change_summary(self.saved_text, self.text)


# ------------------------------------------------------------------------------------------------------
# Files: read, write atomically with backup, recover, locate
# ------------------------------------------------------------------------------------------------------

class ConflictError(RuntimeError):
    """The file on disk changed since it was loaded."""


@dataclass(frozen=True)
class WriteResult:
    path: Path
    backup: Optional[Path]
    digest: str
    bytes: int


@dataclass(frozen=True)
class Backup:
    path: Path
    timestamp: float
    size: int
    label: str


def file_digest(path: os.PathLike | str) -> Optional[str]:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def decode_filter(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def read_filter_file(path: os.PathLike | str) -> tuple[str, str]:
    """``(text, digest)``. Raises ``OSError``."""
    data = Path(path).read_bytes()
    return decode_filter(data), hashlib.sha256(data).hexdigest()


def safe_name(name: str) -> str:
    stem = re.sub(r"[^\w.\- ]+", "_", name).strip(" .") or "filter"
    return stem[:120]


def write_filter(path: os.PathLike | str, text: str, *, backup_dir: Optional[os.PathLike | str] = None,
                 expected_digest: Optional[str] = None, keep: int = 30, force: bool = False,
                 clock: Callable[[], float] = time.time) -> WriteResult:
    """Write ``text`` to ``path`` without ever leaving a half-written filter.

    1. If ``expected_digest`` is given and the file on disk differs (edited elsewhere) → :class:`ConflictError`
       unless ``force``.
    2. The current file is copied to ``backup_dir/<name>/<timestamp>.filter`` (kept: ``keep`` newest).
    3. New content goes to a temporary sibling, is fsynced and moved over the target with ``os.replace``.
    On failure the original is untouched and the ``OSError`` propagates.
    """
    from core import storage
    target = Path(path)
    if not target.parent.is_dir():
        raise FileNotFoundError(f"{target.parent} does not exist")
    current = None
    if target.exists():
        current = target.read_bytes()
        if expected_digest and not force and hashlib.sha256(current).hexdigest() != expected_digest:
            raise ConflictError(f"{target.name} was changed outside OpenExile since it was opened.")
    backup = None
    if backup_dir is not None and current is not None:
        folder = Path(backup_dir) / safe_name(target.name)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(clock()))
        backup = folder / f"{stamp}.filter"
        n = 1
        while backup.exists():
            backup = folder / f"{stamp}-{n}.filter"
            n += 1
        storage.atomic_write(backup, current)
        olds = sorted(folder.glob("*.filter"), key=lambda p: p.name)
        for old in olds[:-keep] if keep > 0 else []:
            try:
                old.unlink()
            except OSError:
                pass
    data = text.encode("utf-8")
    storage.atomic_write(target, data)
    return WriteResult(target, backup, hashlib.sha256(data).hexdigest(), len(data))


def save_to_game(identity: Any, filename: str, text: str, *, config: Any = None,
                 backup_dir: Optional[os.PathLike | str] = None, expected_digest: Optional[str] = None,
                 force: bool = False, **platform_kwargs: Any) -> WriteResult:
    """Revalidate the selected installation (``core.platform.prepare_filter_write``), then :func:`write_filter`.
    Raises ``core.platform.PlatformError`` / ``ValueError`` before anything is written."""
    from core import platform as plat
    target = plat.prepare_filter_write(identity, filename, config=config, **platform_kwargs)
    return write_filter(target, text, backup_dir=backup_dir, expected_digest=expected_digest, force=force)


def list_backups(backup_dir: os.PathLike | str, filter_name: str) -> list[Backup]:
    """Saved versions of a filter, newest first."""
    folder = Path(backup_dir) / safe_name(filter_name)
    out = []
    try:
        entries = list(folder.glob("*.filter"))
    except OSError:
        return []
    for path in entries:
        try:
            stat = path.stat()
        except OSError:
            continue
        stamp = stat.st_mtime
        match = re.match(r"(\d{8})-(\d{6})", path.stem)
        if match:
            try:
                stamp = time.mktime(time.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S"))
            except ValueError:
                pass
        out.append(Backup(path, stamp, stat.st_size, time.strftime("%d %b %Y %H:%M:%S", time.localtime(stamp))))
    return sorted(out, key=lambda b: (b.timestamp, b.path.name), reverse=True)


_TEMP_RE = re.compile(r"^\..+\.filter\.[^.]+\.tmp$", re.I)


def recover_interrupted(folder: os.PathLike | str, *, older_than: float = 60.0,
                        clock: Callable[[], float] = time.time) -> list[Path]:
    """Remove temporary siblings left by an interrupted write (the original filter was never touched).
    Returns what was removed."""
    removed = []
    try:
        entries = list(Path(folder).iterdir())
    except OSError:
        return removed
    for path in entries:
        if _TEMP_RE.match(path.name):
            try:
                if clock() - path.stat().st_mtime >= older_than:
                    path.unlink()
                    removed.append(path)
            except OSError:
                pass
    return removed


@dataclass
class FilterFileInfo:
    path: Path
    name: str
    size: int
    mtime: float
    online: bool = False

    @property
    def label(self) -> str:
        return ("Online · " if self.online else "") + self.name


@dataclass
class FilterLocation:
    folder: Optional[Path]
    source: str                 # game | override | none
    status: str                 # available | user_action_required | ... (core.platform.Status values) | none
    explanation: str
    confirmed: bool = False
    identity: Any = None
    problems: tuple = ()

    @property
    def writable(self) -> bool:
        return self.folder is not None and self.status == "available"


def _filter_setting(data: bytes, filename: Optional[str] = None) -> tuple[str, bytes]:
    """Read or edit only [UI] item_filter, retaining the client's BOM, line endings and status fields."""
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    lines = data[len(bom):].decode("utf-8").splitlines(keepends=True)
    ui = None
    for index, line in enumerate(lines):
        if line.strip().startswith("["):
            if ui is not None:
                break
            if line.strip().casefold() == "[ui]":
                ui = index
        elif ui is not None:
            match = re.fullmatch(r"([ \t]*item_filter[ \t]*=[ \t]*)([^\r\n]*)(\r?\n)?", line, re.I)
            if match:
                if filename is None:
                    return match[2].strip(), data
                lines[index] = match[1] + filename + (match[3] or "")
                return match[2].strip(), bom + "".join(lines).encode("utf-8")
    if ui is None:
        raise ValueError("The PoE2 configuration has no [UI] section.")
    if filename is None:
        return "", data
    newline = "\r\n" if b"\r\n" in data else "\n"
    if not lines[ui].endswith("\n"):
        lines[ui] += newline
    lines.insert(ui + 1, "item_filter=" + filename + newline)
    return "", bom + "".join(lines).encode("utf-8")


def configured_filter(folder: Path) -> str:
    from core.platform import GAME_CONFIG_FILE
    return _filter_setting((folder / GAME_CONFIG_FILE).read_bytes())[0]


def activate_local_filter(location: FilterLocation, path: Path) -> tuple[str, str]:
    """Return (filter name, live chat command). An empty command means the launch preference is set."""
    from core import platform as plat, storage
    if not location.folder or not plat._valid_filter_name(path.name):
        raise ValueError("Select an installed local .filter file.")
    folder = location.folder.resolve()
    if path.resolve().parent != folder or not path.is_file() or path.is_symlink():
        raise ValueError("Install a local copy in the selected PoE2 filter folder first.")
    if location.identity is not None:
        if plat.prepare_filter_write(location.identity, path.name).resolve() != path.resolve():
            raise ValueError("The selected game folder changed. Refresh the filter list.")
    config = folder / plat.GAME_CONFIG_FILE
    if config.is_symlink() or not config.is_file():
        raise ValueError("Choose the PoE2 documents folder containing " + plat.GAME_CONFIG_FILE)
    original = config.read_bytes()
    _, updated = _filter_setting(original, path.name)
    running, uncertain = plat.find_game_processes()
    if running or uncertain:
        # The running client can switch filters without flushing its INI. Naming the
        # target also reloads an already active filter without trusting stale settings.
        command = "/itemfilter " + path.stem
        return path.name, command
    if updated != original:
        if config.read_bytes() != original:
            raise ConflictError("PoE2 settings changed. Try selecting the filter again.")
        storage.atomic_write(config, updated)
    return path.name, ""


def use_installed_filter(location: FilterLocation, path: Path) -> tuple[str, str, str]:
    """Apply a saved filter after an explicit click. Keep the command for manual fallback."""
    from core import platform as plat
    from core.overlay import GAME_WINDOW_CLASS

    name, command = activate_local_filter(location, path)
    if not command:
        return name, command, "next-launch"

    processes, _ = plat.find_game_processes()
    sessions = {(proc.display, proc.compat_data_path, proc.install_path) for proc in processes
                if proc.display and proc.compat_data_path and proc.install_path}
    targets = []
    try:
        for display, compat, install in sessions:
            prefix = Path(compat)
            if (prefix / "pfx").is_dir():
                prefix = prefix / "pfx"
            _, documents, _ = plat.resolve_documents(prefix, plat.find_log(install))
            if not documents or documents.resolve() != location.folder.resolve():
                continue
            env = dict(os.environ, DISPLAY=display)
            search = subprocess.run(["xdotool", "search", "--onlyvisible", "--class",
                                     "^" + GAME_WINDOW_CLASS + "$"], env=env, capture_output=True,
                                    text=True, timeout=2)
            for window in search.stdout.split():
                if not window.isdecimal():
                    continue
                pid = subprocess.check_output(["xdotool", "getwindowpid", window], env=env,
                                              text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
                if any(str(p.pid) == pid and p.display == display and p.compat_data_path == compat
                       and p.install_path == install for p in processes):
                    targets.append((display, window))
        if len(targets) != 1:
            return name, command, "manual"
        display, window = targets[0]
        env = dict(os.environ, DISPLAY=display)

        def send(*args):
            subprocess.run(["xdotool", *args], env=env, check=True, capture_output=True, timeout=5)

        send("windowfocus", "--sync", window)
        # Wine may mmap the filter. IN_OPEN also works when there is no read(2).
        libc = ctypes.CDLL(None)
        watch = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            watching = watch >= 0 and libc.inotify_add_watch(watch, os.fsencode(path), 0x20) >= 0
            send("key", "--window", window, "Return")
            time.sleep(0.15)
            send("type", "--window", window, "--delay", "12", command)
            send("key", "--window", window, "Return")
            if watching:
                opened, _, _ = select.select([watch], [], [], 2)
                return name, command, "opened" if opened else "unconfirmed"
        finally:
            if watch >= 0:
                os.close(watch)
    except (OSError, subprocess.SubprocessError):
        return name, command, "manual"
    return name, command, "sent"


def list_filter_files(folder: Optional[os.PathLike | str], *, include_online: bool = True) -> list[FilterFileInfo]:
    """``*.filter`` files in the folder (case-insensitive) plus the game's ``OnlineFilters`` cache, read-only."""
    out: list[FilterFileInfo] = []
    if not folder:
        return out
    base = Path(folder)

    def add(path: Path, online: bool) -> None:
        try:
            stat = path.stat()
        except OSError:
            return
        if path.is_file():
            out.append(FilterFileInfo(path, path.name, stat.st_size, stat.st_mtime, online))

    try:
        for path in sorted(base.iterdir(), key=lambda p: p.name.lower()):
            if path.suffix.lower() == ".filter" and not path.name.startswith("."):
                add(path, False)
            elif include_online and path.is_dir() and path.name.lower() == "onlinefilters":
                for sub in sorted(path.iterdir(), key=lambda p: p.name.lower()):
                    if not sub.name.startswith("."):
                        add(sub, True)
    except OSError:
        pass
    return out


def locate_filters(config: Any = None, override: Optional[str] = None, **platform_kwargs: Any) -> FilterLocation:
    """Find the loot filter folder. Blocking (runs discovery): call from a worker thread.

    Order: a user-chosen folder (``override``, from the folder chooser), the installation selected in
    ``core.platform`` config (revalidated), then the best discovered installation.
    """
    from core import platform as plat
    if override:
        folder = Path(override)
        if folder.is_dir():
            writable = os.access(folder, os.W_OK | os.X_OK)
            return FilterLocation(folder, "override", "available" if writable else "denied",
                                  f"Chosen folder: {folder}" if writable else f"No permission to write to {folder}.",
                                  True)
        return FilterLocation(None, "override", "user_action_required",
                              f"The chosen folder {folder} is not there any more. Choose it again.")
    config = config if config is not None else plat.load_config()
    if getattr(config, "selected", None):
        validation = plat.revalidate(config.selected, config=config, **platform_kwargs)
        folder = validation.filter_dir
        inst = validation.installation
        return FilterLocation(Path(folder) if folder else None, "game", validation.status.value,
                              validation.explanation, bool(inst and inst.game_documents_confirmed),
                              config.selected, tuple(validation.problems))
    report = plat.discover(config=config, **platform_kwargs)
    inst = report.best()
    if inst is None:
        return FilterLocation(None, "none", "none",
                              "Path of Exile 2 was not found in any Steam library or Wine prefix. Choose the loot "
                              "filter folder (…/Documents/My Games/Path of Exile 2) by hand.",
                              problems=tuple(report.problems))
    folder = inst.game_documents_dir
    if folder is None or not Path(folder).is_dir():
        return FilterLocation(Path(folder) if folder else None, "game", "user_action_required",
                              "Start Path of Exile 2 once so the game creates its Documents folder, or choose the "
                              "folder by hand.", False, inst.identity, tuple(inst.problems))
    status = "available" if inst.game_documents_confirmed else "user_action_required"
    text = (f"Game folder: {folder}" if inst.game_documents_confirmed else
            f"Found {folder}, but it holds no filter or game config yet. Confirm it with Choose folder.")
    return FilterLocation(Path(folder), "game", status, text, inst.game_documents_confirmed, inst.identity,
                          tuple(inst.problems))


def sample_filter_path(root: Optional[os.PathLike | str] = None) -> Path:
    base = Path(root) if root else Path(__file__).resolve().parent.parent
    return base / "data" / "lootfilter" / "sample.filter"


# ------------------------------------------------------------------------------------------------------
# Matching an item against the filter ("which rule catches this drop?")
# ------------------------------------------------------------------------------------------------------

@dataclass
class MatchResult:
    block: Optional[Block]
    applied: list                    # blocks whose actions applied (Continue chain), in order
    style: LabelStyle
    uncertain: list                  # (block index, keyword) conditions we could not evaluate
    checked: int


def item_attributes(item: Any, area_level: Optional[int] = None) -> dict:
    """Filter-relevant attributes from a ``core.item.ParsedItem`` (or a mapping)."""
    get = (lambda k: item.get(k)) if isinstance(item, dict) else (lambda k: getattr(item, k, None))
    rarity = get("rarity") or "Normal"
    if rarity not in RARITIES:
        rarity = "Normal"
    quality = get("quality")
    if quality is not None and not isinstance(quality, (int, float)):
        quality = getattr(quality, "value", None)
    sockets = get("sockets")
    flags = get("flags")
    attrs = {
        "Class": get("item_class"), "BaseType": get("base_type") or get("name"), "Rarity": rarity,
        "ItemLevel": get("item_level"), "Quality": int(quality) if quality is not None else 0,
        "Sockets": len(sockets) if isinstance(sockets, (list, tuple)) else (sockets or 0),
        "StackSize": get("stack_size") or 1, "WaystoneTier": get("waystone_tier"), "GemLevel": get("gem_level"),
        "AreaLevel": area_level, "Corrupted": bool(get("corrupted")), "Identified": get("identified"),
        "Mirrored": bool(get("mirrored")),
    }
    if attrs["Identified"] is None:
        attrs["Identified"] = True
    if flags is not None and hasattr(flags, "twice_corrupted"):
        attrs["TwiceCorrupted"] = bool(flags.twice_corrupted)
    if get("rarity") in ("Currency",) and get("name") and not get("base_type"):
        attrs["BaseType"] = get("name")
    mods = get("modifiers") or []
    attrs["_mods"] = [getattr(m, "text", str(m)) for m in mods]
    return attrs


def _compare(op: str, left: Any, right: Any) -> bool:
    op = re.sub(r"\d+$", "", op) or "="
    if op in ("=", "=="):
        return left == right
    if op in ("!", "!="):
        return left != right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    return False


def _eval(line: Line, attrs: dict) -> Optional[bool]:
    kw = line.keyword
    kind = CONDITIONS.get(kw)
    op = line.operator
    if kind == "str":
        if kw in ("HasExplicitMod", "HasImplicitMod"):
            mods = attrs.get("_mods") or []
            if not mods:
                return None
            hits = sum(1 for v in line.values if any(v.casefold() in m.casefold() for m in mods))
            need = re.search(r"\d+$", op or "")
            count = int(need.group(0)) if need else 1
            base = re.sub(r"\d+$", "", op or "") or ">="
            return _compare(base if base not in ("=",) else ">=", hits, count) if need else hits > 0
        value = attrs.get(kw)
        if value is None:
            return None
        value = str(value).casefold()
        exact = op in ("==", "!=")
        hit = any((v.casefold() == value) if exact else (v.casefold() in value) for v in line.values)
        return not hit if op in ("!", "!=") else hit
    if kind == "rarity":
        value = attrs.get("Rarity")
        if value not in RARITIES:
            return None
        rank = RARITIES.index(value)
        targets = [RARITIES.index(v) for v in line.values if v in RARITIES]
        if not targets:
            return None
        if op in ("", "=", "=="):
            return rank in targets
        if op in ("!", "!="):
            return rank not in targets
        return _compare(op, rank, targets[0])
    if kind == "num":
        value = attrs.get(kw)
        nums = line.numbers()
        if value is None or not nums:
            return None
        if op in ("", "=", "=="):
            return value in nums
        if op in ("!", "!="):
            return value not in nums
        return _compare(op, value, nums[0])
    if kind == "bool":
        value = attrs.get(kw)
        if value is None or not line.values:
            return None
        return bool(value) == (line.values[0] == "True")
    return None


def match_item(doc: FilterDocument, attrs: dict) -> MatchResult:
    """First matching block wins; ``Continue`` blocks apply their actions and keep looking (game semantics).
    Conditions that cannot be evaluated from copied item text (DropLevel, Width…) count as not matching and
    are reported in ``uncertain``."""
    doc.refresh()
    style = LabelStyle()
    applied, uncertain = [], []
    checked = 0
    for block in doc.blocks:
        checked += 1
        ok = True
        unknown = []
        for cond in block.conditions():
            result = _eval(cond, attrs)
            if result is None:
                unknown.append(cond.keyword)
                ok = False
            elif not result:
                ok = False
                unknown = []
                break
        if unknown:
            uncertain.append((block.index, ", ".join(unknown)))
        if not ok:
            continue
        own = block.style()
        style.visibility = own.visibility
        for name in ("font_size", "text", "border", "background", "sound", "custom_sound", "minimap", "effect",
                     "drop_sound"):
            value = getattr(own, name)
            if value is not None:
                setattr(style, name, value)
        if own.sound is not None:
            style.sound_positional = own.sound_positional
        applied.append(block)
        if not block.continues:
            return MatchResult(block, applied, style, uncertain, checked)
    return MatchResult(applied[-1] if applied else None, applied, style if applied else LabelStyle(), uncertain, checked)


# ------------------------------------------------------------------------------------------------------
# Price tiers and the Master Loot Filter generator
# ------------------------------------------------------------------------------------------------------

CURRENCY_UNITS = {"divine": "Divine", "exalted": "Exalted", "chaos": "Chaos", "annul": "Annulment"}
TIER_IDS = ("s", "a", "b", "c", "d")
TIER_NAMES = {"s": "S · top value", "a": "A · high", "b": "B · good", "c": "C · low", "d": "D · trash"}
PLACEHOLDER_BASE = "MultiTool empty tier"


@dataclass(frozen=True)
class PricedItem:
    name: str
    category: str
    value: Optional[float]           # in the chosen unit
    divine: Optional[float]
    source: str = ""
    stale: bool = False


def assign_tiers(items: Iterable[PricedItem], thresholds: dict[str, float]) -> tuple[dict[str, list[str]], list[str]]:
    """Tier by value: ``thresholds`` maps ``s``/``a``/``b``/``c`` to a minimum in the chosen unit; anything
    below the ``c`` minimum is ``d``. Unpriced items are returned separately (never treated as worthless)."""
    tiers: dict[str, list[str]] = {t: [] for t in TIER_IDS}
    unpriced = []
    ordered = sorted(((t, float(thresholds.get(t, 0) or 0)) for t in TIER_IDS[:-1]), key=lambda x: -x[1])
    for item in items:
        if item.value is None:
            unpriced.append(item.name)
            continue
        for tier, minimum in ordered:
            if item.value >= minimum:
                tiers[tier].append(item.name)
                break
        else:
            tiers["d"].append(item.name)
    for names in tiers.values():
        names.sort(key=str.lower)
    return tiers, sorted(unpriced, key=str.lower)


def price_items(engine: Any, unit: str, categories: Sequence[str]) -> list[PricedItem]:
    """Read quotes from ``core.economy`` (no network) and express them in ``unit``."""
    rate = engine.price_in("divine", unit)
    rate = float(rate) if rate is not None else None
    out = []
    seen = set()
    for category in categories:
        try:
            quotes = engine.quotes(category)
        except Exception:
            continue
        for quote in quotes:
            if quote.name in seen:
                continue
            seen.add(quote.name)
            divine = float(quote.divine) if quote.divine is not None else None
            if unit == "divine":
                value = divine
            elif divine is not None and rate is not None:
                value = divine * rate
            else:
                value = None
            out.append(PricedItem(quote.name, category, value, divine, quote.source_label, bool(quote.stale)))
    return out


@dataclass
class TierStyle:
    font_size: int = 32
    text: tuple = (200, 200, 200, 255)
    border: Optional[tuple] = None
    background: Optional[tuple] = None
    sound: Optional[tuple] = None          # (id, volume)
    minimap: Optional[tuple] = None        # (size, colour, shape)
    effect: Optional[str] = None
    hide: bool = False

    def lines(self) -> list[str]:
        out = [f"SetFontSize {self.font_size}", "SetTextColor " + " ".join(map(str, self.text))]
        if self.border:
            out.append("SetBorderColor " + " ".join(map(str, self.border)))
        if self.background:
            out.append("SetBackgroundColor " + " ".join(map(str, self.background)))
        if self.sound:
            out.append(f"PlayAlertSound {self.sound[0]} {self.sound[1]}")
        if self.minimap:
            out.append(f"MinimapIcon {self.minimap[0]} {self.minimap[1]} {self.minimap[2]}")
        if self.effect:
            out.append(f"PlayEffect {self.effect}")
        return out

    @classmethod
    def from_dict(cls, data: dict) -> "TierStyle":
        def tup(v):
            return tuple(v) if isinstance(v, (list, tuple)) else None
        return cls(int(data.get("font_size", 32)), tup(data.get("text")) or (200, 200, 200, 255),
                   tup(data.get("border")), tup(data.get("background")), tup(data.get("sound")),
                   tup(data.get("minimap")), data.get("effect"), bool(data.get("hide", False)))


def _default_styles() -> dict[str, TierStyle]:
    return {
        "s": TierStyle(45, (255, 0, 0, 255), (255, 0, 0, 255), (255, 255, 255, 255), (6, 300), (0, "Red", "Star"), "Red"),
        "a": TierStyle(45, (255, 255, 255, 255), (255, 255, 255, 255), (240, 90, 35, 255), (1, 300), (0, "Orange", "Diamond"), "Orange"),
        "b": TierStyle(40, (0, 0, 0, 255), (0, 0, 0, 255), (249, 150, 25, 230), (2, 250), (1, "Yellow", "Circle"), "Yellow"),
        "c": TierStyle(36, (255, 207, 132, 255), (190, 178, 135, 180), (40, 30, 20, 230), None, (2, "White", "Circle"), None),
        "d": TierStyle(30, (170, 158, 130, 220), None, (0, 0, 0, 160), None, None, None),
    }


@dataclass
class MasterProfile:
    """Settings of one generated "Master Loot Filter"."""
    name: str = "Regular"
    unit: str = "exalted"
    thresholds: dict = field(default_factory=lambda: {"s": 150.0, "a": 30.0, "b": 5.0, "c": 1.0})
    categories: list = field(default_factory=lambda: ["currency", "fragments", "runes", "essences", "soulcores",
                                                      "omens", "breach", "delirium", "abyss", "expedition"])
    hide_low: bool = False                 # hide tier D
    exceptional_sockets: int = 3
    exceptional_style: TierStyle = field(default_factory=lambda: TierStyle(42, (255, 255, 255, 255), (60, 230, 230, 255),
                                                                           (20, 70, 80, 240), (9, 250), (1, "Cyan", "Hexagon"), "Cyan"))
    show_rares: bool = True
    magic_until_area: int = 30
    normal_until_area: int = 15
    min_quality: int = 20
    filename: str = "OpenExile Master.filter"
    styles: dict = field(default_factory=_default_styles)

    def to_dict(self) -> dict:
        data = asdict(self)
        return json.loads(json.dumps(data))

    @classmethod
    def from_dict(cls, data: dict) -> "MasterProfile":
        base = cls()
        known = {k: v for k, v in data.items() if k in base.__dataclass_fields__}
        profile = cls(**{k: v for k, v in known.items() if k not in ("styles", "exceptional_style")})
        if isinstance(data.get("styles"), dict):
            styles = _default_styles()
            for tier, style in data["styles"].items():
                if tier in styles and isinstance(style, dict):
                    styles[tier] = TierStyle.from_dict(style)
            profile.styles = styles
        if isinstance(data.get("exceptional_style"), dict):
            profile.exceptional_style = TierStyle.from_dict(data["exceptional_style"])
        profile.thresholds = {t: float(profile.thresholds.get(t, 0) or 0) for t in TIER_IDS[:-1]}
        if profile.unit not in CURRENCY_UNITS:
            profile.unit = "exalted"
        return profile


def default_profiles() -> list[MasterProfile]:
    regular = MasterProfile()
    soft = MasterProfile(name="Soft (league start)", thresholds={"s": 100.0, "a": 15.0, "b": 2.0, "c": 0.3},
                         magic_until_area=45, normal_until_area=25, filename="OpenExile Soft.filter")
    strict = MasterProfile(name="Strict (endgame)", thresholds={"s": 300.0, "a": 60.0, "b": 15.0, "c": 4.0},
                           hide_low=True, show_rares=True, magic_until_area=1, normal_until_area=1,
                           filename="OpenExile Strict.filter")
    farming = MasterProfile(name="Uber-strict (farming)", thresholds={"s": 500.0, "a": 100.0, "b": 30.0, "c": 10.0},
                            hide_low=True, show_rares=False, magic_until_area=1, normal_until_area=1,
                            filename="OpenExile Uber-strict.filter")
    return [soft, regular, strict, farming]


def load_profiles(path: os.PathLike | str) -> list[MasterProfile]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        profiles = [MasterProfile.from_dict(p) for p in data.get("profiles", []) if isinstance(p, dict)]
        return profiles or default_profiles()
    except (OSError, ValueError, TypeError):
        return default_profiles()


def save_profiles(path: os.PathLike | str, profiles: Sequence[MasterProfile]) -> None:
    from core import storage
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    storage.atomic_write_json(path, {"version": 1, "profiles": [p.to_dict() for p in profiles]})


def _base_line(names: Sequence[str]) -> str:
    names = list(names) or [PLACEHOLDER_BASE]
    return "BaseType == " + " ".join(f'"{n}"' for n in names)


# ------------------------------------------------------------------------------------------------------
# Master item overrides: per-item rules written as one leading section of the filter
# ------------------------------------------------------------------------------------------------------

OVERRIDE_START, OVERRIDE_END = "# OpenExile item overrides", "# End OpenExile item overrides"
OVERRIDE_SIZE_MIN, OVERRIDE_SIZE_MAX = 18, 45
OVERRIDE_DEFAULTS: dict = {"color": "#ff0000", "size": 32, "hide": False}
_OVERRIDE_COLOURS = (("background", "SetBackgroundColor", "background"), ("border", "SetBorderColor", "border"))


def _hex_colour(value: Any, what: str) -> str:
    colour = str(value or "").strip().lstrip("#")
    if not re.fullmatch("[0-9a-fA-F]{6}", colour):
        raise ValueError(f"Enter a six-digit {what} colour, such as #ff0000.")
    return "#" + colour.lower()


def _hex_tuple(colour: str) -> tuple:
    colour = colour.lstrip("#")
    return tuple(int(colour[i:i + 2], 16) for i in (0, 2, 4)) + (255,)


def normalize_override(spec: Mapping[str, Any]) -> dict:
    """One item override in its stored form: ``color`` (text, ``#rrggbb``), ``size`` (18-45), ``hide`` and,
    only when set, ``background`` / ``border``. Raises ``ValueError`` with a message for the player."""
    out = {"color": _hex_colour(spec.get("color", OVERRIDE_DEFAULTS["color"]), "text")}
    try:
        size = int(spec.get("size", OVERRIDE_DEFAULTS["size"]))
    except (TypeError, ValueError):
        size = -1
    if not OVERRIDE_SIZE_MIN <= size <= OVERRIDE_SIZE_MAX:
        raise ValueError(f"Choose a label size from {OVERRIDE_SIZE_MIN} to {OVERRIDE_SIZE_MAX}.")
    out["size"] = size
    out["hide"] = bool(spec.get("hide", False))
    for key, _keyword, what in _OVERRIDE_COLOURS:
        if str(spec.get(key) or "").strip():
            out[key] = _hex_colour(spec[key], what)
    return out


def normalize_overrides(overrides: Mapping[str, Mapping[str, Any]]) -> dict:
    """All overrides validated, keyed by base name. Raises ``ValueError`` for a bad name or rule."""
    out = {}
    for name, spec in overrides.items():
        if not isinstance(name, str) or not name.strip() or any(c in name for c in '"\r\n'):
            raise ValueError("Choose a valid item base name.")
        out[name] = normalize_override(spec)
    return out


def override_style(spec: Mapping[str, Any]) -> LabelStyle:
    """The label an override produces in game (what its block sets; everything else is the game default)."""
    rule = normalize_override(spec)
    style = LabelStyle(visibility="Hide" if rule["hide"] else "Show", font_size=rule["size"],
                       text=_hex_tuple(rule["color"]))
    for key, _keyword, _what in _OVERRIDE_COLOURS:
        if key in rule:
            setattr(style, key, _hex_tuple(rule[key]))
    return style


def override_from_style(style: LabelStyle, rarity: str = "Normal") -> dict:
    """An override that starts from an existing label (the item's current look in the open filter)."""
    def to_hex(colour: Sequence[int]) -> str:
        return "#" + "".join(f"{max(0, min(255, int(c))):02x}" for c in colour[:3])
    resolved = style.resolved(rarity)
    size = max(OVERRIDE_SIZE_MIN, min(OVERRIDE_SIZE_MAX, int(resolved.font_size or FONT_DEFAULT)))
    rule = {"color": to_hex(resolved.text), "size": size, "hide": style.visibility == "Hide"}
    for key, _keyword, _what in _OVERRIDE_COLOURS:
        colour = getattr(style, key)
        if colour:
            rule[key] = to_hex(colour)
    return rule


def _split_overrides(text: str) -> tuple[str, str, str, str]:
    """``(bom, section, body, newline)``: ``section`` is the text between our markers ("" when absent)."""
    bom = "﻿" if text.startswith("﻿") else ""
    body = text[len(bom):]
    newline = "\r\n" if "\r\n" in body else "\n"
    if not body.startswith(OVERRIDE_START + newline):
        return bom, "", body, newline
    marker = newline + OVERRIDE_END + newline
    if marker not in body:
        raise ValueError("The saved override section is incomplete.")
    section, rest = body.split(marker, 1)
    return bom, section[len(OVERRIDE_START + newline):], rest, newline


def has_item_overrides(text: str) -> bool:
    """True when the filter text starts with our override section."""
    body = text[1:] if text.startswith("\ufeff") else text
    return body.startswith((OVERRIDE_START + "\n", OVERRIDE_START + "\r\n"))


def applied_item_overrides(text: str) -> dict:
    """The overrides written in a filter's leading section, in stored form (``{}`` when there is none)."""
    try:
        _bom, section, _body, _newline = _split_overrides(text)
    except ValueError:
        return {}
    out = {}
    for block in FilterDocument.parse(section).blocks:
        names = block.base_types
        if names:
            out[names[0]] = override_from_style(block.style())
    return out


def with_item_overrides(text: str, overrides: Mapping[str, dict]) -> str:
    """Replace our leading rules as a unit, preserving the rest of the player's filter."""
    bom, _section, body, newline = _split_overrides(text)
    if not overrides:
        return bom + body
    lines = [OVERRIDE_START]
    for name, rule in sorted(normalize_overrides(overrides).items()):
        rgb = " ".join(map(str, _hex_tuple(rule["color"])))
        lines.extend(["Hide" if rule["hide"] else "Show", f'    BaseType == "{name}"',
                      f"    SetTextColor {rgb}", f"    SetFontSize {rule['size']}"])
        for key, keyword, _what in _OVERRIDE_COLOURS:
            if key in rule:
                lines.append(f"    {keyword} " + " ".join(map(str, _hex_tuple(rule[key]))))
    return bom + newline.join([*lines, OVERRIDE_END, ""]) + body


def generate_master_filter(profile: MasterProfile, priced: Sequence[PricedItem], *, data_label: str = "",
                           generated_at: Optional[float] = None, newline: str = "\n") -> str:
    """Build a complete filter from a profile and priced items. Tagged blocks (``$type->value $tier->s``)
    can later be re-tiered in place with :func:`apply_tiers`."""
    tiers, unpriced = assign_tiers(priced, profile.thresholds)
    unit = CURRENCY_UNITS.get(profile.unit, profile.unit)
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(generated_at if generated_at is not None else time.time()))
    i = "    "
    out: list[str] = [
        "#" + "=" * 78,
        "# OpenExile - Master Loot Filter",
        f"# Profile: {profile.name} · thresholds in {unit} · generated {when}",
        f"# Prices: {data_label or 'no price data'}",
        "# Blocks tagged $type->value are re-tiered by the Loot Filter tool; other edits are kept.",
        "#" + "=" * 78,
        "",
        "# [[0100]] Exceptional sockets",
        "Show # $type->sockets $tier->exceptional",
        f"{i}Sockets >= {max(1, int(profile.exceptional_sockets))}",
        f"{i}Rarity Normal Magic Rare",
        *[i + line for line in profile.exceptional_style.lines()],
        "",
        "# [[0200]] Currency and stackables by market value",
    ]
    for tier in TIER_IDS:
        style = profile.styles.get(tier) or _default_styles()[tier]
        hide = tier == "d" and (profile.hide_low or style.hide)
        minimum = profile.thresholds.get(tier)
        note = f">= {minimum:g} {unit}" if tier != "d" else f"< {profile.thresholds.get('c', 0):g} {unit}"
        out.append(f"{'Hide' if hide else 'Show'} # $type->value $tier->{tier} {note}")
        out.append(i + _base_line(tiers[tier]))
        out.extend(i + line for line in style.lines())
        out.append("")
    if unpriced:
        out.append(f"# {len(unpriced)} quoted items had no usable price and fall through to the rules below.")
        out.append("")
    out += [
        "# [[0300]] Uniques",
        "Show # $type->uniques $tier->all",
        f"{i}Rarity Unique",
        f"{i}SetFontSize 40", f"{i}SetTextColor 175 96 37 255", f"{i}SetBorderColor 175 96 37 255",
        f"{i}SetBackgroundColor 53 13 13 255", f"{i}PlayAlertSound 3 250", f"{i}MinimapIcon 1 Brown Star",
        f"{i}PlayEffect Brown",
        "",
        "# [[0400]] Quality and waystones",
        "Show # $type->quality $tier->max",
        f"{i}Quality >= {int(profile.min_quality)}",
        f"{i}Rarity Normal Magic",
        f"{i}SetFontSize 36", f"{i}SetBorderColor 200 200 200 255",
        "",
        "Show # $type->waystones $tier->all",
        f'{i}Class == "Waystones"',
        f"{i}SetFontSize 40", f"{i}SetTextColor 255 255 255 255", f"{i}SetBorderColor 255 255 255 255",
        f"{i}SetBackgroundColor 40 40 40 240", f"{i}MinimapIcon 2 White Square",
        "",
        "# [[0500]] Rares and jewellery",
        "Show # $type->jewellery $tier->rare",
        f"{i}Rarity Rare",
        f'{i}Class == "Rings" "Amulets" "Belts" "Jewels"',
        f"{i}SetFontSize 40", f"{i}SetTextColor 255 255 119 255", f"{i}SetBorderColor 255 255 119 255",
        f"{i}MinimapIcon 2 Yellow Circle",
        "",
        f"{'Show' if profile.show_rares else 'Hide'} # $type->gear $tier->rare",
        f"{i}Rarity Rare",
        f"{i}SetFontSize 34", f"{i}SetTextColor 255 255 119 255",
        "",
        "# [[0600]] Levelling gear",
        "Show # $type->gear $tier->magic",
        f"{i}Rarity Magic",
        f"{i}AreaLevel < {max(1, int(profile.magic_until_area))}",
        f"{i}SetFontSize 32",
        "",
        "Show # $type->gear $tier->normal",
        f"{i}Rarity Normal",
        f"{i}AreaLevel < {max(1, int(profile.normal_until_area))}",
        f"{i}SetFontSize 30",
        "",
        "# [[9900]] Everything else",
        "Hide # $type->rest $tier->magic",
        f"{i}Rarity Normal Magic",
        f"{i}SetFontSize 18",
        "",
        "Show # $type->rest $tier->other",
        f"{i}SetFontSize 26",
        "",
    ]
    return newline.join(out)


def apply_tiers(doc: FilterDocument, tiers: dict[str, list[str]]) -> int:
    """Rewrite the ``BaseType`` list of every ``$type->value $tier->X`` block. Returns blocks changed."""
    changed = 0
    for block in doc.blocks:
        tags = block.tags
        if tags.get("type") != "value" or tags.get("tier") not in tiers:
            continue
        names = list(tiers[tags["tier"]]) or [PLACEHOLDER_BASE]
        line = block.get("BaseType")
        if line is not None and line.values == names and line.operator == "==":
            continue
        block.set_rule("BaseType", names, "==", [True] * len(names))
        changed += 1
    doc.refresh()
    return changed


def tier_moves(old: dict[str, list[str]], new: dict[str, list[str]]) -> list[tuple[str, str, str]]:
    """``(name, from_tier, to_tier)`` for items whose tier changed."""
    where_old = {n: t for t, names in old.items() for n in names}
    where_new = {n: t for t, names in new.items() for n in names}
    moves = []
    for name, tier in where_new.items():
        if where_old.get(name) != tier:
            moves.append((name, where_old.get(name, "—"), tier))
    return sorted(moves, key=lambda m: m[0].lower())


def current_tiers(doc: FilterDocument) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for block in doc.blocks:
        tags = block.tags
        if tags.get("type") == "value" and tags.get("tier"):
            out[tags["tier"]] = [n for n in block.base_types if n != PLACEHOLDER_BASE]
    return out


def move_base_type(doc: FilterDocument, name: str, source: Block, target: Block) -> bool:
    """Tier editing: move one ``BaseType`` value from ``source`` to ``target`` (same document)."""
    if source is target or name not in source.base_types:
        return False
    remaining = [n for n in source.base_types if n != name] or [PLACEHOLDER_BASE]
    line = source.get("BaseType")
    source.set_rule("BaseType", remaining, line.operator if line else "==", [True] * len(remaining))
    tline = target.get("BaseType")
    names = [n for n in target.base_types if n != PLACEHOLDER_BASE]
    if name not in names:
        names.append(name)
    target.set_rule("BaseType", names, tline.operator if tline else "==", [True] * len(names))
    doc.refresh()
    return True


# ------------------------------------------------------------------------------------------------------
# Master filter page model: item catalogue, categories, ground-label scan, visited filters, area, status
# ------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CatalogItem:
    """One row of the Items list: a base name the game data or the open filter knows."""
    name: str
    item_class: str = ""
    in_filter: bool = False          # named by a ``BaseType`` rule of the open filter


@dataclass(frozen=True)
class CategoryInfo:
    """One block category of the open filter and the base names its blocks list."""
    name: str
    blocks: int
    hidden: int
    items: tuple = ()


def filter_base_names(doc: FilterDocument) -> list[str]:
    """Every name listed by a ``BaseType`` rule, in file order, without duplicates or our placeholder."""
    seen: dict[str, None] = {}
    for block in doc.blocks:
        for name in block.base_types:
            if name != PLACEHOLDER_BASE:
                seen.setdefault(name, None)
    return list(seen)


def item_catalog(doc: FilterDocument, known: Mapping[str, str]) -> list[CatalogItem]:
    """Items to offer for an override: ``known`` (base name -> class label, from the game data) plus the
    names the open filter lists itself, sorted by name."""
    named = set(filter_base_names(doc))
    names = set(known) | named
    return [CatalogItem(name, known.get(name, ""), name in named) for name in sorted(names, key=str.casefold)]


def search_catalog(items: Sequence[CatalogItem], needle: str = "", *, only: Optional[Iterable[str]] = None,
                   limit: Optional[int] = None) -> list[CatalogItem]:
    """Rows whose name or class holds every word of ``needle`` (case-insensitive); names that start with
    the text come first. ``only`` restricts the rows to those names (scan results, one category)."""
    words = needle.casefold().split()
    wanted = None if only is None else {name.casefold() for name in only}
    first, rest = [], []
    whole = " ".join(words)
    for item in items:
        name = item.name.casefold()
        if wanted is not None and name not in wanted:
            continue
        hay = name + "\n" + item.item_class.casefold()
        if all(word in hay for word in words):
            (first if whole and name.startswith(whole) else rest).append(item)
    found = first + rest
    return found if limit is None else found[:limit]


def category_items(doc: FilterDocument) -> list[CategoryInfo]:
    """The open filter's block categories with the base names each one lists."""
    out = []
    for name, blocks in doc.categories().items():
        seen: dict[str, None] = {}
        for block in blocks:
            for base in block.base_types:
                if base != PLACEHOLDER_BASE:
                    seen.setdefault(base, None)
        out.append(CategoryInfo(name, len(blocks), sum(1 for b in blocks if b.visibility == "Hide"), tuple(seen)))
    return out


_STACK_PREFIX_RE = re.compile(r"^\s*\d+\s*[×xX]?\s+")


def ground_label_names(lines: Iterable[str], known: Iterable[str]) -> list[str]:
    """Known base names among recognised ground-label lines ("20x Chaos Orb" -> "Chaos Orb"), sorted.
    A line must be exactly one known name once its stack count is removed; near misses are dropped
    rather than guessed."""
    table = {name.casefold(): name for name in known}
    found = set()
    for line in lines:
        label = _STACK_PREFIX_RE.sub("", str(line)).strip().casefold()
        if label in table:
            found.add(table[label])
    return sorted(found, key=str.casefold)


class FilterVisits:
    """Back / forward through the filters opened in this session, like a browser history."""

    def __init__(self, limit: int = 50):
        self.entries: list[Any] = []
        self.position = -1
        self.limit = max(2, int(limit))

    def visit(self, key: Any) -> None:
        """Record that ``key`` is now open. Re-opening the current entry changes nothing; opening
        anything else drops the forward entries."""
        if key is None or (self.entries and self.entries[self.position] == key):
            return
        del self.entries[self.position + 1:]
        self.entries.append(key)
        del self.entries[:-self.limit]
        self.position = len(self.entries) - 1

    def target(self, delta: int) -> Any:
        """The entry ``delta`` steps away (-1 back, +1 forward) or ``None``."""
        index = self.position + delta
        return self.entries[index] if 0 <= index < len(self.entries) and delta else None

    def move(self, delta: int) -> Any:
        """Step and return the entry now current (``None`` and no change when there is none)."""
        key = self.target(delta)
        if key is not None:
            self.position += delta
        return key

    def forget(self, key: Any) -> None:
        """Drop a filter that can no longer be opened."""
        current = self.entries[self.position] if self.entries else None
        self.entries = [entry for entry in self.entries if entry != key]
        self.position = self.entries.index(current) if current in self.entries else len(self.entries) - 1

    @property
    def can_back(self) -> bool:
        return self.position > 0

    @property
    def can_forward(self) -> bool:
        return 0 <= self.position < len(self.entries) - 1


@dataclass(frozen=True)
class AreaState:
    """Where the character is, read from the game's own log."""
    name: str = ""
    level: int = 0
    area_id: str = ""

    @property
    def label(self) -> str:
        """``Temple of Kopec — level 42`` (the id stands in for a name the log has not revealed)."""
        name = self.name or self.area_id
        if name and self.level:
            return f"{name} — level {self.level}"
        return name or (f"Area level {self.level}" if self.level else "")


def find_client_log(env: Optional[Mapping[str, str]] = None) -> tuple[Optional[Path], str]:
    """``(path, source)`` of the game's ``Client.txt``: ``$POE2MT_CLIENT_LOG`` when set, else the best
    discovered installation. Blocking (game discovery): call from a worker thread. Never raises; without
    a log the path is ``None`` and the second value says why."""
    env = os.environ if env is None else env
    chosen = env.get("POE2MT_CLIENT_LOG", "")
    if chosen:
        path = Path(chosen).expanduser()
        return (path, "$POE2MT_CLIENT_LOG") if path.is_file() else (None, f"$POE2MT_CLIENT_LOG not found: {path}")
    try:
        from core import platform as plat
        inst = plat.discover(config=plat.load_config()).best()
    except Exception as exc:                         # discovery problems must not break the page
        return None, f"Game discovery failed: {exc}"
    if inst is None:
        return None, "Path of Exile 2 was not found, so there is no Client.txt to read."
    if not inst.log_path:
        return None, "No logs/Client.txt yet: start the game once."
    return Path(inst.log_path), inst.label or "game install"


class AreaWatch:
    """Current area and level from ``Client.txt`` (through ``core.gamelog``). Reading the log is a passive
    file read. :meth:`poll` blocks on disk I/O: call it from a worker thread, one caller at a time."""

    def __init__(self, path: os.PathLike | str, area_names: Any = None):
        from core import gamelog
        self.path = Path(path)
        self._gamelog = gamelog
        self.tailer = gamelog.LogTailer(self.path, gamelog.LogParser(area_names=area_names), start="end")

    @property
    def exists(self) -> bool:
        return bool(self.tailer.exists)

    @property
    def error(self) -> str:
        return self.tailer.last_error or ""

    def poll(self) -> Optional[AreaState]:
        """Read what the game appended and return the area the character is in now (``None`` until the
        log names one)."""
        self.tailer.poll()
        area = self.tailer.parser.area
        if area is None:
            return None
        return AreaState(area.name or "", int(area.level or 0), area.area_id or "")


def location_summary(location: Optional[FilterLocation], local_count: int = 0) -> tuple[str, str, str]:
    """``(short text, full explanation, kind)`` for the one-line folder status."""
    if location is None:
        return "Looking for the loot filter folder…", "Steam libraries and Wine/Proton prefixes", "info"
    detail = location.explanation or ""
    if location.folder is not None and location.status == "available":
        which = "Chosen folder" if location.source == "override" else "Game folder"
        count = f"{local_count} filter{'s' if local_count != 1 else ''}"
        return f"{which} · {location.folder.name or location.folder} · {count}", str(location.folder), "success"
    if location.status == "denied":
        return "No permission to write to the filter folder", detail, "error"
    if location.status == "none" or location.folder is None and location.source != "override":
        return "Game folder not found", detail, "warning"
    if location.source == "override":
        return "The chosen folder is missing", detail, "warning"
    return "Filter folder needs confirming", detail, "warning"


_SESSION_NOTES = {
    "sample": ("Bundled sample · read-only", "Bundled sample filter (original, not from the game). Use Save as… "
               "to put a copy in your filter folder.", "info"),
    "generated": ("Generated filter · not saved", "Generated master filter — not saved yet. Review it, then "
                  "Save as….", "info"),
    "online": ("Online filter copy · read-only", "Online filter cache from the game: read-only. Edits are saved "
               "as a new local filter.", "warning"),
    "backup": ("Restored version · not saved", "Restored from a saved version — Save to write it back.", "warning"),
}


def session_summary(session: FilterSession) -> tuple[str, str, str]:
    """``(short text, full explanation, kind)`` describing what is open."""
    note = _SESSION_NOTES.get(session.source)
    if note is not None:
        return note
    if session.path:
        return f"Editing {session.path.name}", f"Editing {session.path}", "neutral"
    return "", "", "neutral"
