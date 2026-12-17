import { useEffect } from "react";
import { LABELS, pendingText, runningText } from "./SettingsPanel";
import { Tipped, tipId } from "./InfoTip";
import type { SettingDescription } from "../lib/protocol";

/**
 * The ask a close gesture raises when settings are staged and not yet in use (ADR-150).
 *
 * The person asked for it in these words: closing a panel after a change that needs a restart should
 * offer "restart now", and pressing no must retain the staged values rather than undo anything. This
 * component is the offer; the retention is not its doing — a staged value was written to
 * `<data_dir>/settings.json` the moment the row was saved (ADR-051), so "not now" here only closes
 * the panel, and the next launch honours the value whether or not this ask was ever answered.
 *
 * **Why an ask at all, in a house that dislikes confirmations.** The standing opinion (McpPanel's
 * refusal of a delete confirmation: "a confirmation you learn to click through is not a safety") is
 * about confirmations that guard a routine action. This is not one of those: it appears only when the
 * backend says at least one saved change is inert in this process, and the action it offers has a
 * consequence the person cannot see from the panel they are leaving — the sidecar exits and is
 * relaunched by the shell (exit 3, ADR-051). A close gesture that silently walked away from that
 * state would be the app hiding a fact it knows. And the ask is not a gate on the close: `not now`
 * closes the panel on the spot, so the gesture is always honoured in one click or two.
 *
 * **It names every waiting setting, not the one just touched** — the same rule as the settings panel's
 * banner (ADR-051), because the set the next launch adopts is all of them, staged an hour ago or in
 * another window. The row wording reuses the panel's own `LABELS`/`runningText`/`pendingText` so the
 * ask and the banner describe one setting in one vocabulary.
 *
 * **Escape, and the gestures that swallow it.** A window keydown listener answers Escape as `not
 * now`. The panel's own Escape subscription is still mounted and fires first (it registered first),
 * routing through `attemptClose` — which swallows the gesture while an ask is already open — and this
 * listener then closes the panel. Net effect: one Escape while the ask is open closes the panel,
 * which is exactly `not now`. A known rough edge: in a drawer whose Escape also does something nested
 * first, that nested step runs too; the drawer closes either way, so the nested change is discarded
 * with the panel that held it.
 *
 * **A pointer down on the backdrop is `not now` as well** — the panel must be closable by dismissing
 * the ask, never only by answering it, or the ask would be the gate the house says a confirmation is
 * not allowed to become.
 */
export function RestartAsk({
  panel,
  rows,
  online,
  restarting,
  onRestart,
  onNotNow,
}: {
  panel: string;
  rows: SettingDescription[];
  online: boolean;
  restarting: boolean;
  onRestart: () => void;
  onNotNow: () => void;
}) {
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      onNotNow();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onNotNow]);

  return (
    <div
      className="close-ask"
      onPointerDown={(event) => {
        // Backdrop only: a press that lands on the box itself must not answer anything.
        if (event.target === event.currentTarget) onNotNow();
      }}
    >
      <div className="close-ask__box" role="dialog" aria-modal="true" aria-labelledby="close-ask-title">
        <b id="close-ask-title">
          {restarting
            ? "restarting"
            : `${rows.length} setting${rows.length === 1 ? "" : "s"} still waiting for a restart`}
        </b>
        <p>
          {`closing the ${panel} panel does not undo these. They are saved, and the next launch will ` +
            "use them; this process is still running with the value on the left of each pair."}
        </p>
        <ul>
          {rows.map((row) => (
            <li key={row.path}>
              <span>{LABELS[row.path] ?? row.path}</span>
              <code>{runningText(row)}</code>
              <span className="close-ask__arrow" aria-hidden="true">
                →
              </span>
              <code>{pendingText(row)}</code>
            </li>
          ))}
        </ul>
        <p>
          {restarting
            ? "the app is coming back with these values. This window reconnects on its own — nothing " +
              "needs to be typed in, and the conversation stays on disk."
            : "restart now brings this app back with the values on the right right away; the window " +
              "reconnects on its own and the conversation stays on disk. not now closes the panel and " +
              "keeps them staged — nothing is lost, and the settings panel keeps offering the same " +
              "choice until one of them is taken."}
        </p>
        {!restarting ? (
          <div className="close-ask__actions">
            <Tipped
              id={tipId("close_ask_restart")}
              place="above"
              text={
                // (F2, 2026-11-12 audit) The dream panel's restart bubble has always disclosed
                // that the restart stops a run in progress; this offer is the same frame with the
                // same effect and used to keep that to itself. One action, one disclosure.
                "Starts the app again now, so the values on the right of each pair are in use at once " +
                "instead of at the next launch. A run in progress is stopped by the restart, and it " +
                "takes a few seconds. The conversation stays on disk through it, and this window " +
                "reconnects by itself."
              }
            >
              <button type="button" className="close-ask__restart" onClick={onRestart} disabled={!online}>
                restart now
              </button>
            </Tipped>
            <Tipped
              id={tipId("close_ask_later")}
              place="above"
              text={
                "Closes the panel and leaves these values staged. Nothing is undone: the next launch " +
                "uses them, and the settings panel keeps offering the restart until then."
              }
            >
              <button type="button" onClick={onNotNow}>
                not now
              </button>
            </Tipped>
          </div>
        ) : null}
      </div>
    </div>
  );
}
