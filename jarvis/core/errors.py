"""Typed errors with machine readable codes.

The old code wrapped everything in ``except Exception: return {"success": False,
"message": str(e)}`` which erased the difference between "the model sent garbage"
and "Windows refused to focus the window". Every failure now carries a stable code
that the executor logs, retries on, and reports to the user.
"""

from __future__ import annotations


class JarvisError(Exception):
    """Base class for every error JARVIS raises deliberately."""

    code = "jarvis_error"
    retryable = False

    def __init__(self, message: str, *, code: str | None = None, **details: object):
        super().__init__(message)
        self.message = message
        self.details = details
        if code:
            self.code = code


# ---------------------------------------------------------------------------
# Tool layer
# ---------------------------------------------------------------------------


class ToolError(JarvisError):
    code = "tool_error"


class UnknownToolError(ToolError):
    """The model asked for a tool that is not registered. Never executed."""

    code = "unknown_tool"


class ToolValidationError(ToolError):
    """Arguments failed validation. No side effect has happened."""

    code = "invalid_arguments"


class PermissionDenied(ToolError):
    """Risk policy refused the action (needs explicit confirmation)."""

    code = "permission_denied"


class ToolTimeout(ToolError):
    """The tool did not finish within its budget."""

    code = "timeout"
    retryable = True


class ToolExecutionError(ToolError):
    """The tool raised while doing real work."""

    code = "tool_exception"


class VerificationFailed(ToolError):
    """The tool returned but reality disagrees with its claim."""

    code = "verification_failed"
    retryable = True


class RetryableToolError(ToolError):
    """Transient condition (window not ready yet, focus refused)."""

    code = "transient"
    retryable = True


# ---------------------------------------------------------------------------
# Model layer
# ---------------------------------------------------------------------------


class LLMError(JarvisError):
    code = "llm_error"


class LLMTimeout(LLMError):
    code = "llm_timeout"
    retryable = True


class LLMUnavailable(LLMError):
    code = "llm_unavailable"
    retryable = True


# ---------------------------------------------------------------------------
# Transport / policy
# ---------------------------------------------------------------------------


class AuthorizationError(JarvisError):
    code = "unauthorized"
