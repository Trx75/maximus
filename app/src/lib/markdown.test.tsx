import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
// The same file twice, once as code and once as text: the second import is what lets a test
// assert that the renderer never reaches for the one React escape hatch that would make every
// rule below moot. `?raw` is Vite's own suffix, declared by the `vite/client` types this
// project already uses — no `@types/node` needed, and no path to resolve at test time.
import markdownSource from "./markdown.tsx?raw";
import { Markdown, safeHref } from "./markdown";
import { untippedControls } from "./tipAudit";

/**
 * Rendered to a string rather than mounted: there is no jsdom in this project's test setup, and
 * the claims worth making here are all about which elements the renderer emits and which it
 * refuses to emit. `renderToStaticMarkup` runs the same component tree, hooks included.
 */
function render(text: string): string {
  return renderToStaticMarkup(<Markdown text={text} />);
}

describe("markdown: blocks", () => {
  it("turns a fenced block into a code element labelled with its language", () => {
    const html = render("Here is the patch:\n```python\nprint(1)\n```\nIt applies cleanly.");
    expect(html).toContain('<span class="md-code-lang">python</span>');
    expect(html).toContain("<pre><code>print(1)</code></pre>");
    // The prose either side is still prose — a fence must not swallow the message.
    expect(html).toContain("Here is the patch:");
    expect(html).toContain("It applies cleanly.");
  });

  it("labels an unlabelled fence instead of leaving the head blank", () => {
    expect(render("```\nplain\n```")).toContain('<span class="md-code-lang">code</span>');
  });

  it("renders an unterminated fence as code that is still arriving", () => {
    // The streaming case: the model has typed the opening backticks and not the closing ones.
    // Showing it as code now is what stops the text flashing as prose and snapping into a block.
    const html = render("```python\nx = 1\n");
    expect(html).toContain('data-open="true"');
    expect(html).toContain('<span class="md-code-open">');
    expect(html).toContain("<code>x = 1</code>");
  });

  it("keeps the backticks out of a fence that closes with a longer run", () => {
    const html = render("````\n```\nnot closed\n````");
    expect(html).not.toContain("data-open");
    expect(html).toContain("<code>```\nnot closed</code>");
  });

  it("sizes a heading by its level rather than by a tag", () => {
    expect(render("## Setup")).toContain('<span class="md-heading" data-level="2">Setup</span>');
    expect(render("###### tiny")).toContain('data-level="6"');
    // A `#` with no space after it is a shell comment, not a heading.
    expect(render("#!/bin/sh\necho hi")).not.toContain("md-heading");
  });

  it("nests a list by the indentation the source used", () => {
    const html = render("- one\n  - nested\n- two");
    expect(html).toContain("<ul><li>one<ul><li>nested</li></ul></li><li>two</li></ul>");
  });

  it("keeps an ordered list ordered", () => {
    expect(render("1. first\n2. second")).toContain("<ol><li>first</li><li>second</li></ol>");
  });

  it("draws a table only when the separator row is there", () => {
    const html = render("| a | b |\n|---|--:|\n| 1 | 2 |");
    expect(html).toContain('<table class="md-table">');
    expect(html).toContain('<th style="text-align:left">a</th>');
    expect(html).toContain('<th style="text-align:right">b</th>');
    expect(html).toContain("<td style=\"text-align:right\">2</td>");
    // A sentence containing a pipe is a sentence, not a one-row table.
    expect(render("read a | b if you like")).not.toContain("<table");
  });

  it("quotes and rules become the elements they name", () => {
    expect(render("> quoted text")).toContain("<blockquote><p><span>quoted text</span></p></blockquote>");
    expect(render("before\n\n---\n\nafter")).toContain('<hr class="md-rule"/>');
  });

  it("stops nesting a quote at the bound and prints the rest of the markers", () => {
    // Both recursive paths are driven by characters in the text, and a reply can ask for thousands
    // of levels. The stack runs out during render, which the boundary in main.tsx turns into
    // "interface fault" over the whole application — so the bound is what keeps one pathological
    // message from taking the window down.
    const wall = ">".repeat(4_000) + " deep";
    const html = render(wall);
    expect((html.match(/<blockquote>/g) ?? []).length).toBe(8);
    // Nothing was deleted: past the bound the markers stop being structure and become text —
    // and text is what React escapes, which is the proof it is not being read as markup.
    expect(html).toContain("deep");
    expect(html).toContain("&gt;".repeat(4_000 - 8));
  });

  it("flattens a list indented deeper than the bound instead of running out of stack", () => {
    const staircase = Array.from({ length: 3_000 }, (_, at) => `${"  ".repeat(at)}- item`).join("\n");
    const html = render(staircase);
    expect((html.match(/<ul>/g) ?? []).length).toBe(8);
    expect((html.match(/<li>/g) ?? []).length).toBe(3_000);
  });

  it("keeps a line break inside a paragraph", () => {
    // Models use a single newline to mean "same thought, new line"; dropping it would rewrite
    // the reply. The renderer emits a break element and the container stops pre-wrapping.
    expect(render("one\ntwo")).toContain("<br/>");
  });
});

describe("markdown: inline", () => {
  it("renders inline code without interpreting what is inside it", () => {
    expect(render("run `git status` first")).toContain('<code class="inline-code">git status</code>');
    expect(render("`a * b`")).toContain('<code class="inline-code">a * b</code>');
    expect(render("`a * b`")).not.toContain("<em>");
  });

  it("renders strong and emphasis, and not the underscores in a name", () => {
    expect(render("**bold** and *italic*")).toContain("<strong>bold</strong>");
    expect(render("**bold** and *italic*")).toContain("<em>italic</em>");
    expect(render("snake_case and a * b")).not.toContain("<em>");
  });

  it("takes a backslash escape as the character itself", () => {
    const html = render("\\*not italic\\*");
    expect(html).not.toContain("<em>");
    expect(html).toContain("*not italic*");
  });

  it("links a bare URL a model typed", () => {
    const html = render("see https://example.com/x now");
    expect(html).toContain('<a class="md-link" href="https://example.com/x"');
    expect(html).toContain('rel="noreferrer noopener"');
  });

  it("does not re-parse the address of an autolink", () => {
    // The label of an autolink *is* the address. Parsing that label would match the address rule
    // again inside the link built from it — a link inside a link inside a link, until the
    // renderer ran out of memory. This test is that crash, written down.
    const html = render("https://example.com/a https://example.com/b");
    expect((html.match(/class="md-link"/g) ?? []).length).toBe(2);
  });

  it("uses the label of a written link, not its address", () => {
    expect(render("[the docs](https://example.com/docs)")).toContain(
      '<a class="md-link" href="https://example.com/docs" title="https://example.com/docs"',
    );
    expect(render("[the docs](https://example.com/docs)")).toContain(">the docs</a>");
  });
});

describe("markdown: what it refuses", () => {
  it("accepts only http, https and mailto addresses", () => {
    expect(safeHref("https://example.com/a")).toBe("https://example.com/a");
    expect(safeHref("http://localhost:8080")).toBe("http://localhost:8080");
    expect(safeHref("mailto:someone@example.com")).toBe("mailto:someone@example.com");
    expect(safeHref("javascript:alert(1)")).toBeNull();
    expect(safeHref("JaVaScRiPt:alert(1)")).toBeNull();
    expect(safeHref("data:text/html,hi")).toBeNull();
    expect(safeHref("vbscript:msgbox(1)")).toBeNull();
    expect(safeHref("file:///C:/Windows")).toBeNull();
    // Protocol-relative: inherits the page's own scheme, which here is a local file.
    expect(safeHref("//evil.example/x")).toBeNull();
    expect(safeHref("#section")).toBeNull();
    expect(safeHref("relative/path")).toBeNull();
    // Refused rather than stripped: this is how a prefix check gets pasted around.
    expect(safeHref("java\tscript:alert(1)")).toBeNull();
    expect(safeHref("https://example.com/a\nb")).toBeNull();
  });

  it("never makes an unsafe address clickable", () => {
    const html = render("[click me](javascript:void(0))");
    expect(html).not.toContain("<a ");
    expect(html).not.toContain("href=");
    expect(html).toContain('class="refused-link"');
    // The address is still shown: hiding it would leave a label promising something nobody can
    // tell the user not to type into a browser themselves.
    expect(html).toContain("click me");
    expect(html).toContain("javascript:void(0");
    // Separated in the document, not by a stylesheet: the two pieces of text have to stay two
    // pieces for someone reading them out loud as well as for someone reading them.
    expect(html).toMatch(/click me <span class="refused-link-url">/);
  });

  it("refuses an autolinked unsafe scheme too", () => {
    // The bare-URL rule only ever matches http(s), and the angle-bracket rule only matches the
    // three allowed schemes — so `<javascript:alert(1)>` has to stay text.
    const html = render("<javascript:alert(1)>");
    expect(html).not.toContain("<a ");
    expect(html).toContain("&lt;javascript:alert(1)&gt;");
  });

  it("loads no images, and says so where one was asked for", () => {
    const html = render("look: ![a cat](https://example.com/cat.png)");
    expect(html).not.toContain("<img");
    expect(html).toContain('class="refused-media"');
    expect(html).toContain(">a cat</span>");
  });

  it("leaves HTML as the characters it is", () => {
    const html = render('a <b>bold?</b> tag and <script>alert("x")</script>');
    expect(html).not.toContain("<b>");
    expect(html).not.toContain("<script>");
    expect(html).toContain("&lt;b&gt;");
    expect(html).toContain("&lt;script&gt;");
  });

  it("has no path from the text to raw markup", () => {
    // A source-level guard, because the dangerous thing about a Markdown renderer is the one
    // React escape hatch that would make every rule above moot. The checks are for the *uses* —
    // the attribute form, the property form — and not for the words: this file's own header
    // docstring names the thing it forbids, and a test that banned the word would fail on the
    // explanation that keeps it out.
    const source = markdownSource;
    expect(source).not.toContain("dangerouslySetInnerHTML=");
    expect(source).not.toContain(".innerHTML");
    expect(source).not.toContain(".outerHTML");
    expect(source).not.toContain("insertAdjacentHTML");
    expect(source).not.toContain("<img");
    expect(source).not.toContain("fetch(");
  });
});

describe("markdown: shape", () => {
  it("wraps one message in one container", () => {
    const html = render("just words");
    expect(html.startsWith('<div class="md">')).toBe(true);
    expect(html.endsWith("</div>")).toBe(true);
    expect(html).toContain("<p><span>just words</span></p>");
  });

  it("renders an empty message without inventing a block", () => {
    expect(render("")).toBe('<div class="md"></div>');
    expect(render("   \n  ")).toBe('<div class="md"></div>');
  });

  it("survives a reply that is one long line of near-markup", () => {
    // Not a style claim: a transcript that stops rendering is a transcript that cannot be read.
    const nasty = "*".repeat(400) + " _" + "~".repeat(400) + " `".repeat(99) + "[".repeat(50);
    expect(render(nasty).length).toBeGreaterThan(nasty.length);
  });
});

describe("markdown: the one control a block carries", () => {
  it("describes the copy button of every block, with an id of its own", () => {
    // A reply can hold several blocks, and a copy button whose bubble was shared between them would
    // describe one and point at another. The gate every panel runs is run here too, over two blocks at
    // once, and the count is asserted alongside it: two blocks, two tooltips, two ids.
    const html = render("```python\nprint(1)\n```\n\nwords\n\n```sh\necho 2\n```");
    expect(untippedControls(html)).toEqual([]);
    expect(html.match(/role="tooltip"/g)).toHaveLength(2);
    const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]);
    expect(new Set(ids).size).toBe(ids.length);
  });
});
