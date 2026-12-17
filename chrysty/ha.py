"""chrysty ha: a home's Home Assistant in chrysty: lights, plugs, locks, blinds, heating, vacuums and sensors from
thousands of brands, through Home Assistant's own API.

    chrysty ha http://homeassistant.local:8123 --token-env HA_TOKEN
    chrysty ha http://192.168.1.5:8123 --token-env HA_TOKEN --only "light.*" lock.front_door "sensor.living_room_*"
    chrysty ha ... --camera camera.front_door        snap takes that camera's picture
    chrysty ha ... --list                             what it would offer, then stops (nothing is changed)

The token is a long-lived access token (Home Assistant: your profile → Security → Long-lived access tokens), given in an
environment variable, never on the command line or in a file.

What it offers:
- readings: each sensor that says a number (temperature, power, humidity, battery…) with its unit, the binary sensors,
  then, while there is room, the state of each lock, door, blind, light, plug, heating, vacuum and mower ("jammed",
  "open", "on"…), so its agent reads them rather than guessing
- events: a door, window, motion, smoke, leak or similar sensor turning on, and Home Assistant's event entities
  (doorbells, buttons)
- commands, one per kind, naming the thing: turn_on / turn_off (lights, fans), switch_on / switch_off (plugs and
  switches: chrysty's AI judges them, a plug can power anything), lock / unlock (unlock waits for the owner's tap),
  open / close (blinds, shades, curtains, shutters, awnings), open_door / close_door (garage doors, gates, doors,
  windows, and any cover Home Assistant doesn't say is a blind: the owner's tap), set_temperature (heating),
  clean and dock (vacuums and mowers), run (a scene or a script), snap (with --camera)
Each thing is offered only for what Home Assistant says it can do (its supported_features): a vacuum that can't start
isn't offered to clean, and Stop asks only what can stop to stop. A command answers what Home Assistant says
happened: a lock, a door or a blind is waited for until it is done, and one that ends elsewhere ("jammed", still
"closed") is a failed command in Home Assistant's own words, never a success (simulation tests 2026-12-17).
Alarms, cars, and anything else Home Assistant can do are left out.
"""

import argparse
import fnmatch
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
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

# What Home Assistant says a thing can do: its supported_features bits (Home Assistant's own VacuumEntityFeature,
# LawnMowerEntityFeature, CoverEntityFeature and ClimateEntityFeature), per domain. A thing that says nothing can.
CAN_START = {"vacuum": 8192, "lawn_mower": 1}
CAN_DOCK = {"vacuum": 16, "lawn_mower": 4}
CAN_PAUSE = {"vacuum": 4, "lawn_mower": 2}
CAN_STOP = {"vacuum": 8, "lawn_mower": 8, "cover": 8}
CAN_OPEN = {"cover": 1}
CAN_CLOSE = {"cover": 2}
CAN_SET_TEMPERATURE = {"climate": 1}

# A command that turns or moves something is waited for: the states that mean it's done, those on its way, and what was
# asked. The waits stay under each command's limit (lock 20 s, blinds 60 s, doors 90 s), so its answer always comes.
SETTLE = {
    "lock": ({"locked"}, {"locking"}, "lock"),
    "unlock": ({"unlocked", "open"}, {"unlocking", "opening"}, "unlock"),
    "open_cover": ({"open"}, {"opening"}, "open"),
    "close_cover": ({"closed"}, {"closing"}, "close"),
}
LOCK_WAIT, BLIND_WAIT, DOOR_WAIT = 15.0, 55.0, 85.0
POLL = 0.5  # seconds between two looks at a thing that is on its way
UNKNOWN_GRACE = 3.0  # a thing whose state Home Assistant doesn't know (a door with no sensor): this long, then said so

# The states of what it acts on, as readings, ranked with the sensors (rank 1) while there is room: locks and doors
# first (a home has few, and they are what people ask: "is the front door locked?", "did the garage close?"; a home
# with many sensors would otherwise leave them out), then the sensors, then blinds, heating and robots, then the many
# lights and plugs.
STATE_READINGS = {
    "lock": (0, "locked, unlocked, jammed, open…"),
    "cover": (0, "open, closed, opening or closing"),  # a door, gate or window; a blind is BLIND_RANK
    "climate": (2, "its mode: heat, cool, auto, off…"),
    "vacuum": (2, "cleaning, docked, returning, paused, error…"),
    "lawn_mower": (2, "mowing, docked, returning, paused, error…"),
    "light": (3, "on or off"),
    "switch": (3, "on or off"),
    "input_boolean": (3, "on or off"),
    "fan": (4, "on or off"),
}
BLIND_RANK = 2
ASKED = {"turn_on": "turn on", "turn_off": "turn off", "open_cover": "open", "close_cover": "close",
         "start": "start", "start_mowing": "start mowing", "return_to_base": "go back to its dock",
         "dock": "go back to its dock", "set_temperature": "set its temperature"}


class HomeAssistantError(RuntimeError):
    """Home Assistant answered, with an error, or a thing ended somewhere else than asked: in Home Assistant's own
    words (a thing that can't do that, a lock that jammed, a device that failed). Never a connection problem: Home
    Assistant is there and said so (simulation tests 2026-12-17: a 400 was told to people as "can't reach")."""

    def __init__(self, status, said):
        super().__init__(said)
        self.status = status
        self.said = said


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


def _said(error, path):
    """Home Assistant's own words for an HTTP error: its JSON message, else its text, with the status."""
    try:
        body = error.read(4096) or b""
    except OSError:
        body = b""
    text = ""
    try:
        data = json.loads(body)
        if isinstance(data, dict) and data.get("message"):
            text = str(data["message"])
    except ValueError:
        text = body.decode("utf-8", "replace")
    text = " ".join(text.split())
    if not text or text.startswith(f"{error.code}:"):  # its web server's own "400: Bad Request": nothing more said
        text = f"Home Assistant answered {error.code} to {path}" + (f" ({text.split(':', 1)[-1].strip()})" if text else "")
        return text[:160]
    return f"{text[:150]} ({error.code})"


def _newest(changed, entity_id):
    """The thing's newest state in Home Assistant's answer to a service call (the states that call changed), or None."""
    if not isinstance(changed, list):
        return None
    newest = None
    for state in changed:
        if isinstance(state, dict) and state.get("entity_id") == entity_id:
            newest = state
    return newest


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
            raise HomeAssistantError(error.code, _said(error, path)) from None
        except urllib.error.URLError as error:  # not there: a connection problem, said as one
            raise ConnectionError(f"can't reach Home Assistant at {self.base}: {error.reason}") from None

    def states(self):
        data, _ = self._request("/api/states")
        return json.loads(data)

    def state(self, entity_id, timeout=None):
        """One thing's state now."""
        data, _ = self._request("/api/states/" + urllib.parse.quote(entity_id), timeout=timeout)
        state = json.loads(data)
        return state if isinstance(state, dict) else {}

    def call(self, domain, service, data, timeout=None):
        """Calls a service; returns Home Assistant's answer: the states the call changed (None: not its JSON)."""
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
        self.blinds, self.doors = [], []
        self.cannot = {}          # entity_id → what Home Assistant says it can't do (for the log)
        self.event_at = {}
        self.lock = threading.Lock()

    def _wanted(self, entity_id):
        if self.only and not any(fnmatch.fnmatch(entity_id, pattern) for pattern in self.only):
            return False
        return not any(fnmatch.fnmatch(entity_id, pattern) for pattern in self.skip)

    def label(self, entity_id):
        state = self.things.get(entity_id) or {}
        return str((state.get("attributes") or {}).get("friendly_name") or entity_id.split(".", 1)[-1].replace("_", " "))

    def can(self, entity_id, need):
        """Whether Home Assistant says this thing can do it (`need`: a feature bit per domain). One whose domain needs
        nothing, or that says nothing about its features, can."""
        bit = need.get(entity_id.split(".", 1)[0])
        if bit is None:
            return True
        features = ((self.things.get(entity_id) or {}).get("attributes") or {}).get("supported_features")
        if not isinstance(features, int) or isinstance(features, bool):
            return True
        return bool(features & bit)

    def plan(self, states):
        """Offers what the entities allow; returns what it left out, for the log."""
        left = []
        taken_readings, taken_events = set(), set()
        wanted = []  # (rank, entity_id, unit, about): the readings, declared in this order while there is room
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
                wanted.append((1, entity_id, str(attributes.get("unit_of_measurement") or ""), self.label(entity_id)))
            elif domain == "binary_sensor":
                wanted.append((1, entity_id, "", f"{self.label(entity_id)} is on"))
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
                if domain in STATE_READINGS:
                    rank, what = STATE_READINGS[domain]
                    if domain == "cover" and attributes.get("device_class") in BLIND_COVERS:
                        rank = BLIND_RANK
                    wanted.append((rank, entity_id, "", f"{self.label(entity_id)}: {what}"))
        for _, entity_id, unit, about in sorted(wanted, key=lambda item: item[:2]):
            if len(self.readings) >= p.READING_NAMES:
                left.append(entity_id)
                continue
            name = _name(entity_id, taken_readings)
            self.readings[entity_id] = name
            self.device.declare_reading(name, unit=unit[:p.READING_UNIT_CHARS], about=about[:p.READING_ABOUT_CHARS])
        self._offer()
        return left

    def _names(self, ids):
        text = ", ".join(self.label(entity_id) for entity_id in ids)
        return text

    def _about(self, what, ids, after=""):
        text = f"{what}: {self._names(ids)}{after}"
        return text if len(text) <= p.ABOUT_CHARS else text[:p.ABOUT_CHARS - 1] + "…"

    def _able(self, ids, need, verb):
        """The ones Home Assistant says can do it; the others are kept for the log."""
        able = []
        for entity_id in ids:
            if self.can(entity_id, need):
                able.append(entity_id)
            else:
                self.cannot.setdefault(entity_id, []).append(verb)
        return able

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
        self.blinds = [entity_id for entity_id in covers if (self.things[entity_id].get("attributes") or {}).get("device_class") in BLIND_COVERS]
        self.doors = [entity_id for entity_id in covers if entity_id not in self.blinds]
        opens = self._able(self.blinds, CAN_OPEN, "open")
        closes = self._able(self.blinds, CAN_CLOSE, "close")
        if opens:
            command("open", about=self._about("Open blinds, shades or curtains", opens), moves=True, limit=60,
                    args=["thing"])(self.open_blind)
        if closes:
            command("close", about=self._about("Close blinds, shades or curtains", closes), moves=True, limit=60,
                    args=["thing"])(self.close_blind)
        opens = self._able(self.doors, CAN_OPEN, "open")
        closes = self._able(self.doors, CAN_CLOSE, "close")
        if opens:
            command("open_door", about=self._about("Open a garage door, gate, door or window", opens), risky=True,
                    moves=True, limit=90, args=["thing"])(self.open_door)
        if closes:
            command("close_door", about=self._about("Close a garage door, gate, door or window", closes), risky=True,
                    moves=True, limit=90, args=["thing"])(self.close_door)
        climates = self._able(self.by_domain.get("climate", []), CAN_SET_TEMPERATURE, "be set to one temperature")
        if climates:
            command("set_temperature", about=self._about("Set the heating or cooling to a temperature", climates),
                    risky=False, moves=False, limit=15, args=["thing", "degrees"])(self.set_temperature)
        robots = self.by_domain.get("vacuum", []) + self.by_domain.get("lawn_mower", [])
        starts = self._able(robots, CAN_START, "start")
        docks = self._able(robots, CAN_DOCK, "go back to its dock")
        if starts:
            command("clean", about=self._about("Start cleaning or mowing", starts), risky=False, moves=True, limit=30,
                    args=["thing"])(self.clean)
        if docks:
            command("dock", about=self._about("Send back to its dock", docks), risky=False, moves=True, limit=30)(self.dock)
        runs = self.by_domain.get("scene", []) + self.by_domain.get("script", [])
        if runs:
            command("run", about=self._about("Run a scene or script", runs), moves=False, limit=30, args=["thing"])(self.run)
        if self.camera_id:
            command("snap", about=f"Take a photo now with {self.camera_id}", risky=False, moves=False, limit=15)(self.snap)
        for entity_id in covers + robots:
            if not self._halts(entity_id):
                self.cannot.setdefault(entity_id, []).append("stop with Stop")
        self.device.on_stop(self.halt)

    def cannot_text(self):
        """What Home Assistant says things can't do, so chrysty doesn't offer it (for the log), or ""."""
        return "; ".join(f"{self.label(entity_id)}: {', '.join(verbs)}" for entity_id, verbs in sorted(self.cannot.items()))

    # ── Finding the thing a command names ──
    def find(self, thing, domains, need=None, verb=None, ids=None, kinds=None):
        """The entity a command names, among `ids` (else every one of `domains`). With `need`, a thing that exists but
        can't do it is said plainly ("can't start"), not as "no such thing"."""
        text = str(thing or "").strip().lower()
        ids = [entity_id for domain in domains for entity_id in self.by_domain.get(domain, [])] if ids is None else ids
        found = None
        for entity_id in ids:
            if text in (entity_id, entity_id.split(".", 1)[-1], self.label(entity_id).lower()):
                found = entity_id
                break
        if found is None:
            loose = text.replace(" ", "_")
            for entity_id in ids:
                if loose == entity_id.split(".", 1)[-1] or loose == self.label(entity_id).lower().replace(" ", "_"):
                    found = entity_id
                    break
        if found is None:
            raise ValueError(f"no {kinds or '/'.join(domains)} named {thing!r}: {self._names(ids)}"[:200])
        if need and not self.can(found, need):
            raise ValueError(f"{self.label(found)} can't {verb}: Home Assistant says it doesn't support that"[:200])
        return found

    def _state_now(self, entity_id, keep=None, timeout=None):
        """Its state now, from Home Assistant; `keep` when it can't be read this time (a look that failed once)."""
        try:
            return self.ha.state(entity_id, timeout=timeout).get("state")
        except (OSError, HomeAssistantError, ValueError):
            if keep is not None:
                return keep
            raise

    def _service(self, entity_id, service, wait=None, **data):
        """Calls Home Assistant, then answers what it says happened. With `wait` (seconds, the whole command's: its
        answer comes within its limit), a thing that turns or moves is waited for until Home Assistant says it is done;
        one that ends elsewhere fails the command (see SETTLE)."""
        domain = entity_id.split(".", 1)[0]
        label = self.label(entity_id)
        deadline = time.monotonic() + wait if wait else None
        before = None
        if wait:
            before = self._state_now(entity_id, keep=(self.things.get(entity_id) or {}).get("state"), timeout=5.0)
        try:
            changed = self.ha.call(domain, service, {"entity_id": entity_id, **data},
                                   timeout=max(2.0, min(self.ha.timeout, deadline - time.monotonic())) if wait else None)
        except HomeAssistantError as error:
            raise HomeAssistantError(error.status, f"{label}: {error.said}"[:180]) from None
        except (socket.timeout, TimeoutError):
            if not wait:
                raise
            changed = []  # Home Assistant still at it (a slow lock answers when it is done): its state is read instead
        self.say(f"ha: {domain}.{service} {entity_id}" + (f" {json.dumps(data)}" if data else ""))
        answered = _newest(changed, entity_id)
        state = answered.get("state") if answered else None
        if wait:
            state = self._settle(entity_id, service, state, before, deadline, wait)
            if state is None:
                return None  # stopped while it waited
            self.say(f"ha: {entity_id} is {state}")
        elif state == "unavailable" or (state == "error" and domain in ("vacuum", "lawn_mower")):
            raise HomeAssistantError(0, f"{label}: Home Assistant says it is {state}")
        return self._told(entity_id, service, state, (answered or {}).get("attributes") or {}, data)

    def _settle(self, entity_id, service, state, before, deadline, seconds):
        """Waits for a lock, a door or a blind to finish, until `deadline`: its state once Home Assistant says it is done
        (or "unknown", when Home Assistant can't tell), None when stopped meanwhile. Any other end is the command's
        failure."""
        done, moving, verb = SETTLE[service]
        label = self.label(entity_id)
        moved = state is not None  # Home Assistant's answer has its new state: it changed for this command
        started = time.monotonic()
        while True:
            if state in done:
                return state
            if state == "unavailable":
                raise HomeAssistantError(0, f"{label} didn't {verb}: Home Assistant says it is unavailable")
            if not (state in moving or (not moved and state in (None, before))):
                if state == "unknown":
                    return state
                raise HomeAssistantError(0, f"{label} didn't {verb}: Home Assistant says it is {state}")
            if not moved and (state or before) == "unknown" and time.monotonic() - started >= UNKNOWN_GRACE:
                return "unknown"
            if time.monotonic() >= deadline:
                raise HomeAssistantError(0, f"{label} didn't {verb} in {seconds:g} s: Home Assistant says it is "
                                            f"{state or before or 'unknown'}")
            if self.device.stopping.wait(POLL):
                return None
            state = self._state_now(entity_id, keep=state or before,
                                    timeout=max(1.0, min(5.0, deadline - time.monotonic())))
            moved = moved or state != before

    def _told(self, entity_id, service, state, attributes, data):
        """A command's answer: what Home Assistant says the thing is now, or plainly that it hasn't said."""
        label = self.label(entity_id)
        domain = entity_id.split(".", 1)[0]
        if domain in ("scene", "script"):
            return f"Home Assistant ran {label}"
        if service == "set_temperature" and _number(attributes.get("temperature")) is not None:
            return f"{label} is set to {_number(attributes.get('temperature'))}° now (Home Assistant)"
        asked = ASKED.get(service, service.replace("_", " "))
        if state in (None, ""):
            return f"{label}: asked to {asked}; Home Assistant hasn't said its new state yet"
        if state == "unknown":
            return f"{label}: asked to {asked}; Home Assistant can't tell its state"
        return f"{label} is {state} now (Home Assistant)"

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
        return self._service(self.find(thing, ("lock",)), "lock", wait=LOCK_WAIT)

    def unlock_it(self, thing):
        return self._service(self.find(thing, ("lock",)), "unlock", wait=LOCK_WAIT)

    # Blinds and doors each with their own command: a door is never opened by the blinds' command, which doesn't wait
    # for the owner's tap (simulation tests 2026-12-17).
    def _blind(self, thing, need, verb):
        try:
            return self.find(thing, ("cover",), need, verb, ids=self.blinds, kinds="blind, shade or curtain")
        except ValueError as error:
            try:
                door = self.find(thing, ("cover",), ids=self.doors)
            except ValueError:
                raise error from None
            raise ValueError(f"{self.label(door)} is a door, gate or window: {verb}_door does that, with the owner's "
                             "tap") from None

    def open_blind(self, thing):
        return self._service(self._blind(thing, CAN_OPEN, "open"), "open_cover", wait=BLIND_WAIT)

    def close_blind(self, thing):
        return self._service(self._blind(thing, CAN_CLOSE, "close"), "close_cover", wait=BLIND_WAIT)

    def open_door(self, thing):
        entity_id = self.find(thing, ("cover",), CAN_OPEN, "open", ids=self.doors, kinds="garage door, gate, door or window")
        return self._service(entity_id, "open_cover", wait=DOOR_WAIT)

    def close_door(self, thing):
        entity_id = self.find(thing, ("cover",), CAN_CLOSE, "close", ids=self.doors, kinds="garage door, gate, door or window")
        return self._service(entity_id, "close_cover", wait=DOOR_WAIT)

    def set_temperature(self, thing, degrees):
        value = _number(degrees)
        if value is None or not 5 <= value <= 35:
            raise ValueError("degrees: 5 to 35")
        entity_id = self.find(thing, ("climate",), CAN_SET_TEMPERATURE, "be set to one temperature")
        return self._service(entity_id, "set_temperature", temperature=value)

    def clean(self, thing):
        entity_id = self.find(thing, ("vacuum", "lawn_mower"), CAN_START, "start")
        return self._service(entity_id, "start" if entity_id.startswith("vacuum.") else "start_mowing")

    def dock(self):
        robots = [entity_id for entity_id in self.by_domain.get("vacuum", []) + self.by_domain.get("lawn_mower", [])
                  if self.can(entity_id, CAN_DOCK)]
        sent, failed = [], []
        for entity_id in robots:  # each on its own: one that fails never keeps the others at work
            try:
                self._service(entity_id, "return_to_base" if entity_id.startswith("vacuum.") else "dock")
                sent.append(self.label(entity_id))
            except (HomeAssistantError, OSError, ValueError) as error:
                failed.append(str(error))
        if failed and not sent:
            raise HomeAssistantError(0, "; ".join(failed)[:180])
        return f"sent back: {', '.join(sent)}" + (f"; failed: {'; '.join(failed)}" if failed else "")

    def run(self, thing):
        return self._service(self.find(thing, ("scene", "script")), "turn_on")

    def snap(self):
        data = self.ha.camera(self.camera_id)
        if not self.device.photo(data, force=True):
            raise RuntimeError("the camera's picture couldn't be sent")
        return "photo sent"

    def _halts(self, entity_id):
        """How Stop stops this thing, (domain, service), or None when Home Assistant says it can't be stopped: a blind
        or a door stops where it is, a vacuum or a mower pauses (or stops, when it can't pause)."""
        domain = entity_id.split(".", 1)[0]
        if domain == "cover":
            return ("cover", "stop_cover") if self.can(entity_id, CAN_STOP) else None
        if self.can(entity_id, CAN_PAUSE):
            return domain, "pause"
        if self.can(entity_id, CAN_STOP):
            return domain, "stop"
        return None

    def halt(self, why):
        """Stop in the app or a lost line: blinds and doors that move stop where they are; vacuums and mowers pause. All
        at once, each on its own: one that fails, hangs or answers oddly never keeps another from stopping, and Stop
        waits at most HALT_SECONDS for Home Assistant (review 2026-12-16). Only what Home Assistant says can stop is
        asked to (simulation tests 2026-12-17: five refusals at each Stop)."""
        calls = []
        for entity_id in self.by_domain.get("cover", []) + self.by_domain.get("vacuum", []) + self.by_domain.get("lawn_mower", []):
            how = self._halts(entity_id)
            if how:
                calls.append((*how, entity_id))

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
        domain = entity_id.split(".", 1)[0]
        if domain in STATE_READINGS:  # what it acts on: its state as Home Assistant says it ("jammed", "unavailable")
            return None if raw is None else str(raw)[:p.READING_STRING]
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
        except (OSError, Closed, HandshakeError, ConnectionError, ValueError, PermissionError, HomeAssistantError) as error:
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
    except (OSError, ConnectionError, PermissionError, ValueError, HomeAssistantError) as error:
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
    if home.cannot:
        say(f"ha: Home Assistant says these can't, so it isn't offered: {home.cannot_text()}")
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
