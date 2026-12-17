import { useEffect, useRef, useState } from "react";
import type { DocumentsMap, DocumentsMapNode, DocumentsProgress, MapLayout } from "../lib/protocol";
import { Tipped, tipId } from "./InfoTip";
import { createMapScene, type MapSceneHandle } from "../core/mapscene";

/**
 * The tenth drawer: the corpus as geometry (ADR-170, drawn as a galaxy sky since ADR-180). One
 * glowing star per indexed **file**, links where the vectors actually agree (inside a galaxy
 * while the default posture draws), and one press on a star hands that file to the
 * person's own application association — the sentence for that press is the machine's, printed
 * as it arrives.
 *
 * Four rules this panel is built to keep:
 *
 * * **It draws a frame, never a guess.** The positions, the links and the counts all come from
 *   one `documents.map` answer the backend computed; this panel adds no layout of its own, and
 *   the stats line repeats the frame's own numbers — the node count beside the point count, the
 *   receipt law of 161/162. The coordinates are a projection, and the panel says so in its own
 *   wording rather than presenting the star field as "meaning".
 * * **Fresh by re-asking, not by holding.** The map is a page-shaped answer and never replayed;
 *   opening the drawer asks again (App.tsx, `openMap`), so what is on screen is what the last
 *   scroll of the collection saw — and the panel says when that scroll hit the node cap instead
 *   of quietly drawing a favourite subset.
 * * **The press's law is printed over the star field.** Clicking opens something in a real
 *   application; the hint line says that in words, the backend's answer says "handed over and
 *   accepted" and never that a window appeared, and no script or probe ever presses a star — this is the one
 *   control in the app that launches a process, and it belongs to the person's hand.
 * * **A refusal is shown, not smoothed.** When the ask meets a running walk or a database that
 *   will not answer, no map frame arrives; the panel then prints the backend's last sentence,
 *   labelled as the backend's last sentence — not asserted to be *this* ask's answer, because
 *   the frame that carries it does not name which press produced it.
 * * **The surface is this window's to widen (ADR-171).** The header's `expand` repaints the
 *   SAME held frame over the whole application surface; nothing is re-asked, nothing on the
 *   backend moves, and the frame's own attributes and stats say the same numbers in both
 *   postures — that byte-identity is pinned statically, because the live tier could re-ask
 *   behind its own back and still print matching numbers.
 * * **The cap rides the ask; the spin yields to the hand (ADR-173).** The header's cap box
 *   puts a number on the SAME `documents.map` read the drawer has always sent — the wire has
 *   carried `max_nodes` since 170, so the box adds an affordance, not a verb, not a frame,
 *   not a byte of backend state. The number is panel state and panel-forgettable (168's
 *   forgetting law): closing the drawer drops it, a fresh drawer asks at the backend's own
 *   default again. And the slow auto-rotate is the drawer's greeting, not a claim: the moment
 *   the person drags or wheels the view, `mapscene` turns it off for the scene's life. That
 *   spin-stop is unprobeable by law — 170's ball law keeps every script pointer off this
 *   canvas — so the hint line says the law and the person's own hand is the only witness.
 * * **The filter and the projection ride the SAME read (ADR-174).** The search box embeds
 *   the person's keywords sidecar-side through the same nomic query path the assistant's
 *   document search uses — never the chat model, exactly as the feasibility ask demanded —
 *   and the dropdown picks the projection; both are parameters of the one `documents.map`
 *   ask, so no verb, no frame, no backend state was invented for them, and every law of the
 *   corpus still holds underneath: the search ranks what the index has a verdict on, opens
 *   nothing, indexes nothing, adds nothing. ADR-180 moved only the value an untouched
 *   dropdown carries — `galaxies` is the fourth option AND the wire's default — and the
 *   same echo law watches it: when no partition could run, the frame honestly names the
 *   pca that actually drew. The receipts come back on the frame — the
 *   keywords echoed, the ranking's own count and best cosine (no score floor was chosen,
 *   because the measured on/off cosine bands overlap: the number is what the person judges),
 *   and the layout that ACTUALLY drew, which the panel compares against the dropdown and
 *   says out loud when they differ. Like the cap number, both drafts are panel state and
 *   panel-forgettable (168's forgetting law): a closed drawer forgets the keywords and the
 *   projection, and a fresh drawer asks plain at the wire's defaults.
 * * **The colour is the community, stepped by the clustering's own count (ADR-180).** The
 *   person's ruling, verbatim: "ok let's go for cluster color and not the cosine distance
 *   we'll stay in the rainbows color but steps will be define from the number of cluster
 *   identied". A star's hue comes from the community id the BACKEND's clustering found —
 *   one shared law in `core/mapcolors.ts` painted into the scene (177's strip-and-balls
 *   law; ADR-181 retired the legend dots the person asked to remove, and the sky is that
 *   formula's only painter now), K steps
 *   where K is the frame's own `community_count`, still printed beside the claim as
 *   `data-community-count`/`data-noise-count`. Grey is the noise: a file the clustering
 *   found semantic-free. The receipts count the WHOLE corpus, not the drawn subset — the
 *   partition is a corpus fact, so a cap, a floor or a search cannot fake a smaller sky —
 *   and when no partition ran, the stage attributes stay empty and the stats clause adds
 *   nothing, rather than claiming a confident zero. (ADR-181 retired the legend LINE with
 *   its sentences on the person's ask; the grey star still explains itself in the tooltip,
 *   `field star, no galaxy`, and in help/map.html.)
 *   The per-file `distance` (ADR-176) still rides the frame and the tooltip prints it, but
 *   it paints nothing since the ruling.
 * * **The plotted count answers the filter because the PERSON set the floor (ADR-178).**
 *   The ask: the number of files plotted at the bottom should update after a search and a
 *   redraw. The live premise probe showed why it never did: the ranking covers every file
 *   whatever the words, so searched and unsearched frames both draw `min(files, cap)` and
 *   print the same 200. No machine-chosen relevance cutoff is honest (174's measured bands
 *   overlap), so the panel asks the person for the number instead: the floor box lives in
 *   the search form, its value rides every searched ask (174's freshness shape), the frame
 *   echoes the floor that ACTUALLY applied, and `search_kept` tells the floor's cut from
 *   the cap's — the sentence reads "250 ranked, 14 cleared, N drawn", arithmetic beside
 *   the claim. A floor that clears nothing is the empty posture's own sentence; like the
 *   cap, the keywords and the projection, closing this drawer forgets it (168's law).
 * * **The boxes wear the person's defaults, and `reset` lifts the filter in one press
 *   (ADR-181).** The ask, verbatim: "I woud like a reset button located next to the searcg
 *   button to reset the search results in the map panel / i want he default cap value to be
 *   raised from 200 to 1000 also set the \"floor\" value to a default value of 0.55 / at the
 *   bottom of the map view remove the line with the color dots and colors explanation / when
 *   the map in in \"collapse\" mode divide by 2 the \"floor\" input box width". The cap's
 *   default moved AT THE DOOR, because an empty cap box means "not asked" and the door is
 *   where an untouched drawer's number lives; the floor's default moved at the BOX and only
 *   at the box — a door default would hand a floor to an emptied box and kill 178's
 *   empty-box-is-no-floor exit. `reset` stands right after `search` inside the same form: it
 *   empties the keywords draft, restores the floor draft to 0.55, and while a search stands
 *   on screen re-asks the plain map; refused-but-reachable (168) like every press here, it
 *   dims only when nothing stands to reset. The colour-dot line is gone from the bottom of
 *   the drawer — the stage receipts and the stats clause still print the counts, the tooltip
 *   still names every star's galaxy — and the floor box halves its width while the drawer is
 *   collapsed, keyed in CSS to the posture attribute the window oracle already wears.
 * * **The wait says so while the old sky still stands (ADR-193).** The ask, verbatim: "in the
 *   map view i want a message while the visualization is reconstructed (when changing view
 *   mode or after performing a keyword search or a reset so the user know what's going on)".
 *   Until now exactly ONE posture carried a wait sentence — `asking`, which exists only before
 *   the FIRST frame ever arrives (`:351`'s posture line reads `map === null`); every later
 *   reconstructing press — search, reset, layout select, cap set, ask again, and a fresh
 *   drawer's open — repainted silently over the previous scene. The mark is the fold's
 *   (`documentsMapPending`: set by the one `mapAsk` dispatch all six send sites ride before
 *   their send, cleared by whichever answer arrives — the accepted frame, the `_refuse`
 *   progress frame that carries every planned refusal, a `command.failed` naming the command,
 *   a reconnect), because `get_map` emits no in-flight frame and inventing a wire verb for a
 *   wait the backend cannot name would be the wire lying (168's no-command law at rest). The
 *   sentence is drawn only over the two postures that have an old frame's pixels under the
 *   wait — `map` and `empty` — and names the truth of those pixels: until the new map lands,
 *   what is on screen is the PREVIOUS answer. `asking` keeps its one sentence (no duplicate),
 *   `offline` draws no stage and no claim about a wait nothing can answer.
 */
interface Props {
  /** The last `documents.map` frame this window received — null until one does (ADR-170). */
  map: DocumentsMap | null;
  /** Live-only, like every other progress reader here: used for the sentence line only. */
  progress: DocumentsProgress | null;
  /** Whether this window's last map ask is still waiting for its frame (ADR-193). The
   *  drawer's own wait, folded from `documentsMapPending` the way the skills view carries
   *  `searching`: no frame says "a map is being computed" — `get_map` answers a press with
   *  its ONE frame at the end of the scroll — so only this page can say it, and it says it
   *  only over the two postures that have an old frame's pixels standing underneath the wait. */
  rebuilding: boolean;
  online: boolean;
  /** This window's display posture (ADR-171): `true` paints the SAME held frame over the whole
   *  application surface. There is no backend state to expand — no frame changes, nothing is
   *  asked — so no wire verb for it exists and none would be honest (168's no-command law,
   *  restated for geometry). A second window on this backend keeps its own posture. */
  expanded: boolean;
  /** Flips that posture. The scene takes the change without being rebuilt: MapPanel's own
   *  ResizeObserver watches `.map-stage`, and mapscene's `resize` reads that box live. */
  onToggleExpanded: () => void;
  /** Hands one indexed file to the OS association — a real press; the backend keys it on the
   *  store row and refuses anything the index has no row for (ADR-170). */
  onOpenFile: (path: string) => void;
  /** Re-asks `documents.map` — the retry beside a refusal or a stall, the cap press
   *  (ADR-173), the search and projection presses (ADR-174), and since ADR-178 the
   *  person's cosine floor too. Every field is optional and `undefined` means the wire's
   *  own default: `maxNodes` the number in the cap box, `query` the keywords to rank by
   *  (absent means the unfiltered corpus — the ask `openMap` sent, and what an emptied
   *  search box CLEAR presses), `layout` the projection to compute, `minCosine` the floor
   *  the person typed (it rides only asks that carry keywords — without a ranking it has
   *  no cosine to stand above). Four parameters on the one read the drawer has always
   *  sent: no verb, no frame, no backend state was ever invented for any of them. */
  onAsk: (ask: {
    maxNodes?: number;
    query?: string;
    layout?: MapLayout;
    minCosine?: number;
  }) => void;
  onClose: () => void;
}

/**
 * The `search` press's query dialect (E3, 2026-11-12 audit). The keywords box decides what the
 * press RANKS BY — and, E3 found, what it DESTROYS: with the box empty over a held searched frame
 * (closing the drawer forgets the words but not the map — 169's shipped law), a floor typed over
 * that frame's own receipts turned the press into a CLEAR, wiping the filter under the person's
 * eyes and lifting the floor with it. The dialect is exported and pinned as a function because a
 * static render cannot type into either box — the `parseEvery` precedent from JobsPanel: what
 * pixels cannot witness, the seam witnesses.
 */
export function searchAskQuery(
  rawQuery: string,
  standingQuery: string | undefined,
  floor: number | null,
): string | undefined {
  if (rawQuery !== "") return rawQuery;
  // E3 fix: an empty box with a FLOOR typed is not a bare CLEAR. The screen still shows a
  // searched frame (169: closing forgets the words, not the map), the receipts and the floor
  // echo name that search, and a person who just typed a number over those receipts asked to
  // narrow THAT ranking — so the press carries the words the screen is standing on, and the
  // floor rides them (buildAsk's rule is untouched: keywords ride, floor rides).
  if (standingQuery !== undefined && floor !== null) return standingQuery;
  // 168's honest exit survives: empty box, nothing typed anywhere, standing search — the press
  // CLEARs. A stranded filter with no way out is the refused-hiding failure.
  return undefined;
}

/**
 * ADR-181's opening draft for the floor box — the ask, verbatim: "also set the \"floor\"
 * value to a default value of 0.55". The default lives HERE, in the box's draft, and
 * deliberately NOT at the wire door: `DocumentsMapCommand.min_cosine`'s default stays
 * ``None``, because the door's number is what an EMPTIED box means (178's exit — no floor),
 * while the box's draft is what a hand that typed nothing starts from. Both are the
 * person's number; only one of them is a machine picking a cutoff, and it is neither.
 */
const DEFAULT_FLOOR = "0.55";

export function MapPanel({
  map,
  progress,
  rebuilding,
  online,
  expanded,
  onToggleExpanded,
  onOpenFile,
  onAsk,
  onClose,
}: Props) {
  const slotRef = useRef<HTMLDivElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const [hovered, setHovered] = useState<{ node: DocumentsMapNode; x: number; y: number } | null>(null);
  const [openNote, setOpenNote] = useState<string | null>(null);
  const [sceneFailed, setSceneFailed] = useState(false);
  // The cap box's draft — this drawer's, and this drawer's to forget (168's forgetting law):
  // it never leaves the component, never reaches the reducer, and a closed drawer has no
  // number to restore. It is a DRAFT, not an ask: the wire is only moved by `set`.
  const [capDraft, setCapDraft] = useState("");
  // ADR-174's two more drafts, same law as the cap's: this drawer's, this drawer's to
  // forget — never in the reducer, never replayed, a closed drawer has neither. The
  // projection draft STARTS at the wire's default so a fresh drawer's select and the
  // backend's default answer agree without a word — and ADR-180 moved that default to
  // `galaxies`, so an untouched drawer asks for the sky and its echo agrees. The keywords
  // box starts empty, which is the unfiltered corpus, which is what opening the drawer asked.
  const [searchDraft, setSearchDraft] = useState("");
  const [layoutDraft, setLayoutDraft] = useState<MapLayout>("galaxies");
  // ADR-178's fourth draft, same law as the other three: this drawer's, this drawer's to
  // forget. The person's cosine floor — the ask was that the PLOTTED COUNT answer the
  // filter, and 174's no-floor law says the machine may not pick the number that makes it
  // do so, so the number lives in a box the person types. Empty = no floor; ADR-181 gave
  // the box an opening draft of THEIR OWN choosing ("set the \"floor\" value to a default
  // value of 0.55") — the no-floor law is about who picks, and this number is theirs, typed
  // into the row rather than by hand into the box. Emptying the box still means no floor.
  const [floorDraft, setFloorDraft] = useState(DEFAULT_FLOOR);

  // The number the box actually holds, in the wire's dialect — an integer 1..2000, or null.
  // `type="number"` alone promises no such thing (the field can hold "", "3.5", or a value
  // past the ceiling), and `DocumentsMapCommand` in events.py would refuse those with
  // `ge=1, le=2000`: a box that can offer what the wire will refuse is a box that lies about
  // being settable, so the same bounds ride the input AND this gate, restated not re-invented.
  const rawCap = capDraft.trim();
  const cap = /^\d+$/.test(rawCap) && Number(rawCap) >= 1 && Number(rawCap) <= 2000
    ? Number(rawCap)
    : null;

  // The search box's value in the wire's dialect (ADR-174). 400 is `DocumentsMapCommand.
  // query`'s `max_length` — `rag/search.py`'s law, restated in the gate as 173 restated
  // the cap's bounds: a box that can offer what the wire refuses is a box that lies. The
  // `maxLength` attribute already stops typing and paste at 400; this gate is the second
  // door, not the decoration. A standing search is what the SCREEN shows — `map.searched`
  // — and it is what the cap, projection and ask-again presses carry, so pressing one of
  // them never silently jumps the person out of a filter they are looking at.
  const rawQuery = searchDraft.trim();
  const queryValid = rawQuery !== "" && rawQuery.length <= 400;
  const searching = map !== null && map.searched !== "";
  const standingQuery = searching ? map.searched : undefined;
  // The floor box's value in the wire's dialect (ADR-178): a plain decimal inside
  // [-1, 1] — the cosine theorem's own domain, `DocumentsMapCommand.min_cosine`'s
  // `ge=-1, le=1` — or null. 173's cap lesson rides verbatim: `type="number"` promises
  // no such thing ("" "3.5" "-1.5" "1e9" all live in the box), so the bounds gate the
  // input AND this gate. A number the gate refuses is NOT carried, and the frame then
  // echoes no floor — the screen stays truthful about a cut that did not run.
  const rawFloor = floorDraft.trim();
  const floor =
    rawFloor !== "" &&
    /^-?\d+(\.\d+)?$/.test(rawFloor) &&
    Number(rawFloor) >= -1 &&
    Number(rawFloor) <= 1
      ? Number(rawFloor)
      : null;
  // `search` is refused until the box holds real keywords — OR the box is empty and a
  // search stands, where the button honestly means CLEAR (168's refused-but-reachable:
  // a stranded filter with no way out but closing the drawer is the refused-hiding failure
  // wearing a helpful face).
  const searchEnabled = queryValid || (rawQuery === "" && searching);
  // The layout parameter exists because of a bug this row actually shipped and the live
  // tier actually caught (2026-11-11, acceptance take 4): the select's onChange called
  // buildAsk in the SAME event that setLayoutDraft'd the new value — and buildAsk closing
  // over `layoutDraft` reads THIS render's state, which is the PREVIOUS choice. Every
  // projection ask left the page one press stale (tsne typed → "pca" sent, umap typed →
  // "tsne" sent), and the probes watched waits for values the wire never carried. Submits
  // never hit this: their events land after the input events that set the state. A
  // same-event setter+ask must carry the fresh value as an argument, never trust the
  // closure. The default below keeps every other caller honest as it is.
  const buildAsk = (
    query: string | undefined,
    layout: MapLayout = layoutDraft,
  ): { maxNodes?: number; query?: string; layout: MapLayout; minCosine?: number } => ({
    maxNodes: cap ?? undefined,
    query,
    layout,
    // ADR-178: the floor rides only while real keywords ride — without a ranking there is
    // no cosine for it to stand above, and sending a number that cannot apply would be a
    // parameter lying about its own effect. The frame's echo (or its absence) is the
    // oracle either way. A CLEAR press (query undefined) lifts the floor with the filter:
    // one clean ask, one unfiltered screen.
    minCosine: query !== undefined ? (floor ?? undefined) : undefined,
  });

  // ADR-181's reset — "next to the searcg button", verbatim. What it resets is the SEARCH,
  // not the whole picture: the keywords draft empties, the floor draft returns to the
  // default, and while a search stands on screen the press re-asks the PLAIN map —
  // `buildAsk(undefined)`, which lifts the floor echo with the filter exactly as the old
  // both-boxes-empty CLEAR did, and carries the standing cap and projection like every
  // other press of this read. Refused-but-reachable (168): it dims ONLY when nothing stands
  // to reset — default drafts and no search on screen — and dims with the socket offline.
  const resetStands = searching || searchDraft !== "" || floorDraft !== DEFAULT_FLOOR;
  const resetSearch = () => {
    setSearchDraft("");
    setFloorDraft(DEFAULT_FLOOR);
    if (searching) onAsk(buildAsk(undefined));
  };

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      // ADR-173 turned the old comment at this place into a lie: a text field DOES live in
      // this drawer now — the cap box — so Escape over that field belongs to the field, not
      // to the drawer (DocumentsPanel's rule of ADR-167, reborn here with a reason instead
      // of a story). ADR-174 grew the drawer a SECOND text field, the keywords box, and the
      // guard grew with it in the same scoped shape: `.map-cap, .map-search` — Escape over
      // either box belongs to the box. The guard stays scoped to text fields on purpose:
      // the projection `select` is not guarded, because Escape over a select is not a
      // half-finished edit anywhere, and house idiom keeps Escape meaning close.
      const target = event.target;
      if (target instanceof HTMLElement && target.closest(".map-cap, .map-search") !== null) return;
      onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  // The scene's whole life is the drawer's life: built when a map frame is on screen, disposed
  // when the drawer closes or the frame is replaced (CoreView's discipline). The WebGL CONTEXT
  // is the page's since the D2 fix (2026-11-12): mapscene keeps one renderer and mounts its
  // canvas into this drawer's slot, because one context per drawer-open leaked the browser's
  // scarce context slots AND the textbook cure (forceContextLoss) poisoned the next context on
  // this window's ANGLE build — both measured, both in the ADR-179 ROADMAP record. What is
  // still built and disposed per drawer is everything that costs VRAM: the scene graph.
  useEffect(() => {
    const slot = slotRef.current;
    if (slot === null || map === null || map.nodes.length === 0 || !online) return;
    let handle: MapSceneHandle | null = null;
    try {
      handle = createMapScene(slot, map, {
        onHover: (node, x, y) => setHovered(node === null ? null : { node, x, y }),
        onSelect: (node) => {
          onOpenFile(node.path);
          setOpenNote(`opening ${node.path} — the backend answers with its own sentence`);
        },
      });
      setSceneFailed(false);
    } catch {
      // WebGL missing or blocked: the panel must still be usable, and the stats line and the
      // refusal below still say what the map said. Same fallback sentence shape as CoreView.
      setSceneFailed(true);
      return;
    }
    const stage = stageRef.current;
    const observer =
      stage === null
        ? null
        : new ResizeObserver(() => handle?.resize());
    if (stage !== null) observer?.observe(stage);
    return () => {
      observer?.disconnect();
      handle?.dispose();
    };
    // onOpenFile is a stable App function; including it would rebuild the scene every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [map, online]);

  const posture = !online ? "offline" : map === null ? "asking" : map.nodes.length === 0 ? "empty" : "map";
  const lastSentence =
    progress !== null && progress.detail !== "" ? progress.detail : null;
  // (E6, 2026-11-12 audit) Unique unordered PAIRS, not degrees over two. The old
  // sum-of-degrees/2 trusted a symmetry the wire does not guarantee: each node's neighbour
  // list is its OWN capped top-K, so a pair named by one end and cut by the other's cap
  // counted once and the line printed a half-link — `data-edges="12.5"` beside a sentence
  // that rounded itself to 13. The drawing itself shows one line per pair whichever end
  // names it (mapscene.ts), so counting pairs now agrees with both the picture and the
  // sentence. The NUL separator is deliberate: paths contain spaces and backslashes, never
  // NUL, and the pair key must not let two path splits collide.
  const edgeCount = (() => {
    if (map === null) return 0;
    const pairs = new Set<string>();
    for (const node of map.nodes) {
      for (const link of node.neighbours) {
        pairs.add(
          node.path < link.path
            ? `${node.path}\u0000${link.path}`
            : `${link.path}\u0000${node.path}`,
        );
      }
    }
    return pairs.size;
  })();
  // ADR-181 retired the legend line — and with it the panel-side reading of the partition
  // counts it used to paint. The counts themselves still ride the frame (the stage's
  // `data-community-count`/`data-noise-count` and the stats clause read them straight off
  // `map`, never recomputed: they are the partition's OVER THE WHOLE PLOTTABLE CORPUS,
  // map.py's law), and the tooltip names each star's galaxy from the frame too.
  return (
    <aside
      className="map"
      role="dialog"
      aria-label="Map"
      data-expanded={expanded ? "on" : "off"}
    >
      <header>
        <h2>Map</h2>
        {/*
          The keywords box (ADR-174). The ask, verbatim: "a new text input box with a serach
          button next to it located at left of the expand button" — so the form sits LEFT of
          expand in document order, pinned statically here and as pixels in the window tier.
          It presses the same `documents.map` read the drawer has always sent, one parameter
          wider: the backend embeds the words through its own cached nomic query session (the
          model tool's path — "This search will not use the model", measured in the
          feasibility tier at 10-17 ms embed + 34-49 ms ranking over the person's 522-point
          collection) and reorders the SAME stars by relevance, cap cutting the least-relevant
          tail. Refused-but-reachable (168): `search` waits for real keywords, except when the
          box is empty over a searched screen — then it is the honest CLEAR. `maxlength`
          restates the wire's 400 because a box offering what the wire refuses is a box that
          lies (173's law, moved). Nothing is written by this press: it opens no file, indexes
          nothing, touches no folder — the corpus law, one layer up.
        */}
        <form
          className="map-search"
          onSubmit={(event) => {
            event.preventDefault();
            if (!searchEnabled) return;
            // The submit's own dialect, pinned as a function (`searchAskQuery`): keywords typed
            // mean RANK by them; an empty box over a searched screen means CLEAR — never send
            // empty keywords, that would be asking a question nobody asked.
            onAsk(buildAsk(searchAskQuery(rawQuery, standingQuery, floor)));
          }}
        >
          <Tipped
            id={tipId("map_search")}
            place="below-left"
            text={
              "Filter the stars by meaning: your keywords travel through the same embedding " +
              "your indexed files already use, never the chat model. A display filter over " +
              "this map — indexes nothing, adds nothing, opens nothing. The receipts print how " +
              "many files it ranked and the best cosine it saw; no cutoff is chosen for you, " +
              "because good and bad matches overlap. 400 characters is the wire's ceiling. " +
              "Reset beside it lifts the filter and puts the boxes back; closing this drawer " +
              "forgets it too."
            }
          >
            <input
              type="text"
              data-search
              maxLength={400}
              aria-label="search keywords"
              placeholder="keywords"
              value={searchDraft}
              onChange={(event) => setSearchDraft(event.target.value)}
              disabled={!online}
            />
          </Tipped>
          {/*
            The cosine floor box (ADR-178). The ask, verbatim: "on the map (at the bottom) i
            would like that the number of file plotted to be updated after a search/filter
            and a redraw of the map". The premise the probe measured: a search ranked ALL the
            files whatever the words were, so the printed count never moved. The only honest
            fix is a filter, and the only honest floor is one THE PERSON types — 174 refused
            a cutoff WE chose because the measured bands overlap; the person judges, and this
            box is their judgment on the screen. It sits inside the search form (one submit,
            one filter-group) between the keywords and the button; `min="-1" max="1"`
            restates the wire's cosine bounds (173's law: a box offering what the wire
            refuses is a box that lies); the value rides every searched ask (search, cap,
            projection — 174's freshness shape) and CLEAR lifts it with the filter. Being a
            text field in this drawer, Escape belongs to it, which the 173 guard already
            covers: the box stands inside `.map-search`, and the guard matches the form.
          */}
          <Tipped
            id={tipId("map_floor")}
            place="below-left"
            text={
              "You type the cosine floor: draw only files at least THIS well-matched to your " +
              "words, on the scale the search prints its best cosine on. The machine chose " +
              "none for you — good and bad matches overlap, only you can place the line, and " +
              "even the 0.55 this box opens with is a default you set, not one it picked. An " +
              "empty box is no floor. The floor rides every searched press, cap and projection " +
              "included, and closing this drawer forgets it too. No search, no cosine to stand " +
              "above: the box does nothing until a search stands — the words may stand on the " +
              "screen, not in the box. -1 to 1 is the cosine's own range, and a floor that " +
              "never ran says so by being echoed back as no floor at all."
            }
          >
            <input
              type="number"
              data-floor-input
              min={-1}
              max={1}
              step={0.01}
              aria-label="min cosine"
              placeholder="floor"
              value={floorDraft}
              onChange={(event) => setFloorDraft(event.target.value)}
              disabled={!online}
            />
          </Tipped>
          <Tipped
            id={tipId("map_search_go")}
            place="below-left"
            text={
              "Asks for a fresh map ranked by the words in the box — the same read that opening " +
              "this drawer sends, one parameter wider. The stars come back in relevance order " +
              "and the cap cuts the least-relevant tail. With an empty box over a searched map " +
              "it re-ranks by the words on screen at whatever the floor box holds — empty that " +
              "box too and the press clears the filter; or press reset beside it and the boxes " +
              "and the filter all go in one move. It never sends empty keywords, and nothing " +
              "else changes."
            }
          >
            <button type="submit" data-search-submit disabled={!searchEnabled || !online}>
              search
            </button>
          </Tipped>
          {/*
            ADR-181's reset, the ask verbatim: "I woud like a reset button located next to
            the searcg button to reset the search results in the map panel". It stands right
            after `search` in document order — "next to", read as markup, pinned statically
            here and as an order chain in the window tier — inside the same form, so the 173
            Escape guard owns this field-group by position exactly as it owns the boxes, and
            it is type="button" so it never fires the form's submit dialect by accident.
          */}
          <Tipped
            id={tipId("map_search_reset")}
            place="below-left"
            text={
              "Resets the map's filter in one press: empties the keywords box, puts the " +
              "cosine floor box back to its default 0.55, and — while a search stands on " +
              "screen — asks the plain map again, floor gone with the filter. The cap number " +
              "and the projection stay where you left them; nothing is written, indexed or " +
              "opened. A fresh drawer has nothing to reset, so the button waits there."
            }
          >
            <button
              type="button"
              data-search-reset
              onClick={resetSearch}
              disabled={!resetStands || !online}
            >
              reset
            </button>
          </Tipped>
        </form>
        {/*
          The posture switch (ADR-171). The attribute is the window oracle — the probe reads
          `data-expanded` on the aside and `data-expand` on the button, never the words — and
          the words are the law for the person: same frame, bigger surface, nothing asked. The
          bubble says what rides on top even when the map covers the chrome: the approval card
          and a close-ask are never underneath (theme.css keeps the expanded map at the
          drawers' z-index 5 for exactly that reason).
        */}
        <Tipped
          className="map-expand"
          id={tipId(expanded ? "map_collapse" : "map_expand")}
          place="below-left"
          text={
            expanded
              ? "Puts the map back in its drawer — the same frame, no fresh ask; only this window " +
                "changes."
              : "Draws this same map over the whole application — same frame, same numbers, no fresh " +
                "ask. The bar and the conversation wait underneath; the backend's own asks stay on " +
                "top of the map. This same button puts them back."
          }
        >
          <button type="button" data-expand={expanded ? "on" : "off"} onClick={onToggleExpanded}>
            {expanded ? "collapse" : "expand"}
          </button>
        </Tipped>
        {/*
          The projection dropdown (ADR-174, widened by ADR-180). The ask, verbatim: "a
          dropdown list in the map view (located left to the \"cap\" imput box) where we can
          choose between PCA, t-sne or UMAP for the best visualization" — so it sits left of
          the cap form in document order, between expand and the box. ADR-180's galaxy ask
          then made `galaxies` the FOURTH option and the SHIPPED DEFAULT, so an untouched
          drawer draws the sky and its echo agrees without a word. Four options and no fifth
          word: the same set `events.MapLayout` and `rag/map.py`'s LAYOUTS spell, joined by
          a backend-tier pin, so the dropdown can never offer a projection the math would
          answer a sentence about. Changing it is the press — a select has no second button
          — and it fires the same read with the new layout (plus the standing cap and
          filter, so the screen does not jump out of postures it was already in). t-SNE,
          UMAP and galaxies need the document extra's cargo; a build without it answers a
          refusal SENTENCE naming the extra, and a cloud too small for galaxies or for
          t-SNE/UMAP neighbourhoods draws PCA with the frame's echo naming it. The echo
          lives on the stage (`data-layout`) and in the stats sentence, never in a guess.
        */}
        <Tipped
          id={tipId("map_layout")}
          place="below-left"
          text={
            "Which projection lays the stars out. galaxies is what a fresh drawer asks for: " +
            "the clustering's communities placed as galaxy clusters, their stars spread by " +
            "UMAP inside each one. pca is the plain linear one; t-sne and umap unfold " +
            "neighbourhoods pca flattens — at a slower ask, and galaxies, t-sne and umap all " +
            "need the document extra: a build without one answers a refusal sentence, never " +
            "a different picture under the asked label. The frame always answers which " +
            "projection ACTUALLY drew, and a collection below five files has no galaxy to " +
            "find: galaxies falls back to pca and says so. Changing this asks for a fresh " +
            "map; closing the drawer forgets the choice."
          }
        >
          <select
            data-layout-choice
            aria-label="projection"
            value={layoutDraft}
            onChange={(event) => {
              // The wire refuses any other word (`Literal` at the door), so the select can
              // only ever carry one of the four; the narrowing here is belt-and-braces for
              // a value React could in principle hand back from a stale DOM.
              const next: MapLayout =
                event.target.value === "tsne" ||
                event.target.value === "umap" ||
                event.target.value === "galaxies"
                  ? (event.target.value as MapLayout)
                  : "pca";
              setLayoutDraft(next);
              // `next`, not `layoutDraft`: see buildAsk's comment — the closure still
              // holds the value the person just replaced.
              onAsk(buildAsk(standingQuery, next));
            }}
            disabled={!online}
          >
            <option value="galaxies">galaxies</option>
            <option value="pca">pca</option>
            <option value="tsne">t-sne</option>
            <option value="umap">umap</option>
          </select>
        </Tipped>
        {/*
          The cap box (ADR-173). The ask, verbatim: "an imput box near the expand/collapse
          button ... where i can set the max number of balls displayed". The half that was
          missing was the affordance, never the ability — `documents.map` has carried
          `max_nodes` (default 1000 since ADR-181's ask, `ge=1, le=2000`; 200 from 170 to
          180) — and the backend has always
          said `truncated` when the cap bit. So this form presses the read the drawer has
          always been allowed, one parameter wider: no verb, no frame, no §3 row, no backend
          state. It sits in the header between expand and close in document order — that
          order is the "near" of the ask, pinned statically here and as pixels in the window.
          Refused-but-reachable, never hidden (168): `set` stands disabled until the box
          holds a real number, and the whole box goes disabled with the socket.
        */}
        <form
          className="map-cap"
          onSubmit={(event) => {
            event.preventDefault();
            // ADR-174 shape: the cap press carries the STANDING filter and the chosen
            // projection too — pressing `set` beside a searched screen must cut that
            // screen's tail, not silently jump the person to an unfiltered map.
            if (cap !== null) onAsk(buildAsk(standingQuery));
          }}
        >
          <Tipped
            id={tipId("map_cap")}
            place="below-left"
            text={
              "How many stars this map may draw — a display cap, never a filter over what " +
              "exists: the backend still counts every point and says out loud when the cap cut " +
              "the corpus. 1..2000, the wire's own bounds; closing this drawer forgets the " +
              "number, and a fresh drawer asks at the default 1000 again — the number you " +
              "raised it to."
            }
          >
            <input
              type="number"
              data-cap
              min={1}
              max={2000}
              step={1}
              aria-label="max stars"
              placeholder="cap"
              value={capDraft}
              onChange={(event) => setCapDraft(event.target.value)}
              disabled={!online}
            />
          </Tipped>
          <Tipped
            id={tipId("map_cap_set")}
            place="below-left"
            text={
              "Asks for a fresh map with the number in the box — the same read that opening " +
              "this drawer sends, one parameter wider; nothing is indexed, added or opened. It " +
              "keeps the on-screen search's keywords and the dropdown's projection, so the map " +
              "you are looking at gets the new bounds. Empty box: the backend was never asked, " +
              "and this button does nothing."
            }
          >
            <button type="submit" data-cap-set disabled={cap === null || !online}>
              set
            </button>
          </Tipped>
        </form>
        <Tipped
          id={tipId("map_close")}
          place="below-left"
          text={
            "Closes this panel. Closing changes nothing and asks nothing; a fresh open asks the " +
            "collection again — this window keeps no memory of the map itself."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      {/*
        The stats live outside the canvas on purpose (ADR-170, widened by 174/178/180): the
        probe's own oracle for "the right stars are here" reads these stage attributes, and a
        WebGL failure or a
        blocked GPU must not take the truth down with the drawing. They describe the frame,
        not the rendering: they are set in every posture but `offline` and `asking`, where
        there is no frame to describe yet.
      */}
      {posture === "offline" ? (
        <p className="map-note">
          The backend is not answering. The map draws what the collection says, and this window
          cannot ask it right now.
        </p>
      ) : posture === "asking" ? (
        <div className="map-stage" data-posture="asking" data-nodes="" data-edges="">
          <p className="map-note">
            asking the collection — one scroll of every point, then the projection.
            {lastSentence !== null ? ` the backend's last sentence was: ${lastSentence}` : ""}
          </p>
          <Tipped
            id={tipId("map_ask_again")}
            place="below-left"
            text={
              "Asks the backend for a fresh scroll — with the number in the box beside it, if " +
              "that box holds one, and with the search box's keywords and the dropdown's " +
              "projection when they hold something; " +
              "otherwise the plain drawer-opening ask. A map is never remembered between draws; " +
              "when a refusal stopped the last ask, this is the move once whatever was walking " +
              "has stopped."
            }
          >
            <button
              type="button"
              onClick={() => onAsk(buildAsk(rawQuery !== "" ? rawQuery : standingQuery))}
              disabled={!online}
            >
              ask again
            </button>
          </Tipped>
        </div>
      ) : posture === "empty" && map !== null ? (
        <div
          className="map-stage"
          data-posture="empty"
          data-nodes="0"
          data-edges="0"
          data-layout={map.layout}
          data-searched={map.searched}
          data-floor={map.min_cosine != null ? String(map.min_cosine) : ""}
          data-community-count={map.community_count != null ? String(map.community_count) : ""}
          data-noise-count={map.noise_count != null ? String(map.noise_count) : ""}
        >
          {rebuilding ? (
            // ADR-193: an empty frame is still a frame, and re-asking over it (a lowered floor,
            // a new word, `reset`) repaints too — the sentence says the wait is on and the
            // emptiness on screen is the answer BEFORE this one, not this one's verdict yet.
            <p className="map-note map-rebuild" role="status" data-rebuild="on">
              rebuilding the view — the collection is being scrolled and laid out again. what
              is on screen until the new map lands is the previous answer.
            </p>
          ) : null}
          <p className="map-note">
            {map.searched !== "" && map.min_cosine != null && map.search_kept === 0
              ? // ADR-178's third empty answer: the collection and the index are NOT the
                // culprit here — the person's own floor is, and the sentence says so with
                // the frame's own receipts. An unanswerable-looking blank screen with a
                // number that explains itself is the refusal-is-shown law, one filter deep.
                `the search "${map.searched}" ranked ${map.search_files ?? 0} files, and none of them reaches your cosine floor ${map.min_cosine} — lower the floor or change the words.`
              : map.points === 0
                ? "the collection holds 0 points — nothing has been indexed into it, so there is nothing to plot. Press index on a folder in the Documents panel."
                : `the collection holds ${map.points} points, but no indexed file row claims them — nothing to plot. Press index on their folder first.`}
          </p>
          {lastSentence !== null ? <p className="map-sentence">the backend&apos;s last sentence was: {lastSentence}</p> : null}
        </div>
      ) : map !== null ? (
        <div
          className="map-stage"
          data-posture="map"
          data-nodes={String(map?.nodes.length ?? 0)}
          data-edges={String(edgeCount)}
          data-layout={map?.layout ?? "pca"}
          data-searched={map?.searched ?? ""}
          data-floor={map?.min_cosine != null ? String(map.min_cosine) : ""}
          data-community-count={map?.community_count != null ? String(map.community_count) : ""}
          data-noise-count={map?.noise_count != null ? String(map.noise_count) : ""}
          ref={stageRef}
        >
          {rebuilding ? (
            // ADR-193, and the sentence the person asked for: a search, a reset, a projection
            // change or a cap press re-asks the whole read, and until its frame lands the sky
            // under this line is the PREVIOUS answer — the canvas is not blanked and no
            // optimistic repaint is painted (the disabled-button law's shape, one layer up:
            // the wait is stated, never performed). `role="status"` announces it politely;
            // the pulsing dot is CSS on the existing `caret` keyframes, not a new machine.
            <p className="map-note map-rebuild" role="status" data-rebuild="on">
              rebuilding the view — the collection is being scrolled and laid out again. what
              is on screen until the new map lands is the previous answer.
            </p>
          ) : null}
          {sceneFailed ? (
            <p className="map-note">
              this window could not start WebGL, so the stars cannot be drawn here — the numbers
              below are the frame&apos;s own, and the Documents panel lists the same files.
            </p>
          ) : (
            // The slot the page's one shared renderer mounts its canvas into (D2 fix,
            // 2026-11-12, mapscene.ts): the static tier renders a div, the live tier sees a
            // canvas child — `aside.map canvas` selectors hold either way.
            <div ref={slotRef} className="map-canvas-slot" aria-hidden="true" />
          )}
          <p className="map-state" data-state="map">
            {`${map?.nodes.length ?? 0} file${map?.nodes.length === 1 ? "" : "s"} plotted from ${map?.points ?? 0} point${map?.points === 1 ? "" : "s"}` +
              // (E6) No rounding here any more: the count is already the pair count, so the
              // sentence and the `data-edges` attribute wear the SAME integer by construction.
              `${edgeCount > 0 ? ` · ${edgeCount} link${edgeCount === 1 ? "" : "s"}` : " · no pair clears the similarity floor"}`}
            {map?.truncated ? " · the corpus is larger than this map: the node cap cut it" : ""}
            {/*
              ADR-174's two clauses, both receipts rather than narration. The search clause
              prints the frame's OWN ranking numbers — how many files the ranking covered and
              the best cosine it saw — because no score floor was chosen (the measured on/off
              bands overlap), so the number beside the claim is what the person judges. The
              echo clause fires only when the layout that DREW differs from what the select
              holds: the fallback the backend chose honestly says so here instead of leaving
              the dropdown to imply a picture that was never drawn. A frame whose layout
              matches the dropdown adds
              neither clause — absence is information, and 171's byte-identity between
              postures still holds for it.
            */}
            {map && map.searched !== ""
              ? ` · search "${map.searched}" ranked ${map.search_files ?? 0} file${map.search_files === 1 ? "" : "s"}` +
                // ADR-178's clause between the two 174 receipts: the frame's OWN kept count
                // and the floor that produced it — never recomputed panel-side. Between
                // "ranked" and "best cosine" is where the floor's cut sits in the sentence,
                // so the line reads as one arithmetic the person can check: 250 ranked, 14
                // cleared the floor, N drawn (the cap may still have cut, and `truncated`
                // beside it says whether it did).
                `${map.min_cosine != null && map.search_kept != null ? `, ${map.search_kept} at or above cosine ${map.min_cosine}` : ""}` +
                `${map.search_best !== null && map.search_best !== undefined ? `, best cosine ${map.search_best.toFixed(2)}` : ""}`
              : ""}
            {map && map.layout !== layoutDraft ? ` · drawn by ${map.layout}` : ""}
            {/*
              ADR-180's receipts clause, last in the line and only while the partition RAN:
              the frame's own corpus-wide counts, never recounted from the drawn stars. A
              plain frame that got no partition adds nothing — absence is information, the
              same shape the search receipts keep — and a zero-count frame says "0 galaxies"
              out loud, because that zero IS the answer the clustering gave.
            */}
            {map?.community_count != null
              ? ` · ${map.community_count} galax${map.community_count === 1 ? "y" : "ies"}, ${map.noise_count ?? 0} field star${map.noise_count === 1 ? "" : "s"}`
              : ""}
          </p>
          {/*
            ADR-181: the colour-dot line this place held — ADR-180's legend, and before it
            the 176/177 distance strip — is GONE, the person's ask verbatim: "at the bottom
            of the map view remove the line with the color dots and colors explanation". The
            counts that line echoed stay where they always were: the stage's
            `data-community-count`/`data-noise-count` attributes and the stats clause above,
            read straight off the frame. The colour itself stays in the sky — `mapcolors.ts`
            is still the shader's single K-step source, now its only painter — and a star's
            galaxy still explains itself in the hover tip. Nothing is drawn in this place.
          */}
          <p className="map-hint">
            drag to turn, wheel to come closer — the slow spin waits once you move it yourself
            — and clicking a star hands that file to the application your Windows binds to its
            extension. The backend answers with its own sentence; nothing in this app opens a
            file by itself.
          </p>
          {openNote !== null ? <p className="map-sentence">{openNote}</p> : null}
          {lastSentence !== null ? (
            <p className="map-sentence">the backend&apos;s last sentence was: {lastSentence}</p>
          ) : null}
          {hovered !== null ? (
            <div className="map-tip" style={{ left: hovered.x, top: hovered.y }}>
              <strong>{hovered.node.path.split(/[\\/]/).pop()}</strong>
              <span>{hovered.node.path}</span>
              <span>
                {hovered.node.status} · {hovered.node.chunks} chunk{hovered.node.chunks === 1 ? "" : "s"} ·{" "}
                {hovered.node.size.toLocaleString()} bytes ·{" "}
                {/* ADR-180: the star's community, 1-based for the eye — galaxy 1 is the
                    biggest, the same order the K-step rainbow walks — with the frame's own K
                    beside it (ADR-181 retired the legend line, so this tip is where the
                    galaxy word lives on the screen). ADR-176's distance survives as a number
                    the hover can still check, even though it no longer paints: the frame
                    measured it, so the frame prints it. */}
                {hovered.node.community >= 0
                  ? `galaxy ${hovered.node.community + 1}${map?.community_count != null ? ` of ${map.community_count}` : ""}`
                  : "field star, no galaxy"}{" "}
                · distance {hovered.node.distance.toFixed(2)}
                {hovered.node.neighbours.length > 0
                  ? ` · nearest ${hovered.node.neighbours[0].path.split(/[\\/]/).pop()} at ${hovered.node.neighbours[0].sim.toFixed(2)}`
                  : " · no neighbour above the floor"}
              </span>
            </div>
          ) : null}
        </div>
      ) : null}
    </aside>
  );
}
