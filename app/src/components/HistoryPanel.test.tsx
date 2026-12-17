import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { HistoryPanel } from "./HistoryPanel";
import { initialState, reducer, type MaximusState } from "../state/reducer";
import type { Event, EventPayloads, EventType, HistoryConversation, HistorySurface } from "../lib/protocol";
import { duplicateTooltipIds, untippedControls } from "../lib/tipAudit";

/**
 * The conversation-history drawer, rendered to a string rather than mounted — the reason every other
 * panel test here gives: there is no jsdom in this project's test setup. What a static render does
 * show is which sentences the panel emits, which counts it puts next to them, and which controls it
 * refuses to offer.
 *
 * What it cannot show is which row is armed for deletion, because that is component state and a
 * static render has no second click. The claim checked here is the weaker half of that rule — that
 * the *first* click is not the one that destroys anything, and is not yet wearing the sentence that
 * says what it destroys.
 *
 * The frames run through the real reducer before reaching the component, so a payload field the fold
 * drops is caught here and not only in the backend's wire tests.
 */

let seq = 0;
function ev<T extends EventType>(type: T, payload: EventPayloads[T]): Event {
  seq += 1;
  return { v: 1, seq, ts: "2026-10-27T04:00:00Z", type, payload } as Event;
}

function play(events: Event[]): MaximusState {
  return events.reduce((state, event) => reducer(state, { type: "event", event, at: 1_000 }), initialState);
}

function row(over: Partial<HistoryConversation> = {}): HistoryConversation {
  return {
    id: "c_0123456789abcdef",
    created_at: "2026-10-20T09:14:02+00:00",
    updated_at: "2026-10-20T09:31:44+00:00",
    messages: 4,
    snippet: "how long does the overnight pass take",
    attachments: 0,
    episodes: 0,
    active: false,
    ...over,
  };
}

function surface(over: Partial<HistorySurface> = {}): HistorySurface {
  return {
    conversations: [row()],
    total: 1,
    limit: 50,
    offset: 0,
    exports_dir: "C:/Maximus/data/exports",
    notice: "",
    problem: "",
    ...over,
  };
}

function render(state: MaximusState, options: { online?: boolean } = {}): string {
  return renderToStaticMarkup(
    <HistoryPanel
      history={state.history}
      online={options.online ?? true}
      onDelete={vi.fn()}
      onExport={vi.fn()}
      onLoad={vi.fn()}
      onRefresh={vi.fn()}
      onShowMore={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

/** The drawer with one `history.state` frame in it, which is what a person actually looks at. */
function shown(over: Partial<HistorySurface> = {}, options: { online?: boolean } = {}): string {
  return render(play([ev("history.state", surface(over))]), options);
}

describe("before there is a list", () => {
  it("says it is asking rather than drawing an empty list", () => {
    // This is the one surface the backend does not hand over unasked, so for a beat after every open
    // this is the whole panel. An empty list here would assert "this machine has kept nothing", which
    // is the one sentence a history panel cannot know without looking.
    const html = render(initialState);
    expect(html).toContain("asking the backend what this machine has kept");
    expect(html).not.toContain("no conversations stored on this machine yet");
    expect(html).not.toContain('class="history-row"');
    // Including the red one: "this build has no exports directory" is a claim about the build, and the
    // read that would check it has not happened yet.
    expect(html).not.toContain("no exports directory in this build");
    expect(html).toContain("where an export goes is not known yet");
  });

  it("says nothing was asked when there is no session to ask", () => {
    // The other null. One resolves on its own a beat later; this one does not resolve until the link
    // comes back, and "asking…" over a dead socket describes a request that was never sent.
    const html = render(initialState, { online: false });
    expect(html).toContain("no session with the backend");
    expect(html).toContain('data-state="offline"');
  });
});

describe("the rows", () => {
  it("prints the backend's own stamp unedited", () => {
    // Reformatting into local time is how "which conversation was that" gets answered an hour out —
    // the rule the job list states and this panel keeps.
    const html = shown();
    expect(html).toContain("2026-10-20T09:31:44+00:00");
  });

  it("shows what was said in it, and says so when nothing was", () => {
    const html = shown();
    expect(html).toContain("how long does the overnight pass take");
    // A conversation with no messages has no first line, and an empty quote reads as a row that
    // failed to render rather than a row about a conversation that was started and never used.
    const blank = shown({ conversations: [row({ snippet: "", messages: 0 })] });
    expect(blank).toContain("(nothing was said in it)");
  });

  it("names the id, because it is the only stable part of a row", () => {
    const html = shown();
    expect(html).toContain("c_0123456789abcdef");
  });

  it("counts the messages, and only mentions files when there are files", () => {
    const html = shown();
    expect(html).toContain("4 messages");
    expect(html).not.toContain("attached file");
    const withFiles = shown({ conversations: [row({ attachments: 2 })] });
    expect(withFiles).toContain("2 attached files");
    expect(shown({ conversations: [row({ attachments: 1 })] })).toContain("1 attached file");
  });

  it("warns on a row only when deleting it would move the journal", () => {
    // Episodes that the overnight pass has not read yet cascade with the conversation. Ones it has
    // already turned into memories do not, and a chip on every row would say "deleting this changes
    // your memory" about rows where it is false.
    expect(shown()).not.toContain("unconsolidated episode");
    const warned = shown({ conversations: [row({ episodes: 3 })] });
    expect(warned).toContain("3 unconsolidated episodes");
    expect(shown({ conversations: [row({ episodes: 1 })] })).toContain("1 unconsolidated episode");
  });

  it("marks the conversation being typed into, and does not offer to delete it", () => {
    const html = shown({
      conversations: [row({ active: true }), row({ id: "c_ffffffffffffffff" })],
      total: 2,
    });
    expect(html).toContain('data-active="true"');
    expect(html).toContain("this conversation");
    // Exactly one delete button on the page, and it belongs to the other row.
    expect(html.match(/class="danger"/g)).toHaveLength(1);
    expect(html).toContain('data-armed="false"');
  });

  it("offers a delete that has to be armed before it says what it takes", () => {
    const html = shown({ conversations: [row({ attachments: 2, episodes: 1 })] });
    // Unarmed, the button says only "delete". The counts appear on the second click, which a static
    // render cannot reach — so what is checked here is that the first click is not the one that names
    // what it destroys.
    expect(html).toContain(">delete<");
    expect(html).not.toContain("delete, and its 4 messages");
  });

  it("gives every row its own tooltip ids, since they are built from the row's id", () => {
    // The case `duplicateTooltipIds` exists for: an id interpolated into a tip id collides the moment
    // two rows share it, and two bubbles on one page means one of them describes the wrong row.
    const html = shown({
      conversations: [row(), row({ id: "c_ffffffffffffffff" }), row({ id: "c_aaaaaaaaaaaaaaaa", active: true })],
      total: 3,
    });
    expect(duplicateTooltipIds(html)).toEqual([]);
    expect(untippedControls(html)).toEqual([]);
  });
});

describe("opening an older conversation again", () => {
  it("offers a load on every row that is not the one being typed into", () => {
    // The row that is live gets no button, for the same reason it gets no delete: the store refuses
    // that load in words, and a button that can only be refused reads as broken. Every other row gets
    // one, including an empty one — "which thread am I typing into" is a question a person is allowed
    // to change the answer to.
    const html = shown({
      conversations: [
        row({ active: true }),
        row({ id: "c_ffffffffffffffff" }),
        row({ id: "c_aaaaaaaaaaaaaaaa", messages: 0, snippet: "" }),
      ],
      total: 3,
    });
    expect(html.match(/>load</g)).toHaveLength(2);
    expect(html).toContain("this conversation");
  });

  it("puts it next to the export, and keeps the destructive one last", () => {
    // The two harmless buttons sit together and the one that removes rows sits after them. Not a
    // cosmetic preference: this is the row where a wrong click costs a conversation.
    const html = shown();
    const exportAt = html.indexOf(">export<");
    const loadAt = html.indexOf(">load<");
    const deleteAt = html.indexOf(">delete<");
    expect(exportAt).toBeGreaterThan(-1);
    expect(loadAt).toBeGreaterThan(exportAt);
    expect(deleteAt).toBeGreaterThan(loadAt);
  });

  it("says what a load does to the conversation it leaves behind", () => {
    // The sentence the button owes, because the obvious fear is that "load this one" means "throw
    // away the one I was in". It does not, and the panel says so rather than letting the person find
    // out by trying.
    const html = shown();
    expect(html).toContain("keeps every row it has and stays in this list");
    expect(html).toContain("Nothing is written and nothing is deleted");
    // And the half that is easy to get wrong: a running answer is stopped *before* the conversation
    // moves, and filed under the conversation it was asked in rather than the one being adopted.
    expect(html).toContain("stopped first and filed under the conversation it was asked in");
  });

  it("names the message count on the button's own explanation", () => {
    const html = shown({ conversations: [row({ messages: 1 })] });
    expect(html).toContain("This one holds 1 message;");
  });
});

describe("the sentence above the list", () => {
  it("counts the conversations this machine has kept", () => {
    expect(shown({ total: 1 })).toContain("1 conversation on this machine");
    expect(shown({ total: 25 })).toContain("25 conversations on this machine");
  });

  it("says when there are none, in a different voice from a problem", () => {
    const html = shown({ conversations: [], total: 0 });
    expect(html).toContain("no conversations stored on this machine yet");
    expect(html).toContain('data-state="empty"');
    expect(html).toContain("fills up on its own");
  });

  it("prints what the last delete or export did", () => {
    const html = shown({ notice: "deleted 4 messages, 2 attached files and 1 episode the overnight pass had not finished with" });
    expect(html).toContain("deleted 4 messages");
    expect(html).toContain('data-state="notice"');
  });

  it("puts a problem over a notice, because a half-done delete is the one that needs reading", () => {
    const html = shown({
      notice: "deleted 4 messages",
      problem: "the rows are gone, but this attached copy could not be removed: D:/data/attachments/c_0123456789abcdef/photo.png",
    });
    expect(html).toContain('data-state="problem"');
    expect(html).toContain("could not be removed");
    expect(html).not.toContain("deleted 4 messages");
  });

  it("says a page is empty when the list moved underneath it", () => {
    // Total says there are conversations, the page carries none. Painting "nothing stored here" would
    // be the panel contradicting its own count.
    const html = shown({ conversations: [], total: 60, offset: 100 });
    expect(html).toContain("This page of the list is empty");
    expect(html).not.toContain("no conversations stored on this machine yet");
  });
});

describe("where an export goes", () => {
  it("names the directory before anything is written", () => {
    // The window has no file dialog and the backend decides every path it writes, so this chip is the
    // whole answer to "where did my file go" — which is why it is painted before the first click.
    const html = shown();
    expect(html).toContain("C:/Maximus/data/exports");
    expect(html).toContain("exports go to");
  });

  it("says there is no exports directory rather than offering a button that can only fail", () => {
    const html = shown({ exports_dir: "" });
    expect(html).toContain("no exports directory in this build");
    expect(html).toContain('data-effect="destructive"');
  });

  it("and the dead target reaches the rows: every export button sits disabled (E7)", () => {
    // (E7, 2026-11-12 audit) The line above the list says a build with no exports directory
    // refuses every export with that sentence — and every row's `export` button stayed live
    // under it, each press guaranteed to land on the same refusal. The row file states the
    // law for the load button ("a button that can only be refused is a button that reads as
    // broken"); export's identical dead target was never graded by it. ONLINE on purpose: the
    // offline gate already covers the socket half — this is about the TARGET.
    const html = shown({ exports_dir: "" }, { online: true });
    // The regex below must BITE: with a directory present, the same pattern finds the live
    // export button — otherwise the negative pin could not be told from a typo matching
    // nothing. This is the control, not decoration.
    expect(
      shown({ exports_dir: "C:/Maximus/data/exports" }, { online: true }),
    ).toMatch(/<button type="button" aria-describedby="tip_history_[a-z0-9_]*_export">export</);
    // The exact rendered shape — `Tipped` injects `aria-describedby` after `disabled`, and
    // the id is the row's own (the per-row tip ids are this panel's law). An attribute-order
    // guess passes for the wrong reason or fails for one (the first take of this pin redded
    // on the ONE-LINE literal even while the fix was already in — kept as instrument fact).
    // The enabled-form pin is a REGEX, not a one-line literal: since every export button
    // here sits in a `Tipped`, a literal without the injected attribute would be absent in
    // EVERY posture and pass vacuously; this one names the enabled shape exactly —
    // `disabled` absent, aria-describedby in its place.
    expect(html).toContain(
      '<button type="button" disabled="" aria-describedby="tip_history_c_0123456789abcdef_export">export</button>',
    );
    expect(html).not.toMatch(
      /<button type="button" aria-describedby="tip_history_[a-z0-9_]*_export">export</,
    );
  });
});

describe("the page", () => {
  it("says how much of the list is on screen and offers the page it can add", () => {
    // The button used to name `total - shown`, which is how many conversations the machine holds
    // beyond this page. One click asks for one page wider, so with a page of 2 and three still
    // unseen the label promised three and delivered two. The number on the button is now the number
    // the next command answers.
    const html = shown({
      conversations: [row(), row({ id: "c_ffffffffffffffff" })],
      total: 5,
      limit: 2,
      offset: 0,
    });
    expect(html).toContain("showing 2 of 5");
    expect(html).toContain("show 2 more");
    expect(html).not.toContain("show 3 more");
  });

  it("stops offering the button at the widest window the backend answers", () => {
    // A `history.list` wider than the backend's `le=500` is refused at the boundary and nothing
    // comes back at all, so a button there is a click that appears to do nothing. The sentence is
    // the true version of that button.
    const html = shown({
      conversations: Array.from({ length: 500 }, (_unused, index) => row({ id: `c_${index}` })),
      total: 640,
      limit: 500,
      offset: 0,
    });
    expect(html).toContain("showing 500 of 640");
    expect(html).not.toContain("show 140 more");
    expect(html).toContain("500 of 640 — the most this panel asks for at one time");
  });

  it("offers nothing more once the page covers the list", () => {
    const html = shown();
    expect(html).toContain("showing 1 of 1");
    expect(html).not.toContain("show 0 more");
  });

  it("draws no footer at all when there is nothing to page through", () => {
    expect(shown({ conversations: [], total: 0 })).not.toContain("showing 0 of 0");
  });
});

describe("with no session", () => {
  it("disables every control that would send a command", () => {
    const html = shown({ conversations: [row(), row({ id: "c_ffffffffffffffff" })], total: 2 }, { online: false });
    expect(html).toContain('disabled=""');
    expect(html.match(/disabled=""/g)?.length).toBeGreaterThanOrEqual(4);
  });
});

describe("every control explains itself", () => {
  it("wraps each one in a bubble, with no id used twice", () => {
    const html = shown({
      conversations: [row({ attachments: 1, episodes: 2 }), row({ id: "c_ffffffffffffffff", active: true })],
      total: 2,
      notice: "wrote 4 messages to D:/data/exports/2026-10-20-c_0123456789abcdef.md",
    });
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });
});
