# JARVIS (Eto AI) — Phase 2 Report

Date: 2026-12-24
Scope: advanced Windows application control, CDP-based browser automation, Google result selection, isolated Telegram Web and Eitaa Web adapters, centralized confirmation workflow, multi-step task support, automated tests and documentation.

**Evidence rule used in this report:**
- **Passed (real)** = executed against real Chrome/Ollama/Windows on this machine.
- **Passed (mocked)** = automated tests replaced Telegram, the LLM, the desktop, the browser or the messaging DOM. No real message was sent during automated tests.
- **Not tested live** = code exists and is unit/integration tested with fakes only; manual verification is needed.

The original 243-test suite still passes. Final result: **403 passed, 0 failed, 0 skipped**. `.env` was not read for values, modified or overwritten. `requirements.txt` did not need changes: the CDP WebSocket client uses only the Python standard library.

---

## 1. New Architecture

The existing pipeline is preserved and extended; no second automation system was created.

```
Telegram (python-telegram-bot)
  ├── /start /reset /screenshot /confirm /cancel /unknown   (jarvis/telegram_bot.py)
  ├── fast path (exact typing)                              (jarvis/fastpath.py)
  └── Agent multi-round loop                                (jarvis/agent.py)
        └── Executor: validate -> permission/confirmation -> execute(timeout)
                      -> retry (idempotent only) -> verify -> log
              (jarvis/core/executor.py, jarvis/core/confirmations.py)
              ├── Phase 1 tools (11)                 jarvis/tools/computer.py, specs.py
              ├── Windows app tools (10)             jarvis/tools/apps.py
              ├── Browser tools (18)                 jarvis/tools/browser/*
              └── Messaging tools (13)               jarvis/tools/messaging/*
                     ├── base.py (shared safe workflow)
                     ├── telegram_web.py (platform adapter)
                     └── eitaa_web.py    (platform adapter)

Browser layer (jarvis/tools/browser)
  manager.py  -> dedicated automation Chrome profile, debugger on 127.0.0.1 only
  cdp.py      -> stdlib HTTP + WebSocket CDP client (Runtime.evaluate, Page.navigate)
  navigation.py / tabs.py / search.py / page_reader.py -> structured ToolResults

Confirmation flow
  HIGH / requires_confirmation tool
    -> Executor stores a PendingAction in ConfirmationStore
    -> returns success:false, error_code:confirmation_required (handler NOT called)
    -> Bot sends the exact preview with /confirm ACTION_ID and /cancel ACTION_ID
    -> Only /confirm from the same authorized chat consumes the action (once)
    -> Executor re-validates the consumed ledger entry for tool + exact arguments
    -> Handler runs, verifies the real effect, reports success/failure
```

Key architectural choices:
- **Browser automation uses Chrome DevTools Protocol directly**, not simulated keystrokes. A dedicated automation profile (`browser_profiles/automation`, gitignored) is used; the user's normal Chrome profile is never launched with a debug port and is never replaced. The debugger binds to `127.0.0.1` only. No Playwright/Selenium dependency was needed.
- **Messaging adapters share one safe workflow** (`base.py`) but keep selectors/URLs isolated per platform (`telegram_web.py`, `eitaa_web.py`).
- **All sensitive actions pass one gate** in `Executor._check_permission`.
- **No arbitrary shell or file-system tools were added.**

---

## 2. New Modules and Responsibilities

| Module | Responsibility |
|---|---|
| `jarvis/core/confirmations.py` | `ConfirmationStore`, `PendingAction`: pending action creation, TTL expiry, chat binding, single-use consumption, argument digest, cancellation, confirmed ledger and one-time `authorize()`. |
| `jarvis/tools/apps.py` | Windows app management: list/find/switch/minimize/maximize/restore, graceful `WM_CLOSE` close of app or specific window, multi-close, protected-process guard, exact-name `force_kill_app`, force-kill preview. |
| `jarvis/tools/browser/cdp.py` | Stdlib CDP transport: localhost HTTP JSON endpoints, RFC 6455 WebSocket client, `CDPSession` request/response, typed browser errors. |
| `jarvis/tools/browser/manager.py` | `BrowserManager`: attach/launch automation Chrome profile, page listing, new/close/activate tab, CDP evaluate/navigate/wait, page info, search tab tracking, locking. |
| `jarvis/tools/browser/navigation.py` | URL validation (http/https only, no credentials/control chars), `browser_open_url`, `browser_open_multiple_urls`. |
| `jarvis/tools/browser/search.py` | Google search, CAPTCHA/block detection, organic result extraction JS (ads and Google links filtered, redirects unwrapped), opening Nth results or multiple results in new tabs, title match selection. |
| `jarvis/tools/browser/tabs.py` | Tab listing/active/new/duplicate/close/switch with ambiguity handling and verification. |
| `jarvis/tools/browser/page_reader.py` | Page title, current URL, visible text, wait for navigation. |
| `jarvis/tools/messaging/base.py` | Shared browser-driven workflow: session detection, login-state reporting, contact search/resolution, conversation open, recent message reading, draft compose, verified send, group refusal, preview builder. |
| `jarvis/tools/messaging/telegram_web.py` | Telegram Web `MessengerSpec` (URL, origin, selectors) and tool wrappers. |
| `jarvis/tools/messaging/eitaa_web.py` | Eitaa Web `MessengerSpec` and tool wrappers; documents unsupported-interface behaviour. |

Modified existing modules:
- `jarvis/core/executor.py`: `ToolSpec.confirmation_preview`; centralized risk/confirmation policy; creates pending actions instead of blanket refusal.
- `jarvis/agent.py`: updated system prompt for Phase 2; stops at `confirmation_required`; deterministic confirmation prompt rendering; no LLM approval accepted.
- `jarvis/telegram_bot.py`: `/confirm` and `/cancel` commands; shared confirmation store; updated start text.
- `jarvis/config/settings.py`: confirmation TTL, browser port/profile/timeouts, messaging wait; default `ollama_num_ctx` raised from 4096 to 8192 so 52 tool schemas fit; `safe_summary()` additions.
- `jarvis/core/windows.py`: `window_from_hwnd`, `close_window` (WM_CLOSE + wait), `minimize_window`, `maximize_window`, `restore_window`.
- `jarvis/tools/specs.py`: 41 new `ToolSpec` entries (52 total); previews for all confirmation-gated tools.
- `jarvis/main.py`: one shared `ConfirmationStore` for executor and bot.
- `.gitignore`: added `browser_profiles/`.
- `tests/conftest.py`: shared `FakeBrowserManager` fixture and shorter test waits.

---

## 3. New Registered Tools (52 total: 11 Phase 1 + 41 Phase 2)

**Windows application management (10)**
`list_applications`, `find_application`, `switch_to_app`, `minimize_app`, `maximize_app`, `restore_app`, `close_app`, `close_app_window`, `close_multiple_apps`, `force_kill_app`.

**Browser — navigation (6)**
`browser_open_url`, `browser_search_google`, `browser_open_search_result`, `browser_open_search_results`, `browser_open_search_result_by_title`, `browser_open_multiple_urls`.

**Browser — tabs (7)**
`browser_list_tabs`, `browser_get_active_tab`, `browser_new_tab`, `browser_close_current_tab`, `browser_close_tab`, `browser_switch_tab`, `browser_duplicate_tab`.

**Browser — page information (4)**
`browser_get_page_title`, `browser_get_current_url`, `browser_get_page_text`, `browser_wait_for_navigation`.

**Telegram Web (7)**
`telegram_web_open`, `telegram_web_status`, `telegram_web_search_contact`, `telegram_web_open_conversation`, `telegram_web_read_recent`, `telegram_web_prepare_message`, `telegram_web_send_message`.

**Eitaa Web (7)**
`eitaa_web_open`, `eitaa_web_status`, `eitaa_web_search_contact`, `eitaa_web_open_conversation`, `eitaa_web_read_recent`, `eitaa_web_prepare_message`, `eitaa_web_send_message`.

All Phase 1 tools remain registered and unchanged in name.

---

## 4. Features Successfully Implemented

- **Windows application management**: list running windowed applications, find an app, switch/focus, minimize, maximize, restore, graceful close of one app, one specific window (by hwnd/app/title or foreground), and several apps. Graceful close uses `WM_CLOSE`, waits, and verifies; failure is reported and never silently force-killed. Ambiguous multi-window targets return `ambiguous_target` with the window list. Protected/system-critical processes and JARVIS itself are refused. `force_kill_app` is separate, HIGH risk and confirmation-gated; matching is exact executable name, never partial substring.
- **CDP browser automation**: attach to or launch a dedicated automation Chrome profile; list/get/create/close/switch/duplicate tabs; open URLs; navigate and wait; read title, URL and page text; verify navigation and tab activation.
- **Google search**: search, wait for results, detect CAPTCHA/consent/block pages and stop with `captcha_required`, extract ordered organic results while filtering ads and Google-internal links, unwrap Google redirect URLs, open the Nth result / multiple results / result by title in new tabs, verify the actual final URL and title, report accurately when fewer results exist.
- **Browser safety**: only `http`/`https` with host and no embedded credentials; `javascript:`, `file:`, `data:`, `ftp:`, `chrome:`, relative and control-character URLs rejected; no automatic downloads or file execution; no CAPTCHA/auth bypass.
- **Telegram Web adapter**: open, detect open/session state, search contacts, strict contact resolution, open conversations, read recent visible messages, compose draft without sending, send only after confirmation, verify the sent message appears in the conversation, report login-required/unsupported-interface honestly.
- **Eitaa Web adapter**: same API and safety rules in a separate adapter; returns `unsupported_interface` when login state or main UI is not recognized instead of clicking blindly. No private API or authentication bypass.
- **Centralized confirmation/risk system**: LOW/MEDIUM/HIGH levels; all HIGH and destructive actions create pending actions; `/confirm` and `/cancel` bound to the authorized chat; single-use; TTL; argument-digest binding; invalidation on new request for the same tool; duplicate-send prevention; LLM prose cannot authorize anything.
- **Multi-step execution**: existing agent loop now supports browser/app/messaging combinations; stops at a pending confirmation or real failure; each tool result is fed back as JSON; no action is assumed successful.
- **Structured errors and logging**: new error codes such as `confirmation_required`, `confirmation_expired`, `already_used`, `unauthorized_confirmation`, `ambiguous_target`, `protected_process`, `close_failed`, `browser_unavailable`, `captcha_required`, `invalid_url`, `result_not_found`, `login_required`, `ambiguous_contact`, `compose_failed`, `message_not_verified`, `group_not_allowed`, `unsupported_interface`.

---

## 5. Features Tested with Mocks

All 403 automated tests use mocks/stubs for Telegram, Ollama, the desktop, the browser and the messaging DOM. Covered:

- **Windows apps (27 tests)**: list/find/switch/minimize/maximize/restore; multi-window ambiguity and foreground preference; graceful close success/failure/ambiguous/protected/self; close specific window by hwnd/title/foreground; multi-close partial failure; force-kill success, protected refusal, surviving process, preview; core `close_window`/minimize/maximize/restore verification with fake user32.
- **Confirmations (24 tests)**: single-use, expiry, chat binding, cancel, changed arguments mismatch, old action invalidated by new request, ledger matching, one-time executor authorization/replay refusal, HIGH/MEDIUM policy, no-store/no-chat denial, agent pending rendering, bot `/confirm`/`/cancel` success, duplicate, unauthorized chat, foreign chat, expired, usage.
- **Browser (58 tests + 5 Node JS tests)**: URL acceptance/rejection, open URL/new tab/verification, navigation failure, browser disconnection, multiple URLs partial failure, search ordering/filtering/no results/CAPTCHA stop, Nth result, missing result opens nothing, multiple results, title match, result URL sanitization, tab list/active/new/close current/close specific/ambiguous/switch/duplicate, page title/url/text truncation/wait success/timeout. The 5 Node tests execute the real extraction script with a tiny fake DOM to verify ordering, ad filtering, Google redirect unwrapping, deduplication and non-http filtering.
- **Messaging (36 tests)**: Telegram Web and Eitaa Web session detection, login-required stop, unsupported interface, no credential entry, exact username/display-name/phone matching, single partial match, ambiguous contacts never selected, not found, conversation open/ambiguity, recent messages, draft compose without send, compose mismatch, group refusal, send happy path with verification, unverified delivery, missing send control, Eitaa supported/unsupported paths, contact resolver rules, executor confirmation gate before handler runs, LLM-supplied approval text ignored, stale confirmation after message change.
- **Phase 2 integration (10 tests)**: all 52 tools registered with Phase 1 intact; every HIGH-risk tool has a preview; Bot→Agent→Browser search + open results; CAPTCHA reported with no invented results; multi-step search → open 3 → list tabs → close one tab (nothing closes before `/confirm`); Bot→Agent→Windows graceful close with confirmation; Windows state tool without confirmation; Bot→Agent→Telegram Web search → pending send → confirm → verified send; confirmation replay refused; Bot→Agent→Eitaa Web draft never sends.

Test statistics are in section 11.

---

## 6. Features Tested in a Real Environment

Phase 2 real checks performed in this pass:
- **Real headless Chrome CDP check** (temporary disposable profile in `%TEMP%`, temporary port 9333, headless mode, script removed afterwards; user's normal profile and desktop untouched):
  - Chrome executable resolved by `discovery.resolve_application("chrome")` → `C:\Program Files\Google\Chrome\Application\chrome.exe`.
  - Browser debugger reachable over `127.0.0.1` (`cdp_running True`).
  - New tab created, `Runtime.evaluate` set and read DOM (`evaluate_title JARVIS CDP Check | text 'hello cdp'`).
  - Real navigation to `https://example.com/` succeeded and was read back (`navigated_url https://example.com/ | title Example Domain`).
  - Tab close via `/json/close/<id>` succeeded and was verified (`page_count 2 → 1`).
  - This real check found and led to a fix for a real bug: Chrome's `/json/close` and `/json/activate` endpoints return plain text, not JSON (`http_json(..., expect_json=False)`).
- **Real Windows/desktop checks from Phase 1** still apply (Ollama health/chat, mouse position, process list, screenshot). No real desktop input was sent to the user's desktop in Phase 2.

Not exercised live in Phase 2:
- Visible automation Chrome window launch via `BrowserManager.ensure_running()` (only headless manual check was done).
- Live Google search page extraction and CAPTCHA path (network/Google layout dependent).
- Live Telegram Web or Eitaa Web login/session, contact search, compose, send.
- Live Windows close/minimize/maximize/force-kill on real applications.
- Live Telegram bot commands (`/confirm`, `/cancel`) through the Telegram network.
- No real message was sent to any person.

---

## 7. Features That Require Manual Verification

Safe manual checklist (use only your own test account / "Saved Messages" first; never send to another person until you have verified the profile and selectors):

1. **Automation browser profile**
   - Run JARVIS, send: `Open https://example.com in the browser`.
   - Expected: a dedicated Chrome window opens using `browser_profiles/automation`; reply says the page opened; `browser_list_tabs` shows the tab; your normal Chrome profile is unaffected.
   - Confirm the debugger listens only on `127.0.0.1:9222` (no LAN binding).
2. **Google search + results**
   - Send: `Search Google for FastAPI tutorials` then `Open the second result`.
   - Expected: ordered organic results returned; second result opens in a new tab; reply contains the real title and URL. If Google shows consent/CAPTCHA, JARVIS stops with `captcha_required`; solve it manually and retry.
   - Send: `Open the first three results for AI Agent architecture in separate tabs` and check `browser_list_tabs`.
3. **Tabs**
   - Send: `List browser tabs`, `Switch to tab 2`, `Close the current tab`.
   - Closing asks for `/confirm ACTION_ID`; verify nothing closes before confirmation.
4. **Windows apps**
   - Open Notepad manually, then send `Show me all running applications`, `Minimize Notepad`, `Maximize Notepad`, `Restore Notepad`, `Switch to Notepad`.
   - Send `Close Notepad` → expect confirmation prompt → `/confirm ACTION_ID` → Notepad closes and reply is verified.
   - Open two Chrome windows and send `Close Chrome`; JARVIS must ask which window / use the focused one, not guess silently.
   - Only if you accept losing unsaved work, test `force_kill_app` with a disposable app and verify the explicit preview lists PIDs.
5. **Telegram Web** (test with your own "Saved Messages" first)
   - Send `Open Telegram`. If login is needed, log in yourself in the automation browser window. Never give JARVIS your password or code.
   - Send `Find a contact named Saved Messages` / search your own username. Verify the selected contact and candidates look correct.
   - Send `Write this message to Saved Messages but do not send it` → draft appears in composer, nothing sent.
   - Send `Send Saved Messages a message saying test 123`.
   - Expected: confirmation shows `Recipient: ...` and the exact message; after `/confirm ACTION_ID` the message appears in Saved Messages and reply says verified. Test `/cancel` on another draft and confirm no message is sent.
   - Test two contacts with similar names: JARVIS must return `ambiguous_contact` and list candidates.
   - Verify the selectors in `jarvis/tools/messaging/telegram_web.py` against the current Telegram Web layout; update them if Telegram changed its DOM. If the interface is not recognized, tools return `unsupported_interface` (not a crash).
6. **Eitaa Web** (test with Saved Messages first)
   - Send `Open Eitaa Web`, log in manually if needed.
   - Run contact search, draft, and confirmation-send flows as above.
   - If Eitaa's current web client does not match the selector set, the tools must return `unsupported_interface`; record which operations work and adjust `jarvis/tools/messaging/eitaa_web.py` selectors. Do not add private API calls.
7. **Risk/confirmation checks**
   - Confirm `/confirm` from a different chat is rejected; a second `/confirm` of the same ID is rejected; an expired action (after `JARVIS_CONFIRMATION_TTL`) is rejected.
   - Check `logs/jarvis.jsonl` for `confirmation_created`, `confirmation_accepted`, `confirmation_rejected`, `tool_denied`, `activate_failed`, and `verification` events.
8. **Ollama context**
   - With 52 tools the default context was raised to 8192. If your `.env` sets `JARVIS_OLLAMA_NUM_CTX=4096`, raise it (e.g. 8192) or the model may truncate tool schemas/history.

---

## 8. Security and Confirmation Design

### Risk levels

| Risk | Tools | Behaviour |
|---|---|---|
| **LOW** | Read-only/listing tools, browser open/read/search, tab list/switch/duplicate, messaging open/status/search/read/draft, Phase 1 tools | Execute normally through validation and logging. |
| **MEDIUM** | `switch_to_app`, `minimize_app`, `maximize_app`, `restore_app`, `browser_switch_tab` | Allowed through the centralized executor policy; logged with `risk: medium`. |
| **MEDIUM + confirmation** | `close_app`, `close_app_window`, `close_multiple_apps`, `browser_close_current_tab`, `browser_close_tab` (closing may lose data/interrupt work) | Create a pending action; require `/confirm ACTION_ID`. |
| **HIGH + confirmation** | `force_kill_app`, `telegram_web_send_message`, `eitaa_web_send_message` | Always gated; handler never runs without a consumed, matching confirmation. |

### Confirmation guarantees (`jarvis/core/confirmations.py` + `executor.py`)
- Unique action id (10 hex chars), bound to the authorized Telegram `chat_id`.
- Configurable TTL (`JARVIS_CONFIRMATION_TTL`, default 120 s).
- Single use: consumed and marked used atomically; replay refused (store + one-time executor ledger `authorize()`).
- Arguments are stored server-side and hashed (`tool + exact args`); executor refuses if the confirmation does not match the exact tool and arguments. Changed recipient/message cannot reuse an old confirmation.
- A new pending request for the same chat and tool cancels the older pending one (stale prompts cannot send/close old content).
- `/cancel ACTION_ID` cancels; cancelled/expired/foreign-chat/used ids are rejected with clear messages.
- Only the explicit `/confirm` command handler calls the executor with the consumed action id. LLM text such as "the user approved" is just arguments/data and cannot authorize.
- Sending previews show the exact recipient and exact message; `/confirm` and `/cancel` commands are displayed to the user.
- The bot confirmation interface is the existing Telegram bot (`/confirm`, `/cancel`), registered with the same authorization re-check as every other handler.

### Messaging-specific safety
- Contact matching: exact username, exact display name, or phone (local/international last-10-digit tolerance), else exactly one unambiguous partial match. Multiple matches (including two people with the same display name) return `ambiguous_contact` with candidates; nothing is selected arbitrarily.
- Group/channel heuristic: chat text containing member/subscriber counts refuses sending unless `allow_group=True` is explicitly passed. This is a heuristic (DOM text dependent); manual review of the confirmation preview is still required.
- Draft vs send are separate tools; `prepare_message` only writes the composer.
- Send verifies a new matching message bubble appears (count after > count before) and reports `message_not_verified` if it cannot confirm.
- No password, login code or token is requested, stored, typed or logged. Login is manual by the user in the automation browser.
- Eitaa and Telegram adapters are separate modules; shared logic is platform-neutral.

### Browser safety
- Dedicated automation Chrome profile (`browser_profiles/automation`), never the user's normal profile.
- Debug port bound to `127.0.0.1`; CDP WebSocket client refuses non-local hosts; HTTP client ignores system proxy.
- URL validation blocks non-http(s) schemes, embedded credentials, control characters and missing hosts; multiple-URL tools validate all before opening any.
- CAPTCHA/consent/block pages stop Google operations and ask for manual intervention; no bypass attempted.
- No downloads or file execution; web pages are read-only except Google searches/navigation and explicitly requested messaging actions.
- Browser operations serialized through `BrowserManager` lock; executor serializes all tools.
- No hardcoded browser path: Chrome is resolved through existing `discovery.resolve_application("chrome")`.

### Windows safety
- `WM_CLOSE` only for graceful close; wait + verify; no force fallback.
- Protected processes (`explorer.exe`, `lsass.exe`, `csrss.exe`, `winlogon.exe`, `services.exe`, `svchost.exe`, `smss.exe`, `wininit.exe`, `dwm.exe`, etc.) and JARVIS's own process are refused.
- Force kill requires exact executable matching and explicit confirmation; preview lists PIDs and warns about unsaved work.
- Multi-window ambiguity returns the window list; focused window is used when it belongs to the app.

### Other notes
- No shell execution or unrestricted file-system tools were added.
- `.env` untouched; bot token remains redacted in logs; typed-text logging behaviour from Phase 1 is unchanged (`JARVIS_LOG_TYPED_TEXT` default true; recommend `0` for privacy).
- Default `JARVIS_OLLAMA_NUM_CTX` changed 4096 → 8192 to fit the larger tool list; env override still wins.

---

## 9. Known Limitations

- **Telegram Web and Eitaa Web selectors are not live-verified.** DOMs change; tools detect missing expected elements and return `unsupported_interface` rather than clicking blindly. Selector lists may need updates after manual testing.
- **Eitaa Web interface is not officially documented for automation.** Supported operations depend on the current web client matching the selector set; otherwise the limitation is reported. No private API or auth bypass is used.
- **Group/channel detection is heuristic** (member/subscriber text). Confirmation previews remain the final human check.
- **Message verification covers visible DOM bubbles only.** Virtualized/offscreen lists or non-text content could lead to `message_not_verified` even if the message was sent; JARVIS reports the uncertainty instead of claiming success.
- **Google search extraction depends on Google's current results DOM.** It filters ads (`#tads`, `[data-text-ad]`, `adurl`) and unwraps `/url?q=` redirects, but a major SEO/DOM change could yield `no_results` or require selector updates. CAPTCHA/consent/block pages are not bypassed.
- **Browser automation launches its own visible Chrome automation profile**, not the user's existing logged-in Chrome profile. The user may need to log in to websites manually once inside that profile. The normal profile is never attached automatically.
- **`browser_duplicate_tab`** opens the source URL in a new tab (it does not clone history/form state).
- **CDP session model**: a local WebSocket connection is opened per operation; acceptable on localhost, but not optimized for high-frequency polling.
- **Real desktop/GUI actions** (window minimize/maximize/close on live apps, visible browser launch, live Telegram/Eitaa messaging) were not executed in automated tests or this pass to avoid disturbing the desktop and to avoid sending messages. See section 7 checklist.
- **Phase 1 typing verification** remains `verified: false` (no UI Automation read-back).
- **No persistent memory/voice** (unchanged from Phase 1 audit).
- **Large tool catalog**: 52 tool schemas (~25k chars) need a larger context; keep `ollama_num_ctx` at ≥8192 for tool-heavy requests.

---

## 10. Modified and Added Files

### Added
- `jarvis/core/confirmations.py`
- `jarvis/tools/apps.py`
- `jarvis/tools/browser/__init__.py`
- `jarvis/tools/browser/cdp.py`
- `jarvis/tools/browser/manager.py`
- `jarvis/tools/browser/navigation.py`
- `jarvis/tools/browser/search.py`
- `jarvis/tools/browser/tabs.py`
- `jarvis/tools/browser/page_reader.py`
- `jarvis/tools/messaging/__init__.py`
- `jarvis/tools/messaging/base.py`
- `jarvis/tools/messaging/telegram_web.py`
- `jarvis/tools/messaging/eitaa_web.py`
- `tests/test_confirmations.py`
- `tests/test_apps.py`
- `tests/test_browser.py`
- `tests/test_browser_search_js.py`
- `tests/test_messaging.py`
- `tests/test_integration_phase2.py`
- `JARVIS_PHASE2_REPORT.md`

### Modified
- `jarvis/core/executor.py`
- `jarvis/core/windows.py`
- `jarvis/agent.py`
- `jarvis/telegram_bot.py`
- `jarvis/config/settings.py`
- `jarvis/tools/specs.py`
- `jarvis/main.py`
- `tests/conftest.py`
- `.gitignore` (`browser_profiles/`)
- `JARVIS_PROJECT_AUDIT.md` (Phase 2 update appended; historical findings preserved)

### Unchanged
- `.env` (not modified; not displayed)
- `requirements.txt` (no new dependency)
- All Phase 1 test files (still passing)

---

## 11. Test Statistics

Command: `venv/Scripts/python.exe -m pytest tests -q`
Result: **403 passed, 0 failed, 0 skipped** (~17.7 s), Python 3.14.6.

| Test file | Tests | Kind |
|---|---:|---|
| `tests/test_agent.py` | 11 | Phase 1 (mocked) |
| `tests/test_apps.py` | 27 | Phase 2 Windows apps (mocked) |
| `tests/test_browser.py` | 58 | Phase 2 browser (mocked CDP/manager) |
| `tests/test_browser_search_js.py` | 5 | Phase 2 real JS extraction in Node (fake DOM, needs Node; present here v24.18.1) |
| `tests/test_confirmations.py` | 24 | Phase 2 confirmations/policy/bot (mocked) |
| `tests/test_discovery.py` | 9 | Phase 1 (mocked) |
| `tests/test_executor.py` | 15 | Phase 1 (mocked) |
| `tests/test_integration_phase2.py` | 10 | Phase 2 integration (Telegram/LLM/desktop/browser mocked) |
| `tests/test_messaging.py` | 36 | Phase 2 Telegram/Eitaa adapters (mocked DOM) |
| `tests/test_ollama_transport.py` | 8 | Phase 1 (mocked) |
| `tests/test_result.py` | 10 | Phase 1 (mocked) |
| `tests/test_settings_logging.py` | 14 | Phase 1 (mocked) |
| `tests/test_telegram_bot.py` | 13 | Phase 1 (mocked) |
| `tests/test_text_preservation.py` | 106 | Phase 1 (mocked) |
| `tests/test_validate.py` | 42 | Phase 1 (mocked) |
| `tests/test_windows.py` | 15 | Phase 1 (mocked) |
| **Total** | **403** | **243 existing + 160 new** |

No live Telegram messages, real desktop clicks/keystrokes, or live messaging sends were performed by the automated tests. The only real Phase 2 execution was the isolated headless Chrome CDP check described in section 6.

---

## 12. Example Natural-Language Commands

**Applications**
- `Open WebStorm.` / `Open Notepad.`
- `Show me all running applications.`
- `Switch to Notepad.`
- `Minimize Telegram.` / `Maximize Chrome.` / `Restore Chrome.`
- `Close Notepad.` → JARVIS shows a confirmation preview; reply `/confirm ACTION_ID`.
- `Close Discord and Telegram.` → confirmation lists both apps.
- `Close the current application window.`
- `Force close Notepad.` → HIGH-risk confirmation with PIDs.

**Browser**
- `Open https://fastapi.tiangolo.com in a new tab.`
- `Search Google for FastAPI tutorials.`
- `Open the first result.` / `Open the second result.` / `Open the fifth result.`
- `Open the first three results for FastAPI in separate tabs.`
- `Open the official website` after a search.
- `List browser tabs.` / `Switch to the second tab.`
- `Duplicate the current tab.`
- `Close the current tab.` → confirmation.
- `Close the tab titled GitHub.` → confirmation.
- `Read the page text.` / `What is the current page title?`

**Telegram Web**
- `Open Telegram.`
- `Find a contact named Ali.`
- `Open my conversation with Ali.`
- `Show the last 10 visible messages from Ali.`
- `Write this message to Ali but do not send it: I will arrive in 20 minutes.`
- `Send Ali a message saying I will arrive in 20 minutes.`
  → JARVIS shows `Recipient: Ali` and the exact message, then waits for `/confirm ACTION_ID` or `/cancel ACTION_ID`.
- `Send my Saved Messages a test message.`

**Eitaa Web**
- `Open Eitaa Web.`
- `Search Eitaa contacts for Ali.`
- `Open my Eitaa conversation with Ali.`
- `Read recent Eitaa messages from Ali.`
- `Write this Eitaa message to Ali but do not send it: ...`
- `Send Ali on Eitaa: I will call you tonight.` → confirmation flow.

**Multi-step**
- `Open Chrome, search Google for FastAPI, and open the first three results in separate tabs.`
- `Open WebStorm, then search Google for Python documentation.`
- `Open the first three results for AI Agent architecture, then close the second tab.`
- `Open Telegram, find Ali, and send him a message saying I will call him tonight.`
- `Minimize Chrome, then list the browser tabs.`

**Confirmations**
- `/confirm ACTION_ID` — execute the pending action once.
- `/cancel ACTION_ID` — cancel it.
- `/reset` — clear this chat's conversation memory.
- `/screenshot` — take and send a screenshot.
