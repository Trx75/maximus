import type { SettingDescription } from "./protocol";

/**
 * The settings waiting for a restart, read off the wire rows and nowhere else (ADR-150).
 *
 * This is the one list the close-time ask and any future wording draw from, and its contract is a
 * refusal: a row is *waiting* only when the backend says `has_pending` — the field the panel's own
 * restart offer already keys on. A live-applied row never qualifies no matter how much it changed
 * this session: the voice-engine and tool-switch measurements (ADR-146: `Notification switched on —
 * 19 tool(s)`, no restart) are the counter-example this filter exists to keep out of the ask's
 * sentence. An ask that named a live setting as waiting would tell the person a restart does
 * something the process has already done, and the ask's whole claim rests on naming what actually
 * waits.
 *
 * The order is the row order the backend sent, so the ask lists rows in the sequence the settings
 * panel shows them.
 */
export function waitingRows(rows: readonly SettingDescription[]): SettingDescription[] {
  return rows.filter((row) => row.has_pending === true);
}

/**
 * Whether an open close-time ask is still about anything (ADR-151).
 *
 * The ask is a claim about two live things: the panel it is asking about, and the staged set it
 * names. Neither is stable while the ask is up. Another drawer's `open` closes the panel without
 * going through `attemptClose` (that is what makes the chips exclusive), and another window's
 * restart — or a withdrawal — empties the waiting set under it. Once either half is gone the
 * question has already been answered by other means, and an ask kept past that point is worse
 * than merely stale: raising it latched `pendingClose`, which is the signal `attemptClose` uses
 * to swallow every later close gesture, so a stale ask leaves every drawer's close button dead.
 *
 * `rows` must be the *current* wire rows, not the ones copied when the ask was raised — the whole
 * point is that the frozen copy is what went stale. An unknown panel name counts as closed: the
 * ask then claims nothing this window can vouch for.
 */
export function askGone(
  panel: string,
  openPanels: Readonly<Record<string, boolean>>,
  rows: readonly SettingDescription[],
): boolean {
  return openPanels[panel] !== true || waitingRows(rows).length === 0;
}
