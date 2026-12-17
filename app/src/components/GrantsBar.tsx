import type { ApprovalGrant } from "../lib/protocol";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  grants: ApprovalGrant[];
  /** (F1, 2026-11-12 audit) Whether there is a session to send the revoke through. The bar
   *  keeps showing the last list it was given even offline — that is what a bar of state
   *  does — and a revoke that goes nowhere is a safety control inert at the exact moment a
   *  person reaches for it, so the button wears the gate every other control wears. */
  online: boolean;
  onRevoke: (tool: string) => void;
}

/** How each tier is described, in the same words the approval card uses. */
const EFFECT_LABEL: Record<string, string> = {
  "read-only": "reads only",
  "reversible-write": "changes the page",
  destructive: "may not be undoable",
  "code-execution": "runs code",
  unclassified: "unclassified",
};

/**
 * The tools this session is allowed to use without asking again.
 *
 * This bar is the other half of the "allow for this session" button, and the reason that button
 * can exist at all. A standing permission that appears nowhere after the click is a permission
 * the user cannot audit or take back, so the grant is drawn with the effect it was granted for,
 * the number of calls it has already let through, and a revoke button beside it.
 *
 * It draws nothing when there is nothing to draw. It is not a notice that can be dismissed:
 * the list is state, and it clears when the backend restarts or the last revoke is clicked.
 */
export function GrantsBar({ grants, online, onRevoke }: Props) {
  if (grants.length === 0) return null;
  return (
    <div className="grants" role="status">
      <span className="grants-label">allowed for this session</span>
      <ul>
        {grants.map((grant) => (
          <li key={grant.tool} data-effect={grant.effect}>
            <b>{grant.tool}</b>
            <Tipped
              id={tipId(`grant_${grant.tool}_effect`)}
              text={
                // (F7, 2026-11-12 audit) "the tier this grant is limited to... the effect is
                // decided per call" named a mechanism that does not exist: the gate reads the
                // exact tool name (`is_granted(tool)` in the backend's approvals ledger), and
                // the tier is the classifier's stamp on that name, fixed when the server's
                // tools were read. The chip still shows that stamp — honestly, as what it is.
                "How much damage a call of this tool could do: the tier the classifier gave this " +
                "tool — the one the card weighed when it asked, and the same one every call of " +
                "this name carries. The grant stands by exact tool name: any DIFFERENT tool, even " +
                "one of the same effect, asks for its own card again."
              }
            >
              <span className="chip" data-effect={grant.effect}>
                {EFFECT_LABEL[grant.effect] ?? grant.effect}
              </span>
            </Tipped>
            <span className="grants-uses">
              {grant.uses === 0
                ? "not used yet"
                : `${grant.uses} call${grant.uses === 1 ? "" : "s"} so far`}
            </span>
            <Tipped
              id={tipId(`grant_${grant.tool}_revoke`)}
              place="below"
              text={
                "Ends this permission now: the next call of this tool is asked about again. Nothing " +
                "already done is undone — a call that ran while the grant was open has already " +
                "happened, and revoking is not a rollback." +
                // (F1) The grey button says its own reason beside itself, offline only.
                (!online
                  ? " Disabled now because the session with the backend is down: the revoke has " +
                    "nowhere to go, and the grant stays open until it lands."
                  : "")
              }
            >
              <button
                type="button"
                className="ghost"
                disabled={!online}
                onClick={() => onRevoke(grant.tool)}
              >
                revoke
              </button>
            </Tipped>
          </li>
        ))}
      </ul>
    </div>
  );
}
