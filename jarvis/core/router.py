"""Deterministic tool routing (Phase 3).

Sending all 52 tool schemas to the local model for every request costs prompt
processing and generation time. This module classifies a request into a small,
reliable category with lightweight regexes (no second model call) and returns only
the tool schemas that category needs.

Rules:

* Every rule is anchored to explicit keywords; when the request is ambiguous or
  contains several steps, it falls back to ``general`` with ALL tools, exactly like
  before. A fallback is always safe.
* Multi-step requests are detected first and never receive a narrowed tool list, so
  planning flexibility is preserved.
* The router never executes anything and never bypasses validation, permissions,
  confirmations or verification. It only chooses which schemas are advertised.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

# ---------------------------------------------------------------------------
# Categories and their tool sets
# ---------------------------------------------------------------------------

_APPS_TOOLS = (
    "list_applications",
    "find_application",
    "switch_to_app",
    "minimize_app",
    "maximize_app",
    "restore_app",
    "open_app",
    "close_app",
    "close_app_window",
    "close_multiple_apps",
    "force_kill_app",
)

_SYSTEM_TOOLS = (
    "list_applications",
    "find_application",
    "get_processes",
    "get_mouse_position",
    "take_screenshot",
)

_COMPUTER_TOOLS = (
    "type_text",
    "open_app_and_type",
    "chrome_new_tab_type",
    "click_mouse",
    "move_mouse",
    "get_mouse_position",
    "press_key",
    "hotkey",
    "take_screenshot",
)

_TABS_TOOLS = (
    "browser_list_tabs",
    "browser_get_active_tab",
    "browser_new_tab",
    "browser_close_current_tab",
    "browser_close_tab",
    "browser_switch_tab",
    "browser_duplicate_tab",
    "browser_get_page_title",
    "browser_get_current_url",
)

_NAVIGATION_TOOLS = (
    "browser_open_url",
    "browser_open_multiple_urls",
    "browser_new_tab",
    "browser_list_tabs",
    "browser_get_active_tab",
    "browser_get_page_title",
    "browser_get_current_url",
    "browser_get_page_text",
    "browser_wait_for_navigation",
)

_GOOGLE_TOOLS = (
    "browser_search_google",
    "browser_open_search_result",
    "browser_open_search_results",
    "browser_open_search_result_by_title",
    "browser_open_url",
    "browser_list_tabs",
    "browser_get_page_title",
    "browser_get_current_url",
)

_TELEGRAM_WEB_TOOLS = (
    "telegram_web_open",
    "telegram_web_status",
    "telegram_web_search_contact",
    "telegram_web_open_conversation",
    "telegram_web_read_recent",
    "telegram_web_prepare_message",
    "telegram_web_send_message",
)

_EITAA_WEB_TOOLS = (
    "eitaa_web_open",
    "eitaa_web_status",
    "eitaa_web_search_contact",
    "eitaa_web_open_conversation",
    "eitaa_web_read_recent",
    "eitaa_web_prepare_message",
    "eitaa_web_send_message",
)

_MESSAGING_TOOLS = _TELEGRAM_WEB_TOOLS + tuple(
    name for name in _EITAA_WEB_TOOLS if name not in _TELEGRAM_WEB_TOOLS
)

CATEGORY_TOOLS: dict[str, tuple[str, ...]] = {
    "apps": _APPS_TOOLS,
    "system_info": _SYSTEM_TOOLS,
    "computer": _COMPUTER_TOOLS,
    "browser_tabs": _TABS_TOOLS + ("browser_search_google", "browser_close_tab"),
    "browser_navigation": _NAVIGATION_TOOLS,
    "google_search": _GOOGLE_TOOLS,
    "telegram_web": _TELEGRAM_WEB_TOOLS,
    "eitaa_web": _EITAA_WEB_TOOLS,
    "messaging": _MESSAGING_TOOLS,
}

# Tools whose successful single-step result is already the complete answer, so the
# agent does not need one more model round trip just to phrase a success message.
# Typing tools, conversation search and message sending are deliberately excluded:
# typing cannot be verified from outside, search is usually followed by a send, and
# sending always goes through confirmation.
TERMINAL_TOOLS: frozenset[str] = frozenset(
    {
        "list_applications",
        "find_application",
        "switch_to_app",
        "minimize_app",
        "maximize_app",
        "restore_app",
        "open_app",
        "get_processes",
        "get_mouse_position",
        "take_screenshot",
        "click_mouse",
        "move_mouse",
        "press_key",
        "hotkey",
        "browser_open_url",
        "browser_open_multiple_urls",
        "browser_search_google",
        "browser_open_search_result",
        "browser_open_search_results",
        "browser_open_search_result_by_title",
        "browser_list_tabs",
        "browser_get_active_tab",
        "browser_new_tab",
        "browser_duplicate_tab",
        "browser_get_page_title",
        "browser_get_current_url",
        "browser_get_page_text",
        "browser_wait_for_navigation",
        "telegram_web_open",
        "telegram_web_status",
        "telegram_web_open_conversation",
        "telegram_web_read_recent",
        "telegram_web_prepare_message",
        "eitaa_web_open",
        "eitaa_web_status",
        "eitaa_web_open_conversation",
        "eitaa_web_read_recent",
        "eitaa_web_prepare_message",
    }
)


@dataclass(frozen=True)
class RouteDecision:
    category: str = "general"
    tools: tuple[str, ...] | None = None  # None means every registered tool
    specific: bool = False  # True only for a confident, narrowed classification
    single_step: bool = False  # True only for one clear action


GENERAL = RouteDecision(category="general", tools=None, specific=False, single_step=False)


# ---------------------------------------------------------------------------
# Multi-step detection (routing must stay permissive for planning tasks)
# ---------------------------------------------------------------------------

_MULTI_STEP = re.compile(
    r"(?:\bthen\b|\bafter\s+that\b|\bafterwards\b|\bnext\b"
    r"|سپس|بعد\s+از\s+(?:آن|اون)|و\s+بعد|و\s+سپس"
    r"|\band\s+(?:then\s+)?(?:open|close|type|write|click|press|search|switch"
    r"|minimi[sz]e|maximi[sz]e|restore|read|send|scroll|go|navigate|show|list)\b"
    r"|,\s*(?:and\s+)?(?:open|close|search|type|write|click|switch|minimi[sz]e"
    r"|maximi[sz]e|restore|send|list)\b"
    r"|[،;؛]\s*(?:و\s*)?(?:سپس|بعد)?\s*(?:باز|ببند|بزن|بنویس|برو|جستجو|سوییچ"
    r"|کوچک|بزرگ|نشان|بفرست|لیست)"
    r"|\sو\s+(?:[^\s]+\s+){0,4}(?:باز\s*کن|ببند|بزن|بنویس|برو|جستجو|سوییچ"
    r"|کوچک\s*کن|بزرگ\s*کن|نشان\s*بده|بفرست|باز\s*کنی))",
    re.IGNORECASE,
)

_EITAA = re.compile(r"(?<!\w)(?:eitaa|ایتا)(?!\w)", re.IGNORECASE)
_TELEGRAM_WEB = re.compile(
    r"(telegram\s*web|تلگرام\s*وب|saved\s+messages|پیام(?:‌|\s)*ذخیره)", re.IGNORECASE
)
_MESSAGING = re.compile(
    r"(\b(?:send|write|compose)\b.{0,40}\bmessage\b|\bmessage\b.{0,30}\bto\b"
    r"|\bsend\b.{0,25}\b(?:to|contact)\b|(?:پیام|مسیج))",
    re.IGNORECASE,
)
_CONTACT = re.compile(r"(\bcontact\b|\bcontacts\b|مخاطب)", re.IGNORECASE)
_SEARCH_INTENT = re.compile(
    r"(\bgoogle\b|گوگل|\bsearch\b|\bsearching\b|جستجو|جست\s*و\s*جو|سرچ)", re.IGNORECASE
)
_TAB_TOKEN = re.compile(r"(?<!\w)(?:tabs?|تب|تب‌ها|تبها|تب‌های|تبهای)(?!\w)", re.IGNORECASE)
_URL_NAV = re.compile(
    r"(https?://|\b(?:open|go\s+to|navigate\s+to|visit)\b.{0,20}\b(?:url|website"
    r"|web\s*page|site|link)\b|(?:سایت|وب\s*سایت|وبسایت|آدرس|لینک))",
    re.IGNORECASE,
)
_SYSTEM_INFO = re.compile(
    r"(running\s+(?:applications?|apps?|programs?|processes)"
    r"|list\s+(?:the\s+|all\s+)?(?:applications?|apps?|programs?|processes)"
    r"|(?:applications?|apps?|programs?)\b.{0,25}\brunning"
    r"|process\s+list|mouse\s+position|position\s+of\s+the\s+mouse"
    r"|where\s+is\s+the\s+(?:mouse|cursor)|screen\s*shot"
    r"|(?:برنامه|اپ).{0,30}(?:در\s*حال\s*اجرا|باز)|فرآیند|موقعیت\s+مو(?:س|سی)"
    r"|اسکرین\s*[\u200c ]?\s*شات)",
    re.IGNORECASE,
)
_APPS_ACTION = re.compile(
    r"(\b(?:minimi[sz]e|maximi[sz]e|restore|switch\s+to|focus|close|launch)\b"
    r"|\bopen\s+(?:the\s+)?(?:app|application|program|window|[a-z0-9_.\-]+\.exe"
    r"|notepad|chrome|firefox|edge|calculator|calc|spotify|vscode|vs\s+code"
    r"|word|excel|powerpoint|cmd|terminal|explorer|settings)\b"
    r"|را\s*(?:ببند|باز\s*کن|کوچک|بزرگ|سوییچ|فعال)"
    r"|(?:کوچک|بزرگ|بازگردان|سوییچ|فعال)\s*(?:کن|بکن))",
    re.IGNORECASE,
)
_KNOWN_APP = re.compile(
    r"(?<!\w)(?:notepad|chrome|firefox|edge|calculator|calc|spotify|vscode"
    r"|vs\s*code|word|excel|powerpoint|explorer|settings|نوت\s*پد|نوت‌پد|کروم"
    r"|فایرفاکس|ماشین\s*حساب|دفترچه\s*یادداشت)(?!\w)",
    re.IGNORECASE,
)
_COMPUTER_ACTION = re.compile(
    r"(\b(?:type|write|click|hotkey|press|key|mouse|cursor|scroll)\b"
    r"|بنویس|تایپ|کلیک|موس|ماوس|کلید|فشار)",
    re.IGNORECASE,
)
_OPEN_APP = re.compile(r"(\bopen\b|\bباز\s*کن\b)", re.IGNORECASE)


def is_multi_step(text: str) -> bool:
    return bool(text and _MULTI_STEP.search(text))


def classify_request(text: str) -> RouteDecision:
    """Deterministically classify a request. Ambiguity returns ``GENERAL``."""

    raw = (text or "").strip()
    if not raw:
        return GENERAL
    lowered = raw.lower()

    if is_multi_step(lowered):
        return RouteDecision(category="workflow", tools=None, specific=False, single_step=False)

    if _EITAA.search(lowered):
        return RouteDecision("eitaa_web", CATEGORY_TOOLS["eitaa_web"], True, True)
    if _TELEGRAM_WEB.search(lowered):
        return RouteDecision("telegram_web", CATEGORY_TOOLS["telegram_web"], True, True)
    if _MESSAGING.search(lowered) or _CONTACT.search(lowered):
        return RouteDecision("messaging", CATEGORY_TOOLS["messaging"], True, True)
    if _SEARCH_INTENT.search(lowered):
        return RouteDecision("google_search", CATEGORY_TOOLS["google_search"], True, True)
    if _TAB_TOKEN.search(lowered):
        return RouteDecision("browser_tabs", CATEGORY_TOOLS["browser_tabs"], True, True)
    if _URL_NAV.search(lowered):
        return RouteDecision(
            "browser_navigation", CATEGORY_TOOLS["browser_navigation"], True, True
        )
    if _SYSTEM_INFO.search(lowered):
        return RouteDecision("system_info", CATEGORY_TOOLS["system_info"], True, True)
    if _APPS_ACTION.search(lowered) or (
        _OPEN_APP.search(lowered) and _KNOWN_APP.search(lowered)
    ):
        return RouteDecision("apps", CATEGORY_TOOLS["apps"], True, True)
    if _COMPUTER_ACTION.search(lowered):
        return RouteDecision("computer", CATEGORY_TOOLS["computer"], True, True)
    return GENERAL


def resolve_tool_schemas(
    decision: RouteDecision,
    schemas_by_name: Mapping[str, dict],
) -> tuple[list[dict], RouteDecision]:
    """Pick tool schemas for a decision, falling back safely to every tool.

    Returns ``(schemas, effective_decision)``. When the routed tool set does not
    intersect the registered tools (for example a test executor with one tool), the
    effective decision is downgraded to ``general`` so no optimisation assumes a
    narrowed set.
    """

    if not decision.specific or decision.tools is None:
        return list(schemas_by_name.values()), decision

    selected = [
        schemas_by_name[name] for name in decision.tools if name in schemas_by_name
    ]
    if not selected:
        return list(schemas_by_name.values()), GENERAL
    return selected, decision
