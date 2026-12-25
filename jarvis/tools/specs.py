"""Declarative tool specifications - the single source of truth.

The old code described every tool twice: once in the ``tools`` list sent to Ollama and
once in the ``execute_tool`` if/elif chain. They had already drifted (the schema
promised ``press_enter`` defaults to true while the dispatcher defaulted it to false,
and the schema advertised a ``type_text.app`` parameter the dispatcher ignored).

Here each tool is declared once with its schema, risk, timeout, retry policy and
verifier. ``Executor.schemas()`` derives what the model sees, and the executor
dispatches with the same declaration.

Validation extensions (stripped before the schema is sent to the model):

    x-preserve     the value is typed text: returned byte-for-byte, never stripped
    x-hotkey       accepts "ctrl+t" or ["ctrl","t"], validated key by key
    x-key          validated against pyautogui's key names
    x-screen-bound the value must be inside the screen
    x-max-length   length cap for name-like strings
"""

from __future__ import annotations

from typing import Any, Mapping

from jarvis.core import verifier as verify
from jarvis.core import windows as win
from jarvis.core.context import ToolContext
from jarvis.core.executor import Risk, ToolSpec
from jarvis.core.result import ToolResult
from jarvis.tools import apps, computer, discovery
from jarvis.tools.browser import navigation as browser_navigation
from jarvis.tools.browser import page_reader as browser_pages
from jarvis.tools.browser import search as browser_search
from jarvis.tools.browser import tabs as browser_tabs
from jarvis.tools.messaging import eitaa_web, telegram_web

# ---------------------------------------------------------------------------
# Verifiers (independent re-checks run after a handler reports success)
# ---------------------------------------------------------------------------


def _window_descriptor(result: ToolResult) -> Mapping[str, Any] | None:
    data = result.data or {}
    descriptor = data.get("window")
    if descriptor is None:
        opened = data.get("open")
        if isinstance(opened, Mapping):
            descriptor = opened.get("window")
    return descriptor if isinstance(descriptor, Mapping) else None


def verify_app_available(
    args: Mapping[str, Any], result: ToolResult, context: ToolContext
) -> verify.Verification:
    """Re-derive application identity from raw window data / the process table."""

    app = str(args.get("app") or "")
    descriptor = _window_descriptor(result)

    if descriptor:
        definition = win.app_definition(app)
        try:
            info = win.WindowInfo(
                hwnd=int(descriptor.get("hwnd") or 0),
                title=str(descriptor.get("title") or ""),
                pid=int(descriptor.get("pid") or 0),
                exe=descriptor.get("exe"),
            )
        except Exception as exc:  # pragma: no cover - defensive
            return verify.unverifiable(f"window descriptor unreadable: {exc}")

        if definition is not None and not win.window_matches(info, definition):
            return verify.refuted(
                f"the window belongs to {info.exe!r}, not to {app!r}",
                window=info.describe(),
            )
        return verify.confirmed("window identity confirmed", window=info.describe())

    exe_names = discovery.preferred_exe_names(app)
    if exe_names:
        return verify.verify_process_running(exe_names)

    return verify.unverifiable("no window handle and no known executable name to check")


def verify_screenshot(
    args: Mapping[str, Any], result: ToolResult, context: ToolContext
) -> verify.Verification:
    path = (result.data or {}).get("path")
    if not path:
        return verify.refuted("the tool did not report a screenshot path")

    expected = win.screen_size()
    return verify.verify_file(
        path,
        min_bytes=1000,
        max_age_s=30.0,
        check_dimensions=expected if expected != (0, 0) else None,
    )


# ---------------------------------------------------------------------------
# Text typing contract shared by every typing tool
# ---------------------------------------------------------------------------

_EXACT_TEXT_NOTE = (
    "EXACT text the user asked for. Copy it character for character. Never translate, "
    "paraphrase, summarise, correct spelling, change capitalisation or punctuation, and "
    "never add or remove spaces, quotes or underscores. Pass only the text itself, "
    "without explanations or instructions."
)

_EXACT_TEXT_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": _EXACT_TEXT_NOTE,
    "x-preserve": True,
}

_APP_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": (
        "Application name or executable, e.g. 'chrome', 'notepad', 'chrome.exe'. "
        "Use the application the user named; do not invent one."
    ),
    "x-max-length": 260,
}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="chrome_new_tab_type",
            description="""
Open (or focus) Google Chrome, create a NEW browser tab, type the exact requested
text into the new tab, and optionally press Enter.

Use this when the user wants to: open a new Chrome tab, search something in a new
tab, or type something into a new tab. This tool performs the action itself.

The tool refuses to type unless Chrome is verified to be the foreground window, so
the text cannot land in the wrong application.
""",
            parameters={
                "type": "object",
                "properties": {
                    "text": _EXACT_TEXT_PROPERTY,
                    "press_enter": {
                        "type": "boolean",
                        "description": (
                            "Press Enter after typing (to search / submit / navigate). "
                            "True when the user asks to search, open, go to, or submit."
                        ),
                        "default": True,
                    },
                },
                "required": ["text"],
            },
            handler=computer.chrome_new_tab_type,
            risk=Risk.LOW,
            timeout_s=30.0,
            accepts_context=True,
        ),
        ToolSpec(
            name="open_app_and_type",
            description="""
Open (or focus) an application and type the exact requested text into it.

Use this when the user asks to open an application AND write/type something, e.g.
"open Notepad and write hello" or "notepad را باز کن و بنویس سلام".
""",
            parameters={
                "type": "object",
                "properties": {
                    "app": _APP_PROPERTY,
                    "text": _EXACT_TEXT_PROPERTY,
                    "force_new": {
                        "type": "boolean",
                        "description": (
                            "True ONLY if the user explicitly asked for a NEW window or a "
                            "NEW instance. Ignored otherwise."
                        ),
                        "default": False,
                    },
                },
                "required": ["app", "text"],
            },
            handler=computer.open_app_and_type,
            risk=Risk.LOW,
            timeout_s=40.0,
            accepts_context=True,
            verifier=verify_app_available,
        ),
        ToolSpec(
            name="open_app",
            description="""
Open or focus an application WITHOUT typing anything.

An already open window is reused and focused by default; that is the correct
behaviour unless the user explicitly asked for a new window or a new instance.
""",
            parameters={
                "type": "object",
                "properties": {
                    "app": _APP_PROPERTY,
                    "force_new": {
                        "type": "boolean",
                        "description": (
                            "True ONLY if the user explicitly asked for a NEW window or a "
                            "NEW instance of the application."
                        ),
                        "default": False,
                    },
                },
                "required": ["app"],
            },
            handler=computer.open_app,
            risk=Risk.LOW,
            timeout_s=40.0,
            max_attempts=2,
            retryable_codes=frozenset({"focus_failed", "transient"}),
            idempotent=True,
            accepts_context=True,
            verifier=verify_app_available,
        ),
        ToolSpec(
            name="type_text",
            description="""
Type the exact requested text into an application window.

If you know which application the user means, pass it as `app` so JARVIS can focus
and verify that window before typing. If you genuinely do not know, omit `app` and
the text goes to the currently focused window.

Never call this tool with empty or unspecified text.
""",
            parameters={
                "type": "object",
                "properties": {
                    "text": _EXACT_TEXT_PROPERTY,
                    "app": {
                        **_APP_PROPERTY,
                        "description": (
                            "Optional target application, e.g. 'notepad'. When given, that "
                            "window is focused and verified before typing."
                        ),
                    },
                    "press_enter": {
                        "type": "boolean",
                        "description": (
                            "Press Enter after typing. Only true when the user asks to "
                            "submit, search or execute the text."
                        ),
                        "default": False,
                    },
                },
                "required": ["text"],
            },
            handler=computer.type_text,
            risk=Risk.LOW,
            timeout_s=30.0,
            accepts_context=True,
        ),
        ToolSpec(
            name="take_screenshot",
            description=(
                "Take a screenshot of the whole Windows desktop and save it to a file. "
                "Returns the file path so it can be sent to the user."
            ),
            parameters={"type": "object", "properties": {}},
            handler=computer.take_screenshot,
            risk=Risk.LOW,
            timeout_s=20.0,
            verifier=verify_screenshot,
        ),
        ToolSpec(
            name="get_mouse_position",
            description="Read the current mouse cursor position in screen pixels.",
            parameters={"type": "object", "properties": {}},
            handler=computer.get_mouse_position,
            risk=Risk.LOW,
            timeout_s=10.0,
            idempotent=True,
        ),
        ToolSpec(
            name="move_mouse",
            description=(
                "Move the mouse cursor to absolute screen coordinates. Coordinates must be "
                "inside the screen; the tool verifies the cursor actually arrived."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "Target X pixel", "x-screen-bound": True},
                    "y": {"type": "integer", "description": "Target Y pixel", "x-screen-bound": True},
                },
                "required": ["x", "y"],
            },
            handler=computer.move_mouse,
            risk=Risk.LOW,
            timeout_s=15.0,
            idempotent=True,
        ),
        ToolSpec(
            name="click_mouse",
            description=(
                "Click the mouse, optionally moving to the given coordinates first. Use "
                "clicks=2 for a double click."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "Optional X pixel", "x-screen-bound": True},
                    "y": {"type": "integer", "description": "Optional Y pixel", "x-screen-bound": True},
                    "button": {
                        "type": "string",
                        "description": "Mouse button to click.",
                        "enum": ["left", "right", "middle"],
                        "default": "left",
                    },
                    "clicks": {
                        "type": "integer",
                        "description": "Number of clicks: 1 single, 2 double, 3 triple.",
                        "default": 1,
                        "x-min": 1,
                        "x-max": 3,
                    },
                },
                "required": [],
            },
            handler=computer.click_mouse,
            risk=Risk.LOW,
            timeout_s=15.0,
        ),
        ToolSpec(
            name="press_key",
            description="Press a single keyboard key, for example 'enter', 'esc', 'tab' or 'f5'.",
            parameters={
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "A single pyautogui key name such as 'enter' or 'f5'.",
                        "x-key": True,
                    }
                },
                "required": ["key"],
            },
            handler=computer.press_key,
            risk=Risk.LOW,
            timeout_s=10.0,
        ),
        ToolSpec(
            name="hotkey",
            description=(
                "Press a keyboard combination, for example ['ctrl', 't'] for a new tab or "
                "['ctrl', 'c'] to copy. Pass keys as an array; a string like 'ctrl+t' is "
                "also accepted."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Keys to press together, e.g. ['ctrl', 'shift', 't'].",
                        "x-hotkey": True,
                        "x-max-keys": 4,
                        "x-min": 1,
                    }
                },
                "required": ["keys"],
            },
            handler=computer.hotkey,
            risk=Risk.LOW,
            timeout_s=10.0,
        ),
        ToolSpec(
            name="get_processes",
            description=(
                "List running Windows processes, summarised by name. Use the optional "
                "name_filter to check whether a specific application is running."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "How many process names to return (default 25).",
                        "default": 25,
                        "x-min": 1,
                        "x-max": 200,
                    },
                    "name_filter": {
                        "type": "string",
                        "description": "Optional substring to filter process names by.",
                        "default": "",
                    },
                },
                "required": [],
            },
            handler=computer.get_processes,
            risk=Risk.LOW,
            timeout_s=20.0,
            idempotent=True,
        ),
    ] + phase2_specs()


# ---------------------------------------------------------------------------
# Phase 2 tools: Windows apps, browser CDP, Telegram Web, Eitaa Web
# ---------------------------------------------------------------------------

_TAB_ID_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": "Optional tab id returned by browser_list_tabs / browser_search_google.",
    "x-max-length": 64,
}


def _close_app_preview(args: Mapping[str, Any]) -> str:
    return (
        "Close application gracefully (WM_CLOSE):\n"
        f"Application: {args.get('app')}\n"
        "If the application does not close, the failure is reported; it is not force-killed."
    )


def _close_window_preview(args: Mapping[str, Any]) -> str:
    parts = [
        f"{key}: {args[key]}"
        for key in ("app", "hwnd", "title")
        if args.get(key) is not None
    ]
    target = "\n".join(parts) if parts else "the current foreground window"
    return "Close browser/application window gracefully (WM_CLOSE):\n" + target


def _close_apps_preview(args: Mapping[str, Any]) -> str:
    names = args.get("apps") or []
    listing = "\n".join(f"- {item}" for item in names)
    return "Close these applications gracefully (WM_CLOSE):\n" + listing


def phase2_specs() -> list[ToolSpec]:
    return [
        # ------------------------- Windows applications -------------------------
        ToolSpec(
            name="list_applications",
            description=(
                "List running applications that have an open window. Use for requests like "
                "'show me all running applications'."
            ),
            parameters={"type": "object", "properties": {}},
            handler=apps.list_applications,
            risk=Risk.LOW,
            timeout_s=15.0,
            idempotent=True,
        ),
        ToolSpec(
            name="find_application",
            description=(
                "Find the open window(s) of a named application and report whether it is "
                "running. Use for 'find an application by name'."
            ),
            parameters={
                "type": "object",
                "properties": {"app": _APP_PROPERTY},
                "required": ["app"],
            },
            handler=apps.find_application,
            risk=Risk.LOW,
            timeout_s=15.0,
            idempotent=True,
        ),
        ToolSpec(
            name="switch_to_app",
            description=(
                "Switch to (focus) an already open application, e.g. 'switch to Notepad'. "
                "Does not open a new instance."
            ),
            parameters={
                "type": "object",
                "properties": {"app": _APP_PROPERTY},
                "required": ["app"],
            },
            handler=apps.switch_to_app,
            risk=Risk.MEDIUM,
            timeout_s=20.0,
        ),
        ToolSpec(
            name="minimize_app",
            description="Minimize the window of an open application.",
            parameters={
                "type": "object",
                "properties": {"app": _APP_PROPERTY},
                "required": ["app"],
            },
            handler=apps.minimize_app,
            risk=Risk.MEDIUM,
            timeout_s=15.0,
        ),
        ToolSpec(
            name="maximize_app",
            description="Maximize the window of an open application.",
            parameters={
                "type": "object",
                "properties": {"app": _APP_PROPERTY},
                "required": ["app"],
            },
            handler=apps.maximize_app,
            risk=Risk.MEDIUM,
            timeout_s=15.0,
        ),
        ToolSpec(
            name="restore_app",
            description=(
                "Restore a minimized or maximized application window to its normal size."
            ),
            parameters={
                "type": "object",
                "properties": {"app": _APP_PROPERTY},
                "required": ["app"],
            },
            handler=apps.restore_app,
            risk=Risk.MEDIUM,
            timeout_s=15.0,
        ),
        ToolSpec(
            name="close_app",
            description=(
                "Gracefully close an open application by sending WM_CLOSE to its window. "
                "If the application has several windows and none is focused, the tool "
                "asks which window to close instead of guessing. Never force-kills. "
                "Requires user confirmation."
            ),
            parameters={
                "type": "object",
                "properties": {"app": _APP_PROPERTY},
                "required": ["app"],
            },
            handler=apps.close_app,
            risk=Risk.MEDIUM,
            timeout_s=20.0,
            requires_confirmation=True,
            confirmation_preview=_close_app_preview,
        ),
        ToolSpec(
            name="close_app_window",
            description=(
                "Gracefully close ONE specific window (WM_CLOSE). Give app, hwnd or title; "
                "with no target it closes the current foreground window. Ambiguous targets "
                "return a window list instead of closing anything. Requires confirmation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "app": _APP_PROPERTY,
                    "hwnd": {"type": "integer", "description": "Window handle (hwnd) to close."},
                    "title": {
                        "type": "string",
                        "description": "Part of the window title.",
                        "x-max-length": 260,
                    },
                },
                "required": [],
            },
            handler=apps.close_app_window,
            risk=Risk.MEDIUM,
            timeout_s=20.0,
            requires_confirmation=True,
            confirmation_preview=_close_window_preview,
        ),
        ToolSpec(
            name="close_multiple_apps",
            description=(
                "Gracefully close several explicitly named applications in one request, "
                "e.g. 'Close Discord and Telegram'. Each is closed with WM_CLOSE and "
                "verified. Requires confirmation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "apps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Application names to close, e.g. ['discord','telegram'].",
                    }
                },
                "required": ["apps"],
            },
            handler=apps.close_multiple_apps,
            risk=Risk.MEDIUM,
            timeout_s=45.0,
            requires_confirmation=True,
            confirmation_preview=_close_apps_preview,
        ),
        ToolSpec(
            name="force_kill_app",
            description=(
                "FORCIBLY terminate all processes of an application. This is HIGH risk: "
                "unsaved work is lost and it requires explicit /confirm. Never use it as "
                "a fallback for close_app; only when the user explicitly asks to force "
                "close/kill. System-critical processes are always refused."
            ),
            parameters={
                "type": "object",
                "properties": {"app": _APP_PROPERTY},
                "required": ["app"],
            },
            handler=apps.force_kill_app,
            risk=Risk.HIGH,
            timeout_s=20.0,
            requires_confirmation=True,
            confirmation_preview=apps.force_kill_preview,
        ),
        # --------------------------- Browser: navigation ------------------------
        ToolSpec(
            name="browser_open_url",
            description=(
                "Open an http/https URL in the automation browser (Chrome via CDP) and "
                "verify that it loaded. Only http and https URLs are accepted; "
                "javascript:, file: and data: URLs are rejected."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Absolute http:// or https:// URL.",
                        "x-max-length": 2048,
                    },
                    "new_tab": {
                        "type": "boolean",
                        "description": "Open in a new tab instead of the active tab.",
                        "default": False,
                    },
                },
                "required": ["url"],
            },
            handler=browser_navigation.browser_open_url,
            risk=Risk.LOW,
            timeout_s=30.0,
        ),
        ToolSpec(
            name="browser_search_google",
            description=(
                "Search Google in the automation browser and return the ordered organic "
                "results (ads and Google links removed). Stops with captcha_required if "
                "Google shows a CAPTCHA; never bypasses it."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Exact search query.",
                        "x-max-length": 500,
                    }
                },
                "required": ["query"],
            },
            handler=browser_search.browser_search_google,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="browser_open_search_result",
            description=(
                "Open the Nth organic result (1-based, default 1) of the currently "
                "displayed Google results page in a new tab and verify the real title "
                "and URL. Reports result_not_found when fewer results exist."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "position": {
                        "type": "integer",
                        "description": "Result number counting from 1 (1 = first organic result).",
                        "default": 1,
                        "x-min": 1,
                        "x-max": 10,
                    }
                },
                "required": [],
            },
            handler=browser_search.browser_open_search_result,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="browser_open_search_results",
            description=(
                "Open several organic results from the current Google results page, each "
                "in its own new tab, e.g. 'open the first three results'. Use positions "
                "[1,2,3] for the first three."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "positions": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "1-based result numbers, e.g. [1, 2, 3].",
                    }
                },
                "required": ["positions"],
            },
            handler=browser_search.browser_open_search_results,
            risk=Risk.LOW,
            timeout_s=60.0,
        ),
        ToolSpec(
            name="browser_open_search_result_by_title",
            description=(
                "Open the organic Google result whose title matches the given words, when "
                "exactly one result matches (e.g. 'open the official website')."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title_query": {
                        "type": "string",
                        "description": "Words expected in the result title.",
                        "x-max-length": 200,
                    }
                },
                "required": ["title_query"],
            },
            handler=browser_search.browser_open_search_result_by_title,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="browser_open_multiple_urls",
            description=(
                "Open several http/https URLs, each in a separate new tab, and verify "
                "every page loaded. Rejects any invalid URL before opening anything."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Absolute http/https URLs (maximum 10).",
                    }
                },
                "required": ["urls"],
            },
            handler=browser_navigation.browser_open_multiple_urls,
            risk=Risk.LOW,
            timeout_s=60.0,
        ),
        # ----------------------------- Browser: tabs ---------------------------
        ToolSpec(
            name="browser_list_tabs",
            description=(
                "List all open tabs in the automation browser with index, id, title, URL "
                "and which tab is active."
            ),
            parameters={"type": "object", "properties": {}},
            handler=browser_tabs.browser_list_tabs,
            risk=Risk.LOW,
            timeout_s=20.0,
            idempotent=True,
        ),
        ToolSpec(
            name="browser_get_active_tab",
            description="Get the active (visible) tab: id, title and URL.",
            parameters={"type": "object", "properties": {}},
            handler=browser_tabs.browser_get_active_tab,
            risk=Risk.LOW,
            timeout_s=20.0,
            idempotent=True,
        ),
        ToolSpec(
            name="browser_new_tab",
            description="Open a new tab, optionally at an http/https URL.",
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Optional http/https URL to open in the new tab.",
                        "x-max-length": 2048,
                    }
                },
                "required": [],
            },
            handler=browser_tabs.browser_new_tab,
            risk=Risk.LOW,
            timeout_s=30.0,
        ),
        ToolSpec(
            name="browser_close_current_tab",
            description="Close the currently active browser tab. Requires confirmation.",
            parameters={"type": "object", "properties": {}},
            handler=browser_tabs.browser_close_current_tab,
            risk=Risk.MEDIUM,
            timeout_s=20.0,
            requires_confirmation=True,
            confirmation_preview=lambda args: "Close the currently active browser tab.",
        ),
        ToolSpec(
            name="browser_close_tab",
            description=(
                "Close one specific browser tab identified by tab_id, index, title or url. "
                "Ambiguous matches return a candidate list. Requires confirmation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tab_id": _TAB_ID_PROPERTY,
                    "index": {
                        "type": "integer",
                        "description": "1-based tab index from browser_list_tabs.",
                        "x-min": 1,
                    },
                    "title": {
                        "type": "string",
                        "description": "Part of the tab title.",
                        "x-max-length": 260,
                    },
                    "url": {
                        "type": "string",
                        "description": "Part of the tab URL.",
                        "x-max-length": 2048,
                    },
                },
                "required": [],
            },
            handler=browser_tabs.browser_close_tab,
            risk=Risk.MEDIUM,
            timeout_s=20.0,
            requires_confirmation=True,
            confirmation_preview=browser_tabs.close_tab_preview,
        ),
        ToolSpec(
            name="browser_switch_tab",
            description=(
                "Switch to (activate) a browser tab identified by tab_id, index, title or "
                "url, and verify it became the visible tab."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tab_id": _TAB_ID_PROPERTY,
                    "index": {
                        "type": "integer",
                        "description": "1-based tab index from browser_list_tabs.",
                        "x-min": 1,
                    },
                    "title": {"type": "string", "x-max-length": 260},
                    "url": {"type": "string", "x-max-length": 2048},
                },
                "required": [],
            },
            handler=browser_tabs.browser_switch_tab,
            risk=Risk.MEDIUM,
            timeout_s=20.0,
        ),
        ToolSpec(
            name="browser_duplicate_tab",
            description=(
                "Duplicate a tab (default: the active tab) by opening its URL in a new tab."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tab_id": _TAB_ID_PROPERTY,
                    "index": {
                        "type": "integer",
                        "description": "1-based tab index from browser_list_tabs.",
                        "x-min": 1,
                    },
                },
                "required": [],
            },
            handler=browser_tabs.browser_duplicate_tab,
            risk=Risk.LOW,
            timeout_s=30.0,
        ),
        # -------------------------- Browser: page info -------------------------
        ToolSpec(
            name="browser_get_page_title",
            description="Read the current title of a browser tab (default: active tab).",
            parameters={
                "type": "object",
                "properties": {"tab_id": _TAB_ID_PROPERTY},
                "required": [],
            },
            handler=browser_pages.browser_get_page_title,
            risk=Risk.LOW,
            timeout_s=15.0,
            idempotent=True,
        ),
        ToolSpec(
            name="browser_get_current_url",
            description="Read the current URL of a browser tab (default: active tab).",
            parameters={
                "type": "object",
                "properties": {"tab_id": _TAB_ID_PROPERTY},
                "required": [],
            },
            handler=browser_pages.browser_get_current_url,
            risk=Risk.LOW,
            timeout_s=15.0,
            idempotent=True,
        ),
        ToolSpec(
            name="browser_get_page_text",
            description=(
                "Read the visible text of a browser page (default: active tab), truncated "
                "to max_chars."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tab_id": _TAB_ID_PROPERTY,
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters to return (default 4000).",
                        "default": 4000,
                        "x-min": 200,
                        "x-max": 12000,
                    },
                },
                "required": [],
            },
            handler=browser_pages.browser_get_page_text,
            risk=Risk.LOW,
            timeout_s=20.0,
            idempotent=True,
        ),
        ToolSpec(
            name="browser_wait_for_navigation",
            description=(
                "Wait until a browser tab finishes loading and return its URL and title. "
                "Fails with navigation_timeout if it does not finish in time."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tab_id": _TAB_ID_PROPERTY,
                    "timeout_s": {
                        "type": "integer",
                        "description": "Seconds to wait (default 10, maximum 60).",
                        "default": 10,
                        "x-min": 1,
                        "x-max": 60,
                    },
                },
                "required": [],
            },
            handler=browser_pages.browser_wait_for_navigation,
            risk=Risk.LOW,
            timeout_s=65.0,
        ),
        # ------------------------- Telegram Web adapter ------------------------
        ToolSpec(
            name="telegram_web_open",
            description=(
                "Open Telegram Web in the automation browser profile and report whether "
                "an authorized session is logged in. If login is needed, ask the user to "
                "log in manually; never ask for a password or code."
            ),
            parameters={"type": "object", "properties": {}},
            handler=telegram_web.telegram_web_open,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="telegram_web_status",
            description=(
                "Detect whether Telegram Web is already open and whether a logged-in "
                "session is available."
            ),
            parameters={"type": "object", "properties": {}},
            handler=telegram_web.telegram_web_status,
            risk=Risk.LOW,
            timeout_s=20.0,
            idempotent=True,
        ),
        ToolSpec(
            name="telegram_web_search_contact",
            description=(
                "Search the authorized Telegram Web session for a contact by exact "
                "username, phone, display name or a single unambiguous partial name. "
                "Returns ambiguous_contact with candidates when several people match."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Contact name, @username or phone number.",
                        "x-max-length": 200,
                    }
                },
                "required": ["query"],
            },
            handler=telegram_web.telegram_web_search_contact,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="telegram_web_open_conversation",
            description=(
                "Open the conversation with a resolved Telegram Web contact, e.g. "
                "'Open my conversation with Ali'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Contact name, @username or phone number.",
                        "x-max-length": 200,
                    }
                },
                "required": ["contact"],
            },
            handler=telegram_web.telegram_web_open_conversation,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="telegram_web_read_recent",
            description=(
                "Read the last visible messages of a Telegram Web conversation (opens the "
                "contact first when contact is given). Use only when the user explicitly "
                "asks to read messages."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Optional contact to open before reading.",
                        "x-max-length": 200,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "How many recent messages to return (default 10).",
                        "default": 10,
                        "x-min": 1,
                        "x-max": 50,
                    },
                },
                "required": [],
            },
            handler=telegram_web.telegram_web_read_recent,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="telegram_web_prepare_message",
            description=(
                "Open the Telegram Web conversation and write the exact message into the "
                "composer WITHOUT sending it. Use for 'write this message to Ali but do "
                "not send it' or as a draft before asking to send."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Contact name, @username or phone number.",
                        "x-max-length": 200,
                    },
                    "message": _EXACT_TEXT_PROPERTY,
                    "allow_group": {
                        "type": "boolean",
                        "description": (
                            "True only when the user explicitly asked to message a group "
                            "or channel."
                        ),
                        "default": False,
                    },
                },
                "required": ["contact", "message"],
            },
            handler=telegram_web.telegram_web_prepare_message,
            risk=Risk.LOW,
            timeout_s=45.0,
        ),
        ToolSpec(
            name="telegram_web_send_message",
            description=(
                "Send a message to a Telegram Web contact. HIGH risk: it never executes "
                "directly; it creates a pending confirmation with the exact recipient and "
                "message, and sends only after the user replies /confirm ID. After sending "
                "it verifies the message appears in the conversation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Contact name, @username or phone number.",
                        "x-max-length": 200,
                    },
                    "message": _EXACT_TEXT_PROPERTY,
                    "allow_group": {
                        "type": "boolean",
                        "description": (
                            "True only when the user explicitly asked to message a group "
                            "or channel."
                        ),
                        "default": False,
                    },
                },
                "required": ["contact", "message"],
            },
            handler=telegram_web.telegram_web_send_message,
            risk=Risk.HIGH,
            timeout_s=60.0,
            requires_confirmation=True,
            confirmation_preview=telegram_web.telegram_send_preview,
        ),
        # ---------------------------- Eitaa Web adapter ------------------------
        ToolSpec(
            name="eitaa_web_open",
            description=(
                "Open Eitaa Web in the automation browser profile and report the login "
                "state. Never asks for or bypasses credentials."
            ),
            parameters={"type": "object", "properties": {}},
            handler=eitaa_web.eitaa_web_open,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="eitaa_web_status",
            description=(
                "Detect whether Eitaa Web is open and whether its interface/login state is "
                "recognized."
            ),
            parameters={"type": "object", "properties": {}},
            handler=eitaa_web.eitaa_web_status,
            risk=Risk.LOW,
            timeout_s=20.0,
            idempotent=True,
        ),
        ToolSpec(
            name="eitaa_web_search_contact",
            description=(
                "Search contacts in the authorized Eitaa Web session. Returns "
                "ambiguous_contact with candidates when several contacts match or "
                "unsupported_interface when the Eitaa interface is not recognized."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Contact name, username or phone number.",
                        "x-max-length": 200,
                    }
                },
                "required": ["query"],
            },
            handler=eitaa_web.eitaa_web_search_contact,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="eitaa_web_open_conversation",
            description="Open the conversation with a resolved Eitaa Web contact.",
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Contact name, username or phone number.",
                        "x-max-length": 200,
                    }
                },
                "required": ["contact"],
            },
            handler=eitaa_web.eitaa_web_open_conversation,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="eitaa_web_read_recent",
            description=(
                "Read the last visible messages of an Eitaa Web conversation, optionally "
                "opening the contact first."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Optional contact to open before reading.",
                        "x-max-length": 200,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "How many recent messages to return (default 10).",
                        "default": 10,
                        "x-min": 1,
                        "x-max": 50,
                    },
                },
                "required": [],
            },
            handler=eitaa_web.eitaa_web_read_recent,
            risk=Risk.LOW,
            timeout_s=40.0,
        ),
        ToolSpec(
            name="eitaa_web_prepare_message",
            description=(
                "Write the exact message into the Eitaa Web composer WITHOUT sending it."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Contact name, username or phone number.",
                        "x-max-length": 200,
                    },
                    "message": _EXACT_TEXT_PROPERTY,
                    "allow_group": {
                        "type": "boolean",
                        "description": (
                            "True only when the user explicitly asked to message a group "
                            "or channel."
                        ),
                        "default": False,
                    },
                },
                "required": ["contact", "message"],
            },
            handler=eitaa_web.eitaa_web_prepare_message,
            risk=Risk.LOW,
            timeout_s=45.0,
        ),
        ToolSpec(
            name="eitaa_web_send_message",
            description=(
                "Send a message to an Eitaa Web contact. HIGH risk: requires explicit user "
                "confirmation via /confirm ID and verifies the message appears in the "
                "conversation after sending."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "string",
                        "description": "Contact name, username or phone number.",
                        "x-max-length": 200,
                    },
                    "message": _EXACT_TEXT_PROPERTY,
                    "allow_group": {
                        "type": "boolean",
                        "description": (
                            "True only when the user explicitly asked to message a group "
                            "or channel."
                        ),
                        "default": False,
                    },
                },
                "required": ["contact", "message"],
            },
            handler=eitaa_web.eitaa_web_send_message,
            risk=Risk.HIGH,
            timeout_s=60.0,
            requires_confirmation=True,
            confirmation_preview=eitaa_web.eitaa_send_preview,
        ),
    ]


SPECS: list[ToolSpec] = tool_specs()

SPEC_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in SPECS}
