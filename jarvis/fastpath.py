"""The exact-text fast path.

For a plain "write/type/بنویس ..." request the text must never pass through the model's
tokenizer, so this shortcut sends it straight to the typing tool.

The previous implementation captured everything to the end of the line:

    "write hello and press enter"  ->  typed "hello and press enter"

This parser keeps the user's text verbatim and removes only a *trailing* instruction to
press Enter, reporting it separately as ``press_enter``. It also only ever consumes the
separator after the verb, so interior and trailing spaces inside the text survive.

Deliberately limited: the shortcut only types into the currently focused window. It does
not open applications, and it does not try to interpret multi-step requests - those go
to the agent, where the model can plan against real tool results.
"""

from __future__ import annotations

import re
from typing import Any

# Verbs that introduce "type this text". Anchored at the start of the message so that a
# sentence like "open chrome and write a note" is handled by the agent, not here.
_VERB_PREFIX = r"^\s*(?:type|write|enter|بنویس|بنویسش|تایپ\s*کن|وارد\s*کن|تایپ)\b[ \t]+"

_COMMAND_PATTERN = re.compile(_VERB_PREFIX + r"(?P<text>.*)$", re.IGNORECASE | re.DOTALL)

# A trailing "and press enter" / "و اینتر رو بزن" is an instruction, not text.
# The instruction must be preceded by a separator: without it, a word that merely
# ends in "enter" or "return" ("write center", "write myreturn") lost its suffix.
_TRAILING_ENTER_PATTERN = re.compile(
    r"[ \t,،]+(?:and[ \t]+|و[ \t]+)?"
    r"(?:press[ \t]+|فشار[ \t]+بده[ \t]+)?"
    r"(?:the[ \t]+)?(?:enter|return|اینتر)"
    r"(?:[ \t]+key)?"
    r"(?:[ \t]*(?:رو)?[ \t]*(?:بزن|بزنش|بزنید|press))?"
    r"[ \t]*$",
    re.IGNORECASE,
)

_MIN_TEXT_LENGTH = 1


def extract_trailing_enter(text: str) -> tuple[str, bool]:
    """Split a trailing Enter instruction off the text, leaving the text intact."""

    match = _TRAILING_ENTER_PATTERN.search(text)
    if not match:
        return text, False

    stripped = text[: match.start()]
    if not stripped.strip():
        # The message was only an instruction ("press enter"); nothing to type.
        return text, False

    return stripped, True


# Requests that start with "write" but are clearly about composing a message to a
# recipient (or explicitly asking NOT to send) must never be typed into whatever
# window happens to be focused; they belong to the messaging agent tools.
_MESSAGING_REQUEST = re.compile(
    r"(?:\bsaved\s+messages\b|\bmessage\s+to\b|\bdo\s+not\s+send\b|\bdon'?t\s+send\b"
    r"|\bwithout\s+sending\b|\b(?:پیام|مسیج)\b[\s\S]{0,40}(?:نفرست|نویس)"
    r"|\bبه\s+[^\n]{1,40}\s+پیام\s+(?:بنویس|بده))",
    re.IGNORECASE,
)


def parse_direct_typing_command(user_input: str) -> dict[str, Any] | None:
    """Return ``{"text": ..., "press_enter": bool}`` for a plain typing request."""

    if not user_input:
        return None

    if _MESSAGING_REQUEST.search(user_input):
        return None

    match = _COMMAND_PATTERN.match(user_input)
    if not match:
        return None

    text = match.group("text")

    # Only normalise the transport artefact of line endings; never spaces.
    text = text.rstrip("\r\n")

    text, press_enter = extract_trailing_enter(text)

    if len(text) < _MIN_TEXT_LENGTH or not text.strip():
        return None

    return {"text": text, "press_enter": press_enter}


# ---------------------------------------------------------------------------
# Deterministic command fast path (Phase 3)
#
# Simple, unambiguous commands are mapped to exactly one tool call here and then
# executed through the SAME executor pipeline as the agent (validation, permission
# checks, timeout, verification, logging). Only LOW/MEDIUM tools that never require
# confirmation are included, so the fast path can never execute a sensitive action.
# Anything ambiguous or unknown returns None and goes to the general agent.
# ---------------------------------------------------------------------------

_MAX_FASTPATH_CHARS = 120

_LIST_APPS_PATTERNS = (
    re.compile(
        r"^(?:please\s+)?(?:show(?:\s+me)?(?:\s+all)?|list(?:\s+all)?)\s+"
        r"(?:the\s+)?running\s+(?:applications?|apps?|programs?)\s*[.!]?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:please\s+)?(?:show(?:\s+me)?|list)\s+(?:all\s+)?(?:open\s+)?"
        r"(?:applications?|apps?|programs?)(?:\s+that\s+are\s+running)?\s*[.!]?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:لطفا\s+)?(?:همه\s*ی\s*)?(?:برنامه(?:[\s\u200c]*(?:ها|های|ی))?"
        r"|اپ(?:[\s\u200c]*(?:ها|های|ی))?)\s*(?:در\s*حال\s*اجرا|باز)"
        r"\s*(?:را\s*)?(?:نشان\s*بده|نشون\s*بده|لیست\s*کن|بگو)?\s*[.!؟?]*$",
        re.IGNORECASE,
    ),
)

_APP_STATE_EN = re.compile(
    r"^(?:please\s+)?(?P<verb>minimi[sz]e|maximi[sz]e|restore|switch\s+to|focus)\s+"
    r"(?:the\s+)?(?P<app>[A-Za-z0-9][A-Za-z0-9 ._+\-]{0,38}?)"
    r"(?:\s+(?:window|app|application))?\s*[.!]?$",
    re.IGNORECASE,
)

_APP_STATE_FA = re.compile(
    r"^(?:لطفا\s+)?(?:پنجره(?:[\s\u200c]*ی)?\s+)?(?P<app>[^\s،,.;؛!?]"
    r"[^،,.;؛!?]{0,38}?)\s+را\s+(?P<verb>کوچک|بزرگ|بازگردان|بازگردون|"
    r"به\s*حالت\s*عادی\s*برگردان|سوییچ|فعال)\s*(?:کن|بکن)\s*[.!؟?]*$",
    re.IGNORECASE,
)

_TAB_LIST_PATTERNS = (
    re.compile(
        r"^(?:please\s+)?(?:show(?:\s+me)?|list(?:\s+all)?)\s+(?:the\s+)?"
        r"(?:open\s+)?(?:browser\s+)?tabs?\s*[.!]?$",
        re.IGNORECASE,
    ),
    re.compile(r"^what\s+tabs?\s+are\s+open\s*\??$", re.IGNORECASE),
    re.compile(
        r"^(?:لطفا\s+)?(?:(?:همه\s*ی\s*)?تب(?:[\s\u200c]*(?:ها|های|ی))"
        r"(?:\s*مرورگر)?\s*(?:را\s*)?(?:نشان\s*بده|نشون\s*بده|لیست\s*کن)?"
        r"|لیست\s*تب(?:[\s\u200c]*(?:ها|های|ی))?(?:\s*مرورگر)?)"
        r"\s*[.!؟?]*$",
        re.IGNORECASE,
    ),
)

_MOUSE_POSITION_PATTERNS = (
    re.compile(
        r"^(?:please\s+)?(?:get|show|read|what(?:'s|\s+is))\s+(?:the\s+|my\s+)?"
        r"(?:mouse|cursor)(?:\s+position|\s+location)?\s*\??$",
        re.IGNORECASE,
    ),
    re.compile(r"^where\s+is\s+the\s+(?:mouse|cursor)\s*\??$", re.IGNORECASE),
    re.compile(
        r"^(?:لطفا\s+)?(?:موقعیت|مکان)\s+(?:موس|ماوس)\s*(?:را\s*)?"
        r"(?:نشان\s*بده|بگو)?\s*[.!؟?]*$",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:موس|ماوس)\s*کجاست\s*[؟?]*$", re.IGNORECASE),
)

_SCREENSHOT_PATTERNS = (
    re.compile(r"^(?:please\s+)?(?:take\s+)?(?:a\s+)?screen\s*shot\s*[.!]?$", re.IGNORECASE),
    re.compile(
        r"^(?:لطفا\s+)?(?:از\s+صفحه(?:[\s\u200c]*ی)?\s*)?"
        r"(?:اسکرین[\s\u200c]*شات|عکس\s+از\s+صفحه)\s*(?:بگیر|بساز|بنداز)?\s*[.!؟?]*$",
        re.IGNORECASE,
    ),
)

_VERB_TOOLS = {
    "minimize": "minimize_app",
    "minimise": "minimize_app",
    "maximize": "maximize_app",
    "maximise": "maximize_app",
    "restore": "restore_app",
    "switch to": "switch_to_app",
    "focus": "switch_to_app",
    "کوچک": "minimize_app",
    "بزرگ": "maximize_app",
    "بازگردان": "restore_app",
    "بازگردون": "restore_app",
    "سوییچ": "switch_to_app",
    "فعال": "switch_to_app",
}


def _canonical_app(raw: str) -> str | None:
    """Only known applications enter the fast path; unknown names go to the agent."""

    candidate = (raw or "").strip()
    if not candidate or len(candidate) > 40:
        return None
    if re.search(r"[،,;؛]|\band\b|\bthen\b|\bو\b", candidate, re.IGNORECASE):
        return None
    try:
        from jarvis.core.windows import resolve_app_key

        return resolve_app_key(candidate)
    except Exception:
        return None


def _verb_tool(verb: str) -> str | None:
    key = re.sub(r"\s+", " ", (verb or "").strip().lower())
    if key in _VERB_TOOLS:
        return _VERB_TOOLS[key]
    if "برگردان" in key:
        return "restore_app"
    return None


def parse_command(user_input: str) -> dict[str, Any] | None:
    """Map a short, unambiguous command to one tool call.

    Returns ``{"tool": name, "args": {...}}`` or ``None``. Never returns a tool
    that requires confirmation or that is HIGH risk.
    """

    if not user_input:
        return None
    text = user_input.strip()
    if not text or len(text) > _MAX_FASTPATH_CHARS:
        return None

    for pattern in _LIST_APPS_PATTERNS:
        if pattern.match(text):
            return {"tool": "list_applications", "args": {}}

    for pattern in _TAB_LIST_PATTERNS:
        if pattern.match(text):
            return {"tool": "browser_list_tabs", "args": {}}

    for pattern in _MOUSE_POSITION_PATTERNS:
        if pattern.match(text):
            return {"tool": "get_mouse_position", "args": {}}

    for pattern in _SCREENSHOT_PATTERNS:
        if pattern.match(text):
            return {"tool": "take_screenshot", "args": {}}

    match = _APP_STATE_EN.match(text)
    if match:
        tool = _verb_tool(match.group("verb"))
        app = _canonical_app(match.group("app"))
        if tool and app:
            return {"tool": tool, "args": {"app": app}}

    match = _APP_STATE_FA.match(text)
    if match:
        tool = _verb_tool(match.group("verb"))
        app = _canonical_app(match.group("app"))
        if tool and app:
            return {"tool": tool, "args": {"app": app}}

    return None
