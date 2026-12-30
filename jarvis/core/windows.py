"""Window enumeration, application identity and verified activation.

Two failures in the previous implementation are fixed here:

1. ``_window_matches_app`` decided identity by substring-matching the window
   *title* (``"code" in title``). Any editor showing a file named ``code.py``, or a
   browser tab called ``calculator.net``, was treated as the requested application -
   so Ctrl+T and the pasted text could land in the wrong program.

   Identity is now resolved from the window's owning **process executable name**
   (hwnd -> GetWindowThreadProcessId -> psutil). Tight, anchored title regexes are
   used only as a fallback for applications whose window belongs to a host process
   (e.g. UWP apps hosted by ApplicationFrameHost.exe).

2. ``_activate_window`` reported success whenever the ctypes call did not raise.
   ``SetForegroundWindow`` returns a BOOL and frequently returns 0 without raising,
   so focus "succeeded" while another window still had focus.

   Activation now attaches the input queues, brings the window up, and then
   **confirms** ``GetForegroundWindow() == hwnd`` - retrying with backoff.

Window enumeration is done directly through ``EnumWindows`` instead of pygetwindow's
private ``window._hWnd`` attribute, which also removes a dependency on PyGetWindow
internals.
"""

from __future__ import annotations

import ctypes
import re
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import psutil

from jarvis.core.errors import RetryableToolError
from jarvis.core.logger import get_logger

log = get_logger()

SW_RESTORE = 9
SW_MINIMIZE = 6
SW_MAXIMIZE = 3
WM_CLOSE = 0x0010
HWND_TOP = 0
SWP_NOZORDER = 0x0004
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002


def _optional_user32(name: str, *args: object) -> object | None:
    """Call a user32 function if it exists on the current (possibly fake) object."""

    method = getattr(_user32, name, None)
    if method is None:
        return None
    try:
        return method(*args)
    except Exception:
        return None


def _current_thread_id() -> int:
    try:
        return int(ctypes.windll.kernel32.GetCurrentThreadId())
    except Exception:
        return 0


def _force_foreground(hwnd: int, *, alt_tap: bool) -> None:
    """Try the documented ways to make a background process own the foreground.

    Windows' foreground lock refuses ``SetForegroundWindow`` from a process that did
    not receive the last input event (which is exactly JARVIS's situation when it is
    triggered by Telegram). Tapping ALT releases that lock for this process.
    """

    if alt_tap:
        _optional_user32("keybd_event", VK_MENU, 0, 0, 0)
        _optional_user32("keybd_event", VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    _optional_user32("BringWindowToTop", wintypes.HWND(hwnd))
    _optional_user32(
        "SetWindowPos",
        wintypes.HWND(hwnd),
        HWND_TOP,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_SHOWWINDOW,
    )
    _optional_user32("SetForegroundWindow", wintypes.HWND(hwnd))
    _optional_user32("SetFocus", wintypes.HWND(hwnd))


def enable_dpi_awareness() -> bool:
    """Make this process per-monitor DPI aware.

    Without this, a non-aware process sees a virtualised desktop (e.g. 1536x864 on
    a 1920x1080 display at 125% scaling) while PyAutoGUI - which sets its own DPI
    awareness on import - works in physical pixels. Mouse coordinates taken from a
    screenshot would then be clamped or delivered to the wrong place. Calling this
    before any GUI work keeps coordinates, screenshots and screen bounds consistent.
    """

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return True
    except Exception:
        pass
    try:
        return bool(ctypes.windll.user32.SetProcessDPIAware())
    except Exception:
        return False

# ---------------------------------------------------------------------------
# Application identities
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AppDefinition:
    key: str
    exe_names: frozenset[str]
    aliases: tuple[str, ...]
    title_regexes: tuple[str, ...] = ()
    known_paths: tuple[str, ...] = ()
    discovery_names: tuple[str, ...] = ()

    def title_matches(self, title: str) -> bool:
        if not title:
            return False
        return any(re.search(pattern, title) for pattern in self.title_regexes)


def _definitions() -> dict[str, AppDefinition]:
    program_files = ("C:\\Program Files", "C:\\Program Files (x86)")
    local_appdata = str(Path.home() / "AppData" / "Local")
    roaming = str(Path.home() / "AppData" / "Roaming")

    return {
        "chrome": AppDefinition(
            key="chrome",
            exe_names=frozenset({"chrome.exe"}),
            aliases=("chrome", "google chrome", "کروم", "مرورگر کروم"),
            title_regexes=(r"(?i)google chrome\s*$",),
            known_paths=(
                R"C:\Program Files\Google\Chrome\Application\chrome.exe",
                R"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                local_appdata + R"\Google\Chrome\Application\chrome.exe",
            ),
            discovery_names=("chrome", "google chrome"),
        ),
        "firefox": AppDefinition(
            key="firefox",
            exe_names=frozenset({"firefox.exe"}),
            aliases=("firefox", "mozilla firefox", "فایرفاکس"),
            title_regexes=(r"(?i)-\s*mozilla firefox\s*$",),
            known_paths=(R"C:\Program Files\Mozilla Firefox\firefox.exe",),
            discovery_names=("firefox", "mozilla firefox"),
        ),
        "edge": AppDefinition(
            key="edge",
            exe_names=frozenset({"msedge.exe"}),
            aliases=("edge", "microsoft edge", "msedge", "اج"),
            title_regexes=(r"(?i)-\s*microsoft edge\s*$",),
            known_paths=(R"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",),
            discovery_names=("microsoft edge", "edge"),
        ),
        "notepad": AppDefinition(
            key="notepad",
            exe_names=frozenset({"notepad.exe"}),
            aliases=("notepad", "note pad", "دفترچه یادداشت", "نوت پد", "نوتپد", "نوت‌پد"),
            title_regexes=(r"(?i)-\s*notepad\s*$", r"(?i)^notepad$"),
            known_paths=(r"C:\Windows\System32\notepad.exe",),
            discovery_names=("notepad",),
        ),
        "calculator": AppDefinition(
            key="calculator",
            exe_names=frozenset({"calc.exe", "calculator.exe", "calculatorapp.exe"}),
            aliases=("calculator", "calc", "ماشین حساب", "ماشینحساب"),
            title_regexes=(r"(?i)^calculator\b",),
            known_paths=(r"C:\Windows\System32\calc.exe",),
            discovery_names=("calculator",),
        ),
        "spotify": AppDefinition(
            key="spotify",
            exe_names=frozenset({"spotify.exe"}),
            aliases=("spotify", "اسپاتیفای"),
            title_regexes=(r"(?i)^spotify\b",),
            known_paths=(roaming + R"\Spotify\Spotify.exe",),
            discovery_names=("spotify",),
        ),
        "vscode": AppDefinition(
            key="vscode",
            exe_names=frozenset({"code.exe", "code - insiders.exe"}),
            aliases=(
                "vscode",
                "vs code",
                "visual studio code",
                "code",
                "وی اس کد",
            ),
            title_regexes=(r"(?i)-\s*visual studio code\s*$", r"(?i)\bvisual studio code\b"),
            known_paths=(
                local_appdata + R"\Programs\Microsoft VS Code\Code.exe",
                *[f"{base}\\Microsoft VS Code\\Code.exe" for base in program_files],
            ),
            discovery_names=("visual studio code", "vs code"),
        ),
        "webstorm": AppDefinition(
            key="webstorm",
            exe_names=frozenset({"webstorm64.exe", "webstorm.exe"}),
            aliases=("webstorm", "web storm"),
            title_regexes=(r"(?i)\bwebstorm\b",),
            known_paths=(local_appdata + R"\JetBrains\Toolbox\apps\WebStorm\bin\webstorm64.exe",),
            discovery_names=("webstorm",),
        ),
        "pycharm": AppDefinition(
            key="pycharm",
            exe_names=frozenset({"pycharm64.exe", "pycharm.exe"}),
            aliases=("pycharm", "py charm", "پای چارم"),
            title_regexes=(r"(?i)\bpycharm\b",),
            known_paths=(local_appdata + R"\Programs\PyCharm\bin\pycharm64.exe",),
            discovery_names=("pycharm",),
        ),
        "intellij": AppDefinition(
            key="intellij",
            exe_names=frozenset({"idea64.exe", "idea.exe"}),
            aliases=("intellij", "intellij idea", "idea", "اینتلی"),
            title_regexes=(r"(?i)\bintellij idea\b",),
            known_paths=(local_appdata + R"\Programs\IntelliJ IDEA\bin\idea64.exe",),
            discovery_names=("intellij idea", "intellij"),
        ),
        "phpstorm": AppDefinition(
            key="phpstorm",
            exe_names=frozenset({"phpstorm64.exe", "phpstorm.exe"}),
            aliases=("phpstorm", "php storm"),
            title_regexes=(r"(?i)\bphpstorm\b",),
            known_paths=(local_appdata + R"\JetBrains\Toolbox\apps\PhpStorm\bin\phpstorm64.exe",),
            discovery_names=("phpstorm",),
        ),
        "goland": AppDefinition(
            key="goland",
            exe_names=frozenset({"goland64.exe", "goland.exe"}),
            aliases=("goland", "go land"),
            title_regexes=(r"(?i)\bgoland\b",),
            known_paths=(local_appdata + R"\JetBrains\Toolbox\apps\GoLand\bin\goland64.exe",),
            discovery_names=("goland",),
        ),
        "rider": AppDefinition(
            key="rider",
            exe_names=frozenset({"rider64.exe", "rider.exe"}),
            aliases=("rider",),
            title_regexes=(r"(?i)\brider\b",),
            known_paths=(local_appdata + R"\JetBrains\Toolbox\apps\rider\bin\rider64.exe",),
            discovery_names=("rider",),
        ),
        "clion": AppDefinition(
            key="clion",
            exe_names=frozenset({"clion64.exe", "clion.exe"}),
            aliases=("clion", "clion ide"),
            title_regexes=(r"(?i)\bclion\b",),
            known_paths=(local_appdata + R"\JetBrains\Toolbox\apps\CLion\bin\clion64.exe",),
            discovery_names=("clion",),
        ),
    }


APP_DEFINITIONS: dict[str, AppDefinition] = _definitions()


def normalize_app_name(name: str) -> str:
    """Lower-case, strip separators and common extensions (never a bare substring)."""

    if not name:
        return ""

    value = str(name).lower().strip().strip('"').strip("'")

    for extension in (".exe", ".lnk", ".url", ".appref-ms"):
        if value.endswith(extension):
            value = value[: -len(extension)]

    if value.endswith((".bat", ".cmd")):
        value = value[:-4]

    value = value.replace("_", " ").replace("-", " ")
    value = re.sub(r"\s+", " ", value)
    return value.strip()


# Processes that host windows belonging to other applications (UWP apps, shell
# surfaces). When the owning process is one of these, the executable name carries no
# identity information, so the anchored title patterns are used instead.
_HOST_PROCESSES = frozenset(
    {
        "applicationframehost.exe",
        "explorer.exe",
        "runtimebroker.exe",
        "textinputhost.exe",
        "windowsshellexperiencehost.exe",
        "shellexperiencehost.exe",
        "dllhost.exe",
    }
)


def _alias_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for key, definition in APP_DEFINITIONS.items():
        index[normalize_app_name(key)] = key
        for alias in definition.aliases:
            index.setdefault(normalize_app_name(alias), key)
        for exe in definition.exe_names:
            index.setdefault(normalize_app_name(exe), key)
    return index


_ALIAS_INDEX: dict[str, str] = _alias_index()


def resolve_app_key(name: str) -> str | None:
    """Map a user/LLM supplied name to a canonical app key, or None if unknown."""

    normalized = normalize_app_name(name)
    if not normalized:
        return None
    if normalized in _ALIAS_INDEX:
        return _ALIAS_INDEX[normalized]

    # Tolerate decorations the model likes to add ("chrome browser", "the notepad").
    for prefix in ("the ", "open ", "a ", "an "):
        if normalized.startswith(prefix):
            candidate = normalized[len(prefix):]
            if candidate in _ALIAS_INDEX:
                return _ALIAS_INDEX[candidate]

    for token in normalized.split():
        if token in _ALIAS_INDEX:
            return _ALIAS_INDEX[token]

    # Longest alias contained in the name, e.g. "google chrome browser".
    best: tuple[int, str] | None = None
    for alias, key in _ALIAS_INDEX.items():
        if len(alias) >= 4 and alias in normalized:
            if best is None or len(alias) > best[0]:
                best = (len(alias), key)
    return best[1] if best else None


def app_definition(name: str) -> AppDefinition | None:
    key = resolve_app_key(name)
    return APP_DEFINITIONS[key] if key else None


# ---------------------------------------------------------------------------
# Native window enumeration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    pid: int
    exe: str | None = None

    @property
    def exe_key(self) -> str:
        return (self.exe or "").lower()

    def describe(self) -> dict[str, object]:
        return {"hwnd": self.hwnd, "title": self.title, "pid": self.pid, "exe": self.exe}


_user32 = ctypes.windll.user32

_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.BringWindowToTop.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int


_PROCESS_CACHE_TTL_S = 60.0
_process_cache: dict[int, tuple[float, str | None]] = {}
_process_cache_lock = threading.Lock()


def process_name(pid: int | None) -> str | None:
    """Executable name of a pid, cached with a TTL.

    The TTL matters: Windows reuses pids, and a permanent cache would let a stale
    entry make an unrelated process look like the application the user asked for.
    """

    if not pid:
        return None

    now = time.monotonic()
    with _process_cache_lock:
        cached = _process_cache.get(pid)
        if cached is not None and now - cached[0] < _PROCESS_CACHE_TTL_S:
            return cached[1]

    name: str | None = None
    try:
        name = psutil.Process(pid).name()
    except Exception:
        name = None

    with _process_cache_lock:
        if len(_process_cache) > 1024:
            _process_cache.clear()
        _process_cache[pid] = (now, name)
    return name


def _title_of(hwnd: int) -> str:
    try:
        length = _user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(wintypes.HWND(hwnd), buffer, length + 1)
        return buffer.value
    except Exception:
        return ""


def _pid_of(hwnd: int) -> int:
    try:
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _window_info(hwnd: int) -> WindowInfo:
    pid = _pid_of(hwnd)
    return WindowInfo(
        hwnd=int(hwnd),
        title=_title_of(hwnd),
        pid=pid,
        exe=process_name(pid),
    )


def list_windows(*, visible_only: bool = True) -> list[WindowInfo]:
    """Enumerate top-level windows, deterministically ordered by hwnd."""

    windows: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def _callback(hwnd, _lparam):  # pragma: no cover - exercised against the real desktop
        try:
            if visible_only and not _user32.IsWindowVisible(wintypes.HWND(hwnd)):
                return True
            info = _window_info(hwnd)
            if info.title:
                windows.append(info)
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(_callback, 0)
    except Exception as exc:  # pragma: no cover - only on a broken Windows session
        log.error("window_enumeration_failed", error=str(exc))

    windows.sort(key=lambda item: item.hwnd)
    return windows


def foreground_window() -> WindowInfo | None:
    try:
        hwnd = int(_user32.GetForegroundWindow() or 0)
    except Exception:
        return None
    if not hwnd:
        return None
    return _window_info(hwnd)


# ---------------------------------------------------------------------------
# Identity matching
# ---------------------------------------------------------------------------


def window_matches(
    window: WindowInfo,
    definition: AppDefinition,
    *,
    exe_lookup=process_name,
) -> bool:
    """Primary: owning process executable. Fallback: anchored title regex."""

    exe = window.exe
    if exe_lookup is not process_name:
        exe = exe_lookup(window.pid)
    exe_name = (exe or "").lower().strip()

    if exe_name and exe_name in definition.exe_names:
        return True

    if exe_name and exe_name not in _HOST_PROCESSES:
        # The exe is known and it is not this application: do not fall back to the
        # title, otherwise a Notepad window showing "chrome notes.txt" would match.
        return False

    return definition.title_matches(window.title)


def find_windows(
    app: str,
    *,
    windows: Iterable[WindowInfo] | None = None,
    exe_lookup=process_name,
) -> list[WindowInfo]:
    definition = app_definition(app)
    pool = list(windows) if windows is not None else list_windows()

    if definition is None:
        needle = normalize_app_name(app)
        if not needle:
            return []
        return [w for w in pool if needle in w.title.lower()]

    return [w for w in pool if window_matches(w, definition, exe_lookup=exe_lookup)]


def is_foreground(app: str, *, window: WindowInfo | None = None) -> bool:
    """True only when the requested application really owns the foreground window.

    When ``window`` is given, that exact window must be the current foreground
    window. Previously the argument replaced the foreground lookup, so passing any
    window of the app returned True even when another program had focus - the guard
    that was supposed to stop typing into the wrong window was a no-op.
    """

    foreground = foreground_window()
    if foreground is None:
        return False
    if window is not None and foreground.hwnd != window.hwnd:
        return False

    definition = app_definition(app)
    if definition is None:
        return normalize_app_name(app) in foreground.title.lower()

    return window_matches(foreground, definition)


# ---------------------------------------------------------------------------
# Activation
# ---------------------------------------------------------------------------


def _foreground_is(hwnd: int) -> bool:
    try:
        return int(_user32.GetForegroundWindow() or 0) == hwnd
    except Exception:
        return False


def _wait_for_foreground(hwnd: int, timeout_s: float, *, interval_s: float = 0.005) -> bool:
    """Poll until the window owns the foreground or the short budget expires."""

    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if _foreground_is(hwnd):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)


def _wait_for_state(check, timeout_s: float, *, interval_s: float = 0.01) -> bool:
    """Condition-based replacement for fixed settle sleeps."""

    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if check():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)


def activate(hwnd: int, *, attempts: int = 3, backoff_ms: int = 150) -> bool:
    """Restore + foreground a window, verifying the result after every attempt.

    The previous version attached the *foreground* thread to the target thread and
    called SetForegroundWindow once. From a background process (JARVIS is triggered
    by Telegram, so it never owns the foreground) Windows' foreground lock silently
    refuses that call. The current implementation attaches the calling thread to
    both threads, releases the foreground lock with a synthetic ALT tap when the
    plain call was refused, and confirms ``GetForegroundWindow() == hwnd``.
    """

    if not hwnd:
        return False

    last_error: str | None = None

    for attempt in range(1, max(1, attempts) + 1):
        attached: list[int] = []
        try:
            if _user32.IsIconic(wintypes.HWND(hwnd)):
                _user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)

            if _foreground_is(hwnd):
                return True

            foreground_hwnd = int(_user32.GetForegroundWindow() or 0)
            target_tid = _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
            foreground_tid = (
                _user32.GetWindowThreadProcessId(wintypes.HWND(foreground_hwnd), None)
                if foreground_hwnd
                else 0
            )
            current_tid = _current_thread_id()

            if current_tid:
                for tid in {foreground_tid, target_tid}:
                    if tid and tid != current_tid:
                        if _optional_user32("AttachThreadInput", current_tid, tid, True):
                            attached.append(tid)

            try:
                wait_s = 0.05 + (backoff_ms / 1000.0) * (attempt - 1)
                _force_foreground(hwnd, alt_tap=False)
                if _wait_for_foreground(hwnd, wait_s):
                    return True

                # Foreground lock workaround: a synthetic ALT tap tells Windows the
                # user just interacted with this process.
                _force_foreground(hwnd, alt_tap=True)
                if _wait_for_foreground(hwnd, wait_s):
                    return True

                # Last resort: a minimize/restore cycle can take the foreground.
                if not _user32.IsIconic(wintypes.HWND(hwnd)):
                    _optional_user32("ShowWindow", wintypes.HWND(hwnd), SW_MINIMIZE)
                    time.sleep(0.05)
                    _optional_user32("ShowWindow", wintypes.HWND(hwnd), SW_RESTORE)
                    _force_foreground(hwnd, alt_tap=True)
                    if _wait_for_foreground(hwnd, wait_s):
                        return True
            finally:
                for tid in attached:
                    _optional_user32("AttachThreadInput", current_tid, tid, False)

            last_error = "foreground not gained"
        except Exception as exc:
            last_error = str(exc)

    log.warning("activate_failed", hwnd=hwnd, attempts=attempts, error=last_error)
    return False


def focus(
    app: str,
    *,
    attempts: int | None = None,
    backoff_ms: int | None = None,
    windows: Iterable[WindowInfo] | None = None,
) -> WindowInfo | None:
    """Focus an existing window for ``app``. Returns the confirmed window or None."""

    from jarvis.config.settings import get_settings

    settings = get_settings()
    attempts = attempts if attempts is not None else settings.focus_attempts
    backoff_ms = backoff_ms if backoff_ms is not None else settings.focus_backoff_ms

    candidates = find_windows(app, windows=windows)
    if not candidates:
        return None

    # Prefer the window that already has focus, so repeated focus calls are stable
    # instead of swapping between two Chrome windows on every request.
    foreground = foreground_window()
    if foreground is not None:
        for candidate in candidates:
            if candidate.hwnd == foreground.hwnd:
                return candidate

    for candidate in candidates:
        if activate(candidate.hwnd, attempts=attempts, backoff_ms=backoff_ms):
            if is_foreground(app, window=candidate):
                return candidate
    return None


def wait_for_window(
    app: str,
    *,
    timeout_s: float,
    interval_s: float = 0.25,
    windows: Iterable[WindowInfo] | None = None,
) -> WindowInfo | None:
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        found = find_windows(app, windows=windows)
        if found:
            return found[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval_s)


def require_focus(app: str) -> WindowInfo:
    """Focus ``app`` or raise a retryable error. Used as a precondition before typing."""

    window = focus(app)
    if window is None:
        raise RetryableToolError(
            f"could not focus {app}: no window found or focus was refused",
            app=app,
        )
    return window


def window_from_hwnd(hwnd: int) -> WindowInfo | None:
    """Read one window by handle; None when the handle is not a window."""

    if not hwnd:
        return None
    exists = _optional_user32("IsWindow", wintypes.HWND(hwnd))
    if exists is not None and not exists:
        return None
    info = _window_info(int(hwnd))
    if not info.title and not info.pid:
        return None
    return info


def _window_still_open(hwnd: int) -> bool:
    is_window = _optional_user32("IsWindow", wintypes.HWND(hwnd))
    if is_window is not None and not is_window:
        return False
    try:
        return bool(_user32.IsWindowVisible(wintypes.HWND(hwnd)))
    except Exception:
        return bool(is_window)


def close_window(hwnd: int, *, wait_s: float = 3.0, interval_s: float = 0.1) -> bool:
    """Ask a window to close with WM_CLOSE and wait until it is really gone.

    Graceful by design: nothing is force-terminated. Returns True only when the
    window is no longer open after the wait.
    """

    if not hwnd:
        return False
    posted = _optional_user32("PostMessageW", wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
    if posted is None:
        _optional_user32("PostMessageA", wintypes.HWND(hwnd), WM_CLOSE, 0, 0)

    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        if not _window_still_open(hwnd):
            return True
        if time.monotonic() >= deadline:
            return not _window_still_open(hwnd)
        time.sleep(interval_s)


def minimize_window(hwnd: int, *, settle_s: float = 0.15) -> bool:
    """Minimize a window and poll IsIconic up to ``settle_s`` (usually instant)."""

    if not hwnd:
        return False
    _optional_user32("ShowWindow", wintypes.HWND(hwnd), SW_MINIMIZE)
    return _wait_for_state(
        lambda: bool(_optional_user32("IsIconic", wintypes.HWND(hwnd))), settle_s
    )


def maximize_window(hwnd: int, *, settle_s: float = 0.15) -> bool:
    """Maximize a window and poll IsZoomed up to ``settle_s`` (usually instant)."""

    if not hwnd:
        return False
    _optional_user32("ShowWindow", wintypes.HWND(hwnd), SW_MAXIMIZE)
    return _wait_for_state(
        lambda: bool(_optional_user32("IsZoomed", wintypes.HWND(hwnd))), settle_s
    )


def restore_window(hwnd: int, *, settle_s: float = 0.15) -> bool:
    """Restore a minimized or maximized window and confirm it is not iconic."""

    if not hwnd:
        return False
    _optional_user32("ShowWindow", wintypes.HWND(hwnd), SW_RESTORE)
    deadline = time.monotonic() + max(0.0, settle_s)
    while True:
        iconic = _optional_user32("IsIconic", wintypes.HWND(hwnd))
        if iconic is None:
            return False
        if not bool(iconic):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def screen_size() -> tuple[int, int]:
    try:
        width = int(_user32.GetSystemMetrics(0))
        height = int(_user32.GetSystemMetrics(1))
        return width, height
    except Exception:  # pragma: no cover
        return (0, 0)
