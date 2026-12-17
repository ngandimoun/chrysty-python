"""Pollen Robotics' Microduck in chrysty (2026-12-15, the owner's Robots track): its agent walks it, turns it, makes it
do its moves and sounds, turns its head, sees through its camera, and tells people when it falls, is picked up, is
petted, hears a bang or runs low on battery, all through the robot's own robotd (JSON-RPC 2.0, one JSON a line;
Microduck's docs/design/robotd-design.md, Apache 2.0).

    python -m chrysty microduck --code K7Q-29F                     on the duck itself (robotd at /run/robotd.sock)
    python -m chrysty microduck --robotd tcp://duck.local:7070 --frames http://duck.local:8080/frame --code K7Q-29F

  You say                                  The duck
  "@Duck walk forward 50 cm"               walk: meters 0.5 (robot.move, 20 a second, until its odometry says 0.5 m)
  "@Duck turn around"                      turn: degrees 180
  "@Duck do a bow"                         do: polite-bow (one of the moves its robotd names)
  "@Duck say hello"                        sound: greet
  "@Duck look left"                        look: left (robot.look)
  "@Duck what do you see?"                 snap: a photo from its camera (mediad's GET /frame)
  "@Duck stand up"                         stand_up (robot.init: chrysty asks its owner first; someone should be looking)
  "tell me when it falls"                  a watch on its fell event (with the walking network that fell)

Never robot.relax: it drops the robot on the floor (Pollen keeps it off Bluetooth for that reason), so chrysty never
sends it. Stop in the app, chrysty quiet for 2 seconds while it moves, a move past its time, or this program closing:
robot.stop at once (it stays standing). robotd stops by itself too when robot.move stops coming (its deadman): chrysty
is never the part that keeps a robot safe.
"""

import argparse
import json
import math
import socket
import threading
import time
import urllib.error
import urllib.request

from .device import Device

API_VERSION = 78  # robotd's, for its hello (proto_lib.rs); an older robotd refuses the hello and works the same
TICK = 0.05  # robot.move 20 times a second while it walks or turns (robotd takes 50 at most)
ODOM_QUIET = 1.0  # seconds: a measured move whose odometry stays quiet this long stops (never walks on blind)
NOT_MOVING = 1.5  # seconds: a move robotd applies nothing of, with a reason, stops and says the reason
STATE_HZ = 5  # robot.state, decimated by robotd for this bridge
HEALTH_EVERY = 30.0  # seconds between two robot.health (its battery)
MOST_METERS = 3.0
MOST_DEGREES = 720.0
BATTERY_LOW = 30.0  # Microduck's own Battery::LOW_PCT
QUIET_AFTER_SOUND = 3.0  # seconds: what it hears right after its own sound or move is its own
PETTED_EVERY = 60.0
NOISE_EVERY = 10.0
LOOKS = {  # a point in the trunk's frame, meters: x ahead, y left, z up (the floor is about 0.12 m below)
    "ahead": (0.5, 0.0, 0.0),
    "left": (0.3, 0.3, 0.0),
    "right": (0.3, -0.3, 0.0),
    "up": (0.3, 0.0, 0.3),
    "down": (0.3, 0.0, -0.1),
}
SOUNDS = ("greet", "chirp", "coo", "inquire", "peck", "bwep", "alarm")  # its voice bank (wheee is a held ride: not here)
COLORS = ("white", "red", "green", "blue", "yellow", "cyan", "magenta")
NEVER = frozenset({"robot.relax", "robot.shutdown", "robot.setMode", "robot.loadPolicy", "robot.reloadPolicies",
                   "robot.removeSkill", "robot.setSkill", "robot.rebootMotors"})


class RobotdError(Exception):
    """robotd refused, answered with an error, or can't be reached."""


def _number(value, name):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}: a number") from None
    if not math.isfinite(number):
        raise ValueError(f"{name}: a number")
    return number


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _wrapped(angle):
    """An angle brought into -pi..pi (a heading that crossed pi turned a little, not a whole turn)."""
    return (angle + math.pi) % (2 * math.pi) - math.pi


def _close_quietly(sock):
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


class Robotd:
    """One connection to robotd: requests (answered), notifications (never answered) and, once subscribed, its
    robot.state stream. `address`: unix:/run/robotd.sock (or a path), or tcp://host:port."""

    def __init__(self, address, on_state=None, timeout=3.0):
        self.address = address
        self.on_state = on_state
        self.timeout = timeout
        self._sock = None
        self._send_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending = {}
        self._next = 0
        self.closed = threading.Event()
        self.closed.set()

    def connect(self):
        address = self.address
        if address.startswith("tcp://"):
            host, _, port = address[6:].rpartition(":")
            sock = socket.create_connection((host.strip("[]"), int(port)), timeout=self.timeout)
        else:
            path = address[5:] if address.startswith("unix:") else address
            if not hasattr(socket, "AF_UNIX"):
                raise RobotdError("this computer can't open robotd's socket: give --robotd tcp://<duck>:<port>")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(self.timeout)
                sock.connect(path)
            except OSError:
                _close_quietly(sock)
                raise
        sock.settimeout(None)
        with self._lock:
            old, self._sock = self._sock, sock
            self.closed.clear()
        _close_quietly(old)
        threading.Thread(target=self._read, args=(sock,), name="chrysty-robotd", daemon=True).start()
        try:  # its name in robot.state's move.source; an older robotd refuses it and works the same
            self.request("hello", {"api_version": API_VERSION, "client": "chrysty"}, timeout=1.0)
        except RobotdError:
            pass
        return self

    def request(self, method, params=None, timeout=None):
        if method in NEVER:
            raise RobotdError(f"{method} is never sent by chrysty")
        box = {"done": threading.Event()}
        with self._lock:
            self._next += 1
            ident = self._next
            self._pending[ident] = box
        try:
            self._send({"jsonrpc": "2.0", "id": ident, "method": method, **({"params": params} if params is not None else {})})
            if not box["done"].wait(self.timeout if timeout is None else timeout):
                raise RobotdError(f"{method}: robotd didn't answer")
        finally:
            with self._lock:
                self._pending.pop(ident, None)
        if "error" in box:
            error = box["error"] if isinstance(box["error"], dict) else {}
            raise RobotdError(f"{method}: {str(error.get('message') or 'refused')[:200]}")
        return box.get("result")

    def notify(self, method, params):
        if method in NEVER:
            raise RobotdError(f"{method} is never sent by chrysty")
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def close(self):
        with self._lock:
            sock, self._sock = self._sock, None
            self.closed.set()
        _close_quietly(sock)

    def _send(self, message):
        sock = self._sock
        if sock is None:
            raise RobotdError("robotd isn't connected")
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        try:
            with self._send_lock:
                sock.sendall(data)
        except OSError as error:
            self._lost(sock)
            raise RobotdError(f"robotd's connection dropped: {error}") from None

    def _lost(self, sock):
        """This connection ended: only it (a newer one made since stays)."""
        with self._lock:
            current = self._sock is sock
            if current:
                self._sock = None
                self.closed.set()
            waiting = list(self._pending.values()) if current else []
        _close_quietly(sock)
        for box in waiting:
            box.setdefault("error", {"message": "robotd's connection dropped"})
            box["done"].set()

    def _read(self, sock):
        buffer = b""
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if line.strip():
                        self._arrived(line)
                if len(buffer) > 4_000_000:  # one line that never ends is not robotd
                    break
        except OSError:
            pass
        finally:
            self._lost(sock)

    def _arrived(self, line):
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        if "id" in message and ("result" in message or "error" in message):
            with self._lock:
                box = self._pending.get(message["id"])
            if box is not None:
                if "error" in message:
                    box["error"] = message["error"]
                else:
                    box["result"] = message.get("result")
                box["done"].set()
        elif message.get("method") == "robot.state" and self.on_state:
            params = message.get("params")
            if isinstance(params, dict):
                try:
                    self.on_state(params)
                except Exception:  # the bridge's own error never stops robotd's stream
                    pass


class Duck:
    """The duck's robotd as one device's commands, readings, events and photos. `control` sends the intents (a
    Robotd); `frames` is mediad's picture address (GET, a PNG)."""

    def __init__(self, device, control, frames=None, say=print, speed=0.15, max_speed=0.3, turn_speed=0.6):
        if not 0 < max_speed <= 0.5 or not 0 < speed or not 0 < turn_speed <= 2:
            raise ValueError("speeds: up to 0.5 m/s, turns up to 2 rad/s")
        self.device, self.control, self.frames, self.say = device, control, frames, say
        self.speed, self.max_speed, self.turn_speed = min(speed, max_speed), max_speed, turn_speed
        self.skills = []
        self.walk_policy = None
        self._fallen = False
        self._picked = False
        self._petting = False
        self._fell_at = 0.0
        self._odom = None  # (when, x, y, yaw)
        self._move_state = None  # (when, applied, limited_by)
        self._heard = None  # robotd's noises counter
        self._own_sound_at = -1e9
        self._petted_at = -1e9
        self._noise_at = -1e9
        self._battery = None
        self._posture = None
        device.on_stop(self.halt)

    # ── What robotd says it is ──────────────────────────────────────────────────────────────────────────────────

    def subscribed(self, result):
        """robot.subscribe's answer: the walking network's file and the moves robot.do answers to."""
        result = result if isinstance(result, dict) else {}
        self.walk_policy = str(result.get("walk") or "")[:120] or None
        skills = [str(skill)[:40] for skill in result.get("skills") or [] if isinstance(skill, str) and skill.strip()]
        if result.get("sitstand"):
            skills.append("sit_toggle")
        if result.get("ground_pick"):
            skills.append("ground_pick")
        self.skills = list(dict.fromkeys(skills))
        if result.get("unavailable"):
            self.say(f"microduck: nothing drives the legs: {str(result['unavailable'])[:200]}")

    def offer(self):
        """Its commands, readings and events (before the device starts: its hello lists them)."""
        command = self.device.command
        top = self.max_speed
        command("walk", about=f"Walk straight: meters forward (negative: back), up to {MOST_METERS:g}, at speed m/s (up to {top:g})",
                moves=True, limit=int(MOST_METERS / 0.05 * 2) + 5, args=["meters", "speed"])(self.walk)
        command("turn", about="Turn on the spot: degrees, positive to the right, negative to the left",
                moves=True, limit=int(math.radians(MOST_DEGREES) / self.turn_speed * 2) + 5, args=["degrees"])(self.turn)
        command("stop", about="Stop moving (it stays standing)", risky=False, moves=False)(self.stop)
        if self.skills:
            about = f"Do one of its moves: {', '.join(self.skills)}"
            command("do", about=about if len(about) <= 300 else about[:297] + "...", moves=True, limit=30, args=["move"])(self.do)
        command("sound", about=f"Make a sound: {', '.join(SOUNDS)}", risky=False, moves=False, args=["kind"])(self.sound)
        command("look", about=f"Turn its head: {', '.join(LOOKS)}", risky=False, moves=True, limit=5, args=["where"])(self.look)
        command("light", about=f"Its face light: a color ({', '.join(COLORS)}) or off", risky=False, moves=False, args=["color"])(self.light)
        command("stand_up", about="Power its joints and stand up (every joint moves at once)",
                risky=True, moves=True, limit=15)(self.stand_up)
        command("rest", about="Sit down and rest: it eases into its rest pose, then lets its joints go",
                risky=True, moves=True, limit=30)(self.rest)
        if self.frames:
            command("snap", about="Take a photo with its camera now", risky=False, moves=False, limit=10)(self.snap)
        self.device.declare_reading("battery", unit="%", about="Its battery")
        self.device.declare_reading("posture", about="standing, walking, fallen, picked up, or the move it is doing")
        self.device.declare_event("fell", about="It fell over (with the walking network it had)")
        self.device.declare_event("picked_up", about="Someone picked it up")
        self.device.declare_event("petted", about="Someone is petting its head")
        self.device.declare_event("noise", about="It heard a sharp sound: a clap, a bang, something dropped")
        self.device.declare_event("battery_low", about=f"Its battery went below {BATTERY_LOW:g} %")

    # ── Its commands ────────────────────────────────────────────────────────────────────────────────────────────

    def walk(self, meters, speed=None):
        meters = _number(meters, "meters")
        if meters == 0 or abs(meters) > MOST_METERS:
            raise ValueError(f"meters: -{MOST_METERS:g} to {MOST_METERS:g}, not 0")
        speed = self.speed if speed in (None, "") else abs(_number(speed, "speed"))
        speed = max(0.05, min(speed, self.max_speed))
        return self._move(abs(meters), "meters", vx=math.copysign(speed, meters))

    def turn(self, degrees):
        degrees = _number(degrees, "degrees")
        if degrees == 0 or abs(degrees) > MOST_DEGREES:
            raise ValueError(f"degrees: -{MOST_DEGREES:g} to {MOST_DEGREES:g}, not 0")
        # Positive is to the right; robotd's yaw rate is positive to the left.
        return self._move(math.radians(abs(degrees)), "radians", vyaw=-math.copysign(self.turn_speed, degrees))

    def stop(self):
        return self._answered(self.control.request("robot.stop"), "stopped")

    def do(self, move):
        move = str(move or "").strip()
        if move not in self.skills:
            raise ValueError(f"no move named {move!r}: it knows {', '.join(self.skills) or 'none'}")
        if self._fallen:
            raise RuntimeError("it has fallen over: stand_up first")
        self._own_sound_at = time.monotonic()
        return self._answered(self.control.request("robot.do", {"skill": move}), f"doing {move}")

    def sound(self, kind):
        kind = str(kind or "").strip().lower()
        if kind not in SOUNDS:
            raise ValueError(f"kind: one of {', '.join(SOUNDS)}")
        self._own_sound_at = time.monotonic()
        return self._answered(self.control.request("robot.sound", {"tag": kind}), kind)

    def look(self, where):
        where = str(where or "").strip().lower()
        if where not in LOOKS:
            raise ValueError(f"where: one of {', '.join(LOOKS)}")
        x, y, z = LOOKS[where]
        result = self.control.request("robot.look", {"x": x, "y": y, "z": z, "neck_pitch": 0.0})
        return f"looking {where}" + (" (as far as it turns)" if isinstance(result, dict) and result.get("clamped") else "")

    def light(self, color):
        color = str(color or "").strip().lower()
        if color == "off":
            return self._answered(self.control.request("robot.flashlight", {"on": False, "toggle": False, "color": "white"}), "off")
        if color not in COLORS:
            raise ValueError(f"color: one of {', '.join(COLORS)}, or off")
        return self._answered(self.control.request("robot.flashlight", {"on": True, "toggle": False, "color": color}), color)

    def stand_up(self):
        return self._answered(self.control.request("robot.init", timeout=10), "standing up")

    def rest(self):
        return self._answered(self.control.request("robot.rest", timeout=25), "resting")

    def snap(self):
        try:
            with urllib.request.urlopen(self.frames, timeout=5) as answer:
                data = answer.read(8_000_000)
        except (urllib.error.URLError, OSError) as error:
            raise RuntimeError(f"no picture from its camera: {getattr(error, 'reason', error)}") from None
        if not self.device.photo(data, force=True):
            raise RuntimeError("its camera's picture can't be sent: not a PNG or a JPEG, or too big without Pillow")
        return "sent"

    def halt(self, why=None):
        """robot.stop at once (a Stop, the line quiet while it moves, a move past its time): it keeps standing."""
        try:
            self.control.request("robot.stop", timeout=1.0)
        except RobotdError:
            try:  # robotd didn't answer: zero velocity anyway (its deadman stops it soon after too)
                self.control.notify("robot.move", {"vx": 0.0, "vy": 0.0, "vyaw": 0.0})
            except RobotdError:
                pass

    # ── What robotd tells ───────────────────────────────────────────────────────────────────────────────────────

    def on_state(self, state):
        """One robot.state: its odometry and its move as robotd applied it (for moves), its fall, being picked up,
        petted or hearing a bang as events, its posture as a reading."""
        now = time.monotonic()
        odom = state.get("odom") if isinstance(state.get("odom"), dict) else {}
        position, yaw = odom.get("position"), odom.get("yaw")
        if isinstance(position, list) and len(position) >= 2 and all(_finite(v) for v in position[:2]) and _finite(yaw):
            self._odom = (now, float(position[0]), float(position[1]), float(yaw))
        moving = state.get("move") if isinstance(state.get("move"), dict) else {}
        applied = moving.get("applied") if isinstance(moving.get("applied"), list) else []
        limited = [str(why)[:40] for why in moving.get("limited_by") or [] if isinstance(why, str)][:4]
        self._move_state = (now, [float(v) for v in applied if _finite(v)], limited)

        safety = state.get("safety") if isinstance(state.get("safety"), dict) else {}
        fallen, picked = bool(safety.get("fallen")), bool(safety.get("picked_up"))
        policy = str(state.get("policy") or "")[:40]
        if fallen and not self._fallen:
            self._fell_at = now
            requested = moving.get("requested") if isinstance(moving.get("requested"), list) else []
            walking = any(_finite(v) and abs(v) > 0.01 for v in requested)
            self.device.event("fell", walk=self.walk_policy or "", policy=policy, walking=walking)
        if picked and not self._picked:
            self.device.event("picked_up")
        self._fallen, self._picked = fallen, picked

        hearing = state.get("hearing") if isinstance(state.get("hearing"), dict) else {}
        petting = hearing.get("petting") is True
        if petting and not self._petting and now - self._petted_at >= PETTED_EVERY:
            self._petted_at = now
            self.device.event("petted")
        self._petting = petting
        noises = hearing.get("noises")
        if isinstance(noises, int) and not isinstance(noises, bool) and noises >= 0:
            before, self._heard = self._heard, noises
            # A counter that went down: robotd started again (they start at zero). What it hears just after its own
            # sound or move is its own.
            if before is not None and noises > before and now - self._own_sound_at >= QUIET_AFTER_SOUND \
                    and now - self._noise_at >= NOISE_EVERY:
                self._noise_at = now
                self.device.event("noise")

        posture = ("fallen" if fallen else "picked up" if picked else
                   {"walk": "walking", "stand": "standing", "held": "standing"}.get(policy, policy or "standing"))
        if posture != self._posture:
            self._posture = posture
            self.device.reading("posture", posture)

    def on_health(self, health):
        """robot.health's battery (absent: not known yet, never an empty battery)."""
        battery = health.get("battery") if isinstance(health, dict) and isinstance(health.get("battery"), dict) else {}
        percent = battery.get("percent")
        if not _finite(percent):
            return
        percent = max(0, min(100, round(percent)))
        if self._battery is not None and self._battery >= BATTERY_LOW > percent:
            self.device.event("battery_low", percent=percent)
        if percent != self._battery:
            self._battery = percent
            self.device.reading("battery", percent)

    # ── Moving ──────────────────────────────────────────────────────────────────────────────────────────────────

    def _fresh_odom(self):
        odom = self._odom
        return odom if odom and time.monotonic() - odom[0] <= ODOM_QUIET else None

    def _move(self, goal, measure, vx=0.0, vyaw=0.0):
        """Walks or turns until its odometry says `goal` (meters or radians), or for the time it takes at that speed
        when robotd sends none; robot.stop after, always."""
        if self._fallen:
            raise RuntimeError("it has fallen over: stand_up first")
        rate = abs(vx) if measure == "meters" else abs(vyaw)
        planned = goal / rate
        direction = 1.0 if vyaw >= 0 else -1.0
        start = self._fresh_odom()
        started = time.monotonic()
        done, last_yaw, fell = 0.0, (start[3] if start else 0.0), False
        try:
            while not self.device.stopping.is_set():
                now = time.monotonic()
                if self._fell_at >= started:
                    fell = True
                    break
                self._still_moving(started, now)
                if start:
                    odom = self._fresh_odom()
                    if odom is None:
                        raise RuntimeError(f"stopped after {self._amount(done, measure)}: its odometry went quiet")
                    if measure == "meters":
                        done = math.hypot(odom[1] - start[1], odom[2] - start[2])
                    else:
                        done += _wrapped(odom[3] - last_yaw) * direction
                        last_yaw = odom[3]
                    if done >= goal - (0.01 if measure == "meters" else math.radians(2)):
                        break
                    if now - started > planned * 2 + 2:
                        raise RuntimeError(f"stopped after {self._amount(done, measure)} of {self._amount(goal, measure)}: "
                                           "something in the way?")
                elif now - started >= planned:
                    break
                self.control.notify("robot.move", {"vx": vx, "vy": 0.0, "vyaw": vyaw})
                self.device.stopping.wait(TICK)
        finally:
            self.halt()
        if fell:
            raise RuntimeError("it fell over")
        if self.device.stopping.is_set():
            return None
        if not start:
            return f"{'walked' if measure == 'meters' else 'turned'} {time.monotonic() - started:.1f} s (no odometry)"
        return f"{'walked' if measure == 'meters' else 'turned'} {self._amount(done, measure)}"

    def _still_moving(self, started, now):
        """robotd applies nothing of the move, and says why (not standing, a limit…): stop and say it."""
        state = self._move_state
        if now - started < NOT_MOVING or not state or state[0] < started + 0.5:
            return
        _, applied, limited = state
        if limited and not any(abs(v) > 1e-3 for v in applied):
            raise RuntimeError(f"it isn't moving: {', '.join(limited)}")

    @staticmethod
    def _amount(value, measure):
        return f"{value:.2f} m" if measure == "meters" else f"{math.degrees(value):.0f}°"

    @staticmethod
    def _answered(result, done):
        if isinstance(result, dict) and result.get("accepted") is False:
            raise RuntimeError(f"refused: {str(result.get('reason') or 'no reason given')[:200]}")
        return done


def _state_loop(address, duck, closed, say, on_subscribed):
    """robot.state for as long as the bridge runs: subscribed again when robotd comes back (an update restarts it)."""
    told = False
    while not closed.is_set():
        link = Robotd(address, on_state=duck.on_state)
        try:
            link.connect()
            on_subscribed(link.request("robot.subscribe", {"hz": STATE_HZ}))
            told = False
            while not closed.is_set() and not link.closed.is_set():
                closed.wait(0.5)
        except (RobotdError, OSError, ValueError) as error:
            if not told:  # once until it answers again, not every 2 seconds
                say(f"microduck: robotd at {address}: {error}; trying again every 2 s")
                told = True
        finally:
            link.close()
        closed.wait(2.0)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty microduck", description="Pollen Robotics' Microduck in chrysty.")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Duck")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--robotd", default="unix:/run/robotd.sock", help="robotd's socket, or tcp://<duck>:<port>")
    parser.add_argument("--frames", default="http://127.0.0.1:8080/frame", help="mediad's picture address")
    parser.add_argument("--no-camera", action="store_true", help="no snap command")
    parser.add_argument("--speed", type=float, default=0.15, help="walking speed, m/s")
    parser.add_argument("--max-speed", type=float, default=0.3, help="the fastest it may be asked to walk, m/s")
    parser.add_argument("--turn-speed", type=float, default=0.6, help="turning speed, rad/s")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)

    if args.machine:
        def log(text):
            print(f"@{int(time.time() * 1000)} {text}", flush=True)
    else:
        log = None
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, log=log,
                    about="Pollen Robotics' Microduck: walks, turns, does its moves and sounds, looks around")
    say = device._log
    control = Robotd(args.robotd)
    duck = Duck(device, control, frames=None if args.no_camera else args.frames, say=say,
                speed=args.speed, max_speed=args.max_speed, turn_speed=args.turn_speed)
    closed = threading.Event()
    ready = threading.Event()

    def subscribed(result):
        duck.subscribed(result)  # again after each restart of robotd: a new walking network, new moves
        ready.set()

    threading.Thread(target=_state_loop, args=(args.robotd, duck, closed, say, subscribed), daemon=True).start()
    try:
        while not ready.wait(30):  # its moves go in the hello: robotd answers first
            say(f"microduck: still waiting for robotd at {args.robotd}")
        duck.offer()
        say(f"microduck: walking network {duck.walk_policy or '(none)'}; moves: {', '.join(duck.skills) or '(none)'}")
        device.start()
        health_at = 0.0
        while not device._closed.is_set():
            if control.closed.is_set():  # robotd went away (an update restarts it): connect again
                try:
                    control.connect()
                except (RobotdError, OSError, ValueError):
                    pass
            if not control.closed.is_set() and time.monotonic() - health_at >= HEALTH_EVERY:
                health_at = time.monotonic()
                try:
                    duck.on_health(control.request("robot.health"))
                except RobotdError:
                    pass
            device._closed.wait(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        device.close(wait=3.0)
        duck.halt()
        closed.set()
        control.close()
    return 0
