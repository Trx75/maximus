"""Speech input and output.

The one rule in this package: nothing about the machine is assumed. What microphones exist,
what voices are installed and what language the recogniser speaks are asked at startup and
advertised only if they answer — so a machine with no recogniser shows no microphone control
rather than one that does nothing.

The pieces, in the order audio moves through them: ``capture`` (ffmpeg dshow → PCM frames),
``vad`` (frames → segment boundaries), ``asr`` and ``tts`` (the PowerShell hosts in ``hosts/``),
``whisper`` (the optional second recogniser, CPU-only and never downloaded silently), then the
three speech outputs — ``tts`` again for this machine's own System.Speech, ``tts_piper`` for a
local neural voice on the CPU, and ``tts_http`` for any server speaking that one HTTP shape — and
``pipeline``, which joins them and owns the states the UI is shown. ``availability`` is the one
that asks the machine which of those exist before any of them is advertised.
"""

from .availability import VoiceAvailability, probe
from .pipeline import VoicePipeline
from .tts_piper import self_test as piper_self_test
from .whisper import WhisperOptions
from .whisper import self_test as whisper_self_test

__all__ = [
    "VoiceAvailability",
    "VoicePipeline",
    "WhisperOptions",
    "piper_self_test",
    "probe",
    "whisper_self_test",
]
