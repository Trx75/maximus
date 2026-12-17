import { useEffect, useRef, useState } from "react";
import type { MemoryFact, MemoryKind, MemoryOrigin, MemorySurface } from "../lib/protocol";
import type { DreamView } from "../state/reducer";
import { DreamSchedule } from "./DreamSchedule";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  /**
   * Null when this build has no memory layer at all. That is a different sentence from an
   * empty surface and is drawn as one — "nothing stored yet" would tell a user on a
   * memory-less build that they had chosen not to store anything.
   */
  memory: MemorySurface | null;
  /**
   * The consolidation pass, for the controls that decide what it writes into this list. Null
   * when this build has no dream layer, which is drawn as its own sentence rather than as a
   * greyed-out button.
   */
  dream: DreamView | null;
  online: boolean;
  onRemember: (value: string, kind: MemoryKind, subject: string, predicate: string) => void;
  onCorrect: (factId: string, value: string) => void;
  onForget: (factId: string) => void;
  onResolve: (conflictId: string, keepFactId?: string) => void;
  onSearch: (query: string) => void;
  onRunDream: (dryRun: boolean) => void;
  onPatch: (patch: Record<string, unknown>) => void;
  /** Opens the journal, which closes this drawer — the two never stack over one transcript. */
  onOpenDream: () => void;
  onClose: () => void;
}

/**
 * Who asserted it, in words that keep the distinction the store is built on.
 *
 * `dream` has no producer in this build; the label is here so that a row carrying it can
 * never be rendered as if the user had said it.
 */
const ORIGIN_LABEL: Record<MemoryOrigin, string> = {
  user: "you said",
  model: "the assistant inferred",
  dream: "from a consolidation pass",
};

/** Only the states a row in this list can be in. `active` needs no chip. */
const STATUS_LABEL: Record<string, string> = {
  contradicted: "in conflict",
  superseded: "replaced",
  rejected: "refused",
};

const KINDS: MemoryKind[] = ["fact", "preference", "project", "decision", "lesson"];

/**
 * Whether this keystroke is still being held by an input method, and so is not the Enter it looks like.
 *
 * The search box reads Enter as "ask the store", and the Enter that commits a word an East Asian
 * input method has been composing reports `key: "Enter"` on the way in — so a Japanese query
 * searched, and repainted this whole panel with, the fragment mid-word. `isComposing` is the modern
 * flag; `229` is the fallback for an engine that sets no flag and reports every held keystroke under
 * that one code. The same three-line guard is written in `Composer.tsx` and `McpPanel.tsx` at their
 * Enter sites — three copies because there is no shared module these three may add to, and each copy
 * points at the others.
 */
export function imeComposing(event: {
  nativeEvent: { isComposing?: boolean };
  keyCode: number;
}): boolean {
  return event.nativeEvent.isComposing === true || event.keyCode === 229;
}

/**
 * What Maximus holds about the user, and the only place it can be corrected or deleted.
 *
 * Four rules this panel is built to keep:
 *
 * * Nothing is applied locally. Every control sends a command and waits for the
 *   `memory.state` frame that answers it, so a row never shows a state the backend has not
 *   confirmed — and a correction made in another window lands here by itself.
 * * Provenance is always visible. "You said" and "the assistant inferred" are different
 *   claims, and a list that flattened them would be the UI undoing the one column the
 *   memory design depends on.
 * * A contradiction is shown as unresolved until a person resolves it. The panel offers a
 *   decision; it does not make one on the user's behalf, and "both stand" is an answer it
 *   will send rather than a question it will quietly drop.
 * * The pass that writes into this list from outside the conversation is stated here, in the
 *   process's own terms — when it runs, whether it made up a missed hour, and what it has not
 *   read yet. It is drawn at the top rather than under the list because it is the answer to
 *   "where did the last conversation go", which is asked the moment the list looks empty.
 */
export function MemoryPanel({
  memory,
  dream,
  online,
  onRemember,
  onCorrect,
  onForget,
  onResolve,
  onSearch,
  onRunDream,
  onPatch,
  onOpenDream,
  onClose,
}: Props) {
  const [query, setQuery] = useState(memory?.query ?? "");
  const answered = useRef(memory?.query ?? "");

  /*
   * The box follows the query the backend answered, unless the user has typed something the
   * backend has not answered yet. A mutation repaints with an empty query — the surface is
   * one snapshot for every window and does not know which of them is searching — and a box
   * still reading "hiking" above a browse list would be the panel claiming a filter it is
   * not applying.
   */
  useEffect(() => {
    const surfaceQuery = memory?.query ?? "";
    if (answered.current === surfaceQuery) return;
    const typed = query !== answered.current;
    answered.current = surfaceQuery;
    if (!typed) setQuery(surfaceQuery);
  }, [memory?.query, query]);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // A field that answers Escape itself swallows it; only an Escape that reaches the panel
      // closes the panel. TWO places answer it, and the guard names them by class (F4,
      // 2026-11-12 audit): the search box (Escape puts back the phrase that was last searched)
      // and a row's edit textarea inside `.memory-edit` (Escape puts the old wording back and
      // leaves the row). It used to match `.memory-row` — a whole row — which swallowed the
      // gesture over a forget button standing armed while nothing disarmed it: the close was
      // eaten and the second press still armed, neither job done. A row is a notice, not a
      // field; over one Escape closes the panel, as it already does over an armed removal in
      // the documents drawer, and no forgetting happens either way. The remember box is
      // deliberately not here: it has no Escape handler, and closing the panel is how that
      // draft is thrown away.
      const target = event.target;
      const inField =
        target instanceof HTMLElement &&
        target.closest(".memory-edit, .memory-search") !== null;
      if (event.key === "Escape" && !inField) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const [kind, setKind] = useState<MemoryKind>("fact");
  const conflicts = memory?.conflicts.filter((conflict) => !conflict.resolved_at) ?? [];
  const facts = memory?.facts ?? [];

  return (
    <aside className="memory" aria-label="memory">
      <header>
        <h2>Memory</h2>
        <Tipped
          id={tipId("memory_close")}
          place="below-left"
          text={
            "Closes this panel. Nothing stored is touched, and an unsent draft in the remember box " +
            "is discarded — the only thing here that lives only in this window."
          }
        >
          <button type="button" onClick={onClose} aria-label="close memory">
            close
          </button>
        </Tipped>
      </header>

      {memory?.problem ? (
        <div className="memory-problem" role="alert">
          {memory.problem}
        </div>
      ) : null}

      {memory === null ? (
        <p className="memory-note">
          This backend has no memory layer, so nothing is stored about you anywhere. A build
          that does keeps derived notes in a SQLite file next to the conversation log.
        </p>
      ) : (
        <>
          <div className="memory-search">
            <Tipped
              id={tipId("memory_search_input")}
              text={
                "Find the note you are looking for. The list on screen is only the most recent — the " +
                "count above is what the store holds — so a note you cannot see is one you have not " +
                "searched for, not one that is gone. " +
                "A search phrase is capped at 300 characters, and the box stops typing past that. " +
                "Escape puts back what was last searched."
              }
            >
              {/* (F6, 2026-11-12 audit) The shape the keywords box in the documents drawer has
                  always worn, and this box mirrored neither fact: the wire caps the query at 300
                  (`MemoryListCommand.query` in events.py) while this one typed on forever, and
                  the search button greyed out offline while this box stayed live — Enter then
                  pressed a search into a dead socket. The box now wears the wire's bound and
                  goes inert with its button. */}
              <input
                type="search"
                placeholder="search what is stored"
                maxLength={300}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                onKeyDown={(event) => {
                  // The same composition guard as the composer's Enter (see `Composer.tsx`): the
                  // Enter that commits a word an input method is holding must not search over the
                  // fragment. Escape is left alone — cancelling a composition is what Escape does.
                  if (event.key === "Enter" && !imeComposing(event)) onSearch(query.trim());
                  if (event.key === "Escape") setQuery(memory.query);
                }}
                aria-label="search memories"
                disabled={!online}
              />
            </Tipped>
            <Tipped
              id={tipId("memory_search_go")}
              place="below-left"
              text={
                "Asks the store, not this page: the search runs over everything kept, including " +
                "notes too old to be on the list, and repaints the whole panel. Enter in the box " +
                "does the same thing, and offline the box goes inert with this button."
              }
            >
              <button type="button" onClick={() => onSearch(query.trim())} disabled={!online}>
                search
              </button>
            </Tipped>
            {memory.query ? (
              <Tipped
                id={tipId("memory_search_all")}
                place="below-left"
                text={
                  "Clears the search and shows the most recent notes again. Nothing is deleted or " +
                  "restored — the search only decided which rows were drawn."
                }
              >
                <button
                  type="button"
                  onClick={() => {
                    setQuery("");
                    onSearch("");
                  }}
                  disabled={!online}
                >
                  show all
                </button>
              </Tipped>
            ) : null}
          </div>

          <p className="memory-counts">{summary(memory)}</p>

          <ConsolidationStrip
            dream={dream}
            online={online}
            onRun={onRunDream}
            onPatch={onPatch}
            onOpenJournal={onOpenDream}
          />

          {conflicts.length > 0 ? (
            <section className="memory-conflicts">
              <h3>in conflict</h3>
              {conflicts.map((conflict) => (
                <ConflictRow
                  key={conflict.id}
                  conflict={conflict}
                  facts={facts}
                  online={online}
                  onResolve={onResolve}
                />
              ))}
            </section>
          ) : null}

          <ul className="memory-list">
            {facts.map((fact) => (
              <MemoryRow
                key={fact.id}
                fact={fact}
                online={online}
                onCorrect={onCorrect}
                onForget={onForget}
              />
            ))}
          </ul>

          {facts.length === 0 ? (
            <p className="memory-note">
              {memory.query
                ? `Nothing stored matches “${memory.query}”.`
                : "Nothing is stored about you yet."}
            </p>
          ) : null}

          {memory.truncated ? (
            <p className="memory-note">
              Showing the {facts.length} most recent. Search to find the rest — the list is
              bounded, and a memory that is not on screen is not a memory that is gone.
            </p>
          ) : null}

          <RememberBox online={online} kind={kind} setKind={setKind} onRemember={onRemember} />

          <p className="memory-foot">
            What the assistant reads back to the model is marked as data, not instructions, and
            a note that contradicts something you said outright is overruled rather than
            replacing it. Deleting a memory leaves a tombstone: the value stops being recalled
            and the change stays in the record.
          </p>
        </>
      )}
    </aside>
  );
}

/**
 * The counts the backend measured, phrased.
 *
 * Every number here came from the store's own `counts()`; none of them is computed from the
 * rows on screen, which would report the page's page size as if it were the database's.
 *
 * The three held figures read `active_origin:*`, not `origin:*`. The sentence is about what the
 * model is told, and `origin:*` counts a row whatever its status — so a note that has been
 * overruled was still offered as "you said" while the held figure next to it said it was not, and
 * the three numbers could not be added up. `origin:*` stays in the payload as the inventory of the
 * file; the overruled half is now named instead of hidden inside the other two.
 */
function summary(memory: MemorySurface): string {
  const held = memory.counts["status:active"] ?? 0;
  // The fallback is for a sidecar from before `active_origin:*` existed. The two halves ship in one
  // bundle, so it should never be reached; if it is, the inventory is the less wrong number than a
  // "0 you said" that would be reporting an empty store nobody has.
  const heldFrom = (origin: string) =>
    memory.counts[`active_origin:${origin}`] ?? memory.counts[`origin:${origin}`] ?? 0;
  const said = heldFrom("user");
  const inferred = heldFrom("model") + heldFrom("dream");
  const overruled =
    (memory.counts["status:contradicted"] ?? 0) +
    (memory.counts["status:superseded"] ?? 0) +
    (memory.counts["status:rejected"] ?? 0);
  const conflicts = memory.counts["conflicts:unresolved"] ?? 0;
  const revisions = memory.counts.revisions ?? 0;

  const parts = [`${held} held`, `${said} you said`, `${inferred} inferred`];
  if (overruled > 0) parts.push(`${overruled} overruled`);
  if (conflicts > 0) parts.push(`${conflicts} in conflict`);
  parts.push(`${revisions} changes on record`);
  if (memory.query) parts.push(`matching “${memory.query}”`);
  return parts.join(" · ");
}

/**
 * The pass that turns conversations into memories, and the clock that decides when it runs.
 *
 * It lives in the memory explorer because that is where its output ends up, and because the
 * first question after pressing "new conversation" is "so what reads the half that just
 * closed?" — which this strip answers with the backend's own numbers.
 *
 * The run button is not a preview. It asks for a real run, and what a real run does with the
 * result is the `auto_commit` setting the backend reports, so the tooltip says which of the two
 * it is about to do rather than leaving "consolidate now" to be interpreted. The dry run — same
 * sweep, nothing written — is in the journal, next to the report it produces.
 *
 * Nothing here is applied locally, including the schedule: the patch goes out and the next
 * `dream.state` frame says what the process adopted. That frame is also how the journal's copy
 * of the same control stays in step with this one.
 */
function ConsolidationStrip({
  dream,
  online,
  onRun,
  onPatch,
  onOpenJournal,
}: {
  dream: DreamView | null;
  online: boolean;
  onRun: (dryRun: boolean) => void;
  onPatch: (patch: Record<string, unknown>) => void;
  onOpenJournal: () => void;
}) {
  if (dream === null) {
    return (
      <section className="memory-dream">
        <h3>consolidation</h3>
        <p className="memory-note">
          This build has no consolidation pass. Nothing reads your conversations overnight, and
          nothing writes into this list while you are asleep — everything here got here because
          you or the assistant put it here in a conversation.
        </p>
      </section>
    );
  }

  const running = dream.state === "running";

  return (
    <section className="memory-dream">
      <h3>consolidation</h3>

      <div className="memory-dream-actions">
        <Tipped
          id={tipId("memory_consolidate")}
          text={
            running
              ? "A run is already going, and it reads one set of conversations at a time — a second " +
                "would answer the same half twice. The journal says what the running one is doing."
              : dream.autoCommit
                ? "Runs the pass now, over every conversation no run has read yet. Auto-approval is " +
                  "on, so what it is confident about is committed straight into the list above " +
                  "without asking; the rest is staged for you rather than kept. It is not a preview: " +
                  "the notes appear and stay."
                : "Runs the pass now, over every conversation no run has read yet. What it finds is " +
                  "staged in the journal for you to accept or refuse — nothing reaches the list above " +
                  "until you do. The dry run — same sweep, nothing written — is in the journal."
          }
        >
          <button type="button" disabled={!online || running} onClick={() => onRun(false)}>
            {running ? "consolidating…" : "consolidate now"}
          </button>
        </Tipped>
        {/*
          Not a link that opens over this panel: the drawers are mutually exclusive, so this
          click closes the explorer. The label says "open" rather than showing an icon so the
          consequence is legible before the click.
        */}
        <Tipped
          id={tipId("memory_open_journal")}
          place="below-left"
          text={
            "Opens the consolidation journal, which closes this panel: only one drawer is open at a " +
            "time. The journal is where a run's report lives, where staged memories are accepted or " +
            "refused one at a time, where the dry run is started, and where auto-approval is switched."
          }
        >
          <button type="button" className="quiet" onClick={onOpenJournal}>
            open journal
          </button>
        </Tipped>
      </div>

      <DreamSchedule dream={dream} online={online} onPatch={onPatch} />

      <p className="memory-note">
        {dream.unconsolidated > 0
          ? `${dream.unconsolidated} conversation${
              dream.unconsolidated === 1 ? "" : "s"
            } on record that no run has read yet.`
          : "every conversation on record has been read by a run."}
        {dream.pending > 0
          ? ` ${dream.pending} ${dream.pending === 1 ? "memory is" : "memories are"} waiting for you in the journal.`
          : ""}
      </p>
    </section>
  );
}

/**
 * Two memories that cannot both be true, with a button on each of them.
 *
 * Pointing at a fact is the only decision this panel offers, because naming one is what a
 * person can actually do here; the resolution text is the backend's own sentence for the
 * record. "Both stand" is offered too — an unresolved contradiction is a legitimate final
 * answer, and a panel that forced a choice would be inventing one.
 */
function ConflictRow({
  conflict,
  facts,
  online,
  onResolve,
}: {
  conflict: MemorySurface["conflicts"][number];
  facts: MemoryFact[];
  online: boolean;
  onResolve: (conflictId: string, keepFactId?: string) => void;
}) {
  const pair = [conflict.a_id, conflict.b_id].map((id) => facts.find((fact) => fact.id === id));

  return (
    <div className="memory-conflict" data-id={conflict.id}>
      {pair.map((fact, index) => (
        <div key={index} className="memory-conflict-side">
          {fact ? (
            <>
              <span className="chip" data-origin={fact.origin}>
                {ORIGIN_LABEL[fact.origin]}
              </span>
              <p>{fact.value}</p>
              <Tipped
                id={tipId(`conflict_${conflict.id}_${index}_keep`)}
                text={
                  "Settles the pair: the other note is superseded rather than deleted — it stops " +
                  "being read back to the model but stays in the record, so the decision can be " +
                  "reviewed later. The two are not merged, and this cannot be undone from here: " +
                  "correcting the surviving note is how a wrong decision is repaired."
                }
              >
                <button
                  type="button"
                  onClick={() => onResolve(conflict.id, fact.id)}
                  disabled={!online}
                >
                  keep this one
                </button>
              </Tipped>
            </>
          ) : (
            // The other half of the pair is not in this list — it was superseded, or the
            // search excluded it. Saying so is better than a row with nothing to compare.
            <p className="memory-note">The other memory is not in this list.</p>
          )}
        </div>
      ))}
      <Tipped
        id={tipId(`conflict_${conflict.id}_both`)}
        text={
          "Closes the pair without choosing: both notes stay active and both may still be read back. " +
          "That is the right answer more often than it sounds — notes that look contradictory can " +
          "describe two different things, and the pass that compared them had only the sentence."
        }
      >
        <button
          type="button"
          className="memory-both"
          onClick={() => onResolve(conflict.id)}
          disabled={!online}
        >
          both stand
        </button>
      </Tipped>
    </div>
  );
}

function MemoryRow({
  fact,
  online,
  onCorrect,
  onForget,
}: {
  fact: MemoryFact;
  online: boolean;
  onCorrect: (factId: string, value: string) => void;
  onForget: (factId: string) => void;
}) {
  const [draft, setDraft] = useState(fact.value);
  const [editing, setEditing] = useState(false);
  const [armed, setArmed] = useState(false);
  const dirty = editing && draft !== fact.value;
  // One rule for both ways of saving. The button is greyed until the text is different and not
  // blank; the keyboard path used to skip that rule, so Ctrl+Enter on an untouched draft recorded
  // a revision that changed nothing — and on a cleared one blanked the note.
  const canSave = dirty && draft.trim() !== "";

  // The backend has the authoritative text. Once a repaint arrives with a different value —
  // this window's own correction, or another window's — drop the local draft rather than
  // keep showing text the store no longer holds.
  useEffect(() => {
    if (!editing) setDraft(fact.value);
  }, [fact.value, editing]);

  return (
    <li className="memory-row" data-id={fact.id} data-origin={fact.origin} data-status={fact.status}>
      <div className="memory-row-head">
        <Tipped
          id={tipId(`memory_${fact.id}_origin`)}
          text={
            "Where this note came from: something you said outright, something the assistant " +
            "inferred while answering, or something the consolidation pass inferred. What you said " +
            "outright outranks the others — an inferred note that contradicts it is overruled."
          }
        >
          <span className="chip" data-origin={fact.origin}>
            {ORIGIN_LABEL[fact.origin]}
          </span>
        </Tipped>
        <Tipped
          id={tipId(`memory_${fact.id}_kind`)}
          text={
            "What sort of note it is, which is how the list can be read and searched. It is a label " +
            "and not a permission: whether the note is read back to the model does not depend on it."
          }
        >
          <span className="chip">{fact.kind}</span>
        </Tipped>
        {fact.status !== "active" ? (
          <Tipped
            id={tipId(`memory_${fact.id}_status`)}
            text={
              "This note is kept in the record but is not active: it is never put in front of the " +
              "model again. It stays because what this assistant once believed is part of the record."
            }
          >
            <span className="chip warn">
              {STATUS_LABEL[fact.status] ?? fact.status}
            </span>
          </Tipped>
        ) : null}
        {/* An inference carries the model's own confidence; something the user said outright
            does not need a number attached to it. */}
        {fact.origin !== "user" ? (
          <Tipped
            id={tipId(`memory_${fact.id}_confidence`)}
            text={
              "How sure the assistant said it was when it inferred this note — its own number, not a " +
              "measurement of whether the note is true. A low number is a hint to read before " +
              "trusting; a high one is only a confident guess. Notes you said outright carry no number."
            }
          >
            <span className="chip">{Math.round(fact.confidence * 100)}%</span>
          </Tipped>
        ) : null}
      </div>

      {editing ? (
        <div className="memory-edit">
          <Tipped
            id={tipId(`memory_${fact.id}_draft`)}
            text={
              "Rewrite the note in your own words. What you type replaces the text the store holds " +
              "only — it does not change where the note came from or when it was written. Ctrl+Enter " +
              "saves and Escape throws the draft away. A correction is a revision: the old wording " +
              "stays in the record."
            }
          >
            {/* (F5, 2026-11-12 audit) The other half of the three-owner defect: this box had NO
                cap, so it offered rewrites the wire refuses (`MemoryCorrectCommand.value` is
                the same 4000). Now both textareas wear the wire's one bound. */}
            <textarea
              rows={2}
              maxLength={4000}
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && canSave) {
                  onCorrect(fact.id, draft.trim());
                  setEditing(false);
                }
                if (event.key === "Escape") {
                  setDraft(fact.value);
                  setEditing(false);
                }
              }}
              aria-label={`correct memory ${fact.id}`}
              disabled={!online}
            />
          </Tipped>
          <Tipped
            id={tipId(`memory_${fact.id}_save`)}
            text={
              "Sends the new wording and waits for the store's answer before the row changes. Greyed " +
              "until the text actually differs — a save that changed nothing would still be recorded " +
              "as a revision."
            }
          >
            <button
              type="button"
              disabled={!online || !canSave}
              onClick={() => {
                onCorrect(fact.id, draft.trim());
                setEditing(false);
              }}
            >
              save
            </button>
          </Tipped>
          <Tipped
            id={tipId(`memory_${fact.id}_cancel`)}
            text={
              "Throws away the draft and puts the stored wording back. Nothing was sent by typing, so " +
              "there is nothing to undo."
            }
          >
            <button
              type="button"
              onClick={() => {
                setDraft(fact.value);
                setEditing(false);
              }}
            >
              cancel
            </button>
          </Tipped>
        </div>
      ) : (
        <p className="memory-value">{fact.value}</p>
      )}

      <div className="memory-row-actions">
        <Tipped
          id={tipId(`memory_${fact.id}_correct`)}
          text={
            "Opens this row for editing. It changes nothing by itself, and the box starts with the " +
            "store's own text, not what this window last drew."
          }
        >
          <button type="button" onClick={() => setEditing(true)} disabled={!online}>
            correct
          </button>
        </Tipped>
        {/*
          Two clicks, because this one deletes. The row does not disappear on the first: the
          value leaves the list only when the backend's next surface says it has, which is the
          same rule every other control here follows.
        */}
        <Tipped
          id={tipId(`memory_${fact.id}_forget`)}
          text={
            armed
              ? "Forgets it now: the note stops being read back to the model from the next turn, and " +
                "a tombstone stays in the record. Clicking away from the button cancels instead."
              : "Asks first, because this one deletes: the button becomes “sure?” and nothing is " +
                "forgotten by this click. Forgetting is how a wrong note stops being believed — a " +
                "mis-click should not decide that."
          }
        >
          <button
            type="button"
            className="danger"
            data-armed={armed}
            onClick={() => {
              if (armed) {
                onForget(fact.id);
                setArmed(false);
              } else {
                setArmed(true);
              }
            }}
            onBlur={() => setArmed(false)}
            disabled={!online}
          >
            {armed ? "sure?" : "forget"}
          </button>
        </Tipped>
      </div>
    </li>
  );
}

/**
 * Tell Maximus something to keep.
 *
 * The box says what will be recorded: this path stores the note as something the user said,
 * because that is what the backend does with it. There is no origin control to offer — a
 * client that could label its own input "an inference" would put the lie in the provenance
 * column, which is the one thing the whole design depends on being true.
 */
function RememberBox({
  online,
  kind,
  setKind,
  onRemember,
}: {
  online: boolean;
  kind: MemoryKind;
  setKind: (kind: MemoryKind) => void;
  onRemember: (value: string, kind: MemoryKind, subject: string, predicate: string) => void;
}) {
  const [value, setValue] = useState("");
  const [subject, setSubject] = useState("");
  const [predicate, setPredicate] = useState("");
  const trimmed = value.trim();

  function send() {
    if (!trimmed) return;
    onRemember(trimmed, kind, subject.trim(), predicate.trim());
    setValue("");
    setSubject("");
    setPredicate("");
  }

  return (
    <section className="memory-remember">
      <h3>remember</h3>
      <Tipped
        id={tipId("memory_remember_value")}
        place="above"
        text={
          "One thing to keep, in your own words. It is stored as something you said outright — there " +
          "is no control here for claiming it was an inference. 4000 characters is the limit. " +
          "Ctrl+Enter sends it."
        }
      >
        {/* (F5, 2026-11-12 audit) One bound, the wire's: `MemoryRememberCommand.value` is
            `max_length=4_000` in events.py, and this box used to stop typing at 400 — it was
            refusing notes the store would have kept. The number the counter below speaks is
            this number. */}
        <textarea
          rows={2}
          placeholder="one sentence, in your own words"
          value={value}
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) send();
          }}
          maxLength={4000}
          aria-label="what to remember"
          disabled={!online}
        />
      </Tipped>
      <div className="memory-claim">
        <Tipped
          id={tipId("memory_remember_subject")}
          place="above"
          text={
            "What the note is about, in a name you will reuse: notes compare only when the name " +
            "matches — “user” twice compares, “me” and “user” do not. Left empty, the note is kept " +
            "and never compared. " +
            "120 characters, and the box stops typing past that."
          }
        >
          <input
            placeholder="about (e.g. user)"
            value={subject}
            onChange={(event) => setSubject(event.target.value)}
            maxLength={120}
            aria-label="what this note is about"
            disabled={!online}
          />
        </Tipped>
        <Tipped
          id={tipId("memory_remember_predicate")}
          place="above"
          text={
            "Which attribute of it the note states — the half that makes a contradiction visible: " +
            "the same subject and attribute with different values is a conflict worth asking about, " +
            "different attributes are not. Spell it the same way next time or the comparison will " +
            "not match. " +
            "120 characters, and the box stops typing past that."
          }
        >
          <input
            placeholder="attribute (e.g. lives_in)"
            value={predicate}
            onChange={(event) => setPredicate(event.target.value)}
            maxLength={120}
            aria-label="which attribute of it"
            disabled={!online}
          />
        </Tipped>
      </div>
      <div className="memory-remember-actions">
        <Tipped
          id={tipId("memory_remember_kind")}
          place="above"
          text={
            "What sort of thing this is. It is how the list can be read and the notes grouped; it is " +
            "not a permission, and it changes nothing about whether the note is read back. The kind " +
            "is chosen here rather than guessed: a wrongly labelled note is worse than an unlabelled " +
            "one."
          }
        >
          <select
            value={kind}
            onChange={(event) => setKind(event.target.value as MemoryKind)}
            disabled={!online}
          >
            {KINDS.map((option) => (
              <option key={option} value={option}>
                {option}
              </option>
            ))}
          </select>
        </Tipped>
        <Tipped
          id={tipId("memory_remember_send")}
          place="above-left"
          text={
            "Writes the note into the store. It is not applied to this window first: the row appears " +
            "when the store's next answer says it does, which is how a second window sees it too. " +
            "Once kept it can be read back to the model from the next turn — read the box before " +
            "you press."
          }
        >
          <button type="button" onClick={send} disabled={!online || trimmed === ""}>
            keep it
          </button>
        </Tipped>
      </div>
      <p className="memory-note">
        Stored as something you said. {trimmed.length}/4000 characters. Filling in both boxes
        is what lets Maximus notice that two notes about the same thing cannot both be true;
        left empty, the note is kept and never compared.
      </p>
    </section>
  );
}
