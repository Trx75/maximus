import { useEffect, useRef, useState } from "react";
import type { SkillDefinition, SkillSearchResult } from "../lib/protocol";
import type { SkillsView } from "../state/reducer";
import { Tipped, tipId } from "./InfoTip";

/**
 * What the create form holds, and what it sends.
 *
 * The form keeps text; the command takes the trimmed thing. `summary`, `source` and `conversation_id`
 * are only ever set by the confirmation step below — a skill typed in here is the person's own words,
 * with no model between the box and the file.
 */
export interface SkillDraft {
  name: string;
  prompt: string;
}

export interface SkillCreate {
  name: string;
  prompt: string;
  summary?: string;
  source?: "manual" | "conversation";
  conversation_id?: string;
}

/**
 * What the edit form sends: the id, and only the fields that actually changed.
 *
 * A patch rather than a rewrite, for the reason every other patch here has one — the backend reads an
 * absent field as "leave it alone", so a window that has been open since this morning cannot undo an
 * edit a window that was just opened made. `enabled` is the activate/deactivate control and travels
 * alone.
 */
export interface SkillPatch {
  skill_id: string;
  name?: string;
  prompt?: string;
  summary?: string;
  enabled?: boolean;
}

/**
 * What the confirmation step holds: **only the fields this window has changed**, keyed to the
 * proposal they were made against.
 *
 * Held by the window and not by this panel, because the proposal itself is window state: the
 * drawer is unmounted the moment it closes, and a person who steps out of it to read the
 * conversation a draft was distilled from comes back to the same draft with their own words
 * still in the boxes. Keeping them here instead would quietly reset the boxes on a close that
 * the bubble over the close button says changes nothing. The id travels with the edits so that
 * a second proposal cannot inherit the corrections made to the first one.
 */
export interface ProposalEdits {
  id: string;
  name: string;
  prompt: string;
  summary: string;
}

interface Props {
  /**
   * Null when this build has no skills layer at all — a different sentence from `state: "off"`,
   * which means the layer exists and `[skills].enabled` is keeping every skill out of every turn.
   * See `deriveSkills`.
   */
  skills: SkillsView | null;
  online: boolean;
  onCreate: (skill: SkillCreate) => void;
  onUpdate: (patch: SkillPatch) => void;
  onDelete: (skillId: string) => void;
  /** Ask the model what skill this conversation suggests. Answers with a proposal, never a skill. */
  onDistil: (note: string) => void;
  /**
   * Drop the proposal this window is holding. Used by Discard, and by Confirm — which sends the text
   * through `onCreate` first, so the order of the two calls is the whole difference between them.
   */
  onDiscardProposal: () => void;
  /**
   * The corrections typed into the proposal on screen, or null when nothing has been typed.
   * Window state, for the reason given on `ProposalEdits`; this panel never keeps its own copy.
   */
  proposalEdits: ProposalEdits | null;
  /** Replaces them. Null means "back to what the model wrote". */
  onProposalEdits: (next: ProposalEdits | null) => void;
  /**
   * Records that the draft on screen has been sent off as a skill.
   *
   * The create itself goes out through `onCreate`; this is the page's own note that it is waiting
   * for the write to land, which is what keeps the draft — with the person's edits in it — on screen
   * until a `skills.state` proves the skill exists, or a `skills.rejected` sends it back for fixing.
   */
  onSaveProposal: () => void;
  /**
   * Ask the public index for skills matching these words (ADR-093).
   *
   * Answers with a page of results and installs nothing. A result is a line on somebody's index, not
   * a file on this machine, and the install is a separate press on the row it names.
   */
  onSearch: (query: string, owner: string) => void;
  /**
   * Fetch one of those results into the skills directory, **switched off**.
   *
   * The pair is the result's own `source` and `name` unchanged, because they are the two arguments the
   * fetch is made of: what the row shows is what gets asked for, with nothing rewritten on the way.
   */
  onInstall: (source: string, skill: string) => void;
  /**
   * Re-fetch a downloaded skill from the repository already recorded for it (ADR-093).
   *
   * Not the same act as `onUpdate`, which sends the person's own edited text: this one replaces that
   * text with somebody else's newer one, and the backend switches the skill off when it does.
   */
  onUpdateSource: (skillId: string) => void;
  /** Forget the results this window is holding. No command: nothing was written anywhere. */
  onDismissSearch: () => void;
  onRefresh: () => void;
  onDismissNotice: () => void;
  onClose: () => void;
}

/**
 * `SKILL_NAME_MAX` in `events.py`, mirrored for a hint and for a disabled button rather than as a
 * second authority. The command model still refuses what this lets through; this only says so before
 * the round trip.
 *
 * **There is no mirrored prompt limit** (ADR-094). The instruction text has no bound on either side:
 * a skill that is longer than the block budget is not a skill this app refuses to keep, it is a skill
 * that gets left out of the block whole and counted, in words the row itself says.
 */
const NAME_LIMIT = 80;
/** `[skills].distill_note_max` on the command model — the steer, not the transcript. */
const NOTE_LIMIT = 500;
/**
 * `SkillSearchCommand`'s own bounds (query 1..120, owner ..60 in `events.py`), mirrored for the two
 * boxes' `maxLength`. The MCP search box keeps the same rule for the same reason: a phrase the command
 * model refuses is answered with `command.failed` and never with a `skills.search`, so the "searching"
 * this press lit would sit lit over an answer that already came and went.
 */
const QUERY_LIMIT = 120;
const OWNER_LIMIT = 60;

/**
 * The skills this machine holds, which of them reach a turn, and what the model thinks this
 * conversation suggests.
 *
 * Five rules this panel is built to keep:
 *
 * * **Nothing is applied locally.** Every control sends a command and waits for the `skills.state`
 *   frame that answers it, so a row never shows a skill the backend did not write. The files are the
 *   record, and the panel is a view of them — which is also why "refresh" is here: a file added in an
 *   editor is real, and this is the button that admits it.
 * * **A skill is an instruction, never a permission.** Nothing in this panel touches tools or
 *   approvals, and the note says so, because "activated" is a word that invites the opposite reading.
 * * **A proposal is a question.** The distil button spends one model call and writes nothing. What
 *   arrives is text the person can edit before confirming, and confirming sends that text back as an
 *   ordinary create — so what was approved and what is saved are the same bytes. Nothing is held
 *   server-side, which is why closing this window drops it.
 * * **Deleting is two clicks, and names the file.** The file *is* the record, so there is no hidden
 *   "deactivate instead" waiting behind the button.
 * * **A download is not an activation** (ADR-093). The index lists other people's repositories;
 *   pressing install fetches one and files it **switched off**, with its whole text on the row so it
 *   can be read before anything runs it, and with whose repository it came from printed next to the
 *   name. Searching, reading and activating are three separate presses here, and no control on this
 *   panel does two of them — which is also why an update that changes the text switches the skill back
 *   off: the words on disk are no longer the words that were read.
 */
export function SkillsPanel({
  skills,
  online,
  onCreate,
  onUpdate,
  onDelete,
  onDistil,
  onDiscardProposal,
  onSaveProposal,
  proposalEdits,
  onProposalEdits,
  onSearch,
  onInstall,
  onUpdateSource,
  onDismissSearch,
  onRefresh,
  onDismissNotice,
  onClose,
}: Props) {
  const [draft, setDraft] = useState<SkillDraft>(emptyDraft);
  /** Null means the form is writing a new skill; an id means it is editing that one. */
  const [editingId, setEditingId] = useState<string | null>(null);
  const [armed, setArmed] = useState<string | null>(null);
  /**
   * The last values this form sent, and for which skill. The frame that answers our own send must not
   * look like somebody else's edit and wipe what the person is typing — the same discipline
   * `JobsPanel` keeps with its `sent` ref.
   */
  const sent = useRef<{ id: string | null; draft: SkillDraft }>({ id: null, draft: emptyDraft() });

  /**
   * The steer typed next to the distil button. The "I asked" flag is not here: it is
   * `skillsDistilling` in the reducer, set by the same call that sends the command, so the chat
   * button that opens this panel mid-read and the button in this panel show the same thing.
   */
  const [note, setNote] = useState("");
  /**
   * The two boxes of the index search (ADR-093). Kept here rather than in the reducer, and kept
   * between searches, because they are a phrase being refined: the usual next move after "nothing
   * matched" is one word less, and a box that empties itself on every answer makes that a retyping
   * job. The *results* are the reducer's, since the answer arrives on a socket.
   */
  const [query, setQuery] = useState("");
  const [owner, setOwner] = useState("");
  const proposalId = skills?.proposal?.proposal_id ?? null;

  /*
   * The proposal's text is deliberately not copied into state on mount, and neither are the
   * edits (they arrive as a prop). The boxes read `edits ?? proposal`, so the model's own words
   * are on screen in the first paint rather than one effect after it — which matters because the
   * whole point of this step is that a person can read those words before deciding. It also means
   * a Confirm pressed before anything is typed saves exactly what the model wrote, and not an
   * empty skill.
   */

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // A field being edited swallows Escape to abandon the edit; only an Escape that reaches the
      // panel itself closes it. Same rule as the settings, server and job drawers. The proposal step
      // has to be named as well as the forms: its boxes are bare, because confirming it is a button
      // that reads three boxes rather than a submit, so a selector that only matched `<form>` would
      // let Escape in the middle of rewriting a draft close the panel out from under the person.
      const target = event.target;
      const inField =
        target instanceof HTMLElement &&
        target.closest(".skills form, .skills .skill-proposal") !== null;
      if (event.key === "Escape" && !inField) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const editing =
    editingId === null ? null : (skills?.skills.find((skill) => skill.id === editingId) ?? null);
  const editedUpdatedAt = editing?.updated_at ?? "";

  useEffect(() => {
    if (editingId === null) return;
    if (editing === null) {
      // The skill is gone — deleted here, or its file removed in an editor. A form still holding its
      // text would be offering to re-create the thing the person just removed.
      setEditingId(null);
      setDraft(emptyDraft());
      setArmed(null);
      return;
    }
    if (sent.current.id === editingId && sameDraft(sent.current.draft, draftFrom(editing))) return;
    setDraft(draftFrom(editing));
  }, [editingId, editing, editedUpdatedAt]);

  if (skills === null) {
    return (
      <aside className="skills" role="dialog" aria-label="Skills">
        <header>
          <h2>Skills</h2>
          <Tipped
            id={tipId("skills_close")}
            place="below-left"
            text={
              "Closes this panel. Nothing is changed by closing it: this build has no skills layer to " +
              "read or write. Escape does the same from anywhere — there is no box to type in."
            }
          >
            <button type="button" onClick={onClose}>
              close
            </button>
          </Tipped>
        </header>
        <p className="skills-note">
          This build has no skills layer — the skills directory could not be opened, so nothing is
          injected into a turn and there is nothing to write. That is a different case from having
          skills and keeping them switched off, which this panel shows as switches.
        </p>
      </aside>
    );
  }

  const activated = skills.counts.enabled;

  function submit() {
    const trimmed: SkillDraft = { name: draft.name.trim(), prompt: draft.prompt.trim() };
    if (editingId === null) {
      if (trimmed.name === "" || trimmed.prompt === "") return;
      sent.current = { id: null, draft: trimmed };
      onCreate(trimmed);
      setDraft(emptyDraft());
      setArmed(null);
      return;
    }
    const row = skills?.skills.find((skill) => skill.id === editingId);
    if (row === undefined) return;
    const before = draftFrom(row);
    const patch: SkillPatch = { skill_id: editingId };
    if (trimmed.name !== before.name) patch.name = trimmed.name;
    if (trimmed.prompt !== before.prompt) patch.prompt = trimmed.prompt;
    if (Object.keys(patch).length === 1) return;
    sent.current = { id: editingId, draft: trimmed };
    onUpdate(patch);
  }

  function startEdit(skill: SkillDefinition) {
    setEditingId(skill.id);
    setDraft(draftFrom(skill));
    sent.current = { id: skill.id, draft: draftFrom(skill) };
    setArmed(null);
  }

  function stopEdit() {
    setEditingId(null);
    setDraft(emptyDraft());
    sent.current = { id: null, draft: emptyDraft() };
  }

  const dirty =
    editing === null
      ? true
      : !sameDraft(
          { name: draft.name.trim(), prompt: draft.prompt.trim() },
          draftFrom(editing),
        );
  const canSubmit =
    online &&
    dirty &&
    draft.name.trim() !== "" &&
    draft.name.trim().length <= NAME_LIMIT &&
    draft.prompt.trim() !== "";

  const proposal = skills.proposal;
  const edits = proposalEdits !== null && proposalEdits.id === proposalId ? proposalEdits : null;
  const proposalName = edits?.name ?? proposal?.name ?? "";
  const proposalPrompt = edits?.prompt ?? proposal?.prompt ?? "";
  const proposalSummary = edits?.summary ?? proposal?.summary ?? "";
  const canConfirm =
    online &&
    proposal !== null &&
    // One create per draft. The draft is still on screen while the first one is being written, so
    // without this the button would offer a second write of the same text in the same second.
    !skills.savingProposal &&
    proposalName.trim() !== "" &&
    proposalPrompt.trim() !== "";
  /**
   * Whether the boxes now hold something other than what the model wrote. Worth saying, because the
   * thing being confirmed is text and the person may have changed it since reading it: what gets saved
   * is what is in the boxes, and this is the panel admitting which of the two they are.
   */
  const proposalEdited =
    edits !== null &&
    proposal !== null &&
    (edits.name !== proposal.name || edits.prompt !== proposal.prompt || edits.summary !== proposal.summary);

  return (
    <aside className="skills" role="dialog" aria-label="Skills">
      <header>
        <h2>Skills</h2>
        <Tipped
          id={tipId("skills_close")}
          place="below-left"
          text={
            "Closes this panel. Nothing is changed by closing it, and that includes a proposal: it is " +
            "held in this window and never sent anywhere, so it is still there — with any words you " +
            "typed — the next time the panel opens; its own “throw it away” button is what drops it. " +
            "A proposal is only ever text until you press save. Escape closes the panel from anywhere " +
            "except a box being typed in."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      <p className="skills-state" data-state={skills.state}>
        {skills.state === "off"
          ? "skills are switched off for this build ([skills].enabled = false)"
          : skills.state === "empty"
            ? "no skill written yet"
            : skills.state === "silent"
              ? `${skills.counts.skills} skill(s) written, none activated`
              : `${activated} skill(s) activated, ${skills.injected} reaching the model`}
      </p>

      {/*
        The rules as the backend reported them, drawn even when they are the defaults. These are the
        numbers that decide whether an activated skill actually reaches a turn: a skill can be
        switched on, in a build that injects skills, and still be left out because the block is cut at
        `max_context_chars`. Nothing on this screen could say that without the counts travelling.
      */}
      <div className="skills-rules">
        <Tipped
          id={tipId("skills_rule_enabled")}
          text={
            "Whether skills were allowed into a turn when this process started. A skill switched on in " +
            "this list still reaches nothing while the layer itself is off. Switching it is a settings " +
            "change and needs a restart: the block is built per turn from state the process already " +
            "holds."
          }
        >
          <span className="chip" data-effect={skills.enabled ? "read-only" : "destructive"}>
            {skills.enabled ? "injection armed at launch" : "injection off in config"}
          </span>
        </Tipped>
        <Tipped
          id={tipId("skills_rule_fit")}
          text={
            "How much of the activated set the block can carry. Skills are added in the order they were " +
            "written and cut off whole when the character budget runs out, so an activated skill can be " +
            "left out of every turn with nothing wrong with it. The panel does not name which one was " +
            "dropped: that would mean re-doing the backend's arithmetic here, and a guess can be wrong " +
            "with nothing on screen noticing."
          }
        >
          <span className="chip" data-effect={skills.omitted > 0 ? "unclassified" : "read-only"}>
            {skills.omitted > 0
              ? `${skills.injected} of ${activated} fit ${skills.maxContextChars} chars`
              : `all ${activated} fit ${skills.maxContextChars} chars`}
          </span>
        </Tipped>
        <Tipped
          id={tipId("skills_rule_source")}
          text={
            "How many of the skills were read out of a conversation by the model, fetched from the " +
            "public index, and typed here by you. The three are worth telling apart: a skill the model " +
            "wrote is a reading of what was said, a skill from the index is somebody else's " +
            "instructions. Afterwards all three are ordinary files, editable either way — and each " +
            "downloaded row names the repository it came from, the thing to look at before activating."
          }
        >
          <span className="chip">
            {skills.counts.from_conversation} from a conversation, {skills.counts.downloaded} downloaded,{" "}
            {skills.counts.skills - skills.counts.from_conversation - skills.counts.downloaded} typed in
          </span>
        </Tipped>
      </div>

      <p className="skills-note">
        An activated skill is added to the next turn as its own instruction block, above the memories,
        and cut off whole when it does not fit the block — a prompt is never sent half. A skill is an
        instruction about <i>how</i> to answer: it grants no tool, no permission and no approval, and
        the block says so to the model in the same message.
      </p>

      {/*
        Where the files are, because the promise of this feature is that they are files. The path is
        the one this process resolved, printed rather than assumed: `[skills].dir` is relative to the
        data directory, and a panel that guessed would point at a directory that does not exist.
      */}
      <p className="skills-note">
        One file per skill, in <code>{skills.dir}</code> — you can add, edit or remove them there, and
        refresh picks the change up without a restart.
        {skills.truncated ? " The list below is a page, not all of them; the counts are the totals." : ""}
      </p>

      {/*
        A file this build could not read is named here, with the backend's reason. This is the case
        where an empty list would be a lie: the skill is sitting in the directory, and a panel that
        said "no skills" would send someone looking for a bug in the loader instead of at the typo in
        their own file.
      */}
      {skills.problems.length > 0 ? (
        <div className="skills-problems" role="alert">
          <b>{skills.problems.length} file(s) this build could not read:</b>
          <ul>
            {skills.problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {/* A refusal — a prompt the backend would not accept, a distillation it refused — sits next to
          the control that made it, not in a banner over the conversation. */}
      {skills.notice ? (
        <p className="skills-problem">
          <span>
            <b>not changed</b> — {skills.notice.reason}
            {skills.notice.fields.length > 0 ? ` (${skills.notice.fields.join(", ")})` : ""}
          </span>
          <Tipped
            id={tipId("skills_notice_dismiss")}
            place="below-left"
            text={
              "Clears the line and undoes nothing: a refusal wrote nothing in the first place. The " +
              "fields it names are the ones the backend would not accept; the form keeps whatever you " +
              "typed, so the usual next move is to fix that field and press the button again."
            }
          >
            <button type="button" onClick={onDismissNotice}>
              dismiss
            </button>
          </Tipped>
        </p>
      ) : null}

      <div className="skills-actions">
        <Tipped
          id={tipId("skills_refresh")}
          place="below-left"
          text={
            "Reads the skills directory again and repaints from what is on disk. The files are the " +
            "record: a skill added, edited or removed in an editor is real the moment this reads it, " +
            "with no restart and no import. Also the button to press once a file the loader could not " +
            "read has been fixed."
          }
        >
          <button type="button" disabled={!online} onClick={onRefresh}>
            refresh
          </button>
        </Tipped>
      </div>

      {/*
        The conversation → skill step. The transcript is read by the model, not by this page: what
        comes back is a proposal with the model's own one-line reading of what the conversation was
        about, and the note says how much of the conversation the call actually looked at. Nothing is
        written by this button.
      */}
      <form
        className="skill-distil"
        onSubmit={(event) => {
          event.preventDefault();
          if (!online || skills.distilling) return;
          onDistil(note.trim());
        }}
      >
        <h3>From this conversation</h3>
        <label>
          <span>what to look for — optional, in your own words</span>
          <Tipped
            id={tipId("skill_distil_note")}
            text={
              "Optional, and it steers the reading rather than feeding it: the conversation is already " +
              "there, this sentence says what to look for in it. Left blank, the model decides on its " +
              "own. It is not the skill's prompt and is not saved with the result — it is shown back to " +
              "you on the proposal, and then it is gone. " +
              `${NOTE_LIMIT} characters, and the box stops typing past that.`
            }
          >
            {/* E2 (2026-11-12 audit): the labels on this panel wrap their controls for layout AND
                hold the bubble — the whole sentence would be the accessible name. Every
                label-wrapped control now names itself (see `labelStainedControls`, pinned). */}
            <input
              type="text"
              aria-label="what to look for — optional, in your own words"
              value={note}
              maxLength={NOTE_LIMIT}
              placeholder="a rule about how diffs get reviewed"
              disabled={!online}
              onChange={(event) => setNote(event.target.value)}
            />
          </Tipped>
        </label>
        <Tipped
          id={tipId("skill_distil_submit")}
          text={
            "Spends one model call over the conversation this process is holding, and writes nothing — " +
            "this button cannot put anything into your turns. What comes back is a proposal you can " +
            "rewrite word for word, and pressing it twice costs two calls and leaves one proposal. It " +
            "waits its turn behind a reply that is still being written, and is refused rather than " +
            "queued if the assistant is answering right now."
          }
        >
          <button type="submit" disabled={!online || skills.distilling}>
            {skills.distilling
              ? "reading the conversation…"
              : "ask what skill this conversation suggests"}
          </button>
        </Tipped>
        <p className="skill-hint">
          One model call over the conversation this process is holding, and it writes nothing. The
          answer arrives below for you to read, edit and confirm or throw away. It waits its turn
          behind a reply that is still being written, and is refused rather than queued if the
          assistant is answering right now.
        </p>
      </form>

      {/*
        The confirmation step. Every field is a control, because the thing being confirmed is text and
        the person may want different words: what gets saved is what is in these boxes when Confirm is
        pressed, not what the model first wrote.
      */}
      {proposal === null ? null : (
        <section className="skill-proposal" aria-label="Proposed skill">
          <h3>Proposed skill — not saved yet</h3>
          <p className="skill-hint">
            {proposal.summary || "The model gave no one-line reading of the conversation."}
          </p>
          <div className="skill-proposal-meta">
            <span className="chip">{proposal.model || "model not named"}</span>
            <span className="chip">{proposal.note || "no note given"}</span>
            <span className="chip">
              from conversation {proposal.conversation_id || "unknown"}
            </span>
            {proposalEdited ? (
              <Tipped
                id={tipId("skill_proposal_edited")}
                text={
                  "The boxes no longer hold the model's own words: what gets saved is what is in the " +
                  "boxes when you press save, not what first arrived. A proposal you have rewritten is " +
                  "a skill you wrote."
                }
              >
                <span className="chip">edited here</span>
              </Tipped>
            ) : null}
          </div>
          <label>
            <span>name</span>
            <Tipped
              id={tipId("skill_proposal_name")}
              text={
                "The name the file is filed under and the name the list shows. Change it freely — the " +
                "model's choice is a suggestion. It is not a permission, and nothing about how the " +
                "skill behaves depends on it. " +
                `${NAME_LIMIT} characters, and the box stops typing past that.`
              }
            >
              <input
                type="text"
                aria-label="name"
                value={proposalName}
                maxLength={NAME_LIMIT}
                disabled={!online}
                onChange={(event) =>
                  onProposalEdits({
                    id: proposalId ?? "",
                    name: event.target.value,
                    prompt: proposalPrompt,
                    summary: proposalSummary,
                  })
                }
              />
            </Tipped>
          </label>
          <label>
            <span>the instruction it would add to future turns</span>
            <Tipped
              id={tipId("skill_proposal_prompt")}
              text={
                "The text that will be added to future turns, exactly as it stands in this box. Rewrite " +
                "it until it says what you actually want: the model's draft is only a reading of one " +
                "conversation. It grants no tool and no permission — it is a sentence about how to " +
                "answer, and the model is told as much in the same message."
              }
            >
              <textarea
                aria-label="the instruction it would add to future turns"
                value={proposalPrompt}
                rows={5}
                disabled={!online}
                onChange={(event) =>
                  onProposalEdits({
                    id: proposalId ?? "",
                    name: proposalName,
                    prompt: event.target.value,
                    summary: proposalSummary,
                  })
                }
              />
            </Tipped>
          </label>
          <label>
            <span>what it is for — one line, shown in the list</span>
            <Tipped
              id={tipId("skill_proposal_summary")}
              text={
                "The model's one-line reading of the conversation, kept as a note beside the skill. It " +
                "is not sent to the model and changes nothing about how the skill behaves — it is there " +
                "so the list can be read at a glance. Empty means the model gave none. The line is " +
                "capped at 300 characters, and the box stops typing past that."
              }
            >
              <input
                type="text"
                aria-label="what it is for — one line, shown in the list"
                value={proposalSummary}
                maxLength={300}
                disabled={!online}
                onChange={(event) =>
                  onProposalEdits({
                    id: proposalId ?? "",
                    name: proposalName,
                    prompt: proposalPrompt,
                    summary: event.target.value,
                  })
                }
              />
            </Tipped>
          </label>
          <div className="skill-proposal-actions">
            <Tipped
              id={tipId("skill_proposal_save")}
              text={
                "Writes what is in these boxes as a skill — the text you are looking at, byte for byte, " +
                "nothing re-read or rewritten on the way — and only then drops the proposal. If it is " +
                "refused, the proposal stays where it can be fixed. The new skill starts activated, and " +
                "the fit count at the top says whether it reaches a turn."
              }
            >
              <button
                type="button"
                disabled={!canConfirm}
                onClick={() => {
                  if (!canConfirm || proposal === null) return;
                  // The order is the whole of the confirmation: the text in these boxes goes out as an
                  // ordinary `skill.create`, and the draft is only dropped when the snapshot that
                  // answers it says the skill exists. A refusal leaves the boxes exactly as they were,
                  // because the thing being fixed is the text in them.
                  onSaveProposal();
                  onCreate({
                    name: proposalName.trim(),
                    prompt: proposalPrompt.trim(),
                    summary: proposalSummary.trim(),
                    source: "conversation",
                    conversation_id: proposal.conversation_id,
                  });
                }}
              >
                save as a skill
              </button>
            </Tipped>
            <Tipped
              id={tipId("skill_proposal_discard")}
              place="below-left"
              text={
                "Drops the proposal and deletes nothing: nothing was ever written, and the conversation " +
                "it was read from is untouched. Lost with it are the model's draft and any edits you " +
                "typed. Asking again costs one more model call, so a draft worth keeping is worth " +
                "copying out before this."
              }
            >
              <button type="button" disabled={!online} onClick={onDiscardProposal}>
                throw it away
              </button>
            </Tipped>
          </div>
        </section>
      )}

      {/*
        The index step (ADR-093). Everything reachable from here is somebody else's instructions, so the
        copy says what the press does and — more to the point — what it does not: the search runs a
        program on this machine against a remote index and writes nothing at all, and the fetch it makes
        possible files a skill **switched off**. Measured 2026-10-25 against the live index: three phrases
        answered in 0.9 to 1.1 s each, twenty rows apiece, ordered by how many people installed a skill
        rather than by how well it matches — which is why the counts line says so out loud and the rows
        are not drawn as recommendations.
      */}
      {skills.canDownload ? (
        <form
          className="skill-search"
          onSubmit={(event) => {
            event.preventDefault();
            if (!online || skills.searching || query.trim() === "") return;
            onSearch(query.trim(), owner.trim());
          }}
        >
          <div className="skill-search-head">
            <h3>From the skill index</h3>
            <Tipped
              id={tipId("skill_search_fetcher")}
              place="below-left"
              text={
                "Which program this backend will run to ask the index, and where it found it: a bundle " +
                "carries the fetcher next to its own node, a checkout finds one in node_modules, and a " +
                "machine with neither gets no search box at all. It is chosen once, when the process " +
                "starts; nothing is downloaded to make the search work."
              }
            >
              <span className="chip">{skills.fetcher}</span>
            </Tipped>
          </div>
          <label>
            <span>keyword</span>
            <Tipped
              id={tipId("skill_search_query")}
              text={
                "Words to look for in the names skills are published under. The index answers at most " +
                "twenty rows ordered by installs, so the first row is the most-installed match, not the " +
                "closest one — a narrower phrase is how you get the closest. Nothing is sent until you " +
                "press search: no file on this machine is read to make the word. A phrase is " +
                `capped at ${QUERY_LIMIT} characters, and the box stops typing past that.`
              }
            >
              <input
                type="text"
                aria-label="keyword"
                value={query}
                maxLength={QUERY_LIMIT}
                placeholder="review a pull request"
                disabled={!online || skills.searching}
                onChange={(event) => setQuery(event.target.value)}
              />
            </Tipped>
          </label>
          <label>
            <span>publisher — optional</span>
            <Tipped
              id={tipId("skill_search_owner")}
              text={
                "Narrows the page to one publisher — the part of the name in the results before the " +
                "slash; whose repository a skill comes out of is the thing that changes what a person " +
                "decides. Left blank, the whole index is searched. A word starting with a dash is " +
                "refused before anything runs, because this word becomes an argument to a program. " +
                "A publisher word is " +
                `capped at ${OWNER_LIMIT} characters, and the box stops typing past that.`
              }
            >
              <input
                type="text"
                aria-label="publisher — optional"
                value={owner}
                maxLength={OWNER_LIMIT}
                placeholder="microsoft"
                disabled={!online || skills.searching}
                onChange={(event) => setOwner(event.target.value)}
              />
            </Tipped>
          </label>
          <div className="skill-search-actions">
            <Tipped
              id={tipId("skill_search_submit")}
              text={
                "Asks the index for the phrase and writes nothing: every row it answers with is a thing " +
                "this machine does not have until you press that row's own install. Greyed while a " +
                "search is already running, because the fetcher answers one at a time and a second " +
                "search would be refused rather than queued. A phrase longer than the " +
                `${QUERY_LIMIT} characters the command accepts is not sent at all, which is why the box ` +
                "stops there."
              }
            >
              <button type="submit" disabled={!online || skills.searching || query.trim() === ""}>
                {skills.searching ? "asking the index…" : "search"}
              </button>
            </Tipped>
            {skills.search === null ? null : (
              <Tipped
                id={tipId("skill_search_clear")}
                place="below-left"
                text={
                  "Clears the list off this panel and changes nothing anywhere: the results were never " +
                  "written to disk — they are this window's own copy of one answer from the index, and " +
                  "searching again replaces them. Nothing here is remembered across a reconnect."
                }
              >
                <button type="button" onClick={onDismissSearch}>
                  hide the results
                </button>
              </Tipped>
            )}
          </div>
          <p className="skill-hint">
            Searches a public index of skills other people have published. It downloads nothing, installs
            nothing and writes nothing: what comes back is a list, and every row on it has to be fetched
            on its own and read here before it can do anything at all.
          </p>
        </form>
      ) : (
        <p className="skills-note">
          {/*
            The panel keeps working with no fetcher: the list, the switches and the write form are all
            still this machine's own files. What is missing is only the ability to ask somebody else for
            a skill, and the sentence the backend wrote at launch says which half of that is missing — no
            fetcher, or no node runtime to run it with.
          */}
          No skill fetcher on this machine, so there is nothing to search: {skills.fetcher}. Everything
          else on this panel still works — skills are files, and you can write them here or in{" "}
          <code>{skills.dir}</code>.
        </p>
      )}

      {skills.search === null ? null : (
        <section className="skill-results" aria-label="Skill index results">
          <h3>
            {skills.search.results.length} result{skills.search.results.length === 1 ? "" : "s"} for “
            {skills.search.query}”
            {skills.search.owner === "" ? "" : ` from ${skills.search.owner}`}
          </h3>
          <p className="skill-results-meta">
            {skills.search.at} <i>UTC</i> · ordered by how many people installed each one
            {skills.search.truncated ? " · a full page, so not the whole list" : ""}
          </p>
          {skills.search.note === "" ? null : (
            <p className="skill-results-note">{skills.search.note}</p>
          )}
          <ul className="skill-result-list">
            {skills.search.results.map((hit) => (
              <ResultRow
                key={`${hit.source}@${hit.name}`}
                hit={hit}
                online={online}
                busy={skills.fetching !== null}
                fetching={skills.fetching === `${hit.source}@${hit.name}`}
                here={skills.skills.some(
                  (skill) =>
                    skill.source === "downloaded" &&
                    skill.origin === hit.source &&
                    skill.upstream === hit.name,
                )}
                onInstall={() => onInstall(hit.source, hit.name)}
              />
            ))}
          </ul>
        </section>
      )}

      {skills.skills.length > 0 ? (
        <section className="skills-section">
          <h3>Skills</h3>
          <ul className="skill-list">
            {skills.skills.map((skill) => (
              <SkillRow
                key={skill.id}
                skill={skill}
                online={online}
                armed={armed === skill.id}
                editing={editingId === skill.id}
                busy={skills.fetching !== null}
                fetching={skills.fetching === skill.id}
                onArm={(id) => setArmed(armed === id ? null : id)}
                onDisarm={() => setArmed(null)}
                onToggle={(enabled) => onUpdate({ skill_id: skill.id, enabled })}
                onEdit={() => startEdit(skill)}
                onDelete={() => {
                  onDelete(skill.id);
                  if (editingId === skill.id) stopEdit();
                  setArmed(null);
                }}
                onUpdateSource={() => onUpdateSource(skill.id)}
              />
            ))}
          </ul>
        </section>
      ) : null}

      <form
        className="skill-form"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <h3>{editing === null ? "Write a skill" : `Edit “${editing.name}”`}</h3>
        <p className="skill-hint">
          A skill is a name and one instruction. What you type here goes to the file as it stands — no
          model reads it, rewrites it or decides what it means. It is added to every later turn while
          it is activated, and it changes nothing about a turn already in flight.
        </p>

        <label>
          <span>name</span>
          <Tipped
            id={tipId("skill_form_name")}
            place="above"
            text={
              "What the file is called and what the list shows, so choose a name that still means " +
              "something in six months. It is not a permission, and nothing about how the skill behaves " +
              "depends on it. Renaming an existing skill is allowed and leaves the history alone — the " +
              "id in the file name does not change. " +
              `${NAME_LIMIT} characters, and the box stops typing past that.`
            }
          >
            <input
              type="text"
              aria-label="name"
              value={draft.name}
              maxLength={NAME_LIMIT}
              placeholder="review before merging"
              disabled={!online}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
            />
          </Tipped>
        </label>

        <label>
          <span>the instruction</span>
          <Tipped
            id={tipId("skill_form_prompt")}
            place="above"
            text={
              "The sentence added to every later turn while the skill is activated, written to the file " +
              "exactly as typed — no model reads it, improves it or decides what it means. Write it as " +
              "an instruction about how to answer, not as a task: it is re-read on every turn, so one " +
              "specific to today will still be applied tomorrow. It grants no tool and no permission."
            }
          >
            <textarea
              aria-label="the instruction"
              value={draft.prompt}
              rows={5}
              placeholder="Before summarising a change, read the diff and list what it touches."
              disabled={!online}
              onChange={(event) => setDraft({ ...draft, prompt: event.target.value })}
            />
          </Tipped>
        </label>

        <div className="skill-form-actions">
          <Tipped
            id={tipId("skill_form_submit")}
            place="above-left"
            text={
              (editing === null
                ? "Writes the file and puts the skill in the list, activated, taking effect from the " +
                  "next turn — not the one in flight. "
                : "Sends only the fields you actually changed, and the row is repainted from what the " +
                  "process reports, not from what was typed. "
              ) +
              "It stays greyed until the form is both complete and different: an empty instruction is a " +
              "file that changes nothing, and an empty name is a file nobody can find again."
            }
          >
            <button type="submit" disabled={!canSubmit}>
              {editing === null ? "write it" : "save the change"}
            </button>
          </Tipped>
          {editing === null ? null : (
            <Tipped
              id={tipId("skill_form_stop_editing")}
              place="above-left"
              text={
                "Puts the form back to writing a new skill and throws away the draft. Nothing was " +
                "changed by opening the row or by typing in the form — the skill still holds what it " +
                "held and is still being injected. This is a way out, not an undo."
              }
            >
              <button type="button" onClick={stopEdit}>
                stop editing
              </button>
            </Tipped>
          )}
        </div>
      </form>
    </aside>
  );
}

/**
 * How much of a long instruction a row prints before it is opened.
 *
 * The panel used to print every instruction in full. That was deliberate — the comment on `.skill-prompt`
 * in `theme.css` still says why — and it stopped working at the third skill: the request this answers is
 * *"installed skills … are displayed completely and it's messy when more than 2 skills are installed"*.
 * So a row now prints the beginning of its instruction and names the whole length beside it.
 *
 * The number is a view choice and nothing else. It is not a bound on what is stored (ADR-094 removed the
 * store's bound), not a bound on what is injected, and not a command: opening a row sends nothing, and the
 * block the model is handed is the file's, whole, whether this row is open or shut.
 */
const PROMPT_PREVIEW = 240;

/**
 * The beginning of an instruction, cut at the last whitespace before the limit.
 *
 * A literal prefix rather than a re-flowed summary: the row is showing *where this instruction is cut*,
 * and text that has been re-wrapped to fit is no longer the beginning of anything. The `…` says the cut
 * is there, and the button beside it says how much is on the other side.
 */
function previewOf(prompt: string): string {
  // By code point, not by code unit: `slice` would happily cut an emoji in half and print half a
  // character as though it were a punctuation mark the person had typed.
  const cut = Array.from(prompt).slice(0, PROMPT_PREVIEW).join("");
  const at = cut.lastIndexOf(" ");
  return `${(at > PROMPT_PREVIEW / 2 ? cut.slice(0, at) : cut).trimEnd()} …`;
}

/**
 * One skill: what it says, whether it is activated, where it came from, and the three controls.
 *
 * The row deliberately does *not* claim "this one is in the block". The surface counts how many of
 * the activated skills fit the character budget, in creation order; working out which one was left
 * out here would mean re-implementing the store's cut in the panel, and a panel that guesses at the
 * backend's arithmetic is one that can be wrong without anything on screen noticing. The count above
 * says it, and says it as the backend measured it.
 */
function SkillRow({
  skill,
  online,
  armed,
  editing,
  busy,
  fetching,
  onArm,
  onDisarm,
  onToggle,
  onEdit,
  onDelete,
  onUpdateSource,
}: {
  skill: SkillDefinition;
  online: boolean;
  armed: boolean;
  editing: boolean;
  /** Whether some download this page asked for is still running — see `SkillsView.fetching`. */
  busy: boolean;
  /** Whether the download in flight is *this* row's update. */
  fetching: boolean;
  onArm: (id: string) => void;
  onDisarm: () => void;
  onToggle: (enabled: boolean) => void;
  onEdit: () => void;
  onDelete: () => void;
  onUpdateSource: () => void;
}) {
  const downloaded = skill.source === "downloaded";
  // Which rows are opened is this window's, and it is per skill because the list is keyed by id — a
  // frame that repaints the panel does not fold a row back the person had just opened. Nothing is sent
  // for it: the fold is a view, and a second window on the same machine is free to be showing the whole
  // instruction while this one shows the beginning of it.
  const [open, setOpen] = useState(false);
  const foldable = skill.prompt.length > PROMPT_PREVIEW;
  const folded = foldable && !open;
  return (
    <li className="skill-row" data-enabled={skill.enabled ? "true" : "false"}>
      <div className="skill-head">
        <b>{skill.name}</b>
        <span className="chip" data-effect={skill.enabled ? "read-only" : "unclassified"}>
          {skill.enabled ? "activated" : "switched off"}
        </span>
        <span className="chip">
          {skill.source === "conversation"
            ? "from a conversation"
            : downloaded
              ? "downloaded"
              : "typed in"}
        </span>
        <span className="chip">{skill.updated_at} <i>UTC</i></span>
        {editing ? <span className="chip">being edited here</span> : null}
      </div>
      {downloaded ? (
        /*
          Where it came from, in the index's own spelling, on the row rather than only in the search
          results — because the results are this window's and go away on a reconnect, while the skill is
          a file that outlives them. The hash is in the bubble rather than on the row: it is the answer to
          "did the update change anything", and a 64-character digest in the middle of a skill list is
          noise until that is the question being asked.
        */
        <p className="skill-origin">
          <Tipped
            id={tipId(`skill_${skill.id}_origin`)}
            text={
              "Fetched from " +
              skill.origin +
              ", the skill called " +
              skill.upstream +
              " inside it; the copy this machine installed hashed " +
              skill.hash +
              " when it arrived. That hash is what an update is compared against: if their file is " +
              "still byte for byte that, nothing is written. It is not a signature and nothing in this " +
              "application checked it — the fetcher's own digest of the bytes, promising only something " +
              "about those bytes, never that anyone should trust them."
            }
          >
            <code>
              {skill.origin}@{skill.upstream}
            </code>
          </Tipped>
          {skill.extra_files > 0 ? (
            <Tipped
              id={tipId(`skill_${skill.id}_extra`)}
              place="below-left"
              text={
                `The repository put ${skill.extra_files} file(s) beside SKILL.md when it was fetched. ` +
                "They are counted and not read: this application never opens them, never runs them, and " +
                "they are not part of the instruction injected into a turn. They are on disk in the " +
                "skill's own directory, and deleting the skill deletes that directory with them."
              }
            >
              <span className="chip" data-effect="unclassified">
                {skill.extra_files} other file(s) came with it
              </span>
            </Tipped>
          ) : null}
        </p>
      ) : null}
      {skill.summary ? <p className="skill-summary">{skill.summary}</p> : null}
      <p className="skill-prompt" data-folded={folded ? "true" : "false"}>
        {folded ? previewOf(skill.prompt) : skill.prompt}
      </p>
      {foldable ? (
        /*
          The fold's own control, under the text it folds rather than in the row's action row: it is not
          a thing done *to* the skill, and sitting it next to `edit` and `delete` would make a view
          switch look like a mutation. A short instruction gets no control at all, because a button that
          can only ever do nothing visible is decoration.
        */
        <p className="skill-fold">
          <Tipped
            id={tipId(`skill_${skill.id}_fold`)}
            place="below-left"
            text={
              folded
                ? `Prints the rest of this instruction under the row — all ${skill.prompt.length} characters of ` +
                  "it. The cut is this window's alone: the instruction the model is handed is the file's, " +
                  "whole, whether this row is open or shut, and opening it sends nothing at all."
                : "Folds this row back. Nothing about the skill changed — the whole instruction was in " +
                  "the model's block before this row was opened and is in it now."
            }
          >
            <button type="button" onClick={() => setOpen((was) => !was)}>
              {folded
                ? `show the whole instruction (${skill.prompt.length} characters)`
                : "fold it back"}
            </button>
          </Tipped>
        </p>
      ) : null}
      <div className="skill-row-actions">
        <label className="skill-enable">
          <Tipped
            id={tipId(`skill_${skill.id}_enabled`)}
            text={
              skill.enabled
                ? "Takes this skill out of future turns without deleting the file; the instruction stops " +
                  "being added from the next turn on. A turn already in flight keeps the block it started " +
                  "with, built before you clicked. Switching it back is the same box, and nothing else " +
                  "changes."
                : "Puts this skill's instruction back into future turns. It grants no tool, no " +
                  "permission and no approval, and the block the model receives says so. Whether it " +
                  "actually fits in the block is the count at the top of this panel, not this box."
            }
          >
            <input
              type="checkbox"
              aria-label="enabled"
              checked={skill.enabled}
              disabled={!online}
              onChange={(event) => onToggle(event.target.checked)}
            />
          </Tipped>
          <span>activate</span>
        </label>
        <Tipped
          id={tipId(`skill_${skill.id}_edit`)}
          text={
            "Loads this skill into the form at the bottom of the panel. Nothing is changed by opening " +
            "it: the skill keeps being injected until a change is submitted, and only the fields you " +
            "actually altered are sent, so a window left open since this morning cannot overwrite a " +
            "fresher edit."
          }
        >
          <button type="button" disabled={!online} onClick={onEdit}>
            edit
          </button>
        </Tipped>
        {downloaded ? (
          /*
            The other kind of update (ADR-093). `edit` above changes *your* text; this one replaces it
            with theirs, which is why it is a separate button with a separate sentence rather than one
            form that can do either.
          */
          <Tipped
            id={tipId(`skill_${skill.id}_update_source`)}
            text={
              "Fetches this skill again from the repository named on the row and, if their file has " +
              "changed, puts their newer text in place of what is here. Your own edits are refused " +
              "rather than overwritten: if the text on this machine is no longer the text that was " +
              "fetched, the update stops and says so. And when the text does change, the skill comes " +
              "back switched off — the words you read are not the words on disk any more. If their file " +
              "is byte for byte what is already installed, nothing is written. Greyed while any " +
              "download is running, because the fetcher answers one at a time."
            }
          >
            <button type="button" disabled={!online || busy} onClick={onUpdateSource}>
              {fetching ? "fetching…" : "update"}
            </button>
          </Tipped>
        ) : null}
        {/*
          Two clicks, and the armed click names the file, because the file is the record: removing the
          row removes the skill from every future turn, and there is no "deactivate instead" hidden in
          here. The conversation it was distilled from is untouched — that is the raw record. For a
          downloaded skill this also removes the fetched copy, which is what an update is compared
          against; installing it again brings both back.
        */}
        <Tipped
          id={tipId(`skill_${skill.id}_delete`)}
          text={
            armed
              ? "Deletes the file named in this label — the whole record of the skill, no other copy, " +
                "so this is not reversible from this panel. The conversation it was distilled from is a " +
                "separate record and is untouched. Clicking away from the button cancels instead."
              : "Asks first, because this one deletes a file: the button becomes a label naming the " +
                "file that would go, and nothing is deleted by this click. To stop the instruction " +
                "rather than lose it, the activate box above keeps the file and takes it out of future " +
                "turns."
          }
        >
          <button
            type="button"
            className="danger"
            data-armed={armed ? "true" : "false"}
            disabled={!online}
            onClick={() => (armed ? onDelete() : onArm(skill.id))}
            onBlur={onDisarm}
          >
            {armed ? `delete ${skill.id}.json` : "delete"}
          </button>
        </Tipped>
      </div>
    </li>
  );
}

/**
 * One row of the index's answer (ADR-093): whose repository, which skill inside it, how many people
 * installed it, and the one control that fetches it.
 *
 * Deliberately not a `.skill-row`. Nothing on this list is on this machine, so a row with an activate
 * box and a state bar down its left would claim a fact the panel does not hold — the same rule the MCP
 * registry list keeps for its hits. What a hit gets instead is the two arguments a fetch is made of, in
 * the index's own spelling, the address of its page, and one button.
 *
 * The page address is printed and not linked. This window has no Tauri capabilities at all — no opener
 * plugin, no shell, no command — so there is nothing that could hand the address to a browser, and a
 * plain anchor would navigate the webview away from the application instead.
 */
function ResultRow({
  hit,
  online,
  busy,
  fetching,
  here,
  onInstall,
}: {
  hit: SkillSearchResult;
  online: boolean;
  /** Some download is in flight; the fetcher answers one at a time. */
  busy: boolean;
  /** The download in flight is this row's. */
  fetching: boolean;
  /** This machine already holds a downloaded skill from this source under this name. */
  here: boolean;
  onInstall: () => void;
}) {
  return (
    <li className="skill-result-row" data-here={here ? "true" : "false"}>
      <div className="skill-result-head">
        <b>{hit.name}</b>
        <span className="chip">{installs(hit.installs)}</span>
        {here ? <span className="chip">already here</span> : null}
      </div>
      <p className="skill-result-source">
        <code>{hit.source}</code>
      </p>
      <p className="skill-result-page">
        <code>{hit.page}</code>
      </p>
      <div className="skill-result-actions">
        <Tipped
          id={tipId(`skill_result_${hit.source}_${hit.name}_install`)}
          text={
            "Fetches this one skill out of that repository and files it on this machine, switched off. " +
            "It clones with git, so it needs the network and the fetcher named above, and it is given up " +
            "on after the fetch timeout in the settings. Its whole instruction is printed on the row " +
            "below, and nothing is added to a turn until you press activate there. The address beside " +
            "the name is the index's own page for the skill, printed because this window cannot open it " +
            "for you." +
            (here
              ? " This one is already in the list below, so pressing again re-fetches it rather than " +
                "adding a second copy: if their file has changed the row is updated, and if it has not, " +
                "the panel says nothing was changed."
              : "")
          }
        >
          <button type="button" disabled={!online || busy} onClick={onInstall}>
            {fetching ? "fetching…" : here ? "fetch it again" : "install"}
          </button>
        </Tipped>
      </div>
    </li>
  );
}

/**
 * The index's count, in the index's own style: `1.2M installs`, `567.8K installs`, `812 installs`.
 *
 * The number arrives already rounded by the index — a row printed as `567K` reaches this build as
 * 567 000 — so it is re-rounded for display rather than printed with a thousands separator: `567,000`
 * would claim a precision the index never had.
 */
function installs(count: number): string {
  const word = `install${count === 1 ? "" : "s"}`;
  if (count >= 1_000_000) return `${oneDecimal(count / 1_000_000)}M ${word}`;
  if (count >= 1_000) return `${oneDecimal(count / 1_000)}K ${word}`;
  return `${count} ${word}`;
}

/** One decimal at most, and no `.0` — the index writes `567K`, not `567.0K`. */
function oneDecimal(value: number): string {
  return value.toFixed(1).replace(/\.0$/, "");
}

function emptyDraft(): SkillDraft {
  return { name: "", prompt: "" };
}

/** The backend's row, in the shape the form holds. */
function draftFrom(skill: SkillDefinition): SkillDraft {
  return { name: skill.name, prompt: skill.prompt };
}

function sameDraft(left: SkillDraft, right: SkillDraft): boolean {
  return left.name === right.name && left.prompt === right.prompt;
}
