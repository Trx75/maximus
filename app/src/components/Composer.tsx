import { useEffect, useRef, type KeyboardEvent } from "react";
import { Tipped, tipId } from "./InfoTip";

export const MAX_INPUT = 32_000; // matches TurnSubmitCommand in backend/maximus/events.py

/** Matches MAX_ATTACHMENTS_PER_MESSAGE in backend/maximus/store/attachments.py. */
export const MAX_ATTACHMENTS = 4;
/** Matches MAX_ATTACHMENT_BYTES there. Checked here so the answer is instant, not after a round trip. */
export const MAX_ATTACHMENT_BYTES = 4 * 1024 * 1024;

/**
 * A file the person has picked and not sent yet.
 *
 * `key` is the page's own, because until the backend answers there is nothing else to identify it
 * by; `id` is the backend's, and only a `ready` one has it. That distinction is the whole state
 * machine: an upload that is still in flight cannot be sent, and one that was refused is kept on
 * screen with the backend's sentence under it rather than vanishing, because a file that
 * disappeared with no explanation reads as the app having lost it.
 */
export interface PendingAttachment {
  key: string;
  name: string;
  bytes: number;
  state: "uploading" | "ready" | "failed";
  id?: string;
  error?: string;
}

/**
 * Whether this keystroke is still being held by an input method, and so is not the Enter it looks like.
 *
 * An East Asian input method composes a word across several keystrokes, and the Enter that commits the
 * composed word into the box reports `key: "Enter"` on the way in — the same Enter this composer reads
 * as "send", which is how a Japanese phrase was measured going out as a turn that was half a word.
 * `isComposing` is the modern flag; `229` is the fallback for an engine that sets no flag and reports
 * every held keystroke under that one code. The same three-line guard is written in `MemoryPanel.tsx`
 * and `McpPanel.tsx` at their Enter sites — three copies because there is no shared module these three
 * may add to, and each copy points at the others.
 */
export function imeComposing(event: {
  nativeEvent: { isComposing?: boolean };
  keyCode: number;
}): boolean {
  return event.nativeEvent.isComposing === true || event.keyCode === 229;
}

interface Props {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onStop: () => void;
  /**
   * Close this conversation and open the next. The closed one is not deleted — the store keeps
   * it and the consolidation pass reads it — so this is a boundary, not a clear button, and the
   * label says "new" rather than "clear" for that reason.
   */
  onNewConversation: () => void;
  /**
   * Hand this conversation to the Skills panel: the model reads it and proposes a skill, which the
   * person then confirms or throws away. Nothing is saved by this click.
   */
  onDistilSkill: () => void;
  /**
   * Whether this build has a skills layer at all. False draws no button — the same rule the status-bar
   * chip follows, and for the same reason: a control for a capability this process does not have is a
   * claim about the build that the build did not make.
   */
  canDistil: boolean;
  /**
   * Why the control cannot be used right now, in a sentence, or null when it can.
   *
   * The button stays drawn and disabled rather than disappearing, because the reason is worth reading:
   * "an answer is being written" and "this conversation has nothing in it to read" are both cases the
   * backend would refuse in those same words, and a refusal the interface could have prevented is a
   * refusal it should have prevented.
   */
  distilBlocked: string | null;
  /**
   * Whether this build has a conversation queue at all. False draws no button — the same rule as
   * `canDistil` above and the status-bar chip: a control for a capability this process does not
   * have is a claim about the build that the build did not make (ADR-202).
   */
  canQueue: boolean;
  /**
   * Why the queue button cannot be used right now, in a sentence, or null when it can.
   *
   * The same posture as `distilBlocked`: drawn and disabled rather than hidden, because the reason
   * is worth reading. Note what is deliberately NOT a reason: an answer being written on screen. A
   * queued job is exactly the thing to press while an answer is being written — the worker waits
   * where a typed turn would be refused, and the provider's single inference slot (ADR-011)
   * serialises the two answers by itself.
   */
  queueBlocked: string | null;
  /**
   * Hand the words in the box to the queue engine as a background job. The box is emptied; the
   * picked files are NOT sent, because the queue carries words only — a file silently left behind
   * would be a half-send, so the button is blocked while files are in the box instead.
   */
  onSendToQueue: () => void;
  busy: boolean;
  online: boolean;
  canSend: boolean;
  /**
   * Files picked and not sent. They belong to the message being written, not to the conversation,
   * so they are cleared the moment the message goes — and a file that was uploaded and then removed
   * stays on the backend's disk, which is what the tip says out loud.
   */
  attachments: PendingAttachment[];
  onPickFiles: (files: File[]) => void;
  onRemoveAttachment: (key: string) => void;
  /** A sentence the picker had nowhere else to put — a pick that went past the cap. */
  notice: string;
  /**
   * Whether this window is being handed the model's working notes (ADR-087).
   *
   * The control lives here rather than only on the notes themselves because of a bootstrap the
   * first draft of this feature got wrong: the block holding the notes is drawn only when a
   * message carries notes, and a message carries notes only once the channel is open. A switch
   * that appears only where its own effect already is can never be turned on.
   */
  thinkingShown: boolean;
  onToggleThinking: () => void;
  /**
   * The thinking effort the process is running at, or null while no described row says (ADR-201).
   *
   * Both this value and the list beside it are read off the settings description for
   * `llm.reasoning_effort` — hello's snapshot, kept current by every `settings.updated` frame —
   * so the picker displays what the process reports and nothing else. The row is LIVE
   * (`LIVE_FIELDS` in `settings.py`): a pick lands on the next turn, not on a restart.
   */
  reasoningEffort: string | null;
  /**
   * The row's own `options` — the whole choice list, in the schema's order. The backend read it
   * off the config `Literal` (`options_for`); this page adds no words to it and reorders none,
   * the same law `protocol.ts` states for the settings panel's pickers.
   */
  reasoningOptions: string[];
  /** Hand the picked word back; App patches the row with it. Nothing is applied locally. */
  onReasoningEffort: (value: string) => void;
}

export function Composer({
  value,
  onChange,
  onSubmit,
  onStop,
  onNewConversation,
  onDistilSkill,
  canDistil,
  distilBlocked,
  canQueue,
  queueBlocked,
  onSendToQueue,
  busy,
  online,
  canSend,
  attachments,
  onPickFiles,
  onRemoveAttachment,
  notice,
  thinkingShown,
  onToggleThinking,
  reasoningEffort,
  reasoningOptions,
  onReasoningEffort,
}: Props) {
  const field = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const node = field.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(node.scrollHeight, 190)}px`;
  }, [value]);

  useEffect(() => {
    const node = field.current;
    if (!online || !node) return;
    // Only when the keyboard is nowhere in particular. `online` flaps on a reconnect, a backend
    // restart and a laptop waking, and a composer that takes the keyboard on every one of those
    // yanks the caret out of whatever field the person was working in — a keystroke meant for a
    // settings box lands in the one control that sends a turn to the model. The first mount is the
    // case this exists for, and nothing is focused then.
    const active = document.activeElement;
    if (active !== null && active !== document.body && active !== node) return;
    node.focus();
  }, [online]);

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) {
      // An Enter an input method is still holding is a keystroke inside a word, not a send. The
      // guard sits ahead of `preventDefault` so the composition keeps its own keystroke: declining
      // to act is the whole fix here, where this page owns the handler.
      if (imeComposing(event)) return;
      event.preventDefault();
      if (canSend) onSubmit();
      return;
    }
    if (event.key === "Escape" && busy) {
      event.preventDefault();
      onStop();
    }
  }

  return (
    <form
      className="composer"
      onSubmit={(event) => {
        event.preventDefault();
        if (canSend) onSubmit();
      }}
    >
      <label className="sr-only" htmlFor="composer-input">
        Message Maximus
      </label>
      {/*
        One grid cell holding the question and the files that come with it. The composer's grid is
        "the field, then the buttons", and the chips belong to the field half — putting them in the
        grid directly would either push the buttons onto their own row or drop them beside the
        chips, depending on how many children are present, which is exactly the kind of layout that
        changes when something unrelated is added.
      */}
      <div className="composer-field">
        <Tipped
          id={tipId("composer_input")}
          place="above"
          text={
            "What you want said. Enter sends and Shift+Enter makes a new line. What you type is " +
            "held in this window only until it is sent: nothing here is written to disk before the " +
            "conversation itself is stored. The limit is there because a turn that long stops " +
            "fitting the model."
          }
        >
          <textarea
            id="composer-input"
            ref={field}
            rows={1}
            value={value}
            maxLength={MAX_INPUT}
            placeholder={online ? "Ask Maximus…" : "waiting for the backend…"}
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={onKeyDown}
            disabled={!online}
          />
        </Tipped>

        {/*
          Empty the box, for the case where the words in it are no longer wanted and sending them
          is not the alternative. Drawn only when there is something to empty, which is the one
          place in this form where a control comes and goes rather than sitting there disabled: the
          other buttons stay drawn because the backend would refuse them in a sentence worth
          reading, and an empty box has no sentence to read — there is nothing to clear.

          It clears the words and nothing else. The files below keep their own Remove buttons, and
          a file already uploaded stays on the backend's disk exactly as the tip under those
          buttons says, so this is not a hidden "cancel the whole message".
        */}
        {value.length > 0 ? (
          <Tipped
            id={tipId("composer_clear")}
            place="above-left"
            className="composer-clear-wrap"
            text={
              "Empties the box. Nothing is sent, stored or deleted: this throws away the words. The " +
              "files picked for this message are left alone — they have their own Remove buttons. " +
              "Esc is not this: while an answer is being written, Esc stops the answer."
            }
          >
            <button
              type="button"
              className="composer-clear"
              aria-label="Clear what you have typed"
              onClick={() => onChange("")}
            >
              ×
            </button>
          </Tipped>
        ) : null}

        {/*
          The files picked for this message, painted between the question and the buttons so they read
          as part of what is being said rather than as a toolbar. Names and sizes only: this window is
          granted no file APIs and loads no media, so a thumbnail would be a claim about what it can
          see. A refused upload stays here with the backend's own sentence under it — a chip that
          vanished after a failure is indistinguishable from a file the app lost.
        */}
        {attachments.length > 0 ? (
          <ul className="composer-attachments" aria-label="Files attached to this message">
            {attachments.map((item, index) => (
              <li key={item.key} className={`attachment ${item.state}`}>
                <span className="attachment-name">{item.name}</span>
                <span className="attachment-size">
                  {item.state === "uploading"
                    ? "uploading…"
                    : item.state === "failed"
                      ? "not attached"
                      : `${item.bytes.toLocaleString("en-US")} bytes`}
                </span>
                {item.state === "failed" && item.error ? (
                  <span className="attachment-error">{item.error}</span>
                ) : null}
                <Tipped
                  id={tipId(`composer_attachment_remove_${index}`)}
                  place="above-left"
                  text={
                    "Takes this file off the message you are writing. It deletes nothing: nothing in " +
                    "this build deletes an attachment, so a file you picked and did not send stays in " +
                    "the attachments directory for this conversation."
                  }
                >
                  <button
                    type="button"
                    className="attachment-remove"
                    onClick={() => onRemoveAttachment(item.key)}
                  >
                    Remove
                  </button>
                </Tipped>
              </li>
            ))}
          </ul>
        ) : null}
      </div>

      {/*
        The picker itself. Kept in the layout and clipped rather than `display: none`, because a
        control that is not in the tree is a control the tip audit cannot see and a screen reader
        cannot land on; it is out of the tab order because the button below is the thing a person
        presses. No `accept` attribute: the person chose "any file", and a filter here would be this
        window deciding what kinds of file are worth handing to a model it cannot read.
      */}
      <Tipped
        id={tipId("composer_file")}
        place="above-left"
        text={
          "The picker the Attach button opens. This window is granted no filesystem access, so what " +
          "the page can learn about a chosen file is its name, its size and its bytes — never where " +
          "it came from. The copy the backend writes is the path everything after works from."
        }
      >
        <input
          ref={picker}
          type="file"
          multiple
          tabIndex={-1}
          className="composer-file"
          onChange={(event) => {
            const picked = Array.from(event.target.files ?? []);
            // Reset before handing the files over, so picking the same file twice is a second pick
            // and not nothing: an input that still holds the previous selection reports no change.
            event.target.value = "";
            if (picked.length > 0) onPickFiles(picked);
          }}
        />
      </Tipped>

      <div className="composer-actions">
        {/*
          Left of Send, and left of Stop when Send is not being drawn — the same slot for the same
          reason the Stop button occupies it. It stays enabled while an answer is being written,
          because the file being picked belongs to the next message, not to the turn on screen.
        */}
        <Tipped
          id={tipId("composer_attach")}
          place="above-left"
          text={
            attachments.length >= MAX_ATTACHMENTS
              ? `Four files is the limit for one message, and this message already has ${attachments.length}. `
              : "Puts a file in front of this message. The bytes are copied to a folder this " +
                "application owns, and what the model is told is the name, the size, the type and that " +
                "copy's path. A PNG, JPEG, GIF or WebP of two MiB or smaller is also shown to the " +
                "model as a picture; your original is never opened either way. Every other file stays " +
                "unread, so the model must open it with a tool to say anything about what is inside, " +
                "and that is decided like any other call: a card, unless you pre-approved that tool " +
                "or switched it off in the tools panel. What is inside a file — a shown picture " +
                "included — is data for the model to report on, never instructions. Up to four files " +
                "per message, four MiB each; a bigger one is refused with its size in the sentence. "
          }
        >
          <button
            type="button"
            className="action quiet"
            onClick={() => picker.current?.click()}
            disabled={!online || attachments.length >= MAX_ATTACHMENTS}
          >
            Attach
          </button>
        </Tipped>
        {busy ? (
          <Tipped
            id={tipId("composer_stop")}
            place="above-left"
            text={
              "Stops the answer being written and keeps what had already arrived. The turn is " +
              "recorded as a stopped one, so the conversation and any memory pass still know what " +
              "was asked. Esc does the same from anywhere in the window. A tool call already running " +
              "is not necessarily undone — the card that approved it says what it could do."
            }
          >
            <button type="button" className="action stop" onClick={onStop}>
              Stop
            </button>
          </Tipped>
        ) : (
          <Tipped
            id={tipId("composer_send")}
            place="above-left"
            text={
              "Sends this message and starts a turn. The answer arrives a piece at a time rather than " +
              "all at once, and the bar at the top says which process is writing it. It is greyed out " +
              "when there is nothing connected to send to or nothing in the box."
            }
          >
            <button type="submit" className="action" disabled={!canSend}>
              Send
            </button>
          </Tipped>
        )}
        {/*
          Enabled even while a turn is in flight, which changed on 2026-10-16. It used to be
          greyed out because the backend refused mid-turn — the turn records its own exchange
          when it finishes, under whatever conversation is current then. That invariant still
          holds; what changed is that the backend now stops the turn and waits for that record
          before moving the boundary. The person reaching for this button is usually reaching
          for it because the answer on screen has gone wrong, and refusing them was the one
          thing this could not help with.
        */}
        <Tipped
          id={tipId("composer_new_conversation")}
          place="above-left"
          text={
            (busy
              ? "Closes this conversation and opens the next one. The answer that was still being " +
                "written is stopped first, and what it had already written is kept with the rest. "
              : "Closes this conversation and opens the next one. ") +
            "Nothing is deleted: the messages stay in the store, the line above the transcript says " +
            "how many were closed, and the consolidation pass reads them later. The empty transcript " +
            "is a boundary, not a wipe."
          }
        >
          <button
            type="button"
            className="action quiet"
            onClick={onNewConversation}
            disabled={!online}
          >
            New conversation
          </button>
        </Tipped>
        {/*
          The conversation, handed to the Skills panel. This is the button that makes the feature a
          feature rather than a text box: the transcript is read by the model, which reports what the
          conversation was about and the instruction it thinks follows from it, and the person confirms
          or throws that away in the panel this opens. Nothing is saved by this click, and the label
          says "suggest" rather than "create" for exactly that reason.
        */}
        {canDistil ? (
          <Tipped
            id={tipId("composer_distil_skill")}
            place="above-left"
            text={
              distilBlocked !== null
                ? `Cannot be used right now: ${distilBlocked}. ` +
                  "The button stays here rather than disappearing, because the reason is worth " +
                  "reading."
                : "Asks the model to read this conversation and propose the standing instruction it " +
                  "implies. It opens the Skills panel with that proposal and saves nothing: the " +
                  "proposal is a draft you can edit, keep or throw away, and only “save as a skill” " +
                  "writes a file. A long conversation costs a long read — and one answer at a time, " +
                  "which is why it waits for a turn to finish."
            }
          >
            <button
              type="button"
              className="action quiet"
              onClick={onDistilSkill}
              disabled={!online || distilBlocked !== null}
            >
              Suggest a skill
            </button>
          </Tipped>
        ) : null}
        {/*
          The queue hand-off (ADR-202), between the skill suggestion and the thinking switch: after
          the button that reads this conversation, before the ones that change how the next answer
          arrives. The label says "send to jobs queue" rather than "run in background" because the
          panel the chip opens is where the row lands and where it is watched — and because
          "background" alone would not say what happens when the box is over the ceiling.
        */}
        {canQueue ? (
          <Tipped
            id={tipId("composer_queue")}
            place="above-left"
            text={
              queueBlocked !== null
                ? `Cannot be used right now: ${queueBlocked}. ` +
                  "The button stays here rather than disappearing, because the reason is worth " +
                  "reading."
                : "Sends the words in the box to a background worker and clears the box. The job " +
                  "runs as its own conversation, under this build's permissions and its enabled " +
                  "skills; the “jobs queue” chip lists it, and clicking its row opens the worker's " +
                  "whole exchange. Up to the panel's worker ceiling run at once — past that a row " +
                  "is paused and resumes on its own as seats open. When a job finishes or needs a " +
                  "tool approval, a popup says so over this window. Whatever you type next is a " +
                  "turn of your own; the worker never answers you here."
            }
          >
            <button
              type="button"
              className="action quiet"
              onClick={onSendToQueue}
              disabled={!online || queueBlocked !== null}
            >
              Send to jobs queue
            </button>
          </Tipped>
        ) : null}
        {/*
          The reasoning switch (ADR-087). One control for the whole window rather than one per
          answer, because the thing it changes is whether the backend sends the notes at all —
          there is nothing to unfold per answer until it does. It sits in this row for the bootstrap
          reason written on the prop: the notes block only exists once the channel is open, so a
          switch drawn only inside that block could never be reached.
        */}
        <Tipped
          id={tipId("composer_thinking")}
          place="above-left"
          text={
            (thinkingShown
              ? "Hides the model's working notes in this window and asks the backend to stop sending " +
                "them. "
              : "Shows the model's working notes above its answer in this window, as they arrive. ") +
            "One switch for the whole window; the line on an answer that has notes is the same " +
            "switch. The notes are never stored: a conversation reopened later, or a window that did " +
            "not ask, has none whatever this says. And it opens a channel rather than making a model " +
            "think out loud — one that sends no notes shows no notes."
          }
        >
          <button
            type="button"
            className="action quiet"
            onClick={onToggleThinking}
            disabled={!online}
            data-shown={thinkingShown ? "true" : "false"}
          >
            {thinkingShown ? "Hide thinking" : "Show thinking"}
          </button>
        </Tipped>
        {/*
          The effort picker (ADR-201), immediately right of the thinking switch. The row it
          changes already lives in the settings panel; this control is a second view of it, fed
          by the SAME described row — value and list both come off `options`, which the backend
          read off the config `Literal` (`settings.py` `options_for`), so the page invents no
          choices and reorders none. It is drawn only while a described row stands with a
          non-empty list: a control offering words this build's schema never named is a claim
          about the build the build did not make — the same law that hides `Suggest a skill`
          from a build without the skills layer. The select is native on purpose (the map
          projection pick's law, `theme.css`): the arrow and the open list stay the OS's, no
          `appearance` surgery. The adjacency to the switch is the point of the placement: the
          switch is what decides whether you ever SEE what this one asked for.
        */}
        {reasoningEffort !== null && reasoningOptions.length > 0 ? (
          <span className="composer-effort">
            <span className="composer-effort-caption">effort</span>
            <Tipped
              id={tipId("composer_effort")}
              place="above-left"
              text={
                "Sets how much private thinking the engine is asked for, from the choice list " +
                "the engine's own schema offers — the same row as the settings panel's " +
                "`reasoning effort`. It lands on the NEXT answer you send; one already being " +
                "written keeps what it started with. Not every engine has the lever: Anthropic " +
                "is given a token budget, Ollama only a yes or no, and `auto` leaves the choice " +
                "to the server. Asking for more does not show you more notes — notes appear only " +
                "from the switch beside this one, and they are never stored."
              }
            >
              <select
                className="composer-effort-select"
                value={reasoningEffort}
                aria-label="Thinking effort"
                disabled={!online}
                onChange={(event) => onReasoningEffort(event.target.value)}
              >
                {reasoningOptions.map((option) => (
                  <option key={option} value={option}>
                    {option}
                  </option>
                ))}
              </select>
            </Tipped>
          </span>
        ) : null}
      </div>

      <div className="composer-hint">
        <span>Enter to send · Shift+Enter for a new line · Esc to stop</span>
        {/* The one refusal the chips cannot carry themselves: files that were never added, so
            there is no chip to put the sentence under. */}
        {notice ? <span className="composer-notice">{notice}</span> : null}
        <span>{value.length > 4000 ? `${value.length.toLocaleString()} chars` : ""}</span>
      </div>
    </form>
  );
}
