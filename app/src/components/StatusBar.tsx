import type { HealthUpdated, SessionHello, VoiceState } from "../lib/protocol";
import type { LinkStatus } from "../lib/connection";
import { Tipped, tipId } from "./InfoTip";
import {
  isListening,
  type BrowserView,
  type DocumentsView,
  type DreamView,
  type HeadView,
  type JobsView,
  type McpPanelView,
  type QueueView,
  type SkillsView,
  type VoiceView,
} from "../state/reducer";

interface Props {
  hello: SessionHello | null;
  health: HealthUpdated | null;
  link: LinkStatus;
  /** Null when this build has no voice pipeline; the control is then not drawn at all. */
  voice: VoiceView | null;
  /** Both `voice.asr` and `voice.capture` were found. A mic that cannot capture is no mic. */
  canListen: boolean;
  onToggleMic: () => void;
  /**
   * Pick the language of the voice conversation. Sent as a settings patch, never applied
   * locally: the backend answers with the surface it will actually run, and the chip redraws
   * from that.
   */
  onPickLanguage: (language: string) => void;
  /**
   * The one head/headless switch, over both surfaces it governs (ADR-035). Null when this build
   * has neither a shell nor a browser; the chip is not drawn then. A control for a capability
   * this process does not have would be a claim about the build that the build did not make.
   */
  head: HeadView | null;
  /** One of the two is switched on and present, and the process takes settings patches. */
  canToggleHead: boolean;
  /**
   * Flip head/headless for the *next* command and the *next* browser window. A command already
   * running keeps the mode it started in, and a browser server that is already up has to be
   * relaunched — which is what the pending state in the tooltip is for.
   */
  onToggleHead: () => void;
  onOpenSettings: () => void;
  /**
   * Ask for the help to be opened in the person's own browser (ADR-059).
   *
   * The page cannot do this itself: the webview is granted no Tauri capabilities at all
   * (`app/src-tauri/capabilities/default.json`), so there is no shell plugin and no command the
   * bundle could call. The sidecar can, and it opens a file it located by itself — which is why the
   * request carries nothing.
   *
   * Drawn only when the process said it ships help pages (`capabilities` includes "help"), for the
   * reason every other chip here is drawn conditionally: a button that answers nothing is the kind of
   * affordance people stop trusting.
   */
  canAskHelp: boolean;
  onOpenHelp: () => void;
  /**
   * Ask the running process what build it is (ADR-071).
   *
   * Gated on the same kind of evidence as the help chip beside it — the process said it answers
   * `about.*` — and for the same reason: a button that opens a drawer with nothing in it is the
   * affordance people stop trusting. The gate is on the capability rather than on the panel having
   * something to show, because what it can show depends on files this page cannot see: a bundle
   * carries no manifests and a checkout carries no build stamp, and both cases are worth a sentence
   * rather than a missing button.
   */
  canAskAbout: boolean;
  onOpenAbout: () => void;
  /**
   * The tool servers this build knows about, and the file holding the ones it owns (ADR-036).
   * Null when this process has no server panel at all — no definitions and nothing resolved —
   * which is what keeps a chip from opening a panel that answers nothing. An empty list is not
   * null: it means the file exists and is empty, and the panel can act on that.
   */
  mcp: McpPanelView | null;
  onOpenServers: () => void;
  /** The backend reported a memory layer, so there is something this panel can show. */
  canRemember: boolean;
  onOpenMemory: () => void;
  /**
   * Null when this build has no consolidation pass at all; the chip is not drawn then. A
   * "dream" button that opened a panel answering nothing would be a claim that this build
   * thinks overnight, and whether it does is the build's answer, not this file's.
   */
  dream: DreamView | null;
  onOpenDream: () => void;
  /**
   * The schedule this process is keeping, or null when this build has no job scheduler at all —
   * the same rule as the dream chip, and the same reason: a "Jobs" button that opened a panel
   * answering nothing would be a claim about the build that the build did not make. A build with a
   * scheduler and no jobs still gets the chip, because that panel is where the first job is written.
   */
  jobs: JobsView | null;
  onOpenJobs: () => void;
  /**
   * The queue this process is running, or null when this build has no queue layer at all — the
   * same rule as the jobs chip above it, and the same reason (ADR-202): a chip that opened a
   * panel answering nothing would be a claim about the build that the build did not make. A
   * build with the layer and no rows still gets the chip, because that panel is where the first
   * row appears: the composer's "Send to jobs queue" button is what fills it.
   */
  queue: QueueView | null;
  onOpenQueue: () => void;
  /**
   * The skills this build holds and injects, or null when it has no skills layer at all — same rule
   * as the jobs and dream chips. A build with skills and none activated still gets the chip, because
   * that panel is where the first one is written and where the switch is.
   */
  skills: SkillsView | null;
  onOpenSkills: () => void;
  /**
   * There is a conversation log on this machine to list, delete from and export.
   *
   * Gated on the capability the sidecar adds only when it opened a store (`__main__.py`), which is the
   * same evidence every other chip here is gated on. It is a capability rather than a guess from
   * `state.messages.length > 0` because the question is what this *build* keeps, not what this window
   * happens to be showing: a sidecar started with persistence off has no list to open, and a chip that
   * opens a drawer saying so is a control that misdescribes the machine.
   */
  canSeeHistory: boolean;
  onOpenHistory: () => void;
  /**
   * There is a grant journal on this machine to read (ADR-194).
   *
   * The same capability gate as the history chip beside it — the sidecar adds the word only when it
   * opened a store, and the panel it opens reads that store — so a build with no journal gets no
   * chip rather than a drawer whose one sentence is "no journal here".
   */
  canSeeSecurity: boolean;
  onOpenSecurity: () => void;
  /**
   * The retrieval layer's paint, or null when this build has no documents layer at all — the same
   * rule as the dream/jobs/skills chips, with one sharper shape here: a build packaged without the
   * `[rag]` payload announces no capability and sends no surface, so the chip is absent rather than
   * opening a panel whose one real button can only answer refusal sentences (ADR-162). A layer that
   * exists and is switched off still gets the chip: the panel is where that sentence lives.
   */
  documents: DocumentsView | null;
  onOpenDocuments: () => void;
  /**
   * The corpus map, the tenth drawer (ADR-170). It rides the documents gate exactly: the chip
   * draws geometry the documents layer produced, so no layer means no chip here for the same
   * ADR-162 reason — and the probe's roster cross-check counts this chip as a drawer opener,
   * because a chip named at the bar and missing from `DRAWERS` is the 166/169 scar.
   */
  onOpenMap: () => void;
}

function linkLabel(link: LinkStatus): string {
  switch (link.state) {
    case "open":
      return "linked";
    case "connecting":
      return "connecting";
    case "retrying":
      return `reconnecting ×${link.attempts}`;
    case "unauthenticated":
      return "token rejected";
    case "backend_down":
      return "backend down";
    case "closed":
      return "closed";
  }
}

/**
 * What the microphone is doing, in words a user can act on.
 *
 * `idle` is "mic open" and not "listening" on purpose: the pipeline distinguishes capture
 * running from a segment actually being held, and collapsing the two would hide the one
 * state where the assistant is holding a sentence right now.
 *
 * A configured wake word replaces exactly that one label (ADR-048), because "mic open" is the
 * sentence that misleads there: the capture path is live and the assistant will still not answer
 * a request until the name is said. "wake · standby" and "wake · armed" are the two things the
 * person at the microphone has to know, and they decide whether to say the name. Every transient
 * state — listening, recognising, speaking — keeps its own label, because those answer "did it
 * hear me just now", which no wake state answers.
 */
function micLabel(voice: VoiceView): string {
  const state = voice.state;
  switch (state) {
    case "off":
      return "mic off";
    case "idle":
      return voice.wakeEnabled ? (voice.armed ? "wake · armed" : "wake · standby") : "mic open";
    case "listening":
      return "listening";
    case "recognising":
      return "recognising";
    case "speaking":
      return "speaking";
    case "error":
      return "mic failed";
  }
}

/** Reuses the health dot states: green is a live capture, amber is work, red is a fault. */
function micDot(state: VoiceState): string {
  if (state === "error") return "error";
  if (state === "off") return "offline";
  if (state === "recognising" || state === "speaking") return "queued";
  return "connected";
}

/**
 * The device, the recogniser and its language, and — when there is one — the reason.
 *
 * The detail belongs here rather than only in the log because "mic failed" is not something
 * a user can act on, while "no capture device named 'Microhone (USB 2.0 Camera)'" is.
 *
 * The engine comes before the language because the two are different facts and only one of
 * them is always knowable: a Whisper pipeline with detection left on has no language to name
 * until a segment arrives, and saying "no recogniser language" about that would read as a
 * broken microphone when the honest sentence is "it will tell you what it heard".
 */
/** The configured phrases, quoted and joined — the sentence a person can read and then say. */
function phraseList(words: string[]): string {
  return words.map((word) => `"${word}"`).join(" / ");
}

/**
 * The wake word as this process runs it (ADR-048), in whichever half of the exchange the room
 * is in.
 *
 * The phrases are printed rather than the switch, because the actionable sentence is "say
 * maximus": a tooltip that says "wake word enabled" leaves the person guessing at a word, and a
 * wrong guess reads as a broken microphone. Which half is shown matters too — while armed, the
 * name is not what they need, the stop phrase and the silence window are.
 */
function wakeSentence(voice: VoiceView): string {
  const wake = phraseList(voice.wakeWords) || "the wake word";
  const sleep = phraseList(voice.sleepWords) || "the stop phrase";
  // Three cases, and the middle one is the one a person acts on. A window of 0 is not "no
  // information" and not "zero seconds": it means the exchange stays open until the phrase is
  // said, and the tooltip has to say so, because the reassurance they need is "you do not have to
  // say the name again". `undefined` is a backend that never published the field at all.
  const window =
    voice.wakeTimeoutS === undefined
      ? ""
      : voice.wakeTimeoutS > 0
        ? `, or nothing for ${Math.round(voice.wakeTimeoutS)} s`
        : ", and it stays open until you say it";
  return voice.armed
    ? `armed — say ${sleep} to close this exchange${window}`
    : `wake word on — say ${wake} to ask, ${sleep} to stop${window}`;
}

function micTitle(voice: VoiceView): string {
  // The engine's own language first, because that is the measured fact about the recogniser;
  // the pinned conversation language second, because a Whisper pipeline has none until it is
  // told. Showing only the first would draw "detected per utterance" next to a microphone that
  // has been pinned to French since the config was read.
  const heard = voice.language ?? voice.speechLanguage;
  const recogniser = voice.recognizer
    ? heard
      ? `recogniser: ${voice.recognizer} (${heard})`
      : `recogniser: ${voice.recognizer}, language detected per utterance`
    : heard
      ? `recogniser: ${heard}`
      : "no recogniser named";
  const parts = [
    // Before the mic opens, the useful answer to "which microphone is this" is the one the
    // operating system gave, not whichever name comes first in the list.
    voice.device
      ? `device: ${voice.device}`
      : voice.defaultDevice
        ? `will use the Windows default: ${voice.defaultDevice}`
        : "no capture device opened",
    recogniser,
  ];
  // Third, after the device and the recogniser: those two have to be right before a wake word
  // means anything, and a fault detail below them still gets read before a sentence about
  // phrases nobody can say into a dead microphone.
  if (voice.wakeEnabled) parts.push(wakeSentence(voice));
  if (voice.detail) parts.push(voice.detail);
  parts.push(...voice.problems);
  return parts.join(" · ");
}

/**
 * What the language picker may offer.
 *
 * The codes come from the backend's `spoken_languages`, which is the locales this machine's own
 * synthesiser reported for its own voices — never from a list of languages written into this
 * file, which would offer languages the machine will not pronounce. The already-pinned code is
 * added when it is not among them, because a config file can pin a language no installed voice
 * speaks and a control that could not display the value in force would be showing a lie. The
 * empty choice is "detect per utterance": Whisper guessing each segment, which is what the
 * default used to be and what the measurements in ADR-032 argue against.
 */
function languageChoices(voice: VoiceView): string[] {
  const codes = [...voice.spokenLanguages];
  const pinned = voice.speechLanguage;
  if (pinned && !codes.includes(pinned)) codes.push(pinned);
  return ["", ...codes.sort()];
}

function languageTitle(voice: VoiceView): string {
  const parts = [
    voice.speechLanguage
      ? `the voice conversation runs in ${voice.speechLanguage}`
      : "language detected per utterance",
    voice.speechVoice
      ? `answers read by "${voice.speechVoice}"`
      : "answers read by the machine's default voice",
    voice.spokenLanguages.length
      ? `this machine can speak: ${voice.spokenLanguages.join(", ")}`
      : "no installed voice reported a language",
  ];
  return parts.join(" · ");
}

/**
 * What the switch is, in the user's own words: `head` or `headless`.
 *
 * One word rather than "shell visible", because the control no longer belongs to the shell
 * alone — it decides whether *any* of the machine's work happens in a window on this screen.
 * Naming it after one of the two surfaces it governs would make the other half look like a
 * different setting, which is how a single switch ends up meaning two things.
 *
 * When it is not a control, the label says what is missing instead of offering a mode: a chip
 * reading "head" over a shell this machine does not have would be describing an absence.
 */
function headLabel(head: HeadView): string {
  if (!head.governed) return head.report || "nothing to show";
  return head.headed ? "head" : "headless";
}

/**
 * Amber while a command is in flight or a browser server owes a relaunch, red when a capability
 * was asked for and this machine has nothing to run it with, and grey otherwise — because an
 * idle shell is not a working one, and a green dot here would claim a command had run.
 */
function headDot(head: HeadView): string {
  if (!head.governed) {
    const askedButMissing =
      (head.shell !== null && !head.shell.available) ||
      (head.browser !== null && !head.browser.available);
    return askedButMissing ? "error" : "offline";
  }
  if ((head.shell !== null && head.shell.running > 0) || head.pending) return "queued";
  return "offline";
}

/**
 * The browser half in one line: which browser, on which runtime, and whether the next window
 * will actually be visible.
 *
 * The last part reads from `headed` (what the running server's command line says) and not from
 * `wantedHeaded`, with the pending sentence added when they differ. A Playwright MCP server
 * decides headedness when it launches the browser, so "the switch says visible" is not the same
 * claim as "the next window will be visible" — and the honest line is the one that says which.
 */
function browserLine(browser: BrowserView): string[] {
  if (!browser.available) {
    return ["no browser this build can drive — the model cannot open a page here"];
  }
  const found = [
    `browser: ${browser.browser ?? "one this build resolved"}`,
    browser.runtime ? `runtime: ${browser.runtime}` : "runtime: not reported",
  ];
  if (!browser.enabled) {
    return [
      ...found,
      "no browser server in this build, so the head switch shows shells only",
    ];
  }
  if (browser.pending) {
    return [
      ...found,
      `windows will ${browser.wantedHeaded ? "be visible" : "be hidden"} at the next browser launch`,
    ];
  }
  return [
    ...found,
    browser.headed
      ? "browser windows open on this screen while the page is being driven"
      : "browser pages run with no window; you see them in the tool list",
  ];
}

/**
 * Both halves of the switch in one line: which shell, where it starts, what it cannot reach
 * past, which browser, and what happens when either overruns.
 *
 * The "not a boundary" sentence belongs here rather than only in the security document,
 * because this tooltip is the one place the working directory is shown to the person who
 * decided it. A `cwd` that reads like a sandbox is the misunderstanding worth preventing at
 * the point of use.
 */
function headTitle(head: HeadView): string {
  const parts: string[] = [];
  const shell = head.shell;
  if (shell !== null) {
    parts.push(
      shell.available
        ? `${shell.shell ?? "a shell"} on this machine; commands start in ${shell.cwd}`
        : "no shell found — the model cannot run anything here",
      shell.headless
        ? "commands run with no window; you see them in the tool list, not on screen"
        : "each command opens a console window you can watch while it runs",
      "the working directory is where a command starts, not how far it can reach",
      `overruns ${shell.timeoutS} s and is stopped; output capped at ${shell.maxOutputChars.toLocaleString()} characters`,
    );
    if (shell.running > 0) parts.push(`${shell.running} command(s) running now`);
    parts.push(...shell.problems);
  }
  const browser = head.browser;
  if (browser !== null) {
    parts.push(...browserLine(browser));
    if (browser.isolated) parts.push("each browsing session uses a throwaway profile");
    parts.push(...browser.problems);
  }
  if (!head.governed && head.report) parts.push(`${head.report} — nothing to switch here`);
  return parts.join(" · ");
}

/**
 * The tool servers in one line: how many there are, how many are connected, how many this build
 * owns, and what any of them refused.
 *
 * The refusals belong here rather than only in the log. A tool that quietly disappeared from a
 * configuration the person wrote themselves — a floating version, a command that is not on this
 * machine — is a mystery unless someone says why, and this chip is where they would look.
 */
function serversTitle(mcp: McpPanelView): string {
  const parts = [
    mcp.servers.length === 0
      ? "no tool servers — the model has only the built-in tools"
      : `${mcp.servers.length} tool server(s), ${mcp.connected.length} connected`,
    `${mcp.owned} defined here: ${mcp.path}`,
  ];
  for (const entry of mcp.servers) {
    if (entry.problem !== "") parts.push(`${entry.name}: ${entry.problem}`);
  }
  parts.push(...mcp.problems);
  return parts.join(" · ");
}

/**
 * The consolidation pass in one line: whether it is armed, when, and what it is waiting on.
 *
 * The count in the chip label is the backend's own `proposal_pending`, not a length of some
 * list this file holds — the journal is truncated, and a number computed from a truncated list
 * would change when the journal did.
 */
function dreamTitle(dream: DreamView): string {
  const when =
    dream.state === "running"
      ? dream.stage
        ? `a job is running, on ${dream.stage}`
        : "a job is running"
      : dream.state === "off"
        ? "off — nothing runs overnight"
        : dream.schedule
          ? `armed for ${dream.schedule}${dream.nextRunAt ? ` (next ${dream.nextRunAt})` : ""}`
          : "no schedule — runs only when asked";
  const parts = [
    when,
    dream.idleOnly ? "only while the machine is idle" : "may run while you are working",
    dream.autoCommit ? "commits without asking" : "proposals only, decided by you",
    dream.dryRun ? "scheduled runs change nothing" : "scheduled runs stage proposals",
  ];
  if (dream.pending > 0) parts.push(`${dream.pending} waiting for your decision`);
  if (dream.conflicts > 0) parts.push(`${dream.conflicts} parked as a conflict`);
  if (dream.problem) parts.push(dream.problem);
  return parts.join(" · ");
}

/**
 * The schedule in one line: whether the clock is armed, when the next run is, and whether
 * anything has gone wrong lately.
 *
 * The counts are the backend's own, not lengths of the lists this file can see — the run log is
 * truncated, and a failure count computed from a truncated list would drop off as the log grew.
 */
function jobsTitle(jobs: JobsView): string {
  const when =
    jobs.state === "running"
      ? "a run is happening now"
      : jobs.state === "off"
        ? "the clock is off ([jobs].enabled = false)"
        : jobs.state === "idle"
          ? "no job defined yet"
          : jobs.nextRunAt
            ? `${jobs.counts.enabled} job(s) scheduled, next at ${jobs.nextRunAt}`
            : `${jobs.counts.enabled} job(s), none due`;
  const parts = [
    when,
    jobs.idleOnly
      ? "a run waits until the assistant is idle"
      : "a run may start while you are working",
    jobs.catchUp
      ? "makes up an occurrence this machine slept through"
      : "skips an occurrence this machine slept through",
  ];
  if (jobs.counts.failed > 0) {
    // One count for two kinds of run: the backend adds up `status IN ('failed',
    // 'skipped')`, so an occurrence that never reached the model is in this number as
    // well. It belongs on the chip — a scheduled thing that did not happen is exactly what
    // the bar exists to show without opening the panel — but it is not an error, and the
    // words have to cover both.
    parts.push(`${jobs.counts.failed} run(s) ended in error or were skipped`);
  }
  if (jobs.problem) parts.push(jobs.problem);
  return parts.join(" · ");
}

/**
 * The skills in one line: whether they are injected at all, how many are activated, how many of those
 * actually fit the block, and whether any file on disk is being ignored.
 *
 * The last two are the reason this tooltip exists. "I switched it on and nothing changed" is the
 * failure mode of a feature like this, and both of its causes — a file the loader could not read, and
 * an activated prompt too long for the character budget — are invisible unless the numbers travel.
 * They are the backend's own counts, not lengths of the list this page can see.
 */
/**
 * One sentence for the queue chip's bubble (ADR-202), in the same shape as `jobsTitle`: the
 * seat arithmetic first (how many workers this build runs at once, and how many seats are
 * taken), then what is owed a seat, then the honesty lines.
 */
function queueTitle(queue: QueueView): string {
  const parts = [
    queue.running > 0
      ? `${queue.running}/${queue.maxWorkers} worker(s) running`
      : `up to ${queue.maxWorkers} worker(s) at once, none running`,
  ];
  if (queue.waiting > 0) parts.push(`${queue.waiting} waiting for a free worker`);
  if (queue.truncated) parts.push("older rows are not listed here");
  if (queue.problem) parts.push(queue.problem);
  return parts.join("; ");
}

function skillsTitle(skills: SkillsView): string {
  const when =
    skills.state === "off"
      ? "skills are switched off ([skills].enabled = false)"
      : skills.state === "empty"
        ? "no skill written yet"
        : skills.state === "silent"
          ? `${skills.counts.skills} skill(s), none activated`
          : `${skills.injected} of ${skills.counts.enabled} activated skill(s) reach every turn`;
  const parts = [when, `the block is cut at ${skills.maxContextChars} characters`];
  if (skills.omitted > 0) parts.push(`${skills.omitted} activated skill(s) did not fit the block`);
  if (skills.counts.broken > 0)
    parts.push(`${skills.counts.broken} skill file(s) could not be read`);
  return parts.join(" · ");
}

/**
 * The retrieval layer in one line (ADR-162): whether a walk is in flight, which state the layer is
 * in, what the collection says it holds, and whether the last run left anything behind.
 *
 * The per-source counts are the backend's (`DocumentsStore.counts`, one query per source row), not
 * lengths of any file page this window happens to hold — that page is capped at 500 rows and only
 * exists for a root this window asked about. The stopped walk's wording matters: a walk the person
 * pressed Stop on is not a failed walk, and calling it one would send them looking for an error that
 * is their own decision.
 */
function documentsTitle(documents: DocumentsView): string {
  const when =
    documents.state === "walking"
      ? documents.stopping
        ? `a walk is stopping at its next file (${documents.runningRoot})`
        : `a walk is running (${documents.runningRoot})`
      : documents.state === "off"
        ? "retrieval is switched off ([rag].enabled = false) — it needs a restart"
        : documents.state === "empty"
          ? "no folder added yet"
          : `${documents.sources.length} folder(s) added, nothing running`;
  const parts = [when];
  if (!documents.extraPresent)
    parts.push("this build cannot embed: the retrieval extra is not installed");
  parts.push(
    documents.pointsCount === null
      ? `collection ${documents.collection} not counted by this process yet`
      : `collection ${documents.collection} holds ${documents.pointsCount} vectors`,
  );
  const refused = documents.sources.reduce((sum, s) => sum + s.failed, 0);
  if (refused > 0) parts.push(`${refused} file(s) carry a refusal in the index`);
  if (documents.lastRun) {
    const run = documents.lastRun;
    parts.push(
      run.stopped
        ? `last walk stopped after ${run.seen} file(s), ${run.indexed} indexed`
        : run.fatal
          ? `last walk did not start: ${run.fatal}`
          : `last walk: ${run.indexed}/${run.seen} indexed, ${run.chunks} chunks`,
    );
  }
  if (documents.problem) parts.push(documents.problem);
  return parts.join(" · ");
}

/**
 * Only numbers that mean something: the model actually loaded, the context it was
 * loaded with, and how fast it is answering right now. No fake telemetry.
 */
export function StatusBar({
  hello,
  health,
  link,
  voice,
  canListen,
  onToggleMic,
  onPickLanguage,
  head,
  canToggleHead,
  onToggleHead,
  onOpenSettings,
  canAskHelp,
  onOpenHelp,
  canAskAbout,
  onOpenAbout,
  mcp,
  onOpenServers,
  canRemember,
  onOpenMemory,
  dream,
  onOpenDream,
  jobs,
  onOpenJobs,
  queue,
  onOpenQueue,
  skills,
  onOpenSkills,
  canSeeHistory,
  onOpenHistory,
  canSeeSecurity,
  onOpenSecurity,
  documents,
  onOpenDocuments,
  onOpenMap,
}: Props) {
  const model = health?.model ?? hello?.model ?? null;
  const state = link.state !== "open" ? "offline" : (health?.state ?? "offline");
  const context = hello?.max_context;
  // The control appears when the backend says it can take settings, not when this file
  // assumes it can: an older sidecar would otherwise offer a panel that answers nothing.
  const canConfigure = hello?.capabilities.includes("settings") ?? false;

  return (
    <header className="topbar">
      <div className="wordmark">
        <h1>Maximus</h1>
        <span>{hello ? `backend ${hello.backend_version} · ws v${hello.protocol}` : "local assistant"}</span>
      </div>

      <div className="chips">
        <Tipped
          id={tipId("chip_link")}
          text={
            "Whether this window is talking to the assistant process. If it is not, what you type " +
            "goes nowhere; the line after this one says what the app is doing about it." +
            (link.detail ? ` ${link.detail}` : "")
          }
        >
          <span className="chip">
            <span className="dot" data-state={state} />
            {linkLabel(link)}
          </span>
        </Tipped>

        <Tipped
          id={tipId("chip_model")}
          text={
            "The model the inference server says it is running, and the conversation it can hold " +
            "at once. Nothing here chooses them — the server decides and this reports what it " +
            "found. Which server gets asked is a setting."
          }
        >
          <span className="chip">
            {model ? (
              <>
                <b>{model}</b>
                {context ? <span>ctx {context.toLocaleString()}</span> : null}
              </>
            ) : (
              "no model reported"
            )}
          </span>
        </Tipped>

        {health?.tokens_per_s ? (
          <Tipped
            id={tipId("chip_rate")}
            text={
              "How fast answers are arriving, measured by the inference server itself, not guessed " +
              "from this window. The speed of an answer already being written, not the wait before " +
              "one starts."
            }
          >
            <span className="chip">{health.tokens_per_s.toFixed(0)} tok/s</span>
          </Tipped>
        ) : null}

        {health?.latency_ms != null ? (
          <Tipped
            id={tipId("chip_latency")}
            text={
              "How long a round trip to the inference server took on the last health poll — the " +
              "wait before an answer starts, not how fast it arrives once it has."
            }
          >
            <span className="chip">{health.latency_ms.toFixed(0)} ms</span>
          </Tipped>
        ) : null}

        {/*
          Three outcomes, and they are different sentences. No `voice` at all means this
          build has no pipeline, so nothing is drawn. A pipeline that could not find both a
          recogniser and a capture path is reported as "no microphone" — a button that opens
          nothing would be a claim about the machine that the probe did not make. Only the
          third case is a control.
        */}
        {voice === null ? null : canListen ? (
          <Tipped
            id={tipId("chip_microphone")}
            text={
              // The same control, and in this one state a different promise. Reading it as
              // "opens or closes the microphone" while the assistant is talking would send the
              // person looking for a way to be quiet toward a button that closes the microphone
              // they are about to speak into.
              (voice.state === "speaking"
                ? "Click to stop the sentence being read aloud — the voice only: the microphone " +
                  "stays open, the answer stays on screen, the conversation does not change, and " +
                  "the label goes back. "
                : "Opens or closes the microphone. Nothing is captured until you do; closing " +
                  "takes the capture path down. With the wake word on, the assistant still waits " +
                  "for the name — standby and armed are that wait. ") +
              micTitle(voice)
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="microphone"
              aria-pressed={isListening(voice)}
              onClick={onToggleMic}
            >
              <span className="dot" data-state={micDot(voice.state)} />
              {micLabel(voice)}
            </button>
          </Tipped>
        ) : (
          <Tipped
            id={tipId("chip_microphone")}
            text={
              "A voice pipeline with no way to capture speech, so there is nothing to open. The " +
              "assistant still reads and answers. " + micTitle(voice)
            }
          >
            <span className="chip" data-chip="microphone">
              <span className="dot" data-state="offline" />
              no microphone
            </span>
          </Tipped>
        )}

        {/*
          The language of the voice conversation, in the one place it is worth putting it: next
          to the microphone it changes. Two rules decide whether it is drawn. The process has to
          accept settings patches — a picker that reverts on save is worse than no picker, which
          is the same rule the settings chip below follows. And there has to be something to
          choose: a machine whose voice host reported no locales and nobody pinned a language
          would get a dropdown holding exactly one option, which is a label wearing a control.

          The value is what the backend last said, not what was clicked: the patch goes out, the
          backend answers with `settings.updated` and a fresh `voice.status`, and the chip redraws
          from that. If the pick was refused, the chip says what it actually is.
        */}
        {voice === null || !canConfigure ? null : languageChoices(voice).length <= 1 &&
          !voice.speechLanguage ? null : (
          <Tipped
            id={tipId("chip_language")}
            text={
              "The language of the voice conversation: what the recogniser expects to hear, and " +
              "which voice reads the answer back. The list is what this machine's installed " +
              "voices reported, never one written into the app, so every option is a voice it " +
              "can produce. " + languageTitle(voice)
            }
          >
            <select
              className="chip select"
              aria-label="voice language"
              value={voice.speechLanguage ?? ""}
              onChange={(event) => onPickLanguage(event.target.value)}
            >
              {languageChoices(voice).map((code) => (
                <option key={code || "detect"} value={code}>
                  {code ? code.toUpperCase() : "detect"}
                </option>
              ))}
            </select>
          </Tipped>
        )}

        {/*
          Whether the machine's work gets a window on this screen — one switch over both kinds of
          window it can make (ADR-034, ADR-035): a shell console and a browser page. Placed with
          the microphone group rather than between the mic and its language picker: the two voice
          controls change the same thing and belong together, and this one still sits beside them.

          Three outcomes, like the microphone above. No surface at all — no shell asked for and
          no browser this build can drive — means nothing is drawn. A capability that was asked
          for and not found, or switched off in the configuration, is a report rather than a
          button: flipping the visibility of a shell this machine does not have, or of a browser
          server this build was never told to start, changes nothing, and a control that changes
          nothing is the kind of affordance people stop trusting. Only the third case is a
          control, and it is one control even when only one of the two halves is live here — the
          tooltip names which.

          The state shown is what the backend last said, not what was clicked: the patch goes
          out, the backend answers with `settings.updated`, a fresh `shell.status` and a fresh
          `browser.status`, and the chip redraws from those. A command already running keeps the
          mode it started in, and a browser server that is already up is only re-decided when it
          is relaunched — the tooltip says which mode the *next* one of each gets, because that
          is the only thing this changes.

          `data-chip` is a hook for the probe, not styling: this is the second `aria-pressed`
          control in the bar, so a selector that finds "the toggle" now finds two, and the wrong
          click here either shuts the user's microphone or flips their window. The settings
          chip's comment above records the same trap from the other side.
        */}
        {head === null ? null : canToggleHead ? (
          <Tipped
            id={tipId("chip_head")}
            text={
              "Whether the assistant's own work gets a window on this screen — a command console, " +
              "a browser page, or neither. One switch decides both, for the next command and the " +
              "next browser window: one already running keeps the mode it started in. " +
              headTitle(head)
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="head"
              aria-pressed={head.headed}
              onClick={onToggleHead}
            >
              <span className="dot" data-state={headDot(head)} />
              {headLabel(head)}
            </button>
          </Tipped>
        ) : (
          <Tipped
            id={tipId("chip_head")}
            text={
              "Nothing to switch here: this build has no shell console and no browser it can " +
              "drive, so there is no window this could make visible or hidden. " + headTitle(head)
            }
          >
            <span className="chip" data-chip="head">
              <span className="dot" data-state={headDot(head)} />
              {headLabel(head)}
            </span>
          </Tipped>
        )}

        {/*
          The tool servers this build knows about, and the way to add one (ADR-036). Placed with
          the head switch rather than with memory and dream, because both are about what the model
          can *do* rather than what it remembers: this chip says how many servers are up, and the
          panel behind it says which ones this build wrote, which came from another tool's
          configuration read-only, and why any of them are not running.

          The dot is a count of connected servers, not of defined ones — "3 servers" next to a
          green dot would claim three working tool sets where the definitions are on disk and none
          of them answered.
        */}
        {mcp === null ? null : (
          <Tipped
            id={tipId("chip_servers")}
            text={
              "The tool servers this build knows about, and the panel where you add one. A server " +
              "gives the model hands, but what each may do is still decided per call and by " +
              "name, here rather than in the server's own file. " + serversTitle(mcp)
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="servers"
              onClick={onOpenServers}
            >
              {mcp.connected.length > 0 ? <span className="dot" data-state="connected" /> : null}
              tools{mcp.servers.length > 0 ? ` · ${mcp.servers.length}` : ""}
            </button>
          </Tipped>
        )}

        {/*
          The security journal (ADR-194), on the chip immediately after the tools it traces: the
          tools chip says which doors exist, this one says which you opened and what walked through.
          No count on the label, on the `history` reasoning two chips down — the journal is fetched
          when the drawer opens rather than on every connection, so a number here would be a number
          this window has not looked up. Gated on the capability the sidecar adds only when it
          opened a store: a build with no journal has no chip, not a panel that says so.
        */}
        {canSeeSecurity ? (
          <Tipped
            id={tipId("chip_security")}
            place="below-left"
            text={
              "The doors you granted the model and what was done through them: the grants standing " +
              "now, the journal of every grant and revoke made in the last 30 days, and every tool " +
              "call recorded in that window with the word that says how the gate answered. A journal " +
              "row is written at the press and this build refuses to rewrite it; nothing older than " +
              "the window is deleted unless you opt in."
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="security"
              onClick={onOpenSecurity}
            >
              security
            </button>
          </Tipped>
        ) : null}

        {/*
          Same rule as settings: the control appears when the process says it has a memory
          layer, not when this file assumes one. A panel that answers nothing is a claim
          about the build that the build did not make.
        */}
        {canRemember ? (
          <Tipped
            id={tipId("chip_memory")}
            text={
              "What this assistant remembers about you, and the switch that lets it remember more. " +
              "It sits on the bar because what it knows about you should be readable, correctable " +
              "and forgettable — and most of it was written by a pass you never saw run."
            }
          >
            <button type="button" className="chip action" data-chip="memory" onClick={onOpenMemory}>
              memory
            </button>
          </Tipped>
        ) : null}

        {/*
          The consolidation pass, and the one number about it worth putting in the bar: how
          many memories the machine would like to remember and has not been allowed to. A job
          running gets the amber dot, because "it is thinking right now" is the state a person
          standing at this machine might want to interrupt.
        */}
        {dream === null ? null : (
          <Tipped
            id={tipId("chip_dream")}
            text={
              "The overnight pass: it reads this machine's conversations and proposes the facts " +
              "worth keeping out of them. Nothing reaches your memory unless you approve it " +
              "there — or auto-approval is switched on, and it is off unless you turned it on. " +
              dreamTitle(dream)
            }
          >
            <button type="button" className="chip action" data-chip="dream" onClick={onOpenDream}>
              {dream.state === "running" ? <span className="dot" data-state="queued" /> : null}
              dream{dream.pending > 0 ? ` · ${dream.pending}` : ""}
            </button>
          </Tipped>
        )}

        {/*
          The schedule, next to the two panels that are about what the assistant does when nobody
          is at the machine. The label counts *enabled* jobs, because a disabled job is not going to
          run and a chip that counted it would be a claim about the clock the clock is not making.

          Two dots, never both: amber while a run is in flight — the one state a person standing at
          this machine might want to stop — and red when a run ended in error *or* an occurrence
          was skipped. That is one count in the backend (`status IN ('failed', 'skipped')`) and
          one dot here, and the pairing is deliberate: both are a scheduled thing that did not
          happen, which is what this chip exists to make visible without opening the panel. What
          the two kinds are is said in the label rather than left to be guessed, because a skip
          dressed as a crash sends someone looking for a bug that is not there.
        */}
        {jobs === null ? null : (
          <Tipped
            id={tipId("chip_jobs")}
            text={
              "The schedule: what the assistant runs on a clock when nobody is here, and what " +
              "those runs did. A job's turns never appear in this conversation. The number on " +
              "this chip counts failed runs and skipped occurrences alike — both are a scheduled " +
              "thing that did not happen; the panel's rows say which was which. " + jobsTitle(jobs)
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="jobs"
              onClick={onOpenJobs}
            >
              {jobs.state === "running" ? (
                <span className="dot" data-state="queued" />
              ) : jobs.counts.failed > 0 ? (
                <span className="dot" data-state="error" />
              ) : null}
              scheduled jobs{jobs.counts.enabled > 0 ? ` · ${jobs.counts.enabled}` : ""}
              {jobs.counts.failed > 0 ? ` · ${jobs.counts.failed} failed or skipped` : ""}
            </button>
          </Tipped>
        )}

        {/*
          The queue, beside the schedule it is not (ADR-202): a schedule is a *when* and a queue
          is a *who*, and the two chips sit next to each other so the difference is one glance
          wide. The number counts rows still owed work — `queued` and `paused` together, counted
          by the store and not by this list's window — because the chip's question is "is anything
          waiting while I sit here", and a paused row waiting for a free seat is exactly that. An
          amber dot while a worker runs says the background is busy without pretending that is
          news every second; there is no red, because a failed row is reported in the panel and
          announced by the popup, not dressed as a fault on the bar.
        */}
        {queue === null ? null : (
          <Tipped
            id={tipId("chip_queue")}
            text={
              "The jobs queue: tasks sent to a background worker while you keep talking here. A " +
              "worker carries this build's permissions and enabled skills, and its own " +
              "conversation holds its whole exchange — clicking a row opens it. Rows that found " +
              "no free worker are paused and resume on their own as seats open. " +
              queueTitle(queue)
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="queue"
              onClick={onOpenQueue}
            >
              {queue.running > 0 ? <span className="dot" data-state="queued" /> : null}
              jobs queue{queue.waiting > 0 ? ` · ${queue.waiting} waiting` : ""}
            </button>
          </Tipped>
        )}

        {/*
          The skills, next to the panels that decide what the assistant knows and when it acts. The
          label counts *activated* skills, because a written-but-unactivated skill changes nothing
          about the next answer and a chip that counted it would be a claim the person did not make.

          Two dots, never both: red when a skill file on disk is being ignored — the one state where
          what the panel lists is not what the directory holds — and amber when an activated skill did
          not fit the context block, which is the "I switched it on and nothing happened" case. A skill
          that is switched off gets neither: that is the person's own choice, not a fault.
        */}
        {skills === null ? null : (
          <Tipped
            id={tipId("chip_skills")}
            text={
              "The standing instructions this assistant carries, and the place where a conversation " +
              "can be turned into one. A skill changes the next answer only when it is activated " +
              "and fits the context block — the “switched it on and nothing happened” case the " +
              "dot marks. " + skillsTitle(skills)
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="skills"
              onClick={onOpenSkills}
            >
              {skills.counts.broken > 0 ? (
                <span className="dot" data-state="error" />
              ) : skills.omitted > 0 ? (
                <span className="dot" data-state="queued" />
              ) : null}
              skills{skills.counts.enabled > 0 ? ` · ${skills.counts.enabled}` : ""}
              {skills.omitted > 0 ? ` · ${skills.omitted} left out` : ""}
            </button>
          </Tipped>
        )}

        {/*
          The conversation history, immediately left of the settings it is not part of. It sits here
          rather than inside settings because what it manages is the person's own words, not a
          configuration, and because reaching an old conversation to delete it should not take three
          clicks through a panel of switches.

          No count on the label, and that is deliberate rather than unfinished: the list is fetched when
          the drawer opens rather than on every connection, so a number here would be a number this
          window has not looked up. The dot is reserved for the one state the chip can be wrong about —
          a build that has a store and could not read it — and that state is reported inside the drawer,
          in the backend's own words, rather than guessed at here.
        */}
        {canSeeHistory ? (
          <Tipped
            id={tipId("chip_history")}
            place="below-left"
            text={
              "Every conversation this machine has kept, most recently used first. Open one for " +
              "its date, first line and size; export writes a markdown file the backend names; " +
              "delete removes it for good — its messages, attached file copies, and any part the " +
              "overnight pass had not read. Nothing here deletes the conversation you are typing " +
              "into, and nothing here is undone: the memories it produced are a separate layer " +
              "and stay."
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="history"
              onClick={onOpenHistory}
            >
              history
            </button>
          </Tipped>
        ) : null}

        {/*
          The documents, immediately right of the history it is not part of: one manages the words
          this machine wrote, the other the files this person keeps (ADR-162). The label counts the
          roots that are indexed, not the files inside them — a file is only in the index if a walk
          put it there, and the walk's own arithmetic (including what it refused) lives in the panel.

          Two dots, never both: amber while a walk is in flight — the one state a person standing at
          this machine might want to stop, whoever started it — and red when this build cannot embed
          at all, which no panel click will change. A switched-off layer gets neither: that is the
          person's own choice, on the `skills` reasoning, and the panel says the switch sentence the
          dot would only gesture at.
        */}
        {documents === null ? null : (
          <Tipped
            id={tipId("chip_documents")}
            text={
              "The folders this assistant may read, and what it made of them: passages held as " +
              "numbers in the vector database, so a question can be answered from a file rather " +
              "than from memory. Nothing here ever touches the files themselves — reading is the " +
              "only thing done to them, and removing a folder removes its index rows and vectors, " +
              "never the documents. " + documentsTitle(documents)
            }
          >
            <button
              type="button"
              className="chip action"
              data-chip="documents"
              onClick={onOpenDocuments}
            >
              {documents.state === "walking" ? (
                <span className="dot" data-state="queued" />
              ) : !documents.extraPresent ? (
                <span className="dot" data-state="error" />
              ) : null}
              documents{documents.sources.length > 0 ? ` · ${documents.sources.length}` : ""}
              {documents.state === "walking" ? " · walking" : ""}
            </button>
          </Tipped>
        )}

        {/*
          The map, immediately right of the panel whose corpus it draws (ADR-170): the same
          files, the same declared folders, seen as where their vectors sit. No dot: the map
          paints no state — a walk running is the documents chip's sentence to tell, and while
          one runs the map's own ask meets the single-flight refusal and says so in the drawer.
        */}
        {documents === null ? null : (
          <Tipped
            id={tipId("chip_map")}
            text={
              "The corpus the Documents panel manages, drawn as a sky: one star per indexed " +
              "file, gathered by the backend's clustering into galaxies — stars in one galaxy " +
              "read alike, and grey field stars are the files no galaxy claimed. " +
              "Clicking a star hands the file to the application your Windows binds to its " +
              "extension — the backend answers with its own sentence about the hand-off, and no " +
              "star stands for what the index has no row for."
            }
          >
            <button type="button" className="chip action" data-chip="map" onClick={onOpenMap}>
              map
            </button>
          </Tipped>
        )}

        {canConfigure ? (
          <Tipped
            id={tipId("chip_settings")}
            place="below-left"
            text={
              "Everything this process will let you change: the engine, the microphone, what may " +
              "be remembered, what runs on a clock. Every row there carries its own explanation; " +
              "the help button beside this one opens a page listing them all."
            }
          >
            <button type="button" className="chip action" data-chip="settings" onClick={onOpenSettings}>
              settings
            </button>
          </Tipped>
        ) : null}

        {/*
          The help, beside the settings it explains (ADR-059). A chip and not a menu entry, because
          the question it answers — "what does this button do" — is asked before anyone has found the
          right panel to be standing in.

          Conditional on the process saying it ships help pages, for the reason every other chip here
          is conditional: the help is a directory the package has to carry, and a button that opens
          nothing on a build that lost it is the affordance people stop trusting. The refusal is still
          reported when it happens — a build that has the pages and cannot hand them to a browser says
          so in the banner over the conversation.
        */}
        {canAskHelp ? (
          <Tipped
            id={tipId("chip_help")}
            place="below-left"
            text={
              "Opens the help in your own browser: what this application does and what every " +
              "setting beside it means. It ships inside the app — no network, nothing to install " +
              "— and opens in the browser, so you can leave it open beside the app."
            }
          >
            <button type="button" className="chip action" data-chip="help" onClick={onOpenHelp}>
              help
            </button>
          </Tipped>
        ) : null}

        {/*
          The About chip, to the right of the help it belongs with (ADR-071). It answers the other
          question a person asks when something has gone wrong — not "what does this do" but "what am
          I running, when was it made, and what is it made of" — and the two are asked in the same
          breath, so they sit beside each other.

          No count on the chip, unlike the skills and jobs chips: there is nothing to count, and a
          version number painted here would be a second copy of a fact that can then disagree with
          the panel. What the chip does is ask the process to look at its own files, now.
        */}
        {canAskAbout ? (
          <Tipped
            id={tipId("chip_about")}
            place="below-left"
            text={
              "What this build is, read from this build's own files: each manifest's declared " +
              "version, the date it can honestly name — a stamped build date or the newest commit " +
              "of a source checkout, and it says which — who made it, and the licence report " +
              "naming every piece of software it is assembled from. Opening the panel asks the " +
              "process to read again, so nothing is kept from an earlier look."
            }
          >
            <button type="button" className="chip action" data-chip="about" onClick={onOpenAbout}>
              about
            </button>
          </Tipped>
        ) : null}
      </div>
    </header>
  );
}
