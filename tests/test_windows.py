"""Application identity.

The old matcher was ``pattern in window_title`` for a list of short aliases, so a
Notepad window showing ``chrome notes.txt`` counted as Chrome - and the tool would then
send Ctrl+T and paste the text into Notepad while reporting success.
"""

from __future__ import annotations

from jarvis.core import windows as win


def window(title: str, exe: str, pid: int = 1000) -> win.WindowInfo:
    return win.WindowInfo(hwnd=pid, title=title, pid=pid, exe=exe)


EXE_LOOKUP = {1001: "chrome.exe", 1002: "notepad.exe", 1003: "Code.exe", 1004: "explorer.exe"}


def lookup(pid: int) -> str | None:
    return EXE_LOOKUP.get(pid)


# --- identity --------------------------------------------------------------


def test_matches_by_owning_executable():
    found = win.find_windows(
        "chrome", windows=[window("New Tab - Google Chrome", "chrome.exe", 1001)]
    )
    assert len(found) == 1


def test_executable_is_resolved_from_the_pid_when_it_is_unknown():
    unknown = win.WindowInfo(hwnd=1, title="New Tab - Google Chrome", pid=1001, exe=None)
    assert len(win.find_windows("chrome", windows=[unknown], exe_lookup=lookup)) == 1


def test_title_is_not_used_when_the_executable_is_known_and_different():
    cases = [
        ("chrome", "chrome notes.txt - Notepad", "notepad.exe"),
        ("chrome", "Chrome Remote Desktop", "remoting_host.exe"),
        ("calculator", "calculator.net - Google Chrome", "chrome.exe"),
        ("vscode", "jarwis.py - codebuff", "python.exe"),
        ("notepad", "Untitled - Notepad", "chrome.exe"),
    ]
    for app, title, exe in cases:
        assert win.find_windows(app, windows=[window(title, exe)]) == []


def test_anchored_title_fallback_handles_hosted_windows():
    # UWP apps belong to ApplicationFrameHost.exe, so identity comes from the title.
    found = win.find_windows(
        "calculator", windows=[window("Calculator", "ApplicationFrameHost.exe", 1004)]
    )
    assert len(found) == 1


def test_title_fallback_is_anchored_not_substring():
    assert win.find_windows(
        "chrome", windows=[window("my chrome experiments - Notepad", "Notepad.exe", 1002)]
    ) == []


def test_multiple_windows_are_returned_deterministically():
    pool = [
        window("A - Google Chrome", "chrome.exe", 1001),
        window("B - Google Chrome", "chrome.exe", 1001),
    ]
    assert len(win.find_windows("chrome", windows=pool)) == 2


# --- name resolution -------------------------------------------------------


def test_aliases_resolve_to_canonical_keys():
    assert win.resolve_app_key("Google Chrome") == "chrome"
    assert win.resolve_app_key("chrome.exe") == "chrome"
    assert win.resolve_app_key("نوت پد") == "notepad"
    assert win.resolve_app_key("ماشین حساب") == "calculator"
    assert win.resolve_app_key("vs code") == "vscode"


def test_unknown_apps_do_not_resolve():
    assert win.resolve_app_key("definitely-not-installed") is None


def test_normalize_strips_extensions_and_separators():
    assert win.normalize_app_name("Chrome.exe") == "chrome"
    assert win.normalize_app_name("  VS_Code  ") == "vs code"


def test_definition_lookup_returns_exe_names():
    definition = win.app_definition("chrome")
    assert definition is not None
    assert "chrome.exe" in definition.exe_names


# --- activation ------------------------------------------------------------


def unwrap(hwnd):
    """ctypes wrappers are passed to the fakes; store plain ints like the real API."""

    return hwnd.value if hasattr(hwnd, "value") else hwnd


def test_activate_requires_a_real_hwnd(monkeypatch):
    assert win.activate(0) is False


def test_activate_verifies_the_foreground_window(monkeypatch):
    calls: list[int] = []

    class FakeUser32:
        def IsIconic(self, hwnd):
            return 0

        def GetForegroundWindow(self):
            calls.append(1)
            return 424242  # never becomes the requested window

        def GetWindowThreadProcessId(self, hwnd, out):
            return 1

        def AttachThreadInput(self, a, b, attach):
            return 1

        def BringWindowToTop(self, hwnd):
            return 1

        def SetForegroundWindow(self, hwnd):
            return 1  # "succeeds" but has no effect - the old code trusted this

        def SetFocus(self, hwnd):
            return 1

    monkeypatch.setattr(win, "_user32", FakeUser32())
    assert win.activate(424243, attempts=2, backoff_ms=0) is False


def test_activate_reports_success_only_when_confirmed(monkeypatch):
    state = {"hwnd": 111}

    class FakeUser32:
        def IsIconic(self, hwnd):
            return 0

        def GetForegroundWindow(self):
            return state["hwnd"]

        def GetWindowThreadProcessId(self, hwnd, out):
            return 1

        def AttachThreadInput(self, a, b, attach):
            return 1

        def BringWindowToTop(self, hwnd):
            state["hwnd"] = unwrap(hwnd)
            return 1

        def SetForegroundWindow(self, hwnd):
            state["hwnd"] = unwrap(hwnd)
            return 1

        def SetFocus(self, hwnd):
            return 1

    monkeypatch.setattr(win, "_user32", FakeUser32())
    assert win.activate(999, attempts=1, backoff_ms=0) is True


def test_activate_releases_the_foreground_lock_with_an_alt_tap(monkeypatch):
    """A background process cannot call SetForegroundWindow until ALT is tapped.

    This is the real failure from logs/jarvis.jsonl: Chrome existed, JARVIS was a
    background process, and every activation attempt reported 'foreground not gained'.
    """

    state = {"hwnd": 5, "unlocked": False, "alt_taps": 0}

    class FakeUser32:
        def IsIconic(self, hwnd):
            return 0

        def GetForegroundWindow(self):
            return state["hwnd"]

        def GetWindowThreadProcessId(self, hwnd, out):
            return 1

        def AttachThreadInput(self, a, b, attach):
            return 1

        def BringWindowToTop(self, hwnd):
            return 1

        def SetWindowPos(self, *args):
            return 1

        def ShowWindow(self, hwnd, flag):
            return 1

        def keybd_event(self, vk, scan, flags, extra):
            if vk == win.VK_MENU:
                state["alt_taps"] += 1
                state["unlocked"] = True

        def SetForegroundWindow(self, hwnd):
            if state["unlocked"]:
                state["hwnd"] = unwrap(hwnd)
            return 1

        def SetFocus(self, hwnd):
            return 1

    monkeypatch.setattr(win, "_user32", FakeUser32())

    assert win.activate(777, attempts=1, backoff_ms=0) is True
    assert state["alt_taps"] >= 1
    assert state["hwnd"] == 777


def test_is_foreground_requires_the_actual_foreground_window(monkeypatch):
    chrome = window("A - Google Chrome", "chrome.exe", 1001)
    notepad = window("notes - Notepad", "notepad.exe", 1002)

    monkeypatch.setattr(win, "foreground_window", lambda: notepad)
    assert win.is_foreground("chrome", window=chrome) is False
    assert win.is_foreground("notepad", window=notepad) is True

    monkeypatch.setattr(win, "foreground_window", lambda: chrome)
    assert win.is_foreground("chrome", window=chrome) is True
    assert win.is_foreground("chrome") is True
    assert win.is_foreground("notepad") is False
