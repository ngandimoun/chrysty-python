"""The Bluetooth bridge (2026-12-15, the device link's step 4) against pretend devices and the pretend line:

    cd mugen/devices/python && py -3 -m unittest -v tests.test_ble

BTHome's own examples (bthome.io/format) read as the format says; Bluetooth's health measurements (heart rate, blood
pressure, weight, body composition, body temperature, blood oxygen) read from the bytes their standards define; units
as asked; and the whole bridge: a fridge thermometer, a back door, a kitchen button, a scale and a cuff become one
device's readings and events, health readings declared as health, a button heard three times told once, a cuff's older
measurement never sent as new.
"""

import asyncio
import importlib.util
import io
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from chrysty import Device, ble  # noqa: E402

from .test_device import FakeLine  # noqa: E402


def hexa(text):
    return bytes.fromhex(text.replace(" ", ""))


def le16(value):
    return int(value).to_bytes(2, "little")


def le32(value):
    return int(value).to_bytes(4, "little")


class BthomeTest(unittest.TestCase):
    def values(self, text):
        return [(n, v, u) for n, v, u, _a in ble.bthome(hexa(text))["values"]]

    def test_the_formats_own_examples(self):
        self.assertEqual(self.values("40 02 C4 09 03 BF 13"), [("temperature", 25.0, "°C"), ("humidity", 50.55, "%")])
        self.assertEqual(self.values("40 02 CA 09"), [("temperature", 25.06, "°C")])
        self.assertEqual(self.values("40 01 61"), [("battery", 97, "%")])
        self.assertEqual(self.values("40 15 01"), [("battery_low", True, "")])
        self.assertEqual(self.values("40 5D 02 EA"), [("current", -5.63, "A")])
        self.assertEqual(self.values("40 53 0C 48656C6C6F20576F726C6421"), [("text", "Hello World!", "")])
        self.assertEqual(self.values("40 54 0C 48656C6C6F20576F726C6421"), [], "raw bytes are no reading")
        self.assertEqual(self.values("40 50 5D396164"), [], "a timestamp is no reading")
        self.assertEqual(ble.bthome(hexa("40 F1 00010204"))["firmware"], "4.2.1.0")
        self.assertEqual(ble.bthome(hexa("40 F2 000106"))["firmware"], "6.1.0")

    def test_more_sizes_signs_and_factors(self):
        self.assertEqual(self.values("40 06 3C 1C"), [("weight", 72.28, "kg")])
        self.assertEqual(self.values("40 57 F6"), [("temperature", -10, "°C")])
        self.assertEqual(self.values("40 58 0A"), [("temperature", 3.5, "°C")])
        self.assertEqual(self.values("40 62 40420F00"), [("speed", 1.0, "m/s")])
        self.assertEqual(self.values("40 04 13 8A 01"), [("pressure", 1008.83, "hPa")])
        self.assertEqual(self.values("40 1A 01 2D 00"), [("door_open", True, ""), ("window_open", False, "")])
        self.assertEqual(self.values("40 02 C4 09 02 F4 01"), [("temperature", 25.0, "°C"), ("temperature", 5.0, "°C")])

    def test_packet_number_events_and_their_kinds(self):
        heard = ble.bthome(hexa("44 00 09 3A 00 3A 01"))
        self.assertEqual(heard["packet"], 9)
        self.assertTrue(heard["trigger"])
        self.assertEqual(heard["events"], [("button", {"press": "press", "button": 2})], "button 1 pressed nothing")
        self.assertEqual(heard["kinds"], {"button"})
        self.assertEqual(ble.bthome(hexa("40 3A 00"))["kinds"], {"button"}, "a button's object, nothing pressed")
        self.assertEqual(ble.bthome(hexa("40 3C 02 0A"))["events"], [("dimmer", {"turn": "right", "steps": 10, "dimmer": 1})])
        self.assertEqual(ble.bthome(hexa("40 3B 01 03 05"))["events"], [("command", {"command": "step_up", "args": [5]})])
        self.assertEqual(ble.bthome(hexa("40 3A 81"))["events"], [("button", {"press": "hold_release", "button": 1})])

    def test_what_it_cant_read(self):
        self.assertTrue(ble.bthome(hexa("41 AABBCCDD"))["encrypted"])
        self.assertEqual(ble.bthome(hexa("41 AABBCCDD"))["values"], [])
        with self.assertRaises(ValueError):
            ble.bthome(hexa("20 02 C4 09"))  # version 1
        with self.assertRaises(ValueError):
            ble.bthome(b"")
        unknown = ble.bthome(hexa("40 02 C4 09 E0 01 02"))
        self.assertEqual([v[:2] for v in unknown["values"]], [("temperature", 25.0)], "what came before an unknown id stays")
        self.assertEqual(unknown["stopped"], "object 0xe0")
        cut = ble.bthome(hexa("40 01 61 02 C4"))
        self.assertEqual([v[:2] for v in cut["values"]], [("battery", 97)])
        self.assertEqual(cut["stopped"], "cut short")


class HealthTest(unittest.TestCase):
    def test_numbers_of_the_health_standards(self):
        self.assertEqual(ble.sfloat(0x0078), 120)
        self.assertEqual(ble.sfloat(0xF0A0), 16.0)
        self.assertEqual(ble.sfloat(0x0FFF), -1)
        self.assertIsNone(ble.sfloat(0x07FF))
        self.assertIsNone(ble.sfloat(0x0800))
        self.assertEqual(ble.float32(0xFF00016E), 36.6)
        self.assertEqual(ble.float32(0x00000025), 37)
        self.assertIsNone(ble.float32(0x007FFFFF))

    def test_heart_rate(self):
        self.assertEqual(ble.heart_rate(bytes([0x00, 72])), {"heart_rate": 72})
        self.assertEqual(ble.heart_rate(bytes([0x01]) + le16(300)), {"heart_rate": 300})
        self.assertEqual(ble.heart_rate(bytes([0x06, 80])), {"heart_rate": 80}, "on the skin")
        self.assertEqual(ble.heart_rate(bytes([0x04, 80])), {}, "a strap that knows it isn't on the skin")
        self.assertEqual(ble.heart_rate(bytes([0x18, 70]) + le16(12) + le16(870)), {"heart_rate": 70}, "energy and RR after it")

    def test_blood_pressure(self):
        full = bytes([0x1E]) + le16(120) + le16(80) + le16(93) + le16(2026) + bytes([12, 15, 8, 30, 0]) + le16(64) + bytes([1]) + le16(0)
        got = ble.blood_pressure(full)
        self.assertEqual((got["systolic"], got["diastolic"], got["pulse"], got["user"], got["unit"]), (120, 80, 64, 1, "mmHg"))
        self.assertEqual(got["when"].isoformat(), "2026-12-15T08:30:00")
        kpa = ble.blood_pressure(bytes([0x01]) + le16(0xF0A0) + le16(0xF06B) + le16(0x07FF))
        self.assertEqual((kpa["systolic"], kpa["diastolic"], kpa["mean_pressure"], kpa["unit"]), (16.0, 10.7, None, "kPa"))
        with self.assertRaises(ValueError):
            ble.blood_pressure(bytes([0x00, 0x78]))

    def test_weight_and_body_composition(self):
        self.assertEqual(ble.weight(bytes([0x00]) + le16(14460)), {"unit": "kg", "weight": 72.3, "when": None, "user": None})
        self.assertEqual(ble.weight(bytes([0x01]) + le16(15940))["weight"], 159.4)
        self.assertEqual(ble.weight(bytes([0x00]) + le16(0xFFFF)), {}, "an unsuccessful weighing")
        with_bmi = ble.weight(bytes([0x0C]) + le16(14460) + bytes([2]) + le16(236) + le16(1750))
        self.assertEqual((with_bmi["user"], with_bmi["bmi"]), (2, 23.6))
        body = ble.body_composition(le16(0x0420) + le16(215) + le16(6000) + le16(14460))
        self.assertEqual((body["body_fat"], body["muscle_mass"], body["weight"]), (21.5, 30.0, 72.3))
        self.assertEqual(ble.body_composition(le16(0) + le16(0xFFFF)), {})

    def test_body_temperature_and_oxygen(self):
        self.assertEqual(ble.body_temperature(bytes([0x00]) + le32(0xFF00016E)), {"unit": "°C", "body_temperature": 36.6, "when": None})
        self.assertEqual(ble.body_temperature(bytes([0x01]) + le32(0xFF0003D3))["body_temperature"], 97.9)
        self.assertEqual(ble.oximeter_spot(bytes([0x00]) + le16(98) + le16(64)), {"spo2": 98, "pulse": 64, "when": None})
        self.assertEqual(ble.oximeter_continuous(bytes([0x00]) + le16(97) + le16(71)), {"spo2": 97, "pulse": 71})

    def test_units_as_asked(self):
        self.assertEqual(ble.convert(159.4, "lb", "kg"), 72.3)
        self.assertEqual(ble.convert(72.3, "kg", "lb"), 159.4)
        self.assertEqual(ble.convert(97.9, "°F", "°C"), 36.6)
        self.assertEqual(ble.convert(36.6, "°C", "°F"), 97.9)
        self.assertEqual(ble.convert(16.0, "kPa", "mmHg"), 120)
        self.assertEqual(ble.convert(120, "mmHg", "mmHg"), 120)

    def test_uuids(self):
        self.assertEqual(ble.short_uuid("0000fcd2-0000-1000-8000-00805f9b34fb"), 0xFCD2)
        self.assertEqual(ble.short_uuid("00002A37-0000-1000-8000-00805F9B34FB"), 0x2A37)
        self.assertIsNone(ble.short_uuid("6e400001-b5a3-f393-e0a9-e50e24dcca9e"))
        self.assertEqual(ble.long_uuid(0x2A35), "00002a35-0000-1000-8000-00805f9b34fb")


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.said = []
        self.device = Device(code="K7Q-29F", name="Kitchen", line=self.line.url,
                             key_file=os.path.join(self.folder, "kitchen.key"), log=self.said.append)

    def tearDown(self):
        self.device.close()
        self.line.stop()

    def run_bridge(self, bridge, until, seconds=12.0):
        """Runs the bridge (declare, learn, the line, listen) until until(messages) or `seconds`; returns the messages."""
        messages = []
        done = threading.Event()

        async def everything():
            bridge.declare_health()
            await bridge.learn(seconds=3.0)
            self.device.start()
            await bridge.run(self.device._closed)

        thread = threading.Thread(target=lambda: (asyncio.run(everything()), done.set()), daemon=True)
        thread.start()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                messages.append(self.line.received.get(timeout=0.2))
            except queue.Empty:
                pass
            if until(messages):
                break
        self.device.close()
        self.assertTrue(done.wait(5), "the bridge stops when the device closes")
        return messages

    @staticmethod
    def readings(messages):
        out = {}
        for message in messages:
            if isinstance(message, dict) and message.get("t") == "r":
                for name, value in message["r"].items():
                    out.setdefault(name, []).append(value)
        return out

    def test_a_kitchen_and_a_bathroom_scale_and_cuff(self):
        radio, sensors, health = ble.pretend_radio()
        bridge = ble.Bridge(self.device, radio, sensors=sensors, health=health)

        def enough(messages):
            got = self.readings(messages)
            return (got.get("fridge_temperature", [])[-1:] == [9.2] and got.get("back_door_open", [])[-1:] == [True]
                    and all(name in got for name in ("systolic", "diastolic", "pulse", "weight", "body_fat", "cuff_battery")))

        messages = self.run_bridge(bridge, enough)
        hello = next(m for m in messages if isinstance(m, dict) and m.get("t") == "hello")
        declared = {r["name"]: r for r in hello["readings"]}
        self.assertEqual(declared["weight"], {"name": "weight", "unit": "kg", "about": "Body weight", "health": True})
        self.assertEqual(declared["systolic"]["unit"], "mmHg")
        self.assertTrue(all(declared[n]["health"] for n in ("weight", "bmi", "body_fat", "systolic", "diastolic", "pulse")))
        self.assertEqual(declared["fridge_temperature"], {"name": "fridge_temperature", "unit": "°C", "about": "Temperature (fridge)", "health": False})
        self.assertEqual(declared["fridge_humidity"]["unit"], "%")
        self.assertEqual(declared["back_door_open"]["about"], "The door is open (true) or closed (back)")
        self.assertFalse(declared["scale_battery"]["health"], "a battery is no health reading")
        self.assertEqual([e["name"] for e in hello["events"]], ["kitchen_button"], "the button's event, and no door 'button'")

        got = self.readings(messages)
        self.assertEqual(got["fridge_temperature"], [4.5, 9.2])
        self.assertEqual(got["back_door_open"], [False, True])
        self.assertEqual(got["weight"], [72.3])
        self.assertEqual(got["body_fat"], [21.4], "the scale's weight and its body fat both go, never only the newest")
        self.assertEqual((got["systolic"], got["diastolic"], got["pulse"]), ([122], [79], [64]), "the cuff's newest, never its older one")
        self.assertEqual(got["cuff_battery"], [76])
        presses = [m for m in messages if isinstance(m, dict) and m.get("t") == "e"]
        self.assertEqual(presses, [{"t": "e", "n": "kitchen_button", "d": {"press": "double_press", "button": 1}}], "heard twice, told once")
        self.assertTrue(any("2 measurements, the newest sent" in line for line in self.said))

    def test_only_the_person_asked_and_us_units(self):
        scale = "D0:30:9C:12:44:01"
        radio = ble.PretendRadio([(0.0, ble.Heard(scale, "Scale", -50, {}, (0x181D,)))], {
            scale.upper(): [
                (0.1, 0x2A9D, bytes([0x04]) + le16(14460) + bytes([2])),  # user 2: 72.3 kg
                (2.6, 0x2A9D, bytes([0x04]) + le16(16000) + bytes([1])),  # user 1: 80 kg
            ],
        })
        bridge = ble.Bridge(self.device, radio, health={"scale": None}, units="us", user=1)
        messages = self.run_bridge(bridge, lambda m: "weight" in self.readings(m))
        hello = next(m for m in messages if isinstance(m, dict) and m.get("t") == "hello")
        self.assertEqual({r["name"]: r["unit"] for r in hello["readings"]}["weight"], "lb")
        self.assertEqual(self.readings(messages)["weight"], [176.4], "user 1's 80 kg in pounds; user 2's never sent")
        self.assertTrue(any("pin it with --scale D0:30:9C:12:44:01" in line for line in self.said))

    def test_a_silent_sensor_is_a_button_and_an_encrypted_one_is_said(self):
        quiet = "11:22:33:44:55:66"
        locked = "AA:BB:CC:DD:EE:FF"
        radio = ble.PretendRadio([(0.0, ble.Heard(locked, "Locked", -60, {ble.BTHOME: hexa("41 0102030405")}))], every=0.5)
        bridge = ble.Bridge(self.device, radio, sensors={quiet: "hall", locked: "safe"})
        messages = self.run_bridge(bridge, lambda m: any("encrypted" in line for line in self.said), seconds=6)
        hello = next(m for m in messages if isinstance(m, dict) and m.get("t") == "hello")
        self.assertEqual(sorted(e["name"] for e in hello["events"]), ["hall_button", "safe_button"])
        self.assertTrue(any("can't read it yet" in line for line in self.said))


class ListTest(unittest.TestCase):
    def test_what_this_computer_hears(self):
        radio, _sensors, _health = ble.pretend_radio()
        lines = []
        found = asyncio.run(ble.list_devices(radio, 2.5, out=lines.append))
        self.assertIn("A4:C1:38:0B:5E:1D  ATC_0B5E1D  BTHome: battery 87 %, temperature 4.5 °C, humidity 61.0 %", lines)
        self.assertIn("D0:30:9C:12:44:01  Scale  scale (--scale)", lines)
        self.assertIn("E8:21:7A:00:33:02  BP Monitor  blood pressure cuff (--cuff)", lines)
        self.assertIn("7C:C6:B6:61:00:01  SBBT-002C  BTHome: battery 100 %, button", lines)
        self.assertIn("python -m chrysty ble --cuff E8:21:7A:00:33:02 --name Health --code <the code from the app>", lines)
        self.assertEqual(len(found), 5)


@unittest.skipIf(importlib.util.find_spec("bleak"), "bleak is installed: this computer's real Bluetooth would answer")
class WithoutBleakTest(unittest.TestCase):
    def test_says_how_to_get_it(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(ble.main(["--scale"]), 2)
        self.assertIn("pip install bleak", err.getvalue())


if __name__ == "__main__":
    unittest.main()
