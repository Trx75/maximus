"""What ``[rag]`` means as bytes on a socket (ADR-160).

The surface is seven documented endpoints — ADR-160's read tier (three GETs and a create), and
ADR-161's write tier (upsert, delete-by-filter, drop, search) — small enough to read in one
screen, sync, and it earns its
place by the questions it answers *separately*: is anything listening, is it the Qdrant REST
API, is my collection in it. Those are three states a person can each fix differently, and a
single "cannot connect" sentence would make the port-reservation trap — the reason this person
moved their ports at all — look like a dead container.

**httpx, not ``qdrant-client``.** httpx is already a dependency of this build — every LLM
provider and both HTTP voice engines speak through it — and the tier here needs no client
library, only the REST shapes Qdrant documents. No new dependency (the standing rule), and the
whole surface fakes under ``respx`` at the same depth ``tests/test_voice_http.py`` and the LLM
tests pin those other clients.

**Sync, deliberately.** Both callers this build has today — the startup log line and the test
suite — are synchronous; ``serve()`` has no event loop running when it asks, and a client that
had to be opened on a loop would make the startup answer depend on a loop that does not exist
yet. ADR-161's indexing job runs on its own and will pool per run against one checked
configuration snapshot; the transport is the same httpx surface either way.

**Only ever the REST port.** Qdrant publishes two (6333 REST, 6334 gRPC) and the person's Docker
map puts both somewhere else; this build speaks REST only, and the sentence that fires when a
person points the one port field at the wrong half of their own port map says so in those words
rather than reporting a protocol error they have to decode.

The API key travels as an ``x-api-key`` header, never a query parameter — so no URL in any log,
and no refused request's report, can carry the credential. That is the same rule
``settings.SECRET_FIELDS`` states for the settings wire, applied at the far end.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from typing import Any, cast

import httpx

from ..config import Embedder, RagConfig

log = logging.getLogger("maximus.rag")

#: What each embedder model's vectors measure, in dimensions. ``config.Embedder`` and these keys
#: are one list spelled twice — the type because pydantic needs a literal, this dict because the
#: create payload needs a number — and ``tests/test_rag_qdrant.py`` pins that they name the same
#: models. A mismatch would be a collection created at one width and written at another, which
#: is the quiet corruption this table exists to make impossible.
EMBEDDER_DIMENSIONS: dict[Embedder, int] = {"nomic-embed-text-v1.5": 768}

#: Qdrant's own REST credential header. Written down once so the one place that sets it and the
#: test that asserts it name the same spelling.
API_KEY_HEADER = "x-api-key"

#: Qdrant's canonical ports — named for the one sentence that uses them: the hint to a person
#: who typed the gRPC half of their Docker map into the only port field this build has.
REST_PORT, GRPC_PORT = 6333, 6334


class QdrantError(ValueError):
    """Something about this database interaction is wrong, in a way the caller can name."""


class RagConfigError(QdrantError):
    """The section spells an address no request can be made against. Refused by name at the
    patch."""


class NotQdrantError(QdrantError):
    """Something answered on that port, and what it answered was not the Qdrant REST API."""


class QdrantRejectedError(QdrantError):
    """A real Qdrant said no. The sentence carries the server's own words when it sent any."""


def check_rag(rag: RagConfig) -> str:
    """The base URL this configuration asks for, validated **without touching the network**.

    The settings gate asks this before committing a patch, in exactly the shape
    ``llm.factory.check_engine`` is asked — same ADR-019 rule (a value that cannot take effect
    is refused by name, not stored and echoed back as saved), and the same no-network bound.
    The bound is not politeness: the most common real state of a local database is *not
    running*, and a patch gate that reached the network would leave the one person who needs
    to fix their address unable to fix it until the container is back. Reachability is the
    availability sentence below; this is the shape sentence.

    What gets refused here is the shape the settings box keeps collecting: a whole URL pasted
    into the host field, or a port spelled onto the address instead of typed into the port
    field. Both would otherwise be stored, echoed back as saved, and then fail every lookup
    against a hostname containing slashes.
    """
    host = rag.qdrant_host.strip()
    if not host:
        raise RagConfigError(
            "rag.qdrant_host is empty — type the address your Qdrant answers on (a local "
            f"Docker container is usually 127.0.0.1, and Qdrant's REST port is {REST_PORT})"
        )
    if "://" in host:
        raise RagConfigError(
            f"rag.qdrant_host is {host!r} — that is a URL, not an address; write just the host "
            "(like 127.0.0.1), with no http:// and no port"
        )
    if "/" in host:
        raise RagConfigError(
            f"rag.qdrant_host is {host!r} — it holds a path; the box takes just the address"
        )
    if ":" in host:
        bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
        try:
            literal = ipaddress.ip_address(bare)
        except ValueError:
            raise RagConfigError(
                f"rag.qdrant_host is {host!r} — the port belongs in rag.qdrant_port; the box "
                "takes just the address (like 127.0.0.1)"
            ) from None
        host = f"[{literal}]" if literal.version == 6 else str(literal)
    return f"http://{host}:{rag.qdrant_port}"


class QdrantClient:
    """The REST tier for one configuration, built per use.

    A client kept open across settings patches would be a second copy of the host and the
    port — both of them *live* settings — and "which address is retrieval asking" is exactly
    the question this module refuses to leave open. A fresh pool per call is not free; it is
    nothing against a localhost Docker, and ADR-161's indexing run will pool inside itself
    against one snapshot it has checked.
    """

    def __init__(self, rag: RagConfig) -> None:
        self._rag = rag
        self.base_url = check_rag(rag)
        headers = {API_KEY_HEADER: rag.api_key} if rag.api_key else {}
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(rag.timeout_s, connect=rag.connect_timeout_s),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> QdrantClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def identity(self) -> str:
        """What the database calls itself: Qdrant answers ``GET /`` with its title and version.

        Asking for the identity rather than inferring liveness from a port opening is the
        whole point — the port a person typed may be the gRPC half of their own map, or some
        other tenant of a machine with reserved-port holes in it, and "something listened" is
        not "your database answered". Raises ``NotQdrantError`` for anything that answers with
        a body which is not a Qdrant identity.
        """
        body = _json_object(self._client.get("/"))
        title = str(body.get("title", ""))
        if "qdrant" not in title.lower():
            who = f"it called itself {title!r}" if title else "it sent no Qdrant identity at all"
            raise NotQdrantError(
                f"something answered at {self.base_url}, but it is not the Qdrant REST API "
                f"({who}; Qdrant's default REST port is {REST_PORT} — {GRPC_PORT} is the gRPC "
                "port, a different protocol this app does not speak)"
            )
        return str(body.get("version") or "unknown version")

    def collection_info(self, name: str) -> dict[str, Any] | None:
        """``GET /collections/{name}``: the collection's own description, or ``None`` if missing.

        404 is an answer, not a failure — "your collection is not in this database yet" is a
        state the startup line and ADR-162's panel both have to show, distinct from "the
        database is down". Every other status is an error carrying the server's words.
        """
        response = self._client.get(f"/collections/{name}")
        if response.status_code == 404:
            return None
        return cast("dict[str, Any]", self._unwrap(response, f"reading collection {name!r}"))

    def collection_exists(self, name: str) -> bool:
        return self.collection_info(name) is not None

    def create_collection(self, name: str, embed_model: Embedder) -> None:
        """``PUT /collections/{name}`` at the width the named embedder's vectors have.

        The size comes from ``EMBEDDER_DIMENSIONS``, never from whichever call site was written
        first: a collection created at one width and written at another is the quiet corruption
        that table exists to prevent, and the search-side refusal (ADR-161) reads the same
        table. Cosine distance is what nomic-embed recommends and what search will score with.
        """
        payload = {"vectors": {"size": EMBEDDER_DIMENSIONS[embed_model], "distance": "Cosine"}}
        response = self._client.put(f"/collections/{name}", json=payload)
        if response.status_code in (200, 201):
            return
        if response.status_code == 409:
            raise QdrantRejectedError(
                f"the database at {self.base_url} already has a collection named {name!r} — "
                "this build never recreates one over the top of the vectors in it"
            )
        raise QdrantRejectedError(
            f"the database refused to create {name!r}: {_server_words(response)}"
        )

    def upsert_points(self, name: str, points: list[dict[str, Any]]) -> str:
        """``PUT /collections/{name}/points?wait=true`` — one batch, **applied when this returns**.

        The points arrive built (id, vector, payload) because *identity is the index layer's
        question, not the transport's*: the incremental rule — ``(path, sha256, ordinal)`` hashed
        to one uuid5 — lives in ``index.py``, and a client that invented ids would be a second
        copy of that rule. Re-upserting an existing id replaces its vector and payload, which is
        what makes the whole write tier idempotent under the same id, and is the reason no
        "update" endpoint is spelled here at all.

        ``wait`` rides the **query string** because that is where Qdrant reads it, and the
        benchmark measured what happens when it is asked for in the wrong place. The first shape
        of this call put ``"wait": true`` in the JSON body, which the server accepts and ignores:
        on the person's own Qdrant 1.20.0 the answer came back ``acknowledged`` (applied later)
        instead of ``completed`` (applied now), in 10 of 10 rounds — and the tier that trusted it
        read a ``points_count`` of 135, then 64, for the 140 points it had just "written". A race
        probe over that shape caught 1 of 5 rounds counting 96 of 140 with the flag unsent and
        5 of 5 counting 140 with the flag in the query, at the same cost (~40 ms for 140 points,
        1 400 points in 0.39 s against 0.50 s). So the flag is not decoration: it is what makes
        "this run wrote N points" a receipt ADR-162's panel can read back rather than a hope.
        """
        response = self._client.put(
            f"/collections/{name}/points", params={"wait": "true"}, json={"points": points}
        )
        result = self._unwrap(response, f"writing {len(points)} points to {name!r}")
        return str(result.get("status", "unknown status"))

    def delete_points_by_payload(self, name: str, key: str, value: str) -> None:
        """``POST /collections/{name}/points/delete`` with a must-match filter on one key.

        This is the "changed file, drop its old chunks first" half of the incremental rule and
        the "this root is gone" half ADR-162's panel will call with ``key="root"``. Filtering by
        payload rather than by id list is what lets a *stale* file's points be collected with no
        knowledge of which ordinals it had when they were written — deleting by ids would make
        retirement depend on re-chunking identically forever, which is a promise this module
        refuses to make.
        """
        # ``wait`` in the query string, for the reason measured on ``upsert_points``: a retirement
        # that answers before it is applied is how a deleted file keeps answering searches for a
        # few hundred milliseconds, and the panel reads its own counts right after a run.
        # ``filter`` **singular** (ADR-162): the body of this endpoint is an untagged enum —
        # ``{"points": […]}`` or ``{"filter": Filter}`` — and the plural this method shipped
        # with was answered by Qdrant 1.20.0 with ``400 Format error in JSON body: data did not
        # match any variant of untagged enum PointsSelector``. That 400 was measured live, on a
        # real walk (ADR-162's indexing tier), and it failed every file: ``_index_one`` deletes
        # the old points *before* upserting the new ones, so the plural poisoned the first write
        # of every new file, not just retirements. No fake caught it because respx matches the
        # route and answers whatever the body is — the same lesson ``wait`` taught this module,
        # read off the server rather than from the request.
        response = self._client.post(
            f"/collections/{name}/points/delete",
            params={"wait": "true"},
            json={"filter": {"must": [{"key": key, "match": {"value": value}}]}},
        )
        self._unwrap(response, f"deleting points with {key}={value!r} from {name!r}")

    def delete_collection(self, name: str) -> bool:
        """``DELETE /collections/{name}`` — and ``False``, not an error, if it was not there.

        The two callers this exists for are the benchmark's throwaway collection (ADR-161) and
        a person clearing their real one from the panel (ADR-162); both ask "make this name hold
        nothing", and an answer of "it already held nothing" is success, not a failure. **This
        is the only door in the build that destroys vectors**, which is why it lives as one named
        method instead of a generic DELETE verb passthrough.
        """
        # ``wait=true`` here too: the benchmark's closing sentence is "the bench collection is
        # gone", and a ``GET`` that races an un-applied delete would be a sentence about a race.
        response = self._client.delete(f"/collections/{name}", params={"wait": "true"})
        if response.status_code == 404:
            return False
        if response.status_code in (200, 201):
            return bool(_json_object(response).get("result"))
        raise QdrantRejectedError(
            f"the database refused to delete collection {name!r}: {_server_words(response)}"
        )

    def search_points(
        self, name: str, vector: list[float], limit: int = 4
    ) -> list[dict[str, Any]]:
        """``POST /collections/{name}/points/search``: nearest points, payload attached.

        Cosine over one collection, in the shape ``create_collection`` promised when it pinned
        the distance. The vectors in a collection are only comparable within the embedder that
        wrote them — the ``embed_model`` restart-required pin from ADR-160 is what keeps this
        call honest, so this method does not re-litigate it, and it does not silently truncate
        to fewer results than asked for either: fewer is an answer, and the caller shows it.
        """
        response = self._client.post(
            f"/collections/{name}/points/search",
            json={"vector": vector, "limit": limit, "with_payload": True},
        )
        return cast(
            "list[dict[str, Any]]",
            self._unwrap(response, f"searching {name!r}", result_is_list=True),
        )

    def scroll_points(
        self,
        name: str,
        *,
        with_payload: list[str] | bool = True,
        limit: int = 64,
    ) -> list[dict[str, Any]]:
        """``POST /collections/{name}/points/scroll`` with vectors attached, paged to the end.

        The map (ADR-170) asks for every point the collection holds, payload AND vector —
        ``search_points`` needs a query vector it does not have, and the panel's whole
        premise is to show what the collection actually says, so this is the enumerate
        door. Two measured facts, both read off THEIR server (Qdrant 1.20.0 at 127.0.0.1:6533,
        2026-11-11) and neither guessable from the docs this module once trusted:

        * ``POST /points/scan`` answers **404** on this build. An earlier draft of this row
          planned on scan; the live probe got an empty body where JSON should have been,
          and the re-test with the status printed said why. Scroll it is.
        * ``with_vector: true`` returns the full 768-float vector beside each payload —
          the map's only source of geometry, so the fake tier returns it too.

        Pagination is this endpoint's own cursor, followed until it is ``null``; the per-page
        ``limit`` is a page size, not a cap — the whole collection comes back, because "the
        corpus, part 1 of N" is not a thing the panel gets to be. And the cursor's NAME is a
        measured fact this row got wrong once already (2026-11-11, its own live tier): this
        server nests **``next_page_offset``** in the result, and ``next_page`` — which the row's
        first draft, its fake fixture AND its witness all trusted — is a key the server never
        answers, so every page after the first was silently dropped: 64 points reached the map
        of a measured 70. A fake built from the same misread cannot catch its own misreading;
        only the independent read did, and only because the collection outgrew one page.
        """
        points: list[dict[str, Any]] = []
        offset: Any = None
        while True:
            request: dict[str, Any] = {
                "limit": limit,
                "with_payload": with_payload,
                "with_vector": True,
            }
            if offset is not None:
                request["offset"] = offset
            response = self._client.post(f"/collections/{name}/points/scroll", json=request)
            result = self._unwrap(response, f"scrolling {name!r}")
            page = cast("list[dict[str, Any]]", result.get("points") or [])
            points.extend(page)
            offset = result.get("next_page_offset")
            if offset is None or not page:
                return points

    def _unwrap(
        self,
        response: httpx.Response,
        what: str,
        *,
        result_is_list: bool = False,
    ) -> Any:
        """A 2xx ``result`` object (or list, where the endpoint documents one), or a named error.

        The credential hint is attached where it is true and useful — a 401/403 while this
        configuration carries no key is the one case the person can fix from the panel — and
        left off otherwise, rather than every unexplained status getting a sentence about a
        field that was not the problem.
        """
        body = _json_object(response)
        if response.status_code in (200, 201):
            result = body.get("result")
            wanted = list if result_is_list else dict
            if not isinstance(result, wanted):
                raise NotQdrantError(
                    f"the answer at {self.base_url} to {what} was a JSON object with no result "
                    "in it — not the shape the Qdrant REST API documents"
                )
            return result
        hint = (
            f" — {API_KEY_HEADER} is not being sent because rag.api_key is empty"
            if response.status_code in (401, 403) and not self._rag.api_key
            else ""
        )
        raise QdrantRejectedError(
            f"the database answered {response.status_code} to {what}: {_server_words(response)}"
            f"{hint}"
        )


def _json_object(response: httpx.Response) -> dict[str, Any]:
    """The body as a JSON object, or ``NotQdrantError`` — an HTML error page is a *clue*.

    Anything that answers with non-JSON on a path this client requests is either not Qdrant or
    not answering REST; the snippet of what came back is what tells a person which, so it
    travels in the sentence rather than being thrown away.
    """
    try:
        body = response.json()
    except ValueError:
        raise NotQdrantError(
            f"{response.request.url} answered {response.status_code} with something that is not "
            f"JSON ({_server_words(response)})"
        ) from None
    if not isinstance(body, dict):
        raise NotQdrantError(
            f"{response.request.url} answered {response.status_code} with JSON that is not an "
            "object — not the shape the Qdrant REST API documents"
        )
    return body


def _server_words(response: httpx.Response) -> str:
    """A one-line snippet of the server's answer, for an error sentence. Bounded, because the
    body is somebody else's bytes and a log line must not be a flood."""
    text = response.text.strip().replace("\n", " ")
    return f"{text[:200]!r}" if text else f"(empty body, {response.status_code})"


@dataclass(frozen=True)
class RagAvailability:
    """One sentence about whether the configured database answers, and what it reported.

    ``points`` travels for ADR-162's panel to draw beside the collection row; today only the
    startup line reads ``reason``, and it is the whole report.
    """

    ok: bool
    reason: str
    points: int | None = None
    #: Whether the failure was specifically "the database answers, the collection does not
    #: exist" (ADR-162). A caller must be able to tell that apart from a dead database without
    #: reading its own error strings back: an ADR-162 walk **proceeds** on this one state — the
    #: walk is the thing that creates the collection — and refuses on every other False.
    collection_missing: bool = False
    #: The address the ladder dialed, spelled as the settings rows spell it ("127.0.0.1:6333",
    #: no scheme). ADR-196: the settings panel's probe prints it back, so a green answer proves
    #: which address was actually dialed — not the one the panel believes is saved.
    address: str | None = None
    #: What the database called itself (the identity ``version``, e.g. ``"1.12.4"``), set only
    #: when something answered the REST route. A green answer is worth less if the panel
    #: cannot say what answered.
    version: str | None = None


def availability(rag: RagConfig) -> RagAvailability:
    """Ask the database, and answer in one sentence. **Never raises.**

    Every failure is a reason line, because the most common failure of a Docker database is
    simply *not being up yet*, and a backend that died over that would punish a person for
    starting the assistant before Docker Desktop finished. The lines are deliberately distinct
    — nothing listening / not the REST API / collection missing each point at a different
    thing to fix — for the reason the module's whole shape is distinct.

    ``check_rag`` is the shape half of the answer; this is the reachability half, and it calls
    the shape half first so a malformed address never costs a timeout. It also answers the
    engine question ADR-161 added — a build without the ``rag`` extra says so between the shape
    gate and the socket, since the reachability of a database nothing here can fill serves
    nobody. The startup line asks this only when the section is on: off is the shipped default,
    and the shipped default has no database to ask about.
    """
    if not rag.enabled:
        return RagAvailability(False, "retrieval is switched off in this app's settings")
    try:
        base = check_rag(rag)
    except RagConfigError as exc:
        return RagAvailability(False, str(exc))
    # Deferred import on purpose: ``embedder.py`` reads ``EMBEDDER_DIMENSIONS`` from this module,
    # so a module-level import here would be a cycle. The door itself is the voice-tier idiom —
    # a build without the extra answers "no embedder here" as a sentence before spending a
    # timeout on a socket, because without vectors the socket answer serves nobody.
    from .embedder import package_present

    if not package_present():
        return RagAvailability(
            False,
            "retrieval is switched on, but this build has no embedder installed — nothing here "
            "can turn files into vectors (uv sync --extra rag, or the packaged build that "
            "carries it)",
        )
    return _dial(rag, base)


def probe_connection(rag: RagConfig) -> RagAvailability:
    """The settings panel's probe (ADR-196): dial the configured address, answer once.

    The same ladder as ``availability``, with the two capability gates deliberately lifted.
    ``[rag].enabled`` is restart-required, and the panel that stages it is exactly where the
    press happens — a probe that refused because the switch it exists to help the person
    reason about is off would answer nothing useful, so the button measures the address, not
    the switch. The embedder-extra gate is lifted for the same shape of reason: whether the
    address answers as Qdrant is true independently of whether this build can fill it. What
    is **not** lifted is ``check_rag``: the command carries no target (ADR-076's law,
    restated for this door), so the only address ever dialed is the configured one, and a
    malformed shape is still a refusal sentence before any socket. **Never raises**, same
    law as ``availability``: a person presses this button precisely when the database is
    the thing they suspect.
    """
    try:
        base = check_rag(rag)
    except RagConfigError as exc:
        return RagAvailability(False, str(exc))
    return _dial(rag, base)


def _dial(rag: RagConfig, base: str) -> RagAvailability:
    """The socket half of both answers: the identity route, then the collection.

    One ladder kept shared, so the startup line and the settings probe say the *same*
    sentences about the same failure — the lines stay deliberately distinct from each other
    (see ``availability``). ``base`` comes from ``check_rag``, whose shape gate refuses a
    scheme, a port and a path inside the host and a userinfo-shaped host, so the address
    spelled back on these lines cannot carry credentials; that is why this module never
    needs the llm tier's URL-sanitizing helper.
    """
    where = base.removeprefix("http://")
    try:
        with QdrantClient(rag) as client:
            version = client.identity()
            info = client.collection_info(rag.collection)
    except httpx.ConnectTimeout:
        return RagAvailability(
            False,
            f"{where} did not accept a connection within {rag.connect_timeout_s} s — "
            "is the container running, and is that the REST port?",
            address=where,
        )
    except httpx.ConnectError:
        return RagAvailability(
            False,
            f"nothing is listening on {where} — is the container running?",
            address=where,
        )
    except httpx.TimeoutException:
        return RagAvailability(
            False,
            f"{where} accepted the connection but did not answer within {rag.timeout_s} s",
            address=where,
        )
    except httpx.TransportError as exc:
        # A TLS handshake against a plain-HTTP client, a protocol error off a gRPC port:
        # something is behind that socket, and it is not the conversation this build speaks.
        return RagAvailability(
            False,
            f"{where} answered, but not in the plain HTTP this build speaks "
            f"({type(exc).__name__})",
            address=where,
        )
    except QdrantError as exc:
        return RagAvailability(False, str(exc), address=where)
    if info is None:
        return RagAvailability(
            False,
            f"Qdrant {version} answers at {where}, but it has no collection named "
            f"{rag.collection!r} — nothing is in it until the documents indexing lands",
            collection_missing=True,
            address=where,
            version=version,
        )
    raw_points = info.get("points_count")
    points = raw_points if isinstance(raw_points, int) else None
    shown = f"{points} points" if points is not None else "point count not reported"
    return RagAvailability(
        True,
        f"collection {rag.collection!r} on Qdrant {version} at {where}: {shown}",
        points,
        address=where,
        version=version,
    )
