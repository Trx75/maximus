"""Energy-based speech detection: a threshold, and hysteresis around it.

No model and no download. The whole point is that this is deterministic and small enough to
reason about — a voice pipeline that misbehaves has to be diagnosable, and "the neural VAD
was not confident" is not diagnosable from a desktop app.

The default threshold is set by replaying real captures through this class, and the first
calibration was wrong. An earlier note here claimed a quiet-room RMS of 0.000151 and put the
old 0.01 threshold about 66x above it. That figure matches the *second* device ffmpeg lists
today — a virtual "Microphone (NVIDIA Broadcast)" feed whose near-silent median measured
0.000156 — while the pipeline's default is the first one, "Microphone (USB 2.0 Camera)". On
that default device, repeated 1.5 s captures with nobody speaking measured a frame median of
0.0062-0.0109, p90 of 0.0125-0.0196 and a max of 0.0224-0.0280 — the ranges are across runs,
because the room is not a constant: the room itself sat *at* the old threshold. Feeding that
audio through this class opened a segment at 450 ms that never closed, which is the failure
the number was supposed to prevent.

Replaying the same captures at higher thresholds: 0.02 abandoned the burst as ``noise``, and
0.03 or above produced no events at all. Synthesised speech through the same 30 ms frames
(p90 0.15-0.17, max 0.27) opened and closed a segment at 0.03, and still did at 0.08. The
shipped default is 0.03 — above the measured room on the default device, with roughly 5x
headroom below measured speech.

That is a calibration for one machine, and the limit is stated rather than hidden. On the
NVIDIA Broadcast feed, three seconds of room audio contains a 420 ms voiced burst that no
threshold up to 0.05 separates from speech, because it is sound rather than noise; a device
chosen in settings may need its own threshold, which is why ``voice.vad_threshold`` is a live
setting. A per-device calibration on first use is the honest fix and is not implemented yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .audio import BYTES_PER_MS, rms

VadKind = Literal["speech_start", "speech_end", "speech_aborted"]
VadReason = Literal["silence", "max_length", "too_short", "noise"]


@dataclass(frozen=True)
class VadEvent:
    """A transition, with where in the stream it happened and why.

    ``ms`` is the position of the frame that caused it, counted from the start of the feed,
    so a log line can be lined up against a recording without the caller keeping its own
    clock.
    """

    kind: VadKind
    ms: int
    level: float
    reason: VadReason | None = None


class Vad:
    """Turns frames into ``speech_start`` / ``speech_end`` transitions.

    Three timings do the work, and each exists for a specific failure:

    * ``open_ms`` — how long audio has to stay above the threshold before a segment opens.
      Without it, a door slam or a keyboard click becomes an utterance.
    * ``hangover_ms`` — how long it may stay below before the segment closes. Without it,
      the natural dip between words cuts a sentence in half.
    * ``min_speech_ms`` — how much of the segment has to be actual speech, counted across
      the whole utterance rather than only its opening. Without it a cough opens a segment
      and the recogniser is billed for it.
    * ``max_segment_ms`` — a hard ceiling, so one long monologue cannot grow the buffer
      without bound or starve the recogniser.

    A burst that opens nothing is reported as ``speech_aborted`` rather than ignored: the
    caller is holding those frames and needs to be told to drop them.
    """

    def __init__(
        self,
        *,
        threshold: float,
        open_ms: int = 180,
        # These two are the shipped defaults, mirrored from ``VoiceConfig`` on purpose: a caller
        # that builds a ``Vad`` directly should get the behaviour the app has, not an older one.
        # Both were raised on 2026-10-16 because a real sentence was being cut in half mid-pause —
        # the reasoning is in ``config.py`` next to the same numbers.
        hangover_ms: int = 1_500,
        min_speech_ms: int = 350,
        max_segment_ms: int = 15_000,
    ) -> None:
        if not 0.0 < threshold < 1.0:
            msg = f"the VAD threshold must be between 0 and 1, got {threshold}"
            raise ValueError(msg)
        if min_speech_ms > open_ms and min_speech_ms > hangover_ms:
            # Not a configuration error so much as a contradiction: a segment can never be
            # both shorter than what opens it and long enough to survive.
            msg = (
                f"min_speech_ms={min_speech_ms} exceeds both open_ms={open_ms} and "
                f"hangover_ms={hangover_ms}, so no segment could ever be accepted"
            )
            raise ValueError(msg)
        self._threshold = threshold
        self._open_ms = open_ms
        self._hangover_ms = hangover_ms
        self._min_speech_ms = min_speech_ms
        self._max_segment_ms = max_segment_ms
        self.reset()

    def reset(self) -> None:
        """Forget everything. Called when the gate closes, so a half-spoken sentence is not
        carried across the assistant's own output."""
        self._speaking = False
        self._pending = False
        self._voiced_ms = 0
        self._silence_ms = 0
        self._segment_ms = 0
        self._position_ms = 0

    @property
    def speaking(self) -> bool:
        return self._speaking

    @property
    def capturing(self) -> bool:
        """Whether the caller should still be holding frames.

        True from the first voiced frame — before the segment has officially opened — so the
        consonant that started the word is in the buffer when ``speech_start`` arrives, and
        false again the moment a burst is abandoned.
        """
        return self._speaking or self._pending

    def feed(self, frame: bytes) -> VadEvent | None:
        """One frame in, at most one transition out."""
        # The frame's own duration, not the configured one: a producer that hands over a
        # short final frame must not make the clock disagree with the audio.
        ms = max(1, len(frame) // BYTES_PER_MS)
        self._position_ms += ms
        level = rms(frame)
        voiced = level >= self._threshold

        if self._speaking:
            return self._while_speaking(ms, level, voiced)
        return self._while_waiting(ms, level, voiced)

    def _while_speaking(self, ms: int, level: float, voiced: bool) -> VadEvent | None:
        self._segment_ms += ms
        if voiced:
            # ``min_speech_ms`` is about the whole utterance, so the count keeps running
            # after the segment opens. It did not, and that was a total failure with the
            # shipped defaults: opening needs 180 ms and the minimum is 350 ms, so every
            # segment ever opened was measured at exactly 180 ms and aborted as ``too_short``
            # before the recogniser saw it. A voice that spoke for ten seconds would have
            # produced nothing at all, with only a debug line to show for it.
            self._voiced_ms += ms
        self._silence_ms = 0 if voiced else self._silence_ms + ms

        if self._silence_ms >= self._hangover_ms:
            voiced_ms = self._voiced_ms  # _close() zeroes it; the decision needs the old value
            self._close()
            if voiced_ms < self._min_speech_ms:
                # A cough or a breath: long enough to open a segment, too short to be a word
                # the recogniser could transcribe. Reported, not quietly dropped.
                return VadEvent("speech_aborted", self._position_ms, level, "too_short")
            return VadEvent("speech_end", self._position_ms, level, "silence")

        if self._segment_ms >= self._max_segment_ms:
            self._close()
            return VadEvent("speech_end", self._position_ms, level, "max_length")
        return None

    def _while_waiting(self, ms: int, level: float, voiced: bool) -> VadEvent | None:
        if voiced:
            self._pending = True
            self._voiced_ms += ms
            self._silence_ms = 0
            if self._voiced_ms >= self._open_ms:
                self._speaking = True
                self._segment_ms = self._voiced_ms
                return VadEvent("speech_start", self._position_ms, level)
            return None

        if not self._pending:
            return None

        # A burst that has not reached open_ms yet is still a candidate, but it is on a
        # clock: once it has been quiet for as long as a real pause would survive, it was a
        # click and the caller's buffer is dead weight.
        self._silence_ms += ms
        if self._silence_ms >= self._hangover_ms:
            self._close()
            return VadEvent("speech_aborted", self._position_ms, level, "noise")
        return None

    def _close(self) -> None:
        self._speaking = False
        self._pending = False
        self._voiced_ms = 0
        self._silence_ms = 0
        self._segment_ms = 0
