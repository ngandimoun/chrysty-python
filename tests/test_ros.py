"""The ROS 2 bridge (2026-12-15, the device link's step 4) on a pretend robot and the pretend line, without ROS:
    cd mugen/devices/python && py -3 -m unittest -v tests.test_ros
The pretend robot drives as /cmd_vel says (and stops when it goes quiet, as robots' drivers do) and publishes its
odometry; the tests publish its battery, bumper, thermometer, alerts, place on the map and camera; a pretend Nav2
takes goals. The ROS 2 side itself (RosLink, rclpy) is tried on ROS 2 by tests/test_ros_live.py.
"""
import io
import math
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as ns

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from chrysty import Device, ros  # noqa: E402
from .test_bridges import Program, jpeg, needs_pillow  # noqa: E402
from .test_device import FakeLine  # noqa: E402
from .test_mqtt import Inbox, do  # noqa: E402

GRAPH = {
    "/cmd_vel": [ros.TWIST],
    "/odom": [ros.ODOMETRY],
    "/battery_state": [ros.BATTERY],
    "/bumper": ["std_msgs/msg/Bool"],
    "/alerts": ["std_msgs/msg/String"],
    "/temperature": ["sensor_msgs/msg/Temperature"],
    "/camera/image_raw/compressed": [ros.COMPRESSED],
    "/camera/image_raw": [ros.IMAGE],
    "/amcl_pose": ["geometry_msgs/msg/PoseWithCovarianceStamped"],
    "/detections": ["vision_msgs/msg/Detection2DArray"],
}


def odometry(x, y, yaw):
    quaternion = ns(x=0.0, y=0.0, z=math.sin(yaw / 2), w=math.cos(yaw / 2))
    return ns(pose=ns(pose=ns(position=ns(x=x, y=y, z=0.0), orientation=quaternion)))


def color_of(frame):
    """The color most of a photo frame's picture is: red, green or blue."""
    from PIL import Image

    length = struct.unpack(">I", frame[:4])[0]
    red, green, blue = Image.open(io.BytesIO(frame[4 + length:])).convert("RGB").resize((1, 1)).getpixel((0, 0))
    return max((red, "red"), (green, "green"), (blue, "blue"))[1]


class FakeGoal:
    def __init__(self, action, x, y, yaw):
        self.where = (action, x, y, yaw)
        self.status = "going"
        self.canceled = False

    def state(self):
        return self.status

    def cancel(self):
        self.canceled = True
        self.status = "canceled"


class FakeLink:
    """The ROS side as the bridge sees it: the topics on the robot, what is published to the bridge, the moves it
    sends, Nav2's goals."""

    def __init__(self, graph=GRAPH):
        self.graph = {topic: list(kinds) for topic, kinds in graph.items()}
        self.subscribed = {}
        self.twists = []
        self.goals = []
        self.clients = []
        self.on_twist = None
        self.lock = threading.Lock()
        self.nav_slow = None  # an Event: nav_goal waits for it (Nav2 slow to take a goal)
        self.nav_entered = threading.Event()

    def types(self):
        return {topic: list(kinds) for topic, kinds in self.graph.items()}

    def subscribe(self, topic, kind, callback, reliable=False):
        self.subscribed.setdefault(topic, []).append((kind, callback, reliable))

    def publish(self, topic, message):
        for _, callback, _ in self.subscribed.get(topic, []):
            callback(message)

    def twist(self, linear, angular):
        with self.lock:
            self.twists.append((time.monotonic(), linear, angular))
        if self.on_twist:
            self.on_twist(linear, angular)

    def twists_since(self, moment):
        with self.lock:
            return [(linear, angular) for at, linear, angular in self.twists if at >= moment]

    def nav_client(self, action):
        self.clients.append(action)

    def nav_goal(self, action, x, y, yaw):
        self.nav_entered.set()
        if self.nav_slow:
            self.nav_slow.wait(5)
        goal = FakeGoal(action, x, y, yaw)
        self.goals.append(goal)
        return goal

    def dock_goal(self, action, dock_id):
        goal = FakeGoal(action, dock_id, None, None)
        self.goals.append(goal)
        return goal

    def close(self):
        pass


def detections(*found):
    """A vision_msgs Detection2DArray: (class id, score) for each thing seen."""
    return ns(detections=[ns(results=[ns(hypothesis=ns(class_id=class_id, score=score))]) for class_id, score in found])


class PretendRobot:
    """Drives as /cmd_vel says, 50 times a second, and stops when it goes quiet for half a second (a driver's own
    timeout); publishes its odometry unless told not to."""

    def __init__(self, link, publishes_odometry=True):
        self.link = link
        self.x = self.y = self.yaw = 0.0
        self.speed = self.turning = 0.0
        self.heard = 0.0
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.publishes_odometry = publishes_odometry
        link.on_twist = self.told
        threading.Thread(target=self._drive, daemon=True).start()

    def told(self, linear, angular):
        with self.lock:
            self.speed, self.turning, self.heard = linear, angular, time.monotonic()

    def _drive(self):
        last = time.monotonic()
        while not self.done.wait(0.02):
            now = time.monotonic()
            gap, last = now - last, now
            with self.lock:
                if now - self.heard > 0.5:
                    self.speed = self.turning = 0.0
                self.yaw = ros.turned_by(self.yaw + self.turning * gap)
                self.x += self.speed * math.cos(self.yaw) * gap
                self.y += self.speed * math.sin(self.yaw) * gap
                here = (self.x, self.y, self.yaw)
            if self.publishes_odometry:
                self.link.publish("/odom", odometry(*here))

    def stop(self):
        self.done.set()


def args_for(**given):
    base = dict(cmd_vel="/cmd_vel", odom="/odom", battery="/battery_state", camera=None, photo_every=2.0, reading=[],
                event=[], place=[], nav2=None, pose=None, dock=None, dock_id=None, detections=None, min_score=0.5)
    return ns(**{**base, **given})


class RosBridgeTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.said = []
        self.device = Device(code="K7Q-29F", name="Rover", line=self.line.url, key_file=os.path.join(self.folder, "rover.key"),
                             log=self.said.append)
        self.inbox = Inbox(self.line)
        self.link = FakeLink()
        self.robot = None

    def tearDown(self):
        if self.robot:
            self.robot.stop()
        self.device.close()
        self.line.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def heard_odometry(self):
        """Waits until the bridge has heard the robot's odometry: a move sent before goes by the clock."""
        deadline = time.monotonic() + 3
        while self.bridge._odom is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNotNone(self.bridge._odom, "the bridge hears the robot's odometry")

    def start(self, args, **options):
        self.bridge = ros.Bridge(self.device, self.link, self.said.append, **options)
        ros.plan(self.bridge, args, self.link.types())
        self.device.start()
        threading.Thread(target=self.bridge.run, args=(self.device._closed,), daemon=True).start()
        return self.inbox.hello()

    def test_a_robot_in_chrysty(self):
        hello = self.start(args_for(camera="/camera/image_raw/compressed", reading=[["temperature", "/temperature"]],
                                    event=[["bumped", "/bumper"], ["alert", "/alerts"]],
                                    place=[["kitchen", "2", "0"], ["front door", "0", "0", "180"]], nav2="navigate_to_pose"))
        commands = {c["name"]: c for c in hello["commands"]}
        self.assertEqual(list(commands), ["go", "turn", "snap", "go_to"])
        self.assertEqual(commands["go"]["args"], ["meters", "speed"])
        self.assertEqual((commands["go"]["risky"], commands["go"]["moves"]), (None, True), "not marked: chrysty's AI judges")
        self.assertEqual((commands["snap"]["risky"], commands["snap"]["moves"]), (False, False))
        self.assertIn("kitchen, front door", commands["go_to"]["about"])
        self.assertEqual(self.link.clients, ["navigate_to_pose"], "Nav2's client made at the start")
        readings = {r["name"]: r for r in hello["readings"]}
        self.assertEqual(readings["battery"]["unit"], "%")
        self.assertEqual(readings["temperature"]["unit"], "°C")
        self.assertIn("place", readings)
        self.assertEqual([e["name"] for e in hello["events"]], ["bumped", "alert"])
        self.assertTrue(any(reliable for _, _, reliable in self.link.subscribed["/bumper"]), "events ask for every message")

        self.link.publish("/battery_state", ns(percentage=0.814, voltage=12.1, power_supply_status=2))
        self.inbox.reading("battery", 81)
        self.inbox.reading("charging", False)
        self.link.publish("/temperature", ns(temperature=21.46, variance=0.0))
        self.inbox.reading("temperature", 21.5)
        pose = lambda x, y: ns(pose=ns(pose=ns(position=ns(x=x, y=y, z=0.0))))  # noqa: E731
        self.link.publish("/amcl_pose", pose(1.6, 0.3))
        self.inbox.reading("place", "kitchen")
        self.link.publish("/amcl_pose", pose(1.0, 1.0))  # between the two: nothing, a second later
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "r" and "place" in m["r"] and m["r"]["place"] is None,
                        "place = nothing")

        for pressed in (True, True, False):
            self.link.publish("/bumper", ns(data=pressed))
        self.link.publish("/alerts", ns(data="the door is open"))
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e" and m["n"] == "alert", "the alert")
        time.sleep(1.1)
        self.link.publish("/bumper", ns(data=True))
        self.inbox.wait(lambda m: len([e for e in self.inbox.events() if e["n"] == "bumped"]) == 2, "a second bump")
        bumps = [e for e in self.inbox.events() if e["n"] == "bumped"]
        self.assertEqual(len(bumps), 2, "a held bumper is one bump; it is let go, then pressed again")
        self.assertEqual([e["d"] for e in self.inbox.events() if e["n"] == "alert"], [{"text": "the door is open"}])

    def test_measured_moves(self):
        self.robot = PretendRobot(self.link)
        self.start(args_for(), turn_speed=1.5)
        self.heard_odometry()
        do(self.line, "cmd-1", "go", meters=0.3, speed=0.3)
        done = self.inbox.done("cmd-1")
        self.assertTrue(done["ok"], done)
        self.assertRegex(done["v"], r"^went 0\.\d\d m by its odometry$")
        self.assertAlmostEqual(float(done["v"].split()[1]), 0.3, delta=0.03)
        self.assertAlmostEqual(self.robot.x, 0.3, delta=0.05)
        self.assertEqual(self.link.twists[-1][1:], (0.0, 0.0), "it ends on a zero move")
        do(self.line, "cmd-2", "turn", degrees=90)
        done = self.inbox.done("cmd-2")
        self.assertTrue(done["ok"], done)
        self.assertAlmostEqual(math.degrees(self.robot.yaw), -90, delta=8, msg="to the right: clockwise")
        do(self.line, "cmd-3", "go", meters=-0.2)
        self.assertTrue(self.inbox.done("cmd-3")["ok"])
        self.assertAlmostEqual(self.robot.y, 0.2, delta=0.05, msg="back, facing right")
        do(self.line, "cmd-4", "go", meters=40)
        refused = self.inbox.done("cmd-4")
        self.assertEqual((refused["ok"], "meters: -10 to 10" in refused["err"]), (False, True), refused)

    def test_odometry_gone_quiet_stops_the_move(self):
        self.robot = PretendRobot(self.link)
        self.start(args_for())
        self.heard_odometry()
        do(self.line, "cmd-1", "go", meters=3)
        time.sleep(0.5)
        self.robot.publishes_odometry = False
        quiet = time.monotonic()
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], "its odometry went quiet" in done["err"]), (False, True), done)
        zero_at = next(at for at, linear, angular in self.link.twists if at >= quiet and (linear, angular) == (0.0, 0.0))
        self.assertLess(zero_at - quiet, 1.5, "never on blind for long")

    def test_a_move_starts_from_the_last_odometry_and_stops_when_none_comes(self):
        self.robot = PretendRobot(self.link)
        self.start(args_for())
        self.heard_odometry()
        self.robot.publishes_odometry = False  # held back by a busy computer, or a robot that sends it only while it moves
        time.sleep(0.7)
        threading.Timer(0.3, lambda: setattr(self.robot, "publishes_odometry", True)).start()
        do(self.line, "cmd-1", "go", meters=0.2)
        done = self.inbox.done("cmd-1")
        self.assertTrue(done["ok"], done)
        self.assertRegex(done["v"], r"^went 0\.\d\d m by its odometry$", "measured from the last odometry, not by the clock")
        self.assertAlmostEqual(self.robot.x, 0.2, delta=0.05)

        self.robot.publishes_odometry = False  # and it never comes back: stopped within a second, not 15 s by the clock
        time.sleep(0.7)
        sent = time.monotonic()
        do(self.line, "cmd-2", "go", meters=3)
        stopped = self.inbox.done("cmd-2")
        self.assertEqual((stopped["ok"], "its odometry went quiet" in stopped["err"]), (False, True), stopped)
        self.assertLess(time.monotonic() - sent, 2.5)
        self.assertEqual(self.link.twists[-1][1:], (0.0, 0.0), "it ends on a zero move")

    def test_moves_on_time_without_odometry(self):
        self.robot = PretendRobot(self.link, publishes_odometry=False)
        self.start(args_for(), speed=0.2)
        started = time.monotonic()
        do(self.line, "cmd-1", "go", meters=0.2)
        done = self.inbox.done("cmd-1")
        self.assertIn("no odometry", done["v"])
        self.assertAlmostEqual(time.monotonic() - started, 1.0, delta=0.4)
        self.assertAlmostEqual(self.robot.x, 0.2, delta=0.05)

    def test_stop_and_a_lost_line_stop_it_at_once(self):
        self.robot = PretendRobot(self.link)
        self.start(args_for())
        do(self.line, "cmd-1", "go", meters=5)
        time.sleep(0.5)
        stopped = time.monotonic()
        self.line.send({"t": "stop", "by": "Maya"})
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], done["err"]), (False, "stopped"))
        after = self.link.twists_since(stopped)
        self.assertEqual(after[-1], (0.0, 0.0))
        zero_at = next(at for at, linear, angular in self.link.twists if at >= stopped and (linear, angular) == (0.0, 0.0))
        self.assertLess(zero_at - stopped, 0.3, "a zero move within a moment")
        self.assertFalse([t for t in self.link.twists_since(zero_at) if t != (0.0, 0.0)], "nothing moves after it")

        do(self.line, "cmd-2", "go", meters=5)
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "ack" and m.get("id") == "cmd-2", "cmd-2 taken")
        time.sleep(0.4)
        cut = time.monotonic()
        self.line.cut()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and (0.0, 0.0) not in self.link.twists_since(cut):
            time.sleep(0.02)
        zero_at = next(at for at, linear, angular in self.link.twists if at >= cut and (linear, angular) == (0.0, 0.0))
        self.assertLess(zero_at - cut, 0.6, "a lost line stops it at once, not after 2 seconds")

    def test_go_to_a_place_through_nav2(self):
        self.start(args_for(place=[["kitchen", "2", "0"], ["front door", "0", "0", "180"]], nav2="navigate_to_pose"))
        do(self.line, "cmd-1", "go_to", place="Front_Door")
        while not self.link.goals:
            time.sleep(0.02)
        action, x, y, yaw = self.link.goals[0].where
        self.assertEqual((action, x, y, round(math.degrees(yaw))), ("navigate_to_pose", 0.0, 0.0, 180))
        time.sleep(0.3)
        self.link.goals[0].status = "succeeded"
        self.assertEqual(self.inbox.done("cmd-1")["v"], "at front door")

        do(self.line, "cmd-2", "go_to", place="attic")
        refused = self.inbox.done("cmd-2")
        self.assertIn("kitchen, front door", refused["err"], "the agent is told the places")

        do(self.line, "cmd-3", "go_to", place="kitchen")
        while len(self.link.goals) < 2:
            time.sleep(0.02)
        time.sleep(0.2)
        self.line.send({"t": "stop", "by": "Maya"})
        self.assertEqual(self.inbox.done("cmd-3")["err"], "stopped")
        self.assertTrue(self.link.goals[1].canceled, "Stop cancels Nav2's goal")
        self.link.goals[1].status = "aborted"
        do(self.line, "cmd-4", "go_to", place="kitchen")
        while len(self.link.goals) < 3:
            time.sleep(0.02)
        self.link.goals[2].status = "aborted"
        self.assertIn("Nav2 aborted the way to kitchen", self.inbox.done("cmd-4")["err"])

    def test_dock_through_nav2_s_docking(self):
        hello = self.start(args_for(dock="dock_robot", dock_id="home_dock"))
        commands = {c["name"]: c for c in hello["commands"]}
        self.assertEqual((commands["dock"]["args"], commands["dock"]["moves"]), ([], True), "the shared name dock")
        do(self.line, "cmd-1", "dock")
        while not self.link.goals:
            time.sleep(0.02)
        self.assertEqual(self.link.goals[0].where[:2], ("dock_robot", "home_dock"))
        self.link.goals[0].status = "succeeded"
        self.assertEqual(self.inbox.done("cmd-1")["v"], "docked at home_dock")
        do(self.line, "cmd-2", "dock")
        while len(self.link.goals) < 2:
            time.sleep(0.02)
        time.sleep(0.2)
        self.line.send({"t": "stop", "by": "Maya"})
        self.assertEqual(self.inbox.done("cmd-2")["err"], "stopped")
        self.assertTrue(self.link.goals[1].canceled, "Stop cancels the docking")
        with self.assertRaises(ValueError):
            ros.Bridge(self.device, self.link, self.said.append).docking("dock_robot", None)

    def test_the_robot_s_own_detector(self):
        hello = self.start(args_for(detections=["/detections", "cat", "15=person"], min_score=0.6))
        events = {e["name"]: e for e in hello["events"]}
        self.assertEqual(set(events), {"seen_cat", "seen_person"})
        self.link.publish("/detections", detections(("cat", 0.9), ("cat", 0.7), ("dog", 0.99), ("15", 0.65)))
        self.inbox.wait(lambda _: len(self.inbox.events()) >= 2, "two seen events")
        seen = {e["n"]: e["d"] for e in self.inbox.events()}
        self.assertEqual(seen["seen_cat"], {"score": 0.9, "count": 2})
        self.assertEqual(seen["seen_person"], {"score": 0.65, "count": 1})
        self.link.publish("/detections", detections(("cat", 0.95)))  # within 30 s: told once
        self.link.publish("/detections", detections(("15", 0.4)))  # below the least score
        time.sleep(0.5)
        self.assertEqual(len(self.inbox.events()), 2)
        with self.assertRaises(ValueError):
            ros.Bridge(self.device, self.link, self.said.append).detections("/detections", "std_msgs/msg/String", ["cat"])

    def test_stop_while_nav2_takes_the_goal_never_starts_the_trip(self):
        self.link.nav_slow = threading.Event()
        self.start(args_for(place=[["kitchen", "2", "0"]], nav2="navigate_to_pose"))
        do(self.line, "cmd-1", "go_to", place="kitchen")
        self.assertTrue(self.link.nav_entered.wait(3))
        self.line.send({"t": "stop", "by": "Maya"})
        deadline = time.monotonic() + 3
        while not self.device.stopping.is_set() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.device.stopping.is_set(), "the Stop heard")
        self.link.nav_slow.set()
        self.assertEqual(self.inbox.done("cmd-1")["err"], "stopped")
        self.assertTrue(self.link.goals[0].canceled, "the goal Nav2 took is canceled at once")

    def photos(self, count):
        """Waits until the line has had `count` photos, and returns them."""
        photos = lambda: [m for m in self.inbox.seen if isinstance(m, tuple) and m[0] == "photo"]  # noqa: E731
        self.inbox.wait(lambda _: len(photos()) >= count, f"{count} photos")
        return photos()

    @needs_pillow
    def test_photos_when_the_picture_changes_and_snap(self):
        self.start(args_for(camera="/camera/image_raw/compressed", photo_every=0.5))
        topic = "/camera/image_raw/compressed"
        red, blue = jpeg((220, 30, 30)), jpeg((30, 30, 220))
        self.link.publish(topic, ns(format="jpeg", data=bytearray(red)))
        self.photos(1)
        time.sleep(0.6)
        self.link.publish(topic, ns(format="jpeg", data=bytearray(red)))  # the same picture: not again
        time.sleep(0.6)
        self.link.publish(topic, ns(format="jpeg", data=bytearray(blue)))
        self.assertEqual(color_of(self.photos(2)[1][1]), "blue", "the second photo is the blue one")
        self.link.publish(topic, ns(format="jpeg", data=bytearray(red)))  # too soon after the last one looked at
        time.sleep(0.3)

        do(self.line, "cmd-1", "snap")
        time.sleep(0.2)
        self.link.publish(topic, ns(format="jpeg", data=bytearray(blue)))  # the same picture: sent all the same
        self.assertEqual(self.inbox.done("cmd-1")["v"], "sent")
        self.assertEqual(len(self.photos(3)), 3, "snap's photo, nothing else")
        do(self.line, "cmd-2", "snap")
        self.assertIn("no picture from /camera/image_raw/compressed in 3 s", self.inbox.done("cmd-2")["err"])
        self.assertEqual(len(self.photos(3)), 3)

    @needs_pillow
    def test_raw_pictures(self):
        self.start(args_for(camera="/camera/image_raw", photo_every=0.5))
        width, height = 8, 4
        pixels = bytes([10, 20, 230] * width * height)  # blue, as bgr8
        self.link.publish("/camera/image_raw", ns(encoding="bgr8", width=width, height=height, step=width * 3, data=pixels))
        self.photos(1)
        time.sleep(0.6)
        self.link.publish("/camera/image_raw", ns(encoding="16UC1", width=2, height=2, step=4, data=bytes(8)))
        time.sleep(0.6)
        self.link.publish("/camera/image_raw", ns(encoding="16UC1", width=2, height=2, step=4, data=bytes(8)))
        self.assertEqual(sum("16UC1 pictures can't be read" in line for line in self.said), 1, "said once")

    def test_what_isnt_on_the_robot_is_said(self):
        bridge = ros.Bridge(self.device, self.link, self.said.append)
        with self.assertRaisesRegex(ValueError, "--event fell: /fall isn't on the robot"):
            ros.plan(bridge, args_for(event=[["fell", "/fall"]]), self.link.types())
        bridge = ros.Bridge(self.device, FakeLink(), self.said.append)
        with self.assertRaisesRegex(ValueError, "is geometry_msgs/msg/PoseWithCovarianceStamped: a reading comes from"):
            ros.plan(bridge, args_for(cmd_vel="", reading=[["where", "/amcl_pose"]]), self.link.types())
        bridge = ros.Bridge(self.device, FakeLink(), self.said.append)
        with self.assertRaisesRegex(ValueError, "--nav2: say its places"):
            ros.plan(bridge, args_for(cmd_vel="", nav2="navigate_to_pose"), self.link.types())

    def test_values(self):
        value = ros.reading_value
        self.assertEqual(value(ns(relative_humidity=0.456), "sensor_msgs/msg/RelativeHumidity"), 46)
        self.assertEqual(value(ns(fluid_pressure=101325.0), "sensor_msgs/msg/FluidPressure"), 1013.2)
        self.assertIsNone(value(ns(range=math.inf), "sensor_msgs/msg/Range"), "out of range: nothing")
        self.assertEqual(value(ns(data=5), "std_msgs/msg/Int32"), 5)
        self.assertIs(value(ns(data=True), "std_msgs/msg/Bool"), True)
        self.assertEqual(len(value(ns(data="x" * 300), "std_msgs/msg/String")), 120)
        self.assertEqual(ros.place_key("  Front_Door "), ros.place_key("front door"))
        self.assertAlmostEqual(math.degrees(ros.turned_by(math.radians(350))), -10)
        self.assertAlmostEqual(math.degrees(ros.yaw_of(odometry(0, 0, math.radians(30)).pose.pose.orientation)), 30)


class Sent:
    """rclpy's future for a goal being sent: done when Nav2 answers, its callbacks then."""

    def __init__(self):
        self.handle = None
        self.callbacks = []

    def done(self):
        return self.handle is not None

    def result(self):
        return self.handle

    def add_done_callback(self, callback):
        self.callbacks.append(callback)

    def answer(self, accepted):
        self.handle = ns(accepted=accepted, canceled=0)
        self.handle.cancel_goal_async = lambda: setattr(self.handle, "canceled", self.handle.canceled + 1)
        self.handle.get_result_async = lambda: ns(done=lambda: False)
        for callback in self.callbacks:
            callback(self)


class NavGoalTest(unittest.TestCase):
    def test_a_cancel_before_nav2_takes_the_goal_goes_when_it_does(self):
        sent = Sent()
        goal = ros._NavGoal(sent)
        goal.cancel()
        sent.answer(accepted=True)
        self.assertEqual(sent.handle.canceled, 1, "canceled when taken, with nobody reading its state")
        goal.state()
        self.assertEqual(sent.handle.canceled, 1, "once")

    def test_a_cancel_after_it_was_taken_goes_at_once(self):
        sent = Sent()
        goal = ros._NavGoal(sent)
        sent.answer(accepted=True)
        self.assertEqual(sent.handle.canceled, 0)
        goal.cancel()
        self.assertEqual(sent.handle.canceled, 1)


class RosCommandLineTest(unittest.TestCase):
    def test_without_ros_it_says_how_to_set_it_up(self):
        folder = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(folder, "rclpy"))
            with open(os.path.join(folder, "rclpy", "__init__.py"), "w", encoding="utf-8") as handle:
                handle.write('raise ImportError("No module named rclpy")\n')
            program = Program(["ros", "--code", "K7Q-29F", "--line", "http://127.0.0.1:9"], env={"PYTHONPATH": folder})
            try:
                program.said("ROS 2 isn't set up here")
                self.assertEqual(program.process.wait(timeout=10), 2)
            finally:
                program.stop()
        finally:
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
