"""The maker's tools: chrysty start, check, recipe, find, and chrysty.toml (devices/python/README.md, "From pip install").

Everything runs on this computer: `chrysty check` talks to its own line on 127.0.0.1, devices run as real processes.
"""

import argparse
import contextlib
import importlib
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from chrysty import config as cfg  # noqa: E402
from chrysty import check, find, recipe, start  # noqa: E402
from chrysty.__main__ import MODES, main as chrysty_main  # noqa: E402
from chrysty.localline import LocalLine  # noqa: E402


@contextlib.contextmanager
def folder():
    old = os.getcwd()
    with tempfile.TemporaryDirectory() as where:
        os.chdir(where)
        try:
            yield where
        finally:
            os.chdir(old)


def quiet(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args)
    return result, out.getvalue()


class ConfigTest(unittest.TestCase):
    def test_round_trip_keeps_every_flag_and_never_a_code(self):
        settings = {"name": "Saras \"2\"", "about": "Robot car, ünïcode", "bridge": "mcp",
                    "args": ["--run", "python3 C:\\robots\\server.py --fast", "--code", "K7Q-29F", "--stop", "stop",
                             "--line=http://x", "--key-file", "k.key"]}
        with folder() as where:
            path = cfg.write(settings, where)
            loaded = cfg.load(path)
        self.assertEqual(loaded["name"], settings["name"])
        self.assertEqual(loaded["about"], settings["about"])
        self.assertEqual(loaded["args"], ["--run", "python3 C:\\robots\\server.py --fast", "--stop", "stop"])

    def test_the_reader_without_tomllib_reads_the_same(self):
        text = cfg.dump({"name": "Bolt", "bridge": "ros", "args": ["--place", "kitchen", "2.5", "1", "--cmd-vel", ""]},
                        notes=["[x] /cmd_vel: drives it"])
        saved = sys.modules.get("tomllib")
        sys.modules["tomllib"] = None  # as on Python 3.8 to 3.10
        try:
            with folder() as where:
                with open(os.path.join(where, cfg.FILE), "w", encoding="utf-8") as handle:
                    handle.write(text + "extra = 3 # a comment\nflag = true\nlist = ['a', \"b,c\"]\n")
                loaded = cfg.load(os.path.join(where, cfg.FILE))
        finally:
            if saved is None:
                del sys.modules["tomllib"]
            else:
                sys.modules["tomllib"] = saved
        self.assertEqual(loaded["args"], ["--place", "kitchen", "2.5", "1", "--cmd-vel", ""])
        self.assertEqual(loaded["extra"], 3)
        self.assertIs(loaded["flag"], True)
        self.assertEqual(loaded["list"], ["a", "b,c"])

    def test_an_unknown_bridge_is_refused(self):
        with folder() as where:
            with open(cfg.FILE, "w", encoding="utf-8") as handle:
                handle.write('bridge = "teleport"\n')
            with self.assertRaises(ValueError):
                cfg.load(os.path.join(where, cfg.FILE))

    def test_the_command_a_file_runs(self):
        bridge = cfg.command({"name": "Front door", "about": "Porch camera", "bridge": "camera", "args": ["http://cam/snap.jpg"]})
        self.assertEqual(bridge[1:], ["-m", "chrysty", "camera", "http://cam/snap.jpg", "--name", "Front door", "--about", "Porch camera"])
        own = cfg.command({"name": "Feeder", "bridge": "program", "program": "python3 feeder.py --fast"})
        self.assertEqual(own, ["python3", "feeder.py", "--fast"])


    # Review 2026-12-16.
    def test_an_address_s_password_never_goes_in_the_file(self):
        settings = {"name": "Porch", "bridge": "camera", "args": ["http://admin:s3cr%40t@cam.local/snap.jpg"]}
        with folder() as where:
            path = cfg.write(settings, where)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            self.assertEqual(cfg.load(path)["args"], ["http://admin@cam.local/snap.jpg"])
        self.assertNotIn("s3cr", text)
        self.assertEqual(cfg.without_passwords(settings["args"])[1], ["s3cr@t"])
        self.assertEqual(cfg.without_passwords(["npx srv --db postgres://bob:pw@db:5432/x"])[0], ["npx srv --db postgres://bob@db:5432/x"])
        self.assertEqual(cfg.shown(["camera", "rtsp://u:p@10.0.0.5/live"]), "camera rtsp://u:•••@10.0.0.5/live")
        self.assertEqual(cfg.with_password("http://admin@cam.local/snap.jpg", "s3cr@t"), "http://admin:s3cr%40t@cam.local/snap.jpg")
        self.assertEqual(cfg.with_password("http://a:b@cam/x", "other"), "http://a:b@cam/x", "its own password stays")
        self.assertEqual(cfg.with_password("http://cam/x", "pw"), "http://cam/x", "no user name: nothing to add")

    def test_a_file_s_code_line_or_key_is_never_used(self):
        settings = {"name": "Porch", "bridge": "camera",
                    "args": ["http://cam/x", "--line", "https://line.chrysty.dev", "--key-file", "real.key", "--code=K7Q-29F"]}
        self.assertEqual(cfg.private_flags(settings["args"]), ["--code", "--key-file", "--line"])
        command = cfg.command(settings)
        for flag in ("--line", "--key-file", "real.key", "--code=K7Q-29F"):
            self.assertNotIn(flag, command)

    def test_a_board_says_its_own_name_and_every_other_bridge_takes_the_file_s(self):
        self.assertNotIn("--name", cfg.command({"name": "Board", "bridge": "usb", "args": ["--port", "COM5"]}))
        for bridge in cfg.BRIDGES:
            if bridge in cfg.NAMES_ITSELF:
                continue
            command = cfg.command({"name": "Thing", "about": "A thing", "bridge": bridge, "args": []})
            try:
                module = importlib.import_module(f"chrysty.{bridge}")
            except ImportError as error:  # an optional library this computer doesn't have
                self.skipTest(f"{bridge}: {error}")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                module.main(["--help"])
            for flag in ("--name", "--about"):
                if flag in command:
                    self.assertIn(flag, out.getvalue(), f"{bridge} is given {flag}: its own flags must have it")

    def test_neither_a_bridge_nor_a_program_is_said_plainly(self):
        with self.assertRaises(ValueError):
            cfg.command({"name": "Nothing"})
        with self.assertRaises(ValueError):
            cfg.command({"bridge": "program", "name": "Empty"})

    def test_a_quoted_path_reaches_the_program_once(self):
        self.assertEqual(cfg.split_program('"C:\\Program Files\\Python\\python.exe" robot.py --fast', windows=True),
                         ["C:\\Program Files\\Python\\python.exe", "robot.py", "--fast"])
        self.assertEqual(cfg.split_program("'/opt/my robot/run' --fast", windows=False), ["/opt/my robot/run", "--fast"])


class SimConfigTest(unittest.TestCase):
    def test_the_sim_from_chrysty_toml(self):
        command = cfg.command({"bridge": "sim", "name": "Sim home", "about": "x", "args": ["--only", "rover"]})
        self.assertEqual(command[1:], ["-m", "chrysty", "sim", "--only", "rover"], "no --name or --about for the sim")
        from chrysty import sim
        with self.assertRaises(SystemExit):  # what start would have run before: refused at once
            with unittest.mock.patch("sys.stderr", io.StringIO()):
                sim.main(["--name", "Sim home"])


class MainTest(unittest.TestCase):
    def test_every_mode_is_a_module_with_main(self):
        import importlib
        for mode in MODES:
            module = importlib.import_module(f"chrysty.{mode}")
            self.assertTrue(callable(getattr(module, "main", None)), mode)

    def test_no_mode_shows_the_help(self):
        code, out = quiet(chrysty_main, [])
        self.assertEqual(code, 2)
        self.assertIn("chrysty start", out)
        code, out = quiet(chrysty_main, ["--version"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("chrysty "))


class RecipeTest(unittest.TestCase):
    def test_it_writes_the_recipe_once(self):
        with folder():
            code, out = quiet(recipe.main, [])
            self.assertEqual(code, 0)
            self.assertIn("Read CHRYSTY.md", out)
            with open("CHRYSTY.md", encoding="utf-8") as handle:
                text = handle.read()
            self.assertIn("chrysty check", text)
            self.assertIn("`go_to`", text)
            self.assertIsInstance(recipe.main([]), str)  # never over one already there
            self.assertEqual(quiet(recipe.main, ["--force"])[0], 0)

    def test_the_recipe_names_only_calls_the_library_has(self):
        from chrysty import Device
        text = recipe.text()
        for call in ("command", "on_stop", "declare_reading", "declare_event", "reading", "readings", "event", "photo",
                     "queue_photo", "moving", "run", "close"):
            self.assertIn(f"device.{call}" if call != "on_stop" else "@device.on_stop", text)
            self.assertTrue(hasattr(Device, call), call)


class StartTest(unittest.TestCase):
    def test_it_finds_mcp_servers_a_coding_agent_set_up(self):
        with folder() as where:
            with open(".mcp.json", "w", encoding="utf-8") as handle:
                json.dump({"mcpServers": {
                    "saras": {"command": "python3", "args": ["servers/robot server.py"], "env": {"ROBOT_TOKEN": "x"}},
                    "arm": {"url": "http://arm.local:8000/mcp"},
                }}, handle)
            found = start.mcp_servers(where)
        by_name = {item["name"]: item for item in found}
        self.assertEqual(by_name["saras"]["args"][0], "--run")
        self.assertIn("robot server.py", by_name["saras"]["args"][1])
        self.assertEqual(by_name["saras"]["env"], ["ROBOT_TOKEN"])
        self.assertEqual(by_name["arm"]["args"], ["--url", "http://arm.local:8000/mcp"])

    def test_with_nobody_to_answer_it_says_what_to_do(self):
        with folder(), unittest.mock.patch.object(sys, "stdin", io.StringIO("")):
            answer = start.main([])
        self.assertIsInstance(answer, str)
        self.assertIn("chrysty recipe", answer)

    def test_a_file_already_here_is_used_as_it_is(self):
        with folder():
            cfg.write({"name": "Bolt", "bridge": "pretend", "args": ["--every", "0"]})
            self.assertEqual(start.main(["--write-only"]), 0)


    # Review 2026-12-16.
    def answering(self, *answers):
        class Person(io.StringIO):
            def isatty(self):
                return True
        return contextlib.ExitStack(), Person("".join(answer + "\n" for answer in answers))

    def started(self, argv, *answers):
        stack, person = self.answering(*answers)
        with stack:
            stack.enter_context(unittest.mock.patch.object(start, "look_around", return_value=[]))
            stack.enter_context(unittest.mock.patch("sys.stdin", person))
            return quiet(start.main, argv)

    def test_another_file_is_written_where_it_was_named(self):
        program = str(next(index for index, choice in enumerate(start.OTHERS, 1) if choice["bridge"] == "program"))
        with folder():
            result, out = self.started(["--config", "other.toml", "--write-only"], program, "python3 feeder.py", "Feeder", "")
            self.assertEqual(result, 0, out)
            self.assertTrue(os.path.exists("other.toml"))
            self.assertFalse(os.path.exists(cfg.FILE))
            self.assertEqual(cfg.load("other.toml")["program"], "python3 feeder.py")

    def test_a_camera_s_password_stays_out_and_the_person_is_told(self):
        camera = str(next(index for index, choice in enumerate(start.OTHERS, 1) if choice["bridge"] == "camera"))
        with folder():
            result, out = self.started(["--write-only"], camera, "http://admin:hunter2@192.168.1.20/snapshot.jpg", "Porch", "")
            self.assertEqual(result, 0, out)
            with open(cfg.FILE, encoding="utf-8") as handle:
                text = handle.read()
        self.assertNotIn("hunter2", text)
        self.assertIn("http://admin@192.168.1.20/snapshot.jpg", text)
        self.assertIn("CAMERA_PASSWORD", out)

    def test_a_program_that_isn_t_there_is_said_plainly(self):
        result, _ = quiet(start.run, {"name": "Feeder", "bridge": "program", "program": "no-such-program-for-chrysty --fast"})
        self.assertIsInstance(result, str)
        self.assertIn("couldn't start 'no-such-program-for-chrysty'", result)
        result, _ = quiet(start.run, {"name": "Nothing"})
        self.assertIn("no bridge (or program)", result)


class FindTest(unittest.TestCase):
    TWIST, ODOM = "geometry_msgs/msg/Twist", "nav_msgs/msg/Odometry"

    def test_it_drafts_the_robot_s_flags_and_lists_the_rest_to_tick(self):
        topics = {
            "/cmd_vel": ((self.TWIST,), 0, 1),
            "/turtlebot/cmd_vel": ((self.TWIST,), 0, 1),
            "/odom": ((self.ODOM,), 1, 0),
            "/battery_state": (("sensor_msgs/msg/BatteryState",), 1, 0),
            "/camera/image_raw/compressed": (("sensor_msgs/msg/CompressedImage",), 1, 0),
            "/amcl_pose": (("geometry_msgs/msg/PoseWithCovarianceStamped",), 1, 0),
            "/scan": (("sensor_msgs/msg/LaserScan",), 1, 0),
            "/detections": (("vision_msgs/msg/Detection2DArray",), 1, 0),
        }
        actions = {"/navigate_to_pose": ("nav2_msgs/action/NavigateToPose",),
                   "/dock_robot": ("opennav_docking_msgs/action/DockRobot",)}
        args, notes = find.draft(topics, actions)
        pairs = dict(zip(args[::2], args[1::2]))
        self.assertEqual(pairs["--cmd-vel"], "/cmd_vel")
        self.assertEqual(pairs["--odom"], "/odom")
        self.assertEqual(pairs["--camera"], "/camera/image_raw/compressed")
        self.assertEqual(pairs["--nav2"], "navigate_to_pose")
        self.assertNotIn("--dock", pairs)  # its dock's id is the maker's
        self.assertTrue(any("--dock dock_robot --dock-id" in note for note in notes))
        self.assertNotIn("--detections", pairs)  # a choice to tick, not taken by itself
        self.assertTrue(any(note.startswith("[ ] /turtlebot/cmd_vel") for note in notes))
        self.assertTrue(any(note.startswith("[ ] /detections") for note in notes))
        self.assertTrue(any("your places" in note for note in notes))

    def test_a_graph_with_nothing_to_drive_turns_moves_off(self):
        args, notes = find.draft({"/chatter": (("std_msgs/msg/String",), 1, 0)}, {})
        pairs = dict(zip(args[::2], args[1::2]))
        self.assertEqual(pairs["--cmd-vel"], "")
        self.assertEqual(pairs["--odom"], "")


def checked(*command, moving=None, args="{}", wait=30.0):
    lines = []
    report = check.run_check(argparse.Namespace(command=["--", *command], config=None, listen=None, moving=moving,
                                                args=args, wait=wait), out=lines.append)
    return report, "\n".join(lines)


class CheckTest(unittest.TestCase):
    def test_a_good_device_is_ready(self):
        report, text = checked(sys.executable, "-m", "chrysty", "pretend", "--name", "Bolt", "--every", "0")
        self.assertEqual(report.fixes, 0, text)
        self.assertIn("pings the line", text)
        self.assertIn("snap's photo", text)
        self.assertIn("still on the line", text)
        self.assertIn("came back", text)
        self.assertIn("snap: not marked risky", text)  # a tip, not a fix

    def test_the_two_second_stop(self):
        report, text = checked(sys.executable, "-m", "chrysty", "pretend", "--name", "Bolt", "--every", "0",
                               moving="go", args='{"room": "kitchen", "seconds": 8}')
        self.assertEqual(report.fixes, 0, text)
        self.assertIn("not moving (watch that", text)

    def test_a_device_that_breaks_a_rule_is_told_what_to_fix(self):
        with tempfile.TemporaryDirectory() as where:
            program = os.path.join(where, "bad.py")
            with open(program, "w", encoding="utf-8") as handle:
                handle.write(f"import sys\nsys.path.insert(0, {ROOT!r})\nfrom chrysty import Device\n"
                             "d = Device(name='Bad')\n"
                             "@d.command('snap', about='Photo', risky=False)\n"  # a shared name that says it moves
                             "def snap():\n    return 'ok'\n"
                             "@d.command('go_to', about='Go', risky=False)\n"  # a shared name without its place
                             "def go_to(room):\n    return 'ok'\n"
                             "d.run()\n")
            report, text = checked(sys.executable, program)
        self.assertGreaterEqual(report.fixes, 2, text)
        self.assertIn("snap is a shared name: moves must be false", text)
        self.assertIn("go_to is a shared name: it takes place", text)

    def test_a_program_that_never_says_hello(self):
        report, text = checked(sys.executable, "-c", "import time; print('starting'); time.sleep(30)", wait=2.0)
        self.assertEqual(report.fixes, 1, text)
        self.assertIn("no hello within 2 s", text)


class FileCheckTest(unittest.TestCase):
    # Review 2026-12-16: a file's code, line, key or password is told; none of them is used.
    def test_what_never_goes_in_the_file_is_told_and_left_out(self):
        with folder() as where:
            path = os.path.join(where, cfg.FILE)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('name = "Porch"\nbridge = "camera"\n'
                             'args = ["http://admin:hunter2@127.0.0.1:9/x", "--line", "https://line.chrysty.dev", "--code", "K7Q-29F"]\n')
            lines = []
            report = check.Report(out=lines.append)
            command, _ = check._program(argparse.Namespace(command=None, config=path), report)
        self.assertEqual(report.fixes, 2, report.lines)
        said = "\n".join(lines)
        self.assertIn("--code, --line never go in the file", said)
        self.assertIn("CAMERA_PASSWORD", said)
        self.assertNotIn("--line", command)
        self.assertNotIn("--code", command)


class LocalLineTest(unittest.TestCase):
    def upgrade(self, line, origin=None):
        with socket.create_connection(("127.0.0.1", line.port), timeout=5) as conn:
            conn.sendall(("GET /v1/line HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
                          f"Sec-WebSocket-Protocol: chrysty.v1, key.cdk1.{'a' * 32}.{'b' * 43}\r\n"
                          + (f"Origin: {origin}\r\n" if origin else "") + "\r\n").encode())
            return conn.recv(200).decode(errors="replace").split("\r\n", 1)[0]

    def test_a_website_s_page_never_opens_the_line(self):
        line = LocalLine()
        try:
            self.assertIn(" 403 ", self.upgrade(line, "https://example.com"))
            self.assertIn(" 101 ", self.upgrade(line, "http://127.0.0.1:8090"), "chrysty sim's own view")
            self.assertIn(" 101 ", self.upgrade(line), "a device sends no Origin")
        finally:
            line.stop()

    def test_pairing_gives_a_key_that_opens_the_line(self):
        from chrysty.device import load_or_pair
        line = LocalLine()
        try:
            with tempfile.TemporaryDirectory() as where:
                key = load_or_pair(line.url, os.path.join(where, "a.key"), "ANY-ONE", "A", log=lambda text: None)
            self.assertTrue(key.startswith("cdk1."))
            self.assertIn(key, line.keys)
            self.assertEqual(line.next("paired", 2)["name"], "A")
        finally:
            line.stop()


if __name__ == "__main__":
    unittest.main()
