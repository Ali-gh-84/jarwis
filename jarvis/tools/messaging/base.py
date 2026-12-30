"""Shared browser-driven workflow for web messenger adapters.

Telegram Web and Eitaa Web are different websites with different DOMs. Everything
that is platform-independent lives here; each platform module supplies its own
``MessengerSpec`` (URL, selectors, display name). No platform-specific detail leaks
into the other adapter.

Safety rules implemented here:

* JARVIS never asks for, reads, stores or types a password or login code. If the
  automation browser profile is not logged in, the user is asked to log in manually.
* Contact resolution is strict: an exact username / phone / display name is required,
  or a single unambiguous partial match. Several similar contacts return
  ``ambiguous_contact`` with the candidate list; nothing is selected arbitrarily.
* ``*_prepare_message`` only writes a draft into the composer, never sends.
* ``*_send_message`` is executed only through the executor's confirmation gate; this
  module additionally verifies that the sent text really appears in the conversation.
* Group/channel targets are refused unless the caller sets ``allow_group=True``.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from jarvis.core.result import ToolResult
from jarvis.tools.browser import manager as browser_manager
from jarvis.tools.browser.cdp import BrowserError
from jarvis.tools.browser.manager import PageInfo


@dataclass(frozen=True)
class MessengerSpec:
    key: str
    tool_prefix: str
    display_name: str
    url: str
    origin_hosts: tuple[str, ...]
    main_selectors: tuple[str, ...]
    login_selectors: tuple[str, ...]
    search_selectors: tuple[str, ...]
    chat_item_selectors: tuple[str, ...]
    message_selectors: tuple[str, ...]
    header_selectors: tuple[str, ...]
    composer_selectors: tuple[str, ...]
    send_selectors: tuple[str, ...]


# ---------------------------------------------------------------------------
# JS helpers
# ---------------------------------------------------------------------------

_PICK_FN = (
    "const pick = (sels, root=document) => { for (const s of sels) {"
    " try { const e = root.querySelector(s); if (e) return e; } catch(e){} } return null; };"
)
_PICK_ALL_FN = (
    "const all = (sels) => { for (const s of sels) { try {"
    " const list = Array.from(document.querySelectorAll(s)); if (list.length) return list;"
    " } catch(e){} } return []; };"
)
_NORMALISE_JS = (
    "const norm = (s) => (s || '').replace(/\\u200b/g, '').replace(/\\u00a0/g, ' ')"
    ".replace(/\\s+/g, ' ').trim();"
)


def _sel(values: Iterable[str]) -> str:
    return json.dumps(list(values), ensure_ascii=False)


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u200b", "").replace("\u00a0", " ")).strip()


def _action(spec: MessengerSpec, suffix: str) -> str:
    return f"{spec.tool_prefix}_{suffix}"


# ---------------------------------------------------------------------------
# Page / session detection
# ---------------------------------------------------------------------------


def _host_matches(page: PageInfo, spec: MessengerSpec) -> bool:
    try:
        host = (urlsplit(page.url or "").hostname or "").lower()
    except Exception:
        return False
    return any(host == item or host.endswith("." + item) for item in spec.origin_hosts)


def find_page(manager: browser_manager.BrowserManager, spec: MessengerSpec) -> PageInfo | None:
    try:
        pages = manager.pages()
    except BrowserError:
        return None
    for page in pages:
        if _host_matches(page, spec):
            return page
    return None


def _state_js(spec: MessengerSpec) -> str:
    return (
        "(() => {"
        + _PICK_FN
        + f" const main = pick({_sel(spec.main_selectors)});"
        + f" const login = pick({_sel(spec.login_selectors)});"
        + " if (!main && !login) return null;"
        + " return {has_main: !!main, has_login: !!login, url: location.href,"
        + " title: document.title,"
        + " body_text: ((document.body && document.body.innerText) || '').slice(0, 400)};"
        + "})()"
    )


def _read_state(
    manager: browser_manager.BrowserManager, spec: MessengerSpec, page: PageInfo
) -> dict[str, Any]:
    try:
        state = manager.evaluate(page, _state_js(spec), await_promise=False, timeout_s=3.0)
    except BrowserError:
        state = None
    if not isinstance(state, Mapping):
        return {"session": "unknown_interface", "open": True}
    if state.get("has_login"):
        return {
            "session": "login_required",
            "open": True,
            "url": state.get("url"),
            "title": state.get("title"),
        }
    if state.get("has_main"):
        return {
            "session": "logged_in",
            "open": True,
            "url": state.get("url"),
            "title": state.get("title"),
        }
    return {"session": "unknown_interface", "open": True, "url": state.get("url")}


def _ensure_page(
    spec: MessengerSpec,
    action: str,
    *,
    create: bool = True,
) -> tuple[browser_manager.BrowserManager | None, PageInfo | None, ToolResult | None]:
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
        page = find_page(manager, spec)
        if page is None:
            if not create:
                return manager, None, None
            page = manager.new_tab("about:blank")
            manager.navigate(page, spec.url)
        # Wait until either the app shell or a login form is visible.
        manager.wait_for(
            page,
            _state_js(spec),
            timeout_s=manager.settings.messaging_wait_s,
        )
    except BrowserError as exc:
        return manager, None, ToolResult.fail(
            action,
            f"{spec.display_name} در مرورگر اتوماسیون باز نشد: {exc.message}",
            error_code=exc.code,
        )
    return manager, page, None


def _session_error(spec: MessengerSpec, action: str, state: Mapping[str, Any]) -> ToolResult | None:
    session = state.get("session")
    if session == "logged_in":
        return None
    if session == "login_required":
        return ToolResult.fail(
            action,
            f"در {spec.display_name} وارد حساب نشده‌اید. JARVIS هرگز رمز یا کد ورود "
            "نمی‌خواهد؛ لطفاً خودتان در پنجرهٔ مرورگر اتوماسیون وارد شوید و دوباره "
            "تلاش کنید.",
            error_code="login_required",
            data={"session": session, "url": state.get("url")},
        )
    return ToolResult.fail(
        action,
        f"رابط {spec.display_name} شناسایی نشد (ساختار صفحه پشتیبانی نشده یا هنوز "
        "بارگذاری نشده است). این عملیات برای این پلتفرم تأییدشده نیست.",
        error_code="unsupported_interface",
        data={"session": session, "url": state.get("url")},
    )


def _require_session(
    spec: MessengerSpec, suffix: str
) -> tuple[browser_manager.BrowserManager | None, PageInfo | None, ToolResult | None]:
    action = _action(spec, suffix)
    manager, page, error = _ensure_page(spec, action, create=True)
    if error is not None or manager is None or page is None:
        return manager, page, error
    state = _read_state(manager, spec, page)
    error = _session_error(spec, action, state)
    return manager, page, error


# ---------------------------------------------------------------------------
# Open / status
# ---------------------------------------------------------------------------


def open_web(spec: MessengerSpec) -> ToolResult:
    action = _action(spec, "open")
    manager, page, error = _ensure_page(spec, action, create=True)
    if error is not None or manager is None or page is None:
        return error or ToolResult.fail(action, "باز نشد.", error_code="browser_unavailable")

    state = _read_state(manager, spec, page)
    session = state.get("session")
    if session == "logged_in":
        message = f"{spec.display_name} باز است و نشست ورود فعال است."
    elif session == "login_required":
        message = (
            f"{spec.display_name} باز شد اما وارد حساب نشده‌اید. لطفاً خودتان در "
            "پنجرهٔ مرورگر اتوماسیون وارد شوید."
        )
    else:
        message = (
            f"{spec.display_name} باز شد اما رابط آن شناسایی نشد؛ ممکن است این نسخه "
            "از سایت پشتیبانی نشود."
        )
    return ToolResult.ok(
        action,
        message,
        data={"session": session, "url": state.get("url"), "tab_id": page.id,
              "browser": "chrome-automation-profile"},
        verified=True,
    )


def status(spec: MessengerSpec) -> ToolResult:
    action = _action(spec, "status")
    manager = browser_manager.get_browser_manager()
    try:
        manager.ensure_running()
    except BrowserError as exc:
        return ToolResult.fail(action, f"مرورگر اتوماسیون در دسترس نیست: {exc.message}",
                               error_code=exc.code)
    page = find_page(manager, spec)
    if page is None:
        return ToolResult.ok(
            action,
            f"{spec.display_name} باز نیست.",
            data={"open": False, "session": "closed", "url": None},
            verified=True,
        )
    state = _read_state(manager, spec, page)
    return ToolResult.ok(
        action,
        f"{spec.display_name}: {state.get('session')}",
        data={"open": True, "session": state.get("session"), "url": state.get("url"),
              "tab_id": page.id},
        verified=True,
    )


# ---------------------------------------------------------------------------
# Contact search / resolution
# ---------------------------------------------------------------------------


def _search_js(spec: MessengerSpec, query: str) -> str:
    return (
        "(() => {"
        + _PICK_FN
        + f" const input = pick({_sel(spec.search_selectors)});"
        + " if (!input) return {ok: false, error: 'search_not_found'};"
        + " input.focus();"
        + " const text = " + json.dumps(query, ensure_ascii=False) + ";"
        + " if (input.tagName === 'INPUT' || input.tagName === 'TEXTAREA') {"
        + "   const proto = input.tagName === 'INPUT' ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;"
        + "   const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;"
        + "   if (setter) setter.call(input, text); else input.value = text;"
        + "   input.dispatchEvent(new Event('input', {bubbles: true}));"
        + "   input.dispatchEvent(new Event('change', {bubbles: true}));"
        + " } else {"
        + "   document.execCommand('selectAll', false, null);"
        + "   document.execCommand('insertText', false, text);"
        + " }"
        + " return {ok: true};"
        + "})()"
    )


def _extract_items_js(spec: MessengerSpec) -> str:
    return (
        "(() => {"
        + _PICK_ALL_FN
        + f" const nodes = all({_sel(spec.chat_item_selectors)});"
        + " const out = [];"
        + " nodes.forEach((el, i) => {"
        + "   const text = ((el.innerText || '').trim().replace(/[ \\t]+/g, ' '));"
        + "   if (!text) return;"
        + "   const lines = text.split('\\n').map(x => x.trim()).filter(Boolean);"
        + "   const titleEl = el.querySelector('.peer-title, .fullName, .name, .title, .chat-title, strong');"
        + "   const title = titleEl ? ((titleEl.innerText || '').trim()) : (lines[0] || '');"
        + "   const usernameMatch = text.match(/@[A-Za-z0-9_]{3,}/);"
        + "   const phoneMatch = text.match(/\\+\\d[\\d\\s\\-]{6,}/);"
        + "   out.push({dom_index: i, title: title || (lines[0] || ''), name: lines[0] || title,"
        + "     username: usernameMatch ? usernameMatch[0] : '',"
        + "     phone: phoneMatch ? phoneMatch[0] : '',"
        + "     text: text.slice(0, 200)});"
        + " });"
        + " return out.slice(0, 30);"
        + "})()"
    )


def resolve_contact(
    candidates: list[Mapping[str, Any]], query: str
) -> tuple[Mapping[str, Any] | None, list[Mapping[str, Any]], str]:
    """Return (selected, matches, status) where status is ok/ambiguous/not_found."""

    q = (query or "").strip()
    ql = q.lower()
    q_user = ql.lstrip("@")
    q_digits = re.sub(r"\D", "", q)

    def username_of(item: Mapping[str, Any]) -> str:
        return str(item.get("username") or "").lstrip("@").lower()

    def names_of(item: Mapping[str, Any]) -> list[str]:
        return [
            str(item.get("title") or "").strip().lower(),
            str(item.get("name") or "").strip().lower(),
        ]

    def is_exact(item: Mapping[str, Any]) -> bool:
        if q_user and username_of(item) and username_of(item) == q_user:
            return True
        if ql and ql in names_of(item):
            return True
        phone = re.sub(r"\D", "", str(item.get("phone") or ""))
        if q_digits and len(q_digits) >= 7 and phone:
            if q_digits in phone:
                return True
            # Local format (0912...) vs international (+98 912...): compare last 10 digits.
            if len(q_digits) >= 10 and q_digits[-10:] in phone:
                return True
        return False

    exact = [item for item in candidates if is_exact(item)]
    if len(exact) == 1:
        return exact[0], exact, "ok"
    if len(exact) > 1:
        return None, exact, "ambiguous"

    partial = []
    for item in candidates:
        names = names_of(item)
        username = username_of(item)
        if ql and any(ql in name for name in names if name):
            partial.append(item)
        elif q_user and username and q_user in username:
            partial.append(item)
    if len(partial) == 1:
        return partial[0], partial, "ok"
    if len(partial) > 1:
        return None, partial, "ambiguous"
    return None, [], "not_found"


def _search_in_page(
    manager: browser_manager.BrowserManager,
    spec: MessengerSpec,
    page: PageInfo,
    query: str,
) -> tuple[list[dict[str, Any]], ToolResult | None]:
    action = _action(spec, "search_contact")
    try:
        typed = manager.evaluate(page, _search_js(spec, query), await_promise=False)
        if not isinstance(typed, Mapping) or not typed.get("ok"):
            return [], ToolResult.fail(
                action,
                f"کادر جستجوی {spec.display_name} پیدا نشد.",
                error_code="search_not_found",
                data={"platform": spec.key},
            )
        items = manager.wait_for(
            page, _extract_items_js(spec), timeout_s=manager.settings.messaging_wait_s
        )
        if not items:
            # One last read after the wait, so an empty list is an honest answer.
            items = manager.evaluate(page, _extract_items_js(spec), await_promise=False)
    except BrowserError as exc:
        return [], ToolResult.fail(
            action, f"جستجوی مخاطب ناموفق بود: {exc.message}", error_code=exc.code
        )
    return [dict(item) for item in items or [] if isinstance(item, Mapping)], None


def _public_candidate(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "title": str(item.get("title") or ""),
        "username": str(item.get("username") or ""),
        "phone": str(item.get("phone") or ""),
        "preview": str(item.get("text") or "")[:120],
    }


def search_contact(spec: MessengerSpec, query: str) -> ToolResult:
    action = _action(spec, "search_contact")
    if not str(query).strip():
        return ToolResult.fail(action, "نام مخاطب خالی است.", error_code="invalid_arguments")

    manager, page, error = _require_session(spec, "search_contact")
    if error is not None or manager is None or page is None:
        return error or ToolResult.fail(action, "نشست در دسترس نیست.", error_code="login_required")

    candidates, search_error = _search_in_page(manager, spec, page, str(query))
    if search_error is not None:
        return search_error

    selected, matches, status = resolve_contact(candidates, str(query))
    public = [_public_candidate(item) for item in candidates]
    if status == "ambiguous":
        return ToolResult.fail(
            action,
            f"چند مخاطب با «{query}» مطابقت دارند؛ لطفاً مشخص کنید کدام نفر مد نظر است.",
            error_code="ambiguous_contact",
            data={"candidates": [_public_candidate(item) for item in matches],
                  "all_candidates": public},
        )
    if status == "not_found":
        return ToolResult.fail(
            action,
            f"مخاطبی با «{query}» پیدا نشد.",
            error_code="contact_not_found",
            data={"query": query, "candidates": public},
        )

    info = _public_candidate(selected or {})
    return ToolResult.ok(
        action,
        f"مخاطب پیدا شد: «{info['title']}»"
        + (f" ({info['username']})" if info["username"] else ""),
        data={"query": query, "selected": info, "candidates": public, "exact": True},
        verified=True,
    )


# ---------------------------------------------------------------------------
# Conversation
# ---------------------------------------------------------------------------


def _click_item_js(spec: MessengerSpec, dom_index: int) -> str:
    return (
        "(() => {"
        + _PICK_ALL_FN
        + f" const nodes = all({_sel(spec.chat_item_selectors)});"
        + f" const el = nodes[{int(dom_index)}];"
        + " if (!el) return false;"
        + " const target = el.closest('a, button, [role=\"button\"]') || el;"
        + " target.click();"
        + " return true;"
        + "})()"
    )


def _header_js(spec: MessengerSpec) -> str:
    return (
        "(() => {"
        + _PICK_FN
        + f" const header = pick({_sel(spec.header_selectors)});"
        + " const text = header ? ((header.innerText || '').trim()) : (document.title || '');"
        + " const username = (text.match(/@[A-Za-z0-9_]{3,}/) || [''])[0];"
        + " return {title: (text.split('\\n')[0] || '').trim(), text: text.slice(0, 300),"
        + "   username: username};"
        + "})()"
    )


def _header_matches_selected(header: Any, selected: Mapping[str, Any]) -> bool:
    """True once the conversation header shows the selected contact."""

    if not isinstance(header, Mapping):
        return False
    blob = " ".join(
        str(header.get(key) or "") for key in ("title", "text", "username")
    ).lower()
    if not blob.strip():
        return False
    for key in ("title", "name", "username"):
        value = str(selected.get(key) or "").strip().lower()
        if not value:
            continue
        if value in blob or value.lstrip("@") in blob:
            return True
    return False


def _wait_for_header(
    manager: browser_manager.BrowserManager,
    spec: MessengerSpec,
    page: PageInfo,
    selected: Mapping[str, Any],
) -> dict[str, Any]:
    """Condition-based wait for the conversation to switch (replaces sleep(0.6))."""

    wait_s = max(
        0.3,
        min(
            float(getattr(manager.settings, "messaging_wait_s", 6.0)),
            float(getattr(manager.settings, "browser_wait_timeout_s", 6.0)),
        ),
    )
    deadline = time.monotonic() + wait_s
    header: Any = None
    while True:
        header = manager.evaluate(page, _header_js(spec), await_promise=False)
        if _header_matches_selected(header, selected):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return dict(header) if isinstance(header, Mapping) else {}


def _open_conversation_in_page(
    manager: browser_manager.BrowserManager,
    spec: MessengerSpec,
    page: PageInfo,
    contact: str,
) -> tuple[dict[str, Any] | None, ToolResult | None]:
    action = _action(spec, "open_conversation")
    candidates, search_error = _search_in_page(manager, spec, page, contact)
    if search_error is not None:
        return None, search_error
    selected, matches, status = resolve_contact(candidates, contact)
    if status == "ambiguous":
        return None, ToolResult.fail(
            action,
            f"چند مخاطب با «{contact}» مطابقت دارند؛ لطفاً مشخص کنید کدام نفر مد نظر است.",
            error_code="ambiguous_contact",
            data={"candidates": [_public_candidate(item) for item in matches]},
        )
    if status == "not_found" or selected is None:
        return None, ToolResult.fail(
            action,
            f"مخاطبی با «{contact}» پیدا نشد.",
            error_code="contact_not_found",
            data={"query": contact, "candidates": [_public_candidate(item) for item in candidates]},
        )

    try:
        clicked = manager.evaluate(
            page, _click_item_js(spec, int(selected.get("dom_index", 0))), await_promise=False
        )
        if not clicked:
            return None, ToolResult.fail(
                action, "باز کردن گفتگو ناموفق بود: آیتم مخاطب پیدا نشد.",
                error_code="conversation_not_opened",
            )
        header = _wait_for_header(manager, spec, page, selected)
    except BrowserError as exc:
        return None, ToolResult.fail(
            action, f"باز کردن گفتگو ناموفق بود: {exc.message}", error_code=exc.code
        )

    text_blob = (str(header.get("text") or "") + " " + str(selected.get("text") or "")).lower()
    is_group = bool(
        re.search(r"\b\d[\d\s,]*\s*(members?|subscribers?)\b|عضو|اعضا|دنبال‌کننده", text_blob)
    )
    recipient = {
        "title": str(header.get("title") or selected.get("title") or ""),
        "username": str(header.get("username") or selected.get("username") or ""),
        "is_group_heuristic": is_group,
        "candidate": _public_candidate(selected),
    }
    return recipient, None


def open_conversation(spec: MessengerSpec, contact: str) -> ToolResult:
    action = _action(spec, "open_conversation")
    if not str(contact).strip():
        return ToolResult.fail(action, "نام مخاطب خالی است.", error_code="invalid_arguments")
    manager, page, error = _require_session(spec, "open_conversation")
    if error is not None or manager is None or page is None:
        return error or ToolResult.fail(action, "نشست در دسترس نیست.", error_code="login_required")

    recipient, open_error = _open_conversation_in_page(manager, spec, page, str(contact))
    if open_error is not None:
        open_error.action = action
        return open_error

    return ToolResult.ok(
        action,
        f"گفتگو با «{recipient['title']}» باز شد.",
        data={"recipient": recipient, "platform": spec.key},
        verified=True,
    )


# ---------------------------------------------------------------------------
# Reading messages
# ---------------------------------------------------------------------------


def _messages_js(spec: MessengerSpec, limit: int) -> str:
    return (
        "(() => {"
        + _PICK_ALL_FN
        + f" const nodes = all({_sel(spec.message_selectors)});"
        + " const texts = nodes.map(el => ((el.innerText || '').trim()))"
        + ".filter(t => t.length > 0);"
        + f" return texts.slice(-{int(limit)});"
        + "})()"
    )


def read_recent(spec: MessengerSpec, contact: str | None = None, limit: int = 10) -> ToolResult:
    action = _action(spec, "read_recent")
    count = max(1, min(int(limit), 50))
    manager, page, error = _require_session(spec, "read_recent")
    if error is not None or manager is None or page is None:
        return error or ToolResult.fail(action, "نشست در دسترس نیست.", error_code="login_required")

    recipient: dict[str, Any] | None = None
    if contact:
        recipient, open_error = _open_conversation_in_page(manager, spec, page, contact)
        if open_error is not None:
            open_error.action = action
            return open_error
    else:
        try:
            header = manager.evaluate(page, _header_js(spec), await_promise=False)
            recipient = dict(header) if isinstance(header, Mapping) else None
        except BrowserError:
            recipient = None

    try:
        messages = manager.evaluate(page, _messages_js(spec, count), await_promise=False)
    except BrowserError as exc:
        return ToolResult.fail(action, f"خواندن پیام‌ها ناموفق بود: {exc.message}",
                               error_code=exc.code)

    texts = [str(item) for item in (messages or []) if str(item).strip()][-count:]
    return ToolResult.ok(
        action,
        f"{len(texts)} پیام اخیر خوانده شد.",
        data={
            "recipient": recipient,
            "messages": texts,
            "count": len(texts),
            "platform": spec.key,
        },
        verified=True,
    )


# ---------------------------------------------------------------------------
# Compose / prepare / send
# ---------------------------------------------------------------------------


def _compose_js(spec: MessengerSpec, text: str) -> str:
    return (
        "(() => {"
        + _PICK_FN
        + f" const box = pick({_sel(spec.composer_selectors)});"
        + " if (!box) return {ok: false, error: 'composer_not_found'};"
        + " box.focus();"
        + " const value = " + json.dumps(text, ensure_ascii=False) + ";"
        + " if (box.tagName === 'INPUT' || box.tagName === 'TEXTAREA') {"
        + "   const proto = box.tagName === 'INPUT' ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;"
        + "   const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;"
        + "   if (setter) setter.call(box, value); else box.value = value;"
        + "   box.dispatchEvent(new Event('input', {bubbles: true}));"
        + " } else {"
        + "   box.textContent = '';"
        + "   box.dispatchEvent(new Event('input', {bubbles: true}));"
        + "   document.execCommand('insertText', false, value);"
        + "   const after = (box.innerText ?? box.textContent ?? '').replace(/\\u200b/g, '').trim();"
        + "   if (after !== value.trim()) {"
        + "     box.textContent = value;"
        + "     box.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: value}));"
        + "   }"
        + " }"
        + " const got = ((box.innerText ?? box.value ?? '') + '').replace(/\\u200b/g, '').trim();"
        + " return {ok: true, text: got};"
        + "})()"
    )


def _compose_in_page(
    manager: browser_manager.BrowserManager,
    spec: MessengerSpec,
    page: PageInfo,
    text: str,
) -> ToolResult | None:
    action = _action(spec, "prepare_message")
    try:
        result = manager.evaluate(page, _compose_js(spec, text), await_promise=False)
    except BrowserError as exc:
        return ToolResult.fail(action, f"نوشتن پیش‌نویس ناموفق بود: {exc.message}",
                               error_code=exc.code)
    if not isinstance(result, Mapping) or not result.get("ok"):
        return ToolResult.fail(
            action,
            "کادر نوشتن پیام در صفحه پیدا نشد.",
            error_code="composer_not_found",
        )
    got = _normalise(str(result.get("text") or ""))
    if got != _normalise(text):
        return ToolResult.fail(
            action,
            "متن نوشته‌شده در کادر پیام با متن درخواستی یکسان نیست؛ ارسال نشد.",
            error_code="compose_failed",
            data={"expected_length": len(text), "composed_length": len(got)},
        )
    return None


_GROUP_HINT = "گروه یا کانال"


def prepare_message(
    spec: MessengerSpec, contact: str, message: str, allow_group: bool = False
) -> ToolResult:
    action = _action(spec, "prepare_message")
    if not str(contact).strip():
        return ToolResult.fail(action, "نام مخاطب خالی است.", error_code="invalid_arguments")
    if not str(message).strip():
        return ToolResult.fail(action, "متن پیام خالی است.", error_code="invalid_arguments")

    manager, page, error = _require_session(spec, "prepare_message")
    if error is not None or manager is None or page is None:
        return error or ToolResult.fail(action, "نشست در دسترس نیست.", error_code="login_required")

    recipient, open_error = _open_conversation_in_page(manager, spec, page, str(contact))
    if open_error is not None:
        open_error.action = action
        return open_error
    if recipient.get("is_group_heuristic") and not allow_group:
        return ToolResult.fail(
            action,
            f"مقصد «{recipient['title']}» شبیه {_GROUP_HINT} است. ارسال به گروه/کانال "
            "فقط با درخواست صریح و allow_group=true انجام می‌شود.",
            error_code="group_not_allowed",
            data={"recipient": recipient},
        )

    compose_error = _compose_in_page(manager, spec, page, str(message))
    if compose_error is not None:
        compose_error.action = action
        return compose_error

    return ToolResult.ok(
        action,
        f"پیام برای «{recipient['title']}» نوشته شد اما ارسال نشد.",
        data={
            "recipient": recipient,
            "message": str(message),
            "composed": True,
            "sent": False,
            "platform": spec.key,
        },
        verified=True,
    )


def send_message_preview(contact: str, message: str = "", allow_group: bool = False) -> str:
    lines = [
        "Send message (external action):",
        f"Recipient: {contact}",
        "Message:",
        str(message),
    ]
    if allow_group:
        lines.append("allow_group: true (explicitly allowed)")
    return "\n".join(lines)


def _bubble_match_js(spec: MessengerSpec, text: str) -> str:
    return (
        "(() => {"
        + _PICK_ALL_FN
        + _NORMALISE_JS
        + f" const want = norm({json.dumps(text, ensure_ascii=False)});"
        + f" const nodes = all({_sel(spec.message_selectors)});"
        + " const count = nodes.filter(el => {"
        + "   const value = norm(el.innerText);"
        + "   if (!value) return false;"
        + "   if (value === want) return true;"
        + "   return value.split('\\n').map(norm).some(line => line === want);"
        + " }).length;"
        + " return count;"
        + "})()"
    )


def _send_js(spec: MessengerSpec) -> str:
    return (
        "(() => {"
        + _PICK_FN
        + f" const btn = pick({_sel(spec.send_selectors)});"
        + " if (btn) { btn.click(); return {ok: true, method: 'button'}; }"
        + f" const box = pick({_sel(spec.composer_selectors)});"
        + " if (!box) return {ok: false, error: 'composer_not_found'};"
        + " box.focus();"
        + " const event = new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter',"
        + "   keyCode: 13, which: 13, bubbles: true, cancelable: true});"
        + " box.dispatchEvent(event);"
        + " return {ok: true, method: 'enter'};"
        + "})()"
    )


def send_message(
    spec: MessengerSpec, contact: str, message: str, allow_group: bool = False
) -> ToolResult:
    action = _action(spec, "send_message")
    if not str(contact).strip():
        return ToolResult.fail(action, "نام مخاطب خالی است.", error_code="invalid_arguments")
    if not str(message).strip():
        return ToolResult.fail(action, "متن پیام خالی است.", error_code="invalid_arguments")

    manager, page, error = _require_session(spec, "send_message")
    if error is not None or manager is None or page is None:
        return error or ToolResult.fail(action, "نشست در دسترس نیست.", error_code="login_required")

    recipient, open_error = _open_conversation_in_page(manager, spec, page, str(contact))
    if open_error is not None:
        open_error.action = action
        return open_error
    if recipient.get("is_group_heuristic") and not allow_group:
        return ToolResult.fail(
            action,
            f"مقصد «{recipient['title']}» شبیه {_GROUP_HINT} است. ارسال به گروه/کانال "
            "فقط با درخواست صریح و allow_group=true انجام می‌شود.",
            error_code="group_not_allowed",
            data={"recipient": recipient},
        )

    try:
        # Record how many visible bubbles already contain this exact text, so an
        # old message can never be mistaken for the one just sent.
        before_raw = manager.evaluate(page, _bubble_match_js(spec, str(message)),
                                       await_promise=False)
        before = int(before_raw or 0) if isinstance(before_raw, (int, float, str)) else 0
    except BrowserError:
        before = 0

    compose_error = _compose_in_page(manager, spec, page, str(message))
    if compose_error is not None:
        compose_error.action = action
        return compose_error

    try:
        sent = manager.evaluate(page, _send_js(spec), await_promise=False)
        if not isinstance(sent, Mapping) or not sent.get("ok"):
            return ToolResult.fail(
                action,
                "دکمه یا کادر ارسال پیام پیدا نشد؛ پیامی ارسال نشد.",
                error_code="send_failed",
                data={"recipient": recipient},
            )
        method = str(sent.get("method") or "")

        verify_js = _bubble_match_js(spec, str(message))
        verified_count = 0
        deadline = time.monotonic() + manager.settings.messaging_wait_s
        interval_s = 0.05
        while time.monotonic() < deadline:
            current_raw = manager.evaluate(page, verify_js, await_promise=False)
            try:
                current = int(current_raw or 0)
            except (TypeError, ValueError):
                current = 0
            if current > before:
                verified_count = current
                break
            time.sleep(interval_s)
            interval_s = min(0.2, interval_s * 1.5)
    except BrowserError as exc:
        return ToolResult.fail(
            action,
            f"ارسال انجام شد اما تأیید آن ممکن نشد: {exc.message}",
            error_code="message_not_verified",
            data={"recipient": recipient, "message": str(message)},
        )

    if verified_count <= before:
        return ToolResult.fail(
            action,
            "پیام ارسال شد (یا در حال ارسال است) اما نمایش آن در گفتگو تأیید نشد؛ "
            "لطفاً خودتان گفتگو را بررسی کنید.",
            error_code="message_not_verified",
            data={
                "recipient": recipient,
                "message": str(message),
                "delivery_method": method,
                "matches_before": before,
                "matches_after": verified_count,
            },
        )

    return ToolResult.ok(
        action,
        f"پیام به «{recipient['title']}» ارسال و در گفتگو مشاهده شد.",
        data={
            "recipient": recipient,
            "message": str(message),
            "delivery_method": method,
            "matches_before": before,
            "matches_after": verified_count,
            "verified_in_conversation": True,
            "platform": spec.key,
        },
        verified=True,
    )
