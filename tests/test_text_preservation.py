"""Typed text is data, not a prompt.

Every string here must survive the fast-path parser, argument validation and the
typing handler unchanged - byte for byte.
"""

from __future__ import annotations

import pytest

from jarvis.core.context import ToolContext
from jarvis.core.executor import Executor, ToolSpec
from jarvis.fastpath import parse_direct_typing_command
from jarvis.tools import computer
from jarvis.tools.specs import SPEC_BY_NAME

ADVERSARIAL = [
    "hello",
    "hello world",
    "  hello   world  ",
    "Hello World!",
    "hello\tworld",
    "line1\nline2",
    'say "hello"',
    "it's a test?",
    "trailing space ",
    " leading space",
    "double  space",
    "under_score",
    "snake_case_name",
    "camelCaseName",
    "ALLCAPS",
    "MixedCase",
    "teh speling mistke",
    "https://google.com/search?q=python+agent",
    "C:\\Users\\TM\\notes.txt",
    "print('سلام دنیا')",
    "{\"key\": \"value\", \"n\": 1}",
    "سلام",
    "سلام علی",
    "نوت‌پد فارسی",  # zero width non-joiner
    "ماشین حساب",
    "۰۱۲۳۴۵۶۷۸۹",
    "emoji 😀 rocket 🚀",
    "combining é (e + U+0301)",
    "tab\there",
    "!!!punctuation!!!",
    "quotes''and\"\"",
    "back\\slash",
    "percent%sign$",
    "100% sure",
    "-leading-dash",
    "@user#tag",
    "&amp;",
    "ςσδ",
]


def _executor_with_spy(name: str = "type_text"):
    """Use the real spec (real validation) but a handler that records its input."""

    spec = SPEC_BY_NAME[name]
    received: dict[str, object] = {}

    def handler(text, app=None, press_enter=False, context=None):
        received["text"] = text
        received["app"] = app
        received["press_enter"] = press_enter
        return computer.ToolResult.ok(name, "spy", verified=False)

    spy_spec = ToolSpec(
        name=spec.name,
        description=spec.description,
        parameters=spec.parameters,
        handler=handler,
        risk=spec.risk,
        timeout_s=5,
        accepts_context=True,
        verifier=spec.verifier,
    )
    executor = Executor([spy_spec])
    return executor, received


@pytest.mark.parametrize("text", ADVERSARIAL)
def test_validation_preserves_text_byte_for_byte(text):
    executor, received = _executor_with_spy()
    result = executor.run("type_text", {"text": text}, ToolContext(request_id="t"))
    assert result.success is True
    assert received["text"] == text


@pytest.mark.parametrize(
    "command,expected_text",
    [
        ("write hello", "hello"),
        ("write hello world", "hello world"),
        ("write Hello World!", "Hello World!"),
        ("write hello   world", "hello   world"),
        ("type it's fine?", "it's fine?"),
        ("بنویس سلام علی", "سلام علی"),
        ("بنویس ماشین حساب", "ماشین حساب"),
        ("write https://google.com", "https://google.com"),
        # The separator run after the verb is consumed; interior spaces are kept.
        ("write   hello   world", "hello   world"),
        ("write hello and press enter", "hello"),
        ("write hello و اینتر رو بزن", "hello"),
        ("write hello, press enter", "hello"),
        ("تایپ کن hello world", "hello world"),
        ("write hello enter", "hello"),
        # Words that merely end in "enter"/"return" must never be truncated.
        ("write center", "center"),
        ("write myreturn", "myreturn"),
        ("write enter", "enter"),
        ("write hello center", "hello center"),
    ],
)
def test_fast_path_extracts_without_altering_the_text(command, expected_text):
    parsed = parse_direct_typing_command(command)
    assert parsed is not None
    assert parsed["text"] == expected_text


@pytest.mark.parametrize(
    "command",
    [
        "open chrome and write a note",
        "chrome را باز کن و بنویس سلام",
        "how are you",
        "enter",
        "write",
        "type",
    ],
)
def test_fast_path_does_not_trigger_on_other_sentences(command):
    assert parse_direct_typing_command(command) is None


def test_fast_path_marks_the_enter_instruction():
    parsed = parse_direct_typing_command("write hello and press enter")
    assert parsed["press_enter"] is True
    assert parse_direct_typing_command("write hello")["press_enter"] is False


def test_fast_path_does_not_treat_a_word_ending_in_enter_as_an_instruction():
    parsed = parse_direct_typing_command("write center")
    assert parsed == {"text": "center", "press_enter": False}
    parsed = parse_direct_typing_command("write myreturn")
    assert parsed == {"text": "myreturn", "press_enter": False}


@pytest.mark.parametrize("text", ADVERSARIAL)
def test_typing_handler_delivers_the_same_string(monkeypatch, text):
    """The whole tool path, with the desktop replaced by a stub."""

    captured: dict[str, str] = {}

    def fake_delivery(payload, context):
        captured["text"] = payload
        return {"method": "sendinput", "units": len(payload), "clipboard_untouched": True}

    monkeypatch.setattr(computer, "_deliver_text", fake_delivery)
    monkeypatch.setattr(
        computer.win,
        "foreground_window",
        lambda: computer.win.WindowInfo(hwnd=1, title="stub", pid=4242, exe="notepad.exe"),
    )

    result = computer.type_text(text, context=ToolContext(request_id="t"))
    assert result.success is True
    assert captured["text"] == text
    assert result.verified is False  # never claims confirmation it cannot have


def test_fast_path_text_is_never_escape_decoded(monkeypatch):
    """A user who asks for the literal characters \\u0645 must get them."""

    literal = r"\u0645"
    captured: dict[str, str] = {}

    def fake_delivery(payload, context):
        captured["text"] = payload
        return {"method": "sendinput", "units": 1, "clipboard_untouched": True}

    monkeypatch.setattr(computer, "_deliver_text", fake_delivery)
    monkeypatch.setattr(
        computer.win,
        "foreground_window",
        lambda: computer.win.WindowInfo(hwnd=1, title="stub", pid=4242, exe="notepad.exe"),
    )

    context = ToolContext(request_id="t", source="fast_path")
    assert computer.type_text(literal, context=context).success is True
    assert captured["text"] == literal


def test_model_generated_escapes_are_decoded_for_llm_sourced_text():
    text, changed = computer.decode_literal_unicode_escapes(r"\u0633\u0644\u0627\u0645")
    assert text == "سلام"
    assert changed is True


def test_mixed_text_with_a_literal_escape_is_left_alone():
    text, changed = computer.decode_literal_unicode_escapes(r"hello \u0645")
    assert text == r"hello \u0645"
    assert changed is False


def test_prepare_text_does_not_decode_llm_text_containing_real_unicode():
    prepared, metadata = computer.prepare_text("سلام " + r"\u0645", ToolContext(request_id="t"))
    assert prepared == "سلام " + r"\u0645"
    assert metadata["escapes_decoded"] is False
