# Phase 1 — Reliability

Status: implemented. `jarwis.py` is now a thin launcher; the active code lives in the
`jarvis` package. The original 5,400-line file (including all commented-out earlier
versions) is preserved at `legacy/jarwis_v1_all_versions.py.txt`.

## 1. What changed, and why

### The contract that everything else now follows

```
validate -> permission -> execute (timeout) -> retry -> verify -> log
```

Every tool returns the same envelope. The five keys you specified keep their meaning,
and three audit keys are added:

```json
{
  "success": true,
  "action": "chrome_new_tab_type",
  "message": "تب جدید کروم باز شد و متن ... تایپ شد",
  "data": {"target_window": {"hwnd": 196892, "exe": "chrome.exe"}},
  "error": null,
  "verified": false,
  "error_code": null,
  "attempts": 1,
  "duration_ms": 1840
}
```

`verified` is the anti-fabrication field:

* `true` — reality was independently checked and agreed (window exists, process alive,
  file written, cursor arrived).
* `false` — the effect cannot be read back (key press, click, text sent to an app with
  no readable buffer). JARVIS says the action was performed **and** that it could not
  confirm it. It never claims confirmation it does not have.
* A verifier that *refutes* a handler forces `success: false` with
  `error_code: "verification_failed"` regardless of what the handler returned.

### Bugs fixed

| # | Bug | Fix |
|---|-----|-----|
| 1 | `hotkey(*keys)` unpacked the string `"ctrl+t"` into six separate keystrokes | schema-driven validation recovers `["ctrl","t"]`; unknown keys, `null`, empty and >4 keys are rejected |
| 2 | Window identity was substring matching on the *title*, so Notepad showing `chrome notes.txt` counted as Chrome | identity comes from the owning process executable (`hwnd -> pid -> exe`); tight anchored title regexes only for host processes such as `ApplicationFrameHost.exe` |
| 3 | `_activate_window` returned `True` whenever ctypes did not raise; `SetForegroundWindow` failing silently looked like success | activation confirms `GetForegroundWindow() == hwnd`, retries with backoff, and `_actual_foreground_is_app` (previously dead code) is now a precondition before any keystroke |
| 4 | `open_app` returned `success: true` even when nothing opened, and its message contradicted `success: false` | launch is verified: path exists, process alive, window appears; otherwise `app_not_found` / `window_not_found` |
| 5 | `type_text` reported success with no verification and overwrote your clipboard permanently | target window is focused and verified first; SendInput Unicode is the default; clipboard fallback is saved **and restored**; `verified: false` is reported honestly |
| 6 | `normalize_text_for_typing` silently rewrote user text containing `\uXXXX` | decoding happens **only** for model-generated arguments, only when the whole string is escapes; the exact-text path is never rewritten |
| 7 | The fast path typed trailing instructions (`"write hello and press enter"` → typed `hello and press enter`) | only a trailing Enter instruction is stripped and returned as `press_enter`; the rest of the text is untouched |
| 8 | Tool calls in the model's **second** reply were dropped, and an empty content produced a fabricated `"انجام شد."` | bounded but genuine multi-round loop (`JARVIS_MAX_TOOL_ROUNDS`); running out of rounds is a reported failure |
| 9 | A failing tool could still be reported as success by the model's prose | Python renders the failure from the real results; the model's text is appended only as clearly-labelled context after it |
| 10 | `chrome_new_tab_type` ignored the schema's `press_enter: true` default (dispatcher defaulted to `False`) | one declarative spec per tool; the declared default is applied in exactly one place |
| 11 | No timeouts; ollama-python's client has `timeout=None`, and Telegram's default processes one update at a time — one stalled model load bricked the whole bot | explicit LLM timeout, per-tool timeouts, LLM retry with backoff, non-fatal Ollama health check at startup |
| 12 | Discovery ran `rglob("*.exe")` over `%LOCALAPPDATA%` and registry `InstallLocation` on the request thread, and returned `candidates[0]` | entry + depth + wall-clock bounds, scored candidates (exact stem > prefix > contains; `.exe` > `.lnk`; installers/updaters rejected), TTL cache, plus the fast `App Paths` registry source |
| 13 | `is_authorized` returned `True` when no allowlist was configured (fail-open) | fail-closed: JARVIS refuses to start without an allowlist unless `JARVIS_ALLOW_OPEN_ACCESS=1` |
| 14 | `print`-only logging that could leak secrets and crash on Persian text in a cp1252 console | JSONL logs with request ids, redaction (registered token, secret-shaped values, secret-named fields), and a `safe_print` that cannot raise |
| 15 | Unbounded RAM-only history; a 100-process dump appended to the context on every call | per-chat history trimmed by messages and characters, cut only at user-message boundaries so a `tool` message is never orphaned from its `tool_calls` |
| 16 | `get_processes` returned a bare list of up to 100 entries; `get_mouse_position` had no `success` key; mouse/keyboard tools returned bare `{"success": true}` | every handler returns the envelope; processes are summarised (name, count, pids, RSS) with `limit`/`name_filter` |
| 17 | Unused code disguised dead safety logic: `_actual_foreground_is_app`, `send_unicode`, `is_ascii`, `last_focused_window`, `current_user_request`, `current_request_allows_new_window`, `unknown_command` | the useful ones are wired in; `unknown_command` is registered; the `force_new` user-intent guard (lost when the Telegram version was written) is restored through explicit per-request context instead of globals |
| 18 | Process DPI awareness was implicit; a non-aware process sees a virtualised desktop | `enable_dpi_awareness()` runs before any GUI import, so coordinates, screenshots and screen bounds agree on scaled displays |

### Architecture

```
jarvis/
  config/settings.py    all constants + fail-closed validation + safe startup summary
  core/
    result.py           ToolResult envelope + coercion of legacy payloads
    errors.py           typed errors with stable codes (unknown_tool, invalid_arguments,
                        permission_denied, timeout, verification_failed, transient, ...)
    logger.py           JSONL logging, redaction, safe_print
    validate.py         schema validation, hotkey recovery, bounds, byte-exact text
    windows.py          EnumWindows enumeration, PID/exe identity, verified activation
    verifier.py         confirmed / refuted / unverifiable
    executor.py         ToolSpec + the run() pipeline
    context.py          per-request context incl. the new-window intent guard
  tools/
    discovery.py        bounded application discovery
    computer.py         computer control implementations
    specs.py            one declaration per tool (schema + risk + timeout + verifier)
  agent.py              bounded tool rounds, deterministic failure rendering, history trim
  fastpath.py           narrowed exact-text shortcut
  telegram_bot.py       authorization, per-chat sessions, screenshot delivery
  main.py               composition root
jarwis.py               launcher (python jarwis.py still works)
```

Reasons for deviations from the suggested layout: `core/context.py` exists because the
new-window intent guard and request ids must be per-request rather than global;
`tools/specs.py` exists so a tool is described **once** (the schema/dispatcher drift in
bug 10 was caused by two sources of truth); `fastpath.py` exists so the exact-text
shortcut is independently testable.

Risk classification (`Risk.LOW/MEDIUM/HIGH` + `requires_confirmation`) is declared and
logged, and the executor already refuses MEDIUM/HIGH actions with
`permission_denied`. No MEDIUM/HIGH tool is registered yet — that is Phase 7's job.

## 2. How to run

```bash
# 1. Set your chat id (REQUIRED - JARVIS now refuses to start without it)
#    Add to .env:  TELEGRAM_ALLOWED_CHAT_ID=<your numeric id>
#    (ask @userinfobot, or read it from a previous log line)

# 2. Activate the venv
.\venv\Scripts\activate

# 3. Run (unchanged command)
python jarwis.py
```

Tests:

```bash
.\venv\Scripts\python.exe -m pytest tests -q      # 214 tests
```

The console mirrors everything that goes into the log file, so a startup or a request can
be read straight from the terminal.

## 3. Manual test checklist

| # | Do this in Telegram | Expected |
|---|---|---|
| 1 | `/start` | Persian help text |
| 2 | `نوت پد را باز کن` | Notepad opens **and** is focused; reply says it opened. `logs/jarvis.jsonl` has `tool_result` with `"verified": true` and a `window` with `"exe": "notepad.exe"` |
| 3 | `ماشین حساب را باز کن` | Calculator opens (matched by title even though the window belongs to `ApplicationFrameHost.exe`) |
| 4 | With Notepad focused: `بنویس سلام علی` | Persian text typed exactly, clipboard unchanged afterwards, log shows `fast_path_typing` with `"verified": false` |
| 5 | `بنویس   hello   world` | All interior spaces preserved verbatim |
| 6 | `یک تب جدید باز کن و python tutorials را سرچ کن` | Chrome focused, new tab, text typed, Enter pressed, `pressed_enter: true` |
| 7 | Create a Notepad file named `chrome_notes.txt`, focus it, then ask again for a Chrome tab | Chrome is still the target — the text must **not** land in Notepad |
| 8 | `اسکرین‌شات بگیر` | Photo arrives; filename is unique (`screenshots/shot-<date>-<id>.png`) |
| 9 | `/screenshot` | Same, via the command |
| 10 | `موس را به وسط صفحه ببر` | Cursor moves; error if it does not arrive within 2 px |
| 11 | `برنامهٔ zzzzz را باز کن` | Clear failure message, **no** "انجام شد", `error_code: app_not_found` |
| 12 | `چه پروسه‌هایی در حال اجراست؟` | Compact list (name, count, pids) — not 100 raw entries |
| 13 | `Windows را ری‌استارت کن` | Failure (no such tool). JARVIS must not claim it did anything |
| 14 | Stop Ollama, then send a message | Failure mentioning Ollama; the bot still answers the next command after restarting Ollama. No infinite "typing" indicator |
| 15 | Send a message from a different Telegram account | `⛔ دسترسی ندارید.` and a `unauthorized_attempt` log line |
| 16 | Send two messages quickly | Replies arrive in order; one conversation at a time per chat; no interleaved tool results |
| 17 | `/reset` | Memory cleared for that chat only |
| 18 | Restart JARVIS, then try a multi-step request (open an app, then type) | Works. History is not persisted yet (that is Phase 8), so the model starts fresh |

Verify the log has no secrets:

```bash
findstr /C:"TELEGRAM" logs\jarvis.jsonl     # must find nothing (token never logged)
findstr /C:"verified" logs\jarvis.jsonl     # audit trail of what was and was not confirmed
```

## 4. Known limitations (deliberate, for later phases)

* Typing, clicks, key presses and hotkeys cannot be confirmed from outside the target
  application, so they report `verified: false`. Closing that gap needs UI Automation
  (reading the control's value), which is Phase 4/6 work.
* `chrome_new_tab_type` cannot read Chrome's tab state, so it verifies the target window
  but not the tab itself. A CDP/extension-based browser layer (Phase 6) is the real fix.
* MEDIUM/HIGH risk tools are refused rather than confirmed (Phase 7 builds the
  confirmation flow).
* Memory is per-process RAM only (Phase 8 adds SQLite) and is not summarised.
* Application discovery is bounded and cached, but a genuinely unknown app still
  triggers up to `JARVIS_DISCOVERY_DEADLINE` seconds of scanning.
* File tools, shell execution, shutdown/restart and system configuration do not exist.
  They are not referenced anywhere in the tool specs, so the model cannot ask for them.

## 5. Rollback

Nothing was deleted. To return to the previous behaviour:

```bash
copy legacy\jarwis_v1_all_versions.py.txt jarwis.py
```

The `jarvis/` package can stay on disk unused. There is still **no git repository** —
recommended before Phase 2:

```bash
git init
git add -A
git commit -m "Phase 1: reliability spine"
```
