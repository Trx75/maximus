import type { ComponentProps } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { JobsQueuePanel, parseWorkers } from "./JobsQueuePanel";
// The panel's own source, through Vite's `?raw` — the route this project takes for wiring a
// static render cannot fire, and the two-click removal is exactly that wiring.
import queuePanelSource from "./JobsQueuePanel.tsx?raw";
import { untippedControls } from "../lib/tipAudit";
import type { QueueRow } from "../lib/protocol";
import type { QueueView } from "../state/reducer";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason
 * as `JobsPanel.test.tsx`. So what is graded is which controls the panel draws for a given
 * surface and what it says about each; the frames that MOVE the surface are the reducer's and the
 * engine's own tests, and what a press sends is App.test.tsx's scan.
 */
function row(over: Partial<QueueRow> = {}): QueueRow {
  return {
    id: "q_alpha",
    prompt: "recount the downloads folder",
    status: "running",
    conversation_id: "c_worker",
    turn_id: "t_worker",
    created_at: "2026-11-24T09:00:00.000Z",
    started_at: "2026-11-24T09:00:01.000Z",
    finished_at: "",
    output: "",
    error: "",
    truncated: false,
    ...over,
  };
}

function view(over: Partial<QueueView> = {}): QueueView {
  return {
    state: "running",
    rows: [row()],
    maxWorkers: 2,
    running: 1,
    waiting: 0,
    truncated: false,
    problem: null,
    ...over,
  };
}

function render(over: Partial<ComponentProps<typeof JobsQueuePanel>> = {}): string {
  return renderToStaticMarkup(
    <JobsQueuePanel
      queue={view()}
      online
      onCancel={() => undefined}
      onRemove={() => undefined}
      onRefresh={() => undefined}
      onLoad={() => undefined}
      onPatch={() => undefined}
      onClose={() => undefined}
      {...over}
    />,
  );
}

describe("parseWorkers: the box round-trips or it refuses", () => {
  it("takes plain digits inside the bounds", () => {
    expect(parseWorkers("1")).toBe(1);
    expect(parseWorkers("3")).toBe(3);
    expect(parseWorkers(" 4 ")).toBe(4); // the trim is the box forgiving a stray space, not a new grammar
    expect(parseWorkers("8")).toBe(8); // the ceiling itself: 1..8, `JobsConfig.queue_workers`'s own range
  });

  it("refuses the near-misses the wire would also refuse — and says so by returning null", () => {
    // Each of these parses to a number under `parseInt`; what makes it null is that the number
    // would not round-trip back to the typed text, or sits outside the bounds. A box that
    // silently accepted "03" would be a second grammar for one setting.
    for (const typed of ["", "0", "9", "-2", "3.5", "03", "two", "3 workers", "1e2", "0x4"]) {
      expect(parseWorkers(typed), `parseWorkers(${JSON.stringify(typed)})`).toBeNull();
    }
  });
});

describe("the jobs queue panel", () => {
  it("draws the seat ceiling the ask named: a labelled box and the seat arithmetic beside it", () => {
    // The ask's own words: "an inputbox where we can set the maximum working job (workers) in
    // paralel". The box carries the ENGINE's current number (every surface says what is), and the
    // line beside it is the arithmetic the pause promise is read against.
    const html = render({ queue: view({ maxWorkers: 3, running: 2, waiting: 4 }) });
    expect(html).toContain('id="queue-workers"');
    expect(html).toContain(">workers<");
    expect(html).toContain('value="3"');
    expect(html).toContain("2/3 working · 4 waiting for a seat");
    // A live setting, so the bubble says where it lands — the next decision, not a restart.
    const bubble = bubbleFor(html, /<input[^>]*id="queue-workers"[^>]*>/);
    expect(bubble).toContain("next decision");
    expect(bubble).toContain("paused");
  });

  it("keeps the offline box grey rather than letting a patch go into nothing", () => {
    expect(render({ online: false })).toContain('id="queue-workers"');
    expect(render({ online: false })).toMatch(/<input[^>]*id="queue-workers"[^>]*disabled=""/);
  });

  it("names the composer button in the empty sentence, so a blank panel teaches its own use", () => {
    // The person opens an empty drawer asking "where are my jobs" — the sentence answers with the
    // way to fill it and with the separation law (its own conversation, never here).
    const html = render({ queue: view({ state: "empty", rows: [], running: 0 }) });
    expect(html).toContain("Nothing in the queue.");
    expect(html).toContain("Send to jobs queue");
    expect(html).toContain("in its own conversation, never here");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says out loud that a no-queue build has no queue, with no controls to press", () => {
    // Null means the chip never opened this panel — but if a frame ever contradicts that, the
    // panel's answer is a sentence, not a half-built drawer (the JobsPanel posture).
    const html = render({ queue: null });
    expect(html).toContain("This build has no conversation queue.");
    expect(html).not.toContain('id="queue-workers"');
    expect(html).not.toContain("queue-rows");
  });

  it("paints the refused command where it belongs, and the window note when the list was cut", () => {
    const refused = render({ queue: view({ problem: "that job is still running — cancel it before removing it" }) });
    expect(refused).toContain("queue-problem");
    expect(refused).toContain("still running");
    const cut = render({
      queue: view({ truncated: true, rows: [row(), row({ id: "q_beta", conversation_id: null })] }),
    });
    expect(cut).toContain("most recent rows");
  });

  it("draws each row's status word, stamp and prompt, and its ending's words when it took one", () => {
    const html = render({
      queue: view({
        rows: [
          row({ status: "failed", error: "the engine is not answering", finished_at: "2026-11-24T09:02:00.000Z" }),
          row({ id: "q_gamma", status: "done", output: "fourteen files in all", finished_at: "2026-11-24T09:03:00.000Z" }),
          row({ id: "q_delta", status: "done", output: "a very long report", truncated: true }),
        ],
      }),
    });
    expect(html).toContain('data-status="failed"');
    expect(html).toContain("the engine is not answering");
    expect(html).toContain("fourteen files in all");
    // The cut answer is marked as cut — an elided output that does not say so reads as the whole one.
    expect(html).toContain("a very long report …");
    expect(html).toContain("→ 2026-11-24T09:02:00.000Z");
  });

  it("offers cancel to open rows and remove to closed ones, never the other way round", () => {
    // The backend guards this ordering (`remove` refuses a running row); the buttons are drawn so
    // the guarded order is the only one available — cancel stops work, removal forgets it happened.
    const openRow = render({ queue: view({ rows: [row({ status: "paused", conversation_id: null, turn_id: "" })] }) });
    expect(openRow).toContain("cancel");
    expect(openRow).not.toContain("remove<");
    const closed = render({ queue: view({ rows: [row({ status: "cancelled", output: "", conversation_id: null })] }) });
    expect(closed).toContain('data-armed="false"');
    expect(closed).toContain(">remove<");
    expect(closed).not.toContain(">cancel<");
  });

  it("draws the load press only where a conversation is still there to load", () => {
    // The v17 `SET NULL` law painted: delete the worker's transcript from History and the row
    // keeps its prompt and its ending, loses its pointer — and the panel draws no button for the
    // pointer it no longer has.
    const withConvo = render({ queue: view() });
    expect(withConvo).toContain(">load<");
    const orphan = render({ queue: view({ rows: [row({ conversation_id: null })] }) });
    expect(orphan).not.toContain(">load<");
    expect(orphan).toContain("recount the downloads folder"); // the row itself stands
    expect(untippedControls(orphan)).toEqual([]);
  });

  it("makes removal two clicks, with the second click named where it waits", () => {
    // No jsdom to press it, so the wiring is pinned in the source: the first click ONLY arms and
    // returns; the command goes on the second. `data-armed` carries the state into the markup.
    const removeBlock =
      /onClick=\{\(\) => \{([\s\S]*?)\n {14}\}\}/.exec(queuePanelSource)?.[1] ?? "";
    expect(removeBlock).not.toBe("");
    expect(removeBlock).toContain("if (!armed) {");
    expect(removeBlock.indexOf("onArm(row.id)")).toBeLessThan(removeBlock.indexOf("onRemove(row.id)"));
    // And the armed word is the second one — the label itself says what the next press does.
    expect(queuePanelSource).toContain('"remove — sure?"');
  });

  it("describes every control it draws, in every state it can be in", () => {
    for (const over of [
      {},
      { online: false },
      { queue: null },
      { queue: view({ state: "empty", rows: [], running: 0, waiting: 0 }) },
      { queue: view({ truncated: true, problem: "no queued job with that id is stored here" }) },
      {
        queue: view({
          rows: [
            row({ status: "queued", conversation_id: null, turn_id: "" }),
            row({ id: "q_b", status: "paused", conversation_id: null, turn_id: "" }),
            row({ id: "q_c", status: "running" }),
            row({ id: "q_d", status: "done", output: "done", finished_at: "2026-11-24T09:05:00.000Z" }),
            row({ id: "q_e", status: "failed", error: "boom", conversation_id: null }),
            row({ id: "q_f", status: "cancelled", conversation_id: null }),
          ],
        }),
      },
    ]) {
      expect(untippedControls(render(over))).toEqual([]);
    }
  });
});

/** The bubble a rendered control points at — the `bubbleFor` route `StatusBar.test.tsx` states. */
function bubbleFor(html: string, control: RegExp): string {
  const tag = control.exec(html);
  if (tag === null) throw new Error("the control was not rendered");
  const described = (/aria-describedby="([^"]*)"/.exec(tag[0]) ?? [])[1] ?? "";
  if (described === "") throw new Error("the control names no bubble");
  const open = new RegExp(`<span[^>]*id="${described}"[^>]*>`).exec(html);
  if (open === null) throw new Error(`no bubble with id ${described} was rendered`);
  const rest = html.slice(open.index + open[0].length);
  return rest.slice(0, rest.indexOf("</span>"));
}
