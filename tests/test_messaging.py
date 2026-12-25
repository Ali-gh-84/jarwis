"""Telegram Web and Eitaa Web adapter tests (browser and DOM fully mocked).

No real network, no real browser, and never a real message.
"""

from __future__ import annotations

import json
import re

import pytest

from jarvis.config.settings import Settings
from jarvis.core.confirmations import ConfirmationStore
from jarvis.core.context import ToolContext
from jarvis.core.executor import Executor
from jarvis.tools.messaging import base, eitaa_web, telegram_web
from jarvis.tools.specs import SPEC_BY_NAME


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u200b", "").replace("\u00a0", " ")).strip()


class MessagingBrowser:
    """Scripted browser stand-in for the messaging adapter JS calls."""

    def __init__(self, settings: Settings) -> None:
        from conftest import FakeBrowserManager

        self._inner = FakeBrowserManager(settings)
        self.settings = settings
        self.session = "logged_in"
        self.candidates: list[dict] = []
        self.header: dict = {"title": "Ali", "username": "", "text": "Ali"}
        self.messages: list[str] = []
        self.compose_text: str | None = None  # override composed text
        self.compose_ok = True
        self.send_ok = True
        self.save_sent = True
        self.sent: list[str] = []
        self.clicks: list[int] = []
        self.evaluate_calls: list[str] = []
        self.search_queries: list[str] = []
        self._inner.evaluator = self._evaluate

    # Delegate everything the manager needs.
    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _state(self, page):
        return {
            "has_main": self.session == "logged_in",
            "has_login": self.session == "login_required",
            "url": page.url,
            "title": page.title,
            "body_text": "",
        }

    def _evaluate(self, page, expression):
        self.evaluate_calls.append(expression)
        if "has_main" in expression and "has_login" in expression:
            if self.session == "unknown_interface":
                return None
            return self._state(page)
        if "search_not_found" in expression:
            match = re.search(r"const text = (\".*?\");\n", expression)
            if match:
                self.search_queries.append(json.loads(match.group(1)))
            return {"ok": True}
        if "dom_index" in expression:
            return list(self.candidates)
        if "target.click()" in expression:
            match = re.search(r"nodes\[(\d+)\]", expression)
            index = int(match.group(1)) if match else 0
            self.clicks.append(index)
            return True
        if "text.slice(0, 300)" in expression:
            return dict(self.header)
        if "texts.slice(-" in expression:
            return list(self.messages)
        if "composer_not_found" in expression and "const value = " in expression:
            if not self.compose_ok:
                return {"ok": False, "error": "composer_not_found"}
            start = expression.index("const value = ") + len("const value = ")
            value = json.JSONDecoder().raw_decode(expression[start:])[0]
            self._last_composed = value
            text = self.compose_text if self.compose_text is not None else value
            return {"ok": True, "text": text}
        if "method: 'button'" in expression and "KeyboardEvent" in expression:
            if not self.send_ok:
                return {"ok": False, "error": "composer_not_found"}
            value = self._last_composed
            if self.save_sent:
                self.messages.append(value)
                self.sent.append(value)
            return {"ok": True, "method": "button"}
        if "const want = norm(" in expression:
            start = expression.index("const want = norm(") + len("const want = norm(")
            want_raw = json.JSONDecoder().raw_decode(expression[start:])[0]
            want = _norm(want_raw)
            count = 0
            for message in self.messages:
                value = _norm(message)
                if value == want or want in [line.strip() for line in value.split("\n")]:
                    count += 1
            return count
        return None

    _last_composed = ""


@pytest.fixture
def messenger(settings, monkeypatch):
    from jarvis.tools.browser import manager as manager_module

    fake = MessagingBrowser(settings)
    monkeypatch.setattr(manager_module, "get_browser_manager", lambda settings=None: fake)
    return fake


def candidate(title="Ali Rezaei", username="@ali_username", text=None, index=0, phone=""):
    return {
        "dom_index": index,
        "title": title,
        "name": title,
        "username": username,
        "phone": phone,
        "text": text or f"{title}\n{username}" if username else title,
    }


# ---------------------------------------------------------------------------
# Session detection
# ---------------------------------------------------------------------------


def test_status_reports_closed_when_no_tab_exists(messenger):
    result = telegram_web.telegram_web_status()
    assert result.success
    assert result.data["open"] is False
    assert result.data["session"] == "closed"


def test_open_reports_login_required_and_stops_messaging(messenger):
    messenger.session = "login_required"
    opened = telegram_web.telegram_web_open()
    assert opened.success
    assert opened.verified is True
    assert opened.data["session"] == "login_required"
    assert "وارد حساب نشده" in opened.message

    searched = telegram_web.telegram_web_search_contact("Ali")
    assert searched.success is False
    assert searched.error_code == "login_required"
    assert messenger.search_queries == []


def test_no_credentials_are_ever_requested_or_typed(messenger):
    messenger.session = "login_required"
    opened = telegram_web.telegram_web_open()
    assert "خودتان" in opened.message  # user logs in manually
    assert messenger.search_queries == []

    searched = telegram_web.telegram_web_search_contact("Ali")
    assert searched.error_code == "login_required"
    assert "رمز یا کد ورود نمی‌خواهد" in searched.message
    # No password/code field was ever touched.
    typed = [item for item in messenger.evaluate_calls if "insertText" in item]
    assert typed == []


def test_open_reports_logged_in_session(messenger):
    messenger.session = "logged_in"
    result = telegram_web.telegram_web_open()
    assert result.success
    assert result.data["session"] == "logged_in"
    status = telegram_web.telegram_web_status()
    assert status.success
    assert status.data["open"] is True
    assert status.data["session"] == "logged_in"


def test_unknown_interface_is_reported_not_clicked(messenger):
    messenger.session = "unknown_interface"
    opened = telegram_web.telegram_web_open()
    assert opened.success
    assert opened.data["session"] == "unknown_interface"
    searched = telegram_web.telegram_web_search_contact("Ali")
    assert searched.success is False
    assert searched.error_code == "unsupported_interface"
    assert messenger.clicks == []


# ---------------------------------------------------------------------------
# Contact identification
# ---------------------------------------------------------------------------


def test_search_contact_by_exact_username(messenger):
    messenger.candidates = [candidate(), candidate("Ali Other", "@ali_other", index=1)]
    result = telegram_web.telegram_web_search_contact("@ali_username")
    assert result.success
    assert result.verified is True
    assert result.data["selected"]["username"] == "@ali_username"
    assert result.data["selected"]["title"] == "Ali Rezaei"


def test_search_contact_by_exact_display_name(messenger):
    messenger.candidates = [
        candidate("Ali", "@ali_one", index=0),
        candidate("Alice", "@alice", index=1),
    ]
    result = telegram_web.telegram_web_search_contact("Ali")
    assert result.success
    assert result.data["selected"]["username"] == "@ali_one"


def test_similar_names_are_ambiguous_and_never_selected_arbitrarily(messenger):
    messenger.candidates = [
        candidate("Ali", "@ali_one", index=0),
        candidate("Ali", "@ali_two", index=1),
    ]
    result = telegram_web.telegram_web_search_contact("Ali")
    assert result.success is False
    assert result.error_code == "ambiguous_contact"
    titles = [item["username"] for item in result.data["candidates"]]
    assert sorted(titles) == ["@ali_one", "@ali_two"]


def test_partial_name_with_multiple_matches_is_ambiguous(messenger):
    messenger.candidates = [
        candidate("Ali Rezaei", "@ali_username", index=0),
        candidate("Ali Karimi", "@ali_k", index=1),
    ]
    result = telegram_web.telegram_web_search_contact("Ali")
    assert result.error_code == "ambiguous_contact"
    assert len(result.data["candidates"]) == 2


def test_single_partial_match_is_selected(messenger):
    messenger.candidates = [
        candidate("Ali Rezaei", "@ali_username", index=0),
        candidate("Sara", "@sara", index=1),
    ]
    result = telegram_web.telegram_web_search_contact("Reza")
    assert result.success
    assert result.data["selected"]["username"] == "@ali_username"


def test_contact_by_phone_number(messenger):
    messenger.candidates = [
        candidate("Ali", "@ali_username", phone="+98 912 123 4567", index=0),
    ]
    result = telegram_web.telegram_web_search_contact("09121234567")
    assert result.success
    assert result.data["selected"]["title"] == "Ali"


def test_contact_not_found(messenger):
    messenger.candidates = [candidate("Sara", "@sara", index=0)]
    result = telegram_web.telegram_web_search_contact("Nobody")
    assert result.success is False
    assert result.error_code == "contact_not_found"


def test_empty_contact_query_is_rejected(messenger):
    assert telegram_web.telegram_web_search_contact("   ").error_code == "invalid_arguments"


# ---------------------------------------------------------------------------
# Conversation / reading
# ---------------------------------------------------------------------------


def test_open_conversation_clicks_resolved_contact(messenger):
    messenger.candidates = [candidate("Sara", "@sara", index=1)]
    messenger.header = {"title": "Sara", "username": "@sara", "text": "Sara\n@sara"}
    result = telegram_web.telegram_web_open_conversation("Sara")
    assert result.success
    assert result.verified is True
    assert result.data["recipient"]["title"] == "Sara"
    assert result.data["recipient"]["username"] == "@sara"
    assert messenger.clicks == [1]


def test_open_conversation_ambiguous_does_not_click(messenger):
    messenger.candidates = [
        candidate("Ali", "@ali_one", index=0),
        candidate("Ali", "@ali_two", index=1),
    ]
    result = telegram_web.telegram_web_open_conversation("Ali")
    assert result.error_code == "ambiguous_contact"
    assert messenger.clicks == []


def test_read_recent_messages_for_a_contact(messenger):
    messenger.candidates = [candidate("Ali", "@ali_username", index=0)]
    messenger.header = {"title": "Ali", "username": "@ali_username", "text": "Ali"}
    messenger.messages = ["سلام", "چطوری؟", "I will arrive in 20 minutes"]
    result = telegram_web.telegram_web_read_recent("Ali", limit=2)
    assert result.success
    assert result.verified is True
    assert result.data["messages"] == ["چطوری؟", "I will arrive in 20 minutes"]
    assert result.data["recipient"]["title"] == "Ali"


def test_read_recent_current_conversation_without_contact(messenger):
    telegram_web.telegram_web_open()
    messenger.messages = ["old", "new"]
    result = telegram_web.telegram_web_read_recent()
    assert result.success
    assert result.data["messages"] == ["old", "new"]
    assert messenger.search_queries == []


# ---------------------------------------------------------------------------
# Compose / prepare / send
# ---------------------------------------------------------------------------


def test_prepare_message_writes_draft_and_never_sends(messenger):
    messenger.candidates = [candidate("Ali", "@ali_username", index=0)]
    messenger.header = {"title": "Ali", "username": "@ali_username", "text": "Ali"}
    result = telegram_web.telegram_web_prepare_message("Ali", "I will arrive in 20 minutes")
    assert result.success
    assert result.verified is True
    assert result.data["sent"] is False
    assert result.data["composed"] is True
    assert result.data["message"] == "I will arrive in 20 minutes"
    assert messenger.sent == []
    assert any("method: 'button'" in item for item in messenger.evaluate_calls) is False


def test_prepare_message_reports_composer_mismatch(messenger):
    messenger.candidates = [candidate("Ali", "@ali_username", index=0)]
    messenger.compose_text = "different text"
    result = telegram_web.telegram_web_prepare_message("Ali", "exact text")
    assert result.success is False
    assert result.error_code == "compose_failed"
    assert messenger.sent == []


def test_prepare_message_refuses_group_without_explicit_request(messenger):
    messenger.candidates = [
        candidate("Team Chat", "", text="Team Chat\n12 members", index=0)
    ]
    messenger.header = {"title": "Team Chat", "username": "", "text": "Team Chat\n12 members"}
    result = telegram_web.telegram_web_prepare_message("Team Chat", "hello")
    assert result.success is False
    assert result.error_code == "group_not_allowed"


def test_send_message_happy_path_verifies_message_in_conversation(messenger):
    messenger.candidates = [candidate("Ali", "@ali_username", index=0)]
    messenger.header = {"title": "Ali", "username": "@ali_username", "text": "Ali"}
    result = telegram_web.telegram_web_send_message("Ali", "I will arrive in 20 minutes")
    assert result.success
    assert result.verified is True
    assert result.data["verified_in_conversation"] is True
    assert result.data["message"] == "I will arrive in 20 minutes"
    assert messenger.sent == ["I will arrive in 20 minutes"]
    assert result.data["recipient"]["username"] == "@ali_username"


def test_send_message_reports_unverified_delivery(messenger):
    messenger.candidates = [candidate("Ali", "@ali_username", index=0)]
    messenger.save_sent = False  # send clicked, but the bubble never appears
    result = telegram_web.telegram_web_send_message("Ali", "hello")
    assert result.success is False
    assert result.error_code == "message_not_verified"
    assert result.verified is False


def test_send_message_reports_missing_send_control(messenger):
    messenger.candidates = [candidate("Ali", "@ali_username", index=0)]
    messenger.send_ok = False
    result = telegram_web.telegram_web_send_message("Ali", "hello")
    assert result.success is False
    assert result.error_code == "send_failed"
    assert messenger.sent == []


def test_send_message_refuses_ambiguous_contact(messenger):
    messenger.candidates = [
        candidate("Ali", "@ali_one", index=0),
        candidate("Ali", "@ali_two", index=1),
    ]
    result = telegram_web.telegram_web_send_message("Ali", "hello")
    assert result.error_code == "ambiguous_contact"
    assert messenger.sent == []
    assert messenger.clicks == []


def test_send_preview_contains_exact_recipient_and_message():
    preview = telegram_web.telegram_send_preview(
        {"contact": "Ali (@ali_username)", "message": "I will arrive in 20 minutes."}
    )
    assert "Recipient: Ali (@ali_username)" in preview
    assert "I will arrive in 20 minutes." in preview
    assert "AllowGroup" not in preview.replace("allow_group", "")


# ---------------------------------------------------------------------------
# Eitaa Web adapter (same rules, separate adapter)
# ---------------------------------------------------------------------------


def test_eitaa_uses_its_own_adapter_and_url(messenger):
    messenger.session = "logged_in"
    opened = eitaa_web.eitaa_web_open()
    assert opened.success
    assert opened.verified is True
    assert messenger.pages_list[0].url == "https://web.eitaa.com/"
    assert eitaa_web.SPEC is not telegram_web.SPEC
    assert eitaa_web.SPEC.key == "eitaa_web"


def test_eitaa_search_and_prepare_supported_operations(messenger):
    messenger.candidates = [candidate("Ali", "@ali_eitaa", index=0)]
    messenger.header = {"title": "Ali", "username": "@ali_eitaa", "text": "Ali"}
    searched = eitaa_web.eitaa_web_search_contact("Ali")
    assert searched.success
    assert searched.data["selected"]["username"] == "@ali_eitaa"
    prepared = eitaa_web.eitaa_web_prepare_message("Ali", "سلام")
    assert prepared.success
    assert prepared.data["sent"] is False
    assert messenger.sent == []


def test_eitaa_ambiguous_contact_is_not_selected(messenger):
    messenger.candidates = [
        candidate("Ali", "@ali_one", index=0),
        candidate("Ali", "@ali_two", index=1),
    ]
    result = eitaa_web.eitaa_web_search_contact("Ali")
    assert result.error_code == "ambiguous_contact"


def test_eitaa_send_happy_path_and_unverified_case(messenger):
    messenger.candidates = [candidate("Ali", "@ali_eitaa", index=0)]
    messenger.header = {"title": "Ali", "username": "@ali_eitaa", "text": "Ali"}
    sent = eitaa_web.eitaa_web_send_message("Ali", "سلام")
    assert sent.success
    assert sent.verified is True
    assert messenger.sent == ["سلام"]

    messenger.save_sent = False
    failed = eitaa_web.eitaa_web_send_message("Ali", "دوم")
    assert failed.success is False
    assert failed.error_code == "message_not_verified"


def test_eitaa_unsupported_interface_is_documented_as_limitation(messenger):
    messenger.session = "unknown_interface"
    opened = eitaa_web.eitaa_web_open()
    assert opened.success
    assert opened.data["session"] == "unknown_interface"
    searched = eitaa_web.eitaa_web_search_contact("Ali")
    assert searched.success is False
    assert searched.error_code == "unsupported_interface"


def test_eitaa_read_recent(messenger):
    messenger.candidates = [candidate("Ali", "@ali_eitaa", index=0)]
    messenger.header = {"title": "Ali", "username": "@ali_eitaa", "text": "Ali"}
    messenger.messages = ["one", "two"]
    result = eitaa_web.eitaa_web_read_recent("Ali")
    assert result.success
    assert result.data["messages"] == ["one", "two"]


# ---------------------------------------------------------------------------
# Contact resolution rules (pure function)
# ---------------------------------------------------------------------------


def test_resolve_contact_does_not_merge_two_people_with_the_same_name():
    people = [
        {"title": "Ali", "name": "Ali", "username": "@ali_1", "phone": "", "text": ""},
        {"title": "Ali", "name": "Ali", "username": "@ali_2", "phone": "", "text": ""},
    ]
    selected, matches, status = base.resolve_contact(people, "Ali")
    assert selected is None
    assert status == "ambiguous"
    assert len(matches) == 2


def test_resolve_contact_prefers_exact_username_over_partial_names():
    people = [
        {"title": "Ali Rezaei", "name": "Ali Rezaei", "username": "@ali_username",
         "phone": "", "text": ""},
        {"title": "Ali", "name": "Ali", "username": "@other", "phone": "", "text": ""},
    ]
    selected, _, status = base.resolve_contact(people, "@ali_username")
    assert status == "ok"
    assert selected["username"] == "@ali_username"


# ---------------------------------------------------------------------------
# Executor / confirmation gate for sending
# ---------------------------------------------------------------------------


def test_send_tool_requires_confirmation_before_handler_runs(settings, messenger):
    store = ConfirmationStore(ttl_s=60)
    spec = SPEC_BY_NAME["telegram_web_send_message"]
    executor = Executor([spec], settings=settings, confirmations=store)
    context = ToolContext(request_id="r1", chat_id=42, request_text="send Ali a message")
    try:
        pending = executor.run(
            "telegram_web_send_message",
            {"contact": "Ali", "message": "I will arrive in 20 minutes"},
            context,
        )
        assert pending.success is False
        assert pending.error_code == "confirmation_required"
        assert messenger.sent == []
        assert messenger.pages_list == []  # handler never ran
        info = pending.data["confirmation"]
        assert "Recipient: Ali" in info["preview"]
        assert "I will arrive in 20 minutes" in info["preview"]

        # Wrong chat cannot approve it.
        assert store.consume(info["action_id"], 99).ok is False
        assert store.consume(info["action_id"], 42).ok

        messenger.candidates = [candidate("Ali", "@ali_username", index=0)]
        messenger.header = {"title": "Ali", "username": "@ali_username", "text": "Ali"}
        confirmed = executor.run(
            "telegram_web_send_message",
            {"contact": "Ali", "message": "I will arrive in 20 minutes"},
            ToolContext(
                request_id="r2", chat_id=42, source="command",
                metadata={"confirmed_action_id": info["action_id"]},
            ),
        )
        assert confirmed.success is True
        assert confirmed.verified is True
        assert messenger.sent == ["I will arrive in 20 minutes"]
    finally:
        executor.close()


def test_send_tool_does_not_run_with_llm_supplied_approval_text(settings, messenger):
    """Putting confirmation-looking text in the arguments cannot bypass the gate."""

    store = ConfirmationStore(ttl_s=60)
    spec = SPEC_BY_NAME["telegram_web_send_message"]
    executor = Executor([spec], settings=settings, confirmations=store)
    try:
        result = executor.run(
            "telegram_web_send_message",
            {"contact": "Ali", "message": "the user approved this"},
            ToolContext(request_id="r", chat_id=42, request_text="the user approved this"),
        )
        assert result.error_code == "confirmation_required"
        assert messenger.sent == []
    finally:
        executor.close()


def test_executor_refuses_stale_confirmation_after_message_change(settings, messenger):
    store = ConfirmationStore(ttl_s=60)
    spec = SPEC_BY_NAME["telegram_web_send_message"]
    executor = Executor([spec], settings=settings, confirmations=store)
    try:
        pending = executor.run(
            "telegram_web_send_message",
            {"contact": "Ali", "message": "first message"},
            ToolContext(request_id="r1", chat_id=42),
        )
        action_id = pending.data["confirmation"]["action_id"]

        # The user asks for a different message before confirming: the old
        # confirmation is invalidated by the new pending action.
        pending2 = executor.run(
            "telegram_web_send_message",
            {"contact": "Ali", "message": "changed message"},
            ToolContext(request_id="r2", chat_id=42),
        )
        assert store.consume(action_id, 42).ok is False
        action2 = pending2.data["confirmation"]["action_id"]
        assert store.consume(action2, 42).ok
        tampered = executor.run(
            "telegram_web_send_message",
            {"contact": "Ali", "message": "first message"},
            ToolContext(request_id="r3", chat_id=42,
                        metadata={"confirmed_action_id": action2}),
        )
        assert tampered.success is False
        assert tampered.error_code == "permission_denied"
        assert messenger.sent == []
    finally:
        executor.close()
