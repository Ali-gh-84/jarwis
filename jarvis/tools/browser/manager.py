"""Browser session manager (Chrome DevTools Protocol over localhost).

Architecture:

* JARVIS attaches to a **dedicated automation Chrome profile** under
  ``browser_profiles/automation`` and a debugger port bound to ``127.0.0.1`` only.
  The user's normal Chrome profile is never launched with a debug port and is never
  replaced. If the automation browser is not running it is launched on demand.
* All browser operations go through one ``BrowserManager`` instance and one lock, so
  tab actions from two requests cannot interleave (the executor already serializes
  tools, this is a second guarantee).
* Every failure is a typed ``BrowserError`` with a stable error code; the tool layer
  converts it into a structured ``ToolResult`` failure.
"""

from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

from jarvis.config.settings import Settings, get_settings
from jarvis.core.logger import get_logger
from jarvis.tools.browser.cdp import (
    BrowserError,
    BrowserUnavailable,
    CDPCommandError,
    CDPSession,
    http_json,
)

log = get_logger()


@dataclass(frozen=True)
class PageInfo:
    id: str
    title: str
    url: str
    ws_url: str
    type: str = "page"

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "url": self.url}


class BrowserManager:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.port = int(self.settings.browser_port)
        self.profile_dir = Path(self.settings.browser_profile_dir)
        self._lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self.last_search_tab: str | None = None
        # Long-lived CDP websocket per tab debugger URL. Opening a websocket and
        # doing a handshake for every evaluate() was the dominant browser overhead.
        self._sessions: dict[str, CDPSession] = {}
        self._session_lock = threading.Lock()
        self._running_checked_at = -1.0
        self._running_ok = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def version(self, *, timeout_s: float = 1.5) -> dict[str, Any] | None:
        try:
            data = http_json(self.port, "/json/version", timeout_s=timeout_s)
        except BrowserUnavailable:
            return None
        return data if isinstance(data, Mapping) else None

    def is_running(self, *, force: bool = False) -> bool:
        """True when the debugger answers. A positive answer is cached for 1s."""

        now = time.monotonic()
        if not force and self._running_ok and (now - self._running_checked_at) < 1.0:
            return True
        ok = self.version() is not None
        self._running_ok = ok
        self._running_checked_at = now
        return ok

    def ensure_running(self) -> None:
        """Attach to the automation browser, launching it if necessary."""

        with self._lock:
            if self.is_running():
                return
            path = self._chrome_path()
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            arguments = [
                path,
                f"--remote-debugging-port={self.port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=Translate",
                "--new-window",
                "about:blank",
            ]
            log.info(
                "browser_launch",
                port=self.port,
                profile=str(self.profile_dir),
                executable=path,
            )
            try:
                self._process = subprocess.Popen(
                    arguments,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                raise BrowserUnavailable(f"could not launch Chrome: {exc}") from exc

            deadline = time.monotonic() + max(1.0, self.settings.browser_launch_timeout_s)
            while time.monotonic() < deadline:
                if self.is_running(force=True):
                    log.info("browser_ready", port=self.port)
                    return
                time.sleep(0.1)
            raise BrowserUnavailable(
                f"Chrome started but its debugger did not answer on 127.0.0.1:{self.port}"
            )

    @staticmethod
    def _chrome_path() -> str:
        from jarvis.tools import discovery

        path = discovery.resolve_application("chrome")
        if not path:
            raise BrowserUnavailable(
                "Chrome was not found on this system. Install Chrome or set up the "
                "automation browser profile manually."
            )
        return path

    # ------------------------------------------------------------------
    # Targets / tabs
    # ------------------------------------------------------------------
    def pages(self, *, timeout_s: float = 3.0) -> list[PageInfo]:
        data = http_json(self.port, "/json/list", timeout_s=timeout_s)
        if not isinstance(data, list):
            return []
        pages: list[PageInfo] = []
        for item in data:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") != "page":
                continue
            ws_url = str(item.get("webSocketDebuggerUrl") or "")
            if not ws_url:
                continue
            pages.append(
                PageInfo(
                    id=str(item.get("id") or ""),
                    title=str(item.get("title") or ""),
                    url=str(item.get("url") or ""),
                    ws_url=ws_url,
                )
            )
        return pages

    def get_page(self, page_id: str) -> PageInfo:
        for page in self.pages():
            if page.id == page_id or page.id.startswith(page_id):
                return page
        raise BrowserError(f"tab {page_id!r} was not found", code="tab_not_found")

    def new_tab(self, url: str = "about:blank") -> PageInfo:
        with self._lock:
            encoded = quote(url, safe=":/?&=#%+,;@[]!$'()*~")
            data = http_json(
                self.port, f"/json/new?{encoded}", method="PUT", timeout_s=5.0
            )
            if not isinstance(data, Mapping):
                raise BrowserError("browser did not return the new tab", code="tab_failed")
            page_id = str(data.get("id") or "")
            ws_url = str(data.get("webSocketDebuggerUrl") or "")
            if not page_id or not ws_url:
                raise BrowserError("new tab has no debugger endpoint", code="tab_failed")
            # Confirm the tab really exists in the page list.
            if not any(item.id == page_id for item in self.pages()):
                raise BrowserError("new tab did not appear in the tab list", code="tab_failed")
            return PageInfo(
                id=page_id,
                title=str(data.get("title") or ""),
                url=str(data.get("url") or url),
                ws_url=ws_url,
            )

    def close_tab(self, page_id: str) -> None:
        with self._lock:
            http_json(
                self.port, f"/json/close/{page_id}", timeout_s=3.0, expect_json=False
            )
            if self.last_search_tab == page_id:
                self.last_search_tab = None
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not any(item.id == page_id for item in self.pages()):
                    return
                time.sleep(0.1)
            raise BrowserError(f"tab {page_id} did not close", code="tab_not_closed")

    def activate_tab(self, page_id: str) -> None:
        with self._lock:
            http_json(
                self.port, f"/json/activate/{page_id}", timeout_s=3.0, expect_json=False
            )

    # ------------------------------------------------------------------
    # CDP sessions
    # ------------------------------------------------------------------
    def session(self, page: PageInfo) -> CDPSession:
        """Create a fresh one-off session (kept for compatibility)."""

        return CDPSession(page.ws_url, timeout_s=self.settings.browser_action_timeout_s)

    def _session_for(self, page: PageInfo) -> CDPSession:
        with self._session_lock:
            existing = self._sessions.get(page.ws_url)
            if existing is not None:
                return existing
        created = CDPSession(page.ws_url, timeout_s=self.settings.browser_action_timeout_s)
        with self._session_lock:
            existing = self._sessions.setdefault(page.ws_url, created)
        if existing is not created:
            created.close()
            return existing
        return created

    def _drop_session(self, page: PageInfo, session: CDPSession) -> None:
        with self._session_lock:
            if self._sessions.get(page.ws_url) is session:
                self._sessions.pop(page.ws_url, None)
        try:
            session.close()
        except Exception:
            pass

    def close_sessions(self) -> None:
        with self._session_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass

    def _cdp(
        self,
        page: PageInfo,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Send one CDP command on the reused session, reconnecting once."""

        timeout = timeout_s or self.settings.browser_action_timeout_s
        last_error: BrowserError | None = None
        for attempt in range(2):
            session = self._session_for(page)
            try:
                return session.send(method, params, timeout_s=timeout)
            except CDPCommandError as exc:
                if exc.code == "timeout":
                    # A late response on a half-dead socket could desynchronise the
                    # next command; drop it so the next call starts clean.
                    self._drop_session(page, session)
                raise
            except BrowserUnavailable as exc:
                self._drop_session(page, session)
                last_error = exc
                if attempt == 0:
                    continue
                raise
        raise last_error or BrowserUnavailable("browser debugger connection failed")

    def evaluate(
        self,
        page: PageInfo,
        expression: str,
        *,
        await_promise: bool = True,
        timeout_s: float | None = None,
    ) -> Any:
        timeout = timeout_s or self.settings.browser_action_timeout_s
        result = self._cdp(
            page,
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout_s=timeout,
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            text = details.get("text") or ""
            exception = details.get("exception") or {}
            description = exception.get("description") if isinstance(exception, Mapping) else ""
            raise CDPCommandError(
                f"page script failed: {description or text}".strip(),
                code="page_script_failed",
            )
        value = ((result.get("result") or {}) if isinstance(result, Mapping) else {}).get("value")
        return value

    def is_visible(self, page: PageInfo) -> bool:
        try:
            return bool(
                self.evaluate(
                    page,
                    "document.visibilityState === 'visible'",
                    await_promise=False,
                    timeout_s=2.0,
                )
            )
        except BrowserError:
            return False

    def active_page(self) -> PageInfo:
        with self._lock:
            pages = self.pages()
            if not pages:
                raise BrowserError("no open browser tabs", code="no_tabs")
            if len(pages) == 1:
                return pages[0]
            for page in pages:
                if self.is_visible(page):
                    return page
            return pages[0]

    def current_visible_page(self, page_id: str | None = None) -> PageInfo:
        if page_id:
            return self.get_page(page_id)
        return self.active_page()

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------
    def wait_ready(self, page: PageInfo, *, timeout_s: float | None = None) -> bool:
        timeout = timeout_s or self.settings.browser_action_timeout_s
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                state = self.evaluate(
                    page, "document.readyState", await_promise=False, timeout_s=2.0
                )
            except BrowserError:
                state = None
            if state == "complete":
                return True
            time.sleep(0.05)
        return False

    def navigate(self, page: PageInfo, url: str, *, timeout_s: float | None = None) -> PageInfo:
        timeout = timeout_s or self.settings.browser_action_timeout_s
        old_url = page.url
        result = self._cdp(page, "Page.navigate", {"url": url}, timeout_s=timeout)
        error_text = str(result.get("errorText") or "")
        if error_text and error_text != "net::ERR_ABORTED":
            raise BrowserError(f"navigation to {url} failed: {error_text}",
                               code="navigation_failed")

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                state = self.evaluate(
                    page,
                    "({ready: document.readyState, href: location.href})",
                    await_promise=False,
                    timeout_s=2.0,
                )
            except BrowserError:
                state = None
            if isinstance(state, Mapping) and state.get("ready") == "complete":
                href = str(state.get("href") or "")
                if href and (href != old_url or old_url in ("", "about:blank") or href == url):
                    return page
            time.sleep(0.05)
        raise BrowserError(f"page did not finish loading {url} within {timeout:.0f}s",
                           code="navigation_timeout")

    def wait_for(
        self,
        page: PageInfo,
        expression: str,
        *,
        timeout_s: float | None = None,
        interval_s: float = 0.1,
    ) -> Any:
        """Poll a JS expression until it returns a truthy value; None on timeout."""

        timeout = timeout_s or self.settings.browser_action_timeout_s
        deadline = time.monotonic() + timeout
        last: Any = None
        while time.monotonic() < deadline:
            try:
                last = self.evaluate(page, expression, timeout_s=3.0)
            except BrowserError:
                last = None
            if last:
                return last
            time.sleep(interval_s)
        return None

    def page_info(self, page: PageInfo) -> dict[str, Any]:
        """Title and URL in ONE evaluate round trip instead of two."""

        try:
            data = self.evaluate(
                page,
                "({title: document.title, url: location.href})",
                await_promise=False,
                timeout_s=3.0,
            )
            if isinstance(data, Mapping):
                return {
                    "title": str(data.get("title") or ""),
                    "url": str(data.get("url") or ""),
                }
        except BrowserError:
            pass
        return {"title": page.title, "url": page.url}

    def find_search_page(self) -> PageInfo | None:
        pages = self.pages()
        if self.last_search_tab:
            for page in pages:
                if page.id == self.last_search_tab:
                    return page
        for page in pages:
            url = page.url or ""
            if "google." in url and "/search" in url:
                return page
        return None


_manager: BrowserManager | None = None
_manager_lock = threading.Lock()


def get_browser_manager(settings: Settings | None = None) -> BrowserManager:
    global _manager
    with _manager_lock:
        if _manager is None or settings is not None:
            _manager = BrowserManager(settings)
        return _manager


def reset_browser_manager() -> None:
    global _manager
    with _manager_lock:
        previous = _manager
        _manager = None
    if previous is not None:
        try:
            previous.close_sessions()
        except Exception:
            pass
