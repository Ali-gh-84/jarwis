"""The agent must never report a success it cannot support.

The regression: the old loop ran one round of tool calls and returned
``final_message.get("content", "انجام شد.")``. If the model's second reply carried more
tool calls (the normal shape of a multi-step request) they were dropped and an empty
content produced a fabricated "انجام شد.".
"""

from __future__ import annotations

import pytest

import jarvis.agent as agent_module
from jarvis.agent import Agent, SYSTEM_PROMPT, render_failures, trim_history
from jarvis.config.settings import Settings
from jarvis.core.context import ToolContext
from jarvis.core.errors import LLMUnavailable
from jarvis.core.executor import Executor, Risk, ToolSpec
from jarvis.core.result import ToolResult


def make_executor(handler, name: str = "open_app") -> Executor:
    spec = ToolSpec(
        name=name,
        description="test tool",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string", "x-preserve": True}},
            "required": ["text"],
        },
        handler=handler,
        risk=Risk.LOW,
        timeout_s=5.0,
    )
    return Executor([spec])


def tool_call(name: str, **args) -> dict:
    return {"function": {"name": name, "arguments": args}}


def response(*, content: str = "", tool_calls: list[dict] | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"message": message}


@pytest.fixture
def scripted(monkeypatch):
    """Feed the agent a scripted list of model replies."""

    def install(replies: list[dict]):
        calls: list[list[dict]] = []

        def fake_chat(messages, *, tools, settings):
            calls.append(list(messages))
            if not replies:
                raise AssertionError("the agent made more model calls than the script provides")
            return replies.pop(0)

        monkeypatch.setattr(agent_module, "llm_chat", fake_chat)
        return calls

    return install


def test_plain_answer_is_returned_unchanged(settings: Settings, scripted):
    scripted([response(content="سلام! چه کاری انجام دهم؟")])
    executor = make_executor(lambda text: ToolResult.ok("open_app", "ok"))
    agent = Agent(executor, settings=settings)

    reply = agent.handle("سلام", [], ToolContext(request_id="r"))

    assert reply.failed is False
    assert reply.text == "سلام! چه کاری انجام دهم؟"
    assert reply.results == []
    executor.close()


def test_failure_is_reported_even_when_the_model_claims_success(settings: Settings, scripted):
    """This is the critical agent rule: the tool result decides, not the model."""

    scripted(
        [
            response(tool_calls=[tool_call("open_app", text="x")]),
            response(content="✅ انجام شد! Chrome باز شد."),
        ]
    )
    executor = make_executor(
        lambda text: ToolResult.fail("open_app", "برنامه پیدا نشد", error_code="app_not_found")
    )
    agent = Agent(executor, settings=settings)

    reply = agent.handle("open chrome", [], ToolContext(request_id="r"))

    assert reply.failed is True
    assert "ناموفق" in reply.text
    assert "برنامه پیدا نشد" in reply.text
    assert reply.text.index("ناموفق") < reply.text.index("مدل")
    executor.close()


def test_second_round_tool_calls_are_executed_not_dropped(settings: Settings, scripted):
    executed: list[str] = []

    def handler(text):
        executed.append(text)
        return ToolResult.ok("open_app", f"did {text}")

    scripted(
        [
            response(tool_calls=[tool_call("open_app", text="first")]),
            response(tool_calls=[tool_call("open_app", text="second")]),
            response(content="هر دو مرحله انجام شد."),
        ]
    )
    executor = make_executor(handler)
    agent = Agent(executor, settings=settings)

    reply = agent.handle("do two things", [], ToolContext(request_id="r"))

    assert executed == ["first", "second"]
    assert len(reply.results) == 2
    assert reply.failed is False
    executor.close()


def test_exhausting_the_round_budget_is_a_failure_not_a_success(settings: Settings, scripted):
    replies = [response(tool_calls=[tool_call("open_app", text=f"step{i}")]) for i in range(10)]
    scripted(replies)

    executor = make_executor(lambda text: ToolResult.ok("open_app", "ok"))
    agent = Agent(executor, settings=settings)
    agent.settings = settings.__class__(**{**settings.__dict__, "max_tool_rounds": 2})

    reply = agent.handle("endless", [], ToolContext(request_id="r"))

    assert reply.failed is True
    assert "انجام شد." not in reply.text
    assert "مراحل مجاز" in reply.text
    executor.close()


def test_model_outage_is_reported_as_a_failure(settings: Settings, monkeypatch):
    def broken(messages, *, tools, settings):
        raise LLMUnavailable("connection refused")

    monkeypatch.setattr(agent_module, "llm_chat", broken)
    executor = make_executor(lambda text: ToolResult.ok("open_app", "ok"))
    agent = Agent(executor, settings=settings)

    reply = agent.handle("hi", [], ToolContext(request_id="r"))

    assert reply.failed is True
    assert "Ollama" in reply.text
    executor.close()


def test_successful_but_unverified_tools_are_flagged(settings: Settings, scripted):
    scripted(
        [
            response(tool_calls=[tool_call("open_app", text="hello")]),
            response(content="انجام شد."),
        ]
    )
    executor = make_executor(lambda text: ToolResult.ok("type_text", "text typed", verified=False))
    agent = Agent(executor, settings=settings)

    reply = agent.handle("بنویس hello", [], ToolContext(request_id="r"))

    assert reply.failed is False
    assert "قابل تأیید مستقل نبود" in reply.text
    executor.close()


def test_tool_results_are_appended_as_tool_messages(settings: Settings, scripted):
    calls = scripted(
        [
            response(tool_calls=[tool_call("open_app", text="hi")]),
            response(content="ok"),
        ]
    )
    executor = make_executor(lambda text: ToolResult.ok("open_app", "ok"))
    agent = Agent(executor, settings=settings)
    history: list[dict] = []

    agent.handle("go", history, ToolContext(request_id="r"))

    assert history[0]["role"] == "system"
    tool_messages = [item for item in history if item.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_name"] == "open_app"
    assert '"success": true' in tool_messages[0]["content"]
    executor.close()


# --- history safety --------------------------------------------------------


def test_trim_history_keeps_the_system_prompt_and_never_orphans_tool_results():
    history: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for index in range(20):
        history.append({"role": "user", "content": f"request {index}"})
        history.append({"role": "assistant", "content": "", "tool_calls": [tool_call("t", text="x")]})
        history.append({"role": "tool", "tool_name": "t", "content": "{}"})

    trimmed = trim_history(history, max_messages=7, max_chars=10_000)

    assert trimmed[0]["role"] == "system"
    assert trimmed[1]["role"] == "user"
    assert not any(
        message.get("role") == "tool" and trimmed[index - 1].get("role") != "assistant"
        for index, message in enumerate(trimmed)
        if index > 0
    )


def test_history_is_trimmed_by_character_budget():
    history = [{"role": "system", "content": "s"}]
    for index in range(10):
        history.append({"role": "user", "content": "x" * 100})

    trimmed = trim_history(history, max_messages=100, max_chars=250)
    assert len(trimmed) < len(history)
    assert trimmed[0]["role"] == "system"


# --- rendering -------------------------------------------------------------


def test_tool_arguments_sent_as_a_json_string_are_parsed(settings: Settings, scripted):
    """Some models send arguments as a JSON string; that must still validate."""

    received: list[str] = []
    scripted(
        [
            response(
                tool_calls=[
                    {"function": {"name": "open_app", "arguments": '{"text": "hello"}'}}
                ]
            ),
            response(content="ok"),
        ]
    )
    executor = make_executor(lambda text: (received.append(text), ToolResult.ok("open_app", "ok"))[1])
    agent = Agent(executor, settings=settings)

    reply = agent.handle("go", [], ToolContext(request_id="r"))

    assert received == ["hello"]
    assert reply.failed is False
    executor.close()


def test_render_failures_lists_both_successes_and_failures():
    text = render_failures(
        [
            ToolResult.ok("open_app", "باز شد"),
            ToolResult.fail("type_text", "تایپ نشد", error_code="focus_failed"),
        ]
    )
    assert "open_app" in text
    assert "type_text" in text
    assert "focus_failed" in text
    assert "❌" in text
