"""Client for the recogniser host (``hosts/asr-host.ps1``).

A process per utterance, deliberately. The recogniser is a .NET API reached through
PowerShell, and a process is the only thing that can be killed when it stops answering — a
recogniser that hangs inside the backend would hold a voice segment, and the turn waiting
behind it, open forever.

The distinction this module keeps is the one the host makes: *heard nothing* is a result
(``Recognition(ok=False, code="no_match")``) and *the host is broken* is an error. Measured,
a 1.5 s capture of a quiet room produces ``no_match`` — a correct answer about silence — and
it must never be reported to the user as a failure, nor as a transcript of nothing.

The configured conversation language rides on every call, probe and recognition alike. A
Windows desktop recogniser speaks exactly one language, and "the first one SAPI registered" is
not the same answer as "the one that speaks mine" — on a machine with two installed, the old
shape of this call handed French audio to whichever recogniser Windows preferred and reported
garbage as a quality problem.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from .audio import SAMPLE_RATE, pcm_to_wav
from .hostproc import HostError, host_path, parse_json_line, run_host

HOST = "asr-host.ps1"


@dataclass(frozen=True)
class Recognition:
    """What the recogniser said about one segment.

    ``confidence`` is the host's own number, averaged across the phrases it walked — not a
    Maximus estimate. Measured values for synthesised speech on this machine ran 0.54 to 0.69,
    which is why nothing in the UI presents a transcript as certain.
    """

    ok: bool
    text: str = ""
    confidence: float | None = None
    language: str | None = None
    phrases: int | None = None
    truncated: bool = False
    latency_ms: int | None = None
    code: str | None = None


@dataclass(frozen=True)
class AsrProbe:
    """What is installed, as the host reports it. The language is a property of the machine.

    Measured here: exactly one desktop recogniser, ``MS-1036-80-DESK``, which is fr-FR. The
    host derives that from the token because ``RecognitionCulture.Name`` comes back empty on
    this runtime — so the language is decoded, never defaulted to English.

    ``matched`` is the answer to "did the language the configuration asked for actually get a
    recogniser". Measured 2026-10-19: a Windows install with one fr-FR recogniser answers
    ``matched: false`` for ``-Language en`` and still names the fr-FR one, because a recogniser
    that hears another language is worth more than no recogniser — and worth reporting, because
    it is the difference between a poor transcript and a transcript of the wrong language.
    """

    language: str
    recognizer: str
    installed: tuple[str, ...]
    #: Every installed recogniser's culture, as the host decoded it: ``{id: "fr-FR"}``. Empty
    #: when the host is older than this field.
    cultures: Mapping[str, str] = field(default_factory=dict)
    requested_language: str = ""
    matched: bool = True


class AsrClient:
    def __init__(
        self, *, shell: str, timeout_s: float = 20.0, language: str = ""
    ) -> None:  # fmt: skip
        self._shell = shell
        self._timeout_s = timeout_s
        #: The conversation language, passed through to the host so it can choose the installed
        #: recogniser that speaks it. Empty means "no preference", which is the machine's own
        #: default — the behaviour before this argument existed.
        self._requested = language.strip()
        self._language: str | None = None

    def _args(self, *extra: str) -> tuple[str, ...]:
        """Host arguments: the host's own wall-clock cap, then the language pin when there is one.

        ``-TimeoutSec`` travels because ``asr_timeout_s`` is configurable (2 to 120 seconds) and
        the host's built-in default is 15. A person who asks for a 2-second recogniser and gets
        the host's 15 would never see the host's own graceful ending — the phrases it managed
        before it stopped answering — because ``run_host`` kills the process at 2. Five seconds
        of the client's budget are kept for startup, the WAV pipe and the JSON coming back; the
        default 20 s therefore still yields the 15 s the host has always run with.
        """
        cap = max(1, int(self._timeout_s) - 5)
        args = (*extra, "-TimeoutSec", str(cap))
        if self._requested:
            return (*args, "-Language", self._requested)
        return args

    @property
    def language(self) -> str | None:
        """The language of the last successful probe, if any."""
        return self._language

    async def probe(self) -> AsrProbe:
        result = await run_host(
            self._shell, host_path(HOST), self._args("-ProbeOnly"), timeout_s=self._timeout_s
        )
        payload = parse_json_line(result.stdout)
        if not payload.get("ok"):
            code = str(payload.get("code", "probe_failed"))
            msg = f"the speech recogniser is unavailable: {code}"
            raise HostError(code, msg, detail=result.stderr_tail)

        installed = tuple(str(name) for name in payload.get("installed", ()))
        language = str(payload.get("language") or "unknown")
        self._language = language if language != "unknown" else None
        return AsrProbe(
            language=language,
            recognizer=str(payload.get("id") or (installed[0] if installed else "")),
            installed=installed,
            cultures={
                str(name): str(code)
                for name, code in (payload.get("cultures") or {}).items()
            },
            requested_language=str(payload.get("requested_language") or ""),
            # An older host prints no field, and "no field" is not "no match": the host was
            # simply not asked. Defaulting to False would report a fault nobody configured.
            matched=bool(payload.get("matched", True)),
        )

    async def recognize(self, pcm: bytes, *, sample_rate: int = SAMPLE_RATE) -> Recognition:
        """One segment of PCM in, one answer out.

        The WAV header carries the sample rate to the host, which is the only place the
        capture rate and the recogniser meet — so a mismatch shows up here as a wrong
        transcript rather than as a silent misconfiguration somewhere else.
        """
        result = await run_host(
            self._shell,
            host_path(HOST),
            # The same pin the probe was asked with, so the recogniser that certified itself and
            # the one transcribing are the same one by construction rather than by luck.
            self._args(),
            timeout_s=self._timeout_s,
            stdin=pcm_to_wav(pcm, rate=sample_rate),
        )
        try:
            payload = parse_json_line(result.stdout)
        except HostError:
            detail = result.stderr_tail or f"exit {result.returncode}"
            raise HostError(
                "bad_host_output", "the recogniser host returned no answer", detail=detail
            ) from None

        if not payload.get("ok"):  # fmt: skip
            return Recognition(
                ok=False,
                code=str(payload.get("code", "unknown")),
                language=_optional_str(payload.get("language")),
                latency_ms=_optional_int(payload.get("latency_ms")),
            )

        return Recognition(
            ok=True,
            text=str(payload.get("text", "")),
            confidence=_optional_float(payload.get("confidence")),
            language=_optional_str(payload.get("language")),
            phrases=_optional_int(payload.get("phrases")),
            truncated=bool(payload.get("truncated", False)),
            latency_ms=_optional_int(payload.get("latency_ms")),
        )


# The host's JSON is parsed as untyped data, so every field is narrowed here rather than
# trusted. A host that reported `"latency_ms": true` would otherwise hand a bool to a
# counter — Python accepts it, and the number that reaches the UI would be nonsense.

def _optional_str(value: object) -> str | None:
    return None if value is None else str(value)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None
