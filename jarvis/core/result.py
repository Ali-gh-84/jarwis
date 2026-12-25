"""The structured tool result envelope.

Every tool returns exactly this shape, and the executor guarantees it even when a
handler returns a bare dict, a string, a list or raises. The five keys requested by
the project spec are always present and keep their meaning:

    {"success": bool, "action": str, "message": str, "data": dict|None, "error": str|None}

Three audit keys are added on top:

    verified     - True only when reality was independently checked and agreed.
                   A tool whose effect cannot be read back (mouse move, key press)
                   reports verified=False. It must never report True.
    attempts     - how many execution attempts were made.
    duration_ms  - wall clock time of the last attempt.

    error_code   - stable machine readable failure code (see core.errors).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass
class ToolResult:
    success: bool
    action: str
    message: str
    data: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    verified: bool = False
    attempts: int = 1
    duration_ms: int = 0

    # -- constructors ---------------------------------------------------
    @classmethod
    def ok(
        cls,
        action: str,
        message: str,
        *,
        data: Mapping[str, Any] | None = None,
        verified: bool = False,
    ) -> "ToolResult":
        return cls(
            success=True,
            action=action,
            message=message,
            data=dict(data) if data else None,
            error=None,
            error_code=None,
            verified=verified,
        )

    @classmethod
    def fail(
        cls,
        action: str,
        message: str,
        *,
        error: str | None = None,
        error_code: str | None = "tool_error",
        data: Mapping[str, Any] | None = None,
    ) -> "ToolResult":
        return cls(
            success=False,
            action=action,
            message=message,
            data=dict(data) if data else None,
            error=error or message,
            error_code=error_code,
            verified=False,
        )

    @classmethod
    def from_exception(cls, action: str, exc: BaseException) -> "ToolResult":
        code = getattr(exc, "code", "tool_exception")
        message = getattr(exc, "message", None) or str(exc) or exc.__class__.__name__
        return cls.fail(action, message, error=str(exc), error_code=code)

    # -- serialization --------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "action": self.action,
            "message": self.message,
            "data": self.data,
            "error": self.error,
            "verified": self.verified,
            "error_code": self.error_code,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms,
        }

    def to_json(self) -> str:
        # ensure_ascii=False keeps Persian/Arabic text readable for the model and
        # for the log, and matches the behaviour of the previous implementation.
        return json.dumps(self.to_dict(), ensure_ascii=False)

    def with_timing(self, attempts: int, duration_ms: int) -> "ToolResult":
        self.attempts = attempts
        self.duration_ms = duration_ms
        return self

    # -- convenience ----------------------------------------------------
    @property
    def failed(self) -> bool:
        return not self.success

    def summary(self) -> str:
        state = "ok" if self.success else "fail"
        verified = "verified" if self.verified else "unverified"
        return f"[{state}/{verified}] {self.action}: {self.message}"


_RESERVED = {
    "success",
    "action",
    "message",
    "data",
    "error",
    "error_code",
    "verified",
    "attempts",
    "duration_ms",
}


def coerce_result(action: str, value: Any) -> ToolResult:
    """Turn anything a handler returned into a ToolResult.

    Handlers written for Phase 1 return ToolResult directly. This function exists so
    that a future/legacy handler returning a plain dict, list or string can never
    reach the agent without an envelope, and so that a handler returning ``None``
    (which used to look like success) is reported as a failure.
    """

    if isinstance(value, ToolResult):
        return value

    if value is None:
        return ToolResult.fail(
            action,
            "tool returned no result",
            error="handler returned None",
            error_code="empty_result",
        )

    if isinstance(value, Mapping):
        if "success" in value:
            success = bool(value.get("success"))
            message = str(value.get("message") or ("done" if success else "failed"))
            data = {
                key: item
                for key, item in value.items()
                if key not in _RESERVED and not key.startswith("_")
            }
            if success:
                return ToolResult.ok(action, message, data=data, verified=False)
            return ToolResult.fail(
                action,
                message,
                error=str(value.get("error") or message),
                error_code=str(value.get("error_code") or "tool_error"),
                data=data,
            )

        # A payload-only dict (e.g. {"x": 10, "y": 20}) is a successful read.
        return ToolResult.ok(action, "done", data=dict(value), verified=True)

    if isinstance(value, (list, tuple)):
        return ToolResult.ok(
            action,
            f"returned {len(value)} item(s)",
            data={"items": list(value), "count": len(value)},
            verified=True,
        )

    if isinstance(value, str):
        return ToolResult.ok(action, value, verified=False)

    return ToolResult.ok(action, str(value), data={"value": value}, verified=False)
