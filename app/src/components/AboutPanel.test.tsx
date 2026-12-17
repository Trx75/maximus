import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { AboutPanel } from "./AboutPanel";
import { initialState, reducer, type MaximusState } from "../state/reducer";
import type { AboutState, Event, EventPayloads, EventType } from "../lib/protocol";
import { untippedControls } from "../lib/tipAudit";

/**
 * The About drawer, rendered to a string rather than mounted — the same reason as every other panel
 * test here: there is no jsdom in this project's setup, and every claim is about which words the
 * drawer puts on screen.
 *
 * The frames run through the real reducer before being handed to the component, so a payload field
 * the fold drops is caught here and not only in the backend.
 */

let seq = 0;
function ev<T extends EventType>(type: T, payload: EventPayloads[T]): Event {
  seq += 1;
  return { v: 1, seq, ts: "2026-10-21T04:00:00Z", type, payload } as Event;
}

/** A checkout: git answered, and there is no build date anywhere in the frame. */
function checkout(): AboutState {
  return {
    version: "0.1.0",
    started_at: "2026-10-21T06:00:00+02:00",
    manifests: [
      { name: "backend", path: "D:/repo/backend/pyproject.toml", version: "0.1.0", problem: "" },
      { name: "window (npm)", path: "D:/repo/app/package.json", version: "0.1.0", problem: "" },
      {
        name: "shell (cargo)",
        path: "D:/repo/app/src-tauri/Cargo.toml",
        version: "",
        problem: "not in this build",
      },
    ],
    source: {
      origin: "git",
      commit: "253bb07",
      commit_date: "2026-10-21T02:42:04+02:00",
      built_at: "",
      commits: 4,
      dirty: true,
      reason: "this is a source checkout, so the date is the newest commit's, not a build date",
    },
    licences: {
      path: "D:/repo/LICENSES.md",
      generated_at: "2026-10-21T03:01:28+02:00",
      counts: { python: 76, node_ui: 11, rust: 407, permissive: 319, review: 13, unread: 164 },
      review: [
        {
          name: "certifi",
          version: "2026.7.22",
          kind: "python",
          licence: "MPL-2.0",
          note: "required by `httpcore`, `httpx`",
        },
      ],
      unread_reasons: { "not in the local registry cache": 155 },
      problem: "",
    },
    credits: [
      { group: "people", who: "trx75", what: "set out what Maximus should be." },
      { group: "agents", who: "the AI agents", what: "wrote, reviewed and tested most of this code." },
      { group: "models", who: "the open-source models", what: "Maximus ships no model of its own." },
    ],
  };
}

function play(events: Event[]): MaximusState {
  return events.reduce((state, event) => reducer(state, { type: "event", event, at: 1_000 }), initialState);
}

function render(state: MaximusState, options: { online?: boolean } = {}): string {
  return renderToStaticMarkup(
    <AboutPanel
      about={state.about}
      report={state.aboutReport}
      online={options.online ?? true}
      onRefresh={() => {}}
      onOpenReport={() => {}}
      onClose={() => {}}
    />,
  );
}

/** The drawer with one `about.state` frame in it, which is the state a person actually sees. */
function shown(): string {
  return render(play([ev("about.state", checkout())]));
}

describe("before there is anything to show", () => {
  it("says it is asking, rather than drawing an empty panel", () => {
    // The frame is asked for as the drawer opens and is never replayed, so for a beat after every
    // open this is what is on screen. A blank drawer would read as a build with no version.
    const html = render(initialState);
    expect(html).toContain("asking the process that is running");
    expect(html).not.toContain("Maximus 0.1.0");
  });

  it("says there is nothing to ask when the window has no session", () => {
    // The other half of null: not "not yet", but "no process to ask". The two need different
    // sentences, because only one of them resolves on its own.
    const html = render(initialState, { online: false });
    expect(html).toContain("no session with the backend");
  });
});

describe("the numbers and the date", () => {
  it("shows every version this build declares, and names the file it could not read", () => {
    const html = shown();
    expect(html).toContain("Maximus 0.1.0");
    expect(html).toContain("pyproject.toml");
    expect(html).toContain("package.json");
    // The third row has no version, and what is printed in its place is the reason rather than a
    // blank cell — a blank would look like a version that is empty.
    expect(html).toContain("not in this build");
  });

  it("labels a checkout's date as a commit date, and never dresses it up as a build date", () => {
    const html = shown();
    expect(html).toContain("source checkout at 253bb07, committed 2026-10-21 02:42:04+02:00");
    // The claim this drawer must never make: a date about when the files were last changed, printed
    // under a "built" label. The reason line may say the words "build date" to deny it; nothing may
    // print one.
    expect(html).not.toMatch(/built \d{4}-/);
    expect(html).toContain("not a build date");
  });

  it("shows the stamped date when the build carries a stamp", () => {
    const state = play([
      ev("about.state", {
        ...checkout(),
        source: {
          origin: "build-info",
          commit: "253bb07",
          commit_date: "2026-10-20T22:41:00+02:00",
          built_at: "2026-10-21T03:14:07+02:00",
          commits: 4,
          dirty: false,
          reason: "stamped by build-info.json beside the executable",
        },
      }),
    ]);
    const html = render(state);
    expect(html).toContain("built 2026-10-21 03:14:07+02:00 from commit 253bb07");
    expect(html).toContain("stamped by build-info.json");
  });

  it("says so out loud when the build cannot name a date at all", () => {
    const state = play([
      ev("about.state", {
        ...checkout(),
        source: {
          origin: "none",
          commit: "",
          commit_date: "",
          built_at: "",
          commits: 0,
          dirty: false,
          reason: "no build-info.json beside the executable — this build cannot name the moment it was made",
        },
      }),
    ]);
    const html = render(state);
    expect(html).toContain("this build cannot name the moment it was made");
    expect(html).toContain("no build-info.json");
  });

  it("keeps the UTC offset on every date it prints", () => {
    // The drift guard. Rendering these through the browser's own locale would drop the offset and
    // could move the moment by hours, which is the one thing a panel about *when this was built*
    // cannot do.
    const html = shown();
    expect(html).toContain("running since 2026-10-21 06:00:00+02:00");
    expect(html).toContain("measured 2026-10-21 03:01:28+02:00");
  });

  it("says when the tree held changes this build does not contain", () => {
    // A window quoting a commit hash over an uncommitted tree is describing a build that does not
    // exist, and the panel quoting the hash is the one that has to say so.
    expect(shown()).toContain("uncommitted changes");
    const clean = render(
      play([
        ev("about.state", {
          ...checkout(),
          source: { ...checkout().source, dirty: false },
        }),
      ]),
    );
    expect(clean).not.toContain("uncommitted changes");
  });
});

describe("the credits", () => {
  it("names the person, the agents and the models", () => {
    const html = shown();
    expect(html).toContain("trx75");
    expect(html).toContain("the AI agents");
    expect(html).toContain("Maximus ships no model of its own");
    expect(html).toContain("the person");
    expect(html).toContain("the models");
  });
});

describe("the software this build is assembled from", () => {
  it("counts the components and names the ones that carry an obligation", () => {
    const html = shown();
    expect(html).toContain("407");
    expect(html).toContain("crates compiled into the shell");
    expect(html).toContain("MPL-2.0");
    expect(html).toContain("certifi");
    expect(html).toContain("required by");
    // The report's own name and the moment it was measured, because a bundle's list and a
    // checkout's are different measurements of different sets.
    expect(html).toContain("read from LICENSES.md");
  });

  it("counts the tool servers' Python apart from the sidecar's", () => {
    // A packaged build carries two Python environments: the sidecar's, and the standalone
    // interpreter the two shipped tool servers run out of under `tools\mcp\python` (ADR-095). The
    // report counts them apart because neither half can see the other from inside itself, and the
    // panel has to say which is which. Measured 2026-10-27: a bundle carried 114 distributions and
    // 645 MB that its own notices file did not name at all.
    const html = render(
      play([
        ev("about.state", {
          ...checkout(),
          licences: {
            path: "D:/bundle/THIRD-PARTY-NOTICES.md",
            generated_at: "2026-10-21T03:01:32+02:00",
            counts: { python: 58, mcp_python: 114, permissive: 103, review: 11 },
            review: [
              {
                name: "fuzzywuzzy",
                version: "0.18.0",
                kind: "mcp",
                licence: "GPLv2",
                note: "staged for the tool servers, required by `windows-mcp`",
              },
            ],
            unread_reasons: {},
            problem: "",
          },
        }),
      ]),
    );
    expect(html).toContain("114");
    expect(html).toContain("Python packages in the tool servers");
    expect(html).toContain("GPLv2");
    expect(html).toContain("staged for the tool servers, required by `windows-mcp`");
  });

  it("explains an unread count with the report's own reasons", () => {
    // A bare "164 could not be read" reads as a legal problem. The reasons are what make it the
    // ordinary measurement it is.
    const html = shown();
    expect(html).toContain("155 — not in the local registry cache");
  });

  it("says when the report counts unread rows and names no reason for them", () => {
    // A bundle's block carries counts without reasons. The panel says that rather than going quiet,
    // and rather than inventing an explanation.
    const html = render(
      play([
        ev("about.state", {
          ...checkout(),
          licences: {
            path: "D:/bundle/THIRD-PARTY-NOTICES.md",
            generated_at: "2026-10-21T03:01:32+02:00",
            counts: { python: 58, rust: 242, unread: 3 },
            review: [],
            unread_reasons: {},
            problem: "",
          },
        }),
      ]),
    );
    expect(html).toContain("names no reason");
    expect(html).toContain("read from THIRD-PARTY-NOTICES.md");
  });

  it("says when the report has no machine block, and names the script that fixes it", () => {
    // A file that is there and stale is a different problem from a file that is missing, and the
    // sentence the backend sends says which. The panel prints it rather than showing zeroes.
    const html = render(
      play([
        ev("about.state", {
          ...checkout(),
          licences: {
            path: "D:/bundle/THIRD-PARTY-NOTICES.md",
            generated_at: "",
            counts: {},
            review: [],
            unread_reasons: {},
            problem:
              "the report has no machine-readable block — regenerate it with scripts/license-report.py",
          },
        }),
      ]),
    );
    expect(html).toContain("regenerate it with scripts/license-report.py");
    expect(html).not.toContain("crates compiled into the shell");
  });

  it("disables the report button when this build carries no report to open (E7)", () => {
    // (E7, 2026-11-12 audit) With `path: ""` the panel already says "no report file in this
    // build" — while still offering a live `open the full report` press that the backend can
    // only ever answer with `not handed over: this build carries no ...`. "A button that can
    // only be refused is a button that reads as broken" is HistoryPanel's own sentence for its
    // load row; it was never applied to this button. Online on purpose: the dead thing here is
    // the TARGET, not the socket, and the refusal is deterministic per build.
    const html = render(
      play([
        ev("about.state", {
          ...checkout(),
          licences: { ...checkout().licences, path: "", generated_at: "" },
        }),
      ]),
    );
    expect(html).toContain("no report file in this build");
    // The regex below must BITE: with the report file present (`shown()`), the same pattern
    // finds the live button — the control that keeps the negative pin from being a typo.
    expect(shown()).toMatch(
      /<button type="button" aria-describedby="tip_about_report">open the full report</,
    );
    // The exact rendered shape, read off a temporary `data-` instrument in the component
    // rather than guessed: `Tipped` injects `aria-describedby` into its child AFTER
    // `disabled`, so the whole attribute list is spelled out here — an assertion that guesses
    // attribute order passes for the wrong reason or fails for one (the first take of this
    // pin redded on the one-line literal even while the fix was already in). The enabled-form
    // pin is a REGEX naming the enabled shape exactly — a one-line literal without the
    // injected attribute is absent in EVERY posture and passes vacuously.
    expect(html).toContain(
      '<button type="button" disabled="" aria-describedby="tip_about_report">open the full report</button>',
    );
    expect(html).not.toMatch(
      /<button type="button" aria-describedby="tip_about_report">open the full report</,
    );
  });

  it("reports the handover both ways, in the backend's own words", () => {
    const handed = reducer(play([ev("about.state", checkout())]), {
      type: "event",
      event: ev("about.report", { handed: true, detail: "D:/repo/LICENSES.md" }),
      at: 2_000,
    });
    expect(render(handed)).toContain("handed over: D:/repo/LICENSES.md");

    const refused = reducer(play([ev("about.state", checkout())]), {
      type: "event",
      event: ev("about.report", { handed: false, detail: "this build carries no THIRD-PARTY-NOTICES.md" }),
      at: 3_000,
    });
    expect(render(refused)).toContain("not handed over: this build carries no THIRD-PARTY-NOTICES.md");
  });
});

describe("every control the drawer emits", () => {
  it("says what it does, in a bubble", () => {
    // Three controls: close, read again, open the full report. The last two are the only things this
    // panel can do to anything, so each has to say what it does before the click.
    expect(untippedControls(shown())).toEqual([]);
  });

  it("and the audit is looking at a drawer with its controls on", () => {
    // The weaker check the audit warns about, stated here rather than left implied: if the drawer
    // rendered no buttons at all, the assertion above would pass for the wrong reason.
    const html = shown();
    expect(html.match(/<button\b/g)).toHaveLength(3);
  });
});
