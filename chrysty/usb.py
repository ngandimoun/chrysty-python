"""python -m chrysty usb --port COM5 --code K7Q-29F

A board plugged in by USB, with no network of its own, on its line through this computer (devices/PROTOCOL.md,
"Over USB"). The board speaks the line's own messages, one a line (the Arduino library's `beginSerial(Serial)`);
this computer pairs it with the code, keeps its key, opens its line and passes every message through as it is.

It never answers the board's pings itself: the pongs come from the line, so the board's 2-second stop covers the
cable, this computer and the network together. Pulling the cable, closing this program or losing the network all
stop a board that moves within 2 seconds.

    python -m chrysty usb --port COM5 --code K7Q-29F        the board on COM5 (Windows), /dev/ttyUSB0 (Linux)…
    python -m chrysty usb --tcp 127.0.0.1:5555              a board in an emulator that serves its serial port on TCP
    python -m chrysty usb --port rfc2217://bench-pi:4000    a board on a serial port shared on the network (ser2net)
    python -m chrysty usb --command "firmware.exe"          a program that speaks as a board on its stdin and stdout

--port needs pyserial (pip install pyserial); --tcp and --command need nothing more than Python.
"""

import argparse
import base64
import binascii
import collections
import itertools
import json
import os
import queue
import random
import shlex
import socket
import subprocess
import sys
import threading
import time

from . import protocol as p
from .device import DEFAULT_LINE, LIB, PairError, _BYE_CLOSE, _print_log, _slug, home, load_or_pair
from .ws import Closed, HandshakeError, WebSocket

LINE_MAX = 1 << 20  # one line from the board: a 512 KiB photo is about 700 KiB of base64
LINE_LOST = json.dumps({"t": "bye", "why": "line_lost"})
ASK_HELLO = json.dumps({"t": "hello?"})


class NeedsPyserial(Exception):
    """--port reads a serial port with pyserial, which isn't on this computer."""


# ── The board's end ────────────────────────────────────────────────────────────────────────────────────────────────


class SerialPort:
    """A serial port (a USB cable): pyserial. Also one of pyserial's addresses: rfc2217://host:port (a serial port
    shared on the network: ser2net's telnet mode, a network serial adapter), socket://host:port (as --tcp)."""

    def __init__(self, name, baud=115200):
        try:
            import serial  # pyserial: the package on PyPI, never this module
        except ImportError:
            raise NeedsPyserial("--port needs pyserial: pip install pyserial") from None
        self.where = name
        options = {"baudrate": baud, "timeout": 0.05}
        if not name.lower().startswith("rfc2217://"):
            options["write_timeout"] = 5  # pyserial's rfc2217 has none (it refuses to open with one)
        self._port = serial.serial_for_url(name, **options)
        # socket://'s in_waiting says only whether something waits (0 or 1): a byte a read, 32 KB a second.
        self._whole = type(self._port).__module__ == "serial.urlhandler.protocol_socket"

    def read(self):
        if not self._whole:
            return self._port.read(max(1, self._port.in_waiting))
        first = self._port.read(1)  # waits 50 ms at most
        if not first:
            return first
        self._port.timeout = 0  # then everything that came with it, at once
        try:
            return first + self._port.read(65536)
        finally:
            self._port.timeout = 0.05

    def write(self, data):
        self._port.write(data)

    def close(self):
        self._port.close()


class TcpPort:
    """A serial port served on TCP (an emulator's: QEMU's `-serial tcp::5555,server`)."""

    def __init__(self, host, port):
        self.where = f"{host}:{port}"
        self._sock = socket.create_connection((host, port), timeout=5)
        self._sock.settimeout(0.05)
        self._lock = threading.Lock()

    def read(self):
        try:
            data = self._sock.recv(65536)
        except socket.timeout:
            return b""
        if not data:
            raise EOFError("closed")
        return data

    def write(self, data):
        with self._lock:
            self._sock.settimeout(5)
            try:
                self._sock.sendall(data)
            finally:
                self._sock.settimeout(0.05)

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


class CommandPort:
    """A program that speaks as a board on its stdin and stdout (a simulator, a test)."""

    ends = True  # when it ends, the bridge ends

    def __init__(self, command):
        self.where = command if isinstance(command, str) else " ".join(command)
        if isinstance(command, str) and os.name != "nt":
            command = shlex.split(command)
        self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)

    def read(self):
        data = os.read(self._process.stdout.fileno(), 65536)
        if not data:
            raise EOFError("the program ended")
        return data

    def write(self, data):
        self._process.stdin.write(data)
        self._process.stdin.flush()

    def close(self):
        if self._process.poll() is None:
            self._process.kill()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


# ── The bridge ─────────────────────────────────────────────────────────────────────────────────────────────────────


class _Session:
    def __init__(self, number):
        self.number = number
        self.out = queue.Queue()  # what goes to the line: str (text), bytes (binary), None (close)
        self.open = False
        self.welcomed = False
        self.hello = None  # the hello it was opened with
        self.heard = time.monotonic()


class UsbBridge:
    """The board's messages to its line and back, over a port: `SerialPort`, `TcpPort`, `CommandPort` or one alike."""

    board_quiet = 20.0  # no line from the board for this long: its line closes until the board speaks again
    line_quiet = 20.0  # no message from the line for this long (the board pings every 5 s at most): opened again
    port_retry = 2.0  # a port that went away is opened again this often (the cable plugged back in)
    hello_hint = 15.0  # no hello this long after the board's first line: say what the board needs

    def __init__(self, open_port, code=None, line=None, key_file=None, log=None):
        self.open_port = open_port
        self.code = code or os.environ.get("CHRYSTY_CODE") or None
        self.line = (line or os.environ.get("CHRYSTY_LINE") or DEFAULT_LINE).rstrip("/")
        self.key_file = key_file
        self.failure = None
        self.device_id = None
        self._log = log or _print_log
        self._events = queue.Queue()
        self._numbers = itertools.count(1)
        self._done = threading.Event()
        self._port = None
        self._port_number = 0
        self._port_retry_at = 0.0
        self._port_failed_said = False
        self._ends_with_port = False
        self._hello = None  # the board's newest hello (its text)
        self._hello_message = {}
        self._board_heard = 0.0
        self._first_line_at = None
        self._hint_said = False
        self._session = None
        self._next_try = 0.0
        self._backoff = 0.5
        self._held = collections.deque(maxlen=30)  # the board's events that came while no line was open
        self.exit_code = 0

    # ── Running ──────────────────────────────────────────────────────────────────────────────────────────────────

    def run(self):
        """Until the board's program ends (--command), Ctrl+C or a refusal for good. Returns the exit code."""
        try:
            self._open()
            while not self._done.is_set():
                try:
                    event = self._events.get(timeout=0.05)
                except queue.Empty:
                    event = None
                if event:
                    self._handle(event)
                if not self._done.is_set():
                    self._tick()
        except KeyboardInterrupt:
            pass
        finally:
            self._end_session(tell_board=True)
            self._close_port()
        return 2 if self.failure else self.exit_code

    def stop(self):
        self._done.set()

    def _fail(self, why):
        self.failure = why
        self._log(f"stopped for good: {why}")
        self._done.set()

    # ── The port ─────────────────────────────────────────────────────────────────────────────────────────────────

    def _open(self):
        try:
            port = self.open_port()
        except NeedsPyserial:
            raise
        except (OSError, ValueError, EOFError) as error:
            if not self._port_failed_said:
                self._log(f"board: can't open its port ({error}), trying again every {self.port_retry:g} s")
                self._port_failed_said = True
            self._port_retry_at = time.monotonic() + self.port_retry
            return
        self._port = port
        self._ends_with_port = getattr(port, "ends", False)
        self._port_failed_said = False
        # A port opened again may hold another board, or the same one just reset (an ESP32 prints its boot lines,
        # then says hello by itself): its line waits for the hello it says now, never the one from before.
        self._hello = None
        self._first_line_at = None
        self._hint_said = False
        self._port_number += 1
        self._log(f"board: on {getattr(port, 'where', 'its port')}")
        threading.Thread(target=self._read_port, args=(port, self._port_number), daemon=True).start()
        self._to_board(ASK_HELLO)

    def _close_port(self):
        port, self._port = self._port, None
        if port:
            try:
                port.close()
            except OSError:
                pass

    def _read_port(self, port, number):
        buffer = bytearray()
        dropping = False
        try:
            while not self._done.is_set():
                data = port.read()
                if not data:
                    continue
                buffer += data
                while True:
                    at = buffer.find(b"\n")
                    if at < 0:
                        break
                    line = bytes(buffer[:at])
                    del buffer[:at + 1]
                    if dropping:
                        dropping = False
                        continue
                    self._events.put(("board", number, line))
                if len(buffer) > LINE_MAX:
                    buffer.clear()
                    if not dropping:
                        dropping = True
                        self._events.put(("too_long", number))
        except (EOFError, OSError, ValueError) as error:
            self._events.put(("gone", number, str(error) or type(error).__name__))

    def _to_board(self, text):
        port = self._port
        if not port:
            return
        try:
            port.write(b"\n" + text.encode("utf-8") + b"\n")
        except (OSError, ValueError) as error:
            self._events.put(("gone", self._port_number, str(error) or type(error).__name__))

    # ── Events ───────────────────────────────────────────────────────────────────────────────────────────────────

    def _handle(self, event):
        kind = event[0]
        if kind in ("board", "gone", "too_long"):
            if event[1] != self._port_number:
                return
            if kind == "board":
                self._from_board(event[2].decode("utf-8", "replace").strip())
            elif kind == "too_long":
                self._log(f"board: a line over {LINE_MAX} bytes: dropped")
            else:
                self._board_gone(event[2])
            return
        session = event[1]
        if session is not self._session:
            if kind == "opened":
                session.out.put(None)  # opened too late: closed at once
            return
        if kind == "opened":
            session.open = True
            session.heard = time.monotonic()
            session.hello = self._hello
            session.out.put(self._hello)
        elif kind == "refused":
            self._session = None
            status = event[2]
            if status == 401:
                self._fail(f"the line refused this board's key: delete {self._key_file()} and start again with a new code")
            else:
                wait = 30.0 if status == 429 else None
                self._log(f"line: answered {status}, trying again in {wait or self._backoff:.1f} s")
                self._retry_later(wait=wait)
        elif kind == "unreachable":
            self._session = None
            self._log(f"line: can't reach it ({event[2]}), trying again in {self._backoff:.1f} s")
            self._retry_later()
        elif kind == "news":
            session.heard = time.monotonic()
        elif kind == "message":
            session.heard = time.monotonic()
            self._from_line(session, event[2], event[3])
        elif kind == "closed":
            self._closed_by_line(session, event[2], event[3])

    def _from_board(self, text):
        now = time.monotonic()
        self._board_heard = now
        if self._first_line_at is None:
            self._first_line_at = now
        if not text:
            return
        if text == p.PING:
            self._to_line(p.PING)
            return
        message = None
        if text.startswith("{"):
            try:
                message = json.loads(text)
            except ValueError:
                message = None
        if not isinstance(message, dict) or not isinstance(message.get("t"), str):
            self._log(f"board: {text[:300]}")
            return
        kind = message["t"]
        if kind == "hello":
            self._from_hello(text, message)
            return
        if kind == "bin":
            try:
                data = base64.b64decode(str(message.get("b") or ""), validate=True)
            except (ValueError, binascii.Error):
                self._log("board: a binary message that isn't base64: dropped")
                return
            self._to_line(data)
            return
        if len(text.encode("utf-8")) > p.DEVICE_FRAME_BYTES:
            self._log(f"board: a {kind!r} message over {p.DEVICE_FRAME_BYTES} bytes: dropped (the line refuses it)")
            return
        session = self._session
        if kind == "e" and not (session and session.welcomed):
            self._held.append(text)  # sent when the line is back
            return
        self._to_line(text)

    def _from_hello(self, text, message):
        changed = self._hello is None or not _same_hello(self._hello, text)
        self._hello = text
        self._hello_message = message
        session = self._session
        if session is None:
            if changed:
                self._log(f"board: {message.get('name') or 'a board'} said hello")
            return
        if session.welcomed:
            # It said hello again: it was reset, or it heard nothing for a while. Its line starts over.
            self._log("board: said hello again, opening its line again")
            self._end_session(tell_board=False)
            self._next_try = time.monotonic()
        # Opening, or opened and waiting for the welcome: the line answers the hello it has; a newer one is kept.

    def _from_line(self, session, opcode, payload):
        if opcode != 0x1:
            self._to_board(json.dumps({"t": "bin", "b": base64.b64encode(payload).decode("ascii")}))
            return
        text = payload.decode("utf-8", "replace")
        if text == p.PONG:
            self._to_board(p.PONG)
            return
        try:
            message = json.loads(text)
        except ValueError:
            message = None
        kind = message.get("t") if isinstance(message, dict) else None
        if kind == "bye":
            # The line says why, then closes: act on it at once, as its close would.
            why = str(message.get("why") or "")
            self._closed_by_line(session, _BYE_CLOSE.get(why, 1000), str(message.get("detail") or why))
            return
        if kind == "welcome":
            if session.hello is not None and not _same_hello(session.hello, self._hello):
                self._log("board: its hello changed while its line opened, opening it again")
                self._end_session(tell_board=False)
                self._next_try = time.monotonic()
                return
            session.welcomed = True
            self._backoff = 0.5
            self.device_id = message.get("device")
            self._log(f"connected as {message.get('name') or self._hello_message.get('name') or 'the board'}")
            self._to_board(text)
            while self._held and session is self._session:
                session.out.put(self._held.popleft())
            return
        self._to_board(text)

    def _closed_by_line(self, session, code, reason):
        welcomed = session.welcomed
        self._end_session(tell_board=True)
        if code in (p.CLOSE_BAD_KEY, p.CLOSE_REMOVED):
            if code == p.CLOSE_REMOVED:
                try:
                    os.remove(self._key_file())
                except OSError:
                    pass
                self._fail("removed from its app")
            else:
                self._fail(f"the line refused this board's key: delete {self._key_file()} and start again with a new code")
            return
        if code == p.CLOSE_BAD_HELLO:
            self._fail(f"the line can't read this board's commands: {reason}")
            return
        if code == p.CLOSE_REPLACED:
            self._fail("another copy of this board opened its line (the same key runs twice)")
            return
        if code == p.CLOSE_OFF:
            self._log("line: devices are switched off for this app's owner, trying again in a minute")
            self._next_try = time.monotonic() + 60
            return
        self._log(f"line: closed ({code} {reason})".strip())
        self._retry_later(welcomed=welcomed)

    def _board_gone(self, why):
        self._end_session(tell_board=False)
        self._close_port()
        if self._ends_with_port:
            self._log(f"board: {why}")
            self._done.set()
            return
        self._log(f"board: its port closed ({why}), opening it again every {self.port_retry:g} s")
        self._port_failed_said = True
        self._port_retry_at = time.monotonic() + self.port_retry

    # ── Every 50 ms ──────────────────────────────────────────────────────────────────────────────────────────────

    def _tick(self):
        now = time.monotonic()
        if self._port is None:
            if not self._ends_with_port and now >= self._port_retry_at:
                self._open()
            return
        session = self._session
        if session and now - self._board_heard > self.board_quiet:
            self._log(f"board: no news for {self.board_quiet:g} s, its line is closed until it speaks again")
            self._end_session(tell_board=True)
            return
        if session and session.open and now - session.heard > self.line_quiet:
            self._log("line: no news, opening it again")
            welcomed = session.welcomed
            self._end_session(tell_board=True)
            self._retry_later(welcomed=welcomed)
            return
        if (self._hello is None and not self._hint_said and self._first_line_at is not None
                and now - self._first_line_at > self.hello_hint):
            self._hint_said = True
            self._log("board: no hello yet: it needs the chrysty library's beginSerial(Serial) (or its own hello line)")
        if session is None and self._hello and now - self._board_heard <= self.board_quiet and now >= self._next_try:
            self._connect()

    def _retry_later(self, welcomed=False, wait=None):
        if welcomed:
            self._backoff = 0.5
        self._next_try = time.monotonic() + (wait if wait is not None else self._backoff * random.uniform(0.8, 1.2))
        if wait is None:
            self._backoff = min(self._backoff * 2, 30.0)

    # ── The line ─────────────────────────────────────────────────────────────────────────────────────────────────

    def _key_file(self):
        if self.key_file:
            return self.key_file
        name = str(self._hello_message.get("name") or "Device")
        return os.path.join(home(), f"{_slug(name)}.key")

    def _connect(self):
        hello = self._hello_message
        name = str(hello.get("name") or "Device")[:40]
        about = str(hello.get("about") or "")[:200]
        lib = str(hello.get("lib") or "usb")[:40]
        try:
            key = load_or_pair(self.line, self._key_file(), self.code, name, about, lib, self._log)
        except PairError as error:
            self._fail(str(error))
            return
        except (OSError, ConnectionError, ValueError, KeyError) as error:
            self._log(f"pairing: {error}, trying again in {self._backoff:.1f} s")
            self._retry_later()
            return
        session = _Session(next(self._numbers))
        self._session = session
        threading.Thread(target=self._run_session, args=(session, key), daemon=True).start()

    def _end_session(self, tell_board):
        session, self._session = self._session, None
        if session:
            session.out.put(None)
            if tell_board:
                self._to_board(LINE_LOST)

    def _to_line(self, item):
        session = self._session
        if session and session.open:
            session.out.put(item)

    def _run_session(self, session, key):
        url = self.line.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/v1/line"
        try:
            ws = WebSocket(url, headers={"Authorization": f"Bearer {key}", "User-Agent": f"chrysty-{LIB} usb"},
                           subprotocols=[p.SUBPROTOCOL])
        except HandshakeError as error:
            self._events.put(("refused", session, error.status))
            return
        except (OSError, ConnectionError) as error:
            self._events.put(("unreachable", session, str(error) or type(error).__name__))
            return
        self._events.put(("opened", session))
        try:
            while True:
                while True:
                    try:
                        item = session.out.get_nowait()
                    except queue.Empty:
                        break
                    if item is None:
                        ws.close(1000, "bye")
                        return
                    if isinstance(item, bytes):
                        ws.send_binary(item)
                    else:
                        ws.send_text(item)
                got = ws.recv(0.02)
                if got is None:
                    continue
                if got == "":
                    self._events.put(("news", session))
                    continue
                self._events.put(("message", session, got[0], got[1]))
        except Closed as closed:
            self._events.put(("closed", session, closed.code, closed.reason))
        except (OSError, ConnectionError) as error:
            self._events.put(("closed", session, 1006, str(error) or type(error).__name__))
        finally:
            ws.abort()


def _same_hello(a, b):
    """Two hellos that declare the same: only `moving` may differ (it changes as the board works)."""
    try:
        first, second = json.loads(a), json.loads(b)
    except (TypeError, ValueError):
        return a == b
    if not isinstance(first, dict) or not isinstance(second, dict):
        return a == b
    first.pop("moving", None)
    second.pop("moving", None)
    return first == second


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty usb", description="A board plugged in by USB, on its line through this computer.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--port", help="the board's serial port: COM5 (Windows), /dev/ttyUSB0 or /dev/ttyACM0 (Linux), /dev/cu.usbserial-… (Mac), "
                                      "or one shared on the network: rfc2217://host:port")
    where.add_argument("--tcp", metavar="HOST:PORT", help="a serial port served on TCP (an emulator)")
    where.add_argument("--command", help="a program that speaks as a board on its stdin and stdout")
    parser.add_argument("--baud", type=int, default=115200, help="with --port: the speed the board's Serial.begin uses")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the board's key is kept (default: ~/.chrysty/<its name>.key)")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    log = (lambda text: print(f"@{int(time.time() * 1000)} {text}", flush=True)) if args.machine else _print_log
    if args.port:
        def open_port():
            return SerialPort(args.port, args.baud)
    elif args.tcp:
        host, _, port = args.tcp.rpartition(":")
        if not host or not port.isdigit():
            parser.error("--tcp HOST:PORT")

        def open_port():
            return TcpPort(host, int(port))
    else:
        def open_port():
            return CommandPort(args.command)
    bridge = UsbBridge(open_port, code=args.code, line=args.line, key_file=args.key_file, log=log)
    try:
        return bridge.run()
    except NeedsPyserial as error:
        log(str(error))
        return 2


if __name__ == "__main__":
    sys.exit(main())
