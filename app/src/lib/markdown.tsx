import { Fragment, useMemo, useState, type ReactNode } from "react";
import { Tipped, tipId } from "../components/InfoTip";
import { useCopy } from "./copy";

/**
 * The model's Markdown, drawn as elements rather than printed as characters.
 *
 * Before this file existed the transcript did `{"{message.text}"}` into a `<div>`, so a reply
 * containing a code fence showed the backticks and nothing else: the code arrived, and looked
 * like the model had refused to format it. This renders the subset the model actually uses —
 * fences, inline code, headings, lists, quotes, rules, tables, emphasis, links — and nothing
 * else, because a Markdown renderer is only as safe as the subset it agrees to implement.
 *
 * Three rules hold the whole thing:
 *
 * * **No HTML.** There is no `dangerouslySetInnerHTML` here and no path from a character in the
 *   text to a node the browser interprets. A `<script>` tag in a reply renders as the six
 *   characters it is, because every piece of text reaches React as a string child.
 * * **No network.** No dependency, no fetch, no image loading. `![alt](url)` is reported as a
 *   thing that was not loaded rather than loaded: the CSP in `tauri.conf.json` allows `img-src
 *   'self' data:` precisely so a page's content cannot phone home from the transcript.
 * * **No navigation.** The webview is granted no Tauri capabilities (capabilities/default.json),
 *   so it has no way to open a browser, and letting an `<a href>` navigate the main window would
 *   replace the application with whatever a model decided to link to. Links are therefore
 *   ordinary anchors in a browser and *addresses shown to you* in the shell — see `Link`.
 *
 * The parser is two passes over lines: blocks, then inline runs inside a block. It is about 200
 * lines rather than a CommonMark implementation, and the cases it deliberately does not have are
 * listed at the bottom of this file.
 */

// ------------------------------------------------------------------- block grammar

const FENCE = /^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`]*)[ \t]*$/;
const HEADING = /^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$/;
const RULE = /^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$/;
const QUOTE = /^ {0,3}>[ \t]?(.*)$/;
const BULLET = /^(\s*)([-*+])[ \t]+(.*)$/;
const NUMBERED = /^(\s*)(\d{1,9})[.)][ \t]+(.*)$/;
const TABLE_SEPARATOR = /^[ \t]*\|?[ \t]*:?-{1,}:?[ \t]*(\|[ \t]*:?-{1,}:?[ \t]*)+\|?[ \t]*$/;

/**
 * How deep one block may sit inside another of its own kind.
 *
 * Both recursive paths in this file — a quote whose body is parsed again, and a list item whose
 * deeper-indented neighbours become a list inside it — are driven entirely by characters in the
 * text. A reply that opens with four thousand `>` on one line, or with a list indented one space
 * deeper on every line, asks for four thousand nested `<blockquote>` elements, and the parser runs
 * out of stack on the way there. That is not a cosmetic failure: the fault is a `RangeError`
 * thrown during render, which `main.tsx`'s boundary turns into "interface fault — reload the
 * window" over the whole application, for a message nobody asked to see.
 *
 * Eight is more nesting than a chat reply has ever used, and it is the same bound on both paths so
 * a person can learn it once. Past the bound the characters stop being structure and are printed
 * as what they are: the parser stops *reading* the markers, it does not delete them.
 */
const MAX_NEST_DEPTH = 8;

type Align = "left" | "center" | "right";

interface ListItem {
  text: string;
  children: Block[];
}

type Block =
  | { kind: "paragraph"; lines: string[] }
  | { kind: "code"; lang: string; lines: string[]; open: boolean }
  | { kind: "heading"; level: number; text: string }
  | { kind: "rule" }
  | { kind: "quote"; lines: string[] }
  | { kind: "list"; ordered: boolean; items: ListItem[] }
  | { kind: "table"; header: string[]; align: Align[]; rows: string[][] };

/** True when `line` closes a fence opened with `marker` (at least as many of them). */
function closesFence(line: string, marker: string, length: number): boolean {
  const match = /^ {0,3}(`+|~+)[ \t]*$/.exec(line);
  return match !== null && match[1][0] === marker && match[1].length >= length;
}

/** Does this line start a block, i.e. end the paragraph we are collecting? */
function startsBlock(line: string): boolean {
  return (
    FENCE.test(line) ||
    HEADING.test(line) ||
    RULE.test(line) ||
    QUOTE.test(line) ||
    BULLET.test(line) ||
    NUMBERED.test(line)
  );
}

function splitRow(line: string): string[] {
  const body = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < body.length; i += 1) {
    if (body[i] === "\\" && body[i + 1] === "|") {
      current += "|";
      i += 1;
    } else if (body[i] === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += body[i];
    }
  }
  cells.push(current.trim());
  return cells;
}

function alignments(separator: string[]): Align[] {
  return separator.map((cell) => {
    const left = cell.startsWith(":");
    const right = cell.endsWith(":");
    if (left && right) return "center";
    if (right) return "right";
    return "left";
  });
}

/**
 * Nested list items, built from the indentation the source used.
 *
 * A deeper-indented item becomes a list inside the item before it, one level at a time: the
 * model writes `- a\n  - b` and the transcript shows two levels. Anything deeper than the
 * levels it actually used is read as flat, which is what a wrong indent means in practice.
 */
function buildList(
  raw: { indent: number; text: string }[],
  pos: number,
  indent: number,
  depth: number,
): ListItem[] {
  const items: ListItem[] = [];
  while (pos < raw.length && raw[pos].indent >= indent) {
    // The bound counts the lists that exist, so the question is asked about the one about to be
    // opened, not about this one. Past the bound the deeper items join this list instead of opening
    // another — the same flattening `buildList` already does for an indent that goes down, so the
    // text is all still there, one level shallower. See `MAX_NEST_DEPTH` for why there is a bound.
    if (raw[pos].indent > indent && depth + 1 < MAX_NEST_DEPTH) {
      const nested = buildList(raw, pos, raw[pos].indent, depth + 1);
      const parent = items[items.length - 1];
      if (parent) parent.children.push({ kind: "list", ordered: false, items: nested });
      // The nested call consumed everything at that deeper indent, so step past it.
      while (pos < raw.length && raw[pos].indent > indent) pos += 1;
      continue;
    }
    items.push({ text: raw[pos].text, children: [] });
    pos += 1;
  }
  return items;
}

function parseBlocks(lines: string[], depth = 0): Block[] {
  const blocks: Block[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (line.trim() === "") {
      i += 1;
      continue;
    }

    const fence = FENCE.exec(line);
    if (fence) {
      const marker = fence[1][0];
      const body: string[] = [];
      i += 1;
      let closed = false;
      while (i < lines.length) {
        if (closesFence(lines[i], marker, fence[1].length)) {
          closed = true;
          i += 1;
          break;
        }
        body.push(lines[i]);
        i += 1;
      }
      // `open` is the streaming case: a fence the model has not finished yet. It renders as a
      // code block immediately, so the text arrives as code instead of flashing as prose and
      // snapping into a block when the closing backticks land.
      if (!closed && body.length > 0 && body[body.length - 1] === "") {
        // Splitting on the newline the model typed leaves an empty line that is not content, and
        // inside a `<pre>` an empty line is a blank line the reply did not write. CommonMark
        // drops one final newline from fenced content for the same reason.
        body.pop();
      }
      blocks.push({ kind: "code", lang: fence[2] ?? "", lines: body, open: !closed });
      continue;
    }

    const heading = HEADING.exec(line);
    if (heading) {
      blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] });
      i += 1;
      continue;
    }

    if (RULE.test(line)) {
      blocks.push({ kind: "rule" });
      i += 1;
      continue;
    }

    if (QUOTE.test(line)) {
      const first = i;
      const body: string[] = [];
      while (i < lines.length && QUOTE.test(lines[i])) {
        body.push((QUOTE.exec(lines[i]) as RegExpExecArray)[1]);
        i += 1;
      }
      if (depth >= MAX_NEST_DEPTH) {
        // The lines go back as they were written, markers and all. Stripping the marker and then
        // refusing to nest would lose characters the reply contains, and the paragraph loop below
        // cannot be reached with a quote line: `startsBlock` would stop it at zero lines and the
        // cursor would never move.
        blocks.push({ kind: "paragraph", lines: lines.slice(first, i) });
        continue;
      }
      blocks.push({ kind: "quote", lines: body });
      continue;
    }

    if (BULLET.test(line) || NUMBERED.test(line)) {
      const ordered = NUMBERED.test(line);
      const raw: { indent: number; text: string }[] = [];
      while (i < lines.length) {
        const item = (ordered ? NUMBERED : BULLET).exec(lines[i]);
        if (!item) break;
        raw.push({ indent: item[1].replace(/\t/g, "    ").length, text: item[3] });
        i += 1;
      }
      blocks.push({ kind: "list", ordered, items: buildList(raw, 0, raw[0].indent, depth) });
      continue;
    }

    // A table is a header row with pipes and a separator row under it. Both are required, which
    // is what stops a sentence containing a `|` from becoming a one-row table.
    if (line.includes("|") && i + 1 < lines.length && TABLE_SEPARATOR.test(lines[i + 1])) {
      const header = splitRow(line);
      const align = alignments(splitRow(lines[i + 1]));
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
        rows.push(splitRow(lines[i]));
        i += 1;
      }
      blocks.push({ kind: "table", header, align, rows });
      continue;
    }

    const paragraph: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !startsBlock(lines[i]) &&
      !(paragraph.length > 0 && lines[i].includes("|") && i + 1 < lines.length && TABLE_SEPARATOR.test(lines[i + 1]))
    ) {
      paragraph.push(lines[i]);
      i += 1;
    }
    if (paragraph.length > 0) blocks.push({ kind: "paragraph", lines: paragraph });
  }

  return blocks;
}

// ------------------------------------------------------------------ inline grammar

/**
 * A URL this app is willing to make clickable.
 *
 * The scheme is checked against an allow-list rather than against a deny-list, because the
 * deny-list is the one that has to be complete: `javascript:`, `data:`, `vbscript:` and a
 * protocol-relative `//host` (which inherits whatever scheme the page is on) all reach for the
 * local machine, and a model repeating a link it found on a page is not a source of safe URLs.
 * Control characters are refused outright rather than stripped — `java\tscript:` is how a
 * prefix check gets pasted around.
 */
export function safeHref(raw: string): string | null {
  const url = raw.trim();
  if (url === "") return null;
  // eslint-disable-next-line no-control-regex -- refusing control characters is the point
  if (/[\u0000-\u0020\u007f<>"]/.test(url)) return null; // control characters are refused, not stripped
  return /^https?:\/\//i.test(url) || /^mailto:/i.test(url) ? url : null;
}

interface Rule {
  re: RegExp;
  build: (match: RegExpExecArray) => ReactNode;
}

const RULES: Rule[] = [
  {
    // An escape first, so `\*` and `\[` reach the text as the character itself and never as
    // markup. It also has to be first in this list, because it matches at the backslash — one
    // character before the marker it is neutralising.
    re: /\\([\\`*_{}[\]()#+\-.!>~|])/g,
    build: (match) => match[1],
  },
  {
    re: /(`+)[^`]*?\1/g,
    build: (match) => (
      <code className="inline-code">
        {match[0].slice(match[1].length, -match[1].length).replace(/^ | $/g, "")}
      </code>
    ),
  },
  {
    re: /!\[[^\]]*\]\(\s*[^)\s]+(?:\s+"[^"]*")?\)/g,
    build: (match) => (
      <span className="refused-media" title="this app loads no images from the network">
        {/\[([^\]]*)\]/.exec(match[0])?.[1] || "image"}
      </span>
    ),
  },
  {
    re: /\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\)/g,
    // A written link's label is prose, so it is parsed. An autolink's label is the address
    // itself, and must not be: parsing it would match the address rule again inside the link
    // built from it, which is an infinite regress that ends in an out-of-memory renderer.
    build: (match) => <Link href={match[2]} label={parseInline(match[1])} />,
  },
  {
    re: /<((?:https?|mailto):[^<>\s]+)>/g,
    build: (match) => <Link href={match[1]} label={match[1]} />,
  },
  {
    re: /https?:\/\/[^\s<>"'`)\]}]+[^\s<>"'`)\]},.;:!?]/g,
    build: (match) => <Link href={match[0]} label={match[0]} />,
  },
  {
    re: /\*\*[^*\n]+\*\*|__[^_\n]+__/g,
    build: (match) => <strong>{parseInline(match[0].slice(2, -2))}</strong>,
  },
  { re: /~~[^~\n]+~~/g, build: (match) => <s>{parseInline(match[0].slice(2, -2))}</s> },
  {
    // Single-marker emphasis, with the word-boundary guards that keep `snake_case` and
    // `a * b` from becoming italics. Inside a code span this rule never runs, because the
    // code-span rule matched earlier and consumed the text.
    re: /(^|[\s([{])[*_](?=[^\s*_])[^*_\n]+(?<=[^\s*_])[*_](?![\w*_])/g,
    build: (match) => {
      // `match[1]` is the boundary the guard needed — it is not part of the emphasis, and it is
      // why the slice starts after it rather than at the marker.
      const body = match[0].slice(match[1].length + 1, -1);
      return <em>{parseInline(body)}</em>;
    },
  },
];

/** The earliest match of any rule, so plain text before it is emitted untouched. */
function parseInline(src: string): ReactNode[] {
  const out: ReactNode[] = [];
  let rest = src;
  // A belt-and-braces stop for a rule that matches without consuming: a transcript that stops
  // rendering is better than a window that stops responding.
  for (let guard = 0; guard < 500 && rest.length > 0; guard += 1) {
    let best: { index: number; end: number; node: ReactNode } | null = null;
    for (const rule of RULES) {
      rule.re.lastIndex = 0;
      const match = rule.re.exec(rest);
      if (!match) continue;
      if (best === null || match.index < best.index) {
        best = { index: match.index, end: match.index + match[0].length, node: rule.build(match) };
      }
    }
    if (best === null) {
      out.push(rest);
      return out;
    }
    if (best.index > 0) out.push(rest.slice(0, best.index));
    // Everything this returns goes into an array, and React wants array children keyed. A
    // Fragment is the cheapest key holder that renders nothing of its own — the markup the
    // transcript produces is the same with it as without it.
    out.push(<Fragment key={`run-${guard}`}>{best.node}</Fragment>);
    if (best.end === best.index) {
      out.push(rest[best.index]);
      rest = rest.slice(best.index + 1);
      continue;
    }
    rest = rest.slice(best.end);
  }
  if (rest.length > 0) out.push(rest);
  return out;
}

// -------------------------------------------------------------------------- links

/** True in the Tauri shell, where the webview has no capability that opens a browser. */
function inShell(): boolean {
  return typeof window !== "undefined" && (window as { __MAXIMUS__?: unknown }).__MAXIMUS__ !== undefined;
}

/**
 * One link.
 *
 * In a browser this is an ordinary anchor with `rel="noreferrer noopener"`. In the shipping
 * shell it is a control that says what it can actually do: the webview is granted no Tauri
 * capabilities, so there is no browser to open, and an `<a href>` that was allowed to work
 * would navigate the main window away from the application. So the click is prevented and the
 * address is shown, as text you can select and copy. That is a smaller promise than a link,
 * and it is the one this shell can keep.
 *
 * `label` arrives already parsed. It is not parsed *here*, because for an autolink the label is
 * the address, and running the address rules over the address would build a link inside the link
 * inside the link until the process ran out of memory.
 */
function Link({ href, label }: { href: string; label: ReactNode }) {
  const [shown, setShown] = useState(false);
  const safe = safeHref(href);

  if (safe === null) {
    return (
      <span className="refused-link" title="this app will not open that address">
        {label}{" "}
        {/* The space is in the document, not in a stylesheet: a refused link is the one place
            where two pieces of text meet that a person has to tell apart by eye — the words they
            were shown, and the address they were not. `margin-left` would separate them on screen
            and leave a screen reader reading "clickjavascript:alert". */}
        <span className="refused-link-url">{href}</span>
      </span>
    );
  }

  return (
    <>
      <a
        className="md-link"
        href={safe}
        title={safe}
        rel="noreferrer noopener"
        target="_blank"
        onClick={(event) => {
          if (!inShell()) return;
          event.preventDefault();
          setShown(true);
        }}
      >
        {label}
      </a>
      {shown ? (
        <span className="link-address" role="status">
          no browser from inside the app — <code>{safe}</code>
        </span>
      ) : null}
    </>
  );
}

// ----------------------------------------------------------------------- rendering

function CodeBlock({
  lang,
  lines,
  open,
  tipKey,
}: {
  lang: string;
  lines: string[];
  open: boolean;
  /** Which block this is, so its bubble has an id no other block shares. */
  tipKey: string;
}) {
  const text = lines.join("\n");
  // ADR-149: the copy/copied/not-copied state lives in lib/copy.ts now — the same semantics, the
  // same two-second owned reset, shared with the per-turn copy button in the transcript rather than
  // written twice.
  const { copied, copy: copyText } = useCopy();

  return (
    <div className="md-code" data-open={open || undefined}>
      <div className="md-code-head">
        <span className="md-code-lang">{lang === "" ? "code" : lang}</span>
        <Tipped
          id={tipId(`md_code_copy_${tipKey}`)}
          place="above-left"
          text={
            "Puts this block on the clipboard exactly as it is written here, including the lines " +
            "this panel is not showing you. Nothing is run and nothing is saved: the block is text " +
            "the model wrote, and pasting it somewhere is a decision made outside this window. If the " +
            "button says “not copied”, the clipboard itself refused — the block is still here to " +
            "select by hand."
          }
        >
          <button type="button" className="md-code-copy" onClick={() => copyText(text)}>
            {copied === "" ? "copy" : copied}
          </button>
        </Tipped>
      </div>
      <pre>
        <code>{text}</code>
        {open ? <span className="md-code-open"> …</span> : null}
      </pre>
    </div>
  );
}

function renderBlocks(blocks: Block[], keyOf: string, depth = 0): ReactNode[] {
  const rendered: ReactNode[] = [];

  blocks.forEach((block, index) => {
    const key = `${keyOf}-${index}`;
    switch (block.kind) {
      case "paragraph":
        rendered.push(
          <p key={key}>
            {block.lines.map((line, at) => (
              <span key={at}>
                {parseInline(line)}
                {at < block.lines.length - 1 ? <br /> : null}
              </span>
            ))}
          </p>,
        );
        break;
      case "code":
        rendered.push(
            <CodeBlock
              key={key}
              lang={block.lang}
              lines={block.lines}
              open={block.open}
              tipKey={key}
            />,
          );
        break;
      case "heading":
        // One element, sized by level: a chat bubble has no use for six heading scales, and an
        // `#` from the model should not become a banner taller than the message it belongs to.
        rendered.push(
          <span key={key} className="md-heading" data-level={block.level}>
            {parseInline(block.text)}
          </span>,
        );
        break;
      case "rule":
        rendered.push(<hr key={key} className="md-rule" />);
        break;
      case "quote":
        rendered.push(
          <blockquote key={key}>
            {renderBlocks(parseBlocks(block.lines, depth + 1), `${key}q`, depth + 1)}
          </blockquote>,
        );
        break;
      case "list":
        rendered.push(
          block.ordered ? (
            <ol key={key}>
              {block.items.map((item, at) => (
                <li key={at}>
                  {parseInline(item.text)}
                  {renderBlocks(item.children, `${key}-${at}`, depth + 1)}
                </li>
              ))}
            </ol>
          ) : (
            <ul key={key}>
              {block.items.map((item, at) => (
                <li key={at}>
                  {parseInline(item.text)}
                  {renderBlocks(item.children, `${key}-${at}`, depth + 1)}
                </li>
              ))}
            </ul>
          ),
        );
        break;
      case "table":
        rendered.push(
          <div key={key} className="md-table-scroll">
            <table className="md-table">
              <thead>
                <tr>
                  {block.header.map((cell, at) => (
                    <th key={at} style={{ textAlign: block.align[at] ?? "left" }}>
                      {parseInline(cell)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, at) => (
                  <tr key={at}>
                    {row.map((cell, column) => (
                      <td key={column} style={{ textAlign: block.align[column] ?? "left" }}>
                        {parseInline(cell)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>,
        );
        break;
    }
  });

  return rendered;
}

/**
 * Render one message as Markdown.
 *
 * Used for the assistant's words. The user's own words are *not* run through this: they are
 * shown exactly as typed, because the transcript is the record of what was said, and a `*` or a
 * `#` in something a person typed would otherwise change what the record appears to say.
 */
export function Markdown({ text }: { text: string }) {
  const blocks = useMemo(() => parseBlocks(text.split(/\r?\n/)), [text]);
  return <div className="md">{renderBlocks(blocks, "md")}</div>;
}

// Deliberately not implemented, so that the implemented part can be trusted:
//   * setext headings (`title` + `=====`), reference links (`[x][1]` with `[1]: url`), footnotes,
//     task-list checkboxes, definition lists, nested emphasis (`**a *b* c**` is one strong run),
//     HTML entities, and any inline or block HTML at all.
// Each of those is a parser with its own edge cases; none of them is what a local model's
// replies are made of. A construct that is not implemented is left as the text the model wrote,
// which is wrong in a visible way rather than wrong in a hidden one.
