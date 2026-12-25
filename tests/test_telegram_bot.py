"""Telegram transport tests (no real Telegram connection is used).

A fake Update/Message records every reply. The agent and executor are stubs, so no
model call and no GUI action happens.
"""

from __future__ import annotations

import asyncio

import pytest

from jarvis.agent import AgentReply
from jarvis.config.settings import Settings
from jarvis.core.result import ToolResult
from jarvis.telegram_bot import JarvisBot, START_TEXT, TELEGRAM_MAX_MESSAGE


class FakeChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.actions: list[dict] = []
        self.fail_action = False

    async def send_action(self, **kwargs) -> None:
        if self.fail_action:
            raise RuntimeError("network down")
        self.actions.append(kwargs)


class FakeMessage:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.replies: list[str] = []
        self.photos: list[str | None] = []
        self.chat = FakeChat(0)

    async def reply_text(self, text: str, **kwargs) -> None:
        self.replies.append(text)

    async def reply_photo(self, photo, caption: str | None = None) -> None:
        self.photos.append(caption)


class FakeUpdate:
    def __init__(self, chat_id: int, text: str = "") -> None:
        self.effective_chat = FakeChat(chat_id)
        self.message = FakeMessage(text)
        self.message.chat = self.effective_chat


class FakeAgent:
    def __init__(self, reply: AgentReply | None = None, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.reply = reply or AgentReply(text="ok")
        self.error = error

    def handle(self, user_text, history=None, context=None):
        self.calls.append(user_text)
        if self.error is not None:
            raise self.error
        return self.reply


class FakeExecutor:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
        self.calls: list[tuple] = []

    def run(self, name, args, context=None):
        self.calls.append((name, args, context))
        return self.result


def make_bot(settings: Settings, logger, agent=None, executor=None) -> JarvisBot:
    agent = agent or FakeAgent()
    executor = executor or FakeExecutor(ToolResult.ok("type_text", "typed"))
    return JarvisBot(agent, executor, settings=settings, logger=logger)


# --- authorization ---------------------------------------------------------


def test_unauthorized_message_is_denied_and_never_reaches_the_agent(settings, quiet_logger):
    agent = FakeAgent()
    bot = make_bot(settings, quiet_logger, agent=agent)
    update = FakeUpdate(chat_id=99, text="open notepad")

    asyncio.run(bot.message_handler(update, None))

    assert update.message.replies == ["⛔ دسترسی ندارید."]
    assert agent.calls == []
    assert bot.executor.calls == []


def test_authorized_message_is_answered(settings, quiet_logger):
    agent = FakeAgent(reply=AgentReply(text="سلام!"))
    bot = make_bot(settings, quiet_logger, agent=agent)
    update = FakeUpdate(chat_id=42, text="سلام")

    asyncio.run(bot.message_handler(update, None))

    assert agent.calls == ["سلام"]
    assert update.message.replies == ["سلام!"]


def test_empty_message_is_ignored(settings, quiet_logger):
    agent = FakeAgent()
    bot = make_bot(settings, quiet_logger, agent=agent)
    update = FakeUpdate(chat_id=42, text="   ")

    asyncio.run(bot.message_handler(update, None))

    assert agent.calls == []
    assert update.message.replies == []


def test_start_command_requires_authorization(settings, quiet_logger):
    bot = make_bot(settings, quiet_logger)

    denied = FakeUpdate(chat_id=99)
    asyncio.run(bot.start_command(denied, None))
    assert denied.message.replies == ["⛔ دسترسی ندارید."]

    allowed = FakeUpdate(chat_id=42)
    asyncio.run(bot.start_command(allowed, None))
    assert allowed.message.replies == [START_TEXT]


def test_unknown_command_requires_authorization(settings, quiet_logger):
    bot = make_bot(settings, quiet_logger)

    denied = FakeUpdate(chat_id=99)
    asyncio.run(bot.unknown_command(denied, None))
    assert denied.message.replies == ["⛔ دسترسی ندارید."]

    allowed = FakeUpdate(chat_id=42)
    asyncio.run(bot.unknown_command(allowed, None))
    assert "ناشناخته" in allowed.message.replies[0]


# --- fast path and session --------------------------------------------------


def test_fast_path_types_directly_without_the_model(settings, quiet_logger):
    agent = FakeAgent()
    executor = FakeExecutor(ToolResult.ok("type_text", "typed"))
    bot = make_bot(settings, quiet_logger, agent=agent, executor=executor)
    update = FakeUpdate(chat_id=42, text="write hello and press enter")

    asyncio.run(bot.message_handler(update, None))

    assert agent.calls == []
    assert len(executor.calls) == 1
    name, args, context = executor.calls[0]
    assert name == "type_text"
    assert args == {"text": "hello", "press_enter": True}
    assert context.source == "fast_path"
    assert "type_text" in update.message.replies[0]


def test_fast_path_failure_is_reported_not_hidden(settings, quiet_logger):
    executor = FakeExecutor(
        ToolResult.fail("type_text", "تایپ نشد", error_code="focus_failed")
    )
    bot = make_bot(settings, quiet_logger, executor=executor)
    update = FakeUpdate(chat_id=42, text="write hello")

    asyncio.run(bot.message_handler(update, None))

    assert "ناموفق" in update.message.replies[0]
    assert "focus_failed" in update.message.replies[0]


def test_reset_clears_only_that_chat_history(settings, quiet_logger):
    bot = make_bot(settings, quiet_logger)
    bot.session(42).history.append({"role": "user", "content": "a"})
    bot.session(43).history.append({"role": "user", "content": "b"})

    update = FakeUpdate(chat_id=42)
    asyncio.run(bot.reset_command(update, None))

    assert bot.session(42).history == []
    assert bot.session(43).history == [{"role": "user", "content": "b"}]


def test_long_reply_is_split_within_the_telegram_limit(settings, quiet_logger):
    agent = FakeAgent(reply=AgentReply(text="x" * (TELEGRAM_MAX_MESSAGE * 2 + 5)))
    bot = make_bot(settings, quiet_logger, agent=agent)
    update = FakeUpdate(chat_id=42, text="hi")

    asyncio.run(bot.message_handler(update, None))

    assert len(update.message.replies) == 3
    assert all(len(part) <= TELEGRAM_MAX_MESSAGE for part in update.message.replies)
    assert "".join(update.message.replies) == "x" * (TELEGRAM_MAX_MESSAGE * 2 + 5)


# --- failures ---------------------------------------------------------------


def test_agent_exception_is_reported_as_an_error_message(settings, quiet_logger):
    agent = FakeAgent(error=RuntimeError("boom"))
    bot = make_bot(settings, quiet_logger, agent=agent)
    update = FakeUpdate(chat_id=42, text="hi")

    asyncio.run(bot.message_handler(update, None))

    assert "خطا در اجرای درخواست" in update.message.replies[0]
    assert "boom" in update.message.replies[0]


def test_typing_indicator_failure_does_not_abort_the_reply(settings, quiet_logger):
    agent = FakeAgent(reply=AgentReply(text="answer"))
    bot = make_bot(settings, quiet_logger, agent=agent)
    update = FakeUpdate(chat_id=42, text="hi")
    update.effective_chat.fail_action = True

    asyncio.run(bot.message_handler(update, None))

    assert agent.calls == ["hi"]
    assert update.message.replies == ["answer"]


def test_screenshot_command_reports_failure(settings, quiet_logger):
    executor = FakeExecutor(ToolResult.fail("take_screenshot", "no display"))
    bot = make_bot(settings, quiet_logger, executor=executor)
    update = FakeUpdate(chat_id=42)

    asyncio.run(bot.screenshot_command(update, None))

    assert "ناموفق" in update.message.replies[0]


def test_screenshot_command_sends_the_photo(settings, quiet_logger, tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    executor = FakeExecutor(
        ToolResult.ok("take_screenshot", "saved", data={"path": str(shot)}, verified=True)
    )
    bot = make_bot(settings, quiet_logger, executor=executor)
    update = FakeUpdate(chat_id=42)

    asyncio.run(bot.screenshot_command(update, None))

    assert update.message.photos == ["🖥️ Screenshot"]
