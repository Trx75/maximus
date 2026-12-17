import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Conversation } from "./Conversation";
import { duplicateTooltipIds, untippedControls } from "../lib/tipAudit";
import type { ChatMessage, ToolCallView } from "../state/reducer";
import type { AppClock } from "../lib/time";
import type { ToolImage } from "../lib/protocol";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `ToolActivity.test.tsx`. What is under test is *which box* a picture lands in, and that is
 * entirely a question of markup: which `<article>` the `<img>` sits inside, and whether it sits
 * there at all. Whether the reducer opened that box in the first place is measured next door, in
 * `state/reducer.test.ts`.
 */
function render(messages: ChatMessage[], calls?: ToolCallView[], clock?: AppClock): string {
  return renderToStaticMarkup(<Conversation messages={messages} calls={calls} clock={clock} />);
}

/** The markup of each message box, in order. A picture is only in the right place if it is in the
 *  right one of these, so "does the html contain an img" is not the question worth asking. */
function articles(html: string): string[] {
  return html.split("<article ").slice(1);
}

const png: ToolImage = { mime: "image/png", data: "aGVsbG8=", size_bytes: 6 };
const SRC = 'src="data:image/png;base64,aGVsbG8="';

const asked: ChatMessage = {
  id: "u_1",
  role: "user",
  text: "screenshot the page",
  turnId: "t_alpha",
  streaming: false,
  startedAt: 900,
};

const answering: ChatMessage = {
  id: "a_1",
  role: "assistant",
  text: "here is the page",
  turnId: "t_alpha",
  streaming: true,
  startedAt: 950,
};

const shot: ToolCallView = {
  id: "c_t_alpha_windows-mcp_Screenshot_4",
  tool: "windows-mcp_Screenshot",
  server: "windows-mcp",
  effect: "read-only",
  argsSummary: "",
  turnId: "t_alpha",
  startedAt: 1_000,
  finishedAt: 1_088,
  ok: true,
  durationMs: 88,
  images: [png],
};

describe("the pictures inside an answer (ADR-074)", () => {
  it("paints the picture inside the answer of the turn that took it", () => {
    const boxes = articles(render([asked, answering], [shot]));
    expect(boxes).toHaveLength(2);
    expect(boxes[0]).not.toContain("<img");
    expect(boxes[1]).toContain(SRC);
  });

  it("paints it under the words, not above them", () => {
    // The picture is the rest of the answer, and the note the system adds about a turn comes after
    // both. Reading order here is the order things happened.
    const html = render([answering], [shot]);
    expect(html.indexOf('class="body"')).toBeLessThan(html.indexOf("<img"));
    expect(html.indexOf("<img")).toBeLessThan(html.indexOf("</article>"));
  });

  it("paints it even when the answer has no words yet", () => {
    // The case the reducer exists for: a turn that reaches for the screen before it says anything.
    // The box is empty apart from a caret, and the picture is the whole of the answer so far.
    const silent: ChatMessage = { ...answering, text: "" };
    expect(render([silent], [shot])).toContain(SRC);
  });

  it("keeps a picture out of every other message box", () => {
    // A later turn's box, an earlier turn's box, and the person's own message: none of them took this
    // screenshot. Matching on "an assistant message exists" would put it in one of these.
    const otherTurn: ChatMessage = {
      id: "a_2",
      role: "assistant",
      text: "and now for the next thing",
      turnId: "t_beta",
      streaming: false,
      startedAt: 5_000,
    };
    const boxes = articles(render([asked, answering, otherTurn], [shot]));
    expect(boxes[1]).toContain(SRC);
    expect(boxes[0]).not.toContain("<img");
    expect(boxes[2]).not.toContain("<img");
  });

  it("never paints a picture in the person's own message", () => {
    // Same turn id, wrong side of the exchange. The turn is the unit the pictures join on, and the
    // person's message is the start of a turn, not something they produced a screenshot of.
    const boxes = articles(render([asked], [shot]));
    expect(boxes[0]).not.toContain("<img");
  });

  it("paints every picture the turn produced, in the order the calls came back", () => {
    const second: ToolCallView = {
      ...shot,
      id: "c_t_alpha_windows-mcp_Screenshot_9",
      startedAt: 2_000,
      finishedAt: 2_077,
      images: [{ mime: "image/png", data: "aGk=", size_bytes: 2 }],
    };
    const html = render([answering], [shot, second]);
    expect(html.indexOf(SRC)).toBeLessThan(html.indexOf('src="data:image/png;base64,aGk="'));
    expect(articles(html)[0]).toContain('class="answer-pictures"');
  });

  it("draws no picture at all when it is handed no calls", () => {
    // The prop is optional, and a transcript on its own is still a transcript.
    expect(render([answering])).not.toContain("<img");
  });

  it("leaves a picture out of the transcript when no answer box carries its turn", () => {
    // Not a loss: `ToolActivity` shows exactly these, and the two surfaces read the same rule. A
    // background job's screenshot belongs to its run row, and a call this window has no turn for
    // belongs to its row, rather than to whichever box happened to be on screen.
    const orphan: ToolCallView = { ...shot, turnId: undefined };
    const jobTurn: ToolCallView = { ...shot, turnId: "t_job" };
    expect(render([answering], [orphan, jobTurn])).not.toContain("<img");
  });
});

describe("the reasoning block (ADR-087)", () => {
  const NOTES = "they want the weather, so open a page and read it";
  const reasoned: ChatMessage = {
    id: "a_2",
    role: "assistant",
    text: "It is raining in Rotterdam.",
    thinking: NOTES,
    turnId: "t_beta",
    streaming: false,
    startedAt: 1_200,
  };

  function renderThinking(messages: ChatMessage[], shown: boolean): string {
    return renderToStaticMarkup(
      <Conversation messages={messages} thinkingShown={shown} onToggleThinking={() => undefined} />,
    );
  }

  it("keeps the words off the page until the window asks for them", () => {
    const hidden = renderThinking([reasoned], false);
    expect(hidden).not.toContain(NOTES);
    expect(hidden).not.toContain('class="thinking-text"');
    // Hidden is not absent: the line still says reasoning exists, and the control offers to show it.
    expect(hidden).toContain(`${NOTES.length} characters of reasoning`);
    expect(hidden).toContain("show thinking");
    expect(hidden).toContain('data-shown="false"');
  });

  it("prints them when the window has them showing", () => {
    const shown = renderThinking([reasoned], true);
    expect(shown).toContain('class="thinking-text"');
    expect(shown).toContain(NOTES);
    expect(shown).toContain("hide thinking");
    expect(shown).toContain('data-shown="true"');
  });

  it("draws no block at all for an answer that carries no reasoning", () => {
    // The ordinary case, and the one a restored conversation is always in: the backend never stores
    // reasoning, so a reopened transcript has nothing to unfold. An empty block with a zero count
    // would be a control that can only do nothing.
    expect(render([answering])).not.toContain('class="thinking"');
    expect(renderThinking([reasoned, answering], true).match(/class="thinking"/g)).toHaveLength(1);
  });

  it("puts the reasoning above the answer, because that is the order it arrived in", () => {
    const html = renderThinking([reasoned], true);
    expect(html.indexOf('class="thinking"')).toBeLessThan(html.indexOf('class="body"'));
  });

  it("prints the notes as themselves, not as Markdown", () => {
    // The answer is Markdown because that is what a chat model sends. These are working notes, and
    // running them through a renderer would let a stray `#` or `*` change what the notes appear to
    // say — the same rule the person's own words follow (`lib/markdown.tsx`).
    const messy: ChatMessage = { ...reasoned, thinking: "# plan\n* call the browser" };
    const html = renderThinking([messy], true);
    expect(html).not.toContain("<h1");
    expect(html).not.toContain("<strong");
    expect(html).toContain("# plan");
  });

  it("gives each answer's block its own bubble, in both states", () => {
    // The tip id is interpolated from the message id, which is the case `duplicateTooltipIds` exists
    // for: two blocks sharing one bubble would leave the second answer describing the first.
    const second: ChatMessage = { ...reasoned, id: "a_3", turnId: "t_gamma" };
    for (const shown of [false, true]) {
      const html = renderThinking([reasoned, second], shown);
      expect(untippedControls(html)).toEqual([]);
      expect(duplicateTooltipIds(html)).toEqual([]);
    }
  });
});

describe("the per-turn copy button (ADR-149)", () => {
  it("offers exactly one copy control to each turn that has words", () => {
    const boxes = articles(render([asked, answering]));
    expect(boxes).toHaveLength(2);
    for (const box of boxes) {
      expect(box.match(/class="message-copy"/g) ?? []).toHaveLength(1);
      expect(box).toContain(">copy</button>");
    }
  });

  it("offers no button to a turn with no text to copy", () => {
    // An answer that has arrived wordless so far is a turn in progress, not a record yet: there is
    // no sentence for a clipboard to carry, and a control that could only ever copy nothing is the
    // kind this file's other cases keep refusing.
    const silent: ChatMessage = { ...answering, text: "" };
    const box = articles(render([silent]))[0];
    expect(box).not.toContain('class="message-copy"');
  });

  it("hangs the control off the header, before the body, where the turn reads cannot see it", () => {
    // This is the ADR-146/147 lesson written into a test: the window tier quotes `.body` innerText
    // when it reads a turn, and the code-block control inside the body leaked its own `COPY` label
    // into those quotes. A control in `.meta` stays out of the read — and this pins it there rather
    // than trusting the JSX to stay that way.
    const box = articles(render([asked]))[0];
    // `class="body` and not `class="body"`: the person's own body carries ` verbatim` too, and a
    // quote that misses it would compare against -1 and pass for the wrong reason.
    expect(box.indexOf('class="message-copy"')).toBeGreaterThan(-1);
    expect(box.indexOf('class="message-copy"')).toBeLessThan(box.indexOf('class="body'));
  });

  it("gives every turn its own bubble, and none of them shares one", () => {
    // The tip id interpolates the message id, the same shape as the reasoning block's: two turns
    // sharing one bubble would leave the second turn describing the first. And the gates the whole
    // window enforces run over the markup here, so a copy button added tomorrow without a sentence
    // fails instead of shipping silent.
    const html = render([asked, answering]);
    expect(html).toContain('id="tip_message_copy_u_1"');
    expect(html).toContain('id="tip_message_copy_a_1"');
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });
});

describe("the files that came with a message", () => {
  it("keeps both chips when one message carries the same file name twice", () => {
    // The pending list gives every pick its own key (`App.tsx`), so attaching the same file twice to one
    // message is a legal message — and the transcript shows its name twice, because names are all the
    // transcript has. Keyed on the name alone that is two children with one key, which is what the window
    // probe's own attachment run measured on 2026-10-22: React's duplicate-key warning, three times, in a
    // build that treats a console error as a failure.
    const twice: ChatMessage = { ...asked, id: "u_2", attachments: ["note.txt", "note.txt"] };
    const html = render([twice]);
    expect(html.match(/class="attachment-chip"/g) ?? []).toHaveLength(2);
    // What this does not do is catch a duplicated key. Run against the old `key={name}` this assertion
    // passed, because the server renderer never runs the child reconciliation that warns about it — the
    // key is guarded where the warning is actually seen, in the window probe's console check, which is
    // what found it on 2026-10-22.
  });
});

describe("the pictures an answer's own text points at (ADR-099)", () => {
  /** The reply that started this: it named the file it had drawn, in Markdown. */
  const charting: ChatMessage = {
    ...answering,
    streaming: false,
    text:
      "![Graphique des prix du Nutella]" +
      "(file:///C:/Maximus/data/workspace/nutella_prix.png)",
    images: [png],
  };

  it("paints the bytes the backend read, inside the answer that named the file", () => {
    const answer = articles(render([asked, charting]))[1];
    expect(answer).toContain(SRC);
    expect(answer).toContain('alt="the answer points at this picture"');
    // Measured 2026-10-28: the renderer turns the reference into the very chip the bug was named for
    // (`refused-media`, holding the alt text), and the fix is the picture under it, not a renderer that
    // loads from disk. The path the model wrote never reaches this box at all — not as a `src`, and not
    // even as text.
    expect(answer).toContain('class="refused-media"');
    expect(answer).not.toContain("nutella_prix");
    expect(answer).not.toContain('src="file:');
  });

  it("paints nothing for a reference the person typed themselves", () => {
    // The backend never reads a file for a user row, and this page would not know how: the field is
    // only ever set on an answer. Belt to the reducer's braces.
    const typed: ChatMessage = { ...asked, images: [png] };
    expect(render([typed])).not.toContain("<img");
  });

  it("says in words the picture it could not paint", () => {
    // The whole point of the second field: a chip with no picture under it reads as "there was no
    // chart", and the truth is that the model named a file it never wrote.
    const missing: ChatMessage = {
      ...answering,
      streaming: false,
      text: "![chart](nutella_prix.png)",
      pictureProblems: ["the answer points at `nutella_prix.png`, which is not there"],
    };
    const html = render([asked, missing]);
    expect(html).toContain('class="answer-picture-problems"');
    expect(html).toContain("the answer points at");
    expect(html).toContain("which is not there");
    expect(html).not.toContain("<img");
  });

  it("paints the answer's own chart above the screenshots it looked at on the way", () => {
    const html = render([asked, charting], [shot]);
    const answer = articles(html)[1];
    expect(answer.indexOf("the answer points at this picture")).toBeGreaterThan(-1);
    expect(answer.indexOf("the answer points at this picture")).toBeLessThan(
      answer.indexOf("windows-mcp_Screenshot returned a picture"),
    );
  });

  it("draws no picture box at all for an answer that pointed at nothing", () => {
    expect(render([asked, { ...answering, streaming: false }])).not.toContain("answer-pictures");
  });

  // The ceiling this window keeps on its own message list (see `MAX_MESSAGES` in the reducer). What is
  // under test here is only the sentence: that the count reached the transcript at all, that it is said
  // as a number rather than as "some", and that the two window notices stay two notices.
  describe("the dropped-message line", () => {
    const withDropped = (props: { dropped?: number; truncated?: boolean }, messages = [asked, answering]) =>
      renderToStaticMarkup(<Conversation messages={messages} {...props} />);

    it("names how many rows this window dropped, and says the log still holds them", () => {
      const html = withDropped({ dropped: 3 });
      expect(html).toContain('class="transcript-window dropped"');
      expect(html).toContain("3 older messages dropped by this window");
      expect(html).toContain("the log still holds");
    });

    it("says one dropped row as one row", () => {
      const html = withDropped({ dropped: 1 });
      expect(html).toContain("1 older message dropped by this window");
      expect(html).not.toContain("1 older messages");
    });

    it("says nothing when this window has dropped nothing", () => {
      // The default matters as much as the number: a transcript that lost nothing must not carry a
      // warning about a loss, and every ordinary conversation renders through this path.
      expect(render([asked, answering])).not.toContain("dropped by this window");
      expect(withDropped({ dropped: 0 })).not.toContain("dropped by this window");
    });

    it("keeps the store's window and this window's ceiling as two separate sentences", () => {
      // Two different limits, arrived at from two different places, and folding them into one line would
      // make both of them wrong: one is the backend's 50-row window over a log it still holds, the other
      // is this renderer's own bound on a conversation it watched growing.
      const html = withDropped({ truncated: true, dropped: 12 });
      expect(html).toContain("earlier messages are not shown");
      expect(html).toContain("12 older messages dropped by this window");
    });

    it("draws neither line over an empty transcript", () => {
      const html = withDropped({ dropped: 5, truncated: true }, []);
      expect(html).not.toContain("dropped by this window");
      expect(html).not.toContain("earlier messages are not shown");
    });
  });
});

describe("the timestamp beside a message (ADR-136)", () => {
  // `startedAt` is an instant, and `[clock]` decides which wall clock it is spelled on. The fixture is
  // 900 ms past the epoch: 09:00 in Tokyo, 01:00 in Paris, eight hours apart. Those are the same two
  // numbers `lib/time.test.ts` and `backend/tests/test_clock.py` assert, so the three halves of one
  // claim can be read against each other.
  const zone = (timezone: string, daylightSaving = false): AppClock => ({
    timezone,
    daylightSaving,
  });

  /** What this page printed before the section existed, spelled by this runtime. */
  const machine = (at: number): string =>
    new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

  it("prints the machine's own time when no zone was set", () => {
    // Both halves of "nothing was set": no `clock` prop at all, and the pair of rows that says empty.
    expect(render([asked])).toContain(machine(900));
    expect(render([asked], undefined, zone(""))).toContain(machine(900));
  });

  it("prints the wall clock of the zone the row names", () => {
    const tokyo = render([asked], undefined, zone("Asia/Tokyo"));
    const paris = render([asked], undefined, zone("Europe/Paris"));
    expect(tokyo).toContain("09:00");
    expect(paris).toContain("01:00");
    // The pair is what makes this a test rather than a tautology on a machine that happens to sit in
    // one of the two zones: they are eight hours apart, so at most one of them can be the machine's
    // own clock, and a page that ignored the row would render the same string for both.
    expect(tokyo).not.toBe(paris);
  });

  it("adds the hour the daylight switch asks for", () => {
    expect(render([asked], undefined, zone("Asia/Tokyo", true))).toContain("10:00");
    expect(render([asked], undefined, zone("", true))).toContain(machine(900 + 60 * 60 * 1000));
  });

  it("falls back to the machine's time for a name this ICU cannot resolve", () => {
    // The backend refuses to store a name it cannot resolve, so this line is only reachable when the
    // page's zone database is older than the process's. It is asserted because the alternative — a
    // transcript with no timestamps, or a render that throws over a settings row — is worse.
    expect(render([asked], undefined, zone("Europe/Parisii"))).toContain(machine(900));
  });
});
