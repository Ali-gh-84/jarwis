"""Windows application management tests (all Windows APIs mocked)."""

from __future__ import annotations

import pytest

from jarvis.core import windows as win
from jarvis.tools import apps


def window(title: str, exe: str = "chrome.exe", pid: int = 1000, hwnd: int = 100) -> win.WindowInfo:
    return win.WindowInfo(hwnd=hwnd, title=title, pid=pid, exe=exe)


@pytest.fixture
def desktop(monkeypatch):
    """Provide a controllable fake desktop."""

    state = {
        "windows": [],
        "foreground": None,
        "iconic": set(),
        "zoomed": set(),
        "protected_close": True,
        "foreground_after_focus": None,
    }

    monkeypatch.setattr(win, "list_windows", lambda: list(state["windows"]))
    monkeypatch.setattr(
        win,
        "find_windows",
        lambda app, **kwargs: [w for w in state["windows"] if w.exe and app.lower() in w.exe.lower()],
    )
    monkeypatch.setattr(win, "foreground_window", lambda: state["foreground"])

    def fake_focus(app, **kwargs):
        matches = [w for w in state["windows"] if w.exe and app.lower() in w.exe.lower()]
        if not matches:
            return None
        state["foreground"] = matches[0]
        return matches[0]

    monkeypatch.setattr(win, "focus", fake_focus)
    monkeypatch.setattr(
        win,
        "is_foreground",
        lambda app, *, window=None: state["foreground"] is not None
        and (window is None or state["foreground"].hwnd == window.hwnd)
        and app.lower() in (state["foreground"].exe or "").lower(),
    )
    monkeypatch.setattr(win, "window_from_hwnd", lambda hwnd: next(
        (w for w in state["windows"] if w.hwnd == hwnd), None))
    monkeypatch.setattr(win, "minimize_window", lambda hwnd, **k: state["iconic"].add(hwnd) or True)
    monkeypatch.setattr(win, "maximize_window", lambda hwnd, **k: state["zoomed"].add(hwnd) or True)
    monkeypatch.setattr(
        win, "restore_window", lambda hwnd, **k: (state["iconic"].discard(hwnd), True)[1]
    )

    def fake_close(hwnd, **kwargs):
        if hwnd in state.get("stubborn", set()):
            return False
        state["windows"] = [w for w in state["windows"] if w.hwnd != hwnd]
        return True

    monkeypatch.setattr(win, "close_window", fake_close)
    return state


# --- listing / discovery ---------------------------------------------------


def test_list_applications_groups_windows_by_executable(desktop):
    desktop["windows"] = [
        window("A - Google Chrome", "chrome.exe", hwnd=1),
        window("B - Google Chrome", "chrome.exe", hwnd=2),
        window("notes - Notepad", "notepad.exe", hwnd=3),
    ]
    result = apps.list_applications()
    assert result.success
    assert result.data["count"] == 2
    names = {item["name"]: item["window_count"] for item in result.data["applications"]}
    assert names == {"chrome.exe": 2, "notepad.exe": 1}
    assert result.verified is True


def test_find_application_reports_windows_or_not_found(desktop):
    desktop["windows"] = [window("notes - Notepad", "notepad.exe", hwnd=3)]
    assert apps.find_application("notepad").success
    missing = apps.find_application("chrome")
    assert missing.success is False
    assert missing.error_code == "app_not_found"


# --- focus / window state --------------------------------------------------


def test_switch_to_app_focuses_and_verifies(desktop):
    desktop["windows"] = [window("notes - Notepad", "notepad.exe", hwnd=3)]
    result = apps.switch_to_app("notepad")
    assert result.success
    assert result.verified is True
    assert desktop["foreground"].hwnd == 3


def test_switch_to_missing_application_fails(desktop):
    result = apps.switch_to_app("notepad")
    assert result.error_code == "app_not_found"


def test_minimize_maximize_restore(desktop):
    desktop["windows"] = [window("A - Google Chrome", "chrome.exe", hwnd=1)]
    assert apps.minimize_app("chrome").success
    assert 1 in desktop["iconic"]
    assert apps.maximize_app("chrome").success
    assert 1 in desktop["zoomed"]
    assert apps.restore_app("chrome").success
    assert 1 not in desktop["iconic"]


def test_state_change_with_multiple_windows_needs_an_explicit_target(desktop):
    desktop["windows"] = [
        window("A - Google Chrome", "chrome.exe", hwnd=1),
        window("B - Google Chrome", "chrome.exe", hwnd=2),
    ]
    result = apps.minimize_app("chrome")
    assert result.success is False
    assert result.error_code == "ambiguous_target"
    assert len(result.data["windows"]) == 2


def test_state_change_uses_the_focused_window_when_ambiguous(desktop):
    desktop["windows"] = [
        window("A - Google Chrome", "chrome.exe", hwnd=1),
        window("B - Google Chrome", "chrome.exe", hwnd=2),
    ]
    desktop["foreground"] = desktop["windows"][1]
    result = apps.minimize_app("chrome")
    assert result.success
    assert result.data["window"]["hwnd"] == 2


# --- graceful close --------------------------------------------------------


def test_close_app_closes_single_window_gracefully(desktop):
    desktop["windows"] = [window("notes - Notepad", "notepad.exe", hwnd=3)]
    result = apps.close_app("notepad")
    assert result.success
    assert result.verified is True
    assert desktop["windows"] == []


def test_close_app_failure_is_reported_and_never_force_kills(desktop):
    desktop["windows"] = [window("notes - Notepad", "notepad.exe", hwnd=3)]
    desktop["stubborn"] = {3}
    result = apps.close_app("notepad")
    assert result.success is False
    assert result.error_code == "close_failed"
    assert "force_kill_app" in result.message
    assert desktop["windows"]  # still open, nothing terminated


def test_close_app_with_multiple_windows_is_ambiguous_without_focus(desktop):
    desktop["windows"] = [
        window("A - Google Chrome", "chrome.exe", hwnd=1),
        window("B - Google Chrome", "chrome.exe", hwnd=2),
    ]
    result = apps.close_app("chrome")
    assert result.error_code == "ambiguous_target"
    assert len(desktop["windows"]) == 2


def test_close_app_with_multiple_windows_uses_focused_window(desktop):
    desktop["windows"] = [
        window("A - Google Chrome", "chrome.exe", hwnd=1),
        window("B - Google Chrome", "chrome.exe", hwnd=2),
    ]
    desktop["foreground"] = desktop["windows"][0]
    result = apps.close_app("chrome")
    assert result.success
    assert [w.hwnd for w in desktop["windows"]] == [2]


def test_close_app_refuses_protected_process(desktop):
    desktop["windows"] = [window("explorer", "explorer.exe", hwnd=5)]
    result = apps.close_app("explorer")
    assert result.error_code == "protected_process"
    assert desktop["windows"]


def test_close_app_window_by_hwnd(desktop):
    desktop["windows"] = [
        window("A - Google Chrome", "chrome.exe", hwnd=1),
        window("B - Google Chrome", "chrome.exe", hwnd=2),
    ]
    result = apps.close_app_window(hwnd=2)
    assert result.success
    assert [w.hwnd for w in desktop["windows"]] == [1]


def test_close_app_window_by_title(desktop):
    desktop["windows"] = [
        window("Inbox - Chrome", "chrome.exe", hwnd=1),
        window("Docs - Chrome", "chrome.exe", hwnd=2),
    ]
    result = apps.close_app_window(title="Docs")
    assert result.success
    assert [w.hwnd for w in desktop["windows"]] == [1]


def test_close_app_window_with_no_target_closes_foreground(desktop):
    desktop["windows"] = [window("notes - Notepad", "notepad.exe", hwnd=3)]
    desktop["foreground"] = desktop["windows"][0]
    result = apps.close_app_window()
    assert result.success
    assert desktop["windows"] == []


def test_close_app_window_rejects_ambiguous_match(desktop):
    desktop["windows"] = [
        window("Docs 1 - Chrome", "chrome.exe", hwnd=1),
        window("Docs 2 - Chrome", "chrome.exe", hwnd=2),
    ]
    result = apps.close_app_window(title="Docs")
    assert result.error_code == "ambiguous_target"


def test_close_app_window_refuses_jarvis_itself(desktop, monkeypatch):
    desktop["windows"] = [window("JARVIS", "python.exe", pid=999, hwnd=9)]
    monkeypatch.setattr(apps, "_os_pid", lambda: 999)
    result = apps.close_app_window(hwnd=9)
    assert result.error_code == "protected_process"


def test_close_multiple_apps_reports_partial_failure(desktop):
    desktop["windows"] = [
        window("notes - Notepad", "notepad.exe", hwnd=3),
        window("A - Chrome", "chrome.exe", hwnd=1),
    ]
    desktop["stubborn"] = {1}
    result = apps.close_multiple_apps(["notepad", "chrome"])
    assert result.success is False
    assert result.error_code == "partial_failure"
    assert result.data["closed_count"] == 1
    assert result.data["failed_count"] == 1
    assert [w.exe for w in desktop["windows"]] == ["chrome.exe"]


def test_close_multiple_apps_all_success(desktop):
    desktop["windows"] = [
        window("notes - Notepad", "notepad.exe", hwnd=3),
        window("A - Chrome", "chrome.exe", hwnd=1),
    ]
    result = apps.close_multiple_apps(["notepad", "chrome"])
    assert result.success
    assert result.verified is True
    assert desktop["windows"] == []


def test_close_multiple_apps_requires_a_list(desktop):
    result = apps.close_multiple_apps([])
    assert result.error_code == "invalid_arguments"


# --- force kill ------------------------------------------------------------


class FakeProcess:
    def __init__(self, pid: int, name: str, *, dies: bool = True) -> None:
        self.pid = pid
        self.info = {"pid": pid, "name": name}
        self.dies = dies
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


@pytest.fixture
def fake_psutil(monkeypatch):
    registry = {"procs": []}

    def process_iter(fields=None):
        return list(registry["procs"])

    def wait_procs(procs, timeout=None):
        gone = []
        alive = []
        for proc in procs:
            if getattr(proc, "dies", True):
                gone.append(proc)
                if proc in registry["procs"]:
                    registry["procs"].remove(proc)
            else:
                alive.append(proc)
        return gone, alive

    monkeypatch.setattr(apps.psutil, "process_iter", process_iter)
    monkeypatch.setattr(apps.psutil, "wait_procs", wait_procs)
    return registry


def test_force_kill_refuses_protected_processes(fake_psutil):
    fake_psutil["procs"] = [FakeProcess(4, "explorer.exe")]
    result = apps.force_kill_app("explorer")
    assert result.success is False
    assert result.error_code == "protected_process"
    assert fake_psutil["procs"][0].terminated is False


def test_force_kill_terminates_matching_exact_processes(fake_psutil, desktop):
    fake_psutil["procs"] = [
        FakeProcess(10, "notepad.exe"),
        FakeProcess(11, "notepad.exe"),
        FakeProcess(12, "notepad++.exe"),
    ]
    result = apps.force_kill_app("notepad")
    assert result.success
    assert result.verified is True
    assert result.data["killed_pids"] == [10, 11]
    assert all(proc.terminated for proc in fake_psutil["procs"] if proc.info["name"] == "notepad.exe")
    assert fake_psutil["procs"][0].info["name"] == "notepad++.exe"  # unrelated untouched


def test_force_kill_reports_processes_that_survive(fake_psutil):
    fake_psutil["procs"] = [FakeProcess(20, "notepad.exe", dies=False)]
    result = apps.force_kill_app("notepad")
    assert result.success is False
    assert result.error_code == "kill_failed"
    assert result.data["still_alive"] == [20]


def test_force_kill_preview_lists_pids_and_blocks_protected(fake_psutil):
    fake_psutil["procs"] = [FakeProcess(30, "notepad.exe")]
    preview = apps.force_kill_preview({"app": "notepad"})
    assert "notepad.exe" in preview and "30" in preview

    fake_psutil["procs"] = [FakeProcess(4, "lsass.exe")]
    blocked = apps.force_kill_preview({"app": "lsass"})
    assert "BLOCKED" in blocked

    fake_psutil["procs"] = []
    missing = apps.force_kill_preview({"app": "notepad"})
    assert "no running process" in missing


# --- core window helpers against a fake user32 -----------------------------


def test_core_close_window_waits_and_verifies(monkeypatch):
    state = {"open": True, "posted": []}

    class FakeUser32:
        def PostMessageW(self, hwnd, msg, wparam, lparam):
            state["posted"].append(msg)
            state["open"] = False
            return 1

        def IsWindow(self, hwnd):
            return 1 if state["open"] else 0

        def IsWindowVisible(self, hwnd):
            return 1 if state["open"] else 0

    monkeypatch.setattr(win, "_user32", FakeUser32())
    assert win.close_window(555, wait_s=0.1) is True
    assert state["posted"] == [win.WM_CLOSE]


def test_core_close_window_returns_false_when_window_stays_open(monkeypatch):
    class FakeUser32:
        def PostMessageW(self, hwnd, msg, wparam, lparam):
            return 1

        def IsWindow(self, hwnd):
            return 1

        def IsWindowVisible(self, hwnd):
            return 1

    monkeypatch.setattr(win, "_user32", FakeUser32())
    assert win.close_window(555, wait_s=0.05, interval_s=0.01) is False


def test_core_minimize_maximize_restore_verify_with_fakes(monkeypatch):
    state = {"iconic": False, "zoomed": False, "flags": []}

    class FakeUser32:
        def ShowWindow(self, hwnd, flag):
            state["flags"].append(flag)
            if flag == win.SW_MINIMIZE:
                state["iconic"], state["zoomed"] = True, False
            elif flag == win.SW_MAXIMIZE:
                state["iconic"], state["zoomed"] = False, True
            elif flag == win.SW_RESTORE:
                state["iconic"], state["zoomed"] = False, False
            return 1

        def IsIconic(self, hwnd):
            return 1 if state["iconic"] else 0

        def IsZoomed(self, hwnd):
            return 1 if state["zoomed"] else 0

    monkeypatch.setattr(win, "_user32", FakeUser32())
    assert win.minimize_window(1, settle_s=0) is True
    assert win.maximize_window(1, settle_s=0) is True
    assert state["zoomed"] is True
    assert win.restore_window(1, settle_s=0) is True
    assert state["iconic"] is False
