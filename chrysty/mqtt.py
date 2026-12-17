"""MQTT: Zigbee, Tasmota, Shelly, ESPHome and Home Assistant devices, with no code (2026-12-15, the device link's step 4).

    python -m chrysty mqtt mqtt://192.168.1.10 --zigbee2mqtt --name Home --code K7Q-29F

Most smart homes already speak MQTT: a small server (a "broker", often Mosquitto on a Raspberry Pi or in Home
Assistant) that devices tell their news to and take orders from. This joins it as one device in chrysty:

- --zigbee2mqtt: the Zigbee devices Zigbee2MQTT knows (door, leak, motion, temperature and air sensors, plugs, lights,
  locks, thermostats, blinds, buttons…), read from Zigbee2MQTT's own list with their units and what each value means:
  back_door_contact, fridge_sensor_temperature (°C), kettle_power (W)… Switches, lights and plugs become commands
  (kettle_on, kettle_off, hall_light_brightness); an unlock asks an owner each time; blinds, shutters and garage
  doors move (chrysty's Stop sends them STOP, within a moment); a button's press is an event
  (kitchen_button_action: "tell me when someone double-presses the kitchen button"). --only "Kettle,Back door" keeps
  those devices. One chrysty device holds 32 readings, 50 commands and 30 events: run a second bridge (another name and
  code) for the rest. A device added to Zigbee2MQTT later comes with the next start.
- Anything else on the broker, named by you (Tasmota, Shelly, ESPHome, your own):
      --reading kettle tele/kettle/STATE POWER                      a reading from a topic (and its place in the JSON)
      --reading fridge_temperature tele/fridge/SENSOR DS18B20.Temperature °C
      --event kitchen_button shellies/button1/input_event/0 event
      --command kettle_on cmnd/kettle/POWER ON                       a command that sends that message
      --command lamp_brightness zigbee2mqtt/lamp/set '{"brightness": {value}}'    its one argument goes in {value}
      --health weight,heart_rate                                     these readings are health readings
  A topic may hold + and # (tele/+/SENSOR); a command's may not. In a JSON message the argument goes in as one JSON
  value (a number, or a text in quotes): whatever the agent sends, it can never add or change another field.
  A health reading (a scale's weight, a heart rate) is kept only after an owner says yes in the app.

The broker's address: mqtt://host (port 1883) or mqtts://host (8883, encrypted; --insecure accepts a certificate it
made itself); a user name in the address (mqtt://home@host) and the password there too or in MQTT_PASSWORD. Nothing to
install: this speaks MQTT 3.1.1 itself.
"""

import argparse
import json
import math
import os
import random
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse

from . import protocol as p
from .device import Device

KEEPALIVE = 30
# A cover chrysty moved this long ago at most is sent STOP when chrysty's Stop is pressed (blinds and garage doors take
# under a minute).
COVER_SECONDS = 120
# A JSON number written as text ("21.5"): a command's argument that is one goes in a JSON message as a number.
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?")
# Zigbee2MQTT's values about the radio, the firmware or how a device starts: never news for its agent.
Z2M_SKIP = {"linkquality", "update", "update_available", "identify", "effect", "power_on_behavior", "color_options",
            "color_temp_startup", "level_config", "do_not_disturb", "indicator_mode", "power_outage_memory"}


class MqttError(Exception):
    """The broker refused, or the address is wrong: trying again won't help."""


REFUSED = {1: "it doesn't speak MQTT 3.1.1", 2: "it refused the client id", 3: "it isn't ready",
           4: "a wrong user name or password", 5: "not allowed (check the user name and password)"}


def _length(n):
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _text(value):
    data = value.encode("utf-8")
    return len(data).to_bytes(2, "big") + data


def packet(kind, body=b""):
    return bytes([kind]) + _length(len(body)) + body


def topic_matches(pattern, topic):
    """MQTT's wildcards: + one level, # the rest."""
    a, b = pattern.split("/"), topic.split("/")
    for i, part in enumerate(a):
        if part == "#":
            return True
        if i >= len(b) or (part != "+" and part != b[i]):
            return False
    return len(a) == len(b)


class Mqtt:
    """An MQTT 3.1.1 client: publishes at QoS 0, takes QoS 0 and 1, keeps the connection alive, and after a cut connects
    again with its topics."""

    def __init__(self, url, client_id=None, password=None, insecure=False, log=None):
        parts = urllib.parse.urlsplit(url if "://" in url else f"mqtt://{url}")
        if parts.scheme not in ("mqtt", "mqtts", "tcp", "ssl"):
            raise MqttError(f"the broker's address starts with mqtt:// or mqtts:// ({parts.scheme}://)")
        self.tls = parts.scheme in ("mqtts", "ssl")
        self.host = parts.hostname or ""
        if not self.host:
            raise MqttError("no host in the broker's address")
        try:
            self.port = parts.port or (8883 if self.tls else 1883)
        except ValueError:
            raise MqttError("the broker's port is a number") from None
        self.user = urllib.parse.unquote(parts.username) if parts.username else None
        self.password = urllib.parse.unquote(parts.password) if parts.password else (password or None)
        self.insecure = insecure
        self.client_id = client_id or f"chrysty-{random.getrandbits(32):08x}"
        self.log = log or print
        self.topics = []
        self.ever_connected = False
        self._sock = None
        self._send_lock = threading.Lock()
        self._next_id = 0
        self._last_sent = 0.0
        self.connected = threading.Event()

    def where(self):
        return f"{'mqtts' if self.tls else 'mqtt'}://{self.host}:{self.port}"

    def _packet_id(self):
        self._next_id = self._next_id % 65535 + 1
        return self._next_id

    def _send(self, data):
        with self._send_lock:
            if not self._sock:
                raise OSError("not connected to the broker")
            self._sock.sendall(data)
            self._last_sent = time.monotonic()

    def _read(self, count, idle_ok=False):
        """`count` bytes. A wait with nothing read is the caller's (idle_ok: socket.timeout goes up, for keep-alive); a
        message cut by a slow network is waited for, up to KEEPALIVE waits."""
        out = b""
        waits = 0
        while len(out) < count:
            try:
                chunk = self._sock.recv(count - len(out))
            except socket.timeout:
                if idle_ok and not out:
                    raise
                waits += 1
                if waits > KEEPALIVE:
                    raise OSError("the broker stopped in the middle of a message") from None
                continue
            if not chunk:
                raise OSError("the broker closed the connection")
            out += chunk
        return out

    def _read_packet(self, idle_ok=False):
        head = self._read(1, idle_ok)[0]
        length, shift = 0, 0
        for _ in range(4):
            byte = self._read(1)[0]
            length += (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        return head, self._read(length) if length else b""

    def connect(self, timeout=10.0):
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        try:
            if self.tls:
                context = ssl.create_default_context()
                if self.insecure:
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                sock = context.wrap_socket(sock, server_hostname=self.host)
            self._sock = sock
            flags = 0x02 | (0x80 if self.user else 0) | (0x40 if self.user and self.password else 0)
            body = _text("MQTT") + bytes([4, flags]) + KEEPALIVE.to_bytes(2, "big") + _text(self.client_id)
            if self.user:
                body += _text(self.user)
                if self.password:
                    body += _text(self.password)
            self._send(packet(0x10, body))
            try:
                head, answer = self._read_packet(idle_ok=True)
            except socket.timeout:
                raise OSError("the broker didn't answer") from None
            if head >> 4 != 2 or len(answer) < 2:
                raise MqttError("it didn't answer as an MQTT broker does")
            if answer[1]:
                raise MqttError(f"the broker refused: {REFUSED.get(answer[1], answer[1])}")
        except BaseException:
            self._sock = None
            sock.close()
            raise
        sock.settimeout(1.0)
        if self.topics:
            self._subscribe(self.topics)
        self.ever_connected = True
        self.connected.set()

    def subscribe(self, *topics):
        fresh = [t for t in topics if t not in self.topics]
        self.topics.extend(fresh)
        if fresh and self.connected.is_set():
            self._subscribe(fresh)

    def _subscribe(self, topics):
        for start in range(0, len(topics), 50):
            body = self._packet_id().to_bytes(2, "big") + b"".join(_text(t) + b"\x00" for t in topics[start:start + 50])
            self._send(packet(0x82, body))

    def publish(self, topic, payload, retain=False):
        data = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
        self._send(packet(0x30 | (0x01 if retain else 0), _text(topic) + data))

    def close(self):
        self.connected.clear()
        with self._send_lock:
            sock, self._sock = self._sock, None
            if sock:
                try:
                    sock.sendall(packet(0xE0))
                except OSError:
                    pass
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def run(self, on_message, stop):
        """Gives each message to on_message(topic, payload, retained) until stop (a threading.Event) is set. After a cut it
        connects again, waiting longer each time (1 s, then up to a minute). A refusal (MqttError) ends it."""
        wait = 1.0
        while not stop.is_set():
            try:
                if not self.connected.is_set():
                    self.connect()
                    self.log(f"broker {self.where()}: connected")
                    wait = 1.0
                self._listen(on_message, stop)
            except MqttError:
                self.close()
                raise
            except (OSError, ValueError) as error:
                self.close()
                if stop.is_set():
                    break
                self.log(f"broker {self.where()}: {error or type(error).__name__}; again in {wait:g} s")
                if stop.wait(wait):
                    break
                wait = min(60.0, wait * 2)
        self.close()

    def _listen(self, on_message, stop):
        ping_sent = None
        while not stop.is_set():
            if time.monotonic() - self._last_sent >= KEEPALIVE / 2:
                self._send(packet(0xC0))
                ping_sent = ping_sent or time.monotonic()
            if ping_sent and time.monotonic() - ping_sent > KEEPALIVE:
                raise OSError("the broker stopped answering")
            try:
                head, body = self._read_packet(idle_ok=True)
            except socket.timeout:
                continue
            ping_sent = None
            if head >> 4 != 3:  # anything but PUBLISH (SUBACK, PINGRESP) only says the broker is there
                continue
            qos = (head >> 1) & 0x03
            size = int.from_bytes(body[:2], "big")
            topic = body[2:2 + size].decode("utf-8", "replace")
            at = 2 + size
            if qos:
                self._send(packet(0x40, body[at:at + 2]))  # PUBACK (QoS 2 is never asked for)
                at += 2
            try:
                on_message(topic, body[at:], bool(head & 0x01))
            except Exception as error:  # one bad message never stops the others
                self.log(f"{topic}: {error}")


# ── What a message says ─────────────────────────────────────────────────────────────────────────────────────────────

def plain(value):
    """A value as a reading: numbers and true/false as they are, ON/OFF as true/false, a number in text as a number,
    other text as text (120 characters at most); None for anything else (an object, a list, NaN)."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("on", "true"):
            return True
        if lowered in ("off", "false"):
            return False
        try:
            number = float(lowered)
        except ValueError:
            return value[:p.READING_STRING]
        if number != number or number in (float("inf"), float("-inf")):
            return value[:p.READING_STRING]
        return int(number) if number.is_integer() and not any(c in lowered for c in ".e") else number
    return None


def value_at(payload, path):
    """The value at a dotted place in a JSON message (DS18B20.Temperature, params.events.0.event), or the whole message
    when there is no place ("21.5", "ON"). None when it isn't there."""
    text = payload.decode("utf-8", "replace").strip() if isinstance(payload, bytes) else str(payload)
    try:
        value = json.loads(text)
    except ValueError:
        value = text
    for key in [k for k in (path or "").split(".") if k]:
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return None
    return plain(value)


def slug(text, room=40):
    """Words as the start of a reading's name: small letters, digits and _, starting with a letter."""
    out = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    if not out or not out[0].isalpha():
        out = f"d_{out}".rstrip("_")
    return out[:max(1, room)].rstrip("_")


def joined(device, what, room):
    """device_what within `room` characters: what keeps its words, the device's name is shortened."""
    what = slug(what, room - 2)
    return f"{slug(device, room - len(what) - 1)}_{what}"


def filled(template, value):
    """A command's message with its one argument in {value}. In a JSON message the argument goes in as one JSON value
    (a number as a number, anything else as a text in quotes, its quotes and backslashes escaped; in "{value}", only
    escaped), so it can never add or change another field: '{"state": {value}}' with 'OPEN", "child_lock": "UNLOCK'
    sends one text. In plain text (Tasmota's POWER), it is the text itself, on one line."""
    if value is None:
        raise ValueError("it needs a value")
    if isinstance(value, (dict, list)):
        raise ValueError("it needs one value")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("it needs a number")
    text = value if isinstance(value, str) else json.dumps(value)
    try:
        shape = json.loads(template.replace('"{value}"', '""').replace("{value}", "0"))
    except ValueError:
        shape = None
    if not isinstance(shape, (dict, list)):  # plain text, or {value} alone
        return template.replace("{value}", "".join(ch for ch in text if ch.isprintable()))
    number = None
    if isinstance(value, bool):
        number = value
    elif isinstance(value, (int, float)):
        number = value
    elif NUMBER.fullmatch(text.strip()):
        number = float(text) if any(ch in text for ch in ".eE") else int(text)
    bare = json.dumps(number) if number is not None else json.dumps(text)
    return template.replace('"{value}"', json.dumps(text)).replace("{value}", bare)


# ── Zigbee2MQTT's devices ───────────────────────────────────────────────────────────────────────────────────────────

def z2m_plan(devices, only=None, room=(p.READING_NAMES, p.EVENTS, p.COMMANDS)):
    """What chrysty makes of Zigbee2MQTT's bridge/devices list: readings [(name, device, property, unit, about)], events
    [(name, device, property, about)], commands [(name, device, about, payload or None, arg or None, risky, stop)], and
    the names that didn't fit in `room` (readings, events, commands). `stop`: None for a command that moves nothing;
    for a cover's (blinds, a garage door), the message that stops it ({} when it has none). `only`: the devices to keep,
    by name (all when None)."""
    readings, events, commands = [], [], []
    wanted = {o.strip().lower() for o in only if o.strip()} if only else None
    for item in devices if isinstance(devices, list) else []:
        if not isinstance(item, dict) or item.get("type") == "Coordinator" or not item.get("friendly_name"):
            continue
        name = str(item["friendly_name"])
        if wanted is not None and name.lower() not in wanted:
            continue
        definition = item.get("definition") or {}
        what = str(definition.get("description") or "")
        for expose in definition.get("exposes") or []:
            if not isinstance(expose, dict):
                continue
            family = expose.get("type")
            features = expose.get("features") if isinstance(expose.get("features"), list) else [expose]
            # A cover moves (blinds, shutters, a garage door): its commands move it, and chrysty's Stop sends what
            # stops it when it has a STOP.
            stop = None
            if family == "cover":
                states = [f for f in features if isinstance(f, dict) and f.get("property") == "state" and f.get("type") == "enum"]
                stop = {"state": "STOP"} if states and "STOP" in [str(v) for v in states[0].get("values") or []] else {}
            for feature in features:
                if not isinstance(feature, dict) or not feature.get("property"):
                    continue
                prop = str(feature["property"])
                kind = feature.get("type")
                access = int(feature.get("access") or 0)
                if prop in Z2M_SKIP or feature.get("name") in Z2M_SKIP or kind not in ("numeric", "binary", "enum"):
                    continue
                about = str(feature.get("description") or feature.get("label") or prop).strip()
                values = [str(v) for v in feature.get("values") or []]
                if prop == "action" and kind == "enum":
                    events.append((joined(name, "action", 40), name, prop, f"{name}: {', '.join(values) or 'a press'}"))
                    continue
                on, off = feature.get("value_on"), feature.get("value_off")
                plain_switch = {plain(on), plain(off)} == {True, False}
                if access & 1:
                    shown = f"{name}: {about}"
                    if kind == "enum" and values:
                        shown += f" ({', '.join(values)})"
                    elif kind == "binary" and not plain_switch and on is not None:
                        shown += f" ({on} or {off})"
                    unit = str(feature.get("unit") or "") if kind == "numeric" else ""
                    readings.append((joined(name, prop, 40), name, prop, unit[:p.READING_UNIT_CHARS], shown))
                if not access & 2:
                    continue
                endpoint = f"{feature['endpoint']}_" if feature.get("endpoint") else ""
                if kind == "binary" and (feature.get("name") or prop) == "state":
                    if family == "lock":
                        commands.append((joined(name, f"{endpoint}lock", 32), name, f"Lock {name}", {prop: on}, None, None, None))
                        commands.append((joined(name, f"{endpoint}unlock", 32), name, f"Unlock {name}", {prop: off}, None, True, None))
                    else:
                        does = f" ({what})" if what else ""
                        commands.append((joined(name, f"{endpoint}on", 32), name, f"Turn {name} on{does}", {prop: on}, None, None, stop))
                        commands.append((joined(name, f"{endpoint}off", 32), name, f"Turn {name} off{does}", {prop: off}, None, None, stop))
                        if feature.get("value_toggle") is not None:
                            commands.append((joined(name, f"{endpoint}toggle", 32), name, f"Switch {name} over",
                                             {prop: feature["value_toggle"]}, None, None, stop))
                elif kind == "numeric":
                    low, high = feature.get("value_min"), feature.get("value_max")
                    unit = f" {feature['unit']}" if feature.get("unit") else ""
                    span = f" ({low} to {high}{unit})" if low is not None and high is not None else ""
                    commands.append((joined(name, prop, 32), name, f"{name}: set {about}{span}", None,
                                     {"prop": prop, "kind": "numeric", "min": low, "max": high}, None, stop))
                else:
                    choices = values if kind == "enum" else [str(on), str(off)]
                    sent = values if kind == "enum" else [on, off]
                    commands.append((joined(name, prop, 32), name, f"{name}: set {about} ({', '.join(choices)})", None,
                                     {"prop": prop, "kind": "choice", "values": dict(zip(choices, sent))}, None, stop))
    fit, left = ([], [], []), []
    for group, items, most in zip(fit, (readings, events, commands), room):
        seen = set()
        for entry in items:
            if entry[0] in seen or len(group) >= most:
                left.append(entry[0])
                continue
            seen.add(entry[0])
            group.append(entry)
    return fit[0], fit[1], fit[2], left


# ── The bridge ──────────────────────────────────────────────────────────────────────────────────────────────────────

class Bridge:
    """Messages on the broker → one chrysty device's readings and events; its commands → messages."""

    def __init__(self, device, client, base="zigbee2mqtt", say=None, health=()):
        self.device = device
        self.client = client
        self.base = base.rstrip("/")
        self.say = say or device._log
        self.health = {name.strip() for name in health if name.strip()}  # readings marked as health readings
        self.readings = []  # (topic, reading, place)
        self.events = []  # (topic, event, place)
        self._told = set()
        self._moved = {}  # a cover's topic → (when chrysty last moved it, what stops it)
        self._moved_lock = threading.Lock()
        self._stopping = False

    def add_reading(self, name, topic, path="", unit="", about=""):
        self.device.declare_reading(name, unit=unit, about=about, health=name in self.health)
        self.readings.append((topic, name, path))
        self.client.subscribe(topic)

    def add_event(self, name, topic, path="", about=""):
        self.device.declare_event(name, about=about)
        self.events.append((topic, name, path))
        self.client.subscribe(topic)

    def add_command(self, name, topic, payload=None, about="", arg=None, risky=None, stop=None):
        """A command that publishes `payload` (a dict as JSON; text, with {value} for its one argument), or for
        Zigbee2MQTT's numbers and choices {property: the value asked}. `stop`: it moves something (a cover), and this
        message stops it ({}: nothing can) when chrysty's Stop is pressed or the line is lost."""
        if "+" in topic or "#" in topic:
            raise ValueError(f"{name}: a command's topic has no + or #")
        client = self.client
        if stop is not None and not self._stopping:
            self._stopping = True
            self.device.on_stop(self._stop_moves)

        def run(value=None):
            if arg and arg["kind"] == "numeric":
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    raise ValueError("it needs a number") from None
                if number != number:
                    raise ValueError("it needs a number")
                if arg.get("min") is not None:
                    number = max(float(arg["min"]), number)
                if arg.get("max") is not None:
                    number = min(float(arg["max"]), number)
                client.publish(topic, json.dumps({arg["prop"]: int(number) if number.is_integer() else number}))
            elif arg:
                if str(value) not in arg["values"]:
                    raise ValueError(f"one of {', '.join(arg['values'])}")
                client.publish(topic, json.dumps({arg["prop"]: arg["values"][str(value)]}))
            elif isinstance(payload, dict):
                client.publish(topic, json.dumps(payload))
            else:
                text = str(payload)
                if "{value}" in text:
                    text = filled(text, value)
                client.publish(topic, text)
            if stop is not None:
                with self._moved_lock:
                    self._moved[topic] = (time.monotonic(), stop)
            return "sent"

        if arg or (isinstance(payload, str) and "{value}" in payload):
            def handler(value):
                return run(value)
        else:
            def handler():
                return run()
        self.device.command(name, about=about, risky=risky, moves=stop is not None)(handler)

    def _stop_moves(self, why):
        """chrysty's Stop (or a lost line, or a move past its time): each cover chrysty moved lately gets its STOP."""
        now = time.monotonic()
        with self._moved_lock:
            moved = [(topic, stop) for topic, (at, stop) in self._moved.items() if now - at <= COVER_SECONDS]
            self._moved.clear()
        for topic, stop in moved:
            if stop:
                self.client.publish(topic, json.dumps(stop))
                self.say(f"{topic}: STOP ({why})")

    def plan_zigbee2mqtt(self, devices, only=None):
        room = (p.READING_NAMES - len(self.device._declared_readings), p.EVENTS - len(self.device._declared),
                p.COMMANDS - len(self.device._commands))
        readings, events, commands, left = z2m_plan(devices, only, room)
        for name, dev, prop, unit, about in readings:
            self.add_reading(name, f"{self.base}/{dev}", prop, unit, about)
        for name, dev, prop, about in events:
            self.add_event(name, f"{self.base}/{dev}", prop, about)
        for name, dev, about, payload, arg, risky, stop in commands:
            self.add_command(name, f"{self.base}/{dev}/set", payload, about, arg, risky, stop)
        if left:
            self.say(f"{len(left)} more didn't fit in one device ({', '.join(left[:6])}{'…' if len(left) > 6 else ''}): "
                     "keep fewer with --only, or run a second bridge for the others")
        return len(readings), len(events), len(commands)

    def message(self, topic, payload, retained=False):
        for pattern, name, path in self.readings:
            if not topic_matches(pattern, topic):
                continue
            value = value_at(payload, path)
            if value is None:
                continue
            try:
                self.device.reading(name, value)
            except ValueError as error:
                if name not in self._told:
                    self._told.add(name)
                    self.say(f"{name}: {error}")
        if retained:  # kept by the broker from before: a state, never something that happens now
            return
        for pattern, name, path in self.events:
            if not topic_matches(pattern, topic):
                continue
            value = value_at(payload, path)
            if value in (None, "", False):
                continue
            try:
                self.device.event(name, **{(path.split(".")[-1] if path else "value"): value})
            except ValueError as error:
                self.say(f"{name}: {error}")


def fetch_retained(client, topic, seconds=10.0):
    """The broker's kept message on a topic (Zigbee2MQTT keeps its device list there), or None after `seconds`. Raises
    MqttError when the broker refuses."""
    got = {}
    done = threading.Event()

    def on_message(t, payload, _retained=False):
        if t == topic and "value" not in got:
            got["value"] = payload
            done.set()

    def listen():
        try:
            client.run(on_message, done)
        except MqttError as error:
            got["error"] = error
            done.set()

    client.subscribe(topic)
    runner = threading.Thread(target=listen, daemon=True)
    runner.start()
    done.wait(seconds)
    done.set()
    runner.join(5)
    client.topics.remove(topic)
    if "error" in got:
        raise got["error"]
    return got.get("value")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty mqtt", description="An MQTT broker's devices in chrysty.")
    parser.add_argument("broker", help="mqtt://host, mqtts://host, mqtt://user@host:1883")
    parser.add_argument("--zigbee2mqtt", nargs="?", const="zigbee2mqtt", metavar="BASE",
                        help="the devices Zigbee2MQTT knows (BASE: its base topic, zigbee2mqtt)")
    parser.add_argument("--only", help="with --zigbee2mqtt: these devices, by name, separated by commas")
    parser.add_argument("--wait", type=float, default=10.0, help="seconds to wait for Zigbee2MQTT's device list")
    parser.add_argument("--reading", nargs="+", action="append", default=[], metavar="ARG", help="NAME TOPIC [PLACE] [UNIT]")
    parser.add_argument("--event", nargs="+", action="append", default=[], metavar="ARG", help="NAME TOPIC [PLACE]")
    parser.add_argument("--command", nargs=3, action="append", default=[], metavar=("NAME", "TOPIC", "MESSAGE"),
                        help="a command that sends MESSAGE to TOPIC ({value}: its argument)")
    parser.add_argument("--health", default="", metavar="NAMES",
                        help="these readings are health readings, separated by commas (kept after an owner's yes)")
    parser.add_argument("--insecure", action="store_true", help="accept a certificate the broker made itself (mqtts)")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Home")
    parser.add_argument("--about", default="")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    log = (lambda text: print(f"@{int(time.time() * 1000)} {text}", flush=True)) if args.machine else None
    if not (args.zigbee2mqtt or args.reading or args.event or args.command):
        parser.error("say what to bring: --zigbee2mqtt, or --reading / --event / --command")
    for given, most, shape in ((args.reading, 4, "--reading NAME TOPIC [PLACE] [UNIT]"), (args.event, 3, "--event NAME TOPIC [PLACE]")):
        if any(not 2 <= len(item) <= most for item in given):
            parser.error(shape)
    about = args.about or ("Zigbee devices through Zigbee2MQTT" if args.zigbee2mqtt else "Devices on an MQTT broker")
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, about=about[:200], log=log)
    say = device._log
    try:
        client = Mqtt(args.broker, password=os.environ.get("MQTT_PASSWORD"), insecure=args.insecure, log=say)
        bridge = Bridge(device, client, base=args.zigbee2mqtt or "zigbee2mqtt", say=say, health=args.health.split(","))
        for item in args.reading:
            name, topic, path, unit = (item + ["", ""])[:4]
            bridge.add_reading(name, topic, path, unit)
        for item in args.event:
            name, topic, path = (item + [""])[:3]
            bridge.add_event(name, topic, path)
        for name, topic, message in args.command:
            payload = message
            if message.strip().startswith("{") and "{value}" not in message:
                try:
                    payload = json.loads(message)
                except ValueError:
                    pass
            bridge.add_command(name, topic, payload, about=f"Sends {message} to {topic}")
        if args.zigbee2mqtt:
            listed = fetch_retained(client, f"{bridge.base}/bridge/devices", max(1.0, args.wait))
            if listed is None:
                say(f"no device list on {bridge.base}/bridge/devices: is Zigbee2MQTT running, with this base topic?"
                    if client.ever_connected else f"broker {client.where()}: no answer")
                return 2
            try:
                devices = json.loads(listed.decode("utf-8", "replace"))
            except ValueError:
                say(f"{bridge.base}/bridge/devices isn't Zigbee2MQTT's device list")
                return 2
            counted = bridge.plan_zigbee2mqtt(devices, args.only.split(",") if args.only else None)
            say("zigbee2mqtt: {} readings, {} events, {} commands".format(*counted))
    except (ValueError, MqttError) as error:
        say(str(error))
        return 2
    device.start()
    try:
        client.run(bridge.message, device._closed)
    except MqttError as error:
        say(f"broker {client.where()}: {error}")
        device.close()
        return 2
    except KeyboardInterrupt:
        device.close()
    if device.failure:
        say(f"stopped for good: {device.failure}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
