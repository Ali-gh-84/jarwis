"""Telegram transport.

Everything above this module is transport agnostic; this file owns authorization,
per-chat sessions, threading of blocking work and message formatting.

Authorization is fail-closed: ``Settings.validate_for_runtime()`` refuses to start
without an allowlist (or an explicit ``JARVIS_ALLOW_OPEN_ACCESS=1``), and every handler
re-checks the chat id, so a misconfiguration cannot silently expose the computer.

Concurrency: each chat has its own history and an ``asyncio.Lock``, so overlapping
messages in one chat cannot interleave into the same conversation. Tool execution is
serialized by the executor itself (one mouse, one keyboard). This means enabling
Telegram's ``concurrent_updates`` is now safe.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncio
import time

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from jarvis.agent import (
    Agent,
    FALLBACK_EMPTY,
    render_confirmations,
    render_failures,
    render_success,
)
from jarvis.config.settings import Settings, get_settings
from jarvis.core.confirmations import ConfirmationStore
from jarvis.core.context import ToolContext
from jarvis.core.executor import Executor
from jarvis.core.logger import JsonlLogger, get_logger, new_request_id, safe_print
from jarvis.core.perf import RequestProfiler, log_performance
from jarvis.core.result import ToolResult
from jarvis.fastpath import parse_command, parse_direct_typing_command

TELEGRAM_MAX_MESSAGE = 4000
MAX_TRACKED_CHATS = 50

START_TEXT = (
    "🤖 JARVIS آنلاین است.\n\n"
    "دستورهای نمونه:\n"
    "• نوت پد را باز کن\n"
    "• بنویس سلام علی\n"
    "• یک تب جدید باز کن و Python tutorials را سرچ کن\n"
    "• Google را برای FastAPI جستجو کن و سه نتیجهٔ اول را در تب‌های جدا باز کن\n"
    "• برنامه‌های در حال اجرا را نشان بده\n"
    "• اسکرین‌شات بگیر\n"
    "• موس را به وسط صفحه ببر\n"
    "• به علی پیام بده که تا ۲۰ دقیقهٔ دیگر می‌رسم\n\n"
            "دستورها: /reset برای پاک کردن حافظهٔ این چت، /screenshot برای اسکرین‌شات.\n"
        "عملیات حساس (بستن برنامه، ارسال پیام، حذف اجباری) پس از تأیید شما با "
        "/confirm و /cancel اجرا می‌شوند."
)


@dataclass
class ChatSession:
    chat_id: int
    history: list[dict[str, Any]] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class JarvisBot:
    def __init__(
        self,
        agent: Agent,
        executor: Executor,
        *,
        settings: Settings | None = None,
        logger: JsonlLogger | None = None,
        confirmations: ConfirmationStore | None = None,
    ) -> None:
        self.agent = agent
        self.executor = executor
        self.settings = settings or get_settings()
        self.log = logger or get_logger()
        self.confirmations = confirmations or ConfirmationStore(
            ttl_s=getattr(self.settings, "confirmation_ttl_s", 120.0)
        )
        self._sessions: dict[int, ChatSession] = {}

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def session(self, chat_id: int) -> ChatSession:
        existing = self._sessions.get(chat_id)
        if existing is not None:
            return existing

        session = ChatSession(chat_id=chat_id)
        self._sessions[chat_id] = session

        while len(self._sessions) > MAX_TRACKED_CHATS:
            oldest = next(iter(self._sessions))
            if oldest == chat_id:
                break
            self._sessions.pop(oldest, None)

        return session

    def reset_session(self, chat_id: int) -> None:
        session = self._sessions.get(chat_id)
        if session is not None:
            session.history.clear()

    # ------------------------------------------------------------------
    # Authorization
    # ------------------------------------------------------------------
    def is_authorized(self, chat_id: int | None) -> bool:
        if self.settings.allow_open_access:
            return True
        if chat_id is None:
            return False
        return chat_id in self.settings.allowed_chat_ids

    async def _deny(self, update: Update) -> None:
        chat_id = update.effective_chat.id if update.effective_chat else None
        self.log.warning("unauthorized_attempt", chat_id=chat_id)
        if update.message is not None:
            try:
                await update.message.reply_text("⛔ دسترسی ندارید.")
            except Exception as exc:
                self.log.error("deny_reply_failed", chat_id=chat_id, error=str(exc))

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------
    @staticmethod
    async def _send_text(update: Update, text: str) -> None:
        message = text or FALLBACK_EMPTY
        for start in range(0, len(message), TELEGRAM_MAX_MESSAGE):
            await update.message.reply_text(message[start:start + TELEGRAM_MAX_MESSAGE])

    async def _send_typing(self, update: Update, chat_id: int) -> None:
        """Fire-and-forget typing indicator: it must never delay real work."""

        try:
            if update.message is None:
                return
            await update.message.chat.send_action(action="typing")
        except asyncio.CancelledError:  # pragma: no cover - loop shutdown
            return
        except Exception as exc:  # never fail a request for a cosmetic indicator
            self.log.warning("typing_indicator_failed", chat_id=chat_id, error=str(exc))

    async def _send_screenshots(self, update: Update, results: list[ToolResult]) -> None:
        for result in results:
            if result.action != "take_screenshot" or not result.success:
                continue
            path = (result.data or {}).get("path")
            if not path or not Path(path).is_file():
                continue
            try:
                with open(path, "rb") as photo:
                    await update.message.reply_photo(photo=photo, caption="🖥️ Screenshot")
            except Exception as exc:
                self.log.error("screenshot_send_failed", error=str(exc), path=str(path))

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_authorized(update.effective_chat.id if update.effective_chat else None):
            await self._deny(update)
            return
        await update.message.reply_text(START_TEXT)

    async def reset_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id if update.effective_chat else None
        if not self.is_authorized(chat_id):
            await self._deny(update)
            return
        if update.message is None:
            return
        if chat_id is not None:
            self.reset_session(int(chat_id))
        self.log.info("memory_reset", chat_id=chat_id)
        await update.message.reply_text("🧠 حافظهٔ مکالمهٔ این چت پاک شد.")

    async def screenshot_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id if update.effective_chat else None
        if not self.is_authorized(chat_id):
            await self._deny(update)
            return

        request_id = new_request_id()
        tool_context = ToolContext.create(
            request_id, chat_id=chat_id, request_text="/screenshot", source="command"
        )
        result = await asyncio.to_thread(
            self.executor.run, "take_screenshot", {}, tool_context
        )

        if not result.success:
            await update.message.reply_text(f"❌ گرفتن اسکرین‌شات ناموفق بود: {result.message}")
            return

        await self._send_screenshots(update, [result])

    @staticmethod
    def _command_args(update: Update, context: ContextTypes.DEFAULT_TYPE) -> list[str]:
        args = getattr(context, "args", None) if context is not None else None
        if args:
            return [str(item) for item in args]
        text = (update.message.text or "") if update.message is not None else ""
        parts = text.split()
        return parts[1:] if len(parts) > 1 else []

    async def confirm_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Execute a pending action. Only this explicit command authorizes it."""

        chat_id = update.effective_chat.id if update.effective_chat else None
        if not self.is_authorized(chat_id):
            await self._deny(update)
            return
        if update.message is None:
            return

        args = self._command_args(update, context)
        if not args or chat_id is None:
            await update.message.reply_text("استفاده: /confirm ACTION_ID")
            return

        action_id = args[0].strip()
        outcome = self.confirmations.consume(action_id, int(chat_id))
        if not outcome.ok or outcome.action is None:
            self.log.warning(
                "confirmation_rejected",
                chat_id=chat_id,
                action_id=action_id,
                error_code=outcome.error_code,
            )
            await update.message.reply_text(f"❌ {outcome.message}")
            return

        action = outcome.action
        request_id = new_request_id()
        profiler = RequestProfiler(request_id)
        tool_context = ToolContext(
            request_id=request_id,
            chat_id=int(chat_id),
            request_text=f"/confirm {action_id}",
            source="command",
            metadata={"confirmed_action_id": action_id, "perf": profiler},
        )
        self.log.info(
            "confirmation_accepted",
            request_id=request_id,
            chat_id=chat_id,
            tool=action.tool_name,
            action_id=action_id,
        )

        tool_started = time.perf_counter()
        try:
            result = await asyncio.to_thread(
                self.executor.run, action.tool_name, action.arguments, tool_context
            )
        except Exception as exc:  # never leave the user without an answer
            self.log.error(
                "confirmed_action_crashed",
                request_id=request_id,
                action_id=action_id,
                error=str(exc),
            )
            profiler.since("tool_execution", tool_started)
            profiler.fact("route", "confirm")
            profiler.fact("model", self.settings.ollama_model)
            profiler.fact("tool_names", [action.tool_name])
            profiler.fact("success", False)
            profiler.fact("error_code", exc.__class__.__name__)
            log_performance(
                self.log, profiler, enabled=self.settings.enable_performance_logging
            )
            await update.message.reply_text(
                f"❌ اجرای عملیات تأییدشده ناموفق بود: {exc.__class__.__name__}: {exc}"
            )
            return

        profiler.since("tool_execution", tool_started)
        text = render_success([result]) if result.success else render_failures([result])
        send_started = time.perf_counter()
        try:
            await self._send_text(update, text)
            await self._send_screenshots(update, [result])
        except Exception as exc:
            self.log.error("reply_failed", request_id=request_id, error=str(exc))
        profiler.since("telegram_send", send_started)
        profiler.fact("route", "confirm")
        profiler.fact("model", self.settings.ollama_model)
        profiler.fact("tool_names", [action.tool_name])
        profiler.fact("success", result.success)
        profiler.fact("timeout", "timeout" in str(result.error_code or ""))
        if result.error_code:
            profiler.fact("error_code", result.error_code)
        log_performance(self.log, profiler, enabled=self.settings.enable_performance_logging)

    async def cancel_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id if update.effective_chat else None
        if not self.is_authorized(chat_id):
            await self._deny(update)
            return
        if update.message is None:
            return
        args = self._command_args(update, context)
        if not args or chat_id is None:
            await update.message.reply_text("استفاده: /cancel ACTION_ID")
            return
        action_id = args[0].strip()
        outcome = self.confirmations.cancel(action_id, int(chat_id))
        if not outcome.ok:
            await update.message.reply_text(f"❌ {outcome.message}")
            return
        self.log.info("confirmation_cancelled", chat_id=chat_id, action_id=action_id)
        await update.message.reply_text("✅ درخواست لغو شد و اجرا نمی‌شود.")

    async def unknown_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id if update.effective_chat else None
        if not self.is_authorized(chat_id):
            await self._deny(update)
            return
        if update.message is None:
            return
        await update.message.reply_text("دستور ناشناخته است. برای راهنما /start را بزنید.")

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    async def message_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        received = time.perf_counter()
        if update.message is None or update.effective_chat is None:
            return

        chat_id = int(update.effective_chat.id)

        if not self.is_authorized(chat_id):
            await self._deny(update)
            return

        user_input = (update.message.text or "")
        if not user_input.strip():
            return

        request_id = new_request_id()
        profiler = RequestProfiler(request_id, started=received)
        session = self.session(chat_id)

        # Fast path detection is pure string parsing and never touches the model.
        fast_started = time.perf_counter()
        plan: dict[str, Any] | None = None
        parsed_typing: dict[str, Any] | None = None
        if self.settings.fastpath_enabled:
            if self.settings.fast_typing_enabled:
                parsed_typing = parse_direct_typing_command(user_input)
                if parsed_typing:
                    plan = {
                        "tool": "type_text",
                        "args": {
                            "text": parsed_typing["text"],
                            "press_enter": parsed_typing["press_enter"],
                        },
                        "typing": True,
                    }
            if plan is None:
                plan = parse_command(user_input)
        profiler.since("fastpath_detect", fast_started)

        source = "fast_path" if plan else "llm"
        tool_context = ToolContext.create(
            request_id, chat_id=chat_id, request_text=user_input, source=source
        )
        tool_context.metadata["perf"] = profiler

        self.log.info(
            "user_request",
            request_id=request_id,
            chat_id=chat_id,
            source=source,
            text=user_input,
        )

        # The typing indicator used to be awaited before any work started, adding a
        # Telegram round trip to every request. It now runs in the background, and is
        # skipped entirely for fast-path commands that finish in milliseconds.
        typing_task: asyncio.Task | None = None
        if plan is None:
            typing_task = asyncio.create_task(self._send_typing(update, chat_id))

        profiler.since("preprocess", received)
        work_started = time.perf_counter()
        try:
            async with session.lock:
                if plan:
                    result = await asyncio.to_thread(
                        self.executor.run,
                        plan["tool"],
                        plan["args"],
                        tool_context,
                    )
                    results = [result]
                    if result.error_code == "confirmation_required":
                        text = render_confirmations(results)
                    elif result.success:
                        text = render_success(results)
                    else:
                        text = render_failures(results)
                    if parsed_typing is not None:
                        self.log.info(
                            "fast_path_typing",
                            request_id=request_id,
                            chat_id=chat_id,
                            press_enter=parsed_typing["press_enter"],
                            success=result.success,
                            verified=result.verified,
                            text=parsed_typing["text"],
                        )
                    else:
                        self.log.info(
                            "fast_path_command",
                            request_id=request_id,
                            chat_id=chat_id,
                            tool=plan["tool"],
                            success=result.success,
                            verified=result.verified,
                            error_code=result.error_code,
                        )
                else:
                    reply = await asyncio.to_thread(
                        self.agent.handle, user_input, session.history, tool_context
                    )
                    results = reply.results
                    text = reply.text
                    self.log.info(
                        "final_response",
                        request_id=request_id,
                        chat_id=chat_id,
                        **reply.describe(),
                    )
        except Exception as exc:  # never leave the user without an answer
            self.log.error(
                "handler_crashed",
                request_id=request_id,
                chat_id=chat_id,
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            profiler.since("processing", work_started)
            profiler.fact("route", source)
            profiler.fact("model", self.settings.ollama_model)
            profiler.fact("success", False)
            profiler.fact("error_code", exc.__class__.__name__)
            log_performance(
                self.log, profiler, enabled=self.settings.enable_performance_logging
            )
            await update.message.reply_text(
                f"❌ خطا در اجرای درخواست: {exc.__class__.__name__}: {exc}"
            )
            return

        profiler.since("processing", work_started)

        send_started = time.perf_counter()
        try:
            await self._send_text(update, text)
            await self._send_screenshots(update, results)
        except Exception as exc:
            self.log.error("reply_failed", request_id=request_id, error=str(exc))
        profiler.since("telegram_send", send_started)
        # The typing task is intentionally left to finish on its own; cancelling it
        # mid-request would abort the indicator while Telegram is still handling it.
        _ = typing_task

        profiler.fact("route", source)
        profiler.fact("model", self.settings.ollama_model)
        if plan:
            profiler.fact("category", "fast_path")
            profiler.fact("tool_names", [plan["tool"]])
            profiler.fact(
                "success",
                bool(results) and (results[0].success or results[0].error_code == "confirmation_required"),
            )
            code = results[0].error_code if results else None
            if code:
                profiler.fact("error_code", code)
            profiler.fact("timeout", bool(code and "timeout" in str(code)))
        log_performance(self.log, profiler, enabled=self.settings.enable_performance_logging)

    # ------------------------------------------------------------------
    # Application
    # ------------------------------------------------------------------
    def build_application(self) -> Application:
        application = Application.builder().token(self.settings.telegram_token or "").build()

        application.add_handler(CommandHandler("start", self.start_command))
        application.add_handler(CommandHandler("reset", self.reset_command))
        application.add_handler(CommandHandler("screenshot", self.screenshot_command))
        application.add_handler(CommandHandler("confirm", self.confirm_command))
        application.add_handler(CommandHandler("cancel", self.cancel_command))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.message_handler))
        application.add_handler(MessageHandler(filters.COMMAND, self.unknown_command))

        return application


def run_bot(bot: JarvisBot) -> None:
    application = bot.build_application()
    safe_print("🤖 JARVIS is online. Send a message to your Telegram bot.")
    application.run_polling()
