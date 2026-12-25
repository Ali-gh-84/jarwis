"""The agent loop.

    USER REQUEST -> INTENT/PLANNER -> TOOL SELECTION -> TOOL EXECUTION
                 -> RESULT -> VERIFICATION -> SUCCESS/FAILURE -> FINAL RESPONSE

Two gaps in the previous implementation are closed here:

1. **Tool calls were dropped.** The old loop executed one round of tool calls and then
   returned ``final_message.get("content", "انجام شد.")``. When the model's *second*
   reply itself contained tool calls - the normal shape of a multi-step request -
   those calls were never executed, and an empty ``content`` produced the hardcoded
   "انجام شد." That is a fabricated success. The loop is now bounded but genuine, and
   running out of rounds is reported as a failure.

2. **Failure text is rendered by Python, not by the model.** If any executed tool
   failed (or a verifier refuted it), the user-facing message is built from the real
   tool results. The model's prose is never allowed to turn a failed action into a
   successful one.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from jarvis.config.settings import Settings, get_settings
from jarvis.core.context import ToolContext
from jarvis.core.errors import LLMError, LLMTimeout, LLMUnavailable
from jarvis.core.executor import Executor
from jarvis.core.logger import JsonlLogger, get_logger, new_request_id
from jarvis.core.result import ToolResult

SYSTEM_PROMPT = """
You are JARVIS, a local Windows computer assistant. The user talks to you through
Telegram and you control their computer with the provided tools.

HOW YOU WORK
- To do something on the computer, call a tool. Never describe what you would do
  instead of doing it, and never claim an action happened because you decided to
  call a tool: only the tool result decides that.
- After each tool call you receive the real result as JSON with `success`, `action`,
  `message`, `data`, `error`, `verified` and `error_code`. Read it and continue.
- Plan one step at a time. If a task needs several steps (open an app, then type,
  then press a key), call the tools for the first step, look at the real result, and
  continue from there. You may call more tools in later turns of the same request.
- If a tool reports `success: false`, tell the user clearly that it failed and why.
  Never report a failure as a success, and never invent a result.
- Never invent application names, file paths, window titles or tool results.
- Keep normal answers short and answer in Persian when the user writes in Persian.

TEXT THAT MUST BE TYPED IS SACRED
- The `text` argument of any typing tool must contain ONLY the exact text the user
  wants typed: copy it character for character.
- Never translate, paraphrase, summarise, expand or improve it.
- Never correct its spelling and never change its capitalisation.
- Never add or remove spaces, and never replace spaces with underscores.
- Never change punctuation, and never change the number or position of spaces.
- Never add or remove quotes unless the user explicitly asked for them.
- If the user asks to type a URL, code, command, username, password, filename, path
  or JSON, preserve it exactly as it was given.

EXAMPLES
- "write Hello World!" -> type_text(text="Hello World!")
- "بنویس سلام علی" -> type_text(text="سلام علی")
- "تایپ کن hello   world" -> keep all three spaces: text="hello   world"
- "open a new Chrome tab and search python tutorials" ->
  chrome_new_tab_type(text="python tutorials", press_enter=true)
- "notepad را باز کن و بنویس سلام" ->
  open_app_and_type(app="notepad", text="سلام")
- "open a new Notepad window" -> open_app(app="notepad", force_new=true)
- "open Notepad" (no mention of a new window) -> open_app(app="notepad")

NEW WINDOWS
- Set force_new=true only when the user explicitly asks for a new window, a new
  instance or another copy. Never infer it from context; it is ignored otherwise.

BROWSER AND MULTI-STEP TASKS
- For websites, searches, tabs and page reading, use the `browser_*` tools. They
  control a real Chrome automation profile through the DevTools protocol and verify
  each step. Do not use chrome_new_tab_type for these tasks.
- Search first with browser_search_google, read its ordered results, then open the
  requested result with browser_open_search_result / browser_open_search_results.
- Example: "open the first three results for FastAPI" ->
  browser_search_google(query="FastAPI"), then
  browser_open_search_results(positions=[1, 2, 3]).
- Use the real tab ids returned by tools. Never assume an earlier step succeeded;
  check `success` in each result before continuing.
- To close an app, tab or window use close_app / close_app_window / browser_close_tab.
  Use force_kill_app only when the user explicitly asks for a forced kill.

MESSAGING (Telegram Web / Eitaa Web)
- These tools operate the user's logged-in browser session. If a tool reports
  login_required, ask the user to log in manually in the automation browser window.
  Never ask for a password, code or token.
- Use telegram_web_search_contact before sending so the right contact is known.
  If several contacts match, show the candidates and ask the user to choose.
- Sending is HIGH risk. When a tool returns `confirmation_required`, the action has
  NOT happened: stop and tell the user to reply /confirm ACTION_ID or /cancel
  ACTION_ID. Never claim that the user approved anything yourself and never retry
  the send to bypass confirmation.
- Use telegram_web_prepare_message when the user asks to write a message but not
  send it.
""".strip()

FALLBACK_EMPTY = "پاسخی تولید نشد. لطفاً دوباره تلاش کنید."


def ensure_history(history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if history is None:
        return [{"role": "system", "content": SYSTEM_PROMPT}]
    if not history or history[0].get("role") != "system":
        history.insert(0, {"role": "system", "content": SYSTEM_PROMPT})
    return history


def trim_history(
    history: list[dict[str, Any]],
    *,
    max_messages: int,
    max_chars: int,
) -> list[dict[str, Any]]:
    """Drop old turns without ever orphaning a tool result from its tool call.

    Ollama errors out on a ``role: tool`` message whose preceding assistant message is
    missing, so history is only ever cut at a ``user`` message boundary and the system
    prompt is always kept.
    """

    if not history:
        return history

    system = [history[0]] if history[0].get("role") == "system" else []
    body = history[len(system):]

    turns: list[list[dict[str, Any]]] = []
    for message in body:
        if message.get("role") == "user" or not turns:
            turns.append([])
        turns[-1].append(message)

    kept: list[list[dict[str, Any]]] = []
    char_budget = max_chars

    for turn in reversed(turns):
        size = sum(len(str(item.get("content") or "")) for item in turn)
        if kept and (size > char_budget or sum(len(t) for t in kept) + len(turn) > max_messages):
            break
        kept.append(turn)
        char_budget -= size

    kept.reverse()
    trimmed = system + [message for turn in kept for message in turn]
    return trimmed


@dataclass
class AgentReply:
    text: str
    results: list[ToolResult] = field(default_factory=list)
    failed: bool = False
    rounds: int = 0

    pending: bool = False

    @property
    def unverified(self) -> list[ToolResult]:
        return [item for item in self.results if item.success and not item.verified]

    def describe(self) -> dict[str, Any]:
        return {
            "rounds": self.rounds,
            "failed": self.failed,
            "tools": [
                {
                    "action": item.action,
                    "success": item.success,
                    "verified": item.verified,
                    "error_code": item.error_code,
                    "duration_ms": item.duration_ms,
                }
                for item in self.results
            ],
        }


# ---------------------------------------------------------------------------
# Model transport
# ---------------------------------------------------------------------------


def llm_chat(
    messages: Sequence[dict[str, Any]],
    *,
    tools: list[dict[str, Any]],
    settings: Settings,
) -> dict[str, Any]:
    """One model call with an explicit timeout.

    ollama-python builds its HTTP client with ``timeout=None``, so without this the
    request could block forever (and, with Telegram's default single-update
    processing, block the whole bot).
    """

    try:
        import ollama

        client = ollama.Client(timeout=settings.ollama_timeout_s)
        return client.chat(
            model=settings.ollama_model,
            messages=list(messages),
            tools=tools,
            options={"num_ctx": settings.ollama_num_ctx, "temperature": 0.1},
        )
    except Exception as exc:  # noqa: BLE001 - normalised into typed errors
        text = f"{exc.__class__.__name__}: {exc}".lower()
        if "timeout" in text or "timed out" in text:
            raise LLMTimeout(
                f"Ollama did not answer within {settings.ollama_timeout_s:.0f}s"
            ) from exc
        raise LLMUnavailable(f"Ollama call failed: {exc}") from exc


def _field(obj: Any, name: str) -> Any:
    """Read a field from a dict OR an ollama response model (sub-scriptable model)."""

    if obj is None:
        return None
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            value = getter(name)
            if value is not None:
                return value
        except Exception:
            pass
    return getattr(obj, name, None)


def model_names(listing: Any) -> list[str]:
    """Extract model names from whatever ``ollama.Client.list()`` returned.

    ollama-python returns a ``ListResponse`` model, not a dict. The previous check
    ``isinstance(listing, dict)`` was always False, so the startup health check
    reported every installed model as missing.
    """

    raw = _field(listing, "models") or []
    names: list[str] = []
    for item in raw:
        name = _field(item, "model") or _field(item, "name")
        if name:
            names.append(str(name))
    return names


def _as_message_dict(message: Any) -> dict[str, Any]:
    """Normalise an ollama response message (model or dict) into a plain dict."""

    if message is None:
        return {}
    if isinstance(message, Mapping):
        return dict(message)
    dump = getattr(message, "model_dump", None)
    if callable(dump):
        try:
            return dict(dump())
        except Exception:
            pass
    getter = getattr(message, "get", None)
    if callable(getter):
        result: dict[str, Any] = {}
        for key in ("role", "content", "tool_calls", "images", "tool_name", "thinking"):
            try:
                value = getter(key)
            except Exception:
                value = None
            if value is not None:
                result[key] = value
        if result:
            return result
    try:
        return dict(message)
    except Exception:
        return {"role": "assistant", "content": str(message)}


def _parse_arguments(raw_args: Any) -> Any:
    """Accept arguments as a mapping or as a JSON string (models sometimes do that)."""

    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return raw_args  # validator reports the invalid type
    return raw_args


def health_check(settings: Settings) -> dict[str, Any]:
    """Non-fatal startup check: report whether the model is reachable and present."""

    try:
        import ollama

        client = ollama.Client(timeout=10)
        models = model_names(client.list())
        available = any(
            name == settings.ollama_model or name.startswith(f"{settings.ollama_model}:")
            for name in models
        )
        return {"reachable": True, "models": models, "model_available": available}
    except Exception as exc:
        return {"reachable": False, "error": str(exc), "models": [], "model_available": False}


# ---------------------------------------------------------------------------
# Response rendering (never fabricated)
# ---------------------------------------------------------------------------


def render_failures(results: Iterable[ToolResult]) -> str:
    results = list(results)
    failed = [item for item in results if not item.success]
    succeeded = [item for item in results if item.success]

    lines: list[str] = []

    if succeeded:
        lines.append("✅ انجام شد:")
        for item in succeeded:
            lines.append(f"• {item.action}: {item.message}")

    if failed:
        lines.append("❌ ناموفق:")
        for item in failed:
            detail = item.error or item.message
            code = f" [{item.error_code}]" if item.error_code else ""
            lines.append(f"• {item.action}: {item.message}{code}")
            if detail and detail != item.message:
                lines.append(f"   {detail}")

    unverified = [item for item in succeeded if not item.verified]
    if unverified:
        lines.append(
            "ℹ️ تأیید مستقل ممکن نبود برای: "
            + ", ".join(item.action for item in unverified)
        )

    return "\n".join(lines)


def render_confirmations(results: Iterable[ToolResult]) -> str:
    """User-facing confirmation prompt for pending high-risk actions."""

    lines: list[str] = ["⏳ این عملیات در انتظار تأیید شماست و هنوز اجرا نشده است:"]
    for item in results:
        if item.error_code != "confirmation_required":
            continue
        info = ((item.data or {}).get("confirmation") or {}) if item.data else {}
        preview = str(info.get("preview") or "")
        action_id = str(info.get("action_id") or "")
        if preview:
            lines.append("")
            lines.append(preview)
        lines.append("")
        lines.append("برای تأیید بفرستید:")
        lines.append(f"/confirm {action_id}")
        lines.append("برای لغو بفرستید:")
        lines.append(f"/cancel {action_id}")
        expires = info.get("expires_in_s")
        if isinstance(expires, int):
            lines.append(f"(اعتبار این درخواست: {expires} ثانیه)")
    return "\n".join(lines)


def render_success(results: Sequence[ToolResult]) -> str:
    if not results:
        return FALLBACK_EMPTY

    lines = ["✅ انجام شد:"]
    for item in results:
        suffix = "" if item.verified else " (بدون تأیید مستقل)"
        lines.append(f"• {item.action}: {item.message}{suffix}")
    return "\n".join(lines)


def with_unverified_note(text: str, results: Sequence[ToolResult]) -> str:
    unverified = [item for item in results if item.success and not item.verified]
    if not unverified:
        return text
    note = "ℹ️ نتیجهٔ " + ", ".join(item.action for item in unverified) + " قابل تأیید مستقل نبود."
    return f"{text}\n{note}" if text.strip() else note


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------


class Agent:
    def __init__(
        self,
        executor: Executor,
        *,
        settings: Settings | None = None,
        logger: JsonlLogger | None = None,
    ) -> None:
        self.executor = executor
        self.settings = settings or get_settings()
        self.log = logger or get_logger()
        self.tools = executor.schemas()

    # ------------------------------------------------------------------
    def handle(
        self,
        user_text: str,
        history: list[dict[str, Any]] | None = None,
        context: ToolContext | None = None,
    ) -> AgentReply:
        history = ensure_history(history)
        context = context or ToolContext.create(
            new_request_id(), request_text=user_text, source="llm"
        )

        history.append({"role": "user", "content": user_text})

        results: list[ToolResult] = []
        final_text = ""
        rounds = 0
        exhausted = False

        for round_index in range(1, max(1, self.settings.max_tool_rounds) + 1):
            rounds = round_index

            try:
                response = self._chat(history, context)
            except LLMError as exc:
                self.log.error(
                    "llm_failed",
                    request_id=context.request_id,
                    error_code=getattr(exc, "code", "llm_error"),
                    error=str(exc),
                    round=round_index,
                )
                return AgentReply(
                    text=(
                        "❌ نتوانستم به مدل محلی (Ollama) وصل شوم یا پاسخ آن به موقع نرسید.\n"
                        f"جزئیات: {exc}"
                    ),
                    results=results,
                    failed=True,
                    rounds=rounds,
                )

            assistant = _as_message_dict(response.get("message"))
            history.append(assistant)

            tool_calls = assistant.get("tool_calls") or []
            if not tool_calls:
                final_text = str(assistant.get("content") or "").strip()
                break

            pending_requested = False
            for call in tool_calls:
                function = (call or {}).get("function") or {}
                name = str(function.get("name") or "").strip()
                raw_args = _parse_arguments(function.get("arguments") or {})

                result = self.executor.run(name, raw_args, context)
                results.append(result)

                history.append(
                    {
                        "role": "tool",
                        "tool_name": name,
                        "content": result.to_json(),
                    }
                )

                if result.error_code == "confirmation_required":
                    # Stop here: the action waits for the user's explicit
                    # /confirm. The model cannot approve it.
                    pending_requested = True
                    break

            if pending_requested:
                break
        else:
            exhausted = True

        failed = [item for item in results if not item.success]
        pending = [item for item in failed if item.error_code == "confirmation_required"]
        hard_failures = [item for item in failed if item.error_code != "confirmation_required"]

        if pending:
            parts: list[str] = []
            other = [item for item in results if item.error_code != "confirmation_required"]
            if other:
                summary = render_failures(other)
                if summary:
                    parts.append(summary)
            parts.append(render_confirmations(pending))
            text = "\n\n".join(part for part in parts if part)
            return AgentReply(
                text=text,
                results=results,
                failed=bool(hard_failures),
                rounds=rounds,
                pending=True,
            )

        if exhausted:
            self.log.warning(
                "max_tool_rounds_reached",
                request_id=context.request_id,
                rounds=rounds,
                tools=[
                    {
                        "action": item.action,
                        "success": item.success,
                        "error_code": item.error_code,
                    }
                    for item in results
                ],
            )
            text = (
                "❌ کار کامل نشد: تعداد مراحل مجاز برای ابزارها تمام شد "
                f"({self.settings.max_tool_rounds} مرحله).\n"
                + render_failures(results)
            )
            return AgentReply(text=text, results=results, failed=True, rounds=rounds)

        if failed:
            # Deterministic failure reporting: the model does not get to reword this.
            text = render_failures(results)
            if final_text:
                text += f"\n\n(پاسخ مدل، فقط برای زمینه: {final_text})"
            return AgentReply(text=text, results=results, failed=True, rounds=rounds)

        if final_text:
            text = with_unverified_note(final_text, results)
        else:
            text = render_success(results)

        return AgentReply(text=text, results=results, failed=False, rounds=rounds)

    # ------------------------------------------------------------------
    def _chat(self, history: list[dict[str, Any]], context: ToolContext) -> dict[str, Any]:
        trimmed = trim_history(
            history,
            max_messages=self.settings.history_max_messages,
            max_chars=self.settings.history_max_chars,
        )
        if len(trimmed) != len(history):
            self.log.info(
                "history_trimmed",
                request_id=context.request_id,
                before=len(history),
                after=len(trimmed),
            )
            history[:] = trimmed

        attempts = max(1, self.settings.llm_retries + 1)

        for attempt in range(1, attempts + 1):
            try:
                self.log.info(
                    "llm_call",
                    request_id=context.request_id,
                    model=self.settings.ollama_model,
                    attempt=attempt,
                    messages=len(history),
                )
                return llm_chat(history, tools=self.tools, settings=self.settings)
            except LLMError as exc:
                retryable = getattr(exc, "retryable", False)
                if attempt >= attempts or not retryable:
                    raise
                delay = min(3.0, 0.5 * (2 ** (attempt - 1)))
                self.log.warning(
                    "llm_retry",
                    request_id=context.request_id,
                    attempt=attempt,
                    delay_s=delay,
                    error=str(exc),
                )
                time.sleep(delay)

        raise LLMUnavailable("model call failed")  # pragma: no cover - unreachable
