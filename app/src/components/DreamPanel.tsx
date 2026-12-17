import { useEffect } from "react";
import type { DreamProposal, SettingDescription } from "../lib/protocol";
import type { DreamView } from "../state/reducer";
import { DreamSchedule } from "./DreamSchedule";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  /**
   * Null when this build has no consolidation pass at all. That is a different sentence from
   * `state: "off"`, which means the pass exists and the user switched it off, and a different
   * sentence again from an armed journal with nothing in it.
   */
  dream: DreamView | null;
  online: boolean;
  onRun: (dryRun: boolean) => void;
  onCancel: (jobId: string) => void;
  onDecide: (proposalId: string, decision: "accept" | "reject") => void;
  onRefresh: () => void;
  /** The schedule and catch-up controls send a settings patch, like the settings panel does. */
  onPatch: (patch: Record<string, unknown>) => void;
  /**
   * The `dream.auto_commit` row as the settings layer reports it, or null before the first
   * `session.hello`. The journal's own frame says what this process commits without asking; this
   * row is the only thing that says whether a change to that is *waiting* for the next launch, and
   * only the settings layer holds a staged value.
   */
  autoCommitRow: SettingDescription | null;
  /** A `settings.restarting` frame has arrived, so the restart this panel offered is spent. */
  restarting: boolean;
  /** Ask for the restart that adopts what is staged (ADR-051). The panel never restarts by itself. */
  onRestart: () => void;
  onClose: () => void;
}

/** What became of a proposal, in words that say who did it. */
const STATUS_LABEL: Record<string, string> = {
  accepted: "you accepted",
  rejected: "you refused",
  duplicate: "it already holds this",
  conflict: "it contradicts something you said",
};

/**
 * The overnight consolidation pass: what it ran, what it would like to remember, and the only
 * place a proposal can be accepted.
 *
 * Four rules this panel is built to keep:
 *
 * * Nothing is applied locally. Accepting sends `dream.decide` and waits for the
 *   `dream.state` frame that answers it, so a row never shows a decision the backend has not
 *   made — and a decision taken in another window lands here by itself.
 * * A proposal is not a memory. Every row says it is a proposal, carries the pipeline's own
 *   rationale, and shows the transcript rows it cites. The distinction is the feature.
 * * The rules travel with the journal. "Off", "armed for 03:30", "idle-only" and "dry run" are
 *   the backend's values, painted from the frame, never inferred from the list being empty.
 * * A dry run's candidates exist only in its report. They are drawn there without buttons,
 *   because there is no journal row for a decision to attach to.
 * * A parked row is a notice, not a queue. It carries one control — *keep what I have*, which
 *   records a refusal and writes nothing — and no accept, because a candidate the pipeline set
 *   aside for contradicting something the person said would be retired by the memory store the
 *   moment it was written. The panel says what to do instead, in the button's own bubble.
 * * When it runs is set here and nowhere locally. The time and the catch-up box send a settings
 *   patch and wait for the `dream.state` frame that answers it — the same frame that carries a
 *   change made from the memory explorer, so the two entrances cannot end up showing clocks that
 *   disagree about when the model gets called unattended.
 * * Auto-approval is asked for here and granted by the next launch. The button patches
 *   `[dream].auto_commit`; the backend *stages* that field (ADR-051) because whether a memory may
 *   enter the store unreviewed is settled before a job runs, and the panel shows the running value
 *   and the staged one side by side instead of painting the new value as though it were in force.
 */
export function DreamPanel({
  dream,
  online,
  onRun,
  onCancel,
  onDecide,
  onRefresh,
  onPatch,
  autoCommitRow,
  restarting,
  onRestart,
  onClose,
}: Props) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  if (dream === null) {
    return (
      <aside className="dream" role="dialog" aria-label="Dream journal">
        <header>
          <h2>Dream journal</h2>
          <Tipped
            id={tipId("dream_close")}
            place="below-left"
            text={
              "Closes this journal; closing changes nothing: a run that is going keeps going, " +
              "waiting proposals stay waiting, and a set schedule stays set. Escape does the same " +
              "from anywhere in the window."
            }
          >
            <button type="button" onClick={onClose}>
              close
            </button>
          </Tipped>
        </header>
        <p className="dream-note">
          This build has no consolidation pass. Nothing reads your conversations overnight, and
          nothing writes into your memory while you are asleep.
        </p>
      </aside>
    );
  }

  const running = dream.state === "running";
  const pending = dream.proposals.filter((row) => row.status === "pending");
  // The journal sends the rows a person can still act on *and* the ones the pipeline set aside
  // without asking. A decided row is not in this frame at all — its total is in the counts — so
  // this section is "the pipeline set this down, and here is what it collided with", not history.
  const parked = dream.proposals.filter((row) => row.status !== "pending");
  const report = dream.report;

  return (
    <aside className="dream" role="dialog" aria-label="Dream journal">
      <header>
        <h2>Dream journal</h2>
        <Tipped
          id={tipId("dream_close")}
          place="below-left"
          text={
            "Closes this journal; closing changes nothing: a run that is going keeps going, " +
            "waiting proposals stay waiting, and a set schedule stays set. Escape does the same " +
            "from anywhere in the window."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      <p className="dream-state" data-state={dream.state}>
        {dream.state === "running"
          ? `a job is running${
              dream.stage
                ? // The count is the latest progress frame's, which belongs to *this stage* — the
                  // reducer keeps it beside the stage name for exactly that reason. "so far" read
                  // as a running total, and a sweep's 40 followed by an extract's 3 made the
                  // number go down mid-run, which reads as memories being lost.
                  ` — ${dream.stage}${
                    dream.stageItems > 0 ? `, ${dream.stageItems} item(s) in this stage` : ""
                  }`
                : ", no stage reported to this window yet"
            }`
          : dream.state === "off"
            ? "dream mode is off"
            : dream.schedule
              ? `armed for ${dream.schedule}`
              : "no schedule — runs only when you ask"}
      </p>

      {/*
        The rules as the backend reported them. `auto_commit` is the one that decides whether a
        memory can be written without anyone reading it first, so it is drawn even when it is
        false: an absent chip would read as "not applicable" rather than "off, on purpose".
      */}
      <div className="dream-rules">
        <Tipped
          id={tipId("dream_rule_idle")}
          text={
            "Whether the pass waits for the machine to be idle — what keeps an unattended model " +
            "call out of a conversation you are having, and why a scheduled run can start late: " +
            "the hour says when it may begin, the gate when it actually can. A run the gate held " +
            "off is recorded as skipped, not failed."
          }
        >
          <span className="chip" data-effect={dream.idleOnly ? "read-only" : "unclassified"}>
            {dream.idleOnly ? "only when idle" : "may run while busy"}
          </span>
        </Tipped>
        <Tipped
          id={tipId("dream_rule_commit")}
          text={
            "Whether a clean candidate can become a memory with nobody reading it first — the " +
            "rule that decides whether this journal is a gate or a record. It is stated even when " +
            "off, because an absent chip would read as “not applicable” rather than “off, on " +
            "purpose”. Whatever it says, a candidate that repeats or contradicts something already " +
            "held is still set aside for you."
          }
        >
          <span className="chip" data-effect={dream.autoCommit ? "unclassified" : "read-only"}>
            {dream.autoCommit ? "commits without asking" : "proposals only"}
          </span>
        </Tipped>
        <Tipped
          id={tipId("dream_rule_dry")}
          text={
            "What a scheduled run is allowed to leave behind. “Change nothing” means the clock " +
            "still calls the model and still writes a report, and its candidates exist only " +
            "inside that report — nothing staged, nothing committed."
          }
        >
          <span className="chip">
            {dream.dryRun ? "scheduled runs change nothing" : "scheduled runs stage proposals"}
          </span>
        </Tipped>
        {/*
          No "next: …" chip here any more. The schedule control under it states the next run in
          the same breath as the time it was computed from, and two places asserting the next
          run is two places that can disagree.
        */}
      </div>

      <AutoCommitSwitch
        dream={dream}
        row={autoCommitRow}
        online={online}
        restarting={restarting}
        onPatch={onPatch}
        onRestart={onRestart}
      />

      <DreamSchedule dream={dream} online={online} onPatch={onPatch} />

      {/*
        Drawn below the controls rather than above them: a patch the backend refused — a time it
        would not accept, a field it will not change without a restart — is most useful next to
        the thing that asked for it.
      */}
      {dream.problem ? <p className="dream-problem">{dream.problem}</p> : null}

      <div className="dream-actions">
        <Tipped
          id={tipId("dream_run_dry")}
          text={
            "Runs the whole pass over every conversation no run has read yet, and writes nothing. " +
            "The report and candidate list show what a run would have made of your conversations " +
            "without any of it reaching memory. It costs the same model calls as a real run."
          }
        >
          <button type="button" disabled={!online || running} onClick={() => onRun(true)}>
            run now, change nothing
          </button>
        </Tipped>
        <Tipped
          id={tipId("dream_run_real")}
          text={
            "Runs the pass for real. What it finds is staged in this journal as a proposal for you " +
            "to remember or refuse — unless auto-commit is on above, when a clean candidate becomes " +
            "a memory the night it is found. It is not undoable from this panel: the memory it " +
            "wrote is forgotten from the memory panel."
          }
        >
          <button type="button" disabled={!online || running} onClick={() => onRun(false)}>
            run now, stage proposals
          </button>
        </Tipped>
        {running && dream.runningJobId ? (
          <Tipped
            id={tipId("dream_stop")}
            place="below-left"
            text={
              "Asks the running pass to stop at the next safe point — between conversations, not " +
              "in the middle of one. What it had already staged stays staged, and the run is " +
              "recorded as stopped, not failed. A model call already in flight is paid for either " +
              "way."
            }
          >
            <button
              type="button"
              disabled={!online}
              onClick={() => onCancel(dream.runningJobId as string)}
            >
              stop
            </button>
          </Tipped>
        ) : null}
        <Tipped
          id={tipId("dream_refresh")}
          place="below-left"
          text={
            "Asks the process for the journal again and repaints from the answer. The panel " +
            "already redraws itself whenever the process has something to say; this is for when " +
            "you want to be sure."
          }
        >
          <button type="button" disabled={!online} onClick={onRefresh}>
            refresh
          </button>
        </Tipped>
      </div>

      {/*
        Every number here is the backend's own, from its `counts` map — not a count of the rows
        below. That difference is the point of `truncated`: a journal showing 3 of 40 open
        proposals and saying "3 waiting" from its own list would be wrong twice over.
      */}
      <p className="dream-note">
        {dream.pending > 0
          ? `${dream.pending} ${dream.pending === 1 ? "memory is" : "memories are"} waiting for you.`
          : "nothing is waiting for a decision."}
        {dream.unconsolidated > 0
          ? ` ${dream.unconsolidated} conversation${dream.unconsolidated === 1 ? "" : "s"} not read yet.`
          : ""}
        {dream.conflicts > 0
          ? ` ${dream.conflicts} parked as a conflict with something you said.`
          : ""}
        {dream.duplicates > 0 ? ` ${dream.duplicates} dropped as already held.` : ""}
        {dream.truncated ? " The list below is the most recent rows, not all of them." : ""}
      </p>

      {pending.length > 0 ? (
        <section className="dream-section">
          <h3>Waiting for you</h3>
          <ul className="dream-proposals">
            {pending.map((row) => (
              <ProposalRow
                key={row.id}
                row={row}
                actions={online ? ["accept", "reject"] : []}
                onDecide={onDecide}
              />
            ))}
          </ul>
        </section>
      ) : null}

      {parked.length > 0 ? (
        <section className="dream-section">
          <h3>Set aside by the pipeline</h3>
          {/*
            One button on these, and it is not an accept. The pipeline parked the row against
            something already held, and the store's contradiction rule settles a
            stated-memory-versus-inference pair in favour of the memory the person stated — so an
            accept written here would land, be marked superseded on the way in, and leave the
            journal claiming a decision about a memory that is not active. What the person can do
            from this row is close the notice; what they can do about the collision is say the
            sentence themselves or correct the memory it names, both of which the sentence below
            points at. The store used to refuse a decision about a parked row outright, which left
            the row counting as open forever with nothing to press; that half is fixed, and this
            paragraph is the part that was wrong before it was.
          */}
          <p className="dream-note">
            The pass wrote none of these. Each one says what it collided with, and
            <em> keep what I have</em> closes the notice without storing anything. There is no
            <em> remember this</em> here on purpose: a candidate set aside for contradicting a
            memory you stated outright loses to that memory in the store, so the way to make this
            one the truth is to say it yourself, or to correct the memory it names in the memory
            explorer.
          </p>
          {/* (F3, 2026-11-12 audit) The same `online` gate the pending rows above wear: the
              dismiss press sends a decision over the socket, so offline it is a button that
              cannot do the thing it says. The notice and its sentence stay; the control goes. */}
          <ul className="dream-proposals">
            {parked.map((row) => (
              <ProposalRow
                key={row.id}
                row={row}
                actions={online ? ["dismiss"] : []}
                onDecide={onDecide}
              />
            ))}
          </ul>
        </section>
      ) : null}

      {report ? (
        <section className="dream-section">
          <h3>
            Last run{report.dry_run ? " — dry run, nothing was stored" : ""}
            {report.stopped ? ` · stopped: ${report.stopped}` : ""}
          </h3>
          {report.briefing ? <p className="dream-briefing">{report.briefing}</p> : null}
          {/* A stage that could not parse its answer says which one, in the pipeline's words. */}
          {report.problem ? <p className="dream-problem">{report.problem}</p> : null}
          <table className="dream-stages">
            <thead>
              <tr>
                <th>stage</th>
                <th>status</th>
                <th>items</th>
                <th>ms</th>
              </tr>
            </thead>
            <tbody>
              {report.stages.map((entry) => (
                <tr key={entry.stage} data-status={entry.status}>
                  <td>{entry.stage}</td>
                  <td>{entry.status}</td>
                  <td>{entry.items}</td>
                  <td>{entry.ms}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="dream-note">
            {report.calls_used} model call{report.calls_used === 1 ? "" : "s"},{" "}
            {report.tokens_used} tokens, {report.episodes} conversation
            {report.episodes === 1 ? "" : "s"} read: {report.candidates} candidate
            {report.candidates === 1 ? "" : "s"}, {report.duplicates} duplicate
            {report.duplicates === 1 ? "" : "s"}, {report.contradictions} contradiction
            {report.contradictions === 1 ? "" : "s"}, {report.committed} committed.
            {
              /*
                A restatement is dropped rather than parked, so it has no row anywhere: this count
                is the only trace of it, and the sentence says why the list is shorter than the
                model's answer was (ADR-128). It is worded without an apostrophe because the panel's
                own test renders to a string, where an apostrophe arrives escaped.
              */
            }
            {report.restatements
              ? ` ${report.restatements} dropped for restating what this run already proposed.`
              : ""}
          </p>

          {/*
            A dry run stages nothing, so this list is the only place its candidates exist — and
            it has no buttons, because there is no journal row for a decision to attach to.
            Running for real is what makes them decidable.
          */}
          {report.dry_run && report.proposals.length > 0 ? (
            <ul className="dream-proposals">
              {report.proposals.map((row) => (
                <ProposalRow key={row.id} row={row} actions={[]} onDecide={onDecide} />
              ))}
            </ul>
          ) : null}

          {report.open_questions.length > 0 ? (
            <div className="dream-questions">
              <h3>Questions it left</h3>
              <ul>
                {report.open_questions.map((question) => (
                  <li key={question}>{question}</li>
                ))}
              </ul>
            </div>
          ) : null}
        </section>
      ) : null}

      {dream.jobs.length > 0 ? (
        <section className="dream-section">
          <h3>Runs</h3>
          <ul className="dream-jobs">
            {dream.jobs.map((job) => (
              <JobRow key={job.id} job={job} />
            ))}
          </ul>
        </section>
      ) : (
        <p className="dream-note">no run has happened on this machine yet.</p>
      )}
    </aside>
  );
}

/**
 * Whether the overnight pass may write a memory without anyone reading it first.
 *
 * The chip above it already states the running value; this is the control that changes it, and the
 * sentence that says what changing it means. Three things the panel is not allowed to fudge:
 *
 * * The patch goes out and the answer comes back. `dream.state` repaints the running value, and the
 *   settings row says whether the value is *staged* — `[dream].auto_commit` is a restart field
 *   (ADR-051), because "may a memory enter the store unreviewed" is a question the pipeline answers
 *   before a job starts (`dream/pipeline.py::_commit` reads it once per run), so a settings patch
 *   cannot move it under a job that is already running.
 * * While something is staged, the button's job is the undo. Patching back the value this process is
 *   running with is what clears the stage; a second click that asked for the staged value again would
 *   leave the person with a change they cannot take back from here.
 * * What auto-commit does *not* do is stated every time it is on. A candidate that repeats or
 *   contradicts something the store already holds is parked by `dedupe` and re-checked by
 *   `MemoryStore.remember` on the way in, and a dry run commits nothing whatever this says.
 */
function AutoCommitSwitch({
  dream,
  row,
  online,
  restarting,
  onPatch,
  onRestart,
}: {
  dream: DreamView;
  row: SettingDescription | null;
  online: boolean;
  restarting: boolean;
  onPatch: (patch: Record<string, unknown>) => void;
  onRestart: () => void;
}) {
  const running = dream.autoCommit;
  const staged = row?.has_pending === true && row.pending === true;
  const waiting = row?.has_pending === true;
  // A refused row is not a control. `patchable` is the backend's word for it; a missing row means
  // the settings frame has not arrived yet, which on this panel means there is no connection to
  // patch over either, so `online` already disables the button.
  const patchable = row === null || row.patchable !== false;
  const target = waiting ? running : !running;

  if (!patchable) {
    // A refused path is not a control. The value is still painted — the chip above says what this
    // process does — and the row's own reason says where it is set instead.
    return (
      <div className="dream-autocommit" data-on={running} data-pending={false}>
        <p className="dream-note">
          {row?.restart_reason ?? "this is set in config.toml, not here"} — the settings panel has no
          control for it either.
        </p>
      </div>
    );
  }

  return (
    <div className="dream-autocommit" data-on={running} data-pending={waiting}>
      <div className="dream-autocommit-row">
        <Tipped
          id={tipId("dream_autocommit")}
          text={
            waiting
              ? "Clears the change that is saved but not yet in force, putting the value back to " +
                "the one this process is running with. The setting is read once per run, so a " +
                "patch cannot move it under a pass that has already started; without this button " +
                "a saved change could only be undone by editing a file."
              : running
                ? "Takes the overnight pass's power to write into your memory by itself. From the " +
                  "next run, every candidate waits in this journal until you press remember this. " +
                  "The value is saved for the next launch and read once per run, so a pass already " +
                  "going keeps the rule it started with."
                : "Gives the overnight pass permission to write clean candidates straight into " +
                  "your memory, recorded as decided by the system rather than by you. It is saved " +
                  "for the next launch and read once per run, so a pass already going is " +
                  "unaffected. Whatever it says, a candidate that repeats or contradicts " +
                  "something already held is still set aside, and a dry run stores nothing."
          }
        >
          <button
            type="button"
            disabled={!online}
            onClick={() => onPatch({ dream: { auto_commit: target } })}
          >
            {waiting
              ? "put it back the way it is running"
              : running
                ? "stop it remembering things without asking"
                : "let it remember without asking"}
          </button>
        </Tipped>
        {waiting ? (
          <Tipped
            id={tipId("dream_autocommit_restart")}
            place="below-left"
            text={
              "Restarts the assistant process so the saved value takes effect now instead of at " +
              "your next launch. It is offered only while something is staged — the only case " +
              "where the running and saved values disagree. A restart drops this window's " +
              "conversation back to what is stored, stops any run in progress, and takes a few " +
              "seconds; nothing is deleted by it."
            }
          >
            <button
              type="button"
              className="dream-autocommit-restart"
              disabled={!online || restarting}
              onClick={onRestart}
            >
              {restarting ? "restarting…" : "restart now"}
            </button>
          </Tipped>
        ) : null}
      </div>

      {row?.warning ? <p className="dream-problem">{row.warning}</p> : null}

      <p className="dream-note">
        {waiting
          ? `Saved, and the next launch will ${staged ? "write clean candidates into your memory on its own" : "wait for you here"}. This process still ${running ? "writes them without asking" : "waits for a decision in this journal"}. `
          : running
            ? "Clean candidates become memories the night they are found, recorded as decided by the system. "
            : "Nothing enters your memory on its own: every candidate waits here until you press remember this. "}
        {running || waiting
          ? "A candidate that repeats or contradicts something it already holds is set aside for you whatever this says, and a dry run stores nothing."
          : ""}
      </p>
    </div>
  );
}

/**
 * What this row offers, spelled out rather than derived from a flag: a pending journal row offers
 * the two decisions, a parked row offers one, and a dry run's candidate offers none. A boolean
 * could not say *which* control a row is missing, which is the difference between "the pipeline
 * set this aside" and "this panel has no idea what to do with it".
 */
type ProposalAction = "accept" | "reject" | "dismiss";

function ProposalRow({
  row,
  actions,
  onDecide,
}: {
  row: DreamProposal;
  /**
   * The controls this row draws, and so the decisions this window is offering to send. A pending
   * journal row with an open link gets both; a row the pipeline parked gets `dismiss`; a dry run's
   * candidate gets neither, and is drawn without buttons rather than with greyed-out ones — a
   * button that cannot do the thing it says is a claim the panel is not making.
   */
  actions: ProposalAction[];
  onDecide: (proposalId: string, decision: "accept" | "reject") => void;
}) {
  const pending = row.status === "pending";
  return (
    <li className="dream-row" data-status={row.status}>
      <p className="dream-value">{row.value}</p>
      <p className="dream-why">{row.rationale || "the pipeline gave no reason"}</p>
      <div className="dream-meta">
        <span className="chip">{row.kind}</span>
        {/*
          The citation, shown even when it is empty. A `summarise` row is allowed to cite nothing
          because it restates memories the store already holds; anything else that cites nothing is
          a claim with no record behind it, and hiding that would be the UI covering for the
          pipeline. Which stage wrote the row comes from the frame — not from the `kind` label the
          model put on its own answer, which is the defect ADR-126 exists for.
        */}
        <Tipped
          id={tipId(`dream_${row.id}_evidence`)}
          text={
            row.evidence.length > 0
              ? "Which messages this was read out of — the numbers are the store's own, so the " +
                "sentence can be checked against what was actually said. A citation is the " +
                "difference between an inference with a record behind it and a guess, which is " +
                "why it is shown even when it is empty."
              : row.stage === "summarise"
                ? "This row restates memories you already hold, so it has no one message to point " +
                  "at: the pass writes a line across your held notes. That is the only case where " +
                  "citing nothing is legitimate, and the row carries which stage wrote it instead " +
                  "of the label the model chose."
                : "This candidate cites nothing and did not come from the summary stage, so there " +
                  "is no sentence here to check it against. The pass normally drops a candidate " +
                  "like this rather than asking you about it, so it is one to be careful about."
          }
        >
          <span className="chip" data-effect={row.evidence.length > 0 ? "read-only" : "unclassified"}>
            {row.evidence.length > 0 ? `from messages ${row.evidence.join(", ")}` : "no citation"}
          </span>
        </Tipped>
        {row.note ? <span className="chip">{row.note}</span> : null}
        {!pending ? <span className="chip">{STATUS_LABEL[row.status] ?? row.status}</span> : null}
      </div>
      {actions.length > 0 ? (
        <div className="dream-row-actions">
          {actions.includes("accept") ? (
            <Tipped
              id={tipId(`dream_${row.id}_accept`)}
              text={
                "Writes this into your memory as something the overnight pass inferred, with this " +
                "proposal as its record. It is checked on the way in: a note repeating one already " +
                "held is merged rather than duplicated, and one contradicting a thing you said " +
                "outright loses. The decision is recorded as yours, which is what makes it " +
                "revocable from the memory panel and not from here."
              }
            >
              <button type="button" onClick={() => onDecide(row.id, "accept")}>
                remember this
              </button>
            </Tipped>
          ) : null}
          {actions.includes("reject") ? (
            <Tipped
              id={tipId(`dream_${row.id}_reject`)}
              text={
                "Refuses this candidate. It stays in the journal as a refused row, so the record " +
                "shows what the pass proposed and what you decided, and the same candidate next " +
                "night reads as a repeat. Nothing is written to memory, and refusing one does not " +
                "make the pass stop looking for the others."
              }
            >
              <button type="button" onClick={() => onDecide(row.id, "reject")}>
                refuse
              </button>
            </Tipped>
          ) : null}
          {actions.includes("dismiss") ? (
            <Tipped
              id={tipId(`dream_${row.id}_dismiss`)}
              text={
                row.status === "conflict"
                  ? "Closes this notice and writes nothing. The pass refused to store this sentence " +
                    "because it contradicts a memory you stated outright, and no journal button " +
                    "switches that rule off: an inference that arrives after your own words loses, " +
                    "on purpose. If this is the sentence that is right, say it yourself in the chat, " +
                    "or correct the memory it names in the memory explorer — the trail records " +
                    "that you changed your mind, not that the model overwrote you. The pass will " +
                    "not offer this sentence again: the journal already holds a row for it."
                  : "Closes this notice and writes nothing. The pass set this aside because you " +
                    "already hold it, or because you refused it in an earlier journal — there is " +
                    "nothing left to store, and pressing this is the answer rather than a refusal."
              }
            >
              <button type="button" onClick={() => onDecide(row.id, "reject")}>
                keep what I have
              </button>
            </Tipped>
          ) : null}
        </div>
      ) : null}
    </li>
  );
}

/**
 * One run, as the journal recorded it.
 *
 * The two stamps are the backend's own ISO text and are printed unedited on purpose: the store
 * writes them in UTC, and "when did it run overnight" is precisely the question that gets
 * answered wrongly by a panel that quietly reformats them into a local timezone.
 */
function JobRow({ job }: { job: DreamView["jobs"][number] }) {
  /*
   * Read out of that run's own report, so the list answers "what did that night do?" without
   * opening it. Absent when the run read nothing — which for a job that failed before the sweep
   * is the honest absence of a report, not a claim that the machine had nothing to say.
   */
  const outcome =
    job.episodes > 0
      ? `${job.episodes} conversation${job.episodes === 1 ? "" : "s"} read · ${job.candidates} candidate${
          job.candidates === 1 ? "" : "s"
        } · ${job.committed} committed`
      : null;

  return (
    <li className="dream-job" data-status={job.status}>
      <span className="chip">{job.started_at}</span>
      {job.finished_at ? <span className="chip">→ {job.finished_at}</span> : null}
      <span className="chip">{job.status}</span>
      {job.dry_run ? <span className="chip">dry run</span> : null}
      {job.stage ? <span className="chip">reached {job.stage}</span> : null}
      {/*
        `requested_by` says who asked, and a catch-up run *was* asked for by the clock — the
        column stays honest, and the note carries the half a person actually wants: that this
        entry is the scheduled hour, made up at the launch after the machine slept through it.
      */}
      {job.requested_by === "user" ? <span className="chip">you asked</span> : null}
      {job.note ? <span className="chip">{job.note}</span> : null}
      {outcome ? <span className="chip">{outcome}</span> : null}
      <span className="chip">
        {job.calls_used} call{job.calls_used === 1 ? "" : "s"}, {job.tokens_used} tokens
      </span>
      {/* A run that stopped early says why, in the pipeline's words, next to its own row. */}
      {job.cancel_reason ? <span className="chip">{job.cancel_reason}</span> : null}
      {job.error ? (
        <span className="chip" data-effect="destructive">
          {job.error}
        </span>
      ) : null}
    </li>
  );
}
