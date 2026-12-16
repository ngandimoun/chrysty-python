"""The USB bridge (chrysty/usb.py): a board's messages, one a line, to its line and back.

    cd mugen/devices/python && py -3 -m unittest tests.test_usb

A fake board on a fake cable (what the Arduino library's beginSerial(Serial) says), the fake line of test_device,
and once the real command line with a program as the board.
"""

import base64
import importlib.util
import json
import os
import queue
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from chrysty import protocol as p  # noqa: E402
from chrysty.usb import SerialPort, UsbBridge, NeedsPyserial, _same_hello  # noqa: E402

from .test_bridges import Program  # noqa: E402
from .test_device import KEY, FakeLine  # noqa: E402

HELLO = {
    "t": "hello", "v": 1, "lib": "arduino/0.1.0", "name": "Kitchen scale", "about": "A scale on the counter",
    "beat": 5000, "moving": False,
    "commands": [{"name": "tare", "about": "Zero the scale", "args": [], "risky": None, "moves": False}],
    "events": [{"name": "added", "about": "Something was put on it"}],
    "readings": [{"name": "weight", "unit": "g", "about": "What is on it", "health": False}],
}


class FakePort:
    """The cable, in this process: what the board writes, the bridge reads, and back."""

    where = "a fake cable"

    def __init__(self):
        self.to_bridge = queue.Queue()
        self.to_board = queue.Queue()
        self.closed = False

    def read(self):
        if self.closed:
            raise EOFError("unplugged")
        try:
            return self.to_bridge.get(timeout=0.05)
        except queue.Empty:
            return b""

    def write(self, data):
        if self.closed:
            raise OSError("unplugged")
        self.to_board.put(data)

    def close(self):
        self.closed = True


class FakeBoard:
    """A board at the other end of the cable, as the Arduino library speaks over USB."""

    def __init__(self, port, hello=None, booting=False):
        self.port = port
        self.hello_message = dict(hello or HELLO)
        self.booting = booting  # still starting: it hears nothing yet
        self.got = queue.Queue()
        self.welcomes = 0
        threading.Thread(target=self._listen, daemon=True).start()

    def say(self, message):
        text = message if isinstance(message, str) else json.dumps(message)
        self.port.to_bridge.put(b"\n" + text.encode("utf-8") + b"\n")

    def hello(self):
        self.say(self.hello_message)

    def _listen(self):
        buffer = b""
        while not self.port.closed:
            try:
                buffer += self.port.to_board.get(timeout=0.05)
            except queue.Empty:
                continue
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                text = line.decode("utf-8").strip()
                if not text:
                    continue
                message = text if text == p.PONG else json.loads(text)
                if isinstance(message, dict):
                    kind = message.get("t")
                    if kind == "hello?" and not self.booting:
                        self.hello()
                    elif kind == "welcome":
                        self.welcomes += 1
                    elif kind == "do":
                        self.say({"t": "ack", "id": message["id"]})
                        self.say({"t": "done", "id": message["id"], "ok": True, "v": f"did {message['name']}"})
                self.got.put(message)

    def next(self, kind, timeout=3.0):
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"the board got no {kind} within {timeout} s")
            try:
                message = self.got.get(timeout=left)
            except queue.Empty:
                continue
            if message == kind or (isinstance(message, dict) and message.get("t") == kind):
                return message

    def nothing(self, kind, wait):
        """Nothing of that kind comes within `wait` seconds."""
        try:
            message = self.next(kind, timeout=wait)
        except AssertionError:
            return
        raise AssertionError(f"the board got {message!r}")


class DownLine(FakeLine):
    """The fake line, with a switch that makes it unreachable (a network that's down)."""

    def __init__(self):
        super().__init__()
        self.down = False

    def _serve(self, conn):
        if self.down:
            conn.close()
            return
        super()._serve(conn)


class Bridge:
    """UsbBridge.run() in a thread; each port the board is plugged in by, in turn."""

    def __init__(self, test, ports, **settings):
        self.log = []
        ports = iter(ports)

        def open_port():
            try:
                return next(ports)
            except StopIteration:
                raise OSError("no board on this cable") from None

        self.bridge = UsbBridge(open_port, code="K7Q-29F", line=test.line.url, key_file=test.key_file, log=self.log.append)
        for name, value in settings.items():
            setattr(self.bridge, name, value)
        self.result = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        self.result = self.bridge.run()

    def said(self, text, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(text in line for line in self.log):
                return True
            time.sleep(0.02)
        raise AssertionError(f"never said {text!r}:\n" + "\n".join(self.log[-15:]))

    def stop(self):
        self.bridge.stop()
        self.thread.join(5)


class UsbBridgeTest(unittest.TestCase):
    def setUp(self):
        self.line = DownLine()
        self.folder = tempfile.mkdtemp()
        self.key_file = os.path.join(self.folder, "scale.key")
        self.running = []

    def tearDown(self):
        for bridge in self.running:
            bridge.stop()
        self.line.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def start(self, ports=None, **settings):
        port = FakePort()
        board = FakeBoard(port)
        bridge = Bridge(self, ports or [port], **settings)
        self.running.append(bridge)
        return board, bridge

    def welcomed(self, board):
        hello = self.line.next("hello")
        board.next("welcome")
        return hello

    def test_pairs_with_the_boards_name_and_passes_messages_both_ways(self):
        board, bridge = self.start()
        hello = self.welcomed(board)
        # Paired once, with the board's own name and library; the key kept in its file.
        self.assertEqual(len(self.line.paired), 1)
        self.assertEqual(self.line.paired[0]["name"], "Kitchen scale")
        self.assertEqual(self.line.paired[0]["lib"], "arduino/0.1.0")
        self.assertEqual(self.line.paired[0]["code"], "K7Q-29F")
        with open(self.key_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), KEY)
        self.assertEqual(hello["readings"], HELLO["readings"])
        bridge.said("connected as Kitchen scale")
        # The board's ping reaches the line, the line's pong reaches the board.
        board.say(p.PING)
        board.next(p.PONG)
        # A command from the line, its ack and its answer from the board.
        self.line.send({"t": "do", "id": "cmd_000001", "name": "tare", "args": {}, "limit": 30, "by": "Paul"})
        self.assertEqual(board.next("do")["name"], "tare")
        self.assertEqual(self.line.next("ack")["id"], "cmd_000001")
        self.assertEqual(self.line.next("done")["v"], "did tare")
        # A reading and an event go as they are; the board's own log lines are shown, never sent.
        board.say({"t": "r", "r": {"weight": 512}})
        self.assertEqual(self.line.next("r")["r"], {"weight": 512})
        board.say("chrysty: tared")
        bridge.said("board: chrysty: tared")
        board.say({"t": "e", "n": "added", "d": {"grams": 200}})
        self.assertEqual(self.line.next("e")["d"], {"grams": 200})

    def test_a_photo_crosses_as_base64(self):
        board, _ = self.start()
        self.welcomed(board)
        jpeg = b"\xff\xd8\xff\xdb" + bytes(range(256)) * 40 + b"\xff\xd9"
        frame = p.photo_frame(jpeg, "image/jpeg", 64, 48, name="counter.jpg")
        board.say({"t": "bin", "b": base64.b64encode(frame).decode()})
        kind, payload = self.line.next("photo")
        self.assertEqual(payload, frame)

    def test_the_bridge_never_answers_the_boards_pings_itself(self):
        # The board's 2-second stop counts on it: with the line quiet, no pong comes from this computer.
        board, _ = self.start()
        self.welcomed(board)
        board.say(p.PING)
        board.next(p.PONG)
        self.line.silent = True
        for _ in range(3):
            board.say(p.PING)
            time.sleep(0.2)
        board.nothing(p.PONG, 0.8)

    def test_a_dropped_line_tells_the_board_and_comes_back(self):
        board, bridge = self.start()
        self.welcomed(board)
        self.line.cut()
        self.assertEqual(board.next("bye")["why"], "line_lost")
        # Opened again by itself, with the board's hello: the board gets a new welcome.
        self.assertEqual(self.line.next("hello")["name"], "Kitchen scale")
        board.next("welcome")
        self.assertEqual(self.line.connections, 2)
        self.assertEqual(len(self.line.paired), 1)

    def test_events_wait_while_the_line_is_down(self):
        board, bridge = self.start()
        self.welcomed(board)
        self.line.down = True
        self.line.cut()
        board.next("bye")
        board.say({"t": "e", "n": "added", "d": {"grams": 120}})
        board.say({"t": "r", "r": {"weight": 120}})  # a reading isn't kept: the board sends them all at the welcome
        time.sleep(1.0)
        self.line.down = False
        self.line.next("hello", timeout=6)
        board.next("welcome", timeout=6)
        self.assertEqual(self.line.next("e", timeout=3)["d"], {"grams": 120})

    def test_removed_stops_for_good_and_forgets_the_key(self):
        board, bridge = self.start()
        self.welcomed(board)
        self.line.close(self.line.conn, p.CLOSE_REMOVED)
        bridge.said("stopped for good: removed from its app")
        bridge.thread.join(3)
        self.assertEqual(bridge.result, 2)
        self.assertFalse(os.path.exists(self.key_file))
        # The board hears that the line is gone, never "removed": its key is this computer's business.
        self.assertEqual(board.next("bye")["why"], "line_lost")

    def test_a_board_that_says_hello_again_gets_a_new_line(self):
        board, bridge = self.start()
        self.welcomed(board)
        board.hello()  # it was reset
        self.line.next("hello")
        board.next("welcome")
        self.assertEqual(self.line.connections, 2)
        bridge.said("said hello again")

    def test_a_quiet_board_closes_its_line_until_it_speaks(self):
        board, bridge = self.start(board_quiet=0.6)
        self.welcomed(board)
        bridge.said("its line is closed until it speaks again", timeout=3)
        board.hello()
        self.line.next("hello")
        board.next("welcome")
        self.assertEqual(self.line.connections, 2)

    def test_unplugged_and_plugged_back(self):
        first, second = FakePort(), FakePort()
        board = FakeBoard(first)
        bridge = Bridge(self, [first, second], port_retry=0.2)
        self.running.append(bridge)
        self.welcomed(board)
        first.close()
        bridge.said("its port closed")
        again = FakeBoard(second)  # its hello comes when the bridge asks for it
        self.line.next("hello")
        again.next("welcome")
        self.assertEqual(self.line.connections, 2)

    def test_plugged_back_after_a_reset_its_line_opens_once_on_its_new_hello(self):
        # A real ESP32 in QEMU (2026-12-15): plugged back, it boots, prints its boot lines and says hello by itself.
        # The bridge opened its line at the first boot line with the hello from before, then again at the new one,
        # and a command sent in between found it offline.
        first, second = FakePort(), FakePort()
        board = FakeBoard(first)
        bridge = Bridge(self, [first, second], port_retry=0.2)
        self.running.append(bridge)
        self.welcomed(board)
        first.close()
        bridge.said("its port closed")
        again = FakeBoard(second, booting=True)
        again.say("ets Jul 29 2019 12:21:46")
        again.say("rst:0x1 (POWERON_RESET),boot:0x12 (SPI_FAST_FLASH_BOOT)")
        bridge.said("board: rst:0x1")
        time.sleep(0.5)
        self.assertEqual(self.line.connections, 1, "no line before its new hello")
        again.booting = False
        again.hello()
        self.line.next("hello")
        again.next("welcome")
        time.sleep(0.5)
        self.assertEqual(self.line.connections, 2)
        self.assertEqual(again.welcomes, 1)
        bridge.said("board: Kitchen scale said hello")

    def test_hellos_that_differ_only_in_moving_are_the_same(self):
        moving = dict(HELLO, moving=True)
        self.assertTrue(_same_hello(json.dumps(HELLO), json.dumps(moving)))
        renamed = dict(HELLO, name="Bathroom scale")
        self.assertFalse(_same_hello(json.dumps(HELLO), json.dumps(renamed)))

    @unittest.skipIf(importlib.util.find_spec("serial") is not None, "pyserial is on this computer")
    def test_a_serial_port_without_pyserial_says_how_to_get_it(self):
        with self.assertRaises(NeedsPyserial) as said:
            SerialPort("COM99")
        self.assertIn("pip install pyserial", str(said.exception))


@unittest.skipIf(importlib.util.find_spec("serial") is None, "needs pyserial (pip install pyserial)")
class PyserialAddressTest(unittest.TestCase):
    """--port with one of pyserial's addresses: a board in QEMU (socket://), a network serial adapter (rfc2217://)."""

    def test_a_socket_address_reads_a_ping_at_once_and_a_photo_in_big_reads(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        big = b"{" + b"x" * 300_000 + b"}\n"
        got = []

        def board():
            conn, _ = server.accept()
            with conn:
                # pyserial drops what came before the port opened, as a real port does (the bridge asks for the
                # hello then): the board speaks after the bridge's first words.
                got.append(conn.recv(100))
                conn.sendall(b"\nping\n")
                time.sleep(0.3)
                conn.sendall(big)
                got.append(conn.recv(100))

        thread = threading.Thread(target=board, daemon=True)
        thread.start()
        port = SerialPort(f"socket://127.0.0.1:{server.getsockname()[1]}")
        try:
            port.write(b'{"t":"hello?"}\n')
            started = time.monotonic()
            first = b""
            while b"ping" not in first and time.monotonic() - started < 2:
                first += port.read()
            self.assertIn(b"ping", first)
            self.assertLess(time.monotonic() - started, 0.5, "a ping isn't held back")
            data = b""
            started = time.monotonic()
            while len(data) < len(big) and time.monotonic() - started < 10:
                data += port.read()
            self.assertEqual(data, big)
            # A byte a read (the address says only whether something waits) took seconds; whole reads take milliseconds.
            self.assertLess(time.monotonic() - started, 2.0)
            port.write(b"pong\n")
            thread.join(5)
            self.assertEqual(got, [b'{"t":"hello?"}\n', b"pong\n"])
        finally:
            port.close()
            server.close()

    def test_a_port_shared_on_the_network_rfc2217_opens_and_carries_a_line_both_ways(self):
        import serial  # pyserial
        from serial import rfc2217

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        stop = threading.Event()

        def share():  # ser2net's telnet mode, played by pyserial's own server half over loop:// (it echoes)
            conn, _ = server.accept()
            echo = serial.serial_for_url("loop://", timeout=0.05)
            lock = threading.Lock()

            class Net:
                def write(self, data):
                    with lock:
                        conn.sendall(data)

            net = Net()
            manager = rfc2217.PortManager(echo, net)

            def back():
                while not stop.is_set():
                    data = echo.read(echo.in_waiting or 1)
                    if data:
                        net.write(b"".join(manager.escape(data)))

            threading.Thread(target=back, daemon=True).start()
            with conn:
                while not stop.is_set():
                    try:
                        data = conn.recv(1024)
                    except OSError:
                        break
                    if not data:
                        break
                    echo.write(b"".join(manager.filter(data)))

        threading.Thread(target=share, daemon=True).start()
        port = SerialPort(f"rfc2217://127.0.0.1:{server.getsockname()[1]}")
        try:
            line = json.dumps({"t": "r", "r": {"temperature": 4.5}}).encode() + b"\n"
            port.write(line)
            got = b""
            started = time.monotonic()
            while got != line and time.monotonic() - started < 5:
                got += port.read()
            self.assertEqual(got, line)
        finally:
            stop.set()
            port.close()
            server.close()

    def test_a_port_that_isnt_there_is_an_os_error_the_bridge_waits_on(self):
        import serial  # pyserial

        with self.assertRaises(serial.SerialException) as said:
            SerialPort("COM250" if os.name == "nt" else "/dev/ttyUSB250")
        self.assertIsInstance(said.exception, OSError)


BOARD_PROGRAM = r'''
import json, sys, threading, time
HELLO = {"t": "hello", "v": 1, "lib": "arduino/0.1.0", "name": "Fridge", "about": "A thermometer in the fridge",
         "beat": 5000, "moving": False, "commands": [], "events": [],
         "readings": [{"name": "temperature", "unit": "°C", "about": "The air inside", "health": False}]}
lock = threading.Lock()
def say(text):
    with lock:
        sys.stdout.buffer.write(b"\n" + text.encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()
def pings():
    while True:
        time.sleep(0.2)
        say("ping")
say("booting")
say(json.dumps(HELLO))
threading.Thread(target=pings, daemon=True).start()
welcomed, pongs = False, 0
for raw in sys.stdin.buffer:
    text = raw.decode("utf-8").strip()
    if text == "pong" and welcomed:
        pongs += 1
        if pongs == 2:
            say("two pongs")
            sys.exit(0)
    elif text.startswith("{"):
        message = json.loads(text)
        if message.get("t") == "hello?":
            say(json.dumps(HELLO))
        elif message.get("t") == "welcome":
            welcomed = True
            say(json.dumps({"t": "r", "r": {"temperature": 4.5}}))
'''


class UsbCommandLineTest(unittest.TestCase):
    def test_a_program_as_the_board(self):
        line = FakeLine()
        folder = tempfile.mkdtemp()
        try:
            script = os.path.join(folder, "board.py")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write(BOARD_PROGRAM)
            key_file = os.path.join(folder, "fridge.key")
            program = Program(["usb", "--command", f'"{sys.executable}" -u "{script}"', "--code", "K7Q-29F",
                               "--line", line.url, "--key-file", key_file])
            try:
                program.said("board: booting")
                program.said("connected as Fridge")
                self.assertEqual(line.next("r")["r"], {"temperature": 4.5})
                program.said("board: two pongs")
                program.said("board: the program ended")
                self.assertEqual(program.process.wait(timeout=5), 0)
                self.assertEqual(line.paired[0]["name"], "Fridge")
            finally:
                program.stop()
        finally:
            line.stop()
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
