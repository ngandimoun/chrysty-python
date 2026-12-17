"""A small WebSocket client (RFC 6455) on the standard library: nothing to install on a Raspberry Pi or a Jetson.

One reader (the library's line thread) and any number of senders (a lock keeps their frames whole).
"""

import base64
import hashlib
import os
import select
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlsplit

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA

# A TLS connection read by one thread while another sends on it can say "not now" to either (Windows: WinError 10035,
# a BlockingIOError; elsewhere EAGAIN; or ssl's want-read/want-write): nothing is wrong, it is tried again. The
# simulation tests of 2026-12-17 saw the line drop for 6 s on it, each time a reading was sent while the line was read.
NOT_NOW = (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError)
NOT_NOW_SEND = 0.5  # seconds a frame is given again at most, after a "not now"


class HandshakeError(Exception):
    """The line answered the upgrade with something else than 101 (401: a wrong key, 429: too many tries)."""

    def __init__(self, status, body=""):
        super().__init__(f"the line answered {status}")
        self.status = status
        self.body = body


class Closed(Exception):
    """The line closed: its code and reason (devices/PROTOCOL.md, close codes)."""

    def __init__(self, code=1006, reason=""):
        super().__init__(f"closed {code} {reason}".strip())
        self.code = code
        self.reason = reason


class WebSocket:
    def __init__(self, url, headers=None, subprotocols=None, timeout=5.0):
        parts = urlsplit(url)
        secure = parts.scheme in ("wss", "https")
        host = parts.hostname or "localhost"
        port = parts.port or (443 if secure else 80)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if secure:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            key = base64.b64encode(os.urandom(16)).decode()
            lines = [
                f"GET {path} HTTP/1.1",
                f"Host: {host}" + (f":{parts.port}" if parts.port else ""),
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
            ]
            if subprotocols:
                lines.append("Sec-WebSocket-Protocol: " + ", ".join(subprotocols))
            for name, value in (headers or {}).items():
                lines.append(f"{name}: {value}")
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            head, rest = self._read_head(sock, time.monotonic() + timeout)
            status_line, *header_lines = head.split("\r\n")
            status = int(status_line.split(" ")[1]) if len(status_line.split(" ")) > 1 else 0
            answered = {}
            for line in header_lines:
                if ":" in line:
                    name, value = line.split(":", 1)
                    answered[name.strip().lower()] = value.strip()
            if status != 101:
                raise HandshakeError(status, self._read_body(sock, rest, answered))
            expected = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
            if answered.get("sec-websocket-accept") != expected:
                raise HandshakeError(status, "bad accept")
        except BaseException:
            sock.close()
            raise
        sock.settimeout(None)
        self.sock = sock
        self.tls = secure
        self.buffer = bytearray(rest)
        self.protocol = answered.get("sec-websocket-protocol", "")
        self.lock = threading.Lock()
        self.closed = False
        self.why = ""  # why it was dropped from this side (a send that failed), for the reader
        self._parts = []
        self._part_op = None

    @staticmethod
    def _read_head(sock, deadline):
        data = b""
        while b"\r\n\r\n" not in data:
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout("no answer to the upgrade")
            sock.settimeout(left)
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("the line closed during the upgrade")
            data += chunk
            if len(data) > 16_384:
                raise HandshakeError(0, "answer too long")
        head, rest = data.split(b"\r\n\r\n", 1)
        return head.decode("latin-1"), rest

    @staticmethod
    def _read_body(sock, rest, headers):
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            length = 0
        body = bytes(rest)
        sock.settimeout(2)
        try:
            while len(body) < min(length, 4096):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                body += chunk
        except OSError:
            pass
        return body[:4096].decode("utf-8", "replace")

    # ── Sending ──────────────────────────────────────────────────────────────────────────────────────────────────

    def _send(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65_536:
            header.append(0x80 | 126)
            header += struct.pack(">H", size)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", size)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)) if size < 4096 else _mask_fast(payload, mask)
        frame = bytes(header) + masked
        with self.lock:
            if self.closed:
                raise Closed(1006, self.why or "closed")
            try:
                self._send_all(frame)
            except OSError as error:
                # Part of the frame may be out already, and the line can't read anything after half a frame: the
                # connection is dropped, so the line opens again, rather than every later frame arriving garbled.
                self.why = f"a send failed ({error})"
                self.abort()
                raise Closed(1006, self.why) from error

    def _send_all(self, frame):
        """The whole frame. A TLS connection that says "not now" is given the same frame again once it can take it
        (what TLS asks for: its record may be half written), for NOT_NOW_SEND seconds at most."""
        deadline = time.monotonic() + NOT_NOW_SEND
        while True:
            try:
                self.sock.sendall(frame)
                return
            except NOT_NOW:
                if not self.tls or time.monotonic() >= deadline:
                    raise
            select.select([], [self.sock], [], max(0.0, min(0.05, deadline - time.monotonic())))

    def send_text(self, text):
        self._send(OP_TEXT, text.encode("utf-8"))

    def send_binary(self, data):
        self._send(OP_BINARY, bytes(data))

    def close(self, code=1000, reason=""):
        if self.closed:
            return
        try:
            self._send(OP_CLOSE, struct.pack(">H", code) + reason.encode()[:120])
        except (OSError, Closed):
            pass
        self.abort()

    def abort(self):
        """Drops the connection without waiting (a line that went quiet)."""
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    # ── Receiving ────────────────────────────────────────────────────────────────────────────────────────────────

    def _frame(self):
        """A whole frame from the buffer, or None when more bytes are needed."""
        data = self.buffer
        if len(data) < 2:
            return None
        fin = data[0] & 0x80
        opcode = data[0] & 0x0F
        masked = data[1] & 0x80
        size = data[1] & 0x7F
        at = 2
        if size == 126:
            if len(data) < 4:
                return None
            size = struct.unpack(">H", data[2:4])[0]
            at = 4
        elif size == 127:
            if len(data) < 10:
                return None
            size = struct.unpack(">Q", data[2:10])[0]
            at = 10
        mask = b""
        if masked:
            if len(data) < at + 4:
                return None
            mask = data[at:at + 4]
            at += 4
        if len(data) < at + size:
            return None
        payload = bytes(data[at:at + size])
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        del data[:at + size]
        return bool(fin), opcode, payload

    def recv(self, timeout):
        """The next message as (opcode, payload), "" for a control frame (still news), or None after `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            frame = self._frame()
            if frame is not None:
                fin, opcode, payload = frame
                if opcode == OP_PING:
                    try:
                        self._send(OP_PONG, payload)
                    except (OSError, Closed):
                        pass
                    return ""
                if opcode == OP_PONG:
                    return ""
                if opcode == OP_CLOSE:
                    code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005
                    reason = payload[2:].decode("utf-8", "replace")
                    try:
                        self._send(OP_CLOSE, payload[:2])
                    except (OSError, Closed):
                        pass
                    self.abort()
                    raise Closed(code, reason)
                if opcode in (OP_TEXT, OP_BINARY) and not fin:
                    self._part_op, self._parts = opcode, [payload]
                    continue
                if opcode == OP_CONT:
                    self._parts.append(payload)
                    if not fin:
                        continue
                    opcode, payload = self._part_op, b"".join(self._parts)
                    self._parts, self._part_op = [], None
                return opcode, payload
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            if self.closed and self.why:  # dropped by a send that failed, from another thread
                raise Closed(1006, self.why)
            try:
                self.sock.settimeout(left)
                chunk = self.sock.recv(65_536)
            except socket.timeout:
                return None
            except NOT_NOW:  # "not now" (another thread was sending): nothing is wrong, it reads again
                try:
                    select.select([self.sock], [], [], min(left, 0.01))
                except (OSError, ValueError):
                    pass
                continue
            except OSError as error:
                self.closed = True
                raise Closed(1006, self.why or str(error)) from error
            if not chunk:
                self.closed = True
                raise Closed(1006, self.why or "connection lost")
            self.buffer += chunk


def _mask_fast(payload, mask):
    """Masks a big frame (a photo) without a Python loop per byte."""
    size = len(payload)
    repeated = (mask * (size // 4 + 1))[:size]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")).to_bytes(size, "big")
