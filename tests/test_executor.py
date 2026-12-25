from __future__ import annotations

import time

import pytest

from jarvis.config.settings import Settings
from jarvis.core.context import ToolContext
from jarvis.core.errors import RetryableToolError, ToolExecutionError
from jarvis.core.executor import Executor, Risk, ToolSpec
from jarvis.core.result import ToolResult
from jarvis.core.verifier import confirmed, refuted, unverifiable


@pytest.fixture
def executor_factory(settings: Settings):
    created: list[Executor] = []

    def build(spec: ToolSpec) -> Executor:
        executor = Executor([spec], settings=settings)
        created.append(executor)
        return executor

    yield build

    for executor in created:
        executor.close()


def make_spec(handler, **overrides) -> ToolSpec:
    defaults = dict(
        name="demo",
        description="demo tool",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string", "x-preserve": True}},
            "required": ["text"],
        },
        handler=handler,
        risk=Risk.LOW,
        timeout_s=5.0,
    )
    defaults.update(overrides)
    return ToolSpec(**defaults)


# --- happy path ------------------------------------------------------------


def test_successful_run_returns_a_full_envelope(executor_factory):
    executor = executor_factory(
        make_spec(lambda text: ToolResult.ok("demo", f"typed {text}", data={"chars": len(text)},
                                            verified=True))
    )
    result = executor.run("demo", {"text": "hello"}, ToolContext(request_id="r1"))

    assert result.success is True
    assert result.action == "demo"
    assert result.data["chars"] == 5
    assert result.attempts == 1
    assert result.duration_ms >= 0
    assert result.error is None


def test_unknown_defaults_and_bad_types_never_reach_the_handler(executor_factory):
    calls: list[dict] = []

    def handler(text):
        calls.append({"text": text})
        return ToolResult.ok("demo", "ran")

    executor = executor_factory(make_spec(handler))

    bad_argument = executor.run("demo", {"text": "x", "force_new": True}, ToolContext(request_id="r"))
    assert bad_argument.success is False
    assert bad_argument.error_code == "invalid_arguments"

    wrong_type = executor.run("demo", {"text": 42}, ToolContext(request_id="r"))
    assert wrong_type.success is False
    assert wrong_type.error_code == "invalid_arguments"

    assert calls == []


def test_unknown_tool_is_reported_not_executed(executor_factory):
    executor = executor_factory(make_spec(lambda text: ToolResult.ok("demo", "x")))
    result = executor.run("does_not_exist", {}, ToolContext(request_id="r"))
    assert result.success is False
    assert result.error_code == "unknown_tool"


def test_handler_returning_none_is_a_failure(executor_factory):
    executor = executor_factory(make_spec(lambda text: None))
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))
    assert result.success is False
    assert result.error_code == "empty_result"


def test_legacy_dict_payloads_are_wrapped(executor_factory):
    executor = executor_factory(make_spec(lambda text: {"success": True, "message": "legacy ok",
                                                        "path": "C:/x.exe"}))
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))
    assert result.success is True
    assert result.data == {"path": "C:/x.exe"}


# --- errors ----------------------------------------------------------------


def test_handler_exception_becomes_a_structured_failure(executor_factory):
    def boom(text):
        raise ValueError("kaboom")

    executor = executor_factory(make_spec(boom))
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))
    assert result.success is False
    assert result.error_code == "tool_exception"
    assert "kaboom" in result.error


def test_timeout_is_enforced(executor_factory):
    def slow(text):
        time.sleep(0.6)
        return ToolResult.ok("demo", "late")

    executor = executor_factory(make_spec(slow, timeout_s=0.05))
    started = time.monotonic()
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))
    elapsed = time.monotonic() - started

    assert result.success is False
    assert result.error_code == "timeout"
    assert elapsed < 0.5


# --- retries ---------------------------------------------------------------


def test_idempotent_tools_retry_transient_failures(executor_factory):
    attempts = {"count": 0}

    def flaky(text):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RetryableToolError("window not ready")
        return ToolResult.ok("demo", "recovered")

    executor = executor_factory(make_spec(flaky, max_attempts=2, idempotent=True))
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))

    assert result.success is True
    assert attempts["count"] == 2
    assert result.attempts == 2


def test_side_effecting_tools_are_never_retried(executor_factory):
    attempts = {"count": 0}

    def once(text):
        attempts["count"] += 1
        raise RetryableToolError("transient")

    # idempotent defaults to False: a retry of typing would type twice.
    executor = executor_factory(make_spec(once, max_attempts=3))
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))

    assert result.success is False
    assert attempts["count"] == 1
    assert result.attempts == 1


# --- verification ----------------------------------------------------------


def test_verifier_can_refute_a_handler_that_claimed_success(executor_factory):
    def lying(text):
        return ToolResult.ok("demo", "typing done", verified=True)

    spec = make_spec(lying, verifier=lambda args, result, ctx: refuted("no foreground window"))
    executor = executor_factory(spec)
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))

    assert result.success is False
    assert result.error_code == "verification_failed"
    assert "verification failed" in result.message


def test_unverifiable_effects_are_reported_as_unverified_not_as_failures(executor_factory):
    spec = make_spec(
        lambda text: ToolResult.ok("demo", "key pressed", verified=False),
        verifier=lambda args, result, ctx: unverifiable("cannot read the target buffer"),
    )
    executor = executor_factory(spec)
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))

    assert result.success is True
    assert result.verified is False
    assert result.data["verified_note"] == "cannot read the target buffer"


def test_verifier_confirmation_marks_the_result_verified(executor_factory):
    spec = make_spec(
        lambda text: ToolResult.ok("demo", "opened"),
        verifier=lambda args, result, ctx: confirmed("process running"),
    )
    executor = executor_factory(spec)
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))

    assert result.success is True
    assert result.verified is True


def test_broken_verifier_cannot_create_a_false_success(executor_factory):
    def broken(args, result, ctx):
        raise RuntimeError("verifier exploded")

    spec = make_spec(lambda text: ToolResult.ok("demo", "opened"), verifier=broken)
    executor = executor_factory(spec)
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))

    assert result.verified is False


# --- permission ------------------------------------------------------------


def test_high_risk_tools_are_refused_until_confirmation_exists(executor_factory):
    calls: list[int] = []

    def handler(text):
        calls.append(1)
        return ToolResult.ok("demo", "deleted everything")

    executor = executor_factory(make_spec(handler, risk=Risk.HIGH, requires_confirmation=True))
    result = executor.run("demo", {"text": "x"}, ToolContext(request_id="r"))

    assert result.success is False
    assert result.error_code == "permission_denied"
    assert calls == []


# --- schema exposure -------------------------------------------------------


def test_schemas_expose_only_model_facing_keys(executor_factory):
    executor = executor_factory(make_spec(lambda text: ToolResult.ok("demo", "x")))
    schema = executor.schemas()[0]
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "demo"
    assert "x-preserve" not in schema["function"]["parameters"]["properties"]["text"]
