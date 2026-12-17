"""The audible half of a card: the duck quack this build ships (ADR-153, sounded by ADR-175).

A confirmation is only a question if someone is there to hear it. The card itself is silent —
it waits in a window the person may not be looking at — so the ask gets a sound, and the sound
is a duck: short, harsh, and unlike anything else a desk produces.

**Why this recording.** ADR-153 synthesized the cue from numbers, because "the famous
``quack.wav`` belongs to Apple, and this repo ships no third-party media it cannot license."
That law stands, and this file still carries no Apple recording — never fetched, never lifted.
What changed is who supplied the sound: on 2026-11-11 the person handed over their own
``mac-quack.mp3`` and ordered it the default (ADR-175, the ask verbatim: *"change the sound
when application warns for a tool approval with the one located here
C:\\Maximus\\mac-quack.mp3 and add it to the code as the default sound for
it"*). The shipped asset ``maximus/assets/approval-quack.wav`` is that recording converted
once with ffmpeg to PCM (mono, 16-bit, 44,100 Hz — the format ``winsound`` is documented for);
its audible quack runs ~0.37 s inside a 1.15 s container, the tail silence carried over from
the source's own padding, harmless for a fire-and-forget cue. The mp3 original stays the
person's untracked file at the repository root; the PCM copy is what joins the tree and the
bundle. A person who owns another ``.wav`` they like can still point
``[permissions].approval_sound_file`` at it and hear their own instead.

**Why ``winsound`` and not the voice hosts.** ``voice/hosts/tts-play-host.ps1`` and its queue host
exist for the voice contract: wait for a sentence to end, kill the process to interrupt it. A
one-shot sub-second cue has no wait and no interrupt, and paying a PowerShell spawn per card to
borrow that machinery is the wrong weight. ``winsound.PlaySound`` with ``SND_ASYNC`` is winmm in
process: non-blocking, stdlib, Windows-only — which this product is anyway, and the guarded
import keeps that honest rather than aspirational.

**And why the cue is a path — a scar that outlived its workaround.** The first build of this
player handed winmm ``SND_MEMORY | SND_ASYNC`` and a cached buffer — a legal-looking combination
that winmm refuses outright. Measured live on 2026-11-06, on the first real card this feature
ever sounded: ``RuntimeError: Cannot play asynchronously from memory``. Asynchronous playback
needs a path. While the bytes were synthesized, that meant one temp WAV per process; now that
the cue is a shipped asset, the detour dies with the synthesis — the asset *is* a real path,
and the person's ``approval_sound_file`` travels the identical ``SND_FILENAME`` route. No
offline fake could have found the original fault; a stand-in that records any flag combination
is a stand-in that never refuses the illegal one. The live tier found it in its first run, and
the never-raise rule below is why that run showed the person a working card and a WARNING line
rather than a crash.

**One rule that outranks the rest: playing never fails a turn.** :meth:`ApprovalSound.play`
returns ``""`` on success and a one-line reason otherwise, and it does not raise. The sound
exists to rescue a call the person would otherwise miss; a sound system that can turn a missing
file into a failed turn would make the ask *less* reliable than the silence it replaced. Silence
is a bad outcome; it is not a failure. That is also why a broken bundle — an asset the packaging
forgot to stage — is a logged reason at every ask, never an exception at the gate.
"""

from __future__ import annotations

from pathlib import Path

# The vocabulary of modes ("off" / "quack") lives once, as the Literal on the config key in
# ``config.py``; this player receives it as plain ``str`` from ``apply_limits`` and says what it
# was handed. A second spelling here would be a second copy that can drift.

try:  # Windows-only, like the product. Absent elsewhere, and ``play`` says so once per ask.
    import winsound as _winsound
except ImportError:  # pragma: no cover - not this platform
    _winsound = None  # type: ignore[assignment]

#: The shipped cue. Resolved exactly the way ``voice/hostproc.py`` resolves ``voice/hosts``:
#: the module's own ``__file__``, which PyInstaller gives as a path under ``_MEIPASS`` in a
#: frozen build — and the spec's ``datas`` ladder stages ``maximus/assets`` at precisely that
#: destination, so one expression is correct in the venv and in the bundle with no frozen
#: branch. The identity of this file (shape, length, audibility) is pinned in
#: ``tests/test_approval_sounds.py``: swapping the sound is a person's decision, and the pins
#: make any other swap a loud one.
CUE_PATH = Path(__file__).resolve().parent.parent / "assets" / "approval-quack.wav"


class ApprovalSound:
    """Plays the cue for one asked card. One instance per process, configured live.

    :meth:`play` is safe to call from the gate: it never raises and never blocks
    (``SND_ASYNC``), and it returns the reason it stayed silent so the caller can log a
    sentence instead of swallowing one. ``mode == "off"`` is silence with no reason — the
    person asked for it, so it is a result, not a fault. A configured file that is not there,
    or a file winmm refuses to play, is a reason: the ask still happens, and the log says why
    it was mute.
    """

    def __init__(self, mode: str = "quack", path: str = "") -> None:
        self._mode = mode
        self._path = path

    def configure(self, *, mode: str, path: str) -> None:
        """Swap both halves at once, from a live settings patch."""
        self._mode = mode
        self._path = path

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def path(self) -> str:
        return self._path

    def describe(self) -> str:
        """What would be played, in the words a log line reads with."""
        if self._path:
            return f"file {self._path}"
        return self._mode

    def play(self) -> str:
        """Play the cue now, if it can be played. ``""`` or the reason it was not."""
        if self._mode == "off":
            return ""
        if _winsound is None:
            return "this platform has no winsound; the cue cannot play here"
        if self._path:
            if not Path(self._path).is_file():
                return f"no file at {self._path}"
            target = self._path
        else:
            if not CUE_PATH.is_file():
                return f"the shipped cue is missing at {CUE_PATH}"
            target = str(CUE_PATH)
        try:
            # Both cues are real paths — the person's own, or the asset this package ships —
            # because winmm will not take an asynchronous memory buffer at all (see this
            # module's header). SND_ASYNC is why ``play`` can sit on the gate's hot path:
            # winmm returns as soon as the request is handed over, and the cue sounds on its
            # own time.
            _winsound.PlaySound(target, _winsound.SND_FILENAME | _winsound.SND_ASYNC)
        except (RuntimeError, OSError) as exc:
            return f"{type(exc).__name__}: {exc}"
        return ""
