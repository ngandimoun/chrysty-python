"""Live talk against the pretend line and a stand-in for the LiveKit SDK (2026-12-15, devices in live talk; the owner:
"if the robot have a mic we can have a realtime live talk like we do on the phone on chrysty when we do call"):

    cd mugen/devices/python && py -3 -m unittest -v tests.test_live

The hello says it talks live; `live()` asks the line (`live?`) and joins the room it names with its microphone (and its
camera); the agent's voice reaches the speaker; beats go to the line; Privacy stops the microphone and the camera; a
hang-up, the agent leaving, the line's `live.end` and a refusal each end it once, with why; the echo of its speaker is
taken out of its microphone (how: tests/test_echo.py). The real SDK, the real LiveKit server and the voice agent are not
here (they need the owner's downloads and a paid voice): devices/rig/.
"""

import asyncio
import math
import os
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import wave

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from chrysty import Device  # noqa: E402
from chrysty import live as live_module  # noqa: E402
from tests.test_device import FakeLine  # noqa: E402

CALL = "5b1c2d3e-0000-4000-8000-00000000c411"
LIVE = {"beatMs": 20000}


def tone(seconds, rate=16000, pitch=300):
    count = int(seconds * rate)
    return struct.pack(f"<{count}h", *(int(6000 * math.sin(2 * math.pi * pitch * i / rate)) for i in range(count)))


def until(test, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if test():
            return True
        time.sleep(0.01)
    return test()


# ── A stand-in for `livekit.rtc` (the names and calls are the SDK's own, checked on GitHub 2026-12-15) ─────────────


class FakeRtc:
    """Builds a fake `livekit.rtc` module; `rooms` holds every room made, `behaviour` how the next one acts."""

    def __init__(self):
        self.rooms = []
        self.behaviour = {}
        rtc = types.ModuleType("livekit.rtc")
        fake = self

        class ParticipantKind:
            PARTICIPANT_KIND_STANDARD = 0
            PARTICIPANT_KIND_AGENT = 4

        class TrackKind:
            KIND_AUDIO = 1
            KIND_VIDEO = 2

        class TrackSource:
            SOURCE_CAMERA = 1
            SOURCE_MICROPHONE = 2

        class VideoBufferType:
            RGBA = 0

        class TrackPublishOptions:
            def __init__(self, source=None):
                self.source = source

        class AudioFrame:
            def __init__(self, data, sample_rate, num_channels, samples_per_channel):
                self.data, self.sample_rate, self.num_channels, self.samples_per_channel = bytes(data), sample_rate, num_channels, samples_per_channel

        class VideoFrame:
            def __init__(self, width, height, type, data):
                self.width, self.height, self.type, self.data = width, height, type, bytes(data)

        class AudioSource:
            def __init__(self, sample_rate, num_channels, queue_size_ms=1000, loop=None):
                self.sample_rate, self.num_channels, self.frames = sample_rate, num_channels, []

            async def capture_frame(self, frame):
                self.frames.append(frame)

        class VideoSource:
            def __init__(self, width, height, *, is_screencast=False):
                self.width, self.height, self.frames = width, height, []

            def capture_frame(self, frame, *, timestamp_us=0, rotation=0):
                self.frames.append(frame)

        class LocalTrack:
            count = 0

            def __init__(self, name, source, kind):
                LocalTrack.count += 1
                self.sid, self.name, self.source, self.kind, self.muted = f"TR_{LocalTrack.count}", name, source, kind, False

            def mute(self):
                self.muted = True

            def unmute(self):
                self.muted = False

        class LocalAudioTrack(LocalTrack):
            @staticmethod
            def create_audio_track(name, source):
                return LocalAudioTrack(name, source, TrackKind.KIND_AUDIO)

        class LocalVideoTrack(LocalTrack):
            @staticmethod
            def create_video_track(name, source):
                return LocalVideoTrack(name, source, TrackKind.KIND_VIDEO)

        class AudioStream:
            def __init__(self, track, loop=None, capacity=0, sample_rate=48000, num_channels=1, **kwargs):
                self.track, self.sample_rate, self.at, self.closed = track, sample_rate, 0, False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.at >= len(self.track.voice):
                    await asyncio.sleep(3600)  # nothing more said: cancelled when the talk ends
                piece = self.track.voice[self.at]
                self.at += 1
                await asyncio.sleep(0.01)
                return types.SimpleNamespace(frame=types.SimpleNamespace(data=memoryview(piece), sample_rate=self.sample_rate))

            async def aclose(self):
                self.closed = True

        class LocalParticipant:
            def __init__(self):
                self.published, self.unpublished = [], []

            async def publish_track(self, track, options=None):
                self.published.append((track, options))

            async def unpublish_track(self, track_sid):
                self.unpublished.append(track_sid)

        class Room:
            def __init__(self, loop=None):
                self.handlers, self.remote_participants, self.local_participant = {}, {}, LocalParticipant()
                self.connected_with, self.disconnected, self.loop, self.agent = None, False, None, None
                self.behaviour = dict(fake.behaviour)
                fake.rooms.append(self)

            def on(self, event, callback=None):
                self.handlers.setdefault(event, []).append(callback)
                return callback

            def emit(self, event, *args):
                for callback in self.handlers.get(event, []):
                    callback(*args)

            async def connect(self, url, token, options=None):
                self.loop = asyncio.get_running_loop()
                if self.behaviour.get("refuse"):
                    raise RuntimeError("could not reach the room")
                self.connected_with = (url, token)
                if self.behaviour.get("agent", True):
                    self.loop.call_later(0.05, self._agent_comes)

            def _agent_comes(self):
                self.agent = types.SimpleNamespace(identity="agent-AJ_1", kind=ParticipantKind.PARTICIPANT_KIND_AGENT)
                self.remote_participants[self.agent.identity] = self.agent
                self.emit("participant_connected", self.agent)
                voice = [tone(0.1, 24000, 220) for _ in range(5)]
                track = types.SimpleNamespace(kind=TrackKind.KIND_AUDIO, voice=voice)
                self.emit("track_subscribed", track, None, self.agent)
                # Someone else's video in the room is never listened to (only the agent's voice is).
                stranger = types.SimpleNamespace(identity="someone", kind=ParticipantKind.PARTICIPANT_KIND_STANDARD)
                self.emit("track_subscribed", types.SimpleNamespace(kind=TrackKind.KIND_AUDIO, voice=[b"\x01\x00" * 100]), None, stranger)

            def agent_leaves(self):
                self.loop.call_soon_threadsafe(self.emit, "participant_disconnected", self.agent)

            async def disconnect(self):
                self.disconnected = True
                self.emit("disconnected", "CLIENT_INITIATED")

        for name, value in list(locals().items()):
            if isinstance(value, type):
                setattr(rtc, name, value)
        self.rtc = rtc

    def install(self):
        package = types.ModuleType("livekit")
        package.rtc = self.rtc
        sys.modules["livekit"] = package
        sys.modules["livekit.rtc"] = self.rtc


def uninstall():
    sys.modules.pop("livekit", None)
    sys.modules.pop("livekit.rtc", None)


class Mic:
    """A microphone at 16 kHz, at about its real pace."""

    rate = 16000

    def __init__(self):
        self.reads = 0

    def read(self, samples):
        self.reads += 1
        time.sleep(samples / self.rate)
        return tone(samples / self.rate)


class LiveCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRtc()
        self.fake.install()
        self.line = FakeLine()
        self.line.live = dict(LIVE)
        self.folder = tempfile.mkdtemp()
        self.said = []
        self.heard = []
        self.changes = []
        self.device = Device(code="K7Q-29F", name="Bolt", line=self.line.url, key_file=os.path.join(self.folder, "bolt.key"),
                             log=self.said.append, live=True)
        self.device.start()
        self.hello = self.line.next("hello")
        self.assertTrue(self.device.connected.wait(3), "connected")

    def tearDown(self):
        self.device.close()
        self.line.stop()
        uninstall()
        live_module.AGENT_WAIT, live_module.ASK_WAIT = 20.0, 20.0

    def speaker(self, samples, rate):
        self.heard.append((bytes(samples), rate))

    def start(self, **more):
        return self.device.live(mic=Mic(), speaker=self.speaker, on_change=lambda state, why: self.changes.append((state, why)), **more)

    def ready(self, ask, **more):
        self.line.send({"t": "live", "id": ask["id"], "state": "ready", "url": "wss://bolt-test.livekit.cloud", "token": "device-pass",
                        "call": CALL, "seconds": 600, "agent": "Bolt's helper", "beatMs": 1000, **more})


class LiveTest(LiveCase):
    def test_the_hello_says_it_talks_live(self):
        self.assertIs(self.hello.get("live"), True)
        self.assertNotIn("talk", self.hello)

    def test_a_live_talk_hears_speaks_shows_beats_and_hangs_up(self):
        camera_frames = []
        picture = (4, 2, bytes(range(32)))
        talk = self.start(camera=lambda: camera_frames.append(1) or picture, camera_every=0.2)
        ask = self.line.next("live?")
        self.assertEqual(len(ask["id"]), 36)
        self.ready(ask)
        self.assertTrue(until(lambda: talk.on), "the microphone is live")
        room = self.fake.rooms[-1]
        self.assertEqual(room.connected_with, ("wss://bolt-test.livekit.cloud", "device-pass"))
        sources = [options.source for _, options in room.local_participant.published]
        self.assertEqual(sources[0], self.fake.rtc.TrackSource.SOURCE_MICROPHONE)
        mic_source = room.local_participant.published[0][0].source
        self.assertTrue(until(lambda: len(mic_source.frames) >= 5), "what the microphone hears goes to the room")
        frame = mic_source.frames[0]
        self.assertEqual((frame.sample_rate, frame.num_channels, frame.samples_per_channel), (16000, 1, 320))  # 20 ms
        self.assertEqual(frame.data, tone(0.02))
        # The agent's voice, and only the agent's, reaches the speaker (24 kHz).
        self.assertTrue(until(lambda: len(self.heard) >= 5), "the agent's voice is played")
        self.assertEqual({rate for _, rate in self.heard}, {24000})
        self.assertEqual(self.heard[0][0], tone(0.1, 24000, 220))
        self.assertEqual(len(self.heard), 5)
        # The camera: published once its first picture came, pictures follow.
        self.assertTrue(until(lambda: len(room.local_participant.published) == 2), "the camera is published")
        camera_track, options = room.local_participant.published[1]
        self.assertEqual(options.source, self.fake.rtc.TrackSource.SOURCE_CAMERA)
        self.assertTrue(until(lambda: len(camera_track.source.frames) >= 2))
        shown = camera_track.source.frames[0]
        self.assertEqual((shown.width, shown.height, shown.data), (4, 2, bytes(range(32))))
        # Beats, with its call.
        beat = self.line.next("live.beat", timeout=3)
        self.assertEqual(beat, {"t": "live.beat", "call": CALL})
        # Privacy: nothing it hears or sees leaves the device.
        talk.privacy(True)
        heard_then, shown_then, pictures_then = len(mic_source.frames), len(camera_track.source.frames), len(camera_frames)
        self.assertTrue(until(lambda: room.local_participant.published[0][0].muted and camera_track.muted), "both tracks muted")
        time.sleep(0.5)
        # (one piece already on its way may still go: the switch is read by other threads)
        self.assertLessEqual(len(mic_source.frames), heard_then + 1)
        self.assertLessEqual(len(camera_track.source.frames), shown_then + 1)
        self.assertLessEqual(len(camera_frames), pictures_then + 1, "no picture is even taken")
        talk.privacy(False)
        self.assertTrue(until(lambda: not room.local_participant.published[0][0].muted))
        self.assertTrue(until(lambda: len(mic_source.frames) > heard_then + 3), "back on")
        # Hang up.
        talk.end()
        self.assertTrue(talk.wait(3))
        self.assertEqual(self.line.next("live.end"), {"t": "live.end", "call": CALL})
        self.assertTrue(room.disconnected)
        self.assertEqual(self.changes, [("on", None), ("ended", "hangup")])
        self.assertEqual((talk.state, talk.why, talk.agent), ("ended", "hangup", "Bolt's helper"))
        # The next one can start.
        self.start()
        self.line.next("live?")

    def test_one_talk_at_a_time(self):
        self.start()
        with self.assertRaises(ValueError):
            self.start()

    def test_refused_by_the_line_says_why_and_joins_nothing(self):
        talk = self.start()
        ask = self.line.next("live?")
        self.line.send({"t": "live", "id": ask["id"], "state": "failed", "why": "daily_limit"})
        self.assertTrue(talk.wait(3))
        self.assertEqual((talk.state, talk.why), ("ended", "daily_limit"))
        self.assertEqual(self.changes, [("ended", "daily_limit")])
        self.assertEqual(self.fake.rooms, [])

    def test_an_answer_for_another_ask_is_not_this_ones(self):
        live_module.ASK_WAIT = 0.6
        talk = self.start()
        self.line.next("live?")
        self.line.send({"t": "live", "id": "11111111-1111-4111-8111-111111111111", "state": "ready", "url": "wss://x", "token": "t", "call": CALL})
        self.assertTrue(talk.wait(3))
        self.assertEqual(talk.why, "try_later")
        self.assertEqual(self.fake.rooms, [])

    def test_the_agent_leaving_ends_it(self):
        talk = self.start()
        self.ready(self.line.next("live?"))
        self.assertTrue(until(lambda: talk.on))
        room = self.fake.rooms[-1]
        self.assertTrue(until(lambda: room.agent is not None))
        room.agent_leaves()
        self.assertTrue(talk.wait(3))
        self.assertEqual(talk.why, "agent_left")
        self.assertEqual(self.line.next("live.end")["call"], CALL)
        self.assertTrue(room.disconnected)

    def test_the_line_ending_it_ends_it_with_its_reason(self):
        talk = self.start()
        self.ready(self.line.next("live?"))
        self.assertTrue(until(lambda: talk.on))
        self.line.send({"t": "live.end", "call": "00000000-0000-4000-8000-000000000000", "why": "limit"})  # another talk's
        time.sleep(0.3)
        self.assertTrue(talk.on)
        self.line.send({"t": "live.end", "call": CALL, "why": "limit"})
        self.assertTrue(talk.wait(3))
        self.assertEqual(talk.why, "limit")
        self.assertEqual(self.changes[-1], ("ended", "limit"))

    def test_its_seconds_end_it(self):
        talk = self.start()
        self.ready(self.line.next("live?"), seconds=1)
        self.assertTrue(talk.wait(4))
        self.assertEqual(talk.why, "limit")

    def test_no_agent_comes(self):
        live_module.AGENT_WAIT = 0.5
        self.fake.behaviour = {"agent": False}
        talk = self.start()
        self.ready(self.line.next("live?"))
        self.assertTrue(talk.wait(4))
        self.assertEqual(talk.why, "no_agent")

    def test_a_room_it_cannot_reach(self):
        self.fake.behaviour = {"refuse": True}
        talk = self.start()
        self.ready(self.line.next("live?"))
        self.assertTrue(talk.wait(3))
        self.assertEqual(talk.why, "failed")
        self.assertEqual(self.line.next("live.end")["call"], CALL)
        self.assertTrue(any("could not reach the room" in line for line in self.said))

    def test_removed_from_its_app_while_it_talks_ends_it_at_once(self):
        talk = self.start()
        self.ready(self.line.next("live?"))
        self.assertTrue(until(lambda: talk.on))
        room = self.fake.rooms[-1]
        self.line.send({"t": "bye", "why": "removed"})
        self.assertTrue(talk.wait(3), "the talk ends with the line")
        self.assertEqual(talk.why, "removed")
        self.assertEqual(self.changes[-1], ("ended", "removed"))
        self.assertTrue(room.disconnected)
        self.assertEqual(str(self.device.failure), "removed from its app")

    def test_refused_while_it_asks_ends_the_ask_at_once(self):
        talk = self.start()
        self.line.next("live?")
        self.line.send({"t": "bye", "why": "replaced"})
        self.assertTrue(talk.wait(3), "no 20 s wait for an answer that won't come")
        self.assertEqual(talk.why, "replaced")
        self.assertEqual(self.fake.rooms, [])

    def test_closing_the_device_hangs_up_first(self):
        talk = self.start()
        self.ready(self.line.next("live?"))
        self.assertTrue(until(lambda: talk.on))
        self.device.close()
        self.assertTrue(talk.wait(0.1))
        self.assertEqual(talk.why, "hangup")
        self.assertEqual(self.line.next("live.end")["call"], CALL)


class LiveEchoTest(LiveCase):
    """What live() does with chrysty/echo.py: here a stand-in for it, that sends zeros and says when it was asked."""

    def setUp(self):
        self.made = made = []
        self.order = order = []

        class Echo:
            fails_at = None

            def __init__(self, rtc, rate, voice_rate):
                self.rates, self.cleaned, self.delay = (rate, voice_rate), 0, None
                made.append(self)

            def played(self, samples):
                order.append(("played", samples))

            def clean(self, data):
                self.cleaned += 1
                if self.cleaned == self.fails_at:
                    raise RuntimeError("the canceller broke")
                if self.cleaned == 3:
                    self.delay = 0.15
                return bytes(len(data))

        self.real_echo, live_module.Echo = live_module.Echo, Echo
        self.stand_in = Echo
        super().setUp()

    def tearDown(self):
        live_module.Echo = self.real_echo
        super().tearDown()

    def speaker(self, samples, rate):
        self.order.append(("speaker", bytes(samples)))
        super().speaker(samples, rate)

    def frames(self, **more):
        talk = self.start(**more)
        self.ready(self.line.next("live?"))
        self.assertTrue(until(lambda: talk.on))
        source = self.fake.rooms[-1].local_participant.published[0][0].source
        self.assertTrue(until(lambda: len(source.frames) >= 8 and len(self.heard) >= 5))
        return [frame.data for frame in source.frames]

    def test_the_echo_of_its_speaker_is_taken_out(self):
        frames = self.frames()
        self.assertEqual([echo.rates for echo in self.made], [(16000, 24000)])
        self.assertEqual(set(frames), {bytes(640)}, "what the room gets went through it")
        pieces = [what for what, _ in self.order]
        self.assertEqual(pieces[:10], ["played", "speaker"] * 5, "told of each piece just before it is played")
        self.assertEqual(self.order[0][1], self.order[1][1])
        self.assertEqual(len([line for line in self.said if "its echo is taken out" in line]), 1, "said once")

    def test_turned_off_the_microphone_is_never_touched(self):
        frames = self.frames(remove_echo=False)
        self.assertEqual(self.made, [])
        self.assertEqual(set(frames), {tone(0.02)})
        self.assertFalse(any("echo" in line for line in self.said))

    def test_when_it_breaks_the_talk_goes_on_with_the_microphone_as_it_is(self):
        self.stand_in.fails_at = 4
        frames = self.frames()
        self.assertEqual(frames[:3], [bytes(640)] * 3)
        self.assertEqual(set(frames[3:]), {tone(0.02)})
        self.assertEqual(len([line for line in self.said if "the canceller broke" in line]), 1, "said once")

    def test_an_older_sdk_talks_as_before(self):
        live_module.Echo = self.real_echo  # the stand-in SDK has no canceller, as older ones
        frames = self.frames()
        self.assertEqual(set(frames), {tone(0.02)})
        self.assertEqual(len([line for line in self.said if "echo" in line]), 1, "said once")


class LiveCommandTest(unittest.TestCase):
    """python -m chrysty live: a pretend robot asks from a WAV file and keeps the answer."""

    def setUp(self):
        FakeRtc().install()
        self.line = FakeLine()
        self.line.live = dict(LIVE)
        self.folder = tempfile.mkdtemp()

    def tearDown(self):
        self.line.stop()
        uninstall()

    def test_it_asks_and_keeps_the_answer(self):
        question, answer, view = (os.path.join(self.folder, name) for name in ("question.wav", "answer.wav", "view.ppm"))
        with wave.open(question, "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(16000)
            file.writeframes(tone(0.3))
        with open(view, "wb") as file:
            file.write(b"P6 4 2 255\n" + bytes(24))
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("code", live_module.main([
            "--code", "K7Q-29F", "--name", "Bolt", "--line", self.line.url, "--key-file", os.path.join(self.folder, "bolt.key"),
            "--wav", question, "--record", answer, "--photo", view, "--wait", "0.1", "--listen", "0.8"])))
        thread.start()
        ask = self.line.next("live?", timeout=5)
        self.line.send({"t": "live", "id": ask["id"], "state": "ready", "url": "wss://bolt-test.livekit.cloud", "token": "device-pass",
                        "call": CALL, "seconds": 600, "agent": "Bolt's helper", "beatMs": 20000})
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["code"], 0)
        self.assertEqual(self.line.next("live.end")["call"], CALL)
        with wave.open(answer, "rb") as file:
            self.assertEqual((file.getframerate(), file.getnframes()), (24000, 5 * 2400))


class LiveRefusedTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.said = []

    def tearDown(self):
        self.line.stop()
        uninstall()

    def device(self, **more):
        device = Device(code="K7Q-29F", name="Bolt", line=self.line.url, key_file=os.path.join(self.folder, "bolt.key"), log=self.said.append, **more)
        self.addCleanup(device.close)
        return device

    def test_a_device_that_does_not_talk_live(self):
        device = self.device()
        with self.assertRaises(ValueError):
            device.live(mic=Mic(), speaker=lambda samples, rate: None)

    def test_the_line_did_not_take_it(self):
        FakeRtc().install()
        device = self.device(live=True)
        device.start()
        self.assertTrue(device.connected.wait(3))
        self.assertTrue(until(lambda: any("live talk isn't on" in line for line in self.said)))
        talk = device.live(mic=Mic(), speaker=lambda samples, rate: None)
        self.assertTrue(talk.wait(2))
        self.assertEqual(talk.why, "no_live")

    def test_offline(self):
        FakeRtc().install()
        device = self.device(live=True)
        talk = device.live(mic=Mic(), speaker=lambda samples, rate: None)
        self.assertTrue(talk.wait(2))
        self.assertEqual(talk.why, "offline")

    def test_without_the_livekit_sdk_it_says_how_to_get_it(self):
        sys.modules["livekit"] = None  # import livekit fails
        device = self.device(live=True)
        talk = device.live(mic=Mic(), speaker=lambda samples, rate: None)
        self.assertTrue(talk.wait(2))
        self.assertEqual(talk.why, "no_livekit")
        self.assertTrue(any("pip install livekit" in line for line in self.said))

    def test_what_it_needs(self):
        device = self.device(live=True)
        with self.assertRaises(ValueError):
            device.live(mic=object(), speaker=lambda samples, rate: None)
        with self.assertRaises(ValueError):
            device.live(mic=Mic(), speaker="loud")
        with self.assertRaises(ValueError):
            device.live(mic=Mic(), speaker=lambda samples, rate: None, camera="front")


class PicturesAndSoundsTest(unittest.TestCase):
    def test_a_ppm_picture_becomes_rgba_and_even(self):
        rgb = bytes(range(5 * 3 * 3))
        width, height, rgba = live_module._rgba(b"P6\n# a comment\n5 3\n255\n" + rgb)
        self.assertEqual((width, height), (4, 2))
        self.assertEqual(len(rgba), 4 * 2 * 4)
        self.assertEqual(rgba[:8], bytes([0, 1, 2, 255, 3, 4, 5, 255]))
        self.assertEqual(rgba[16:20], bytes([15, 16, 17, 255]))  # the second row starts at the 6th pixel

    def test_a_wide_picture_is_made_smaller(self):
        width, height, rgba = live_module._rgba((1280, 720, bytes(1280 * 720 * 4)))
        self.assertEqual((width, height), (640, 360))
        self.assertEqual(len(rgba), 640 * 360 * 4)

    def test_a_wrong_picture_is_refused(self):
        with self.assertRaises(ValueError):
            live_module._rgba((4, 2, bytes(10)))
        with self.assertRaises(ValueError):
            live_module._rgba(b"P6\n4 2\n65535\n" + bytes(48))

    def test_a_wav_microphone_and_speaker(self):
        folder = tempfile.mkdtemp()
        question = os.path.join(folder, "question.wav")
        with wave.open(question, "wb") as file:
            file.setnchannels(2)
            file.setsampwidth(2)
            file.setframerate(16000)
            left = tone(0.05)
            both = bytearray()
            for i in range(0, len(left), 2):
                both += left[i:i + 2] + b"\x00\x00"
            file.writeframes(bytes(both))
        mic = live_module.WavMic(question, after=0.01)
        self.assertEqual(mic.rate, 16000)
        started = time.monotonic()
        heard = b"".join(mic.read(160) for _ in range(6))
        self.assertGreaterEqual(time.monotonic() - started, 0.045)  # its real pace
        self.assertEqual(heard[:320], bytes(320))  # silence first
        self.assertEqual(heard[320:], left)  # then the left channel
        self.assertEqual(mic.read(16000)[-2:], b"\x00\x00")  # then silence
        speaker = live_module.WavSpeaker(os.path.join(folder, "answer.wav"))
        speaker(tone(0.2, 24000), 24000)
        self.assertTrue(speaker.loud())
        speaker.close()
        with wave.open(speaker.path, "rb") as file:
            self.assertEqual((file.getframerate(), file.getnframes()), (24000, 4800))


if __name__ == "__main__":
    unittest.main()
