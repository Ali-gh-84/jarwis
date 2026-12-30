"""Central configuration for JARVIS.

Every magic number that used to be scattered through the monolith lives here, so a
timeout or a policy can be changed without touching logic.

Nothing in this module raises on import: the process must stay importable for tests
and for tooling. ``Settings.validate_for_runtime()`` performs the fail-closed checks
and is called once from the composition root before the bot starts.

Environment variables (all optional except the bot token):

    TELEGRAM_BOT_TOKEN            - bot token (required at runtime)
    TELEGRAM_ALLOWED_CHAT_ID      - authorized chat id(s), comma separated
    JARVIS_ALLOW_OPEN_ACCESS      - "1" disables the allowlist entirely (dangerous)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent.parent

load_dotenv(BASE_DIR / ".env")


# ---------------------------------------------------------------------------
# Environment helpers (never raise, always coerce safely)
# ---------------------------------------------------------------------------


def _env_str(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _parse_chat_ids(raw: str | None) -> frozenset[int]:
    """Parse "12345" or "12345, 67890" into a set of ints.

    Non-numeric entries are skipped rather than accepted, so a typo in .env can
    never widen access.
    """

    if not raw:
        return frozenset()

    ids: set[int] = set()

    for chunk in raw.replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            ids.add(int(chunk))
        except ValueError:
            continue

    return frozenset(ids)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

TYPING_METHODS = ("auto", "sendinput", "clipboard")


@dataclass(frozen=True)
class Settings:
    # --- auth -------------------------------------------------------------
    telegram_token: str | None = None
    allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)
    allow_open_access: bool = False

    # --- llm --------------------------------------------------------------
    ollama_model: str = "qwen3.5:latest" # llama3.2
    ollama_num_ctx: int = 8192
    ollama_timeout_s: float = 120.0
    llm_retries: int = 2
    max_tool_rounds: int = 4
    # --- performance (Phase 3) -------------------------------------------
    ollama_keep_alive: str = "5m"
    ollama_num_predict: int = 1024
    enable_model_warmup: bool = True
    enable_performance_logging: bool = True
    browser_wait_timeout_s: float = 6.0
    tool_routing_enabled: bool = True
    fastpath_enabled: bool = True

    # --- tool execution ---------------------------------------------------
    tool_timeout_s: float = 20.0
    app_launch_timeout_s: float = 10.0
    focus_attempts: int = 3
    focus_backoff_ms: int = 150
    discovery_deadline_s: float = 5.0

    # --- typing -----------------------------------------------------------
    typing_method: str = "auto"
    sendinput_max_chars: int = 400
    max_text_chars: int = 20000
    press_enter_after_paste_s: float = 0.25
    block_self_typing: bool = False
    fast_typing_enabled: bool = True

    # --- gui driver -------------------------------------------------------
    pyautogui_pause: float = 0.05
    pyautogui_failsafe: bool = True

    # --- history ----------------------------------------------------------
    history_max_messages: int = 24
    history_max_chars: int = 24000

    # --- confirmations ----------------------------------------------------
    confirmation_ttl_s: float = 120.0

    # --- browser automation (CDP, localhost only) -------------------------
    browser_port: int = 9222
    browser_profile_dir: Path = BASE_DIR / "browser_profiles" / "automation"
    browser_launch_timeout_s: float = 20.0
    browser_action_timeout_s: float = 15.0
    browser_search_wait_s: float = 6.0
    messaging_wait_s: float = 6.0

    # --- logging ----------------------------------------------------------
    log_level: str = "INFO"
    log_path: Path = BASE_DIR / "logs" / "jarvis.jsonl"
    log_typed_text: bool = True

    # --- screenshots ------------------------------------------------------
    screenshot_dir: Path = BASE_DIR / "screenshots"
    screenshot_retention: int = 50

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, env: dict[str, str] | None = None) -> "Settings":
        """Build settings from environment variables.

        ``env`` is accepted for tests; when given it fully replaces os.environ.
        """

        if env is not None:
            get = env.get
        else:

            def get(name: str, default: str | None = None) -> str | None:
                return _env_str(name, default)

        def get_bool(name: str, default: bool) -> bool:
            raw = get(name)
            if raw is None:
                return default
            return str(raw).strip().lower() in {"1", "true", "yes", "on"}

        def get_int(name: str, default: int) -> int:
            raw = get(name)
            try:
                return int(str(raw).strip()) if raw is not None else default
            except ValueError:
                return default

        def get_float(name: str, default: float) -> float:
            raw = get(name)
            try:
                return float(str(raw).strip()) if raw is not None else default
            except ValueError:
                return default

        method = (get("JARVIS_TYPING_METHOD") or "auto").strip().lower()
        if method not in TYPING_METHODS:
            method = "auto"

        log_path = get("JARVIS_LOG_PATH") or str(BASE_DIR / "logs" / "jarvis.jsonl")
        shot_dir = get("JARVIS_SCREENSHOT_DIR") or str(BASE_DIR / "screenshots")

        return cls(
            telegram_token=get("TELEGRAM_BOT_TOKEN"),
            allowed_chat_ids=_parse_chat_ids(get("TELEGRAM_ALLOWED_CHAT_ID")),
            allow_open_access=get_bool("JARVIS_ALLOW_OPEN_ACCESS", False),
            ollama_model=get("JARVIS_OLLAMA_MODEL") or "llama3.2",
            ollama_num_ctx=get_int("JARVIS_OLLAMA_NUM_CTX", 8192),
            ollama_timeout_s=get_float("JARVIS_OLLAMA_TIMEOUT", 120.0),
            llm_retries=get_int("JARVIS_LLM_RETRIES", 2),
            max_tool_rounds=get_int("JARVIS_MAX_TOOL_ROUNDS", 4),
            ollama_keep_alive=get("JARVIS_OLLAMA_KEEP_ALIVE") or "5m",
            ollama_num_predict=get_int("JARVIS_OLLAMA_NUM_PREDICT", 1024),
            enable_model_warmup=get_bool("JARVIS_ENABLE_MODEL_WARMUP", True),
            enable_performance_logging=get_bool("JARVIS_ENABLE_PERFORMANCE_LOGGING", True),
            browser_wait_timeout_s=get_float("JARVIS_BROWSER_WAIT_TIMEOUT", 6.0),
            tool_routing_enabled=get_bool("JARVIS_TOOL_ROUTING_ENABLED", True),
            fastpath_enabled=get_bool("JARVIS_FASTPATH_ENABLED", True),
            tool_timeout_s=get_float("JARVIS_TOOL_TIMEOUT", 20.0),
            app_launch_timeout_s=get_float("JARVIS_APP_LAUNCH_TIMEOUT", 10.0),
            focus_attempts=get_int("JARVIS_FOCUS_ATTEMPTS", 3),
            focus_backoff_ms=get_int("JARVIS_FOCUS_BACKOFF_MS", 150),
            discovery_deadline_s=get_float("JARVIS_DISCOVERY_DEADLINE", 5.0),
            typing_method=method,
            sendinput_max_chars=get_int("JARVIS_SENDINPUT_MAX_CHARS", 400),
            max_text_chars=get_int("JARVIS_MAX_TEXT", 20000),
            block_self_typing=get_bool("JARVIS_BLOCK_SELF_TYPING", False),
            fast_typing_enabled=get_bool("JARVIS_FAST_TYPING", True),
            pyautogui_pause=get_float("JARVIS_PYAUTOGUI_PAUSE", 0.05),
            pyautogui_failsafe=get_bool("JARVIS_PYAUTOGUI_FAILSAFE", True),
            history_max_messages=get_int("JARVIS_HISTORY_MAX_MESSAGES", 24),
            history_max_chars=get_int("JARVIS_HISTORY_MAX_CHARS", 24000),
            confirmation_ttl_s=get_float("JARVIS_CONFIRMATION_TTL", 120.0),
            browser_port=get_int("JARVIS_BROWSER_PORT", 9222),
            browser_profile_dir=Path(
                get("JARVIS_BROWSER_PROFILE")
                or str(BASE_DIR / "browser_profiles" / "automation")
            ),
            browser_launch_timeout_s=get_float("JARVIS_BROWSER_LAUNCH_TIMEOUT", 20.0),
            browser_action_timeout_s=get_float("JARVIS_BROWSER_ACTION_TIMEOUT", 15.0),
            browser_search_wait_s=get_float("JARVIS_BROWSER_SEARCH_WAIT", 6.0),
            messaging_wait_s=get_float("JARVIS_MESSAGING_WAIT", 6.0),
            log_level=(get("JARVIS_LOG_LEVEL") or "INFO").upper(),
            log_path=Path(log_path),
            log_typed_text=get_bool("JARVIS_LOG_TYPED_TEXT", True),
            screenshot_dir=Path(shot_dir),
            screenshot_retention=get_int("JARVIS_SCREENSHOT_RETENTION", 50),
        )

    # ------------------------------------------------------------------
    def validate_for_runtime(self) -> None:
        """Fail-closed startup validation. Raises RuntimeError with an actionable message."""

        problems: list[str] = []

        if not self.telegram_token:
            problems.append(
                "TELEGRAM_BOT_TOKEN is not set in .env - JARVIS cannot start."
            )

        if not self.allow_open_access and not self.allowed_chat_ids:
            problems.append(
                "TELEGRAM_ALLOWED_CHAT_ID is not set. Refusing to start with an "
                "open bot: anyone who finds this bot could control this computer "
                "(typing, hotkeys, screenshots).\n"
                "  Set TELEGRAM_ALLOWED_CHAT_ID to your numeric chat id in .env, "
                "or set JARVIS_ALLOW_OPEN_ACCESS=1 to explicitly accept the risk."
            )

        if problems:
            raise RuntimeError("\n".join(problems))

    def advisories(self) -> list[str]:
        """Non-fatal startup warnings."""

        notes: list[str] = []

        if self.allow_open_access:
            notes.append(
                "JARVIS_ALLOW_OPEN_ACCESS=1 - the bot accepts commands from ANY "
                "Telegram chat that finds it."
            )
        if self.typing_method != "auto" and self.typing_method == "clipboard":
            notes.append(
                "JARVIS_TYPING_METHOD=clipboard - typed text goes through the "
                "clipboard (it is saved and restored, but a paste can be refused by "
                "some applications)."
            )
        if not self.log_typed_text:
            notes.append(
                "JARVIS_LOG_TYPED_TEXT=0 - the text of typing actions will only be "
                "logged as a hash."
            )
        return notes

    # ------------------------------------------------------------------
    def authorization_model(self) -> str:
        if self.allow_open_access:
            return "OPEN (no allowlist)"
        if self.allowed_chat_ids:
            return f"allowlist ({len(self.allowed_chat_ids)} chat id(s))"
        return "MISCONFIGURED (fail-closed)"

    def safe_summary(self) -> dict[str, object]:
        """Summary that is safe to log: never contains the bot token."""

        return {
            "model": self.ollama_model,
            "num_ctx": self.ollama_num_ctx,
            "llm_timeout_s": self.ollama_timeout_s,
            "tool_timeout_s": self.tool_timeout_s,
            "max_tool_rounds": self.max_tool_rounds,
            "typing_method": self.typing_method,
            "fast_typing": self.fast_typing_enabled,
            "fastpath": self.fastpath_enabled,
            "tool_routing": self.tool_routing_enabled,
            "keep_alive": self.ollama_keep_alive,
            "num_predict": self.ollama_num_predict,
            "performance_logging": self.enable_performance_logging,
            # Not named "authorization": the logger redacts any field whose name
            # looks like a credential (Authorization header).
            "access_policy": self.authorization_model(),
            "token_configured": bool(self.telegram_token),
            "confirmation_ttl_s": self.confirmation_ttl_s,
            "browser_port": self.browser_port,
            "log_path": str(self.log_path),
            "log_typed_text": self.log_typed_text,
        }


_settings: Settings | None = None


def get_settings() -> Settings:
    """Process-wide settings singleton."""

    global _settings
    if _settings is None:
        _settings = Settings.load()
    return _settings


def set_settings(settings: Settings | None) -> None:
    """Override settings (used by tests and by the composition root)."""

    global _settings
    _settings = settings
