"""A device on chrysty's line: commands, readings, events, photos, and the 2-second stop.

    from chrysty import Device

    bolt = Device(code="K7Q-29F", name="Bolt")   # the code works once: the key is saved after

    @bolt.command("go", about="Drive to a room by its name")
    def go(room):
        drive_to(room)
        return "arrived"

    @bolt.command("unlock", about="Open the front door", risky=True)
    def unlock():
        door.open()

    @bolt.on_stop
    def halt(why):
        motors.stop()

    bolt.declare_event("stuck", about="Can't move any more")   # people can be told: "when you're stuck, tell me"
    bolt.declare_reading("battery", unit="%")                 # its agent says "18 %"; "tell me when it's below 20"

    bolt.reading("battery", 18)
    bolt.event("stuck", where="hallway")
    bolt.photo(camera.capture())
    bolt.run()

Push to talk (a device with a microphone and a button; its agent answers out loud):

    speaker = Device(name="Kitchen speaker", talk=16000)    # it listens at 16 kHz while its button is held

    @speaker.on_say
    def play(samples, rate):        # the answer, piece by piece, as it is spoken (16-bit samples at 24 kHz)
        amp.write(samples)

    while True:
        if button.pressed():
            speaker.talk(mic.read(1600))                    # 0.1 s at a time while it is held
        elif button.released():
            speaker.talk_end()                              # its agent hears it as a voice message

Live talk (a microphone and a speaker, maybe a camera: people talk with its agent as in a call; chrysty/live.py):

    bolt = Device(name="Bolt", live=True)
    talk = bolt.live(mic=mic, speaker=play, camera=camera)   # when someone at Bolt presses its talk button
    talk.end()                                               # pressed again

chrysty is never the part that keeps a device safe: while the device moves (a command that moves runs, or
`moving(True)`), it stops by itself after 2 seconds without news from the line, and calls every `on_stop` handler.
"""

import atexit
import collections
import hashlib
import inspect
import io
import json
import os
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request

from . import photos as ph
from . import protocol as p
from .ws import Closed, HandshakeError, WebSocket

__version__ = "0.1.2"
LIB = f"python/{__version__}"
DEFAULT_LINE = "https://line.chrysty.dev"


def line_headers(more=None):
    """Headers for an HTTP call to the line. The line's zone (Cloudflare) refuses Python's own User-Agent before the
    line sees the call ("error code: 1010": its browser check; found on live 2026-12-16, every pairing failed with 403),
    so every call says who it is, as the line's WebSocket does."""
    return {"Content-Type": "application/json", "User-Agent": f"chrysty-{LIB}", **(more or {})}


class PairError(Exception):
    """The code didn't work (used, expired, or mistyped): get a new one in the app (Settings → Devices → Add a device)."""


class LineRefused(Exception):
    """The line refused this device for good (a wrong key, removed, a hello it can't read). `why`: its short reason,
    the one a live talk ends with (removed, bad_key, bad_hello, replaced)."""

    def __init__(self, message, why="refused"):
        super().__init__(message)
        self.why = why


# The line's `bye` reasons, as the close code that follows each (devices/PROTOCOL.md, section 6).
_STOP_EARLY = 0.03
# queue_photo (step 4): at most this many wait in memory; a photo the line hasn't refused within a second is in; photos
# go a little over the line's gap apart, so one that came late on the network never arrives too soon.
_KEPT_MAX = 4
_SETTLE = 1.0
_PHOTO_MARGIN = 1.15

_BYE_CLOSE = {
    "replaced": p.CLOSE_REPLACED,
    "bad_key": p.CLOSE_BAD_KEY,
    "removed": p.CLOSE_REMOVED,
    "silent": p.CLOSE_SILENT,
    "off": p.CLOSE_OFF,
    "bad_hello": p.CLOSE_BAD_HELLO,
    "hello_timeout": p.CLOSE_HELLO_TIMEOUT,
    "try_later": 1011,
    "claimed": p.CLOSE_CLAIMED,
    "released": p.CLOSE_RELEASED,
}


class _Command:
    def __init__(self, name, about, args, risky, moves, limit, fn):
        self.name, self.about, self.args, self.risky, self.moves, self.limit, self.fn = name, about, args, risky, moves, limit, fn

    def hello(self):
        out = {"name": self.name, "about": self.about, "args": self.args, "risky": self.risky, "moves": self.moves}
        if self.limit:
            out["limit"] = self.limit
        return out


class _Photo:
    __slots__ = ("data", "kind", "size", "note", "on_sent")

    def __init__(self, data, kind, size, note, on_sent=None):
        self.data, self.kind, self.size, self.note, self.on_sent = data, kind, size, note, on_sent

    def frame(self):
        return p.photo_frame(self.data, self.kind, *(self.size or (None, None)), **self.note)


def home():
    """Where keys are kept: CHRYSTY_HOME, else ~/.chrysty (`chrysty check` points it at a folder of its own, so a
    check never opens a line with a real key)."""
    return os.environ.get("CHRYSTY_HOME") or os.path.join(os.path.expanduser("~"), ".chrysty")


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "device"


# The device's own log on this computer (2026-12-16, `chrysty doctor`): next to its key, its last JOURNAL_LINES lines.
JOURNAL_LINES = 200
# A key, a pairing code, a claim code or a factory code never goes in it (its file may go with a question or a bug
# report): their shapes (devices/PROTOCOL.md), masked.
_SECRETS = re.compile(r"cdk1\.[0-9a-f]{32}\.[A-Za-z0-9_-]+"
                      r"|\b[2-9A-HJ-NP-Z]{5}(?:-[2-9A-HJ-NP-Z]{5}){3}\b"
                      r"|\b[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}\b"
                      r"|\b[2-9A-HJ-NP-Z]{3}-[2-9A-HJ-NP-Z]{3}\b"
                      r"|\b(?=[A-Z]*[2-9])[2-9A-HJ-NP-Z]{6}\b")


def journal_path(key_file):
    """The device's own log, next to its key: ~/.chrysty/<name>.log for ~/.chrysty/<name>.key."""
    return os.path.splitext(key_file)[0] + ".log"


def read_journal(path, lines=JOURNAL_LINES):
    """Its last `lines` lines ([] when there is none yet)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return [line.rstrip("\n") for line in handle.readlines()[-lines:]]
    except OSError:
        return []


class Journal:
    """What the device says about itself (its line, its key, a photo it skipped), each line with its date and time, for
    `chrysty doctor`. Never a key or a code (masked), and never what it read, saw, heard or said: readings and photos
    aren't logged at all, a reply it spoke is only "said a reply" here. A disk it can't write to changes nothing: the
    device works the same, without its journal.

    `write` never waits for the disk: a thread of its own writes the lines (Stop and the 2-second stop never wait on a
    slow SD card); `flush` writes what waits now (also when the program ends)."""

    def __init__(self, path):
        self.path = path
        self._waiting = collections.deque(maxlen=JOURNAL_LINES)  # a disk that can't keep up loses the oldest first
        self._wake = threading.Condition()
        self._disk = threading.Lock()
        self._thread = None
        self._count = None

    def write(self, text):
        line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + _SECRETS.sub("•••", " ".join(str(text).split()))
        with self._wake:
            self._waiting.append(line)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="chrysty-journal", daemon=True)
                self._thread.start()
                atexit.register(self.flush)
            self._wake.notify()

    def _run(self):
        while True:
            with self._wake:
                while not self._waiting:
                    self._wake.wait()
            self.flush()

    def flush(self):
        with self._disk:
            with self._wake:
                lines = list(self._waiting)
                self._waiting.clear()
            if not lines:
                return
            try:
                if self._count is None:
                    os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                    self._count = len(read_journal(self.path, JOURNAL_LINES * 2))
                with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                    handle.write("\n".join(lines) + "\n")
                self._count += len(lines)
                if self._count > JOURNAL_LINES * 2:
                    kept = read_journal(self.path)
                    with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
                        handle.write("\n".join(kept) + "\n")
                    self._count = len(kept)
            except OSError:
                pass


def _stamp():
    now = time.time()
    return time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"


def _note(name, taken):
    """A photo's header extras (step 4): its file's name, and when it was taken (a datetime or seconds since 1970)."""
    out = {}
    if name is not None:
        # The line's own rule: no control or format characters (a direction mark can make "gpj.exe" read "exe.jpg"),
        # and no lone surrogates (a file name that isn't UTF-8 on Linux). Spaces stay, a Japanese "　" too.
        text = "".join(ch for ch in str(name) if unicodedata.category(ch) not in ("Cc", "Cf", "Cs")).strip()
        if text:
            out["name"] = text[-p.PHOTO_NAME_CHARS:]
    if taken is not None:
        seconds = taken.timestamp() if hasattr(taken, "timestamp") else float(taken)
        if seconds == seconds and abs(seconds) < 1e11:
            out["taken"] = int(round(seconds * 1000))
    return out


def _print_log(text):
    """The default log: a terminal that can't show a character gets a "?" there, never a crash."""
    line = f"[{_stamp()}] {text}\n"  # one write with its end: two threads' lines never run together
    try:
        sys.stdout.write(line)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        sys.stdout.write(line.encode(encoding, "replace").decode(encoding, "replace"))
    sys.stdout.flush()


def claim_file(key_file):
    """Step 5: where a unit keeps its claim code, beside its key."""
    return f"{key_file}.claim"


def next_key_file(key_file):
    """Step 5: where a unit keeps the new key the line gave it for its owner, beside the old one, until the line has
    taken it once (then it is the key: the old one opens nothing any more)."""
    return f"{key_file}.next"


# A device's key: cdk1.<its id, 32 hex>.<43 base64url characters> (devices/PROTOCOL.md §1).
_KEY = re.compile(r"^cdk1\.([0-9a-f]{32})\.([A-Za-z0-9_-]{43})$")


def _read_text(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip() or None
    except FileNotFoundError:
        return None


def claim_code(key_file):
    """A unit's claim code (K7Q2-9FM4-X8PD), or None for a device paired the usual way."""
    try:
        with open(claim_file(key_file), encoding="utf-8") as handle:
            return handle.read().strip() or None
    except FileNotFoundError:
        return None


def _keep(path, text):
    """Writes a key or a code whole or not at all (a new file, then moved over the old one), readable by its owner
    only: a power cut while it is written never leaves half a key."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    temporary = f"{path}.tmp"
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        handle.write(text + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


def load_or_pair(line, key_file, code, name, about="", lib=LIB, log=_print_log):
    """The device's key: read from its file, else got by pairing with the code (POST /v1/pair) and saved there.
    Step 5: with a product's factory code, the device becomes one of its units: its claim code is kept beside its key."""
    try:
        with open(key_file, encoding="utf-8") as handle:
            key = handle.read().strip()
            if key:
                return key
    except FileNotFoundError:
        pass
    if not code:
        raise PairError("no key yet: give the code from the app (Settings → Devices → Add a device)")
    body = json.dumps({"code": code, "name": name, "lib": lib, "about": about}).encode()
    request = urllib.request.Request(f"{line}/v1/pair", data=body, method="POST", headers=line_headers())
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            answer = json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        try:
            why = json.loads(error.read().decode()).get("error", "")
        except Exception:
            why = ""
        if why == "bad_code":
            raise PairError("the code didn't work: it works once and for 10 minutes. Get a new one in the app") from None
        if why == "full":
            raise PairError("this product has made all the units it may") from None
        raise ConnectionError(f"pairing: the line answered {error.code} {why}".strip()) from None
    key = answer["key"]
    _keep(key_file, key)
    if answer.get("unit") and answer.get("claim"):
        _keep(claim_file(key_file), str(answer["claim"]))
        log(f"made a unit of {answer.get('name') or name}: key saved in {key_file}, claim code {answer['claim']} "
            f"(on its sticker or its screen)")
        return key
    log(f"paired as {answer.get('name') or name}: key saved in {key_file}")
    return key


def reset_unit(line, key_file, timeout=10):
    """Step 5: gives a unit back to nobody (its reset button held): its owner loses it and what chrysty kept for it;
    the unit keeps its key and waits for its next owner, who adds it with the same claim code. Returns whether someone
    had it. Only a unit: a device paired the usual way is removed by its owners, in the app. A new key the line gave it
    and the line may already have taken is tried first, then its key."""
    newer = _read_text(next_key_file(key_file))
    with open(key_file, encoding="utf-8") as handle:
        key = handle.read().strip()
    if newer and newer != key:
        try:
            return _reset_with(line, newer, timeout)
        except LineRefused:
            pass
    return _reset_with(line, key, timeout)


def _reset_with(line, key, timeout):
    request = urllib.request.Request(f"{line.rstrip('/')}/v1/reset", data=b"{}", method="POST",
                                     headers=line_headers({"Authorization": f"Bearer {key}"}))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        try:
            why = json.loads(error.read().decode()).get("error", "")
        except Exception:
            why = ""
        if why == "not_unit":
            raise LineRefused("only a unit made with a factory code resets itself: remove this device in the app", "not_unit") from None
        raise ConnectionError(f"reset: the line answered {error.code} {why}".strip()) from None
    return bool(answer.get("released"))


class Device:
    def __init__(self, code=None, name="Device", line=None, key_file=None, about="", stop_after=None, log=None, talk=None,
                 speaker=True, live=False):
        # CHRYSTY_CODE: the pairing code from the environment (a container, `chrysty start`, `chrysty check`).
        self.code = code or os.environ.get("CHRYSTY_CODE") or None
        self.name = name[:40]
        self.about = about[:200]
        self.line = (line or os.environ.get("CHRYSTY_LINE") or DEFAULT_LINE).rstrip("/")
        self.key_file = key_file or os.path.join(home(), f"{_slug(name)}.key")
        self.stop_after = (p.STOP_AFTER_MS / 1000) if stop_after is None else float(stop_after)
        # Every line it says goes to its log (yours, or the terminal) and to its own journal (`chrysty doctor`).
        self.journal = Journal(journal_path(self.key_file))
        printer = log or _print_log
        self._print = printer

        def _log(text):
            printer(text)
            self.journal.write(text)

        self._log = _log
        self._commands = {}
        self._on_stop = []
        self._lock = threading.RLock()
        self._wake = threading.Condition(self._lock)
        self._readings = {}
        self._unsent = {}
        self._events = collections.deque(maxlen=100)
        self._declared = {}
        self._health_events = set()
        self._declared_readings = {}
        self._photo_out = None
        self._photo_sig = None
        self._photo_sent_at = 0.0
        self._kept = collections.deque()  # queue_photo's photos, in order
        self._settling = []  # (photo, sent at): sent, a second for the line to refuse it
        self._last_sent_kept = False
        self._queue = collections.deque()
        self._running = None
        self._stopped_ids = set()
        self._moving = False
        self._sent_moving = None
        self._ws = None
        self._welcomed = False
        self._limits = dict(p.DEFAULT_LIMITS)
        self._last_news = 0.0
        self._closed = threading.Event()
        self.stopping = threading.Event()
        self.connected = threading.Event()
        self.device_id = None
        self.failure = None
        self._threads = []
        # Push to talk (step 4): the rate it listens at (0: it doesn't), whether it plays the answer, and both ways' queues.
        if talk and int(talk) not in p.TALK_RATES:
            raise ValueError(f"talk: a rate of {', '.join(str(rate) for rate in p.TALK_RATES)} samples a second")
        self._talk_rate = int(talk) if talk else 0
        self._speaker = bool(speaker)
        self._talk_on = False        # the line took it (its welcome says so)
        self._talk_out = collections.deque()   # samples to send, then {"t": "talk", "end": True}
        self._talk_lost = False      # this talk can't reach the line any more (offline): the rest is dropped
        self._talk_held = 0          # bytes of this talk so far
        self._voice_in = collections.deque()   # what the line says back: ("say", rate, samples), ("said", …), ("talk", …)
        self._say_id = None          # the answer being spoken (its talk's id)
        self._hushed = None          # an answer stopped (a Stop, a new talk): its pieces still on their way are dropped
        self._on_say = []
        self._on_said = []
        self._on_talk = []
        # Live talk: whether it talks live (its hello says so), whether the line took it, and the talk going on.
        self._live_wanted = bool(live)
        self._live_on = False
        # Step 5, devices people buy: a unit's claim code (None: a device paired the usual way), whether nobody has
        # claimed it (its line waits; show the code), and a close after which it comes back at once (claimed, released).
        self.claim = claim_code(self.key_file)
        self.unclaimed = False
        self._waiting = False
        self._again_now = False
        self._on_unclaimed = []
        # Its key now, whether it is the new one the line gave it (not taken once yet), and a new one that can't be
        # dropped (its file can't be removed): tried no more.
        self._key_now = None
        self._using_next = False
        self._skip_next = False
        self._live_talk = None

    # ── What the maker writes ────────────────────────────────────────────────────────────────────────────────────

    def talk(self, samples):
        """What the microphone hears while the push-to-talk button is held: raw 16-bit little-endian samples, one
        channel, at the rate given to Device(talk=...). Call it with each new piece; talk_end() when the button is let
        go. At most 30 seconds a talk (past them, the line says why and drops it)."""
        if not self._talk_rate:
            raise ValueError("this device doesn't talk: Device(..., talk=16000)")
        data = bytes(samples)
        if len(data) % 2:
            raise ValueError("talk: 16-bit samples (an even number of bytes)")
        if not data:
            return
        with self._wake:
            if self._talk_lost:
                return
            if not self.connected.is_set() or not self._talk_on:
                self._talk_lost = True
                self._voice_in.append(("talk", {"state": "failed", "why": "offline" if not self.connected.is_set() else "no_talk"}))
                self._wake.notify_all()
                return
            if not self._talk_held:
                self._hush()  # talking over the answer stops it (the line stops sending it too)
            self._talk_held += len(data)
            self._talk_out.append(data)
            self._wake.notify_all()

    def talk_end(self, cancel=False):
        """The button let go: what it said goes to its agent as a voice message (cancel=True: nothing goes)."""
        if not self._talk_rate:
            raise ValueError("this device doesn't talk: Device(..., talk=16000)")
        with self._wake:
            lost, held = self._talk_lost, self._talk_held
            self._talk_lost, self._talk_held = False, 0
            if lost or not held:
                return
            self._talk_out.append({"t": "talk", "end": True, **({"cancel": True} if cancel else {})})
            self._wake.notify_all()

    def on_say(self, fn):
        """fn(samples, rate): a piece of the answer, as it is spoken (16-bit samples, one channel): play it. The pieces
        come a little ahead of time (at most a second), so a short buffer keeps it smooth. A Stop ends it."""
        self._on_say.append(fn)
        return fn

    def on_said(self, fn):
        """fn(words, spoken): the answer's words once it is over (spoken: whether its sound came too)."""
        self._on_said.append(fn)
        return fn

    def live(self, mic, speaker, camera=None, on_change=None, camera_every=1.0, remove_echo=True):
        """Someone at the device pressed its talk button: a live talk with its agent, as a phone call (chrysty/live.py
        says what mic, speaker and camera are). Returns the talk (talk.end() hangs up); one at a time.
        remove_echo=False for a microphone that already takes the speaker's echo out: it is then never touched."""
        if not self._live_wanted:
            raise ValueError("this device doesn't talk live: Device(..., live=True)")
        from .live import LiveTalk

        with self._wake:
            if self._live_talk is not None:
                raise ValueError("a live talk is already going on: end it first")
            talk = LiveTalk(self, mic, speaker, camera=camera, on_change=on_change, camera_every=camera_every, remove_echo=remove_echo)
            self._live_talk = talk
        talk._start()
        return talk

    def on_talk(self, fn):
        """fn(state, why, ms): "heard" (it went to the agent, `ms` long) or "failed" (`why`: too_short, too_long,
        too_many, no_consent, offline, try_later…)."""
        self._on_talk.append(fn)
        return fn

    def command(self, name, about="", risky=None, moves=True, limit=None, args=None):
        """Offers a command. risky=True waits for its owner's tap in the app; not marked (None), chrysty's AI judges it.
        moves=False for a command that doesn't move the device (it isn't stopped when the line drops)."""
        if not p.is_command_name(name):
            raise ValueError(f"command name {name!r}: small letters, digits and _, starting with a letter")
        if risky not in (True, False, None):
            raise ValueError("risky is True, False or None")

        def add(fn):
            names = list(args) if args is not None else [
                param.name for param in inspect.signature(fn).parameters.values()
                if param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
            ]
            for arg in names:
                if not p.is_command_name(arg):
                    raise ValueError(f"argument {arg!r} of {name}: small letters, digits and _")
            if len(names) > p.ARGS:
                raise ValueError(f"{name}: at most {p.ARGS} arguments")
            if len(self._commands) >= p.COMMANDS and name not in self._commands:
                raise ValueError(f"at most {p.COMMANDS} commands")
            seconds = None if limit is None else max(1, min(p.COMMAND_SECONDS_MAX, int(limit)))
            self._commands[name] = _Command(name, about[: p.ABOUT_CHARS], names, risky, bool(moves), seconds, fn)
            return fn

        return add

    def on_unclaimed(self, fn):
        """Step 5: `fn(claim_code)` when nobody has claimed this unit yet (new, or given back): show the code on its
        screen, so its next owner can add it. Once someone has, it connects as their device (`connected`)."""
        self._on_unclaimed.append(fn)
        return fn

    def reset(self):
        """Step 5: its reset button held: gives this unit back to nobody (see reset_unit). Returns whether someone had it."""
        return reset_unit(self.line, self.key_file)

    def on_stop(self, fn):
        """fn(why) runs when the device must stop: "stop" (someone pressed Stop), "line_lost", or "limit" (a command that
        moves ran past its time)."""
        self._on_stop.append(fn)
        return fn

    def reading(self, name, value):
        """Sends a reading when it changed (battery, temperature…). The app shows it in under a second."""
        if not p.is_reading_name(name):
            raise ValueError(f"reading name {name!r}: small letters, digits and _, starting with a letter")
        value = p.reading_value(value)
        with self._wake:
            if name not in self._readings and len(self._readings) >= p.READING_NAMES:
                raise ValueError(f"at most {p.READING_NAMES} readings")
            if name in self._readings and self._readings[name] == value and type(self._readings[name]) is type(value):
                return
            self._readings[name] = value
            self._unsent[name] = value
            self._wake.notify_all()
        self._kick()

    def readings(self, **values):
        for name, value in values.items():
            self.reading(name, value)

    def declare_event(self, name, about="", health=False):
        """Says this device sends this event (stuck, door_open…) and what it means. Its agent offers it, so people can be
        told by themselves when it happens ("when you're stuck, tell me"), with the photo sent with it. A health event (a
        pill box opened, a fall, a missed dose…) waits for an owner's yes in the app, like a health reading: until then
        the line keeps none of it and tells nobody. Before run()."""
        if not p.is_reading_name(name):
            raise ValueError(f"event name {name!r}: small letters, digits and _, starting with a letter")
        if health not in (True, False):
            raise ValueError("health is True or False")
        if name not in self._declared and len(self._declared) >= p.EVENTS:
            raise ValueError(f"at most {p.EVENTS} events")
        self._declared[name] = str(about)[: p.EVENT_ABOUT_CHARS]
        # Once a health event, always one: declared again without the mark (another part of the device sending the
        # same name), it still waits for an owner's yes.
        if health:
            self._health_events.add(name)
        return self

    def declare_reading(self, name, unit="", about="", health=False):
        """Says what a reading is: its unit ("kg", "°C", "%"), what it means, and whether it is a health reading. Its
        agent then says "72.4 kg", shows how it went ("how did my weight go this month?"), and people can be told when it
        crosses a line ("tell me when the fridge is above 8 °C"). A health reading (weight, blood pressure, heart rate,
        oxygen, body temperature…) is kept only after an owner of the device says yes in the app: until then the line
        keeps none of it. Before run()."""
        if not p.is_reading_name(name):
            raise ValueError(f"reading name {name!r}: small letters, digits and _, starting with a letter")
        if health not in (True, False):
            raise ValueError("health is True or False")
        if name not in self._declared_readings and len(self._declared_readings) >= p.READING_NAMES:
            raise ValueError(f"at most {p.READING_NAMES} readings")
        unit = "".join(ch for ch in str(unit or "") if ch.isprintable()).strip()
        # Once a health reading, always one: declared again without the mark (a sensor sending the same name as the
        # scale), it still waits for an owner's yes.
        was = self._declared_readings.get(name)
        self._declared_readings[name] = {
            "name": name,
            "unit": unit[: p.READING_UNIT_CHARS],
            "about": str(about or "")[: p.READING_ABOUT_CHARS],
            "health": bool(health) or bool(was and was["health"]),
        }
        return self

    def event(self, name, **data):
        """Something that happened (stuck, door opened…), with a few details."""
        if not p.is_reading_name(name):
            raise ValueError(f"event name {name!r}: small letters, digits and _")
        if len(json.dumps(data, default=str).encode()) > p.EVENT_DATA_BYTES:
            raise ValueError(f"an event's details are at most {p.EVENT_DATA_BYTES} bytes")
        with self._wake:
            self._events.append({"t": "e", "n": name, "d": json.loads(json.dumps(data, default=str))})
            self._wake.notify_all()
        self._kick()

    def photo(self, image, force=False, name=None, taken=None):
        """Sends a photo (JPEG, PNG or WebP bytes; with Pillow, also a PIL image or a numpy array) only when the picture
        changed since the last one sent, unless force=True. Returns True when it will be sent. Only the newest waits: for
        every photo of a batch, in order, use queue_photo. `name` (its file's) and `taken` (when the camera took it: a
        datetime or seconds since 1970) go with it. Its hidden details (a place, a camera's serial number) never leave:
        only its orientation."""
        data, kind, size = _photo_bytes(image, self._limits["photoMaxBytes"])
        if data is None:
            self._log("photo skipped: not a JPEG, PNG or WebP, or too big")
            return False
        signature = _photo_signature(data)
        with self._wake:
            if not force and self._photo_sig is not None and _same_picture(self._photo_sig, signature):
                return False
            self._photo_sig = signature
            self._photo_out = _Photo(data, kind, size, _note(name, taken))
            self._wake.notify_all()
        return True

    def queue_photo(self, image, name=None, taken=None, on_sent=None, timeout=None):
        """Sends this photo after the ones queued before it: none skipped or replaced (a folder, a scan, a batch). One a
        second at most (the line's limit), across a dropped line. Waits while 4 are queued (`timeout`: seconds, None for
        as long as it takes). False when it can't go (not a JPEG, PNG or WebP; too big without Pillow) or wasn't queued
        in time. `on_sent(ok, why)` is called from the library's thread: ok once the line has it, else the line's
        reason (`photo_too_big`, `bad_photo`); a photo the line was still taking when it dropped goes again."""
        data, kind, size = _photo_bytes(image, self._limits["photoMaxBytes"])
        if data is None:
            return False
        item = _Photo(data, kind, size, _note(name, taken), on_sent)
        end = None if timeout is None else time.monotonic() + timeout
        with self._wake:
            while len(self._kept) >= _KEPT_MAX and not self._closed.is_set():
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    return False
                self._wake.wait(0.25 if left is None else min(0.25, left))
            if self._closed.is_set():
                return False
            self._kept.append(item)
            self._wake.notify_all()
        return True

    def photos_waiting(self):
        """Queued photos the line doesn't have yet."""
        with self._wake:
            return len(self._kept) + len(self._settling)

    def wait_photos(self, timeout=None):
        """Waits until the line has every queued photo. False after `timeout` seconds, or when closed first."""
        end = None if timeout is None else time.monotonic() + timeout
        with self._wake:
            while self._kept or self._settling:
                left = None if end is None else end - time.monotonic()
                if self._closed.is_set() or (left is not None and left <= 0):
                    return False
                self._wake.wait(0.25 if left is None else min(0.25, left))
        return True

    def moving(self, on=True):
        """Marks the device as moving (or not) outside a command: while it moves, it stops by itself when the line drops."""
        with self._wake:
            self._moving = bool(on)
            self._wake.notify_all()
        self._kick()

    def _kick(self):
        """Sends what waits now, from the caller's thread, rather than at the line thread's next look (up to 50 ms). Not
        from the line thread itself (a queued photo's on_sent): it is in the middle of sending."""
        if threading.current_thread() is getattr(self, "_line_thread", None):
            return
        ws = self._ws
        if ws is not None and self._welcomed:
            self._send_out(ws, self._armed())

    # ── Running ──────────────────────────────────────────────────────────────────────────────────────────────────

    def start(self):
        if self._threads:
            return self
        for target in (self._line_loop, self._command_loop) + ((self._voice_loop,) if self._talk_rate else ()):
            thread = threading.Thread(target=target, name=f"chrysty-{target.__name__}", daemon=True)
            thread.start()
            self._threads.append(thread)
        self._line_thread = self._threads[0]
        return self

    def run(self):
        """Connects (pairing with the code on the first run) and keeps the line open until close() or Ctrl+C."""
        self.start()
        try:
            while not self._closed.wait(0.25):
                pass
        except KeyboardInterrupt:
            self.close()
        if self.failure:
            raise self.failure

    def close(self, wait=0.0):
        """Closes the line. `wait`: seconds to give the command running to end first (it sees `stopping`)."""
        talk = self._live_talk
        if talk is not None:
            talk.end()
            talk.wait(3.0)  # its live.end goes out on the line before the line closes
        self._closed.set()
        with self._wake:
            if self._running:
                self.stopping.set()
            self._wake.notify_all()
        ws = self._ws
        if ws:
            ws.close(1000, "bye")
        if wait > 0:
            for thread in self._threads:
                if thread.name == "chrysty-_command_loop" and thread is not threading.current_thread():
                    thread.join(wait)

    # ── Pairing ──────────────────────────────────────────────────────────────────────────────────────────────────

    def _key(self):
        # Step 5: a new key the line gave it for its owner, not taken once yet, is tried first (the old one stays).
        newer = None if self._skip_next else _read_text(next_key_file(self.key_file))
        self._using_next = bool(newer)
        self._key_now = newer or load_or_pair(self.line, self.key_file, self.code, self.name, self.about, LIB, self._log)
        return self._key_now

    def _new_key(self, key):
        """Step 5: the line gives this unit a new key for its owner's time. Kept beside the old one, and the line opened
        again with it at once; the old one goes once the line has taken the new one (a unit that loses power before then
        still opens its line with the old one, and is given another). Returns whether it was kept."""
        given = _KEY.match(key) if isinstance(key, str) else None
        mine = _KEY.match(self._key_now or "")
        if not given or not mine or given.group(1) != mine.group(1) or key == self._key_now:
            self._log("line: a new key that isn't for this device, ignored")
            return False
        try:
            _keep(next_key_file(self.key_file), key)
        except OSError as error:
            self._log(f"line: can't keep a new key ({error}), it keeps its old one")
            return False
        self._skip_next = False
        self._log("a new key for its owner: opening its line with it")
        return True

    def _took_new_key(self):
        """Step 5: the line took the new key once: it is the key now; the old one opens nothing any more."""
        self._using_next = False
        try:
            os.replace(next_key_file(self.key_file), self.key_file)
            self._log("its new key works: the old one opens nothing now")
        except OSError as error:
            self._log(f"its new key works, but can't replace the old one ({error}): it is tried first each time")

    def _drop_new_key(self):
        """Step 5: the line didn't take the new key (it gave another since): back to the old one."""
        self._using_next = False
        try:
            os.remove(next_key_file(self.key_file))
        except FileNotFoundError:
            pass
        except OSError:
            self._skip_next = True
        self._log("its new key wasn't taken: opening its line with its old one")

    # ── The line ─────────────────────────────────────────────────────────────────────────────────────────────────

    def _line_loop(self):
        backoff = 0.5
        while not self._closed.is_set():
            try:
                key = self._key()
                url = self.line.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/v1/line"
                ws = WebSocket(url, headers={"Authorization": f"Bearer {key}", "User-Agent": f"chrysty-{LIB}"}, subprotocols=[p.SUBPROTOCOL])
            except PairError as error:
                self._fail(error)
                return
            except HandshakeError as error:
                if error.status == 401 and self._using_next:
                    self._drop_new_key()
                    continue
                if error.status == 401:
                    self._fail(LineRefused("the line refused this device's key: pair it again with a new code", "bad_key"))
                    return
                wait = 30 if error.status == 429 else backoff
                self._log(f"line: answered {error.status}, trying again in {wait:.1f} s")
                self._offline(wait)
                backoff = min(backoff * 2, 30)
                continue
            except (OSError, ConnectionError) as error:
                self._log(f"line: can't reach it ({error}), trying again in {backoff:.1f} s")
                self._offline(backoff * random.uniform(0.8, 1.2))
                backoff = min(backoff * 2, 30)
                continue
            try:
                welcomed = self._session(ws)
            except LineRefused as error:
                self._fail(error)
                return
            finally:
                self._ws = None
                self._welcomed = False
                self.connected.clear()
                ws.abort()
                self._photos_again()
                self._talk_dropped()
                if self._armed():  # the line is gone: a device that moves stops now, not after the next try
                    self._stop("line_lost")
            if welcomed:
                backoff = 0.5
            if self._again_now:  # step 5: claimed, or given back: it comes back at once
                self._again_now = False
                backoff = 0.5
                if not self._closed.is_set():
                    self._offline(random.uniform(0.1, 0.4))
                continue
            if not self._closed.is_set():
                self._offline(backoff * random.uniform(0.8, 1.2))
                backoff = min(backoff * 2, 30)

    def _offline(self, seconds):
        """Waits between tries to reach the line. A device that moves meanwhile stops: no line could stop it."""
        deadline = time.monotonic() + seconds
        while not self._closed.is_set():
            if self._armed():
                self._stop("line_lost")
            left = deadline - time.monotonic()
            if left <= 0:
                return
            self._closed.wait(min(0.05, left))

    def _fail(self, error):
        self.failure = error
        self._log(f"stopped for good: {error}")
        if self._armed():
            self._stop("line_lost")
        talk = self._live_talk
        if talk is not None:  # removed from its app while someone talks at it: the talk ends now, and says why
            talk._refused(getattr(error, "why", None) or "stopped")
        self._closed.set()

    def _armed(self):
        running = self._running
        command = self._commands.get(running["name"]) if running else None
        return self._moving or bool(command and command.moves and running["id"] not in self._stopped_ids)

    def _session(self, ws):
        """One open line: hello, then messages both ways until it drops. Returns whether it was welcomed."""
        self._ws = ws
        if self._armed():  # it started moving while the line was being reached
            self._stop("line_lost")
        self._last_news = time.monotonic()
        opened = self._last_news
        last_ping = 0.0
        stopped_for_silence = False
        self._waiting = False
        try:
            ws.send_text(json.dumps({
                "t": "hello", "v": p.PROTOCOL_VERSION, "lib": LIB, "name": self.name, "about": self.about,
                "beat": p.PING_IDLE_MS, "moving": self._armed(),
                "commands": [command.hello() for command in self._commands.values()],
                "events": [
                    {"name": name, "about": about, **({"health": True} if name in self._health_events else {})}
                    for name, about in self._declared.items()
                ],
                **({"readings": list(self._declared_readings.values())} if self._declared_readings else {}),
                **({"talk": {"rate": self._talk_rate, **({} if self._speaker else {"say": False})}} if self._talk_rate else {}),
                **({"live": True} if self._live_wanted else {}),
            }))
        except (OSError, Closed) as error:  # gone as it opened: tried again, like any line that drops
            self._log(f"line: closed ({error})")
            return False
        # The 2-second stop lands inside the 2 seconds even when the line's last word came just before it went: a
        # clock tick early (Windows wakes a waiting thread up to ~16 ms late).
        stop_at = max(0.0, self.stop_after - _STOP_EARLY)
        while not self._closed.is_set():
            now = time.monotonic()
            armed = self._armed()
            quiet = now - self._last_news
            # The 2-second stop: chrysty is never the part that keeps the device safe.
            if armed and quiet > stop_at and not stopped_for_silence:
                stopped_for_silence = True
                self._stop("line_lost")
            if quiet <= stop_at:
                stopped_for_silence = False
            # A line that went quiet is dropped and opened again (soon after a stop for silence).
            if quiet > (self.stop_after + 1.0 if armed or stopped_for_silence else p.PING_IDLE_MS * 3 / 1000 + 2):
                self._log("line: no news, opening it again")
                return self._welcomed
            if not self._welcomed and not self._waiting and now - opened > p.HELLO_MS / 1000:
                self._log("line: no welcome, opening it again")
                return False
            if now - last_ping >= (p.PING_MOVING_MS if armed else p.PING_IDLE_MS) / 1000:
                last_ping = now
                self._send_text(ws, p.PING)
            self._past_limit(now)
            if self._welcomed:
                self._send_out(ws, armed)
            try:
                # While it moves, wake right at the 2-second mark, not up to a poll later.
                got = ws.recv(max(0.0, min(0.05, stop_at - quiet)) if armed and not stopped_for_silence else 0.05)
            except Closed as closed:
                return self._closed_by_line(closed)
            if got is None:
                continue
            self._last_news = time.monotonic()
            if got == "":
                continue
            opcode, payload = got
            if opcode == 0x2:
                said = p.read_frame(payload)
                if said and said[0].get("t") == "say" and self._talk_rate:
                    rate = said[0].get("rate") if isinstance(said[0].get("rate"), int) else p.SAY_RATE
                    answer = said[0].get("id")
                    with self._wake:
                        if answer is None or answer != self._hushed:
                            self._say_id = answer
                            self._voice_in.append(("say", rate, said[1]))
                            self._wake.notify_all()
                continue
            if opcode != 0x1:
                continue
            text = payload.decode("utf-8", "replace")
            if text == p.PONG:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("t") == "key":
                if self._new_key(message.get("key")):
                    # Step 5: the line opens again at once, with the new key.
                    self._again_now = True
                    try:
                        ws.close(1000, "new key")
                    except Exception:
                        pass
                    return self._welcomed
                continue
            self._from_line(ws, message)
            if isinstance(message, dict) and message.get("t") == "bye":
                # The line says why, then closes: act on the why at once, as its close would (a close can stay stuck
                # behind a proxy that keeps the connection open).
                why = str(message.get("why") or "")
                return self._closed_by_line(Closed(_BYE_CLOSE.get(why, 1000), str(message.get("detail") or why)))
        return self._welcomed

    def _closed_by_line(self, closed):
        code = closed.code
        if code == p.CLOSE_CLAIMED:
            self._log("claimed: connecting as its owner's device")
            self._again_now = True
            return self._welcomed
        # A unit keeps its key: given back (its owner removed it, or it was reset), it is nobody's and waits.
        if code == p.CLOSE_RELEASED:
            self._log("nobody's now: waiting for its next owner")
            self._again_now = True
            return self._welcomed
        # Step 5: the new key refused (the line gave another since): the old one opens its line again, at once.
        if code == p.CLOSE_BAD_KEY and self._using_next:
            self._drop_new_key()
            self._again_now = True
            return self._welcomed
        if code in (p.CLOSE_BAD_KEY, p.CLOSE_REMOVED):
            if code == p.CLOSE_REMOVED:
                # Removed for good (a unit too, once its maker's app is gone): its keys and claim code mean nothing now.
                for path in (self.key_file, next_key_file(self.key_file), claim_file(self.key_file)):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            if code == p.CLOSE_REMOVED:
                raise LineRefused("removed from its app", "removed")
            raise LineRefused("the line refused this device's key: pair it again", "bad_key")
        if code == p.CLOSE_BAD_HELLO:
            raise LineRefused(f"the line can't read this device's commands: {closed.reason}", "bad_hello")
        if code == p.CLOSE_REPLACED:
            raise LineRefused("another copy of this device opened its line (the same key runs twice)", "replaced")
        if code == p.CLOSE_OFF:
            self._log("line: devices are switched off for this app's owner, trying again in a minute")
            self._offline(60)
        elif not self._closed.is_set():  # closed by close(): nothing to say
            self._log(f"line: closed ({code} {closed.reason})".strip())
        return self._welcomed

    def _from_line(self, ws, message):
        kind = message.get("t")
        if kind == "unclaimed":
            # Step 5: nobody has claimed this unit yet: the line waits with it; its screen shows its claim code.
            self._waiting = True
            self.unclaimed = True
            self._log(f"not claimed yet: claim code {self.claim}" if self.claim else "not claimed yet: its claim code is on its sticker")
            for fn in list(self._on_unclaimed):
                try:
                    fn(self.claim)
                except Exception as error:  # the device's own code: never the line's problem
                    self._log(f"on_unclaimed: {error}")
        elif kind == "welcome":
            if self._using_next:
                self._took_new_key()
            self._welcomed = True
            self.unclaimed = False
            self.device_id = message.get("device")
            self._limits.update({k: v for k, v in (message.get("limits") or {}).items() if k in self._limits})
            with self._wake:
                self._unsent.update(self._readings)
                self._talk_on = isinstance(message.get("talk"), dict)
            if self._talk_rate and not self._talk_on:
                self._log("line: push to talk isn't on for this device")
            self._live_on = isinstance(message.get("live"), dict)
            if self._live_wanted and not self._live_on:
                self._log("line: live talk isn't on for this device")
            self._sent_moving = None
            self.connected.set()
            self._log(f"connected as {message.get('name') or self.name}")
        elif kind == "do":
            self._arrived(ws, message)
        elif kind == "stop":
            self._stop("stop", message.get("by"))
        elif kind == "slow":
            self._log("line: too many messages, slowing down")
            self._closed.wait(1.0)
        elif kind == "err":
            why = str(message.get("why") or "")
            self._log(f"line: {why}")
            if why in ("photo_too_soon", "photo_too_big", "bad_photo"):
                self._photo_refused(why)
        elif kind == "bye":
            if message.get("why") not in (None, "silent"):
                self._log(f"line: bye ({message.get('why')}{': ' + message['detail'] if message.get('detail') else ''})")
        elif kind == "name":
            self._log(f"renamed {message.get('name')}")
        elif kind in ("live", "live.end"):
            talk = self._live_talk
            if talk is not None:
                talk._from_line(kind, message)
        elif kind in ("talk", "said") and self._talk_rate:
            with self._wake:
                self._voice_in.append((kind, message))
                self._wake.notify_all()

    def _arrived(self, ws, message):
        command_id = str(message.get("id", ""))[:40]
        name = message.get("name")
        self._send_text(ws, json.dumps({"t": "ack", "id": command_id}))
        if name not in self._commands:
            self._send_text(ws, json.dumps({"t": "done", "id": command_id, "ok": False, "err": "unknown_command"}))
            return
        args = message.get("args") if isinstance(message.get("args"), dict) else {}
        limit = message.get("limit")
        if not isinstance(limit, int) or isinstance(limit, bool):
            limit = self._commands[name].limit or self._limits.get("commandSeconds") or 30
        seconds = max(1, min(p.COMMAND_SECONDS_MAX, int(limit)))
        with self._wake:
            self._queue.append({"id": command_id, "name": name, "args": args, "by": message.get("by"), "seconds": seconds})
            self._wake.notify_all()

    def _hush(self):
        """The answer being spoken stops here: its pieces not played yet, and those still on their way, are dropped.
        Called with self._wake held."""
        self._hushed = self._say_id
        if self._voice_in:
            self._voice_in = collections.deque(item for item in self._voice_in if item[0] != "say")

    def _stop(self, why, by=None):
        with self._wake:
            dropped = list(self._queue)
            self._queue.clear()
            running = self._running
            if running:
                self._stopped_ids.add(running["id"])
            self._moving = False
            self.stopping.set()
            # Push to talk: the answer being spoken stops with everything else (its pieces not played yet are dropped).
            self._hush()
        self._log("stopped: " + ("line lost" if why == "line_lost" else f"Stop{' by ' + by if by else ''}"))
        for handler in self._on_stop:
            try:
                handler(why)
            except Exception as error:  # the maker's handler must never stop the stop
                self._log(f"on_stop: {error!r}")
        ws = self._ws
        for item in dropped:
            if ws:
                self._send_text(ws, json.dumps({"t": "done", "id": item["id"], "ok": False, "err": "stopped"}))

    def _past_limit(self, now):
        """A command still running past its time (its `limit`) is answered `timeout` now, as people already see it; one
        that moves is stopped (every on_stop handler hears "limit"), the way the Arduino library does."""
        with self._wake:
            running = self._running
            if not running or running["id"] in self._stopped_ids or now - running["started"] <= running["seconds"]:
                return
            self._stopped_ids.add(running["id"])
            running["answered"] = True
            command = self._commands.get(running["name"])
            moves = bool(command and command.moves)
            if moves:
                self._moving = False
                self.stopping.set()
        self._log(f"{running['name']} ran past its {running['seconds']} s")
        if moves:
            for handler in self._on_stop:
                try:
                    handler("limit")
                except Exception as error:  # the maker's handler must never stop the stop
                    self._log(f"on_stop: {error!r}")
        ws = self._ws
        if ws:
            self._send_text(ws, json.dumps({"t": "done", "id": running["id"], "ok": False, "err": "timeout"}))

    def _photos_again(self):
        """The line dropped: queued photos it may not have got go again, first, in order."""
        with self._wake:
            for item, _ in reversed(self._settling):
                self._kept.appendleft(item)
            self._settling.clear()
            self._wake.notify_all()

    def _photo_refused(self, why):
        """The line refused the last photo. A queued one: sent again after the gap (too soon), or its on_sent hears why.
        A live one is only the newest anyway: the next change replaces it."""
        with self._wake:
            if not self._last_sent_kept or not self._settling:
                return
            item, _ = self._settling.pop()
            if why == "photo_too_soon":
                self._kept.appendleft(item)
                self._photo_sent_at = time.monotonic()
                return
        self._heard(item, False, why)

    def _heard(self, item, ok, why=None):
        if not ok:
            self._log(f"photo refused ({why}): {item.note.get('name') or 'a photo'}")
        if item.on_sent:
            try:
                item.on_sent(ok, why)
            except Exception as error:  # the maker's callback must never stop the line
                self._log(f"on_sent: {error!r}")

    def _live_send(self, message):
        """A live talk's message to the line (`live?`, `live.beat`, `live.end`): dropped while the line is down (the
        talk itself goes on in its room; the database ends it 90 s after the last beat)."""
        ws = self._ws
        if ws is not None and self._welcomed:
            self._send_text(ws, json.dumps(message))

    def _live_done(self, talk):
        with self._wake:
            if self._live_talk is talk:
                self._live_talk = None

    def _send_text(self, ws, text):
        try:
            ws.send_text(text)
        except (OSError, Closed):
            pass

    def _budget(self):
        """Messages the line takes now (its messagesPerSecond, with room to spare)."""
        now = time.monotonic()
        rate = max(1.0, self._limits["messagesPerSecond"] * 0.8)
        self._tokens = min(rate, getattr(self, "_tokens", rate) + (now - getattr(self, "_tokens_at", now)) * rate)
        self._tokens_at = now
        return int(self._tokens)

    def _send_out(self, ws, armed):
        """Readings (newest only), events, a photo (queue_photo's first, in order, then the newest live one), and the
        moving flag: whatever waits, within the line's limit."""
        budget = self._budget()
        if budget < 1:
            return
        settled = []
        with self._wake:
            readings = dict(list(self._unsent.items())[: p.READINGS_PER_MESSAGE])
            for name in readings:
                self._unsent.pop(name, None)
            events = [self._events.popleft() for _ in range(min(len(self._events), max(0, budget - 3)))]
            now = time.monotonic()
            # A queued photo the line didn't refuse within a second is in.
            while self._settling and now - self._settling[0][1] >= _SETTLE:
                settled.append(self._settling.pop(0)[0])
            photo, kept = None, False
            if now - self._photo_sent_at >= self._limits["photoMinMs"] / 1000 * _PHOTO_MARGIN:
                if self._kept:
                    photo, kept = self._kept.popleft(), True
                    self._settling.append((photo, now))
                    self._wake.notify_all()
                elif self._photo_out:
                    photo, self._photo_out = self._photo_out, None
                if photo:
                    self._photo_sent_at = now
                    self._last_sent_kept = kept
        talk = None
        if self._tokens - (1 if readings else 0) - len(events) - (1 if photo else 0) >= 2:
            with self._wake:
                talk = self._next_talk()
        self._tokens -= (1 if readings else 0) + len(events) + (1 if photo else 0) + (1 if armed != self._sent_moving else 0) + (1 if talk else 0)
        try:
            if armed != self._sent_moving:
                self._sent_moving = armed
                ws.send_text(json.dumps({"t": "moving", "on": armed}))
            if readings:
                ws.send_text(json.dumps({"t": "r", "r": readings}))
            for event in events:
                ws.send_text(json.dumps(event))
            if photo:
                ws.send_binary(photo.frame())
            if isinstance(talk, dict):
                ws.send_text(json.dumps(talk))
            elif talk:
                ws.send_binary(p.talk_frame(talk))
        except (OSError, Closed):
            with self._wake:
                for name, value in readings.items():
                    self._unsent.setdefault(name, value)
                if kept:  # never sent: it goes first again
                    self._settling = [entry for entry in self._settling if entry[0] is not photo]
                    self._kept.appendleft(photo)
        for item in settled:
            self._heard(item, True)

    def _next_talk(self):
        """The next talk frame (the samples waiting, at most TALK_FRAME_BYTES) or the let-go; None when nothing waits."""
        if not self._talk_out:
            return None
        if isinstance(self._talk_out[0], dict):
            return self._talk_out.popleft()
        out = bytearray()
        while self._talk_out and not isinstance(self._talk_out[0], dict) and len(out) < p.TALK_FRAME_BYTES:
            piece = self._talk_out.popleft()
            room = p.TALK_FRAME_BYTES - len(out)
            if len(piece) > room:
                self._talk_out.appendleft(piece[room:])
                piece = piece[:room]
            out += piece
        return bytes(out)

    def _talk_dropped(self):
        """The line went away in the middle of a talk: what it hadn't sent can't reach it any more."""
        with self._wake:
            if self._talk_out:
                self._talk_out.clear()
                self._talk_lost = self._talk_held > 0
                self._voice_in.append(("talk", {"state": "failed", "why": "line_lost"}))
                self._wake.notify_all()

    def _voice_loop(self):
        """The maker's push-to-talk handlers, on their own thread (playing sound never holds the line up), in order."""
        while not self._closed.is_set():
            with self._wake:
                while not self._voice_in and not self._closed.is_set():
                    self._wake.wait(0.5)
                if self._closed.is_set():
                    return
                item = self._voice_in.popleft()
            try:
                if item[0] == "say":
                    for fn in self._on_say:
                        fn(item[2], item[1])
                elif item[0] == "said":
                    words, spoken = str(item[1].get("words") or ""), item[1].get("spoken") is not False
                    if not self._on_said:
                        # Its words in the terminal only: the journal (a file that may go with a question) keeps none.
                        self._print(f"said: {words}" + ("" if spoken else " (words only)"))
                        self.journal.write("said a reply" + ("" if spoken else " (words only)"))
                    for fn in self._on_said:
                        fn(words, spoken)
                else:
                    state, why, ms = item[1].get("state"), item[1].get("why"), item[1].get("ms")
                    if not self._on_talk:
                        self._log(f"talk: {state}" + (f" {why}" if why else "") + (f" {ms} ms" if ms else ""))
                    for fn in self._on_talk:
                        fn(state, why, ms)
            except Exception as error:  # a handler's own mistake never stops the device
                self._log(f"voice handler: {error}")

    # ── Commands ─────────────────────────────────────────────────────────────────────────────────────────────────

    def _command_loop(self):
        while not self._closed.is_set():
            with self._wake:
                while not self._queue and not self._closed.is_set():
                    self._wake.wait(0.5)
                if self._closed.is_set():
                    return
                item = self._queue.popleft()
                self.stopping.clear()
                item["started"] = time.monotonic()
                self._running = item
            command = self._commands[item["name"]]
            try:
                value = command.fn(**{k: v for k, v in item["args"].items() if k in command.args})
                answer = {"t": "done", "id": item["id"], "ok": True, "v": value if isinstance(value, (str, int, float, bool)) or value is None else str(value)}
            except Exception as error:
                answer = {"t": "done", "id": item["id"], "ok": False, "err": f"{type(error).__name__}: {error}"[:200]}
            with self._wake:
                stopped = item["id"] in self._stopped_ids
                self._stopped_ids.discard(item["id"])
                self._running = None
            if item.get("answered"):
                continue  # answered `timeout` when its time was up
            if stopped:
                answer = {"t": "done", "id": item["id"], "ok": False, "err": "stopped"}
            ws = self._ws
            if ws:
                self._send_text(ws, json.dumps(answer))


# ── Photos ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _photo_bytes(image, max_bytes):
    """(bytes, type, (width, height) or None) for what was given, or (None, None, None). A JPEG goes without its hidden
    details (photos.clean_jpeg). One too big, or turned (its EXIF orientation), is made again upright and smaller with
    Pillow; without Pillow, too big is skipped and turned keeps its orientation."""
    data = image
    if not isinstance(image, (bytes, bytearray, memoryview)):
        try:
            from PIL import Image  # optional
        except ImportError:
            return None, None, None
        picture = image if isinstance(image, Image.Image) else Image.fromarray(image)
        picture = picture.convert("RGB")
        picture.thumbnail((1280, 1280))
        out = io.BytesIO()
        picture.save(out, format="JPEG", quality=80)
        data = out.getvalue()
    data = bytes(data)
    kind = p.photo_type(data)
    if kind is None:
        return None, None, None
    turned = kind == "image/jpeg" and ph.orientation(data) not in (None, 1)
    if len(data) > max_bytes or turned:
        made = _shrink(data, max_bytes)
        if made:
            return made
        if len(data) > max_bytes:
            return None, None, None
    if kind == "image/jpeg":
        data = ph.clean_jpeg(data)
    return data, kind, _photo_size(data)


def _shrink(data, max_bytes):
    """The picture upright, as a JPEG under max_bytes (1600 px first, then smaller), with Pillow; else None."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        picture = Image.open(io.BytesIO(data))
        picture.draft("RGB", (1600, 1600))  # a big JPEG read at a fraction of its size: fast, and little memory
        picture = ImageOps.exif_transpose(picture).convert("RGB")
    except Exception:
        return None
    for side, quality in ((1600, 85), (1280, 80), (1024, 70), (800, 60)):
        copy = picture.copy()
        copy.thumbnail((side, side))
        out = io.BytesIO()
        copy.save(out, format="JPEG", quality=quality)
        if out.tell() <= max_bytes:
            return out.getvalue(), "image/jpeg", copy.size
    return None


def _photo_size(data):
    try:
        from PIL import Image
        return Image.open(io.BytesIO(data)).size
    except Exception:
        return ph.size(data)


def _photo_signature(data):
    """A tiny grey picture to compare (with Pillow), else the bytes' hash."""
    try:
        from PIL import Image
        small = Image.open(io.BytesIO(data)).convert("L").resize((16, 16))
        return ("grey", small.tobytes())
    except Exception:
        return ("hash", hashlib.sha256(data).digest())


def _same_picture(a, b):
    if a[0] != b[0]:
        return False
    if a[0] == "hash":
        return a[1] == b[1]
    difference = sum(abs(x - y) for x, y in zip(a[1], b[1])) / len(a[1])
    return difference < 4  # out of 255: noise, not a change


if __name__ == "__main__":
    sys.exit("run: python -m chrysty pretend --code K7Q-29F")
