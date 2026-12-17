"""A robot's own MCP server in chrysty (2026-12-15). The owner: MCP only "to benefit chrysty's ease to connect to these
robots, not to connect general AI like GPT and others". So this is chrysty's MCP *client*: it opens the robot's
server, and the server's tools become the device's commands, for chrysty's agents only. Nothing here is an MCP server:
no other AI can come in through it.

    python -m chrysty mcp --run "python rover_server.py" --name Rover --code K7Q-29F       a server this computer starts
    python -m chrysty mcp --url http://rover.local:8000/mcp --name Rover --code K7Q-29F    a server on the robot (HTTP)

  You say                                  The robot
  "@Rover go to the kitchen"               its go_to tool, once, with {"place": "kitchen"}
  "@Rover how much battery?"               its get_battery tool (its server says it only reads: no tap)
  "@Rover drop the box"                    a tool its server marks destructive: chrysty asks its owner first
  "@Rover what do you see?"                a tool that answers with a picture: the picture comes as the device's photo

The marks come from the robot's server (MCP's readOnlyHint and destructiveHint): read only runs without a tap,
destructive waits for its owner's tap, the rest chrysty's AI judges, as for every device; --ask makes a tool wait for
the owner's tap whatever its server says. A tool runs once per command, for goals (go to, pick up, take a photo):
chrysty never steers a robot through MCP. Stop in the app or a lost line cancels the call running, and calls --stop's
tool when given. MCP 2025-11-25 and earlier (with initialize) and 2026-07-28 (without) are both spoken.
"""

import argparse
import base64
import binascii
import http.client
import json
import math
import os
import shlex
import socket
import subprocess
import threading
import time
import urllib.parse

from . import protocol as p
from .device import Device, _print_log

CLASSIC = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")  # with initialize, newest first
STATELESS = "2026-07-28"  # no initialize: every request says its version, capabilities and client
CLIENT = {"name": "chrysty", "version": "1"}
UNSUPPORTED_VERSION = -32022
CALL_SECONDS = 60
OPEN_SECONDS = 15
TOOL_PAGES = 20
ANSWER_CHARS = p.READING_STRING  # the line keeps a command's answer this long
RETRY_SECONDS = 5.0


class McpError(Exception):
    """The server answered with an error, or couldn't be reached."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _clip(text, most):
    text = " ".join(str(text).split())
    return text if len(text) <= most else text[: most - 1] + "…"


class StdioServer:
    """A server this computer starts: one JSON-RPC message a line on its stdin and stdout; its stderr is its log."""

    def __init__(self, command, say=print):
        args = command if os.name == "nt" else shlex.split(command)
        self.say = say
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending = {}
        self._shut = False
        self.closed = threading.Event()  # the server stopped, or chrysty closed it
        self.version_header = None  # (HTTP's; nothing on a pipe)
        threading.Thread(target=self._read, name="chrysty-mcp", daemon=True).start()
        threading.Thread(target=self._log, name="chrysty-mcp-log", daemon=True).start()

    def request(self, message, timeout):
        box = {"done": threading.Event()}
        with self._lock:
            self._pending[message["id"]] = box
        try:
            self._write(message)
            if not box["done"].wait(timeout):
                self.cancel(message["id"], "took too long")
                raise McpError(f"{message['method']}: no answer in {timeout:g} s", "timeout")
        finally:
            with self._lock:
                self._pending.pop(message["id"], None)
        if "gone" in box:
            raise McpError(box["gone"], box.get("code"))
        return box["message"]

    def notify(self, message):
        self._write(message)

    def cancel(self, ident, reason):
        """MCP's cancel for a pipe: a notification; the caller stops waiting at once."""
        try:
            self._write({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": ident, "reason": reason}})
        except McpError:
            pass
        with self._lock:
            box = self._pending.get(ident)
        if box is not None:
            box.update(gone="cancelled", code="cancelled")
            box["done"].set()

    def close(self):
        with self._lock:
            if self._shut:
                return
            self._shut = True
        self.closed.set()
        try:  # MCP's way to end a pipe: close its input, wait, then end it
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(2)
        for pipe in (self.process.stdout, self.process.stderr):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def _write(self, message):
        data = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            with self._send_lock:
                self.process.stdin.write(data)
                self.process.stdin.flush()
        except (OSError, ValueError):
            raise McpError("the robot's server isn't running", "gone") from None

    def _read(self):
        try:
            # A line at most as big as an HTTP answer (8 MB): a longer one comes in pieces that aren't JSON, skipped.
            for line in iter(lambda: self.process.stdout.readline(8_000_000), b""):
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._arrived(message)
        except (OSError, ValueError):
            pass
        finally:
            self.closed.set()
            with self._lock:
                waiting = list(self._pending.values())
            for box in waiting:
                box.setdefault("gone", "the robot's server stopped")
                box["done"].set()

    def _arrived(self, message):
        if "method" in message and "id" in message:  # the server asks: ping is answered, nothing else is offered
            self._answer_server(message)
        elif "id" in message:
            with self._lock:
                box = self._pending.get(message["id"])
            if box is not None and "gone" not in box:
                box["message"] = message
                box["done"].set()

    def _answer_server(self, message):
        answer = {"jsonrpc": "2.0", "id": message["id"]}
        if message.get("method") == "ping":
            answer["result"] = {}
        else:
            answer["error"] = {"code": -32601, "message": "chrysty offers nothing but ping"}
        try:
            self._write(answer)
        except McpError:
            pass

    def _log(self):
        try:
            for line in iter(lambda: self.process.stderr.readline(65536), b""):
                text = line.decode("utf-8", "replace").strip()
                if text:
                    self.say(f"mcp server: {_clip(text, 300)}")
        except (OSError, ValueError):
            pass


class HttpServer:
    """A server on the network, through MCP's Streamable HTTP: one POST a message; a request's answer comes as JSON or
    as an event stream (where the server may ask first: ping is answered)."""

    def __init__(self, url, token=None):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("--url: an http:// or https:// address")
        self.parts = parts
        self.path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self.token = token
        self.session = None
        self.version_header = None
        self.closed = threading.Event()
        self._lock = threading.Lock()
        self._pending = {}  # request id -> its box: a cancel answers it at once

    def request(self, message, timeout):
        """The exchange runs in a thread of its own: a cancel (Stop) answers the caller at once, whatever the
        socket does (on Windows a waiting read doesn't end when its socket is shut)."""
        box = {"done": threading.Event()}
        with self._lock:
            self._pending[message["id"]] = box
        threading.Thread(target=self._exchange, args=(message, timeout, box), name="chrysty-mcp-http", daemon=True).start()
        try:
            if not box["done"].wait(timeout + 1):
                self.cancel(message["id"], "took too long")
                raise McpError(f"{message['method']}: no answer in {timeout:g} s", "timeout")
        finally:
            with self._lock:
                self._pending.pop(message["id"], None)
        if "error" in box:
            raise box["error"]
        return box["message"]

    def _exchange(self, message, timeout, box):
        connection = self._connection(timeout)
        box["connection"] = connection
        try:
            box.setdefault("message", self._answer(connection, message))
        except McpError as error:
            box.setdefault("error", error)
        except (OSError, http.client.HTTPException) as error:
            box.setdefault("error", McpError(f"the robot's server at {self.parts.netloc}: {error}", "gone"))
        finally:
            box["done"].set()
            connection.close()

    def _answer(self, connection, message):
        response = self._post(connection, message)
        if message.get("method") == "initialize" and response.getheader("Mcp-Session-Id"):
            self.session = response.getheader("Mcp-Session-Id")
        kind = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
        if response.status == 404 and self.session and message.get("method") != "initialize":
            raise McpError("the server ended this session", "session_gone")
        if kind == "text/event-stream" and response.status == 200:
            return self._stream(response, message)
        body = response.read(8_000_000)
        try:
            answer = json.loads(body) if body else None
        except ValueError:
            answer = None
        if isinstance(answer, dict) and ("result" in answer or "error" in answer):
            return answer
        raise McpError(f"{message['method']}: HTTP {response.status} from the robot's server", response.status)

    def notify(self, message):
        connection = self._connection(10)
        try:
            response = self._post(connection, message)
            response.read(65536)
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()

    def cancel(self, ident, reason):
        """MCP's cancel (a notification, in a POST of its own); the caller stops waiting at once and the answer's
        stream is closed."""
        with self._lock:
            box = self._pending.get(ident)
        if box is None:
            return
        box.setdefault("error", McpError("cancelled", "cancelled"))
        box["done"].set()
        notice = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": ident, "reason": reason}}
        threading.Thread(target=self.notify, args=(notice,), daemon=True).start()
        sock = getattr(box.get("connection"), "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        self.closed.set()
        if not self.session:
            return
        connection = self._connection(5)
        try:  # MCP: a client ends the session it no longer needs (405: the server keeps them)
            connection.request("DELETE", self.path, headers=self._headers())
            connection.getresponse().read(65536)
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()

    def _connection(self, timeout):
        kind = http.client.HTTPSConnection if self.parts.scheme == "https" else http.client.HTTPConnection
        return kind(self.parts.hostname, self.parts.port, timeout=timeout)

    def _headers(self):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["MCP-Session-Id"] = self.session
        if self.version_header:
            headers["MCP-Protocol-Version"] = self.version_header
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _post(self, connection, message):
        body = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        connection.request("POST", self.path, body=body, headers=self._headers())
        return connection.getresponse()

    def _stream(self, response, message):
        data = []
        while True:
            line = response.readline(1_000_000)
            if not line:
                raise McpError(f"{message['method']}: the robot's server ended its answer early", "gone")
            line = line.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:][1:] if line[5:].startswith(" ") else line[5:])
                continue
            if line or not data:
                continue  # event:, id:, retry:, comments; an empty event
            try:
                event = json.loads("\n".join(data))
            except ValueError:
                event = None
            data = []
            if not isinstance(event, dict):
                continue
            if "method" in event and "id" in event:  # the server asks first: answered in a POST of its own
                answer = {"jsonrpc": "2.0", "id": event["id"]}
                if event.get("method") == "ping":
                    answer["result"] = {}
                else:
                    answer["error"] = {"code": -32601, "message": "chrysty offers nothing but ping"}
                self.notify(answer)
            elif event.get("id") == message["id"] and ("result" in event or "error" in event):
                return event


class McpClient:
    """MCP's client side, as chrysty uses it: open (initialize, else the newest version's discover), list the tools,
    call one, cancel the one running."""

    def __init__(self, transport, say=print):
        self.transport = transport
        self.say = say
        self.version = None
        self.server = {}
        self._next = 0
        self._lock = threading.Lock()
        self._running = None

    def open(self):
        try:
            result = self._request("initialize", {"protocolVersion": CLASSIC[0], "capabilities": {}, "clientInfo": CLIENT},
                                   OPEN_SECONDS, plain=True)
        except McpError as error:
            if error.code in ("gone", "timeout"):
                raise
            return self._discover(error)
        version = result.get("protocolVersion") if isinstance(result, dict) else None
        if version not in CLASSIC:
            raise McpError(f"its server speaks MCP {version!r}, which chrysty doesn't")
        self.version = version
        self.server = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
        self.transport.version_header = version
        self.transport.notify({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def tools(self):
        tools, cursor = [], None
        for _ in range(TOOL_PAGES):
            result = self._request("tools/list", {"cursor": cursor} if cursor else {}, OPEN_SECONDS)
            page = result.get("tools") if isinstance(result, dict) else None
            tools.extend(tool for tool in page or [] if isinstance(tool, dict))
            cursor = result.get("nextCursor") if isinstance(result, dict) else None
            if not isinstance(cursor, str) or not cursor:
                break
        return tools

    def call(self, name, arguments, timeout=CALL_SECONDS, track=True):
        return self._request("tools/call", {"name": name, "arguments": arguments}, timeout, track=track)

    def cancel(self, reason):
        ident = self._running
        if ident is not None:
            self.transport.cancel(ident, reason)

    def close(self):
        self.transport.close()

    def _discover(self, first):
        """No initialize (MCP 2026-07-28 has none): ask which versions it speaks."""
        self.transport.version_header = STATELESS
        try:
            result = self._request("server/discover", {}, OPEN_SECONDS, version=STATELESS)
        except McpError:
            self.transport.version_header = None
            raise first from None
        supported = result.get("supportedVersions") if isinstance(result, dict) else None
        if not isinstance(supported, list) or STATELESS not in supported:
            self.transport.version_header = None
            raise McpError(f"its server speaks MCP {supported!r}, which chrysty doesn't")
        self.version = STATELESS
        meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
        info = meta.get("io.modelcontextprotocol/serverInfo")
        self.server = info if isinstance(info, dict) else {}
        return self

    def _request(self, method, params, timeout, plain=False, version=None, track=False, again=True):
        version = version or (None if plain else self.version)
        if version == STATELESS:
            params = {**params, "_meta": {"io.modelcontextprotocol/protocolVersion": STATELESS,
                                          "io.modelcontextprotocol/clientInfo": CLIENT,
                                          "io.modelcontextprotocol/clientCapabilities": {}}}
        with self._lock:
            self._next += 1
            ident = self._next
            if track:
                self._running = ident
        try:
            answer = self.transport.request({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}, timeout)
        except McpError as error:
            if error.code == "session_gone" and again:  # MCP: a new session, from a new initialize
                self.transport.session = None
                self.open()
                return self._request(method, params, timeout, track=track, again=False)
            raise
        finally:
            if track:
                with self._lock:
                    if self._running == ident:
                        self._running = None
        if "error" in answer:
            error = answer["error"] if isinstance(answer["error"], dict) else {}
            raise McpError(_clip(error.get("message") or "refused", 180), error.get("code"))
        result = answer.get("result")
        if not isinstance(result, dict):
            raise McpError(f"{method}: an answer chrysty can't read")
        if result.get("resultType", "complete") != "complete":
            raise McpError("its server asks for more, which chrysty can't give here")
        return result


def _command_name(name, taken):
    """A tool's (or a value's) name as a device's: small letters, digits and _, starting with a letter, unique."""
    base = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in str(name).lower())
    base = "_".join(part for part in base.split("_") if part)
    if not base or not base[0].isalpha():
        base = f"t_{base}".rstrip("_")
    base = base[:32]
    name, number = base, 2
    while name in taken or not p.is_command_name(name):
        suffix = f"_{number}"
        name, number = base[: 32 - len(suffix)] + suffix, number + 1
    taken.add(name)
    return name


def _number(value, arg):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{arg}: a number") from None
    if not math.isfinite(number):
        raise ValueError(f"{arg}: a number")
    return number


def _typed(value, schema, arg):
    """A value from chrysty (text or a number) as the tool's schema wants it."""
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((one for one in kind if one != "null"), None)
    if kind == "integer":
        number = _number(value, arg)
        if not number.is_integer():
            raise ValueError(f"{arg}: a whole number")
        value = int(number)
    elif kind == "number":
        value = _number(value, arg)
    elif kind == "boolean":
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            value = value.strip().lower() == "true"
        elif value in (0, 1) and not isinstance(value, float):
            value = bool(value)
        if not isinstance(value, bool):
            raise ValueError(f"{arg}: true or false")
    elif kind == "string":
        value = str(value)
    elif kind in ("array", "object"):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                raise ValueError(f"{arg}: JSON") from None
        if not isinstance(value, list if kind == "array" else dict):
            raise ValueError(f"{arg}: a{'n array' if kind == 'array' else 'n object'}")
    enum = schema.get("enum")
    if isinstance(enum, list) and enum and value not in enum:
        raise ValueError(_clip(f"{arg}: one of {', '.join(str(one) for one in enum)}", 190))
    return value


def _about(tool, args):
    """What the agent reads of a tool: its description, then each value it takes."""
    annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    text = str(tool.get("description") or tool.get("title") or annotations.get("title") or tool.get("name") or "")
    parts = []
    for arg, (_, schema, needed) in args.items():
        said = str(schema.get("description") or schema.get("type") or "").strip()
        enum = schema.get("enum")
        if isinstance(enum, list) and enum:
            said = (said + ", " if said else "") + "one of " + ", ".join(str(one) for one in enum[:12])
        parts.append(f"{arg}{'' if needed else ' (optional)'}" + (f": {said}" if said else ""))
    if parts:
        text = f"{text.rstrip('.')}. " + "; ".join(parts)
    return _clip(text, p.ABOUT_CHARS)


class Robot:
    """The server's tools as one device's commands, its readings polled, Stop as MCP's cancel (and --stop's tool)."""

    def __init__(self, device, client, say=print, ask=(), only=None, stop_tool=None, limit=CALL_SECONDS):
        self.device, self.client, self.say = device, client, say
        self.ask, self.only, self.stop_tool, self.limit = set(ask), (set(only) if only else None), stop_tool, limit
        self.commands = {}  # command name -> tool name
        self.readings = []  # (reading name, tool name)
        device.on_stop(self.halt)

    def offer(self, tools):
        taken = set()
        for tool in tools:
            name = tool.get("name")
            if not isinstance(name, str) or not name or (self.only is not None and name not in self.only):
                continue
            if len(self.commands) >= p.COMMANDS:
                self.say(f"mcp: more than {p.COMMANDS} tools; offered the first {p.COMMANDS} (--only picks)")
                break
            schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
            properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            required = [prop for prop in schema.get("required") or [] if prop in properties]
            if len(required) > p.ARGS:
                self.say(f"mcp: {name} needs more than {p.ARGS} values: left out")
                continue
            order = (required + [prop for prop in properties if prop not in required])[: p.ARGS]
            used, args = set(), {}
            for prop in order:
                args[_command_name(prop, used)] = (prop, properties[prop] if isinstance(properties[prop], dict) else {},
                                                   prop in required)
            annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
            reads = annotations.get("readOnlyHint") is True
            if name in self.ask:
                risky = True
            elif reads:
                risky = False
            elif annotations.get("destructiveHint") is True:
                risky = True
            else:
                risky = None  # chrysty's AI judges, as for every command not marked
            command = _command_name(name, taken)
            # A shared name (snap, say, go_to, dock) means the same on every device, whether it moves included.
            shared = p.SHARED_COMMANDS.get(command)
            moves = shared["moves"] if shared else not reads
            self.device.command(command, about=_about(tool, args), risky=risky, moves=moves, limit=self.limit,
                                args=list(args))(self._runner(name, args))
            self.commands[command] = name
        return self.commands

    def reading(self, name, tool, unit=""):
        self.device.declare_reading(name, unit=unit, about=f"from its {tool} tool")
        self.readings.append((name, tool))

    def read(self):
        """Each reading's tool once (its server should mark it read only)."""
        for name, tool in self.readings:
            try:
                result = self.client.call(tool, {}, timeout=15, track=False)
            except McpError as error:
                self.say(f"mcp: {tool}: {error}")
                continue
            value = _reading_of(result)
            if value is not None:
                self.device.reading(name, value)

    def halt(self, why=None):
        """Stop in the app, a lost line, a command past its time: the call running is cancelled; --stop's tool runs."""
        self.client.cancel("stopped in chrysty")
        if self.stop_tool:
            threading.Thread(target=self._stop_call, daemon=True).start()

    def _stop_call(self):
        try:
            self.client.call(self.stop_tool, {}, timeout=10, track=False)
        except McpError as error:
            self.say(f"mcp: {self.stop_tool}: {error}")

    def _runner(self, tool, args):
        def run(**values):
            arguments = {}
            for arg, (prop, schema, needed) in args.items():
                value = values.get(arg)
                if value is None or value == "":
                    if needed:
                        raise ValueError(f"{arg}: needed")
                    continue
                arguments[prop] = _typed(value, schema, arg)
            return self._call(tool, arguments)

        return run

    def _call(self, tool, arguments):
        try:
            result = self.client.call(tool, arguments, timeout=self.limit)
        except McpError as error:
            if self.device.stopping.is_set() or error.code == "cancelled":
                return None
            raise RuntimeError(str(error)) from None
        texts, photos = [], 0
        for item in result.get("content") or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
            elif kind == "image" and isinstance(item.get("data"), str):
                try:
                    picture = base64.b64decode(item["data"], validate=True)
                except (ValueError, binascii.Error):
                    continue
                photos += 1 if self.device.photo(picture, force=True) else 0
            elif kind == "resource_link":
                texts.append(str(item.get("name") or item.get("uri") or ""))
        text = " ".join(" ".join(texts).split())
        if not text and "structuredContent" in result:
            text = json.dumps(result["structuredContent"], ensure_ascii=False, separators=(",", ":"))
        if result.get("isError") is True:
            raise RuntimeError(_clip(text or "its server says it failed", 180))
        if photos:
            text = f"{text} (a photo)".strip() if photos == 1 else f"{text} ({photos} photos)".strip()
        number = _plain_number(text)
        return number if number is not None else _clip(text or "done", ANSWER_CHARS)


def _plain_number(text):
    """A text that is only a number ("77", "-3.5"), as that number: the line keeps it as one. "007" stays a text."""
    body = text[1:] if text.startswith("-") else text
    whole, dot, part = body.partition(".")
    if not whole.isascii() or not whole.isdigit() or (len(whole) > 1 and whole.startswith("0")) or len(body) > 15:
        return None
    if dot and (not part.isascii() or not part.isdigit()):
        return None
    return float(text) if dot else int(text)


def _reading_of(result):
    """A reading from a tool's answer: its structured value when it is one number, word or yes/no, else its text (a
    number when it is one)."""
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and len(structured) == 1:
        structured = next(iter(structured.values()))
    if isinstance(structured, bool) or (isinstance(structured, (int, float)) and math.isfinite(structured)):
        return structured
    if isinstance(structured, str):
        return _clip(structured, p.READING_STRING)
    text = " ".join(item["text"] for item in result.get("content") or []
                    if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)).strip()
    if not text or result.get("isError") is True:
        return None
    try:
        number = float(text)
        return number if math.isfinite(number) else None
    except ValueError:
        return _clip(text, p.READING_STRING)


def _connect(args, token, say):
    transport = StdioServer(args.run, say) if args.run else HttpServer(args.url, token)
    client = McpClient(transport, say)
    try:
        client.open()
        return client, client.tools()
    except Exception:
        client.close()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty mcp",
                                     description="A robot's own MCP server in chrysty: its tools become the device's commands.")
    parser.add_argument("--run", help="the robot's MCP server program, started on this computer (stdio)")
    parser.add_argument("--url", help="the robot's MCP server address (Streamable HTTP)")
    parser.add_argument("--token-env", help="an environment variable with a token its server wants (sent as Bearer)")
    parser.add_argument("--ask", nargs="+", default=[], metavar="TOOL", help="tools that always wait for the owner's tap")
    parser.add_argument("--only", nargs="+", metavar="TOOL", help="offer only these tools")
    parser.add_argument("--stop", metavar="TOOL", help="a tool to call when someone presses Stop or the line drops")
    parser.add_argument("--reading", nargs="+", action="append", default=[], metavar="NAME TOOL [UNIT]",
                        help="a reading from a tool that only reads, asked every --every seconds")
    parser.add_argument("--every", type=float, default=30.0, help="seconds between two readings")
    parser.add_argument("--limit", type=int, default=CALL_SECONDS, help="seconds a tool may take")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Robot")
    parser.add_argument("--about", help="what it is, for its agent and people (default: its server's name)")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    if bool(args.run) == bool(args.url):
        parser.error("give the robot's server: --run (a program here) or --url (an address)")
    for reading in args.reading:
        if len(reading) not in (2, 3) or not p.is_reading_name(reading[0]):
            parser.error("--reading NAME TOOL [UNIT]: a name of small letters, digits and _, then the tool")
    token = None
    if args.token_env:
        token = os.environ.get(args.token_env) or None
        if not token:
            return f"mcp: {args.token_env} is empty"

    if args.machine:
        def say(text):
            print(f"@{int(time.time() * 1000)} {text}", flush=True)
    else:
        say = _print_log
    where = args.run or args.url
    while True:  # the robot's server answers first: its tools go in the device's hello
        try:
            client, tools = _connect(args, token, say)
            break
        except (McpError, OSError, ValueError) as error:
            if isinstance(error, ValueError) and args.url:
                return f"mcp: {error}"
            say(f"mcp: the robot's server ({where}): {error}; trying again in {RETRY_SECONDS:g} s")
            time.sleep(RETRY_SECONDS)
    title = str(client.server.get("title") or client.server.get("name") or "a robot")
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, log=say,
                    about=_clip(args.about or f"{title}, through its MCP server", 200))
    robot = Robot(device, client, say, ask=args.ask, only=args.only, stop_tool=args.stop, limit=args.limit)
    offered = robot.offer(tools)
    for reading in args.reading:
        robot.reading(reading[0], reading[1], reading[2] if len(reading) == 3 else "")
    say(f"mcp: {title} (MCP {client.version}): {', '.join(offered) or 'no tools'}")
    device.start()
    try:
        read_at = 0.0
        while not device._closed.is_set():
            if client.transport.closed.is_set() and args.run:
                say("mcp: the robot's server stopped")
                break
            if robot.readings and time.monotonic() - read_at >= args.every:
                read_at = time.monotonic()
                robot.read()
            device._closed.wait(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        device.close(wait=3.0)
        client.close()
    return 0
