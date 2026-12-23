"""The echo in a live talk (chrysty/echo.py), with made-up time: a pretend speaker plays the agent's voice, a pretend
microphone hears it later and quieter, and a person:

    cd mugen/devices/python && py -3 -m unittest -v tests.test_echo

Most run with a stand-in for the LiveKit SDK's canceller, which says what it was given; the last ones with the real one
(pip install livekit). All need numpy, which comes with the SDK. How it was measured with real voices: docs/agent-log.md.
"""

import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from chrysty import echo as echo_module  # noqa: E402
from chrysty.echo import Echo  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None
try:
    from livekit import rtc as real_rtc

    real_rtc.AudioProcessingModule
except Exception:
    real_rtc = None

VOICE = 24000


def speech(seconds, rate=VOICE, seed=1, loud=4000):
    """Something like speech: a throat's tones that move, three or four syllables a second, a short pause now and then."""
    rng = np.random.default_rng(seed)
    count = int(seconds * rate)
    at = np.arange(count) / rate
    noise = np.fft.rfft(rng.standard_normal(count))
    tones = np.fft.rfftfreq(count, 1 / rate)
    noise *= (tones > 150) / (1 + (tones / 900) ** 2)
    sound = np.fft.irfft(noise, count)
    syllables = np.clip(np.sin(2 * np.pi * 3.5 * at + rng.uniform(0, 6)) + 0.4, 0, None)
    pauses = np.repeat(rng.random(count // (rate // 2) + 1) > 0.15, rate // 2)[:count]
    sound = sound * syllables * pauses
    return sound * loud / np.sqrt(np.mean(sound[np.abs(sound) > 0] ** 2))


def samples(sound):
    return np.clip(np.round(sound), -32768, 32767).astype(np.int16).tobytes()


def level(data):
    data = np.frombuffer(data, dtype=np.int16).astype(float) if isinstance(data, bytes) else data
    return float(np.sqrt(np.mean(data ** 2))) if len(data) else 0.0


class StandIn:
    """`livekit.rtc` with a canceller that notes what it is given and answers with a sound of its own (all 7s)."""

    def __init__(self):
        self.made = []
        stand_in = self

        class AudioFrame:
            def __init__(self, data, sample_rate, num_channels, samples_per_channel):
                self.data, self.sample_rate, self.samples = bytearray(data), sample_rate, samples_per_channel

        class AudioProcessingModule:
            def __init__(self, *, echo_cancellation=False, noise_suppression=False, high_pass_filter=False, auto_gain_control=False):
                self.what = (echo_cancellation, noise_suppression, high_pass_filter, auto_gain_control)
                self.voice, self.heard = [], []
                stand_in.made.append(self)

            @staticmethod
            def _ten_ms(frame):  # the real one takes the whole program down otherwise
                assert frame.samples * 100 == frame.sample_rate and len(frame.data) == frame.samples * 2, (frame.samples, frame.sample_rate)

            def process_reverse_stream(self, frame):
                self._ten_ms(frame)
                self.voice.append(bytes(frame.data))

            def process_stream(self, frame):
                self._ten_ms(frame)
                self.heard.append(bytes(frame.data))
                frame.data[:] = b"\x07\x00" * frame.samples

        self.rtc = types.SimpleNamespace(AudioFrame=AudioFrame, AudioProcessingModule=AudioProcessingModule)


@unittest.skipIf(np is None, "numpy (it comes with the LiveKit SDK)")
class EchoTest(unittest.TestCase):
    def talk(self, voice, person=None, delay=0.15, gain=0.3, rate=16000, read=0.02, rtc=None, delays=None, lost=None, late=None, slow=0):
        """Plays `voice` in pieces of 10 ms, 0.5 s after the start, and reads the microphone in pieces of `read` seconds.
        delays: [(from this second of the talk, the delay from then on)]. lost: (from this second, the microphone misses so
        many). late: (from this second, no voice comes for so many, whether the sound card had that much left to play).
        slow: the voice comes slower by this part. Gives (what it heard, what it would send)."""
        self.stand_in = StandIn()
        self.echo = Echo(rtc or self.stand_in.rtc, rate, VOICE)
        seconds = 0.5 + len(voice) / VOICE + 0.5
        count = int(seconds * VOICE)
        played = np.zeros(count)
        begin = VOICE // 2
        played[begin:begin + len(voice)] = voice[:count - begin]
        comes = 0.5 + np.arange(len(voice) // 240) * 0.01 * (1 + slow)
        if late:
            at, long, left = late
            comes[(comes > at - 0.001) & (comes < at + long)] = at + long
            if not left:  # it ran empty: silence, and the rest later
                cut = int(at * VOICE)
                played = np.concatenate([played[:cut], np.zeros(int(long * VOICE)), played[cut:]])[:count]
        heard = np.zeros(count)
        steps = delays or [(0.0, delay)]
        for i, (start, late) in enumerate(steps):
            end = steps[i + 1][0] if i + 1 < len(steps) else seconds
            a, b, late = int(start * VOICE), int(end * VOICE), int(late * VOICE)
            source = np.arange(a, b) - late
            heard[a:b] = np.where(source >= 0, played[np.clip(source, 0, count - 1)], 0) * gain
        heard += np.random.default_rng(5).standard_normal(count) * 5
        if person is not None:
            at, words = person
            heard[int(at * VOICE):int(at * VOICE) + len(words)] += words[:count - int(at * VOICE)]
        if rate != VOICE:  # the tones a microphone at that rate hears
            tones = np.fft.rfft(heard)
            new = int(seconds * rate)
            tones = np.concatenate([tones, np.zeros(max(0, new // 2 + 1 - len(tones)))])[:new // 2 + 1]
            heard = np.fft.irfft(tones, new) * new / count
        times = np.arange(len(heard)) / rate
        if lost:
            keep = (times < lost[0]) | (times >= lost[0] + lost[1])
            heard, times = heard[keep], times[keep]
        size, voice_at, out, self.found = int(read * rate), 0, [], []
        data = samples(heard)
        for i in range(0, len(heard) - size + 1, size):
            now = float(times[i + size - 1]) + 1 / rate + 1000.0
            while voice_at < len(comes) and comes[voice_at] <= now - 1000.0:
                self.echo.played(samples(voice[voice_at * 240:(voice_at + 1) * 240]), 1000.0 + comes[voice_at])
                voice_at += 1
            out.append(self.echo.clean(data[i * 2:(i + size) * 2], now))
            if not self.found or self.found[-1][1] != self.echo.delay:
                self.found.append((round(now - 1000.0, 2), self.echo.delay))
        self.sent = [len(piece) for piece in out]
        return data[:len(out) * size * 2], b"".join(out)

    def when_found(self):
        return next((at for at, delay in self.found if delay is not None), None)

    def ahead(self, rate=16000, seconds=None):
        """How long before its echo did the canceller get the voice (in the last so many seconds)?"""
        canceller = self.stand_in.made[0]
        self.assertEqual(len(canceller.voice), len(canceller.heard))
        last = -int(seconds * 100) if seconds else None
        voice, heard = (np.frombuffer(b"".join(pieces[last:]), dtype=np.int16).astype(float) for pieces in (canceller.voice, canceller.heard))
        count = len(heard) // rate * 8000  # both at 8000 samples a second, to compare them
        voice, heard = (np.fft.irfft(np.fft.rfft(x[:count // 8000 * r])[:count // 2 + 1], count) for x, r in ((voice, VOICE), (heard, rate)))
        match = np.fft.irfft(np.fft.rfft(heard) * np.fft.rfft(voice).conj())
        return float(match[:4000].argmax()) / 8000

    def test_a_microphone_without_an_echo_goes_as_it_is(self):
        for rate in (16000, 48000):
            heard, sent = self.talk(speech(6), gain=0, rate=rate, person=(1.0, speech(4, seed=9)))
            self.assertEqual(sent, heard, "every byte its own, a person speaking over the agent too")
            self.assertEqual(self.stand_in.made, [], "no canceller was even made")

    def test_an_echo_is_found_and_taken_out(self):
        heard, sent = self.talk(speech(6))
        self.assertEqual(len(sent), len(heard))
        found = self.when_found()
        self.assertLessEqual(found, 1.0, "within half a second of its first words")
        self.assertAlmostEqual(self.echo.delay, 0.15, delta=0.002)
        self.assertEqual([one.what for one in self.stand_in.made], [(True, False, False, False)], "one canceller, for the echo only")
        at = int(found * 16000) * 2
        self.assertEqual(sent[:at - 640], heard[:at - 640], "until then as it is")
        after = np.frombuffer(sent[at:], dtype=np.int16)
        self.assertEqual(set(after.tolist()), {0, 7}, "then silence while it learns, then the canceller's own sound")
        first = int(np.argmax(after == 7))
        self.assertTrue(np.all(after[first:first + 16000] == 7), "never back to the raw microphone while the agent speaks")

    def test_an_echo_that_comes_early_or_very_late(self):
        for delay in (-0.03, 0.01, 0.6, 0.95):  # a count of time that is a little late; a pipe to aplay; a slow wireless speaker
            self.talk(speech(4), delay=delay)
            self.assertAlmostEqual(self.echo.delay, delay, delta=0.002)
            self.assertLessEqual(self.when_found(), 0.5 + max(delay, 0) + 0.35)

    def test_an_echo_that_begins_later_is_found_too(self):
        looks, find = [], Echo._find
        with mock.patch.object(Echo, "_find", lambda echo, *what: looks.append(echo._at - 1000.0) or find(echo, *what)):
            self.talk(speech(10), delays=[(0.0, 99), (8.0, 0.15)])  # someone turns the volume up
        self.assertLess(sum(6 < at < 8 for at in looks), 10, "it looks less often after a while without one")
        self.assertAlmostEqual(self.echo.delay, 0.15, delta=0.002)
        self.assertLess(self.when_found(), 9.0)

    def test_a_knock_is_no_echo(self):
        for seed in range(8):
            snap = np.random.default_rng(seed).standard_normal(240) * 20000 * np.exp(-np.arange(240) / 20)
            voice = speech(3, seed=20 + seed)
            voice[:240] += snap  # a word that starts with a snap, and a knock 0.1 s later that sounds like it
            heard, sent = self.talk(voice, gain=0, person=(0.6, 15000 * np.exp(-np.arange(8.0))))
            self.assertEqual(sent, heard)

    def test_the_canceller_gets_the_voice_just_before_its_echo(self):
        for rate in (8000, 16000, 44100, 48000):
            self.talk(speech(4), rate=rate)
            self.assertAlmostEqual(self.ahead(rate), echo_module.AHEAD, delta=0.002, msg=f"at {rate} samples a second")

    def test_a_person_is_let_through_while_it_learns(self):
        _, sent = self.talk(speech(6), person=(1.3, speech(2, seed=9)))
        after = np.frombuffer(sent, dtype=np.int16)[int(1.3 * 16000):]
        self.assertLess(float(np.argmax(after == 7)) / 16000, 0.6, "heard soon after the first word")
        alone, sent = self.talk(speech(6))
        quiet = np.frombuffer(sent, dtype=np.int16)[int(1.3 * 16000):int(2.0 * 16000)]
        self.assertEqual(set(quiet.tolist()), {0}, "nobody speaking: silence there")

    def test_an_echo_that_moves_is_followed(self):
        self.talk(speech(12), delays=[(0.0, 0.10), (6.0, 0.24)])
        self.assertAlmostEqual(self.echo.delay, 0.24, delta=0.002)
        moves = [(at, delay) for at, delay in self.found if delay and abs(delay - 0.24) < 0.002]
        self.assertLess(moves[0][0], 7.5)
        self.assertEqual(len(self.stand_in.made), 1, "the same canceller")

    def test_an_echo_that_ends_gives_the_microphone_back(self):
        half = speech(4)
        self.talk(half)
        echo = self.echo
        self.assertIsNotNone(echo.delay)
        # The speaker is turned off: 4 seconds of its words without an echo are enough.
        now, voice, quiet = 1000.0 + 5.0, speech(8, seed=3), samples(np.random.default_rng(6).standard_normal(8 * 16000) * 5)
        for i in range(400):
            for j in (0, 1):
                k = (2 * i + j) * 240
                echo.played(samples(voice[k:k + 240]), now + (2 * i + j) * 0.01)
            sent = echo.clean(quiet[i * 640:(i + 1) * 640], now + (i + 1) * 0.02)
        self.assertIsNone(echo.delay)
        self.assertEqual(sent, quiet[399 * 640:400 * 640])

    def test_a_voice_that_comes_late_once(self):
        for long, left, delay in ((0.06, False, 0.15), (0.06, True, 0.09), (0.1, False, 0.15), (0.1, True, 0.05)):
            with self.subTest(long=long, left=left):
                heard, sent = self.talk(speech(8), late=(5.0, long, left))
                self.assertAlmostEqual(self.echo.delay, delay, delta=0.002)
                after = np.frombuffer(sent, dtype=np.int16)[5 * 16000:-16000]
                self.assertEqual(set(after.tolist()), {0, 7}, "never the raw microphone")
                quiet = np.flatnonzero(after == 0) / 16000
                self.assertLess(quiet[-1], 0.5, "silence until the echo is found again, and no longer")
                self.assertLess(len(quiet) / 16000, 0.35)
                self.assertEqual(len(self.stand_in.made), 1)
                self.assertTrue(heard.endswith(b"".join(self.stand_in.made[0].heard)), "all the microphone heard, in order")
                self.assertAlmostEqual(self.ahead(seconds=2), echo_module.AHEAD, delta=0.002)

    def test_a_break_in_the_voice_is_nothing_new(self):
        _, sent = self.talk(speech(8), late=(5.0, 0.5, False))  # no sound card had that much left
        self.assertEqual(set(np.frombuffer(sent, dtype=np.int16)[72000:-16000].tolist()), {7})
        _, sent = self.talk(speech(8), slow=0.0005)  # its clock runs a little slow: 4 ms at the end
        self.assertEqual(set(np.frombuffer(sent, dtype=np.int16)[72000:-16000].tolist()), {7})
        heard, sent = self.talk(speech(6), gain=0, late=(3.0, 0.06, True))
        self.assertEqual(sent, heard, "a microphone without an echo: every byte its own")
        echo, piece = Echo(StandIn().rtc, 16000, VOICE), samples(speech(0.01))
        echo.played(piece, 0.0)
        echo.played(piece, 1e7)  # four months: the silence between takes no room
        self.assertEqual(echo._playing(1e7).tobytes(), piece)
        self.assertEqual(level(echo._playing(1e7 - 1).tobytes()), 0)

    def test_an_echo_that_ends_as_the_voice_comes_late(self):
        _, sent = self.talk(speech(8), late=(5.0, 0.06, False), delays=[(0.0, 0.15), (5.0, 99)])
        after = np.frombuffer(sent, dtype=np.int16)[5 * 16000:-16000]
        self.assertEqual(set(after.tolist()), {0, 7})
        self.assertLess(np.flatnonzero(after == 0)[-1] / 16000, 1.0, "a search that finds nothing ends")

    def test_lost_sound(self):
        heard, sent = self.talk(speech(10), lost=(4.0, 0.1))
        self.assertAlmostEqual(self.echo.delay, 0.15, delta=0.002, msg="its count of time is right again")
        self.assertEqual(len(sent), len(heard))
        after = np.frombuffer(sent, dtype=np.int16)[4 * 16000:-16000].reshape(-1, 160)
        cancelled, silent = ((after == value).all(axis=1) for value in (7, 0))
        self.assertFalse(cancelled[20:100].any(), "noticed at once: it learns again")
        self.assertTrue(cancelled[-100:].all())
        untouched = after[~cancelled & ~silent]
        self.assertGreater(len(untouched), 10, "in a pause of the voice a person can speak")
        self.assertLess(np.abs(untouched).max(), 40, "but only once the echo is over")

    def test_reads_of_any_size_lose_nothing(self):
        heard, sent = self.talk(speech(3), gain=0, read=333 / 16000)
        self.assertEqual(sent, heard[:len(sent)])
        self.assertLess(len(heard) - len(sent), 320, "less than 10 ms waits for the next read")
        self.assertTrue(all(size % 320 == 0 for size in self.sent))

    def test_what_it_cannot_do_it_says_at_once(self):
        with self.assertRaisesRegex(ValueError, "22050"):
            Echo(StandIn().rtc, 22050, VOICE)
        with self.assertRaisesRegex(ValueError, "upgrade livekit"):
            Echo(types.SimpleNamespace(), 16000, VOICE)

    @unittest.skipIf(real_rtc is None, "the LiveKit SDK (pip install livekit)")
    def test_the_real_canceller_takes_the_echo_out_and_keeps_a_person(self):
        for rate in (16000, 48000):
            heard, sent = self.talk(speech(9), rtc=real_rtc, rate=rate)
            for second in (3, 5, 7):
                a, b = second * rate * 2, (second + 1) * rate * 2
                self.assertLess(level(sent[a:b]), level(heard[a:b]) / 20, f"second {second} at {rate}")
            person = speech(2, seed=9)
            _, sent = self.talk(speech(9), rtc=real_rtc, rate=rate, person=(6.0, person))
            self.assertGreater(level(sent[int(6.0 * rate) * 2:int(8.0 * rate) * 2]), level(person) / 4, f"the person at {rate}")


if __name__ == "__main__":
    unittest.main()
