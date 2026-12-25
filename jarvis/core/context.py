"""Per-request context passed to tools.

The previous active code still contained ``current_user_request`` and
``current_request_allows_new_window`` module globals, but the logic that consumed
them was lost when the Telegram version was written - so a model that decided to set
``force_new=true`` could spawn extra application windows even though the user never
asked for one. The intent guard is restored here, but carried explicitly per request
instead of in globals shared between chats.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

NEW_WINDOW_PHRASES: tuple[str, ...] = (
    "new window",
    "another window",
    "new instance",
    "new tab",
    "another tab",
    "a new",
    "open a new",
    "create a new",
    "another notepad",
    "another chrome",
    "new chrome",
    "new notepad",
    "پنجره جدید",
    "پنجره‌ی جدید",
    "پنجره ي جدید",
    "تب جدید",
    "تب تازه",
    "نوت پد جدید",
    "نوت‌پد جدید",
    "کروم جدید",
    "یکی دیگه",
    "یکی دیگر",
    "یه جدید",
    "یک جدید",
    "نمونه جدید",
)

_NEW_TAB_PATTERN = re.compile(
    r"(tab|تب)", re.IGNORECASE
)


def request_allows_new_window(text: str | None) -> bool:
    """True when the user explicitly asked for a new window/instance/tab."""

    if not text:
        return False
    lowered = text.lower()
    return any(phrase in lowered for phrase in NEW_WINDOW_PHRASES)


def request_allows_new_tab(text: str | None) -> bool:
    if not text:
        return False
    return bool(_NEW_TAB_PATTERN.search(text))


@dataclass(frozen=True)
class ToolContext:
    request_id: str
    chat_id: int | None = None
    request_text: str = ""
    source: str = "llm"  # "llm" | "fast_path" | "command"
    allows_new_window: bool = False
    metadata: dict[str, object] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        request_id: str,
        *,
        chat_id: int | None = None,
        request_text: str = "",
        source: str = "llm",
    ) -> "ToolContext":
        return cls(
            request_id=request_id,
            chat_id=chat_id,
            request_text=request_text,
            source=source,
            allows_new_window=request_allows_new_window(request_text),
        )

    def describe(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "chat_id": self.chat_id,
            "source": self.source,
            "allows_new_window": self.allows_new_window,
        }
