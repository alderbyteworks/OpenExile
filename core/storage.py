"""Storage foundation for OpenExile (GTK-free, stdlib only).

Sections, in file order:

* XDG paths ............ ``Paths``, ``config_dir()``, ``data_dir()``, ``cache_dir()``, ``state_dir()``, ``db_path()``
* Atomic writes ........ ``atomic_write()``, ``atomic_write_json()``
* Settings ............. ``Settings``, ``SettingsNamespace``, ``get_settings()``
* SQLite helpers ....... ``open_database()``, ``transaction()``, ``backup_database()``, ``restore_database()``
* Migrations ........... ``Migration``, ``migrate()``, ``schema_version()``
* Key/value table ...... ``KV``, ``kv_get()``, ``kv_set()``, ``kv_delete()``, ``kv_keys()``
* Cache ................ ``Cache``, ``CacheEntry``, ``format_age()``
* Secrets .............. ``SecretStore``, ``SecretStatus``
* Backup archive ....... ``export_backup()``, ``verify_backup()``, ``import_backup()``

Full API notes and examples: ``docs/dev/storage.md``.
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

__all__ = [
    "APP_NAME", "DB_FILENAME", "SETTINGS_FILENAME",
    "StorageError", "SettingsError", "MigrationError", "SchemaTooNewError", "BackupError", "SecretError",
    "Paths", "config_dir", "data_dir", "cache_dir", "state_dir", "db_path", "settings_path",
    "atomic_write", "atomic_write_json",
    "Settings", "SettingsNamespace", "get_settings",
    "open_database", "transaction", "backup_database", "restore_database", "table_counts",
    "Migration", "MigrationResult", "migrate", "schema_version", "schema_versions",
    "KV", "kv_get", "kv_set", "kv_delete", "kv_keys",
    "Cache", "CacheEntry", "format_age",
    "SecretStore", "SecretStatus",
    "BackupManifest", "ImportResult", "export_backup", "verify_backup", "import_backup",
    "default_backup_name",
]

log = logging.getLogger("poe2mt.storage")

APP_NAME = "poe2-multitool"
DB_FILENAME = "presets.sqlite3"       # historical name used by multitool.py; it is the shared user database
SETTINGS_FILENAME = "settings.json"
SECRETS_FILENAME = "secrets.json"
_CAPTURE_GRANT = PurePosixPath("capture/portal.json")
BACKUPS_DIRNAME = "backups"


# --------------------------------------------------------------------------------------------- errors

class StorageError(Exception):
    """Base class for every error raised deliberately by this module."""


class SettingsError(StorageError):
    """The settings file could not be written (see ``Settings.flush``)."""


class MigrationError(StorageError):
    """A migration failed and was rolled back.

    Attributes: ``component``, ``version`` (the migration that failed, or None), ``backup`` (path of the
    restorable copy taken before an irreversible migration, or None).
    """

    def __init__(self, message: str, *, component: str = "", version: int | None = None,
                 backup: Path | None = None):
        super().__init__(message)
        self.component = component
        self.version = version
        self.backup = backup


class SchemaTooNewError(MigrationError):
    """The database was written by a newer build than the migrations supplied. Nothing was changed."""


class BackupError(StorageError):
    """A backup archive is invalid, or an export/import failed.

    Attributes: ``rolled_back`` (True when an import was attempted and every change was undone, False when
    undoing failed part-way, None when nothing had been touched), ``safety_backup`` (path of the automatic
    pre-import archive if one was written).
    """

    def __init__(self, message: str, *, rolled_back: bool | None = None, safety_backup: Path | None = None):
        super().__init__(message)
        self.rolled_back = rolled_back
        self.safety_backup = safety_backup


class SecretError(StorageError):
    """The secret backend failed (Secret Service refused, or the fallback file could not be written)."""


# ---------------------------------------------------------------------------------------------- clock

def _now() -> float:
    """Wall clock seam (tests monkeypatch this)."""
    return time.time()


def _stamp(ts: float | None = None) -> str:
    """Compact UTC stamp for file names, e.g. ``20261129T101502Z``."""
    return datetime.fromtimestamp(_now() if ts is None else ts, timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(_now() if ts is None else ts, timezone.utc).isoformat(timespec="seconds")


def _unique(path: Path) -> Path:
    """Return ``path`` or, if taken, ``stem-2.ext``, ``stem-3.ext`` ..."""
    if not path.exists():
        return path
    n = 2
    while True:
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


# ---------------------------------------------------------------------------------------------- paths

_XDG = {
    "config": ("XDG_CONFIG_HOME", ".config"),
    "data": ("XDG_DATA_HOME", ".local/share"),
    "cache": ("XDG_CACHE_HOME", ".cache"),
    "state": ("XDG_STATE_HOME", ".local/state"),
}


def _xdg_base(kind: str) -> Path:
    env, fallback = _XDG[kind]
    value = os.environ.get(env, "")
    # XDG Base Directory spec: empty or relative values are invalid and must be ignored.
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def config_dir(create: bool = True) -> Path:
    """``$XDG_CONFIG_HOME/poe2-multitool`` (default ``~/.config/poe2-multitool``): preferences, bindings."""
    path = _xdg_base("config") / APP_NAME
    return _ensure_dir(path) if create else path


def data_dir(create: bool = True) -> Path:
    """``$XDG_DATA_HOME/poe2-multitool`` (default ``~/.local/share/...``): user-authored content, SQLite."""
    path = _xdg_base("data") / APP_NAME
    return _ensure_dir(path) if create else path


def cache_dir(create: bool = True) -> Path:
    """``$XDG_CACHE_HOME/poe2-multitool`` (default ``~/.cache/...``): replaceable feeds, thumbnails."""
    path = _xdg_base("cache") / APP_NAME
    return _ensure_dir(path) if create else path


def state_dir(create: bool = True) -> Path:
    """``$XDG_STATE_HOME/poe2-multitool`` (default ``~/.local/state/...``): logs, diagnostics."""
    path = _xdg_base("state") / APP_NAME
    return _ensure_dir(path) if create else path


def db_path(create_dir: bool = True) -> Path:
    """Path of the shared user database, identical to the one ``multitool.py`` opens."""
    return data_dir(create_dir) / DB_FILENAME


def settings_path(create_dir: bool = True) -> Path:
    return config_dir(create_dir) / SETTINGS_FILENAME


@dataclass(frozen=True)
class Paths:
    """The four application directories as one value (handy to pass around and to redirect in tests)."""
    config: Path
    data: Path
    cache: Path
    state: Path

    @classmethod
    def default(cls) -> "Paths":
        """Resolve from the environment now. Does not create anything."""
        return cls(config_dir(False), data_dir(False), cache_dir(False), state_dir(False))

    @classmethod
    def under(cls, root: str | os.PathLike) -> "Paths":
        """Self-contained layout below ``root`` (tests, portable mode): root/config, root/data, ..."""
        root = Path(root)
        return cls(root / "config", root / "data", root / "cache", root / "state")

    def ensure(self) -> "Paths":
        for path in (self.config, self.data, self.cache, self.state):
            _ensure_dir(path)
        return self

    @property
    def settings_file(self) -> Path:
        return self.config / SETTINGS_FILENAME

    @property
    def database_file(self) -> Path:
        return self.data / DB_FILENAME

    @property
    def backups_dir(self) -> Path:
        return self.data / BACKUPS_DIRNAME

    @property
    def secrets_file(self) -> Path:
        return self.data / SECRETS_FILENAME


# ------------------------------------------------------------------------------------- atomic writing

def _fsync_dir(directory: Path) -> None:
    """Flush a directory entry (best effort; not supported on every filesystem)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(path: str | os.PathLike, data: bytes | str, *, mode: int | None = None,
                 encoding: str = "utf-8", fsync: bool = True) -> Path:
    """Replace ``path`` with ``data`` so readers see either the old or the new content, never a mix.

    Writes a temporary sibling (``.<name>.<random>.tmp``), fsyncs it, then ``os.replace``s it over the
    target and fsyncs the directory. On any failure the temporary file is removed, the original file is
    untouched and the original exception (normally ``OSError``) propagates.

    ``mode``: permission bits for the result. Default keeps the existing file's mode, or 0o644 for a new
    file. Parent directories are created.
    """
    path = Path(path)
    if path.is_symlink():                       # write through the link instead of replacing it
        path = Path(os.path.realpath(path))
    payload = data.encode(encoding) if isinstance(data, str) else bytes(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        with suppress(OSError):
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise
    if fsync:
        _fsync_dir(path.parent)
    return path


def atomic_write_json(path: str | os.PathLike, obj: Any, *, indent: int | None = 2,
                      mode: int | None = None, sort_keys: bool = True) -> Path:
    """``atomic_write`` of ``obj`` as UTF-8 JSON (with trailing newline). Raises TypeError/ValueError for
    non-serialisable objects *before* touching the disk."""
    text = json.dumps(obj, indent=indent, sort_keys=sort_keys, ensure_ascii=False, allow_nan=False)
    return atomic_write(path, text + "\n", mode=mode)


def _is_temp_name(name: str) -> bool:
    return name.startswith(".") and name.endswith(".tmp")


# ------------------------------------------------------------------------------------------- settings

_MISSING: Any = object()
# What reading untrusted JSON can raise: ValueError covers JSONDecodeError and UnicodeDecodeError;
# RecursionError is what the decoder raises for absurdly deep nesting ("[[[[...").
_JSON_ERRORS = (ValueError, RecursionError)
SettingsListener = Callable[[str, Any, Any], None]     # (key, new_value, old_value)


def _type_ok(value: Any, default: Any) -> bool:
    """Is ``value`` acceptable for a setting whose registered default is ``default``?"""
    if default is None:
        return True
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, (list, tuple)):
        return isinstance(value, list)
    if isinstance(default, dict):
        return isinstance(value, dict)
    return True


def _jsonable(value: Any) -> Any:
    """Normalise through JSON so memory always equals what a reload would give (tuples become lists)."""
    return json.loads(json.dumps(value, allow_nan=False))


def _finite_json(value: Any) -> bool:
    """False when ``value`` holds NaN or +-Infinity anywhere (not representable in strict JSON)."""
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return False
    return True


def _check_key(key: str) -> str:
    if not isinstance(key, str) or not key or key.startswith(".") or key.endswith("."):
        raise KeyError(f"invalid settings key: {key!r}")
    return key


class Settings:
    """Typed preferences in one JSON file (``<config>/settings.json``).

    Keys are flat, namespaced strings: ``"price_checker.league"``. Values are JSON types. A tool registers
    its defaults once; the default's type then constrains the key (``set`` raises ``TypeError`` on a
    mismatch, and a wrong-typed value found on disk is ignored in favour of the default).

    Failure behaviour: a missing file means defaults. A corrupt file is moved aside to
    ``settings.json.corrupt-<stamp>`` (see ``load_error`` / ``corrupt_copy``) and defaults are used. A write
    that fails (disk full, read-only) keeps the new value in memory for this session, returns False from
    ``set`` and records ``save_error``; ``flush()`` retries and raises ``SettingsError``.

    Listeners are called synchronously on the thread that called ``set``; exceptions in a listener are
    logged and never break the caller. The object is thread-safe; GTK code should still call it from the
    main thread so listeners may touch widgets.
    """

    FILE_VERSION = 1

    def __init__(self, path: str | os.PathLike | None = None, defaults: Mapping[str, Any] | None = None):
        self.path = Path(path) if path is not None else settings_path()
        self._lock = threading.RLock()
        self._values: dict[str, Any] = {}
        self._defaults: dict[str, Any] = {}
        self._listeners: list[tuple[str, SettingsListener]] = []
        self.load_error: str | None = None        # why the file on disk was not used, if it was not
        self.corrupt_copy: Path | None = None     # where the unreadable file was moved
        self.save_error: str | None = None        # last write failure; None once a write succeeds
        if defaults:
            self.register_defaults(defaults)
        self._values = self._read()

    # -- loading / saving

    def _read(self) -> dict[str, Any]:
        self.load_error = None
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            self.load_error = f"settings file unreadable: {exc}"
            log.warning("%s (%s)", self.load_error, self.path)
            return {}
        try:
            doc = json.loads(raw.decode("utf-8"))
            values = doc["settings"] if isinstance(doc, dict) else None
            if not isinstance(values, dict) or not all(isinstance(k, str) for k in values):
                raise ValueError("unexpected structure")
        except (*_JSON_ERRORS, KeyError) as exc:
            self.load_error = f"settings file corrupt ({exc}); defaults restored"
            target = _unique(self.path.with_name(f"{self.path.name}.corrupt-{_stamp()}"))
            try:
                os.replace(self.path, target)
                self.corrupt_copy = target
            except OSError as move_exc:
                log.warning("could not move corrupt settings aside: %s", move_exc)
            log.warning("%s (%s)", self.load_error, self.path)
            return {}
        # Python's decoder accepts NaN/Infinity and overflowing numbers (1e999); they cannot be written
        # back as JSON, so one of them would make every later save fail. Drop just those values.
        bad = [key for key, value in values.items() if not _finite_json(value)]
        if bad:
            for key in bad:
                del values[key]
            self.load_error = (f"ignored {len(bad)} setting(s) with non-finite numbers: "
                               f"{', '.join(sorted(bad)[:5])}")
            log.warning("%s (%s)", self.load_error, self.path)
        return values

    def _write(self) -> None:
        doc = {"version": self.FILE_VERSION, "settings": self._values}
        atomic_write_json(self.path, doc, mode=0o600)

    def _save(self) -> bool:
        try:
            self._write()
        except OSError as exc:
            self.save_error = str(exc) or exc.__class__.__name__
            log.warning("settings not saved to %s: %s", self.path, exc)
            return False
        self.save_error = None
        return True

    @property
    def dirty(self) -> bool:
        """True when memory holds changes that could not be written."""
        return self.save_error is not None

    def flush(self) -> None:
        """Write now. Raises ``SettingsError`` if the file still cannot be written."""
        with self._lock:
            try:
                self._write()
            except OSError as exc:
                self.save_error = str(exc) or exc.__class__.__name__
                raise SettingsError(f"could not write {self.path}: {exc}") from exc
            self.save_error = None

    def reload(self) -> list[str]:
        """Re-read the file (after an import or external edit). Notifies listeners; returns changed keys."""
        with self._lock:
            before = self._effective_snapshot()
            self._values = self._read()
            changes = self._diff(before, extra=self._values)
        self._notify(changes)
        return [key for key, _new, _old in changes]

    # -- defaults

    def register_defaults(self, defaults: Mapping[str, Any], namespace: str = "") -> None:
        """Declare defaults (and thereby types). ``namespace="price_checker"`` prefixes every key."""
        with self._lock:
            for key, value in defaults.items():
                full = _check_key(f"{namespace}.{key}" if namespace else key)
                self._defaults[full] = _jsonable(value)

    def default(self, key: str) -> Any:
        return copy.deepcopy(self._defaults.get(key))

    # -- reading

    def _effective(self, key: str, fallback: Any = None) -> Any:
        default = self._defaults.get(key, _MISSING)
        if key in self._values:
            value = self._values[key]
            if default is _MISSING or _type_ok(value, default):
                return value
        return fallback if default is _MISSING else default

    def get(self, key: str, default: Any = None) -> Any:
        """Stored value, else the registered default, else ``default``. Returns a private copy."""
        with self._lock:
            return copy.deepcopy(self._effective(key, default))

    def get_str(self, key: str, default: str = "") -> str:
        value = self.get(key, default)
        return value if isinstance(value, str) else default

    def get_bool(self, key: str, default: bool = False) -> bool:
        value = self.get(key, default)
        return value if isinstance(value, bool) else default

    def get_int(self, key: str, default: int = 0) -> int:
        value = self.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return int(value)

    def get_float(self, key: str, default: float = 0.0) -> float:
        value = self.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return float(value)

    def get_list(self, key: str, default: Sequence[Any] = ()) -> list:
        value = self.get(key, None)
        return value if isinstance(value, list) else list(default)

    def get_dict(self, key: str, default: Mapping[str, Any] | None = None) -> dict:
        value = self.get(key, None)
        return value if isinstance(value, dict) else dict(default or {})

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._values or key in self._defaults

    def is_set(self, key: str) -> bool:
        """True when the user has an explicit stored value (as opposed to the default)."""
        with self._lock:
            return key in self._values

    def keys(self, prefix: str = "") -> list[str]:
        """Sorted keys (stored or defaulted), optionally limited to a namespace prefix."""
        with self._lock:
            names = set(self._values) | set(self._defaults)
        return sorted(k for k in names if _matches(prefix, k))

    def as_dict(self, prefix: str = "") -> dict[str, Any]:
        """Effective values (defaults applied) for every known key."""
        with self._lock:
            return {k: copy.deepcopy(self._effective(k)) for k in self.keys(prefix)}

    def stored(self) -> dict[str, Any]:
        """Exactly what the file holds (no defaults)."""
        with self._lock:
            return copy.deepcopy(self._values)

    # -- writing

    def set(self, key: str, value: Any) -> bool:
        """Store one value and write the file. Returns True when it reached the disk (see class docs)."""
        return self.set_many({key: value})

    def set_many(self, values: Mapping[str, Any]) -> bool:
        """Store several values with a single file write and one notification per changed key."""
        with self._lock:
            prepared: dict[str, Any] = {}
            for key, value in values.items():
                _check_key(key)
                try:
                    clean = _jsonable(value)
                except (TypeError, ValueError) as exc:
                    raise TypeError(f"setting {key!r} is not JSON-serialisable: {exc}") from exc
                default = self._defaults.get(key)
                if not _type_ok(clean, default):
                    raise TypeError(f"setting {key!r} expects {type(default).__name__}, "
                                    f"got {type(clean).__name__}")
                prepared[key] = clean
            before = self._effective_snapshot(prepared)
            changed_storage = False
            for key, clean in prepared.items():
                if key not in self._values or self._values[key] != clean \
                        or type(self._values[key]) is not type(clean):
                    self._values[key] = clean
                    changed_storage = True
            saved = self._save() if (changed_storage or self.dirty) else True
            changes = self._diff(before)
        self._notify(changes)
        return saved

    def reset(self, key: str) -> bool:
        """Forget the stored value so the default applies again."""
        return self._remove([key])

    def reset_namespace(self, prefix: str) -> bool:
        """Forget every stored value under ``prefix`` (``""`` resets everything)."""
        with self._lock:
            return self._remove([k for k in self._values if _matches(prefix, k)])

    def _remove(self, keys: Iterable[str]) -> bool:
        with self._lock:
            keys = [k for k in keys if k in self._values]
            if not keys:
                return True
            before = self._effective_snapshot(keys)
            for key in keys:
                del self._values[key]
            saved = self._save()
            changes = self._diff(before)
        self._notify(changes)
        return saved

    # -- listeners

    def subscribe(self, prefix: str, callback: SettingsListener) -> Callable[[], None]:
        """Call ``callback(key, new, old)`` when a matching key's effective value changes.

        ``prefix`` is an exact key (``"price_checker.league"``), a namespace (``"price_checker"`` matches
        ``price_checker.*``) or ``""`` for everything. Returns a function that removes the subscription.
        """
        entry = (prefix or "", callback)
        with self._lock:
            self._listeners.append(entry)

        def unsubscribe() -> None:
            with self._lock:
                with suppress(ValueError):
                    self._listeners.remove(entry)
        return unsubscribe

    def namespace(self, prefix: str, defaults: Mapping[str, Any] | None = None) -> "SettingsNamespace":
        """A view whose keys are relative to ``prefix`` (optionally registering defaults at once)."""
        return SettingsNamespace(self, prefix, defaults)

    def _effective_snapshot(self, keys: Iterable[str] | None = None) -> dict[str, Any]:
        if keys is None:
            keys = set(self._values) | set(self._defaults)
        return {k: copy.deepcopy(self._effective(k)) for k in keys}

    def _diff(self, before: Mapping[str, Any], extra: Iterable[str] = ()) -> list[tuple[str, Any, Any]]:
        keys = set(before) | set(extra)
        out = []
        for key in sorted(keys):
            old = before.get(key)
            new = self._effective(key)
            if new != old or type(new) is not type(old):
                out.append((key, copy.deepcopy(new), old))
        return out

    def _notify(self, changes: list[tuple[str, Any, Any]]) -> None:
        if not changes:
            return
        with self._lock:
            listeners = list(self._listeners)
        for key, new, old in changes:
            for prefix, callback in listeners:
                if _matches(prefix, key):
                    try:
                        callback(key, copy.deepcopy(new), copy.deepcopy(old))
                    except Exception:      # a broken listener must not break the setter
                        log.exception("settings listener failed for %s", key)


def _matches(prefix: str, key: str) -> bool:
    return not prefix or key == prefix or key.startswith(prefix + ".")


class SettingsNamespace:
    """``Settings`` restricted to one prefix: ``ns.get("league")`` reads ``"<prefix>.league"``."""

    def __init__(self, settings: Settings, prefix: str, defaults: Mapping[str, Any] | None = None):
        self.settings = settings
        self.prefix = _check_key(prefix)
        if defaults:
            settings.register_defaults(defaults, namespace=prefix)

    def _full(self, key: str) -> str:
        return f"{self.prefix}.{key}"

    def get(self, key: str, default: Any = None) -> Any:
        return self.settings.get(self._full(key), default)

    def get_str(self, key: str, default: str = "") -> str:
        return self.settings.get_str(self._full(key), default)

    def get_bool(self, key: str, default: bool = False) -> bool:
        return self.settings.get_bool(self._full(key), default)

    def get_int(self, key: str, default: int = 0) -> int:
        return self.settings.get_int(self._full(key), default)

    def get_float(self, key: str, default: float = 0.0) -> float:
        return self.settings.get_float(self._full(key), default)

    def get_list(self, key: str, default: Sequence[Any] = ()) -> list:
        return self.settings.get_list(self._full(key), default)

    def get_dict(self, key: str, default: Mapping[str, Any] | None = None) -> dict:
        return self.settings.get_dict(self._full(key), default)

    def set(self, key: str, value: Any) -> bool:
        return self.settings.set(self._full(key), value)

    def set_many(self, values: Mapping[str, Any]) -> bool:
        return self.settings.set_many({self._full(k): v for k, v in values.items()})

    def reset(self, key: str | None = None) -> bool:
        """Reset one key, or the whole namespace when ``key`` is None."""
        if key is None:
            return self.settings.reset_namespace(self.prefix)
        return self.settings.reset(self._full(key))

    def keys(self) -> list[str]:
        cut = len(self.prefix) + 1
        return [k[cut:] for k in self.settings.keys(self.prefix) if k != self.prefix]

    def as_dict(self) -> dict[str, Any]:
        cut = len(self.prefix) + 1
        return {k[cut:]: v for k, v in self.settings.as_dict(self.prefix).items() if k != self.prefix}

    def subscribe(self, callback: SettingsListener, key: str | None = None) -> Callable[[], None]:
        """Listen to one key of this namespace, or all of it. The callback receives the *relative* key."""
        cut = len(self.prefix) + 1

        def relay(full_key: str, new: Any, old: Any) -> None:
            callback(full_key[cut:], new, old)
        return self.settings.subscribe(self._full(key) if key else self.prefix, relay)


_settings_lock = threading.Lock()
_settings_instances: dict[Path, Settings] = {}


def get_settings(path: str | os.PathLike | None = None) -> Settings:
    """The process-wide ``Settings`` for ``path`` (default: the XDG settings file).

    Every tool must share one instance so listeners fire across tools and writes do not clobber each
    other; always obtain it here rather than constructing ``Settings`` directly.
    """
    resolved = Path(path) if path is not None else settings_path()
    with _settings_lock:
        instance = _settings_instances.get(resolved)
        if instance is None:
            instance = _settings_instances[resolved] = Settings(resolved)
        return instance


# --------------------------------------------------------------------------------------------- sqlite

def open_database(path: str | os.PathLike | None = None, **connect_kwargs: Any) -> sqlite3.Connection:
    """Open (creating directories as needed) the shared user database, or another SQLite file."""
    target = Path(path) if path is not None else db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(target, **connect_kwargs)


def _pep249_managed(db: sqlite3.Connection) -> bool:
    """True for Python 3.12 ``autocommit=False`` connections, where a transaction is always open."""
    return getattr(db, "autocommit", None) is False


def _commit(db: sqlite3.Connection) -> None:
    """Commit whatever is open, in every connection mode (``commit()`` is a no-op with autocommit=True)."""
    if _pep249_managed(db):
        db.commit()
    elif db.in_transaction:
        db.execute("COMMIT")


def _rollback(db: sqlite3.Connection) -> None:
    if _pep249_managed(db):
        db.rollback()
    elif db.in_transaction:
        db.execute("ROLLBACK")


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One all-or-nothing transaction that also covers DDL (``CREATE``/``ALTER``/``DROP``).

    Unlike ``with db:``, this issues an explicit ``BEGIN IMMEDIATE``, so schema statements roll back too.
    Work the caller left uncommitted on the connection is committed first. Do not call ``db.commit()``
    inside the block.
    """
    _commit(db)
    if not _pep249_managed(db):
        db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        _rollback(db)
        raise
    _commit(db)


def _database_file(db: sqlite3.Connection) -> Path | None:
    """File behind the connection's main database, or None for in-memory/temporary databases."""
    for _seq, name, file in db.execute("PRAGMA database_list"):
        if name == "main":
            return Path(file) if file else None
    return None


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def table_counts(db: sqlite3.Connection) -> dict[str, int]:
    """Row count of every user table: ``{"presets": 12, ...}``."""
    names = [row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {name: db.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()[0] for name in names}


_DB_SIDECARS = ("-wal", "-shm", "-journal")


@contextmanager
def _open_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Read-only connection to a database file that leaves no litter behind.

    A read-only connection to a WAL-mode database creates ``-wal``/``-shm`` files it is not allowed to
    remove again; any sidecar that did not exist before is deleted afterwards.
    """
    sidecars = [path.with_name(path.name + suffix) for suffix in _DB_SIDECARS]
    before = {side for side in sidecars if side.exists()}
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            yield conn
    finally:
        for side in sidecars:
            if side not in before:
                with suppress(OSError):
                    side.unlink()


def _check_integrity(path: Path) -> None:
    """Raise ``sqlite3.DatabaseError`` unless ``path`` is a sound SQLite database."""
    with open(path, "rb") as handle:
        if handle.read(16) != b"SQLite format 3\x00":
            raise sqlite3.DatabaseError("not an SQLite database")
    with _open_readonly(path) as conn:
        result = conn.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise sqlite3.DatabaseError(f"integrity check failed: {result[0] if result else 'no result'}")


def backup_database(db: sqlite3.Connection, dest: str | os.PathLike) -> Path:
    """Write a consistent, verified snapshot of ``db`` to ``dest`` (SQLite online-backup API).

    The snapshot is built in a temporary sibling and moved into place only after an integrity check, so a
    failure never leaves a half-written file at ``dest``. Raises ``StorageError``.

    Work left uncommitted on ``db`` is committed first, exactly as ``migrate`` does: SQLite cannot copy a
    connection that has a write transaction open (the copy would wait forever), and a half-finished
    write on the shared connection only ever means a tool forgot its ``commit()``.
    """
    dest = Path(dest)
    tmp_path: Path | None = None
    try:
        _commit(db)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent)
        os.close(fd)
        tmp_path = Path(tmp)
        with closing(sqlite3.connect(tmp_path)) as target:
            db.backup(target)
        _check_integrity(tmp_path)
        with open(tmp_path, "rb") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except (OSError, sqlite3.Error) as exc:
        if tmp_path is not None:
            for leftover in (tmp_path, *(tmp_path.with_name(tmp_path.name + x) for x in _DB_SIDECARS)):
                with suppress(OSError):
                    leftover.unlink()
        raise StorageError(f"could not back up database to {dest}: {exc}") from exc
    _fsync_dir(dest.parent)
    return dest


def restore_database(db: sqlite3.Connection, backup: str | os.PathLike) -> None:
    """Replace the whole content of the open connection ``db`` with the snapshot file ``backup``.

    Works on the live shared connection (no reopen needed). Uncommitted work on ``db`` is discarded. The
    snapshot is integrity-checked first; if it is not a sound database nothing is changed. Raises
    ``StorageError``.
    """
    backup = Path(backup)
    try:
        _check_integrity(backup)
    except (OSError, sqlite3.Error) as exc:
        raise StorageError(f"{backup} is not a usable database backup: {exc}") from exc
    try:
        _rollback(db)
        with _open_readonly(backup) as source:
            source.backup(db)
    except sqlite3.Error as exc:
        raise StorageError(f"could not restore database from {backup}: {exc}") from exc


# ----------------------------------------------------------------------------------------- migrations

SCHEMA_TABLE = "schema_versions"
MigrationStep = Callable[[sqlite3.Connection], None]


@dataclass(frozen=True)
class Migration:
    """One schema step for a component.

    ``version``      positive integer; steps run in ascending order, each exactly once.
    ``apply``        SQL text (one or more ``;``-separated statements), a list of SQL strings, or a callable
                     ``fn(db)``. It runs inside a transaction owned by ``migrate``: do not commit.
    ``description``  shown in logs and errors.
    ``irreversible`` True when the step destroys or rewrites user data (DROP, lossy UPDATE, re-encoding).
                     A restorable copy of the database is written before it runs.
    """
    version: int
    apply: str | Sequence[str] | MigrationStep
    description: str = ""
    irreversible: bool = False


@dataclass(frozen=True)
class MigrationResult:
    component: str
    from_version: int
    to_version: int
    applied: tuple[int, ...] = ()
    backups: tuple[Path, ...] = ()       # restorable copies written before irreversible steps

    @property
    def changed(self) -> bool:
        return bool(self.applied)


def _ensure_schema_table(db: sqlite3.Connection) -> None:
    db.execute(f"CREATE TABLE IF NOT EXISTS {SCHEMA_TABLE}("
               "component TEXT PRIMARY KEY, version INTEGER NOT NULL, updated_at TEXT NOT NULL)")


def schema_version(db: sqlite3.Connection, component: str) -> int:
    """Current schema version of ``component`` (0 when it has never been migrated). Read-only."""
    try:
        row = db.execute(f"SELECT version FROM {SCHEMA_TABLE} WHERE component=?", (component,)).fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row[0]) if row else 0


def schema_versions(db: sqlite3.Connection) -> dict[str, int]:
    """Every recorded component version: ``{"price_checker": 3, ...}``. Read-only."""
    try:
        rows = db.execute(f"SELECT component, version FROM {SCHEMA_TABLE} ORDER BY component").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {name: int(version) for name, version in rows}


def _split_sql(script: str) -> list[str]:
    """Split a script into statements (understands strings, comments and ``BEGIN...END`` triggers)."""
    statements, buffer = [], ""
    for chunk in script.split(";"):
        buffer += chunk + ";"
        if sqlite3.complete_statement(buffer):
            if buffer.strip(" \t\r\n;"):
                statements.append(buffer.strip())
            buffer = ""
    tail = buffer.rstrip(";").strip()
    if tail:
        statements.append(tail)
    return statements


def _run_step(db: sqlite3.Connection, step: Any) -> None:
    if callable(step):
        step(db)
        return
    scripts = [step] if isinstance(step, str) else list(step)
    for script in scripts:
        for statement in _split_sql(script):
            db.execute(statement)


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._") or "x"


def migrate(db: sqlite3.Connection, component: str, migrations: Iterable[Migration], *,
            backup_dir: str | os.PathLike | None = None) -> MigrationResult:
    """Bring ``component``'s tables up to the newest version in ``migrations``.

    * Versions are tracked per component in the ``schema_versions`` table, so tools migrate independently.
    * Idempotent: steps at or below the recorded version are skipped; calling it on every start is the
      intended use.
    * Each step and its version bump are one transaction (DDL included). If a step raises, that step is
      rolled back completely, earlier steps stay applied, and ``MigrationError`` is raised.
    * Before a step marked ``irreversible`` a verified copy of the whole database is written to
      ``backup_dir`` (default ``<database folder>/backups``) and reported in the result / the error.
      If the copy cannot be made the step does not run. In-memory databases have nothing to copy.
    * A database already at a higher version than any supplied step raises ``SchemaTooNewError`` and is
      left untouched (the user downgraded the app).

    Uncommitted work on the connection is committed before the first step.
    """
    if not component or not isinstance(component, str):
        raise ValueError("component must be a non-empty string")
    steps = sorted(migrations, key=lambda m: m.version)
    versions = [m.version for m in steps]
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 1 for v in versions):
        raise ValueError(f"{component}: migration versions must be integers >= 1")
    if len(set(versions)) != len(versions):
        raise ValueError(f"{component}: duplicate migration versions {versions}")

    _commit(db)
    current = schema_version(db, component)
    latest = versions[-1] if versions else 0
    if current > latest:
        raise SchemaTooNewError(
            f"{component}: database schema is version {current} but this build only knows version "
            f"{latest}. Update the application or restore an older backup.",
            component=component, version=current)
    pending = [m for m in steps if m.version > current]
    if not pending:
        return MigrationResult(component, current, current)

    try:
        with transaction(db):
            _ensure_schema_table(db)
    except sqlite3.Error as exc:
        raise MigrationError(f"{component}: could not prepare the schema version table: {exc}",
                             component=component) from exc

    applied: list[int] = []
    backups: list[Path] = []
    last_backup: Path | None = None
    version = current
    for step in pending:
        if step.irreversible:
            source = _database_file(db)
            if source is not None:
                folder = Path(backup_dir) if backup_dir is not None else source.parent / BACKUPS_DIRNAME
                target = _unique(folder / f"{source.stem}-before-{_safe_name(component)}-"
                                          f"v{step.version}-{_stamp()}.sqlite3")
                try:
                    last_backup = backup_database(db, target)
                except StorageError as exc:
                    raise MigrationError(
                        f"{component}: no backup could be written before irreversible migration "
                        f"{step.version}; migration not applied ({exc})",
                        component=component, version=step.version) from exc
                backups.append(last_backup)
        try:
            with transaction(db):
                _run_step(db, step.apply)
                db.execute(
                    f"INSERT INTO {SCHEMA_TABLE}(component, version, updated_at) VALUES (?,?,?) "
                    "ON CONFLICT(component) DO UPDATE SET version=excluded.version, "
                    "updated_at=excluded.updated_at", (component, step.version, _iso()))
        except Exception as exc:
            label = f" ({step.description})" if step.description else ""
            hint = f" A copy from before this step is at {last_backup}." if step.irreversible and last_backup \
                else ""
            raise MigrationError(
                f"{component}: migration {step.version}{label} failed and was rolled back; "
                f"schema stays at version {version}: {exc}.{hint}",
                component=component, version=step.version,
                backup=last_backup if step.irreversible else None) from exc
        version = step.version
        applied.append(version)
        log.info("migrated %s to schema version %s %s", component, version, step.description)
    return MigrationResult(component, current, version, tuple(applied), tuple(backups))


# -------------------------------------------------------------------------------------- key/value table

KV_TABLE = "kv"


def _kv_ensure(db: sqlite3.Connection, table: str) -> None:
    db.execute(f"CREATE TABLE IF NOT EXISTS {_quote(table)}("
               "namespace TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, updated_at REAL NOT NULL, "
               "PRIMARY KEY(namespace, key)) WITHOUT ROWID")


@contextmanager
def _autocommit(db: sqlite3.Connection) -> Iterator[None]:
    """Commit after the block unless the caller already had a transaction open (then it is theirs)."""
    own = not db.in_transaction or _pep249_managed(db)
    try:
        yield
    except BaseException:
        if own:
            _rollback(db)
        raise
    if own:
        _commit(db)


class KV:
    """Small JSON key/value store for one tool inside the shared database.

    ``KV(ctx.db, "timer")`` gives a tool durable odds and ends (last selected tab, window split, a draft)
    without designing a table. Values are any JSON type. All namespaces share the table ``kv``.

    Writes commit immediately, unless the caller has a transaction open, in which case the write joins it.
    """

    def __init__(self, db: sqlite3.Connection, namespace: str, table: str = KV_TABLE):
        if not namespace:
            raise ValueError("namespace must be non-empty")
        self.db = db
        self.namespace = namespace
        self.table = table
        try:
            with _autocommit(db):
                _kv_ensure(db, table)
        except sqlite3.OperationalError as exc:
            # Read-only or momentarily locked database: reads still work (an absent table reads as
            # empty) and the first write tries to create the table again.
            log.debug("kv table not ensured for %s: %s", namespace, exc)

    def _select(self, sql: str, params: tuple) -> list:
        try:
            return self.db.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return []
            raise

    def _ensure(self) -> None:
        _kv_ensure(self.db, self.table)

    def get(self, key: str, default: Any = None) -> Any:
        rows = self._select(f"SELECT value FROM {_quote(self.table)} WHERE namespace=? AND key=?",
                            (self.namespace, key))
        row = rows[0] if rows else None
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except (*_JSON_ERRORS, TypeError):
            return default

    def set(self, key: str, value: Any) -> None:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        with _autocommit(self.db):
            self._ensure()
            self.db.execute(
                f"INSERT INTO {_quote(self.table)}(namespace, key, value, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(namespace, key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at", (self.namespace, key, text, _now()))

    def set_many(self, values: Mapping[str, Any]) -> None:
        rows = [(self.namespace, k, json.dumps(v, ensure_ascii=False, allow_nan=False), _now())
                for k, v in values.items()]
        with _autocommit(self.db):
            self._ensure()
            self.db.executemany(
                f"INSERT INTO {_quote(self.table)}(namespace, key, value, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(namespace, key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at", rows)

    def delete(self, key: str) -> bool:
        with _autocommit(self.db):
            self._ensure()
            cursor = self.db.execute(f"DELETE FROM {_quote(self.table)} WHERE namespace=? AND key=?",
                                     (self.namespace, key))
        return cursor.rowcount > 0

    def keys(self, prefix: str = "") -> list[str]:
        rows = self._select(f"SELECT key FROM {_quote(self.table)} WHERE namespace=? ORDER BY key",
                            (self.namespace,))
        return [row[0] for row in rows if row[0].startswith(prefix)]

    def items(self, prefix: str = "") -> dict[str, Any]:
        return {key: self.get(key) for key in self.keys(prefix)}

    def updated_at(self, key: str) -> float | None:
        """Unix time of the last write to ``key`` (None when absent)."""
        rows = self._select(f"SELECT updated_at FROM {_quote(self.table)} WHERE namespace=? AND key=?",
                            (self.namespace, key))
        return float(rows[0][0]) if rows else None

    def clear(self) -> int:
        with _autocommit(self.db):
            self._ensure()
            cursor = self.db.execute(f"DELETE FROM {_quote(self.table)} WHERE namespace=?",
                                     (self.namespace,))
        return cursor.rowcount

    def __contains__(self, key: str) -> bool:
        return self.updated_at(key) is not None


def kv_get(db: sqlite3.Connection, namespace: str, key: str, default: Any = None) -> Any:
    return KV(db, namespace).get(key, default)


def kv_set(db: sqlite3.Connection, namespace: str, key: str, value: Any) -> None:
    KV(db, namespace).set(key, value)


def kv_delete(db: sqlite3.Connection, namespace: str, key: str) -> bool:
    return KV(db, namespace).delete(key)


def kv_keys(db: sqlite3.Connection, namespace: str, prefix: str = "") -> list[str]:
    return KV(db, namespace).keys(prefix)


# ---------------------------------------------------------------------------------------------- cache

def format_age(seconds: float) -> str:
    """Human age for "data from ..." labels: ``just now``, ``5 min ago``, ``3 h ago``, ``2 d ago``."""
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"


@dataclass(frozen=True)
class CacheEntry:
    """A cached payload with enough provenance to label it honestly in the UI."""
    key: str
    data: bytes
    kind: str                       # "json" or "bytes"
    stored_at: float                # unix time it was written
    ttl: float | None               # seconds it stays fresh; None = never expires
    meta: dict = field(default_factory=dict)

    @property
    def age(self) -> float:
        return max(0.0, _now() - self.stored_at)

    @property
    def expires_at(self) -> float | None:
        return None if self.ttl is None else self.stored_at + self.ttl

    @property
    def stale(self) -> bool:
        return self.ttl is not None and _now() >= self.stored_at + self.ttl

    @property
    def stored_at_iso(self) -> str:
        return _iso(self.stored_at)

    @property
    def age_text(self) -> str:
        return format_age(self.age)

    def json(self) -> Any:
        return json.loads(self.data.decode("utf-8"))

    def text(self, encoding: str = "utf-8") -> str:
        return self.data.decode(encoding)


class Cache:
    """File cache with TTL and stale reads, under ``<XDG cache>/<namespace>/``.

    Everything here is replaceable: never store user-authored data. Each entry is a single file (JSON
    header line + payload) written atomically. The cache is best effort: ``put_*`` returns False instead of
    raising when the disk is full, and a damaged entry reads as a miss and is removed.

    Typical offline-tolerant fetch::

        cache = Cache("price_checker")
        entry = cache.get(url)                      # fresh only
        if entry is None:
            try:
                cache.put_json(url, fetch(url), ttl=900)
            except NetworkError:
                entry = cache.get(url, allow_stale=True)   # last good result; show entry.age_text
    """

    _HEADER_VERSION = 1
    _CLOCK_SLACK = 300.0            # seconds an entry may lie in the future and still count as fresh

    def __init__(self, namespace: str, root: str | os.PathLike | None = None):
        if not namespace:
            raise ValueError("namespace must be non-empty")
        self.namespace = namespace
        base = Path(root) if root is not None else cache_dir(False)
        self.dir = base / _safe_name(namespace)

    def _file(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.dir / digest[:2] / f"{digest}.cache"

    def _put(self, key: str, payload: bytes, kind: str, ttl: float | None, meta: Mapping | None) -> bool:
        header = {"v": self._HEADER_VERSION, "key": key, "kind": kind, "stored_at": _now(),
                  "ttl": None if ttl is None else float(ttl), "meta": dict(meta or {})}
        blob = json.dumps(header, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n" + payload
        try:
            atomic_write(self._file(key), blob, fsync=False)
        except OSError as exc:
            log.warning("cache write skipped for %s/%s: %s", self.namespace, key, exc)
            return False
        return True

    def put_bytes(self, key: str, data: bytes, ttl: float | None = None, meta: Mapping | None = None) -> bool:
        """Store raw bytes. ``ttl`` in seconds (None = fresh forever). Returns False if it could not be
        written."""
        return self._put(key, bytes(data), "bytes", ttl, meta)

    def put_json(self, key: str, obj: Any, ttl: float | None = None, meta: Mapping | None = None) -> bool:
        """Store a JSON-serialisable object. Raises TypeError/ValueError if it is not serialisable."""
        payload = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return self._put(key, payload, "json", ttl, meta)

    def get(self, key: str, *, allow_stale: bool = False, max_age: float | None = None) -> CacheEntry | None:
        """The entry for ``key``, or None on a miss.

        By default only a fresh entry is returned. ``allow_stale=True`` also returns expired entries (check
        ``entry.stale`` / ``entry.age_text``). ``max_age`` (seconds) lets the reader apply a stricter
        freshness limit than the TTL stored by the writer; it is ignored with ``allow_stale=True``.
        """
        path = self._file(key)
        try:
            blob = path.read_bytes()
        except OSError:
            return None
        try:
            head, payload = blob.split(b"\n", 1)
            header = json.loads(head.decode("ascii"))
            if not isinstance(header, dict):
                raise ValueError("header is not an object")
            if header.get("key") != key:
                raise ValueError("key mismatch")
            ttl = header["ttl"]
            entry = CacheEntry(key=key, data=payload, kind=str(header["kind"]),
                               stored_at=float(header["stored_at"]),
                               ttl=None if ttl is None else float(ttl), meta=dict(header.get("meta") or {}))
            if not math.isfinite(entry.stored_at) or (entry.ttl is not None and math.isnan(entry.ttl)):
                raise ValueError("non-finite timestamp")
        except (*_JSON_ERRORS, KeyError, TypeError):
            log.warning("discarding damaged cache entry %s", path)
            with suppress(OSError):
                path.unlink()
            return None
        if not allow_stale:
            # An entry stamped in the future (the clock was set back) cannot be trusted to be fresh.
            if entry.stale or entry.stored_at > _now() + self._CLOCK_SLACK \
                    or (max_age is not None and entry.age > max_age):
                return None
        return entry

    def get_json(self, key: str, default: Any = None, *, allow_stale: bool = False,
                 max_age: float | None = None) -> Any:
        entry = self.get(key, allow_stale=allow_stale, max_age=max_age)
        if entry is None:
            return default
        try:
            return entry.json()
        except _JSON_ERRORS:
            log.warning("discarding damaged cache entry for %s/%s", self.namespace, key)
            self.delete(key)
            return default

    def get_bytes(self, key: str, default: bytes | None = None, *, allow_stale: bool = False,
                  max_age: float | None = None) -> bytes | None:
        entry = self.get(key, allow_stale=allow_stale, max_age=max_age)
        return default if entry is None else entry.data

    def delete(self, key: str) -> bool:
        try:
            self._file(key).unlink()
        except OSError:
            return False
        return True

    def _files(self) -> list[Path]:
        return sorted(self.dir.glob("*/*.cache")) if self.dir.is_dir() else []

    def clear(self) -> int:
        """Remove every entry of this namespace. Returns how many were removed."""
        count = 0
        for path in self._files():
            with suppress(OSError):
                path.unlink()
                count += 1
        return count

    def prune(self, older_than: float | None = None) -> int:
        """Remove expired entries, or with ``older_than`` (seconds) everything stored longer ago than
        that, fresh or not. Stale entries are otherwise kept on purpose so offline reads keep working."""
        removed = 0
        now = _now()
        for path in self._files():
            try:
                with open(path, "rb") as handle:
                    header = json.loads(handle.readline().decode("ascii"))
                stored, ttl = float(header["stored_at"]), header["ttl"]
                drop = (now - stored > older_than) if older_than is not None \
                    else (ttl is not None and now >= stored + float(ttl))
            except (OSError, *_JSON_ERRORS, KeyError, TypeError):
                drop = True
            if drop:
                with suppress(OSError):
                    path.unlink()
                    removed += 1
        return removed

    def size_bytes(self) -> int:
        total = 0
        for path in self._files():
            with suppress(OSError):
                total += path.stat().st_size
        return total


# -------------------------------------------------------------------------------------------- secrets

@dataclass(frozen=True)
class SecretStatus:
    """Where secrets are kept right now; show ``detail`` in the UI so the user knows."""
    backend: str        # "secret-service" or "file"
    secure: bool        # True only when the desktop keyring encrypts the secret at rest
    detail: str


class SecretStore:
    """Account tokens and API keys.

    Preferred backend: the desktop Secret Service (GNOME Keyring, KWallet's Secret Service bridge,
    KeePassXC) through the ``secret-tool`` command from libsecret-tools. When that is not installed or no
    keyring answers, secrets go to ``<data>/secrets.json`` with mode 0600: **not encrypted**, only
    protected by file permissions. ``status`` always says which one is in use and why.

    ``backend``: ``"auto"`` (default; the ``POE2MT_SECRET_BACKEND`` environment variable may force
    ``file`` or ``secret-service``), ``"secret-service"`` or ``"file"``. A forced Secret Service that does
    not work raises ``SecretError`` rather than silently writing a plain file.

    Detection asks the session bus (``gdbus``) whether ``org.freedesktop.secrets`` is running or
    activatable, which never triggers an unlock prompt; without ``gdbus`` a ``secret-tool lookup`` is tried.
    Reading or writing may make the desktop show its "unlock keyring" dialog, so calls can block for up to
    ``timeout`` seconds: call them off the GTK thread. An empty string is not a storable secret (the
    keyring cannot tell it from "absent"); use ``delete``.

    The fallback file is never included in backup archives.
    """

    PROBE_TIMEOUT = 3.0

    def __init__(self, service: str = APP_NAME, *, backend: str = "auto",
                 fallback_path: str | os.PathLike | None = None, tool: str | None = None,
                 timeout: float = 60.0):
        if backend == "auto":
            backend = os.environ.get("POE2MT_SECRET_BACKEND", "auto").strip().lower() or "auto"
        if backend not in ("auto", "secret-service", "file"):
            raise ValueError(f"unknown secret backend {backend!r}")
        self.service = service
        self._requested = backend
        self._tool = tool
        self._timeout = timeout
        self._fallback = Path(fallback_path) if fallback_path is not None else data_dir(False) / SECRETS_FILENAME
        self._status: SecretStatus | None = None
        self._lock = threading.RLock()

    # -- backend selection

    @property
    def fallback_path(self) -> Path:
        return self._fallback

    def _file_status(self, reason: str) -> SecretStatus:
        return SecretStatus("file", False,
                            f"{reason} Secrets are stored unencrypted in {self._fallback}, readable only by "
                            "your user account (mode 0600).")

    def _run(self, args: list[str], stdin: str | None = None,
             timeout: float | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([self._tool_path(), *args], input=stdin, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=self._timeout if timeout is None else timeout, check=False)

    def _bus_has_secret_service(self) -> bool | None:
        """Ask the session bus without touching the keyring. None = cannot tell (no gdbus)."""
        gdbus = shutil.which("gdbus")
        if not gdbus:
            return None
        try:
            for method in ("ListNames", "ListActivatableNames"):
                result = subprocess.run(
                    [gdbus, "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path",
                     "/org/freedesktop/DBus", "--method", f"org.freedesktop.DBus.{method}"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=min(self.PROBE_TIMEOUT, self._timeout), check=False)
                if result.returncode != 0:
                    return False                       # no session bus at all
                if "'org.freedesktop.secrets'" in result.stdout:
                    return True
        except (OSError, subprocess.TimeoutExpired):
            return False
        return False

    def _tool_path(self) -> str:
        return self._tool or shutil.which("secret-tool") or ""

    def _probe(self) -> tuple[bool, str]:
        """Is a Secret Service reachable? Returns (ok, reason-if-not)."""
        if not self._tool_path():
            return False, "The secret-tool command (package libsecret-tools) is not installed."
        unavailable = "No desktop keyring (Secret Service) is available in this session."
        # An explicitly supplied tool (tests, custom wrappers) is probed directly.
        on_bus = self._bus_has_secret_service() if self._tool is None else None
        if on_bus is not None:
            return (True, "") if on_bus else (False, unavailable)
        try:
            result = self._run(["lookup", "service", self.service, "account", "__availability_probe__"],
                               timeout=min(self.PROBE_TIMEOUT, self._timeout))
        except subprocess.TimeoutExpired:
            return False, "The desktop keyring (Secret Service) did not answer."
        except OSError as exc:
            return False, f"secret-tool could not be started ({exc})."
        # Found (0) or cleanly not found (1 with nothing on stderr) both prove a working service.
        if result.returncode == 0 or (result.returncode == 1 and not result.stderr.strip()):
            return True, ""
        return False, unavailable

    @property
    def status(self) -> SecretStatus:
        """Resolve (once) and describe the backend in use."""
        with self._lock:
            if self._status is None:
                if self._requested == "file":
                    self._status = self._file_status("The file backend was selected explicitly.")
                else:
                    ok, reason = self._probe()
                    if ok:
                        self._status = SecretStatus("secret-service", True,
                                                    "Secrets are kept in the desktop keyring (Secret Service).")
                    elif self._requested == "secret-service":
                        raise SecretError(f"Secret Service was required but is unavailable. {reason}")
                    else:
                        self._status = self._file_status(reason)
                        log.warning("secret storage: %s", self._status.detail)
            return self._status

    @property
    def backend(self) -> str:
        return self.status.backend

    @property
    def secure(self) -> bool:
        return self.status.secure

    # -- file backend

    def _file_load(self) -> dict[str, str]:
        try:
            raw = self._fallback.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise SecretError(f"cannot read {self._fallback}: {exc}") from exc
        with suppress(OSError):          # repair permissions if something loosened them
            if stat.S_IMODE(os.stat(self._fallback).st_mode) & 0o077:
                os.chmod(self._fallback, 0o600)
                log.warning("tightened permissions of %s to 0600", self._fallback)
        try:
            doc = json.loads(raw.decode("utf-8"))
            secrets = doc["secrets"]
            if not isinstance(secrets, dict):
                raise ValueError("unexpected structure")
        except (*_JSON_ERRORS, KeyError, TypeError):
            target = _unique(self._fallback.with_name(f"{self._fallback.name}.corrupt-{_stamp()}"))
            with suppress(OSError):
                os.replace(self._fallback, target)
            log.warning("secret file was corrupt and has been moved to %s", target)
            return {}
        return {str(k): v for k, v in secrets.items() if isinstance(v, str) and v}

    def _file_save(self, secrets: Mapping[str, str]) -> None:
        try:
            if secrets:
                atomic_write_json(self._fallback, {"version": 1, "secrets": dict(secrets)}, mode=0o600)
            else:
                with suppress(FileNotFoundError):
                    self._fallback.unlink()
        except OSError as exc:
            raise SecretError(f"cannot write {self._fallback}: {exc}") from exc

    # -- secret-tool backend

    def _attrs(self, name: str) -> list[str]:
        return ["service", self.service, "account", name]

    def _tool_call(self, args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
        try:
            return self._run(args, stdin)
        except subprocess.TimeoutExpired as exc:
            raise SecretError("the desktop keyring did not answer (is it locked?)") from exc
        except OSError as exc:
            raise SecretError(f"secret-tool could not be started: {exc}") from exc

    # -- public API

    def get(self, name: str) -> str | None:
        """The secret called ``name``, or None when there is none."""
        with self._lock:
            if self.backend == "file":
                return self._file_load().get(name)
            result = self._tool_call(["lookup", *self._attrs(name)])
            if result.returncode == 0 and result.stdout:
                return result.stdout          # secret-tool adds no newline when stdout is a pipe
            if result.stderr.strip():
                raise SecretError(f"keyring lookup failed: {result.stderr.strip()}")
            # Not in the keyring: adopt a value left in the fallback file from a session without keyring.
            leftovers = self._file_load() if self._fallback.exists() else {}
            if name in leftovers:
                value = leftovers[name]
                try:
                    self._set_service(name, value)
                    del leftovers[name]
                    self._file_save(leftovers)
                except SecretError as exc:
                    log.warning("could not move secret %s into the keyring: %s", name, exc)
                return value
            return None

    def _set_service(self, name: str, value: str) -> None:
        result = self._tool_call(["store", f"--label=OpenExile: {name}", *self._attrs(name)], stdin=value)
        if result.returncode != 0:
            raise SecretError(f"keyring refused to store the secret: {result.stderr.strip() or 'unknown error'}")

    def set(self, name: str, value: str) -> None:
        """Store ``value``. Raises ``SecretError`` if it could not be stored (nothing is stored then)."""
        if not name or not isinstance(value, str) or not value:
            raise ValueError("secret name and value must be non-empty strings (use delete() to remove)")
        if "\x00" in value:
            raise ValueError("secret must not contain NUL characters")
        with self._lock:
            if self.backend == "file":
                secrets = self._file_load()
                secrets[name] = value
                self._file_save(secrets)
            else:
                self._set_service(name, value)
                self._forget_plain_copy(name)

    def _forget_plain_copy(self, name: str) -> None:
        """Drop an older copy of ``name`` from the unencrypted fallback file once the keyring has it."""
        try:
            if self._fallback.exists():
                leftovers = self._file_load()
                if leftovers.pop(name, None) is not None:
                    self._file_save(leftovers)
        except SecretError as exc:
            log.warning("could not remove the old plain-text copy of secret %s: %s", name, exc)

    def delete(self, name: str) -> bool:
        """Remove the secret from every place it may be. Returns True if something was removed."""
        with self._lock:
            removed = False
            if self._fallback.exists():
                secrets = self._file_load()
                if secrets.pop(name, None) is not None:
                    self._file_save(secrets)
                    removed = True
            if self.backend == "secret-service":
                found = self._tool_call(["lookup", *self._attrs(name)])
                existed = found.returncode == 0 and bool(found.stdout)
                result = self._tool_call(["clear", *self._attrs(name)])
                if result.returncode != 0:
                    raise SecretError(f"keyring refused to delete the secret: {result.stderr.strip()}")
                removed = removed or existed
            return removed


# ------------------------------------------------------------------------------------- backup archive

BACKUP_FORMAT = "poe2-multitool-backup"
BACKUP_FORMAT_VERSION = 1
_MANIFEST_NAME = "manifest.json"
_ARC_SETTINGS = "settings/settings.json"
_ARC_DATABASE = "database/database.sqlite3"
_ARC_FILES = "files/"
_ARC_CONFIG = "config/"
#: Other config files written by core services (core.commands shortcut bindings, core.overlay positions).
BACKUP_CONFIG_FILES = ("shortcuts.json", "overlays.json")
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class BackupManifest:
    """Parsed ``manifest.json`` of a backup archive."""
    created_at: str
    format_version: int
    counts: dict                      # {"settings": n, "user_files": n, "database_tables": {table: rows}}
    schema_versions: dict             # {"component": version}
    files: tuple                      # ({"path", "role", "size", "sha256"}, ...)
    path: Path | None = None          # the archive it was read from / written to
    raw: dict = field(default_factory=dict)

    @property
    def has_settings(self) -> bool:
        return any(f["role"] == "settings" for f in self.files)

    @property
    def has_database(self) -> bool:
        return any(f["role"] == "database" for f in self.files)

    @property
    def total_bytes(self) -> int:
        return sum(int(f["size"]) for f in self.files)


@dataclass(frozen=True)
class ImportResult:
    manifest: BackupManifest
    safety_backup: Path | None        # archive of the state from just before the import (undo point)
    settings_restored: bool
    database_restored: bool
    files_restored: int


def default_backup_name() -> str:
    """Suggested file name for an export: ``poe2-multitool-backup-20261129T101502Z.zip``."""
    return f"{APP_NAME}-backup-{_stamp()}.zip"


def _excluded(rel: PurePosixPath) -> bool:
    """User-file paths (relative to the data dir) that never travel in an archive."""
    parts = rel.parts
    if not parts:
        return True
    top = parts[0]
    if top == BACKUPS_DIRNAME or top.startswith(".import-") or top.startswith(".export-"):
        return True
    if len(parts) == 1:
        if top == DB_FILENAME or top.startswith(DB_FILENAME + "-") or top.startswith(DB_FILENAME + "."):
            return True
        if top == SECRETS_FILENAME or top.startswith(SECRETS_FILENAME + "."):
            return True
    return rel == _CAPTURE_GRANT or _is_temp_name(parts[-1])


_warned_names: set[str] = set()


def _archivable_name(rel: str) -> bool:
    """Can this relative path travel in an archive? Names that are not valid UTF-8 (they reach Python
    as lone surrogates) or contain NUL cannot. Such files are neither exported nor touched by an import."""
    try:
        rel.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in rel


def _user_files(data: Path, exclude: Sequence[str] = ()) -> list[PurePosixPath]:
    """Regular files below the data dir that count as user-authored (sorted, relative, POSIX)."""
    found: list[PurePosixPath] = []
    if not data.is_dir():
        return found
    for folder, dirs, files in os.walk(data, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            full = Path(folder) / name
            if full.is_symlink() or not full.is_file():
                continue
            rel = PurePosixPath(full.relative_to(data).as_posix())
            if not _archivable_name(str(rel)):
                if str(rel) not in _warned_names:
                    _warned_names.add(str(rel))
                    log.warning("file name cannot be stored in a backup archive, left alone: %r", str(rel))
                continue
            if _excluded(rel) or any(fnmatch.fnmatch(str(rel), pattern) for pattern in exclude):
                continue
            found.append(rel)
    return sorted(found)


def _read_settings_doc(raw: bytes) -> dict:
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("settings"), dict):
        raise ValueError("settings file has an unexpected structure")
    return doc["settings"]


def _zip_add(archive: zipfile.ZipFile, name: str, source: Path, role: str) -> dict:
    digest, size = hashlib.sha256(), 0
    info = zipfile.ZipInfo(name, date_time=time.gmtime(_now())[:6])
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o600 << 16
    with open(source, "rb") as src, archive.open(info, "w", force_zip64=True) as dst:
        while chunk := src.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
            dst.write(chunk)
    entry = {"path": name, "role": role, "size": size, "sha256": digest.hexdigest()}
    if role == "file":
        with suppress(OSError):
            entry["mode"] = stat.S_IMODE(os.stat(source).st_mode) & 0o777
    return entry


def export_backup(dest: str | os.PathLike, *, paths: Paths | None = None,
                  db: sqlite3.Connection | None = None, exclude: Sequence[str] = ()) -> BackupManifest:
    """Write settings + database + user files to one ``.zip`` archive with a manifest.

    ``dest``     archive path, or an existing directory (then ``default_backup_name()`` is used inside it).
    ``paths``    which installation to export (default: the XDG locations).
    ``db``       the open shared connection. Pass it whenever the app is running so the snapshot is
                 consistent; without it the database file is read. Work left uncommitted on the
                 connection is committed first (see ``backup_database``).
    ``exclude``  extra glob patterns (relative to the data dir) for user files to leave out.

    Contents: ``manifest.json``; ``settings/settings.json``; ``database/database.sqlite3`` (an
    online-backup snapshot); ``files/<path relative to the data dir>``. Never included: cache, state,
    secrets, the ``backups/`` folder, temporary files, symlinks. The archive appears at ``dest`` only when
    complete. Raises ``BackupError``; a failed export leaves no partial archive.
    """
    paths = paths or Paths.default()
    dest = Path(dest)
    if dest.is_dir():
        dest = dest / default_backup_name()
    work: Path | None = None
    tmp_path: Path | None = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".export-", dir=dest.parent))
        tmp_path = work / "archive.zip"
        entries: list[dict] = []
        counts: dict[str, Any] = {"settings": 0, "user_files": 0, "database_tables": {}}
        versions: dict[str, int] = {}
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as archive:
            if paths.settings_file.is_file():
                try:
                    counts["settings"] = len(_read_settings_doc(paths.settings_file.read_bytes()))
                except _JSON_ERRORS as exc:
                    log.warning("settings file is not valid and is left out of the backup: %s", exc)
                else:
                    entries.append(_zip_add(archive, _ARC_SETTINGS, paths.settings_file, "settings"))

            for name in BACKUP_CONFIG_FILES:
                source = paths.config / name
                if not source.is_file():
                    continue
                try:
                    json.loads(source.read_text(encoding="utf-8"))
                except (*_JSON_ERRORS, OSError) as exc:
                    log.warning("%s is not valid and is left out of the backup: %s", name, exc)
                    continue
                entries.append(_zip_add(archive, _ARC_CONFIG + name, source, "config"))

            snapshot = work / "database.sqlite3"
            if db is not None:
                backup_database(db, snapshot)
            elif paths.database_file.is_file():
                with _open_readonly(paths.database_file) as source:
                    backup_database(source, snapshot)
            if snapshot.is_file():
                with closing(sqlite3.connect(snapshot)) as conn:
                    counts["database_tables"] = table_counts(conn)
                    versions = schema_versions(conn)
                entries.append(_zip_add(archive, _ARC_DATABASE, snapshot, "database"))

            for rel in _user_files(paths.data, exclude):
                entries.append(_zip_add(archive, _ARC_FILES + str(rel), paths.data / rel, "file"))
                counts["user_files"] += 1

            manifest = {
                "format": BACKUP_FORMAT, "format_version": BACKUP_FORMAT_VERSION, "app": APP_NAME,
                "created_at": _iso(), "counts": counts, "schema_versions": versions, "files": entries,
            }
            archive.writestr(_MANIFEST_NAME, json.dumps(manifest, indent=2, sort_keys=True))
        with open(tmp_path, "rb") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        _fsync_dir(dest.parent)
    except (OSError, sqlite3.Error, StorageError, zipfile.BadZipFile, zipfile.LargeZipFile,
            UnicodeError) as exc:
        raise BackupError(f"backup export to {dest} failed: {exc}") from exc
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
    return _manifest_from(manifest, dest)


def _manifest_from(doc: dict, path: Path | None) -> BackupManifest:
    return BackupManifest(created_at=str(doc.get("created_at", "")), format_version=int(doc["format_version"]),
                          counts=dict(doc["counts"]), schema_versions=dict(doc.get("schema_versions") or {}),
                          files=tuple(doc["files"]), path=path, raw=doc)


def _valid_member(entry: Any) -> str:
    """Validate one manifest file entry and return its archive path. Raises ValueError."""
    if not isinstance(entry, dict):
        raise ValueError("file entry is not an object")
    name, role = entry.get("path"), entry.get("role")
    size, mode = entry.get("size"), entry.get("mode")
    if not isinstance(name, str) or not isinstance(size, int) or isinstance(size, bool) or size < 0 \
            or not isinstance(entry.get("sha256"), str):
        raise ValueError(f"incomplete file entry {name!r}")
    if mode is not None and (not isinstance(mode, int) or isinstance(mode, bool) or not 0 <= mode <= 0o777):
        raise ValueError(f"invalid file mode for {name!r}")
    if role == "settings" and name == _ARC_SETTINGS:
        return name
    if role == "database" and name == _ARC_DATABASE:
        return name
    if role == "config" and name.startswith(_ARC_CONFIG) and name[len(_ARC_CONFIG):] in BACKUP_CONFIG_FILES:
        return name
    if role == "file" and name.startswith(_ARC_FILES):
        rel = name[len(_ARC_FILES):]
        parts = rel.split("/")
        # ":" and "\\" are ordinary file-name characters on Linux ("12:30 notes.txt") and the exporter
        # writes them; they are only dangerous where they are path syntax.
        foreign = os.sep != "/" and ("\\" in rel or ":" in rel)
        if (not rel or foreign or rel.startswith("/") or not _archivable_name(rel)
                or any(p in ("", ".", "..") for p in parts)):
            raise ValueError(f"unsafe path in archive: {name!r}")
        # Older archives may contain a capture grant. Validate it, then skip it on restore.
        if _excluded(PurePosixPath(rel)) and PurePosixPath(rel) != _CAPTURE_GRANT:
            raise ValueError(f"archive tries to write a protected path: {name!r}")
        return name
    raise ValueError(f"unexpected archive entry {name!r} with role {role!r}")


def _stage(archive_path: Path, stage: Path) -> BackupManifest:
    """Validate ``archive_path`` completely while extracting it into ``stage``. Raises BackupError."""
    try:
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            if _MANIFEST_NAME not in names:
                raise BackupError("not an OpenExile backup: manifest.json is missing")
            if archive.getinfo(_MANIFEST_NAME).file_size > _MAX_MANIFEST_BYTES:
                raise BackupError("backup manifest is implausibly large")
            try:
                doc = json.loads(archive.read(_MANIFEST_NAME).decode("utf-8"))
            except _JSON_ERRORS as exc:
                raise BackupError(f"backup manifest is not valid JSON: {exc}") from exc
            if not isinstance(doc, dict) or doc.get("format") != BACKUP_FORMAT:
                raise BackupError("not an OpenExile backup: wrong format marker")
            version = doc.get("format_version")
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise BackupError("backup manifest has no usable format version")
            if version > BACKUP_FORMAT_VERSION:
                raise BackupError(f"backup format version {version} is newer than this build supports "
                                  f"({BACKUP_FORMAT_VERSION}); update the application")
            counts, entries = doc.get("counts"), doc.get("files")
            recorded = doc.get("schema_versions")
            if not isinstance(counts, dict) or not isinstance(entries, list) \
                    or not isinstance(counts.get("database_tables", {}), dict) \
                    or not (recorded is None or isinstance(recorded, dict)):
                raise BackupError("backup manifest is incomplete")
            try:
                listed = [_valid_member(entry) for entry in entries]
            except ValueError as exc:
                raise BackupError(f"backup manifest rejected: {exc}") from exc
            if len(set(listed)) != len(listed) or len(set(names)) != len(names):
                raise BackupError("backup contains duplicate entries")
            extra = sorted(set(names) - set(listed) - {_MANIFEST_NAME})
            missing = sorted(set(listed) - set(names))
            if missing:
                raise BackupError(f"backup is incomplete: {len(missing)} file(s) missing, e.g. {missing[0]}")
            if extra:
                raise BackupError(f"backup contains {len(extra)} file(s) not in its manifest, e.g. {extra[0]}")

            for entry in entries:
                name, size = entry["path"], entry["size"]
                if archive.getinfo(name).file_size != size:
                    raise BackupError(f"size mismatch for {name}")
                target = stage.joinpath(*name.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                digest, written = hashlib.sha256(), 0
                with archive.open(name) as src, open(target, "wb") as dst:
                    while chunk := src.read(_CHUNK):
                        written += len(chunk)
                        if written > size:
                            raise BackupError(f"{name} is larger than its manifest says")
                        digest.update(chunk)
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                if written != size or digest.hexdigest() != entry["sha256"]:
                    raise BackupError(f"checksum mismatch for {name}: the archive is damaged")
                if entry["role"] == "file" and entry.get("mode") is not None:
                    os.chmod(target, entry["mode"] | 0o600)      # the owner can always read and replace it
    except zipfile.BadZipFile as exc:
        raise BackupError(f"{archive_path.name} is not a readable backup archive: {exc}") from exc
    except (OSError, EOFError, zlib.error, zipfile.LargeZipFile, NotImplementedError, RuntimeError) as exc:
        raise BackupError(f"could not read backup {archive_path.name}: {exc}") from exc

    manifest = _manifest_from(doc, archive_path)
    files = sum(1 for e in entries if e["role"] == "file")
    if counts.get("user_files") != files:
        raise BackupError(f"backup lists {counts.get('user_files')} user files but contains {files}")
    if manifest.has_settings:
        try:
            found = len(_read_settings_doc((stage / _ARC_SETTINGS).read_bytes()))
        except (*_JSON_ERRORS, OSError) as exc:
            raise BackupError(f"settings in the backup are not valid: {exc}") from exc
        if counts.get("settings") != found:
            raise BackupError(f"backup lists {counts.get('settings')} settings but contains {found}")
    elif counts.get("settings"):
        raise BackupError("backup lists settings but contains no settings file")
    if manifest.has_database:
        staged_db = stage / "database" / "database.sqlite3"
        try:
            _check_integrity(staged_db)
            with closing(sqlite3.connect(staged_db)) as conn:
                actual = table_counts(conn)
                actual_versions = schema_versions(conn)
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise BackupError(f"database in the backup is damaged: {exc}") from exc
        if actual != counts.get("database_tables"):
            raise BackupError("database row counts do not match the backup manifest")
        if doc.get("schema_versions") is not None and actual_versions != doc["schema_versions"]:
            raise BackupError("database schema versions do not match the backup manifest")
    elif counts.get("database_tables"):
        raise BackupError("backup lists database tables but contains no database")
    return manifest


def verify_backup(archive: str | os.PathLike) -> BackupManifest:
    """Fully validate an archive without changing anything and return its manifest.

    Checks: readable zip, manifest format/version, safe paths, exact file set, sizes and SHA-256 of every
    member, settings parse and key count, database integrity and per-table row counts. Raises
    ``BackupError`` describing the first problem.
    """
    archive = Path(archive)
    if not archive.is_file():
        raise BackupError(f"backup archive not found: {archive}")
    try:
        with tempfile.TemporaryDirectory(prefix="poe2mt-verify-") as tmp:
            return _stage(archive, Path(tmp))
    except OSError as exc:
        raise BackupError(f"could not verify backup: {exc}") from exc


def _move(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, target)


def _prune_empty_dirs(root: Path) -> None:
    for folder, _dirs, _files in os.walk(root, topdown=False):
        if Path(folder) != root:
            with suppress(OSError):
                os.rmdir(folder)


def _tree_files(root: Path) -> list[PurePosixPath]:
    out = []
    for folder, _dirs, files in os.walk(root):
        for name in files:
            out.append(PurePosixPath((Path(folder) / name).relative_to(root).as_posix()))
    return sorted(out)


def _remove_db_sidecars(database: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        with suppress(OSError):
            database.with_name(database.name + suffix).unlink()


def _verify_applied(manifest: BackupManifest, paths: Paths, db: sqlite3.Connection | None,
                    expected_files: int) -> None:
    """Final count validation against the live installation. Raises BackupError on any mismatch."""
    counts = manifest.counts
    if manifest.has_settings:
        found = len(_read_settings_doc(paths.settings_file.read_bytes()))
        if found != counts.get("settings"):
            raise BackupError(f"settings count after import is {found}, expected {counts.get('settings')}")
    if manifest.has_database:
        if db is not None:
            actual = table_counts(db)
        else:
            with closing(sqlite3.connect(paths.database_file)) as conn:
                actual = table_counts(conn)
        if actual != counts.get("database_tables"):
            raise BackupError("database row counts after import do not match the backup manifest")
    files = len(_user_files(paths.data))
    if files != expected_files:
        raise BackupError(f"user file count after import is {files}, expected {expected_files}")


def import_backup(archive: str | os.PathLike, *, paths: Paths | None = None,
                  db: sqlite3.Connection | None = None, settings: Settings | None = None,
                  safety_backup: bool = True) -> ImportResult:
    """Restore an archive made by ``export_backup``: all-or-nothing.

    The archive **replaces** the current state: settings file, whole database content and the full set of
    user files (files not in the archive are removed). A part the archive does not contain (no settings
    file, or no database) leaves that part of the installation as it is.

    Order of work:
      1. The archive is extracted to a staging folder and validated exactly like ``verify_backup``.
         An invalid archive changes nothing.
      2. With ``safety_backup=True`` the current state is exported to
         ``<data>/backups/pre-import-<stamp>.zip`` (returned in the result). If that cannot be written
         the import stops before changing anything.
      3. User files, database and settings are swapped in. Counts (settings keys, rows per table, user
         files) are validated again against the live installation.
      4. If anything in step 3 fails, every change is undone and ``BackupError`` is raised with
         ``rolled_back=True`` (or ``False`` if undoing itself failed; the safety archive then holds the
         previous state).

    ``db``: pass the open shared connection while the app runs; its content is replaced in place and stays
    usable (uncommitted work is discarded). Without it the database *file* is replaced, which is only safe
    when no connection is open. ``settings``: the live ``Settings`` object; it is reloaded so listeners
    fire. After a successful import, tools should re-read their data (simplest: restart the app); the
    caller should run each component's ``migrate`` again, since the archive may hold an older schema.
    """
    archive = Path(archive)
    paths = paths or Paths.default()
    if not archive.is_file():
        raise BackupError(f"backup archive not found: {archive}")
    try:
        inside = PurePosixPath(archive.resolve().relative_to(paths.data.resolve()).as_posix())
    except (ValueError, OSError):
        inside = None
    if inside is not None and not _excluded(inside):
        # It would count as a user file: moved aside, replaced and finally deleted by its own import.
        raise BackupError(f"{archive.name} is stored inside the application's data folder, which the "
                          f"import replaces. Move the archive somewhere else (or into "
                          f"{paths.backups_dir}) and import it from there.")
    stage: Path | None = None
    rollback: Path | None = None
    safety: Path | None = None
    undo: list[tuple[str, Callable[[], None]]] = []
    keep_rollback = False
    try:
        try:
            paths.ensure()
            stage = Path(tempfile.mkdtemp(prefix=f".import-stage-{_stamp()}-", dir=paths.data))
        except OSError as exc:
            raise BackupError(f"could not prepare the import: {exc}") from exc
        manifest = _stage(archive, stage)

        if db is not None:
            _rollback(db)
        if safety_backup:
            try:
                target = _unique(paths.backups_dir / f"pre-import-{_stamp()}.zip")
                safety = export_backup(target, paths=paths, db=db).path
            except BackupError as exc:
                raise BackupError(f"import cancelled, nothing was changed: the safety copy of the current "
                                  f"data could not be written ({exc})") from exc

        try:
            rollback = Path(tempfile.mkdtemp(prefix=f".import-rollback-{_stamp()}-", dir=paths.data))

            # --- user files -------------------------------------------------------------------
            def remove_replacement(target: Path) -> None:
                target.unlink(missing_ok=True)
                for parent in target.parents:
                    if parent == paths.data:
                        break
                    try:
                        parent.rmdir()
                    except OSError:
                        break

            for rel in _user_files(paths.data):
                original = paths.data / rel
                saved = rollback / "files" / rel
                _move(original, saved)
                undo.append((str(rel), lambda saved=saved, original=original: _move(saved, original)))

            staged_files = [rel for rel in _tree_files(stage / "files") if rel != _CAPTURE_GRANT]
            for rel in staged_files:
                target = paths.data / rel
                _move(stage / "files" / rel, target)
                undo.append((str(rel), lambda target=target: remove_replacement(target)))

            # --- database ---------------------------------------------------------------------
            if manifest.has_database:
                staged_db = stage / "database" / "database.sqlite3"
                saved_db = rollback / "database.sqlite3"
                if db is not None:
                    backup_database(db, saved_db)
                    undo.append(("database", lambda: restore_database(db, saved_db)))
                    restore_database(db, staged_db)
                else:
                    target_db = paths.database_file
                    existed = target_db.is_file()
                    if existed:
                        with closing(sqlite3.connect(target_db)) as conn:
                            backup_database(conn, saved_db)

                    def undo_db_file() -> None:
                        _remove_db_sidecars(target_db)
                        if existed:
                            os.replace(saved_db, target_db)
                        else:
                            with suppress(FileNotFoundError):
                                target_db.unlink()
                    undo.append(("database", undo_db_file))
                    _remove_db_sidecars(target_db)
                    os.replace(staged_db, target_db)

            # --- settings ---------------------------------------------------------------------
            if manifest.has_settings:
                try:
                    previous: bytes | None = paths.settings_file.read_bytes()
                except FileNotFoundError:
                    previous = None

                def undo_settings() -> None:
                    if previous is None:
                        with suppress(FileNotFoundError):
                            paths.settings_file.unlink()
                    else:
                        atomic_write(paths.settings_file, previous)
                    if settings is not None:
                        settings.reload()
                undo.append(("settings", undo_settings))
                atomic_write(paths.settings_file, (stage / _ARC_SETTINGS).read_bytes(), mode=0o600)

            # --- other config files (shortcut bindings, overlay positions) ----------------------
            for entry in manifest.files:
                if entry.get("role") != "config":
                    continue
                target = paths.config / entry["path"][len(_ARC_CONFIG):]
                try:
                    before: bytes | None = target.read_bytes()
                except FileNotFoundError:
                    before = None

                def undo_config(target: Path = target, before: bytes | None = before) -> None:
                    if before is None:
                        with suppress(FileNotFoundError):
                            target.unlink()
                    else:
                        atomic_write(target, before)
                undo.append((target.name, undo_config))
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(target, (stage / entry["path"]).read_bytes(), mode=0o600)

            _verify_applied(manifest, paths, db, len(staged_files))
        except Exception as exc:
            failed = []
            for label, action in reversed(undo):
                try:
                    action()
                except Exception as undo_exc:
                    failed.append(label)
                    log.error("import rollback of %s failed: %s", label, undo_exc)
            if failed:
                keep_rollback = True
                where = f" The previous state is saved in {safety}." if safety else \
                    f" Previous files remain in {rollback}."
                raise BackupError(f"import failed ({exc}) and restoring {', '.join(failed)} also failed."
                                  + where, rolled_back=False, safety_backup=safety) from exc
            raise BackupError(f"import failed and every change was undone: {exc}",
                              rolled_back=True, safety_backup=safety) from exc

        _prune_empty_dirs(paths.data)
        if settings is not None and manifest.has_settings:
            settings.reload()
        return ImportResult(manifest=manifest, safety_backup=safety,
                            settings_restored=manifest.has_settings,
                            database_restored=manifest.has_database, files_restored=len(staged_files))
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if rollback is not None and not keep_rollback:
            shutil.rmtree(rollback, ignore_errors=True)
