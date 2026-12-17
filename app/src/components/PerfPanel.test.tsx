import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { PerfPanel, sparkPaths } from "./PerfPanel";
import { derivePerf, initialState, type MaximusState } from "../state/reducer";
import type { PerfSeries, PerfStatus } from "../lib/protocol";

/**
 * Rendered to a string rather than mounted — the same reason as `lib/markdown.test.tsx`: there is
 * no jsdom in this project's test setup, and every claim here is about which elements the panel
 * emits, which it leaves out, and what it puts in the `d` of a graph.
 */
function render(state: MaximusState): string {
  return renderToStaticMarkup(<PerfPanel perf={derivePerf(state)} />);
}

const NO_SERIES: PerfSeries = {
  decode_tok_s: [],
  prefill_tok_s: [],
  gpu_util: [],
  vram_used_gib: [],
  gpu_temp_c: [],
  gpu_power_w: [],
  cpu_pct: [],
  disk_read_mb_s: [],
  ram_used_gib: [],
  pcie_rx_mb_s: [],
};

/** A reading shaped like the payload measured off Strata 0.1.43 on 2026-10-17. */
const READING: PerfStatus = {
  reachable: true,
  model: "qwen3.8-flash-next-iq3_s",
  version: "0.1.43",
  gpu_name: "NVIDIA GeForce RTX 4090",
  engine_state: "generating",
  phase: "writing a tool call",
  generated: 1608,
  decode_tok_s: 119.6,
  prefill_tok_s: 3756.5,
  gpu_util: 99,
  gpu_temp_c: 42,
  gpu_power_w: 223.31,
  gpu_power_limit_w: 480,
  vram_used_gib: 23.55,
  vram_total_gib: 23.99,
  cpu_pct: 57.2,
  ram_used_gib: 110.19,
  ram_total_gib: 255.89,
  disk_read_mb_s: 2.78,
  disk_write_mb_s: 0.39,
  pcie_rx_mb_s: 10458.09,
  context_used: 154467,
  context_max: 262144,
  history: { ...NO_SERIES, gpu_util: [97, 98, 99, 99] },
  sample_period_s: 1.004,
  window_s: 60.2,
  latency_ms: 9.3,
};

function stateWith(over: Partial<PerfStatus>): MaximusState {
  return { ...initialState, perf: { ...READING, ...over } };
}

describe("the performance panel: what it draws", () => {
  it("draws nothing at all until a reading arrives", () => {
    // Not an empty box, and not a box of dashes: a placeholder for a measurement nobody has
    // reported is a claim about the build, and a backend that never polls would look like an
    // engine idling at zero.
    expect(render({ ...initialState })).toBe("");
  });

  it("names the engine the numbers came from, and whether it is working right now", () => {
    const html = render(stateWith({}));
    expect(html).toContain("qwen3.8-flash-next-iq3_s · 0.1.43");
    expect(html).toContain('class="perf-state on"');
    expect(html).toContain("generating");

    const idle = render(stateWith({ engine_state: "idle" }));
    expect(idle).toContain('class="perf-state"');
  });

  it("draws one card per quantity, with the engine's own labels and units", () => {
    // The labels are the ones the engine's own monitor tab uses, on purpose: the same figure on
    // two screens has to be recognisably the same figure.
    const html = render(stateWith({}));
    for (const label of [
      "decode",
      "prefill",
      "GPU load",
      "VRAM",
      "GPU temp",
      "Power",
      "CPU",
      "Disk read",
      "RAM",
      "PCIe",
    ]) {
      expect(html).toContain(label);
    }
    expect(html).toContain("119.6");
    expect(html).toContain("23.6");
    expect(html).toContain("GiB");
    expect(html).toContain("°C");
    expect(html).toContain("MB/s");
    expect(html).toContain("NVIDIA GeForce RTX 4090");
    expect(html).toContain("4 samples · about 60 s");
  });

  it("draws the context fill as a bar sized by the percentage it prints", () => {
    const html = render(stateWith({}));
    expect(html).toContain("58.9");
    expect(html).toContain("width:58.9%");
    expect(html).toContain("154,467 of 262,144 tok");
  });

  it("says when a number describes the past rather than the moment", () => {
    const idle = render(
      stateWith({ engine_state: "idle", decode_tok_s: undefined, last_decode_tok_s: 116.7 })
    );
    expect(idle).toContain("116.7");
    expect(idle).toContain("last run");
    expect(idle).toContain("last request");
  });

  it("shows a dash and no unit where there is no number, instead of a zero", () => {
    // A zero is a measurement. An idle engine reports no decode rate at all, and printing 0 t/s
    // would say the engine decoded nothing when it decoded nothing *recently*.
    const html = render(stateWith({ decode_tok_s: undefined, last_decode_tok_s: undefined }));
    expect(html).toContain("—");
    expect(html).not.toContain("119.6");
  });

  it("breaks a graph where the engine took no sample", () => {
    // Measured: 6 of the last 8 prefill samples were null while the engine was idle. Those stay
    // gaps — a line along zero would be a reading of a quantity that was never taken.
    const html = render(
      stateWith({ history: { ...NO_SERIES, prefill_tok_s: [120, 130, null, null, 140, 150] } })
    );
    const paths = html.match(/d="([^"]*)"/g) ?? [];
    const lines = paths.map((p) => p.slice(3, -1)).filter((d) => d.startsWith("M"));
    const subpaths = lines.reduce((n, d) => n + (d.match(/M/g)?.length ?? 0), 0);
    expect(subpaths).toBeGreaterThanOrEqual(2);
    expect(html).not.toContain("NaN");
  });

  it("reports an engine that stopped answering, in words, and stops drawing its numbers", () => {
    // Keeping the last reading up would leave a live-looking panel describing a machine that
    // went away. The sentence names what was asked and what came back instead.
    const html = render(stateWith({ reachable: false, detail: "ConnectError" }));
    expect(html).toContain("the inference server is not answering — ConnectError");
    expect(html).not.toContain("GPU load");
    expect(html).not.toContain("99");
  });

  it("says when the engine answers but exposes no instrument panel", () => {
    // Measured: `GET /monitor` on this engine is a 404 — the hash in that URL is a route in the
    // engine's own single-page app. A backend that reaches an engine without `/metrics` is
    // reachable, and says so, rather than reporting an offline engine. `strata.py` sends
    // `capabilities: ()` for exactly this answer, so the panel has to trade the grid for a
    // sentence instead of painting ten cards of em dashes.
    const html = render(
      stateWith({
        reachable: true,
        detail: "this engine exposes no /metrics",
        capabilities: [],
        provider: "strata",
      })
    );
    expect(html).toContain('class="perf-title">strata<');
    expect(html).toContain("reports no measurements of its own");
    expect(html).not.toContain("not answering");
    expect(html).not.toContain("GPU load");
  });
});

describe("the performance panel: an engine that measures less", () => {
  // The frames below are shaped like what `ollama.py` and `anthropic.py` send. Neither engine is
  // broken or unreachable; neither was ever asked about a GPU. A card for a thing this engine does
  // not measure is a card about nothing, and a dash on it reads as a zero, which is a measurement.

  it("names the engine that answered, not only the model behind it", () => {
    // Two engines can serve the same model name. Saying which one answered is the difference
    // between "119 t/s" meaning a local GPU and meaning a request that crossed the internet.
    const html = render(stateWith({ provider: "ollama", capabilities: ["rates", "context"] }));
    expect(html).toContain('class="perf-title">ollama<');
    expect(html).toContain("qwen3.8-flash-next-iq3_s · 0.1.43");
  });

  it("draws cards only for the groups this engine says it measures", () => {
    const html = render(
      stateWith({
        provider: "ollama",
        capabilities: ["rates", "context"],
        measured_by: "engine",
      })
    );
    expect(html).toContain("decode");
    expect(html).toContain("prefill");
    expect(html).toContain("context fill");
    for (const absent of ["GPU load", "GPU temp", "VRAM", "Power", "CPU", "Disk read", "RAM", "PCIe"]) {
      expect(html).not.toContain(absent);
    }
    expect(html).toContain('class="perf-measures"');
    expect(html).toContain(
      "ollama reports token rates and the context window; no GPU, machine readings and sampled history"
    );
  });

  it("leaves out the context bar for an engine that never named a window", () => {
    // The bar is a claim about a limit. An engine that reports rates but no context size has not
    // named one, and a bar at "—" invites the question of what it is a fraction of.
    const html = render(stateWith({ provider: "openai", capabilities: ["rates"] }));
    expect(html).not.toContain("context fill");
    expect(html).not.toContain("perf-context__fill");
    expect(html).toContain("decode");
  });

  it("draws no graph and no window count for an engine that keeps no samples", () => {
    // Ollama answers one request per poll. Its rates are real; a line through them would be
    // invented, and "4 samples · about 60 s" would describe a history nobody holds.
    const html = render(
      stateWith({ provider: "ollama", capabilities: ["rates", "context"], window_s: 60.2 })
    );
    expect(html).not.toContain("4 samples");
    expect(html).not.toContain('class="line"');
    expect(html).toContain("119.6");
  });

  it("keeps the GPU name off the footer of an engine that reports no GPU", () => {
    // The name arrives in the static hardware block of a `/metrics` answer. An engine that names
    // no GPU group has not named one, whatever a stale field in the same frame happens to hold.
    const html = render(stateWith({ provider: "anthropic", capabilities: ["rates", "context"] }));
    expect(html).not.toContain("NVIDIA GeForce RTX 4090");
  });

  it("labels a rate that this application measured itself", () => {
    // An API provider has no rate to report, so the tokens get counted against this process's own
    // clock. That is a real rate and it is not the engine's, and the sentence has to say which.
    const html = render(stateWith({ provider: "openai", capabilities: ["rates"], measured_by: "maximus" }));
    expect(html).toContain("measured from the request this app made, not by the engine");
  });
});

describe("the performance panel: the graphs", () => {
  it("draws nothing for a series too short to be a shape", () => {
    expect(sparkPaths([], null)).toEqual({ line: "", area: "" });
    expect(sparkPaths([42], null)).toEqual({ line: "", area: "" });
    expect(sparkPaths([null, null, null], null)).toEqual({ line: "", area: "" });
    expect(sparkPaths([7, null, 9], null)).toEqual({ line: "", area: "" });
  });

  it("maps a quantity with a real ceiling onto that ceiling, not onto its own range", () => {
    // A GPU load of 4% next to one of 99% has to look small. Scaling each card to its own data
    // would make a machine that is nearly idle fill the graph, which is the opposite of a gauge.
    expect(sparkPaths([0, 100], 100).line).toBe("M0.00,31.00L100.00,1.00");
    expect(sparkPaths([0, 12], 24).line).toBe("M0.00,31.00L100.00,16.00");
  });

  it("follows the data when the quantity has no ceiling, so a real wobble is visible", () => {
    // Measured on this machine: 39-50 °C idle, 42 °C under generation. Scaled from zero, that
    // minute of temperature history would draw as a flat line and say nothing.
    const { line } = sparkPaths([39, 50, 42], null);
    // Canvas y grows downwards, so the hottest sample sits highest on the card: 50 °C is the
    // smallest y of the three, and 42 °C lands between 50 and 39 rather than at an end.
    const ys = [...line.matchAll(/,(-?[\d.]+)/g)].map((m) => Number(m[1]));
    expect(ys[1]).toBeLessThan(ys[0]);
    expect(ys[2]).toBeGreaterThan(ys[1]);
    expect(ys[2]).toBeLessThan(ys[0]);
    expect(ys.every((y) => y >= 1 && y <= 31)).toBe(true);
  });

  it("keeps a flat series flat and on the canvas instead of dividing by its own zero range", () => {
    const { line, area } = sparkPaths([5, 5, 5], null);
    expect(line).not.toContain("NaN");
    expect(area).not.toContain("NaN");
    const ys = [...line.matchAll(/,(-?[\d.]+)/g)].map((m) => Number(m[1]));
    expect(new Set(ys).size).toBe(1);
    expect(ys[0]).toBe(16);
  });

  it("splits a series at a gap and closes each area under its own run", () => {
    const { line, area } = sparkPaths([1, 2, null, 4, 5], null);
    expect(line.match(/M/g)).toHaveLength(2);
    expect(area.match(/M/g)).toHaveLength(2);
    expect(area.match(/Z/g)).toHaveLength(2);
    // Each area runs down to the baseline of its own run, so a gap is blank canvas and not a
    // filled valley between the two sides of it.
    expect(area).toContain("L100.00,32L");
  });

  it("spreads the samples across the full width whatever their count", () => {
    const wide = sparkPaths([1, 2, 3, 4, 5, 6, 7, 8], null).line;
    expect(wide).toContain("L100.00,");
    expect(wide).toContain("L57.14,");
  });
});
