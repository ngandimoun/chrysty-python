"""Push to talk against the pretend line (2026-12-15, the device link's step 4; the owner: "ESP32 voice devices"):

    cd mugen/devices/python && py -3 -m unittest -v tests.test_talk

The hello says the rate it listens at; what the microphone hears goes in talk frames (never past TALK_FRAME_BYTES), then
the let-go; the answer's pieces reach on_say in order, its words on_said; a Stop drops what wasn't played; a talk the
line can't hear (offline, the line gone) says why and sends nothing. The real line, the function and the database:
devices/rig/voice-e2e.mjs.
"""

import json
import math
import os
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from chrysty import Device  # noqa: E402
from chrysty import protocol as p  # noqa: E402
from tests.test_device import FakeLine  # noqa: E402

TALK = {"rate": 16000, "seconds": 30, "minMs": 300, "frameBytes": 32768, "say": True, "sayRate": 24000, "sayFrameBytes": 16384, "sayAheadMs": 1000}


def tone(seconds, rate=16000):
    count = int(seconds * rate)
    return struct.pack(f"<{count}h", *(int(6000 * math.sin(2 * math.pi * 300 * i / rate)) for i in range(count)))


def until(test, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if test():
            return True
        time.sleep(0.01)
    return False


class TalkTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.line.talk = dict(TALK)
        self.folder = tempfile.mkdtemp()
        self.said = []
        self.heard_back = []
        self.events = []
        self.device = self.make()

    def make(self, **more):
        device = Device(code="K7Q-29F", name="Kitchen speaker", line=self.line.url, key_file=os.path.join(self.folder, "speaker.key"),
                        log=self.said.append, talk=16000, **more)
        device.on_say(lambda samples, rate: self.heard_back.append((samples, rate, time.monotonic())))
        device.on_said(lambda words, spoken: self.events.append(("said", words, spoken)))
        device.on_talk(lambda state, why, ms: self.events.append(("talk", state, why, ms)))
        return device

    def tearDown(self):
        self.device.close()
        self.line.stop()

    def connect(self):
        self.device.start()
        hello = self.line.next("hello")
        self.assertTrue(self.device.connected.wait(3), "connected")
        return hello

    def test_the_hello_says_its_rate(self):
        hello = self.connect()
        self.assertEqual(hello["talk"], {"rate": 16000})

    def test_without_a_speaker_the_answer_comes_as_words(self):
        self.device.close()
        self.device = self.make(speaker=False)
        hello = self.connect()
        self.assertEqual(hello["talk"], {"rate": 16000, "say": False})

    def test_only_a_rate_the_line_takes(self):
        with self.assertRaises(ValueError):
            Device(name="x", talk=44100)
        plain = Device(name="x", key_file=os.path.join(self.folder, "x.key"))
        with self.assertRaises(ValueError):
            plain.talk(b"\0\0")
        with self.assertRaises(ValueError):
            plain.talk_end()

    def test_what_it_hears_goes_in_talk_frames_then_the_let_go(self):
        self.connect()
        samples = tone(1.2)
        for at in range(0, len(samples), 3200):  # 0.1 s at a time, as a button's loop reads the microphone
            self.device.talk(samples[at:at + 3200])
        self.device.talk_end()
        got = bytearray()
        while True:
            message = self.line.next()
            if isinstance(message, tuple) and message[0] == "talk":
                self.assertLessEqual(len(message[1]), p.TALK_FRAME_BYTES)
                got += message[1]
            elif isinstance(message, dict) and message.get("t") == "talk":
                self.assertEqual(message, {"t": "talk", "end": True})
                break
        self.assertEqual(bytes(got), samples)

    def test_a_big_piece_is_cut_into_frames(self):
        self.connect()
        samples = tone(3)  # 96 KB at once
        self.device.talk(samples)
        self.device.talk_end()
        frames = []
        while True:
            message = self.line.next()
            if isinstance(message, tuple) and message[0] == "talk":
                frames.append(message[1])
            elif isinstance(message, dict) and message.get("t") == "talk":
                break
        self.assertGreaterEqual(len(frames), 3)
        self.assertTrue(all(len(frame) <= p.TALK_FRAME_BYTES for frame in frames))
        self.assertEqual(b"".join(frames), samples)

    def test_cancel_lets_go_without_asking(self):
        self.connect()
        self.device.talk(tone(0.5))
        self.device.talk_end(cancel=True)
        self.assertEqual(self.line.next("talk", timeout=3), ("talk", tone(0.5)))
        end = self.line.next()
        self.assertEqual(end, {"t": "talk", "end": True, "cancel": True})

    def test_the_answer_reaches_on_say_in_order_then_its_words(self):
        self.connect()
        pieces = [bytes([i]) * 4800 for i in range(1, 6)]
        for piece in pieces:
            self.line.send_raw(self.line.conn, p.frame({"t": "say", "id": "t1", "rate": 24000}, piece), opcode=0x2)
        self.line.send({"t": "said", "id": "t1", "words": "Milk, three eggs.", "spoken": True})
        self.assertTrue(until(lambda: self.events), "said")
        self.assertEqual([samples for samples, _, _ in self.heard_back], pieces)
        self.assertTrue(all(rate == 24000 for _, rate, _ in self.heard_back))
        self.assertEqual(self.events, [("said", "Milk, three eggs.", True)])

    def test_the_line_says_how_the_talk_went(self):
        self.connect()
        self.line.send({"t": "talk", "id": "t1", "state": "heard", "ms": 1200})
        self.line.send({"t": "talk", "id": "t1", "state": "failed", "why": "no_consent"})
        self.line.send({"t": "said", "id": "t2", "words": "The oven is off.", "spoken": False})
        self.assertTrue(until(lambda: len(self.events) == 3))
        self.assertEqual(self.events, [("talk", "heard", None, 1200), ("talk", "failed", "no_consent", None), ("said", "The oven is off.", False)])

    def test_a_stop_drops_what_was_not_played(self):
        self.connect()
        gate = threading.Event()
        played = []

        def slow(samples, rate):  # a speaker that takes its time
            gate.wait(2)
            played.append(samples)

        self.device._on_say[:] = [slow]
        for i in range(10):
            self.line.send_raw(self.line.conn, p.frame({"t": "say", "id": "t1", "rate": 24000}, bytes([i]) * 4800), opcode=0x2)
        self.assertTrue(until(lambda: len(self.device._voice_in) >= 8), "the pieces arrived")
        self.line.send({"t": "stop", "by": "Maya"})
        self.assertTrue(until(lambda: any("stopped" in line for line in self.said)), "stopped")
        gate.set()
        time.sleep(0.3)
        self.assertLessEqual(len(played), 1)

    def say(self, talk, byte):
        self.line.send_raw(self.line.conn, p.frame({"t": "say", "id": talk, "rate": 24000}, bytes([byte]) * 4800), opcode=0x2)

    def test_after_a_stop_the_rest_of_that_answer_is_not_played(self):
        self.connect()
        self.say("t1", 1)
        self.assertTrue(until(lambda: len(self.heard_back) == 1))
        self.line.send({"t": "stop", "by": "Maya"})
        self.say("t1", 2)  # still on its way when Stop came
        self.say("t2", 3)  # the next answer
        self.assertTrue(until(lambda: len(self.heard_back) == 2))
        time.sleep(0.2)
        self.assertEqual([samples[0] for samples, _, _ in self.heard_back], [1, 3])

    def test_talking_over_the_answer_stops_it(self):
        self.connect()
        self.say("t1", 1)
        self.assertTrue(until(lambda: len(self.heard_back) == 1))
        self.device.talk(tone(0.4))
        self.say("t1", 2)
        self.device.talk_end()
        self.assertEqual(self.line.next("talk", timeout=3), ("talk", tone(0.4)))
        self.say("t2", 3)
        self.assertTrue(until(lambda: len(self.heard_back) == 2))
        time.sleep(0.2)
        self.assertEqual([samples[0] for samples, _, _ in self.heard_back], [1, 3])

    def test_offline_it_says_why_and_sends_nothing(self):
        self.device.talk(tone(0.3))  # never started: no line
        self.device.talk(tone(0.3))
        self.device.talk_end()
        self.device.start()
        self.line.next("hello")
        self.assertTrue(self.device.connected.wait(3))
        self.assertTrue(until(lambda: self.events))
        self.assertEqual(self.events, [("talk", "failed", "offline", None)])
        time.sleep(0.3)
        self.assertTrue(self.line.received.empty() or all(not (isinstance(m, tuple) and m[0] == "talk") for m in list(self.line.received.queue)))
        # The next talk goes as usual.
        self.device.talk(tone(0.4))
        self.device.talk_end()
        self.assertEqual(self.line.next("talk", timeout=3), ("talk", tone(0.4)))

    def test_a_line_that_did_not_take_it(self):
        self.line.talk = None
        self.connect()
        self.assertIn("line: push to talk isn't on for this device", self.said)
        self.device.talk(tone(0.5))
        self.assertTrue(until(lambda: self.events))
        self.assertEqual(self.events, [("talk", "failed", "no_talk", None)])

    def test_wav_files_both_ways(self):
        samples = tone(0.5)
        data = p.wav(samples, 16000)
        self.assertEqual(p.wav_samples(data), (16000, samples))
        self.assertIsNone(p.wav_samples(b"RIFF....WAVEjunk"))
        frame = p.talk_frame(samples)
        header, body = p.read_frame(frame)
        self.assertEqual(header, {"t": "talk"})
        self.assertEqual(body, samples)
        self.assertIsNone(p.read_frame(b"\0\0\0\x05{}"))


if __name__ == "__main__":
    unittest.main()
