"""Repeatable JARVIS performance benchmark suite (Phase 3).

Runs the same measurements against any tree of the codebase so the baseline
(git HEAD before Phase 3) and the final version can be compared directly.

Sections:
  * deterministic  - full Telegram -> Agent/Bot -> Executor pipeline with a
                     zero-latency scripted model and mocked browser/desktop.
                     Measures real handler overhead, LLM round trips, and how many
                     tool schemas each model call carried. Also reports a modelled
                     LLM time using constants measured against local Ollama.
  * components     - schema serialisation, real Windows window enumeration.
  * cdp_session    - evaluate() against a local WebSocket stub server: fresh
                     handshake per call (baseline) vs reused connection (final).
  * real_ollama    - actual llama3.2 calls on the local Ollama server with the tool
                     set each version would send for the same prompt.

Usage:
    python benchmarks/benchmark_suite.py --label final --out benchmarks/results_final.json
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import socket
import statistics
import struct
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import jarvis.agent as agent_module  # noqa: E402
from jarvis.agent import Agent  # noqa: E402
from jarvis.config.settings import Settings, set_settings  # noqa: E402
from jarvis.core.confirmations import ConfirmationStore  # noqa: E402
from jarvis.core.executor import Executor  # noqa: E402
from jarvis.core import windows as win  # noqa: E402
from jarvis.core.result import ToolResult  # noqa: E402
from jarvis.telegram_bot import JarvisBot  # noqa: E402
from jarvis.tools.browser.cdp import BrowserError  # noqa: E402
from jarvis.tools.specs import SPECS  # noqa: E402

# Calibration constants measured against the local llama3.2 (CPU) server:
#   prompt processing ~0.060 ms/token, one tool-selection generation ~3000 ms.
MEASURED_PROMPT_MS_PER_TOKEN = 0.060
MEASURED_GEN_MS_PER_CALL = 3000.0


# ---------------------------------------------------------------------------
# Recording logger
# ---------------------------------------------------------------------------


class RecordingLogger:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def event(self, event, level="INFO", **fields):
        record = {"event": event, "level": level, **fields}
        self.records.append(record)
        return record

    def info(self, event, **fields):
        return self.event(event, "INFO", **fields)

    def warning(self, event, **fields):
        return self.event(event, "WARNING", **fields)

    def error(self, event, **fields):
        return self.event(event, "ERROR", **fields)


# ---------------------------------------------------------------------------
# Telegram fakes
# ---------------------------------------------------------------------------


class FakeChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id

    async def send_action(self, **kwargs) -> None:
        return None


class FakeMessage:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.replies: list[str] = []
        self.photos: list[str | None] = []
        self.chat = FakeChat(0)

    async def reply_text(self, text: str, **kwargs) -> None:
        self.replies.append(text)

    async def reply_photo(self, photo, caption: str | None = None) -> None:
        self.photos.append(caption)


class FakeUpdate:
    def __init__(self, chat_id: int, text: str = "") -> None:
        self.effective_chat = FakeChat(chat_id)
        self.message = FakeMessage(text)
        self.message.chat = self.effective_chat


# ---------------------------------------------------------------------------
# Scripted zero-latency model
# ---------------------------------------------------------------------------


def tool_call(name: str, **args) -> dict:
    return {"function": {"name": name, "arguments": args}}


def assistant_tool(name: str, **args) -> dict:
    return {"message": {"role": "assistant", "content": "", "tool_calls": [tool_call(name, **args)]}}


def assistant_text(text: str) -> dict:
    return {"message": {"role": "assistant", "content": text}}


class ScriptedLLM:
    def __init__(self, replies: list[dict]) -> None:
        self.queue = list(replies)
        self.calls: list[dict] = []

    def __call__(self, messages, *, tools, settings):
        blob = json.dumps(tools, ensure_ascii=False)
        self.calls.append({"tools": len(tools), "bytes": len(blob)})
        if not self.queue:
            raise AssertionError("unexpected extra model call")
        return self.queue.pop(0)

    def stats(self) -> dict:
        return {
            "llm_calls": len(self.calls),
            "tools_per_call": [item["tools"] for item in self.calls],
            "tools_bytes_per_call": [item["bytes"] for item in self.calls],
            "prompt_tokens_est": int(sum(item["bytes"] for item in self.calls) / 5.0),
        }


# ---------------------------------------------------------------------------
# Browser fakes (search/tabs + messaging adapter)
# ---------------------------------------------------------------------------


class FakeBrowserManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.pages_list: list = []
        self.active_id: str | None = None
        self._counter = 0
        self.evaluator = None
        self.navigation: dict[str, dict] = {}
        self.last_search_tab: str | None = None
        self.ensure_calls = 0

    def ensure_running(self) -> None:
        self.ensure_calls += 1

    def pages(self):
        return list(self.pages_list)

    def get_page(self, page_id: str):
        for page in self.pages_list:
            if page.id == page_id or page.id.startswith(page_id):
                return page
        raise BrowserError(f"tab {page_id!r} was not found", code="tab_not_found")

    def new_tab(self, url: str = "about:blank"):
        self._counter += 1
        page = FakePage(f"tab{self._counter}", url, title="")
        self.pages_list.append(page)
        self.active_id = page.id
        return page

    def close_tab(self, page_id: str) -> None:
        target = self.get_page(page_id)
        self.pages_list.remove(target)
        if self.active_id == target.id:
            self.active_id = self.pages_list[-1].id if self.pages_list else None

    def activate_tab(self, page_id: str) -> None:
        self.active_id = self.get_page(page_id).id

    def is_visible(self, page) -> bool:
        return self.active_id == page.id

    def active_page(self):
        if not self.pages_list:
            raise BrowserError("no open browser tabs", code="no_tabs")
        for page in self.pages_list:
            if page.id == self.active_id:
                return page
        return self.pages_list[0]

    def current_visible_page(self, page_id: str | None = None):
        if page_id:
            return self.get_page(page_id)
        return self.active_page()

    def navigate(self, page, url: str, *, timeout_s=None):
        outcome = self.navigation.get(url, {})
        if outcome.get("raise") is not None:
            raise outcome["raise"]
        page.url = outcome.get("final_url", url)
        page.title = outcome.get("title", f"Title of {url}")
        return page

    def wait_for(self, page, expression: str, *, timeout_s=None, interval_s: float = 0.25):
        result = self.evaluate(page, expression)
        return result if result else None

    def evaluate(self, page, expression: str, *, await_promise=True, timeout_s=None):
        if self.evaluator is not None:
            return self.evaluator(page, expression)
        return None

    def page_info(self, page) -> dict:
        return {"title": page.title, "url": page.url}

    def find_search_page(self):
        if self.last_search_tab:
            for page in self.pages_list:
                if page.id == self.last_search_tab:
                    return page
        for page in self.pages_list:
            if "google." in page.url and "/search" in page.url:
                return page
        return None


class FakePage:
    def __init__(self, page_id: str, url: str = "about:blank", title: str = "") -> None:
        self.id = page_id
        self.url = url
        self.title = title
        self.ws_url = f"ws://127.0.0.1:9/devtools/page/{page_id}"
        self.type = "page"

    def describe(self) -> dict:
        return {"id": self.id, "title": self.title, "url": self.url}


SEARCH_RESULTS = [
    {"title": "FastAPI Docs", "url": "https://fastapi.tiangolo.com/"},
    {"title": "FastAPI Tutorial", "url": "https://example.com/tutorial"},
    {"title": "FastAPI on GitHub", "url": "https://github.com/fastapi/fastapi"},
]


def search_evaluator(page, expression):
    if "verify you are human" in expression:
        return {"blocked": False, "title": page.title, "url": page.url}
    if "seen.has(href)" in expression:
        return SEARCH_RESULTS
    if "document.readyState" in expression:
        return "complete"
    return None


def _norm(text: str) -> str:
    import re

    return re.sub(r"\s+", " ", (text or "").replace("\u200b", "").replace("\u00a0", " ")).strip()


class MessagingBrowser(FakeBrowserManager):
    """Scripted browser stand-in for Telegram Web adapter calls."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.candidates = [
            {
                "dom_index": 0,
                "title": "Saved Messages",
                "name": "Saved Messages",
                "username": "",
                "phone": "",
                "text": "Saved Messages",
            }
        ]
        self.header = {"title": "Saved Messages", "username": "", "text": "Saved Messages"}
        self.messages: list[str] = []
        self.sent: list[str] = []
        self._last_composed = ""
        self.evaluator = self._evaluate

    def _evaluate(self, page, expression):
        if "has_main" in expression and "has_login" in expression:
            return {
                "has_main": True,
                "has_login": False,
                "url": page.url,
                "title": page.title,
                "body_text": "",
            }
        if "search_not_found" in expression:
            return {"ok": True}
        if "dom_index" in expression:
            return list(self.candidates)
        if "target.click()" in expression:
            return True
        if "text.slice(0, 300)" in expression:
            return dict(self.header)
        if "texts.slice(-" in expression:
            return list(self.messages)
        if "composer_not_found" in expression and "const value = " in expression:
            start = expression.index("const value = ") + len("const value = ")
            value = json.JSONDecoder().raw_decode(expression[start:])[0]
            self._last_composed = value
            return {"ok": True, "text": value}
        if "method: 'button'" in expression and "KeyboardEvent" in expression:
            value = self._last_composed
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


# ---------------------------------------------------------------------------
# Desktop fake
# ---------------------------------------------------------------------------


def install_desktop_fake() -> None:
    notepad = win.WindowInfo(hwnd=11, title="notes - Notepad", pid=101, exe="notepad.exe")
    chrome = win.WindowInfo(hwnd=22, title="Start - Google Chrome", pid=202, exe="chrome.exe")
    excel = win.WindowInfo(hwnd=33, title="Book1 - Excel", pid=303, exe="excel.exe")
    windows = [notepad, chrome, excel]

    win.list_windows = lambda **kwargs: list(windows)  # type: ignore[assignment]
    win.find_windows = (  # type: ignore[assignment]
        lambda app, **kwargs: [w for w in windows if (app or "").lower() in (w.exe or "")]
        or [notepad]
    )
    win.foreground_window = lambda: None  # type: ignore[assignment]
    win.minimize_window = lambda hwnd, **kwargs: True  # type: ignore[assignment]
    win.maximize_window = lambda hwnd, **kwargs: True  # type: ignore[assignment]
    win.restore_window = lambda hwnd, **kwargs: True  # type: ignore[assignment]
    win.focus = lambda app, **kwargs: chrome if "chrome" in str(app).lower() else notepad  # type: ignore[assignment]
    win.is_foreground = lambda app, **kwargs: True  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Deterministic pipeline benchmarks
# ---------------------------------------------------------------------------

WORKFLOWS = {
    "A_minimize_notepad": {
        "request": "Minimize Notepad",
        "replies": [assistant_tool("minimize_app", app="notepad"), assistant_text("done")],
        "browser": "search",
    },
    "B_list_applications": {
        "request": "Show me all running applications.",
        "replies": [assistant_tool("list_applications"), assistant_text("done")],
        "browser": "search",
    },
    "C_google_search": {
        "request": "Search Google for FastAPI tutorials.",
        "replies": [
            assistant_tool("browser_search_google", query="FastAPI tutorials"),
            assistant_text("done"),
        ],
        "browser": "search",
    },
    "D_multistep_browser": {
        "request": (
            "Open Chrome, search Google for FastAPI, and open the first three "
            "results in separate tabs."
        ),
        "replies": [
            assistant_tool("browser_search_google", query="FastAPI"),
            assistant_tool("browser_open_search_results", positions=[1, 2, 3]),
            assistant_text("done"),
        ],
        "browser": "search",
    },
    "E_messaging_draft": {
        "request": (
            "Write this message to Saved Messages but do not send it: "
            "JARVIS performance test."
        ),
        "replies": [
            assistant_tool(
                "telegram_web_prepare_message",
                contact="Saved Messages",
                message="JARVIS performance test.",
            ),
            assistant_text("done"),
        ],
        "browser": "messaging",
    },
    "F_confirmation_flow": {
        "request": "Send message to Saved Messages: JARVIS performance test.",
        "replies": [
            assistant_tool(
                "telegram_web_send_message",
                contact="Saved Messages",
                message="JARVIS performance test.",
            )
        ],
        "browser": "messaging",
    },
}


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(len(ordered) - 1, low + 1)
    fraction = rank - low
    return ordered[low] * (1 - fraction) + ordered[high] * fraction


def run_workflow(name: str, spec: dict, settings: Settings, iterations: int) -> dict:
    from jarvis.tools.browser import manager as manager_module

    original_llm = agent_module.llm_chat
    original_get = manager_module.get_browser_manager
    original_win = {
        key: getattr(win, key)
        for key in (
            "list_windows",
            "find_windows",
            "foreground_window",
            "minimize_window",
            "maximize_window",
            "restore_window",
            "focus",
            "is_foreground",
        )
    }
    try:
        install_desktop_fake()
        durations: list[float] = []
        confirm_durations: list[float] = []
        llm_stats: list[dict] = []
        last_perf: dict | None = None
        for _ in range(iterations):
            logger = RecordingLogger()
            scripted = ScriptedLLM(spec["replies"])
            agent_module.llm_chat = scripted
            browser = (
                MessagingBrowser(settings)
                if spec["browser"] == "messaging"
                else FakeBrowserManager(settings)
            )
            if spec["browser"] == "search":
                browser.evaluator = search_evaluator
            manager_module.get_browser_manager = lambda settings=None, b=browser: b

            store = ConfirmationStore(ttl_s=120)
            executor = Executor(SPECS, settings=settings, confirmations=store, logger=logger)
            agent = Agent(executor, settings=settings, logger=logger)
            bot = JarvisBot(
                agent, executor, settings=settings, logger=logger, confirmations=store
            )
            update = FakeUpdate(42, spec["request"])
            started = time.perf_counter()
            try:
                asyncio.run(bot.message_handler(update, None))
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                if name == "F_confirmation_flow":
                    import re

                    prompt = update.message.replies[0] if update.message.replies else ""
                    match = re.search(r"/confirm ([0-9a-f]+)", prompt)
                    assert match, f"no confirmation id in {prompt!r}"
                    confirm = FakeUpdate(42, f"/confirm {match.group(1)}")
                    confirm_started = time.perf_counter()
                    asyncio.run(bot.confirm_command(confirm, None))
                    confirm_durations.append(
                        (time.perf_counter() - confirm_started) * 1000.0
                    )
                    assert browser.sent == ["JARVIS performance test."]
                else:
                    assert update.message.replies, "no reply"
            finally:
                executor.close()
            durations.append(elapsed_ms)
            llm_stats.append(scripted.stats())
            perf_records = [r for r in logger.records if r["event"] == "performance"]
            if perf_records:
                last_perf = perf_records[-1]
        stats = llm_stats[-1]
        modeled_ms = (
            statistics.median(durations)
            + stats["llm_calls"] * MEASURED_GEN_MS_PER_CALL
            + stats["prompt_tokens_est"] * MEASURED_PROMPT_MS_PER_TOKEN
        )
        result = {
            "iterations": iterations,
            "pipeline_median_ms": round(statistics.median(durations), 3),
            "pipeline_p50_ms": round(_percentile(durations, 50), 3),
            "pipeline_p95_ms": round(_percentile(durations, 95), 3),
            "pipeline_min_ms": round(min(durations), 3),
            "pipeline_max_ms": round(max(durations), 3),
            "pipeline_samples_ms": [round(item, 3) for item in durations],
            **stats,
            "modeled_e2e_ms": round(modeled_ms, 1),
            "modeled_note": "pipeline_median + llm_calls*3000ms + est_prompt_tokens*0.06ms",
        }
        if confirm_durations:
            result["confirm_median_ms"] = round(statistics.median(confirm_durations), 3)
            result["confirm_p50_ms"] = round(_percentile(confirm_durations, 50), 3)
            result["confirm_p95_ms"] = round(_percentile(confirm_durations, 95), 3)
            result["confirm_min_ms"] = round(min(confirm_durations), 3)
            result["confirm_max_ms"] = round(max(confirm_durations), 3)
            result["confirm_samples_ms"] = [round(item, 3) for item in confirm_durations]
        if last_perf:
            result["last_stage_ms"] = last_perf.get("stages_ms")
            result["last_perf"] = {
                key: last_perf.get(key)
                for key in (
                    "route",
                    "category",
                    "llm_rounds",
                    "tools_included",
                    "model_loaded",
                    "deterministic_response",
                )
            }
        return result
    finally:
        agent_module.llm_chat = original_llm
        manager_module.get_browser_manager = original_get
        for key, value in original_win.items():
            setattr(win, key, value)


# ---------------------------------------------------------------------------
# Component micro-benchmarks
# ---------------------------------------------------------------------------


def bench_components(settings: Settings) -> dict:
    executor = Executor(SPECS, settings=settings)
    try:
        started = time.perf_counter()
        for _ in range(100):
            schemas = executor.schemas()
            json.dumps(schemas, ensure_ascii=False)
        schema_ms = (time.perf_counter() - started) * 1000.0
        schema_count = len(schemas)
        schema_bytes = len(json.dumps(schemas, ensure_ascii=False))
    finally:
        executor.close()

    samples: list[float] = []
    window_count = 0
    for _ in range(20):
        started = time.perf_counter()
        windows = win.list_windows()
        samples.append((time.perf_counter() - started) * 1000.0)
        window_count = len(windows)

    try:
        from jarvis.tools import discovery

        discovery.clear_cache()
        started = time.perf_counter()
        discovery.resolve_application("notepad")
        discovery_ms = (time.perf_counter() - started) * 1000.0
    except Exception:
        discovery_ms = -1.0

    try:
        from jarvis.fastpath import parse_command  # Phase 3 only

        started = time.perf_counter()
        for _ in range(1000):
            parse_command("Minimize Notepad")
        fastpath_command_us = (time.perf_counter() - started) * 1000.0
    except Exception:
        fastpath_command_us = -1.0

    from jarvis.fastpath import parse_direct_typing_command

    started = time.perf_counter()
    for _ in range(1000):
        parse_direct_typing_command("write hello and press enter")
    typing_parse_us = (time.perf_counter() - started) * 1000.0

    return {
        "schema_build_and_serialize_100x_ms": round(schema_ms, 3),
        "schema_build_and_serialize_per_call_ms": round(schema_ms / 100.0, 4),
        "schema_count": schema_count,
        "schema_json_bytes": schema_bytes,
        "list_windows_median_ms": round(statistics.median(samples), 3),
        "list_windows_window_count": window_count,
        "discovery_first_lookup_ms": round(discovery_ms, 3),
        "fastpath_command_parse_us": round(fastpath_command_us, 2),
        "fastpath_typing_parse_us": round(typing_parse_us, 2),
    }


# ---------------------------------------------------------------------------
# CDP session reuse benchmark against a local WebSocket stub
# ---------------------------------------------------------------------------


class _WSStubServer:
    """Minimal localhost WebSocket server that answers CDP Runtime.evaluate."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self._stop = False
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def _accept_loop(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            headers = data.decode("latin-1")
            key = ""
            for line in headers.split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            ).decode()
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            buf = data.split(b"\r\n\r\n", 1)[1]
            while True:
                frame, buf = self._read_frame(conn, buf)
                if frame is None:
                    return
                opcode, payload = frame
                if opcode == 0x8:
                    return
                if opcode not in (0x1, 0x2):
                    continue
                message = json.loads(payload.decode("utf-8"))
                response = json.dumps(
                    {"id": message.get("id"), "result": {"result": {"value": "complete"}}}
                ).encode("utf-8")
                header = bytearray([0x81])
                length = len(response)
                if length < 126:
                    header.append(length)
                elif length < 65536:
                    header.append(126)
                    header.extend(struct.pack("!H", length))
                else:
                    header.append(127)
                    header.extend(struct.pack("!Q", length))
                conn.sendall(bytes(header) + response)
        except Exception:
            return
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _read_exact(conn: socket.socket, buf: bytes, count: int):
        while len(buf) < count:
            chunk = conn.recv(4096)
            if not chunk:
                return None, buf
            buf += chunk
        return buf[:count], buf[count:]

    def _read_frame(self, conn: socket.socket, buf: bytes):
        head, buf = self._read_exact(conn, buf, 2)
        if head is None:
            return None, buf
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            extra, buf = self._read_exact(conn, buf, 2)
            if extra is None:
                return None, buf
            length = struct.unpack("!H", extra)[0]
        elif length == 127:
            extra, buf = self._read_exact(conn, buf, 8)
            if extra is None:
                return None, buf
            length = struct.unpack("!Q", extra)[0]
        mask = b""
        if masked:
            mask, buf = self._read_exact(conn, buf, 4)
            if mask is None:
                return None, buf
        payload, buf = self._read_exact(conn, buf, length)
        if payload is None:
            return None, buf
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return (opcode, payload), buf

    def close(self) -> None:
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass


def bench_cdp(settings: Settings, iterations: int = 40) -> dict:
    from jarvis.tools.browser import manager as manager_module
    from jarvis.tools.browser.manager import BrowserManager, PageInfo

    server = _WSStubServer()
    try:
        cdp_settings = Settings(
            **{
                **settings.__dict__,
                "browser_port": server.port,
                "browser_action_timeout_s": 5.0,
            }
        )
        manager = BrowserManager(cdp_settings)
        page = PageInfo(
            id="stub",
            title="",
            url="about:blank",
            ws_url=f"ws://127.0.0.1:{server.port}/devtools/page/stub",
        )
        # Warm one call (initial handshake / connection setup)
        manager.evaluate(page, "x", await_promise=False)
        before_connections = server.connections
        started = time.perf_counter()
        for _ in range(iterations):
            value = manager.evaluate(page, "document.readyState", await_promise=False)
            assert value == "complete"
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        new_connections = server.connections - before_connections
        try:
            manager.close_sessions()
        except AttributeError:
            pass
        return {
            "iterations": iterations,
            "total_ms": round(elapsed_ms, 3),
            "per_call_ms": round(elapsed_ms / iterations, 4),
            "new_connections_during_calls": new_connections,
        }
    finally:
        server.close()


# ---------------------------------------------------------------------------
# Real Ollama comparison
# ---------------------------------------------------------------------------

REAL_PROMPTS = [
    ("C_google_search", "Search Google for FastAPI tutorials."),
    (
        "E_messaging_draft",
        "Write this message to Saved Messages but do not send it: JARVIS performance test.",
    ),
    ("A_minimize", "Minimize Notepad"),
]


def tools_for_prompt(prompt: str, all_schemas: list[dict]) -> list[dict]:
    try:
        from jarvis.core.router import classify_request, resolve_tool_schemas

        by_name = {item["function"]["name"]: item for item in all_schemas}
        decision = classify_request(prompt)
        selected, _ = resolve_tool_schemas(decision, by_name)
        return selected
    except Exception:
        return all_schemas  # baseline: every tool for every request


def bench_real_ollama(settings: Settings, runs: int = 2) -> dict:
    try:
        import ollama
    except Exception as exc:
        return {"available": False, "error": str(exc)}

    executor = Executor(SPECS, settings=settings)
    try:
        all_schemas = executor.schemas()
    finally:
        executor.close()

    client = ollama.Client(timeout=settings.ollama_timeout_s)
    try:
        # Ensure the model is warm before measuring.
        client.chat(
            model=settings.ollama_model,
            messages=[{"role": "user", "content": "hi"}],
            options={"num_ctx": 512, "num_predict": 1, "temperature": 0.0},
            keep_alive="5m",
        )
    except Exception as exc:
        return {"available": False, "error": str(exc)}

    results: dict[str, dict] = {}
    for name, prompt in REAL_PROMPTS:
        tools = tools_for_prompt(prompt, all_schemas)
        attempts: list[dict] = []
        for _ in range(runs):
            t0 = time.perf_counter()
            try:
                response = client.chat(
                    model=settings.ollama_model,
                    messages=[
                        {
                            "role": "system",
                            "content": "You are JARVIS, a local Windows computer assistant.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    tools=tools,
                    options={"num_ctx": 8192, "temperature": 0.1, "num_predict": 128},
                    keep_alive="5m",
                )
                wall_ms = (time.perf_counter() - t0) * 1000.0
                attempts.append(
                    {
                        "wall_ms": round(wall_ms, 1),
                        "prompt_eval_count": response.get("prompt_eval_count"),
                        "eval_count": response.get("eval_count"),
                        "prompt_eval_ms": round(
                            (response.get("prompt_eval_duration") or 0) / 1e6, 1
                        ),
                        "load_ms": round((response.get("load_duration") or 0) / 1e6, 1),
                        "tool_calls": [
                            item["function"]["name"]
                            for item in (
                                (response.get("message") or {}).get("tool_calls") or []
                            )
                        ],
                    }
                )
            except Exception as exc:
                attempts.append({"error": f"{type(exc).__name__}: {exc}"})
                break
        walls = [a["wall_ms"] for a in attempts if "wall_ms" in a]
        results[name] = {
            "prompt": prompt,
            "tools_sent": len(tools),
            "tools_bytes": len(json.dumps(tools, ensure_ascii=False)),
            "runs": attempts,
            "median_wall_ms": round(statistics.median(walls), 1) if walls else None,
            "prompt_tokens": attempts[0].get("prompt_eval_count") if attempts else None,
        }
    return {"available": True, "model": settings.ollama_model, "results": results}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    parser.add_argument("--out", default="")
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--ollama-runs", type=int, default=2)
    parser.add_argument("--skip-ollama", action="store_true")
    parser.add_argument("--only", default="all")
    args = parser.parse_args()

    log_path = Path(ROOT) / "logs" / "benchmark.jsonl"
    settings = Settings.load(
        env={
            "TELEGRAM_BOT_TOKEN": "123456:BENCHMARKTOKENabcdefghijklmnopqrstuvwxyz",
            "TELEGRAM_ALLOWED_CHAT_ID": "42",
            "JARVIS_LOG_PATH": str(log_path),
            "JARVIS_LOG_TYPED_TEXT": "0",
            "JARVIS_OLLAMA_TIMEOUT": "180",
            "JARVIS_TOOL_TIMEOUT": "20",
            "JARVIS_MESSAGING_WAIT": "0.3",
            "JARVIS_BROWSER_SEARCH_WAIT": "0.3",
            "JARVIS_ENABLE_PERFORMANCE_LOGGING": "1",
        }
    )
    set_settings(settings)

    report: dict = {
        "label": args.label,
        "python": sys.version.split()[0],
        "model": settings.ollama_model,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    if args.only in ("all", "deterministic"):
        report["deterministic"] = {
            name: run_workflow(name, spec, settings, args.iterations)
            for name, spec in WORKFLOWS.items()
        }
    if args.only in ("all", "components"):
        report["components"] = bench_components(settings)
    if args.only in ("all", "cdp"):
        report["cdp_session"] = bench_cdp(settings)
    if args.only in ("all", "ollama") and not args.skip_ollama:
        report["real_ollama"] = bench_real_ollama(settings, runs=args.ollama_runs)

    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
