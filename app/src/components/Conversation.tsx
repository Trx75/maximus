import { useEffect, useRef, useState } from "react";
import { Markdown } from "../lib/markdown";
import { useCopy } from "../lib/copy";
import { MACHINE_CLOCK, formatClock } from "../lib/time";
import type { AppClock } from "../lib/time";
import { ResultPictureStrip } from "./ResultPicture";
import { Tipped, tipId } from "./InfoTip";
import type { SessionGap } from "../lib/protocol";
import type { ChatMessage, ToolCallView } from "../state/reducer";

const SHOW_THINKING_TIP =
  "Show the model's own reasoning for this answer. It is one switch for the whole window. The notes " +
  "are never written down anywhere: this block is the only copy there is, and a conversation reopened " +
  "later has none.";
const HIDE_THINKING_TIP =
  "Stop showing the reasoning, in every answer at once. What already streamed stays on screen, and " +
  "the backend stops sending it, so the next answer arrives without a block.";

interface Props {
  messages: ChatMessage[];
  /**
   * The calls this conversation made, so an answer can carry the pictures its own turn produced
   * (ADR-074). Optional because a transcript on its own is still a transcript — the unit tests render
   * one without any calls, and nothing about the words changes.
   */
  calls?: ToolCallView[];
  /** The stored log was longer than the window the backend sent. */
  truncated?: boolean;
  /**
   * How many rows this window dropped off its own list to stay bounded.
   *
   * A third sentence, and deliberately not folded into `truncated`: that one is the store's window over
   * a log it still holds, this one is this renderer's own ceiling on a conversation it has been adding
   * to since it opened. The rows are not gone — the store has every one, and the history drawer can load
   * them back — but the list on screen has a top because this page put one there, and the number says
   * how much is above it.
   */
  dropped?: number;
  /**
   * What this connection's replay could not cover (ADR-079). Different from `truncated` and kept
   * apart from it on purpose: that one is a window this application chose over a log it still holds,
   * this one is frames that are gone. A transcript can be complete as a window and still be an answer
   * with its middle missing, and the two need different sentences.
   */
  gap?: SessionGap | null;
  /**
   * Whether the reasoning blocks are drawn (ADR-087). One preference for the whole window rather
   * than a decision per answer, and it is passed down rather than read here because the same press
   * also tells the backend to start or stop sending the text.
   */
  thinkingShown?: boolean;
  onToggleThinking?: () => void;
  /**
   * The clock this install runs on, read off the two `clock.*` rows (ADR-136).
   *
   * Handed down rather than read here because the settings snapshot lives in the app's state and this
   * component is a transcript, and because the default is the honest one: a page that has not been told
   * what time it is prints this machine's, which is what every install did before the section existed.
   * A timestamp is an instant on the wire; what this decides is only which wall clock it is spelled on.
   */
  clock?: AppClock;
  /**
   * Asks the sidecar to raise its "save as" dialog for one picture this transcript shows
   * (ADR-191). Handed through to `ResultPictureStrip` and absent-tolerated exactly like
   * `onToggleThinking`: a transcript rendered without it — as the unit tests do — paints the
   * pictures with no save button rather than a button whose press could only fail.
   */
  onSavePicture?: (data: string, suggested: string) => void;
}

/**
 * The model's own reasoning for one answer, and the control that decides whether it is on screen
 * (ADR-087).
 *
 * Hidden by default, and hidden is not the same as absent: the line still says there *was*
 * reasoning and how much of it, the way `ToolActivity` keeps its counts when the rows are hidden.
 *
 * The text is printed as itself, not as Markdown. This is the model's working notes rather than a
 * reply, and running it through a renderer would let a stray `#` or `*` change what the notes appear
 * to say — the same reasoning the person's own words get (see `lib/markdown.tsx`).
 */
function ThinkingBlock({
  text,
  shown,
  onToggle,
  tipKey,
}: {
  text: string;
  shown: boolean;
  onToggle: () => void;
  tipKey: string;
}) {
  return (
    <div className="thinking" data-shown={shown ? "true" : "false"}>
      <Tipped
        id={tipId(`thinking_${tipKey}`)}
        place="above"
        text={shown ? HIDE_THINKING_TIP : SHOW_THINKING_TIP}
      >
        <button type="button" onClick={onToggle}>
          {shown ? "hide thinking" : "show thinking"}
        </button>
      </Tipped>
      <span className="thinking-count">
        {text.length.toLocaleString()} character{text.length === 1 ? "" : "s"} of reasoning
      </span>
      {shown ? <pre className="thinking-text">{text}</pre> : null}
    </div>
  );
}

const COPY_TIP =
  "Put this turn on the clipboard as written: your typed words, the model's Markdown. While an " +
  "answer is still arriving this copies what has arrived so far. `not copied` means the clipboard " +
  "itself refused the write; the words stay selectable on screen.";

/**
 * One turn's copy button, in the turn's own header (ADR-149).
 *
 * It sits in `.meta` and never inside `.body`: this file's own milestone rows record that probe reads
 * of turn text quote `.body` innerText, and a control inside the body would leak its label into those
 * reads the way the code-block button's did — placement here is that record applied.
 *
 * The label is the claim: it says `copied` only after the clipboard said yes (see `lib/copy.ts`), and
 * a refused write is reported, not swallowed. A turn with no text has nothing to copy, so there is no
 * button — an empty answer box is a turn in progress, not a record yet.
 */
function MessageCopy({ message }: { message: ChatMessage }) {
  const { copied, copy } = useCopy();
  if (message.text === "") return null;
  return (
    <Tipped id={tipId(`message_copy_${message.id}`)} place="above" text={COPY_TIP}>
      <button type="button" className="message-copy" onClick={() => copy(message.text)}>
        {copied === "" ? "copy" : copied}
      </button>
    </Tipped>
  );
}

/**
 * The transcript. Autoscrolls while the user is at the bottom, and stops the moment they
 * scroll up — a streaming answer must never fight someone trying to read the top of it.
 *
 * It also paints each answer's pictures inside that answer (ADR-074), which is why it is handed the
 * tool calls as well as the messages: the pictures live on the calls, and the answer box is where the
 * person asked to see them.
 */
export function Conversation({
  messages,
  calls = [],
  truncated = false,
  dropped = 0,
  gap = null,
  thinkingShown = false,
  onToggleThinking,
  clock = MACHINE_CLOCK,
  onSavePicture,
}: Props) {
  const scroller = useRef<HTMLDivElement>(null);
  const [pinned, setPinned] = useState(true);

  useEffect(() => {
    const node = scroller.current;
    if (!node || !pinned) return;
    node.scrollTop = node.scrollHeight;
  }, [messages, pinned]);

  function onScroll() {
    const node = scroller.current;
    if (!node) return;
    const distance = node.scrollHeight - node.scrollTop - node.clientHeight;
    setPinned(distance < 48);
  }

  return (
    <div className="transcript" ref={scroller} onScroll={onScroll} role="log" aria-live="polite" aria-label="Conversation">
      {messages.length === 0 ? (
        <div className="empty-state">
          <b>Maximus</b>
          Running entirely on this machine. Ask something — <kbd>Enter</kbd> sends,{" "}
          <kbd>Shift</kbd> + <kbd>Enter</kbd> makes a new line. Nothing leaves the
          network stack unless a remote model is configured.
        </div>
      ) : null}

      {truncated && messages.length > 0 ? (
        // The log is a window, not the whole record. Saying so is cheaper than letting an
        // old conversation look like it started mid-sentence.
        <div className="transcript-window">earlier messages are not shown</div>
      ) : null}

      {dropped > 0 && messages.length > 0 ? (
        /*
         * The same kind of sentence as the one above, arrived at from the other side: that window is the
         * backend's, this one is this page's own ceiling, and the number is how many rows fell off the
         * top of a conversation this window watched growing. It is not an alarm — nothing was lost from
         * the record — so it keeps the faint register of the store's own notice rather than the amber a
         * loss gets. And it names the number, because "some older messages are gone" is not something
         * anyone can check or act on.
         */
        <div className="transcript-window dropped">
          {dropped} older message{dropped === 1 ? "" : "s"} dropped by this window — the log still holds
          them
        </div>
      ) : null}

      {gap ? (
        /*
         * The backend's own count, in its own numbers. Naming the frames it could not replay is the
         * whole point of the frame: without it a reconnect that slept too long shows a streamed answer
         * with a piece missing and no way for the person to know the piece existed. The numbers are
         * kept because "some of it is missing" is not something anyone can act on, and because they
         * are the only measurement of the hole this window will ever get.
         */
        <div className="transcript-window gap" role="alert">
          {gap.missing} earlier event{gap.missing === 1 ? "" : "s"} were lost — an answer above may be
          missing its middle
        </div>
      ) : null}

      {messages.map((message) => {
        /*
         * ADR-074: the pictures this turn's calls produced, painted inside the answer they were taken
         * for. The join is the turn id — the same key the activity rows carry. The pictures themselves
         * stay on those rows, because that is where they arrive, where a replay rebuilds them, and
         * where the call that produced each one is named; this is only where they are shown. A call
         * whose turn has no answer box in this transcript keeps its picture on its row instead, which
         * is `ToolActivity`'s half of the same rule and the reason neither component can own it alone.
         */
        const pictured =
          message.role === "assistant"
            ? calls.flatMap((call) =>
                call.images?.length &&
                message.turnId !== undefined &&
                call.turnId === message.turnId
                  ? [{ id: call.id, tool: call.tool, images: call.images }]
                  : [],
              )
            : [];
        /*
         * ADR-099: the pictures this answer's *own text* points at. A reply that drew a chart with a
         * shell command names the file in Markdown, and this page cannot follow that reference — it is
         * granted no file APIs and its CSP loads media from itself only. So the backend read the file
         * where a path is something it can contain and sent the bytes, with no location in them, on the
         * frame that closed the turn and on every later read of the row. They are painted above the
         * tool pictures because this is the thing the reply is talking about; the screenshots are what
         * it looked at on the way.
         */
        const answerPictures = message.role === "assistant" ? (message.images ?? []) : [];
        return (
          <article
            key={message.id}
            className={`message ${message.role}${message.outcome === "failed" ? " failed" : ""}`}
          >
            <header className="meta">
              <span>{message.role === "user" ? "you" : "maximus"}</span>
              <span>{formatClock(message.startedAt, clock)}</span>
              {message.outcome === "cancelled" ? <span>stopped</span> : null}
              {message.outcome === "failed" ? <span>failed</span> : null}
              <MessageCopy message={message} />
            </header>
            {/*
              The assistant's words are Markdown, because that is what a chat model sends and a
              code fence printed as backticks reads as a reply that arrived broken. The person's own
              words are not: this is the record of what was said, and running it through a renderer
              would let a `*` or a `#` change what the record appears to say. See lib/markdown.tsx.
            */}
            {/*
              The reasoning above the answer, because that is the order it arrived in, and only for a
              turn this window was told about (ADR-087). A restored conversation has no thinking on it
              at all — the backend never stores it — so this block is never a record of what the model
              thought earlier; it is the live stream or nothing.
            */}
            {message.role === "assistant" && message.thinking ? (
              <ThinkingBlock
                text={message.thinking}
                shown={thinkingShown}
                onToggle={onToggleThinking ?? (() => undefined)}
                tipKey={message.id}
              />
            ) : null}
            <div className={`body${message.role === "user" ? " verbatim" : ""}`}>
              {message.role === "user" ? message.text : <Markdown text={message.text} />}
              {message.streaming ? <span className="caret" /> : null}
            </div>
            {/*
              Under the words and above any note the system added: the pictures are part of what the
              assistant produced, while the note is this application talking about the turn. A turn that
              took a screenshot and never said anything has an empty body and a caret, and the picture is
              the whole of the answer so far — which is the case that made the reducer open this box.
            */}
            {answerPictures.length > 0 || pictured.length > 0 ? (
              <div className="answer-pictures">
                {answerPictures.length > 0 ? (
                  <ResultPictureStrip
                    images={answerPictures}
                    origin={{ kind: "answer" }}
                    onSavePicture={onSavePicture}
                  />
                ) : null}
                {pictured.map((call) => (
                  <ResultPictureStrip
                    key={call.id}
                    images={call.images}
                    origin={{ kind: "tool", tool: call.tool }}
                    onSavePicture={onSavePicture}
                  />
                ))}
              </div>
            ) : null}
            {/*
              ADR-099, the other half of the same rule as `ResultPictureStrip`'s refused sentence: a
              reference that did not become a picture is said out loud. Every case is one the person can
              act on — a file outside the working directory, a type this page does not paint, a file the
              model named and never wrote — and silence would read as "there was no chart", which is the
              wrong answer in all three. The backend's sentences name the file and never the directory it
              sits in, so this prints them verbatim.
            */}
            {message.pictureProblems?.length ? (
              <div className="answer-picture-problems">
                {message.pictureProblems.map((problem, index) => (
                  <span key={`${index}_${problem}`}>{problem}</span>
                ))}
              </div>
            ) : null}
            {message.note ? <div className="note">{message.note}</div> : null}
            {/*
              The files that came with this message, by name. Names and not much else, and that is a
              capability statement rather than a style choice: this window is granted no file APIs, its
              CSP loads no media from anywhere but itself, and the copy the backend wrote is not a path
              a page can open. So the transcript records that a file was attached — which is what the
              person actually wants back when they scroll up — and offers nothing it cannot deliver.
            */}
            {message.attachments?.length ? (
              <div className="attachments">
                {message.attachments.map((name, index) => (
                  /*
                    Keyed by name *and* position. The pending list gives every pick its own key
                    (`App.tsx`), so attaching the same file twice to one message is a legal message, and
                    the transcript shows its name twice — keyed on the name alone that is two children
                    with one key. Measured 2026-10-22: the window probe's own attachment run put React's
                    duplicate-key warning on the console three times over. A message's attachments never
                    change once the message is written and are never reordered, so the position beside
                    the name is the stable half.
                  */
                  <span key={`${index}_${name}`} className="attachment-chip">
                    {name}
                  </span>
                ))}
              </div>
            ) : null}
          </article>
        );
      })}
    </div>
  );
}
