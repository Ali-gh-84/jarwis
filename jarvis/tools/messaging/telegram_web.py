"""Telegram Web adapter (the user's authorized browser session).

This is separate from the Telegram Bot API transport in ``jarvis/telegram_bot.py``.
The bot remains the control and confirmation interface; this adapter operates
Telegram Web inside the dedicated automation Chrome profile.

Selectors target the Telegram Web K/A layouts. Telegram changes its DOM from time
to time, so interface detection is explicit: when the expected elements cannot be
found the tools return ``unsupported_interface`` instead of clicking blindly. The
manual verification checklist in JARVIS_PHASE2_REPORT.md covers live validation.
"""

from __future__ import annotations

from jarvis.core.result import ToolResult
from jarvis.tools.messaging import base
from jarvis.tools.messaging.base import MessengerSpec

SPEC = MessengerSpec(
    key="telegram_web",
    tool_prefix="telegram_web",
    display_name="Telegram Web",
    url="https://web.telegram.org/k/",
    origin_hosts=("web.telegram.org",),
    main_selectors=(
        ".chatlist",
        ".sidebar-left",
        "#column-left",
        ".tabs-container",
        ".chat-list",
        "button[aria-label*='New Message']",
    ),
    login_selectors=(
        "input[type='tel']",
        "input[name='phone_number']",
        "#auth-phone-number-form",
        "form[action*='login']",
        ".login",
    ),
    search_selectors=(
        "#telegram-search-input",
        ".input-search-input input",
        ".input-search input",
        ".sidebar-header input",
        "input[placeholder*='Search']",
        "input[placeholder*='جستجو']",
    ),
    chat_item_selectors=(
        ".chatlist-chat",
        "a.chatlist-chat",
        ".chatlist .row",
        ".ChatInfo",
        "[data-peer-id]",
        ".chat-list .chat",
    ),
    message_selectors=(
        ".bubble .message",
        ".bubbles .message",
        ".message .text-content",
        ".bubble-content .message",
        ".Message .text-content",
    ),
    header_selectors=(
        ".chat-info .peer-title",
        ".chat .top .peer-title",
        ".ChatHeader .title",
        ".chat-header .title",
        ".topbar .title",
        "header .peer-title",
    ),
    composer_selectors=(
        ".input-message-input",
        ".composer_rich_textarea",
        "[contenteditable='true'].input-message-input",
        ".new-message-wrapper [contenteditable='true']",
        "#editable-message-text",
    ),
    send_selectors=(
        ".btn-send",
        ".new-message-wrapper .btn-circle",
        "button[aria-label*='Send']",
        "button.send",
        ".send",
    ),
)


def telegram_web_open() -> ToolResult:
    return base.open_web(SPEC)


def telegram_web_status() -> ToolResult:
    return base.status(SPEC)


def telegram_web_search_contact(query: str) -> ToolResult:
    return base.search_contact(SPEC, query)


def telegram_web_open_conversation(contact: str) -> ToolResult:
    return base.open_conversation(SPEC, contact)


def telegram_web_read_recent(contact: str | None = None, limit: int = 10) -> ToolResult:
    return base.read_recent(SPEC, contact=contact, limit=limit)


def telegram_web_prepare_message(
    contact: str, message: str, allow_group: bool = False
) -> ToolResult:
    return base.prepare_message(SPEC, contact, message, allow_group=allow_group)


def telegram_web_send_message(
    contact: str, message: str, allow_group: bool = False
) -> ToolResult:
    return base.send_message(SPEC, contact, message, allow_group=allow_group)


def telegram_send_preview(args: dict) -> str:
    return base.send_message_preview(
        str(args.get("contact") or ""),
        str(args.get("message") or ""),
        bool(args.get("allow_group", False)),
    )
