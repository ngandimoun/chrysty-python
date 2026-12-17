"""Pretend mode: the library on a laptop, with no robot. Commands print in the terminal ("go: kitchen"), readings are
made up, photos come from a folder (or are drawn here).

    python -m chrysty pretend --code K7Q-29F
    python -m chrysty pretend --code K7Q-29F --photos ./pictures --name Bolt

Type in the terminal while it runs:  battery 42  |  event stuck where=hallway  |  photo  |  moving on  |  quit

What its readings are (`--reading temperature=°C`, `--reading weight=kg,health` for a health reading, kept only after
an owner's yes in the app), and its health events (`--health-event pills_taken`): then `temperature 9.2` or
`event pills_taken` in the terminal.

Push to talk (--talk 16000): `talk 1.5` holds its button 1.5 seconds over a tone, `talk question.wav` over a WAV file
(16-bit, one channel, at that rate), `talk 2 cancel` lets go without asking; the answer prints, and with --answers
<folder> its sound is kept there as a WAV file.
"""

import argparse
import math
import os
import random
import struct
import sys
import threading
import time
import zlib

from . import protocol as p
from .device import Device


def _png(width, height, rgb):
    """A plain-colour PNG, drawn with the standard library (no Pillow needed)."""
    row = b"\x00" + bytes(rgb) * width
    raw = row * height

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _pictures(folder):
    if not folder:
        return []
    names = sorted(name for name in os.listdir(folder) if name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")))
    return [os.path.join(folder, name) for name in names]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty pretend", description="A pretend device on this computer.")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Bolt")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--photos", help="a folder of JPEG, PNG or WebP pictures, sent one after another")
    parser.add_argument("--every", type=float, default=5.0, help="seconds between made-up readings and photos (0: none)")
    parser.add_argument("--go-seconds", type=float, default=2.0, help="how long a pretend drive takes")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    parser.add_argument("--talk", type=int, choices=p.TALK_RATES, help="push to talk, listening at this rate (samples a second)")
    parser.add_argument("--no-speaker", action="store_true", help="with --talk: the answer comes as words only")
    parser.add_argument("--answers", help="with --talk: a folder where each spoken answer is kept as a WAV file")
    parser.add_argument("--reading", action="append", default=[], metavar="NAME=UNIT",
                        help="what a reading is: temperature=°C, or weight=kg,health for a health reading (again for more)")
    parser.add_argument("--health-event", action="append", default=[], metavar="NAME",
                        help="an event that is health data (pills_taken): kept only after an owner's yes (again for more)")
    args = parser.parse_args(argv)

    if args.machine:
        def log(text):
            print(f"@{int(time.time() * 1000)} {text}", flush=True)
    else:
        log = None
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, about="A pretend robot on a laptop", log=log,
                    talk=args.talk, speaker=not args.no_speaker)
    say = device._log
    answer = {"samples": bytearray(), "rate": p.SAY_RATE, "n": 0}

    if args.talk:
        @device.on_say
        def play(samples, rate):
            answer["samples"] += samples
            answer["rate"] = rate
            if args.machine:  # each piece as it comes, for the tests' timing
                say(f"sound: {len(samples)} bytes")

        @device.on_said
        def said(words, spoken):
            sound = len(answer["samples"])
            say(f"said: {words}" + (f" ({sound} bytes of sound at {answer['rate']} Hz)" if spoken else " (words only)"))
            if args.answers and sound:
                answer["n"] += 1
                os.makedirs(args.answers, exist_ok=True)
                kept = os.path.join(args.answers, f"answer-{answer['n']}.wav")
                with open(kept, "wb") as handle:
                    handle.write(p.wav(answer["samples"], answer["rate"]))
                say(f"kept: {kept}")
            answer["samples"] = bytearray()

        @device.on_talk
        def talk_state(state, why, ms):
            say(f"talk: {state}" + (f" {why}" if why else "") + (f" {ms} ms" if ms else ""))

        @device.on_stop
        def quiet(why):
            if answer["samples"]:
                say(f"answer stopped after {len(answer['samples'])} bytes")
                answer["samples"] = bytearray()

    def talk(words):
        """Holds the button over a tone (seconds) or a WAV file, at real time, in 0.1 s pieces."""
        if not args.talk:
            raise ValueError("start it with --talk 16000")
        if words[0].lower().endswith(".wav"):
            with open(words[0], "rb") as handle:
                kept = p.wav_samples(handle.read())
            if not kept or kept[0] != args.talk:
                raise ValueError(f"a WAV file of 16-bit samples, one channel, at {args.talk} Hz")
            samples = kept[1]
        else:
            seconds = max(0.0, min(float(words[0]), 40.0))
            count = int(seconds * args.talk)
            samples = struct.pack(f"<{count}h", *(int(6000 * math.sin(2 * math.pi * 300 * i / args.talk)) for i in range(count)))
        piece = args.talk // 10 * 2
        started = time.monotonic()
        for i, at in enumerate(range(0, len(samples), piece)):
            device.talk(samples[at:at + piece])
            wait = started + (i + 1) * 0.1 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        say(f"talk: let go after {len(samples) / 2 / args.talk:.1f} s" + (" (cancel)" if "cancel" in words else ""))
        device.talk_end(cancel="cancel" in words)

    @device.command("go", about="Drive to a room by its name", risky=False, limit=60)
    def go(room, seconds=None):
        say(f"go: {room}")
        try:
            drive = float(seconds) if seconds is not None else args.go_seconds
        except ValueError:
            drive = args.go_seconds
        end = time.monotonic() + max(0.0, min(drive, 55.0))
        while time.monotonic() < end:
            if device.stopping.is_set():
                return "stopped"
            time.sleep(0.02)
        say(f"arrived: {room}")
        return "arrived"

    @device.command("dock", about="Go back to the charger", risky=False)
    def dock():
        say("dock")
        return "docked"

    @device.command("unlock", about="Open the front door", risky=True, moves=False)
    def unlock():
        say("unlock: the front door is open")
        return "open"

    # What it can tell by itself: people can ask to be told ("when you're stuck, tell me").
    device.declare_event("stuck", about="Can't move any more")
    try:
        for given in args.reading:
            name, _, rest = given.partition("=")
            unit, *marks = rest.split(",")
            device.declare_reading(name.strip(), unit=unit.strip(), health="health" in [mark.strip() for mark in marks])
        for name in args.health_event:
            device.declare_event(name.strip(), health=True)
    except ValueError as error:
        parser.error(str(error))

    pictures = _pictures(args.photos)
    shown = {"i": 0}

    def next_photo(force=False):
        shown["i"] += 1
        if pictures:
            with open(pictures[shown["i"] % len(pictures)], "rb") as handle:
                data = handle.read()
        else:
            data = _png(64, 48, [random.randrange(256) for _ in range(3)])
        return device.photo(data, force=force)

    # Not marked risky or safe: chrysty's AI judges it.
    @device.command("snap", about="Take a photo now and send it", moves=False)
    def snap():
        say("snap")
        next_photo(force=True)
        return "sent"

    def made_up():
        battery = 100
        while not device._closed.wait(args.every):
            battery = max(0, battery - 1)
            device.readings(battery=battery, temperature=round(random.uniform(19, 23), 1))
            next_photo()

    def typed():
        for line in sys.stdin:
            words = line.strip().split()
            if not words:
                continue
            try:
                if words[0] == "quit":
                    device.close()
                    return
                if words[0] == "event" and len(words) > 1:
                    say(f"event {words[1]}")
                    device.event(words[1], **dict(word.split("=", 1) for word in words[2:] if "=" in word))
                elif words[0] == "talk" and len(words) > 1:
                    def held(rest=words[1:]):
                        try:
                            talk(rest)
                        except (ValueError, OSError) as error:
                            say(f"refused: {error}")
                    threading.Thread(target=held, daemon=True).start()
                elif words[0] == "photo":
                    say("photo" if next_photo(force=True) else "photo skipped")
                elif words[0] == "moving" and len(words) > 1:
                    device.moving(words[1] == "on")
                    say(f"moving {words[1]}")
                elif len(words) == 2:
                    value = words[1]
                    try:
                        value = float(value) if "." in value else int(value)
                    except ValueError:
                        pass
                    say(f"reading {words[0]}={value}")
                    device.reading(words[0], value)
            except ValueError as error:
                say(f"refused: {error}")

    device.reading("battery", 100)
    if args.every > 0:
        threading.Thread(target=made_up, daemon=True).start()
    threading.Thread(target=typed, daemon=True).start()
    try:
        device.run()
    except Exception as error:
        say(f"stopped for good: {error}")
        return 2
    return 0
