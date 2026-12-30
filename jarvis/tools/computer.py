"""Computer control implementations.

Behaviour is preserved from the working version (open/focus applications, exact text
typing, Chrome new tab, mouse, keyboard, screenshot, process listing); what changed is
that each of them now (a) establishes and verifies its preconditions, (b) reports
``verified`` honestly, and (c) never claims a success it cannot support.

Typing notes:

* The text is treated as data. It is never stripped, collapsed, translated,
  re-punctuated or case-folded. The only transformation is decoding literal
  ``\\uXXXX`` escapes, and that is applied **only** to text that came from the model -
  never to the exact-text path, where the user's characters are already literal.
* Unicode is delivered with ``SendInput`` (KEYEVENTF_UNICODE) including proper
  surrogate-pair handling for characters outside the BMP, so emoji and Persian work
  without touching the clipboard. Long text falls back to a clipboard paste and the
  user's previous clipboard content is restored afterwards.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
import uuid
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any

import ctypes

import psutil

from jarvis.config.settings import get_settings
from jarvis.core import verifier as verify
from jarvis.core import windows as win
from jarvis.core.context import ToolContext
from jarvis.core.errors import ToolExecutionError
from jarvis.core.logger import get_logger
from jarvis.core.result import ToolResult
from jarvis.tools import discovery

log = get_logger()

_TERMINAL_EXES = {
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "wt.exe",
    "conhost.exe",
    "windowsterminal.exe",
    "bash.exe",
    "wsl.exe",
}


# ---------------------------------------------------------------------------
# GUI driver
# ---------------------------------------------------------------------------

_pyautogui: Any = None


def gui() -> Any:
    """Lazily import and configure PyAutoGUI (DPI awareness is set by main)."""

    global _pyautogui
    if _pyautogui is None:
        import pyautogui

        settings = get_settings()
        pyautogui.FAILSAFE = settings.pyautogui_failsafe
        pyautogui.PAUSE = settings.pyautogui_pause
        _pyautogui = pyautogui
    return _pyautogui


def _gui_call(description: str, function, *args, **kwargs):
    """Run a PyAutoGUI call, converting driver failures into useful errors."""

    try:
        return function(*args, **kwargs)
    except Exception as exc:
        name = exc.__class__.__name__
        if "FailSafe" in name:
            raise ToolExecutionError(
                "PyAutoGUI failsafe triggered (the mouse was moved to a screen corner). "
                "The action was aborted."
            ) from exc
        raise ToolExecutionError(f"{description} failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Text preparation (exactness first)
# ---------------------------------------------------------------------------

_LITERAL_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})")


def decode_literal_unicode_escapes(text: str) -> tuple[str, bool]:
    """Decode a string that consists of ``\\uXXXX`` escapes into real characters.

    Applied only when the whole string is escapes and it contains no real non-ASCII
    characters, so text that mixes literal backslash sequences with real text is left
    untouched.
    """

    if not text or "\\u" not in text and "\\U" not in text:
        return text, False

    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        return text, False

    if not re.fullmatch(r"(?:\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{8})+", text):
        return text, False

    def replace(match: re.Match[str]) -> str:
        code = match.group(1) or match.group(2)
        try:
            return chr(int(code, 16))
        except (ValueError, OverflowError):
            return match.group(0)

    decoded = _LITERAL_ESCAPE_RE.sub(replace, text)
    return decoded, decoded != text


def prepare_text(text: str, context: ToolContext | None) -> tuple[str, dict[str, Any]]:
    """Return the text to deliver plus audit metadata. Never alters user-typed text."""

    source = context.source if context else "llm"
    decoded, changed = (text, False)

    if source == "llm":
        decoded, changed = decode_literal_unicode_escapes(text)

    if changed:
        log.warning(
            "typed_text_escapes_decoded",
            request_id=context.request_id if context else None,
            received_length=len(text),
            decoded_length=len(decoded),
        )

    metadata = {
        "char_count": len(decoded),
        "code_points": len(decoded),
        "escapes_decoded": changed,
        "source": source,
        "sha256": hashlib.sha256(decoded.encode("utf-8", "surrogatepass")).hexdigest()[:16],
    }
    return decoded, metadata


# ---------------------------------------------------------------------------
# Unicode keyboard injection
# ---------------------------------------------------------------------------

INPUT_KEYBOARD = 1
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_KEYUP = 0x0002

_ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUTUNION)]


# Windows requires cbSize to equal the real size of the INPUT union (40 bytes on
# 64-bit). The previous implementation declared INPUT without the union, producing a
# smaller structure that SendInput rejects on many systems. Verified at import.
_EXPECTED_INPUT_SIZE = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28

if ctypes.sizeof(_INPUT) != _EXPECTED_INPUT_SIZE:  # pragma: no cover
    log.error(
        "input_struct_size_mismatch",
        actual=ctypes.sizeof(_INPUT),
        expected=_EXPECTED_INPUT_SIZE,
    )


def _utf16_units(text: str) -> list[int]:
    """UTF-16 code units, so astral characters (emoji) become a surrogate pair."""

    units: list[int] = []
    for char in text:
        encoded = char.encode("utf-16-le", "surrogatepass")
        for index in range(0, len(encoded), 2):
            units.append(int.from_bytes(encoded[index:index + 2], "little"))
    return units


def send_unicode_text(text: str, *, per_char_delay_s: float = 0.002) -> int:
    """Type text through SendInput. Returns the number of UTF-16 units accepted."""

    user32 = ctypes.windll.user32
    units = _utf16_units(text)
    if not units:
        return 0

    sent_total = 0
    chunk_units = 32

    for start in range(0, len(units), chunk_units):
        chunk = units[start:start + chunk_units]
        array = (_INPUT * (len(chunk) * 2))()

        for index, unit in enumerate(chunk):
            down = _INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUTUNION(
                    ki=_KEYBDINPUT(0, unit, KEYEVENTF_UNICODE, 0, 0)
                ),
            )
            up = _INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUTUNION(
                    ki=_KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)
                ),
            )
            array[index * 2] = down
            array[index * 2 + 1] = up

        accepted = user32.SendInput(
            len(chunk) * 2, ctypes.byref(array), ctypes.sizeof(_INPUT)
        )
        if accepted != len(chunk) * 2:
            raise ToolExecutionError(
                f"SendInput accepted {accepted} of {len(chunk) * 2} keyboard events "
                "(the target window may be running with higher privileges)"
            )
        sent_total += len(chunk)
        time.sleep(per_char_delay_s)

    return sent_total


# ---------------------------------------------------------------------------
# Clipboard typing (long text) with clipboard preservation
# ---------------------------------------------------------------------------


def _type_via_clipboard(text: str) -> dict[str, Any]:
    import pyperclip

    settings = get_settings()
    previous: str | None = None
    previous_available = True

    try:
        previous = pyperclip.paste()
    except Exception:
        previous_available = False

    try:
        pyperclip.copy(text)
        if pyperclip.paste() != text:
            raise ToolExecutionError("the clipboard did not accept the text to type")

        time.sleep(0.05)
        _gui_call("paste", gui().hotkey, "ctrl", "v")
        time.sleep(settings.press_enter_after_paste_s)
    finally:
        # Restore the user's clipboard: the previous version left JARVIS's text there.
        try:
            if previous_available and previous is not None:
                pyperclip.copy(previous)
            elif not previous_available:
                pyperclip.copy("")
        except Exception as exc:  # pragma: no cover
            log.warning("clipboard_restore_failed", error=str(exc))

    return {"method": "clipboard", "units": len(text), "clipboard_restored": previous_available}


def _deliver_text(text: str, context: ToolContext | None) -> dict[str, Any]:
    settings = get_settings()
    method = settings.typing_method
    if method == "auto":
        method = "sendinput" if len(text) <= settings.sendinput_max_chars else "clipboard"

    if method == "sendinput":
        try:
            accepted = send_unicode_text(text)
            return {"method": "sendinput", "units": accepted, "clipboard_untouched": True}
        except ToolExecutionError as exc:
            if settings.typing_method == "sendinput":
                raise
            log.warning(
                "sendinput_failed_falling_back_to_clipboard",
                request_id=context.request_id if context else None,
                error=str(exc),
            )
            return _type_via_clipboard(text)

    return _type_via_clipboard(text)


# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------


def _launch(path: str) -> int | None:
    """Start an application. Returns its pid when one is available."""

    suffix = Path(path).suffix.lower()

    if suffix in {".lnk", ".url"}:
        try:
            os.startfile(path)  # noqa: S606 - Start Menu shortcut, resolved by Windows
            return None
        except OSError as exc:
            raise ToolExecutionError(f"could not launch shortcut {path!r}: {exc}") from exc

    try:
        process = subprocess.Popen([path], shell=False)
        return process.pid
    except OSError as exc:
        raise ToolExecutionError(f"could not launch {path!r}: {exc}") from exc


def _process_alive(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def _running_evidence(app: str, path: str, pid: int | None) -> verify.Verification:
    if pid is not None and _process_alive(pid):
        return verify.confirmed("launched process is alive", pid=pid, path=path)

    exe_names = discovery.preferred_exe_names(app)
    if not exe_names:
        exe_names = frozenset({Path(path).name.lower()})

    return verify.verify_process_running(exe_names)


def open_app(
    app: str,
    force_new: bool = False,
    *,
    context: ToolContext | None = None,
) -> ToolResult:
    """Open or focus an application, verifying that it really happened."""

    action = "open_app"
    settings = get_settings()

    if not app or not str(app).strip():
        return ToolResult.fail(action, "نام برنامه مشخص نشده است.", error_code="invalid_arguments")

    if force_new and context is not None and not context.allows_new_window:
        # The model asked for a new window although the user never did. This guard
        # existed in an earlier version of the project and was lost; restored here.
        log.warning(
            "force_new_clamped",
            request_id=context.request_id,
            tool=action,
            app=app,
            reason="user_request_did_not_ask_for_a_new_window",
        )
        force_new = False

    display = win.resolve_app_key(app) or str(app).strip()

    try:
        existing = win.find_windows(app)
    except Exception as exc:  # pragma: no cover
        log.error("window_lookup_failed", app=app, error=str(exc))
        existing = []

    if existing and not force_new:
        # Reuse the window list we already enumerated instead of listing again.
        window = win.focus(app, windows=existing)
        if window is not None:
            return ToolResult.ok(
                action,
                f"«{display}» از قبل باز بود و فعال شد.",
                data={"app": display, "reused": True, "window": window.describe()},
                verified=True,
            )
        return ToolResult.fail(
            action,
            f"پنجرهٔ «{display}» پیدا شد اما فعال کردن آن ممکن نشد؛ عملیات متوقف شد.",
            error_code="focus_failed",
            data={"app": display, "window": existing[0].describe()},
        )

    try:
        path = discovery.resolve_application(app)
    except Exception as exc:  # pragma: no cover
        raise ToolExecutionError(f"application discovery failed: {exc}") from exc

    if not path:
        return ToolResult.fail(
            action,
            f"برنامهٔ «{app}» روی این سیستم پیدا نشد.",
            error_code="app_not_found",
            data={"app": app, "known_apps": discovery.known_app_keys()},
        )

    pid = _launch(path)

    window = win.wait_for_window(app, timeout_s=settings.app_launch_timeout_s)

    if window is not None:
        focused = win.focus(app)
        target = focused or window
        return ToolResult.ok(
            action,
            f"«{display}» با موفقیت باز شد.",
            data={
                "app": display,
                "path": path,
                "pid": pid,
                "window": target.describe(),
                "focused": focused is not None,
            },
            verified=True,
        )

    evidence = _running_evidence(display, path, pid)
    if evidence.ok:
        return ToolResult.ok(
            action,
            f"«{display}» اجرا شد اما پنجرهٔ آن شناسایی نشد.",
            data={
                "app": display,
                "path": path,
                "pid": pid,
                "window_found": False,
                "verification": evidence.as_dict(),
            },
            verified=True,
        )

    return ToolResult.fail(
        action,
        f"«{display}» اجرا شد ولی هیچ پنجره‌ای باز نشد (فرآیند هم در حال اجرا نیست).",
        error_code="window_not_found",
        data={
            "app": display,
            "path": path,
            "pid": pid,
            "window_found": False,
            "verification": evidence.as_dict(),
        },
    )


def _is_self_window(window: win.WindowInfo) -> bool:
    """True when the target window belongs to the JARVIS process itself."""

    return bool(window.pid) and window.pid == os.getpid()


# ---------------------------------------------------------------------------
# Typing
# ---------------------------------------------------------------------------


def type_text(
    text: str,
    app: str | None = None,
    *,
    context: ToolContext | None = None,
    press_enter: bool = False,
    action: str = "type_text",
) -> ToolResult:
    """Type exact text into a verified target window."""

    settings = get_settings()

    if app:
        key = win.resolve_app_key(app)
        if key is None and not win.find_windows(app):
            return ToolResult.fail(
                action,
                f"«{app}» پیدا نشد یا پنجره‌ای ندارد؛ متن تایپ نشد.",
                error_code="app_not_found",
                data={"app": app},
            )
        window = win.focus(app)
        if window is None:
            return ToolResult.fail(
                action,
                f"«{app}» فعال نشد؛ متن تایپ نشد.",
                error_code="focus_failed",
                data={"app": app},
            )
    else:
        window = win.foreground_window()
        if window is None:
            return ToolResult.fail(
                action,
                "هیچ پنجرهٔ فعالی برای تایپ کردن وجود ندارد؛ متن تایپ نشد.",
                error_code="no_foreground_window",
            )

    if (window.exe or "").lower() in _TERMINAL_EXES:
        log.warning(
            "typing_into_terminal",
            request_id=context.request_id if context else None,
            window=window.describe(),
        )

    if settings.block_self_typing and _is_self_window(window):
        return ToolResult.fail(
            action,
            "هدف، خودِ محیط اجرای JARVIS است؛ به دلایل ایمنی تایپ نشد.",
            error_code="self_typing_blocked",
            data={"window": window.describe()},
        )

    prepared, metadata = prepare_text(text, context)
    delivery = _deliver_text(prepared, context)

    if press_enter:
        _gui_call("enter", gui().press, "enter")
        time.sleep(settings.press_enter_after_paste_s)

    verification = verify.unverifiable(
        "the target application does not expose a readable text buffer"
    )

    data: dict[str, Any] = {
        "target_window": window.describe(),
        "delivery": delivery,
        "press_enter": press_enter,
        **{key: value for key, value in metadata.items() if key != "sha256"},
        "text_sha256": metadata["sha256"],
        "verification": verification.as_dict(),
    }

    message = (
        f"متن ({metadata['char_count']} کاراکتر) در «{window.title}» تایپ شد"
        + (" و Enter زده شد." if press_enter else ".")
    )

    # verified=False on purpose: the keystrokes were delivered, but their arrival
    # cannot be read back. Nothing downstream may claim confirmation.
    return ToolResult.ok(action, message, data=data, verified=False)


def open_app_and_type(
    app: str,
    text: str,
    force_new: bool = False,
    *,
    context: ToolContext | None = None,
) -> ToolResult:
    action = "open_app_and_type"

    opened = open_app(app, force_new=force_new, context=context)
    if not opened.success:
        opened.action = action
        return opened

    typed = type_text(text, app=app, context=context, action=action)
    if not typed.success:
        return typed

    data = dict(typed.data or {})
    data["open"] = opened.data
    return ToolResult.ok(action, typed.message, data=data, verified=typed.verified)


# ---------------------------------------------------------------------------
# Browser: Chrome new tab
# ---------------------------------------------------------------------------


def chrome_new_tab_type(
    text: str,
    press_enter: bool = True,
    *,
    context: ToolContext | None = None,
) -> ToolResult:
    """Focus/open Chrome, open a new tab, type the text and optionally press Enter."""

    action = "chrome_new_tab_type"
    settings = get_settings()

    window = win.focus("chrome")

    if window is None:
        opened = open_app("chrome", context=context)
        if not opened.success:
            opened.action = action
            opened.message = "کروم باز نشد؛ " + opened.message
            return opened

        window = win.wait_for_window("chrome", timeout_s=settings.app_launch_timeout_s)
        if window is None:
            return ToolResult.fail(
                action,
                "کروم اجرا شد اما پنجرهٔ آن آماده نشد؛ متن تایپ نشد.",
                error_code="chrome_not_ready",
                data=opened.data,
            )
        window = win.focus("chrome") or window

    if not win.is_foreground("chrome", window=window):
        window = win.focus("chrome") or window
        if not win.is_foreground("chrome", window=window):
            return ToolResult.fail(
                action,
                "کروم به پنجرهٔ فعال تبدیل نشد؛ برای جلوگیری از تایپ در پنجرهٔ اشتباه "
                "عملیات متوقف شد.",
                error_code="not_foreground",
                data={"window": window.describe()},
            )

    previous_title = window.title
    _gui_call("new tab", gui().hotkey, "ctrl", "t")
    # Condition-based wait for the new tab (replaces a fixed 0.4s sleep): poll the
    # foreground window title briefly and continue as soon as the tab appears.
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            current = win.foreground_window()
        except Exception:
            current = None
        if current is not None:
            title = (current.title or "").lower()
            if title != previous_title.lower() or "new tab" in title or "تب جدید" in title or "تب تازه" in title:
                break
        time.sleep(0.03)

    typed = type_text(
        text,
        app="chrome",
        context=context,
        press_enter=press_enter,
        action=action,
    )
    if not typed.success:
        return typed

    data = dict(typed.data or {})
    data.update({"new_tab": True, "pressed_enter": press_enter, "browser": "chrome"})

    message = "تب جدید کروم باز شد و " + typed.message
    return ToolResult.ok(action, message, data=data, verified=False)


# ---------------------------------------------------------------------------
# Mouse and keyboard
# ---------------------------------------------------------------------------


def get_mouse_position() -> ToolResult:
    position = _gui_call("read mouse position", gui().position)
    size = gui().size()
    return ToolResult.ok(
        "get_mouse_position",
        f"موقعیت موس: ({position.x}, {position.y})",
        data={"x": position.x, "y": position.y, "screen": [size.width, size.height]},
        verified=True,
    )


def move_mouse(x: int, y: int) -> ToolResult:
    _gui_call("move mouse", gui().moveTo, x, y, duration=0.2)
    actual = _gui_call("read mouse position", gui().position)
    tolerance = 2
    ok = abs(actual.x - x) <= tolerance and abs(actual.y - y) <= tolerance

    if not ok:
        return ToolResult.fail(
            "move_mouse",
            f"موس به ({x}, {y}) نرسید؛ موقعیت واقعی ({actual.x}, {actual.y}).",
            error_code="position_mismatch",
            data={"requested": [x, y], "actual": [actual.x, actual.y]},
        )

    return ToolResult.ok(
        "move_mouse",
        f"موس به ({actual.x}, {actual.y}) منتقل شد.",
        data={"requested": [x, y], "actual": [actual.x, actual.y]},
        verified=True,
    )


def click_mouse(
    x: int | None = None,
    y: int | None = None,
    button: str = "left",
    clicks: int = 1,
) -> ToolResult:
    action = "click_mouse"

    if x is not None and y is not None:
        _gui_call("move mouse", gui().moveTo, x, y, duration=0.15)

    _gui_call(
        "click",
        gui().click,
        button=button,
        clicks=clicks,
        interval=0.08,
    )

    position = gui().position()
    verification = verify.unverifiable("a click cannot be observed from outside the target app")
    return ToolResult.ok(
        action,
        f"{clicks} کلیک {button} در ({position.x}, {position.y}) انجام شد.",
        data={
            "button": button,
            "clicks": clicks,
            "position": [position.x, position.y],
            "verification": verification.as_dict(),
        },
        verified=False,
    )


def press_key(key: str) -> ToolResult:
    _gui_call("press key", gui().press, key)
    verification = verify.unverifiable("a key press cannot be observed from outside the target app")
    return ToolResult.ok(
        "press_key",
        f"کلید «{key}» زده شد.",
        data={"key": key, "verification": verification.as_dict()},
        verified=False,
    )


def hotkey(keys: list[str]) -> ToolResult:
    _gui_call("hotkey", gui().hotkey, *keys)
    verification = verify.unverifiable("a hotkey cannot be observed from outside the target app")
    return ToolResult.ok(
        "hotkey",
        "کلیدهای " + " + ".join(keys) + " زده شد.",
        data={"keys": keys, "verification": verification.as_dict()},
        verified=False,
    )


# ---------------------------------------------------------------------------
# Screenshot
# ---------------------------------------------------------------------------


def _screenshot_target() -> Path:
    settings = get_settings()
    directory = Path(settings.screenshot_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return directory / f"shot-{stamp}-{uuid.uuid4().hex[:8]}.png"


def _prune_screenshots(keep: int) -> None:
    if keep <= 0:
        return
    directory = Path(get_settings().screenshot_dir)
    try:
        files = sorted(
            (item for item in directory.glob("shot-*.png") if item.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except Exception:
        return

    for stale in files[keep:]:
        try:
            stale.unlink()
        except OSError:
            continue


def take_screenshot() -> ToolResult:
    action = "take_screenshot"
    settings = get_settings()
    target = _screenshot_target()

    image = _gui_call("screenshot", gui().screenshot)
    try:
        image.save(target)
    except Exception as exc:
        raise ToolExecutionError(f"could not save the screenshot: {exc}") from exc

    expected = win.screen_size()
    verification = verify.verify_file(
        target,
        min_bytes=1000,
        max_age_s=30.0,
        check_dimensions=expected if expected != (0, 0) else None,
    )

    _prune_screenshots(max(settings.screenshot_retention, 1))

    data = {
        "path": str(target),
        "filename": target.name,
        "size_bytes": target.stat().st_size if target.exists() else 0,
        "screen": list(expected),
        "verification": verification.as_dict(),
    }

    if not verification.ok:
        return ToolResult.fail(
            action,
            f"اسکرین‌شات گرفته شد اما تأیید نشد: {verification.detail}",
            error_code="verification_failed",
            data=data,
        )

    return ToolResult.ok(
        action,
        f"اسکرین‌شات ذخیره شد: {target.name}",
        data=data,
        verified=True,
    )


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


def get_processes(limit: int = 25, name_filter: str | None = None) -> ToolResult:
    """Summarised process list.

    The previous version returned up to 100 raw entries into the model context on
    every call (~2k tokens), which pushed the system prompt out of the model window.
    The full list is still available, but the default answer is compact.
    """

    action = "get_processes"
    needle = (name_filter or "").strip().lower()

    counts: dict[str, dict[str, Any]] = {}
    total = 0

    for process in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = process.info
            name = info.get("name") or "?"
            total += 1
            if needle and needle not in name.lower():
                continue
            entry = counts.setdefault(name, {"name": name, "count": 0, "pids": [], "rss_mb": 0.0})
            entry["count"] += 1
            if len(entry["pids"]) < 5:
                entry["pids"].append(info.get("pid"))
            memory = info.get("memory_info")
            if memory is not None:
                entry["rss_mb"] = round(entry["rss_mb"] + memory.rss / (1024 * 1024), 1)
        except Exception:
            continue

    items = sorted(counts.values(), key=lambda item: (-item["count"], item["name"].lower()))
    returned = items[: max(1, limit)]

    for entry in returned:
        entry["rss_mb"] = round(float(entry["rss_mb"]), 1)

    summary = ", ".join(
        f"{entry['name']}x{entry['count']}" for entry in returned[:8]
    )

    return ToolResult.ok(
        action,
        f"{total} فرآیند در حال اجرا؛ {len(returned)} مورد نمایش داده شد"
        + (f" ({name_filter})" if name_filter else "")
        + (f" - {summary}" if summary else ""),
        data={
            "total": total,
            "returned": len(returned),
            "filtered": bool(needle),
            "items": returned,
        },
        verified=True,
    )
