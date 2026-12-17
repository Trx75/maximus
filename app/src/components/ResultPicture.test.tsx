import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ResultPictureStrip, suggestedName, viewCaption } from "./ResultPicture";
import { ToolActivity } from "./ToolActivity";
import type { ToolImage } from "../lib/protocol";
import type { ChatMessage, ToolCallView } from "../state/reducer";

/**
 * Rendered to a string, like every other component test here — there is no jsdom in this project's
 * setup (`vitest.config.ts` sets no environment, so vitest runs in node).
 *
 * What a static render can settle is the two things that matter about untrusted bytes: what ends up
 * in `src`, and what is refused instead. What it cannot settle is the resampling — no canvas, no
 * `onLoad`, no natural size — and that gap is stated where the code is, and measured in the real
 * window by `scripts/webview-probe.mjs` rather than pretended away here.
 */
function render(images: ToolImage[]): string {
  return renderToStaticMarkup(
    <ResultPictureStrip images={images} origin={{ kind: "tool", tool: "windows-mcp_Screenshot" }} />,
  );
}

/** The same bytes, arriving as what an answer's own text points at (ADR-099). */
function renderAnswer(images: ToolImage[]): string {
  return renderToStaticMarkup(<ResultPictureStrip images={images} origin={{ kind: "answer" }} />);
}

const png: ToolImage = { mime: "image/png", data: "aGVsbG8=", size_bytes: 6 };

/**
 * The name the save dialog's box starts with (ADR-191). A pure function for the same
 * reason `viewCaption` is one: the enlarged view — where the `save…` button lives — is
 * React state a static render cannot reach, so the one claim of that button's row that
 * this tier can grade at all is the name it suggests. What the tier CANNOT grade is the
 * click itself and the native dialog behind it — no test presses that dialog, and the
 * route is graded at the door where it is decided: `ospick._safe_filename` and the
 * `pictures.save` wire tier on the backend side.
 */
describe("the name the save dialog starts with (ADR-191)", () => {
  it("names the tool, the place in the strip, and the picture's own extension", () => {
    expect(suggestedName(png, { kind: "tool", tool: "windows-mcp_Screenshot" }, 0)).toBe(
      "windows-mcp_screenshot-1.png",
    );
  });
  it("spells an svg the answer pointed at as svg, third in the strip", () => {
    const svg: ToolImage = { mime: "image/svg+xml", data: "PHN2Zz4=", size_bytes: 5 };
    expect(suggestedName(svg, { kind: "answer" }, 2)).toBe("answer-3.svg");
  });
  it("folds an unruly server name into filename characters", () => {
    expect(suggestedName(png, { kind: "tool", tool: "Blender MCP!!" }, 0)).toBe(
      "blender-mcp--1.png",
    );
    expect(suggestedName(png, { kind: "tool", tool: "" }, 1)).toBe("picture-2.png");
  });
  it("falls back to png for a mime the map does not know — defensive, the strip filters first", () => {
    const odd: ToolImage = { mime: "image/other", data: "AA==", size_bytes: 1 };
    expect(suggestedName(odd, { kind: "answer" }, 0)).toBe("answer-1.png");
  });
});

describe("the pictures a tool returned", () => {
  it("paints a png with a data: prefix this page added", () => {
    const html = render([png]);
    expect(html).toContain('<img src="data:image/png;base64,aGVsbG8="');
    expect(html).toContain('alt="windows-mcp_Screenshot returned a picture"');
  });

  it("paints an svg, because an image tag cannot run what it loads", () => {
    // The case the ask named: a chart the model drew, arriving as markup.
    expect(render([{ mime: "image/svg+xml", data: "PHN2Zz48L3N2Zz4=", size_bytes: 11 }])).toContain(
      '<img src="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="',
    );
  });

  it("refuses a type that is not a picture, and names the type it was refused", () => {
    const html = render([{ mime: "text/html", data: "PGgxPmhlbGxvPC9oMT4=", size_bytes: 15 }]);
    expect(html).not.toContain("<img");
    expect(html).toContain("text/html");
    expect(html).toContain("not a picture type this page loads");
  });

  it("never lets a scheme arrive from the server: the prefix is always this page's", () => {
    // A server that put a URL in the `data` field gets that string base64'd inside *our* prefix.
    // There is no path from a byte a subprocess chose to the scheme the browser reads.
    const html = render([{ mime: "image/png", data: "http://x.invalid/a.png", size_bytes: 20 }]);
    expect(html).toContain('src="data:image/png;base64,http://x.invalid/a.png"');
    expect(html).not.toContain('src="http://');
  });

  it("says nothing at all when there is nothing to say", () => {
    expect(render([])).toBe("");
  });

  it("paints the pictures it can and still reports the one it cannot", () => {
    const html = render([png, { mime: "application/pdf", data: "aGk=", size_bytes: 2 }]);
    expect(html).toContain('src="data:image/png;base64,aGVsbG8="');
    expect(html).toContain("application/pdf");
  });
});

describe("what the full-size view says under the picture", () => {
  // The enlarged view is React state a static render cannot open, so the sentence it prints is
  // pinned as a function instead. It is the only place this fact can be said: a hover bubble inside
  // the activity list is clipped by that list's own scroll box.
  it("names the tool, the size it arrived at, and the size it turned out to be", () => {
    expect(
      viewCaption({ kind: "tool", tool: "playwright_browser_take_screenshot" }, 45_826, {
        w: 1280,
        h: 720,
      }),
    ).toBe(
      "playwright_browser_take_screenshot · 45 KB · 1280×720 — the assistant was not shown this " +
        "picture, only told one was returned · click or press Escape to close",
    );
  });

  it("says the thing a person would otherwise assume, in the view where they are looking at it", () => {
    // Not a nicety: the model is handed a sentence about the picture and never the pixels, so a
    // person who cannot tell which of the two they are looking at will ask the assistant what the
    // screenshot says and get a confident answer out of thin air.
    expect(viewCaption({ kind: "tool", tool: "windows-mcp_Screenshot" }, 2_000, null)).toContain(
      "the assistant was not shown this picture",
    );
  });

  it("leaves out a size it does not have, rather than printing a zero", () => {
    const caption = viewCaption({ kind: "tool", tool: "some_tool" }, 0, null);
    expect(caption).toBe(
      "some_tool — the assistant was not shown this picture, only told one was returned · " +
        "click or press Escape to close",
    );
    expect(caption).not.toContain("0 ");
    expect(caption).not.toContain("×");
  });

  it("says who produced a picture the answer pointed at, which was not a tool call", () => {
    // ADR-099. The bytes arrive in the same shape and are painted the same way, so the caption is the
    // only place the difference can be told — and "a tool returned this" about a chart the reply drew
    // with a shell command would name a call that never happened.
    const caption = viewCaption({ kind: "answer" }, 28_700, { w: 1000, h: 600 });
    expect(caption).toBe(
      "in the answer · 28 KB · 1000×600 — the assistant wrote this path; it was never shown the " +
        "picture · click or press Escape to close",
    );
    expect(caption).not.toContain("returned");
  });
});

describe("the pictures an answer's own text points at (ADR-099)", () => {
  it("paints the same bytes, because the backend sent the same shape", () => {
    const html = renderAnswer([png]);
    expect(html).toContain('<img src="data:image/png;base64,aGVsbG8="');
    // No path anywhere in what reaches the page: the picture is bytes and a mime, and the alt says who
    // pointed at it. The file's own name never arrives at all.
    expect(html).toContain('alt="the answer points at this picture"');
    expect(html).not.toContain("nutella_prix");
    expect(html).not.toContain("file:");
  });

  it("does not claim a tool produced it", () => {
    const html = renderAnswer([png]);
    expect(html).not.toContain("windows-mcp_Screenshot");
    expect(html).toContain('aria-label="enlarge the picture this answer points at"');
  });
});

describe("which surface shows the picture a call returned (ADR-074)", () => {
  const row: ToolCallView = {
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

  /** The answer box this turn has on screen — the place the person asked for the picture to be. */
  const answer: ChatMessage[] = [
    { id: "u_1", role: "user", text: "screenshot the page", turnId: "t_alpha", streaming: false, startedAt: 900 },
    { id: "a_1", role: "assistant", text: "here it is", turnId: "t_alpha", streaming: false, startedAt: 950 },
  ];

  it("hangs the picture off the row when the turn has no answer box to put it in", () => {
    // The case the row keeps: a run the clock started, or a turn this window joined mid-flight. There
    // is no box in the transcript for it, and a picture with nowhere else to go must not be dropped.
    const html = renderToStaticMarkup(<ToolActivity calls={[row]} messages={[]} />);
    expect(html).toContain("windows-mcp_Screenshot");
    expect(html).toContain("88 ms");
    expect(html).toContain('src="data:image/png;base64,aGVsbG8="');
    // Inside the `<li>`, not after the list: the strip is part of the row's own markup.
    expect(html.indexOf("<img")).toBeLessThan(html.indexOf("</li>"));
  });

  it("draws no picture in the row once the answer box is showing it", () => {
    // The same rule read from the same messages, from the other side: one picture, painted once.
    // The row still names the call and its duration — what leaves is only the picture.
    const html = renderToStaticMarkup(<ToolActivity calls={[row]} messages={answer} />);
    expect(html).not.toContain("<img");
    expect(html).toContain("windows-mcp_Screenshot");
    expect(html).toContain("88 ms");
  });

  it("keeps the picture on the row for a turn whose box belongs to someone else", () => {
    // A box from another turn is not this call's box. Matching on the tool name, or on "there is an
    // assistant message somewhere", would move a screenshot into an unrelated reply.
    const other: ChatMessage[] = [{ ...answer[1], id: "a_2", turnId: "t_beta" }];
    expect(renderToStaticMarkup(<ToolActivity calls={[row]} messages={other} />)).toContain(
      'src="data:image/png;base64,aGVsbG8="',
    );
  });

  it("draws no picture markup for a call that returned none", () => {
    const without: ToolCallView = { ...row, images: undefined };
    expect(renderToStaticMarkup(<ToolActivity calls={[without]} messages={[]} />)).not.toContain("<img");
  });
});
