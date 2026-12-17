import { useEffect } from "react";
import {
  SECURITY_LIMIT_MAX,
  SECURITY_PAGE,
  type ApprovalGrant,
  type SecurityGatedCall,
  type SecurityGrantEvent,
  type SecurityRepeatStop,
  type SecuritySurface,
} from "../lib/protocol";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  /**
   * Null until this window has asked — and null again after a reconnect, whatever it had seen before.
   *
   * The journal is not in `session.hello` and never replayed (ADR-194): it grows for the life of the
   * machine, and a frame kept across a dead socket may span the minutes another window's revoke
   * landed in. "Not asked" and "no longer vouched for" are therefore one honest paint here, and the
   * panel says it is asking rather than drawing an empty journal that would assert a quiet machine.
   */
  security: SecuritySurface | null;
  /**
   * The grants standing in this process right now — the same rows the bar above the conversation
   * lists. The journal records the act of pressing; these are its surviving consequence, and the
   * panel keeps the two visibly apart because they answer different questions.
   */
  grants: ApprovalGrant[];
  online: boolean;
  onRefresh: () => void;
  onShowMore: () => void;
  onClose: () => void;
}

/**
 * The grants, the journal, the calls the gates let through, and — since ADR-200 — the identical calls
 * the repeat guard refused: one panel's answer to "what have I let this machine do, and what did it
 * do with it?", plus "what did it keep asking for until the guard said no?".
 *
 * Three rules this panel is built to keep:
 *
 * * **Nothing is applied locally.** Every control sends a command and waits for the `security.state`
 *   frame that answers it. There is nothing to apply locally anyway: the journal is append-only in
 *   the store, and this page has no way to write to it.
 * * **The horizon is the backend's.** The 30-day window is a setting read at read time; what arrives
 *   is `since`, the stamp the read actually applied, and the panel prints that rather than deriving
 *   its own. A build with no journal answers with a `problem` sentence and no horizon at all, and a
 *   window over nothing is not drawn.
 * * **The live grants and the journal rows are not mixed.** A grant standing now is a fact about
 *   this process; a journal row is the record of a press that happened, revoked or not. One list
 *   each, one heading each.
 *
 * The stamps are the backend's own ISO text, printed unedited, on the rule `JobsPanel` states:
 * reformatting them into local time is how "which call was that" gets answered an hour out.
 */

/**
 * "The 3rd identical ask", "the 11th", "the 21st" — the guard's refusal names an ordinal, and an
 * ordinal in English has one exception the naive last-digit rule gets wrong: the teens all take
 * "th" whatever their last digit says. A refusal on the eleventh ask drawn as "11st" is the kind
 * of wrong that makes a person distrust the whole line.
 */
function ordinal(n: number): string {
  const teens = n % 100;
  if (teens >= 11 && teens <= 13) return `${n}th`;
  switch (n % 10) {
    case 1:
      return `${n}st`;
    case 2:
      return `${n}nd`;
    case 3:
      return `${n}rd`;
    default:
      return `${n}th`;
  }
}
export function SecurityPanel({ security, grants, online, onRefresh, onShowMore, onClose }: Props) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // Nothing here holds an edit — no search box, no text field — so every Escape reaches the
      // panel, the rule `AboutPanel` states for the drawers.
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const events = security?.events ?? [];
  const calls = security?.calls ?? [];
  const repeats = security?.repeats ?? [];
  const eventsTotal = security?.events_total ?? 0;
  const callsTotal = security?.calls_total ?? 0;
  const repeatsTotal = security?.repeats_total ?? 0;
  // One window on all three journals (ADR-200 made it three): the backend applies one limit and one
  // offset to every read, so the page counts are shown per list but widened together, and `shown`
  // is the deepest of the three.
  const shownRows = Math.max(events.length, calls.length, repeats.length);
  const more = Math.max(
    eventsTotal - events.length,
    callsTotal - calls.length,
    repeatsTotal - repeats.length,
  );
  // What the next click can actually add, not the same number as `more` — the arithmetic
  // `HistoryPanel` states: the window widens from the same offset and stops at the wire's own
  // `le=500`, and a button past the ceiling would answer only `command.failed`.
  const next = Math.min(security?.limit ?? SECURITY_PAGE, SECURITY_LIMIT_MAX - shownRows);

  return (
    <aside className="security" role="dialog" aria-label="Security journal">
      <header>
        <h2>Security</h2>
        <Tipped
          id={tipId("security_close")}
          place="below-left"
          text={
            "Closes this panel. It changes nothing and revokes nothing: a grant that stands stays " +
            "standing on the bar above the conversation, and the journal is append-only — closing " +
            "the window that reads it does not reach it. Escape does the same from anywhere."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      {security === null ? (
        <p className="security-state" data-state={online ? "asking" : "offline"}>
          {online
            ? "asking the backend what this machine has granted…"
            : "no session with the backend — nothing has been asked, and nothing here is a fact about this machine"}
        </p>
      ) : security.problem !== "" ? (
        <p className="security-state" data-state="problem">
          {security.problem}
        </p>
      ) : eventsTotal === 0 && callsTotal === 0 && repeatsTotal === 0 ? (
        <p className="security-state" data-state="empty">
          {`nothing in this window: no grant pressed, no call recorded and no identical call refused since ${security.since}`}
        </p>
      ) : (
        <p className="security-state" data-state="ready">
          {`everything here was written since ${security.since} — ${eventsTotal} grant or revoke act${
            eventsTotal === 1 ? "" : "s"
          }, ${callsTotal} recorded call${callsTotal === 1 ? "" : "s"}, ${repeatsTotal} refused repeat${
            repeatsTotal === 1 ? "" : "s"
          } in that window`}
        </p>
      )}

      <div className="security-where">
        <Tipped
          id={tipId("security_refresh")}
          text={
            "Asks the backend for the journal again. A grant revoked in another window, a call made " +
            "in one, or the startup sweep of a build that opts in to deleting old rows are all " +
            "reasons to look again rather than trust what is on screen."
          }
        >
          <button type="button" disabled={!online} onClick={onRefresh}>
            re-read
          </button>
        </Tipped>
      </div>

      <section className="security-standing">
        <h3>Standing grants</h3>
        {grants.length === 0 ? (
          <p className="security-none">
            no grant stands in this session — the card asks again the next time a call needs one, and
            revoking a standing grant happens on the bar above the conversation.
          </p>
        ) : (
          <>
            <p className="security-note">
              these live only while this process runs; the journal below keeps the record of every
              press, revoked since or not.
            </p>
            <ul className="security-grants">
              {grants.map((grant) => (
                <li className="security-grant" key={grant.tool}>
                  {`${grant.tool} · ${grant.effect} · covers ${grant.uses} call${
                    grant.uses === 1 ? "" : "s"
                  } so far`}
                </li>
              ))}
            </ul>
          </>
        )}
      </section>

      {security === null ? null : (
        <>
          <section className="security-journal">
            <h3>Grants and revokes in this window</h3>
            {events.length === 0 ? (
              <p className="security-none">no grant was pressed or revoked since {security.since}.</p>
            ) : (
              <ul className="security-events">
                {events.map((row: SecurityGrantEvent) => (
                  <li className="security-event" data-event={row.event} key={row.id}>
                    {`${row.created_at} — ${row.event} — ${row.tool} (${row.effect})`}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="security-calls">
            <h3>Calls in this window</h3>
            {calls.length === 0 ? (
              <p className="security-none">no call was recorded since {security.since}.</p>
            ) : (
              <ul className="security-call-rows">
                {calls.map((row: SecurityGatedCall) => (
                  <li className="security-call" data-ok={row.ok ? "yes" : "no"} key={row.id}>
                    {`${row.created_at} — ${row.tool} [${row.effect}] — ${
                      row.approval === "" ? "no gate asked" : row.approval
                    } — ${row.args_summary}`}
                    {row.error !== "" ? ` — ${row.error}` : ""}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="security-repeats">
            <h3>Identical calls the guard refused</h3>
            {repeats.length === 0 ? (
              <p className="security-none">
                no identical call was refused since {security.since} — the guard closes a tool loop
                when one conversation asks for the exact same call as often as the repeat limit in
                the settings says, and a closed loop is refused before its Nth copy ever runs.
              </p>
            ) : (
              <ul className="security-repeat-rows">
                {repeats.map((row: SecurityRepeatStop) => (
                  <li className="security-repeat" key={row.id}>
                    {`${row.created_at} — ${row.tool} — refused on the ${ordinal(row.repeats)} identical ask — ${row.args_summary}`}
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}

      {eventsTotal + callsTotal + repeatsTotal > 0 ? (
        <footer className="security-foot">
          <span>
            {`showing ${events.length} of ${eventsTotal} act${eventsTotal === 1 ? "" : "s"} · ${
              calls.length
            } of ${callsTotal} call${callsTotal === 1 ? "" : "s"} · ${repeats.length} of ${repeatsTotal} refused repeat${
              repeatsTotal === 1 ? "" : "s"
            }`}
          </span>
          {more > 0 ? (
            next > 0 ? (
              <Tipped
                id={tipId("security_show_more")}
                text={
                  `Adds up to ${next} more rows to each journal, keeping these in place: the frame ` +
                  "paints the whole window, so a slid page would hide the rows already here. The " +
                  "window stops at the wire's own bound, and older rows are still on disk — this " +
                  "page only stops offering them at that ceiling."
                }
              >
                <button type="button" disabled={!online} onClick={onShowMore}>
                  {`show ${next} more`}
                </button>
              </Tipped>
            ) : (
              <span className="security-cap">
                {`this page is at the wire's own ceiling of ${SECURITY_LIMIT_MAX} rows — older acts are on disk until a purge you opt into takes them; set [permissions].journal_days to widen the window.`}
              </span>
            )
          ) : null}
        </footer>
      ) : null}
    </aside>
  );
}
