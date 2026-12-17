import type { PerfCard, PerfView } from "../state/reducer";

interface Props {
  perf: PerfView | null;
}

/**
 * The inference engine's instrument panel, under the core.
 *
 * Every number here came from the engine, over the backend: the UI never calls the inference
 * server (ADR-001's split — the page talks only to the sidecar), and Maximus does not sample the
 * GPU, the CPU or the disk itself. The engine already samples all of them about every 1.08 s
 * into a 60-sample ring buffer and serves that at
 * `/metrics` — measured on 2026-10-17 — so the graphs are its own samples, and the labels and
 * units are the ones its own monitor tab uses, so that the same figure on two screens is
 * unmistakably the same figure.
 *
 * Null means this page has no reading, and the panel draws nothing rather than a row of dashes:
 * a placeholder for a capability nobody has reported is a claim about the build.
 *
 * The same reasoning runs one level up now that the engine is a setting. An Anthropic or OpenAI
 * request has no GPU, no CPU percentage and no temperature that this application can see, and
 * Ollama answers one request per poll instead of keeping a ring buffer. Those are not engines that
 * are broken or unreachable; they are engines that were never asked. So the frame says which
 * groups it measures, the reducer drops the cards for the rest, and one line says what is being
 * reported and by whom. A wall of em dashes would read as "zero", and zero is a measurement.
 */
export function PerfPanel({ perf }: Props) {
  if (perf === null) return null;

  // A frame that does not name its groups is one from a backend that predates the field: draw
  // everything, as this panel always did. A frame that names none is a claim, and the claim is what
  // gets drawn instead of the grid.
  const measures = (group: "rates" | "context" | "gpu" | "host" | "history"): boolean =>
    perf.groups === null || perf.groups.includes(group);

  return (
    <section className="perf-panel" aria-label="System performance">
      <header className="perf-head">
        <span className="perf-title">{perf.provider || "engine"}</span>
        <span className="perf-sub">
          {[perf.model, perf.version].filter(Boolean).join(" · ")}
        </span>
        <span className={`perf-state${perf.generating ? " on" : ""}`}>
          {perf.state || "unknown"}
        </span>
      </header>

      {perf.reachable ? (
        <>
          {measures("context") ? <ContextBar perf={perf} /> : null}
          {perf.cards.length > 0 ? (
            <div className="perf-grid">
              {perf.cards.map((card) => (
                <PerfCardView key={card.key} card={card} />
              ))}
            </div>
          ) : null}
          {perf.measuresLabel ? (
            <p className="perf-measures" role="status">
              {perf.measuresLabel}
            </p>
          ) : null}
          <footer className="perf-foot">
            {perf.cards.some((card) => card.series.length > 0) ? (
              <span>{perf.windowLabel}</span>
            ) : null}
            {perf.phase ? <span className="perf-phase">{perf.phase}</span> : null}
            {measures("gpu") && perf.gpuName ? <span>{perf.gpuName}</span> : null}
            {perf.latencyMs !== null ? <span>{perf.latencyMs.toFixed(0)} ms</span> : null}
          </footer>
        </>
      ) : (
        <p className="perf-warn" role="status">
          the inference server is not answering
          {perf.detail ? ` — ${perf.detail}` : ""}. The figures below it stopped moving at the
          last reading, so they are not shown.
        </p>
      )}
    </section>
  );
}

/**
 * How full the context window is.
 *
 * The engine only counts tokens while a request is running; measured on 2026-10-17 every field
 * in its `live` block was null while idle. The count then comes from the last finished request,
 * and the card says so — a fill bar that quietly keeps reading 44% after the conversation
 * stopped is the sort of number people act on.
 */
function ContextBar({ perf }: { perf: PerfView }) {
  const pct = perf.contextPct;
  return (
    <div className="perf-context">
      <div className="perf-context__row">
        <span className="perf-card__label">context fill</span>
        <span className="perf-card__value">
          {pct === null ? "—" : `${pct}`}
          {pct === null ? null : <span className="perf-card__unit">%</span>}
        </span>
      </div>
      <div className="perf-context__track">
        <span
          className="perf-context__fill"
          style={{ width: `${pct === null ? 0 : Math.min(100, pct)}%` }}
        />
      </div>
      <div className="perf-card__foot">
        {perf.contextUsed !== null && perf.contextMax !== null ? (
          <span>
            {perf.contextUsed.toLocaleString("en-US")} of {perf.contextMax.toLocaleString("en-US")} tok
          </span>
        ) : (
          <span>not counting</span>
        )}
        {perf.contextStale ? <span className="perf-card__stale">{perf.contextStale}</span> : null}
      </div>
    </div>
  );
}

function PerfCardView({ card }: { card: PerfCard }) {
  const spark = sparkPaths(card.series, card.max);
  return (
    <div className="perf-card" data-tone={card.tone}>
      <div className="perf-card__row">
        <span className="perf-card__label">{card.label}</span>
        <span className="perf-card__value">
          {card.value || "—"}
          {card.value ? <span className="perf-card__unit">{card.unit}</span> : null}
        </span>
      </div>
      <svg
        className="perf-card__spark"
        viewBox="0 0 100 32"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        {spark.area ? <path className="area" d={spark.area} /> : null}
        {spark.line ? <path className="line" d={spark.line} /> : null}
      </svg>
      <div className="perf-card__foot">
        {card.note ? <span>{card.note}</span> : null}
        {card.stale ? <span className="perf-card__stale">{card.stale}</span> : null}
      </div>
    </div>
  );
}

/**
 * The graph, as two SVG paths — no chart library, and no canvas per card.
 *
 * The engine's samples are oldest first, and a `null` in them is a sample it did not take. Those
 * stay gaps: each unbroken run becomes its own subpath, so a stretch with no prefill to measure
 * draws as a break in the line rather than as a line along zero.
 *
 * The vertical scale is 0..max when the quantity has a real ceiling (a percentage, a power
 * limit, a VRAM total). Otherwise it follows the data, padded: a GPU that has sat between 39 °C
 * and 50 °C for a minute has a shape worth seeing, and scaling that from zero would draw it flat.
 */
export function sparkPaths(
  series: (number | null)[],
  max: number | null
): { line: string; area: string } {
  const count = series.length;
  if (count < 2) return { line: "", area: "" };

  const finite = series.filter((v): v is number => v !== null && Number.isFinite(v));
  if (finite.length < 2) return { line: "", area: "" };

  let lo: number;
  let hi: number;
  if (max !== null && max > 0) {
    lo = 0;
    hi = max;
  } else {
    lo = Math.min(...finite);
    hi = Math.max(...finite);
    if (hi - lo < 1e-9) {
      lo -= 1;
      hi += 1;
    } else {
      const pad = (hi - lo) * 0.08;
      lo -= pad;
      hi += pad;
    }
  }

  const x = (index: number): string => ((index / (count - 1)) * 100).toFixed(2);
  const y = (value: number): string => (31 - ((value - lo) / (hi - lo)) * 30).toFixed(2);

  let line = "";
  let area = "";
  let run: { x: string; y: string }[] = [];

  const flush = (): void => {
    if (run.length >= 2) {
      const points = run.map((p) => `${p.x},${p.y}`);
      line += `M${points.join("L")}`;
      area += `M${points[0]}L${points.slice(1).join("L")}L${run[run.length - 1].x},32L${run[0].x},32Z`;
    }  // fmt: skip
    run = [];
  };

  series.forEach((value, index) => {
    if (value === null || !Number.isFinite(value)) {
      flush();
      return;
    }
    run.push({ x: x(index), y: y(value) });
  });
  flush();

  return { line, area };
}
