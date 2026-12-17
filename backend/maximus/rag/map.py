"""The corpus as geometry: one position and a few links per indexed FILE (ADR-170).

Pure math — points and rows in, coordinates and cosine links out, no IO of any kind.
The service (:mod:`rag.service`) owns the sockets and the store; this module owns the
question "where does each file sit, and which files are near each other", and gets a fake
tier precisely because it answers that question with no door to the world.

**File, not chunk.** The collection holds chunks; the person browsing a 3D view is
browsing *their documents*. Each path's chunk vectors are aggregated into one file-level
vector (the mean, unit-normalized — the cosine between files is then the cosine of these
units), and one ball is one file. The chunk count and file size ride the node for the
view to size it; they come from the store's row, which is also what decides what EXISTS
to plot: a path with points but no row is invisible (the corpus law of 166/167 — the
map answers what the *index* has a verdict on, and the collection alone is not the
corpus), a row whose extraction failed may have no points at all and simply is not
plotted. That the map frame then carries the collection's own point count beside the
node list is 161/162's receipt law, restated in ball form: the claim and the receipt,
printed next to each other.

**The layout is chosen per ask; PCA is the fallback, `galaxies` the default** (ADR-174,
default and fourth door ADR-180). The person's dropdown can ask for the galaxy map (the
new default), PCA (numpy SVD, 768 → 3, deterministic), t-SNE (scikit-learn) or UMAP
(umap-learn) — and the honest sentence about PCA still stands: it is *a* projection, not
*the* meaning. The three projection neighbours arrive through lazy imports inside the
layout branch (fastembed's door rule restated for the map's math): a build without the
extra's new cargo answers a refusal **sentence** naming the extra, never a traceback, and
**any cloud below :data:`NEIGHBOUR_MIN` files falls back to PCA** because perplexity and
``n_neighbors`` have no neighbourhood at that size — the frame's ``layout`` field echoes
the layout that *actually drew*, because a panel that silently answers a different
question than it was asked is the lie this whole module refuses. All layouts are seeded
and pinned as *geometry*: only the tests of which files land near which (never
coordinates) survive the swap, exactly as this docstring promised when 170 banked the
seam — and 174 called it. The pairwise similarity stays O(files²) and the cap below is
where a future 10 000-file corpus meets its sentence.

**Communities are a property of the corpus, not of the drawing** (ADR-180). The person's
galaxy ask — HDBSCAN communities positioned as clusters, one hue per community — needed
an ID-stability law before any palette could hang on it: the partition runs ONCE per
collection truth, over the FULL plottable set, BEFORE the search rank, the person's floor
and the cap have touched anything. Community integers are assigned by size (largest
first, ties by first appearance), so the same collection answers the same community
numbers to every ask however the drawing is cut — colour and membership cannot flicker
between presses. A single-entry module cache keyed by a sha256 of the exact unit matrix
makes repeat asks free; it is a PERFORMANCE cache, never a correctness one: sklearn's
HDBSCAN is deterministic (measured identical labels across runs, the 2026-11-12
feasibility probe), so a cache miss recomputes the identical fact. Noise — the points
HDBSCAN refuses to claim — rides as ``-1`` and is counted honestly; the person chose grey
field stars over hiding them.

**Why the k=NN graph was measured and not shipped as PyNNDescent** (the deviation, said
at the module that owns it): the 2026-11-12 plan named pynndescent for the approximate
k=10 graph, and the feasibility probe measured it honestly — 0.058 s warm but **32.11 s
of numba JIT on the first map ask of every sidecar process**. Every consumer of that
graph (the link neighbourhood, the cross-community weights, the community detection
itself, which sklearn's HDBSCAN runs on vectors, not on a graph — pinned by introspection
the same day) is answered by the exact unit-dot matrix this module ALREADY computes in
about ten milliseconds at this corpus's 522 files. The law the person approved — nearest
neighbours per document, in-cluster webs, community clusters — is implemented whole; only
its "approximate" adjective waits for the 10 000-file sentence this file's paging law
already names. pynndescent stays in the shipped bundle (ADR-174 collected it); the seam
where it replaces the exact pass is THIS paragraph.

**The search filter ranks this module's own vectors** (ADR-174). A keyword ask arrives
as a query vector; every plottable file's unit vector — the *same* aggregation the
balls and links are drawn from — gets one clipped cosine against it, the files are
relevance-ordered, and the cap then cuts the **least-relevant tail** while a search is
on. The rank, the ball and the link can therefore never disagree: one set of vectors,
one space. No score floor is chosen here (the measured on/off bands of the feasibility
probe overlap — 0.60—0.71 vs 0.45—0.53), so the frame carries the receipt instead:
``search_files`` and ``search_best``, claim beside number, and the person judges.

**Determinism, pinned as distances not coordinates.** PCA axes carry an arbitrary sign
and the first SVD pass can flip between library versions; and 167's insertion-order scar
already taught this tree to pin the pairing and not the accident. The tests therefore
assert *which files land near which* and that the map fits the unit ball — never a float
that no reader will ever compare.

**The import door.** numpy arrives only with the ``[rag]`` extra (pyproject's own
measured note), so NOTHING may import this module at module scope in a build that might
lack the extra — :meth:`rag.service.DocumentsService._map_work` imports it lazily, which
is ``embedder.py``'s fastembed rule restated for the map's math. A build without the
extra never reaches this file; its panel answers the extra-missing sentence instead.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

import numpy as np

#: Nodes per ask, like the store's row pages: the panel says "truncated" instead of
#: silently drawing all of it. ADR-181 raised this default 200 -> 1000 on the person's
#: own ask, verbatim: "i want he default cap value to be raised from 200 to 1000" — the
#: number is theirs, not a machine's readability judgement; the 2000 ceiling in
#: ``events.py`` still refuses past the ask, and the truncated sentence still speaks
#: whenever the corpus outdraws the cap.
DEFAULT_MAX_NODES = 1000
#: Below this cosine the two files are not neighbours; a floor (not a fixed k) keeps a
#: lonely file *lonely* — the honest posture, because an always-connected graph is a
#: decoration, not a reading of the vectors.
SIM_FLOOR = 0.35
#: A busy file with 40 near-twins is still a hairball; the cap is per node.
MAX_LINKS = 6
#: The layouts the wire and the dropdown may name; the one that answers when the others
#: cannot is PCA, and the one the wire asks for when nobody chose (ADR-180) is
#: ``galaxies``. A tuple, not a Literal, lives HERE because this module is pure math and
#: ``events.py`` owns the wire's Literal — the test-wire-docs law keeps the two spelling
#: the same set, and nothing else may hold this list.
LAYOUTS = ("pca", "tsne", "umap", "galaxies")
#: HDBSCAN's own smallest honest cluster (ADR-180). The feasibility probe measured
#: sklearn's DEFAULT answering real structure on the person's corpus size, and refused
#: to tune a number nobody had evidence for yet — the receipts (community count, sizes,
#: noise count) are what let the person judge this one, exactly as 174's no-floor law
#: reads every other number on this panel.
COMMUNITY_MIN_SIZE = 5
#: Fixed, finite, seeded — the galaxy force layout must answer the same sky twice, and a
#: convergence test would be a float promise the determinism law of this file refuses.
GALAXY_ITERATIONS = 200
#: Hard bound on one pair's per-iteration displacement. The 2026-11-12 acceptance
#: screenshot showed ONE dot where the person's 33 galaxies should have spread: measured
#: by scratch/adr180-spring.py, the unbounded pass diverges once springs get busy — raw
#: pair counts as the spring constant put TWO bodies 3.4e39 apart in 200 iterations, and
#: 18 bodies overflowed to NaN. A body that runs away steals the caller's unit-ball
#: normalization and smears every other galaxy into a point. The clamp keeps the seeded
#: pass inside floats it can render; determinism is untouched (fixed bound, no RNG).
GALAXY_STEP_CLAMP = 0.05
#: Below this many files, t-SNE's perplexity and UMAP's ``n_neighbors`` have no
#: neighbourhood to build — the map falls back to PCA and the frame's ``layout`` echo
#: says so out loud (a tiny cloud drawn by a layout that silently degenerated is the
#: panel answering a question nobody asked).
NEIGHBOUR_MIN = 4
#: One seed for every stochastic layout, so the same cloud draws the same map twice —
#: the determinism the cap's honesty and the window probes' attributes both lean on.
LAYOUT_SEED = 42


@dataclass(frozen=True)
class CorpusPoint:
    """One point the collection returned: which file it chunks and where it sits."""

    path: str
    root: str
    vector: list[float]


@dataclass(frozen=True)
class MapRow:
    """One store row's verdict — the parts the view draws (and the only thing that says
    the file exists). Ordering is the caller's: the store's ``indexed_at DESC, path``,
    the same order the search page uses, so truncation drops the same tail everywhere."""

    path: str
    root: str
    status: str
    chunks: int
    size: int


@dataclass(frozen=True)
class MapLink:
    """One cosine edge to another plotted file, in [SIM_FLOOR, 1]."""

    path: str
    sim: float


@dataclass(frozen=True)
class MapNode:
    """One FILE on the map, at a unit-ball coordinate.

    ``distance`` is the semantic distance the balls are coloured by (ADR-176): ``1 -
    cosine`` against the query while a search ranked this map, and against the centroid
    of the **drawn** units otherwise — the centre of *this* drawing, which is why the
    legend prints the frame's own min/max instead of a fixed band (the feasibility probe
    measured the real spread: 0.069→0.243 corpus-wide). It is born here, from the real
    vectors, because the same probe measured |r| = 0.257 between a ball's drawn radius
    and its true distance: colour computed client-side from coordinates would paint the
    projection's accident as if it were the meaning. ``[0, 2]`` by construction — the
    cosine it is 1 minus is clamped at birth — and the wire's validator restates it.

    ``community`` (ADR-180) is the corpus community the file belongs to — an integer in
    ``0..community_count-1`` ordered by community SIZE (largest first), or ``-1`` for the
    field stars HDBSCAN refused to claim and for every file when no partition ran. It is
    computed over the FULL plottable set before the rank, the person's floor and the cap
    touch anything, so membership and hue cannot flicker between asks the way a partition
    of the drawn subset would. Required, no default: a conversion site that forgets it
    reddens at the door rather than drawing a whole corpus in field-star grey.
    """

    path: str
    root: str
    x: float
    y: float
    z: float
    chunks: int
    size: int
    status: str
    distance: float
    community: int
    neighbours: tuple[MapLink, ...] = ()


@dataclass(frozen=True)
class CorpusMap:
    nodes: tuple[MapNode, ...]
    #: every point the scroll returned — the collection's own count, beside the claim.
    points: int
    truncated: bool
    #: The layout that ACTUALLY drew the coordinates — usually what was asked, and
    #: honestly ``"pca"`` when a tiny cloud or a runtime refusal made the asked layout
    #: impossible. The panel compares it against what the dropdown holds and says so.
    layout: str = "pca"
    #: While a ranking ACTUALLY ran (the ``q_hat`` discriminator — a query vector that
    #: arrived broken never ran one, and these stay absent, per the B6 audit): how many
    #: files the ranking covered (only files the map may plot — ghosts without a row are
    #: not ranked and not counted), and the best cosine the ranking saw, clamped where it
    #: was born. ``None``/``None`` when it did not.
    search_files: int | None = None
    search_best: float | None = None
    #: The cosine floor the PERSON typed (ADR-178), echoed only when a ranking actually
    #: ran and it therefore APPLIED — a floor without a ranking has no cosine to stand
    #: against and echoes ``None``, so the panel's floor clause stays silent rather than
    #: claiming a cut that never happened (the layout-echo law of 174, moved).
    min_cosine: float | None = None
    #: While a floor ran: how many ranked files cleared it BEFORE the cap cut the tail —
    #: the floor's own receipt, so the panel can tell the floor's cut from the cap's.
    #: ``None`` when no floor ran; ``0`` means "covered, ranked, none cleared it".
    search_kept: int | None = None
    #: ADR-180's pair, same absence-not-null law: the communities the corpus fell into
    #: (0 = a real answer: every file is a field star) and how many of the FULL plottable
    #: set stand between them unclaimed. ``None``/``None`` when the partition did not run
    #: (no plottable files, or the cargo door refused) — the legend then says the corpus
    #: could not be grouped instead of claiming zero galaxies it never looked for. Both
    #: counts are corpus-wide, never drawn-subset counts: membership is a property of the
    #: collection, not of the cut the person is looking at.
    community_count: int | None = None
    noise_count: int | None = None


def _unit(matrix: np.ndarray) -> np.ndarray:
    """Unit-normalize rows; a zero vector stays zero rather than inventing a direction."""
    norms = np.linalg.norm(matrix, axis=1)[:, None]
    # ``out=`` makes the return the zeros array we handed in; the stubs answer Any, so the
    # cast says what the call does (``qdrant.py``'s cast style, same reason).
    return cast(
        "np.ndarray",
        np.divide(matrix, norms, out=np.zeros_like(matrix), where=norms > 0.0),
    )


# ADR-180's two performance caches, each holding exactly ONE answer: the community
# partition of one unit matrix, and the 3D UMAP coordinates of that same matrix. The key
# is `_community_key` — shape plus the exact bytes — so a hit can only ever be the same
# collection truth, and both answers are recomputable facts, not accumulated state: the
# partition because sklearn's HDBSCAN is deterministic (the 2026-11-12 probe asserted
# identical labels across two runs), the embedding because this file already banks the
# seeded-layout law (LAYOUT_SEED; 170's "the same cloud draws the same map twice").
# The caches make the person's cap slider, floor box and layout dropdown free after the
# first galaxies ask: none of those presses changes the corpus, so the corpus's answer
# must not be recomputed either — and a cache miss costs time, never a different map.
_COMMUNITY_CACHE: dict[str, tuple[np.ndarray, int, int]] = {}
_UMAP_CACHE: dict[str, np.ndarray] = {}


def _community_key(units: np.ndarray) -> str:
    """Identity of a partition/embedding input: shape plus the exact bytes of the matrix.
    A key match can only mean "the same rows, aggregated the same way, in the same store
    order" — which is what lets a cached answer and a fresh computation say one thing."""
    digest = hashlib.sha256(units.tobytes()).hexdigest()
    return f"{units.shape[0]}:{units.shape[1]}:{digest}"


def _community_partition(units: np.ndarray) -> tuple[np.ndarray, int, int] | None:
    """HDBSCAN over the unit file vectors, community ids canonicalised by SIZE.

    sklearn's ``cluster.HDBSCAN`` runs on the VECTORS, not on a graph — the 2026-11-12
    probe pinned that by introspection (its parameter list carries no connectivity
    input; the graph-fed ``hdbscan`` package is not in this build and stays out). On
    unit rows euclidean order is cosine order, so the same clamped vectors the balls,
    links and rank are drawn from answer this too — one space, no fourth opinion.

    Returns ``(labels, community_count, noise_count)``:

    * ``labels`` — community ids canonicalised by size (largest community is ``0``,
      ties broken by first raw appearance), noise ``-1``. The canonicalisation is the
      ID-stability law in action: HDBSCAN's own ids are an accident of its internals,
      while "the k-th largest community" is a corpus fact the palette can hang on.
    * A refused run — missing door or internals failing over a degenerate cloud —
      answers ``None``: the community receipts then stay ABSENT and every star is a
      field star. The partition is not what the person asked for by name, so unlike a
      refused LAYOUT it never answers a sentence; it answers silence, and the
      ``galaxies`` layout falls back to PCA with the echo naming it.
    """
    key = _community_key(units)
    cached = _COMMUNITY_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        from sklearn.cluster import HDBSCAN

        raw = np.asarray(
            HDBSCAN(min_cluster_size=COMMUNITY_MIN_SIZE).fit_predict(units), dtype=np.int64
        )
    except Exception:  # broad on purpose (_lay_out's posture, moved): the partition is
        # best-effort, and a map whose receipts stay silent about grouping is an answer,
        # not a crash — the panel then says the corpus could not be grouped, no more.
        return None
    sizes: dict[int, int] = {}
    first_seen: dict[int, int] = {}
    for position, value in enumerate(raw.tolist()):
        if value >= 0:
            sizes[value] = sizes.get(value, 0) + 1
            first_seen.setdefault(value, position)
    order = sorted(sizes, key=lambda community: (-sizes[community], first_seen[community]))
    labels = raw.copy()
    for new_id, raw_id in enumerate(order):
        labels[raw == raw_id] = new_id
    answer = (labels, len(order), int((raw == -1).sum()))
    _COMMUNITY_CACHE.clear()  # one entry, deliberately: the corpus changes with every
    _COMMUNITY_CACHE[key] = answer  # index run, and a stale partition must never outlive it
    return answer


def _umap_full_coords(units: np.ndarray) -> np.ndarray:
    """3D UMAP over the FULL plottable set (ADR-180's step 4: the reduction stays
    "separate from the original semantic vectors", and step 5 gathers each galaxy from
    these coordinates). Computed once per collection truth and cached the way the
    partition is.

    ``ImportError`` travels up UNCONVERTED — ``galaxies`` is a door the person can ask
    for by name, and 174's law (a refused extra answers the refusal sentence naming it,
    never a silent substitution) rides here whole. The caller in ``build_map`` re-raises
    it exactly as ``_lay_out`` does.
    """
    key = _community_key(units)
    cached = _UMAP_CACHE.get(key)
    if cached is not None:
        return cached
    import umap

    embedded = np.asarray(
        umap.UMAP(
            n_components=3,
            n_neighbors=min(15, units.shape[0] - 1),
            init="pca",
            random_state=LAYOUT_SEED,
        ).fit_transform(units),
        dtype=np.float64,
    )
    _UMAP_CACHE.clear()
    _UMAP_CACHE[key] = embedded
    return embedded


def _galaxy_positions(
    coords: np.ndarray,
    labels: np.ndarray,
    community_count: int,
    units: np.ndarray,
    sim_floor: float,
) -> np.ndarray:
    """One rigid galaxy per community, placed apart, each keeping its members' relative
    UMAP coordinates inside itself (the person's step 5: "Position communities as galaxy
    clusters. Use a force-directed layout for cluster positions. Position documents
    within each cluster using their 3D UMAP coordinates").

    Every community — and the noise as ONE field group, so the field stars keep their
    own UMAP arrangement rather than being smeared — is a rigid body: it moves as a
    whole, and no force pass may overrule what the UMAP pass measured WITHIN it (170's
    "no client-side pretty layout", restated for this backend-side pass; the scene is
    told positions, never computes them). The placement is a fixed-iteration pairwise
    force pass:

    * repulsion ``(r_i + r_j + 0.25)² / d²`` keeps bodies from overlapping, the radii
      being each body's own UMAP spread;
    * springs ``weight · (d - rest)``, one-sided (they only pull when stretched past
      touching), weighted by the EXACT cross-community neighbour-pair counts from the
      same clamped dot product and the same ``SIM_FLOOR`` the links are drawn from —
      well-connected communities settle closer, so the sky itself says which families
      agree, with no new number invented for it. The counts are then DIVIDED BY THE
      MATRIX'S OWN MAXIMUM (a strong pair gets 1.0, a weak one its fraction of the
      strongest): still only corpus arithmetic, but bounded, because the 2026-11-12
      acceptance tier measured what raw counts do at real sizes — 64 pairs already put
      two bodies 3.4e39 apart in 200 iterations and 98 springs at 18 bodies overflowed
      to NaN, and one runaway body steals the unit-ball normalization for every other
      galaxy (the screenshot: one dot);
    * each pair's per-iteration displacement is clamped to ``GALAXY_STEP_CLAMP``, the
      same divergence witness's second half: even scaled springs push hard when two
      bodies are born deep inside each other;
    * two bodies born on one point separate along a fixed basis vector chosen by index
      — deterministic direction, no RNG, no float accident deciding it.

    Determinism, not convergence (GALAXY_ITERATIONS fixed): the same collection answers
    the same sky twice, the same law every seeded layout in this file stands on. The
    caller normalizes the result into the unit ball exactly as it does every layout.
    """
    m_groups = community_count + 1  # + the field group, which holds the -1 members
    groups: list[np.ndarray] = []
    for index in range(m_groups):
        value = -1 if index == community_count else index
        members = np.flatnonzero(labels == value)
        if members.size > 0:
            groups.append(members)
    old_centres = np.stack([coords[members].mean(axis=0) for members in groups])
    radii = np.array(
        [
            float(np.max(np.linalg.norm(coords[members] - old_centres[position], axis=1)))
            for position, members in enumerate(groups)
        ]
    )
    # Cross-community weights: the frame's own link law (clamped cosine >= SIM_FLOOR)
    # counted BETWEEN bodies — the number of document-level agreements that a line
    # inside one galaxy no longer draws, kept as the sky's spring constants instead.
    weights = np.zeros((len(groups), len(groups)), dtype=np.float64)
    if len(groups) > 1:
        similarity = np.clip(units @ units.T, -1.0, 1.0)
        neighbours = similarity >= sim_floor
        np.fill_diagonal(neighbours, False)
        for a in range(len(groups)):
            for b in range(a + 1, len(groups)):
                pairs = int(np.count_nonzero(neighbours[np.ix_(groups[a], groups[b])]))
                weights[a, b] = float(pairs)
                weights[b, a] = float(pairs)
    # Scale the exact counts by the sky's own strongest spring (see the docstring: raw
    # counts at real weights are a divergent pass, and a runaway body steals the
    # normalization for every galaxy that behaves). A zero matrix stays zero — no divide.
    strongest = float(weights.max()) if weights.size else 0.0
    if strongest > 0.0:
        weights /= strongest

    centres = old_centres.copy()
    axes = np.eye(3, dtype=np.float64)
    for _ in range(GALAXY_ITERATIONS):
        for a in range(len(groups)):
            for b in range(a + 1, len(groups)):
                rest = radii[a] + radii[b] + 0.25
                delta = centres[b] - centres[a]
                distance = float(np.linalg.norm(delta))
                if distance < 1e-9:
                    delta = axes[a % 3]
                    distance = float(np.linalg.norm(delta))
                unit = delta / distance
                push = (rest * rest) / (distance * distance)
                pull = weights[a, b] * max(distance - rest, 0.0)
                step = 0.02 * (push - pull)
                # GALAXY_STEP_CLAMP: the divergence witness's bound — one pair moves at
                # most this much per body per iteration, whatever the forces say.
                step = max(-GALAXY_STEP_CLAMP, min(GALAXY_STEP_CLAMP, step))
                displacement = unit * step
                centres[a] -= displacement
                centres[b] += displacement

    sky = np.empty_like(coords, dtype=np.float64)
    for position, members in enumerate(groups):
        sky[members] = coords[members] - old_centres[position] + centres[position]
    # One translation, the take-4 screenshot's witness: forces are pairwise, so the
    # pass preserves total momentum and the sky's centroid stays where UMAP put it —
    # and UMAP coordinates, unlike PCA's, carry no zero mean. The person saw the whole
    # sky hug the canvas' right edge while the camera orbits the ORIGIN. Centering the
    # cloud moves every distance by exactly nothing (a translation is the one change
    # the distance-pinned law cannot fault) and gives the camera its ball back.
    sky -= sky.mean(axis=0)
    return sky


def build_map(
    points: list[CorpusPoint],
    rows: list[MapRow],
    *,
    max_nodes: int = DEFAULT_MAX_NODES,
    sim_floor: float = SIM_FLOOR,
    max_links: int = MAX_LINKS,
    layout: str = "pca",
    query_vector: Sequence[float] | None = None,
    min_cosine: float | None = None,
) -> CorpusMap:
    """Aggregate → rank (when a query came) → floor (when the person typed one) → lay out
    → link. Returns nodes in the caller's row order — or, while a search is on, in
    **relevance order** — capped at ``max_nodes`` with ``truncated`` saying so (the store's
    ``limit + 1`` honesty, here: while searching, the tail it drops is the least-relevant
    one, and the frame's ``search_files``/``search_best`` say what the ranking saw).

    ``min_cosine`` (ADR-178) is a floor the PERSON types, never one this module picks:
    174's no-floor law was about the machine's cutoff, not about untouchable ranking. It
    bites only while a ranking ran — the ``q_hat`` discriminator that already governs the
    ordering and the 176 colour grade governs it too — and it bites BEFORE the cap, so the
    frame can answer the two cuts apart: ``search_kept`` (the floor's receipt, counted
    before the cap) and ``truncated`` (the cap's).

    Degenerate postures, each an answer rather than an error: no points and/or no rows is
    the empty map (the panel has its own posture for it); one file has no axes to spread
    over (position zero, no links — a single ball IS the honest map); identical files have
    zero variance (all at the origin, fully linked) — the map showing what the vectors
    actually say, including "these do not separate", which is 163's open question made
    visible rather than hidden.
    """
    # 1. Aggregate chunk vectors per path (mean of chunks, then one unit-normalize:
    #    cosine of file-level units == cosine between files as the collection sees them).
    sums: dict[str, np.ndarray] = {}
    counts: dict[str, int] = {}
    width = 0
    for point in points:
        if width == 0 and point.vector:
            width = len(point.vector)
        if not point.path or not point.vector or len(point.vector) != width:
            continue  # a point at a different width than the first is not plottable
        acc = sums.get(point.path)
        if acc is None:
            sums[point.path] = np.asarray(point.vector, dtype=np.float64)
            counts[point.path] = 1
        else:
            acc += np.asarray(point.vector, dtype=np.float64)
            counts[point.path] += 1

    # 2. Nodes = rows with points, in the caller's (store) order — unless a query ranks
    #    them — capped with honesty. A path the store has no row for is invisible here
    #    and unrankable below: the corpus law of 166/167 survives the search untouched,
    #    and `search_files` counts only what this map may plot, never ghosts.
    plottable = [row for row in rows if row.path in sums]

    # ADR-180: communities and the galaxy geometry are CORPUS facts, so they see the
    # full plottable set — this exact list, before the search rank re-orders it, the
    # person's floor narrows it and the cap cuts its tail below. Keeping this copy is
    # what stops a star's community (and therefore its hue) from flickering when the
    # person moves the cap or types a floor: membership is a property of the
    # collection, not of the slice being looked at.
    full_rows = list(plottable)

    # 2b. The search rank (ADR-174): one clipped cosine per plottable file against the
    #     query, against the SAME mean-unit vectors the balls and links are drawn from —
    #     rank, ball and link can never disagree. No floor WE chose (the measured on/off
    #     bands overlap); ADR-174 refused the machine's cutoff, and ADR-178 added one the
    #     PERSON types — inert until they do, and the receipts carry whichever it is. A
    #     query whose width does not match the cloud (a broken embed) ranks nothing and
    #     says so by leaving the store's order and `search_best=None` standing.
    search_files: int | None = None
    search_best: float | None = None
    search_kept: int | None = None
    floor_applied: float | None = None
    # ``q_hat`` outlives the ranking on purpose: the colour grade of ADR-176 reuses the
    # SAME unit query the rank scored against, and ``q_hat is not None`` is the honest
    # discriminator for "a ranking actually ran" — a broken-width or zero query vector
    # leaves it None, and the map grades against its centre instead, exactly as the
    # ordering does.
    q_hat: np.ndarray | None = None
    if query_vector is not None:
        q = np.asarray(query_vector, dtype=np.float64)
        q_norm = float(np.linalg.norm(q))
        if plottable and q_norm > 0.0 and q.size == width:
            q_hat = q / q_norm
            # (ADR-179 audit, B6) The receipt counts what the RANKING covered, so it is set
            # only while the ranking actually runs: a zero-width, wrong-width or all-zero
            # query vector used to still print "search ranked N files" beside a map that was
            # neither ordered nor graded by any query — a claim the absence-not-null law of
            # 172/174 says such a frame must leave unsaid. Set BEFORE the floor narrows
            # ``plottable`` below: it counts the covered set, not the kept one.
            search_files = len(plottable)
            scored: list[tuple[float, str, int]] = []
            for index, row in enumerate(plottable):
                vector = sums[row.path] / counts[row.path]
                norm = float(np.linalg.norm(vector))
                cosine = float(np.clip((vector @ q_hat) / norm, -1.0, 1.0)) if norm > 0.0 else 0.0
                scored.append((cosine, row.path, index))
            scored.sort(key=lambda item: (-item[0], item[1]))
            # The person's floor (ADR-178), applied BETWEEN the rank and the cap: `>=` at
            # its own number (pinned at exactly-0.0 orthogonality, where a `>` typo
            # would live), and `search_kept` counts what cleared it while `truncated`
            # below counts what the cap then cut — two receipts, two separate cuts, so
            # the panel's sentence can say which line did the work. A floor nobody clears
            # empties the map honestly: the receipts all still stand beside the zero.
            if min_cosine is not None:
                kept = [item for item in scored if item[0] >= min_cosine]
                search_kept = len(kept)
                floor_applied = min_cosine
                plottable = [plottable[index] for _, _, index in kept]
            else:
                plottable = [plottable[index] for _, _, index in scored]
            search_best = scored[0][0]

    # 2d. The community partition (ADR-180), over the FULL plottable set — the
    #     corpus-not-the-drawing law this module's docstring banks. Placed ABOVE the
    #     empty-posture early exit below, on purpose (ADR-181, from the live tier): the
    #     receipts describe the CORPUS, so even a frame that draws nothing still knows
    #     its galaxies. At HEAD the block sat below that exit as an HDBSCAN-cost
    #     shortcut, and through the panel's new 0.55 default the same collection then
    #     answered ``33`` unsearched and ``""`` searched — the house probe's one red was
    #     that flicker, and a law does not get to blink by posture. The cost is the
    #     module cache's to pay ONCE per collection truth (keyed by the exact
    #     unit-matrix bytes: cap, floor, layout and every next search ride the same
    #     partition, empty posture included), not the law's to break. Below
    #     ``NEIGHBOUR_MIN`` files there is no neighbourhood to cluster — the same gate
    #     the neighbour layouts answer PCA for — so the receipts stay absent and every
    #     star is a field star, silence speaking by the absence-not-null law.
    community_count: int | None = None
    noise_count: int | None = None
    labels_full: np.ndarray | None = None
    full_units: np.ndarray | None = None
    full_index: dict[str, int] = {}
    if len(full_rows) >= NEIGHBOUR_MIN:
        full_units = _unit(np.stack([sums[row.path] for row in full_rows]))
        full_index = {row.path: position for position, row in enumerate(full_rows)}
        partition = _community_partition(full_units)
        if partition is not None:
            labels_full, community_count, noise_count = partition

    truncated = len(plottable) > max_nodes
    chosen = plottable[:max_nodes]
    if not chosen:
        return CorpusMap(
            nodes=(),
            points=len(points),
            truncated=False,
            layout="pca",
            search_files=search_files,
            search_best=search_best,
            # ADR-178: a floor that cleared nothing IS this posture — and the panel needs
            # the receipts to say so: which floor, that it ran, and that it kept zero.
            min_cosine=floor_applied,
            search_kept=search_kept,
            # ADR-181: and the partition receipts ride the empty posture too. A floor
            # that kept zero says NOTHING about the cut; it is not a statement that the
            # corpus has no galaxies.
            community_count=community_count,
            noise_count=noise_count,
        )

    vectors = np.stack([sums[row.path] / counts[row.path] for row in chosen])
    units = _unit(vectors)
    n = len(chosen)

    # 2d (continued): the drawn stars read their community out of the full-set labels
    # computed above — a file's hue is its corpus membership, never its slice's.
    drawn_community = np.full(n, -1, dtype=np.int64)
    if labels_full is not None:
        for index, row in enumerate(chosen):
            drawn_community[index] = int(labels_full[full_index[row.path]])

    # 2c. The colour grade (ADR-176): one distance per drawn ball, from the SAME
    #     mean-unit vectors the balls and links are drawn from — colour, rank and link
    #     can never disagree, the same law 174 banked for the ranking. Against the query
    #     when a ranking ran (the legend then grades relevance); otherwise against the
    #     centroid of the DRAWN units — "the centre of this drawing", which moves with
    #     the cap, and the panel prints this drawing's own min/max beside the gradient
    #     instead of a fixed band, because the feasibility probe measured real spreads
    #     (0.069→0.243 to centre, 0.162 to a query) and 174's no-floor law refuses a
    #     threshold nobody measured. A centroid that CANCELS (exact opposites, zero norm)
    #     has no direction to measure against — every ball then sits at distance 0.0,
    #     one colour, a uniform printed range: the honest drawing of a cloud with no
    #     centre, an answer and not an error. ``[0, 2]`` needs no second clamp: the
    #     cosine it is ``1 -`` of is clipped where it is born, 172's theorem still holds
    #     the door — and a twin file against its own twin query lands at exactly 0.0,
    #     never the -2.2e-16 that would fault ``ge=0.0`` at the wire.
    if q_hat is not None:
        grade = np.clip(units @ q_hat, -1.0, 1.0)
    else:
        centre = units.mean(axis=0)
        centre_norm = float(np.linalg.norm(centre))
        grade = (
            np.clip(units @ (centre / centre_norm), -1.0, 1.0)
            if centre_norm > 0.0
            else np.ones(n)
        )
    distances = 1.0 - grade

    # 3. Coordinates, by the layout the ask named — and the name THAT DREW travels in
    #    the frame. PCA is the economy SVD of the centered cloud (k = min(3, n-1) real
    #    axes, the rest exactly zero); t-SNE and UMAP arrive through lazy imports at
    #    `_lay_out`'s door, and tiny or degenerate clouds fall back to PCA honestly.
    #    `galaxies` (ADR-180) is the same UMAP pass run over the FULL set — never over
    #    the drawn slice, so the same corpus answers the same sky however the cut is
    #    made — then rigid-body-placed by `_galaxy_positions` and gathered row by row.
    #    Its doors obey the same two laws as the other neighbours' doors: a missing
    #    ``umap`` re-raises so the service answers the refusal SENTENCE naming it, and
    #    a runtime refusal answers PCA with the echo; and with no partition to place
    #    (too few files, or a refused partition) there are no galaxies to draw, so the
    #    plain `_lay_out` call below naturally answers ("galaxies" names no neighbour
    #    branch there) and echoes ``pca`` — the fallback said, never hidden.
    if (
        layout == "galaxies"
        and full_units is not None
        and community_count is not None
        and labels_full is not None
    ):
        try:
            sky = _galaxy_positions(
                _umap_full_coords(full_units),
                labels_full,
                community_count,
                full_units,
                sim_floor,
            )
            coords = np.stack([sky[full_index[row.path]] for row in chosen])
            layout_used = "galaxies"
        except ImportError:
            raise  # 174's door law, moved whole: an extra that is not there is the
            # service's refusal sentence, never a substitution dressed as the ask.
        except Exception:  # broad on purpose, _lay_out's posture: a UMAP pass that
            # refuses this cloud answers PCA, and the frame's echo names the difference.
            layout_used, coords = _lay_out(units, "pca")
    else:
        layout_used, coords = _lay_out(units, layout)
    radius = float(np.max(np.linalg.norm(coords, axis=1)))
    if radius > 0.0:
        coords /= radius  # the cloud fits the unit ball; the camera fits the ball

    # 4. Links: cosine over the unit file vectors — the dot product *is* the cosine,
    #    up to one or two ulps, and that gap is where ADR-172 was born: a 250-document
    #    corpus with duplicate-shaped files answered a cosine of 1.0000000000000004,
    #    and `events.DocumentsMapLink`'s `le=1.0` — which states the theorem, not a
    #    preference — faulted the whole map (maximus.log:1869). Float may not claim a
    #    cosine above 1, so the clamp lives HERE, at the one place the cosines are born;
    #    the validator is the honest receipt and does not move. Floored, capped per
    #    node, ties broken by path so the edge list is a fact and not an accident of
    #    float iteration order.
    similarity = np.clip(units @ units.T, -1.0, 1.0)
    # ADR-180's link law, and the person chose it: in the galaxy posture the webs stay
    # INSIDE their galaxy — a line between two galaxies would draw a document-level
    # agreement the sky has already moved to the community level (it still lives, as
    # the spring weights inside `_galaxy_positions`; it is said by the layout, not by
    # a hairball of inter-cluster threads). Field stars (``-1``) wear no web there at
    # all: their own vectors put them outside every community, and a web is a community
    # fact. In every other posture (pca/tsne/umap) the 170 link law rides untouched.
    galaxy_web = layout_used == "galaxies"
    nodes: list[MapNode] = []
    for index, row in enumerate(chosen):
        # `near`, not `scored`: the ranking block above bound that name to a TRIPLE per
        # file; rebinding it here to pairs would be the shadowed-name lie mypy caught the
        # day this layout row landed.
        near = [
            (float(similarity[index, other]), chosen[other].path)
            for other in range(n)
            if other != index
            and similarity[index, other] >= sim_floor
            and (
                not galaxy_web
                or (
                    drawn_community[index] >= 0
                    and drawn_community[index] == drawn_community[other]
                )
            )
        ]
        near.sort(key=lambda pair: (-pair[0], pair[1]))
        nodes.append(
            MapNode(
                path=row.path,
                root=row.root,
                x=float(coords[index, 0]),
                y=float(coords[index, 1]),
                z=float(coords[index, 2]),
                chunks=row.chunks,
                size=row.size,
                status=row.status,
                distance=float(distances[index]),
                community=int(drawn_community[index]),
                neighbours=tuple(MapLink(path=path, sim=sim) for sim, path in near[:max_links]),
            )
        )
    return CorpusMap(
        nodes=tuple(nodes),
        points=len(points),
        truncated=truncated,
        layout=layout_used,
        search_files=search_files,
        search_best=search_best,
        min_cosine=floor_applied,
        search_kept=search_kept,
        community_count=community_count,
        noise_count=noise_count,
    )


def _pca_coords(units: np.ndarray) -> np.ndarray:
    """The PCA branch, verbatim from 170: economy SVD of the centered cloud; k = min(3,
    n-1) real axes and the rest exactly zero. Rank-deficient input is normal here (more
    dims than files) and economy SVD handles it without a second thought."""
    centered = units - units.mean(axis=0)
    coords = np.zeros((units.shape[0], 3), dtype=np.float64)
    if units.shape[0] >= 2:
        _, _, v_transpose = np.linalg.svd(centered, full_matrices=False)
        axes = min(3, v_transpose.shape[0])
        coords[:, :axes] = centered @ v_transpose[:axes].T
    return coords


def _lay_out(units: np.ndarray, layout: str) -> tuple[str, np.ndarray]:
    """Coordinates for one layout, and **which layout actually drew them**.

    ``ImportError`` travels up unconverted — the service turns it into a refusal sentence
    naming the extra, because a map that quietly answered PCA when the person chose UMAP
    is a receipt lying about the picture it drew. A *runtime* refusal (a cloud sklearn or
    umap dislikes) falls back to PCA instead, and the returned name keeps that honest:
    the echo, not a hidden fallback, is what the panel prints. Below ``NEIGHBOUR_MIN``
    files the neighbour layouts have no neighbourhood (perplexity and ``n_neighbors``
    both degenerate), so PCA answers and says so.
    """
    n = units.shape[0]
    if layout in ("tsne", "umap") and n >= NEIGHBOUR_MIN:
        try:
            if layout == "tsne":
                from sklearn.manifold import TSNE

                # perplexity must be strictly below n_samples; (n-1)/3 keeps it honest on
                # the smallest clouds this branch can reach, and the seed pins the run.
                perplexity = min(15.0, max(2.0, (n - 1) / 3.0))
                embedded = TSNE(
                    n_components=3,
                    init="pca",
                    perplexity=perplexity,
                    random_state=LAYOUT_SEED,
                ).fit_transform(units)
            else:
                import umap

                embedded = umap.UMAP(
                    n_components=3,
                    n_neighbors=min(15, n - 1),
                    init="pca",
                    random_state=LAYOUT_SEED,
                ).fit_transform(units)
            return layout, np.asarray(embedded, dtype=np.float64)
        except ImportError:
            raise
        except Exception:  # broad on purpose (no BLE rule runs in this gate's ruff select —
            # the noqa would be the unused-directive lie): sklearn and umap refuse with
            # their own exception families over degenerate clouds, and the honest answer
            # is PCA with the echo naming it, not a sentence about somebody's internals.
            pass
    return "pca", _pca_coords(units)
