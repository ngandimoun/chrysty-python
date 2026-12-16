"""A line on this computer: what `chrysty check` (and the library's tests) talk to instead of chrysty's.

It pairs any code, opens a device's line with the key it gave, answers pings, welcomes a hello with the real limits and
keeps every message, so a check can read what the device said and answer as the real line would. Nothing leaves the
computer, and nothing it hears is kept after it stops. It is not chrysty: no app, no agent, no database.

    line = LocalLine()                 # 127.0.0.1, a free port
    line.url                           # http://127.0.0.1:<port>: give it as CHRYSTY_LINE
    hello = line.next("hello", 30)
    line.send({"t": "do", "id": "check1", "name": "snap", "args": {}, "limit": 10, "by": "check"})
"""

import base64
import hashlib
import json
import os
import queue
import socket
import struct
import threading
import time
import urllib.parse

from . import protocol as p

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _local_origin(origin):
    """A page of this computer (http://127.0.0.1:…, http://localhost:…, http://[::1]:…): chrysty sim's own view."""
    try:
        parts = urllib.parse.urlsplit(origin)
        return parts.scheme in ("http", "https") and parts.hostname in ("127.0.0.1", "localhost", "::1")
    except ValueError:
        return False


def _key():
    """A key shaped like the line's (cdk1.<32 hex>.<43 base64url>), made here: it opens this line only."""
    return "cdk1." + os.urandom(16).hex() + "." + base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


class LocalLine:
    def __init__(self, host="127.0.0.1", port=0, welcome=True, limits=None, keep=True):
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind((host, port))
        self.server.listen(8)
        bound = self.server.getsockname()
        self.url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{bound[1]}"
        self.port = bound[1]
        self.welcome = welcome          # False: hello is kept, never answered (a check answers it itself)
        self.limits = dict(p.DEFAULT_LIMITS, **(limits or {}))
        self.received = queue.Queue()
        self.keep = keep                # False: messages go only to the listeners (nobody reads the queue)
        self.listeners = []             # fn(message) for every message, as it comes, besides the queue
        self.keys = set()
        self.paired = []
        self.opened = []                # (when, hello or None) for each line opened
        self.quiet = False              # True: answer nothing, send nothing (a network gone silent)
        self._quiet_conns = set()       # lines gone quiet one by one (go_quiet): a new line is heard again
        self.conn = None
        self.done = False
        self._lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    # ── What a check uses ──────────────────────────────────────────────────────────────────────────────────────

    def next(self, kind=None, timeout=3.0):
        """The next message of that kind ("hello", "photo", "ping", "closed"…), or None after `timeout` seconds."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                at, message = self.received.get(timeout=min(left, 0.25))
            except queue.Empty:
                continue
            if kind is None or message.get("t") == kind:
                return dict(message, _at=at)

    def drain(self):
        while True:
            try:
                self.received.get_nowait()
            except queue.Empty:
                return

    def send(self, message):
        self._send(self.conn, json.dumps(message))

    def close(self, code, why=None):
        """Closes the device's line as the real line does: a `bye` with its reason, then the close code."""
        conn = self.conn
        if conn is None:
            return
        if why:
            self._send(conn, json.dumps({"t": "bye", "why": why}))
        self._send(conn, struct.pack(">H", code) + (why or "").encode()[:60], opcode=0x8)
        time.sleep(0.05)
        try:
            conn.close()
        except OSError:
            pass

    def go_quiet(self):
        """The device's line goes silent (nothing answered, nothing sent), as a network that stops carrying anything;
        a line it opens after that is heard again."""
        if self.conn is not None:
            self._quiet_conns.add(self.conn)

    def cut(self):
        """The network drops: no close frame, nothing more."""
        conn = self.conn
        if conn is None:
            return
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def stop(self):
        self.done = True
        for item in (self.conn, self.server):
            try:
                if item is not None:
                    item.close()
            except OSError:
                pass

    # ── The server ───────────────────────────────────────────────────────────────────────────────────────────────

    def _accept(self):
        while not self.done:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _answer(self, conn, status, body):
        data = json.dumps(body).encode()
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found"}.get(status, "Error")
        try:
            conn.sendall(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n"
                         f"Connection: close\r\n\r\n".encode() + data)
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def _serve(self, conn):
        data = b""
        try:
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    conn.close()
                    return
                data += chunk
                if len(data) > 65536:
                    conn.close()
                    return
        except OSError:
            return
        head, rest = data.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        path = parts[1] if len(parts) > 1 else "/"
        headers = {line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip() for line in lines[1:] if ":" in line}
        if path in ("/v1/pair", "/v1/reset"):
            length = int(headers.get("content-length", "0") or 0)
            try:
                while len(rest) < length:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    rest += chunk
            except OSError:
                return
            if path == "/v1/reset":
                self._answer(conn, 403, {"error": "not_unit"})
                return
            try:
                body = json.loads(rest.decode() or "{}")
            except ValueError:
                self._answer(conn, 400, {"error": "bad_request"})
                return
            key = _key()
            with self._lock:
                self.keys.add(key)
                self.paired.append({"name": body.get("name"), "lib": body.get("lib"), "about": body.get("about")})
            self._heard((time.monotonic(), {"t": "paired", "name": body.get("name"), "lib": body.get("lib")}))
            self._answer(conn, 200, {"ok": True, "device": key.split(".")[1], "key": key, "name": body.get("name") or "Device",
                                     "line": self.url.replace("http", "ws", 1) + "/v1/line"})
            return
        if path == "/" and headers.get("upgrade", "").lower() != "websocket":
            # As chrysty's line answers its root (`chrysty doctor` reaches for it).
            data = b"chrysty device line\n"
            try:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: " + str(len(data)).encode()
                             + b"\r\nConnection: close\r\n\r\n" + data)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            return
        if path != "/v1/line" or headers.get("upgrade", "").lower() != "websocket":
            self._answer(conn, 404, {"error": "not_found"})
            return
        # A device sends no Origin; a browser always does: a website's page never opens this line (review 2026-12-16).
        origin = headers.get("origin")
        if origin is not None and not _local_origin(origin):
            self._answer(conn, 403, {"error": "other_site"})
            return
        auth = headers.get("authorization", "")
        key = auth[7:] if auth.startswith("Bearer ") else ""
        if not key:
            for proto in headers.get("sec-websocket-protocol", "").split(","):
                proto = proto.strip()
                if proto.startswith("key."):
                    key = proto[4:]
        with self._lock:
            known = key in self.keys
        if not known and not (key.startswith("cdk1.") and len(key.split(".")) == 3):
            self._answer(conn, 401, {"error": "bad_key"})
            return
        accept = base64.b64encode(hashlib.sha1((headers.get("sec-websocket-key", "") + _GUID).encode()).digest()).decode()
        try:
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: {p.SUBPROTOCOL}\r\n\r\n").encode())
        except OSError:
            return
        old = self.conn
        self.conn = conn
        if old is not None and old is not conn:
            self._send(old, json.dumps({"t": "bye", "why": "replaced"}))
            try:
                old.close()
            except OSError:
                pass
        self._heard((time.monotonic(), {"t": "opened", "known": known}))
        buffer = bytearray(rest)
        while not self.done:
            frame = self._frame(buffer)
            if frame is None:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    if self.conn is conn and conn not in self._quiet_conns:
                        self._heard((time.monotonic(), {"t": "closed"}))
                    return
                buffer += chunk
                continue
            opcode, payload = frame
            now = time.monotonic()
            if self.quiet or conn in self._quiet_conns:
                # Nothing is answered, but what the device still says is kept, marked: a check can see when it
                # stopped (`moving` off) and whether its command ended by itself.
                if opcode == 0x1 and payload != p.PING.encode():
                    try:
                        message = json.loads(payload.decode("utf-8", "replace"))
                    except ValueError:
                        message = None
                    if isinstance(message, dict):
                        self._heard((now, dict(message, quiet=True)))
                continue
            if opcode == 0x8:
                code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
                self._heard((now, {"t": "closed", "code": code}))
                try:
                    conn.close()
                except OSError:
                    pass
                return
            if opcode == 0x9:  # a WebSocket ping: pong
                self._send(conn, payload, opcode=0xA)
                continue
            if opcode == 0x2:
                got = p.read_frame(payload)
                header, data = got if got else ({}, b"")
                kind = header.get("t") if isinstance(header, dict) else None
                self._heard((now, {"t": kind or "binary", "header": header, "data": data, "bytes": len(payload),
                                         "headerBytes": len(payload) - len(data) - 4 if got else None}))
                continue
            text = payload.decode("utf-8", "replace")
            if text == p.PING:
                self._send(conn, p.PONG)
                self._heard((now, {"t": "ping"}))
                continue
            try:
                message = json.loads(text)
            except ValueError:
                self._heard((now, {"t": "bad_json", "text": text[:200]}))
                continue
            if not isinstance(message, dict):
                self._heard((now, {"t": "bad_json", "text": text[:200]}))
                continue
            self._heard((now, message))
            if message.get("t") == "hello" and self.welcome:
                self.send_welcome(message)

    def _heard(self, item):
        at, message = item
        for fn in list(self.listeners):
            try:
                fn(dict(message, _at=at))
            except Exception:  # a listener's mistake never stops the line
                pass
        if self.keep:
            self.received.put(item)

    def send_welcome(self, hello):
        self.send({"t": "welcome", "v": p.PROTOCOL_VERSION, "device": "local", "name": str(hello.get("name") or "Device"),
                   "time": int(time.time() * 1000), "limits": dict(self.limits)})

    @staticmethod
    def _frame(buffer):
        if len(buffer) < 2:
            return None
        masked = buffer[1] & 0x80
        size = buffer[1] & 0x7F
        at = 2
        if size == 126:
            if len(buffer) < 4:
                return None
            size = struct.unpack(">H", bytes(buffer[2:4]))[0]
            at = 4
        elif size == 127:
            if len(buffer) < 10:
                return None
            size = struct.unpack(">Q", bytes(buffer[2:10]))[0]
            at = 10
        need = at + (4 if masked else 0) + size
        if len(buffer) < need:
            return None
        if masked:
            mask = buffer[at:at + 4]
            body = buffer[at + 4:need]
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
        else:
            payload = bytes(buffer[at:need])
        opcode = buffer[0] & 0x0F
        del buffer[:need]
        return opcode, payload

    def _send(self, conn, text, opcode=0x1):
        if conn is None or self.quiet or conn in self._quiet_conns:
            return
        data = text.encode() if isinstance(text, str) else bytes(text)
        if len(data) < 126:
            header = bytes([0x80 | opcode, len(data)])
        elif len(data) < 65536:
            header = bytes([0x80 | opcode, 126]) + struct.pack(">H", len(data))
        else:
            header = bytes([0x80 | opcode, 127]) + struct.pack(">Q", len(data))
        try:
            conn.sendall(header + data)
        except OSError:
            pass
