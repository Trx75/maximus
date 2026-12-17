import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { placeFor, shiftFor, sideFor, Tipped, tipId } from "./InfoTip";

/**
 * The placement decision, tested as arithmetic — because the window can only be one width at a time.
 *
 * The defect (ADR-079): a bubble is hidden by opacity and not by `visibility`, which is what keeps it
 * inside the accessible description, and an invisible bubble still takes part in layout. A `below`
 * bubble whose right edge lands past the window's edge therefore widens the whole window sideways with
 * nobody hovering and nothing painted. The outcome is measured in the real window by
 * `scripts/webview-probe.mjs`; what lives here is the table that outcome is derived from, at widths the
 * window on this machine is not sitting at.
 *
 * The numbers are measurements, not inventions: 2026-10-21 in the running window, every chip bubble
 * measures 243 px (the 36ch column at the shipped font size), the `skills` chip's wrapper starts at
 * x 1461 in a 1628 px window, the `memory` chip's at x 1171 in a 1320 px one, and the `jobs` chip's at
 * x 1385 — which is where a bubble ends exactly on the edge.
 *
 * The second defect, found 2026-10-22 by the same kind of measurement, is that the window is not the
 * only box a bubble can fall out of. Every drawer scrolls, and a scroll container clips: the tools
 * panel's `use this` sentence ran from x 1155 to x 1398 while the panel's box starts at x 1303, so
 * 148 px of it was never painted. `placeFor` guards the window's right edge and nothing else, so the
 * two functions below are the arithmetic for the rest of the box — `sideFor` for the side the control
 * is on, `shiftFor` for how far it has to slide. Their numbers are measurements too, all from
 * 2026-10-22 in the running window with the drawer open.
 */

describe("which side the bubble opens on", () => {
  it("keeps a below bubble that stays inside the window", () => {
    expect(placeFor("below", 243, 230, 1628)).toBe("below");
    // Exactly on the edge is inside. The question the measurement asks is "past the edge", not
    // "near it" — a bubble that ends at the window's last pixel widens nothing.
    expect(placeFor("below", 243, 1385, 1628)).toBe("below");
  });

  it("turns a below bubble that would end past the edge into a left-growing one", () => {
    // The `skills` chip at the width the report was made at: 1461 + 243 = 1704, 76 px past a 1628 px
    // window — the bubble that was the document's right edge before this fix.
    expect(placeFor("below", 243, 1461, 1628)).toBe("below-left");
    // The `memory` chip, the one the task is named for, at a 1320 px window.
    expect(placeFor("below", 243, 1171, 1320)).toBe("below-left");
  });

  it("does the same for a bubble the drawer rules have already flipped above its row", () => {
    // The vertical flip and the horizontal one are independent decisions; a bubble above a last row
    // still grows rightwards unless something says otherwise.
    expect(placeFor("above", 243, 1461, 1628)).toBe("above-left");
    expect(placeFor("above", 243, 230, 1628)).toBe("above");
  });

  it("never un-asks a call site that already said left", () => {
    // The settings, help and about chips state `below-left` themselves. A window wide enough for
    // them to have grown rightwards is not entitled to second-guess that, and flipping them back
    // would move the overflow question to the side the call site had closed.
    expect(placeFor("below-left", 243, 230, 1628)).toBe("below-left");
    expect(placeFor("above-left", 243, 230, 1628)).toBe("above-left");
  });

  it("keeps the request when there is nothing measured to decide with", () => {
    // A control inside a closed drawer has no box, and a test that renders to a string has no layout
    // at all. A flip invented from a zero would be a guess about a window nobody has looked at.
    expect(placeFor("below", 0, 1171, 1320)).toBe("below");
    expect(placeFor("below", 243, 1171, 0)).toBe("below");
  });
});

describe("which side of its control the bubble sits on, once a drawer is in the way", () => {
  it("turns a bubble below a row that the drawer cuts off to above that row", () => {
    // A settings row near the bottom of the settings drawer, hovered with the drawer scrolled to the
    // bottom: the row spans y 1024 to y 1097, its sentence is 163 px tall, and the drawer's visible
    // region ends at y 1110. Below it would end at 1268, 158 px past the fold; above it starts at 853.
    expect(sideFor("below", 163, 1024, 1097, 117, 1110)).toBe("above");
    // The tools panel's search box, whose sentence is 308 px tall: below it ends at 1201 in a box that
    // ends at 1110, so the last two lines of the sentence were never painted.
    expect(sideFor("below-left", 308, 854, 885, 117, 1110)).toBe("above-left");
  });

  it("keeps the growth direction through that flip, because that half belongs to the call site", () => {
    // The whole point of the pair: a flip that answered "which side" by also answering "which way"
    // would overrule the one thing the call site knows.
    expect(sideFor("below-left", 163, 1024, 1097, 117, 1110)).toBe("above-left");
    // And the other direction, at a control near the top of the drawer where above is the cut-off side:
    // 163 px of bubble would start at y 29, above a box that starts at y 117.
    expect(sideFor("above-left", 163, 200, 273, 117, 1110)).toBe("below-left");
  });

  it("leaves a bubble alone when the side it was asked for fits", () => {
    // The composer's sentence, above a control at the bottom of a window 1110 px tall: 218 px of
    // bubble starting at y 822 is well inside, and moving it below would put it off the bottom edge.
    expect(sideFor("above", 218, 1048, 1075, 0, 1110)).toBe("above");
    // A row near the top of the drawer, where below has all the room in the world.
    expect(sideFor("below", 163, 200, 273, 117, 1110)).toBe("below");
  });

  it("leaves a bubble alone when neither side fits, rather than trading one cut for another", () => {
    // A sentence taller than the drawer's whole visible region: 1200 px in a box 993 px tall. Below it
    // ends past the bottom, above it starts past the top, and the honest answer is the one asked for.
    expect(sideFor("below", 1200, 1024, 1097, 117, 1110)).toBe("below");
    expect(sideFor("above", 1200, 1024, 1097, 117, 1110)).toBe("above");
  });

  it("keeps the request when there is nothing measured to decide with", () => {
    // A control inside a closed drawer has no box, and a test that renders to a string has no layout.
    expect(sideFor("below", 0, 1024, 1097, 117, 1110)).toBe("below");
    expect(sideFor("below", 163, 1024, 1097, 0, 0)).toBe("below");
  });
});

describe("how far a bubble slides sideways to stay inside the box that clips it", () => {
  it("pushes a left-growing bubble in from the left edge of its drawer", () => {
    // The reported case, as it measured before the call site was fixed: the `use this` sentence grew
    // leftwards from the button's right edge at x 1398 to x 1155, and the tools panel's box starts at
    // x 1303 — so 148 px of it was never painted and the transcript showed through the gap.
    expect(shiftFor(1155, 243, 1303, 1763)).toBe(148);
    // The `jobs` and `skills` refresh buttons, both 162 px out of their drawer, and the skill form's
    // `add` button at 144 px, and the memory panel's `remember` button at 57 px.
    expect(shiftFor(1041, 242, 1203, 1763)).toBe(162);
    expect(shiftFor(1059, 243, 1203, 1763)).toBe(144);
    expect(shiftFor(1246, 242, 1303, 1763)).toBe(57);
  });

  it("pulls a right-growing bubble back from the right edge instead", () => {
    // The mirror case: a bubble that starts inside and runs 80 px past the box's right edge.
    expect(shiftFor(1600, 243, 1303, 1763)).toBe(-80);
  });

  it("does nothing to a bubble that already fits", () => {
    // The `use this` button after its call site stopped asking for a left-growing bubble: x 1324 to
    // x 1567, inside a panel that runs from x 1303 to x 1763.
    expect(shiftFor(1324, 243, 1303, 1763)).toBe(0);
    // Exactly on either edge is inside, which is the same reading `placeFor` takes of the window.
    expect(shiftFor(1303, 243, 1303, 1763)).toBe(0);
    expect(shiftFor(1520, 243, 1303, 1763)).toBe(0);
  });

  it("keeps the first word when the box is narrower than the bubble", () => {
    // Both edges cannot be satisfied at once here, and the left one wins: a bubble whose tail is cut
    // still says what it was sent to say, and one whose head is cut says nothing.
    expect(shiftFor(1150, 243, 1203, 1300)).toBe(53);
  });

  it("keeps the request when there is nothing measured to decide with", () => {
    expect(shiftFor(1155, 0, 1303, 1763)).toBe(0);
    expect(shiftFor(1155, 243, 0, 0)).toBe(0);
  });
});

describe("the id a control's sentence is filed under", () => {
  it("leaves a name that needs no cleaning exactly as it is", () => {
    // Not a detail: the stylesheet (`theme.css`, the `:has()` rules that hide a chip's bubble behind
    // its panel) and three probes name these ids literally. A scheme that rewrote them would break
    // rules that have nothing to do with this function.
    expect(tipId("chip_memory")).toBe("tip_chip_memory");
    expect(tipId("mcp_registry_use")).toBe("tip_mcp_registry_use");
    expect(tipId("composer_attachment_remove_0")).toBe("tip_composer_attachment_remove_0");
  });

  it("separates two names that flatten to the same id", () => {
    // The reachable case, and the reason this is not left as a one-line sanitizer: the interpolated
    // call sites carry a name this file never sees — `mcp_${name}_bring_back` and
    // `mcp_registry_${hit.registry_name}_use` take a server name a person typed or a registry
    // published, and `web.search` and `web_search` are both legal names for a server. Two tooltips
    // sharing an `id` means the second row's `aria-describedby` reads the first row's sentence.
    // The render audit cannot catch it: `tipAudit` collects tooltip ids into a set, so a duplicated
    // id still looks like it resolves.
    expect(tipId("mcp_web.search_bring_back")).not.toBe(tipId("mcp_web_search_bring_back"));
    expect(tipId("mcp_@modelcontextprotocol/server-use")).not.toBe(
      tipId("mcp_@modelcontextprotocol_server-use"),
    );
  });

  it("gives one name one id, however many times it is asked", () => {
    // A digest that moved between renders would rewrite `aria-describedby` on a live control, and a
    // probe could not name the bubble it was hovering.
    expect(tipId("mcp_@modelcontextprotocol/server-use")).toBe(
      tipId("mcp_@modelcontextprotocol/server-use"),
    );
  });

  it("keeps the id inside what an HTML id can hold", () => {
    // `aria-describedby` is a bare id reference, so anything outside this set is a description that
    // silently stops resolving.
    for (const key of ["mcp_@modelcontextprotocol/server-use", "a b", "résumé", ""]) {
      expect(tipId(key), key).toMatch(/^tip_[A-Za-z0-9_-]+$/);
    }
  });
});

describe("the markup a call site gets before any window has measured anything", () => {
  it("carries the requested side, so the sentence is findable without a layout", () => {
    // The server render is what every panel test in this project uses, and what the accessibility
    // audit reads. The measurement is a refinement of the painted position, never a condition on the
    // bubble existing — a bubble the window has not placed yet is still a description.
    const html = renderToStaticMarkup(
      <Tipped id={tipId("chip_memory")} text="What this assistant remembers about you.">
        <button type="button">memory</button>
      </Tipped>,
    );
    expect(html).toContain('aria-describedby="tip_chip_memory"');
    expect(html).toContain('id="tip_chip_memory"');
    expect(html).toContain('data-place="below"');
  });
});
