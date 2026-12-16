"""The MQTT bridge (2026-12-15, the device link's step 4) against a pretend broker and the pretend line:

    cd mugen/devices/python && py -3 -m unittest -v tests.test_mqtt

The pretend broker is written apart from chrysty's client (its own framing and wildcards), so the two check each other.
A Zigbee home through Zigbee2MQTT's own device list (a door sensor, a fridge sensor, a plug, a button, a light, a lock,
a thermostat) becomes one device's readings, events and commands; a press the broker kept from before is never a new
press; a cut connection comes back by itself; Tasmota and Shelly topics named by hand work from the command line.
"""

import json
import os
import queue
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from chrysty import Device, mqtt  # noqa: E402

from .test_bridges import Program  # noqa: E402
from .test_device import FakeLine  # noqa: E402


def matches(pattern, topic):
    """MQTT's wildcards, the pretend broker's own way: + is one level, a last # is the rest (and the level above)."""
    if pattern == "#":
        return True
    if pattern.endswith("/#") and topic == pattern[:-2]:
        return True
    expression = "/".join("[^/]*" if part == "+" else ".*" if part == "#" else re.escape(part) for part in pattern.split("/"))
    return re.fullmatch(expression, topic) is not None


class FakeBroker:
    """A small MQTT 3.1.1 broker on 127.0.0.1: it checks a user name and password when given one, keeps retained
    messages and sends them on subscribing, sends each message to the clients whose filters match, records what clients
    publish and acknowledge, and can cut every connection."""

    def __init__(self, user=None, password=None):
        self.user, self.password = user, password
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.url = f"mqtt://127.0.0.1:{self.port}"
        self.retained = {}
        self.published = queue.Queue()
        self.acks = queue.Queue()
        self.subscriptions = Counter()
        self.clients = {}
        self.lock = threading.Lock()
        self.connects = 0
        self.running = True
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while self.running:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _recv(conn, count):
        data = b""
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:
                raise OSError("closed")
            data += chunk
        return data

    def _packet(self, conn):
        head = self._recv(conn, 1)[0]
        multiplier, length = 1, 0
        while True:
            byte = self._recv(conn, 1)[0]
            length += (byte & 127) * multiplier
            multiplier *= 128
            if byte < 128:
                break
        return head, self._recv(conn, length)

    @staticmethod
    def frame(head, body):
        size, out = len(body), bytearray([head])
        while True:
            digit, size = size % 128, size // 128
            out.append(digit | (128 if size else 0))
            if not size:
                return bytes(out) + body

    @staticmethod
    def _string(body, at):
        size = struct.unpack(">H", body[at:at + 2])[0]
        return body[at + 2:at + 2 + size].decode("utf-8"), at + 2 + size

    def _message(self, topic, message, retain=False, qos=0):
        data = message.encode("utf-8") if isinstance(message, str) else message
        name = topic.encode("utf-8")
        body = struct.pack(">H", len(name)) + name + (b"\x00\x07" if qos else b"") + data
        return self.frame(0x30 | (qos << 1) | (1 if retain else 0), body)

    def _serve(self, conn):
        try:
            head, body = self._packet(conn)
            if head != 0x10:
                return
            protocol, at = self._string(body, 0)
            flags = body[at + 1]
            _client, at = self._string(body, at + 4)
            user = password = None
            if flags & 0x80:
                user, at = self._string(body, at)
            if flags & 0x40:
                password, at = self._string(body, at)
            if protocol != "MQTT" or (self.user and (user, password) != (self.user, self.password)):
                conn.sendall(self.frame(0x20, b"\x00\x05" if self.user else b"\x00\x01"))
                return
            conn.sendall(self.frame(0x20, b"\x00\x00"))
            with self.lock:
                self.connects += 1
                self.clients[conn] = []
            while True:
                head, body = self._packet(conn)
                kind = head >> 4
                if kind == 8:  # SUBSCRIBE
                    at, filters = 2, []
                    while at < len(body):
                        topic, at = self._string(body, at)
                        filters.append(topic)
                        at += 1
                    conn.sendall(self.frame(0x90, body[:2] + b"\x00" * len(filters)))
                    with self.lock:
                        self.clients[conn].extend(filters)
                        kept = [(t, m) for t, m in self.retained.items() if any(matches(f, t) for f in filters)]
                    for topic, message in kept:
                        conn.sendall(self._message(topic, message, retain=True))
                    with self.lock:
                        self.subscriptions.update(filters)
                elif kind == 3:  # PUBLISH, QoS 0
                    topic, at = self._string(body, 0)
                    self.published.put((topic, body[at:]))
                elif kind == 4:  # PUBACK
                    self.acks.put(body)
                elif kind == 12:  # PINGREQ
                    conn.sendall(self.frame(0xD0, b""))
                elif kind == 14:  # DISCONNECT
                    return
        except (OSError, IndexError, struct.error, UnicodeDecodeError):
            pass
        finally:
            with self.lock:
                self.clients.pop(conn, None)
            try:
                conn.close()
            except OSError:
                pass

    def publish(self, topic, message, retain=False, qos=0):
        if retain:
            self.retained[topic] = message
        with self.lock:
            targets = [conn for conn, filters in self.clients.items() if any(matches(f, topic) for f in filters)]
        for conn in targets:
            try:
                conn.sendall(self._message(topic, message, qos=qos))
            except OSError:
                pass
        return len(targets)

    def subscribed(self, topic, times=1, seconds=8.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            with self.lock:
                if self.subscriptions[topic] >= times:
                    return
            time.sleep(0.02)
        raise AssertionError(f"{topic} never subscribed {times} times: {dict(self.subscriptions)}")

    def sent(self, seconds=5.0):
        return self.published.get(timeout=seconds)

    def cut(self):
        with self.lock:
            conns = list(self.clients)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def stop(self):
        self.running = False
        self.listener.close()
        self.cut()


class Inbox:
    """What the pretend line got, all kept, so a test waits for one thing without losing the others."""

    def __init__(self, line):
        self.line = line
        self.seen = []

    def wait(self, test, what, seconds=8.0):
        deadline = time.monotonic() + seconds
        while True:
            for message in self.seen:
                if test(message):
                    return message
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"never got {what}; last: {self.seen[-8:]}")
            try:
                self.seen.append(self.line.received.get(timeout=min(0.2, left)))
            except queue.Empty:
                pass

    def hello(self):
        return self.wait(lambda m: isinstance(m, dict) and m.get("t") == "hello", "the hello")

    def reading(self, name, value):
        return self.wait(lambda m: isinstance(m, dict) and m.get("t") == "r" and name in m["r"] and m["r"][name] == value
                         and type(m["r"][name]) is type(value), f"{name} = {value!r}")

    def done(self, command_id):
        return self.wait(lambda m: isinstance(m, dict) and m.get("t") == "done" and m.get("id") == command_id, f"{command_id} done")

    def events(self):
        return [m for m in self.seen if isinstance(m, dict) and m.get("t") == "e"]

    def readings_of(self, name):
        return [m["r"][name] for m in self.seen if isinstance(m, dict) and m.get("t") == "r" and name in m["r"]]


def do(line, command_id, name, **args):
    line.send({"t": "do", "id": command_id, "name": name, "args": args, "limit": 30, "by": "Maya"})


# Zigbee2MQTT's bridge/devices, as it lists these devices (trimmed to what chrysty reads).
DEVICES = [
    {"type": "Coordinator", "friendly_name": "Coordinator", "definition": None},
    {"type": "EndDevice", "friendly_name": "Back door", "definition": {"description": "Door and window sensor", "exposes": [
        {"type": "binary", "name": "contact", "property": "contact", "access": 1, "value_on": False, "value_off": True,
         "description": "Indicates if the contact is closed (= true) or open (= false)"},
        {"type": "numeric", "name": "battery", "property": "battery", "access": 1, "unit": "%", "description": "Remaining battery in %"},
        {"type": "numeric", "name": "linkquality", "property": "linkquality", "access": 1, "unit": "lqi"}]}},
    {"type": "EndDevice", "friendly_name": "Fridge sensor", "definition": {"description": "Temperature and humidity sensor", "exposes": [
        {"type": "numeric", "name": "temperature", "property": "temperature", "access": 1, "unit": "°C", "description": "Measured temperature value"},
        {"type": "numeric", "name": "humidity", "property": "humidity", "access": 1, "unit": "%", "description": "Measured relative humidity"}]}},
    {"type": "Router", "friendly_name": "Kettle", "definition": {"description": "Smart plug (with power monitoring)", "exposes": [
        {"type": "switch", "features": [
            {"type": "binary", "name": "state", "property": "state", "access": 7, "value_on": "ON", "value_off": "OFF",
             "value_toggle": "TOGGLE", "description": "On/off state of the switch"}]},
        {"type": "numeric", "name": "power", "property": "power", "access": 5, "unit": "W", "description": "Instantaneous measured power"},
        {"type": "enum", "name": "power_on_behavior", "property": "power_on_behavior", "access": 7, "values": ["off", "previous", "on"]}]}},
    {"type": "EndDevice", "friendly_name": "Kitchen button", "definition": {"description": "Wireless switch", "exposes": [
        {"type": "enum", "name": "action", "property": "action", "access": 1, "values": ["single", "double", "hold"],
         "description": "Triggered action (e.g. a button click)"},
        {"type": "numeric", "name": "battery", "property": "battery", "access": 1, "unit": "%", "description": "Remaining battery in %"}]}},
    {"type": "Router", "friendly_name": "Hall light", "definition": {"description": "Smart bulb", "exposes": [
        {"type": "light", "features": [
            {"type": "binary", "name": "state", "property": "state", "access": 7, "value_on": "ON", "value_off": "OFF",
             "value_toggle": "TOGGLE", "description": "On/off state of this light"},
            {"type": "numeric", "name": "brightness", "property": "brightness", "access": 7, "value_min": 0, "value_max": 254,
             "description": "Brightness of this light"},
            {"type": "composite", "name": "color_xy", "property": "color", "access": 7, "features": []}]},
        {"type": "enum", "name": "effect", "property": "effect", "access": 2, "values": ["blink", "breathe"]}]}},
    {"type": "EndDevice", "friendly_name": "Front door", "definition": {"description": "Smart lock", "exposes": [
        {"type": "lock", "features": [
            {"type": "binary", "name": "state", "property": "state", "access": 7, "value_on": "LOCK", "value_off": "UNLOCK",
             "description": "State of the lock"},
            {"type": "enum", "name": "lock_state", "property": "lock_state", "access": 1,
             "values": ["not_fully_locked", "locked", "unlocked"], "description": "Actual state of the lock"}]}]}},
    {"type": "Router", "friendly_name": "Living room", "definition": {"description": "Thermostat", "exposes": [
        {"type": "climate", "features": [
            {"type": "numeric", "name": "local_temperature", "property": "local_temperature", "access": 5, "unit": "°C",
             "description": "Current temperature measured on the device"},
            {"type": "numeric", "name": "occupied_heating_setpoint", "property": "occupied_heating_setpoint", "access": 7,
             "value_min": 5, "value_max": 30, "unit": "°C", "description": "Temperature setpoint"},
            {"type": "enum", "name": "system_mode", "property": "system_mode", "access": 7, "values": ["off", "heat", "auto"],
             "description": "Mode of this device"}]},
        {"type": "binary", "name": "child_lock", "property": "child_lock", "access": 3, "value_on": "LOCK", "value_off": "UNLOCK",
         "description": "Enables/disables physical input on the device"}]}},
]


class WireTest(unittest.TestCase):
    def test_lengths_and_wildcards(self):
        self.assertEqual([mqtt._length(n) for n in (0, 127, 128, 16383, 16384, 2097151)],
                         [b"\x00", b"\x7f", b"\x80\x01", b"\xff\x7f", b"\x80\x80\x01", b"\xff\xff\x7f"])
        self.assertEqual(mqtt.packet(0xC0), b"\xc0\x00")
        cases = [("zigbee2mqtt/+", "zigbee2mqtt/Back door", True), ("tele/#", "tele/a/b", True), ("a/+/c", "a/b/c", True),
                 ("a/+", "a/b/c", False), ("a/b", "a/b/c", False), ("#", "x/y", True), ("a/b", "a/b", True)]
        for pattern, topic, expected in cases:
            self.assertEqual(mqtt.topic_matches(pattern, topic), expected, (pattern, topic))
            self.assertEqual(matches(pattern, topic), expected, ("the pretend broker", pattern, topic))

    def test_what_a_message_says(self):
        self.assertIs(mqtt.value_at(b'{"POWER":"ON"}', "POWER"), True)
        self.assertEqual(mqtt.value_at(b'{"DS18B20":{"Id":"01","Temperature":4.5},"TempUnit":"C"}', "DS18B20.Temperature"), 4.5)
        self.assertEqual(mqtt.value_at(b"21.5", ""), 21.5)
        self.assertIs(mqtt.value_at(b"OFF", ""), False)
        self.assertEqual(mqtt.value_at(b'{"params":{"events":[{"component":"input:0","event":"single_push"}]}}',
                                       "params.events.0.event"), "single_push")
        self.assertIsNone(mqtt.value_at(b'{"a":1}', "b"))
        self.assertIsNone(mqtt.value_at(b'{"a":{"b":1}}', "a"), "an object is no reading")
        self.assertEqual(mqtt.plain("42"), 42)
        self.assertIsInstance(mqtt.plain("42"), int)
        self.assertEqual(mqtt.plain("4.20"), 4.2)
        self.assertIsNone(mqtt.plain(float("nan")))
        self.assertEqual(mqtt.plain("x" * 300), "x" * 120)
        self.assertEqual(mqtt.plain("nan"), "nan")

    def test_names(self):
        self.assertEqual(mqtt.slug("Back door"), "back_door")
        self.assertEqual(mqtt.slug("3rd floor"), "d_3rd_floor")
        self.assertEqual(mqtt.slug("!!!"), "d")
        self.assertEqual(mqtt.joined("Living room", "occupied_heating_setpoint", 32), "living_occupied_heating_setpoint")
        long = mqtt.joined("The very long name of a kitchen device", "a_property_with_a_long_name_indeed_yes", 40)
        self.assertLessEqual(len(long), 40)
        self.assertRegex(long, r"^[a-z][a-z0-9_]*$")


class Zigbee2mqttPlanTest(unittest.TestCase):
    def test_what_each_device_becomes(self):
        readings, events, commands, left = mqtt.z2m_plan(DEVICES)
        self.assertEqual(left, [])
        named = {name: (unit, about) for name, _dev, _prop, unit, about in readings}
        self.assertEqual(list(named), [
            "back_door_contact", "back_door_battery", "fridge_sensor_temperature", "fridge_sensor_humidity", "kettle_state",
            "kettle_power", "kitchen_button_battery", "hall_light_state", "hall_light_brightness", "front_door_state",
            "front_door_lock_state", "living_room_local_temperature", "living_room_occupied_heating_setpoint",
            "living_room_system_mode", "living_room_child_lock"])
        self.assertEqual(named["back_door_contact"], ("", "Back door: Indicates if the contact is closed (= true) or open (= false)"))
        self.assertEqual(named["fridge_sensor_temperature"], ("°C", "Fridge sensor: Measured temperature value"))
        self.assertEqual(named["kettle_power"][0], "W")
        self.assertEqual(named["front_door_state"][1], "Front door: State of the lock (LOCK or UNLOCK)")
        self.assertEqual(named["front_door_lock_state"][1], "Front door: Actual state of the lock (not_fully_locked, locked, unlocked)")
        self.assertEqual(events, [("kitchen_button_action", "Kitchen button", "action", "Kitchen button: single, double, hold")])
        orders = {name: (payload, arg, risky) for name, _dev, _about, payload, arg, risky, _stop in commands}
        self.assertFalse([c for c in commands if c[6] is not None], "nothing here moves")
        self.assertEqual(list(orders), [
            "kettle_on", "kettle_off", "kettle_toggle", "hall_light_on", "hall_light_off", "hall_light_toggle",
            "hall_light_brightness", "front_door_lock", "front_door_unlock", "living_occupied_heating_setpoint",
            "living_room_system_mode", "living_room_child_lock"])
        self.assertEqual(orders["kettle_on"], ({"state": "ON"}, None, None))
        self.assertEqual(orders["front_door_unlock"], ({"state": "UNLOCK"}, None, True), "an unlock asks an owner")
        self.assertEqual(orders["hall_light_brightness"][1], {"prop": "brightness", "kind": "numeric", "min": 0, "max": 254})
        self.assertEqual(orders["living_room_child_lock"][1]["values"], {"LOCK": "LOCK", "UNLOCK": "UNLOCK"})
        about = {name: about for name, _dev, about, _p, _a, _r, _s in commands}
        self.assertEqual(about["kettle_on"], "Turn Kettle on (Smart plug (with power monitoring))")
        self.assertEqual(about["hall_light_brightness"], "Hall light: set Brightness of this light (0 to 254)")

    def test_only_some_and_what_doesnt_fit(self):
        readings, events, commands, _left = mqtt.z2m_plan(DEVICES, only=["kettle", " Back door "])
        self.assertEqual([r[0] for r in readings], ["back_door_contact", "back_door_battery", "kettle_state", "kettle_power"])
        self.assertEqual((events, [c[0] for c in commands]), ([], ["kettle_on", "kettle_off", "kettle_toggle"]))
        readings, events, commands, left = mqtt.z2m_plan(DEVICES, room=(3, 0, 2))
        self.assertEqual((len(readings), len(events), len(commands)), (3, 0, 2))
        self.assertIn("kitchen_button_action", left)
        self.assertIn("living_room_child_lock", left)
        twins = [dict(DEVICES[2], friendly_name="Fridge-Sensor")] + DEVICES[2:3]
        readings, _e, _c, left = mqtt.z2m_plan(twins)
        self.assertEqual(([r[0] for r in readings], left), (["fridge_sensor_temperature", "fridge_sensor_humidity"],
                                                             ["fridge_sensor_temperature", "fridge_sensor_humidity"]))


BLIND = {"type": "EndDevice", "friendly_name": "Bedroom blind", "definition": {"description": "Roller blind motor", "exposes": [
    {"type": "cover", "features": [
        {"type": "enum", "name": "state", "property": "state", "access": 3, "values": ["OPEN", "CLOSE", "STOP"]},
        {"type": "numeric", "name": "position", "property": "position", "access": 7, "value_min": 0, "value_max": 100,
         "unit": "%", "description": "Position of this cover"}]}]}}


class FilledTest(unittest.TestCase):
    def test_an_argument_is_one_value_in_a_json_message(self):
        self.assertEqual(mqtt.filled('{"brightness": {value}}', 5), '{"brightness": 5}')
        self.assertEqual(mqtt.filled('{"brightness": {value}}', "120"), '{"brightness": 120}', "a number in words is a number")
        self.assertEqual(mqtt.filled('{"brightness": {value}}', 0.5), '{"brightness": 0.5}')
        self.assertEqual(mqtt.filled('{"on": {value}}', True), '{"on": true}')
        # An agent's argument can never add or change a field.
        sneaky = 'OPEN", "child_lock": "UNLOCK'
        self.assertEqual(json.loads(mqtt.filled('{"state": {value}}', sneaky)), {"state": sneaky})
        self.assertEqual(json.loads(mqtt.filled('{"state": "{value}"}', sneaky)), {"state": sneaky})
        self.assertEqual(json.loads(mqtt.filled('{"brightness": {value}}', '5, "state": "OFF"')), {"brightness": '5, "state": "OFF"'})
        # Plain text (Tasmota's POWER): the text, on one line.
        self.assertEqual(mqtt.filled("{value}", "ON\nBacklog Restart 1"), "ONBacklog Restart 1")
        self.assertEqual(mqtt.filled("level {value}", 3), "level 3")
        for bad in (None, [1], {"a": 1}, float("nan")):
            with self.assertRaises(ValueError):
                mqtt.filled('{"brightness": {value}}', bad)


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.broker = FakeBroker()
        self.folder = tempfile.mkdtemp()
        self.said = []
        self.device = Device(code="K7Q-29F", name="Home", line=self.line.url, key_file=os.path.join(self.folder, "home.key"),
                             log=self.said.append)
        self.inbox = Inbox(self.line)

    def tearDown(self):
        self.device.close()
        self.line.stop()
        self.broker.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_a_zigbee_home(self):
        self.broker.publish("zigbee2mqtt/bridge/devices", json.dumps(DEVICES), retain=True)
        self.broker.publish("zigbee2mqtt/Kitchen button", '{"action": "single", "battery": 81}', retain=True)
        client = mqtt.Mqtt(self.broker.url, log=self.said.append)
        bridge = mqtt.Bridge(self.device, client, say=self.said.append)
        listed = mqtt.fetch_retained(client, "zigbee2mqtt/bridge/devices", 5)
        self.assertEqual(bridge.plan_zigbee2mqtt(json.loads(listed)), (15, 1, 12))
        self.device.start()
        threading.Thread(target=client.run, args=(bridge.message, self.device._closed), daemon=True).start()

        hello = self.inbox.hello()
        declared = {r["name"]: r for r in hello["readings"]}
        self.assertEqual(declared["fridge_sensor_temperature"]["unit"], "°C")
        self.assertFalse(any(r["health"] for r in hello["readings"]))
        commands = {c["name"]: c for c in hello["commands"]}
        self.assertEqual((commands["kettle_on"]["args"], commands["hall_light_brightness"]["args"]), ([], ["value"]))
        self.assertIs(commands["front_door_unlock"]["risky"], True)
        self.assertFalse(commands["kettle_on"]["moves"])
        self.assertEqual([e["name"] for e in hello["events"]], ["kitchen_button_action"])

        self.broker.subscribed("zigbee2mqtt/Living room")
        self.inbox.reading("kitchen_button_battery", 81)
        self.broker.publish("zigbee2mqtt/Back door", '{"contact": false, "battery": 95, "linkquality": 120}')
        self.inbox.reading("back_door_contact", False)
        self.inbox.reading("back_door_battery", 95)
        self.broker.publish("zigbee2mqtt/Kitchen button", '{"action": "double", "battery": 81}', qos=1)
        press = self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e", "a press")
        self.assertEqual(press, {"t": "e", "n": "kitchen_button_action", "d": {"action": "double"}})
        self.assertEqual(self.broker.acks.get(timeout=5), b"\x00\x07", "a QoS 1 message is acknowledged")

        do(self.line, "cmd-1", "kettle_on")
        self.assertEqual(self.broker.sent(), ("zigbee2mqtt/Kettle/set", b'{"state": "ON"}'))
        self.assertEqual(self.inbox.done("cmd-1")["v"], "sent")
        do(self.line, "cmd-2", "hall_light_brightness", value=300)
        self.assertEqual(self.broker.sent(), ("zigbee2mqtt/Hall light/set", b'{"brightness": 254}'), "kept within 0 to 254")
        do(self.line, "cmd-3", "living_room_system_mode", value="heat")
        self.assertEqual(self.broker.sent(), ("zigbee2mqtt/Living room/set", b'{"system_mode": "heat"}'))
        do(self.line, "cmd-4", "living_room_system_mode", value="cool")
        refused = self.inbox.done("cmd-4")
        self.assertFalse(refused["ok"])
        self.assertIn("one of off, heat, auto", refused["err"])

        self.broker.cut()
        self.broker.subscribed("zigbee2mqtt/Living room", times=2)
        self.broker.publish("zigbee2mqtt/Fridge sensor", '{"temperature": 9.2, "humidity": 61}')
        self.inbox.reading("fridge_sensor_temperature", 9.2)
        self.assertEqual(self.broker.connects, 3, "the device list, the bridge, the bridge again after the cut")
        self.assertTrue(any("again in 1 s" in line for line in self.said))
        self.assertEqual(len(self.inbox.events()), 1, "the press the broker kept from before is never sent as new")

    def test_a_blind_stops_on_stop_and_a_scale_is_health(self):
        readings, _events, commands, _left = mqtt.z2m_plan([BLIND])
        self.assertEqual([(c[0], c[6]) for c in commands], [("bedroom_blind_state", {"state": "STOP"}), ("bedroom_blind_position", {"state": "STOP"})])
        client = mqtt.Mqtt(self.broker.url, log=self.said.append)
        bridge = mqtt.Bridge(self.device, client, say=self.said.append, health=["weight", " heart_rate"])
        bridge.plan_zigbee2mqtt([BLIND])
        bridge.add_reading("weight", "scale/state", "weight", "kg")
        bridge.add_reading("battery", "scale/state", "battery", "%")
        self.device.start()
        threading.Thread(target=client.run, args=(bridge.message, self.device._closed), daemon=True).start()
        hello = self.inbox.hello()
        self.assertEqual({r["name"]: r["health"] for r in hello["readings"] if r["name"] in ("weight", "battery")},
                         {"weight": True, "battery": False}, "--health marks the scale's weight, never its battery")
        commands = {c["name"]: c for c in hello["commands"]}
        self.assertTrue(commands["bedroom_blind_state"]["moves"], "a blind moves")

        do(self.line, "cmd-1", "bedroom_blind_state", value="CLOSE")
        self.assertEqual(self.broker.sent(), ("zigbee2mqtt/Bedroom blind/set", b'{"state": "CLOSE"}'))
        self.inbox.done("cmd-1")
        self.line.send({"t": "stop", "by": "Maya"})
        self.assertEqual(self.broker.sent(), ("zigbee2mqtt/Bedroom blind/set", b'{"state": "STOP"}'), "Stop stops the blind")
        self.line.send({"t": "stop", "by": "Maya"})
        time.sleep(0.5)
        self.assertTrue(self.broker.published.empty(), "only what chrysty moved, once")

    def test_a_wrong_password_and_the_right_one(self):
        broker = FakeBroker(user="home", password="right")
        try:
            wrong = mqtt.Mqtt(f"mqtt://home:wrong@127.0.0.1:{broker.port}", log=self.said.append)
            with self.assertRaisesRegex(mqtt.MqttError, "not allowed"):
                wrong.run(lambda *_: None, threading.Event())
            right = mqtt.Mqtt(f"mqtt://home@127.0.0.1:{broker.port}", password="right", log=self.said.append)
            right.connect()
            self.assertTrue(right.ever_connected)
            right.close()
            self.assertFalse(any("right" in line or "wrong" in line for line in self.said), "the log never shows a password")
        finally:
            broker.stop()

    def test_addresses(self):
        self.assertEqual(mqtt.Mqtt("mqtts://broker.local").where(), "mqtts://broker.local:8883")
        self.assertEqual(mqtt.Mqtt("192.168.1.10").where(), "mqtt://192.168.1.10:1883")
        with self.assertRaises(mqtt.MqttError):
            mqtt.Mqtt("http://broker.local")


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.broker = FakeBroker()
        self.folder = tempfile.mkdtemp()
        self.programs = []
        self.inbox = Inbox(self.line)

    def tearDown(self):
        for program in self.programs:
            program.stop()
        self.line.stop()
        self.broker.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def run_bridge(self, *args):
        program = Program(["mqtt", self.broker.url, *args, "--code", "K7Q-29F", "--line", self.line.url,
                           "--key-file", os.path.join(self.folder, "device.key")])
        self.programs.append(program)
        return program

    def test_tasmota_and_shelly_by_hand(self):
        self.run_bridge(
            "--reading", "kettle", "tele/kettle/STATE", "POWER",
            "--reading", "fridge_temperature", "tele/fridge/SENSOR", "DS18B20.Temperature", "°C",
            "--reading", "plug_power", "shellyplus1pm/status/+", "apower", "W",
            "--event", "door_button", "shellies/button1/input_event/0", "event",
            "--command", "kettle_on", "cmnd/kettle/POWER", "ON",
            "--command", "lamp_brightness", "zigbee2mqtt/lamp/set", '{"brightness": {value}}',
            "--command", "evening", "home/scene", '{"scene": "evening"}',
            "--name", "Kitchen")
        hello = self.inbox.hello()
        self.assertEqual([(r["name"], r["unit"]) for r in hello["readings"]],
                         [("kettle", ""), ("fridge_temperature", "°C"), ("plug_power", "W")])
        self.assertEqual([e["name"] for e in hello["events"]], ["door_button"])
        self.assertEqual({c["name"]: c["args"] for c in hello["commands"]}, {"kettle_on": [], "lamp_brightness": ["value"], "evening": []})
        self.broker.subscribed("shellies/button1/input_event/0")
        self.broker.publish("tele/kettle/STATE", '{"Time":"2026-12-15T08:00:00","POWER":"ON"}')
        self.inbox.reading("kettle", True)
        self.broker.publish("tele/fridge/SENSOR", '{"DS18B20":{"Id":"0316A2","Temperature":4.5},"TempUnit":"C"}')
        self.inbox.reading("fridge_temperature", 4.5)
        self.broker.publish("shellyplus1pm/status/switch:0", '{"id":0,"output":true,"apower":1830.4}')
        self.inbox.reading("plug_power", 1830.4)
        self.broker.publish("shellies/button1/input_event/0", '{"event":"S","event_cnt":2}')
        press = self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e", "the button")
        self.assertEqual(press, {"t": "e", "n": "door_button", "d": {"event": "S"}})
        do(self.line, "cmd-1", "kettle_on")
        self.assertEqual(self.broker.sent(), ("cmnd/kettle/POWER", b"ON"))
        do(self.line, "cmd-2", "lamp_brightness", value=120)
        self.assertEqual(self.broker.sent(), ("zigbee2mqtt/lamp/set", b'{"brightness": 120}'))
        do(self.line, "cmd-3", "evening")
        self.assertEqual(self.broker.sent(), ("home/scene", b'{"scene": "evening"}'))

    def test_no_zigbee2mqtt_says_so(self):
        program = self.run_bridge("--zigbee2mqtt", "--wait", "1")
        program.said("no device list on zigbee2mqtt/bridge/devices", timeout=15)
        self.assertEqual(program.process.wait(timeout=15), 2)

    def test_a_command_to_many_topics_is_refused(self):
        program = self.run_bridge("--command", "all_off", "cmnd/+/POWER", "OFF")
        program.said("a command's topic has no + or #", timeout=15)
        self.assertEqual(program.process.wait(timeout=15), 2)


if __name__ == "__main__":
    unittest.main()
