import { useEffect } from "react";
import type { AboutLicences, AboutReport, AboutSource, AboutState } from "../lib/protocol";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  /**
   * What the running process read off its own files, or null when this window has not asked yet
   * (ADR-071).
   *
   * Null is a state the panel paints rather than a state it hides: the frame is asked for as the
   * drawer opens and is never replayed, so for a beat after every open this is what is on screen —
   * and on a window with no session it is what is on screen forever. Both cases say which.
   */
  about: AboutState | null;
  /** What the last "open the licence report" click did, or null when nothing has been clicked. */
  report: AboutReport | null;
  online: boolean;
  /** Ask again. The panel is a read, so this is the only refresh it needs. */
  onRefresh: () => void;
  /** Hand this build's licence report to the operating system. Carries no path. */
  onOpenReport: () => void;
  onClose: () => void;
}

/**
 * The counts a licence report carries, in the order they read, with the words this panel puts on
 * them.
 *
 * A bundle's block and the repository's block do not carry the same keys — a bundle has no `node_ui`
 * half, and names no `first-party` rows — so the panel walks this list and prints what it finds
 * instead of assuming a shape. A key that is absent prints nothing: a zero invented here would be a
 * claim about a component set this build never measured.
 */
const COUNT_LABELS: readonly (readonly [string, string])[] = [
  ["python", "Python packages"],
  ["mcp_python", "Python packages in the tool servers"],
  ["node_ui", "npm packages in the window"],
  ["node_tools", "npm packages in the tools"],
  ["rust", "crates compiled into the shell"],
  ["permissive", "permissively licensed"],
  ["review", "carrying an obligation"],
  ["first-party", "written for this project"],
  ["unread", "licence not readable here"],
];

/** The three credit groups the backend sends, in the words a person reads. */
const GROUP_LABELS: Record<string, string> = {
  people: "the person",
  agents: "the agents",
  models: "the models",
};

/**
 * The ISO string with its `T` spaced out, and nothing else done to it.
 *
 * Every date on this payload arrives from the backend already carrying that machine's UTC offset, and
 * the offset is part of the fact: a bundle stamped at 03:14 +02:00 and one stamped at 03:14 Z are
 * eleven hours apart. Running the string through `toLocaleString` would drop the offset and quietly
 * move the moment — the one thing a panel about *when this was built* cannot afford to do.
 */
function stamp(iso: string): string {
  return iso.replace("T", " ");
}

/**
 * The last path segment, in either spelling of separator.
 *
 * The panel is 560 px wide and a full Windows path wraps to three lines, burying the one word that
 * matters. The whole path is still one click away, in the report itself.
 */
function leaf(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() ?? path;
}

/**
 * The sentence about when this build was made — and it says a different thing per `origin`, which is
 * the whole reason the backend sends `origin` rather than a date.
 *
 * A stamped bundle has a build date. A source checkout has a commit date and *no* build date, and
 * the sentence has to state the thing that is true rather than leave a gap where "built" would go. A
 * build with neither says it cannot say.
 */
function dateLine(source: AboutSource): string {
  if (source.origin === "build-info") {
    const built = source.built_at === "" ? "a stamp with no date in it" : `built ${stamp(source.built_at)}`;
    return source.commit === "" ? built : `${built} from commit ${source.commit}`;
  }
  if (source.origin === "git") {
    return `source checkout at ${source.commit}, committed ${stamp(source.commit_date)}`;
  }
  return "this build cannot name the moment it was made";
}

/**
 * The facts under the date line, and only the ones this route can state.
 *
 * `dirty` is the one worth the space. A window showing a commit hash while the tree holds
 * uncommitted changes is describing a build that does not exist, and the panel that quotes the hash
 * has to be the one that says so.
 */
function facts(source: AboutSource): string[] {
  const lines: string[] = [];
  if (source.commits > 0) {
    lines.push(
      source.origin === "build-info"
        ? `${source.commits} commits behind that stamp`
        : `${source.commits} commits in this checkout`,
    );
  }
  if (source.dirty) {
    lines.push("its working tree had uncommitted changes when this was read");
  }
  return lines;
}

/**
 * What this build is: its version numbers, its date, who made it, and what it is made of.
 *
 * Three rules the whole component is built to keep:
 *
 * * **It reports a read, not a memory.** Every number here came from `about.state`, which the process
 *   produced by opening its own files when the drawer asked. The refresh button asks again, because a
 *   window left open across a rebuild is otherwise holding the list from before it.
 * * **It never improves a date.** The panel prints the date the route it took can name, labels which
 *   route that was, and says what it looked for when there is no date at all. A file's modification
 *   time is never shown, because that is the moment a folder was copied.
 * * **It credits the software by count and by name where a name is owed.** 400-plus components do not
 *   fit in a drawer, and scrolling them would bury the handful carrying an obligation — so the counts
 *   come first, the rows that need reading come next, and the full report is one click away in the
 *   person's own viewer.
 */
export function AboutPanel({ about, report, online, onRefresh, onOpenReport, onClose }: Props) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // No form to abandon here, so every Escape reaches the panel. Same rule as the other drawers.
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <aside className="about" role="dialog" aria-label="About">
      <header>
        <h2>About Maximus</h2>
        <Tipped
          id={tipId("about_close")}
          place="below-left"
          text={
            "Closes this panel; nothing is changed by it. The panel only reads files, and the one " +
            "thing it can do to the machine is hand the licence report to your operating system — " +
            "only when you press that button, and only the report this build carries. Escape does " +
            "the same from anywhere in the window."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      {about === null ? (
        <p className="about-note">
          {online
            ? "asking the process that is running: four manifests, one licence report, and on a source " +
              "checkout three questions to git. The answer arrives as soon as it has read them."
            : "nothing to ask. This window has no session with the backend, and the version, the date " +
              "and the component list are all facts about that process rather than about this page."}
        </p>
      ) : (
        <>
          <p className="about-version">
            <strong>Maximus {about.version}</strong>
            <span> · running since {stamp(about.started_at)}</span>
          </p>

          <section className="about-block">
            <h3>where this build came from</h3>
            <p className="about-date" data-origin={about.source.origin}>
              {dateLine(about.source)}
            </p>
            {facts(about.source).length > 0 ? (
              <ul className="about-facts">
                {facts(about.source).map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            ) : null}
            <p className="about-reason">{about.source.reason}</p>
          </section>

          <section className="about-block">
            <h3>the versions this build declares</h3>
            <table className="about-versions">
              <tbody>
                {about.manifests.map((row) => (
                  <tr key={row.name} data-read={row.version === "" ? "no" : "yes"}>
                    <th scope="row">{row.name}</th>
                    <td>{row.version === "" ? row.problem : row.version}</td>
                    <td className="about-path">{leaf(row.path)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="about-reason">
              four files declare a version, and all four are shown: they are edited by different hands,
              and the day they disagree the disagreement is the answer rather than a mistake to hide.
            </p>
          </section>

          <section className="about-block">
            <h3>who made it</h3>
            <ul className="about-credits">
              {about.credits.map((credit) => (
                <li key={`${credit.group}:${credit.who}`}>
                  <span className="about-group">{GROUP_LABELS[credit.group] ?? credit.group}</span>
                  <strong>{credit.who}</strong>
                  <p>{credit.what}</p>
                </li>
              ))}
            </ul>
          </section>

          <section className="about-block">
            <h3>what it is built from</h3>
            <Licences
              licences={about.licences}
              report={report}
              online={online}
              onOpenReport={onOpenReport}
            />
          </section>

          <div className="about-actions">
            <Tipped
              id={tipId("about_refresh")}
              place="above"
              text={
                "Ask the running process to read its own files again. Nothing here is remembered from " +
                "an earlier look: a licence report regenerated or a version bumped while this window " +
                "was open shows on the next press, not the next launch."
              }
            >
              <button type="button" onClick={onRefresh} disabled={!online}>
                read again
              </button>
            </Tipped>
          </div>
        </>
      )}
    </aside>
  );
}

/**
 * The licence half of the panel: counts, the rows that carry an obligation, and the report itself.
 *
 * Three states, painted apart, because they have three different fixes. No report at all is a
 * packaging problem (the build carries neither file). A report with no machine block is a stale
 * generated file, and the sentence names the script that regenerates it. A report it could read is
 * the ordinary case, and then the only question left is whether the person wants to read the whole
 * thing.
 */
function Licences({
  licences,
  report,
  online,
  onOpenReport,
}: {
  licences: AboutLicences;
  report: AboutReport | null;
  online: boolean;
  onOpenReport: () => void;
}) {
  const counts = COUNT_LABELS.filter(([key]) => licences.counts[key] !== undefined);
  const unread = licences.counts["unread"] ?? 0;
  const reasons = Object.entries(licences.unread_reasons);

  return (
    <>
      {licences.problem !== "" ? (
        <p className="about-problem">{licences.problem}</p>
      ) : (
        <p className="about-when">
          {licences.path === ""
            ? "no report file in this build"
            : `read from ${leaf(licences.path)}`}
          {licences.generated_at === "" ? "" : ` · measured ${stamp(licences.generated_at)}`}
        </p>
      )}

      {counts.length > 0 ? (
        <ul className="about-counts">
          {counts.map(([key, label]) => (
            <li key={key} data-kind={key}>
              <strong>{licences.counts[key]}</strong> {label}
            </li>
          ))}
        </ul>
      ) : null}

      {reasons.length > 0 ? (
        <p className="about-unread">
          {reasons.map(([why, how]) => `${how} — ${why}`).join(" · ")}
        </p>
      ) : unread > 0 ? (
        <p className="about-unread">
          the report counts {unread} it could not read and names no reason for them.
        </p>
      ) : null}

      {licences.review.length > 0 ? (
        <ul className="about-review">
          {licences.review.map((row) => (
            <li key={`${row.kind}:${row.name}:${row.version}`}>
              <span className="about-licence">{row.licence}</span>
              <strong>
                {row.name}
                {row.version === "" ? "" : ` ${row.version}`}
              </strong>
              {row.note !== "" ? <p>{row.note}</p> : null}
            </li>
          ))}
        </ul>
      ) : licences.problem === "" ? (
        <p className="about-unread">nothing outside the permissive set in this build.</p>
      ) : null}

      <div className="about-report">
        <Tipped
          id={tipId("about_report")}
          place="above"
          text={
            "Opens the licence report this build carries, in whatever your machine opens a markdown " +
            "file with: every component, and the text of every licence that has to travel with the " +
            "software. The running process chooses the path; this page never names a file." +
            // (E7, 2026-11-12 audit) When the read says no report file exists in this build, the
            // press is disabled below — and a greyed button must say why beside itself rather
            // than lean on the sentence two blocks above it. The press could only ever be
            // refused; refusing to offer it is the panel's own law.
            (licences.path === ""
              ? " Disabled here because this build carries no report to hand over; a re-read " +
                "cannot change that until a build that carries one is running."
              : "")
          }
        >
          <button type="button" onClick={onOpenReport} disabled={!online || licences.path === ""}>
            open the full report
          </button>
        </Tipped>
        {report !== null ? (
          <p className="about-report-outcome" data-handed={report.handed ? "yes" : "no"}>
            {report.handed
              ? `handed over: ${report.detail}`
              : `not handed over: ${report.detail}`}
          </p>
        ) : null}
      </div>
    </>
  );
}
