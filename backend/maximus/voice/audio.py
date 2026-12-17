"""Sample-format helpers shared by capture, the VAD and the recogniser client.

16 kHz mono s16le is not a preference — it is the format the installed desktop recogniser
consumes natively, and ffmpeg is asked to resample to it so nothing else in the path has to.

The byte arithmetic is checked against a measurement rather than a guess, and the measurement
is slightly awkward. A nominal 1.5 s at 32 bytes per millisecond is 48 000 bytes; repeated
captures of the installed microphone came back at 47 712-47 840 bytes (1 491-1 495 ms), and
one run in ten at 40 416 (1 263 ms, 84% of what was asked for). The other installed device,
the virtual "Microphone (NVIDIA Broadcast)" feed, lands a little lower again — 47 616-47 680
bytes (1 488-1 490 ms) over three runs — so the shortfall is device behaviour, not one
device's quirk. ffmpeg's ``-t`` stops at the
first frame boundary past the deadline and dshow delivers in bursts, so a device hands over a
little less than it was asked for, and occasionally a lot less. Four back-to-back captures and
a re-open after ten seconds idle all landed above 1 490 ms, so the short one is not a
cold-start pattern to design around — it is a reason not to treat a byte count as a clock.

The direction of the gap is what matters here: a byte count measures *audio* time and runs
behind the wall clock, so a VAD clock built from it can never cut a segment off early.
"""

from __future__ import annotations

import math
from array import array
from io import BytesIO
from wave import open as _wave_open

SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH = 2  # bytes per sample, signed 16-bit little-endian

#: Bytes of s16le mono audio per millisecond. 32, so every frame length is a whole number.
BYTES_PER_MS = SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS // 1000

FULL_SCALE = 32_768.0


def frame_bytes(frame_ms: int) -> int:
    """How many bytes one frame of ``frame_ms`` milliseconds holds."""
    if frame_ms <= 0:
        msg = f"a frame must be at least one millisecond, got {frame_ms}"
        raise ValueError(msg)
    return BYTES_PER_MS * frame_ms


def samples(frame: bytes) -> array[int]:
    """The s16le samples in a frame.

    ``array("h")`` is native byte order, which is little-endian on every platform Maximus
    runs on; a frame from ffmpeg is little-endian by contract, so no swap is needed. A
    trailing odd byte — which only happens if a producer died mid-sample — is dropped
    rather than turned into a garbage sample.
    """
    out = array("h")
    out.frombytes(frame[: len(frame) - (len(frame) % SAMPLE_WIDTH)])
    return out


def rms(frame: bytes) -> float:
    """Root-mean-square level of a frame, normalised to 0.0-1.0.

    Squaring in Python ints keeps this exact — 480 samples at full scale sum to about 5e11,
    which would overflow a 32-bit accumulator — and the division afterwards is what turns
    it back into a float level. ``math.sqrt`` rather than ``** 0.5``: the power operator is
    annotated to return ``Any`` because ``float ** complex`` is legal, and a level that
    silently stops being a float is exactly the kind of thing this module must not do.
    """
    values = samples(frame)
    if not values:
        return 0.0
    total = 0
    for value in values:
        total += value * value
    mean: float = total / len(values)
    return math.sqrt(mean) / FULL_SCALE


def peak(frame: bytes) -> float:
    """Loudest sample in a frame, normalised to 0.0-1.0. Diagnostics only."""
    values = samples(frame)
    if not values:
        return 0.0
    loudest = 0
    for value in values:
        magnitude = -value if value < 0 else value
        if magnitude > loudest:
            loudest = magnitude
    return loudest / FULL_SCALE


def pcm_to_wav(pcm: bytes, *, rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw s16le mono PCM in a RIFF header.

    The recogniser host takes a WAV, not raw samples, and it reads the sample rate out of
    the header instead of being told one — so the header is the only place the capture rate
    and the recogniser can disagree, and this is the only function that writes it.
    """
    buffer = BytesIO()
    with _wave_open(buffer, "wb") as out:
        out.setnchannels(CHANNELS)
        out.setsampwidth(SAMPLE_WIDTH)
        out.setframerate(rate)
        out.writeframes(pcm)
    return buffer.getvalue()
