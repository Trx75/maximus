import { useEffect, useRef, useState } from "react";
import { EVERY_MAX, type JobDefinition, type JobFrequency, type JobRun } from "../lib/protocol";
import type { JobsView } from "../state/reducer";
import { MACHINE_CLOCK, type AppClock } from "../lib/time";
import { Tipped, tipId } from "./InfoTip";

/**
 * What the create form holds. Mirrors `job.create` except for `every`, which is the *text* in the
 * count box: a number input that rewrites an edit it considers invalid is an input you cannot
 * clear, so the parse happens once, in `submit()`, and the box keeps what was typed.
 */
export interface JobDraft {
  name: string;
  base_prompt: string;
  recurring_prompt: string;
  frequency: JobFrequency;
  /**
   * Wall-clock on the app's clock (the `[clock]` rows), `YYYY-MM-DDTHH:MM` — the exact shape a
   * `datetime-local` input produces, and the exact shape the backend reads against that clock.
   */
  start_at: string;
  /** The count as typed. Parsed by `parseEvery`; an unparseable box disables the button. */
  every: string;
}

/** The draft with the count parsed — the shape `job.create` actually takes. */
export type JobCreate = Omit<JobDraft, "every"> & { every: number };

/**
 * What the edit form sends: the id, and only the fields that actually changed.
 *
 * A patch rather than a rewrite because the backend reads an absent field as "leave it alone",
 * which is what stops a window that has been open since breakfast from undoing an edit made in a
 * window that was just opened. An empty `recurring_prompt` is deliberately *not* absent: it is how
 * this form says "go back to the base prompt every time".
 */
export interface JobPatch {
  job_id: string;
  name?: string;
  base_prompt?: string;
  recurring_prompt?: string;
  frequency?: JobFrequency;
  /** Sent on its own, so moving the unit cannot rewrite the count and vice versa. */
  every?: number;
  start_at?: string;
  enabled?: boolean;
}

interface Props {
  /**
   * Null when this build has no job clock at all — a different sentence from `state: "off"`,
   * which means the clock exists and `[jobs].enabled` switched it off. See `deriveJobs`.
   */
  jobs: JobsView | null;
  online: boolean;
  /**
   * The app's clock — the two `[clock]` rows — for seeding the create form's start time (ADR-136).
   * The backend parses a job's `start_at` as naive wall time on *that* clock (`jobs/recurrence.py`),
   * so the form has to open on it; the default is this machine's own, which is what an install with
   * no `[clock]` rows runs on anyway. The same prop the transcript reads through `readAppClock`.
   */
  clock?: AppClock;
  onCreate: (job: JobCreate) => void;
  onUpdate: (patch: JobPatch) => void;
  onDelete: (jobId: string) => void;
  onRun: (jobId: string) => void;
  onCancelRun: (runId: string) => void;
  onRefresh: () => void;
  /** The idle gate and the catch-up rule are live settings, so they go the settings way. */
  onPatch: (patch: Record<string, unknown>) => void;
  onClose: () => void;
}

/**
 * The unit, named on its own — the count lives in the box next to it, so the two read as one
 * sentence: "every [15] [minutes]". The two sub-day units are first because they are the ones the
 * count box was added for, and the count means the same thing for all six.
 */
const FREQUENCIES: { value: JobFrequency; label: string }[] = [
  { value: "minute", label: "minutes" },
  { value: "hour", label: "hours" },
  { value: "day", label: "days" },
  { value: "week", label: "weeks" },
  { value: "month", label: "months" },
  { value: "year", label: "years" },
];

/**
 * One schedule, said out loud: "every 15 minutes", "every 1 hour".
 *
 * This mirrors `describe_interval` in `backend/maximus/jobs/recurrence.py`, which writes the same
 * words into the job log. Two places saying "every 15 minutes" in two different ways is how a log
 * line and a panel row stop being checkable against each other, so the rule — the count decides
 * the plural, and every unit pluralises regularly — is written twice and pointed at itself.
 */
function describeInterval(frequency: JobFrequency, every: number): string {
  return `every ${every} ${frequency}${every === 1 ? "" : "s"}`;
}

/**
 * The count as the wire wants it, or null when the box does not hold one.
 *
 * `parseInt` alone would read "15 minutes", "15.5" and "015" as 15, so the round trip has to come
 * back equal to what was typed — plain digits, nothing else. The backend refuses the same values
 * (`ge=1`, `le=1000` on the command model, `CHECK (every >= 1)` on the column); this only says so
 * before the round trip, the way `NAME_LIMIT` and `CLOCK_PATTERN` do.
 */
export function parseEvery(text: string): number | null {
  const typed = text.trim();
  const parsed = Number.parseInt(typed, 10);
  if (!Number.isInteger(parsed) || parsed < 1 || parsed > EVERY_MAX) return null;
  return String(parsed) === typed ? parsed : null;
}

/**
 * The backend's own limits, mirrored for a hint and for a disabled button rather than as a second
 * authority. The command model still refuses what this lets through; this only says so before the
 * round trip, the same way `McpPanel` mirrors the server-name rule.
 */
const NAME_LIMIT = 80;
const PROMPT_LIMIT = 8_000;

/** The clock shape `events.py` accepts, checked here only to explain a refusal early. */
const CLOCK_PATTERN = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/;

/**
 * The jobs this machine holds, when each will next run, and what every run did.
 *
 * Four rules this panel is built to keep:
 *
 * * **Nothing is applied locally.** Every control sends a command and waits for the `jobs.state`
 *   frame that answers it, so a row never shows a schedule the backend did not accept. That
 *   matters here more than anywhere else in this app: a schedule is the one thing on this screen
 *   that carries a *time*, and "the panel says 09:00 while the clock never armed" is the failure
 *   this codebase refuses everywhere.
 * * **The two timestamps are labelled, not smoothed over.** A job's start time is wall-clock on the
 *   app's clock — the `[clock]` section's zone, which is this machine's only until a person names
 *   another (ADR-136) — because that is the clock the scheduler reads the anchor against; every run
 *   stamp is UTC, because that is what the store writes. Printing both as if they were one kind of
 *   time is how a "did the 09:00 run happen" question gets answered an hour out.
 * * **A run row is the record.** The live answer streams into the running row while it runs, and the
 *   row the backend wrote is what stays. A job's turn never enters the conversation — the reducer
 *   keeps it out — so this is the only place a scheduled answer can be read, and the only place a
 *   scheduled failure is admitted to.
 * * **Deleting is two clicks, and says what it takes with it.** A job's run log belongs to the job,
 *   so removing the job removes the history the panel exists to show.
 */
export function JobsPanel({
  jobs,
  online,
  clock = MACHINE_CLOCK,
  onCreate,
  onUpdate,
  onDelete,
  onRun,
  onCancelRun,
  onRefresh,
  onPatch,
  onClose,
}: Props) {
  const [draft, setDraft] = useState<JobDraft>(() => emptyDraft(clock));
  /** Null means the form is writing a new job; an id means it is editing that one. */
  const [editingId, setEditingId] = useState<string | null>(null);
  const [armed, setArmed] = useState<string | null>(null);
  /**
   * The last values this form sent, and for which job. The frame that answers our own send must not
   * look like somebody else's edit and wipe what the person is typing — the discipline
   * `DreamSchedule` keeps with its `sent` ref, applied to a five-field form.
   */
  const sent = useRef<{ id: string | null; draft: JobDraft }>({
    id: null,
    draft: emptyDraft(clock),
  });

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // A field being edited swallows Escape to abandon the edit; only an Escape that reaches the
      // panel itself closes it. Same rule as the settings and server drawers — but the guard used
      // to name `.job-form`, the whole form, while nothing in it answered the key (F4,
      // 2026-11-12 audit): over a button, a help sentence or an untouched box the gesture
      // vanished, closing nothing and discarding nothing. It now names the form's typed controls:
      // the text and datetime boxes (a browser spends Escape on its own picker there — E5's
      // finding for the documents clock), the select's popup, and the prompt areas. Anywhere
      // else in the form, Escape closes the panel, which is exactly what the close bubble says a
      // close discards: "a draft typed into the form below is the only thing this discards".
      const target = event.target;
      const inField =
        target instanceof HTMLElement &&
        target.closest(".job-form input, .job-form textarea, .job-form select") !== null;
      if (event.key === "Escape" && !inField) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const editing =
    editingId === null ? null : (jobs?.jobs.find((job) => job.id === editingId) ?? null);
  const editedUpdatedAt = editing?.updated_at ?? "";

  useEffect(() => {
    if (editingId === null) return;
    if (editing === null) {
      // The job is gone — deleted here, or in another window. Its half-finished edit has nothing to
      // attach to, and a form still holding its text would be offering to re-create a job the
      // person just asked not to keep.
      setEditingId(null);
      setDraft(emptyDraft(clock));
      setArmed(null);
      return;
    }
    // Adopt the backend's row unless this form is holding an edit the backend has not answered yet.
    if (sent.current.id === editingId && sameDraft(sent.current.draft, draftFrom(editing))) return;
    setDraft(draftFrom(editing));
  }, [editingId, editing, editedUpdatedAt]);

  if (jobs === null) {
    return (
      <aside className="jobs" role="dialog" aria-label="Scheduled jobs">
        <header>
          <h2>Scheduled jobs</h2>
          <Tipped
            id={tipId("jobs_close")}
            place="below-left"
            text={
              "Closes this panel. Nothing is changed or cancelled: a running job keeps running, its " +
              "turns are in the run log rather than in this window anyway, and a draft typed into " +
              "the form below is the only thing this discards."
            }
          >
            <button type="button" onClick={onClose}>
              close
            </button>
          </Tipped>
        </header>
        <p className="jobs-note">
          This build has no job clock. Nothing runs a prompt on a schedule, and nothing calls the
          model while you are away.
        </p>
      </aside>
    );
  }

  const running = jobs.state === "running";
  // A `problem` on the frame is a note about the last command, not a lock: the way to fix a job the
  // backend refused is another command. Only a closed socket stops the buttons.
  const canSend = online;

  function submit() {
    const trimmed: JobDraft = {
      name: draft.name.trim(),
      base_prompt: draft.base_prompt.trim(),
      recurring_prompt: draft.recurring_prompt.trim(),
      frequency: draft.frequency,
      start_at: draft.start_at,
      every: draft.every.trim(),
    };
    const parsed = parseEvery(trimmed.every);
    // The whole guard, not just the count. Pressing Enter in a text box submits a form even when its
    // submit button is disabled, so a send that re-checks one condition lets every other one
    // through — an empty prompt or a start time like "7am" would reach the backend as a job. The
    // button and the send have to read the same rule, or the rule is only decoration.
    if (!canSubmit || parsed === null) return;
    if (editingId === null) {
      sent.current = { id: null, draft: trimmed };
      onCreate({ ...trimmed, every: parsed });
      // Cleared before the answer arrives, and the answer is what repaints the list — the same
      // order the server drawer uses, so a refused job never looks like a draft still being fixed.
      setDraft(emptyDraft(clock));
      setArmed(null);
      return;
    }
    const row = jobs?.jobs.find((job) => job.id === editingId);
    if (row === undefined || row === null) return;
    const before = draftFrom(row);
    const patch: JobPatch = { job_id: editingId };
    if (trimmed.name !== before.name) patch.name = trimmed.name;
    if (trimmed.base_prompt !== before.base_prompt) patch.base_prompt = trimmed.base_prompt;
    // Sent even when it is empty: that is the instruction to drop the recurring prompt.
    if (trimmed.recurring_prompt !== before.recurring_prompt) {
      patch.recurring_prompt = trimmed.recurring_prompt;
    }
    if (trimmed.frequency !== before.frequency) patch.frequency = trimmed.frequency;
    // Compared as a number, so "015" is not an edit and "15" on a job that already means 15 is not
    // either — the box holds text, the schedule holds a count.
    if (parsed !== row.every) patch.every = parsed;
    if (trimmed.start_at !== before.start_at) patch.start_at = trimmed.start_at;
    if (Object.keys(patch).length === 1) return;
    sent.current = { id: editingId, draft: trimmed };
    onUpdate(patch);
  }

  function startEdit(job: JobDefinition) {
    setEditingId(job.id);
    setDraft(draftFrom(job));
    sent.current = { id: job.id, draft: draftFrom(job) };
    setArmed(null);
  }

  function stopEdit() {
    setEditingId(null);
    setDraft(emptyDraft(clock));
    sent.current = { id: null, draft: emptyDraft(clock) };
  }

  const dirty =
    editing === null
      ? true
      : !sameDraft(
          {
            name: draft.name.trim(),
            base_prompt: draft.base_prompt.trim(),
            recurring_prompt: draft.recurring_prompt.trim(),
            frequency: draft.frequency,
            start_at: draft.start_at,
            every: draft.every.trim(),
          },
          draftFrom(editing),
        );
  const count = parseEvery(draft.every);
  // The one shape this form can be broken into that the count box's self-explaining hint
  // does not already explain: an emptied date-and-time box. The button has been greyed over
  // it silently; now the box says what is missing (ADR-191).
  const startAtProblem = CLOCK_PATTERN.test(draft.start_at)
    ? ""
    : "a start needs a date and a time — without them the series has nothing to start from.";
  const canSubmit =
    canSend &&
    dirty &&
    draft.name.trim() !== "" &&
    draft.name.trim().length <= NAME_LIMIT &&
    draft.base_prompt.trim() !== "" &&
    draft.base_prompt.length <= PROMPT_LIMIT &&
    draft.recurring_prompt.length <= PROMPT_LIMIT &&
    startAtProblem === "" &&
    count !== null;

  return (
    <aside className="jobs" role="dialog" aria-label="Scheduled jobs">
      <header>
        <h2>Scheduled jobs</h2>
        <Tipped
          id={tipId("jobs_close")}
          place="below-left"
          text={
            "Closes this panel. Nothing is changed or cancelled: a running job keeps running, its " +
            "turns are in the run log rather than in this window anyway, and a draft typed into the " +
            "form below is the only thing this discards."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      <p className="jobs-state" data-state={jobs.state}>
        {jobs.state === "running"
          ? `a job is running${jobs.runningRun ? ` — ${jobs.runningRun.job_name}` : ""}`
          : jobs.state === "off"
            ? "the job clock is switched off"
            : jobs.state === "idle"
              ? "clock armed, no job written yet"
              : jobs.nextRunAt
                ? `clock armed, next run ${jobs.nextRunAt} UTC`
                : "clock armed, nothing scheduled ahead"}
      </p>

      {/*
        The rules as the backend reported them, drawn even when they are the default. An absent
        chip would read as "not applicable" rather than "off, on purpose", and these three decide
        whether a run is going to interrupt the person at the keyboard.
      */}
      <div className="jobs-rules">
        <Tipped
          id={tipId("jobs_rule_enabled")}
          text={
            "Whether the clock was armed when this process started — stated because a job that never " +
            "runs looks identical, in the job list, to a job that was never written. Switching it is " +
            "a settings change and needs a restart."
          }
        >
          <span className="chip" data-effect={jobs.enabled ? "read-only" : "destructive"}>
            {jobs.enabled ? "clock armed at launch" : "clock off in config"}
          </span>
        </Tipped>
        <Tipped
          id={tipId("jobs_rule_idle")}
          text={
            "Whether a run waits for the assistant to be idle. A run due while you are talking waits " +
            "and tries again, and if it waits too long the log records it as skipped rather than " +
            "pretending it ran. This one applies straight away — for each run, not at launch."
          }
        >
          <span className="chip" data-effect={jobs.idleOnly ? "read-only" : "unclassified"}>
            {jobs.idleOnly ? "waits until the assistant is idle" : "may run while you are talking"}
          </span>
        </Tipped>
        <Tipped
          id={tipId("jobs_rule_catchup")}
          text={
            "What happens to an occurrence this machine was asleep or switched off through. Ticked, " +
            "the next launch runs the missed one once, through the same idle gate as a scheduled " +
            "run; left alone, it is simply gone. This one is decided at startup: changing it now " +
            "changes the next launch, not tonight."
          }
        >
          <span className="chip" data-effect={jobs.catchUp ? "read-only" : "unclassified"}>
            {jobs.catchUp ? "makes up a run the machine missed" : "a missed run stays missed"}
          </span>
        </Tipped>
      </div>

      {/*
        Two live settings, sent the way the settings panel sends them: the patch goes out, and the
        `jobs.state` frame that answers it is what repaints the box. `enabled` and `log_file` are
        deliberately not here — the clock is armed at launch and the handler holding the log file
        open is the thing a change would replace, so both are refused until a restart.
      */}
      <div className="jobs-switches">
        <label>
          <Tipped
            id={tipId("jobs_idle_only")}
            text={
              "Unticked, a job calls the model while you are mid-conversation and its answer arrives " +
              "in the same window. Ticked, it waits for a gap. It takes effect on the next run, not " +
              "the next launch, and the box is redrawn from what the process reported adopting — not " +
              "from what was clicked."
            }
          >
            {/* E2 (2026-11-12 audit): this panel's labels wrap their controls for layout AND hold
                the bubble — the whole sentence would be the accessible name. Every label-wrapped
                control here carries its own `aria-label` now; the pinned audit test refuses the
                shape panel-wide (`labelStainedControls`). */}
            <input
              type="checkbox"
              aria-label="wait until the assistant is idle"
              checked={jobs.idleOnly}
              disabled={!online}
              onChange={(event) => onPatch({ jobs: { idle_only: event.target.checked } })}
            />
          </Tipped>
          <span>wait until the assistant is idle</span>
        </label>
        <label>
          <Tipped
            id={tipId("jobs_catch_up")}
            text={
              "Ticked, an occurrence this machine slept through is made up once the next time the " +
              "clock looks for a run it owes, and the log says which occurrence that run covered. " +
              "Unticked, a missed occurrence stays missed. This box is live: the clock re-reads it on " +
              "each pass, so a change lands within the poll interval rather than at the next launch. " +
              "Ticking it reaches back over occurrences that passed before this process started; " +
              "unticking stops those being made up from here on."
            }
          >
            <input
              type="checkbox"
              aria-label="make up a run this machine slept through"
              checked={jobs.catchUp}
              disabled={!online}
              onChange={(event) => onPatch({ jobs: { catch_up: event.target.checked } })}
            />
          </Tipped>
          <span>make up a run this machine slept through</span>
        </label>
        <p className="jobs-note">
          A run that is due while the assistant is busy waits and tries again rather than skipping;
          if it waits too long the run log says so and marks it skipped. Turning the clock off
          itself, and the log file the runs are written to, are settings-panel changes and need a
          restart.
        </p>
      </div>

      {/* A refusal — a command that named a job that is not there, a start time the backend would
          not parse — sits next to the list it is about, not in a banner over the conversation. */}
      {jobs.problem ? <p className="jobs-problem">{jobs.problem}</p> : null}

      <div className="jobs-actions">
        <Tipped
          id={tipId("jobs_refresh")}
          place="below-left"
          text={
            "Asks the process for the job list and the run log again, and repaints from the answer. " +
            "The panel already redraws itself whenever the process reports something — this is for " +
            "the moments where being sure is worth the round trip."
          }
        >
          <button type="button" disabled={!online} onClick={onRefresh}>
            refresh
          </button>
        </Tipped>
      </div>

      <p className="jobs-note">
        {jobs.counts.jobs === 0
          ? "no job written yet. "
          : `${jobs.counts.jobs} job${jobs.counts.jobs === 1 ? "" : "s"}, ${jobs.counts.enabled} enabled. `}
        {jobs.counts.runs === 0
          ? "no run recorded on this machine. "
          : `${jobs.counts.runs} run${jobs.counts.runs === 1 ? "" : "s"} recorded`}
        {jobs.counts.failed > 0
          ? `, ${jobs.counts.failed} of them failed or were skipped.`
          : jobs.counts.runs > 0
            ? "."
            : ""}{" "}
        Every run also leaves its lines in the job log file — <code>logs/jobs.log</code> in your data
        directory unless <code>[jobs].log_file</code> says otherwise.
        {jobs.truncated ? " The rows below are the most recent ones, not all of them." : ""}
      </p>

      {jobs.jobs.length > 0 ? (
        <section className="jobs-section">
          <h3>Jobs</h3>
          <ul className="job-list">
            {jobs.jobs.map((job) => (
              <JobRow
                key={job.id}
                job={job}
                online={online}
                running={running}
                armed={armed === job.id}
                editing={editingId === job.id}
                onArm={(id) => setArmed(armed === id ? null : id)}
                onDisarm={() => setArmed(null)}
                onToggle={(enabled) => onUpdate({ job_id: job.id, enabled })}
                onRun={() => onRun(job.id)}
                onEdit={() => startEdit(job)}
                onDelete={() => {
                  onDelete(job.id);
                  if (editingId === job.id) stopEdit();
                  setArmed(null);
                }}
              />
            ))}
          </ul>
        </section>
      ) : null}

      <form
        className="job-form"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <h3>{editing === null ? "Write a job" : `Edit “${editing.name}”`}</h3>
        <p className="job-hint">
          A job is a start time, a count and a unit, and the prompt or two it sends. The start time
          anchors
          the series rather than naming a one-off moment: a daily job starting 2026-10-14T09:00 runs
          at 09:00 on the 15th, the 16th, and every day after, and the first run is the next
          occurrence that has not passed. Writing a job never runs it — “run now” below does, and
          writes the same run-log row a scheduled run does.
        </p>

        <label>
          <span>name</span>
          <Tipped
            id={tipId("job_form_name")}
            text={
              "The name the run log is filed under, so it is worth choosing once and keeping: " +
              "renaming a job does not rename its existing runs — the history keeps the old name. It " +
              "is not a permission and nothing about the schedule depends on it. The only rule on it " +
              `is length: ${NAME_LIMIT} characters, and the box stops typing past that.`
            }
          >
            <input
              type="text"
              aria-label="name"
              value={draft.name}
              maxLength={NAME_LIMIT}
              placeholder="morning briefing"
              disabled={!online}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
            />
          </Tipped>
        </label>

        <div className="job-form-row">
          <label>
            <span>start (app clock)</span>
            {/*
              `datetime-local` produces exactly the `YYYY-MM-DDTHH:MM` the wire asks for, with no
              offset — which is the point: the job is set against the app's clock (the zone in
              Settings → clock), and the backend refuses a value that carries one.
            */}
            <Tipped
              id={tipId("job_form_start")}
              text={
                "The moment the series is counted from, on the app's clock — the zone named under " +
                "clock in Settings, not necessarily this machine's — and not a one-off appointment: " +
                "the first run is the next occurrence that has not passed, so a start time in the " +
                "past is normal and means “the series began earlier”. It is sent without a timezone " +
                "offset on purpose: the backend refuses one. The box is a date-and-time picker, and " +
                "an empty box arms nothing: until a moment is picked a popup under the box says so " +
                "and the write button stays greyed."
              }
            >
              <input
                type="datetime-local"
                aria-label="start (app clock)"
                value={draft.start_at}
                step={60}
                disabled={!online}
                onChange={(event) => setDraft({ ...draft, start_at: event.target.value })}
              />
            </Tipped>
            {startAtProblem ? <p className="field-problem" role="alert">{startAtProblem}</p> : null}
          </label>
          <label>
            {/*
              The count and the unit are two controls that read as one sentence, "every 15 minutes",
              and the count is here for all six units rather than only the two it was added for. A
              field that means something for minutes and hours and has to be remembered to ignore for
              days, weeks, months and years is a field that lies about the other four — and "every 2
              weeks" is a schedule people ask for.
            */}
            <span>every</span>
            <Tipped
              id={tipId("job_form_every")}
              text={
                "How many units apart the runs are, read with the unit beside it as one sentence. It " +
                "applies to every unit — “every 2 weeks” is a schedule people ask for. Zero is " +
                "refused rather than clamped: an occurrence every instant is not a schedule. The " +
                "line under the row restates the pair in words."
              }
            >
              <input
                type="number"
                aria-label="every"
                value={draft.every}
                min={1}
                max={EVERY_MAX}
                step={1}
                inputMode="numeric"
                disabled={!online}
                onChange={(event) => setDraft({ ...draft, every: event.target.value })}
              />
            </Tipped>
          </label>
          <label>
            <span>unit</span>
            <Tipped
              id={tipId("job_form_unit")}
              text={
                "The unit the count is in. The interval is counted from the start time rather than " +
                "from the top of the next unit — which is what makes a monthly job keep the " +
                "day-of-month it started on. Nothing here computes the next occurrences: the line " +
                "under the panel states the one the backend reported."
              }
            >
              <select
                aria-label="unit"
                value={draft.frequency}
                disabled={!online}
                onChange={(event) =>
                  setDraft({ ...draft, frequency: event.target.value as JobFrequency })
                }
              >
                {FREQUENCIES.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </Tipped>
          </label>
        </div>

        {/*
          The count restated in words, because a box holding `15` next to a select holding `minutes`
          is two controls and the person has to be able to see the one schedule they described. The
          two examples are fixed rather than computed: deriving the next occurrences here would put a
          second recurrence engine in the panel, and this codebase refuses a panel that guesses at a
          time the backend has not confirmed.
        */}
        <p className="job-hint">
          {count === null ? (
            <>
              The count has to be a plain whole number from 1 to {EVERY_MAX} — not <code>0</code>, not{" "}
              <code>15.5</code>, not <code>015</code>. A count of zero would mean an occurrence every
              instant, and the backend refuses one.
            </>
          ) : (
            <>
              <b>{describeInterval(draft.frequency, count)}</b>, counted from the start time rather
              than from the top of the next unit: for minutes and hours, a job starting at 09:07 comes
              back at :07 and not on the hour; for months, every 3 months from 31 January runs on 30
              April and comes back to 31 July. A minute or hour job also meets the twice-yearly clock
              change — every run logs which occurrence it covers, so the log answers that instead of a
              guess made here.
            </>
          )}
        </p>

        <label>
          <span>base prompt — the first run, and every run if there is no recurring one</span>
          <Tipped
            id={tipId("job_form_base_prompt")}
            text={
              "The prompt the job sends — the first run, and every run if there is no recurring one " +
              "below. The model reads it the way it reads anything typed in the chat box, with the " +
              "same tools and approval rules — which is why a job that needs a tool it has never " +
              "been given stops and asks, nobody is there to answer, and the run fails and says so " +
              `in the log. ${PROMPT_LIMIT} characters, and the box stops typing past that.`
            }
          >
            <textarea
              aria-label="base prompt — the first run, and every run if there is no recurring one"
              value={draft.base_prompt}
              rows={4}
              maxLength={PROMPT_LIMIT}
              placeholder="Summarise what changed in this project since yesterday."
              disabled={!online}
              onChange={(event) => setDraft({ ...draft, base_prompt: event.target.value })}
            />
          </Tipped>
        </label>

        <label>
          <span>recurring prompt — optional, from the second run on</span>
          <Tipped
            id={tipId("job_form_recurring_prompt")}
            text={
              "The prompt from the second run on. Left blank, the base prompt is sent every time. " +
              "Clearing a prompt that was set is an instruction to go back to the base one, not a " +
              "no-op. Editing either one does not rewrite the run log: what ran last week ran with " +
              "last week's wording, and that is the record. " +
              `${PROMPT_LIMIT} characters, and the box stops typing past that.`
            }
          >
            <textarea
              aria-label="recurring prompt — optional, from the second run on"
              value={draft.recurring_prompt}
              rows={3}
              maxLength={PROMPT_LIMIT}
              placeholder="Leave blank to send the base prompt every time."
              disabled={!online}
              onChange={(event) => setDraft({ ...draft, recurring_prompt: event.target.value })}
            />
          </Tipped>
        </label>

        <p className="job-hint">
          {draft.recurring_prompt.trim() === ""
            ? "With no recurring prompt, the base prompt is sent every time, including the first."
            : "The base prompt runs once; every run after that sends the recurring prompt. Editing a prompt does not rewrite the run log — what ran last week ran with last week's prompt, and that is the record."}
        </p>

        <div className="job-form-actions">
          <Tipped
            id={tipId("job_form_submit")}
            text={
              (editing === null
                ? "Writes the job and puts it on the clock. It runs nothing: the first occurrence is " +
                  "the next one that has not passed, and “run now” on the row is how you check it " +
                  "works first. "
                : "Sends only the fields that actually changed, and the row repaints from what the " +
                  "process reports, not from what was typed. "
              ) +
              "It is greyed until the form is both complete and different — a job saved with a " +
              "half-typed time or an unparsable count would be a schedule nobody meant."
            }
          >
            <button type="submit" disabled={!canSubmit}>
              {editing === null ? "schedule this job" : "save changes"}
            </button>
          </Tipped>
          {editing === null ? null : (
            <Tipped
              id={tipId("job_form_stop_editing")}
              place="below-left"
              text={
                "Puts the form back to writing a new job and throws away the draft. Nothing was " +
                "changed by opening the row or typing in the form — the job still holds what it " +
                "held — so this is a way out, not an undo."
              }
            >
              <button type="button" onClick={stopEdit}>
                stop editing
              </button>
            </Tipped>
          )}
        </div>
      </form>

      <section className="jobs-section">
        <h3>Run log</h3>
        {jobs.runs.length === 0 ? (
          <p className="jobs-note">
            nothing has run yet. “run now” on a job is how you check it works before trusting a
            schedule with it.
          </p>
        ) : (
          <ul className="run-list">
            {jobs.runs.map((run) => (
              <RunRow
                key={run.id}
                run={run}
                online={online}
                stream={jobs.runningRun?.id === run.id ? jobs.stream : null}
                onCancelRun={onCancelRun}
              />
            ))}
          </ul>
        )}
      </section>
    </aside>
  );
}

function JobRow({
  job,
  online,
  running,
  armed,
  editing,
  onArm,
  onDisarm,
  onToggle,
  onRun,
  onEdit,
  onDelete,
}: {
  job: JobDefinition;
  online: boolean;
  /** A run holds the machine's one inference slot, so a second run is refused, not queued. */
  running: boolean;
  armed: boolean;
  editing: boolean;
  onArm: (jobId: string) => void;
  onDisarm: () => void;
  onToggle: (enabled: boolean) => void;
  onRun: () => void;
  onEdit: () => void;
  onDelete: () => void;
}) {
  return (
    <li className="job-row" data-enabled={job.enabled ? "true" : "false"}>
      <div className="job-head">
        <b>{job.name}</b>
        <span className="job-when">
          {/*
            Count and unit together, in the same words the job log writes. A row that said "every
            day" for a job whose column says `every 3 days` would be the panel contradicting the
            schedule it exists to show.
          */}
          {describeInterval(job.frequency, job.every)} · from {job.start_at} <i>app clock</i>
        </span>
      </div>
      <div className="job-meta">
        {/*
          `next_run_at` is the clock's own answer, computed by the backend from the stored anchor —
          never a guess made here from the frequency. A job that is switched off has no next run, and
          an enabled job with none is a start time the clock found nothing ahead of; both are said
          rather than left blank.
        */}
        <span
          className="chip"
          data-effect={job.enabled ? (job.next_run_at ? "read-only" : "unclassified") : "destructive"}
        >
          {job.enabled
            ? job.next_run_at
              ? `next ${job.next_run_at} UTC`
              : "no occurrence ahead"
            : "switched off"}
        </span>
        <span className="chip">
          {job.runs_so_far} run{job.runs_so_far === 1 ? "" : "s"} so far
        </span>
        {/*
          Which of the two prompts the next run will send, stated where the person can check it
          against what they meant. The rule is the backend's (`Job.prompt_for`) and so is the
          number it indexes with: `sent_runs`, the occurrences that reached a prompt. Counting
          `runs_so_far` here would count the skipped ones as well, and a job whose first
          occurrence hit a busy assistant would be promised its recurring prompt while the clock
          was still about to send the base one.
        */}
        <span className="chip">
          next run sends the{" "}
          {job.sent_runs === 0 || job.recurring_prompt === "" ? "base" : "recurring"} prompt
        </span>
        {editing ? <span className="chip">being edited here</span> : null}
      </div>
      <p className="job-prompt">{job.base_prompt}</p>
      {job.recurring_prompt === "" ? null : (
        <p className="job-prompt job-prompt-recurring">{job.recurring_prompt}</p>
      )}
      <div className="job-row-actions">
        <label className="job-enable">
          <Tipped
            id={tipId(`job_${job.id}_enabled`)}
            text={
              job.enabled
                ? "Takes this job off the clock without deleting it: definition, schedule and run log " +
                  "all stay, and no occurrence arrives until it is switched back. A job switched off " +
                  "is not a clock switched off — the chip at the top of the panel says which."
                : "Puts this job back on the clock. The next occurrence is computed from its own start " +
                  "time and interval, not from when it was switched back on — switching a daily job " +
                  "on at noon does not make it run at noon. Occurrences missed while it was off are " +
                  "subject to the catch-up rule above."
            }
          >
            <input
              type="checkbox"
              aria-label="enabled"
              checked={job.enabled}
              disabled={!online}
              onChange={(event) => onToggle(event.target.checked)}
            />
          </Tipped>
          <span>enabled</span>
        </label>
        <Tipped
          id={tipId(`job_${job.id}_run`)}
          text={
            "Runs this job once, now, exactly as the clock would: same prompt, same tools, same " +
            "approval rules, and a real row in the run log. It does not move the schedule or count " +
            "as an occurrence. If the job needs a permission nobody is there to grant, the run " +
            "waits for the card and then fails."
          }
        >
          <button type="button" disabled={!online || running} onClick={onRun}>
            run now
          </button>
        </Tipped>
        <Tipped
          id={tipId(`job_${job.id}_edit`)}
          text={
            "Loads this job into the form above. Nothing is changed by opening it: the row keeps " +
            "running on its current schedule until a patch is submitted, and a job that is mid-run " +
            "keeps that run on the definition it started with."
          }
        >
          <button type="button" disabled={!online} onClick={onEdit}>
            edit
          </button>
        </Tipped>
        {/*
          Two clicks, and the armed click says what it costs: the run log goes with the job, because
          the rows belong to it. The conversation the job's turns took part in is untouched either
          way — those rows are the raw record, not this panel's.
        */}
        <Tipped
          id={tipId(`job_${job.id}_delete`)}
          text={
            armed
              ? "Deletes the job and its run log with it — the count in this label is what is going. " +
                "The conversation the job's turns took part in is untouched: those are the raw " +
                "record, not this panel's. Clicking away from the button cancels instead. There is " +
                "no undo, and re-creating the job does not bring the history back."
              : "Asks first, because this one deletes: the button becomes a label naming how many " +
                "runs would go with the job, and nothing is deleted by this click. Switching the " +
                "job off instead keeps it and its history and stops it running."
          }
        >
          <button
            type="button"
            className="danger"
            data-armed={armed ? "true" : "false"}
            disabled={!online}
            onClick={() => (armed ? onDelete() : onArm(job.id))}
            onBlur={onDisarm}
          >
            {armed
              ? `delete, and its ${job.runs_so_far} run${job.runs_so_far === 1 ? "" : "s"}`
              : "delete"}
          </button>
        </Tipped>
      </div>
    </li>
  );
}

/**
 * One occurrence of one job: when it ran, what it sent, what came back, what broke.
 *
 * The stamps are the backend's own ISO text, printed unedited and labelled UTC. "Did the 09:00 run
 * happen" is precisely the question that gets answered wrongly by a panel that quietly reformats
 * them, and `scheduled_for` — the occurrence this run belongs to — is wall-clock on the app's clock,
 * the same kind of time the job's anchor is written in, so the two kinds sit side by side and both
 * say which they are.
 */
function RunRow({
  run,
  online,
  stream,
  onCancelRun,
}: {
  run: JobRun;
  online: boolean;
  /** The answer still streaming, and only on the row this process says is in flight. */
  stream: { turnId: string; text: string; truncated: boolean } | null;
  onCancelRun: (runId: string) => void;
}) {
  return (
    <li className="run-row" data-status={run.status}>
      <div className="run-head">
        <b>{run.job_name}</b>
        <span className="run-status">{run.status}</span>
      </div>
      <div className="run-meta">
        <span className="chip">
          {run.started_at} <i>UTC</i>
        </span>
        {run.finished_at ? (
          <span className="chip">
            → {run.finished_at} <i>UTC</i>
          </span>
        ) : null}
        {run.scheduled_for ? (
          <span className="chip">
            for {run.scheduled_for} <i>app clock</i>
          </span>
        ) : (
          <span className="chip">not tied to an occurrence</span>
        )}
        {run.requested_by === "user" ? <span className="chip">asked by hand</span> : null}
        {run.model ? <span className="chip">{run.model}</span> : null}
        {/* Why this run happened the way it did — the reason a `skipped` row exists at all. */}
        {run.note ? <span className="chip">{run.note}</span> : null}
      </div>
      {/* The failure, in the backend's words, on the row it belongs to. This is the half of the
          brief that asks whether anything errored, and it is never folded into the status chip. */}
      {run.error ? <p className="run-error">{run.error}</p> : null}
      {/* The prompt this run actually sent, kept per run rather than read off the job: a schedule
          that has been edited still has a history that says what used to run. */}
      {run.prompt ? <p className="run-prompt">{run.prompt}</p> : null}
      {run.output ? (
        <pre className="run-output">
          {run.output}
          {run.truncated ? "\n… the answer was cut short; the run row keeps what fit." : ""}
        </pre>
      ) : null}
      {stream ? (
        <pre className="run-stream">
          {stream.text}
          {stream.truncated ? "\n…" : ""}
        </pre>
      ) : null}
      {run.status === "running" ? (
        <div className="run-row-actions">
          <Tipped
            id={tipId(`run_${run.id}_stop`)}
            text={
              "Asks the running job to stop. The run keeps its row, recorded as stopped rather than " +
              "failed with the answer so far kept, and the schedule is unaffected — the next " +
              "occurrence still comes. A model call already in flight is paid for either way, and an " +
              "already-approved tool call has already happened."
            }
          >
            <button type="button" disabled={!online} onClick={() => onCancelRun(run.id)}>
              stop this run
            </button>
          </Tipped>
        </div>
      ) : null}
    </li>
  );
}

/**
 * The form's blank state: a job that starts on the next whole hour *on the app's clock*, once a day,
 * with no prompts yet.
 *
 * The count opens at 1 because that is the schedule the unit alone describes — "every day" — and a
 * blank box would be a form that cannot be submitted until the person notices a field they had no
 * reason to touch.
 *
 * The hour is read off the app's clock and not off `new Date()`'s local parts, because the backend
 * parses `start_at` as naive wall time against the `[clock]` rows (`jobs/recurrence.py`,
 * `store/jobs.py`): on an install that names another zone, seeding from the machine opened the form
 * on an hour the process would run an offset away — the two-implementation split ADR-136 exists for,
 * on the writing side. Exported for the test, which freezes the wall clock and checks Tokyo, the
 * backend's `UTC±HH:MM` spelling, the hour switch, and the fallback.
 */
export function emptyDraft(clock: AppClock): JobDraft {
  const next = appWallDate(Date.now(), clock);
  next.setMinutes(0, 0, 0);
  next.setHours(next.getHours() + 1);
  return {
    name: "",
    base_prompt: "",
    recurring_prompt: "",
    frequency: "day",
    start_at: localClock(next),
    every: "1",
  };
}

const HOUR = 60 * 60 * 1000;

/**
 * A `Date` whose *local* fields hold the app clock's wall time for `at` — a container for the
 * hour arithmetic above, not a moment: reading it back with `getFullYear`/`getHours` reads the wall
 * time, and `localClock` below prints it.
 *
 * The hour is moved first and the zone second, the order `formatClock` in `lib/time.ts` and the
 * backend's `AppClock.to_utc` both use — the person wrote their schedule on a clock that already
 * reads an hour ahead. `lib/time.ts` answers the same question for the transcript but only as
 * `HH:MM`, and it is not this panel to extend, so the two lines that translate the backend's
 * `UTC±HH:MM` spelling into the one ICU takes are repeated here and pointed at `icuZone` there. A
 * zone this page cannot name falls back to the machine's own wall time, exactly as `formatClock`
 * does: off by a zone and saying nothing beats a create form that will not open.
 */
function appWallDate(at: number, clock: AppClock): Date {
  const moment = new Date(clock.daylightSaving ? at + HOUR : at);
  const zone = icuZone(clock.timezone);
  try {
    const parts = new Intl.DateTimeFormat("en-GB", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
      ...(zone === null ? {} : { timeZone: zone }),
    }).formatToParts(moment);
    const part = (type: string) => Number(parts.find((p) => p.type === type)?.value);
    return new Date(part("year"), part("month") - 1, part("day"), part("hour"), part("minute"));
  } catch {
    return moment;
  }
}

/**
 * The row's spelling as `Intl` will take it, or null for "no zone, use this machine" — the two-line
 * translation from the private `icuZone` in `lib/time.ts`, repeated because that one is private and
 * the reason for it (ICU throws on the backend's canonical `UTC±HH:MM`) is measured there.
 */
function icuZone(timezone: string): string | null {
  if (timezone === "") return null;
  const offset = /^UTC([+-]\d{2}:\d{2})$/.exec(timezone);
  return offset ? offset[1] : timezone;
}

/** A `Date` as the wall-clock string the wire and the date control both use, from its local fields. */
function localClock(value: Date): string {
  const pad = (part: number) => String(part).padStart(2, "0");
  return (
    `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())}` +
    `T${pad(value.getHours())}:${pad(value.getMinutes())}`
  );
}

function draftFrom(job: JobDefinition): JobDraft {
  return {
    name: job.name,
    base_prompt: job.base_prompt,
    recurring_prompt: job.recurring_prompt,
    frequency: job.frequency,
    start_at: job.start_at,
    every: String(job.every),
  };
}

/**
 * Whether the form still holds exactly what was sent for it.
 *
 * The count is compared as a number, not as the text in the box: `015` and `15` are the same
 * schedule, and calling one an edit the backend has not answered would make the frame that answers
 * our own send look like somebody else's change and wipe the box.
 */
function sameDraft(a: JobDraft, b: JobDraft): boolean {
  return (
    a.name === b.name &&
    a.base_prompt === b.base_prompt &&
    a.recurring_prompt === b.recurring_prompt &&
    a.frequency === b.frequency &&
    a.start_at === b.start_at &&
    parseEvery(a.every) === parseEvery(b.every)
  );
}
