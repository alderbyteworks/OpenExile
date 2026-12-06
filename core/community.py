"""Community and accounts service layer (COM-01..03, WEB-02/03/05/06, spec sections 9 and 10).

GTK-free, stdlib only. API notes and the REST contract: docs/dev/community.md.

The original operator's backend is not available to this project, so this module defines its own
identities, listings and moderation behind one interface, ``ServiceBackend``:

* ``LocalBackend``   complete and offline. One local profile in the shared SQLite database. Other players'
  listings, crafts, hideouts, runs and player cards arrive as shareable JSON bundles (file or paste).
* ``RemoteBackend``  HTTP/JSON adapter for an operator-hosted service. Not configured by default; every
  call then raises ``NotConfigured``.

    from core import community
    backend = community.get_backend(ctx.db)          # LocalBackend unless settings select the remote one
    backend.sign_in(name="Exile")
    listing = backend.create_listing({"title": "Xesht carry", "category": "Boss Carry",
                                      "league": "Standard", "price": 2, "currency": "divine"},
                                     request_id=community.new_request_id())

Remote calls block: run them through the async helper in core/ui.py. LocalBackend calls are short SQLite
transactions and must run on the thread that owns the connection (the GTK thread for ``ctx.db``).
"""
from __future__ import annotations

import abc
import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
import zlib
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from core import storage

__all__ = [
    "CommunityError", "NotConfigured", "NotSignedIn", "SessionExpired", "PermissionDenied",
    "NotFound", "ValidationError", "Conflict", "IntegrityError", "ServiceUnavailable", "Unsupported",
    "Identity", "Session", "BackendStatus", "Participant", "Listing", "ListingEvent", "Block", "PlayerCard",
    "DailyReward", "ShopItem", "LeaderboardEntry", "HideoutTemplate", "HideoutDownload", "Craft",
    "SpeedrunEntry", "Draft", "ImportResult", "ReadInfo",
    "ServiceBackend", "LocalBackend", "RemoteBackend", "Drafts", "publish", "get_backend",
    "new_request_id", "make_bundle", "encode_bundle", "decode_bundle", "join_terms", "contact_text",
    "level_for_xp", "xp_for_level", "trust_rank", "utc_day", "sniff_hideout",
    "LISTING_CATEGORIES", "LISTING_KINDS", "LISTING_STATUSES", "LOCAL_SHOP", "BUNDLE_KINDS", "DRAFT_KINDS",
]

# ----------------------------------------------------------------------------------------- constants

#: Service Board categories of the original site (docs/dev/poe2mt-site-reference.md, "Community").
LISTING_CATEGORIES = (
    "Boss Carry", "Trial Carry", "Challenges", "Gold Rotations", "Map Hosting", "Instilling", "Atlas Unlocks",
    "Custom Services", "Leveling Carry", "Campaign / Act Carry", "Build Sales", "Gear Sales",
    "Guild Recruitment", "Streamer Events", "Private Leagues",
)
LISTING_KINDS = ("offer", "request")
LISTING_STATUSES = ("open", "in_progress", "completed", "cancelled")
_CLOSED = ("completed", "cancelled")
PARTICIPANT_STATUSES = ("joined", "confirmed", "left", "removed")
RUN_STATUSES = ("unverified", "pending", "verified", "rejected")
BUNDLE_KINDS = ("listing", "craft", "hideout", "player_card", "run")
DRAFT_KINDS = ("listing", "craft", "hideout", "run")
LEADERBOARD_KINDS = ("xp", "coins", "trust", "streak")

BUNDLE_FORMAT = "poe2mt-community-bundle"
BUNDLE_VERSION = 1
BUNDLE_PREFIX = "POE2MT1:"
MAX_BUNDLE_BYTES = 8 * 1024 * 1024
MAX_HIDEOUT_BYTES = 2 * 1024 * 1024

# Reward rules. Facts known from the original service: the daily claim resets at midnight UTC and creating
# a service awards 1 MT Coin. Every other amount below is this project's own rule for the local backend
# (the original amounts are not published); a remote operator applies its own.
DAILY_COINS = 1.0
DAILY_XP = 10
STREAK_BONUS_EVERY = 7            # every 7th consecutive day ...
STREAK_BONUS_COINS = 5.0          # ... adds this many coins
LISTING_COINS = 1.0
LISTING_REWARDS_PER_DAY = 3       # coin reward for creating listings is capped per UTC day
XP_RULES = {"daily": DAILY_XP, "listing_created": 15, "listing_completed": 25, "listing_joined": 5,
            "craft_published": 20, "craft_rated": 2, "run_submitted": 15, "hideout_published": 20}
TRUST_COMPLETED = 2               # owner closes a listing as completed with at least one participant
TRUST_CANCELLED_LATE = -1         # owner cancels a listing that was already in progress with participants
TRUST_RANKS = ((50, "Veteran"), (20, "Trusted"), (5, "Known"), (0, "Newcomer"))

#: Cosmetics sold by the local Community Shop for MT Coins. These are this build's own items (the original
#: shop's catalogue is not public); ``data`` is what a Player Card page needs to draw them.
LOCAL_SHOP = (
    {"id": "gradient-ember", "name": "Ember nickname gradient", "slot": "gradient", "price": 5.0,
     "description": "Bronze to ember-red nickname.", "data": {"colors": ["#c8923c", "#d9512c"]}},
    {"id": "gradient-frost", "name": "Frost nickname gradient", "slot": "gradient", "price": 5.0,
     "description": "Ivory to ice-blue nickname.", "data": {"colors": ["#efe6d2", "#7fb7d9"]}},
    {"id": "gradient-verdant", "name": "Verdant nickname gradient", "slot": "gradient", "price": 5.0,
     "description": "Gold to moss-green nickname.", "data": {"colors": ["#d8b65a", "#5f9a58"]}},
    {"id": "banner-bronze", "name": "Bronze filigree banner", "slot": "banner", "price": 10.0,
     "description": "Bronze filigree card banner.", "data": {"style": "bronze-filigree"}},
    {"id": "banner-obsidian", "name": "Obsidian banner", "slot": "banner", "price": 10.0,
     "description": "Dark obsidian card banner.", "data": {"style": "obsidian"}},
    {"id": "title-artisan", "name": "Title: Artisan", "slot": "title", "price": 3.0,
     "description": "Shows the title Artisan under the nickname.", "data": {"text": "Artisan"}},
    {"id": "title-pathfinder", "name": "Title: Pathfinder", "slot": "title", "price": 3.0,
     "description": "Shows the title Pathfinder under the nickname.", "data": {"text": "Pathfinder"}},
)
COSMETIC_SLOTS = ("gradient", "banner", "title")

SETTINGS_NAMESPACE = "community"
SETTINGS_DEFAULTS = {"backend": "local", "remote_url": ""}
SECRET_SESSION = "community.session"
ENV_REMOTE_URL = "POE2MT_COMMUNITY_URL"


# ------------------------------------------------------------------------------------------- errors

class CommunityError(Exception):
    """Base of every error this module raises on purpose. ``str(exc)`` is fit to show to the user."""
    code = "error"


class NotConfigured(CommunityError):
    """The remote service has no base URL. Nothing was sent."""
    code = "not_configured"


class NotSignedIn(CommunityError):
    """The action needs an identity and nobody is signed in."""
    code = "not_signed_in"


class SessionExpired(NotSignedIn):
    """The session or token ran out and could not be renewed. Sign in again; local data is untouched."""
    code = "session_expired"


class PermissionDenied(CommunityError):
    """Not allowed for this identity: owner-only edit, blocked player ..."""
    code = "forbidden"


class NotFound(CommunityError):
    code = "not_found"


class ValidationError(CommunityError):
    """The submitted data is unusable. ``.fields`` maps field name to the problem."""
    code = "invalid"

    def __init__(self, message: str, fields: Mapping[str, str] | None = None):
        super().__init__(message)
        self.fields = dict(fields or {})


class Conflict(CommunityError):
    """The request is valid but cannot be applied in the current state (listing full, listing closed ...)."""
    code = "conflict"


class IntegrityError(CommunityError):
    """Content does not match its checksum (hideout download, bundle). Nothing was written."""
    code = "integrity"


class ServiceUnavailable(CommunityError):
    """The remote service could not be reached or kept refusing. Safe to retry with the same request id."""
    code = "unavailable"

    def __init__(self, message: str, *, status: int | None = None, retry_after: float | None = None,
                 request_id: str | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.request_id = request_id


class Unsupported(CommunityError):
    """This backend cannot do that (e.g. an operator-only action through the remote adapter)."""
    code = "unsupported"


# ------------------------------------------------------------------------------------------ helpers

def new_request_id() -> str:
    """A fresh idempotency key. Create one per user action and reuse it for every retry of that action."""
    return uuid.uuid4().hex


def utc_day(ts: float) -> str:
    """UTC calendar day of an epoch timestamp, ``YYYY-MM-DD`` (the daily reward resets at midnight UTC)."""
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def _next_utc_midnight(ts: float) -> float:
    day = datetime.fromtimestamp(ts, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return (day + timedelta(days=1)).timestamp()


def _day_before(day: str) -> str:
    return (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")


def xp_for_level(level: int) -> int:
    """Total XP at which ``level`` starts: 0, 100, 400, 900 ... (local rule)."""
    return 100 * max(0, int(level) - 1) ** 2


def level_for_xp(xp: int) -> int:
    return 1 + math.isqrt(max(0, int(xp)) // 100)


def trust_rank(points: int) -> str:
    for threshold, name in TRUST_RANKS:
        if points >= threshold:
            return name
    return TRUST_RANKS[-1][1]


def _cents(coins: Any) -> int:
    return int(round(float(coins) * 100))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _loads(text: Any, default: Any) -> Any:
    if text is None:
        return default
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) or default is None else default


def _num(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    return float(value)


def _safe_filename(name: str, fallback: str = "hideout") -> str:
    cleaned = re.sub(r"[^\w .()\-]+", "_", name, flags=re.UNICODE).strip(" .")
    return (cleaned or fallback)[:80]


class _Check:
    """Collects field problems, then raises one ValidationError."""

    def __init__(self, what: str, data: Any):
        if not isinstance(data, Mapping):
            raise ValidationError(f"{what}: expected an object", {"": "expected an object"})
        self.what, self.data, self.problems = what, data, {}

    def text(self, key: str, *, required: bool = False, limit: int = 200, default: str = "") -> str:
        value = self.data.get(key, default)
        if value is None:
            value = default
        if not isinstance(value, str):
            self.problems[key] = "must be text"
            return default
        value = value.strip()
        if required and not value:
            self.problems[key] = "is required"
        elif len(value) > limit:
            self.problems[key] = f"is longer than {limit} characters"
        return value

    def choice(self, key: str, options: Sequence[str], default: str) -> str:
        value = self.data.get(key, default)
        if value is None:
            value = default
        if value not in options:
            self.problems[key] = "must be one of: " + ", ".join(options)
            return default
        return value

    def number(self, key: str, *, default: float = 0.0, minimum: float = 0.0,
               maximum: float = 1e12) -> float:
        value = self.data.get(key, default)
        number = _num(default if value is None else value)
        if number is None or number < minimum or number > maximum:
            self.problems[key] = f"must be a number between {minimum:g} and {maximum:g}"
            return default
        return number

    def integer(self, key: str, *, default: int | None = None, minimum: int = 0,
                maximum: int = 10 ** 9, required: bool = False) -> int | None:
        value = self.data.get(key, default)
        if value is None and not required:
            return default
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            self.problems[key] = f"must be a whole number between {minimum} and {maximum}"
            return default
        return value

    def fail(self, key: str, problem: str) -> None:
        self.problems[key] = problem

    def done(self) -> None:
        if self.problems:
            detail = "; ".join(f"{k} {v}" for k, v in self.problems.items())
            raise ValidationError(f"{self.what}: {detail}", self.problems)


def sniff_hideout(content: bytes) -> dict[str, Any]:
    """Best-effort look at a hideout export.

    Returns ``{"format": "json" | "text" | "binary", "name": str, "hash": int | None, "doodads": int | None}``.

    GGG does not document the ``.hideout`` layout. Exports seen in the wild since late 2021 are a JSON object
    with ``version``, ``language``, ``hideout_name``, ``hideout_hash``, ``environment`` and a ``doodads``
    object (one entry per placed decoration); older exports used ``key = value`` lines such as
    ``hideout_name = "..."``. Both are only read for display: everywhere else the content stays opaque bytes
    and is never rewritten, so a format change in the game cannot corrupt a template.
    """
    result: dict[str, Any] = {"format": "binary", "name": "", "hash": None, "doodads": None}
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return result
    try:
        doc = json.loads(text)
    except ValueError:
        result["format"] = "text"
        match = re.search(r'^\s*hideout[ _]name\s*=\s*"([^"\n]*)"', text, flags=re.MULTILINE | re.IGNORECASE)
        result["name"] = match.group(1) if match else ""
        match = re.search(r'^\s*hideout[ _]hash\s*=\s*(\d+)', text, flags=re.MULTILINE | re.IGNORECASE)
        result["hash"] = int(match.group(1)) if match else None
        return result
    result["format"] = "json"
    if isinstance(doc, dict):
        for key in ("hideout_name", "name"):
            if isinstance(doc.get(key), str):
                result["name"] = doc[key]
                break
        value = doc.get("hideout_hash")
        if isinstance(value, int) and not isinstance(value, bool):
            result["hash"] = value
        if isinstance(doc.get("doodads"), (dict, list)):
            result["doodads"] = len(doc["doodads"])
    return result


# ------------------------------------------------------------------------------------------ records

class _Record:
    """Dataclass mix-in: ``to_dict()`` gives plain JSON types, ``from_dict()`` ignores unknown keys."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)                                   # type: ignore[call-overload]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]):
        if not isinstance(data, Mapping):
            raise CommunityError(f"malformed {cls.__name__}: expected an object")
        names = {f.name for f in fields(cls)}                 # type: ignore[arg-type]
        try:
            return cls(**{k: v for k, v in data.items() if k in names and v is not None})
        except TypeError as exc:
            raise CommunityError(f"malformed {cls.__name__}: {exc}") from exc


@dataclass
class Identity(_Record):
    id: str = ""
    name: str = ""
    provider: str = "local"           # "local" | "discord" | whatever the operator links
    created_at: float = 0.0


@dataclass
class Session(_Record):
    identity: Identity = field(default_factory=Identity)
    backend: str = "local"
    expires_at: float | None = None   # None: does not expire

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]):
        return cls(identity=Identity.from_dict(data.get("identity") or {}), backend=data.get("backend", "local"),
                   expires_at=_num(data.get("expires_at")))


@dataclass
class BackendStatus(_Record):
    name: str = "local"               # "local" | "remote"
    configured: bool = True
    signed_in: bool = False
    identity: Identity | None = None
    detail: str = ""                  # one line for an account page


@dataclass
class Participant(_Record):
    profile_id: str = ""
    name: str = ""
    status: str = "joined"            # joined | confirmed | left | removed
    note: str = ""
    contact: str = ""
    joined_at: float = 0.0
    updated_at: float = 0.0

    @property
    def active(self) -> bool:
        return self.status in ("joined", "confirmed")


@dataclass
class Listing(_Record):
    id: str = ""
    owner_id: str = ""
    owner_name: str = ""
    league: str = ""
    category: str = ""
    kind: str = "offer"               # offer: the owner performs the service; request: the owner wants it
    title: str = ""
    description: str = ""
    price: float = 0.0
    currency: str = ""
    contact: str = ""                 # in-game character to whisper
    capacity: int | None = None       # None: unlimited
    status: str = "open"
    participants: list[Participant] = field(default_factory=list)
    created_at: float = 0.0
    updated_at: float = 0.0
    closed_at: float | None = None
    revision: int = 1
    origin: str = "local"             # local | import | remote
    is_owner: bool = False            # relative to the signed-in identity
    my_status: str = ""               # the signed-in identity's participant status, "" if none

    @property
    def active_participants(self) -> list[Participant]:
        return [p for p in self.participants if p.active]

    @property
    def is_open(self) -> bool:
        return self.status in ("open", "in_progress")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]):
        listing = super().from_dict({k: v for k, v in data.items() if k != "participants"})
        people = data.get("participants") or []
        listing.participants = [Participant.from_dict(p) for p in people if isinstance(p, Mapping)]
        return listing


@dataclass
class ListingEvent(_Record):
    listing_id: str = ""
    at: float = 0.0
    actor_id: str = ""
    actor_name: str = ""
    action: str = ""                  # created updated joined left confirmed removed started completed cancelled imported
    detail: dict = field(default_factory=dict)
    title: str = ""                   # listing title at the time of reading


@dataclass
class Block(_Record):
    profile_id: str = ""
    name: str = ""
    reason: str = ""
    created_at: float = 0.0


@dataclass
class PlayerCard(_Record):
    profile_id: str = ""
    name: str = ""
    provider: str = "local"
    is_self: bool = False
    level: int = 1
    xp: int = 0
    xp_level_start: int = 0
    xp_next_level: int = 100
    coins: float = 0.0
    trust: int = 0
    trust_rank: str = "Newcomer"
    streak: int = 0
    best_streak: int = 0
    last_claim_day: str = ""
    can_claim: bool = False
    next_claim_at: float | None = None
    cosmetics: dict = field(default_factory=dict)    # slot -> shop item id
    owned: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    created_at: float = 0.0
    snapshot_at: float | None = None   # set on cards imported from a bundle: when the owner exported it


@dataclass
class DailyReward(_Record):
    claimed: bool = False             # False: today's reward had been claimed already
    day: str = ""
    streak: int = 0
    coins: float = 0.0
    bonus_coins: float = 0.0
    xp: int = 0
    next_claim_at: float = 0.0


@dataclass
class ShopItem(_Record):
    id: str = ""
    name: str = ""
    slot: str = ""
    price: float = 0.0
    description: str = ""
    data: dict = field(default_factory=dict)
    owned: bool = False
    equipped: bool = False


@dataclass
class LeaderboardEntry(_Record):
    rank: int = 0
    profile_id: str = ""
    name: str = ""
    value: float = 0.0
    is_self: bool = False


@dataclass
class HideoutTemplate(_Record):
    id: str = ""
    owner_id: str = ""
    owner_name: str = ""
    name: str = ""
    hideout_type: str = ""            # base hideout the template was built in, as typed by the author
    description: str = ""
    tags: list = field(default_factory=list)
    requires_mtx: list = field(default_factory=list)   # decoration packs the author says are needed
    size: int = 0
    sha256: str = ""
    downloads: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    origin: str = "local"
    is_owner: bool = False


@dataclass
class HideoutDownload(_Record):
    path: str = ""
    size: int = 0
    sha256: str = ""
    template: HideoutTemplate | None = None


@dataclass
class Craft(_Record):
    id: str = ""
    author_id: str = ""
    author_name: str = ""
    title: str = ""
    game_version: str = ""
    league: str = ""
    category: str = ""
    base_name: str = ""
    base_item: Any = None
    steps: list = field(default_factory=list)
    final_item: Any = None
    material_costs: list = field(default_factory=list)
    notes: str = ""
    parent_craft_id: str | None = None
    branched_from_step: int | None = None
    credits: list = field(default_factory=list)      # [{"id", "name", "craft_id"}] oldest ancestor first
    rating: float = 0.0
    rating_count: int = 0
    my_rating: int | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    origin: str = "local"
    is_author: bool = False


@dataclass
class SpeedrunEntry(_Record):
    id: str = ""
    runner_id: str = ""
    runner_name: str = ""
    league: str = ""
    route: str = ""
    category: str = "campaign"
    character_class: str = ""
    time_ms: int = 0
    splits: list = field(default_factory=list)       # [{"name", "time_ms"}], cumulative
    video_url: str = ""
    status: str = "unverified"
    game_version: str = ""
    run_at: float = 0.0
    submitted_at: float = 0.0
    origin: str = "local"
    rank: int = 0
    is_self: bool = False


@dataclass
class Draft(_Record):
    id: str = ""
    kind: str = ""
    payload: dict = field(default_factory=dict)
    request_id: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    attempts: int = 0
    last_error: str = ""
    last_attempt_at: float | None = None


@dataclass
class ImportResult(_Record):
    kind: str = ""
    id: str = ""
    created: bool = False
    updated: bool = False
    detail: str = ""


@dataclass
class ReadInfo(_Record):
    """How the last remote read was answered (``RemoteBackend.last_read``)."""
    stale: bool = False
    fetched_at: float = 0.0
    error: str = ""


# ------------------------------------------------------------------------------------------ bundles

def make_bundle(kind: str, payload: Mapping[str, Any], *, exported_by: Identity | None = None,
                now: float | None = None) -> dict[str, Any]:
    """Wrap ``payload`` as a shareable bundle with a checksum. Bundles are not signed: the names and ids
    inside are whatever the exporting player's installation says they are."""
    if kind not in BUNDLE_KINDS:
        raise ValidationError(f"unknown bundle kind {kind!r}")
    payload = json.loads(_dumps(payload))
    return {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION, "kind": kind,
            "exported_at": time.time() if now is None else now,
            "exported_by": {"id": exported_by.id, "name": exported_by.name} if exported_by else None,
            "payload": payload, "sha256": _sha256(_canonical(payload))}


def encode_bundle(bundle: Mapping[str, Any]) -> str:
    """One line of text for pasting into chat: ``POE2MT1:`` + URL-safe base64 of the deflated JSON."""
    return BUNDLE_PREFIX + base64.urlsafe_b64encode(zlib.compress(_canonical(bundle), 9)).decode("ascii")


def decode_bundle(source: Any) -> dict[str, Any]:
    """Accept a bundle dict, its JSON text/bytes or the ``POE2MT1:`` paste form and verify it.

    Raises ValidationError for anything that is not a bundle of a supported version and IntegrityError
    when the payload does not match its checksum.
    """
    if isinstance(source, (bytes, bytearray)):
        if len(source) > MAX_BUNDLE_BYTES:
            raise ValidationError("bundle is too large")
        try:
            source = bytes(source).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValidationError("bundle is not text") from exc
    if isinstance(source, str):
        text = source.strip()
        if len(text) > MAX_BUNDLE_BYTES * 2:
            raise ValidationError("bundle is too large")
        if text.startswith(BUNDLE_PREFIX):
            try:
                packed = base64.urlsafe_b64decode("".join(text[len(BUNDLE_PREFIX):].split()).encode("ascii"))
                inflater = zlib.decompressobj()
                raw = inflater.decompress(packed, MAX_BUNDLE_BYTES + 1)
                if len(raw) > MAX_BUNDLE_BYTES:
                    raise ValidationError("bundle is too large")
                if not inflater.eof:
                    raise ValueError("incomplete compressed stream")
                text = raw.decode("utf-8")
            except (ValueError, zlib.error) as exc:
                raise ValidationError("the pasted text is damaged or incomplete") from exc
        try:
            source = json.loads(text)
        except ValueError as exc:
            raise ValidationError("not an OpenExile bundle") from exc
    if not isinstance(source, Mapping) or source.get("format") != BUNDLE_FORMAT:
        raise ValidationError("not an OpenExile bundle")
    version = source.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValidationError("bundle has no valid version")
    if version > BUNDLE_VERSION:
        raise ValidationError(f"bundle version {version} is newer than this build understands")
    if source.get("kind") not in BUNDLE_KINDS:
        raise ValidationError(f"unknown bundle kind {source.get('kind')!r}")
    payload = source.get("payload")
    if not isinstance(payload, dict):
        raise ValidationError("bundle has no payload")
    try:
        digest = _sha256(_canonical(payload))
    except (TypeError, ValueError) as exc:
        raise ValidationError("bundle payload is not plain JSON") from exc
    if digest != source.get("sha256"):
        raise IntegrityError("bundle checksum does not match its content; ask for a fresh copy")
    return dict(source)


def join_terms(listing: Listing) -> dict[str, Any]:
    """What joining means, to show before the player confirms: who pays whom and how much.

    ``direction`` is "pay" (you pay the owner of an offer), "receive" (the owner of a request pays you) or
    "free".
    """
    if not listing.price:
        direction = "free"
    else:
        direction = "pay" if listing.kind == "offer" else "receive"
    amount = f"{listing.price:g} {listing.currency}".strip()
    text = {"free": "No payment is part of this listing.",
            "pay": f"You pay {amount} to {listing.owner_name}.",
            "receive": f"You receive {amount} from {listing.owner_name}."}[direction]
    return {"direction": direction, "price": listing.price, "currency": listing.currency,
            "counterparty": listing.owner_name, "text": text}


def contact_text(listing: Listing, message: str = "") -> str:
    """In-game whisper to copy for a listing: ``@Character message``. Empty when no contact was given."""
    target = (listing.contact or "").strip()
    if not target:
        return ""
    body = message.strip() or f'Hi, about your service "{listing.title}" on the Service Board.'
    return f"@{target} {body}"


# ------------------------------------------------------------------------------------------ backend

class ServiceBackend(abc.ABC):
    """Everything a community tool may ask of an account service.

    Conventions shared by all implementations:

    * Reads work without an identity where the data is public; writes raise ``NotSignedIn``
      (``SessionExpired`` when a session ran out).
    * ``request_id`` makes a write idempotent: the same id returns the first result instead of acting
      twice. Use ``new_request_id()`` once per user action and reuse it on retry.
    * Editing someone else's listing, craft or hideout raises ``PermissionDenied``.
    * All timestamps are epoch seconds (UTC); coin amounts are floats with two decimals.
    """

    name = "abstract"

    # ---- identity
    @abc.abstractmethod
    def status(self) -> BackendStatus: ...

    @abc.abstractmethod
    def sign_in(self, **credentials: Any) -> Session: ...

    @abc.abstractmethod
    def sign_out(self) -> None: ...

    @abc.abstractmethod
    def session(self) -> Session | None:
        """The current session, or None when signed out or expired. Never raises for those cases."""

    def identity(self) -> Identity:
        """The signed-in identity. Raises ``NotSignedIn`` / ``SessionExpired``."""
        session = self.session()
        if session is None:
            raise NotSignedIn("Sign in to use community features.")
        return session.identity

    # ---- service board
    @abc.abstractmethod
    def create_listing(self, data: Mapping[str, Any], *, request_id: str | None = None) -> Listing: ...

    @abc.abstractmethod
    def update_listing(self, listing_id: str, changes: Mapping[str, Any]) -> Listing: ...

    @abc.abstractmethod
    def get_listing(self, listing_id: str) -> Listing: ...

    @abc.abstractmethod
    def list_listings(self, *, league: str | None = None, category: str | None = None,
                      status: str | None = "active", query: str = "", mine: bool = False,
                      joined: bool = False, limit: int = 100, offset: int = 0) -> list[Listing]:
        """``status``: one of LISTING_STATUSES, "active" (open + in_progress) or None for all."""

    @abc.abstractmethod
    def join_listing(self, listing_id: str, *, note: str = "", contact: str = "",
                     request_id: str | None = None) -> Listing: ...

    @abc.abstractmethod
    def leave_listing(self, listing_id: str) -> Listing: ...

    @abc.abstractmethod
    def set_participant_status(self, listing_id: str, profile_id: str, status: str) -> Listing:
        """Owner only: ``"confirmed"`` or ``"removed"``."""

    @abc.abstractmethod
    def close_listing(self, listing_id: str, *, outcome: str = "completed") -> Listing:
        """Owner only: ``outcome`` is "completed" or "cancelled". Closing twice the same way is a no-op."""

    @abc.abstractmethod
    def listing_history(self, listing_id: str | None = None, *, limit: int = 200) -> list[ListingEvent]:
        """Newest first. Without an id: everything the signed-in identity was involved in."""

    @abc.abstractmethod
    def block(self, profile_id: str, *, name: str = "", reason: str = "") -> Block: ...

    @abc.abstractmethod
    def unblock(self, profile_id: str) -> bool: ...

    @abc.abstractmethod
    def blocked(self) -> list[Block]: ...

    # ---- player card, rewards, shop, leaderboard
    @abc.abstractmethod
    def player_card(self, profile_id: str | None = None) -> PlayerCard: ...

    @abc.abstractmethod
    def update_profile(self, *, name: str | None = None,
                       cosmetics: Mapping[str, str | None] | None = None) -> PlayerCard: ...

    @abc.abstractmethod
    def claim_daily(self) -> DailyReward:
        """Claim today's reward (UTC day). A second call the same day returns ``claimed=False``."""

    @abc.abstractmethod
    def shop_items(self) -> list[ShopItem]: ...

    @abc.abstractmethod
    def purchase(self, item_id: str, *, request_id: str | None = None) -> PlayerCard: ...

    @abc.abstractmethod
    def leaderboard(self, kind: str = "xp", *, limit: int = 50) -> list[LeaderboardEntry]: ...

    # ---- hideout templates
    @abc.abstractmethod
    def list_hideouts(self, *, query: str = "", tag: str | None = None, mine: bool = False,
                      limit: int = 100, offset: int = 0) -> list[HideoutTemplate]: ...

    @abc.abstractmethod
    def get_hideout(self, hideout_id: str) -> HideoutTemplate: ...

    @abc.abstractmethod
    def hideout_content(self, hideout_id: str) -> bytes:
        """The template file, verified against its SHA-256. Raises ``IntegrityError`` on mismatch."""

    @abc.abstractmethod
    def publish_hideout(self, data: Mapping[str, Any], *, request_id: str | None = None) -> HideoutTemplate:
        """``data``: name, content (bytes/str) or content_base64, hideout_type, description, tags,
        requires_mtx."""

    @abc.abstractmethod
    def delete_hideout(self, hideout_id: str) -> None: ...

    def download_hideout(self, hideout_id: str, dest_dir: str | os.PathLike, *, filename: str | None = None,
                         overwrite: bool = False) -> HideoutDownload:
        """Verify the template and write it to ``dest_dir`` atomically; a failed check writes nothing.

        The file is named after the template (``<name>.hideout``); an existing file gets a numbered
        sibling unless ``overwrite``.
        """
        template = self.get_hideout(hideout_id)
        content = self.hideout_content(hideout_id)
        folder = Path(dest_dir)
        folder.mkdir(parents=True, exist_ok=True)
        stem = _safe_filename(Path(filename).stem if filename else template.name)
        target = folder / f"{stem}.hideout"
        counter = 2
        while target.exists() and not overwrite:
            target = folder / f"{stem} ({counter}).hideout"
            counter += 1
        storage.atomic_write(target, content)
        return HideoutDownload(path=str(target), size=len(content), sha256=_sha256(content), template=template)

    # ---- community crafts
    @abc.abstractmethod
    def publish_craft(self, data: Mapping[str, Any], *, request_id: str | None = None) -> Craft: ...

    @abc.abstractmethod
    def update_craft(self, craft_id: str, changes: Mapping[str, Any]) -> Craft: ...

    @abc.abstractmethod
    def delete_craft(self, craft_id: str) -> None: ...

    @abc.abstractmethod
    def get_craft(self, craft_id: str) -> Craft: ...

    @abc.abstractmethod
    def search_crafts(self, query: str = "", *, base: str | None = None, category: str | None = None,
                      author: str | None = None, mine: bool = False, sort: str = "recent",
                      limit: int = 50, offset: int = 0) -> list[Craft]:
        """``sort``: "recent", "rating" or "title". ``query`` matches title, base, category, author, notes."""

    @abc.abstractmethod
    def rate_craft(self, craft_id: str, stars: int) -> Craft:
        """1-5 stars, one rating per identity (rating again replaces it). Authors cannot rate their own."""

    def branch_craft(self, craft_id: str, *, from_step: int | None = None) -> dict[str, Any]:
        """A new, unpublished craft payload that continues ``craft_id`` after ``from_step`` steps.

        The original is not touched. Edit the payload (add steps, title, notes), then publish it with
        ``publish_craft`` or ``community.publish``; the service fills in the credit chain.
        """
        craft = self.get_craft(craft_id)
        count = len(craft.steps) if from_step is None else from_step
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= len(craft.steps):
            raise ValidationError(f"from_step must be between 0 and {len(craft.steps)}",
                                  {"from_step": "out of range"})
        return {"title": f"{craft.title} (branch)", "game_version": craft.game_version, "league": craft.league,
                "category": craft.category, "base_item": json.loads(_dumps(craft.base_item)),
                "steps": json.loads(_dumps(craft.steps[:count])), "final_item": None, "material_costs": [],
                "notes": "", "parent_craft_id": craft.id, "branched_from_step": count}

    # ---- speedrun leaderboard
    @abc.abstractmethod
    def submit_run(self, data: Mapping[str, Any], *, request_id: str | None = None) -> SpeedrunEntry: ...

    @abc.abstractmethod
    def list_runs(self, *, league: str | None = None, route: str | None = None, category: str | None = None,
                  mine: bool = False, limit: int = 100) -> list[SpeedrunEntry]:
        """Fastest first, with ``rank`` filled in."""

    # ---- bundles
    def export_bundle(self, kind: str, object_id: str | None = None) -> dict[str, Any]:
        """A shareable bundle of one listing, craft, hideout, run or of your player card."""
        who = self.session().identity if self.session() else None
        if kind == "listing":
            payload = self.get_listing(_need_id(object_id)).to_dict()
            for key in ("is_owner", "my_status", "origin"):
                payload.pop(key, None)
        elif kind == "craft":
            payload = self.get_craft(_need_id(object_id)).to_dict()
            for key in ("is_author", "my_rating", "origin"):
                payload.pop(key, None)
        elif kind == "hideout":
            template = self.get_hideout(_need_id(object_id))
            payload = template.to_dict()
            for key in ("is_owner", "origin", "downloads"):
                payload.pop(key, None)
            payload["content_base64"] = base64.b64encode(self.hideout_content(template.id)).decode("ascii")
        elif kind == "run":
            runs = [r for r in self.list_runs(limit=100000) if r.id == _need_id(object_id)]
            if not runs:
                raise NotFound("That run does not exist.")
            payload = runs[0].to_dict()
            for key in ("is_self", "rank", "origin"):
                payload.pop(key, None)
        elif kind == "player_card":
            card = self.player_card(object_id)
            payload = {k: v for k, v in card.to_dict().items()
                       if k in ("profile_id", "name", "provider", "xp", "coins", "trust", "streak",
                                "best_streak", "cosmetics", "stats", "created_at")}
        else:
            raise ValidationError(f"unknown bundle kind {kind!r}")
        return make_bundle(kind, payload, exported_by=who, now=self._now())

    def export_text(self, kind: str, object_id: str | None = None) -> str:
        """``export_bundle`` in the one-line paste form."""
        return encode_bundle(self.export_bundle(kind, object_id))

    def export_file(self, kind: str, object_id: str | None, path: str | os.PathLike) -> Path:
        """``export_bundle`` written atomically as readable JSON."""
        return storage.atomic_write_json(path, self.export_bundle(kind, object_id))

    def import_bundle(self, source: Any) -> ImportResult:
        """Take in a bundle (dict, JSON text/bytes or paste text). LocalBackend only."""
        raise Unsupported(f"The {self.name} service does not import bundles; switch to the local profile.")

    def _now(self) -> float:
        return time.time()


def _need_id(object_id: str | None) -> str:
    if not object_id or not isinstance(object_id, str):
        raise ValidationError("an id is required")
    return object_id


# --------------------------------------------------------------------------------------- local store

MIGRATIONS = [
    storage.Migration(1, """
        CREATE TABLE IF NOT EXISTS community_profiles(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL DEFAULT 'local',
            is_local INTEGER NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0, coins INTEGER NOT NULL DEFAULT 0,
            trust INTEGER NOT NULL DEFAULT 0, streak INTEGER NOT NULL DEFAULT 0,
            best_streak INTEGER NOT NULL DEFAULT 0, last_claim_day TEXT NOT NULL DEFAULT '',
            cosmetics TEXT NOT NULL DEFAULT '{}', stats TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL, updated_at REAL NOT NULL, snapshot_at REAL);
        CREATE TABLE IF NOT EXISTS community_listings(
            id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, owner_name TEXT NOT NULL, league TEXT NOT NULL,
            category TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
            price REAL NOT NULL, currency TEXT NOT NULL, contact TEXT NOT NULL, capacity INTEGER,
            status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, closed_at REAL,
            revision INTEGER NOT NULL DEFAULT 1, origin TEXT NOT NULL DEFAULT 'local');
        CREATE INDEX IF NOT EXISTS community_listings_status ON community_listings(status, updated_at);
        CREATE TABLE IF NOT EXISTS community_participants(
            listing_id TEXT NOT NULL, profile_id TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '', contact TEXT NOT NULL DEFAULT '', joined_at REAL NOT NULL,
            updated_at REAL NOT NULL, PRIMARY KEY(listing_id, profile_id));
        CREATE TABLE IF NOT EXISTS community_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, listing_id TEXT NOT NULL, at REAL NOT NULL,
            actor_id TEXT NOT NULL, actor_name TEXT NOT NULL, action TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '{}');
        CREATE INDEX IF NOT EXISTS community_events_listing ON community_events(listing_id, id);
        CREATE TABLE IF NOT EXISTS community_blocks(
            profile_id TEXT PRIMARY KEY, name TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS community_ledger(
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id TEXT NOT NULL, at REAL NOT NULL, day TEXT NOT NULL,
            kind TEXT NOT NULL, coins INTEGER NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0,
            trust INTEGER NOT NULL DEFAULT 0, ref TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS community_ledger_profile ON community_ledger(profile_id, kind, day);
        CREATE TABLE IF NOT EXISTS community_purchases(
            profile_id TEXT NOT NULL, item_id TEXT NOT NULL, price INTEGER NOT NULL, at REAL NOT NULL,
            PRIMARY KEY(profile_id, item_id));
        CREATE TABLE IF NOT EXISTS community_hideouts(
            id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, owner_name TEXT NOT NULL, name TEXT NOT NULL,
            hideout_type TEXT NOT NULL, description TEXT NOT NULL, tags TEXT NOT NULL, requires_mtx TEXT NOT NULL,
            size INTEGER NOT NULL, sha256 TEXT NOT NULL, content BLOB NOT NULL, downloads INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, origin TEXT NOT NULL DEFAULT 'local');
        CREATE TABLE IF NOT EXISTS community_crafts(
            id TEXT PRIMARY KEY, author_id TEXT NOT NULL, author_name TEXT NOT NULL, title TEXT NOT NULL,
            game_version TEXT NOT NULL, league TEXT NOT NULL, category TEXT NOT NULL, base_name TEXT NOT NULL,
            data TEXT NOT NULL, notes TEXT NOT NULL, parent_craft_id TEXT, branched_from_step INTEGER,
            credits TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, updated_at REAL NOT NULL,
            removed_at REAL, origin TEXT NOT NULL DEFAULT 'local');
        CREATE INDEX IF NOT EXISTS community_crafts_base ON community_crafts(base_name);
        CREATE TABLE IF NOT EXISTS community_ratings(
            craft_id TEXT NOT NULL, profile_id TEXT NOT NULL, stars INTEGER NOT NULL, at REAL NOT NULL,
            PRIMARY KEY(craft_id, profile_id));
        CREATE TABLE IF NOT EXISTS community_runs(
            id TEXT PRIMARY KEY, runner_id TEXT NOT NULL, runner_name TEXT NOT NULL, league TEXT NOT NULL,
            route TEXT NOT NULL, category TEXT NOT NULL, character_class TEXT NOT NULL, time_ms INTEGER NOT NULL,
            splits TEXT NOT NULL, video_url TEXT NOT NULL, status TEXT NOT NULL, game_version TEXT NOT NULL,
            run_at REAL NOT NULL, submitted_at REAL NOT NULL, origin TEXT NOT NULL DEFAULT 'local');
        CREATE INDEX IF NOT EXISTS community_runs_board ON community_runs(league, route, category, time_ms);
        CREATE TABLE IF NOT EXISTS community_requests(
            request_id TEXT PRIMARY KEY, op TEXT NOT NULL, profile_id TEXT NOT NULL, result TEXT NOT NULL,
            at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS community_drafts(
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, request_id TEXT NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '', last_attempt_at REAL);
    """, "community tables"),
    # The supporter-tier system (vouchers, trials, tier grants) was removed: every feature is open to all.
    storage.Migration(2, """
        DROP TABLE IF EXISTS community_vouchers;
        DROP TABLE IF EXISTS community_redemptions;
        DROP TABLE IF EXISTS community_grants;
    """, "drop tier/voucher tables", irreversible=True),
]
COMPONENT = "community"


def ensure_schema(db: sqlite3.Connection) -> None:
    """Run this module's migrations. Raises ``storage.MigrationError`` / ``SchemaTooNewError``."""
    storage.migrate(db, COMPONENT, MIGRATIONS)


class _Store:
    """SQLite plumbing shared by LocalBackend and Drafts: dict rows and re-entrant transactions."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self._lock = threading.RLock()
        self._depth = 0

    @contextmanager
    def tx(self) -> Iterator[None]:
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            self._depth = 1
            try:
                with storage.transaction(self.db):
                    yield
            finally:
                self._depth = 0

    def rows(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cursor = self.db.execute(sql, tuple(args))
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, tuple(row))) for row in cursor.fetchall()]

    def row(self, sql: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        found = self.rows(sql, args)
        return found[0] if found else None

    def run(self, sql: str, args: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self.db.execute(sql, tuple(args))


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class LocalBackend(ServiceBackend):
    """Offline implementation over the shared SQLite database.

    ``db``            the shared connection (``ctx.db``); tables are prefixed ``community_``.
    ``clock``         epoch-seconds callable (tests inject one).
    ``id_factory``    returns new ids (default uuid4 hex).
    ``session_ttl``   seconds a sign-in lasts; None (default) never expires.
    """

    name = "local"

    def __init__(self, db: sqlite3.Connection, *, clock: Callable[[], float] = time.time,
                 id_factory: Callable[[], str] | None = None, session_ttl: float | None = None):
        ensure_schema(db)
        self._s = _Store(db)
        self._clock = clock
        self._new_id = id_factory or (lambda: uuid.uuid4().hex)
        self._session_ttl = session_ttl
        self._kv = storage.KV(db, COMPONENT)

    def _now(self) -> float:
        return float(self._clock())

    # ------------------------------------------------------------------------------- identity
    def _local_profile(self) -> dict[str, Any] | None:
        return self._s.row("SELECT * FROM community_profiles WHERE is_local=1 LIMIT 1")

    def status(self) -> BackendStatus:
        session = self.session()
        profile = self._local_profile()
        if session:
            detail = f"Local profile {session.identity.name}. Data stays on this computer."
        elif profile and self._kv.get("signed_in") and self._session_expired():
            detail = "The local session expired. Sign in again."
        elif profile:
            detail = f"Signed out (local profile {profile['name']} is kept)."
        else:
            detail = "No local profile yet. Choose a name to create one."
        return BackendStatus("local", True, session is not None, session.identity if session else None, detail)

    def sign_in(self, *, name: str | None = None, **_ignored: Any) -> Session:
        """Create the local profile on first use, or sign back in (``name`` then renames it if given)."""
        now = self._now()
        with self._s.tx():
            profile = self._local_profile()
            if profile is None:
                clean = (name or "").strip()
                if not clean:
                    raise ValidationError("Choose a name for your local profile.", {"name": "is required"})
                if len(clean) > 40:
                    raise ValidationError("The name is longer than 40 characters.", {"name": "too long"})
                self._s.run("INSERT INTO community_profiles(id, name, provider, is_local, created_at, updated_at)"
                            " VALUES(?,?,?,1,?,?)", (self._new_id(), clean, "local", now, now))
            elif name and name.strip() and name.strip() != profile["name"]:
                self._rename(profile["id"], name.strip(), now)
            self._kv.set_many({"signed_in": True, "signed_in_at": now})
        session = self.session()
        assert session is not None
        return session

    def sign_out(self) -> None:
        self._kv.set("signed_in", False)

    def _session_expired(self) -> bool:
        if self._session_ttl is None:
            return False
        started = _num(self._kv.get("signed_in_at"), 0.0) or 0.0
        return started + self._session_ttl <= self._now()

    def session(self) -> Session | None:
        if not self._kv.get("signed_in"):
            return None
        profile = self._local_profile()
        if profile is None or self._session_expired():
            return None
        expires = None
        if self._session_ttl is not None:
            expires = (_num(self._kv.get("signed_in_at"), 0.0) or 0.0) + self._session_ttl
        return Session(Identity(profile["id"], profile["name"], profile["provider"], profile["created_at"]),
                       "local", expires)

    def identity(self) -> Identity:
        session = self.session()
        if session is not None:
            return session.identity
        if self._kv.get("signed_in") and self._local_profile() is not None and self._session_expired():
            raise SessionExpired("Your session expired. Sign in again to continue; nothing was lost.")
        raise NotSignedIn("Sign in to use community features.")

    def _me(self) -> Identity | None:
        session = self.session()
        return session.identity if session else None

    def _rename(self, profile_id: str, name: str, now: float) -> None:
        if len(name) > 40:
            raise ValidationError("The name is longer than 40 characters.", {"name": "too long"})
        self._s.run("UPDATE community_profiles SET name=?, updated_at=? WHERE id=?", (name, now, profile_id))
        self._s.run("UPDATE community_listings SET owner_name=? WHERE owner_id=?", (name, profile_id))
        self._s.run("UPDATE community_participants SET name=? WHERE profile_id=?", (name, profile_id))
        self._s.run("UPDATE community_crafts SET author_name=? WHERE author_id=?", (name, profile_id))
        self._s.run("UPDATE community_hideouts SET owner_name=? WHERE owner_id=?", (name, profile_id))
        self._s.run("UPDATE community_runs SET runner_name=? WHERE runner_id=?", (name, profile_id))

    # ---------------------------------------------------------------------------- idempotency
    def _replay(self, request_id: str | None, op: str, me: Identity) -> dict[str, Any] | None:
        if not request_id:
            return None
        if not isinstance(request_id, str) or len(request_id) > 128:
            raise ValidationError("request_id must be a string of at most 128 characters")
        found = self._s.row("SELECT op, profile_id, result FROM community_requests WHERE request_id=?",
                            (request_id,))
        if found is None:
            return None
        if found["op"] != op or found["profile_id"] != me.id:
            raise Conflict("This request id was already used for a different action.")
        return _loads(found["result"], {})

    def _remember(self, request_id: str | None, op: str, me: Identity, result: Mapping[str, Any]) -> None:
        if request_id:
            self._s.run("INSERT INTO community_requests(request_id, op, profile_id, result, at) VALUES(?,?,?,?,?)",
                        (request_id, op, me.id, _dumps(result), self._now()))

    # --------------------------------------------------------------------------------- ledger
    def _award(self, profile_id: str, kind: str, *, coins: float = 0.0, xp: int = 0, trust: int = 0,
               ref: str = "") -> None:
        now = self._now()
        cents = _cents(coins)
        self._s.run("INSERT INTO community_ledger(profile_id, at, day, kind, coins, xp, trust, ref)"
                    " VALUES(?,?,?,?,?,?,?,?)", (profile_id, now, utc_day(now), kind, cents, xp, trust, ref))
        self._s.run("UPDATE community_profiles SET coins=coins+?, xp=xp+?, trust=MAX(0, trust+?), updated_at=?"
                    " WHERE id=?", (cents, xp, trust, now, profile_id))

    def ledger(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Newest first: ``{"at", "day", "kind", "coins", "xp", "trust", "ref"}`` of the local profile."""
        me = self.identity()
        found = self._s.rows("SELECT at, day, kind, coins, xp, trust, ref FROM community_ledger WHERE profile_id=?"
                             " ORDER BY id DESC LIMIT ?", (me.id, max(1, int(limit))))
        for entry in found:
            entry["coins"] = entry["coins"] / 100
        return found

    # ---------------------------------------------------------------------------- service board
    def _blocked_ids(self) -> set[str]:
        return {r["profile_id"] for r in self._s.rows("SELECT profile_id FROM community_blocks")}

    def _listing(self, found: dict[str, Any], me: Identity | None) -> Listing:
        people = [Participant.from_dict(p) for p in self._s.rows(
            "SELECT profile_id, name, status, note, contact, joined_at, updated_at FROM community_participants"
            " WHERE listing_id=? ORDER BY joined_at, profile_id", (found["id"],))]
        listing = Listing.from_dict(found)
        listing.participants = people
        listing.is_owner = bool(me and me.id == listing.owner_id)
        listing.my_status = next((p.status for p in people if me and p.profile_id == me.id), "")
        return listing

    def _listing_row(self, listing_id: str) -> dict[str, Any]:
        found = self._s.row("SELECT * FROM community_listings WHERE id=?", (listing_id,))
        if found is None:
            raise NotFound("That listing does not exist (any more).")
        return found

    def _event(self, listing_id: str, actor: Identity, action: str, detail: Mapping[str, Any] | None = None) -> None:
        self._s.run("INSERT INTO community_events(listing_id, at, actor_id, actor_name, action, detail)"
                    " VALUES(?,?,?,?,?,?)", (listing_id, self._now(), actor.id, actor.name, action,
                                             _dumps(dict(detail or {}))))

    @staticmethod
    def _listing_fields(data: Mapping[str, Any], base: Mapping[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(base or {})
        merged.update({k: v for k, v in data.items()})
        check = _Check("Listing", merged)
        out = {
            "title": check.text("title", required=True, limit=120),
            "category": check.text("category", required=True, limit=60),
            "league": check.text("league", required=True, limit=80),
            "kind": check.choice("kind", LISTING_KINDS, "offer"),
            "description": check.text("description", limit=4000),
            "price": check.number("price"),
            "currency": check.text("currency", limit=40),
            "contact": check.text("contact", limit=80),
            "capacity": check.integer("capacity", default=None, minimum=1, maximum=1000),
        }
        if out["price"] and not out["currency"]:
            check.fail("currency", "is required when a price is set")
        check.done()
        return out

    def create_listing(self, data: Mapping[str, Any], *, request_id: str | None = None) -> Listing:
        me = self.identity()
        with self._s.tx():
            replay = self._replay(request_id, "create_listing", me)
            if replay is not None:
                return self.get_listing(replay["id"])
            values = self._listing_fields(data)
            now = self._now()
            listing_id = self._new_id()
            self._s.run(
                "INSERT INTO community_listings(id, owner_id, owner_name, league, category, kind, title, description,"
                " price, currency, contact, capacity, status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (listing_id, me.id, me.name, values["league"], values["category"], values["kind"], values["title"],
                 values["description"], values["price"], values["currency"], values["contact"], values["capacity"],
                 "open", now, now))
            self._event(listing_id, me, "created", {"title": values["title"]})
            rewarded = self._s.row("SELECT COUNT(*) AS n FROM community_ledger WHERE profile_id=? AND"
                                   " kind='listing_created' AND day=? AND coins>0", (me.id, utc_day(now)))
            coins = LISTING_COINS if (rewarded or {"n": 0})["n"] < LISTING_REWARDS_PER_DAY else 0.0
            self._award(me.id, "listing_created", coins=coins, xp=XP_RULES["listing_created"], ref=listing_id)
            self._remember(request_id, "create_listing", me, {"id": listing_id})
            return self.get_listing(listing_id)

    def update_listing(self, listing_id: str, changes: Mapping[str, Any]) -> Listing:
        me = self.identity()
        if not isinstance(changes, Mapping):
            raise ValidationError("Listing: expected an object")
        with self._s.tx():
            found = self._listing_row(listing_id)
            if found["owner_id"] != me.id:
                raise PermissionDenied("Only the owner can edit this listing.")
            if found["status"] in _CLOSED:
                raise Conflict("This listing is closed and can no longer be edited.")
            unknown = set(changes) - {"title", "category", "league", "kind", "description", "price", "currency",
                                      "contact", "capacity", "status"}
            if unknown:
                raise ValidationError("Listing: unknown field " + ", ".join(sorted(unknown)),
                                      {k: "cannot be changed" for k in unknown})
            status = changes.get("status", found["status"])
            if status not in ("open", "in_progress"):
                raise ValidationError("Use close_listing to complete or cancel a listing.",
                                      {"status": "must be open or in_progress"})
            values = self._listing_fields({k: v for k, v in changes.items() if k != "status"}, found)
            active = self._s.row("SELECT COUNT(*) AS n FROM community_participants WHERE listing_id=? AND"
                                 " status IN ('joined','confirmed')", (listing_id,))["n"]
            if values["capacity"] is not None and values["capacity"] < active:
                raise Conflict(f"{active} players already joined; the capacity cannot be lower than that.")
            self._s.run(
                "UPDATE community_listings SET title=?, category=?, league=?, kind=?, description=?, price=?,"
                " currency=?, contact=?, capacity=?, status=?, updated_at=?, revision=revision+1 WHERE id=?",
                (values["title"], values["category"], values["league"], values["kind"], values["description"],
                 values["price"], values["currency"], values["contact"], values["capacity"], status,
                 self._now(), listing_id))
            if status != found["status"]:
                self._event(listing_id, me, "started" if status == "in_progress" else "reopened")
            changed = sorted(k for k in values if values[k] != found[k])
            if changed:
                self._event(listing_id, me, "updated", {"fields": changed})
            return self.get_listing(listing_id)

    def get_listing(self, listing_id: str) -> Listing:
        return self._listing(self._listing_row(listing_id), self._me())

    def list_listings(self, *, league: str | None = None, category: str | None = None,
                      status: str | None = "active", query: str = "", mine: bool = False,
                      joined: bool = False, limit: int = 100, offset: int = 0) -> list[Listing]:
        me = self._me()
        if (mine or joined) and me is None:
            self.identity()
        where, args = ["1=1"], []
        if league:
            where.append("l.league=?")
            args.append(league)
        if category:
            where.append("l.category=?")
            args.append(category)
        if status == "active":
            where.append("l.status IN ('open','in_progress')")
        elif status is not None:
            if status not in LISTING_STATUSES:
                raise ValidationError(f"unknown listing status {status!r}")
            where.append("l.status=?")
            args.append(status)
        for term in query.split():
            where.append("(l.title LIKE ? ESCAPE '\\' OR l.description LIKE ? ESCAPE '\\'"
                         " OR l.owner_name LIKE ? ESCAPE '\\' OR l.category LIKE ? ESCAPE '\\')")
            args.extend([_like(term)] * 4)
        if mine and me:
            where.append("l.owner_id=?")
            args.append(me.id)
        if joined and me:
            where.append("EXISTS(SELECT 1 FROM community_participants p WHERE p.listing_id=l.id AND"
                         " p.profile_id=? AND p.status IN ('joined','confirmed'))")
            args.append(me.id)
        where.append("l.owner_id NOT IN (SELECT profile_id FROM community_blocks)")
        found = self._s.rows(f"SELECT l.* FROM community_listings l WHERE {' AND '.join(where)}"
                             " ORDER BY l.updated_at DESC, l.id LIMIT ? OFFSET ?",
                             (*args, max(1, int(limit)), max(0, int(offset))))
        return [self._listing(r, me) for r in found]

    def join_listing(self, listing_id: str, *, note: str = "", contact: str = "",
                     request_id: str | None = None) -> Listing:
        me = self.identity()
        if len(note) > 500 or len(contact) > 80:
            raise ValidationError("The note or contact is too long.", {"note": "max 500", "contact": "max 80"})
        with self._s.tx():
            replay = self._replay(request_id, "join_listing", me)
            if replay is not None:
                return self.get_listing(replay["id"])
            found = self._listing_row(listing_id)
            if found["owner_id"] == me.id:
                raise ValidationError("You cannot join your own listing.")
            if found["owner_id"] in self._blocked_ids():
                raise PermissionDenied("You blocked this player. Unblock them to join their listings.")
            mine = self._s.row("SELECT status FROM community_participants WHERE listing_id=? AND profile_id=?",
                               (listing_id, me.id))
            if mine and mine["status"] in ("joined", "confirmed"):       # duplicate join: nothing changes
                self._remember(request_id, "join_listing", me, {"id": listing_id})
                return self.get_listing(listing_id)
            if mine and mine["status"] == "removed":
                raise PermissionDenied("The owner removed you from this listing.")
            if found["status"] != "open":
                raise Conflict("This listing is not open for new participants.")
            self._check_capacity(found)
            now = self._now()
            self._s.run(
                "INSERT INTO community_participants(listing_id, profile_id, name, status, note, contact, joined_at,"
                " updated_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(listing_id, profile_id) DO UPDATE SET"
                " status='joined', note=excluded.note, contact=excluded.contact, name=excluded.name,"
                " updated_at=excluded.updated_at", (listing_id, me.id, me.name, "joined", note.strip(),
                                                    contact.strip(), now, now))
            self._event(listing_id, me, "joined")
            if mine is None:
                self._award(me.id, "listing_joined", xp=XP_RULES["listing_joined"], ref=listing_id)
            self._remember(request_id, "join_listing", me, {"id": listing_id})
            return self.get_listing(listing_id)

    def _check_capacity(self, found: Mapping[str, Any]) -> None:
        if found["capacity"] is None:
            return
        active = self._s.row("SELECT COUNT(*) AS n FROM community_participants WHERE listing_id=? AND"
                             " status IN ('joined','confirmed')", (found["id"],))["n"]
        if active >= found["capacity"]:
            raise Conflict("This listing is full.")

    def leave_listing(self, listing_id: str) -> Listing:
        me = self.identity()
        with self._s.tx():
            self._listing_row(listing_id)
            mine = self._s.row("SELECT status FROM community_participants WHERE listing_id=? AND profile_id=?",
                               (listing_id, me.id))
            if mine is None:
                raise NotFound("You have not joined this listing.")
            if mine["status"] in ("joined", "confirmed"):
                self._s.run("UPDATE community_participants SET status='left', updated_at=? WHERE listing_id=?"
                            " AND profile_id=?", (self._now(), listing_id, me.id))
                self._event(listing_id, me, "left")
            return self.get_listing(listing_id)

    def set_participant_status(self, listing_id: str, profile_id: str, status: str) -> Listing:
        me = self.identity()
        if status not in ("confirmed", "removed"):
            raise ValidationError("status must be 'confirmed' or 'removed'", {"status": "invalid"})
        with self._s.tx():
            found = self._listing_row(listing_id)
            if found["owner_id"] != me.id:
                raise PermissionDenied("Only the owner can manage participants.")
            if found["status"] in _CLOSED:
                raise Conflict("This listing is closed.")
            person = self._s.row("SELECT status, name FROM community_participants WHERE listing_id=? AND"
                                 " profile_id=?", (listing_id, profile_id))
            if person is None:
                raise NotFound("That player has not joined this listing.")
            if status == "confirmed" and person["status"] not in ("joined", "confirmed"):
                raise Conflict("That player is no longer part of this listing.")
            if person["status"] != status:
                now = self._now()
                self._s.run("UPDATE community_participants SET status=?, updated_at=? WHERE listing_id=? AND"
                            " profile_id=?", (status, now, listing_id, profile_id))
                self._s.run("UPDATE community_listings SET updated_at=?, revision=revision+1 WHERE id=?",
                            (now, listing_id))
                self._event(listing_id, me, status, {"profile_id": profile_id, "name": person["name"]})
            return self.get_listing(listing_id)

    def close_listing(self, listing_id: str, *, outcome: str = "completed") -> Listing:
        me = self.identity()
        if outcome not in _CLOSED:
            raise ValidationError("outcome must be 'completed' or 'cancelled'", {"outcome": "invalid"})
        with self._s.tx():
            found = self._listing_row(listing_id)
            if found["owner_id"] != me.id:
                raise PermissionDenied("Only the owner can close this listing.")
            if found["status"] == outcome:
                return self.get_listing(listing_id)
            if found["status"] in _CLOSED:
                raise Conflict(f"This listing was already {found['status']}.")
            now = self._now()
            active = self._s.row("SELECT COUNT(*) AS n FROM community_participants WHERE listing_id=? AND"
                                 " status IN ('joined','confirmed')", (listing_id,))["n"]
            self._s.run("UPDATE community_listings SET status=?, closed_at=?, updated_at=?, revision=revision+1"
                        " WHERE id=?", (outcome, now, now, listing_id))
            self._event(listing_id, me, outcome, {"participants": active})
            if outcome == "completed" and active:
                self._award(me.id, "listing_completed", xp=XP_RULES["listing_completed"], trust=TRUST_COMPLETED,
                            ref=listing_id)
            elif outcome == "cancelled" and active and found["status"] == "in_progress":
                self._award(me.id, "listing_cancelled", trust=TRUST_CANCELLED_LATE, ref=listing_id)
            return self.get_listing(listing_id)

    def listing_history(self, listing_id: str | None = None, *, limit: int = 200) -> list[ListingEvent]:
        if listing_id is not None:
            self._listing_row(listing_id)
            where, args = "e.listing_id=?", [listing_id]
        else:
            me = self.identity()
            where = ("(e.actor_id=? OR l.owner_id=? OR EXISTS(SELECT 1 FROM community_participants p"
                     " WHERE p.listing_id=e.listing_id AND p.profile_id=?))")
            args = [me.id, me.id, me.id]
        found = self._s.rows(
            "SELECT e.listing_id, e.at, e.actor_id, e.actor_name, e.action, e.detail, COALESCE(l.title, '') AS title"
            f" FROM community_events e LEFT JOIN community_listings l ON l.id=e.listing_id WHERE {where}"
            " ORDER BY e.id DESC LIMIT ?", (*args, max(1, int(limit))))
        for entry in found:
            entry["detail"] = _loads(entry["detail"], {})
        return [ListingEvent.from_dict(r) for r in found]

    def block(self, profile_id: str, *, name: str = "", reason: str = "") -> Block:
        """Hide a player's listings, refuse joining theirs and drop them from your open listings."""
        me = self.identity()
        if not isinstance(profile_id, str) or not profile_id:
            raise ValidationError("a profile id is required", {"profile_id": "is required"})
        if profile_id == me.id:
            raise ValidationError("You cannot block yourself.")
        with self._s.tx():
            now = self._now()
            if not name:
                known = self._s.row(
                    "SELECT name FROM community_profiles WHERE id=? UNION ALL SELECT owner_name FROM community_listings"
                    " WHERE owner_id=? UNION ALL SELECT name FROM community_participants WHERE profile_id=? LIMIT 1",
                    (profile_id, profile_id, profile_id))
                name = known["name"] if known else ""
            self._s.run("INSERT INTO community_blocks(profile_id, name, reason, created_at) VALUES(?,?,?,?)"
                        " ON CONFLICT(profile_id) DO UPDATE SET reason=excluded.reason,"
                        " name=CASE WHEN excluded.name='' THEN name ELSE excluded.name END",
                        (profile_id, name, reason.strip()[:500], now))
            mine = self._s.rows(
                "SELECT p.listing_id FROM community_participants p JOIN community_listings l ON l.id=p.listing_id"
                " WHERE p.profile_id=? AND l.owner_id=? AND l.status IN ('open','in_progress')"
                " AND p.status IN ('joined','confirmed')", (profile_id, me.id))
            for entry in mine:
                self._s.run("UPDATE community_participants SET status='removed', updated_at=? WHERE listing_id=?"
                            " AND profile_id=?", (now, entry["listing_id"], profile_id))
                self._event(entry["listing_id"], me, "removed", {"profile_id": profile_id, "reason": "blocked"})
        return Block.from_dict(self._s.row("SELECT * FROM community_blocks WHERE profile_id=?", (profile_id,)) or {})

    def unblock(self, profile_id: str) -> bool:
        self.identity()
        with self._s.tx():
            return self._s.run("DELETE FROM community_blocks WHERE profile_id=?", (profile_id,)).rowcount > 0

    def blocked(self) -> list[Block]:
        return [Block.from_dict(r) for r in self._s.rows("SELECT * FROM community_blocks ORDER BY created_at")]

    # ------------------------------------------------------ player card, rewards, shop, leaderboard
    def _card(self, profile: Mapping[str, Any], me: Identity | None) -> PlayerCard:
        now = self._now()
        is_self = bool(profile["is_local"])
        level = level_for_xp(profile["xp"])
        today = utc_day(now)
        streak = profile["streak"]
        if is_self and profile["last_claim_day"] not in (today, _day_before(today)):
            streak = 0                                   # a missed day breaks the streak
        stats = _loads(profile["stats"], {})
        owned: list[str] = []
        if is_self:
            owned = [r["item_id"] for r in self._s.rows(
                "SELECT item_id FROM community_purchases WHERE profile_id=? ORDER BY at, item_id", (profile["id"],))]
            count = lambda sql: self._s.row(sql, (profile["id"],))["n"]          # noqa: E731
            stats = {
                "listings_created": count("SELECT COUNT(*) AS n FROM community_listings WHERE owner_id=?"),
                "listings_completed": count("SELECT COUNT(*) AS n FROM community_listings WHERE owner_id=?"
                                            " AND status='completed'"),
                "listings_joined": count("SELECT COUNT(*) AS n FROM community_participants WHERE profile_id=?"),
                "crafts_published": count("SELECT COUNT(*) AS n FROM community_crafts WHERE author_id=?"
                                          " AND removed_at IS NULL"),
                "hideouts_published": count("SELECT COUNT(*) AS n FROM community_hideouts WHERE owner_id=?"),
                "runs_submitted": count("SELECT COUNT(*) AS n FROM community_runs WHERE runner_id=?"),
            }
        return PlayerCard(
            profile_id=profile["id"], name=profile["name"], provider=profile["provider"], is_self=is_self,
            level=level, xp=profile["xp"], xp_level_start=xp_for_level(level), xp_next_level=xp_for_level(level + 1),
            coins=profile["coins"] / 100, trust=profile["trust"], trust_rank=trust_rank(profile["trust"]),
            streak=streak, best_streak=profile["best_streak"], last_claim_day=profile["last_claim_day"],
            can_claim=is_self and me is not None and profile["last_claim_day"] != today,
            next_claim_at=_next_utc_midnight(now) if is_self else None,
            cosmetics=_loads(profile["cosmetics"], {}), owned=owned, stats=stats,
            created_at=profile["created_at"], snapshot_at=profile["snapshot_at"])

    def player_card(self, profile_id: str | None = None) -> PlayerCard:
        me = self._me()
        if profile_id is None:
            profile_id = self.identity().id
        profile = self._s.row("SELECT * FROM community_profiles WHERE id=?", (profile_id,))
        if profile is None:
            raise NotFound("That player's card is not known here. Ask them to share it.")
        return self._card(profile, me)

    def update_profile(self, *, name: str | None = None,
                       cosmetics: Mapping[str, str | None] | None = None) -> PlayerCard:
        me = self.identity()
        with self._s.tx():
            now = self._now()
            if name is not None:
                clean = name.strip()
                if not clean:
                    raise ValidationError("The name cannot be empty.", {"name": "is required"})
                self._rename(me.id, clean, now)
            if cosmetics is not None:
                profile = self._s.row("SELECT cosmetics FROM community_profiles WHERE id=?", (me.id,))
                current = _loads(profile["cosmetics"], {})
                owned = {r["item_id"] for r in self._s.rows(
                    "SELECT item_id FROM community_purchases WHERE profile_id=?", (me.id,))}
                items = {item["id"]: item for item in LOCAL_SHOP}
                for slot, item_id in cosmetics.items():
                    if slot not in COSMETIC_SLOTS:
                        raise ValidationError(f"unknown cosmetic slot {slot!r}", {slot: "unknown slot"})
                    if item_id is None:
                        current.pop(slot, None)
                        continue
                    if item_id not in items or items[item_id]["slot"] != slot:
                        raise ValidationError(f"{item_id!r} is not a {slot} item", {slot: "wrong item"})
                    if item_id not in owned:
                        raise PermissionDenied("Buy this item in the Community Shop first.")
                    current[slot] = item_id
                self._s.run("UPDATE community_profiles SET cosmetics=?, updated_at=? WHERE id=?",
                            (_dumps(current), now, me.id))
        return self.player_card()

    def claim_daily(self) -> DailyReward:
        me = self.identity()
        with self._s.tx():
            now = self._now()
            today = utc_day(now)
            profile = self._s.row("SELECT streak, best_streak, last_claim_day FROM community_profiles WHERE id=?",
                                  (me.id,))
            if profile["last_claim_day"] == today:
                return DailyReward(False, today, profile["streak"], 0.0, 0.0, 0, _next_utc_midnight(now))
            streak = profile["streak"] + 1 if profile["last_claim_day"] == _day_before(today) else 1
            bonus = STREAK_BONUS_COINS if streak % STREAK_BONUS_EVERY == 0 else 0.0
            self._s.run("UPDATE community_profiles SET streak=?, best_streak=MAX(best_streak, ?), last_claim_day=?"
                        " WHERE id=?", (streak, streak, today, me.id))
            self._award(me.id, "daily", coins=DAILY_COINS + bonus, xp=DAILY_XP, ref=today)
            return DailyReward(True, today, streak, DAILY_COINS + bonus, bonus, DAILY_XP, _next_utc_midnight(now))

    def shop_items(self) -> list[ShopItem]:
        me = self._me()
        owned: set[str] = set()
        equipped: dict[str, str] = {}
        if me:
            owned = {r["item_id"] for r in self._s.rows(
                "SELECT item_id FROM community_purchases WHERE profile_id=?", (me.id,))}
            profile = self._s.row("SELECT cosmetics FROM community_profiles WHERE id=?", (me.id,))
            equipped = _loads(profile["cosmetics"], {}) if profile else {}
        return [ShopItem(item["id"], item["name"], item["slot"], item["price"], item["description"],
                         dict(item["data"]), item["id"] in owned, equipped.get(item["slot"]) == item["id"])
                for item in LOCAL_SHOP]

    def purchase(self, item_id: str, *, request_id: str | None = None) -> PlayerCard:
        me = self.identity()
        item = next((i for i in LOCAL_SHOP if i["id"] == item_id), None)
        if item is None:
            raise NotFound("That shop item does not exist.")
        with self._s.tx():
            replay = self._replay(request_id, "purchase", me)
            already = self._s.row("SELECT 1 AS x FROM community_purchases WHERE profile_id=? AND item_id=?",
                                  (me.id, item_id))
            if replay is None and not already:               # buying an owned item again costs nothing
                price = _cents(item["price"])
                balance = self._s.row("SELECT coins FROM community_profiles WHERE id=?", (me.id,))["coins"]
                if balance < price:
                    raise Conflict(f"Not enough MT Coins: {item['name']} costs {item['price']:g}, "
                                   f"you have {balance / 100:g}.")
                self._award(me.id, "purchase", coins=-item["price"], ref=item_id)
                self._s.run("INSERT INTO community_purchases(profile_id, item_id, price, at) VALUES(?,?,?,?)",
                            (me.id, item_id, price, self._now()))
                self._remember(request_id, "purchase", me, {"id": item_id})
        return self.player_card()

    def leaderboard(self, kind: str = "xp", *, limit: int = 50) -> list[LeaderboardEntry]:
        """Local ranking: your profile plus every player card you imported (blocked players left out)."""
        if kind not in LEADERBOARD_KINDS:
            raise ValidationError(f"unknown leaderboard {kind!r}; use one of {', '.join(LEADERBOARD_KINDS)}")
        column = {"xp": "xp", "coins": "coins", "trust": "trust", "streak": "best_streak"}[kind]
        found = self._s.rows(
            f"SELECT id, name, is_local, {column} AS value FROM community_profiles WHERE id NOT IN"
            f" (SELECT profile_id FROM community_blocks) ORDER BY {column} DESC, name, id LIMIT ?",
            (max(1, int(limit)),))
        return [LeaderboardEntry(i, r["id"], r["name"], r["value"] / 100 if kind == "coins" else r["value"],
                                 bool(r["is_local"])) for i, r in enumerate(found, 1)]

    # -------------------------------------------------------------------------------- hideouts
    _HIDEOUT_COLUMNS = ("id, owner_id, owner_name, name, hideout_type, description, tags, requires_mtx, size,"
                        " sha256, downloads, created_at, updated_at, origin")

    def _hideout(self, found: dict[str, Any], me: Identity | None) -> HideoutTemplate:
        found = dict(found)
        found["tags"] = _loads(found["tags"], [])
        found["requires_mtx"] = _loads(found["requires_mtx"], [])
        template = HideoutTemplate.from_dict(found)
        template.is_owner = bool(me and me.id == template.owner_id)
        return template

    def list_hideouts(self, *, query: str = "", tag: str | None = None, mine: bool = False,
                      limit: int = 100, offset: int = 0) -> list[HideoutTemplate]:
        me = self._me()
        where, args = ["owner_id NOT IN (SELECT profile_id FROM community_blocks)"], []
        if mine:
            where.append("owner_id=?")
            args.append(self.identity().id)
        for term in query.split():
            where.append("(name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\' OR hideout_type LIKE ?"
                         " ESCAPE '\\' OR owner_name LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')")
            args.extend([_like(term)] * 5)
        found = self._s.rows(f"SELECT {self._HIDEOUT_COLUMNS} FROM community_hideouts WHERE {' AND '.join(where)}"
                             " ORDER BY updated_at DESC, id", args)
        templates = [self._hideout(r, me) for r in found]
        if tag:
            templates = [t for t in templates if tag.lower() in (str(x).lower() for x in t.tags)]
        return templates[max(0, int(offset)):max(0, int(offset)) + max(1, int(limit))]

    def get_hideout(self, hideout_id: str) -> HideoutTemplate:
        found = self._s.row(f"SELECT {self._HIDEOUT_COLUMNS} FROM community_hideouts WHERE id=?", (hideout_id,))
        if found is None:
            raise NotFound("That hideout template does not exist (any more).")
        return self._hideout(found, self._me())

    def hideout_content(self, hideout_id: str) -> bytes:
        found = self._s.row("SELECT content, sha256, size, name FROM community_hideouts WHERE id=?", (hideout_id,))
        if found is None:
            raise NotFound("That hideout template does not exist (any more).")
        content = bytes(found["content"])
        if len(content) != found["size"] or _sha256(content) != found["sha256"]:
            raise IntegrityError(f"The stored copy of \"{found['name']}\" is damaged (checksum mismatch). "
                                 "Import it again from its author.")
        return content

    def download_hideout(self, hideout_id: str, dest_dir: str | os.PathLike, *, filename: str | None = None,
                         overwrite: bool = False) -> HideoutDownload:
        result = super().download_hideout(hideout_id, dest_dir, filename=filename, overwrite=overwrite)
        with self._s.tx():
            self._s.run("UPDATE community_hideouts SET downloads=downloads+1 WHERE id=?", (hideout_id,))
        result.template = self.get_hideout(hideout_id)
        return result

    @staticmethod
    def _hideout_fields(data: Mapping[str, Any]) -> dict[str, Any]:
        check = _Check("Hideout", data)
        content = data.get("content")
        if content is None and isinstance(data.get("content_base64"), str):
            try:
                content = base64.b64decode(data["content_base64"], validate=True)
            except ValueError:
                check.fail("content_base64", "is not valid base64")
        if isinstance(content, str):
            content = content.encode("utf-8")
        if not isinstance(content, (bytes, bytearray)) or not content:
            if "content_base64" not in check.problems:
                check.fail("content", "is required (the exported .hideout file)")
            content = b""
        elif len(content) > MAX_HIDEOUT_BYTES:
            check.fail("content", f"is larger than {MAX_HIDEOUT_BYTES // 1024} KiB")
        lists = {}
        for key in ("tags", "requires_mtx"):
            value = data.get(key) or []
            if not isinstance(value, (list, tuple)) or any(not isinstance(v, str) or len(v) > 80 for v in value) \
                    or len(value) > 40:
                check.fail(key, "must be a list of short texts")
                value = []
            lists[key] = [v.strip() for v in value if v.strip()]
        if not str(data.get("name") or "").strip() and content:
            sniffed = sniff_hideout(bytes(content))["name"].strip()   # name inside the export, if any
            if sniffed:
                data = {**data, "name": sniffed}
                check.data = data
        out = {"name": check.text("name", required=True, limit=120),
               "hideout_type": check.text("hideout_type", limit=80),
               "description": check.text("description", limit=4000), "content": bytes(content), **lists}
        check.done()
        declared = data.get("sha256")
        if declared and declared != _sha256(out["content"]):
            raise IntegrityError("The hideout file does not match its checksum.")
        return out

    def _store_hideout(self, hideout_id: str, owner_id: str, owner_name: str, values: Mapping[str, Any],
                       created_at: float, updated_at: float, origin: str) -> None:
        self._s.run(
            "INSERT OR REPLACE INTO community_hideouts(id, owner_id, owner_name, name, hideout_type, description,"
            " tags, requires_mtx, size, sha256, content, downloads, created_at, updated_at, origin)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,COALESCE((SELECT downloads FROM community_hideouts WHERE id=?), 0),?,?,?)",
            (hideout_id, owner_id, owner_name, values["name"], values["hideout_type"], values["description"],
             _dumps(values["tags"]), _dumps(values["requires_mtx"]), len(values["content"]),
             _sha256(values["content"]), sqlite3.Binary(values["content"]), hideout_id, created_at, updated_at,
             origin))

    def publish_hideout(self, data: Mapping[str, Any], *, request_id: str | None = None) -> HideoutTemplate:
        me = self.identity()
        with self._s.tx():
            replay = self._replay(request_id, "publish_hideout", me)
            if replay is not None:
                return self.get_hideout(replay["id"])
            values = self._hideout_fields(data)
            now = self._now()
            hideout_id = self._new_id()
            self._store_hideout(hideout_id, me.id, me.name, values, now, now, "local")
            self._award(me.id, "hideout_published", xp=XP_RULES["hideout_published"], ref=hideout_id)
            self._remember(request_id, "publish_hideout", me, {"id": hideout_id})
            return self.get_hideout(hideout_id)

    def delete_hideout(self, hideout_id: str) -> None:
        """Owners delete their template; a copy imported from someone else can be removed locally by anyone."""
        me = self.identity()
        with self._s.tx():
            template = self.get_hideout(hideout_id)
            if template.owner_id != me.id and template.origin != "import":
                raise PermissionDenied("Only the owner can delete this hideout template.")
            self._s.run("DELETE FROM community_hideouts WHERE id=?", (hideout_id,))

    # ---------------------------------------------------------------------------------- crafts
    @staticmethod
    def _base_name(base_item: Any) -> str:
        if isinstance(base_item, str):
            return base_item.strip()[:120]
        if isinstance(base_item, Mapping):
            for key in ("base", "base_type", "baseType", "base_name", "typeLine", "name"):
                if isinstance(base_item.get(key), str) and base_item[key].strip():
                    return base_item[key].strip()[:120]
        return ""

    @classmethod
    def _craft_fields(cls, data: Mapping[str, Any]) -> dict[str, Any]:
        check = _Check("Craft", data)
        out: dict[str, Any] = {
            "title": check.text("title", required=True, limit=120),
            "game_version": check.text("game_version", limit=40),
            "league": check.text("league", limit=80),
            "category": check.text("category", limit=60),
            "notes": check.text("notes", limit=8000),
        }
        base_item = data.get("base_item")
        if not isinstance(base_item, (str, Mapping)) or not cls._base_name(base_item):
            check.fail("base_item", "is required (a base name or an item object with a base name)")
        steps = data.get("steps")
        if not isinstance(steps, list) or not steps or any(not isinstance(s, Mapping) for s in steps):
            check.fail("steps", "must be a list with at least one step object")
            steps = []
        elif len(steps) > 5000:
            check.fail("steps", "has more than 5000 steps")
        costs = data.get("material_costs") or []
        if not isinstance(costs, list) or any(not isinstance(c, Mapping) for c in costs):
            check.fail("material_costs", "must be a list of objects")
            costs = []
        parent = data.get("parent_craft_id")
        if parent is not None and (not isinstance(parent, str) or not parent):
            check.fail("parent_craft_id", "must be a craft id")
        check_step = _Check("Craft", data)
        from_step = check_step.integer("branched_from_step", default=None, minimum=0, maximum=5000)
        check.problems.update(check_step.problems)
        try:
            body = json.loads(_dumps({"base_item": base_item, "steps": steps,
                                      "final_item": data.get("final_item"), "material_costs": costs}))
        except (TypeError, ValueError):
            check.fail("steps", "must be plain JSON data")
            body = {}
        check.done()
        out.update(base_name=cls._base_name(base_item), data=body, parent_craft_id=parent,
                   branched_from_step=from_step if parent else None)
        return out

    def _craft(self, found: Mapping[str, Any], me: Identity | None) -> Craft:
        body = _loads(found["data"], {})
        stats = self._s.row("SELECT COUNT(*) AS n, COALESCE(AVG(stars), 0) AS mean FROM community_ratings"
                            " WHERE craft_id=? AND profile_id NOT IN (SELECT profile_id FROM community_blocks)",
                            (found["id"],))
        mine = None
        if me:
            entry = self._s.row("SELECT stars FROM community_ratings WHERE craft_id=? AND profile_id=?",
                                (found["id"], me.id))
            mine = entry["stars"] if entry else None
        return Craft(
            id=found["id"], author_id=found["author_id"], author_name=found["author_name"], title=found["title"],
            game_version=found["game_version"], league=found["league"], category=found["category"],
            base_name=found["base_name"], base_item=body.get("base_item"), steps=body.get("steps") or [],
            final_item=body.get("final_item"), material_costs=body.get("material_costs") or [],
            notes=found["notes"], parent_craft_id=found["parent_craft_id"],
            branched_from_step=found["branched_from_step"], credits=_loads(found["credits"], []),
            rating=round(stats["mean"], 2), rating_count=stats["n"], my_rating=mine,
            created_at=found["created_at"], updated_at=found["updated_at"], origin=found["origin"],
            is_author=bool(me and me.id == found["author_id"]))

    def _craft_row(self, craft_id: str, *, include_removed: bool = False) -> dict[str, Any]:
        found = self._s.row("SELECT * FROM community_crafts WHERE id=?", (craft_id,))
        if found is None or (found["removed_at"] is not None and not include_removed):
            raise NotFound("That craft does not exist (any more).")
        return found

    def publish_craft(self, data: Mapping[str, Any], *, request_id: str | None = None) -> Craft:
        me = self.identity()
        with self._s.tx():
            replay = self._replay(request_id, "publish_craft", me)
            if replay is not None:
                return self._craft(self._craft_row(replay["id"], include_removed=True), me)
            values = self._craft_fields(data)
            credits: list[dict[str, Any]] = []
            if values["parent_craft_id"]:
                try:
                    parent = self._craft_row(values["parent_craft_id"], include_removed=True)
                except NotFound:
                    raise ValidationError("The craft this branch continues is not known here.",
                                          {"parent_craft_id": "unknown craft"}) from None
                credits = _loads(parent["credits"], []) + [
                    {"id": parent["author_id"], "name": parent["author_name"], "craft_id": parent["id"]}]
            now = self._now()
            craft_id = self._new_id()
            self._s.run(
                "INSERT INTO community_crafts(id, author_id, author_name, title, game_version, league, category,"
                " base_name, data, notes, parent_craft_id, branched_from_step, credits, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (craft_id, me.id, me.name, values["title"], values["game_version"], values["league"],
                 values["category"], values["base_name"], _dumps(values["data"]), values["notes"],
                 values["parent_craft_id"], values["branched_from_step"], _dumps(credits), now, now))
            self._award(me.id, "craft_published", xp=XP_RULES["craft_published"], ref=craft_id)
            self._remember(request_id, "publish_craft", me, {"id": craft_id})
            return self.get_craft(craft_id)

    def update_craft(self, craft_id: str, changes: Mapping[str, Any]) -> Craft:
        me = self.identity()
        if not isinstance(changes, Mapping):
            raise ValidationError("Craft: expected an object")
        with self._s.tx():
            found = self._craft_row(craft_id)
            if found["author_id"] != me.id:
                raise PermissionDenied("Only the author can edit this craft.")
            unknown = set(changes) - {"title", "game_version", "league", "category", "notes", "base_item", "steps",
                                      "final_item", "material_costs"}
            if unknown:
                raise ValidationError("Craft: unknown field " + ", ".join(sorted(unknown)),
                                      {k: "cannot be changed" for k in unknown})
            body = _loads(found["data"], {})
            merged = {"title": found["title"], "game_version": found["game_version"], "league": found["league"],
                      "category": found["category"], "notes": found["notes"], **body, **changes}
            values = self._craft_fields(merged)
            self._s.run("UPDATE community_crafts SET title=?, game_version=?, league=?, category=?, base_name=?,"
                        " data=?, notes=?, updated_at=? WHERE id=?",
                        (values["title"], values["game_version"], values["league"], values["category"],
                         values["base_name"], _dumps(values["data"]), values["notes"], self._now(), craft_id))
            return self.get_craft(craft_id)

    def delete_craft(self, craft_id: str) -> None:
        """Author only. The craft disappears from search; branches made from it keep their credit line."""
        me = self.identity()
        with self._s.tx():
            found = self._craft_row(craft_id)
            if found["author_id"] != me.id:
                raise PermissionDenied("Only the author can remove this craft.")
            self._s.run("UPDATE community_crafts SET removed_at=? WHERE id=?", (self._now(), craft_id))

    def get_craft(self, craft_id: str) -> Craft:
        return self._craft(self._craft_row(craft_id), self._me())

    def search_crafts(self, query: str = "", *, base: str | None = None, category: str | None = None,
                      author: str | None = None, mine: bool = False, sort: str = "recent",
                      limit: int = 50, offset: int = 0) -> list[Craft]:
        if sort not in ("recent", "rating", "title"):
            raise ValidationError("sort must be 'recent', 'rating' or 'title'")
        me = self._me()
        where = ["c.removed_at IS NULL", "c.author_id NOT IN (SELECT profile_id FROM community_blocks)"]
        args: list[Any] = []
        for term in query.split():
            where.append("(c.title LIKE ? ESCAPE '\\' OR c.base_name LIKE ? ESCAPE '\\' OR c.category LIKE ?"
                         " ESCAPE '\\' OR c.author_name LIKE ? ESCAPE '\\' OR c.notes LIKE ? ESCAPE '\\')")
            args.extend([_like(term)] * 5)
        if base:
            where.append("c.base_name LIKE ? ESCAPE '\\'")
            args.append(_like(base))
        if category:
            where.append("c.category=? COLLATE NOCASE")
            args.append(category)
        if author:
            where.append("(c.author_id=? OR c.author_name LIKE ? ESCAPE '\\')")
            args.extend([author, _like(author)])
        if mine:
            where.append("c.author_id=?")
            args.append(self.identity().id)
        order = {"recent": "c.updated_at DESC, c.id",
                 "title": "c.title COLLATE NOCASE, c.id",
                 "rating": "(SELECT COALESCE(AVG(stars), 0) FROM community_ratings r WHERE r.craft_id=c.id) DESC,"
                           " (SELECT COUNT(*) FROM community_ratings r WHERE r.craft_id=c.id) DESC,"
                           " c.updated_at DESC, c.id"}[sort]
        found = self._s.rows(f"SELECT c.* FROM community_crafts c WHERE {' AND '.join(where)} ORDER BY {order}"
                             " LIMIT ? OFFSET ?", (*args, max(1, int(limit)), max(0, int(offset))))
        return [self._craft(r, me) for r in found]

    def rate_craft(self, craft_id: str, stars: int) -> Craft:
        me = self.identity()
        if isinstance(stars, bool) or not isinstance(stars, int) or not 1 <= stars <= 5:
            raise ValidationError("A rating is 1 to 5 stars.", {"stars": "must be 1-5"})
        with self._s.tx():
            found = self._craft_row(craft_id)
            if found["author_id"] == me.id:
                raise ValidationError("You cannot rate your own craft.")
            first = self._s.row("SELECT 1 AS x FROM community_ratings WHERE craft_id=? AND profile_id=?",
                                (craft_id, me.id)) is None
            self._s.run("INSERT INTO community_ratings(craft_id, profile_id, stars, at) VALUES(?,?,?,?)"
                        " ON CONFLICT(craft_id, profile_id) DO UPDATE SET stars=excluded.stars, at=excluded.at",
                        (craft_id, me.id, stars, self._now()))
            if first:
                self._award(me.id, "craft_rated", xp=XP_RULES["craft_rated"], ref=craft_id)
            return self.get_craft(craft_id)

    # ------------------------------------------------------------------------------------ runs
    @staticmethod
    def _run_fields(data: Mapping[str, Any]) -> dict[str, Any]:
        check = _Check("Run", data)
        out: dict[str, Any] = {
            "league": check.text("league", required=True, limit=80),
            "route": check.text("route", limit=80, default="standard") or "standard",
            "category": check.text("category", limit=60, default="campaign") or "campaign",
            "character_class": check.text("character_class", limit=60),
            "game_version": check.text("game_version", limit=40),
            "video_url": check.text("video_url", limit=500),
            "time_ms": check.integer("time_ms", minimum=1, maximum=10 ** 10, required=True) or 0,
        }
        if out["video_url"] and not re.match(r"^https?://[^\s]+$", out["video_url"]):
            check.fail("video_url", "must be an http(s) link")
        splits = data.get("splits") or []
        clean: list[dict[str, Any]] = []
        if not isinstance(splits, list):
            check.fail("splits", "must be a list")
        else:
            previous = 0
            for split in splits:
                ms = split.get("time_ms") if isinstance(split, Mapping) else None
                name = split.get("name") if isinstance(split, Mapping) else None
                if not isinstance(name, str) or isinstance(ms, bool) or not isinstance(ms, int) or ms < previous:
                    check.fail("splits", "need a name and cumulative times that never go backwards")
                    break
                previous = ms
                clean.append({"name": name[:120], "time_ms": ms})
            if clean and "splits" not in check.problems and clean[-1]["time_ms"] > out["time_ms"]:
                check.fail("splits", "end after the total time")
        out["splits"] = clean
        run_at = _num(data.get("run_at"))
        out["run_at"] = run_at
        check.done()
        if data.get("practice"):
            raise ValidationError("Practice runs are not eligible for the leaderboard.", {"practice": "not eligible"})
        if data.get("paused") or data.get("offline"):
            raise ValidationError("Paused or offline runs are not eligible for the leaderboard.",
                                  {"paused": "not eligible"})
        return out

    def _run_entries(self, found: list[dict[str, Any]], me: Identity | None) -> list[SpeedrunEntry]:
        entries = []
        for rank, entry in enumerate(found, 1):
            entry["splits"] = _loads(entry["splits"], [])
            run = SpeedrunEntry.from_dict(entry)
            run.rank = rank
            run.is_self = bool(me and me.id == run.runner_id)
            entries.append(run)
        return entries

    def submit_run(self, data: Mapping[str, Any], *, request_id: str | None = None) -> SpeedrunEntry:
        """Local board entry. With ``video_url`` the run is "pending" (one pending run at a time), otherwise
        "unverified"; nobody reviews runs locally, a remote operator would."""
        me = self.identity()
        with self._s.tx():
            replay = self._replay(request_id, "submit_run", me)
            if replay is None:
                values = self._run_fields(data)
                status = "pending" if values["video_url"] else "unverified"
                if status == "pending" and self._s.row(
                        "SELECT 1 AS x FROM community_runs WHERE runner_id=? AND status='pending'", (me.id,)):
                    raise Conflict("You already have a run waiting for video review. Withdraw it first.")
                now = self._now()
                run_id = self._new_id()
                self._s.run(
                    "INSERT INTO community_runs(id, runner_id, runner_name, league, route, category, character_class,"
                    " time_ms, splits, video_url, status, game_version, run_at, submitted_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, me.id, me.name, values["league"], values["route"], values["category"],
                     values["character_class"], values["time_ms"], _dumps(values["splits"]), values["video_url"],
                     status, values["game_version"], values["run_at"] if values["run_at"] is not None else now, now))
                self._award(me.id, "run_submitted", xp=XP_RULES["run_submitted"], ref=run_id)
                self._remember(request_id, "submit_run", me, {"id": run_id})
            else:
                run_id = replay["id"]
            found = self._s.row("SELECT * FROM community_runs WHERE id=?", (run_id,))
            if found is None:
                raise NotFound("That run was withdrawn.")
            board = self.list_runs(league=found["league"], route=found["route"], category=found["category"],
                                   limit=100000)
            return next(r for r in board if r.id == run_id)

    def withdraw_run(self, run_id: str) -> None:
        """Remove one of your own runs (or an imported copy) from the local board."""
        me = self.identity()
        with self._s.tx():
            found = self._s.row("SELECT runner_id, origin FROM community_runs WHERE id=?", (run_id,))
            if found is None:
                raise NotFound("That run does not exist.")
            if found["runner_id"] != me.id and found["origin"] != "import":
                raise PermissionDenied("Only the runner can withdraw this run.")
            self._s.run("DELETE FROM community_runs WHERE id=?", (run_id,))

    def list_runs(self, *, league: str | None = None, route: str | None = None, category: str | None = None,
                  mine: bool = False, limit: int = 100) -> list[SpeedrunEntry]:
        me = self._me()
        where = ["status != 'rejected'", "runner_id NOT IN (SELECT profile_id FROM community_blocks)"]
        args: list[Any] = []
        for column, value in (("league", league), ("route", route), ("category", category)):
            if value:
                where.append(f"{column}=?")
                args.append(value)
        found = self._s.rows(f"SELECT * FROM community_runs WHERE {' AND '.join(where)}"
                             " ORDER BY time_ms, submitted_at, id", args)
        entries = self._run_entries(found, me)
        if mine:
            mine_id = self.identity().id
            entries = [e for e in entries if e.runner_id == mine_id]
        return entries[:max(1, int(limit))]

    # --------------------------------------------------------------------------------- bundles
    def import_bundle(self, source: Any) -> ImportResult:
        """Take in a bundle from another player (or your own export).

        * listing: a new listing is stored as an imported copy. For a listing you own, the exporter is added
          as a participant if their copy says they joined (join by file). For someone else's listing a
          bundle with the same or a higher revision replaces your copy.
        * craft: stored with its author; ratings travel with it. Your own crafts are never overwritten.
        * hideout: stored after its content passed the checksum.
        * player_card: a snapshot for the local leaderboard and card view.
        * run: an entry on the local board, marked as imported.

        Content from blocked players is refused with ``PermissionDenied``.
        """
        bundle = decode_bundle(source)
        payload = bundle["payload"]
        kind = bundle["kind"]
        me = self._me()
        owner_key = {"listing": "owner_id", "craft": "author_id", "hideout": "owner_id",
                     "player_card": "profile_id", "run": "runner_id"}[kind]
        owner_id = payload.get(owner_key)
        if not isinstance(owner_id, str) or not owner_id:
            raise ValidationError(f"The {kind.replace('_', ' ')} in this bundle has no owner.")
        if owner_id in self._blocked_ids():
            raise PermissionDenied("This comes from a player you blocked.")
        exporter = bundle.get("exported_by") if isinstance(bundle.get("exported_by"), Mapping) else {}
        with self._s.tx():
            return getattr(self, f"_import_{kind}")(payload, me, exporter)

    def _import_listing(self, payload: dict, me: Identity | None, exporter: Mapping[str, Any]) -> ImportResult:
        listing = Listing.from_dict(payload)
        if not listing.id or listing.status not in LISTING_STATUSES or listing.kind not in LISTING_KINDS:
            raise ValidationError("The listing in this bundle is incomplete.")
        values = self._listing_fields(payload)
        existing = self._s.row("SELECT * FROM community_listings WHERE id=?", (listing.id,))
        now = self._now()
        if existing is not None and me and existing["owner_id"] == me.id:
            joiner = next((p for p in listing.participants
                           if p.profile_id == exporter.get("id") and p.status == "joined"), None)
            if joiner is None or joiner.profile_id == me.id:
                return ImportResult("listing", listing.id, False, False, "This is your own listing; nothing to add.")
            if joiner.profile_id in self._blocked_ids():
                raise PermissionDenied("This comes from a player you blocked.")
            known = self._s.row("SELECT status FROM community_participants WHERE listing_id=? AND profile_id=?",
                                (listing.id, joiner.profile_id))
            if known and known["status"] in ("joined", "confirmed"):
                return ImportResult("listing", listing.id, False, False, f"{joiner.name} had already joined.")
            if known and known["status"] == "removed":
                raise PermissionDenied(f"You removed {joiner.name} from this listing.")
            if existing["status"] != "open":
                raise Conflict("This listing is not open for new participants.")
            self._check_capacity(existing)
            self._s.run(
                "INSERT INTO community_participants(listing_id, profile_id, name, status, note, contact, joined_at,"
                " updated_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(listing_id, profile_id) DO UPDATE SET"
                " status='joined', note=excluded.note, contact=excluded.contact, name=excluded.name,"
                " updated_at=excluded.updated_at",
                (listing.id, joiner.profile_id, joiner.name[:40], "joined", joiner.note[:500], joiner.contact[:80],
                 joiner.joined_at or now, now))
            self._s.run("UPDATE community_listings SET updated_at=?, revision=revision+1 WHERE id=?",
                        (now, listing.id))
            self._event(listing.id, Identity(joiner.profile_id, joiner.name), "joined", {"via": "bundle"})
            return ImportResult("listing", listing.id, False, True, f"{joiner.name} joined your listing.")
        if existing is not None and existing["owner_id"] != listing.owner_id:
            raise Conflict("A different listing with this id already exists.")
        if existing is not None and listing.revision < existing["revision"]:
            return ImportResult("listing", listing.id, False, False, "Your copy is newer than this bundle.")
        self._s.run(
            "INSERT OR REPLACE INTO community_listings(id, owner_id, owner_name, league, category, kind, title,"
            " description, price, currency, contact, capacity, status, created_at, updated_at, closed_at, revision,"
            " origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (listing.id, listing.owner_id, listing.owner_name[:40], values["league"], values["category"],
             values["kind"], values["title"], values["description"], values["price"], values["currency"],
             values["contact"], values["capacity"], listing.status, listing.created_at or now,
             listing.updated_at or now, listing.closed_at, max(1, int(listing.revision)),
             "local" if me and listing.owner_id == me.id else "import"))
        for person in listing.participants:
            if person.status not in PARTICIPANT_STATUSES or not person.profile_id:
                continue
            if me and person.profile_id == me.id and existing is not None and exporter.get("id") != listing.owner_id:
                continue                                  # only the owner's copy may change my own status
            self._s.run(
                "INSERT OR REPLACE INTO community_participants(listing_id, profile_id, name, status, note, contact,"
                " joined_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (listing.id, person.profile_id, person.name[:40], person.status, person.note[:500],
                 person.contact[:80], person.joined_at or now, person.updated_at or now))
        actor = Identity(str(exporter.get("id") or listing.owner_id), str(exporter.get("name") or listing.owner_name))
        self._event(listing.id, actor, "imported", {"revision": listing.revision})
        return ImportResult("listing", listing.id, existing is None, existing is not None,
                            f"Listing \"{values['title']}\" by {listing.owner_name}.")

    def _import_craft(self, payload: dict, me: Identity | None, exporter: Mapping[str, Any]) -> ImportResult:
        craft = Craft.from_dict({k: v for k, v in payload.items() if k != "ratings"})
        if not craft.id:
            raise ValidationError("The craft in this bundle has no id.")
        values = self._craft_fields({**payload, "parent_craft_id": None})
        existing = self._s.row("SELECT author_id, updated_at FROM community_crafts WHERE id=?", (craft.id,))
        now = self._now()
        created = existing is None
        updated = False
        if existing is not None and existing["author_id"] != craft.author_id:
            raise Conflict("A different craft with this id already exists.")
        mine = bool(me and craft.author_id == me.id)
        if created or (not mine and craft.updated_at > existing["updated_at"]):
            credits = [c for c in craft.credits if isinstance(c, Mapping)]
            self._s.run(
                "INSERT OR REPLACE INTO community_crafts(id, author_id, author_name, title, game_version, league,"
                " category, base_name, data, notes, parent_craft_id, branched_from_step, credits, created_at,"
                " updated_at, origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (craft.id, craft.author_id, craft.author_name[:40], values["title"], values["game_version"],
                 values["league"], values["category"], values["base_name"], _dumps(values["data"]), values["notes"],
                 craft.parent_craft_id, craft.branched_from_step, _dumps(credits), craft.created_at or now,
                 craft.updated_at or now, "local" if mine else "import"))
            updated = not created
        merged = 0
        for rating in payload.get("ratings") or []:
            if not isinstance(rating, Mapping):
                continue
            rater, stars = rating.get("profile_id"), rating.get("stars")
            if not isinstance(rater, str) or not rater or isinstance(stars, bool) or not isinstance(stars, int) \
                    or not 1 <= stars <= 5 or rater == craft.author_id or (me and rater == me.id):
                continue
            merged += self._s.run(
                "INSERT INTO community_ratings(craft_id, profile_id, stars, at) VALUES(?,?,?,?)"
                " ON CONFLICT(craft_id, profile_id) DO UPDATE SET stars=excluded.stars, at=excluded.at"
                " WHERE excluded.at > community_ratings.at",
                (craft.id, rater, stars, _num(rating.get("at"), now))).rowcount
        return ImportResult("craft", craft.id, created, updated or bool(merged),
                            f"Craft \"{values['title']}\" by {craft.author_name}.")

    def _import_hideout(self, payload: dict, me: Identity | None, exporter: Mapping[str, Any]) -> ImportResult:
        template = HideoutTemplate.from_dict(payload)
        if not template.id:
            raise ValidationError("The hideout in this bundle has no id.")
        if not template.sha256:
            raise IntegrityError("The hideout in this bundle has no checksum.")
        values = self._hideout_fields({**payload, "content": None})
        if len(values["content"]) != template.size and template.size:
            raise IntegrityError("The hideout file does not match its recorded size.")
        existing = self._s.row("SELECT owner_id, sha256 FROM community_hideouts WHERE id=?", (template.id,))
        if existing is not None and existing["owner_id"] != template.owner_id:
            raise Conflict("A different hideout with this id already exists.")
        mine = bool(me and template.owner_id == me.id)
        if existing is not None and (mine or existing["sha256"] == template.sha256):
            return ImportResult("hideout", template.id, False, False, "You already have this hideout template.")
        now = self._now()
        self._store_hideout(template.id, template.owner_id, template.owner_name[:40], values,
                            template.created_at or now, template.updated_at or now, "local" if mine else "import")
        return ImportResult("hideout", template.id, existing is None, existing is not None,
                            f"Hideout \"{values['name']}\" by {template.owner_name}.")

    def _import_player_card(self, payload: dict, me: Identity | None, exporter: Mapping[str, Any]) -> ImportResult:
        card = PlayerCard.from_dict(payload)
        if me and card.profile_id == me.id:
            return ImportResult("player_card", card.profile_id, False, False, "This is your own card.")
        local = self._local_profile()
        if local and local["id"] == card.profile_id:
            return ImportResult("player_card", card.profile_id, False, False, "This is your own card.")
        name = card.name.strip()[:40]
        if not name:
            raise ValidationError("The player card in this bundle has no name.")
        existing = self._s.row("SELECT 1 AS x FROM community_profiles WHERE id=?", (card.profile_id,))
        now = self._now()
        numbers = [max(0, int(_num(v, 0) or 0)) for v in (card.xp, card.trust, card.streak, card.best_streak)]
        self._s.run(
            "INSERT OR REPLACE INTO community_profiles(id, name, provider, is_local, xp, coins, trust, streak,"
            " best_streak, last_claim_day, cosmetics, stats, created_at, updated_at, snapshot_at)"
            " VALUES(?,?,?,0,?,?,?,?,?,'',?,?,?,?,?)",
            (card.profile_id, name, str(card.provider)[:20], numbers[0], max(0, _cents(_num(card.coins, 0) or 0)),
             numbers[1], numbers[2], max(numbers[2], numbers[3]),
             _dumps(card.cosmetics if isinstance(card.cosmetics, dict) else {}),
             _dumps(card.stats if isinstance(card.stats, dict) else {}), card.created_at or now, now, now))
        return ImportResult("player_card", card.profile_id, existing is None, existing is not None,
                            f"Player card of {name}.")

    def _import_run(self, payload: dict, me: Identity | None, exporter: Mapping[str, Any]) -> ImportResult:
        run = SpeedrunEntry.from_dict(payload)
        if not run.id:
            raise ValidationError("The run in this bundle has no id.")
        values = self._run_fields(payload)
        if self._s.row("SELECT 1 AS x FROM community_runs WHERE id=?", (run.id,)):
            return ImportResult("run", run.id, False, False, "You already have this run.")
        now = self._now()
        status = run.status if run.status in RUN_STATUSES else "unverified"
        self._s.run(
            "INSERT INTO community_runs(id, runner_id, runner_name, league, route, category, character_class,"
            " time_ms, splits, video_url, status, game_version, run_at, submitted_at, origin)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run.id, run.runner_id, run.runner_name[:40], values["league"], values["route"], values["category"],
             values["character_class"], values["time_ms"], _dumps(values["splits"]), values["video_url"], status,
             values["game_version"], values["run_at"] if values["run_at"] is not None else now,
             run.submitted_at or now, "local" if me and run.runner_id == me.id else "import"))
        return ImportResult("run", run.id, True, False, f"Run by {run.runner_name}.")

    def export_bundle(self, kind: str, object_id: str | None = None) -> dict[str, Any]:
        bundle = super().export_bundle(kind, object_id)
        if kind == "craft":                          # ratings travel with the craft
            payload = dict(bundle["payload"])
            payload["ratings"] = self._s.rows(
                "SELECT profile_id, stars, at FROM community_ratings WHERE craft_id=? ORDER BY profile_id",
                (payload["id"],))
            bundle = make_bundle(kind, payload, exported_by=self._me(), now=self._now())
        return bundle


# ------------------------------------------------------------------------------------------- drafts

class Drafts:
    """Unpublished listings, crafts, hideouts and runs, kept in the shared database until a publish
    succeeds. Works with any backend: a failed publish (validation, network, expired session) leaves the
    draft in place with the error text and the same request id for the retry."""

    def __init__(self, db: sqlite3.Connection, *, clock: Callable[[], float] = time.time):
        ensure_schema(db)
        self._s = _Store(db)
        self._clock = clock

    @staticmethod
    def _payload(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if kind not in DRAFT_KINDS:
            raise ValidationError(f"unknown draft kind {kind!r}; use one of {', '.join(DRAFT_KINDS)}")
        if not isinstance(payload, Mapping):
            raise ValidationError("a draft payload must be an object")
        data = dict(payload)
        content = data.pop("content", None)
        if isinstance(content, str):
            content = content.encode("utf-8")
        if isinstance(content, (bytes, bytearray)):
            data["content_base64"] = base64.b64encode(bytes(content)).decode("ascii")
        try:
            return json.loads(_dumps(data))
        except (TypeError, ValueError) as exc:
            raise ValidationError("a draft payload must be plain JSON data") from exc

    def save(self, kind: str, payload: Mapping[str, Any], *, draft_id: str | None = None) -> Draft:
        """Create a draft, or replace the payload of ``draft_id`` (its request id is kept)."""
        data = self._payload(kind, payload)
        now = float(self._clock())
        with self._s.tx():
            if draft_id is not None:
                existing = self._s.row("SELECT kind FROM community_drafts WHERE id=?", (draft_id,))
                if existing is None:
                    raise NotFound("That draft does not exist (any more).")
                if existing["kind"] != kind:
                    raise ValidationError("a draft cannot change its kind")
                self._s.run("UPDATE community_drafts SET payload=?, updated_at=? WHERE id=?",
                            (_dumps(data), now, draft_id))
            else:
                draft_id = uuid.uuid4().hex
                self._s.run("INSERT INTO community_drafts(id, kind, payload, request_id, created_at, updated_at)"
                            " VALUES(?,?,?,?,?,?)", (draft_id, kind, _dumps(data), new_request_id(), now, now))
        return self.get(draft_id)

    def get(self, draft_id: str) -> Draft:
        found = self._s.row("SELECT * FROM community_drafts WHERE id=?", (draft_id,))
        if found is None:
            raise NotFound("That draft does not exist (any more).")
        found["payload"] = _loads(found["payload"], {})
        return Draft.from_dict(found)

    def list(self, kind: str | None = None) -> list[Draft]:
        """Most recently edited first."""
        sql, args = "SELECT * FROM community_drafts", []
        if kind:
            sql += " WHERE kind=?"
            args.append(kind)
        found = self._s.rows(sql + " ORDER BY updated_at DESC, id", args)
        for entry in found:
            entry["payload"] = _loads(entry["payload"], {})
        return [Draft.from_dict(r) for r in found]

    def delete(self, draft_id: str) -> bool:
        with self._s.tx():
            return self._s.run("DELETE FROM community_drafts WHERE id=?", (draft_id,)).rowcount > 0

    def record_failure(self, draft_id: str, error: str) -> None:
        with self._s.tx():
            self._s.run("UPDATE community_drafts SET attempts=attempts+1, last_error=?, last_attempt_at=?"
                        " WHERE id=?", (error[:1000], float(self._clock()), draft_id))

    def publish(self, backend: ServiceBackend, draft_id: str) -> Any:
        """Publish a stored draft through ``backend``. Success deletes the draft and returns the published
        object; any exception is recorded on the draft and re-raised."""
        draft = self.get(draft_id)
        method = {"listing": backend.create_listing, "craft": backend.publish_craft,
                  "hideout": backend.publish_hideout, "run": backend.submit_run}[draft.kind]
        try:
            result = method(draft.payload, request_id=draft.request_id)
        except Exception as exc:
            self.record_failure(draft_id, str(exc) or exc.__class__.__name__)
            raise
        self.delete(draft_id)
        return result


def publish(backend: ServiceBackend, drafts: Drafts, kind: str, payload: Mapping[str, Any], *,
            draft_id: str | None = None) -> Any:
    """Save ``payload`` as a draft first, then publish it. This is the call tools should use for every
    "Publish" button: whatever goes wrong, the user's work is still in ``drafts.list()``.

    On failure the exception carries ``draft_id`` so the page can offer Retry (``drafts.publish``).
    """
    draft = drafts.save(kind, payload, draft_id=draft_id)
    try:
        return drafts.publish(backend, draft.id)
    except Exception as exc:
        try:
            exc.draft_id = draft.id                                   # type: ignore[attr-defined]
        except Exception:
            pass
        raise


# ------------------------------------------------------------------------------------------- remote

Transport = Callable[[str, str, "bytes | None", "dict[str, str]", float], "tuple[int, dict[str, str], bytes]"]

_RETRY_STATUS = (500, 502, 503, 504)


def _net_transport(client: Any = None) -> Transport:
    """Default transport: ``core.net`` (polite client, rate-limit scheduler). No caching, no hidden retries."""
    from core import net

    def send(method: str, url: str, body: bytes | None, headers: dict[str, str],
             timeout: float) -> tuple[int, dict[str, str], bytes]:
        http = client or net.default_client()
        try:
            result = http.request(method, url, body=body, headers=headers, kind="bytes", ttl=None, retries=0,
                                  stale_on_error=False, timeout=timeout, provider="community", max_wait=5)
        except net.RateLimited as exc:
            return 429, {"retry-after": f"{exc.retry_after:.0f}"}, b""
        except net.HttpError as exc:
            return exc.status, {k.lower(): v for k, v in exc.headers.items()}, exc.body or b""
        except net.NetError as exc:
            raise ServiceUnavailable(f"The community service cannot be reached: {exc}") from exc
        return result.status, dict(result.headers), result.data or b""
    return send


class RemoteBackend(ServiceBackend):
    """HTTP/JSON adapter for an operator-hosted community service (contract: docs/dev/community.md).

    ``base_url``     service root, e.g. ``https://community.example.org``. Default: setting
                     ``community.remote_url``, then ``$POE2MT_COMMUNITY_URL``. Empty = not configured.
    ``secrets``      ``core.storage.SecretStore``-like (``get``/``set``/``delete``); holds the session
                     (token, refresh token, expiry, identity) under ``community.session``.
    ``transport``    ``(method, url, body, headers, timeout) -> (status, headers, body)``; default goes
                     through ``core.net``. Must raise ``ServiceUnavailable`` when nothing answered.
    ``cache``        optional ``core.storage.Cache``-like (``put_json``/``get_json(key, allow_stale=)``):
                     successful GETs are kept and served when the service is unreachable
                     (``last_read.stale`` is then True).
    ``max_retries``  extra attempts for transient failures (5xx, 429 with a short Retry-After, no answer).
                     Writes are retried with the same ``Idempotency-Key``.
    """

    name = "remote"
    API = "/v1"
    EXPIRY_MARGIN = 30.0              # renew a token this many seconds before it runs out
    MAX_RETRY_WAIT = 10.0             # longest Retry-After that is waited out inside one call

    def __init__(self, base_url: str | None = None, *, secrets: Any = None, transport: Transport | None = None,
                 cache: Any = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, max_retries: int = 2, timeout: float = 15.0,
                 settings: Any = None):
        if base_url is None:
            base_url = _remote_url_setting(settings)
        self.base_url = (base_url or "").strip().rstrip("/")
        self.session_key = SECRET_SESSION + "." + hashlib.sha256(self.base_url.encode()).hexdigest()
        self._legacy_checked = False
        self._secrets = secrets
        self._transport = transport
        self._cache = cache
        self._clock = clock
        self._sleep = sleep
        self.max_retries = max(0, int(max_retries))
        self.timeout = timeout
        self._memory_session: dict[str, Any] | None = None
        self._expired = False
        self.last_read = ReadInfo()

    def _now(self) -> float:
        return float(self._clock())

    # ---- configuration and session storage
    @property
    def configured(self) -> bool:
        from urllib.parse import urlsplit
        try:
            url = urlsplit(self.base_url)
            return bool(url.hostname and url.username is None and not url.query and not url.fragment and
                        (url.scheme == "https" or
                         (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"})))
        except ValueError:
            return False

    def _need_configured(self) -> None:
        if not self.configured:
            raise NotConfigured(
                "No community service is configured. This build works with the local profile; an operator-"
                f"hosted service can be set with the community.remote_url setting or ${ENV_REMOTE_URL}.")

    def _store(self) -> Any:
        if self._secrets is None:
            self._secrets = storage.SecretStore()
        return self._secrets

    def _load(self) -> dict[str, Any] | None:
        if self._memory_session is not None:
            return self._memory_session
        try:
            if not self._legacy_checked:
                if self._store().get(SECRET_SESSION):
                    self._store().delete(SECRET_SESSION)
                self._legacy_checked = True
            raw = self._store().get(self.session_key)
        except storage.SecretError:
            return None
        data = _loads(raw, {}) if raw else {}
        if not data.get("token") and not data.get("identity"):
            return None
        self._memory_session = data
        return data

    def _save(self, data: dict[str, Any] | None) -> None:
        self._memory_session = data
        try:
            if data is None:
                self._store().delete(self.session_key)
            else:
                self._store().set(self.session_key, _dumps(data))
        except storage.SecretError as exc:
            if data is not None:
                raise CommunityError(f"The sign-in could not be stored securely: {exc}") from exc

    def _adopt(self, answer: Mapping[str, Any], previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
        token = answer.get("token") or answer.get("access_token")
        if not isinstance(token, str) or not token:
            raise CommunityError("The service answered the sign-in without a token.")
        expires = _num(answer.get("expires_at"))
        if expires is None and _num(answer.get("expires_in")) is not None:
            expires = self._now() + float(answer["expires_in"])
        identity = answer.get("identity") if isinstance(answer.get("identity"), Mapping) else None
        data = {"token": token,
                "refresh_token": answer.get("refresh_token") or (previous or {}).get("refresh_token"),
                "expires_at": expires,
                "identity": dict(identity) if identity else (previous or {}).get("identity")}
        self._expired = False
        self._save(data)
        return data

    def _expire(self) -> SessionExpired:
        data = self._load() or {}
        self._expired = True
        self._save({"identity": data.get("identity")} if data.get("identity") else None)
        return SessionExpired("Your session expired. Sign in again to continue; drafts are kept.")

    # ---- HTTP
    def _send(self, method: str, url: str, body: bytes | None, headers: dict[str, str]):
        if self._transport is None:
            self._transport = _net_transport()
        return self._transport(method, url, body, headers, self.timeout)

    def _url(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        from urllib.parse import quote, urlencode
        url = self.base_url + self.API + quote(path, safe="/")
        pairs = [(k, "true" if v is True else str(v)) for k, v in (params or {}).items()
                 if v is not None and v is not False and v != ""]
        return url + ("?" + urlencode(pairs) if pairs else "")

    def _refresh(self) -> bool:
        data = self._load() or {}
        refresh = data.get("refresh_token")
        if not refresh:
            return False
        try:
            status, _headers, raw = self._send("POST", self._url("/auth/refresh"),
                                               _canonical({"refresh_token": refresh}), self._headers(None))
        except ServiceUnavailable:
            raise
        if status != 200:
            return False
        try:
            self._adopt(json.loads(raw), data)
        except (ValueError, CommunityError):
            return False
        return True

    @staticmethod
    def _headers(token: str | None, request_id: str | None = None) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if request_id:
            headers["Idempotency-Key"] = request_id
        return headers

    def _token(self) -> str:
        data = self._load()
        if not data or not data.get("token"):
            if self._expired or (data and data.get("identity")):
                raise SessionExpired("Your session expired. Sign in again to continue; drafts are kept.")
            raise NotSignedIn("Sign in to the community service first.")
        expires = _num(data.get("expires_at"))
        if expires is not None and expires - self.EXPIRY_MARGIN <= self._now():
            if not self._refresh():
                raise self._expire()
            data = self._load() or {}
        return data["token"]

    def _call(self, method: str, path: str, *, json_body: Any = None, params: Mapping[str, Any] | None = None,
              request_id: str | None = None, auth: bool | str = True, raw: bool = False) -> Any:
        """One API call. ``auth``: True (needs a session), "optional" (send the token when there is one) or
        False. Returns the decoded JSON (or bytes with ``raw``)."""
        self._need_configured()
        url = self._url(path, params)
        body = None if json_body is None else _canonical(json_body)
        write = method != "GET"
        if write and request_id is None:
            request_id = new_request_id()
        refreshed = False
        attempt = 0
        while True:
            token = None
            if auth is True:
                token = self._token()
            elif auth == "optional":
                try:
                    token = self._token()
                except NotSignedIn:
                    token = None
            failure: ServiceUnavailable | None = None
            try:
                status, headers, payload = self._send(method, url, body, self._headers(token, request_id))
            except ServiceUnavailable as exc:
                failure = exc
                failure.request_id = request_id
            else:
                if status == 401 and token:
                    if not refreshed and self._refresh():
                        refreshed = True
                        continue
                    raise self._expire()
                if status == 429 or status in _RETRY_STATUS:
                    wait = _num(_float_or_none(headers.get("retry-after")))
                    failure = ServiceUnavailable(
                        "The community service is busy; try again shortly." if status == 429 else
                        f"The community service has a problem (HTTP {status}).",
                        status=status, retry_after=wait, request_id=request_id)
                elif status >= 400:
                    raise self._error(status, payload)
                else:
                    return self._decode(method, url, payload, raw)
            wait = failure.retry_after
            if attempt >= self.max_retries or (wait is not None and wait > self.MAX_RETRY_WAIT):
                if not write and not raw:
                    stale = self._stale(url)
                    if stale is not None:
                        self.last_read = ReadInfo(True, stale[1], str(failure))
                        return stale[0]
                raise failure
            self._sleep(wait if wait is not None else min(8.0, 0.5 * 2 ** attempt))
            attempt += 1

    def _cache_key(self, url: str) -> str:
        identity = (self._load() or {}).get("identity") or {}
        return f"{identity.get('id', '')}|{url}"

    def _stale(self, url: str) -> tuple[Any, float] | None:
        if self._cache is None:
            return None
        try:
            entry = self._cache.get_json(self._cache_key(url), None, allow_stale=True)
        except Exception:
            return None
        if not isinstance(entry, dict) or "data" not in entry:
            return None
        return entry["data"], float(entry.get("at") or 0.0)

    def _decode(self, method: str, url: str, payload: bytes, raw: bool) -> Any:
        if raw:
            return payload
        if not payload:
            data: Any = None
        else:
            try:
                data = json.loads(payload)
            except ValueError as exc:
                raise CommunityError("The community service sent an unreadable answer.") from exc
        if method == "GET":
            self.last_read = ReadInfo(False, self._now(), "")
            if self._cache is not None:
                try:
                    self._cache.put_json(self._cache_key(url), {"data": data, "at": self._now()})
                except Exception:
                    pass
        return data

    @staticmethod
    def _error(status: int, payload: bytes) -> CommunityError:
        code, message, field_problems = "", "", {}
        try:
            doc = json.loads(payload) if payload else {}
        except ValueError:
            doc = {}
        err = doc.get("error") if isinstance(doc, dict) else None
        if isinstance(err, dict):
            code = str(err.get("code") or "")
            message = str(err.get("message") or "")
            if isinstance(err.get("fields"), dict):
                field_problems = {str(k): str(v) for k, v in err["fields"].items()}
        elif isinstance(err, str):
            message = err
        message = message[:500]
        if status == 403:
            return PermissionDenied(message or "You are not allowed to do that.")
        if status == 404:
            return NotFound(message or "Not found.")
        if status in (409, 410):
            return Conflict(message or "That is no longer possible.")
        if status in (400, 422):
            if code == "integrity":
                return IntegrityError(message or "The content does not match its checksum.")
            return ValidationError(message or "The service rejected the data.", field_problems)
        if status == 401:
            return NotSignedIn(message or "Sign in to the community service first.")
        return CommunityError(message or f"The community service refused the request (HTTP {status}).")

    @staticmethod
    def _items(answer: Any, cls: Any) -> list:
        items = answer.get("items") if isinstance(answer, dict) else answer
        if not isinstance(items, list):
            raise CommunityError("The community service sent an unexpected list.")
        return [cls.from_dict(i) for i in items if isinstance(i, Mapping)]

    def _mark(self, obj: Any, owner_field: str, flag: str) -> Any:
        identity = (self._load() or {}).get("identity") or {}
        if identity.get("id") and getattr(obj, owner_field, None) == identity["id"]:
            setattr(obj, flag, True)
        if hasattr(obj, "origin"):
            obj.origin = "remote"
        return obj

    def _listing(self, answer: Any) -> Listing:
        listing = self._mark(Listing.from_dict(answer or {}), "owner_id", "is_owner")
        me = ((self._load() or {}).get("identity") or {}).get("id")
        if me and not listing.my_status:
            listing.my_status = next((p.status for p in listing.participants if p.profile_id == me), "")
        return listing

    # ---- identity
    def sign_in_url(self) -> str:
        """Page to open in the browser; it ends by showing a one-time code for ``sign_in(code=...)``."""
        self._need_configured()
        return self._url("/auth/start", {"client": "poe2-multitool-linux"})

    def status(self) -> BackendStatus:
        if not self.configured:
            return BackendStatus("remote", False, False, None,
                                 "Not configured: no community service URL is set. The local profile is used.")
        session = self.session()
        if session:
            return BackendStatus("remote", True, True, session.identity,
                                 f"Signed in as {session.identity.name} at {self.base_url}.")
        data = self._load()
        if self._expired or (data and data.get("identity")):
            return BackendStatus("remote", True, False, None, "Your session expired. Sign in again.")
        return BackendStatus("remote", True, False, None, f"Not signed in at {self.base_url}.")

    def sign_in(self, *, code: str | None = None, token: str | None = None, refresh_token: str | None = None,
                expires_at: float | None = None, **_ignored: Any) -> Session:
        """Exchange a one-time ``code`` from ``sign_in_url()``, or adopt a ``token`` issued by the operator
        (it is checked with ``GET /v1/me`` before it is stored)."""
        self._need_configured()
        if code:
            answer = self._call("POST", "/auth/exchange", json_body={"code": code.strip()}, auth=False)
            if not isinstance(answer, dict):
                raise CommunityError("The service answered the sign-in with nothing usable.")
            data = self._adopt(answer)
        elif token:
            self._memory_session = {"token": token.strip(), "refresh_token": refresh_token,
                                    "expires_at": expires_at, "identity": None}
            self._expired = False
            try:
                answer = self._call("GET", "/me")
            except Exception:
                self._memory_session = None
                raise
            data = self._adopt({"token": token.strip(), "refresh_token": refresh_token, "expires_at": expires_at,
                                "identity": (answer or {}).get("identity") or answer})
        else:
            raise ValidationError("Sign-in needs the one-time code from the browser or an access token.")
        if not data.get("identity"):
            answer = self._call("GET", "/me")
            data["identity"] = (answer or {}).get("identity") or answer
            self._save(data)
        session = self.session()
        if session is None:
            raise CommunityError("The service did not return an identity for this sign-in.")
        return session

    def sign_out(self) -> None:
        data = self._load()
        if self.configured and data and data.get("token"):
            try:
                self._send("POST", self._url("/auth/logout"), b"{}", self._headers(data["token"]))
            except CommunityError:
                pass                                   # the local sign-out must always work
        self._expired = False
        self._save(None)

    def session(self) -> Session | None:
        if not self.configured:
            return None
        data = self._load()
        if not data or not data.get("token") or not isinstance(data.get("identity"), Mapping):
            return None
        expires = _num(data.get("expires_at"))
        if expires is not None and expires <= self._now() and not data.get("refresh_token"):
            return None
        return Session(Identity.from_dict(data["identity"]), "remote", expires)

    def identity(self) -> Identity:
        self._need_configured()
        self._token()
        session = self.session()
        if session is None:
            raise NotSignedIn("Sign in to the community service first.")
        return session.identity

    # ---- service board
    def create_listing(self, data: Mapping[str, Any], *, request_id: str | None = None) -> Listing:
        values = LocalBackend._listing_fields(data)             # same validation before anything is sent
        return self._listing(self._call("POST", "/listings", json_body=values, request_id=request_id))

    def update_listing(self, listing_id: str, changes: Mapping[str, Any]) -> Listing:
        return self._listing(self._call("PATCH", f"/listings/{listing_id}", json_body=dict(changes)))

    def get_listing(self, listing_id: str) -> Listing:
        return self._listing(self._call("GET", f"/listings/{listing_id}", auth="optional"))

    def list_listings(self, *, league: str | None = None, category: str | None = None,
                      status: str | None = "active", query: str = "", mine: bool = False,
                      joined: bool = False, limit: int = 100, offset: int = 0) -> list[Listing]:
        answer = self._call("GET", "/listings", auth=True if (mine or joined) else "optional",
                            params={"league": league, "category": category, "status": status, "q": query,
                                    "mine": mine, "joined": joined, "limit": limit, "offset": offset or None})
        items = answer.get("items") if isinstance(answer, dict) else answer
        if not isinstance(items, list):
            raise CommunityError("The community service sent an unexpected list.")
        return [self._listing(i) for i in items if isinstance(i, Mapping)]

    def join_listing(self, listing_id: str, *, note: str = "", contact: str = "",
                     request_id: str | None = None) -> Listing:
        return self._listing(self._call("POST", f"/listings/{listing_id}/join",
                                        json_body={"note": note, "contact": contact}, request_id=request_id))

    def leave_listing(self, listing_id: str) -> Listing:
        return self._listing(self._call("POST", f"/listings/{listing_id}/leave", json_body={}))

    def set_participant_status(self, listing_id: str, profile_id: str, status: str) -> Listing:
        if status not in ("confirmed", "removed"):
            raise ValidationError("status must be 'confirmed' or 'removed'", {"status": "invalid"})
        return self._listing(self._call("PUT", f"/listings/{listing_id}/participants/{profile_id}",
                                        json_body={"status": status}))

    def close_listing(self, listing_id: str, *, outcome: str = "completed") -> Listing:
        if outcome not in _CLOSED:
            raise ValidationError("outcome must be 'completed' or 'cancelled'", {"outcome": "invalid"})
        return self._listing(self._call("POST", f"/listings/{listing_id}/close", json_body={"outcome": outcome}))

    def listing_history(self, listing_id: str | None = None, *, limit: int = 200) -> list[ListingEvent]:
        path = f"/listings/{listing_id}/history" if listing_id else "/me/history"
        return self._items(self._call("GET", path, params={"limit": limit}), ListingEvent)

    def block(self, profile_id: str, *, name: str = "", reason: str = "") -> Block:
        return Block.from_dict(self._call("PUT", f"/blocks/{_need_id(profile_id)}",
                                          json_body={"name": name, "reason": reason}) or {})

    def unblock(self, profile_id: str) -> bool:
        try:
            self._call("DELETE", f"/blocks/{_need_id(profile_id)}")
        except NotFound:
            return False
        return True

    def blocked(self) -> list[Block]:
        return self._items(self._call("GET", "/blocks"), Block)

    # ---- player card
    def _card(self, answer: Any) -> PlayerCard:
        card = PlayerCard.from_dict(answer or {})
        me = ((self._load() or {}).get("identity") or {}).get("id")
        card.is_self = bool(me and card.profile_id == me)
        return card

    def player_card(self, profile_id: str | None = None) -> PlayerCard:
        if profile_id is None:
            return self._card(self._call("GET", "/players/me"))
        return self._card(self._call("GET", f"/players/{profile_id}", auth="optional"))

    def update_profile(self, *, name: str | None = None,
                       cosmetics: Mapping[str, str | None] | None = None) -> PlayerCard:
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if cosmetics is not None:
            body["cosmetics"] = dict(cosmetics)
        answer = self._call("PATCH", "/me", json_body=body)
        data = self._load()
        if name is not None and data and isinstance(data.get("identity"), dict) and isinstance(answer, dict):
            data["identity"]["name"] = answer.get("name", name)
            self._save(data)
        return self._card(answer)

    def claim_daily(self) -> DailyReward:
        return DailyReward.from_dict(self._call("POST", "/me/daily", json_body={},
                                                request_id=f"daily-{utc_day(self._now())}") or {})

    def shop_items(self) -> list[ShopItem]:
        return self._items(self._call("GET", "/shop", auth="optional"), ShopItem)

    def purchase(self, item_id: str, *, request_id: str | None = None) -> PlayerCard:
        return self._card(self._call("POST", f"/shop/{_need_id(item_id)}/purchase", json_body={},
                                     request_id=request_id))

    def leaderboard(self, kind: str = "xp", *, limit: int = 50) -> list[LeaderboardEntry]:
        if kind not in LEADERBOARD_KINDS:
            raise ValidationError(f"unknown leaderboard {kind!r}; use one of {', '.join(LEADERBOARD_KINDS)}")
        entries = self._items(self._call("GET", f"/leaderboards/{kind}", params={"limit": limit},
                                         auth="optional"), LeaderboardEntry)
        me = ((self._load() or {}).get("identity") or {}).get("id")
        for entry in entries:
            entry.is_self = bool(me and entry.profile_id == me)
        return entries

    # ---- hideouts
    def _hideout(self, answer: Any) -> HideoutTemplate:
        return self._mark(HideoutTemplate.from_dict(answer or {}), "owner_id", "is_owner")

    def list_hideouts(self, *, query: str = "", tag: str | None = None, mine: bool = False,
                      limit: int = 100, offset: int = 0) -> list[HideoutTemplate]:
        answer = self._call("GET", "/hideouts", auth=True if mine else "optional",
                            params={"q": query, "tag": tag, "mine": mine, "limit": limit, "offset": offset or None})
        items = answer.get("items") if isinstance(answer, dict) else answer
        if not isinstance(items, list):
            raise CommunityError("The community service sent an unexpected list.")
        return [self._hideout(i) for i in items if isinstance(i, Mapping)]

    def get_hideout(self, hideout_id: str) -> HideoutTemplate:
        return self._hideout(self._call("GET", f"/hideouts/{hideout_id}", auth="optional"))

    def hideout_content(self, hideout_id: str) -> bytes:
        template = self.get_hideout(hideout_id)
        content = self._call("GET", f"/hideouts/{hideout_id}/content", raw=True)
        if not template.sha256:
            raise IntegrityError(f"The service gave no checksum for \"{template.name}\"; the download was discarded.")
        if _sha256(content) != template.sha256.lower() or (template.size and len(content) != template.size):
            raise IntegrityError(f"The download of \"{template.name}\" is damaged (checksum mismatch). "
                                 "Nothing was saved; try again.")
        return content

    def publish_hideout(self, data: Mapping[str, Any], *, request_id: str | None = None) -> HideoutTemplate:
        values = LocalBackend._hideout_fields(data)
        content = values.pop("content")
        body = {**values, "content_base64": base64.b64encode(content).decode("ascii"),
                "sha256": _sha256(content), "size": len(content)}
        return self._hideout(self._call("POST", "/hideouts", json_body=body, request_id=request_id))

    def delete_hideout(self, hideout_id: str) -> None:
        self._call("DELETE", f"/hideouts/{hideout_id}")

    # ---- crafts
    def _craft(self, answer: Any) -> Craft:
        return self._mark(Craft.from_dict(answer or {}), "author_id", "is_author")

    def publish_craft(self, data: Mapping[str, Any], *, request_id: str | None = None) -> Craft:
        values = LocalBackend._craft_fields(data)
        body = {k: values[k] for k in ("title", "game_version", "league", "category", "notes",
                                       "parent_craft_id", "branched_from_step")}
        body.update(values["data"])
        return self._craft(self._call("POST", "/crafts", json_body=body, request_id=request_id))

    def update_craft(self, craft_id: str, changes: Mapping[str, Any]) -> Craft:
        return self._craft(self._call("PATCH", f"/crafts/{craft_id}", json_body=dict(changes)))

    def delete_craft(self, craft_id: str) -> None:
        self._call("DELETE", f"/crafts/{craft_id}")

    def get_craft(self, craft_id: str) -> Craft:
        return self._craft(self._call("GET", f"/crafts/{craft_id}", auth="optional"))

    def search_crafts(self, query: str = "", *, base: str | None = None, category: str | None = None,
                      author: str | None = None, mine: bool = False, sort: str = "recent",
                      limit: int = 50, offset: int = 0) -> list[Craft]:
        if sort not in ("recent", "rating", "title"):
            raise ValidationError("sort must be 'recent', 'rating' or 'title'")
        answer = self._call("GET", "/crafts", auth=True if mine else "optional",
                            params={"q": query, "base": base, "category": category, "author": author,
                                    "mine": mine, "sort": sort, "limit": limit, "offset": offset or None})
        items = answer.get("items") if isinstance(answer, dict) else answer
        if not isinstance(items, list):
            raise CommunityError("The community service sent an unexpected list.")
        return [self._craft(i) for i in items if isinstance(i, Mapping)]

    def rate_craft(self, craft_id: str, stars: int) -> Craft:
        if isinstance(stars, bool) or not isinstance(stars, int) or not 1 <= stars <= 5:
            raise ValidationError("A rating is 1 to 5 stars.", {"stars": "must be 1-5"})
        return self._craft(self._call("PUT", f"/crafts/{craft_id}/rating", json_body={"stars": stars}))

    # ---- runs
    def submit_run(self, data: Mapping[str, Any], *, request_id: str | None = None) -> SpeedrunEntry:
        values = LocalBackend._run_fields(data)
        return self._mark(SpeedrunEntry.from_dict(
            self._call("POST", "/runs", json_body=values, request_id=request_id) or {}), "runner_id", "is_self")

    def list_runs(self, *, league: str | None = None, route: str | None = None, category: str | None = None,
                  mine: bool = False, limit: int = 100) -> list[SpeedrunEntry]:
        answer = self._call("GET", "/runs", auth=True if mine else "optional",
                            params={"league": league, "route": route, "category": category, "mine": mine,
                                    "limit": limit})
        runs = self._items(answer, SpeedrunEntry)
        for index, run in enumerate(runs, 1):
            self._mark(run, "runner_id", "is_self")
            run.rank = run.rank or index
        return runs


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _remote_url_setting(settings: Any = None) -> str:
    url = ""
    try:
        if settings is None:
            settings = storage.get_settings().namespace(SETTINGS_NAMESPACE, dict(SETTINGS_DEFAULTS))
        url = settings.get_str("remote_url", "")
    except Exception:
        url = ""
    return (url or os.environ.get(ENV_REMOTE_URL, "")).strip()


def get_backend(db: sqlite3.Connection, *, settings: Any = None, secrets: Any = None,
                clock: Callable[[], float] = time.time) -> ServiceBackend:
    """The backend selected in settings: namespace ``community``, key ``backend`` = "local" (default) or
    "remote". "remote" without a URL still returns a RemoteBackend whose ``status().configured`` is False,
    so an account page can say so; pass ``ctx.db`` for ``db``."""
    try:
        if settings is None:
            settings = storage.get_settings().namespace(SETTINGS_NAMESPACE, dict(SETTINGS_DEFAULTS))
        choice = settings.get_str("backend", "local")
    except Exception:
        choice = "local"
    if choice == "remote":
        return RemoteBackend(_remote_url_setting(settings), secrets=secrets, clock=clock)
    return LocalBackend(db, clock=clock)
