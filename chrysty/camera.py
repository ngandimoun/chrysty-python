"""The camera bridge: a network camera's address, and no code (2026-12-15, the device link's step 4).

    python -m chrysty camera http://192.168.1.20/snapshot.jpg --name "Front door" --code K7Q-29F

The camera becomes a device in chrysty. Its picture is read every few seconds (--every, 10 by default) and sent when it
changed; `snap` takes one at once (an agent's "what do you see?"); people can be told when the camera stops answering
(`camera_lost`) and when it answers again (`camera_back`). One computer beside the cameras (a Raspberry Pi) serves
many: one command for each, with its own name and code (the code works once; the device's key is kept after).

The address:
- http(s)://… : a picture (most cameras have one: /snapshot.jpg, /cgi-bin/snapshot.cgi, an ESP32-CAM's /capture), or a
  stream of pictures (MJPEG, multipart/x-mixed-replace: an ESP32-CAM's :81/stream), read as it comes.
- rtsp://… (and anything else ffmpeg reads, with --with-ffmpeg): read with ffmpeg, one picture a second. Install it:
  sudo apt install ffmpeg.
- A user name and password go in the address (http://user:password@192.168.1.20/…), or the user name there and the
  password in CAMERA_PASSWORD (as chrysty.toml keeps it: never the password); the log never shows the password.
  --insecure accepts a camera's own HTTPS certificate (most cameras' are self-signed).

A camera that only works through its brand's online service has no address on the home network: it can't join.
With Pillow (pip install pillow), a picture is sent only when it really changed, and big ones are made smaller.
"""

import argparse
import http.client
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config as cfg
from . import protocol as p
from .device import LIB, Device

PICTURE_MAX_BYTES = 8_000_000  # one picture from a camera, before it is made smaller
STREAM_FRESH = 10.0  # a stream's newest picture counts for this many seconds


class CameraError(Exception):
    """The camera gave no picture: unreachable, a wrong password, or an address that isn't a picture."""


def hide(address):
    """The address without its password, for the log."""
    try:
        parts = urllib.parse.urlsplit(address)
        if parts.password is None:
            return address
        host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else (parts.hostname or "")
        netloc = f"{parts.username}:•••@{host}" + (f":{parts.port}" if parts.port else "")
        return urllib.parse.urlunsplit(parts._replace(netloc=netloc))
    except ValueError:
        return "(the camera's address)"


def _without(text, address):
    """Text from a program (ffmpeg's errors) with the address's password taken out."""
    try:
        password = urllib.parse.urlsplit(address).password
    except ValueError:
        password = None
    if password:
        for form in {password, urllib.parse.quote(password, safe="")}:
            text = text.replace(form, "•••")
    return text


def _reason(error):
    reason = getattr(error, "reason", None) or error
    text = str(reason).strip() or type(reason).__name__
    return text[:120]


class _Http:
    """GET the address, with its user name and password (Basic or Digest), as the camera asks."""

    def __init__(self, address, insecure=False, timeout=8.0):
        parts = urllib.parse.urlsplit(address)
        handlers = []
        self.url = address
        if parts.username is not None:
            host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else (parts.hostname or "")
            self.url = urllib.parse.urlunsplit(parts._replace(netloc=host + (f":{parts.port}" if parts.port else "")))
            passwords = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            passwords.add_password(None, self.url, urllib.parse.unquote(parts.username), urllib.parse.unquote(parts.password or ""))
            handlers += [urllib.request.HTTPDigestAuthHandler(passwords), urllib.request.HTTPBasicAuthHandler(passwords)]
        if insecure:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self.opener = urllib.request.build_opener(*handlers)
        self.timeout = timeout

    def open(self):
        request = urllib.request.Request(self.url, headers={"User-Agent": f"chrysty-{LIB}"})
        try:
            return self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise CameraError("a wrong user name or password") from None
            raise CameraError(f"the camera answered {error.code}") from None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
            raise CameraError(f"can't reach it ({_reason(error)})") from None


def _body(response):
    """A snapshot's bytes (8 MB and one more at most), then the answer is closed. A camera that hangs up halfway
    through a picture is one that can't be reached: the bridge tries again, it never stops over it, and never sends
    the cut picture (its first bytes still say JPEG)."""
    try:
        data = response.read(PICTURE_MAX_BYTES + 1)
    except (OSError, http.client.HTTPException) as error:
        raise CameraError(f"can't reach it ({_reason(error)})") from None
    finally:
        response.close()
    length = response.headers.get("Content-Length", "").strip()
    if length.isdigit() and len(data) < int(length) <= PICTURE_MAX_BYTES:
        raise CameraError("can't reach it (it hung up halfway through a picture)")
    if not length and data[:3] == b"\xff\xd8\xff" and not data.rstrip(b"\r\n\t \x00").endswith(b"\xff\xd9"):
        raise CameraError("can't reach it (its picture came cut)")
    return data


def _boundary(content_type):
    for part in content_type.split(";")[1:]:
        name, _, value = part.partition("=")
        if name.strip().lower() == "boundary":
            return value.strip().strip('"').lstrip("-").encode("latin-1")
    return None


def frames(read, token, limit=PICTURE_MAX_BYTES):
    """The pictures of an MJPEG stream, each as it comes (`read(n)`: the stream's next bytes, b"" at its end)."""
    delimiter = b"--" + token
    buf = b""
    while True:
        start = buf.find(delimiter)
        if start < 0:
            more = read(65536)
            if not more:
                return
            buf = buf[-len(delimiter):] + more
            continue
        end, gap = buf.find(b"\r\n\r\n", start), 4
        if end < 0:
            end, gap = buf.find(b"\n\n", start), 2
        if end < 0:
            if len(buf) - start > 16384:  # headers that never end: not a stream part
                buf = buf[start + len(delimiter):]
                continue
            more = read(65536)
            if not more:
                return
            buf += more
            continue
        length = None
        for line in buf[start:end].decode("latin-1").splitlines()[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-length":
                try:
                    length = int(value.strip())
                except ValueError:
                    pass
        body = end + gap
        if length is not None and 0 < length <= limit:
            while len(buf) < body + length:
                more = read(65536)
                if not more:
                    return
                buf += more
            yield buf[body:body + length]
            buf = buf[body + length:]
            continue
        following = buf.find(delimiter, body)
        while following < 0:
            if len(buf) - body > limit:
                return
            more = read(65536)
            if not more:
                return
            buf += more
            following = buf.find(delimiter, body)
        yield buf[body:following].rstrip(b"\r\n")
        buf = buf[following:]


class _Background:
    """A stream read in the background (an MJPEG stream, or ffmpeg's pictures): its newest picture, opened again when it
    stops (2 s, then up to 30 s apart)."""

    def __init__(self, log):
        self.log = log
        self.newest = None
        self.newest_at = 0.0
        self.error = None
        self.done = threading.Event()
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, name="chrysty-camera", daemon=True).start()

    def _loop(self):
        wait = 2.0
        while not self.done.is_set():
            try:
                for picture in self._pictures():
                    if p.photo_type(picture):
                        with self.lock:
                            self.newest, self.newest_at, self.error = picture, time.monotonic(), None
                        wait = 2.0
                    if self.done.is_set():
                        return
                self.error = self.error or CameraError("its stream ended")
            except CameraError as error:
                self.error = error
            except Exception as error:  # a stream cut in the middle of a picture
                self.error = CameraError(f"its stream stopped ({_reason(error)})")
            self.done.wait(wait)
            wait = min(wait * 2, 30.0)

    def read(self, fresh=False):
        """The newest picture (a fresh one: from the last second, else the next), waiting a little for the first."""
        since = time.monotonic()
        end = since + (STREAM_FRESH if fresh else 3.0)
        while True:
            with self.lock:
                newest, at = self.newest, self.newest_at
            if newest and time.monotonic() - at <= STREAM_FRESH and (not fresh or at >= since - 1.0):
                return newest
            if time.monotonic() >= end:
                raise self.error or CameraError(f"no picture from its stream for {STREAM_FRESH:.0f} s")
            time.sleep(0.1)

    def close(self):
        self.done.set()


class _Stream(_Background):
    """An MJPEG stream over HTTP."""

    def __init__(self, http, first, log):
        self.http, self.first = http, first
        super().__init__(log)

    def _pictures(self):
        response, self.first = self.first, None
        if response is None:
            response = self.http.open()
        try:
            token = _boundary(response.headers.get("Content-Type", ""))
            if not token:
                raise CameraError("a stream without its boundary")
            read = getattr(response, "read1", response.read)
            yield from frames(read, token)
        finally:
            response.close()


class _Ffmpeg(_Background):
    """ffmpeg reads the address (RTSP and every other stream it knows) and hands one JPEG a second, at most 1600 px."""

    def __init__(self, address, log, program):
        self.address, self.program = address, program
        self.process = None
        super().__init__(log)

    def _pictures(self):
        command = [self.program, "-nostdin", "-hide_banner", "-loglevel", "error"]
        if self.address.lower().startswith("rtsp"):
            command += ["-rtsp_transport", "tcp"]
        command += ["-i", self.address, "-an", "-vf", "fps=1,scale='min(1600,iw)':-2", "-q:v", "4",
                    "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        errors = []
        threading.Thread(target=lambda: errors.extend(self.process.stderr.read().decode("utf-8", "replace").splitlines()[-3:]),
                         daemon=True).start()
        buf = b""
        try:
            while not self.done.is_set():
                more = self.process.stdout.read1(65536) if hasattr(self.process.stdout, "read1") else os.read(self.process.stdout.fileno(), 65536)
                if not more:
                    break
                buf += more
                # ffmpeg's JPEGs come one after the other, each from its start (FFD8) to its end (FFD9).
                while True:
                    start = buf.find(b"\xff\xd8")
                    end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                    if start < 0 or end < 0:
                        if len(buf) > PICTURE_MAX_BYTES:
                            buf = b""
                        break
                    yield buf[start:end + 2]
                    buf = buf[end + 2:]
        finally:
            self._end()
        self.process.wait(timeout=5)
        why = _without(" ".join(line.strip() for line in errors if line.strip()), self.address)
        raise CameraError(f"ffmpeg stopped{': ' + why[:160] if why else ''}")

    def _end(self):
        process = self.process
        if process and process.poll() is None:
            process.kill()

    def close(self):
        super().close()
        self._end()


class _Snapshot:
    """A picture at an address: a new GET each time."""

    def __init__(self, http, first=None):
        self.http, self.first = http, first

    def read(self, fresh=False):
        if self.first is not None and not fresh:
            picture, self.first = self.first, None
            return picture
        self.first = None
        picture = _body(self.http.open())
        if len(picture) > PICTURE_MAX_BYTES:
            raise CameraError("its picture is over 8 MB")
        if not p.photo_type(picture):
            raise CameraError("its address doesn't give a JPEG, PNG or WebP picture")
        return picture

    def close(self):
        pass


def open_camera(address, insecure=False, with_ffmpeg=False, log=print):
    """The camera at this address: read(fresh=False) gives a picture or raises CameraError."""
    scheme = urllib.parse.urlsplit(address).scheme.lower()
    if with_ffmpeg or scheme not in ("http", "https"):
        program = shutil.which("ffmpeg")
        if not program:
            raise CameraError("this address needs ffmpeg: install it (sudo apt install ffmpeg), or give the camera's picture address (http://…)")
        return _Ffmpeg(address, log, program)
    http = _Http(address, insecure=insecure)
    try:
        response = http.open()
        kind = response.headers.get("Content-Type", "").lower()
        if kind.startswith("multipart/"):
            return _Stream(http, response, log)
        picture = _body(response)
    except CameraError as error:
        log(f"camera: {error}; trying again")
        return _Later(http, log)
    if not p.photo_type(picture):
        raise CameraError(f"its address doesn't give a picture (it gave {kind or 'something else'}): open it in a browser on this computer")
    return _Snapshot(http, picture)


class _Later:
    """A camera that didn't answer at the start: it is found out (a picture or a stream) when it answers."""

    def __init__(self, http, log):
        self.http, self.log, self.camera = http, log, None

    def read(self, fresh=False):
        if self.camera is None:
            response = self.http.open()
            kind = response.headers.get("Content-Type", "").lower()
            if kind.startswith("multipart/"):
                self.camera = _Stream(self.http, response, self.log)
            else:
                picture = _body(response)
                if not p.photo_type(picture):
                    raise CameraError("its address doesn't give a picture")
                self.camera = _Snapshot(self.http, picture)
        return self.camera.read(fresh)

    def close(self):
        if self.camera:
            self.camera.close()


def _has_pillow():
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty camera", description="A network camera as a device in chrysty.")
    parser.add_argument("address", help="the camera's picture or stream: http://…/snapshot.jpg, http://…:81/stream, rtsp://…")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Camera")
    parser.add_argument("--about", default="A network camera")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--every", type=float, default=10.0, help="seconds between looks; a changed picture is sent (1 or more)")
    parser.add_argument("--lost-after", type=float, default=30.0, help="seconds without a picture before people are told")
    parser.add_argument("--insecure", action="store_true", help="accept the camera's own HTTPS certificate")
    parser.add_argument("--with-ffmpeg", action="store_true", help="read the address with ffmpeg (any stream it knows)")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    every = max(1.0, args.every)
    log = (lambda text: print(f"@{int(time.time() * 1000)} {text}", flush=True)) if args.machine else None
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, about=args.about, log=log)
    say = device._log
    address = cfg.with_password(args.address, os.environ.get("CAMERA_PASSWORD"))
    try:
        camera = open_camera(address, insecure=args.insecure, with_ffmpeg=args.with_ffmpeg, log=say)
    except CameraError as error:
        say(f"camera {hide(args.address)}: {error}")
        return 2
    say(f"camera {hide(args.address)}: looking every {every:g} s")
    pillow = _has_pillow()
    told_big = []

    def send(picture, force=False):
        if not pillow and len(picture) > device._limits["photoMaxBytes"]:
            if not told_big:
                told_big.append(True)
                say(f"its pictures are {len(picture) / 1e6:.1f} MB: install Pillow (pip install pillow) so they are made "
                    "smaller, or give the camera's smaller picture (its sub stream)")
            return False
        return device.photo(picture, force=force)

    @device.command("snap", about="Take a photo now and send it", risky=False, moves=False)
    def snap():
        picture = camera.read(fresh=True)
        if not send(picture, force=True):
            raise CameraError("its picture can't be sent (too big: install Pillow)")
        return "sent"

    device.declare_event("camera_lost", about="The camera stopped answering")
    device.declare_event("camera_back", about="The camera answers again")
    device.start()
    lost_after = max(1.0, args.lost_after, every)
    state = {"ok": None, "since": None}
    try:
        while True:
            try:
                picture = camera.read()
            except CameraError as error:
                now = time.monotonic()
                if state["since"] is None:
                    state["since"] = now
                    say(f"camera: {error}")
                if now - state["since"] >= lost_after and state["ok"] is not False:
                    state["ok"] = False
                    device.reading("camera", "not answering")
                    device.event("camera_lost", why=str(error)[:120])
            else:
                if state["ok"] is not True:
                    if state["ok"] is False:
                        device.event("camera_back")
                        say("camera: answering again")
                    device.reading("camera", "ok")
                    state["ok"] = True
                state["since"] = None
                send(picture)
            if device._closed.wait(every):
                break
    except KeyboardInterrupt:
        device.close()
    finally:
        camera.close()
    if device.failure:
        say(f"stopped for good: {device.failure}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
