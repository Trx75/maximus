import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { RestartAsk } from "./RestartAsk";
import { duplicateTooltipIds, untippedControls } from "../lib/tipAudit";
import type { SettingDescription } from "../lib/protocol";

/**
 * The ask a close gesture raises over staged settings (ADR-150). What is pinned here is the ask's
 * claim: it names every waiting row in the settings panel's own vocabulary (`LABELS`, the running
 * value and the staged value as the banner prints them — one setting, one vocabulary), it counts in
 * the title, and it says plainly that `not now` retains rather than undoes. The counter-example that
 * a live row must never be named is pinned at the filter that feeds these props (pending.test.ts);
 * the component only ever sees the waiting set, so its test is the set as printed.
 */
function row(over: Partial<SettingDescription> & { path: string }): SettingDescription {
  return { value: "", source: "default", live: true, ...over };
}

const staged = row({
  path: "logging.max_bytes",
  value: 1_048_576,
  pending: 4_194_304,
  has_pending: true,
  live: false,
});
const engine = row({
  path: "llm.engine",
  value: "ollama",
  pending: "strata",
  has_pending: true,
  live: false,
});

function ask(props: Partial<Parameters<typeof RestartAsk>[0]> = {}) {
  return renderToStaticMarkup(
    <RestartAsk
      panel="settings"
      rows={[engine]}
      online
      restarting={false}
      onRestart={() => undefined}
      onNotNow={() => undefined}
      {...props}
    />,
  );
}

describe("the close-time restart ask (ADR-150)", () => {
  it("names the waiting row in the panel's own words, with both values", () => {
    const html = ask({ rows: [engine, staged] });
    // `inference engine` is the settings panel's own label for `llm.engine`, not a word invented
    // for the ask; the pair is the running value and the staged one, as the banner prints them.
    expect(html).toContain("inference engine");
    expect(html).toContain("<code>ollama</code>");
    expect(html).toContain("<code>strata</code>");
    expect(html).toContain("logging.max_bytes"); // no label invented for a path LABELS lacks
    expect(html).toContain("1048576");
    expect(html).toContain("4194304");
  });

  it("reads a staged table as a count, not as the file it is (ADR-158)", () => {
    // Measured 2026-11-09 in the person's own window, ask standing: this row printed its mapping
    // twice as raw JSON — 4 115 characters running, 4 152 staged — inside a 430px box, and the
    // report was "a kind of log or a json file that appears on top of the window". The ask was
    // correct to appear; only the words were wrong. ADR-157 made `mcp.classify` the first staged
    // field whose value is a mapping, and this is what a mapping earns from the display side.
    const table = Object.fromEntries(
      Array.from({ length: 92 }, (_, i) => [`corresync:tool_${i}`, "read-only"]),
    );
    const html = ask({ rows: [row({ path: "mcp.classify", value: {}, pending: table, has_pending: true, live: false })] });
    expect(html).toContain("mcp.classify");
    // The running process launched with no line from this app: the empty mapping is "not set",
    // and the staged one is counted, never dumped.
    expect(html).toContain("<code>not set</code>");
    expect(html).toContain("<code>92 entries</code>");
    // The wall is the check: not one tool name and not one brace reaches the page.
    expect(html).not.toContain("corresync:");
    expect(html).not.toContain('{"');
  });

  it("counts what it is asking about, and says not now keeps it", () => {
    const one = ask({ rows: [engine] });
    expect(one).toContain("1 setting still waiting for a restart");
    expect(one).not.toContain("settings still waiting");
    const two = ask({ rows: [engine, staged] });
    expect(two).toContain("2 settings still waiting for a restart");
    // The ask's promise from the person's own words: pressing no keeps the staged value.
    expect(two).toContain("keeps them staged");
    expect(two).toContain("nothing is lost");
    // And the panel the gesture came from is named, so the ask says which close it interrupted.
    expect(two).toContain("closing the settings panel does not undo these");
  });

  it("offers exactly the two answers, each with its bubble", () => {
    const html = ask();
    expect(html).toContain(">restart now</button>");
    expect(html).toContain(">not now</button>");
    expect(html).toContain('id="tip_close_ask_restart"');
    expect(html).toContain('id="tip_close_ask_later"');
    // (F2, 2026-11-12 audit) The dream panel's own restart bubble discloses that the restart
    // "stops any run in progress"; this ask offers the identical action (one frame, one effect)
    // and said nothing about it. The disclosure travels with the offer, not with the panel.
    expect(html).toContain("A run in progress is stopped by the restart");
    // The standing tip gates over this component's own markup (ADR-050).
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });

  it("refuses to offer the restart this window cannot deliver", () => {
    // Offline: `restart now` would send a frame this socket has no answer to; `not now` is a local
    // decision and stays clickable, because the close gesture must never be gated.
    const html = ask({ online: false });
    expect(html).toContain('class="close-ask__restart" disabled=""');
    expect(html).toContain(">not now</button>");
  });

  it("is a dialog that says it is one", () => {
    const html = ask();
    expect(html).toContain('role="dialog"');
    expect(html).toContain('aria-modal="true"');
    expect(html).toContain('aria-labelledby="close-ask-title"');
  });
});
