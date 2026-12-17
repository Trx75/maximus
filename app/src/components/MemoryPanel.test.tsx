import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { imeComposing, MemoryPanel } from "./MemoryPanel";
// The panel's own source, through Vite's `?raw` — the same route `SettingsPanel.test.tsx` takes for
// a keydown handler this suite cannot fire without a jsdom.
import memoryPanelSource from "./MemoryPanel.tsx?raw";
import { deriveDream, initialState } from "../state/reducer";
import type { MemoryConflict, MemoryFact, MemorySurface } from "../lib/protocol";
import { untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `JobsPanel.test.tsx`. What is under test is which sentence the panel emits for which state, and
 * which controls it draws beside a note. What those controls send, and what the store does with it,
 * are the backend's tests; the per-row edit box and the two-step "sure?" live in component state this
 * render cannot reach, and are measured in the real window by `scripts/journal-probe.mjs`.
 */
function fact(over: Partial<MemoryFact> = {}): MemoryFact {
  return {
    id: "mem_1",
    kind: "preference",
    value: "prefers the train to flying",
    origin: "user",
    status: "active",
    confidence: 1,
    created_at: "2026-10-11T08:12:00Z",
    updated_at: "2026-10-11T08:12:00Z",
    subject: "me",
    predicate: "prefers",
    ...over,
  };
}

function surface(over: Partial<MemorySurface> = {}): MemorySurface {
  return {
    facts: [fact()],
    conflicts: [],
    counts: { "status:active": 1, "origin:user": 1, revisions: 0, "conflicts:unresolved": 0 },
    query: "",
    truncated: false,
    ...over,
  };
}

function conflict(over: Partial<MemoryConflict> = {}): MemoryConflict {
  return {
    id: "con_1",
    a_id: "mem_1",
    b_id: "mem_2",
    detected_at: "2026-10-12T03:31:00Z",
    resolution: "",
    ...over,
  };
}

function render(over: {
  memory?: MemorySurface | null;
  dream?: boolean;
  online?: boolean;
} = {}): string {
  const memory = over.memory === undefined ? surface() : over.memory;
  return renderToStaticMarkup(
    <MemoryPanel
      memory={memory}
      dream={over.dream ? deriveDream({ ...initialState, dream: {
        jobs: [],
        proposals: [],
        counts: { proposal_pending: 0, episodes_unconsolidated: 4, jobs: 0 },
        enabled: true,
        schedule: "03:30",
        idle_only: true,
        dry_run: false,
        auto_commit: false,
        catch_up: true,
        truncated: false,
      } }) : null}
      online={over.online ?? true}
      onRemember={vi.fn()}
      onCorrect={vi.fn()}
      onForget={vi.fn()}
      onResolve={vi.fn()}
      onSearch={vi.fn()}
      onRunDream={vi.fn()}
      onPatch={vi.fn()}
      onOpenDream={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

describe("the memory panel", () => {
  it("says a build has no memory layer, in a sentence nobody could read as an empty list", () => {
    // "Nothing is stored about you yet" would tell a person on a memory-less build that they had
    // chosen not to store anything. The two states need different words, and the audit still runs on
    // the one state that has a close button.
    const html = render({ memory: null });
    expect(html).toContain("no memory layer");
    expect(html).not.toContain("Nothing is stored about you yet");
    expect(untippedControls(html)).toEqual([]);
  });

  it("distinguishes an empty store from a search that found nothing", () => {
    expect(render({ memory: surface({ facts: [] }) })).toContain("Nothing is stored about you yet");
    expect(
      render({ memory: surface({ facts: [], query: "hiking" }) }),
    ).toContain("Nothing stored matches");
  });

  it("phrases the header line from what is held, not from every row the file has ever had", () => {
    // Two notes you said, one of them overruled by the other. The line used to read
    // "1 held · 2 you said · 0 inferred", which reads as three memories and tells the person the
    // overruled note is still in front of the model. The backend sends `active_origin:*` beside
    // `origin:*` for exactly this sentence, and the overruled half now says what it is.
    const html = render({
      memory: surface({
        counts: {
          "status:active": 1,
          "status:contradicted": 1,
          "origin:user": 2,
          "active_origin:user": 1,
          revisions: 3,
          "conflicts:unresolved": 1,
        },
      }),
    });
    expect(html).toContain("1 held · 1 you said");
    expect(html).not.toContain("2 you said");
    expect(html).toContain("1 overruled");
  });

  it("says who asserted a note, because that is the column the whole design rests on", () => {
    const html = render({
      memory: surface({
        facts: [
          fact(),
          fact({
            id: "mem_2",
            value: "probably travels in autumn",
            origin: "model",
            kind: "project",
            confidence: 0.6,
          }),
        ],
        counts: { "status:active": 2, "origin:user": 1, "origin:model": 1, revisions: 0, "conflicts:unresolved": 0 },
      }),
    });
    expect(html).toContain("you said");
    expect(html).toContain("the assistant inferred");
    // The number is the store's inference score, drawn only where there was an inference to score.
    expect(html).toContain("60%");
    expect(untippedControls(html)).toEqual([]);
  });

  it("marks a note that is kept for the record and never recalled", () => {
    const html = render({
      memory: surface({
        facts: [
          fact({ id: "mem_1", status: "contradicted" }),
          fact({ id: "mem_2", status: "superseded", superseded_by: "mem_1" }),
        ],
      }),
    });
    expect(html).toContain("in conflict");
    expect(html).toContain("replaced");
    expect(untippedControls(html)).toEqual([]);
  });

  it("puts the decision about a conflict beside the conflict, and describes both ways to decide", () => {
    const html = render({
      memory: surface({
        facts: [fact({ id: "mem_1", status: "contradicted" }), fact({ id: "mem_2", status: "contradicted" })],
        conflicts: [conflict()],
        counts: { "status:active": 0, "status:contradicted": 2, "origin:user": 2, revisions: 0, "conflicts:unresolved": 1 },
      }),
    });
    expect(html).toContain("conflict_con_1");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says when the list was cut short, rather than letting a count look like the whole store", () => {
    const html = render({
      memory: surface({
        facts: [fact(), fact({ id: "mem_2" })],
        counts: { "status:active": 412, "origin:user": 412, revisions: 3, "conflicts:unresolved": 0 },
        truncated: true,
      }),
    });
    expect(html).toContain("Showing the 2 most recent");
    expect(untippedControls(html)).toEqual([]);
  });

  it("offers the consolidation controls only in a build that has a dream layer", () => {
    const without = render();
    expect(without).not.toContain("memory_consolidate");
    const withDream = render({ dream: true });
    expect(withDream).toContain("memory_consolidate");
    expect(withDream).toContain("memory_open_journal");
    expect(untippedControls(without)).toEqual([]);
    expect(untippedControls(withDream)).toEqual([]);
  });

  it("reports the backend's own refusal, and keeps every control described while it does", () => {
    const html = render({ memory: surface({ problem: "the memory store could not be opened" }) });
    expect(html).toContain("the memory store could not be opened");
    expect(untippedControls(html)).toEqual([]);
  });

  it("describes every control it draws, in every state it can be in", () => {
    for (const over of [
      {},
      { memory: null },
      { online: false },
      { memory: surface({ facts: [], query: "hiking" }) },
      { dream: true },
      {
        memory: surface({
          facts: [
            fact(),
            fact({ id: "mem_2", origin: "model", confidence: 0.4, status: "contradicted" }),
            fact({ id: "mem_3", origin: "dream", status: "superseded", superseded_by: "mem_1" }),
            fact({ id: "mem_4", status: "rejected", kind: "lesson" }),
          ],
          conflicts: [conflict(), conflict({ id: "con_2", resolution: "kept the first", resolved_at: "2026-10-13T09:00:00Z" })],
          counts: { "status:active": 1, "origin:user": 2, revisions: 7, "conflicts:unresolved": 1 },
          query: "travel",
          truncated: true,
          problem: "one row could not be read",
        }),
        dream: true,
      },
    ]) {
      expect(untippedControls(render(over))).toEqual([]);
    }
  });
});

describe("the memory panel: a search box and an input method", () => {
  // The same defect the composer has, in the box that searches the store: the Enter that commits a
  // word an input method is still holding also fired the search, so a person typing a Japanese
  // query repainted the whole panel with the fragment mid-word. The predicate is written three
  // times — here, `Composer.tsx` and `McpPanel.tsx` — because there is no shared module those three
  // may add to, and each copy points at the others.
  it("tells a committed keystroke from a composition keystroke", () => {
    expect(imeComposing({ nativeEvent: { isComposing: false }, keyCode: 13 })).toBe(false);
    expect(imeComposing({ nativeEvent: { isComposing: true }, keyCode: 13 })).toBe(true);
    expect(imeComposing({ nativeEvent: { isComposing: false }, keyCode: 229 })).toBe(true);
    expect(imeComposing({ nativeEvent: {}, keyCode: 13 })).toBe(false);
  });

  it("holds the search behind that predicate", () => {
    // The handler used to search on the key alone. The guard rides the same condition, so Escape
    // still puts back the last searched phrase mid-composition and only Enter is held back.
    expect(memoryPanelSource).toContain(
      'if (event.key === "Enter" && !imeComposing(event)) onSearch(query.trim());',
    );
  });

  it("wears the wire's one bound on a note, at BOTH textareas (F5)", () => {
    /*
      (F5, 2026-11-12 audit) Three owners of one number: the remember box stopped typing at 400,
      the wire stores 4000 (`value: Field(min_length=1, max_length=4_000)` on both
      MemoryRememberCommand and MemoryCorrectCommand in events.py), and the row's edit textarea
      typed without any limit at all. So the remember box refused notes the wire would keep, and
      the textarea offered notes the wire would refuse — the second-gate law from both ends. One
      bound now, the wire's, worn at both boxes and spoken by the counter beside one of them.
      The 120 on the subject/predicate pair already matched the wire and was left alone — checked,
      not assumed.
    */
    expect(memoryPanelSource).not.toContain("maxLength={400}");
    const caps = memoryPanelSource.match(/maxLength=\{4000\}/g) ?? [];
    expect(caps.length).toBe(2); // remember box + edit textarea; a third cap means a fourth owner
    // Live tier: only the remember box renders unconditionally — a row's edit textarea exists
    // just while that row is being corrected, and no static render can set that local state —
    // so the live check owns the one box that is on screen, and the source pins own the pair.
    // (The live pins spell `maxlength` case-insensitively: this React's renderToStaticMarkup
    // writes the attribute as `maxLength="4000"` — a caught-and-kept instrument fact, my first
    // two regexes missed it and the dump said why.)
    const html = render({});
    expect(html).toMatch(/<textarea[^>]*maxlength="4000"/i);
    // The counter says the number the box enforces, not a remembered one.
    expect(html).toContain("/4000 characters");
  });

  it("guards the search box with the wire's bound and the session, like its documents twin (F6)", () => {
    /*
      (F6, 2026-11-12 audit) The search box mirrored neither fact: the wire caps the query at 300
      (`MemoryListCommand.query`, events.py) while the box typed on forever — a 301-character
      phrase was refused at the door with nothing on the box saying so — and while the search
      BUTTON greyed out offline, the box did not, so Enter pressed a search into a dead socket.
      The fix is the shape `DocumentsPanel`'s keywords box has always worn: the wire's bound at
      the box, and `disabled={!online}` so Enter is inert exactly when the button is. Pinned on
      the rendered markup, where those two attributes are DOM facts, plus the source shape that
      ties them to the box.
    */
    const online = render({ online: true });
    expect(online).toMatch(/<input type="search"[^>]*maxlength="300"/i);
    expect(online).not.toMatch(/<input type="search"[^>]*disabled=""/);
    const offline = render({ online: false });
    expect(offline).toMatch(/<input type="search"[^>]*disabled=""/);
    expect(memoryPanelSource).toMatch(
      /<input\s+type="search"[\s\S]*?maxLength=\{300\}[\s\S]*?aria-label="search memories"/,
    );
  });

  it("swallows Escape only around the two places that answer it, not whole rows (F4)", () => {
    /*
      (F4, 2026-11-12 audit) The guard matched `.memory-row` — a whole row — but the only thing
      inside a row that answers Escape is its edit textarea. Escape over a forget button standing
      armed hit the guard and answered nothing: the close was swallowed and the button stayed
      armed, so the gesture did neither job. A row is a notice, not a field; the guard names the
      fields. Same `?raw` route as the pin above — without a jsdom this pins the shipped shape,
      and a rewrite that outgrows the regex fails HERE and says to re-pin.
    */
    const shape = /const inField =[\s\S]*?closest\("([^"]*)"\)[\s\S]*?if \(event\.key === "Escape"/;
    const guard = memoryPanelSource.match(shape);
    expect(guard, "the Escape guard was rewritten — re-pin this against the new shape").not.toBeNull();
    expect(guard![1]).toContain(".memory-edit");
    expect(guard![1]).toContain(".memory-search");
    expect(guard![1]).not.toContain(".memory-row");
  });
});

describe("the two 120-character boxes say so (ADR-191)", () => {
  /*
    The subject and attribute boxes of the remember row. Their cap is a `maxLength`, so the
    constraint cannot be broken and the popup half of the 2026-11-15 ask does not reach them;
    the tooltip half does, and says it. The 4000-character value box already spells its wire
    limit above this pin's file opened, and the value counter prints itself live.
  */
  it("every capped box in the drawer spells its own maxLength ceiling", () => {
    expect(
      (memoryPanelSource.match(/120 characters, and the box stops typing past that\./g) ?? [])
        .length,
    ).toBe(2);
    // And the search box at the top of the drawer: its ceiling is the WIRE's — 300, the
    // `MemoryListCommand.query` bound the F6 audit comment at the input already names — and
    // the row's audit caught the box's own tooltip silent about it. (ADR-191, the person's
    // 2026-11-15 ask.)
    expect(memoryPanelSource).toContain(
      "capped at 300 characters, and the box stops typing past that.",
    );
  });
});
