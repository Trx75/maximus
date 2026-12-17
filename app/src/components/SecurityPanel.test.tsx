import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { SecurityPanel } from "./SecurityPanel";
import { initialState, reducer, type MaximusState } from "../state/reducer";
import type {
  ApprovalGrant,
  Event,
  EventPayloads,
  EventType,
  SecurityGatedCall,
  SecurityGrantEvent,
  SecurityRepeatStop,
  SecuritySurface,
} from "../lib/protocol";
import { duplicateTooltipIds, untippedControls } from "../lib/tipAudit";

/**
 * The security drawer, rendered to a string rather than mounted — the reason every other panel test
 * here gives: there is no jsdom in this project's test setup. What a static render does show is
 * which sentences the panel emits, which counts it puts beside them, and which claims it refuses to
 * make before a read has happened.
 *
 * The frames run through the real reducer before reaching the component, so a payload field the fold
 * drops is caught here and not only in the backend's wire tests (ADR-194).
 */

let seq = 0;
function ev<T extends EventType>(type: T, payload: EventPayloads[T]): Event {
  seq += 1;
  return { v: 1, seq, ts: "2026-11-15T09:00:00Z", type, payload } as Event;
}

function play(events: Event[]): MaximusState {
  return events.reduce((state, event) => reducer(state, { type: "event", event, at: 1_000 }), initialState);
}

function grantEvent(over: Partial<SecurityGrantEvent> = {}): SecurityGrantEvent {
  return {
    id: 1,
    event: "granted",
    tool: "windows-mcp/Run",
    effect: "destructive",
    created_at: "2026-11-15T08:12:40+00:00",
    ...over,
  };
}

function call(over: Partial<SecurityGatedCall> = {}): SecurityGatedCall {
  return {
    id: 7,
    conversation_id: "c_0123456789abcdef",
    turn_id: "t_deadbeef",
    tool: "windows-mcp/Run",
    server: "windows-mcp",
    effect: "destructive",
    args_summary: "command=clean temp",
    ok: true,
    approval: "session",
    error: "",
    created_at: "2026-11-15T08:15:02+00:00",
    ...over,
  };
}

function stop(over: Partial<SecurityRepeatStop> = {}): SecurityRepeatStop {
  return {
    id: 3,
    conversation_id: "c_0123456789abcdef",
    turn_id: "t_deadbeef",
    tool: "playwright_browser_navigate",
    args_summary: "url=https://loop.invalid",
    repeats: 3,
    created_at: "2026-11-15T08:20:00+00:00",
    ...over,
  };
}

function surface(over: Partial<SecuritySurface> = {}): SecuritySurface {
  return {
    events: [grantEvent()],
    events_total: 1,
    calls: [call()],
    calls_total: 1,
    // The panel's own test defaults to "the guard refused nothing", so every existing sentence
    // pin keeps its witness; the refusal tests below bring their own rows.
    repeats: [],
    repeats_total: 0,
    limit: 50,
    offset: 0,
    since: "2026-10-16T08:00:00+00:00",
    problem: "",
    ...over,
  };
}

function grant(over: Partial<ApprovalGrant> = {}): ApprovalGrant {
  return { tool: "windows-mcp/Run", effect: "destructive", uses: 3, ...over };
}

function render(state: MaximusState, options: { online?: boolean; grants?: ApprovalGrant[] } = {}): string {
  return renderToStaticMarkup(
    <SecurityPanel
      security={state.security}
      grants={options.grants ?? []}
      online={options.online ?? true}
      onRefresh={vi.fn()}
      onShowMore={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

/** The drawer with one `security.state` frame in it, which is what a person actually looks at. */
function shown(
  over: Partial<SecuritySurface> = {},
  options: { online?: boolean; grants?: ApprovalGrant[] } = {},
): string {
  return render(play([ev("security.state", surface(over))]), options);
}

describe("before there is a journal", () => {
  it("says it is asking rather than drawing an empty journal", () => {
    // The read is what says whether this machine has a journal at all; an empty list here would
    // assert "nothing has been granted", which is the one sentence this panel cannot know by looking.
    const html = render(initialState);
    expect(html).toContain("asking the backend what this machine has granted");
    expect(html).not.toContain('class="security-event"');
    expect(html).not.toContain("nothing in this window");
  });

  it("says nothing was asked when there is no session to ask", () => {
    const html = render(initialState, { online: false });
    expect(html).toContain("no session with the backend");
    expect(html).toContain('data-state="offline"');
  });

  it("prints the backend's own refusal sentence on a build with no journal", () => {
    // The `problem` half is the whole answer for such a build, and it arrives with `since` empty —
    // which is why the horizon sentence must not draw here: a window over nothing is pretending.
    const html = shown({
      events: [],
      events_total: 0,
      calls: [],
      calls_total: 0,
      since: "",
      problem: "this build has no grant journal",
    });
    expect(html).toContain("this build has no grant journal");
    expect(html).toContain('data-state="problem"');
    expect(html).not.toContain("written since");
  });
});

describe("the scope of the page", () => {
  it("names the horizon the read actually applied, in the backend's own stamp", () => {
    const html = shown({ events_total: 2, calls_total: 3 });
    expect(html).toContain("2026-10-16T08:00:00+00:00");
    expect(html).toContain("2 grant or revoke act");
    expect(html).toContain("3 recorded call");
  });

  it("says so plainly when the window holds nothing at all", () => {
    const html = shown({ events: [], events_total: 0, calls: [], calls_total: 0 });
    expect(html).toContain("nothing in this window");
    expect(html).not.toContain('class="security-event"');
  });
});

describe("the grant journal rows", () => {
  it("draws both act words, the tool, and the stamp unedited", () => {
    const html = shown({
      events: [
        grantEvent(),
        grantEvent({ id: 2, event: "revoked", tool: "windows-mcp/WriteFile", created_at: "2026-11-14T22:01:00+00:00" }),
      ],
      events_total: 2,
    });
    expect(html).toContain('data-event="granted"');
    expect(html).toContain('data-event="revoked"');
    expect(html).toContain("windows-mcp/WriteFile");
    expect(html).toContain("2026-11-14T22:01:00+00:00");
  });

  it("draws the window's calls with the word the gate answered, and its summary", () => {
    const html = shown({
      calls: [
        call(),
        call({ id: 8, tool: "windows-mcp/ReadFile", approval: "", effect: "read-only" }),
        call({
          id: 9,
          ok: false,
          approval: "denied",
          args_summary: "path=C:\\secrets",
          error: "refused by [permissions].deny",
        }),
      ],
      calls_total: 3,
    });
    // The word is its own delimited field on the row (the panel draws each call as one text line,
    // so the pin asks for the field between its separators rather than for an element shape).
    expect(html).toContain(" — session — ");
    // A call that never needed a gate says so in words — an empty cell would read as a lost column.
    expect(html).toContain("no gate asked");
    expect(html).toContain("refused by [permissions].deny");
    expect(html).toContain("path=C:\\secrets");
    expect(html).toContain('data-ok="no"');
  });
});

describe("the grants standing right now", () => {
  it("lists them from the live surface, not from the journal", () => {
    // A grant the person made an hour ago is a fact about THIS process; the journal rows are the
    // record of pressing. The panel shows both and keeps them visibly apart.
    const html = shown({}, { grants: [grant(), grant({ tool: "browser_browser_run_code", effect: "code-execution", uses: 0 })] });
    expect(html).toContain('class="security-grant"');
    expect(html).toContain("browser_browser_run_code");
    expect(html).toContain("covers 3 call");
  });

  it("says when nothing stands, and where revoking happens", () => {
    const html = shown({}, { grants: [] });
    expect(html).toContain("no grant stands in this session");
  });
});

describe("the repeats the guard refused (ADR-200)", () => {
  it("draws each refusal with the command that repeated, the count, and its summary", () => {
    // The person's ask named both halves: the limit row AND "the associated command that was
    // repeated too many times". A row that said only "a repeat was stopped" would answer the
    // second half with a shrug, so the command, the ordinal of the refused ask, and the scrubbed
    // summary all ride the line.
    const html = shown({
      repeats: [
        stop(),
        stop({
          id: 4,
          tool: "windows-mcp/Click",
          args_summary: "x=1, y=2",
          repeats: 5,
          created_at: "2026-11-14T22:05:00+00:00",
        }),
      ],
      repeats_total: 2,
    });
    expect(html).toContain('class="security-repeat"');
    expect(html).toContain("playwright_browser_navigate");
    expect(html).toContain("refused on the 3rd identical ask");
    expect(html).toContain("refused on the 5th identical ask");
    expect(html).toContain("x=1, y=2");
    expect(html).toContain("2026-11-14T22:05:00+00:00");
  });

  it("says when the guard refused nothing, beside the lists that do have rows", () => {
    // The section draws even when its list is empty: "the guard never fired" is a fact the panel
    // can state, and hiding the section would leave the person wondering whether it exists.
    const html = shown({});
    expect(html).toContain("no identical call was refused since 2026-10-16T08:00:00+00:00");
  });

  it("does not call the window empty when only a refusal happened in it", () => {
    // The empty-sentence condition grew a third term for a reason: a conversation that ONLY
    // tripped the guard would otherwise be told "nothing in this window" while the section
    // below it lists a refusal — the sentence contradicting its own page.
    const html = shown({
      events: [],
      events_total: 0,
      calls: [],
      calls_total: 0,
      repeats: [stop()],
      repeats_total: 1,
    });
    expect(html).not.toContain("nothing in this window");
    expect(html).toContain("1 refused repeat");
    expect(html).toContain("playwright_browser_navigate");
  });

  it("counts refusals against their total in the page footer", () => {
    // Four lists, one widened page: the footer names what is shown against each total, and the
    // same `show N more` arithmetic covers the fourth list because the backend pages all four
    // from one offset.
    const html = shown({
      repeats: Array.from({ length: 60 }, (_, i) => stop({ id: i + 1 })),
      repeats_total: 120,
      events_total: 120,
      calls_total: 120,
    });
    expect(html).toContain("60 of 120 refused repeat");
    expect(html).toContain("show 50 more");
  });
});

describe("paging", () => {
  it("counts what is shown against the backend's total, for both journals", () => {
    const html = shown({ events_total: 120, calls_total: 120 });
    expect(html).toContain("showing 1 of 120 act");
    expect(html).toContain("of 120 call");
    expect(html).toContain("show 50 more");
  });

  it("refuses to offer past the wire's own ceiling", () => {
    // The command model caps `limit` at 500; an ask past it is dropped with `command.failed`, and a
    // button that only ever produces that is a button that does nothing.
    const html = shown({
      events: Array.from({ length: 500 }, (_, i) => grantEvent({ id: i + 1 })),
      events_total: 600,
      calls: Array.from({ length: 500 }, (_, i) => call({ id: i + 1 })),
      calls_total: 600,
      limit: 500,
    });
    expect(html).not.toContain("show 50 more");
    expect(html).toContain("500");
  });
});

describe("every control explains itself", () => {
  it("wraps each one in a bubble, with no id used twice", () => {
    const html = shown(
      { events_total: 90, calls_total: 90 },
      { grants: [grant(), grant({ tool: "windows-mcp/WriteFile", effect: "reversible-write", uses: 1 })] },
    );
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });
});
