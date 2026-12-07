"""Polite HTTP client for every network-backed tool (GTK-free, stdlib only).

What it gives you
-----------------
* ``get_json`` / ``get_text`` / ``get_bytes`` / ``post_json`` returning a :class:`Result`
  ``{data, fetched_at, stale, from_cache, source, error}``.
* A per-provider scheduler that honours ``Retry-After`` and the Path of Exile rate-limit headers
  (``X-Rate-Limit-Policy``, ``X-Rate-Limit-Rules``, ``X-Rate-Limit-<rule>``, ``X-Rate-Limit-<rule>-State``)
  by waiting *before* a request would break a rule instead of collecting 429s.
* Coalescing of identical in-flight requests, a disk cache in the XDG cache dir (TTL, ETag /
  If-None-Match revalidation, stale-on-error), bounded retries with backoff (5xx, timeouts, 429 only).
* ``POE2MT_OFFLINE=1`` (cache/fixtures only) and ``POE2MT_FIXTURES=<dir>`` replay for tests, plus
  ``POE2MT_RECORD=<dir>`` / :func:`record_fixture` to create fixtures.

Blocking: every call here blocks the calling thread. From GTK code run it through the async helper in
``core/ui.py``. Full API notes: ``docs/dev/net.md``.
"""
from __future__ import annotations

import base64
import contextlib
import email.utils
import hashlib
import http.client
import json
import math
import os
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

__all__ = [
    "USER_AGENT", "DEFAULT_TTL", "DEFAULT_TIMEOUT", "DEFAULT_RETRIES", "DEFAULT_MAX_WAIT",
    "NetError", "Offline", "RateLimited", "HttpError", "Timeout", "ConnectionFailed", "DecodeError",
    "InvalidUrl",
    "Result", "Client", "RateLimiter", "RateLimitInfo", "RuleWindow",
    "parse_rate_limit_headers", "parse_retry_after",
    "get_json", "get_text", "get_bytes", "post_json", "cached", "configure_provider",
    "default_client", "set_default_client", "is_offline", "cache_dir", "fixture_dirs",
    "cache_key", "canonical_json", "build_url", "fixture_path", "record_fixture",
]

USER_AGENT = "OpenExile/1.0"
DEFAULT_TTL = 300.0          # seconds a cached GET is served without touching the network
DEFAULT_TIMEOUT = 15.0       # seconds per socket operation (connect, each read)
DEFAULT_RETRIES = 2          # extra attempts after the first one
DEFAULT_MAX_WAIT = 30.0      # longest we sleep for a rate limit before raising RateLimited
DEFAULT_BACKOFF = 0.5        # first retry delay; doubles each retry, capped at BACKOFF_CAP
BACKOFF_CAP = 8.0
DEFAULT_429_WAIT = 5.0       # used when a 429 carries neither Retry-After nor a restriction time
MAX_BYTES = 64 * 1024 * 1024  # largest response body accepted (also after decompression)
MAX_BLOCK = 86400.0          # longest block a single Retry-After / restriction header can impose
MAX_ENDPOINTS = 2048         # learned endpoint -> policy mappings kept per provider
APP_DIR = "poe2-multitool"

_WINDOW_PAD = 0.05           # safety margin added to every rate-limit window, seconds
_UNSET: Any = object()
_TRUE = {"1", "true", "yes", "on"}
_KEPT_HEADERS = ("content-type", "etag", "last-modified", "cache-control", "expires", "date")


# --------------------------------------------------------------------------------------------- errors

class NetError(Exception):
    """Base class of everything this module raises."""


class Offline(NetError):
    """Offline/fixture mode is on and neither a cached copy nor a fixture exists for the request."""


class Timeout(NetError, TimeoutError):
    """The server did not answer within the timeout (after retries)."""


class ConnectionFailed(NetError):
    """DNS failure, refused/reset connection, TLS error... no HTTP response was received."""


class DecodeError(NetError):
    """The response arrived but was not valid JSON / could not be decompressed / was too large."""


class InvalidUrl(NetError, ValueError):
    """The URL is not an absolute ``http://`` or ``https://`` URL. Nothing was sent, cached or replayed."""


#: The one GGG host and the path prefixes the app may read: static item art (PNG) on the image CDN.
#: Everything else on GGG's domains (trade API, currency-exchange API, account pages) stays blocked.
STATIC_IMAGE_HOST = "web.poecdn.com"
STATIC_IMAGE_PREFIXES = ("/gen/image/", "/image/")


def is_static_image_url(url: str) -> bool:
    """True for an ``https://web.poecdn.com`` item-art URL (no query string, an image file name)."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    path = "/" + parts.path.lstrip("/")          # providers sometimes emit a doubled leading slash
    return (parts.scheme == "https" and (parts.hostname or "").lower().rstrip(".") == STATIC_IMAGE_HOST
            and parts.port in (None, 443) and not parts.query and not parts.username
            and path.startswith(STATIC_IMAGE_PREFIXES) and ".." not in path
            and path.lower().endswith((".png", ".webp", ".jpg", ".jpeg")))


def _check_remote_access(url: str, method: str = "GET") -> None:
    """GGG trade pages are browser destinations. This build has no registered API client.

    Exception: a plain GET of static item art (:func:`is_static_image_url`)."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    if any(host == domain or host.endswith("." + domain)
           for domain in ("pathofexile.com", "pathofexile2.com", "poecdn.com")):
        if method.upper() == "GET" and is_static_image_url(url):
            return
        raise InvalidUrl("Open the official website in your browser. Direct GGG requests are disabled.")


class _BrowserOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.has_header("Authorization") or req.data is not None:
            return None
        _check_remote_access(newurl, req.get_method())
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HttpError(NetError):
    """The server answered with an error status. 4xx are never retried (except 429 -> RateLimited)."""

    def __init__(self, status: int, url: str, body: bytes = b"", headers: Mapping[str, str] | None = None):
        self.status = status
        self.url = url
        self.body = body
        self.headers = dict(headers or {})
        detail = ""
        payload = self.json()
        if isinstance(payload, dict):                      # GGG style: {"error": {"code": 2, "message": "..."}}
            err = payload.get("error", payload.get("message"))
            if isinstance(err, dict):
                err = err.get("message")
            if isinstance(err, str) and err:
                detail = f": {err[:200]}"
        super().__init__(f"HTTP {status} for {url}{detail}")

    def json(self) -> Any:
        """The error body parsed as JSON, or None."""
        try:
            return json.loads(self.body)
        except (ValueError, TypeError):
            return None


class RateLimited(NetError):
    """A rate limit applies and waiting it out would exceed ``max_wait`` (or retries ran out).

    ``retry_after`` is seconds from when the exception was created; ``retry_at`` is the wall-clock
    epoch time at which a new attempt is expected to be allowed. ``status`` is 429 when the server
    said so, None when the local scheduler refused to send the request at all.
    """

    def __init__(self, retry_after: float, provider: str = "", policy: str | None = None,
                 status: int | None = None, url: str = ""):
        self.retry_after = max(0.0, float(retry_after))
        self.retry_at = time.time() + self.retry_after
        self.provider = provider
        self.policy = policy
        self.status = status
        self.url = url
        where = provider + (f" [{policy}]" if policy else "")
        super().__init__(f"Rate limited by {where or 'server'}; retry in {self.retry_after:.0f}s")


# --------------------------------------------------------------------------------------------- result

@dataclass
class Result:
    """Outcome of a request. ``data`` is the decoded payload (JSON value, str or bytes).

    * ``fetched_at``  wall-clock epoch seconds when the data was last confirmed by the server
      (download or 304 revalidation; for fixtures, when the fixture was recorded).
    * ``from_cache``  True when the payload came from the disk cache (fresh, revalidated or stale).
    * ``stale``       True when the payload is older than the requested TTL and could not be refreshed.
    * ``source``      "network", "cache" or "fixture".
    * ``error``       the NetError that prevented a refresh (only with stale/offline results), else None.
    Treat ``data`` as read-only: coalesced callers share the same object.
    """
    data: Any
    fetched_at: float
    stale: bool = False
    from_cache: bool = False
    source: str = "network"
    error: NetError | None = None
    status: int = 200
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """True when the data is as fresh as was asked for (no refresh error)."""
        return self.error is None and not self.stale

    @property
    def age(self) -> float:
        """Seconds since ``fetched_at`` (never negative)."""
        return max(0.0, time.time() - self.fetched_at)

    @property
    def etag(self) -> str | None:
        return self.headers.get("etag")

    def age_text(self) -> str:
        """Human label for UI: "just now", "4 min ago", "3 h ago", "2 days ago"."""
        age = self.age
        if age < 60:
            return "just now"
        if age < 3600:
            return f"{int(age // 60)} min ago"
        if age < 2 * 86400:
            return f"{int(age // 3600)} h ago"
        return f"{int(age // 86400)} days ago"


# --------------------------------------------------------------------------- rate-limit header parsing

@dataclass(frozen=True)
class RuleWindow:
    """One ``hits:period:restriction`` triple of a rule plus its current state.

    ``limit`` hits are allowed per ``period`` seconds; breaking it locks you out for ``restriction``
    seconds. ``hits`` is the server's current count in the period and ``active`` the remaining
    lock-out in seconds (0 when not restricted).
    """
    limit: int
    period: int
    restriction: int
    hits: int = 0
    active: int = 0


@dataclass(frozen=True)
class RateLimitInfo:
    policy: str | None
    rules: dict[str, tuple[RuleWindow, ...]]
    retry_after: float | None

    @property
    def restricted_for(self) -> float:
        """Longest active restriction reported in the state headers, seconds."""
        return float(max((w.active for ws in self.rules.values() for w in ws), default=0))


def _triples(value: str | None) -> list[tuple[int, int, int]]:
    out = []
    for part in (value or "").split(","):
        bits = part.strip().split(":")
        if len(bits) != 3:
            continue
        try:
            out.append((int(bits[0]), int(bits[1]), int(bits[2])))
        except ValueError:
            continue
    return out


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """``Retry-After`` as seconds: accepts delta-seconds or an HTTP-date. None when absent/invalid.

    The result is clamped to ``0 .. MAX_BLOCK`` (one day) so a broken header cannot block forever.
    """
    if value is None:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        pass
    else:                                   # "inf"/"nan" parse as floats but are not usable waits
        return min(MAX_BLOCK, max(0.0, seconds)) if math.isfinite(seconds) else None
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    try:
        return min(MAX_BLOCK, max(0.0, when.timestamp() - (time.time() if now is None else now)))
    except (OverflowError, OSError, ValueError):
        return None


def parse_rate_limit_headers(headers: Mapping[str, str]) -> RateLimitInfo:
    """Parse Path of Exile style rate-limit headers (header names are case-insensitive).

    ``X-Rate-Limit-Policy: trade-search-request-limit``, ``X-Rate-Limit-Rules: Ip,Account``, then per
    rule ``X-Rate-Limit-Ip: 5:10:60,15:60:300`` (max hits : period s : restriction s) and
    ``X-Rate-Limit-Ip-State: 1:10:0,1:60:0`` (current hits : period s : active restriction s).
    """
    h = {str(k).lower(): str(v) for k, v in headers.items()}
    rules: dict[str, tuple[RuleWindow, ...]] = {}
    for rule in (r.strip() for r in h.get("x-rate-limit-rules", "").split(",")):
        if not rule:
            continue
        limits = _triples(h.get(f"x-rate-limit-{rule.lower()}"))
        states = _triples(h.get(f"x-rate-limit-{rule.lower()}-state"))
        by_period = {period: (hits, active) for hits, period, active in states}
        windows = []
        for limit, period, restriction in limits:
            hits, active = by_period.get(period, (0, 0))       # state is matched by period
            windows.append(RuleWindow(limit, period, restriction, hits, active))
        if windows:
            rules[rule] = tuple(windows)
    policy = h.get("x-rate-limit-policy", "").strip() or None
    return RateLimitInfo(policy, rules, parse_retry_after(h.get("retry-after")))


# ------------------------------------------------------------------------------------------ scheduler

class _Window:
    __slots__ = ("limit", "period", "restriction", "stamps")

    def __init__(self, limit: int, period: float, restriction: float):
        self.limit, self.period, self.restriction = limit, period, restriction
        self.stamps: list[list] = []          # [time, in_flight]

    def prune(self, now: float) -> None:
        horizon = now - self.period - _WINDOW_PAD
        self.stamps = [s for s in self.stamps if s[1] or s[0] > horizon]


class _Policy:
    def __init__(self, name: str):
        self.name = name
        self.windows: dict[tuple[str, int], _Window] = {}
        self.blocked_until = float("-inf")


class _Provider:
    def __init__(self, name: str):
        self.name = name
        self.min_interval = 0.0
        self.max_concurrent = 4
        self.active = 0
        self.last_start = float("-inf")
        self.blocked_until = float("-inf")
        self.policies: dict[str, _Policy] = {}
        self.endpoints: dict[str, str | None] = {}     # endpoint key -> policy name (None = no policy)
        self.probing: set[str] = set()

    def lookup(self, exact: str, parent: str) -> tuple[bool, _Policy | None]:
        for key in (exact, parent):
            if key in self.endpoints:
                name = self.endpoints[key]
                return True, self.policies.get(name) if name else None
        return False, None


@dataclass
class _Ticket:
    provider: str
    exact: str
    parent: str
    stamps: list
    probe: bool


def _endpoint_keys(method: str, url: str) -> tuple[str, str]:
    path = urllib.parse.urlsplit(url).path.rstrip("/") or "/"
    parent = path.rsplit("/", 1)[0]
    if not parent:                       # top-level paths have no meaningful directory to share
        return f"{method} {path}", f"{method} {path}"
    return f"{method} {path}", f"{method} {parent}/*"


class RateLimiter:
    """Per-provider request scheduler. Thread-safe; one instance is shared by a :class:`Client`.

    A "provider" is a name callers choose (default: the URL host). For each provider it tracks

    * a hard block (``Retry-After`` on 429/503),
    * optional ``min_interval`` between request starts and ``max_concurrent`` in-flight requests,
    * every rate-limit *policy* the server announced, with one sliding window per rule and period.

    Which policy an endpoint belongs to is learned from responses (per exact path and per parent
    directory, e.g. ``POST /api/trade2/search/poe2/*``). The first request to a not-yet-seen
    endpoint directory goes alone ("probe") so a burst cannot outrun limits we have not read yet.

    Window accounting is deliberately pessimistic: our own hits are stamped when the response
    arrives, and hits the server reports that we cannot account for are assumed to be brand new.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._cond = threading.Condition()
        self._providers: dict[str, _Provider] = {}

    def _provider(self, name: str) -> _Provider:
        prov = self._providers.get(name)
        if prov is None:
            prov = self._providers[name] = _Provider(name)
        return prov

    def configure(self, provider: str, *, min_interval: float | None = None,
                  max_concurrent: int | None = None) -> None:
        """Set a minimum spacing between request starts and/or a concurrency cap for a provider."""
        with self._cond:
            prov = self._provider(provider)
            if min_interval is not None:
                prov.min_interval = max(0.0, float(min_interval))
            if max_concurrent is not None:
                prov.max_concurrent = max(1, int(max_concurrent))
            self._cond.notify_all()

    @staticmethod
    def _delay(prov: _Provider, policy: _Policy | None, now: float) -> float:
        delay = prov.blocked_until - now
        if prov.min_interval:
            delay = max(delay, prov.last_start + prov.min_interval - now)
        if policy is not None:
            delay = max(delay, policy.blocked_until - now)
            for window in policy.windows.values():
                window.prune(now)
                if window.limit > 0 and len(window.stamps) >= window.limit:
                    times = sorted(s[0] for s in window.stamps)
                    free_at = times[len(times) - window.limit] + window.period + _WINDOW_PAD
                    delay = max(delay, free_at - now)
        return delay

    def wait_time(self, provider: str, method: str, url: str) -> float:
        """Seconds until a request to this endpoint would be allowed to start (0 = now)."""
        exact, parent = _endpoint_keys(method.upper(), url)
        with self._cond:
            prov = self._provider(provider)
            _, policy = prov.lookup(exact, parent)
            return max(0.0, self._delay(prov, policy, self._clock()))

    def acquire(self, provider: str, method: str, url: str, max_wait: float | None = DEFAULT_MAX_WAIT) -> _Ticket:
        """Block until the request may be sent; raise :class:`RateLimited` if that needs > max_wait."""
        method = method.upper()
        exact, parent = _endpoint_keys(method, url)
        with self._cond:
            prov = self._provider(provider)
            start = self._clock()
            while True:
                now = self._clock()
                known, policy = prov.lookup(exact, parent)
                if prov.active >= prov.max_concurrent or (not known and parent in prov.probing):
                    self._cond.wait(0.5)
                    continue
                delay = self._delay(prov, policy, now)
                if delay <= 0:
                    break
                if max_wait is not None and (now - start) + delay > max_wait:
                    raise RateLimited(delay, provider, policy.name if policy else None, None, url)
                self._cond.wait(delay)
            prov.active += 1
            prov.last_start = now
            stamps = []
            if policy is not None:
                for window in policy.windows.values():
                    stamp = [now, True]
                    window.stamps.append(stamp)
                    stamps.append(stamp)
            if not known:
                prov.probing.add(parent)
            return _Ticket(provider, exact, parent, stamps, not known)

    def release(self, ticket: _Ticket, status: int | None = None,
                headers: Mapping[str, str] | None = None) -> RateLimitInfo | None:
        """Report the outcome of a request. ``headers=None`` means no HTTP response was received."""
        info = None
        with self._cond:
            prov = self._provider(ticket.provider)
            now = self._clock()
            prov.active = max(0, prov.active - 1)
            for stamp in ticket.stamps:
                stamp[0], stamp[1] = now, False
            if ticket.probe:
                prov.probing.discard(ticket.parent)
            if headers is not None:
                info = parse_rate_limit_headers(headers)
                policy = None
                if info.policy:
                    policy = prov.policies.get(info.policy)
                    if policy is None:
                        policy = prov.policies[info.policy] = _Policy(info.policy)
                    self._sync(policy, info, now, counted=bool(ticket.stamps))
                    prov.endpoints[ticket.exact] = prov.endpoints[ticket.parent] = info.policy
                else:
                    prov.endpoints.setdefault(ticket.exact, None)
                    prov.endpoints.setdefault(ticket.parent, None)
                target = policy if policy is not None else prov
                if status == 429 or (status == 503 and info.retry_after):
                    wait = min(MAX_BLOCK, info.retry_after or info.restricted_for or DEFAULT_429_WAIT)
                    target.blocked_until = max(target.blocked_until, now + wait)
                elif info.restricted_for > 0 and policy is not None:
                    policy.blocked_until = max(policy.blocked_until, now + min(MAX_BLOCK, info.restricted_for))
                if len(prov.endpoints) > MAX_ENDPOINTS:        # e.g. thousands of distinct fetch ids
                    for old_key in [k for k in prov.endpoints if not k.endswith("/*")][:MAX_ENDPOINTS // 2]:
                        del prov.endpoints[old_key]
            self._cond.notify_all()
        return info

    @staticmethod
    def _sync(policy: _Policy, info: RateLimitInfo, now: float, counted: bool = True) -> None:
        # ``counted`` False: this request was sent before we knew its policy, so it has no stamp yet.
        seen = set()
        for rule, windows in info.rules.items():
            for rw in windows:
                key = (rule.lower(), rw.period)
                seen.add(key)
                window = policy.windows.get(key)
                if window is None:
                    window = policy.windows[key] = _Window(rw.limit, rw.period, rw.restriction)
                window.limit, window.restriction = rw.limit, rw.restriction
                window.prune(now)
                for _ in range(max(rw.hits, len(window.stamps) + (0 if counted else 1)) - len(window.stamps)):
                    window.stamps.append([now, False])
        for key in [k for k in policy.windows if k not in seen]:
            del policy.windows[key]

    def snapshot(self, provider: str) -> dict:
        """Diagnostic view: ``{"blocked_for", "active", "policies": {name: {"blocked_for", "windows": [...]}}}``."""
        with self._cond:
            prov = self._provider(provider)
            now = self._clock()
            policies = {}
            for name, policy in prov.policies.items():
                rows = []
                for (rule, period), window in sorted(policy.windows.items()):
                    window.prune(now)
                    rows.append({"rule": rule, "limit": window.limit, "period": period,
                                 "restriction": window.restriction, "used": len(window.stamps)})
                policies[name] = {"blocked_for": max(0.0, policy.blocked_until - now), "windows": rows}
            return {"blocked_for": max(0.0, prov.blocked_until - now), "active": prov.active,
                    "min_interval": prov.min_interval, "max_concurrent": prov.max_concurrent,
                    "policies": policies, "endpoints": dict(prov.endpoints)}


# ---------------------------------------------------------------------------- keys, paths, environment

def is_offline() -> bool:
    """True when the environment forces offline mode (``POE2MT_OFFLINE=1``)."""
    return os.environ.get("POE2MT_OFFLINE", "").strip().lower() in _TRUE


def cache_dir() -> Path:
    """``$POE2MT_CACHE_DIR`` or ``$XDG_CACHE_HOME/poe2-multitool/http`` (default ``~/.cache/...``)."""
    override = os.environ.get("POE2MT_CACHE_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / APP_DIR / "http"


def fixture_dirs() -> list[Path]:
    """Directories listed in ``POE2MT_FIXTURES`` (``os.pathsep`` separated); empty = replay off."""
    raw = os.environ.get("POE2MT_FIXTURES", "")
    return [Path(p) for p in raw.split(os.pathsep) if p.strip()]


def canonical_json(payload: Any) -> bytes:
    """The exact bytes ``post_json`` sends: compact, key-sorted UTF-8 (so equal payloads share a key)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


_UNSAFE_URL_CHARS = re.compile(r"[^\x21-\x7e]")


def build_url(url: str, params: Mapping[str, Any] | None = None) -> str:
    """The URL exactly as it is requested, cached and used for fixture names.

    Query parameters are appended (None values dropped, lists repeated, values URL-encoded), a
    ``#fragment`` is dropped, surrounding whitespace is stripped, and spaces / non-ASCII characters
    left in the URL are percent-encoded as UTF-8 (an international host name becomes punycode).
    Existing ``%xx`` escapes are kept as they are, so the function is idempotent.
    """
    url = str(url).strip().split("#", 1)[0]
    pairs = [(k, v) for k, v in (params or {}).items() if v is not None]
    if pairs:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(pairs, doseq=True)}"
    if _UNSAFE_URL_CHARS.search(url):
        head, sep, rest = url.partition("://")
        if sep:
            cut = min((i for i in (rest.find(c) for c in "/?") if i >= 0), default=len(rest))
            host, tail = rest[:cut], rest[cut:]
            if not host.isascii():
                userinfo, at, hostport = host.rpartition("@")
                with contextlib.suppress(UnicodeError):
                    host = userinfo + at + hostport.encode("idna").decode("ascii")
            url = head + sep + host + tail
        url = _UNSAFE_URL_CHARS.sub(lambda m: urllib.parse.quote(m.group(0), safe=""), url)
    return url


def _check_url(url: str) -> None:
    try:
        parts = urllib.parse.urlsplit(url)
        valid = parts.scheme.lower() in ("http", "https") and bool(parts.hostname)
        parts.port                                    # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        valid = False
    if not valid:
        raise InvalidUrl(f"not an absolute http(s) URL: {url!r}")


def cache_key(method: str, url: str, body: bytes | None = None, vary: str | None = None) -> str:
    """sha256 over method + URL + request body (+ optional ``vary`` text, e.g. an account name).

    ``url`` must be the final URL as :func:`build_url` returns it (query included).
    """
    digest = hashlib.sha256()
    digest.update(method.upper().encode())
    digest.update(b"\n")
    digest.update(url.encode("utf-8"))
    digest.update(b"\n")
    digest.update(body or b"")
    if vary:
        digest.update(b"\n" + vary.encode("utf-8"))
    return digest.hexdigest()


def fixture_path(directory: str | os.PathLike, method: str, url: str, body: bytes | None = None,
                 vary: str | None = None) -> Path:
    """File a fixture for this request lives in: ``<host-path-slug>-<key[:16]>.json``."""
    parts = urllib.parse.urlsplit(url)
    slug = re.sub(r"[^a-z0-9]+", "-", f"{parts.netloc}{parts.path}".lower()).strip("-")[:60] or "request"
    return Path(directory) / f"{slug}-{cache_key(method, url, body, vary)[:16]}.json"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def record_fixture(directory: str | os.PathLike, method: str, url: str, data: Any, *,
                   params: Mapping[str, Any] | None = None, payload: Any = None, body: bytes | None = None,
                   status: int = 200, headers: Mapping[str, str] | None = None,
                   fetched_at: float | None = None, vary: str | None = None) -> Path:
    """Write a replay fixture by hand (e.g. from a response you captured with curl).

    ``data`` is the response: bytes are stored as JSON when they parse as JSON, else text, else
    base64; any other value is stored as JSON. For POST pass the request ``payload`` (as given to
    ``post_json``) or raw ``body`` so the key matches. Returns the fixture path.
    """
    method = method.upper()
    url = build_url(url, params)
    if payload is not None:
        body = canonical_json(payload)
    doc: dict[str, Any] = {
        "method": method, "url": url,
        "body_sha256": hashlib.sha256(body).hexdigest() if body else None,
        "status": int(status),
        "headers": {str(k).lower(): str(v) for k, v in (headers or {}).items()},
        "fetched_at": float(time.time() if fetched_at is None else fetched_at),
    }
    doc["fetched_at_iso"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(doc["fetched_at"]))
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        try:
            doc["json"] = json.loads(raw)
        except ValueError:
            try:
                doc["text"] = raw.decode("utf-8")
            except UnicodeDecodeError:
                doc["base64"] = base64.b64encode(raw).decode("ascii")
    else:
        doc["json"] = data
    path = fixture_path(directory, method, url, body, vary)
    _atomic_write(path, json.dumps(doc, indent=1, ensure_ascii=False).encode("utf-8"))
    return path


def _load_fixture(path: Path) -> tuple[dict, bytes] | None:
    try:
        doc = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    if "json" in doc:
        raw = json.dumps(doc["json"], ensure_ascii=False).encode("utf-8")
    elif "text" in doc:
        raw = str(doc["text"]).encode("utf-8")
    elif "base64" in doc:
        try:
            raw = base64.b64decode(doc["base64"])
        except ValueError:
            return None
    else:
        return None
    return doc, raw


def _decode(kind: str, raw: bytes, headers: Mapping[str, str]) -> Any:
    if kind == "bytes":
        return raw
    if kind == "json":
        try:
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise DecodeError(f"response is not valid JSON: {exc}") from None
    match = re.search(r"charset=\"?([\w.:-]+)", headers.get("content-type", ""), re.I)
    try:
        return raw.decode(match.group(1) if match else "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _decode_response(kind: str, raw: bytes, headers: Mapping[str, str], status: int) -> Any:
    """Like :func:`_decode`, but "204 No Content" / "205" with an empty body is ``None`` for JSON."""
    if kind == "json" and status in (204, 205) and not raw.strip():
        return None
    return _decode(kind, raw, headers)


def _inflate(raw: bytes, wbits: int) -> bytes:
    """Decompress at most MAX_BYTES + 1 bytes, so a tiny "zip bomb" cannot exhaust memory."""
    inflater = zlib.decompressobj(wbits)
    out = inflater.decompress(raw, MAX_BYTES + 1)
    if not inflater.eof and len(out) <= MAX_BYTES:
        raise EOFError("compressed data ended before the end-of-stream marker")
    return out


# ---------------------------------------------------------------------------------------- disk cache

_CACHE_NAME = re.compile(r"[0-9a-f]{64}")

@dataclass
class _Entry:
    raw: bytes
    fetched_at: float
    headers: dict[str, str]
    status: int = 200


class _DiskCache:
    """``<dir>/<key[:2]>/<key>.json`` (metadata) + ``.bin`` (body); writes are atomic renames."""

    def __init__(self, directory: Callable[[], Path]):
        self._dir = directory

    def _paths(self, key: str) -> tuple[Path, Path]:
        base = self._dir() / key[:2]
        return base / f"{key}.json", base / f"{key}.bin"

    def get(self, key: str) -> _Entry | None:
        meta_path, body_path = self._paths(key)
        try:
            meta = json.loads(meta_path.read_bytes())
            raw = body_path.read_bytes()
            if meta["size"] != len(raw):
                return None
            return _Entry(raw, float(meta["fetched_at"]), dict(meta.get("headers") or {}), int(meta.get("status", 200)))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def put(self, key: str, method: str, url: str, entry: _Entry) -> None:
        meta_path, body_path = self._paths(key)
        meta = {"method": method, "url": url, "status": entry.status, "fetched_at": entry.fetched_at,
                "size": len(entry.raw), "headers": entry.headers}
        try:
            _atomic_write(body_path, entry.raw)
            _atomic_write(meta_path, json.dumps(meta).encode("utf-8"))
        except OSError:
            pass                                    # a read-only or full disk must never break a fetch

    def clear(self) -> int:
        return self.prune(max_age=-1.0)

    @staticmethod
    def _ours(path: Path) -> bool:
        return bool(_CACHE_NAME.fullmatch(path.stem)) and path.parent.name == path.stem[:2]

    def prune(self, max_age: float | None = 30 * 86400, max_bytes: int | None = None, now: float | None = None) -> int:
        """Delete entries older than ``max_age`` seconds, then oldest-first until under ``max_bytes``."""
        now = time.time() if now is None else now
        rows = []
        root = self._dir()
        # Only ever touch files this cache wrote (<2 hex>/<64 hex>.json|.bin): the directory can be
        # user-chosen through POE2MT_CACHE_DIR and may hold unrelated files.
        for body_path in root.glob("*/*.bin") if root.is_dir() else ():
            if not self._ours(body_path) or body_path.with_suffix(".json").exists():
                continue
            try:                                             # body without metadata: interrupted write
                orphaned_for = time.time() - body_path.stat().st_mtime
            except OSError:
                continue
            if (max_age is not None and max_age < 0) or orphaned_for > 3600:
                with contextlib.suppress(OSError):
                    body_path.unlink()
        for meta_path in root.glob("*/*.json") if root.is_dir() else ():
            if not self._ours(meta_path):
                continue
            body_path = meta_path.with_suffix(".bin")
            try:
                fetched = float(json.loads(meta_path.read_bytes())["fetched_at"])
                size = body_path.stat().st_size
            except (OSError, ValueError, KeyError, TypeError):
                fetched, size = float("-inf"), 0
            rows.append((fetched, size, meta_path, body_path))
        rows.sort(key=lambda r: r[0], reverse=True)          # newest first
        removed, kept_bytes = 0, 0
        for fetched, size, meta_path, body_path in rows:
            too_old = max_age is not None and now - fetched > max_age
            too_big = max_bytes is not None and kept_bytes + size > max_bytes
            if too_old or too_big:
                for path in (meta_path, body_path):
                    with contextlib.suppress(OSError):
                        path.unlink()
                removed += 1
            else:
                kept_bytes += size
        return removed


# -------------------------------------------------------------------------------------------- client

class _Flight:
    __slots__ = ("done", "result", "exc")

    def __init__(self):
        self.done = threading.Event()
        self.result: Result | None = None
        self.exc: BaseException | None = None


class Client:
    """Thread-safe HTTP client. Most code uses the module-level functions (one shared default client).

    Constructor arguments left at None follow the environment *at call time*:
    ``cache_dir`` -> :func:`cache_dir`, ``fixtures`` -> ``POE2MT_FIXTURES``, ``record_dir`` ->
    ``POE2MT_RECORD``, ``offline`` -> ``POE2MT_OFFLINE``, ``user_agent`` -> ``POE2MT_USER_AGENT``
    or :data:`USER_AGENT`.
    """

    def __init__(self, *, cache_dir: str | os.PathLike | None = None,
                 fixtures: str | os.PathLike | list | None = None,
                 record_dir: str | os.PathLike | None = None, offline: bool | None = None,
                 user_agent: str | None = None, timeout: float = DEFAULT_TIMEOUT,
                 retries: int = DEFAULT_RETRIES, backoff: float = DEFAULT_BACKOFF,
                 max_wait: float | None = DEFAULT_MAX_WAIT, limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        if fixtures is None:
            self._fixtures = None
        elif isinstance(fixtures, (str, os.PathLike)):
            self._fixtures = [Path(fixtures)]
        else:
            self._fixtures = [Path(p) for p in fixtures]
        self._record_dir = Path(record_dir) if record_dir is not None else None
        self.offline = offline            # None = follow POE2MT_OFFLINE; set True/False for a UI switch
        self.user_agent = user_agent
        self.timeout, self.retries, self.backoff, self.max_wait = timeout, retries, backoff, max_wait
        self.limiter = limiter or RateLimiter()
        self.cache = _DiskCache(lambda: self._cache_dir or globals()["cache_dir"]())
        self._sleep = sleep
        self._opener = urllib.request.build_opener(_BrowserOnlyRedirect())
        self._flights: dict[tuple[str, str], _Flight] = {}
        self._lock = threading.Lock()
        self.stats = {"network": 0, "cache_hits": 0, "revalidated": 0, "coalesced": 0, "retries": 0,
                      "stale": 0, "fixtures": 0}

    # ---- configuration helpers
    def _count(self, name: str) -> None:
        with self._lock:
            self.stats[name] += 1

    def is_offline(self) -> bool:
        return is_offline() if self.offline is None else bool(self.offline)

    def _fixture_dirs(self) -> list[Path]:
        return fixture_dirs() if self._fixtures is None else self._fixtures

    def _recording_dir(self) -> Path | None:
        if self._record_dir is not None:
            return self._record_dir
        env = os.environ.get("POE2MT_RECORD", "").strip()
        return Path(env) if env else None

    def configure_provider(self, provider: str, *, min_interval: float | None = None,
                           max_concurrent: int | None = None) -> None:
        """See :meth:`RateLimiter.configure`."""
        self.limiter.configure(provider, min_interval=min_interval, max_concurrent=max_concurrent)

    @contextlib.contextmanager
    def record(self, directory: str | os.PathLike) -> Iterator[Path]:
        """Context manager: every successful network response inside is also saved as a fixture."""
        previous, self._record_dir = self._record_dir, Path(directory)
        try:
            yield self._record_dir
        finally:
            self._record_dir = previous

    # ---- public verbs
    def get_json(self, url: str, **kw) -> Result:
        """GET and parse JSON. Keyword arguments: see :meth:`request`."""
        return self.request("GET", url, kind="json", **kw)

    def get_text(self, url: str, **kw) -> Result:
        """GET and decode as text (charset from Content-Type, default UTF-8)."""
        return self.request("GET", url, kind="text", **kw)

    def get_bytes(self, url: str, **kw) -> Result:
        """GET raw bytes (images, archives)."""
        return self.request("GET", url, kind="bytes", **kw)

    def post_json(self, url: str, payload: Any, **kw) -> Result:
        """POST ``payload`` as JSON and parse the JSON reply. Not cached unless ``ttl`` is given."""
        kw.setdefault("ttl", None)
        headers = {"Content-Type": "application/json", **(kw.pop("headers", None) or {})}
        return self.request("POST", url, body=canonical_json(payload), kind="json", headers=headers, **kw)

    def cached(self, url: str, *, method: str = "GET", params: Mapping[str, Any] | None = None,
               payload: Any = None, body: bytes | None = None, kind: str = "json",
               ttl: float | None = DEFAULT_TTL, vary: str | None = None) -> Result | None:
        """The cached copy of a request without touching the network (None when there is none).

        Handy for painting the last good data immediately while a refresh runs.
        """
        url = build_url(url, params)
        if payload is not None:
            body = canonical_json(payload)
        entry = self.cache.get(cache_key(method, url, body, vary))
        return self._from_entry(entry, kind, url, ttl) if entry else None

    def request(self, method: str, url: str, *, params: Mapping[str, Any] | None = None,
                body: bytes | None = None, headers: Mapping[str, str] | None = None, kind: str = "json",
                provider: str | None = None, ttl: float | None = DEFAULT_TTL, force: bool = False,
                stale_on_error: bool = True, timeout: float | None = None, retries: int | None = None,
                max_wait: Any = _UNSET, vary: str | None = None) -> Result:
        """Perform a request through fixtures -> cache -> scheduler -> network.

        * ``params``   query parameters appended to ``url``.
        * ``kind``     "json", "text" or "bytes" - how ``Result.data`` is decoded.
        * ``provider`` scheduler bucket; default is the URL host. Use one name for hosts sharing limits.
        * ``ttl``      seconds a cached copy counts as fresh. ``0`` = always revalidate but keep a copy
          for ETag and stale-on-error. ``None`` = no cache read or write at all.
        * ``force``    skip the freshness check (a "Refresh" button); the cache is still updated/used as fallback.
        * ``stale_on_error`` return the cached copy (``stale=True``, ``error`` set) when the refresh fails.
        * ``timeout``/``retries``/``max_wait`` override the client defaults for this call
          (``max_wait=None`` waits for rate limits as long as needed).
        * ``vary``     extra text mixed into the cache key (headers are *not* part of the key).

        Raises Offline, RateLimited, HttpError, Timeout, ConnectionFailed or DecodeError (all NetError)
        when no data at all can be returned.
        """
        method = method.upper()
        if kind not in ("json", "text", "bytes"):
            raise ValueError(f"unknown kind {kind!r}")
        url = build_url(url, params)
        _check_url(url)
        key = cache_key(method, url, body, vary)
        recording = self._recording_dir()

        fixtures = self._fixture_dirs()
        if fixtures:
            hit = self._from_fixture(fixtures, method, url, body, vary, kind)
            if hit is not None:
                return hit
            if recording is None:
                raise Offline(f"no fixture for {method} {url} in {os.pathsep.join(map(str, fixtures))} "
                              f"(expected file {fixture_path(fixtures[0], method, url, body, vary).name})")

        entry = self.cache.get(key) if ttl is not None else None
        if entry is not None and not force:
            cached_result = self._from_entry(entry, kind, url, ttl)
            if cached_result is None:
                entry = None                                     # undecodable: treat as a miss
            elif not cached_result.stale:
                self._count("cache_hits")
                return cached_result

        if self.is_offline():
            if entry is not None:
                result = self._from_entry(entry, kind, url, ttl)
                if result is not None:
                    result.error = Offline("offline: showing cached data") if result.stale else None
                    self._count("cache_hits")
                    return result
            raise Offline(f"offline: no cached copy of {method} {url}")

        flight_key = (key, kind)
        with self._lock:
            flight = self._flights.get(flight_key)
            leader = flight is None
            if leader:
                flight = self._flights[flight_key] = _Flight()
        if not leader:
            self._count("coalesced")
            flight.done.wait()
            if flight.exc is not None:
                raise flight.exc
            return replace(flight.result)
        try:
            if ttl is not None and not force:
                # An identical flight may have landed between our cache check and taking the lead.
                latest = self.cache.get(key)
                if latest is not None and (entry is None or latest.fetched_at > entry.fetched_at):
                    fresh = self._from_entry(latest, kind, url, ttl)
                    if fresh is not None:
                        entry = latest
                        if not fresh.stale:
                            self._count("cache_hits")
                            flight.result = fresh
                            return fresh
            try:
                result = self._network(method, url, body, headers, kind, key, entry, vary, recording,
                                       provider or urllib.parse.urlsplit(url).netloc.lower(),
                                       self.timeout if timeout is None else timeout,
                                       self.retries if retries is None else retries,
                                       self.max_wait if max_wait is _UNSET else max_wait,
                                       ttl is not None)
            except NetError as exc:
                result = self._from_entry(entry, kind, url, ttl) if (stale_on_error and entry) else None
                if result is None:
                    raise
                result.stale, result.error = True, exc
                self._count("stale")
            flight.result = result
            return result
        except BaseException as exc:
            flight.exc = exc
            raise
        finally:
            with self._lock:
                self._flights.pop(flight_key, None)
            flight.done.set()

    # ---- internals
    def _from_entry(self, entry: _Entry, kind: str, url: str, ttl: float | None) -> Result | None:
        try:
            data = _decode(kind, entry.raw, entry.headers)
        except DecodeError:
            return None
        age = max(0.0, time.time() - entry.fetched_at)
        return Result(data, entry.fetched_at, stale=ttl is None or age > ttl, from_cache=True, source="cache",
                      status=entry.status, url=url, headers=dict(entry.headers))

    def _from_fixture(self, dirs: list[Path], method: str, url: str, body: bytes | None,
                      vary: str | None, kind: str) -> Result | None:
        for directory in dirs:
            loaded = _load_fixture(fixture_path(directory, method, url, body, vary))
            if loaded is None:
                continue
            doc, raw = loaded
            headers = {str(k).lower(): str(v) for k, v in (doc.get("headers") or {}).items()}
            status = int(doc.get("status", 200))
            self._count("fixtures")
            if status >= 400:
                if status == 429:
                    raise RateLimited(parse_retry_after(headers.get("retry-after")) or DEFAULT_429_WAIT,
                                      "fixture", headers.get("x-rate-limit-policy"), 429, url)
                raise HttpError(status, url, raw, headers)
            return Result(_decode_response(kind, raw, headers, status), float(doc.get("fetched_at", 0.0)),
                          source="fixture",
                          status=status, url=url, headers=headers)
        return None

    def _send(self, method: str, url: str, body: bytes | None, headers: dict[str, str],
              timeout: float) -> tuple[int, dict[str, str], bytes]:
        _check_remote_access(url, method)
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            try:
                response = self._opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as http_error:      # 3xx/4xx/5xx still carry headers + body
                response = http_error
            with response:
                status = response.status if hasattr(response, "status") else response.code
                response_headers = {k.lower(): v for k, v in response.headers.items()}
                raw = response.read(MAX_BYTES + 1)
        except (socket.timeout, TimeoutError) as exc:
            raise Timeout(f"timed out after {timeout:g}s: {method} {url}") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise Timeout(f"timed out after {timeout:g}s: {method} {url}") from exc
            raise ConnectionFailed(f"cannot reach {urllib.parse.urlsplit(url).netloc}: {exc.reason}") from exc
        except (http.client.HTTPException, OSError) as exc:
            raise ConnectionFailed(f"connection failed for {method} {url}: {exc!r}") from exc
        if len(raw) > MAX_BYTES:
            raise DecodeError(f"response larger than {MAX_BYTES} bytes: {url}")
        encoding = response_headers.get("content-encoding", "").lower()
        try:
            if encoding in ("gzip", "x-gzip") and raw:
                raw = _inflate(raw, 16 + zlib.MAX_WBITS)
            elif encoding == "deflate" and raw:
                try:
                    raw = _inflate(raw, zlib.MAX_WBITS)
                except zlib.error:
                    raw = _inflate(raw, -zlib.MAX_WBITS)
        except (OSError, EOFError, zlib.error) as exc:
            raise DecodeError(f"cannot decompress response from {url}: {exc}") from exc
        if len(raw) > MAX_BYTES:
            raise DecodeError(f"decompressed response larger than {MAX_BYTES} bytes: {url}")
        return status, response_headers, raw

    def _network(self, method: str, url: str, body: bytes | None, headers: Mapping[str, str] | None,
                 kind: str, key: str, entry: _Entry | None, vary: str | None, recording: Path | None,
                 provider: str, timeout: float, retries: int, max_wait: float | None,
                 store: bool) -> Result:
        send_headers = {
            "User-Agent": self.user_agent or os.environ.get("POE2MT_USER_AGENT") or USER_AGENT,
            "Accept": "application/json, */*;q=0.5" if kind == "json" else "*/*",
            "Accept-Encoding": "gzip",
        }
        if entry is not None and method == "GET":
            if entry.headers.get("etag"):
                send_headers["If-None-Match"] = entry.headers["etag"]
            elif entry.headers.get("last-modified"):
                send_headers["If-Modified-Since"] = entry.headers["last-modified"]
        send_headers.update(headers or {})
        last: NetError | None = None
        for attempt in range(max(0, retries) + 1):
            if attempt:
                self._count("retries")
            try:
                ticket = self.limiter.acquire(provider, method, url, max_wait)
            except RateLimited as limited:
                if isinstance(last, RateLimited):              # still blocked after a real 429
                    raise RateLimited(limited.retry_after, provider, last.policy, 429, url) from None
                # A 5xx/timeout that led here is the more useful error to show.
                raise (last or limited) from None
            self._count("network")
            try:
                status, response_headers, raw = self._send(method, url, body, send_headers, timeout)
            except (Timeout, ConnectionFailed) as exc:
                self.limiter.release(ticket)
                last = exc
                if attempt < retries:
                    self._backoff(attempt)
                    continue
                raise
            except BaseException:
                self.limiter.release(ticket)
                raise
            info = self.limiter.release(ticket, status, response_headers)

            if status == 304 and entry is not None:
                kept = {k: response_headers[k] for k in _KEPT_HEADERS if k in response_headers}
                entry = _Entry(entry.raw, time.time(), {**entry.headers, **kept}, entry.status)
                self.cache.put(key, method, url, entry)
                self._count("revalidated")
                return Result(_decode(kind, entry.raw, entry.headers), entry.fetched_at, from_cache=True,
                              source="cache", status=entry.status, url=url, headers=dict(entry.headers))
            if 200 <= status < 300:
                data = _decode_response(kind, raw, response_headers, status)
                now = time.time()
                if store and not (data is None and kind == "json"):     # an empty 204 is not worth keeping
                    kept = {k: response_headers[k] for k in _KEPT_HEADERS if k in response_headers}
                    self.cache.put(key, method, url, _Entry(raw, now, kept, status))
                if recording is not None:
                    with contextlib.suppress(OSError):
                        record_fixture(recording, method, url, raw, body=body, status=status, fetched_at=now,
                                       headers={k: v for k, v in response_headers.items() if k == "content-type"},
                                       vary=vary)
                return Result(data, now, status=status, url=url, headers=response_headers)
            if status == 429:
                wait = self.limiter.wait_time(provider, method, url)
                last = RateLimited(wait, provider, info.policy if info else None, 429, url)
                if attempt < retries:
                    continue                                   # acquire() sleeps out the block or raises
                raise last
            last = HttpError(status, url, raw[:65536], response_headers)
            if status >= 500 and attempt < retries:
                self._backoff(attempt)
                continue
            raise last
        raise last or ConnectionFailed(f"request failed: {method} {url}")    # pragma: no cover

    def _backoff(self, attempt: int) -> None:
        delay = min(BACKOFF_CAP, self.backoff * (2 ** attempt))
        if delay > 0:
            self._sleep(delay * random.uniform(0.6, 1.0))

    # ---- cache maintenance
    def clear_cache(self) -> int:
        """Delete every cached response; returns the number of entries removed."""
        return self.cache.clear()

    def prune_cache(self, max_age: float | None = 30 * 86400, max_bytes: int | None = None) -> int:
        """Drop entries older than ``max_age`` seconds and/or oldest-first above ``max_bytes``."""
        return self.cache.prune(max_age, max_bytes)


# ------------------------------------------------------------------------------- module-level facade

_default: Client | None = None
_default_lock = threading.Lock()


def default_client() -> Client:
    """The process-wide client used by the module-level functions (created on first use)."""
    global _default
    with _default_lock:
        if _default is None:
            _default = Client()
        return _default


def set_default_client(client: Client | None) -> Client | None:
    """Swap the shared client (tests); pass None to get a fresh one on next use. Returns the old one."""
    global _default
    with _default_lock:
        previous, _default = _default, client
        return previous


def get_json(url: str, **kw) -> Result:
    """``default_client().get_json`` - GET + parse JSON. See :meth:`Client.request` for keywords."""
    return default_client().get_json(url, **kw)


def get_text(url: str, **kw) -> Result:
    return default_client().get_text(url, **kw)


def get_bytes(url: str, **kw) -> Result:
    return default_client().get_bytes(url, **kw)


def post_json(url: str, payload: Any, **kw) -> Result:
    return default_client().post_json(url, payload, **kw)


def cached(url: str, **kw) -> Result | None:
    return default_client().cached(url, **kw)


def configure_provider(provider: str, *, min_interval: float | None = None,
                       max_concurrent: int | None = None) -> None:
    default_client().configure_provider(provider, min_interval=min_interval, max_concurrent=max_concurrent)
