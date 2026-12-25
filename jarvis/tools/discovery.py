"""Windows application discovery.

The strategy is the one that already worked (known paths -> PATH -> Start Menu ->
Program Files -> uninstall registry), with three changes that make it safe to call
from a live request:

1. Every scan is bounded by an entry budget, a depth limit **and** a wall-clock
   deadline. The previous implementation called ``rglob("*.exe")`` over
   ``%LOCALAPPDATA%`` and over arbitrary registry ``InstallLocation`` values, which
   can traverse hundreds of thousands of files while the user waits.
2. Candidates are scored. Previously ``candidates[0]`` was "whatever the filesystem
   happened to enumerate first"; a Chromium build under Program Files could win over
   the real Chrome. Exact stem matches beat prefix matches, ``.exe`` beats ``.lnk``,
   and uninstallers/updaters/helpers are rejected outright.
3. Results (including "not found") are cached with a TTL, so a repeated request does
   not repeat a multi-second scan.

Additional fast source: ``App Paths`` in the registry, which resolves
``chrome.exe``/``firefox.exe`` style lookups instantly.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from jarvis.config.settings import get_settings
from jarvis.core.logger import get_logger
from jarvis.core.windows import APP_DEFINITIONS, app_definition, normalize_app_name

log = get_logger()

_CACHE_TTL_S = 300.0
_cache: dict[str, tuple[float, str | None]] = {}
_cache_lock = threading.Lock()

_START_MENU_MAX_DEPTH = 5
_START_MENU_MAX_ENTRIES = 4000
_PROGRAM_DIR_MAX_DEPTH = 3
_PROGRAM_DIR_MAX_ENTRIES = 3000

# Executables that are never the application the user meant.
_NOISE_TOKENS = (
    "unins",
    "setup",
    "installer",
    "update",
    "updater",
    "crashpad",
    "crashreport",
    "helper",
    "report",
    "vcredist",
    "redist",
    "elevate",
    "notification_helper",
    "notification-helper",
    "diagnostic",
    "unpack",
    "7z",
    "aria2",
)


@dataclass(frozen=True)
class Candidate:
    path: str
    is_link: bool
    depth: int

    @property
    def stem(self) -> str:
        return normalize_app_name(Path(self.path).stem)


class _Deadline:
    def __init__(self, seconds: float) -> None:
        self.started = time.monotonic()
        self.seconds = max(0.1, seconds)

    @property
    def expired(self) -> bool:
        return (time.monotonic() - self.started) > self.seconds

    @property
    def remaining(self) -> float:
        return max(0.0, self.seconds - (time.monotonic() - self.started))


def _iter_files(
    root: Path,
    *,
    deadline: _Deadline,
    max_depth: int,
    max_entries: int,
    suffixes: tuple[str, ...],
) -> Iterator[Candidate]:
    if not root.exists():
        return

    seen = 0
    root_depth = len(root.parts)

    stack: list[Path] = [root]
    while stack:
        if deadline.expired or seen >= max_entries:
            return
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except (PermissionError, FileNotFoundError, OSError):
            continue

        for entry in entries:
            seen += 1
            if seen >= max_entries or deadline.expired:
                return
            try:
                if entry.is_dir(follow_symlinks=False):
                    # Directory depth counted from the root: root/sub is depth 1.
                    directory_depth = len(Path(entry.path).parts) - root_depth
                    if directory_depth <= max_depth:
                        stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue

            name = entry.name.lower()
            if not name.endswith(suffixes):
                continue
            if any(token in name for token in _NOISE_TOKENS):
                continue
            yield Candidate(
                path=entry.path,
                is_link=name.endswith((".lnk", ".url")),
                # File depth: a file directly in the root is depth 0.
                depth=max(0, len(Path(entry.path).parts) - root_depth - 1),
            )


def _score(candidate: Candidate, needle: str) -> int | None:
    """Lower is better. None means "reject"."""

    stem = candidate.stem
    if not stem:
        return None

    if stem == needle:
        rank = 0
    elif stem.startswith(needle) and len(needle) >= 3:
        rank = 10
    elif needle in stem and len(needle) >= 4:
        rank = 20
    elif stem in needle and len(stem) >= 4:
        rank = 25
    else:
        return None

    if candidate.is_link:
        rank += 2
    rank += min(candidate.depth, 6)
    return rank


def _best(candidates: list[Candidate], needle: str) -> str | None:
    scored: list[tuple[int, int, str]] = []
    for candidate in candidates:
        rank = _score(candidate, needle)
        if rank is not None:
            scored.append((rank, len(candidate.path), candidate.path))
    if not scored:
        return None
    scored.sort()
    return scored[0][2]


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def _known_paths(app: str) -> str | None:
    definition = app_definition(app)
    if definition is None:
        return None
    for raw in definition.known_paths:
        candidate = Path(os.path.expandvars(raw))
        if candidate.is_file():
            return str(candidate)
    return None


def _from_path_env(app: str) -> str | None:
    for name in (app, f"{app}.exe"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _from_app_paths_registry(app: str) -> str | None:
    """HKLM/HKCU ...\\CurrentVersion\\App Paths\\<app>.exe - the fastest source."""

    subkeys = (f"{app}.exe", app)
    hives = (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER)

    for subkey in subkeys:
        for hive in hives:
            try:
                with winreg.OpenKey(
                    hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{subkey}"
                ) as key:
                    value, _ = winreg.QueryValueEx(key, "")
                    if value:
                        path = Path(os.path.expandvars(str(value).strip('"')))
                        if path.is_file():
                            return str(path)
            except OSError:
                continue
    return None


def _start_menu_roots() -> list[Path]:
    roots: list[Path] = []
    for env_name in ("APPDATA", "PROGRAMDATA"):
        base = os.getenv(env_name)
        if not base:
            continue
        root = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if root.exists():
            roots.append(root)
    return roots


def _from_start_menu(needle: str, deadline: _Deadline) -> str | None:
    candidates: list[Candidate] = []
    for root in _start_menu_roots():
        if deadline.expired:
            break
        candidates.extend(
            _iter_files(
                root,
                deadline=deadline,
                max_depth=_START_MENU_MAX_DEPTH,
                max_entries=_START_MENU_MAX_ENTRIES,
                suffixes=(".lnk", ".exe", ".url"),
            )
        )
    return _best(candidates, needle)


def _program_roots() -> list[Path]:
    roots: list[Path] = []
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.getenv(env_name)
        if base:
            roots.append(Path(base))
    local = os.getenv("LOCALAPPDATA")
    if local:
        # Only the shallow "Programs" folder - never the whole LOCALAPPDATA tree.
        programs = Path(local) / "Programs"
        if programs.exists():
            roots.append(programs)
    return roots


def _from_program_files(needle: str, deadline: _Deadline) -> str | None:
    candidates: list[Candidate] = []

    for root in _program_roots():
        if deadline.expired:
            break
        try:
            children = [entry for entry in os.scandir(root) if entry.is_dir()]
        except (PermissionError, FileNotFoundError, OSError):
            continue

        for entry in children:
            if deadline.expired:
                break
            folder = normalize_app_name(entry.name)
            if not folder:
                continue
            if not (needle in folder or folder in needle):
                continue
            candidates.extend(
                _iter_files(
                    Path(entry.path),
                    deadline=deadline,
                    max_depth=_PROGRAM_DIR_MAX_DEPTH,
                    max_entries=_PROGRAM_DIR_MAX_ENTRIES,
                    suffixes=(".exe",),
                )
            )

    return _best(candidates, needle)


_UNINSTALL_KEYS = (
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
)


def _from_uninstall_registry(needle: str, deadline: _Deadline) -> str | None:
    candidates: list[Candidate] = []

    for hive, key_path in _UNINSTALL_KEYS:
        if deadline.expired:
            break
        try:
            with winreg.OpenKey(hive, key_path) as root:
                count = winreg.QueryInfoKey(root)[0]
                for index in range(count):
                    if deadline.expired:
                        break
                    try:
                        subkey_name = winreg.EnumKey(root, index)
                        with winreg.OpenKey(root, subkey_name) as app_key:

                            def value_of(name: str) -> str:
                                try:
                                    return str(winreg.QueryValueEx(app_key, name)[0] or "")
                                except OSError:
                                    return ""

                            display_name = value_of("DisplayName")
                            if display_name and needle not in normalize_app_name(display_name):
                                continue

                            icon = value_of("DisplayIcon")
                            if icon:
                                icon_path = Path(
                                    os.path.expandvars(icon.split(",")[0].strip('"'))
                                )
                                if icon_path.is_file() and icon_path.suffix.lower() == ".exe":
                                    candidates.append(
                                        Candidate(str(icon_path), is_link=False, depth=1)
                                    )

                            location = value_of("InstallLocation")
                            if location:
                                base = Path(os.path.expandvars(location))
                                if base.exists():
                                    candidates.extend(
                                        _iter_files(
                                            base,
                                            deadline=deadline,
                                            max_depth=2,
                                            max_entries=800,
                                            suffixes=(".exe",),
                                        )
                                    )
                    except Exception:
                        continue
        except OSError as exc:
            log.warning("registry_scan_failed", key=key_path, error=str(exc))

    return _best(candidates, needle)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _search_order(app: str) -> list[str]:
    definition = app_definition(app)
    if definition is not None:
        names = list(definition.discovery_names) or [definition.key]
    else:
        names = [app]
    needle = normalize_app_name(names[0])
    return [needle] + [normalize_app_name(item) for item in names[1:]]


def discover_application(app: str) -> str | None:
    """Best-effort discovery of an application, bounded by a deadline."""

    deadline = _Deadline(get_settings().discovery_deadline_s)
    needles = [needle for needle in _search_order(app) if needle]
    if not needles:
        return None

    for needle in needles:
        for finder in (
            _from_app_paths_registry,
            _from_path_env,
        ):
            try:
                found = finder(needle)
            except Exception as exc:  # pragma: no cover - registry access failures
                log.warning("discovery_source_failed", source=finder.__name__, error=str(exc))
                found = None
            if found:
                return found

    for needle in needles:
        for finder in (_from_start_menu, _from_program_files, _from_uninstall_registry):
            if deadline.expired:
                log.warning(
                    "discovery_deadline_reached",
                    app=app,
                    seconds=get_settings().discovery_deadline_s,
                )
                return None
            try:
                found = finder(needle, deadline)
            except Exception as exc:  # pragma: no cover
                log.warning("discovery_source_failed", source=finder.__name__, error=str(exc))
                found = None
            if found:
                return found

    return None


def resolve_application(app: str, *, use_cache: bool = True) -> str | None:
    """Resolve an application name to an executable or Start Menu shortcut."""

    if not app or not str(app).strip():
        return None

    # An explicit path is used as-is: no discovery, no guessing.
    literal = Path(os.path.expandvars(str(app).strip().strip('"')))
    if literal.is_file():
        return str(literal)

    normalized = normalize_app_name(app)
    if not normalized:
        return None

    now = time.monotonic()
    if use_cache:
        with _cache_lock:
            cached = _cache.get(normalized)
            if cached is not None and now - cached[0] < _CACHE_TTL_S:
                return cached[1]

    resolved = _known_paths(app) or discover_application(app)

    with _cache_lock:
        _cache[normalized] = (now, resolved)

    if resolved:
        log.info("application_resolved", app=app, path=resolved, cached=False)
    else:
        log.warning("application_not_found", app=app)
    return resolved


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def preferred_exe_names(app: str) -> frozenset[str]:
    definition = app_definition(app)
    if definition is None:
        return frozenset()
    return definition.exe_names


def known_app_keys() -> list[str]:
    return sorted(APP_DEFINITIONS)
