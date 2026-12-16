"""The device link's protocol, as the library keeps it.

A copy of mugen/src/lib/devices/protocol.ts (the app's and the line's): tests/device-link.test.mjs checks that the
numbers here equal the ones there. The full description: devices/PROTOCOL.md.
"""

import json
import re
import struct

PROTOCOL_VERSION = 1
SUBPROTOCOL = "chrysty.v1"
PING = "ping"
PONG = "pong"

# Sizes and limits (the line refuses more).
DEVICE_FRAME_BYTES = 65_536
READING_NAMES = 32
READINGS_PER_MESSAGE = 20
READING_STRING = 120
READING_UNIT_CHARS = 16
READING_ABOUT_CHARS = 200
EVENT_DATA_BYTES = 2_048
EVENTS = 30
EVENT_ABOUT_CHARS = 200
COMMANDS = 50
ARGS = 8
ABOUT_CHARS = 300
HELLO_MS = 10_000
ACK_MS = 3_000
STOP_AFTER_MS = 2_000
PING_MOVING_MS = 500
PING_IDLE_MS = 5_000
PHOTO_HEADER_BYTES = 1_024
COMMAND_SECONDS_MAX = 600
PHOTO_NAME_CHARS = 120

# seen_<label> (PROTOCOL.md section 3b): one event per label a device's own detector saw ("seen_cat"). The shared
# command names are SHARED_COMMANDS, below.
SEEN_PREFIX = "seen_"

# Push to talk (2026-12-15, step 4): what the device hears while its button is held (raw 16-bit little-endian samples,
# one channel, at a rate of TALK_RATES), at most TALK_SECONDS; and the answer, spoken, at SAY_RATE in say frames of at
# most SAY_FRAME_BYTES, sent at most SAY_AHEAD_MS ahead of when they play.
TALK_RATES = (8_000, 16_000)
TALK_SECONDS = 30
TALK_MIN_MS = 300
TALK_FRAME_BYTES = 32_768
TALK_PER_DAY = 200
SAY_RATE = 24_000
SAY_FRAME_BYTES = 8_192
SAY_AHEAD_MS = 1_000
SAY_CHARS = 600

# Close codes.
CLOSE_REPLACED = 4001
CLOSE_PROTOCOL = 4002
CLOSE_BAD_KEY = 4003
CLOSE_REMOVED = 4004
CLOSE_KICKED = 4005
CLOSE_TOO_MANY = 4006
CLOSE_SLOW = 4007
CLOSE_SILENT = 4008
CLOSE_OFF = 4009
CLOSE_BAD_HELLO = 4010
CLOSE_HELLO_TIMEOUT = 4011
# Step 5, devices people buy: someone claimed this unit (come back at once, as their device); it is nobody's again
# (its owner removed it, or it was reset: keep the key, come back and wait for the next owner).
CLOSE_CLAIMED = 4012
CLOSE_RELEASED = 4013

# Step 5: a product's factory code and a unit's claim code, in characters (the pairing code's letters).
FACTORY_CODE_LENGTH = 20
CLAIM_CODE_LENGTH = 12

# The line's defaults, until its welcome says otherwise.
DEFAULT_LIMITS = {
    "commandsPerSecond": 5,
    "messagesPerSecond": 50,
    "photoMaxBytes": 524_288,
    "photoMinMs": 1_000,
    "readingsFlushSeconds": 30,
    "eventsFlushSeconds": 2,
    "commandSeconds": 30,
}

# Shared names (2026-12-16, made for your device): commands that mean the same on every device, so chrysty's agents,
# apps and games use any maker's device the same way ("any robot with a camera and go_to"). A device names them only
# for what they say, with these arguments (more may follow, optional) and this `moves`. Stop is not one: every device
# already has the protocol's Stop (anyone's button) and the 2-second stop (PROTOCOL.md §5).
SHARED_COMMANDS = {
    "snap": {"args": [], "moves": False, "about": "Take a photo now and send it"},
    "say": {"args": ["words"], "moves": False, "about": "Say these words out loud"},
    "go_to": {"args": ["place"], "moves": True, "about": "Go to a place by its name"},
    "dock": {"args": [], "moves": True, "about": "Go back to its dock or charger"},
}

_COMMAND_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_READING_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def is_command_name(name):
    return isinstance(name, str) and bool(_COMMAND_NAME.match(name))


def is_reading_name(name):
    return isinstance(name, str) and bool(_READING_NAME.match(name))


def reading_value(value):
    """A reading as the line keeps it, or raises ValueError (a list, a dict, a long text, NaN)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("a reading must be a finite number")
        return value
    if isinstance(value, str):
        if len(value) > READING_STRING:
            raise ValueError(f"a text reading has at most {READING_STRING} characters")
        return value
    raise ValueError("a reading is a number, true/false, a short text or None")


def photo_type(data):
    """What a picture's first bytes say it is: image/jpeg, image/png, image/webp, or None."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def photo_frame(data, kind, width=None, height=None, name=None, taken=None):
    """4 bytes (the header's length, big-endian), the header as JSON, then the picture's bytes. `name` (its file's, 120
    characters at most) and `taken` (ms since 1970: when the camera took it) since 2026-12-15 (step 4)."""
    header = {"t": "photo", "type": kind}
    if width:
        header["w"] = int(width)
    if height:
        header["h"] = int(height)
    if name:
        header["name"] = str(name)[-PHOTO_NAME_CHARS:]
    if taken is not None:
        header["taken"] = int(taken)
    # As UTF-8, never \u escapes: 120 emoji are 480 bytes then, 1,440 escaped (over the line's 1 KiB for a header).
    head = _header(header)
    while len(head) > PHOTO_HEADER_BYTES and header.get("name"):
        header["name"] = header["name"][10:]  # its end is the file's own name: keep that
        if not header["name"]:
            del header["name"]
        head = _header(header)
    return struct.pack(">I", len(head)) + head + data


def frame(header, data=b""):
    """A binary frame of any kind: 4 bytes (the header's length, big-endian), the header as JSON, then the data. The
    data starts at an even byte (the header padded with a space), as the line sends it: a small board reads samples
    where they are."""
    head = _header(header)
    if len(head) % 2:
        head += b" "
    return struct.pack(">I", len(head)) + head + bytes(data)


def read_frame(data):
    """A binary frame's header (a dict with a text "t") and its data; None when it isn't one."""
    if len(data) < 4:
        return None
    size = struct.unpack(">I", bytes(data[:4]))[0]
    if size < 2 or size > PHOTO_HEADER_BYTES or 4 + size > len(data):
        return None
    try:
        header = json.loads(bytes(data[4:4 + size]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(header, dict) or not isinstance(header.get("t"), str):
        return None
    return header, bytes(data[4 + size:])


def talk_frame(samples):
    """What the microphone heard, while the button is held: raw 16-bit samples at the device's rate."""
    return frame({"t": "talk"}, samples)


def wav(samples, rate):
    """A WAV file of raw 16-bit samples, one channel: to keep or play what was heard or said."""
    data = bytes(samples)[: len(samples) - (len(samples) % 2)]
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


def wav_samples(data):
    """A WAV file's rate and samples, when it is raw 16-bit samples on one channel; else None."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    at, rate = 12, 0
    while at + 8 <= len(data):
        kind, size = data[at:at + 4], struct.unpack("<I", data[at + 4:at + 8])[0]
        body = at + 8
        if kind == b"fmt ":
            if size < 16:
                return None
            fmt, channels, rate, _, _, bits = struct.unpack("<HHIIHH", data[body:body + 16])
            if fmt != 1 or channels != 1 or bits != 16:
                return None
        elif kind == b"data":
            if not rate:
                return None
            end = min(len(data), body + size)
            return rate, bytes(data[body:end - ((end - body) % 2)])
        at = body + size + (size % 2)
    return None


def _header(header):
    return json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "replace")
