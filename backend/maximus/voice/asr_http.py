"""Speech recognition over HTTP: the OpenAI ``POST /audio/transcriptions`` shape.

The request and answer shapes below are the documented ones, pinned in
``tests/test_voice_http.py`` against ``respx`` mocks rather than measured: this build has
never made a live call to a transcription endpoint. What is *not* invented is the language:
an answer that does not name one is reported as ``language=None`` even when a language is
pinned, because a pinned language is a preference the person set and not something this
engine detected — and the pipeline's whole ``language``/``speech_language`` split depends on
that distinction being kept honest by every engine.

The distinction ``asr.py`` makes survives the transport swap: *heard nothing* is a result
(``no_match``) and *the endpoint is broken* is a failure that still arrives as a
``Recognition``, never as an exception — the pipeline treats a recogniser failure as a
transcriptable event and keeps the microphone open.
"""

from __future__ import annotations

import contextlib
import logging
import time
from typing import Any

import httpx

from ..llm.wire import error_detail
from .asr import Recognition
from .audio import SAMPLE_RATE, pcm_to_wav

log = logging.getLogger("maximus.voice.asr_http")


class HttpAsr:
    """One segment, wrapped in a WAV, handed to an endpoint that answers in JSON.

    Satisfies the pipeline's ``Recogniser`` protocol exactly: ``recognize`` takes PCM and a
    sample rate and returns a ``Recognition``, and nothing else about the transport shows.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "whisper-1",
        language: str = "",
        timeout_s: float = 20.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._language = language
        self._owns_client = client is None
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_s, connect=5.0, write=10.0),
        )

    @property
    def language(self) -> str:
        return self._language

    def set_language(self, language: str) -> None:
        """Pin the language for the next segment, or empty it to let the engine detect.

        An argument on the next request rather than a reload, which is why a live language
        pick costs nothing here — the same shape ``WhisperClient.set_language`` has, and the
        reason the pipeline can move the language without rebuilding either engine.
        """
        language = language.strip()
        if language == self._language:
            return
        self._language = language
        log.info(
            "http asr: recognising %s from the next segment on",
            language or "whatever the audio says (detection is back on)",
        )

    async def recognize(self, pcm: bytes, *, sample_rate: int = SAMPLE_RATE) -> Recognition:
        """Transcribe one segment. Never raises: every failure is a code on a Recognition."""
        if not self._base_url:
            # Named before the request rather than after a failed one: the fix is a
            # configuration field, and the log should say which.
            log.warning(
                "speech input refused before the request: [voice].asr_base_url is empty, "
                "so there is no address to ask"
            )
            return Recognition(ok=False, code="no_base_url")

        data: dict[str, str] = {"model": self._model, "response_format": "json"}
        if self._language:
            data["language"] = self._language

        started = time.perf_counter()
        try:
            response = await self._client.post(
                "/audio/transcriptions",
                data=data,
                files={
                    "file": (
                        "speech.wav",
                        pcm_to_wav(pcm, rate=sample_rate),
                        "audio/wav",
                    )
                },
            )
        except httpx.TimeoutException:
            log.warning("the transcription endpoint did not answer within the timeout")
            return Recognition(ok=False, code="asr_timeout", latency_ms=_ms(started))
        except httpx.HTTPError as exc:
            log.warning("the transcription endpoint is unreachable: %s", exc)
            return Recognition(ok=False, code="transport_failed", latency_ms=_ms(started))

        latency = _ms(started)
        if response.status_code != 200:
            log.warning(
                "the transcription endpoint refused (%d): %s",
                response.status_code,
                error_detail(response),
            )
            return Recognition(ok=False, code=f"http_{response.status_code}", latency_ms=latency)

        payload: Any = None
        with contextlib.suppress(ValueError):
            payload = response.json()
        if not isinstance(payload, dict):
            # ``response_format: json`` was asked for; anything else is the server not
            # speaking this shape, which is a failure to name, not text to guess at.
            log.warning(
                "the transcription endpoint answered with something that is not a JSON object"
            )
            return Recognition(ok=False, code="bad_response", latency_ms=latency)

        text = str(payload.get("text") or "")
        raw_language = payload.get("language")
        heard = None if raw_language is None else str(raw_language)
        if not text.strip():
            # Heard nothing — a result, not an error, and the detected language still rides
            # along when the engine named one, exactly as ``asr.py`` and ``whisper.py`` do it.
            return Recognition(ok=False, code="no_match", language=heard, latency_ms=latency)
        return Recognition(ok=True, text=text, language=heard, latency_ms=latency)

    async def close(self) -> None:
        """Release the connection pool when a live patch replaces the engine."""
        if self._owns_client:
            await self._client.aclose()


def _ms(started: float) -> int:
    """Latency as this process measured it — the engine reports nothing about its own."""
    return round((time.perf_counter() - started) * 1000)
