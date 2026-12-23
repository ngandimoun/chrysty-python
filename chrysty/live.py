"""Live talk: a device with a microphone and a speaker (and a camera) talks with its agent, as a phone does in a call.

    from chrysty import Device

    bolt = Device(name="Bolt", live=True)          # its hello says it talks live
    bolt.start()

    def pressed():                                 # someone at Bolt pressed its talk button
        talk = bolt.live(mic=mic, speaker=speaker, camera=camera, on_change=light)
        # "Bolt, what do you see?" -> its agent answers out loud, from what the camera shows
        # talk.end() hangs up, talk.wait() waits for the end, talk.privacy() turns the mic and the camera off

What it needs:
    mic       anything with `rate` (samples a second) and `read(samples)`, which waits for that many 16-bit samples
              (one channel, little-endian) and returns them: a sound card's input stream, WavMic("question.wav")
    speaker   a function(samples, rate): 16-bit samples of the agent's voice to play (24 kHz); it may wait while they
              play (it runs on its own thread). WavSpeaker("answer.wav") keeps them in a file
    camera    a function() returning (width, height, RGBA bytes), or JPEG/PNG bytes (with Pillow): one picture a second
              is plenty, the agent looks every 2 seconds. PictureCamera("view.ppm") shows one picture
    on_change a function(state, why): "on" when the microphone is live (light the device's light: people near it are
              told), "ended" with why (hangup, agent_left, limit, no_agent, busy, daily_limit, offline, ...)

The echo: a microphone that hears the device's own speaker would send the agent's voice back to it, and the agent would
take it for a person and stop in the middle of its sentence. live() finds that echo and takes it out (chrysty/echo.py),
and people can still speak over the agent. A microphone that takes it out itself goes as it is; with
live(..., remove_echo=False) nothing ever looks for an echo.

It needs the LiveKit SDK on the device (pip install livekit), and the device's owner's chrysty plan includes live talk
(its minutes are theirs, as a call from their phone). chrysty never listens by itself: a talk starts only when the
maker's code calls live() for a person at the device, and lasts 10 minutes at most.
"""

import asyncio
import io
import queue
import struct
import threading
import time
import uuid
import wave

from .echo import Echo

# How long the line's answer to `live?` may take, and the agent to come into the room, before giving up.
ASK_WAIT = 20.0
AGENT_WAIT = 20.0
# The microphone in pieces this long; the agent's voice at this rate (LiveKit resamples it).
FRAME_MS = 20
SPEAKER_RATE = 24000
# Pictures: at most this wide (the agent looks at 640 px at most), one every `camera_every` seconds.
PICTURE_MAX = 640


class NeedsLivekit(Exception):
    """Live talk needs the LiveKit SDK on the device."""


def _rtc():
    try:
        from livekit import rtc  # the `livekit` package on PyPI
    except ImportError:
        raise NeedsLivekit("live talk needs the LiveKit SDK: pip install livekit") from None
    return rtc


class LiveTalk:
    """One live talk (Device.live() makes it). Its own thread asks the line, then runs the LiveKit room."""

    def __init__(self, device, mic, speaker, camera=None, on_change=None, camera_every=1.0, agent_wait=None, ask_wait=None,
                 remove_echo=True):
        if not hasattr(mic, "read") or not int(getattr(mic, "rate", 0) or 0) > 0:
            raise ValueError("mic: something with `rate` and `read(samples)` (16-bit samples, one channel)")
        if not callable(speaker):
            raise ValueError("speaker: a function(samples, rate)")
        if camera is not None and not callable(camera):
            raise ValueError("camera: a function() returning (width, height, RGBA bytes), or JPEG/PNG bytes")
        self._device = device
        self.mic = mic
        self.speaker = speaker
        self.camera = camera
        self._on_change = on_change
        self._camera_every = max(0.2, float(camera_every))
        self._agent_wait = float(AGENT_WAIT if agent_wait is None else agent_wait)
        self._ask_wait = float(ASK_WAIT if ask_wait is None else ask_wait)
        self._remove_echo = bool(remove_echo)
        self._echo = None  # what takes the agent's voice out of the microphone, while the talk runs
        self.id = str(uuid.uuid4())
        self.state = "asking"  # asking -> on -> ended
        self.why = None
        self.call = None
        self.agent = None
        self.seconds = None
        self._answer = None
        self._answered = threading.Event()
        self._hang_up = threading.Event()  # end() was called, or the line said it ended
        self._line_why = None
        self._ended = threading.Event()
        self._private = False
        self._loop = None  # the talk's own event loop, while it runs: the room's calls are made there
        self._mic_track = None
        self._camera_track = None
        self._thread = threading.Thread(target=self._run, name="chrysty-live", daemon=True)

    # ── What the maker writes ────────────────────────────────────────────────────────────────────────────────────

    @property
    def on(self):
        """Whether the microphone is live now."""
        return self.state == "on"

    def end(self):
        """Hang up (the button pressed again, or the program closing)."""
        self._hang_up.set()

    def wait(self, timeout=None):
        """Waits for the end of the talk; True once it ended."""
        return self._ended.wait(timeout)

    def privacy(self, on=True):
        """"Privacy, please": the microphone and the camera stop sending (the talk stays, silent) until privacy(False)."""
        self._private = bool(on)
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._mute_tracks)
            except RuntimeError:  # the talk just ended
                pass
        self._device._log("live: privacy on (microphone and camera off)" if self._private else "live: privacy off")

    def _mute_tracks(self):
        for track in (self._mic_track, self._camera_track):
            if track is not None:
                try:
                    track.mute() if self._private else track.unmute()
                except Exception:  # the SDK's own error: the samples and pictures stop anyway
                    pass

    # ── From the device ──────────────────────────────────────────────────────────────────────────────────────────

    def _start(self):
        self._thread.start()

    def _refused(self, why):
        """The line refused its device for good (removed from its app, its key, another copy of it): the talk ends at
        once, asked or on, and says why."""
        if self._line_why is None:
            self._line_why = why
        if not self._answered.is_set():
            self._answer = {"t": "live", "id": self.id, "state": "failed", "why": why}
            self._answered.set()
        self._hang_up.set()

    def _from_line(self, kind, message):
        if kind == "live" and message.get("id") == self.id:
            self._answer = message
            self._answered.set()
        elif kind == "live.end" and self.call and message.get("call") == self.call:
            self._line_why = str(message.get("why") or "ended")[:40]
            self._hang_up.set()

    # ── The talk ─────────────────────────────────────────────────────────────────────────────────────────────────

    def _set_state(self, state, why=None):
        self.state = state
        if why:
            self.why = why
        if self._on_change:
            try:
                self._on_change(state, why)
            except Exception as error:  # the maker's light failing never ends the talk
                self._device._log(f"live: on_change failed: {error}")

    def _finish(self, why):
        self._set_state("ended", why)
        self._device._log(f"live: ended ({why})")
        self._device._live_done(self)  # the device is free for the next talk before wait() returns
        self._ended.set()

    def _run(self):
        try:
            rtc = _rtc()
        except NeedsLivekit as error:
            self._device._log(f"live: {error}")
            return self._finish("no_livekit")
        if not self._device.connected.is_set():
            return self._finish("offline")
        if not self._device._live_on:
            return self._finish("no_live")  # the line didn't take it (its welcome says so)
        self._device._live_send({"t": "live?", "id": self.id})
        if not self._answered.wait(self._ask_wait):
            return self._finish("try_later")
        answer = self._answer
        if answer.get("state") != "ready":
            return self._finish(str(answer.get("why") or "failed")[:60])
        self.call = str(answer.get("call") or "")
        self.agent = str(answer.get("agent") or "")
        self.seconds = int(answer.get("seconds") or 0) or 600
        beat = max(1.0, float(answer.get("beatMs") or 20000) / 1000)
        why = "hangup"
        if not self._hang_up.is_set():
            try:
                why = asyncio.run(self._talk(rtc, str(answer.get("url") or ""), str(answer.get("token") or ""), beat))
            except Exception as error:  # the SDK's own errors (a room it couldn't reach)
                self._device._log(f"live: {error}")
                why = "failed"
        self._device._live_send({"t": "live.end", "call": self.call})
        self._finish(self._line_why or why)

    async def _talk(self, rtc, url, token, beat):
        loop = asyncio.get_running_loop()
        self._loop = loop
        stopped = asyncio.Event()
        agent_here = asyncio.Event()
        ended = {"why": None}
        tasks = []
        voice = queue.Queue(maxsize=500)  # the agent's voice, to the speaker's own thread
        workers = []
        quit_workers = threading.Event()

        def end(why):
            if ended["why"] is None:
                ended["why"] = why
            stopped.set()

        def is_agent(participant):
            return getattr(participant, "kind", None) == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT

        def on_subscribed(track, publication, participant):
            if track.kind == rtc.TrackKind.KIND_AUDIO and is_agent(participant):
                tasks.append(asyncio.ensure_future(self._hear(rtc, track, voice)))

        def on_joined(participant):
            if is_agent(participant):
                agent_here.set()

        def on_left(participant):
            if is_agent(participant):
                end("agent_left")

        room = rtc.Room()
        room.on("track_subscribed", on_subscribed)
        room.on("participant_connected", on_joined)
        room.on("participant_disconnected", on_left)
        room.on("disconnected", lambda *_: end("disconnected"))
        await room.connect(url, token)
        try:
            for participant in list(room.remote_participants.values()):
                on_joined(participant)
            source = rtc.AudioSource(int(self.mic.rate), 1)
            self._mic_track = rtc.LocalAudioTrack.create_audio_track("microphone", source)
            await room.local_participant.publish_track(self._mic_track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
            if self._private:  # "Privacy, please" said before the room was reached
                self._mute_tracks()
            heard = asyncio.Queue(maxsize=50)
            pictures = asyncio.Queue(maxsize=2)
            if self._remove_echo:
                try:
                    self._echo = Echo(rtc, int(self.mic.rate), SPEAKER_RATE)
                except Exception as error:  # an older SDK, a microphone at an odd rate: the talk goes on as it is
                    self._device._log(f"live: an echo of its speaker would stay in: {error}")
            workers.append(threading.Thread(target=self._mic_thread, args=(loop, heard, quit_workers), daemon=True))
            workers.append(threading.Thread(target=self._speaker_thread, args=(voice, quit_workers), daemon=True))
            if self.camera is not None:
                workers.append(threading.Thread(target=self._camera_thread, args=(loop, pictures, quit_workers), daemon=True))
            for worker in workers:
                worker.start()
            tasks.append(asyncio.ensure_future(self._listen(rtc, source, heard)))
            if self.camera is not None:
                tasks.append(asyncio.ensure_future(self._show(rtc, room, pictures)))
            tasks.append(asyncio.ensure_future(self._beat(beat, stopped)))
            self._set_state("on")
            self._device._log(f"live: talking with {self.agent or 'its agent'} (up to {self.seconds} s)")
            started = loop.time()
            while not stopped.is_set():
                if self._hang_up.is_set():
                    end("hangup")
                    break
                now = loop.time()
                if now - started >= self.seconds:
                    end("limit")
                    break
                if not agent_here.is_set() and now - started >= self._agent_wait:
                    end("no_agent")
                    break
                try:
                    await asyncio.wait_for(stopped.wait(), 0.2)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._loop = None
            quit_workers.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await room.disconnect()
            except Exception:
                pass
        return ended["why"] or "hangup"

    async def _beat(self, every, stopped):
        while not stopped.is_set():
            await asyncio.sleep(every)
            self._device._live_send({"t": "live.beat", "call": self.call})

    # The microphone: its own thread reads it (a read waits for the samples), the loop sends what it heard.
    def _mic_thread(self, loop, heard, quit_workers):
        samples = max(1, int(self.mic.rate) * FRAME_MS // 1000)
        found = False
        while not quit_workers.is_set():
            try:
                data = bytes(self.mic.read(samples) or b"")
            except Exception as error:
                self._device._log(f"live: the microphone failed: {error}")
                return
            if not data:
                time.sleep(FRAME_MS / 1000)
                continue
            if len(data) % 2:
                data = data[:-1]
            if self._echo is not None:
                try:
                    data = self._echo.clean(data)
                    if self._echo.delay is not None and not found:
                        found = True
                        self._device._log("live: the microphone hears the speaker: its echo is taken out")
                except Exception as error:  # the SDK's own error: the talk goes on as it is
                    self._echo = None
                    self._device._log(f"live: an echo of its speaker stays in: {error}")
            try:
                loop.call_soon_threadsafe(_offer, heard, data)
            except RuntimeError:  # the talk's loop is gone
                return

    async def _listen(self, rtc, source, heard):
        rate = int(self.mic.rate)
        while True:
            data = await heard.get()
            if self._private or not data:
                continue  # "Privacy, please": nothing it hears leaves the device
            await source.capture_frame(rtc.AudioFrame(data, rate, 1, len(data) // 2))

    # The agent's voice: the loop takes it from the room, the speaker's own thread plays it.
    async def _hear(self, rtc, track, voice):
        stream = rtc.AudioStream(track, sample_rate=SPEAKER_RATE, num_channels=1)
        try:
            async for event in stream:
                frame = event.frame
                try:
                    voice.put_nowait((bytes(frame.data), frame.sample_rate))
                except queue.Full:
                    pass  # a speaker that can't keep up loses a piece rather than the talk falling behind
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass

    def _speaker_thread(self, voice, quit_workers):
        while not quit_workers.is_set():
            try:
                samples, rate = voice.get(timeout=0.2)
            except queue.Empty:
                continue
            echo = self._echo
            if echo is not None:
                echo.played(samples)
            try:
                self.speaker(samples, rate)
            except Exception as error:
                self._device._log(f"live: the speaker failed: {error}")
                return

    # The camera: its own thread takes a picture every camera_every seconds, the loop shows it.
    def _camera_thread(self, loop, pictures, quit_workers):
        warned = False
        while not quit_workers.is_set():
            taken = time.monotonic()
            if not self._private:
                try:
                    picture = _rgba(self.camera())
                except Exception as error:
                    picture = None
                    if not warned:
                        warned = True
                        self._device._log(f"live: the camera failed: {error}")
                if picture:
                    try:
                        loop.call_soon_threadsafe(_offer, pictures, picture)
                    except RuntimeError:
                        return
            quit_workers.wait(max(0.0, self._camera_every - (time.monotonic() - taken)))

    async def _show(self, rtc, room, pictures):
        source = None
        size = None
        while True:
            width, height, rgba = await pictures.get()
            if self._private:
                continue
            if size != (width, height):
                if self._camera_track is not None:
                    try:
                        await room.local_participant.unpublish_track(self._camera_track.sid)
                    except Exception:
                        pass
                source = rtc.VideoSource(width, height)
                self._camera_track = rtc.LocalVideoTrack.create_video_track("camera", source)
                await room.local_participant.publish_track(self._camera_track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_CAMERA))
                size = (width, height)
            source.capture_frame(rtc.VideoFrame(width, height, rtc.VideoBufferType.RGBA, rgba))


def _offer(box, item):
    """Into an asyncio queue, dropping the oldest when it is full (a late picture or piece of sound is worth nothing)."""
    if box.full():
        try:
            box.get_nowait()
        except asyncio.QueueEmpty:
            pass
    box.put_nowait(item)


# ── Pictures ────────────────────────────────────────────────────────────────────────────────────────────────────


def _rgba(picture):
    """A camera's picture as (width, height, RGBA bytes), even-sized (video wants it), at most PICTURE_MAX wide."""
    if picture is None:
        return None
    if isinstance(picture, (bytes, bytearray, memoryview)):
        data = bytes(picture)
        width, height, rgba = _ppm(data) if data[:2] == b"P6" else _decoded(data)
    else:
        width, height, rgba = picture
        width, height, rgba = int(width), int(height), bytes(rgba)
        if width < 2 or height < 2 or len(rgba) != width * height * 4:
            raise ValueError("a picture is (width, height, RGBA bytes: width x height x 4)")
    if width > PICTURE_MAX:
        width, height, rgba = _smaller(width, height, rgba, PICTURE_MAX)
    return _even(width, height, rgba)


def _ppm(data):
    """A binary PPM (P6, 8 bits): what a small camera, or ffmpeg, writes without any library."""
    fields, at = [], 2
    while len(fields) < 3:
        while at < len(data) and data[at:at + 1].isspace():
            at += 1
        if data[at:at + 1] == b"#":
            while at < len(data) and data[at:at + 1] not in (b"\n", b"\r"):
                at += 1
            continue
        start = at
        while at < len(data) and not data[at:at + 1].isspace():
            at += 1
        fields.append(int(data[start:at]))
    width, height, top = fields
    if top != 255 or width < 2 or height < 2:
        raise ValueError("a PPM picture of 8 bits a colour")
    rgb = data[at + 1:at + 1 + width * height * 3]
    if len(rgb) != width * height * 3:
        raise ValueError("a PPM picture cut short")
    rgba = bytearray(width * height * 4)
    rgba[0::4], rgba[1::4], rgba[2::4] = rgb[0::3], rgb[1::3], rgb[2::3]
    rgba[3::4] = b"\xff" * (width * height)
    return width, height, bytes(rgba)


def _decoded(data):
    try:
        from PIL import Image
    except ImportError:
        raise ValueError("a camera that gives JPEG or PNG needs Pillow: pip install pillow (or give RGBA, or a PPM)") from None
    image = Image.open(io.BytesIO(data)).convert("RGBA")
    image.thumbnail((PICTURE_MAX, PICTURE_MAX))
    return image.width, image.height, image.tobytes()


def _smaller(width, height, rgba, most):
    """Every n-th pixel of every n-th row (no library): enough for the agent's look."""
    step = -(-width // most)
    pixels = memoryview(rgba).cast("I")  # one RGBA pixel each
    rows = [pixels[y * width:(y + 1) * width:step].tobytes() for y in range(0, height, step)]
    return len(range(0, width, step)), len(rows), b"".join(rows)


def _even(width, height, rgba):
    if width % 2:
        rgba = b"".join(rgba[y * width * 4:y * width * 4 + (width - 1) * 4] for y in range(height))
        width -= 1
    if height % 2:
        height -= 1
        rgba = rgba[:width * height * 4]
    return width, height, rgba


class PictureCamera:
    """One picture as the camera (a pretend robot's view): a PPM file, or JPEG/PNG/WebP with Pillow."""

    def __init__(self, path):
        with open(path, "rb") as file:
            self._picture = _rgba(file.read())

    def __call__(self):
        return self._picture


# ── Sound files (a pretend microphone and speaker) ──────────────────────────────────────────────────────────────


class WavMic:
    """A WAV file as the microphone (16-bit, one or two channels: the first is heard), played at its real pace; then
    silence. The pretend robot's way of being asked "Bolt, what do you see?"."""

    def __init__(self, path, after=0.5):
        with wave.open(path, "rb") as file:
            if file.getsampwidth() != 2:
                raise ValueError("a WAV of 16-bit samples")
            self.rate = file.getframerate()
            channels = file.getnchannels()
            data = file.readframes(file.getnframes())
        if channels > 1:
            width = channels * 2
            mono = bytearray(len(data) // width * 2)
            mono[0::2], mono[1::2] = data[0::width], data[1::width]
            data = bytes(mono)
        # `after` seconds of silence first: the agent greets them, then they ask.
        self._data = bytes(int(self.rate * after) * 2) + data
        self._at = 0
        self._next = None
        self.seconds = len(data) / 2 / self.rate

    def read(self, samples):
        now = time.monotonic()
        if self._next is None:
            self._next = now
        wait = self._next - now
        if wait > 0:
            time.sleep(wait)
        self._next += samples / self.rate
        piece = self._data[self._at:self._at + samples * 2]
        self._at += samples * 2
        return piece + bytes(samples * 2 - len(piece))


class WavSpeaker:
    """The agent's voice kept in a WAV file (close() writes it): what a pretend robot answered."""

    def __init__(self, path):
        self.path = path
        self.rate = None
        self._parts = []
        self._lock = threading.Lock()

    def __call__(self, samples, rate):
        with self._lock:
            self.rate = self.rate or int(rate)
            self._parts.append(bytes(samples))

    @property
    def seconds(self):
        with self._lock:
            return sum(len(part) for part in self._parts) / 2 / (self.rate or SPEAKER_RATE)

    def loud(self):
        """Whether something was said (not only silence)."""
        with self._lock:
            data = b"".join(self._parts)
        count = len(data) // 2
        return count > 0 and max(abs(value) for value in struct.unpack(f"<{count}h", data[:count * 2])) > 300

    def close(self):
        with self._lock:
            data = b"".join(self._parts)
        with wave.open(self.path, "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(self.rate or SPEAKER_RATE)
            file.writeframes(data)


# ── python -m chrysty live ──────────────────────────────────────────────────────────────────────────────────────


def main(argv=None):
    import argparse

    from .device import Device

    parser = argparse.ArgumentParser(
        prog="python -m chrysty live",
        description="A pretend device that talks live with its agent: it asks a question from a WAV file, keeps the answer.")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Bolt")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--wav", required=True, help="what is said at the device: a WAV file of 16-bit samples")
    parser.add_argument("--record", required=True, help="where the agent's voice is kept (a WAV file)")
    parser.add_argument("--photo", help="what its camera shows: a PPM picture (or JPEG/PNG with Pillow)")
    parser.add_argument("--wait", type=float, default=4.0, help="seconds of silence before the question (the agent greets first)")
    parser.add_argument("--listen", type=float, default=15.0, help="seconds to listen after the question before hanging up")
    args = parser.parse_args(argv)

    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, about="A pretend robot that talks live",
                    live=True)
    device.start()
    if not device.connected.wait(30):
        device.close()
        return f"live: no line ({device.failure or 'not reached'})"
    mic = WavMic(args.wav, after=args.wait)
    speaker = WavSpeaker(args.record)
    talk = device.live(mic=mic, speaker=speaker, camera=PictureCamera(args.photo) if args.photo else None,
                       on_change=lambda state, why: device._log("live: on") if state == "on" else None)  # its end says itself
    deadline = time.monotonic() + ASK_WAIT + AGENT_WAIT
    while talk.state == "asking" and time.monotonic() < deadline:
        time.sleep(0.1)
    if talk.on and not talk.wait(args.wait + mic.seconds + args.listen):
        talk.end()  # the question asked and its answer heard: hang up
    talk.wait(10)
    speaker.close()
    device.close()
    device._log(f"live: {speaker.seconds:.1f} s of the agent's voice kept in {args.record}"
                + ("" if speaker.loud() else " (silence)"))
    return 0 if talk.why in ("hangup", "limit") and speaker.loud() else f"live: {talk.why}"
