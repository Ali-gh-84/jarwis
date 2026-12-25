"""Confirmation store, executor risk policy and /confirm /cancel flows (all mocked)."""

from __future__ import annotations

import asyncio

import pytest

import jarvis.agent as agent_module
from jarvis.agent import Agent
from jarvis.config.settings import Settings
from jarvis.core.confirmations import ConfirmationStore, arguments_digest
from jarvis.core.context import ToolContext
from jarvis.core.executor import Executor, Risk, ToolSpec
from jarvis.core.result import ToolResult
from jarvis.telegram_bot import JarvisBot


# ---------------------------------------------------------------------------
# Store unit tests
# ---------------------------------------------------------------------------


def make_store(clock=None, ttl_s=30.0) -> ConfirmationStore:
    return ConfirmationStore(ttl_s=ttl_s, clock=clock or (lambda: 1000.0))


def create(store: ConfirmationStore, *, chat_id=42, tool="telegram_web_send_message",
           args=None, preview="Recipient: Ali\nMessage:\nhello"):
    return store.create(
        chat_id=chat_id,
        tool_name=tool,
        arguments=args or {"contact": "Ali", "message": "hello"},
        preview=preview,
        risk="high",
    )


def test_create_returns_unique_ids_and_public_preview():
    store = make_store()
    first = create(store)
    second = create(store, args={"contact": "Sara", "message": "hi"})
    assert first.action_id != second.action_id
    assert first.preview.startswith("Recipient: Ali")
    public = first.public_dict()
    assert public["confirm_command"] == f"/confirm {first.action_id}"
    assert public["cancel_command"] == f"/cancel {first.action_id}"
    assert public["status"] in {"cancelled", "pending"}


def test_confirmation_is_single_use():
    store = make_store()
    action = create(store)
    first = store.consume(action.action_id, 42)
    assert first.ok
    assert first.action.tool_name == "telegram_web_send_message"
    second = store.consume(action.action_id, 42)
    assert not second.ok
    assert second.error_code == "already_used"


def test_confirmation_is_bound_to_the_authorized_chat():
    store = make_store()
    action = create(store, chat_id=42)
    wrong = store.consume(action.action_id, 99)
    assert wrong.error_code == "unauthorized_confirmation"
    assert store.consume(action.action_id, 42).ok


def test_confirmation_expires():
    now = {"value": 1000.0}
    store = make_store(clock=lambda: now["value"], ttl_s=10.0)
    action = create(store)
    now["value"] = 1010.5
    expired = store.consume(action.action_id, 42)
    assert expired.error_code == "confirmation_expired"
    assert store.get(action.action_id).status == "expired"


def test_changed_arguments_invalidate_confirmation():
    store = make_store()
    action = create(store, args={"contact": "Ali", "message": "I will arrive in 20 minutes"})
    changed = store.consume(
        action.action_id,
        42,
        tool_name="telegram_web_send_message",
        arguments={"contact": "Ali", "message": "I will arrive in 5 minutes"},
    )
    assert changed.error_code == "confirmation_mismatch"
    # The untouched confirmation still works.
    ok = store.consume(
        action.action_id,
        42,
        tool_name="telegram_web_send_message",
        arguments={"contact": "Ali", "message": "I will arrive in 20 minutes"},
    )
    assert ok.ok


def test_a_new_pending_action_cancels_older_pending_action_for_same_tool():
    store = make_store()
    first = create(store, chat_id=42)
    second = create(store, chat_id=42, args={"contact": "Ali", "message": "new text"})
    assert store.get(first.action_id).status == "cancelled"
    rejected = store.consume(first.action_id, 42)
    assert rejected.error_code == "already_cancelled"
    assert store.consume(second.action_id, 42).ok


def test_other_chats_or_tools_do_not_cancel_each_other():
    store = make_store()
    first = create(store, chat_id=42, tool="close_app", args={"app": "chrome"})
    other_chat = create(store, chat_id=7, tool="close_app", args={"app": "chrome"})
    other_tool = create(store, chat_id=42, tool="telegram_web_send_message")
    assert store.get(first.action_id).status == "pending"
    assert store.get(other_chat.action_id).status == "pending"
    assert store.get(other_tool.action_id).status == "pending"


def test_cancel_prevents_confirmation():
    store = make_store()
    action = create(store)
    assert store.cancel(action.action_id, 99).error_code == "unauthorized_confirmation"
    assert store.cancel(action.action_id, 42).ok
    outcome = store.consume(action.action_id, 42)
    assert outcome.error_code == "already_cancelled"


def test_unknown_ids_are_rejected():
    store = make_store()
    assert store.consume("does-not-exist", 42).error_code == "confirmation_not_found"
    assert store.cancel("does-not-exist", 42).error_code == "confirmation_not_found"


def test_confirmed_ledger_requires_exact_match():
    store = make_store()
    action = create(store)
    args = {"contact": "Ali", "message": "hello"}
    assert store.is_confirmed(action.action_id, chat_id=42,
                              tool_name="telegram_web_send_message", arguments=args) is False
    assert store.consume(action.action_id, 42).ok
    assert store.is_confirmed(action.action_id, chat_id=42,
                              tool_name="telegram_web_send_message", arguments=args) is True
    assert store.is_confirmed(action.action_id, chat_id=42,
                              tool_name="telegram_web_send_message",
                              arguments={"contact": "Ali", "message": "other"}) is False
    assert store.is_confirmed(action.action_id, chat_id=99,
                              tool_name="telegram_web_send_message", arguments=args) is False
    assert store.is_confirmed(action.action_id, chat_id=42,
                              tool_name="close_app", arguments=args) is False


def test_digest_is_stable_for_argument_order():
    assert arguments_digest("t", {"a": 1, "b": 2}) == arguments_digest("t", {"b": 2, "a": 1})
    assert arguments_digest("t", {"a": 1}) != arguments_digest("t", {"a": 2})


# ---------------------------------------------------------------------------
# Executor risk policy
# ---------------------------------------------------------------------------


def high_spec(calls: list, **overrides) -> ToolSpec:
    def handler(text):
        calls.append(text)
        return ToolResult.ok("secure_action", f"did {text}", verified=True)

    defaults = dict(
        name="secure_action",
        description="test high risk",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string", "x-preserve": True}},
            "required": ["text"],
        },
        handler=handler,
        risk=Risk.HIGH,
        timeout_s=5.0,
        requires_confirmation=True,
        confirmation_preview=lambda args: f"Will run secure_action with: {args.get('text')}",
    )
    defaults.update(overrides)
    return ToolSpec(**defaults)


def test_high_risk_creates_pending_instead_of_executing(settings):
    store = ConfirmationStore(ttl_s=60)
    calls: list[str] = []
    executor = Executor([high_spec(calls)], settings=settings, confirmations=store)
    context = ToolContext(request_id="r1", chat_id=42, request_text="do it")
    try:
        result = executor.run("secure_action", {"text": "secret"}, context)
    finally:
        executor.close()

    assert result.success is False
    assert result.error_code == "confirmation_required"
    assert calls == []
    info = result.data["confirmation"]
    assert info["preview"] == "Will run secure_action with: secret"
    assert info["confirm_command"] == f"/confirm {info['action_id']}"
    assert store.get(info["action_id"]).status == "pending"


def test_confirmed_action_executes_once_with_the_stored_arguments(settings):
    store = ConfirmationStore(ttl_s=60)
    calls: list[str] = []
    executor = Executor([high_spec(calls)], settings=settings, confirmations=store)
    try:
        pending = executor.run(
            "secure_action", {"text": "hello"}, ToolContext(request_id="r1", chat_id=42)
        )
        action_id = pending.data["confirmation"]["action_id"]
        assert store.consume(action_id, 42).ok

        context = ToolContext(
            request_id="r2", chat_id=42, source="command",
            metadata={"confirmed_action_id": action_id},
        )
        result = executor.run("secure_action", {"text": "hello"}, context)
        assert result.success is True
        assert calls == ["hello"]

        # Replaying the consumed confirmation is refused, not executed again.
        replay = executor.run("secure_action", {"text": "hello"}, context)
        assert replay.success is False
        assert replay.error_code == "permission_denied"
        assert calls == ["hello"]

        # A consumed confirmation cannot authorize different arguments.
        pending2 = executor.run(
            "secure_action", {"text": "other"}, ToolContext(request_id="r3", chat_id=42)
        )
        action2 = pending2.data["confirmation"]["action_id"]
        store.consume(action2, 42)
        tampered = executor.run(
            "secure_action",
            {"text": "different"},
            ToolContext(request_id="r4", chat_id=42,
                        metadata={"confirmed_action_id": action2}),
        )
        assert tampered.success is False
        assert tampered.error_code == "permission_denied"
        assert calls == ["hello"]
    finally:
        executor.close()


def test_high_risk_without_store_or_chat_is_denied(settings):
    calls: list[str] = []
    executor = Executor([high_spec(calls)], settings=settings)
    try:
        result = executor.run("secure_action", {"text": "x"}, ToolContext(request_id="r"))
        assert result.error_code == "permission_denied"
        assert calls == []
    finally:
        executor.close()

    store = ConfirmationStore(ttl_s=60)
    executor = Executor([high_spec(calls)], settings=settings, confirmations=store)
    try:
        result = executor.run("secure_action", {"text": "x"}, ToolContext(request_id="r"))
        assert result.error_code == "permission_denied"
        assert calls == []
    finally:
        executor.close()


def test_medium_without_requires_confirmation_is_allowed(settings):
    calls: list[str] = []

    def handler(text):
        calls.append(text)
        return ToolResult.ok("minimize_app", "done", verified=True)

    spec = high_spec(calls, handler=handler, risk=Risk.MEDIUM, requires_confirmation=False)
    executor = Executor([spec], settings=settings, confirmations=ConfirmationStore())
    try:
        result = executor.run("secure_action", {"text": "ok"}, ToolContext(request_id="r"))
    finally:
        executor.close()
    assert result.success is True
    assert calls == ["ok"]


def test_medium_with_requires_confirmation_is_gated(settings):
    calls: list[str] = []
    store = ConfirmationStore(ttl_s=60)
    spec = high_spec(calls, handler=lambda text: (calls.append(text), ToolResult.ok(
        "secure_action", "closed", verified=True))[1], risk=Risk.MEDIUM,
        requires_confirmation=True)
    executor = Executor([spec], settings=settings, confirmations=store)
    try:
        result = executor.run("secure_action", {"text": "chrome"},
                              ToolContext(request_id="r", chat_id=42))
    finally:
        executor.close()
    assert result.error_code == "confirmation_required"
    assert calls == []


# ---------------------------------------------------------------------------
# Agent pending rendering
# ---------------------------------------------------------------------------


def test_agent_stops_and_renders_confirmation_prompt(settings, monkeypatch):
    store = ConfirmationStore(ttl_s=60)
    calls: list[str] = []
    executor = Executor([high_spec(calls)], settings=settings, confirmations=store)
    responses = [
        {"message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "secure_action", "arguments": {"text": "send it"}}}
        ]}},
    ]
    chat_calls = []

    def fake_chat(messages, *, tools, settings):
        chat_calls.append(1)
        if not responses:
            raise AssertionError("agent must stop after creating a pending confirmation")
        return responses.pop(0)

    monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
    agent = Agent(executor, settings=settings)
    try:
        reply = agent.handle("send it", [], ToolContext(request_id="r", chat_id=42))
    finally:
        executor.close()

    assert reply.pending is True
    assert calls == []
    assert len(chat_calls) == 1
    assert "انتظار تأیید" in reply.text
    assert "Will run secure_action with: send it" in reply.text
    assert "/confirm " in reply.text
    assert "/cancel " in reply.text


# ---------------------------------------------------------------------------
# Telegram /confirm and /cancel commands
# ---------------------------------------------------------------------------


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


class RecordingExecutor:
    def __init__(self, result: ToolResult | None = None) -> None:
        self.calls: list[tuple] = []
        self.result = result or ToolResult.ok("secure_action", "sent", verified=True)

    def run(self, name, args, context=None):
        self.calls.append((name, args, context))
        return self.result


class SilentAgent:
    def handle(self, user_text, history=None, context=None):
        raise AssertionError("the agent must not be invoked for /confirm or /cancel")


def make_bot(settings: Settings, logger, store: ConfirmationStore, executor=None) -> JarvisBot:
    return JarvisBot(
        SilentAgent(),
        executor or RecordingExecutor(),
        settings=settings,
        logger=logger,
        confirmations=store,
    )


def test_confirm_command_executes_the_exact_pending_action(settings, quiet_logger):
    store = ConfirmationStore(ttl_s=60)
    executor = RecordingExecutor()
    bot = make_bot(settings, quiet_logger, store, executor)
    action = store.create(
        chat_id=42,
        tool_name="telegram_web_send_message",
        arguments={"contact": "Ali", "message": "hello"},
        preview="Recipient: Ali\nMessage:\nhello",
        risk="high",
    )
    update = FakeUpdate(42, f"/confirm {action.action_id}")

    asyncio.run(bot.confirm_command(update, None))

    assert len(executor.calls) == 1
    name, args, context = executor.calls[0]
    assert name == "telegram_web_send_message"
    assert args == {"contact": "Ali", "message": "hello"}
    assert context.metadata["confirmed_action_id"] == action.action_id
    assert context.chat_id == 42
    assert context.source == "command"
    assert "sent" in update.message.replies[0]


def test_duplicate_confirm_does_not_execute_twice(settings, quiet_logger):
    store = ConfirmationStore(ttl_s=60)
    executor = RecordingExecutor()
    bot = make_bot(settings, quiet_logger, store, executor)
    action = store.create(
        chat_id=42, tool_name="close_app", arguments={"app": "chrome"}, preview="Close chrome"
    )

    first = FakeUpdate(42, f"/confirm {action.action_id}")
    asyncio.run(bot.confirm_command(first, None))
    second = FakeUpdate(42, f"/confirm {action.action_id}")
    asyncio.run(bot.confirm_command(second, None))

    assert len(executor.calls) == 1
    assert "❌" in second.message.replies[0]
    assert "استفاده شده" in second.message.replies[0]


def test_unauthorized_chat_cannot_confirm(settings, quiet_logger):
    store = ConfirmationStore(ttl_s=60)
    executor = RecordingExecutor()
    bot = make_bot(settings, quiet_logger, store, executor)
    action = store.create(
        chat_id=42, tool_name="close_app", arguments={"app": "chrome"}, preview="Close chrome"
    )
    update = FakeUpdate(99, f"/confirm {action.action_id}")

    asyncio.run(bot.confirm_command(update, None))

    assert executor.calls == []
    assert update.message.replies == ["⛔ دسترسی ندارید."]


def test_other_chat_with_allowlist_cannot_consume_foreign_action(settings, quiet_logger):
    wide = Settings.load(
        env={
            "TELEGRAM_BOT_TOKEN": "123456:TESTTOKENabcdefghijklmnopqrstuvwxyz",
            "TELEGRAM_ALLOWED_CHAT_ID": "42, 77",
            "JARVIS_LOG_TYPED_TEXT": "0",
        }
    )
    store = ConfirmationStore(ttl_s=60)
    executor = RecordingExecutor()
    bot = make_bot(wide, quiet_logger, store, executor)
    action = store.create(
        chat_id=42, tool_name="close_app", arguments={"app": "chrome"}, preview="Close chrome"
    )
    update = FakeUpdate(77, f"/confirm {action.action_id}")

    asyncio.run(bot.confirm_command(update, None))

    assert executor.calls == []
    assert "متعلق به این چت نیست" in update.message.replies[0]
    assert store.get(action.action_id).status == "pending"


def test_expired_confirmation_is_refused(settings, quiet_logger):
    now = {"value": 0.0}
    store = ConfirmationStore(ttl_s=5.0, clock=lambda: now["value"])
    executor = RecordingExecutor()
    bot = make_bot(settings, quiet_logger, store, executor)
    action = store.create(
        chat_id=42, tool_name="close_app", arguments={"app": "chrome"}, preview="Close chrome"
    )
    now["value"] = 30.0
    update = FakeUpdate(42, f"/confirm {action.action_id}")

    asyncio.run(bot.confirm_command(update, None))

    assert executor.calls == []
    assert "مهلت" in update.message.replies[0]


def test_cancel_command_cancels_pending_action(settings, quiet_logger):
    store = ConfirmationStore(ttl_s=60)
    executor = RecordingExecutor()
    bot = make_bot(settings, quiet_logger, store, executor)
    action = store.create(
        chat_id=42, tool_name="close_app", arguments={"app": "chrome"}, preview="Close chrome"
    )

    cancel_update = FakeUpdate(42, f"/cancel {action.action_id}")
    asyncio.run(bot.cancel_command(cancel_update, None))
    assert "لغو" in cancel_update.message.replies[0]

    confirm_update = FakeUpdate(42, f"/confirm {action.action_id}")
    asyncio.run(bot.confirm_command(confirm_update, None))
    assert executor.calls == []
    assert "لغو" in confirm_update.message.replies[0]


def test_confirm_without_id_shows_usage(settings, quiet_logger):
    store = ConfirmationStore(ttl_s=60)
    bot = make_bot(settings, quiet_logger, store)
    update = FakeUpdate(42, "/confirm")
    asyncio.run(bot.confirm_command(update, None))
    assert "/confirm ACTION_ID" in update.message.replies[0]
