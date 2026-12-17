"""The corpus map's math, at the only tier that can see it whole (ADR-170).

``rag/map.py`` is pure: points and rows in, coordinates and links out, no sockets, no
files, no clock. That is precisely why it gets its own fake tier — every other tier this
row pays (service, socket, window) pays a door it cannot fully control, and geometry is
the one part of the map that owes the world nothing.

The laws pinned here, each from the module's own docstring:

* **File, not chunk** — three chunk-vectors over two paths draw two balls, and the row is
  what says a file exists: a point without a row is invisible, the receipt still counts it.
* **Determinism as distances, never coordinates** — PCA signs are arbitrary (the docstring
  says so, and 167's insertion-order scar says it louder). Nothing here compares a float
  the reader will never see; what is pinned is *which files land near which*.
* **The floor and the cap are facts with names** — a lonely file stays lonely, a busy one
  gets ``max_links`` neighbours chosen by similarity with the path breaking exact ties,
  and truncation drops the store's tail, not a favourite subset.
* **Degenerate postures answer, not error** — zero points, orphan points, one file, all
  files identical: each returns a map the panel can draw, including the honest one where
  everything sits at the origin because the vectors genuinely do not separate (163's open
  question made visible rather than hidden).
* **Communities are corpus facts, not drawing facts** (ADR-180) — the partition runs over
  the full plottable set before rank/floor/cap, ids canonicalised by size, noise ``-1``
  and counted; the receipts say zero when the corpus IS all field stars and stay absent
  when the partition never ran. And the tier's own freshness law rides the module's
  performance caches: an autouse fixture clears them around every test, because a door
  fake answered from an earlier fixture's matrix is a witness of the cache, not the door.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Iterator, Sequence

import pytest

# The import door is map.py's own law (numpy arrives with the [rag] extra): a build
# without it never reaches this module at service depth either, so a build without it
# skips these tests rather than failing them.
np = pytest.importorskip("numpy")

import maximus.rag.map as map_module  # noqa: E402 - the module ITSELF, for its caches
from maximus.rag.map import (  # noqa: E402
    CorpusMap,
    CorpusPoint,
    MapNode,
    MapRow,
    build_map,
)


@pytest.fixture(autouse=True)
def _fresh_partition_caches() -> Iterator[None]:
    """ADR-180's two module caches are PERFORMANCE state, and this tier's law that every
    test dials its OWN doors rides them too: without this clear, a door fake can be
    answered from an earlier fixture's identical matrix — the cache, not the door,
    answers, and a partition/door witness silently witnesses the wrong thing (the first
    run of the ADR-180 section reddened exactly this way, on a shared 12-file fixture).
    Cleared before AND after: a leaked entry must never become a later test's premise."""
    map_module._COMMUNITY_CACHE.clear()
    map_module._UMAP_CACHE.clear()
    yield
    map_module._COMMUNITY_CACHE.clear()
    map_module._UMAP_CACHE.clear()


def point(path: str, vector: Sequence[float], root: str = "C:/docs") -> CorpusPoint:
    # `Sequence`, not `list`: the fixtures write axes as ints (`[0, 1, 0, 0]`), and
    # `list`'s invariance would make every pure-int axis a type error while the math
    # reads them as floats anyway. The conversion at the door keeps `CorpusPoint.vector`
    # spelled the way the module spells it.
    return CorpusPoint(path=path, root=root, vector=[float(v) for v in vector])


def row(path: str, root: str = "C:/docs", **over: object) -> MapRow:
    # setdefault semantics, not `MapRow(..., **over)`: the first two tests passed `chunks`
    # both as default and as override and died on it — the helper must yield to the caller.
    fields: dict[str, object] = {
        "path": path,
        "root": root,
        "status": "indexed",
        "chunks": 1,
        "size": 100,
    }
    fields.update(over)
    return MapRow(**fields)  # type: ignore[arg-type]


def length(node: MapNode) -> float:
    """Distance of a node's position from the origin — the only coordinate arithmetic a
    test of a signed projection may honestly do."""
    return math.sqrt(node.x * node.x + node.y * node.y + node.z * node.z)


def apart(result: CorpusMap, a: str, b: str) -> float:
    first = next(n for n in result.nodes if n.path == a)
    second = next(n for n in result.nodes if n.path == b)
    return math.dist((first.x, first.y, first.z), (second.x, second.y, second.z))


def neighbour_of(result: CorpusMap, path: str) -> list[str]:
    node = next(n for n in result.nodes if n.path == path)
    return [n.path for n in node.neighbours]


def test_one_ball_per_file_not_per_chunk() -> None:
    """The person browses documents, not embeddings: three points over two paths draw two
    balls, and the frame's `points` still says three — claim and receipt side by side."""
    result = build_map(
        [
            point("C:/docs/a.md", [1, 0, 0, 0]),
            point("C:/docs/a.md", [0.9, 0.4, 0, 0]),
            point("C:/docs/b.md", [0, 1, 0, 0]),
        ],
        [row("C:/docs/a.md", chunks=2), row("C:/docs/b.md")],
    )
    assert [n.path for n in result.nodes] == ["C:/docs/a.md", "C:/docs/b.md"]
    assert result.points == 3
    assert result.truncated is False
    # The row's verdicts ride the node for the view to draw with — the vectors do not know
    # sizes or chunk counts or statuses; only the store does.
    a = next(n for n in result.nodes if n.path == "C:/docs/a.md")
    assert (a.chunks, a.size, a.status) == (2, 100, "indexed")


def test_the_row_is_what_says_a_file_exists() -> None:
    """166/167's corpus law in ball form: the collection alone is not the corpus.

    A path with vectors but no row is not plotted — a ball for a file this index has no
    verdict on promises an opening that `documents.open_file` would refuse. A row with no
    points (an extraction that produced nothing) is equally not plotted. And neither
    disappears from the receipt: `points` counts what the scroll returned, plottable or not.
    """
    result = build_map(
        [
            point("C:/docs/ghost.md", [1, 0, 0, 0]),  # vectors, no row
            point("C:/docs/real.md", [0, 0, 1, 0]),
        ],
        [
            row("C:/docs/real.md"),
            row("C:/docs/quiet.md"),  # row, no vectors
        ],
    )
    assert [n.path for n in result.nodes] == ["C:/docs/real.md"]
    assert result.points == 2


def test_distances_survive_the_projection_not_coordinates() -> None:
    """PCA may flip signs between versions; *which files sit near which* may not.

    Four vectors, two clearly near each other and one far: the pinned truth is the distance
    order and the unit-ball containment — never a raw coordinate.
    """
    result = build_map(
        [
            point("C:/docs/a.md", [1, 0.1, 0, 0]),
            point("C:/docs/b.md", [1, 0.2, 0, 0]),
            point("C:/docs/c.md", [0, 0, 1, 0]),
            point("C:/docs/d.md", [0, 0, 0, 1]),
        ],
        [row(f"C:/docs/{name}.md") for name in "abcd"],
    )
    assert apart(result, "C:/docs/a.md", "C:/docs/b.md") < apart(
        result, "C:/docs/a.md", "C:/docs/c.md"
    )
    for node in result.nodes:
        assert length(node) <= 1.0 + 1e-9
    # A cloud with real variance fills the ball: normalization puts the farthest file at 1.
    assert any(length(n) > 0.99 for n in result.nodes)


def test_opposite_chunks_cancel_to_no_direction() -> None:
    """The aggregation is a mean, and a mean of opposites is a vector with no stated
    direction. `_unit` keeps a zero vector zero instead of inventing one, and a zero file's
    whole cosine row is zeros — no floor, however low, is cleared by nothing. Its *ball*
    still sits where the centered cloud puts it (position is a relation to the other
    files, and the honest sentence is about its links, not its seat)."""
    result = build_map(
        [
            point("C:/docs/flat.md", [1, 0, 0, 0]),
            point("C:/docs/flat.md", [-1, 0, 0, 0]),
            point("C:/docs/one.md", [0, 0, 0, 1]),
        ],
        [row("C:/docs/flat.md", chunks=2), row("C:/docs/one.md")],
    )
    assert neighbour_of(result, "C:/docs/flat.md") == []
    assert neighbour_of(result, "C:/docs/one.md") == []


def test_the_floor_keeps_a_lonely_file_lonely() -> None:
    """A floor, not a fixed k: two files at cosine ~0 get no link. An always-connected
    graph is a decoration, not a reading of the vectors — the docstring's words."""
    result = build_map(
        [point("C:/docs/a.md", [1, 0, 0]), point("C:/docs/b.md", [0, 1, 0])],
        [row("C:/docs/a.md"), row("C:/docs/b.md")],
    )
    assert neighbour_of(result, "C:/docs/a.md") == []
    assert neighbour_of(result, "C:/docs/b.md") == []


def test_the_cap_is_per_node_and_the_path_breaks_exact_ties() -> None:
    """Eight near-identical neighbours are a hairball; the cap is per node — and WHICH of
    them a node keeps must be a fact, not an accident of float iteration order. The eight
    here are the SAME vector, so their similarities are exactly equal and the tie can only
    break on the path: with a cap of 3 the kept links are the three earliest names, every
    time, on every library. (The shipped cap is 6; the cap is a parameter, the tie-break
    law is not.)"""
    center = point("C:/docs/center.md", [1, 0, 0])
    # The eight others share one unit vector (0.9² + 0.435889894354067² == 1), so every
    # one sits at cosine 0.9 from the center — above the floor, and exactly equal to its
    # siblings, which is what forces the tie-break:
    others = [point(f"C:/docs/t{i}.md", [0.9, 0.435889894354067, 0]) for i in range(8)]
    rows = [row("C:/docs/center.md")] + [row(f"C:/docs/t{i}.md") for i in range(8)]
    result = build_map([center, *others], rows, max_links=3)
    links = neighbour_of(result, "C:/docs/center.md")
    assert links == ["C:/docs/t0.md", "C:/docs/t1.md", "C:/docs/t2.md"]
    center_node = next(n for n in result.nodes if n.path == "C:/docs/center.md")
    assert center_node.neighbours[0].sim == pytest.approx(0.9)


def test_the_nearest_link_arrives_first() -> None:
    """The neighbour list is ordered by similarity (worst-first key, then path): the view
    draws the strongest line and the tooltip names the nearest file — order is load-bearing
    for both, so it is pinned, not assumed."""
    result = build_map(
        [
            point("C:/docs/a.md", [1, 0, 0, 0]),
            point("C:/docs/b.md", [1, 0.2, 0, 0]),  # closer to a
            point("C:/docs/c.md", [1, 0.9, 0, 0]),  # farther
        ],
        [row(f"C:/docs/{name}.md") for name in "abc"],
    )
    node = next(n for n in result.nodes if n.path == "C:/docs/a.md")
    sims = [link.sim for link in node.neighbours]
    assert sims == sorted(sims, reverse=True)
    assert node.neighbours[0].path == "C:/docs/b.md"


def test_truncation_drops_the_store_s_tail_not_a_favourite_subset() -> None:
    """The cap is the store's `limit + 1` honesty in ball form: rows arrive in the store's
    order (`indexed_at DESC, path`), the head is kept, `truncated` says the corpus is
    larger — and `points` still counts every point the scroll returned. A map that quietly
    drew its favourite ten files would be the panel lying in geometry."""
    points = [
        point(f"C:/docs/f{i}.md", [1, i / 10, 0, 0]) for i in range(6)
    ]
    rows = [row(f"C:/docs/f{i}.md") for i in range(6)]
    result = build_map(points, rows, max_nodes=2)
    assert [n.path for n in result.nodes] == ["C:/docs/f0.md", "C:/docs/f1.md"]
    assert result.truncated is True
    assert result.points == 6


def test_degenerate_postures_answer_instead_of_erroring() -> None:
    """Four postures a real corpus hits before it is anything: empty, orphan, single, flat."""
    # Nothing indexed, nothing scrolled: the empty frame the panel has its own posture for.
    empty = build_map([], [])
    assert (empty.nodes, empty.points, empty.truncated) == ((), 0, False)
    # Points but no rows: invisible files, honest receipt.
    orphan = build_map([point("C:/docs/x.md", [1, 0, 0])], [])
    assert (orphan.nodes, orphan.points, orphan.truncated) == ((), 1, False)
    # One file: no axes to spread over, position zero, no links — a single ball IS the map.
    solo = build_map([point("C:/docs/only.md", [1, 2, 3])], [row("C:/docs/only.md")])
    assert len(solo.nodes) == 1
    assert (solo.nodes[0].x, solo.nodes[0].y, solo.nodes[0].z) == (0.0, 0.0, 0.0)
    assert solo.nodes[0].neighbours == ()
    # Identical files: zero variance, all at the origin, fully linked — the vectors do not
    # separate these and the map says so instead of hiding it behind a pretty spread.
    identical = build_map(
        [point(f"C:/docs/same{i}.md", [1, 1, 0]) for i in range(3)],
        [row(f"C:/docs/same{i}.md") for i in range(3)],
    )
    for node in identical.nodes:
        assert (node.x, node.y, node.z) == pytest.approx((0.0, 0.0, 0.0))
        assert len(node.neighbours) == 2
        assert node.neighbours[0].sim == pytest.approx(1.0)


def test_a_cosine_that_floats_overshoots_is_reported_at_one_not_above_it() -> None:
    """ADR-172: 250 duplicate-shaped documents faulted the map, and the map tier is where
    the lie was born. The cosine between two identical float32 payload vectors is 1 in
    math; a unit-normalized float64 dot product answers **1.0000000000000002**, and
    ``events.DocumentsMapLink`` — whose ``le=1.0`` states a theorem — rightly refused it.
    The clamp belongs here, at the one place the cosines are born, and the validator
    stays: it is the honest receipt, not the liar.

    The fixture proves ITSELF non-vacuous before it asks anything: if a future numpy
    stops overshooting on this literal shape, the test fails naming that, rather than
    passing on a fixture that stopped testing. (The ``identical`` case above never
    caught this because ``[1, 1, 0]`` normalizes exactly — the bug needed the float32
    magnitudes a real Qdrant payload carries, which is what ``0.1`` steps are for.)
    """
    twin = [float(v) for v in (np.arange(1, 769) * 0.1).astype(np.float32)]
    unit = np.array(twin) / np.linalg.norm(np.array(twin))
    raw_dot = float(unit @ unit)
    assert raw_dot > 1.0, (
        f"the fixture stopped overshooting ({raw_dot!r}) — ADR-172's premise ended, "
        "find the shape that still does or retire this test loudly"
    )
    result = build_map(
        [point("C:/docs/one.md", twin), point("C:/docs/two.md", twin)],
        [row("C:/docs/one.md"), row("C:/docs/two.md")],
    )
    for node in result.nodes:
        for link in node.neighbours:
            assert link.sim <= 1.0, (
                f"the clamp left {link.sim!r} through — DocumentsMapLink's le=1.0 will "
                "fault again exactly as maximus.log:1869 said"
            )
    # The clamp lands AT one, it does not shave the truth: these two files ARE this
    # collection's idea of the same document, and the link says so to the gram.
    duplicate = next(n for n in result.nodes if n.path == "C:/docs/two.md")
    assert duplicate.neighbours[0].sim == 1.0


# ---------------------------------------------------------------- ADR-174: search + layout


def test_a_query_ranks_the_cloud_and_the_frame_carries_the_receipt() -> None:
    """The keyword filter, at the tier with no doors: the query vector ranks every plottable
    file by cosine, the closest ball comes first, and the frame answers the receipt beside
    the claim — how many files the ranking covered and the best cosine it saw (ADR-174; the
    feasibility probe measured the bands, so the number rides the frame instead of a floor).
    The nodes arrive **relevance-ordered** while an unsearched map keeps the store's order:
    ordering is a posture of the ask, not of the table."""
    result = build_map(
        [
            point("C:/docs/far.md", [0, 0, 1, 0]),
            point("C:/docs/mid.md", [0.2, 1, 0, 0]),  # cosine ~0.2 — a REAL third value:
            point("C:/docs/near.md", [1, 0, 0, 0]),  # two files at cosine 0 would tie and
        ],  # the tie breaks on path (170's law), which is not what this test is watching
        [row("C:/docs/far.md"), row("C:/docs/mid.md"), row("C:/docs/near.md")],
        query_vector=[2.0, 0.0, 0.0, 0.0],  # not unit: the module normalizes, once, here
    )
    assert [n.path for n in result.nodes] == ["C:/docs/near.md", "C:/docs/mid.md", "C:/docs/far.md"]
    assert result.search_files == 3
    assert result.search_best == pytest.approx(1.0)
    assert result.layout == "pca"


def test_a_query_makes_the_cap_cut_the_least_relevant_tail() -> None:
    """While a search is on, `truncated` means "the ranking had more, the least relevant
    were cut" — the head is the closest, not the newest. The three closest vectors are
    deliberately placed in DIFFERENT directions so no projection accident can fake order."""
    result = build_map(
        [
            point("C:/docs/newest-unrelated.md", [0, 0, 0, 1]),
            point("C:/docs/middle.md", [0, 1, 0, 0]),
            point("C:/docs/oldest-closest.md", [1, 0, 0, 0]),
            point("C:/docs/second.md", [1, 0.3, 0, 0]),
        ],
        [
            row("C:/docs/newest-unrelated.md"),
            row("C:/docs/middle.md"),
            row("C:/docs/oldest-closest.md"),
            row("C:/docs/second.md"),
        ],
        max_nodes=2,
        query_vector=[1.0, 0.05, 0.0, 0.0],
    )
    assert [n.path for n in result.nodes] == ["C:/docs/oldest-closest.md", "C:/docs/second.md"]
    assert result.truncated is True
    assert result.search_files == 4
    assert result.points == 4


def test_the_query_cosine_is_clamped_where_it_is_born_too() -> None:
    """ADR-172's law, one door over: the search cosine is a cosine, and float may not claim
    one above 1. The twin float32 payload shape (the exact 172 magnitudes) is also the
    query — the raw unit dot overshoots, and `search_best` must land AT 1.0, because
    `events.DocumentsMapFrame.search_best` will carry `le=1.0` stating the theorem."""
    twin = [float(v) for v in (np.arange(1, 769) * 0.1).astype(np.float32)]
    unit = np.array(twin) / np.linalg.norm(np.array(twin))
    assert float(unit @ unit) > 1.0, "the 172 fixture stopped overshooting — retire loudly"
    result = build_map(
        [point("C:/docs/one.md", twin), point("C:/docs/two.md", twin)],
        [row("C:/docs/one.md"), row("C:/docs/two.md")],
        query_vector=twin,
    )
    assert result.search_best is not None
    assert result.search_best <= 1.0
    assert result.search_best == 1.0


def test_a_path_without_a_row_is_not_ranked_and_says_how_much_was() -> None:
    """The corpus law of 166/167 survives the search untouched: a ghost path (points, no
    row) may be closest of all and still not be a ball — and `search_files` counts the
    files the ranking could actually PLOT, so the receipt never counts ghosts."""
    result = build_map(
        [
            point("C:/docs/ghost.md", [1, 0, 0, 0]),
            point("C:/docs/real.md", [0, 1, 0, 0]),
        ],
        [row("C:/docs/real.md")],
        query_vector=[1.0, 0.0, 0.0, 0.0],
    )
    assert [n.path for n in result.nodes] == ["C:/docs/real.md"]
    assert result.search_files == 1
    assert result.points == 2


def test_the_persons_cosine_floor_cuts_the_plotted_set_and_says_kept() -> None:
    """ADR-178: the bottom line must ANSWER the filter. The person types the floor — 174's
    no-floor law was never about refusing a cutoff, it was about refusing OURS — and a
    searched map then plots only files at or above it, `search_kept` counting what cleared
    BEFORE the cap touched the tail. The four cosines below (1.0, ~0.707, ~0.447, 0.0) straddle
    a 0.5 floor exactly one on each side, so the cut is arithmetic this test can name."""
    result = build_map(
        [
            point("C:/docs/near.md", [1, 0, 0, 0]),  # cosine 1.0
            point("C:/docs/mid.md", [1, 1, 0, 0]),  # cosine ~0.707
            point("C:/docs/far.md", [1, 2, 0, 0]),  # cosine ~0.447
            point("C:/docs/none.md", [0, 1, 0, 0]),  # cosine 0.0
        ],
        [
            row("C:/docs/near.md"),
            row("C:/docs/mid.md"),
            row("C:/docs/far.md"),
            row("C:/docs/none.md"),
        ],
        query_vector=[1.0, 0.0, 0.0, 0.0],
        min_cosine=0.5,
    )
    assert [n.path for n in result.nodes] == ["C:/docs/near.md", "C:/docs/mid.md"]
    assert result.search_kept == 2
    assert result.min_cosine == 0.5  # the echo: a floor APPLIED, and which one
    assert result.search_files == 4  # the ranking still COVERED everything
    assert result.truncated is False  # the floor cut; the cap never bit


def test_the_floor_is_inclusive_at_its_own_number() -> None:
    """`>=`, pinned at a boundary the floats place exactly: orthogonal vectors answer a
    cosine of 0.0 and a floor of 0.0 KEEPS them, while the one file at -1.0 goes. The
    boundary case is where a `>` typo lives, and the house does not leave those to prose."""
    result = build_map(
        [
            point("C:/docs/near.md", [1, 0, 0, 0]),  # cosine 1.0
            point("C:/docs/zero.md", [0, 1, 0, 0]),  # cosine EXACTLY 0.0 — the boundary
            point("C:/docs/anti.md", [-1, 0, 0, 0]),  # cosine -1.0 — below any 0 floor
        ],
        [row("C:/docs/near.md"), row("C:/docs/zero.md"), row("C:/docs/anti.md")],
        query_vector=[1.0, 0.0, 0.0, 0.0],
        min_cosine=0.0,
    )
    assert [n.path for n in result.nodes] == ["C:/docs/near.md", "C:/docs/zero.md"]
    assert result.search_kept == 2
    assert result.min_cosine == 0.0


def test_a_floor_above_every_cosine_answers_an_empty_map_not_an_error() -> None:
    """A floor nobody clears is an ANSWER: zero balls, and the receipts still standing —
    the keywords covered, the best cosine seen, the kept count at zero, the floor echoed.
    The panel turns this posture into its own sentence; the math must give it the numbers
    to say it with (176's "a cancelling centroid is an answer, not an error", aimed at
    the filter the person chose)."""
    result = build_map(
        [
            point("C:/docs/mid.md", [1, 1, 0, 0]),
            point("C:/docs/far.md", [1, 2, 0, 0]),
            point("C:/docs/none.md", [0, 1, 0, 0]),
        ],
        [row("C:/docs/mid.md"), row("C:/docs/far.md"), row("C:/docs/none.md")],
        query_vector=[1.0, 0.0, 0.0, 0.0],
        min_cosine=0.9,
    )
    assert result.nodes == ()
    assert result.search_kept == 0
    assert result.search_files == 3
    assert result.search_best == pytest.approx(1.0 / math.sqrt(2.0))
    assert result.min_cosine == 0.9
    assert result.truncated is False


def test_a_floor_without_a_ranking_is_inert_and_says_so() -> None:
    """The floor means "at or above the search cosine" — with no ranking there IS no such
    number, so it changes nothing and, crucially, ECHOES nothing: the frame answers
    ``min_cosine=None``/``search_kept=None`` and the panel's floor clause stays silent
    instead of claiming a cut that never ran. The broken-width query (a failed embed,
    174's rule) is the same inert path: the ``q_hat`` discriminator governs the floor
    exactly as it governs the ordering and the 176 colour grade."""
    untouched = build_map(
        [point("C:/docs/far.md", [1, 2, 0, 0]), point("C:/docs/near.md", [1, 0, 0, 0])],
        [row("C:/docs/far.md"), row("C:/docs/near.md")],
        min_cosine=0.5,
    )
    assert [n.path for n in untouched.nodes] == ["C:/docs/far.md", "C:/docs/near.md"]
    assert untouched.min_cosine is None and untouched.search_kept is None
    assert untouched.search_files is None

    broken_width = build_map(
        [point("C:/docs/far.md", [1, 2, 0, 0]), point("C:/docs/near.md", [1, 0, 0, 0])],
        [row("C:/docs/far.md"), row("C:/docs/near.md")],
        query_vector=[1.0, 0.0, 0.0, 0.0, 0.0],  # one axis too many: ranks nothing (174)
        min_cosine=0.5,
    )
    assert [n.path for n in broken_width.nodes] == ["C:/docs/far.md", "C:/docs/near.md"]
    assert broken_width.min_cosine is None and broken_width.search_kept is None
    # (B6, 2026-11-12 audit) The OTHER receipts of the same lie: at HEAD, a query vector
    # that arrived broken still set ``search_files`` - the panel printed "search ranked N
    # files" beside a frame no query had ordered or graded. A ranking that never ran
    # receipts nothing. The all-zero vector is the same path through the gate.
    assert broken_width.search_files is None and broken_width.search_best is None
    zero_query = build_map(
        [point("C:/docs/far.md", [1, 2, 0, 0]), point("C:/docs/near.md", [1, 0, 0, 0])],
        [row("C:/docs/far.md"), row("C:/docs/near.md")],
        query_vector=[0.0, 0.0, 0.0, 0.0],  # no direction: ranks nothing either
    )
    assert zero_query.search_files is None and zero_query.search_best is None
    assert zero_query.search_kept is None


def test_the_floor_counts_before_the_cap_so_the_two_cuts_name_each_other_apart() -> None:
    """Two cuts, two numbers: the floor kept four of six, the cap drew three of those four,
    and the frame says BOTH — ``search_kept`` is the floor's receipt, ``truncated`` the
    cap's. Without kept the sentence could not tell "your floor held the line at four" from
    "your cap drew three of everything": the person asked for the count to answer the
    filter, and the receipts are what make the count honest rather than merely smaller."""
    result = build_map(
        [
            point("C:/docs/a.md", [1, 0, 0, 0]),  # cos 1.0
            point("C:/docs/b.md", [1, 0.5, 0, 0]),  # cos ~0.894
            point("C:/docs/c.md", [1, 1, 0, 0]),  # cos ~0.707
            point("C:/docs/d.md", [1, 1.5, 0, 0]),  # cos ~0.555
            point("C:/docs/e.md", [1, 2, 0, 0]),  # cos ~0.447 — below the 0.5 floor
            point("C:/docs/f.md", [0, 1, 0, 0]),  # cos 0.0 — below it
        ],
        [row(f"C:/docs/{name}.md") for name in "abcdef"],
        max_nodes=3,
        query_vector=[1.0, 0.0, 0.0, 0.0],
        min_cosine=0.5,
    )
    assert [n.path for n in result.nodes] == ["C:/docs/a.md", "C:/docs/b.md", "C:/docs/c.md"]
    assert result.search_kept == 4
    assert result.truncated is True
    assert result.search_files == 6


def test_tiny_clouds_fall_back_to_pca_and_the_frame_says_which_layout_ran() -> None:
    """A neighbour layout has no neighbourhood at n < 4 — t-SNE's perplexity and UMAP's
    n_neighbors both degenerate. The map draws PCA and the frame's `layout` echo says so:
    the person asked for a layout and the frame answers which one actually ran, because a
    panel that silently draws something else is the lie this row's whole receipt law
    exists to refuse. No import happens at this size — a build without the layout extras
    answers this posture too."""
    points = [point(f"C:/docs/s{i}.md", v) for i, v in enumerate([[1, 0], [0, 1], [1, 1]])]
    rows = [row(f"C:/docs/s{i}.md") for i in range(3)]
    for asked in ("tsne", "umap", "galaxies"):
        result = build_map(points, rows, layout=asked)
        assert result.layout == "pca"
        assert all(math.isfinite(length(n)) for n in result.nodes)
    # `galaxies` clears the same gate from BOTH sides (ADR-180): below it there is no
    # neighbourhood to cluster AND no embedding to place, so the name simply reaches the
    # plain layout path — which knows no "galaxies" branch — and the echo says PCA drew.
    # No import happens at this size: not the cargo's, not the partition's.
    # And the echo answers for the asked-for-and-served case too:
    assert build_map(points, rows, layout="pca").layout == "pca"


@pytest.mark.timeout(240)  # umap-learn's first call compiles numba through llvmlite —
# this machine spent the global 30 s budget INSIDE that JIT on 2026-11-11 and the test
# was not slow geometry. The extension is the measured cold-compile cost of the door,
# named here because a timeout that silently kills a real witness is worse than a slow
# one; every later umap call in the process is warm and fast.
def test_the_alternative_layouts_keep_families_apart_and_determinism() -> None:
    """The point of the dropdown: two real families must read as two neighbourhoods under
    t-SNE and UMAP too — pinned as DISTANCES, never coordinates (the projection law of
    this file survives the layout swap, by design, exactly as map.py's docstring promised
    when 170 banked this seam). And a fixed seed means the same cloud draws the same map
    twice, the determinism the cap and the probe both lean on."""
    pytest.importorskip("sklearn")
    umap = pytest.importorskip("umap")
    del umap  # the skip is the point; build_map imports lazily at its own door
    families = {
        "C:/docs/fam1.md": [1.0, 0.1, 0.0, 0.0],
        "C:/docs/fam1b.md": [1.0, 0.15, 0.05, 0.0],
        "C:/docs/fam1c.md": [1.0, 0.05, 0.1, 0.0],
        "C:/docs/fam1d.md": [1.0, 0.12, -0.04, 0.03],
        "C:/docs/fam2.md": [0.0, 0.0, 1.0, 0.1],
        "C:/docs/fam2b.md": [0.0, 0.05, 1.0, 0.0],
        "C:/docs/fam2c.md": [0.0, -0.05, 1.0, 0.04],
        "C:/docs/fam2d.md": [0.02, 0.0, 1.0, -0.03],
    }
    for layout in ("tsne", "umap"):
        result = build_map(
            [point(p, v) for p, v in families.items()],
            [row(p) for p in families],
            layout=layout,
        )
        assert result.layout == layout
        same = apart(result, "C:/docs/fam1.md", "C:/docs/fam1b.md")
        cross = apart(result, "C:/docs/fam1.md", "C:/docs/fam2.md")
        assert same < cross, f"{layout}: family members must sit nearer than the other family"
        again = build_map(
            [point(p, v) for p, v in families.items()],
            [row(p) for p in families],
            layout=layout,
        )
        assert apart(again, "C:/docs/fam1.md", "C:/docs/fam2.md") == pytest.approx(cross)
        # The unit-ball law is layout-blind: every ball sits inside the ball the camera fits.
        for node in result.nodes:
            assert length(node) <= 1.0 + 1e-9


def test_the_links_do_not_move_when_the_layout_does() -> None:
    """Links come from the file cosines, not from the coordinates — so switching PCA to
    t-SNE repaints the seats and changes NO line between them. If this test ever reddens,
    one of the two computations quietly grew a dependency on the other, and the tooltip's
    "nearest at 0.87" would stop meaning the same sentence as the drawn line."""
    pytest.importorskip("sklearn")
    points = [
        point("C:/docs/a.md", [1, 0.1, 0, 0]),
        point("C:/docs/b.md", [1, 0.2, 0, 0]),
        point("C:/docs/c.md", [0, 0, 1, 0]),
        point("C:/docs/d.md", [0, 0, 0, 1]),
    ]
    rows = [row(f"C:/docs/{n}.md") for n in "abcd"]
    neighbours: dict[str, list[str]] = {}
    for layout in ("pca", "tsne"):
        result = build_map(points, rows, layout=layout)
        assert set(neighbour_of(result, "C:/docs/a.md")) == {"C:/docs/b.md"}
        neighbours[layout] = neighbour_of(result, "C:/docs/c.md")
    assert neighbours["pca"] == neighbours["tsne"]


@pytest.mark.parametrize(
    ("layout", "doors"),
    [
        # The tsne door closes BOTH names: an earlier test in this worker imported the real
        # `sklearn.manifold`, and `from sklearn.manifold import TSNE` is answered straight
        # from that cached submodule — closing only the parent would be a fake that never
        # actually shuts the door the import statement dials.
        ("tsne", ("sklearn", "sklearn.manifold")),
        ("umap", ("umap",)),
        # ADR-180: `galaxies` IS that door underneath — a UMAP pass over the full set plus
        # the placement — so a build without umap refuses THIS ask with the same
        # ImportError the service turns into a sentence naming 'galaxies'. The partition
        # runs first (sklearn stays open here) and clears its own gate: 4 files are
        # plottable, the partition answers all-noise, and the galaxies branch is ENTERED —
        # the door it dials is umap's, exactly the posture the service test names.
        ("galaxies", ("umap",)),
    ],
)
def test_a_build_without_the_layout_cargo_answers_importerror_for_the_service_to_name(
    layout: str, doors: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pure-math tier's half of the missing-extra posture: ``ImportError`` travels up
    UNCONVERTED, because the sentence that names the install door belongs to the service
    (which knows the extra's name and path) and a fallback-to-PCA HERE would be the map
    silently answering a different question than the dropdown asked.

    ``sys.modules`` carrying ``None`` under the module name is the honest fake of an absent
    distribution — ``import sklearn`` / ``from sklearn.manifold import TSNE`` both raise
    ``ImportError`` at that door — and it works even when an earlier test in this worker
    already imported the real module, because monkeypatch restores the entry after.
    ``NEIGHBOUR_MIN`` is cleared here on purpose: below it the answer is the PCA ECHO, not
    this door, and the echo test above already pins that branch. FIVE clouds, not four —
    ADR-180 earned this: ``galaxies`` opens its umap door only over a cloud where the
    PARTITION ran, and HDBSCAN refuses fewer rows than its own ``min_samples`` with a
    ``ValueError`` the module's broad except honestly answers as "no partition" (measured
    2026-11-12: ``min_samples (5) must be at most the number of samples in X (4)``). The
    fifth row reaches the partition's gate without moving what tsne/umap dial."""
    for door in doors:
        monkeypatch.setitem(sys.modules, door, None)
    points = [
        point("C:/docs/a.md", [1, 0.1, 0, 0]),
        point("C:/docs/b.md", [1, 0.2, 0, 0]),
        point("C:/docs/c.md", [0, 0, 1, 0]),
        point("C:/docs/d.md", [0, 0, 0, 1]),
        point("C:/docs/e.md", [1, 1.4, 0, 0]),
    ]
    rows = [row(f"C:/docs/{n}.md") for n in "abcde"]
    with pytest.raises(ImportError):
        build_map(points, rows, layout=layout)


def test_points_at_a_different_width_are_skipped_not_blindly_stacked() -> None:
    """A point whose vector is wider than the collection's is broken data, not a file to
    plot on top of the others: it never reaches the stack (which would have raised), its
    row therefore draws nothing, and the receipt still counts it. The FIRST non-empty
    point sets the width — which is why the good point comes first here: pinning that the
    odd one is the one dropped, not the one kept."""
    result = build_map(
        [
            point("C:/docs/good.md", [1, 0, 0]),
            point("C:/docs/wide.md", [1, 0, 0, 0]),
            point("C:/docs/empty.md", []),
        ],
        [row("C:/docs/good.md"), row("C:/docs/wide.md"), row("C:/docs/empty.md")],
    )
    assert [n.path for n in result.nodes] == ["C:/docs/good.md"]
    assert result.points == 3


# ------------------------------------------------- ADR-176: one measured distance per ball


def test_the_centre_of_this_drawing_grades_the_balls_purple_to_red() -> None:
    """The person's ask: "the color of the balls to be related to their semantic distance
    … a color grade from nearest to farest". One number per node, born beside the links:
    ``distance = 1 - cosine`` against the **centroid of the DRAWN units** — the centre of
    this drawing, not of some other drawing's. Two claims, each on its own fixture. The
    arithmetic, pinned EXACT (not a band): two orthogonal files sit at exactly 1 - 1/√2
    from the centre their own pair defines (0.29289) — the only cloud whose centre is
    hand-computable to the gram. The GRADE, on a cloud with a near pair and an
    off-subject file: the off-subject ball sits farther from that centre than the pair
    does — the ordering the gradient draws, at the tier with no doors. (The feasibility
    probe measured the real corpus: spread 0.069→0.243, |r| = 0.257 between drawn radius
    and true distance — which is exactly why the number is born HERE, from the vectors,
    and never computed client-side from the coordinates.)"""
    pair = build_map(
        [point("C:/docs/east.md", [1, 0, 0]), point("C:/docs/north.md", [0, 1, 0])],
        [row("C:/docs/east.md"), row("C:/docs/north.md")],
    )
    for node in pair.nodes:
        assert node.distance == pytest.approx(1.0 - 1.0 / math.sqrt(2.0))

    cloud = build_map(
        [
            point("C:/docs/a.md", [1, 0.1, 0, 0]),
            point("C:/docs/b.md", [1, 0.2, 0, 0]),  # near a
            point("C:/docs/off.md", [0, 0, 1, 0]),  # off-subject
        ],
        [row(f"C:/docs/{n}.md") for n in ("a", "b", "off")],
    )
    by_path = {n.path: n for n in cloud.nodes}
    assert by_path["C:/docs/off.md"].distance > by_path["C:/docs/a.md"].distance
    assert by_path["C:/docs/off.md"].distance > by_path["C:/docs/b.md"].distance
    for node in cloud.nodes:
        assert 0.0 <= node.distance <= 2.0  # events' validator restates this bound


def test_the_centre_moves_with_the_drawing_and_says_so_in_its_own_numbers() -> None:
    """The legend words say "centre of this drawing" because the centroid is the mean of
    the DRAWN units: cap the cloud to the near pair and the centre moves to them, so the
    same file's distance shrinks. Pinning the shift is what keeps the sentence honest —
    if the centroid were computed over the whole corpus before the cap, the frame would
    print a range from a drawing nobody saw."""
    points = [
        point("C:/docs/f0.md", [1, 0.05, 0, 0]),
        point("C:/docs/f1.md", [1, 0.1, 0, 0]),
        point("C:/docs/far.md", [0, 0, 1, 0]),
    ]
    rows = [row(f"C:/docs/{n}.md") for n in ("f0", "f1", "far")]
    wide = build_map(points, rows)
    cut = build_map(points, rows, max_nodes=2)  # store order keeps the head: f0, f1
    assert [n.path for n in cut.nodes] == ["C:/docs/f0.md", "C:/docs/f1.md"]
    d_wide = next(n.distance for n in wide.nodes if n.path == "C:/docs/f0.md")
    d_cut = next(n.distance for n in cut.nodes if n.path == "C:/docs/f0.md")
    assert d_cut < d_wide - 1e-6, (
        "the centre did not move with the cap — the printed range would belong to a "
        "different drawing than the balls"
    )


def test_a_searched_map_colours_by_distance_to_the_query_not_to_the_centre() -> None:
    """While the 174 ranking ran, the grade IS relevance: distance = 1 - the same cosine
    the rank already computed against the query, reused at the ball. The relationship to
    the frame's own receipt is exact — the closest ball's distance is ``1 - search_best``
    to the float — so the legend's low end and the panel's best-cosine sentence can never
    tell two different stories about one search."""
    result = build_map(
        [
            point("C:/docs/near.md", [1, 0, 0, 0]),
            point("C:/docs/mid.md", [0.2, 1, 0, 0]),
            point("C:/docs/far.md", [0, 0, 1, 0]),
        ],
        [row(f"C:/docs/{n}.md") for n in ("near", "mid", "far")],
        query_vector=[1.0, 0.0, 0.0, 0.0],
    )
    by_path = {n.path: n for n in result.nodes}
    assert by_path["C:/docs/near.md"].distance == pytest.approx(0.0, abs=1e-9)
    assert (
        by_path["C:/docs/near.md"].distance
        < by_path["C:/docs/mid.md"].distance
        < by_path["C:/docs/far.md"].distance
    )
    assert result.search_best is not None
    assert by_path[result.nodes[0].path].distance == pytest.approx(1.0 - result.search_best)


def test_a_distance_that_floats_undershoots_zero_is_reported_at_zero_not_below_it() -> None:
    """ADR-172's law aimed at the new number: the query-cosine of a twin float32 file
    against that same twin as the query overshoots 1 (the fixture asserts the raw dot is
    > 1.0 before asking anything, exactly as 172's does), so ``1 - cosine`` WOULD answer
    -2.2e-16 — and ``events.DocumentsMapNode``'s ``ge=0.0``, which states that distance
    cannot be negative, would fault the whole frame exactly as ``le=1.0`` faulted 172's
    map. The clamp belongs where the cosine is born; the validator stays the receipt."""
    twin = [float(v) for v in (np.arange(1, 769) * 0.1).astype(np.float32)]
    unit = np.array(twin) / np.linalg.norm(np.array(twin))
    assert float(unit @ unit) > 1.0, "the 172 fixture stopped overshooting — retire loudly"
    result = build_map(
        [point("C:/docs/one.md", twin), point("C:/docs/two.md", twin)],
        [row("C:/docs/one.md"), row("C:/docs/two.md")],
        query_vector=twin,
    )
    for node in result.nodes:
        assert node.distance == 0.0, (
            f"a twin against its own query answered distance {node.distance!r} — the "
            "validator's ge=0.0 will fault the frame at maximus.log's next map press"
        )


def test_degenerate_centres_answer_one_colour_not_an_error() -> None:
    """Two postures where a centre has no direction, each an ANSWER the panel can draw:
    a single file IS its own centre (distance 0, one ball one colour); a pair of exact
    opposites has a centroid that cancels to zero norm — no direction to measure against,
    so every ball is at the same distance (0.0), the printed range comes back uniform,
    and the gradient is one colour: the honest drawing of "this cloud has no centre"."""
    solo = build_map([point("C:/docs/only.md", [1, 2, 3])], [row("C:/docs/only.md")])
    assert solo.nodes[0].distance == 0.0
    opposed = build_map(
        [point("C:/docs/east.md", [1, 0, 0]), point("C:/docs/west.md", [-1, 0, 0])],
        [row("C:/docs/east.md"), row("C:/docs/west.md")],
    )
    distances = [n.distance for n in opposed.nodes]
    assert distances == [0.0, 0.0]


# ------------------------------------------------- ADR-180: communities, hues, galaxies


def galaxy_fixture() -> tuple[list[CorpusPoint], list[MapRow]]:
    """The smallest shape HDBSCAN's OWN minimum can call a community, with a star no
    family claims beside it: a family of six and a family of five — sizes deliberately
    UNEQUAL so "ids canonicalised by size" cannot pass as "ids by insertion accident" —
    plus one file at cosine ~0 to both, which is noise by arithmetic, not by luck.
    The jitter is written, not drawn: this tier is the deterministic one."""
    points_by_path: dict[str, list[float]] = {}
    for index in range(6):
        points_by_path[f"C:/docs/a{index}.md"] = [1.0, 0.02 + 0.01 * index, 0.0, 0.0]
    for index in range(5):
        points_by_path[f"C:/docs/b{index}.md"] = [0.0, 1.0, 0.02 + 0.012 * index, 0.0]
    points_by_path["C:/docs/lonely.md"] = [0.0, 0.0, 1.0, 0.0]
    return (
        [point(path, vector) for path, vector in points_by_path.items()],
        [row(path) for path in points_by_path],
    )


def community_of(result: CorpusMap) -> dict[str, int]:
    return {n.path: n.community for n in result.nodes}


def test_the_partition_groups_the_corpus_by_size_and_the_noise_rides_as_minus_one() -> None:
    """The galaxy ask's foundation at the tier with no doors: the community integers are
    a corpus FACT — ``0`` is the LARGEST family (six here), ``1`` the next (five), and the
    file no family claims is ``-1``, a first-class field star, not an error. The frame
    counts both receipts beside the claim (2 communities, 1 noise), and PCA still drew —
    the partition is a property of the corpus, not a posture of the layout."""
    points, rows = galaxy_fixture()
    result = build_map(points, rows)
    assert result.community_count == 2 and result.noise_count == 1
    ids = community_of(result)
    assert all(ids[f"C:/docs/a{i}.md"] == 0 for i in range(6)), (
        "the six-strong family is community 0 — by SIZE, the ID-stability law the "
        "palette hangs on, not by the accident of store order"
    )
    assert all(ids[f"C:/docs/b{i}.md"] == 1 for i in range(5))
    assert ids["C:/docs/lonely.md"] == -1, "the field star rides -1, counted not hidden"


def test_a_cloud_below_the_gate_gets_no_partition_and_says_nothing_about_galaxies() -> None:
    """174's neighbourhood gate governs the partition too: three files have no density to
    cluster, so the receipts stay ABSENT (not 0/3 — the partition never looked) and every
    node is a field star. The panel reads absence as "could not be grouped", and 0 as
    "grouped, found none": the wire keeps those postures apart, and the math creates the
    difference here."""
    points = [point(f"C:/docs/s{i}.md", v) for i, v in enumerate([[1, 0], [0, 1], [1, 1]])]
    rows = [row(f"C:/docs/s{i}.md") for i in range(3)]
    result = build_map(points, rows)
    assert result.community_count is None and result.noise_count is None
    assert all(n.community == -1 for n in result.nodes)


def test_membership_cannot_flicker_under_the_cap_the_floor_or_a_search() -> None:
    """THE ADR-180 law, pinned at the only tier that can pin it cheaply: the partition
    runs over the FULL plottable set BEFORE the rank, the person's floor and the cap
    touch anything, so the same file answers the same community to every ask however the
    drawing is cut — and the frame's receipts stay the CORPUS counts, never the drawn
    subset's. Three cuts, one truth: cap to four (all family A), floor 0.5 under a query
    aimed at family B (only B survives), and the ids ride unchanged."""
    points, rows = galaxy_fixture()
    full = build_map(points, rows)
    baseline = community_of(full)

    capped = build_map(points, rows, max_nodes=4)
    assert [n.path for n in capped.nodes] == [f"C:/docs/a{i}.md" for i in range(4)]
    assert community_of(capped) == {path: baseline[path] for path in community_of(capped)}
    assert (capped.community_count, capped.noise_count) == (2, 1), (
        "the receipts count the corpus, not the four balls on screen — moving the cap "
        "moves no galaxy"
    )

    floored = build_map(points, rows, query_vector=[0.0, 1.0, 0.0, 0.0], min_cosine=0.5)
    assert [n.path for n in floored.nodes] == [f"C:/docs/b{i}.md" for i in range(5)]
    assert community_of(floored) == {path: baseline[path] for path in community_of(floored)}
    assert (floored.community_count, floored.noise_count) == (2, 1), (
        "the floor narrowed the DRAWN set; the partition saw the whole corpus and says so"
    )


def test_a_searched_ask_and_a_plain_ask_answer_the_same_galaxies() -> None:
    """The corollary 174's paging widened for the RANKING now needs for the PARTITION: the
    community ids are a corpus fact, so whether keywords rode makes NO difference to them —
    same points in, same ids and same two receipts out, ordering aside. Written after the
    service seam was fixed (the live window had been feeding the partition DIFFERENT row
    sets per posture — see ROADMAP's ADR-180 row), and recorded honestly as law-pinning
    insurance at this tier, not as the fail-first witness: the red lived one layer up."""
    points, rows = galaxy_fixture()
    plain = build_map(points, rows)
    asked = build_map(points, rows, query_vector=[0.0, 1.0, 0.0, 0.0])
    assert (plain.community_count, plain.noise_count) == (2, 1)
    assert (asked.community_count, asked.noise_count) == (2, 1), (
        "keywords narrow the DRAWN order, never the partition's input or receipts"
    )
    assert community_of(asked) == community_of(plain), (
        "the same file answers the same community to a ranked ask and a plain one — "
        "the palette hangs on exactly this stability"
    )


def test_a_floor_that_keeps_zero_still_answers_the_galaxies_it_was_asked_about() -> None:
    """ADR-181's live find, at the tier that can name it: with the panel's box now OPENING
    at the person's 0.55, any search ranking below it lands the EMPTY posture — and at HEAD
    that posture's early exit returned a frame WITHOUT ``community_count``/``noise_count``
    (the partition block sat below the exit, 180's "never pay for HDBSCAN" shortcut). The
    live tier caught it as the house's one red: the same collection answered ``33`` un-
    searched and ``""`` searched — the corpus-fact law of this very section, flickering by
    posture. The receipts describe the CORPUS, not the drawing; a floor that kept nothing
    draws nothing and says NOTHING about the cut, never about the galaxies. HDBSCAN cost
    is the cache's to pay ONCE per collection truth, not the law's to break."""
    points, rows = galaxy_fixture()
    result = build_map(
        points,
        rows,
        query_vector=[0.0, 0.0, 0.0, 1.0],  # the unused fourth axis: orthogonal to ALL
        # 12 fixture vectors, so every cosine lands at 0.0 and 0.99 clears nothing.
        # (Take 1 of this test aimed at family B instead and reddened on MY arithmetic,
        # never reaching the receipts assert: B's jitter is ~0.02, so its cosines against
        # B sit at ~0.998+, ABOVE the 0.99 floor — five nodes drew, `nodes == ()` tripped,
        # the instrument's hand again. The receipts red was then proven separately, with
        # the early exit briefly restored: `(None, None) == (2, 1)` faulted at exactly the
        # live flicker shape. 180's law — a red is a fact only at the assert it reached.)
        min_cosine=0.99,
    )
    assert result.nodes == (), "the floor kept zero — this IS the empty posture"
    assert result.search_kept == 0 and result.min_cosine == 0.99
    assert (result.community_count, result.noise_count) == (2, 1), (
        "the partition saw the whole corpus and RECEIPTS IT — the early exit may draw "
        "nothing, it may not un-know the galaxies"
    )


def test_springs_on_a_heavily_connected_pair_move_the_sky_without_blowing_it_up() -> None:
    """The spring law's own regime — a fail-first witness the acceptance screenshot
    handed the row (2026-11-12: the expanded galaxies frame of the real 522-point
    collection drew ONE dot; scratch/adr180-collapse.py reproduced it synthetically and
    scratch/adr180-spring.py measured the weight matrix — at 18 bodies and 98 live springs
    the pass overflowed to NaN coordinates outright). Two EIGHT-strong families at mean
    cross-cosine 0.5: every cross pair clears ``SIM_FLOOR``, so the raw spring constant is
    64 — and the raw-count spring's per-iteration relative growth is ``|1 - 2*0.02*64| =
    1.56 > 1`` (both bodies move, hence the 2): the pair runs to 3.4e39 apart in 200
    iterations (measured, not reasoned) and the unit-ball normalization then divides
    every member's spread by that runaway — crushed stars, one overlapping point per
    galaxy, no NaN to fault. The galaxy fixture never caught this because its families
    sit at cosine ~0 — zero pairs, zero weight, the spring term NEVER RAN in any earlier
    test. Pinned here: finite coordinates, the unit ball kept, the communities placed
    APART (springs pull toward touching, they do not smear), and a member-spread floor —
    the clause that reddened pre-fix at 1.11e-16."""
    pytest.importorskip("sklearn")
    pytest.importorskip("umap")

    def cluster(centre: list[float], n: int) -> list[list[float]]:
        base = np.asarray(centre, dtype=float)
        base = base / np.linalg.norm(base)
        out: list[list[float]] = []
        for i in range(n):
            # Deterministic small jitter, written not drawn — same law as galaxy_fixture.
            jitter = np.zeros(4)
            jitter[i % 4] = 0.02 + 0.01 * i
            v = base + jitter
            out.append([float(x) for x in v / np.linalg.norm(v)])
        return out

    # cos(centre_a, centre_b) = 0.5 exactly: b = 0.5*a + sqrt(0.75)*orthogonal.
    vectors: dict[str, list[float]] = {}
    for i, v in enumerate(cluster([1.0, 0.0, 0.0, 0.0], 8)):
        vectors[f"C:/docs/p{i}.md"] = v
    for i, v in enumerate(cluster([0.5, 0.8660254037844386, 0.0, 0.0], 8)):
        vectors[f"C:/docs/q{i}.md"] = v
    points = [point(path, vector) for path, vector in vectors.items()]
    rows = [row(path) for path in vectors]

    sky = build_map(points, rows, layout="galaxies")
    assert sky.layout == "galaxies"
    assert sky.community_count == 2 and sky.noise_count == 0, (
        "two eight-strong families at cross-cosine 0.5 must partition, or the spring "
        "fixture never reaches the spring at all (non-vacuity, checked not assumed)"
    )
    for node in sky.nodes:
        assert math.isfinite(node.x) and math.isfinite(node.y) and math.isfinite(node.z), (
            f"{node.path} answered non-finite coordinates — the force pass overflowed; "
            "the WebGL scene draws nothing for NaN and the screenshot shows one dot"
        )
        assert length(node) <= 1.0 + 1e-9
    def centre_of(stem: str):  # np here rides pytest.importorskip — untyped on purpose
        return np.mean(
            [[n.x, n.y, n.z] for n in sky.nodes if n.path.startswith(stem)], axis=0
        )

    centroid_a = centre_of("C:/docs/p")
    centroid_b = centre_of("C:/docs/q")
    apart_centres = float(np.linalg.norm(centroid_a - centroid_b))
    assert apart_centres > 0.2, (
        f"the two bodies are {apart_centres:.4f} apart — a diverged or smeared sky puts "
        "them at zero; the ask is galaxies PLACED APART"
    )
    intra = [
        float(np.linalg.norm(np.asarray([n.x, n.y, n.z]) - centroid_a))
        for n in sky.nodes
        if n.path.startswith("C:/docs/p")
    ]
    assert max(intra) < apart_centres, (
        "members stay nearer their own centre than the other galaxy is — rigid bodies, "
        "the springs pull BODIES not members"
    )
    assert max(intra) > 0.05, (
        f"a galaxy's eight stars spread {max(intra):.2e} — crushed to one point. This is "
        "the clause THAT REDDENED pre-fix: the diverged pair never NaNed, it ran to "
        "3.4e39 and the unit-ball normalization then divided every member spread to ~0 "
        "— two overlapping points, not two galaxies (the screenshot's single dot)"
    )

def test_a_sky_of_many_galaxies_keeps_every_body_a_body() -> None:
    """The regime the live window actually showed — dozens of bodies, not 2, and springs
    on nearly every pair. The measured red lived here first
    (scratch/adr180-spring.py, 2026-11-12: 18 bodies, 98 live springs — the force pass
    overflowed to NaN coordinates, an unrenderable sky, one dot on the screenshot).
    Pinned because a two-family test cannot see a cascade: divergence is a MANY-body
    property, and the acceptance tier paid to learn it."""
    pytest.importorskip("sklearn")
    pytest.importorskip("umap")
    # A CONE of 20 communities: every centre at cosine 0.65 of a shared axis, so every
    # community pair sits at cosine ~0.42 — above SIM_FLOOR — and the weight matrix is
    # dense (measured 18 bodies, 98 live springs, 192 pairs max: the regime the live
    # 33-galaxy collection lives in, and the shape that NaNed pre-fix).
    axis = np.asarray([1.0, 0.0, 0.0, 0.0])
    rng = np.random.default_rng(3)
    vectors = {}
    for c in range(20):
        w = rng.normal(size=4)
        w = w - float(w @ axis) * axis
        w /= np.linalg.norm(w)
        centre = 0.65 * axis + np.sqrt(1.0 - 0.65**2) * w
        for m in range(8):
            jitter = np.zeros(4)
            jitter[(c + m) % 4] = 0.02 + 0.004 * m
            v = centre + jitter
            vectors[f"C:/docs/m{c:02d}_{m}.md"] = [float(x) for x in v / np.linalg.norm(v)]
    points = [point(path, vector) for path, vector in vectors.items()]
    rows = [row(path) for path in vectors]

    sky = build_map(points, rows, layout="galaxies")
    assert sky.community_count is not None and sky.community_count >= 10, (
        f"the cone must answer a busy sky ({sky.community_count} communities) or this "
        "pins nothing — non-vacuity measured, not assumed (scratch/adr180-spring.py: 18)"
    )
    for node in sky.nodes:
        assert math.isfinite(node.x) and math.isfinite(node.y) and math.isfinite(node.z)
        assert length(node) <= 1.0 + 1e-9
    centroids: dict[int, list[list[float]]] = {}
    for node in sky.nodes:
        centroids.setdefault(node.community, []).append([node.x, node.y, node.z])
    centres = {
        c: np.mean(np.asarray(members), axis=0)
        for c, members in centroids.items()
        if c >= 0
    }
    distances = [
        float(np.linalg.norm(centres[a] - centres[b]))
        for i, a in enumerate(sorted(centres))
        for b in sorted(centres)[i + 1 :]
    ]
    assert min(distances) > 0.05, (
        "every pair of bodies separated — bodies ON one point is the collapse signature"
    )
    mean = np.mean([[n.x, n.y, n.z] for n in sky.nodes], axis=0)
    assert float(np.linalg.norm(mean)) <= 0.1, (
        f"the sky's centre sits {float(np.linalg.norm(mean)):.3f} from the origin — "
        "the camera orbits the ORIGIN, and UMAP coordinates carry no zero mean of "
        "their own (unlike PCA's): the take-4 screenshot showed a correct, bounded, "
        "fully-witnessed sky hugging the canvas' right edge — attributes all green, "
        "the screenshot lied framing — this clause pins the one translation"
    )
    assert float(np.median(distances)) > 0.1, (
        f"median body-centroid distance {float(np.median(distances)):.4f}: a sky where one "
        "exploded body steals the normalization smears every OTHER body under 0.1"
    )


def test_a_refused_partition_leaves_the_receipts_absent_and_the_galaxies_ask_echoes_pca(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The partition is best-effort — unlike a LAYOUT door, nobody asked for it by name —
    so a closed ``sklearn.cluster`` door answers SILENCE, not a sentence: receipts absent,
    every star grey, no crash. And the ``galaxies`` ask with nothing to place falls back
    exactly like a runtime refusal does: the echo names PCA, because the fallback said
    aloud is the house law and a sky of one unplaced blob is not the ask.

    ``sys.modules[None-in]`` is the honest absent-distribution fake (every rag-tier door
    uses the shape); only ``sklearn.cluster`` closes — the parent stays real, so this
    pins THE door the partition dials and not the whole of sklearn."""
    points, rows = galaxy_fixture()
    monkeypatch.setitem(sys.modules, "sklearn.cluster", None)
    plain = build_map(points, rows)
    assert plain.community_count is None and plain.noise_count is None
    assert all(n.community == -1 for n in plain.nodes)
    assert plain.layout == "pca"
    asked = build_map(points, rows, layout="galaxies")
    assert asked.layout == "pca", "no partition to place = no galaxies to draw, said by the echo"
    assert asked.community_count is None and asked.noise_count is None


@pytest.mark.timeout(120)  # the first galaxies draw rides the SAME numba JIT as the umap
# witness above (which this section runs after, warming the process); the extension is
# insurance for a worker that starts HERE, not a claim that the geometry is slow —
# measured warm cost at this corpus size is half a second (2026-11-12 probe).
def test_galaxies_places_the_families_apart_and_answers_its_own_name_twice() -> None:
    """The person's step 5 at the math tier: the layout echo says ``galaxies`` when it
    drew, the two families read as two neighbourhoods (pinned as DISTANCES — the
    projection law of this file survives the new layout by design), every ball keeps its
    place inside the unit ball the camera fits, and the same corpus answers the same sky
    twice (the seeded-pass determinism — cache hit or recompute, one answer)."""
    pytest.importorskip("sklearn")
    pytest.importorskip("umap")
    points, rows = galaxy_fixture()
    result = build_map(points, rows, layout="galaxies")
    assert result.layout == "galaxies"
    assert result.community_count == 2 and result.noise_count == 1
    for node in result.nodes:
        assert length(node) <= 1.0 + 1e-9
    same = apart(result, "C:/docs/a0.md", "C:/docs/a3.md")
    cross = apart(result, "C:/docs/a0.md", "C:/docs/b0.md")
    assert same < cross, "family members sit nearer than the other family — the ask itself"
    again = build_map(points, rows, layout="galaxies")
    assert apart(again, "C:/docs/a0.md", "C:/docs/b0.md") == pytest.approx(cross)


def test_in_the_galaxy_posture_no_line_crosses_a_galaxy_and_zero_is_a_statement() -> None:
    """The link law the person chose ("in-cluster links only"), pinned NON-VACUOUS from
    both sides with the same six files: three twins and three near-twins at cosine 0.9 —
    under PCA every pair links (in-group at 1.0, ACROSS groups at 0.9, all above the
    floor), while the same cloud in the galaxy posture wears NO line at all: each trio is
    below ``COMMUNITY_MIN_SIZE``, so the honest partition is ZERO communities and six
    field stars — and field stars wear no web, because a web is a community fact. The
    receipts land as numbers, not as absence: ``0`` communities is a covered statement
    about THIS corpus, distinct from the shrug of a partition that never ran."""
    vectors = {
        "C:/docs/t0.md": [1.0, 0.0, 0.0, 0.0],
        "C:/docs/t1.md": [1.0, 0.0, 0.0, 0.0],
        "C:/docs/t2.md": [1.0, 0.0, 0.0, 0.0],
        # (0.9, 0.435889894354067) is the same unit-vector shape 170's tie-break fixture
        # uses — cosine 0.9 to the t-family exactly, so the PCA side is non-vacuous:
        "C:/docs/u0.md": [0.9, 0.435889894354067, 0.0, 0.0],
        "C:/docs/u1.md": [0.9, 0.435889894354067, 0.0, 0.0],
        "C:/docs/u2.md": [0.9, 0.435889894354067, 0.0, 0.0],
    }
    points = [point(path, vector) for path, vector in vectors.items()]
    rows = [row(path) for path in vectors]

    plain = build_map(points, rows, layout="pca")

    def in_t(path: str) -> bool:
        return path.startswith("C:/docs/t")

    cross_links = [
        (node, link)
        for node in plain.nodes
        for link in node.neighbours
        if in_t(node.path) != in_t(link.path)
    ]
    assert cross_links, "the PCA side must hold or the galaxy side proves nothing"
    assert cross_links[0][1].sim == pytest.approx(0.9)

    pytest.importorskip("sklearn")
    pytest.importorskip("umap")
    sky = build_map(points, rows, layout="galaxies")
    assert sky.layout == "galaxies"
    assert sky.community_count == 0 and sky.noise_count == 6
    assert all(n.community == -1 for n in sky.nodes)
    assert all(n.neighbours == () for n in sky.nodes), (
        "zero communities means zero webs in the galaxy posture — the cross-family "
        "agreement is said by the SKY's springs, not by a line between galaxies"
    )
