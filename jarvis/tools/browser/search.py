"""Google search and organic result selection through CDP.

Results are always extracted from the *currently displayed* Google results page;
nothing is guessed or cached. Advertisements and Google navigation links are
filtered out. If Google shows a CAPTCHA or consent/block page, the tool stops and
asks for manual intervention; it never tries to bypass it.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote_plus, urlsplit

from jarvis.core.result import ToolResult
from jarvis.tools.browser import manager as browser_manager
from jarvis.tools.browser.cdp import BrowserError
from jarvis.tools.browser.manager import PageInfo
from jarvis.tools.browser.navigation import UrlError, _load, validate_url

# Extract organic results in display order from the current Google results page.
# - prefers the main results container (#search / #rso)
# - skips ads (#tads, [data-text-ad], adurl/aclk links)
# - unwraps Google redirect links (/url?q=...)
# - keeps first occurrence of each URL
EXTRACT_RESULTS_JS = r"""
(() => {
  const out = [];
  const seen = new Set();
  const roots = Array.from(document.querySelectorAll('#search, #rso'));
  const scope = roots.length ? roots : [document];
  const nodes = [];
  for (const root of scope) {
    for (const h3 of root.querySelectorAll('a h3')) nodes.push(h3);
  }
  for (const h3 of nodes) {
    const anchor = h3.closest('a');
    if (!anchor) continue;
    if (anchor.closest('#tads, #bottomads, [data-text-ad], .uEierd, .commercial-unit-desktop-top')) continue;
    let href = anchor.href || '';
    if (!href.startsWith('http')) continue;
    try {
      const url = new URL(href);
      if (url.hostname.includes('google.')) {
        const target = url.searchParams.get('q') || url.searchParams.get('url');
        if (target && /^https?:\/\//i.test(target)) {
          href = target;
        } else {
          continue;
        }
      }
      const finalUrl = new URL(href);
      if (finalUrl.hostname.includes('google.')) continue;
      if (finalUrl.searchParams.has('adurl')) continue;
    } catch (e) {
      continue;
    }
    const title = (h3.innerText || '').trim();
    if (!title) continue;
    if (seen.has(href)) continue;
    seen.add(href);
    out.push({title: title, url: href});
    if (out.length >= 10) break;
  }
  return out;
})()
"""

_CAPTCHA_JS = r"""
(() => {
  const text = ((document.body && document.body.innerText) || '').slice(0, 4000).toLowerCase();
  const hasCaptcha = !!document.querySelector('form#captcha-form, #captcha, iframe[src*="recaptcha"], iframe[src*="hcaptcha"]');
  const blocked = text.includes('unusual traffic') || text.includes('before you continue') ||
    text.includes('captcha') || text.includes('automated queries') ||
    text.includes('verify you are human') || text.includes('sorry/index');
  return {blocked: hasCaptcha || blocked, title: document.title || '', url: location.href || ''};
})()
"""


def detect_captcha(manager: browser_manager.BrowserManager, page: PageInfo) -> str | None:
    """Return a reason string when Google is blocking automation, else None."""

    try:
        current = manager.page_info(page)
    except BrowserError:
        current = {"url": page.url, "title": page.title}
    url = str(current.get("url") or "").lower()
    if "/sorry/" in url or "captcha" in url or "consent.google" in url:
        return "Google showed a verification/consent page"
    try:
        state = manager.evaluate(page, _CAPTCHA_JS, await_promise=False, timeout_s=3.0)
    except BrowserError:
        state = None
    if isinstance(state, dict) and state.get("blocked"):
        return "Google showed a CAPTCHA or automated-traffic warning"
    return None


def extract_results(manager: browser_manager.BrowserManager, page: PageInfo) -> list[dict[str, Any]]:
    value = manager.evaluate(page, EXTRACT_RESULTS_JS, timeout_s=5.0)
    if not isinstance(value, list):
        return []
    results: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title or not url:
            continue
        try:
            validate_url(url)
        except UrlError:
            continue
        results.append({"position": len(results) + 1, "title": title, "url": url})
    return results


def browser_search_google(query: str) -> ToolResult:
    action = "browser_search_google"
    text = (query or "").strip()
    if not text:
        return ToolResult.fail(action, "عبارت جستجو خالی است.", error_code="invalid_arguments")

    manager = browser_manager.get_browser_manager()
    search_url = "https://www.google.com/search?q=" + quote_plus(text) + "&hl=en&num=10"

    try:
        manager.ensure_running()
        page = manager.new_tab("about:blank")
        manager.navigate(page, search_url)
        manager.last_search_tab = page.id

        # Wait until the results container or a CAPTCHA appears.
        manager.wait_for(
            page,
            "!!document.querySelector('#search, #rso, form#captcha-form, #captcha') "
            "|| location.href.includes('/sorry/')",
            timeout_s=manager.settings.browser_search_wait_s,
        )

        reason = detect_captcha(manager, page)
        if reason:
            return ToolResult.fail(
                action,
                f"جستجوی گوگل متوقف شد: {reason}. لطفاً CAPTCHA را خودتان در مرورگر "
                "اتوماسیون حل کنید و دوباره تلاش کنید.",
                error_code="captcha_required",
                data={"url": search_url, "query": text, "tab_id": page.id, "reason": reason},
            )

        results = manager.wait_for(
            page,
            f"(() => {{ const r = {EXTRACT_RESULTS_JS}; return r.length ? r : null; }})()",
            timeout_s=manager.settings.browser_search_wait_s,
        )
        if not results:
            results = extract_results(manager, page)
        info = manager.page_info(page)
    except BrowserError as exc:
        return ToolResult.fail(action, f"جستجوی گوگل ناموفق بود: {exc.message}",
                               error_code=exc.code, data={"query": text})

    ordered: list[dict[str, Any]] = []
    for item in results or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title or not url:
            continue
        try:
            validate_url(url)
        except UrlError:
            continue
        ordered.append({"position": len(ordered) + 1, "title": title, "url": url})
        if len(ordered) >= 10:
            break

    if not ordered:
        return ToolResult.fail(
            action,
            "هیچ نتیجهٔ ارگانیکی در صفحهٔ جستجو پیدا نشد.",
            error_code="no_results",
            data={"query": text, "url": info.get("url"), "tab_id": page.id},
        )

    preview = "; ".join(f"{item['position']}. {item['title']}" for item in ordered[:5])
    return ToolResult.ok(
        action,
        f"{len(ordered)} نتیجه برای «{text}» پیدا شد: {preview}",
        data={
            "query": text,
            "search_url": info.get("url"),
            "tab_id": page.id,
            "count": len(ordered),
            "results": ordered,
        },
        verified=True,
    )


def _search_context(
    manager: browser_manager.BrowserManager,
) -> tuple[PageInfo | None, list[dict[str, Any]], str | None]:
    page = manager.find_search_page()
    if page is None:
        return None, [], "ابتدا یک جستجوی گوگل انجام دهید؛ صفحهٔ نتایج باز نیست."
    reason = detect_captcha(manager, page)
    if reason:
        return page, [], reason
    results = extract_results(manager, page)
    return page, results, None


def browser_open_search_result(position: int = 1) -> ToolResult:
    action = "browser_open_search_result"
    number = int(position)
    if number < 1 or number > 10:
        return ToolResult.fail(
            action, "شمارهٔ نتیجه باید بین ۱ تا ۱۰ باشد.", error_code="invalid_arguments"
        )

    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        search_page, results, reason = _search_context(manager)
    except BrowserError as exc:
        return ToolResult.fail(action, f"صفحهٔ نتایج خوانده نشد: {exc.message}",
                               error_code=exc.code)

    if search_page is None:
        return ToolResult.fail(action, reason or "صفحهٔ نتایج پیدا نشد.",
                               error_code="no_search_results")
    if reason:
        return ToolResult.fail(
            action,
            f"باز کردن نتیجه متوقف شد: {reason}. لطفاً CAPTCHA را خودتان حل کنید.",
            error_code="captcha_required",
            data={"reason": reason},
        )
    if not results:
        return ToolResult.fail(action, "نتیجهٔ ارگانیکی در صفحه پیدا نشد.",
                               error_code="no_results")
    if len(results) < number:
        return ToolResult.fail(
            action,
            f"فقط {len(results)} نتیجه در صفحه موجود است؛ نتیجهٔ شمارهٔ {number} وجود ندارد.",
            error_code="result_not_found",
            data={"requested": number, "available": len(results), "results": results},
        )

    chosen = results[number - 1]
    return _open_result_in_new_tab(manager, chosen, total=len(results))


def browser_open_search_results(positions: list[int]) -> ToolResult:
    action = "browser_open_search_results"
    if not positions:
        return ToolResult.fail(
            action, "هیچ شماره‌ای برای باز کردن داده نشده است.", error_code="invalid_arguments"
        )
    wanted: list[int] = []
    for raw in positions:
        try:
            number = int(raw)
        except (TypeError, ValueError):
            return ToolResult.fail(action, f"شمارهٔ نامعتبر: {raw!r}",
                                   error_code="invalid_arguments")
        if number < 1 or number > 10:
            return ToolResult.fail(action, "شمارهٔ نتیجه باید بین ۱ تا ۱۰ باشد.",
                                   error_code="invalid_arguments")
        if number not in wanted:
            wanted.append(number)
    if len(wanted) > 5:
        return ToolResult.fail(action, "حداکثر ۵ نتیجه در یک درخواست مجاز است.",
                               error_code="invalid_arguments")

    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        search_page, results, reason = _search_context(manager)
    except BrowserError as exc:
        return ToolResult.fail(action, f"صفحهٔ نتایج خوانده نشد: {exc.message}",
                               error_code=exc.code)

    if search_page is None:
        return ToolResult.fail(action, reason or "صفحهٔ نتایج پیدا نشد.",
                               error_code="no_search_results")
    if reason:
        return ToolResult.fail(
            action,
            f"باز کردن نتایج متوقف شد: {reason}. لطفاً CAPTCHA را خودتان حل کنید.",
            error_code="captcha_required",
            data={"reason": reason},
        )
    if not results:
        return ToolResult.fail(action, "نتیجهٔ ارگانیکی در صفحه پیدا نشد.",
                               error_code="no_results")
    missing = [number for number in wanted if number > len(results)]
    if missing:
        return ToolResult.fail(
            action,
            f"فقط {len(results)} نتیجه در صفحه موجود است؛ نتیجهٔ شمارهٔ "
            f"{', '.join(str(item) for item in missing)} وجود ندارد.",
            error_code="result_not_found",
            data={"missing": missing, "available": len(results), "results": results},
        )

    opened: list[dict[str, Any]] = []
    for number in wanted:
        chosen = results[number - 1]
        result = _open_result_in_new_tab(manager, chosen, total=len(results))
        if not result.success:
            return ToolResult.fail(
                action,
                f"باز کردن نتیجهٔ شمارهٔ {number} ناموفق بود: {result.message}",
                error_code=result.error_code or "navigation_failed",
                data={"opened": opened, "failed": {"position": number, "result": result.data}},
            )
        opened.append(result.data or {})

    return ToolResult.ok(
        action,
        f"{len(opened)} نتیجه در تب‌های جداگانه باز شد.",
        data={"opened": opened, "count": len(opened)},
        verified=True,
    )


def _open_result_in_new_tab(
    manager: browser_manager.BrowserManager,
    chosen: dict[str, Any],
    *,
    total: int,
) -> ToolResult:
    action = "browser_open_search_result"
    try:
        page, info = _load(manager, chosen["url"], new_tab=True)
        if detect_captcha(manager, page):
            return ToolResult.fail(
                action,
                "سایت مقصد صفحهٔ تأیید/کپچا نشان داد؛ لطفاً خودتان بررسی کنید.",
                error_code="captcha_required",
                data={"url": chosen["url"], "tab_id": page.id},
            )
    except BrowserError as exc:
        return ToolResult.fail(
            action,
            f"باز کردن «{chosen['title']}» ناموفق بود: {exc.message}",
            error_code=exc.code,
            data={"url": chosen["url"]},
        )

    return ToolResult.ok(
        action,
        f"نتیجهٔ شمارهٔ {chosen['position']} باز شد: «{info['title'] or info['url']}»",
        data={
            "position": chosen["position"],
            "search_title": chosen["title"],
            "search_url": chosen["url"],
            "title": info["title"],
            "url": info["url"],
            "tab_id": page.id,
            "results_count": total,
        },
        verified=True,
    )


def browser_open_search_result_by_title(title_query: str) -> ToolResult:
    """Open the organic result whose title matches (used for 'open the official site')."""

    action = "browser_open_search_result"
    needle = (title_query or "").strip().lower()
    if not needle:
        return ToolResult.fail(action, "عنوان مورد نظر خالی است.", error_code="invalid_arguments")

    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        search_page, results, reason = _search_context(manager)
    except BrowserError as exc:
        return ToolResult.fail(action, f"صفحهٔ نتایج خوانده نشد: {exc.message}",
                               error_code=exc.code)

    if search_page is None:
        return ToolResult.fail(action, reason or "صفحهٔ نتایج پیدا نشد.",
                               error_code="no_search_results")
    if reason:
        return ToolResult.fail(
            action,
            f"باز کردن نتیجه متوقف شد: {reason}. لطفاً CAPTCHA را خودتان حل کنید.",
            error_code="captcha_required",
        )
    matches = [item for item in results if needle in item["title"].lower()]
    if not matches:
        return ToolResult.fail(
            action,
            "نتیجه‌ای با این عنوان در صفحه پیدا نشد.",
            error_code="result_not_found",
            data={"query": title_query, "results": results},
        )
    if len(matches) > 1:
        return ToolResult.fail(
            action,
            "چند نتیجه با این عنوان مطابقت دارند؛ یکی را انتخاب کنید.",
            error_code="ambiguous_target",
            data={"candidates": matches},
        )
    return _open_result_in_new_tab(manager, matches[0], total=len(results))


# Re-exported for tests that import the helper from this module.
__all__ = [
    "EXTRACT_RESULTS_JS",
    "browser_open_search_result",
    "browser_open_search_result_by_title",
    "browser_open_search_results",
    "browser_search_google",
    "detect_captcha",
    "extract_results",
    "urlsplit",
]
