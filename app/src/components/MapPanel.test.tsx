import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { MapPanel, searchAskQuery } from "./MapPanel";
import type { DocumentsMap, DocumentsMapNode, DocumentsProgress } from "../lib/protocol";
import { duplicateTooltipIds, untippedControls } from "../lib/tipAudit";

/**
 * The tenth drawer, rendered to a string — no jsdom, same posture as `DocumentsPanel.test.tsx`.
 * What a static render CAN pin here is which sentence the panel emits for which frame and which
 * posture it chose; the stage's `data-*` attributes are pinned because the window probe reads
 * them as its oracle for "the right stars are here" (ADR-170, widened by 174/178/180), so they
 * must describe the FRAME, not the WebGL that may or may not have started under them.
 *
 * The `expanded` posture (ADR-171) is pinned here only as markup — the attribute, the label flip,
 * and the byte-identity of the frame's own numbers between postures. That identity is the
 * no-fresh-ask law, and it can only be pinned statically: the live tier could re-ask behind its
 * own back and still print matching numbers. What the static tier cannot pin is the geometry —
 * a string has no box — so "covers the whole surface" is measured in the window, never here.
 *
 * What a static render cannot pin, named rather than hidden: the scene itself (no WebGL under
 * `renderToStaticMarkup`, and no test here wants a GPU), the hover tip and the `opening …` note —
 * both live only inside pointer callbacks — and the press on a star, which no script may ever
 * make at all, because it hands a real file to a real application (ADR-170's probe law). The
 * star press is pinned at the wire end (`test_server_ws.py` answers `documents.open_file` with
 * `startfile` faked) and its refusal sentences at service depth; the drawer's own geometry is
 * what the live window probe measures, never clicked.
 */
function render(
  over: {
    map?: DocumentsMap | null;
    progress?: DocumentsProgress | null;
    online?: boolean;
    expanded?: boolean;
    rebuilding?: boolean;
  } = {},
): string {
  return renderToStaticMarkup(
    <MapPanel
      map={over.map ?? null}
      progress={over.progress ?? null}
      online={over.online ?? true}
      expanded={over.expanded ?? false}
      rebuilding={over.rebuilding ?? false}
      onOpenFile={vi.fn()}
      onAsk={vi.fn()}
      onClose={vi.fn()}
      onToggleExpanded={vi.fn()}
    />,
  );
}

function node(over: Partial<DocumentsMapNode> = {}): DocumentsMapNode {
  return {
    path: "D:/docs/alpha.md",
    root: "D:/docs",
    x: 0.9,
    y: -0.1,
    z: 0.4,
    chunks: 4,
    size: 2048,
    status: "indexed",
    // ADR-176's `distance` still rides every node off the wire (required, so every fixture
    // spells it — 174's fixture law), though ADR-180 took it off the colour: the tooltip
    // prints it and no star or legend paints from it any more.
    distance: 0.07,
    // ADR-180: the community id rides every node the same required way; the plain fixture
    // spells the NOISE id (-1: no galaxy claimed it), because a frame omitting the field is
    // a frame the backend never answers — and tsc reddened exactly on these lines.
    community: -1,
    neighbours: [],
    ...over,
  };
}

function frame(over: Partial<DocumentsMap> = {}): DocumentsMap {
  // ADR-174 grew the frame: `layout`/`searched` ride the wire ALWAYS (non-null defaults),
  // while the ranking receipt is optional and rides only while a search ran. ADR-180 moved
  // the plain-frame default to "galaxies" — the value an untouched dropdown holds and the
  // value the bare `documents.map` ask now names — so the default frame MATCHES the select's
  // default and renders with no `drawn by` echo clause (the tests that pin the echo hand it
  // a mismatch themselves). The partition receipts stay optional here: absence is the
  // no-clustering-ran posture, and the legend tests pass them explicitly.
  return {
    nodes: [node()],
    points: 5,
    truncated: false,
    layout: "galaxies",
    searched: "",
    ...over,
  };
}

function sentence(detail: string): DocumentsProgress {
  return {
    root: "",
    status: "failed",
    path: "",
    seen: 0,
    indexed: 0,
    unchanged: 0,
    skipped: 0,
    chunks: 0,
    failures: 0,
    detail,
  };
}

describe("the map drawer", () => {
  it("says the backend is not answering before it says anything about the corpus", () => {
    const html = render({ online: false, map: frame() });
    expect(html).toContain("The backend is not answering");
    // Even with a frame in hand, offline draws no stage: the attributes would describe a frame
    // the window cannot currently ask for, and the probe must not read geometry it cannot freshen.
    // (D2, 2026-11-12: the canvas is no longer a static element - the drawer renders a slot and
    // the page's ONE shared renderer mounts its canvas into it at the live tier. The shape string
    // moved with the mechanism; the law - offline draws no stage - stands.)
    expect(html).not.toContain("data-posture");
    expect(html).not.toContain("map-canvas-slot");
  });

  it("draws the asking posture for a null map, and offers the same ask that opening sent", () => {
    const html = render();
    expect(html).toContain('data-posture="asking"');
    expect(html).toContain("asking the collection — one scroll of every point, then the projection.");
    expect(html).toContain(">ask again<");
    // Null is "not asked for yet", never "the corpus is empty": no empty-corpus sentence here.
    expect(html).not.toContain("nothing has been indexed");
  });

  it("says the view is being rebuilt, but only over a screen that has an old frame under it (ADR-193)", () => {
    // The person's ask, verbatim (2026-11-15): "in the map view i want a message while the
    // visualization is reconstructed (when changing view mode or after performing a keyword
    // search or a reset so the user know what's going on)". The mark is the fold's (the
    // reducer pins keep it honest); what is pinned HERE is which postures draw the sentence:
    // `map` and `empty` — the two postures whose pixels are a PREVIOUS frame still standing
    // while the new one is computed. `asking` already says its own sentence and must not
    // grow a second, and `offline` draws no stage at all. The sentence names the truth of
    // the pixels: the stars on screen are the answer BEFORE this one.
    const withFrame = frame();
    const rebuilt = render({ map: withFrame, rebuilding: true });
    expect(rebuilt).toContain('data-rebuild="on"');
    expect(rebuilt).toContain(
      "rebuilding the view — the collection is being scrolled and laid out again. what is on screen until the new map lands is the previous answer.",
    );
    // `role="status"` so a screen reader hears the sentence when it appears — the 191 bubble
    // family, the polite sibling: this one announces work, it does not report a problem.
    expect(rebuilt).toContain('role="status"');
    // The same frame with nobody waiting draws no sentence — the note may never lie about a
    // rebuild this window did not ask for.
    const still = render({ map: withFrame, rebuilding: false });
    expect(still).not.toContain("data-rebuild");
    expect(still).not.toContain("rebuilding the view");

    // The empty posture has an old answer too — an empty frame is still a frame, and a
    // floor lowered and re-asked repaints over it.
    const emptying = render({ map: frame({ nodes: [], points: 0 }), rebuilding: true });
    expect(emptying).toContain('data-rebuild="on"');
    expect(emptying).toContain("rebuilding the view");

    // The asking posture already carries the wait sentence — no duplicate second note.
    const asking = render({ rebuilding: true });
    expect(asking).toContain('data-posture="asking"');
    expect(asking).toContain("asking the collection — one scroll of every point");
    expect(asking).not.toContain("data-rebuild");

    // Offline draws no stage and no note about a rebuild nothing can answer.
    const offline = render({ online: false, map: withFrame, rebuilding: true });
    expect(offline).not.toContain("data-rebuild");
    expect(offline).not.toContain("rebuilding the view");
  });

  it("labels a progress sentence as the backend's last sentence, never as this ask's answer", () => {
    // The progress frame names no press, so the panel must not claim the line answers THIS ask —
    // the same honesty DocumentsPanel learned for the walk's live line.
    const html = render({ progress: sentence("the map could not read the collection: refused") });
    // (Static markup escapes the apostrophe — `&#x27;`, the 167 scar — so the span asserted here
    // is written the way the page actually emits it.)
    expect(html).toContain(
      "the backend&#x27;s last sentence was: the map could not read the collection: refused",
    );
    // And a progress frame with no sentence prints no sentence line at all — asserted with the
    // escaped spelling, because a raw apostrophe in a `not.toContain` would pass on its own silence.
    expect(render({ progress: sentence("") })).not.toContain("the backend&#x27;s last sentence was");
  });

  it("splits the empty posture on the frame's own receipt: 0 points versus points with no rows", () => {
    const barren = render({ map: frame({ nodes: [], points: 0 }) });
    expect(barren).toContain('data-posture="empty"');
    expect(barren).toContain("the collection holds 0 points — nothing has been indexed into it");
    // The other emptiness is the real diagnostic: the collection speaks, but no file row claims
    // the speech — the panel sends the person to the Documents panel instead of shrugging.
    const orphaned = render({ map: frame({ nodes: [], points: 7 }) });
    expect(orphaned).toContain("the collection holds 7 points, but no indexed file row claims them");
    for (const html of [barren, orphaned]) {
      expect(html).toContain('data-nodes="0"');
      expect(html).toContain('data-edges="0"');
    }
  });

  it("draws the frame's own numbers beside the canvas — the stats survive a GPU that will not start", () => {
    const a = node({
      path: "D:/docs/alpha.md",
      neighbours: [{ path: "D:/docs/beta.md", sim: 0.82 }],
    });
    const b = node({
      path: "D:/docs/beta.md",
      x: -0.5,
      y: 0.6,
      z: 0.1,
      neighbours: [
        { path: "D:/docs/alpha.md", sim: 0.82 },
        { path: "D:/notes/gamma.txt", sim: 0.41 },
      ],
    });
    const c = node({
      path: "D:/notes/gamma.txt",
      root: "D:/notes",
      x: 0.2,
      y: 0.2,
      z: -0.95,
      status: "failed",
      neighbours: [{ path: "D:/docs/beta.md", sim: 0.41 }],
    });
    // The two 174 frame facts ride hand-built literals too — the wire carries `layout` and
    // `searched` even for a plain unsearched map, so a fake frame that omits them is a frame
    // the backend never answers. (The `frame()` helper carries them, at ADR-180's default;
    // these are its callers.)
    const html = render({
      map: { nodes: [a, b, c], points: 9, truncated: false, layout: "galaxies", searched: "" },
    });
    expect(html).toContain('data-posture="map"');
    expect(html).toContain('data-nodes="3"');
    // Three directed neighbour rows, one link each counted twice by the frame: the drawer halves.
    expect(html).toContain('data-edges="2"');
    // The static tier sees the SLOT, not a canvas: the canvas belongs to the page's one shared
    // renderer (D2 fix, 2026-11-12), which mounts it here only at the live tier. The stage
    // reserves the place; whether WebGL ever starts is a live fact the failure note carries.
    expect(html).toContain('class="map-canvas-slot"');
    expect(html).toContain("3 files plotted from 9 points · 2 links");
  });

  it("keeps singular counts singular and says so when no pair clears the floor", () => {
    const html = render({
      map: { nodes: [node()], points: 1, truncated: false, layout: "galaxies", searched: "" },
    });
    expect(html).toContain('data-nodes="1"');
    expect(html).toContain('data-edges="0"');
    expect(html).toContain("1 file plotted from 1 point · no pair clears the similarity floor");
  });

  it("counts an asymmetric neighbour pair ONCE — the count is pairs, never half-links (E6)", () => {
    // (E6, 2026-11-12 audit) Each node's `neighbours` is its OWN capped top-K list, so one end
    // of a pair can name the other while the other end's cap cut it. The sum-of-degrees/2 then
    // lands on a FRACTION — the attribute read "12.5" while the sentence beside it printed a
    // rounded 13, the same line disagreeing with itself. The drawing shows UNIQUE unordered
    // pairs (one line between two balls whichever end names it, mapscene.ts); the count now
    // counts exactly that, so both numbers wear the same integer.
    const oneWay = render({
      map: frame({
        nodes: [
          node({ path: "D:/docs/alpha.md", neighbours: [{ path: "D:/docs/beta.md", sim: 0.9 }] }),
          node({ path: "D:/docs/beta.md", neighbours: [] }),
        ],
        points: 6,
      }),
    });
    expect(oneWay).toContain('data-edges="1"');
    expect(oneWay).toContain("2 files plotted from 6 points · 1 link");
    // And the symmetric pair the frame usually ships still counts once, not twice.
    const bothWays = render({
      map: frame({
        nodes: [
          node({ path: "D:/docs/alpha.md", neighbours: [{ path: "D:/docs/beta.md", sim: 0.9 }] }),
          node({ path: "D:/docs/beta.md", neighbours: [{ path: "D:/docs/alpha.md", sim: 0.9 }] }),
        ],
        points: 6,
      }),
    });
    expect(bothWays).toContain('data-edges="1"');
  });

  it("says out loud when the node cap cut the corpus, instead of drawing a favourite subset", () => {
    const html = render({ map: frame({ points: 611, truncated: true }) });
    expect(html).toContain("the corpus is larger than this map: the node cap cut it");
    // And a whole corpus says that sentence's absence — the receipt reads both ways.
    expect(render({ map: frame({ points: 611, truncated: false }) })).not.toContain(
      "the node cap cut it",
    );
  });

  it("prints the press law over the stars: a click launches the person's own application", () => {
    const html = render({ map: frame() });
    expect(html).toContain("clicking a star hands that file to the");
    expect(html).toContain("application your Windows binds to its extension");
    expect(html).toContain("nothing in this app opens a file by itself");
  });

  it("closes with its own header button in every posture", () => {
    for (const html of [
      render({ online: false }),
      render(),
      render({ map: frame({ nodes: [], points: 0 }) }),
      render({ map: frame() }),
    ]) {
      expect(html).toContain(">close<");
    }
  });

  it("offers an expand beside the close in every posture, tipped like every other control", () => {
    // ADR-171: the posture is display-only, but the affordance exists in EVERY posture —
    // offline and asking widen too, because the header is the only chrome and it lies about
    // nothing. `data-expand` is the window oracle (170's attribute law: the label is for the
    // person, the attribute is for the probe).
    for (const html of [
      render({ online: false }),
      render(),
      render({ map: frame({ nodes: [], points: 0 }) }),
      render({ map: frame() }),
    ]) {
      expect(html).toContain('data-expand="off"');
      expect(html).toContain(">expand<");
      expect(html).not.toContain('data-expanded="on"');
      // "beside" is an order fact, and the static markup preserves document order: the expand
      // wrapper is emitted between the h2 and the close wrapper — never after the close.
      expect(html.indexOf('data-expand="off"')).toBeLessThan(html.indexOf(">close<"));
      expect(untippedControls(html)).toEqual([]);
    }
  });

  it("the expanded posture flips the attribute and the label, never the frame", () => {
    // The one thing the widened map must never claim: a fresh ask. The posture attributes and
    // the stats sentence are byte-identical to the drawer render of the same frame — the same
    // held frame painted over a bigger surface is the whole act (168's posture law again).
    const widenedFrame = frame({ nodes: [node(), node({ path: "D:/docs/beta.md" })], points: 9 });
    const widened = render({ map: widenedFrame, expanded: true });
    const drawer = render({ map: widenedFrame });
    expect(widened).toContain('data-expanded="on"');
    expect(widened).toContain('data-expand="on"');
    expect(widened).toContain(">collapse<");
    expect(widened).not.toContain(">expand<");
    for (const attr of ['data-posture="map"', 'data-nodes="2"', 'data-edges="0"']) {
      expect(widened).toContain(attr);
      expect(drawer).toContain(attr);
    }
    const stats = (html: string) => html.match(/<p class="map-state"[^>]*>([^<]*)</)?.[1];
    expect(stats(widened)).toEqual(stats(drawer));
    expect(stats(widened)).toBe("2 files plotted from 9 points · no pair clears the similarity floor");
  });

  describe("the cap box (ADR-173)", () => {
    it("draws the cap box beside the expand, in every posture, wearing the wire's own bounds", () => {
      // The ask, verbatim: "an imput box near the expand/collapse button ... where i can set
      // the max number of balls". The bounds on the box mirror `DocumentsMapCommand`'s
      // `ge=1, le=2000` — the SAME numbers the wire already carried since 170, restated not
      // re-litigated — because a box that accepts what the wire will refuse is a box that lies.
      for (const html of [
        render({ online: false }),
        render(),
        render({ map: frame({ nodes: [], points: 0 }) }),
        render({ map: frame() }),
      ]) {
        expect(html).toMatch(/<input[^>]*type="number"[^>]*data-cap|<input[^>]*data-cap[^>]*type="number"/);
        expect(html).toContain('min="1"');
        expect(html).toContain('max="2000"');
        expect(html).toContain('data-cap-set');
        expect(html).toContain(">set<");
      }
      // "beside" is an order fact and the markup preserves document order: expand, then the box,
      // then close — the person's words put it near the buttons, not in the body.
      const html = render({ map: frame() });
      expect(html.indexOf('data-expand')).toBeLessThan(html.indexOf("data-cap"));
      expect(html.indexOf("data-cap-set")).toBeLessThan(html.indexOf(">close<"));
    });

    it("refuses `set` until a cap is actually typed — refused-but-reachable, never hidden (168)", () => {
      // The initial static render holds no draft, so `set` starts disabled; the ENABLED posture
      // needs a typed value, which is a gesture — no jsdom clicks here — so the live tier pins
      // enabled-then-typed, and the window probe answers 50 with data-nodes="50". What IS pinned
      // statically is both refusals: no draft (this render), and no socket (offline refuses the
      // box too, like every live control in this drawer).
      expect(render({ map: frame() })).toMatch(/<button[^>]*data-cap-set[^>]*disabled/);
      expect(render({ online: false })).toMatch(/<input[^>]*data-cap[^>]*disabled/);
    });

    it("says in its own words what the press asks and what the box forgets", () => {
      // The bubbles carry the laws, because the bubbles are where the why lives (tipAudit's own
      // docstring): set presses ONE `documents.map` read — the map ask the drawer has always
      // been allowed — one parameter wider; and closing forgets the number (170's freshness:
      // a fresh drawer asks fresh, at the default).
      const html = render({ map: frame() });
      expect(html).toContain("the same read that opening this drawer sends");
      expect(html).toContain("closing this drawer forgets the number");
    });

    it("the hint tells the person the spin waits for them, and ask-again names the box", () => {
      // 167's law: the words move WITH the mechanism. The spin-stop and the box-cap are both
      // invisible to a static render as behaviour — what IS pinned here is that the panel says
      // both laws in its own sentences, so the behaviour never outlives its explanation.
      const drawn = render({ map: frame() });
      expect(drawn).toContain("the slow spin waits once you move it yourself");
      const asking = render();
      expect(asking).toContain("with the number in the box beside it, if that box holds one");
    });
  });

  describe("the search box and the projection dropdown (ADR-174)", () => {
    it("draws a keywords box with its button LEFT of expand, in every posture, wearing the wire's 400-char bound", () => {
      // The person's words, verbatim: "a new text input box with a serach button next to it
      // located at left of the expand button". "Left of" is a document-order fact the static
      // markup preserves, so it is pinned here AND as pixels in the window tier. `maxlength`
      // mirrors `DocumentsMapCommand.query`'s `max_length=400` (`rag/search.py`'s law restated:
      // a box that accepts what the wire refuses is a box that lies — 173's cap lesson).
      for (const html of [
        render({ online: false }),
        render(),
        render({ map: frame({ nodes: [], points: 0 }) }),
        render({ map: frame() }),
      ]) {
        expect(html).toMatch(
          /<input[^>]*type="text"[^>]*data-search|<input[^>]*data-search[^>]*type="text"/,
        );
        // The 400 rides in EITHER spelling, because the two tiers spell the same attribute
        // differently and the first green run proved which is which: `renderToStaticMarkup`
        // writes this JSX attribute camel-cased (`maxLength="400"`, visible in its own dump),
        // while the live DOM lowercases every attribute name, which is what the window tier
        // reads. Pinning one exact case here would make the test a React-serialiser pin
        // instead of a wire mirror; both spellings are 400 or nothing.
        expect(html).toMatch(/<input[^>]*(maxLength|maxlength)="400"/);
        expect(html).toContain("data-search-submit");
        expect(html).toContain(">search<");
      }
      // The order pins name whole attribute spellings, never prefixes: the first take of this
      // test failed on its own oracle, because `indexOf("data-expand")` matched the ASIDE's
      // `data-expanded="off"` (index 50) long before the button, and an order test that
      // compares the panel element to the search box proves nothing. `data-expand="off"` is
      // the button's own attribute — the aside's spelling has two more letters before the `=`.
      const html = render({ map: frame() });
      expect(html.indexOf('data-search="true"')).toBeLessThan(html.indexOf('data-expand="off"'));
    });

    it("draws the projection select between expand and the cap box, with exactly the four the math draws", () => {
      // The ask, verbatim: "a dropdown list in the map view (located left to the \"cap\" imput
      // box) where we can choose between PCA, t-sne or UMAP". ADR-180 added the FOURTH word,
      // `galaxies`, and moved the default onto it — the wire's default and the select's own
      // draft move together, and this tier pins both the set and the held option. The four
      // spellings are `events.MapLayout` / `rag/map.py`'s LAYOUTS — the backend tier pins
      // those two sets equal; this pins the dropdown to offer exactly that set and no fifth.
      for (const html of [
        render({ online: false }),
        render(),
        render({ map: frame() }),
      ]) {
        expect(html).toMatch(/<select[^>]*data-layout-choice|data-layout-choice[^>]*<\/select>/);
        for (const value of ["pca", "tsne", "umap", "galaxies"]) {
          expect(html).toContain(`value="${value}"`);
        }
        expect(html).not.toContain('value="kde"');
        expect(html).toContain(">galaxies</option>");
        // ADR-180's default move pinned AT THE BOX: the option the static render holds is the
        // wire's default, and the stats' echo clause stays silent only while select and frame
        // agree (the `not.toContain("drawn by")` pin in the receipt test below is the other
        // half). React marks the held option with `selected`; where the serialiser puts that
        // attribute beside `value` is the serialiser's business, so the pin takes either order.
        expect(html).toMatch(/value="galaxies"[^>]*selected|selected[^>]*value="galaxies"/);
      }
      // Same whole-attribute discipline as the search pin above: the button's own
      // `data-expand="off"`, and `data-cap="true"` (the cap INPUT, not `data-cap-set`, which
      // shares its prefix and would make the pin true of the wrong control).
      const html = render({ map: frame() });
      expect(html.indexOf('data-expand="off"')).toBeLessThan(html.indexOf("data-layout-choice"));
      expect(html.indexOf("data-layout-choice")).toBeLessThan(html.indexOf('data-cap="true"'));
    });

    it("refuses `search` until the box holds keywords — or there is a standing search to honestly clear", () => {
      // 168's refused-but-reachable law on the new form. Two refusals pinned: no draft typed
      // (disabled), and the socket down (the whole box goes disabled like every live control
      // here). And the ENABLED posture the gesture-less static tier CAN show: the box empty
      // but a searched frame standing — `search` then means CLEAR, and a disabled clear would
      // strand the person in a filter they cannot leave without closing the drawer.
      expect(render({ map: frame() })).toMatch(/<button[^>]*data-search-submit[^>]*disabled/);
      expect(render({ online: false })).toMatch(/<input[^>]*data-search[^>]*disabled/);
      const cleared = render({ map: frame({ searched: "lane keeping" }) });
      expect(cleared).toMatch(/<button[^>]*data-search-submit(?![^>]*disabled)[^>]*>/);
    });

    it("prints the search receipt beside the claim and the drawn-layout echo on the stage", () => {
      // The frame answers WHICH slice it drew and WHICH projection drew it; the panel repeats
      // both rather than letting the person infer. `searched`/`layout` become probe oracles
      // (170's attribute law); the sentence carries the number beside the claim (161/162) —
      // no score floor was chosen, so the best cosine is what the person judges against.
      const searched = render({
        map: frame({
          nodes: [node(), node({ path: "D:/docs/beta.md" })],
          points: 12,
          searched: "lane keeping",
          search_files: 522,
          search_best: 0.9437,
          layout: "tsne",
        }),
      });
      expect(searched).toContain('data-searched="lane keeping"');
      expect(searched).toContain('data-layout="tsne"');
      // The quotes arrive HTML-escaped in this tier: `renderToStaticMarkup` escapes `"` inside
      // text nodes to `&quot;`, which the browser shows as plain quotes and the window tier
      // reads back through innerText. The escape is the instrument's dialect, not the panel's —
      // the sentence the person sees starts with `search "`.
      expect(searched).toContain(
        'search &quot;lane keeping&quot; ranked 522 files, best cosine 0.94',
      );
      // The echo sentence fires when the DRAWN layout differs from what the select holds —
      // a static render's select always starts at the wire default (ADR-180 moved it to
      // "galaxies"), so a tsne frame IS the mismatch posture this sentence exists to name
      // (the ask-mismatch posture is a gesture, pinned live; the tiny-cloud FALLBACK echo is
      // pinned at the backend tier).
      expect(searched).toContain("drawn by tsne");
      // A plain unsearched pca frame adds NEITHER clause — the stats sentence stays exactly
      // what 171/173 pinned it as, absence included being information. The absence is pinned
      // on the CLAUSES, not on their loose words: the bubbles are drawn in every posture and
      // their own laws say "ranked" and "drew" all by themselves, so a `not.toContain` on a
      // single word would test the bubbles, not the receipt. The clause shapes are what the
      // panel adds and what a searched frame showed.
      const plain = render({ map: frame() });
      // ...and the shapes, not the words: the map_search bubble is drawn in EVERY posture and
      // its own law contains "the best cosine it saw", so the receipt is pinned by the shapes
      // only a rendered frame can produce — a number after the word, a quote after `search`.
      expect(plain).not.toContain("drawn by");
      expect(plain).not.toMatch(/ranked \d+ file/);
      expect(plain).not.toMatch(/best cosine \d/);
      expect(plain).not.toContain("search &quot;");
    });

    it("the bubbles say what the search does NOT do and what the echo means", () => {
      // tipAudit's own doctrine: the laws live IN the bubbles. The search embeds keywords
      // the same way the indexer embedded the files — it reads the collection and adds
      // nothing to it, never the chat model, and opens no file; the dropdown's bubble carries
      // the echo law (the frame says which projection DREW; too small a cloud falls back to
      // pca and the sentence says so) so the mechanism never outlives its explanation.
      const html = render({ map: frame() });
      expect(html).toContain("same embedding your indexed files already use");
      expect(html).toContain("indexes nothing, adds nothing, opens nothing");
      expect(html).toContain("which projection ACTUALLY drew");
      expect(html).toContain("falls back to pca and says so");
    });
  });

  describe("the cosine floor box (ADR-178)", () => {
    it("draws the floor box inside the search form in every posture, wearing the wire's cosine bounds", () => {
      // The ask, verbatim: "the number of file plotted [should] be updated after a
      // search/filter and a redraw of the map" — and only a floor can make the count answer
      // a filter, so the person typed the floor is the whole design (174's no-floor law:
      // the machine picks no cutoff). The box lives INSIDE the search form — keywords,
      // floor, search button, one submit — and `min="-1" max="1"` restates
      // `DocumentsMapCommand.min_cosine`'s `ge=-1, le=1` for 173's reason: a box that can
      // offer what the wire refuses is a box that lies.
      for (const html of [
        render({ online: false }),
        render(),
        render({ map: frame({ nodes: [], points: 0 }) }),
        render({ map: frame() }),
      ]) {
        expect(html).toMatch(
          /<input[^>]*type="number"[^>]*data-floor-input|<input[^>]*data-floor-input[^>]*type="number"/,
        );
        expect(html).toContain('min="-1"');
        expect(html).toContain('max="1"');
        // ADR-181: the box OPENS at the person's default — "also set the \"floor\" value to a
        // default value of 0.55". The default lives in the BOX's draft, never at the wire door
        // (`min_cosine`'s default stays None): an emptied box must still send nothing, or 178's
        // empty-box-is-no-floor exit dies wearing a pre-filled number.
        expect(html).toMatch(/data-floor-input[^>]*value="0\.55"/);
      }
      expect(render({ online: false })).toMatch(/<input[^>]*data-floor-input[^>]*disabled/);
      // Document order: keywords box, then the floor, then the button, then ADR-181's reset
      // "next to the searcg button" — and the whole form stays LEFT of expand, exactly where
      // 174 pinned it.
      const html = render({ map: frame() });
      expect(html.indexOf('data-search="true"')).toBeLessThan(html.indexOf("data-floor-input"));
      expect(html.indexOf("data-floor-input")).toBeLessThan(html.indexOf("data-search-submit"));
      expect(html.indexOf("data-search-submit")).toBeLessThan(html.indexOf("data-search-reset"));
      expect(html.indexOf("data-search-reset")).toBeLessThan(html.indexOf('data-expand="off"'));
    });

    it("stands the reset button beside search: refused when nothing stands to reset, reachable when something does", () => {
      // The ADR-181 ask, verbatim: "I woud like a reset button located next to the searcg
      // button to reset the search results in the map panel". It rides 168's
      // refused-but-reachable law like every other press in this drawer: it dims only when
      // NOTHING stands to reset — empty keywords draft, floor draft at the default, and no
      // search on screen — and while a search stands it is reachable whatever the boxes hold,
      // because lifting a standing filter must never strand. Offline dims it with the drawer.
      const plain = render({ map: frame() });
      expect(plain).toContain("data-search-reset");
      expect(plain).toMatch(/<button[^>]*data-search-reset[^>]*disabled/);
      const searched = render({
        map: frame({ searched: "report", search_files: 250, search_best: 0.54 }),
      });
      const searchedButton = searched.match(/<button[^>]*data-search-reset[^>]*>/)?.[0] ?? "";
      expect(searchedButton).not.toBe("");
      expect(searchedButton).not.toContain("disabled");
      expect(render({ online: false })).toMatch(/<button[^>]*data-search-reset[^>]*disabled/);
    });

    it("prints the floor's receipts on the frame it applied to — kept count and floor echo", () => {
      // The frame carries two new receipts (min_cosine echoes the floor that RAN,
      // search_kept counts what cleared it before the cap); the sentence places them between
      // the ranked count and the best cosine, and the PLOTTED count clause — the person's
      // actual ask — is the same `nodes.length` that was always printed, now answering a
      // set the floor actually cut. The numbers are the frame's, never the panel's arithmetic.
      const floored = render({
        map: frame({
          nodes: [node(), node({ path: "D:/docs/beta.md" })],
          points: 12,
          searched: "report",
          search_files: 250,
          search_best: 0.54,
          search_kept: 14,
          min_cosine: 0.5,
        }),
      });
      expect(floored).toContain('data-floor="0.5"');
      expect(floored).toContain(
        'search &quot;report&quot; ranked 250 files, 14 at or above cosine 0.5, best cosine 0.54',
      );
      expect(floored).toContain(">2 files plotted from 12 points");
      // A searched frame with NO floor receipts keeps the clause exactly 174's — absence is
      // still information, and the echo law means a floor that never ran claims nothing.
      const unfloored = render({
        map: frame({
          nodes: [node()],
          points: 12,
          searched: "report",
          search_files: 250,
          search_best: 0.54,
        }),
      });
      expect(unfloored).not.toContain("at or above cosine");
      expect(unfloored).not.toMatch(/data-floor="[^"]/);
    });

    it("a floor that cleared nothing is its own honest sentence, not a broken map", () => {
      // The backend answers zero balls with the receipts standing (map.py tier pinned that);
      // the panel owes the empty posture a sentence that names the FLOOR as the cause — the
      // old empty sentences blame the collection or the index, and neither is true here.
      const emptied = render({
        map: frame({
          nodes: [],
          points: 300,
          searched: "nutella hazelnut",
          search_files: 250,
          search_best: 0.49,
          search_kept: 0,
          min_cosine: 0.9,
        }),
      });
      expect(emptied).toContain('data-posture="empty"');
      expect(emptied).toContain('data-floor="0.9"');
      expect(emptied).toContain(
        'the search &quot;nutella hazelnut&quot; ranked 250 files, and none of them ' +
          "reaches your cosine floor 0.9 — lower the floor or change the words",
      );
      // The blame-the-collection sentences stay for the postures they belong to. The
      // absence pin takes the SENTENCE's clause shape, not the loose words: the floor
      // bubble renders in every posture and its own law says "cosine floor", so a
      // `not.toContain` on that pair would be testing the bubbles — 174's own lesson
      // about pinning receipts by the shapes only a rendered frame produces.
      const ordinary = render({ map: frame({ nodes: [], points: 40 }) });
      expect(ordinary).toContain("no indexed file row claims them");
      expect(ordinary).not.toContain("reaches your cosine floor");
      expect(ordinary).toMatch(/data-floor=""/);
    });

    it("the bubbles say the number is the person's, what an empty box means, and what closing forgets", () => {
      // tipAudit's doctrine: the laws live IN the bubbles. 174's no-floor law is the load-
      // bearing one here — the floor exists because the PERSON typed it, and the bubble has
      // to say the machine chose nothing, or the box reads as a machine's cutoff.
      const html = render({ map: frame() });
      expect(html).toContain('aria-label="min cosine"');
      expect(html).toContain("machine chose none for you");
      expect(html).toContain("An empty box is no floor");
      expect(html).toContain("closing this drawer forgets it too");
    });
  });

  describe("the search press's dialect over a HELD searched frame (E3, 2026-11-12 audit)", () => {
  // Closing the drawer forgets the words but not the map (169's law), so a reopened drawer shows
  // a SEARCHED screen with an EMPTY keywords box — and until this fix, typing a floor over that
  // screen's own receipts and pressing search sent a CLEAR: the filter died under the person's
  // eyes and the floor went with it. Pinned as a function because a static render cannot type
  // into the boxes — the `parseEvery` precedent: what pixels cannot witness, the seam witnesses.
  it("ranks by typed keywords, whatever else stands", () => {
    expect(searchAskQuery("report", undefined, null)).toBe("report");
    expect(searchAskQuery("report", "older words", 0.5)).toBe("report");
  });

  it("applies a typed floor to the search standing ON SCREEN", () => {
    // The E3 fix: an empty box with a floor typed over a held searched frame re-asks the words
    // the screen is showing — the floor narrows the ranking being looked at, not destroys it.
    expect(searchAskQuery("", "report", 0.54)).toBe("report");
  });

  it("still CLEARs when the box is empty and no floor was typed", () => {
    // 168's honest exit survives the fix: with nothing typed anywhere the press lifts the
    // filter — a stranded filter with no way out is the refused-hiding failure, and it must
    // not creep back in behind the new rule.
    expect(searchAskQuery("", "report", null)).toBeUndefined();
  });

  it("invents no search for a floor typed over a plain screen", () => {
    // A floor with NO standing search has no cosine to stand above (178's law): the press stays
    // the plain re-ask it always was, and `buildAsk` drops the floor from that ask.
    expect(searchAskQuery("", undefined, 0.9)).toBeUndefined();
  });
});

  describe("the community receipts, colour line retired by ask (ADR-180, legend gone for ADR-181)", () => {
    // ADR-181, the person's ask verbatim: "at the bottom of the map view remove the line with
    // the color dots and colors explanation". The dots and their sentences were the ADR-180
    // tier's computed-CSS witness; the ask retires the witness, so these tests move from
    // witnessing the LINE to pinning its ABSENCE — while the receipts it echoed (the stage's
    // `data-community-count`/`data-noise-count` and the stats clause) stand untouched: they
    // describe the frame, not the retired line. The colour itself still paints in the scene —
    // `core/mapcolors.ts` is still the shader's single K-step source — and the galaxy words
    // now ride the tooltip (`galaxy N of K`, `field star, no galaxy`) and help/map.html.
    it("carries the partition receipts on the stage and in the stats clause, and draws no colour line at all", () => {
      const html = render({
        map: frame({
          nodes: [node({ community: 0 }), node({ path: "D:/docs/far.md", community: 2 })],
          points: 9,
          community_count: 3,
          noise_count: 1,
        }),
      });
      expect(html).toContain('data-community-count="3"');
      expect(html).toContain('data-noise-count="1"');
      // The stats clause carries the SAME counts beside the plotted numbers: the partition is
      // a corpus fact, never recounted from the two stars this frame happened to draw.
      expect(html).toContain("3 galaxies, 1 field star");
      // The retired line: no paragraph, no swatch, no colour sentence. Pinning the absence of
      // the class AND the words is the 167 way — a line that comes back under a new class
      // name still trips the sentence pins, and one that comes back with the words still
      // under the old class trips the class pins.
      expect(html).not.toContain("map-legend");
      expect(html).not.toContain("map-galaxy-swatch");
      expect(html).not.toContain("galaxies along the rainbow");
      expect(html).not.toContain("left out in the cold");
    });

    it("the covered zeros speak by their counts, and by the colour sentences that are NOT there", () => {
      // K=1 with a COVERED zero noise, and K=0 with a covered field — 178's
      // absence-not-null law moved to the partition stands untouched; what retired is the
      // sentence shape ADR-180 put beside the dots, not the receipts the counts ride in.
      const single = render({
        map: frame({
          nodes: [node({ community: 0 })],
          points: 4,
          community_count: 1,
          noise_count: 0,
        }),
      });
      expect(single).toContain('data-community-count="1"');
      expect(single).toContain('data-noise-count="0"');
      expect(single).toContain("1 galaxy, 0 field stars");
      expect(single).not.toContain("first stop (violet)");
      const barren = render({
        map: frame({
          nodes: [node(), node({ path: "D:/docs/other.md" })],
          points: 6,
          community_count: 0,
          noise_count: 6,
        }),
      });
      expect(barren).toContain('data-community-count="0"');
      expect(barren).toContain('data-noise-count="6"');
      expect(barren).toContain("0 galaxies, 6 field stars");
      expect(barren).not.toContain("no galaxy in this collection");
      for (const html of [single, barren]) {
        expect(html).not.toContain("map-legend");
        expect(html).not.toContain("map-galaxy-swatch");
      }
    });

    it("the absence posture shrugs with empty attributes — the grey explains itself in the tip, not in a retired line", () => {
      // The refused or too-small partition leaves BOTH receipts absent (None, not 0), and the
      // stage carries that emptiness as `""` — the panel's shape for "no statement". ADR-180's
      // legend SENTENCE for this posture retired with the line the person asked to remove;
      // what still explains a grey star is the tooltip's `field star, no galaxy` and
      // help/map.html's grey paragraph. The stats absence stays pinned by the CLAUSE shape
      // (a number before `galaxies,`), never the loose word — 174's lesson, the layout
      // bubble renders in every posture and names galaxies.
      const html = render({ map: frame({ nodes: [node()], points: 3 }) });
      expect(html).toMatch(/data-community-count=""/);
      expect(html).toMatch(/data-noise-count=""/);
      expect(html).not.toContain("map-legend");
      expect(html).not.toContain("map-galaxy-swatch");
      expect(html).not.toContain("no clustering ran over this collection");
      expect(html).not.toMatch(/\d+ galax(y|ies),/);
    });

    it("draws no colour line where there are no stars, and the stage receipts survive the empty posture", () => {
      // No star, no colour claim — 176's shape, and the retired line must not creep back just
      // because the stage has something to say. But the empty stage KEEPS
      // data-community-count/data-noise-count: they describe the frame (the partition is a
      // corpus fact even when the drawn set came back empty), while the line described a
      // drawing that is not on screen. So the absence pin names the LINE, not the receipts —
      // pinning the receipts away here would fight the stage-attribute law 174/178 set.
      const barren = render({
        map: frame({ nodes: [], points: 0, community_count: 2, noise_count: 3 }),
      });
      expect(barren).not.toContain("map-galaxy-swatch");
      expect(barren).toContain('data-community-count="2"');
      expect(barren).toContain('data-noise-count="3"');
      const drawn = render({ map: frame() });
      expect(drawn).toContain('data-nodes="1"');
      expect(drawn).toContain('data-posture="map"');
    });
  });

  it("leaves no control in any posture without a bubble, and no bubble shared", () => {
    const postures = [
      render({ online: false }),
      render(),
      render({ progress: sentence("a refusal walked past") }),
      render({ map: frame({ nodes: [], points: 0 }) }),
      render({ map: frame({ nodes: [], points: 3 }) }),
      render({ map: frame() }),
      // ADR-171's two postures: the tip id swaps with the label, and the audit must see both.
      render({ map: frame(), expanded: true }),
    ];
    for (const html of postures) {
      expect(untippedControls(html)).toEqual([]);
      expect(duplicateTooltipIds(html)).toEqual([]);
    }
  });
});
