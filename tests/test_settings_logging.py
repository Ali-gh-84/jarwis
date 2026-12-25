from __future__ import annotations

import json

import pytest

from jarvis.config.settings import Settings
from jarvis.core.logger import JsonlLogger, Redactor, safe_print

TOKEN = "123456789:AAFakeTokenValueForRedactionTests123"


def test_token_is_required():
    settings = Settings.load(env={"TELEGRAM_ALLOWED_CHAT_ID": "42"})
    with pytest.raises(RuntimeError) as exc:
        settings.validate_for_runtime()
    assert "TELEGRAM_BOT_TOKEN" in str(exc.value)


def test_missing_allowlist_refuses_to_start():
    """Fail-closed: an open bot can type anything on this computer."""

    settings = Settings.load(env={"TELEGRAM_BOT_TOKEN": TOKEN})
    with pytest.raises(RuntimeError) as exc:
        settings.validate_for_runtime()
    assert "TELEGRAM_ALLOWED_CHAT_ID" in str(exc.value)
    assert settings.authorization_model().startswith("MISCONFIGURED")


def test_allowlist_permits_startup():
    settings = Settings.load(
        env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_CHAT_ID": "42"}
    )
    settings.validate_for_runtime()
    assert settings.allowed_chat_ids == frozenset({42})


def test_multiple_chat_ids_and_garbage_are_parsed_safely():
    settings = Settings.load(
        env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_CHAT_ID": "42, 99 , abc;7"}
    )
    assert settings.allowed_chat_ids == frozenset({42, 99, 7})


def test_open_access_requires_an_explicit_opt_in():
    settings = Settings.load(env={"TELEGRAM_BOT_TOKEN": TOKEN, "JARVIS_ALLOW_OPEN_ACCESS": "1"})
    settings.validate_for_runtime()
    assert settings.allow_open_access is True
    assert any("ANY" in note for note in settings.advisories())


def test_safe_summary_never_contains_the_token():
    settings = Settings.load(
        env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_CHAT_ID": "42"}
    )
    summary = settings.safe_summary()
    assert TOKEN not in json.dumps(summary)
    assert summary["token_configured"] is True


def test_defaults_are_sane():
    settings = Settings.load(env={})
    assert settings.typing_method in {"auto", "sendinput", "clipboard"}
    assert settings.max_tool_rounds >= 1
    assert settings.ollama_timeout_s > 0
    assert settings.tool_timeout_s > 0


# --- logging ---------------------------------------------------------------


def test_redactor_removes_registered_secrets_and_typed_text():
    redactor = Redactor(literals=(TOKEN,), redact_typed_text=True)
    payload = {"token": TOKEN, "note": f"token is {TOKEN}", "text": "my secret password"}
    redacted = redactor.redact(payload)

    assert redacted["token"] == "***REDACTED***"
    assert TOKEN not in redacted["note"]
    assert redacted["text"].startswith(f"<text {len(payload['text'])} chars")
    assert "password" not in redacted["text"]


def test_redactor_matches_secret_shaped_values_even_in_plain_fields():
    redactor = Redactor()
    redacted = redactor.redact({"message": f"use {TOKEN} please"})
    assert TOKEN not in redacted["message"]
    assert "***REDACTED***" in redacted["message"]


def test_redactor_keeps_normal_text_intact():
    redactor = Redactor()
    text = "سلام علی hello   world"
    assert redactor.redact({"text": text})["text"] == text


def test_logger_redaction_does_not_change_the_original_value():
    """Redaction protects the log, never the value handed to a tool."""

    logger = JsonlLogger(path=None, echo=False)
    logger.add_secret(TOKEN)
    arguments = {"text": f"password is {TOKEN}"}
    logger.event("tool_start", args=arguments)
    assert arguments["text"] == f"password is {TOKEN}"


def test_logger_writes_jsonl_and_survives_unicode(tmp_path):
    path = tmp_path / "logs" / "jarvis.jsonl"
    logger = JsonlLogger(path=path, echo=False)
    logger.add_secret(TOKEN)
    logger.info("user_request", text="سلام علی", token=TOKEN)

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "user_request"
    assert record["text"] == "سلام علی"
    assert record["token"] == "***REDACTED***"
    assert TOKEN not in lines[0]


def test_logger_never_raises_on_an_unwritable_path(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    logger = JsonlLogger(path=blocker / "nested" / "jarvis.jsonl", echo=False)
    logger.info("event", value=1)  # must not raise


def test_safe_print_handles_unencodable_text(capsys):
    safe_print("سلام علی 😀")
    captured = capsys.readouterr()
    assert captured.out or captured.err
