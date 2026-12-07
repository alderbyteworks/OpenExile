"""Game and platform discovery for OpenExile on Linux (PLT-01). GTK-free, stdlib only.

Three independent areas, all side-effect free unless a function says otherwise:

* **Game files** - Steam roots (native / Flatpak / Snap / custom), ``libraryfolders.vdf`` and
  ``appmanifest_2694490.acf`` parsing, the PoE2 install directory, the Proton prefix, the prefix's
  Documents mapping (registry, game log and directory scan, symlinks resolved), the
  ``My Games/Path of Exile 2`` folder where loot filters live, and ``logs/Client.txt``.
  Standalone / Lutris / Heroic / Bottles prefixes are supported through custom prefixes.
* **Selection** - a persisted :class:`InstallationIdentity` plus :func:`revalidate` /
  :func:`prepare_filter_write`, which must be called before every write into the game's folders.
* **Session** - :func:`probe_session` reports the display server, desktop, XWayland, nested Gamescope and
  one :class:`Capability` per platform operation; :func:`enumerate_monitors` lists outputs.

Every probe takes injectable ``env`` / ``home`` / ``which`` / ``run`` / ``proc_root`` arguments so the logic
is testable against fake trees. See ``docs/dev/platform.md``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

__all__ = [
    "POE2_APPID", "POE2_INSTALL_DIR_NAME", "GAME_DOCUMENTS_PARTS", "APP_DIR_NAME",
    "VDFError", "vdf_loads", "vdf_load", "ci_get",
    "CaseMatch", "resolve_case",
    "SteamRoot", "SteamLibrary", "AppManifest", "DocumentsMapping", "Installation",
    "InstallationIdentity", "DiscoveryReport", "PlatformConfig", "Validation", "PlatformError",
    "steam_roots", "read_libraries", "read_manifest", "find_log", "windows_to_host",
    "read_shell_folder", "settings_directory_from_log", "resolve_documents", "normalise_prefix",
    "installation_from_prefix", "discover", "discover_standalone", "list_filters",
    "config_path", "load_config", "save_config", "revalidate", "prepare_filter_write",
    "Status", "Capability", "GameProcess", "SessionReport", "probe_session", "find_game_processes",
    "diff_capabilities",
    "Monitor", "enumerate_monitors", "parse_xrandr", "parse_wlr_randr", "parse_kscreen",
    "monitors_from_gdk", "pick_monitor", "clamp_to_monitors",
]

POE2_APPID = "2694490"
#: ``installdir`` Steam uses for the game; only a fallback, the manifest value always wins.
POE2_INSTALL_DIR_NAME = "Path of Exile 2"
#: Folder below the Windows "Documents" folder that holds ``*.filter`` and ``poe2_production_Config.ini``.
GAME_DOCUMENTS_PARTS = ("My Games", "Path of Exile 2")
GAME_CONFIG_FILE = "poe2_production_Config.ini"
LOG_DIR_NAME = "logs"
LOG_FILE_NAMES = ("Client.txt", "LatestClient.txt")
APP_DIR_NAME = "poe2-multitool"
CONFIG_SCHEMA = 1

Env = Mapping[str, str]
Runner = Callable[[Sequence[str], float], "tuple[int, str, str]"]


# --------------------------------------------------------------------------------------------------------
# VDF (Valve KeyValues text) parser
# --------------------------------------------------------------------------------------------------------

class VDFError(ValueError):
    """Malformed KeyValues text. ``line`` is 1-based."""

    def __init__(self, message: str, line: int = 0):
        super().__init__(f"{message} (line {line})" if line else message)
        self.line = line


_VDF_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'"}


def _vdf_tokens(text: str):
    """Yield ``(kind, value, line)`` with kind in ``{"str", "{", "}"}``."""
    i, n, line = 0, len(text), 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
        elif ch in " \t\r\ufeff":
            i += 1
        elif ch == "/" and text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif ch in "{}":
            yield ch, ch, line
            i += 1
        elif ch == '"':
            start_line, out, i = line, [], i + 1
            while True:
                if i >= n:
                    raise VDFError("unterminated string", start_line)
                ch = text[i]
                if ch == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    out.append(_VDF_ESCAPES.get(nxt, "\\" + nxt))
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    break
                if ch == "\n":
                    line += 1
                out.append(ch)
                i += 1
            yield "str", "".join(out), start_line
        elif ch == "[":                       # platform conditional such as [$WIN32]: ignored
            end = text.find("]", i)
            if end < 0:
                raise VDFError("unterminated conditional", line)
            i = end + 1
        else:                                 # bare token
            start = i
            while i < n and text[i] not in ' \t\r\n{}"':
                i += 1
            yield "str", text[start:i], line


def vdf_loads(text: str) -> dict:
    """Parse Valve KeyValues text (``libraryfolders.vdf``, ``appmanifest_*.acf``) into nested dicts.

    Keys keep their case (use :func:`ci_get` for lookups), values are ``str`` or ``dict``. Supports quoted
    strings with backslash escapes, bare tokens, ``//`` comments and ``[$COND]`` conditionals. A key that
    appears twice with two blocks is merged; otherwise the last value wins. Raises :class:`VDFError`.
    """
    root: dict = {}
    stack = [root]
    key: Optional[str] = None
    last_line = 0
    for kind, value, line in _vdf_tokens(text):
        last_line = line
        if kind == "str":
            if key is None:
                key = value
            else:
                stack[-1][key] = value
                key = None
        elif kind == "{":
            if key is None:
                raise VDFError("block without a key", line)
            existing = stack[-1].get(key)
            child = existing if isinstance(existing, dict) else {}
            stack[-1][key] = child
            stack.append(child)
            key = None
        else:
            if key is not None:
                raise VDFError(f"key {key!r} has no value", line)
            if len(stack) == 1:
                raise VDFError("unbalanced closing brace", line)
            stack.pop()
    if key is not None:
        raise VDFError(f"key {key!r} has no value", last_line)
    if len(stack) != 1:
        raise VDFError("unexpected end of file inside a block", last_line)
    return root


def vdf_load(path: os.PathLike | str) -> dict:
    """Read and parse a VDF/ACF file. Raises ``OSError`` or :class:`VDFError`."""
    return vdf_loads(Path(path).read_text(encoding="utf-8", errors="replace"))


def ci_get(mapping: Any, *keys: str, default: Any = None) -> Any:
    """Case-insensitive nested lookup: ``ci_get(doc, "AppState", "installdir")``."""
    cur = mapping
    for key in keys:
        if not isinstance(cur, Mapping):
            return default
        if key in cur:
            cur = cur[key]
            continue
        wanted = key.casefold()
        for k, v in cur.items():
            if isinstance(k, str) and k.casefold() == wanted:
                cur = v
                break
        else:
            return default
    return cur


# --------------------------------------------------------------------------------------------------------
# Case-sensitive path handling (Windows software on a case-sensitive filesystem)
# --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CaseMatch:
    """Result of :func:`resolve_case`.

    ``path`` is the real on-disk spelling when ``exists``; otherwise the existing part followed by the
    requested spelling of the missing parts. ``ambiguous`` lists directories where several entries differ
    only by case (Wine picks one unpredictably; the user should clean that up).
    """
    path: Path
    exists: bool
    exact: bool = True
    ambiguous: tuple = ()


def _listdir(path: Path) -> list:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def resolve_case(base: os.PathLike | str, *parts: str) -> CaseMatch:
    """Resolve ``parts`` below ``base`` the way Windows would: exact spelling first, then case-insensitively.

    ``.`` is dropped and ``..`` is applied lexically but never climbs above ``base`` (the way ``C:/..`` stays
    ``C:/`` on Windows), so the result always lies lexically inside ``base``.
    """
    cur = Path(base)
    exact = True
    ambiguous: list = []
    flat: list = []
    for part in parts:
        for piece in re.split(r"[\\/]+", str(part)):
            if piece == "..":
                if flat:
                    flat.pop()
            elif piece and piece != ".":
                flat.append(piece)
    for index, part in enumerate(flat):
        candidate = cur / part
        if os.path.lexists(candidate):
            folded = [n for n in _listdir(cur) if n.casefold() == part.casefold()]
            if len(folded) > 1:
                ambiguous.append(str(cur / part))
            cur = candidate
            continue
        matches = [n for n in _listdir(cur) if n.casefold() == part.casefold()]
        if not matches:
            return CaseMatch(cur.joinpath(*flat[index:]), False, exact, tuple(ambiguous))
        if len(matches) > 1:
            ambiguous.append(str(cur / part))
        exact = False
        cur = cur / matches[0]
    return CaseMatch(cur, os.path.exists(cur), exact, tuple(ambiguous))


def _real(path: os.PathLike | str) -> str:
    return os.path.realpath(path)


# --------------------------------------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SteamRoot:
    """A Steam client data directory (the folder that contains ``steamapps/``)."""
    path: Path                      # as found (may be a symlink such as ~/.steam/steam)
    kind: str                       # "native" | "flatpak" | "snap" | "custom"
    real_path: Path                 # symlinks resolved; identity of the root


@dataclass(frozen=True)
class SteamLibrary:
    """One Steam library folder listed in ``libraryfolders.vdf`` (or the root itself)."""
    path: Path
    root: SteamRoot
    label: str = ""
    available: bool = True          # False: listed but not present right now (unmounted / removed drive)
    reason: str = ""                # human explanation when not available
    apps: tuple = ()                # app ids Steam recorded for this library (may be stale)

    @property
    def steamapps(self) -> Path:
        return resolve_case(self.path, "steamapps").path

    @property
    def lists_poe2(self) -> bool:
        return POE2_APPID in self.apps


@dataclass(frozen=True)
class AppManifest:
    """Fields of ``appmanifest_<appid>.acf`` the tool needs."""
    path: Path
    appid: str
    name: str
    installdir: str
    state_flags: int = 0
    buildid: str = ""
    last_updated: int = 0
    size_on_disk: int = 0

    @property
    def fully_installed(self) -> bool:
        """Steam's StateFlags bit 4 ("fully installed"). Other bits mean updating / validating."""
        return bool(self.state_flags & 4)


@dataclass(frozen=True)
class DocumentsMapping:
    """Where the prefix's Windows "Documents" folder really is on the host."""
    windows_path: str               # e.g. C:\users\steamuser\Documents
    path: Path                      # host path inside the prefix (may be or contain a symlink)
    real_path: Path                 # symlinks resolved - where files are actually written
    exists: bool
    is_symlink: bool                # True when the folder is redirected outside its lexical location
    source: str                     # "game-log" | "registry" | "scan" | "override"
    user: str = ""                  # Windows user name inside the prefix (steamuser under Proton)


@dataclass(frozen=True)
class Installation:
    """One discovered PoE2 installation: game files + Wine/Proton prefix + derived folders.

    Paths that could not be determined are ``None``. ``problems`` are human-readable findings that do not
    prevent use; ``blocking`` findings do (see :attr:`usable`).
    """
    kind: str                                   # "steam" | "standalone" | "custom"
    label: str
    install_dir: Optional[Path] = None          # .../steamapps/common/Path of Exile 2
    prefix: Optional[Path] = None               # the Wine prefix (folder containing drive_c)
    compat_dir: Optional[Path] = None           # .../steamapps/compatdata/2694490 (Steam only)
    library: Optional[Path] = None
    steam_kind: str = ""                        # SteamRoot.kind for Steam installs
    manifest: Optional[AppManifest] = None
    executables: tuple = ()                     # PathOfExile*.exe found in install_dir
    log_path: Optional[Path] = None             # logs/Client.txt (located from install_dir only)
    documents: Optional[DocumentsMapping] = None
    game_documents_dir: Optional[Path] = None   # <Documents>/My Games/Path of Exile 2 (lexical path)
    game_documents_confirmed: bool = False      # config file / filters / game log prove the folder is in use
    problems: tuple = ()
    blocking: tuple = ()

    @property
    def usable(self) -> bool:
        return not self.blocking and self.install_dir is not None

    @property
    def filter_dir(self) -> Optional[Path]:
        """Folder for ``*.filter`` files. Same as :attr:`game_documents_dir`."""
        return self.game_documents_dir

    @property
    def identity(self) -> "InstallationIdentity":
        docs = self.game_documents_dir
        return InstallationIdentity(
            kind=self.kind,
            install_dir=str(self.install_dir) if self.install_dir else "",
            prefix=str(self.prefix) if self.prefix else "",
            library=str(self.library) if self.library else "",
            steam_kind=self.steam_kind,
            documents_real=_real(docs) if docs else "",
            label=self.label,
        )

    @property
    def id(self) -> str:
        return self.identity.id

    def as_dict(self) -> dict:
        def conv(value):
            if isinstance(value, Path):
                return str(value)
            if isinstance(value, tuple):
                return [conv(v) for v in value]
            if isinstance(value, dict):
                return {k: conv(v) for k, v in value.items()}
            return value
        data = conv(asdict(self))
        data["id"] = self.id
        data["usable"] = self.usable
        return data


@dataclass(frozen=True)
class InstallationIdentity:
    """Persisted identity of the installation the user selected.

    ``id`` depends only on kind + install dir + prefix, so it survives game updates. ``documents_real`` is
    the symlink-resolved filter folder at selection time; :func:`revalidate` compares it before writes.
    """
    kind: str
    install_dir: str
    prefix: str = ""
    library: str = ""
    steam_kind: str = ""
    documents_real: str = ""
    label: str = ""
    appid: str = POE2_APPID

    @property
    def id(self) -> str:
        text = "\0".join((self.kind, self.install_dir, self.prefix))
        return hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping) -> "InstallationIdentity":
        known = {f: data[f] for f in cls.__dataclass_fields__ if f in data and isinstance(data[f], str)}
        if "kind" not in known or "install_dir" not in known:
            raise ValueError("identity needs kind and install_dir")
        return cls(**known)


@dataclass(frozen=True)
class DiscoveryReport:
    roots: tuple = ()
    libraries: tuple = ()
    installations: tuple = ()
    problems: tuple = ()            # findings not tied to one installation (unreadable vdf, missing library)

    def find(self, identity_or_id) -> Optional[Installation]:
        wanted = identity_or_id if isinstance(identity_or_id, str) else identity_or_id.id
        for inst in self.installations:
            if inst.id == wanted:
                return inst
        return None

    def match_process(self, process: "GameProcess") -> Optional[Installation]:
        """The installation a running game process belongs to (by its compat-data / prefix path)."""
        if not process.compat_data_path:
            return None
        wanted = _real(process.compat_data_path)
        for inst in self.installations:
            for candidate in (inst.compat_dir, inst.prefix):
                if candidate is not None and _real(candidate) == wanted:
                    return inst
        return None

    def best(self) -> Optional[Installation]:
        """Most plausible installation: usable first, fully installed, then the most recently written log."""
        def score(inst: Installation):
            mtime = 0.0
            if inst.log_path:
                try:
                    mtime = inst.log_path.stat().st_mtime
                except OSError:
                    pass
            return (inst.usable, bool(inst.manifest and inst.manifest.fully_installed),
                    inst.prefix is not None, mtime)
        return max(self.installations, key=score, default=None)


# --------------------------------------------------------------------------------------------------------
# Steam roots, libraries and manifests
# --------------------------------------------------------------------------------------------------------

_STEAM_ROOT_CANDIDATES = (
    ("native", ".steam/steam"),
    ("native", ".steam/root"),
    ("native", ".steam/debian-installation"),
    ("native", ".local/share/Steam"),
    ("flatpak", ".var/app/com.valvesoftware.Steam/.local/share/Steam"),
    ("flatpak", ".var/app/com.valvesoftware.Steam/.steam/steam"),
    ("flatpak", ".var/app/com.valvesoftware.Steam/data/Steam"),
    ("snap", "snap/steam/common/.local/share/Steam"),
    ("snap", "snap/steam/common/.steam/steam"),
)


def _home(home: Optional[os.PathLike | str], env: Optional[Env]) -> Path:
    if home is not None:
        return Path(home)
    env = os.environ if env is None else env
    return Path(env.get("HOME") or os.path.expanduser("~"))


def _is_steam_root(path: Path) -> bool:
    return resolve_case(path, "steamapps").exists and resolve_case(path, "steamapps").path.is_dir()


def steam_roots(home: Optional[os.PathLike | str] = None, env: Optional[Env] = None,
                extra: Iterable[os.PathLike | str] = ()) -> list:
    """Existing Steam roots, de-duplicated by real path.

    Order: custom roots (``extra`` and the colon-separated ``POE2MT_STEAM_ROOT`` variable) first, then
    native, Flatpak and Snap locations below ``home``. A root is a directory containing ``steamapps/``.
    """
    env = os.environ if env is None else env
    base = _home(home, env)
    candidates: list = [("custom", Path(p).expanduser()) for p in extra]
    candidates += [("custom", Path(p).expanduser()) for p in env.get("POE2MT_STEAM_ROOT", "").split(":") if p]
    candidates += [(kind, base / rel) for kind, rel in _STEAM_ROOT_CANDIDATES]
    roots, seen = [], set()
    for kind, path in candidates:
        if not _is_steam_root(path):
            continue
        real = Path(_real(path))
        if real in seen:
            continue
        seen.add(real)
        if kind == "native" and ".var/app/com.valvesoftware.Steam" in real.as_posix():
            kind = "flatpak"            # ~/.steam symlinked into the Flatpak data dir
        roots.append(SteamRoot(path=path, kind=kind, real_path=real))
    return roots


def read_libraries(root: SteamRoot) -> "tuple[list, list]":
    """Libraries of one Steam root: ``(libraries, problems)``.

    Reads ``steamapps/libraryfolders.vdf`` and ``config/libraryfolders.vdf`` (current nested format and the
    legacy ``"1" "/path"`` format). The root itself is always a library. A listed folder that is missing is
    returned with ``available=False`` so the UI can say "plug the drive back in" instead of "not installed".
    """
    problems: list = []
    entries: dict = {}          # real path -> (path, label, apps)
    order: list = []

    def add(path: Path, label: str = "", apps: tuple = ()):
        key = _real(path)
        if key not in entries:
            order.append(key)
            entries[key] = (path, label, apps)
        else:
            old = entries[key]
            entries[key] = (old[0], old[1] or label, tuple(dict.fromkeys(old[2] + apps)))

    add(root.path)
    steamapps = resolve_case(root.path, "steamapps").path
    for vdf_path in (resolve_case(steamapps, "libraryfolders.vdf"), resolve_case(root.path, "config", "libraryfolders.vdf")):
        if not vdf_path.exists:
            continue
        try:
            doc = vdf_load(vdf_path.path)
        except (OSError, VDFError) as exc:
            problems.append(f"Could not read {vdf_path.path}: {exc}")
            continue
        folders = ci_get(doc, "libraryfolders")
        if not isinstance(folders, Mapping):
            problems.append(f"{vdf_path.path} has no libraryfolders section")
            continue
        for key, value in folders.items():
            if not str(key).isdigit():
                continue
            if isinstance(value, Mapping):
                raw = ci_get(value, "path")
                apps = ci_get(value, "apps", default={})
                app_ids = tuple(str(a) for a in apps) if isinstance(apps, Mapping) else ()
                label = str(ci_get(value, "label", default="") or "")
            else:
                raw, app_ids, label = value, (), ""
            if isinstance(raw, str) and raw:
                add(Path(raw), label, app_ids)
    libraries = []
    for key in order:
        path, label, apps = entries[key]
        if not os.path.isdir(path):
            reason = (f"{path} is listed in Steam but is not there right now. If it is on a removable or "
                      "network drive, mount it and refresh.")
            libraries.append(SteamLibrary(path, root, label, False, reason, apps))
        elif not _is_steam_root(path):
            reason = f"{path} exists but has no steamapps folder (empty mount point or removed library)."
            libraries.append(SteamLibrary(path, root, label, False, reason, apps))
        else:
            libraries.append(SteamLibrary(path, root, label, True, "", apps))
    return libraries, problems


def _to_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def read_manifest(path: os.PathLike | str) -> AppManifest:
    """Parse an ``appmanifest_*.acf``. Raises ``OSError`` / :class:`VDFError` / ``ValueError``."""
    doc = vdf_load(path)
    state = ci_get(doc, "AppState")
    if not isinstance(state, Mapping):
        raise ValueError(f"{path} has no AppState section")
    installdir = ci_get(state, "installdir", default="")
    if not isinstance(installdir, str) or not installdir:
        raise ValueError(f"{path} has no installdir")
    return AppManifest(
        path=Path(path),
        appid=str(ci_get(state, "appid", default="")),
        name=str(ci_get(state, "name", default="")),
        installdir=installdir,
        state_flags=_to_int(ci_get(state, "StateFlags")),
        buildid=str(ci_get(state, "buildid", default="")),
        last_updated=_to_int(ci_get(state, "LastUpdated")),
        size_on_disk=_to_int(ci_get(state, "SizeOnDisk")),
    )


def _executables(install_dir: Path) -> tuple:
    names = [n for n in _listdir(install_dir)
             if n.casefold().startswith("pathofexile") and n.casefold().endswith(".exe")]
    return tuple(names)


def find_log(install_dir: os.PathLike | str) -> Optional[Path]:
    """``<install_dir>/logs/Client.txt`` resolved case-insensitively; ``None`` when the game never ran.

    The log lives in the game's install directory, not in Documents, so it is found independently of the
    prefix (the spec requires this).
    """
    for name in LOG_FILE_NAMES:
        match = resolve_case(install_dir, LOG_DIR_NAME, name)
        if match.exists and match.path.is_file():
            return match.path
    return None


# --------------------------------------------------------------------------------------------------------
# Prefix: Windows paths, registry, Documents
# --------------------------------------------------------------------------------------------------------

def normalise_prefix(path: os.PathLike | str) -> Optional[Path]:
    """Return the Wine prefix (the folder containing ``drive_c``) for a user-supplied path.

    Accepts the prefix itself, a Steam ``compatdata/<id>`` folder (prefix is ``pfx/``), or any path inside
    the prefix such as ``.../drive_c/users``. Returns ``None`` when no prefix is found.
    """
    start = Path(path).expanduser()
    if (start / "pfx" / "drive_c").is_dir():
        return start / "pfx"
    for cur in (start, *start.parents):
        if (cur / "drive_c").is_dir():
            return cur
    return None


def windows_to_host(prefix: os.PathLike | str, windows_path: str) -> Optional[CaseMatch]:
    """Map ``C:\\users\\steamuser\\Documents`` to a host path inside ``prefix``.

    Drive letters go through ``dosdevices/<letter>:`` (``c:`` falls back to ``drive_c``); every component
    is matched case-insensitively. Returns ``None`` for non-drive paths or unknown drives.
    """
    m = re.match(r"^\s*([A-Za-z]):[\\/]*(.*?)[\\/]*\s*$", windows_path or "")
    if not m:
        return None
    prefix = Path(prefix)
    drive = m.group(1).lower()
    if drive == "c" and (prefix / "drive_c").is_dir():
        base = prefix / "drive_c"
    else:
        base = prefix / "dosdevices" / f"{drive}:"
        if not os.path.isdir(base):
            return None
    return resolve_case(base, *[p for p in re.split(r"[\\/]+", m.group(2)) if p])


_SHELL_FOLDERS = r"software\\microsoft\\windows\\currentversion\\explorer\\shell folders"


def _reg_unescape(value: str) -> str:
    value = re.sub(r"\\x([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), value)
    return value.replace('\\"', '"').replace("\\\\", "\\")


def read_shell_folder(prefix: os.PathLike | str, name: str = "Personal") -> Optional[str]:
    """Read a value from ``user.reg`` → ``Explorer\\Shell Folders`` (``Personal`` is Documents)."""
    try:
        text = (Path(prefix) / "user.reg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    inside = False
    wanted = name.casefold()
    for line in text.splitlines():
        if line.startswith("["):
            section = line[1:line.find("]")].casefold().replace("\\\\", "\\")
            inside = section == _SHELL_FOLDERS.replace("\\\\", "\\")
            continue
        if inside:
            m = re.match(r'^"((?:[^"\\]|\\.)*)"="((?:[^"\\]|\\.)*)"\s*$', line)
            if m and m.group(1).casefold() == wanted:
                return _reg_unescape(m.group(2))
    return None


def settings_directory_from_log(log_path: os.PathLike | str, max_bytes: int = 4 * 1024 * 1024) -> Optional[str]:
    """Last ``[ENGINE] Settings directory: <windows path>`` the game wrote to Client.txt, if any.

    The client logs this on every start; it is the game's own answer to "where do filters live". Only the
    last ``max_bytes`` of the log are scanned.
    """
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except OSError:
        return None
    found = None
    for m in re.finditer(rb"\[ENGINE\] Settings directory: ([^\r\n]+)", data):
        found = m.group(1)
    return found.decode("utf-8", "replace").strip() if found else None


def _mapping(prefix: Path, windows_path: str, match: CaseMatch, source: str) -> DocumentsMapping:
    real = Path(_real(match.path))
    parts = [p for p in re.split(r"[\\/]+", windows_path) if p]
    user = parts[2] if len(parts) > 2 and parts[1].casefold() == "users" else ""
    return DocumentsMapping(windows_path, match.path, real, match.exists and real.is_dir(),
                            _redirected(match.path, prefix), source, user)


def _redirected(path: Path, prefix: Path) -> bool:
    """True when ``path`` (lexically inside ``prefix``) really lives somewhere else because of a symlink."""
    lexical = Path(os.path.abspath(path))
    anchor = Path(os.path.abspath(prefix))
    if not _inside(lexical, anchor):
        return True
    return Path(_real(path)) != Path(_real(anchor)) / lexical.relative_to(anchor)


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def resolve_documents(prefix: os.PathLike | str, log_path: Optional[os.PathLike | str] = None,
                      prefer_user: Optional[str] = None) -> "tuple[Optional[DocumentsMapping], Optional[Path], list]":
    """Resolve the prefix's Documents folder and the PoE2 folder below it.

    Returns ``(documents, game_documents_dir, problems)``. Sources, in order of trust:

    1. ``game-log`` - the ``Settings directory`` the client itself logged (gives the game folder directly);
    2. ``registry`` - ``Personal`` in the prefix's ``user.reg``;
    3. ``scan`` - ``drive_c/users/<user>/Documents`` (or ``My Documents``), preferring ``steamuser``.

    Symlinked Documents folders (Wine links them to ``~/Documents`` unless sandboxed; Proton keeps them
    inside the prefix) are followed and reported through ``is_symlink`` / ``real_path``.
    """
    prefix = Path(prefix)
    problems: list = []
    game_dir: Optional[Path] = None
    documents: Optional[DocumentsMapping] = None

    if log_path:
        settings = settings_directory_from_log(log_path)
        if settings:
            match = windows_to_host(prefix, settings)
            if match is None or not match.exists:
                problems.append(f"The game log names {settings} as its settings folder, but that folder is not in "
                                "this prefix (old log or another prefix); using the prefix's own Documents folder.")
            else:
                game_dir = match.path
                parent_win = re.sub(r"[\\/]+$", "", settings)
                for _ in GAME_DOCUMENTS_PARTS:
                    parent_win = re.sub(r"[\\/]+[^\\/]*$", "", parent_win)
                parent = windows_to_host(prefix, parent_win)
                if parent is not None:
                    documents = _mapping(prefix, parent_win, parent, "game-log")
                if match.ambiguous:
                    problems.append("Folders that differ only by letter case: " + ", ".join(match.ambiguous))

    if documents is None:
        personal = read_shell_folder(prefix)
        if personal:
            match = windows_to_host(prefix, personal)
            if match is not None:
                documents = _mapping(prefix, personal, match, "registry")

    if documents is None:
        users = resolve_case(prefix, "drive_c", "users")
        names = [n for n in _listdir(users.path) if n.casefold() not in ("public", "default", "all users")] if users.exists else []
        preferred = [prefer_user] if prefer_user else []
        names.sort(key=lambda n: (n not in preferred, n != "steamuser", n))
        for user in names:
            for folder in ("Documents", "My Documents"):
                match = resolve_case(users.path, user, folder)
                if match.exists:
                    documents = _mapping(prefix, f"C:\\users\\{user}\\{match.path.name}", match, "scan")
                    break
            if documents:
                break

    if documents is None:
        problems.append("No Documents folder was found in this prefix. Start the game once so it is created.")
        return None, game_dir, problems

    if game_dir is None:
        match = resolve_case(documents.path, *GAME_DOCUMENTS_PARTS)
        game_dir = match.path
        if match.ambiguous:
            problems.append("Folders that differ only by letter case: " + ", ".join(match.ambiguous))
    if not documents.exists:
        problems.append(f"The Documents folder {documents.path} points to {documents.real_path}, which does not exist.")
    return documents, game_dir, problems


def list_filters(game_documents_dir: os.PathLike | str) -> list:
    """``*.filter`` files in the game's Documents folder (case-insensitive extension), sorted by name."""
    base = Path(game_documents_dir)
    return [base / n for n in _listdir(base) if n.casefold().endswith(".filter") and (base / n).is_file()]


def _game_documents_confirmed(game_dir: Optional[Path], source: str) -> bool:
    if game_dir is None or not game_dir.is_dir():
        return False
    if source == "game-log":
        return True
    return resolve_case(game_dir, GAME_CONFIG_FILE).exists or bool(list_filters(game_dir))


# --------------------------------------------------------------------------------------------------------
# Building installations
# --------------------------------------------------------------------------------------------------------

def _finish(kind: str, label: str, install_dir: Optional[Path], prefix: Optional[Path], *,
            compat_dir: Optional[Path] = None, library: Optional[Path] = None, steam_kind: str = "",
            manifest: Optional[AppManifest] = None, problems: Sequence[str] = (),
            blocking: Sequence[str] = (), filter_dir_override: Optional[Path] = None,
            log_override: Optional[Path] = None) -> Installation:
    problems, blocking = list(problems), list(blocking)
    executables: tuple = ()
    log_path: Optional[Path] = None
    if install_dir is not None and install_dir.is_dir():
        executables = _executables(install_dir)
        log_path = find_log(install_dir)
        if not executables:
            problems.append(f"No PathOfExile executable in {install_dir}; the game may still be downloading.")
    elif install_dir is not None:
        blocking.append(f"The game folder {install_dir} does not exist.")
    if log_override is not None:
        if log_override.is_file():
            log_path = log_override
        else:
            problems.append(f"The chosen log file {log_override} does not exist.")
    if log_path is None and install_dir is not None and install_dir.is_dir():
        problems.append("No logs/Client.txt yet: start the game once to enable area tracking.")

    documents = game_dir = None
    confirmed = False
    if prefix is not None and (prefix / "drive_c").is_dir():
        documents, game_dir, doc_problems = resolve_documents(prefix, log_path)
        problems += doc_problems
        confirmed = _game_documents_confirmed(game_dir, documents.source if documents else "")
    elif prefix is not None:
        problems.append(f"The prefix {prefix} has no drive_c yet. Start the game once so Proton creates it.")
    else:
        problems.append("No Wine/Proton prefix found. Start the game once, or choose the prefix manually.")
    if filter_dir_override is not None:
        game_dir = filter_dir_override
        confirmed = filter_dir_override.is_dir()
        real = Path(_real(filter_dir_override))
        documents = DocumentsMapping("", filter_dir_override, real, real.is_dir(),
                                     os.path.islink(filter_dir_override), "override")
    return Installation(kind=kind, label=label, install_dir=install_dir, prefix=prefix, compat_dir=compat_dir,
                        library=library, steam_kind=steam_kind, manifest=manifest, executables=executables,
                        log_path=log_path, documents=documents, game_documents_dir=game_dir,
                        game_documents_confirmed=confirmed, problems=tuple(dict.fromkeys(problems)),
                        blocking=tuple(dict.fromkeys(blocking)))


def _steam_installations(libraries: Sequence[SteamLibrary], appid: str) -> "tuple[list, list]":
    installs, problems = [], []
    available = [lib for lib in libraries if lib.available]
    for lib in libraries:
        if not lib.available:
            if appid in lib.apps:
                problems.append(f"Steam recorded Path of Exile 2 in a library that is not available: {lib.reason}")
            continue
        steamapps = lib.steamapps
        match = resolve_case(steamapps, f"appmanifest_{appid}.acf")
        if not match.exists:
            if appid in lib.apps:
                problems.append(f"Steam lists Path of Exile 2 in {lib.path} but its app manifest is missing.")
            continue
        notes: list = []
        try:
            manifest = read_manifest(match.path)
        except (OSError, VDFError, ValueError) as exc:
            problems.append(f"Could not read {match.path}: {exc}")
            continue
        if manifest.appid and manifest.appid != appid:
            problems.append(f"{match.path} describes app {manifest.appid}, not {appid}; ignored.")
            continue
        # resolved below common/ so a hostile or corrupt installdir ("../..") cannot point elsewhere
        install = resolve_case(resolve_case(steamapps, "common").path, manifest.installdir)
        if install.ambiguous:
            notes.append("Folders that differ only by letter case: " + ", ".join(install.ambiguous))
        if not manifest.fully_installed:
            notes.append(f"Steam reports the game as not fully installed (StateFlags {manifest.state_flags}); "
                         "it may be downloading or updating.")
        compat = None
        for candidate in [lib] + [other for other in available if other is not lib]:
            c = resolve_case(candidate.steamapps, "compatdata", appid)
            if c.exists:
                compat = c.path
                if candidate is not lib:
                    notes.append(f"The Proton prefix is in another library: {c.path}")
                break
        prefix = compat / "pfx" if compat is not None else None
        label = f"Steam ({lib.root.kind}) - {lib.path}"
        installs.append(_finish("steam", label, install.path, prefix, compat_dir=compat, library=lib.path,
                                steam_kind=lib.root.kind, manifest=manifest, problems=notes))
    return installs, problems


_POE2_DIR_RE = re.compile(r"(path\s*of\s*exile|poe)[\s_-]*(2|ii)\b", re.I)
_STANDALONE_DIRS = (
    ("Program Files (x86)", "Grinding Gear Games", "Path of Exile 2"),
    ("Program Files", "Grinding Gear Games", "Path of Exile 2"),
)


def _find_install_in_prefix(prefix: Path, max_depth: int = 4) -> Optional[Path]:
    """Look for a PoE2 game folder inside ``drive_c`` (standard locations, then a shallow search)."""
    drive = prefix / "drive_c"
    for parts in _STANDALONE_DIRS:
        match = resolve_case(drive, *parts)
        if match.exists and _executables(match.path):
            return match.path
    skip = {"windows", "users", "programdata"}
    level = [drive]
    for _ in range(max_depth):
        nxt = []
        for folder in level:
            for name in _listdir(folder):
                child = folder / name
                if name.casefold() in skip or os.path.islink(child) or not child.is_dir():
                    continue
                if _POE2_DIR_RE.search(name) and _executables(child):
                    return child
                nxt.append(child)
        level = nxt
    return None


def installation_from_prefix(prefix: os.PathLike | str, install_dir: Optional[os.PathLike | str] = None,
                             label: Optional[str] = None, kind: str = "custom",
                             filter_dir: Optional[os.PathLike | str] = None,
                             log_path: Optional[os.PathLike | str] = None) -> Installation:
    """Describe a non-Steam installation from a user-chosen prefix (Lutris, Heroic, Bottles, plain Wine).

    ``prefix`` may be the prefix, a ``compatdata/<id>`` folder or any path inside the prefix.
    ``install_dir`` is needed when the game files are outside the prefix; otherwise the standard
    ``Program Files (x86)/Grinding Gear Games/Path of Exile 2`` location and a shallow search are tried.
    ``filter_dir`` / ``log_path`` are explicit user overrides (the "chooser" confirmations in the spec).
    Never raises: problems are reported on the returned object.
    """
    given = Path(prefix).expanduser()
    real_prefix = normalise_prefix(given)
    blocking: list = []
    if real_prefix is None:
        blocking.append(f"{given} is not a Wine prefix (no drive_c folder found).")
    game = Path(install_dir).expanduser() if install_dir else None
    if game is None and real_prefix is not None:
        game = _find_install_in_prefix(real_prefix)
        if game is None:
            blocking.append("Path of Exile 2 was not found inside this prefix; choose the game folder as well.")
    return _finish(kind, label or f"Custom prefix - {real_prefix or given}", game, real_prefix or given,
                   blocking=blocking, filter_dir_override=Path(filter_dir).expanduser() if filter_dir else None,
                   log_override=Path(log_path).expanduser() if log_path else None)


_STANDALONE_PREFIX_GLOBS = (
    ("Heroic", "Games/Heroic/Prefixes/default/*"),
    ("Heroic", "Games/Heroic/Prefixes/*"),
    ("Heroic (Flatpak)", ".var/app/com.heroicgameslauncher.hgl/data/heroic/Prefixes/default/*"),
    ("Lutris", "Games/*"),
    ("Bottles", ".local/share/bottles/bottles/*"),
    ("Bottles (Flatpak)", ".var/app/com.usebottles.bottles/data/bottles/bottles/*"),
    ("Wine", ".wine"),
)


def discover_standalone(home: Optional[os.PathLike | str] = None, env: Optional[Env] = None) -> list:
    """Best-effort scan of the default Heroic / Lutris / Bottles / Wine prefix locations.

    Only prefixes that visibly contain a PoE2 game folder are returned. Launchers let users put prefixes
    anywhere, so this never replaces the manual prefix chooser (:func:`installation_from_prefix`).
    """
    base = _home(home, env)
    found, seen = [], set()
    for launcher, pattern in _STANDALONE_PREFIX_GLOBS:
        for candidate in sorted(base.glob(pattern)):
            prefix = candidate if (candidate / "drive_c").is_dir() else (candidate / "pfx" if (candidate / "pfx" / "drive_c").is_dir() else None)
            if prefix is None:
                continue
            real = _real(prefix)
            if real in seen:
                continue
            seen.add(real)
            game = _find_install_in_prefix(prefix)
            if game is not None:
                found.append(_finish("standalone", f"{launcher} - {candidate}", game, prefix))
    return found


# --------------------------------------------------------------------------------------------------------
# Persisted configuration + discovery entry point
# --------------------------------------------------------------------------------------------------------

@dataclass
class PlatformConfig:
    """User choices for game discovery, stored as JSON in ``$XDG_CONFIG_HOME/poe2-multitool/platform.json``.

    ``custom_prefixes`` entries are dicts with ``prefix`` and optional ``install_dir``, ``label``,
    ``filter_dir`` and ``log_path``.
    """
    selected: Optional[InstallationIdentity] = None
    steam_roots: list = field(default_factory=list)
    custom_prefixes: list = field(default_factory=list)
    monitor: str = ""               # Monitor.identity of the game monitor the user picked

    def to_dict(self) -> dict:
        return {"schema": CONFIG_SCHEMA, "selected": self.selected.to_dict() if self.selected else None,
                "steam_roots": list(self.steam_roots), "custom_prefixes": list(self.custom_prefixes),
                "monitor": self.monitor}

    @classmethod
    def from_dict(cls, data: Mapping) -> "PlatformConfig":
        selected = None
        if isinstance(data.get("selected"), Mapping):
            try:
                selected = InstallationIdentity.from_dict(data["selected"])
            except ValueError:
                selected = None
        roots = data.get("steam_roots")
        prefixes = data.get("custom_prefixes")
        monitor = data.get("monitor")
        return cls(selected=selected,
                   steam_roots=[p for p in roots if isinstance(p, str) and p] if isinstance(roots, list) else [],
                   custom_prefixes=[entry for entry in map(_clean_prefix_entry, prefixes) if entry]
                   if isinstance(prefixes, list) else [],
                   monitor=monitor if isinstance(monitor, str) else "")


_PREFIX_ENTRY_KEYS = ("prefix", "install_dir", "label", "filter_dir", "log_path")


def _clean_prefix_entry(entry: Any) -> Optional[dict]:
    """A ``custom_prefixes`` entry reduced to its known string fields; ``None`` when it has no prefix."""
    if not isinstance(entry, Mapping) or not isinstance(entry.get("prefix"), str) or not entry["prefix"]:
        return None
    return {key: entry[key] for key in _PREFIX_ENTRY_KEYS if isinstance(entry.get(key), str) and entry[key]}


def config_path(env: Optional[Env] = None, home: Optional[os.PathLike | str] = None) -> Path:
    env = os.environ if env is None else env
    base = env.get("XDG_CONFIG_HOME") or str(_home(home, env) / ".config")
    return Path(base) / APP_DIR_NAME / "platform.json"


def load_config(path: Optional[os.PathLike | str] = None) -> PlatformConfig:
    """Load the stored configuration; a missing or corrupt file yields defaults (never raises)."""
    path = Path(path) if path else config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return PlatformConfig()
    return PlatformConfig.from_dict(data) if isinstance(data, Mapping) else PlatformConfig()


def save_config(config: PlatformConfig, path: Optional[os.PathLike | str] = None) -> Path:
    """Atomically write the configuration (temp file + rename). Raises ``OSError`` on failure."""
    path = Path(path) if path else config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(config.to_dict(), indent=2, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)   # unique per writer
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return path


def discover(home: Optional[os.PathLike | str] = None, env: Optional[Env] = None,
             config: Optional[PlatformConfig] = None, appid: str = POE2_APPID,
             scan_standalone: bool = True) -> DiscoveryReport:
    """Find every PoE2 installation: Steam (all roots and libraries), configured custom prefixes and,
    optionally, default standalone launcher locations. Never raises; unreadable files become ``problems``.
    """
    env = os.environ if env is None else env
    config = config or PlatformConfig()
    problems: list = []
    custom_roots = [p for p in config.steam_roots if isinstance(p, (str, os.PathLike)) and str(p)]
    roots = steam_roots(home, env, custom_roots)
    for wanted in custom_roots:
        if not _is_steam_root(Path(wanted).expanduser()):
            problems.append(f"The custom Steam folder {wanted} has no steamapps folder (not mounted?).")
    libraries: list = []
    seen: set = set()
    for root in roots:
        libs, lib_problems = read_libraries(root)
        problems += lib_problems
        for lib in libs:
            key = _real(lib.path)
            if key not in seen:
                seen.add(key)
                libraries.append(lib)
                if not lib.available and appid not in lib.apps:
                    problems.append(lib.reason)
    installs, steam_problems = _steam_installations(libraries, appid)
    problems += steam_problems
    known = {(_real(i.install_dir) if i.install_dir else "", _real(i.prefix) if i.prefix else "") for i in installs}
    extra: list = []
    for raw_entry in config.custom_prefixes:
        entry = _clean_prefix_entry(raw_entry)
        if entry is None:
            problems.append(f"Ignored a custom prefix entry without a prefix path: {raw_entry!r}")
            continue
        extra.append(installation_from_prefix(entry["prefix"], entry.get("install_dir"), entry.get("label"),
                                              "custom", entry.get("filter_dir"), entry.get("log_path")))
    if scan_standalone:
        extra += discover_standalone(home, env)
    for inst in extra:
        key = (_real(inst.install_dir) if inst.install_dir else "", _real(inst.prefix) if inst.prefix else "")
        if key not in known:
            known.add(key)
            installs.append(inst)
    return DiscoveryReport(tuple(roots), tuple(libraries), tuple(installs), tuple(dict.fromkeys(problems)))


# --------------------------------------------------------------------------------------------------------
# Capability status model (shared by revalidation and the session report)
# --------------------------------------------------------------------------------------------------------

class Status(str, Enum):
    """The five states every platform operation reports (spec: "Platform adapter")."""
    AVAILABLE = "available"
    USER_ACTION_REQUIRED = "user_action_required"
    DENIED = "denied"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
    UNSUPPORTED = "unsupported"

    @property
    def label(self) -> str:
        return {"available": "Available", "user_action_required": "Action needed", "denied": "Denied",
                "temporarily_unavailable": "Temporarily unavailable", "unsupported": "Unsupported"}[self.value]


@dataclass(frozen=True)
class Validation:
    """Outcome of :func:`revalidate`. ``ok`` is True only for ``Status.AVAILABLE``."""
    status: Status
    explanation: str
    installation: Optional[Installation] = None
    filter_dir: Optional[Path] = None
    problems: tuple = ()

    @property
    def ok(self) -> bool:
        return self.status is Status.AVAILABLE


class PlatformError(RuntimeError):
    """Raised by :func:`prepare_filter_write` when a write must not happen. Carries the validation."""

    def __init__(self, validation: Validation):
        super().__init__(validation.explanation)
        self.validation = validation


def revalidate(identity: InstallationIdentity, *, home: Optional[os.PathLike | str] = None,
               env: Optional[Env] = None, config: Optional[PlatformConfig] = None,
               require_writable: bool = True) -> Validation:
    """Check that the selected installation is still what the user chose. Call before every filter write.

    * install or library folder gone, library listed but unmounted → ``TEMPORARILY_UNAVAILABLE``
    * installation no longer discoverable, or its filter folder now resolves somewhere else (prefix
      recreated, Documents symlink changed) → ``USER_ACTION_REQUIRED`` (ask the user to confirm again)
    * filter folder not there yet → ``USER_ACTION_REQUIRED`` (start the game once)
    * filter folder not writable → ``DENIED``
    """
    report = discover(home=home, env=env, config=config, appid=identity.appid,
                      scan_standalone=identity.kind == "standalone")
    inst = report.find(identity)
    if inst is None and identity.kind != "steam" and identity.prefix:
        candidate = installation_from_prefix(identity.prefix, identity.install_dir or None, identity.label, identity.kind)
        if candidate.id == identity.id:
            inst = candidate
    if inst is None and not identity.prefix and identity.install_dir:
        # Selected before the game was first started: the prefix did not exist then, so the id differs now.
        wanted = _real(identity.install_dir)
        grown = next((i for i in report.installations if i.kind == identity.kind and i.install_dir is not None
                      and i.prefix is not None and _real(i.install_dir) == wanted), None)
        if grown is not None:
            return Validation(Status.USER_ACTION_REQUIRED,
                              f"A Wine/Proton prefix now exists for this installation ({grown.prefix}). Confirm "
                              "the loot filter folder before anything is written.", grown, grown.game_documents_dir,
                              grown.problems)
    if inst is None:
        anchor = identity.library or identity.install_dir
        if anchor and not os.path.isdir(anchor):
            return Validation(Status.TEMPORARILY_UNAVAILABLE,
                              f"{anchor} is not available right now. If it is on a removable or network drive, "
                              "mount it and try again.", problems=report.problems)
        return Validation(Status.USER_ACTION_REQUIRED,
                          "The selected Path of Exile 2 installation was not found any more. Choose the "
                          "installation again in Settings.", problems=report.problems)
    if not inst.usable:
        return Validation(Status.TEMPORARILY_UNAVAILABLE, inst.blocking[0] if inst.blocking else
                          "The installation is incomplete.", inst, problems=inst.problems + inst.blocking)
    folder = inst.game_documents_dir
    if folder is None:
        return Validation(Status.USER_ACTION_REQUIRED,
                          "The game's Documents folder could not be located. Start the game once, or choose "
                          "the loot filter folder manually.", inst, problems=inst.problems)
    real = _real(folder)
    if identity.documents_real and real != identity.documents_real:
        return Validation(Status.USER_ACTION_REQUIRED,
                          f"The loot filter folder moved from {identity.documents_real} to {real}. Confirm the "
                          "new folder before anything is written.", inst, folder, inst.problems)
    if not os.path.isdir(real):
        return Validation(Status.USER_ACTION_REQUIRED,
                          f"{folder} does not exist yet. Start Path of Exile 2 once so the game creates it.",
                          inst, folder, inst.problems)
    if require_writable and not os.access(real, os.W_OK | os.X_OK):
        return Validation(Status.DENIED, f"No permission to write to {real}.", inst, folder, inst.problems)
    return Validation(Status.AVAILABLE, f"Ready: {real}", inst, folder, inst.problems)


_FILTER_NAME_RE = re.compile(r"^[^/\\:*?\"<>|\x00-\x1f\x7f]+\.filter$", re.I)
_WINDOWS_DEVICE_RE = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)", re.I)
_MAX_NAME_BYTES = 255       # limit of one path component on ext4 / btrfs / xfs (and 255 UTF-16 units on NTFS)


def _valid_filter_name(filename: Any) -> bool:
    if not isinstance(filename, str) or not _FILTER_NAME_RE.match(filename):
        return False
    stem = filename[:-len(".filter")]
    if filename.strip() != filename or filename.startswith(".") or stem.endswith((" ", ".")):
        return False
    if _WINDOWS_DEVICE_RE.match(filename):
        return False
    try:
        return len(filename.encode("utf-8")) <= _MAX_NAME_BYTES
    except UnicodeEncodeError:              # lone surrogates
        return False


def prepare_filter_write(identity: InstallationIdentity, filename: str, *,
                         home: Optional[os.PathLike | str] = None, env: Optional[Env] = None,
                         config: Optional[PlatformConfig] = None) -> Path:
    """Revalidate, then return the absolute path a filter named ``filename`` must be written to.

    ``filename`` must be a plain ``*.filter`` file name valid on Windows (no path separators, control or
    reserved characters, no device names such as ``CON``, no leading dot, at most 255 bytes). If a file with the same name in a
    different letter case already exists, that file's path is returned (Windows would treat them as one).
    The result always lies inside the verified folder even through symlinks. Raises :class:`PlatformError`
    when revalidation fails and ``ValueError`` for an unsafe name. Does not write anything.
    """
    if not _valid_filter_name(filename):
        raise ValueError(f"not a valid filter file name: {filename!r}")
    validation = revalidate(identity, home=home, env=env, config=config)
    if not validation.ok or validation.filter_dir is None:
        raise PlatformError(validation)
    folder = Path(_real(validation.filter_dir))
    target = resolve_case(folder, filename).path
    real_target = Path(_real(target))
    if real_target.parent != folder:
        raise PlatformError(Validation(Status.DENIED, f"{target} is a link that leaves the loot filter folder; "
                                       "refusing to write through it.", validation.installation, validation.filter_dir))
    if os.path.lexists(target) and not os.path.islink(target) and not os.path.isfile(target):
        raise PlatformError(Validation(Status.DENIED, f"{target} exists but is not a file; choose another filter "
                                       "name.", validation.installation, validation.filter_dir))
    return target


# --------------------------------------------------------------------------------------------------------
# Session / capability report
# --------------------------------------------------------------------------------------------------------

CAP_SHORTCUTS = "global_shortcuts"
CAP_OVERLAY = "overlay"
CAP_LAYER_SHELL = "layer_shell"
CAP_GAMESCOPE = "gamescope"
CAP_PORTAL = "portal"
CAP_CLIPBOARD_READ = "clipboard_read"
CAP_CLIPBOARD_WRITE = "clipboard_write"
CAP_CAPTURE = "screen_capture"
CAP_OCR = "ocr"
CAP_TRAY = "tray"
CAP_INPUT = "input_synthesis"
CAPABILITY_IDS = (CAP_SHORTCUTS, CAP_OVERLAY, CAP_LAYER_SHELL, CAP_GAMESCOPE, CAP_PORTAL, CAP_CLIPBOARD_READ,
                  CAP_CLIPBOARD_WRITE, CAP_CAPTURE, CAP_OCR, CAP_TRAY, CAP_INPUT)
__all__ += ["CAPABILITY_IDS", "CAP_SHORTCUTS", "CAP_OVERLAY", "CAP_LAYER_SHELL", "CAP_GAMESCOPE", "CAP_PORTAL",
            "CAP_CLIPBOARD_READ", "CAP_CLIPBOARD_WRITE", "CAP_CAPTURE", "CAP_OCR", "CAP_TRAY", "CAP_INPUT"]


@dataclass(frozen=True)
class Capability:
    """One platform operation and whether it can be used right now.

    ``explanation`` is a complete sentence for the UI; ``remedy`` says what the user can do (empty when
    nothing can or needs to be done); ``mechanism`` names the adapter that would be used; ``detail`` holds
    machine-readable extras (tool names, portal versions, display names).
    """
    id: str
    title: str
    status: Status
    explanation: str
    remedy: str = ""
    mechanism: str = ""
    detail: Mapping = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.status is Status.AVAILABLE

    def as_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "status": self.status.value, "explanation": self.explanation,
                "remedy": self.remedy, "mechanism": self.mechanism, "detail": dict(self.detail)}


@dataclass(frozen=True)
class GameProcess:
    """A running process that belongs to the game (found through ``/proc``)."""
    pid: int
    comm: str
    display: str = ""               # DISPLAY in the process environment (the nested X display under Gamescope)
    wayland_display: str = ""
    compat_data_path: str = ""      # STEAM_COMPAT_DATA_PATH or WINEPREFIX: the prefix actually in use
    install_path: str = ""          # STEAM_COMPAT_INSTALL_PATH
    gamescope_socket: str = ""     # GAMESCOPE_WAYLAND_DISPLAY

    @property
    def is_gamescope(self) -> bool:
        return self.comm == "gamescopereaper"


def find_game_processes(proc_root: os.PathLike | str = "/proc", appid: str = POE2_APPID) -> "tuple[list, bool]":
    """Processes whose environment carries ``SteamAppId=<appid>`` or whose name starts with PathOfExile.

    Returns ``(processes, denied)``; ``denied`` is True when a matching-looking process could not be
    inspected (other user / hardened ``/proc``). Mirrors the detection in ``game-session.py``: a
    ``gamescopereaper`` process with the game's app id marks a nested Gamescope session and its
    ``DISPLAY`` is the nested X server to attach to.
    """
    found: list = []
    denied = False
    root = Path(proc_root)
    try:
        entries = [e for e in os.listdir(root) if e.isdigit()]
    except OSError:
        return [], False
    for entry in sorted(entries, key=int):
        base = root / entry
        try:
            comm = (base / "comm").read_text(errors="replace").strip()
        except OSError:
            continue
        interesting = comm == "gamescopereaper" or comm.casefold().startswith("pathofexile")
        try:
            raw = (base / "environ").read_bytes()
        except PermissionError:
            denied = denied or interesting
            continue
        except OSError:
            continue
        env = dict(item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)
        if env.get(b"SteamAppId", b"").decode(errors="replace") != appid and not comm.casefold().startswith("pathofexile"):
            continue

        def get(name: bytes) -> str:
            return env.get(name, b"").decode(errors="replace")
        found.append(GameProcess(int(entry), comm, get(b"DISPLAY"), get(b"WAYLAND_DISPLAY"),
                                 get(b"STEAM_COMPAT_DATA_PATH") or get(b"WINEPREFIX"),
                                 get(b"STEAM_COMPAT_INSTALL_PATH"), get(b"GAMESCOPE_WAYLAND_DISPLAY")))
    return found, denied


@dataclass
class SessionReport:
    """Snapshot of the desktop session plus one :class:`Capability` per operation.

    Adapters record runtime outcomes (a portal request the user rejected, a revoked capture) with
    :meth:`set`; listeners registered with :meth:`subscribe` are told about every change.
    """
    session_type: str = "unknown"           # "x11" | "wayland" | "tty" | "unknown"
    desktop: str = "unknown"                # normalised family: kde, gnome, sway, hyprland, ...
    desktop_raw: str = ""                   # XDG_CURRENT_DESKTOP as given
    x_display: str = ""
    wayland_display: str = ""
    xwayland: bool = False                  # Wayland session that also offers an X display
    inside_gamescope: bool = False          # the tool itself runs inside a Gamescope session
    gamescope_displays: tuple = ()          # nested X displays of running PoE2 Gamescope sessions
    game_running: bool = False
    game_processes: tuple = ()
    sandbox: str = ""                       # "flatpak" | "snap" | ""
    wsl: bool = False
    recommended_gdk_backend: str = ""       # value for GDK_BACKEND that suits the overlay path
    capabilities: dict = field(default_factory=dict)
    monitors: tuple = ()
    _listeners: list = field(default_factory=list, repr=False, compare=False)

    def get(self, cap_id: str) -> Capability:
        """Capability by id; unknown ids report ``UNSUPPORTED`` instead of raising."""
        cap = self.capabilities.get(cap_id)
        if cap is None:
            return Capability(cap_id, cap_id, Status.UNSUPPORTED, "This capability was not probed.")
        return cap

    def status(self, cap_id: str) -> Status:
        return self.get(cap_id).status

    def is_available(self, cap_id: str) -> bool:
        return self.get(cap_id).available

    def subscribe(self, callback: Callable[[Capability, Optional[Capability]], None]) -> Callable[[], None]:
        """Call ``callback(new, old)`` on every capability change. Returns an unsubscribe function."""
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def set(self, cap_id: str, status: Status, explanation: str, remedy: str = "", **detail) -> bool:
        """Record a runtime outcome. Returns True (and notifies listeners) when something changed."""
        old = self.capabilities.get(cap_id)
        base = old or Capability(cap_id, cap_id.replace("_", " ").capitalize(), status, explanation)
        new = replace(base, status=status, explanation=explanation, remedy=remedy,
                      detail={**dict(base.detail), **detail})
        if old == new:
            return False
        self.capabilities[cap_id] = new
        for callback in list(self._listeners):
            callback(new, old)
        return True

    def refresh_from(self, other: "SessionReport") -> list:
        """Adopt a newer probe (after monitor hot-plug, portal restart...). Returns the changed capabilities
        and notifies listeners for each."""
        changed = diff_capabilities(self, other)
        listeners = self._listeners
        for f in self.__dataclass_fields__:
            if f != "_listeners":
                setattr(self, f, getattr(other, f))
        self.capabilities = dict(other.capabilities)
        self._listeners = listeners
        for new, old in changed:
            for callback in list(listeners):
                callback(new, old)
        return [new for new, _ in changed]

    def as_dict(self) -> dict:
        return {
            "session_type": self.session_type, "desktop": self.desktop, "desktop_raw": self.desktop_raw,
            "x_display": self.x_display, "wayland_display": self.wayland_display, "xwayland": self.xwayland,
            "inside_gamescope": self.inside_gamescope, "gamescope_displays": list(self.gamescope_displays),
            "game_running": self.game_running, "sandbox": self.sandbox, "wsl": self.wsl,
            "recommended_gdk_backend": self.recommended_gdk_backend,
            "capabilities": {k: v.as_dict() for k, v in self.capabilities.items()},
            "monitors": [m.as_dict() for m in self.monitors],
        }

    def summary_lines(self) -> list:
        """Plain-text lines for diagnostics / release evidence."""
        head = f"Session: {self.session_type} / {self.desktop}"
        if self.xwayland:
            head += " + XWayland"
        if self.gamescope_displays:
            head += f" / nested Gamescope on {', '.join(self.gamescope_displays)}"
        lines = [head]
        for cap in self.capabilities.values():
            lines.append(f"{cap.title}: {cap.status.label} - {cap.explanation}")
        return lines


def diff_capabilities(old: SessionReport, new: SessionReport) -> list:
    """``[(new_capability, old_capability_or_None), ...]`` for every capability whose value changed."""
    return [(cap, old.capabilities.get(cid)) for cid, cap in new.capabilities.items()
            if old.capabilities.get(cid) != cap]


def _default_run(argv: Sequence[str], timeout: float = 3.0) -> "tuple[int, str, str]":
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, errors="replace")
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", str(exc)


def _safe_run(run: Runner) -> Runner:
    """Wrap a runner so a helper that raises or returns garbage counts as a failed command."""
    def safe(argv: Sequence[str], timeout: float = 3.0) -> "tuple[int, str, str]":
        try:
            code, out, err = run(argv, timeout)
            return int(code), str(out or ""), str(err or "")
        except Exception as exc:            # noqa: BLE001 - probing must never raise
            return 127, "", f"{type(exc).__name__}: {exc}"
    return safe


def _safe_which(which: Callable[[str], Optional[str]]) -> Callable[[str], Optional[str]]:
    def safe(name: str) -> Optional[str]:
        try:
            return which(name) or None
        except Exception:                   # noqa: BLE001
            return None
    return safe


def _safe_bool(fn: Callable[..., bool]) -> Callable[..., bool]:
    def safe(*args) -> bool:
        try:
            return bool(fn(*args))
        except Exception:                   # noqa: BLE001
            return False
    return safe


_DESKTOPS = (
    ("gamescope", "gamescope"), ("kde", "kde"), ("plasma", "kde"), ("gnome", "gnome"), ("unity", "gnome"),
    ("sway", "sway"), ("hyprland", "hyprland"), ("cosmic", "cosmic"), ("niri", "niri"), ("river", "river"),
    ("wayfire", "wayfire"), ("labwc", "labwc"), ("xfce", "xfce"), ("cinnamon", "cinnamon"),
    ("mate", "mate"), ("lxqt", "lxqt"), ("budgie", "budgie"), ("pantheon", "pantheon"), ("weston", "weston"),
)
#: Wayland compositors that implement wlr-layer-shell (zwlr_layer_shell_v1). GNOME's Mutter does not.
_LAYER_SHELL_YES = {"kde", "sway", "hyprland", "cosmic", "niri", "river", "wayfire", "labwc", "lxqt"}
_LAYER_SHELL_NO = {"gnome", "weston", "gamescope", "budgie", "pantheon"}


def _desktop_family(env: Env) -> str:
    raw = ":".join(filter(None, (env.get("XDG_CURRENT_DESKTOP", ""), env.get("XDG_SESSION_DESKTOP", ""),
                                 env.get("DESKTOP_SESSION", "")))).casefold()
    for needle, family in _DESKTOPS:
        if needle in raw:
            return family
    for var, family in (("KDE_FULL_SESSION", "kde"), ("GNOME_DESKTOP_SESSION_ID", "gnome"),
                        ("GNOME_SHELL_SESSION_MODE", "gnome"), ("SWAYSOCK", "sway"),
                        ("HYPRLAND_INSTANCE_SIGNATURE", "hyprland"), ("NIRI_SOCKET", "niri"),
                        ("LABWC_PID", "labwc"), ("WAYFIRE_SOCKET", "wayfire")):
        if env.get(var):
            return family
    return "unknown"


def _has_module(name: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _has_layer_shell_library() -> bool:
    import ctypes.util
    if ctypes.util.find_library("gtk-layer-shell") or ctypes.util.find_library("gtk4-layer-shell"):
        return True
    for base in ("/usr/lib", "/usr/lib64", "/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu"):
        if any(Path(base).glob("libgtk*-layer-shell.so*")):
            return True
    return False


class _Bus:
    """Tiny session-bus prober on top of the ``gdbus`` CLI (ships with GLib, which GTK needs anyway)."""

    def __init__(self, env: Env, which, run: Runner):
        self.run = run
        self.tool = which("gdbus")
        uid = os.getuid() if hasattr(os, "getuid") else 0
        self.has_bus = bool(env.get("DBUS_SESSION_BUS_ADDRESS")) or os.path.exists(f"/run/user/{uid}/bus")

    @property
    def usable(self) -> bool:
        return bool(self.tool) and self.has_bus

    @property
    def why_not(self) -> str:
        if not self.has_bus:
            return "No D-Bus session bus is reachable (not a graphical login session?)."
        return "The gdbus tool is missing, so the session bus cannot be queried."

    def call(self, dest: str, path: str, method: str, *args: str) -> "tuple[int, str, str]":
        return self.run([self.tool, "call", "--session", "--timeout", "2", "--dest", dest,
                         "--object-path", path, "--method", method, *args], 4.0)

    def name_has_owner(self, name: str) -> Optional[bool]:
        code, out, _ = self.call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                 "org.freedesktop.DBus.NameHasOwner", name)
        if code != 0:
            return None
        return "true" in out

    def portal_version(self, interface: str) -> "tuple[Optional[int], str]":
        code, out, err = self.call("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                                   "org.freedesktop.DBus.Properties.Get", f"org.freedesktop.portal.{interface}", "version")
        m = re.search(r"uint32 (\d+)", out)
        if code == 0 and m:
            return int(m.group(1)), ""
        return None, (err or out).strip()


_PORTAL_INTERFACES = ("GlobalShortcuts", "ScreenCast", "Screenshot", "RemoteDesktop")


def probe_session(env: Optional[Env] = None, *, which: Optional[Callable[[str], Optional[str]]] = None,
                  run: Optional[Runner] = None, proc_root: os.PathLike | str = "/proc",
                  has_module: Optional[Callable[[str], bool]] = None,
                  has_layer_shell_library: Optional[Callable[[], bool]] = None,
                  with_monitors: bool = True, appid: str = POE2_APPID) -> SessionReport:
    """Probe the running session. Blocking (spawns small helper tools, each with a timeout): call it from
    a worker, never from the GTK thread. Never raises.

    All inputs are injectable for tests: ``env`` (defaults to ``os.environ``), ``which`` (``shutil.which``),
    ``run(argv, timeout) -> (returncode, stdout, stderr)``, ``proc_root``, ``has_module`` and
    ``has_layer_shell_library``.
    """
    env = os.environ if env is None else env
    which, run = _safe_which(which or shutil.which), _safe_run(run or _default_run)
    has_module = _safe_bool(has_module or _has_module)
    has_layer_shell_library = _safe_bool(has_layer_shell_library or _has_layer_shell_library)

    x_display = env.get("DISPLAY", "")
    wl_display = env.get("WAYLAND_DISPLAY", "")
    declared = env.get("XDG_SESSION_TYPE", "").casefold()
    if declared in ("x11", "wayland"):
        session = declared
        if session == "wayland" and not wl_display and x_display:
            session = "x11"          # e.g. GDK forced onto XWayland with no Wayland socket exported
    elif wl_display:
        session = "wayland"
    elif x_display:
        session = "x11"
    else:
        session = "tty" if declared == "tty" else "unknown"
    desktop = _desktop_family(env)
    wsl = bool(env.get("WSL_DISTRO_NAME") or env.get("WSL_INTEROP"))
    if desktop == "unknown" and wsl:
        desktop = "weston"           # WSLg's compositor is Weston
    xwayland = session == "wayland" and bool(x_display)
    inside_gamescope = bool(env.get("GAMESCOPE_WAYLAND_DISPLAY")) or desktop == "gamescope"
    sandbox = "flatpak" if env.get("FLATPAK_ID") or os.path.exists("/.flatpak-info") else ("snap" if env.get("SNAP") else "")
    has_x = bool(x_display)
    graphical = session in ("x11", "wayland")

    processes, proc_denied = find_game_processes(proc_root, appid)
    gamescope_displays = tuple(dict.fromkeys(p.display for p in processes if p.is_gamescope and p.display))
    nested = tuple(d for d in gamescope_displays if d != x_display)

    report = SessionReport(session_type=session, desktop=desktop, desktop_raw=env.get("XDG_CURRENT_DESKTOP", ""),
                           x_display=x_display, wayland_display=wl_display, xwayland=xwayland,
                           inside_gamescope=inside_gamescope, gamescope_displays=gamescope_displays,
                           game_running=bool(processes), game_processes=tuple(processes), sandbox=sandbox, wsl=wsl)
    caps = report.capabilities

    def cap(cid, title, status, explanation, remedy="", mechanism="", **detail):
        caps[cid] = Capability(cid, title, status, explanation, remedy, mechanism, detail)

    no_session = "No graphical session was detected (neither DISPLAY nor WAYLAND_DISPLAY is set)."

    # --- portal ------------------------------------------------------------------------------------
    bus = _Bus(env, which, run)
    portal_versions: dict = {}
    if not graphical:
        cap(CAP_PORTAL, "Desktop portal", Status.TEMPORARILY_UNAVAILABLE, no_session)
    elif not bus.usable:
        cap(CAP_PORTAL, "Desktop portal", Status.TEMPORARILY_UNAVAILABLE, bus.why_not,
            "Log in to a desktop session; on minimal systems install libglib2.0-bin.")
    else:
        first_error = ""
        for interface in _PORTAL_INTERFACES:
            version, error = bus.portal_version(interface)
            if version is not None:
                portal_versions[interface] = version
            elif not first_error:
                first_error = error
                if re.search(r"ServiceUnknown|not provided by any \.service|NameHasNoOwner", error):
                    break
        if portal_versions:
            listing = ", ".join(f"{k} v{v}" for k, v in portal_versions.items())
            cap(CAP_PORTAL, "Desktop portal", Status.AVAILABLE, f"xdg-desktop-portal answers with: {listing}.",
                mechanism="xdg-desktop-portal", interfaces=dict(portal_versions))
        elif re.search(r"ServiceUnknown|not provided by any \.service|NameHasNoOwner", first_error):
            cap(CAP_PORTAL, "Desktop portal", Status.UNSUPPORTED, "xdg-desktop-portal is not installed or not running.",
                "Install xdg-desktop-portal and the backend for your desktop (for example xdg-desktop-portal-kde or -gnome).")
        elif "timed out" in first_error.casefold() or "timeout" in first_error.casefold():
            cap(CAP_PORTAL, "Desktop portal", Status.TEMPORARILY_UNAVAILABLE, "xdg-desktop-portal did not answer in time.",
                "Try again in a moment; restart the portal with: systemctl --user restart xdg-desktop-portal")
        else:
            cap(CAP_PORTAL, "Desktop portal", Status.UNSUPPORTED,
                "xdg-desktop-portal is running but offers none of the shortcut or capture interfaces.",
                "Install the portal backend for your desktop.", error=first_error)

    # --- layer shell ---------------------------------------------------------------------------------
    layer = Status.UNSUPPORTED
    layer_how = ""
    if session != "wayland":
        cap(CAP_LAYER_SHELL, "Wayland layer-shell", Status.UNSUPPORTED,
            "Layer-shell is a Wayland protocol; this is not a Wayland session. X11 overlays do not need it.")
    else:
        supported: Optional[bool] = None
        tool = which("wayland-info")
        if tool:
            code, out, _ = run([tool], 3.0)
            if code == 0 and "wl_compositor" in out:
                supported = "zwlr_layer_shell_v1" in out
                layer_how = "wayland-info"
        if supported is None and desktop in _LAYER_SHELL_YES:
            supported, layer_how = True, "desktop"
        elif supported is None and desktop in _LAYER_SHELL_NO:
            supported, layer_how = False, "desktop"
        if supported is None:
            layer = Status.USER_ACTION_REQUIRED
            cap(CAP_LAYER_SHELL, "Wayland layer-shell", layer,
                "Could not tell whether this compositor supports the layer-shell protocol.",
                "Install wayland-utils (provides wayland-info) so the compositor can be queried.")
        elif not supported:
            who = "GNOME's compositor (Mutter)" if desktop == "gnome" else "This compositor"
            cap(CAP_LAYER_SHELL, "Wayland layer-shell", Status.UNSUPPORTED,
                f"{who} does not implement the layer-shell protocol, so a Wayland overlay cannot be stacked "
                "above the game.", detected_by=layer_how)
        elif not has_layer_shell_library():
            layer = Status.USER_ACTION_REQUIRED
            cap(CAP_LAYER_SHELL, "Wayland layer-shell", layer,
                "The compositor supports layer-shell but the gtk-layer-shell library is not installed.",
                "Install gtk-layer-shell (Debian/Ubuntu: gir1.2-gtklayershell-0.1).", detected_by=layer_how)
        else:
            layer = Status.AVAILABLE
            inferred = "" if layer_how == "wayland-info" else " (inferred from the desktop name)"
            cap(CAP_LAYER_SHELL, "Wayland layer-shell", layer,
                f"The compositor supports layer-shell overlays{inferred}.", mechanism="gtk-layer-shell",
                detected_by=layer_how)

    # --- gamescope -----------------------------------------------------------------------------------
    if nested:
        cap(CAP_GAMESCOPE, "Nested Gamescope session", Status.AVAILABLE,
            f"Path of Exile 2 is running inside Gamescope on X display {nested[0]}; the wheel can attach to it.",
            mechanism="gamescope-x11", displays=list(nested))
    elif proc_denied:
        cap(CAP_GAMESCOPE, "Nested Gamescope session", Status.DENIED,
            "A game process is running but its environment is not readable (different user or restricted /proc).",
            "Run the tool as the same user as Steam.")
    elif inside_gamescope:
        cap(CAP_GAMESCOPE, "Nested Gamescope session", Status.UNSUPPORTED,
            "The tool itself runs inside a Gamescope session (for example Steam Deck Game Mode); there is no "
            "outer desktop to attach from. Windows open as ordinary Gamescope clients.")
    elif which("gamescope"):
        cap(CAP_GAMESCOPE, "Nested Gamescope session", Status.TEMPORARILY_UNAVAILABLE,
            "Gamescope is installed but Path of Exile 2 is not running inside it right now.",
            "Start the game with the Steam launch option: gamescope -- %command%")
    else:
        cap(CAP_GAMESCOPE, "Nested Gamescope session", Status.USER_ACTION_REQUIRED,
            "Gamescope is not installed. It is only needed where the desktop cannot stack an overlay above the game.",
            "Install gamescope and start the game with: gamescope -- %command%")

    # --- overlay -------------------------------------------------------------------------------------
    if not graphical:
        cap(CAP_OVERLAY, "In-game overlay", Status.TEMPORARILY_UNAVAILABLE, no_session)
    elif nested:
        cap(CAP_OVERLAY, "In-game overlay", Status.AVAILABLE,
            f"Overlay windows open on the game's nested Gamescope display {nested[0]}.",
            mechanism="gamescope-x11", display=nested[0])
    elif session == "x11":
        cap(CAP_OVERLAY, "In-game overlay", Status.AVAILABLE,
            "X11 session: an always-on-top window can be placed above a borderless game.", mechanism="x11")
    elif layer is Status.AVAILABLE:
        cap(CAP_OVERLAY, "In-game overlay", Status.AVAILABLE,
            "The wheel and panels are shown as layer-shell surfaces above the game.", mechanism="layer-shell")
    elif layer is Status.USER_ACTION_REQUIRED:
        cap(CAP_OVERLAY, "In-game overlay", Status.USER_ACTION_REQUIRED, caps[CAP_LAYER_SHELL].explanation,
            caps[CAP_LAYER_SHELL].remedy, fallback="window")
    elif has_x:
        cap(CAP_OVERLAY, "In-game overlay", Status.USER_ACTION_REQUIRED,
            "This Wayland compositor has no layer-shell, so the wheel is shown as an always-on-top XWayland "
            "window. That only stays above the game in windowed or borderless mode, and exact stacking is "
            "up to the compositor.",
            "Set the game to borderless windowed mode, or use the launch option: gamescope -- %command%",
            mechanism="xwayland-window", fallback="window")
    else:
        cap(CAP_OVERLAY, "In-game overlay", Status.UNSUPPORTED,
            "This Wayland compositor cannot keep a tool window above the game. Tools open as ordinary windows "
            "(reduced functionality) unless the game runs inside Gamescope.",
            "Run the game in windowed/borderless mode, or use the launch option: gamescope -- %command%",
            fallback="window")

    # --- global shortcuts ------------------------------------------------------------------------------
    binding_hint = "gapplication action local.poe2.Multitool wheel"
    if not graphical:
        cap(CAP_SHORTCUTS, "Global shortcut", Status.TEMPORARILY_UNAVAILABLE, no_session)
    elif nested or session == "x11":
        target = f"the game's Gamescope display {nested[0]}" if nested else "the X11 root window"
        if has_module("Xlib"):
            cap(CAP_SHORTCUTS, "Global shortcut", Status.AVAILABLE, f"The wheel key is grabbed on {target}.",
                mechanism="gamescope-x11-grab" if nested else "x11-grab")
        else:
            cap(CAP_SHORTCUTS, "Global shortcut", Status.USER_ACTION_REQUIRED,
                "The python-xlib module is needed to grab the wheel key.", "Install python3-xlib.",
                mechanism="x11-grab")
    elif "GlobalShortcuts" in portal_versions:
        cap(CAP_SHORTCUTS, "Global shortcut", Status.USER_ACTION_REQUIRED,
            "The desktop's GlobalShortcuts portal is present: it asks you to approve and assign the wheel key "
            "the first time.", "Approve the shortcut request when your desktop shows it.", mechanism="portal",
            portal_version=portal_versions["GlobalShortcuts"])
    else:
        cap(CAP_SHORTCUTS, "Global shortcut", Status.USER_ACTION_REQUIRED,
            "This Wayland desktop offers no shortcut portal, so the tool cannot register a key by itself.",
            f"Add a custom shortcut in your desktop settings that runs: {binding_hint}",
            mechanism="desktop-binding", command=binding_hint)

    # --- clipboard -------------------------------------------------------------------------------------
    wl_paste, wl_copy = which("wl-paste"), which("wl-copy")
    x_clip = "xclip" if which("xclip") else ("xsel" if which("xsel") else "")
    for cid, title, wl_tool, wl_name in ((CAP_CLIPBOARD_READ, "Clipboard read", wl_paste, "wl-paste"),
                                         (CAP_CLIPBOARD_WRITE, "Clipboard write", wl_copy, "wl-copy")):
        verb = "read" if cid == CAP_CLIPBOARD_READ else "written"
        if not graphical:
            cap(cid, title, Status.TEMPORARILY_UNAVAILABLE, no_session)
        elif has_x and x_clip and (nested or session == "x11" or not wl_tool):
            via = " through XWayland" if session == "wayland" else ""
            cap(cid, title, Status.AVAILABLE, f"The clipboard is {verb} with {x_clip}{via}.", mechanism=x_clip, tool=x_clip)
        elif session == "wayland" and wl_tool:
            cap(cid, title, Status.AVAILABLE, f"The clipboard is {verb} with {wl_name}.", mechanism=wl_name, tool=wl_name)
        else:
            package = "wl-clipboard" if session == "wayland" and not has_x else "xclip"
            cap(cid, title, Status.USER_ACTION_REQUIRED, f"No clipboard tool is installed, so item text cannot be {verb}.",
                f"Install {package}. Pasting into the tool by hand still works.")

    # --- input synthesis (sending Ctrl+C / Ctrl+Alt+C to the game) -----------------------------------------
    if not graphical:
        cap(CAP_INPUT, "Send keys to the game", Status.TEMPORARILY_UNAVAILABLE, no_session)
    elif has_x and which("xdotool"):
        note = " The game is an XWayland client, so X11 key events reach it." if session == "wayland" else ""
        cap(CAP_INPUT, "Send keys to the game", Status.AVAILABLE, "Key presses are sent with xdotool." + note,
            mechanism="xdotool")
    elif session == "wayland" and (which("ydotool") or which("wtype")):
        tool = "ydotool" if which("ydotool") else "wtype"
        cap(CAP_INPUT, "Send keys to the game", Status.AVAILABLE, f"Key presses are sent with {tool}.", mechanism=tool)
    else:
        cap(CAP_INPUT, "Send keys to the game", Status.USER_ACTION_REQUIRED,
            "No tool to send the copy keystroke is installed; copy the item yourself with Ctrl+C.",
            "Install xdotool.")

    # --- screen capture --------------------------------------------------------------------------------
    if not graphical:
        cap(CAP_CAPTURE, "Screen capture", Status.TEMPORARILY_UNAVAILABLE, no_session)
    elif nested and which("gamescopectl") and any(
            p.is_gamescope and p.display in nested and p.gamescope_socket for p in processes):
        cap(CAP_CAPTURE, "Screen capture", Status.AVAILABLE,
            "Gamescope captures its rendered game frame.", mechanism="gamescopectl", display=nested[0])
    elif nested or session == "x11":
        cap(CAP_CAPTURE, "Screen capture", Status.AVAILABLE,
            "The game window is captured directly from the X display.", mechanism="x11",
            display=nested[0] if nested else x_display)
    elif "ScreenCast" in portal_versions or "Screenshot" in portal_versions:
        which_iface = "ScreenCast" if "ScreenCast" in portal_versions else "Screenshot"
        cap(CAP_CAPTURE, "Screen capture", Status.USER_ACTION_REQUIRED,
            "Wayland only allows capture after you pick the game window or screen in the desktop's share dialog.",
            "Approve the screen share request when a scan tool asks for it.", mechanism="portal-" + which_iface.lower(),
            portal_version=portal_versions[which_iface])
    else:
        cap(CAP_CAPTURE, "Screen capture", Status.UNSUPPORTED,
            "No capture portal is available on this Wayland session, so scan tools cannot see the game. "
            "Text-based tools keep working.", "Install xdg-desktop-portal with the backend for your desktop.")

    # --- OCR -------------------------------------------------------------------------------------------
    tesseract = which("tesseract")
    if not tesseract:
        cap(CAP_OCR, "Text recognition (OCR)", Status.USER_ACTION_REQUIRED, "The tesseract OCR engine is not installed.",
            "Install tesseract-ocr and tesseract-ocr-eng.")
    else:
        code, out, err = run([tesseract, "--list-langs"], 5.0)
        langs = sorted(l.strip() for l in (out + "\n" + err).splitlines()[0:200]
                       if re.fullmatch(r"[A-Za-z_]{3,}(?:[_-][A-Za-z0-9_]+)*", l.strip()) and l.strip() != "osd")
        if code != 0:
            cap(CAP_OCR, "Text recognition (OCR)", Status.TEMPORARILY_UNAVAILABLE,
                "tesseract is installed but did not run correctly.", "Reinstall tesseract-ocr.", error=(err or out).strip()[:200])
        elif "eng" not in langs:
            cap(CAP_OCR, "Text recognition (OCR)", Status.USER_ACTION_REQUIRED,
                "tesseract is installed without English language data.", "Install tesseract-ocr-eng.", languages=langs)
        else:
            cap(CAP_OCR, "Text recognition (OCR)", Status.AVAILABLE,
                f"tesseract is ready ({', '.join(langs)}).", mechanism="tesseract", languages=langs)

    # --- tray ------------------------------------------------------------------------------------------
    if not graphical:
        cap(CAP_TRAY, "Tray icon", Status.TEMPORARILY_UNAVAILABLE, no_session)
    elif not bus.usable:
        cap(CAP_TRAY, "Tray icon", Status.TEMPORARILY_UNAVAILABLE, bus.why_not)
    else:
        owner = bus.name_has_owner("org.kde.StatusNotifierWatcher")
        if owner:
            cap(CAP_TRAY, "Tray icon", Status.AVAILABLE, "The desktop has a status notifier (tray) host.",
                mechanism="status-notifier")
        elif owner is None:
            cap(CAP_TRAY, "Tray icon", Status.TEMPORARILY_UNAVAILABLE, "The session bus did not answer the tray query.")
        elif desktop == "gnome":
            cap(CAP_TRAY, "Tray icon", Status.USER_ACTION_REQUIRED, "GNOME shows tray icons only with an extension.",
                "Install and enable the 'AppIndicator and KStatusNotifierItem Support' GNOME extension.")
        else:
            cap(CAP_TRAY, "Tray icon", Status.UNSUPPORTED,
                "No status notifier host is running, so there is nowhere to show a tray icon. The dashboard "
                "window stays the way to reach the tool.", "Add a system tray widget to your panel.")

    # --- backend recommendation + monitors ----------------------------------------------------------------
    if nested or session == "x11":
        report.recommended_gdk_backend = "x11"
    elif session == "wayland":
        report.recommended_gdk_backend = "wayland" if layer is Status.AVAILABLE or not has_x else "x11"
    if with_monitors and graphical:
        report.monitors = tuple(enumerate_monitors(env, which=which, run=run))
    return report


# --------------------------------------------------------------------------------------------------------
# Monitors
# --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Monitor:
    """One active output in compositor (logical) coordinates.

    ``width``/``height`` are the size of the area the output covers in the same coordinate space as
    ``x``/``y`` (for ``wlr-randr`` and ``kscreen`` this is the mode size divided by ``scale``).
    """
    name: str                       # connector name: DP-1, HDMI-A-1, XWAYLAND0
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    primary: bool = False
    refresh: float = 0.0            # Hz, 0 when unknown
    description: str = ""           # make / model when the source provides it
    width_mm: int = 0
    height_mm: int = 0
    source: str = ""                # "xrandr" | "wlr-randr" | "kscreen" | "gdk"

    @property
    def identity(self) -> str:
        """Stable key to persist the user's choice: description when known (survives connector renumbering),
        otherwise the connector name."""
        return f"{self.description}|{self.name}" if self.description else self.name

    @property
    def rect(self) -> "tuple[int, int, int, int]":
        return self.x, self.y, self.width, self.height

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px < self.x + self.width and self.y <= py < self.y + self.height

    def as_dict(self) -> dict:
        return asdict(self)


_XRANDR_HEAD = re.compile(
    r"^(?P<name>\S+) connected(?P<primary> primary)? (?P<w>\d+)x(?P<h>\d+)\+(?P<x>-?\d+)\+(?P<y>-?\d+)"
    r"(?:\s+(?P<rot>normal|left|inverted|right))?[^\n]*?(?:(?P<wmm>\d+)mm x (?P<hmm>\d+)mm)?\s*$")


def parse_xrandr(text: str) -> list:
    """Parse ``xrandr --query`` output into active monitors (connected outputs that have a geometry)."""
    monitors: list = []
    current: Optional[dict] = None
    for line in text.splitlines():
        m = _XRANDR_HEAD.match(line)
        if m:
            current = dict(name=m["name"], x=int(m["x"]), y=int(m["y"]), width=int(m["w"]), height=int(m["h"]),
                           primary=bool(m["primary"]), width_mm=int(m["wmm"] or 0), height_mm=int(m["hmm"] or 0),
                           refresh=0.0)
            monitors.append(current)
        elif line[:1] not in (" ", "\t"):
            current = None
        elif current is not None and current["refresh"] == 0.0:
            rate = re.search(r"(\d+(?:\.\d+)?)\*", line)
            if rate:
                current["refresh"] = float(rate.group(1))
    return _finish_monitors([Monitor(source="xrandr", **m) for m in monitors])


def _logical(width: int, height: int, scale: float, transform: str = "") -> "tuple[int, int]":
    if any(t in str(transform) for t in ("90", "270")):
        width, height = height, width
    scale = _scale(scale)
    return int(round(width / scale)), int(round(height / scale))


def _scale(value: Any) -> float:
    """A usable output scale: anything that is not a finite number in (0, 16] counts as 1.0."""
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return 1.0
    return scale if 0.0 < scale <= 16.0 else 1.0        # NaN fails both comparisons


def _finish_monitors(monitors: list) -> list:
    """Drop outputs without an area and make the first one primary when none claims to be."""
    monitors = [m for m in monitors if m.width > 0 and m.height > 0]
    if monitors and not any(m.primary for m in monitors):
        monitors[0] = replace(monitors[0], primary=True)
    return monitors


def parse_wlr_randr(text: str) -> list:
    """Parse ``wlr-randr --json`` (wlroots compositors: Sway, Hyprland, river, labwc, niri...)."""
    monitors = []
    for out in json.loads(text):
        if not out.get("enabled"):
            continue
        mode = next((m for m in out.get("modes", []) if m.get("current")), None)
        if mode is None:
            continue
        scale = _scale(out.get("scale"))
        w, h = _logical(int(mode["width"]), int(mode["height"]), scale, out.get("transform", ""))
        pos = out.get("position") or {}
        size = out.get("physical_size") or {}
        monitors.append(Monitor(name=str(out.get("name", "")), x=int(pos.get("x", 0)), y=int(pos.get("y", 0)),
                                width=w, height=h, scale=scale, refresh=float(mode.get("refresh") or 0.0),
                                description=" ".join(filter(None, (out.get("make"), out.get("model")))).strip(),
                                width_mm=int(size.get("width") or 0), height_mm=int(size.get("height") or 0),
                                source="wlr-randr"))
    return _finish_monitors(monitors)


def parse_kscreen(text: str) -> list:
    """Parse ``kscreen-doctor -j`` (KDE Plasma)."""
    data = json.loads(text)
    monitors = []
    for out in data.get("outputs", []):
        if not out.get("enabled") or not out.get("connected", True):
            continue
        modes = {str(m.get("id")): m for m in out.get("modes", [])}
        mode = modes.get(str(out.get("currentModeId")), {})
        size = mode.get("size") or out.get("size") or {}
        if not size:
            continue
        scale = _scale(out.get("scale"))
        rotation = {2: "90", 8: "270"}.get(out.get("rotation"), "")
        w, h = _logical(int(size["width"]), int(size["height"]), scale, rotation)
        pos = out.get("pos") or {}
        mm = out.get("sizeMM") or {}
        monitors.append(Monitor(name=str(out.get("name", "")), x=int(pos.get("x", 0)), y=int(pos.get("y", 0)),
                                width=w, height=h, scale=scale, primary=out.get("priority") == 1 or out.get("primary") is True,
                                refresh=float(mode.get("refreshRate") or 0.0),
                                width_mm=int(mm.get("width") or 0), height_mm=int(mm.get("height") or 0),
                                source="kscreen"))
    return _finish_monitors(monitors)


def enumerate_monitors(env: Optional[Env] = None, *, which: Optional[Callable[[str], Optional[str]]] = None,
                       run: Optional[Runner] = None) -> list:
    """Active monitors without GTK, from the first source that answers.

    Wayland: ``kscreen-doctor -j`` (KDE), ``wlr-randr --json`` (wlroots), then ``xrandr`` through XWayland.
    X11: ``xrandr --query``. Returns ``[]`` when nothing answers (use :func:`monitors_from_gdk` inside the
    GTK process instead - it is authoritative there). Blocking; never raises.
    """
    env = os.environ if env is None else env
    which, run = _safe_which(which or shutil.which), _safe_run(run or _default_run)
    sources: list = []
    if env.get("WAYLAND_DISPLAY"):
        sources += [("kscreen-doctor", ["-j"], parse_kscreen), ("wlr-randr", ["--json"], parse_wlr_randr)]
    if env.get("DISPLAY"):
        sources.append(("xrandr", ["--query"], parse_xrandr))
    for tool, args, parser in sources:
        path = which(tool)
        if not path:
            continue
        code, out, _ = run([path, *args], 4.0)
        if code != 0 or not out.strip():
            continue
        try:
            monitors = parser(out)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            continue
        if monitors:
            return monitors
    return []


def monitors_from_gdk(display: Any) -> list:
    """Convert a ``Gdk.Display`` (GTK 4) into :class:`Monitor` objects.

    The caller passes the display, so this module still never imports GTK. GDK geometry is already in
    logical (application) pixels; ``scale`` is the integer or fractional scale GDK reports.
    """
    model = display.get_monitors()
    monitors = []
    for index in range(model.get_n_items()):
        mon = model.get_item(index)
        geo = mon.get_geometry()
        scale = float(mon.get_scale()) if hasattr(mon, "get_scale") else float(mon.get_scale_factor())
        description = " ".join(filter(None, (mon.get_manufacturer(), mon.get_model()))).strip()
        monitors.append(Monitor(name=mon.get_connector() or f"monitor-{index}", x=geo.x, y=geo.y, width=geo.width,
                                height=geo.height, scale=scale, primary=index == 0,
                                refresh=(mon.get_refresh_rate() or 0) / 1000.0, description=description,
                                width_mm=mon.get_width_mm() or 0, height_mm=mon.get_height_mm() or 0, source="gdk"))
    return monitors


def pick_monitor(monitors: Sequence[Monitor], identity: str = "") -> Optional[Monitor]:
    """The monitor saved as ``identity`` (exact identity, then connector name), else the primary, else the
    first. ``None`` only for an empty list."""
    if not monitors:
        return None
    if identity:
        for mon in monitors:
            if mon.identity == identity:
                return mon
        name = identity.rsplit("|", 1)[-1]
        for mon in monitors:
            if mon.name == name:
                return mon
    return next((m for m in monitors if m.primary), monitors[0])


def clamp_to_monitors(x: int, y: int, width: int, height: int, monitors: Sequence[Monitor],
                      prefer: Optional[Monitor] = None) -> "tuple[int, int, int, int]":
    """Move (and if needed shrink) a rectangle so it lies fully on one monitor.

    The monitor containing the rectangle's centre is kept; if the centre is on no monitor (its monitor was
    unplugged) ``prefer`` or the primary monitor is used. Returns ``(x, y, width, height)``.
    """
    if not monitors:
        return x, y, width, height
    cx, cy = x + width / 2, y + height / 2
    target = next((m for m in monitors if m.contains(cx, cy)), None) or prefer or pick_monitor(monitors)
    width, height = min(width, target.width), min(height, target.height)
    x = min(max(x, target.x), target.x + target.width - width)
    y = min(max(y, target.y), target.y + target.height - height)
    return int(x), int(y), int(width), int(height)
