"""chrysty sim: a home on this computer, to build and try agents before the hardware (or without any).

    chrysty sim                         a home: Rover (a robot), Feeder (a cat feeder), Home (lights, door, heating), Fridge
    chrysty sim --only rover feeder     some of them
    chrysty sim --local                 a line on this computer for each: try it with nothing reaching chrysty
    chrysty sim --speed 20              the story twenty times faster (the cat gets hungry in minutes)
    chrysty sim --as mcp                the rover as an MCP server on stdin and stdout, for the mcp bridge:
                                        chrysty mcp --run "chrysty sim --as mcp" --stop stop_motors --name Rover

Each one is a real device in chrysty, paired with its own code the first time (asked, or --code rover=K7Q-29F), kept in
~/.chrysty/sim-<name>.key. Your agents and apps use them as they would the real ones: Rover goes to places (`go_to`),
docks, takes photos (`snap`), speaks (`say`) and tells when it is stuck, arrives or sees the cat; Feeder feeds and tells
when the cat ate; Home switches lights, locks the door and heats; Fridge tells when its door stays open.

The view at http://127.0.0.1:8765 shows the home as it is and lets you play the story (the cat walks, a sock on the
floor, the doorbell, the fridge left open), so you can see what your agents do when it happens. It is on this computer
only. For a real robot or a big simulator (Gazebo, Isaac Sim, Webots), see the ros and mcp bridges.
"""

import argparse
import base64
import json
import math
import os
import random
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .device import Device, home

# The home, in meters. Rooms are (x0, y0, x1, y1); places are where `go_to` drives.
ROOMS = {
    "bedroom": (-3.0, -1.5, -1.0, 1.5),
    "living_room": (-1.0, -1.5, 2.0, 1.5),
    "kitchen": (2.0, -1.5, 5.0, 2.5),
    "hallway": (-3.0, 1.5, 2.0, 3.0),
}
PLACES = {"living_room": (0.5, 0.0), "kitchen": (3.4, 0.6), "hallway": (-0.5, 2.25), "bedroom": (-2.0, 0.0),
          "front_door": (-2.6, 2.25), "dock": (1.5, -1.1)}
FEEDER_AT = (4.5, -1.0)
FRIDGE_AT = (4.6, 2.1)
COLORS = {"bedroom": (172, 160, 210), "living_room": (235, 214, 170), "kitchen": (190, 225, 200), "hallway": (215, 205, 190)}
DEVICES = ("rover", "feeder", "home", "fridge")
SHOWN = {"rover": "Rover", "feeder": "Feeder", "home": "Home", "fridge": "Fridge"}
ABOUT = {
    "rover": "Simulated home robot with a camera (chrysty sim)",
    "feeder": "Simulated cat feeder with a bowl camera (chrysty sim)",
    "home": "Simulated smart home: lights, front door lock, heating (chrysty sim)",
    "fridge": "Simulated fridge with a door sensor and a camera (chrysty sim)",
}
ROVER_SPEED = 0.3  # m/s


def room_at(x, y):
    for name, (x0, y0, x1, y1) in ROOMS.items():
        if x0 <= x <= x1 and y0 <= y <= y1:
            return name
    return "living_room"


def _place_name(text):
    return str(text).strip().lower().replace(" ", "_").replace("-", "_")


# ── Pictures (no Pillow needed) ──────────────────────────────────────────────────────────────────────────────────

class Canvas:
    def __init__(self, width, height, rgb):
        self.width, self.height = width, height
        self.pixels = bytearray(bytes(rgb) * (width * height))

    def rect(self, x0, y0, x1, y1, rgb):
        x0, x1 = max(0, int(x0)), min(self.width, int(x1))
        y0, y1 = max(0, int(y0)), min(self.height, int(y1))
        if x1 <= x0:
            return
        row = bytes(rgb) * (x1 - x0)
        for y in range(y0, y1):
            at = (y * self.width + x0) * 3
            self.pixels[at:at + len(row)] = row

    def circle(self, cx, cy, radius, rgb):
        for y in range(max(0, int(cy - radius)), min(self.height, int(cy + radius) + 1)):
            half = math.sqrt(max(0.0, radius * radius - (y - cy) ** 2))
            self.rect(cx - half, y, cx + half + 1, y + 1, rgb)

    def dim(self, factor):
        table = bytes(min(255, int(value * factor)) for value in range(256))
        self.pixels = bytearray(self.pixels.translate(table))

    def png(self):
        stride = self.width * 3
        raw = b"".join(b"\x00" + bytes(self.pixels[y * stride:(y + 1) * stride]) for y in range(self.height))

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

        header = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def _cat(canvas, x, y, size=1.0):
    orange, dark = (232, 140, 50), (90, 50, 20)
    canvas.circle(x, y, 14 * size, orange)                    # body
    canvas.circle(x + 16 * size, y - 12 * size, 9 * size, orange)   # head
    canvas.rect(x + 9 * size, y - 24 * size, x + 13 * size, y - 17 * size, orange)   # ears
    canvas.rect(x + 19 * size, y - 24 * size, x + 23 * size, y - 17 * size, orange)
    canvas.rect(x + 13 * size, y - 14 * size, x + 15 * size, y - 12 * size, dark)    # eyes
    canvas.rect(x + 19 * size, y - 14 * size, x + 21 * size, y - 12 * size, dark)
    canvas.rect(x - 26 * size, y - 3 * size, x - 12 * size, y + 1 * size, orange)    # tail


# ── The world ────────────────────────────────────────────────────────────────────────────────────────────────────

class World:
    """The simulated home. Time is the world's own (seconds since midnight), `speed` times the real time."""

    def __init__(self, speed=1.0, seed=None, clock="18:00", story=True):
        self.random = random.Random(seed)
        self.lock = threading.RLock()
        self.speed = max(0.1, min(float(speed), 600.0))
        self.story = story
        hours, minutes = (int(part) for part in clock.split(":"))
        self.t = float(hours * 3600 + minutes * 60)
        self.rover = {"x": PLACES["dock"][0], "y": PLACES["dock"][1], "yaw": 90.0, "battery": 86.0, "target": None,
                      "docked": True, "stuck": False, "said": "", "said_until": 0.0, "place": "dock", "low": False,
                      "halts": 0}
        self.cat = {"room": "bedroom", "x": -2.4, "y": 0.8, "hunger": 0.55, "next_walk": self.t + 240.0}
        self.sock = None  # (room, x, y): the rover gets stuck on it
        self.feeder = {"food": 72.0, "bowl": 0, "jammed": False, "low": False}
        self.home = {"lights": {room: False for room in ROOMS}, "locked": True, "door_open": False,
                     "temperature": 19.4, "humidity": 46.0, "heat": 20.0}
        self.fridge = {"temperature": 4.0, "open": False, "open_since": None, "told_open": False, "told_warm": False,
                       "close_at": None}
        self.events = deque()  # (device, name, data, photo)
        self.log = deque(maxlen=80)
        self.next_bell = self.t + self.random.uniform(1200.0, 3600.0)
        self.next_fridge = self.t + self.random.uniform(1800.0, 5400.0)
        self.cat_seen_at = -1e9
        self.connected = {}  # device → bool, for the view
        self.names = dict(SHOWN)

    # What happens, said once.
    def _event(self, device, name, photo=None, **data):
        self.events.append((device, name, data, photo))
        self.note(f"{self.names.get(device, device)}: {name}" + (f" {json.dumps(data)}" if data else ""))

    def note(self, text):
        self.log.appendleft({"at": self.clock(), "text": text})

    def clock(self):
        minutes = int(self.t // 60) % (24 * 60)
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    def night(self):
        hour = int(self.t // 3600) % 24
        return hour >= 21 or hour < 7

    # ── Rover ──
    def drive(self, place):
        with self.lock:
            rover = self.rover
            if rover["stuck"]:
                raise RuntimeError(f"stuck in the {room_at(rover['x'], rover['y']).replace('_', ' ')}")
            if rover["battery"] <= 0:
                raise RuntimeError("its battery is empty")
            rover["target"] = place
            rover["docked"] = False
            self.note(f"{self.names['rover']}: going to the {place.replace('_', ' ')}")
            return rover["halts"]

    def halt(self, why="stop"):
        with self.lock:
            if self.rover["target"] is not None:
                self.rover["target"] = None
                self.rover["halts"] += 1
                self.note(f"{self.names['rover']}: stopped ({why})")

    def say(self, words):
        with self.lock:
            self.rover["said"] = str(words)[:300]
            self.rover["said_until"] = time.monotonic() + 8.0
            self.note(f"{self.names['rover']} says: {self.rover['said']}")

    def rover_photo(self):
        """What the rover's camera sees now: its room, lit or not, and the cat when it is there."""
        with self.lock:
            room = room_at(self.rover["x"], self.rover["y"])
            canvas = Canvas(160, 120, COLORS[room])
            canvas.rect(0, 78, 160, 120, tuple(max(0, value - 45) for value in COLORS[room]))  # the floor
            if room == "kitchen":
                canvas.rect(110, 18, 150, 80, (236, 240, 242))   # the fridge
                canvas.rect(14, 64, 52, 80, (150, 150, 160))     # the feeder
            if room == "hallway":
                canvas.rect(8, 14, 46, 80, (120, 80, 50) if self.home["locked"] else (60, 40, 25))   # the front door
            if room == "bedroom":
                canvas.rect(70, 54, 150, 84, (120, 110, 170))    # the bed
            if self.sock and self.sock[0] == room:
                canvas.rect(64, 96, 84, 104, (240, 240, 250))
            cat_here = self.cat["room"] == room
            if cat_here:
                _cat(canvas, 80, 84)
            if self.night() and not self.home["lights"][room]:
                canvas.dim(0.25)
            return canvas.png(), room, cat_here

    def bowl_photo(self):
        with self.lock:
            canvas = Canvas(160, 120, (200, 196, 188))
            canvas.rect(30, 70, 130, 96, (90, 90, 110))                  # the bowl
            grains = min(self.feeder["bowl"], 60)
            canvas.rect(36, 82 - grains // 6, 124, 84, (160, 110, 60))   # the food in it
            if self.cat["room"] == "kitchen":
                _cat(canvas, 120, 60, 0.8)
            return canvas.png()

    def fridge_photo(self):
        with self.lock:
            canvas = Canvas(160, 120, (236, 240, 242) if self.fridge["open"] else (210, 214, 218))
            for shelf in (40, 76):
                canvas.rect(10, shelf, 150, shelf + 3, (180, 186, 190))
            canvas.rect(20, 22, 44, 40, (220, 60, 60))    # tomatoes
            canvas.rect(60, 18, 76, 40, (250, 250, 250))  # milk
            canvas.rect(96, 58, 140, 76, (250, 220, 120))  # cheese
            return canvas.png()

    # ── Time goes by ──
    def step(self, dt):
        with self.lock:
            self.t += dt
            self._rover(dt)
            self._cat(dt)
            self._feeder()
            self._home(dt)
            self._fridge(dt)
            if self.story:
                self._story()

    def _rover(self, dt):
        rover = self.rover
        before = room_at(rover["x"], rover["y"])
        if rover["target"] and not rover["stuck"]:
            goal = PLACES[rover["target"]]
            dx, dy = goal[0] - rover["x"], goal[1] - rover["y"]
            distance = math.hypot(dx, dy)
            reach = ROVER_SPEED * dt
            if distance > 1e-6:
                rover["yaw"] = math.degrees(math.atan2(dy, dx))
            if distance <= reach:
                rover["x"], rover["y"] = goal
            else:
                rover["x"] += dx / distance * reach
                rover["y"] += dy / distance * reach
            rover["battery"] = max(0.0, rover["battery"] - 0.05 * min(dt, distance / ROVER_SPEED + 1e-9))
            if self.sock and math.hypot(rover["x"] - self.sock[1], rover["y"] - self.sock[2]) < 0.35:
                rover["stuck"] = True
                rover["target"] = None
                rover["place"] = room_at(rover["x"], rover["y"])
                photo, _, _ = self.rover_photo()
                self._event("rover", "stuck", photo, place=rover["place"])
            elif distance <= reach:
                place = rover["target"]
                rover["target"] = None
                rover["place"] = place
                if place == "dock":
                    rover["docked"] = True
                    self._event("rover", "docked")
                else:
                    self._event("rover", "arrived", place=place)
            elif rover["battery"] <= 0:
                rover["target"] = None
                self._event("rover", "battery_empty")
        elif rover["docked"]:
            rover["battery"] = min(100.0, rover["battery"] + 0.25 * dt)
        else:
            rover["battery"] = max(0.0, rover["battery"] - 0.002 * dt)
        if rover["battery"] < 20 and not rover["low"]:
            rover["low"] = True
            self._event("rover", "battery_low", percent=round(rover["battery"]))
        elif rover["battery"] > 30:
            rover["low"] = False
        now_in = room_at(rover["x"], rover["y"])
        if now_in != before:
            if now_in == "hallway":
                self._event("home", "motion", room="hallway")
            self._spot_cat()

    def _spot_cat(self):
        """The rover's own detector: the cat in front of its camera, once a minute at most."""
        rover = self.rover
        room = room_at(rover["x"], rover["y"])
        if self.cat["room"] == room and self.t - self.cat_seen_at >= 60:
            self.cat_seen_at = self.t
            photo, _, _ = self.rover_photo()
            self._event("rover", "seen_cat", photo, room=room)

    def _cat(self, dt):
        cat = self.cat
        cat["hunger"] = min(1.5, cat["hunger"] + dt / (4 * 3600))
        if self.story and self.t >= cat["next_walk"]:
            hungry = cat["hunger"] >= 0.8 and self.feeder["bowl"] > 0
            self.move_cat("kitchen" if hungry else self.random.choice(sorted(ROOMS)))
            cat["next_walk"] = self.t + self.random.uniform(180.0, 480.0)
        if cat["room"] == "kitchen" and cat["hunger"] >= 0.8 and self.feeder["bowl"] > 0:
            grams = min(self.feeder["bowl"], 25)
            self.feeder["bowl"] -= grams
            cat["hunger"] = 0.0
            self._event("feeder", "cat_ate", self.bowl_photo(), grams=grams)

    def move_cat(self, room):
        cat = self.cat
        if room not in ROOMS or room == cat["room"]:
            return
        x0, y0, x1, y1 = ROOMS[room]
        cat["room"] = room
        cat["x"] = self.random.uniform(x0 + 0.4, x1 - 0.4)
        cat["y"] = self.random.uniform(y0 + 0.4, y1 - 0.4)
        self.note(f"the cat walks to the {room.replace('_', ' ')}")
        if room == "hallway":
            self._event("home", "motion", room="hallway")
        if room_at(self.rover["x"], self.rover["y"]) == room:
            self._spot_cat()

    def _feeder(self):
        feeder = self.feeder
        if feeder["food"] < 15 and not feeder["low"]:
            feeder["low"] = True
            self._event("feeder", "food_low", percent=round(feeder["food"]))
        elif feeder["food"] >= 20:
            feeder["low"] = False

    def _home(self, dt):
        hall = self.home
        hall["temperature"] += (hall["heat"] - hall["temperature"]) * min(1.0, dt / 1800.0)
        hall["humidity"] = max(30.0, min(70.0, hall["humidity"] + self.random.uniform(-0.05, 0.05) * dt ** 0.5))

    def _fridge(self, dt):
        fridge = self.fridge
        if fridge["open"]:
            fridge["temperature"] = min(15.0, fridge["temperature"] + 0.01 * dt)
            if fridge["open_since"] is not None and self.t - fridge["open_since"] > 60 and not fridge["told_open"]:
                fridge["told_open"] = True
                self._event("fridge", "door_left_open", self.fridge_photo(), minutes=round((self.t - fridge["open_since"]) / 60, 1))
            if fridge["close_at"] is not None and self.t >= fridge["close_at"]:
                self.set_fridge(False)
        else:
            fridge["temperature"] += (4.0 - fridge["temperature"]) * min(1.0, dt / 900.0)
        if fridge["temperature"] > 8 and not fridge["told_warm"]:
            fridge["told_warm"] = True
            self._event("fridge", "too_warm", degrees=round(fridge["temperature"], 1))
        elif fridge["temperature"] < 6:
            fridge["told_warm"] = False

    def set_fridge(self, open_):
        fridge = self.fridge
        if fridge["open"] == open_:
            return
        fridge["open"] = open_
        fridge["open_since"] = self.t if open_ else None
        fridge["told_open"] = False
        fridge["close_at"] = None
        self.note("the fridge door is " + ("open" if open_ else "closed"))

    def _story(self):
        if self.t >= self.next_bell:
            self.next_bell = self.t + self.random.uniform(1800.0, 5400.0)
            self._event("home", "doorbell")
        if self.t >= self.next_fridge:
            self.next_fridge = self.t + self.random.uniform(3600.0, 9000.0)
            if not self.fridge["open"]:
                self.set_fridge(True)
                self.fridge["close_at"] = self.t + self.random.uniform(120.0, 300.0)

    # ── The view's story buttons ──
    def play(self, what, value=None):
        """One thing happens because you asked in the view (or typed it)."""
        with self.lock:
            if what == "cat" and value in ROOMS:
                self.move_cat(value)
            elif what == "hungry":
                self.cat["hunger"] = 1.0
                self.note("the cat is hungry")
            elif what == "sock" and value in ROOMS:
                x0, y0, x1, y1 = ROOMS[value]
                spot = PLACES.get(value, ((x0 + x1) / 2, (y0 + y1) / 2))
                self.sock = (value, spot[0] + 0.2, spot[1])  # right by the room's place: the rover meets it there
                self.note(f"a sock on the {value.replace('_', ' ')} floor")
            elif what == "pickup":
                self.sock = None
                self.rover["stuck"] = False
                self.note("the sock is picked up")
            elif what == "doorbell":
                self._event("home", "doorbell")
            elif what == "fridge":
                self.set_fridge(value == "open")
            elif what == "jam":
                self.feeder["jammed"] = True
                self._event("feeder", "jammed")
            elif what == "unjam":
                self.feeder["jammed"] = False
                self.note("the feeder works again")
            elif what == "refill":
                self.feeder["food"] = 100.0
                self.note("the feeder is full again")
            elif what == "clock" and isinstance(value, str) and ":" in value:
                hours, minutes = (int(part) for part in value.split(":"))
                self.t = (self.t // 86400) * 86400 + hours * 3600 + minutes * 60
                self.note(f"it is {self.clock()}")
            elif what == "speed":
                self.speed = max(0.1, min(float(value), 600.0))
                self.note(f"time goes {self.speed:g} times as fast")
            else:
                raise ValueError(f"nothing to play: {what} {value or ''}".strip())

    # ── For the view ──
    def state(self):
        with self.lock:
            rover = dict(self.rover)
            rover["said"] = rover["said"] if time.monotonic() < rover.pop("said_until") else ""
            rover["room"] = room_at(rover["x"], rover["y"])
            return {"clock": self.clock(), "night": self.night(), "speed": self.speed, "rooms": ROOMS, "places": PLACES,
                    "feederAt": FEEDER_AT, "fridgeAt": FRIDGE_AT, "rover": rover, "cat": dict(self.cat),
                    "sock": self.sock, "feeder": dict(self.feeder), "home": json.loads(json.dumps(self.home)),
                    "fridge": {k: v for k, v in self.fridge.items() if k in ("temperature", "open")},
                    "log": list(self.log), "devices": dict(self.connected), "names": dict(self.names)}


# ── The devices ──────────────────────────────────────────────────────────────────────────────────────────────────

def add_rover(world, device):
    @device.command("go_to", about="Go to a place: living_room, kitchen, hallway, bedroom, front_door or dock",
                    risky=False, moves=True, limit=180)
    def go_to(place):
        place = _place_name(place)
        if place not in PLACES:
            raise ValueError(f"no place named {place}: {', '.join(PLACES)}")
        halts = world.drive(place)
        while True:
            if device.stopping.is_set():
                world.halt("Stop")
                return "stopped"
            with world.lock:
                rover = world.rover
                if rover["stuck"]:
                    raise RuntimeError(f"stuck in the {rover['place'].replace('_', ' ')}")
                if rover["halts"] != halts:
                    return "stopped"
                if rover["target"] is None:
                    if rover["place"] == place:
                        return f"arrived: {place.replace('_', ' ')}"
                    raise RuntimeError("stopped before arriving")
            time.sleep(0.05)

    @device.command("dock", about="Go back to its charger", risky=False, moves=True, limit=180)
    def dock():
        go_to("dock")
        return "docked, charging"

    @device.command("snap", about="Take a photo with its camera now", risky=False, moves=False, limit=10)
    def snap():
        photo, room, cat_here = world.rover_photo()
        device.photo(photo, force=True)
        return f"photo of the {room.replace('_', ' ')}" + (", the cat is there" if cat_here else "")

    @device.command("say", about="Say these words out loud", risky=False, moves=False, limit=20)
    def say(words):
        world.say(words)
        return "said"

    @device.on_stop
    def stop(why):
        world.halt(why)

    device.declare_reading("battery", unit="%", about="Battery left")
    device.declare_reading("place", about="Where it is: a room or a place it went to")
    device.declare_event("arrived", about="Got to the place it was sent to")
    device.declare_event("docked", about="Back on its charger")
    device.declare_event("stuck", about="Can't move any more (something on the floor)")
    device.declare_event("battery_low", about="Battery under 20 %")
    device.declare_event("battery_empty", about="Stopped: the battery is empty")
    device.declare_event("seen_cat", about="Its camera saw the cat")

    def readings(state):
        rover = state["rover"]
        return {"battery": round(rover["battery"]), "place": rover["place"] if not rover["target"] else "on the way"}

    return readings


def add_feeder(world, device):
    @device.command("feed", about="Drop dry food in the bowl (grams, 5 to 60)", risky=False, moves=True, limit=20)
    def feed(grams=20):
        grams = int(grams)
        if not 5 <= grams <= 60:
            raise ValueError("between 5 and 60 grams")
        with world.lock:
            if world.feeder["jammed"]:
                raise RuntimeError("the feeder is jammed")
            if world.feeder["food"] < grams / 10:
                raise RuntimeError("the tank is empty")
        end = time.monotonic() + 3.0 / world.speed
        while time.monotonic() < end:
            if device.stopping.is_set():
                return "stopped"
            time.sleep(0.02)
        with world.lock:
            world.feeder["bowl"] += grams
            world.feeder["food"] = max(0.0, world.feeder["food"] - grams / 10)
            world.note(f"{world.names['feeder']}: {grams} g in the bowl")
        return f"{grams} g in the bowl"

    @device.command("snap", about="Take a photo of the bowl now", risky=False, moves=False, limit=10)
    def snap():
        device.photo(world.bowl_photo(), force=True)
        return "photo of the bowl"

    device.declare_reading("food_left", unit="%", about="Dry food left in the tank")
    device.declare_reading("bowl", unit="g", about="Food in the bowl")
    device.declare_event("cat_ate", about="The cat ate from the bowl")
    device.declare_event("food_low", about="The tank is almost empty")
    device.declare_event("jammed", about="The feeder is jammed")

    def readings(state):
        return {"food_left": round(state["feeder"]["food"]), "bowl": state["feeder"]["bowl"]}

    return readings


def _on(value):
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "on", "yes"):
        return True
    if text in ("0", "false", "off", "no"):
        return False
    raise ValueError("on is true or false")


def add_home(world, device):
    @device.command("set_light", about="Switch a room's light on or off (room: living_room, kitchen, hallway, "
                                       "bedroom or all; on: true or false)", risky=False, moves=False, limit=5)
    def set_light(room, on):
        room, on = _place_name(room), _on(on)
        with world.lock:
            rooms = list(ROOMS) if room == "all" else [room]
            if any(name not in ROOMS for name in rooms):
                raise ValueError(f"no room named {room}")
            for name in rooms:
                world.home["lights"][name] = on
            world.note(f"{world.names['home']}: {room.replace('_', ' ')} light {'on' if on else 'off'}")
        return f"{room.replace('_', ' ')}: {'on' if on else 'off'}"

    @device.command("lock_door", about="Lock the front door", risky=False, moves=False, limit=5)
    def lock_door():
        with world.lock:
            world.home["locked"] = True
            world.note(f"{world.names['home']}: front door locked")
        return "locked"

    @device.command("unlock_door", about="Unlock the front door", risky=True, moves=False, limit=5)
    def unlock_door():
        with world.lock:
            world.home["locked"] = False
            world.note(f"{world.names['home']}: front door unlocked")
        return "unlocked"

    @device.command("set_heat", about="Set the heating to a temperature (°C, 10 to 26)", risky=False, moves=False, limit=5)
    def set_heat(degrees):
        degrees = float(degrees)
        if not 10 <= degrees <= 26:
            raise ValueError("between 10 and 26 °C")
        with world.lock:
            world.home["heat"] = degrees
            world.note(f"{world.names['home']}: heating set to {degrees:g} °C")
        return f"heating at {degrees:g} °C"

    device.declare_reading("temperature", unit="°C", about="Living room temperature")
    device.declare_reading("humidity", unit="%", about="Living room humidity")
    device.declare_reading("door", about="Front door: locked or unlocked")
    device.declare_reading("lights_on", about="How many rooms have their light on")
    device.declare_event("motion", about="Something moved in the hallway")
    device.declare_event("doorbell", about="Someone rang the doorbell")

    def readings(state):
        hall = state["home"]
        return {"temperature": round(hall["temperature"], 1), "humidity": round(hall["humidity"]),
                "door": "locked" if hall["locked"] else "unlocked", "lights_on": sum(hall["lights"].values())}

    return readings


def add_fridge(world, device):
    @device.command("snap", about="Take a photo inside the fridge now", risky=False, moves=False, limit=10)
    def snap():
        device.photo(world.fridge_photo(), force=True)
        return "photo inside the fridge"

    device.declare_reading("fridge_temperature", unit="°C", about="Temperature inside the fridge")
    device.declare_reading("door_open", about="The fridge door is open")
    device.declare_event("door_left_open", about="The door stayed open more than a minute")
    device.declare_event("too_warm", about="Over 8 °C inside")

    def readings(state):
        return {"fridge_temperature": round(state["fridge"]["temperature"], 1), "door_open": state["fridge"]["open"]}

    return readings


ADD = {"rover": add_rover, "feeder": add_feeder, "home": add_home, "fridge": add_fridge}


class Sim:
    """The world, its devices and the loop that moves time on and tells chrysty what happened."""

    def __init__(self, world, devices, log=None):
        self.world = world
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.devices = devices      # name → Device
        self.readings = {}          # name → fn(state) → {reading: value}
        self.sent = {}
        self.done = threading.Event()
        for name, device in devices.items():
            self.readings[name] = ADD[name](world, device)
            world.connected[name] = False

    def start(self):
        for device in self.devices.values():
            device.start()
        threading.Thread(target=self._loop, name="chrysty-sim", daemon=True).start()
        return self

    def _loop(self):
        last = time.monotonic()
        while not self.done.wait(0.1):
            now = time.monotonic()
            try:
                self.world.step((now - last) * self.world.speed)
                self.flush()
            except Exception as error:  # the story goes on: one bad moment is said, never the end of the sim
                self.log(f"chrysty sim: {type(error).__name__}: {error}")
            last = now

    def flush(self):
        """Readings that changed, and what happened, to each device's line."""
        state = self.world.state()
        for name, device in self.devices.items():
            self.world.connected[name] = device.connected.is_set()
            values = self.readings[name](state)
            changed = {key: value for key, value in values.items() if self.sent.get((name, key), object()) != value}
            if changed:
                device.readings(**changed)
                self.sent.update({(name, key): value for key, value in changed.items()})
        while True:
            try:
                who, event, data, photo = self.world.events.popleft()
            except IndexError:
                break
            device = self.devices.get(who)
            if device is None:
                continue
            device.event(event, **data)
            if photo is not None:
                device.photo(photo, force=True)  # right after the event: the alert shows it

    def close(self):
        self.done.set()
        for device in self.devices.values():
            device.close(wait=1.0)


# ── The view ─────────────────────────────────────────────────────────────────────────────────────────────────────

def serve_view(sim, port, lines=None):
    """http://127.0.0.1:<port>: the home as it is, the story's buttons, and with --local a box to send commands."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sim.html"), encoding="utf-8") as handle:
        page = handle.read()

    class View(BaseHTTPRequestHandler):
        def _send(self, status, body, kind="application/json"):
            data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _ours(self):
            """Only this computer's own pages (review 2026-12-16): a site whose name was pointed at 127.0.0.1 (DNS
            rebinding) reaches here with its own name as Host, and another site's page with its own Origin."""
            port = self.server.server_port
            local = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
            if self.headers.get("Host") not in local:
                self._send(403, {"error": "other_site"})
                return False
            origin = self.headers.get("Origin")
            if origin is not None and origin not in {f"http://{host}" for host in local}:
                self._send(403, {"error": "other_site"})  # another site's page can't press the buttons
                return False
            return True

        def do_GET(self):  # noqa: N802
            if not self._ours():
                return
            path = urllib.parse.urlsplit(self.path).path  # the page asks /photo/rover?<time>: a new picture each time
            if path in ("/", "/index.html"):
                self._send(200, page.replace("__LOCAL__", "true" if lines else "false"), "text/html; charset=utf-8")
            elif path == "/state":
                state = sim.world.state()
                if lines:
                    state["answers"] = [answer for line in lines.values() for answer in line.answers][-12:]
                self._send(200, state)
            elif path.startswith("/photo/"):
                which = path.split("/")[-1]
                photo = {"rover": lambda: sim.world.rover_photo()[0], "feeder": sim.world.bowl_photo,
                         "fridge": sim.world.fridge_photo}.get(which)
                self._send(200, photo(), "image/png") if photo else self._send(404, {"error": "not_found"})
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):  # noqa: N802
            if not self._ours():
                return None
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad_json"})
            try:
                if self.path == "/play":
                    sim.world.play(body.get("what"), body.get("value"))
                    return self._send(200, {"ok": True})
                if self.path == "/do" and lines:
                    line = lines.get(body.get("device"))
                    if line is None or line.conn is None:
                        return self._send(409, {"error": "not_connected"})
                    line.ask(str(body.get("name")), body.get("args") if isinstance(body.get("args"), dict) else {})
                    return self._send(200, {"ok": True})
            except (ValueError, TypeError) as error:
                return self._send(400, {"error": str(error)})
            self._send(404, {"error": "not_found"})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), View)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="chrysty-sim-view", daemon=True).start()
    return server


class _Console:
    """With --local: a line on this computer for one device, that keeps its answers for the view."""

    def __init__(self, name, line=None):
        from .localline import LocalLine
        self.name = name
        self.line = line or LocalLine(keep=False)
        self.answers = deque(maxlen=12)
        self.count = 0
        self.line.listeners.append(self._heard)

    @property
    def conn(self):
        return self.line.conn

    def ask(self, command, args):
        self.count += 1
        self.line.send({"t": "do", "id": f"{self.name}-{self.count}", "name": command, "args": args, "limit": 180,
                        "by": "you"})
        self.answers.append({"device": self.name, "text": f"→ {command} {json.dumps(args) if args else ''}".strip()})

    def _heard(self, message):
        if message.get("t") == "done":
            result = message.get("v") if message.get("ok") else f"refused: {message.get('err')}"
            self.answers.append({"device": self.name, "text": f"← {result}"})


# ── The rover as an MCP server (--as mcp) ────────────────────────────────────────────────────────────────────────

MCP_TOOLS = [
    {"name": "go_to", "description": "Go to a place in the home",
     "inputSchema": {"type": "object", "properties": {"place": {"type": "string", "enum": sorted(PLACES)}}, "required": ["place"]},
     "annotations": {"destructiveHint": False}},
    {"name": "dock", "description": "Go back to the charger", "inputSchema": {"type": "object"},
     "annotations": {"destructiveHint": False}},
    {"name": "snap", "description": "Take a photo with the camera", "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": True}},
    {"name": "say", "description": "Say words out loud",
     "inputSchema": {"type": "object", "properties": {"words": {"type": "string"}}, "required": ["words"]},
     "annotations": {"destructiveHint": False}},
    {"name": "battery", "description": "Battery left, in percent", "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": True}},
    {"name": "stop_motors", "description": "Stop all motion now", "inputSchema": {"type": "object"},
     "annotations": {"destructiveHint": False}},
]


def serve_mcp(world, stdin=None, stdout=None):
    """The rover's tools as an MCP server, one JSON-RPC message a line (stdio), as a robot's own server would be."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    out_lock = threading.Lock()
    done = threading.Event()

    def loop():
        last = time.monotonic()
        while not done.wait(0.1):
            now = time.monotonic()
            world.step((now - last) * world.speed)
            last = now
            world.events.clear()

    threading.Thread(target=loop, daemon=True).start()

    def reply(message):
        with out_lock:
            stdout.write(json.dumps(message) + "\n")
            stdout.flush()

    def text(ident, words, error=False, image=None):
        content = [{"type": "text", "text": words}]
        if image:
            content.append({"type": "image", "data": base64.b64encode(image).decode(), "mimeType": "image/png"})
        reply({"jsonrpc": "2.0", "id": ident, "result": {"content": content, **({"isError": True} if error else {})}})

    def call(ident, name, arguments):
        try:
            if name in ("go_to", "dock"):
                place = "dock" if name == "dock" else _place_name(arguments.get("place", ""))
                if place not in PLACES:
                    return text(ident, f"no place named {place}", error=True)
                halts = world.drive(place)
                while True:
                    with world.lock:
                        rover = world.rover
                        if rover["stuck"]:
                            return text(ident, f"stuck in the {rover['place'].replace('_', ' ')}", error=True)
                        if rover["halts"] != halts:
                            return text(ident, "stopped")
                        if rover["target"] is None:
                            return text(ident, f"arrived: {place.replace('_', ' ')}" if rover["place"] == place else "stopped")
                    time.sleep(0.05)
            if name == "snap":
                photo, room, cat_here = world.rover_photo()
                return text(ident, f"the {room.replace('_', ' ')}" + (", the cat is there" if cat_here else ""), image=photo)
            if name == "say":
                world.say(arguments.get("words", ""))
                return text(ident, "said")
            if name == "battery":
                return text(ident, str(round(world.rover["battery"])))
            if name == "stop_motors":
                world.halt("stop_motors")
                return text(ident, "stopped")
            reply({"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": f"Unknown tool: {name}"}})
        except (RuntimeError, ValueError) as error:
            text(ident, str(error), error=True)

    print("chrysty sim: the rover's MCP server, on stdin and stdout", file=sys.stderr, flush=True)
    for line in stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
        if ident is None or method is None:
            continue  # a notification, or an answer to us
        if method == "initialize":
            reply({"jsonrpc": "2.0", "id": ident, "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "chrysty-sim-rover", "title": "Simulated rover", "version": "1"}}})
        elif method == "ping":
            reply({"jsonrpc": "2.0", "id": ident, "result": {}})
        elif method == "tools/list":
            reply({"jsonrpc": "2.0", "id": ident, "result": {"tools": MCP_TOOLS}})
        elif method == "tools/call":
            threading.Thread(target=call, args=(ident, params.get("name"), params.get("arguments") or {}), daemon=True).start()
        else:
            reply({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    done.set()
    return 0


# ── Command line ─────────────────────────────────────────────────────────────────────────────────────────────────

def _pairs(items, flag):
    out = {}
    for item in items:
        name, _, value = item.partition("=")
        name = name.strip().lower()
        if name not in DEVICES or not value:
            raise SystemExit(f"{flag} {item}: one of {', '.join(DEVICES)}, then = and the value")
        out[name] = value.strip()
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="chrysty sim", description="A home on this computer, to build and try agents.")
    parser.add_argument("--only", nargs="+", choices=DEVICES, help="some of the devices (default: all)")
    parser.add_argument("--code", action="append", default=[], metavar="NAME=CODE", help="a device's code from the app")
    parser.add_argument("--name", action="append", default=[], metavar="NAME=SHOWN", help="another name in chrysty")
    parser.add_argument("--local", action="store_true", help="a line on this computer for each: nothing reaches chrysty")
    parser.add_argument("--speed", type=float, default=1.0, help="how much faster than real time (default 1)")
    parser.add_argument("--clock", default="18:00", help="the home's time to start at (default 18:00)")
    parser.add_argument("--seed", type=int, help="the same story each time")
    parser.add_argument("--no-story", action="store_true", help="nothing happens unless you play it in the view")
    parser.add_argument("--port", type=int, default=8765, help="the view's port on 127.0.0.1 (0: no view)")
    parser.add_argument("--as", dest="as_", choices=("mcp",), help="mcp: the rover as an MCP server on stdin and stdout")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    world = World(speed=args.speed, seed=args.seed, clock=args.clock, story=not args.no_story)
    if args.as_ == "mcp":
        return serve_mcp(world)
    names = args.only or list(DEVICES)
    shown = {**SHOWN, **_pairs(args.name, "--name")}
    world.names.update(shown)
    codes = _pairs(args.code, "--code")
    if args.machine:
        def log(text):
            print(f"@{int(time.time() * 1000)} {text}", flush=True)
    else:
        def log(text):
            print(text, flush=True)
    consoles, keys = {}, home()
    if args.local:
        keys = tempfile.mkdtemp(prefix="chrysty-sim-")
        consoles = {name: _Console(name) for name in names}
    devices = {}
    for name in names:
        key_file = os.path.join(keys, f"sim-{name}.key")
        code = codes.get(name)
        if args.local:
            code = "SIM-LOC"
        elif not os.path.exists(key_file) and not code:
            code = os.environ.get("CHRYSTY_CODE") if len(names) == 1 else None
            if not code and sys.stdin.isatty():
                sys.stdout.write(f"{shown[name]}: the code from chrysty (Settings → Devices → Add a device): ")
                sys.stdout.flush()
                code = sys.stdin.readline().strip()
            if not code:
                return (f"chrysty sim: {shown[name]} has no key yet: give its code (--code {name}=K7Q-29F), or try it "
                        f"first with --local")
        line = consoles[name].line.url if args.local else None
        devices[name] = Device(code=code, name=shown[name], line=line, key_file=key_file, about=ABOUT[name],
                               log=lambda text, who=shown[name]: log(f"{who}: {text}"))
    sim = Sim(world, devices).start()
    for console in consoles.values():  # the line on this computer answers like chrysty's
        console.line.welcome = True
    view = None
    if args.port:
        try:
            view = serve_view(sim, args.port, consoles or None)
            log(f"chrysty sim: {', '.join(shown[name] for name in names)}. The view: http://127.0.0.1:{view.server_port}")
        except OSError as error:
            log(f"chrysty sim: no view ({error}); the devices run all the same")
    try:
        while not all(device.failure for device in devices.values()):
            time.sleep(0.5)
        return "chrysty sim: " + "; ".join(f"{shown[name]}: {device.failure}" for name, device in devices.items())
    except KeyboardInterrupt:
        return 0
    finally:
        sim.close()
        if view is not None:
            view.shutdown()
        for console in consoles.values():
            console.line.stop()
