import { useEffect, useState } from "react";
import {
  HISTORY_LIMIT_MAX,
  HISTORY_PAGE,
  type HistoryConversation,
  type HistorySurface,
} from "../lib/protocol";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  /**
   * Null until this window has asked for the list.
   *
   * This is the one surface the backend does not hand over unasked: the list grows for the life of
   * the machine, so it is fetched when the drawer opens rather than carried in every hello, and the
   * bus never replays it. "Not asked yet" therefore has to be a state this panel paints — drawing an
   * empty list for it would assert "this machine has no conversations", which is the one sentence a
   * history panel has no business saying without having looked.
   */
  history: HistorySurface | null;
  online: boolean;
  onDelete: (conversationId: string) => void;
  onExport: (conversationId: string) => void;
  /**
   * Make an older conversation the one being typed into. The rows come back on the
   * `conversation.loaded` frame that answers it, not from this panel: the page has no database and
   * no filesystem, so a row here is a button and an id, never a conversation.
   */
  onLoad: (conversationId: string) => void;
  onRefresh: () => void;
  onShowMore: () => void;
  onClose: () => void;
}

/**
 * The conversations this machine has kept, and what can still be done with them.
 *
 * Three rules this panel is built to keep:
 *
 * * **Nothing is applied locally.** Every control sends a command and waits for the `history.state`
 *   frame that answers it, so a row never disappears because this page guessed the delete would
 *   work. That matters here more than in any other drawer: the refusal is not an edge case, it is a
 *   standing rule — the conversation being typed into is refused by the store, in words, however the
 *   row was drawn.
 * * **A delete says what it takes.** The schema cascades messages, attached-file copies and any
 *   episode the overnight pass has not consolidated yet, so the row names those counts and the armed
 *   button repeats them. A person deciding to delete a conversation is entitled to know that the
 *   journal's count will move afterwards.
 * * **The export writes where the backend said it writes.** No path is typed into this page and no
 *   dialog is opened — the webview has no file dialog to open. The directory is named once at the top
 *   of the panel, and the sentence that answers a write names the file.
 * * **A load moves the conversation, not the rows.** The button sends an id and waits; the rows that
 *   arrive are read off the store, and the same frame repaints this list so the row just adopted stops
 *   offering delete and starts saying "this conversation". Nothing here decides which conversation is
 *   current — the store does, and it answers.
 *
 * The stamps are the backend's own ISO text, printed unedited and labelled UTC, on the rule
 * `JobsPanel` states: reformatting them into local time is how "which conversation was that" gets
 * answered an hour out.
 */
export function HistoryPanel({
  history,
  online,
  onDelete,
  onExport,
  onLoad,
  onRefresh,
  onShowMore,
  onClose,
}: Props) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // Nothing here abandons an edit — the panel has no search box and no text field — so every
      // Escape reaches the panel, which is the rule `AboutPanel` states for the drawers and the one
      // the webview probe measures for all eight of them before it measures anything else.
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  /**
   * Which row is asking to be confirmed, the `JobsPanel` pattern.
   *
   * Held here rather than per row because two rows cannot be armed at once: arming a second one is
   * the person changing their mind about the first, and a panel with two armed delete buttons is a
   * panel where the wrong one can be clicked.
   */
  const [armed, setArmed] = useState<string | null>(null);
  const rows = history?.conversations ?? [];
  const total = history?.total ?? 0;
  const shown = (history?.offset ?? 0) + rows.length;
  const more = total - shown;
  // What the next click can actually add, which is not the same number as `more`. The page asked
  // for is one page wider than what is on screen — `App.showMoreHistory` widens the window rather
  // than sliding it, because the frame paints the whole window and a slid page would hide the rows
  // already here — and the window stops at the backend's own `le=500`. Naming `more` on the button
  // would print a number the click cannot deliver; naming a page past the cap would offer a command
  // the boundary drops without an answer.
  const next = Math.min(history?.limit ?? HISTORY_PAGE, HISTORY_LIMIT_MAX - shown);

  return (
    <aside className="history" role="dialog" aria-label="Conversation history">
      <header>
        <h2>Conversation history</h2>
        <Tipped
          id={tipId("history_close")}
          place="below-left"
          text={
            "Closes this panel. Nothing is deleted and nothing is exported: an armed delete button " +
            "just goes back to being a plain one — the only thing discarded is which row was asking. " +
            "Escape does the same from anywhere in the window."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      {history === null ? (
        // Two different nulls, for the reason AboutPanel splits its own: one resolves on its own a
        // beat after the drawer opens, and the other does not resolve until the session comes back.
        // Saying "asking…" with no session would be a sentence about a request that was never sent.
        <p className="history-state" data-state={online ? "asking" : "offline"}>
          {online
            ? "asking the backend what this machine has kept…"
            : "no session with the backend — nothing has been asked, and nothing here is a fact about this machine"}
        </p>
      ) : history.problem !== "" ? (
        <p className="history-state" data-state="problem">
          {history.problem}
        </p>
      ) : history.notice !== "" ? (
        <p className="history-state" data-state="notice">
          {history.notice}
        </p>
      ) : (
        <p className="history-state" data-state={total === 0 ? "empty" : "ready"}>
          {total === 0
            ? "no conversations stored on this machine yet"
            : `${total} conversation${total === 1 ? "" : "s"} on this machine`}
        </p>
      )}

      {/*
        Where an export goes, named before anything is written rather than after. The page cannot ask
        the person where to put a file — the webview is granted no file dialog, and the backend decides
        every path it writes — so the directory is stated here and the sentence that answers a write
        names the file inside it. An empty `exports_dir` means this build has no exports directory at
        all, and the panel says that instead of offering a button that can only fail.
      */}
      <div className="history-where">
        <Tipped
          id={tipId("history_exports_dir")}
          text={
            history === null
              ? "Where an export would go is not known yet: the directory arrives on the same frame " +
                "as the list and neither has been asked for. Nothing here is a fact about this " +
                "machine until the read comes back."
              : history.exports_dir === ""
                ? "This build has no exports directory, so an export is refused with that sentence " +
                  "rather than writing somewhere unexpected. The backend chooses the directory; it is " +
                  "never typed into this page."
                : "Where an exported conversation is written. The backend builds the name from the " +
                  "conversation's own date and id, so two exports never land on each other, and the " +
                  "file is either complete or not there at all. This page cannot choose the " +
                  "location: the window has no file dialog."
          }
        >
          {/*
            Three answers, not two. Painting "no exports directory in this build" before the first read
            would be a claim about the build that nothing has checked yet — and it is the claim that
            turns the chip red, which is the colour this panel reserves for a delete that half-failed.
          */}
          <span
            className="chip"
            data-effect={
              history === null ? undefined : history.exports_dir === "" ? "destructive" : "read-only"
            }
          >
            {history === null
              ? "where an export goes is not known yet"
              : history.exports_dir === ""
                ? "no exports directory in this build"
                : `exports go to ${history.exports_dir}`}
          </span>
        </Tipped>
        <Tipped
          id={tipId("history_refresh")}
          text={
            "Asks the backend for the list again. Nothing else in this app changes it, but a second " +
            "window — or a delete refused here and honoured there — is a reason to look again rather " +
            "than trust what is on screen."
          }
        >
          <button type="button" disabled={!online} onClick={onRefresh}>
            re-read
          </button>
        </Tipped>
      </div>

      {/*
        Nothing at all while the first read is out: not an empty list, and not "nothing to list". An
        empty `<ul>` is invisible either way, and the sentence that follows the asking line would be a
        claim about this machine made before anyone looked.
      */}
      {history === null ? null : rows.length === 0 ? (
        <p className="history-none">
          {total === 0
            ? "Nothing to list. Every exchange you have here is written down as it happens, so this " +
              "fills up on its own."
            : "This page of the list is empty — the conversations moved underneath it. Re-read to see " +
              "where they are."}
        </p>
      ) : (
        <ul className="history-rows">
          {rows.map((row) => (
            <HistoryRow
              key={row.id}
              row={row}
              online={online}
              // (E7, 2026-11-12 audit) The frame's own line above the list says this build has
              // no exports directory and every export is refused with that sentence — so the
              // rows carry that dead target down to their buttons instead of offering presses
              // that can only be refused.
              noExportsDir={history.exports_dir === ""}
              armed={armed === row.id}
              onArm={(id) => setArmed(armed === id ? null : id)}
              onDisarm={() => setArmed(null)}
              onExport={onExport}
              onLoad={onLoad}
              onDelete={onDelete}
            />
          ))}
        </ul>
      )}

      {total > 0 ? (
        <footer className="history-foot">
          <span>
            showing {shown} of {total}
          </span>
          {more > 0 ? (
            next > 0 ? (
              <Tipped
                id={tipId("history_show_more")}
                text={
                  `Adds ${next} more conversation${next === 1 ? "" : "s"} below these, keeping the ` +
                  "ones already here: the panel asks for one page wider each time, and the frame that " +
                  "answers carries the whole window. The list is paged because it never shrinks. " +
                  `${HISTORY_LIMIT_MAX} is the widest window the backend answers, and this panel stops there.`
                }
              >
                <button type="button" disabled={!online} onClick={onShowMore}>
                  show {next} more
                </button>
              </Tipped>
            ) : (
              // The window is as wide as the backend answers, and there is no page past it: a
              // command wider than `le=500` is refused at the boundary and nothing comes back. A
              // button there would look broken; this sentence is the true version of it.
              <span>
                {HISTORY_LIMIT_MAX} of {total} — the most this panel asks for at one time
              </span>
            )
          ) : null}
        </footer>
      ) : null}
    </aside>
  );
}

/**
 * One conversation: when it was last used, what was said in it, and what can still be done with it.
 *
 * The row is identified by its date and its first line rather than by a title, because
 * `conversations.title` has never been written with anything but its default — a name column here
 * would be the word "Conversation" once per row.
 */
function HistoryRow({
  row,
  online,
  noExportsDir,
  armed,
  onArm,
  onDisarm,
  onExport,
  onLoad,
  onDelete,
}: {
  row: HistoryConversation;
  online: boolean;
  /** The `history.state` frame said this build has no exports directory (E7) — the export
   *  target does not exist, so the button is disabled beside the sentence that says so. */
  noExportsDir: boolean;
  armed: boolean;
  onArm: (id: string) => void;
  onDisarm: () => void;
  onExport: (id: string) => void;
  onLoad: (id: string) => void;
  onDelete: (id: string) => void;
}) {
  return (
    <li className="history-row" data-active={row.active ? "true" : "false"}>
      <div className="history-head">
        <span className="history-stamp">{row.updated_at}</span>
        <span className="history-counts">
          {row.messages} message{row.messages === 1 ? "" : "s"}
          {row.attachments > 0
            ? ` · ${row.attachments} attached file${row.attachments === 1 ? "" : "s"}`
            : ""}
        </span>
      </div>
      <p className="history-snippet">
        {row.snippet === "" ? "(nothing was said in it)" : `“${row.snippet}”`}
      </p>
      <div className="history-meta">
        <Tipped
          id={tipId(`history_${row.id}_id`)}
          text={
            "The id this machine wrote the conversation under, and the second half of the name of any " +
            "file exported from it. It is the only stable part of a row: the date moves when the " +
            "conversation is used again, and the snippet is whatever was said first."
          }
        >
          <code className="history-id">{row.id}</code>
        </Tipped>
        {row.episodes > 0 ? (
          <Tipped
            id={tipId(`history_${row.id}_episodes`)}
            text={
              `${row.episodes} episode${row.episodes === 1 ? "" : "s"} of this conversation have not ` +
              "been read into memory by the overnight pass yet. Deleting the conversation deletes " +
              "those episodes with it, so the journal's count will move afterwards. Anything already " +
              "turned into a memory stays."
            }
          >
            <span className="chip" data-effect="destructive">
              {row.episodes} unconsolidated episode{row.episodes === 1 ? "" : "s"}
            </span>
          </Tipped>
        ) : null}
      </div>
      <div className="history-actions">
        <Tipped
          id={tipId(`history_${row.id}_export`)}
          text={
            "Writes this conversation out as a markdown file, into the directory named above. Nothing " +
            "is changed about the conversation itself: the file is a copy, and the sentence that " +
            "answers the write names where it landed. A conversation longer than one export reads " +
            "says so in the file as well as in that sentence." +
            // (E7, 2026-11-12 audit) The grey button says its own reason beside itself — the
            // line above the list already tells the story, but this is the control the person
            // is hovering, and a disabled control that leans on a distant sentence reads as a
            // bug, which is the very thing the load row beside it says out loud.
            (noExportsDir
              ? " Disabled here because this build has no exports directory to write into; " +
                "every export would be refused with that sentence."
              : "")
          }
        >
          <button
            type="button"
            disabled={!online || noExportsDir}
            onClick={() => onExport(row.id)}
          >
            export
          </button>
        </Tipped>
        {row.active ? null : (
          // The row that is not the live one can become the live one. Offered on every other row,
          // including one that has nothing in it: an empty conversation is still a conversation, and
          // "which thread am I typing into" is a question a person is entitled to change the answer
          // to. Not offered on the active row, because the store refuses that load in words and a
          // button that can only be refused is a button that reads as broken.
          <Tipped
            id={tipId(`history_${row.id}_load`)}
            text={
              "Makes this the conversation the next answer is written into, and paints its messages in " +
              "the window. Nothing is written and nothing is deleted: the conversation you were in " +
              "keeps every row it has and stays in this list, and its own button here opens it again. " +
              `This one holds ${row.messages} message${row.messages === 1 ? "" : "s"}; a very long one ` +
              "shows its most recent ones and says so. If an answer was running, it is stopped first " +
              "and filed under the conversation it was asked in — the banner says that happened."
            }
          >
            <button type="button" disabled={!online} onClick={() => onLoad(row.id)}>
              load
            </button>
          </Tipped>
        )}
        {row.active ? (
          // The live conversation is not offered for deletion, and the reason is said rather than
          // left implied. The backend refuses this delete whatever the row looks like, so hiding the
          // button is a courtesy and not the guard — but a button that is greyed out with no
          // explanation reads as a bug, and "start a new conversation first" is the whole answer.
          <Tipped
            id={tipId(`history_${row.id}_live`)}
            text={
              "This is the conversation you are typing into, so it is not offered for deletion: the " +
              "rows you are looking at are the ones being typed into. Start a new conversation, or " +
              "load one of the rows below, and this one becomes an older one — deletable like the " +
              "rest, and openable again from here."
            }
          >
            <span className="chip" data-effect="read-only">
              this conversation
            </span>
          </Tipped>
        ) : (
          <Tipped
            id={tipId(`history_${row.id}_delete`)}
            text={
              armed
                ? `Deletes this conversation for good: its ${row.messages} message${
                    row.messages === 1 ? "" : "s"
                  }${
                    row.attachments > 0
                      ? `, its ${row.attachments} attached-file cop${
                          row.attachments === 1 ? "y" : "ies"
                        } under the data directory`
                      : ""
                  }${
                    row.episodes > 0
                      ? ` and ${row.episodes} episode${
                          row.episodes === 1 ? "" : "s"
                        } the overnight pass had not read yet`
                      : ""
                  }. There is no undo, and the panel will say what actually went. Clicking away ` +
                "cancels instead."
                : "Asks first, because this one is real: the next click removes the conversation, its " +
                  "messages and the copies of any files attached to it. Memories it produced stay — " +
                  "they are a separate layer, and they outlive the log they came from. Exporting it " +
                  "first is the other button, and it costs nothing."
            }
          >
            <button
              type="button"
              className="danger"
              data-armed={armed ? "true" : "false"}
              disabled={!online}
              onClick={() => (armed ? onDelete(row.id) : onArm(row.id))}
              onBlur={onDisarm}
            >
              {armed ? `delete, and its ${row.messages} message${row.messages === 1 ? "" : "s"}` : "delete"}
            </button>
          </Tipped>
        )}
      </div>
    </li>
  );
}
