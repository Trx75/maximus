import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { QueueBanner } from "./QueueBanner";
import { untippedControls } from "../lib/tipAudit";
import type { QueueNoticeView } from "../state/reducer";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same posture
 * as every drawer test here. What is graded is what the popup says about an ending and which
 * controls it offers for it; the folding that decides WHEN this banner exists at all is
 * `reducer.test.ts`'s, and what the buttons send is App.test.tsx's scan.
 */
function notice(
  id: string,
  kind: QueueNoticeView["kind"],
  over: Partial<QueueNoticeView> = {},
): QueueNoticeView {
  return {
    queue_id: id,
    kind,
    sentence: `A queued job — recount the downloads folder — ${kind}.`,
    conversation_id: "c_worker",
    ...over,
  };
}

function render(notices: QueueNoticeView[]): string {
  return renderToStaticMarkup(
    <QueueBanner
      notices={notices}
      onShow={() => undefined}
      onOpenConversation={() => undefined}
      onDismiss={() => undefined}
    />,
  );
}

describe("the queue popup", () => {
  it("draws nothing at all when there is nothing to announce", () => {
    // A popup frame around no news is a widget that lies — and `role="status"` with nothing in
    // it would shout silence at a screen reader.
    expect(render([])).toBe("");
  });

  it("says finished for a done row, in the popup's word — not the row's", () => {
    // Two spellings of one ending on purpose: the popup answers "did it finish", the panel's row
    // says WHICH of the six endings it was. The `kind-done` class keeps them styled apart.
    const html = render([notice("q_a", "done")]);
    expect(html).toContain('class="queue-banner-kind kind-done"');
    expect(html).toContain(">finished<");
    expect(html).not.toContain(">done<");
    expect(html).toContain("recount the downloads folder");
  });

  it("says needs you for a job stopped at an approval — the one word the engine could not know", () => {
    // `needs_you` never crosses the wire: the window synthesises it when an approval card lands
    // on a turn the queue owns (reducer.test.ts). Its word names WHO is needed, and the frame
    // paints with it so the colour carries the meaning too.
    const html = render([notice("q_a", "needs_you")]);
    expect(html).toContain('data-kind="needs_you"');
    expect(html).toContain('kind-needs_you"');
    expect(html).toContain(">needs you<");
  });

  it("carries the engine's own sentence whole, because the words about the ending are the backend's", () => {
    const html = render([notice("q_a", "failed", { sentence: "A queued job — x — failed: the engine is not answering" })]);
    expect(html).toContain("the engine is not answering");
    expect(html).toContain('class="queue-banner-sentence"');
  });

  it("announces one banner, newest first, and counts the rest instead of stacking popups", () => {
    // The anti-shout law, painted: jobs end a second apart, and "+N more" is one honest sentence
    // where silence about the others is not. The fold puts the newest first; the banner trusts it.
    const html = render([notice("q_new", "done"), notice("q_old", "failed"), notice("q_old2", "cancelled")]);
    expect(html).toContain("+2 more");
    expect(html.match(/class="queue-banner-kind/g)).toHaveLength(1);
    expect(html).toContain('data-kind="done"');
  });

  it("offers read it only when there is a conversation still there to open", () => {
    // The v17 SET NULL law in the popup: a deleted worker transcript leaves the row's sentence
    // standing and takes the load path away — and the banner draws no button for a path gone.
    expect(render([notice("q_a", "done")])).toContain(">read it<");
    expect(render([notice("q_a", "done", { conversation_id: "" })])).not.toContain("read it");
  });

  it("announces and answers nothing: its buttons open things, and only one forgets the shout", () => {
    // No allow/deny here — the approval card beside the transcript is the ask (ADR-176's law),
    // and this strip only names which job the card belongs to. Dismiss deletes nothing: the row
    // and its conversation stay, and the bubble says so where the cross is.
    const html = render([notice("q_a", "needs_you")]);
    expect(html).toContain(">jobs queue<");
    expect(html).toContain('aria-label="Dismiss this announcement"');
    expect(html).not.toMatch(/>allow<|>deny<|>cancel</);
    const dismissBubble = bubbleFor(html, /<button[^>]*aria-label="Dismiss this announcement"[^>]*>/);
    expect(dismissBubble).toContain("deletes nothing");
    expect(dismissBubble).toContain("any other announcement");
  });

  it("speaks to a screen reader as a live status, so the popup announces without being looked at", () => {
    // The ask was to BE aware: `role="status"` + `aria-live="polite"` is what says so over the
    // transcript, and the label names the band without every kind word doubling in it.
    const html = render([notice("q_a", "interrupted")]);
    expect(html).toContain('role="status"');
    expect(html).toContain('aria-live="polite"');
    expect(html).toContain('aria-label="Jobs queue announcement"');
    expect(html).toContain(">interrupted<");
  });

  it("describes every control it draws, in every ending it can announce", () => {
    for (const kind of ["done", "failed", "cancelled", "interrupted", "needs_you"] as const) {
      expect(untippedControls(render([notice("q_a", kind)]))).toEqual([]);
      expect(
        untippedControls(render([notice("q_a", kind), notice("q_b", "done", { conversation_id: "" })])),
      ).toEqual([]);
    }
  });
});

/** The bubble a rendered control points at — the `bubbleFor` route `StatusBar.test.tsx` states. */
function bubbleFor(html: string, control: RegExp): string {
  const tag = control.exec(html);
  if (tag === null) throw new Error("the control was not rendered");
  const described = (/aria-describedby="([^"]*)"/.exec(tag[0]) ?? [])[1] ?? "";
  if (described === "") throw new Error("the control names no bubble");
  const open = new RegExp(`<span[^>]*id="${described}"[^>]*>`).exec(html);
  if (open === null) throw new Error(`no bubble with id ${described} was rendered`);
  const rest = html.slice(open.index + open[0].length);
  return rest.slice(0, rest.indexOf("</span>"));
}
