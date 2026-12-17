import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { CoreView } from "./CoreView";
import { CORE_STYLES } from "../core/scene";
import type { CoreState } from "../state/reducer";
import { untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — the same reason as `PerfPanel.test.tsx`: there is no
 * jsdom in this project's test setup. Everything here is about which elements the HUD emits and
 * what is marked selected; what a click *does* to the renderer is measured in the real window by
 * `scripts/hud-probe.mjs`, which is the only place a WebGL context exists.
 */
function render(coreState: CoreState, style: string): string {
  return renderToStaticMarkup(
    <CoreView
      coreState={coreState}
      detail="qwen3.8-flash-next-iq3_s"
      coreStyle={style as never}
      onCoreStyle={() => undefined}
      registerHandle={() => undefined}
    />,
  );
}

describe("the core panel", () => {
  it("carries the style it was given, so the stylesheet can paint it", () => {
    expect(render("idle", "hal")).toContain('data-style="hal"');
    expect(render("idle", "futurist")).toContain('data-style="futurist"');
  });

  it("offers every style the renderer knows how to build, in one list", () => {
    const html = render("idle", "hologram");
    for (const choice of CORE_STYLES) {
      expect(html).toContain(`value="${choice.id}"`);
      expect(html).toContain(`>${choice.label}<`);
    }
    // A fourth option here would be a picker promising a look the scene cannot draw.
    expect(html.match(/<option/g)).toHaveLength(CORE_STYLES.length);
  });

  it("marks the current style selected rather than leaving the list on whatever the browser likes", () => {
    // `selected` on the option, not `value` on the select: static markup is what a screen reader
    // and a re-read of the page both see, and only the option carries the mark.
    const selected = (html: string) =>
      [...html.matchAll(/<option value="([a-z]+)"[^>]*\sselected(?:="")?>/g)].map((m) => m[1]);
    expect(selected(render("idle", "hal"))).toEqual(["hal"]);
    expect(selected(render("idle", "futurist"))).toEqual(["futurist"]);
  });

  it("says the phase in words, in the element the plate is painted under", () => {
    const html = render("thinking", "hologram");
    expect(html).toContain('class="core-phase" data-phase="thinking"');
    expect(html).toContain("reasoning");
    expect(html).toContain('class="core-detail"');
    expect(html).toContain("qwen3.8-flash-next-iq3_s");
  });

  it("labels the picker, because a bare dropdown in a corner is not a control a reader can find", () => {
    expect(render("idle", "hologram")).toContain('aria-label="core style"');
  });

  it("points it at a bubble, like every other control in the window", () => {
    // The one control whose bubble is not wrapped around it — the picker is absolutely positioned in
    // the corner of the panel, so the bubble is anchored to the same corner in the stylesheet instead.
    // That is exactly the kind of arrangement that quietly stops describing anything, so the same gate
    // that covers the wrapped controls covers this one.
    expect(untippedControls(render("idle", "hologram"))).toEqual([]);
  });
});
