"""chrysty sim: the simulated home, its devices on lines on this computer, its view, and the rover as an MCP server.

Nothing reaches chrysty: each device talks to a LocalLine on 127.0.0.1, as `chrysty sim --local` does.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from chrysty import check, protocol as p  # noqa: E402
from chrysty.device import Device  # noqa: E402
from chrysty.localline import LocalLine  # noqa: E402
from chrysty.sim import DEVICES, PLACES, Sim, World, serve_view, _Console  # noqa: E402


def events(world):
    out = [(who, name, data) for who, name, data, _ in world.events]
    world.events.clear()
    return out


class WorldTest(unittest.TestCase):
    def test_the_rover_drives_arrives_and_docks(self):
        world = World(seed=1, story=False)
        world.drive("kitchen")
        for _ in range(200):
            world.step(0.1)
        self.assertEqual((world.rover["x"], world.rover["y"]), PLACES["kitchen"])
        self.assertIn(("rover", "arrived", {"place": "kitchen"}), events(world))
        self.assertLess(world.rover["battery"], 86)
        world.drive("dock")
        for _ in range(200):
            world.step(0.1)
        self.assertTrue(world.rover["docked"])
        self.assertIn(("rover", "docked", {}), events(world))

    def test_a_sock_gets_it_stuck_until_picked_up(self):
        world = World(seed=1, story=False)
        world.play("sock", "hallway")
        world.drive("hallway")
        for _ in range(200):
            world.step(0.1)
        self.assertTrue(world.rover["stuck"])
        happened = events(world)
        self.assertIn("stuck", [name for _, name, _ in happened])
        with self.assertRaises(RuntimeError):
            world.drive("kitchen")
        world.play("pickup")
        world.drive("kitchen")  # free again

    def test_the_cat_eats_and_the_rover_sees_it(self):
        world = World(seed=1, story=False)
        world.feeder["bowl"] = 40
        world.play("hungry")
        world.play("cat", "kitchen")
        world.step(0.1)
        self.assertIn(("feeder", "cat_ate", {"grams": 25}), events(world))
        world.drive("kitchen")
        for _ in range(200):
            world.step(0.1)
        self.assertIn(("rover", "seen_cat", {"room": "kitchen"}), events(world))
        photo, room, cat_here = world.rover_photo()
        self.assertEqual(p.photo_type(photo), "image/png")
        self.assertEqual((room, cat_here), ("kitchen", True))

    def test_the_fridge_left_open_and_too_warm(self):
        world = World(seed=1, story=False)
        world.play("fridge", "open")
        for _ in range(500):
            world.step(1)
        names = [name for _, name, _ in events(world)]
        self.assertEqual(names.count("door_left_open"), 1)
        self.assertEqual(names.count("too_warm"), 1)

    def test_the_story_plays_by_itself(self):
        world = World(seed=7, story=True, clock="18:00")
        for _ in range(4 * 3600):
            world.step(1)
        names = {name for _, name, _ in events(world)}
        self.assertIn("doorbell", names)
        self.assertEqual(world.clock(), "22:00")
        self.assertTrue(world.night())

    def test_nothing_to_play_is_refused(self):
        with self.assertRaises(ValueError):
            World(story=False).play("teleport")


class SimOnLocalLinesTest(unittest.TestCase):
    """Every device of the home on its own line on this computer, as chrysty's line would drive them."""

    def setUp(self):
        self.keys = tempfile.TemporaryDirectory()
        self.world = World(speed=20, seed=2, story=False)
        self.consoles = {name: _Console(name, LocalLine()) for name in DEVICES}
        devices = {name: Device(code="SIM-LOC", name=name.title(), line=self.consoles[name].line.url,
                                key_file=os.path.join(self.keys.name, f"sim-{name}.key"), log=lambda text: None)
                   for name in DEVICES}
        self.seen = []
        self.sim = Sim(self.world, devices).start()
        for name, device in devices.items():
            self.assertTrue(device.connected.wait(10), name)

    def tearDown(self):
        self.sim.close()
        for console in self.consoles.values():
            console.line.stop()
        self.keys.cleanup()

    def do(self, device, name, args=None, timeout=20):
        """The command's answer; every other message heard meanwhile is kept in self.seen."""
        line = self.consoles[device].line
        line.send({"t": "do", "id": f"t-{name}-{time.monotonic()}", "name": name, "args": args or {}, "limit": 60, "by": "test"})
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            message = line.next(None, 0.5)
            if message and message.get("t") == "done":
                return message
            if message:
                self.seen.append(message)
        self.fail(f"{device}.{name}: no answer")

    def hello(self, device):
        return [item for item in list(self.consoles[device].line.received.queue) if item[1].get("t") == "hello"][0][1]

    def test_their_hellos_follow_the_shared_names(self):
        report = check.Report(out=lambda text: None)
        for name in DEVICES:
            check.check_hello(self.hello(name), report)
        self.assertEqual(report.fixes, 0, report.lines)
        rover = {command["name"]: command for command in self.hello("rover")["commands"]}
        self.assertEqual(set(rover), {"go_to", "dock", "snap", "say"})
        self.assertEqual(rover["go_to"]["args"], ["place"])
        self.assertIs(rover["say"]["moves"], False)
        home = {command["name"]: command for command in self.hello("home")["commands"]}
        self.assertIs(home["unlock_door"]["risky"], True)

    def test_go_to_arrives_and_tells(self):
        done = self.do("rover", "go_to", {"place": "kitchen"})
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["v"], "arrived: kitchen")
        line = self.consoles["rover"].line
        seen = self.seen
        end = time.monotonic() + 5
        while time.monotonic() < end and not any(item.get("n") == "arrived" for item in seen):
            message = line.next(None, 0.3)
            if message:
                seen.append(message)
        self.assertTrue(any(item.get("t") == "e" and item.get("n") == "arrived" and item.get("d", {}).get("place") == "kitchen"
                            for item in seen), seen)

    def test_a_place_it_doesnt_know_is_refused(self):
        done = self.do("rover", "go_to", {"place": "garage"})
        self.assertFalse(done["ok"])
        self.assertIn("no place named garage", done["err"])

    def test_snap_sends_a_photo(self):
        line = self.consoles["fridge"].line
        line.drain()
        done = self.do("fridge", "snap")
        self.assertTrue(done["ok"], done)
        self.assertIsNotNone(line.next("photo", 5))

    def test_stop_stops_the_rover(self):
        self.world.speed = 1  # a long drive
        line = self.consoles["rover"].line
        line.send({"t": "do", "id": "long", "name": "go_to", "args": {"place": "front_door"}, "limit": 60, "by": "test"})
        self.assertIsNotNone(line.next("ack", 5))
        time.sleep(0.5)
        line.send({"t": "stop", "by": "test"})
        done = line.next("done", 5)
        self.assertEqual((done["ok"], done.get("err")), (False, "stopped"), done)
        self.assertIsNone(self.world.rover["target"])

    def test_the_unlock_and_the_lights(self):
        self.assertEqual(self.do("home", "set_light", {"room": "all", "on": True})["v"], "all: on")
        self.assertTrue(all(self.world.home["lights"].values()))
        self.assertEqual(self.do("home", "unlock_door")["v"], "unlocked")
        self.assertFalse(self.world.home["locked"])

    def test_the_view_shows_and_plays(self):
        view = serve_view(self.sim, 0, self.consoles)
        try:
            base = f"http://127.0.0.1:{view.server_port}"
            page = urllib.request.urlopen(base + "/").read().decode()
            self.assertIn("chrysty sim", page)
            self.assertIn("const LOCAL = true", page)
            state = json.loads(urllib.request.urlopen(base + "/state").read())
            self.assertEqual(set(state["devices"]), set(DEVICES))
            request = urllib.request.Request(base + "/play", data=json.dumps({"what": "doorbell"}).encode(), method="POST",
                                             headers={"Content-Type": "application/json"})
            self.assertEqual(json.loads(urllib.request.urlopen(request).read()), {"ok": True})
            other = urllib.request.Request(base + "/play", data=b'{"what": "doorbell"}', method="POST",
                                           headers={"Origin": "https://example.com"})
            with self.assertRaises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(other)
            self.assertEqual(refused.exception.code, 403)
            photo = urllib.request.urlopen(base + "/photo/rover").read()
            self.assertEqual(p.photo_type(photo), "image/png")
            # As the page asks it, a new picture each time (review 2026-12-16: it was a 404).
            photo = urllib.request.urlopen(base + "/photo/rover?1765900000000").read()
            self.assertEqual(p.photo_type(photo), "image/png")
            # A site whose name points at this computer (DNS rebinding) reads nothing.
            rebound = urllib.request.Request(base + "/state", headers={"Host": f"rebind.example:{view.server_port}"})
            with self.assertRaises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(rebound)
            self.assertEqual(refused.exception.code, 403)
        finally:
            view.shutdown()


def checked(*command, moving=None, args="{}"):
    lines = []
    report = check.run_check(argparse.Namespace(command=["--", *command], config=None, listen=None, moving=moving,
                                                args=args, wait=30.0), out=lines.append)
    return report, "\n".join(lines)


class SimPassesTheCheckTest(unittest.TestCase):
    def test_the_rover_passes_chrysty_check_with_its_two_second_stop(self):
        report, text = checked(sys.executable, "-m", "chrysty", "sim", "--only", "rover", "--port", "0", "--no-story",
                               moving="go_to", args='{"place": "front_door"}')
        self.assertEqual(report.fixes, 0, text)
        self.assertIn("not moving (watch that", text)

    def test_the_rover_as_an_mcp_server_through_the_mcp_bridge(self):
        server = f'"{sys.executable}" -m chrysty sim --as mcp --speed 2 --no-story'
        report, text = checked(sys.executable, "-m", "chrysty", "mcp", "--run", server, "--stop", "stop_motors",
                               "--name", "Rover", moving="go_to", args='{"place": "front_door"}')
        self.assertEqual(report.fixes, 0, text)
        self.assertIn("snap's photo", text)


class McpServerTest(unittest.TestCase):
    def test_tools_and_a_drive(self):
        process = subprocess.Popen([sys.executable, "-m", "chrysty", "sim", "--as", "mcp", "--speed", "30", "--no-story"],
                                   cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, encoding="utf-8")
        try:
            def ask(ident, method, params=None):
                process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}) + "\n")
                process.stdin.flush()
                while True:
                    answer = json.loads(process.stdout.readline())
                    if answer.get("id") == ident:
                        return answer

            self.assertEqual(ask(1, "initialize", {"protocolVersion": "2025-06-18"})["result"]["protocolVersion"], "2025-06-18")
            tools = {tool["name"] for tool in ask(2, "tools/list")["result"]["tools"]}
            self.assertEqual(tools, {"go_to", "dock", "snap", "say", "battery", "stop_motors"})
            snap = ask(3, "tools/call", {"name": "snap", "arguments": {}})["result"]["content"]
            self.assertEqual(snap[1]["mimeType"], "image/png")
            drive = ask(4, "tools/call", {"name": "go_to", "arguments": {"place": "kitchen"}})["result"]
            self.assertEqual(drive["content"][0]["text"], "arrived: kitchen")
            self.assertTrue(ask(5, "tools/call", {"name": "go_to", "arguments": {"place": "moon"}})["result"]["isError"])
        finally:
            process.stdin.close()
            process.wait(10)


if __name__ == "__main__":
    unittest.main()
