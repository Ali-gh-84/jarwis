"""Browser tab management tools."""

from __future__ import annotations

import time
from typing import Any

from jarvis.config.settings import get_settings
from jarvis.core.errors import ToolExecutionError
from jarvis.core.result import ToolResult
from jarvis.tools.browser import manager as browser_manager
from jarvis.tools.browser.cdp import BrowserError
from jarvis.tools.browser.manager import PageInfo


def _tab_list(manager: browser_manager.BrowserManager) -> list[dict[str, Any]]:
    pages = manager.pages()
    active = None
    for page in pages:
        if manager.is_visible(page):
            active = page.id
            break
    if active is None and pages:
        active = pages[0].id
    return [
        {
            "index": index,
            "id": page.id,
            "title": page.title,
            "url": page.url,
            "active": page.id == active,
        }
        for index, page in enumerate(pages, start=1)
    ]


def browser_list_tabs() -> ToolResult:
    action = "browser_list_tabs"
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        tabs = _tab_list(manager)
    except BrowserError as exc:
        return ToolResult.fail(action, f"لیست تب‌ها خوانده نشد: {exc.message}",
                               error_code=exc.code)

    if not tabs:
        return ToolResult.fail(action, "هیچ تبی باز نیست.", error_code="no_tabs")
    summary = ", ".join(f"{tab['index']}. {tab['title'] or tab['url']}" for tab in tabs[:5])
    return ToolResult.ok(
        action,
        f"{len(tabs)} تب باز است: {summary}",
        data={"count": len(tabs), "tabs": tabs},
        verified=True,
    )


def browser_get_active_tab() -> ToolResult:
    action = "browser_get_active_tab"
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        page = manager.active_page()
    except BrowserError as exc:
        return ToolResult.fail(action, f"تب فعال خوانده نشد: {exc.message}",
                               error_code=exc.code)
    return ToolResult.ok(
        action,
        f"تب فعال: «{page.title or page.url}»",
        data={"id": page.id, "title": page.title, "url": page.url},
        verified=True,
    )


def _resolve_target(
    manager: browser_manager.BrowserManager,
    *,
    tab_id: str | None = None,
    index: int | None = None,
    title: str | None = None,
    url: str | None = None,
) -> tuple[PageInfo | None, list[dict[str, Any]], str | None]:
    """Resolve exactly one tab from the selectors, or return candidates."""

    tabs = _tab_list(manager)
    pages = {item.id: item for item in manager.pages()}

    if tab_id:
        matches = [tab for tab in tabs if tab["id"] == tab_id or tab["id"].startswith(tab_id)]
    elif index is not None:
        matches = [tab for tab in tabs if tab["index"] == int(index)]
    else:
        matches = list(tabs)
        if title:
            needle = title.strip().lower()
            matches = [tab for tab in matches if needle in str(tab["title"]).lower()]
        if url:
            needle = url.strip().lower()
            matches = [tab for tab in matches if needle in str(tab["url"]).lower()]

    if not matches:
        return None, [], "tab_not_found"
    if len(matches) > 1:
        return None, matches, "ambiguous_target"
    page = pages.get(matches[0]["id"])
    if page is None:
        return None, matches, "tab_not_found"
    return page, [], None


def browser_new_tab(url: str | None = None) -> ToolResult:
    action = "browser_new_tab"
    manager = browser_manager.get_browser_manager()
    from jarvis.tools.browser.navigation import UrlError, validate_url

    target = "about:blank"
    if url:
        try:
            target = validate_url(url)
        except UrlError as exc:
            return ToolResult.fail(action, str(exc), error_code="invalid_url", data={"url": url})

    try:
        manager.ensure_running()
        page = manager.new_tab("about:blank")
        if target != "about:blank":
            manager.navigate(page, target)
        info = manager.page_info(page)
    except BrowserError as exc:
        return ToolResult.fail(action, f"تب جدید باز نشد: {exc.message}", error_code=exc.code)

    return ToolResult.ok(
        action,
        f"تب جدید باز شد: «{info['title'] or target}»",
        data={"id": page.id, "title": info["title"], "url": info["url"]},
        verified=True,
    )


def browser_duplicate_tab(
    tab_id: str | None = None, index: int | None = None
) -> ToolResult:
    action = "browser_duplicate_tab"
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        if tab_id is None and index is None:
            source = manager.active_page()
        else:
            source, candidates, error = _resolve_target(
                manager, tab_id=tab_id, index=index
            )
            if error == "ambiguous_target":
                return ToolResult.fail(
                    action,
                    "بیش از یک تب مطابقت داشت؛ مشخص کنید کدام تب کپی شود.",
                    error_code="ambiguous_target",
                    data={"candidates": candidates},
                )
            if source is None:
                return ToolResult.fail(
                    action, "تب مبدأ پیدا نشد.", error_code=error or "tab_not_found"
                )

        info = manager.page_info(source)
        target_url = str(info.get("url") or source.url or "about:blank")
        page = manager.new_tab("about:blank")
        if target_url and target_url != "about:blank":
            manager.navigate(page, target_url)
        new_info = manager.page_info(page)
    except BrowserError as exc:
        return ToolResult.fail(action, f"کپی تب ناموفق بود: {exc.message}", error_code=exc.code)

    return ToolResult.ok(
        action,
        f"تب کپی شد: «{new_info['title'] or target_url}»",
        data={"id": page.id, "title": new_info["title"], "url": new_info["url"],
              "source_id": source.id},
        verified=True,
    )


def browser_close_current_tab() -> ToolResult:
    action = "browser_close_current_tab"
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        page = manager.active_page()
        info = manager.page_info(page)
        manager.close_tab(page.id)
    except BrowserError as exc:
        return ToolResult.fail(action, f"بستن تب فعلی ناموفق بود: {exc.message}",
                               error_code=exc.code)

    return ToolResult.ok(
        action,
        f"تب «{info['title'] or page.url}» بسته شد.",
        data={"closed": {"id": page.id, "title": info["title"], "url": info["url"]}},
        verified=True,
    )


def browser_close_tab(
    tab_id: str | None = None,
    index: int | None = None,
    title: str | None = None,
    url: str | None = None,
) -> ToolResult:
    action = "browser_close_tab"
    if not any(item is not None for item in (tab_id, index, title, url)):
        return ToolResult.fail(
            action,
            "برای بستن تب باید شناسه، شماره، عنوان یا آدرس آن مشخص شود.",
            error_code="invalid_arguments",
        )
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        page, candidates, error = _resolve_target(
            manager, tab_id=tab_id, index=index, title=title, url=url
        )
        if error == "ambiguous_target":
            return ToolResult.fail(
                action,
                "بیش از یک تب مطابقت داشت؛ مشخص کنید کدام تب بسته شود.",
                error_code="ambiguous_target",
                data={"candidates": candidates},
            )
        if page is None:
            return ToolResult.fail(action, "تب مورد نظر پیدا نشد.", error_code="tab_not_found")
        info = manager.page_info(page)
        manager.close_tab(page.id)
    except BrowserError as exc:
        return ToolResult.fail(action, f"بستن تب ناموفق بود: {exc.message}", error_code=exc.code)

    return ToolResult.ok(
        action,
        f"تب «{info['title'] or page.url}» بسته شد.",
        data={"closed": {"id": page.id, "title": info["title"], "url": info["url"]}},
        verified=True,
    )


def close_tab_preview(args: dict[str, Any]) -> str:
    parts = []
    for key in ("tab_id", "index", "title", "url"):
        if args.get(key) is not None:
            parts.append(f"{key}: {args[key]}")
    return "Close browser tab:\n" + ("\n".join(parts) if parts else "(unspecified)")


def browser_switch_tab(
    tab_id: str | None = None,
    index: int | None = None,
    title: str | None = None,
    url: str | None = None,
) -> ToolResult:
    action = "browser_switch_tab"
    if not any(item is not None for item in (tab_id, index, title, url)):
        return ToolResult.fail(
            action,
            "برای سوییچ باید شناسه، شماره، عنوان یا آدرس تب مشخص شود.",
            error_code="invalid_arguments",
        )
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        page, candidates, error = _resolve_target(
            manager, tab_id=tab_id, index=index, title=title, url=url
        )
        if error == "ambiguous_target":
            return ToolResult.fail(
                action,
                "بیش از یک تب مطابقت داشت؛ مشخص کنید کدام تب فعال شود.",
                error_code="ambiguous_target",
                data={"candidates": candidates},
            )
        if page is None:
            return ToolResult.fail(action, "تب مورد نظر پیدا نشد.", error_code="tab_not_found")

        manager.activate_tab(page.id)
        visible = False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if manager.is_visible(page):
                visible = True
                break
            time.sleep(0.1)
        if not visible:
            return ToolResult.fail(
                action,
                "فعال کردن تب تأیید نشد.",
                error_code="tab_activation_failed",
                data={"id": page.id},
            )
        # Make the browser window itself the foreground window (best effort).
        try:
            from jarvis.core import windows as win

            win.focus("chrome")
        except Exception:
            pass
    except BrowserError as exc:
        return ToolResult.fail(action, f"سوییچ تب ناموفق بود: {exc.message}", error_code=exc.code)

    return ToolResult.ok(
        action,
        f"به تب «{page.title or page.url}» سوییچ شد.",
        data={"id": page.id, "title": page.title, "url": page.url},
        verified=True,
    )
