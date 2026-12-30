"""Advanced Windows application management tools.

Separation of concerns:

* **Closing a window** and **terminating processes** are different operations.
  ``close_app_window``/``close_app`` send WM_CLOSE and verify the window is gone.
  If the application ignores WM_CLOSE, the failure is reported; JARVIS never
  force-kills as a fallback. ``force_kill_app`` is a separate HIGH-risk tool that
  requires explicit confirmation.
* **Ambiguity is never guessed.** When an application owns more than one window and
  the request does not identify one, the tool returns ``ambiguous_target`` with the
  window list instead of closing something arbitrary.
* **System-critical processes are always refused.**
* **Process matching is exact** (executable name or known app definition), never a
  partial substring that could hit an unrelated process.
"""

from __future__ import annotations

from typing import Any

import psutil

from jarvis.config.settings import get_settings
from jarvis.core import windows as win
from jarvis.core.result import ToolResult

# Processes that must never be closed or terminated by JARVIS.
PROTECTED_EXES = frozenset(
    {
        "system",
        "registry",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "svchost.exe",
        "dwm.exe",
        "explorer.exe",
        "sihost.exe",
        "taskhostw.exe",
        "fontdrvhost.exe",
        "lsaiso.exe",
        "audiodg.exe",
        "memory compression",
        "system idle process",
    }
)


def is_protected_exe(exe: str | None) -> bool:
    return (exe or "").strip().lower() in PROTECTED_EXES


def _protected_result(action: str, window: win.WindowInfo) -> ToolResult:
    return ToolResult.fail(
        action,
        f"«{window.exe or window.title}» یک فرآیند حیاتی سیستم است و بسته نمی‌شود.",
        error_code="protected_process",
        data={"window": window.describe()},
    )


# ---------------------------------------------------------------------------
# Listing / discovery
# ---------------------------------------------------------------------------


def list_applications() -> ToolResult:
    """List running applications that own a visible top-level window."""

    action = "list_applications"
    windows = win.list_windows()
    grouped: dict[str, list[dict[str, Any]]] = {}

    for window in windows:
        label = (window.exe or window.title or "unknown").lower()
        grouped.setdefault(label, []).append(window.describe())

    items = [
        {
            "name": exe,
            "window_count": len(entries),
            "windows": entries[:10],
        }
        for exe, entries in sorted(grouped.items())
    ]

    names = ", ".join(item["name"] for item in items[:10])
    return ToolResult.ok(
        action,
        f"{len(items)} برنامه با پنجرهٔ باز پیدا شد" + (f": {names}" if names else ""),
        data={"count": len(items), "applications": items[:50]},
        verified=True,
    )


def find_application(app: str) -> ToolResult:
    """Find the open windows that belong to an application."""

    action = "find_application"
    windows = win.find_windows(app)
    if not windows:
        return ToolResult.fail(
            action,
            f"برنامهٔ «{app}» باز نیست یا پنجره‌ای ندارد.",
            error_code="app_not_found",
            data={"app": app},
        )
    return ToolResult.ok(
        action,
        f"«{app}» باز است ({len(windows)} پنجره).",
        data={
            "app": app,
            "window": windows[0].describe(),
            "windows": [item.describe() for item in windows],
        },
        verified=True,
    )


# ---------------------------------------------------------------------------
# Focus / switch
# ---------------------------------------------------------------------------


def switch_to_app(app: str) -> ToolResult:
    """Switch to (focus) an already open application."""

    action = "switch_to_app"
    windows = win.find_windows(app)
    if not windows:
        return ToolResult.fail(
            action,
            f"برنامهٔ «{app}» باز نیست؛ نمی‌توان به آن سوییچ کرد.",
            error_code="app_not_found",
            data={"app": app},
        )

    window = win.focus(app, windows=windows)
    if window is None or not win.is_foreground(app, window=window):
        return ToolResult.fail(
            action,
            f"سوییچ به «{app}» ممکن نشد؛ پنجره فعال نشد.",
            error_code="focus_failed",
            data={"app": app, "windows": [item.describe() for item in windows]},
        )

    return ToolResult.ok(
        action,
        f"به «{app}» سوییچ شد.",
        data={"app": app, "window": window.describe()},
        verified=True,
    )


# ---------------------------------------------------------------------------
# Minimize / maximize / restore
# ---------------------------------------------------------------------------


def _resolve_app_window(action: str, app: str) -> tuple[win.WindowInfo | None, ToolResult | None]:
    windows = win.find_windows(app)
    if not windows:
        return None, ToolResult.fail(
            action,
            f"برنامهٔ «{app}» باز نیست یا پنجره‌ای ندارد.",
            error_code="app_not_found",
            data={"app": app},
        )

    if len(windows) > 1:
        foreground = win.foreground_window()
        if foreground is not None:
            for item in windows:
                if item.hwnd == foreground.hwnd:
                    return item, None
        return None, ToolResult.fail(
            action,
            f"«{app}» بیش از یک پنجره دارد؛ مشخص کنید کدام پنجره مد نظر است.",
            error_code="ambiguous_target",
            data={"app": app, "windows": [item.describe() for item in windows]},
        )

    return windows[0], None


def minimize_app(app: str) -> ToolResult:
    action = "minimize_app"
    window, error = _resolve_app_window(action, app)
    if error is not None or window is None:
        return error or ToolResult.fail(action, "پنجره پیدا نشد.", error_code="app_not_found")
    if not win.minimize_window(window.hwnd):
        return ToolResult.fail(
            action,
            f"کوچک کردن «{app}» تأیید نشد.",
            error_code="minimize_failed",
            data={"window": window.describe()},
        )
    return ToolResult.ok(
        action,
        f"«{app}» کوچک شد.",
        data={"app": app, "window": window.describe()},
        verified=True,
    )


def maximize_app(app: str) -> ToolResult:
    action = "maximize_app"
    window, error = _resolve_app_window(action, app)
    if error is not None or window is None:
        return error or ToolResult.fail(action, "پنجره پیدا نشد.", error_code="app_not_found")
    if not win.maximize_window(window.hwnd):
        return ToolResult.fail(
            action,
            f"بزرگ کردن «{app}» تأیید نشد.",
            error_code="maximize_failed",
            data={"window": window.describe()},
        )
    return ToolResult.ok(
        action,
        f"«{app}» بزرگ شد.",
        data={"app": app, "window": window.describe()},
        verified=True,
    )


def restore_app(app: str) -> ToolResult:
    action = "restore_app"
    window, error = _resolve_app_window(action, app)
    if error is not None or window is None:
        return error or ToolResult.fail(action, "پنجره پیدا نشد.", error_code="app_not_found")
    if not win.restore_window(window.hwnd):
        return ToolResult.fail(
            action,
            f"بازگرداندن «{app}» تأیید نشد.",
            error_code="restore_failed",
            data={"window": window.describe()},
        )
    return ToolResult.ok(
        action,
        f"«{app}» به حالت عادی برگشت.",
        data={"app": app, "window": window.describe()},
        verified=True,
    )


# ---------------------------------------------------------------------------
# Graceful close
# ---------------------------------------------------------------------------


def _close_single_window(action: str, window: win.WindowInfo, *, timeout_s: float) -> ToolResult:
    if is_protected_exe(window.exe):
        return _protected_result(action, window)

    if window.pid and window.pid == _os_pid():
        return ToolResult.fail(
            action,
            "این پنجره متعلق به خود JARVIS است و بسته نمی‌شود.",
            error_code="protected_process",
            data={"window": window.describe()},
        )

    closed = win.close_window(window.hwnd, wait_s=timeout_s)
    if not closed:
        return ToolResult.fail(
            action,
            f"پنجرهٔ «{window.title}» به درخواست بستن پاسخ نداد. "
            "برای بستن اجباری از force_kill_app استفاده کنید (نیاز به تأیید دارد).",
            error_code="close_failed",
            data={"window": window.describe()},
        )

    return ToolResult.ok(
        action,
        f"پنجرهٔ «{window.title}» بسته شد.",
        data={"window": window.describe(), "closed": True},
        verified=True,
    )


def _os_pid() -> int:
    import os

    return os.getpid()


def close_app_window(
    app: str | None = None,
    hwnd: int | None = None,
    title: str | None = None,
) -> ToolResult:
    """Gracefully close one window (the foreground window when no target is given)."""

    action = "close_app_window"
    timeout_s = min(5.0, max(1.0, get_settings().browser_action_timeout_s / 3))

    if hwnd is not None:
        window = win.window_from_hwnd(int(hwnd))
        if window is None:
            return ToolResult.fail(
                action,
                f"پنجره‌ای با شناسهٔ {hwnd} پیدا نشد.",
                error_code="window_not_found",
                data={"hwnd": hwnd},
            )
        return _close_single_window(action, window, timeout_s=timeout_s)

    candidates: list[win.WindowInfo]
    if app:
        candidates = win.find_windows(app)
    elif title:
        needle = title.strip().lower()
        candidates = [item for item in win.list_windows() if needle in item.title.lower()]
    else:
        foreground = win.foreground_window()
        candidates = [foreground] if foreground is not None else []

    if title and app:
        needle = title.strip().lower()
        candidates = [item for item in candidates if needle in item.title.lower()]

    if not candidates:
        return ToolResult.fail(
            action,
            "پنجرهٔ هدف پیدا نشد.",
            error_code="app_not_found",
            data={"app": app, "title": title},
        )

    if len(candidates) > 1:
        foreground = win.foreground_window()
        if foreground is not None:
            for item in candidates:
                if item.hwnd == foreground.hwnd:
                    return _close_single_window(action, item, timeout_s=timeout_s)
        return ToolResult.fail(
            action,
            "بیش از یک پنجره پیدا شد؛ مشخص کنید کدام پنجره بسته شود.",
            error_code="ambiguous_target",
            data={"windows": [item.describe() for item in candidates]},
        )

    return _close_single_window(action, candidates[0], timeout_s=timeout_s)


def close_app(app: str) -> ToolResult:
    """Gracefully close an application by sending WM_CLOSE to its window."""

    action = "close_app"
    timeout_s = min(5.0, max(1.0, get_settings().browser_action_timeout_s / 3))
    windows = win.find_windows(app)
    if not windows:
        return ToolResult.fail(
            action,
            f"برنامهٔ «{app}» باز نیست یا پنجره‌ای برای بستن ندارد.",
            error_code="app_not_found",
            data={"app": app},
        )

    if is_protected_exe(windows[0].exe):
        return _protected_result(action, windows[0])

    if len(windows) > 1:
        foreground = win.foreground_window()
        target: win.WindowInfo | None = None
        if foreground is not None:
            for item in windows:
                if item.hwnd == foreground.hwnd:
                    target = item
                    break
        if target is None:
            return ToolResult.fail(
                action,
                f"«{app}» {len(windows)} پنجره دارد؛ مشخص کنید کدام پنجره بسته شود.",
                error_code="ambiguous_target",
                data={"app": app, "windows": [item.describe() for item in windows]},
            )
    else:
        target = windows[0]

    result = _close_single_window(action, target, timeout_s=timeout_s)
    if result.success:
        result.message = f"برنامهٔ «{app}» بسته شد."
    return result


def close_multiple_apps(apps: list[str]) -> ToolResult:
    """Gracefully close several explicitly requested applications."""

    action = "close_multiple_apps"
    unique: list[str] = []
    for item in apps:
        name = str(item).strip()
        if name and name not in unique:
            unique.append(name)

    if not unique:
        return ToolResult.fail(
            action, "هیچ برنامه‌ای برای بستن مشخص نشده است.", error_code="invalid_arguments"
        )

    results: list[ToolResult] = []
    for name in unique:
        results.append(close_app(name))

    closed = [item for item in results if item.success]
    failed = [item for item in results if not item.success]

    data = {
        "results": [
            {
                "action": item.action,
                "success": item.success,
                "message": item.message,
                "error_code": item.error_code,
                "data": item.data,
            }
            for item in results
        ],
        "closed_count": len(closed),
        "failed_count": len(failed),
    }

    if failed:
        detail = "; ".join(
            f"{item.message} [{item.error_code}]" for item in failed
        )
        return ToolResult.fail(
            action,
            f"{len(closed)} برنامه بسته شد، {len(failed)} مورد ناموفق: {detail}",
            error_code="partial_failure" if closed else "close_failed",
            data=data,
        )

    return ToolResult.ok(
        action,
        f"{len(closed)} برنامه بسته شد: " + ", ".join(unique),
        data=data,
        verified=True,
    )


# ---------------------------------------------------------------------------
# Force kill (HIGH risk, explicit confirmation)
# ---------------------------------------------------------------------------


def _matching_processes(app: str) -> list[psutil.Process]:
    """Exact-name process matches for an application (never partial substring)."""

    definition = win.app_definition(app)
    if definition is not None:
        wanted = {name.lower() for name in definition.exe_names}
    else:
        name = str(app).strip().strip('"').lower()
        if name.endswith(".exe"):
            wanted = {name}
        else:
            wanted = {f"{name}.exe", name}

    matches: list[psutil.Process] = []
    for process in psutil.process_iter(["pid", "name"]):
        try:
            exe_name = (process.info.get("name") or "").lower()
            if exe_name in wanted:
                matches.append(process)
        except Exception:
            continue
    return matches


def force_kill_preview(args: dict[str, Any]) -> str:
    app = str(args.get("app") or "")
    try:
        processes = _matching_processes(app)
    except Exception:
        processes = []
    pids = [process.pid for process in processes]
    exe_names = sorted(
        {
            (process.info.get("name") or "").lower()
            for process in processes
            if getattr(process, "info", None)
        }
    )
    names = ", ".join(exe_names) or app
    if any(is_protected_exe(name) for name in exe_names):
        return f"Force-kill BLOCKED: «{names}» is a protected system process."
    if not processes:
        return f"Force-kill: no running process matches «{app}»; the action will fail safely."
    return (
        f"Force-kill (forcible termination):\nApplication: {names}\n"
        f"Process count: {len(processes)}\nPIDs: {', '.join(str(pid) for pid in pids[:20])}\n"
        "Unsaved work in this application will be lost."
    )


def force_kill_app(app: str) -> ToolResult:
    """Forcibly terminate every process of an application. HIGH risk."""

    action = "force_kill_app"
    if not str(app).strip():
        return ToolResult.fail(action, "نام برنامه مشخص نشده است.", error_code="invalid_arguments")

    processes = _matching_processes(app)
    if not processes:
        return ToolResult.fail(
            action,
            f"هیچ فرآیندی برای «{app}» پیدا نشد.",
            error_code="app_not_found",
            data={"app": app},
        )

    names = {(process.info.get("name") or "").strip().lower() for process in processes}
    if any(is_protected_exe(name) for name in names):
        return ToolResult.fail(
            action,
            f"«{app}» یک فرآیند حیاتی سیستم است و هرگز بسته نمی‌شود.",
            error_code="protected_process",
            data={"app": app, "processes": sorted(names)},
        )

    killed: list[int] = []
    errors: dict[int, str] = {}
    for process in processes:
        pid = process.pid
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            continue
        except Exception as exc:
            errors[pid] = str(exc)

    gone, alive = psutil.wait_procs(processes, timeout=3.0)
    for process in alive:
        try:
            process.kill()
        except Exception as exc:  # pragma: no cover - depends on OS state
            errors[process.pid] = str(exc)

    gone2, alive2 = psutil.wait_procs(alive, timeout=2.0)
    killed = sorted({process.pid for process in gone + gone2})
    still_alive = sorted(process.pid for process in alive2)

    data = {
        "app": app,
        "processes": sorted(names),
        "killed_pids": killed,
        "still_alive": still_alive,
        "errors": errors,
    }

    if still_alive:
        return ToolResult.fail(
            action,
            f"بستن اجباری «{app}» کامل نشد؛ این فرآیندها هنوز در حال اجرا هستند: "
            + ", ".join(str(pid) for pid in still_alive),
            error_code="kill_failed",
            data=data,
        )

    return ToolResult.ok(
        action,
        f"«{app}» به‌صورت اجباری بسته شد ({len(killed)} فرآیند).",
        data=data,
        verified=True,
    )
