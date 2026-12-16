"""Step 5, devices people buy, against the pretend line (no network, no chrysty):

    cd mugen/devices/python && py -3 -m unittest tests.test_units -v

A factory code makes a unit: its key, and its claim code kept beside it. While nobody has claimed it, its line waits
(on_unclaimed gets the code, for its screen) and never times out. Claimed, it comes back at once as its owner's device.
Given back (its owner removed it, or its reset button), it keeps its key, comes back and waits for the next owner.
Removed for good, it forgets both. A device paired the usual way has no claim code and can't reset itself.
Claimed, the line gives it a new key for its owner: kept beside the old one until the line has taken it once.
"""

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from chrysty import Device, LineRefused  # noqa: E402
from chrysty import protocol as p  # noqa: E402
from chrysty import unit as unit_mode  # noqa: E402
from chrysty.device import claim_code, claim_file, next_key_file, reset_unit  # noqa: E402
from tests.test_device import KEY, FakeLine  # noqa: E402

FACTORY = "ABCDE-FGHJK-LMNPQ-RSTUV"
CLAIM = "K7Q2-9FM4-X8PD"
# The key the line gives the unit for its owner (the same device id as KEY).
NEW_KEY = "cdk1." + "ab" * 16 + "." + "N" * 43


def wait_for(check, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return check()


class UnitTest(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.line.claim = CLAIM
        self.folder = tempfile.mkdtemp()
        self.key_file = os.path.join(self.folder, "bolt.key")
        self.said = []
        self.devices = []

    def tearDown(self):
        for device in self.devices:
            device.close()
        self.line.stop()

    def device(self, code=None):
        device = Device(code=code, name="Bolt", line=self.line.url, key_file=self.key_file, log=self.said.append)
        self.devices.append(device)
        return device

    def make_unit(self):
        """The factory's step: the unit trades the factory code for its key and claim code (python -m chrysty unit)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(unit_mode.main(["--factory", FACTORY, "--name", "Bolt", "--line", self.line.url, "--key-file", self.key_file]), 0)
        return out.getvalue()

    def test_the_factory_code_makes_a_unit_with_its_claim_code(self):
        printed = self.make_unit()
        self.assertEqual(self.line.paired[0]["code"], FACTORY, "the factory code goes as typed: the line reads it")
        with open(self.key_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), KEY)
        self.assertEqual(claim_code(self.key_file), CLAIM)
        self.assertTrue(claim_file(self.key_file).endswith("bolt.key.claim"))
        self.assertIn(CLAIM, printed)
        # Again: no new pairing, the same claim code (its screen can ask for it any time).
        again = io.StringIO()
        with contextlib.redirect_stdout(again):
            self.assertEqual(unit_mode.main(["--name", "Bolt", "--line", self.line.url, "--key-file", self.key_file]), 0)
        self.assertEqual(len(self.line.paired), 1)
        self.assertIn(CLAIM, again.getvalue())

    def test_a_usual_pairing_has_no_claim_code(self):
        self.line.claim = None
        device = self.device(code="K7Q-29F")
        device.start()
        self.line.next("hello")
        self.assertTrue(device.connected.wait(3))
        self.assertIsNone(claim_code(self.key_file))
        self.assertIsNone(device.claim)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.assertEqual(unit_mode.main(["--name", "Bolt", "--line", self.line.url, "--key-file", self.key_file]), 2)
        self.assertIn("no claim code", out.getvalue())

    def test_unclaimed_it_waits_and_shows_its_code_then_claimed_it_comes_back_as_its_owners(self):
        self.make_unit()
        self.line.unclaimed = True
        shown = []
        device = self.device()
        device.on_unclaimed(shown.append)
        device.start()
        self.line.next("hello")
        self.assertTrue(wait_for(lambda: shown == [CLAIM]), "on_unclaimed gets its claim code")
        self.assertTrue(device.unclaimed)
        self.assertFalse(device.connected.is_set())
        # It waits past the hello's time (5 s) without opening the line again, and answers nothing it can't do.
        time.sleep(p.HELLO_MS / 1000 + 0.8)
        self.assertEqual(self.line.connections, 1, "a waiting unit keeps its line")
        self.assertIsNone(device.failure)
        # Someone typed its code in the app: the line says claimed, the unit comes back at once.
        self.line.unclaimed = False
        self.line.send({"t": "bye", "why": "claimed"})
        self.line.close(self.line.conn, p.CLOSE_CLAIMED)
        started = time.monotonic()
        self.assertTrue(device.connected.wait(3), "welcomed as its owner's device")
        self.assertLess(time.monotonic() - started, 1.5, "at once, not after a backoff")
        self.assertFalse(device.unclaimed)
        self.assertEqual(self.line.connections, 2)
        self.assertTrue(os.path.exists(self.key_file))

    def test_given_back_it_keeps_its_key_and_waits_for_the_next_owner(self):
        self.make_unit()
        shown = []
        device = self.device()
        device.on_unclaimed(shown.append)
        device.start()
        self.line.next("hello")
        self.assertTrue(device.connected.wait(3))
        # Its owner removed it: the line says released (never removed, for a unit).
        self.line.unclaimed = True
        self.line.send({"t": "bye", "why": "released"})
        self.line.close(self.line.conn, p.CLOSE_RELEASED)
        self.assertTrue(wait_for(lambda: shown == [CLAIM]), "back, waiting, its code shown again")
        self.assertIsNone(device.failure)
        self.assertTrue(os.path.exists(self.key_file), "a unit keeps its key")
        self.assertEqual(claim_code(self.key_file), CLAIM)
        self.assertEqual(self.line.connections, 2)

    def test_removed_for_good_it_forgets_its_key_and_claim_code(self):
        # Its maker's app was deleted and its last owner removed it: nobody can claim it again.
        self.make_unit()
        device = self.device()
        device.start()
        self.line.next("hello")
        self.assertTrue(device.connected.wait(3))
        self.line.send({"t": "bye", "why": "removed"})
        self.assertTrue(wait_for(lambda: device.failure is not None))
        self.assertIsInstance(device.failure, LineRefused)
        self.assertEqual(device.failure.why, "removed")
        self.assertFalse(os.path.exists(self.key_file))
        self.assertFalse(os.path.exists(claim_file(self.key_file)))

    def test_its_reset_button_asks_the_line_with_its_own_key(self):
        self.make_unit()
        self.assertTrue(reset_unit(self.line.url, self.key_file))
        self.assertEqual(self.line.resets, [f"Bearer {KEY}"])
        self.line.reset_answer = (200, {"ok": True, "released": False})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(unit_mode.main(["--reset", "--name", "Bolt", "--line", self.line.url, "--key-file", self.key_file]), 0)
        self.assertIn("nobody had it", out.getvalue())
        self.assertTrue(os.path.exists(self.key_file), "a reset keeps the key: the unit waits for its next owner")
        # A device paired the usual way: the line says not_unit (its owners remove it in the app).
        self.line.reset_answer = (403, {"ok": False, "error": "not_unit"})
        with self.assertRaises(LineRefused) as refused:
            reset_unit(self.line.url, self.key_file)
        self.assertEqual(refused.exception.why, "not_unit")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(unit_mode.main(["--reset", "--name", "Bolt", "--line", self.line.url, "--key-file", self.key_file]), 2)
        self.assertIn("remove this device in the app", err.getvalue())

    # ── Its key, for its owner (the line gives a new one once someone claimed it) ──────────────────────────────────

    def connected_unit(self):
        self.make_unit()
        device = self.device()
        device.start()
        self.line.next("hello")
        self.assertTrue(device.connected.wait(3))
        return device

    def test_a_new_key_is_kept_beside_the_old_one_then_taken(self):
        device = self.connected_unit()
        self.line.keys = [KEY, NEW_KEY]
        device.connected.clear()
        self.line.send({"t": "key", "key": NEW_KEY})
        self.assertTrue(wait_for(lambda: self.line.connections == 2), "it opens its line again at once, with the new key")
        self.assertTrue(device.connected.wait(3))
        self.assertEqual(self.line.used, [f"Bearer {KEY}", f"Bearer {NEW_KEY}"])
        self.assertTrue(wait_for(lambda: not os.path.exists(next_key_file(self.key_file))))
        with open(self.key_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), NEW_KEY, "taken once: it is the key now")
        self.assertEqual(claim_code(self.key_file), CLAIM, "its claim code stays (its next owner adds it with it)")
        self.assertIn("its new key works: the old one opens nothing now", self.said)
        self.assertIsNone(device.failure)

    def test_a_new_key_the_line_doesnt_take_goes_back_to_the_old_one(self):
        # The line gave another key since (a second try): the one it kept is refused, the old one still opens.
        device = self.connected_unit()
        self.line.bad_keys = [NEW_KEY]
        device.connected.clear()
        self.line.send({"t": "key", "key": NEW_KEY})
        self.assertTrue(wait_for(lambda: self.line.connections == 3, 5), "refused, then back with the old key at once")
        self.assertTrue(device.connected.wait(3))
        self.assertEqual(self.line.used, [f"Bearer {KEY}", f"Bearer {NEW_KEY}", f"Bearer {KEY}"])
        self.assertFalse(os.path.exists(next_key_file(self.key_file)))
        with open(self.key_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), KEY)
        self.assertIsNone(device.failure, "a refused new key never stops it")

    def test_a_key_for_another_device_is_ignored(self):
        device = self.connected_unit()
        self.line.send({"t": "key", "key": "cdk1." + "cd" * 16 + "." + "Z" * 43})
        self.line.send({"t": "key", "key": "not a key"})
        self.assertTrue(wait_for(lambda: self.said.count("line: a new key that isn't for this device, ignored") == 2))
        self.assertFalse(os.path.exists(next_key_file(self.key_file)))
        self.assertEqual(self.line.connections, 1, "its line stays open")
        self.assertTrue(device.connected.is_set())

    def test_a_unit_that_lost_power_before_its_new_key_was_taken_opens_with_it(self):
        self.make_unit()
        with open(next_key_file(self.key_file), "w", encoding="utf-8") as handle:
            handle.write(NEW_KEY + "\n")
        self.line.keys = [NEW_KEY]
        device = self.device()
        device.start()
        self.line.next("hello")
        self.assertTrue(device.connected.wait(3))
        self.assertEqual(self.line.used, [f"Bearer {NEW_KEY}"])
        with open(self.key_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), NEW_KEY)

    def test_its_reset_button_tries_its_new_key_first(self):
        self.make_unit()
        with open(next_key_file(self.key_file), "w", encoding="utf-8") as handle:
            handle.write(NEW_KEY + "\n")
        # Not taken yet: the line says not_unit for it, and the old key gives it back.
        self.line.reset_answers = {f"Bearer {NEW_KEY}": (403, {"ok": False, "error": "not_unit"})}
        self.assertTrue(reset_unit(self.line.url, self.key_file))
        self.assertEqual(self.line.resets, [f"Bearer {NEW_KEY}", f"Bearer {KEY}"])
        # Taken (the line finalized it, the unit lost power before replacing its file): the new key alone does it.
        self.line.resets = []
        self.line.reset_answers = {f"Bearer {KEY}": (403, {"ok": False, "error": "not_unit"})}
        self.assertTrue(reset_unit(self.line.url, self.key_file))
        self.assertEqual(self.line.resets, [f"Bearer {NEW_KEY}"])

    def test_removed_for_good_it_forgets_a_new_key_too(self):
        self.make_unit()
        with open(next_key_file(self.key_file), "w", encoding="utf-8") as handle:
            handle.write(NEW_KEY + "\n")
        self.line.keys = [NEW_KEY]
        device = self.device()
        device.start()
        self.line.next("hello")
        self.assertTrue(device.connected.wait(3))
        self.line.send({"t": "bye", "why": "removed"})
        self.assertTrue(wait_for(lambda: device.failure is not None))
        for path in (self.key_file, next_key_file(self.key_file), claim_file(self.key_file)):
            self.assertFalse(os.path.exists(path), path)

    def test_a_full_product_says_so(self):
        self.line.stop()
        self.line = _FullLine()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(unit_mode.main(["--factory", FACTORY, "--name", "Bolt", "--line", self.line.url, "--key-file", self.key_file]), 2)
        self.assertIn("all the units", err.getvalue())
        self.assertFalse(os.path.exists(self.key_file))

    def test_no_key_and_no_factory_code(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(unit_mode.main(["--name", "Bolt", "--line", self.line.url, "--key-file", self.key_file]), 2)
        self.assertIn("--factory", err.getvalue())
        self.assertEqual(self.line.paired, [])

    def test_the_numbers_match_the_line(self):
        self.assertEqual((p.CLOSE_CLAIMED, p.CLOSE_RELEASED), (4012, 4013))
        self.assertEqual((p.FACTORY_CODE_LENGTH, p.CLAIM_CODE_LENGTH), (20, 12))


class _FullLine(FakeLine):
    """A product that made all its units: /v1/pair answers 403 full."""

    def _serve(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        answer = b'{"ok": false, "error": "full"}'
        conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\nContent-Length: " + str(len(answer)).encode() + b"\r\n\r\n" + answer)
        conn.close()


if __name__ == "__main__":
    unittest.main()
