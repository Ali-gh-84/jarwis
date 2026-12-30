"""Composition root.

Start JARVIS with ``python jarwis.py`` (or ``python -m jarvis``).

Startup order matters:

1. Load and validate settings (fail-closed authorization).
2. Configure structured logging and register the bot token as a redacted secret.
3. Set per-monitor DPI awareness *before* any GUI library is imported, so screen
   coordinates, screenshot pixels and PyAutoGUI agree on a scaled display.
4. Build the tool executor (single source of truth: tools/specs.py).
5. Non-fatal Ollama health check, then hand control to the Telegram transport.
"""

from __future__ import annotations

import sys
import threading

from jarvis.agent import Agent, health_check, warm_up_model
from jarvis.config.settings import Settings
from jarvis.core import windows as win
from jarvis.core.confirmations import ConfirmationStore
from jarvis.core.executor import Executor
from jarvis.core.logger import configure_logger, get_logger, safe_print
from jarvis.telegram_bot import JarvisBot, run_bot
from jarvis.tools.specs import SPECS

BANNER = "=" * 62


def build_runtime(settings: Settings) -> tuple[Agent, JarvisBot, object]:
    """Wire the object graph. Kept separate from run() so tests can reuse it."""

    confirmations = ConfirmationStore(ttl_s=settings.confirmation_ttl_s)
    # build_executor does not accept a store, so construct the executor with it.
    executor = Executor(SPECS, settings=settings, confirmations=confirmations)
    agent = Agent(executor, settings=settings)
    bot = JarvisBot(agent, executor, settings=settings, confirmations=confirmations)
    return agent, bot, executor


def run() -> int:
    settings = Settings.load()
    logger = configure_logger(settings)

    safe_print(BANNER)
    safe_print("JARVIS - local Windows computer assistant")
    safe_print(BANNER)

    try:
        settings.validate_for_runtime()
    except RuntimeError as exc:
        safe_print("")
        safe_print("❌ JARVIS cannot start safely:")
        safe_print(str(exc))
        safe_print("")
        return 2

    for note in settings.advisories():
        safe_print(f"⚠️  {note}")

    win.enable_dpi_awareness()

    logger.info("startup", **settings.safe_summary())

    safe_print(f"Ollama model   : {settings.ollama_model} (num_ctx={settings.ollama_num_ctx})")
    safe_print(f"Authorization  : {settings.authorization_model()}")
    safe_print(f"Typing method  : {settings.typing_method}")
    safe_print(f"Tool timeout   : {settings.tool_timeout_s:.0f}s | LLM timeout: {settings.ollama_timeout_s:.0f}s")
    safe_print(f"Log file       : {settings.log_path}")

    health = health_check(settings)
    if health.get("reachable"):
        logger.info("ollama_health", **health)
        if not health.get("model_available"):
            safe_print(
                f"⚠️  Model «{settings.ollama_model}» was not found in Ollama. "
                f"Available: {', '.join(health.get('models') or []) or 'none'}"
            )
            safe_print(f"    Install it with:  ollama pull {settings.ollama_model}")
    else:
        logger.error("ollama_unreachable", **health)
        safe_print(f"⚠️  Ollama is not reachable: {health.get('error')}")
        safe_print("    JARVIS will start, but model calls will fail until Ollama responds.")

    _agent, bot, executor = build_runtime(settings)

    safe_print("")
    safe_print(f"Tools registered ({len(executor.tool_names())}): {', '.join(executor.tool_names())}")
    safe_print(BANNER)

    if settings.enable_model_warmup:
        # Optional one-shot warm-up in a daemon thread: it loads the model and keeps
        # it resident (keep_alive) without delaying Telegram readiness.
        threading.Thread(
            target=_warmup_worker,
            args=(settings, logger),
            name="jarvis-model-warmup",
            daemon=True,
        ).start()

    try:
        run_bot(bot)
    except KeyboardInterrupt:  # pragma: no cover - interactive shutdown
        safe_print("\n👋 JARVIS stopped.")
    finally:
        executor.close()
        logger.info("shutdown")

    return 0


def _warmup_worker(settings: Settings, logger: object) -> None:
    result = warm_up_model(settings)
    try:
        if result.get("ok"):
            logger.info("model_warmup", **result)  # type: ignore[attr-defined]
        else:
            logger.warning("model_warmup_failed", **result)  # type: ignore[attr-defined]
    except Exception:
        pass


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":  # pragma: no cover
    main()
