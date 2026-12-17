import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ToolActivity } from "./ToolActivity";
import { untippedControls } from "../lib/tipAudit";
import { MAX_ACTIVITY, type ChatMessage, type ToolCallView } from "../state/reducer";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `GrantsBar.test.tsx`. What is under test is what this list says out loud about a call: that it is
 * running, that it is waiting for the machine to go quiet, and why one that never ran did not.
 * Which frames produce those rows is the reducer's business, and its tests are next door.
 */
function render(calls: ToolCallView[]): string {
  return renderToStaticMarkup(<ToolActivity calls={calls} />);
}

const running: ToolCallView = {
  id: "c_t_windows-mcp_Click_1",
  tool: "windows-mcp_Click",
  server: "windows-mcp",
  effect: "reversible-write",
  argsSummary: "x=10 y=20",
  turnId: "t_alpha",
  startedAt: 1_000,
};

const parked: ToolCallView = {
  ...running,
  parkReason: "user",
  parkWaitS: 9.4,
  parkBudgetS: 30,
  parkReset: false,
};

describe("the tool activity list", () => {
  it("draws nothing when the turn made no calls", () => {
    expect(render([])).toBe("");
  });

  it("says a call that has not answered is running", () => {
    expect(render([running])).toContain("running…");
  });

  it("says what a parked call is waiting for, and for how long", () => {
    // ADR-067. The card promised this wait before the click that starts it; the row is where it
    // becomes visible, and a row that only says "running…" while the machine is quiet-less is the
    // difference between a wait and a hang.
    const html = render([parked]);
    expect(html).toContain("waiting for the mouse and keyboard to go quiet");
    expect(html).toContain("9.4s left");
    expect(html).not.toContain("counting again");
    // The state word matters as much as the note. "running…" while nothing is running is what
    // makes a wait read as a hang, and the hang is what this whole feature exists to avoid.
    expect(html).toContain("waiting…");
    expect(html).not.toContain("running…");
  });

  it("says when the lockout started over, because that is the half a person cannot see", () => {
    // The ten seconds restart from any real movement. Without this the wait looks like it is
    // getting nowhere, when in fact the thing to change is keeping a hand off the mouse.
    expect(render([{ ...parked, parkWaitS: 9.9, parkReset: true }])).toContain("counting again");
  });

  it("names a takeover wait by what is being waited for, not by the state word", () => {
    expect(render([{ ...parked, parkReason: "takeover_pending" }])).toContain(
      "waiting for the desktop to be handed back",
    );
  });

  it("still says something true when the server reports a state this build has never seen", () => {
    // A fallback rather than a blank: a newer desktop server adding a state should degrade to a
    // sentence, not to a row that stopped explaining itself.
    expect(render([{ ...parked, parkReason: "some_new_state" }])).toContain(
      "waiting for the desktop to be free",
    );
  });

  it("stops describing the wait once the call has answered", () => {
    const done: ToolCallView = { ...parked, finishedAt: 31_000, ok: false, durationMs: 30_000, error: "desktop_held" };
    const html = render([done]);
    expect(html).not.toContain("go quiet");
    expect(html).toContain("the mouse and keyboard stayed in use");
  });

  it("says, in words, why each desktop outcome did not run", () => {
    // Three different facts, and the person downstream needs all three: that it never happened,
    // that it happened part-way, and that the server stopped being able to do it at all.
    const words = (error: string) =>
      render([{ ...running, finishedAt: 2_000, ok: false, durationMs: 1_000, error }]);
    expect(words("desktop_held")).toContain("the mouse and keyboard stayed in use");
    expect(words("desktop_preempted")).toContain("you took the machine back mid-call");
    expect(words("desktop_unavailable")).toContain("the desktop server stopped taking input");
  });

  it("says a head-mode refusal names the switch that would have allowed it", () => {
    // ADR-092. Every other label describes an event; this one describes a setting, because the
    // person can see it and change it — the row that says "not allowed while you watch" without
    // the parenthetical leaves them looking for a permission card that was never drawn.
    // (That the list follows its own last line is measured in the real window by
    // `scripts/webview-probe.mjs` — a static render never scrolls.)
    const html = render([
      { ...running, finishedAt: 2_000, ok: false, durationMs: 0, error: "head_mode" },
    ]);
    expect(html).toContain("not allowed while you watch (head mode)");
  });

  it("says a call whose outcome frame was lost is neither running nor failed", () => {
    // A replay hole can swallow a `tool.finished`, and the gap closes the row so it stops claiming it is
    // running. It must not then claim the call *failed* — the page has no frame saying it did — so a
    // closed row with no outcome gets its own word rather than the failure label.
    const lost: ToolCallView = { ...running, finishedAt: 5_000 };
    const html = render([lost]);
    expect(html).not.toContain("running…");
    expect(html).not.toContain("failed");
    expect(html).toContain("no outcome");
  });
});

describe("hiding the rows (ADR-077)", () => {
  const refused: ToolCallView = {
    ...running,
    id: "c_t_windows-mcp_Click_2",
    finishedAt: 4_000,
    ok: false,
    durationMs: 3_000,
    error: "not_approved",
  };
  const picture: ToolCallView = {
    ...running,
    id: "c_t_windows-mcp_Screenshot_3",
    tool: "windows-mcp_Screenshot",
    finishedAt: 5_000,
    ok: true,
    durationMs: 900,
    images: [{ mime: "image/png", data: "aGVsbG8=", size_bytes: 6 }],
  };
  /** The answer box that turn has on screen — the place a picture would go instead of here. */
  const answer: ChatMessage[] = [
    {
      id: "a_1",
      role: "assistant",
      text: "here it is",
      turnId: "t_alpha",
      streaming: false,
      startedAt: 950,
    },
  ];

  const hidden = (calls: ToolCallView[], messages: ChatMessage[] = []) =>
    renderToStaticMarkup(
      <ToolActivity calls={calls} messages={messages} shown={false} onToggleShown={() => {}} />,
    );
  const visible = (calls: ToolCallView[]) =>
    renderToStaticMarkup(<ToolActivity calls={calls} shown={true} onToggleShown={() => {}} />);

  it("draws the list and the control together when the window is showing them", () => {
    const html = visible([running]);
    expect(html).toContain('class="tool-activity"');
    expect(html).toContain("hide activity");
    expect(html).toContain('data-shown="true"');
  });

  it("draws no control when the caller cannot change its mind", () => {
    // The picture tests next door render the list bare. A control that goes nowhere would be chrome
    // around a surface that has no way to act on it.
    expect(render([running])).not.toContain("activity-toggle");
  });

  it("drops the list and keeps the line, in the place the list was", () => {
    const html = hidden([running, refused]);
    expect(html).not.toContain('class="tool-activity"');
    expect(html).toContain('data-shown="false"');
    expect(html).toContain("show activity");
    expect(html).toContain("2 calls this conversation, hidden");
    // The line is the whole render: it sits where the list sat, so pressing the control cannot move
    // the thing it is about.
    expect(html.startsWith('<div class="activity-toggle"')).toBe(true);
  });

  it("says how many were refused, because that is the fact the row existed to carry", () => {
    // A permission system that only shows what it allowed is indistinguishable from one that allowed
    // everything — so the count survives the thing the rows were drawn for.
    const html = hidden([running, refused]);
    expect(html).toContain("1 refused");
    expect(html).toContain("data-refused");
  });

  it("keeps a call waiting for the machine out of the running count", () => {
    // ADR-067's distinction, kept in the summary: a call holding still while the mouse is in use is
    // not one that is running, and merging the two in one word would undo what the row says.
    const html = hidden([parked, running]);
    expect(html).toContain("1 waiting for the machine");
    expect(html).toContain("1 still running");
  });

  it("says when hiding the row would leave a picture with nowhere to go", () => {
    // ADR-074 moved pictures into the answer they were taken for; a turn with no answer box has only
    // this row. Hiding it without saying so would be the window losing a screenshot silently.
    const html = hidden([picture]);
    expect(html).toContain("1 picture not shown");
    expect(html).toContain("data-pictures");
  });

  it("says nothing about pictures the transcript is already showing", () => {
    // One picture, painted once — and the count has to read the same rule the row does, or it would
    // report a loss that did not happen.
    expect(hidden([picture], answer)).not.toContain("data-pictures");
  });

  it("explains the control in both states, and never puts the sentence inside the button", () => {
    expect(untippedControls(visible([running]))).toEqual([]);
    expect(untippedControls(hidden([running, refused]))).toEqual([]);
    // The two fragments the house webview probe quotes out of this bubble (its "the bubble
    // promises the rows go and the counts stay" check). The ADR-179 sweep shortened "brings
    // the rows back" to "brings them back" and nothing at this tier noticed — the house probe
    // noticed two rows later, FAILing in the window (ADR-191's probe take 1). A bubble a
    // probe quotes is pinned here, not left to the window's memory.
    const html = visible([running]);
    expect(html).toContain("not the accounting");
    expect(html).toContain("one press brings the rows back");
  });

  it("draws nothing at all for a conversation that made no calls, hidden or not", () => {
    expect(hidden([])).toBe("");
    expect(visible([])).toBe("");
  });

  it("names the conversation's real total, not just the rows on screen", () => {
    // The reducer bounds the list at MAX_ACTIVITY and hands over the count of what fell off it. A hidden
    // line that counted only the rows would call a 71-call turn a 12-call one and leave the refusals
    // that scrolled away uncounted — so the line names the total, and says how many are not in the list.
    const rows = Array.from({ length: MAX_ACTIVITY }, (_unused, index) => ({
      ...running,
      id: `c_t_windows-mcp_Click_${index}`,
      tool: `windows-mcp_Click_${index}`,
    }));
    const html = renderToStaticMarkup(
      <ToolActivity calls={rows} shown={false} onToggleShown={() => {}} dropped={1} />,
    );
    expect(html).toContain(`${MAX_ACTIVITY + 1} calls this conversation, hidden`);
    expect(html).toContain("data-dropped");
  });
});
