"""Phase 3 performance optimisation tests.

Covers: dynamic tool selection, deterministic single-step completion, Ollama
keep-alive/num_predict/client reuse, startup warm-up, performance profiling,
deterministic command fast path, CDP connection reuse, async non-blocking typing
indicator, concurrent request isolation, and messaging condition-based waits.
All external services (Telegram, Ollama, Chrome, desktop) are mocked.
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

import jarvis.agent as agent_module
from jarvis.agent import Agent, llm_chat, ollama_metrics, warm_up_model
from jarvis.config.settings import Settings
from jarvis.core import router
from jarvis.core.confirmations import ConfirmationStore
from jarvis.core.context import ToolContext
from jarvis.core.executor import Executor, Risk, ToolSpec
from jarvis.core.perf import RequestProfiler, log_performance, summarize_records
from jarvis.core.result import ToolResult
from jarvis.fastpath import parse_command
from jarvis.telegram_bot import JarvisBot
from jarvis.tools.specs import SPECS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def tool_call(name: str, **args) -> dict:
    return {"function": {"name": name, "arguments": args}}


def response(*, content: str = "", tool_calls: list[dict] | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"message": message}


def make_executor(handler=None, name: str = "minimize_app"):
    spec = ToolSpec(
        name=name,
        description="test tool",
        parameters={
            "type": "object",
            "properties": {"app": {"type": "string"}},
            "required": ["app"],
        },
        handler=handler or (lambda app: ToolResult.ok(name, f"{name} {app}", verified=True)),
        risk=Risk.LOW,
        timeout_s=5.0,
    )
    return Executor([spec])


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_phase3_settings_defaults_and_env_overrides():
    defaults = Settings.load(env={})
    assert defaults.ollama_keep_alive == "5m"
    assert defaults.ollama_num_predict == 1024
    assert defaults.enable_model_warmup is True
    assert defaults.enable_performance_logging is True
    assert defaults.browser_wait_timeout_s == 6.0
    assert defaults.tool_routing_enabled is True
    assert defaults.fastpath_enabled is True

    overridden = Settings.load(
        env={
            "JARVIS_OLLAMA_KEEP_ALIVE": "30m",
            "JARVIS_OLLAMA_NUM_PREDICT": "256",
            "JARVIS_ENABLE_MODEL_WARMUP": "0",
            "JARVIS_ENABLE_PERFORMANCE_LOGGING": "0",
            "JARVIS_BROWSER_WAIT_TIMEOUT": "2.5",
            "JARVIS_TOOL_ROUTING_ENABLED": "0",
            "JARVIS_FASTPATH_ENABLED": "0",
        }
    )
    assert overridden.ollama_keep_alive == "30m"
    assert overridden.ollama_num_predict == 256
    assert overridden.enable_model_warmup is False
    assert overridden.enable_performance_logging is False
    assert overridden.browser_wait_timeout_s == 2.5
    assert overridden.tool_routing_enabled is False
    assert overridden.fastpath_enabled is False
    assert "TELEGRAM_BOT_TOKEN" not in str(overridden.safe_summary())


# ---------------------------------------------------------------------------
# Dynamic tool routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, category",
    [
        ("Minimize Chrome", "apps"),
        ("Maximize Notepad", "apps"),
        ("Switch to Notepad", "apps"),
        ("Show me all running applications.", "system_info"),
        ("Get mouse position", "system_info"),
        ("Take a screenshot", "system_info"),
        ("List browser tabs", "browser_tabs"),
        ("Search Google for FastAPI tutorials.", "google_search"),
        ("Open https://example.com", "browser_navigation"),
        ("Write this message to Saved Messages but do not send it: hi", "telegram_web"),
        ("Send Ali a message saying hello", "messaging"),
        ("Find a contact named Ali", "messaging"),
        ("Search Eitaa for Ali", "eitaa_web"),
        ("write hello", "computer"),
        ("hello how are you", "general"),
    ],
)
def test_router_classifies_representative_requests(text, category):
    decision = router.classify_request(text)
    assert decision.category == category


def test_router_narrows_tool_sets_significantly():
    decision = router.classify_request("Minimize Chrome")
    assert decision.specific and decision.single_step
    names = set(decision.tools)
    assert "minimize_app" in names
    assert "telegram_web_send_message" not in names
    assert "browser_search_google" not in names
    assert "eitaa_web_prepare_message" not in names
    assert len(names) < len(SPECS) // 2


def test_router_keeps_all_tools_for_multi_step_workflows():
    for text in (
        "Open Chrome, search Google for FastAPI, and open the first three results in separate tabs.",
        "SQLAlchemy را جستجو کن و دو نتیجه اول را باز کن",
        "search FastAPI then open the first result",
    ):
        decision = router.classify_request(text)
        assert decision.category == "workflow"
        assert decision.tools is None
        assert decision.specific is False


def test_router_falls_back_to_all_tools_when_none_match():
    schemas = {spec.name: spec.ollama_schema() for spec in SPECS}
    decision = router.classify_request("hello there")
    selected, effective = router.resolve_tool_schemas(decision, schemas)
    assert len(selected) == len(SPECS)
    assert effective.specific is False

    # A narrowed category with no registered tools also falls back safely.
    single = {"type_text": schemas["type_text"]}
    narrow = router.classify_request("Minimize Chrome")
    selected, effective = router.resolve_tool_schemas(narrow, single)
    assert [item["function"]["name"] for item in selected] == ["type_text"]
    assert effective.specific is False


# ---------------------------------------------------------------------------
# Executor schema caching
# ---------------------------------------------------------------------------


def test_executor_schemas_are_cached_and_subsettable():
    executor = Executor(SPECS)
    try:
        first = executor.schemas()
        second = executor.schemas()
        assert first is not second  # new list, cached schema objects
        assert first[0] is second[0]
        subset = executor.schemas_for(["minimize_app", "does_not_exist"])
        assert [item["function"]["name"] for item in subset] == ["minimize_app"]
        assert executor.schemas_for(None) == executor.schemas()
    finally:
        executor.close()


# ---------------------------------------------------------------------------
# Agent: fewer LLM round trips without skipping verification or failures
# ---------------------------------------------------------------------------


def test_agent_completes_simple_routed_tool_call_without_a_second_llm_call(
    settings: Settings, monkeypatch
):
    calls: list[dict] = []

    def fake_chat(messages, *, tools, settings):
        calls.append({"tools": tools})
        return response(tool_calls=[tool_call("minimize_app", app="notepad")])

    monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
    executor = make_executor()
    try:
        agent = Agent(executor, settings=settings)
        reply = agent.handle("Minimize Notepad", [], ToolContext(request_id="r"))
    finally:
        executor.close()

    assert len(calls) == 1
    assert reply.failed is False
    assert reply.deterministic is True
    assert [item.action for item in reply.results] == ["minimize_app"]
    assert "minimize_app" in reply.text


def test_agent_still_asks_the_model_when_the_tool_fails(settings: Settings, monkeypatch):
    replies = [
        response(tool_calls=[tool_call("minimize_app", app="notepad")]),
        response(content="failed"),
    ]
    count = {"n": 0}

    def fake_chat(messages, *, tools, settings):
        count["n"] += 1
        return replies.pop(0)

    monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
    executor = make_executor(handler=lambda app: ToolResult.fail("minimize_app", "no window", error_code="app_not_found"))
    try:
        agent = Agent(executor, settings=settings)
        reply = agent.handle("Minimize Notepad", [], ToolContext(request_id="r"))
    finally:
        executor.close()

    assert count["n"] == 2
    assert reply.failed is True
    assert reply.deterministic is False
    assert "ناموفق" in reply.text


def test_agent_keeps_looping_for_typing_requests(settings: Settings, monkeypatch):
    replies = [
        response(tool_calls=[tool_call("minimize_app", app="notepad")]),
        response(content="done"),
    ]
    count = {"n": 0}

    def fake_chat(messages, *, tools, settings):
        count["n"] += 1
        return replies.pop(0)

    monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
    executor = make_executor()
    try:
        agent = Agent(executor, settings=settings)
        reply = agent.handle("بنویس hello", [], ToolContext(request_id="r"))
    finally:
        executor.close()

    # "write/بنویس" is routed to the computer category but type_text is not a
    # terminal tool, so the normal two-step loop is preserved.
    assert count["n"] == 2
    assert reply.failed is False


def test_agent_sends_only_routed_tools_to_the_model(settings: Settings, monkeypatch):
    seen_tools: list[list[str]] = []

    def fake_chat(messages, *, tools, settings):
        seen_tools.append([item["function"]["name"] for item in tools])
        return response(content="ok")

    monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
    executor = Executor(SPECS, settings=settings)
    try:
        agent = Agent(executor, settings=settings)
        agent.handle("Search Google for FastAPI tutorials.", [], ToolContext(request_id="r"))
        agent.handle("Minimize Chrome", [], ToolContext(request_id="r2"))
        agent.handle("hello", [], ToolContext(request_id="r3"))
    finally:
        executor.close()

    assert "browser_search_google" in seen_tools[0]
    assert "telegram_web_send_message" not in seen_tools[0]
    assert "minimize_app" in seen_tools[1]
    assert "browser_search_google" not in seen_tools[1]
    assert len(seen_tools[2]) == len(SPECS)


def test_agent_routing_can_be_disabled(settings: Settings, monkeypatch):
    seen: list[int] = []

    def fake_chat(messages, *, tools, settings):
        seen.append(len(tools))
        return response(content="ok")

    monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
    disabled = Settings(**{**settings.__dict__, "tool_routing_enabled": False})
    executor = Executor(SPECS, settings=disabled)
    try:
        agent = Agent(executor, settings=disabled)
        agent.handle("Minimize Chrome", [], ToolContext(request_id="r"))
    finally:
        executor.close()
    assert seen == [len(SPECS)]


# ---------------------------------------------------------------------------
# Ollama transport: keep-alive, num_predict, connection reuse, warm-up
# ---------------------------------------------------------------------------


def install_fake_ollama(monkeypatch, *, behavior: str = "ok"):
    created: list[dict] = []
    chats: list[dict] = []

    class FakeClient:
        def __init__(self, timeout=None) -> None:
            self.timeout = timeout
            created.append({"timeout": timeout})

        def chat(self, **kwargs):
            chats.append(kwargs)
            if behavior == "fail":
                raise ConnectionError("connection refused")
            return {
                "message": {"role": "assistant", "content": "OK"},
                "load_duration": 700_000_000,
                "prompt_eval_count": 123,
                "eval_count": 4,
            }

        def list(self):
            return {"models": [{"name": "llama3.2:latest"}]}

    module = types.ModuleType("ollama")
    module.Client = FakeClient
    monkeypatch.setitem(sys.modules, "ollama", module)
    return created, chats


def test_llm_chat_reuses_the_client_and_passes_keep_alive_and_num_predict(
    settings: Settings, monkeypatch
):
    created, chats = install_fake_ollama(monkeypatch)
    tuning = Settings(
        **{
            **settings.__dict__,
            "ollama_keep_alive": "30m",
            "ollama_num_predict": 321,
        }
    )
    messages = [{"role": "user", "content": "hi"}]
    llm_chat(messages, tools=[], settings=tuning)
    llm_chat(messages, tools=[], settings=tuning)

    assert len(created) == 1
    assert len(chats) == 2
    assert all(call["keep_alive"] == "30m" for call in chats)
    assert all(call["options"]["num_predict"] == 321 for call in chats)
    assert all(call["options"]["num_ctx"] == tuning.ollama_num_ctx for call in chats)


def test_llm_chat_uses_a_new_client_when_the_module_changes(settings: Settings, monkeypatch):
    created_a, _ = install_fake_ollama(monkeypatch)
    llm_chat([{"role": "user", "content": "a"}], tools=[], settings=settings)
    created_b, _ = install_fake_ollama(monkeypatch)
    llm_chat([{"role": "user", "content": "b"}], tools=[], settings=settings)
    assert len(created_a) == 1
    assert len(created_b) == 1


def test_warm_up_model_is_single_token_and_bounded(settings: Settings, monkeypatch):
    _, chats = install_fake_ollama(monkeypatch)
    result = warm_up_model(settings)
    assert result["ok"] is True
    assert result["model_loaded"] is False  # load_duration 700ms => cold load
    assert chats[0]["options"]["num_predict"] == 1
    assert chats[0]["keep_alive"] == settings.ollama_keep_alive


def test_warm_up_failure_is_reported_not_raised(settings: Settings, monkeypatch):
    install_fake_ollama(monkeypatch, behavior="fail")
    result = warm_up_model(settings)
    assert result["ok"] is False
    assert "refused" in result["error"]


def test_ollama_metrics_extracts_safe_facts():
    metrics = ollama_metrics(
        {"load_duration": 2_000_000, "prompt_eval_count": 10, "eval_count": 3}
    )
    assert metrics == {
        "model_load_ms": 2.0,
        "model_loaded": True,
        "prompt_tokens": 10,
        "eval_tokens": 3,
    }


# ---------------------------------------------------------------------------
# Performance profiler
# ---------------------------------------------------------------------------


def test_profiler_records_stages_and_only_safe_facts(tmp_path):
    class RecordingLogger:
        def __init__(self) -> None:
            self.records: list[dict] = []

        def info(self, event, **fields):
            record = {"event": event, **fields}
            self.records.append(record)
            return record

    logger = RecordingLogger()
    profiler = RequestProfiler("corr-123")
    with profiler.stage("llm_wait"):
        pass
    profiler.add("telegram_send", 12.5)
    profiler.fact("route", "llm")
    profiler.fact("tools_included", 8)
    profiler.fact("tool_names", ["minimize_app"])
    profiler.fact("model_loaded", True)
    # Non-whitelisted (potentially sensitive) keys are ignored.
    profiler.fact("text", "secret message body")
    profiler.fact("password", "hunter2")
    profiler.count_llm_round()

    log_performance(logger, profiler, enabled=True)
    assert len(logger.records) == 1
    record = logger.records[0]
    assert record["event"] == "performance"
    assert record["correlation_id"] == "corr-123"
    assert record["route"] == "llm"
    assert record["tools_included"] == 8
    assert record["tool_names"] == ["minimize_app"]
    assert record["llm_rounds"] == 1
    assert record["total_ms"] >= 0
    assert "llm_wait" in record["stages_ms"]
    assert "telegram_send" in record["stages_ms"]
    assert "secret message body" not in str(record)
    assert "hunter2" not in str(record)

    log_performance(logger, profiler, enabled=False)
    assert len(logger.records) == 1


def test_summarize_records_computes_p50_p95_and_groups():
    records = [
        {"event": "performance", "total_ms": 100, "route": "llm", "model_loaded": True,
         "stages_ms": {"llm_wait": 80}, "tool_names": ["minimize_app"], "llm_rounds": 1,
         "tools_included": 8},
        {"event": "performance", "total_ms": 300, "route": "fast_path", "model_loaded": False,
         "stages_ms": {"processing": 5}, "tool_names": ["list_applications"]},
        {"event": "user_request"},  # ignored
    ]
    summary = summarize_records(records)
    assert summary["requests"] == 2
    assert summary["total"]["max_ms"] == 300.0
    assert summary["total"]["p50_ms"] == 200.0
    assert summary["by_route"]["llm"]["count"] == 1
    assert summary["cold_start"]["count"] == 1
    assert summary["warm"]["count"] == 1
    assert summary["stages"]["llm_wait"]["avg_ms"] == 80.0
    assert summary["by_tool_e2e"]["minimize_app"]["count"] == 1


# ---------------------------------------------------------------------------
# Deterministic fast path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, tool",
    [
        ("Minimize Chrome", "minimize_app"),
        ("Minimize Notepad", "minimize_app"),
        ("Maximize Notepad", "maximize_app"),
        ("Restore Chrome", "restore_app"),
        ("Switch to Notepad", "switch_to_app"),
        ("Show me all running applications.", "list_applications"),
        ("List browser tabs", "browser_list_tabs"),
        ("Get mouse position", "get_mouse_position"),
        ("Take a screenshot", "take_screenshot"),
        ("اسکرین‌شات بگیر", "take_screenshot"),
        ("موقعیت موس", "get_mouse_position"),
        ("کروم را کوچک کن", "minimize_app"),
        ("نوت پد را بزرگ کن", "maximize_app"),
    ],
)
def test_fastpath_maps_unambiguous_commands(text, tool):
    plan = parse_command(text)
    assert plan is not None
    assert plan["tool"] == tool
    spec = {item.name: item for item in SPECS}[tool]
    assert spec.requires_confirmation is False
    assert spec.risk != Risk.HIGH


def test_fastpath_extracts_known_application_names_canonically():
    assert parse_command("Minimize Chrome")["args"] == {"app": "chrome"}
    assert parse_command("کروم را کوچک کن")["args"] == {"app": "chrome"}
    assert parse_command("Notepad را بزرگ کن")["args"] == {"app": "notepad"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "hi",
        "سلام!",
        "write hello",
        "Minimize FooBarUnknownApp",
        "Open Notepad and write hello",
        "Close Notepad",
        "Notepad را ببند",
        "Search Google for FastAPI",
        "open a new tab",
        "تب",
        "remove the old tab",
    ],
)
def test_fastpath_never_matches_ambiguous_or_sensitive_commands(text):
    assert parse_command(text) is None


def test_typing_fastpath_does_not_swallow_a_messaging_draft_request():
    from jarvis.fastpath import parse_direct_typing_command

    assert parse_direct_typing_command(
        "Write this message to Saved Messages but do not send it: JARVIS performance test."
    ) is None
    assert parse_direct_typing_command("write hello to Ali and do not send") is None
    # Plain typing still works.
    assert parse_direct_typing_command("write hello") == {"text": "hello", "press_enter": False}


def test_fastpath_parser_is_fast():
    import time

    command = "Minimize Notepad"
    started = time.perf_counter()
    for _ in range(1000):
        assert parse_command(command) is not None
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert elapsed_ms / 1000 < 1.0  # well under 1 ms per parse


# ---------------------------------------------------------------------------
# Telegram transport: fast path through the executor, async safety
# ---------------------------------------------------------------------------


class FakeChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.actions: list[dict] = []
        self.delay_s = 0.0

    async def send_action(self, **kwargs) -> None:
        self.actions.append(kwargs)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)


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
    def __init__(self, reply=None, delay_s: float = 0.0) -> None:
        from jarvis.agent import AgentReply

        self.reply = reply or AgentReply(text="ok")
        self.calls: list[str] = []
        self.delay_s = delay_s

    def handle(self, user_text, history=None, context=None):
        import time

        if self.delay_s:
            time.sleep(self.delay_s)
        self.calls.append(user_text)
        return self.reply


class FakeExecutor:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
        self.calls: list[tuple] = []

    def run(self, name, args, context=None):
        self.calls.append((name, args, context))
        return self.result


class RecordingLogger:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def event(self, event, level="INFO", **fields):
        record = {"event": event, "level": level, **fields}
        self.records.append(record)
        return record

    def info(self, event, **fields):
        return self.event(event, "INFO", **fields)

    def warning(self, event, **fields):
        return self.event(event, "WARNING", **fields)

    def error(self, event, **fields):
        return self.event(event, "ERROR", **fields)


def test_bot_fastpath_command_runs_through_the_executor_without_the_agent(
    settings: Settings,
):
    executor = FakeExecutor(ToolResult.ok("minimize_app", "«chrome» کوچک شد.", verified=True))
    agent = FakeAgent()
    logger = RecordingLogger()
    bot = JarvisBot(agent, executor, settings=settings, logger=logger)
    update = FakeUpdate(42, "Minimize Chrome")

    asyncio.run(bot.message_handler(update, None))

    assert agent.calls == []
    assert len(executor.calls) == 1
    name, args, context = executor.calls[0]
    assert name == "minimize_app"
    assert args == {"app": "chrome"}
    assert context.source == "fast_path"
    assert "کوچک شد" in update.message.replies[0]
    # Fast path skips the typing indicator entirely.
    assert update.effective_chat.actions == []
    perf = [record for record in logger.records if record["event"] == "performance"]
    assert perf and perf[0]["route"] == "fast_path"
    assert perf[0]["tool_names"] == ["minimize_app"]
    assert "Minimize Chrome" not in str(perf[0])


def test_bot_fastpath_failure_is_reported(settings: Settings):
    executor = FakeExecutor(
        ToolResult.fail("minimize_app", "برنامه باز نیست", error_code="app_not_found")
    )
    bot = JarvisBot(FakeAgent(), executor, settings=settings, logger=RecordingLogger())
    update = FakeUpdate(42, "Minimize Chrome")

    asyncio.run(bot.message_handler(update, None))

    assert "ناموفق" in update.message.replies[0]
    assert "app_not_found" in update.message.replies[0]


def test_fastpath_can_be_disabled(settings: Settings):
    disabled = Settings(**{**settings.__dict__, "fastpath_enabled": False})
    from jarvis.agent import AgentReply

    agent = FakeAgent(reply=AgentReply(text="from agent"))
    executor = FakeExecutor(ToolResult.ok("minimize_app", "ok", verified=True))
    bot = JarvisBot(agent, executor, settings=disabled, logger=RecordingLogger())
    update = FakeUpdate(42, "Minimize Chrome")

    asyncio.run(bot.message_handler(update, None))

    assert agent.calls == ["Minimize Chrome"]
    assert executor.calls == []
    assert update.message.replies == ["from agent"]


def test_typing_indicator_does_not_block_the_request(settings: Settings):
    from jarvis.agent import AgentReply

    agent = FakeAgent(reply=AgentReply(text="answer"))
    executor = FakeExecutor(ToolResult.ok("type_text", "typed"))
    bot = JarvisBot(agent, executor, settings=settings, logger=RecordingLogger())
    update = FakeUpdate(42, "hello")
    update.effective_chat.delay_s = 0.3  # slow Telegram typing call

    import time as _time

    started = _time.perf_counter()
    asyncio.run(bot.message_handler(update, None))
    elapsed = _time.perf_counter() - started

    assert update.message.replies == ["answer"]
    assert elapsed < 0.2
    assert update.effective_chat.actions == [{"action": "typing"}]


def test_unauthorized_fastpath_command_is_still_denied(settings: Settings):
    executor = FakeExecutor(ToolResult.ok("minimize_app", "ok"))
    bot = JarvisBot(FakeAgent(), executor, settings=settings, logger=RecordingLogger())
    update = FakeUpdate(99, "Minimize Chrome")

    asyncio.run(bot.message_handler(update, None))

    assert executor.calls == []
    assert update.message.replies == ["⛔ دسترسی ندارید."]


# ---------------------------------------------------------------------------
# Browser: CDP session reuse
# ---------------------------------------------------------------------------


def test_browser_manager_reuses_one_cdp_session_and_reconnects_on_failure(monkeypatch):
    from jarvis.tools.browser import manager as manager_module
    from jarvis.tools.browser.cdp import BrowserError, BrowserUnavailable
    from jarvis.tools.browser.manager import BrowserManager, PageInfo

    created: list[FakeSession] = []

    class FakeSession:
        def __init__(self, ws_url, timeout_s=10.0) -> None:
            self.ws_url = ws_url
            self.closed = False
            self.fail_next = False
            self.calls = 0
            created.append(self)

        def send(self, method, params=None, *, timeout_s=None):
            self.calls += 1
            if self.fail_next:
                self.fail_next = False
                raise BrowserUnavailable("socket closed")
            if method == "Runtime.evaluate":
                return {"result": {"value": "complete"}}
            raise BrowserError("unexpected", code="cdp_error")

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(manager_module, "CDPSession", FakeSession)
    settings = Settings.load(env={"TELEGRAM_BOT_TOKEN": "x", "JARVIS_BROWSER_PORT": "9"})
    manager = BrowserManager(settings)
    page = PageInfo(id="t1", title="", url="about:blank", ws_url="ws://127.0.0.1:9/devtools/page/t1")

    assert manager.evaluate(page, "x", await_promise=False) == "complete"
    assert manager.evaluate(page, "y", await_promise=False) == "complete"
    assert len(created) == 1  # one websocket for both calls
    assert created[0].calls == 2

    # A dropped connection reconnects exactly once and succeeds.
    created[0].fail_next = True
    assert manager.evaluate(page, "z", await_promise=False) == "complete"
    assert len(created) == 2
    assert created[0].closed is True

    manager.close_sessions()
    assert created[1].closed is True


# ---------------------------------------------------------------------------
# Messaging: condition-based conversation wait keeps recipient matching strict
# ---------------------------------------------------------------------------


def test_wait_for_header_returns_as_soon_as_recipient_matches():
    from jarvis.tools.messaging import base, telegram_web

    class FakeManager:
        settings = Settings.load(env={"TELEGRAM_BOT_TOKEN": "x", "JARVIS_MESSAGING_WAIT": "2"})

        def __init__(self) -> None:
            self.responses = [
                {"title": "Someone Else", "username": "@other", "text": "Someone Else"},
                {"title": "Ali", "username": "@ali_username", "text": "Ali\n@ali_username"},
            ]
            self.calls = 0

        def evaluate(self, page, expression, **kwargs):
            self.calls += 1
            if len(self.responses) > 1:
                return self.responses.pop(0)
            return self.responses[0]

    manager = FakeManager()
    selected = {"title": "Ali", "name": "Ali", "username": "@ali_username"}
    import time

    started = time.perf_counter()
    header = base._wait_for_header(manager, telegram_web.SPEC, object(), selected)
    elapsed = time.perf_counter() - started
    assert header["title"] == "Ali"
    assert manager.calls == 2
    assert elapsed < 0.5


# ---------------------------------------------------------------------------
# Concurrent request isolation (sessions and confirmations stay per chat)
# ---------------------------------------------------------------------------


def test_two_chats_are_processed_concurrently_without_shared_state(settings: Settings):
    from jarvis.agent import AgentReply

    class EchoAgent:
        def handle(self, user_text, history=None, context=None):
            import time

            time.sleep(0.05)
            history.append({"role": "user", "content": user_text})
            return AgentReply(text=f"reply:{user_text}")

    executor = FakeExecutor(ToolResult.ok("type_text", "ok"))
    two_chats = Settings(
        **{**settings.__dict__, "allowed_chat_ids": frozenset({42, 43})}
    )
    bot = JarvisBot(EchoAgent(), executor, settings=two_chats, logger=RecordingLogger())

    async def run() -> tuple[FakeUpdate, FakeUpdate]:
        first = FakeUpdate(42, "one")
        second = FakeUpdate(43, "two")
        await asyncio.gather(
            bot.message_handler(first, None),
            bot.message_handler(second, None),
        )
        return first, second

    import time

    started = time.perf_counter()
    first, second = asyncio.run(run())
    elapsed = time.perf_counter() - started

    assert first.message.replies == ["reply:one"]
    assert second.message.replies == ["reply:two"]
    # Sessions are isolated per chat.
    assert [m["content"] for m in bot.session(42).history] == ["one"]
    assert [m["content"] for m in bot.session(43).history] == ["two"]
    # Both requests ran in worker threads concurrently (two 50ms sleeps < 0.1s).
    assert elapsed < 0.16


def test_fastpath_never_plans_a_confirmation_requiring_tool():
    # The deterministic parser must never produce a tool that requires /confirm.
    by_name = {spec.name: spec for spec in SPECS}
    for spec in SPECS:
        if spec.requires_confirmation or spec.risk == Risk.HIGH:
            for text in (f"minimize {spec.name}", f"{spec.name}"):
                plan = parse_command(text)
                if plan is not None:
                    assert plan["tool"] != spec.name
    for command in ("Minimize Chrome", "Take a screenshot", "List browser tabs"):
        spec = by_name[parse_command(command)["tool"]]
        assert spec.requires_confirmation is False
        assert spec.risk != Risk.HIGH


def test_validate_keyboard_keys_is_cached():
    from jarvis.core import validate

    first = validate.keyboard_keys()
    second = validate.keyboard_keys()
    assert first is second
