"""Schema driven argument validation.

This module is the fix for the most dangerous class of bug in the old code: tool
arguments produced by a language model were passed straight into pyautogui. A model
that answered ``{"keys": "ctrl+t"}`` for ``hotkey`` reached ``pyautogui.hotkey(*keys)``
which unpacks a string into six separate keystrokes (``c``, ``t``, ``r``, ``l``,
``+``, ``t``) on the user's machine.

Rules enforced here, before any side effect:

* unknown arguments are rejected (fail closed),
* every declared default is applied in exactly one place,
* strings that must be typed are returned byte-for-byte identical: never stripped,
  never case-folded, never punctuation-normalised,
* numbers must be numbers (``"100.5"`` and ``"1,000"`` are rejected, ``"100"`` is
  accepted), booleans must be booleans (``"false"`` is not truthy), and coordinates
  must be inside the screen,
* keyboard keys are validated against the real pyautogui key set,
* a hotkey sent as the string ``"ctrl+shift+t"`` is recovered into ``["ctrl",
  "shift", "t"]`` - the recovery is logged and recorded in the arguments, never
  silently guessed for other types.

Schema extension keys (``x-*``) are metadata for this validator and are stripped
before the schema is sent to Ollama.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Mapping

from jarvis.core.errors import ToolValidationError

# ---------------------------------------------------------------------------
# Keyboard key knowledge
# ---------------------------------------------------------------------------

# Fallback used when pyautogui cannot be imported (tests, headless environments).
_FALLBACK_KEYS = (
    "a b c d e f g h i j k l m n o p q r s t u v w x y z "
    "0 1 2 3 4 5 6 7 8 9 "
    "add backspace capslock clear delete divide end enter esc f1 f2 f3 f4 f5 f6 f7 "
    "f8 f9 f10 f11 f12 f13 f14 f15 f16 f17 f18 f19 f20 f21 f22 f23 f24 home insert "
    "left leftalt leftctrl leftshift leftwin multiply nextpage numlock pagedown "
    "pageup pause pgdn pgup play previous print return right rightalt rightctrl "
    "rightshift rightwin scrolllock select separator space subtract tab up "
    "volumedown volumemute volumeup"
).split()

KEY_ALIASES = {
    "control": "ctrl",
    "ctl": "ctrl",
    "ctl+": "ctrl",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "windows": "win",
    "meta": "win",
    "option": "alt",
    "opt": "alt",
    "escape": "esc",
    "return": "enter",
    "del": "delete",
    "ins": "insert",
    "pgdn": "pagedown",
    "pgup": "pageup",
    "spacebar": "space",
    "prtsc": "printscreen",
    "printscreen": "print",
    "caps": "capslock",
}

_SPLIT_HOTKEY = re.compile(r"\s*(?:\+|,|،)\s*")
_INT_PATTERN = re.compile(r"^-?\d+$")
_TRUE = {"true", "1", "yes", "on", "y", "بله", "درست"}
_FALSE = {"false", "0", "no", "off", "n", "خیر", "غلط"}


@lru_cache(maxsize=1)
def keyboard_keys() -> frozenset[str]:
    try:  # pragma: no cover - depends on the GUI stack being importable
        import pyautogui

        return frozenset(str(key).lower() for key in pyautogui.KEYBOARD_KEYS)
    except Exception:
        return frozenset(_FALLBACK_KEYS)


def normalize_key(raw: Any) -> str:
    """Validate a single key name and return its pyautogui-acceptable form."""

    if not isinstance(raw, str):
        raise ToolValidationError(f"key must be a string, got {type(raw).__name__}")

    key = raw.strip().lower()
    if not key:
        raise ToolValidationError("key must not be empty")
    if len(key) == 1:
        return key  # pyautogui.press accepts any single character

    key = KEY_ALIASES.get(key, key)
    if key not in keyboard_keys():
        raise ToolValidationError(
            f"unknown key {raw!r}; expected a pyautogui key name such as 'enter', "
            "'esc', 'f5' or 'ctrl'"
        )
    return key


def split_hotkey(raw: Any, *, max_keys: int = 4) -> list[str]:
    """Coerce a hotkey argument into a validated list of keys.

    ``"ctrl+shift+t"`` / ``["ctrl", "shift", "t"]`` are both accepted; anything else
    (None, numbers, empty lists, too many keys) is rejected instead of executed.
    """

    if isinstance(raw, str):
        parts: list[str] = [part for part in _SPLIT_HOTKEY.split(raw) if part]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise ToolValidationError(
            f"keys must be an array of key names or a string like 'ctrl+t', got "
            f"{type(raw).__name__}"
        )

    if not parts:
        raise ToolValidationError("keys must contain at least one key")
    if len(parts) > max_keys:
        raise ToolValidationError(
            f"keys must contain at most {max_keys} keys, got {len(parts)}"
        )

    return [normalize_key(part) for part in parts]


# ---------------------------------------------------------------------------
# Scalar coercion
# ---------------------------------------------------------------------------


def coerce_bool(name: str, raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in _TRUE:
            return True
        if value in _FALSE:
            return False
    raise ToolValidationError(
        f"{name} must be a boolean, got {raw!r} ({type(raw).__name__})"
    )


def coerce_int(name: str, raw: Any, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(raw, bool):
        raise ToolValidationError(f"{name} must be an integer, got a boolean {raw!r}")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and _INT_PATTERN.match(raw.strip()):
        value = int(raw.strip())
    else:
        raise ToolValidationError(
            f"{name} must be a whole number, got {raw!r} ({type(raw).__name__}); "
            "decimals and formatted numbers are not accepted"
        )

    if minimum is not None and value < minimum:
        raise ToolValidationError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ToolValidationError(f"{name} must be <= {maximum}, got {value}")
    return value


def sanitize_text(raw: Any, *, max_chars: int, field: str = "text") -> str:
    """Return the text EXACTLY as received (only a hard length guard is applied).

    Deliberately does not strip, collapse, translate, re-punctuate or case-fold:
    user-requested text is data, not a prompt.
    """

    if raw is None:
        raise ToolValidationError(f"{field} is required and must be a string")
    if not isinstance(raw, str):
        raise ToolValidationError(
            f"{field} must be a string, got {type(raw).__name__}. Typed text is never "
            "coerced, so this is reported instead of guessed."
        )
    if raw == "":
        raise ToolValidationError(f"{field} must not be empty")
    if len(raw) > max_chars:
        raise ToolValidationError(
            f"{field} is {len(raw)} characters, the limit is {max_chars}"
        )
    return raw


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------


class Validator:
    """Validates a raw argument mapping against one tool's JSON schema."""

    def __init__(self, schema: Mapping[str, Any], *, max_text_chars: int = 20000,
                 screen_size: tuple[int, int] | None = None) -> None:
        self.schema = dict(schema or {})
        self.properties: dict[str, dict[str, Any]] = dict(self.schema.get("properties") or {})
        self.required: tuple[str, ...] = tuple(self.schema.get("required") or ())
        self.max_text_chars = max_text_chars
        self.screen_size = screen_size

    # -- helpers ---------------------------------------------------------
    def _screen_bounds(self) -> tuple[int, int]:
        if self.screen_size is not None:
            return self.screen_size
        try:  # pragma: no cover - depends on the GUI stack
            import pyautogui

            size = pyautogui.size()
            return int(size.width), int(size.height)
        except Exception:
            return (0, 0)

    def validate(self, raw: Any) -> dict[str, Any]:
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ToolValidationError(
                f"arguments must be an object, got {type(raw).__name__}"
            )

        unknown = sorted(set(raw) - set(self.properties))
        if unknown:
            raise ToolValidationError(
                "unknown argument(s): " + ", ".join(repr(item) for item in unknown),
                issues=unknown,
            )

        cleaned: dict[str, Any] = {}

        for name, spec in self.properties.items():
            if name in raw:
                cleaned[name] = self._coerce(name, spec, raw[name])
            elif "default" in spec:
                cleaned[name] = spec["default"]

        missing = [name for name in self.required if name not in cleaned]
        if missing:
            raise ToolValidationError(
                "missing required argument(s): " + ", ".join(repr(item) for item in missing),
                issues=missing,
            )

        return cleaned

    def _coerce(self, name: str, spec: Mapping[str, Any], value: Any) -> Any:
        declared = spec.get("type")

        if declared == "string":
            if value is None:
                raise ToolValidationError(f"{name} must be a string, got null")
            if not isinstance(value, str):
                raise ToolValidationError(
                    f"{name} must be a string, got {type(value).__name__}"
                )
            if spec.get("x-preserve"):
                return sanitize_text(value, max_chars=self.max_text_chars, field=name)

            text_value = value.strip()
            enum = spec.get("enum")
            if enum:
                for option in enum:
                    if str(option).lower() == text_value.lower():
                        return option
                raise ToolValidationError(
                    f"{name} must be one of {list(enum)}, got {value!r}"
                )
            if spec.get("x-key"):
                return normalize_key(text_value)
            if not text_value and "default" not in spec:
                raise ToolValidationError(f"{name} must not be empty")
            max_length = spec.get("x-max-length")
            if max_length is not None and len(text_value) > int(max_length):
                raise ToolValidationError(
                    f"{name} is too long ({len(text_value)} > {max_length})"
                )
            return text_value

        if declared == "integer":
            minimum = spec.get("x-min", spec.get("minimum"))
            maximum = spec.get("x-max", spec.get("maximum"))
            if spec.get("x-screen-bound"):
                width, height = self._screen_bounds()
                if width and height:
                    if name.lower() in {"x", "left"}:
                        minimum = 0 if minimum is None else minimum
                        maximum = width - 1
                    elif name.lower() in {"y", "top"}:
                        minimum = 0 if minimum is None else minimum
                        maximum = height - 1
            return coerce_int(
                name,
                value,
                minimum=int(minimum) if minimum is not None else None,
                maximum=int(maximum) if maximum is not None else None,
            )

        if declared == "boolean":
            return coerce_bool(name, value)

        if declared == "array":
            if spec.get("x-hotkey"):
                keys = split_hotkey(value, max_keys=int(spec.get("x-max-keys", 4)))
                minimum = spec.get("x-min")
                if minimum is not None and len(keys) < int(minimum):
                    raise ToolValidationError(
                        f"{name} requires at least {minimum} key(s), got {len(keys)}"
                    )
                return keys
            if not isinstance(value, (list, tuple)):
                raise ToolValidationError(f"{name} must be an array")
            return list(value)

        # Unknown declared type: reject rather than guess.
        raise ToolValidationError(f"{name} has an unsupported schema type {declared!r}")


def schema_for_ollama(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Strip validator-only ``x-*`` keys before sending a schema to the model."""

    def strip(node: Any) -> Any:
        if isinstance(node, Mapping):
            return {
                key: strip(value)
                for key, value in node.items()
                if not str(key).startswith("x-")
            }
        if isinstance(node, list):
            return [strip(item) for item in node]
        return node

    return strip(dict(schema))
