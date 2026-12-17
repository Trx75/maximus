import { useEffect, useRef, useState } from "react";
import { ResultPictureStrip } from "./ResultPicture";
import { Tipped, tipId } from "./InfoTip";
import { picturesBelongInAnswer, type ChatMessage, type ToolCallView } from "../state/reducer";

interface Props {
  calls: ToolCallView[];
  /**
   * The transcript's messages, asked for one reason: whether this call's turn has an answer box the
   * pictures can go in (ADR-074).
   *
   * A call whose turn has no box on screen — a run the clock started, or a turn this page joined after
   * it began — keeps its picture on this row rather than having the window quietly lose it. The rule is
   * read from the same messages the transcript renders, in one function, so the two surfaces cannot
   * disagree about who is showing a given picture.
   */
  messages?: ChatMessage[];
  /** Whether this window is drawing the rows. A per-window choice — see `state/preferences.ts`. */
  shown?: boolean;
  /**
   * Flips that (ADR-077). The control is drawn only when there are rows to show or hide, and only
   * when the window can change its mind at all: a caller that leaves this out gets the list with no
   * chrome around it, which is what the picture tests next door render.
   */
  onToggleShown?: () => void;
  /**
   * How many call rows this window dropped off its own list to stay bounded (see `state.droppedToolCalls`).
   *
   * The hidden line needs it: the list on screen is a display bound, and a tally that counted only the
   * rows would call a long turn a short one and leave the refusals that scrolled away uncounted. The
   * rows are not gone from the record — the store keeps every call — but the list has a top because this
   * page put one there, and the number says how much is above it.
   */
  dropped?: number;
  /**
   * Asks the sidecar to raise its "save as" dialog for one picture this row shows (ADR-191).
   * Same absent-tolerated shape as `onToggleShown`: the picture tests next door render this
   * list without it, and a row without the route paints no save button.
   */
  onSavePicture?: (data: string, suggested: string) => void;
}

/** Why a call that never ran did not run, in the backend's own words. */
const ERROR_LABEL: Record<string, string> = {
  unknown_tool: "not a tool this build offers",
  invalid_arguments: "the arguments did not match the schema",
  refused_by_policy: "refused by the permission policy",
  not_approved: "not approved",
  tool_error: "the server reported an error",
  // ADR-067. Three outcomes the desktop lease causes rather than the server reporting, each one
  // saying something different about what happened to the machine.
  desktop_held: "the mouse and keyboard stayed in use",
  desktop_preempted: "you took the machine back mid-call",
  desktop_unavailable: "the desktop server stopped taking input",
  // ADR-092. The row says which switch would have allowed it, because the refusal is about a
  // setting the person can see and change — unlike every other label above, which describes an
  // event. The full sentence is in the call's own refusal; this is the two-second version.
  head_mode: "not allowed while you watch (head mode)",
};

/**
 * The desktop server's own state words, in this person's.
 *
 * A fallback rather than a exhaustive switch: a server that adds a fourth state should degrade to
 * a sentence that is still true, not to a row that says nothing about why it is sitting there.
 */
const PARK_LABEL: Record<string, string> = {
  user: "waiting for the mouse and keyboard to go quiet",
  takeover_pending: "waiting for the desktop to be handed back",
};

/** What the hide control's bubble says, in one place so the audit test can read it back. */
const TOGGLE_TIP =
  "Hides these rows and gives their height back to the conversation. It hides the rows, not the " +
  "accounting: while hidden this line says how many calls were made, how many were refused, and how " +
  "many are still going. Nothing is stopped, cancelled or undone, and one press brings the rows back.";

const TOGGLE_TIP_ID = tipId("activity_toggle");

function plural(count: number, one: string, many = `${one}s`): string {
  return `${count} ${count === 1 ? one : many}`;
}

/**
 * What the rows amount to, counted.
 *
 * `running` and `waiting` are kept apart for the reason the rows keep them apart (ADR-067): a call
 * that is holding still while the mouse is in use is not a call that is running, and a count that
 * merges the two would reintroduce in one word the confusion the row was written to avoid.
 */
function tally(calls: ToolCallView[], messages: ChatMessage[], dropped: number) {
  return {
    // The conversation's real total, not the rows this window still holds: the reducer bounds the list
    // and hands over the count of what fell off it, and a hidden line that counted only the rows would
    // understate a long turn and silently drop its refusals out of the count.
    total: calls.length + dropped,
    dropped,
    refused: calls.filter((call) => call.finishedAt !== undefined && call.ok === false).length,
    waiting: calls.filter((call) => call.finishedAt === undefined && call.parkReason !== undefined)
      .length,
    running: calls.filter((call) => call.finishedAt === undefined && call.parkReason === undefined)
      .length,
    // ADR-074 hands a picture to the answer it was taken for. These are the ones with no answer box
    // on screen, so this row is their only place in the window — and hiding the row without saying so
    // would be the window losing a picture nobody was told about.
    pictures: calls.reduce(
      (n, call) =>
        n + (call.images?.length && !picturesBelongInAnswer(call, messages) ? call.images.length : 0),
      0,
    ),
  };
}

/**
 * The arithmetic of a hidden row (ADR-077).
 *
 * The list exists so that a refusal is visible — a permission system that only shows what it allowed
 * is indistinguishable from one that allowed everything. Hiding it because a person asked is fine;
 * hiding it *silently* is not, so the hidden state keeps the counts and drops the rows.
 */
function HiddenTally({
  calls,
  messages,
  dropped,
}: {
  calls: ToolCallView[];
  messages: ChatMessage[];
  dropped: number;
}) {
  const count = tally(calls, messages, dropped);
  return (
    <>
      <span>{plural(count.total, "call")} this conversation, hidden</span>
      {count.dropped > 0 ? (
        // The total above is honest only because this says the list is shorter than the conversation:
        // the rows that scrolled off are counted in the total but not in the refused/waiting/running
        // figures beside them, and the store still holds every one.
        <span data-dropped>
          {plural(count.dropped, "older call")} dropped by this window — the log still holds them
        </span>
      ) : null}
      {count.refused > 0 ? <span data-refused>{count.refused} refused</span> : null}
      {count.waiting > 0 ? (
        <span data-waiting>{count.waiting} waiting for the machine</span>
      ) : null}
      {count.running > 0 ? <span data-running>{count.running} still running</span> : null}
      {count.pictures > 0 ? (
        <span data-pictures>{plural(count.pictures, "picture", "pictures")} not shown</span>
      ) : null}
    </>
  );
}

/**
 * The calls this turn made, including the ones that never ran.
 *
 * A refusal is drawn as a row rather than hidden, because a permission system that only
 * shows what it allowed is indistinguishable from one that allowed everything. The duration
 * is the backend's measured one, and a refused call carries the reason the backend gave.
 *
 * A person may hide the rows (ADR-077), and the control for that sits where the rows were, so that
 * pressing it never moves the thing it is about. What is hidden is the list; the counts stay.
 */
export function ToolActivity({
  calls,
  messages = [],
  shown = true,
  onToggleShown,
  dropped = 0,
  onSavePicture,
}: Props) {
  // The list is its own scroller — theme.css gives `.tool-activity` its max height and its
  // scrollbar — so the newest row, the one saying what the assistant is doing right now, has to be
  // the one in view. Same stick-to-bottom rule as the transcript next door: follow while the
  // person is at the bottom, and stop the moment they scroll up to read an older row, so a new
  // call never yanks the view out from under them. `shown` is a dependency because hiding the
  // rows unmounts the list and showing them again mounts a fresh one, at scrollTop 0, which should
  // land at the bottom like any other arrival.
  const list = useRef<HTMLUListElement>(null);
  const [pinned, setPinned] = useState(true);

  useEffect(() => {
    const node = list.current;
    if (!node || !pinned) return;
    node.scrollTop = node.scrollHeight;
  }, [calls, pinned, shown]);

  function onListScroll() {
    const node = list.current;
    if (!node) return;
    const distance = node.scrollHeight - node.scrollTop - node.clientHeight;
    setPinned(distance < 48);
  }

  if (calls.length === 0) return null;
  const toggle =
    onToggleShown === undefined ? null : (
      <div className="activity-toggle" data-shown={shown ? "true" : "false"}>
        <Tipped id={TOGGLE_TIP_ID} place="above" text={TOGGLE_TIP}>
          <button type="button" onClick={onToggleShown}>
            {shown ? "hide activity" : "show activity"}
          </button>
        </Tipped>
        {shown ? null : <HiddenTally calls={calls} messages={messages} dropped={dropped} />}
      </div>
    );
  if (!shown) return toggle;
  return (
    <>
      <ul
        className="tool-activity"
        aria-label="tool activity"
        ref={list}
        onScroll={onListScroll}
      >
        {calls.map((call) => {
          // ADR-067: allowed, and now waiting for the machine to go quiet. The card promised this
          // wait before the click that starts it; this is the part where it is visible.
          const parked = call.finishedAt === undefined && call.parkReason !== undefined;
          return (
            <li key={call.id} data-effect={call.effect} data-ok={call.ok}>
              <span className="tool-name">{call.tool}</span>
              {call.argsSummary ? <span className="tool-args">{call.argsSummary}</span> : null}
              <span className={parked ? "tool-state tool-waiting" : "tool-state"}>
                {call.finishedAt === undefined ? (
                  // "waiting…" rather than "running…": the call is not doing anything yet, and the
                  // one thing this person can do about it is stop moving the mouse.
                  parked ? "waiting…" : "running…"
                ) : call.ok === undefined ? (
                  // A row the gap closed rather than a `tool.finished`: it stopped, and this page has no
                  // frame saying whether it worked. Saying "failed" would invent an outcome the wire
                  // never reported, so an outcome-less closed row gets its own word.
                  "no outcome"
                ) : call.ok ? (
                  `${call.durationMs ?? 0} ms`
                ) : (
                  <b>{ERROR_LABEL[call.error ?? ""] ?? call.error ?? "failed"}</b>
                )}
              </span>
              {parked ? (
                <span className="tool-note">
                  {PARK_LABEL[call.parkReason ?? ""] ?? "waiting for the desktop to be free"}
                  {call.parkWaitS === undefined
                    ? ""
                    : ` — ${call.parkWaitS.toFixed(1)}s left${
                        call.parkReset ? ", counting again" : ""
                      }`}
                </span>
              ) : null}
              {call.approval === "expired" ? (
                <span className="tool-note">nobody answered</span>
              ) : null}
              {call.approval === "denied" ? <span className="tool-note">you denied it</span> : null}
              {/*
                The row must not imply a person was asked about *this* call. They were asked about an
                earlier one, and the grant is what answered here — which is also the only place this
                list says so, since no card was drawn.
              */}
              {call.approval === "session" ? (
                <span className="tool-note" data-granted>
                  allowed for this session
                </span>
              ) : null}
              {/*
                ADR-070 put the pictures here; ADR-074 moved them into the answer they were taken for,
                which is the transcript's job now. What stays is the case the transcript cannot show: a
                call whose turn has no answer box on screen. The row is still the only place that knows
                *which call* produced a picture, so when the picture has nowhere else to go it comes here.
              */}
              {call.images?.length && !picturesBelongInAnswer(call, messages) ? (
                <ResultPictureStrip
                  images={call.images}
                  origin={{ kind: "tool", tool: call.tool }}
                  onSavePicture={onSavePicture}
                />
              ) : null}
            </li>
          );
        })}
      </ul>
      {toggle}
    </>
  );
}
