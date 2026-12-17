"""A ROS 2 robot in chrysty (2026-12-15, the device link's step 4): its agent drives it, sends it to places on its
map, reads its battery and sensors, sees through its camera, and tells people when something happens, all through
the robot's own ROS 2 topics and actions.

    python -m chrysty ros --name Rover --code K7Q-29F
    python -m chrysty ros --name Rover --nav2 --place kitchen 2.5 1.0 --place door 0 0 180 \\
        --camera /camera/image_raw/compressed --event bumped /bumper --reading temperature /temperature

Run it where ROS 2 is set up (after sourcing ROS 2's setup file, or inside its pixi or conda environment), with the
robot already running: it needs rclpy and the robot's messages (geometry_msgs, nav_msgs, sensor_msgs, std_msgs, and
nav2_msgs for --nav2).

  You say                                  The robot
  "@Rover go forward a meter"              go: meters 1, on /cmd_vel until /odom says 1 m (or 1 m at its speed)
  "@Rover turn around"                     turn: degrees 180
  "@Rover go to the kitchen"               go_to: place kitchen, through Nav2's navigate_to_pose
  "@Rover where are you?"                  its place reading: "kitchen" (the nearest place, within a meter)
  "@Rover what do you see?"                snap: a photo now, which chrysty's AI reads
  "tell me when it bumps into something"   a watch on its bumped event (--event bumped /bumper)

Stop in the app, chrysty quiet for 2 seconds while it moves, a move running past its time, or this program closing:
it sends a zero /cmd_vel at once and cancels Nav2's goal. The robot's own driver should still stop by itself when
/cmd_vel goes quiet (most do: a cmd_vel timeout): chrysty is never the part that keeps a robot safe.
"""

import argparse
import math
import sys
import threading
import time

from .device import Device

TICK = 0.1  # seconds between two /cmd_vel messages while a move runs (10 a second)
ODOM_QUIET = 1.0  # seconds: a measured move whose odometry stays quiet this long stops (never drives on blind)
NEAR = 1.0  # meters: at a place when this close to it
READING_EVERY = 1.0  # seconds: one value a second at most for each reading, the newest kept
EVENT_EVERY = 1.0  # seconds: one event a second at most for each event
MOST_METERS = 10.0
MOST_DEGREES = 720.0

TWIST = "geometry_msgs/msg/Twist"
TWIST_STAMPED = "geometry_msgs/msg/TwistStamped"
ODOMETRY = "nav_msgs/msg/Odometry"
BATTERY = "sensor_msgs/msg/BatteryState"
COMPRESSED = "sensor_msgs/msg/CompressedImage"
IMAGE = "sensor_msgs/msg/Image"
POSES = ("geometry_msgs/msg/PoseWithCovarianceStamped", "geometry_msgs/msg/PoseStamped", ODOMETRY)
NAVIGATE = "nav2_msgs/action/NavigateToPose"
DOCK = "opennav_docking_msgs/action/DockRobot"  # Nav2's docking server (Jazzy and later)
DETECTIONS = ("vision_msgs/msg/Detection2DArray", "vision_msgs/msg/Detection3DArray")
SEEN_EVERY = 30.0  # seconds between two seen_<label> events of the same label

_WHOLE = ("Int8", "Int16", "Int32", "Int64", "UInt8", "UInt16", "UInt32", "UInt64")
# A message type a reading can come from: (its field, the unit when none is given, the digits kept, a factor).
READINGS = {
    "std_msgs/msg/Bool": ("data", "", None, 1),
    "std_msgs/msg/String": ("data", "", None, 1),
    "std_msgs/msg/Float32": ("data", "", 2, 1),
    "std_msgs/msg/Float64": ("data", "", 2, 1),
    **{f"std_msgs/msg/{kind}": ("data", "", 0, 1) for kind in _WHOLE},
    "sensor_msgs/msg/Temperature": ("temperature", "°C", 1, 1),
    "sensor_msgs/msg/RelativeHumidity": ("relative_humidity", "%", 0, 100),
    "sensor_msgs/msg/Illuminance": ("illuminance", "lx", 0, 1),
    "sensor_msgs/msg/FluidPressure": ("fluid_pressure", "hPa", 1, 0.01),
    "sensor_msgs/msg/Range": ("range", "m", 2, 1),
}
# A message type an event can come from. Bool: when it turns true; the others: each message.
EVENTS = ("std_msgs/msg/Bool", "std_msgs/msg/Empty", "std_msgs/msg/String", *(f"std_msgs/msg/{kind}" for kind in _WHOLE))
# Raw pictures Pillow can read: ROS's encoding → (Pillow's mode, its raw mode).
RAW_PICTURES = {"rgb8": ("RGB", "RGB"), "bgr8": ("RGB", "BGR"), "mono8": ("L", "L"), "rgba8": ("RGBA", "RGBA"),
                "bgra8": ("RGBA", "BGRA")}


def yaw_of(orientation):
    """The heading (radians, counterclockwise) of a quaternion."""
    q = orientation
    return math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))


def turned_by(angle):
    """An angle brought into -π…π."""
    return (angle + math.pi) % (2 * math.pi) - math.pi


def position_of(message):
    """Where a pose message says the robot is: Odometry and PoseWithCovarianceStamped keep it in pose.pose,
    PoseStamped in pose."""
    pose = message.pose
    return getattr(pose, "pose", pose).position


def place_key(name):
    """A place's name as people and agents write it: the case and the spaces, _ or - between words don't matter."""
    return " ".join(str(name).replace("_", " ").replace("-", " ").split()).casefold()


def reading_value(message, kind):
    """The value a reading message carries, as the line keeps it: None when there is none (NaN, out of range)."""
    field, _, digits, factor = READINGS[kind]
    value = getattr(message, field)
    if isinstance(value, (bool, str)):
        return value[:120] if isinstance(value, str) else value
    value = float(value) * factor
    if not math.isfinite(value):
        return None
    return int(round(value)) if digits == 0 else round(value, digits)


def number(value, name):
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}: a number") from None
    if not math.isfinite(out):
        raise ValueError(f"{name}: a number")
    return out


class Bridge:
    """The robot's topics and actions as one device's commands, readings, events and photos. `link` is the ROS side
    (RosLink, or a pretend one in tests/test_ros.py): types(), subscribe(topic, kind, callback, reliable),
    twist(linear, angular), nav_goal(action, x, y, yaw), close()."""

    def __init__(self, device, link, say=print, speed=0.2, max_speed=0.3, turn_speed=0.6, risky=None):
        if not 0 < max_speed <= 2 or not 0 < speed or not 0 < turn_speed <= 3:
            raise ValueError("speeds: 0 to 2 m/s, turns 0 to 3 rad/s")
        self.device, self.link, self.say = device, link, say
        self.speed, self.max_speed, self.turn_speed = min(speed, max_speed), max_speed, turn_speed
        self.risky = risky
        self._odom = None  # (when, x, y, yaw), from the odometry topic
        self._places = {}  # key -> (name, x, y, yaw)
        self._place = None
        self._action = None
        self._goal = None
        self._goal_lock = threading.Lock()
        self._camera = None
        self._frame_at = -1e9
        self._every = 2.0
        self._snap_wanted = threading.Event()
        self._snapped = threading.Event()
        self._told = set()
        self._lock = threading.Lock()
        self._dock = None  # (action, dock id) for Nav2's docking
        self._labels = {}  # a detector's class id → (label, event name)
        self._seen_at = {}
        self._pending = {}
        self._sent_at = {}
        device.on_stop(self.halt)

    # ── What it offers ───────────────────────────────────────────────────────────────────────────────────────────────
    def moves(self):
        """go and turn, on the cmd_vel topic."""
        top = self.max_speed
        self.device.command("go", about=f"Drive straight: meters forward (negative: back), at speed m/s (up to {top:g})",
                            risky=self.risky, moves=True, limit=int(MOST_METERS / 0.05) + 10,
                            args=["meters", "speed"])(self.go)
        self.device.command("turn", about="Turn on the spot: degrees, positive to the right, negative to the left",
                            risky=self.risky, moves=True, limit=int(math.radians(MOST_DEGREES) / self.turn_speed * 1.5) + 10,
                            args=["degrees"])(self.turn)

    def odometry(self, topic):
        """Measured moves (and the place reading without Nav2) from a nav_msgs/Odometry topic."""
        self.link.subscribe(topic, ODOMETRY, self._on_odom)

    def battery(self, topic):
        self.device.declare_reading("battery", "%", "Its battery")
        self.device.declare_reading("battery_voltage", "V", "Its battery's voltage, when it doesn't say the %")
        self.device.declare_reading("charging", "", "It is charging")
        self.link.subscribe(topic, BATTERY, self._on_battery)

    def camera(self, topic, kind, every=2.0):
        """Photos from a camera topic: one taken each `every` seconds at most, sent when the picture changed."""
        if kind not in (COMPRESSED, IMAGE):
            raise ValueError(f"{topic} is {kind}: a camera is a sensor_msgs/CompressedImage or Image topic")
        self._camera, self._every = topic, max(0.5, float(every))
        self.device.command("snap", about="Take a photo now with its camera", risky=False, moves=False, limit=10,
                            args=[])(self.snap)
        self.link.subscribe(topic, kind, lambda message: self._on_frame(message, kind))

    def reading(self, name, topic, kind, unit=None):
        if kind not in READINGS:
            raise ValueError(f"{topic} is {kind}: a reading comes from {', '.join(sorted(READINGS))}")
        self.device.declare_reading(name, READINGS[kind][1] if unit is None else unit, f"From {topic}")
        self.link.subscribe(topic, kind, lambda message: self._set(name, reading_value(message, kind)))

    def event(self, name, topic, kind):
        if kind not in EVENTS:
            raise ValueError(f"{topic} is {kind}: an event comes from {', '.join(EVENTS)}")
        self.device.declare_event(name, f"From {topic}" + (" (when it turns true)" if kind.endswith("/Bool") else ""))
        state = {"at": -1e9, "on": False}

        def on_message(message):
            details = {}
            if kind.endswith("/Bool"):
                was, state["on"] = state["on"], bool(message.data)
                if was or not state["on"]:
                    return
            elif kind.endswith("/String"):
                details = {"text": str(message.data)[:200]}
            elif not kind.endswith("/Empty"):
                details = {"value": int(message.data)}
            now = time.monotonic()
            if now - state["at"] < EVENT_EVERY:
                return
            state["at"] = now
            self.device.event(name, **details)

        self.link.subscribe(topic, kind, on_message, reliable=True)

    def places(self, places, action=None, pose=None, pose_kind=None):
        """Places on the map, [(name, x, y, yaw degrees)]: the place reading (from `pose`) and, with Nav2's
        navigate_to_pose `action`, go_to."""
        for name, x, y, yaw in places:
            key = place_key(name)
            if not key or key in self._places:
                raise ValueError(f"place {name!r}: each place once, with a name")
            self._places[key] = (str(name).strip(), float(x), float(y), math.radians(float(yaw)))
        if not self._places:
            return
        if pose:
            if pose_kind not in POSES:
                raise ValueError(f"{pose} is {pose_kind}: where it is comes from {', '.join(POSES)}")
            self.device.declare_reading("place", "", "Where it is: the saved place within a meter, nothing between them")
            self.link.subscribe(pose, pose_kind, self._on_pose)
        if action:
            self._action = action
            names = ", ".join(name for name, *_ in self._places.values())
            self.device.command("go_to", about=f"Go to a saved place on its map: {names}"[:300], risky=self.risky,
                                moves=True, limit=600, args=["place"])(self.go_to)

    def docking(self, action, dock_id):
        """dock, through Nav2's docking server (opennav_docking's DockRobot action) to the dock named `dock_id`."""
        if not dock_id:
            raise ValueError("--dock: say which dock too, --dock-id NAME (its id in the docking server's docks)")
        self._dock = (action, str(dock_id))
        self.device.command("dock", about="Go back to its dock and dock (Nav2's docking)", risky=self.risky,
                            moves=True, limit=600, args=[])(self.dock)

    def detections(self, topic, kind, labels, min_score=0.5, every=SEEN_EVERY):
        """The robot's own detector (vision_msgs Detection2DArray or 3D): seen_<label> events for the labels named,
        a photo right after each when it has a camera. `labels`: "cat", or "15=cat" when the detector says numbers."""
        if kind not in DETECTIONS:
            raise ValueError(f"{topic} is {kind}: detections come from {', '.join(DETECTIONS)}")
        if not labels:
            raise ValueError("--detections TOPIC LABEL [LABEL…]: name what to tell (cat, person, 15=cat)")
        taken = set()
        for item in labels:
            class_id, _, label = str(item).partition("=")
            label = (label or class_id).strip().lower()
            name = "seen_" + "".join(ch if ch.isalnum() else "_" for ch in label).strip("_")[:35]
            if name in taken or name == "seen_":
                raise ValueError(f"--detections: {item!r} twice, or no label")
            taken.add(name)
            self._labels[class_id.strip().lower()] = (label, name)
            self.device.declare_event(name, about=f"Its own detector saw: {label}")
        self._min_score, self._seen_every = float(min_score), float(every)
        self.link.subscribe(topic, kind, self._on_detections)

    def _on_detections(self, message):
        best = {}
        for detection in getattr(message, "detections", []) or []:
            for result in getattr(detection, "results", []) or []:
                hypothesis = getattr(result, "hypothesis", result)
                class_id = str(getattr(hypothesis, "class_id", "")).strip().lower()
                score = float(getattr(hypothesis, "score", 0.0) or 0.0)
                if class_id in self._labels and score >= self._min_score:
                    count, top = best.get(class_id, (0, 0.0))
                    best[class_id] = (count + 1, max(top, score))
        now = time.monotonic()
        for class_id, (count, score) in best.items():
            label, name = self._labels[class_id]
            if now - self._seen_at.get(name, -1e9) < self._seen_every:
                continue
            self._seen_at[name] = now
            self.device.event(name, score=round(score, 2), count=count)
            if self._camera:
                self._snap_wanted.set()  # the next picture goes right after: the alert shows it

    # ── Commands ─────────────────────────────────────────────────────────────────────────────────────────────────────
    def go(self, meters, speed=None):
        meters = number(meters, "meters")
        if meters == 0 or abs(meters) > MOST_METERS:
            raise ValueError(f"meters: -{MOST_METERS:g} to {MOST_METERS:g}, not 0")
        speed = self.speed if speed in (None, "") else abs(number(speed, "speed"))
        speed = max(0.05, min(speed, self.max_speed))
        forward = 1.0 if meters > 0 else -1.0
        planned = abs(meters) / speed
        start = self._odom  # the last odometry heard; None: the robot never sent any, the move goes by time
        started = time.monotonic()
        gone = 0.0
        try:
            while not self.device.stopping.is_set():
                if start:
                    now = self._measure(start, started)
                    gone = math.hypot(now[1] - start[1], now[2] - start[2])
                    if gone >= abs(meters) - 0.01:
                        break
                    if time.monotonic() - started > planned * 2 + 2:
                        # Odometry counts what the wheels turned, and they slip: on a curb, the map position (AMCL, which
                        # follows them) said 1.41 m when the robot had gone 0.30 m (simulation tests 2026-12-17). So it
                        # is said as the odometry's count, never as how far the robot went.
                        raise RuntimeError(f"stopped: its odometry counted {gone:.2f} m of {abs(meters):g} in "
                                           f"{time.monotonic() - started:.0f} s (less, if its wheels slipped): something "
                                           "is in the way?")
                elif time.monotonic() - started >= planned:
                    break
                self.link.twist(forward * speed, 0.0)
                self.device.stopping.wait(TICK)
        finally:
            self._still()
        if self.device.stopping.is_set():
            return None
        return (f"went {gone:.2f} m by its odometry" if start
                else f"drove {time.monotonic() - started:.1f} s at {speed:g} m/s (no odometry)")

    def turn(self, degrees):
        degrees = number(degrees, "degrees")
        if degrees == 0 or abs(degrees) > MOST_DEGREES:
            raise ValueError(f"degrees: -{MOST_DEGREES:g} to {MOST_DEGREES:g}, not 0")
        target = math.radians(abs(degrees))
        way = -1.0 if degrees > 0 else 1.0  # to the right is clockwise: a negative angular.z in ROS
        planned = target / self.turn_speed
        start = self._odom  # the last odometry heard; None: the robot never sent any, the turn goes by time
        last = start
        turned = 0.0
        started = time.monotonic()
        try:
            while not self.device.stopping.is_set():
                if start:
                    now = self._measure(last, started)
                    turned += turned_by(now[3] - last[3]) * way
                    last = now
                    if turned >= target - math.radians(1):
                        break
                    if time.monotonic() - started > planned * 2 + 2:
                        raise RuntimeError(f"stopped: its odometry counted {math.degrees(turned):.0f}° of "
                                           f"{abs(degrees):g}° (less, if its wheels slipped): stuck?")
                elif time.monotonic() - started >= planned:
                    break
                self.link.twist(0.0, way * self.turn_speed)
                self.device.stopping.wait(TICK)
        finally:
            self._still()
        if self.device.stopping.is_set():
            return None
        return (f"turned {math.degrees(turned):.0f}° by its odometry" if start
                else f"turned for {time.monotonic() - started:.1f} s (no odometry)")

    def go_to(self, place):
        found = self._places.get(place_key(place))
        if not found:
            raise ValueError(f"no place called {place!r}: {', '.join(name for name, *_ in self._places.values())}")
        name, x, y, yaw = found
        goal = self.link.nav_goal(self._action, x, y, yaw)
        with self._goal_lock:
            self._goal = goal
        if self.device.stopping.is_set():  # Stop came while the goal was being sent: it never starts the trip
            goal.cancel()
            with self._goal_lock:
                self._goal = None
            return None
        try:
            while not self.device.stopping.wait(TICK):
                state = goal.state()
                if state == "succeeded":
                    return f"at {name}"
                if state in ("rejected", "aborted", "canceled", "failed"):
                    raise RuntimeError(f"Nav2 {state} the way to {name}")
        finally:
            with self._goal_lock:
                self._goal = None
            if self.device.stopping.is_set():
                goal.cancel()
        return None

    def dock(self):
        action, dock_id = self._dock
        goal = self.link.dock_goal(action, dock_id)
        with self._goal_lock:
            self._goal = goal
        if self.device.stopping.is_set():
            goal.cancel()
            with self._goal_lock:
                self._goal = None
            return None
        try:
            while not self.device.stopping.wait(TICK):
                state = goal.state()
                if state == "succeeded":
                    return f"docked at {dock_id}"
                if state in ("rejected", "aborted", "canceled", "failed"):
                    raise RuntimeError(f"Nav2's docking {state} at {dock_id}")
        finally:
            with self._goal_lock:
                self._goal = None
            if self.device.stopping.is_set():
                goal.cancel()
        return None

    def snap(self):
        self._snapped.clear()
        self._snap_wanted.set()
        if not self._snapped.wait(3.0):
            self._snap_wanted.clear()
            raise RuntimeError(f"no picture from {self._camera} in 3 s")
        return "sent"

    def halt(self, why=None):
        """Stops at once: a zero cmd_vel, and Nav2's goal canceled."""
        self._still()
        with self._goal_lock:
            goal = self._goal
        if goal is not None:
            goal.cancel()

    def _still(self):
        if self._has_moves():
            self.link.twist(0.0, 0.0)

    def _has_moves(self):
        return getattr(self.link, "moves", True)

    # ── From the robot ───────────────────────────────────────────────────────────────────────────────────────────────
    def _on_odom(self, message):
        position = message.pose.pose.position
        self._odom = (time.monotonic(), position.x, position.y, yaw_of(message.pose.pose.orientation))

    def _measure(self, before, started):
        """The newest odometry during a measured move (`before` until one comes); raises when none came for
        ODOM_QUIET seconds, counted from the move's start when the last one is older: the robot stops rather than
        going on blind. A move starts from the last odometry heard, however old (a robot may send it only while it
        moves); one whose odometry stopped for good moves a second at most."""
        odom = self._odom or before
        heard = max(odom[0], started)
        if time.monotonic() - heard > ODOM_QUIET:
            raise RuntimeError(f"its odometry went quiet for {time.monotonic() - odom[0]:.1f} s: stopped")
        return odom

    def _on_pose(self, message):
        position = position_of(message)
        nearest, best = None, NEAR
        for name, x, y, _ in self._places.values():
            away = math.hypot(position.x - x, position.y - y)
            if away <= best:
                nearest, best = name, away
        self._set("place", nearest)

    def _on_battery(self, message):
        share = float(message.percentage)
        if math.isfinite(share) and 0 <= share <= 1:
            self._set("battery", int(round(share * 100)))
        elif math.isfinite(float(message.voltage)) and message.voltage > 0:
            self._set("battery_voltage", round(float(message.voltage), 1))
        status = int(message.power_supply_status)
        if status:  # 0: it doesn't say
            self._set("charging", status == 1)

    def _on_frame(self, message, kind):
        now = time.monotonic()
        forced = self._snap_wanted.is_set()
        if not forced and now - self._frame_at < self._every:
            return
        self._frame_at = now
        picture = self._picture(message, kind)
        if picture is None:
            return
        self.device.photo(picture, force=forced)
        if forced:
            self._snap_wanted.clear()
            self._snapped.set()

    def _picture(self, message, kind):
        if kind == COMPRESSED:
            return bytes(message.data)
        modes = RAW_PICTURES.get(message.encoding)
        if modes is None:
            self._once(f"{self._camera}: {message.encoding} pictures can't be read; rgb8, bgr8, mono8, rgba8 and bgra8 can, "
                       "or a compressed topic")
            return None
        try:
            from PIL import Image  # raw pictures only
        except ImportError:
            self._once(f"{self._camera} sends raw pictures: they need Pillow (pip install pillow), or use its compressed topic")
            return None
        return Image.frombuffer(modes[0], (message.width, message.height), bytes(message.data), "raw", modes[1],
                                message.step, 1)

    def _once(self, text):
        if text not in self._told:
            self._told.add(text)
            self.say(text)

    # ── Readings, one a second at most ───────────────────────────────────────────────────────────────────────────────
    def _set(self, name, value):
        now = time.monotonic()
        with self._lock:
            if now - self._sent_at.get(name, -1e9) < READING_EVERY:
                self._pending[name] = value
                return
            self._sent_at[name] = now
            self._pending.pop(name, None)
        self.device.reading(name, value)

    def flush(self):
        """Sends the newest value of each reading that waited for its second."""
        now = time.monotonic()
        with self._lock:
            due = [(name, value) for name, value in self._pending.items() if now - self._sent_at[name] >= READING_EVERY]
            for name, _ in due:
                del self._pending[name]
                self._sent_at[name] = now
        for name, value in due:
            self.device.reading(name, value)

    def run(self, closed):
        """Until `closed` is set: the readings that waited are sent."""
        while not closed.wait(0.2):
            self.flush()


class _NavGoal:
    """One NavigateToPose goal: state() is sending, going, succeeded, aborted, canceled, rejected or failed. A cancel
    asked before Nav2 took the goal goes the moment it does (from the send's own callback, whoever is reading)."""

    def __init__(self, sent):
        self._sent = sent
        self._result = None
        self._cancel = False
        self._lock = threading.Lock()
        add = getattr(sent, "add_done_callback", None)
        if add:
            add(self._taken)

    def _taken(self, _sent=None):
        with self._lock:
            if not self._cancel:
                return
            handle = self._sent.result()
            if handle is not None and handle.accepted:
                handle.cancel_goal_async()
            self._cancel = False

    def state(self):
        with self._lock:
            if not self._sent.done():
                return "sending"
            handle = self._sent.result()
            if handle is None or not handle.accepted:
                return "rejected"
            if self._cancel:
                handle.cancel_goal_async()
                self._cancel = False
            if self._result is None:
                self._result = handle.get_result_async()
            if not self._result.done():
                return "going"
            status = self._result.result().status
        return {4: "succeeded", 5: "canceled", 6: "aborted"}.get(status, "failed")

    def cancel(self):
        with self._lock:
            if self._sent.done() and self._sent.result() is not None and self._sent.result().accepted:
                self._sent.result().cancel_goal_async()
            else:
                self._cancel = True  # sent when it is accepted


class RosLink:
    """The robot's ROS 2 graph through rclpy: one node (chrysty_bridge), spun on its own thread. All the bridge needs
    from ROS goes through here."""

    def __init__(self, cmd_vel="/cmd_vel", name="chrysty_bridge"):
        import rclpy
        from rclpy.executors import SingleThreadedExecutor

        try:
            from rclpy.signals import SignalHandlerOptions
            rclpy.init(signal_handler_options=SignalHandlerOptions.NO)  # Ctrl+C stays this program's: it stops first
        except ImportError:
            rclpy.init()
        self._rclpy = rclpy
        self.node = rclpy.create_node(name)
        self.cmd_vel = cmd_vel
        self.moves = bool(cmd_vel)
        self._twist = None  # (its type, the publisher), chosen at the first move
        self._actions = {}
        self._executor = SingleThreadedExecutor()
        self._executor.add_node(self.node)
        self._thread = threading.Thread(target=self._spin, daemon=True)
        self._thread.start()

    def _spin(self):
        try:
            self._executor.spin()
        except Exception:  # shut down
            pass

    def types(self):
        return {topic: list(kinds) for topic, kinds in self.node.get_topic_names_and_types()}

    def subscribe(self, topic, kind, callback, reliable=False):
        from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy

        # Best effort hears every publisher; reliable (for events) only when every publisher is, or it hears none.
        publishers = self.node.get_publishers_info_by_topic(topic)
        sure = reliable and publishers and all(info.qos_profile.reliability == ReliabilityPolicy.RELIABLE for info in publishers)
        qos = QoSProfile(depth=10, history=HistoryPolicy.KEEP_LAST, durability=DurabilityPolicy.VOLATILE,
                         reliability=ReliabilityPolicy.RELIABLE if sure else ReliabilityPolicy.BEST_EFFORT)
        self.node.create_subscription(_message(kind), topic, callback, qos)

    def twist(self, linear, angular):
        if not self.moves:
            return
        if self._twist is None:
            # TwistStamped when the robot listens for it (ROS 2 Jazzy's diff_drive_controller does), else Twist.
            kinds = {info.topic_type for info in self.node.get_subscriptions_info_by_topic(self.cmd_vel)}
            kind = TWIST_STAMPED if TWIST_STAMPED in kinds else TWIST
            self._twist = (kind, self.node.create_publisher(_message(kind), self.cmd_vel, 10))
        kind, publisher = self._twist
        message = _message(kind)()
        body = message.twist if kind == TWIST_STAMPED else message
        if kind == TWIST_STAMPED:
            message.header.stamp = self.node.get_clock().now().to_msg()
        body.linear.x, body.angular.z = float(linear), float(angular)
        publisher.publish(message)

    def nav_client(self, action):
        """Nav2's action client, made at the start (not while a command waits)."""
        from rclpy.action import ActionClient

        if action not in self._actions:
            self._actions[action] = ActionClient(self.node, _action(NAVIGATE), action)
        return self._actions[action]

    def nav_goal(self, action, x, y, yaw):
        client = self.nav_client(action)
        if not client.wait_for_server(timeout_sec=3.0):
            raise RuntimeError(f"Nav2 isn't answering on {action}")
        goal = _action(NAVIGATE).Goal()
        goal.pose.header.frame_id = "map"
        goal.pose.header.stamp = self.node.get_clock().now().to_msg()
        goal.pose.pose.position.x, goal.pose.pose.position.y = float(x), float(y)
        goal.pose.pose.orientation.z, goal.pose.pose.orientation.w = math.sin(yaw / 2), math.cos(yaw / 2)
        return _NavGoal(client.send_goal_async(goal))

    def dock_goal(self, action, dock_id):
        """Nav2's docking server: DockRobot to the dock with that id (navigating to its staging pose first)."""
        from rclpy.action import ActionClient

        if action not in self._actions:
            self._actions[action] = ActionClient(self.node, _action(DOCK), action)
        client = self._actions[action]
        if not client.wait_for_server(timeout_sec=3.0):
            raise RuntimeError(f"Nav2's docking isn't answering on {action}")
        goal = _action(DOCK).Goal()
        goal.use_dock_id = True
        goal.dock_id = dock_id
        goal.navigate_to_staging_pose = True
        return _NavGoal(client.send_goal_async(goal))

    def close(self):
        try:
            self._executor.shutdown()
            self.node.destroy_node()
            self._rclpy.shutdown()
        except Exception:
            pass


def _message(kind):
    from rosidl_runtime_py.utilities import get_message

    return get_message(kind)


def _action(kind):
    from rosidl_runtime_py.utilities import get_action

    return get_action(kind)


def wait_for(link, topics, seconds):
    """The robot's topics and their types, once the named ones are all seen (2 seconds at least, for ROS 2 to find
    the robot's nodes), or after `seconds`."""
    started = time.monotonic()
    while True:
        seen = link.types()
        waited = time.monotonic() - started
        if waited >= seconds or (waited >= min(2.0, seconds) and all(topic in seen for topic in topics)):
            return seen
        time.sleep(0.2)


def kind_of(seen, topic, wanted=None):
    """The type of a topic the robot has: the first of `wanted` it offers, else its only one."""
    kinds = seen.get(topic, [])
    for kind in wanted or ():
        if kind in kinds:
            return kind
    return kinds[0] if kinds else None


def plan(bridge, args, seen):
    """What the command line asked for, on the topics seen: raises ValueError for a topic that isn't there."""

    def needed(topic, what, wanted=None):
        kind = kind_of(seen, topic, wanted)
        if kind is None:
            raise ValueError(f"{what}: {topic} isn't on the robot (ros2 topic list shows what is): is it running?")
        return kind

    said = bridge.say
    if args.nav2 and not args.place:
        raise ValueError("--nav2: say its places too, --place NAME X Y [YAW°]")
    if args.cmd_vel:
        bridge.moves()
    if args.odom and kind_of(seen, args.odom, [ODOMETRY]) == ODOMETRY:
        bridge.odometry(args.odom)
    elif args.odom and args.cmd_vel:
        said(f"no odometry on {args.odom}: moves go by time")
    if args.battery and kind_of(seen, args.battery, [BATTERY]) == BATTERY:
        bridge.battery(args.battery)
    if args.camera:
        bridge.camera(args.camera, needed(args.camera, "--camera", [COMPRESSED, IMAGE]), args.photo_every)
    for item in args.reading:
        name, topic, unit = (item + [None])[:3]
        bridge.reading(name, topic, needed(topic, f"--reading {name}", list(READINGS)), unit)
    for name, topic in args.event:
        bridge.event(name, topic, needed(topic, f"--event {name}", list(EVENTS)))
    if args.place:
        places = []
        for item in args.place:
            if not 3 <= len(item) <= 4:
                raise ValueError("--place NAME X Y [YAW°]")
            name, *numbers = item
            places.append((name, *(number(value, f"--place {name}") for value in numbers), *([0.0] if len(numbers) == 2 else [])))
        pose = args.pose or ("/amcl_pose" if args.nav2 else args.odom)
        pose_kind = kind_of(seen, pose, list(POSES)) if pose else None
        if pose and pose_kind is None:
            said(f"nothing on {pose}: no place reading")
            pose = None
        if args.nav2:
            bridge.link.nav_client(args.nav2)
        bridge.places(places, action=args.nav2, pose=pose, pose_kind=pose_kind)
    if args.dock:
        bridge.docking(args.dock, args.dock_id)
    if args.detections:
        topic, *labels = args.detections
        bridge.detections(topic, needed(topic, "--detections", list(DETECTIONS)), labels, args.min_score)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty ros", description="A ROS 2 robot in chrysty.")
    parser.add_argument("--cmd-vel", default="/cmd_vel", help="where moves go (geometry_msgs/Twist or TwistStamped; \"\": none)")
    parser.add_argument("--odom", default="/odom", help="nav_msgs/Odometry, for measured moves (\"\": none)")
    parser.add_argument("--battery", default="/battery_state", help="sensor_msgs/BatteryState (\"\": none)")
    parser.add_argument("--camera", help="a camera's topic: sensor_msgs/CompressedImage (or Image, with Pillow)")
    parser.add_argument("--photo-every", type=float, default=2.0, help="seconds between two pictures looked at")
    parser.add_argument("--speed", type=float, default=0.2, help="m/s when a go says none")
    parser.add_argument("--max-speed", type=float, default=0.3, help="m/s, whatever a go says")
    parser.add_argument("--turn-speed", type=float, default=0.6, help="rad/s")
    parser.add_argument("--nav2", nargs="?", const="navigate_to_pose", metavar="ACTION",
                        help="go_to places through Nav2 (its action: navigate_to_pose)")
    parser.add_argument("--place", nargs="+", action="append", default=[], metavar="ARG",
                        help="NAME X Y [YAW°]: a place on the map, in meters")
    parser.add_argument("--pose", help="where it is, for the place reading (default: /amcl_pose with --nav2, else --odom)")
    parser.add_argument("--dock", nargs="?", const="dock_robot", metavar="ACTION",
                        help="dock through Nav2's docking server (its action: dock_robot), with --dock-id")
    parser.add_argument("--dock-id", help="with --dock: the dock's id in the docking server's docks")
    parser.add_argument("--detections", nargs="+", metavar="ARG",
                        help="TOPIC LABEL [LABEL…]: the robot's own detector (vision_msgs), seen_<label> events")
    parser.add_argument("--min-score", type=float, default=0.5, help="with --detections: the least score that counts")
    parser.add_argument("--reading", nargs="+", action="append", default=[], metavar="ARG", help="NAME TOPIC [UNIT]")
    parser.add_argument("--event", nargs=2, action="append", default=[], metavar=("NAME", "TOPIC"))
    risk = parser.add_mutually_exclusive_group()
    risk.add_argument("--risky", action="store_true", help="every move waits for an owner's tap")
    risk.add_argument("--not-risky", action="store_true", help="moves run at once (neither: chrysty's AI judges them)")
    parser.add_argument("--wait", type=float, default=5.0, help="seconds to wait for the robot's topics")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Robot")
    parser.add_argument("--about", default="")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the robot's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    if any(not 2 <= len(item) <= 3 for item in args.reading):
        parser.error("--reading NAME TOPIC [UNIT]")
    log = (lambda text: print(f"@{int(time.time() * 1000)} {text}", flush=True)) if args.machine else None
    say = log or (lambda text: print(text, flush=True))
    try:
        link = RosLink(cmd_vel=args.cmd_vel)
    except ImportError as error:
        say(f"ROS 2 isn't set up here ({error}): source ROS 2's setup file, or start its pixi or conda environment, "
            "then run this again")
        return 2
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file,
                    about=(args.about or "A ROS 2 robot")[:200], log=log)
    try:
        bridge = Bridge(device, link, device._log, speed=args.speed, max_speed=args.max_speed, turn_speed=args.turn_speed,
                        risky=True if args.risky else False if args.not_risky else None)
        named = [args.cmd_vel] if args.cmd_vel else []
        named += [args.camera] if args.camera else []
        named += [item[1] for item in args.reading] + [topic for _, topic in args.event]
        seen = wait_for(link, named, max(0.5, args.wait))
        if args.cmd_vel and args.cmd_vel not in seen:
            device._log(f"nothing listens on {args.cmd_vel} yet: moves go there all the same")
        plan(bridge, args, seen)
    except ValueError as error:
        device._log(str(error))
        link.close()
        return 2
    device.start()
    try:
        bridge.run(device._closed)
    except KeyboardInterrupt:
        pass
    finally:
        # The move running ends first (it sees `stopping`), then the robot gets its last stop, then ROS closes.
        device.close(wait=2.0)
        bridge.halt("closing")
        link.close()
    if device.failure:
        device._log(f"stopped for good: {device.failure}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
