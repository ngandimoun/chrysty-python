"""The library against a pretend line on this computer (no network, no chrysty):

    cd mugen/devices/python && py -3 -m unittest -v

Pairing saves the key; the hello names the commands; a command arrives (ack), runs and answers; Stop jumps ahead of
what waits; a moving device stops by itself 2 seconds after the line goes quiet; a wrong key stops it for good; a
dropped line comes back; a photo goes only when the picture changed. The real line and the times: devices/rig/.
"""

import base64
import hashlib
import json
import os
import queue
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from chrysty import Device, LineRefused  # noqa: E402
from chrysty.pretend import _png  # noqa: E402
from chrysty.protocol import read_frame  # noqa: E402

KEY = "cdk1." + "ab" * 16 + "." + "K" * 43


class FakeLine:
    """POST /v1/pair and one WebSocket /v1/line at a time, on 127.0.0.1, with switches to misbehave."""

    def __init__(self):
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}"
        self.received = queue.Queue()
        self.connections = 0
        self.paired = []
        self.refuse = None  # a close code sent right after the hello
        self.silent = False  # stop answering anything (a cut network: nothing arrives, nothing closes)
        self.limits = {"photoMinMs": 0}  # what the welcome says
        self.photo_answer = None  # photo frame -> an `err` reason to answer with, or None
        self.talk = None  # push to talk: what the welcome says of it (a dict) for a device whose hello asks
        self.live = None  # live talk: the same (a dict)
        # Step 5, units: the claim code a factory code's pairing answers with (None: a usual pairing), whether the
        # line keeps a hello waiting (`unclaimed`), the resets it was asked for and what it answers them.
        self.claim = None
        self.unclaimed = False
        self.resets = []
        self.reset_answer = (200, {"ok": True, "released": True})
        # Step 5, a new key: the keys its line opens with, those it refuses only once the hello comes (as the real line:
        # the database says bad_key), reset answers by key, and the Authorization of each line opened.
        self.keys = [KEY]
        self.bad_keys = []
        self.reset_answers = {}
        self.used = []
        self.conn = None
        self.lock = threading.Lock()
        self.done = False
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        self.done = True
        try:
            self.server.close()
        except OSError:
            pass
        if self.conn:
            try:
                self.conn.close()
            except OSError:
                pass

    def _accept(self):
        while not self.done:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        head, rest = data.split(b"\r\n\r\n", 1)
        lines = head.decode().split("\r\n")
        path = lines[0].split(" ")[1]
        headers = {line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip() for line in lines[1:] if ":" in line}
        if path == "/v1/pair":
            length = int(headers.get("content-length", "0"))
            while len(rest) < length:
                rest += conn.recv(4096)
            body = json.loads(rest.decode())
            self.paired.append(body)
            answer = json.dumps({"ok": True, "device": "ab" * 16, "key": KEY, "name": body["name"],
                                 **({"unit": True, "claim": self.claim} if self.claim else {})}).encode()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(answer)).encode() + b"\r\n\r\n" + answer)
            conn.close()
            return
        if path == "/v1/reset":
            # Read its body first: closing on unread bytes resets the connection on Windows (the answer is lost).
            length = int(headers.get("content-length", "0"))
            while len(rest) < length:
                rest += conn.recv(4096)
            self.resets.append(headers.get("authorization"))
            status, body = self.reset_answers.get(headers.get("authorization"), self.reset_answer)
            answer = json.dumps(body).encode()
            reason = {200: "OK", 401: "Unauthorized", 403: "Forbidden"}.get(status, "Error")
            conn.sendall(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(answer)}\r\n\r\n".encode() + answer)
            conn.close()
            return
        auth = headers.get("authorization")
        if auth not in [f"Bearer {key}" for key in self.keys + self.bad_keys]:
            conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            conn.close()
            return
        accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: chrysty.v1\r\n\r\n").encode())
        with self.lock:
            self.connections += 1
            self.conn = conn
            self.used.append(auth)
        buffer = bytearray(rest)
        while not self.done:
            frame = self._frame(buffer)
            if frame is None:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                continue
            opcode, payload = frame
            if self.silent:
                continue
            if opcode == 0x8:
                return
            if opcode == 0x2:
                said = read_frame(payload)
                if said and said[0].get("t") == "talk":
                    self.received.put(("talk", said[1]))
                    continue
                self.received.put(("photo", payload))
                why = self.photo_answer(payload) if self.photo_answer else None
                if why:
                    self.send_raw(conn, json.dumps({"t": "err", "why": why}))
                continue
            text = payload.decode()
            if text == "ping":
                self.send_raw(conn, "pong")
                continue
            message = json.loads(text)
            self.received.put(message)
            if message.get("t") == "hello":
                if auth in [f"Bearer {key}" for key in self.bad_keys]:
                    self.send_raw(conn, json.dumps({"t": "bye", "why": "bad_key"}))
                    self.close(conn, 4003)
                    return
                if self.refuse:
                    self.close(conn, self.refuse)
                    return
                if self.unclaimed:  # step 5: a unit nobody has claimed: the line holds it, no welcome
                    self.send_raw(conn, json.dumps({"t": "unclaimed"}))
                    continue
                self.send({"t": "welcome", "v": 1, "device": "ab" * 16, "name": message["name"], "limits": dict(self.limits),
                           **({"talk": self.talk} if self.talk and message.get("talk") else {}),
                           **({"live": self.live} if self.live and message.get("live") else {})})

    @staticmethod
    def _frame(buffer):
        if len(buffer) < 2:
            return None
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
        if len(buffer) < at + 4 + size:
            return None
        mask = buffer[at:at + 4]
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(buffer[at + 4:at + 4 + size]))
        opcode = buffer[0] & 0x0F
        del buffer[:at + 4 + size]
        return opcode, payload

    def send_raw(self, conn, text, opcode=0x1):
        data = text.encode() if isinstance(text, str) else text
        header = bytes([0x80 | opcode]) + (bytes([len(data)]) if len(data) < 126 else bytes([126]) + struct.pack(">H", len(data)))
        try:
            conn.sendall(header + data)
        except OSError:
            pass

    def send(self, message):
        self.send_raw(self.conn, json.dumps(message))

    def close(self, conn, code):
        self.send_raw(conn, struct.pack(">H", code) + b"refused", opcode=0x8)
        time.sleep(0.05)
        conn.close()

    def cut(self):
        """Drops the connection without a close frame."""
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.conn.close()

    def next(self, kind=None, timeout=3.0):
        """The next message (of that kind), or fails."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"no {kind or 'message'} within {timeout} s")
            try:
                message = self.received.get(timeout=left)
            except queue.Empty:
                continue
            if kind is None or (isinstance(message, dict) and message.get("t") == kind) or (isinstance(message, tuple) and message[0] == kind):
                return message


class DeviceTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.key_file = os.path.join(self.folder, "bolt.key")
        self.said = []
        self.device = Device(code="K7Q-29F", name="Bolt", line=self.line.url, key_file=self.key_file, log=self.said.append)
        self.stops = []
        self.device.on_stop(lambda why: self.stops.append((why, time.monotonic())))

    def tearDown(self):
        self.device.close()
        self.line.stop()

    def welcome(self):
        hello = self.line.next("hello")
        self.assertTrue(self.device.connected.wait(3), "connected")
        return hello

    def test_pair_hello_command(self):
        ran = []

        @self.device.command("go", about="Drive to a room by its name")
        def go(room):
            ran.append(room)
            return "arrived"

        @self.device.command("unlock", about="Open the front door", risky=True, moves=False)
        def unlock():
            return "open"

        self.device.start()
        hello = self.welcome()
        self.assertEqual(self.line.paired, [{"code": "K7Q-29F", "name": "Bolt", "lib": "python/0.1.1", "about": ""}])
        with open(self.key_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), KEY)
        self.assertEqual(hello["commands"], [
            {"name": "go", "about": "Drive to a room by its name", "args": ["room"], "risky": None, "moves": True},
            {"name": "unlock", "about": "Open the front door", "args": [], "risky": True, "moves": False},
        ])
        self.assertEqual(hello["events"], [], "no events declared: an empty list")
        self.line.send({"t": "do", "id": "cmd-000001", "name": "go", "args": {"room": "kitchen"}, "limit": 30, "by": "Maya"})
        self.assertEqual(self.line.next("ack"), {"t": "ack", "id": "cmd-000001"})
        self.assertEqual(self.line.next("done"), {"t": "done", "id": "cmd-000001", "ok": True, "v": "arrived"})
        self.assertEqual(ran, ["kitchen"])
        self.line.send({"t": "do", "id": "cmd-000002", "name": "fly", "args": {}})
        self.line.next("ack")
        self.assertEqual(self.line.next("done")["err"], "unknown_command")

    def test_declared_events_go_in_the_hello(self):
        self.device.declare_event("stuck", about="Can't move any more")
        self.device.declare_event("door_open")
        self.device.declare_event("stuck", about="x" * 500)
        with self.assertRaises(ValueError):
            self.device.declare_event("Door Open")
        self.device.start()
        hello = self.welcome()
        self.assertEqual(hello["events"], [{"name": "stuck", "about": "x" * 200}, {"name": "door_open", "about": ""}])

    def test_a_health_event_says_so_in_the_hello(self):
        # A pill box's lid, a fall: the line holds it back until an owner says yes, like a health reading.
        self.device.declare_event("opened", about="The lid was opened", health=True)
        self.device.declare_event("help", about="The help button")
        self.device.declare_event("fell", health=True)
        self.device.declare_event("fell", about="A fall")  # declared again without the mark: still a health event
        with self.assertRaises(ValueError):
            self.device.declare_event("missed", health="yes")
        self.device.start()
        hello = self.welcome()
        self.assertEqual(hello["events"], [
            {"name": "opened", "about": "The lid was opened", "health": True},
            {"name": "help", "about": "The help button"},
            {"name": "fell", "about": "A fall", "health": True},
        ])

    def test_declared_readings_go_in_the_hello(self):
        self.device.declare_reading("weight", unit="kg", about="Body weight", health=True)
        self.device.declare_reading("weight", unit="kg", about="In the morning")  # again, without the mark: still health
        self.device.declare_reading("temperature", unit=" °C\n")
        self.device.declare_reading("battery", unit="percent of a full charge", about="x" * 500)
        with self.assertRaises(ValueError):
            self.device.declare_reading("Body Weight")
        with self.assertRaises(ValueError):
            self.device.declare_reading("pulse", health="yes")
        self.device.start()
        hello = self.welcome()
        self.assertEqual(hello["readings"], [
            {"name": "weight", "unit": "kg", "about": "In the morning", "health": True},
            {"name": "temperature", "unit": "°C", "about": "", "health": False},
            {"name": "battery", "unit": "percent of a ful", "about": "x" * 200, "health": False},
        ])

    def test_no_readings_declared_no_readings_in_the_hello(self):
        self.device.start()
        self.assertNotIn("readings", self.welcome(), "a hello as before step 4")

    def test_at_most_30_events(self):
        for index in range(30):
            self.device.declare_event(f"e{index}")
        with self.assertRaises(ValueError):
            self.device.declare_event("one_more")
        self.device.declare_event("e3", about="again is fine")

    def test_the_key_is_kept_and_the_code_used_once(self):
        with open(self.key_file, "w", encoding="utf-8") as handle:
            handle.write(KEY + "\n")
        self.device.start()
        self.welcome()
        self.assertEqual(self.line.paired, [], "a saved key never pairs again")

    def test_readings_events_and_the_moving_flag(self):
        self.device.reading("battery", 18)
        self.device.start()
        self.welcome()
        self.assertEqual(self.line.next("r"), {"t": "r", "r": {"battery": 18}})
        self.device.reading("battery", 18)
        self.device.reading("battery", 17)
        self.device.event("stuck", where="hallway")
        self.assertEqual(self.line.next("r"), {"t": "r", "r": {"battery": 17}})
        self.assertEqual(self.line.next("e"), {"t": "e", "n": "stuck", "d": {"where": "hallway"}})
        self.device.moving(True)
        self.assertEqual(self.line.next("moving"), {"t": "moving", "on": True})
        with self.assertRaises(ValueError):
            self.device.reading("Battery", 1)
        with self.assertRaises(ValueError):
            self.device.reading("battery", [1, 2])

    def test_stop_jumps_ahead(self):
        started = threading.Event()

        @self.device.command("go", about="Drive")
        def go(room):
            started.set()
            while not self.device.stopping.is_set():
                time.sleep(0.01)
            return "stopped"

        self.device.start()
        self.welcome()
        self.line.send({"t": "do", "id": "cmd-000010", "name": "go", "args": {"room": "kitchen"}})
        self.line.send({"t": "do", "id": "cmd-000011", "name": "go", "args": {"room": "garden"}})
        self.assertTrue(started.wait(3))
        sent = time.monotonic()
        self.line.send({"t": "stop", "by": "Theo"})
        answers = {}
        while len(answers) < 2:
            done = self.line.next("done")
            answers[done["id"]] = done
        self.assertEqual(answers["cmd-000010"]["err"], "stopped")
        self.assertEqual(answers["cmd-000011"]["err"], "stopped")
        self.assertEqual(self.stops[0][0], "stop")
        self.assertLess(self.stops[0][1] - sent, 0.5)

    def test_a_command_past_its_time_is_answered_timeout_and_stopped(self):
        ended = threading.Event()

        @self.device.command("go", about="Drive", limit=1)
        def go(room):
            while not self.device.stopping.is_set():
                time.sleep(0.01)
            ended.set()
            return "arrived anyway"

        @self.device.command("water", about="Water the plants", moves=False)
        def water():
            time.sleep(1.6)
            return "watered"

        self.device.start()
        self.welcome()
        sent = time.monotonic()
        self.line.send({"t": "do", "id": "cmd-000020", "name": "go", "args": {"room": "kitchen"}})
        done = self.line.next("done")
        self.assertEqual(done, {"t": "done", "id": "cmd-000020", "ok": False, "err": "timeout"})
        self.assertLess(time.monotonic() - sent, 1.6, "answered when its second is up")
        self.assertTrue(ended.wait(1), "a command that moves is stopped (it sees stopping)")
        self.assertEqual([why for why, _ in self.stops], ["limit"], "every on_stop handler hears limit")
        # The line's own limit wins; a command that doesn't move isn't stopped, only answered.
        self.line.send({"t": "do", "id": "cmd-000021", "name": "water", "args": {}, "limit": 1})
        self.assertEqual(self.line.next("done"), {"t": "done", "id": "cmd-000021", "ok": False, "err": "timeout"})
        self.assertEqual(len(self.stops), 1)
        time.sleep(0.8)
        self.line.send({"t": "do", "id": "cmd-000022", "name": "water", "args": {}})
        self.assertEqual(self.line.next("done"), {"t": "done", "id": "cmd-000022", "ok": True, "v": "watered"},
                         "the late answer of cmd-000021 never came: answered once")

    def test_close_waits_for_the_command_running(self):
        ended = []

        @self.device.command("go", about="Drive")
        def go(room):
            while not self.device.stopping.is_set():
                time.sleep(0.01)
            time.sleep(0.2)
            ended.append(time.monotonic())
            return "stopped"

        self.device.start()
        self.welcome()
        self.line.send({"t": "do", "id": "cmd-000030", "name": "go", "args": {"room": "kitchen"}})
        self.line.next("ack")
        time.sleep(0.2)
        self.device.close(wait=2.0)
        closed = time.monotonic()
        self.assertTrue(ended and ended[0] <= closed, "the move ended before close() came back")

    def test_a_quiet_line_stops_a_moving_device_in_2_seconds(self):
        self.device.start()
        self.welcome()
        self.device.moving(True)
        self.line.next("moving")
        time.sleep(0.3)
        self.line.silent = True
        cut = time.monotonic()
        deadline = cut + 4
        while not self.stops and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.stops, "stopped")
        why, at = self.stops[0]
        self.assertEqual(why, "line_lost")
        self.assertGreater(at - cut, 1.4)
        self.assertLessEqual(at - cut, 2.05)

    def test_a_closed_line_stops_a_moving_device_at_once(self):
        # Closed, not quiet: no line can stop it while it tries again, so it stops now (not when the next line opens).
        self.device.start()
        self.welcome()
        self.device.moving(True)
        self.line.next("moving")
        self.line.cut()
        cut = time.monotonic()
        deadline = cut + 3
        while not self.stops and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.stops, "stopped")
        why, at = self.stops[0]
        self.assertEqual(why, "line_lost")
        self.assertLess(at - cut, 0.5)

    def test_moving_while_the_line_is_away_stops(self):
        self.line.refuse = 1011  # every line closes at once: it never gets a welcome
        self.device.start()
        self.line.next("hello")
        self.device.moving(True)
        deadline = time.monotonic() + 2
        while not self.stops and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.stops[0][0], "line_lost")

    def test_removed_while_moving_stops(self):
        self.device.start()
        self.welcome()
        self.device.moving(True)
        self.line.next("moving")
        self.line.send({"t": "bye", "why": "removed"})
        deadline = time.monotonic() + 2
        while not self.stops and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([why for why, _ in self.stops], ["line_lost"])
        self.assertIsInstance(self.device.failure, LineRefused)

    def test_an_idle_device_does_not_stop(self):
        self.device.start()
        self.welcome()
        self.line.silent = True
        time.sleep(2.6)
        self.assertEqual(self.stops, [])

    def test_a_wrong_key_stops_for_good(self):
        self.line.refuse = 4003
        self.device.start()
        self.line.next("hello")
        deadline = time.monotonic() + 3
        while self.device.failure is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsInstance(self.device.failure, LineRefused)
        time.sleep(1.2)
        self.assertEqual(self.line.connections, 1, "no new tries")

    def test_removed_stops_for_good_even_when_the_close_never_comes(self):
        # Seen under `wrangler dev`: the line's bye arrived, its close stayed stuck behind the local proxy.
        self.device.start()
        self.welcome()
        self.assertTrue(os.path.exists(self.key_file))
        self.line.send({"t": "bye", "why": "removed"})
        deadline = time.monotonic() + 2
        while self.device.failure is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsInstance(self.device.failure, LineRefused)
        self.assertIn("removed", str(self.device.failure))
        self.assertFalse(os.path.exists(self.key_file), "a removed device forgets its key")
        time.sleep(1.2)
        self.assertEqual(self.line.connections, 1, "no new tries")

    def test_a_dropped_line_comes_back(self):
        self.device.start()
        self.welcome()
        self.device.connected.clear()
        self.line.cut()
        self.line.next("hello", timeout=4)
        self.assertTrue(self.device.connected.wait(3))
        self.assertEqual(self.line.connections, 2)

    def test_a_photo_goes_only_when_it_changed(self):
        self.device.start()
        self.welcome()
        red = _png(32, 24, [220, 30, 30])
        self.assertTrue(self.device.photo(red))
        kind, frame = self.line.next("photo")
        length = struct.unpack(">I", frame[:4])[0]
        header = json.loads(frame[4:4 + length])
        self.assertEqual((header["t"], header["type"], header.get("w"), header.get("h")), ("photo", "image/png", 32, 24))
        self.assertEqual(frame[4 + length:], red)
        self.assertFalse(self.device.photo(red))
        self.assertFalse(self.device.photo(_png(32, 24, [221, 31, 30])), "noise is no change")
        self.assertTrue(self.device.photo(_png(32, 24, [30, 30, 220])))
        self.line.next("photo")
        self.assertTrue(self.device.photo(red, force=True))
        self.assertFalse(self.device.photo(b"not a picture"))


class LineHeadersTest(unittest.TestCase):
    """The line's zone (Cloudflare) refuses Python's own User-Agent before the line sees the call ("error code: 1010",
    its browser check): on live, 2026-12-16, every pairing got 403. Every HTTP call to the line says who it is."""

    def _requests(self, call):
        from unittest import mock

        seen = []

        class Answer:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps({"ok": True, "key": KEY, "name": "Bolt", "released": True}).encode()

        def urlopen(request, timeout=None):
            seen.append(request)
            return Answer()

        with mock.patch("urllib.request.urlopen", urlopen):
            call()
        return seen

    def test_pairing_resetting_and_the_doctor_say_who_they_are(self):
        from chrysty import device as dev
        from chrysty import doctor

        with tempfile.TemporaryDirectory() as folder:
            key_file = os.path.join(folder, "bolt.key")
            seen = self._requests(lambda: dev.load_or_pair("https://line.example", key_file, "K7Q-29F", "Bolt",
                                                           log=lambda line: None))
            seen += self._requests(lambda: dev._reset_with("https://line.example", KEY, 5))
            seen += self._requests(lambda: doctor._reach("https://line.example", 5))
        self.assertEqual([r.full_url for r in seen],
                         ["https://line.example/v1/pair", "https://line.example/v1/reset", "https://line.example/"])
        for request in seen:
            self.assertEqual(request.get_header("User-agent"), f"chrysty-{dev.LIB}", request.full_url)
        self.assertEqual(seen[1].get_header("Authorization"), f"Bearer {KEY}")


if __name__ == "__main__":
    unittest.main()
