"""chrysty check: before you ship, your device against a line on this computer.

    chrysty check                                   the device in this folder's chrysty.toml
    chrysty check -- python3 robot.py               your own program (it uses the library: Device(...))
    chrysty check --moving go_to --args '{"place": "kitchen"}'      also the 2-second stop (make room around it)
    chrysty check --listen 0.0.0.0:8790             a board on the network: point it at this computer, any code pairs

It starts the device with CHRYSTY_LINE set to a line on this computer (and its own key folder, so a real key is never
used), then reads its hello as chrysty's line would, takes a photo with `snap`, presses Stop, sends a message it doesn't
know, drops the line and waits for it to come back. With --moving it runs that command, then lets the line go quiet: a
device that moves must stop by itself within 2 seconds and come back saying it isn't moving.

Each line is `ok`, `fix` (chrysty's line would refuse it, or a rule of devices/PROTOCOL.md is broken) or `tip`. It exits
1 when something needs fixing, so it can run before every release.

Nothing leaves this computer. The check can't see wheels or motors: watch the robot during --moving.
"""

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time

from . import config as cfg
from . import protocol as p
from .localline import LocalLine

SNAP_PHOTO_S = 8.0  # the line waits this long for snap's photo (actPhotoMs)


class Report:
    def __init__(self, out=None):
        self.lines = []
        self.out = out or (lambda text: print(text, flush=True))

    def add(self, level, text):
        self.lines.append((level, text))
        self.out(f"  {level:<4} {text}")

    def ok(self, text):
        self.add("ok", text)

    def fix(self, text):
        self.add("fix", text)

    def tip(self, text):
        self.add("tip", text)

    @property
    def fixes(self):
        return sum(1 for level, _ in self.lines if level == "fix")

    @property
    def tips(self):
        return sum(1 for level, _ in self.lines if level == "tip")


def _is_text(value, most):
    return isinstance(value, str) and len(value) <= most


def check_hello(hello, report):
    """What chrysty's line would say of this hello (devices/PROTOCOL.md §2), and advice. Returns the commands by name."""
    if hello.get("v") != p.PROTOCOL_VERSION:
        report.fix(f'hello: "v" must be {p.PROTOCOL_VERSION}')
    name = hello.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 40:
        report.fix("hello: a name of 1 to 40 characters")
    if hello.get("about") is not None and not _is_text(hello.get("about"), 200):
        report.fix("hello: its about is a text of at most 200 characters")
    elif not hello.get("about"):
        report.tip("say what it is (about): its agent and people read it")
    beat = hello.get("beat", p.PING_IDLE_MS)
    if not isinstance(beat, int) or isinstance(beat, bool) or not 500 <= beat <= 30_000:
        report.fix("hello: beat is 500 to 30,000 ms")
    commands = hello.get("commands", [])
    by_name = {}
    if not isinstance(commands, list):
        report.fix("hello: commands is a list")
        commands = []
    if len(commands) > p.COMMANDS:
        report.fix(f"hello: at most {p.COMMANDS} commands ({len(commands)})")
    for command in commands:
        if not isinstance(command, dict) or not p.is_command_name(command.get("name")):
            report.fix(f"a command's name: small letters, digits and _, starting with a letter, 32 at most "
                       f"({json.dumps(command.get('name') if isinstance(command, dict) else command)[:40]})")
            continue
        cname = command["name"]
        if cname in by_name:
            report.fix(f"{cname}: named twice")
        by_name[cname] = command
        about = command.get("about", "")
        if not isinstance(about, str) or len(about) > p.ABOUT_CHARS:
            report.fix(f"{cname}: its about has at most {p.ABOUT_CHARS} characters")
        elif not about.strip():
            report.tip(f"{cname}: say what it does (about): chrysty's AI and people read it")
        args = command.get("args", [])
        if not isinstance(args, list) or len(args) > p.ARGS or not all(p.is_command_name(arg) for arg in args) \
                or len(set(args)) != len(args):
            report.fix(f"{cname}: at most {p.ARGS} argument names, each once, named like a command")
            args = [arg for arg in args if isinstance(arg, str)] if isinstance(args, list) else []
        risky = command.get("risky")
        if risky not in (True, False, None):
            report.fix(f"{cname}: risky is true, false or left out")
        elif risky is None:
            report.tip(f"{cname}: not marked risky or not: chrysty's AI judges it, and until then it waits for an "
                       f"owner's tap")
        moves = command.get("moves", True)
        if not isinstance(moves, bool):
            report.fix(f"{cname}: moves is true or false")
        limit = command.get("limit")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= p.COMMAND_SECONDS_MAX):
            report.fix(f"{cname}: its limit is 1 to {p.COMMAND_SECONDS_MAX} seconds")
        shared = p.SHARED_COMMANDS.get(cname)
        if shared:
            missing = [arg for arg in shared["args"] if arg not in args]
            if missing:
                report.fix(f"{cname} is a shared name: it takes {', '.join(shared['args']) or 'no arguments'} "
                           f"(missing {', '.join(missing)})")
            if cname in ("snap", "dock") and args:
                report.fix(f"{cname} is a shared name: it takes no arguments")
            if moves is not shared["moves"]:
                report.fix(f"{cname} is a shared name: moves must be {str(shared['moves']).lower()}")
    if "stop" in by_name:
        report.tip("stop: every device already has chrysty's Stop (anyone's button) and the 2-second stop; your "
                   "command named stop is a second one. Use on_stop for what stopping does")
    for label, key, most, about_most in (("event", "events", p.EVENTS, p.EVENT_ABOUT_CHARS),
                                         ("reading", "readings", p.READING_NAMES, p.READING_ABOUT_CHARS)):
        items = hello.get(key)
        if items is None:
            continue
        if not isinstance(items, list) or len(items) > most:
            report.fix(f"hello: at most {most} {key}")
            continue
        seen = set()
        for item in items:
            if not isinstance(item, dict) or not p.is_reading_name(item.get("name")) or item.get("name") in seen:
                report.fix(f"hello: each {label}'s name is small letters, digits and _, 40 at most, once")
                continue
            seen.add(item["name"])
            if item.get("about") is not None and not _is_text(item.get("about"), about_most):
                report.fix(f"{item['name']}: its about has at most {about_most} characters")
            if key == "readings" and item.get("unit") is not None and not _is_text(item.get("unit"), p.READING_UNIT_CHARS):
                report.fix(f"{item['name']}: its unit has at most {p.READING_UNIT_CHARS} characters")
            if item.get("health") not in (None, True, False):
                report.fix(f"{item['name']}: health is true or false")
    talk = hello.get("talk")
    if talk is not None and (not isinstance(talk, dict) or talk.get("rate") not in p.TALK_RATES):
        report.fix(f"hello: talk's rate is one of {', '.join(str(rate) for rate in p.TALK_RATES)}: push to talk stays off")
    if hello.get("live") not in (None, True, False):
        report.fix("hello: live is true or false")
    return by_name


def _exif_has_place(data):
    """Whether a JPEG's EXIF carries where it was taken (the GPS pointer, tag 0x8825, in its first directory)."""
    at = 2
    while at + 4 <= len(data) and data[at] == 0xFF:
        marker, size = data[at + 1], struct.unpack(">H", data[at + 2:at + 4])[0]
        if marker == 0xDA:  # the picture itself starts
            return False
        segment = data[at + 4:at + 2 + size]
        if marker == 0xE1 and segment.startswith(b"Exif\x00\x00"):
            tiff = segment[6:]
            if len(tiff) < 8:
                return False
            order = "<" if tiff[:2] == b"II" else ">"
            first = struct.unpack(order + "I", tiff[4:8])[0]
            if first + 2 > len(tiff):
                return False
            count = struct.unpack(order + "H", tiff[first:first + 2])[0]
            for index in range(min(count, 200)):
                entry = first + 2 + index * 12
                if entry + 2 > len(tiff):
                    break
                if struct.unpack(order + "H", tiff[entry:entry + 2])[0] == 0x8825:
                    return True
            return False
        at += 2 + size
    return False


def check_photo(message, report, limits, label="photo"):
    header, data = message.get("header") or {}, message.get("data") or b""
    kind = p.photo_type(data)
    if kind is None:
        report.fix(f"{label}: not a JPEG, PNG or WebP picture")
        return False
    if header.get("type") and header.get("type") != kind:
        report.fix(f"{label}: its header says {header.get('type')}, the bytes are {kind}")
    if len(data) > limits.get("photoMaxBytes", p.DEFAULT_LIMITS["photoMaxBytes"]):
        report.fix(f"{label}: {len(data) // 1024} KB, over {limits['photoMaxBytes'] // 1024} KB (the library shrinks "
                   f"it with Pillow)")
    if (message.get("headerBytes") or 0) > p.PHOTO_HEADER_BYTES:
        report.fix(f"{label}: its header is over {p.PHOTO_HEADER_BYTES} bytes")
    if kind == "image/jpeg" and _exif_has_place(data):
        report.fix(f"{label}: it carries where it was taken (EXIF GPS): send only the picture")
    size = f"{header.get('w')}x{header.get('h')} " if header.get("w") and header.get("h") else ""
    report.ok(f"{label}: {size}{kind.split('/')[1].upper()}, {max(1, len(data) // 1024)} KB, no hidden place")
    return True


def check_reading_message(message, declared, report, told):
    values = message.get("r")
    if not isinstance(values, dict):
        report.fix('a reading message is {"t": "r", "r": {name: value}}')
        return
    if len(values) > p.READINGS_PER_MESSAGE:
        report.fix(f"at most {p.READINGS_PER_MESSAGE} readings a message")
    for name, value in values.items():
        if not p.is_reading_name(name):
            report.fix(f"reading {name!r}: small letters, digits and _, 40 at most")
            continue
        try:
            p.reading_value(value)
        except ValueError as error:
            report.fix(f"reading {name}: {error}")
            continue
        if name not in declared and name not in told:
            told.add(name)
            report.tip(f"reading {name}: declare it (declare_reading, with its unit and meaning) so its agent says "
                       f"what {value!r} is")


def check_event_message(message, declared, report, told):
    name = message.get("n")
    if not p.is_reading_name(name):
        report.fix(f"event {name!r}: small letters, digits and _, 40 at most")
        return
    data = message.get("d", {})
    if data is not None and len(json.dumps(data).encode()) > p.EVENT_DATA_BYTES:
        report.fix(f"event {name}: its data is over {p.EVENT_DATA_BYTES} bytes")
    if name not in declared and name not in told:
        told.add(name)
        report.tip(f"event {name}: declare it (declare_event) so people can ask to be told")


def _program(args, report):
    if args.command:
        command = args.command[1:] if args.command[0] == "--" else args.command
        return command, None
    path = args.config or cfg.FILE
    try:
        settings = cfg.load(path)
    except ValueError as error:
        report.fix(str(error))
        return None, None
    if not settings:
        return None, None
    if not settings.get("bridge") and not settings.get("program"):
        report.fix(f"{path}: no bridge (or program) to run")
        return None, settings
    private = cfg.private_flags(settings.get("args") or [])
    if private:
        report.fix(f"{path}: {', '.join(private)} never go in the file (a code works once; the line and the key are chosen "
                   f"where it runs): take them out, they aren't used")
    bridge = settings.get("bridge")
    env = cfg.PASSWORD_ENV.get(bridge)
    if cfg.without_passwords(settings.get("args") or [])[1]:
        report.fix(f"{path}: an address holds its password: take it out" + (f" and set {env} instead" if env else ""))
    elif env and not os.environ.get(env) and any("@" in str(item) and "://" in str(item) for item in settings.get("args") or []):
        report.tip(f"its address has a user name: set {env} to its password before chrysty start")
    try:
        return cfg.command(settings), settings
    except ValueError as error:
        report.fix(str(error))
        return None, settings


def _tail(path, lines=15):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read().splitlines()[-lines:]
    except OSError:
        return []


def run_check(args, out=None):
    report = Report(out)
    say = report.out
    host, port = "127.0.0.1", 0
    if args.listen:
        host, _, given = args.listen.rpartition(":")
        host, port = host or "0.0.0.0", int(given)
    command, settings = (None, None) if args.listen else _program(args, report)
    if not args.listen and not command:
        if not report.fixes:
            report.fix("nothing to check: run it in a folder with chrysty.toml (chrysty start writes one), or give "
                       "the program after --")
        return report
    line = LocalLine(host=host, port=port, welcome=False)
    home = tempfile.mkdtemp(prefix="chrysty-check-")
    log_path = os.path.join(home, "device.log")
    process = log = None
    try:
        if command:
            env = dict(os.environ, CHRYSTY_LINE=line.url, CHRYSTY_HOME=home, CHRYSTY_CODE="CHK-CHK")
            say(f"chrysty check: starting {cfg.shown(command)[:120]}")
            log = open(log_path, "w", encoding="utf-8")
            try:
                process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT)
            except OSError as error:
                report.fix(f"couldn't start it: {error}")
                return report
        else:
            say(f"chrysty check: waiting for a device at {line.url.replace('127.0.0.1', host if host not in ('0.0.0.0', '') else '<this computer>')} "
                f"(pair it with any code)")
        started = time.monotonic()
        hello = None
        while time.monotonic() - started < args.wait:
            message = line.next(None, 0.5)
            if message and message.get("t") == "paired":
                report.ok(f"paired ({message.get('lib') or 'its own code'})")
            if message and message.get("t") == "hello":
                hello = message
                break
            if process is not None and process.poll() is not None:
                break
        if hello is None:
            if process is not None and process.poll() is not None:
                report.fix(f"it stopped before saying hello (exit {process.returncode})")
            else:
                report.fix(f"no hello within {args.wait:g} s")
            for text in _tail(log_path):
                say("       | " + text)
            return report
        report.ok(f"said hello {hello['_at'] - started:.1f} s after starting ({hello.get('lib') or 'its own code'})")
        commands = check_hello(hello, report)
        if report.fixes:
            line.send({"t": "bye", "why": "bad_hello", "detail": "see chrysty check"})
            line.close(p.CLOSE_BAD_HELLO)
            return report
        line.send_welcome(hello)
        declared_readings = {item["name"] for item in hello.get("readings") or [] if isinstance(item, dict)}
        declared_events = {item["name"] for item in hello.get("events") or [] if isinstance(item, dict)}
        counts = [f"{len(commands)} command{'s' if len(commands) != 1 else ''}"]
        if declared_readings:
            counts.append(f"{len(declared_readings)} reading{'s' if len(declared_readings) != 1 else ''}")
        if declared_events:
            counts.append(f"{len(declared_events)} event{'s' if len(declared_events) != 1 else ''}")
        report.ok(", ".join(counts) + (f": {', '.join(sorted(commands))}" if commands else ""))
        told = set()
        photos = 0

        def heard(message):
            nonlocal photos
            kind = message.get("t")
            if kind == "r":
                check_reading_message(message, declared_readings, report, told)
            elif kind == "e":
                check_event_message(message, declared_events, report, told)
            elif kind == "photo":
                photos += 1
                if photos == 1:
                    check_photo(message, report, line.limits, "its first photo")
            elif kind == "bad_json":
                report.fix(f"sent something that isn't JSON: {message.get('text')!r}")

        # Pings: every beat when idle.
        beat = (hello.get("beat") or p.PING_IDLE_MS) / 1000
        deadline = time.monotonic() + beat + 2.0
        pinged = False
        while time.monotonic() < deadline:
            message = line.next(None, 0.25)
            if message is None:
                continue
            if message.get("t") == "ping":
                pinged = True
                break
            heard(message)
        if pinged:
            report.ok("pings the line")
        else:
            report.fix(f'no "ping" within {beat + 2:g} s: send one every beat when idle, every 0.5 s while moving')

        # snap: a fresh photo.
        if "snap" in commands:
            line.send({"t": "do", "id": "check-snap", "name": "snap", "args": {}, "limit": commands["snap"].get("limit") or 30,
                       "by": "check"})
            asked = time.monotonic()
            acked = done = photo = None
            while time.monotonic() - asked < SNAP_PHOTO_S + 1 and not (acked and done and photo):
                message = line.next(None, 0.25)
                if message is None:
                    continue
                if message.get("t") == "ack" and message.get("id") == "check-snap":
                    acked = message["_at"] - asked
                elif message.get("t") == "done" and message.get("id") == "check-snap":
                    done = message
                elif message.get("t") == "photo" and photo is None:
                    photo = message
                else:
                    heard(message)
            if acked is None or acked > p.ACK_MS / 1000:
                report.fix(f'snap: no "ack" within {p.ACK_MS / 1000:g} s (answer ack at once, before running it)')
            if done is None:
                report.fix("snap: never answered done")
            elif not done.get("ok"):
                report.fix(f"snap: answered {done.get('err') or 'not ok'}")
            if photo is None:
                report.fix(f"snap: no photo within {SNAP_PHOTO_S:g} s")
            else:
                check_photo(photo, report, line.limits, f"snap's photo ({photo['_at'] - asked:.1f} s)")
        elif photos:
            report.tip("it sends photos: name a command snap (no arguments, moves false) so agents can take a fresh one")

        # Stop, and a message it doesn't know: it stays on the line.
        line.send({"t": "stop", "by": "check"})
        line.send({"t": "chrysty_check_unknown", "v": 1})
        end = time.monotonic() + 1.5
        closed = None
        while time.monotonic() < end:
            message = line.next(None, 0.25)
            if message is None:
                continue
            if message.get("t") == "closed":
                closed = message
                break
            heard(message)
        if closed:
            report.fix("it left the line after a Stop or a message it doesn't know: a side ignores what it doesn't know")
            return report
        report.ok("Stop, and a message it doesn't know: still on the line")

        # The 2-second stop.
        if args.moving:
            name = args.moving
            if name not in commands:
                report.fix(f"--moving {name}: it has no such command")
            elif not commands[name].get("moves", True):
                report.fix(f"--moving {name}: that command says it doesn't move")
            else:
                try:
                    given = json.loads(args.args or "{}")
                except ValueError:
                    given = None
                if not isinstance(given, dict):
                    report.fix("--args: a JSON object")
                else:
                    say(f"       running {name} {json.dumps(given)}, then the line goes quiet: watch it stop")
                    line.send({"t": "do", "id": "check-move", "name": name, "args": given,
                               "limit": commands[name].get("limit") or 30, "by": "check"})
                    asked = time.monotonic()
                    acked = None
                    while time.monotonic() - asked < 3.5:
                        message = line.next(None, 0.25)
                        if message is None:
                            continue
                        if message.get("t") == "ack" and message.get("id") == "check-move":
                            acked = message
                            break
                        heard(message)
                    if acked is None:
                        report.fix(f"{name}: no ack within 3 s")
                    else:
                        time.sleep(0.5)
                        line.go_quiet()
                        quiet_at = time.monotonic()
                        stopped = ended = back = None
                        while time.monotonic() - quiet_at < 8:
                            message = line.next(None, 0.25)
                            if message is None:
                                continue
                            if message.get("quiet"):  # what it still said on the quiet line
                                if message.get("t") == "moving" and message.get("on") is False and stopped is None:
                                    stopped = message["_at"] - quiet_at
                                if message.get("t") == "done" and message.get("id") == "check-move":
                                    ended = (message["_at"] - quiet_at, message)
                                continue
                            if message.get("t") == "opened":
                                back = message["_at"] - quiet_at
                            if message.get("t") == "hello" and back is not None:
                                line.send_welcome(message)
                                if ended and ended[1].get("ok") and (stopped is None or ended[0] <= stopped):
                                    report.tip(f"{name} ended by itself {ended[0]:.1f} s after the line went quiet, before "
                                               f"the 2-second stop could be seen: check it with a longer move")
                                elif message.get("moving"):
                                    report.fix(f"{name}: came back {back:.1f} s after the line went quiet, still "
                                               f"moving: it must stop by itself 2 s after the line goes quiet")
                                elif stopped is not None and stopped > 2.6:
                                    report.fix(f"{name}: stopped {stopped:.1f} s after the line went quiet: it must stop "
                                               f"within 2 s")
                                else:
                                    when = f"stopped {stopped:.1f} s after the line went quiet, " if stopped is not None else ""
                                    report.ok(f"{name}: {when}came back {back:.1f} s after it, not moving (watch that "
                                              f"the robot itself stops within 2 s)")
                                break
                        else:
                            if ended and ended[1].get("ok"):
                                report.tip(f"{name} ended by itself {ended[0]:.1f} s after the line went quiet, and its "
                                           f"line stayed quiet: check the 2-second stop with a longer move")
                            else:
                                report.fix(f"{name}: kept a quiet line for 8 s: a device that moves must stop 2 s "
                                           f"after the line goes quiet, then open it again")

        # The line drops: it comes back.
        line.drain()
        line.close(1011, "try_later")
        dropped = time.monotonic()
        back = None
        while time.monotonic() - dropped < 8:
            message = line.next(None, 0.25)
            if message is None:
                continue
            if message.get("t") == "opened":
                back = message["_at"] - dropped
            if message.get("t") == "hello" and back is not None:
                line.send_welcome(message)
                break
        if back is None:
            report.fix("didn't come back within 8 s after the line dropped (try again after 0.5 s, then longer)")
        else:
            report.ok(f"came back {back:.1f} s after the line dropped")
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            message = line.next(None, 0.25)
            if message:
                heard(message)
        return report
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
        line.stop()
        if log is not None:
            log.close()
        shutil.rmtree(home, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="chrysty check", description="Your device against a line on this computer, "
                                     "before you ship.")
    parser.add_argument("--config", help=f"the device's file (default: {cfg.FILE} here)")
    parser.add_argument("--listen", metavar="HOST:PORT", help="wait for a device elsewhere (a board): any code pairs")
    parser.add_argument("--moving", metavar="COMMAND", help="also check the 2-second stop with this command")
    parser.add_argument("--args", default="{}", help="the arguments for --moving, as JSON")
    parser.add_argument("--wait", type=float, default=30.0, help="seconds to wait for its hello (default 30)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- and the device's program")
    args = parser.parse_args(argv)
    report = run_check(args)
    if report.fixes:
        print(f"{report.fixes} to fix, {report.tips} tip{'s' if report.tips != 1 else ''}.", flush=True)
        return 1
    print(f"Ready: nothing to fix{f', {report.tips} tip' + ('s' if report.tips != 1 else '') if report.tips else ''}.", flush=True)
    return 0
