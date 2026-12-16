"""The ROS 2 bridge on ROS 2 itself (rclpy, Fast DDS), skipped where ROS 2 isn't set up:
    cd mugen/devices/python && pixi run --manifest-path <a ROS 2 pixi workspace>/pixi.toml python -m unittest -v tests.test_ros_live
This process is the robot: a ROS 2 node that drives as /cmd_vel says (Twist, or TwistStamped as ROS 2 Jazzy's
diff_drive_controller listens), publishes its odometry, place on the map, battery, temperature, bumper and camera, and
stands in for Nav2 (navigate_to_pose). The bridge is `python -m chrysty ros` in its own process, on the pretend line.
With turtlesim there, the turtle is driven too (no odometry: moves by time). Only this computer: ROS 2 discovery on
localhost, in a domain of its own.
"""
import math
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

os.environ.setdefault("ROS_DOMAIN_ID", "77")
os.environ.setdefault("ROS_AUTOMATIC_DISCOVERY_RANGE", "LOCALHOST")

try:
    import rclpy
except ImportError:  # ROS 2 isn't set up here
    rclpy = None

from .test_bridges import Program, jpeg  # noqa: E402
from .test_device import FakeLine  # noqa: E402
from .test_mqtt import Inbox, do  # noqa: E402

needs_ros = unittest.skipUnless(rclpy, "needs ROS 2 (rclpy): run it in a ROS 2 environment")


def turned_by(angle):
    return (angle + math.pi) % (2 * math.pi) - math.pi


class PretendRobot:
    """A small robot as ROS 2 sees it."""

    def __init__(self, cmd_vel="/cmd_vel", stamped=False, nav_seconds=1.0):
        from geometry_msgs.msg import PoseWithCovarianceStamped, Twist, TwistStamped
        from nav2_msgs.action import NavigateToPose
        from nav_msgs.msg import Odometry
        from rclpy.action import ActionServer, CancelResponse, GoalResponse
        from rclpy.callback_groups import ReentrantCallbackGroup
        from rclpy.executors import MultiThreadedExecutor
        from rclpy.qos import qos_profile_sensor_data
        from sensor_msgs.msg import BatteryState, CompressedImage, Temperature
        from std_msgs.msg import Bool

        self.messages = dict(Odometry=Odometry, Pose=PoseWithCovarianceStamped, BatteryState=BatteryState,
                             CompressedImage=CompressedImage, Temperature=Temperature, Bool=Bool, Nav=NavigateToPose)
        self.node = rclpy.create_node("pretend_robot")
        self.lock = threading.Lock()
        self.x = self.y = self.yaw = 0.0
        self.speed = self.turning = 0.0
        self.heard = 0.0
        self.told = []  # (when, linear, angular)
        self.goals = []
        self.canceled = 0
        self.nav_seconds = nav_seconds
        self.picture = jpeg((220, 30, 30))
        kind = TwistStamped if stamped else Twist
        self.node.create_subscription(kind, cmd_vel, lambda message: self._told(message.twist if stamped else message), 10)
        self.odom = self.node.create_publisher(Odometry, "/odom", 10)
        self.pose = self.node.create_publisher(PoseWithCovarianceStamped, "/amcl_pose", 10)
        self.battery = self.node.create_publisher(BatteryState, "/battery_state", 10)
        self.temperature = self.node.create_publisher(Temperature, "/temperature", 10)
        self.bumper = self.node.create_publisher(Bool, "/bumper", 10)
        self.camera = self.node.create_publisher(CompressedImage, "/camera/image_raw/compressed", qos_profile_sensor_data)
        self.node.create_timer(0.02, self._drive)
        self.node.create_timer(0.5, self._slow)
        self.node.create_timer(0.2, self._frame)
        group = ReentrantCallbackGroup()
        self.nav = ActionServer(self.node, NavigateToPose, "navigate_to_pose", execute_callback=self._navigate,
                                goal_callback=lambda goal: GoalResponse.ACCEPT,
                                cancel_callback=lambda handle: CancelResponse.ACCEPT, callback_group=group)
        self.executor = MultiThreadedExecutor(num_threads=4)
        self.executor.add_node(self.node)
        threading.Thread(target=self._spin, daemon=True).start()

    def _spin(self):
        try:
            self.executor.spin()
        except Exception:
            pass

    def _told(self, twist):
        with self.lock:
            self.speed, self.turning, self.heard = twist.linear.x, twist.angular.z, time.monotonic()
            self.told.append((self.heard, twist.linear.x, twist.angular.z))

    def _drive(self):
        now = time.monotonic()
        with self.lock:
            if now - self.heard > 0.5:  # a driver's own timeout
                self.speed = self.turning = 0.0
            self.yaw = turned_by(self.yaw + self.turning * 0.02)
            self.x += self.speed * math.cos(self.yaw) * 0.02
            self.y += self.speed * math.sin(self.yaw) * 0.02
            x, y, yaw = self.x, self.y, self.yaw
        odom = self.messages["Odometry"]()
        odom.header.frame_id, odom.child_frame_id = "odom", "base_link"
        odom.pose.pose.position.x, odom.pose.pose.position.y = x, y
        odom.pose.pose.orientation.z, odom.pose.pose.orientation.w = math.sin(yaw / 2), math.cos(yaw / 2)
        odom.twist.twist.linear.x = self.speed
        self.odom.publish(odom)

    def _slow(self):
        battery = self.messages["BatteryState"]()
        battery.percentage, battery.voltage, battery.power_supply_status = 0.76, 12.2, 2
        self.battery.publish(battery)
        temperature = self.messages["Temperature"]()
        temperature.temperature = 21.46
        self.temperature.publish(temperature)
        pose = self.messages["Pose"]()
        pose.header.frame_id = "map"
        with self.lock:
            pose.pose.pose.position.x, pose.pose.pose.position.y = self.x, self.y
        self.pose.publish(pose)

    def _frame(self):
        frame = self.messages["CompressedImage"]()
        frame.format = "jpeg"
        frame.data = self.picture
        self.camera.publish(frame)

    def press(self, pressed):
        message = self.messages["Bool"]()
        message.data = pressed
        self.bumper.publish(message)

    def _navigate(self, handle):
        target = handle.request.pose.pose
        with self.lock:
            self.goals.append((target.position.x, target.position.y, 2 * math.atan2(target.orientation.z, target.orientation.w)))
        deadline = time.monotonic() + self.nav_seconds
        while time.monotonic() < deadline:
            if handle.is_cancel_requested:
                handle.canceled()
                with self.lock:
                    self.canceled += 1
                return self.messages["Nav"].Result()
            time.sleep(0.05)
        with self.lock:
            self.x, self.y = target.position.x, target.position.y
        handle.succeed()
        return self.messages["Nav"].Result()

    def where(self):
        with self.lock:
            return self.x, self.y, self.yaw

    def stop(self):
        self.executor.shutdown()
        self.node.destroy_node()


def setUpModule():
    if rclpy:
        rclpy.init()


def tearDownModule():
    if rclpy:
        rclpy.shutdown()


@needs_ros
class RosLiveTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.inbox = Inbox(self.line)
        self.folder = tempfile.mkdtemp()
        self.programs = []
        self.robot = None

    def tearDown(self):
        for program in self.programs:
            program.stop()
        if self.robot:
            self.robot.stop()
        self.line.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def bridge(self, *args):
        program = Program(["ros", "--code", "K7Q-29F", "--line", self.line.url, "--name", "Rover",
                           "--key-file", os.path.join(self.folder, "rover.key"), "--wait", "8", *args])
        self.programs.append(program)
        return self.inbox.hello()

    def test_a_ros_robot_end_to_end(self):
        self.robot = PretendRobot()
        hello = self.bridge("--not-risky", "--turn-speed", "1.2", "--camera", "/camera/image_raw/compressed",
                            "--photo-every", "0.5", "--event", "bumped", "/bumper", "--reading", "temperature", "/temperature",
                            "--nav2", "--place", "kitchen", "1.5", "0", "--place", "door", "0", "0", "180")
        commands = {c["name"]: c for c in hello["commands"]}
        self.assertEqual(sorted(commands), ["go", "go_to", "snap", "turn"])
        self.assertIs(commands["go"]["risky"], False, "--not-risky: the maker says")
        self.assertEqual(sorted(r["name"] for r in hello["readings"]),
                         ["battery", "battery_voltage", "charging", "place", "temperature"])
        self.inbox.reading("battery", 76)
        self.inbox.reading("temperature", 21.5)
        self.inbox.wait(lambda m: isinstance(m, tuple) and m[0] == "photo", "a photo from the camera")

        do(self.line, "cmd-1", "go", meters=0.4, speed=0.3)
        done = self.inbox.done("cmd-1")
        self.assertTrue(done["ok"], done)
        self.assertTrue(done["v"].startswith("went "), done)
        self.assertAlmostEqual(self.robot.where()[0], 0.4, delta=0.06)

        do(self.line, "cmd-2", "turn", degrees=90)
        self.assertTrue(self.inbox.done("cmd-2")["ok"])
        self.assertAlmostEqual(math.degrees(self.robot.where()[2]), -90, delta=10)

        self.robot.press(True)
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "e" and m["n"] == "bumped", "the bump")

        do(self.line, "cmd-3", "go_to", place="Kitchen")
        self.assertEqual(self.inbox.done("cmd-3").get("v"), "at kitchen")
        x, y, yaw = self.robot.goals[0]
        self.assertEqual((round(x, 2), round(y, 2)), (1.5, 0.0))
        self.inbox.reading("place", "kitchen")

        do(self.line, "cmd-4", "go_to", place="door")
        while not self.robot.goals[1:]:
            time.sleep(0.05)
        time.sleep(0.3)
        self.line.send({"t": "stop", "by": "Maya"})
        self.assertEqual(self.inbox.done("cmd-4")["err"], "stopped")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.robot.canceled:
            time.sleep(0.05)
        self.assertEqual(self.robot.canceled, 1, "Stop canceled Nav2's goal")

    def test_twist_stamped_and_stop(self):
        self.robot = PretendRobot(cmd_vel="/cmd_vel_stamped", stamped=True)
        self.bridge("--cmd-vel", "/cmd_vel_stamped", "--not-risky")
        do(self.line, "cmd-1", "go", meters=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self.robot.where()[0] < 0.1:
            time.sleep(0.05)
        self.assertGreater(self.robot.where()[0], 0.1, "it drives on TwistStamped")
        stopped = time.monotonic()
        self.line.send({"t": "stop", "by": "Maya"})
        self.assertEqual(self.inbox.done("cmd-1")["err"], "stopped")
        time.sleep(0.3)
        after = [(linear, angular) for at, linear, angular in self.robot.told if at >= stopped]
        self.assertTrue(after and after[-1] == (0.0, 0.0), after[-5:])
        x = self.robot.where()[0]
        time.sleep(0.5)
        self.assertAlmostEqual(self.robot.where()[0], x, delta=0.005, msg="still")

    def test_turtlesim(self):
        node_exe = shutil.which("turtlesim_node") or next(
            (os.path.join(prefix, "lib", "turtlesim", name) for prefix in os.environ.get("AMENT_PREFIX_PATH", "").split(os.pathsep)
             for name in ("turtlesim_node.exe", "turtlesim_node") if prefix and os.path.exists(os.path.join(prefix, "lib", "turtlesim", name))),
            None)
        if not node_exe:
            self.skipTest("turtlesim isn't installed")
        import subprocess

        from turtlesim.msg import Pose

        turtle = subprocess.Popen([node_exe], env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        poses = []
        watcher = rclpy.create_node("turtle_watcher")
        watcher.create_subscription(Pose, "/turtle1/pose", poses.append, 10)
        from rclpy.executors import SingleThreadedExecutor

        executor = SingleThreadedExecutor()
        executor.add_node(watcher)
        threading.Thread(target=executor.spin, daemon=True).start()
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not poses:
                time.sleep(0.1)
            self.assertTrue(poses, "turtlesim publishes its turtle's pose")
            start = poses[-1]
            hello = self.bridge("--cmd-vel", "/turtle1/cmd_vel", "--odom", "", "--battery", "", "--not-risky",
                                "--max-speed", "1", "--turn-speed", "1")
            self.assertEqual(sorted(c["name"] for c in hello["commands"]), ["go", "turn"])
            do(self.line, "cmd-1", "go", meters=1, speed=0.5)
            self.assertIn("no odometry", self.inbox.done("cmd-1")["v"])
            time.sleep(0.3)
            moved = poses[-1]
            self.assertAlmostEqual(math.hypot(moved.x - start.x, moved.y - start.y), 1.0, delta=0.15)
            do(self.line, "cmd-2", "turn", degrees=-90)  # to the left
            self.inbox.done("cmd-2")
            time.sleep(0.3)
            self.assertAlmostEqual(math.degrees(turned_by(poses[-1].theta - moved.theta)), 90, delta=12)
        finally:
            executor.shutdown()
            watcher.destroy_node()
            turtle.kill()
            turtle.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
