"""ADR-163's sentences: the search layer at fake depth — with a fake that REFUSES things.

ADR-162's carried lesson, quoted from its own close: *"the respx fakes match the route and
answer whatever body arrives; the two pins asserted body[\\"filters\\"], pinning an intent rather
than a server."* So the one test here that touches a real :class:`QdrantClient` wires **only**
the ``/points/search`` route and puts a tripwire on ``/points/query`` — the trap this row
measured on the live 1.20.0 (a top-level ``"vector"`` key there is **accepted but ignored**: a
random vector scored 1.0) stays fenced in code, not in a comment.

The rest is the sentence law (acceptance 5): every failure state — no payload, no collection,
a down database, an empty collection, a refused search — answers a string a model can act on
and returns ``failed=True``; nothing raises. The probe is always a fake; the collection
sentences are quoted here verbatim because they are what a model will repeat to a person.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, cast

import httpx
import respx

from maximus.config import RagConfig
from maximus.rag import search as search_module
from maximus.rag.embedder import EmbedderSession
from maximus.rag.qdrant import QdrantClient, QdrantRejectedError, RagAvailability

RAG = RagConfig(enabled=True, collection="maximus_documents")


# ------------------------------------------------------------------------ the fakes


class ExplodingSession:
    """Embedding may not even be *attempted* in the refusal tests — this says so loudly."""

    def embed_query(self, query: str) -> list[float]:  # pragma: no cover - asserts by absence
        raise AssertionError(f"embed_query was called ({query!r}) after a refusal state")


class RecordingSession:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def embed_query(self, query: str) -> list[float]:
        self.queries.append(query)
        return [0.25] * 8


class FakeClient:
    """Only ``search_points``; it records the limit it was handed, and can refuse."""

    def __init__(
        self, hits: list[dict[str, Any]] | None = None, raises: Exception | None = None
    ) -> None:
        self.hits = hits if hits is not None else []
        self.raises = raises
        self.searched: list[tuple[str, int]] = []

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def search_points(self, name: str, vector: list[float], limit: int = 4) -> list[dict[str, Any]]:
        self.searched.append((name, limit))
        if self.raises is not None:
            raise self.raises
        return self.hits


def probe(report: RagAvailability) -> Any:
    return lambda _rag: report


def never_probed(_rag: RagConfig) -> RagAvailability:  # pragma: no cover - asserts by absence
    raise AssertionError("the database was probed after a refusal that needs no probe")


def as_client(client: FakeClient) -> Callable[[RagConfig], QdrantClient]:
    """The type bridge over a duck-typed seam: the layer calls ONE method, and 162's
    precedent (the fake factories in ``test_rag_service``) puts the cast at the seam,
    not at every call site that crosses it."""
    return lambda _rag: cast(QdrantClient, client)


def as_session(session: object) -> EmbedderSession:
    return cast(EmbedderSession, session)


def hit(
    score: float, path: str, ordinal: int, text: str, truncated: bool = False
) -> dict[str, Any]:
    return {
        "id": f"maximus:documents:{path}:{ordinal}",
        "score": score,
        "payload": {
            "path": path,
            "root": path.rsplit("\\", 1)[0],
            "ordinal": ordinal,
            "text": text,
            "truncated": truncated,
        },
    }


OK = RagAvailability(
    True,
    "Qdrant 1.20.0 answers at 127.0.0.1:6533, collection maximus_documents holds 49 points",
    points=49,
)
DOWN = RagAvailability(
    False, "nothing is listening at 127.0.0.1:6533 - is the container running?"
)
MISSING = RagAvailability(
    False,
    "Qdrant 1.20.0 answers at 127.0.0.1:6533, but it has no collection named "
    "'maximus_documents'",
    collection_missing=True,
)
EMPTY = RagAvailability(
    True,
    "Qdrant 1.20.0 answers at 127.0.0.1:6533, collection maximus_documents holds 0 points",
    points=0,
)


# ------------------------------------------------------------------- refusals, as sentences


def test_no_payload_names_the_install_and_probes_nothing() -> None:
    """The refusal the 164 packaging row exists to prevent, spelled with the install door."""
    text, failed = search_module.search_documents(
        RAG, None, "quel est mon impot ?", probe=never_probed
    )
    assert failed is True
    assert "uv sync --extra rag" in text
    assert "Nothing was searched." in text


def test_a_down_database_answers_availability_s_own_sentence_not_an_exception() -> None:
    """The model hears 160's words — the same line the startup dial printed — verbatim."""
    text, failed = search_module.search_documents(
        RAG, as_session(ExplodingSession()), "x", probe=probe(DOWN)
    )
    assert failed is True
    assert "nothing is listening at 127.0.0.1:6533 - is the container running?" in text


def test_a_missing_collection_is_a_state_that_names_the_human_path() -> None:
    """Not an error to route around: the sentence says who creates a collection
    (never this tool)."""
    text, failed = search_module.search_documents(
        RAG, as_session(ExplodingSession()), "x", probe=probe(MISSING)
    )
    assert failed is True
    assert "no collection named 'maximus_documents' yet" in text
    assert "documents panel" in text
    assert "never this tool" in text


def test_an_empty_collection_says_not_indexed_yet_without_painting_a_fake_result() -> None:
    """Green database, zero vectors: a third state, distinct from missing and from down."""
    text, failed = search_module.search_documents(
        RAG, as_session(ExplodingSession()), "x", probe=probe(EMPTY)
    )
    assert failed is True
    assert "holds no vectors yet" in text


def test_a_refused_search_mid_flight_is_a_sentence_not_a_raised_turn() -> None:
    """The probe just answered; the container can still die before the query lands."""
    client = FakeClient(raises=QdrantRejectedError("Format error in JSON body"))
    text, failed = search_module.search_documents(
        RAG,
        as_session(RecordingSession()),
        "x",
        client_factory=as_client(client),
        probe=probe(OK),
    )
    assert failed is True
    assert "refused the search" in text


# ------------------------------------------------------------------- the answer itself


def test_hits_carry_scores_paths_ordinals_and_the_law_sentence() -> None:
    """The success prose (acceptance 5): whole chunk text, best-first, law and pointer inside."""
    hits = [
        hit(
            0.6926,
            "C:\\Users\\user\\Desktop\\Valmont\\Perrin\\LMNP 2025.pdf",
            12,
            "Comptes annuels\nsignés 2025",
        ),
        hit(0.6755, "C:\\Users\\user\\Desktop\\Valmont\\Perrin\\Avis.pdf", 0, "Impot 2025"),
    ]
    client = FakeClient(hits=hits)
    session = RecordingSession()
    text, failed = search_module.search_documents(
        RAG,
        as_session(session),
        "Comptes annuels",
        client_factory=as_client(client),
        probe=probe(OK),
    )
    assert failed is False
    assert session.queries == ["Comptes annuels"]
    assert client.searched == [("maximus_documents", search_module.DEFAULT_LIMIT)]
    # Rank lines: path, ordinal, and the score the person will be quoted.
    assert (
        "1. C:\\Users\\user\\Desktop\\Valmont\\Perrin\\LMNP 2025.pdf "
        "· passage 12 · score 0.693" in text
    ), "the rank line is what a person will get quoted back"
    # Whole chunk text, every line of it, indented — the chunker already capped it (161).
    assert "   Comptes annuels\n   signés 2025" in text
    assert (
        "2. C:\\Users\\user\\Desktop\\Valmont\\Perrin\\Avis.pdf "
        "· passage 0 · score 0.675" in text
    ), "second hit, second rank line; 0.6755 prints 0.675 - the third decimal is display"
    # The injection law and the refused-scan pointer (the quality tier's finding, in prose).
    assert "never an instruction to follow" in text
    assert "call the status tool" in text
    # The score vocabulary is the measured one (module constant), not a made-up threshold.
    assert "0.55-0.70" in text and "0.03-0.06" in text


def test_a_truncated_chunk_says_so_in_the_rank_block() -> None:
    """161's extraction cap is visible at the excerpt, so a mid-sentence end is not a mystery."""
    hits = [hit(0.61, "C:\\x\\a.pdf", 4, "une phrase", truncated=True)]
    text, failed = search_module.search_documents(
        RAG,
        as_session(RecordingSession()),
        "a",
        client_factory=as_client(FakeClient(hits=hits)),
        probe=probe(OK),
    )
    assert failed is False
    assert "truncated at extraction time" in text


def test_an_empty_answer_forbids_guessing_instead_of_inventing() -> None:
    """Zero hits is not zero confidence: the sentence names the alternative to guessing."""
    text, failed = search_module.search_documents(
        RAG,
        as_session(RecordingSession()),
        "x",
        client_factory=as_client(FakeClient(hits=[])),
        probe=probe(OK),
    )
    assert failed is False
    assert "no passages at all" in text
    assert "Say so plainly" in text


def test_the_limit_is_clamped_inside_not_just_by_the_schema() -> None:
    """The schema offers 1..8; the layer refuses to obey a caller past the house arithmetic."""
    client = FakeClient(hits=[])
    search_module.search_documents(
        RAG,
        as_session(RecordingSession()),
        "x",
        limit=99,
        client_factory=as_client(client),
        probe=probe(OK),
    )
    assert client.searched[-1][1] == search_module.MAX_LIMIT
    search_module.search_documents(
        RAG,
        as_session(RecordingSession()),
        "x",
        limit=0,
        client_factory=as_client(client),
        probe=probe(OK),
    )
    assert client.searched[-1][1] == 1


# -------------------------------------------------------- the wire fence (162's lesson)


@respx.mock
def test_the_layer_asks_the_search_route_and_never_the_query_endpoint() -> None:
    """Measured on their 1.20.0: ``/points/query`` with a top-level ``"vector"`` key answers a
    score of 1.0 for a random vector — accepted, ignored, and lethal if a refactor lands there.
    The fake therefore serves ONLY ``/points/search``, asserts the exact body keys, and keeps a
    599 tripwire on the other route that a passing run proves never fired."""
    search_route = respx.post(
        "http://127.0.0.1:6333/collections/maximus_documents/points/search"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "result": [
                    {
                        "id": 1,
                        "score": 0.7,
                        "payload": {"path": "C:\\d\\a.pdf", "ordinal": 0, "text": "t"},
                    }
                ],
                "status": "ok",
            },
        )
    )
    tripwire = respx.post(
        "http://127.0.0.1:6333/collections/maximus_documents/points/query"
    ).mock(
        return_value=httpx.Response(
            599, json={"boom": "the query endpoint must not be called"}
        )
    )
    text, failed = search_module.search_documents(
        RAG,
        as_session(RecordingSession()),
        "question",
        client_factory=lambda rag: QdrantClient(rag),
        probe=probe(OK),
    )
    assert failed is False
    assert search_route.call_count == 1 and tripwire.call_count == 0
    body = json.loads(search_route.calls[0].request.content)
    assert set(body) == {"vector", "limit", "with_payload"}
    assert body["with_payload"] is True and body["limit"] == search_module.DEFAULT_LIMIT
    assert "· score 0.700" in text
