"""The exact-text fast path.

For a plain "write/type/بنویس ..." request the text must never pass through the model's
tokenizer, so this shortcut sends it straight to the typing tool.

The previous implementation captured everything to the end of the line:

    "write hello and press enter"  ->  typed "hello and press enter"

This parser keeps the user's text verbatim and removes only a *trailing* instruction to
press Enter, reporting it separately as ``press_enter``. It also only ever consumes the
separator after the verb, so interior and trailing spaces inside the text survive.

Deliberately limited: the shortcut only types into the currently focused window. It does
not open applications, and it does not try to interpret multi-step requests - those go
to the agent, where the model can plan against real tool results.
"""

from __future__ import annotations

import re
from typing import Any

# Verbs that introduce "type this text". Anchored at the start of the message so that a
# sentence like "open chrome and write a note" is handled by the agent, not here.
_VERB_PREFIX = r"^\s*(?:type|write|enter|بنویس|بنویسش|تایپ\s*کن|وارد\s*کن|تایپ)\b[ \t]+"

_COMMAND_PATTERN = re.compile(_VERB_PREFIX + r"(?P<text>.*)$", re.IGNORECASE | re.DOTALL)

# A trailing "and press enter" / "و اینتر رو بزن" is an instruction, not text.
# The instruction must be preceded by a separator: without it, a word that merely
# ends in "enter" or "return" ("write center", "write myreturn") lost its suffix.
_TRAILING_ENTER_PATTERN = re.compile(
    r"[ \t,،]+(?:and[ \t]+|و[ \t]+)?"
    r"(?:press[ \t]+|فشار[ \t]+بده[ \t]+)?"
    r"(?:the[ \t]+)?(?:enter|return|اینتر)"
    r"(?:[ \t]+key)?"
    r"(?:[ \t]*(?:رو)?[ \t]*(?:بزن|بزنش|بزنید|press))?"
    r"[ \t]*$",
    re.IGNORECASE,
)

_MIN_TEXT_LENGTH = 1


def extract_trailing_enter(text: str) -> tuple[str, bool]:
    """Split a trailing Enter instruction off the text, leaving the text intact."""

    match = _TRAILING_ENTER_PATTERN.search(text)
    if not match:
        return text, False

    stripped = text[: match.start()]
    if not stripped.strip():
        # The message was only an instruction ("press enter"); nothing to type.
        return text, False

    return stripped, True


def parse_direct_typing_command(user_input: str) -> dict[str, Any] | None:
    """Return ``{"text": ..., "press_enter": bool}`` for a plain typing request."""

    if not user_input:
        return None

    match = _COMMAND_PATTERN.match(user_input)
    if not match:
        return None

    text = match.group("text")

    # Only normalise the transport artefact of line endings; never spaces.
    text = text.rstrip("\r\n")

    text, press_enter = extract_trailing_enter(text)

    if len(text) < _MIN_TEXT_LENGTH or not text.strip():
        return None

    return {"text": text, "press_enter": press_enter}
