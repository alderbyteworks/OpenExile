"""Client.txt reader for Path of Exile 2: typed events from the game log. GTK-free, stdlib only.

* :func:`parse_line` splits one raw line into its header fields.
* :class:`LogParser` turns lines into events (area changes, level-ups, deaths, whispers, AFK/DND, instance
  server, client start, ...) and de-duplicates the several lines the client writes for one area change.
* :class:`LogTailer` follows the file on disk across truncation, rotation, game restarts and partial
  writes, optionally persisting its offset, and never raises on I/O problems.
* :func:`classify_area` derives act / town / hideout / map facts from an internal area id.

Line formats were taken from real client logs (see ``data/platform/fixtures/manifest.json``). The game
only writes English system messages when the client language is English; other languages still produce
the language-independent events (area ids, instance server, client start, focus).

See ``docs/dev/platform.md`` for the API notes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, ClassVar, Iterable, Iterator, Mapping, Optional, Union

__all__ = [
    "LogLine", "parse_line", "AreaInfo", "classify_area", "map_tier", "load_area_names",
    "LogEvent", "ClientStarted", "ClientInfo", "LoginConnected", "InstanceServer", "AreaEntered",
    "AreaNameResolved", "LevelUp", "Death", "Whisper", "TradeOffer", "ChatMessage", "AwayStatus",
    "PlayerPresence", "TradeResult", "WindowFocus", "LogReset",
    "parse_trade_whisper", "LogParser", "LogTailer", "read_events", "default_state_path",
]

AreaNames = Union[Mapping[str, Any], Callable[[str], Optional[str]], None]

# --------------------------------------------------------------------------------------------------------
# Lines
# --------------------------------------------------------------------------------------------------------

_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) (?P<uptime>\d{1,18}) (?P<hash>[0-9a-fA-F]+) "
    r"\[(?P<level>[A-Z]+) Client (?P<pid>\d{1,18})\] (?P<msg>.*)$")
_OPENING_RE = re.compile(r"^(?P<ts>\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) \*{3,} LOG FILE OPENING \*{3,}\s*$")


@dataclass(frozen=True)
class LogLine:
    """Header fields of one Client.txt line.

    ``timestamp`` is the player's local wall-clock time (no time zone in the log). ``uptime_ms`` is the
    client's millisecond tick counter, monotonic within one run - prefer it for durations. ``hash``
    identifies the message type inside the client and changes between game versions.
    """
    timestamp: Optional[datetime]
    uptime_ms: int
    hash: str
    level: str                      # INFO / DEBUG / WARN / CRIT
    pid: int
    message: str
    opening: bool = False           # the "***** LOG FILE OPENING *****" marker


def _timestamp(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(text, "%Y/%m/%d %H:%M:%S")
    except ValueError:
        return None


def parse_line(raw: str) -> Optional[LogLine]:
    """Parse one line (without or with its line ending). ``None`` for continuation / foreign lines."""
    raw = raw.rstrip("\r\n")
    m = _LINE_RE.match(raw)
    if m:
        return LogLine(_timestamp(m["ts"]), int(m["uptime"]), m["hash"].lower(), m["level"], int(m["pid"]), m["msg"])
    m = _OPENING_RE.match(raw)
    if m:
        return LogLine(_timestamp(m["ts"]), 0, "", "", 0, "LOG FILE OPENING", True)
    return None


# --------------------------------------------------------------------------------------------------------
# Area ids
# --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class AreaInfo:
    """Facts derived from an internal area id alone (no dataset needed).

    ``kind`` is one of ``campaign``, ``interlude``, ``town``, ``hideout``, ``map``, ``endgame_town`` or
    ``other``. ``act`` is set for ``G<n>_...`` ids, ``interlude`` for ``P<n>_...`` ids. ``cruel`` marks
    the ``C_`` prefix used by the second campaign pass in early-access patches before 0.3.
    """
    area_id: str                    # as logged
    canonical_id: str               # without the C_ prefix and stray trailing underscore
    kind: str
    act: Optional[int] = None
    interlude: Optional[int] = None
    is_town: bool = False
    is_hideout: bool = False
    is_map: bool = False
    cruel: bool = False

    @property
    def is_safe(self) -> bool:
        """Towns and hideouts: no combat, a run timer may want to pause or ignore them."""
        return self.is_town or self.is_hideout


_ACT_RE = re.compile(r"^G(\d+)_(.+)$", re.I)
_INTERLUDE_RE = re.compile(r"^P(\d+)_(.+)$", re.I)


def classify_area(area_id: str) -> AreaInfo:
    """Classify an area id from a ``Generating level N area "<id>"`` line.

    Verified id shapes: ``G1_1`` .. ``G4_13`` (acts), ``G3_town`` (act towns), ``P1_1`` / ``P1_town``
    (interludes), ``G_Endgame_Town``, ``Hideout*``, ``Map*``. The client has logged a few ids with a stray
    trailing underscore (``C_G2_9_2_``); that is normalised in ``canonical_id``.
    """
    raw = area_id or ""
    canonical = raw.rstrip("_") if raw.endswith("_") and len(raw) > 1 else raw
    cruel = False
    if re.match(r"^C_[GP]\d", canonical, re.I):
        cruel, canonical = True, canonical[2:]
    low = canonical.casefold()
    if low == "g_endgame_town":
        return AreaInfo(raw, canonical, "endgame_town", is_town=True)
    if low.startswith("hideout"):
        return AreaInfo(raw, canonical, "hideout", is_hideout=True)
    if low.startswith("map"):
        return AreaInfo(raw, canonical, "map", is_map=True)
    m = _ACT_RE.match(canonical)
    if m:
        town = m.group(2).casefold() == "town"
        return AreaInfo(raw, canonical, "town" if town else "campaign", act=int(m.group(1)), is_town=town, cruel=cruel)
    m = _INTERLUDE_RE.match(canonical)
    if m:
        town = m.group(2).casefold() == "town"
        return AreaInfo(raw, canonical, "town" if town else "interlude", interlude=int(m.group(1)), is_town=town,
                        cruel=cruel)
    return AreaInfo(raw, canonical, "other")


def map_tier(area_level: int) -> Optional[int]:
    """Waystone tier for an endgame map of ``area_level`` (tier = level - 64), ``None`` below tier 1.

    The offset is the one community log trackers use for PoE2; treat it as a hint, not as game data.
    """
    tier = int(area_level) - 64
    return tier if tier >= 1 else None


def load_area_names(path: Union[str, os.PathLike]) -> dict:
    """Load an area-name table for :class:`LogParser`: JSON ``{"G1_1": "The Riverbank", ...}`` or
    ``{"G1_1": {"name": "The Riverbank", ...}}``. Keys are matched case-insensitively. Raises on I/O or
    JSON errors (the caller decides whether names are optional)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError("area name table must be a JSON object")
    table = {}
    for key, value in data.items():
        name = value.get("name") if isinstance(value, Mapping) else value
        if isinstance(key, str) and isinstance(name, str) and name:
            table[key.casefold()] = name
    return table


def _lookup_name(names: AreaNames, info: AreaInfo) -> str:
    if names is None:
        return ""
    for key in dict.fromkeys((info.area_id, info.canonical_id, info.area_id.casefold(), info.canonical_id.casefold())):
        try:
            value = names(key) if callable(names) else names.get(key)
        except Exception:               # a resolver hook must never break log reading
            value = None
        if isinstance(value, Mapping):
            value = value.get("name")
        if isinstance(value, str) and value:
            return value
    return ""


# --------------------------------------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True, kw_only=True)
class LogEvent:
    """Base of all events. ``kind`` is a stable string for dispatch tables and storage."""
    kind: ClassVar[str] = "event"
    timestamp: Optional[datetime] = None        # local wall-clock time from the log line
    uptime_ms: int = 0                          # client tick counter of the line (0 for synthetic events)
    line: str = field(default="", repr=False, compare=False)    # the raw log line

    def as_dict(self) -> dict:
        data = asdict(self)
        data["kind"] = self.kind
        data["timestamp"] = self.timestamp.isoformat() if self.timestamp else None
        return data


@dataclass(frozen=True, kw_only=True)
class ClientStarted(LogEvent):
    """The game client was started (``***** LOG FILE OPENING *****``)."""
    kind: ClassVar[str] = "client_started"


@dataclass(frozen=True, kw_only=True)
class ClientInfo(LogEvent):
    """A start-up fact: ``key`` is ``settings_directory``, ``current_directory``, ``cache_directory``,
    ``download_directory``, ``build_revision`` or ``engine_version``; directories are Windows paths as the game sees them."""
    kind: ClassVar[str] = "client_info"
    key: str
    value: str


@dataclass(frozen=True, kw_only=True)
class LoginConnected(LogEvent):
    """Connected to a login gateway (``Connected to fra.login.pathofexile2.com in 31ms.``)."""
    kind: ClassVar[str] = "login_connected"
    server: str
    latency_ms: int


@dataclass(frozen=True, kw_only=True)
class InstanceServer(LogEvent):
    """About to join an instance (``Connecting to instance server at <host>:<port>``)."""
    kind: ClassVar[str] = "instance_server"
    host: str
    port: int

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass(frozen=True, kw_only=True)
class AreaEntered(LogEvent):
    """The character entered an area. Exactly one per area change, however many lines describe it.

    ``name`` is filled from the area-name table if one was given; otherwise it is empty here and an
    :class:`AreaNameResolved` follows as soon as the log reveals the display name. ``visit`` counts how
    often this exact instance layout (``area_id`` + ``seed``) was entered in this log session, so
    ``is_reentry`` is True when returning to the same instance (after a death, a portal trip, ...).
    Towns and hideouts always use seed 1. ``area_id`` is empty when only a ``You have entered`` line was
    available.
    """
    kind: ClassVar[str] = "area_entered"
    area_id: str
    level: int = 0
    seed: int = 0
    name: str = ""
    info: AreaInfo = field(default_factory=lambda: classify_area(""))
    instance_id: str = ""
    server: str = ""
    visit: int = 1
    source: str = "generating"                  # "generating" | "entered-line"

    @property
    def is_reentry(self) -> bool:
        return self.visit > 1


@dataclass(frozen=True, kw_only=True)
class AreaNameResolved(LogEvent):
    """The display name of the current area became known (or was corrected) after :class:`AreaEntered`."""
    kind: ClassVar[str] = "area_name"
    area_id: str
    name: str
    source: str                                 # "entered-line" | "scene"


@dataclass(frozen=True, kw_only=True)
class LevelUp(LogEvent):
    """``<character> (<class>) is now level <n>`` - logged for every player in the instance."""
    kind: ClassVar[str] = "level_up"
    character: str
    char_class: str
    level: int
    is_self: Optional[bool] = None              # None when the parser does not know the player's character


@dataclass(frozen=True, kw_only=True)
class Death(LogEvent):
    """``<character> has been slain.`` (``cause="slain"``) or ``has committed suicide.``"""
    kind: ClassVar[str] = "death"
    character: str
    cause: str = "slain"
    area_id: str = ""
    is_self: Optional[bool] = None


@dataclass(frozen=True)
class TradeOffer:
    """A trade-site whisper in the English template. ``price_amount`` is None for unpriced offers."""
    item: str
    league: str
    price_amount: Optional[float] = None
    price_currency: str = ""
    stash_tab: str = ""
    left: Optional[int] = None
    top: Optional[int] = None
    quantity: Optional[float] = None            # bulk exchange offers: how many of ``item``
    note: str = ""                              # text the buyer appended after the template


@dataclass(frozen=True, kw_only=True)
class Whisper(LogEvent):
    """A private message. ``direction`` is ``"from"``, ``"to"`` or ``"unknown"`` (some PoE2 patches logged
    whispers as ``@Name:`` without From/To). ``trade`` is set when the text is a trade-site offer."""
    kind: ClassVar[str] = "whisper"
    direction: str
    player: str
    message: str
    guild: str = ""
    trade: Optional[TradeOffer] = None


@dataclass(frozen=True, kw_only=True)
class ChatMessage(LogEvent):
    """Public chat. ``channel`` is ``global`` (#), ``trade`` ($), ``party`` (%) or ``guild`` (&)."""
    kind: ClassVar[str] = "chat"
    channel: str
    player: str
    message: str
    guild: str = ""


@dataclass(frozen=True, kw_only=True)
class AwayStatus(LogEvent):
    """``AFK mode is now ON. Autoreply "..."`` / ``OFF`` and the same for ``DND``."""
    kind: ClassVar[str] = "away"
    mode: str                                   # "AFK" | "DND"
    on: bool
    autoreply: str = ""


@dataclass(frozen=True, kw_only=True)
class PlayerPresence(LogEvent):
    """Another player joined or left the current area."""
    kind: ClassVar[str] = "player_presence"
    player: str
    joined: bool


@dataclass(frozen=True, kw_only=True)
class TradeResult(LogEvent):
    """A player-to-player trade window finished (``Trade accepted.`` / ``Trade cancelled.``)."""
    kind: ClassVar[str] = "trade_result"
    accepted: bool


@dataclass(frozen=True, kw_only=True)
class WindowFocus(LogEvent):
    """The game window gained or lost input focus (``[WINDOW] Gained focus``)."""
    kind: ClassVar[str] = "window_focus"
    focused: bool


@dataclass(frozen=True, kw_only=True)
class LogReset(LogEvent):
    """Emitted by :class:`LogTailer` when continuity was lost: ``reason`` is ``truncated`` (file shrank),
    ``rotated`` (file replaced) or ``skipped`` (too much unread backlog; older lines were not parsed)."""
    kind: ClassVar[str] = "log_reset"
    reason: str


# --------------------------------------------------------------------------------------------------------
# Message patterns (all anchored at the start of the message, so chat text cannot forge system events:
# chat lines always start with a channel sigil or "<name>: ", system lines with ": ")
# --------------------------------------------------------------------------------------------------------

# Numbers are length-bounded so a corrupt line can never hit Python's int-conversion digit limit.
_GENERATING = re.compile(r'^Generating level (\d{1,9}) area "([^"]*)" with seed (\d{1,18})')
_ENTERED = re.compile(r"^: You have entered (.+?)\.?\s*$")
_INSTANCE = re.compile(r"^Connecting to instance server at (\S+?):(\d{1,9})\s*$")
_INSTANCE_ID = re.compile(r"^Client-Safe Instance ID = (\d{1,40})")
_SCENE = re.compile(r"^\[SCENE\] Set Source \[(.*)\]\s*$")
_LOGIN = re.compile(r"^Connected to (\S+) in (\d{1,9})ms\.?")
_LEVEL = re.compile(r"^: (.+?) \(([^()]+)\) is now level (\d{1,9})")
_SLAIN = re.compile(r"^: (\S+) has been slain\.")
_SUICIDE = re.compile(r"^: (\S+) has committed suicide\.")
_AWAY = re.compile(r'^: (AFK|DND) mode is now (ON|OFF)\.?(?: Autoreply "(.*)")?')
# The guild tag is everything up to the last "> " before the name: tags may themselves contain < and >.
_WHISPER = re.compile(r"^@(?:(From|To) )?(?:<([^:]*)> )?([^:\s][^:]*?): (.*)$")
_CHAT = re.compile(r"^([#$%&])(?:<([^:]*)> )?([^:]*): (.*)$")
_PRESENCE = re.compile(r"^: (\S+) has (joined|left) the area\.")
_TRADE = re.compile(r"^: Trade (accepted|cancelled)\.")
_FOCUS = re.compile(r"^\[WINDOW\] (Gained|Lost) focus")
_ENGINE_DIR = re.compile(r"^\[ENGINE\] (Current|Cache|Download|Settings) directory: (.+?)\s*$")
_ENGINE_BUILD = re.compile(r"^\[ENGINE\] Build Revision: (\S+)")
_ENGINE_VERSION = re.compile(r"^\[ENGINE\] Running Engine version (\S+)")
_CHANNELS = {"#": "global", "$": "trade", "%": "party", "&": "guild"}

_TRADE_PREFIX = "Hi, I would like to buy your "
_TRADE_POSITION = re.compile(r'\s*\(stash tab "(?P<tab>.*?)"; position: left (?P<left>\d{1,9}), top (?P<top>\d{1,9})\)')
_TRADE_PRICE = re.compile(r"^(?P<item>.+) listed for (?P<amount>\d[\d.,]*) (?P<currency>.+?) in (?P<league>.+)$")
_TRADE_BULK = re.compile(
    r"^Hi, I'd like to buy your (?P<qty>[\d.,]+) (?P<item>.+?) for my (?P<amount>[\d.,]+) (?P<currency>.+?) in "
    r"(?P<league>[^.]+)\.?(?P<note>.*)$")


def _number(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    try:
        value = float(text.replace(",", ""))
    except (ValueError, OverflowError):
        return None
    return value if value == value and abs(value) != float("inf") else None


def parse_trade_whisper(message: str) -> Optional[TradeOffer]:
    """Parse the English trade-site whisper templates; ``None`` for anything else.

    Handles ``Hi, I would like to buy your <item> listed for <n> <currency> in <league> (stash tab "<tab>";
    position: left <x>, top <y>)`` (price and position optional) and the bulk form ``Hi, I'd like to buy
    your <n> <item> for my <m> <currency> in <league>.``
    """
    text = message.strip()
    m = _TRADE_BULK.match(text)
    if m:
        return TradeOffer(item=m["item"], league=m["league"].strip(), price_amount=_number(m["amount"]),
                          price_currency=m["currency"], quantity=_number(m["qty"]), note=m["note"].strip())
    if not text.startswith(_TRADE_PREFIX):
        return None
    body = text[len(_TRADE_PREFIX):]
    tab, left, top, note = "", None, None, ""
    position = _TRADE_POSITION.search(body)
    if position:
        tab, left, top = position["tab"], int(position["left"]), int(position["top"])
        note = body[position.end():].strip()
        body = body[:position.start()]
    else:                                                 # no position block: "... in Standard. thanks"
        body, dot, rest = body.partition(". ")
        note = rest.strip()
        body = body.rstrip(".")
    amount, currency = None, ""
    priced = _TRADE_PRICE.match(body)
    if priced:
        item, amount, currency, league = priced["item"], _number(priced["amount"]), priced["currency"], priced["league"]
    else:
        item, sep, league = body.rpartition(" in ")
        if not sep:
            return None
    if not item.strip() or not league.strip():
        return None
    return TradeOffer(item=item.strip(), league=league.strip(), price_amount=amount, price_currency=currency,
                      stash_tab=tab, left=left, top=top, note=note)


# --------------------------------------------------------------------------------------------------------
# Parser
# --------------------------------------------------------------------------------------------------------

class LogParser:
    """Stateful line → event translator.

    ``area_names`` is the area-id → display-name hook: a mapping (see :func:`load_area_names`) or a
    callable ``(area_id) -> name | None``. ``character`` is the player's own character name; when set,
    :class:`LevelUp` and :class:`Death` carry ``is_self``.

    De-duplication: the client writes several lines for one area change (``Generating level``, one or more
    ``[SCENE] Set Source`` and, depending on client settings, ``You have entered``). They yield exactly one
    :class:`AreaEntered`, plus at most one :class:`AreaNameResolved` per name source. A ``Generating`` line
    that is observed twice (same tick, id and seed), or repeated for the same instance without a new
    instance connection, is dropped; so is a repeated ``You have entered <same name>`` without a new
    instance connection.

    State you may read: ``area`` (current :class:`AreaEntered` or None), ``client`` (dict of
    :class:`ClientInfo` values of the current run), ``last_login``.
    """

    def __init__(self, area_names: AreaNames = None, character: Optional[str] = None):
        self.area_names = area_names
        self.character = character
        self.area: Optional[AreaEntered] = None
        self.client: dict = {}
        self.last_login: Optional[LoginConnected] = None
        self._visits: dict = {}
        self._reset_run()

    def _reset_run(self) -> None:
        self.area = None
        self._server = ""
        self._instance_id = ""
        self._connected_since_area = True
        self._entered_seen = False
        self._name_source = ""
        self._last_signature: Optional[tuple] = None

    def reset(self) -> None:
        """Forget all state (used when the log file was replaced)."""
        self._visits.clear()
        self.client = {}
        self.last_login = None
        self._reset_run()

    # -- helpers ---------------------------------------------------------------------------------------
    def _is_self(self, name: str) -> Optional[bool]:
        return None if not self.character else name.casefold() == self.character.casefold()

    def _set_name(self, name: str, source: str, base: dict) -> list:
        area = self.area
        if area is None:
            return []
        rank = {"": 0, "scene": 1, "table": 2, "entered-line": 3}
        if rank[source] <= rank[self._name_source] or not name:
            return []
        self._name_source = source
        if name == area.name:
            return []
        self.area = replace(area, name=name)
        return [AreaNameResolved(area_id=area.area_id, name=name, source=source, **base)]

    # -- main entry ------------------------------------------------------------------------------------
    def feed_line(self, raw: str) -> list:
        """Parse one line and return the events it produced (usually none)."""
        line = parse_line(raw)
        if line is None:
            return []
        base = dict(timestamp=line.timestamp, uptime_ms=line.uptime_ms, line=raw.rstrip("\r\n"))
        if line.opening:
            self._reset_run()
            self.client = {}
            return [ClientStarted(**base)]
        msg = line.message
        first = msg[:1]

        if first == "G":
            m = _GENERATING.match(msg)
            if m:
                return self._on_generating(int(m.group(1)), m.group(2), int(m.group(3)), line, base)
            return []
        if first == ":":
            return self._on_system(msg, base)
        if first == "C":
            m = _INSTANCE.match(msg)
            if m:
                self._server = f"{m.group(1)}:{m.group(2)}"
                self._instance_id = ""
                self._connected_since_area = True
                return [InstanceServer(host=m.group(1), port=int(m.group(2)), **base)]
            m = _INSTANCE_ID.match(msg)
            if m:
                self._instance_id = m.group(1)
                return []
            m = _LOGIN.match(msg)
            if m:
                self.last_login = LoginConnected(server=m.group(1), latency_ms=int(m.group(2)), **base)
                return [self.last_login]
            return []
        if first == "[":
            m = _SCENE.match(msg)
            if m:
                name = m.group(1).strip()
                if name and not name.startswith("("):       # "(null)" / "(unknown)" placeholders
                    return self._set_name(name, "scene", base)
                return []
            m = _FOCUS.match(msg)
            if m:
                return [WindowFocus(focused=m.group(1) == "Gained", **base)]
            m = _ENGINE_DIR.match(msg)
            if m:
                key = m.group(1).lower() + "_directory"
                self.client[key] = m.group(2)
                return [ClientInfo(key=key, value=m.group(2), **base)]
            m = _ENGINE_BUILD.match(msg)
            if m:
                self.client["build_revision"] = m.group(1)
                return [ClientInfo(key="build_revision", value=m.group(1), **base)]
            m = _ENGINE_VERSION.match(msg)
            if m:
                self.client["engine_version"] = m.group(1)
                return [ClientInfo(key="engine_version", value=m.group(1), **base)]
            return []
        if first == "@":
            m = _WHISPER.match(msg)
            if m:
                direction = (m.group(1) or "unknown").lower()
                return [Whisper(direction=direction, player=m.group(3).strip(), guild=m.group(2) or "",
                                message=m.group(4), trade=parse_trade_whisper(m.group(4)), **base)]
            return []
        if first in _CHANNELS:
            m = _CHAT.match(msg)
            if m:
                return [ChatMessage(channel=_CHANNELS[m.group(1)], player=m.group(3).strip(), guild=m.group(2) or "",
                                    message=m.group(4), **base)]
        return []

    def _on_generating(self, level: int, area_id: str, seed: int, line: LogLine, base: dict) -> list:
        signature = (line.timestamp, line.uptime_ms, area_id, seed)
        if signature == self._last_signature:
            return []                                       # the very same line observed twice
        self._last_signature = signature
        current = self.area
        if (current is not None and not self._connected_since_area and current.area_id == area_id
                and current.seed == seed and current.instance_id == self._instance_id):
            return []                                       # second description of the same area entry
        info = classify_area(area_id)
        key = (info.canonical_id.casefold(), seed, info.cruel)
        visit = self._visits.get(key, 0) + 1
        self._visits[key] = visit
        name = _lookup_name(self.area_names, info)
        self.area = AreaEntered(area_id=area_id, level=level, seed=seed, name=name, info=info,
                                instance_id=self._instance_id, server=self._server, visit=visit,
                                source="generating", **base)
        self._connected_since_area = False
        self._entered_seen = False
        self._name_source = "table" if name else ""
        return [self.area]

    def _on_system(self, msg: str, base: dict) -> list:
        m = _ENTERED.match(msg)
        if m:
            name = m.group(1).strip()
            if self.area is not None and not self._entered_seen:
                self._entered_seen = True
                return self._set_name(name, "entered-line", base)
            if (self.area is not None and not self._connected_since_area
                    and self.area.name.casefold() == name.casefold()):
                return []                                   # second observation of the entry already reported
            # no Generating line described this entry: the name is all we have
            key = ("name:" + name.casefold(), 0, False)
            visit = self._visits.get(key, 0) + 1
            self._visits[key] = visit
            self.area = AreaEntered(area_id="", name=name, info=classify_area(""), instance_id=self._instance_id,
                                    server=self._server, visit=visit, source="entered-line", **base)
            self._connected_since_area = False
            self._entered_seen = True
            self._name_source = "entered-line"
            return [self.area]
        m = _LEVEL.match(msg)
        if m:
            return [LevelUp(character=m.group(1), char_class=m.group(2), level=int(m.group(3)),
                            is_self=self._is_self(m.group(1)), **base)]
        m = _SLAIN.match(msg)
        cause = "slain"
        if not m:
            m, cause = _SUICIDE.match(msg), "suicide"
        if m:
            return [Death(character=m.group(1), cause=cause, area_id=self.area.area_id if self.area else "",
                          is_self=self._is_self(m.group(1)), **base)]
        m = _AWAY.match(msg)
        if m:
            return [AwayStatus(mode=m.group(1), on=m.group(2) == "ON", autoreply=m.group(3) or "", **base)]
        m = _PRESENCE.match(msg)
        if m:
            return [PlayerPresence(player=m.group(1), joined=m.group(2) == "joined", **base)]
        m = _TRADE.match(msg)
        if m:
            return [TradeResult(accepted=m.group(1) == "accepted", **base)]
        return []

    def feed(self, lines: Iterable[str]) -> list:
        """Parse many lines; returns all events in order."""
        events: list = []
        for raw in lines:
            events += self.feed_line(raw)
        return events


def read_events(source: Union[str, os.PathLike, Iterable[str]], parser: Optional[LogParser] = None) -> list:
    """Parse a whole log file (path) or an iterable of lines; for history import and tests.

    A path is read as UTF-8 with undecodable bytes replaced. Raises ``OSError`` if the path is unreadable.
    """
    parser = parser or LogParser()
    if isinstance(source, (str, os.PathLike)):
        with open(source, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            return parser.feed(fh)
    return parser.feed(source)


# --------------------------------------------------------------------------------------------------------
# Tailer
# --------------------------------------------------------------------------------------------------------

def default_state_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """``$XDG_STATE_HOME/poe2-multitool/gamelog.json`` (``~/.local/state`` when unset)."""
    env = os.environ if env is None else env
    base = env.get("XDG_STATE_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "state")
    return Path(base) / "poe2-multitool" / "gamelog.json"


#: Serialises read-modify-write of the shared state file between tailers in this process.
_STATE_LOCK = threading.Lock()


class LogTailer:
    """Follow Client.txt and return new events from :meth:`poll`.

    * ``start="end"`` (default) begins after the last complete line present when first polled - old history
      is not replayed - but the parser is *primed* with the end of the file so ``parser.area`` and
      ``parser.client`` describe the current game state. ``start="beginning"`` replays the whole file.
    * Partial lines (the game is mid-write) stay unread until their newline arrives.
    * A shrunken file is ``truncated``; a file whose first bytes changed was ``rotated`` (replaced). Both
      restart from offset 0 and emit :class:`LogReset` first. A game restart appends to the same file and
      shows up as :class:`ClientStarted`.
    * With ``state_path`` the offset is persisted after each poll that advanced, keyed by the log's path, so
      a restarted tool resumes where it stopped and reports what happened in between. If more than
      ``max_backlog`` bytes are unread, the older part is skipped (:class:`LogReset` ``skipped``).
    * I/O errors never raise: :meth:`poll` returns ``[]`` and ``last_error`` holds the message.

    Use one tailer from one worker thread (never the GTK thread). Several tailers may share a state file.
    """

    HEAD_BYTES = 64
    PRIME_BYTES = 512 * 1024
    MAX_LINE_BYTES = 1024 * 1024

    def __init__(self, path: Union[str, os.PathLike], parser: Optional[LogParser] = None, *,
                 state_path: Union[str, os.PathLike, None] = None, start: str = "end",
                 max_backlog: int = 16 * 1024 * 1024, max_read: int = 8 * 1024 * 1024):
        if start not in ("end", "beginning"):
            raise ValueError("start must be 'end' or 'beginning'")
        self.path = Path(path)
        self.parser = parser or LogParser()
        self.state_path = Path(state_path) if state_path else None
        self.start = start
        self.max_backlog = max(0, int(max_backlog))
        self.max_read = max(1, int(max_read))
        self.offset = 0
        self.last_error = ""
        self.exists = False
        self._head = ""
        self._head_len = 0
        self._initialised = False
        self._saved: Optional[tuple] = None
        self._load_state()

    # -- persistence -----------------------------------------------------------------------------------
    def _key(self) -> str:
        return os.path.abspath(self.path)

    def _load_state(self) -> None:
        if not self.state_path:
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            entry = data["files"][self._key()]
            offset, head, head_len = int(entry["offset"]), str(entry["head"]), int(entry["head_len"])
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return                                          # no usable state: behave like a first run
        if offset >= 0 and 0 < head_len <= self.HEAD_BYTES:
            self._saved = (offset, head, head_len)

    def save_state(self) -> bool:
        """Persist the current offset now. Returns False (and sets ``last_error``) if it could not be saved."""
        if not self.state_path or not self._initialised:
            return False
        try:
            with _STATE_LOCK:                               # tailers of several logs may share one state file
                try:
                    data = json.loads(self.state_path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
                        raise ValueError
                except (OSError, ValueError):
                    data = {"schema": 1, "files": {}}
                data["files"][self._key()] = {"offset": self.offset, "head": self._head,
                                              "head_len": self._head_len, "saved": int(time.time())}
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=self.state_path.name + ".", suffix=".tmp",
                                           dir=self.state_path.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(json.dumps(data, indent=1, sort_keys=True))
                    os.replace(tmp, self.state_path)
                finally:
                    if os.path.lexists(tmp):
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
            return True
        except (OSError, ValueError, TypeError) as exc:
            self.last_error = f"could not save log position: {exc}"
            return False

    # -- file helpers ----------------------------------------------------------------------------------
    @staticmethod
    def _hash(data: bytes) -> str:
        return hashlib.sha1(data).hexdigest()

    def _read_head(self, fh, length: int) -> bytes:
        fh.seek(0)
        return fh.read(length)

    def _prime(self, fh, end: int) -> None:
        """Feed the parser the tail of ``[0, end)`` (from the last client start) and discard the events."""
        begin = max(0, end - self.PRIME_BYTES)
        fh.seek(begin)
        data = fh.read(end - begin)
        if begin > 0:
            cut = data.find(b"\n")
            data = data[cut + 1:] if cut >= 0 else b""
        marker = data.rfind(b"LOG FILE OPENING")
        if marker >= 0:
            data = data[data.rfind(b"\n", 0, marker) + 1:]
        for raw in data.split(b"\n"):
            self.parser.feed_line(raw.decode("utf-8", "replace"))

    @staticmethod
    def _line_start(fh, position: int, size: int) -> int:
        """First line boundary at or after ``position``."""
        if position <= 0:
            return 0
        fh.seek(position - 1)
        chunk = fh.read(min(size - position + 1, 1024 * 1024))
        cut = chunk.find(b"\n")
        return size if cut < 0 else position + cut

    # -- polling ---------------------------------------------------------------------------------------
    def poll(self) -> list:
        """Read whatever was appended since the last call and return the resulting events."""
        self.last_error = ""
        try:
            with open(self.path, "rb") as fh:
                self.exists = True
                return self._poll_open(fh)
        except FileNotFoundError:
            self.exists = False
            self.last_error = f"{self.path} does not exist (the game has not been started yet?)"
            return []
        except OSError as exc:
            self.last_error = f"cannot read {self.path}: {exc}"
            return []

    def _poll_open(self, fh) -> list:
        size = os.fstat(fh.fileno()).st_size
        events: list = []
        before = (self.offset, self._head, self._head_len)

        if not self._initialised:
            self._initialised = True
            resumed = False
            if self._saved is not None:
                offset, head, head_len = self._saved
                if size >= offset and self._hash(self._read_head(fh, head_len)) == head:
                    self._head, self._head_len, resumed = head, head_len, True
                    if size - offset > self.max_backlog:
                        offset = self._line_start(fh, size - self.max_backlog, size)
                        events.append(LogReset(reason="skipped"))
                    self.offset = offset
                    self._prime(fh, offset)
            if not resumed:
                if self.start == "end":
                    fh.seek(0)
                    # last complete line boundary
                    tail_start = max(0, size - self.MAX_LINE_BYTES)
                    fh.seek(tail_start)
                    cut = fh.read(size - tail_start).rfind(b"\n")
                    self.offset = tail_start + cut + 1 if cut >= 0 else (0 if tail_start == 0 else size)
                    self._prime(fh, self.offset)
                else:
                    self.offset = 0
        else:
            reason = ""
            if self._head_len:
                head = self._read_head(fh, self._head_len)
                if len(head) < self._head_len:
                    reason = "truncated"
                elif self._hash(head) != self._head:
                    reason = "truncated" if size < self.offset else "rotated"
            if not reason and size < self.offset:
                reason = "truncated"
            if reason:
                self.offset, self._head, self._head_len = 0, "", 0
                self.parser.reset()
                events.append(LogReset(reason=reason))

        if self._head_len < self.HEAD_BYTES and size > self._head_len:
            head = self._read_head(fh, self.HEAD_BYTES)
            self._head, self._head_len = self._hash(head), len(head)

        remaining = size - self.offset
        budget = self.max_read
        while remaining > 0 and budget > 0:
            fh.seek(self.offset)
            data = fh.read(min(remaining, budget, 4 * 1024 * 1024))
            if not data:
                break
            cut = data.rfind(b"\n")
            line_limit = min(remaining, self.MAX_LINE_BYTES)
            if cut < 0 and len(data) < line_limit:          # the read budget ended inside a line: finish it
                data += fh.read(line_limit - len(data))
                cut = data.rfind(b"\n")
            if cut < 0:
                if len(data) < self.MAX_LINE_BYTES:
                    break                                   # partial line: wait for its newline
                cut = len(data) - 1                         # absurdly long line: take it as is
            complete = data[:cut + 1]
            at_file_start = self.offset == 0
            self.offset += len(complete)
            remaining -= len(complete)
            budget -= len(complete)
            if at_file_start and complete.startswith(b"\xef\xbb\xbf"):
                complete = complete[3:]
            for raw in complete.split(b"\n"):
                if raw:
                    events += self.parser.feed_line(raw.decode("utf-8", "replace"))
            if cut + 1 < len(data) and len(data) - cut - 1 >= remaining:
                break                                       # only a partial line is left
        if self.state_path and (self.offset, self._head, self._head_len) != before:
            self.save_state()
        return events

    def follow(self, interval: float = 0.5, stop: Any = None) -> Iterator[LogEvent]:
        """Blocking generator for a worker thread: yields events forever, polling every ``interval`` seconds.
        ``stop`` is an optional ``threading.Event``; the generator ends when it is set."""
        while stop is None or not stop.is_set():
            for event in self.poll():
                yield event
            if stop is not None:
                if stop.wait(interval):
                    break
            else:
                time.sleep(interval)
