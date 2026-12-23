"""The echo in a live talk (chrysty/live.py): a microphone that hears the device's own speaker would send the agent's voice
back to it, and the agent would take it for a person and stop in the middle of its sentence.

The LiveKit SDK, which live talk needs anyway, brings an echo canceller (WebRTC's, as in a call from a browser). This
finds out whether there is an echo and how late it is, and gives the canceller what it needs:
    - several times a second while the agent speaks, a look for its voice in what the microphone just heard. No voice in it
      (a microphone that takes the echo out itself, a headset): the microphone goes as it is, untouched. The canceller
      alone would take away the words of a person who speaks over the agent there
    - once it is found: with every 10 ms the microphone hears, the 10 ms of the voice it hears in them. The microphone is
      the clock, because on a busy computer the voice comes in bursts, and a microphone can lose a piece of sound
    - silence where the echo would slip through: in the first two seconds of the voice, while the canceller learns, unless
      the microphone hears more than the echo (a person); and for a moment after the voice came late (a hiccup), until a
      look tells how late its echo is now
"""

import collections
import threading
import time

# The voice is in what the microphone heard when one delay stands out this many times over all the others. Measured: 40 to
# 100 with an echo, at most 19 without one (other people, a motor, hum). A single click or knock can reach 30: what was
# heard has to fill at least so many hundredths of a second.
FOUND, FILLS = 20, 4
# A look every so many hundredths of a second. Once the delay is known, it compares so many hundredths (besides the delay)
# instead of the whole second, to see a change sooner. After so many looks without the voice there is no echo (any more),
# and a look every so many hundredths is enough.
LOOK, SHORT, GONE, SELDOM = 10, 30, 40, 30
# The echo comes at most this late (seconds), and the canceller gets the voice this long before it.
LATEST, AHEAD = 1.0, 0.02
# The delay changes by less than this (seconds): two clocks that run a little apart, followed in steps this small. By
# more: the echo has moved, once two looks in a row say so.
MOVED, STEP = 0.001, 1 / 24000
# The canceller lets bursts of the echo through until it has learnt from so much of the voice (hundredths of a second).
# Until then its sound goes out only when the microphone hears more than the echo, and for so long after.
LEARNING, OPEN = 200, 50
# More than the echo: the part of the sound that the voice doesn't explain is this large, so many times the least seen,
# and not the quiet end of the echo in a pause: this much of the loudest echo.
MORE, TIMES, QUIET = 0.16, 4, 0.01
# The agent silent for so long (hundredths of a second): there is nothing to take out. A room goes on sounding for a while
# after the echo itself (seconds).
SILENT, ROOM = 130, 0.1
# A piece of the voice so much later (seconds) than those before it: the sound card had nothing left to play, or it did.
# The microphone tells: a look every so many hundredths of a second, at most so many times.
HICCUP, LOOK_NOW, TRIES = 0.001, 5, 7
# The microphone this late (seconds) on its own count: it lost sound, once so many reads in a row are late by the same, or
# so many are all late (a sound card that brings big blocks).
LOST, SAME, READS = 0.05, 6, 25


class Echo:
    """Takes the agent's voice out of what the microphone hears. The speaker's thread says what it plays (played), the
    microphone's thread asks for what to send (clean)."""

    def __init__(self, rtc, rate, voice_rate):
        import numpy  # the LiveKit SDK needs it too

        if not hasattr(rtc, "AudioProcessingModule"):
            raise ValueError("this LiveKit SDK is too old for it (pip install --upgrade livekit)")
        if rate % 100 or voice_rate % 100:  # the canceller takes 10 ms at a time, never more or less
            raise ValueError(f"a microphone at {rate} samples a second (16000 or 48000 would do)")
        self._np = numpy
        self._rtc = rtc
        self._rate = rate
        self._voice_rate = voice_rate
        self._lock = threading.Lock()
        self._tape = numpy.zeros(4 * voice_rate, numpy.int16)  # what the speaker plays: sample n at n % its length
        self._planned = 0  # the number after the last one
        self._zero = None  # the time of number 0
        self._usual = 0.0  # how late its pieces come (seconds)
        self._hiccups = collections.deque()  # those that came later: (the time it plays them from, how much later)
        self._held = None  # after a hiccup, until the echo is found again: what was heard, (time, sound)
        self._rest = b""  # heard, less than 10 ms
        self._at = None  # the time the microphone's next sample was heard
        self._late = collections.deque(maxlen=READS)
        self._second = collections.deque(maxlen=100)  # the last second of what was heard: (time, 10 ms of sound)
        self._silent = SILENT
        self._until_look = LOOK
        self._missed = 0
        self._canceller = None  # only while there is an echo
        self._learnt = 0
        self._last = collections.deque(maxlen=4)  # the last 40 ms: (heard, the voice in it)
        self._tones_of = collections.deque(maxlen=30)  # one for every 10 ms: the tones of both together, voice, heard
        self._least, self._loudest = 1.0, 0.0
        self._open = 0
        self._seen = None  # the last look's delay
        self.delay = None  # how late the echo comes (seconds); None: there is none

    def played(self, samples, now=None):
        """The speaker is about to play these: right after the ones before, or now when those are over."""
        now = time.perf_counter() if now is None else now  # monotonic() goes in steps of 16 ms on an older Windows Python
        np = self._np
        samples = np.frombuffer(samples, dtype=np.int16)
        with self._lock:
            if self._zero is None:
                self._zero = now
            late = now - self._zero - self._planned / self._voice_rate
            gap = late - self._usual
            if gap > HICCUP:
                hole = round(gap * self._voice_rate)
                self._write(np.zeros(min(hole, len(self._tape)), np.int16))
                self._planned += max(0, hole - len(self._tape))
                if self.delay is not None:
                    self._hiccups.append((self._zero + self._planned / self._voice_rate, gap))
            else:
                self._usual = max(self._usual, late)
            self._write(samples)

    def _write(self, samples):
        self._np.put(self._tape, self._np.arange(self._planned, self._planned + len(samples)), samples, mode="wrap")
        self._planned += len(samples)

    def clean(self, data, now=None):
        """What to send for what the microphone just heard: whole hundredths of a second (the rest waits for the next)."""
        self._follow(len(data) // 2, time.perf_counter() if now is None else now)
        data = self._rest + data
        size = self._rate // 100 * 2
        whole = len(data) // size * size
        self._rest = data[whole:]
        out = []
        for i in range(0, whole, size):
            out.append(self._piece(data[i:i + size]))
            self._at += 0.01
        return b"".join(out)

    def _follow(self, samples, now):
        """Keeps the microphone's count of time with the real one."""
        behind = (len(self._rest) // 2 + samples) / self._rate
        if self._at is None:
            self._at = now - behind
        late = now - (self._at + behind)
        self._late.append(late)
        if late >= 0:  # a computer that was busy catches up, read by read; one that lost sound stays late
            last = list(self._late)
            if len(last) >= SAME and max(last[-SAME:]) - min(last[-SAME:]) < 0.01:
                last = last[-SAME:]
            elif len(last) < READS:
                return
            late = min(last)
            if late < LOST:
                return
            self._late.clear()
        self._at += late
        if abs(late) > 0.01:  # what it heard before was counted from another time
            self._second.clear()
            self._learn()
            if self.delay is not None:
                self._hold()

    def _playing(self, at, pieces=1):
        """What the speaker played from this time on, in pieces of 10 ms."""
        np = self._np
        size = self._voice_rate // 100
        with self._lock:
            if self._zero is None:
                return np.zeros((pieces, size), np.int16)
            first = round((at - self._zero) * self._voice_rate)
            start = first % len(self._tape)
            end = start + pieces * size
            samples = np.concatenate([self._tape[start:end], self._tape[:max(0, end - len(self._tape))]])
            samples[max(0, self._planned - first):] = 0  # not played yet
        return samples.reshape(pieces, size)

    def _spoke(self, voice):
        """In which of these pieces does the agent speak?"""
        return voice.max(axis=1).astype(int) - voice.min(axis=1) > 400

    def _piece(self, heard):
        """What to send for these 10 ms."""
        self._silent = 0 if self._spoke(self._playing(self._at))[0] else self._silent + 1
        if self._silent > SILENT:
            self._second.clear()
            if self._held:
                self._held.clear()
            return heard
        sent = heard
        if self.delay is not None:
            if self._unsure():
                self._held.append((self._at, heard))
                sent = bytes(len(heard)) if self._silent < 100 * (self.delay + ROOM) else heard
            else:
                sent = self._cancel(self._at, heard)
                if self._learnt < LEARNING:
                    self._open = OPEN if self._more() else max(0, self._open - 1)
                    sent = sent if self._open else bytes(len(heard))
        self._second.append((self._at, heard))
        self._until_look -= 1
        if self._until_look <= 0:
            self._look()
            self._until_look = LOOK_NOW if self._held is not None else LOOK if self._missed < GONE else SELDOM
        return sent

    def _unsure(self):
        """Has a hiccup in the voice reached the microphone, and the echo not been found since?"""
        while self._hiccups:
            since, gap = self._hiccups[0]
            if self._at < since + self.delay - gap - AHEAD:
                break
            self._hiccups.popleft()
            if gap < self.delay + LOST:  # the sound card may have had that much left: the echo comes that much earlier now
                self._hold()
                self._second.clear()  # a look at what came since only
        return self._held is not None

    def _hold(self):
        self._held = self._held or collections.deque(maxlen=100)
        self._until_look, self._missed = LOOK_NOW, 0

    def _cancel(self, at, heard):
        voice = self._playing(at - self.delay + AHEAD)
        self._canceller.process_reverse_stream(self._rtc.AudioFrame(voice.tobytes(), self._voice_rate, 1, voice.size))
        frame = self._rtc.AudioFrame(heard, self._rate, 1, len(heard) // 2)
        self._canceller.process_stream(frame)
        if self._learnt < LEARNING:
            self._learnt += int(self._spoke(voice)[0])
            self._last.append((self._np.frombuffer(heard, dtype=self._np.int16), self._playing(at - self.delay)[0]))
            if len(self._last) == self._last.maxlen:
                heard, voice = (self._short_tones([pair[i] for pair in self._last]) for i in (0, 1))
                self._tones_of.append((heard * voice.conj(), abs(voice) ** 2, abs(heard) ** 2))
        return bytes(frame.data)

    def _more(self):
        """Does the microphone hear more than the echo? How much of its last 0.3 s the voice doesn't explain, tone by tone."""
        if len(self._tones_of) < self._tones_of.maxlen:
            return False
        both, voice, heard = (self._np.sum([tones[i] for tones in self._tones_of], 0) for i in (0, 1, 2))
        echo, everything = float((abs(both) ** 2 / (voice + 1e-9)).sum()), float(heard.sum()) + 1e-9
        more = 1 - echo / everything
        self._least, self._loudest = min(self._least, more), max(self._loudest, echo)
        return more > max(MORE, TIMES * self._least) and everything - echo > QUIET * self._loudest

    def _short_tones(self, pieces):
        """300 to 3400 Hz of these 40 ms."""
        np = self._np
        samples = np.concatenate(pieces)
        return np.fft.rfft(samples * np.hanning(len(samples)))[12:136] / len(samples)

    def _look(self):
        """Is the agent's voice in what the microphone heard, and how late?"""
        pieces = list(self._second)
        if self.delay is not None and self._held is None:
            pieces = pieces[-SHORT:]
        spoke = self._spoke(self._playing(pieces[0][0] - (self.delay or 0), len(pieces)))
        if spoke.sum() < 15:
            return
        delay = self._find(pieces, self.delay)
        if self._held is not None:
            self._missed += 1
            if delay is None and self._missed < TRIES:
                return
            if delay is not None and abs(delay - self.delay) >= MOVED:
                self.delay = delay
            held, self._held, self._missed = self._held, None, 0
            for at, heard in held:  # the canceller never sees the hiccup
                self._cancel(at, heard)
        elif self._canceller is None:
            if delay is None:
                self._missed += 1
                return
            self.delay = delay
            self._canceller = self._rtc.AudioProcessingModule(echo_cancellation=True)
            self._learn()
            for at, heard in pieces[int(spoke.argmax()):]:  # it learns from this already
                self._cancel(at, heard)
        elif delay is None:
            self._missed = self._missed + 1 if self._find(list(self._second), None) is None else 0
            if self._missed >= GONE:
                self._canceller = self.delay = None
                self._hiccups.clear()
        elif abs(delay - self.delay) < MOVED:
            self.delay += max(-STEP, min(STEP, delay - self.delay))
        elif abs(delay - self._seen) < MOVED:
            self.delay = delay
            self._learn()
        if delay is not None:
            self._missed, self._seen = 0, delay

    def _learn(self):
        self._learnt, self._open, self._least, self._loudest = 0, 0, 1.0, 0.0
        self._last.clear()
        self._tones_of.clear()

    def _find(self, pieces, back):
        """What was heard against what was played then and so many seconds before (None: all it can be late), every tone
        counting the same: the delay that stands out, or None. Two seconds of sound make steps of 0.5 Hz at any rate, so
        the two need no resampling."""
        np = self._np
        back = round(100 * LATEST if back is None else 100 * max(back, 0) + 0.5)
        voice = self._playing(pieces[0][0] - back / 100, back + len(pieces))
        heard = np.frombuffer(b"".join(heard for _, heard in pieces), np.int16).reshape(len(pieces), -1)
        loud = heard.var(axis=1)
        if loud.sum() ** 2 < FILLS * (loud ** 2).sum():
            return None
        both = self._tones(heard, self._rate) * self._tones(voice, self._voice_rate).conj()
        tones = np.zeros(8001, dtype=complex)
        tones[600:6800] = both / (np.abs(both) + 1e-9)
        early = int(LOST * 8000)  # the microphone's count of time can be that late
        match = np.roll(np.abs(np.fft.irfft(tones)), early + back * 80)  # one value for each delay, in steps of 1/8000 s
        best = int(match[:early + int(LATEST * 8000)].argmax())
        return (best - early) / 8000 if match[best] > FOUND * np.sqrt(np.mean(match ** 2)) else None

    def _tones(self, samples, rate):
        np = self._np
        step = 1 if rate % 8000 else rate // 8000  # 8000 samples a second are enough for these tones, and quicker
        samples = samples.reshape(-1, step) @ np.ones(step)
        fade = np.linspace(0, 1, rate // step // 50)  # a sound cut off in both at once would look like an echo without delay
        samples[:len(fade)] *= fade
        samples[-len(fade):] *= fade[::-1]
        return np.fft.rfft(samples, 2 * rate // step)[600:6800]
