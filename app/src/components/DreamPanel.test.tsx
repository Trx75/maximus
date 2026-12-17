import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { DreamPanel } from "./DreamPanel";
import { deriveDream, initialState, type MaximusState } from "../state/reducer";
import type {
  DreamProposal,
  DreamReport,
  DreamSurface,
  SettingDescription,
} from "../lib/protocol";
import { labelStainedControls, untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `JobsPanel.test.tsx`. What is under test here is which sentence the panel emits for which state,
 * and which control it refuses to enable. The patch those buttons send is
 * `{ dream: { auto_commit: … } }`, and the backend's own wire tests (`test_server_ws.py`) are what
 * prove that patch is staged rather than applied.
 */
function render(state: MaximusState, online = true): string {
  return renderToStaticMarkup(
    <DreamPanel
      dream={deriveDream(state)}
      online={online}
      onRun={vi.fn()}
      onCancel={vi.fn()}
      onDecide={vi.fn()}
      onRefresh={vi.fn()}
      onPatch={vi.fn()}
      autoCommitRow={state.settings.find((row) => row.path === "dream.auto_commit") ?? null}
      restarting={state.settingsRestarting !== null}
      onRestart={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

function journal(over: Partial<DreamSurface> = {}): DreamSurface {
  return {
    jobs: [],
    proposals: [],
    counts: { proposal_pending: 0, episodes_unconsolidated: 0, jobs: 0 },
    enabled: true,
    schedule: "03:30",
    idle_only: true,
    dry_run: false,
    auto_commit: false,
    catch_up: true,
    truncated: false,
    ...over,
  };
}

/** The row the settings service sends for this path: not live, patchable, staged by a restart. */
function row(over: Partial<SettingDescription> = {}): SettingDescription {
  return {
    path: "dream.auto_commit",
    value: false,
    source: "default",
    live: false,
    patchable: true,
    restart_reason: "whether a memory may be written unreviewed is fixed before the job runs",
    ...over,
  };
}

function state(
  surface: Partial<DreamSurface> = {},
  settings: SettingDescription[] = [row()],
): MaximusState {
  return { ...initialState, dream: journal(surface), settings };
}

describe("the dream panel's auto-approval switch", () => {
  it("offers to turn it on, and says nothing will be written until you decide", () => {
    const html = render(state());
    expect(html).toContain("let it remember without asking");
    expect(html).not.toContain("stop it remembering things without asking");
    expect(html).toContain("proposals only");
    expect(html).toContain("Nothing enters your memory on its own");
    // Nothing is staged, so there is no restart to offer.
    expect(html).not.toContain("restart now");
    expect(html).toContain('data-on="false"');
    expect(html).toContain('data-pending="false"');
  });

  it("states the consequence while it is on, including what it still does not commit", () => {
    const html = render(state({ auto_commit: true }, [row({ value: true })]));
    expect(html).toContain("stop it remembering things without asking");
    expect(html).toContain("commits without asking");
    expect(html).toContain("recorded as decided by the system");
    expect(html).toContain("set aside for you whatever this says");
    expect(html).toContain('data-on="true"');
  });

  it("shows both values when one is staged, and offers the undo rather than the same change twice", () => {
    const html = render(
      state({}, [row({ value: false, pending: true, has_pending: true })]),
    );
    expect(html).toContain("put it back the way it is running");
    expect(html).toContain('data-pending="true"');
    // The chip keeps the running value; the sentence carries both.
    expect(html).toContain("proposals only");
    expect(html).toContain("the next launch will write clean candidates into your memory on its own");
    expect(html).toContain("This process still waits for a decision in this journal");
    expect(html).toContain("restart now");
  });

  it("says which way an undo is staged, when the running value is the committing one", () => {
    const html = render(
      state({ auto_commit: true }, [row({ value: true, pending: false, has_pending: true })]),
    );
    expect(html).toContain("commits without asking");
    expect(html).toContain("the next launch will wait for you here");
    expect(html).toContain("This process still writes them without asking");
  });

  it("draws no control at all when the backend says this row may not be patched", () => {
    const html = render(state({}, [row({ patchable: false })]));
    expect(html).not.toContain("let it remember without asking");
    // The value is still stated, and where it is set instead is the row's own words.
    expect(html).toContain("proposals only");
    expect(html).toContain("whether a memory may be written unreviewed is fixed before the job runs");
  });

  it("refuses it while the socket is down, and still paints the running value from the frame", () => {
    const html = render(state({ auto_commit: true }, []), false);
    expect(html).toContain("commits without asking");
    expect(html).toContain("disabled");
  });

  it("draws nothing for a build with no consolidation pass at all", () => {
    const html = render({ ...initialState, dream: null });
    expect(html).toContain("This build has no consolidation pass");
    expect(html).not.toContain("dream-autocommit");
  });
});

describe("a row the pipeline set aside", () => {
  /** The row the dedupe stage writes when a candidate contradicts a settled attribute. */
  const conflict: DreamProposal = {
    id: "prop_c",
    job_id: "job_9",
    kind: "fact",
    value: "Lives in Rotterdam.",
    status: "conflict",
    created_at: "2026-10-19T03:30:00.000Z",
    stage: "extract",
    subject: "the tester",
    predicate: "lives in",
    confidence: 0.7,
    rationale: "said twice, in two conversations",
    evidence: [14],
    note: "contradicts you memory f_1: 'Lives in Delft' — decide, do not assume",
  };
  const duplicate: DreamProposal = {
    ...conflict,
    id: "prop_d",
    value: "Lives in Delft.",
    status: "duplicate",
    note: "already held as f_1",
  };

  it("carries one control that closes the notice, and no accept", () => {
    const html = render(state({ proposals: [conflict, duplicate] }));
    expect(html).toContain("keep what I have</button>");
    // The store can now record a decision about a parked row; the panel still refuses to offer
    // the one that would write a memory the contradiction rule retires on the way in.
    expect(html).not.toContain("remember this</button>");
    expect(html).not.toContain("refuse</button>");
    expect(html).toContain("Set aside by the pipeline");
  });

  it("states the two answers that are real, not a control that cannot do the thing", () => {
    const html = render(state({ proposals: [conflict] }));
    expect(html).toContain("closes the notice without storing anything");
    expect(html).toContain("say it yourself");
    expect(html).toContain("correct the memory it names in the memory explorer");
  });

  it("loses the dismiss button offline, as the pending rows already do (F3)", () => {
    // (F3, 2026-11-12 audit) The call site gated the pending rows' accept/refuse on `online` but
    // handed `["dismiss"]` to the parked rows regardless — a live button pressing a decision into
    // a dead session, the shape this file's own comment calls "a button that cannot do the thing
    // it says". The online render beside the offline one is the control that keeps the absence
    // honest. Offline hides the control, not the notice: the row and its sentence still stand.
    const offline = render(state({ proposals: [conflict, duplicate] }), false);
    expect(offline).not.toContain("keep what I have</button>");
    expect(offline).toContain("Set aside by the pipeline");
    expect(offline).toContain("Lives in Rotterdam.");
    const online = render(state({ proposals: [conflict, duplicate] }), true);
    expect(online).toContain("keep what I have</button>");
  });

  it("explains the two parked kinds differently, because they collided with different things", () => {
    const withConflict = render(state({ proposals: [conflict] }));
    expect(withConflict).toContain("it contradicts a memory you stated outright");
    expect(withConflict).toContain("an inference that arrives after your own words");
    const withDuplicate = render(state({ proposals: [duplicate] }));
    expect(withDuplicate).toContain("you already hold it, or because you refused it");
  });

  it("still offers both decisions to a pending row sitting beside a parked one", () => {
    const html = render(state({ proposals: [openProposal(), conflict] }));
    expect(html).toContain("remember this</button>");
    expect(html).toContain("refuse</button>");
    expect(html).toContain("keep what I have</button>");
  });

  it("offers nothing at all to a dry run's candidates, which have no journal row to decide", () => {
    const html = render({
      ...initialState,
      dream: journal({ dry_run: true }),
      settings: [row()],
      dreamReport: {
        job_id: "job_9",
        dry_run: true,
        status: "completed",
        started_at: "2026-10-19T03:30:00.000Z",
        stages: [],
        episodes: 1,
        candidates: 1,
        duplicates: 0,
        contradictions: 0,
        committed: 0,
        proposals: [{ ...conflict, status: "pending", note: "" }],
        links: [],
        summary: "",
        open_questions: [],
        next_actions: [],
        briefing: "",
        stopped: "",
        problem: "",
        tokens_used: 0,
        calls_used: 0,
      },
    });
    expect(html).toContain("dry run, nothing was stored");
    expect(html).toContain("Lives in Rotterdam.");
    expect(html).not.toContain("remember this</button>");
    expect(html).not.toContain("keep what I have</button>");
  });

  it("counts the candidates a run dropped for restating its own", () => {
    /*
      A restatement is dropped rather than parked, so it has no journal row and no line in the
      candidate list: the count on the report is the only trace of it (ADR-128). The sentence is
      absent when the count is zero, and absent from a report written before the field existed.
    */
    const base: DreamReport = {
      job_id: "job_9",
      dry_run: true,
      status: "completed",
      started_at: "2026-10-19T03:30:00.000Z",
      stages: [],
      episodes: 1,
      candidates: 1,
      duplicates: 0,
      contradictions: 0,
      committed: 0,
      proposals: [{ ...conflict, status: "pending", note: "" }],
      links: [],
      summary: "",
      open_questions: [],
      next_actions: [],
      briefing: "",
      stopped: "",
      problem: "",
      tokens_used: 0,
      calls_used: 0,
    };
    const page = (report: DreamReport) =>
      render({
        ...initialState,
        dream: journal({ dry_run: true }),
        settings: [row()],
        dreamReport: report,
      });
    expect(page({ ...base, restatements: 2 })).toContain(
      "2 dropped for restating what this run already proposed."
    );
    expect(page({ ...base, restatements: 0 })).not.toContain("restating what this run");
    expect(page(base)).not.toContain("restating what this run");
  });

  it("paints the sentence the backend sends when a parked row is asked to be accepted", () => {
    // The panel draws no accept for a parked row, but an older window or a hand-made frame can
    // still send one. The refusal reaches the person through `dream.state.problem`, which is the
    // same field that already carries "no proposal prop_x".
    const html = render(
      state({
        proposals: [conflict],
        problem:
          "prop_c is parked because it contradicts a memory you stated, and the journal will not " +
          "write over your own words.",
      }),
    );
    expect(html).toContain("write over your own words");
  });
});

describe("a row that cites no message", () => {
  /** What the summarise stage writes: it restates memories already held, so it has no one
   *  message to name. This is the only row allowed an empty `evidence`, and the frame says so. */
  const summary: DreamProposal = {
    ...openProposal(),
    id: "prop_s",
    kind: "project",
    value: "The portable package work is still going.",
    stage: "summarise",
    evidence: [],
    note: "restated from the memories already held — a summary cites no single message",
  };
  /** The same empty citation from the stage that reads the record. The pipeline drops a candidate
   *  like this now (ADR-126); a frame can still carry one from a build that did not. */
  const uncitedExtract: DreamProposal = {
    ...openProposal(),
    id: "prop_e",
    stage: "extract",
    evidence: [],
    note: "",
  };

  it("prints the row's own reason rather than a bare gap", () => {
    const html = render(state({ proposals: [summary] }));
    expect(html).toContain("no citation");
    expect(html).toContain("restated from the memories already held");
  });

  it("explains the two empty citations apart, because only one of them is expected", () => {
    const summaryHtml = render(state({ proposals: [summary] }));
    expect(summaryHtml).toContain("restates memories you already hold");
    expect(summaryHtml).toContain("the only case where citing nothing is legitimate");
    const extractHtml = render(state({ proposals: [uncitedExtract] }));
    expect(extractHtml).toContain("no sentence here to check it against");
    expect(extractHtml).not.toContain("the only case where citing nothing is legitimate");
  });
});

function openProposal(): DreamProposal {
  return {
    id: "prop_1",
    job_id: "job_9",
    kind: "fact",
    value: "The tester runs the portable package on a second machine.",
    status: "pending",
    created_at: "2026-10-19T03:30:00.000Z",
    stage: "extract",
    subject: "the tester",
    predicate: "tests on",
    confidence: 0.7,
    rationale: "said twice, in two conversations",
    evidence: [14, 61],
    note: "",
  };
}

describe("the dream panel: the stage line of a running job", () => {
  /*
   * `dream.stageItems` is the count from the single latest `dream.progress` frame this page has
   * seen, not a total across the run (reducer.ts keeps it that way deliberately — progress is
   * live-only and belongs to the job, not the journal). The sentence used to print it as
   * "40 item(s) so far", and when the next stage reported its own smaller count the number went
   * *down* mid-run, which reads as memories being lost. The count is the stage's own, so the
   * sentence has to say whose count it is.
   */
  function running(
    progress: { job_id: string; stage: "sweep" | "extract"; items: number } | null,
  ): MaximusState {
    return {
      ...state({ running_job_id: "job_9" }),
      dreamProgress: progress
        ? {
            job_id: progress.job_id,
            stage: progress.stage,
            status: "started",
            detail: "",
            items: progress.items,
            tokens_used: 0,
          }
        : null,
    };
  }

  it("names the stage's own count, not a running total", () => {
    // The two frames the defect was measured with: a sweep that reported 40, then an extract that
    // reported 3. The panel only ever holds the latest, and the sentence must not imply the 37
    // went away.
    const extract = render(running({ job_id: "job_9", stage: "extract", items: 3 }));
    expect(extract).toContain("extract, 3 item(s) in this stage");
    expect(extract).not.toContain("so far");
    // The same words hold when the stage reports a bigger count than the one before it: the
    // sentence never claims the run is adding up.
    const sweep = render(running({ job_id: "job_9", stage: "sweep", items: 40 }));
    expect(sweep).toContain("sweep, 40 item(s) in this stage");
    expect(sweep).not.toContain("so far");
  });

  it("says a stage without a count, and a run without a stage, as what they are", () => {
    // A stage frame that carried no items still names the stage; a job the journal says is
    // running but this window has no progress frame for says only that — the reducer drops
    // progress on reconnect, and the panel is not allowed to guess a stage from that.
    const noItems = render(running({ job_id: "job_9", stage: "extract", items: 0 }));
    expect(noItems).toContain("extract");
    expect(noItems).not.toContain("item(s)");
    const noFrame = render(running(null));
    expect(noFrame).toContain("no stage reported to this window yet");
  });
});

describe("every control the panel emits", () => {
  it("says what it does, in a bubble, in each state the panel can be in", () => {
    // The journal is the panel with the most controls whose consequence is invisible — a run that
    // stages proposals, a switch that lets a run write memories unreviewed, a schedule that fires
    // while nobody is watching. The bubble is where each of those is explained, so the pairing is
    // gated here: a proposal row and a running job are both present, because the accept, refuse and
    // stop controls exist only in those states.
    const open = openProposal();
    const citationless: DreamProposal = { ...open, id: "prop_2", evidence: [] };
    // A parked row is a state with its own control, so it is in the audit too: the dismiss button
    // has to carry its own bubble like every other control whose consequence is invisible.
    const parked: DreamProposal[] = [
      { ...open, id: "prop_3", status: "conflict", note: "contradicts you memory f_1" },
      { ...open, id: "prop_4", status: "duplicate", note: "already held as f_1" },
    ];
    for (const view of [
      { ...initialState, dream: null },
      state({ proposals: [open, citationless, ...parked], running_job_id: "job_9" }),
      state({ auto_commit: true, dry_run: true, idle_only: false, schedule: "" }, [
        row({ value: true, pending: true, has_pending: true }),
      ]),
    ]) {
      expect(untippedControls(render(view))).toEqual([]);
    }
  });

  it("no bubble sits inside the label that names its control", () => {
    // (E2, 2026-11-12 audit) Both `DreamSchedule` checkboxes sat inside a `<label>` that also
    // held their bubble, so the whole sentence became the checkbox's accessible name. The check
    // is the shared one — see `labelStainedControls`; the schedule block renders in every state
    // where the dream layer exists, so a bare `state(...)` carries both controls.
    expect(labelStainedControls(render(state({})))).toEqual([]);
  });
});
