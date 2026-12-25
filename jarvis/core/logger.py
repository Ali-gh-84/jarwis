"""Structured logging with secret redaction.

Design rules:

* One JSON object per line (``logs/jarvis.jsonl``) so requests can be replayed and
  grepped. Events: user_request, tool_start, tool_result, verification, retry,
  error, llm_call, final_response.
* Redaction happens on the *copy* that goes to the log. The value handed to a tool
  is never modified - "text must be preserved exactly" applies to the computer, not
  to the audit trail.
* The logger itself must never crash a request. Filesystem and encoding problems are
  swallowed (after a single one-line warning) so logging can never be the reason a
  user command fails.
* On Windows a legacy console code page cannot encode Persian; every console write
  is therefore routed through :func:`safe_print` with ``errors="replace"``.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_SECRET_KEY_PATTERN = re.compile(
    r"(pass(word|wd|phrase)?|pwd|secret|token|api[_-]?key|apikey|private[_-]?key|"
    r"credential|cookie|session|otp|auth(orization)?)",
    re.IGNORECASE,
)

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Telegram bot token: <digits>:<35ish chars>
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_\-]{30,45}\b"),
    # Bearer headers
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE),
    # Common API key shapes
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
)

REDACTED = "***REDACTED***"


def _hash(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


@dataclass
class Redactor:
    """Removes secrets from anything about to be written to a log."""

    literals: tuple[str, ...] = ()
    redact_typed_text: bool = False

    def add_literal(self, secret: str | None) -> None:
        if secret and len(secret) >= 8 and secret not in self.literals:
            self.literals = (*self.literals, secret)

    def redact_string(self, value: str) -> str:
        for secret in self.literals:
            if secret in value:
                value = value.replace(secret, REDACTED)
        for pattern in _SECRET_VALUE_PATTERNS:
            value = pattern.sub(REDACTED, value)
        return value

    def redact(self, value: Any, key: str | None = None, depth: int = 0) -> Any:
        if depth > 6:
            return "<max-depth>"

        if isinstance(value, str):
            if key == "text" and self.redact_typed_text:
                return f"<text {len(value)} chars {_hash(value)}>"
            if key is not None and _SECRET_KEY_PATTERN.search(key):
                return REDACTED
            return self.redact_string(value)

        if isinstance(value, Mapping):
            return {str(k): self.redact(v, str(k), depth + 1) for k, v in value.items()}

        if isinstance(value, (list, tuple)):
            return [self.redact(item, key, depth + 1) for item in value]

        return value


# ---------------------------------------------------------------------------
# Console output that cannot explode on Persian text in a cp1252 console
# ---------------------------------------------------------------------------


def safe_print(*parts: object, sep: str = " ", end: str = "\n") -> None:
    text = sep.join(str(part) for part in parts)
    try:
        print(text, end=end)
    except UnicodeEncodeError:
        try:
            # Flush first, otherwise the buffered lines above appear after this one.
            sys.stdout.flush()
        except Exception:
            pass
        try:
            buffer = getattr(sys.stdout, "buffer", None)
            if buffer is not None:
                buffer.write(text.encode("utf-8", "replace") + end.encode("utf-8"))
                buffer.flush()
            else:  # pragma: no cover - defensive
                print(text.encode("ascii", "replace").decode("ascii"), end=end)
        except Exception:
            pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Logger
# ---------------------------------------------------------------------------


class JsonlLogger:
    def __init__(
        self,
        path: Path | None = None,
        *,
        level: str = "INFO",
        redactor: Redactor | None = None,
        echo: bool = True,
    ) -> None:
        self.path = Path(path) if path else None
        self.level = level.upper()
        self.redactor = redactor or Redactor()
        self.echo = echo
        self._lock = threading.Lock()
        self._broken = False
        self._prepared = False

    # -- configuration ---------------------------------------------------
    def configure(
        self,
        *,
        path: Path | None = None,
        level: str | None = None,
        redact_typed_text: bool | None = None,
        echo: bool | None = None,
    ) -> "JsonlLogger":
        if path is not None:
            self.path = Path(path)
        if level is not None:
            self.level = level.upper()
        if redact_typed_text is not None:
            self.redactor.redact_typed_text = redact_typed_text
        if echo is not None:
            self.echo = echo
        self._prepared = False
        return self

    def add_secret(self, secret: str | None) -> None:
        self.redactor.add_literal(secret)

    # -- internals -------------------------------------------------------
    def _ensure_dir(self) -> None:
        if self._prepared or self.path is None or self._broken:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._prepared = True
        except Exception:
            self._broken = True
            safe_print(f"[jarvis] logging to {self.path} disabled: unwritable path")

    def _write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str)
        if self.path is not None and not self._broken:
            self._ensure_dir()
            if not self._broken:
                try:
                    with self.path.open("a", encoding="utf-8", errors="replace") as handle:
                        handle.write(line + "\n")
                except Exception:
                    self._broken = True
                    safe_print(f"[jarvis] logging to {self.path} disabled: write failed")
        if self.echo:
            safe_print(line)

    # -- public API ------------------------------------------------------
    def event(self, event: str, level: str = "INFO", **fields: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": level.upper(),
            "event": event,
        }
        for key, value in fields.items():
            record[key] = self.redactor.redact(value, key)
        try:
            with self._lock:
                self._write(record)
        except Exception:
            # Logging must never break a user command.
            pass
        return record

    def info(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.event(event, "INFO", **fields)

    def warning(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.event(event, "WARNING", **fields)

    def error(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.event(event, "ERROR", **fields)


_logger: JsonlLogger | None = None


def get_logger() -> JsonlLogger:
    global _logger
    if _logger is None:
        _logger = JsonlLogger()
    return _logger


def configure_logger(settings: Any) -> JsonlLogger:
    """Configure the process logger from Settings and register the bot token as a secret."""

    logger = get_logger().configure(
        path=getattr(settings, "log_path", None),
        level=getattr(settings, "log_level", "INFO"),
        redact_typed_text=not getattr(settings, "log_typed_text", True),
    )
    logger.add_secret(getattr(settings, "telegram_token", None))
    return logger


def new_request_id() -> str:
    return f"{int(time.time() * 1000):x}-{threading.get_ident():x}"
