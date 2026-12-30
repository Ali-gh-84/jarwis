"""The single path through which every tool is executed.

    validate  ->  permission  ->  execute (timeout)  ->  retry  ->  verify  ->  log

Guarantees enforced here, not in a prompt:

* Arguments are validated before any side effect, so malformed model output cannot
  reach pyautogui (see core.validate for the concrete bugs this fixes).
* Every execution is bounded by a timeout and recorded with duration and attempt count.
* Retries only happen for tools that declare themselves idempotent. Typing, key
  presses and clicks are never retried, because a retry would type twice.
* A verifier can refute a handler's claim: if reality disagrees, the result becomes
  ``success=False`` with ``error_code="verification_failed"`` no matter what the
  handler returned.
* ``run()`` never raises and never returns a non-envelope.
* GUI tools are serialized through a single worker thread: one mouse and one keyboard
  cannot be driven by two requests at the same time.
"""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable, Iterable, Mapping

from jarvis.config.settings import Settings, get_settings
from jarvis.core.confirmations import ConfirmationStore
from jarvis.core.context import ToolContext
from jarvis.core.errors import (
    PermissionDenied,
    ToolExecutionError,
    ToolTimeout,
    ToolValidationError,
    UnknownToolError,
)
from jarvis.core.logger import JsonlLogger, get_logger, new_request_id
from jarvis.core.result import ToolResult, coerce_result
from jarvis.core.validate import Validator, schema_for_ollama
from jarvis.core.verifier import Verification, unverifiable


class Risk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


Handler = Callable[..., Any]
VerifierFn = Callable[[dict[str, Any], ToolResult, ToolContext], Verification]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Mapping[str, Any]
    handler: Handler
    risk: Risk = Risk.LOW
    timeout_s: float | None = None
    max_attempts: int = 1
    retryable_codes: frozenset[str] = field(default_factory=frozenset)
    verifier: VerifierFn | None = None
    accepts_context: bool = False
    requires_confirmation: bool = False
    # Builds the human-readable preview shown in the confirmation prompt.
    confirmation_preview: Callable[[dict[str, Any]], str] | None = None
    # True for tools that can be repeated without duplicating a side effect.
    idempotent: bool = False

    def ollama_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description.strip(),
                "parameters": schema_for_ollama(self.parameters),
            },
        }


class Executor:
    def __init__(
        self,
        specs: Iterable[ToolSpec],
        *,
        settings: Settings | None = None,
        logger: JsonlLogger | None = None,
        max_workers: int = 1,
        confirmations: ConfirmationStore | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.log = logger or get_logger()
        self.confirmations = confirmations
        self._specs: dict[str, ToolSpec] = {}
        self._validators: dict[str, Validator] = {}

        for spec in specs:
            if spec.name in self._specs:
                raise ValueError(f"duplicate tool name: {spec.name}")
            self._specs[spec.name] = spec
            self._validators[spec.name] = Validator(
                spec.parameters, max_text_chars=self.settings.max_text_chars
            )

        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="jarvis-tool")
        self._pool_lock = threading.Lock()
        # Model-facing schemas are built and stripped once, not per request.
        self._schema_by_name: dict[str, dict[str, Any]] = {
            name: spec.ollama_schema() for name, spec in self._specs.items()
        }
        self._schema_list: list[dict[str, Any]] = list(self._schema_by_name.values())

    # ------------------------------------------------------------------
    @property
    def specs(self) -> dict[str, ToolSpec]:
        return dict(self._specs)

    def schemas(self) -> list[dict[str, Any]]:
        return list(self._schema_list)

    def schemas_for(self, names: Iterable[str] | None) -> list[dict[str, Any]]:
        """Return cached schemas for a subset of tools (unknown names ignored)."""

        if names is None:
            return list(self._schema_list)
        return [self._schema_by_name[name] for name in names if name in self._schema_by_name]

    def tool_names(self) -> list[str]:
        return list(self._specs)

    def close(self) -> None:
        with self._pool_lock:
            self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------
    def _submit(self, handler: Handler, kwargs: dict[str, Any]) -> Future:
        with self._pool_lock:
            pool = self._pool
        return pool.submit(handler, **kwargs)

    def _replace_pool(self) -> None:
        """Abandon a pool whose worker is stuck after a timeout.

        A blocked worker thread cannot be killed in Python, so the only way to keep
        the bot serving later commands is to use a fresh pool. The abandoned call may
        still complete its side effect later; that is logged as
        ``stuck_tool_thread_abandoned`` so a surprising late action can be traced.
        """

        with self._pool_lock:
            old_pool = self._pool
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-tool")
        try:
            old_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    def run(
        self,
        name: str,
        raw_args: Any,
        context: ToolContext | None = None,
    ) -> ToolResult:
        context = context or ToolContext(request_id=new_request_id())
        started = time.monotonic()

        spec = self._specs.get(name)
        if spec is None:
            error = UnknownToolError(
                f"unknown tool {name!r}; available: {', '.join(sorted(self._specs))}"
            )
            result = ToolResult.from_exception(name or "unknown", error)
            return self._finalize(name or "unknown", result, context, started, attempts=0)

        self.log.info(
            "tool_start",
            request_id=context.request_id,
            tool=name,
            risk=str(spec.risk),
            args=raw_args,
            context=context.describe(),
        )

        # 1. Validation -------------------------------------------------
        try:
            args = self._validators[name].validate(raw_args)
        except ToolValidationError as exc:
            result = ToolResult.from_exception(name, exc)
            result.data = {"received": raw_args, "issues": exc.details.get("issues", [])}
            self.log.warning(
                "tool_rejected",
                request_id=context.request_id,
                tool=name,
                error_code=exc.code,
                error=exc.message,
                received=raw_args,
            )
            return self._finalize(name, result, context, started, attempts=0)

        # 2. Permission / centralized confirmation policy --------------
        try:
            pending_result = self._check_permission(spec, args, context)
        except PermissionDenied as exc:
            result = ToolResult.from_exception(name, exc)
            self.log.warning(
                "tool_denied",
                request_id=context.request_id,
                tool=name,
                risk=str(spec.risk),
                reason=exc.message,
            )
            return self._finalize(name, result, context, started, attempts=0)

        if pending_result is not None:
            return self._finalize(name, pending_result, context, started, attempts=0)

        # 3. Execution with timeout, retries and verification -----------
        timeout = spec.timeout_s or self.settings.tool_timeout_s
        attempts = 0
        result: ToolResult | None = None

        while True:
            attempts += 1
            attempt_started = time.monotonic()

            try:
                kwargs = dict(args)
                if spec.accepts_context:
                    kwargs["context"] = context

                future = self._submit(spec.handler, kwargs)
                try:
                    payload = future.result(timeout=timeout)
                except FutureTimeout as exc:
                    future.cancel()
                    self.log.error(
                        "tool_timeout",
                        request_id=context.request_id,
                        tool=name,
                        timeout_s=timeout,
                        attempt=attempts,
                    )
                    self._replace_pool()
                    raise ToolTimeout(
                        f"{name} did not finish within {timeout:.1f}s"
                    ) from exc

                result = coerce_result(name, payload)

            except BaseException as exc:  # noqa: BLE001 - converted to an envelope
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                error_code = getattr(exc, "code", None)
                if error_code == "tool_exception" and not getattr(exc, "code", None):
                    error_code = None
                result = ToolResult.from_exception(name, exc)

            result.duration_ms = int((time.monotonic() - attempt_started) * 1000)
            result.attempts = attempts

            if result.success:
                break

            if not self._should_retry(spec, result, attempts):
                break

            delay = self._retry_delay(attempts)
            self.log.warning(
                "tool_retry",
                request_id=context.request_id,
                tool=name,
                attempt=attempts,
                next_attempt=attempts + 1,
                delay_s=round(delay, 3),
                error_code=result.error_code,
                error=result.error,
            )
            time.sleep(delay)

        # 4. Verification ------------------------------------------------
        if result.success and spec.verifier is not None:
            verification = self._verify(spec, args, result, context)
            result.data = dict(result.data or {})
            result.data["verification"] = verification.as_dict()

            if verification.verifiable and not verification.ok:
                result = ToolResult.fail(
                    name,
                    f"{result.message} - verification failed: {verification.detail}",
                    error=verification.detail,
                    error_code="verification_failed",
                    data=result.data,
                )
                result.attempts = attempts
                result.duration_ms = int((time.monotonic() - started) * 1000)
            elif not verification.verifiable:
                # Honest reporting: the action is reported as done but explicitly
                # NOT verified, so nothing downstream can claim confirmation.
                result.verified = False
                result.data["verified_note"] = verification.detail
            else:
                result.verified = True

            self.log.info(
                "verification",
                request_id=context.request_id,
                tool=name,
                **verification.as_dict(),
            )

        return self._finalize(name, result, context, started, attempts=attempts)

    # ------------------------------------------------------------------
    def _check_permission(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        context: ToolContext,
    ) -> ToolResult | None:
        """Central risk policy.

        LOW runs. MEDIUM runs unless it declares ``requires_confirmation``. HIGH and
        any tool that declares ``requires_confirmation`` must be confirmed through
        the pending-action store. Without a store (or without a chat binding) the
        action is refused, exactly like the previous fail-closed behaviour.

        Returns a ``confirmation_required`` failure envelope when a pending action
        was created; raises PermissionDenied when confirmation is impossible or the
        supplied confirmation does not match this exact call.
        """

        needs_confirmation = spec.requires_confirmation or spec.risk == Risk.HIGH
        if not needs_confirmation:
            return None

        confirmed_id = context.metadata.get("confirmed_action_id")
        if confirmed_id:
            if self.confirmations is not None and self.confirmations.authorize(
                str(confirmed_id),
                chat_id=context.chat_id,
                tool_name=spec.name,
                arguments=args,
            ):
                return None
            raise PermissionDenied(
                f"{spec.name}: the supplied confirmation does not match this action",
                tool=spec.name,
                risk=str(spec.risk),
            )

        if self.confirmations is None or context.chat_id is None:
            raise PermissionDenied(
                f"{spec.name} is a {spec.risk} risk action and requires explicit "
                "user confirmation",
                tool=spec.name,
                risk=str(spec.risk),
            )

        try:
            preview = (
                spec.confirmation_preview(dict(args))
                if spec.confirmation_preview is not None
                else f"Action: {spec.name}\nArguments: {args}"
            )
        except Exception as exc:  # a broken preview must not skip confirmation
            self.log.error(
                "confirmation_preview_failed",
                request_id=context.request_id,
                tool=spec.name,
                error=str(exc),
            )
            raise PermissionDenied(
                f"{spec.name}: could not prepare a safe confirmation preview",
                tool=spec.name,
                risk=str(spec.risk),
            ) from exc

        action = self.confirmations.create(
            chat_id=int(context.chat_id),
            tool_name=spec.name,
            arguments=args,
            preview=str(preview),
            risk=str(spec.risk),
        )
        self.log.info(
            "confirmation_created",
            request_id=context.request_id,
            tool=spec.name,
            risk=str(spec.risk),
            action_id=action.action_id,
            chat_id=context.chat_id,
        )
        return ToolResult.fail(
            spec.name,
            "این عملیات نیاز به تأیید صریح شما دارد و هنوز اجرا نشده است.",
            error_code="confirmation_required",
            data={"confirmation_required": True, "confirmation": action.public_dict()},
        )

    def _should_retry(self, spec: ToolSpec, result: ToolResult, attempts: int) -> bool:
        if attempts >= max(1, spec.max_attempts):
            return False
        if not spec.idempotent:
            return False
        if result.error_code in set(spec.retryable_codes):
            return True
        return result.error_code in {"timeout", "transient", "verification_failed"}

    @staticmethod
    def _retry_delay(attempt: int) -> float:
        base = 0.15 * (2 ** max(0, attempt - 1))
        return min(1.5, base) + random.uniform(0, 0.05)

    def _verify(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        result: ToolResult,
        context: ToolContext,
    ) -> Verification:
        try:
            return spec.verifier(args, result, context)  # type: ignore[misc]
        except Exception as exc:  # a broken verifier must not fake success
            self.log.error(
                "verification_error",
                request_id=context.request_id,
                tool=spec.name,
                error=str(exc),
            )
            return unverifiable(f"verification raised: {exc}")

    def _finalize(
        self,
        name: str,
        result: ToolResult,
        context: ToolContext,
        started: float,
        *,
        attempts: int,
    ) -> ToolResult:
        result.action = result.action or name
        result.attempts = attempts or result.attempts
        result.duration_ms = result.duration_ms or int((time.monotonic() - started) * 1000)

        self.log.info(
            "tool_result",
            request_id=context.request_id,
            tool=name,
            success=result.success,
            verified=result.verified,
            error_code=result.error_code,
            message=result.message,
            attempts=result.attempts,
            duration_ms=result.duration_ms,
            data=result.data,
        )
        return result


def build_executor(specs: Iterable[ToolSpec], settings: Settings | None = None) -> Executor:
    return Executor(specs, settings=settings)
