import { describe, expect, it } from "vitest";
import {
  canListen,
  canOwnServers,
  canSearchRegistry,
  canSpeak,
  canToggleHead,
  deriveBrowser,
  deriveCoreState,
  deriveDelegation,
  deriveDream,
  deriveDocuments,
  deriveHead,
  deriveJobs,
  deriveMcp,
  derivePerf,
  deriveQueue,
  deriveShell,
  deriveSkills,
  deriveTools,
  deriveVoice,
  initialState,
  isBusy,
  isListening,
  MAX_ACTIVITY,
  MAX_MESSAGES,
  pendingApprovals,
  reducer,
  type MaximusState,
  type PerfCard,
  type PerfView,
  voiceToggleCommand,
} from "./reducer";
import type {
  AboutState,
  BrowserStatus,
  DelegationStatus,
  DreamJobStatus,
  DreamSurface,
  DocumentsFiles,
  DocumentsMap,
  DocumentsPicked,
  DocumentsProgress,
  DocumentsSourceSummary,
  DocumentsSurface,
  Event,
  EventPayloads,
  EventType,
  HistoryConversation,
  HistorySurface,
  JobDefinition,
  JobRun,
  JobSurface,
  McpCatalog,
  McpServerDefinition,
  McpSurface,
  McpUpdate,
  PerfSeries,
  PerfStatus,
  ProposalStatus,
  QueueNotice,
  QueueRow,
  QueueSurface,
  SettingDescription,
  SettingSource,
  SecurityGatedCall,
  SecurityGrantEvent,
  SecurityRepeatStop,
  SecuritySurface,
  ShellStatus,
  SkillDefinition,
  SkillProposal,
  SkillsSearch,
  SkillsSurface,
  ToolImage,
  ToolSurface,
  VoiceStatus,
} from "../lib/protocol";

let seq = 0;
function ev<T extends EventType>(
  type: T,
  payload: EventPayloads[T],
  turn_id?: string,
): Event {
  seq += 1;
  return { v: 1, seq, ts: "2026-10-12T00:00:00.000Z", type, turn_id, payload } as Event;
}

/** The hello most tests need: a connected backend and, optionally, its settings snapshot. */
function hello(model = "m", settings: SettingDescription[] = []): Event {
  return ev("session.hello", {
    backend_version: "0.1.0",
    protocol: 1,
    capabilities: [],
    model,
    max_context: 100,
    settings,
  });
}

function setting(
  path: string,
  value: unknown,
  source: SettingSource = "default",
  live = true,
): SettingDescription {
  return { path, value, source, live };
}

// Most reducer behaviour is observed on a live link; the offline cases dispatch their
// own link status.
const online: MaximusState = { ...initialState, link: { state: "open", attempts: 0 } };

function play(events: Event[]): MaximusState {
  return events.reduce<MaximusState>(
    (state, event) => reducer(state, { type: "event", event, at: 1_000 }),
    online,
  );
}

const TURN = "t_alpha";

const streamedTurn: Event[] = [
  ev("session.hello", { backend_version: "0.1.0", protocol: 1, capabilities: ["chat.stream"], model: "qwen3.8-flash-next-iq3_s", max_context: 262144, settings: [] }),
  ev("health.updated", { state: "connected", model: "qwen3.8-flash-next-iq3_s", busy: false }),
  ev("turn.started", { role: "user", text: "hello" }, TURN),
  ev("status.phase", { phase: "queued", elapsed_s: 0 }, TURN),
  ev("status.phase", { phase: "thinking", elapsed_s: 0.4 }, TURN),
  ev("token.delta", { text: "Hi" }, TURN),
  ev("status.phase", { phase: "writing", elapsed_s: 0.9 }, TURN),
  ev("token.delta", { text: " there" }, TURN),
  ev("turn.completed", { finish_reason: "stop", completion_tokens: 3, duration_s: 1.2 }, TURN),
];

describe("streaming a turn", () => {
  it("appends deltas to a single assistant message", () => {
    const state = play(streamedTurn);
    const assistant = state.messages.filter((m) => m.role === "assistant");

    expect(state.messages.map((m) => m.role)).toEqual(["user", "assistant"]);
    expect(assistant).toHaveLength(1);
    expect(assistant[0].text).toBe("Hi there");
    expect(assistant[0].streaming).toBe(false);
    expect(assistant[0].outcome).toBe("ok");
  });

  it("leaves exactly one terminal state and no active turn", () => {
    const state = play(streamedTurn);
    expect(isBusy(state)).toBe(false);
    expect(state.phase).toBeNull();
    expect(state.failure).toBeNull();
    expect(deriveCoreState(state)).toBe("idle");
  });

  it("records the model the backend actually reported", () => {
    const state = play(streamedTurn);
    expect(state.hello?.model).toBe("qwen3.8-flash-next-iq3_s");
    expect(state.health?.model).toBe("qwen3.8-flash-next-iq3_s");
  });

  it("shows the phase while the turn is in flight", () => {
    const mid = play(streamedTurn.slice(0, 7));
    expect(isBusy(mid)).toBe(true);
    expect(deriveCoreState(mid)).toBe("writing");
  });
});

describe("duplicate delivery", () => {
  it("refuses a frame whose sequence number was already applied", () => {
    // Two sockets on one page — what a dev-mode double mount used to produce — send every
    // frame twice. Without this, streamed text doubles and transcript keys collide.
    const first = hello();
    const started = ev("turn.started", { role: "user", text: "hello" }, TURN);
    const delta = ev("token.delta", { text: "Hi" }, TURN);

    const state = play([first, started, delta, started, delta]);

    expect(state.messages.map((m) => m.role)).toEqual(["user", "assistant"]);
    expect(state.messages.find((m) => m.role === "assistant")?.text).toBe("Hi");
    expect(new Set(state.messages.map((m) => m.id)).size).toBe(2);
  });

  it("accepts a reconnect hello that repeats the bus cursor", () => {
    // A hello carries the bus's last seq rather than a new one, so it must not be
    // mistaken for a duplicate: a reconnect has to be able to refresh the model.
    const first = hello("first");
    const health = ev("health.updated", { state: "connected", model: "first", busy: false });
    const again = {
      ...health,
      type: "session.hello",
      payload: {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: [],
        model: "second",
        max_context: 200,
        settings: [setting("llm.max_tokens", 4096, "settings")],
      },
    } as Event;

    const state = play([first, health, again]);
    expect(state.hello?.model).toBe("second");
    expect(state.hello?.max_context).toBe(200);
    expect(state.settings.map((s) => s.path)).toEqual(["llm.max_tokens"]);
  });
});

describe("turn endings", () => {
  it("marks a cancelled turn instead of presenting it as complete", () => {
    const state = play([
      ...streamedTurn.slice(0, 6),
      ev("turn.cancelled", { cancelled_by: "user" }, TURN),
    ]);
    const assistant = state.messages.find((m) => m.role === "assistant");

    expect(assistant?.text).toBe("Hi");
    expect(assistant?.outcome).toBe("cancelled");
    expect(assistant?.note).toBe("stopped by you");
    expect(isBusy(state)).toBe(false);
  });

  it("keeps a stop that arrived before the first token visible", () => {
    // There is no answer to mark in this case, and the transcript used to lose the turn
    // entirely — a prompt that looks like a click which did nothing.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "write at length" }, TURN),
      ev("status.phase", { phase: "queued", elapsed_s: 0 }, TURN),
      ev("turn.cancelled", { cancelled_by: "user" }, TURN),
    ]);
    const prompt = state.messages.find((m) => m.role === "user");

    expect(state.messages.filter((m) => m.role === "assistant")).toHaveLength(0);
    expect(prompt?.outcome).toBe("cancelled");
    expect(prompt?.note).toBe("stopped by you");
    expect(isBusy(state)).toBe(false);
  });

  it("surfaces a typed failure and keeps the transcript honest", () => {
    const state = play([
      ev("turn.started", { role: "user", text: "hello" }, TURN),
      ev("status.phase", { phase: "queued" }, TURN),
      ev("turn.failed", { code: "http_503", message: "generation rejected", retryable: true }, TURN),
    ]);
    const assistant = state.messages.find((m) => m.role === "assistant");

    expect(state.failure?.code).toBe("http_503");
    expect(state.failure?.retryable).toBe(true);
    expect(assistant?.outcome).toBe("failed");
    expect(deriveCoreState(state)).toBe("error");
  });

  it("does not invent an assistant message for a rejected submit", () => {
    // turn_in_progress carries a *different* turn_id and never started a turn.
    const busy = play(streamedTurn.slice(0, 6));
    const state = reducer(busy, {
      type: "event",
      at: 2_000,
      event: ev("turn.failed", {
        code: "turn_in_progress",
        message: "a turn is already running",
        retryable: true,
      }, "t_other"),
    });

    expect(state.messages.filter((m) => m.role === "assistant")).toHaveLength(1);
    expect(state.failure?.code).toBe("turn_in_progress");
    expect(isBusy(state)).toBe(true); // the real turn is still running
  });

  it("ignores phase updates from a turn that is not the active one", () => {
    const busy = play(streamedTurn.slice(0, 6));
    const state = reducer(busy, {
      type: "event",
      at: 2_000,
      event: ev("status.phase", { phase: "writing" }, "t_stale"),
    });
    expect(state.phase).toBe("thinking");
  });
});

describe("connection state", () => {
  it("reports offline when the socket is not open", () => {
    const state = reducer(play(streamedTurn), {
      type: "link",
      status: { state: "retrying", detail: "socket closed (1006)", attempts: 3 },
    });
    expect(deriveCoreState(state)).toBe("booting");
  });

  it("reports offline when the backend says the inference server is gone", () => {
    const state = reducer(play(streamedTurn), {
      type: "event",
      at: 3_000,
      event: ev("health.updated", { state: "offline", detail: "ConnectError" }),
    });
    expect(deriveCoreState(state)).toBe("offline");
  });

  it("shows a busy inference server as queued, not as a fault", () => {
    // Strata serves one slot. Someone else holding it is a wait, and the core used to
    // render it as FAULT while everything was working.
    const state = play([
      hello(),
      ev("health.updated", { state: "queued", model: "m", busy: true, queued: 1 }),
    ]);
    expect(deriveCoreState(state)).toBe("queued");
  });

  it("tracks the highest sequence number for reconnect replay", () => {
    expect(play(streamedTurn).lastSeq).toBe(streamedTurn.length);
  });
});

describe("the bus cursor, and the process behind it", () => {
  // These rules are about the numbers, so the numbers are written out rather than counted.
  function frame(seq: number, type: EventType, payload: unknown): Event {
    return { v: 1, seq, ts: "2026-10-12T00:00:00.000Z", type, payload } as Event;
  }
  function helloAt(seq: number, rows: SettingDescription[]): Event {
    return frame(seq, "session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: [],
      model: "m",
      max_context: 100,
      settings: rows,
    });
  }
  function stagedAt(seq: number, path: string, value: unknown): Event {
    return frame(seq, "settings.updated", {
      changed: {},
      persisted: true,
      secrets: [],
      staged: { [path]: value },
      staged_secrets: [],
      pending: { [path]: value },
      pending_secrets: [],
    });
  }
  function changedAt(seq: number, path: string, value: unknown): Event {
    return frame(seq, "settings.updated", {
      changed: { [path]: value },
      persisted: true,
      secrets: [],
      staged: {},
      staged_secrets: [],
      pending: {},
      pending_secrets: [],
    });
  }
  const rowAt = (state: MaximusState, path: string) => state.settings.find((s) => s.path === path);

  it("hears the process that came back after a restart, whose bus has counted from 1 again", () => {
    // The window stays open through ADR-051's restart, so it is the same page holding a cursor from
    // the old bus while the new one starts counting at 1. A hello that raised the cursor would make
    // every frame the new process sends read as already applied.
    const state = play([
      helloAt(400, [{ path: "logging.max_bytes", value: 4194304, source: "settings", live: false }]),
      stagedAt(401, "logging.max_bytes", 1048576),
      // The relaunched process: it adopted the staged value, so nothing is waiting on this one.
      helloAt(3, [{ path: "logging.max_bytes", value: 1048576, source: "settings", live: false }]),
      stagedAt(4, "logging.max_bytes", 4194304),
    ]);
    expect(rowAt(state, "logging.max_bytes")?.pending).toBe(4194304);
    expect(rowAt(state, "logging.max_bytes")?.has_pending).toBe(true);
    expect(state.lastSeq).toBe(4);
  });

  it("keeps the frames a reconnect replayed, which all sit below the hello's cursor", () => {
    // `resume_from` asks for what the drop lost. Those frames are older than the hello that opens the
    // new connection, so a hello that raised the cursor would drop exactly what was asked for.
    const state = play([
      helloAt(10, [{ path: "logging.level", value: "INFO", source: "default", live: true }]),
      changedAt(11, "logging.level", "DEBUG"),
      helloAt(20, [{ path: "logging.level", value: "DEBUG", source: "settings", live: true }]),
      changedAt(15, "logging.level", "WARNING"),
    ]);
    expect(rowAt(state, "logging.level")?.value).toBe("WARNING");
    expect(state.lastSeq).toBe(15);
  });

  it("still refuses a frame whose number has already been applied", () => {
    // The cursor exists because two sockets can be open on one backend, and a frame applied twice
    // doubles streamed text. Lowering it for a hello must not undo that.
    const once = play([
      helloAt(10, [{ path: "logging.level", value: "INFO", source: "default", live: true }]),
      changedAt(11, "logging.level", "DEBUG"),
    ]);
    const twice = reducer(once, {
      type: "event",
      at: 2_000,
      event: changedAt(11, "logging.level", "WARNING"),
    });
    expect(rowAt(twice, "logging.level")?.value).toBe("DEBUG");
  });
});

describe("a replay the buffer could not cover, and a command that was refused", () => {
  function frame(seqValue: number, type: EventType, payload: unknown): Event {
    return { v: 1, seq: seqValue, ts: "2026-10-12T00:00:00.000Z", type, payload } as Event;
  }
  function helloAt(seqValue: number): Event {
    return frame(seqValue, "session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: [],
      model: "m",
      max_context: 100,
      settings: [],
    });
  }
  function levelAt(seqValue: number, value: string): Event {
    return frame(seqValue, "settings.updated", {
      changed: { "logging.level": value },
      persisted: true,
      secrets: [],
      staged: {},
      staged_secrets: [],
      pending: {},
      pending_secrets: [],
    });
  }
  function gapAt(seqValue: number, resume: number, oldest: number, missing: number): Event {
    return frame(seqValue, "session.gap", {
      resume_from: resume,
      oldest_seq: oldest,
      missing,
    });
  }
  const level = (state: MaximusState) =>
    state.settings.find((s) => s.path === "logging.level")?.value;

  it("keeps the count of what the buffer had already overwritten", () => {
    const state = play([
      helloAt(10),
      levelAt(11, "DEBUG"),
      // The reconnect: hello at the new cursor, then the hole, then the replay that starts late.
      helloAt(20),
      gapAt(20, 12, 18, 5),
    ]);
    expect(state.replayGap).toEqual({ resume_from: 12, oldest_seq: 18, missing: 5 });
  });

  it("still applies the replay that follows the gap, which is older than the gap is", () => {
    // The gap frame carries the bus cursor like hello does. Raising the cursor to it would mark the
    // frames the reconnect asked for as already applied — the hole would then be reported and the
    // frames that *were* recovered thrown away anyway.
    const state = play([
      helloAt(10),
      levelAt(11, "DEBUG"),
      helloAt(20),
      gapAt(20, 12, 18, 5),
      levelAt(18, "WARNING"),
    ]);
    expect(level(state)).toBe("WARNING");
    expect(state.lastSeq).toBe(18);
  });

  it("stops believing a turn is running when the frame that ended it is in the hole", () => {
    // That a turn is still running is a belief this page holds from its start and delta frames plus
    // the absence of an end frame. The end frame is a moment, and a moment the bus has already
    // overwritten is gone for this socket for good — so the gap frame is the only evidence about it
    // the page will ever be handed. A composer still offering Stop, and a status line still reading
    // "writing" over text nobody is producing, would then be a claim about a turn that finished
    // while the wire was down.
    const running: Event[] = [
      { ...frame(11, "turn.started", { role: "user", text: "hello" }), turn_id: "t_alpha" },
      { ...frame(12, "status.phase", { phase: "writing", elapsed_s: 0.9 }), turn_id: "t_alpha" },
      { ...frame(13, "token.delta", { text: "Half an answer" }), turn_id: "t_alpha" },
    ];
    const state = play([helloAt(10), ...running, helloAt(20), gapAt(20, 14, 19, 4)]);

    expect(isBusy(state)).toBe(false);
    expect(state.phase).toBeNull();
    // The text it did produce stays, and stays the only record of that turn: the hole says "these
    // frames are missing", not "this answer never started".
    expect(state.messages).toHaveLength(2);
    expect(state.messages.at(-1)?.text).toBe("Half an answer");
    expect(state.messages.at(-1)?.streaming).toBe(false);
  });

  it("lets a turn that really is still running carry on after the gap closed it", () => {
    // The other half of the guess. The delta frames carry their own turn id, so an answer that is
    // genuinely still arriving keeps appending to the row the gap closed; what the gap took away is
    // the running indicator, and the next phase frame puts a phase back. This is what makes the
    // test above safe to write.
    const running: Event[] = [
      { ...frame(11, "turn.started", { role: "user", text: "hello" }), turn_id: "t_alpha" },
      { ...frame(12, "token.delta", { text: "Half an" }), turn_id: "t_alpha" },
    ];
    const state = play([
      helloAt(10),
      ...running,
      helloAt(20),
      gapAt(20, 14, 19, 4),
      { ...frame(21, "token.delta", { text: " answer" }), turn_id: "t_alpha" },
    ]);

    expect(state.messages).toHaveLength(2);
    expect(state.messages.at(-1)?.text).toBe("Half an answer");
  });

  it("repairs the call row a gap closed, when the finish frame for it arrives afterwards", () => {
    // The gap closed the row as an honest last word: at that moment nothing on the wire could still
    // bring an outcome. But a finish frame arriving *after* the gap — the reconnect that reported the
    // hole keeps streaming everything past it — is the outcome, turning up. The old match looked for
    // a still-running row, missed the closed one, and appended a `_late` duplicate: one call drawn
    // twice, once as "stopped with nothing to say" and once with its real result. One row, carrying
    // the outcome, is the repair — and it keeps the row's own identity, which is what the activity
    // list keys on.
    const started = {
      ...frame(11, "tool.started", {
        tool: "playwright_browser_navigate",
        server: "playwright",
        effect: "reversible-write",
        args_summary: 'url="https://example.com"',
      }),
      turn_id: "t_alpha",
    };
    const finished = {
      ...frame(21, "tool.finished", {
        tool: "playwright_browser_navigate",
        ok: true,
        duration_ms: 543,
        effect: "reversible-write",
      }),
      turn_id: "t_alpha",
    };
    const state = play([helloAt(10), started, helloAt(20), gapAt(20, 14, 19, 4), finished]);

    expect(state.toolCalls).toHaveLength(1);
    const row = state.toolCalls[0];
    expect(row.ok).toBe(true);
    expect(row.durationMs).toBe(543);
    expect(row.id).not.toContain("_late");
    // The merged row is the one that saw the call begin, not one invented by the finish frame.
    expect(row.argsSummary).toContain("example.com");
  });

  it("drops the previous connection's hole when a hello arrives", () => {
    // The gap describes one reconnect's replay. A hello is a fresh assessment of it, and a page that
    // kept the old number would say frames were lost under a connection that has since been handed
    // everything it asked for.
    const state = play([helloAt(10), gapAt(10, 4, 9, 4), helloAt(11)]);
    expect(state.replayGap).toBeNull();
  });

  it("does not let the stored log raise the cursor over the replay that follows it", () => {
    // The third connection-state frame, and the one the cursor rule used to miss: the transcript is
    // stamped with the bus cursor, so raising the cursor to it dropped every replayed frame that came
    // after it — a streamed answer eaten in silence, which is what `resume_from` exists to prevent.
    const state = play([
      helloAt(10),
      levelAt(11, "DEBUG"),
      helloAt(20),
      frame(20, "conversation.transcript", {
        conversation_id: "c_first",
        truncated: false,
        messages: [
          {
            role: "user",
            text: "capital of France?",
            state: "complete",
            turn_id: "t_1",
            created_at: "2026-10-11T09:00:00.000Z",
          },
        ],
      }),
      levelAt(15, "WARNING"),
    ]);
    expect(state.messages).toHaveLength(1);
    expect(level(state)).toBe("WARNING");
    expect(state.lastSeq).toBe(15);
  });

  it("closes a tool row whose finish frame fell in the hole", () => {
    // A call row stays "running…" on the strength of its start frame plus the absence of an end frame,
    // and that end frame is a moment the bus has already overwritten — the turn case above, one row
    // type over. Nothing on the wire can close it afterwards, so the gap is the only evidence this page
    // will ever be handed about a call that finished while the wire was down. It closes the row the way
    // `closedStreams` closes an answer: it says "that stopped", and invents no outcome to explain why.
    const started = {
      ...frame(11, "tool.started", {
        tool: "playwright_browser_navigate",
        server: "playwright",
        effect: "reversible-write",
        args_summary: 'url="https://example.com"',
      }),
      turn_id: "t_alpha",
    };
    const state = play([helloAt(10), started, helloAt(20), gapAt(20, 14, 19, 4)]);

    expect(state.toolCalls).toHaveLength(1);
    // Closed, and closed without a claim this page cannot back up: no duration, no ok, no error.
    expect(state.toolCalls[0].finishedAt).toBeDefined();
    expect(state.toolCalls[0].durationMs).toBeUndefined();
    expect(state.toolCalls[0].ok).toBeUndefined();
    expect(state.toolCalls[0].error).toBeUndefined();
  });

  it("keeps a refused command as its own notice, apart from a failed answer", () => {
    // A click that never became a turn has no turn to describe, so it must not land in `failure` —
    // and it must not vanish either, which is the reason the frame exists.
    const state = play([
      helloAt(1),
      frame(2, "command.failed", {
        command: "turn.submit",
        reason: "text was not accepted: string too long",
      }),
    ]);
    expect(state.commandFault).toEqual({
      command: "turn.submit",
      reason: "text was not accepted: string too long",
    });
    expect(state.failure).toBeNull();
    expect(state.messages).toHaveLength(0);
  });

  it("lets the person dismiss a refusal without touching anything else", () => {
    const faulted = play([
      helloAt(1),
      frame(2, "command.failed", { command: "<frame>", reason: "the frame was not JSON" }),
    ]);
    const cleared = reducer(faulted, { type: "clearCommandFault" });
    expect(cleared.commandFault).toBeNull();
    expect(cleared.hello).toEqual(faulted.hello);
    expect(cleared.lastSeq).toBe(faulted.lastSeq);
  });

  it("keeps a refusal across a reconnect, because the click still happened", () => {
    // Never replayed, so nothing will re-send it; dropping it on a drop would erase the only answer
    // a person ever got about a button that did nothing.
    const state = play([
      helloAt(1),
      frame(2, "command.failed", { command: "mcp.add", reason: "name was not accepted" }),
      helloAt(3),
    ]);
    expect(state.commandFault?.command).toBe("mcp.add");
  });

  it("ends the wait the faulted command started, instead of leaving the control disabled", () => {
    // This frame is the last-resort answer — a service raising, a known command type arriving with a
    // field it will not take — and after it no answering frame is coming. Every planned refusal
    // already releases its own marks; this is the case that used to leave a button saying "reading
    // the conversation…" forever, undoable only by a reconnect.
    const distilling = reducer(play([helloAt(1)]), { type: "skillDistilRequested" });
    expect(distilling.skillsDistilling).toBe(true);
    const faulted = reducer(distilling, {
      type: "event",
      at: 1_000,
      event: frame(2, "command.failed", {
        command: "skill.distil",
        reason: "the skills service raised an unexpected error",
      }),
    });
    expect(faulted.skillsDistilling).toBe(false);
    expect(faulted.commandFault?.reason).toBe("the skills service raised an unexpected error");
  });

  it("releases only the wait that command owns", () => {
    // The frame names the command, and the release is keyed to it: a fault on the registry lookup
    // must not unlock a download that is genuinely still running.
    const waiting = reducer(reducer(play([helloAt(1)]), { type: "mcpSearchRequested" }), {
      type: "skillInstallRequested",
      source: "microsoft/azure-skills",
      skill: "azure-prepare",
    });
    expect(waiting.mcpSearching).toBe(true);
    expect(waiting.skillsFetching).not.toBeNull();
    const faulted = reducer(waiting, {
      type: "event",
      at: 1_000,
      event: frame(2, "command.failed", { command: "mcp.search", reason: "the registry call raised" }),
    });
    expect(faulted.mcpSearching).toBe(false);
    expect(faulted.skillsFetching).not.toBeNull();
  });

  it("leaves a mark alone for a command that never set one", () => {
    // `job.run` reports its wait through the surface's own running id, so there is no mark here for a
    // fault about it to release — and releasing an unrelated one would say a different control's work
    // is over when it is not.
    const waiting = reducer(play([helloAt(1)]), { type: "skillDistilRequested" });
    const faulted = reducer(waiting, {
      type: "event",
      at: 1_000,
      event: frame(2, "command.failed", { command: "job.run", reason: "the scheduler refused" }),
    });
    expect(faulted.skillsDistilling).toBe(true);
    expect(faulted.commandFault?.command).toBe("job.run");
  });

  it("ends the update-source wait, which is a real command carrying a wait mark", () => {
    // `skill.update_source` re-fetches a downloaded skill and sets the same `skillsFetching` mark an
    // install does, so a fault about it has to release that mark or the row says "fetching…" over a
    // click that has already been answered. The install was in the table; the update was not.
    const waiting = reducer(play([helloAt(1)]), {
      type: "skillUpdateRequested",
      skillId: "azure-prepare",
    });
    expect(waiting.skillsFetching).toBe("azure-prepare");
    const faulted = reducer(waiting, {
      type: "event",
      at: 1_000,
      event: frame(2, "command.failed", {
        command: "skill.update_source",
        reason: "the fetcher raised an unexpected error",
      }),
    });
    expect(faulted.skillsFetching).toBeNull();
    expect(faulted.commandFault?.command).toBe("skill.update_source");
  });
});

describe("the reasoning guard, from the UI side (ADR-004, as amended by ADR-087)", () => {
  it("holds no reasoning for a turn that was never handed any", () => {
    // The boundary is a door now, and it starts shut: a turn that streamed while nobody asked
    // has no field for it at all. `streamedTurn` shows a `thinking` *phase* — that is the
    // progress label, which is not reasoning text and never was.
    const state = play(streamedTurn);
    expect(state.messages.some((m) => m.thinking !== undefined)).toBe(false);
    expect(JSON.stringify(state.messages)).not.toMatch(/reason/i);
  });

  // Written out rather than spliced into `streamedTurn`: the bus numbers every frame, and the
  // reducer refuses one whose seq is not ahead of the last it applied, so a frame inserted into a
  // copied list would be dropped as a duplicate delivery.
  function turnWithReasoning(...notes: string[]): Event[] {
    const frames = [
      hello(),
      ev("turn.started", { role: "user", text: "hello" }, TURN),
      ev("status.phase", { phase: "thinking", elapsed_s: 0.4 }, TURN),
    ];
    for (const note of notes) frames.push(ev("thinking.delta", { text: note }, TURN));
    frames.push(
      ev("token.delta", { text: "Hi" }, TURN),
      ev("token.delta", { text: " there" }, TURN),
      ev("turn.completed", { finish_reason: "stop", completion_tokens: 3, duration_s: 1.2 }, TURN),
    );
    return frames;
  }

  /**
   * The same frames, played by a window that has pressed the switch.
   *
   * Every test below that expects reasoning to be *present* has to start here, because the reducer
   * now drops these frames for a window that has not asked (ADR-087). That is not decoration: the
   * backend's gate is one flag on one runtime, so a second window's press streams notes to every
   * window attached, and this is the layer that keeps them out of a renderer that never asked.
   */
  function playAsked(frames: Event[]): MaximusState {
    return frames.reduce<MaximusState>(
      (state, event) => reducer(state, { type: "event", event, at: 1_000 }),
      reducer(online, { type: "thinkingShown", shown: true }),
    );
  }

  it("accumulates the reasoning of the turn it belongs to, and leaves the answer alone", () => {
    const state = playAsked(turnWithReasoning("they said ", "hello"));
    const assistant = state.messages.filter((m) => m.role === "assistant");
    // One row, not one per delta: the reasoning is a paragraph the reader unfolds, and the answer
    // it sits above is still the streamed text.
    expect(assistant).toHaveLength(1);
    expect(assistant[0].thinking).toBe("they said hello");
    expect(assistant[0].text).toBe("Hi there");
    expect(assistant[0].outcome).toBe("ok");
  });

  it("opens the assistant's row before the answer does, because reasoning arrives first", () => {
    // The frame order in the real stream: reasoning, then content. If the reducer waited for a
    // `token.delta` to open the row, the first reasoning deltas of every turn would be dropped.
    const state = playAsked([
      hello(),
      ev("turn.started", { role: "user", text: "hello" }, TURN),
      ev("thinking.delta", { text: "hmm" }, TURN),
    ]);
    const assistant = state.messages.find((m) => m.role === "assistant");
    expect(assistant?.thinking).toBe("hmm");
    expect(assistant?.text).toBe("");
    expect(assistant?.streaming).toBe(true);
  });

  it("keeps a scheduled job's reasoning out of the conversation", () => {
    // The same rule the job's token deltas follow: a run the clock started belongs to the Jobs
    // panel, and its working notes belong there with it.
    //
    // Played through `playAsked` on purpose. The window's own filter drops these frames too, so a
    // test that never opened the channel would pass with the job guard deleted and would read as a
    // pin that had been proven.
    const state = playAsked([
      hello(),
      ev("turn.started", { role: "user", text: "run", job_id: "j_morning" }, "t_job"),
      ev("thinking.delta", { text: "private notes" }, "t_job"),
    ]);
    expect(state.messages.some((m) => m.thinking !== undefined)).toBe(false);
  });

  it("drops the notes a second window asked for, because this one did not", () => {
    // The reason the window filters at all. The backend's `thinking.show` gate is one flag on the
    // runtime, not one per socket, so a second window pressing its switch streams these frames to
    // every window attached to this backend. Nothing here can stop them arriving; what this guard
    // decides is whether they reach this page's state, and the answer is no.
    //
    // Asserted as *no assistant row at all*, not merely as no `thinking` field: the frame is what
    // opens that row, so a guard that let it through would leave a half-built answer on screen in a
    // window that had asked for nothing.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "hello" }, TURN),
      ev("thinking.delta", { text: "another window's reasoning" }, TURN),
      ev("token.delta", { text: "Hi" }, TURN),
    ]);
    expect(JSON.stringify(state.messages)).not.toMatch(/another window/i);
    const assistant = state.messages.find((m) => m.role === "assistant");
    expect(assistant?.text).toBe("Hi");
    expect(assistant?.thinking).toBeUndefined();
  });

  it("keeps what already streamed when the switch goes off, and takes nothing after it", () => {
    // Turning it off is not an un-read. The words already on screen stay — the tooltip says so — and
    // what stops is the *next* frame, which is the only thing either layer can promise.
    let state = reducer(online, { type: "thinkingShown", shown: true });
    for (const event of turnWithReasoning("first note")) {
      state = reducer(state, { type: "event", event, at: 1_000 });
    }
    expect(state.messages.find((m) => m.role === "assistant")?.thinking).toBe("first note");
    state = reducer(state, { type: "thinkingShown", shown: false });
    for (const event of [
      ev("turn.started", { role: "user", text: "again" }, "t_beta"),
      ev("thinking.delta", { text: "second note" }, "t_beta"),
      ev("token.delta", { text: "again" }, "t_beta"),
    ]) {
      state = reducer(state, { type: "event", event, at: 2_000 });
    }
    const rows = state.messages.filter((m) => m.role === "assistant");
    // The second answer still arrives — the guard drops a frame type, not the turn — and it arrives
    // with no notes on it.
    expect(rows.map((m) => m.thinking)).toEqual(["first note", undefined]);
    expect(rows[1]?.text).toBe("again");
  });

  it("says the same thing twice without building a new state", () => {
    // The reducer's no-change-no-identity rule, applied to this action: `App.tsx` dispatches it from
    // an effect keyed on the preference, and an effect that re-runs must not re-render the tree.
    const asked = reducer(online, { type: "thinkingShown", shown: true });
    expect(reducer(asked, { type: "thinkingShown", shown: true })).toBe(asked);
  });

  it("has no thinking on a conversation restored from the store", () => {
    // The backend never stores reasoning, so a resume frame cannot carry it. This is the tripwire
    // for the day someone adds a column: the frame would grow a field, and a private trace that
    // survives a restart is exactly what SECURITY §6 says must not happen.
    const restored: EventPayloads["conversation.transcript"] = {
      conversation_id: "c_first",
      truncated: false,
      messages: [
        {
          role: "assistant",
          text: "Paris",
          state: "complete",
          turn_id: "t_1",
          created_at: "2026-10-11T09:00:00.000Z",
        },
      ],
    };
    const state = play([hello(), ev("conversation.transcript", restored)]);
    const assistant = state.messages.find((m) => m.role === "assistant");
    expect(assistant?.text).toBe("Paris");
    expect(assistant?.thinking).toBeUndefined();
  });
});

describe("resuming a stored conversation", () => {
  // Both connection-state frames carry the bus cursor, not a fresh sequence number.
  const cursor = 7;

  function hello(seqValue: number): Event {
    return {
      v: 1,
      seq: seqValue,
      ts: "2026-10-12T00:00:00.000Z",
      type: "session.hello",
      payload: {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: ["chat.stream", "persistence"],
        model: "qwen3.8-flash-next-iq3_s",
        max_context: 262144,
      },
    } as Event;
  }

  function stored(payload: EventPayloads["conversation.transcript"]): Event {
    return {
      v: 1,
      seq: cursor,
      ts: "2026-10-12T00:00:00.000Z",
      type: "conversation.transcript",
      payload,
    } as Event;
  }

  const log: EventPayloads["conversation.transcript"] = {
    conversation_id: "c_first",
    truncated: false,
    messages: [
      {
        role: "user",
        text: "capital of France?",
        state: "complete",
        turn_id: "t_1",
        created_at: "2026-10-11T09:00:00.000Z",
      },
      {
        role: "assistant",
        text: "Paris",
        state: "complete",
        turn_id: "t_1",
        model: "qwen3.8-flash-next-iq3_s",
        created_at: "2026-10-11T09:00:02.000Z",
      },
      {
        role: "assistant",
        text: "Once upon",
        state: "cancelled",
        turn_id: "t_2",
        created_at: "2026-10-11T09:01:00.000Z",
      },
    ],
  };

  it("paints the stored log on an empty screen", () => {
    const state = play([hello(cursor), stored(log)]);

    expect(state.messages.map((m) => [m.role, m.text])).toEqual([
      ["user", "capital of France?"],
      ["assistant", "Paris"],
      ["assistant", "Once upon"],
    ]);
    expect(state.messages.every((m) => !m.streaming)).toBe(true);
    expect(state.messages[1].startedAt).toBe(Date.parse("2026-10-11T09:00:02.000Z"));
    expect(isBusy(state)).toBe(false);
    expect(deriveCoreState(state)).toBe("idle");
  });

  it("marks an interrupted row without showing the marker the model is given", () => {
    const interrupted = play([hello(cursor), stored(log)]).messages[2];

    expect(interrupted.outcome).toBe("cancelled");
    expect(interrupted.note).toBe("response was interrupted");
    expect(interrupted.text).toBe("Once upon");
    expect(interrupted.text).not.toContain("[response was interrupted]");
  });

  it("keeps the conversation a page already has when a reconnect brings the log back", () => {
    // The log is written when a turn ends, so a turn streaming right now is not in it.
    // Replacing the transcript would delete text the user is watching.
    const live = play(streamedTurn);
    const after = reducer(live, { type: "event", event: stored(log), at: 2_000 });

    expect(after.messages.map((m) => m.text)).toEqual(["hello", "Hi there"]);
    expect(after.transcriptTruncated).toBe(false);
  });

  it("says when the log arrived as a window rather than the whole record", () => {
    const state = play([hello(cursor), stored({ ...log, truncated: true })]);
    expect(state.transcriptTruncated).toBe(true);
    expect(state.messages).toHaveLength(3);
  });
});

describe("the activity a stored conversation made", () => {
  // ADR-111. The words used to come back off the store on their own, which is how a person who
  // restarted the app found an answer on screen with no record of the calls that produced it.
  const cursor = 7;

  function hello(seqValue: number): Event {
    return {
      v: 1,
      seq: seqValue,
      ts: "2026-10-12T00:00:00.000Z",
      type: "session.hello",
      payload: {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: ["chat.stream", "persistence"],
        model: "qwen3.8-flash-next-iq3_s",
        max_context: 262144,
      },
    } as Event;
  }

  function stored(payload: EventPayloads["conversation.transcript"]): Event {
    return {
      v: 1,
      seq: cursor,
      ts: "2026-10-12T00:00:00.000Z",
      type: "conversation.transcript",
      payload,
    } as Event;
  }

  const log: EventPayloads["conversation.transcript"] = {
    conversation_id: "c_first",
    truncated: false,
    messages: [
      { role: "user", text: "open the page", state: "complete", turn_id: "t_1", created_at: "2026-10-11T09:00:00.000Z" },
      { role: "assistant", text: "it is open", state: "complete", turn_id: "t_1", created_at: "2026-10-11T09:00:03.000Z" },
    ],
  };

  const calls: NonNullable<EventPayloads["conversation.transcript"]["tool_calls"]> = [
    {
      turn_id: "t_1",
      tool: "playwright_browser_navigate",
      server: "playwright",
      effect: "read-only",
      args_summary: "url=https://example.com",
      ok: true,
      duration_ms: 601,
      approval: "allowed",
      created_at: "2026-10-11T09:00:03.000Z",
    },
    {
      turn_id: "t_1",
      tool: "playwright_browser_snapshot",
      server: "playwright",
      effect: "read-only",
      args_summary: "",
      ok: false,
      duration_ms: 0,
      error: "invalid_arguments",
      created_at: "2026-10-11T09:00:03.000Z",
    },
  ];

  it("paints the calls the stored conversation made, every one of them closed", () => {
    const state = play([hello(cursor), stored({ ...log, tool_calls: calls })]);

    expect(state.toolCalls.map((c) => [c.tool, c.ok])).toEqual([
      ["playwright_browser_navigate", true],
      ["playwright_browser_snapshot", false],
    ]);
    const [first, second] = state.toolCalls;
    expect(first.server).toBe("playwright");
    expect(first.argsSummary).toBe("url=https://example.com");
    expect(first.turnId).toBe("t_1");
    expect(first.durationMs).toBe(601);
    expect(first.approval).toBe("allowed");
    // Nothing on a restored row may still be waiting: the process that ran it is gone, and a
    // "running…" row over a dead one is the same lie a replayed `tool.parked` would tell.
    expect(state.toolCalls.every((c) => c.finishedAt !== undefined)).toBe(true);
    expect(second.error).toBe("invalid_arguments");
    expect(isBusy(state)).toBe(false);
  });

  it("keeps the newest calls when the frame carries more than the window draws", () => {
    const many = Array.from({ length: 20 }, (_, index) => ({
      ...calls[0],
      tool: `tool_${index}`,
    }));
    const state = play([hello(cursor), stored({ ...log, tool_calls: many })]);

    expect(state.toolCalls).toHaveLength(MAX_ACTIVITY);
    expect(state.toolCalls[0].tool).toBe("tool_8");
    expect(state.toolCalls.at(-1)?.tool).toBe("tool_19");
  });

  it("paints no activity for a conversation that used no tools", () => {
    const state = play([hello(cursor), stored(log)]);
    expect(state.toolCalls).toEqual([]);
  });

  it("leaves the activity alone on a screen that already has both", () => {
    // The guard on the messages, applied to the rows beside them: a reconnect's frame must not
    // overwrite what this window has been adding to.
    const live = play([hello(cursor), stored({ ...log, tool_calls: calls })]);
    const after = reducer(live, { type: "event", event: stored({ ...log, tool_calls: [] }), at: 3_000 });

    expect(after.toolCalls).toHaveLength(2);
    expect(after.toolCalls[0].tool).toBe("playwright_browser_navigate");
  });

  it("fills an activity list that a restart emptied", () => {
    // `session.hello` on a new launch drops the rows that described a turn in a dead process while
    // leaving the messages where they were. The transcript frame that follows is the only place the
    // recorded activity of the conversation on screen can come back from.
    const restored = play([hello(cursor), stored({ ...log, tool_calls: calls })]);
    const swept: MaximusState = { ...restored, toolCalls: [] };

    const after = reducer(swept, { type: "event", event: stored({ ...log, tool_calls: calls }), at: 4_000 });

    expect(after.messages).toBe(swept.messages);
    expect(after.toolCalls.map((c) => c.tool)).toEqual([
      "playwright_browser_navigate",
      "playwright_browser_snapshot",
    ]);
  });
});

describe("starting a new conversation", () => {
  const previous: EventPayloads["conversation.transcript"] = {
    conversation_id: "c_first",
    truncated: false,
    messages: [
      { role: "user", text: "I moved to Rotterdam", state: "complete", created_at: "2026-10-13T09:00:00.000Z" },
      { role: "assistant", text: "noted", state: "complete", created_at: "2026-10-13T09:00:03.000Z" },
    ],
  };

  it("clears the window and says what became of the conversation it closed", () => {
    // The store closed the old one; the page has to stop showing it and say where it went,
    // because "the button wiped my chat" and "the button put it where tonight's run will read
    // it" are the same screen with very different meanings. The 42 is the store's count behind
    // the 2 rows this window was showing — the transcript frame is capped, the log is not.
    const state = play([
      hello(),
      ev("conversation.transcript", previous),
      ev("conversation.started", {
        conversation_id: "c_second",
        at: "2026-10-14T08:12:00.000Z",
        closed_conversation_id: "c_first",
        closed_messages: 42,
        cancelled_turn: false,
      }),
    ]);

    expect(state.messages).toEqual([]);
    expect(state.transcriptTruncated).toBe(false);
    expect(state.conversation?.kind).toBe("started");
    expect(state.conversation?.closedMessages).toBe(42);
    expect(state.conversation?.closedConversationId).toBe("c_first");
    expect(state.conversation?.cancelledTurn).toBe(false);
  });

  it("clears the activity and the cards that belonged to the closed conversation", () => {
    // A boundary is not only the transcript. The tool rows, the approval card, the phase and
    // the active turn all describe work that belonged to the conversation that just closed;
    // left up, a conversation that has not started yet would be shown with another one's
    // activity under it — and a card still offering a decision over a turn the backend already
    // stopped is a click that does nothing, which is what this app refuses everywhere else.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "open the page" }, "t_old"),
      ev(
        "tool.started",
        { tool: "playwright_browser_navigate", server: "playwright", effect: "read-only", args_summary: "url=…" },
        "t_old",
      ),
      ev(
        "approval.requested",
        {
          approval_id: "ap1",
          tool: "maximus_shell_run",
          server: "maximus",
          effect: "code-execution",
          args_summary: "Get-Process",
          reason: "the model asked for a shell",
          expires_in_s: 120,
        },
        "t_old",
      ),
      ev("approvals.state", { grants: [{ tool: "maximus_shell_run", effect: "code-execution", uses: 3 }] }),
      ev("turn.cancelled", { cancelled_by: "user" }, "t_old"),
      ev("conversation.started", {
        conversation_id: "c_second",
        at: "2026-10-14T08:12:00.000Z",
        closed_conversation_id: "c_first",
        closed_messages: 2,
        cancelled_turn: true,
      }),
    ]);

    expect(state.messages).toEqual([]);
    expect(state.toolCalls).toEqual([]);
    expect(state.approvals).toEqual([]);
    expect(state.phase).toBeNull();
    expect(state.activeTurnId).toBeNull();
    expect(isBusy(state)).toBe(false);
    // The grant is a permission a person gave to a tool, not to a conversation. Closing one is
    // not the moment to take it back without being asked.
    expect(state.grants.map((g) => g.tool)).toEqual(["maximus_shell_run"]);
  });

  it("does not leave the stopped answer in the conversation that starts empty", () => {
    // The order the backend sends them in: `turn.cancelled` closes the old conversation's
    // business, and `conversation.started` then clears the screen. Read the other way round and
    // `closeTurn` would add a "response was interrupted" row to the new conversation.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "an answer going wrong" }, "t_old"),
      ev("token.delta", { text: "well, " }, "t_old"),
      ev("turn.cancelled", { cancelled_by: "user" }, "t_old"),
      ev("conversation.started", {
        conversation_id: "c_second",
        at: "2026-10-14T08:12:00.000Z",
        closed_conversation_id: "c_first",
        closed_messages: 2,
        cancelled_turn: true,
      }),
    ]);

    expect(state.messages).toEqual([]);
    expect(state.conversation?.cancelledTurn).toBe(true);
  });

  it("leaves the transcript exactly where it was when the backend refuses", () => {
    const state = play([
      hello(),
      ev("conversation.transcript", previous),
      ev("turn.started", { role: "user", text: "a turn that would not stop" }, "t_stuck"),
      ev("conversation.started", {
        at: "2026-10-14T08:12:00.000Z",
        closed_messages: 0,
        problem:
          "the running turn was stopped but did not finish in time, so the conversation was left as it was. Try again.",
        cancelled_turn: false,
      }),
    ]);

    expect(state.messages.map((m) => m.text)).toEqual([
      "I moved to Rotterdam",
      "noted",
      "a turn that would not stop",
    ]);
    expect(state.conversation?.kind).toBe("refused");
    expect(state.conversation?.problem).toContain("left as it was");
    // Half a boundary is worse than none: the screen keeps everything it had.
    expect(state.activeTurnId).toBe("t_stuck");
    expect(state.conversation?.cancelledTurn).toBe(false);
  });

  it("starts the next turn from an empty history", () => {
    const state = play([
      hello(),
      ev("conversation.transcript", previous),
      ev("conversation.started", {
        conversation_id: "c_second",
        at: "2026-10-14T08:12:00.000Z",
        closed_conversation_id: "c_first",
        closed_messages: 2,
        cancelled_turn: false,
      }),
      ev("turn.started", { role: "user", text: "and I cycle every day" }, "t_new"),
    ]);
    expect(state.messages.map((m) => m.text)).toEqual(["and I cycle every day"]);
  });

  it("clears the notice when the user dismisses it", () => {
    const state = play([
      hello(),
      ev("conversation.started", {
        conversation_id: "c_second",
        at: "2026-10-14T08:12:00.000Z",
        closed_conversation_id: "c_first",
        closed_messages: 2,
        cancelled_turn: false,
      }),
    ]);
    expect(state.conversation).not.toBeNull();
    expect(reducer(state, { type: "clearConversationNotice" }).conversation).toBeNull();
  });
});

describe("opening an older conversation again", () => {
  const loaded: EventPayloads["conversation.loaded"] = {
    conversation_id: "c_march",
    at: "2026-10-28T09:00:00.000Z",
    truncated: false,
    loaded_messages: 2,
    cancelled_turn: false,
    messages: [
      { role: "user", text: "the March thread", state: "complete", created_at: "2026-10-20T09:00:00.000Z" },
      { role: "assistant", text: "where we left it", state: "complete", created_at: "2026-10-20T09:00:04.000Z" },
    ],
  };

  it("replaces what was on screen, which is the difference from a reconnect", () => {
    // The transcript frame above refuses to paint over a non-empty screen, and this one has to. The
    // rows still showing belong to a conversation the person has just stopped typing into, and
    // leaving them there would let them answer a thread they can no longer see.
    const state = play([
      hello(),
      ev("conversation.transcript", {
        conversation_id: "c_now",
        truncated: false,
        messages: [
          { role: "user", text: "what is on screen", state: "complete", created_at: "2026-10-27T09:00:00.000Z" },
        ],
      }),
      ev("conversation.loaded", loaded),
    ]);

    expect(state.messages.map((m) => m.text)).toEqual(["the March thread", "where we left it"]);
    expect(state.conversation?.kind).toBe("loaded");
    expect(state.conversation?.action).toBe("load");
    expect(state.conversation?.conversationId).toBe("c_march");
  });

  it("clears the activity that belonged to the conversation being left", () => {
    // The same list of things the boundary clears, for the same reason: they describe work that
    // belonged to a different conversation, and a card still offering a decision over a turn the
    // backend stopped before it moved anything is a click that can do nothing.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "open the page" }, "t_old"),
      ev(
        "tool.started",
        { tool: "playwright_browser_navigate", server: "playwright", effect: "read-only", args_summary: "url=…" },
        "t_old",
      ),
      ev(
        "approval.requested",
        {
          approval_id: "ap1",
          tool: "maximus_shell_run",
          server: "maximus",
          effect: "code-execution",
          args_summary: "Get-Process",
          reason: "the model asked for a shell",
          expires_in_s: 120,
        },
        "t_old",
      ),
      ev("approvals.state", { grants: [{ tool: "maximus_shell_run", effect: "code-execution", uses: 3 }] }),
      ev("conversation.loaded", { ...loaded, cancelled_turn: true }),
    ]);

    expect(state.toolCalls).toEqual([]);
    expect(state.approvals).toEqual([]);
    expect(state.phase).toBeNull();
    expect(state.activeTurnId).toBeNull();
    expect(isBusy(state)).toBe(false);
    expect(state.conversation?.cancelledTurn).toBe(true);
    // A grant is a permission given to a tool, not to a conversation. Changing which conversation is
    // open is not the moment to take one back without being asked.
    expect(state.grants.map((g) => g.tool)).toEqual(["maximus_shell_run"]);
  });

  it("brings the adopted conversation its own recorded activity", () => {
    // ADR-111. The frame that replaces the rows carries the calls those rows made, and this boundary
    // replaces the activity along with them: the list on screen after a load describes the
    // conversation that was just opened, and nothing that belonged to the one before it.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "open the page" }, "t_old"),
      ev(
        "tool.started",
        { tool: "windows_Click", server: "windows-mcp", effect: "destructive", args_summary: "x=1" },
        "t_old",
      ),
      ev(
        "conversation.loaded",
        {
          ...loaded,
          tool_calls: [
            {
              turn_id: "t_march",
              tool: "playwright_browser_navigate",
              server: "playwright",
              effect: "read-only",
              args_summary: "url=https://example.com",
              ok: true,
              duration_ms: 601,
              approval: "allowed",
              created_at: "2026-10-20T09:00:04.000Z",
            },
          ],
        },
      ),
    ]);

    expect(state.toolCalls.map((c) => [c.tool, c.turnId])).toEqual([
      ["playwright_browser_navigate", "t_march"],
    ]);
    expect(state.toolCalls[0].startedAt).toBe(Date.parse("2026-10-20T09:00:04.000Z"));
    expect(state.toolCalls[0].finishedAt).toBe(state.toolCalls[0].startedAt);
    expect(isBusy(state)).toBe(false);
  });

  it("does not leave the stopped answer on the screen the load replaces", () => {
    // The order the backend sends them in, and the reason for it: the cancelled turn belongs to the
    // conversation being left, so it is closed first and the rows that arrive afterwards are the
    // adopted conversation's. Read the other way round, an "interrupted" row from the old thread
    // would sit at the bottom of the new one.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "a slow one" }, "t_old"),
      ev("token.delta", { text: "par" }, "t_old"),
      ev("turn.cancelled", { cancelled_by: "user" }, "t_old"),
      ev("conversation.loaded", { ...loaded, cancelled_turn: true }),
    ]);

    expect(state.messages.map((m) => m.text)).toEqual(["the March thread", "where we left it"]);
  });

  it("names the store's count when the window was given fewer rows than the log holds", () => {
    // The transcript frame is capped; the conversation is not. The banner has to say "120 messages,
    // the last 50 of them are on screen" rather than let the count on screen be the claim.
    const state = play([hello(), ev("conversation.loaded", { ...loaded, loaded_messages: 120, truncated: true })]);

    expect(state.messages).toHaveLength(2);
    expect(state.transcriptTruncated).toBe(true);
    expect(state.conversation?.loadedMessages).toBe(120);
  });

  it("keeps the rows it was showing when the backend refuses", () => {
    const state = play([
      hello(),
      ev("conversation.transcript", {
        conversation_id: "c_now",
        truncated: false,
        messages: [
          { role: "user", text: "what is on screen", state: "complete", created_at: "2026-10-27T09:00:00.000Z" },
        ],
      }),
      ev("conversation.loaded", {
        at: "2026-10-28T09:00:00.000Z",
        messages: [],
        truncated: false,
        loaded_messages: 0,
        cancelled_turn: false,
        problem: "that is the conversation you are already in",
      }),
    ]);

    expect(state.messages.map((m) => m.text)).toEqual(["what is on screen"]);
    expect(state.conversation?.kind).toBe("refused");
    // The word the banner picks, and the reason the notice carries which button it answers: "not
    // started" about a load describes a thing that was never being started.
    expect(state.conversation?.action).toBe("load");
    expect(state.conversation?.problem).toBe("that is the conversation you are already in");
  });

  it("types the next turn into the conversation that was loaded", () => {
    const state = play([hello(), ev("conversation.loaded", loaded), ev("turn.started", { role: "user", text: "carry on then" }, "t_new")]);

    expect(state.messages.map((m) => m.text)).toEqual([
      "the March thread",
      "where we left it",
      "carry on then",
    ]);
  });
});

describe("answers that never arrive", () => {
  it("shows a turn that produced no answer text at all", () => {
    // Measured against Strata: a reasoning model can spend the whole token budget on
    // private reasoning and finish with `length` and nothing to show. The UI must say so.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "list everything" }, "t_empty"),
      ev(
        "turn.failed",
        {
          code: "empty_response",
          message: "the model finished without writing any answer text — it used the whole 2048-token budget thinking",
          retryable: true,
        },
        "t_empty",
      ),
    ]);

    const last = state.messages.at(-1);
    expect(last?.role).toBe("assistant");
    expect(last?.outcome).toBe("failed");
    expect(last?.note).toContain("without writing any answer text");
    expect(state.failure?.code).toBe("empty_response");
    expect(isBusy(state)).toBe(false);
  });

  it("says when an answer was cut off at the token limit", () => {
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "list everything" }, "t_short"),
      ev("token.delta", { text: "Linux\nWindows\nPlan 9" }, "t_short"),
      ev("turn.completed", { finish_reason: "length" }, "t_short"),
    ]);

    const answer = state.messages.at(-1);
    expect(answer?.outcome).toBe("ok");
    expect(answer?.note).toBe("the answer hit the token limit");
    expect(state.failure).toBeNull();
  });
});

describe("an answer from a tool loop that was closed on it", () => {
  // The backend no longer throws the work away when a turn runs out of tool rounds: it closes
  // the loop and asks for an answer out of the results it gathered. The answer is real but
  // partial, and the reader has to be able to tell — otherwise a flight search that stopped at
  // the ceiling reads like a finished one.
  it("labels an answer that came from the round ceiling", () => {
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "find me a cheap flight" }, "t_rounds"),
      ev("token.delta", { text: "I checked three sites; the fourth never loaded." }, "t_rounds"),
      ev(
        "turn.completed",
        {
          finish_reason: "stop",
          duration_s: 31.4,
          stopped_reason: "tool_round_limit",
          stopped_at_rounds: 12,
        },
        "t_rounds",
      ),
    ]);

    const answer = state.messages.at(-1);
    // A partial answer is still an answer: the turn completed, and the note is what says how far
    // it got.
    expect(answer?.outcome).toBe("ok");
    expect(answer?.note).toContain("tool-step limit (12)");
    expect(answer?.note).toContain("from what it had gathered so far");
    expect(state.failure).toBeNull();
    expect(isBusy(state)).toBe(false);
  });

  it("keeps BOTH notes when the closed loop's answer then hits the token limit too", () => {
    // The two facts ride one frame and neither cancels the other: the loop was closed on the
    // model at the round ceiling, AND the answer it was then asked for ran out of tokens
    // (finish_reason "length"). The note used to be one variable assigned twice, so the second
    // truth overwrote the first and the reader saw only the tool-step sentence - a token-cut
    // answer presented as a merely-looped one. (D1, 2026-11-12 audit.)
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "find me a cheap flight" }, "t_both"),
      ev("token.delta", { text: "I checked three sites; the fourth never loaded." }, "t_both"),
      ev(
        "turn.completed",
        {
          finish_reason: "length",
          duration_s: 47.9,
          stopped_reason: "tool_round_limit",
          stopped_at_rounds: 12,
        },
        "t_both",
      ),
    ]);

    const answer = state.messages.at(-1);
    expect(answer?.outcome).toBe("ok");
    expect(answer?.note).toContain("tool-step limit (12)");
    expect(answer?.note).toContain("token limit");
  });

  it("labels an answer from a loop closed on a repeated call", () => {
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "open that page again" }, "t_repeat"),
      ev("token.delta", { text: "I opened it twice and then stopped." }, "t_repeat"),
      ev(
        "turn.completed",
        { finish_reason: "stop", stopped_reason: "tool_repeat_limit", stopped_at_rounds: 3 },
        "t_repeat",
      ),
    ]);

    const answer = state.messages.at(-1);
    expect(answer?.outcome).toBe("ok");
    expect(answer?.note).toContain("repeating the same tool call");
    expect(answer?.note).toContain("from what it had gathered so far");
  });

  it("leaves no note when the model closed its own loop", () => {
    const state = play(streamedTurn);
    expect(state.messages.at(-1)?.note).toBeUndefined();
  });
});

describe("the ceiling on this window's own message list", () => {
  /*
   * The arithmetic is in turns and the ceiling is in rows: a turn is a prompt plus an answer box, so
   * `MAX_MESSAGES / 2 + 15` turns is thirty rows past the cap. The numbers here are pinned to the
   * constant rather than to a literal so that changing the ceiling moves the test with it — and the
   * test still fails if someone caps the list without counting what fell off, because the count is a
   * separate assertion.
   */
  const OVER = 15;
  const TURNS = MAX_MESSAGES / 2 + OVER;

  function session(turns: number, from = 0): Event[] {
    const events: Event[] = [];
    for (let i = from; i < from + turns; i += 1) {
      const turn = `t_long_${i}`;
      events.push(
        ev("turn.started", { role: "user", text: `prompt ${i}` }, turn),
        ev("token.delta", { text: `answer ${i}` }, turn),
        ev("turn.completed", { finish_reason: "stop", completion_tokens: 1, duration_s: 0.1 }, turn),
      );
    }
    return events;
  }

  function longSession(turns = TURNS): MaximusState {
    return play([hello(), ...session(turns)]);
  }

  function dispatch(state: MaximusState, events: Event[]): MaximusState {
    return events.reduce<MaximusState>(
      (next, event) => reducer(next, { type: "event", event, at: 1_000 }),
      state,
    );
  }

  it("holds at most the ceiling's worth of rows, and the rows it holds are the newest", () => {
    const state = longSession();
    expect(state.messages.length).toBe(MAX_MESSAGES);
    // Twenty-nine rows off the top would leave prompt 14 standing; thirty leaves prompt 15.
    expect(state.messages[0].text).toBe(`prompt ${OVER}`);
    expect(state.messages.at(-1)?.text).toBe(`answer ${TURNS - 1}`);
  });

  it("counts what it dropped, so the transcript can say how much is above its own top", () => {
    // The count is the finding, not the trim: a list that quietly lost its beginning is the same
    // defect as a replay hole the frame says nothing about, and `replayGap` is the precedent.
    expect(longSession().droppedMessages).toBe(2 * OVER);
  });

  it("adds the drops up rather than replacing the count", () => {
    // Ten more turns on a list that already lost thirty rows has lost fifty, not ten. "Ten" would be a
    // number the person could not check against anything, because the top of the list keeps moving.
    const next = dispatch(longSession(), session(10, TURNS));
    expect(next.messages.length).toBe(MAX_MESSAGES);
    expect(next.droppedMessages).toBe(2 * OVER + 2 * 10);
    expect(next.messages.at(-1)?.text).toBe(`answer ${TURNS + 9}`);
  });

  it("keeps the count at zero while nothing is dropped", () => {
    const state = play(streamedTurn);
    expect(state.droppedMessages).toBe(0);
    expect(state.messages.length).toBe(2);
  });

  it("still splices a delta into the answer that is streaming, after a drop", () => {
    /*
     * The one way a ceiling could corrupt the transcript instead of trimming it: cut the row a delta
     * belongs to and the next delta opens a second answer box mid-turn, so the turn in flight has to
     * survive. It does, because the newest rows are the ones kept and the turn in flight is the newest
     * — which is why the oldest go, and this is the assertion rather than the argument.
     */
    const live = "t_live";
    let state = play([
      hello(),
      ...session(TURNS),
      ev("turn.started", { role: "user", text: "the one still arriving" }, live),
      ev("token.delta", { text: "first half" }, live),
    ]);
    expect(state.messages.length).toBe(MAX_MESSAGES);
    state = dispatch(state, [ev("token.delta", { text: " and the second" }, live)]);
    expect(state.messages.length).toBe(MAX_MESSAGES);
    expect(state.messages.filter((m) => m.turnId === live)).toHaveLength(2);
    expect(state.messages.at(-1)?.text).toBe("first half and the second");
    expect(state.messages.at(-1)?.streaming).toBe(true);
  });

  it("starts the count over when the transcript on screen is replaced whole", () => {
    // Three frames replace it: the boundary, a load of an older conversation, and a reconnect's
    // transcript paint. A new conversation has lost nothing, so a count carried into it would be a
    // number about rows that are not on this list.
    const dropped = longSession();
    expect(dropped.droppedMessages).toBe(2 * OVER);

    const boundary = dispatch(dropped, [
      ev("conversation.started", {
        conversation_id: "c_second",
        at: "2026-10-14T08:12:00.000Z",
        closed_conversation_id: "c_first",
        closed_messages: 430,
        cancelled_turn: false,
      }),
    ]);
    expect(boundary.messages).toEqual([]);
    expect(boundary.droppedMessages).toBe(0);

    const loaded = dispatch(dropped, [
      ev("conversation.loaded", {
        conversation_id: "c_older",
        at: "2026-10-13T10:00:00.000Z",
        truncated: false,
        loaded_messages: 2,
        cancelled_turn: false,
        messages: [
          {
            role: "user",
            text: "an older thread",
            state: "complete",
            turn_id: "t_old",
            created_at: "2026-10-09T09:00:00.000Z",
          },
          {
            role: "assistant",
            text: "and its answer",
            state: "complete",
            turn_id: "t_old",
            created_at: "2026-10-09T09:00:04.000Z",
          },
        ],
      }),
    ]);
    expect(loaded.messages.length).toBe(2);
    expect(loaded.droppedMessages).toBe(0);

    // A transcript paint only ever lands on an empty screen, so the carried count is set by hand:
    // this is the state a page would be in if it had dropped rows and then lost them to a boundary.
    const painted = dispatch({ ...dropped, messages: [] }, [
      ev("conversation.transcript", {
        conversation_id: "c_first",
        truncated: false,
        messages: [
          {
            role: "assistant",
            text: "Paris",
            state: "complete",
            turn_id: "t_1",
            created_at: "2026-10-11T09:00:00.000Z",
          },
        ],
      }),
    ]);
    expect(painted.messages.length).toBe(1);
    expect(painted.droppedMessages).toBe(0);
  });

  it("cannot be tripped by the store's own transcript window", () => {
    /*
     * `TRANSCRIPT_LIMIT` is 50 rows and the ceiling is eight times that, so the two notices can never
     * disagree on a transcript nobody has added to yet: the store's line says the log is longer, this
     * window's line stays silent. Pinned at the store's own number because that number is what the
     * backend sends, not what this file hopes.
     */
    const rows = Array.from({ length: 50 }, (_unused, index) => ({
      role: "user" as const,
      text: `stored row ${index}`,
      state: "complete" as const,
      turn_id: `t_store_${index}`,
      created_at: "2026-10-11T09:00:00.000Z",
    }));
    const state = dispatch({ ...longSession(), messages: [], droppedMessages: 0 }, [
      ev("conversation.transcript", { conversation_id: "c_first", truncated: true, messages: rows }),
    ]);
    expect(state.messages.length).toBe(50);
    expect(state.transcriptTruncated).toBe(true);
    expect(state.droppedMessages).toBe(0);
  });
});

describe("settings", () => {
  it("paints the panel from the snapshot the backend sent", () => {
    const state = play([
      hello("m", [
        setting("llm.max_tokens", 8192, "config"),
        setting("paths.data_dir", "C:/Users/user/AppData/Local/Maximus", "default", false),
      ]),
    ]);

    expect(state.settings.map((s) => s.path)).toEqual(["llm.max_tokens", "paths.data_dir"]);
    expect(state.settings.find((s) => s.path === "llm.max_tokens")?.source).toBe("config");
    expect(state.settings.find((s) => s.path === "paths.data_dir")?.live).toBe(false);
  });

  it("keeps the panel current when the backend confirms a change", () => {
    const state = play([
      hello("m", [setting("llm.max_tokens", 8192, "config")]),
      ev("settings.updated", { changed: { "llm.max_tokens": 4096 }, persisted: true }),
    ]);

    const item = state.settings.find((s) => s.path === "llm.max_tokens");
    expect(item?.value).toBe(4096);
    // The user set it through the panel, so the panel may say so.
    expect(item?.source).toBe("settings");
    expect(state.settingsNotice?.kind).toBe("updated");
    expect(state.settingsNotice?.changed).toEqual(["llm.max_tokens"]);
  });

  it("keeps the choices a row offers when the value under them changes", () => {
    // The engine picker is built from `options`, which arrive on the describe frame and nowhere
    // else. A fold that dropped them would turn the picker into a free-text box with no error and
    // no sign anything had changed.
    const engines = ["strata", "anthropic", "openai", "ollama", "custom"];
    const state = play([
      hello("m", [{ path: "llm.engine", value: "strata", source: "default", live: true, options: engines }]),
      ev("settings.updated", { changed: { "llm.engine": "ollama" }, persisted: true }),
    ]);
    const row = state.settings.find((s) => s.path === "llm.engine");
    expect(row?.value).toBe("ollama");
    expect(row?.options).toEqual(engines);
  });

  it("takes the row the frame re-described, and the value fold when it did not", () => {
    // `effective` is what the prompt box is filled from and `restore` is what its `default` button
    // sends. Both move with the value and neither is in `changed`, so a fold that kept the pair from
    // before the patch was drawing a prompt this process had stopped using — measured 2026-11-01 in
    // the dev window: the clear reached the file and the process, and the box went on holding the
    // 505 characters that had just been removed.
    const prompt: SettingDescription = {
      path: "system_prompt",
      value: "Answer in French.",
      source: "settings",
      live: true,
      effective: "Answer in French.",
      restore: "",
    };

    const cleared = play([
      hello("m", [prompt]),
      ev("settings.updated", {
        changed: { system_prompt: "" },
        persisted: true,
        rows: [
          { ...prompt, value: "", source: "default", effective: "You are Maximus.", restore: null },
        ],
      }),
    ]);
    // One row per path, whatever the frame carries. Measured 2026-11-01 in the window one patch
    // deep: the list came back holding `system_prompt` twice, so the panel drew two textareas under
    // one label with one id between them. The push loop below the fold is for paths the page has
    // never seen, and a patch to a row it is already drawing is not one of those.
    expect(cleared.settings.filter((s) => s.path === "system_prompt")).toHaveLength(1);

    const row = cleared.settings.find((s) => s.path === "system_prompt");
    expect(row?.value).toBe("");
    // The box refills from what the process uses now, and the button goes with the patch that undid it.
    expect(row?.effective).toBe("You are Maximus.");
    expect(row?.restore ?? null).toBeNull();
    // And who chose this value is the description's business, not the fold's.
    expect(row?.source).toBe("default");

    // A backend that sends no `rows` folds the way it always did: the value moves, and nothing else
    // about the row is invented here.
    const older = play([
      hello("m", [prompt]),
      ev("settings.updated", { changed: { system_prompt: "Answer in German." }, persisted: true }),
    ]);
    const kept = older.settings.find((s) => s.path === "system_prompt");
    expect(kept?.value).toBe("Answer in German.");
    expect(kept?.effective).toBe("Answer in French.");
    expect(older.settings.filter((s) => s.path === "system_prompt")).toHaveLength(1);
  });

  it("drops a way back the frame stopped mentioning", () => {
    // The wire's shape, not the test's. `build_event` dumps every payload with `exclude_none`, so a row
    // whose `restore` is None arrives carrying no `restore` key at all — measured 2026-11-01, the row
    // for a cleared standing instruction carries `effective, has_pending, has_value, live,
    // option_notes, options, patchable, path, secret, source, value`. The test above writes
    // `restore: null` by hand, which is a frame the backend never sends, and so it stayed green over
    // what the dev window showed at 18:03:01: the prompt back on the built-in wording, its box refilled
    // from `effective`, and the `default` button still on screen offering a patch that changes nothing.
    // The two clock rows ADR-136 adds have the same shape (`restore` is `""` / `false` only while the
    // row is off the built-in), so this is the fold that decides whether their buttons can be retired.
    const prompt: SettingDescription = {
      path: "system_prompt",
      value: "Answer in French.",
      source: "settings",
      live: true,
      effective: "Answer in French.",
      restore: "",
    };
    const cleared = play([
      hello("m", [prompt]),
      ev("settings.updated", {
        changed: { system_prompt: "" },
        persisted: true,
        rows: [
          {
            path: "system_prompt",
            value: "",
            source: "settings",
            live: true,
            effective: "You are Maximus.",
          },
        ],
      }),
    ]);
    const row = cleared.settings.find((s) => s.path === "system_prompt");
    expect(row?.value).toBe("");
    expect(row?.effective).toBe("You are Maximus.");
    expect(row?.restore).toBeUndefined();
    expect(cleared.settings.filter((s) => s.path === "system_prompt")).toHaveLength(1);
  });

  it("keeps a credential out of the panel and says only that one is now set", () => {
    // The backend masks a credential out of `changed` and names it in `secrets` instead. This fold
    // has to hold up on its own as well: a frame that did carry a key would put it in this state,
    // and from here into an input's `value` attribute, in a document any script in the webview can
    // read. That is the leak the wire masking exists to close.
    const keyRow: SettingDescription = {
      path: "llm.api_key",
      value: "",
      source: "default",
      live: true,
      secret: true,
      has_value: false,
    };

    const set = play([
      hello("m", [keyRow]),
      ev("settings.updated", {
        changed: { "llm.api_key": "", "llm.engine": "anthropic" },
        persisted: true,
        secrets: ["llm.api_key"],
      }),
    ]);
    expect(set.settings.find((s) => s.path === "llm.api_key")?.value).toBe("");
    expect(set.settings.find((s) => s.path === "llm.api_key")?.has_value).toBe(true);
    expect(set.settingsNotice?.changed).toEqual(["llm.api_key", "llm.engine"]);

    // A backend that leaked one into `changed` still does not get it stored.
    const leaked = play([
      hello("m", [keyRow]),
      ev("settings.updated", {
        changed: { "llm.api_key": "sk-leaked" },
        persisted: true,
        secrets: ["llm.api_key"],
      }),
    ]);
    expect(leaked.settings.find((s) => s.path === "llm.api_key")?.value).toBe("");

    // And clearing one lands the other way: an empty value, and no mention in `secrets`.
    const cleared = play([
      hello("m", [{ ...keyRow, has_value: true }]),
      ev("settings.updated", { changed: { "llm.api_key": "" }, persisted: true, secrets: [] }),
    ]);
    expect(cleared.settings.find((s) => s.path === "llm.api_key")?.has_value).toBe(false);
  });

  it("says when a change is live but never reached the disk", () => {
    const state = play([
      hello(),
      ev("settings.updated", { changed: { "llm.temperature": 0.4 }, persisted: false }),
    ]);

    expect(state.settings.find((s) => s.path === "llm.temperature")?.value).toBe(0.4);
    expect(state.settingsNotice?.persisted).toBe(false);
  });

  it("shows the refusal and changes no value", () => {
    const state = play([
      hello("m", [setting("server.port", 0, "default", false)]),
      ev("settings.rejected", {
        reason: "these settings need the app to be restarted, so they were not changed",
        fields: ["server.port"],
      }),
    ]);

    expect(state.settings.find((s) => s.path === "server.port")?.value).toBe(0);
    expect(state.settingsNotice?.kind).toBe("rejected");
    expect(state.settingsNotice?.fields).toEqual(["server.port"]);
  });

  it("keeps a settings refusal out of the conversation", () => {
    // A refused patch is not a failed turn. Routing it into `failure` would light the core
    // up as faulty and put the message in the transcript, where nothing happened.
    const streaming = play(streamedTurn.slice(0, 6));
    const state = reducer(streaming, {
      type: "event",
      event: ev("settings.rejected", { reason: "not a setting this build knows", fields: ["llm.temp"] }),
      at: 2_000,
    });

    expect(state.failure).toBeNull();
    expect(state.messages).toEqual(streaming.messages);
    expect(isBusy(state)).toBe(true);
    expect(deriveCoreState(state)).toBe("thinking");
  });

  it("survives a hello from a backend that predates the settings field", () => {
    // A sidecar built before this field existed is a real state during development. The
    // panel has nothing to show; the page does not crash.
    const legacy = {
      v: 1,
      seq: 1,
      ts: "2026-10-12T00:00:00.000Z",
      type: "session.hello",
      payload: {
        backend_version: "0.0.9",
        protocol: 1,
        capabilities: [],
        model: "m",
        max_context: 100,
      },
    } as unknown as Event;

    const state = play([legacy]);
    expect(state.hello?.model).toBe("m");
    expect(state.settings).toEqual([]);
  });

  it("clears the notice when the user dismisses it", () => {
    const changed = play([
      hello(),
      ev("settings.updated", { changed: { "llm.temperature": 0.4 }, persisted: true }),
    ]);
    expect(changed.settingsNotice).not.toBeNull();
    expect(reducer(changed, { type: "clearSettingsNotice" }).settingsNotice).toBeNull();
  });
});

describe("settings waiting for a restart", () => {
  /** A restart-required row, as the backend describes one (ADR-051). */
  function pendingRow(path: string, value: unknown): SettingDescription {
    return { path, value, source: "default", live: false, restart_reason: "the log handler is open" };
  }

  it("stages a restart-required change without moving the running value", () => {
    const state = play([
      hello("m", [pendingRow("logging.level", "INFO")]),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "logging.level": "DEBUG" },
        pending: { "logging.level": "DEBUG" },
      }),
    ]);

    const row = state.settings.find((s) => s.path === "logging.level");
    // Both halves, kept apart: this process still runs with INFO, and DEBUG is what the next launch
    // will read. A fold that moved `value` would tell the person the change had landed.
    expect(row?.value).toBe("INFO");
    expect(row?.pending).toBe("DEBUG");
    expect(row?.has_pending).toBe(true);
    // The notice describes *this* patch, and the honest version of it says nothing was applied.
    expect(state.settingsNotice?.changed).toEqual([]);
    expect(state.settingsNotice?.staged).toEqual(["logging.level"]);
  });

  it("carries the whole waiting set, so a plan staged elsewhere is a plan this window can name", () => {
    // The panel builds its restart offer off the rows, and the rows are only as current as the last
    // frame. A delta would leave this window offering to relaunch the app for a plan it cannot list.
    const state = play([
      hello("m", [pendingRow("logging.level", "INFO"), pendingRow("dream.enabled", false)]),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "logging.level": "DEBUG" },
        pending: { "logging.level": "DEBUG" },
      }),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "dream.enabled": true },
        pending: { "logging.level": "DEBUG", "dream.enabled": true },
      }),
    ]);

    expect(state.settings.filter((s) => s.has_pending).map((s) => s.path)).toEqual([
      "logging.level",
      "dream.enabled",
    ]);
    expect(state.settings.find((s) => s.path === "dream.enabled")?.pending).toBe(true);
  });

  it("takes the offer away when the staged value is put back", () => {
    // Withdrawing has no delta — nothing changed, nothing was staged, and the notice says so. Only
    // the waiting set can report that a row stopped waiting, and a window that missed that keeps
    // offering a restart for a plan that is already gone, and shows a value nobody chose.
    const staged = play([
      hello("m", [pendingRow("logging.level", "INFO")]),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "logging.level": "DEBUG" },
        pending: { "logging.level": "DEBUG" },
      }),
    ]);
    const withdrawn = reducer(staged, {
      type: "event",
      event: ev("settings.updated", { changed: {}, persisted: true, staged: {}, pending: {} }),
      at: 2_000,
    });

    const row = withdrawn.settings.find((s) => s.path === "logging.level");
    expect(row?.has_pending).toBe(false);
    expect(row?.pending).toBeUndefined();
    expect(row?.value).toBe("INFO");
  });

  it("treats a staged false, empty string or zero as something waiting", () => {
    // Presence in the map is the fact, not truthiness. "Turn dream off at the next launch" is a
    // decision a person made, and a fold that read `false` as "nothing here" would hide it.
    const state = play([
      hello("m", [pendingRow("dream.enabled", true), pendingRow("llm.base_url", "http://127.0.0.1:8787")]),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "dream.enabled": false, "llm.base_url": "" },
        pending: { "dream.enabled": false, "llm.base_url": "" },
      }),
    ]);

    expect(state.settings.filter((s) => s.has_pending).map((s) => s.path)).toEqual([
      "dream.enabled",
      "llm.base_url",
    ]);
    expect(state.settings.find((s) => s.path === "dream.enabled")?.pending).toBe(false);
    expect(state.settings.find((s) => s.path === "llm.base_url")?.pending).toBe("");
  });

  it("says a credential is waiting without ever holding the credential", () => {
    const keyRow: SettingDescription = {
      path: "llm.api_key",
      value: "",
      source: "default",
      live: false,
      secret: true,
      has_value: true,
    };
    const state = play([
      hello("m", [keyRow]),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "llm.api_key": "" },
        staged_secrets: ["llm.api_key"],
        pending: { "llm.api_key": "" },
        pending_secrets: ["llm.api_key"],
      }),
    ]);

    const row = state.settings.find((s) => s.path === "llm.api_key");
    expect(row?.has_pending).toBe(true);
    expect(row?.pending).toBe("");
    // A frame that leaked one would still not get it into the state this page renders from.
    const leaked = play([
      hello("m", [keyRow]),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: {},
        pending: { "llm.api_key": "sk-staged" },
        pending_secrets: ["llm.api_key"],
      }),
    ]);
    expect(leaked.settings.find((s) => s.path === "llm.api_key")?.pending).toBe("");
  });

  it("adds a row for a plan this window was never told about", () => {
    // Another window staged it, or this hello predates it. The offer has to name it either way, and
    // the running half stays `undefined` because nothing here ever measured it — the panel prints
    // "not reported" rather than a default it invented.
    const state = play([
      hello(),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "logging.level": "DEBUG" },
        pending: { "logging.level": "DEBUG" },
      }),
    ]);

    const row = state.settings.find((s) => s.path === "logging.level");
    expect(row?.has_pending).toBe(true);
    expect(row?.pending).toBe("DEBUG");
    expect(row?.value).toBeUndefined();
    expect(row?.live).toBe(false);
  });

  it("records the restart the backend announced, and keeps the plan with it", () => {
    const state = play([
      hello("m", [pendingRow("logging.level", "INFO")]),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "logging.level": "DEBUG" },
        pending: { "logging.level": "DEBUG" },
      }),
      ev("settings.restarting", { paths: ["logging.level"] }),
    ]);

    expect(state.settingsRestarting?.paths).toEqual(["logging.level"]);
    // The announcement does not discard the plan: the next launch is what reads it, and the rows keep
    // showing both halves until that launch describes them in its own hello.
    expect(state.settings.find((s) => s.path === "logging.level")?.has_pending).toBe(true);
  });

  it("recognises a relaunch of the same build as a new process", () => {
    // The version check cannot see this one: the shell brings the same build back, so the version
    // string is identical. Without the announcement in between, the approval card and the running
    // tool row of the process that just exited stay on screen and clickable, against a backend that
    // has never heard of those ids.
    const before = play([
      toolHello("0.1.0"),
      ev(
        "tool.started",
        { tool: "playwright_browser_navigate", server: "playwright", effect: "reversible-write", args_summary: "" },
        TURN,
      ),
      ev("approval.requested", {
        approval_id: "ap_restart",
        tool: "playwright_browser_file_upload",
        server: "playwright",
        effect: "reversible-write",
        args_summary: 'paths=["secret.pdf"]',
        reason: "the payload leaves this machine",
        expires_in_s: 20,
      }),
      ev("settings.restarting", { paths: ["logging.level"] }),
    ]);
    expect(before.approvals).toHaveLength(1);
    expect(before.toolCalls).toHaveLength(1);

    const after = reducer(before, { type: "event", event: toolHello("0.1.0"), at: 5_000 });
    expect(after.hello?.backend_version).toBe("0.1.0");
    expect(after.settingsRestarting).toBeNull();
    expect(after.approvals).toEqual([]);
    expect(after.toolCalls).toEqual([]);
  });

  it("leaves the cards alone when a hello arrives with no restart in between", () => {
    // The other half of the same rule: a reconnect to a process that was never restarted is not a
    // new process, and dropping live cards on a network blip would be its own bug.
    const before = play([
      toolHello("0.1.0"),
      ev("approval.requested", {
        approval_id: "ap_keep",
        tool: "playwright_browser_file_upload",
        server: "playwright",
        effect: "reversible-write",
        args_summary: 'paths=["secret.pdf"]',
        reason: "the payload leaves this machine",
        expires_in_s: 20,
      }),
    ]);

    const after = reducer(before, { type: "event", event: toolHello("0.1.0"), at: 5_000 });
    expect(after.approvals).toHaveLength(1);
    expect(after.settingsRestarting).toBeNull();
  });

  function helloFrom(launchId: string): Event {
    return ev("session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: ["chat.stream"],
      model: "m",
      max_context: 100,
      settings: [],
      launch_id: launchId,
    });
  }

  // An answer that stopped without stopping: text on screen, a caret, a composer in Stop mode.
  const midAnswer: Event[] = [
    ev("turn.started", { role: "user", text: "hello" }, TURN),
    ev("status.phase", { phase: "writing", elapsed_s: 0.9 }, TURN),
    ev("token.delta", { text: "Hi th" }, TURN),
  ];

  it("closes the answer a replaced process left mid-sentence", () => {
    // A turn belongs to the process that was running it, and after a relaunch no end frame for it
    // will ever arrive — the new process never heard of that turn id. Neither of the two signals
    // this used to have can see the case: the version is the same build's, and a sidecar that
    // crashed and was brought back never published `settings.restarting`. `launch_id` is drawn once
    // per process, so it measures both.
    const before = play([helloFrom("run-1"), ...midAnswer]);
    expect(before.messages.at(-1)?.streaming).toBe(true);
    expect(before.phase).toBe("writing");

    const after = reducer(before, { type: "event", event: helloFrom("run-2"), at: 5_000 });
    expect(after.phase).toBeNull();
    expect(after.activeTurnId).toBeNull();
    expect(after.messages.at(-1)?.streaming).toBe(false);
    // The text that did arrive stays, unmarked: this says "that stopped", not "that failed", and
    // inventing a failure the backend never reported would be a sentence nobody can back up.
    expect(after.messages.at(-1)?.text).toBe("Hi th");
  });

  it("keeps an answer the same process is still streaming", () => {
    // The other half of the same rule. A reconnect inside one process is followed by the replay of
    // the deltas the drop lost and, in time, by the end frame that closes the answer — so the caret
    // and the Stop button are both still true, and clearing them would cut off a live stream.
    const before = play([helloFrom("run-1"), ...midAnswer]);

    const after = reducer(before, { type: "event", event: helloFrom("run-1"), at: 5_000 });
    expect(after.phase).toBe("writing");
    expect(after.activeTurnId).toBe(TURN);
    expect(after.messages.at(-1)?.streaming).toBe(true);
  });

  it("drops the staged-change notice when the restart it describes has happened", () => {
    // The notice says "staged for the next launch". The hello from a new process *is* that launch: the
    // staged value is now the running one, and the sentence left standing would tell the person their
    // change is still waiting when it has already landed. Same rule as the sibling notices this hello
    // clears — a notice belongs to the change that made it, in the process that made it.
    const staged = play([
      helloFrom("run-1"),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "logging.level": "DEBUG" },
        pending: { "logging.level": "DEBUG" },
      }),
    ]);
    expect(staged.settingsNotice?.staged).toEqual(["logging.level"]);

    const relaunched = reducer(staged, { type: "event", event: helloFrom("run-2"), at: 5_000 });
    expect(relaunched.settingsNotice).toBeNull();
  });

  it("keeps the staged-change notice across a reconnect to the same process", () => {
    // The other half of the rule. A socket that dropped and came back to the same build disproves
    // nothing about the patch, and the change is still waiting for a launch that has not happened.
    const staged = play([
      helloFrom("run-1"),
      ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "logging.level": "DEBUG" },
        pending: { "logging.level": "DEBUG" },
      }),
    ]);
    const reconnected = reducer(staged, { type: "event", event: helloFrom("run-1"), at: 5_000 });
    expect(reconnected.settingsNotice?.staged).toEqual(["logging.level"]);
  });

  it("drops a command fault when the process that refused it is gone", () => {
    // The fault names a refusal the old process made about state as it was then — the same kind of
    // sentence the skills and tool-server notices are, and this hello clears those on a restart. Across
    // a drop to the same process the fault stays (the click still happened, and it is the only answer
    // the person got about a button that did nothing); across a relaunch, the new process never made
    // that refusal, and the banner would be a sentence about a process that is gone.
    const faulted = play([
      helloFrom("run-1"),
      ev("command.failed", { command: "mcp.add", reason: "name was not accepted" }),
    ]);
    expect(faulted.commandFault?.command).toBe("mcp.add");

    const relaunched = reducer(faulted, { type: "event", event: helloFrom("run-2"), at: 5_000 });
    expect(relaunched.commandFault).toBeNull();
  });
});

const MACHINE_VOICE = {
  available: ["voice.tts", "voice.asr", "voice.capture"],
  state: "off" as const,
  devices: ["Microphone (USB 2.0 Camera)", "Microphone (NVIDIA Broadcast)"],
  voices: ["Microsoft Hortense Desktop (fr-FR)", "Microsoft Zira Desktop (en-US)"],
  language: "fr-FR",
  // What this machine's synthesiser reported for its own voices. The picker is built from this
  // and nothing else, so a fixture without it is a fixture for a machine that offers nothing.
  spoken_languages: ["fr", "en"],
  problems: [],
};

function voiceHello(voice: VoiceStatus = MACHINE_VOICE): Event {
  return ev("session.hello", {
    backend_version: "0.1.0",
    protocol: 1,
    capabilities: [],
    model: "m",
    max_context: 100,
    settings: [],
    voice,
  });
}

describe("the microphone", () => {
  it("draws no microphone when the backend has no voice pipeline", () => {
    // `null` and `{ state: "off" }` are different sentences, and the UI has to tell them
    // apart: one forbids a click, the other invites one.
    const state = play([hello()]);
    expect(state.voice).toBeNull();
    const voice = deriveVoice(state);
    expect(voice).toBeNull();
    expect(canListen(voice)).toBe(false);
    expect(isListening(voice)).toBe(false);
  });

  it("refuses the control when the recogniser exists but capture does not", () => {
    // Measured shape: ffmpeg missing or no dshow devices, with a recogniser and a voice
    // still registered. A button here would open nothing.
    const state = play([
      voiceHello({ ...MACHINE_VOICE, available: ["voice.tts", "voice.asr"], devices: [] }),
    ]);
    const voice = deriveVoice(state);
    expect(canListen(voice)).toBe(false);
    expect(canSpeak(voice)).toBe(true);
    expect(voice?.problems).toEqual([]);
  });

  it("keeps the engine that answered attached to what it heard", () => {
    // Two recognisers, two confidence scales: System.Speech reports a lattice score and
    // Whisper reports exp(avg_logprob). A panel that printed "69% confidence" without the
    // engine beside it would be inviting a comparison between numbers that do not measure the
    // same thing, so the engine has to survive from the snapshot to the utterance.
    const state = play([
      voiceHello({ ...MACHINE_VOICE, language: undefined, recognizer: "whisper:base" }),
      ev("voice.transcript", {
        text: "where are the toilets",
        confidence: 0.69,
        language: "en",
        latency_ms: 1790,
        truncated: false,
        engine: "whisper:base",
      }),
    ]);
    const voice = deriveVoice(state);
    expect(voice?.recognizer).toBe("whisper:base");
    expect(voice?.language).toBeUndefined();
    expect(canListen(voice)).toBe(true);
    expect(state.heard?.engine).toBe("whisper:base");
    expect(state.heard?.confidence).toBe(0.69);
  });

  it("folds a live state frame onto the snapshot without losing the device list", () => {
    const state = play([
      voiceHello(),
      ev("voice.state", { state: "idle", device: "Microphone (USB 2.0 Camera)" }),
    ]);
    const voice = deriveVoice(state);

    expect(voice?.state).toBe("idle");
    expect(isListening(voice)).toBe(true);
    expect(voice?.device).toBe("Microphone (USB 2.0 Camera)");
    // The frame never mentioned a language, so the snapshot's stands rather than being
    // cleared by a field that was simply absent.
    expect(voice?.language).toBe("fr-FR");
    expect(voice?.devices).toHaveLength(2);
  });

  it("keeps a failure and its reason instead of falling back to off", () => {
    // Turning an error into "off" would hide the only part the user can act on.
    const state = play([
      voiceHello(),
      ev("voice.state", {
        state: "error",
        detail: "no_device: no capture device named 'Microhone (USB 2.0 Camera)'",
      }),
    ]);
    const voice = deriveVoice(state);

    expect(voice?.state).toBe("error");
    expect(voice?.detail).toContain("Microhone");
    // A capture path that opened and then failed is not "off" — the button has to stay a
    // stop control, or the user cannot close a device the backend still holds.
    expect(isListening(voice)).toBe(true);
  });

  it("keeps a recoverable recogniser failure visible while the mic stays open", () => {
    // The pipeline goes back to idle with the host's code attached; the UI must show the
    // code without implying the microphone died.
    const state = play([
      voiceHello(),
      ev("voice.state", { state: "idle", detail: "host_timeout: the recogniser host exceeded 20 s" }),
    ]);
    const voice = deriveVoice(state);
    expect(voice?.state).toBe("idle");
    expect(voice?.detail).toContain("host_timeout");
  });

  it("sends a different command while the assistant is reading an answer aloud", () => {
    // One control, three meanings, and the middle one is the trap. `voice.stop` takes the capture
    // path down with the sentence, so a person who had heard enough of an answer would have lost
    // the microphone they were about to speak into; while the chip says "speaking" the same click
    // means "that sentence". Every other state keeps the reading it always had.
    const speaking = play([
      voiceHello(),
      ev("voice.state", { state: "speaking", device: "Microphone (USB 2.0 Camera)" }),
    ]);
    expect(voiceToggleCommand(deriveVoice(speaking))).toEqual({ type: "voice.interrupt" });

    const armed = play([voiceHello(), ev("voice.state", { state: "idle" })]);
    expect(voiceToggleCommand(deriveVoice(armed))).toEqual({ type: "voice.stop" });

    // A capture path that opened and then failed is still open as far as the backend is concerned,
    // so it still gets the command that closes it — "speaking" is the only state that does not.
    const broken = play([voiceHello(), ev("voice.state", { state: "error", detail: "capture_ended" })]);
    expect(voiceToggleCommand(deriveVoice(broken))).toEqual({ type: "voice.stop" });

    const off = play([voiceHello()]);
    expect(voiceToggleCommand(deriveVoice(off))).toEqual({ type: "voice.start" });

    // A build with no voice pipeline draws no chip at all; the helper still answers rather than
    // throwing at the null, because the click handler does not branch on it.
    expect(voiceToggleCommand(null)).toEqual({ type: "voice.start" });
  });

  it("reads the default microphone from the field the backend actually sends", () => {
    // The wire spells it `default_device`; the view model renames it to camelCase. The rename
    // used to be applied to a field that never existed on the wire, which left the status bar's
    // "will use the Windows default" line unreachable with nothing anywhere failing — an
    // undefined read from a misspelled key is not a type error when the key is optional.
    const state = play([
      voiceHello({ ...MACHINE_VOICE, default_device: "Microphone (USB 2.0 Camera)" }),
    ]);
    expect(deriveVoice(state)?.defaultDevice).toBe("Microphone (USB 2.0 Camera)");
  });

  it("adopts the language from a voice.status frame, which is what a live pick sends back", () => {
    const state = play([
      voiceHello(),
      ev("voice.status", {
        ...MACHINE_VOICE,
        speech_language: "en",
        speech_voice: "Microsoft Zira Desktop",
      }),
    ]);
    const voice = deriveVoice(state);
    expect(voice?.speechLanguage).toBe("en");
    expect(voice?.speechVoice).toBe("Microsoft Zira Desktop");
    expect(voice?.spokenLanguages).toEqual(["fr", "en"]);
    // The engine's own language is a different fact and is not overwritten by the pick.
    expect(voice?.language).toBe("fr-FR");
  });

  it("keeps the microphone's live state through a surface frame", () => {
    // `voice.status` says nothing about whether a device is open. A chip that fell back to
    // "mic off" every time a setting landed would be lying about a running capture device.
    const state = play([
      voiceHello(),
      ev("voice.state", { state: "listening", device: "Microphone (USB 2.0 Camera)" }),
      ev("voice.status", { ...MACHINE_VOICE, speech_language: "fr" }),
    ]);
    const voice = deriveVoice(state);
    expect(voice?.state).toBe("listening");
    expect(voice?.speechLanguage).toBe("fr");
  });

  it("still reports a pinned language that no installed voice speaks", () => {
    // A config file can pin a language this machine cannot pronounce. The picker has to show
    // the value in force rather than the nearest one it likes, and the missing voice is said
    // in the log and the tooltip rather than hidden by a control that quietly disagrees.
    const state = play([
      voiceHello({ ...MACHINE_VOICE, speech_language: "de", speech_voice: undefined }),
    ]);
    const voice = deriveVoice(state);
    expect(voice?.speechLanguage).toBe("de");
    expect(voice?.speechVoice).toBeUndefined();
    expect(voice?.spokenLanguages).toEqual(["fr", "en"]);
  });

  it("drops the previous process's voice state when a new hello arrives", () => {
    // State frames are never replayed, so after a reconnect the snapshot is the freshest
    // truth. Holding "speaking" from a process that has exited leaves a chip pulsing forever.
    const speaking = play([
      voiceHello(),
      ev("voice.state", { state: "speaking", device: "Microphone (USB 2.0 Camera)" }),
    ]);
    expect(deriveVoice(speaking)?.state).toBe("speaking");

    const reconnected = reducer(speaking, { type: "event", event: voiceHello(), at: 2_000 });
    expect(reconnected.voiceState).toBeNull();
    expect(deriveVoice(reconnected)?.state).toBe("off");
    expect(deriveVoice(reconnected)?.device).toBeUndefined();
  });

  it("keeps the recogniser's confidence with what it heard", () => {
    const state = play([
      voiceHello(),
      ev("voice.transcript", { text: "où sont les toilettes", confidence: 0.61, truncated: false }),
    ]);

    expect(state.heard?.text).toBe("où sont les toilettes");
    expect(state.heard?.confidence).toBe(0.61);
    expect(state.heard?.truncated).toBe(false);
  });

  it("distinguishes a missing score from a score of zero", () => {
    const noScore = play([voiceHello(), ev("voice.transcript", { text: "bonjour", truncated: false })]);
    expect(noScore.heard?.confidence).toBeUndefined();

    const zero = play([
      voiceHello(),
      ev("voice.transcript", { text: "bonjour", confidence: 0, truncated: true }),
    ]);
    expect(zero.heard?.confidence).toBe(0);
    expect(zero.heard?.truncated).toBe(true);
  });

  it("leaves a spoken turn to the conversation, not to the voice note", () => {
    // The recogniser's text becomes a turn on the backend, so the transcript frame and the
    // turn.started frame are two views of one utterance. Neither may double it up.
    const state = play([
      voiceHello(),
      ev("voice.transcript", { text: "allume la lumière", confidence: 0.69, truncated: false }),
      ev("turn.started", { role: "user", text: "allume la lumière" }, TURN),
    ]);

    expect(state.messages).toHaveLength(1);
    expect(state.messages[0].text).toBe("allume la lumière");
    expect(state.heard?.text).toBe("allume la lumière");
  });
});

describe("the wake word", () => {
  /** The same machine with ADR-048 configured, as a `voice.status` snapshot would report it. */
  const WAKED: VoiceStatus = {
    ...MACHINE_VOICE,
    wake_enabled: true,
    wake_words: ["maximus"],
    sleep_words: ["merci maximus", "thank you maximus"],
    armed: false,
    wake_timeout_s: 12,
  };

  it("says there is no wake word when the snapshot does not mention one", () => {
    // A backend older than the field sends a snapshot with none of it. `undefined` has to become
    // "not configured" rather than a view whose `wakeEnabled` is undefined and whose chip then
    // renders `undefined ? … : …` on a value nothing decided.
    const voice = deriveVoice(play([voiceHello()]));
    expect(voice?.wakeEnabled).toBe(false);
    expect(voice?.wakeWords).toEqual([]);
    expect(voice?.sleepWords).toEqual([]);
    expect(voice?.armed).toBe(false);
    expect(voice?.wakeTimeoutS).toBeUndefined();
  });

  it("carries the phrases and the window through to the view model", () => {
    // The chip prints the phrases, so they have to survive the fold. A view that kept only the
    // boolean would draw "wake word on" and leave the person guessing at the word — which is the
    // failure this feature will actually get blamed for.
    const voice = deriveVoice(play([voiceHello(WAKED)]));
    expect(voice?.wakeEnabled).toBe(true);
    expect(voice?.wakeWords).toEqual(["maximus"]);
    expect(voice?.sleepWords).toEqual(["merci maximus", "thank you maximus"]);
    expect(voice?.armed).toBe(false);
    expect(voice?.wakeTimeoutS).toBe(12);
  });

  it("flips armed on a wake frame, which is the only frame that ever says so", () => {
    // Arming publishes `voice.wake` and nothing else: no state frame (the device was already
    // open), no status frame (no setting moved). A fold that ignored the frame would leave the
    // chip on "standby" for the whole exchange.
    const state = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle", device: "Microphone (USB 2.0 Camera)" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus", heard: "Maximus" }),
    ]);
    expect(deriveVoice(state)?.armed).toBe(true);
    // The moment is kept whole rather than collapsed to the boolean: the reason is what tells the
    // person whether to say the phrase again or wait for the window.
    expect(state.voiceWake?.phrase).toBe("maximus");
    expect(state.voiceWake?.heard).toBe("Maximus");
  });

  it("carries the armed moment across a surface frame that says nothing about it", () => {
    // `voice.state` and `voice.status` never mention the wake state, so a fold that rebuilt the
    // view from the newest frame alone would drop "armed" the instant the assistant started
    // speaking — the middle of the one exchange where it matters.
    const state = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle", device: "Microphone (USB 2.0 Camera)" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
      ev("voice.state", { state: "speaking", device: "Microphone (USB 2.0 Camera)" }),
    ]);
    expect(deriveVoice(state)?.state).toBe("speaking");
    expect(deriveVoice(state)?.armed).toBe(true);
  });

  it("closes the exchange on the stop phrase and keeps which phrase closed it", () => {
    const state = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
      ev("voice.wake", {
        armed: false,
        reason: "heard 'merci maximus'",
        phrase: "merci maximus",
        heard: "Merci Maximus.",
        command: "allume la lumière",
      }),
    ]);
    const voice = deriveVoice(state);
    expect(voice?.armed).toBe(false);
    // The command rides on the same frame because the thanks also carried a request. Dropping it
    // here would lose the one place the UI could show that the stop phrase was not only a stop.
    expect(state.voiceWake?.command).toBe("allume la lumière");
  });

  it("tells a timeout from a phrase, because they are different things to fix", () => {
    // A person who just watched the window close on their own silence needs "nothing was said",
    // not a phrase they did not say. The backend sends the sentence rather than a code, and the
    // fold keeps it verbatim instead of guessing.
    const state = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
      ev("voice.wake", { armed: false, reason: "nothing was said for 12 s" }),
    ]);
    expect(deriveVoice(state)?.armed).toBe(false);
    expect(state.voiceWake?.reason).toBe("nothing was said for 12 s");
    // A timeout names no phrase, and the wire omits the field entirely rather than sending null.
    expect(state.voiceWake?.phrase).toBeUndefined();
  });

  it("never reports armed over a microphone that is closed", () => {
    // The backend resets the exchange when the device closes and publishes a frame saying so, so
    // the two agree on the wire. This is the belt: a window that missed that frame — connected
    // mid-exchange, or reconnecting to a process that has since closed the device — must still not
    // draw "armed" over `state: "off"`.
    const state = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
      ev("voice.state", { state: "off" }),
    ]);
    expect(state.voiceWake?.armed).toBe(true);
    expect(deriveVoice(state)?.armed).toBe(false);
  });

  it("drops the previous process's wake moment when a new hello arrives", () => {
    // Same rule as `voiceState`: a wake frame is never replayed, so a moment from a process that
    // has exited describes a microphone this one is not running. The standing answer comes from
    // the snapshot's `armed` instead, which is what lets a window opened mid-exchange draw the
    // chip correctly.
    const armed = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
    ]);
    expect(deriveVoice(armed)?.armed).toBe(true);

    const reconnected = reducer(armed, {
      type: "event",
      event: voiceHello({ ...WAKED, state: "idle", armed: true }),
      at: 2_000,
    });
    expect(reconnected.voiceWake).toBeNull();
    expect(deriveVoice(reconnected)?.armed).toBe(true);

    const idleAgain = reducer(armed, {
      type: "event",
      event: voiceHello({ ...WAKED, state: "idle", armed: false }),
      at: 2_000,
    });
    expect(idleAgain.voiceWake).toBeNull();
    expect(deriveVoice(idleAgain)?.armed).toBe(false);
  });

  it("keeps the wake settings out of the fold when there is no pipeline at all", () => {
    // A backend with no voice host sends `voice: null`. The view is null, so there is nothing for
    // a wake frame to attach to — and a fold that invented a view would draw a microphone chip
    // for a machine that has no microphone.
    const state = play([
      hello(),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
    ]);
    expect(state.voiceWake).not.toBeNull();
    expect(deriveVoice(state)).toBeNull();
  });
});

/* ------------------------------------------------------------------ tools and approvals */

/**
 * The surface this machine actually reported on 2026-10-14: one Playwright server, 25 tools
 * advertised, 23 offered, two refused. Trimmed to the shapes the reducer reads — the counts
 * and the refusals are what the settings panel draws.
 */
const toolSurface: ToolSurface = {
  servers: [
    {
      name: "playwright",
      connected: true,
      version: "1.64.0-alpha-1790635538000",
      protocol: "2025-11-25",
      tools: 25,
    },
  ],
  tools: [
    { name: "playwright_browser_navigate", effect: "reversible-write", confirm_first: false },
    { name: "playwright_browser_snapshot", effect: "read-only", confirm_first: false },
    { name: "playwright_browser_drop", effect: "reversible-write", confirm_first: true },
  ],
  problems: [
    "playwright_browser_evaluate: code-execution, not offered",
    "playwright_browser_run_code_unsafe: code-execution, not offered",
  ],
};

/**
 * `null` means the `tools` field is absent from the frame, which is what a backend older
 * than this field sends. It cannot be `undefined`: a default parameter treats an explicit
 * `undefined` as "use the default", so the absent-field case would silently become the
 * full-surface case — the exact confusion this helper exists to test.
 */
function toolHello(version = "0.1.0", tools: ToolSurface | null = toolSurface): Event {
  return ev("session.hello", {
    backend_version: version,
    protocol: 1,
    capabilities: [],
    model: "qwen3.8-flash-next-iq3_s",
    max_context: 262144,
    settings: [],
    ...(tools === null ? {} : { tools }),
  });
}

describe("the tool surface", () => {
  it("seeds the surface from hello, and reads the connected servers off it", () => {
    const state = play([toolHello()]);
    const tools = deriveTools(state);

    expect(tools?.connected).toEqual(["playwright"]);
    expect(tools?.servers[0].tools).toBe(25);
    expect(tools?.problems).toHaveLength(2);
  });

  it("says there is no tool stack when hello carried none, which is not the same as an empty one", () => {
    // A backend older than this field, or one with no `[mcp]` section at all. Drawing this
    // as "0 tools offered" would imply a stack that refused everything.
    const state = play([toolHello("0.1.0", null)]);
    expect(state.tools).toBeNull();
    expect(deriveTools(state)).toBeNull();
  });

  it("keeps a stack that connected to nothing, with its reasons", () => {
    const state = play([
      toolHello("0.1.0", {
        servers: [
          { name: "playwright", connected: false, tools: 0, problem: "npx: program not found" },
        ],
        tools: [],
        problems: ["playwright: npx: program not found"],
      }),
    ]);
    const tools = deriveTools(state);

    expect(tools).not.toBeNull();
    expect(tools?.connected).toEqual([]);
    expect(tools?.servers[0].problem).toContain("program not found");
  });

  it("re-seeds the surface on reconnect, because the process on the other end may differ", () => {
    const first = play([toolHello("0.1.0", { servers: [], tools: [], problems: [] })]);
    expect(deriveTools(first)?.connected).toEqual([]);

    const second = reducer(first, { type: "event", event: toolHello("0.1.0"), at: 2_000 });
    expect(deriveTools(second)?.connected).toEqual(["playwright"]);
  });
});

describe("tool activity", () => {
  it("opens a row when a call is announced and closes it when the outcome arrives", () => {
    const state = play([
      toolHello(),
      ev(
        "tool.started",
        {
          tool: "playwright_browser_navigate",
          server: "playwright",
          effect: "reversible-write",
          args_summary: 'url="https://example.com"',
        },
        TURN,
      ),
    ]);

    expect(state.toolCalls).toHaveLength(1);
    expect(state.toolCalls[0].finishedAt).toBeUndefined();
    expect(state.toolCalls[0].argsSummary).toContain("example.com");

    const done = reducer(state, {
      type: "event",
      event: ev(
        "tool.finished",
        { tool: "playwright_browser_navigate", ok: true, duration_ms: 543, effect: "reversible-write" },
        TURN,
      ),
      at: 1_543,
    });

    expect(done.toolCalls).toHaveLength(1);
    expect(done.toolCalls[0].ok).toBe(true);
    expect(done.toolCalls[0].durationMs).toBe(543);
    expect(done.toolCalls[0].finishedAt).toBe(1_543);
  });

  it("keeps a refused call as a row, carrying the reason it never ran", () => {
    // The whole point of the list: a permission system that shows only what it allowed is
    // indistinguishable from one that allowed everything.
    const state = play([
      toolHello(),
      ev(
        "tool.started",
        {
          tool: "playwright_browser_run_code_unsafe",
          server: "playwright",
          effect: "code-execution",
          args_summary: "code=…",
        },
        TURN,
      ),
      ev(
        "tool.finished",
        {
          tool: "playwright_browser_run_code_unsafe",
          ok: false,
          duration_ms: 0,
          effect: "code-execution",
          error: "unknown_tool",
        },
        TURN,
      ),
    ]);

    expect(state.toolCalls).toHaveLength(1);
    expect(state.toolCalls[0].ok).toBe(false);
    expect(state.toolCalls[0].error).toBe("unknown_tool");
  });

  it("shows a call that finished without this page ever seeing it start", () => {
    // A page that opened mid-call knows the call ended and does not know it began. Hiding
    // that row would hide the outcome, which is the half the user cares about.
    const state = play([
      toolHello(),
      ev(
        "tool.finished",
        { tool: "web_search_browser_snapshot", ok: true, duration_ms: 106, effect: "read-only" },
        TURN,
      ),
    ]);

    expect(state.toolCalls).toHaveLength(1);
    expect(state.toolCalls[0].ok).toBe(true);
    expect(state.toolCalls[0].startedAt).toBe(state.toolCalls[0].finishedAt);
    // …and the row says which half it does not know. `tool.finished` carries no server, and the
    // leading segment of a tool name is the server's name only while that name holds no underscore:
    // a definition called `web_search` would make the guess read `web`. Nothing draws this field, so
    // an invented one would sit in state until the day something does.
    expect(state.toolCalls[0].server).toBe("");
  });

  it("keeps the pictures a call returned on the row for that call", () => {
    // ADR-070. A screenshot belongs to the call that took it, and this is the only place a window
    // can get the bytes: the model was handed a sentence about the picture, never the picture.
    const state = play([
      toolHello(),
      ev(
        "tool.started",
        { tool: "windows-mcp_Screenshot", server: "windows-mcp", effect: "read-only", args_summary: "" },
        TURN,
      ),
      ev(
        "tool.finished",
        {
          tool: "windows-mcp_Screenshot",
          ok: true,
          duration_ms: 88,
          effect: "read-only",
          images: [{ mime: "image/png", data: "aGVsbG8=", size_bytes: 6 }],
        },
        TURN,
      ),
    ]);

    expect(state.toolCalls[0].images).toEqual([
      { mime: "image/png", data: "aGVsbG8=", size_bytes: 6 },
    ]);
  });

  it("leaves no picture on a row whose call returned none, empty array included", () => {
    // The backend always sends `images`. Storing `[]` would make every renderer ask the question
    // twice — once for an absent field and once for an empty one — for no extra information.
    const withEmpty = play([
      toolHello(),
      ev(
        "tool.finished",
        {
          tool: "playwright_browser_snapshot",
          ok: true,
          duration_ms: 106,
          effect: "read-only",
          images: [],
        },
        TURN,
      ),
    ]);
    const withoutField = play([
      toolHello(),
      ev(
        "tool.finished",
        { tool: "playwright_browser_snapshot", ok: true, duration_ms: 106, effect: "read-only" },
        TURN,
      ),
    ]);

    expect(withEmpty.toolCalls[0].images).toBeUndefined();
    expect(withoutField.toolCalls[0].images).toBeUndefined();
  });

  it("keeps the pictures of a call this page never saw begin", () => {
    // The late-row path. Everything else about a call the window missed can be inferred from the
    // outcome frame; the picture cannot be reconstructed from anything else.
    const state = play([
      toolHello(),
      ev(
        "tool.finished",
        {
          tool: "windows-mcp_Screenshot",
          ok: true,
          duration_ms: 88,
          effect: "read-only",
          images: [{ mime: "image/jpeg", data: "aGk=", size_bytes: 2 }],
        },
        TURN,
      ),
    ]);

    expect(state.toolCalls).toHaveLength(1);
    expect(state.toolCalls[0].images).toEqual([{ mime: "image/jpeg", data: "aGk=", size_bytes: 2 }]);
  });

  it("counts the calls that scrolled off its own list, so the hidden line can name the real total", () => {
    // The list is bounded at MAX_ACTIVITY, but the conversation is not. A turn that made more calls than
    // the window draws used to report the bound as the total, and a refusal that scrolled away went
    // uncounted — the same quiet-loss defect `droppedMessages` was written for, one row type over.
    const many = Array.from({ length: MAX_ACTIVITY + 1 }, (_unused, index) =>
      ev(
        "tool.started",
        {
          tool: `playwright_browser_call_${index}`,
          server: "playwright",
          effect: "read-only",
          args_summary: "",
        },
        TURN,
      ),
    );
    const state = play([toolHello(), ...many]);

    expect(state.toolCalls).toHaveLength(MAX_ACTIVITY);
    expect(state.droppedToolCalls).toBe(1);
    // The newest survive on the list; the count is what remembers the one that did not.
    expect(state.toolCalls.at(-1)?.tool).toBe(`playwright_browser_call_${MAX_ACTIVITY}`);
  });

  it("adds the activity drops up, and starts them over on a new conversation", () => {
    // Cumulative for the conversation on screen, like the message count: "one row went" would be a false
    // number after the tenth drop. A boundary empties the list, and an empty list has dropped nothing.
    const batch = (from: number) =>
      Array.from({ length: MAX_ACTIVITY + 1 }, (_unused, index) =>
        ev(
          "tool.started",
          {
            tool: `playwright_browser_call_${from + index}`,
            server: "playwright",
            effect: "read-only",
            args_summary: "",
          },
          TURN,
        ),
      );
    const twice = play([toolHello(), ...batch(0), ...batch(MAX_ACTIVITY + 1)]);
    expect(twice.toolCalls).toHaveLength(MAX_ACTIVITY);
    // The first batch of MAX+1 pushed one row off; every call in the second batch pushes one more, so
    // the count keeps adding (1 + 13) rather than resetting to the latest batch's overflow.
    expect(twice.droppedToolCalls).toBe(MAX_ACTIVITY + 2);

    const bounded = reducer(twice, {
      type: "event",
      event: ev("conversation.started", {
        conversation_id: "c_second",
        at: "2026-10-14T08:12:00.000Z",
        closed_conversation_id: "c_first",
        closed_messages: 12,
        cancelled_turn: false,
      }),
      at: 5_000,
    });
    expect(bounded.toolCalls).toEqual([]);
    expect(bounded.droppedToolCalls).toBe(0);
  });

  describe("a picture opens the answer it belongs to (ADR-074)", () => {
    const png = { mime: "image/png" as const, data: "aGVsbG8=", size_bytes: 6 };
    const shot = (turnId?: string): Event =>
      ev(
        "tool.finished",
        {
          tool: "windows-mcp_Screenshot",
          ok: true,
          duration_ms: 88,
          effect: "read-only",
          images: [png],
        },
        turnId,
      );

    it("opens the assistant's box when the first picture of a turn arrives", () => {
      // The ask: "they're displayed in the log panel under the conversation, i want them displayed
      // inside the conversation itself, inside the model current response box". A box has to exist for
      // that to be possible, and a turn that reaches for the screen before it says anything has none —
      // `token.delta` is what normally opens one.
      const state = play([
        toolHello(),
        ev("turn.started", { role: "user", text: "screenshot the page" }, TURN),
        ev(
          "tool.started",
          { tool: "windows-mcp_Screenshot", server: "windows-mcp", effect: "read-only", args_summary: "" },
          TURN,
        ),
        shot(TURN),
      ]);

      const answers = state.messages.filter((m) => m.role === "assistant");
      expect(answers).toHaveLength(1);
      expect(answers[0].turnId).toBe(TURN);
      expect(answers[0].text).toBe("");
      // Still streaming: the turn is mid-flight, and the box is showing the picture the assistant took
      // on the way to an answer rather than the answer itself.
      expect(answers[0].streaming).toBe(true);
      // The bytes stay on the row. The box is where a picture is painted, not where it lives — a
      // replay rebuilds rows, and this is the only place the call that produced them is named.
      expect(state.toolCalls[0].images).toEqual([png]);
    });

    it("puts the tokens that follow in that same box, rather than opening a second one", () => {
      const state = play([
        toolHello(),
        ev("turn.started", { role: "user", text: "screenshot the page" }, TURN),
        shot(TURN),
        ev("token.delta", { text: "here is the page" }, TURN),
      ]);

      const answers = state.messages.filter((m) => m.role === "assistant");
      expect(answers).toHaveLength(1);
      expect(answers[0].text).toBe("here is the page");
    });

    it("opens nothing for a turn that is already answering", () => {
      // The ordinary order: a model that talks first and takes the screenshot second has had a box
      // since the first token. A second one would read as the assistant changing its mind mid-reply.
      const state = play([
        toolHello(),
        ev("turn.started", { role: "user", text: "screenshot the page" }, TURN),
        ev("token.delta", { text: "looking now" }, TURN),
        shot(TURN),
      ]);

      const answers = state.messages.filter((m) => m.role === "assistant");
      expect(answers).toHaveLength(1);
      expect(answers[0].text).toBe("looking now");
    });

    it("closes the box a picture opened when the turn completes", () => {
      const state = play([
        toolHello(),
        ev("turn.started", { role: "user", text: "screenshot the page" }, TURN),
        shot(TURN),
        ev("turn.completed", { finish_reason: "stop", completion_tokens: 3, duration_s: 1.2 }, TURN),
      ]);

      const answer = state.messages.find((m) => m.role === "assistant");
      expect(answer?.streaming).toBe(false);
      expect(answer?.outcome).toBe("ok");
    });

    it("keeps a background job's picture out of the conversation", () => {
      // A run the clock started has no answer box in this transcript — its prompt and its answer belong
      // to the run row in the Jobs panel. Its screenshot belongs there too, and `ToolActivity` keeps it
      // on the row for exactly that reason; opening a box here would put a schedule in the middle of
      // what a person was saying.
      const state = play([
        toolHello(),
        ev("turn.started", { role: "user", text: "check the page", job_id: "job_1" }, "t_job"),
        shot("t_job"),
      ]);

      expect(state.messages.some((m) => m.role === "assistant")).toBe(false);
      expect(state.toolCalls[0].images).toEqual([png]);
    });

    it("leaves a picture with no turn to belong to on its row", () => {
      // A window that joined mid-turn, or a frame whose turn id this page never saw: there is no box to
      // open and no answer to attach it to, so the row keeps it rather than the window losing it.
      const state = play([toolHello(), shot(undefined)]);

      expect(state.messages.some((m) => m.role === "assistant")).toBe(false);
      expect(state.toolCalls[0].images).toEqual([png]);
    });

    it("does not open a box for a call that returned no picture", () => {
      const state = play([
        toolHello(),
        ev("turn.started", { role: "user", text: "read the page" }, TURN),
        ev(
          "tool.finished",
          { tool: "playwright_browser_snapshot", ok: true, duration_ms: 106, effect: "read-only", images: [] },
          TURN,
        ),
      ]);

      expect(state.messages.some((m) => m.role === "assistant")).toBe(false);
    });
  });

  it("closes the running call of the same name, not the older finished one", () => {
    const state = play([
      toolHello(),
      ev(
        "tool.started",
        { tool: "playwright_browser_snapshot", server: "playwright", effect: "read-only", args_summary: "" },
        TURN,
      ),
      ev(
        "tool.finished",
        { tool: "playwright_browser_snapshot", ok: true, duration_ms: 106, effect: "read-only" },
        TURN,
      ),
      ev(
        "tool.started",
        { tool: "playwright_browser_snapshot", server: "playwright", effect: "read-only", args_summary: "" },
        TURN,
      ),
      ev(
        "tool.finished",
        {
          tool: "playwright_browser_snapshot",
          ok: false,
          duration_ms: 12,
          effect: "read-only",
          error: "tool_error",
        },
        TURN,
      ),
    ]);

    expect(state.toolCalls).toHaveLength(2);
    expect(state.toolCalls[0].ok).toBe(true);
    expect(state.toolCalls[1].ok).toBe(false);
    expect(state.toolCalls[1].error).toBe("tool_error");
  });

  it("remembers only the most recent calls, and keeps the newest ones", () => {
    const events: Event[] = [toolHello()];
    for (let i = 0; i < 15; i += 1) {
      events.push(
        ev(
          "tool.started",
          {
            tool: `playwright_tool_${i}`,
            server: "playwright",
            effect: "read-only",
            args_summary: "",
          },
          TURN,
        ),
      );
    }

    const state = play(events);
    expect(state.toolCalls).toHaveLength(12);
    expect(state.toolCalls[11].tool).toBe("playwright_tool_14");
    expect(state.toolCalls[0].tool).toBe("playwright_tool_3");
  });

  it("drops the calls of a process that is gone when a new one introduces itself", () => {
    // A restart ends the turns those calls belonged to. Keeping the rows would leave a
    // "running…" row for a call whose process no longer exists.
    const before = play([
      toolHello("0.1.0"),
      ev(
        "tool.started",
        { tool: "playwright_browser_navigate", server: "playwright", effect: "reversible-write", args_summary: "" },
        TURN,
      ),
    ]);
    expect(before.toolCalls).toHaveLength(1);

    const after = reducer(before, { type: "event", event: toolHello("0.2.0"), at: 5_000 });
    expect(after.toolCalls).toEqual([]);
  });

  // ADR-067. The card already told this person that allowing a desktop call means waiting for
  // their own hand to leave the mouse; these frames are the part where that wait is visible.
  const parkedRow = {
    tool: "windows-mcp_Click",
    server: "windows-mcp",
    effect: "reversible-write" as const,
    args_summary: "x=10 y=20",
  };
  const parked = {
    tool: "windows-mcp_Click",
    server: "windows-mcp",
    effect: "reversible-write" as const,
    reason: "user",
    wait_seconds: 9.4,
    waited_s: 0.0,
    budget_s: 30,
  };

  it("marks the allowed call as waiting for the machine to go quiet", () => {
    const state = play([
      toolHello(),
      ev("tool.started", parkedRow, TURN),
      ev("tool.parked", parked, TURN),
    ]);

    expect(state.toolCalls).toHaveLength(1);
    expect(state.toolCalls[0].finishedAt).toBeUndefined();
    expect(state.toolCalls[0].parkReason).toBe("user");
    // The lockout and the ceiling are the desktop server's numbers and the settings number,
    // not a timer this page started — which is why they arrive on the frame.
    expect(state.toolCalls[0].parkWaitS).toBe(9.4);
    expect(state.toolCalls[0].parkBudgetS).toBe(30);
    expect(state.toolCalls[0].parkReset).toBe(false);
  });

  it("says the lockout started again when the server reports a longer wait", () => {
    // The second frame exists for this case alone. A wait that silently restarts because a hand
    // moved reads exactly like a hang, and the person has no way to know what to stop doing.
    const state = play([
      toolHello(),
      ev("tool.started", parkedRow, TURN),
      ev("tool.parked", parked, TURN),
      ev("tool.parked", { ...parked, wait_seconds: 9.9, waited_s: 0.5 }, TURN),
    ]);

    expect(state.toolCalls).toHaveLength(1);
    expect(state.toolCalls[0].parkWaitS).toBe(9.9);
    expect(state.toolCalls[0].parkReset).toBe(true);
  });

  it("does not call a wait that is counting down a restart", () => {
    const state = play([
      toolHello(),
      ev("tool.started", parkedRow, TURN),
      ev("tool.parked", { ...parked, wait_seconds: 9.9 }, TURN),
      ev("tool.parked", { ...parked, wait_seconds: 9.4, waited_s: 0.5 }, TURN),
    ]);

    expect(state.toolCalls[0].parkWaitS).toBe(9.4);
    expect(state.toolCalls[0].parkReset).toBe(false);
  });

  it("does not re-open a call this page has already seen end", () => {
    const state = play([
      toolHello(),
      ev("tool.started", parkedRow, TURN),
      ev("tool.parked", parked, TURN),
      ev(
        "tool.finished",
        { tool: "windows-mcp_Click", ok: false, duration_ms: 30_120, effect: "reversible-write", error: "desktop_held" },
        TURN,
      ),
      ev("tool.parked", { ...parked, wait_seconds: 8.0 }, TURN),
    ]);

    expect(state.toolCalls).toHaveLength(1);
    expect(state.toolCalls[0].finishedAt).toBe(1_000);
    expect(state.toolCalls[0].error).toBe("desktop_held");
    expect(state.toolCalls[0].parkWaitS).toBe(9.4);
  });

  it("draws no row for a wait whose call this page never saw start", () => {
    // Not a state frame. A window that connects mid-wait has missed the wait, and a row with no
    // arguments and no way to close is worse than the outcome row that arrives after it.
    const state = play([toolHello(), ev("tool.parked", parked, TURN)]);
    expect(state.toolCalls).toEqual([]);
  });
});

describe("approval cards", () => {
  const requested = {
    approval_id: "ap_1",
    tool: "playwright_browser_file_upload",
    server: "playwright",
    effect: "reversible-write" as const,
    args_summary: 'paths=["secret.pdf"]',
    reason: "the payload leaves this machine",
    expires_in_s: 20,
  };

  it("carries the deadline the backend gave it, measured from when this page saw the frame", () => {
    const state = reducer(online, {
      type: "event",
      event: ev("approval.requested", requested),
      at: 1_000,
    });
    const card = state.approvals[0];

    expect(card.approvalId).toBe("ap_1");
    expect(card.expiresInS).toBe(20);
    expect(card.deadlineAt).toBe(21_000);
    expect(pendingApprovals(state, 2_000)).toHaveLength(1);
  });

  it("keeps the waiting a replayed request already did, instead of restarting it", () => {
    // The socket dropped for six seconds in the middle of a twenty-second question, and the replay
    // hands this page the frame it never got. The backend started its clock when it asked, so a
    // countdown measured from the reconnect would offer twenty seconds on a card that has fourteen
    // left — and the person would click a button the backend has already stopped waiting for.
    const askedAt = Date.parse("2026-10-12T00:00:06.000Z");
    const state = reducer(online, {
      type: "event",
      event: {
        v: 1,
        seq: 1,
        ts: "2026-10-12T00:00:06.000Z",
        type: "approval.requested",
        payload: requested,
      },
      at: askedAt + 6_000,
    });
    const card = state.approvals[0];

    expect(card.requestedAt).toBe(askedAt);
    expect(card.deadlineAt).toBe(askedAt + 20_000);
    expect(pendingApprovals(state, askedAt + 19_999)).toHaveLength(1);
    expect(pendingApprovals(state, askedAt + 20_000)).toHaveLength(0);
  });

  it("counts from this page's clock when the stamp is not this machine's clock", () => {
    // A stamp hours away from the instant the frame arrived is not a replay — it is a clock that
    // disagrees with this one, and a card built from it would open already expired. The receipt
    // time is the only clock left, and it is the one the countdown is drawn against anyway.
    const state = reducer(online, {
      type: "event",
      event: {
        v: 1,
        seq: 1,
        ts: "2026-10-12T00:00:00.000Z",
        type: "approval.requested",
        payload: requested,
      },
      at: Date.parse("2026-10-12T04:00:00.000Z"),
    });

    expect(state.approvals[0].deadlineAt).toBe(Date.parse("2026-10-12T04:00:20.000Z"));
  });

  it("stops offering a card once its deadline has passed, without a decided frame", () => {
    // The socket may drop before `approval.decided` arrives. A button that looks live on a
    // card the backend stopped waiting for is the one thing this UI must not show.
    const state = reducer(online, {
      type: "event",
      event: ev("approval.requested", requested),
      at: 1_000,
    });

    expect(pendingApprovals(state, 20_999)).toHaveLength(1);
    expect(pendingApprovals(state, 21_000)).toHaveLength(0);
    // The card itself is still there: what happened to it stays readable.
    expect(state.approvals[0].decision).toBeUndefined();
  });

  it("closes a card when the decision comes back, whoever made it", () => {
    const asked = reducer(online, {
      type: "event",
      event: ev("approval.requested", requested),
      at: 1_000,
    });
    const answered = reducer(asked, {
      type: "event",
      event: ev("approval.decided", { approval_id: "ap_1", decision: "allow", resolved: true }),
      at: 3_000,
    });

    expect(answered.approvals[0].decision).toBe("allow");
    expect(answered.approvals[0].resolved).toBe(true);
    expect(pendingApprovals(answered, 3_500)).toHaveLength(0);
  });

  it("marks a late answer as unresolved rather than dropping the card", () => {
    // `resolved: false` is the backend saying "nobody was waiting any more". That belongs on
    // the card; a card that vanished would read as a click that did nothing.
    const asked = reducer(online, {
      type: "event",
      event: ev("approval.requested", requested),
      at: 1_000,
    });
    const late = reducer(asked, {
      type: "event",
      event: ev("approval.decided", { approval_id: "ap_1", decision: "allow", resolved: false }),
      at: 30_000,
    });

    expect(late.approvals[0].decision).toBe("allow");
    expect(late.approvals[0].resolved).toBe(false);
  });

  it("ignores a decision for a card this page never saw", () => {
    // Another window's card, or one already pruned. Inventing a row for it would draw a
    // prompt this user was never asked.
    const state = reducer(online, {
      type: "event",
      event: ev("approval.decided", { approval_id: "ap_other", decision: "deny", resolved: true }),
      at: 1_000,
    });

    expect(state.approvals).toEqual([]);
  });

  it("records an expiry as an ending, not as a disappearance", () => {
    const asked = reducer(online, {
      type: "event",
      event: ev("approval.requested", requested),
      at: 1_000,
    });
    const expired = reducer(asked, {
      type: "event",
      event: ev("approval.decided", { approval_id: "ap_1", decision: "expired", resolved: false }),
      at: 21_000,
    });

    expect(expired.approvals[0].decision).toBe("expired");
    expect(pendingApprovals(expired, 21_500)).toHaveLength(0);
  });

  it("drops the open cards of a process that restarted under this page", () => {
    const asked = play([toolHello("0.1.0"), ev("approval.requested", requested)]);
    expect(pendingApprovals(asked, 1_000)).toHaveLength(1);

    const restarted = reducer(asked, { type: "event", event: toolHello("0.2.0"), at: 2_000 });
    expect(restarted.approvals).toEqual([]);
  });

  it("keeps the cards a reconnect to the same process did not answer", () => {
    // The bus replays only what is new, so a question still open on the backend is still
    // open here. Clearing it would take the buttons away from a live prompt.
    const asked = play([toolHello("0.1.0"), ev("approval.requested", requested)]);
    const reconnected = reducer(asked, { type: "event", event: toolHello("0.1.0"), at: 2_000 });

    expect(reconnected.approvals).toHaveLength(1);
    expect(pendingApprovals(reconnected, 2_000)).toHaveLength(1);
  });
});

// --------------------------------------------------------------------------- session grants

function grant(
  tool: string,
  effect: "read-only" | "reversible-write" | "destructive" | "code-execution" = "destructive",
  uses = 0,
) {
  return { tool, effect, uses };
}

function grantHello(version = "0.1.0", approvals?: EventPayloads["approvals.state"]): Event {
  return ev("session.hello", {
    backend_version: version,
    protocol: 1,
    capabilities: [],
    model: "m",
    max_context: 100,
    settings: [],
    ...(approvals ? { approvals } : {}),
  });
}

describe("session grants", () => {
  it("shows the permissions a window that opened mid-session is inheriting", () => {
    // The bar must not start empty and wait for the next card: a second window that opens
    // while `shell_run` is already granted is running with that permission, and drawing it
    // as ungranted would be a lie about what this process will do without asking.
    const state = play([grantHello("0.1.0", { grants: [grant("shell_run", "code-execution", 3)] })]);

    expect(state.grants).toEqual([{ tool: "shell_run", effect: "code-execution", uses: 3 }]);
  });

  it("paints no grants when hello carried no approval layer at all", () => {
    // A backend older than the field, or one with no tool stack. Not an error, and not a
    // stale list left over from a previous window either.
    expect(play([grantHello()]).grants).toEqual([]);
  });

  it("replaces the whole list on approvals.state, so a revoke elsewhere lands here", () => {
    const granted = play([
      grantHello("0.1.0", {
        grants: [grant("shell_run", "code-execution", 1), grant("playwright_browser_click")],
      }),
    ]);
    const revoked = reducer(granted, {
      type: "event",
      event: ev("approvals.state", { grants: [grant("playwright_browser_click")] }),
      at: 2_000,
    });

    // `shell_run` is gone rather than greyed out: the backend answered with what is open, and
    // a diff would let a window keep showing a permission that no longer exists.
    expect(revoked.grants.map((g) => g.tool)).toEqual(["playwright_browser_click"]);
  });

  it("updates the call count the backend reports, without inventing one", () => {
    // The number is how many calls ran on the grant rather than on a fresh card. It comes
    // from the frame; the page may not increment it itself, or it would count calls that
    // happened in another window and were already counted there.
    const state = play([
      grantHello("0.1.0", { grants: [grant("shell_run", "code-execution", 0)] }),
      ev("approvals.state", { grants: [grant("shell_run", "code-execution", 2)] }),
    ]);

    expect(state.grants[0].uses).toBe(2);
  });

  it("empties the list when the last grant is revoked", () => {
    const granted = play([grantHello("0.1.0", { grants: [grant("shell_run")] })]);
    const cleared = reducer(granted, {
      type: "event",
      event: ev("approvals.state", { grants: [] }),
      at: 2_000,
    });

    // The bar draws nothing on an empty list, which is the point: an empty list must not be
    // confused with "no such feature".
    expect(cleared.grants).toEqual([]);
  });

  it("drops the grants of a process that restarted under this page", () => {
    // A grant is memory the process holds, and it dies with it. Keeping it across a restart
    // would let a new backend run code-execution tools unasked because a person answered a
    // card in a process that no longer exists.
    const granted = play([grantHello("0.1.0", { grants: [grant("shell_run", "code-execution")] })]);
    expect(granted.grants).toHaveLength(1);

    const restarted = reducer(granted, { type: "event", event: grantHello("0.2.0"), at: 2_000 });
    expect(restarted.grants).toEqual([]);
  });

  it("re-reads the list from hello on a reconnect instead of trusting its own copy", () => {
    // Same version, so the page cannot tell whether this is the same process. The hello is
    // the answer either way: the backend fills it from the live ledger, so a grant taken
    // back while the socket was down is gone from this window too.
    const granted = play([grantHello("0.1.0", { grants: [grant("shell_run", "code-execution")] })]);
    const reconnected = reducer(granted, {
      type: "event",
      event: grantHello("0.1.0", { grants: [] }),
      at: 2_000,
    });

    expect(reconnected.grants).toEqual([]);
  });
});

// --------------------------------------------------------------------------- memory

function fact(
  id: string,
  value: string,
  origin: "user" | "model" | "dream" = "user",
  status: "active" | "contradicted" | "superseded" | "rejected" = "active",
) {
  return {
    id,
    kind: "fact" as const,
    value,
    origin,
    status,
    confidence: 1,
    created_at: "2026-10-14T08:00:00.000Z",
    updated_at: "2026-10-14T08:00:00.000Z",
    subject: "user",
    predicate: "lives_in",
  };
}

function surface(facts: ReturnType<typeof fact>[], query = "") {
  return {
    facts,
    conflicts: [],
    counts: {
      "status:active": facts.length,
      "origin:user": facts.length,
      revisions: 0,
      "conflicts:unresolved": 0,
    },
    query,
    truncated: false,
  };
}

function memoryHello(version = "0.1.0", memory?: ReturnType<typeof surface>): Event {
  return ev("session.hello", {
    backend_version: version,
    protocol: 1,
    capabilities: ["chat.stream", "memory"],
    model: "m",
    max_context: 100,
    settings: [],
    ...(memory ? { memory } : {}),
  });
}

describe("the memory surface", () => {
  it("paints what is stored the moment the session opens", () => {
    // The explorer must not start empty and wait for a click: like the transcript, this is
    // connection state, and a window that opened late should show the truth immediately.
    const state = play([memoryHello("0.1.0", surface([fact("f1", "Lives in Delft")]))]);
    expect(state.memory?.facts.map((f) => [f.value, f.origin])).toEqual([
      ["Lives in Delft", "user"],
    ]);
  });

  it("keeps “no memory layer” distinct from “nothing stored yet”", () => {
    // Null is drawn as a sentence and an empty list as an invitation. Collapsing the two
    // would tell a user on a memory-less build that they had stored nothing, rather than
    // that this build cannot store anything.
    expect(play([memoryHello()]).memory).toBeNull();
    expect(play([memoryHello("0.1.0", surface([]))]).memory?.facts).toEqual([]);
  });

  it("repaints from a fresh surface, including one another window caused", () => {
    const before = play([memoryHello("0.1.0", surface([fact("f1", "Lives in Delft")]))]);
    const after = reducer(before, {
      type: "event",
      event: ev("memory.state", surface([fact("f1", "Lives in Leiden")])),
      at: 2_000,
    });

    expect(after.memory?.facts.map((f) => f.value)).toEqual(["Lives in Leiden"]);
  });

  it("keeps a surface that says this build has no memory layer", () => {
    // A click on a memory-less build gets a frame carrying the reason. Dropping it would
    // leave the button looking broken instead of explaining itself.
    const state = reducer(online, {
      type: "event",
      event: ev("memory.state", { ...surface([]), problem: "this build has no memory layer" }),
      at: 1_000,
    });

    expect(state.memory?.problem).toBe("this build has no memory layer");
    expect(state.memory?.facts).toEqual([]);
  });

  it("refuses a surface that arrives out of order", () => {
    // `memory.state` is not connection state, so it carries a real sequence number and the
    // duplicate guard applies. Redrawing an older list over a newer one would show a memory
    // the user has already corrected.
    // Built in wire order — hello first, then the newer frame, then the one that arrives
    // behind it — because the guard reads sequence numbers, not call order.
    const opened = memoryHello("0.1.0", surface([]));
    const current = ev("memory.state", surface([fact("f1", "Lives in Leiden")]));
    const older = ev("memory.state", surface([fact("f1", "Lives in Delft")]));
    const stale = { ...older, seq: current.seq - 1 };
    const state = play([opened, current, stale]);

    expect(state.memory?.facts.map((f) => f.value)).toEqual(["Lives in Leiden"]);
  });

  it("shows the search the list answers", () => {
    // "All your memories" and "the ones matching hiking" must not look identical, and the
    // only honest way to tell them apart is the query the backend used.
    const state = reducer(online, {
      type: "event",
      event: ev("memory.state", surface([fact("f9", "Enjoys hiking near Rotterdam")], "hiking")),
      at: 1_000,
    });

    expect(state.memory?.query).toBe("hiking");
  });

  it("keeps an unresolved conflict visible", () => {
    const state = reducer(online, {
      type: "event",
      event: ev("memory.state", {
        ...surface([fact("f1", "Lives in Delft"), fact("f2", "Lives in Rotterdam", "model")]),
        conflicts: [
          { id: "c1", a_id: "f1", b_id: "f2", detected_at: "2026-10-14T08:00:00.000Z", resolution: "" },
        ],
        counts: { "status:active": 2, "conflicts:unresolved": 1, revisions: 0, "origin:user": 1 },
      }),
      at: 1_000,
    });

    expect(state.memory?.conflicts[0].resolution).toBe("");
    expect(state.memory?.counts["conflicts:unresolved"]).toBe(1);
  });

  it("repaints the memory on a reconnect, and clears it for a build that has none", () => {
    const held = play([memoryHello("0.1.0", surface([fact("f1", "Lives in Delft")]))]);
    const reconnected = reducer(held, {
      type: "event",
      event: memoryHello("0.1.0", surface([fact("f1", "Lives in Delft")])),
      at: 5_000,
    });
    expect(reconnected.memory?.facts).toHaveLength(1);

    // A different process answered: one with no store. Keeping the old facts would show
    // memories this backend is not holding.
    const switched = reducer(held, { type: "event", event: memoryHello("0.2.0"), at: 6_000 });
    expect(switched.memory).toBeNull();
  });
});

// ── the dream journal ─────────────────────────────────────────────────────────
//
// The panel's whole job is to be the place a machine's proposal about the user becomes a
// memory, so the states it must never confuse are: this build does not consolidate, it is
// armed and has nothing to say, it is running now, and something is waiting for a decision.

function proposal(
  id: string,
  value: string,
  status: ProposalStatus = "pending",
  note = "",
) {
  return {
    id,
    job_id: "job_1",
    kind: "fact" as const,
    value,
    status,
    created_at: "2026-10-14T03:30:00.000Z",
    // Every fixture here is an extract row citing message 5. A `summarise` row is the only one
    // allowed an empty `evidence`, and it is drawn differently (ADR-126).
    stage: "extract" as const,
    subject: "user",
    predicate: "lives_in",
    confidence: 0.8,
    rationale: "you said it on 12 October",
    evidence: [5],
    note,
  };
}

function job(id: string, status: DreamJobStatus = "completed", cancel_reason = "") {
  return {
    id,
    started_at: "2026-10-14T03:30:00.000Z",
    status,
    dry_run: false,
    stage: "briefing",
    finished_at: "2026-10-14T03:32:11.000Z",
    error: "",
    model: "m",
    tokens_used: 6_580,
    calls_used: 3,
    cancel_reason,
    requested_by: "scheduler" as const,
    note: "",
    episodes: 2,
    candidates: 3,
    committed: 1,
  };
}

function journal(overrides: Partial<DreamSurface> = {}) {
  return {
    jobs: [],
    proposals: [],
    counts: { proposal_pending: 0, episodes_unconsolidated: 0, jobs: 0 },
    enabled: true,
    schedule: "03:30",
    idle_only: true,
    dry_run: false,
    auto_commit: false,
    catch_up: true,
    truncated: false,
    ...overrides,
  };
}

function dreamHello(version = "0.1.0", dream?: ReturnType<typeof journal>): Event {
  return ev("session.hello", {
    backend_version: version,
    protocol: 1,
    capabilities: ["chat.stream", "dream"],
    model: "m",
    max_context: 100,
    settings: [],
    ...(dream ? { dream } : {}),
  });
}

describe("the dream journal", () => {
  it("paints the overnight run the moment the session opens", () => {
    // A window that opens at 08:00 must show what ran at 03:30 without a click first.
    const state = play([
      dreamHello(
        "0.1.0",
        journal({
          jobs: [job("job_1")],
          proposals: [proposal("p1", "Lives in Delft")],
          counts: { proposal_pending: 1, jobs: 1, episodes_unconsolidated: 0 },
        }),
      ),
    ]);
    expect(state.dream?.jobs.map((j) => j.id)).toEqual(["job_1"]);
    expect(deriveDream(state)?.pending).toBe(1);
  });

  it("keeps “no dream layer”, “off”, “armed” and “running” as four different states", () => {
    // The sentence the panel draws is the point of the panel. A build that does not
    // consolidate must not be described as one that is switched off, and an armed journal
    // with nothing in it must not be described as a run that found nothing.
    expect(deriveDream(play([dreamHello()]))).toBeNull();

    const off = play([dreamHello("0.1.0", journal({ enabled: false, schedule: "" }))]);
    expect(deriveDream(off)?.state).toBe("off");

    const armed = play([dreamHello("0.1.0", journal())]);
    expect(deriveDream(armed)?.state).toBe("armed");
    expect(deriveDream(armed)?.schedule).toBe("03:30");

    const running = play([dreamHello("0.1.0", journal({ running_job_id: "job_9" }))]);
    expect(deriveDream(running)?.state).toBe("running");
  });

  it("names the running stage only for the job the journal says is running", () => {
    // `dream.progress` is live-only, so this page may hold a frame from a job that has
    // finished, or from a job that was cancelled and restarted. Painting its stage against a
    // different running job would put a stage on screen that no job is on.
    const running = play([dreamHello("0.1.0", journal({ running_job_id: "job_9" }))]);
    const seen = reducer(running, {
      type: "event",
      event: ev("dream.progress", {
        job_id: "job_9",
        stage: "extract",
        status: "started",
        detail: "",
        items: 4,
        tokens_used: 2_000,
      }),
      at: 2_000,
    });
    expect(deriveDream(seen)?.stage).toBe("extract");
    expect(deriveDream(seen)?.stageItems).toBe(4);

    const stale = reducer(running, {
      type: "event",
      event: ev("dream.progress", {
        job_id: "job_old",
        stage: "digest",
        status: "finished",
        detail: "",
        items: 1,
        tokens_used: 40,
      }),
      at: 3_000,
    });
    expect(deriveDream(stale)?.stage).toBeNull();
  });

  it("drops the stage it was showing when the socket reconnects", () => {
    // Progress frames are never replayed, so after a reconnect this page does not know which
    // stage is running. Keeping the old one would claim a stage the new process never sent.
    const running = play([dreamHello("0.1.0", journal({ running_job_id: "job_9" }))]);
    const seen = reducer(running, {
      type: "event",
      event: ev("dream.progress", {
        job_id: "job_9",
        stage: "extract",
        status: "started",
        detail: "",
        items: 4,
        tokens_used: 2_000,
      }),
      at: 2_000,
    });
    const reconnected = reducer(seen, {
      type: "event",
      event: dreamHello("0.1.0", journal({ running_job_id: "job_9" })),
      at: 5_000,
    });
    expect(reconnected.dreamProgress).toBeNull();
    expect(deriveDream(reconnected)?.stage).toBeNull();
    // The journal still says a job is running, and that is all the panel is allowed to say.
    expect(deriveDream(reconnected)?.state).toBe("running");
  });

  it("takes its counts from the backend, not from the rows it was sent", () => {
    // The journal is truncated on purpose. A panel that counted its own list would tell the
    // user 1 memory was waiting when 40 are, which is the one number on this screen that
    // decides whether they go looking.
    const state = play([
      dreamHello(
        "0.1.0",
        journal({
          proposals: [proposal("p1", "Lives in Delft")],
          counts: { proposal_pending: 40, proposal_conflict: 2, proposal_duplicate: 3, jobs: 1 },
          truncated: true,
        }),
      ),
    ]);
    const view = deriveDream(state);
    expect(view?.pending).toBe(40);
    expect(view?.conflicts).toBe(2);
    expect(view?.duplicates).toBe(3);
    expect(view?.truncated).toBe(true);
    expect(view?.proposals).toHaveLength(1);
  });

  it("repaints after a decision, including one taken in another window", () => {
    // Nothing here applies a click locally: the row changes when the backend's snapshot says
    // it changed. An optimistic accept would show a memory the store may not have written.
    const before = play([
      dreamHello(
        "0.1.0",
        journal({
          proposals: [proposal("p1", "Lives in Delft")],
          counts: { proposal_pending: 1 },
        }),
      ),
    ]);
    expect(deriveDream(before)?.pending).toBe(1);

    const after = reducer(before, {
      type: "event",
      event: ev("dream.state", {
        ...journal({
          proposals: [proposal("p1", "Lives in Delft", "accepted")],
          counts: { proposal_accepted: 1 },
        }),
      }),
      at: 2_000,
    });
    expect(after.dream?.proposals[0].status).toBe("accepted");
    expect(deriveDream(after)?.pending).toBe(0);
  });

  it("refuses a journal frame that arrives out of order", () => {
    const opened = dreamHello("0.1.0", journal());
    const current = ev("dream.state", journal({ proposals: [proposal("p1", "Lives in Leiden")] }));
    const older = { ...ev("dream.state", journal({ proposals: [proposal("p1", "Lives in Delft")] })), seq: current.seq - 1 };
    const state = play([opened, current, older]);

    expect(state.dream?.proposals.map((p) => p.value)).toEqual(["Lives in Leiden"]);
  });

  it("keeps the last report for the same process and drops it for a different one", () => {
    // The report is the run's own account, replayed on reconnect so a window that opens
    // after 03:30 can still read it. A *different* process ran no such job, so holding the
    // report would describe a run this backend has never done.
    const reported = reducer(play([dreamHello("0.1.0", journal())]), {
      type: "event",
      event: ev("dream.report", {
        job_id: "job_1",
        dry_run: true,
        status: "completed",
        started_at: "2026-10-14T03:30:00.000Z",
        stages: [{ stage: "sweep", status: "finished", items: 1, ms: 12, detail: "" }],
        episodes: 1,
        candidates: 2,
        duplicates: 0,
        contradictions: 0,
        committed: 0,
        proposals: [proposal("p1", "Lives in Delft")],
        links: [],
        summary: "",
        open_questions: [],
        next_actions: [],
        briefing: "2 proposals in this report — nothing was stored.",
        stopped: "",
        problem: "",
        tokens_used: 6_580,
        calls_used: 3,
      }),
      at: 2_000,
    });
    expect(deriveDream(reported)?.report?.briefing).toContain("nothing was stored");

    const same = reducer(reported, {
      type: "event",
      event: dreamHello("0.1.0", journal()),
      at: 5_000,
    });
    expect(deriveDream(same)?.report?.job_id).toBe("job_1");

    const restarted = reducer(reported, {
      type: "event",
      event: dreamHello("0.2.0", journal()),
      at: 6_000,
    });
    expect(restarted.dreamReport).toBeNull();
  });

  it("keeps a journal frame that says this build has no dream layer", () => {
    // A `dream.list` against a build without the pass answers with the reason. Dropping the
    // frame would leave the chip looking broken instead of explaining itself.
    const state = reducer(online, {
      type: "event",
      event: ev("dream.state", { ...journal(), problem: "this build has no dream layer" }),
      at: 1_000,
    });
    expect(deriveDream(state)?.problem).toBe("this build has no dream layer");
  });
});

// ── the shell chip ────────────────────────────────────────────────────────────
//
// One control decides whether a command the model asked for gets a window a person can watch.
// That is a privacy switch, so the states it must not confuse are: this process was never asked
// for a shell, it was asked and this machine has nothing to run, the next command will be
// hidden, and a command is running right now.

function shellStatus(overrides: Partial<ShellStatus> = {}): ShellStatus {
  return {
    available: true,
    enabled: true,
    headless: true,
    shell: "pwsh.EXE",
    cwd: "C:\\Users\\user\\AppData\\Local\\Maximus\\workspace",
    timeout_s: 60,
    max_output_chars: 8_000,
    running: 0,
    problems: [],
    ...overrides,
  };
}

function shellHello(version = "0.1.0", shell: ShellStatus | null = shellStatus()): Event {
  return ev("session.hello", {
    backend_version: version,
    protocol: 1,
    capabilities: ["chat.stream", "settings"],
    model: "qwen3.8-flash-next-iq3_s",
    max_context: 262144,
    settings: [],
    shell: shell ?? undefined,
  });
}

describe("the shell chip", () => {
  it("seeds the surface from hello, renaming every field the wire spells in snake_case", () => {
    // The `default_device` bug is the reason this test exists: an optional field read under the
    // wrong spelling is `undefined` forever, with no type error and no failing render — the chip
    // just quietly stops reporting the thing it is supposed to report.
    const state = play([shellHello()]);
    const shell = deriveShell(state);

    expect(shell?.headless).toBe(true);
    expect(shell?.timeoutS).toBe(60);
    expect(shell?.maxOutputChars).toBe(8_000);
    expect(shell?.shell).toBe("pwsh.EXE");
    expect(shell?.cwd).toContain("workspace");
  });

  it("keeps “no shell capability” and “a shell you cannot watch” apart", () => {
    // Null means this process was never asked for a shell, and the chip is not drawn at all.
    // `available: false` means a person asked for one and this machine has nothing to run, which
    // gets a report naming what was looked for. Drawing a toggle for either would be a claim
    // about the machine that the backend did not make.
    const none = play([shellHello("0.1.0", null)]);
    expect(none.shell).toBeNull();
    expect(deriveShell(none)).toBeNull();
    expect(canToggleHead(deriveHead(none), true)).toBe(false);

    const missing = play([
      shellHello("0.1.0", shellStatus({ available: false, shell: undefined, problems: ["[shell].shell_path names 'C:\\tools\\pwsh7.exe', which is not a file on this machine"] })),
    ]);
    expect(deriveShell(missing)).not.toBeNull();
    expect(canToggleHead(deriveHead(missing), true)).toBe(false);
    expect(deriveShell(missing)?.problems[0]).toContain("pwsh7.exe");
  });

  it("offers the toggle only when the switch would actually move something", () => {
    // Three separate reasons a click could do nothing: the process refuses settings patches,
    // the capability is off, no shell was found. A chip that reverts on click is worse than no
    // chip, because it teaches the person that nothing here works.
    const ready = deriveHead(play([shellHello()]));
    expect(canToggleHead(ready, true)).toBe(true);
    expect(canToggleHead(ready, false)).toBe(false);
    expect(canToggleHead(deriveHead(play([shellHello("0.1.0", shellStatus({ enabled: false }))])), true)).toBe(false);
    expect(canToggleHead(deriveHead(play([shellHello("0.1.0", shellStatus({ available: false }))])), true)).toBe(false);
  });

  it("takes the mode from a shell.status frame, which is what a click gets back", () => {
    // The chip's state is what the backend last said, never what was clicked: a patch can be
    // refused, and a chip that showed the wish rather than the answer would be lying about
    // whether the next command has a window.
    const state = play([shellHello(), ev("shell.status", shellStatus({ headless: false }))]);
    expect(deriveShell(state)?.headless).toBe(false);
  });

  it("replaces the whole surface rather than merging it into the one it replaces", () => {
    // One snapshot of one surface. Merging would be free to leave an old working directory next
    // to a new timeout, and the tooltip shows both.
    const state = play([
      shellHello(),
      ev("shell.status", shellStatus({ cwd: "D:\\reports", timeout_s: 5, running: 1 })),
    ]);
    const shell = deriveShell(state);

    expect(shell?.cwd).toBe("D:\\reports");
    expect(shell?.timeoutS).toBe(5);
    expect(shell?.running).toBe(1);
  });

  it("shows that a command is in flight, and that it stopped", () => {
    // The dot on the chip is the only sign a hidden command is running at all, so it moves with
    // the process and not with a guess.
    const running = play([shellHello(), ev("shell.status", shellStatus({ running: 1 }))]);
    expect(deriveShell(running)?.running).toBe(1);
    expect(deriveShell(play([shellHello()]))?.running).toBe(0);
  });

  it("refuses a surface that arrives out of order", () => {
    // Two windows, one patch each: the older frame must not repaint the newer one, or this chip
    // says "hidden" while the next command opens a window on someone else's screen.
    const opened = shellHello();
    const current = ev("shell.status", shellStatus({ headless: false }));
    const stale = { ...ev("shell.status", shellStatus({ headless: true })), seq: current.seq - 1 };
    const state = play([opened, current, stale]);

    expect(deriveShell(state)?.headless).toBe(false);
  });

  it("re-seeds on reconnect, and clears the chip for a process that has no shell", () => {
    // A different process answered, and it may have been started with a different config.
    // Keeping the old surface would offer a toggle to a backend that has no shell tool at all.
    const held = play([shellHello("0.1.0", shellStatus({ headless: false }))]);
    expect(deriveShell(held)?.headless).toBe(false);

    const same = reducer(held, { type: "event", event: shellHello("0.1.0"), at: 5_000 });
    expect(deriveShell(same)?.headless).toBe(true);

    const switched = reducer(held, {
      type: "event",
      event: shellHello("0.2.0", null),
      at: 6_000,
    });
    expect(switched.shell).toBeNull();
    expect(canToggleHead(deriveHead(switched), true)).toBe(false);
  });
});

// ── the head switch, over both kinds of window ───────────────────────────────
//
// One control decides whether *any* of the machine's work happens in a window on this screen:
// a shell console and a browser page. The states it must not confuse are wider than the
// shell's alone — this build may have one surface and not the other, may have a browser it
// could drive but was never told to drive, and may have a browser server that is running in
// the other mode than the switch now asks for.

function browserStatus(overrides: Partial<BrowserStatus> = {}): BrowserStatus {
  return {
    available: true,
    enabled: true,
    headed: false,
    wanted_headed: false,
    pending_restart: false,
    browser: "chromium-1248",
    browser_path: "C:\\Users\\user\\AppData\\Local\\ms-playwright\\chromium-1248\\chrome-win64\\chrome.exe",
    browser_source: "playwright-cache",
    runtime: "@playwright/mcp 0.0.83 via node.exe (bundled)",
    isolated: true,
    output_dir: "C:\\Users\\user\\AppData\\Local\\Maximus\\browser",
    problems: [],
    ...overrides,
  };
}

function headHello(
  version = "0.1.0",
  {
    shell = shellStatus(),
    browser = browserStatus(),
    capabilities = ["chat.stream", "settings"],
  }: { shell?: ShellStatus | null; browser?: BrowserStatus | null; capabilities?: string[] } = {},
): Event {
  return ev("session.hello", {
    backend_version: version,
    protocol: 1,
    capabilities,
    model: "qwen3.8-flash-next-iq3_s",
    max_context: 262144,
    settings: [],
    shell: shell ?? undefined,
    browser: browser ?? undefined,
  });
}

describe("the head switch", () => {
  it("is one control over both surfaces, and is not drawn when neither exists", () => {
    const both = deriveHead(play([headHello()]));
    expect(both?.shell).not.toBeNull();
    expect(both?.browser).not.toBeNull();

    const neither = play([headHello("0.1.0", { shell: null, browser: null })]);
    expect(deriveHead(neither)).toBeNull();
    expect(canToggleHead(deriveHead(neither), true)).toBe(false);
  });

  it("still works on a build that has a shell and no browser, and on one that has the reverse", () => {
    // Two real builds: a voice-and-shell install with no node on the machine, and a browser-only
    // one where `[shell].enabled = false`. A switch that needed both would disappear from both.
    const shellOnly = deriveHead(play([headHello("0.1.0", { browser: null })]));
    expect(shellOnly?.governed).toBe(true);
    expect(shellOnly?.headed).toBe(false);

    const browserOnly = deriveHead(
      play([
        headHello("0.1.0", {
          shell: shellStatus({ enabled: false }),
          browser: browserStatus({ wanted_headed: true }),
        }),
      ]),
    );
    expect(browserOnly?.governed).toBe(true);
    expect(browserOnly?.headed).toBe(true);
  });

  it("reads the mode from the shell when there is one, because that half is always in force", () => {
    // A shell console is decided per command; a browser window is decided when the server
    // launches it. When the two frames disagree for a moment mid-patch, the label has to be the
    // one that is certainly true for the next thing the model runs.
    const state = play([
      headHello(),
      ev("browser.status", browserStatus({ wanted_headed: true, pending_restart: true })),
    ]);
    const head = deriveHead(state);

    expect(head?.headed).toBe(false);
    expect(head?.browser?.wantedHeaded).toBe(true);
  });

  it("says when a browser server is running in the other mode than the switch asks for", () => {
    // The asymmetry ADR-035 records: the shell half is live, the browser half costs a relaunch.
    // A chip that showed only the wish would claim a window that will not appear.
    const pending = deriveHead(
      play([headHello(), ev("browser.status", browserStatus({ wanted_headed: true, pending_restart: true }))]),
    );
    expect(pending?.pending).toBe(true);

    const settled = deriveHead(play([headHello(), ev("browser.status", browserStatus({ headed: true, wanted_headed: true }))]));
    expect(settled?.pending).toBe(false);
    expect(settled?.browser?.headed).toBe(true);
  });

  it("does not warn about a pending relaunch for a browser this build will not drive", () => {
    // `available` and `enabled` are different answers, and an amber dot about a browser the
    // configuration has already ruled out is a warning about a non-event.
    const off = deriveHead(play([headHello("0.1.0", { browser: browserStatus({ enabled: false, pending_restart: true }) })]));
    expect(off?.pending).toBe(false);
    expect(off?.report).toBe("browser off");

    const missing = deriveHead(play([headHello("0.1.0", { browser: browserStatus({ available: false, pending_restart: true }) })]));
    expect(missing?.pending).toBe(false);
  });

  it("names what is missing when the chip is a report rather than a control", () => {
    // "no shell" and "browser off" are different sentences and only one of them is fixable in
    // the same place, so the label carries both rather than collapsing them into "unavailable".
    const state = play([
      headHello("0.1.0", {
        shell: shellStatus({ available: false, shell: undefined }),
        browser: browserStatus({ enabled: false }),
      }),
    ]);
    const head = deriveHead(state);

    expect(head?.governed).toBe(false);
    expect(head?.report).toBe("no shell · browser off");
  });

  it("takes the browser half from a browser.status frame, and refuses a stale one", () => {
    // Built in wire order — hello, then the newer frame, then the one that arrives behind it —
    // because the guard reads sequence numbers, not the order the fixtures were written in.
    const opened = headHello();
    const current = ev("browser.status", browserStatus({ headed: true, wanted_headed: true }));
    const older = {
      ...ev("browser.status", browserStatus({ headed: false })),
      seq: current.seq - 1,
    };
    expect(deriveBrowser(play([opened, current]))?.headed).toBe(true);
    expect(deriveBrowser(play([opened, current, older]))?.headed).toBe(true);
  });

  it("renames every field the wire spells in snake_case", () => {
    // Same trap as the voice surface: an optional field read under the wrong spelling is
    // undefined forever, with no type error — the tooltip just stops naming the browser.
    const browser = deriveBrowser(play([headHello()]));
    expect(browser?.browserPath).toContain("chromium-1248");
    expect(browser?.browserSource).toBe("playwright-cache");
    expect(browser?.outputDir).toContain("browser");
    expect(browser?.runtime).toContain("0.0.83");
  });
});

// ── the tool-server panel ────────────────────────────────────────────────────
//
// The panel is where a person adds a server. What it must never do is show a server the
// backend did not accept, or claim that saving a definition started it.

function serverDefinition(
  name: string,
  overrides: Partial<McpServerDefinition> = {},
): McpServerDefinition {
  return {
    name,
    command: "npx",
    args: ["-y", "some-server==1.2.3"],
    // A row this app starts (ADR-133). The panel's reading of `transport` is one comparison, so a
    // frame that omits the field — one from a backend older than it — still lands on this side.
    transport: "stdio",
    url: "",
    header_keys: [],
    source: "maximus",
    enabled: true,
    connected: false,
    tools: 0,
    package: "some-server==1.2.3",
    problem: "",
    editable: true,
    // A pinned package row this build owns, which is what the update control is offered on
    // (ADR-088). The rows it must not be offered on override this.
    updatable: true,
    env_keys: [],
    note: "",
    // Unlimited, which is what a row written before ADR-091 carries and what a row this build only
    // read always carries. A row with numbers overrides both.
    max_concurrent: 0,
    min_gap_ms: 0,
    // Not allowed in head mode and not exempt (ADR-092) — the default a row added after the switch
    // exists answers with. A granted row overrides `head_allowed`; the browser row and a desktop
    // server override `head_exempt`.
    head_allowed: false,
    head_exempt: false,
    ...overrides,
  };
}

function mcpSurface(overrides: Partial<McpSurface> = {}): McpSurface {
  return {
    servers: [serverDefinition("filesystem")],
    tools: [],
    problems: [],
    path: "C:\\Users\\user\\AppData\\Local\\Maximus\\mcp_servers.json",
    applied: "",
    dismissed: [],
    ...overrides,
  };
}

function mcpHello(version = "0.1.0", panel: McpSurface | null = mcpSurface()): Event {
  return ev("session.hello", {
    backend_version: version,
    protocol: 1,
    capabilities: ["chat.stream", "settings", "mcp"],
    model: "qwen3.8-flash-next-iq3_s",
    max_context: 262144,
    settings: [],
    mcp: panel ?? undefined,
  });
}

describe("the tool-server panel", () => {
  it("seeds from hello, renaming env_keys and counting what this build owns", () => {
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [
            serverDefinition("filesystem", { env_keys: ["API_TOKEN", "ROOT"] }),
            serverDefinition("playwright", {
              source: "browser",
              editable: false,
              connected: true,
              tools: 25,
              problem: "",
            }),
          ],
        }),
      ),
    ]);
    const panel = deriveMcp(state);

    expect(panel?.servers[0].envKeys).toEqual(["API_TOKEN", "ROOT"]);
    expect(panel?.owned).toBe(1);
    expect(panel?.connected).toEqual(["playwright"]);
    expect(canOwnServers(state)).toBe(true);
  });

  it("keeps a row's two rate numbers as the backend sent them", () => {
    // Held as numbers, not as box text (ADR-091): a row repaints to what the backend holds, so a box
    // the person is still typing in is never mistaken for the value on disk. And the state keeps
    // milliseconds — the seconds a box shows are that box's unit, not the state's, and a row that
    // said 1.5 here would be a row that had already lost the wire's precision.
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [
            serverDefinition("metered", { max_concurrent: 1, min_gap_ms: 1500 }),
            serverDefinition("playwright"),
          ],
        }),
      ),
    ]);
    const panel = deriveMcp(state);

    expect(panel?.servers[0].maxConcurrent).toBe(1);
    expect(panel?.servers[0].minGapMs).toBe(1500);
    expect(panel?.servers[1].maxConcurrent).toBe(0);
    expect(panel?.servers[1].minGapMs).toBe(0);
  });

  it("keeps a row's head grant and its exemption as the backend sent them", () => {
    // Both halves of ADR-092 arrive as booleans on the wire, and the panel draws the "Head" switch
    // from one and hides it from the other. A rename missed here is invisible to tsc — `undefined`
    // is falsy, so an exempt row would quietly grow a switch and a granted row would look refused.
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [
            serverDefinition("metered", { head_allowed: true }),
            serverDefinition("playwright", { source: "browser", head_exempt: true }),
            serverDefinition("filesystem"),
          ],
        }),
      ),
    ]);
    const panel = deriveMcp(state);

    expect(panel?.servers[0].headAllowed).toBe(true);
    expect(panel?.servers[0].headExempt).toBe(false);
    expect(panel?.servers[1].headAllowed).toBe(false);
    expect(panel?.servers[1].headExempt).toBe(true);
    expect(panel?.servers[2].headAllowed).toBe(false);
    expect(panel?.servers[2].headExempt).toBe(false);
  });

  it("groups the advertised tools under the server that advertised them", () => {
    // The backend reads the rows out of a registry that knows its servers in any order, and the
    // panel draws one menu per server. A row filed under the wrong server would put a switch on
    // the wrong row — and the command that switch sends names the server it was drawn under, so
    // the mistake would be a veto against a tool nobody meant to touch.
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [serverDefinition("playwright"), serverDefinition("windows-mcp")],
          tools: [
            {
              server: "windows-mcp",
              tool: "Click",
              effect: "destructive",
              enabled: true,
              offered: true,
              reason: "",
            },
            {
              server: "playwright",
              tool: "browser_navigate",
              effect: "reversible-write",
              enabled: false,
              offered: false,
              reason: "off",
            },
          ],
        }),
      ),
    ]);
    const panel = deriveMcp(state);

    expect(panel?.servers[0].toolRows.map((row) => row.tool)).toEqual(["browser_navigate"]);
    expect(panel?.servers[1].toolRows.map((row) => row.tool)).toEqual(["Click"]);
    expect(panel?.servers[0].toolRows[0]).toMatchObject({
      enabled: false,
      offered: false,
      reason: "off",
    });
  });

  it("keeps “no panel” and “an empty panel” apart, like every other surface", () => {
    // Null means this backend never reported one — an older sidecar, or a build with no
    // definitions file. An empty list means the file exists and holds nothing, which the panel
    // can act on with an add form.
    const none = play([mcpHello("0.1.0", null)]);
    expect(deriveMcp(none)).toBeNull();

    const empty = play([mcpHello("0.1.0", mcpSurface({ servers: [] }))]);
    expect(deriveMcp(empty)?.servers).toEqual([]);
  });

  it("does not offer the add form to a backend that owns no definitions", () => {
    // The capability is the backend's answer, not an inference from the list being non-empty:
    // a build that only inherited another tool's servers has a full list and nowhere to write.
    const inherited = ev("session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: ["chat.stream", "settings"],
      model: "m",
      settings: [],
      mcp: mcpSurface({
        servers: [serverDefinition("playwright", { source: "claude-user", editable: false })],
      }),
    });
    const state = play([inherited]);

    expect(canOwnServers(state)).toBe(false);
    expect(deriveMcp(state)?.owned).toBe(0);
  });

  it("says which promise a change made: started now, or saved for the next start", () => {
    // `applied` is the field that cannot be faked. "I added the server" and "I added it and it
    // will start next time" are different sentences, and the panel has to say which it said.
    const live = play([mcpHello(), ev("mcp.servers", mcpSurface({ applied: "live" }))]);
    expect(deriveMcp(live)?.notice?.kind).toBe("applied");
    expect(deriveMcp(live)?.notice?.applied).toBe("live");

    const later = play([mcpHello(), ev("mcp.servers", mcpSurface({ applied: "restart" }))]);
    expect(deriveMcp(later)?.notice?.applied).toBe("restart");
  });

  it("says nothing new on a plain repaint, and clears the notice only on a dismiss", () => {
    // `applied: ""` is the backend stating the current state, not reporting the outcome of a
    // change. It must neither invent a success nor erase what was last said about this panel —
    // a refusal is followed by exactly such a repaint, so erasing here would hide the reason.
    const refused = play([
      mcpHello(),
      ev("mcp.rejected", { reason: "the package version floats on @latest", fields: ["args"] }),
    ]);
    expect(deriveMcp(refused)?.notice?.kind).toBe("rejected");

    const started = play([mcpHello(), ev("mcp.servers", mcpSurface({ applied: "live" }))]);
    expect(deriveMcp(started)?.notice).not.toBeNull();

    const repaint = play([
      mcpHello(),
      ev("mcp.servers", mcpSurface({ applied: "live" })),
      ev("mcp.servers", mcpSurface({ applied: "" })),
    ]);
    expect(deriveMcp(repaint)?.notice?.applied).toBe("live");

    const dismissed = reducer(refused, { type: "clearMcpNotice" });
    expect(deriveMcp(dismissed)?.notice).toBeNull();
  });

  it("keeps a refusal next to the repaint that follows it, with the field named", () => {
    // The backend refuses a floating version and repaints anyway. Both frames matter: the list
    // stays truthful and the reason sits on top of it with the offending field.
    const refused = play([
      mcpHello(),
      ev("mcp.rejected", { reason: "@playwright/mcp@latest floats on @latest", fields: ["args"] }),
      ev("mcp.servers", mcpSurface({ servers: [] })),
    ]);
    const notice = deriveMcp(refused)?.notice;

    expect(notice?.reason).toContain("floats");
    expect(notice?.fields).toEqual(["args"]);
    expect(deriveMcp(refused)?.servers).toEqual([]);
  });

  it("lists the entries that have something to say about themselves", () => {
    // A disabled entry and a failed one are both states the panel shows rather than hides, and
    // the chip's tooltip is built from exactly this list.
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [
            serverDefinition("one", { enabled: false, problem: "disabled — this build does not start it" }),
            serverDefinition("two"),
            serverDefinition("three", { problem: "not started by this process" }),
          ],
        }),
      ),
    ]);
    expect(deriveMcp(state)?.troubled).toEqual(["one", "three"]);
  });

  it("carries the rows that were removed, so the panel can offer to put them back", () => {
    // A removal takes a row out of `servers`, which is the whole point of it — and a name that is
    // only absent is a name nobody could bring back. The backend goes on naming it, and this is the
    // step where the list stops being a list of rows and becomes the panel's memory of what it took
    // out of the list (ADR-081).
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [serverDefinition("filesystem")],
          dismissed: ["playwright"],
        }),
      ),
    ]);
    expect(deriveMcp(state)?.dismissed).toEqual(["playwright"]);
    expect(deriveMcp(state)?.servers.map((entry) => entry.name)).toEqual(["filesystem"]);
  });

  it("re-seeds the panel on reconnect, and drops a notice left by the process that went away", () => {
    const held = play([mcpHello(), ev("mcp.servers", mcpSurface({ applied: "live" }))]);
    expect(deriveMcp(held)?.notice?.kind).toBe("applied");

    const same = reducer(held, { type: "event", event: mcpHello("0.1.0"), at: 5_000 });
    expect(deriveMcp(same)?.notice?.kind).toBe("applied");

    const restarted = reducer(held, { type: "event", event: mcpHello("0.2.0"), at: 6_000 });
    expect(restarted.mcpNotice).toBeNull();
  });
});

/** One registry answer, shaped like the frame this backend publishes (ADR-082). */
function catalogFrame(over: Partial<McpCatalog> = {}): McpCatalog {
  return {
    query: "sqlite",
    hits: [
      {
        registry_name: "io.github.cyanheads.sqlite-mcp",
        title: "SQLite MCP Server",
        version: "0.0.6",
        description: "query a sqlite database",
        status: "active",
        repository: "https://github.com/cyanheads/sqlite-mcp",
        registry_type: "npm",
        identifier: "@cyanheads/sqlite-mcp",
        // Not an `mcpb` entry: the frame carries the two bundle fields empty (ADR-154).
        bundle_url: "",
        bundle_sha256: "",
        server_name: "sqlite-mcp",
        transport: "stdio",
        command: "npx",
        args: ["-y", "@cyanheads/sqlite-mcp@0.0.6"],
        url: "",
        env: [],
        needs: [],
        note: "from the MCP registry: io.github.cyanheads.sqlite-mcp 0.0.6",
        problem: "",
        name_taken: false,
      },
    ],
    error: "",
    detail: "",
    took_ms: 3400,
    seen: 12,
    distinct: 4,
    dropped: 2,
    shown: 1,
    // The fifth count (ADR-134), and the fixture's numbers add up with it: 2 + 1 + 1 = 4. Before the
    // cap had a number of its own this fixture did not reconcile — 2 + 1 is not 4 — which is the same
    // accident the live registry exposed.
    capped: 1,
    age_s: 0,
    ...over,
  };
}

describe("the registry search", () => {
  it("offers the box only to a build that wired the lookup in", () => {
    // Two capabilities, spelled apart on purpose: `mcp` says there is a definitions file to write
    // to, `mcp.registry` says this process can also reach the registry. A build with the first and
    // not the second gets the add form and no box.
    const withLookup = play([
      ev("session.hello", {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: ["chat.stream", "settings", "mcp", "mcp.registry"],
        model: "m",
        settings: [],
        mcp: mcpSurface(),
      }),
    ]);
    const without = play([mcpHello()]);

    expect(canSearchRegistry(withLookup)).toBe(true);
    expect(canSearchRegistry(without)).toBe(false);
    expect(canOwnServers(without)).toBe(true);
  });

  it("marks the click as in flight, and clears it on the frame — even one that brought nothing", () => {
    // The measured service answered a real search in 3.2-25 s and never answered one at all, so the
    // flag is what stops a second press becoming a second request. And a lookup that timed out is
    // still an answer to the click: leaving the flag lit over a 30-second failure would be a panel
    // that waits forever on a frame that already came.
    const clicked = reducer(online, { type: "mcpSearchRequested" });
    expect(clicked.mcpSearching).toBe(true);
    expect(clicked.mcpCatalog).toBeNull();

    const answered = reducer(clicked, {
      type: "event",
      event: ev("mcp.catalog", catalogFrame()),
      at: 26_000,
    });
    expect(answered.mcpSearching).toBe(false);
    expect(answered.mcpCatalog?.query).toBe("sqlite");

    const timedOut = reducer(clicked, {
      type: "event",
      event: ev("mcp.catalog", catalogFrame({ hits: [], error: "timeout", detail: "TimeoutException" })),
      at: 31_000,
    });
    expect(timedOut.mcpSearching).toBe(false);
    expect(timedOut.mcpCatalog?.error).toBe("timeout");
    expect(deriveMcp({ ...timedOut, mcp: mcpSurface() })?.searching).toBe(false);
  });

  it("drops the previous answer the moment a new search is asked for", () => {
    // The same rule as a settings probe: what is about to be listed is the phrase in the box now,
    // and a row of results for the phrase that was there before is a different answer.
    const held = reducer(online, {
      type: "event",
      event: ev("mcp.catalog", catalogFrame()),
      at: 5_000,
    });
    expect(held.mcpCatalog?.query).toBe("sqlite");

    const again = reducer(held, { type: "mcpSearchRequested" });
    expect(again.mcpCatalog).toBeNull();
    expect(again.mcpSearching).toBe(true);
  });

  it("keeps the answer across a repaint of the server list", () => {
    // A search that took 25 seconds to answer is not thrown away because some other server started
    // while it was in flight. The two frames describe different things.
    const state = play([
      mcpHello(),
      ev("mcp.catalog", catalogFrame()),
      ev("mcp.servers", mcpSurface({ applied: "live" })),
    ]);
    expect(deriveMcp(state)?.catalog?.hits).toHaveLength(1);
  });

  it("carries the four counts through to the panel untouched", () => {
    // The page does not re-count, re-filter or re-sort a registry answer: the backend already
    // dropped the entries this build cannot start, and a second opinion here would be a second
    // authority over what may run.
    const state = play([mcpHello(), ev("mcp.catalog", catalogFrame({ seen: 100, distinct: 10, dropped: 90, shown: 10 }))]);
    const panel = deriveMcp(state);
    expect(panel?.catalog).toMatchObject({ seen: 100, distinct: 10, dropped: 90, shown: 10 });
    expect(panel?.catalog?.hits[0].args).toEqual(["-y", "@cyanheads/sqlite-mcp@0.0.6"]);
  });

  it("holds the answer with the moment this page received it", () => {
    // The frame's own `age_s` is the backend's cache. It says nothing about how long this window has
    // been sitting on the result, which is why the receipt time rides along rather than being
    // inferred from it.
    const state = reducer(online, {
      type: "event",
      event: ev("mcp.catalog", catalogFrame()),
      at: 1_730_000_090_000,
    });
    expect(state.mcpCatalog?.at).toBe(1_730_000_090_000);
  });

  it("drops the answer and the in-flight flag on any reconnect", () => {
    // Never replayed, so this page has no way to learn whether the servers it listed are still the
    // ones the registry would list — and a lookup asked for over the socket that just closed will
    // never answer. Both are dropped whether or not the process restarted.
    const held = play([mcpHello(), ev("mcp.catalog", catalogFrame())]);
    expect(held.mcpCatalog).not.toBeNull();

    const reconnected = reducer(held, { type: "event", event: mcpHello("0.1.0"), at: 9_000 });
    expect(reconnected.mcpCatalog).toBeNull();
    expect(reconnected.mcpSearching).toBe(false);

    const waiting = reducer(online, { type: "mcpSearchRequested" });
    const backUp = reducer(waiting, { type: "event", event: mcpHello("0.2.0"), at: 9_000 });
    expect(backUp.mcpSearching).toBe(false);
  });
});

// ── the update answer (ADR-088) ──────────────────────────────────────────────
//
// One click asks whether a row has a newer release than it runs. The answer is a frame, and the
// state's whole job here is to keep that answer attached to the row it was written about — and to
// stop claiming a row is being worked on the moment its answer arrives.

describe("the update answer on a tool-server row", () => {
  function updateFrame(over: Partial<McpUpdate> = {}): McpUpdate {
    return {
      name: "filesystem",
      package: "mcp-server-filesystem==2025.01.15",
      latest: "2025.04.10",
      outcome: "updated",
      detail:
        "mcp-server-filesystem 2025.01.15 → 2025.04.10 in mcp_servers.toml, " +
        "and the server was restarted on it",
      applied: "live",
      index: "pypi",
      took_ms: 412.5,
      ...over,
    };
  }

  it("marks which row was asked, and clears it on the frame", () => {
    const clicked = reducer(online, { type: "mcpUpdateRequested", name: "filesystem" });
    expect(clicked.mcpUpdating).toBe("filesystem");
    expect(clicked.mcpUpdate).toBeNull();

    const answered = reducer(clicked, {
      type: "event",
      event: ev("mcp.update", updateFrame()),
      at: 26_000,
    });
    expect(answered.mcpUpdating).toBe("");
    expect(answered.mcpUpdate?.outcome).toBe("updated");

    // Every outcome is an answer, including the two that changed nothing: a row the backend refused
    // and an index that did not answer have both stopped being worked on.
    for (const outcome of ["current", "unchanged", "refused", "unavailable"] as const) {
      const other = reducer(clicked, {
        type: "event",
        event: ev("mcp.update", updateFrame({ outcome })),
        at: 27_000,
      });
      expect(other.mcpUpdating).toBe("");
      expect(other.mcpUpdate?.outcome).toBe(outcome);
    }
  });

  it("clears the in-flight flag only for the row the frame names", () => {
    // A second window pressing a second row would otherwise switch off this window's "working…" over
    // a request that is still running here — the one thing the flag exists to prevent.
    const waiting = reducer(online, { type: "mcpUpdateRequested", name: "playwright" });
    const someoneElse = reducer(waiting, {
      type: "event",
      event: ev("mcp.update", updateFrame({ name: "filesystem" })),
      at: 26_000,
    });
    expect(someoneElse.mcpUpdating).toBe("playwright");
    expect(someoneElse.mcpUpdate?.name).toBe("filesystem");

    const mine = reducer(someoneElse, {
      type: "event",
      event: ev("mcp.update", updateFrame({ name: "playwright" })),
      at: 27_000,
    });
    expect(mine.mcpUpdating).toBe("");
  });

  it("drops the previous answer the moment a new update is asked for", () => {
    // "Already newest" from before this press answers the question the row asked a minute ago, and an
    // index that has since gained a release would be reported as current.
    const held = reducer(online, {
      type: "event",
      event: ev("mcp.update", updateFrame({ outcome: "current" })),
      at: 5_000,
    });
    expect(held.mcpUpdate?.outcome).toBe("current");

    const again = reducer(held, { type: "mcpUpdateRequested", name: "filesystem" });
    expect(again.mcpUpdate).toBeNull();
    expect(again.mcpUpdating).toBe("filesystem");
  });

  it("keeps the answer across a repaint of the server list", () => {
    // The backend publishes the receipt and then repaints the list. Clearing on the repaint would
    // erase the sentence before it could be read, which is the same reason a refusal survives.
    const state = play([
      mcpHello(),
      ev("mcp.update", updateFrame()),
      ev("mcp.servers", mcpSurface({ applied: "live" })),
    ]);
    expect(deriveMcp(state)?.servers[0].update?.outcome).toBe("updated");
  });

  it("hands the answer to the row it names, and to no other row", () => {
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [serverDefinition("filesystem"), serverDefinition("playwright")],
        }),
      ),
      ev("mcp.update", updateFrame({ name: "playwright", outcome: "refused" })),
    ]);
    const panel = deriveMcp(state);
    expect(panel?.servers[1].name).toBe("playwright");
    expect(panel?.servers[1].update?.outcome).toBe("refused");
    expect(panel?.servers[0].update).toBeNull();
  });

  it("passes `updatable` through to the row, and does not infer it", () => {
    // The page cannot tell a pinned package row from one whose command is an executable path, or this
    // app's own file from another tool's configuration. The backend says which rows it would act on.
    const state = play([
      mcpHello(
        "0.1.0",
        mcpSurface({
          servers: [
            serverDefinition("filesystem"),
            serverDefinition("path-row", { updatable: false }),
            serverDefinition("playwright", {
              source: "browser",
              editable: false,
              updatable: true,
            }),
            serverDefinition("remote", { source: "claude-user", editable: false, updatable: false }),
          ],
        }),
      ),
    ]);
    const panel = deriveMcp(state);
    expect(panel?.servers.map((entry) => [entry.name, entry.updatable])).toEqual([
      ["filesystem", true],
      ["path-row", false],
      ["playwright", true],
      ["remote", false],
    ]);
    // …and the browser row is updatable while being nothing of the sort editable, which is the pair a
    // guess from `editable` would get wrong.
    const browser = panel?.servers.find((entry) => entry.name === "playwright");
    expect(browser?.editable).toBe(false);
    expect(browser?.updatable).toBe(true);
  });

  it("holds the answer with the moment this page received it", () => {
    // The frame's `took_ms` is how long that request ran. It says nothing about how long the sentence
    // has been sitting here, which is why the receipt time rides along.
    const state = reducer(online, {
      type: "event",
      event: ev("mcp.update", updateFrame()),
      at: 1_730_000_090_000,
    });
    expect(state.mcpUpdate?.at).toBe(1_730_000_090_000);
    expect(state.mcpUpdate?.took_ms).toBe(412.5);
  });

  it("drops the answer and the flag on any reconnect", () => {
    // Never replayed, so a late window cannot know whether the version the receipt reports is still
    // the one the row runs — and an update asked for over the socket that just closed may have run in
    // a process that is gone, or may still be installing in one that is not.
    const held = play([mcpHello(), ev("mcp.update", updateFrame())]);
    expect(held.mcpUpdate).not.toBeNull();

    const reconnected = reducer(held, { type: "event", event: mcpHello("0.1.0"), at: 9_000 });
    expect(reconnected.mcpUpdate).toBeNull();
    expect(reconnected.mcpUpdating).toBe("");

    const waiting = reducer(online, { type: "mcpUpdateRequested", name: "filesystem" });
    const backUp = reducer(waiting, { type: "event", event: mcpHello("0.2.0"), at: 9_000 });
    expect(backUp.mcpUpdating).toBe("");
  });

  it("forgets the answer when the row says so, and changes nothing else", () => {
    const held = play([mcpHello(), ev("mcp.update", updateFrame())]);
    const cleared = reducer(held, { type: "clearMcpUpdate" });
    expect(cleared.mcpUpdate).toBeNull();
    // The list is the record, and it is untouched by forgetting a sentence about one click.
    expect(cleared.mcp).toEqual(held.mcp);
    expect(deriveMcp(cleared)?.servers[0].update).toBeNull();
  });
});

describe("the performance panel", () => {
  function perfSeries(over: Partial<PerfSeries> = {}): PerfSeries {
    return {
      decode_tok_s: [],
      prefill_tok_s: [],
      gpu_util: [],
      vram_used_gib: [],
      gpu_temp_c: [],
      gpu_power_w: [],
      cpu_pct: [],
      disk_read_mb_s: [],
      ram_used_gib: [],
      pcie_rx_mb_s: [],
      ...over,
    };
  }

  /** One reading, shaped like the payload measured off Strata 0.1.43 on 2026-10-17. */
  function perfStatus(over: Partial<PerfStatus> = {}): PerfStatus {
    return {
      reachable: true,
      model: "qwen3.8-flash-next-iq3_s",
      version: "0.1.43",
      gpu_name: "NVIDIA GeForce RTX 4090",
      engine_state: "generating",
      phase: "writing a tool call",
      generated: 1608,
      decode_tok_s: 119.6,
      prefill_tok_s: 3756.5,
      gpu_util: 99,
      gpu_temp_c: 42,
      gpu_power_w: 223.31,
      gpu_power_limit_w: 480,
      vram_used_gib: 23.55,
      vram_total_gib: 23.99,
      cpu_pct: 57.2,
      ram_used_gib: 110.19,
      ram_total_gib: 255.89,
      disk_read_mb_s: 2.78,
      disk_write_mb_s: 0.39,
      pcie_rx_mb_s: 10458.09,
      context_used: 154467,
      context_max: 262144,
      history: perfSeries({ gpu_util: [99, 99, null, 97], decode_tok_s: [100.2, 0, 111.7, 119.6] }),
      sample_period_s: 1.004,
      window_s: 60.2,
      latency_ms: 9.3,
      ...over,
    };
  }

  function card(view: PerfView | null, key: string): PerfCard | undefined {
    return view?.cards.find((c) => c.key === key);
  }

  it("draws nothing before the first reading, and nothing from a backend that never polls", () => {
    // Null is this page saying it has no reading. A row of dashes would read as a machine at
    // rest, and a backend with no metrics poll at all would look exactly like one.
    const state = play([hello()]);
    expect(state.perf).toBeNull();
    expect(derivePerf(state)).toBeNull();
  });

  it("takes every number on the panel from one frame, under the wire's own names", () => {
    // Each of these is a field the fold could read under a slightly wrong name — and a wrong
    // name here is undefined forever, with no type error and nothing failing on screen.
    const view = derivePerf(play([hello(), ev("perf.status", perfStatus())]));
    expect(view).not.toBeNull();
    expect(view?.model).toBe("qwen3.8-flash-next-iq3_s");
    expect(view?.version).toBe("0.1.43");
    expect(view?.gpuName).toBe("NVIDIA GeForce RTX 4090");
    expect(view?.state).toBe("generating");
    expect(view?.generating).toBe(true);
    expect(view?.phase).toBe("writing a tool call");
    expect(card(view, "decode")?.value).toBe("119.6");
    expect(card(view, "decode")?.note).toBe("1608 tok");
    expect(card(view, "prefill")?.value).toBe("3757");
    expect(card(view, "gpu")?.value).toBe("99");
    expect(card(view, "vram")?.value).toBe("23.6");
    expect(card(view, "vram")?.note).toBe("of 24.0");
    expect(card(view, "temp")?.value).toBe("42");
    expect(card(view, "power")?.value).toBe("223");
    expect(card(view, "power")?.note).toBe("of 480");
    expect(card(view, "cpu")?.value).toBe("57");
    expect(card(view, "disk")?.value).toBe("2.8");
    expect(card(view, "disk")?.note).toBe("w 0.4");
    expect(card(view, "ram")?.value).toBe("110.2");
    expect(card(view, "pcie")?.value).toBe("10458");
    expect(view?.latencyMs).toBe(9.3);
  });

  it("replaces the whole reading rather than merging it into the one it follows", () => {
    // A half-old panel would put this minute's GPU load next to last minute's VRAM, and draw a
    // graph whose shape describes a period that never happened.
    const state = play([
      hello(),
      ev(
        "perf.status",
        perfStatus({ gpu_util: 99, vram_used_gib: 23.55, history: perfSeries({ gpu_util: [99, 99] }) })
      ),
      ev(
        "perf.status",
        perfStatus({ gpu_util: 5, vram_used_gib: undefined, history: perfSeries({ gpu_util: [5, 4] }) })
      ),
    ]);
    const view = derivePerf(state);
    expect(card(view, "gpu")?.value).toBe("5");
    expect(card(view, "vram")?.value).toBe("");
    expect(card(view, "gpu")?.series).toEqual([5, 4]);
  });

  it("refuses a reading that arrives behind the one already on screen", () => {
    const held = play([hello(), ev("perf.status", perfStatus({ gpu_util: 99 }))]);
    const stale: Event = {
      v: 1,
      seq: 1,
      ts: "2026-10-12T00:00:00.000Z",
      type: "perf.status",
      payload: perfStatus({ gpu_util: 3 }),
    };
    const after = reducer(held, { type: "event", event: stale, at: 5_000 });
    expect(card(derivePerf(after), "gpu")?.value).toBe("99");
  });

  it("drops the reading on reconnect, because a measurement belongs to the process that took it", () => {
    // The frame is replayed, so the freshest reading this page can hold is the one that follows
    // this hello. Keeping the old one would let a graph go on drawing after the machine it
    // describes went idle — the one failure a performance readout must not have.
    const held = play([hello(), ev("perf.status", perfStatus())]);
    expect(derivePerf(held)).not.toBeNull();
    expect(derivePerf(reducer(held, { type: "event", event: hello(), at: 5_000 }))).toBeNull();
  });

  it("shows the last run's rate when the engine is idle, and says it is the last run", () => {
    // Measured: an idle engine sends no rate at all, while its request log still holds the rate
    // of the request it finished. Either one alone is wrong — one is a blank panel, the other a
    // number about now that is not.
    const view = derivePerf(
      play([
        hello(),
        ev(
          "perf.status",
          perfStatus({ engine_state: "idle", decode_tok_s: undefined, last_decode_tok_s: 116.7 })
        ),
      ])
    );
    expect(card(view, "decode")?.value).toBe("116.7");
    expect(card(view, "decode")?.stale).toBe("last run");
    expect(view?.generating).toBe(false);
  });

  it("leaves a rate blank rather than inventing a zero for it", () => {
    const view = derivePerf(
      play([hello(), ev("perf.status", perfStatus({ decode_tok_s: undefined, prefill_tok_s: undefined }))])
    );
    expect(card(view, "decode")?.value).toBe("");
    expect(card(view, "decode")?.stale).toBe("");
    expect(card(view, "prefill")?.value).toBe("");
  });

  it("keeps a sample the engine did not take as a gap in the series", () => {
    // Measured: 6 of the last 8 prefill samples were null while the engine sat idle. Zeroing
    // them would draw a flat line at zero prefill — a measurement — instead of nothing to measure.
    const view = derivePerf(
      play([
        hello(),
        ev("perf.status", perfStatus({ history: perfSeries({ prefill_tok_s: [3756.5, null, null, 3102.4] }) })),
      ])
    );
    expect(card(view, "prefill")?.series).toEqual([3756.5, null, null, 3102.4]);
  });

  it("names the window only as precisely as the backend measured it", () => {
    // The engine never states how often it samples; the backend only has a period once it has
    // compared two reads of the ring buffer. Until then, a count is all this page may say.
    const measured = derivePerf(play([hello(), ev("perf.status", perfStatus({ window_s: 60.2 }))]));
    expect(measured?.windowLabel).toBe("4 samples · about 60 s");

    const unmeasured = derivePerf(play([hello(), ev("perf.status", perfStatus({ window_s: undefined }))]));
    expect(unmeasured?.windowLabel).toBe("4 samples");

    const empty = derivePerf(play([hello(), ev("perf.status", perfStatus({ history: perfSeries() }))]));
    expect(empty?.windowLabel).toBe("no samples");
  });

  it("works out how full the context is, and says when the count is from the last request", () => {
    const running = derivePerf(play([hello(), ev("perf.status", perfStatus())]));
    expect(running?.contextPct).toBe(58.9);
    expect(running?.contextStale).toBe("");

    // Measured: the engine counts tokens only while a request is running, so an idle reading
    // comes from the request log. That is a real number about the recent past, and it has to say
    // so — a fill bar quietly holding 35% after the conversation stopped is a number people act on.
    const idle = derivePerf(
      play([hello(), ev("perf.status", perfStatus({ engine_state: "idle", context_used: 91420 }))])
    );
    expect(idle?.contextPct).toBe(34.9);
    expect(idle?.contextStale).toBe("last request");

    const unknown = derivePerf(
      play([hello(), ev("perf.status", perfStatus({ engine_state: "idle", context_used: undefined }))])
    );
    expect(unknown?.contextPct).toBeNull();
    expect(unknown?.contextUsed).toBeNull();
  });

  it("reports an engine that stopped answering instead of keeping the last numbers up", () => {
    const view = derivePerf(
      play([
        hello(),
        ev("perf.status", perfStatus({ reachable: false, detail: "ConnectError", decode_tok_s: undefined })),
      ])
    );
    expect(view?.reachable).toBe(false);
    expect(view?.detail).toBe("ConnectError");
    expect(card(view, "decode")?.value).toBe("");
  });

  it("warns about a hot card only when the card is hot", () => {
    // Measured on this machine: 39-50 C idle, 42 C under generation. An amber that is always on
    // is an amber nobody reads.
    const cool = derivePerf(play([hello(), ev("perf.status", perfStatus({ gpu_temp_c: 42 }))]));
    expect(card(cool, "temp")?.tone).toBe("ok");
    const hot = derivePerf(play([hello(), ev("perf.status", perfStatus({ gpu_temp_c: 88 }))]));
    expect(card(hot, "temp")?.tone).toBe("warn");
  });

  // ---- engines that measure less than Strata does -------------------------------------------
  //
  // The frames below are shaped like what `ollama.py` and `anthropic.py` send, both written this
  // session: Ollama answers rates and a context count out of `/api/generate` and one `/api/ps`,
  // and an API provider answers for a machine on someone else's hardware. The point of these tests
  // is the claim the panel makes, not the arithmetic: a GPU temperature for a request that crossed
  // the internet is a number about nothing, and a wall of dashes reads as "broken" rather than as
  // "this engine was never asked".

  it("draws every card when the frame does not say what the engine measures", () => {
    // A backend older than the field. Silence is not a claim that the engine measures nothing,
    // and dropping nine cards off a Strata frame would be the panel inventing a limit.
    const view = derivePerf(play([hello(), ev("perf.status", perfStatus())]));
    expect(view?.groups).toBeNull();
    expect(view?.cards.map((c) => c.key)).toEqual([
      "decode",
      "prefill",
      "gpu",
      "vram",
      "temp",
      "power",
      "cpu",
      "disk",
      "ram",
      "pcie",
    ]);
    expect(view?.measuresLabel).toBe("");
    expect(card(view, "gpu")?.series).toEqual([99, 99, null, 97]);
  });

  it("draws only the groups an engine says it measures", () => {
    // The shape ollama.py sends after one request of ours, with no `size_vram` in `/api/ps`:
    // rates and a context count, and nothing about a GPU or a machine.
    const view = derivePerf(
      play([
        hello(),
        ev(
          "perf.status",
          perfStatus({
            provider: "ollama",
            capabilities: ["rates", "context"],
            measured_by: "engine",
            gpu_util: undefined,
            gpu_temp_c: undefined,
            gpu_power_w: undefined,
            vram_used_gib: undefined,
            cpu_pct: undefined,
            ram_used_gib: undefined,
            disk_read_mb_s: undefined,
            pcie_rx_mb_s: undefined,
            gpu_name: undefined,
          })
        ),
      ])
    );
    expect(view?.cards.map((c) => c.key)).toEqual(["decode", "prefill"]);
    expect(card(view, "cpu")).toBeUndefined();
    expect(card(view, "vram")).toBeUndefined();
    // The context bar is a claim about a window, and this engine named one.
    expect(view?.contextPct).toBe(58.9);
    expect(view?.measuresLabel).toBe(
      "ollama reports token rates and the context window; no GPU, machine readings and sampled history"
    );
  });

  it("keeps the GPU card only when the engine named the GPU group", () => {
    // `/api/ps` returning a `size_vram` is the one GPU figure this engine will give, and
    // ollama.py names "gpu" only then. The load, temperature and power cards come along with the
    // group — they are the same kind of thing, and the engine's answer is about the kind.
    const named = derivePerf(
      play([
        hello(),
        ev(
          "perf.status",
          perfStatus({
            provider: "ollama",
            capabilities: ["rates", "context", "gpu"],
            vram_used_gib: 8.2,
            gpu_util: undefined,
          })
        ),
      ])
    );
    expect(card(named, "vram")?.value).toBe("8.2");
    expect(named?.cards.map((c) => c.key)).toContain("gpu");
    expect(named?.measuresLabel).toContain("and the GPU; no machine readings and sampled history");
  });

  it("refuses to draw a sparkline for an engine that keeps no samples", () => {
    // A group can be measured without being sampled over time: Ollama answers one request per
    // poll and holds no ring buffer, so its rates are real and a line through them would be
    // invented. The numbers stay; the history and the window count go.
    const view = derivePerf(
      play([
        hello(),
        ev(
          "perf.status",
          perfStatus({
            provider: "ollama",
            capabilities: ["rates", "context"],
            history: perfSeries({ decode_tok_s: [100.2, 0, 111.7, 119.6] }),
            window_s: 60.2,
          })
        ),
      ])
    );
    expect(card(view, "decode")?.value).toBe("119.6");
    expect(card(view, "decode")?.series).toEqual([]);
    expect(view?.windowLabel).toBe("no samples");
  });

  it("says an API answers for a machine this app cannot see, instead of a wall of dashes", () => {
    // anthropic.py and openai.py send `capabilities: ()` before any request of ours has run:
    // reachable, and nothing measured. This is the case the panel used to answer with ten cards
    // of em dashes.
    const view = derivePerf(
      play([
        hello(),
        ev(
          "perf.status",
          perfStatus({
            provider: "anthropic",
            capabilities: [],
            measured_by: "maximus",
            model: "claude-sonnet-5-5",
            gpu_name: undefined,
            gpu_util: undefined,
            context_used: undefined,
            history: perfSeries(),
          })
        ),
      ])
    );
    expect(view?.reachable).toBe(true);
    expect(view?.cards).toEqual([]);
    expect(view?.measuresLabel).toBe(
      "anthropic reports no measurements of its own — an API answers for a machine this app cannot see"
    );
  });

  it("says who measured the numbers when it was not the engine", () => {
    // A rate from an API provider is tokens counted against this process's own clock. It is a
    // real rate and it is not the engine's, and the panel has to be able to tell those apart.
    const view = derivePerf(
      play([
        hello(),
        ev(
          "perf.status",
          perfStatus({
            provider: "openai",
            capabilities: ["rates", "context"],
            measured_by: "maximus",
          })
        ),
      ])
    );
    expect(view?.measuredBy).toBe("maximus");
    expect(view?.provider).toBe("openai");
    expect(view?.measuresLabel).toBe(
      "openai reports token rates and the context window; no GPU, machine readings and sampled " +
        "history — measured from the request this app made, not by the engine"
    );
  });
});

// --------------------------------------------------------------- scheduled jobs (M9)

const JOB_TURN = "t_job_1";

function jobDefinition(over: Partial<JobDefinition> = {}): JobDefinition {
  return {
    id: "job_1",
    name: "morning briefing",
    base_prompt: "what changed since yesterday?",
    recurring_prompt: "the usual, please",
    frequency: "day",
    every: 1,
    start_at: "2026-10-18T09:00",
    created_at: "2026-10-17T07:00:00.000Z",
    updated_at: "2026-10-17T07:00:00.000Z",
    enabled: true,
    next_run_at: "2026-10-18T07:00:00Z",
    runs_so_far: 0,
    sent_runs: 0,
    ...over,
  };
}

function jobRun(over: Partial<JobRun> = {}): JobRun {
  return {
    id: "run_1",
    job_id: "job_1",
    job_name: "morning briefing",
    started_at: "2026-10-17T07:00:00.000Z",
    finished_at: "2026-10-17T07:00:12.000Z",
    status: "completed",
    requested_by: "scheduler",
    prompt: "what changed since yesterday?",
    output: "three commits",
    error: "",
    scheduled_for: "2026-10-17T09:00",
    turn_id: JOB_TURN,
    model: "qwen3.8-flash-next-iq3_s",
    note: "",
    truncated: false,
    ...over,
  };
}

function jobSurface(over: Partial<JobSurface> = {}): JobSurface {
  return {
    jobs: [jobDefinition()],
    runs: [],
    counts: { jobs: 1, enabled: 1, runs: 0, failed: 0 },
    enabled: true,
    idle_only: true,
    catch_up: true,
    truncated: false,
    ...over,
  };
}

/** The frames of one scheduled run: the turn it took, streamed like any other answer. */
function jobTurn(...chunks: string[]): Event[] {
  return [
    ev("turn.started", { role: "user", text: "the usual, please", job_id: "job_1" }, JOB_TURN),
    ev("status.phase", { phase: "thinking", elapsed_s: 0.4 }, JOB_TURN),
    ...chunks.map((text) => ev("token.delta", { text }, JOB_TURN)),
    ev("turn.completed", { finish_reason: "stop", completion_tokens: 4, duration_s: 1.1 }, JOB_TURN),
  ];
}

describe("a scheduled job's turn", () => {
  it("keeps it out of the conversation on screen", () => {
    const state = play([hello(), ...jobTurn("three commits")]);

    // The prompt and the answer belong to the run row. Painting them here would put a machine's
    // schedule in the middle of what a person was saying — and would show an exchange the
    // assistant has no memory of taking part in, because the backend keeps job turns out of the
    // history it sends the model.
    expect(state.messages).toEqual([]);
    expect(state.activeTurnId).toBeNull();
    expect(state.phase).toBeNull();
    expect(state.failure).toBeNull();
    expect(isBusy(state)).toBe(false);
    expect(state.jobStream?.text).toBe("three commits");
  });

  it("does not let a run set the composer's phase", () => {
    // The composer's "thinking" describes the answer the person on screen is waiting for. A run
    // the clock started has its own row, and a page that dimmed the composer for it would be
    // saying someone is waiting when nobody is.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "the usual", job_id: "job_1" }, JOB_TURN),
      ev("status.phase", { phase: "thinking", elapsed_s: 0.4 }, JOB_TURN),
      ev("status.phase", { phase: "writing", elapsed_s: 1.2 }, JOB_TURN),
    ]);
    expect(state.phase).toBeNull();
  });

  it("files a failed run in its row rather than as a failure of this page", () => {
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "the usual", job_id: "job_1" }, JOB_TURN),
      ev(
        "turn.failed",
        { code: "provider_unreachable", message: "the engine is not answering" },
        JOB_TURN,
      ),
    ]);
    expect(state.failure).toBeNull();
    expect(state.messages).toEqual([]);
  });

  it("routes the streamed answer to the run in flight, and then lets it go", () => {
    const running = play([
      hello(),
      ev(
        "jobs.state",
        jobSurface({
          runs: [jobRun({ status: "running", finished_at: undefined, output: "" })],
          running_run_id: "run_1",
          counts: { jobs: 1, enabled: 1, runs: 1, failed: 0 },
        }),
      ),
      ...jobTurn("three commits"),
    ]);
    expect(deriveJobs(running)?.stream?.text).toBe("three commits");

    // The row the backend wrote is what stays: the live text is a live-only frame, and holding it
    // up after the row arrived would be a second, weaker copy of the same answer.
    const closed = reducer(running, {
      type: "event",
      at: 2_000,
      event: ev(
        "jobs.state",
        jobSurface({
          runs: [jobRun({ output: "three commits, one reverted" })],
          counts: { jobs: 1, enabled: 1, runs: 1, failed: 0 },
        }),
      ),
    });
    expect(deriveJobs(closed)?.stream).toBeNull();
    expect(deriveJobs(closed)?.runs[0].output).toBe("three commits, one reverted");
  });

  it("cuts a runaway live answer and says it was cut", () => {
    // The backend's own cap (`[jobs].max_output_chars`) is what the finished row carries; this is
    // a guard against a provider that streams without stopping, so it sits above that cap.
    const state = play([hello(), ...jobTurn("x".repeat(12_001))]);
    expect(state.jobStream?.text).toHaveLength(12_000);
    expect(state.jobStream?.truncated).toBe(true);
  });
});

describe("the jobs surface", () => {
  it("tells a build with no job clock from a clock with nothing written yet", () => {
    // Three different sentences, and a panel that conflates any two of them says "nothing to do"
    // when the truth is "this build cannot do it" or "config is holding it back".
    expect(deriveJobs(play([hello()]))).toBeNull();

    const armed = deriveJobs(
      play([
        hello(),
        ev(
          "jobs.state",
          jobSurface({ jobs: [], counts: { jobs: 0, enabled: 0, runs: 0, failed: 0 } }),
        ),
      ]),
    );
    expect(armed?.state).toBe("idle");
    expect(armed?.jobs).toEqual([]);

    const off = deriveJobs(play([hello(), ev("jobs.state", jobSurface({ enabled: false }))]));
    expect(off?.state).toBe("off");
    expect(off?.enabled).toBe(false);
  });

  it("paints the schedule a fresh window was handed, without being asked", () => {
    const state = play([
      ev("session.hello", {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: ["chat.stream", "jobs"],
        model: "qwen3.8-flash-next-iq3_s",
        max_context: 262_144,
        settings: [],
        jobs: jobSurface({
          counts: { jobs: 1, enabled: 1, runs: 2, failed: 1 },
          runs: [
            jobRun(),
            jobRun({ id: "run_0", status: "failed", error: "the engine is not answering" }),
          ],
        }),
      }),
    ]);
    const view = deriveJobs(state);
    expect(view?.state).toBe("scheduled");
    expect(view?.counts).toEqual({ jobs: 1, enabled: 1, runs: 2, failed: 1 });
    // The next run is the backend's own answer, in UTC, carried through untouched.
    expect(view?.nextRunAt).toBe("2026-10-18T07:00:00Z");
    expect(view?.runs[1].error).toBe("the engine is not answering");
  });

  it("replaces the whole surface on every frame instead of merging it", () => {
    const state = play([
      hello(),
      ev(
        "jobs.state",
        jobSurface({ runs: [jobRun()], counts: { jobs: 1, enabled: 1, runs: 1, failed: 0 } }),
      ),
      ev(
        "jobs.state",
        jobSurface({ jobs: [], runs: [], counts: { jobs: 0, enabled: 0, runs: 0, failed: 0 } }),
      ),
    ]);
    const view = deriveJobs(state);
    expect(view?.jobs).toEqual([]);
    expect(view?.runs).toEqual([]);
    expect(view?.counts.runs).toBe(0);
  });

  it("says which run is in flight, and which one the panel may stop", () => {
    const state = play([
      hello(),
      ev(
        "jobs.state",
        jobSurface({
          runs: [jobRun({ status: "running", finished_at: undefined, output: "" })],
          running_run_id: "run_1",
          counts: { jobs: 1, enabled: 1, runs: 1, failed: 0 },
        }),
      ),
    ]);
    const view = deriveJobs(state);
    expect(view?.state).toBe("running");
    expect(view?.runningRun?.id).toBe("run_1");
  });

  it("carries a refusal back to the panel that caused it", () => {
    const state = play([hello(), ev("jobs.state", jobSurface({ problem: "no job with id 'job_gone'" }))]);
    expect(deriveJobs(state)?.problem).toBe("no job with id 'job_gone'");
  });
});

// --------------------------------------------------------------- skills (M10)

function skillDefinition(over: Partial<SkillDefinition> = {}): SkillDefinition {
  return {
    id: "review-the-diff",
    name: "Review the diff before answering",
    prompt: "When asked about a change, read the diff first and quote the lines you are talking about.",
    enabled: true,
    created_at: "2026-10-17T07:00:00.000Z",
    updated_at: "2026-10-17T07:00:00.000Z",
    source: "conversation",
    conversation_id: "conv_9",
    summary: "Read the diff before describing it.",
    // Provenance of a download (ADR-093). Empty here because this row was read out of a conversation.
    origin: "",
    upstream: "",
    hash: "",
    extra_files: 0,
    ...over,
  };
}

function skillProposalPayload(over: Partial<SkillProposal> = {}): SkillProposal {
  return {
    proposal_id: "prop_1",
    name: "Review the diff before answering",
    summary: "Read the diff before describing it.",
    prompt: "When asked about a change, read the diff first and quote the lines you are talking about.",
    conversation_id: "conv_9",
    model: "qwen3.8-flash-next-iq3_s",
    created_at: "2026-10-17T09:00:00.000Z",
    note: "read 14 messages, none dropped",
    ...over,
  };
}

/**
 * The hello of a build that has a skills layer — what reconnecting to the same process looks like.
 * A plain `hello()` here would be a reconnect to a *different* build, one where `[skills].enabled`
 * was false when it started, and the panel would have nothing to paint at all.
 */
function skillsHello(surface: SkillsSurface = skillsSurface(), backend_version = "0.1.0"): Event {
  return ev("session.hello", {
    backend_version,
    protocol: 1,
    capabilities: ["chat.stream", "skills"],
    model: "qwen3.8-flash-next-iq3_s",
    max_context: 262_144,
    settings: [],
    skills: surface,
  });
}

function skillsSurface(over: Partial<SkillsSurface> = {}): SkillsSurface {
  return {
    skills: [skillDefinition()],
    counts: { skills: 1, enabled: 1, from_conversation: 1, downloaded: 0, broken: 0 },
    enabled: true,
    max_context_chars: 4_000,
    injected: 1,
    omitted: 0,
    dir: "C:/Maximus/data/skills",
    problems: [],
    truncated: false,
    can_download: true,
    fetcher: "skills@1.7.4 (bundled) at C:/Maximus/dist/tools/node_modules/skills/bin/cli.mjs",
    ...over,
  };
}

function skillsSearchPayload(over: Partial<SkillsSearch> = {}): SkillsSearch {
  return {
    query: "azure",
    results: [
      {
        name: "azure-prepare",
        source: "microsoft/azure-skills",
        installs: 567_000,
        page: "https://skills.sh/microsoft/azure-skills/azure-prepare",
      },
    ],
    note: "",
    at: "2026-10-25T09:00:00.000Z",
    truncated: false,
    owner: "",
    ...over,
  };
}

describe("the skills surface", () => {
  it("keeps four different sentences apart", () => {
    // A panel that conflates any two of these tells someone their instructions are being followed
    // when the truth is "this build cannot do it", "config holds it back", or "you wrote nothing".
    expect(deriveSkills(play([hello()]))).toBeNull();

    const empty = deriveSkills(
      play([
        hello(),
        ev(
          "skills.state",
          skillsSurface({ skills: [], counts: { skills: 0, enabled: 0, from_conversation: 0, broken: 0 } }),
        ),
      ]),
    );
    expect(empty?.state).toBe("empty");
    expect(empty?.enabled).toBe(true);

    const off = deriveSkills(play([hello(), ev("skills.state", skillsSurface({ enabled: false }))]));
    expect(off?.state).toBe("off");

    const silent = deriveSkills(
      play([
        hello(),
        ev(
          "skills.state",
          skillsSurface({
            skills: [skillDefinition({ enabled: false })],
            counts: { skills: 1, enabled: 0, from_conversation: 1, broken: 0 },
          }),
        ),
      ]),
    );
    expect(silent?.state).toBe("silent");
    // "silent" is about the switches, not about the files: the skill is still listed, still readable.
    expect(silent?.skills).toHaveLength(1);

    expect(deriveSkills(play([hello(), ev("skills.state", skillsSurface())]))?.state).toBe("live");
  });

  it("paints the skills a fresh window was handed, without being asked", () => {
    const state = play([
      ev("session.hello", {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: ["chat.stream", "skills"],
        model: "qwen3.8-flash-next-iq3_s",
        max_context: 262_144,
        settings: [],
        skills: skillsSurface({
          counts: { skills: 3, enabled: 2, from_conversation: 1, broken: 1 },
          injected: 2,
          omitted: 1,
        }),
      }),
    ]);
    const view = deriveSkills(state);
    expect(view?.state).toBe("live");
    expect(view?.counts).toEqual({
      skills: 3,
      enabled: 2,
      from_conversation: 1,
      downloaded: 0,
      broken: 1,
    });
    // The budget and the cut counts ride along with the snapshot, because whether a switched-on skill
    // actually reached the model is a fact about this process's turn and not something to be guessed.
    expect(view?.maxContextChars).toBe(4_000);
    expect(view?.injected).toBe(2);
    expect(view?.omitted).toBe(1);
    expect(view?.dir).toBe("C:/Maximus/data/skills");
  });

  it("replaces the whole surface on every frame instead of merging it", () => {
    const state = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev(
        "skills.state",
        skillsSurface({ skills: [], counts: { skills: 0, enabled: 0, from_conversation: 0, broken: 0 } }),
      ),
    ]);
    expect(deriveSkills(state)?.skills).toEqual([]);
    expect(deriveSkills(state)?.counts.skills).toBe(0);
  });

  it("stops claiming a skills layer when a reconnect lands on a build that has none", () => {
    // `[skills].enabled` is restart-required, so this is what flipping it off and restarting looks
    // like from the window's side: the same socket, a new process, and no skills in the hello.
    const armed = play([hello(), ev("skills.state", skillsSurface())]);
    expect(deriveSkills(armed)?.state).toBe("live");
    expect(deriveSkills(play([hello(), ev("skills.state", skillsSurface()), hello()]))).toBeNull();
  });

  it("says which switched-on skill did not fit the block, without naming it", () => {
    // The store decides the cut, in its own order, and the panel has no business re-deriving that
    // order. What it can say truthfully is how many were left out — which is what this carries.
    const view = deriveSkills(
      play([
        hello(),
        ev(
          "skills.state",
          skillsSurface({
            skills: [skillDefinition(), skillDefinition({ id: "other", enabled: false })],
            counts: { skills: 2, enabled: 1, from_conversation: 2, broken: 0 },
            injected: 0,
            omitted: 1,
          }),
        ),
      ]),
    );
    expect(view?.state).toBe("live");
    expect(view?.omitted).toBe(1);
    expect(view?.injected).toBe(0);
  });

  it("counts from the backend's map and not from the rows it can see", () => {
    // The skill list is paginated. A count taken from `skills.length` would quietly drop off as the
    // directory grew past the page, and the panel's headline number would start lying.
    const view = deriveSkills(
      play([
        hello(),
        ev(
          "skills.state",
          skillsSurface({
            skills: [skillDefinition()],
            counts: { skills: 40, enabled: 30, from_conversation: 12, broken: 2 },
            truncated: true,
          }),
        ),
      ]),
    );
    expect(view?.counts.skills).toBe(40);
    expect(view?.truncated).toBe(true);
  });

  it("lists a file it could not read instead of dropping it", () => {
    const view = deriveSkills(
      play([
        hello(),
        ev(
          "skills.state",
          skillsSurface({
            skills: [],
            counts: { skills: 0, enabled: 0, from_conversation: 0, broken: 1 },
            problems: ["review-the-diff.json: no `id` field"],
          }),
        ),
      ]),
    );
    // An empty list next to a broken file is the sentence "the directory is not empty and this build
    // could not read it", which is not the sentence "there is nothing here".
    expect(view?.skills).toEqual([]);
    expect(view?.problems).toEqual(["review-the-diff.json: no `id` field"]);
    expect(view?.counts.broken).toBe(1);
  });

  it("carries a refusal back to the panel that caused it, naming the field", () => {
    const view = deriveSkills(
      play([
        hello(),
        ev("skills.state", skillsSurface()),
        // A reason the backend can still produce. It used to be "the prompt is too long", a sentence
        // nothing in this build says since ADR-094 removed the bound on stored instructions.
        ev("skills.rejected", {
          reason: "a skill name is at most 80 characters; this one is 91",
          fields: ["name"],
        }),
      ]),
    );
    expect(view?.notice).toEqual({
      reason: "a skill name is at most 80 characters; this one is 91",
      fields: ["name"],
    });
    // The surface is still correct — it is the *request* that failed — so the list stays where it was.
    expect(view?.skills).toHaveLength(1);
  });

  it("drops a dismissed refusal and nothing else", () => {
    const refused = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.rejected", { reason: "no skill with id 'gone'", fields: [] }),
    ]);
    expect(deriveSkills(refused)?.notice?.reason).toBe("no skill with id 'gone'");
    const dismissed = reducer(refused, { type: "clearSkillsNotice" });
    expect(deriveSkills(dismissed)?.notice).toBeNull();
    expect(deriveSkills(dismissed)?.skills).toHaveLength(1);
  });
});

describe("a skill proposal, and the confirmation step", () => {
  it("holds the proposal this window was asked to confirm, and saves nothing", () => {
    const state = play([hello(), ev("skills.state", skillsSurface()), ev("skills.proposal", skillProposalPayload())]);
    const view = deriveSkills(state);
    expect(view?.proposal?.proposal_id).toBe("prop_1");
    // The whole point of the frame: the text is here to be read before anything is written. The list
    // has not moved, because no file was created to produce this frame.
    expect(view?.skills.map((s) => s.id)).toEqual(["review-the-diff"]);
    expect(view?.counts.skills).toBe(1);
    // What the call actually read is part of the proposal, because a skill distilled from the tail of
    // a long conversation is a different claim from one distilled from all of it.
    expect(view?.proposal?.note).toBe("read 14 messages, none dropped");
  });

  it("keeps the proposal across a restart, and drops the refusal with it", () => {
    // Asymmetric on purpose. A proposal is this window's text, and confirming it is an ordinary
    // `skill.create` carrying those same bytes — a restart cannot make it stale. A refusal named
    // files as they were then, so after a restart the panel's own paint is the truth and the old
    // sentence goes. A different `backend_version` is how this page can tell the process changed;
    // a reconnect to the same one keeps both, since nothing about the files has been disproved.
    const state = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.proposal", skillProposalPayload()),
      ev("skills.rejected", { reason: "a skill with that name already exists", fields: ["name"] }),
      skillsHello(skillsSurface(), "0.2.0"),
    ]);
    const view = deriveSkills(state);
    expect(view?.proposal?.proposal_id).toBe("prop_1");
    expect(view?.notice).toBeNull();
  });

  it("keeps both across a reconnect to the same process", () => {
    // A socket that dropped and came back disproves nothing about the files, so neither the text being
    // confirmed nor the sentence explaining the last failure is thrown away. Only a *new process* —
    // which is what a different `backend_version` reports — makes the second one a stale claim.
    const state = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.proposal", skillProposalPayload()),
      ev("skills.rejected", { reason: "a skill with that name already exists", fields: ["name"] }),
      skillsHello(),
    ]);
    expect(deriveSkills(state)?.proposal?.proposal_id).toBe("prop_1");
    expect(deriveSkills(state)?.notice?.reason).toBe("a skill with that name already exists");
  });

  it("keeps the proposal across a repaint of the skill list", () => {
    // Another window creating a skill must not throw away the proposal this window is reading.
    const state = play([
      hello(),
      ev("skills.proposal", skillProposalPayload()),
      ev("skills.state", skillsSurface({ counts: { skills: 2, enabled: 2, from_conversation: 1, broken: 0 } })),
    ]);
    expect(deriveSkills(state)?.proposal?.proposal_id).toBe("prop_1");
    expect(deriveSkills(state)?.counts.skills).toBe(2);
  });

  it("drops the draft on the snapshot that answers the save, not on the click", () => {
    // The panel's own promise: "writes what is in these boxes as a skill, and only then drops the
    // proposal". The service publishes `skills.state` on a write that happened and stays silent on
    // one it refused, so the frame is the proof — and dropping the draft at the click would end the
    // wait on the click instead of on the answer.
    const asked = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.proposal", skillProposalPayload()),
    ]);
    const sent = reducer(asked, { type: "skillProposalSaveRequested" });
    expect(deriveSkills(sent)?.proposal?.proposal_id).toBe("prop_1");
    expect(deriveSkills(sent)?.savingProposal).toBe(true);

    const written = reducer(sent, {
      type: "event",
      event: ev("skills.state", skillsSurface({ counts: { skills: 2, enabled: 2, from_conversation: 2, broken: 0 } })),
      at: 1_000,
    });
    expect(deriveSkills(written)?.proposal).toBeNull();
    expect(deriveSkills(written)?.savingProposal).toBe(false);
    expect(deriveSkills(written)?.counts.skills).toBe(2);
  });

  it("ends the save wait on a reconnect, and keeps the draft it was waiting on", () => {
    // The press belonged to the socket that closed, and `skills.state` is a state frame the backend
    // never replays (server/bus.py STATE_TYPES), so no frame will ever confirm the save across the drop.
    // Leaving the flag set would grey the save button forever over a draft that is still on screen — and
    // the next unrelated snapshot would then read as proof the write landed and delete the text the
    // person typed. The draft itself stays (see the proposal's own note): a reconnect disproves nothing
    // about the bytes being confirmed.
    const asked = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.proposal", skillProposalPayload()),
    ]);
    const sent = reducer(asked, { type: "skillProposalSaveRequested" });
    expect(deriveSkills(sent)?.savingProposal).toBe(true);

    const reconnected = reducer(sent, { type: "event", event: skillsHello(), at: 1_000 });
    expect(deriveSkills(reconnected)?.savingProposal).toBe(false);
    expect(deriveSkills(reconnected)?.proposal?.proposal_id).toBe("prop_1");

    // And a snapshot that does not list the drafted skill is not proof the save landed.
    const unrelated = reducer(reconnected, {
      type: "event",
      event: ev(
        "skills.state",
        skillsSurface({ skills: [skillDefinition({ id: "other", name: "Quote the failing test" })] }),
      ),
      at: 2_000,
    });
    expect(deriveSkills(unrelated)?.proposal?.proposal_id).toBe("prop_1");
  });

  it("does not read an unrelated snapshot as proof the save landed", () => {
    // The frame does not say which command caused it, so a repaint from another window's create — or any
    // list change that does not contain the drafted skill — must not be taken as this window's answer.
    // Nulling the draft on that would delete the text the person typed as if the write had landed. The
    // wait stays, because this snapshot is not the answer the save was waiting for.
    const asked = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.proposal", skillProposalPayload()),
    ]);
    const sent = reducer(asked, { type: "skillProposalSaveRequested" });
    const unrelated = reducer(sent, {
      type: "event",
      event: ev(
        "skills.state",
        skillsSurface({ skills: [skillDefinition({ id: "other", name: "Quote the failing test" })] }),
      ),
      at: 1_000,
    });
    expect(deriveSkills(unrelated)?.proposal?.proposal_id).toBe("prop_1");
    expect(deriveSkills(unrelated)?.savingProposal).toBe(true);
  });

  it("keeps the draft, and the edits in it, when the create is refused", () => {
    // A name already taken is the common refusal, and the fix is to retype the name. A draft that
    // vanished with the refusal would throw away the prompt the person had already corrected.
    const asked = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.proposal", skillProposalPayload()),
    ]);
    const sent = reducer(asked, { type: "skillProposalSaveRequested" });
    const refused = reducer(sent, {
      type: "event",
      event: ev("skills.rejected", {
        reason: "a skill with that name already exists",
        fields: ["name"],
      }),
      at: 1_000,
    });
    expect(deriveSkills(refused)?.proposal?.proposal_id).toBe("prop_1");
    expect(deriveSkills(refused)?.savingProposal).toBe(false);
    expect(deriveSkills(refused)?.notice?.reason).toBe("a skill with that name already exists");
  });

  it("replaces a proposal with the next one rather than stacking them", () => {
    const state = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.proposal", skillProposalPayload()),
      ev("skills.proposal", skillProposalPayload({ proposal_id: "prop_2", name: "Quote the failing test" })),
    ]);
    const view = deriveSkills(state);
    expect(view?.proposal?.proposal_id).toBe("prop_2");
    expect(view?.proposal?.name).toBe("Quote the failing test");
  });

  it("throws a proposal away locally, because there is nothing on the server to delete", () => {
    const state = play([hello(), ev("skills.state", skillsSurface()), ev("skills.proposal", skillProposalPayload())]);
    expect(deriveSkills(state)?.proposal).not.toBeNull();
    const discarded = reducer(state, { type: "clearSkillsProposal" });
    expect(deriveSkills(discarded)?.proposal).toBeNull();
    // And the surface is untouched: discarding was never an act on a file.
    expect(deriveSkills(discarded)?.skills).toHaveLength(1);
  });
});

describe("the skill index, and the download it makes possible (ADR-093)", () => {
  it("carries the fetcher and the downloaded count through to the panel", () => {
    // The panel draws the search box only when the surface says this machine can search, and prints the
    // sentence about *why* it cannot when it does not. Neither is something this file can work out.
    const view = deriveSkills(
      play([
        hello(),
        ev(
          "skills.state",
          skillsSurface({
            counts: { skills: 2, enabled: 1, from_conversation: 1, downloaded: 1, broken: 0 },
          }),
        ),
      ]),
    );
    expect(view?.counts.downloaded).toBe(1);
    expect(view?.canDownload).toBe(true);
    expect(view?.fetcher).toContain("skills@1.7.4");

    const bare = deriveSkills(
      play([
        hello(),
        ev("skills.state", skillsSurface({ can_download: false, fetcher: "no `skills` CLI found" })),
      ]),
    );
    expect(bare?.canDownload).toBe(false);
    expect(bare?.fetcher).toBe("no `skills` CLI found");
  });

  it("holds a search only for the window that asked, and ends the wait on the answer", () => {
    const asked = reducer(play([hello(), ev("skills.state", skillsSurface())]), {
      type: "skillsSearchRequested",
    });
    expect(deriveSkills(asked)?.searching).toBe(true);
    expect(deriveSkills(asked)?.search).toBeNull();

    const answered = reducer(asked, {
      type: "event",
      event: ev("skills.search", skillsSearchPayload()),
      at: 1_000,
    });
    const view = deriveSkills(answered);
    expect(view?.searching).toBe(false);
    expect(view?.search?.results[0].source).toBe("microsoft/azure-skills");
    expect(view?.search?.results[0].installs).toBe(567_000);
    expect(view?.search?.query).toBe("azure");
  });

  it("drops the previous page the moment a new search is asked for", () => {
    // Rows for another phrase are not a partial answer to this one, and a row still clickable in them
    // is a row the index may no longer list — an install clicked from a stale page clones something
    // nobody searched for.
    const withResults = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.search", skillsSearchPayload()),
    ]);
    expect(deriveSkills(withResults)?.search?.results.length).toBe(1);
    const asked = reducer(withResults, { type: "skillsSearchRequested" });
    expect(deriveSkills(asked)?.search).toBeNull();
    expect(deriveSkills(asked)?.searching).toBe(true);
  });

  it("forgets the results when the panel asks it to, and nothing else changes", () => {
    const withResults = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.search", skillsSearchPayload({ note: "the index named at most 20 skills" })),
    ]);
    const cleared = reducer(withResults, { type: "clearSkillsSearch" });
    expect(deriveSkills(cleared)?.search).toBeNull();
    // The list of this machine's skills is untouched — the results were never part of it.
    expect(deriveSkills(cleared)?.skills.length).toBe(1);
  });

  it("drops the results on a reconnect, because they are not replayed", () => {
    // A page of somebody else's index is not a fact this process can be asked again for, and an install
    // clicked from a page that survived a socket this window no longer has would clone something the
    // person never searched for on the new connection.
    const withResults = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.search", skillsSearchPayload()),
    ]);
    const reconnected = reducer(withResults, { type: "event", event: skillsHello(), at: 1_000 });
    expect(deriveSkills(reconnected)?.search).toBeNull();
    expect(deriveSkills(reconnected)?.searching).toBe(false);
  });

  it("names the install this page pressed, and stops naming it when the list repaints", () => {
    const asked = reducer(play([hello(), ev("skills.state", skillsSurface())]), {
      type: "skillInstallRequested",
      source: "microsoft/azure-skills",
      skill: "azure-prepare",
    });
    // The label is the result's own spelling of itself, which is what lets the row that was pressed say
    // it is working while its neighbours stay quiet.
    expect(deriveSkills(asked)?.fetching).toBe("microsoft/azure-skills@azure-prepare");
    expect(deriveSkills(asked)?.notice).toBeNull();

    const painted = reducer(asked, {
      type: "event",
      event: ev("skills.state", skillsSurface({ skills: [skillDefinition(), skillDefinition()] })),
      at: 1_000,
    });
    expect(deriveSkills(painted)?.fetching).toBeNull();
  });

  it("names the update by the row's id, and a refusal ends the wait too", () => {
    const asked = reducer(play([hello(), ev("skills.state", skillsSurface())]), {
      type: "skillUpdateRequested",
      skillId: "azure-prepare",
    });
    expect(deriveSkills(asked)?.fetching).toBe("azure-prepare");

    const refused = reducer(asked, {
      type: "event",
      event: ev("skills.rejected", { reason: "the text here is not the text that was fetched", fields: [] }),
      at: 1_000,
    });
    expect(deriveSkills(refused)?.fetching).toBeNull();
    expect(deriveSkills(refused)?.notice?.reason).toBe(
      "the text here is not the text that was fetched",
    );
  });

  it("keeps one download in flight per page, and a second press replaces the label", () => {
    // The backend refuses a second concurrent fetch rather than queueing one, so the page that lets two
    // presses through is only producing a refusal it could have prevented. The label moving is the
    // honest version of that: the last press is the one whose button says "fetching…".
    const first = reducer(play([hello(), ev("skills.state", skillsSurface())]), {
      type: "skillInstallRequested",
      source: "microsoft/azure-skills",
      skill: "azure-prepare",
    });
    const second = reducer(first, {
      type: "skillUpdateRequested",
      skillId: "review-the-diff",
    });
    expect(deriveSkills(second)?.fetching).toBe("review-the-diff");
  });

  it("stops claiming a download is running after a reconnect", () => {
    const asked = reducer(play([hello(), ev("skills.state", skillsSurface())]), {
      type: "skillUpdateRequested",
      skillId: "azure-prepare",
    });
    expect(deriveSkills(asked)?.fetching).toBe("azure-prepare");
    const reconnected = reducer(asked, { type: "event", event: skillsHello(), at: 1_000 });
    expect(deriveSkills(reconnected)?.fetching).toBeNull();
  });
});

describe("the wait for a distillation", () => {
  it("starts when this page asks, and ends on whichever answer arrives", () => {
    // There is no frame for "a distillation has begun" — the backend answers a `skill.distil` with a
    // proposal or a refusal and never announces that it started — so the wait is this page's own.
    const asked = reducer(play([hello(), ev("skills.state", skillsSurface())]), {
      type: "skillDistilRequested",
    });
    expect(deriveSkills(asked)?.distilling).toBe(true);

    const answered = reducer(asked, {
      type: "event",
      event: ev("skills.proposal", skillProposalPayload()),
      at: 1_000,
    });
    expect(deriveSkills(answered)?.distilling).toBe(false);

    const refused = reducer(asked, {
      type: "event",
      event: ev("skills.rejected", { reason: "an answer is being written", fields: [] }),
      at: 1_000,
    });
    expect(deriveSkills(refused)?.distilling).toBe(false);
    // Leaving the flag set on a refusal would disable the control forever after one failed click.
    expect(deriveSkills(refused)?.notice?.reason).toBe("an answer is being written");
  });

  it("drops the previous refusal the moment a new distillation is asked for", () => {
    // That sentence was about the last click. Leaving it up while a new call is in flight reads as
    // though the new one had already failed the same way.
    const refused = play([
      hello(),
      ev("skills.state", skillsSurface()),
      ev("skills.rejected", { reason: "this conversation has nothing in it", fields: [] }),
    ]);
    expect(deriveSkills(refused)?.notice?.reason).toBe("this conversation has nothing in it");
    const asked = reducer(refused, { type: "skillDistilRequested" });
    expect(deriveSkills(asked)?.notice).toBeNull();
    expect(deriveSkills(asked)?.distilling).toBe(true);
  });

  it("stops claiming a distillation is in flight after a reconnect", () => {
    // The other side may or may not still be running one, and this page cannot ask. Claiming it would
    // leave the control disabled forever on a build that has already answered; the backend's own
    // refusal of a concurrent call is the backstop, and it arrives as a sentence in the panel.
    const asked = reducer(play([hello(), ev("skills.state", skillsSurface())]), {
      type: "skillDistilRequested",
    });
    expect(deriveSkills(asked)?.distilling).toBe(true);
    const reconnected = reducer(asked, { type: "event", event: skillsHello(), at: 1_000 });
    expect(deriveSkills(reconnected)?.distilling).toBe(false);
  });
});

/**
 * What the About panel holds (ADR-071).
 *
 * The panel has no derivation of its own — the frame *is* the paint — so what is worth pinning here
 * is the two lifetimes: the panel's content is replaced whole on every read, and one click's outcome
 * is a separate field that a reopening forgets.
 */
function aboutState(over: Partial<AboutState> = {}): AboutState {
  return {
    version: "0.1.0",
    started_at: "2026-10-21T06:00:00+02:00",
    manifests: [
      { name: "backend", path: "D:/repo/backend/pyproject.toml", version: "0.1.0", problem: "" },
      { name: "shell (cargo)", path: "D:/repo/app/Cargo.toml", version: "0.1.0", problem: "" },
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
      counts: { python: 76, rust: 407, unread: 164 },
      review: [
        {
          name: "certifi",
          version: "2026.7.22",
          kind: "python",
          licence: "MPL-2.0",
          note: "required by `httpx`",
        },
      ],
      unread_reasons: { "not in the local registry cache": 155 },
      problem: "",
    },
    credits: [{ group: "people", who: "trx75", what: "set out what Maximus should be" }],
    ...over,
  };
}

describe("the about panel", () => {
  it("starts with nothing to show, because this page has not asked", () => {
    // The payload is not in `session.hello`, so a window that never opened the drawer never paid for
    // a licence walk. Null is the honest answer about this page, and the panel paints it as such.
    expect(initialState.about).toBeNull();
    expect(initialState.aboutReport).toBeNull();
    expect(play([hello()]).about).toBeNull();
  });

  it("keeps the whole frame it is handed", () => {
    const state = play([hello(), ev("about.state", aboutState())]);
    expect(state.about?.source.origin).toBe("git");
    expect(state.about?.manifests).toHaveLength(2);
    expect(state.about?.licences.counts["rust"]).toBe(407);
  });

  it("replaces the panel whole rather than merging two reads", () => {
    // The case the panel exists for: a rebuild under a window that stayed open. A merge would leave
    // the old `unread` count sitting beside the new `rust` count, and the panel would be describing a
    // component set that no build ever had.
    const before = play([hello(), ev("about.state", aboutState())]);
    const after = reducer(before, {
      type: "event",
      event: ev(
        "about.state",
        aboutState({
          licences: {
            path: "D:/bundle/THIRD-PARTY-NOTICES.md",
            generated_at: "2026-10-21T09:00:00+02:00",
            counts: { python: 58, rust: 242 },
            review: [],
            unread_reasons: {},
            problem: "",
          },
        }),
      ),
      at: 2_000,
    });
    expect(after.about?.licences.counts).toEqual({ python: 58, rust: 242 });
    expect(after.about?.licences.path).toBe("D:/bundle/THIRD-PARTY-NOTICES.md");
    // The two keys the first read had and the second does not, gone rather than carried over.
    expect(after.about?.licences.counts["unread"]).toBeUndefined();
    expect(after.about?.licences.review).toEqual([]);
  });

  it("keeps a report handover apart from the panel's own content", () => {
    // One is what this build is, the other is what one click did. Folding them would mean a click
    // could overwrite the version table, or that a refresh could hide a refusal.
    const state = reducer(play([hello(), ev("about.state", aboutState())]), {
      type: "event",
      event: ev("about.report", { handed: false, detail: "this build carries no THIRD-PARTY-NOTICES.md" }),
      at: 2_000,
    });
    expect(state.aboutReport?.handed).toBe(false);
    expect(state.about?.version).toBe("0.1.0");
  });

  it("forgets the last handover when the panel is opened again", () => {
    const clicked = reducer(play([hello(), ev("about.state", aboutState())]), {
      type: "event",
      event: ev("about.report", { handed: true, detail: "D:/repo/LICENSES.md" }),
      at: 2_000,
    });
    expect(clicked.aboutReport?.handed).toBe(true);
    expect(reducer(clicked, { type: "clearAboutReport" }).aboutReport).toBeNull();
    // And the panel's content survives, because it was re-read by the same open.
    expect(reducer(clicked, { type: "clearAboutReport" }).about?.version).toBe("0.1.0");
  });

  it("drops the panel's content on a reconnect, because the build it describes may be gone", () => {
    // `about.state` is a snapshot the backend never replays, and hello carries no `about` field, so a
    // reconnect leaves this page holding a read of a process it can no longer be sure is the one on the
    // socket. "running since" over a build that has been replaced is the same stale-surface defect the
    // hello drops `perf` and `history` for, and the panel re-asks when the drawer opens.
    const read = play([hello(), ev("about.state", aboutState())]);
    expect(read.about?.version).toBe("0.1.0");

    const reconnected = reducer(read, { type: "event", event: hello(), at: 5_000 });
    expect(reconnected.about).toBeNull();
  });
});

describe("the endpoint probe (ADR-076)", () => {
  it("starts with no measurement, because this page has asked for none", () => {
    expect(initialState.llmTest).toBeNull();
    expect(initialState.llmTesting).toBe(false);
  });

  it("records the ask, and drops the answer that ask is about to replace", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("llm.tested", { engine: "strata", reachable: true }),
      at: 1_000,
    });
    expect(probed.llmTest?.reachable).toBe(true);
    // The answer arrived, so the wait is over.
    expect(probed.llmTesting).toBe(false);

    const asked = reducer(probed, { type: "llmTestRequested" });
    expect(asked.llmTesting).toBe(true);
    expect(asked.llmTest).toBeNull();
  });

  it("keeps the frame whole, and spends the wait when the answer lands", () => {
    const asked = reducer(play([hello()]), { type: "llmTestRequested" });
    const frame = ev("llm.tested", {
      engine: "strata",
      base_url: "http://127.0.0.1:2054/v1",
      model: "qwen3-32b-q8",
      reachable: true,
      loaded: true,
      latency_ms: 41.2,
    });
    const state = reducer(asked, { type: "event", event: frame, at: 2_000 });
    expect(state.llmTesting).toBe(false);
    expect(state.llmTest).toEqual(frame.payload);
  });

  it("drops the answer when a row that chooses the endpoint moves", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("llm.tested", {
        engine: "strata",
        base_url: "http://127.0.0.1:2054/v1",
        reachable: true,
      }),
      at: 1_000,
    });
    const after = reducer(probed, {
      type: "event",
      event: ev(
        "settings.updated",
        { changed: { "llm.base_url": "http://127.0.0.1:9001/v1" }, persisted: true },
        undefined,
      ),
      at: 2_000,
    });
    expect(after.llmTest).toBeNull();
    // The notice itself survives: the change happened, and forgetting the measurement is a
    // separate sentence from reporting it.
    expect(after.settingsNotice?.changed).toEqual(["llm.base_url"]);
  });

  it("drops it when the row only waits for a restart, since the running endpoint is not the shown one", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("llm.tested", { engine: "strata", reachable: true }),
      at: 1_000,
    });
    const staged = reducer(probed, {
      type: "event",
      event: ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "llm.base_url": "http://elsewhere:11434/v1" },
        pending: { "llm.base_url": "http://elsewhere:11434/v1" },
      }),
      at: 2_000,
    });
    expect(staged.llmTest).toBeNull();
  });

  it("drops it when only a credential moved, though no value crossed the wire", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("llm.tested", { engine: "openai", reachable: true }),
      at: 1_000,
    });
    const keyed = reducer(probed, {
      type: "event",
      event: ev("settings.updated", { changed: {}, persisted: true, secrets: ["llm.api_key"] }),
      at: 2_000,
    });
    expect(keyed.llmTest).toBeNull();
  });

  it("keeps the answer across a change to a row the probe never touched", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("llm.tested", { engine: "strata", reachable: true }),
      at: 1_000,
    });
    const unrelated = reducer(probed, {
      type: "event",
      event: ev("settings.updated", {
        changed: { "voice.tts_base_url": "http://127.0.0.1:8080/v1" },
        persisted: true,
      }),
      at: 2_000,
    });
    expect(unrelated.llmTest?.reachable).toBe(true);
  });

  it("keeps it when an unrelated patch travels with someone else's staged row", () => {
    // `pending` is state and rides on every settings frame. Dropping on that would forget a
    // standing answer every time a second window staged an `llm.` row for the next launch.
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("llm.tested", { engine: "strata", reachable: true }),
      at: 1_000,
    });
    const other = reducer(probed, {
      type: "event",
      event: ev("settings.updated", {
        changed: { "logging.level": "debug" },
        persisted: true,
        pending: { "llm.base_url": "http://elsewhere:11434/v1" },
      }),
      at: 2_000,
    });
    expect(other.llmTest?.reachable).toBe(true);
  });

  it("drops both across a reconnect, since the probe belonged to the socket that closed", () => {
    const asked = reducer(play([hello()]), { type: "llmTestRequested" });
    const state = reducer(asked, { type: "event", event: hello("m2"), at: 3_000 });
    expect(state.llmTest).toBeNull();
    // The probe this page was waiting on belonged to the socket that closed; no frame for it
    // will ever arrive, so "probing…" must not stay lit over a connection that is back.
    expect(state.llmTesting).toBe(false);
  });
});

/**
 * The vector database probe (ADR-196).
 *
 * The settings panel's second `test connection` button, folded whole from the ADR-076 precedent:
 * the ask lands before the send, the frame is kept whole, and a measurement is dropped the
 * moment a `rag.` row moves — the address that was dialed is then not the address that is
 * configured. What the mirror must NOT do is merge the frame's greens: `reachable` with
 * `collection_missing` is a live container with nothing in it, and a fold that flattened the
 * two fields would send the person off to fix a running container.
 */
describe("the vector database probe (ADR-196)", () => {
  it("starts with no measurement, because this page has asked for none", () => {
    expect(initialState.ragTest).toBeNull();
    expect(initialState.ragTesting).toBe(false);
  });

  it("records the ask, and drops the answer that ask is about to replace", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("rag.tested", { reachable: true, address: "127.0.0.1:6333" }),
      at: 1_000,
    });
    expect(probed.ragTest?.reachable).toBe(true);
    expect(probed.ragTesting).toBe(false);

    const asked = reducer(probed, { type: "ragTestRequested" });
    expect(asked.ragTesting).toBe(true);
    expect(asked.ragTest).toBeNull();
  });

  it("keeps the frame whole, and spends the wait when the answer lands", () => {
    const asked = reducer(play([hello()]), { type: "ragTestRequested" });
    const frame = ev("rag.tested", {
      reachable: true,
      collection_missing: false,
      enabled: false,
      address: "127.0.0.1:6333",
      version: "1.12.4",
      collection: "maximus_documents",
      points: 137,
      latency_ms: 18.4,
      detail: "collection 'maximus_documents' on Qdrant 1.12.4 at 127.0.0.1:6333: 137 points",
    });
    const state = reducer(asked, { type: "event", event: frame, at: 2_000 });
    expect(state.ragTesting).toBe(false);
    expect(state.ragTest).toEqual(frame.payload);
  });

  it("spends the wait only for a fault naming this press", () => {
    // The `WAIT_ENDED_BY_FAULT` law, restated so the table entry for this command is a claim
    // and not a blanket: a fault naming another command leaves this wait standing.
    const fault = (s: MaximusState, command: string) =>
      reducer(s, {
        type: "event",
        event: ev("command.failed", { command, reason: "the handler raised" }),
        at: 2_000,
      });
    const asked = reducer(play([hello()]), { type: "ragTestRequested" });
    expect(fault(asked, "rag.test").ragTesting).toBe(false);
    expect(fault(asked, "llm.test").ragTesting).toBe(true);
  });

  it("drops the answer when a row that chooses the address moves", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("rag.tested", { reachable: true, address: "127.0.0.1:6333" }),
      at: 1_000,
    });
    const after = reducer(probed, {
      type: "event",
      event: ev(
        "settings.updated",
        { changed: { "rag.qdrant_port": 6334 }, persisted: true },
        undefined,
      ),
      at: 2_000,
    });
    expect(after.ragTest).toBeNull();
    // The notice survives: forgetting the measurement is a separate sentence from reporting
    // the change that made it stale.
    expect(after.settingsNotice?.changed).toEqual(["rag.qdrant_port"]);
  });

  it("drops it when the switch only waits for a restart, since the running configuration is not the shown one", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("rag.tested", { reachable: true, enabled: true }),
      at: 1_000,
    });
    const staged = reducer(probed, {
      type: "event",
      event: ev("settings.updated", {
        changed: {},
        persisted: true,
        staged: { "rag.enabled": false },
        pending: { "rag.enabled": false },
      }),
      at: 2_000,
    });
    expect(staged.ragTest).toBeNull();
  });

  it("drops it when only the database credential moved, though no value crossed the wire", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("rag.tested", { reachable: true }),
      at: 1_000,
    });
    const keyed = reducer(probed, {
      type: "event",
      event: ev("settings.updated", { changed: {}, persisted: true, secrets: ["rag.api_key"] }),
      at: 2_000,
    });
    expect(keyed.ragTest).toBeNull();
  });

  it("keeps the answer across a change to a row the probe never touched", () => {
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("rag.tested", { reachable: true }),
      at: 1_000,
    });
    const unrelated = reducer(probed, {
      type: "event",
      event: ev("settings.updated", {
        changed: { "voice.tts_base_url": "http://127.0.0.1:8080/v1" },
        persisted: true,
      }),
      at: 2_000,
    });
    expect(unrelated.ragTest?.reachable).toBe(true);
  });

  it("keeps it when an unrelated patch travels with someone else's staged row", () => {
    // `pending` is state and rides on every settings frame — and `rag.` rows are staged by
    // design, restart-required. Dropping on `pending` alone would forget a standing answer
    // every time a second window staged a `rag.` row for the next launch.
    const probed = reducer(play([hello()]), {
      type: "event",
      event: ev("rag.tested", { reachable: true }),
      at: 1_000,
    });
    const other = reducer(probed, {
      type: "event",
      event: ev("settings.updated", {
        changed: { "logging.level": "debug" },
        persisted: true,
        pending: { "rag.qdrant_port": 6334 },
      }),
      at: 2_000,
    });
    expect(other.ragTest?.reachable).toBe(true);
  });

  it("drops both across a reconnect, since the probe belonged to the socket that closed", () => {
    const asked = reducer(play([hello()]), { type: "ragTestRequested" });
    const state = reducer(asked, { type: "event", event: hello("m2"), at: 3_000 });
    expect(state.ragTest).toBeNull();
    // Same reasoning as the endpoint probe: a fresh socket does not know whether the answer
    // crossed or died with the old one, and "probing…" must not stay lit over a back channel.
    expect(state.ragTesting).toBe(false);
  });

  it("holds the green-with-missing-collection answer whole — the fold must not merge its greens", () => {
    const state = reducer(play([hello()]), {
      type: "event",
      event: ev("rag.tested", {
        reachable: true,
        collection_missing: true,
        address: "127.0.0.1:6333",
        version: "1.12.4",
      }),
      at: 1_000,
    });
    expect(state.ragTest?.reachable).toBe(true);
    expect(state.ragTest?.collection_missing).toBe(true);
  });
});

/**
 * The conversation list.
 *
 * What the fold is trusted with here is one thing: the surface is replaced whole, every time. A
 * delete repaints the list, and a merged list — the deleted row still sitting there because the new
 * frame said nothing about it — would be a panel offering to delete a conversation that is already
 * gone, which is the one thing this drawer must not do.
 */
function historyRow(over: Partial<HistoryConversation> = {}): HistoryConversation {
  return {
    id: "c_0123456789abcdef",
    created_at: "2026-10-20T09:14:02+00:00",
    updated_at: "2026-10-20T09:31:44+00:00",
    messages: 4,
    snippet: "how long does the overnight pass take",
    attachments: 0,
    episodes: 0,
    active: false,
    ...over,
  };
}

function historySurface(over: Partial<HistorySurface> = {}): HistorySurface {
  return {
    conversations: [historyRow()],
    total: 1,
    limit: 50,
    offset: 0,
    exports_dir: "C:/Maximus/data/exports",
    notice: "",
    problem: "",
    ...over,
  };
}

describe("the conversation history surface", () => {
  it("starts with nothing, because this page has not asked and no hello carries it", () => {
    // The only surface in this list with neither half of the usual pair: not in `session.hello`, and
    // not replayed by the bus. Null is a fact about this page, and the panel paints it as "asking".
    expect(initialState.history).toBeNull();
    expect(play([hello()]).history).toBeNull();
  });

  it("keeps the page it is handed, including the directory an export would write to", () => {
    const state = play([
      hello(),
      ev("history.state", historySurface({ total: 25, conversations: [historyRow(), historyRow({ id: "c_ffffffffffffffff" })] })),
    ]);
    expect(state.history?.conversations).toHaveLength(2);
    expect(state.history?.total).toBe(25);
    expect(state.history?.exports_dir).toBe("C:/Maximus/data/exports");
    expect(state.history?.conversations[1].id).toBe("c_ffffffffffffffff");
  });

  it("replaces the list whole, so a delete cannot leave its row behind", () => {
    const before = play([
      hello(),
      ev("history.state", historySurface({ total: 2, conversations: [historyRow(), historyRow({ id: "c_ffffffffffffffff" })] })),
    ]);
    const after = reducer(before, {
      type: "event",
      event: ev("history.state", historySurface({ notice: "deleted 4 messages and 1 attached file" })),
      at: 2_000,
    });
    expect(after.history?.conversations).toHaveLength(1);
    expect(after.history?.total).toBe(1);
    // The sentence about what went rides on the same frame as the list it describes, so the two
    // cannot be seen out of step with each other.
    expect(after.history?.notice).toBe("deleted 4 messages and 1 attached file");
    expect(before.history?.notice).toBe("");
  });

  it("keeps the page a person was reading across a repaint", () => {
    // The mutation commands echo `limit` and `offset`, and the fold keeps what it is given: someone
    // on the third page of a long list who deletes a row should still be on the third page.
    const state = play([hello(), ev("history.state", historySurface({ total: 120, limit: 50, offset: 100 }))]);
    expect(state.history?.offset).toBe(100);
    expect(state.history?.limit).toBe(50);
  });

  it("drops the list across a reconnect, because nothing on the new socket has vouched for it", () => {
    // The bus never buffers this frame and no hello carries it, so a list kept over a reconnect is a
    // list of what this machine had kept *before* the link dropped — possibly across a delete made by
    // another window, or by the overnight pass. The panel goes back to "asking", and the window asks
    // again if the drawer was open.
    const shown = play([hello(), ev("history.state", historySurface())]);
    expect(shown.history?.conversations).toHaveLength(1);
    expect(reducer(shown, { type: "event", event: hello("m2"), at: 3_000 }).history).toBeNull();
  });
});

/**
 * The security journal surface (ADR-194).
 *
 * The fold is trusted with one thing here, and it is the same one thing the history section above
 * is trusted with: the surface is replaced whole and dropped on a reconnect. What differs is the
 * cost of getting it wrong. A stale history list paints rows that are gone; a stale security surface
 * paints a grant another window has since revoked — over the one panel whose whole job is naming
 * which doors stand open. That is why these four pins exist, and why the last of them is the one
 * this section is really about.
 */
function securityGrant(over: Partial<SecurityGrantEvent> = {}): SecurityGrantEvent {
  return {
    id: 1,
    event: "granted",
    tool: "windows-mcp/Run",
    effect: "destructive",
    created_at: "2026-11-15T08:12:40+00:00",
    ...over,
  };
}

function securityCall(over: Partial<SecurityGatedCall> = {}): SecurityGatedCall {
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

function securityStop(over: Partial<SecurityRepeatStop> = {}): SecurityRepeatStop {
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

function securitySurface(over: Partial<SecuritySurface> = {}): SecuritySurface {
  return {
    events: [securityGrant()],
    events_total: 1,
    calls: [securityCall()],
    calls_total: 1,
    repeats: [securityStop()],
    repeats_total: 1,
    limit: 50,
    offset: 0,
    since: "2026-10-16T08:00:00+00:00",
    problem: "",
    ...over,
  };
}

describe("the security journal surface (ADR-194)", () => {
  it("starts with nothing, because this page has not asked and no hello carries it", () => {
    // The same posture as the history list — not in `session.hello`, never replayed — and the
    // silence is the point: the journal grows for the life of the machine, and a hello that carried
    // it would hand every connection a permission picture it never asked for.
    expect(initialState.security).toBeNull();
    expect(play([hello()]).security).toBeNull();
  });

  it("keeps the page it is handed: both journals, and the horizon the read actually used", () => {
    const state = play([
      hello(),
      ev(
        "security.state",
        securitySurface({
          events: [securityGrant(), securityGrant({ id: 2, event: "revoked", tool: "windows-mcp/WriteFile" })],
          events_total: 2,
          calls: [securityCall(), securityCall({ id: 8, approval: "", tool: "windows-mcp/ReadFile" })],
          calls_total: 2,
          repeats: [
            securityStop(),
            securityStop({ id: 4, tool: "windows-mcp/Click", args_summary: "x=1, y=2", repeats: 5 }),
          ],
          repeats_total: 2,
        }),
      ),
    ]);
    expect(state.security?.events).toHaveLength(2);
    expect(state.security?.events[1].event).toBe("revoked");
    expect(state.security?.calls).toHaveLength(2);
    expect(state.security?.calls[1].approval).toBe("");
    // ADR-200's fourth list rides the whole-page law like the others — the fold keeps what the
    // frame sent, and the panel paints the refusal count from the frame, not from its own count.
    expect(state.security?.repeats).toHaveLength(2);
    expect(state.security?.repeats[1].repeats).toBe(5);
    expect(state.security?.repeats_total).toBe(2);
    // The horizon is the setting's, not the wire's — what arrives is the stamp the read applied, and
    // the panel prints that rather than deriving "30 days ago" from this window's own clock.
    expect(state.security?.since).toBe("2026-10-16T08:00:00+00:00");
  });

  it("replaces the page whole, so a revoke made in another window cannot be left behind", () => {
    const before = play([
      hello(),
      ev("security.state", securitySurface({ events: [securityGrant(), securityGrant({ id: 2 })], events_total: 2 })),
    ]);
    const after = reducer(before, {
      type: "event",
      event: ev("security.state", securitySurface({ events: [], events_total: 0, calls: [], calls_total: 0 })),
      at: 2_000,
    });
    expect(after.security?.events).toHaveLength(0);
    expect(after.security?.events_total).toBe(0);
  });

  it("drops the surface on a reconnect, because nothing on the new socket vouches for it", () => {
    // THE pin of this section, and the reason the frame is in STATE_TYPES at all: a journal kept
    // across a dropped socket may span the minutes in which another window revoked a grant, and a
    // panel that shows it is claiming a door is open on the strength of a frame it can no longer
    // vouch for. The drawer re-asks when it is open; until then, null is the honest paint.
    const shown = play([hello(), ev("security.state", securitySurface())]);
    expect(shown.security?.events).toHaveLength(1);
    expect(reducer(shown, { type: "event", event: hello("m2"), at: 3_000 }).security).toBeNull();
  });
});

describe("the pictures an answer's own text points at (ADR-099)", () => {
  const png: ToolImage = { mime: "image/png", data: "aGVsbG8=", size_bytes: 6 };
  const refused = "`id_rsa` is outside the working directory, so it is not shown";

  /** A turn streaming on this window, stopped just before its terminal frame. */
  function opened(): Event[] {
    return [
      ev("session.hello", {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: ["chat.stream"],
        model: "m",
        max_context: 100,
        settings: [],
      }),
      ev("turn.started", { role: "user", text: "draw it" }, TURN),
      ev("token.delta", { text: "![chart](chart.png)" }, TURN),
    ];
  }

  function answerOf(state: MaximusState) {
    return state.messages.find((m) => m.role === "assistant" && m.turnId === TURN);
  }

  it("paints the pictures a stored row carries, and the sentences about the rest", () => {
    // Read off the disk again on this very load: the log holds what the model said, so a chart that is
    // gone the day the conversation is reopened arrives as a sentence and not as a stale copy.
    const log: EventPayloads["conversation.transcript"] = {
      conversation_id: "c_first",
      truncated: false,
      messages: [
        {
          role: "assistant",
          text: "![chart](chart.png)",
          state: "complete",
          turn_id: "t_1",
          created_at: "2026-10-11T09:00:02.000Z",
          images: [png],
          picture_problems: [refused],
        },
      ],
    };
    const [row] = play([hello(), ev("conversation.transcript", log)]).messages;
    expect(row.images).toEqual([png]);
    expect(row.pictureProblems).toEqual([refused]);
  });

  it("leaves both fields off a row that carried neither, rather than inventing empty ones", () => {
    const log: EventPayloads["conversation.transcript"] = {
      conversation_id: "c_first",
      truncated: false,
      messages: [
        {
          role: "assistant",
          text: "no pictures here",
          state: "complete",
          turn_id: "t_1",
          created_at: "2026-10-11T09:00:02.000Z",
        },
      ],
    };
    const [row] = play([hello(), ev("conversation.transcript", log)]).messages;
    expect(row.images).toBeUndefined();
    expect(row.pictureProblems).toBeUndefined();
  });

  it("puts the pictures on the answer the frame that closed the turn brings", () => {
    // The chart is on screen while the answer is, not only after a reconnect: this is the frame that
    // closes the turn the person is watching.
    const state = play([
      ...opened(),
      ev("turn.completed", { finish_reason: "stop", images: [png], picture_problems: [refused] }, TURN),
    ]);
    expect(answerOf(state)?.images).toEqual([png]);
    expect(answerOf(state)?.pictureProblems).toEqual([refused]);
  });

  it("brings them for a turn that was stopped, not only for one that finished", () => {
    // The backend re-derives the same pictures from the stored text whatever the row's state, so a
    // cancelled frame that dropped them would show a chart after a restart that was never there while
    // the person was watching the turn it belonged to.
    const state = play([...opened(), ev("turn.cancelled", { cancelled_by: "user", images: [png] }, TURN)]);
    expect(answerOf(state)?.outcome).toBe("cancelled");
    expect(answerOf(state)?.images).toEqual([png]);
  });

  it("brings them for a turn that failed", () => {
    const state = play([
      ...opened(),
      ev("turn.failed", { code: "timeout", message: "no answer", picture_problems: [refused] }, TURN),
    ]);
    expect(answerOf(state)?.pictureProblems).toEqual([refused]);
  });

  it("keeps the pictures already painted when a later frame closes the same turn without any", () => {
    // A reconnect can hand this window a terminal frame for a turn whose pictures it already has.
    // Ignoring a duplicate is better than blanking a chart that is on screen.
    const shown = play([...opened(), ev("turn.completed", { finish_reason: "stop", images: [png] }, TURN)]);
    const again = reducer(shown, {
      type: "event",
      event: ev("turn.completed", { finish_reason: "stop" }, TURN),
      at: 4_000,
    });
    expect(answerOf(again)?.images).toEqual([png]);
  });
});

// A delegated worker is a program this build starts in a directory the model is never told about
// (ADR-028), so the only place anyone can read that directory is the surface the process published
// when it started. The four states this must not collapse: no worker layer at all, a worker that
// was resolved and is answering, one that was resolved and has not answered, and one the
// configuration asked for and this build refused to start.

function workerStatus(over: Partial<DelegationStatus> = {}): DelegationStatus {
  return {
    available: true,
    enabled: true,
    entry: "worker",
    armed: true,
    connected: true,
    cwd: "D:\\work\\scratch",
    timeout_s: 300,
    max_output_chars: 8_000,
    max_per_turn: 2,
    inference: "external",
    problems: [],
    ...over,
  };
}

function workerHello(worker: DelegationStatus | null = workerStatus(), launchId = "run-1"): Event {
  return ev("session.hello", {
    backend_version: "0.1.0",
    protocol: 1,
    capabilities: ["chat.stream", "settings", "delegation"],
    model: "m",
    max_context: 100,
    settings: [],
    launch_id: launchId,
    delegation: worker ?? undefined,
  });
}

describe("the delegated worker surface (ADR-028)", () => {
  it("seeds the surface from hello, renaming every field the wire spells in snake_case", () => {
    // The same trap `deriveVoice`'s `default_device` bug fell into: `timeoutS` read off a payload
    // that spells it `timeout_s` is `undefined` forever, with no type error and nothing failing.
    const worker = deriveDelegation(play([workerHello()]));
    expect(worker?.armed).toBe(true);
    expect(worker?.connected).toBe(true);
    expect(worker?.cwd).toContain("scratch");
    expect(worker?.timeoutS).toBe(300);
    expect(worker?.maxOutputChars).toBe(8_000);
    expect(worker?.maxPerTurn).toBe(2);
    expect(worker?.inference).toBe("external");
  });

  it("keeps “no worker layer” and “a worker this build refused to start” apart", () => {
    // Null means the section was off when the process started, and the panel draws no worker line
    // at all. A surface with `armed: false` means a person wrote the config and this build said no,
    // which is a sentence with a reason attached — and the reason has to survive to the window.
    const none = play([workerHello(null)]);
    expect(none.delegation).toBeNull();
    expect(deriveDelegation(none)).toBeNull();

    const refused = play([
      workerHello(
        workerStatus({
          available: false,
          armed: false,
          connected: false,
          problems: [
            "[delegation].working_directory cannot be used: D:\\work\\scratch does not exist",
          ],
        }),
      ),
    ]);
    const worker = deriveDelegation(refused);
    expect(worker).not.toBeNull();
    expect(worker?.armed).toBe(false);
    expect(worker?.problems[0]).toContain("working_directory");
    // The directory that was asked for is still reported: a refusal naming it is actionable in a
    // way "it did not start" is not.
    expect(worker?.cwd).toContain("scratch");
  });

  it("re-reads the surface from a new process, because arming is decided at startup", () => {
    // `delegation.enabled` is restart-required — no settings patch starts a worker — so a snapshot
    // carried over from a process that has since exited would describe a spawn this process never
    // resolved. The hello is the only answer, and a reconnect re-reads it.
    const armed = play([workerHello(workerStatus(), "run-1")]);
    expect(deriveDelegation(armed)?.armed).toBe(true);

    const gone = reducer(armed, { type: "event", event: workerHello(null, "run-2"), at: 5_000 });
    expect(gone.delegation).toBeNull();

    const refused = reducer(armed, {
      type: "event",
      event: workerHello(
        workerStatus({ available: false, armed: false, connected: false }),
        "run-3",
      ),
      at: 6_000,
    });
    expect(deriveDelegation(refused)?.armed).toBe(false);
  });
});

// ------------------------------------------------------------------- documents (ADR-162)

function docSource(over: Partial<DocumentsSourceSummary> = {}): DocumentsSourceSummary {
  return {
    root: "D:/Documents",
    added_at: "2026-11-08T18:00:00.000Z",
    indexed: 3,
    failed: 0,
    skipped: 1,
    chunks: 12,
    ...over,
  };
}

function docSurface(over: Partial<DocumentsSurface> = {}): DocumentsSurface {
  return {
    sources: [docSource()],
    running_root: "",
    stopping: false,
    enabled: true,
    extra_present: true,
    collection: "maximus_documents",
    database: "",
    schedule: "",
    schedule_enabled: false,
    idle_only: true,
    catch_up: true,
    ...over,
  };
}

describe("the documents surface", () => {
  it("tells a build with no documents layer from one that is switched off", () => {
    // The hello carries the surface only when `documents_capability` said present; a missing key
    // (not a null one — `session.hello` drops nulls) is the absent case, and the panel draws a
    // different sentence for it than for `enabled: false`.
    expect(deriveDocuments(play([hello()]))).toBeNull();
    const off = deriveDocuments(
      play([hello(), ev("documents.state", docSurface({ enabled: false, sources: [] }))]),
    );
    expect(off?.state).toBe("off");
    expect(off?.enabled).toBe(false);
    // Walking outranks everything: a root holding the slot is the live fact even if the layer
    // was read as unarmed by the same frame.
    const walking = deriveDocuments(
      play([
        hello(),
        ev(
          "documents.state",
          docSurface({ running_root: "D:/Documents", enabled: false }),
        ),
      ]),
    );
    expect(walking?.state).toBe("walking");
    expect(walking?.runningRoot).toBe("D:/Documents");
  });

  it("seeds the surface from a hello that carries one, so a fresh window opens painted", () => {
    const state = play([
      ev("session.hello", {
        backend_version: "0.1.0",
        protocol: 1,
        capabilities: ["chat.stream", "documents"],
        model: "m",
        max_context: 100,
        settings: [],
        documents: docSurface({ points_count: 42 }),
      }),
    ]);
    const view = deriveDocuments(state);
    expect(view?.state).toBe("idle");
    expect(view?.pointsCount).toBe(42);
    // `points_count` absent on the frame is not zero — nobody counted yet.
    const unasked = deriveDocuments(play([hello(), ev("documents.state", docSurface())]));
    expect(unasked?.pointsCount).toBeNull();
  });

  it("replaces the whole surface on every state frame instead of merging it", () => {
    const state = play([
      hello(),
      ev("documents.state", docSurface({ sources: [docSource(), docSource({ root: "D:/Other" })] })),
      ev("documents.state", docSurface({ sources: [] })),
    ]);
    expect(deriveDocuments(state)?.sources).toEqual([]);
    expect(deriveDocuments(state)?.state).toBe("empty");
  });

  it("folds the night clock's six fields, and absent instants stay null, never painted times", () => {
    // The six ride the same surface as everything else (ADR-165): the scheduler stamps them
    // through the service's augment hook, so there is one frame and one fold, not a second
    // stream the reducer has to join.
    const armed = deriveDocuments(
      play([
        hello(),
        ev(
          "documents.state",
          docSurface({
            schedule: "02:00",
            schedule_enabled: true,
            idle_only: false,
            catch_up: false,
            next_run_at: "2026-11-10T02:00:00+00:00",
            last_run_at: "2026-11-09T02:00:03+00:00",
          }),
        ),
      ]),
    );
    expect(armed?.schedule).toBe("02:00");
    expect(armed?.scheduleEnabled).toBe(true);
    expect(armed?.idleOnly).toBe(false);
    expect(armed?.catchUp).toBe(false);
    expect(armed?.nextRunAt).toBe("2026-11-10T02:00:00+00:00");
    expect(armed?.lastRunAt).toBe("2026-11-09T02:00:03+00:00");
    // The unstamped defaults are the shipped posture: an hour set is not a default, armed is
    // not a default, and a planned instant nobody planned is null — not 0, not a guess.
    const plain = deriveDocuments(play([hello(), ev("documents.state", docSurface())]));
    expect(plain?.schedule).toBe("");
    expect(plain?.scheduleEnabled).toBe(false);
    expect(plain?.idleOnly).toBe(true);
    expect(plain?.catchUp).toBe(true);
    expect(plain?.nextRunAt).toBeNull();
    expect(plain?.lastRunAt).toBeNull();
    // Whole-surface replace carries them too: an abandoned hour disappears with the frame,
    // it does not linger from the previous one.
    const moved = deriveDocuments(
      play([
        hello(),
        ev("documents.state", docSurface({ schedule: "02:00", next_run_at: "x" })),
        ev("documents.state", docSurface({ schedule: "04:30", schedule_enabled: true })),
      ]),
    );
    expect(moved?.schedule).toBe("04:30");
    expect(moved?.nextRunAt).toBeNull();
  });

  it("replaces the file page with each files frame, and drops it on a new hello", () => {
    const page: DocumentsFiles = {
      root: "D:/Documents",
      files: [
        {
          path: "D:/Documents/note.txt",
          status: "indexed",
          chunks: 3,
          error: "",
          size: 100,
          indexed_at: "2026-11-08T18:00:00.000Z",
        },
      ],
      truncated: false,
      counts: { indexed: 1 },
    };
    // The fold hands `files` only on top of a surface — a page for a layer this build never
    // announced has nowhere to be drawn, and the raw slot keeps it for the moment a surface
    // frame does arrive.
    const state = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.files", page),
    ]);
    expect(deriveDocuments(state)?.files?.files[0].path).toBe("D:/Documents/note.txt");
    // A second page for another root replaces the first — two lists side by side would be two
    // roots one panel claims to be showing.
    const second = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.files", page),
      ev("documents.files", { ...page, root: "D:/Other", files: [] }),
    ]);
    expect(deriveDocuments(second)?.files?.root).toBe("D:/Other");
    // The page is not replayed and not kept across a process boundary.
    const reHello = reducer(state, { type: "event", event: hello("m2", []), at: 2_000 });
    expect(reHello.documentsFiles).toBeNull();
  });

  it("retires a file page whose root left the roster — the removed folder's list goes too (ADR-167)", () => {
    // The person's own clicking found the defect: remove a folder and the file list below it
    // kept painting that folder's rows, because no frame ever took the page away. The next
    // `documents.state` — which the removal itself publishes — is the moment the roster says
    // the root is gone, and the fold takes the page with it.
    const page: DocumentsFiles = {
      root: "D:/Gone",
      files: [
        {
          path: "D:/Gone/note.txt",
          status: "indexed",
          chunks: 1,
          error: "",
          size: 10,
          indexed_at: "2026-11-08T18:00:00.000Z",
        },
      ],
      truncated: false,
      counts: { indexed: 1 },
    };
    const live = play([
      hello(),
      ev(
        "documents.state",
        docSurface({ sources: [docSource(), docSource({ root: "D:/Gone" })] }),
      ),
      ev("documents.files", page),
      // The roster after the removal: D:/Gone is not in it anymore.
      ev("documents.state", docSurface({ sources: [docSource()] })),
    ]);
    expect(live.documentsFiles).toBeNull();
    expect(deriveDocuments(live)?.files).toBeNull();
    // And the page for a root the roster STILL carries rides through any number of repaints —
    // a walk publishing state must not blank the list the person is reading.
    const kept = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.files", { ...page, root: "D:/Documents" }),
      ev("documents.state", docSurface({ running_root: "D:/Documents" })),
      ev(
        "documents.state",
        docSurface({ sources: [docSource(), docSource({ root: "D:/Later" })] }),
      ),
    ]);
    expect(kept.documentsFiles?.root).toBe("D:/Documents");
  });

  it("a search page cannot be checked root-by-root, so any lost root takes it (ADR-167)", () => {
    const searchPage: DocumentsFiles = {
      root: "",
      query: "perrin",
      files: [
        {
          path: "D:/Valmont/Perrin/avis.pdf",
          status: "indexed",
          chunks: 2,
          error: "",
          size: 900,
          indexed_at: "2026-11-09T17:00:00.000Z",
        },
      ],
      truncated: false,
      counts: { indexed: 49, failed: 0, skipped: 6, chunks: 160 },
    };
    // A repaint that grows or shuffles the roster keeps the search — it still stands for the
    // question the needle asked.
    const grew = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.files", searchPage),
      ev(
        "documents.state",
        docSurface({ sources: [docSource(), docSource({ root: "D:/Another" })] }),
      ),
    ]);
    expect(grew.documentsFiles?.query).toBe("perrin");
    // But a roster that LOST a root cascaded file rows out from under the list — those rows
    // are now lies, and the fold drops the page instead of waiting for a press to prove it.
    const shrunk = play([
      hello(),
      ev(
        "documents.state",
        docSurface({ sources: [docSource(), docSource({ root: "D:/Another" })] }),
      ),
      ev("documents.files", searchPage),
      ev("documents.state", docSurface({ sources: [docSource()] })),
    ]);
    expect(shrunk.documentsFiles).toBeNull();
  });

  it("the shown folder's `files` press hiding the page is this window forgetting — no frame (ADR-168)", () => {
    // The ask, verbatim: click `files` again and the button goes back to `files` and the display
    // is clean of the list. The fold above already proved the page has no server-side keeper —
    // never replayed, never carried in `documents.state` (162) — so hiding it is the local law of
    // `clearAboutReport` and `clearMcpNotice`: this page forgetting IS the whole action, and a
    // wire command for it would imply a backend truth there is none of to change.
    const page: DocumentsFiles = {
      root: "D:/Documents",
      files: [
        {
          path: "D:/Documents/note.txt",
          status: "indexed",
          chunks: 2,
          error: "",
          size: 90,
          indexed_at: "2026-11-08T18:00:00.000Z",
        },
      ],
      truncated: false,
      counts: { indexed: 14, failed: 2, skipped: 1 },
    };
    const shown = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.files", page),
    ]);
    expect(shown.documentsFiles?.root).toBe("D:/Documents");
    const hidden = reducer(shown, { type: "clearDocumentsFiles" });
    expect(hidden.documentsFiles).toBeNull();
    expect(deriveDocuments(hidden)?.files).toBeNull();
    // Forgetting the page moves nothing else: the roster, the posture, the walk's live line all
    // stay exactly where the frames left them.
    expect(deriveDocuments(hidden)?.sources[0].root).toBe("D:/Documents");
    expect(hidden.documents?.running_root).toBe("");
    // Clearing with no page open is not an event and not an error — it changes nothing.
    const empty = play([hello(), ev("documents.state", docSurface())]);
    const stillEmpty = reducer(empty, { type: "clearDocumentsFiles" });
    expect(stillEmpty.documentsFiles).toBeNull();
    expect(stillEmpty.documents?.sources.length).toBe(1);
  });

  it("replaces the corpus map with each map frame, and drops it on a new hello (ADR-170)", () => {
    // The tenth drawer's page: shaped like `documents.files` for the same reasons — never replayed,
    // never seeded at hello — so the fold laws are the file page's laws restated, pinned again here
    // rather than assumed to carry over.
    // ADR-174: `layout` and `searched` are frame facts the wire carries even for a plain
    // unsearched pca map (the pydantic defaults are non-null, so they always ride), and the
    // fake frames wear them for the same reason the real ones do.
    const first: DocumentsMap = {
      nodes: [
        {
          path: "D:/Documents/note.txt",
          root: "D:/Documents",
          x: 0,
          y: 0,
          z: 1,
          chunks: 2,
          size: 50,
          status: "indexed",
          // ADR-176: the wire requires a distance on every node — a fake frame omitting it
          // is a frame the backend would never answer, which is why tsc reddened this line.
          distance: 0.12,
          // ADR-180: the community id is required the same way; -1 is the noise (no galaxy
          // claimed it). Same reason, reddened the same way.
          community: -1,
          neighbours: [],
        },
      ],
      points: 5,
      truncated: false,
      layout: "pca",
      searched: "",
    };
    // A null map is "not asked for yet", never "the corpus is empty": a window that never opened
    // the drawer holds null, and the panel's asking posture is driven by exactly that null.
    const unasked = play([hello(), ev("documents.state", docSurface())]);
    expect(unasked.documentsMap).toBeNull();
    expect(deriveDocuments(unasked)?.map).toBeNull();
    const state = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.map", first),
    ]);
    expect(deriveDocuments(state)?.map?.nodes[0].path).toBe("D:/Documents/note.txt");
    // REPLACED, never merged: two clouds in one drawer would be one panel claiming two scrolls at
    // once, and a stale truncated flag would promise a cut that the fresh frame already refuted.
    const grown = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.map", { ...first, points: 611, truncated: true }),
      ev("documents.map", {
        nodes: [
          first.nodes[0],
          { ...first.nodes[0], path: "D:/Documents/deep/other.md", chunks: 9 },
        ],
        points: 12,
        truncated: false,
        // ADR-174's receipts differ from the first frame on purpose: the fold law is
        // whole-frame replacement, so the SECOND frame's layout and keywords must be what
        // survives. A field-merge bug would leave the first frame's "pca" or its empty
        // `searched` living inside a frame that answered otherwise.
        layout: "tsne",
        searched: "lane keeping",
      }),
    ]);
    expect(deriveDocuments(grown)?.map?.points).toBe(12);
    expect(deriveDocuments(grown)?.map?.layout).toBe("tsne");
    expect(deriveDocuments(grown)?.map?.searched).toBe("lane keeping");
    expect(deriveDocuments(grown)?.map?.truncated).toBe(false);
    expect(deriveDocuments(grown)?.map?.nodes.length).toBe(2);
    // The map is not replayed and not kept across a process boundary — a collection that moved
    // while the window was down must not be drawn from a geometry that no longer describes it.
    const reHello = reducer(state, { type: "event", event: hello("m2", []), at: 2_000 });
    // The raw slot is the law; the second hello announces no documents surface at all, so
    // `deriveDocuments` hands a null VIEW and the view half of that null was already pinned above
    // at `unasked` (a surface with a null map). Same shape the file-page test keeps at :7019.
    expect(reHello.documentsMap).toBeNull();
  });

  it("drops a documents.map frame that claims a filter the last ask did not stand on (E4 epoch guard)", () => {
    // (E4, 2026-11-12 audit) Every documents.map task is spawned whole so the socket keeps
    // reading during the scroll, which means a slow answer to an OLD ask can land after the
    // fresh answer to the newest one: close a searched drawer and reopen it and the reopen asks
    // PLAIN (169/173: the drawer forgets its words and its cap), the plain frame paints 522
    // points, and then the late searched frame repaints a filter the reopened screen never
    // asked for. The frame carries no ask id, so the guard is the fold comparing the frame's
    // OWN receipts — 174/178's echo law is what makes this checkable at all — against the
    // parameters of the ask this page last sent. A frame whose claims contradict that ask
    // answers a press this screen is no longer standing on; it is dropped, screen unchanged.
    const plain: DocumentsMap = {
      nodes: [],
      points: 522,
      truncated: false,
      layout: "pca",
      searched: "",
    };
    const searched = (over: Partial<DocumentsMap>): DocumentsMap => ({
      ...plain,
      points: 2,
      searched: "report",
      search_files: 250,
      search_best: 0.54,
      min_cosine: 0.54,
      search_kept: 2,
      ...over,
    });
    const send = (state: MaximusState, frame: DocumentsMap) =>
      reducer(state, { type: "event", event: ev("documents.map", frame), at: 1_000 });
    // The desk must carry a documents surface: `deriveDocuments` answers null for a build with
    // no documents layer, and an assertion through a null view reads `undefined` whatever the
    // fold did. Take 1 of this test folded on bare `online` and reddened for THAT reason rather
    // than the guard's — a fixture bug in my own instrument, kept as instrument fact;
    // `play([hello(), documents.state])` is this file's standing idiom for "a window that has
    // seen the documents panel exist" (the map tests above use it, e.g. `grown` at :7225).
    const desk = play([hello(), ev("documents.state", docSurface())]);
    const fold = (actions: ((s: MaximusState) => MaximusState)[]) =>
      actions.reduce((s, step) => step(s), desk);

    // The hazard, end to end: searched ask answered, drawer closed and reopened (plain ask),
    // plain frame lands, THEN the old searched answer arrives late — and must not repaint.
    const stale = fold([
      (s) => reducer(s, { type: "mapAsk", query: "report", minCosine: 0.54 }),
      (s) => send(s, searched({})),
      (s) => reducer(s, { type: "mapAsk", query: "", minCosine: null }),
      (s) => send(s, plain),
      (s) => send(s, searched({})), // the late one
    ]);
    expect(deriveDocuments(stale)?.map?.points).toBe(522);
    expect(deriveDocuments(stale)?.map?.searched).toBe("");

    // A frame whose claims MATCH the standing ask still paints — the guard answers staleness,
    // not the filter itself.
    const fresh = fold([
      (s) => reducer(s, { type: "mapAsk", query: "report", minCosine: 0.54 }),
      (s) => send(s, searched({})),
    ]);
    expect(deriveDocuments(fresh)?.map?.points).toBe(2);

    // A frame that names NO filter under an ask that carried one is the fallback posture
    // (174's echo-or-absence honesty — the ranking did not run, the screen says so); it is
    // kept, because dropping it would hide the very refusal posture the echo law exists to show.
    const fallback = fold([
      (s) => reducer(s, { type: "mapAsk", query: "report", minCosine: 0.54 }),
      (s) => send(s, plain),
    ]);
    expect(deriveDocuments(fallback)?.map?.points).toBe(522);

    // And a floor CLAIM with no floor in the standing ask is refused the same way: the standing
    // ask searched "report" with NO floor, the frame arrives claiming `min_cosine: 0.54` from
    // some earlier floored press, and nothing paints over the un-asked screen. The `searched`
    // half matching is not enough — every claim the frame makes has to answer the standing ask.
    const floored = fold([
      (s) => reducer(s, { type: "mapAsk", query: "report", minCosine: null }),
      (s) => send(s, searched({})),
    ]);
    expect(deriveDocuments(floored)?.map).toBeNull();
  });

  it("marks the map as rebuilding while this window's ask waits, and ends the wait with whichever answer arrives (ADR-193)", () => {
    // The person's ask, verbatim (2026-11-15): "in the map view i want a message while the
    // visualization is reconstructed (when changing view mode or after performing a keyword
    // search or a reset so the user know what's going on)". The panel carried a wait sentence
    // only in the `asking` posture, which exists only before the FIRST frame ever arrives
    // (MapPanel.tsx:351); every later press — search, reset, layout, cap, ask again — repaints
    // silently over the previous scene. The mark is this page's own bookkeeping on the
    // `skillsSearching` precedent: set by the `mapAsk` press (all six send sites ride it),
    // cleared by whichever answer arrives. `get_map` (rag/service.py:822-898) emits NO
    // in-flight frame, and none is invented here — the two endings are exactly the two this
    // test folds: an accepted `documents.map` frame, or the refusal `_refuse` publishes as a
    // `documents.progress` with `status: "failed"`.
    const plain: DocumentsMap = {
      nodes: [],
      points: 522,
      truncated: false,
      layout: "pca",
      searched: "",
    };
    const claimed = (over: Partial<DocumentsMap>): DocumentsMap => ({
      ...plain,
      points: 2,
      searched: "report",
      search_files: 250,
      search_best: 0.54,
      min_cosine: 0.54,
      search_kept: 2,
      ...over,
    });
    // (Instrument fact, kept where made: take 1 spelled this fixture's status as "walking"
    // and reddened on tsc — the wire's vocabulary is `started | file | finished | stopping |
    // stopped | failed` (protocol.ts), and ADR-162's comment above uses the word "boundary"
    // for exactly the `file` frame this control now wears.)
    const progress = (status: "failed" | "file", detail = ""): DocumentsProgress => ({
      root: "",
      status,
      path: "",
      seen: 0,
      indexed: 0,
      unchanged: 0,
      skipped: 0,
      chunks: 0,
      failures: 0,
      detail,
    });
    const send = (state: MaximusState, event: Event) =>
      reducer(state, { type: "event", event, at: 1_000 });
    const press = (s: MaximusState) =>
      reducer(s, { type: "mapAsk", query: "report", minCosine: 0.54 });
    const desk = play([hello(), ev("documents.state", docSurface())]);
    const fold = (steps: ((s: MaximusState) => MaximusState)[]) =>
      steps.reduce((s, step) => step(s), desk);

    // A window that has asked and is waiting: the press sets the mark beside the E4 ask
    // memory, and the panel's view carries it.
    const waiting = fold([press]);
    expect(waiting.documentsMapPending).toBe(true);
    expect(deriveDocuments(waiting)?.rebuilding).toBe(true);
    // And a window that never pressed carries it false — the panel must not lie about a
    // wait it never started.
    expect(desk.documentsMapPending).toBe(false);
    expect(deriveDocuments(desk)?.rebuilding).toBe(false);

    // The accepted frame ends the wait — the frame that paints is the answer, whatever
    // posture the panel shows with it.
    const answered = fold([press, (s) => send(s, ev("documents.map", claimed({})))]);
    expect(answered.documentsMapPending).toBe(false);
    expect(deriveDocuments(answered)?.rebuilding).toBe(false);

    // A refusal is an answer too: the map's refusals come through `_refuse` as a FAILED
    // `documents.progress` frame — the sentence the panel already knows to print — and the
    // wait must not outlive it, or the note would lie forever over a screen that is simply
    // staying as it was.
    const refused = fold([
      press,
      (s) =>
        send(
          s,
          ev(
            "documents.progress",
            progress("failed", "another walk is running — the map waits for a still collection"),
          ),
        ),
    ]);
    expect(refused.documentsMapPending).toBe(false);

    // But NOT by an ordinary boundary frame: a walk's per-file `file` progress says nothing
    // about this ask, and clearing here would take the note down mid-rebuild.
    const boundary = fold([press, (s) => send(s, ev("documents.progress", progress("file")))]);
    expect(boundary.documentsMapPending).toBe(true);

    // A frame the E4 guard DROPS answers some other press — the fold changes nothing, and
    // the wait for THIS window's ask keeps standing.
    const dropped = fold([press, (s) => send(s, ev("documents.map", claimed({ searched: "other" })))]);
    expect(dropped.documentsMap).toBeNull();
    expect(dropped.documentsMapPending).toBe(true);

    // The reconnect posture, same reasoning the ask memory already states at the hello block:
    // a fresh socket does not know whether the answer crossed or was lost.
    const reconnected = fold([press, (s) => reducer(s, { type: "event", event: hello("m2", []), at: 2_000 })]);
    expect(reconnected.documentsMapPending).toBe(false);

    // Last-resort law (`WAIT_ENDED_BY_FAULT`): a fault naming THIS command ends the wait —
    // a mark left set would survive only a reconnect — and a fault naming another command
    // leaves it standing, which is what makes the table a claim and not a blanket.
    const faulted = fold([
      press,
      (s) => send(s, ev("command.failed", { command: "documents.map", reason: "the frame raised" })),
    ]);
    expect(faulted.documentsMapPending).toBe(false);
    const otherFault = fold([
      press,
      (s) => send(s, ev("command.failed", { command: "job.run", reason: "the scheduler refused" })),
    ]);
    expect(otherFault.documentsMapPending).toBe(true);
  });

  it("holds the last folder pick as one inert slot — replaced, dropped by a new hello, and forgettable by this window alone (ADR-172)", () => {
    // The pick is page-shaped on the same two precedents: never seeded, never replayed — it answers
    // one press for one window, and a window that reconnects has no dialog of its own to attach a
    // remembered path to. And it is INERT: no fold of it writes anything; the add press stays the
    // only sender of `documents.add_source`.
    const first: DocumentsPicked = {
      root: "D:/test/Perrin",
      sentence: "picked D:/test/Perrin — the dialog adds nothing; press add this folder to stand it up",
    };
    const unasked = play([hello(), ev("documents.state", docSurface())]);
    expect(unasked.documentsPick).toBeNull();
    expect(deriveDocuments(unasked)?.pick).toBeNull();
    const state = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.pick_folder", first),
    ]);
    expect(deriveDocuments(state)?.pick?.root).toBe("D:/test/Perrin");
    // REPLACED, never merged: two pending picks in one panel would be one add button about to
    // write the folder nobody looked at last.
    const second = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.pick_folder", first),
      ev("documents.pick_folder", { root: "E:/Other", sentence: "picked E:/Other — the dialog adds nothing" }),
    ]);
    expect(second.documentsPick?.root).toBe("E:/Other");
    // A cancel is a pick frame with an empty root — answered, not refused, and the fold keeps it
    // exactly as shaped so the panel can tell the postures without counting frames.
    const cancelled = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.pick_folder", {
        root: "",
        sentence: "you closed the folder dialog without choosing — nothing was added",
      }),
    ]);
    expect(cancelled.documentsPick?.root).toBe("");
    // `clearDocumentsPick` is this window forgetting (the 168 law restated): no command goes with
    // it, because a pick changed nothing on the server — there is no server-side truth to undo.
    const cleared = reducer(cancelled, { type: "clearDocumentsPick" });
    expect(cleared.documentsPick).toBeNull();
    // Clearing with no pick held is not an event and changes nothing — the `clearDocumentsFiles`
    // posture restated for the new slot.
    const empty = play([hello(), ev("documents.state", docSurface())]);
    const stillEmpty = reducer(empty, { type: "clearDocumentsPick" });
    expect(stillEmpty.documentsPick).toBeNull();
    expect(stillEmpty.documents?.sources.length).toBe(1);
    // Not kept across a process boundary: a path picked before the socket died is a sentence about
    // a dialog this window will never see the answer to again.
    const reHello = reducer(state, { type: "event", event: hello("m2", []), at: 2_000 });
    expect(reHello.documentsPick).toBeNull();
  });

  it("keeps the last save answer as an inert sentence, and drops it on a new hello (ADR-191)", () => {
    const saved = {
      path: "D:/pics/chart.png",
      size_bytes: 20,
      sentence: "saved D:/pics/chart.png — 20 bytes written to the place your own hand chose in the dialog",
    };
    // Nothing is held until a save frame arrives — the slot is never seeded (ADR-172's
    // reason at the second dialog: a sentence about a dialog this window never opened
    // is not a fact a window has).
    const unasked = play([hello(), ev("documents.state", docSurface())]);
    expect(unasked.pictureSaved).toBeNull();
    // Kept as framed: the fold re-says the backend's measurement — path, counted bytes —
    // and neither re-counts nor upgrades a cancel into a failure or back.
    const state = play([hello(), ev("pictures.save", saved)]);
    expect(state.pictureSaved?.path).toBe("D:/pics/chart.png");
    expect(state.pictureSaved?.size_bytes).toBe(20);
    const second = play([
      hello(),
      ev("pictures.save", saved),
      ev("pictures.save", {
        path: "E:/other.png",
        size_bytes: 3,
        sentence: "saved E:/other.png — 3 bytes written to the place your own hand chose in the dialog",
      }),
    ]);
    expect(second.pictureSaved?.path).toBe("E:/other.png");
    const cancelled = play([
      hello(),
      ev("pictures.save", {
        path: "",
        size_bytes: 0,
        sentence: "you closed the save dialog without choosing — nothing was written",
      }),
    ]);
    expect(cancelled.pictureSaved?.path).toBe("");
    // `clearPictureSaved` is this window forgetting (the 168/172 law restated): a written
    // file has no server-side truth a banner dismissal could undo, so no command rides it.
    const cleared = reducer(cancelled, { type: "clearPictureSaved" });
    expect(cleared.pictureSaved).toBeNull();
    const empty = play([hello(), ev("documents.state", docSurface())]);
    expect(reducer(empty, { type: "clearPictureSaved" }).pictureSaved).toBeNull();
    // Not kept across a process boundary: a save sentence from a dialog whose answer this
    // window will never see again is exactly the remembered-pick failure, restated.
    const reHello = reducer(state, { type: "event", event: hello("m2", []), at: 2_000 });
    expect(reHello.pictureSaved).toBeNull();
  });

  it("keeps the last progress frame as the live line, and drops it on a new hello", () => {
    const started: DocumentsProgress = {
      root: "D:/Documents",
      status: "started",
      path: "",
      seen: 0,
      indexed: 0,
      unchanged: 0,
      skipped: 0,
      chunks: 0,
      failures: 0,
      detail: "",
    };
    const file = { ...started, status: "file" as const, path: "D:/Documents/a.pdf", seen: 1 };
    const state = play([
      hello(),
      ev("documents.state", docSurface()),
      ev("documents.progress", started),
      ev("documents.progress", file),
    ]);
    expect(deriveDocuments(state)?.progress?.path).toBe("D:/Documents/a.pdf");
    const reHello = reducer(state, { type: "event", event: hello("m2", []), at: 2_000 });
    expect(reHello.documentsProgress).toBeNull();
  });
});

/**
 * The conversation queue's folds (ADR-202).
 *
 * The ask ends with a popup over the main window, and this file is where the popup's whole
 * existence is decided: the rows, the announcements, the locally synthesised `needs_you`, and
 * the routing that keeps a worker's stream out of the conversation the person is having. The
 * engine suite proves the words on the frames; the wire suite proves they cross; what lives
 * nowhere else is what a window does when they arrive — and every silent-nothing this fold
 * could commit (a dropped notice, a merged snapshot, a worker's answer painted into the human's
 * transcript) is a defect no other suite can see.
 */
describe("the conversation queue folds (ADR-202)", () => {
  function qRow(over: Partial<QueueRow> = {}): QueueRow {
    return {
      id: "q_alpha",
      prompt: "recount the downloads folder",
      status: "running",
      conversation_id: "c_worker",
      turn_id: "t_worker",
      created_at: "2026-11-24T09:00:00.000Z",
      started_at: "2026-11-24T09:00:01.000Z",
      finished_at: "",
      output: "",
      error: "",
      truncated: false,
      ...over,
    };
  }
  function qSurface(over: Partial<QueueSurface> = {}): QueueSurface {
    return { rows: [qRow()], max_workers: 2, running: 1, waiting: 0, truncated: false, ...over };
  }
  function qNotice(id: string, kind: QueueNotice["kind"]): QueueNotice {
    return {
      queue_id: id,
      kind,
      sentence: `A queued job — job ${id} — ${kind}.`,
      conversation_id: "c_worker",
    };
  }
  function qCard(id: string): EventPayloads["approval.requested"] {
    return {
      approval_id: id,
      tool: "shell.run",
      server: "builtin",
      args_summary: "del scratch\\old.txt",
      reason: "deletes outside the working directory",
      effect: "destructive",
      expires_in_s: 30,
    };
  }

  it("replaces the surface whole, twice over — no window assembles its own row history", () => {
    // Every queue command is answered with a fresh snapshot, and a row's status changes under
    // the engine's hands between one frame and the next. Merging by id would paint a row the
    // store already dropped.
    const state = play([hello(), ev("queue.state", qSurface())]);
    expect(state.queue?.rows.map((r) => r.id)).toEqual(["q_alpha"]);
    const next = reducer(state, {
      type: "event",
      event: ev("queue.state", qSurface({ rows: [qRow({ id: "q_beta", status: "done" })] })),
      at: 2_000,
    });
    expect(next.queue?.rows.map((r) => [r.id, r.status])).toEqual([["q_beta", "done"]]);
  });

  it("sees the queue layer as absent, empty, waiting or running — three words and a null", () => {
    // `deriveQueue` answers null exactly while no surface has arrived, which is what keeps the
    // composer's hand-off button and the chip off a build with no queue at all.
    expect(deriveQueue(play([hello()]))).toBeNull();
    expect(deriveQueue(play([hello(), ev("queue.state", qSurface({ rows: [], running: 0 }))]))?.state).toBe("empty");
    expect(
      deriveQueue(play([hello(), ev("queue.state", qSurface({ rows: [], running: 0, waiting: 3 }))]))?.state,
    ).toBe("waiting");
    expect(deriveQueue(play([hello(), ev("queue.state", qSurface())]))?.state).toBe("running");
  });

  it("prepends announcements newest-first and keeps one per job, the newer word winning", () => {
    const state = play([
      hello(),
      ev("queue.notice", qNotice("q_a", "done")),
      ev("queue.notice", qNotice("q_b", "failed")),
      ev("queue.notice", qNotice("q_a", "cancelled")),
    ]);
    expect(state.queueNotices.map((n) => [n.queue_id, n.kind])).toEqual([
      ["q_a", "cancelled"],
      ["q_b", "failed"],
    ]);
  });

  it("caps the popup list at eight, because the rows are the record and this only shouts", () => {
    // The bound is the reducer's own (MAX_QUEUE_NOTICES), and the number is written here rather
    // than imported: a pin that reads its own constant passes whatever the constant becomes.
    const ids = Array.from({ length: 10 }, (_unused, index) => `q_${index + 1}`);
    const state = play([hello(), ...ids.map((id) => ev("queue.notice", qNotice(id, "done")))]);
    expect(state.queueNotices).toHaveLength(8);
    expect(state.queueNotices[0].queue_id).toBe("q_10");
    expect(state.queueNotices.map((n) => n.queue_id)).toEqual(ids.slice(2).reverse());
  });

  it("dismisses one announcement by job, leaving the other job's news standing", () => {
    // A per-job dismiss, not a clear-all: two jobs can end a second apart, and closing one
    // popup must not silence the other. And a dismiss for a row this page does not hold returns
    // the same object — the reducer's no-action-no-new-identity property, kept.
    const state = play([
      hello(),
      ev("queue.notice", qNotice("q_a", "done")),
      ev("queue.notice", qNotice("q_b", "failed")),
    ]);
    const dismissed = reducer(state, { type: "dismissQueueNotice", queue_id: "q_a" });
    expect(dismissed.queueNotices.map((n) => n.queue_id)).toEqual(["q_b"]);
    expect(reducer(dismissed, { type: "dismissQueueNotice", queue_id: "q_gone" })).toBe(dismissed);
  });

  it("routes a worker's whole turn away from the transcript, the phase and the active turn", () => {
    // The ask's separation law at the window: "I want to be able to talk to my main agent" —
    // a worker's prompt, its deltas, its phase changes and its ending belong to its row and its
    // own conversation, and must paint nothing here. `queue_id` on `turn.started` is the only
    // signal, and the routing ids are what keep the later frames out too.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "worker prompt", queue_id: "q_alpha" }, "t_worker"),
      ev("status.phase", { phase: "thinking", elapsed_s: 0 }, "t_worker"),
      ev("token.delta", { text: "worker words" }, "t_worker"),
      ev("thinking.delta", { text: "worker notes" }, "t_worker"),
      ev("turn.completed", { finish_reason: "stop", completion_tokens: 2, duration_s: 1 }, "t_worker"),
    ]);
    expect(state.messages).toEqual([]);
    expect(state.phase).toBeNull();
    expect(state.activeTurnId).toBeNull();
    expect(state.queueTurnIds).toEqual(["t_worker"]);
  });

  it("discards a worker's frames while a typed turn streams whole beside it", () => {
    // The two tracks at once — this is the whole point of the ask — and the fold keeps them
    // apart by turn id alone. Thinking is asked for here because its guard is the window's own,
    // not the backend's; unasked, these frames would be dropped for the other reason.
    let state = reducer(online, { type: "thinkingShown", shown: true });
    for (const event of [
      hello(),
      ev("turn.started", { role: "user", text: "worker prompt", queue_id: "q_alpha" }, "t_worker"),
      ev("turn.started", { role: "user", text: "my question" }, "t_mine"),
      ev("thinking.delta", { text: "worker notes" }, "t_worker"),
      ev("thinking.delta", { text: "my notes" }, "t_mine"),
      ev("token.delta", { text: "my answer" }, "t_mine"),
      ev("turn.completed", { finish_reason: "stop", completion_tokens: 1, duration_s: 1 }, "t_worker"),
      ev("turn.completed", { finish_reason: "stop", completion_tokens: 2, duration_s: 2 }, "t_mine"),
    ]) {
      state = reducer(state, { type: "event", event, at: 1_000 });
    }
    expect(state.messages.map((m) => [m.role, m.text])).toEqual([
      ["user", "my question"],
      ["assistant", "my answer"],
    ]);
    expect(state.messages[1].thinking).toBe("my notes");
  });

  it("drops the announcements and routing ids of a process that restarted under this page", () => {
    // The dream-report law for the queue's ring: the finished row stands in the fresh surface,
    // and the old shout is news about a process that is gone. Across a reconnect to the same
    // version this page still holds news it never showed — and the routing ids, whose turns died
    // with the process, die too.
    const held = play([
      hello(),
      ev("turn.started", { role: "user", text: "worker prompt", queue_id: "q_alpha" }, "t_worker"),
      ev("queue.state", qSurface()),
      ev("queue.notice", qNotice("q_alpha", "done")),
    ]);
    const reconnected = reducer(held, { type: "event", event: hello(), at: 2_000 });
    expect(reconnected.queueNotices.map((n) => n.queue_id)).toEqual(["q_alpha"]);
    expect(reconnected.queueTurnIds).toEqual(["t_worker"]);
    // A different model is not a restart; `restarted` reads `launch_id ?? backend_version`, and
    // this house's `hello()` carries no launch id — the version change is the evidence, the same
    // one every other restart pin in this file uses.
    const restarted = reducer(held, {
      type: "event",
      event: ev("session.hello", {
        backend_version: "0.2.0",
        protocol: 1,
        capabilities: [],
        model: "m",
        max_context: 100,
        settings: [],
      }),
      at: 2_000,
    });
    expect(restarted.queueNotices).toEqual([]);
    expect(restarted.queueTurnIds).toEqual([]);
    expect(restarted.queue).toBeNull(); // this hello carried no queue at all
  });

  it("raises its own announcement when a queued job stops at an approval card", () => {
    // The ask's "if the job needs an answer from me or a tool approval to continue, i want a
    // popup" — and `needs_you` never crosses the wire (the engine knows only that it stopped
    // handing over a call). This window joins the approval frame to the row that owns the turn
    // and shouts it, WITH the card still drawn: the card is the truth, the popup is the bonus.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "worker prompt", queue_id: "q_alpha" }, "t_worker"),
      ev("queue.state", qSurface()),
      ev("approval.requested", qCard("ap_1"), "t_worker"),
    ]);
    expect(state.approvals).toHaveLength(1);
    expect(state.queueNotices).toHaveLength(1);
    expect(state.queueNotices[0].kind).toBe("needs_you");
    expect(state.queueNotices[0].queue_id).toBe("q_alpha");
    expect(state.queueNotices[0].sentence).toContain("waiting for your approval");
    expect(state.queueNotices[0].conversation_id).toBe("c_worker"); // so "read it" works from the shout too
  });

  it("answers the shout when the card is decided — and leaves that row's real news standing", () => {
    // Only the `needs_you` entry goes: a `done` notice for the same row is news this click did
    // not answer, and pruning it would lose the popup for a finished job.
    const raised = play([
      hello(),
      ev("turn.started", { role: "user", text: "worker prompt", queue_id: "q_alpha" }, "t_worker"),
      ev("queue.state", qSurface()),
      ev("approval.requested", qCard("ap_1"), "t_worker"),
    ]);
    const decided = reducer(raised, {
      type: "event",
      event: ev("approval.decided", { approval_id: "ap_1", decision: "allow", resolved: true }, "t_worker"),
      at: 2_000,
    });
    expect(decided.queueNotices).toEqual([]);
    const withNews = reducer(decided, {
      type: "event",
      event: ev("queue.notice", qNotice("q_alpha", "done"), "t_worker"),
      at: 3_000,
    });
    const after = reducer(withNews, {
      type: "event",
      event: ev("approval.requested", qCard("ap_2"), "t_worker"),
      at: 4_000,
    });
    const resolved = reducer(after, {
      type: "event",
      event: ev("approval.decided", { approval_id: "ap_2", decision: "deny", resolved: true }, "t_worker"),
      at: 5_000,
    });
    expect(resolved.queueNotices.map((n) => n.kind)).toEqual(["done"]);
  });

  it("draws the card and stays quiet when the worker's row is not in the surface yet", () => {
    // A worker can stop at a card before its row reached this window's last snapshot. The card
    // is the truth; shouting about a row this page cannot name would be a popup with nothing
    // behind it — and "read it" would have nowhere to go.
    const state = play([
      hello(),
      ev("turn.started", { role: "user", text: "worker prompt", queue_id: "q_alpha" }, "t_worker"),
      ev("approval.requested", qCard("ap_1"), "t_worker"),
    ]);
    expect(state.approvals).toHaveLength(1);
    expect(state.queueNotices).toEqual([]);
  });
});
