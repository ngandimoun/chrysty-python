"""The Microduck bridge (2026-12-15, the owner's Robots track) on a pretend robotd and the pretend line:
    cd mugen/devices/python && py -3 -m unittest -v tests.test_microduck
The pretend robotd speaks what Microduck's robotd speaks (JSON-RPC 2.0, one JSON a line; docs/design/robotd-design.md
and proto_lib.rs): robot.move as notifications with a deadman, answered requests, robot.subscribe's answer and its
robot.state stream with odometry, safety and hearing, robot.health's battery. It walks and turns as told, falls, is
picked up, petted, hears bangs, and refuses as the real one does.
"""
import http.server
import json
import math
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

from chrysty import Device, microduck  # noqa: E402
from chrysty.pretend import _png  # noqa: E402
from chrysty.protocol import read_frame  # noqa: E402
from .test_bridges import Program  # noqa: E402
from .test_device import FakeLine  # noqa: E402
from .test_mqtt import Inbox, do  # noqa: E402

SUBSCRIBED = {"accepted": True, "walk": "walk_v3.onnx", "stand": "stand_v1.onnx", "sitstand": "sitstand.onnx",
              "skills": ["kick_left", "roulade", "polite-bow", "sad"]}


class FakeRobotd:
    """robotd on 127.0.0.1: what it was asked, kept in order; the robot moves as robot.move says while it keeps
    coming (a 0.3 s deadman, like robotd's), and publishes its state to subscribers at the rate they asked."""

    def __init__(self, odometry=True, battery=64.0):
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.address = f"tcp://127.0.0.1:{self.server.getsockname()[1]}"
        self.lock = threading.Lock()
        self.calls = []  # (when, method, params, answered)
        self.x = self.y = self.yaw = 0.0
        self.twist = (0.0, 0.0, 0.0)
        self.twist_at = -1e9
        self.applied = (0.0, 0.0, 0.0)
        self.odometry = odometry
        self.battery = battery
        self.fallen = False
        self.picked_up = False
        self.petting = False
        self.noises = 0
        self.limit = None  # a reason robotd applies nothing of a move ("limp")
        self.speed_factor = 1.0  # robotd applies less than asked (its own speed limit): the odometry shows it
        self.do_refusal = None
        self.flashlight = False
        self.hello_refused = False
        self.subscribers = []
        self.connections = []
        self.done = False
        threading.Thread(target=self._accept, daemon=True).start()
        threading.Thread(target=self._physics, daemon=True).start()

    # ── What the tests read ──
    def methods(self, since=0.0):
        with self.lock:
            return [method for at, method, _, _ in self.calls if at >= since]

    def moves_since(self, since):
        with self.lock:
            return [(at, params) for at, method, params, _ in self.calls if method == "robot.move" and at >= since]

    def stops_since(self, since):
        with self.lock:
            return [at for at, method, _, _ in self.calls if method == "robot.stop" and at >= since]

    def stop(self):
        self.done = True
        for sock in [self.server, *self.subscribers]:
            try:
                sock.close()
            except OSError:
                pass

    def drop_everyone(self):
        """robotd restarted (an update): every connection ends."""
        with self.lock:
            connections, self.subscribers = list(self.connections), []
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
                conn.close()
            except OSError:
                pass

    # ── robotd ──
    def _accept(self):
        while not self.done:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with self.lock:
                self.connections.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        buffer = b""
        try:
            while not self.done:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self._handle(conn, json.loads(line))
        except OSError:
            return
        finally:
            with self.lock:
                if conn in self.subscribers:
                    self.subscribers.remove(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _handle(self, conn, message):
        method, params, ident = message.get("method"), message.get("params"), message.get("id")
        answer = self._answer(conn, method, params or {}) if ident is not None else None
        if method == "robot.move" and ident is None:
            with self.lock:
                self.twist = (float(params["vx"]), float(params["vy"]), float(params["vyaw"]))
                self.twist_at = time.monotonic()
        with self.lock:
            self.calls.append((time.monotonic(), method, params, ident is not None))
        if ident is not None:
            reply = {"jsonrpc": "2.0", "id": ident, **({"error": answer[1]} if answer[0] == "error" else {"result": answer[1]})}
            try:
                conn.sendall((json.dumps(reply) + "\n").encode())
            except OSError:
                pass

    def _answer(self, conn, method, params):
        accepted = {"accepted": True}
        if method == "hello":
            return ("error", {"code": -32601, "message": "method not found"}) if self.hello_refused else ("ok", {"api_version": 78})
        if method == "robot.subscribe":
            with self.lock:
                self.subscribers.append(conn)
            threading.Thread(target=self._publish, args=(conn, int(params.get("hz") or 50)), daemon=True).start()
            return "ok", SUBSCRIBED
        if method == "robot.stop":
            with self.lock:
                self.twist, self.twist_at = (0.0, 0.0, 0.0), time.monotonic()
            return "ok", accepted
        if method == "robot.do":
            if self.do_refusal:
                return "ok", {"accepted": False, "reason": self.do_refusal}
            if params.get("skill") not in SUBSCRIBED["skills"] + ["sit_toggle"]:
                return "ok", {"accepted": False, "reason": f"no skill named {params.get('skill')}"}
            return "ok", accepted
        if method == "robot.sound":
            return "ok", accepted
        if method == "robot.look":
            return "ok", {"head": {"neck_pitch": 0.0, "head_pitch": 0.1, "head_yaw": 0.6, "head_roll": 0.0},
                          "clamped": params.get("y", 0) > 0.25}
        if method == "robot.flashlight":
            return "ok", {"accepted": False, "reason": "this board has no flashlight"} if not self.flashlight else accepted
        if method == "robot.relax":  # the real robotd takes it (and drops the robot): chrysty must never send it
            return "ok", accepted
        if method in ("robot.init", "robot.rest"):
            with self.lock:
                self.fallen = False
            return "ok", accepted
        if method == "robot.health":
            return "ok", {"healthy": True, **({"battery": {"volts": 7.4, "percent": self.battery}} if self.battery is not None else {})}
        return "error", {"code": -32601, "message": f"method not found: {method}"}

    def _physics(self):
        last = time.monotonic()
        while not self.done:
            time.sleep(0.01)
            now = time.monotonic()
            dt, last = now - last, now
            with self.lock:
                fresh = now - self.twist_at < 0.3
                if fresh and not self.fallen and not self.limit:
                    vx, vy, vyaw = (value * self.speed_factor for value in self.twist)
                    self.applied = (vx, vy, vyaw)
                    self.x += (vx * math.cos(self.yaw) - vy * math.sin(self.yaw)) * dt
                    self.y += (vx * math.sin(self.yaw) + vy * math.cos(self.yaw)) * dt
                    self.yaw = math.atan2(math.sin(self.yaw + vyaw * dt), math.cos(self.yaw + vyaw * dt))
                else:
                    self.applied = (0.0, 0.0, 0.0)

    def _state(self):
        with self.lock:
            stale = time.monotonic() - self.twist_at >= 0.3 and any(self.twist)
            moving = any(abs(v) > 1e-3 for v in self.applied)
            state = {
                "t": time.monotonic(),
                "move": {"requested": list(self.twist), "applied": list(self.applied),
                         **({"limited_by": [self.limit]} if self.limit else {"limited_by": ["deadman"]} if stale else {})},
                "head": [0.0, 0.0, 0.0, 0.0],
                "policy": "held" if self.fallen else "walk" if moving else "stand",
                "safety": {"fallen": self.fallen, "limp": False, "gravity": [0, 0, -9.8], "picked_up": self.picked_up},
                "loop": {"hz": 50.0, "missed": 0},
                "joints": [], "targets": [],
                "hearing": {"petting": self.petting, "noises": self.noises, "voices": 0},
            }
            if self.odometry:
                state["odom"] = {"position": [self.x, self.y, 0.2], "yaw": self.yaw}
        return state

    def _publish(self, conn, hz):
        while not self.done:
            with self.lock:
                if conn not in self.subscribers:
                    return
            try:
                conn.sendall((json.dumps({"jsonrpc": "2.0", "method": "robot.state", "params": self._state()}) + "\n").encode())
            except OSError:
                return
            time.sleep(1 / hz)


class Frames(http.server.BaseHTTPRequestHandler):
    picture = _png(32, 24, (200, 30, 30))

    def do_GET(self):  # noqa: N802 (http.server's name)
        if self.path != "/frame":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(self.picture)))
        self.end_headers()
        self.wfile.write(self.picture)

    def log_message(self, *args):
        pass


class MicroduckTest(unittest.TestCase):
    def setUp(self):
        microduck.STATE_HZ = 20  # robotd decimates for the bridge; 20 a second keeps the tests short
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.said = []
        self.device = Device(code="K7Q-29F", name="Duck", line=self.line.url, key_file=os.path.join(self.folder, "duck.key"),
                             log=self.said.append)
        self.inbox = Inbox(self.line)
        self.robot = FakeRobotd()
        self.closed = threading.Event()
        self.frames = None

    def tearDown(self):
        microduck.STATE_HZ, microduck.NOISE_EVERY, microduck.QUIET_AFTER_SOUND = 5, 10.0, 3.0
        self.closed.set()
        self.device.close()
        self.robot.stop()
        self.line.stop()
        if self.frames:
            self.frames.shutdown()
            self.frames.server_close()
        shutil.rmtree(self.folder, ignore_errors=True)

    def start(self, frames=None, **options):
        self.control = microduck.Robotd(self.robot.address).connect()
        self.duck = microduck.Duck(self.device, self.control, frames=frames, say=self.said.append, **options)
        ready = threading.Event()

        def subscribed(result):
            self.duck.subscribed(result)
            ready.set()

        threading.Thread(target=microduck._state_loop, args=(self.robot.address, self.duck, self.closed, self.said.append,
                                                             subscribed), daemon=True).start()
        self.assertTrue(ready.wait(5), "robotd answers the subscription")
        self.duck.offer()
        self.device.start()
        hello = self.inbox.hello()
        self.heard_odometry()
        return hello

    def heard_odometry(self):
        deadline = time.monotonic() + 3
        while self.duck._fresh_odom() is None and time.monotonic() < deadline:
            time.sleep(0.02)

    def settle(self, seconds=0.6):
        """Takes in what the line gets in the next moments (the inbox's lists hold only what was taken)."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                self.inbox.seen.append(self.line.received.get(timeout=0.05))
            except queue.Empty:
                pass

    def until(self, test, what, seconds=5.0):
        deadline = time.monotonic() + seconds
        while not test():
            if time.monotonic() > deadline:
                raise AssertionError(f"never: {what}")
            time.sleep(0.02)

    def test_the_duck_in_chrysty(self):
        hello = self.start(frames="http://127.0.0.1:9/frame")
        commands = {c["name"]: c for c in hello["commands"]}
        self.assertEqual(list(commands), ["walk", "turn", "stop", "do", "sound", "look", "light", "stand_up", "rest", "snap"])
        self.assertEqual(commands["walk"]["args"], ["meters", "speed"])
        self.assertEqual((commands["walk"]["risky"], commands["walk"]["moves"]), (None, True), "not marked: chrysty's AI judges")
        self.assertEqual((commands["do"]["risky"], commands["do"]["moves"]), (None, True))
        self.assertEqual(commands["do"]["about"], "Do one of its moves: kick_left, roulade, polite-bow, sad, sit_toggle",
                         "the moves its robotd names, sit and stand when it has the network")
        for name in ("stand_up", "rest"):
            self.assertEqual(commands[name]["risky"], True, f"{name} waits for its owner's tap")
        for name in ("stop", "sound", "light", "snap"):
            self.assertEqual((commands[name]["risky"], commands[name]["moves"]), (False, False), name)
        self.assertEqual(commands["look"]["risky"], False)
        self.assertNotIn("relax", commands)
        self.assertEqual([r["name"] for r in hello["readings"]], ["battery", "posture"])
        self.assertEqual([e["name"] for e in hello["events"]], ["fell", "picked_up", "petted", "noise", "battery_low"])
        self.assertIn("hello", self.robot.methods(), "chrysty names itself to robotd")

    def test_walks_and_turns_by_its_odometry(self):
        self.start(turn_speed=1.2)
        started = time.monotonic()
        do(self.line, "cmd-1", "walk", meters=0.3, speed=0.3)
        done = self.inbox.done("cmd-1")
        self.assertTrue(done["ok"], done)
        self.assertRegex(done["v"], r"^walked 0\.\d\d m$")
        self.assertAlmostEqual(self.robot.x, 0.3, delta=0.06)
        moves = self.robot.moves_since(started)
        self.assertGreater(len(moves), 10, "robot.move keeps coming while it walks (its deadman)")
        self.assertTrue(all(params == {"vx": 0.3, "vy": 0.0, "vyaw": 0.0} for _, params in moves))
        gaps = [b[0] - a[0] for a, b in zip(moves, moves[1:])]
        self.assertLess(max(gaps), 0.2, "never quiet long enough for robotd's deadman to stop it mid-walk")
        self.assertTrue(self.robot.stops_since(moves[-1][0]), "robot.stop after the last move")

        do(self.line, "cmd-2", "turn", degrees=90)
        done = self.inbox.done("cmd-2")
        self.assertTrue(done["ok"], done)
        self.assertRegex(done["v"], r"^turned \d+°$")
        self.assertAlmostEqual(math.degrees(self.robot.yaw), -90, delta=10, msg="to the right: clockwise")
        do(self.line, "cmd-3", "walk", meters=-0.2)
        self.assertTrue(self.inbox.done("cmd-3")["ok"])
        self.assertAlmostEqual(self.robot.y, 0.2, delta=0.06, msg="back, facing right")

        self.robot.speed_factor = 0.5  # robotd's own limit: half of what is asked; the odometry says when it is there
        do(self.line, "cmd-4", "walk", meters=0.2, speed=0.2)
        done = self.inbox.done("cmd-4")
        self.assertTrue(done["ok"], done)
        self.assertAlmostEqual(float(done["v"].split()[1]), 0.2, delta=0.04)

        do(self.line, "cmd-5", "walk", meters=40)
        refused = self.inbox.done("cmd-5")
        self.assertEqual((refused["ok"], "meters: -3 to 3" in refused["err"]), (False, True), refused)

    def test_a_turn_across_the_back_counts_every_degree(self):
        self.start(turn_speed=2.0)
        do(self.line, "cmd-1", "turn", degrees=-270)
        done = self.inbox.done("cmd-1")
        self.assertTrue(done["ok"], done)
        self.assertAlmostEqual(float(done["v"].split()[1].rstrip("°")), 270, delta=12)
        self.assertAlmostEqual(math.degrees(self.robot.yaw), -90, delta=12, msg="270 left is 90 right")

    def test_without_odometry_it_walks_by_time(self):
        self.robot.odometry = False
        self.start()
        do(self.line, "cmd-1", "walk", meters=0.15, speed=0.3)
        done = self.inbox.done("cmd-1")
        self.assertTrue(done["ok"], done)
        self.assertRegex(done["v"], r"^walked 0\.\d s \(no odometry\)$")

    def test_odometry_gone_quiet_stops_the_walk(self):
        self.start()
        do(self.line, "cmd-1", "walk", meters=2)
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "ack" and m.get("id") == "cmd-1", "cmd-1 taken")
        time.sleep(0.4)
        self.robot.odometry = False
        done = self.inbox.done("cmd-1")
        self.assertEqual(done["ok"], False)
        self.assertIn("its odometry went quiet", done["err"])

    def test_a_move_robotd_wont_make_says_why(self):
        self.start()
        self.robot.limit = "limp"
        do(self.line, "cmd-1", "walk", meters=1)
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], done["err"]), (False, "RuntimeError: it isn't moving: limp"))

    def test_stop_and_a_lost_line_stop_it_at_once(self):
        self.start()
        do(self.line, "cmd-1", "walk", meters=2)
        time.sleep(0.5)
        stopped = time.monotonic()
        self.line.send({"t": "stop", "by": "Maya"})
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], done["err"]), (False, "stopped"))
        self.until(lambda: self.robot.stops_since(stopped), "robot.stop")
        self.assertLess(self.robot.stops_since(stopped)[0] - stopped, 0.3, "robot.stop within a moment")
        time.sleep(0.3)
        self.assertFalse([p for at, p in self.robot.moves_since(self.robot.stops_since(stopped)[0] + 0.05) if any(p.values())],
                         "nothing moves after it")

        do(self.line, "cmd-2", "walk", meters=2)
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "ack" and m.get("id") == "cmd-2", "cmd-2 taken")
        time.sleep(0.4)
        cut = time.monotonic()
        self.line.cut()
        self.until(lambda: self.robot.stops_since(cut), "robot.stop after a lost line", seconds=2)
        self.assertLess(self.robot.stops_since(cut)[0] - cut, 0.6, "a lost line stops it at once")
        self.assertNotIn("robot.relax", self.robot.methods(), "never let go of the joints")

        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "hello" and m is not self.inbox.hello(), "back on the line",
                        seconds=15)
        do(self.line, "cmd-3", "do", move="roulade")  # a move robotd runs by itself: Stop still stops it
        self.assertEqual(self.inbox.done("cmd-3")["v"], "doing roulade")
        pressed = time.monotonic()
        self.line.send({"t": "stop", "by": "Maya"})
        self.until(lambda: self.robot.stops_since(pressed), "robot.stop for a Stop while it does a move", seconds=2)
        self.assertLess(self.robot.stops_since(pressed)[0] - pressed, 0.3)

    def test_falls_and_what_it_hears_and_feels(self):
        self.start()
        do(self.line, "cmd-1", "walk", meters=2)
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "ack" and m.get("id") == "cmd-1", "cmd-1 taken")
        time.sleep(0.3)
        with self.robot.lock:
            self.robot.fallen = True
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], done["err"]), (False, "RuntimeError: it fell over"))
        fell = self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e" and m["n"] == "fell", "the fall")
        self.assertEqual(fell["d"], {"walk": "walk_v3.onnx", "policy": "held", "walking": True}, "which walking network fell")
        self.inbox.reading("posture", "fallen")
        do(self.line, "cmd-2", "walk", meters=0.2)
        self.assertEqual(self.inbox.done("cmd-2")["err"], "RuntimeError: it has fallen over: stand_up first")
        do(self.line, "cmd-3", "stand_up")
        self.assertEqual(self.inbox.done("cmd-3")["v"], "standing up")
        self.inbox.reading("posture", "standing")

        with self.robot.lock:
            self.robot.picked_up = True
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e" and m["n"] == "picked_up", "picked up")
        self.inbox.reading("posture", "picked up")
        with self.robot.lock:
            self.robot.picked_up = False
            self.robot.petting = True
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e" and m["n"] == "petted", "petted")
        with self.robot.lock:
            self.robot.petting = False
        time.sleep(0.2)
        with self.robot.lock:
            self.robot.petting = True  # again within the minute: one event
        microduck.NOISE_EVERY, microduck.QUIET_AFTER_SOUND = 0.0, 1.0  # (10 s and 3 s on a duck)
        with self.robot.lock:
            self.robot.noises += 1
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e" and m["n"] == "noise", "a bang")
        do(self.line, "cmd-4", "sound", kind="greet")
        self.assertEqual(self.inbox.done("cmd-4")["v"], "greet")
        with self.robot.lock:
            self.robot.noises += 1  # its own quack: not a bang
        time.sleep(1.2)
        with self.robot.lock:
            self.robot.noises += 1
        self.inbox.wait(lambda m: len([e for e in self.inbox.events() if e["n"] == "noise"]) >= 2, "a second bang")
        self.settle(1.0)
        self.assertEqual([e["n"] for e in self.inbox.events() if e["n"] in ("petted", "noise")], ["petted", "noise", "noise"],
                         "one pat a minute; its own quack is not a bang")

    def test_battery_from_its_health(self):
        self.start()
        self.duck.on_health(self.control.request("robot.health"))
        self.inbox.reading("battery", 64)
        self.robot.battery = 28.6
        self.duck.on_health(self.control.request("robot.health"))
        self.inbox.reading("battery", 29)
        low = self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e" and m["n"] == "battery_low", "battery low")
        self.assertEqual(low["d"], {"percent": 29})
        self.robot.battery = None  # not known (a bus that can't answer): never an empty battery
        self.duck.on_health(self.control.request("robot.health"))
        self.settle()
        self.assertEqual(self.inbox.readings_of("battery"), [64, 29])

    def test_moves_sounds_looks_and_refusals(self):
        self.start()
        do(self.line, "cmd-1", "do", move="polite-bow")
        self.assertEqual(self.inbox.done("cmd-1")["v"], "doing polite-bow")
        do(self.line, "cmd-2", "do", move="backflip")
        refused = self.inbox.done("cmd-2")
        self.assertEqual(refused["ok"], False)
        self.assertIn("no move named 'backflip'", refused["err"])
        self.robot.do_refusal = "roulade is still holding the robot"
        do(self.line, "cmd-3", "do", move="sad")
        self.assertEqual(self.inbox.done("cmd-3")["err"], "RuntimeError: refused: roulade is still holding the robot",
                         "robotd's reason")
        do(self.line, "cmd-4", "look", where="left")
        self.assertEqual(self.inbox.done("cmd-4")["v"], "looking left (as far as it turns)")
        do(self.line, "cmd-5", "light", color="green")
        self.assertEqual(self.inbox.done("cmd-5")["err"], "RuntimeError: refused: this board has no flashlight")
        do(self.line, "cmd-6", "sound", kind="wheee")
        self.assertIn("kind: one of greet", self.inbox.done("cmd-6")["err"])
        with self.assertRaises(microduck.RobotdError):
            self.control.request("robot.relax")
        with self.assertRaises(microduck.RobotdError):
            self.control.notify("robot.shutdown", {})
        self.assertNotIn("robot.relax", self.robot.methods())
        self.assertNotIn("robot.shutdown", self.robot.methods())

    def test_snap_sends_its_camera_picture(self):
        self.frames = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Frames)
        threading.Thread(target=self.frames.serve_forever, daemon=True).start()
        self.start(frames=f"http://127.0.0.1:{self.frames.server_address[1]}/frame")
        do(self.line, "cmd-1", "snap")
        self.assertEqual(self.inbox.done("cmd-1")["v"], "sent")
        frame = self.inbox.wait(lambda m: isinstance(m, tuple) and m[0] == "photo", "the photo")
        header, data = read_frame(frame[1])
        self.assertEqual(header["t"], "photo")
        self.assertEqual(data, Frames.picture)

    def test_snap_without_its_camera_says_so(self):
        self.start(frames="http://127.0.0.1:9/frame")
        do(self.line, "cmd-1", "snap")
        done = self.inbox.done("cmd-1")
        self.assertEqual(done["ok"], False)
        self.assertIn("no picture from its camera", done["err"])

    def test_robotd_restarts_and_it_comes_back(self):
        self.start()
        self.robot.drop_everyone()
        self.until(lambda: self.control.closed.is_set(), "the control connection sees robotd go")
        self.control.connect()
        self.until(lambda: len([m for m in self.robot.methods() if m == "robot.subscribe"]) >= 2, "subscribed again", seconds=6)
        do(self.line, "cmd-1", "walk", meters=0.2, speed=0.3)
        self.assertTrue(self.inbox.done("cmd-1")["ok"])

    def test_values(self):
        self.start()
        for args, err in (({"meters": "far"}, "meters: a number"), ({"meters": 0}, "not 0"), ({"meters": float("nan")}, "a number")):
            with self.assertRaises(ValueError) as caught:
                self.duck.walk(**args)
            self.assertIn(err, str(caught.exception))
        with self.assertRaises(ValueError):
            self.duck.turn(1000)
        with self.assertRaises(ValueError):
            microduck.Duck(self.device, self.control, max_speed=2)


class RobotdConnectionTest(unittest.TestCase):
    def test_an_old_robotd_without_hello_still_works(self):
        robot = FakeRobotd()
        robot.hello_refused = True
        try:
            link = microduck.Robotd(robot.address).connect()
            self.assertEqual(link.request("robot.stop"), {"accepted": True})
            link.close()
        finally:
            robot.stop()

    def test_a_request_robotd_never_answers_fails_and_a_dropped_one_says_so(self):
        quiet = socket.socket()
        quiet.bind(("127.0.0.1", 0))
        quiet.listen(1)
        try:
            link = microduck.Robotd(f"tcp://127.0.0.1:{quiet.getsockname()[1]}", timeout=0.3).connect()
            with self.assertRaises(microduck.RobotdError) as caught:
                link.request("robot.stop")
            self.assertIn("didn't answer", str(caught.exception))
            link.close()
            with self.assertRaises(microduck.RobotdError):
                link.request("robot.stop")
        finally:
            quiet.close()

    def test_unreachable_robotd(self):
        with self.assertRaises(OSError):
            microduck.Robotd("tcp://127.0.0.1:9", timeout=0.5).connect()


class MicroduckCommandLineTest(unittest.TestCase):
    def test_the_program_offers_the_duck_and_walks_it(self):
        robot = FakeRobotd()
        line = FakeLine()
        folder = tempfile.mkdtemp()
        program = Program(["microduck", "--robotd", robot.address, "--line", line.url, "--code", "K7Q-29F",
                           "--key-file", os.path.join(folder, "duck.key"), "--no-camera"])
        try:
            program.said("microduck: walking network walk_v3.onnx; moves: kick_left, roulade, polite-bow, sad, sit_toggle",
                         timeout=10)
            inbox = Inbox(line)
            hello = inbox.hello()
            self.assertNotIn("snap", [c["name"] for c in hello["commands"]], "--no-camera: no snap")
            inbox.reading("battery", 64)
            do(line, "cmd-1", "walk", meters=0.2, speed=0.3)
            done = inbox.done("cmd-1")
            self.assertTrue(done["ok"], done)
            self.assertAlmostEqual(robot.x, 0.2, delta=0.06)
        finally:
            program.stop()
            robot.stop()
            line.stop()
            shutil.rmtree(folder, ignore_errors=True)

    def test_it_waits_for_robotd(self):
        line = FakeLine()
        folder = tempfile.mkdtemp()  # its key and its journal there, never in this computer's ~/.chrysty
        program = Program(["microduck", "--robotd", "tcp://127.0.0.1:9", "--line", line.url, "--code", "K7Q-29F",
                           "--key-file", os.path.join(folder, "duck.key")])
        try:
            program.said("microduck: robotd at tcp://127.0.0.1:9:", timeout=10)
            time.sleep(1)
            self.assertTrue(line.received.empty(), "no hello before robotd answers")
        finally:
            program.stop()
            line.stop()
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
