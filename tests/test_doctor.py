"""chrysty doctor and the device's own log (devices/python/README.md, "When something goes wrong").

Everything runs on this computer: the line the doctor reaches is a LocalLine on 127.0.0.1, keys live in a temporary
CHRYSTY_HOME.
"""

import argparse
import contextlib
import io
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from chrysty import device as dev  # noqa: E402
from chrysty import doctor  # noqa: E402
from chrysty.localline import LocalLine  # noqa: E402


@contextlib.contextmanager
def place():
    """A folder for chrysty.toml (the current one) and another for keys and logs (CHRYSTY_HOME)."""
    old = os.getcwd()
    with tempfile.TemporaryDirectory() as here, tempfile.TemporaryDirectory() as keys:
        os.chdir(here)
        try:
            with unittest.mock.patch.dict(os.environ, {"CHRYSTY_HOME": keys}):
                os.environ.pop("CHRYSTY_LINE", None)
                yield here, keys
        finally:
            os.chdir(old)


def note(path, text):
    """A line in a device's journal, on disk now."""
    journal = dev.Journal(path)
    journal.write(text)
    journal.flush()


def run(**given):
    args = argparse.Namespace(config="chrysty.toml", name=None, line=None, lines=15, timeout=3.0)
    for key, value in given.items():
        setattr(args, key, value)
    out = []
    report = doctor.run_doctor(args, out=out.append)
    return report, "\n".join(out)


class JournalTest(unittest.TestCase):
    def test_it_keeps_lines_with_their_time_and_never_a_key_or_a_code(self):
        with tempfile.TemporaryDirectory() as where:
            journal = dev.Journal(os.path.join(where, "rover.log"))
            journal.write("paired with cdk1.0123456789abcdef0123456789abcdef.abc_DEF-123 from K7Q-29F")
            journal.write("not claimed yet: claim code K7Q2-9FM4-X8PD, factory ABCDE-FGHJK-LMNPQ-RSTUV")
            journal.write("line: can't reach it\n(timed out)")
            journal.flush()
            lines = dev.read_journal(journal.path)
        self.assertEqual(len(lines), 3, "one line each, even a message with a line break")
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d paired with ••• from •••$")
        self.assertTrue(lines[1].endswith("claim code •••, factory •••"))
        self.assertTrue(lines[2].endswith("line: can't reach it (timed out)"))

    def test_writing_never_waits_for_the_disk(self):
        with tempfile.TemporaryDirectory() as where:
            journal = dev.Journal(os.path.join(where, "rover.log"))
            with journal._disk:  # the disk is busy: a write still returns at once
                started = time.monotonic()
                journal.write("stopped: Stop by Ada")
                self.assertLess(time.monotonic() - started, 0.5)
            journal.flush()
            self.assertTrue(dev.read_journal(journal.path)[-1].endswith("stopped: Stop by Ada"))

    def test_it_stays_short(self):
        with tempfile.TemporaryDirectory() as where:
            journal = dev.Journal(os.path.join(where, "rover.log"))
            for number in range(dev.JOURNAL_LINES * 2 + 5):
                journal.write(f"line {number}")
                if number % 50 == 0:
                    journal.flush()
            journal.flush()
            lines = dev.read_journal(journal.path, 10_000)
            self.assertLessEqual(len(lines), dev.JOURNAL_LINES * 2)
            self.assertTrue(lines[-1].endswith(f"line {dev.JOURNAL_LINES * 2 + 4}"), "the newest stays")

    def test_a_folder_it_cannot_write_changes_nothing(self):
        with tempfile.TemporaryDirectory() as where:
            blocked = os.path.join(where, "a-file")
            with open(blocked, "w") as handle:
                handle.write("not a folder")
            journal = dev.Journal(os.path.join(blocked, "rover.log"))
            journal.write("still fine")
            journal.flush()  # no error

    def test_a_device_writes_what_it_says_next_to_its_key_but_never_a_reply_s_words(self):
        with tempfile.TemporaryDirectory() as keys:
            heard = []
            device = dev.Device(name="Rover", key_file=os.path.join(keys, "rover.key"), log=heard.append)
            device._log("line: answered 503, trying again in 2.0 s")
            worker = threading.Thread(target=device._voice_loop, daemon=True)
            worker.start()
            with device._wake:
                device._voice_in.append(("said", {"words": "Your pills are in the kitchen", "spoken": True}))
                device._wake.notify_all()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any(text.startswith("said") for text in heard):
                time.sleep(0.02)
            device._closed.set()
            worker.join(2)
            device.journal.flush()
            lines = dev.read_journal(os.path.join(keys, "rover.log"))
        self.assertEqual(dev.journal_path(os.path.join(keys, "rover.key")), os.path.join(keys, "rover.log"))
        self.assertEqual(heard, ["line: answered 503, trying again in 2.0 s", "said: Your pills are in the kitchen"],
                         "the terminal gets the words")
        self.assertTrue(lines[0].endswith("line: answered 503, trying again in 2.0 s"))
        self.assertTrue(lines[1].endswith(" said a reply"))
        self.assertNotIn("pills", "\n".join(lines))


class DoctorTest(unittest.TestCase):
    def test_a_good_device_reaches_its_line_and_shows_its_log(self):
        line = LocalLine()
        try:
            with place() as (here, keys):
                with open("chrysty.toml", "w", encoding="utf-8") as handle:
                    handle.write('name = "Rover"\nbridge = "pretend"\nargs = []\n')
                with open(os.path.join(keys, "rover.key"), "w") as handle:
                    handle.write("cdk1." + "0" * 32 + ".x")
                note(os.path.join(keys, "rover.log"), "connected as Rover")
                report, text = run(line=line.url)
        finally:
            line.stop()
        self.assertEqual(report.fixes, 0, text)
        self.assertIn("Rover has its key", text)
        self.assertIn(f"this computer reaches its line ({line.url})", text)
        self.assertIn("Lately, Rover", text)
        self.assertIn("connected as Rover", text)
        self.assertNotIn("cdk1.", text, "a key is never shown")

    def test_what_a_bridge_needs_and_a_line_it_cannot_reach(self):
        with place():
            with open("chrysty.toml", "w", encoding="utf-8") as handle:
                handle.write('name = "Scale"\nbridge = "ble"\nargs = ["--scale"]\n')
            with unittest.mock.patch.object(doctor, "_has", lambda module: module != "bleak"):
                report, text = run(line="http://127.0.0.1:9", timeout=1.0)
        self.assertEqual(report.fixes, 2, text)
        self.assertIn("pip install bleak", text)
        self.assertIn("can't reach its line at http://127.0.0.1:9", text)
        self.assertIn("Scale has no key here yet", text)

    def test_home_assistant_s_token_is_checked_never_shown(self):
        with place():
            with open("chrysty.toml", "w", encoding="utf-8") as handle:
                handle.write('name = "Home"\nbridge = "ha"\nargs = ["http://ha.local:8123", "--token-env", "MY_HA"]\n')
            line = LocalLine()
            try:
                with unittest.mock.patch.dict(os.environ, {"MY_HA": "secret-token-123"}):
                    report, text = run(line=line.url)
                os.environ.pop("MY_HA", None)
                missing, text2 = run(line=line.url)
            finally:
                line.stop()
        self.assertEqual(report.fixes, 0, text)
        self.assertIn("MY_HA is set (not shown)", text)
        self.assertNotIn("secret-token-123", text)
        self.assertEqual(missing.fixes, 1, text2)
        self.assertIn("MY_HA isn't set here", text2)

    def test_the_simulated_home_lists_each_device_and_needs_no_line_when_local(self):
        with place() as (here, keys):
            with open("chrysty.toml", "w", encoding="utf-8") as handle:
                handle.write('name = "Home"\nbridge = "sim"\nargs = ["--local"]\n')
            for name in ("rover", "feeder"):
                with open(os.path.join(keys, f"sim-{name}.key"), "w") as handle:
                    handle.write("cdk1.x")
            note(os.path.join(keys, "sim-rover.log"), "connected as Rover")
            report, text = run()
        self.assertEqual(report.fixes, 0, text)
        self.assertIn("sim-feeder has its key", text)
        self.assertIn("sim-rover has its key", text)
        self.assertIn("sim --local: a line on this computer, nothing to reach", text)
        self.assertIn("connected as Rover", text)
        self.assertIn("no log yet for sim-feeder", text)

    def test_cloudflare_s_refusal_is_named_and_the_line_s_own_answers_still_reach(self):
        import urllib.error

        def answering(status, body):
            def urlopen(request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, status, "", {}, io.BytesIO(body))
            return urlopen

        with unittest.mock.patch("urllib.request.urlopen", answering(403, b"error code: 1010")):
            why = doctor._reach("https://line.example", 1.0)
        self.assertEqual(why, "Cloudflare refused this computer, error code: 1010")
        for status, body in ((404, b"not found"), (403, b'{"error": "off"}')):
            with unittest.mock.patch("urllib.request.urlopen", answering(status, body)):
                self.assertIsNone(doctor._reach("https://line.example", 1.0), status)
        with place():
            with unittest.mock.patch("urllib.request.urlopen", answering(403, b"error code: 1010")):
                report, text = run(line="https://line.example", timeout=1.0)
        self.assertIn("its line at https://line.example refused this computer", text)
        self.assertIn("pip install -U chrysty", text)

    def test_main_exits_1_when_something_needs_fixing(self):
        with place():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = doctor.main(["--name", "Nobody", "--line", "http://127.0.0.1:9", "--timeout", "1"])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("1 to fix", out.getvalue())


if __name__ == "__main__":
    unittest.main()
