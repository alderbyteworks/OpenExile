"""core/icons.py - item icon index and disk cache (GTK-free).

Item art is published by GGG on the static image CDN. The economy providers (poe.ninja, PoE2Scout) and
poe.ninja character payloads carry the URL of every item they list; this module remembers those URLs by
item id and name, downloads each picture once and keeps it on disk for good (the URLs are content
addressed, so a cached file never goes stale).

    from core import icons
    store = icons.default_store()
    store.index.remember(url, "divine", "Divine Orb")     # data layer, while parsing a feed
    path = store.cached("Divine Orb")                     # no network: Path or None
    path = store.fetch("Divine Orb")                      # blocking: download when missing (worker thread)

Lookups never touch the network. ``fetch`` blocks, so GTK code goes through ``core.ui.ItemIcon`` which
runs it on a small worker pool. Only ``https://web.poecdn.com`` image paths are accepted
(``core.net.is_static_image_url``); anything else is refused before a request is made.

Layout: ``$XDG_CACHE_HOME/poe2-multitool/icons/index.json`` (learned URLs) and ``icons/<aa>/<sha1>.<ext>``.
``data/icons/index.json`` is a bundled seed of URLs so icons resolve before the first economy refresh.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from core import net

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
BUNDLED_INDEX = ROOT / "data" / "icons" / "index.json"
IMAGE_BASE = "https://" + net.STATIC_IMAGE_HOST
MAX_ICON_BYTES = 2 * 1024 * 1024
PROVIDER = "poe-item-art"
#: A failed download is not retried for this long (seconds), so a missing picture costs one request.
RETRY_AFTER = 15 * 60

_MAGIC = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"RIFF", ".webp"))

__all__ = ["IconIndex", "IconStore", "default_store", "set_default_store", "normalize_url", "key_forms",
           "image_extension", "harvest", "BUNDLED_INDEX", "MAX_ICON_BYTES"]


def normalize_url(url: Any) -> Optional[str]:
    """Absolute, allowed image URL or ``None``. Accepts the site-relative form poe.ninja uses
    (``/gen/image/...``) and the doubled slash PoE2Scout emits."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url:
        return None
    if url.startswith("/"):
        url = IMAGE_BASE + "/" + url.lstrip("/")
    elif url.startswith(IMAGE_BASE + "//"):
        url = IMAGE_BASE + "/" + url[len(IMAGE_BASE):].lstrip("/")
    return url if net.is_static_image_url(url) else None


def _slug(text: str) -> str:
    text = re.sub(r"['’]", "", text.strip().lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def key_forms(key: Any) -> tuple[str, ...]:
    """Lookup keys for one name or id: the case-folded text and its slug ("Divine Orb" -> "divine-orb")."""
    text = str(key or "").strip()
    if not text:
        return ()
    folded, slug = text.casefold(), _slug(text)
    return (folded, slug) if slug and slug != folded else (folded,)


def image_extension(data: bytes) -> Optional[str]:
    """File extension for image bytes we accept (PNG, JPEG, WebP), else ``None``."""
    for magic, ext in _MAGIC:
        if data.startswith(magic) and (ext != ".webp" or data[8:12] == b"WEBP"):
            return ext
    return None


class IconIndex:
    """Thread-safe ``key -> image URL`` table: a read-only bundled seed plus what the feeds taught us."""

    def __init__(self, path: Optional[Path] = None, bundled: Optional[Path] = BUNDLED_INDEX):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._seed: dict[str, str] = self._read(bundled) if bundled else {}
        self._learned: dict[str, str] = self._read(self.path) if self.path else {}
        self._dirty = False

    @staticmethod
    def _read(path: Optional[Path]) -> dict[str, str]:
        if path is None:
            return {}
        try:
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        icons = doc.get("icons") if isinstance(doc, dict) else None
        if not isinstance(icons, dict):
            return {}
        out = {}
        for key, url in icons.items():
            good = normalize_url(url)
            if isinstance(key, str) and good:
                out[key] = good
        return out

    def __len__(self) -> int:
        with self._lock:
            return len(set(self._seed) | set(self._learned))

    def remember(self, url: Any, *keys: Any) -> bool:
        """Record ``url`` for each id / name in ``keys``. Returns True when something new was learned."""
        good = normalize_url(url)
        if not good:
            return False
        changed = False
        with self._lock:
            for key in keys:
                for form in key_forms(key):
                    if self._learned.get(form) != good and self._seed.get(form) != good:
                        self._learned[form] = good
                        changed = True
            self._dirty = self._dirty or changed
        return changed

    def lookup(self, key: Any) -> Optional[str]:
        """URL for an item id or name; a key that already is an allowed URL is returned normalised."""
        if isinstance(key, str) and (key.startswith("http") or key.startswith("/")):
            return normalize_url(key)
        with self._lock:
            for form in key_forms(key):
                url = self._learned.get(form) or self._seed.get(form)
                if url:
                    return url
        return None

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return {**self._seed, **self._learned}

    def save(self, *, force: bool = False) -> bool:
        """Write learned URLs to ``path`` when they changed. Never raises."""
        if self.path is None:
            return False
        with self._lock:
            if not (self._dirty or force):
                return False
            doc = {"format": 1, "saved_at": time.time(), "icons": dict(sorted(self._learned.items()))}
            self._dirty = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            log.warning("icons: could not save %s: %s", self.path, exc)
            return False


class IconStore:
    """Downloads item pictures once and serves them from disk."""

    def __init__(self, directory: Optional[Path] = None, *, index: Optional[IconIndex] = None,
                 client: Any = None):
        if directory is None:
            from core import storage
            directory = storage.cache_dir() / "icons"
        self.directory = Path(directory)
        self.index = index if index is not None else IconIndex(self.directory / "index.json")
        self._client = client
        self._lock = threading.Lock()
        self._failed: dict[str, float] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._configured = False

    # ---- paths
    def _stem(self, url: str) -> Path:
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return self.directory / digest[:2] / digest

    def _existing(self, url: str) -> Optional[Path]:
        stem = self._stem(url)
        for _magic, ext in _MAGIC:
            path = stem.with_suffix(ext)
            if path.is_file():
                return path
        return None

    def url_for(self, key: Any) -> Optional[str]:
        return self.index.lookup(key)

    def cached(self, key: Any) -> Optional[Path]:
        """Local file for an item id, name or URL, or ``None``. Never touches the network."""
        url = self.index.lookup(key)
        return self._existing(url) if url else None

    # ---- network
    def _net(self):
        client = self._client or net.default_client()
        if not self._configured:
            try:
                client.configure_provider(PROVIDER, min_interval=0.05, max_concurrent=4)
            except Exception:
                pass
            self._configured = True
        return client

    def fetch(self, key: Any, *, timeout: float = 10.0) -> Optional[Path]:
        """Local file for ``key``, downloading it when missing. Blocks; returns ``None`` when the item is
        unknown, the app is offline, the server refused or the bytes are not an image. Never raises."""
        url = self.index.lookup(key)
        if not url:
            return None
        path = self._existing(url)
        if path is not None:
            return path
        with self._lock:
            if time.time() - self._failed.get(url, 0.0) < RETRY_AFTER:
                return None
            waiter = self._inflight.get(url)
            owner = waiter is None
            if owner:
                waiter = self._inflight[url] = threading.Event()
        if not owner:
            waiter.wait(timeout + 5)
            return self._existing(url)
        try:
            return self._download(url, timeout)
        finally:
            with self._lock:
                self._inflight.pop(url, None)
            waiter.set()

    def _download(self, url: str, timeout: float) -> Optional[Path]:
        try:
            result = self._net().get_bytes(url, provider=PROVIDER, ttl=None, timeout=timeout, retries=1,
                                           max_wait=5, stale_on_error=False)
            data = result.data
        except net.NetError as exc:
            self._fail(url, exc)
            return None
        except Exception as exc:                     # a broken client must not take a worker down
            self._fail(url, exc)
            return None
        ext = image_extension(data) if isinstance(data, (bytes, bytearray)) else None
        if ext is None or len(data) > MAX_ICON_BYTES:
            self._fail(url, "not an image" if ext is None else "image too large")
            return None
        path = self._stem(url).with_suffix(ext)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".tmp{os.getpid()}-{threading.get_ident()}")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except OSError as exc:
            self._fail(url, exc)
            return None
        return path

    def _fail(self, url: str, reason: Any) -> None:
        with self._lock:
            self._failed[url] = time.time()
        log.debug("icons: %s unavailable: %s", url, reason)

    def remember_many(self, rows: Iterable[tuple[Any, Iterable[Any]]]) -> int:
        """``(url, keys)`` pairs from one parsed feed; saves the index once. Returns how many were new."""
        new = sum(1 for url, keys in rows if self.index.remember(url, *keys))
        if new:
            self.index.save()
        return new


_DEFAULT: Optional[IconStore] = None
_DEFAULT_LOCK = threading.Lock()


def default_store() -> IconStore:
    """The process-wide store under the XDG cache directory."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = IconStore()
        return _DEFAULT


def set_default_store(store: Optional[IconStore]) -> None:
    """Swap the shared store (tests)."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        _DEFAULT = store


def harvest(payload: Any, pairs: Optional[list] = None, *, limit: int = 20000) -> list[tuple[str, tuple[str, ...]]]:
    """Walk a decoded provider payload and collect ``(url, (id, name, ...))`` for every object that names an
    item and carries its picture. Understands poe.ninja (``id``/``name``/``image``) and PoE2Scout
    (``ApiId``/``Text``/``Name``/``IconUrl`` and ``ItemMetadata.icon``) shapes."""
    out: list = [] if pairs is None else pairs
    stack = [payload]
    seen = 0
    while stack and seen < limit:
        node = stack.pop()
        seen += 1
        if isinstance(node, Mapping):
            meta = node.get("ItemMetadata") if isinstance(node.get("ItemMetadata"), Mapping) else {}
            url = (node.get("image") or node.get("IconUrl") or node.get("iconUrl") or node.get("icon")
                   or meta.get("icon"))
            if isinstance(url, str) and normalize_url(url):
                # Names only: a base type is shared by many items and must not inherit one item's art.
                keys = tuple(str(v) for v in (node.get("id"), node.get("ApiId"), node.get("name"), node.get("Name"),
                                              node.get("Text"), meta.get("name"))
                             if isinstance(v, str) and v.strip())
                if keys:
                    out.append((url, keys))
            stack.extend(v for v in node.values() if isinstance(v, (Mapping, list)))
        elif isinstance(node, list):
            stack.extend(v for v in node if isinstance(v, (Mapping, list)))
    return out
