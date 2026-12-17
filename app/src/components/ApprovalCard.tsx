import type { ApprovalView } from "../state/reducer";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  cards: ApprovalView[];
  /** This page's clock, so the countdown is drawn from the same instant the reducer used. */
  now: number;
  onDecide: (approvalId: string, decision: "allow" | "deny" | "allow_session") => void;
}

/** How each tier is described to a person, in the backend's own vocabulary. */
const EFFECT_LABEL: Record<string, string> = {
  "read-only": "reads only",
  "reversible-write": "changes the page",
  destructive: "may not be undoable",
  "code-execution": "runs code",
  unclassified: "unclassified",
};

/**
 * A call waiting for a decision, with the deadline it came with.
 *
 * Only cards that can still be answered reach this component: the parent filters with
 * `pendingApprovals`, so a card the backend has stopped waiting for is gone rather than
 * greyed out. What happened to it — allowed, denied, expired — stays visible in the activity
 * row, which is the durable record.
 *
 * Three things this component is not allowed to do:
 *
 * * Offer a button on a dead card.
 * * Offer a standing permission that names something other than the card in front of the user.
 *   "Allow for this session" sends no tool name — the backend reads the name off the pending
 *   request this id belongs to — so the widest thing a click can ask for is this exact tool, for
 *   the rest of this process. It is shown next to the grant it creates (see `GrantsBar`), it is
 *   revoked from there, and it is gone when the backend restarts. The permanent way to
 *   pre-approve is still an entry in `[permissions].allow`, made while not being asked — in the
 *   file, or staged from the tool's row in the tools panel (ADR-108).
 * * Print the arguments. What arrives over the socket is already a scrubbed summary — the
 *   backend never sends the raw ones — and it is shown as what it is.
 *
 * The session button is deliberately the least prominent of the three: it is the one whose
 * consequences outlive the click.
 */
export function ApprovalCard({ cards, now, onDecide }: Props) {
  if (cards.length === 0) return null;
  return (
    <div className="approvals" role="alert" aria-live="assertive">
      {cards.map((card) => {
        // Clamped by the deadline the frame itself carried: `deadlineAt` was built from
        // `expires_in_s` and this page's clock, so the remaining time can never honestly
        // exceed it. The clamp is for the page's clock being stale — the value is passed in
        // from a clock that sleeps between cards — and a card that opens by overstating how
        // long you have is the same kind of lie as a button on a dead card.
        const left = Math.min(
          card.expiresInS,
          Math.max(0, Math.ceil((card.deadlineAt - now) / 1000)),
        );
        return (
          <div key={card.approvalId} className="approval" data-effect={card.effect}>
            <div className="approval-head">
              <b>{card.tool}</b>
              <Tipped
                id={tipId(`${card.approvalId}_effect`)}
                text={
                  "What this call could do — the question the card exists to ask. The backend decides " +
                  "the tier from the tool's own classification and its arguments, not from the words " +
                  "above it, and “unclassified” means none was found, not that there is nothing to " +
                  "worry about."
                }
              >
                <span className="chip" data-effect={card.effect}>
                  {EFFECT_LABEL[card.effect] ?? card.effect}
                </span>
              </Tipped>
              {card.server !== card.tool.split("_")[0] ? (
                <span className="approval-server">{card.server}</span>
              ) : null}
            </div>

            {card.argsSummary ? <p className="approval-args">{card.argsSummary}</p> : null}
            <p className="approval-reason">{card.reason}</p>

            <div className="approval-actions">
              <Tipped
                id={tipId(`${card.approvalId}_allow`)}
                text={
                  "Runs this one call and nothing else. The next call of the same tool asks again: " +
                  "the decision belongs to this call, not to the tool's name."
                }
              >
                <button type="button" onClick={() => onDecide(card.approvalId, "allow")}>
                  allow once
                </button>
              </Tipped>
              {/*
                The standing option, and the least prominent button on the card even though it is
                the one the user usually wants at 07:00. It names nothing: the backend grants the
                tool this card is about, for the rest of this process, and shows the grant with a
                revoke button the moment it exists.
              */}
              <Tipped
                id={tipId(`${card.approvalId}_allow_session`)}
                text={
                  // (F7, 2026-11-12 audit) The old sentence promised a per-call tier re-check
                  // — "a call that turns out to write is asked about again" — a mechanism the
                  // gate does not have: the backend matches the exact tool NAME, and the tier
                  // rides the name the classifier wrote when the server's tools were read. The
                  // words now say what actually gates.
                  `Stops asking about ${card.tool} for as long as this process runs. It covers this ` +
                  "tool only — the card decides, not a name typed anywhere — and it covers every " +
                  "later call of this exact tool name, the same name the classifier stamped that " +
                  "tier onto. Asking is per tool: a DIFFERENT tool asks for its own card again. " +
                  "The grant appears in the bar above with a revoke button, and it is gone " +
                  "when the backend restarts. The standing way to pre-approve is an entry in " +
                  "[permissions].allow, which the tools panel can stage for one tool (ADR-108): it " +
                  "needs a restart, so it takes effect on the next launch."
                }
              >
                <button
                  type="button"
                  className="quiet"
                  onClick={() => onDecide(card.approvalId, "allow_session")}
                >
                  allow for this session
                </button>
              </Tipped>
              <Tipped
                id={tipId(`${card.approvalId}_deny`)}
                text={
                  "Refuses this call: the tool is not run, the model is told it was refused, and the " +
                  "conversation continues — a refusal is an answer, not a crash. Nothing is " +
                  "remembered against the tool: the next call asks again."
                }
              >
                <button
                  type="button"
                  className="ghost"
                  onClick={() => onDecide(card.approvalId, "deny")}
                >
                  deny
                </button>
              </Tipped>
              <Tipped
                id={tipId(`${card.approvalId}_timer`)}
                text={
                  "How long the backend will wait for an answer. Letting it run out is a refusal: " +
                  "the call is not made and the card disappears. The number is the deadline the " +
                  "request carried, counted against this page's own clock, so it can be a second or " +
                  "two behind the process that set it."
                }
              >
                <span className="approval-timer" data-urgent={left <= 5}>
                  {left}s left — no answer means no
                </span>
              </Tipped>
            </div>
          </div>
        );
      })}
    </div>
  );
}
