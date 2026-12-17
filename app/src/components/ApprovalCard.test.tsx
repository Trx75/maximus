import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { ApprovalCard } from "./ApprovalCard";
import type { ApprovalView } from "../state/reducer";
import { untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `JobsPanel.test.tsx`. What is under test is what the card puts in front of a person who has eight
 * seconds to decide: the tier, the scrubbed arguments, the reason, and a countdown that cannot lie.
 *
 * Which cards reach this component at all is `pendingApprovals`'s decision and is tested in
 * `state/reducer.test.ts`; the commands the three buttons send are the backend's wire tests.
 */
function card(over: Partial<ApprovalView> = {}): ApprovalView {
  return {
    approvalId: "ap_1",
    tool: "browser_navigate",
    server: "playwright",
    effect: "reversible-write",
    argsSummary: 'url "https://example.test/orders"',
    reason: "the model asked to open a page",
    expiresInS: 30,
    requestedAt: 10_000,
    deadlineAt: 40_000,
    ...over,
  };
}

function render(cards: ApprovalView[], now = 12_000): string {
  return renderToStaticMarkup(<ApprovalCard cards={cards} now={now} onDecide={vi.fn()} />);
}

/** The countdown's own text, so a test can assert on the number a person would read. */
function timer(html: string): string {
  const match = /class="approval-timer"[^>]*>([^<]*)</.exec(html);
  if (match === null) throw new Error("no countdown was rendered");
  return match[1];
}

describe("the approval card", () => {
  it("draws nothing when no card is waiting", () => {
    expect(render([])).toBe("");
  });

  it("counts down from the deadline the request carried, against this page's clock", () => {
    // 40 000 - 12 000 is 28 seconds, and the card was told 30 — the smaller of the two is the honest
    // one, because the frame's `expires_in_s` was measured when the request was made.
    expect(timer(render([card()]))).toContain("28s left");
  });

  it("never promises more time than the request carried, even on a stale clock", () => {
    // A page that has not ticked since before the request arrived would otherwise read "30s left"
    // for a card that has two seconds to live. The clamp is the whole point of passing `now` in.
    expect(timer(render([card()], 0))).toContain("30s left");
    // And it never reads as a negative countdown, which would be a card still asking after the
    // backend stopped listening.
    expect(timer(render([card()], 90_000))).toContain("0s left");
  });

  it("marks the last five seconds as urgent, in the element that shows them", () => {
    const html = render([card()], 36_000);
    expect(timer(html)).toContain("4s left");
    expect(html).toContain('data-urgent="true"');
    expect(render([card()], 12_000)).toContain('data-urgent="false"');
  });

  it("prints the scrubbed summary and says what the tier is", () => {
    const html = render([card()]);
    // The arguments never travel raw; this is the summary the backend produced, printed as what it is.
    // Escaped, as the markup shows: a summary is text about an argument, never markup to act on, and a
    // URL or a quote inside it has to survive being read rather than become an element.
    expect(html).toContain('<p class="approval-args">url &quot;https://example.test/orders&quot;</p>');
    expect(html).toContain("changes the page");
    expect(html).toContain("the model asked to open a page");
  });

  it("offers the standing permission in a way that names this card's tool and nothing else", () => {
    const html = render([card({ tool: "filesystem_write" })]);
    // The widest thing the click can ask for is this tool, for the rest of this process — the bubble
    // says so, and the button carries no tool name for the page to have invented.
    expect(html).toContain("Stops asking about filesystem_write");
    expect(html).not.toContain(/data-tool=/);
  });

  it("describes every control on the card, including the countdown it is answering to", () => {
    // The card is the one place in the window where a control's consequence is irreversible, so the
    // bubble is not decoration: "allow once" and "allow for this session" differ in exactly the way a
    // person reads them wrong, and letting the clock run out is itself a decision.
    expect(
      untippedControls(
        render([
          card(),
          card({ approvalId: "ap_2", tool: "shell_run", effect: "code-execution", argsSummary: "" }),
        ]),
      ),
    ).toEqual([]);
  });
});
