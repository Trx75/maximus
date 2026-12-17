"""The Qdrant REST tier and the shape gate of ``[rag]`` (ADR-160).

No network and no Qdrant. Every request below is answered by a ``respx`` mock — the same seam
``tests/test_voice_http.py`` and the LLM tests use to pin their HTTP clients — so what is proven
here is the exact shape of each request and which branch each answer takes. What no fake here
proves is that a **real** Qdrant answers these shapes the same way; that proof is the live tier
against the person's container, and it belongs to ADR-161's asked-for run, not to this file.

The distinction the whole file walks around is the one the module was shaped for: a malformed
address (``check_rag``'s gate, network-free, refused by name at the patch) and an unreachable or
mis-typed-but-well-formed one (``availability``'s distinct reason lines) are different failures a
person fixes differently — and one of the reasons is the port map of a Docker container with
**two** ports on it.

ADR-161 added the write tier — upsert, delete-by-filter, drop, search — pinned at the same
respx depth: exact bodies, and each failure keeping its own sentence. The ``availability`` tests
also pin the embedder's installed-ness per test (the autouse fixture below), because this file
must tell the same story on a machine that has the ``rag`` extra as on one that does not — the
extra is optional by design, and a test file whose verdict depends on which extras the gate
machine happens to carry is a test file that changes meaning between machines.
"""

from __future__ import annotations

import json
from typing import get_args

import httpx
import pytest
import respx

from maximus.config import Embedder, RagConfig
from maximus.rag import embedder as embedder_module
from maximus.rag import qdrant as qdrant_module
from maximus.rag.qdrant import (
    API_KEY_HEADER,
    EMBEDDER_DIMENSIONS,
    GRPC_PORT,
    NotQdrantError,
    QdrantClient,
    QdrantRejectedError,
    RagConfigError,
    availability,
    check_rag,
)

BASE = "http://127.0.0.1:6333"

#: A Qdrant identity body in the shape the REST API documents at ``GET /``.
QDRANT_ID = {"title": "qdrant Vector Database", "version": "1.12.4", "time": 0.001}


# ------------------------------------------------------------------ check_rag: the shape gate


def test_the_default_address_is_qdrants_canonical_loopback_port() -> None:
    """6333 is the default, not this machine's Docker map — and it stayed that way at the flip.

    The person's own 6533 is a written value; a shipped default encoding one machine's
    port-reservation workaround is a surprise for everyone else. ADR-198 moved ``enabled`` to
    True — the dev machine's section, asked for as the shipped one — but named the port as an
    explicit exclusion, so this pin is the proof that the exclusion held: on, and still 6333.
    """
    assert check_rag(RagConfig()) == "http://127.0.0.1:6333"
    assert RagConfig().enabled is True
    assert RagConfig().qdrant_port == 6333


@pytest.mark.parametrize(
    ("host", "names"),
    [
        ("", "empty"),
        ("http://127.0.0.1:6533", "URL"),
        ("127.0.0.1:6533", "rag.qdrant_port"),
        ("127.0.0.1/healthz", "path"),
    ],
)
def test_the_shape_the_settings_box_collects_is_refused_with_a_sentence(
    host: str, names: str
) -> None:
    """Every refusal says what to fix, and names the field that holds the fix.

    These are the four ways a free-text address box gets filled by hand. Each would otherwise
    be stored, echoed back as saved, and then fail every lookup at a hostname with punctuation
    in it — the fake success this tree's patch gates exist to prevent.
    """
    with pytest.raises(RagConfigError) as refused:
        check_rag(RagConfig(qdrant_host=host))
    assert names in str(refused.value)


def test_an_ipv6_literal_survives_and_the_bracketed_spelling_is_not_double_wrapped() -> None:
    """A colon is only a port trap when it is not an address."""
    assert check_rag(RagConfig(qdrant_host="::1")) == "http://[::1]:6333"
    assert check_rag(RagConfig(qdrant_host="[::1]")) == "http://[::1]:6333"


def test_the_embedder_table_and_the_schema_literal_name_the_same_models() -> None:
    """The Literal and the dimensions dict are one list spelled twice — pinned equal.

    A model accepted by the schema but missing from the table would raise ``KeyError`` at the
    create call; a width in the table no literal member uses would be dead arithmetic. Neither
    is allowed to drift in from the other.
    """
    assert set(EMBEDDER_DIMENSIONS) == set(get_args(Embedder))
    assert EMBEDDER_DIMENSIONS["nomic-embed-text-v1.5"] == 768


# ------------------------------------------------------------------ the client: request shapes


@respx.mock
def test_get_root_answers_a_qdrant_identity_and_the_version_travels() -> None:
    route = respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    with QdrantClient(RagConfig()) as client:
        assert client.identity() == "1.12.4"
    assert route.called


@respx.mock
def test_an_html_page_on_that_port_is_reported_as_an_answer_not_a_crash() -> None:
    """Somebody else's server is behind that socket; the snippet is the clue, not noise."""
    respx.get(f"{BASE}/").mock(
        return_value=httpx.Response(
            200, text="<html><body>nginx</body></html>", headers={"content-type": "text/html"}
        )
    )
    with QdrantClient(RagConfig()) as client, pytest.raises(NotQdrantError) as caught:
        client.identity()
    assert "not JSON" in str(caught.value)


@respx.mock
def test_a_json_answer_without_a_qdrant_identity_names_the_two_port_error_it_probably_is() -> None:
    """The gRPC-port-typed-as-REST-port trap, refused in words — the person has two ports on
    their container and one port field, so this sentence is the fix and not a stack trace."""
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json={"status": "ready"}))
    with QdrantClient(RagConfig()) as client, pytest.raises(NotQdrantError) as caught:
        client.identity()
    message = str(caught.value)
    assert "6333" in message and str(GRPC_PORT) in message and "gRPC" in message


@respx.mock
def test_a_present_collection_answers_with_its_own_description() -> None:
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(
            200, json={"result": {"status": "green", "points_count": 42}, "status": "ok"}
        )
    )
    with QdrantClient(RagConfig()) as client:
        info = client.collection_info("maximus_documents")
    assert info is not None and info["points_count"] == 42


@respx.mock
def test_a_missing_collection_is_an_answer_not_a_failure() -> None:
    """404 is a state the startup line and the future panel must show distinct from "down"."""
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(404, json={"status": {"error": "Not found: Collection"}})
    )
    with QdrantClient(RagConfig()) as client:
        assert client.collection_info("maximus_documents") is None


@respx.mock
def test_the_create_payload_width_comes_from_the_embedder_table_not_the_caller() -> None:
    """768/Cosine travels because the table says so; a call site cannot pick a width."""
    route = respx.put(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(200, json={"result": True, "status": "ok"})
    )
    with QdrantClient(RagConfig()) as client:
        client.create_collection("maximus_documents", "nomic-embed-text-v1.5")
    assert json.loads(route.calls[0].request.content) == {
        "vectors": {"size": 768, "distance": "Cosine"}
    }


@respx.mock
def test_an_existing_collection_is_never_recreated_over_the_top_of_its_vectors() -> None:
    route = respx.put(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(409, json={"status": {"error": "already exists"}})
    )
    with QdrantClient(RagConfig()) as client, pytest.raises(QdrantRejectedError) as caught:
        client.create_collection("maximus_documents", "nomic-embed-text-v1.5")
    assert "never recreates" in str(caught.value)
    assert route.call_count == 1, "one attempt, then the refusal — no silent delete-and-retry"


@respx.mock
def test_a_401_while_no_key_is_configured_points_at_the_field_that_fixes_it() -> None:
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(401, json={"status": {"error": "Unauthorized"}})
    )
    with QdrantClient(RagConfig()) as client, pytest.raises(QdrantRejectedError) as caught:
        client.collection_info("maximus_documents")
    assert "rag.api_key" in str(caught.value)


@respx.mock
def test_the_key_travels_as_a_header_and_never_inside_a_url() -> None:
    """The SECRET_FIELDS rule applied at the far end: no logged URL can carry the credential."""
    route = respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    with QdrantClient(RagConfig(api_key="sekret")) as client:
        client.identity()
    request = route.calls[0].request
    assert request.headers[API_KEY_HEADER] == "sekret"
    assert "sekrit" not in str(request.url)

    with QdrantClient(RagConfig()) as client:
        client.identity()
    assert API_KEY_HEADER not in route.calls[1].request.headers, "no key, no header"


# ------------------------------------------------------------------ availability: the reason lines


@pytest.fixture(autouse=True)
def _extra_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the embedder door ADR-161 put in front of the socket: these tests are about the
    database's answers, so whether this build carries the extra is *stated* here, never
    inherited from whichever extras the gate machine happens to have. The one test that
    exercises the door states the other value itself.
    """
    monkeypatch.setattr(embedder_module, "package_present", lambda: True)


@respx.mock
def test_switched_off_answers_without_asking_anything() -> None:
    """The off answer asks for nothing: no socket, no wait, and no startup line (``__main__``
    asks only when the switch is on). Since ADR-198 ``RagConfig()`` alone is the ON side — the
    shipped default dials and says honestly that nothing is listening — so off is a WRITTEN
    state in this test, the way ADR-197's fixture law requires."""
    route = respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    answer = availability(RagConfig(enabled=False))
    assert answer.ok is False and "switched off" in answer.reason
    assert not route.called


@respx.mock
def test_a_build_without_the_extra_answers_the_engine_question_before_dialing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The voice-tier door, in ``availability``'s idiom: named, with the fix, before a timeout
    is spent on a socket — the reachability of a database nothing in this build can fill serves
    nobody, and an installed 0.2.x with retrieval switched on is exactly this machine.
    """
    monkeypatch.setattr(embedder_module, "package_present", lambda: False)
    route = respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    answer = availability(RagConfig(enabled=True))
    assert answer.ok is False
    assert "no embedder installed" in answer.reason
    assert "uv sync --extra rag" in answer.reason
    assert not route.called


@respx.mock
def test_a_port_with_nothing_behind_it_asks_the_container_question_first() -> None:
    """The most common real state of a Docker database, answered in those words."""
    respx.get(f"{BASE}/").mock(side_effect=httpx.ConnectError("connection refused"))
    answer = availability(RagConfig(enabled=True))
    assert answer.ok is False
    assert "nothing is listening on 127.0.0.1:6333" in answer.reason
    assert "container" in answer.reason


@respx.mock
def test_a_hole_in_the_network_answers_the_connect_question_not_the_request_question() -> None:
    respx.get("http://10.0.0.9:6333/").mock(side_effect=httpx.ConnectTimeout("connect timed out"))
    answer = availability(RagConfig(enabled=True, qdrant_host="10.0.0.9"))
    assert answer.ok is False
    assert "did not accept a connection within 3.0 s" in answer.reason


@respx.mock
def test_the_wrong_half_of_a_two_port_map_is_told_which_half_it_is() -> None:
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json={"status": "ready"}))
    answer = availability(RagConfig(enabled=True))
    assert answer.ok is False
    assert "gRPC" in answer.reason and "6333" in answer.reason


@respx.mock
def test_a_database_that_answers_but_has_no_such_collection_says_so_naming_it() -> None:
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(404, json={"status": {"error": "Not found"}})
    )
    answer = availability(RagConfig(enabled=True))
    assert answer.ok is False
    assert "1.12.4" in answer.reason, "the server's identity travels even in the failure line"
    assert "maximus_documents" in answer.reason


@respx.mock
def test_an_all_good_answer_carries_the_point_count_for_the_panel_to_draw() -> None:
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(
            200, json={"result": {"status": "green", "points_count": 42}, "status": "ok"}
        )
    )
    answer = availability(RagConfig(enabled=True))
    assert answer.ok is True
    assert answer.points == 42
    assert "42" in answer.reason


@respx.mock
def test_a_protocol_this_build_does_not_speak_is_a_reason_line_not_an_exception() -> None:
    """A TLS port, or a gRPC server answering HTTP with a protocol error: never a crash at
    startup — the backend that dies because a container is exotic is the failure this whole
    function exists to refuse."""
    respx.get(f"{BASE}/").mock(side_effect=httpx.RemoteProtocolError("bad handshake"))
    answer = availability(RagConfig(enabled=True))
    assert answer.ok is False
    assert "plain HTTP" in answer.reason


# ------------------------------------------------- the settings panel's probe (ADR-196)
#
# ``probe_connection`` is ``availability``'s socket ladder with the capability gates lifted —
# the door the settings panel's ``test connection`` button dials. It exists because
# ``rag.enabled`` is restart-required: the panel that stages the switch is the one place the
# question gets asked *before* it takes effect, and a probe that honoured the gate could only
# ever answer "switched off" from there. These pins are the whole contract of the lift: dial
# anyway, name what answered, and keep ADR-160's three sentences exactly as the startup line
# gives them.


@respx.mock
def test_the_probe_dials_the_address_even_while_the_switch_is_off() -> None:
    """The button measures the address, not the switch — that is the lift, pinned.

    ``availability()`` still short-circuits on ``enabled`` (the startup line's honest
    default-posture); this one reads the container instead and reports what it finds. A
    false here would put a configuration state on a measurement line: the person's fresh
    Qdrant answers before they ever flip the switch, and the panel staging the switch is
    exactly where they want to know that.
    """
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(
            200, json={"result": {"status": "green", "points_count": 0}, "status": "ok"}
        )
    )
    answer = qdrant_module.probe_connection(RagConfig(enabled=False))
    assert answer.ok is True
    assert answer.points == 0


@respx.mock
def test_the_probe_names_the_database_it_reached() -> None:
    """Named fields for the named frame — ADR-076's shape, at the database's door."""
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(
            200, json={"result": {"status": "green", "points_count": 42}, "status": "ok"}
        )
    )
    answer = qdrant_module.probe_connection(RagConfig(enabled=True))
    assert answer.address == "127.0.0.1:6333"
    assert answer.version == "1.12.4"
    assert answer.points == 42


@respx.mock
def test_the_probe_answers_the_wrong_half_of_a_two_port_map_in_the_same_words() -> None:
    """The lift changes the gates, not the sentences — ADR-160's distinctness is one source."""
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json={"status": "ready"}))
    answer = qdrant_module.probe_connection(RagConfig(enabled=False))
    assert answer.ok is False
    assert "gRPC" in answer.reason and "6333" in answer.reason


@respx.mock
def test_the_missing_collection_still_names_the_database_that_answered() -> None:
    """The half-good line the fresh setup reads: answers yes, collection not yet.

    ``version`` and ``address`` travel on this line too, because the connection question
    was answered — ADR-162 reads the same state as "the walk proceeds", and the settings
    probe colours it by the connection, not by the collection.
    """
    respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, json=QDRANT_ID))
    respx.get(f"{BASE}/collections/maximus_documents").mock(
        return_value=httpx.Response(404, json={"status": {"error": "Not found"}})
    )
    answer = qdrant_module.probe_connection(RagConfig(enabled=False))
    assert answer.ok is False and answer.collection_missing is True
    assert answer.version == "1.12.4" and answer.address == "127.0.0.1:6333"


# ------------------------------------------------- the write tier, ADR-161's half of the surface


#: A point exactly as ``index.py`` builds one: a uuid5 id, a vector, and a payload whose keys
#: are the two the retire-filters and the panel both read. Pinned byte-for-byte because a drift
#: in the payload keys silently empties every filter.
POINT = {
    "id": "6ec7b0c2-1c0a-5b3e-9d1f-7a2e0a1b2c3d",
    "vector": [0.1, 0.2, 0.3],
    "payload": {
        "path": "C:/Users/user/Desktop/rapport.pdf",
        "root": "C:/Users/user/Desktop",
        "sha256": "ab" * 32,
        "ordinal": 0,
        "text": "Le rapport dit oui.",
    },
}


@respx.mock
def test_upsert_writes_the_batch_it_was_given_and_waits_for_the_answer() -> None:
    """The client sends the built points untouched, and waits where the **server** reads it.

    ``wait`` is what lets the indexing job report "N chunks indexed" as a fact about the
    database rather than a queue it hopes drained — and its *place* is the whole finding. This
    call used to carry ``"wait": true`` in the JSON body, and the fake accepted it, so the test
    was asserting an intent the server never saw: on the person's Qdrant 1.20.0 a body-level
    ``wait`` answers ``acknowledged`` (applied later) in 10 of 10 rounds while a query-level one
    answers ``completed`` (applied now), and the tier that trusted the body shape read
    ``points_count`` of 135 and 64 for 140 points it had just written. Hence: the param pinned,
    the body pinned *without* the key, and the fake now answers the word the waiting server uses.
    """
    route = respx.put(f"{BASE}/collections/maximus_documents/points").mock(
        return_value=httpx.Response(200, json={"result": {"status": "completed"}, "status": "ok"})
    )
    with QdrantClient(RagConfig()) as client:
        status = client.upsert_points("maximus_documents", [POINT])
    assert status == "completed"
    request = route.calls.last.request
    assert request.url.params["wait"] == "true"
    body = json.loads(request.content)
    assert "wait" not in body, "the server ignores a body-level wait; ask where it reads it"
    assert body["points"] == [POINT]


@respx.mock
def test_the_write_tier_carries_the_credential_the_same_header_only_way() -> None:
    """The PUT that carries vectors must not become the request that leaks the key in a URL.

    The ADR-160 rule was proven on the read tier; ADR-161 added the first request whose *body*
    is large and interesting, which is exactly the request a future refactor might be tempted
    to move into a query string. This is the pin that makes that refactor fail.
    """
    route = respx.put(f"{BASE}/collections/maximus_documents/points").mock(
        return_value=httpx.Response(
            200, json={"result": {"status": "acknowledged"}, "status": "ok"}
        )
    )
    with QdrantClient(RagConfig(api_key="cle-secrete")) as client:
        client.upsert_points("maximus_documents", [POINT])
    request = route.calls.last.request
    assert request.headers[API_KEY_HEADER] == "cle-secrete"
    assert "cle-secrete" not in str(request.url)


@respx.mock
def test_a_refused_write_names_the_batch_size_it_tried_to_write() -> None:
    """A server refusal reports how many points were at stake — the number the run log needs."""
    respx.put(f"{BASE}/collections/maximus_documents/points").mock(
        return_value=httpx.Response(
            400, json={"status": {"error": "wrong vector size: expected 768"}}
        )
    )
    with QdrantClient(RagConfig()) as client, pytest.raises(QdrantRejectedError) as caught:
        client.upsert_points("maximus_documents", [POINT])
    assert "writing 1 points to 'maximus_documents'" in str(caught.value)
    assert "expected 768" in str(caught.value)


@respx.mock
def test_retiring_a_changed_file_filters_by_payload_not_by_a_list_of_ids() -> None:
    """Old chunks are collected by their path, whatever ordinals they happen to have.

    Deleting by ids would make correct retirement depend on re-chunking a file to the same
    pieces forever — a promise about a module the benchmark is still tuning. The filter shape is
    pinned exactly because the payload key inside it is invisible to every other test here.
    """
    route = respx.post(f"{BASE}/collections/maximus_documents/points/delete").mock(
        return_value=httpx.Response(
            200, json={"result": {"task_id": "ignored"}, "status": "ok"}
        )
    )
    with QdrantClient(RagConfig()) as client:
        client.delete_points_by_payload(
            "maximus_documents", "path", "C:/Users/user/Desktop/rapport.pdf"
        )
    request = route.calls.last.request
    assert request.url.params["wait"] == "true"  # a retirement that has not applied yet is not one
    body = json.loads(request.content)
    assert "wait" not in body
    # ``filter``, singular — this pin shipped the plural and the fake never minded, because respx
    # matches the route and answers any body. The real Qdrant 1.20.0 minded (400, "data did not
    # match any variant of untagged enum PointsSelector"), measured on ADR-162's indexing tier,
    # where it failed the delete-before-upsert of **every new file**, not only retirements. The
    # plural is not a style variant of the enum; the endpoint takes ``{"points": […]}`` or
    # ``{"filter": Filter}`` and nothing else.
    assert "filters" not in body
    assert body["filter"]["must"] == [
        {"key": "path", "match": {"value": "C:/Users/user/Desktop/rapport.pdf"}}
    ]


@respx.mock
def test_the_panel_future_retires_a_whole_root_through_the_same_door() -> None:
    """``key="root"`` answers "everything under this directory is gone" — the ADR-162 call.

    Named here so the filter-shape pin covers both keys before either caller exists, and so a
    rename of the payload key would fail here rather than in a panel test two ADRs away.
    """
    route = respx.post(f"{BASE}/collections/maximus_documents/points/delete").mock(
        return_value=httpx.Response(
            200, json={"result": {"task_id": "ignored"}, "status": "ok"}
        )
    )
    with QdrantClient(RagConfig()) as client:
        client.delete_points_by_payload("maximus_documents", "root", "C:/Users/user/Desktop")
    request = route.calls.last.request
    assert request.url.params["wait"] == "true"
    body = json.loads(request.content)
    assert "filters" not in body  # the plural is a 400 on a real server — see the pin above
    assert body["filter"]["must"] == [
        {"key": "root", "match": {"value": "C:/Users/user/Desktop"}}
    ]


@respx.mock
def test_dropping_a_missing_collection_is_success_not_an_error() -> None:
    """The benchmark's cleanup asks "make this name hold nothing" — and it already held nothing.

    A cleanup step that fails on 404 would report a broken run for a run that did fine, and the
    person's panel action two ADRs out would inherit the same flake.
    """
    respx.delete(f"{BASE}/collections/rag_bench").mock(return_value=httpx.Response(404))
    with QdrantClient(RagConfig()) as client:
        assert client.delete_collection("rag_bench") is False


@respx.mock
def test_dropping_reports_what_the_database_actually_did() -> None:
    route = respx.delete(f"{BASE}/collections/rag_bench").mock(
        return_value=httpx.Response(200, json={"result": True, "status": "ok"})
    )
    with QdrantClient(RagConfig()) as client:
        assert client.delete_collection("rag_bench") is True
    # The benchmark's closing sentence is "the bench collection is gone", so the drop has to be
    # applied when the call returns — a ``GET`` that races an un-applied delete reports the race.
    assert route.calls.last.request.url.params["wait"] == "true"


@respx.mock
def test_a_refused_drop_is_a_named_refusal_carrying_the_servers_words() -> None:
    respx.delete(f"{BASE}/collections/rag_bench").mock(
        return_value=httpx.Response(500, text="collection is read-only")
    )
    with QdrantClient(RagConfig()) as client, pytest.raises(QdrantRejectedError) as caught:
        client.delete_collection("rag_bench")
    assert "refused to delete collection 'rag_bench'" in str(caught.value)
    assert "read-only" in str(caught.value)


@respx.mock
def test_search_sends_the_vector_and_returns_the_rows_as_documents() -> None:
    """One POST carries the query vector; the answer is the list, payload attached."""
    route = respx.post(f"{BASE}/collections/maximus_documents/points/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "result": [{"id": POINT["id"], "score": 0.91, "payload": POINT["payload"]}],
                "status": "ok",
            },
        )
    )
    with QdrantClient(RagConfig()) as client:
        rows = client.search_points("maximus_documents", [0.1, 0.2, 0.3], limit=3)
    assert rows == [{"id": POINT["id"], "score": 0.91, "payload": POINT["payload"]}]
    body = json.loads(route.calls.last.request.content)
    assert body["vector"] == [0.1, 0.2, 0.3]
    assert body["limit"] == 3
    assert body["with_payload"] is True


@respx.mock
def test_a_search_result_that_is_not_a_list_is_not_the_documented_shape() -> None:
    """The list guard is real: a dict where the endpoint documents a list is a not-Qdrant clue."""
    respx.post(f"{BASE}/collections/maximus_documents/points/search").mock(
        return_value=httpx.Response(200, json={"result": {"score": 0.5}, "status": "ok"})
    )
    with QdrantClient(RagConfig()) as client, pytest.raises(NotQdrantError):
        client.search_points("maximus_documents", [0.1])


# --------------------------------------------------------- the enumerate door (ADR-170)


@respx.mock
def test_scroll_follows_the_cursor_to_the_end_and_asks_for_vectors_every_page() -> None:
    """"the corpus, part 1 of N" is not a posture the map gets to be: ``scroll_points`` walks
    the endpoint's own cursor until it is null, and EVERY page request carries
    ``with_vector: true`` — the full vector beside each payload is the map's only source of
    geometry. The cursor's key is ``next_page_offset``, and THAT is the scar this fixture
    carries: the row's first draft wrote ``next_page`` here AND in the code, and the fake went
    green on the misread — a fixture can only teach what its author measured, and this one was
    authored from the same guess. Their live server nests ``next_page_offset`` (their response,
    printed 2026-11-11); the map shipped 64 of 70 points until an independent REST read said so.
    The per-page body is pinned page by page: a first request without an ``offset`` key, a
    second one carrying exactly the cursor page one named."""
    route = respx.post(f"{BASE}/collections/maximus_documents/points/scroll").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "result": {
                        "points": [POINT, {**POINT, "id": "p2"}],
                        "next_page_offset": "cursor-2",
                    },
                    "status": "ok",
                },
            ),
            httpx.Response(
                200,
                json={
                    "result": {"points": [{**POINT, "id": "p3"}], "next_page_offset": None},
                    "status": "ok",
                },
            ),
        ]
    )
    with QdrantClient(RagConfig()) as client:
        points = client.scroll_points("maximus_documents", limit=2)
    assert [p["id"] for p in points] == [POINT["id"], "p2", "p3"]
    assert points[0]["vector"] == [0.1, 0.2, 0.3]  # the geometry rides all the way back
    first, second = (json.loads(call.request.content) for call in route.calls)
    assert first == {"limit": 2, "with_payload": True, "with_vector": True}
    assert second["offset"] == "cursor-2"
    assert second["with_vector"] is True


@respx.mock
def test_scroll_stops_on_an_empty_page_even_when_the_cursor_keeps_offering_one() -> None:
    """A cursor that never ends is the server's bug; looping until the ask died would be
    this client's. An empty page is a stop the endpoint's own contract allows, so the guard
    makes it a return — with what was collected — not a spin."""
    route = respx.post(f"{BASE}/collections/maximus_documents/points/scroll").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"result": {"points": [POINT], "next_page_offset": "x"}, "status": "ok"},
            ),
            httpx.Response(
                200,
                json={"result": {"points": [], "next_page_offset": "x"}, "status": "ok"},
            ),
        ]
    )
    with QdrantClient(RagConfig()) as client:
        points = client.scroll_points("maximus_documents")
    assert [p["id"] for p in points] == [POINT["id"]]
    assert route.call_count == 2


@respx.mock
def test_scrolling_a_collection_the_server_does_not_have_refuses_by_name() -> None:
    """The service's availability door answers ``collection_missing`` BEFORE this call, so a
    404 here means the ground moved mid-ask. The client must say so, not hand back an empty
    list and let the panel draw "0 points" while the person's collection just vanished —
    an empty answer and a refused one are different facts, and the map prints different
    postures for them."""
    respx.post(f"{BASE}/collections/maximus_documents/points/scroll").mock(
        return_value=httpx.Response(
            404,
            json={"status": {"error": "Not found: collection maximus_documents in DiffStore"}},
        )
    )
    with QdrantClient(RagConfig()) as client, pytest.raises(QdrantRejectedError) as refused:
        client.scroll_points("maximus_documents")
    assert "scrolling 'maximus_documents'" in str(refused.value)
    assert "404" in str(refused.value)
