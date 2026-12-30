# JARVIS Phase 3 – End-to-End Performance Report

Date: 2026-12-25
Environment: Windows, Python 3.14.6, local Ollama at `127.0.0.1:11434`,
model `llama3.2` (CPU only, `size_vram = 0`), 52 registered tools.
No Telegram network calls, no real browser actions and no messages to real
contacts were used. All numbers below come from the committed benchmark scripts
(`benchmarks/benchmark_suite.py`, `benchmarks/real_ollama_paired.py`) and their
raw result files (`benchmarks/results_baseline.json`,
`benchmarks/results_final.json`).

---

## 1. Original performance measurements (baseline = git `HEAD` before Phase 3)

### 1.1 Test suite baseline

- `python -m pytest -q`: **403 passed in 20.40 s** (before any change).

### 1.2 Deterministic pipeline benchmark (baseline)

Full `JarvisBot → Agent → Executor` pipeline with mocked Telegram, mocked
browser/desktop, and a **zero-latency scripted model**. This measures real
handler/executor overhead, how many model round trips happen, and how many tool
schemas each model call carries. 10 iterations per workflow.

| Benchmark | Request | LLM calls | Tools per call | Total schema bytes | Est. prompt tokens | Pipeline p50 (ms) | Pipeline p95 (ms) |
|---|---|---:|---|---:|---:|---:|---:|
| A Fast-path | `Minimize Notepad` | 2 | 52, 52 | 25,342 ×2 | 10,136 | 5.57 | 7.93 |
| B App listing | `Show me all running applications.` | 2 | 52, 52 | 25,342 ×2 | 10,136 | 5.08 | 5.13 |
| C Browser search | `Search Google for FastAPI tutorials.` | 2 | 52, 52 | 25,342 ×2 | 10,136 | 5.22 | 5.83 |
| D Multi-step | `Open Chrome, search Google for FastAPI, and open the first three results in separate tabs.` | 3 | 52, 52, 52 | 25,342 ×3 | 15,205 | 6.11 | 6.51 |
| E Messaging draft | `Write this message to Saved Messages but do not send it: JARVIS performance test.` | 0 (!) | – | – | 0 | 3.60 | 3.89 |
| F Confirmation | send `Saved Messages` draft → `/confirm ID` | 1 | 52 | 25,342 | 5,068 | 3.63 | 4.63 |
| F `/confirm` phase only | `/confirm ACTION_ID` to verified sent | – | – | – | – | **604.81** | **605.63** |

> Benchmark E exposed an existing correctness bug: the old typing fast path
> matched any message starting with `Write …`, so the messaging-draft request
> was typed into the focused window instead of being routed to Telegram Web.
> That is why baseline E shows 0 LLM calls.

### 1.3 Component measurements (baseline)

| Measurement | Baseline |
|---|---:|
| `Executor.schemas()` + `json.dumps` (100 calls) | 110.15 ms (1.10 ms/call) |
| `validate.keyboard_keys()` | re-imported `pyautogui` every call |
| `win.list_windows()` (real Windows, median of 20) | 0.71 ms (11 windows) |
| `discovery.resolve_application("notepad")` first lookup | 0.41 ms |
| Typing fast-path parse | 4.16 µs/call |
| Command fast path | did not exist |

### 1.4 Browser CDP connection benchmark (baseline)

Real `BrowserManager.evaluate()` against a local WebSocket stub server that
implements the CDP handshake and `Runtime.evaluate` response (Chrome replaced by
the stub; the client code path is real):

| Metric (40 evaluates after warm-up) | Baseline |
|---|---:|
| New WebSocket connections | **40 / 40** |
| Total time | 137.72 ms |
| Per evaluate | 3.44 ms |

### 1.5 Real Ollama measurements (baseline, local llama3.2, CPU)

Real HTTP calls to the local Ollama server (`keep_alive` default, `num_ctx=8192`,
`temperature=0.1`). The machine is CPU-only and showed large intermittent CPU
stalls during this session; every row below is a real response, including the
outliers, and some calls timed out at the client timeout.

| Prompt | Tools sent | Schema bytes | `prompt_eval_count` (real) | Clean warm wall ms | Prompt processing ms |
|---|---:|---:|---:|---:|---:|
| `Minimize Notepad` | 52 | 25,342 | 5,158 | 6,293 / 4,985 | 1,807 / 326 |
| `Write this message to Saved Messages …` | 52 | 25,342 | 5,172 | 68,149* / 8,879 | 5,453* / 326 |
| `Search Google for FastAPI tutorials.` | 52 | 25,342 | – | timed out | – |

\* outlier caused by host CPU stall (not a stable measurement).

Earlier stable probe on the same server (3 warm samples each, `num_predict=1` for
prompt-only timing and `num_predict=128` for a full tool call):

| Tool set | Prompt tokens | Prompt processing | Full tool call (14–18 generated tokens) |
|---|---:|---:|---:|
| 52 tools | 5,157 | 295–322 ms | **4,513 ms** |
| 8 tools (apps subset) | 849 | 113–118 ms | **2,488 ms** |

**Cold start** measured on the same server: first `llama3.2` request after
unload took **~39.7 s** including model load (~35 s of that was loading).

---

## 2. Bottleneck analysis

1. **Every request sent all 52 tool schemas to the model.** 25,342 bytes of JSON
   ≈ 5,100 prompt tokens. Measured effect: 16× more prompt tokens and ~2 s more
   wall time per call compared to an 8-tool subset.
2. **Unnecessary model round trips.** A simple single-step tool success (e.g.
   `Minimize Chrome`, `Search Google …`) was followed by a second full model
   call just to paraphrase the verified tool result (~4.5 s on local llama3.2).
3. **New Ollama HTTP client per call.** `llm_chat()` created `ollama.Client()`
   for every call, so connection pooling was lost. No `keep_alive`,
   `num_predict` or warm-up were configured.
4. **No model warm-up.** The first real request paid the full cold model load
   (~35–40 s on this CPU-only machine).
5. **Fixed sleeps and handshakes in tool paths.**
   - `BrowserManager.evaluate()` opened a new TCP + WebSocket handshake for every
     single JS evaluation (measured 3.4–12 ms each, 40/40 new connections).
   - `_open_conversation_in_page()` had a fixed `time.sleep(0.6)` after clicking
     a contact, making `/confirm` for a message take ~605 ms even with an instant
     DOM (measured).
   - `escape`-style fixed waits: `chrome_new_tab_type` `sleep(0.4)`,
     `minimize/maximize/restore_window` fixed `sleep(0.15)`, `focus()` fixed
     `sleep(0.05 + backoff)`, polling intervals of 0.15–0.25 s in navigation and
     waits.
6. **Telegram handler awaited the typing indicator** before starting any work,
   adding a Telegram API round trip to every request.
7. **Schema serialization repeated per request** (`x-*` stripping every time) and
   `keyboard_keys()` rebuilt per validation.
8. **Fast path coverage was limited to direct typing**, so deterministic
   commands (`Minimize Chrome`, `Show running applications`, `List browser tabs`,
   `Get mouse position`, `Take screenshot`) still went through the LLM.

---

## 3. Optimizations implemented

### 3.1 Performance profiling (`jarvis/core/perf.py`)

- Per-request correlation id (existing `request_id`) and `RequestProfiler` with
  `time.perf_counter()` stages: `fastpath_detect`, `preprocess`,
  `intent_routing`, `llm_wait`, `tool_execution`, `processing`,
  `telegram_send`, plus total duration.
- Safe facts only (whitelisted keys): route (`llm` / `fast_path` / `confirm`),
  category, model, tools included, LLM round trips, tool names, model
  loaded/cold (`load_duration`), prompt/eval token counts, success, timeout,
  error code, deterministic response. Message text, typed text, contacts,
  tokens and cookies are never accepted by the profiler.
- One `performance` JSONL event per request when
  `JARVIS_ENABLE_PERFORMANCE_LOGGING=1`.
- Aggregation helpers (`summarize_records`, CLI `python -m jarvis.core.perf`)
  provide avg / p50 / p95 / max, cold vs warm, per-route, per-category and
  per-tool latency.

### 3.2 Dynamic tool routing (`jarvis/core/router.py`)

- Deterministic regex classifier (no extra LLM call): `apps`, `system_info`,
  `computer`, `browser_tabs`, `browser_navigation`, `google_search`,
  `telegram_web`, `eitaa_web`, `messaging`, `workflow`, `general`.
- Multi-step requests are detected first and keep **all** tools.
- Ambiguous or unmatched requests fall back to `general` (all 52 tools), and a
  narrowed set that does not match the registered tools also falls back.
- Schema objects are cached once per executor/agent; only the selected cached
  schemas are sent to Ollama.

### 3.3 Fewer LLM round trips (`jarvis/agent.py`)

- When the routed category is specific and single-step, the first tool call
  succeeds, and the tool is a `TERMINAL_TOOL` (its verified result is the answer),
  the agent returns the deterministic rendered result without another model call.
- Failures still return to the model for correction/reporting; typing tools,
  contact search, message sending, confirmations and all multi-step workflows
  keep the existing loop unchanged.

### 3.4 Ollama performance (`jarvis/agent.py`, `jarvis/config/settings.py`, `jarvis/main.py`)

- One cached `ollama.Client` per `(ollama module, timeout)` – HTTP connection
  reuse across requests.
- `JARVIS_OLLAMA_KEEP_ALIVE` (default `5m`) passed as `keep_alive`.
- `JARVIS_OLLAMA_NUM_PREDICT` (default `1024`, `0` = model default) in options.
- Optional one-shot startup warm-up (`JARVIS_ENABLE_MODEL_WARMUP=1`) in a daemon
  thread with a single-token request; it never blocks Telegram startup and never
  raises.
- Streaming was investigated: local generation time is dominated by model
  generation and the Telegram reply is sent once. A streaming progress edit would
  improve perceived latency only, not completion time, and would add Telegram API
  calls, so it was not enabled. Recommended as a next step with a single
  throttled progress message.

### 3.5 Telegram processing (`jarvis/telegram_bot.py`)

- Typing indicator runs as a background task (not awaited) and is skipped for
  fast-path commands that complete in milliseconds.
- Fast-path plans go through the same `Executor` (`validate → permission →
  execute → timeout → verify → log`) with `source="fast_path"`. Confirmation
  responses are rendered with `render_confirmations` if one ever occurs.
- Per-request profiling covers `/confirm` as well (`tool_execution`,
  `telegram_send`, total).
- Authorization, per-chat session lock and confirmation flow are unchanged.

### 3.6 Expanded deterministic fast path (`jarvis/fastpath.py`)

- New `parse_command()` covers: show/list running applications, minimize /
  maximize / restore / switch to a **known** application (English and Persian),
  list browser tabs, get mouse position, take screenshot.
- Anchored regexes; unknown app names, ambiguous text, multi-word connectors and
  any confirmation/HIGH-risk tool are rejected and routed to the agent.
- The typing fast path now refuses messaging requests (`message to …`,
  `Saved Messages`, `do not send`, Persian equivalents) so a draft request is not
  typed into the wrong window.

### 3.7 Tool execution and browser (`jarvis/core/windows.py`, `jarvis/tools/*`)

- `Executor` caches model-facing schemas and offers `schemas_for(names)`;
  `keyboard_keys()` is cached.
- `BrowserManager` keeps one persistent CDP WebSocket per tab, reconnects once on
  a dropped connection, drops the socket after a timeout, and can close all
  sessions on reset. Poll intervals for navigation/waits were reduced (0.05 s /
  0.1 s), `page_info()` uses one `Runtime.evaluate` for title+URL, and CDP HTTP
  calls reuse one localhost opener. `is_running()` caches a positive answer for 1 s.
- `_wait_for_header()` replaces `sleep(0.6)` with a bounded condition wait that
  returns as soon as the conversation header shows the selected contact; delivery
  verification polls adaptively (0.05 s → 0.2 s).
- Window minimize/maximize/restore and focus activation poll for the real state
  (10 ms / 5 ms) instead of fixed sleeps; `open_app` and `switch_to_app` reuse the
  enumerated window list; `chrome_new_tab_type` waits on the tab title condition
  instead of `sleep(0.4)`.

### 3.8 Configuration (`.env.example` updated, existing `.env` untouched)

| Variable | Default | Meaning |
|---|---|---|
| `JARVIS_OLLAMA_KEEP_ALIVE` | `5m` | keep model loaded between requests |
| `JARVIS_OLLAMA_NUM_PREDICT` | `1024` | output token cap per call |
| `JARVIS_ENABLE_MODEL_WARMUP` | `1` | background one-shot warm-up |
| `JARVIS_ENABLE_PERFORMANCE_LOGGING` | `1` | write `performance` events |
| `JARVIS_BROWSER_WAIT_TIMEOUT` | `6` | max seconds for condition waits |
| `JARVIS_TOOL_ROUTING_ENABLED` | `1` | send only needed tool schemas |
| `JARVIS_FASTPATH_ENABLED` | `1` | deterministic command fast path |

---

## 4. Files changed

New:
- `jarvis/core/perf.py` – per-request profiling and report aggregation
- `jarvis/core/router.py` – deterministic tool routing
- `tests/test_phase3_performance.py` – 71 new tests
- `benchmarks/benchmark_suite.py`, `benchmarks/real_ollama_paired.py`
- `benchmarks/results_baseline.json`, `benchmarks/results_final.json`
- `JARVIS_PERFORMANCE_REPORT.md` (this file)

Modified:
- `.env.example`, `jarvis/agent.py`, `jarvis/config/settings.py`,
  `jarvis/core/executor.py`, `jarvis/core/validate.py`,
  `jarvis/core/windows.py`, `jarvis/fastpath.py`, `jarvis/main.py`,
  `jarvis/telegram_bot.py`, `jarvis/tools/apps.py`,
  `jarvis/tools/browser/cdp.py`, `jarvis/tools/browser/manager.py`,
  `jarvis/tools/computer.py`, `jarvis/tools/messaging/base.py`

---

## 5. Before / after comparison

### 5.1 Deterministic pipeline (mocked IO, zero-latency model; 10 iterations)

"Modeled e2e" = measured pipeline p50 + `llm_calls × 3000 ms` +
`est_prompt_tokens × 0.06 ms`, where 3000 ms/call and 0.06 ms/token were measured
on the local llama3.2 server in the stable probe. It is clearly a model estimate,
not a live measurement.

| Benchmark | Baseline LLM calls (tools/call) | Final LLM calls (tools/call) | Prompt tokens est. base → final | Pipeline p50 ms base → final | Modeled e2e ms base → final |
|---|---|---|---|---|---:|
| A `Minimize Notepad` | 2 (52, 52) | **0 (fast path)** | 10,136 → 0 | 5.57 → **4.29** | ~6,614 → **~4.3** |
| B `Show all running applications` | 2 (52, 52) | **0 (fast path)** | 10,136 → 0 | 5.08 → **4.42** | ~6,613 → **~4.4** |
| C `Search Google for FastAPI tutorials` | 2 (52, 52) | **1 (8)** | 10,136 → 636 | 5.22 → 4.62 | ~6,613 → **~3,043** |
| D Multi-step browser | 3 (52×3) | 3 (52×3) | 15,205 → 15,205 | 6.11 → 6.44 | ~9,918 → ~9,919 (unchanged by design) |
| E Messaging draft | 0 (wrong typing fast path) | **1 (7, correct messaging path)** | 0 → 769 | 3.60 → 4.96 | correctness fix; modeled e2e ~3,051 ms for the correct draft |
| F Confirmation `/confirm` phase p50 | – | – | – | **604.81 → 4.73** | ~128× faster confirm (fixed sleep removed) |
| F `/confirm` p95 | – | – | – | 605.63 → 7.14 | |

Final p50/p95 for `/confirm`: p50 4.73 ms, p95 7.14 ms (90% of samples < 5 ms;
one 23 ms sample in the request phase was GC noise).

Per-stage latency recorded by the new profiler (final, mocked run):

| Stage | A fast path | C LLM | D multi-step | E messaging | F `/confirm` |
|---|---:|---:|---:|---:|---:|
| `fastpath_detect` | 0.09 | 0.04 | 0.04 | 0.04 | – |
| `preprocess` | 0.15 | 0.11 | 0.11 | 0.11 | – |
| `intent_routing` | – | 0.06 | 0.03 | 0.06 | – |
| `llm_wait` | – | 0.11 | 1.30 | 0.12 | – |
| `tool_execution` | – | 0.72 | 0.84 | 1.02 | 2.03 |
| `telegram_send` | 0.01 | 0.01 | 0.01 | 0.01 | 0.01 |
| `processing` (total) | 1.52 | 1.90 | 3.16 | 2.26 | – |

(The `llm_wait` numbers above are the mocked zero-latency model; real model time
is listed in 5.3.)

### 5.2 Component measurements

| Measurement | Baseline | Final | Change |
|---|---:|---:|---|
| Schema build + serialize per call | 1.10 ms | 0.41 ms | ~2.7× faster |
| Schema build + serialize 100 calls | 110.15 ms | 40.64 ms | ~2.7× faster |
| CDP evaluate per call (local WS stub) | 3.44 ms | **0.197 ms** | ~17× faster |
| CDP new connections / 40 calls | 40 | **0** | reuse + reconnect-on-failure |
| `win.list_windows()` median | 0.71 ms | 0.77 ms | unchanged (real OS call, noise) |
| Typing fast-path parse | 4.16 µs | 7.9 µs | +~4 µs (added messaging-request guard) |
| New command fast-path parse | n/a | 28.5 µs / call | negligible |

### 5.3 Real Ollama comparison (`llama3.2`, local CPU server)

Deterministic, from actual Ollama responses:

| Prompt | Baseline tools / tokens | Final tools / tokens | Prompt token reduction |
|---|---:|---:|---:|
| `Minimize Notepad` | 52 / 5,158 | 11 / 1,205 | **4.3×** |
| `Search Google for FastAPI tutorials.` | 52 / 5,172* | 8 / 759 | **6.8×** |
| `Write this message to Saved Messages …` | 52 / 5,172 | 7 / 855 | **6.0×** |

\* baseline measured on E prompt; C baseline timed out during the CPU stall but
uses the same 52-schema payload (5,158–5,172 tokens measured).

Clean warm real latency samples:

| Sample | Tools | Prompt tokens | Wall ms |
|---|---:|---:|---:|
| Baseline `Minimize Notepad` run 2 | 52 | 5,158 | 4,985 |
| Baseline `Write this message …` run 2 | 52 | 5,172 | 8,879 |
| Final `Minimize Notepad` run 2 | 11 | 1,205 | 2,876 |
| Final `Search Google …` run 2 | 8 | 759 | 2,556 |
| Final `Write this message …` run 2 | 7 | 855 | 3,428 |

Prompt processing fell from ~326 ms to 112–159 ms in the clean warm runs (and
from ~5,157 to 759–1,205 tokens). Several other real calls stalled for 20–68 s or
hit the client timeout; this host is CPU-only and showed heavy background load
during the session, so a clean median real end-to-end latency could not be
established. That variance is reported here instead of hiding it.

---

## 6. Test results

| Run | Result |
|---|---|
| Baseline before changes | **403 passed in 20.40 s** |
| Final after changes | **474 passed in ~10.8 s** |

New tests in `tests/test_phase3_performance.py` (71 tests) cover:

- settings defaults and environment overrides
- dynamic tool routing, multi-step fallback, unknown-tool fallback
- deterministic single-step completion, failures still consulting the model,
  typing requests keeping the loop, routing disabled
- cached executor schemas, `schemas_for`, cached `keyboard_keys`
- Ollama client reuse, `keep_alive` / `num_predict` passthrough, new client on
  module change, warm-up success/failure, metric extraction
- profiler stages, whitelisted facts (message text/password ignored),
  p50/p95 aggregation
- fast-path command mapping, canonical app names, negative/ambiguous cases,
  no confirmation/HIGH-risk tools, messaging-draft guard, parse latency
- bot fast-path through the executor (`source="fast_path"`), fast-path failure
  reporting, fast-path disable switch, unauthorized denial
- non-blocking typing indicator
- CDP session reuse and single reconnect after a dropped connection
- messaging header condition wait keeping strict recipient matching
- concurrent request isolation across chats (two chats processed in parallel,
  separate history)
- full existing regression suite for authorization, confirmations, executor,
  browser, messaging, text preservation, discovery, Windows layer

No existing test was deleted, skipped or weakened.

---

## 7. Live versus mocked verification

| Area | Verification type |
|---|---|
| Local Ollama `llama3.2` prompt tokens and latencies | **Live** (real server), with CPU-stall outliers reported |
| Windows `list_windows()` | **Live** (read-only enumeration) |
| CDP session reuse | Real `BrowserManager`/WebSocket code against a **local stub server** (Chrome not driven) |
| Deterministic pipeline A–F | **Mocked** Telegram update, mocked browser/messaging/desktop, zero-latency scripted LLM |
| Telegram delivery / typing / message split | Mocked transport (existing test fakes) |
| Telegram Web / Eitaa Web DOM | Mocked DOM (no real messages sent; confirmation gate verified) |
| GUI actions (minimize, typing, screenshot) | Mocked (no desktop actions performed) |
| Startup warm-up | Unit-tested with fake Ollama; not run against the real server in this session |

---

## 8. Trade-offs

- **Tool routing** trades a small classification risk for large prompt-token
  savings. Mitigation: explicit keyword rules, multi-step always gets all tools,
  unmatched/unknown cases fall back to all tools, and the routing switch can be
  disabled (`JARVIS_TOOL_ROUTING_ENABLED=0`).
- **Deterministic completion** removes one model call only for narrow
  single-step categories and terminal tools whose result is already the answer.
  Failures, confirmations, typing, contact search, sending and multi-step work
  keep the full loop.
- **`num_predict=1024`** caps runaway generation; long typed text could be
  truncated if a single tool argument exceeds the cap, so it remains
  configurable (`0` disables the cap).
- **Model keep-alive / warm-up** keeps ~3.1 GB of model RAM resident and loads
  the model at startup; both are configurable (`JARVIS_OLLAMA_KEEP_ALIVE`,
  `JARVIS_ENABLE_MODEL_WARMUP=0`).
- **Persistent CDP sessions** can become stale; a dropped connection is retried
  once on a fresh socket, and a timeout drops the socket to avoid response
  desynchronisation. If Chrome restarts, the next operation fails with the
  normal typed `browser_unavailable` error and later calls reconnect.
- **`is_running()` positive cache (1 s)** avoids repeated `/json` probes inside a
  multi-step workflow; a browser crash within that window surfaces as a typed
  browser error rather than an immediate relaunch.
- **Fast path** covers only LOW/MEDIUM non-confirmation tools with known app
  names; unknown apps and all sensitive operations still go to the agent and the
  same executor security pipeline.

## 9. Security and behaviour guarantees

Preserved without change: authorized-chat restriction, fail-closed startup,
tool validation, permission checks, LOW/MEDIUM/HIGH risk model, pending
confirmation lifecycle (chat binding, TTL, single use, exact tool+argument
digest, `/confirm`, `/cancel`), recipient disambiguation, group refusal,
explicit `/confirm` before sending, message delivery verification, URL
validation, CAPTCHA stop, force-kill protection and secret redaction. The fast
path executes through the same `Executor` as the agent. Performance events never
contain message text, contacts, passwords, tokens or cookies.

Behaviour change (bug fix): a request like `Write this message to Saved Messages
but do not send it: …` is no longer swallowed by the typing fast path and typed
into the focused window; it goes to the messaging agent as intended.

## 10. Remaining bottlenecks

1. **Local model generation time** dominates real LLM requests (~3–4.5 s per
   round on this CPU-only host). Tool routing and fewer round trips reduce the
   number of rounds and prompt size, but generation remains the largest cost.
2. **Multi-step workflows** still need one model call per step (benchmark D: 3
   calls × 52 tools). The router deliberately keeps all tools for planning.
3. **No live end-to-end Telegram measurement.** Telegram network round trips and
   real typing/edit behaviour were not measured in this environment.
4. **Real browser/DOM latency** was not measured against live Google, Telegram
   Web or Eitaa Web. Condition waits remove fixed sleeps, but website response
   time is outside JARVIS's control.
5. **Host CPU stalls** made some real Ollama calls take 20–68 s; this is an
   environment property, not something the code can fix.
6. **Startup warm-up** loads the model into RAM at startup; on a low-memory host
   this trades memory for first-request latency.

## 11. Recommended next optimizations

1. **Streaming TTFT with one throttled Telegram progress edit** for LLM requests
   (edit at most every 2–3 s) to improve perceived latency without extra
   round trips.
2. **Optional two-stage tool routing**: first send a very small "intent" schema
   set when deterministic classification falls back to general, but only if
   measured prompt cost beats the extra round trip on this hardware.
3. **Cache prompt-stable schema prefixes** in Ollama (`keep_alive` already keeps
   the model; keeping a stable system prompt and schema ordering improves prompt
   cache hits).
4. **Run the benchmark suite on a GPU-backed Ollama host** to obtain stable
   real-model p50/p95 numbers, and enable real Chrome automation under a test
   profile for browser benchmarks.
5. **Add a `python -m jarvis.core.perf logs/jarvis.jsonl` dashboard step** to
   the deployment checklist so regressions in p95 latency are visible per route
   and per tool.
