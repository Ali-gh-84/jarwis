"""End-to-end integration tests with mocked Telegram, LLM, browser and desktop.

Covers: Telegram bot -> Agent -> Browser; Bot -> Agent -> Windows tools;
Bot -> Agent -> Telegram Web -> pending confirmation -> send; multi-step browser
workflows. No real message is ever sent and no real browser/desktop is used.
"""

from __future__ import annotations

import asyncio
import re

import pytest

import jarvis.agent as agent_module
from jarvis.agent import Agent
from jarvis.config.settings import Settings
from jarvis.core import windows as win
from jarvis.core.confirmations import ConfirmationStore
from jarvis.core.executor import Executor
from jarvis.main import build_runtime
from jarvis.telegram_bot import JarvisBot
from jarvis.tools import apps
from jarvis.tools.specs import SPECS
from test_messaging import MessagingBrowser, candidate


class FakeChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id

    async def send_action(self, **kwargs) -> None:
        return None


class FakeMessage:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.replies: list[str] = []
        self.chat = FakeChat(0)

    async def reply_text(self, text: str, **kwargs) -> None:
        self.replies.append(text)

    async def reply_photo(self, photo, caption: str | None = None) -> None:
        return None


class FakeUpdate:
    def __init__(self, chat_id: int, text: str = "") -> None:
        self.effective_chat = FakeChat(chat_id)
        self.message = FakeMessage(text)
        self.message.chat = self.effective_chat


def tool_call(name: str, **args) -> dict:
    return {"function": {"name": name, "arguments": args}}


def assistant_tool(name: str, **args) -> dict:
    return {"message": {"role": "assistant", "content": "", "tool_calls": [tool_call(name, **args)]}}


def assistant_text(text: str) -> dict:
    return {"message": {"role": "assistant", "content": text}}


@pytest.fixture
def scripted_llm(monkeypatch):
    def install(replies: list[dict]):
        calls: list[list[dict]] = []

        def fake_chat(messages, *, tools, settings):
            calls.append(list(messages))
            if not replies:
                raise AssertionError("unexpected extra model call")
            return replies.pop(0)

        monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
        return calls

    return install


def make_bot(settings: Settings, logger, store: ConfirmationStore):
    executor = Executor(SPECS, settings=settings, confirmations=store)
    agent = Agent(executor, settings=settings)
    bot = JarvisBot(agent, executor, settings=settings, logger=logger, confirmations=store)
    return bot, executor


def confirm_id(text: str) -> str:
    match = re.search(r"/confirm ([0-9a-f]+)", text)
    assert match, f"no confirmation id in: {text!r}"
    return match.group(1)


def search_evaluator(results):
    def evaluator(page, expression):
        if "verify you are human" in expression:
            return {"blocked": False, "title": page.title, "url": page.url}
        if "seen.has(href)" in expression:
            return results
        if "document.readyState" in expression:
            return "complete"
        return None

    return evaluator


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_all_phase2_tools_are_registered_without_removing_phase1_tools(settings):
    agent, bot, executor = build_runtime(settings)
    try:
        names = set(executor.tool_names())
    finally:
        executor.close()

    phase1 = {
        "chrome_new_tab_type", "open_app_and_type", "open_app", "type_text",
        "take_screenshot", "get_mouse_position", "move_mouse", "click_mouse",
        "press_key", "hotkey", "get_processes",
    }
    phase2 = {
        "list_applications", "find_application", "switch_to_app", "minimize_app",
        "maximize_app", "restore_app", "close_app", "close_app_window",
        "close_multiple_apps", "force_kill_app",
        "browser_open_url", "browser_search_google", "browser_open_search_result",
        "browser_open_search_results", "browser_open_multiple_urls",
        "browser_list_tabs", "browser_get_active_tab", "browser_new_tab",
        "browser_close_current_tab", "browser_close_tab", "browser_switch_tab",
        "browser_duplicate_tab", "browser_get_page_title", "browser_get_current_url",
        "browser_get_page_text", "browser_wait_for_navigation",
        "telegram_web_open", "telegram_web_status", "telegram_web_search_contact",
        "telegram_web_open_conversation", "telegram_web_read_recent",
        "telegram_web_prepare_message", "telegram_web_send_message",
        "eitaa_web_open", "eitaa_web_status", "eitaa_web_search_contact",
        "eitaa_web_open_conversation", "eitaa_web_read_recent",
        "eitaa_web_prepare_message", "eitaa_web_send_message",
    }
    assert phase1 <= names
    assert phase2 <= names
    assert len(names) == 52


def test_confirmation_previews_exist_for_high_risk_tools():
    from jarvis.core.executor import Risk

    for spec in SPECS:
        if spec.risk == Risk.HIGH:
            assert spec.requires_confirmation is True, spec.name
            assert spec.confirmation_preview is not None, spec.name
            assert spec.risk == Risk.HIGH


# ---------------------------------------------------------------------------
# Bot -> Agent -> Browser
# ---------------------------------------------------------------------------


def test_bot_agent_browser_search_and_open_results(settings, quiet_logger, fake_browser,
                                                  scripted_llm):
    fake_browser.evaluator = search_evaluator([
        {"title": "SQLAlchemy Docs", "url": "https://docs.sqlalchemy.org/"},
        {"title": "SQLAlchemy Tutorial", "url": "https://example.com/sqlalchemy"},
    ])
    scripted_llm(
        [
            assistant_tool("browser_search_google", query="SQLAlchemy"),
            assistant_tool("browser_open_search_results", positions=[1, 2]),
            assistant_text("نتایج باز شد."),
        ]
    )
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)
    update = FakeUpdate(42, "SQLAlchemy را جستجو کن و دو نتیجه اول را باز کن")
    try:
        asyncio.run(bot.message_handler(update, None))
    finally:
        executor.close()

    assert len(update.message.replies) == 1
    reply = update.message.replies[0]
    assert "باز شد" in reply
    assert len(fake_browser.pages_list) == 3  # search tab + 2 results
    titles = [page.title for page in fake_browser.pages_list]
    assert "Title of https://docs.sqlalchemy.org/" in titles


def test_bot_agent_browser_captcha_is_reported_and_nothing_invented(settings, quiet_logger,
                                                                   fake_browser, scripted_llm):
    scripted_llm(
        [
            assistant_tool("browser_search_google", query="FastAPI"),
            assistant_text("✅ نتایج پیدا شد!"),
        ]
    )
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)

    fake_browser.evaluator = lambda page, expression: (
        {"blocked": True, "title": page.title, "url": page.url}
        if "verify you are human" in expression
        else None
    )
    update = FakeUpdate(42, "Google را برای FastAPI جستجو کن")
    try:
        asyncio.run(bot.message_handler(update, None))
    finally:
        executor.close()

    reply = update.message.replies[0]
    assert "ناموفق" in reply
    assert "captcha_required" in reply
    assert update.message.replies[0].index("ناموفق") < len(reply)


# ---------------------------------------------------------------------------
# Multi-step browser workflow with confirmation to close a tab
# ---------------------------------------------------------------------------


def test_multistep_search_open_three_then_close_one_tab(settings, quiet_logger,
                                                        fake_browser, scripted_llm):
    fake_browser.evaluator = search_evaluator([
        {"title": "Agent Paper", "url": "https://agent.example.com/"},
        {"title": "Agent Architecture", "url": "https://architecture.example.com/"},
        {"title": "Agent Blog", "url": "https://blog.example.com/"},
    ])
    scripted_llm(
        [
            assistant_tool("browser_search_google", query="AI Agent architecture"),
            assistant_tool("browser_open_search_results", positions=[1, 2, 3]),
            assistant_tool("browser_list_tabs"),
            assistant_tool("browser_close_tab", tab_id="tab3"),
        ]
    )
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)
    try:
        first = FakeUpdate(42, "سه نتیجه اول AI Agent architecture را باز کن و تب دوم را ببند")
        asyncio.run(bot.message_handler(first, None))
        prompt = first.message.replies[0]
        assert "انتظار تأیید" in prompt
        action_id = confirm_id(prompt)
        # Nothing closed before confirmation.
        assert [page.id for page in fake_browser.pages_list] == ["tab1", "tab2", "tab3", "tab4"]

        confirm = FakeUpdate(42, f"/confirm {action_id}")
        asyncio.run(bot.confirm_command(confirm, None))
    finally:
        executor.close()

    assert "بسته شد" in confirm.message.replies[0]
    assert [page.id for page in fake_browser.pages_list] == ["tab1", "tab2", "tab4"]


# ---------------------------------------------------------------------------
# Bot -> Agent -> Windows tools with pending confirmation
# ---------------------------------------------------------------------------


def test_bot_agent_windows_close_requires_confirmation_then_closes(settings, quiet_logger,
                                                                   monkeypatch, scripted_llm):
    state = {
        "windows": [win.WindowInfo(hwnd=33, title="notes - Notepad", pid=555,
                                   exe="notepad.exe")],
    }
    monkeypatch.setattr(win, "list_windows", lambda: list(state["windows"]))
    monkeypatch.setattr(win, "find_windows",
                        lambda app, **k: [w for w in state["windows"] if app in (w.exe or "")])
    monkeypatch.setattr(win, "foreground_window", lambda: None)

    def fake_close(hwnd, **kwargs):
        state["windows"] = [w for w in state["windows"] if w.hwnd != hwnd]
        return True

    monkeypatch.setattr(win, "close_window", fake_close)

    scripted_llm([assistant_tool("close_app", app="notepad")])
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)
    try:
        first = FakeUpdate(42, "Notepad را ببند")
        asyncio.run(bot.message_handler(first, None))
        prompt = first.message.replies[0]
        assert "انتظار تأیید" in prompt
        assert "Application: notepad" in prompt
        assert state["windows"], "the app must not be closed before confirmation"
        action_id = confirm_id(prompt)

        confirm = FakeUpdate(42, f"/confirm {action_id}")
        asyncio.run(bot.confirm_command(confirm, None))
    finally:
        executor.close()

    assert state["windows"] == []
    assert "بسته شد" in confirm.message.replies[0]
    assert "close_app" in confirm.message.replies[0]


def test_bot_agent_windows_state_tool_runs_without_confirmation(settings, quiet_logger,
                                                                monkeypatch, scripted_llm):
    window = win.WindowInfo(hwnd=44, title="A - Chrome", pid=777, exe="chrome.exe")
    minimized: list[int] = []
    monkeypatch.setattr(win, "list_windows", lambda: [window])
    monkeypatch.setattr(win, "find_windows", lambda app, **k: [window])
    monkeypatch.setattr(win, "foreground_window", lambda: None)
    monkeypatch.setattr(
        win, "minimize_window", lambda hwnd, **k: (minimized.append(hwnd), True)[1]
    )

    scripted_llm([assistant_tool("minimize_app", app="chrome"), assistant_text("کوچک شد.")])
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)
    try:
        update = FakeUpdate(42, "کروم را کوچک کن")
        asyncio.run(bot.message_handler(update, None))
    finally:
        executor.close()

    assert minimized == [44]
    assert "کوچک شد" in update.message.replies[0]
    assert "/confirm" not in update.message.replies[0]


# ---------------------------------------------------------------------------
# Bot -> Agent -> Telegram Web -> confirmation -> send
# ---------------------------------------------------------------------------


def test_bot_agent_telegram_web_send_flow_never_sends_before_confirm(
    settings, quiet_logger, monkeypatch, scripted_llm
):
    from jarvis.tools.browser import manager as manager_module

    fake = MessagingBrowser(settings)
    fake.candidates = [candidate("Ali", "@ali_username", index=0)]
    fake.header = {"title": "Ali", "username": "@ali_username", "text": "Ali"}
    monkeypatch.setattr(manager_module, "get_browser_manager", lambda settings=None: fake)

    scripted_llm(
        [
            assistant_tool("telegram_web_search_contact", query="@ali_username"),
            assistant_tool(
                "telegram_web_send_message",
                contact="@ali_username",
                message="I will arrive in 20 minutes.",
            ),
        ]
    )
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)
    try:
        request = FakeUpdate(
            42, "Send Ali a message saying I will arrive in 20 minutes."
        )
        asyncio.run(bot.message_handler(request, None))
        prompt = request.message.replies[0]
        assert "Recipient: @ali_username" in prompt
        assert "I will arrive in 20 minutes." in prompt
        assert "/confirm " in prompt
        assert fake.sent == [], "message must not be sent before /confirm"

        action_id = confirm_id(prompt)
        confirm = FakeUpdate(42, f"/confirm {action_id}")
        asyncio.run(bot.confirm_command(confirm, None))
    finally:
        executor.close()

    assert fake.sent == ["I will arrive in 20 minutes."]
    assert "ارسال" in confirm.message.replies[0]
    assert "telegram_web_send_message" in confirm.message.replies[0]

    # A second /confirm of the same id must not send again.
    duplicate = FakeUpdate(42, f"/confirm {action_id}")
    assert fake.sent == ["I will arrive in 20 minutes."]


def test_bot_agent_telegram_web_cannot_be_bypassed_by_replaying_confirmation(
    settings, quiet_logger, monkeypatch, scripted_llm
):
    from jarvis.tools.browser import manager as manager_module

    fake = MessagingBrowser(settings)
    fake.candidates = [candidate("Ali", "@ali_username", index=0)]
    fake.header = {"title": "Ali", "username": "@ali_username", "text": "Ali"}
    monkeypatch.setattr(manager_module, "get_browser_manager", lambda settings=None: fake)
    scripted_llm(
        [
            assistant_tool("telegram_web_send_message", contact="@ali_username",
                           message="first"),
        ]
    )
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)
    try:
        request = FakeUpdate(42, "send Ali first")
        asyncio.run(bot.message_handler(request, None))
        action_id = confirm_id(request.message.replies[0])
        asyncio.run(bot.confirm_command(FakeUpdate(42, f"/confirm {action_id}"), None))
        assert fake.sent == ["first"]

        # Replaying the old confirmation id cannot send a second message.
        replay = FakeUpdate(42, f"/confirm {action_id}")
        asyncio.run(bot.confirm_command(replay, None))
        assert "❌" in replay.message.replies[0]
        assert fake.sent == ["first"]
    finally:
        executor.close()


# ---------------------------------------------------------------------------
# Bot -> Agent -> Eitaa Web
# ---------------------------------------------------------------------------


def test_bot_agent_eitaa_prepare_does_not_send(settings, quiet_logger, monkeypatch,
                                               scripted_llm):
    from jarvis.tools.browser import manager as manager_module

    fake = MessagingBrowser(settings)
    fake.candidates = [candidate("Ali", "@ali_eitaa", index=0)]
    fake.header = {"title": "Ali", "username": "@ali_eitaa", "text": "Ali"}
    monkeypatch.setattr(manager_module, "get_browser_manager", lambda settings=None: fake)

    scripted_llm(
        [
            assistant_tool("eitaa_web_prepare_message", contact="Ali", message="سلام"),
            assistant_text("پیام نوشته شد ولی ارسال نشد."),
        ]
    )
    store = ConfirmationStore(ttl_s=60)
    bot, executor = make_bot(settings, quiet_logger, store)
    try:
        update = FakeUpdate(42, "برای علی پیام بنویس ولی نفرست")
        asyncio.run(bot.message_handler(update, None))
    finally:
        executor.close()

    assert fake.sent == []
    assert fake._last_composed == "سلام"
    assert "ارسال نشد" in update.message.replies[0]
    assert "/confirm" not in update.message.replies[0]
