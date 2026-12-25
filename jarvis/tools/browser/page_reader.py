"""Read-only page information tools."""

from __future__ import annotations

import time
from typing import Any

from jarvis.core.result import ToolResult
from jarvis.tools.browser import manager as browser_manager
from jarvis.tools.browser.cdp import BrowserError

MAX_PAGE_TEXT_CHARS = 12000


def _page(manager: browser_manager.BrowserManager, tab_id: str | None):
    manager.ensure_running()
    return manager.current_visible_page(tab_id)


def browser_get_page_title(tab_id: str | None = None) -> ToolResult:
    action = "browser_get_page_title"
    manager = browser_manager.get_browser_manager()
    try:
        page = _page(manager, tab_id)
        title = manager.evaluate(page, "document.title", await_promise=False)
        url = manager.evaluate(page, "location.href", await_promise=False)
    except BrowserError as exc:
        return ToolResult.fail(action, f"عنوان صفحه خوانده نشد: {exc.message}",
                               error_code=exc.code, data={"tab_id": tab_id})
    return ToolResult.ok(
        action,
        f"عنوان صفحه: «{title}»",
        data={"title": str(title or ""), "url": str(url or ""), "tab_id": page.id},
        verified=True,
    )


def browser_get_current_url(tab_id: str | None = None) -> ToolResult:
    action = "browser_get_current_url"
    manager = browser_manager.get_browser_manager()
    try:
        page = _page(manager, tab_id)
        url = manager.evaluate(page, "location.href", await_promise=False)
    except BrowserError as exc:
        return ToolResult.fail(action, f"آدرس صفحه خوانده نشد: {exc.message}",
                               error_code=exc.code, data={"tab_id": tab_id})
    return ToolResult.ok(
        action,
        f"آدرس فعلی: {url}",
        data={"url": str(url or ""), "tab_id": page.id},
        verified=True,
    )


def browser_get_page_text(max_chars: int = 4000, tab_id: str | None = None) -> ToolResult:
    action = "browser_get_page_text"
    limit = max(200, min(int(max_chars), MAX_PAGE_TEXT_CHARS))
    manager = browser_manager.get_browser_manager()
    try:
        page = _page(manager, tab_id)
        text = manager.evaluate(
            page,
            "((document.body && document.body.innerText) || '')",
            await_promise=False,
        )
        url = manager.evaluate(page, "location.href", await_promise=False)
    except BrowserError as exc:
        return ToolResult.fail(action, f"متن صفحه خوانده نشد: {exc.message}",
                               error_code=exc.code, data={"tab_id": tab_id})

    full = str(text or "")
    truncated = len(full) > limit
    shown = full[:limit]
    return ToolResult.ok(
        action,
        f"متن صفحه ({len(full)} کاراکتر) خوانده شد" + (" (بریده‌شده)" if truncated else "."),
        data={
            "url": str(url or ""),
            "tab_id": page.id,
            "text": shown,
            "length": len(full),
            "truncated": truncated,
            "max_chars": limit,
        },
        verified=True,
    )


def browser_wait_for_navigation(
    timeout_s: float = 10.0,
    tab_id: str | None = None,
) -> ToolResult:
    action = "browser_wait_for_navigation"
    timeout = max(1.0, min(float(timeout_s), 60.0))
    manager = browser_manager.get_browser_manager()
    try:
        page = _page(manager, tab_id)
    except BrowserError as exc:
        return ToolResult.fail(action, f"تب پیدا نشد: {exc.message}", error_code=exc.code)

    deadline = time.monotonic() + timeout
    state: Any = None
    while time.monotonic() < deadline:
        try:
            state = manager.evaluate(
                page,
                "({ready: document.readyState, url: location.href, title: document.title})",
                await_promise=False,
                timeout_s=2.0,
            )
        except BrowserError:
            state = None
        if isinstance(state, dict) and state.get("ready") == "complete" and state.get("url"):
            return ToolResult.ok(
                action,
                f"صفحه بارگذاری شد: «{state.get('title') or state.get('url')}»",
                data={
                    "url": str(state.get("url") or ""),
                    "title": str(state.get("title") or ""),
                    "tab_id": page.id,
                },
                verified=True,
            )
        time.sleep(0.2)

    return ToolResult.fail(
        action,
        f"صفحه ظرف {timeout:.0f} ثانیه بارگذاری نشد.",
        error_code="navigation_timeout",
        data={"tab_id": page.id},
    )
