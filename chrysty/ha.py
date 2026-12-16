"""chrysty ha: a home's Home Assistant in chrysty: lights, plugs, locks, blinds, heating, vacuums and sensors from
thousands of brands, through Home Assistant's own API.

    chrysty ha http://homeassistant.local:8123 --token-env HA_TOKEN
    chrysty ha http://192.168.1.5:8123 --token-env HA_TOKEN --only "light.*" lock.front_door "sensor.living_room_*"
    chrysty ha ... --camera camera.front_door        snap takes that camera's picture
    chrysty ha ... --list                             what it would offer, then stops (nothing is changed)

The token is a long-lived access token (Home Assistant: your profile → Security → Long-lived access tokens), given in an
environment variable, never on the command line or in a file.

What it offers:
- readings: each sensor that says a number (temperature, power, humidity, battery…) with its unit, and the binary sensors
- events: a door, window, motion, smoke, leak or similar sensor turning on, and Home Assistant's event entities
  (doorbells, buttons)
- commands, one per kind, naming the thing: turn_on / turn_off (lights, fans), switch_on / switch_off (plugs and
  switches: chrysty's AI judges them, a plug can power anything), lock / unlock (unlock waits for the owner's tap),
  open / close (blinds, shades, curtains, shutters, awnings), open_door / close_door (garage doors, gates, doors,
  windows, and any cover Home Assistant doesn't say is a blind: the owner's tap), set_temperature (heating),
  clean and dock (vacuums and mowers), run (a scene or a script), snap (with --camera)
Alarms, cars, and anything else Home Assistant can do are left out.
"""

import argparse
import fnmatch
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from . import protocol as p
from .device import Device
from .ws import Closed, HandshakeError, WebSocket

READ_DOMAINS = ("sensor", "binary_sensor", "event")
ACT_DOMAINS = ("light", "fan", "switch", "input_boolean", "lock", "cover", "climate", "vacuum", "lawn_mower", "scene",
               "script")
EVENT_CLASSES = ("door", "window", "opening", "garage_door", "motion", "occupancy", "presence", "smoke", "gas",
                 "carbon_monoxide", "moisture", "problem", "safety", "sound", "vibration", "tamper")
# Covers that open without the owner's tap: only those Home Assistant says are blinds. Any other (a garage door, a gate,
# a door, a window, a damper, or one with no class) is opened with open_door, which waits for it (review 2026-12-16).
BLIND_COVERS = ("awning", "blind", "curtain", "shade", "shutter")
HALT_SECONDS = 3.0  # Stop waits at most this long for Home Assistant
EVENT_EVERY = 10.0  # seconds between two of the same event


def _name(entity_id, taken):
    """A reading's or event's name from an entity's object id: small letters, digits and _, 40 at most, once."""
    base = re.sub(r"[^a-z0-9_]", "_", entity_id.split(".", 1)[-1].lower()).strip("_") or "thing"
    if not base[0].isalpha():
        base = "x_" + base
    base = base[:40]
    name, n = base, 2
    while name in taken:
        suffix = f"_{n}"
        name, n = base[:40 - len(suffix)] + suffix, n + 1
    taken.add(name)
    return name


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number.is_integer() else round(number, 3)


class Ha:
    """Home Assistant's REST API, with its token."""

    def __init__(self, base, token, timeout=10.0):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, path, body=None, timeout=None):
        request = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                         method="GET" if body is None else "POST",
                                         headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout if timeout is None else timeout) as response:
                return response.read(), response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise PermissionError("Home Assistant refused the token (401): make a new long-lived token") from None
            raise ConnectionError(f"Home Assistant answered {error.code} to {path}") from None

    def states(self):
        data, _ = self._request("/api/states")
        return json.loads(data)

    def call(self, domain, service, data, timeout=None):
        answer, _ = self._request(f"/api/services/{domain}/{service}", data, timeout)
        try:
            return json.loads(answer or b"[]")
        except ValueError:  # not Home Assistant's JSON (a proxy's page): nothing to read from it
            return None

    def camera(self, entity_id):
        data, kind = self._request(f"/api/camera_proxy/{entity_id}")
        return data


class Home:
    """What chrysty's device offers from Home Assistant's entities, and how their changes reach it."""

    def __init__(self, device, ha, say, only=None, skip=None, camera=None):
        self.device, self.ha, self.say = device, ha, say
        self.only, self.skip = only or [], skip or []
        self.camera_id = camera
        self.things = {}          # entity_id → its last state
        self.readings = {}        # entity_id → reading name
        self.events = {}          # entity_id → event name
        self.by_domain = {}       # domain → [entity_id]
        self.event_at = {}
        self.lock = threading.Lock()

    def _wanted(self, entity_id):
        if self.only and not any(fnmatch.fnmatch(entity_id, pattern) for pattern in self.only):
            return False
        return not any(fnmatch.fnmatch(entity_id, pattern) for pattern in self.skip)

    def label(self, entity_id):
        state = self.things.get(entity_id) or {}
        return str((state.get("attributes") or {}).get("friendly_name") or entity_id.split(".", 1)[-1].replace("_", " "))

    def plan(self, states):
        """Offers what the entities allow; returns what it left out, for the log."""
        left = []
        taken_readings, taken_events = set(), set()
        for state in sorted(states, key=lambda item: item.get("entity_id", "")):
            entity_id = str(state.get("entity_id", ""))
            domain = entity_id.split(".", 1)[0]
            if domain not in READ_DOMAINS + ACT_DOMAINS or not self._wanted(entity_id):
                continue
            if state.get("state") in ("unavailable",) and domain in READ_DOMAINS:
                continue
            self.things[entity_id] = state
            attributes = state.get("attributes") or {}
            if domain == "sensor":
                if _number(state.get("state")) is None and not attributes.get("unit_of_measurement"):
                    continue  # a text sensor: not a reading people ask about
                if len(self.readings) >= p.READING_NAMES:
                    left.append(entity_id)
                    continue
                name = _name(entity_id, taken_readings)
                self.readings[entity_id] = name
                self.device.declare_reading(name, unit=str(attributes.get("unit_of_measurement") or "")[:p.READING_UNIT_CHARS],
                                            about=self.label(entity_id)[:p.READING_ABOUT_CHARS])
            elif domain == "binary_sensor":
                if len(self.readings) < p.READING_NAMES:
                    name = _name(entity_id, taken_readings)
                    self.readings[entity_id] = name
                    self.device.declare_reading(name, about=f"{self.label(entity_id)} is on"[:p.READING_ABOUT_CHARS])
                else:
                    left.append(entity_id)
                if attributes.get("device_class") in EVENT_CLASSES and len(self.events) < p.EVENTS:
                    name = _name(entity_id, taken_events)
                    self.events[entity_id] = name
                    self.device.declare_event(name, about=f"{self.label(entity_id)}: on"[:p.EVENT_ABOUT_CHARS])
            elif domain == "event":
                if len(self.events) < p.EVENTS:
                    name = _name(entity_id, taken_events)
                    self.events[entity_id] = name
                    self.device.declare_event(name, about=self.label(entity_id)[:p.EVENT_ABOUT_CHARS])
                else:
                    left.append(entity_id)
            else:
                self.by_domain.setdefault(domain, []).append(entity_id)
        self._offer()
        return left

    def _names(self, ids):
        text = ", ".join(self.label(entity_id) for entity_id in ids)
        return text

    def _about(self, what, ids, after=""):
        text = f"{what}: {self._names(ids)}{after}"
        return text if len(text) <= p.ABOUT_CHARS else text[:p.ABOUT_CHARS - 1] + "…"

    def _offer(self):
        command = self.device.command
        lights = self.by_domain.get("light", []) + self.by_domain.get("fan", [])
        if lights:
            command("turn_on", about=self._about("Switch on a light or fan", lights, " (brightness 1 to 100 for a light)"),
                    risky=False, moves=False, limit=15, args=["thing", "brightness"])(self.turn_on)
            command("turn_off", about=self._about("Switch off a light or fan", lights), risky=False, moves=False,
                    limit=15, args=["thing"])(self.turn_off)
        switches = self.by_domain.get("switch", []) + self.by_domain.get("input_boolean", [])
        if switches:
            command("switch_on", about=self._about("Switch on a plug or switch", switches), moves=False, limit=15,
                    args=["thing"])(self.switch_on)
            command("switch_off", about=self._about("Switch off a plug or switch", switches), moves=False, limit=15,
                    args=["thing"])(self.switch_off)
        locks = self.by_domain.get("lock", [])
        if locks:
            command("lock", about=self._about("Lock", locks), risky=False, moves=False, limit=20, args=["thing"])(self.lock_it)
            command("unlock", about=self._about("Unlock", locks), risky=True, moves=False, limit=20, args=["thing"])(self.unlock_it)
        covers = self.by_domain.get("cover", [])
        blinds = [entity_id for entity_id in covers if (self.things[entity_id].get("attributes") or {}).get("device_class") in BLIND_COVERS]
        doors = [entity_id for entity_id in covers if entity_id not in blinds]
        if blinds:
            command("open", about=self._about("Open blinds, shades or curtains", blinds), moves=True, limit=60,
                    args=["thing"])(self.open_cover)
            command("close", about=self._about("Close blinds, shades or curtains", blinds), moves=True, limit=60,
                    args=["thing"])(self.close_cover)
        if doors:
            command("open_door", about=self._about("Open a garage door, gate, door or window", doors), risky=True, moves=True,
                    limit=90, args=["thing"])(self.open_cover)
            command("close_door", about=self._about("Close a garage door, gate, door or window", doors), risky=True,
                    moves=True, limit=90, args=["thing"])(self.close_cover)
        climates = self.by_domain.get("climate", [])
        if climates:
            command("set_temperature", about=self._about("Set the heating or cooling to a temperature", climates),
                    risky=False, moves=False, limit=15, args=["thing", "degrees"])(self.set_temperature)
        robots = self.by_domain.get("vacuum", []) + self.by_domain.get("lawn_mower", [])
        if robots:
            command("clean", about=self._about("Start cleaning or mowing", robots), risky=False, moves=True, limit=30,
                    args=["thing"])(self.clean)
            command("dock", about=self._about("Send back to its dock", robots), risky=False, moves=True, limit=30)(self.dock)
        runs = self.by_domain.get("scene", []) + self.by_domain.get("script", [])
        if runs:
            command("run", about=self._about("Run a scene or script", runs), moves=False, limit=30, args=["thing"])(self.run)
        if self.camera_id:
            command("snap", about=f"Take a photo now with {self.camera_id}", risky=False, moves=False, limit=15)(self.snap)
        self.device.on_stop(self.halt)

    # ── Finding the thing a command names ──
    def find(self, thing, domains):
        text = str(thing or "").strip().lower()
        ids = [entity_id for domain in domains for entity_id in self.by_domain.get(domain, [])]
        for entity_id in ids:
            if text in (entity_id, entity_id.split(".", 1)[-1], self.label(entity_id).lower()):
                return entity_id
        loose = text.replace(" ", "_")
        for entity_id in ids:
            if loose == entity_id.split(".", 1)[-1] or loose == self.label(entity_id).lower().replace(" ", "_"):
                return entity_id
        raise ValueError(f"no {'/'.join(domains)} named {thing!r}: {self._names(ids)}"[:200])

    def _service(self, entity_id, service, **data):
        domain = entity_id.split(".", 1)[0]
        self.ha.call(domain, service, {"entity_id": entity_id, **data})
        self.say(f"ha: {domain}.{service} {entity_id}" + (f" {json.dumps(data)}" if data else ""))
        return f"{self.label(entity_id)}: {service.replace('_', ' ')}"

    # ── Commands ──
    def turn_on(self, thing, brightness=None):
        entity_id = self.find(thing, ("light", "fan"))
        data = {}
        if brightness not in (None, "") and entity_id.startswith("light."):
            level = _number(brightness)
            if level is None or not 1 <= level <= 100:
                raise ValueError("brightness: 1 to 100")
            data["brightness_pct"] = level
        return self._service(entity_id, "turn_on", **data)

    def turn_off(self, thing):
        return self._service(self.find(thing, ("light", "fan")), "turn_off")

    def switch_on(self, thing):
        return self._service(self.find(thing, ("switch", "input_boolean")), "turn_on")

    def switch_off(self, thing):
        return self._service(self.find(thing, ("switch", "input_boolean")), "turn_off")

    def lock_it(self, thing):
        return self._service(self.find(thing, ("lock",)), "lock")

    def unlock_it(self, thing):
        return self._service(self.find(thing, ("lock",)), "unlock")

    def open_cover(self, thing):
        return self._service(self.find(thing, ("cover",)), "open_cover")

    def close_cover(self, thing):
        return self._service(self.find(thing, ("cover",)), "close_cover")

    def set_temperature(self, thing, degrees):
        value = _number(degrees)
        if value is None or not 5 <= value <= 35:
            raise ValueError("degrees: 5 to 35")
        return self._service(self.find(thing, ("climate",)), "set_temperature", temperature=value)

    def clean(self, thing):
        entity_id = self.find(thing, ("vacuum", "lawn_mower"))
        return self._service(entity_id, "start" if entity_id.startswith("vacuum.") else "start_mowing")

    def dock(self):
        robots = self.by_domain.get("vacuum", []) + self.by_domain.get("lawn_mower", [])
        for entity_id in robots:
            self._service(entity_id, "return_to_base" if entity_id.startswith("vacuum.") else "dock")
        return f"sent back: {self._names(robots)}"

    def run(self, thing):
        return self._service(self.find(thing, ("scene", "script")), "turn_on")

    def snap(self):
        data = self.ha.camera(self.camera_id)
        if not self.device.photo(data, force=True):
            raise RuntimeError("the camera's picture couldn't be sent")
        return "photo sent"

    def halt(self, why):
        """Stop in the app or a lost line: blinds and doors that move stop where they are; vacuums and mowers pause. All
        at once, each on its own: one that fails, hangs or answers oddly never keeps another from stopping, and Stop
        waits at most HALT_SECONDS for Home Assistant (review 2026-12-16)."""
        calls = [("cover", "stop_cover", entity_id) for entity_id in self.by_domain.get("cover", [])]
        calls += [(entity_id.split(".", 1)[0], "pause", entity_id)
                  for entity_id in self.by_domain.get("vacuum", []) + self.by_domain.get("lawn_mower", [])]

        def one(domain, service, entity_id):
            try:
                self.ha.call(domain, service, {"entity_id": entity_id}, timeout=HALT_SECONDS)
            except Exception as error:  # every other one still stops
                self.say(f"ha: {domain}.{service} {entity_id}: {error}")

        threads = [threading.Thread(target=one, args=call, name="chrysty-ha-stop", daemon=True) for call in calls]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + HALT_SECONDS
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))

    # ── Changes ──
    def value(self, entity_id, state):
        raw = (state or {}).get("state")
        if entity_id.startswith("binary_sensor."):
            return None if raw in (None, "unavailable", "unknown") else raw == "on"
        number = _number(raw)
        if number is not None:
            return number
        return None if raw in (None, "unavailable", "unknown") else str(raw)[:p.READING_STRING]

    def all_readings(self):
        values = {}
        for entity_id, name in self.readings.items():
            values[name] = self.value(entity_id, self.things.get(entity_id))
        return values

    def changed(self, entity_id, new, old):
        if entity_id not in self.things or new is None:
            return
        with self.lock:
            self.things[entity_id] = new
        if entity_id in self.readings:
            self.device.reading(self.readings[entity_id], self.value(entity_id, new))
        name = self.events.get(entity_id)
        if not name:
            return
        if entity_id.startswith("binary_sensor."):
            if new.get("state") != "on" or (old or {}).get("state") == "on":
                return
            data = {}
        else:  # an event entity: its state is when it fired
            if new.get("state") in (None, "unavailable", "unknown") or new.get("state") == (old or {}).get("state"):
                return
            kind = (new.get("attributes") or {}).get("event_type")
            data = {"type": str(kind)[:60]} if kind else {}
        now = time.monotonic()
        if now - self.event_at.get(entity_id, -1e9) < EVENT_EVERY:
            return
        self.event_at[entity_id] = now
        self.device.event(name, **data)


def watch(home, base, token, say, closed, retry=5.0):
    """Home Assistant's live changes (its WebSocket API: state_changed), until `closed` is set. A dropped connection is
    opened again, and every state read once more, so nothing between is missed."""
    url = base.rstrip("/").replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/api/websocket"
    while not closed.is_set():
        ws = None
        try:
            ws = WebSocket(url, timeout=10.0)
            first = _json(ws.recv(10.0))
            if first.get("type") != "auth_required":
                raise ConnectionError("Home Assistant didn't ask to sign in")
            ws.send_text(json.dumps({"type": "auth", "access_token": token}))
            answer = _json(ws.recv(10.0))
            if answer.get("type") != "auth_ok":
                say("ha: Home Assistant refused the token: make a new long-lived token")
                closed.wait(60)
                continue
            ws.send_text(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
            for state in home.ha.states():  # what changed while it wasn't watching
                old = home.things.get(state.get("entity_id"))
                if old is not None and old.get("state") != state.get("state"):
                    home.changed(state.get("entity_id"), state, old)
            say("ha: watching Home Assistant's changes")
            ident, pinged = 1, time.monotonic()
            while not closed.is_set():
                got = ws.recv(1.0)
                if time.monotonic() - pinged > 30:
                    ident += 1
                    pinged = time.monotonic()
                    ws.send_text(json.dumps({"id": ident, "type": "ping"}))
                if not got:
                    continue
                message = _json(got)
                if message.get("type") == "event":
                    data = (message.get("event") or {}).get("data") or {}
                    home.changed(data.get("entity_id"), data.get("new_state"), data.get("old_state"))
        except (OSError, Closed, HandshakeError, ConnectionError, ValueError, PermissionError) as error:
            if not closed.is_set():
                say(f"ha: Home Assistant's live changes stopped ({error}); again in {retry:g} s")
        finally:
            if ws is not None:
                ws.abort()
        closed.wait(retry)


def _json(got):
    if not got or got == "":
        return {}
    opcode, payload = got
    try:
        message = json.loads(payload.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return message if isinstance(message, dict) else {}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="chrysty ha", description="A home's Home Assistant in chrysty.")
    parser.add_argument("address", help="Home Assistant's address: http://homeassistant.local:8123")
    parser.add_argument("--token-env", default="HA_TOKEN", help="the environment variable with a long-lived token (HA_TOKEN)")
    parser.add_argument("--only", nargs="+", default=[], metavar="PATTERN", help='only these entities: "light.*" lock.front_door')
    parser.add_argument("--skip", nargs="+", default=[], metavar="PATTERN", help="never these entities")
    parser.add_argument("--camera", help="a camera entity whose picture snap takes")
    parser.add_argument("--list", action="store_true", help="say what it would offer, then stop (nothing is changed)")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); first run only")
    parser.add_argument("--name", default="Home")
    parser.add_argument("--about", default="")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    token = os.environ.get(args.token_env or "")
    if not token:
        return f"chrysty ha: {args.token_env} is empty: put a long-lived token from Home Assistant in it"
    if args.machine:
        def say(text):
            print(f"@{int(time.time() * 1000)} {text}", flush=True)
    else:
        def say(text):
            print(text, flush=True)
    ha = Ha(args.address, token)
    try:
        states = ha.states()
    except (OSError, ConnectionError, PermissionError, ValueError) as error:
        return f"chrysty ha: can't read Home Assistant at {args.address}: {error}"
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, log=say,
                    about=(args.about or "A home, through Home Assistant")[:200])
    home = Home(device, ha, say, only=args.only, skip=args.skip, camera=args.camera)
    left = home.plan(states)
    commands = ", ".join(sorted(device._commands)) or "none"
    say(f"ha: {len(home.things)} things: commands {commands}; {len(home.readings)} readings; {len(home.events)} events")
    if left:
        say(f"ha: left out {len(left)} (more than chrysty's {p.READING_NAMES} readings or {p.EVENTS} events): "
            f"pick with --only")
    if args.list:
        for entity_id in sorted(home.things):
            role = ("reading " + home.readings[entity_id]) if entity_id in home.readings else ""
            role += (", " if role else "") + ("event " + home.events[entity_id]) if entity_id in home.events else ""
            say(f"  {entity_id}  {home.label(entity_id)}  {role}".rstrip())
        return 0
    for name, value in home.all_readings().items():
        if value is not None:
            device.reading(name, value)
    device.start()
    threading.Thread(target=watch, args=(home, args.address, token, say, device._closed), daemon=True).start()
    try:
        while not device._closed.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        device.close(wait=2.0)
    if device.failure:
        say(f"stopped for good: {device.failure}")
        return 2
    return 0
