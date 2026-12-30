"""Minimal Chrome DevTools Protocol (CDP) client implemented with the standard library.

The project has no browser automation dependency and Python 3.14 support for heavy
drivers is not guaranteed, so this module speaks the two protocols CDP needs:

* HTTP JSON endpoints on ``127.0.0.1`` (``/json/version``, ``/json/list``,
  ``/json/new``, ``/json/close/<id>``, ``/json/activate/<id>``),
* the WebSocket framing for the per-tab debugger endpoint (text frames, ping/pong,
  close and fragmented messages; client-to-server frames are masked as required).

Only localhost is ever contacted. Nothing here can connect to a remote host because
the manager always builds ``http://127.0.0.1:<port>`` URLs.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from jarvis.core.errors import ToolExecutionError
from jarvis.core.logger import get_logger

log = get_logger()


class BrowserError(ToolExecutionError):
    code = "browser_error"


class BrowserUnavailable(BrowserError):
    code = "browser_unavailable"


class CDPCommandError(BrowserError):
    code = "cdp_error"


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# One opener (no proxy, localhost only) reused for every local CDP HTTP call.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(
    port: int,
    path: str,
    *,
    method: str = "GET",
    timeout_s: float = 2.0,
    expect_json: bool = True,
) -> Any:
    """Call a local CDP HTTP endpoint. Never uses a proxy and never leaves localhost.

    Some endpoints (``/json/close/<id>``, ``/json/activate/<id>``) answer with a short
    plain-text line such as "Target is closing", not JSON. Pass ``expect_json=False``
    for those.
    """

    url = f"http://127.0.0.1:{int(port)}{path}"
    request = urllib.request.Request(url, method=method)
    try:
        with _OPENER.open(request, timeout=timeout_s) as response:
            body = response.read().decode("utf-8", "replace")
    except Exception as exc:
        raise BrowserUnavailable(f"browser debug endpoint not reachable: {exc}") from exc
    if not expect_json:
        return body.strip() or None
    if not body.strip():
        return None
    try:
        return json.loads(body)
    except ValueError as exc:
        raise CDPCommandError(f"browser returned invalid JSON: {exc}") from exc


class WebSocket:
    """Very small RFC 6455 client sufficient for CDP text messages."""

    def __init__(self, url: str, *, timeout_s: float = 5.0) -> None:
        parsed = urlsplit(url)
        if parsed.scheme != "ws":
            raise BrowserUnavailable(f"unsupported websocket scheme: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise BrowserUnavailable("refusing to connect to a non-local debugger endpoint")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        try:
            self._sock = socket.create_connection((host, port), timeout=timeout_s)
        except OSError as exc:
            raise BrowserUnavailable(f"could not connect to browser debugger: {exc}") from exc
        self._buffer = b""
        self._closed = False

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            self._sock.sendall(request.encode("ascii"))
            header = self._read_until(b"\r\n\r\n")
        except Exception as exc:
            self.close()
            raise BrowserUnavailable(f"websocket handshake failed: {exc}") from exc

        text = header.decode("latin-1", "replace")
        if " 101 " not in text.split("\r\n", 1)[0]:
            self.close()
            raise BrowserUnavailable("browser refused the debugger websocket handshake")

    # -- low level --------------------------------------------------------
    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed during handshake")
            self._buffer += chunk
        index = self._buffer.index(marker) + len(marker)
        data, self._buffer = self._buffer[:index], self._buffer[index:]
        return data

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self._sock.recv(max(4096, count - len(self._buffer)))
            if not chunk:
                raise ConnectionError("browser websocket closed")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def settimeout(self, timeout_s: float) -> None:
        self._sock.settimeout(timeout_s)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        mask_bit = 0x80  # client frames must be masked
        if length < 126:
            header.append(mask_bit | length)
        elif length < 65536:
            header.append(mask_bit | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(mask_bit | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _pong(self, payload: bytes) -> None:
        try:
            self._send_frame(0xA, payload)
        except Exception:
            pass

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            first, second = self._recv_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))

            if opcode == 0x9:  # ping
                self._pong(payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                self._closed = True
                raise ConnectionError("browser websocket closed")
            if opcode in (0x1, 0x2):
                fragments = [payload]
            elif opcode == 0x0 and fragments:
                fragments.append(payload)
            else:
                continue

            if fin:
                return b"".join(fragments).decode("utf-8", "replace")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


class CDPSession:
    """One request/response session with a single browser target."""

    def __init__(self, ws_url: str, *, timeout_s: float = 10.0) -> None:
        self._ws = WebSocket(ws_url, timeout_s=timeout_s)
        self._next_id = 0
        self._default_timeout = timeout_s

    def __enter__(self) -> "CDPSession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        self._ws.close()

    def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        self._ws.settimeout(timeout_s or self._default_timeout)
        self._next_id += 1
        command_id = self._next_id
        payload = {"id": command_id, "method": method, "params": params or {}}
        try:
            self._ws.send_text(json.dumps(payload))
            while True:
                message = json.loads(self._ws.recv_text())
                if message.get("id") != command_id:
                    continue  # event; not needed for request/response calls
                if "error" in message:
                    error = message.get("error") or {}
                    raise CDPCommandError(
                        f"{method} failed: {error.get('message') or error}",
                        code="cdp_error",
                    )
                return message.get("result") or {}
        except CDPCommandError:
            raise
        except socket.timeout as exc:
            raise CDPCommandError(
                f"{method} timed out after {timeout_s or self._default_timeout:.1f}s",
                code="timeout",
            ) from exc
        except Exception as exc:
            raise BrowserUnavailable(f"browser debugger connection failed: {exc}") from exc
