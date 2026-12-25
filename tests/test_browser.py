"""Browser automation tests against an in-memory fake CDP manager (no real Chrome)."""

from __future__ import annotations

import pytest

from conftest import FakePage
from jarvis.tools.browser import navigation, page_reader, search, tabs
from jarvis.tools.browser.cdp import BrowserError, BrowserUnavailable
from jarvis.tools.browser.navigation import UrlError, validate_url


# ---------------------------------------------------------------------------
# URL safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://example.com/path?q=1#top",
        "https://sub.example.org:8443/a/b",
    ],
)
def test_http_and_https_urls_are_accepted(url):
    assert validate_url(url) == url


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "javascript:alert(1)",
        "file:///C:/Windows/System32/calc.exe",
        "data:text/html,<h1>x</h1>",
        "ftp://example.com/file",
        "chrome://settings",
        "about:blank",
        "example.com",
        "https://",
        "https://user:pass@example.com",
        "https://example.com/\nnext",
    ],
)
def test_unsafe_or_relative_urls_are_rejected(bad):
    with pytest.raises(UrlError):
        validate_url(bad)


def test_invalid_url_never_touches_the_browser(fake_browser):
    result = navigation.browser_open_url("javascript:alert(1)")
    assert result.success is False
    assert result.error_code == "invalid_url"
    assert fake_browser.ensure_calls == 0
    assert fake_browser.pages_list == []


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------


def test_open_url_navigates_and_verifies(fake_browser):
    fake_browser.navigation["https://example.com"] = {
        "title": "Example Domain",
        "final_url": "https://example.com/",
    }
    result = navigation.browser_open_url("https://example.com")
    assert result.success
    assert result.verified is True
    assert result.data["title"] == "Example Domain"
    assert result.data["final_url"] == "https://example.com/"
    assert len(fake_browser.pages_list) == 1


def test_open_url_new_tab_reuses_existing_tab_otherwise(fake_browser):
    fake_browser.navigation["https://a.test"] = {"title": "A"}
    fake_browser.navigation["https://b.test"] = {"title": "B"}
    first = navigation.browser_open_url("https://a.test")
    second = navigation.browser_open_url("https://b.test")
    third = navigation.browser_open_url("https://b.test", new_tab=True)
    assert first.success and second.success and third.success
    assert len(fake_browser.pages_list) == 2
    assert second.data["tab_id"] == first.data["tab_id"]
    assert third.data["tab_id"] != first.data["tab_id"]


def test_navigation_failure_is_reported(fake_browser):
    fake_browser.navigation["https://down.test"] = {
        "raise": BrowserError("connection refused", code="navigation_failed")
    }
    result = navigation.browser_open_url("https://down.test")
    assert result.success is False
    assert result.error_code == "navigation_failed"


def test_browser_disconnection_is_reported_gracefully(fake_browser):
    fake_browser.fail_ensure = BrowserUnavailable("Chrome not found")
    result = navigation.browser_open_url("https://example.com")
    assert result.success is False
    assert result.error_code == "browser_unavailable"
    listed = tabs.browser_list_tabs()
    assert listed.success is False
    assert listed.error_code == "browser_unavailable"


def test_open_multiple_urls_rejects_any_invalid_url_before_opening(fake_browser):
    result = navigation.browser_open_multiple_urls(
        ["https://ok.test", "file:///C:/secret.txt"]
    )
    assert result.success is False
    assert result.error_code == "invalid_url"
    assert fake_browser.pages_list == []
    assert fake_browser.ensure_calls == 0


def test_open_multiple_urls_opens_each_in_a_new_tab(fake_browser):
    fake_browser.navigation["https://one.test"] = {"title": "One"}
    fake_browser.navigation["https://two.test"] = {"title": "Two"}
    result = navigation.browser_open_multiple_urls(["https://one.test", "https://two.test"])
    assert result.success
    assert result.verified is True
    assert result.data["opened"] == 2
    assert [item["title"] for item in result.data["items"]] == ["One", "Two"]
    assert len(fake_browser.pages_list) == 2


def test_open_multiple_urls_reports_partial_failure(fake_browser):
    fake_browser.navigation["https://bad.test"] = {
        "raise": BrowserError("timeout", code="navigation_timeout")
    }
    result = navigation.browser_open_multiple_urls(["https://good.test", "https://bad.test"])
    assert result.success is False
    assert result.data["opened"] == 1
    assert result.data["failed"] == 1


# ---------------------------------------------------------------------------
# Google search and result selection
# ---------------------------------------------------------------------------


def search_results():
    return [
        {"title": "FastAPI Docs", "url": "https://fastapi.tiangolo.com/"},
        {"title": "FastAPI Tutorial", "url": "https://example.com/tutorial"},
        {"title": "FastAPI on GitHub", "url": "https://github.com/fastapi/fastapi"},
    ]


def install_search(fake_browser, results=None, *, blocked=False):
    results = search_results() if results is None else results

    def evaluator(page, expression):
        if "verify you are human" in expression:  # CAPTCHA probe
            return {"blocked": blocked, "title": page.title, "url": page.url}
        if "seen.has(href)" in expression:
            return results
        if "document.readyState" in expression:
            return "complete"
        return None

    fake_browser.evaluator = evaluator


def test_google_search_returns_ordered_organic_results(fake_browser):
    install_search(fake_browser)
    result = search.browser_search_google("FastAPI tutorials")
    assert result.success
    assert result.verified is True
    assert result.data["count"] == 3
    positions = [item["position"] for item in result.data["results"]]
    assert positions == [1, 2, 3]
    assert result.data["results"][0]["url"] == "https://fastapi.tiangolo.com/"
    assert fake_browser.last_search_tab == result.data["tab_id"]


def test_search_filters_non_http_and_empty_items(fake_browser):
    install_search(
        fake_browser,
        results=[
            {"title": "Good", "url": "https://good.example/"},
            {"title": "Bad scheme", "url": "javascript:alert(1)"},
            {"title": "", "url": "https://empty.example/"},
            {"title": "Second", "url": "https://second.example/"},
        ],
    )
    result = search.browser_search_google("test")
    assert result.success
    urls = [item["url"] for item in result.data["results"]]
    assert urls == ["https://good.example/", "https://second.example/"]


def test_captcha_stops_search_and_asks_for_manual_help(fake_browser):
    install_search(fake_browser, blocked=True)
    result = search.browser_search_google("FastAPI")
    assert result.success is False
    assert result.error_code == "captcha_required"
    assert "CAPTCHA" in result.message
    # The model must not receive invented results.
    assert "results" not in (result.data or {})


def test_search_with_no_results_is_a_failure(fake_browser):
    install_search(fake_browser, results=[])
    result = search.browser_search_google("zzzzz")
    assert result.success is False
    assert result.error_code == "no_results"


def test_search_empty_query_is_rejected(fake_browser):
    result = search.browser_search_google("   ")
    assert result.error_code == "invalid_arguments"
    assert fake_browser.pages_list == []


def test_open_first_search_result_opens_in_new_tab_and_verifies(fake_browser):
    install_search(fake_browser)
    search.browser_search_google("FastAPI")
    before_tabs = len(fake_browser.pages_list)

    result = search.browser_open_search_result(1)

    assert result.success
    assert result.verified is True
    assert result.data["position"] == 1
    assert result.data["title"] == "Title of https://fastapi.tiangolo.com/"
    assert result.data["url"] == "https://fastapi.tiangolo.com/"
    assert len(fake_browser.pages_list) == before_tabs + 1


def test_open_nth_search_result(fake_browser):
    install_search(fake_browser)
    search.browser_search_google("FastAPI")
    result = search.browser_open_search_result(2)
    assert result.success
    assert result.data["position"] == 2
    assert result.data["url"] == "https://example.com/tutorial"


def test_open_search_result_reports_fewer_results_than_requested(fake_browser):
    install_search(fake_browser)
    search.browser_search_google("FastAPI")
    before_tabs = len(fake_browser.pages_list)
    result = search.browser_open_search_result(5)
    assert result.success is False
    assert result.error_code == "result_not_found"
    assert result.data["available"] == 3
    assert len(fake_browser.pages_list) == before_tabs  # nothing invented or opened


def test_open_multiple_search_results_in_separate_tabs(fake_browser):
    install_search(fake_browser)
    search.browser_search_google("FastAPI")
    result = search.browser_open_search_results([1, 2, 3])
    assert result.success
    assert result.verified is True
    assert result.data["count"] == 3
    opened_urls = [item["url"] for item in result.data["opened"]]
    assert opened_urls == [
        "https://fastapi.tiangolo.com/",
        "https://example.com/tutorial",
        "https://github.com/fastapi/fastapi",
    ]
    assert len(fake_browser.pages_list) == 4  # search tab + 3 results


def test_open_multiple_results_missing_position_opens_nothing(fake_browser):
    install_search(fake_browser)
    search.browser_search_google("FastAPI")
    before_tabs = len(fake_browser.pages_list)
    result = search.browser_open_search_results([1, 5])
    assert result.success is False
    assert result.error_code == "result_not_found"
    assert result.data["available"] == 3
    assert len(fake_browser.pages_list) == before_tabs


def test_open_result_by_title(fake_browser):
    install_search(fake_browser)
    search.browser_search_google("FastAPI")
    result = search.browser_open_search_result_by_title("GitHub")
    assert result.success
    assert result.data["url"] == "https://github.com/fastapi/fastapi"


def test_open_result_requires_a_previous_search(fake_browser):
    fake_browser.pages_list = [FakePage("t1", "https://example.com", "Example", visible=True)]
    fake_browser.active_id = "t1"
    result = search.browser_open_search_result(1)
    assert result.success is False
    assert result.error_code == "no_search_results"


def test_open_search_result_stops_on_captcha(fake_browser):
    install_search(fake_browser)
    search.browser_search_google("FastAPI")
    install_search(fake_browser, blocked=True)
    result = search.browser_open_search_result(1)
    assert result.success is False
    assert result.error_code == "captcha_required"


def test_search_extraction_script_filters_ads_and_google_links():
    script = search.EXTRACT_RESULTS_JS
    for marker in ("#tads", "data-text-ad", "adurl", "google.", "seen.has(href)"):
        assert marker in script


def test_validate_search_result_ignores_invalid_urls(fake_browser):
    fake_browser.evaluator = lambda page, expression: [
        {"title": "Bad", "url": "javascript:alert(1)"},
    ]
    fake_browser.pages_list = [FakePage("t1", "https://www.google.com/search?q=x", visible=True)]
    fake_browser.active_id = "t1"
    fake_browser.last_search_tab = "t1"
    assert search.extract_results(fake_browser, fake_browser.pages_list[0]) == []


# ---------------------------------------------------------------------------
# Tabs
# ---------------------------------------------------------------------------


def seed_tabs(fake_browser):
    fake_browser.pages_list = [
        FakePage("t1", "https://search.test", "Search", visible=True),
        FakePage("t2", "https://docs.test", "Docs", visible=False),
        FakePage("t3", "https://news.test", "News", visible=False),
    ]
    fake_browser.active_id = "t1"


def test_list_tabs_reports_index_title_url_and_active(fake_browser):
    seed_tabs(fake_browser)
    result = tabs.browser_list_tabs()
    assert result.success
    assert result.verified is True
    assert result.data["count"] == 3
    assert result.data["tabs"][0]["active"] is True
    assert [tab["index"] for tab in result.data["tabs"]] == [1, 2, 3]
    assert result.data["tabs"][1]["title"] == "Docs"


def test_get_active_tab(fake_browser):
    seed_tabs(fake_browser)
    result = tabs.browser_get_active_tab()
    assert result.success
    assert result.data["id"] == "t1"


def test_get_active_tab_with_no_tabs_fails(fake_browser):
    result = tabs.browser_get_active_tab()
    assert result.error_code == "no_tabs"


def test_new_tab_opens_url_and_verifies(fake_browser):
    result = tabs.browser_new_tab("https://fresh.test")
    assert result.success
    assert result.verified is True
    assert result.data["url"] == "https://fresh.test"
    assert len(fake_browser.pages_list) == 1


def test_new_tab_rejects_bad_url(fake_browser):
    result = tabs.browser_new_tab("file:///C:/secret.txt")
    assert result.error_code == "invalid_url"
    assert fake_browser.pages_list == []


def test_close_current_tab(fake_browser):
    seed_tabs(fake_browser)
    result = tabs.browser_close_current_tab()
    assert result.success
    assert result.verified is True
    assert [page.id for page in fake_browser.pages_list] == ["t2", "t3"]


def test_close_specific_tab_by_index(fake_browser):
    seed_tabs(fake_browser)
    result = tabs.browser_close_tab(index=2)
    assert result.success
    assert [page.id for page in fake_browser.pages_list] == ["t1", "t3"]


def test_close_tab_by_id_title_and_url(fake_browser):
    seed_tabs(fake_browser)
    assert tabs.browser_close_tab(tab_id="t2").success
    assert tabs.browser_close_tab(title="News").success
    assert [page.id for page in fake_browser.pages_list] == ["t1"]


def test_close_tab_ambiguous_match_closes_nothing(fake_browser):
    fake_browser.pages_list = [
        FakePage("t1", "https://a.test/docs", "Docs A", visible=True),
        FakePage("t2", "https://b.test/docs", "Docs B", visible=False),
    ]
    fake_browser.active_id = None
    result = tabs.browser_close_tab(title="Docs")
    assert result.error_code == "ambiguous_target"
    assert len(result.data["candidates"]) == 2
    assert len(fake_browser.pages_list) == 2


def test_close_tab_requires_a_target(fake_browser):
    assert tabs.browser_close_tab().error_code == "invalid_arguments"


def test_close_missing_tab_reports_not_found(fake_browser):
    seed_tabs(fake_browser)
    assert tabs.browser_close_tab(tab_id="zzz").error_code == "tab_not_found"


def test_switch_tab_activates_and_verifies(fake_browser):
    seed_tabs(fake_browser)
    result = tabs.browser_switch_tab(index=3)
    assert result.success
    assert result.verified is True
    assert fake_browser.active_id == "t3"


def test_switch_tab_ambiguous_is_rejected(fake_browser):
    fake_browser.pages_list = [
        FakePage("t1", "https://a.test", "Same", visible=True),
        FakePage("t2", "https://b.test", "Same", visible=False),
    ]
    fake_browser.active_id = "t1"
    result = tabs.browser_switch_tab(title="Same")
    assert result.error_code == "ambiguous_target"
    assert fake_browser.active_id == "t1"


def test_duplicate_tab_copies_active_tab_url(fake_browser):
    seed_tabs(fake_browser)
    result = tabs.browser_duplicate_tab()
    assert result.success
    assert result.verified is True
    assert result.data["url"] == "https://search.test"
    assert len(fake_browser.pages_list) == 4
    assert result.data["source_id"] == "t1"


# ---------------------------------------------------------------------------
# Page reading
# ---------------------------------------------------------------------------


def install_page(fake_browser, *, title="Example", url=None, text="Hello world", ready="complete"):
    def evaluator(page, expression):
        if "document.readyState" in expression or "({ready:" in expression:
            return {"ready": ready, "url": url or page.url, "title": title}
        if "document.title" in expression:
            return title
        if "location.href" in expression:
            return url or page.url
        if "innerText" in expression:
            return text
        return None

    fake_browser.evaluator = evaluator


def test_get_page_title_and_url(fake_browser):
    seed_tabs(fake_browser)
    install_page(fake_browser, title="Example", url="https://search.test/page")
    title = page_reader.browser_get_page_title()
    url = page_reader.browser_get_current_url()
    assert title.success and title.data["title"] == "Example" and title.verified
    assert url.success and url.data["url"] == "https://search.test/page" and url.verified


def test_get_page_title_for_specific_tab(fake_browser):
    seed_tabs(fake_browser)
    install_page(fake_browser, title="Docs Title")
    result = page_reader.browser_get_page_title(tab_id="t2")
    assert result.success
    assert result.data["tab_id"] == "t2"
    assert result.data["title"] == "Docs Title"


def test_get_page_text_truncates(fake_browser):
    seed_tabs(fake_browser)
    install_page(fake_browser, text="x" * 1000)
    result = page_reader.browser_get_page_text(max_chars=300)
    assert result.success
    assert result.verified is True
    assert result.data["truncated"] is True
    assert len(result.data["text"]) == 300
    assert result.data["length"] == 1000


def test_get_page_text_uses_active_tab_by_default(fake_browser):
    seed_tabs(fake_browser)
    install_page(fake_browser, text="active page text")
    result = page_reader.browser_get_page_text()
    assert result.data["tab_id"] == "t1"
    assert result.data["text"] == "active page text"


def test_wait_for_navigation_success(fake_browser):
    seed_tabs(fake_browser)
    install_page(fake_browser, title="Loaded", url="https://search.test/loaded")
    result = page_reader.browser_wait_for_navigation(timeout_s=2)
    assert result.success
    assert result.verified is True
    assert result.data["title"] == "Loaded"


def test_wait_for_navigation_timeout_is_reported(fake_browser):
    seed_tabs(fake_browser)
    install_page(fake_browser, ready="loading")
    result = page_reader.browser_wait_for_navigation(timeout_s=1)
    assert result.success is False
    assert result.error_code == "navigation_timeout"
