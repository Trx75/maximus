/**
 * Conversation/session state, as a pure reducer.
 *
 * Pure on purpose: the whole event contract can be exercised here without a browser,
 * a WebSocket or a GPU (see src/state/reducer.test.ts).
 */

import type {
  AboutReport,
  AboutState,
  ApprovalGrant,
  ApprovalRequested,
  BrowserStatus,
  Command,
  CommandFailed,
  DelegationStatus,
  DreamJobSummary,
  DreamProgress,
  DreamProposal,
  DreamReport,
  DreamStage,
  DreamSurface,
  DocumentsFiles,
  DocumentsMap,
  DocumentsPicked,
  DocumentsProgress,
  DocumentsRunSummary,
  DocumentsSourceSummary,
  DocumentsSurface,
  Event,
  EventType,
  FinishReason,
  HealthUpdated,
  HistorySurface,
  JobDefinition,
  JobRun,
  JobSurface,
  LlmTested,
  McpCatalog,
  McpServerStatus,
  McpSurface,
  McpUpdate,
  MemorySurface,
  QueueNotice,
  QueueRow,
  QueueSurface,
  MetricGroup,
  Phase,
  PerfSeries,
  PerfStatus,
  PictureSaved,
  RagTested,
  SessionGap,
  SessionHello,
  SettingDescription,
  SettingSource,
  SettingsUpdated,
  SecuritySurface,
  ShellStatus,
  SkillDefinition,
  SkillProposal,
  SkillsRejected,
  SkillsSearch,
  SkillsSurface,
  ToolEffect,
  ToolFinished,
  ToolImage,
  ToolOnOffer,
  ToolStarted,
  ToolSurface,
  TranscriptMessage,
  TranscriptToolCall,
  VoiceState,
  VoiceStateUpdated,
  VoiceStatus,
  VoiceTranscript,
  VoiceWake,
} from "../lib/protocol";
import type { LinkStatus } from "../lib/connection";

/**
 * Frames that describe the connection rather than something that happened on it. The
 * backend stamps them with the bus cursor instead of a fresh sequence number, so the
 * duplicate check below must not treat a second one as a replay — and the cursor rule under
 * it must not let one of them *raise* the cursor, which would mark the replay that follows
 * as already applied.
 */
const CONNECTION_STATE_TYPES: readonly EventType[] = [
  "session.hello",
  "conversation.transcript",
  "session.gap",
];

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  turnId?: string;
  streaming: boolean;
  outcome?: "ok" | "cancelled" | "failed";
  note?: string;
  startedAt: number;
  endedAt?: number;
  /**
   * Display names of the files that came with this message, in the order they were picked. Names
   * and nothing else: this window cannot open a file and loads no media, so a chip is a record of
   * what the person attached, not a way to look at it (ADR-066).
   */
  attachments?: string[];
  /**
   * The pictures this answer's own text points at, sent as bytes by the backend (ADR-099). A
   * `![alt](file:///…)` in model text is a claim about a file, and this page cannot check claims: it
   * is granted no file APIs and its CSP loads media from itself only. So the backend reads the file
   * where a path is something it can contain, and what lands here is bytes with no location in them.
   * Absent or empty means the answer pointed at nothing.
   */
  images?: ToolImage[];
  /**
   * One sentence per reference that did not become a picture — outside the working directory, not a
   * type this page paints, a file that is not there. Shown as words beside the answer: silence would
   * read as "there was no picture", which is the wrong answer when the model named a file it never
   * wrote.
   */
  pictureProblems?: string[];
  /**
   * The model's own reasoning for this turn — present only for a turn that streamed while this
   * window had asked for it with `thinking.show` (ADR-087). The backend never stores it, so a
   * conversation reopened later carries no thinking at all, and that absence is a claim this
   * window depends on: `reducer.test.ts` pins that a restored transcript has none.
   */
  thinking?: string;
}

export interface TurnFailure {
  code: string;
  message: string;
  retryable: boolean;
  at: number;
}

/**
 * The outcome of the settings patch the user last tried to apply. Kept separate from
 * `failure`, which belongs to a turn: a refused patch is not a broken conversation, and
 * showing it as one would send the reader to the wrong part of the app.
 */
export interface SettingsNotice {
  kind: "updated" | "rejected";
  /** Flat paths the backend actually changed, for the "applied" case. */
  changed: string[];
  /** Flat paths the backend staged for the next launch (ADR-051). Not applied here. */
  staged: string[];
  persisted: boolean;
  reason: string;
  fields: string[];
  at: number;
}

/**
 * The restart the panel was told is coming (ADR-051).
 *
 * Its own field rather than a `settingsNotice`: a notice describes a patch, and this describes the
 * process leaving. Without it the window shows "connection lost" for a thing the person asked for —
 * from the page's side a restart and a crash are the same closed socket — and the difference is the
 * whole sentence the UI owes them. Cleared by the next `session.hello`, which is the only evidence
 * that a process is answering again.
 */
export interface SettingsRestart {
  paths: string[];
  at: number;
}

/**
 * What the last "new conversation" request did.
 *
 * Its own notice rather than a `failure`: a refused boundary is not a broken answer, and a
 * sentence about where the last conversation went is the difference between "the button wiped
 * my chat" and "the button put it somewhere the consolidation pass will read it".
 */
export interface ConversationNotice {
  kind: "started" | "loaded" | "refused";
  /**
   * Which button this answers: "new conversation", or a history row's "open again". Needed because
   * both can be refused, and the sentence a refusal owes is not the same sentence — "not started"
   * about a load is a lie about a thing that was never being started.
   */
  action: "new" | "load";
  at: number;
  /** Rows the closed conversation held, as the store counted them. Zero for a load. */
  closedMessages: number;
  closedConversationId?: string;
  conversationId?: string;
  problem?: string;
  /**
   * True when an answer that was still running was stopped to take the boundary, or to take the
   * conversation from it. Said rather than implied: the alternative is a screen that went blank,
   * or rows that changed underneath the person, with an answer that stopped mid-sentence and
   * nothing on it explaining why.
   */
  cancelledTurn: boolean;
  /**
   * Rows the adopted conversation holds in the store, for a load. It may be more than the window
   * was given — the transcript frame is capped — and the banner says so rather than letting the
   * count on screen be the claim.
   */
  loadedMessages?: number;
}

/**
 * What the last "help" request did (ADR-059).
 *
 * A notice and not a silence, because the only other evidence a click gave is a browser window that
 * may have opened behind this one. The two outcomes are kept apart by `kind` rather than folded into
 * one string: "handed to your browser" is a confirmation the person may want to see, and "this build
 * ships no help pages" is a broken package that has to be readable without hovering over a chip.
 *
 * `detail` is the backend's own sentence — the file it handed over, or the reason it could not. It is
 * not rewritten here: the refusal that means "no application is associated with HTML files" and the
 * one that means "the help folder is missing" are different fixes for different people.
 */
export interface HelpNotice {
  kind: "opened" | "refused";
  detail: string;
  at: number;
}

/**
 * What the last tool-server change did (ADR-036).
 *
 * Its own notice rather than a `settingsNotice`: a refused server definition is not a refused
 * setting, and the panel that made the request is where the reason belongs — with the field it
 * tripped on named, because "npx @playwright/mcp@latest" and "npx @playwright/mcp@0.0.83" look
 * almost identical and only one of them is allowed to start.
 */
/**
 * One registry answer, held with the moment this page received it (ADR-082).
 *
 * The frame's own `age_s` says how old the *backend's* answer was when it was published — the
 * lookup is cached for ten minutes on purpose. It says nothing about how long this window has been
 * sitting on it, and a panel that printed "asked just now" over a result fetched before lunch would
 * be the page's own version of a lie. So the receipt time rides along, the way `heard` does, and the
 * row prints a clock time instead of a claim about freshness.
 */
export interface McpCatalogHeld extends McpCatalog {
  at: number;
}

/**
 * One "is there a newer release?" answer, held with the moment this page received it (ADR-088).
 *
 * The frame is not replayed, so this is the only way the panel ever gets one: it reports what one
 * index lookup — and at most one write — said about one row at one moment, which is a fact about
 * that moment and not a surface a late window should be shown. The frame's own `took_ms` says how
 * long *that* request ran and nothing about how long the sentence has been sitting here, so the
 * receipt time rides along the way `heard` and the catalog answer do.
 */
export interface McpUpdateHeld extends McpUpdate {
  at: number;
}

export interface McpNotice {
  kind: "applied" | "rejected";
  at: number;
  /** The server the change named, when one was named. */
  name: string;
  /** `live`, `restart`, `grant` or `""` — see `McpSurface.applied`. */
  applied: string;
  reason: string;
  fields: string[];
}

export interface MaximusState {
  link: LinkStatus;
  hello: SessionHello | null;
  /**
   * What the replay this window asked for could not hand over, from the last connection.
   *
   * The bus replays from a bounded buffer, so a window that was away longer than that buffer holds
   * comes back with the later frames and a hole where the earlier ones were. Without this the hole is
   * invisible: the conversation shows an answer whose middle is gone and nothing says so, which is the
   * failure `resume_from` exists to prevent. Null means this connection lost nothing — including on a
   * page that never reconnected, where there is no replay to have fallen short.
   */
  replayGap: SessionGap | null;
  health: HealthUpdated | null;
  /**
   * The inference engine's instrument panel, replaced whole by every `perf.status` frame.
   *
   * Null until the first reading arrives, and deliberately *not* seeded from `session.hello`:
   * a performance reading is a measurement with a shelf life, and hello is a snapshot taken when
   * the socket opened. The frame is replayed, so a window that opens mid-generation gets a
   * reading that is at most one poll interval stale rather than one that is as old as the
   * connection. Null means "this page has no reading", which the panel paints as an empty panel
   * with a reason — never as zeroes.
   */
  perf: PerfStatus | null;
  messages: ChatMessage[];
  /** True when the stored log was longer than what the backend sent. */
  transcriptTruncated: boolean;
  /**
   * How many messages this window has dropped off its own list to stay under `MAX_MESSAGES`.
   *
   * Kept as a count rather than dropped with the rows, for the reason `replayGap` gives: a transcript
   * that quietly lost its beginning is the same defect as a replay hole the frame says nothing about,
   * and the person reading the top of the list is entitled to know the list has a top because this page
   * put one there. Cumulative for the conversation on screen — several drops add up rather than
   * replacing each other, because "one row went" would be a false number after the tenth drop — and
   * reset when the transcript on screen is replaced whole, since a new conversation has lost nothing.
   * Nothing is lost from the record: the store keeps every row, and `HistoryPanel` can load them back.
   */
  droppedMessages: number;
  activeTurnId: string | null;
  phase: Phase | null;
  failure: TurnFailure | null;
  /**
   * The last command this backend refused, or faulted on, rather than dropping (ADR-079).
   *
   * Its own field rather than `failure`: that one describes an answer that went wrong, and a control
   * whose click never became a turn is a different thing that happened to a different part of the app.
   * Sending the reader to the conversation with "the turn failed" would be a wrong sentence about a
   * click. Null until something is refused, and dismissed by the person rather than on a timer.
   */
  commandFault: CommandFailed | null;
  /**
   * The settings as this process reported them, seeded from `session.hello` and kept
   * current by `settings.updated`. A panel that re-read only hello would go on showing the
   * value from before the change the user just made.
   */
  settings: SettingDescription[];
  settingsNotice: SettingsNotice | null;
  /**
   * A `settings.restarting` frame this process published, and the last one it published. Null while
   * nothing is in flight; the rows themselves carry what is waiting (`has_pending`), so this field
   * only says that the restart has started.
   */
  settingsRestarting: SettingsRestart | null;
  /**
   * The last answer to the settings panel's "test connection" button (ADR-076): which endpoint was
   * probed, and what it said.
   *
   * Null until this page asks, and dropped the moment an `llm.` row moves — the endpoint that was
   * tested is then not the endpoint that is configured, and "reachable in 41 ms" left standing under
   * a URL that has never answered is the panel's own version of a lie. Never replayed by the backend,
   * so a window that connects later has no measurement to show, which is true: it made none.
   */
  llmTest: LlmTested | null;
  /**
   * True between the click and the frame. Its own field because the answer is not the only thing the
   * row shows: a button that looks idle while a probe is in flight is a button that gets clicked
   * twice, and each click costs the engine a call it was not asked for.
   */
  llmTesting: boolean;
  /**
   * The vector database probe's answer (ADR-196): the second `test connection` button in the
   * settings panel, folded by the same laws as `llmTest` — null until asked, dropped the moment a
   * `rag.` row moves, never replayed. Held whole rather than reshaped: the frame's two greens
   * (`reachable` with and without `collection_missing`) call for different actions, and a fold
   * that merged them would be the panel deciding what the person should go fix.
   */
  ragTest: RagTested | null;
  /** True between the press and the frame, for the twice-clicked-button reason `llmTesting` states. */
  ragTesting: boolean;
  /** The last "new conversation" request and what it did. Dismissible. */
  conversation: ConversationNotice | null;
  /**
   * The last help request and what came of it. Dismissible, and never replayed: a window that
   * connects later has not just asked for the help, so the backend does not hold the frame and this
   * field starts null on every page.
   */
  help: HelpNotice | null;
  /**
   * The About panel's paint (ADR-071): what this build read off its own files when the panel asked.
   *
   * Null until the panel is opened, and that is deliberate rather than an oversight. Every other
   * surface is seeded from `session.hello` because the window paints from it somewhere always on —
   * a chip, a count, a status line. Nothing outside the panel reads this payload, so carrying it in
   * hello would put a licence walk and three git calls on the connection path for a drawer most
   * people never open. Null means "this page has not asked", which the panel paints as a request
   * rather than as a build with no version.
   *
   * Replaced whole by every `about.state` frame, never merged: each field is a read of a file on
   * this machine, and a half-old panel would print a licence list from before a rebuild beside a
   * version from after it — the drift the panel exists to reveal.
   */
  about: AboutState | null;
  /**
   * What the last "open the licence report" click did (ADR-071).
   *
   * Its own field rather than a field of `about`, because the two answer different questions: one is
   * what this build is, the other is what one click did. Not replayed by the backend, so a window
   * that connects later starts with nothing to report — it did not click anything.
   */
  aboutReport: AboutReport | null;
  /**
   * The voice surface as the process reported it, seeded from `session.hello`. Null when
   * this build has no voice pipeline at all — which is a normal build, not a broken one, and
   * is what keeps the microphone control from being drawn over a machine with no recogniser.
   */
  voice: VoiceStatus | null;
  /**
   * The most recent `voice.state` frame. Kept apart from `voice` because the two have
   * different lifetimes: hello is a snapshot that a reconnect refreshes, while a state frame
   * is a live transition that the backend deliberately does not replay.
   */
  voiceState: VoiceStateUpdated | null;
  /**
   * The most recent `voice.wake` frame (ADR-048): the moment the wake word opened an exchange
   * or the stop phrase, a timeout or a settings change closed one.
   *
   * Kept apart from `voice` for the same reason `voiceState` is — a moment is not replayed, so
   * it belongs to the process that published it — and kept at all because the chip has to flip
   * the instant the name is heard, which is between two surface frames. The standing answer to
   * "is it armed" is `voice.armed`, which hello carries; this is what makes it move now.
   */
  voiceWake: VoiceWake | null;
  /**
   * The shell surface as the process reported it (ADR-034), seeded from `session.hello` and
   * replaced by every `shell.status` frame. Null when this build was never asked for a shell —
   * which is the normal case, and what keeps the chip from being drawn over a build that has
   * no such capability. Unlike the microphone there is no second frame type for it: the one
   * surface frame carries "a command is running right now" inside it, as `running`.
   */
  shell: ShellStatus | null;
  /**
   * The delegated-worker surface as the process resolved it (ADR-028), seeded from
   * `session.hello`. Null when this build has no worker layer at all — the normal case, and what
   * keeps any worker readout from being drawn over a build that cannot have one.
   *
   * There is no second frame type for it, unlike the shell: whether a worker is armed is decided
   * at startup and no setting patch starts a process, so the hello is the only answer and a
   * reconnect re-reads it. `armed: false` is not null — it means a person asked for a worker and
   * this build refused to start one, with the reason in `problems`.
   */
  delegation: DelegationStatus | null;
  /**
   * The browser surface as the process reported it (ADR-035), seeded from `session.hello` and
   * replaced by every `browser.status` frame. Null means this build has no browser capability at
   * all — which is what keeps the head chip from being drawn over a machine with nothing to
   * show. `available: false` is not null: it means a browser was asked for and this machine has
   * none, with the places it looked in `problems`.
   */
  browser: BrowserStatus | null;
  /**
   * The tool servers this build knows about, and the state of the file that holds the ones it
   * owns (ADR-036). Seeded from hello and replaced by every `mcp.servers` frame, replayed like
   * every other surface so a window that opens late shows the same list.
   */
  mcp: McpSurface | null;
  /** The last tool-server change and what came of it. Dismissible, like the settings notice. */
  mcpNotice: McpNotice | null;
  /**
   * The last answer from the public MCP registry (ADR-082), and the only one this page holds.
   *
   * Null until this window searches, and never replayed: the backend publishes the frame with
   * `replay=False` because it reports what a lookup said at one moment for one click, so a window
   * that opens later has no search to show and says so rather than painting someone else's
   * results. It is kept across an `mcp.servers` repaint on purpose — a search that took 20 seconds
   * to answer is not thrown away because some other server started while it was in flight.
   */
  mcpCatalog: McpCatalogHeld | null;
  /**
   * True between the search click and the frame.
   *
   * Its own field for the same reason as `llmTesting`: the measured registry answers in 0.7 s at
   * best and did not answer at all in one of the requests made while this was designed, so a button
   * that looks idle over a lookup that is 25 seconds in is a button that gets pressed again, and
   * each press is another request to a service that has no rate limit and no cache headers.
   */
  mcpSearching: boolean;
  /**
   * The last "is there a newer release of this?" answer this window received, or null when it has
   * not asked (ADR-088). Held whole, never replayed and never seeded from hello, like the registry
   * answer: it is the outcome of one click, not a surface.
   */
  mcpUpdate: McpUpdateHeld | null;
  /**
   * The row whose update is in flight, or empty.
   *
   * A name and not a boolean, because the control sits on a row: a dozen rows are on screen, and a
   * boolean would light the button of a row that was never pressed over a request made for another
   * one. Held for the same reason as `mcpSearching`: the two indexes answered in 0.05-0.14 s (PyPI)
   * and 0.25-0.27 s (npm) when measured on 2026-10-24, but the backend gives a lookup 20 s before it
   * calls it a timeout, and an install that really runs is given three minutes. A button that looks
   * idle over a request that is still running gets pressed again.
   *
   * One at a time, and the panel acts on that: while this is set, *every* row's update control is
   * disabled and only the named row says it is working. The backend runs each command on its own
   * task, so a second press really would be a second lookup — and for the browser row a second
   * install into a tree the first may still be writing. The page cannot make the backend wait, so
   * what it can do is not offer the press; the backend's own queue is `mcp/update.py::_serial`.
   */
  mcpUpdating: string;
  /**
   * The last thing the recogniser heard, confidence included. Unlike the state, transcripts
   * *are* replayed, so a reconnecting page is told what the microphone heard before it
   * reconnected — which is what makes a spoken turn that arrived while the socket was down
   * visible instead of mysterious.
   */
  heard: HeardUtterance | null;
  /**
   * The tool surface as this process reported it in `session.hello`. Null means this build
   * has no tool stack at all, which is a different sentence from an empty surface and is
   * drawn differently — see `deriveTools`.
   */
  tools: ToolSurface | null;
  /**
   * The calls this page has seen, newest last, bounded. A refusal is a row like any other:
   * the point of the permission system is that the user can see it working, and the only way
   * it stays visible is if the row for a call that never ran says so.
   */
  toolCalls: ToolCallView[];
  /**
   * How many call rows this window has dropped off its own list to stay under `MAX_ACTIVITY`.
   *
   * The `droppedMessages` pattern, one row type over. The list is a display bound and the conversation
   * is not, so a turn that made more calls than the window draws would otherwise report the bound as
   * the total and leave the refusals that scrolled away uncounted — a permission system whose hidden
   * tally quietly undercounts its own refusals is the failure this count exists to prevent. Cumulative
   * for the conversation on screen, and reset when the list on screen is replaced whole, since a new
   * conversation has dropped nothing. Nothing is lost from the record: the store keeps every call.
   */
  droppedToolCalls: number;
  /**
   * Approval cards, pending and recently decided.
   *
   * A decided card is kept rather than dropped so that a frame arriving after the card stopped being
   * drawn still lands on a row this page holds: the deadline runs out, the card goes, and the frame
   * saying which of the three endings it had can turn up a moment later. Dropping the card at the
   * decision would throw that sentence away, and a card answered in another window has no other way to
   * reach this one.
   *
   * Keeping it is bookkeeping, not a second display. The parent draws through `pendingApprovals`, which
   * shows a card only while it is undecided *and* inside its deadline, so an answered card does vanish
   * from the screen. What says what happened to the call is the activity row it left behind — the
   * durable record, as `ApprovalCard` says.
   */
  approvals: ApprovalView[];
  /**
   * The session grants this process is holding — tools the user answered "for this session"
   * about, from a card.
   *
   * A whole surface rather than a running diff, for the reason the memory explorer is one: every
   * grant and every revoke is answered with the current list, so two windows cannot disagree
   * about what is open. It is seeded from `session.hello`, which is what makes a window that
   * opens mid-session see the permissions it is inheriting — and an empty array after a restart
   * is the honest paint, because grants die with the process that was given them.
   */
  grants: ApprovalGrant[];
  /**
   * The memory surface as this process last reported it. Null means this build has no
   * memory layer at all — which the explorer draws as a sentence, not as an empty list.
   *
   * One snapshot rather than a running diff, on purpose: every memory command is answered
   * with a fresh surface, so two windows and a late reconnect all repaint from fact and
   * cannot drift into disagreeing about what is stored.
   */
  memory: MemorySurface | null;
  /**
   * The dream journal as this process last reported it. Null means this build has no dream
   * layer at all — a different sentence from `enabled: false`, which means one exists and is
   * switched off, and a different one again from a surface with no jobs, which means it is
   * armed and has never had anything to read.
   */
  dream: DreamSurface | null;
  /**
   * The stage a running job is on, from the last `dream.progress` frame this page saw.
   *
   * Live-only: the backend does not replay progress, so a window that opened at 03:40 is not
   * told which stage ran at 03:31. It paints the *current* stage, and `dream.running_job_id`
   * is what says whether there is a current one at all.
   */
  dreamProgress: DreamProgress | null;
  /**
   * The most recent run's report — the dry-run report, the briefing, the per-stage counts.
   * Replayed, so a window that connected after 03:30 still shows what last night found.
   */
  dreamReport: DreamReport | null;
  /**
   * The Jobs panel's paint. Null means this build has no job scheduler at all — which is a
   * different sentence from `enabled: false` (jobs exist, the clock is held back by
   * `[jobs].enabled`) and from a surface with no jobs (the clock is armed and nobody has written
   * one). One snapshot rather than a running diff, for the reason every other surface has: every
   * job command is answered with a fresh one, so two windows cannot disagree.
   */
  jobs: JobSurface | null;
  /**
   * The Jobs queue panel's paint (ADR-202). Null means this build has no queue layer at all —
   * a different sentence from a surface with no rows (the layer exists, nobody has pressed
   * "Send to jobs queue" yet). One snapshot rather than a running diff, for the reason every
   * other surface has: every queue command is answered with a fresh one, and a row's status
   * changes under the engine's hands, so two windows cannot assemble disagreeing histories.
   */
  queue: QueueSurface | null;
  /**
   * The queue's announcements, newest first, bounded — the popup over the main window the
   * person asked for (ADR-202).
   *
   * Its own list rather than a fold into the surface, because these are *moments* and the
   * surface is a *state*: `queue.state` says what is, this carries the last few "look now"s
   * this page heard while it was open. `kind: "needs_you"` never arrives on the wire — the
   * window synthesises it when an `approval.requested` lands on a turn the queue owns. The
   * card itself already reaches every window (the existing approval law); this entry names
   * WHICH background job the card belongs to, so a person mid-conversation learns that without
   * opening the panel to find out.
   */
  queueNotices: QueueNoticeView[];
  /**
   * Turn ids this page has seen *start* as a queue worker's turn (ADR-202).
   *
   * The twin of `jobTurnIds`, for the same reason: the worker's stream must not land in the
   * transcript, and `turn.started` is the only frame carrying the marker. Unlike a scheduled
   * job's, a worker's streamed text is shown nowhere live — the exchange appears in the
   * worker's own conversation once it ends, and the panel paints the status — so these ids
   * route that turn's frames to a named, deliberate discard.
   */
  queueTurnIds: string[];
  /**
   * The Skills panel's paint. Null means this build has no skills layer at all — a different
   * sentence from `enabled: false` (skills exist, `[skills].enabled` keeps them out of every turn)
   * and from a surface with no skills (the layer is armed and the directory is empty). One snapshot
   * rather than a running diff, for the reason every other surface has: every skill command is
   * answered with a fresh one, so two windows cannot disagree about what is switched on.
   */
  skills: SkillsSurface | null;
  /**
   * The skill the model read out of this conversation, **not saved**, waiting for this window to
   * confirm or throw away.
   *
   * Live-only, and that is the design rather than a shortcut: the backend holds no pending proposal,
   * because a proposal is a question and not a record. A window that opens later is not asked to
   * answer a question it did not ask, so the frame is never replayed and this field is seeded from
   * nothing. It is kept until the person acts on it, so a panel that closes and reopens inside the
   * same page does not lose the thing they were reading.
   */
  skillProposal: SkillProposal | null;
  /**
   * Whether the proposal on screen has been sent off as a skill and is still waiting to be written.
   *
   * The gap this covers is the round trip: the create goes out, and the answer is either a
   * `skills.state` that contains the new row or a `skills.rejected` that says why nothing was
   * written. Dropping the draft at the click would end the wait on the *click* rather than on the
   * answer, and a refusal would then cost the person the edits they typed into the boxes.
   */
  skillProposalSaving: boolean;
  /** The last skill command or distillation that changed nothing, with the backend's reason. */
  skillsNotice: SkillsRejected | null;
  /**
   * Whether this page has asked for a distillation that has not answered yet.
   *
   * This page's own bookkeeping, not the backend's: the request is a model call whose answer is a
   * frame like any other, and nothing on the wire announces that it started. It exists so the control
   * that made the request can say "reading" instead of looking idle, and so a second click is not
   * offered — the backend refuses a concurrent distillation rather than queueing one, and a refusal
   * the UI could have prevented is a refusal it should have prevented. Cleared by whichever answer
   * arrives, and by a reconnect, after which this page genuinely does not know.
   */
  skillsDistilling: boolean;
  /**
   * The last skill-index search this window asked for, and what the index answered (ADR-093).
   *
   * Live-only, like `skillProposal` and for the same reason plus one of its own: the rows are a page
   * of somebody else's index at one moment, not a record this process holds, so the frame is never
   * replayed and a window that opens later is not shown a stranger's search. It is kept until a new
   * search replaces it, so a panel closed and reopened inside the same page still shows what was
   * found — and an install is a separate click from the search that listed it, which means the person
   * may well have looked away in between.
   */
  skillsSearch: SkillsSearch | null;
  /**
   * Whether this page has asked for a search that has not answered yet.
   *
   * This page's own bookkeeping, on the `skillsDistilling` pattern: the request runs a program
   * against a remote index and nothing on the wire announces that it started. It exists so the button
   * can say "searching…" and so a second press is not offered while one is running.
   */
  skillsSearching: boolean;
  /**
   * Which download this page asked for and is still waiting on — `source@skill` for an install, the
   * skill id for an update. Null when nothing is in flight.
   *
   * One at a time, because the backend fetches one at a time: a second `skill.install` while one is
   * running is refused rather than queued, so a control this page could have disabled is a refusal it
   * should have prevented. Naming the target rather than keeping a boolean is what lets the *row that
   * was pressed* say "fetching…" while its neighbours stay quiet, the way `mcpUpdating` does.
   *
   * Cleared by whichever answer arrives, and by a reconnect, after which this page genuinely does not
   * know: a clone that was running when the socket dropped may have finished, and the next
   * `skills.state` is what says what is on disk.
   */
  skillsFetching: string | null;
  /**
   * The Documents panel's paint, as this process last reported it (ADR-162). Null means this
   * build has no documents layer at all — a different sentence from `enabled: false` (the layer
   * exists; retrieval is switched off and turning it on needs a restart) and from
   * `extra_present: false` (this build cannot embed, and its panel says so and names the fix).
   *
   * One snapshot rather than a running diff, for the reason every other surface has: every
   * documents command is answered with a fresh one, and `running_root`, `stopping` and
   * `last_run` are facts about a walk that may be running in a window this one never saw.
   */
  documents: DocumentsSurface | null;
  /**
   * One root's file rows — the page a `documents.list` with a root asked for.
   *
   * Neither seeded nor replayed, like `history` and `about`: `documents.files` is a page of a
   * table that moves while a walk runs, and a reconnect replaying a stale page would paint rows
   * a retirement has already deleted. Null is "not asked for yet" or "dropped with the socket",
   * never "no files".
   */
  documentsFiles: DocumentsFiles | null;
  /**
   * The last corpus map this window asked for, from the last `documents.map` frame (ADR-170).
   *
   * Page-shaped on the `documentsFiles` precedent: never seeded and never replayed, because a
   * map of a collection that moved while the drawer was closed is the stale-delta failure in
   * sky form — and re-asking is one click, which is exactly what opening the drawer does.
   * Null is "not asked for yet", never "the corpus is empty": the empty map arrives as a
   * frame with zero nodes and says its own posture.
   */
  documentsMap: DocumentsMap | null;
  /**
   * The map ask this window last sent, remembered so the fold can judge the next
   * `documents.map` frame's own receipts against it (E4 epoch guard, 2026-11-12 audit).
   *
   * Page-shaped like the map it guards — never seeded, never replayed: this is the memory of a
   * press, and a reconnecting window has no press of the old socket to remember. Null is "this
   * page has asked for no map yet", and the guard reads that as "nothing to contradict": the
   * frame paints exactly as it did before the guard existed.
   */
  documentsMapAsk: { query: string; minCosine: number | null } | null;
  /**
   * Whether this window's last `documents.map` press is still waiting for its answer (ADR-193).
   *
   * Page-shaped bookkeeping on the `skillsSearching` precedent, for the same stated reason: no
   * frame says "a map is being computed" — `get_map` (rag/service.py) answers a press with its
   * ONE frame at the end, and emits nothing while it works — so the wait is what this page
   * knows about its own press, and the panel's rebuild sentence says it. Set by the `mapAsk`
   * press, the single dispatch every send site rides; cleared by whichever answer arrives — an
   * accepted `documents.map` frame, or the refusal `_refuse` publishes as a failed
   * `documents.progress` — by a reconnect (same posture as the ask memory above: a fresh
   * socket cannot know whether the answer crossed or was lost), and by a `command.failed`
   * naming the command in `WAIT_ENDED_BY_FAULT`. The fold DROPS a frame the E4 guard refuses,
   * and a dropped frame answers some other press — the wait stays set, because THIS window's
   * ask is still out there.
   */
  documentsMapPending: boolean;
  /**
   * The last folder this window's press picked from the native dialog, from the last
   * `documents.pick_folder` frame (ADR-172) — `null` until a press answers, and `root: ""` on a
   * frame is the person closing the dialog, an answer the panel paints as its own posture.
   *
   * Page-shaped on the `documentsMap` precedent — never seeded, never replayed: a path remembered
   * across a dead socket belongs to a dialog this window will never see the end of. And the slot
   * is **inert**: no fold of it writes; the add press stays the only sender of
   * `documents.add_source`.
   */
  documentsPick: DocumentsPicked | null;
  /**
   * The last boundary a running walk crossed, from the last `documents.progress` frame this
   * page saw (ADR-162).
   *
   * Live-only on the `dreamProgress` precedent, with a reason of its own: the replay buffer
   * holds 256 frames, and a full-corpus walk is hundreds of small ones — a buffer holding them
   * would evict the turn frames a reconnecting window actually needs. A window that opens
   * mid-walk learns *that* one is walking from `running_root`; what it cannot learn, and does
   * not pretend to, is which file the walk was on before it looked.
   */
  documentsProgress: DocumentsProgress | null;
  /**
   * The last save-dialog answer over a picture this page was showing, from the last
   * `pictures.save` frame (ADR-191) — written path and counted bytes, or `path: ""` for
   * the cancel.
   *
   * Live-only, the pick slot's reason at the second dialog: the frame reports one press of
   * one button at one moment, and a window that connects later has no enlarged picture of
   * its own to hang the sentence on. The slot is inert — nothing folds it into anything; it
   * exists to be said. (The faults this press can meet do not land here at all: they arrive
   * as `command.failed`, which already has its own banner.)
   */
  pictureSaved: PictureSaved | null;
  /**
   * Turn ids this page has seen *start* as a scheduled job's turn.
   *
   * The guard the transcript needs. A job turn streams `token.delta` frames like any other and
   * carries no marker on them, so the marker has to be taken from the one frame that does carry it
   * — `turn.started`, which arrives with `job_id` — and then used to route the rest of that turn's
   * frames away from the conversation. Bounded: a page that has seen more than `MAX_JOB_TURNS`
   * job turns is a page that has been open for a very long time, and the older streams are not
   * on screen any more.
   */
  jobTurnIds: string[];
  /**
   * The answer a running job turn is streaming, as it arrives.
   *
   * Live-only, and deliberately separate from `messages`: the run's finished text is in its row in
   * the backend, and this exists so the panel can show a run producing an answer rather than a
   * spinner. It is replaced by the next job turn and never drawn for a run that is no longer
   * running, so a stale one is invisible rather than wrong.
   */
  jobStream: { turnId: string; text: string; truncated: boolean } | null;
  /**
   * Whether **this** window asked for the model's working notes (ADR-087).
   *
   * The backend's gate is one flag on one runtime, so it is the process's door rather than this
   * socket's: a second window that pressed the switch opens the channel for every window attached
   * to this backend. That is a limitation of a shared event log, and it is not a reason to let
   * private traces sit in a renderer that never asked for them, so the window drops what it did
   * not ask for before it reaches this state. Two layers, and each one is checked separately: the
   * backend does not send, and a window that did not ask does not keep.
   */
  thinkingAsked: boolean;
  /**
   * The conversation list, as the backend last answered it. Null means this window has not asked —
   * which is the normal state, because the list is not carried in `session.hello` and is only worth
   * fetching when the drawer opens.
   *
   * A snapshot rather than a running diff, for the reason every other surface has one: every history
   * command is answered with a fresh list, so two windows cannot disagree about which conversations
   * are still on this machine. It is dropped on a reconnect rather than kept, because the frame is
   * never replayed and a delete made while the socket was down would otherwise be invisible here —
   * the drawer asks again on open, and on a reconnect with the drawer already open.
   */
  history: HistorySurface | null;
  /**
   * The security journal, as the backend last answered it — the grants and revokes the person made,
   * and the recorded calls inside the same window. Null means this window has not asked, or has
   * stopped being able to vouch for what it asked for.
   *
   * The same shape as `history` beside it — never in `session.hello`, never replayed, asked when the
   * drawer opens — but the reason the drop on a reconnect is not optional is sharper here than for
   * any other surface: a history list kept across a dead socket paints rows that are gone, and the
   * person can see the drawer is the one making the claim; a security surface kept across one may
   * paint a grant another window revoked while the socket was down, which is the panel asserting a
   * door is open on the strength of a frame it can no longer vouch for. The drawer re-asks on open,
   * and on a reconnect with the drawer already open (ADR-194).
   */
  security: SecuritySurface | null;
  lastSeq: number;
}

/** One tool call as this page saw it: the announcement, and the outcome when it arrived. */
export interface ToolCallView {
  id: string;
  tool: string;
  /**
   * Which server the call belongs to, as the `tool.started` frame named it.
   *
   * Empty means the row was made from a `tool.finished` frame alone — a window that connected while a
   * call was already running — and that frame names no server. It is left empty rather than read off
   * the tool name: the prefix is the server's name only while that name holds no underscore, and a
   * definition called `web_search` would turn the guess into `web`. Nothing draws this field today,
   * which is exactly why it is not allowed to hold an invented one.
   */
  server: string;
  effect: ToolEffect;
  argsSummary: string;
  turnId?: string;
  startedAt: number;
  finishedAt?: number;
  ok?: boolean;
  durationMs?: number;
  error?: string;
  approval?: string;
  /**
   * Set by `tool.parked` (ADR-067): this call was allowed and is waiting for the machine to go
   * quiet. The numbers are the desktop server's own, not measurements this page took.
   */
  parkReason?: string;
  parkWaitS?: number;
  parkBudgetS?: number;
  /**
   * The lockout got *longer* since the previous frame, which means a real hand touched the mouse
   * or keyboard while this call was waiting. Worth saying twice; nothing else in this row is.
   */
  parkReset?: boolean;
  /**
   * The pictures this call produced (ADR-070), kept on the row because the screenshot belongs to
   * the call that took it. They arrive on `tool.finished` and are never part of what the model
   * was shown, so this is the only place a window can get them.
   *
   * Held as the frame sent it — base64, no `data:` prefix — because the row is state, not markup:
   * a row that stored a `src` would have to be rebuilt every time the prefix rule changed.
   */
  images?: ToolImage[];
}

/**
 * An approval card, with the deadline the backend gave it.
 *
 * `deadlineAt` is computed from the frame's own `expires_in_s` and the instant the backend stamped
 * the frame (`ts`), so the card can stop offering buttons when the backend has stopped waiting —
 * without waiting for a `approval.decided` frame that a dropped socket may never deliver. The stamp
 * rather than the arrival, because a replayed request has already been waiting: see
 * :func:`approvalRow`.
 */
export interface ApprovalView {
  approvalId: string;
  tool: string;
  server: string;
  effect: ToolEffect;
  argsSummary: string;
  reason: string;
  expiresInS: number;
  requestedAt: number;
  deadlineAt: number;
  decision?: "allow" | "deny" | "expired";
  resolved?: boolean;
  /** The turn that raised this card (ADR-202) — what joins it to a queue row. */
  turnId?: string;
}

/**
 * One queue announcement as this page holds it (ADR-202). The wire kinds plus the locally
 * synthesised `needs_you`. See `MaximusState.queueNotices`.
 */
export interface QueueNoticeView {
  queue_id: string;
  kind: QueueNotice["kind"] | "needs_you";
  sentence: string;
  conversation_id: string;
}

/** One utterance, with the score the host gave it and when this page learned of it. */
export interface HeardUtterance extends VoiceTranscript {
  at: number;
}

export type Action =
  | { type: "link"; status: LinkStatus }
  | { type: "event"; event: Event; at: number }
  | { type: "clearFailure" }
  /**
   * Dismiss the sentence about a command that was refused (ADR-079).
   *
   * No command goes with it, because there is nothing on the server to undo: the refusal already
   * happened, and the only thing left is this window stopping saying so.
   */
  | { type: "clearCommandFault" }
  | { type: "clearSettingsNotice" }
  | { type: "clearConversationNotice" }
  | { type: "clearHelpNotice" }
  /**
   * Forget what the last "open the licence report" click did (ADR-071).
   *
   * Asked for when the panel opens, not on a timer: a sentence about a click in a panel that was
   * closed and reopened is a stale answer to a question nobody just asked. There is no command for
   * it because there is nothing on the server to undo — this page forgetting is the whole action.
   */
  | { type: "clearAboutReport" }
  /**
   * Forget one queue announcement (ADR-202). The popup has done its job: the row stays in the
   * panel and the record stays in the store, and this window stopping to shout is the whole
   * action — the `clearAboutReport` family again, no wire command because there is no
   * server-side truth to change.
   */
  | { type: "dismissQueueNotice"; queue_id: string }
  | { type: "clearMcpNotice" }
  /**
   * Forget the update answer on a row (ADR-088). No command: the row was not changed by the sentence,
   * and the sentence is this page's memory of one lookup, so this page forgetting it is the whole
   * action. Same shape as `clearMcpNotice`.
   */
  | { type: "clearMcpUpdate" }
  | { type: "clearSkillsNotice" }
  /**
   * Hide the documents panel's page of file rows (ADR-168) — the second press on the `files`
   * button of the folder whose page is up.
   *
   * No command goes with it, and the reason is the page's own law from ADR-162: the page is never
   * replayed and never carried in `documents.state` — one frame answering one request — and the
   * backend never learns that a window is holding it. Hiding it is this page forgetting, like
   * `clearAboutReport`; a wire command would imply a server-side truth to change, and there is none.
   */
  | { type: "clearDocumentsFiles" }
  /**
   * Record the map ask this window just sent (E4 epoch guard, 2026-11-12 audit).
   *
   * A `documents.map` answer carries no id of the ask behind it — but since ADR-174/178 it
   * carries its OWN receipts: `searched` repeats the keywords that ranked it and `min_cosine`
   * echoes the floor that actually cut. The fold can therefore refuse a frame whose receipts
   * claim a filter that the ask this page last sent did not carry: that frame answers a press
   * this screen is no longer standing on (the classic arrival is the slow answer to a searched
   * ask landing after a plain reopen already painted its plain frame). No command goes with
   * this action — it is this window remembering its own last press, the `clearAboutReport`
   * family, except remembered to refuse with.
   */
  | { type: "mapAsk"; query: string; minCosine: number | null }
  /**
   * Forget the folder this window picked but has not added (ADR-172) — the panel uses it after the
   * add press, so a sentence about a folder that is now a roster row does not linger beside it.
   *
   * No command goes with it, and the reason is 168's law restated for a new slot: the pick changed
   * nothing on the server — it is an answer this window was handed, not a state the backend holds.
   * Forgetting it is this page's act alone.
   */
  | { type: "clearDocumentsPick" }
  | { type: "clearPictureSaved" }
  /**
   * Throw away the proposal this window is holding — or stop holding it after having confirmed it.
   *
   * There is no command for this, and that is the point: a proposal was never a record, so there is
   * nothing on the server to delete. Discarding one is this page forgetting a question it was asked.
   */
  | { type: "clearSkillsProposal" }
  /**
   * Mark that the proposal on screen has been sent off as a skill and has not been answered.
   *
   * The other half of the confirmation's promise: the draft stays on screen until the backend has
   * written it, because a refused create — a name already taken, a prompt over the limit — would
   * otherwise take the person's own edits with it. There is no frame for the send, so this is a
   * local action, like `skillDistilRequested`.
   */
  | { type: "skillProposalSaveRequested" }
  /**
   * Mark that a distillation has been asked for and has not answered.
   *
   * A local action rather than a frame, because there is no frame for it: the backend answers a
   * distillation with a proposal or a refusal and never announces that it began. The old refusal is
   * dropped with it, since that sentence was about the previous click.
   */
  | { type: "skillDistilRequested" }
  /**
   * Mark that a skill-index search has been asked for and has not answered (ADR-093).
   *
   * Local, like `skillDistilRequested`: the command goes out from the caller and the backend never
   * announces that a search began. The previous results go with the press, as `mcpSearchRequested`
   * drops the previous catalog — a page of results for a different phrase is not a partial answer to
   * this one, and a row the person might click would be a row the index may no longer list.
   */
  | { type: "skillsSearchRequested" }
  /** Forget the search results this window is holding. No command: nothing was written anywhere. */
  | { type: "clearSkillsSearch" }
  /**
   * Mark that this page asked for one skill from the index to be downloaded, naming it
   * `source@skill` (ADR-093).
   *
   * The label is what the row prints while it waits, and it is the *search result's* own spelling of
   * itself, so the sentence on screen and the command that was sent cannot drift apart. Nothing is
   * written by the press: the answer is a `skills.state` that contains a new switched-off row, or a
   * `skills.rejected` that says why nothing was.
   */
  | { type: "skillInstallRequested"; source: string; skill: string }
  /**
   * Mark that this page asked for one downloaded skill to be re-fetched from where it came from,
   * naming the row by id (ADR-093).
   *
   * Named by id and not by `source@skill`, because the row already exists here and the id is what the
   * command carries. Same answer shape as an install, and the same reason for recording the press at
   * all: a clone can run for the whole fetch deadline, and a button that looks idle over a running
   * clone invites the second click the backend would refuse.
   */
  | { type: "skillUpdateRequested"; skillId: string }
  /**
   * The settings panel asked whether the endpoint in *these* settings answers (ADR-076). The command
   * itself goes out from the caller; this only records that it was asked, so the row can say
   * "probing…" and stop offering a second probe while the first is still in flight.
   */
  | { type: "llmTestRequested" }
  /**
   * The settings panel pressed its second `test connection` button, the one over the `[rag]` rows
   * (ADR-196). Same shape as `llmTestRequested` for the same reasons: the command goes out from
   * the caller, this records the ask BEFORE the send so the wait can never be lit by a press that
   * did not happen, and the previous reading is dropped with the click — what is about to be
   * dialed may not be the address that produced the reading on screen.
   */
  | { type: "ragTestRequested" }
  /**
   * The server panel asked the public MCP registry for servers matching a phrase (ADR-082). The
   * command itself goes out from the caller; this only records that it was asked, so the row can
   * say "searching…" and stop offering a second lookup while one is in flight. That is not a
   * nicety here: the measured service answered a real search in 3.2-25 s and never answered one at
   * all, and it sends no cache or rate-limit headers, so every press is another request someone
   * else's deployment has to serve.
   *
   * The previous answer is dropped with the click, for the same reason `llmTestRequested` drops the
   * previous probe: what is about to be listed is the phrase in the box *now*, and a row of results
   * for the phrase that was there before is a different answer to a different question.
   */
  | { type: "mcpSearchRequested" }
  /**
   * The server panel asked whether one row has a newer release than it runs (ADR-088). The command
   * goes out from the caller; this records which row was asked about, so that row's button can say
   * it is working and no other row's button can claim it.
   *
   * The previous answer is dropped with the click, as `mcpSearchRequested` drops the previous
   * results: "already newest" from before this press answers the question the row asked a minute
   * ago, and an index that has since gained a release would be reported as current.
   */
  | { type: "mcpUpdateRequested"; name: string }
  /**
   * This window's own answer to the reasoning switch (ADR-087).
   *
   * Not the same fact as the `thinking.show` command that goes to the backend, and it has to be said
   * to both: the command opens a door that is the *process's*, while this records the state of the
   * one window pressing the button. A frame that arrives while this is false is dropped at the top
   * of the `thinking.delta` case, so reasoning never enters a renderer that did not ask for it.
   */
  | { type: "thinkingShown"; shown: boolean };

export const initialState: MaximusState = {
  link: { state: "connecting", attempts: 0 },
  hello: null,
  replayGap: null,
  health: null,
  perf: null,
  messages: [],
  transcriptTruncated: false,
  droppedMessages: 0,
  activeTurnId: null,
  phase: null,
  failure: null,
  commandFault: null,
  settings: [],
  settingsNotice: null,
  settingsRestarting: null,
  llmTest: null,
  llmTesting: false,
  ragTest: null,
  ragTesting: false,
  conversation: null,
  help: null,
  about: null,
  aboutReport: null,
  voice: null,
  voiceState: null,
  voiceWake: null,
  shell: null,
  delegation: null,
  browser: null,
  mcp: null,
  mcpNotice: null,
  mcpCatalog: null,
  mcpSearching: false,
  mcpUpdate: null,
  mcpUpdating: "",
  heard: null,
  tools: null,
  toolCalls: [],
  droppedToolCalls: 0,
  approvals: [],
  grants: [],
  memory: null,
  dream: null,
  dreamProgress: null,
  dreamReport: null,
  jobs: null,
  queue: null,
  queueNotices: [],
  queueTurnIds: [],
  skills: null,
  skillProposal: null,
  skillProposalSaving: false,
  skillsNotice: null,
  skillsDistilling: false,
  skillsSearch: null,
  skillsSearching: false,
  skillsFetching: null,
  documents: null,
  documentsFiles: null,
  documentsMap: null,
  documentsMapAsk: null,
  documentsMapPending: false,
  documentsPick: null,
  documentsProgress: null,
  pictureSaved: null,
  jobTurnIds: [],
  jobStream: null,
  // Off, like the backend's own default and like the stored preference's. A window that has not
  // said otherwise keeps no reasoning, whatever a second window may have opened.
  thinkingAsked: false,
  // Not asked for yet. The list is the one surface this protocol does not hand over unasked, so a
  // window that has never opened the drawer has never seen it.
  history: null,
  // Not asked for yet, like `history`: the journal is the second surface this protocol does not
  // hand over unasked, and a window that has never opened the drawer has never seen it (ADR-194).
  security: null,
  lastSeq: 0,
};

/**
 * How many call rows one page remembers. Older ones scroll off; the log does not.
 *
 * Exported because the bound is the whole point of the number: a stored conversation's activity is
 * seeded through the same ceiling (ADR-111), and a test that hardcodes 12 would keep passing if the
 * ceiling moved.
 */
export const MAX_ACTIVITY = 12;
/** How many answered cards stay visible before the oldest is dropped. */
const MAX_APPROVALS = 6;
/**
 * How many messages one window holds. The oldest fall off the top; the log keeps them.
 *
 * The number is a product decision, so it was measured before it was typed. The store's own window
 * over a conversation is **50** rows (`TRANSCRIPT_LIMIT`, `backend/maximus/store/conversations.py`),
 * and that is what a reconnect paints — so a load cannot trip this ceiling, and the two notices
 * cannot disagree on a transcript nobody has added to yet. The longest conversation this machine's
 * store actually holds is **15** messages, read from both databases on 2026-10-31: **15** conversations
 * and **67** messages in the development store, **2** and **8** in the installed one. Growth here is
 * about two rows per turn — a prompt and an answer box, plus one more for a turn whose first frame was
 * a picture or whose failure arrived before any token — so **400** is roughly two hundred turns in one
 * connected conversation: eight times the store's window, twenty-six times the longest real one, and
 * high enough that this is a guard against a window left open across a runaway session rather than a
 * limit anyone reaches by working.
 *
 * A display bound, not a data one. Every row stays in the store — an export reads up to
 * `EXPORT_MESSAGE_LIMIT`, 5 000 of them — and the history drawer loads a conversation back whole.
 */
export const MAX_MESSAGES = 400;
/** Job turns whose frames still need routing. See `MaximusState.jobTurnIds`. */
const MAX_JOB_TURNS = 8;
/**
 * Announcements the queue popup keeps (ADR-202). Bounded for the `jobTurnIds` reason — a page
 * open across a hundred finished jobs is not a page that wants a hundred popups — and nothing
 * is lost by the bound: the rows and their statuses are the record, and this list only ever
 * said "look now".
 */
const MAX_QUEUE_NOTICES = 8;
/**
 * How much of a running job's answer this page holds. The backend's own cap
 * (`[jobs].max_output_chars`, 4 000 by default) is what the finished row carries, so this is a
 * guard against a provider that streams without stopping, not a display limit — and it sits above
 * the backend's so a run that fits the real cap is never cut short here first.
 */
const MAX_JOB_STREAM_CHARS = 12_000;

/**
 * Puts a message list back into the state through the one ceiling this window keeps.
 *
 * Every site that can add a row goes through here rather than carrying its own `slice()`: the prompt,
 * the two ways an answer box opens, the two splices that lengthen a row's text, the picture box, the
 * three terminal branches inside `closeTurn`, the replay sweep, and the two whole-log paints. Eight
 * places, and eight chances to forget the cap. What forgetting it costs is not a crash: it is a
 * renderer holding a day of transcript — every row, and with it any picture that rode on one — in a DOM
 * that has to lay it out again on every frame.
 *
 * One copy site is left where it is: the restart sweep on `session.hello`, which re-marks rows already
 * on screen and cannot make the list longer. Restructuring that literal for a case that cannot happen
 * would cost more than the invariant buys.
 *
 * The **oldest** entries go. The newest are what the person is reading, what autoscroll is pinned to,
 * and what the turn in flight is spliced into; dropping the newest would corrupt the streaming splice
 * rather than trim the transcript.
 *
 * The count that fell off is kept, and kept cumulative, for the reason `replayGap` gives: a transcript
 * that quietly lost its beginning is the same defect as a replay hole the frame says nothing about.
 * `Conversation` draws it. A list that did not overflow leaves the count alone, so a page that has
 * dropped nothing says nothing.
 */
function withMessages(state: MaximusState, messages: ChatMessage[]): MaximusState {
  const overflow = messages.length - MAX_MESSAGES;
  if (overflow <= 0) return { ...state, messages };
  return {
    ...state,
    messages: messages.slice(overflow),
    droppedMessages: state.droppedMessages + overflow,
  };
}

/**
 * Puts a call-row list back into the state through the one ceiling this window keeps on it.
 *
 * The `withMessages` shape, for the reason that one gives: the bound is a display choice, and a list
 * that quietly lost its oldest rows is the same defect as a transcript that did. Every site that can
 * *grow* the list goes through here rather than carrying its own `slice()` — the announced call and the
 * late finish row — so the count of what fell off cannot drift from the trim that dropped it. The merge
 * sites (`tool.parked`, a finish that finds its row) copy without growing and stay where they are.
 *
 * The **oldest** rows go, as with messages: the newest are what the person is reading and what a finish
 * frame searches backwards for. The count is cumulative and is reset wherever the list is replaced whole
 * (a boundary, a load, a whole-log paint, a restart), because a fresh list has dropped nothing.
 */
function withToolCalls(state: MaximusState, rows: ToolCallView[]): MaximusState {
  const overflow = rows.length - MAX_ACTIVITY;
  if (overflow <= 0) return { ...state, toolCalls: rows };
  return {
    ...state,
    toolCalls: rows.slice(overflow),
    droppedToolCalls: state.droppedToolCalls + overflow,
  };
}

/**
 * Ends every call row this page still believes is running, without inventing an outcome for it.
 *
 * The `closedStreams` shape, applied to the rows beside the messages. A row stays "running…" on the
 * strength of its start frame plus the absence of an end frame, and a replay hole swallows exactly the
 * end frame — so after the gap nothing on the wire can close it, and the row would claim a call is
 * running over a turn the backend finished minutes ago. It is marked finished with no duration, no `ok`
 * and no `error`: this says "that stopped", not "that failed", and `ToolActivity` draws an outcome-less
 * closed row as its own word rather than the failure label.
 */
function closedToolRows(rows: ToolCallView[], at: number): ToolCallView[] {
  if (!rows.some((row) => row.finishedAt === undefined)) return rows;
  return rows.map((row) => (row.finishedAt === undefined ? { ...row, finishedAt: at } : row));
}

/**
 * Which of this window's "still waiting" marks each command owns.
 *
 * Only the commands whose press sets a mark that an answering frame is what normally clears. The
 * commands whose wait is read off a surface instead — `job.run` and `dream.run`, where the
 * surface's own running id is the claim — are absent because there is no mark here to release.
 * Keyed by the command type the backend names on the frame, so a fault on one search cannot
 * disable a different control that is genuinely still waiting.
 */
const WAIT_ENDED_BY_FAULT: Record<string, Partial<MaximusState>> = {
  // ADR-193: planned map refusals arrive as frames (`_refuse` → a failed `documents.progress`,
  // and the accepted frame itself), so this line is the last-resort path the table exists for —
  // a handler that raised, or a frame that never parsed — after which no answering frame is
  // coming and a mark left set would outlive its press until a reconnect.
  "documents.map": { documentsMapPending: false },
  "llm.test": { llmTesting: false },
  "mcp.search": { mcpSearching: false },
  "mcp.update": { mcpUpdating: "" },
  // ADR-196: the vector database probe's mark, the `llm.test` line's mirror — without it a
  // handler that raised would leave "probing…" lit until a reconnect.
  "rag.test": { ragTesting: false },
  "skill.distil": { skillsDistilling: false },
  "skill.create": { skillProposalSaving: false },
  "skill.search": { skillsSearching: false },
  "skill.install": { skillsFetching: null },
  // The re-fetch of a downloaded skill sets the same `skillsFetching` mark an install does, so it owns
  // the same release. It was missing here, which left the row saying "fetching…" over an update that
  // had already been answered — undoable only by a reconnect.
  "skill.update_source": { skillsFetching: null },
};

export function reducer(state: MaximusState, action: Action): MaximusState {
  switch (action.type) {
    case "link":
      return { ...state, link: action.status };
    case "thinkingShown":
      // Recorded, not acted on: what this does is open or shut the window's own filter over in the
      // `thinking.delta` case. Returning the same object when nothing changed keeps the reducer's
      // "no action, no new identity" property, which is what stops a re-render on every press.
      return state.thinkingAsked === action.shown
        ? state
        : { ...state, thinkingAsked: action.shown };
    case "clearFailure":
      return { ...state, failure: null };
    case "clearCommandFault":
      return { ...state, commandFault: null };
    case "clearSettingsNotice":
      return { ...state, settingsNotice: null };
    case "clearHelpNotice":
      // The notice, not the fact: the help was handed over either way, and this only clears the
      // sentence the window was holding about it.
      return { ...state, help: null };
    case "clearAboutReport":
      // A click's outcome, and only that. The panel's own content is left alone: it is re-read on
      // every open, and what is being forgotten here is a sentence about a file handed over before.
      return { ...state, aboutReport: null };
    case "dismissQueueNotice":
      // (ADR-202) One announcement this window stops holding. Every other notice stays: this is
      // a per-job dismiss, because two jobs can end a second apart and closing one popup should
      // not silence the other's news.
      if (!state.queueNotices.some((n) => n.queue_id === action.queue_id)) return state;
      return { ...state, queueNotices: state.queueNotices.filter((n) => n.queue_id !== action.queue_id) };
    case "clearConversationNotice":
      return { ...state, conversation: null };
    case "clearMcpNotice":
      return { ...state, mcpNotice: null };
    case "clearMcpUpdate":
      // The row's own answer, and nothing else. The list above it is untouched: an update that
      // reported "already newest" changed no row, and an update that moved a pin has already been
      // repainted by the `mcp.servers` frame that followed.
      return { ...state, mcpUpdate: null };
    case "clearSkillsNotice":
      return { ...state, skillsNotice: null };
    case "clearDocumentsFiles":
      // The page, and nothing else. The roster, the posture and the walk's live line stay exactly
      // where the frames left them — what goes is one window's memory of an answer it asked for
      // once (ADR-168), the posture the panel has whenever no page was ever asked.
      return { ...state, documentsFiles: null };
    case "clearDocumentsPick":
      // The pick, and nothing else (ADR-172). The roster is untouched — the add press wrote a row
      // through `documents.add_source` and the state frame that followed already painted it; what
      // goes here is only the sentence this window was holding about a dialog it has closed.
      return { ...state, documentsPick: null };
    case "clearPictureSaved":
      // This window forgetting its save sentence (ADR-191) — the 168/172 law restated: no
      // command goes with it, because a written file has no server-side truth this press
      // could undo; the banner is said, and saying it again is not this slot's job.
      return { ...state, pictureSaved: null };
    case "mapAsk":
      // This window remembering its own press (E4) — nothing goes out with it, and nothing on
      // the screen changes by it. The send itself is App's; what lands here is the memory the
      // fold judges the answering frame against, and the frame's OWN receipts (174/178's echo
      // law) are what make that judgement honest. And since ADR-193 the wait rides beside the
      // memory: this one dispatch is what ALL SIX send sites ride — the chip's drawer-open ask
      // and every press inside the panel (search, reset, layout, cap, ask again) pass through
      // it before their send — so the mark that the rebuild sentence paints from can never be
      // set for a press that never happened, or miss one that did.
      return {
        ...state,
        documentsMapAsk: { query: action.query, minCosine: action.minCosine },
        documentsMapPending: true,
      };
    case "clearSkillsProposal":
      return { ...state, skillProposal: null, skillProposalSaving: false };
    case "skillProposalSaveRequested":
      // The draft stays, and the wait is what changes. The old refusal goes with the click for the
      // same reason `skillDistilRequested` drops it: that sentence described the previous attempt.
      return { ...state, skillProposalSaving: true, skillsNotice: null };
    case "skillDistilRequested":
      return { ...state, skillsDistilling: true, skillsNotice: null };
    case "skillsSearchRequested":
      // The phrase is sent by the caller; this records the press. The previous page of results goes
      // with it, as the MCP search drops its previous catalog: rows for another phrase are not a
      // partial answer to this one, and one still clickable in them is a row the index may no longer
      // list — an install clicked from a stale page is a clone of something nobody searched for.
      return { ...state, skillsSearching: true, skillsSearch: null, skillsNotice: null };
    case "clearSkillsSearch":
      // The results, not the fact that a search ran. Nothing was written anywhere, so this page
      // forgetting is the whole action.
      return { ...state, skillsSearch: null };
    case "skillInstallRequested":
      // Which result was pressed, and no answer yet. The old refusal goes with the click for the same
      // reason every other one does: that sentence described the previous attempt.
      return { ...state, skillsFetching: `${action.source}@${action.skill}`, skillsNotice: null };
    case "skillUpdateRequested":
      return { ...state, skillsFetching: action.skillId, skillsNotice: null };
    case "llmTestRequested":
      // The previous answer goes with the click. What is about to be measured is the endpoint these
      // rows describe now; the sentence on screen describes whatever was probed before.
      return { ...state, llmTesting: true, llmTest: null };
    case "ragTestRequested":
      // The same law at the second door (ADR-196): the previous dial's reading describes an
      // address that may not be the one these rows describe now.
      return { ...state, ragTesting: true, ragTest: null };
    case "mcpSearchRequested":
      return { ...state, mcpSearching: true, mcpCatalog: null };
    case "mcpUpdateRequested":
      // Which row was asked, and no answer yet. The previous answer goes with the click, as the
      // search click drops the previous results.
      return { ...state, mcpUpdating: action.name, mcpUpdate: null };
    case "event":
      return applyEvent(state, action.event, action.at);
  }
}

function applyEvent(state: MaximusState, event: Event, at: number): MaximusState {
  // Every event carries a monotonic sequence number from the bus, so a seq that is not
  // ahead of the one already applied is a duplicate delivery — a second socket, or a
  // reconnect replay that overlapped a live event. Applying it twice doubles streamed
  // text and reuses transcript keys; the numbers make that detectable, so it is refused
  // here rather than trusted. The two connection-state frames are exempt: their seq is
  // the bus cursor, not a new event, and a reconnect must be able to refresh them.
  if (!CONNECTION_STATE_TYPES.includes(event.type) && event.seq <= state.lastSeq) return state;

  // A connection-state frame's `seq` is the bus cursor at the moment the socket connected, not a new
  // event — which is why it can only ever lower this page's cursor, never raise it. Two cases depend
  // on that, and they
  // are the two ways a window outlives the process it was pointed at:
  //
  //   * The process was replaced (ADR-051's restart is the first way that happens while the window
  //     stays open). The new bus has counted from 1 again, so its hello's seq sits *behind* the cursor
  //     this page is holding. Raising the cursor to it would leave every frame the new process sends
  //     reading as already applied: the window would say "linked" and hear nothing at all.
  //   * The same process, after a drop. The replay that follows the hello carries the frames the drop
  //     lost, and all of them sit at or below that hello's cursor. Raising the cursor to the hello
  //     would drop exactly the frames the reconnect asked for — a streamed answer eaten in silence,
  //     which is the thing `resume_from` exists to prevent.
  const lastSeq = CONNECTION_STATE_TYPES.includes(event.type)
    ? Math.min(state.lastSeq, event.seq)
    : Math.max(state.lastSeq, event.seq);
  const base: MaximusState = { ...state, lastSeq };

  switch (event.type) {
    case "session.hello": {
      // A reconnect re-seeds the panel from the process on the other end of the socket,
      // which may be a different process with different settings. The `??` is for a backend
      // older than this field: a hello without it is a panel with nothing to show, not a
      // crashed page.
      const settings = event.payload.settings ?? [];
      // `voiceState` is dropped, not kept: a live transition belongs to the process that
      // published it. After a reconnect the snapshot in this hello is the freshest truth, and
      // holding on to "speaking" from a process that has since exited would leave a chip
      // pulsing forever.
      // A *different process* on the other end of the socket is a different fact. Cards and
      // call rows belong to the process that published them: after a restart, an approval
      // still open on screen refers to a turn that no longer exists, and the honest thing is
      // to drop it rather than offer a button that can only do nothing. A reconnect to the
      // same process keeps them, because the bus replays only what is new.
      //
      // A restart the panel was told about is the second case reading as the first, so it needs its
      // own evidence. `launch_id` is that evidence: drawn once per process, so two sockets on one
      // backend agree and a relaunch of the same build does not. `backend_version` is the fallback
      // for a backend older than the field, and `settings.restarting` — published by the process
      // that is about to stop — covers a hello that carries neither.
      const restarted =
        (state.hello !== null &&
          (event.payload.launch_id ?? event.payload.backend_version) !==
            (state.hello.launch_id ?? state.hello.backend_version)) ||
        state.settingsRestarting !== null;
      return {
        ...base,
        hello: event.payload,
        settings: [...settings],
        // Over by definition: a hello is a process answering, and the restart that frame described
        // is the reason this one exists. Keeping it would leave the panel saying "restarting" under a
        // connection that is already back.
        settingsRestarting: null,
        // Dropped here and re-declared by the `session.gap` that may follow this hello in the same
        // batch: the hole belongs to one reconnect, so a hello is a fresh assessment of it. Keeping
        // the old one would leave "earlier frames were lost" standing under a connection that has
        // since been handed everything it asked for.
        replayGap: null,
        // A turn belongs to the process that was running it. After a restart no end frame for it
        // will ever arrive — this process never heard of that turn id — so the caret would go on
        // blinking over an answer nobody is producing, and the composer would stay in Stop mode
        // pointing at an id the new process cannot cancel. What is on screen stays: this drops the
        // claim that the text is still arriving, and invents no failure to explain why it stopped.
        phase: restarted ? null : base.phase,
        activeTurnId: restarted ? null : base.activeTurnId,
        messages: restarted ? closedStreams(base.messages) : base.messages,
        // Dropped rather than kept, and not seeded from hello either: a performance reading is a
        // measurement of a moment, and a reconnect may be a different process — or the same one
        // after the GPU went idle. The replayed `perf.status` that follows this hello is the
        // freshest reading this page can get, and it arrives in the same batch.
        perf: null,
        // Dropped like `perf`, and for the same reason plus one: a probe answer belongs to the process
        // that ran it, and the probe this page may be waiting on belongs to the socket that just
        // closed — no frame for it will ever arrive, so "probing…" would stay lit over a connection
        // that is already back.
        llmTest: null,
        llmTesting: false,
        // The vector database probe (ADR-196) belongs to the closed socket for exactly the
        // reason stated above, and nothing about it is seeded from hello either: the backend
        // deliberately does not hold this frame.
        ragTest: null,
        ragTesting: false,
        voice: event.payload.voice ?? null,
        voiceState: null,
        // Dropped like `voiceState`, and seeded from hello's `voice.armed` instead: a wake
        // moment belongs to the process that published it, and after a reconnect the snapshot in
        // this hello is the freshest answer to "is it armed". Holding on to "armed" from a
        // process that has since exited would leave a chip waiting for a sentence nobody is
        // listening for.
        voiceWake: null,
        shell: event.payload.shell ?? null,
        // Re-read from the hello like `shell`, and for the same reason: whether a worker is armed
        // is decided by the process that started, so a snapshot from a process that has since
        // exited would claim a worker this one never resolved.
        delegation: event.payload.delegation ?? null,
        browser: event.payload.browser ?? null,
        tools: event.payload.tools ?? null,
        mcp: event.payload.mcp ?? null,
        // A notice belongs to the change that made it, in the process that made it. After a
        // reconnect the panel's own paint is the truth, and a refusal from before the restart
        // would be a sentence about a file that may have changed since.
        mcpNotice: restarted ? null : base.mcpNotice,
        // The same rule as the notice above it. A settings notice describes a patch this process
        // applied or staged, and the hello from a *new* process is the very launch a staged change was
        // waiting for — the staged value is now the running one, so the sentence left standing would
        // tell the person their change is still pending when it has already landed. Across a reconnect
        // to the same process it stays: the change is still waiting for a launch that has not happened.
        settingsNotice: restarted ? null : base.settingsNotice,
        // A fault is one process refusing a command about state as it was then — the same kind of
        // sentence as the skills and tool-server notices, which this hello clears on a restart. Across a
        // drop to the same process it stays (the click still happened, and it is the only answer the
        // person got about a button that did nothing); across a relaunch the new process never made that
        // refusal, and the banner would be a sentence about a process that is gone.
        commandFault: restarted ? null : base.commandFault,
        // Dropped on any reconnect, not only a restart, and never seeded: a registry answer is not
        // replayed, so this page has no way to learn whether the servers it listed are still the
        // ones the registry would list, and a lookup this window asked for over the socket that just
        // closed will never answer — "searching…" lit over a connection that is already back is the
        // same lie as "probing…" lit over one. Asking again is one click.
        mcpCatalog: null,
        mcpSearching: false,
        // Dropped with the search fields, for the same two reasons: an update answer is not replayed,
        // so a late window has no way to know whether the version it reports is still the one the row
        // runs — and an update this window asked for over the socket that just closed may have run in
        // a process that is gone, or may still be installing in one that is not. The hello's own
        // `mcp` surface above is the only version claim this page can stand on now.
        mcpUpdate: null,
        mcpUpdating: "",
        memory: event.payload.memory ?? null,
        dream: event.payload.dream ?? null,
        // Progress is never replayed, so after any reconnect this page does not know which
        // stage is running; the journal's `running_job_id` is what says a job is running at all.
        dreamProgress: null,
        // A report belongs to the process that ran the job. After a restart the run it describes
        // is in the journal — which hello just sent — and the stale report frame is not.
        dreamReport: restarted ? null : base.dreamReport,
        jobs: event.payload.jobs ?? null,
        queue: event.payload.queue ?? null,
        // The announcements belong to the process that rang them (the dream report's law,
        // above): after a restart the finished row is in the fresh surface and the old ring is
        // not news any more; across a reconnect inside one process this page still holds the
        // news it never showed. The routing ids die with their process's turns — a cursor
        // cannot name a live worker across a restart.
        queueNotices: restarted ? [] : base.queueNotices,
        queueTurnIds: restarted ? [] : base.queueTurnIds,
        skills: event.payload.skills ?? null,
        // Kept, and never seeded. A proposal is not a record the process is holding — it is the text
        // this window was asked to confirm, and the only thing that ends it is the person's own
        // Confirm or Discard. A reconnect cannot make it stale, because confirming it is an ordinary
        // `skill.create` carrying this text, and what it would write is still exactly what is shown.
        skillProposal: base.skillProposal,
        // Always false, even though the draft above stays. The press belonged to the socket that just
        // closed, and `skills.state` is a state frame the backend never replays (server/bus.py
        // STATE_TYPES), so no frame will ever confirm the save across the drop — leaving the flag set
        // would grey the save button forever over a draft that is still on screen, and the next
        // unrelated snapshot would then be read as proof the write landed and delete the text the person
        // typed. The draft itself is kept above: a reconnect disproves nothing about the bytes, and a
        // later snapshot that *does* list the drafted skill is what ends it.
        skillProposalSaving: false,
        // A refusal, unlike a proposal, *is* about the other process: it named files as they were
        // then. After a restart the panel's own paint is the truth, so the old sentence goes.
        skillsNotice: restarted ? null : base.skillsNotice,
        // Always false. A distillation that was in flight when the socket dropped may or may not
        // still be running on the other side, and this page cannot ask; claiming it is would leave a
        // control disabled forever on a build that has already answered. The backend's own rule — a
        // second call while one is running is refused, in words — covers the guess.
        skillsDistilling: false,
        // Dropped with the search fields above them and for the MCP catalog's reasons: an index answer
        // is not replayed, so this page has no way to know whether these rows are still rows the index
        // lists, and an install clicked from a page that survived a socket this window no longer has
        // would clone something the person never searched for. The download wait goes too — a clone
        // that was running when the socket dropped may have finished in a process that is gone, and the
        // `skills` surface in this hello is the only claim about this machine's files this page can
        // stand on now.
        skillsSearch: null,
        skillsSearching: false,
        skillsFetching: null,
        // The surface is seeded, because `documents.state` is a state frame every documents
        // command answers with — a window that opens mid-walk reads `running_root` straight off
        // the hello, which is how "another window started this" becomes visible rather than
        // inferred. A hello with no `documents` field is a build with no documents layer, and
        // the chip is absent with it (the capability word is absent in the same frame).
        documents: event.payload.documents ?? null,
        // Neither seeded nor replayed, like `history` and `about` below: the file page is a
        // page of a table that moves during a walk, and progress is never replayed (the walk's
        // per-file frames would crowd the 256-frame buffer). Both come back the moment the
        // panel asks.
        documentsFiles: null,
        // Same posture for the map (ADR-170): a page-shaped answer, asked by the panel that
        // shows it — the hello has nothing to hand a window that never asked.
        documentsMap: null,
        // The guard's memory goes with the map it guards (E4): a fresh socket has no press of
        // this window to remember, and the next frame this page sees will answer a fresh ask.
        documentsMapAsk: null,
        // The rebuild wait goes the same way (ADR-193): a reconnecting window cannot know
        // whether the answer to its press crossed the dead socket or was lost with it — after
        // a reconnect it genuinely does not know, and a note claiming a wait it cannot verify
        // would be the panel inventing a fact about a press it can no longer name.
        documentsMapPending: false,
        // The pick is the same shape (ADR-172): a path this window picked from a dialog of THIS
        // process. A reconnect has no dialog to attach it to, and the panel's own add press is
        // the only thing that could ever have written with it.
        documentsPick: null,
        documentsProgress: null,
        pictureSaved: null,
        // Live-only, like dream's progress: the text a running job turn has streamed so far is not
        // something a reconnect can be handed, and a stream left over from a process that has gone
        // would be an answer nobody is producing. The replayed frames that follow this hello rebuild
        // it if the turn is still running here. `jobTurnIds` stays: it is a routing guard, and a
        // stale id in it costs nothing while a missing one would paint a job's answer in the
        // conversation.
        jobStream: null,
        toolCalls: restarted ? [] : base.toolCalls,
        // The count rides on the list it counts. A restart empties the rows, and an empty list has
        // dropped nothing; a reconnect to the same process keeps both, because the rows still on screen
        // are the ones this window has been adding to.
        droppedToolCalls: restarted ? 0 : base.droppedToolCalls,
        approvals: restarted ? [] : base.approvals,
        // Always from the hello, never kept across it: a grant belongs to the process that was
        // given it, and a reconnect may be a different process. A hello with no approvals field
        // is a build with no approval layer, which paints as no grants.
        grants: event.payload.approvals?.grants ?? [],
        // Dropped, and never seeded — the only surface in this list with neither half of the usual
        // pair. It is not in the hello (the list grows for the life of the machine, so it is fetched
        // when the drawer opens rather than handed to every connection) and it is not replayed (a
        // reconnect that replayed a list from before a delete would paint rows that are gone). So
        // after a socket this page has no way to say which conversations are still on disk, and the
        // drawer asks again — on open, and on a reconnect with the drawer already open.
        history: null,
        // Dropped like `history`, and for the same two halves of the reason. `about.state` is not in the
        // hello and is not replayed, so after any socket this page has no way to say whether the build
        // it read is the build now on the other end — and "running since" over a process that has been
        // replaced is the stale-surface defect this hello drops `perf` for. The panel re-asks on open.
        about: null,
        // Dropped like the two beside it, and the sharpest of the three (ADR-194): the minutes a
        // socket was down are exactly the minutes another window's revoke could land, and a journal
        // carried into the new socket would paint that revoke as never having happened. For the one
        // panel whose job is naming which doors stand open, that is not staleness — it is the
        // failure mode. The drawer re-asks on open, and on a reconnect with the drawer already open.
        security: null,
      };
    }

    case "session.gap": {
      // The backend's own count of what it could not replay, kept whole so the sentence the window
      // owes the person can name a number. Nothing about the *past* moves: the frames that did
      // arrive are already on screen and correct as far as they go, and inventing a placeholder for
      // the ones that did not would be a claim about content this page has never seen.

      // The present is a different matter, and it is the one thing a hole can make a lie of. That a
      // turn is still running is a belief this page holds from its start and delta frames plus the
      // absence of an end frame — and an end frame is exactly the kind of frame that landed in the
      // hole. Left standing, the composer offers Stop for a turn the backend finished minutes ago,
      // the status line reads "writing" over text nobody is producing, and nothing will ever
      // correct it: the terminal frames are moments, and the bus does not replay what it has
      // already dropped. The hello from a *restarted* process closes the same rows for the same
      // reason (see `closedStreams`); a reconnect that resumed behind the bus's oldest frame is the
      // same epistemic situation arrived at by a different road.

      // Guessing wrong the other way costs less than it looks. If the turn really is still running,
      // its `token.delta` frames carry their own turn id, so the text keeps appending to the same
      // row and a later `status.phase` puts a phase back; what went away is the running indicator.
      // A stuck indicator has no such recovery.
      return withMessages(
        {
          ...base,
          replayGap: event.payload,
          activeTurnId: null,
          phase: null,
          // A call row is the same belief one level down: it stays "running…" on its start frame plus
          // the absence of an end frame, and that end frame is in the hole. Nothing on the wire closes
          // it afterwards, so the gap marks it finished — with no duration and no outcome, the way
          // `closedStreams` closes an answer without inventing a failure to explain why it stopped.
          toolCalls: closedToolRows(base.toolCalls, at),
        },
        closedStreams(base.messages),
      );
    }

    case "conversation.transcript": {
      // Only ever paints an empty screen. A reconnect inside the same page already has the
      // conversation — including a turn that is streaming now and is not in the log yet —
      // and replacing it would delete text the user is watching.
      if (base.messages.length > 0) {
        // One thing on this window's left half is not covered by that rule. A backend restart empties
        // the activity list from `session.hello` — those rows described a turn in a process that is
        // gone — while leaving the messages exactly where they were. So the transcript frame that
        // follows is the only place the recorded activity of the conversation already on screen can
        // come back from, and dropping it there would leave a window showing an answer with no record
        // of the calls that produced it (ADR-111).
        //
        // An activity list that already has rows is left alone: filling it would be the same
        // overwrite the guard above prevents, one row type at a time.
        return base.toolCalls.length > 0
          ? base
          : { ...base, toolCalls: storedToolCalls(event.payload.tool_calls, at) };
      }
      // A whole-log paint starts a list, so the count of what this window dropped starts over with it:
      // rows that fell off the transcript before are not rows this list is missing. The store's own cap
      // is a separate notice and rides on the frame as `transcriptTruncated`, and at 50 rows it cannot
      // reach this ceiling — so on a load the two sentences never contradict each other.
      // The activity comes with the words (ADR-111). Same rule, same moment: this is the only place a
      // window learns what a conversation it never watched did, and a transcript that painted the
      // answer while the activity list stayed empty was the defect this frame closes.
      return withMessages(
        {
          ...base,
          transcriptTruncated: event.payload.truncated,
          droppedMessages: 0,
          // The activity list starts over with the transcript, and so does the count of what this
          // window dropped off it: a whole-log paint is a conversation this page never watched grow, and
          // the store's own frame bound is a separate notice, not a drop this renderer made.
          droppedToolCalls: 0,
          toolCalls: storedToolCalls(event.payload.tool_calls, at),
        },
        event.payload.messages.map((row, index) => storedMessage(row, index, at)),
      );
    }

    case "conversation.started": {
      // A boundary, not history — the backend never replays it — so this is the moment the store
      // closed one conversation, seen at the same instant by every open window. The transcript
      // case above cannot carry it: it only ever paints an empty screen, so a re-sent log would
      // leave the closed conversation on display.
      const {
        conversation_id,
        closed_conversation_id,
        closed_messages,
        problem,
        cancelled_turn,
      } = event.payload;
      if (problem !== undefined) {
        // Nothing moved, and the screen says so. The messages stay exactly where they were: a
        // refused boundary that also cleared the window would be the fake success this app
        // refuses everywhere else.
        return {
          ...base,
          conversation: {
            kind: "refused",
            action: "new",
            at,
            closedMessages: 0,
            problem,
            cancelledTurn: false,
          },
        };
      }
      return {
        ...base,
        // The window empties, and so does everything on it that described the turn that just
        // closed: the running indicator, the phase, the tool rows and the approval cards. Left
        // behind, they would hang a finished conversation's activity over one that has not
        // started — and a card still offering a decision over a turn the backend already
        // stopped is the same stale-card bug the backend now closes from its side.
        messages: [],
        toolCalls: [],
        approvals: [],
        phase: null,
        activeTurnId: null,
        transcriptTruncated: false,
        // An empty screen has dropped nothing. The count describes the transcript on screen, and this
        // frame is the moment that transcript stops being the one this window has been adding to. The
        // activity count goes with it: the rows beside the transcript emptied too, and an empty list of
        // calls has dropped none.
        droppedMessages: 0,
        droppedToolCalls: 0,
        failure: null,
        // `grants` deliberately stays. A session grant is a permission a person gave to a tool,
        // not to a conversation; closing a conversation is not the moment to take it back
        // silently, and the revoke control is where that decision belongs.
        conversation: {
          kind: "started",
          action: "new",
          at,
          // The store's own count, which may be more rows than this window was showing.
          closedMessages: closed_messages,
          closedConversationId: closed_conversation_id,
          conversationId: conversation_id,
          cancelledTurn: cancelled_turn,
        },
      };
    }

    case "conversation.loaded": {
      // The other half of the boundary: an older conversation is now the one this process writes
      // to, and the rows it carries are what the next answer is told about.
      //
      // Unlike the transcript case above, this one *replaces* what is on screen, and that is the
      // difference between the two frames rather than an inconsistency between them. A reconnect's
      // transcript is the same conversation the window is already showing, so painting over it
      // would delete text the person is watching. A load is a different conversation: the rows
      // still on screen belong to one the person has just stopped typing into, and leaving them
      // there would let them answer a thread they can no longer see.
      //
      // The rows ride on this frame because no command asks for a transcript — the page cannot go
      // and fetch the conversation it has been given.
      const { conversation_id, messages, truncated, loaded_messages, problem, cancelled_turn } =
        event.payload;
      if (problem !== undefined) {
        // Nothing moved, and nothing on screen moves either.
        return {
          ...base,
          conversation: {
            kind: "refused",
            action: "load",
            at,
            closedMessages: 0,
            problem,
            cancelledTurn: false,
          },
        };
      }
      // A load replaces the list whole, so this window's own drop count starts again at zero: the rows
      // that fell off the conversation it is leaving are not rows this one is missing.
      const rows = messages.map((row, index) => storedMessage(row, index, at));
      return withMessages(
        {
          ...base,
          transcriptTruncated: truncated,
          droppedMessages: 0,
          // The adopted conversation brings its own recorded activity, and this window dropped none of
          // it — the count that described the conversation being left goes with the rows it counted.
          droppedToolCalls: 0,
          // Everything describing the turn that was running when the conversation was taken goes,
          // for the reason the boundary case gives: left behind, it hangs one conversation's
          // activity over another. The backend stopped that turn before it moved anything, so a
          // card still offering a decision here is a card for a turn that no longer exists.
          //
          // The rows that replace them are the adopted conversation's own recorded activity (ADR-111)
          // — the same distinction the frame draws between the two kinds of row: nothing live carries
          // over, and what is written down arrives with the conversation it belongs to.
          toolCalls: storedToolCalls(event.payload.tool_calls, at),
          approvals: [],
          phase: null,
          activeTurnId: null,
          failure: null,
          // `grants` stays, as it does for the boundary: a session grant is a permission given to a
          // tool, not to a conversation.
          conversation: {
            kind: "loaded",
            action: "load",
            at,
            closedMessages: 0,
            conversationId: conversation_id,
            loadedMessages: loaded_messages,
            cancelledTurn: cancelled_turn,
          },
        },
        rows,
      );
    }

    case "history.state": {
      // The whole list, replaced, like every other panel's paint: the backend answers each history
      // command with a fresh one, so a conversation deleted in one window is gone from the other's
      // drawer rather than still listed in it. `notice` and `problem` arrive inside the same frame as
      // the rows they describe, which is the point — a sentence about a delete that landed on a list
      // this page has since repainted would be describing rows it no longer shows.
      return { ...base, history: event.payload };
    }

    case "security.state": {
      // The whole journal, replaced, exactly like the history page beside it: every security command
      // is answered with a fresh read, so a grant some other window revoked is gone from this frame
      // rather than still listed in it — and the horizon this frame was read against (`since`)
      // arrives with it, so the scope sentence the panel prints is the backend's fact, not this
      // window's arithmetic off its own clock (ADR-194).
      return { ...base, security: event.payload };
    }

    case "health.updated":
      return { ...base, health: event.payload };

    case "llm.tested":
      // The one frame that names what it reached, and the answer to a button this window pressed.
      // Kept apart from `health` because the two outlive each other: the chip's frame arrives on a
      // timer and is replayed, this one is a single measurement of a single moment.
      return { ...base, llmTesting: false, llmTest: event.payload };
    case "rag.tested":
      // ADR-196, the `llm.tested` shape at the second door. Kept whole rather than folded to a
      // mood: `reachable` with `collection_missing` and without it are two different sentences
      // the panel must print, and the fold that merged them would pick the fix for the person.
      return { ...base, ragTesting: false, ragTest: event.payload };

    case "perf.status":
      // The engine's instrument panel, replaced whole. Merging is not an option here: a frame is
      // one reading of one moment, and a half-old panel would show this minute's GPU load next
      // to last minute's VRAM — a graph whose shape describes a period that never happened.
      //
      // An unreachable engine still sends a frame, and it still replaces the last one. A panel
      // that kept the numbers from before the engine went quiet would look alive, which is the
      // one thing a performance readout must never do.
      return { ...base, perf: event.payload };

    case "turn.started": {
      // A scheduled job's turn is not part of the conversation on screen. Its prompt and its answer
      // belong to the run row in the Jobs panel: painting them here would put a machine's schedule
      // in the middle of what a person was saying, and — the part that would actually bite — the
      // backend keeps a job turn out of the conversation history it sends the model, so a transcript
      // that showed it would be a record of an exchange the assistant has no memory of taking part
      // in. The id is remembered because the marker is on this frame only: `token.delta` and the
      // terminal frames carry nothing but the turn id.
      if (event.payload.job_id) {
        if (event.payload.role !== "user" || event.turn_id === undefined) return base;
        const turnId = event.turn_id;
        return {
          ...base,
          jobTurnIds: [...base.jobTurnIds.filter((id) => id !== turnId), turnId].slice(
            -MAX_JOB_TURNS,
          ),
          jobStream: { turnId, text: "", truncated: false },
        };
      }
      if (event.payload.queue_id) {
        // (ADR-202) A worker's turn is not part of the conversation on screen either — its
        // exchange is filed in the worker's own conversation, and the queue panel's click is
        // what takes the person there. And unlike the scheduled job above, there is no live
        // stream to chase: the row shows status, the notice says when it ended, the
        // conversation holds the answer. The id goes in for routing-to-discard and nothing else.
        if (event.payload.role !== "user" || event.turn_id === undefined) return base;
        const turnId = event.turn_id;
        return {
          ...base,
          queueTurnIds: [...base.queueTurnIds.filter((id) => id !== turnId), turnId].slice(
            -MAX_JOB_TURNS,
          ),
        };
      }
      if (event.payload.role !== "user") return base;
      return withMessages(
        {
          ...base,
          failure: null,
          activeTurnId: event.turn_id ?? null,
          phase: "queued",
        },
        [
          ...base.messages,
          {
            id: `u_${event.seq}`,
            role: "user",
            text: event.payload.text,
            turnId: event.turn_id,
            streaming: false,
            startedAt: at,
            // The names the backend resolved, not the ones this page displayed while uploading:
            // a file the backend refused never reaches this frame, and a file whose name it
            // sanitised is painted the way the store recorded it.
            attachments: event.payload.attachments?.length ? event.payload.attachments : undefined,
          },
        ],
      );
    }

    case "status.phase":
      // A job turn's phase is not the conversation's phase. The composer's "thinking" describes the
      // answer the person on screen is waiting for; a run the clock started has its own row.
      if (event.turn_id && base.jobTurnIds.includes(event.turn_id)) return base;
      if (event.turn_id && base.queueTurnIds.includes(event.turn_id)) return base;
      if (event.turn_id && base.activeTurnId && event.turn_id !== base.activeTurnId) return base;
      return { ...base, phase: event.payload.phase };

    case "token.delta": {
      const turnId = event.turn_id ?? base.activeTurnId ?? "unknown";
      if (base.jobTurnIds.includes(turnId)) return appendJobStream(base, turnId, event.payload.text);
      // (ADR-202) A worker's tokens: the named discard. Not a transcript row, not a stream
      // pane — the exchange surfaces in its conversation when it ends.
      if (base.queueTurnIds.includes(turnId)) return base;
      const index = base.messages.findIndex((m) => m.role === "assistant" && m.turnId === turnId);
      if (index === -1) {
        return withMessages(base, [
          ...base.messages,
          {
            id: `a_${event.seq}`,
            role: "assistant",
            text: event.payload.text,
            turnId,
            streaming: true,
            startedAt: at,
          },
        ]);
      }
      // A delta into a row that exists grows no list, so the ceiling cannot bite here; it goes through
      // the same helper so that "the array only ever leaves this function through `withMessages`" is
      // true of every site rather than true of the ones that happened to need it.
      const existing = base.messages[index];
      const next = [...base.messages];
      next[index] = { ...existing, text: existing.text + event.payload.text };
      return withMessages(base, next);
    }

    case "thinking.delta": {
      // The model's own reasoning, and only for the window that asked (ADR-087). A scheduled
      // job's reasoning is dropped for the same reason its token deltas are: it belongs to the
      // run row, not to the conversation a person was having.
      //
      // The first of those two guards is this window's own, and it is not a copy of the backend's.
      // The backend holds these frames back until a `thinking.show` arrives, but that flag sits on
      // the runtime rather than on the socket, so a second window's press opens the channel for
      // every window attached to this backend. Dropping the frame here is what makes "a window that
      // did not ask has none" a true sentence about *this* renderer, and not a sentence about
      // whoever else happens to be connected.
      if (!base.thinkingAsked) return base;
      const turnId = event.turn_id ?? base.activeTurnId ?? "unknown";
      if (base.jobTurnIds.includes(turnId)) return base;
      if (base.queueTurnIds.includes(turnId)) return base;
      const index = base.messages.findIndex((m) => m.role === "assistant" && m.turnId === turnId);
      if (index === -1) {
        // Reasoning arrives before any of the answer does, so this frame is what opens the
        // assistant's row. `text` stays empty on purpose — the answer has not started.
        return withMessages(base, [
          ...base.messages,
          {
            id: `a_${event.seq}`,
            role: "assistant",
            text: "",
            thinking: event.payload.text,
            turnId,
            streaming: true,
            startedAt: at,
          },
        ]);
      }
      const withThinking = base.messages[index];
      const next = [...base.messages];
      next[index] = {
        ...withThinking,
        thinking: (withThinking.thinking ?? "") + event.payload.text,
      };
      return withMessages(base, next);
    }

    case "turn.completed": {
      if (isJobTurn(base, event.turn_id) || isQueueTurn(base, event.turn_id)) return base;
      // A truncated answer is still an answer, but the reader should know it stopped at the
      // token limit rather than at a full stop. The second note is newer: the backend closed the
      // *tool loop* on the model — the round ceiling, or the same call three times over — and asked
      // for an answer out of what it had. That answer is real and grounded in results it actually
      // read, and it is still not a finished job, so the difference is said out loud rather than
      // left for the prose to hint at.
      const { finish_reason, stopped_reason, stopped_at_rounds } = event.payload;
      // (D1, 2026-11-12 audit) These facts ride one frame and neither cancels the other: the
      // loop closed on the model AND the answer it was then asked for may itself have run out
      // of tokens. `note` used to be one variable assigned twice, so the tool-loop sentence
      // overwrote the token-limit sentence and a token-cut answer read as a merely-looped one.
      // Both truths are collected, in the order the reader meets them, and joined.
      const notes: string[] = [];
      if (finish_reason === "length") notes.push("the answer hit the token limit");
      if (stopped_reason === "tool_round_limit") {
        notes.push(
          `the tool-step limit (${stopped_at_rounds ?? "?"}) was reached — this answer is from what it had gathered so far`,
        );
      } else if (stopped_reason === "tool_repeat_limit") {
        notes.push(
          "the assistant kept repeating the same tool call, so the tool loop was closed — this " +
            "answer is from what it had gathered so far",
        );
      }
      const note = notes.length > 0 ? notes.join("; ") : undefined;
      return closeTurn(base, event.turn_id, finish_reason, at, note, {
        images: event.payload.images,
        problems: event.payload.picture_problems,
      });
    }

    case "turn.cancelled":
      // A job run that was stopped is reported by its run row — `cancelled`, with the partial
      // answer kept — not by a note in the conversation.
      if (isJobTurn(base, event.turn_id) || isQueueTurn(base, event.turn_id)) return base;
      return closeTurn(
        base,
        event.turn_id,
        "cancelled",
        at,
        event.payload.cancelled_by === "user" ? "stopped by you" : "stopped by the backend",
        { images: event.payload.images, problems: event.payload.picture_problems },
      );

    case "turn.failed":
      // A job turn that failed writes its error into its run row, where the Jobs panel shows it
      // next to the run it belongs to. A red banner over the conversation would be a failure the
      // person reading it cannot act on, attributed to a prompt they never sent.
      if (isJobTurn(base, event.turn_id) || isQueueTurn(base, event.turn_id)) return base;
      return {
        ...closeTurn(base, event.turn_id, "error", at, event.payload.message, {
          images: event.payload.images,
          problems: event.payload.picture_problems,
        }),
        failure: {
          code: event.payload.code,
          message: event.payload.message,
          retryable: event.payload.retryable ?? false,
          at,
        },
      };

    case "settings.updated":
      // The frame carries three things and they are not interchangeable: what this process applied
      // now, what it staged for the next launch, and everything still waiting for one. The first two
      // describe this patch and become the notice; the third is state and is folded over the rows
      // wholesale, because a withdrawal changes nothing and stages nothing and so has no delta to
      // put in a frame.
      return {
        ...base,
        settings: applyChanges(base.settings, event.payload),
        // A probe answer is a measurement of the endpoint that was configured when it was taken. Once
        // this patch moves an `llm.` row, the sentence on screen describes a server the panel may have
        // just replaced, so it goes; asking again is one click. Only this patch's own paths count —
        // `pending` travels on every frame, and dropping on that would forget a standing answer every
        // time an unrelated row was edited while some other row waited for a restart.
        llmTest: touchedLlmSettings(event.payload) ? null : base.llmTest,
        // ADR-196's mirror: a `rag.` row in this patch retires the vector-database reading for
        // the same reason — the address on screen is then not an address this panel still names.
        ragTest: touchedRagSettings(event.payload) ? null : base.ragTest,
        settingsNotice: {
          kind: "updated",
          changed: Object.keys(event.payload.changed),
          staged: Object.keys(event.payload.staged ?? {}),
          persisted: event.payload.persisted,
          reason: "",
          fields: [],
          at,
        },
      };

    case "settings.restarting":
      // The process is going away because the panel asked it to. Recorded rather than ignored, so
      // the window can say "restarting" through the drop that follows instead of letting the
      // connection layer's "socket closed (1006)" stand as the explanation for a thing the person
      // asked for. The rows keep their staged values: the next launch is what will read them, and
      // this page has no business deciding they no longer apply.
      return {
        ...base,
        settingsRestarting: { paths: event.payload.paths, at },
      };

    case "settings.rejected":
      // Nothing changed, and the reason names the fields. The panel shows this instead of
      // leaving the user to discover that their edit did not take by restarting the app.
      return {
        ...base,
        settingsNotice: {
          kind: "rejected",
          changed: [],
          staged: [],
          persisted: false,
          reason: event.payload.reason,
          fields: event.payload.fields,
          at,
        },
      };

    case "voice.state":
      // Stored as-is, including `error` with its `detail`. The reducer does not decide what
      // a state means for the microphone button — deriveVoice below folds it together — and
      // in particular does not turn a failure into "off", which would hide the reason.
      return { ...base, voiceState: event.payload };

    case "voice.status":
      // The surface, re-sent because a live voice setting changed it — the language pick is the
      // case that exists today. Replacing `voice` is the whole job here: the panel that offered
      // the pick has to show the voice that will read the next answer, not the one hello named.
      // `voiceState` is left alone, because a surface frame says nothing about whether the
      // microphone is open right now.
      return { ...base, voice: event.payload };

    case "voice.wake":
      // The moment, stored as it arrived. Whether it *means* the chip says "armed" is
      // deriveVoice's call, and the reason is kept verbatim rather than mapped to a code: the
      // four ways an exchange ends (a phrase, a timeout, the microphone closing, the settings
      // moving) are different diagnoses, and collapsing them is how "it never stops listening"
      // becomes a sentence nobody can act on.
      return { ...base, voiceWake: event.payload };

    case "help.opened":
      // The path, verbatim, and no claim beyond it. The backend can confirm the operating system
      // accepted the file; it cannot confirm a window appeared, and this is where a UI would be
      // tempted to invent that. Stored rather than shown inline because the browser may open behind
      // this window, and the person needs the sentence to still be there when they come back.
      return { ...base, help: { kind: "opened", detail: event.payload.path, at } };

    case "help.refused":
      // A refusal is the interesting case, and it is the reason this notice exists at all: a button
      // that does nothing on a build with no help directory is indistinguishable from a click that
      // was dropped, and the two need different sentences.
      return { ...base, help: { kind: "refused", detail: event.payload.reason, at } };

    case "about.state":
      // The whole panel, replaced. Not merged into the frame before it: every field is a read of a
      // file on this machine, and a panel holding a licence list from before a rebuild beside a
      // version from after one would be describing a build that does not exist — which is the drift
      // the panel is there to make visible.
      return { ...base, about: event.payload };

    case "about.report":
      // Handed, or refused, in the backend's own words. Kept apart from `about` because a panel
      // showing what a build *is* and a sentence about what a click *did* are two different claims,
      // and the second one is the only evidence a person gets that the file left this machine.
      return { ...base, aboutReport: event.payload };

    case "command.failed": {
      // The last-resort answer, and the reason it is stored rather than thrown at `failure`: a click
      // that never became a turn has no turn to describe, and a card saying "the answer failed" over a
      // conversation that was never started sends the reader to the wrong part of the app. The
      // backend's `reason` is kept verbatim — it is a sentence written for a person, and mapping it to
      // a code here would lose the part that makes it actionable.
      // The wait its command started ends here as well, and this is the only frame that can end
      // it. Every planned refusal has its own frame and clears its own marks; this is the answer
      // for the no nobody wrote a handler for — a service raising, a frame that never parsed as
      // the command it claimed to be — and after it no answering frame is coming. Leaving the
      // mark set would keep a button disabled and its control saying "…" over a click that has
      // already been answered, with nothing but a reconnect to undo it.
      const ended = WAIT_ENDED_BY_FAULT[event.payload.command];
      return ended === undefined
        ? { ...base, commandFault: event.payload }
        : { ...base, ...ended, commandFault: event.payload };
    }

    case "shell.status":
      // The shell surface, re-sent for two reasons: a live settings patch changed the
      // head/headless switch, or a command started or stopped and the `running` count moved.
      // Replacing the whole frame is right in both cases — it is one snapshot of one surface,
      // and merging it into an older one would leave a stale `cwd` next to a fresh `running`.
      return { ...base, shell: event.payload };

    case "browser.status":
      // The browser surface, re-sent when the head switch moves or a browser server is
      // relaunched. Replaced whole, like the shell's: `wanted_headed` and `headed` are one
      // snapshot of one capability, and merging them would let a chip show a wish next to a
      // command line that does not match it.
      return { ...base, browser: event.payload };

    case "tools.surface":
      // The tool offer, re-sent because a server started or stopped since hello. The list the
      // panel shows has to be the list the model was actually given *now* — a tool whose server
      // has just been closed is the moment a call starts failing, and this frame is what says why.
      return { ...base, tools: event.payload };

    case "mcp.servers": {
      // The server panel, replaced whole like every other surface. `applied` is the backend
      // saying what the change it just made *did*: `live` (a server started or stopped now),
      // `restart` (the definition is saved and will be used the next time the tool servers
      // start), `grant` (a permission is saved and waits for this process to restart, ADR-108)
      // or `""` (nothing was just changed, this is only the current state).
      //
      // The third one leaves the notice alone. A refusal is followed by a repaint — the backend
      // answers a rejected definition by showing the list again, unchanged — and clearing here
      // would erase the reason before it could be read, leaving a panel that silently did not
      // gain the server. A repaint states the present, not the outcome of the last request, so
      // it is not evidence about anything the person asked for.
      const applied = event.payload.applied;
      if (applied === "") return { ...base, mcp: event.payload };
      return {
        ...base,
        mcp: event.payload,
        mcpNotice: { kind: "applied", at, name: "", applied, reason: "", fields: [] },
      };
    }

    case "mcp.rejected":
      // A refusal, kept alongside the panel rather than instead of it: the backend repaints
      // after a refusal too, so the list stays truthful and the reason sits on top of it with
      // the offending field named.
      return {
        ...base,
        mcpNotice: {
          kind: "rejected",
          at,
          name: "",
          applied: "",
          reason: event.payload.reason,
          fields: event.payload.fields ?? [],
        },
      };

    case "mcp.catalog":
      // The answer to one search, held with the moment it arrived. The frame is not replayed, so
      // this is the only way this page ever gets a registry answer, and it clears the "searching"
      // flag whether or not it brought hits: "no server matched" and "the registry did not answer"
      // are both answers to the click, and a lookup that timed out at the backend's budget (60 s as
      // of 2026-10-22) has to stop looking like one that is still running.
      return { ...base, mcpSearching: false, mcpCatalog: { ...event.payload, at } };

    case "mcp.update":
      // The answer to one "is there a newer release?" click (ADR-088), held with the moment it
      // arrived and never replayed: it reports one index lookup and, at most, one write at one
      // moment. Every outcome is an answer, including `refused` and `unavailable` — a row that could
      // not be checked still has to stop looking like a row being checked.
      //
      // The in-flight marker clears only for the row this frame names. A second window pressing a
      // second row would otherwise switch off this window's "working…" over a request that is still
      // running, which is the one thing the marker exists to prevent. A click whose frame never
      // arrives — the backend faulted, the socket dropped — is cleared by the next hello, the same
      // way a faulted search is.
      return {
        ...base,
        mcpUpdating: base.mcpUpdating === event.payload.name ? "" : base.mcpUpdating,
        mcpUpdate: { ...event.payload, at },
      };

    case "voice.transcript":
      return { ...base, heard: { ...event.payload, at } };

    case "tool.started":
      return withToolCalls(base, [
        ...base.toolCalls,
        toolRow(event.payload, event.turn_id, event.seq, at),
      ]);

    case "tool.parked": {
      // Merged into the running row exactly the way a finish is, and never onto a row that has
      // already closed: a wait that arrives after its own outcome describes a call this page has
      // answered, and re-opening it would put a wait under a duration.
      //
      // A parked frame with no row to merge into is dropped rather than drawn. It is not a state
      // frame — a window that connects mid-wait has missed the wait, and a row with no arguments
      // and no way to close is a worse answer than the outcome row that follows it.
      const index = base.toolCalls.findLastIndex(
        (row) =>
          row.tool === event.payload.tool &&
          row.finishedAt === undefined &&
          (event.turn_id === undefined || row.turnId === event.turn_id),
      );
      if (index === -1) return base;
      const rows = [...base.toolCalls];
      const previous = rows[index];
      // The server restarts its ten-second lockout from every real movement, so a bigger number
      // than the last frame means the person touched the machine again while watching. That is the
      // one thing here worth saying twice, and it is why a second frame is sent at all.
      const reset =
        previous.parkWaitS !== undefined && event.payload.wait_seconds > previous.parkWaitS;
      rows[index] = {
        ...previous,
        parkReason: event.payload.reason,
        parkWaitS: event.payload.wait_seconds,
        parkBudgetS: event.payload.budget_s,
        parkReset: reset,
      };
      return { ...base, toolCalls: rows };
    }

    case "tool.finished": {
      // Merge into the row this call announced, matching on the tool name and the turn, and
      // searching backwards because that is where the running call is. A finish with no
      // matching start is still shown: a page that connected mid-call knows the call ended
      // and does not know it began, and hiding that would hide the outcome.
      //
      // Eligible is "has no outcome yet", not "is still running" — and the two differ exactly where
      // a replay hole is involved. A gap closes a running row without an outcome, the honest reading
      // at that moment; when the finish frame for that same call then arrives live (the reconnect
      // that reported the hole keeps streaming everything after it), the outcome is no longer missing
      // — it is here. Matching on "still running" used to miss the gap-closed row and append a
      // second row for one call: a "stopped" row and a `_late` outcome row beside it, which draws the
      // same call twice and contradicts itself doing so. A closed row *with* an outcome is not
      // eligible; a restored store row always carries one.
      const index = base.toolCalls.findLastIndex(
        (row) =>
          row.tool === event.payload.tool &&
          row.ok === undefined &&
          (event.turn_id === undefined || row.turnId === event.turn_id),
      );
      const pictures = event.payload.images?.length ? event.payload.images : undefined;
      // ADR-074: a picture is the start of an answer, not only the end of a call. Whichever path the
      // row took — merged into the call that announced itself, or drawn late — the turn gets a box to
      // show it in, so the transcript can hold the picture inside the answer it belongs to.
      const turnId = event.turn_id ?? base.activeTurnId ?? undefined;
      if (index === -1) {
        const late = withToolCalls(base, [
          ...base.toolCalls,
          closedRow(event.payload, event.turn_id, event.seq, at),
        ]);
        return pictures ? openAnswerForPictures(late, turnId, event.seq, at) : late;
      }
      const rows = [...base.toolCalls];
      rows[index] = {
        ...rows[index],
        finishedAt: at,
        ok: event.payload.ok,
        durationMs: event.payload.duration_ms,
        error: event.payload.error,
        approval: event.payload.approval,
        images: pictures,
      };
      const merged: MaximusState = { ...base, toolCalls: rows };
      return pictures ? openAnswerForPictures(merged, turnId, event.seq, at) : merged;
    }

    case "approval.requested": {
      const card = { ...approvalRow(event.payload, at, event.ts), turnId: event.turn_id };
      // (ADR-202) A card raised by a *queued* job earns an announcement of its own, beside the
      // card itself. The card already reaches every window — that is the existing approval law,
      // and the engine never parses prose, so `needs_you` never crosses the wire: the queue
      // knows only that it stopped handing over a tool call, which is exactly what this frame's
      // arrival says. What this window adds is WHICH job stopped, for a person mid-conversation
      // who should not have to open the panel to find out. A worker's turn with no row in the
      // surface yet gets the card and no shout — the card is the truth, the popup is the bonus.
      const row =
        card.turnId !== undefined && base.queueTurnIds.includes(card.turnId)
          ? base.queue?.rows.find((r) => r.turn_id === card.turnId)
          : undefined;
      if (row === undefined)
        return { ...base, approvals: [...base.approvals, card].slice(-MAX_APPROVALS) };
      const notice: QueueNoticeView = {
        queue_id: row.id,
        kind: "needs_you",
        sentence: `A queued job — ${row.prompt.slice(0, 80)} — is waiting for your approval to continue.`,
        conversation_id: row.conversation_id ?? "",
      };
      return {
        ...base,
        approvals: [...base.approvals, card].slice(-MAX_APPROVALS),
        queueNotices: [
          notice,
          ...base.queueNotices.filter((n) => !(n.queue_id === row.id && n.kind === "needs_you")),
        ].slice(0, MAX_QUEUE_NOTICES),
      };
    }

    case "approval.decided": {
      // A decision for a card this page never saw — another window's, or one already
      // pruned — is not a card to draw. A decision for one it *did* see closes it, and says
      // which of the three endings it had.
      const index = base.approvals.findIndex((a) => a.approvalId === event.payload.approval_id);
      if (index === -1) return base;
      const cards = [...base.approvals];
      cards[index] = {
        ...cards[index],
        decision: event.payload.decision,
        resolved: event.payload.resolved,
      };
      // (ADR-202) The decision also answers the queued job the card belonged to, so the popup
      // that named it has done its job. Only that row's `needs_you` entry goes: a `done` notice
      // for the same row is news, not a shout this click just answered.
      const turnId = cards[index].turnId;
      const row = turnId === undefined ? undefined : base.queue?.rows.find((r) => r.turn_id === turnId);
      if (row === undefined) return { ...base, approvals: cards };
      return {
        ...base,
        approvals: cards,
        queueNotices: base.queueNotices.filter(
          (n) => !(n.queue_id === row.id && n.kind === "needs_you"),
        ),
      };
    }

    case "approvals.state": {
      // The whole grant list, for the reason every other surface is a surface: a grant revoked
      // in one window has to be gone from the other's panel rather than greyed out in it. The
      // backend never buffers this frame (server/bus.py STATE_TYPES), so a reconnect gets the
      // list from the hello instead — and an old list can never land on top of a new one.
      return { ...base, grants: event.payload.grants };
    }

    case "memory.state": {
      // A whole surface, not a delta: the backend answers every memory command with one, so
      // a correction made in one window lands in another without either having to guess what
      // changed. `problem` rides along for a build with no memory layer, which is the frame
      // that turns a dead-looking button into an explanation.
      return { ...base, memory: event.payload };
    }

    case "dream.state": {
      // The whole journal, for the same reason the memory surface is a whole surface: every
      // dream command is answered with a fresh snapshot, so two windows and a late reconnect
      // cannot drift into disagreeing about what is waiting to be decided.
      return { ...base, dream: event.payload };
    }

    case "dream.progress": {
      // One row of the progress list, not a journal update. The counts in it belong to the job,
      // so they are kept beside the stage name rather than folded into the surface, which the
      // backend repaints on its own schedule.
      return { ...base, dreamProgress: event.payload };
    }

    case "jobs.state": {
      // Replaced whole, like the memory explorer and the journal: every job command is answered
      // with a fresh snapshot, so two windows and a late reconnect all repaint from the same truth.
      // The run log arrives in this frame rather than as its own event because the rows are the
      // backend's, and a page that assembled them from deltas could end up with a log that
      // describes an order the clock never ran them in.
      return { ...base, jobs: event.payload };
    }

    case "queue.state": {
      // Replaced whole, like the job list and the journal (ADR-202): every queue command is
      // answered with a fresh snapshot, and a row's status changes under the engine's hands —
      // queued, paused, running, done — between one frame and the next, so no window may
      // assemble its own history of them. The announcements are deliberately NOT folded in
      // here: the surface says what *is*, the notices say *look now*, and a repaint must not
      // re-shout news this window has already dismissed.
      return { ...base, queue: event.payload };
    }

    case "queue.notice": {
      // One announcement (ADR-202): prepended, newest first, so the popup shows the freshest
      // news without scrolling; one entry per job, because a retried row's newer notice
      // replaces its older one rather than stacking; and bounded, because a page open across a
      // hundred finished jobs is not a page that wants a hundred popups — the rows are the
      // record, and this list only ever says "look now".
      const notice: QueueNoticeView = {
        queue_id: event.payload.queue_id,
        kind: event.payload.kind,
        sentence: event.payload.sentence,
        conversation_id: event.payload.conversation_id,
      };
      return {
        ...base,
        queueNotices: [
          notice,
          ...base.queueNotices.filter((n) => n.queue_id !== notice.queue_id),
        ].slice(0, MAX_QUEUE_NOTICES),
      };
    }

    case "documents.state": {
      // Replaced whole, like the job list and the journal: every documents command is answered
      // with a fresh snapshot, so two windows and a late reconnect all repaint from the same
      // truth — including whether a walk is running at all, which is the single-flight rule
      // made visible. (ADR-162.)
      //
      // And since ADR-167 it also **retires stale file pages**: the person's own clicking found
      // the list below a removed folder still showing that folder's files, because nothing ever
      // took the page away. A folder page whose root left the roster is now false in full — the
      // cascade deleted every row it could name — so it goes. A search page (root "") cannot be
      // checked root by root, so it goes whenever the roster *lost* a root at all: a withdrawn
      // folder cascaded its rows away under a search that still lists them. A roster that only
      // grew or reordered keeps the page — the search still stands for what it asked about.
      const nextRoots = new Set(event.payload.sources.map((source) => source.root));
      const lostARoot = (base.documents?.sources ?? []).some(
        (source) => !nextRoots.has(source.root)
      );
      const page = base.documentsFiles;
      const keepPage =
        page !== null &&
        (page.root === "" ? !lostARoot : nextRoots.has(page.root));
      return {
        ...base,
        documents: event.payload,
        documentsFiles: keepPage ? page : null,
      };
    }

    case "documents.files": {
      // Replaced, never merged: this is one page of a table that moves while a walk runs, and
      // an older page's rows are already false — a retirement mid-walk deletes rows the older
      // frame still paints. (ADR-162.)
      return { ...base, documentsFiles: event.payload };
    }

    case "documents.map": {
      // Replaced, never merged — the `documents.files` law at ball scale (ADR-170): this is one
      // scroll's answer about a collection that moves, and a frame from an older scroll paints
      // files a per-file remove has since unrowed. There is nothing to merge toward: the ask
      // that produced this frame replays on the next drawer open.
      //
      // The E4 epoch guard (2026-11-12 audit). Every `documents.map` task is spawned whole, so
      // the slow answer to an OLD ask can land after the fresh answer to the newest one, and the
      // frame carries no ask id — but since ADR-174/178 it carries its OWN receipts, and those
      // claims can be checked against the ask this page last sent (the `mapAsk` memory above). A
      // frame that CLAIMS a filter the last ask did not carry answers a press this screen is no
      // longer standing on — the classic arrival is the slow searched answer landing after a
      // plain reopen already painted its plain frame — and it is dropped, with the seq
      // bookkeeping consumed so the frame is never asked for again. Both claims are judged only
      // when the frame actually makes them: a frame that names NO filter under a filtered ask
      // is the fallback posture the echo law exists to SHOW, and hiding it would hide the
      // sentence. With no ask remembered at all the guard stays out of the way — the shipped
      // posture, which is also how another window's asks still reach this page: this window
      // never pressed them and has no memory to judge them by. The guard's stated limits: two
      // asks with identical parameters are indistinguishable to their frames, and the `layout`
      // echo is not judged — residuals of a design that refuses only what it can tell apart.
      const frame = event.payload;
      const ask = base.documentsMapAsk;
      if (
        ask !== null &&
        ((frame.searched !== "" && frame.searched !== ask.query) ||
          (frame.min_cosine != null && frame.min_cosine !== ask.minCosine))
      ) {
        // The drop answers SOME OTHER press (ADR-193): the fold changes nothing at all here,
        // and that includes the rebuild wait — this window's ask is still out there, and the
        // sentence stays true over the frame that is still on screen.
        return base;
      }
      return { ...base, documentsMap: frame, documentsMapPending: false };
    }

    case "documents.pick_folder": {
      // Replaced, never merged (ADR-172): two pending picks in one panel would be one add button
      // about to write the folder nobody looked at last. A cancel arrives here too — `root: ""`
      // with its own sentence, kept as framed so the panel can say "closed without choosing"
      // rather than invent a failure the wire never said. The fold writes nothing of its own:
      // the pick is inert, and the add press is what stands a folder up.
      return { ...base, documentsPick: event.payload };
    }

    case "pictures.save": {
      // The save answer, kept as framed (ADR-191): the sentence is the backend's — it names
      // the path IT wrote and counts the bytes AT the write — and the fold neither re-says it
      // nor re-counts it. The cancel arrives here too (`path: ""`), answered rather than
      // refused; the faults arrive as `command.failed` through the case that already speaks.
      return { ...base, pictureSaved: event.payload };
    }

    case "documents.progress": {
      // One boundary crossed, kept beside the surface rather than folded into it — the
      // `dream.progress` shape, for its stated reason: the frame restates the walk's own
      // counters, and a panel that painted them from deltas could draw a total the walk never
      // reported. (ADR-162.)
      //
      // A FAILED one also ends a map wait (ADR-193): a map refusal is not `command.failed` —
      // `_refuse` (rag/service.py:806-820) publishes exactly this frame with `status:
      // "failed"` and the sentence — so a wait left standing after a refusal would have the
      // rebuild note lying forever over a screen that is simply staying as it was. The frame
      // names no command, so one other documents press's refusal can release this mark early;
      // that imprecision is the `skillsSearching` precedent's own, and the two directions are
      // not equal: a note that vanishes early costs one glance, a note that never goes costs
      // a standing lie. A non-failed boundary frame says nothing about this ask and clears
      // nothing — a walk's per-file frames would take the note down mid-rebuild.
      return {
        ...base,
        documentsProgress: event.payload,
        ...(event.payload.status === "failed" ? { documentsMapPending: false } : {}),
      };
    }

    case "skills.state": {
      // Replaced whole, like the job list and the memory explorer: every skill command is answered
      // with a fresh snapshot, so two windows and a late reconnect all repaint from the same truth.
      // The budget and the injected/omitted counts ride along for the same reason — whether a skill
      // the person switched on actually reached the model is a fact about this process's turn, not
      // something this page can work out from the list.
      //
      // A snapshot is also the answer a confirmation was waiting for. The service publishes this
      // frame on a write that happened and stays silent on one that was refused, so a frame that
      // arrives while this page holds a draft it sent is the proof the draft is now a skill — and
      // only then does the draft go away.
      //
      // But the frame does not say which command caused it, so "a snapshot arrived" is not by itself
      // proof of *this* window's save. Another window's create, or any repaint that does not list the
      // drafted skill, would otherwise be read as the write landing and delete the text the person
      // typed. So the snapshot counts as proof only when it actually lists the drafted skill — matched
      // on its name, which is the skill's identity (the backend refuses a second skill with the same
      // one). Known imprecision, and in the safe direction: if the person edited the name before
      // confirming, this reducer still holds the model's original, so a save of edited text is not
      // recognised and the draft stays — the same "keep the draft, the person can act on it" rule as
      // `skills.rejected`. Losing a draft nobody meant to lose is the worse of the two errors.
      const drafted = base.skillProposal;
      const saved =
        base.skillProposalSaving &&
        drafted !== null &&
        event.payload.skills.some((skill) => skill.name.trim() === drafted.name.trim());
      // A fresh snapshot is also the answer a download was waiting for, and the only answer it gets:
      // the service publishes this frame after a fetch it completed and stays silent on one it
      // refused. Same known imprecision as `skillsDistilling` below — the frame does not say which
      // command caused it, so another window's edit can clear this window's "fetching…" early. The
      // cost is a button that becomes clickable again while a clone is still running, and the backstop
      // is the backend's own refusal of a second concurrent fetch, which arrives as a sentence in the
      // notice. Leaving the flag set instead would disable the control forever after any fetch.
      return {
        ...base,
        skills: event.payload,
        skillProposal: saved ? null : base.skillProposal,
        skillProposalSaving: saved ? false : base.skillProposalSaving,
        skillsFetching: null,
      };
    }

    case "skills.proposal": {
      // The confirmation step. Nothing was written to disk to produce this frame, and nothing on the
      // server is waiting for an answer: the panel's Confirm sends this text back as a
      // `skill.create`, so what the person read is what gets saved. Replacing any proposal still on
      // screen is right — one conversation, one question at a time, and the backend refuses a second
      // distillation while one is in flight.
      return {
        ...base,
        skillProposal: event.payload,
        // A new draft, so whatever send this page had in flight is no longer the thing on screen.
        skillProposalSaving: false,
        skillsNotice: null,
        skillsDistilling: false,
      };
    }

    case "skills.rejected": {
      // A skill command, or a distillation, that changed nothing. Kept as its own notice rather than
      // folded into the surface, because the surface is still correct — it is the *request* that
      // failed, and the panel has to say which one without pretending the list changed.
      //
      // This also ends the distillation wait, and that is a known imprecision rather than an error:
      // the frame does not say which command was refused, so a second window's bad prompt can clear
      // this window's "reading" flag early. The cost is a button that becomes clickable again while a
      // call is still running, and the backstop is the backend's own refusal of a concurrent
      // distillation — which arrives as another sentence in the same place. The alternative, leaving
      // the flag set, would disable the control forever after a refused distillation.
      // The draft stays on purpose. This is the frame that says nothing was written, and the person
      // in front of a refused create wants to fix the name or the prompt and press the button again —
      // which is only possible if the text they typed is still on the screen. See
      // `skillProposalSaving`.
      return {
        ...base,
        skillsNotice: event.payload,
        skillsDistilling: false,
        skillProposalSaving: false,
        // Ends the search wait and the download wait on the same imprecision as above: the frame names
        // the command it refused in `command`, but a search that was refused for another reason and a
        // download that was refused are the same shape here, and a wait that never ended would leave a
        // dead button. The rows the person was looking at stay on screen either way — a refused search
        // publishes nothing, so the page they have is the page they had.
        skillsSearching: false,
        skillsFetching: null,
      };
    }

    case "skills.search": {
      // The index's answer to *this* window's search. Deliberately not a surface and never replayed
      // (see the note on `SkillsSearch` in the protocol): the rows are a page of somebody else's index
      // at one moment, so a window that did not ask is not shown them, and a late window seeds from
      // nothing. Kept until the next search replaces it or the panel is closed, because the install is
      // a separate click and the person may have looked away between the two.
      //
      // The wait ends here whatever the payload says. An empty result with a note about an index this
      // build could not read is an answer, and the sentence is in the payload rather than in a notice.
      return { ...base, skillsSearch: event.payload, skillsSearching: false };
    }

    case "dream.report": {
      // The closing report of one run: the stage table, the counts, the briefing. A dry run's
      // report is the only place its candidates exist at all, so the panel that shows a dry run
      // reads this frame rather than the journal.
      return { ...base, dreamReport: event.payload };
    }
  }
}

function toolRow(payload: ToolStarted, turnId: string | undefined, seq: number, at: number): ToolCallView {
  return {
    id: `c_${turnId ?? "t"}_${payload.tool}_${seq}`,
    tool: payload.tool,
    server: payload.server,
    effect: payload.effect,
    argsSummary: payload.args_summary,
    turnId,
    startedAt: at,
  };
}

function closedRow(
  payload: ToolFinished,
  turnId: string | undefined,
  seq: number,
  at: number,
): ToolCallView {
  return {
    id: `c_${turnId ?? "t"}_${payload.tool}_${seq}_late`,
    tool: payload.tool,
    // Not guessed. The finished frame carries no server, and the first segment of a tool name is the
    // server's name only while that name has no underscore in it — see the field's note above.
    server: "",
    effect: payload.effect,
    argsSummary: "",
    turnId,
    startedAt: at,
    finishedAt: at,
    ok: payload.ok,
    durationMs: payload.duration_ms,
    error: payload.error,
    approval: payload.approval,
    // A call this page never saw begin still keeps its pictures. The screenshot is the one part of
    // the outcome a late window cannot reconstruct from anything else.
    images: payload.images?.length ? payload.images : undefined,
  };
}

/**
 * The answer box, opened by a picture rather than by a token (ADR-074).
 *
 * A screenshot the assistant took is part of the answer it was writing, and the person asked to see it
 * inside that answer rather than in the activity list under the conversation. The bytes stay on the
 * tool row — that is where they arrive, where a replay rebuilds them, and where the call that produced
 * them is named — but a picture has to be painted *in* something, and a turn that took a screenshot
 * before it said anything has no box yet: `token.delta` is what normally opens one.
 *
 * So the first picture of a turn opens the box, and the tokens that follow land in it, because
 * `token.delta` finds the assistant message by turn id. Three cases are left alone on purpose:
 *
 * * a **job** turn (`jobTurnIds`) — a run the clock started has no answer box in this conversation, and
 *   its screenshot belongs to the run's row rather than to the transcript;
 * * a turn with **no id at all** — nothing to attach the picture to, so its row keeps the picture (see
 *   `ToolActivity`) instead of the window losing it;
 * * a turn that **already has** a box, which is the ordinary case: a model that talks first and takes
 *   the screenshot second has been showing its answer since the first token.
 */
function openAnswerForPictures(
  state: MaximusState,
  turnId: string | undefined,
  seq: number,
  at: number,
): MaximusState {
  if (turnId === undefined || state.jobTurnIds.includes(turnId)) return state;
  if (state.messages.some((m) => m.role === "assistant" && m.turnId === turnId)) return state;
  return withMessages(state, [
    ...state.messages,
    {
      id: `a_pic_${seq}`,
      role: "assistant",
      text: "",
      turnId,
      // Still streaming: the turn is mid-flight, and the caret is the honest reading of a box whose
      // whole content so far is a picture taken on the way to an answer.
      streaming: true,
      startedAt: at,
    },
  ]);
}

/**
 * Whether this call's pictures belong in an answer box rather than on its activity row (ADR-074).
 *
 * One function, read by both surfaces: the transcript paints a picture inside the answer whose turn id
 * matches the call's, and the activity list suppresses exactly the calls this says true for. Written
 * once because the failure mode of writing it twice is not a crash — it is a screenshot painted twice,
 * or painted nowhere, which is what the person reported in the first place.
 */
export function picturesBelongInAnswer(call: ToolCallView, messages: ChatMessage[]): boolean {
  return (
    call.turnId !== undefined &&
    messages.some((m) => m.role === "assistant" && m.turnId === call.turnId)
  );
}

/**
 * How far a frame's own stamp may sit from this page's clock and still be believed.
 *
 * The sidecar and this window read the same system clock, so for a frame that arrived live the two
 * differ by the few milliseconds between the bus publishing it and the socket delivering it. The
 * window has to cover the one case where they legitimately differ by more: a reconnect's replay,
 * which hands over a frame the page never got, stamped when the backend asked. It must not be wide
 * enough to swallow a clock that disagrees — a stamp hours off is a different clock, and the
 * receipt time is the only one left to count from.
 *
 * A frame that fails that test therefore gets its countdown restarted at receipt, which paints an
 * approval this window received too late as a fresh one. That is a known, kept lie (ADR-151, judged
 * and not fixed): this window cannot tell an over-old replay from a disagreeing clock, and the same
 * window is what keeps live frames anchored. The lie is bounded to one interaction because the
 * backend answers an answered-too-late click honestly, `resolved: false`, whatever the countdown on
 * screen claimed — so what the person may lose is the countdown's accuracy, not the decision.
 */
const MAX_TRUSTED_FRAME_AGE_MS = 15 * 60_000;
/** Jitter allowed on a stamp that lands *after* this page read its own clock. */
const MAX_TRUSTED_CLOCK_JITTER_MS = 2_000;

function approvalRow(payload: ApprovalRequested, at: number, ts: string): ApprovalView {
  // The deadline belongs to the question, not to this page's arrival. `expires_in_s` is counted by
  // the backend from the moment it asked, so a countdown measured from the moment the frame reached
  // this window restarts a clock that has already been running: a socket that dropped for six
  // seconds in the middle of a twenty-second question would come back offering twenty, and the
  // person would watch a card they can no longer answer. The envelope's own `ts` is the instant the
  // backend stamped, which is the instant the countdown started.
  const stamp = Date.parse(ts);
  const anchored =
    Number.isFinite(stamp) &&
    stamp - at <= MAX_TRUSTED_CLOCK_JITTER_MS &&
    at - stamp <= MAX_TRUSTED_FRAME_AGE_MS;
  const askedAt = anchored ? stamp : at;
  return {
    approvalId: payload.approval_id,
    tool: payload.tool,
    server: payload.server,
    effect: payload.effect,
    argsSummary: payload.args_summary,
    reason: payload.reason,
    expiresInS: payload.expires_in_s,
    requestedAt: askedAt,
    deadlineAt: askedAt + payload.expires_in_s * 1000,
  };
}

/**
 * Fold a backend-confirmed change into the panel's copy of the settings.
 *
 * The frame carries three things and they get three different treatments:
 *
 * * `changed` moves the value this process is running with, and `source` with it — the person just
 *   set that through the panel.
 * * `pending` is every value waiting for the next launch, and it is folded over **every** row rather
 *   than over the rows this patch touched. That is not tidiness: a withdrawal — putting a row back to
 *   what the process already runs with — stages nothing and changes nothing, so it has no delta to
 *   carry, and presence in this map is the only thing that can clear a row that stopped being staged.
 *   `staged` (what this patch added) is deliberately not folded here — it is a subset of `pending`,
 *   and it exists on the wire for the notice, which has to describe *this* patch.
 * * A credential is never folded from a reported value, in either half.
 * * `rows` re-describes the paths this patch touched, and where it covers a row it **wins over the
 *   value fold**. A map of values cannot carry the fields of a description that move with the value —
 *   for a row whose stored value is a placeholder, what the process really uses and the patch that
 *   would put the built-in back — and folding a value into a description that kept those two from
 *   before the patch was drawing a prompt this process had just stopped using. Measured 2026-11-01
 *   in the dev window: `settings changed: system_prompt=''` in the log, 505 characters of the old
 *   prompt still in the box.
 *
 * `source` stays as it was for a row that only gained a staged value: the running value is still
 * wherever it came from, and labelling it "yours" would describe a change this process has not made.
 */
/**
 * Did this patch move a row that decides which inference endpoint this process dials (ADR-076)?
 *
 * The rows that do are the `llm.` ones — the URL, the model, the credential. A patch to `voice.*`
 * leaves a probe answer standing, because the thing it measured has not moved; a patch to
 * `llm.base_url` does not, because the answer on screen is then about a server this panel may have
 * just replaced. Secrets count even though their values never cross the wire: setting a key changes
 * what the same URL answers.
 */
function touchedLlmSettings(report: SettingsUpdated): boolean {
  return pathsInPatch(report).some((path) => path.startsWith("llm."));
}

/**
 * Did this patch move a row that decides which vector database this process dials (ADR-196)?
 *
 * The `llm.` predicate's law at the second door, with one extra width: every `rag.` row counts,
 * including `rag.enabled` and the timeout rows — the answer on screen was dialed under the
 * configuration this patch moved, restart-required or not, and the panel showing a stale green
 * under a moved switch is the same lie in a different dress. `pending` still does not count: it
 * travels on every frame, and dropping on it alone would forget a standing answer every time a
 * second window staged a `rag.` row for the next launch.
 */
function touchedRagSettings(report: SettingsUpdated): boolean {
  return pathsInPatch(report).some((path) => path.startsWith("rag."));
}

/** The paths THIS patch named: its changed and staged keys, and the credential rows it touched. */
function pathsInPatch(report: SettingsUpdated): string[] {
  return [
    ...Object.keys(report.changed ?? {}),
    ...Object.keys(report.staged ?? {}),
    ...(report.secrets ?? []),
    ...(report.staged_secrets ?? []),
  ];
}

function applyChanges(current: SettingDescription[], report: SettingsUpdated): SettingDescription[] {
  const known = new Set(current.map((item) => item.path));
  const changed = report.changed ?? {};
  const pending = report.pending ?? {};
  // A credential arrives with an empty value and a mention in `secrets`, so the row's `value`
  // stays empty and only `has_value` moves. Folding the reported value in regardless would put the
  // key into this state — and from here into an input's `value` attribute, in a document that any
  // script in the webview can read. That is the leak the backend's masking exists to close, and a
  // fold that re-opened it would close the door and leave the window.
  const setNow = new Set(report.secrets ?? []);
  // The process re-described the paths it touched. Keyed by path, because the fold below visits every
  // row and only some of them were touched.
  const described = new Map((report.rows ?? []).map((item) => [item.path, item]));
  const next = current.map((item) => {
    const secret = item.secret === true;
    const applied = item.path in changed;
    const waiting = item.path in pending;
    const fresh = described.get(item.path);
    // A row that was staged and is not in the map any more still has to be visited: that is the
    // withdrawal, and clearing it is the whole reason this fold is wholesale. A fresh description is
    // a reason too — a patch can touch a row without staging or changing anything else about it.
    if (!applied && !waiting && item.has_pending !== true && fresh === undefined) return item;
    /*
     * A re-described row *is* the row, not a patch over the row it was.
     *
     * The frame is written with `exclude_none` (`events.build_event`), so a field the process no longer
     * has is *absent* from it rather than null — measured 2026-11-01, the row for a cleared standing
     * instruction arrives carrying `effective, has_pending, has_value, live, option_notes, options,
     * patchable, path, secret, source, value` and no `restore` at all. Merged over the old row, that
     * absence keeps the `restore` the previous frame sent, and that is exactly what the dev window
     * showed at 18:03:01: the clear reached the process (`settings changed: system_prompt=''`), the box
     * refilled with the built-in wording, and the row went on offering `default` — a button whose patch
     * changes nothing, which is the one thing this control is documented never to be. The same absence
     * would strand a `warning`, a `restart_reason` or an `effective` the process has stopped claiming.
     *
     * A secret row is masked by the backend's own `describe()`, so taking its description whole cannot
     * put a key in this state any more than the fold below could.
     */
    const replaced = fresh ?? item;
    return {
      ...replaced,
      ...(applied && fresh === undefined
        ? {
            // A secret row keeps its empty value even if a frame carried one: the masking on the
            // wire is the backend's job, and this fold is the half that has to hold up on its own.
            value: secret ? "" : changed[item.path],
            source: "settings" as SettingSource,
            ...(secret ? { has_value: setNow.has(item.path) } : {}),
          }
        : {}),
      // Presence in the map is the fact, not truthiness: `false` and `""` are values a person can
      // stage, and a row that read them as "nothing waiting" would hide the change that is.
      has_pending: waiting,
      pending: waiting ? (secret ? "" : pending[item.path]) : undefined,
    };
  });
  for (const [path, value] of Object.entries(changed)) {
    if (known.has(path)) continue;
    // A backend that re-describes what it touched hands this page a row for a path it had never
    // seen; one that does not leaves it a value with no description of the field it belongs to.
    next.push(described.get(path) ?? { path, value, source: "settings", live: true });
  }
  for (const [path, value] of Object.entries(pending)) {
    if (known.has(path)) continue;
    // Nothing described this row, so nothing here knows what the process runs with. `undefined`
    // rather than a plausible default, and the panel prints "not reported" for it: the staged value
    // is the only half this frame actually carries. A backend that stages a path it never described
    // would be the bug, and this is what it looks like from here.
    next.push({
      path,
      value: undefined,
      source: "settings",
      live: false,
      patchable: true,
      pending: value,
      has_pending: true,
    });
  }
  return next;
}

/**
 * A stored row becomes a transcript entry. `state` decides how it reads: the log holds the
 * raw text, so a truncated answer is *marked* here rather than shipped with a marker baked
 * into copy the user never saw.
 */
function storedMessage(row: TranscriptMessage, index: number, at: number): ChatMessage {
  const parsed = Date.parse(row.created_at);
  return {
    id: `s_${row.turn_id ?? "t"}_${index}`,
    role: row.role,
    text: row.text,
    turnId: row.turn_id,
    streaming: false,
    outcome: row.state === "complete" ? "ok" : row.state === "cancelled" ? "cancelled" : "failed",
    note:
      row.state === "cancelled"
        ? "response was interrupted"
        : row.state === "failed"
          ? "response did not finish"
          : undefined,
    startedAt: Number.isNaN(parsed) ? at : parsed,
    attachments: row.attachments?.length ? row.attachments : undefined,
    // Read off the disk again on this very load, not remembered from the day the turn ran: the log
    // stores what the model said, and a file deleted since is reported in `pictureProblems`.
    images: row.images?.length ? row.images : undefined,
    pictureProblems: row.picture_problems?.length ? row.picture_problems : undefined,
  };
}

/**
 * The calls a stored conversation made, in the shape the activity list draws (ADR-111).
 *
 * Every row arrives **closed**. There is no running state in the store: a call is on this list only
 * once the turn that made it settled, so `finishedAt` is set and nothing here can hang a "running…"
 * row over a process that has been gone for a day — the defect the `tool.parked` rule refuses for a
 * live window, applied to the restart path.
 *
 * `startedAt` and `finishedAt` both come from the row's `created_at`, which is when the turn was
 * *recorded* rather than when the call ran: the store keeps no per-call clock. The duration is the
 * runner's own measurement and is exact, which is why the row says how long the call took without
 * claiming to know when it started. An unparseable stamp falls back to this page's clock, exactly as
 * `storedMessage` does, so the ordering of a restored list matches the ordering the store wrote.
 *
 * The newest `MAX_ACTIVITY` survive, which is the same bound a live session draws under: a window
 * that reconnects sees the activity it would have been watching, not the first dozen calls of an old
 * turn. What fell off is still in the database — this is a display bound, and the store's own frame
 * bound (`TRANSCRIPT_TOOL_CALLS_LIMIT`) is what keeps the wire bounded.
 */
function storedToolCalls(rows: TranscriptToolCall[] | undefined, at: number): ToolCallView[] {
  if (!rows?.length) return [];
  return rows
    .map((row, index): ToolCallView => {
      const stamp = Date.parse(row.created_at);
      const when = Number.isNaN(stamp) ? at : stamp;
      return {
        id: `s_${row.turn_id}_${row.tool}_${index}`,
        tool: row.tool,
        // Read off the row, never guessed from the tool name — the same rule `closedRow` gives for a
        // call this page saw finish but never saw begin.
        server: row.server ?? "",
        effect: row.effect,
        argsSummary: row.args_summary ?? "",
        turnId: row.turn_id,
        startedAt: when,
        finishedAt: when,
        ok: row.ok,
        durationMs: row.duration_ms,
        error: row.error || undefined,
        approval: row.approval || undefined,
      };
    })
    .slice(-MAX_ACTIVITY);
}

/**
 * Whether this turn belongs to a scheduled job rather than to the person on screen.
 *
 * Only `turn.started` carries the marker, so the answer is "did this page see it start", and the
 * list that remembers is bounded. A turn that started before this page connected and whose
 * `turn.started` was not replayed is therefore not recognised — which is the safe direction to fail
 * in: its streamed text lands in the transcript, where it is visible and labelled by its own
 * `turn.started`-less state, rather than silently vanishing. The run row is the record either way.
 */
function isJobTurn(state: MaximusState, turnId: string | undefined): boolean {
  return turnId !== undefined && state.jobTurnIds.includes(turnId);
}

/**
 * Is this a queue worker's turn (ADR-202)? The same bounded-list caveat as `isJobTurn` —
 * a turn whose `turn.started` this page never saw is not recognised, which fails toward the
 * text landing visibly in the transcript rather than vanishing.
 */
function isQueueTurn(state: MaximusState, turnId: string | undefined): boolean {
  return turnId !== undefined && state.queueTurnIds.includes(turnId);
}

/** Fold one streamed chunk into the running job's answer. */
function appendJobStream(
  state: MaximusState,
  turnId: string,
  text: string,
): MaximusState {
  const current = state.jobStream?.turnId === turnId ? state.jobStream : { turnId, text: "", truncated: false };
  if (current.truncated) return { ...state, jobStream: current };
  const next = current.text + text;
  // Cut here rather than drawing an ever-growing answer: the finished row carries the backend's own
  // capped text, and a page that held every token of a runaway stream would be a tab that ran out
  // of memory showing a run the user cannot cancel fast enough.
  const truncated = next.length > MAX_JOB_STREAM_CHARS;
  return {
    ...state,
    jobStream: {
      turnId,
      text: truncated ? next.slice(0, MAX_JOB_STREAM_CHARS) : next,
      truncated,
    },
  };
}  // fmt: skip

function closeTurn(
  state: MaximusState,
  turnId: string | undefined,
  finish: FinishReason | "cancelled" | "error",
  at: number,
  note: string | undefined,
  pictures?: { images?: ToolImage[]; problems?: string[] },
): MaximusState {
  const outcome: ChatMessage["outcome"] =
    finish === "stop" || finish === "length" || finish === "tool_calls"
      ? "ok"
      : finish === "cancelled"
        ? "cancelled"
        : "failed";

  const index = state.messages.findLastIndex(
    (m) => m.role === "assistant" && (turnId === undefined || m.turnId === turnId),
  );

  let messages = state.messages;
  if (index !== -1) {
    messages = [...state.messages];
    const message = messages[index];
    messages[index] = {
      ...message,
      streaming: false,
      outcome,
      // `??` rather than a ternary on the outcome: a completed-but-truncated turn has a
      // note to carry, and an ordinary completion has none and must keep whatever was there.
      note: note ?? message.note,
      // The pictures ride the frame that closes the turn. Kept only when that frame carried some,
      // for the same reason as the note: a reconnect can deliver a terminal frame for a turn whose
      // pictures this page already has, and blanking them would take a chart off a screen that is
      // still showing it.
      images: pictures?.images?.length ? pictures.images : message.images,
      pictureProblems: pictures?.problems?.length ? pictures.problems : message.pictureProblems,
      endedAt: at,
    };
  } else if (outcome === "cancelled" && turnId !== undefined) {
    // Stopped before the first token: there is no answer to show, but the turn did happen
    // and really was stopped. Mark the prompt, or the transcript reads as though the click
    // did nothing — which is what a Stop pressed in the first instants used to look like.
    const position = state.messages.findLastIndex(
      (m) => m.role === "user" && m.turnId === turnId,
    );
    if (position !== -1) {
      messages = [...state.messages];
      messages[position] = {
        ...messages[position],
        outcome: "cancelled",
        note: note ?? messages[position].note,
        endedAt: at,
      };
    }
  } else if (outcome === "failed" && turnId !== undefined && state.activeTurnId === turnId) {
    // Failed before a single token arrived: show the failure in the transcript too.
    messages = [
      ...state.messages,
      {
        id: `a_fail_${state.lastSeq}`,
        role: "assistant",
        text: "",
        turnId,
        streaming: false,
        outcome: "failed",
        note,
        startedAt: at,
        endedAt: at,
      },
    ];
  }

  // A terminal event for a *different* turn — a rejected submit, or a replayed event from
  // a turn that already ended — must not end the turn that is actually running.
  const matches = turnId === undefined || state.activeTurnId === turnId;
  // The one place this function lets a list out, so the ceiling is applied once here rather than at
  // each of the three branches above — two of which copy without growing.
  const capped = withMessages(state, messages);
  return matches ? { ...capped, activeTurnId: null, phase: null } : capped;
}

/**
 * Ends every answer this page still believes is arriving.
 *
 * A turn's own end frame is what normally clears the flag (see `finishTurn` above), and after the
 * process behind the socket has been replaced no such frame is coming for the turn that died there.
 * A message left `streaming` renders as an answer still being typed — a caret over text nobody is
 * producing — so the hello from the new process closes it. The text itself is untouched: this says
 * "that stopped", not "that never happened".
 */
function closedStreams(messages: ChatMessage[]): ChatMessage[] {
  if (!messages.some((message) => message.streaming)) return messages;
  return messages.map((message) => (message.streaming ? { ...message, streaming: false } : message));
}

/** What the core should be doing. Derived, never stored, so it cannot drift. */
export type CoreState =
  | "booting"
  | "idle"
  | "queued"
  | "thinking"
  | "writing"
  | "executing"
  | "error"
  | "offline";

export function deriveCoreState(state: MaximusState): CoreState {
  if (state.link.state !== "open") {
    return state.link.state === "connecting" || state.link.state === "retrying"
      ? "booting"
      : "offline";
  }
  if (state.failure) return "error";
  if (state.health?.state === "offline") return "offline";
  if (state.phase) return state.phase;
  // The server holding its one slot for someone else is a wait, not a fault. Rendering it
  // as an error made the core read FAULT while everything was working.
  if (state.health?.state === "queued") return "queued";
  if (state.health && state.health.state !== "connected") return "error";
  return "idle";
}

/** True while the backend is mid-turn, which is what enables the stop control. */
export function isBusy(state: MaximusState): boolean {
  return state.activeTurnId !== null;
}

/** The microphone as one object: hello's snapshot plus the latest live transition. */
export interface VoiceView {
  available: string[];
  state: VoiceState;
  devices: string[];
  /** The device the backend will pick when nobody names one. Absent means it does not know. */
  defaultDevice?: string;
  voices: string[];
  problems: string[];
  /** What the engine reports as its own language. Not what the user picked — see `speechLanguage`. */
  language?: string;
  /**
   * Which recogniser answers — `system:…` or `whisper:…`. Absent means speech input is off or
   * this build did not say, which the status bar draws differently from a language gap: a
   * Whisper pipeline with detection left on has no single language to name before anyone
   * speaks, and that is a working microphone.
   */
  recognizer?: string;
  /**
   * The language the conversation is pinned to, as the user set it. Absent means nobody pinned
   * one, which the chip draws as "detect" rather than as a missing value.
   */
  speechLanguage?: string;
  /**
   * The languages this machine can speak, from the locales its own synthesiser reported. The
   * dropdown's only source: a list written into the UI would offer languages this machine will
   * not pronounce. Empty means the voice host reported no locales at all.
   */
  spokenLanguages: string[];
  /** Which voice will read an answer in `speechLanguage`; absent means the machine's default. */
  speechVoice?: string;
  /**
   * Whether this process routes speech through a wake word (ADR-048). `false` also covers a
   * backend that predates the field: "no wake word" and "this backend never said" draw the same
   * chip, because both mean every utterance the recogniser answers is a request.
   */
  wakeEnabled: boolean;
  /** The phrases that open an exchange, spelled the way the configuration spells them. */
  wakeWords: string[];
  /** The phrases that close one. Both languages ride along: the recogniser picks the language. */
  sleepWords: string[];
  /**
   * Past the wake word and before the stop phrase, so the next sentence is a request with no
   * name in front of it. Always `false` while the microphone is shut, whatever the last wake
   * frame said — a closed device is not waiting for anything.
   */
  armed: boolean;
  /**
   * Seconds of silence that put an armed microphone back to standby. **0 means there is no such
   * window** — the exchange stays open until the stop phrase is said, which is the arrangement
   * the person at the machine asked for (ADR-048's amendment). Absent when no wake word is
   * configured, which is the same reading as the backend's: there is no window to count.
   */
  wakeTimeoutS?: number;
  device?: string;
  detail?: string;
}

/**
 * Fold the voice surface and its live state together, or report that there is no surface.
 *
 * Null means this build has no voice pipeline, which is what stops the UI drawing a
 * microphone that would only fail. It is deliberately not `{ state: "off" }`: "there is no
 * microphone here" and "the microphone is shut" are different sentences, and the second one
 * invites a click that the first one forbids.
 */
export function deriveVoice(state: MaximusState): VoiceView | null {
  const snapshot = state.voice;
  const live = state.voiceState;
  if (snapshot === null && live === null) return null;

  const base: VoiceView = snapshot
    ? {
        available: snapshot.available,
        state: snapshot.state,
        devices: snapshot.devices,
        // Read with the wire's spelling and renamed here. `snapshot.defaultDevice` was the
        // snake_case field under a camelCase name, so it was always undefined and the status
        // bar's "will use the Windows default" line was unreachable — the one bug this fold
        // could not see from the inside.
        defaultDevice: snapshot.default_device,
        voices: snapshot.voices,
        problems: snapshot.problems,
        language: snapshot.language,
        recognizer: snapshot.recognizer,
        speechLanguage: snapshot.speech_language,
        spokenLanguages: snapshot.spoken_languages,
        speechVoice: snapshot.speech_voice,
        // The wake word as this process runs it. `?? false` and `?? []` are for a backend older
        // than the field, and they read as the same sentence the older backend meant: no wake
        // word, every utterance a request.
        wakeEnabled: snapshot.wake_enabled ?? false,
        wakeWords: snapshot.wake_words ?? [],
        sleepWords: snapshot.sleep_words ?? [],
        armed: snapshot.armed ?? false,
        wakeTimeoutS: snapshot.wake_timeout_s,
      }
    : {
        available: [],
        state: "off",
        devices: [],
        voices: [],
        problems: [],
        spokenLanguages: [],
        wakeEnabled: false,
        wakeWords: [],
        sleepWords: [],
        armed: false,
      };

  const folded: VoiceView =
    live === null
      ? base
      : {
          ...base,
          state: live.state,
          // `device` and `language` fall back rather than overwrite: a state frame is about the
          // transition, and the recogniser's language in particular is only carried when it
          // changed.
          device: live.device ?? base.device,
          language: live.language ?? base.language,
          detail: live.detail,
        };

  // The last wake moment wins over the surface snapshot, because it is the newer of the two in
  // every case the backend produces: it publishes the moment first and the refreshed surface
  // after, and the two always agree about `armed`. The moment is what makes the chip flip the
  // instant the name is heard rather than at the next surface frame, which for a wake word may
  // never come.
  //
  // A shut microphone overrides both. The backend resets the armed state when the device closes
  // and says so in a frame, but a window that connected after that has only the state frame —
  // and "wake · armed" over a closed microphone is the same lie as "listening" over a dead one.
  const moment = state.voiceWake;
  return {
    ...folded,
    armed: folded.state === "off" ? false : (moment?.armed ?? folded.armed),
  };
}

/**
 * Whether a microphone control can do anything here.
 *
 * Both halves are needed: a machine with a recogniser and no ffmpeg can transcribe a file it
 * already has but cannot capture one, and a button that opens nothing is a lie about the
 * machine. The strings come from the startup probe, never from a config file.
 */
export function canListen(voice: VoiceView | null): boolean {
  return (
    voice !== null &&
    voice.available.includes("voice.asr") &&
    voice.available.includes("voice.capture")
  );
}

/** Whether the assistant can talk back. Drives the `auto_speak` row in the settings panel. */
export function canSpeak(voice: VoiceView | null): boolean {
  return voice !== null && voice.available.includes("voice.tts");
}

/** True while the microphone is open, which is what makes the button a stop control. */
export function isListening(voice: VoiceView | null): boolean {
  return voice !== null && voice.state !== "off";
}

/**
 * Which command the microphone's own control should send, given what it is showing.
 *
 * Three answers, and the middle one is why this is a function rather than a ternary inside the
 * click handler. While the assistant is reading an answer aloud the chip says "speaking", and the
 * person looking at it wants the voice gone — not the microphone closed. `voice.stop` would take
 * the capture path down with the sentence and close the microphone they were about to speak into,
 * so in that one state the same click means something else. Every other state keeps the old
 * reading: an open microphone closes, a closed one opens.
 */
export function voiceToggleCommand(voice: VoiceView | null): Command {
  if (voice !== null && voice.state === "speaking") return { type: "voice.interrupt" };
  return isListening(voice) ? { type: "voice.stop" } : { type: "voice.start" };
}

/**
 * The shell surface as one object, camelCase like every other view here.
 *
 * Null means this build was never asked for a shell at all, which is what stops the status bar
 * drawing a control for a capability that does not exist in this process. A surface with
 * `available: false` is not null — it means a person asked for a shell and this machine has
 * nothing to run, and that gets a report rather than a button.
 */
export interface ShellView {
  available: boolean;
  enabled: boolean;
  /** True means the next command runs with no window anyone can watch. */
  headless: boolean;
  /** The executable's name as the backend found it. Absent means none was found. */
  shell?: string;
  cwd: string;
  timeoutS: number;
  maxOutputChars: number;
  running: number;
  problems: string[];
}

export function deriveShell(state: MaximusState): ShellView | null {
  const snapshot = state.shell;
  if (snapshot === null) return null;
  // Read with the wire's spelling and renamed here — the `default_device` bug in deriveVoice is
  // what this fold exists to prevent, not a stylistic preference.
  return {
    available: snapshot.available,
    enabled: snapshot.enabled,
    headless: snapshot.headless,
    shell: snapshot.shell,
    cwd: snapshot.cwd,
    timeoutS: snapshot.timeout_s,
    maxOutputChars: snapshot.max_output_chars,
    running: snapshot.running,
    problems: snapshot.problems,
  };
}

/**
 * The delegated-worker surface as one object, camelCase like every other view here (ADR-028).
 *
 * Null means this build has no worker layer at all, which is what keeps the tool-server panel from
 * describing a worker that cannot exist in this process. `armed: false` is not null: it means a
 * person asked for a worker and this build refused to start one.
 */
export interface DelegationView {
  available: boolean;
  enabled: boolean;
  entry: string;
  armed: boolean;
  connected: boolean;
  cwd: string;
  timeoutS: number;
  maxOutputChars: number;
  maxPerTurn: number;
  inference: string;
  problems: string[];
}

export function deriveDelegation(state: MaximusState): DelegationView | null {
  const snapshot = state.delegation;
  if (snapshot === null) return null;
  // Renamed here for the same reason `deriveShell` renames: the wire spells these snake_case, and a
  // component reading `timeoutS` off the payload would read `undefined` forever and nothing would
  // fail on either side of the socket.
  return {
    available: snapshot.available,
    enabled: snapshot.enabled,
    entry: snapshot.entry,
    armed: snapshot.armed,
    connected: snapshot.connected,
    cwd: snapshot.cwd,
    timeoutS: snapshot.timeout_s,
    maxOutputChars: snapshot.max_output_chars,
    maxPerTurn: snapshot.max_per_turn,
    inference: snapshot.inference,
    problems: snapshot.problems,
  };
}

/**
 * The browser half of the head switch (ADR-035), camelCase like every other view here.
 *
 * Null means this build has no browser capability at all. `available: false` is not null: it
 * means a browser was asked for and this machine has none, with the places it looked in
 * `problems`.
 */
export interface BrowserView {
  available: boolean;
  /**
   * Whether this build will drive a browser at all — `playwright` among its tool servers.
   * Separate from `available` on purpose: "this machine has a browser" and "this build will
   * open one" are two answers, and the chip draws itself from the second so it never offers to
   * show a window the configuration has already ruled out.
   */
  enabled: boolean;
  /** What the running server's command line says — the next window's actual visibility. */
  headed: boolean;
  /** What the switch asks for, which is not the same fact one line above. */
  wantedHeaded: boolean;
  /** The two disagree: a relaunch is owed, or was refused, and `problems` says which. */
  pending: boolean;
  browser?: string;
  browserPath?: string;
  browserSource?: string;
  runtime?: string;
  isolated: boolean;
  outputDir: string;
  problems: string[];
}

export function deriveBrowser(state: MaximusState): BrowserView | null {
  const snapshot = state.browser;
  if (snapshot === null) return null;
  return {
    available: snapshot.available,
    enabled: snapshot.enabled,
    headed: snapshot.headed,
    wantedHeaded: snapshot.wanted_headed,
    pending: snapshot.pending_restart,
    browser: snapshot.browser,
    browserPath: snapshot.browser_path,
    browserSource: snapshot.browser_source,
    runtime: snapshot.runtime,
    isolated: snapshot.isolated,
    outputDir: snapshot.output_dir,
    problems: snapshot.problems,
  };
}

/**
 * The one switch the status bar draws, over both surfaces it governs (ADR-035).
 *
 * The user asked for a single control: "show or hide shell or browser sessions". One setting
 * drives both, so one view carries both, and the chip cannot be drawn for one half while the
 * other half is invisible — which is how a switch ends up meaning two different things
 * depending on which window you happen to be looking at.
 */
export interface HeadView {
  /**
   * What the switch asks for, read from the half that is actually in force. A shell console is
   * decided per command, so a shell that is switched on and present on this machine answers for
   * both; a shell that is missing or switched off cannot answer, and the browser's wanted state
   * does instead. The browser half follows at the next launch either way, and `pending` says so.
   */
  headed: boolean;
  shell: ShellView | null;
  browser: BrowserView | null;
  /** At least one of the two here can actually be switched on this machine. */
  governed: boolean;
  /**
   * A browser server is running in the other mode, or the relaunch was refused. Gated on the
   * browser being a capability this build uses: a browser that was never going to open has
   * nothing pending, and an amber dot about it would be a warning about a non-event.
   */
  pending: boolean;
  /**
   * Why the chip is a report rather than a control, when it is. Empty when it is a control.
   * Computed here rather than in the component because this is where both halves are known:
   * "no shell" and "browser off" are different sentences and only one of them is fixable in
   * the shell settings.
   */
  report: string;
}

export function deriveHead(state: MaximusState): HeadView | null {
  const shell = deriveShell(state);
  const browser = deriveBrowser(state);
  if (shell === null && browser === null) return null;

  const shellSwitchable = shell !== null && shell.enabled && shell.available;
  const browserSwitchable = browser !== null && browser.enabled && browser.available;
  const missing: string[] = [];
  if (shell !== null && !shell.available) missing.push("no shell");
  else if (shell !== null && !shell.enabled) missing.push("shell off");
  if (browser !== null && !browser.available) missing.push("no browser");
  else if (browser !== null && !browser.enabled) missing.push("browser off");

  // Whichever half the switch can actually move decides the label. Preferring the shell whenever
  // one exists would make a build with `[shell].enabled = false` report the mode of a console it
  // never opens, and the chip would disagree with the browser window it is about to show.
  const headed =
    shell !== null && shellSwitchable
      ? !shell.headless
      : browser !== null
        ? browser.wantedHeaded
        : shell !== null
          ? !shell.headless
          : false;

  return {
    headed,
    shell,
    browser,
    governed: shellSwitchable || browserSwitchable,
    pending: browserSwitchable && browser !== null && browser.pending,
    report: missing.join(" · "),
  };
}

/**
 * Whether the head chip is a control or a report.
 *
 * Three things have to hold, and each rules out a different fake button: the process accepts
 * settings patches (a chip that reverts on click is worse than no chip), and at least one of
 * the two surfaces is switched on and actually present on this machine. Flipping the visibility
 * of a shell that was not found and a browser that was never configured changes nothing, and a
 * button that changes nothing is a claim about the machine that the backend did not make.
 */
export function canToggleHead(head: HeadView | null, canConfigure: boolean): boolean {
  return head !== null && canConfigure && head.governed;
}

/**
 * One card on the performance panel: the instant number, and the engine's own samples behind it.
 *
 * `value` is already a string because "no reading" and "a reading of zero" have to be different
 * things on screen: an empty string paints as a dash, and `0.0` paints as a number. Getting that
 * wrong is how a panel ends up claiming the machine idled at 0 t/s when nothing was running.
 */
export interface PerfCard {
  key: string;
  label: string;
  value: string;
  unit: string;
  /** A quieter second figure beside the first: "of 24.0", "of 480". Empty means none. */
  note: string;
  /** The engine's samples, oldest first. A null is a sample it did not take, kept as a gap. */
  series: (number | null)[];
  /** The top of the graph's scale when the quantity has a real one (percentages). */
  max: number | null;
  /** Why this is not a reading of right now — "last run", "idle". Empty means it is. */
  stale: string;
  tone: "ok" | "warn" | "info";
}

/** The performance panel as this page can honestly draw it. */
export interface PerfView {
  reachable: boolean;
  /** Why there are no numbers, in the engine's or the transport's own words. */
  detail: string;
  cards: PerfCard[];
  /** What the engine says it is doing, and which phase, in its own words. */
  state: string;
  phase: string;
  generating: boolean;
  model: string;
  version: string;
  gpuName: string;
  contextUsed: number | null;
  contextMax: number | null;
  contextPct: number | null;
  /** "last request" when the count came from the finished one rather than a running one. */
  contextStale: string;
  /** How much history the graphs hold, stated only as precisely as it is known. */
  windowLabel: string;
  latencyMs: number | null;
  /**
   * Which groups this engine measures, or `null` when the frame does not say — the shape a backend
   * older than the field sends, and the panel then draws every card, as it always did. An empty
   * list is the opposite claim, and the panel answers it with a sentence instead of a wall of
   * em dashes.
   */
  groups: MetricGroup[] | null;
  /**
   * One line naming what this engine reports and what it does not, in plain words: "ollama reports
   * token rates and the context window; no GPU, no machine readings, no sampled history". The
   * alternative is a panel of cards that each print a dash, which reads as "zero" or as "broken"
   * and never as "this engine was never asked".
   */
  measuresLabel: string;
  /** Who produced the numbers — the engine, or this application from its own request. */
  measuredBy: "engine" | "maximus";
  /** Which provider answered, as the backend named it. Empty when the frame does not say. */
  provider: string;
}

const EMPTY_SERIES: PerfSeries = {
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
};

/** A number for the screen, or the empty string when there is no number. Never a guessed zero. */
function shown(value: number | undefined, digits: number): string {
  return value === undefined || value === null ? "" : value.toFixed(digits);
}

/**
 * Which group each card belongs to. The backend sends the groups, not the fields, because the
 * question is a property of the engine ("does it measure GPUs at all") and a per-field answer would
 * be a guess about why a field is empty: a null can mean "not measured", "not yet" or "zero-ish and
 * the engine left it out", and only the engine knows which.
 */
const GROUP_OF: Record<string, MetricGroup> = {
  decode: "rates",
  prefill: "rates",
  gpu: "gpu",
  vram: "gpu",
  temp: "gpu",
  power: "gpu",
  cpu: "host",
  disk: "host",
  ram: "host",
  pcie: "host",
};

/**
 * The groups in the order a sentence names them, in the two registers that sentence needs: named as
 * something an engine *reports*, and named as something it does *not* — "no GPU" reads, "no the GPU"
 * does not.
 */
const GROUP_ORDER: MetricGroup[] = ["rates", "context", "gpu", "host", "history"];

const GROUP_WORDS: Record<MetricGroup, string> = {
  rates: "token rates",
  context: "the context window",
  gpu: "the GPU",
  host: "the machine's CPU, RAM and disk",
  history: "a sampled history",
};

const GROUP_SHORT: Record<MetricGroup, string> = {
  rates: "rates",
  context: "context",
  gpu: "GPU",
  host: "machine readings",
  history: "sampled history",
};

function list(words: string[]): string {
  if (words.length <= 1) return words[0] ?? "";
  return `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

/**
 * One honest line about what this engine reports.
 *
 * Written here rather than in the component because it is a claim about the wire, not a layout
 * choice: which groups exist, who measured them and which engine answered are all facts the frame
 * carries, and a second place restating them is a place that can disagree.
 */
function describeMeasures(
  groups: MetricGroup[] | null,
  measuredBy: "engine" | "maximus",
  provider: string,
): string {
  if (groups === null) return "";
  const who = provider || "This engine";
  if (groups.length === 0) {
    // The cloud case, and the one the user asked about: an API answers for a machine nobody can
    // see, so there is no instrument panel to read. Saying that beats drawing five empty cards.
    return `${who} reports no measurements of its own — an API answers for a machine this app cannot see`;
  }
  const named = GROUP_ORDER.filter((group) => groups.includes(group));
  const missing = GROUP_ORDER.filter((group) => !groups.includes(group));
  const said = list(named.map((group) => GROUP_WORDS[group]));
  const by =
    measuredBy === "maximus" ? " — measured from the request this app made, not by the engine" : "";
  if (missing.length === 0) return `${who} reports ${said}${by}`;
  const not = list(missing.map((group) => GROUP_SHORT[group]));
  return `${who} reports ${said}; no ${not}${by}`;
}

/**
 * Fold the engine's instrument panel into what the panel draws.
 *
 * Null means this page has no reading at all — no frame yet, or a backend that does not poll.
 * That is a different sentence from `reachable: false`, which means a backend did ask and the
 * engine did not answer, and the panel paints those differently: one shows nothing, the other
 * says who was asked and what came back.
 *
 * The labels, units and series follow the engine's own monitor tab, on purpose: the same number
 * on two screens should not disagree about what it is called.
 */
export function derivePerf(state: MaximusState): PerfView | null {
  const surface = state.perf;
  if (surface === null) return null;
  // Required by the contract, defaulted for the case the contract cannot guarantee: a frame from
  // a backend older than the graphs must paint cards with no line, not crash the page.
  const history = surface.history ?? EMPTY_SERIES;
  const generating = surface.engine_state === "generating";

  const cards: PerfCard[] = [
    {
      key: "decode",
      label: "decode",
      // While the engine is idle it reports no rate at all, and its request log still holds the
      // last finished request's. Showing that number unlabeled would be a claim about now.
      value: shown(surface.decode_tok_s, 1) || shown(surface.last_decode_tok_s, 1),
      unit: "t/s",
      note: surface.generated !== undefined ? `${surface.generated} tok` : "",
      series: history.decode_tok_s,
      max: null,
      stale: surface.decode_tok_s === undefined && surface.last_decode_tok_s !== undefined ? "last run" : "",
      tone: "info",
    },  // fmt: skip
    {
      key: "prefill",
      label: "prefill",
      value: shown(surface.prefill_tok_s, 0),
      unit: "t/s",
      note: surface.context_used !== undefined ? `${surface.context_used} tok in` : "",
      series: history.prefill_tok_s,
      max: null,
      stale: "",
      tone: "info",
    },
    {
      key: "gpu",
      label: "GPU load",
      value: shown(surface.gpu_util, 0),
      unit: "%",
      note: "",
      series: history.gpu_util,
      max: 100,
      stale: "",
      tone: "ok",
    },
    {
      key: "vram",
      label: "VRAM",
      value: shown(surface.vram_used_gib, 1),
      unit: "GiB",
      note: surface.vram_total_gib !== undefined ? `of ${surface.vram_total_gib.toFixed(1)}` : "",
      series: history.vram_used_gib,
      max: surface.vram_total_gib ?? null,
      stale: "",
      tone: "ok",
    },
    {
      key: "temp",
      label: "GPU temp",
      value: shown(surface.gpu_temp_c, 0),
      unit: "°C",
      note: "",
      series: history.gpu_temp_c,
      max: 100,
      stale: "",
      // 80 °C is where a card like this starts to be worth noticing; measured at 39-50 °C on
      // this machine while idle and 42 °C under generation, so the amber is a real signal and
      // not a permanent state.
      tone: surface.gpu_temp_c !== undefined && surface.gpu_temp_c >= 80 ? "warn" : "ok",
    },
    {
      key: "power",
      label: "Power",
      value: shown(surface.gpu_power_w, 0),
      unit: "W",
      note: surface.gpu_power_limit_w !== undefined ? `of ${surface.gpu_power_limit_w.toFixed(0)}` : "",
      series: history.gpu_power_w,  // fmt: skip
      max: surface.gpu_power_limit_w ?? null,
      stale: "",
      tone: "ok",
    },
    {
      key: "cpu",
      label: "CPU",
      value: shown(surface.cpu_pct, 0),
      unit: "%",
      note: "",
      series: history.cpu_pct,
      max: 100,
      stale: "",
      tone: "ok",
    },
    {
      key: "disk",
      label: "Disk read",
      value: shown(surface.disk_read_mb_s, 1),
      unit: "MB/s",
      note: surface.disk_write_mb_s !== undefined ? `w ${surface.disk_write_mb_s.toFixed(1)}` : "",
      series: history.disk_read_mb_s,
      max: null,
      stale: "",
      tone: "info",
    },
    {
      key: "ram",
      label: "RAM",
      value: shown(surface.ram_used_gib, 1),
      unit: "GiB",
      note: surface.ram_total_gib !== undefined ? `of ${surface.ram_total_gib.toFixed(1)}` : "",
      series: history.ram_used_gib,
      max: surface.ram_total_gib ?? null,
      stale: "",
      tone: "ok",
    },
    {
      key: "pcie",
      label: "PCIe",
      value: shown(surface.pcie_rx_mb_s, 0),
      unit: "MB/s",
      note: "",
      series: history.pcie_rx_mb_s,
      max: null,
      stale: "",
      tone: "info",
    },
  ];

  // Which cards this engine's frame entitles the panel to draw. `null` means the frame predates the
  // field and says nothing, so every card stays, exactly as before; a list is a claim about the
  // engine, and a card for a group it does not name would be a card about a thing this engine was
  // never asked about — a GPU temperature for a request that crossed the internet.
  const groups = surface.capabilities ?? null;
  const drawn =
    groups === null
      ? cards
      : cards.filter((card) => groups.includes(GROUP_OF[card.key] ?? "host"));
  // A group can be measured without ever being sampled over time: Ollama answers one request per
  // poll and keeps no ring buffer, so its rates are real and its sparklines would be invented.
  const sampled = groups === null || groups.includes("history");
  const visible = sampled
    ? drawn
    : drawn.map((card) => ({ ...card, series: [] as (number | null)[] }));

  const used = surface.context_used ?? null;
  const max = surface.context_max ?? null;
  const samples = sampled ? history.gpu_util.length : 0;
  const measuredBy = surface.measured_by === "maximus" ? "maximus" : "engine";
  const provider = surface.provider ?? "";

  return {
    reachable: surface.reachable,
    detail: surface.detail ?? "",
    cards: visible,
    state: surface.engine_state ?? "",
    phase: surface.phase ?? "",
    generating,
    model: surface.model ?? "",
    version: surface.version ?? "",
    gpuName: surface.gpu_name ?? "",
    contextUsed: used,
    contextMax: max,
    contextPct: used !== null && max !== null && max > 0 ? Math.round((used / max) * 1000) / 10 : null,
    contextStale: used !== null && !generating ? "last request" : "",  // fmt: skip
    // The engine never states how often it samples, so the window is only named when the backend
    // has actually compared two reads. Otherwise the count is all this page is entitled to say.
    windowLabel:
      samples === 0
        ? "no samples"
        : surface.window_s !== undefined
          ? `${samples} samples · about ${Math.round(surface.window_s)} s`
          : `${samples} samples`,
    latencyMs: surface.latency_ms ?? null,
    groups,
    measuresLabel: describeMeasures(groups, measuredBy, provider),
    measuredBy,
    provider,
  };
}

/** The tool surface, folded: what answered, what was offered, what was refused and why. */
export interface ToolView {
  servers: McpServerStatus[];
  tools: ToolOnOffer[];
  problems: string[];
  connected: string[];
}

/**
 * Fold the tool surface, or report that there is none.
 *
 * Null means this build has no tool stack — the same distinction as `deriveVoice`: "no
 * tools were configured for this process" and "tools are configured and this machine
 * refused them" are different sentences, and the second one has reasons attached.
 */
export function deriveTools(state: MaximusState): ToolView | null {
  const surface = state.tools;
  if (surface === null) return null;
  return {
    servers: surface.servers,
    tools: surface.tools,
    problems: surface.problems,
    connected: surface.servers.filter((server) => server.connected).map((server) => server.name),
  };
}

/**
 * One tool server as the panel draws it (ADR-036).
 *
 * `source` is the field the whole panel is organised around: `maximus` means this build wrote
 * the command line and the person may edit it, `browser` means this build assembled it from what
 * it measured, and `claude-user` / `claude-project` mean it came from another tool's
 * configuration — listed so its presence is not a mystery, never written to.
 */
/**
 * One advertised tool and the state of its switch (ADR-068).
 *
 * Three fields say three different things and the panel shows all of them: `enabled` is what the
 * person asked for, `offered` is what the backend put in front of the model, and `reason` names
 * what stands between them. A row that only carried the first would draw a switch for a tool the
 * classification table refused — a control that does nothing when it is clicked.
 */
export interface McpToolRowView {
  server: string;
  /** The name the server advertises, not the qualified one the model is offered. */
  tool: string;
  /** The protocol's five tiers, typed (ADR-157): this row's only writer is the map off the
   * frame's tool rows, which spell it the same way, and the tier picker's cost table indexes by it. */
  effect: ToolEffect;
  enabled: boolean;
  offered: boolean;
  /** `off`, `unclassified`, `code-execution`, `invalid schema`, or empty when nothing blocks it. */
  reason: string;
}

export interface McpServerView {
  name: string;
  command: string;
  args: string[];
  /**
   * `stdio` or `streamable-http` (ADR-133). The panel asks one question of it — is this a row this
   * app dials rather than starts — so a frame from a backend older than that change, which sends no
   * such field, reads as the local case rather than as a third one.
   */
  transport: string;
  /** The address a remote row is connected to. Empty for a row this app starts. */
  url: string;
  source: string;
  enabled: boolean;
  connected: boolean;
  tools: number;
  /** The pinned version a package runner was told to fetch. Empty means the command is a path. */
  package: string;
  /** A refusal or a state, in the backend's own words. Empty means nothing to say. */
  problem: string;
  /** Whether the panel may edit, enable or remove this entry. */
  editable: boolean;
  /**
   * Whether this build can check this row against the package index that owns it (ADR-088).
   *
   * Computed by the backend and not inferred here, because the answer is a fact about the command
   * line and not about the row's shape: a row whose command is an executable path has no release to
   * name (the path *is* its pin), a row found in another tool's configuration is not this build's to
   * rewrite, and the one read-only row it may update is the browser server it staged itself. A page
   * that guessed from `editable` would offer the control on exactly the rows that must be refused.
   */
  updatable: boolean;
  /** The *names* of its environment keys. Values never cross the socket. */
  envKeys: string[];
  /** The *names* of the request headers a remote row sends (ADR-133). Same rule: never the values. */
  headerKeys: string[];
  note: string;
  /**
   * The two rate-limit numbers on this row, as the backend has them (ADR-091): calls allowed at the
   * same moment, and the floor in milliseconds between the moments two calls may start. Both zero
   * means unlimited, which is also what a read-only row says — the backend has no file of its own to
   * write a number into for a server another tool declared.
   *
   * Held as the backend sent it rather than as the input box shows it, so a row repaints to what is
   * on disk and not to whatever was last typed into it.
   */
  maxConcurrent: number;
  minGapMs: number;
  /**
   * Whether this row's "Head" switch is on: may this server act while the person is watching
   * (ADR-092, ADR-110)? For an ordinary row false is the shipped state — the grant is the list whose
   * absence is the decision, so a server added next week arrives blocked rather than open. For a row
   * where `headExempt` is true the backend reads the opposite list, so an untouched watched surface
   * arrives **on**. The panel draws the switch either way and never has to know which of the two it
   * is looking at; `headExempt` travels with it so the click can name the right list.
   */
  headAllowed: boolean;
  /**
   * Whether this row is one of the watched surfaces — the browser window this build opened, or any
   * server acting on the desktop (ADR-092, re-read by ADR-110). It no longer means the chip cannot
   * speak for the row: every row has a "Head" switch now. It means the row **starts allowed**, and
   * it is what decides which of the two lists in the file a click writes.
   */
  headExempt: boolean;
  /**
   * The tools this server advertised to a process that is connected right now, each with its
   * switch (ADR-068). Empty for a server that never connected — there is nothing to name, and an
   * empty menu must not be readable as "this server offers nothing". `tools` above stays the
   * advertised *count* the backend reports, which is a fact about the session rather than a list.
   */
  toolRows: McpToolRowView[];
  /**
   * The last update answer this window received *for this row*, or null (ADR-088).
   *
   * Matched by name here rather than drawn once at the top of the panel, because the sentence is
   * about one row: "npm names 0.0.84 and this row runs 0.0.83" belongs under the row it describes,
   * beside the control that asked. A receipt for a row that has since left the list simply stops
   * being drawn — which is the right outcome, not a leak.
   */
  update: McpUpdateHeld | null;
  /** True while the backend is working on this row's update. See `MaximusState.mcpUpdating`. */
  updating: boolean;
}

/**
 * The tool-server panel, folded: the definitions, what came of each one, and what the last
 * change did.
 *
 * Null means this build has no server panel at all — no definitions file and nothing resolved —
 * which is what keeps an "add a server" form from being drawn over a build with nowhere to write.
 * An empty list is not null: it means the file exists and is empty, and that is a state the
 * panel can act on.
 */
export interface McpPanelView {
  servers: McpServerView[];
  /** Problems with the *definitions file*. Per-server failures ride on each entry. */
  problems: string[];
  /** The file the panel writes, so it can name what it changed. */
  path: string;
  /** `live`, `restart`, `grant` or `""` — four different promises, and the panel says which one. */
  applied: string;
  /**
   * Rows this build was told to remove, and so is neither listing nor starting (ADR-081). The
   * panel draws them under the list with the one control that puts a row back, because a removal
   * nobody can undo is a control that has to be answered by editing a file.
   */
  dismissed: string[];
  /** The last change and what came of it, or null when nothing has been changed yet. */
  notice: McpNotice | null;
  /**
   * The last registry answer this window received, or null when it has not asked (ADR-082).
   *
   * Not filtered or re-sorted here: the backend already dropped the entries this build can neither
   * start nor dial and put its own refusal sentence on the rows it kept, and a second opinion in the
   * page would be a second authority over what may run.
   */
  catalog: McpCatalogHeld | null;
  /** True between the search click and the frame — see `mcpSearching`. */
  searching: boolean;
  /** How many entries this build owns, which is what the add form and the edit controls count. */
  owned: number;
  connected: string[];
  /** Entries with something to say about themselves — a refusal, a disable, a failure. */
  troubled: string[];
}

export function deriveMcp(state: MaximusState): McpPanelView | null {
  const surface = state.mcp;
  if (surface === null) return null;
  // The rows arrive as one flat list because the backend reads them out of the registry, which
  // knows servers in any order; they are grouped here so each one is drawn under its own server.
  const rows: McpToolRowView[] = surface.tools.map((row) => ({
    server: row.server,
    tool: row.tool,
    effect: row.effect,
    enabled: row.enabled,
    offered: row.offered,
    reason: row.reason,
  }));
  // One receipt, and the row it belongs to. Held for the whole panel and matched by name below, so
  // a row that is not on screen cannot be handed an answer that was written about something else.
  const receipt = state.mcpUpdate;
  const servers: McpServerView[] = surface.servers.map((entry) => ({
    name: entry.name,
    command: entry.command,
    args: [...entry.args],
    transport: entry.transport,
    url: entry.url,
    source: entry.source,
    enabled: entry.enabled,
    connected: entry.connected,
    tools: entry.tools,
    toolRows: rows.filter((row) => row.server === entry.name),
    package: entry.package,
    problem: entry.problem,
    editable: entry.editable,
    updatable: entry.updatable,
    envKeys: [...entry.env_keys],
    headerKeys: [...entry.header_keys],
    note: entry.note,
    maxConcurrent: entry.max_concurrent,
    minGapMs: entry.min_gap_ms,
    headAllowed: entry.head_allowed,
    headExempt: entry.head_exempt,
    update: receipt !== null && receipt.name === entry.name ? receipt : null,
    updating: state.mcpUpdating === entry.name,
  }));
  return {
    servers,
    problems: [...surface.problems],
    path: surface.path,
    applied: surface.applied,
    dismissed: [...surface.dismissed],
    notice: state.mcpNotice,
    catalog: state.mcpCatalog,
    searching: state.mcpSearching,
    owned: servers.filter((entry) => entry.editable).length,
    connected: servers.filter((entry) => entry.connected).map((entry) => entry.name),
    troubled: servers.filter((entry) => entry.problem !== "").map((entry) => entry.name),
  };
}

/**
 * Whether this build keeps tool-server definitions of its own.
 *
 * A capability and not an inference from the list being non-empty: a build that only inherited
 * another tool's servers has a list full of entries it may not add to. The backend says which
 * build this is, in `hello.capabilities`.
 */
export function canOwnServers(state: MaximusState): boolean {
  return state.hello?.capabilities.includes("mcp") ?? false;
}

/**
 * Whether this build can search the public MCP registry (ADR-082).
 *
 * A second capability rather than a reading of `canOwnServers`, because the two are answered by
 * different things: the first says this process has a definitions file to write to, the second says
 * it also wired in the lookup that reaches the registry. A build with the file and no lookup — an
 * offline deployment, or one built before this feature — gets the form and not the search box, which
 * is the honest pair: a search control that answers nothing is worse than no search control.
 */
export function canSearchRegistry(state: MaximusState): boolean {
  return state.hello?.capabilities.includes("mcp.registry") ?? false;
}

/**
 * Whether this build can take a whole `.mcpb` bundle file and make a row out of it (ADR-154).
 *
 * A third capability answered by a third thing: the process has a definitions file to write the
 * landed row into *and* a directory to unpack the bundle into — a bundle that unpacked with
 * nowhere to be written down would leave code on disk and no server, the one outcome the whole
 * design exists to prevent. It deliberately does not ride on `mcp.registry`: the file reaches the
 * panel from the person's own picker as easily as from a search hit, and the backend's hello says
 * exactly this, so hiding *install from file* on a build with no search would hide a control that
 * answers fine.
 */
export function canInstallBundles(state: MaximusState): boolean {
  return state.hello?.capabilities.includes("mcp.bundles") ?? false;
}

/**
 * Whether this build can stage a tool's effect tier from the panel (ADR-157).
 *
 * A fourth capability on the same panel, answered by the two things a tier write actually needs:
 * a settings file to stage the `[mcp].classify` line into, and the advertised-tool surface whose
 * rows name the tools a classification may speak for. It rides on neither of the other three:
 * a build that inherited every definitions file can still classify a tool it is listing, and a
 * build with no settings service has nothing to stage into — the backend refuses the command
 * either way, and a picker that only ever produced a refusal is the control this doctrine keeps
 * hiding.
 */
export function canClassifyTools(state: MaximusState): boolean {
  return state.hello?.capabilities.includes("mcp.classify") ?? false;
}

/**
 * The dream journal, folded into the three states the panel actually draws.
 *
 * `state` is deliberately not a boolean: "dream mode is off", "dream mode is armed for 03:30
 * and has nothing to read" and "a job is running now" need different words on screen, and a
 * panel that collapsed the first two would tell the user their assistant is thinking when it is
 * not. The counts come from the backend's own `counts` map, because a number the UI computed by
 * filtering a truncated list is a number that changes when the list is truncated.
 */
export interface DreamView {
  state: "off" | "armed" | "running";
  schedule: string;
  nextRunAt?: string;
  idleOnly: boolean;
  dryRun: boolean;
  autoCommit: boolean;
  /** Whether a run the clock missed is made up at the next launch. */
  catchUp: boolean;
  runningJobId: string | null;
  /** The stage this page last saw a running job on, or null when it has not seen one. */
  stage: DreamStage | null;
  stageItems: number;
  pending: number;
  conflicts: number;
  duplicates: number;
  /** Episodes read by no run yet — what tonight's job will look at. */
  unconsolidated: number;
  jobs: DreamJobSummary[];
  proposals: DreamProposal[];
  /**
   * The journal cut the list short. The counts above stay true — they are the backend's — but
   * the rows below may be fewer, and a panel that listed 3 of 40 proposals without saying so
   * would read as "these are all the memories it found".
   */
  truncated: boolean;
  report: DreamReport | null;
  problem: string | null;
}

/** Fold the journal, or report that this build has no dream layer at all. */
export function deriveDream(state: MaximusState): DreamView | null {
  const surface = state.dream;
  if (surface === null) return null;
  const counts = surface.counts;
  return {
    state: surface.running_job_id
      ? "running"
      : surface.enabled
        ? "armed"
        : "off",
    schedule: surface.schedule,
    nextRunAt: surface.next_run_at,
    idleOnly: surface.idle_only,
    dryRun: surface.dry_run,
    autoCommit: surface.auto_commit,
    catchUp: surface.catch_up,
    runningJobId: surface.running_job_id ?? null,
    stage:
      surface.running_job_id && state.dreamProgress?.job_id === surface.running_job_id
        ? state.dreamProgress.stage
        : null,
    stageItems:
      surface.running_job_id && state.dreamProgress?.job_id === surface.running_job_id
        ? state.dreamProgress.items
        : 0,
    pending: counts["proposal_pending"] ?? 0,
    conflicts: counts["proposal_conflict"] ?? 0,
    duplicates: counts["proposal_duplicate"] ?? 0,
    unconsolidated: counts["episodes_unconsolidated"] ?? 0,
    jobs: surface.jobs,
    proposals: surface.proposals,
    truncated: surface.truncated,
    report: state.dreamReport,
    problem: surface.problem ?? null,
  };
}

/**
 * The Jobs panel's paint, folded into the states it actually draws.
 *
 * `state` is not a boolean, for the reason `DreamView` gives: "the clock is held back by
 * `[jobs].enabled`", "no job is defined", "jobs are defined and none is due" and "a run is
 * happening now" are four sentences, and a panel that collapsed the first two would tell someone
 * their schedule is working when it is not. The counts come from the backend's own map, because a
 * number this page computed by filtering a truncated run list is a number that changes when the
 * list is truncated.
 */
export interface JobsView {
  state: "off" | "idle" | "scheduled" | "running";
  /** Whether this build armed the clock at launch. */
  enabled: boolean;
  /** Whether a run waits for the assistant to be idle before it starts. */
  idleOnly: boolean;
  /** Whether an occurrence this machine slept through is made up at the next chance. */
  catchUp: boolean;
  jobs: JobDefinition[];
  runs: JobRun[];
  counts: { jobs: number; enabled: number; runs: number; failed: number };
  /** The soonest next run across the enabled jobs, or null when nothing is owed. */
  nextRunAt: string | null;
  /** The run this process says is in flight, when its row is in this frame. */
  runningRun: JobRun | null;
  /**
   * The answer the running turn is streaming, and only when the running run is the turn it
   * belongs to. A stream from a run that has since finished is dropped here rather than left for
   * the component to notice.
   */
  stream: { turnId: string; text: string; truncated: boolean } | null;
  /** The backend cut the run list short; the counts above stay true, the rows below may not. */
  truncated: boolean;
  problem: string | null;
}

/** Fold the job surface, or report that this build has no scheduler at all. */
export function deriveJobs(state: MaximusState): JobsView | null {
  const surface = state.jobs;
  if (surface === null) return null;
  const runningRun = surface.running_run_id
    ? (surface.runs.find((run) => run.id === surface.running_run_id) ?? null)
    : null;
  const upcoming = surface.jobs
    .map((job) => job.next_run_at)
    .filter((at): at is string => Boolean(at))
    .sort();
  const counts = surface.counts;
  return {
    state: surface.running_run_id
      ? "running"
      : surface.enabled
        ? surface.jobs.length === 0
          ? "idle"
          : "scheduled"
        : "off",
    enabled: surface.enabled,
    idleOnly: surface.idle_only,
    catchUp: surface.catch_up,
    jobs: surface.jobs,
    runs: surface.runs,
    counts: {
      jobs: counts["jobs"] ?? 0,
      enabled: counts["enabled"] ?? 0,
      runs: counts["runs"] ?? 0,
      failed: counts["failed"] ?? 0,
    },
    nextRunAt: upcoming[0] ?? null,
    runningRun,
    stream:
      runningRun && state.jobStream?.turnId === runningRun.turn_id ? state.jobStream : null,
    truncated: surface.truncated,
    problem: surface.problem ?? null,
  };
}

/**
 * The Jobs queue panel's paint (ADR-202), folded into the states it actually draws.
 *
 * `state` is not a boolean, for the reason `JobsView` gives: "the queue is empty", "a row is
 * waiting for a free worker", and "a worker is running right now" are three different
 * sentences — the first is where the first press happens, the second is the queue working as
 * asked (the pause-and-resume the person asked for), and collapsing them would make a healthy
 * queue look stuck or a stuck one look fine. `waiting` is the backend's count, not the length
 * of `rows`: the list is capped at the store's own limit, and "3 waiting" is a claim about the
 * queue, not about this page's window of it.
 */
export interface QueueView {
  state: "empty" | "waiting" | "running";
  rows: QueueRow[];
  maxWorkers: number;
  running: number;
  waiting: number;
  /** The backend cut the row list short; the counts above stay true, the rows below may not. */
  truncated: boolean;
  problem: string | null;
}

/** Fold the queue surface, or report that this build has no queue layer at all. */
export function deriveQueue(state: MaximusState): QueueView | null {
  const surface = state.queue;
  if (surface === null) return null;
  return {
    state: surface.running > 0 ? "running" : surface.waiting > 0 ? "waiting" : "empty",
    rows: surface.rows,
    maxWorkers: surface.max_workers,
    running: surface.running,
    waiting: surface.waiting,
    truncated: surface.truncated,
    problem: surface.problem ?? null,
  };
}

/**
 * The Documents panel's paint, folded into the states it actually draws (ADR-162).
 *
 * Four states, collapsing any two of which would say the wrong thing about the machine:
 * **"off"** is `rag.enabled` = false — the layer exists and a walk would be refused in words,
 * but nothing runs until the next launch; **"empty"** is an on layer with no root added yet,
 * which is a different instruction ("add a folder") from "wait, it is walking" or "restart,
 * the switch is off"; **"idle"** is roots with nothing running; **"walking"** is the
 * single-flight slot held, by this window or another. `extraPresent` is a modifier rather
 * than a state, like `SkillsView`'s `omitted`: a build without the payload can be walking in
 * no state at all, and the panel says so once rather than in every row. The counts per source
 * are the backend's (`counts` arithmetic over `doc_files`), not lengths of any page this file
 * can see — the file list is capped at 500 rows.
 */
export interface DocumentsView {
  state: "off" | "empty" | "idle" | "walking";
  /** Whether this process answers walks at all (`[rag].enabled`, armed at launch). */
  enabled: boolean;
  /** Whether this build carries the embedding payload — its own sentence, its own fix. */
  extraPresent: boolean;
  /** Stop was asked and the walk has not reached a file boundary yet. */
  stopping: boolean;
  sources: DocumentsSourceSummary[];
  /** The root holding the single-flight slot, or "". */
  runningRoot: string;
  collection: string;
  /** The database's own line — an availability reason, or "" while this process has not asked. */
  database: string;
  pointsCount: number | null;
  lastRun: DocumentsRunSummary | null;
  problem: string | null;
  /** The selected root's page of file rows, when this window asked. */
  files: DocumentsFiles | null;
  /** The corpus map this window last asked for, when it asked (ADR-170). */
  map: DocumentsMap | null;
  /**
   * Whether this window's last map ask is still waiting (ADR-193) — the skills view's
   * `searching`/`fetching` shape restated for the drawer: page bookkeeping riding the view,
   * no wire field invented for it, because no frame says "a map is being computed".
   */
  rebuilding: boolean;
  /** The folder this window last picked from the native dialog, when a press answered (ADR-172). */
  pick: DocumentsPicked | null;
  /** The last boundary the walk crossed — live-only, and null until one does. */
  progress: DocumentsProgress | null;
  // ---- the night clock (ADR-165), folded straight from the surface's six stamped fields.
  /** `[documents].schedule` — "HH:MM", or "" when no automatic walk is set. */
  schedule: string;
  /** `[documents].enabled` — the restart-required master switch, not the hour. */
  scheduleEnabled: boolean;
  /** Whether a due fire defers while the assistant is busy. */
  idleOnly: boolean;
  /** Whether a missed hour is made up at the next launch. */
  catchUp: boolean;
  /** The clock's own next planned instant, or null when none is planned. */
  nextRunAt: string | null;
  /** The ledger's last night-fire start stamp, or null when the ledger holds no fire. */
  lastRunAt: string | null;
}

/** Fold the documents surface, or report that this build has no documents layer at all. */
export function deriveDocuments(state: MaximusState): DocumentsView | null {
  const surface = state.documents;
  if (surface === null) return null;
  return {
    state: surface.running_root
      ? "walking"
      : surface.enabled
        ? surface.sources.length === 0
          ? "empty"
          : "idle"
        : "off",
    enabled: surface.enabled,
    extraPresent: surface.extra_present,
    stopping: surface.stopping,
    sources: surface.sources,
    runningRoot: surface.running_root,
    collection: surface.collection,
    database: surface.database,
    pointsCount: surface.points_count ?? null,
    lastRun: surface.last_run ?? null,
    problem: surface.problem ?? null,
    files: state.documentsFiles,
    map: state.documentsMap,
    rebuilding: state.documentsMapPending,
    pick: state.documentsPick,
    progress: state.documentsProgress,
    // The clock's six ride the surface. The four plain ones are required on the type because
    // the backend that emits this frame always stamps them (the pydantic defaults are their
    // shipped values); only the two instants can be absent, because `session.hello` drops
    // null keys — and absent is "no fire planned", which the panel says, never a painted time.
    schedule: surface.schedule,
    scheduleEnabled: surface.schedule_enabled,
    idleOnly: surface.idle_only,
    catchUp: surface.catch_up,
    nextRunAt: surface.next_run_at ?? null,
    lastRunAt: surface.last_run_at ?? null,
  };
}

/**
 * The Skills panel's paint, folded from the surface plus the proposal this window is holding.
 *
 * Four states, and collapsing any two of them would tell someone their instructions are working when
 * they are not: **"off"** is `[skills].enabled` = false, which holds every skill out of every turn no
 * matter what the panel's switches say; **"empty"** is an armed layer with no files; **"silent"** is
 * files that exist with none activated; **"live"** is at least one activated. `omitted` is the fifth
 * thing, and it is a modifier rather than a state: a skill can be switched on, in a live layer, and
 * still not reach the model because the block is cut at `max_context_chars`. That is exactly the
 * sentence a person cannot work out for themselves, which is why the backend counts it.
 *
 * The counts are the backend's own map, not lengths of the lists this file can see — the skill list
 * is paginated (`truncated`), and a count computed from a page would drop off as the directory grew.
 */
export interface SkillsView {
  state: "off" | "empty" | "silent" | "live";
  /** Whether this build injects skills into turns at all (`[skills].enabled`, armed at launch). */
  enabled: boolean;
  skills: SkillDefinition[];
  counts: {
    skills: number;
    enabled: number;
    from_conversation: number;
    downloaded: number;
    broken: number;
  };
  /** The character budget the injected block is cut to, as this process is using it right now. */
  maxContextChars: number;
  injected: number;
  omitted: number;
  /** Where the files live, as this process resolved it — the panel prints it, because they are files. */
  dir: string;
  /** Files this build could not read, each named with the reason. */
  problems: string[];
  /** The backend cut the skill list short; the counts above stay true, the rows below may not. */
  truncated: boolean;
  /** The skill read out of the conversation, waiting on this window. Null when nothing is pending. */
  proposal: SkillProposal | null;
  /** The last skill command or distillation that changed nothing, with the backend's reason. */
  notice: SkillsRejected | null;
  /** Whether a distillation this page asked for is still waiting for its answer. */
  distilling: boolean;
  /** Whether the draft on screen has been sent as a skill and is still waiting to be written. */
  savingProposal: boolean;
  /**
   * Whether this backend may run a fetcher at all, and which one it resolved (ADR-093).
   *
   * Both come from the surface rather than from anything this file can work out, because the answer is
   * about the machine the backend runs on: a build with no `skills` CLI next to it, or no `git`, says
   * so here and the panel draws no search box.
   */
  canDownload: boolean;
  fetcher: string;
  /** The last skill-index search this window asked for. Null when this window has not searched. */
  search: SkillsSearch | null;
  /** Whether a search this page asked for is still waiting for its answer. */
  searching: boolean;
  /** The download this page asked for and is still waiting on. See `MaximusState.skillsFetching`. */
  fetching: string | null;
}

/** Fold the skill surface, or report that this build has no skills layer at all. */
export function deriveSkills(state: MaximusState): SkillsView | null {
  const surface = state.skills;
  if (surface === null) return null;
  const counts = surface.counts;
  return {
    state: !surface.enabled
      ? "off"
      : surface.skills.length === 0
        ? "empty"
        : (counts["enabled"] ?? 0) === 0
          ? "silent"
          : "live",
    enabled: surface.enabled,
    skills: surface.skills,
    counts: {
      skills: counts["skills"] ?? 0,
      enabled: counts["enabled"] ?? 0,
      from_conversation: counts["from_conversation"] ?? 0,
      downloaded: counts["downloaded"] ?? 0,
      broken: counts["broken"] ?? 0,
    },
    maxContextChars: surface.max_context_chars,
    injected: surface.injected,
    omitted: surface.omitted,
    dir: surface.dir,
    problems: surface.problems,
    truncated: surface.truncated,
    proposal: state.skillProposal,
    notice: state.skillsNotice,
    distilling: state.skillsDistilling,
    savingProposal: state.skillProposalSaving,
    canDownload: surface.can_download,
    fetcher: surface.fetcher,
    search: state.skillsSearch,
    searching: state.skillsSearching,
    fetching: state.skillsFetching,
  };
}

/**
 * Cards the user can still answer.
 *
 * A card past its deadline is dropped here rather than greyed out in the component: the
 * backend has already stopped waiting, and a button that looks live on a dead card is the
 * one thing an approval UI must not show. The `approval.decided` frame normally confirms the
 * expiry a moment later; this covers the socket that dropped before it arrived.
 */
export function pendingApprovals(state: MaximusState, now: number): ApprovalView[] {
  return state.approvals.filter((card) => card.decision === undefined && card.deadlineAt > now);
}

