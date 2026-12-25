"""Malformed tool arguments must be rejected before they can reach the desktop.

The regression these tests pin down: the old dispatcher passed ``hotkey(*keys)``
straight through, so a model returning the string "ctrl+t" produced six separate
keystrokes on the user's machine.
"""

from __future__ import annotations

import pytest

from jarvis.core.errors import ToolValidationError
from jarvis.core.validate import (
    Validator,
    coerce_bool,
    coerce_int,
    normalize_key,
    schema_for_ollama,
    split_hotkey,
)

HOTKEY_SCHEMA = {
    "type": "object",
    "properties": {
        "keys": {"type": "array", "items": {"type": "string"}, "x-hotkey": True, "x-max-keys": 4}
    },
    "required": ["keys"],
}
HOTKEY_VALIDATOR = Validator(HOTKEY_SCHEMA)


# --- the hotkey string bug -------------------------------------------------


def test_hotkey_string_is_recovered_not_unpacked():
    assert split_hotkey("ctrl+t") == ["ctrl", "t"]
    assert split_hotkey("ctrl+shift+t") == ["ctrl", "shift", "t"]
    assert split_hotkey("CTRL + Shift + Esc") == ["ctrl", "shift", "esc"]


def test_hotkey_list_is_validated_key_by_key():
    assert split_hotkey(["ctrl", "t"]) == ["ctrl", "t"]


def test_hotkey_aliases_are_normalised():
    assert split_hotkey(["control", "return"]) == ["ctrl", "enter"]
    assert split_hotkey("windows+r") == ["win", "r"]


@pytest.mark.parametrize("bad", [None, 5, True, [], "", "++", "+"])
def test_hotkey_rejects_garbage(bad):
    with pytest.raises(ToolValidationError):
        split_hotkey(bad)


def test_hotkey_ignores_a_trailing_separator():
    assert split_hotkey("ctrl+") == ["ctrl"]


def test_hotkey_rejects_unknown_key_names():
    with pytest.raises(ToolValidationError):
        split_hotkey(["ctrl", "banana"])


def test_hotkey_rejects_too_many_keys():
    with pytest.raises(ToolValidationError):
        split_hotkey(["ctrl", "alt", "shift", "t", "x"])


# --- unknown / missing arguments ------------------------------------------


def test_unknown_arguments_are_rejected():
    schema = {
        "type": "object",
        "properties": {"app": {"type": "string"}},
        "required": ["app"],
    }
    validator = Validator(schema)
    with pytest.raises(ToolValidationError) as exc:
        validator.validate({"app": "chrome", "force_new": True})
    assert "force_new" in str(exc.value)


def test_missing_required_argument_is_rejected():
    validator = Validator({
        "type": "object",
        "properties": {"text": {"type": "string", "x-preserve": True}},
        "required": ["text"],
    })
    with pytest.raises(ToolValidationError):
        validator.validate({})


def test_declared_defaults_are_applied_once():
    validator = Validator({
        "type": "object",
        "properties": {
            "text": {"type": "string", "x-preserve": True},
            "press_enter": {"type": "boolean", "default": True},
        },
        "required": ["text"],
    })
    assert validator.validate({"text": "x"})["press_enter"] is True


# --- scalars ---------------------------------------------------------------


@pytest.mark.parametrize("value,expected", [(True, True), (False, False), ("true", True),
                                            ("False", False), (1, True), (0, False)])
def test_coerce_bool_accepts_real_booleans(value, expected):
    assert coerce_bool("flag", value) is expected


@pytest.mark.parametrize("bad", ["maybe", 2, None, []])
def test_coerce_bool_rejects_ambiguous_values(bad):
    with pytest.raises(ToolValidationError):
        coerce_bool("flag", bad)


def test_coerce_bool_tolerates_surrounding_whitespace():
    assert coerce_bool("flag", " true ") is True


def test_coerce_bool_never_treats_arbitrary_strings_as_true():
    with pytest.raises(ToolValidationError):
        coerce_bool("flag", "falsey but truthy")


@pytest.mark.parametrize("bad", ["100.5", "1,000", "", "12px", None, True])
def test_integers_reject_non_integers(bad):
    with pytest.raises(ToolValidationError):
        coerce_int("x", bad)


def test_integers_accept_numeric_strings():
    assert coerce_int("x", "100") == 100


def test_integers_respect_bounds():
    with pytest.raises(ToolValidationError):
        coerce_int("x", 5000, maximum=1920)


def test_coordinates_are_bounded_by_the_screen():
    validator = Validator(
        {
            "type": "object",
            "properties": {"x": {"type": "integer", "x-screen-bound": True}},
            "required": ["x"],
        },
        screen_size=(1920, 1080),
    )
    assert validator.validate({"x": 1919})["x"] == 1919
    with pytest.raises(ToolValidationError):
        validator.validate({"x": 1920})
    with pytest.raises(ToolValidationError):
        validator.validate({"x": -1})


def test_boolean_is_not_accepted_as_an_integer():
    with pytest.raises(ToolValidationError):
        coerce_int("x", True)


# --- enums and keys --------------------------------------------------------


def test_enum_is_case_insensitive_and_canonical():
    validator = Validator({
        "type": "object",
        "properties": {"button": {"type": "string", "enum": ["left", "right", "middle"],
                                  "default": "left"}},
    })
    assert validator.validate({"button": "RIGHT"})["button"] == "right"
    with pytest.raises(ToolValidationError):
        validator.validate({"button": "sideways"})


def test_key_names_are_validated():
    assert normalize_key("ENTER") == "enter"
    assert normalize_key("a") == "a"
    with pytest.raises(ToolValidationError):
        normalize_key("not-a-real-key")


def test_text_is_never_coerced_from_other_types():
    validator = Validator({
        "type": "object",
        "properties": {"text": {"type": "string", "x-preserve": True}},
        "required": ["text"],
    })
    with pytest.raises(ToolValidationError):
        validator.validate({"text": 123})
    with pytest.raises(ToolValidationError):
        validator.validate({"text": None})


# --- schema serialisation -------------------------------------------------


def test_validator_only_keys_are_stripped_before_sending_to_the_model():
    schema = {
        "type": "object",
        "properties": {"text": {"type": "string", "x-preserve": True, "description": "d"}},
    }
    cleaned = schema_for_ollama(schema)
    assert cleaned["properties"]["text"] == {"type": "string", "description": "d"}
