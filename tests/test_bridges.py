"""Step 4's bridges (2026-12-15) against pretend cameras and the pretend line, on this computer:

    cd mugen/devices/python && py -3 -m unittest -v tests.test_bridges

A photo's name and the time it was taken travel with it and its hidden details don't; queue_photo sends every photo, in
order, again when the line says too soon or drops; the camera bridge reads a picture, a stream (with and without each
part's length), a user name and password (Basic and Digest) and ffmpeg's pictures, sends a picture only when it changed,
answers snap, and says when the camera stops and starts answering; the folder bridge sends each new photo once, oldest
first, waits for one still being written, remembers what it sent, and says when all are in, with and without Pillow.
"""

import hashlib
import http.server
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from chrysty import Device, photos  # noqa: E402
from chrysty import camera as cam  # noqa: E402
from chrysty.folder import Folder  # noqa: E402

from .test_device import FakeLine  # noqa: E402

try:
    from PIL import Image
except ImportError:  # the bridges' own paths without Pillow are tried in a program that can't see it
    Image = None

needs_pillow = unittest.skipUnless(Image, "needs Pillow on this computer")


def jpeg(color=(200, 30, 30), size=(64, 48), exif=None, quality=90, noise=False):
    picture = Image.new("RGB", size, color)
    if noise:
        picture = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=quality, **({"exif": exif.tobytes()} if exif is not None else {}))
    return out.getvalue()


def exif_of(taken=None, offset=None, turn=None, maker=None, gps=False):
    tags = Image.Exif()
    if turn:
        tags[0x0112] = turn
    if maker:
        tags[0x010F] = maker
    if taken:
        tags.get_ifd(0x8769)[0x9003] = taken
    if offset:
        tags.get_ifd(0x8769)[0x9011] = offset
    if gps:
        tags.get_ifd(0x8825)[2] = (48.0, 51.0, 24.0)
    return tags


def header_of(frame):
    length = struct.unpack(">I", frame[:4])[0]
    return json.loads(frame[4:4 + length]), frame[4 + length:]


# ── Photos: what travels with a picture ─────────────────────────────────────────────────────────────────────────────

@needs_pillow
class PhotosTest(unittest.TestCase):
    def test_taken_with_and_without_the_cameras_offset(self):
        self.assertEqual(photos.taken_ms(jpeg(exif=exif_of("2026:12:15 09:12:03", "+01:00"))), 1797322323000)
        self.assertEqual(photos.taken_ms(jpeg(exif=exif_of("2026:12:15 09:12:03", "-05:30"))), 1797322323000 + 6.5 * 3600 * 1000)
        local = photos.taken_ms(jpeg(exif=exif_of("2026:12:15 09:12:03")))
        self.assertEqual(local, int(time.mktime(time.strptime("2026:12:15 09:12:03", "%Y:%m:%d %H:%M:%S")) * 1000))
        self.assertIsNone(photos.taken_ms(jpeg()))
        self.assertIsNone(photos.taken_ms(jpeg(exif=exif_of("not a date"))))
        self.assertIsNone(photos.taken_ms(b"\x89PNG\r\n\x1a\n"))

    def test_clean_keeps_the_picture_and_its_turn_only(self):
        data = jpeg(exif=exif_of("2026:12:15 09:12:03", "+01:00", turn=6, maker="DJI", gps=True))
        clean = photos.clean_jpeg(data)
        self.assertIn(b"DJI", data)
        self.assertNotIn(b"DJI", clean)
        back = Image.open(io.BytesIO(clean))
        back.load()
        self.assertEqual(dict(back.getexif()), {0x0112: 6}, "only the orientation")
        self.assertEqual(back.getexif().get_ifd(0x8825), {}, "no place")
        self.assertIsNone(photos.taken_ms(clean))
        self.assertEqual(photos.orientation(clean), 6)
        plain = jpeg()
        self.assertEqual(photos.clean_jpeg(plain), plain, "nothing hidden: the same bytes")
        self.assertEqual(photos.clean_jpeg(b"\x89PNG\r\n\x1a\nrest"), b"\x89PNG\r\n\x1a\nrest")
        self.assertEqual(photos.size(clean), (64, 48))


# ── queue_photo: every photo, in order ──────────────────────────────────────────────────────────────────────────────

class QueueTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.said = []
        self.device = Device(code="K7Q-29F", name="SkyCheck", line=self.line.url,
                             key_file=os.path.join(self.folder, "skycheck.key"), log=self.said.append)

    def tearDown(self):
        self.device.close()
        self.line.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def start(self):
        self.device.start()
        self.line.next("hello")
        self.assertTrue(self.device.connected.wait(3))

    def photos_in(self, count, timeout=5.0):
        return [header_of(self.line.next("photo", timeout=timeout)[1]) for _ in range(count)]

    def test_every_photo_in_order_with_its_name_and_time(self):
        from chrysty.pretend import _png
        heard = []
        self.start()
        for n in range(6):
            self.assertTrue(self.device.queue_photo(_png(16, 12, [n * 40, 0, 0]), name=f"DCIM/IMG_{n:04d}.png",
                                                    taken=1797322323 + n, on_sent=lambda ok, why, n=n: heard.append((n, ok))))
        got = self.photos_in(6)
        self.assertEqual([h["name"] for h, _ in got], [f"DCIM/IMG_{n:04d}.png" for n in range(6)])
        self.assertEqual([h["taken"] for h, _ in got], [(1797322323 + n) * 1000 for n in range(6)])
        self.assertTrue(self.device.wait_photos(3))
        self.assertEqual(sorted(heard), [(n, True) for n in range(6)])
        self.assertEqual(self.device.photos_waiting(), 0)

    def test_the_same_picture_twice_goes_twice(self):
        from chrysty.pretend import _png
        self.start()
        same = _png(8, 8, [1, 2, 3])
        self.device.queue_photo(same, name="a.png")
        self.device.queue_photo(same, name="b.png")
        self.assertEqual([h["name"] for h, _ in self.photos_in(2)], ["a.png", "b.png"])

    def test_one_a_gap_apart(self):
        from chrysty.pretend import _png
        self.line.limits = {"photoMinMs": 300}
        self.start()
        for n in range(3):
            self.device.queue_photo(_png(8, 8, [n, 0, 0]))
        at = []
        for _ in range(3):
            self.line.next("photo")
            at.append(time.monotonic())
        self.assertGreater(at[1] - at[0], 0.3)
        self.assertGreater(at[2] - at[1], 0.3)

    def test_too_soon_goes_again_and_too_big_is_told(self):
        from chrysty.pretend import _png
        answers = iter(["photo_too_soon", None, "photo_too_big", None])
        self.line.photo_answer = lambda frame: next(answers, None)
        heard = []
        self.start()
        self.device.queue_photo(_png(8, 8, [1, 0, 0]), name="first.png", on_sent=lambda ok, why: heard.append(("first", ok, why)))
        self.device.queue_photo(_png(8, 8, [2, 0, 0]), name="second.png", on_sent=lambda ok, why: heard.append(("second", ok, why)))
        self.device.queue_photo(_png(8, 8, [3, 0, 0]), name="third.png", on_sent=lambda ok, why: heard.append(("third", ok, why)))
        names = [h["name"] for h, _ in self.photos_in(4)]
        self.assertEqual(names, ["first.png", "first.png", "second.png", "third.png"], "first again after too soon")
        self.assertTrue(self.device.wait_photos(4))
        self.assertEqual(sorted(heard), [("first", True, None), ("second", False, "photo_too_big"), ("third", True, None)])

    def test_a_dropped_line_sends_them_after(self):
        from chrysty.pretend import _png
        self.start()
        self.device.connected.clear()
        self.line.cut()
        for n in range(3):
            self.device.queue_photo(_png(8, 8, [n, 9, 9]), name=f"{n}.png")
        self.line.next("hello", timeout=5)
        names = [h["name"] for h, _ in self.photos_in(3, timeout=6)]
        self.assertEqual(names, ["0.png", "1.png", "2.png"])

    def test_a_full_queue_waits(self):
        from chrysty.pretend import _png
        # Not started: nothing leaves, so the fifth waits, and gives up after its timeout.
        for n in range(4):
            self.assertTrue(self.device.queue_photo(_png(8, 8, [n, 0, 0]), timeout=0.1))
        began = time.monotonic()
        self.assertFalse(self.device.queue_photo(_png(8, 8, [9, 0, 0]), timeout=0.3))
        self.assertGreaterEqual(time.monotonic() - began, 0.29)
        self.assertEqual(self.device.photos_waiting(), 4)
        self.assertFalse(self.device.queue_photo(b"not a picture"))

    @needs_pillow
    def test_big_or_turned_photos_go_upright_smaller_and_clean(self):
        self.start()
        big = jpeg(size=(2400, 1600), noise=True, quality=95, exif=exif_of("2026:12:15 09:12:03", "+01:00", maker="DJI", gps=True))
        self.assertGreater(len(big), 524288)
        turned = jpeg(size=(80, 40), exif=exif_of(turn=6, maker="Phone"))
        self.device.queue_photo(big, name="DJI_0001.JPG", taken=photos.taken_ms(big) / 1000)
        self.device.queue_photo(turned, name="turned.jpg")
        (h1, p1), (h2, p2) = self.photos_in(2)
        self.assertLessEqual(len(p1), 524288)
        self.assertEqual((h1["w"], h1["h"]), Image.open(io.BytesIO(p1)).size)
        self.assertLessEqual(max(h1["w"], h1["h"]), 1600)
        self.assertEqual(h1["taken"], 1797322323000)
        # Noise can hold 3 bytes like "DJI" by chance (about 3 % of runs): the long date and the EXIF block can't.
        self.assertNotIn(b"2026:12:15 09:12:03", p1)
        self.assertNotIn(b"Exif\x00\x00", p1)
        self.assertEqual((h2["w"], h2["h"]), (40, 80), "upright: its width and height swapped")
        self.assertEqual(dict(Image.open(io.BytesIO(p2)).getexif()), {})

    @needs_pillow
    def test_a_live_photo_carries_them_too_and_goes_clean(self):
        self.start()
        self.assertTrue(self.device.photo(jpeg(exif=exif_of(maker="Cam", gps=True)), name="door", taken=1797322323.5))
        header, picture = header_of(self.line.next("photo")[1])
        self.assertEqual((header["name"], header["taken"]), ("door", 1797322323500))
        self.assertNotIn(b"Cam", picture)

    def test_any_name_fits_the_header_as_the_line_keeps_it(self):
        from chrysty import protocol
        from chrysty.pretend import _png
        self.start()
        # 120 emoji were 1,440 bytes escaped (over the line's 1 KiB): now 480, as UTF-8.
        names = ["\U0001F3D4" * 200 + ".png", "写真\u3000001.png", "gpj\u202e.exe", "\udcff" + "a.png", "x" * 119 + '"\\']
        for n, name in enumerate(names):
            self.assertTrue(self.device.queue_photo(_png(8, 8, [n * 30, 0, 0]), name=name))
        got = self.photos_in(len(names))
        self.assertEqual(got[0][0]["name"], "\U0001F3D4" * 116 + ".png", "its last 120 characters")
        self.assertEqual(got[1][0]["name"], "写真\u3000001.png", "a Japanese space stays")
        self.assertEqual(got[2][0]["name"], "gpj.exe", "a direction mark goes")
        self.assertEqual(got[3][0]["name"], "a.png", "a broken character goes")
        self.assertEqual(got[4][0]["name"], "x" * 118 + '"\\', "its last 120, quotes and backslashes as they are")
        frame = protocol.photo_frame(b"\xff\xd8\xff", "image/jpeg", 1, 1, name="\U0001F3D4" * 400, taken=0)
        self.assertLessEqual(int.from_bytes(frame[:4], "big"), protocol.PHOTO_HEADER_BYTES)


# ── A pretend network camera ────────────────────────────────────────────────────────────────────────────────────────

class PretendCamera:
    """/snapshot.jpg, /stream (MJPEG, each part's length), /stream-nolength, /basic.jpg and /digest.jpg (user "maya",
    password "p@ss word"), /page (not a picture), on 127.0.0.1. `picture` is what it shows; `gets` counts snapshots."""

    USER, PASSWORD, REALM, NONCE = "maya", "p@ss word", "cam", "5ca1ab1e"

    def __init__(self, picture):
        self.picture = picture
        self.gets = 0
        self.down = False
        self.half = False  # /snapshot.jpg says its whole length, sends 10 bytes and hangs up
        camera = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if camera.down:
                    self.close_connection = True
                    return
                path = self.path.split("?")[0]
                if path == "/snapshot.jpg":
                    camera.gets += 1
                    if camera.half:
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(camera.picture)))
                        self.end_headers()
                        self.wfile.write(camera.picture[:10])
                        self.close_connection = True
                        return
                    return self.picture_out(camera.picture)
                if path == "/nolength.jpg":  # no length: the picture ends when the camera hangs up
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.end_headers()
                    self.wfile.write(camera.picture[:10] if camera.half else camera.picture)
                    self.close_connection = True
                    return
                if path == "/basic.jpg":
                    import base64
                    expected = "Basic " + base64.b64encode(f"{camera.USER}:{camera.PASSWORD}".encode()).decode()
                    if self.headers.get("Authorization") != expected:
                        return self.ask('Basic realm="cam"')
                    return self.picture_out(camera.picture)
                if path == "/digest.jpg":
                    if not camera.digest_ok(self.headers.get("Authorization", ""), "GET"):
                        return self.ask(f'Digest realm="{camera.REALM}", qop="auth", nonce="{camera.NONCE}", algorithm=MD5')
                    return self.picture_out(camera.picture)
                if path in ("/stream", "/stream-nolength"):
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=--myboundary")
                    self.end_headers()
                    try:
                        while not camera.down:
                            data = camera.picture
                            head = "--myboundary\r\nContent-Type: image/jpeg\r\n"
                            if path == "/stream":
                                head += f"Content-Length: {len(data)}\r\n"
                            self.wfile.write(head.encode() + b"\r\n" + data + b"\r\n")
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        pass
                    return
                body = b"<html>a camera's page</html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def picture_out(self, data):
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def ask(self, challenge):
                self.send_response(401)
                self.send_header("WWW-Authenticate", challenge)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def digest_ok(self, header, method):
        if not header.startswith("Digest "):
            return False
        fields = {k: a or b for k, a, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]*))', header[7:])}
        md5 = lambda text: hashlib.md5(text.encode()).hexdigest()  # noqa: E731
        ha1 = md5(f"{self.USER}:{self.REALM}:{self.PASSWORD}")
        ha2 = md5(f"{method}:{fields.get('uri')}")
        expected = md5(f"{ha1}:{self.NONCE}:{fields.get('nc')}:{fields.get('cnonce')}:{fields.get('qop')}:{ha2}")
        return fields.get("username") == self.USER and fields.get("response") == expected

    def stop(self):
        self.down = True
        self.server.shutdown()
        self.server.server_close()


@needs_pillow
class CameraTest(unittest.TestCase):
    def setUp(self):
        self.red, self.blue = jpeg((220, 30, 30)), jpeg((30, 30, 220))
        self.camera = PretendCamera(self.red)
        self.opened = []

    def tearDown(self):
        for camera in self.opened:
            camera.close()
        self.camera.stop()

    def open(self, address, **options):
        camera = cam.open_camera(address, log=lambda text: None, **options)
        self.opened.append(camera)
        return camera

    def address(self, path, user=None, password=None):
        if user is None:
            return self.camera.url + path
        from urllib.parse import quote
        return self.camera.url.replace("http://", f"http://{quote(user)}:{quote(password, safe='')}@") + path

    def test_a_camera_that_hangs_up_halfway_is_tried_again_never_the_end(self):
        camera = self.open(self.address("/snapshot.jpg"))
        self.camera.half = True
        with self.assertRaisesRegex(cam.CameraError, "can't reach it"):
            camera.read(fresh=True)
        later = self.open(self.address("/snapshot.jpg"))  # halfway from the start: tried again when it answers
        with self.assertRaisesRegex(cam.CameraError, "can't reach it"):
            later.read()
        self.camera.half = False
        self.assertEqual(later.read(), self.red)
        self.assertEqual(camera.read(fresh=True), self.red)
        no_length = self.open(self.address("/nolength.jpg"))
        self.assertEqual(no_length.read(fresh=True), self.red, "a whole picture with no length is fine")
        self.camera.half = True
        with self.assertRaisesRegex(cam.CameraError, "came cut"):
            no_length.read(fresh=True)

    def test_a_picture_address(self):
        camera = self.open(self.address("/snapshot.jpg"))
        self.assertEqual(camera.read(), self.red, "the first answer is used")
        self.camera.picture = self.blue
        self.assertEqual(camera.read(), self.blue)
        gets = self.camera.gets
        camera.read(fresh=True)
        self.assertEqual(self.camera.gets, gets + 1, "fresh: asked again")

    def test_a_stream_with_and_without_each_parts_length(self):
        for path in ("/stream", "/stream-nolength"):
            camera = self.open(self.address(path))
            self.assertEqual(camera.read(), self.red, path)
            self.camera.picture = self.blue
            deadline = time.monotonic() + 3
            while camera.read() != self.blue and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(camera.read(fresh=True), self.blue, path)
            self.camera.picture = self.red

    def test_a_user_name_and_password_basic_and_digest(self):
        for path in ("/basic.jpg", "/digest.jpg"):
            self.assertEqual(self.open(self.address(path, "maya", "p@ss word")).read(), self.red, path)
            wrong = self.open(self.address(path, "maya", "nope"))
            with self.assertRaisesRegex(cam.CameraError, "wrong user name or password"):
                wrong.read()

    def test_not_a_picture_and_not_there(self):
        with self.assertRaisesRegex(cam.CameraError, "doesn't give a picture"):
            self.open(self.address("/page"))
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        later = self.open(f"http://127.0.0.1:{port}/snapshot.jpg")
        with self.assertRaisesRegex(cam.CameraError, "can't reach it"):
            later.read()

    def test_the_log_never_shows_the_password(self):
        self.assertEqual(cam.hide("rtsp://maya:secret@10.0.0.2:554/stream1"), "rtsp://maya:•••@10.0.0.2:554/stream1")
        self.assertEqual(cam.hide("http://10.0.0.2/snapshot.jpg"), "http://10.0.0.2/snapshot.jpg")
        self.assertEqual(cam._without("rtsp://maya:secret@10.0.0.2 refused", "rtsp://maya:secret@10.0.0.2/"), "rtsp://maya:•••@10.0.0.2 refused")

    def test_stream_parts(self):
        def reader(data, step=7):
            chunks = [data[i:i + step] for i in range(0, len(data), step)]
            return lambda n: chunks.pop(0) if chunks else b""
        parts = b"".join(b"--x\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n" % (len(p), p) for p in (b"AA", b"BBB"))
        self.assertEqual(list(cam.frames(reader(parts), b"x")), [b"AA", b"BBB"])
        bare = b"--x\r\nContent-Type: image/jpeg\r\n\r\nAA\r\n--x\r\n\r\nBBB\r\n--x\r\n"
        self.assertEqual(list(cam.frames(reader(bare), b"x")), [b"AA", b"BBB"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg on this computer")
    def test_ffmpeg_reads_a_stream(self):
        camera = self.open(self.address("/stream"), with_ffmpeg=True)
        picture = camera.read(fresh=True)
        self.assertTrue(picture.startswith(b"\xff\xd8"))
        self.assertEqual(Image.open(io.BytesIO(picture)).size, (64, 48))
        self.assertGreater(Image.open(io.BytesIO(picture)).getpixel((32, 24))[0], 150, "red, as the camera shows")

    def test_no_ffmpeg_says_how(self):
        program = shutil.which
        try:
            cam.shutil.which = lambda name: None
            with self.assertRaisesRegex(cam.CameraError, "needs ffmpeg"):
                cam.open_camera("rtsp://10.0.0.2/stream1")
        finally:
            cam.shutil.which = program


# ── The bridges as people run them, against the pretend line ────────────────────────────────────────────────────────

class Program:
    """`python -m chrysty …` in its own process, its log kept."""

    def __init__(self, args, env=None):
        self.process = subprocess.Popen([sys.executable, "-m", "chrysty", *args, "--machine"], cwd=os.path.join(HERE, ".."),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        env={**os.environ, "PYTHONUTF8": "1", **(env or {})})
        self.lines = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.process.stdout:
            self.lines.append(raw.decode("utf-8", "replace").rstrip())

    def said(self, text, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(text in line for line in self.lines):
                return True
            time.sleep(0.05)
        raise AssertionError(f"never said {text!r}:\n" + "\n".join(self.lines[-20:]))

    def stop(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=5)
        self.process.stdout.close()


def no_pillow_here(folder):
    """A folder that, first on PYTHONPATH, hides Pillow from a program (as on a computer without it)."""
    os.makedirs(os.path.join(folder, "PIL"), exist_ok=True)
    with open(os.path.join(folder, "PIL", "__init__.py"), "w", encoding="utf-8") as handle:
        handle.write('raise ImportError("no Pillow on this computer")\n')
    return {"PYTHONPATH": folder}


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.programs = []

    def tearDown(self):
        for program in self.programs:
            program.stop()
        self.line.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def run_bridge(self, *args, env=None):
        program = Program([*args, "--code", "K7Q-29F", "--line", self.line.url,
                           "--key-file", os.path.join(self.folder, "device.key")], env=env)
        self.programs.append(program)
        return program

    def messages(self, kind, seconds):
        """Every message of that kind within `seconds`."""
        out = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                out.append(self.line.next(kind, timeout=max(0.05, deadline - time.monotonic())))
            except AssertionError:
                break
        return out

    def reading(self, name, value, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = self.line.next("r", timeout=max(0.05, deadline - time.monotonic()))
            if message["r"].get(name) == value:
                return
        raise AssertionError(f"no reading {name}={value!r}")

    @needs_pillow
    def test_the_camera_bridge(self):
        camera = PretendCamera(jpeg((220, 30, 30)))
        try:
            self.run_bridge("camera", camera.url + "/snapshot.jpg", "--name", "Front door", "--every", "1", "--lost-after", "2")
            hello = self.line.next("hello", timeout=8)
            self.assertEqual([c["name"] for c in hello["commands"]], ["snap"])
            self.assertEqual(hello["commands"][0]["risky"], False)
            self.assertEqual([e["name"] for e in hello["events"]], ["camera_lost", "camera_back"])
            self.reading("camera", "ok")
            first = self.line.next("photo", timeout=5)
            self.assertEqual(header_of(first[1])[0]["type"], "image/jpeg")
            self.assertEqual(self.messages("photo", 2.5), [], "the same picture again: nothing sent")
            camera.picture = jpeg((30, 30, 220))
            self.line.next("photo", timeout=4)
            self.line.send({"t": "do", "id": "cmd-1", "name": "snap", "args": {}, "limit": 30, "by": "Maya"})
            self.assertEqual(self.line.next("done", timeout=5), {"t": "done", "id": "cmd-1", "ok": True, "v": "sent"})
            self.line.next("photo", timeout=3)
            camera.stop()
            lost = self.line.next("e", timeout=8)
            self.assertEqual(lost["n"], "camera_lost")
            self.line.send({"t": "do", "id": "cmd-2", "name": "snap", "args": {}, "limit": 30, "by": "Maya"})
            done = self.line.next("done", timeout=12)
            self.assertFalse(done["ok"])
            self.assertIn("can't reach it", done["err"])
        finally:
            camera.down = True

    def write(self, name, data, when):
        path = os.path.join(self.folder, "card", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
        os.utime(path, (when, when))
        return path

    @needs_pillow
    def test_the_folder_bridge(self):
        now = time.time()
        self.write("DCIM/100MEDIA/DJI_0002.JPG", jpeg(size=(2400, 1600), noise=True, quality=95,
                   exif=exif_of("2026:12:15 09:12:03", "+01:00", maker="DJI", gps=True)), now - 50)
        self.write("DCIM/100MEDIA/DJI_0001.JPG", jpeg((10, 200, 10)), now - 60)
        self.write("DCIM/100MEDIA/notes.txt", b"not a photo", now - 40)
        self.write("DCIM/.thumbnails/t.jpg", jpeg(), now - 30)
        self.write("DCIM/101MEDIA/scan.png", __import__("chrysty.pretend", fromlist=["_png"])._png(20, 10, [1, 2, 3]), now - 20)
        bridge = self.run_bridge("folder", os.path.join(self.folder, "card"), "--name", "SkyCheck", "--every", "0.5")
        hello = self.line.next("hello", timeout=8)
        self.assertEqual([e["name"] for e in hello["events"]], ["photos_in"])
        got = [header_of(self.line.next("photo", timeout=8)[1]) for _ in range(3)]
        self.assertEqual([h["name"] for h, _ in got], ["DCIM/100MEDIA/DJI_0001.JPG", "DCIM/100MEDIA/DJI_0002.JPG", "DCIM/101MEDIA/scan.png"])
        self.assertEqual(got[1][0]["taken"], 1797322323000, "the time the camera says")
        self.assertEqual(got[0][0]["taken"], int(now - 60) * 1000 + round((now - 60) % 1 * 1000), "else the file's time")
        self.assertLessEqual(len(got[1][1]), 524288)
        self.assertNotIn(b"2026:12:15 09:12:03", got[1][1], "the big one made smaller: nothing hidden left in it")
        self.assertNotIn(b"Exif\x00\x00", got[1][1])
        done = self.line.next("e", timeout=8)
        self.assertEqual((done["n"], done["d"]), ("photos_in", {"count": 3, "first": "DCIM/100MEDIA/DJI_0001.JPG", "last": "DCIM/101MEDIA/scan.png"}))
        bridge.stop()
        # Started again: nothing goes twice; a new photo goes alone.
        self.line.stop()
        self.line = FakeLine()
        bridge = self.run_bridge("folder", os.path.join(self.folder, "card"), "--name", "SkyCheck", "--every", "0.5")
        self.line.next("hello", timeout=8)
        self.write("DCIM/101MEDIA/DJI_0003.JPG", jpeg((1, 1, 1)), now)
        header, _ = header_of(self.line.next("photo", timeout=8)[1])
        self.assertEqual(header["name"], "DCIM/101MEDIA/DJI_0003.JPG")
        self.assertEqual(self.line.next("e", timeout=8)["d"]["count"], 1)
        self.assertEqual(self.messages("photo", 1.5), [])

    @needs_pillow
    def test_the_folder_bridge_without_pillow(self):
        now = time.time()
        small = jpeg((10, 200, 10), exif=exif_of("2026:12:15 09:12:03", "+01:00", maker="DJI", gps=True))
        self.write("a.jpg", small, now - 60)
        self.write("b.jpg", jpeg(size=(2400, 1600), noise=True, quality=95), now - 50)
        huge = self.write("huge.jpg", b"", now - 40)
        with open(huge, "r+b") as handle:
            handle.truncate(64_000_001)  # over 64 MB: no camera's photo
        os.utime(huge, (now - 40, now - 40))
        bridge = self.run_bridge("folder", os.path.join(self.folder, "card"), "--every", "0.5",
                                 env=no_pillow_here(os.path.join(self.folder, "nopil")))
        bridge.said("Pillow isn't installed")
        header, picture = header_of(self.line.next("photo", timeout=8)[1])
        self.assertEqual((header["name"], header["taken"], header["w"], header["h"]), ("a.jpg", 1797322323000, 64, 48))
        self.assertNotIn(b"DJI", picture, "cleaned without Pillow too")
        bridge.said("skipped (not a JPEG, PNG or WebP, or too big without Pillow): b.jpg")
        bridge.said("skipped (over 64 MB): huge.jpg")
        self.assertEqual(self.line.next("e", timeout=8)["d"]["count"], 1)
        time.sleep(1.5)  # three more looks
        self.assertEqual(sum("huge.jpg" in line for line in bridge.lines), 1, "said once, never again at each look")

    def test_a_photo_still_being_written_waits(self):
        folder = Folder(os.path.join(self.folder, "card"), os.path.join(self.folder, "x.sent"))
        self.assertIsNone(folder.look(), "not there yet")
        path = self.write("one.jpg", b"\xff\xd8\xff" + b"0" * 10, time.time() - 5)
        self.assertEqual(folder.look(), [], "seen once: not ready")
        with open(path, "ab") as handle:
            handle.write(b"more")
        self.assertEqual(folder.look(), [], "it changed: not ready")
        ready = folder.look()
        self.assertEqual([rel for _, rel, _, _ in ready], ["one.jpg"])
        folder.remember(ready[0][2])
        self.assertEqual(folder.look(), [])
        again = Folder(os.path.join(self.folder, "card"), os.path.join(self.folder, "x.sent"))
        again.look()
        self.assertEqual(again.look(), [], "remembered across starts")

    def test_skip_existing(self):
        self.write("old.jpg", b"\xff\xd8\xff" + b"1" * 10, time.time() - 5)
        folder = Folder(os.path.join(self.folder, "card"), os.path.join(self.folder, "y.sent"))
        self.assertTrue(folder.first_run)
        self.assertEqual(folder.skip_all(), 1)
        folder.look()
        self.assertEqual(folder.look(), [])
        self.write("new.jpg", b"\xff\xd8\xff" + b"2" * 10, time.time() - 5)
        folder.look()
        self.assertEqual([rel for _, rel, _, _ in folder.look()], ["new.jpg"])


if __name__ == "__main__":
    unittest.main()
