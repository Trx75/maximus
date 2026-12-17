import { describe, expect, it } from "vitest";
import { askGone, waitingRows } from "./pending";
import type { SettingDescription } from "./protocol";

/**
 * The one filter the close-time ask writes its sentence from (ADR-150). The cases are the two the
 * ask can get wrong: a staged restart row it must name, and a live-applied row it must never name —
 * the ADR-146 measurements (the voice engine and the windows-mcp tool switch applying without a
 * restart) are the real events behind the second case, and the pinned counter-example keeps the ask
 * from claiming a restart for a change this process is already running with.
 */
function row(over: Partial<SettingDescription> & { path: string }): SettingDescription {
  return { value: "", source: "default", live: true, ...over };
}

describe("the waiting set (ADR-150)", () => {
  it("names the row the backend marked as staged", () => {
    const staged = row({
      path: "logging.max_bytes",
      value: 1_048_576,
      pending: 4_194_304,
      has_pending: true,
      live: false,
      restart_reason: "staged, and the next launch will use it",
    });
    expect(waitingRows([staged])).toEqual([staged]);
  });

  it("keeps out a live row that changed this session", () => {
    // The ADR-146 case, as the wire would show it: `Notification` switched on and applied in the
    // running process — `has_pending` absent, `live` true.
    const applied = row({ path: "mcp.servers", value: ["windows-mcp"], live: true });
    expect(waitingRows([applied])).toEqual([]);
  });

  it("decides on `has_pending` alone, not on the value differing", () => {
    // A row can hold two values that disagree only when the backend staged one; a hand-edited
    // config.toml differing from the process is described without `has_pending`, and the next
    // launch already honours it — no restart button is owed, and the settings banner keys on the
    // same field. Trusting a value comparison here would raise the ask for a change nobody staged.
    const differing = row({ path: "logging.console", value: true, pending: false });
    expect(waitingRows([differing])).toEqual([]);
  });

  it("keeps the backend's row order", () => {
    const a = row({ path: "a.one", has_pending: true });
    const b = row({ path: "b.two" });
    const c = row({ path: "c.three", has_pending: true });
    expect(waitingRows([a, b, c]).map((r) => r.path)).toEqual(["a.one", "c.three"]);
  });
});

/**
 * When a close-time ask stops being about anything (ADR-151). The two ways it goes stale are the
 * two the app can actually reach: a drawer switch closing the asked-about panel without going
 * through `attemptClose`, and another window's restart or a withdrawal emptying the waiting set.
 * A stale ask is not just badly worded — raising it latched `pendingClose`, the flag `attemptClose`
 * swallows later close gestures on, so leaving one up leaves every drawer's close button dead.
 */
describe("retiring the ask (ADR-151)", () => {
  const open = { settings: true, memory: true, jobs: false };
  const staged = row({ path: "logging.max_bytes", pending: 4_194_304, has_pending: true, live: false });

  it("keeps an ask that is still about an open panel with something waiting", () => {
    // The control: the check goes both ways, or it is not a check.
    expect(askGone("settings", open, [staged])).toBe(false);
  });

  it("retires the ask when another drawer's open closed the panel it asked about", () => {
    expect(askGone("jobs", open, [staged])).toBe(true);
  });

  it("retires the ask when another window's restart emptied the waiting set", () => {
    // Rows still arrive — the new process describes them — but none is waiting any more, because
    // the restart took the staged value into use.
    const applied = row({ path: "logging.max_bytes", value: 4_194_304, live: true });
    expect(askGone("settings", open, [applied])).toBe(true);
  });

  it("retires the ask when the last staged value was withdrawn", () => {
    expect(askGone("settings", open, [])).toBe(true);
  });

  it("retires an ask naming a panel this window has no flag for", () => {
    // A panel name the open map does not carry claims nothing the window can vouch for; the safe
    // reading is that whatever it was, it is not up.
    expect(askGone("nowhere", open, [staged])).toBe(true);
  });
});
