import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { emptyDraft, JobsPanel, parseEvery } from "./JobsPanel";
import { deriveJobs, initialState, type MaximusState } from "../state/reducer";
import { EVERY_MAX, type JobDefinition, type JobRun, type JobSurface } from "../lib/protocol";
import { MACHINE_CLOCK, type AppClock } from "../lib/time";
import { labelStainedControls, untippedControls } from "../lib/tipAudit";
// The panel's own source, through Vite's `?raw` — the route `MemoryPanel.test.tsx` takes for the
// keydown guard this suite cannot fire without a jsdom.
import jobsPanelSource from "./JobsPanel.tsx?raw";

/**
 * Rendered to a string rather than mounted — the same reason as `PerfPanel.test.tsx`: there is no
 * jsdom in this project's test setup. What is under test here is which rows the panel emits, which
 * numbers it puts next to them, and which controls it refuses to enable, all of which a static
 * render shows. The commands those controls send are covered by the backend's wire tests.
 */
function render(state: MaximusState, online = true, clock?: AppClock): string {
  return renderToStaticMarkup(
    <JobsPanel
      jobs={deriveJobs(state)}
      online={online}
      clock={clock}
      onCreate={vi.fn()}
      onUpdate={vi.fn()}
      onDelete={vi.fn()}
      onRun={vi.fn()}
      onCancelRun={vi.fn()}
      onRefresh={vi.fn()}
      onPatch={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

const JOB_TURN = "t_job_1";

function definition(over: Partial<JobDefinition> = {}): JobDefinition {
  return {
    id: "job_1",
    name: "morning briefing",
    base_prompt: "what changed since yesterday?",
    recurring_prompt: "the usual, please",
    frequency: "day",
    // 1 is what a job written before the column existed means, so the fixture says what the store
    // returns for one: the count is always there, and the row label always prints it.
    every: 1,
    start_at: "2026-10-18T09:00",
    created_at: "2026-10-17T07:00:00.000Z",
    updated_at: "2026-10-17T07:00:00.000Z",
    enabled: true,
    next_run_at: "2026-10-18T07:00:00Z",
    runs_so_far: 0,
    sent_runs: 0,
    ...over,
  };
}

function run(over: Partial<JobRun> = {}): JobRun {
  return {
    id: "run_1",
    job_id: "job_1",
    job_name: "morning briefing",
    started_at: "2026-10-17T07:00:00.000Z",
    finished_at: "2026-10-17T07:00:12.000Z",
    status: "completed",
    requested_by: "scheduler",
    prompt: "what changed since yesterday?",
    output: "three commits, one reverted",
    error: "",
    scheduled_for: "2026-10-17T09:00",
    turn_id: JOB_TURN,
    model: "qwen3.8-flash-next-iq3_s",
    note: "",
    truncated: false,
    ...over,
  };
}

function stateWith(over: Partial<JobSurface>, live?: { text: string; truncated?: boolean }): MaximusState {
  const surface: JobSurface = {
    jobs: [definition()],
    runs: [run()],
    counts: { jobs: 1, enabled: 1, runs: 1, failed: 0 },
    enabled: true,
    idle_only: true,
    catch_up: true,
    truncated: false,
    ...over,
  };
  return {
    ...initialState,
    link: { state: "open", attempts: 0 },
    jobs: surface,
    jobTurnIds: [JOB_TURN],
    jobStream: live ? { turnId: JOB_TURN, text: live.text, truncated: live.truncated ?? false } : null,
  };
}

describe("the Jobs panel with nothing to show", () => {
  it("says there is no job clock, and offers no form to write a job with", () => {
    // `jobs === null` means this build has no scheduler at all. A create form here would be an
    // offer the backend cannot honour.
    const markup = render({ ...initialState, link: { state: "open", attempts: 0 } });
    expect(markup).toContain("This build has no job clock");
    expect(markup).not.toContain("Write a job");
  });

  it("says the clock is armed and nobody has written a job yet", () => {
    const markup = render(
      stateWith({ jobs: [], runs: [], counts: { jobs: 0, enabled: 0, runs: 0, failed: 0 } }),
    );
    expect(markup).toContain("clock armed, no job written yet");
    expect(markup).toContain("no run recorded on this machine");
    expect(markup).toContain("nothing has run yet");
  });

  it("says the clock is switched off in config, which is not the same as having no jobs", () => {
    const markup = render(stateWith({ enabled: false }));
    expect(markup).toContain("the job clock is switched off");
    expect(markup).toContain("clock off in config");
  });
});

describe("the run log", () => {
  it("prints when the run happened, in both kinds of time, labelled", () => {
    // The brief's first question — *when did it run* — is answered by the backend's own stamps.
    // Reformatting them here is how "did the 09:00 run happen" gets answered an hour out: the run
    // stamps are UTC and the occurrence they belong to is local wall-clock.
    const markup = render(stateWith({}));
    expect(markup).toContain("2026-10-17T07:00:00.000Z");
    expect(markup).toContain("<i>UTC</i>");
    expect(markup).toContain("for 2026-10-17T09:00 <i>app clock</i>");
    expect(markup).toContain('data-status="completed"');
  });

  it("prints what errored, on the row it happened to", () => {
    // The brief's second question. The sentence is the backend's own, and it is never folded into
    // the status chip, because `failed` and `skipped` are different failures with different fixes.
    const markup = render(
      stateWith({
        runs: [run({ status: "failed", error: "the engine is not answering" })],
        counts: { jobs: 1, enabled: 1, runs: 1, failed: 1 },
      }),
    );
    expect(markup).toContain('class="run-error"');
    expect(markup).toContain("the engine is not answering");
    expect(markup).toContain("1 of them failed or were skipped");
  });

  it("says why a run that never reached the model was skipped", () => {
    const markup = render(
      stateWith({
        runs: [
          run({
            status: "skipped",
            output: "",
            note: "the assistant was busy for 30 minutes and this run was not started",
          }),
        ],
        counts: { jobs: 1, enabled: 1, runs: 1, failed: 1 },
      }),
    );
    expect(markup).toContain("the assistant was busy for 30 minutes");
    expect(markup).not.toContain('class="run-output"');
  });

  it("says which runs are the whole story and which are the recent ones", () => {
    const short = render(stateWith({}));
    expect(short).not.toContain("The rows below are the most recent ones");

    const long = render(stateWith({ truncated: true }));
    expect(long).toContain("The rows below are the most recent ones, not all of them.");
  });

  it("marks a run someone asked for as not tied to an occurrence", () => {
    const markup = render(stateWith({ runs: [run({ scheduled_for: "", requested_by: "user" })] }));
    expect(markup).toContain("not tied to an occurrence");
    expect(markup).toContain("asked by hand");
  });

  it("keeps the prompt each run sent, and says when the answer was cut", () => {
    const markup = render(
      stateWith({
        runs: [run({ prompt: "the usual, please", output: "a long answer", truncated: true })],
      }),
    );
    // The prompt is per run, not read off the job: an edited schedule still has a history that
    // says what used to run.
    expect(markup).toContain("the usual, please");
    expect(markup).toContain("the answer was cut short");
  });

  it("streams the live answer on the running row, and offers to stop that row", () => {
    const markup = render(
      stateWith(
        {
          runs: [run({ status: "running", finished_at: undefined, output: "" })],
          running_run_id: "run_1",
        },
        { text: "three commits" },
      ),
    );
    expect(markup).toContain('class="run-stream"');
    expect(markup).toContain("three commits");
    expect(markup).toContain("stop this run");
  });

  it("does not paint a live answer on a row that is not the one in flight", () => {
    // `jobStream` is live-only and outlives its turn; the row the backend says is running is what
    // decides where it goes.
    const markup = render(stateWith({}, { text: "three commits" }));
    expect(markup).not.toContain('class="run-stream"');
    expect(markup).toContain("three commits, one reverted");
  });
});

describe("the job rows", () => {
  it("shows the next run the backend computed, in UTC", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain("next 2026-10-18T07:00:00Z UTC");
    // The count is printed even when it is 1, because that is the string the job log writes for the
    // same schedule — a row that said "every day" next to a log line saying "every 1 day" is two
    // records of one job that cannot be checked against each other.
    expect(markup).toContain("every 1 day · from 2026-10-18T09:00");
  });

  it("says a switched-off job has no next run to promise", () => {
    const markup = render(stateWith({ jobs: [definition({ enabled: false, next_run_at: undefined })] }));
    expect(markup).toContain("switched off");
    expect(markup).not.toContain("next 2026-10-18T07:00:00Z");
  });

  it("says which of the two prompts the next run will send", () => {
    // The same rule the backend applies, read from the same count the backend applies it with: the
    // base prompt runs first, the recurring one afterwards, and a job with no recurring prompt runs
    // the base one forever.
    const first = render(stateWith({}));
    expect(first).toContain("next run sends the base prompt");

    const later = render(stateWith({ jobs: [definition({ runs_so_far: 3, sent_runs: 3 })] }));
    expect(later).toContain("next run sends the recurring prompt");

    const onePrompt = render(
      stateWith({ jobs: [definition({ runs_so_far: 3, sent_runs: 3, recurring_prompt: "" })] }),
    );
    expect(onePrompt).toContain("next run sends the base prompt");
  });

  it("still promises the base prompt when every occurrence so far was skipped", () => {
    // The bug this pins. The chip used to read `runs_so_far`, which counts every row the clock
    // wrote — including the `skipped` ones, the occurrences that never reached a prompt because the
    // assistant was busy. The scheduler picks the prompt with the count that excludes them, so a job
    // whose first two occurrences hit a busy machine was being promised its recurring prompt while
    // the clock was still about to send the base one. The history chip keeps counting the rows: a
    // skipped occurrence is part of what this job has been through.
    const html = render(stateWith({ jobs: [definition({ runs_so_far: 2, sent_runs: 0 })] }));
    expect(html).toContain("next run sends the base prompt");
    expect(html).toContain("2 runs so far");
  });

  it("refuses a second run while one holds the machine's only slot", () => {
    const markup = render(
      stateWith({
        runs: [run({ status: "running", finished_at: undefined, output: "" })],
        running_run_id: "run_1",
      }),
    );
    expect(markup).toContain("a job is running — morning briefing");
    expect(markup).toMatch(/run now<\/button>/);
    expect(markup).toContain("disabled=");
  });

  it("disables every control when the socket is closed", () => {
    const markup = render(stateWith({}), false);
    expect(markup).toContain('type="submit" disabled');
    expect(markup).toContain("schedule this job");
  });
});

describe("the create form", () => {
  it("states the two-prompt rule the backend applies, in the form that writes it", () => {
    const blank = render(stateWith({}));
    expect(blank).toContain("Leave blank to send the base prompt every time.");
    expect(blank).toContain("the base prompt is sent every time, including the first");
  });

  it("labels the start time as the app's clock, and the run stamps as UTC", () => {
    // ADR-136 moved the answer to "what time is it here" into `[clock]`: the backend parses a job's
    // `start_at` as naive wall time on *that* clock (`jobs/recurrence.py`), not on the machine the
    // page happens to be open on. A chip that still said "local" was pointing at the wrong clock.
    const markup = render(stateWith({}));
    expect(markup).toContain("start (app clock)");
    expect(markup).toContain('type="datetime-local"');
    expect(markup).toContain("from 2026-10-18T09:00 <i>app clock</i>");
    expect(markup).toContain("logs/jobs.log");
  });
});

describe("the Jobs panel: what clock the form opens on", () => {
  // The defect: `emptyDraft` seeded `start_at` from `new Date()`'s local parts, so on an install
  // whose `[clock]` rows name another zone the form opened on an hour the process would read an
  // offset away — the same two-implementation split ADR-136 exists for, on the writing side. The
  // seeding is asserted on the exported `emptyDraft` with the wall clock frozen, and once through
  // the rendered form, so the value the person actually sees in the date control is pinned too.
  it("seeds the start time on the app clock, not the machine's", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-11-02T22:17:30Z"));
      // 22:17 UTC is 07:17 the next morning in Tokyo, and the form opens on the next whole hour —
      // the rounding the draft has always done, now done on the app's wall time.
      expect(emptyDraft({ timezone: "Asia/Tokyo", daylightSaving: false }).start_at).toBe(
        "2026-11-03T08:00",
      );
      // The hour the person asked for belongs to the app's clock and survives the rounding, the
      // same order `formatClock` and the backend's `AppClock.to_utc` use.
      expect(emptyDraft({ timezone: "Asia/Tokyo", daylightSaving: true }).start_at).toBe(
        "2026-11-03T09:00",
      );
      // The backend's canonical offset spelling — `UTC+05:30`, the one ICU refuses raw — resolves
      // through the same two-line translation `lib/time.ts` keeps for the transcript.
      expect(emptyDraft({ timezone: "UTC+05:30", daylightSaving: false }).start_at).toBe(
        "2026-11-03T04:00",
      );
      // A zone this page's ICU cannot name falls back to the machine's own wall time exactly as
      // `formatClock` does, and an empty zone — every install before `[clock]` exists — is that
      // same fallback.
      expect(emptyDraft({ timezone: "Not/AZone", daylightSaving: false }).start_at).toBe(
        emptyDraft(MACHINE_CLOCK).start_at,
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("puts that seeded time in the date control the form opens with", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-11-02T22:17:30Z"));
      const markup = render(stateWith({}), true, { timezone: "Asia/Tokyo", daylightSaving: false });
      expect(markup).toContain('value="2026-11-03T08:00"');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("the count and the unit", () => {
  it("says the count on the row, pluralised by the count and not by the unit", () => {
    const quarter = render(stateWith({ jobs: [definition({ frequency: "minute", every: 15 })] }));
    expect(quarter).toContain("every 15 minutes · from 2026-10-18T09:00");

    // The same unit, one of it: the plural belongs to the count, which is the rule
    // `describe_interval` writes into the job log with the same words.
    const hourly = render(stateWith({ jobs: [definition({ frequency: "hour", every: 1 })] }));
    expect(hourly).toContain("every 1 hour · from 2026-10-18T09:00");

    // The count means the same thing on the units it was not added for.
    const fortnight = render(stateWith({ jobs: [definition({ frequency: "week", every: 2 })] }));
    expect(fortnight).toContain("every 2 weeks · from 2026-10-18T09:00");
  });

  it("offers the count as a box, bounded the way the backend bounds it", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain('type="number"');
    expect(markup).toContain('min="1"');
    // The bound is the protocol's own constant, which is the number the command model refuses above.
    expect(markup).toContain(`max="${EVERY_MAX}"`);
    // The blank form opens at one of the unit it names — the schedule "every day" describes. A blank
    // box would be a field the person has to notice exists before they can submit anything.
    expect(markup).toContain('value="1"');
  });

  it("offers all six units, and names them as nouns the count reads against", () => {
    const markup = render(stateWith({}));
    for (const unit of ["minutes", "hours", "days", "weeks", "months", "years"]) {
      expect(markup).toContain(`>${unit}</option>`);
    }
  });

  it("says in the form what the count it is holding means", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain("every 1 day");
    // The part a person is most likely to have assumed wrongly: the count is counted from the anchor,
    // not from the top of the next unit.
    expect(markup).toContain("comes back at :07 and not on the hour");
    expect(markup).toContain("every 3 months from 31 January runs on 30 April");
  });

  it("reads the box the way the wire does, and refuses everything that is not a plain count", () => {
    expect(parseEvery("1")).toBe(1);
    expect(parseEvery("15")).toBe(15);
    expect(parseEvery(" 15 ")).toBe(15);
    expect(parseEvery(String(EVERY_MAX))).toBe(EVERY_MAX);

    // `parseInt` alone reads all of these as a number. The round trip back to what was typed is what
    // says the box holds a count rather than something that starts with one — and 0 and 1001 are the
    // two ends the column's `CHECK` and the command model refuse, so they are refused here too.
    for (const notACount of ["", "0", "-5", "015", "15.5", "15 minutes", "1e3", "0.5"]) {
      expect(parseEvery(notACount)).toBeNull();
    }
    expect(parseEvery(String(EVERY_MAX + 1))).toBeNull();
  });
});

describe("the two live settings", () => {
  it("says the catch-up box is read on the clock's next pass, not at the next launch", () => {
    // The bubble used to send a person to a restart for a setting that needs none. The scheduler
    // re-reads `[jobs].catch_up` on every pass (`_catch_up_allowed`), `apply_config` adopts a new
    // `[jobs]` block without a relaunch, and `scripts/jobs-probe.mjs` measures the patch landing in
    // the running process — so the old sentence described a delay this checkbox does not have. The
    // claim is what is pinned here, not the phrasing.
    const html = render(stateWith({}));
    expect(html).toContain("clock re-reads it on");
    expect(html).toContain("rather than at the next launch");
    expect(html).not.toContain("Read at startup");
  });
});

describe("every control the panel emits", () => {
  it("says what it does, in a bubble, in each state the panel can be in", () => {
    // The brief asked for a bubble over every setting and button, and prose that lives only in the
    // source is prose a later edit can drop without anything noticing. The pairing is only visible in
    // rendered markup, so that is where it is checked. The three states are the three the panel can
    // reach: no scheduler at all, a normal one, and one with a run in flight — the stop button exists
    // only in the last, and the disabled-everything case is the same markup with `disabled` on it.
    for (const state of [
      { ...initialState, link: { state: "open" as const, attempts: 0 } },
      stateWith({ enabled: false, idle_only: false, catch_up: false }),
      stateWith(
        {
          runs: [run({ status: "running", finished_at: undefined, output: "" })],
          running_run_id: "run_1",
        },
        { text: "three commits" },
      ),
    ]) {
      expect(untippedControls(render(state))).toEqual([]);
    }
  });

  it("no bubble sits inside the label that names its control", () => {
    // (E2, 2026-11-12 audit) NINE controls on this panel had their bubble inside their own
    // `<label>`: the two live-setting switches, all six write-job fields (the form always
    // renders), and every row's enable box — each one's accessible name was the whole sentence.
    // The states below carry all nine; see `labelStainedControls` for the law.
    for (const state of [
      stateWith({ enabled: false, idle_only: false, catch_up: false }),
      stateWith({ jobs: [definition()], counts: { jobs: 1, enabled: 1, runs: 0, failed: 0 } }),
    ]) {
      expect(labelStainedControls(render(state))).toEqual([]);
    }
  });
});

describe("the Escape guard over the form", () => {
  it("swallows Escape only around the fields that answer it, not the whole form (F4)", () => {
    /*
      (F4, 2026-11-12 audit) The twin of the MemoryPanel defect: the guard matched `.job-form` —
      the whole form, which always renders — while NOTHING inside it answers Escape. A press over
      the submit button, a help sentence or an untouched name box closed nothing, abandoned
      nothing, disarmed nothing: the gesture simply vanished. The guard now names the typed
      controls — text and datetime boxes, the select's popup, the prompt areas — which is the set
      the browser itself spends Escape on (E5 found the same for the documents clock); over the
      rest of the form Escape closes the panel, exactly what the close bubble promises ("a draft
      typed into the form below is the only thing this discards"). Pinned at the source like the
      E5/E4 guards: no jsdom to fire the keypress.
    */
    const shape = /const inField =[\s\S]*?closest\("([^"]*)"\)[\s\S]*?if \(event\.key === "Escape"/;
    const guard = jobsPanelSource.match(shape);
    expect(guard, "the Escape guard was rewritten — re-pin this against the new shape").not.toBeNull();
    expect(guard![1]).toContain(".job-form input");
    expect(guard![1]).toContain(".job-form textarea");
    expect(guard![1]).toContain(".job-form select");
    expect(guard![1]).not.toBe(".job-form");
  });
});

describe("the form says its own constraints (ADR-191)", () => {
  /*
    The same 2026-11-15 ask reaches this panel. The name and the two prompts carry `maxLength`
    caps that no keystroke or paste can break, so no popup is reachable there — the honest
    popup site is the one shape this panel CAN break, an emptied date-and-time box — and the
    caps get said in the tooltips they belong to, quoted off the same constants the gate and
    `maxLength` read. The count box already explains itself — the hint paragraph under the row
    swaps its whole text on `count === null` — and is left alone.
  */
  it("an emptied start box raises a popup instead of a silent greyed button", () => {
    expect(jobsPanelSource).toContain('<p className="field-problem" role="alert">');
    expect(jobsPanelSource).toContain("the series has nothing to start from");
    expect(jobsPanelSource).toContain("an empty box arms nothing");
  });
  it("the length caps are spelled in their tooltips, off the constants that enforce them", () => {
    expect(jobsPanelSource).toMatch(
      /\$\{NAME_LIMIT\} characters, and the box stops typing past that\./,
    );
    expect(
      (
        jobsPanelSource.match(
          /\$\{PROMPT_LIMIT\} characters, and the box stops typing past that\./g,
        ) ?? []
      ).length,
    ).toBe(2);
  });
});
