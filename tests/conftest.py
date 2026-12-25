"""Shared test fixtures.

Tests must never touch the real desktop: PyAutoGUI is either not imported or replaced
by stubs, and the window layer is injected with fake window lists.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.config.settings import Settings  # noqa: E402
from jarvis.core.logger import get_logger  # noqa: E402
from jarvis.tools.browser.cdp import BrowserError  # noqa: E402


@pytest.fixture(autouse=True)
def quiet_logger(tmp_path: Path):
    """Keep console output clean and logs out of the project directory."""

    logger = get_logger().configure(path=None, echo=False)
    yield logger
    logger.configure(path=None, echo=False)


class FakePage:
    def __init__(
        self,
        page_id: str,
        url: str = "about:blank",
        title: str = "",
        *,
        visible: bool = False,
    ) -> None:
        self.id = page_id
        self.url = url
        self.title = title
        self.ws_url = f"ws://127.0.0.1:9/devtools/page/{page_id}"
        self.type = "page"
        self.visible = visible

    def describe(self) -> dict:
        return {"id": self.id, "title": self.title, "url": self.url}


class FakeBrowserManager:
    """In-memory stand-in for BrowserManager used by automated tests."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.pages_list: list[FakePage] = []
        self.active_id: str | None = None
        self._counter = 0
        self.evaluator = None
        self.evaluate_calls: list[tuple[str, str]] = []
        self.navigate_hook = None
        self.fail_ensure: Exception | None = None
        self.fail_new_tab: Exception | None = None
        self.navigation: dict[str, dict] = {}
        self.last_search_tab: str | None = None
        self.running = True
        self.ensure_calls = 0

    def ensure_running(self) -> None:
        self.ensure_calls += 1
        if self.fail_ensure is not None:
            raise self.fail_ensure

    def pages(self) -> list[FakePage]:
        return list(self.pages_list)

    def get_page(self, page_id: str) -> FakePage:
        for page in self.pages_list:
            if page.id == page_id or page.id.startswith(page_id):
                return page
        raise BrowserError(f"tab {page_id!r} was not found", code="tab_not_found")

    def new_tab(self, url: str = "about:blank") -> FakePage:
        if self.fail_new_tab is not None:
            raise self.fail_new_tab
        self._counter += 1
        page = FakePage(f"tab{self._counter}", url, title="")
        self.pages_list.append(page)
        self.active_id = page.id
        return page

    def close_tab(self, page_id: str) -> None:
        target = self.get_page(page_id)
        self.pages_list.remove(target)
        if self.active_id == target.id:
            self.active_id = self.pages_list[-1].id if self.pages_list else None

    def activate_tab(self, page_id: str) -> None:
        target = self.get_page(page_id)
        self.active_id = target.id

    def is_visible(self, page: FakePage) -> bool:
        return self.active_id == page.id

    def active_page(self) -> FakePage:
        if not self.pages_list:
            raise BrowserError("no open browser tabs", code="no_tabs")
        for page in self.pages_list:
            if page.id == self.active_id:
                return page
        return self.pages_list[0]

    def current_visible_page(self, page_id: str | None = None) -> FakePage:
        if page_id:
            return self.get_page(page_id)
        return self.active_page()

    def navigate(self, page: FakePage, url: str, *, timeout_s: float | None = None) -> FakePage:
        if self.navigate_hook is not None:
            self.navigate_hook(page, url)
        outcome = self.navigation.get(url, {})
        if outcome.get("raise") is not None:
            raise outcome["raise"]
        page.url = outcome.get("final_url", url)
        page.title = outcome.get("title", f"Title of {url}")
        return page

    def wait_for(
        self,
        page: FakePage,
        expression: str,
        *,
        timeout_s: float | None = None,
        interval_s: float = 0.25,
    ):
        result = self.evaluate(page, expression)
        return result if result else None

    def evaluate(
        self,
        page: FakePage,
        expression: str,
        *,
        await_promise: bool = True,
        timeout_s: float | None = None,
    ):
        self.evaluate_calls.append((page.id, expression))
        if self.evaluator is not None:
            return self.evaluator(page, expression)
        return None

    def page_info(self, page: FakePage) -> dict:
        return {"title": page.title, "url": page.url}

    def find_search_page(self):
        if self.last_search_tab:
            for page in self.pages_list:
                if page.id == self.last_search_tab:
                    return page
        for page in self.pages_list:
            if "google." in page.url and "/search" in page.url:
                return page
        return None


@pytest.fixture
def settings() -> Settings:
    return Settings.load(
        env={
            "TELEGRAM_BOT_TOKEN": "123456:TESTTOKENabcdefghijklmnopqrstuvwxyz",
            "TELEGRAM_ALLOWED_CHAT_ID": "42",
            "JARVIS_LOG_TYPED_TEXT": "0",
            "JARVIS_OLLAMA_TIMEOUT": "5",
            "JARVIS_TOOL_TIMEOUT": "5",
            "JARVIS_MESSAGING_WAIT": "0.3",
            "JARVIS_BROWSER_SEARCH_WAIT": "0.3",
        }
    )


@pytest.fixture
def fake_browser(settings, monkeypatch):
    """Install an in-memory browser manager for every browser/messaging module."""

    from jarvis.tools.browser import manager as manager_module
    from jarvis.tools.messaging import telegram_web

    fake = FakeBrowserManager(settings)
    monkeypatch.setattr(manager_module, "get_browser_manager", lambda settings=None: fake)
    # Messaging modules call get_browser_manager through the same module object.
    assert telegram_web.base is not None
    return fake
