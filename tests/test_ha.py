"""chrysty ha: Home Assistant's entities as one device, against a pretend Home Assistant on this computer (its REST API
and its WebSocket API, as Home Assistant's developer docs describe them), and a line on this computer."""

import base64
import hashlib
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from chrysty import check  # noqa: E402
from chrysty.device import Device  # noqa: E402
from chrysty.ha import Ha, Home, watch  # noqa: E402
from chrysty.localline import LocalLine  # noqa: E402

TOKEN = "ha-test-token"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00" + b"\x00" * 40 + b"\xff\xd9"


def entity(entity_id, state, **attributes):
    return {"entity_id": entity_id, "state": state, "attributes": attributes}


STATES = [
    entity("light.kitchen", "off", friendly_name="Kitchen"),
    entity("light.living_room_lamp", "on", friendly_name="Living room lamp"),
    entity("fan.ceiling", "off", friendly_name="Ceiling fan"),
    entity("switch.kettle", "off", friendly_name="Kettle"),
    entity("lock.front_door", "locked", friendly_name="Front door"),
    entity("cover.living_room_blinds", "open", friendly_name="Living room blinds", device_class="blind"),
    entity("cover.garage", "closed", friendly_name="Garage door", device_class="garage"),
    entity("cover.side_gate", "closed", friendly_name="Side gate"),  # no class: may be a gate, so the owner's tap
    entity("cover.bedroom_shutter", "open", friendly_name="Bedroom shutter", device_class="shutter"),
    entity("climate.living_room", "heat", friendly_name="Thermostat", temperature=20),
    entity("vacuum.roomba", "docked", friendly_name="Roomba"),
    entity("scene.movie_night", "2026-01-01T00:00:00", friendly_name="Movie night"),
    entity("sensor.living_room_temperature", "21.4", friendly_name="Living room temperature", unit_of_measurement="°C",
           device_class="temperature"),
    entity("sensor.power", "312", friendly_name="Power", unit_of_measurement="W"),
    entity("sensor.weather_text", "sunny", friendly_name="Weather"),  # text: not a reading
    entity("binary_sensor.hallway_motion", "off", friendly_name="Hallway motion", device_class="motion"),
    entity("binary_sensor.washer_running", "on", friendly_name="Washer running", device_class="running"),
    entity("event.doorbell", "unknown", friendly_name="Doorbell", device_class="doorbell", event_type=None),
    entity("camera.front_door", "idle", friendly_name="Front door camera"),
    entity("alarm_control_panel.home", "armed_away", friendly_name="Alarm"),  # never offered
]


class FakeHomeAssistant:
    def __init__(self):
        self.states = {state["entity_id"]: json.loads(json.dumps(state)) for state in STATES}
        self.calls = []
        self.odd = set()          # entity ids answered with a page, not JSON
        self.slow = set()         # entity ids Home Assistant takes long to answer
        self.sockets = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _json(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self):
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self._json(401, {"message": "Unauthorized"})
                    return False
                return True

            def do_GET(self):  # noqa: N802
                if self.path == "/api/websocket":
                    return self._websocket()
                if not self._authorized():
                    return None
                if self.path == "/api/states":
                    with fake.lock:
                        return self._json(200, list(fake.states.values()))
                if self.path.startswith("/api/camera_proxy/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(JPEG)))
                    self.end_headers()
                    self.wfile.write(JPEG)
                    return None
                return self._json(404, {"message": "Not found"})

            def do_POST(self):  # noqa: N802
                if not self._authorized():
                    return None
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                _, _, domain, service = self.path.split("/", 4)[1:]
                with fake.lock:
                    fake.calls.append((domain, service, body))
                if body.get("entity_id") in fake.slow:
                    time.sleep(6)
                if body.get("entity_id") in fake.odd:
                    page = b"<html>proxy</html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                    return None
                return self._json(200, [])

            def _websocket(self):
                accept = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                                  f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
                self.wfile.flush()
                conn = self.connection
                fake.send(conn, {"type": "auth_required", "ha_version": "2026.12.0"})
                buffer = bytearray()
                while True:
                    frame = LocalLine._frame(buffer)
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
                    if opcode == 0x8:
                        return
                    message = json.loads(payload)
                    if message.get("type") == "auth":
                        ok = message.get("access_token") == TOKEN
                        fake.send(conn, {"type": "auth_ok" if ok else "auth_invalid"})
                    elif message.get("type") == "subscribe_events":
                        fake.send(conn, {"id": message["id"], "type": "result", "success": True})
                        with fake.lock:
                            fake.sockets.append(conn)
                    elif message.get("type") == "ping":
                        fake.send(conn, {"id": message["id"], "type": "pong"})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def send(conn, message):
        data = json.dumps(message).encode()
        header = bytes([0x81, len(data)]) if len(data) < 126 else bytes([0x81, 126]) + struct.pack(">H", len(data))
        conn.sendall(header + data)

    def change(self, entity_id, state, **attributes):
        with self.lock:
            old = self.states[entity_id]
            new = {"entity_id": entity_id, "state": state, "attributes": {**old["attributes"], **attributes}}
            self.states[entity_id] = new
            sockets = list(self.sockets)
        for conn in sockets:
            self.send(conn, {"id": 1, "type": "event", "event": {"event_type": "state_changed",
                                                                  "data": {"entity_id": entity_id, "old_state": old, "new_state": new}}})

    def stop(self):
        self.server.shutdown()


class HomeAssistantTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeHomeAssistant()
        self.line = LocalLine()
        self.keys = tempfile.TemporaryDirectory()
        self.said = []
        self.device = Device(code="HA-TST", name="Home", line=self.line.url, key_file=os.path.join(self.keys.name, "home.key"),
                             log=self.said.append)
        self.home = Home(self.device, Ha(self.fake.url, TOKEN), self.said.append, camera="camera.front_door")
        self.left = self.home.plan(Ha(self.fake.url, TOKEN).states())
        self.device.start()
        self.assertTrue(self.device.connected.wait(10))
        self.hello = self.line.next("hello", 5)
        self.watching = threading.Thread(target=watch, args=(self.home, self.fake.url, TOKEN, self.said.append,
                                                             self.device._closed, 0.5), daemon=True)
        self.watching.start()

    def tearDown(self):
        self.device.close(wait=1)
        self.fake.stop()
        self.line.stop()
        self.keys.cleanup()

    def do(self, name, args=None):
        self.line.send({"t": "do", "id": f"ha-{name}-{time.monotonic()}", "name": name, "args": args or {}, "limit": 30, "by": "test"})
        while True:
            message = self.line.next(None, 5)
            self.assertIsNotNone(message, f"{name}: no answer")
            if message.get("t") == "done":
                return message

    def test_the_hello_offers_a_command_per_kind(self):
        commands = {command["name"]: command for command in self.hello["commands"]}
        self.assertEqual(set(commands), {"turn_on", "turn_off", "switch_on", "switch_off", "lock", "unlock", "open", "close",
                                         "open_door", "close_door", "set_temperature", "clean", "dock", "run", "snap"})
        self.assertIs(commands["unlock"]["risky"], True)
        self.assertIs(commands["lock"]["risky"], False)
        self.assertIs(commands["open_door"]["risky"], True)
        self.assertIsNone(commands["switch_on"]["risky"])  # a plug can power anything: chrysty's AI judges
        self.assertIn("Kitchen", commands["turn_on"]["about"])
        self.assertIs(commands["dock"]["moves"], True)
        self.assertEqual(commands["dock"]["args"], [])
        readings = {item["name"]: item for item in self.hello["readings"]}
        self.assertEqual(readings["living_room_temperature"]["unit"], "°C")
        self.assertNotIn("weather_text", readings)
        self.assertEqual({item["name"] for item in self.hello["events"]}, {"hallway_motion", "doorbell"})
        report = check.Report(out=lambda text: None)
        check.check_hello(self.hello, report)
        self.assertEqual(report.fixes, 0, report.lines)

    def test_commands_call_home_assistant(self):
        self.assertTrue(self.do("turn_on", {"thing": "kitchen", "brightness": 40})["ok"])
        self.assertTrue(self.do("unlock", {"thing": "Front door"})["ok"])
        self.assertTrue(self.do("set_temperature", {"thing": "thermostat", "degrees": 21.5})["ok"])
        self.assertTrue(self.do("dock")["ok"])
        refused = self.do("turn_on", {"thing": "garage"})
        self.assertFalse(refused["ok"])
        self.assertIn("no light/fan named", refused["err"])
        self.assertEqual(self.fake.calls, [
            ("light", "turn_on", {"entity_id": "light.kitchen", "brightness_pct": 40}),
            ("lock", "unlock", {"entity_id": "lock.front_door"}),
            ("climate", "set_temperature", {"entity_id": "climate.living_room", "temperature": 21.5}),
            ("vacuum", "return_to_base", {"entity_id": "vacuum.roomba"}),
        ])

    def test_snap_sends_the_camera_s_picture(self):
        self.assertTrue(self.do("snap")["ok"])
        photo = self.line.next("photo", 5)
        self.assertIsNotNone(photo)
        self.assertEqual(photo["data"][:3], b"\xff\xd8\xff")

    def test_changes_become_readings_and_events(self):
        deadline = time.monotonic() + 5
        while not self.fake.sockets and time.monotonic() < deadline:
            time.sleep(0.05)
        self.line.drain()
        self.fake.change("sensor.living_room_temperature", "22.0")
        self.fake.change("binary_sensor.hallway_motion", "on")
        self.fake.change("event.doorbell", "2026-12-16T10:00:00", event_type="ring")
        seen = []
        end = time.monotonic() + 5
        while time.monotonic() < end and len([m for m in seen if m.get("t") == "e"]) < 2:
            message = self.line.next(None, 0.3)
            if message:
                seen.append(message)
        readings = {}
        for message in seen:
            if message.get("t") == "r":
                readings.update(message["r"])
        self.assertEqual(readings.get("living_room_temperature"), 22)
        self.assertIs(readings.get("hallway_motion"), True)
        events = [(m["n"], m.get("d")) for m in seen if m.get("t") == "e"]
        self.assertIn(("hallway_motion", {}), events)
        self.assertIn(("doorbell", {"type": "ring"}), events)

    def test_stop_stops_what_moves(self):
        self.line.send({"t": "stop", "by": "test"})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(self.fake.calls) < 3:
            time.sleep(0.05)
        self.assertIn(("cover", "stop_cover", {"entity_id": "cover.garage"}), self.fake.calls)
        self.assertIn(("vacuum", "pause", {"entity_id": "vacuum.roomba"}), self.fake.calls)

    # Review 2026-12-16.
    def test_only_what_home_assistant_says_is_a_blind_opens_without_the_owner(self):
        commands = {command["name"]: command for command in self.hello["commands"]}
        self.assertIn("Bedroom shutter", commands["open"]["about"])
        self.assertNotIn("Side gate", commands["open"]["about"])
        self.assertNotIn("Garage", commands["open"]["about"])
        self.assertIn("Side gate", commands["open_door"]["about"])
        self.assertIs(commands["open_door"]["risky"], True)

    def test_stop_never_waits_long_and_one_odd_answer_stops_nothing_else(self):
        from chrysty.ha import HALT_SECONDS
        self.fake.slow.add("cover.garage")
        self.fake.odd.add("cover.living_room_blinds")
        started = time.monotonic()
        self.home.halt("stop")
        self.assertLess(time.monotonic() - started, HALT_SECONDS + 1.5)
        calls = list(self.fake.calls)
        self.assertIn(("vacuum", "pause", {"entity_id": "vacuum.roomba"}), calls)
        self.assertIn(("cover", "stop_cover", {"entity_id": "cover.bedroom_shutter"}), calls)

    def test_a_refused_token(self):
        with self.assertRaises(PermissionError):
            Ha(self.fake.url, "wrong").states()


if __name__ == "__main__":
    unittest.main()
