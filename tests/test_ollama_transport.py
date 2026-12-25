"""Ollama transport tests with a fake ``ollama`` module.

No running Ollama instance is needed. The real integration call is done manually and
documented in JARVIS_PROJECT_AUDIT.md.
"""

from __future__ import annotations

import sys
import types

import pytest

import jarvis.agent as agent_module
from jarvis.agent import health_check, llm_chat, model_names
from jarvis.config.settings import Settings
from jarvis.core.errors import LLMTimeout, LLMUnavailable


class Subscriptable:
    """Mimics ollama's response models: attribute and .get access, not a dict."""

    def __init__(self, data: dict) -> None:
        self._data = data
        for key, value in data.items():
            setattr(self, key, value)

    def get(self, key, default=None):
        return self._data.get(key, default)


def install_fake_ollama(monkeypatch, *, behavior: str) -> None:
    class FakeClient:
        def __init__(self, timeout=None) -> None:
            self.timeout = timeout

        def chat(self, **kwargs):
            if behavior == "timeout":
                raise TimeoutError("timed out")
            if behavior == "refused":
                raise ConnectionError("connection refused")
            return Subscriptable({"message": Subscriptable({"role": "assistant", "content": "OK"})})

        def list(self):
            if behavior in ("timeout", "refused"):
                raise ConnectionError("connection refused")
            return Subscriptable(
                {
                    "models": [
                        Subscriptable({"model": "llama3.2:latest"}),
                        {"name": "qwen3.5:latest"},
                    ]
                }
            )

    module = types.ModuleType("ollama")
    module.Client = FakeClient
    monkeypatch.setitem(sys.modules, "ollama", module)


def test_model_names_reads_ollama_response_models():
    listing = Subscriptable(
        {"models": [Subscriptable({"model": "llama3.2:latest"}), {"name": "qwen3.5:latest"}]}
    )
    assert model_names(listing) == ["llama3.2:latest", "qwen3.5:latest"]


def test_health_check_finds_an_installed_model(settings: Settings, monkeypatch):
    install_fake_ollama(monkeypatch, behavior="ok")
    health = health_check(settings)
    assert health["reachable"] is True
    assert health["model_available"] is True
    assert "llama3.2:latest" in health["models"]


def test_health_check_reports_a_missing_model_as_unavailable(monkeypatch):
    install_fake_ollama(monkeypatch, behavior="ok")
    settings = Settings.load(env={"TELEGRAM_BOT_TOKEN": "x", "JARVIS_OLLAMA_MODEL": "not-installed"})
    health = health_check(settings)
    assert health["reachable"] is True
    assert health["model_available"] is False


def test_health_check_is_non_fatal_when_ollama_is_down(settings: Settings, monkeypatch):
    install_fake_ollama(monkeypatch, behavior="refused")
    health = health_check(settings)
    assert health["reachable"] is False
    assert health["model_available"] is False
    assert "refused" in health["error"]


def test_llm_chat_returns_the_model_response(settings: Settings, monkeypatch):
    install_fake_ollama(monkeypatch, behavior="ok")
    response = llm_chat([{"role": "user", "content": "hi"}], tools=[], settings=settings)
    assert response.get("message").get("content") == "OK"


def test_llm_timeout_is_mapped_to_llm_timeout(settings: Settings, monkeypatch):
    install_fake_ollama(monkeypatch, behavior="timeout")
    with pytest.raises(LLMTimeout):
        llm_chat([{"role": "user", "content": "hi"}], tools=[], settings=settings)


def test_connection_refused_is_mapped_to_llm_unavailable(settings: Settings, monkeypatch):
    install_fake_ollama(monkeypatch, behavior="refused")
    with pytest.raises(LLMUnavailable):
        llm_chat([{"role": "user", "content": "hi"}], tools=[], settings=settings)


def test_tool_calling_loop_runs_end_to_end_with_fake_transport(
    settings: Settings, monkeypatch
):
    """Telegram -> Agent -> LLM (fake) -> real Executor -> tool (stub) -> reply."""

    from jarvis.agent import Agent
    from jarvis.core.context import ToolContext
    from jarvis.core.executor import Executor, Risk, ToolSpec
    from jarvis.core.result import ToolResult

    replies = [
        Subscriptable(
            {
                "message": Subscriptable(
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "type_text",
                                    "arguments": {"text": "hello"},
                                }
                            }
                        ],
                    }
                )
            }
        ),
        Subscriptable(
            {"message": Subscriptable({"role": "assistant", "content": "انجام شد."})}
        ),
    ]
    seen: list[str] = []

    def fake_chat(messages, *, tools, settings):
        seen.append("call")
        return replies.pop(0)

    monkeypatch.setattr(agent_module, "llm_chat", fake_chat)

    spec = ToolSpec(
        name="type_text",
        description="type",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string", "x-preserve": True}},
            "required": ["text"],
        },
        handler=lambda text: ToolResult.ok("type_text", f"typed {text}", verified=False),
        risk=Risk.LOW,
        timeout_s=5,
    )
    executor = Executor([spec], settings=settings)
    try:
        agent = Agent(executor, settings=settings)
        reply = agent.handle("بنویس hello", [], ToolContext(request_id="t"))
    finally:
        executor.close()

    assert seen == ["call", "call"]
    assert reply.failed is False
    assert [item.action for item in reply.results] == ["type_text"]
    assert "قابل تأیید مستقل نبود" in reply.text
