import { useEffect, useRef, useState } from "react";
import type { QueueRow } from "../lib/protocol";
import type { QueueView } from "../state/reducer";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  /**
   * Null only when this build has no queue layer at all — and then the chip never opened this
   * panel anyway, which is why the null branch is a sentence and not a control (the JobsPanel
   * posture, kept for the day a frame says what the hello did not).
   */
  queue: QueueView | null;
  online: boolean;
  onCancel: (queueId: string) => void;
  onRemove: (queueId: string) => void;
  onRefresh: () => void;
  /** The same `history.load` press the History panel offers — one path, never a second. */
  onLoad: (conversationId: string) => void;
  /** The worker ceiling is a live setting, so it goes the settings way, like the idle gate. */
  onPatch: (patch: Record<string, unknown>) => void;
  onClose: () => void;
}

/**
 * The seat ceiling's bounds, mirrored for a hint and a refused commit — not as a second authority.
 * `JobsConfig.queue_workers` (`ge=1, le=8`) still refuses what this lets through; this only says
 * so before the round trip, the way `NAME_LIMIT` does in `JobsPanel`. The upper bound is not
 * generosity: every worker holds a conversation and a tool runner, and they all answer through
 * the provider's one inference slot (ADR-011) — past a handful the seats are a waiting room.
 */
const WORKERS_MIN = 1;
const WORKERS_MAX = 8;

/**
 * The ceiling as the wire wants it, or null when the box does not hold one.
 *
 * Same round-trip rule as `parseEvery` beside it in `JobsPanel`: the number has to come back
 * equal to what was typed, digits only, no sign, no space.
 */
export function parseWorkers(text: string): number | null {
  const typed = text.trim();
  const parsed = Number.parseInt(typed, 10);
  if (!Number.isInteger(parsed) || parsed < WORKERS_MIN || parsed > WORKERS_MAX) return null;
  return String(parsed) === typed ? parsed : null;
}

/** The three endings a row can have taken, and the two ways it is still in play. */
const OPEN_STATUSES: QueueRow["status"][] = ["queued", "running", "paused"];
const CLOSED_STATUSES: QueueRow["status"][] = ["done", "failed", "cancelled"];

/**
 * The jobs queue: what the person pressed "Send to jobs queue" with, and what became of it
 * (ADR-202).
 *
 * Four rules this panel is built to keep:
 *
 * * **Nothing is applied locally.** Every press sends a command and waits for the `queue.state`
 *   frame that answers it, so a row never shows a status the engine did not write. A row moves
 *   status by itself — `queued → paused` when the seats are full, `paused → running` when one
 *   opens — and that is the engine's sentence, painted from its frame, never guessed here.
 * * **The number in the box is the engine's, not the page's.** The ceiling arrives on every
 *   surface, so what the box holds is what THIS engine is applying now — after ADR-200's law —
 *   and a patch lands on the engine's next decision, not on a restart. The typed value survives
 *   until it is committed or contradicted: an input that rewrote what you were typing would be
 *   an input you cannot clear.
 * * **A row outlives its turn, and the conversation outlives the row.** The load press is the
 *   ordinary `history.load` — the worker's exchange lives in its own conversation, and this
 *   panel is the pointer, not the archive. When that conversation is deleted from History, the
 *   row stays with its sentence and no load button: the v17 `SET NULL` law, painted.
 * * **Removal is two clicks, and says what it takes with it.** Removing a row deletes the
 *   worker's conversation first — §6's way — and a running row refuses removal until it is
 *   cancelled; the buttons are drawn so that ordering is the only one available, and the
 *   backend's refusal stands behind them as the backstop.
 */
export function JobsQueuePanel({
  queue,
  online,
  onCancel,
  onRemove,
  onRefresh,
  onLoad,
  onPatch,
  onClose,
}: Props) {
  const [armed, setArmed] = useState<string | null>(null);

  // The ceiling box: the text as typed, and the last value this window asked for. The frame that
  // answers our own patch must not look like somebody else's change and wipe the edit — the
  // `sent`-ref discipline of `JobsPanel` and `DreamSchedule`, in a one-box form.
  const [workers, setWorkers] = useState(() => String(queue?.maxWorkers ?? 1));
  const sentWorkers = useRef<number | null>(null);
  useEffect(() => {
    if (queue === null) return;
    if (sentWorkers.current !== null && queue.maxWorkers !== sentWorkers.current) return;
    // The engine's ceiling moved (our patch landed, or another window patched it) and the box is
    // not holding an uncommitted edit — repaint it from the surface.
    setWorkers((current) =>
      parseWorkers(current) === queue.maxWorkers ? current : String(queue.maxWorkers),
    );
  }, [queue?.maxWorkers]);

  function commitWorkers() {
    const parsed = parseWorkers(workers);
    if (queue === null || parsed === null || parsed === queue.maxWorkers) {
      // Nothing to say, or the box does not hold a number the wire would take: the box keeps
      // what was typed and no command goes — the same shape `JobsPanel` refuses in.
      setWorkers(queue === null ? workers : String(queue.maxWorkers));
      return;
    }
    sentWorkers.current = parsed;
    onPatch({ jobs: { queue_workers: parsed } });
  }

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // Escape inside the ceiling box belongs to the box (the same guard `JobsPanel` writes after
      // its F4 scar: a drawer-wide Escape over a field the browser is still working in closes
      // the drawer and discards an edit nobody confirmed).
      const target = event.target;
      const inField =
        target instanceof HTMLElement &&
        target.closest(".queue-seats input") !== null;
      if (event.key === "Escape" && !inField) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  if (queue === null) {
    return (
      <aside className="jobs-queue" role="dialog" aria-label="Jobs queue">
        <header>
          <h2>Jobs queue</h2>
          <Tipped
            id={tipId("jobsqueue_close")}
            place="below-left"
            text={
              "Closes this panel. Nothing is changed or cancelled: a queued job keeps its place, " +
              "a running worker keeps running, and neither lives in this window anyway."
            }
          >
            <button type="button" onClick={onClose}>
              close
            </button>
          </Tipped>
        </header>
        <p className="queue-note">
          This build has no conversation queue. Nothing runs a task in the background while you
          keep talking here.
        </p>
      </aside>
    );
  }

  return (
    <aside className="jobs-queue" role="dialog" aria-label="Jobs queue">
      <header>
        <h2>Jobs queue</h2>
        <Tipped
          id={tipId("jobsqueue_close")}
          place="below-left"
          text={
            "Closes this panel. Nothing is changed or cancelled: a queued job keeps its place, a " +
            "running worker keeps running, and neither lives in this window anyway — the popup " +
            "announces even while this panel is shut."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      {/*
        The ceiling, at the top — the ask's own words: an input box where the maximum number of
        jobs working in parallel is set. It is a live settings row like the idle gate beside it in
        the schedule panel, so the number lands on the engine's next decision and not on a
        restart, and every frame repaints the box from the engine's current rule rather than from
        what this window last typed (ADR-200's posture, in a second seat).
      */}
      <div className="queue-seats">
        <label className="queue-seats-label" htmlFor="queue-workers">
          workers
        </label>
        {/*
          The bubble sits on the box the person actually uses, not on the word beside it — the
          audit law (`untippedControls` counts the input as a control), and the `JobsPanel`
          interval box's posture: the sentence must be found where the cursor is.
        */}
        <Tipped
          id={tipId("jobsqueue_workers")}
          text={
            "How many jobs may work at the same time. A job sent when every seat is taken is " +
            "paused, and the engine starts it on its own as soon as a seat opens — pausing is the " +
            "queue working, not a fault. The number is a live setting: it lands on the engine's " +
            "next decision, and every worker shares the model's one answer slot, so more seats " +
            "overlap the waiting, not the answering. " +
            `${queue.running} of ${queue.maxWorkers} seats taken` +
            (queue.waiting > 0 ? `; ${queue.waiting} waiting` : "") +
            "."
          }
        >
          <input
            id="queue-workers"
            type="text"
            inputMode="numeric"
            value={workers}
            size={2}
            disabled={!online}
            onChange={(event) => setWorkers(event.target.value)}
            onBlur={commitWorkers}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                commitWorkers();
              }
            }}
          />
        </Tipped>
        <span className="queue-seats-line">
          {queue.running}/{queue.maxWorkers} working
          {queue.waiting > 0 ? ` · ${queue.waiting} waiting for a seat` : ""}
        </span>
        <Tipped
          id={tipId("jobsqueue_refresh")}
          text={
            "Asks the backend for the queue again. The panel already repaints from every frame " +
            "the engine sends; this is for the case where you want to be sure, and it is the same " +
            "ask the panel makes when the chip opens it."
          }
        >
          <button type="button" className="queue-refresh" onClick={onRefresh} disabled={!online}>
            re-read
          </button>
        </Tipped>
      </div>

      {queue.problem ? <p className="queue-problem">{queue.problem}</p> : null}
      {queue.truncated ? (
        <p className="queue-note">
          This list shows the {queue.rows.length} most recent rows; the counts above are the whole
          queue, and older rows stay in the store — this panel is a window, not the archive.
        </p>
      ) : null}

      {queue.rows.length === 0 ? (
        <p className="queue-empty">
          Nothing in the queue. The “Send to jobs queue” button under the transcript puts the
          words you are typing in front of a background worker — it carries this build's
          permissions and its enabled skills, and it answers in its own conversation, never here.
        </p>
      ) : (
        <ul className="queue-rows" aria-label="Queued jobs">
          {queue.rows.map((row, index) => (
            <QueueJobRow
              key={row.id}
              row={row}
              index={index}
              online={online}
              armed={armed === row.id}
              onArm={(id) => setArmed(armed === id ? null : id)}
              onDisarm={() => setArmed(null)}
              onCancel={onCancel}
              onRemove={onRemove}
              onLoad={onLoad}
            />
          ))}
        </ul>
      )}
    </aside>
  );
}

/**
 * One row: the words that were pressed, the ending it has taken so far, and the buttons the
 * backend can honour for that ending.
 *
 * The buttons are drawn per status because the ordering the backend guards is the ordering this
 * panel should make the only one available: a running row can be cancelled but not removed, and
 * removing a closed row deletes its conversation — which is why removal is the armed two-click
 * control and cancel is not: cancel stops work, removal forgets it happened, with the files.
 */
function QueueJobRow({
  row,
  index,
  online,
  armed,
  onArm,
  onDisarm,
  onCancel,
  onRemove,
  onLoad,
}: {
  row: QueueRow;
  index: number;
  online: boolean;
  armed: boolean;
  onArm: (id: string) => void;
  onDisarm: () => void;
  onCancel: (id: string) => void;
  onRemove: (id: string) => void;
  onLoad: (id: string) => void;
}) {
  const open = OPEN_STATUSES.includes(row.status);
  return (
    <li className="queue-row" data-status={row.status}>
      <div className="queue-row-head">
        <span className="queue-status">{row.status}</span>
        <span className="queue-stamp">{row.created_at}</span>
        {row.finished_at ? <span className="queue-stamp">→ {row.finished_at}</span> : null}
      </div>
      <p className="queue-prompt">{row.prompt}</p>
      {row.error ? <p className="queue-error">{row.error}</p> : null}
      {row.output ? (
        <p className="queue-output">
          {row.output}
          {row.truncated ? " …" : ""}
        </p>
      ) : null}
      <div className="queue-row-actions">
        {row.conversation_id ? (
          <Tipped
            id={tipId(`queue_row_${index}_load`)}
            text={
              "Loads this worker's conversation into the panel you are typing in — the same load " +
              "the History panel offers, the same conversation. The worker answers in its own " +
              "conversation, never in yours; this is how you go read what it did, and the queue " +
              "row stays right here."
            }
          >
            <button
              type="button"
              disabled={!online}
              onClick={() => onLoad(row.conversation_id as string)}
            >
              load
            </button>
          </Tipped>
        ) : null}
        {open ? (
          <Tipped
            id={tipId(`queue_row_${index}_cancel`)}
            text={
              row.status === "running"
                ? "Stops the worker's turn, the way the Stop button stops an answer, and keeps " +
                  "what it had written in its own conversation. The row closes as cancelled."
                : "Takes this job out before it starts. Nothing was ever run, so nothing was ever " +
                  "written; the row closes as cancelled and stays listed until you remove it."
            }
          >
            <button type="button" disabled={!online} onClick={() => onCancel(row.id)}>
              cancel
            </button>
          </Tipped>
        ) : null}
        {CLOSED_STATUSES.includes(row.status) ? (
          <Tipped
            id={tipId(`queue_row_${index}_remove`)}
            text={
              armed
                ? "Press again to remove. This deletes the row AND the worker's whole " +
                  "conversation with its files — the same delete the History panel does, and in " +
                  "the same order. A running row is refused this until it is cancelled."
                : "Removes this row and the worker's conversation with it — two clicks, because " +
                  "this is the panel's only destructive control and §6 says the exchange goes " +
                  "with the record, not behind it."
            }
          >
            <button
              type="button"
              disabled={!online}
              data-armed={armed ? "true" : "false"}
              onClick={() => {
                if (!armed) {
                  onArm(row.id);
                  return;
                }
                onDisarm();
                onRemove(row.id);
              }}
            >
              {armed ? "remove — sure?" : "remove"}
            </button>
          </Tipped>
        ) : null}
      </div>
    </li>
  );
}
