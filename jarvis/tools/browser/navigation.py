"""Browser navigation tools and URL safety checks."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from jarvis.core.result import ToolResult
from jarvis.tools.browser import manager as browser_manager
from jarvis.tools.browser.cdp import BrowserError
from jarvis.tools.browser.manager import PageInfo


class UrlError(ValueError):
    """Raised when a URL is not safe for ordinary website navigation."""


_ALLOWED_SCHEMES = {"http", "https"}


def validate_url(raw: str) -> str:
    """Accept only absolute http/https URLs with a host and no embedded credentials."""

    if not isinstance(raw, str) or not raw.strip():
        raise UrlError("آدرس وب خالی است.")
    value = raw.strip()
    # Reject control characters that could confuse the navigation call.
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise UrlError("آدرس وب شامل کاراکتر غیرمجاز است.")
    try:
        parts = urlsplit(value)
    except Exception as exc:
        raise UrlError(f"آدرس وب نامعتبر است: {exc}") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise UrlError(
            "فقط آدرس‌های http و https مجاز هستند "
            f"(scheme «{scheme or 'none'}» رد شد)."
        )
    if not parts.hostname:
        raise UrlError("آدرس وب نام میزبان (host) ندارد.")
    if parts.username or parts.password:
        raise UrlError("آدرس‌های دارای نام کاربری یا رمز عبور مجاز نیستند.")
    return value


def _load(manager: browser_manager.BrowserManager, url: str, *, new_tab: bool) -> tuple[PageInfo, dict[str, Any]]:
    manager.ensure_running()
    if new_tab:
        page = manager.new_tab("about:blank")
    else:
        try:
            page = manager.active_page()
        except BrowserError:
            page = manager.new_tab("about:blank")

    manager.navigate(page, url)
    info = manager.page_info(page)
    final_url = str(info.get("url") or "")
    if not final_url:
        raise BrowserError("navigation finished without a URL", code="navigation_failed")
    return page, info


def browser_open_url(url: str, new_tab: bool = False) -> ToolResult:
    action = "browser_open_url"
    try:
        target = validate_url(url)
    except UrlError as exc:
        return ToolResult.fail(action, str(exc), error_code="invalid_url", data={"url": url})

    manager = browser_manager.get_browser_manager()
    try:
        page, info = _load(manager, target, new_tab=new_tab)
    except BrowserError as exc:
        return ToolResult.fail(
            action,
            f"باز کردن آدرس ناموفق بود: {exc.message}",
            error_code=exc.code,
            data={"url": target},
        )

    return ToolResult.ok(
        action,
        f"صفحه باز شد: «{info['title'] or info['url']}»",
        data={"url": target, "final_url": info["url"], "title": info["title"],
              "tab_id": page.id, "new_tab": new_tab},
        verified=True,
    )


def browser_open_multiple_urls(urls: list[str]) -> ToolResult:
    action = "browser_open_multiple_urls"
    if not urls:
        return ToolResult.fail(
            action, "هیچ آدرسی برای باز کردن داده نشده است.", error_code="invalid_arguments"
        )
    if len(urls) > 10:
        return ToolResult.fail(
            action, "حداکثر ۱۰ آدرس در یک درخواست مجاز است.", error_code="invalid_arguments"
        )

    validated: list[str] = []
    for raw in urls:
        try:
            validated.append(validate_url(raw))
        except UrlError as exc:
            return ToolResult.fail(
                action,
                f"آدرس نامعتبر «{raw}»: {exc}",
                error_code="invalid_url",
                data={"url": raw},
            )

    manager = browser_manager.get_browser_manager()
    items: list[dict[str, Any]] = []
    failed = 0
    try:
        manager.ensure_running()
        for target in validated:
            try:
                page, info = _load(manager, target, new_tab=True)
                items.append(
                    {
                        "url": target,
                        "final_url": info["url"],
                        "title": info["title"],
                        "tab_id": page.id,
                        "success": True,
                    }
                )
            except BrowserError as exc:
                failed += 1
                items.append(
                    {
                        "url": target,
                        "success": False,
                        "error_code": exc.code,
                        "message": exc.message,
                    }
                )
    except BrowserError as exc:
        return ToolResult.fail(action, f"مرورگر در دسترس نیست: {exc.message}",
                               error_code=exc.code)

    if failed:
        return ToolResult.fail(
            action,
            f"{len(items) - failed} آدرس باز شد، {failed} آدرس ناموفق بود.",
            error_code="navigation_failed",
            data={"items": items, "opened": len(items) - failed, "failed": failed},
        )

    return ToolResult.ok(
        action,
        f"{len(items)} آدرس در تب‌های جداگانه باز شد.",
        data={"items": items, "opened": len(items), "failed": 0},
        verified=True,
    )
