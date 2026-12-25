"""Eitaa Web adapter.

Eitaa Web does not publish a stable public automation interface, so JARVIS uses the
same safe approach as for Telegram Web: operate the user's authorized browser
session through CDP with selector sets that cover the common web client layouts.

Limitations are documented instead of worked around:

* If the login state or the main interface cannot be recognized, every tool returns
  ``unsupported_interface``; nothing is clicked blindly.
* Sending is HIGH risk, requires explicit ``/confirm``, and is verified by reading
  the conversation back. If the DOM does not expose message bubbles, the send result
  is reported as ``message_not_verified`` (never as silently successful).
* No private API is called and no authentication step is bypassed. If Eitaa requires
  login or a CAPTCHA, the user completes it manually in the automation browser.
"""

from __future__ import annotations

from jarvis.core.result import ToolResult
from jarvis.tools.messaging import base
from jarvis.tools.messaging.base import MessengerSpec

SPEC = MessengerSpec(
    key="eitaa_web",
    tool_prefix="eitaa_web",
    display_name="Eitaa Web",
    url="https://web.eitaa.com/",
    origin_hosts=("web.eitaa.com", "eitaa.com"),
    main_selectors=(
        ".chatlist",
        ".chat-list",
        ".chats",
        "#chats",
        ".sidebar",
        ".main-column",
        ".chatlist-chat",
    ),
    login_selectors=(
        "input[type='tel']",
        "input[name='phone']",
        "input[placeholder*='شماره']",
        "form.login",
        ".login",
        "button[type='submit']",
    ),
    search_selectors=(
        "input[placeholder*='جستجو']",
        "input[placeholder*='Search']",
        ".search-input input",
        ".input-search-input input",
        ".chat-search input",
        "input[type='search']",
    ),
    chat_item_selectors=(
        ".chatlist-chat",
        ".chat-list .chat",
        ".chat-item",
        ".conversation",
        "[data-peer-id]",
    ),
    message_selectors=(
        ".bubble .message",
        ".message .text-content",
        ".message-text",
        ".bubble",
        ".message",
    ),
    header_selectors=(
        ".chat-header .title",
        ".peer-title",
        ".chat-info .title",
        ".topbar .title",
        "header .title",
    ),
    composer_selectors=(
        ".input-message-input",
        ".composer textarea",
        "textarea[placeholder]",
        "[contenteditable='true']",
    ),
    send_selectors=(
        ".btn-send",
        ".send-button",
        "button[aria-label*='Send']",
        "button[aria-label*='ارسال']",
        ".send",
    ),
)


def eitaa_web_open() -> ToolResult:
    return base.open_web(SPEC)


def eitaa_web_status() -> ToolResult:
    return base.status(SPEC)


def eitaa_web_search_contact(query: str) -> ToolResult:
    return base.search_contact(SPEC, query)


def eitaa_web_open_conversation(contact: str) -> ToolResult:
    return base.open_conversation(SPEC, contact)


def eitaa_web_read_recent(contact: str | None = None, limit: int = 10) -> ToolResult:
    return base.read_recent(SPEC, contact=contact, limit=limit)


def eitaa_web_prepare_message(
    contact: str, message: str, allow_group: bool = False
) -> ToolResult:
    return base.prepare_message(SPEC, contact, message, allow_group=allow_group)


def eitaa_web_send_message(
    contact: str, message: str, allow_group: bool = False
) -> ToolResult:
    return base.send_message(SPEC, contact, message, allow_group=allow_group)


def eitaa_send_preview(args: dict) -> str:
    return base.send_message_preview(
        str(args.get("contact") or ""),
        str(args.get("message") or ""),
        bool(args.get("allow_group", False)),
    )
