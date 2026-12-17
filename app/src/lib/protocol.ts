/**
 * The UI half of the wire contract. Mirrors `backend/maximus/events.py` one-for-one.
 *
 * Keep the two files in step: the backend validates every payload it sends, so a
 * mismatch here is a bug in this file, not a difference of opinion.
 */

export const PROTOCOL_VERSION = 1;

export type Phase = "queued" | "thinking" | "writing" | "executing";
export type HealthState = "connected" | "queued" | "degraded" | "offline";
export type FinishReason = "stop" | "length" | "tool_calls" | "cancelled" | "error";

/** What produced a setting's value. `env` means the launcher set it, not the user. */
export type SettingSource = "default" | "config" | "env" | "settings";

export interface SettingDescription {
  path: string;
  /**
   * The value as the process holds it — except for a secret, which never travels (see `secret`).
   * A path can hold a number, a boolean, a string or a list of strings, so this stays open.
   */
  value: unknown;
  source: SettingSource;
  /** False when the field cannot take effect in the running process. */
  live: boolean;
  /**
   * The values this field accepts, read off the backend's own schema. Non-empty means the control
   * is a choice from exactly this list, in this order — an engine name, an ASR engine — and the
   * page must not invent alternatives. Empty means the field takes anything, which is why
   * `llm.base_url` gets a text box and `llm.engine` gets a picker: the difference is the schema's
   * to decide, so a new engine in `config.py` appears here without a page being edited.
   */
  options?: string[];
  /**
   * One sentence per option, for the rows where "the backend accepts this" is not the whole answer.
   * The Whisper sizes are why it exists: all five are accepted, two have weights on this machine, and
   * a picker that showed bare names would offer a 1.5 GB download exactly like it offered a setting.
   * The backend produced these by looking at the disk, so the page never calls an option available
   * because it read a name off a schema. Absent, or no entry for an option, means nothing to add.
   */
  option_notes?: Record<string, string>;
  /**
   * True when this field is a credential. The backend sends `value: ""` for these and never the
   * key: the page is a document in a webview, and a value typed into a field there is a value any
   * script there can read. The row is rendered from `has_value` instead — set, or not set.
   */
  secret?: boolean;
  /** Whether a credential is stored. Absent on a non-secret row, where `value` already says. */
  has_value?: boolean;
  /**
   * False for the handful of paths no settings patch may name at all — this process's network
   * surface, and two values a launch cannot honour from the file that holds them. Those rows are
   * still described, because a hidden setting is a setting the person will find in `config.toml`
   * and wonder about; they are not controls, because a box that saves a value nothing reads is a
   * lie with a spinner on it.
   */
  patchable?: boolean;
  /**
   * Why this row is not applied to the running process — either "staged, and the next launch will
   * use it" or "this is set in config.toml, not here". One field for both because the panel shows
   * one sentence per row and the backend already knows which of the two cases a path is in.
   */
  restart_reason?: string;
  /**
   * A sentence the backend produced because the value this row holds — the staged one when something
   * is staged — is one this machine cannot act on yet. Not a refusal: the value is saved and will be
   * used, and this says what has to happen first. The Whisper sizes are the case, and the sentence
   * comes from the same check the startup probe logs, so the panel cannot promise a fix the log then
   * contradicts. Absent means nothing is wrong with the value as it stands.
   */
  warning?: string;
  /**
   * The staged value: what the *next launch* would run with, when it differs from `value` (ADR-051).
   * A row can therefore hold two values that disagree, and the panel has to show both — a row that
   * shows only one is how a person ends up believing their change was ignored, or that it applied
   * when it did not. Absent means nothing is staged. On a secret row an empty string means
   * something is staged and withheld, exactly as `value`/`has_value` do.
   */
  pending?: unknown;
  /** Whether a value is staged, stated separately so a staged empty string is not read as "none". */
  has_pending?: boolean;
  /**
   * What this setting is for, and what changing it costs — the sentence behind the panel's info
   * bubble. It comes from one table in the backend (`settings_help.HELP`) and is sent with the row,
   * so the bubble and the settings page of the help site are the same sentence rather than two that
   * can drift apart. Three fields answer three different questions: `help` why anyone would want to
   * change this, `restart_reason` why a change waits, `warning` what is missing on this machine.
   * Absent means this build has nothing to say about the path — a gap in the table, not a setting
   * with nothing to explain, and a backend test keeps that from happening.
   */
  help?: string;
  /**
   * What this process actually uses, for the rows whose stored value is a placeholder for something
   * else. `system_prompt` is that row: an empty prompt means "the built-in wording", resolved in the
   * runtime, so `value` was an empty box standing in for six sentences of standing instruction —
   * changing one word meant writing the whole prompt from memory.
   *
   * It is sent beside `value` and never instead of it. An empty prompt *is* the state "no override":
   * overwrite `value` with the built-in text and `source` starts claiming a person chose what the
   * build ships, and a patch that changed nothing starts reporting a change. Absent means the stored
   * value is the value in use, which is every other row. Never filled for a credential.
   */
  effective?: unknown;
  /**
   * The value a patch must carry to put this row back on what this build ships with — for the prompt,
   * clearing the override rather than pasting a copy of the built-in in. Sent **only while the row is
   * off that value**, so a control that would do nothing cannot be drawn, and so this page never has
   * to know what an empty prompt means. Absent means there is nothing to restore.
   */
  restore?: unknown;
}

/** Where the microphone is. `error` always arrives with a `detail` saying why. */
export type VoiceState = "off" | "idle" | "listening" | "recognising" | "speaking" | "error";

/**
 * The voice surface as the backend found it, sent inside `session.hello` and again as
 * `voice.status` whenever a live voice setting lands.
 *
 * The keys are spelled the way the wire spells them — snake_case, like `max_context` and
 * `tokens_per_s` everywhere else in this file. That is worth saying out loud because a field
 * renamed to camelCase here reads as `undefined` forever and nothing fails: `default_device`
 * was spelled `defaultDevice` for exactly that reason, and the status bar's "will use the
 * Windows default" line had never once been reachable.
 *
 * `available` holds capability strings that came from probing this machine — `voice.asr`,
 * `voice.capture`, `voice.tts` — never from a config file. A build with no recogniser
 * reports no `voice.asr`, and the UI draws no microphone instead of one that does nothing.
 */
export interface VoiceStatus {
  available: string[];
  state: VoiceState;
  devices: string[];
  /**
   * Which of `devices` the backend opens when nobody names one — the microphone the operating
   * system calls the default, translated into the name ffmpeg can open. Absent means the
   * machine was asked and did not answer; it does not mean "the first one".
   */
  default_device?: string;
  voices: string[];
  /**
   * What the *engine* reports as its own language: `fr-FR` for the installed desktop
   * recogniser, absent for Whisper with detection left on. Not the language the user chose —
   * that is `speech_language` below, and the two are different facts.
   */
  language?: string;
  /**
   * Which recogniser this process will use — `system:MS-1036-80-DESK` or `whisper:base`.
   * Absent means speech input is off, which is a different sentence from "no recogniser is
   * installed" and is drawn differently. It travels because the confidence number below means
   * something different depending on which engine produced it, and `language` can legitimately
   * be absent while the microphone works: Whisper with detection left on has no single language
   * to promise before anyone has spoken.
   */
  recognizer?: string;
  /**
   * Which engine will make the sound: `system`, `openai`, or `none`. The counterpart to
   * `recognizer` above, and it travels for the same reason the recogniser's name does — the voice
   * name and the rate below mean different things per engine. "alloy" is not a Windows voice and
   * "Microsoft Hortense Desktop" is not an OpenAI one, so a picker that offered a voice without
   * naming the engine behind it would offer names the engine refuses. Absent means this build has
   * no speech output at all.
   */
  speaker?: string;
  /**
   * The language the conversation is pinned to, as the *user* set it — `fr`. Absent means
   * nobody pinned one, which is a working microphone with a different sentence attached to it:
   * Whisper detects per utterance, and the installed recogniser hears whatever Windows has
   * installed. Kept apart from `language` above because that one is what the engine says about
   * itself, and a picker built from it would offer languages nobody chose.
   */
  speech_language?: string;
  /**
   * The languages this machine can speak, as short codes, from the locales its own synthesiser
   * reported for its own voices. The dropdown is built from this list and nothing else, so it
   * cannot offer a language the machine will not pronounce. Empty means the voice host did not
   * report locales — an older host — and the dropdown then offers only "detect per utterance".
   */
  spoken_languages: string[];
  /**
   * Which voice will read an answer in `speech_language`. Absent means the machine's default
   * voice, either because no language is pinned or because nothing installed speaks the pinned
   * one; the second case is in `problems` and the log rather than hidden here.
   */
  speech_voice?: string;
  /**
   * Whether this process routes speech through a wake word (ADR-048). Absent means the backend
   * predates the feature, which is the same sentence as `false` and drawn the same way.
   */
  wake_enabled?: boolean;
  /**
   * The phrases that open an exchange, spelled the way the configuration spells them. They
   * travel because the sentence a person needs is "say maximus", not "a wake word is on": a chip
   * that cannot name the word leaves them guessing at it, and guessing at a wake word is how a
   * working microphone gets reported as a broken one.
   */
  wake_words?: string[];
  /** The phrases that close one. Both languages are in this list on purpose — the recogniser
   * picks the language of an utterance, not the configuration. */
  sleep_words?: string[];
  /**
   * Whether the microphone is armed right now: past the wake word, before the stop phrase, so
   * the next sentence is a request without the name in front of it. This is the standing answer
   * to "is it armed", and it lives here rather than only on the `voice.wake` moment because a
   * window that connects in the middle of an exchange has to draw the chip correctly.
   */
  armed?: boolean;
  /**
   * How many seconds of silence put an armed microphone back to standby. Absent when no wake
   * word is configured — there is no window to count — and a zero here would be a number the
   * configuration never had.
   */
  wake_timeout_s?: number;
  problems: string[];
}

/**
 * The shell surface as the backend found it (ADR-034), sent inside `session.hello` and again
 * as `shell.status` whenever a live shell setting lands or a command starts and stops.
 *
 * Snake_case like everything else on the wire — `max_output_chars` spelled
 * `maxOutputChars` here would read `undefined` forever and nothing would fail.
 *
 * `available` is a fact about this machine, not about a config file: the process looked for a
 * shell at startup and either found one or wrote down where it looked, in `problems`.
 * `headless` is the switch the status bar's chip flips — `true` means a command runs with no
 * window anyone can watch, `false` means the next one opens a console on this machine's screen.
 * It is the *next* command's mode, never a control over one already running: there is no way to
 * give a process a window after it started, and a button that implied otherwise would be a
 * promise this build cannot keep.
 */
export interface ShellStatus {
  available: boolean;
  enabled: boolean;
  headless: boolean;
  /** The executable's name, as found — `pwsh.exe` or `powershell.exe`. Absent means none was found. */
  shell?: string;
  /** Where a command starts. A starting point, not a boundary, and the tooltip says so. */
  cwd: string;
  timeout_s: number;
  max_output_chars: number;
  /** Commands running right now. The chip's dot is this number, not a guess from a tool event. */
  running: number;
  problems: string[];
}

/**
 * The delegated-worker surface as the backend resolved it (ADR-028), sent inside `session.hello`.
 *
 * Absent when `[delegation].enabled` was false when the process started — the normal case, and a
 * different sentence from "enabled and refused to start", which arrives here with `armed: false`
 * and the reason in `problems`.
 *
 * `armed` is not `enabled`. `enabled` is what the file says; `armed` is what the process could
 * actually resolve — a pinned definition, a directory that exists and takes writes, and a worker
 * that is not pointed at the one inference slot this machine has. A row reading *enabled* while
 * nothing is armed is the fake success this app refuses everywhere else, which is why the two are
 * separate fields rather than one.
 *
 * `cwd` is on the wire because the model is never given a directory argument, so this is the only
 * answer to "where did that worker run".
 */
export interface DelegationStatus {
  /**
   * Whether this machine has anything a worker could run in: the definition exists, is switched on,
   * and its directory resolves and takes writes. Kept apart from `armed` because the inference rule
   * can refuse a worker on a machine that could run one, and "there is nowhere to put it" and "it
   * is there and this build said no" are different sentences.
   */
  available: boolean;
  /** `[delegation].enabled` as the process started with it. Always true when this is sent at all. */
  enabled: boolean;
  /** The tool-server definition this section names, whether or not it was found. */
  entry: string;
  /** What this process resolved into a spawn it is allowed to make. */
  armed: boolean;
  /** The worker's server name as it appears in the tool-server list, once armed. */
  connected: boolean;
  cwd: string;
  timeout_s: number;
  max_output_chars: number;
  max_per_turn: number;
  inference: string;
  problems: string[];
}

/**
 * The browser this build can drive, and whether the next window will be visible (ADR-035).
 *
 * Sent inside `session.hello` and again as `browser.status` whenever the head switch moves.
 *
 * `headed` and `wanted_headed` are two different facts and the chip has to read both.
 * `wanted_headed` is what the switch says now; `headed` is what the running server's command
 * line says, which is the only answer to "will the next window be visible" that is not a wish.
 * A Playwright MCP server decides headedness when it launches the browser, so the switch is
 * live for a shell console and live for a browser window only through a relaunch — and when
 * that relaunch was not possible, `pending_restart` is true and `problems` says why. A chip
 * that read `wanted_headed` alone would claim a change that had not happened.
 */
export interface BrowserStatus {
  available: boolean;
  /**
   * Whether this build was asked to drive a browser at all — `playwright` named in the tool
   * servers. Kept apart from `available` because they answer different questions: "this machine
   * has a browser I could drive" and "this build will drive one". The head chip draws itself
   * from the second, so it never offers to show a window the configuration has ruled out.
   */
  enabled: boolean;
  headed: boolean;
  wanted_headed: boolean;
  pending_restart: boolean;
  /** `chromium-1248`, `msedge`, `chrome`. Absent means no browser was found. */
  browser?: string;
  /** The binary this build resolved. Absent when the server's own channel resolution is used. */
  browser_path?: string;
  /** `configured`, `playwright-cache` or `system` — how that browser was found, not guessed. */
  browser_source?: string;
  /** The runtime the server runs on, as measured: `@playwright/mcp 0.0.83 via node.exe (bundled)`. */
  runtime?: string;
  isolated: boolean;
  output_dir: string;
  problems: string[];
}

/**
 * What a tool is allowed to do, as the backend classified it (ADR-022).
 *
 * The tiers are the backend's, not the UI's: `unclassified` means nobody has said what the
 * tool does, and the backend refuses those. A UI that invented its own tiers would be
 * deciding permissions by appearance.
 */
export type ToolEffect =
  | "read-only"
  | "reversible-write"
  | "destructive"
  | "code-execution"
  | "unclassified";

/** One MCP server as the process found it — including "it never started", with the reason. */
export interface McpServerStatus {
  name: string;
  connected: boolean;
  version?: string;
  protocol?: string;
  tools: number;
  problem?: string;
}

/** One tool the model is actually offered, and the tier it sits at. */
export interface ToolOnOffer {
  name: string;
  effect: ToolEffect;
  /** True when the call asks first even though its effect is undoable — the file-upload case. */
  confirm_first: boolean;
}

/**
 * The tool surface as this process reported it, sent inside `session.hello`.
 *
 * `problems` carries every refusal — an unclassified tool, a floating version, a command
 * that is not on this machine — because a tool that quietly disappeared from the user's own
 * configuration is a mystery unless someone says why.
 */
export interface ToolSurface {
  servers: McpServerStatus[];
  tools: ToolOnOffer[];
  problems: string[];
}

/**
 * One tool a server advertised, and the state of the person's switch on it (ADR-068).
 *
 * Every advertised tool has a row, including the ones this build refuses to offer: a switch next
 * to a tool the classification table refused would otherwise be a control that does nothing, with
 * nothing beside it to say why. `enabled` is what the person asked for and `offered` is what the
 * backend did — they differ in both directions.
 */
export interface McpToolRow {
  server: string;
  /** The name the *server* advertises, not the qualified `<server>_<name>` the model is offered. */
  tool: string;
  effect: ToolEffect;
  enabled: boolean;
  offered: boolean;
  /** `off`, `unclassified`, `code-execution`, `invalid schema`, or empty when nothing blocks it. */
  reason: string;
}

/**
 * One tool server as its owner configured it, with what came of it (ADR-036).
 *
 * `env` never crosses this socket — only the *names* of its keys, because an MCP server's
 * environment is exactly where a token for someone else's service tends to live.
 */
export interface McpServerDefinition {
  name: string;
  command: string;
  args: string[];
  /**
   * `maximus` (written in Maximus's own file), `browser` (the command line this build assembled
   * from what it measured — the only one the head switch relaunches) or `claude-user` /
   * `claude-project` (found in another tool's configuration, which Maximus reads and never
   * writes). The panel draws the last two read-only.
   */
  source: string;
  /** Whether this build may start it at all. Off is shown, not hidden. */
  enabled: boolean;
  /** Whether a process is connected right now, as the running hub reports it. */
  connected: boolean;
  tools: number;
  /** The version a package runner was told to fetch. Empty means the command is a path. */
  package: string;
  /** A refusal, in the backend's own words. Empty means nothing was refused. */
  problem: string;
  /** Whether this entry came from a file Maximus owns, and the panel may therefore edit it. */
  editable: boolean;
  /**
   * Whether the update control makes sense on this row at all (ADR-088). True for a definition this
   * build owns whose command asks a runner to fetch a package, and for the browser row this build
   * assembled itself; false for a row whose command is an executable path (the path is its pin) and
   * for one found in another tool's configuration, which is updated in that file and not here. The
   * backend computes it rather than leaving the page to infer it from a name, because "is this row
   * ours" is a fact about the backend.
   */
  updatable: boolean;
  env_keys: string[];
  note: string;
  /**
   * How often this server may be called, as its row says (ADR-091): a cap on calls in flight, and
   * the floor in milliseconds between the moments two calls may start. Both zero means unlimited.
   * A row read out of another tool's configuration always says zero — this app reads those files
   * and never writes them, so there is nowhere honest to put a number for a server it does not own.
   */
  max_concurrent: number;
  min_gap_ms: number;
  /**
   * Whether this row's "Head" switch is on: may this server act while the person is watching
   * (ADR-092, ADR-110)? For an ordinary row false is the shipped state — the grant is the list whose
   * *absence* is the decision, so a server added next week arrives blocked rather than open. For a
   * watched surface the backend reads the opposite list, so an untouched one arrives on. The name is
   * the switch's position, not a key in the file: which key it is follows `head_exempt`.
   */
  head_allowed: boolean;
  /**
   * Whether this row is one of the watched surfaces — the browser window this build opened, or any
   * server acting on the desktop (ADR-092, re-read by ADR-110). Not "the chip cannot speak for this
   * row": every row has a "Head" switch now. It means the row starts allowed, and it is what tells
   * the click which of the two lists in `mcp_servers.json` to write.
   */
  head_exempt: boolean;
  /**
   * `stdio` (this app starts the program) or `streamable-http` (this app dials an address) — ADR-133.
   *
   * The panel asks one question of this field, `transport === "streamable-http"`, so a backend older
   * than that change — which sends no such field, and could only ever have drawn a row this app
   * starts — falls to the local reading rather than to a third state.
   */
  transport: string;
  /** The address a remote row is connected to. Empty for a row this app starts itself. */
  url: string;
  /**
   * The *names* of the request headers a remote row sends. Never their values, for the same reason
   * as `env_keys` two lines above: a header is where a token for someone else's service lives.
   */
  header_keys: string[];
}

/**
 * Every tool server this build knows about, and the state of the file that holds them.
 *
 * Published as `mcp.servers` after any change and carried in `hello`, like every other surface:
 * a window that opens late has to show the same list the one that was open during the change is
 * showing.
 */
export interface McpSurface {
  servers: McpServerDefinition[];
  /**
   * Every advertised tool, per server, with the state of its switch: the one-by-one menu the
   * panel draws (ADR-068). Empty for a server that never connected — there is nothing to name.
   */
  tools: McpToolRow[];
  /** Problems with the *definitions file*. Server startup problems ride on each entry. */
  problems: string[];
  /** Where the editable definitions live, so the panel can name the file it just wrote. */
  path: string;
  /**
   * `live` — the server was started or stopped just now. `restart` — the definition is saved and
   * will be used the next time the tool servers start. `grant` — a permission is saved and will be
   * used the next time this process starts, which is a longer wait than the tool servers restarting
   * (ADR-108). `""` — nothing was just changed, this is only the current state. Those are four
   * different promises and the panel says which one it is making.
   */
  applied: string;
  /**
   * Names this build was told to remove from the panel, and so neither assembles nor lists
   * (ADR-081). They are absent from `servers`, which is what a removal asks for, and absent from
   * nothing else: the panel names each one below the list, with the one control that puts it back.
   */
  dismissed: string[];
}

/** A tool-server change was refused, with every offending field named. */
export interface McpRejected {
  reason: string;
  fields: string[];
}

/**
 * What one "check for a newer release" click turned out (ADR-088).
 *
 * Sent unreplayed, like `mcp.catalog`: it reports one lookup at one moment, not a condition the
 * backend holds, and a window that connects later should not be shown that another window pressed a
 * button twenty minutes ago. The panel repaints either way, so the row itself always shows the
 * command line that is now true — this frame is the *why*, and the only place the version the index
 * named is ever written down.
 *
 * `outcome` is the whole answer, and each word is something a person can act on:
 *
 * - `updated` — the version moved, and `applied` says whether the server restarted on it.
 * - `current` — the row already runs the newest release the index names. The common case on a
 *   machine that has not changed, and saying so is the point: "there was nothing to do" and "nothing
 *   happened" are different answers.
 * - `unchanged` — the index named something else (older than the pin, or a shape the backend will
 *   not order against it) and the pin was left where it was.
 * - `refused` — this row is not something the panel can update, or the index answered with a version
 *   the pin rule would not accept.
 * - `unavailable` — the index did not answer, or this build has no way to install what it named.
 */
export interface McpUpdate {
  name: string;
  /** The package this row runs, as it read before the click: `windows-mcp==0.8.8`. */
  package: string;
  /** What the index named as newest, or empty when it did not name one. */
  latest: string;
  outcome: "updated" | "current" | "unchanged" | "refused" | "unavailable";
  /** The sentence for the row: which version replaced which, or why nothing did. */
  detail: string;
  /** The same words as `McpSurface.applied`, never `grant` — an update changes no permission. */
  applied: string;
  /** Which index answered, so the row can name where the number came from. */
  index: string;
  took_ms: number;
}

/**
 * One environment variable a registry package asks for — its name, never a value (ADR-082).
 *
 * `default` is the *publisher's* suggested value and is here for display only. It is never written
 * into a definition: an environment value is the one field in this whole path that reaches a
 * process with power, and a default that arrived over the network from someone else's metadata is
 * not this build's choice to make. `secret` is the publisher's own claim, which is why it is drawn
 * as a mark on the row rather than trusted as one.
 */
export interface McpCatalogEnv {
  name: string;
  required: boolean;
  secret: boolean;
  description: string;
  default: string;
}

/**
 * One server the public MCP registry describes, as far as this build is willing to trust it
 * (ADR-082).
 *
 * `server_name`/`command`/`args`/`env`/`note` — or, since ADR-133, `server_name`/`url`/`note` — are a
 * **draft** for one of the two add forms, and nothing in this frame writes anything. The person reads
 * what was filled and presses the same *add server* control they would have used to type it, which is
 * where the name rule, the pin rule and the reserved-name rule already live. A hit is a suggestion
 * with a provenance line, not an install.
 *
 * `problem` is empty when this build would accept that draft and is otherwise the backend's own
 * refusal sentence — the same one the form will answer with if the draft is submitted.
 *
 * Since ADR-154 one kind of hit is not a draft at all: an `mcpb` entry has no command line to
 * prefill — its manifest decides that at install time — and `bundle_url`/`bundle_sha256` carry
 * what the registry itself named, so the panel offers an install instead of a form.
 */
export interface McpCatalogHit {
  /** The registry's own name, reverse-DNS with one slash: the only thing here that says who published this. */
  registry_name: string;
  title: string;
  version: string;
  description: string;
  /** `active` or `deprecated`, as the registry's own metadata says. A deprecated server is listed, not hidden. */
  status: string;
  repository: string;
  /**
   * `npm`, `pypi`, `oci` — and the reason an `oci` row has no command line. Since ADR-154 also
   * `mcpb`: the kind this build can *install* rather than hand-type.
   */
  registry_type: string;
  identifier: string;
  /**
   * An `mcpb` hit's installable file: the https URL the registry names for it, and the digest it
   * publishes for those bytes (ADR-154). Empty for every other kind of hit. The digest is
   * integrity from the search side, not author trust — the install says which of the two it
   * checked — and the panel sends both back unchanged so the backend can re-check before a byte
   * is unpacked.
   */
  bundle_url: string;
  bundle_sha256: string;
  server_name: string;
  /**
   * The draft's transport (ADR-133): `stdio` when the draft is `command`/`args`, `streamable-http`
   * when it is `url`. A package entry is always the first — a package is a program this build would
   * start — and a `remotes` entry is the second only when it says `streamable-http`; an `sse` remote
   * is not offered at all, so it never reaches a draft.
   */
  transport: string;
  command: string;
  args: string[];
  /** The address a `streamable-http` draft would dial. Empty for a local one. */
  url: string;
  env: McpCatalogEnv[];
  /** What only the person can supply: a required variable, an argument the registry left unfilled. */
  needs: string[];
  note: string;
  problem: string;
  /** Whether the name this build derived is already used by a server on this machine. */
  name_taken: boolean;
}

/**
 * The answer to one `mcp.search`: what the registry said, and what this build made of it (ADR-082).
 *
 * Not replayed — it answers a click, it is not a condition this process holds, and a window that
 * opens later should not be shown a search someone else ran.
 *
 * The four counts exist because one number would be a lie. The registry returns *every version of
 * every match* (measured: 100 entries for 10 distinct servers), and a large share of what it lists
 * is not a program this build would start (measured 2026-10-22: 207 of the first 300 entries carry
 * no package). What that share *means* moved on 2026-11-01 (ADR-133): a remote endpoint is a server
 * this build can connect to, so most of those entries are shown now, and `dropped` has shrunk to
 * the servers offering neither a stdio package nor a streamable-http remote. How far it fell is
 * measured in the ROADMAP row for that change, not asserted here.
 */
export interface McpCatalog {
  query: string;
  hits: McpCatalogHit[];
  /**
   * `""` on a real answer — including one that matched nothing. Otherwise `timeout`,
   * `unreachable`, `http`, `malformed` or `unavailable`. "No server matched" and "the registry did
   * not answer" are different things to act on, and the measured service is slow enough (0.7 s to
   * over 60 s, one request never answered) that both are ordinary outcomes.
   */
  error: string;
  detail: string;
  took_ms: number;
  /**
   * Entries returned; distinct servers among them; servers left out because nothing on them is a
   * program this build can start or an endpoint it can dial — a package for a runner it does not
   * have is *shown* with that refusal printed on it, not dropped; hits shown; and servers that
   * survived all of that and were still not sent, because the list stops at the backend's own cap.
   *
   * The last count is new (ADR-134) because the other four stopped adding up the day a remote entry
   * became a row: `github` answered 27 servers, 0 left out, 12 shown, and 15 of them were counted
   * nowhere. A page cannot recover that number from a truncated list, so the backend sends it.
   */
  seen: number;
  distinct: number;
  dropped: number;
  shown: number;
  capped: number;
  /** `0` means the registry was asked just now; anything else means the answer came from the cache. */
  age_s: number;
}

/** A call about to run. Announced before the side effect, never after. */
export interface ToolStarted {
  tool: string;
  server: string;
  effect: ToolEffect;
  /** Truncated and credential-scrubbed. The arguments themselves never cross this socket. */
  args_summary: string;
}

/**
 * One picture a tool produced, for the person's window and for nobody else (ADR-070).
 *
 * `data` is base64 with no `data:` prefix — the prefix is added where it is rendered, so a
 * `javascript:` or `data:text/html` value could never arrive already-formed. The backend keeps a
 * picture only inside its own ceilings (2 MB each, 4 MB per call), and the model is given a
 * sentence about the picture rather than the pixels: this is an image for the human to look at.
 */
export interface ToolImage {
  mime: string;
  data: string;
  size_bytes: number;
}

/** How a call ended — including the ones that never ran, whose reason arrives here too. */
export interface ToolFinished {
  tool: string;
  ok: boolean;
  duration_ms: number;
  effect: ToolEffect;
  error?: string;
  approval?: string;
  /**
   * The pictures this call produced, in the order the server returned them. Absent or empty means
   * nothing to show; the backend always sends the field, so a window never has to guess which.
   */
  images?: ToolImage[];
}

/**
 * A desktop call that was allowed and is now waiting for the machine to go quiet (ADR-067).
 *
 * Not a state frame: it describes one call inside one turn, and a window that connects later has
 * missed the wait rather than inheriting a parked call. The card already told this person they were
 * consenting to a wait; this is the part where the wait is what they can see, and the reason it
 * exists is that the click which answered the card is itself the movement being waited out.
 */
export interface ToolParked {
  tool: string;
  server: string;
  effect: ToolEffect;
  /** The server's own word for who holds the machine: `user`, `takeover_pending`, `unavailable`. */
  reason: string;
  /** Seconds of lockout the desktop server says are left. Its ten-second clock restarts on every
   * real movement, so this can grow, and a frame is sent again when it does. */
  wait_seconds: number;
  /** Seconds this call has already spent waiting. */
  waited_s: number;
  /** The ceiling from `[mcp].desktop_wait_s`. At zero there is no wait, and no frame either. */
  budget_s: number;
}

/** A call waiting for a person, with its deadline attached. */
export interface ApprovalRequested {
  approval_id: string;
  tool: string;
  server: string;
  effect: ToolEffect;
  args_summary: string;
  reason: string;
  /** Seconds the backend will wait. Silence is a refusal, and the card has to say so. */
  expires_in_s: number;
}

/** An approval resolved — by this client, another one, or by its deadline. */
export interface ApprovalDecided {
  approval_id: string;
  /** `allow` covers "allow once" and "allow for this session"; the grant is its own frame. */
  decision: "allow" | "deny" | "expired";
  /** False when the decision arrived after the deadline and resolved nothing. */
  resolved: boolean;
}

/**
 * One tool the user allowed for the rest of the session.
 *
 * `uses` counts the calls that ran on it. A standing permission that shows only a name is a
 * standing permission nobody revokes, so the count arrives with the name rather than being
 * something the user has to remember.
 */
export interface ApprovalGrant {
  tool: string;
  effect: ToolEffect;
  uses: number;
}

/**
 * Every session grant this process is holding. An empty list is a fact worth drawing; the field
 * being absent from `session.hello` means this build has no approval layer at all.
 */
export interface ApprovalSurface {
  grants: ApprovalGrant[];
}

/** What kind of thing a memory is. The backend's vocabulary, not the UI's. */
export type MemoryKind = "preference" | "fact" | "project" | "decision" | "lesson";

/**
 * Who asserted it. This is the column the whole memory design rests on: "I said this" and
 * "the assistant concluded this" are different claims, and the explorer has to show which.
 * `dream` is reserved for the consolidation pass (M6) and is not produced by this build.
 */
export type MemoryOrigin = "user" | "model" | "dream";

/**
 * `contradicted` means the store holds something incompatible and nobody has decided yet;
 * `superseded` and `rejected` are kept for the record and never recalled.
 */
export type MemoryStatus = "active" | "contradicted" | "superseded" | "rejected";

/** One derived memory, with its provenance attached. */
export interface MemoryFact {
  id: string;
  kind: MemoryKind;
  value: string;
  origin: MemoryOrigin;
  status: MemoryStatus;
  confidence: number;
  created_at: string;
  updated_at: string;
  subject: string;
  predicate: string;
  /** The transcript row this came from, when one still exists. */
  source_message_id?: number;
  superseded_by?: string;
}

/**
 * Two memories that cannot both be true.
 *
 * An empty `resolution` with no `resolved_at` is the state the explorer has to make noise
 * about: the assistant is holding two incompatible things and has not been told which.
 */
export interface MemoryConflict {
  id: string;
  a_id: string;
  b_id: string;
  detected_at: string;
  resolution: string;
  resolved_at?: string;
}

/**
 * What is held, what is in conflict, and how much of it there is — one snapshot, not a delta.
 *
 * The explorer repaints from fact the way the transcript does, so a client that connected
 * late or missed a frame still shows the truth. `query` names the search this list answers,
 * because "all your memories" and "the ones matching *hiking*" must not look identical.
 */
export interface MemorySurface {
  facts: MemoryFact[];
  conflicts: MemoryConflict[];
  /**
   * `status:*`, `origin:*`, `active_origin:*`, `kind:*`, `conflicts:unresolved`, `revisions`.
   *
   * `origin:*` counts every row whatever its status — the inventory of the file. `active_origin:*`
   * counts only the rows a turn can be handed, which is what the explorer's header line is phrased
   * as. Both are sent because they answer different questions.
   */
  counts: Record<string, number>;
  query: string;
  truncated: boolean;
  /** Set when this build has no memory layer: a click gets an answer that says why. */
  problem?: string;
}

/**
 * One stage of the overnight consolidation pass, in the order the pipeline runs them.
 *
 * The UI draws these names rather than translating them: they are the words the journal uses,
 * and a panel that renamed `digest` to "summary" would be disagreeing with the report a person
 * is reading.
 */
export type DreamStage =
  | "sweep"
  | "extract"
  | "summarise"
  | "link"
  | "dedupe"
  | "digest"
  | "commit"
  | "audit"
  | "briefing";

export type DreamJobStatus = "running" | "completed" | "cancelled" | "failed";

/**
 * What became of a proposal. `duplicate` and `conflict` are not refusals by the user — the
 * pipeline parked them itself, and `note` says what they collided with.
 */
export type ProposalStatus = "pending" | "accepted" | "rejected" | "duplicate" | "conflict";

/**
 * Which pipeline stage wrote a proposal row, and therefore whether an empty `evidence` is a
 * fact about the row or a hole in it. `extract` reads the record and must cite a message in it;
 * `summarise` restates the memories already held and cites nothing. Written by the backend —
 * the model's own `kind` label is not this answer, which is the defect this exists for.
 */
export type ProposalStage = "extract" | "summarise";

/** One dream run as the journal lists it. */
export interface DreamJobSummary {
  id: string;
  started_at: string;
  status: DreamJobStatus;
  /** True when the run changed nothing at all — not even a proposal. */
  dry_run: boolean;
  /** The last stage that *finished*, not the one that was running when it stopped. */
  stage: string;
  finished_at?: string;
  error: string;
  model: string;
  /** The provider's own token report, not an estimate over characters. */
  tokens_used: number;
  calls_used: number;
  /** Why a run stopped early: "cancelled by the user", "token budget (…) reached". */
  cancel_reason: string;
  requested_by: "scheduler" | "user";
  /**
   * Why this run happened, in one sentence, when `requested_by` alone would mislead — a
   * catch-up for a scheduled hour the machine was asleep through. Empty for a run that was on
   * time. The category column stays closed on purpose: a late run *was* asked for by the clock.
   */
  note: string;
  /** Read out of the run's own report, so the list answers "what did that night do?". */
  episodes: number;
  candidates: number;
  committed: number;
}

/**
 * Something dream would like to remember. It is not a memory.
 *
 * `rationale` and `evidence` are the reason the row is decidable at all: a person reading this
 * at 08:00 about something staged at 03:30 decides on the sentence and the cited transcript
 * rows, not on `confidence`.
 */
export interface DreamProposal {
  id: string;
  job_id: string;
  kind: MemoryKind;
  value: string;
  status: ProposalStatus;
  created_at: string;
  /** Which stage produced the row. Never inferred by the UI. */
  stage: ProposalStage;
  subject: string;
  predicate: string;
  confidence: number;
  rationale: string;
  /** Message ids in the transcript. A `summarise` row may cite nothing; an `extract` one may not. */
  evidence: number[];
  note: string;
  decided_at?: string;
  decided_by?: "user" | "system";
  fact_id?: string;
}

/** One stage starting, finishing or failing. Counts and names only — never model text. */
export interface DreamProgress {
  job_id: string;
  stage: DreamStage;
  status: "started" | "finished" | "failed" | "skipped";
  detail: string;
  items: number;
  tokens_used: number;
}

export interface DreamStageReport {
  stage: DreamStage;
  status: "finished" | "failed" | "skipped";
  items: number;
  ms: number;
  detail: string;
}

/** A proposed relationship between two memories. Proposed: nothing writes edges unreviewed. */
export interface DreamLinkProposal {
  a_id: string;
  b_id: string;
  relation: string;
}

/** What one run produced, including the dry-run report a person reads before deciding. */
export interface DreamReport {
  job_id: string;
  dry_run: boolean;
  status: DreamJobStatus;
  started_at: string;
  stages: DreamStageReport[];
  episodes: number;
  candidates: number;
  duplicates: number;
  /** Candidates this run dropped because an earlier candidate of the same run already said them
   *  (ADR-128). Optional because a report written before this change carries no such count. */
  restatements?: number;
  contradictions: number;
  committed: number;
  proposals: DreamProposal[];
  links: DreamLinkProposal[];
  summary: string;
  open_questions: string[];
  next_actions: string[];
  briefing: string;
  /** Why a run ended early, in the pipeline's words. Empty when it ran to the end. */
  stopped: string;
  problem: string;
  tokens_used: number;
  calls_used: number;
  finished_at?: string;
}

/**
 * The dream journal as this process holds it: recent runs, open proposals, and the rules.
 *
 * A snapshot rather than a delta, exactly like `memory.state`, for the same reason — a window
 * that connected at 03:31 has to paint the truth in one frame. The config fields travel because
 * "dream mode is off", "dream mode is armed for 03:30" and "dream mode ran and found nothing"
 * are three different sentences, and a schedule the UI invented would be a lie about when the
 * assistant is thinking.
 */
export interface DreamSurface {
  jobs: DreamJobSummary[];
  proposals: DreamProposal[];
  /** `proposal_pending`, `proposal_accepted`, …, `episodes_unconsolidated`, `jobs`. */
  counts: Record<string, number>;
  enabled: boolean;
  /** Local "HH:MM", or empty for no automatic run. Never invented by the UI. */
  schedule: string;
  idle_only: boolean;
  dry_run: boolean;
  auto_commit: boolean;
  /**
   * Whether a run the clock missed — a machine that was off at 03:30 — is made up at the next
   * launch. Travels with the surface because the journal is where that rule is read and set.
   */
  catch_up: boolean;
  /** When the scheduler will next run, if it is going to run at all. */
  next_run_at?: string;
  running_job_id?: string;
  truncated: boolean;
  /** Set when this build has no dream layer, or when a command named something absent. */
  problem?: string;
}

/**
 * The unit a job repeats on. Deliberately six words and not a cron expression (ADR-045), and the
 * two sub-day units arrived with the count that makes them mean anything (ADR-046): `minute` and
 * `hour` are the units a person most often wants *n* of, and the count belongs to all six —
 * "every 2 weeks" is the same field, and a field meaningful for two units and ignorable for four
 * is a field that lies about the other four.
 */
export type JobFrequency = "minute" | "hour" | "day" | "week" | "month" | "year";

/** The largest count the backend accepts for a unit — `every` above, and the panel's own bound. */
export const EVERY_MAX = 1000;

/**
 * What became of one occurrence.
 *
 * `skipped` is the run that never reached the model — the assistant was answering someone else, or
 * the run was asked for while another run held the slot. It is a status rather than an error string
 * because "it did not run" and "it ran and failed" are different questions, and only the second one
 * has a stack trace behind it.
 */
export type JobRunStatus = "running" | "completed" | "cancelled" | "failed" | "skipped";

/**
 * One scheduled job, as the person who wrote it named it.
 *
 * `start_at` is a *local* wall-clock time with no offset — what someone typed into a date control
 * on this machine — while `next_run_at` is UTC like every other timestamp on this wire. The panel
 * labels both rather than smoothing the difference over.
 *
 * `recurring_prompt` is the brief's optional second prompt: empty means `base_prompt` runs every
 * time including the first, and set means the base prompt runs once and this one runs after that.
 */
export interface JobDefinition {
  id: string;
  name: string;
  base_prompt: string;
  frequency: JobFrequency;
  /**
   * How many of `frequency` sit between two occurrences: 15 + `minute` is a quarter hour, 2 +
   * `week` is a fortnight. Always at least 1, and 1 is what every job written before the field
   * meant — the migration backfilled it rather than leaving old rows with no schedule.
   */
  every: number;
  start_at: string;
  created_at: string;
  updated_at: string;
  recurring_prompt: string;
  enabled: boolean;
  /** When this job will next run, or absent when it is switched off or has no occurrence ahead. */
  next_run_at?: string;
  /**
   * Every occurrence this job has a row for, skipped ones included. The history count: what
   * "N runs so far" and the delete sentence add up. Not the number that says which prompt
   * comes next — that is `sent_runs`.
   */
  runs_so_far: number;
  /**
   * The occurrences that reached a prompt, which is the index the backend's `Job.prompt_for`
   * takes. The chip naming the next prompt reads this and nothing else: a job whose first
   * occurrence hit a busy assistant has one row, no sent run, and the base prompt still
   * ahead of it. Sent rather than counted here because this panel is handed a truncated
   * run list, and a count taken from a page is a count of the page.
   */
  sent_runs: number;
}

/**
 * One occurrence of one job: when it ran, what it sent, what came back, what broke.
 *
 * This is the record the Jobs panel exists to show, so the two fields that answer "when did it run"
 * and "did anything error" are not optional. `output` is capped by `[jobs].max_output_chars` with
 * the cap stated in `truncated` rather than left to be inferred from a length.
 */
export interface JobRun {
  id: string;
  job_id: string;
  /** Joined from the job at read time, so renaming a job relabels its history instead of forking it. */
  job_name: string;
  started_at: string;
  status: JobRunStatus;
  requested_by: "scheduler" | "user";
  prompt: string;
  finished_at?: string;
  output: string;
  error: string;
  /** The occurrence this run belongs to, as local wall-clock. Empty for a run asked for by hand. */
  scheduled_for: string;
  turn_id?: string;
  model: string;
  /** Why this run happened the way it did, in prose, next to the machine-readable status. */
  note: string;
  truncated: boolean;
}

/**
 * The jobs this process holds, the runs it has recorded, and the rules it runs under.
 *
 * A snapshot rather than a delta, exactly like `memory.state` and `dream.state`: every job command
 * is answered with a fresh one, so two windows and a late reconnect cannot drift apart. The config
 * fields travel because "the clock is off in config.toml", "no jobs are defined" and "a job is
 * running right now" are three different sentences on screen.
 */
export interface JobSurface {
  jobs: JobDefinition[];
  runs: JobRun[];
  counts: Record<string, number>;
  /** Whether this build armed the clock at launch (`[jobs].enabled`) — the machine-wide switch. */
  enabled: boolean;
  /** Whether a job waits for the assistant to be idle before it starts. */
  idle_only: boolean;
  /** Whether an occurrence that passed while this machine was off is made up at the next chance. */
  catch_up: boolean;
  running_run_id?: string;
  truncated: boolean;
  /** Set when this build has no job scheduler, or when a command named something absent. */
  problem?: string;
}

/**
 * One row of the conversation queue (ADR-202): what the person pressed "Send to jobs queue"
 * on, and what became of it. Mirrors the backend's `QueueRow` field for field — the panel's
 * row IS the store's row, and a wire field invented between the two is a claim the table
 * never made.
 *
 * `conversation_id` is absent until a worker starts, and stays absent if the person later
 * deletes that conversation from the History panel (the migration's `SET NULL` law): the row's
 * own sentence stands with its load path gone, and the panel offers no dead click.
 */
export interface QueueRow {
  id: string;
  prompt: string;
  status: "queued" | "running" | "paused" | "done" | "failed" | "cancelled";
  conversation_id?: string | null;
  turn_id: string;
  created_at: string;
  started_at: string;
  finished_at: string;
  output: string;
  error: string;
  truncated: boolean;
}

/**
 * The queue's rows, the worker ceiling this build runs under, and how many seats are taken.
 * A snapshot like every other surface, and the ceiling travels with it for ADR-200's reason:
 * a row reading `paused` means nothing until the panel can name the rule that paused it — and
 * that rule is a number the panel itself can change (`jobs.queue_workers`, live), so the
 * painted ceiling must be the one the engine just applied, not one remembered from a frame
 * before another window patched it.
 */
export interface QueueSurface {
  rows: QueueRow[];
  max_workers: number;
  running: number;
  /** Rows owed work — `queued` and `paused` — counted by the store, past the truncated window. */
  waiting: number;
  truncated: boolean;
  /** Set when this build has no conversation queue, or when a remove was refused, and why. */
  problem?: string;
}

/**
 * One sentence announcing that a queue job finished, failed, was cancelled, or was
 * interrupted by a restart — the popup over the main window the person asked for. Not
 * replayed: the row and its status are the record, and this frame's whole job is "look now".
 * A job that needs a tool approval asks for it through `approval.requested` (the card IS that
 * popup); the window joins the two locally when an approval arrives for a turn the queue owns.
 */
export interface QueueNotice {
  queue_id: string;
  kind: "done" | "failed" | "cancelled" | "interrupted";
  sentence: string;
  conversation_id: string;
}

/**
 * One skill, as it stands in its own file under the skills directory.
 *
 * `prompt` is the text that joins a future turn when `enabled` is true — an instruction the person
 * wrote or confirmed, which is why the panel shows it in full instead of a summary of it.
 * `conversation_id` is provenance, not a foreign key: the conversation a skill was distilled from
 * may be gone, and nothing here decides what a skill may do.
 */
export interface SkillDefinition {
  id: string;
  name: string;
  prompt: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
  /**
   * `"manual"` was typed in, `"conversation"` came from a distillation that was confirmed, and
   * `"downloaded"` was fetched out of somebody else's repository — which is why it arrives switched
   * off, and why the row carries an "update" button and the other two do not.
   */
  source: "manual" | "conversation" | "downloaded";
  conversation_id: string;
  /** One line on what the skill is for — the model's own sentence when it was distilled. */
  summary: string;
  /**
   * Provenance, and the whole of it for a downloaded skill (ADR-093). Empty for a skill this person
   * wrote, which is the point: the row can say where a stranger's words came from without a second
   * list to keep in step, and the answer survives a restart because it is in the file.
   */
  origin: string;
  /** The skill's own name inside `origin`, which is what a re-fetch asks for. */
  upstream: string;
  /** The content hash the fetcher reported for the copy this machine installed. */
  hash: string;
  /** Files besides `SKILL.md` that came with it — counted by the backend, never opened by it. */
  extra_files: number;
}

/**
 * A skill read out of a conversation, **not saved** — the confirmation step the brief asked for.
 *
 * Nothing is held on the server between this frame and the person's decision: confirming sends the
 * text below back through `skill.create`, so what was approved and what gets written are the same
 * bytes. `note` says what the call actually read (how many messages, what had to be truncated),
 * which is the difference between a proposal built on the whole conversation and one built on its
 * tail.
 */
export interface SkillProposal {
  proposal_id: string;
  name: string;
  summary: string;
  prompt: string;
  conversation_id: string;
  model: string;
  created_at: string;
  note: string;
}

/**
 * Every skill this process holds, and the rules it injects them under.
 *
 * A snapshot rather than a delta, for the reason every other surface is one (ADR-016): two windows
 * and a late reconnect must not disagree about what is in effect. `injected`/`omitted` next to
 * `max_context_chars` is what lets the panel say "this one is on but did not reach the model" —
 * without the budget the person could only guess it. `problems` names files this build could not
 * read, so an empty list is never a claim about a directory that has a file in it.
 */
export interface SkillsSurface {
  skills: SkillDefinition[];
  counts: Record<string, number>;
  /** Whether this build injects skills at all (`[skills].enabled`, armed at launch). */
  enabled: boolean;
  max_context_chars: number;
  injected: number;
  omitted: number;
  /** Where the files live, as this process resolved it — the panel prints it. */
  dir: string;
  problems: string[];
  truncated: boolean;
  /**
   * Whether this machine has the program that fetches a skill (ADR-093). On every repaint rather
   * than sent once, so a window that opens late says the same sentence about this machine as one
   * that has been open since launch — and draws no search box when the answer is no.
   */
  can_download: boolean;
  /** Which copy was found, and where: `skills@1.7.4 (bundled) at …`, or the reason there is none. */
  fetcher: string;
}

export interface SkillsRejected {
  reason: string;
  fields: string[];
}

/**
 * One skill the index found, named the way the index names it (ADR-093).
 *
 * `source` and `name` together are the two things to read before pressing install: *whose*
 * repository, and which skill inside it. They are carried in the index's own spelling rather than
 * rewritten, because they are also the two arguments a fetch is made of — a person who wants to
 * check what this build is about to download can type them into a browser.
 *
 * `installs` is the index's own rounded count, and it travels because it is the only signal the
 * search gives about how much of this is a stranger's repository nobody has run.
 */
export interface SkillSearchResult {
  name: string;
  source: string;
  installs: number;
  page: string;
}

/**
 * The answer to one window's search, and nothing else (ADR-093).
 *
 * Deliberately **not** a surface and never replayed: a list of things to install that a second
 * window never asked for would be indistinguishable from one it did, because the frame carries no
 * addressee. `note` is what stops an empty list being ambiguous — the index found nothing, and the
 * index never got as far as answering, are different sentences.
 */
export interface SkillsSearch {
  query: string;
  results: SkillSearchResult[];
  note: string;
  at: string;
  /** The index names at most twenty skills for any query, so a full page is not the whole answer. */
  truncated: boolean;
  /** The publisher the page was narrowed to, empty for the whole index. See the command's `owner`. */
  owner: string;
}

export interface SessionHello {
  backend_version: string;
  /**
   * Which process is answering, drawn once when it started. Absent from a backend older than the
   * field, which is why the reducer falls back to `backend_version` when it is missing.
   *
   * The version cannot answer this question: a restart the panel asked for relaunches the same
   * build, so both processes report the same one. And the guess matters in both directions — keep
   * the state and a turn that died with the old process keeps streaming a caret over an answer
   * nobody is producing, drop it and a reconnect inside one process throws away approval cards the
   * person still has to answer.
   */
  launch_id?: string;
  protocol: number;
  capabilities: string[];
  model?: string;
  max_context?: number;
  /**
   * Every setting this build knows about, live and restart-required alike. Part of hello
   * rather than a request the UI has to remember to make: like the transcript, it is
   * connection state, and a panel that guessed would show the wrong number.
   */
  settings: SettingDescription[];
  /** Absent when this build has no voice pipeline at all. */
  voice?: VoiceStatus;
  /**
   * Absent when this build was not asked for a shell at all — `[shell].enabled` was false when
   * the process started. Present with `available: false` means a person asked for one and this
   * machine has nothing to run, which is a different sentence and gets a different tooltip.
   */
  shell?: ShellStatus;
  /**
   * Absent when this build has no worker layer at all — `[delegation].enabled` was false when the
   * process started. Present with `armed: false` means a person asked for a worker and this build
   * refused to start one, which is a different sentence and gets a different tooltip.
   */
  delegation?: DelegationStatus;
  /**
   * Which browser this build turned out to be able to drive, and whether the next window will be
   * visible (ADR-035). Present even when the probe found nothing, because the reason it found
   * nothing is the useful part — and absent means this build has no browser capability at all.
   */
  browser?: BrowserStatus;
  /**
   * Absent when this build has no tool stack at all — a different answer from an empty one,
   * which means "configured, and nothing on this machine satisfied the configuration".
   */
  tools?: ToolSurface;
  /**
   * Which tool servers exist, who defined each one, and whether this build may start it
   * (ADR-036). The panel that adds a server paints from this.
   */
  mcp?: McpSurface;
  /**
   * The session grants this process is holding — the permissions a window that opens late is
   * inheriting, and the reason it has to be able to see and revoke them. Absent means this build
   * has no approval layer at all; an empty list means it has one and nothing has been granted.
   */
  approvals?: ApprovalSurface;
  /**
   * Absent when this build has no memory layer at all. An empty surface means one exists
   * and holds nothing — the explorer renders those differently.
   */
  memory?: MemorySurface;
  /**
   * Absent when this build has no dream layer at all. An empty surface means one exists and
   * has never run — and `enabled: false` means it exists but is switched off. Those are three
   * different sentences, and the journal draws them differently.
   */
  dream?: DreamSurface;
  /**
   * Absent when this build has no job scheduler at all. An empty surface means one exists and no
   * job has been written — and `enabled: false` means jobs exist but the clock is held back by
   * `[jobs].enabled`. Three different sentences, and the panel draws them differently.
   */
  jobs?: JobSurface;
  /**
   * The conversation queue (ADR-202), painted on connect like the job surface above it.
   * Absent means this build has no queue layer at all — and then the StatusBar draws no
   * chip; a panel that opened blank waiting for a frame would assert "nothing is queued"
   * about rows it has not read.
   */
  queue?: QueueSurface;
  /**
   * Absent when this build has no skills layer at all — the directory could not be opened, which
   * is a different sentence from "no skills yet" and gets a different panel. Present with none
   * means the layer exists and the directory is empty; `enabled: false` means skills exist but
   * `[skills].enabled` is holding them out of every turn.
   */
  skills?: SkillsSurface;
  /**
   * Absent when this build has no documents layer to paint at all — no store, or no `[rag]`
   * extra (ADR-162), which is also the state the `documents` capability announces. Present
   * with no sources means the layer exists and nobody has pointed it at a directory yet;
   * `enabled: false` means retrieval is switched off and the panel will refuse a walk with the
   * words that name the switch. Those are three different sentences, and the drawer draws them
   * differently.
   */
  documents?: DocumentsSurface;
}

/**
 * The replay this reconnect asked for could not be given — sent to one socket, right after
 * `session.hello`, and only when there is a hole.
 *
 * The bus replays from a bounded buffer. A window that sleeps longer than that buffer holds comes
 * back with the later frames and no word about the earlier ones, which is the failure `resume_from`
 * exists to prevent: a streamed answer whose middle is gone, drawn as though nothing was lost. So
 * the bus says what it could not hand over, and the window says so too.
 *
 * Like hello, its `seq` is the bus cursor rather than a new event — it is connection state, never
 * replayed, and it belongs to this one socket rather than to every window.
 */
export interface SessionGap {
  /** The cursor this window named in `resume_from`. */
  resume_from: number;
  /** The oldest frame the buffer still holds; 0 when it holds nothing at all. */
  oldest_seq: number;
  /** How many events sit between the two — what this window will never be handed. */
  missing: number;
}

export interface HealthUpdated {
  state: HealthState;
  model?: string;
  busy?: boolean;
  queued?: number;
  phase?: string;
  tokens_per_s?: number;
  latency_ms?: number;
  detail?: string;
}

/**
 * One probe of the inference endpoint, asked for by name from the settings panel (ADR-076).
 *
 * The chip's `health.updated` answers "is the engine up" on a timer and never says what it reached.
 * This answers the other question — *this* endpoint, with *these* settings, right now — so it names
 * the engine, the URL, the model, the version, how long it took, and the server's own words when it
 * had any. A chip that says "connected" cannot tell you whether it reached the URL typed a minute
 * ago or the one the process fell back to; this can.
 *
 * Not replayed. A reachability reading is a measurement of one moment, so a window that opens later
 * is not handed a connection it never made. The panel keeps the answer while it is open and drops it
 * the moment an `llm.` setting moves, because the thing that was tested is then not the thing that
 * is configured.
 */
export interface LlmTested {
  engine: string;
  base_url?: string;
  model?: string;
  version?: string;
  reachable: boolean;
  loaded?: boolean;
  latency_ms?: number;
  /** The server's own words when it had any, or the name of the exception when the probe failed. */
  detail?: string;
}

/**
 * One dial of the vector database's address, asked for from the settings panel by name (ADR-196).
 *
 * `LlmTested`'s shape at the other door the panel can reach: not "is the container up on a timer"
 * but "does *this* address answer as Qdrant, right now" — which is why `address` is spelled back.
 *
 * `reachable` means **a database answered as Qdrant at that address**, not "retrieval works".
 * A live container with no collection arrives green with `collection_missing` set: those two
 * failures are different sentences to act on, and a panel that merged them would send the person
 * off to fix a container that is running. `enabled` rides along because the probe measures the
 * address, not the restart-required switch; the panel says which is which.
 *
 * Not replayed, `llm.tested`'s law: a reachability reading measures one moment, and the panel
 * drops the answer the moment a `rag.` row moves, because the dialed address is then not the
 * configured one.
 */
export interface RagTested {
  reachable: boolean;
  collection_missing?: boolean;
  enabled?: boolean;
  /** The host:port actually dialed, spelled as the settings rows spell it — no scheme, and the backend's shape gate means it cannot carry credentials. */
  address?: string;
  version?: string;
  collection?: string;
  points?: number;
  latency_ms?: number;
  /** The reachability ladder's own sentence, verbatim — nothing-listening / wrong-port-half / collection-missing each name a different thing to fix. */
  detail?: string;
}

/**
 * One graph's worth of samples, oldest first, exactly as the inference engine sampled them.
 *
 * A `null` is a sample the engine did not take, and it stays null rather than becoming zero.
 * Measured on Strata 0.1.43 (2026-10-17): the prefill series held 6 nulls in its last 8 samples
 * while the engine was idle. A graph that drew those as 0 t/s would be reporting a throughput
 * measurement of zero where the truth is that nothing was running to measure.
 */
export interface PerfSeries {
  decode_tok_s: (number | null)[];
  prefill_tok_s: (number | null)[];
  gpu_util: (number | null)[];
  vram_used_gib: (number | null)[];
  gpu_temp_c: (number | null)[];
  gpu_power_w: (number | null)[];
  cpu_pct: (number | null)[];
  disk_read_mb_s: (number | null)[];
  ram_used_gib: (number | null)[];
  pcie_rx_mb_s: (number | null)[];
}

/**
 * The inference engine's instrument panel, copied onto the wire by the backend.
 *
 * The UI never calls the engine (ADR-001's split: the page talks only to the sidecar), so this
 * frame is the only way these numbers reach the screen — and the only source is the engine
 * itself. Maximus does not sample the GPU or the CPU:
 * the engine already does, about every 1.08 s into a 60-sample ring buffer (measured 2026-10-17),
 * and a second sampler would leave the panel holding two disagreeing readings of the same
 * hardware with nothing on screen saying which one a card came from.
 *
 * Units are in the field names because the engine's payload has none: it reports
 * `gpu_mem_used` as a bare byte count, and GiB/GB disagree by 7% at 24 GiB.
 */
/**
 * A group of numbers an instrument panel can hold. Grouped rather than per field because the
 * question the panel asks is not "is this field null" — it already handles a null — but "does
 * this engine measure GPUs at all", which is a property of the engine, not of one reading.
 */
export type MetricGroup = "rates" | "context" | "gpu" | "host" | "history";

export interface PerfStatus {
  reachable: boolean;
  /** Why there are no numbers, in the engine's or the transport's own words. */
  detail?: string;
  latency_ms?: number;
  model?: string;
  version?: string;
  gpu_name?: string;
  /** `generating` / `idle` as the engine spells it — what the other numbers describe. */
  engine_state?: string;
  phase?: string;
  queued?: number;
  generated?: number;
  max_tokens?: number;
  elapsed_s?: number;
  decode_tok_s?: number;
  prefill_tok_s?: number;
  /** The last finished request's rate. Separate so the panel can label it "last run". */
  last_decode_tok_s?: number;
  gpu_util?: number;
  gpu_temp_c?: number;
  gpu_power_w?: number;
  gpu_power_limit_w?: number;
  vram_used_gib?: number;
  vram_total_gib?: number;
  cpu_pct?: number;
  ram_used_gib?: number;
  ram_total_gib?: number;
  disk_read_mb_s?: number;
  disk_write_mb_s?: number;
  pcie_rx_mb_s?: number;
  context_used?: number;
  context_max?: number;
  history: PerfSeries;
  /**
   * Which of the groups this engine measures at all.
   *
   * Three states, and the difference is the whole point. Absent means the frame does not say —
   * the shape a backend older than this field sends — so the panel draws every card, as it always
   * did. An empty list is a claim: this engine measures none of them, which is what a cloud API
   * answers, and the panel then says that instead of printing a wall of em dashes. A list is the
   * honest subset, and a card it does not name is not drawn at all — a GPU temperature card for a
   * request that crossed the internet to a machine nobody can see would be a card about a thing
   * that does not exist.
   */
  capabilities?: MetricGroup[];
  /**
   * Who produced the numbers in this frame. `engine` is the case ADR-044 was written about: the
   * engine samples its own machine and the sidecar copies it. `maximus` means the only figures
   * available were taken from the request the sidecar itself made, and the panel has to label them
   * as that rather than let them read like engine telemetry.
   */
  measured_by?: "engine" | "maximus";
  /** Which provider answered, so the panel can name the engine it is describing. */
  provider?: string;
  /** The engine's sample period, measured by the backend. Absent means not yet compared. */
  sample_period_s?: number;
  window_s?: number;
}

export interface TurnStarted {
  role: "user" | "assistant";
  text: string;
  /**
   * Display names of the files attached to this message, in the order they were picked. Names and
   * not paths: the copy lives in the backend's own attachments directory, and a window that painted
   * that path would be showing the person a location they never typed and cannot open from here.
   * The path reaches the model, inside the turn's own text — see `docs/DECISIONS.md` ADR-066.
   */
  attachments?: string[];
  /**
   * Set on the turn a scheduled job started, and absent on a turn someone typed. The transcript
   * guard reads it: a job's prompt and its answer belong to the run log, not to the conversation
   * on screen, and painting them there would put a machine's schedule in the middle of what a
   * person was saying.
   */
  job_id?: string | null;
  /**
   * Set when the turn belongs to a conversation-queue worker (ADR-202). The stream is real —
   * it streams, it can raise an approval card — and it belongs to the queue rather than to
   * this transcript: the window routes its frames away from the conversation exactly like
   * `job_id` above, and the queue panel follows its row by this id.
   */
  queue_id?: string | null;
}

export interface StatusPhase {
  phase: Phase;
  elapsed_s?: number;
  tokens?: number;
}

export interface TokenDelta {
  text: string;
}

/**
 * One piece of the model's own reasoning, and the only frame on this wire that can carry it.
 * It arrives only while this window has asked with `thinking.show` (ADR-087), the backend never
 * buffers it for a reconnect, and it is never stored anywhere — the thinking block is on screen
 * while the turn streams and is gone once that conversation is reopened.
 */
export interface ThinkingDelta {
  text: string;
}

export interface TurnCompleted {
  finish_reason: FinishReason;
  prompt_tokens?: number;
  completion_tokens?: number;
  duration_s?: number;
  /**
   * Set when the backend closed the *tool loop* rather than the model finishing with it: the answer
   * that arrived was written from the results gathered up to that round, not from a finished job.
   * `stopped_at_rounds` is the round it closed at — for a ceiling, the ceiling itself. Absent when
   * the model stopped on its own, which is the ordinary case.
   */
  stopped_reason?: "tool_round_limit" | "tool_repeat_limit";
  stopped_at_rounds?: number;
  /**
   * The pictures this answer's own text points at, read off the disk by the backend and sent as
   * bytes — the same shape `ToolFinished.images` carries, for the same reason (ADR-099). A
   * `![alt](file:///…)` in model text is a claim about a file, and this page cannot check claims: it
   * is granted no file APIs and its CSP loads media from itself only. So the backend reads the file
   * where a path is something it can contain, and what arrives here is bytes with no location in
   * them. Absent or empty means the answer pointed at nothing.
   */
  images?: ToolImage[];
  /**
   * One sentence per reference that did not become a picture — outside the working directory, not a
   * type this page paints, a file that is not there. Printed, never swallowed: silence would read as
   * "there was no picture", which is the wrong answer when the model named a file it never wrote.
   */
  picture_problems?: string[];
}

export interface TurnCancelled {
  cancelled_by: "user" | "system" | "timeout";
  /**
   * The pictures the *partial* answer points at. On every terminal frame rather than only on a
   * completed one, because the backend re-derives them from the stored text whatever the row's state
   * — a chart that appeared after a restart but not while the turn streamed is a difference nobody
   * can explain. See `TurnCompleted`.
   */
  images?: ToolImage[];
  picture_problems?: string[];
}

export interface TurnFailed {
  code: string;
  message: string;
  retryable?: boolean;
  /** The same two as `TurnCompleted`, for the partial answer a failed turn keeps on screen. */
  images?: ToolImage[];
  picture_problems?: string[];
}

export interface TranscriptMessage {
  role: "user" | "assistant";
  text: string;
  state: "complete" | "cancelled" | "failed";
  turn_id?: string;
  model?: string;
  created_at: string;
  /**
   * The same names `turn.started` carries, so a window that reconnects paints the conversation it
   * had on screen — files included. Names only, and the app never asks for more: nothing here can
   * open a file, and the transcript is not a file browser (ADR-066).
   */
  attachments?: string[];
  /**
   * The pictures this row's text points at, read from the working directory on the day the row is
   * read. They are **re-derived from `text`** rather than stored beside it: the log's record is what
   * the model said, and a picture is a fact about the disk. A file deleted since the turn is then
   * reported in `picture_problems` instead of painted from a copy nobody made (ADR-099).
   *
   * Only an assistant row can carry them. A reference the person typed is their own text, shown
   * verbatim, and is never a request to open a file.
   */
  images?: ToolImage[];
  picture_problems?: string[];
}

/**
 * The stored conversation, sent once per connection right after `session.hello`. Like
 * hello, its `seq` is the bus cursor rather than a new event — it is connection state,
 * never replayed.
 */
/**
 * One call a stored turn made (ADR-111). The facts `tool.started` and `tool.finished` carry, folded
 * into one row because this is the record of something that already ended: there is no running state
 * to merge into, no `tool.parked` wait to attach, and no picture to open an answer box for.
 *
 * No `content`: what a call returned is what the model was fed, and it can quote a page, a file or a
 * command's output. The log's record of a conversation stays what the model *said*.
 *
 * No `images` either, and that is the sentence a reader would otherwise guess wrong. A picture a tool
 * produced is base64 for the window and nothing else (ADR-070), and the table behind this row takes
 * one entry per call. So a restart still loses a tool's screenshot **unless** the answer's own text
 * names the file it was written to — which is the path `TranscriptMessage.images` re-derives from disk
 * on every read. "The activity survives a restart" does not mean "every picture survives a restart".
 */
export interface TranscriptToolCall {
  /** The join key, for the reason ADR-074 chose it: a call belongs to a turn. */
  turn_id: string;
  tool: string;
  /** Empty means the name resolved to nothing at all — a refusal this record still keeps. */
  server?: string;
  effect: ToolEffect;
  /** The scrubbed rendering the approval card shows, never the arguments. */
  args_summary?: string;
  ok: boolean;
  duration_ms: number;
  error?: string;
  approval?: string;
  /** When the turn that made this call was **recorded**, which is not when the call ran. */
  created_at: string;
}

export interface ConversationTranscript {
  conversation_id: string;
  messages: TranscriptMessage[];
  /**
   * What the turns this frame paints did, oldest first (ADR-111). Connection state exactly like the
   * messages beside it: built per socket, never replayed, and a window that already has this
   * conversation on screen does not paint it again. Bounded at the store — the newest survive, so a
   * reconnect paints the activity it would have been watching.
   */
  tool_calls?: TranscriptToolCall[];
  truncated: boolean;
}

/**
 * A conversation was closed and the next one opened — what the "new conversation" button
 * answers with.
 *
 * A bus event rather than a per-socket frame like `conversation.transcript`, and never
 * replayed: every window has to see the transcript it is showing become history at the same
 * moment the store says it has, and a reconnect gets the new conversation from its own
 * transcript frame instead of a boundary from an hour ago.
 *
 * `closed_messages` is what the store held, not what this window was displaying — the transcript
 * frame is capped and a closed conversation may hold more rows than that. `conversation_id` is
 * absent when nothing started, and `problem` then says why: a turn in flight, or a build with no
 * store to close. Nothing here can delete anything.
 */
export interface ConversationStarted {
  conversation_id?: string;
  at: string;
  closed_conversation_id?: string;
  closed_messages: number;
  problem?: string;
  /**
   * True when the boundary was paid for: a turn was running, was stopped, and its exchange was
   * filed under the conversation being closed rather than the new one. The fact belongs to the
   * boundary — a banner that says "new conversation" without saying an answer was stopped with
   * it is describing half of what happened.
   */
  cancelled_turn: boolean;
}

/**
 * An older conversation became the one this process writes to, and its rows are on screen — what
 * the history panel's "open again" button answers with.
 *
 * The other half of `conversation.new`: that closes the current conversation and opens an empty
 * one, this one adopts a conversation already on disk. Nothing is written and nothing is deleted,
 * and the conversation that was on screen stays exactly where it was — it is a row in the same
 * list, and its own button opens it again.
 *
 * The rows ride on this frame because there is no command that asks for a transcript: a window
 * cannot go and fetch the conversation it has just been given. It is a bus event like the boundary,
 * never replayed, so every open window moves to the same conversation at the same moment and a
 * reconnect gets the current log from its own `conversation.transcript` instead.
 *
 * `conversation_id` is absent when nothing was adopted, and `problem` then says why: an id this
 * build never wrote, a conversation that is already the live one, or a build with no store.
 * `loaded_messages` may be more than `messages` carries — the transcript is capped, the same
 * difference `conversation.started` draws with `closed_messages`.
 */
export interface ConversationLoaded {
  conversation_id?: string;
  at: string;
  messages: TranscriptMessage[];
  /**
   * The loaded conversation's own activity, on the same terms and with the same bound as
   * `ConversationTranscript.tool_calls`. It rides here because no command asks for a transcript: a
   * window opening an older conversation gets its calls with it, or the thread on screen would be the
   * one thing whose history the window cannot show (ADR-111).
   */
  tool_calls?: TranscriptToolCall[];
  truncated: boolean;
  loaded_messages: number;
  problem?: string;
  /**
   * True when an answer was stopped to take the conversation from it: the running turn was
   * cancelled and waited for before the append target moved, so its exchange was filed under the
   * conversation that was left rather than the one being adopted.
   */
  cancelled_turn: boolean;
}

/**
 * One conversation in the history list.
 *
 * `snippet` is the first line of the first thing said in the conversation, which is how the list
 * tells its rows apart: `conversations.title` has never been written with anything but its default,
 * so a name column would be the word "Conversation" once per row.
 *
 * `episodes` is what the overnight pass has not consolidated from this conversation yet, and it is
 * on the row because deleting the conversation deletes those with it — the schema cascades them. A
 * list that hid the number would let a person throw away a conversation and notice the journal's
 * count move afterwards.
 */
export interface HistoryConversation {
  id: string;
  created_at: string;
  updated_at: string;
  messages: number;
  snippet: string;
  attachments: number;
  episodes: number;
  /** The conversation being typed into — the one row the panel must not offer to delete. */
  active: boolean;
}

/**
 * The conversation list, as one snapshot — the same shape every other panel paints from.
 *
 * A state frame, so the backend never buffers it and a reconnect is not shown a list from before a
 * delete another window made. It is also the one snapshot *not* carried in `session.hello`: the list
 * grows for the life of the machine, so it is asked for when the drawer opens rather than handed to
 * every connection.
 *
 * `notice` carries what the last delete or export *did*, in one sentence printed over the list. It
 * rides on the surface rather than in an acknowledgement of its own because the two have to agree —
 * a separate frame can arrive for a list the panel no longer shows. `problem` is where a half-result
 * goes: rows gone and a file left behind, or an export that could not be written.
 */
export interface HistorySurface {
  conversations: HistoryConversation[];
  total: number;
  limit: number;
  offset: number;
  /** Where exports land, named so the person can find the file. Empty means no exports directory. */
  exports_dir: string;
  notice: string;
  problem: string;
}

/**
 * The page the history panel asks for when it has no page yet — the backend's own default on
 * `HistoryListCommand.limit`. Pinned from the backend (`tests/test_events.py`), because the number
 * printed on the "show N more" button has to be the number the command will answer.
 */
export const HISTORY_PAGE = 50;

/**
 * The widest page a `history.list` command may ask for: the backend's `le=500` on the same field.
 * A command outside that range fails validation at the boundary and is dropped without any answer,
 * so a panel that asked for 501 would be looking at a button that does nothing.
 */
export const HISTORY_LIMIT_MAX = 500;

/**
 * One act on one session grant (ADR-194). The grant itself lives only in the backend's
 * memory; this is the record that the act happened, and when.
 */
export interface SecurityGrantEvent {
  id: number;
  event: "granted" | "revoked";
  /** The qualified name the ledger keys its grant under, as the ledger wrote it. */
  tool: string;
  effect: ToolEffect;
  created_at: string;
}

/**
 * One settled call a person was ASKED about — a card was drawn for it: allowed,
 * allowed-for-session, denied, and expired. Ungated calls never appear here.
 * `args_summary` is v10's write-time scrub: a rendering, never the arguments.
 */
export interface SecurityGatedCall {
  id: number;
  conversation_id: string;
  turn_id: string;
  tool: string;
  server: string;
  effect: ToolEffect;
  args_summary: string;
  ok: boolean;
  /** The gate's answer in the column's own words: `allow`, `deny`, `expired`, `session`. */
  approval: string;
  error: string;
  created_at: string;
}

/**
 * One call the repeat guard refused BEFORE it ran (ADR-200). There is no `server`, no
 * effect and no `ok`: the refused call never resolved against anything, and the refusal is
 * the whole fact the row carries. `args_summary` is v10's scrub all the way through — the
 * guard rendered it with the same renderer the approval cards use. `repeats` is the count
 * it refused at: the Nth identical request in this conversation.
 */
export interface SecurityRepeatStop {
  id: number;
  conversation_id: string;
  turn_id: string;
  tool: string;
  args_summary: string;
  repeats: number;
  created_at: string;
}

/**
 * The journal and the gated calls, as one snapshot (ADR-194). Asked for when the drawer
 * opens, like the history list: not in `session.hello`, and never replayed — a replayed
 * security surface would paint a grant another window has since revoked, and for this panel
 * the stale picture is not staleness, it is the failure mode.
 *
 * All three lists share one window: `since` is the horizon the read was taken at, from
 * `[permissions].journal_days`, printed by the panel as its own scope sentence. The window
 * hides nothing on disk — it is a read bound — and all three totals respect it.
 */
export interface SecuritySurface {
  events: SecurityGrantEvent[];
  events_total: number;
  calls: SecurityGatedCall[];
  calls_total: number;
  /** The repeat guard's refusals (ADR-200), same window and paging bound as the other two. */
  repeats: SecurityRepeatStop[];
  repeats_total: number;
  limit: number;
  offset: number;
  /** The horizon this frame was read from. Empty when there is no journal to read. */
  since: string;
  problem: string;
}

/**
 * The page the security panel asks for when it has no page yet — the backend's own default
 * on `SecurityListCommand.limit`. Pinned from the backend (`tests/test_events.py`).
 */
export const SECURITY_PAGE = 50;

/**
 * The widest page a `security.list` command may ask for: the backend's `le=500` on the same
 * field. One paging law on this socket, not two — this is history's number in a new drawer.
 */
export const SECURITY_LIMIT_MAX = 500;

/**
 * What a settings patch actually did. `persisted` is a field rather than an assumption: a
 * value that is live in this process but could not be written to disk is a different
 * outcome, and the panel has to say which one it is showing.
 */
export interface SettingsUpdated {
  changed: Record<string, unknown>;
  persisted: boolean;
  /**
   * Which credential paths this patch left set. Their values are not in `changed` — the path is,
   * with an empty value — because a key written back into the page that typed it is a key any
   * script in that page can read. This list is what lets the row flip to "set" without the page
   * ever holding the thing.
   */
  secrets?: string[];
  /**
   * Which restart-required paths this patch staged for the next launch (ADR-051), kept apart from
   * `changed` for the reason the settings service keeps them apart: one is a value this process is
   * using now, the other is a value the next launch will use. Handed over in one dict, the panel
   * would put "saved" under a row that is still running with the old value — the exact
   * misunderstanding the greyed-out row used to cause.
   */
  staged?: Record<string, unknown>;
  /** The staged paths whose value is a credential and therefore not in `staged`. */
  staged_secrets?: string[];
  /**
   * Every value waiting for a restart after this patch — not just the ones this patch added
   * (ADR-051). A withdrawal is why the whole set travels: putting a row back to what the process
   * already runs with stages nothing and changes nothing, so a delta would report an empty frame to
   * a window that still has a staged row to clear and a restart offer to withdraw. State travels as
   * a surface in this protocol; this is state.
   */
  pending?: Record<string, unknown>;
  /** The pending paths whose value is a credential and therefore not in `pending`. */
  pending_secrets?: string[];
  /**
   * The paths this patch touched, described again by the process that changed them.
   *
   * A value is not the whole of a row. Folding `changed` into the description a window already
   * holds keeps every other field of that description, and for a row whose stored value is a
   * placeholder the fields that move with the value are precisely the ones a map of values cannot
   * carry: what the process really uses, and the patch that would put the built-in back. Measured
   * 2026-11-01 without this field — clearing the system prompt reached the file and the process
   * while the panel went on showing the 505 characters that had just been removed, because the row
   * it drew still carried the `effective` from before the patch.
   *
   * Absent from an older backend, where the fold is the old one and a placeholder row keeps the
   * description it arrived with.
   */
  rows?: SettingDescription[];
}

/** A patch that changed nothing, and why. The backend refuses rather than half-applies. */
export interface SettingsRejected {
  reason: string;
  fields: string[];
}

/**
 * The sidecar is about to exit so the shell can relaunch it with what was staged (ADR-051).
 *
 * Published before the shutdown starts, so the window can say "restarting" rather than "connection
 * lost" — from the page's side those two look identical, and one of them is a thing the person
 * asked for. Not a state frame: a frame that outlives the process it describes would tell a later
 * window that a restart is still in progress.
 */
export interface SettingsRestarting {
  paths: string[];
}

/**
 * A change of microphone state, published as it happens.
 *
 * This is state, not history: the backend does not replay it, so a page opened an hour
 * later is not told the assistant was mid-sentence. `detail` carries the code and the host's
 * own words when `state` is `error`, which is the difference between "the microphone is
 * broken" and "no device named Microhone (USB 2.0 Camera)".
 */
export interface VoiceStateUpdated {
  state: VoiceState;
  device?: string;
  language?: string;
  detail?: string;
}

/**
 * What the recogniser heard, with its own confidence attached.
 *
 * The score is not reassuring — synthesised speech replayed through this machine's
 * recogniser measured 0.54 to 0.69 — so the UI shows it rather than rendering the text as
 * certain. An absent score means the host never gave one; `truncated: false` is a definite
 * answer, not a missing one.
 */
export interface VoiceTranscript {
  text: string;
  /**
   * The engine's own number, on the engine's own scale. System.Speech reports a lattice score
   * (measured 0.54-0.69 for synthesised speech here); Whisper reports `exp(avg_logprob)`, a
   * geometric-mean token probability. They are not comparable, which is why `engine` travels
   * with it rather than the panel assuming one scale.
   */
  confidence?: number;
  language?: string;
  latency_ms?: number;
  truncated: boolean;
  /** Which engine produced this utterance. Absent means the build did not say. */
  engine?: string;
}

/**
 * The microphone changed hands: the wake word opened an exchange, or the stop phrase, a
 * timeout or a settings change closed one (ADR-048).
 *
 * A moment, not a surface — it is not replayed, the way `voice.state` is not. The standing
 * answer to "is it armed right now" is `armed` on `voice.status`, which a reconnecting window
 * reads from `session.hello`.
 *
 * `reason` is the sentence the backend chose, not a code, because the two ways an exchange ends
 * are different diagnoses: one means the stop phrase was wrong and the other means the timeout
 * was. `heard` is what the recogniser wrote and `phrase` is what the configuration asked for,
 * kept apart so a person can see the difference between what they said and what was heard.
 */
export interface VoiceWake {
  armed: boolean;
  reason: string;
  phrase?: string;
  heard?: string;
  /**
   * The request that came in the same breath as the phrase — "maximus allume la lumière" wakes on
   * the name and runs the rest, and "allume la lumière merci maximus" runs the head and closes on
   * the tail. Absent means the whole utterance was the phrase.
   */
  command?: string;
}

/**
 * The help was handed to the operating system, and what it was handed.
 *
 * "Handed" and not "opened": the backend asks the OS to open a file with whatever it has associated
 * with HTML, and it can confirm the request was accepted — not that a window appeared. A panel that
 * promised the second would be reporting something nothing on this machine observed.
 *
 * `path` is the file, on this machine. It is not a secret (the person could open that same file from
 * the file manager) and it is on the wire so a second window or a support session can tell *which*
 * build's help is being read: a packaged build's help lives inside the package, a development one's
 * lives in the repository.
 */
export interface HelpOpened {
  path: string;
}

/**
 * The help could not be handed over, and why.
 *
 * Sent instead of the button going quiet. The two real cases need different sentences — a build that
 * ships no help directory is a broken package, an OS with nothing associated with `.html` is a
 * machine problem — and neither is something the person can diagnose from a click that appeared to
 * do nothing.
 */
export interface HelpRefused {
  reason: string;
}

/**
 * One manifest this build found, and the version it declares (ADR-071).
 *
 * Four files declare a version, and the panel shows all four. They are edited by different hands —
 * a Python dependency bump, an `npm install`, a Tauri config, a cargo manifest — and the day they
 * disagree, one number on the screen would be a guess about which half of the build was rebuilt.
 * `version` empty with `problem` set is the panel naming the file it could not read, which in a
 * packaged build is normal: a bundle carries no `pyproject.toml`.
 */
export interface AboutManifest {
  name: string;
  path: string;
  version: string;
  problem: string;
}

/**
 * Where this build came from, and the only date it can honestly name (ADR-071).
 *
 * The date means something different per `origin`, which is why the panel labels it per `origin`
 * too: `build-info` is a stamp written when the bundle was made, so `built_at` is a release date;
 * `git` is a live read of a checkout, so `commit_date` is the newest commit's and there is no build
 * date; `none` is a build that cannot say, and `reason` carries what it looked for. A panel that
 * printed a file's modification time as "built on" would be reporting when a folder was copied.
 *
 * `dirty` is the honesty check on the whole panel: a window showing a commit hash while holding
 * uncommitted changes is describing a build that does not exist.
 */
export interface AboutSource {
  origin: "build-info" | "git" | "none";
  commit: string;
  commit_date: string;
  built_at: string;
  /** How many commits the tree holds. 0 means the route could not count, not that there are none. */
  commits: number;
  dirty: boolean;
  reason: string;
}

/**
 * One component outside the permissive licence set, and what has to be done about it (ADR-071).
 *
 * Not the whole component list: the report names 400-plus crates, and a panel that scrolled through
 * all of them would bury the handful that carry an obligation. `AboutLicences.counts` says how many
 * there are; these rows are the ones a person has to read.
 */
export interface AboutLicenceRow {
  name: string;
  version: string;
  /** Which part of the build carries it: `python`, `node` or `rust`. */
  kind: string;
  licence: string;
  /** Why it is here — what pulls it in. From the report's own notes, and empty when it has none. */
  note: string;
}

/**
 * The licence report this build carries, read from its machine-readable block (ADR-071).
 *
 * Not re-derived when the panel opens: the walk behind those numbers covers a virtual environment
 * and 400-plus crates, a packaged build has no environment to walk, and what a person should see is
 * the measurement taken when the build was assembled. `generated_at` is on the wire for that
 * comparison — it is how the panel can say "this list is from the build" or "this list is older
 * than the build".
 */
export interface AboutLicences {
  path: string;
  generated_at: string;
  /** permissive / review / unread / first-party, plus one entry per part of the build. */
  counts: Record<string, number>;
  review: AboutLicenceRow[];
  /**
   * Why the unread ones are unread, as the report says it: reason → how many.
   *
   * Carried because a bare "164 could not be read" reads as "164 components are a legal problem",
   * which is not what it means. Empty is a real answer too — a bundle's report counts its unread
   * rows without naming reasons — and the panel then says it named none rather than inventing one.
   */
  unread_reasons: Record<string, number>;
  problem: string;
}

/** One group of the people, agents and models this build is the work of (ADR-071). */
export interface AboutCredit {
  group: "people" | "agents" | "models" | string;
  who: string;
  what: string;
}

/**
 * Everything the About panel paints, in one frame (ADR-071).
 *
 * Asked for as the panel opens rather than carried in `session.hello`: nothing else in the window
 * paints from it, so there is no stale state a late window would need. `version` is the one number
 * that is certain even when every manifest is unreadable, and `started_at` is the only date a
 * development run can state without a qualifier.
 */
export interface AboutState {
  version: string;
  started_at: string;
  manifests: AboutManifest[];
  source: AboutSource;
  licences: AboutLicences;
  credits: AboutCredit[];
}

/**
 * The licence report was handed to the operating system, or could not be (ADR-071).
 *
 * `handed` and not `opened`, for the reason `HelpOpened` says the same: the backend can confirm the
 * request was accepted, not that a window appeared — and this is a markdown file, so what opens it
 * is whatever the person has associated with that extension.
 */
export interface AboutReport {
  handed: boolean;
  detail: string;
}

/**
 * A command this backend refused, or faulted on, rather than dropping on the floor (ADR-079).
 *
 * Every other failure in this contract has a frame of its own — `turn.failed`, `settings.rejected`,
 * `mcp.rejected`, `skills.rejected` — and a control that gets one of those says what happened. A
 * frame that never parsed, or a handler that raised something nobody predicted, had no frame, so the
 * person pressed a button and the window stayed exactly as it was. Silence is the one outcome a
 * control must not be able to produce: it reads as "the click did not land" and the person clicks
 * again.
 *
 * `reason` is a sentence for a person, not a traceback — the details go to the backend log. It is
 * deliberately not a code: nothing branches on this, it is only ever shown.
 */
export interface CommandFailed {
  /** The `type` of the command that was refused, or `<frame>` when no command could be read. */
  command: string;
  reason: string;
}

// ------------------------------------------------------------------- documents (ADR-162)

/** One standing root, and what the store currently says about the files under it. The
 *  per-root numbers ride because they are where a person decides which corpus to look at. */
export interface DocumentsSourceSummary {
  root: string;
  added_at: string;
  indexed: number;
  failed: number;
  skipped: number;
  chunks: number;
}

/** What the last walk this process ran did, in the report's own numbers. Not a journal: the
 *  per-file truth lives in the store and comes back through `documents.files`. */
export interface DocumentsRunSummary {
  root: string;
  seen: number;
  unchanged: number;
  indexed: number;
  chunks: number;
  skipped: number;
  retired: number;
  failures: number;
  /** The person pressed Stop and the walk came to a file boundary. An outcome, not a failure. */
  stopped: boolean;
  /** The sentence if the run could not start at all (database down, weights unloadable). */
  fatal: string;
  finished_at: string;
}

/** The Documents panel's whole paint, snapshot-shaped, like every other panel's. */
export interface DocumentsSurface {
  sources: DocumentsSourceSummary[];
  /** The root a walk is running for right now, or "". One walk at a time is the decision;
   *  this field is what makes it visible instead of merely enforced. */
  running_root: string;
  /** Stop was asked and the walk has not reached the file boundary yet. The honest worst-case
   *  wait is the extractor's 120 s wall — ADR-161 measured it on a real 27 MB PDF. */
  stopping: boolean;
  enabled: boolean;
  extra_present: boolean;
  /** The collection the walks write to — named, so a question about "this collection" has an
   *  answer. */
  collection: string;
  /** What the collection itself reported, read at the end of the last walk or at the panel's
   *  first open. Null (or absent — `session.hello` drops null keys) means nobody has counted
   *  since this process started, which is a different sentence from 0. */
  points_count?: number | null;
  /** What `availability()` last answered, verbatim. Empty means nobody has asked yet. */
  database: string;
  last_run?: DocumentsRunSummary | null;
  /** The last refusal this process gave, carried to be printed unchanged. */
  problem?: string | null;
  // ---- the night clock (ADR-165). These six arrive through the scheduler's augment hook,
  // which the composition root installs on the one service that publishes this frame — the
  // clock never publishes, so there is still exactly one `documents.state` author and these
  // fields travel on every state frame and on the hello snapshot with it.
  /** `[documents].schedule` — "HH:MM" or "" for no automatic walk. The hour as the config
   *  holds it, which is not the same fact as whether the clock is armed (`schedule_enabled`)
   *  nor as when it will next fire (`next_run_at`). */
  schedule: string;
  /** `[documents].enabled` — the restart-required master switch for the night clock. Off with
   *  an hour set is that hour set and never arriving. */
  schedule_enabled: boolean;
  /** Whether a fire that comes due while the assistant is busy defers (two-minute retries)
   *  instead of walking. The hour waits; it is not skipped. */
  idle_only: boolean;
  /** Whether the most recent missed hour is made up once at the next launch — read at
   *  startup, so changing it changes the next launch and not tonight. */
  catch_up: boolean;
  /** The clock's own next planned instant, ISO with its UTC offset — computed by the same
   *  conversion that decides the fire, not derived from the hour by this page. Null (or
   *  absent on hello, which drops nulls) means no fire is planned, and the panel must not
   *  paint a time for it. */
  next_run_at?: string | null;
  /** The run ledger's last night-fire start stamp — the answer to "did it run last night",
   *  which the in-process `last_run` summary does not answer (a press walks too). Null means
   *  the ledger holds no fire. */
  last_run_at?: string | null;
}

/** One file's verdict, in the store's words. */
export interface DocumentsFileRow {
  path: string;
  status: "indexed" | "failed" | "skipped";
  chunks: number;
  /** The backend's own sentence for this file — refusal, ceiling, owner-file — the text the
   *  panel prints, and the reason the row exists rather than a count. */
  error: string;
  size: number;
  indexed_at: string;
}

/** One root's file rows — the answer to one request, paged like history's list. Never
 *  replayed: a stale page replayed over a live panel is the stale-delta failure in list form. */
export interface DocumentsFiles {
  /** The folder this page belongs to — or `""` for a cross-corpus page (ADR-167's search; a
   *  per-file press still rides back its own root's page). The heading reads `root` + `query`
   *  to say *what this list is*. */
  root: string;
  files: DocumentsFileRow[];
  /** The 500-row cap's other half: "these are the first 500 of them", said rather than kept
   *  silent. */
  truncated: boolean;
  counts: Record<string, number>;
  /** The search that produced this page, echoed verbatim (ADR-167); "" for a per-root page. */
  query?: string;
}

/** One cosine edge between two plotted files (ADR-170): who is near whom, and how near. `sim`
 *  is the file-level cosine the backend actually measured — draw what it says, decorate nothing
 *  beyond it. */
export interface DocumentsMapLink {
  path: string;
  sim: number;
}

/** One indexed FILE on the corpus map — a file, not a chunk: the backend aggregates a path's
 *  chunk vectors into one position. The coordinates are an honest projection of where the
 *  vectors sit and never "the meaning"; since ADR-180 the default projection is the
 *  clustering's galaxy layout rather than unit-ball PCA output, which is exactly why the
 *  frame names which projection DREW. `distance` (ADR-176) is the semantic distance the
 *  scene used to be coloured by — `1 − cosine` against the search query while a ranking ran,
 *  against the centroid of the drawn units otherwise. Since ADR-180's ruling ("cluster color
 *  and not the cosine distance") it rides the frame, the tooltip prints it, and NO colour
 *  reads it; it stays on the wire because the person may still re-colour by it later, and
 *  because a number the frame measured is honest to keep. It arrives computed: the
 *  feasibility probe measured |r| = 0.257 between a node's drawn radius and its true
 *  distance, so deriving it from the coordinates would read the projection's accident as
 *  the meaning. */
export interface DocumentsMapNode {
  path: string;
  root: string;
  x: number;
  y: number;
  z: number;
  chunks: number;
  size: number;
  status: "indexed" | "failed" | "skipped";
  distance: number;
  /**
   * Which community (galaxy) this file's vector fell into — ADR-180. Required like `distance`,
   * never defaulted: a star is either in a community or is the noise, and a missing id would
   * paint a field star as if it belonged somewhere. The ids are the backend's HDBSCAN partition
   * renumbered by community SIZE (0 is the biggest), stable for the whole corpus, so the same id
   * means the same galaxy whether the cap, the floor or a search moved — `-1` is the noise: a
   * file the partition found semantic-free, drawn as a grey field star.
   */
  community: number;
  neighbours: DocumentsMapLink[];
}

/** The projections the map may draw — spelling-for-spelling `events.MapLayout` and
 *  `rag/map.py`'s `LAYOUTS`, the four joined by a pin at the backend tier
 *  (`test_the_layouts_the_wire_names_are_the_layouts_the_map_math_draws`). The dropdown offers
 *  exactly this set; the frame echoes back which one ACTUALLY drew (ADR-174). ADR-180 added
 *  `galaxies` — communities placed as galaxy clusters over UMAP coordinates — and made it the
 *  ask's DEFAULT, so an untouched dropdown draws the sky; when no partition could run the frame
 *  honestly echoes `"pca"`, the same fallback law as t-SNE and UMAP. */
export type MapLayout = "pca" | "tsne" | "umap" | "galaxies";

/** The corpus as geometry, answering one `documents.map` ask (ADR-170). Page-shaped like
 *  `DocumentsFiles` and for the same stated reason: never replayed — a map of a collection that
 *  moved, drawn hours later, is the stale-delta failure in sky form. `points` is the scroll's
 *  own count beside the node list (the receipt beside the claim), and `truncated` is the node
 *  cap said out loud rather than a favourite subset drawn quietly.
 *
 * ADR-174's receipts: `layout` names the projection that DREW these coordinates (usually the
 * ask; honestly `"pca"` when a cloud too small for t-SNE/UMAP neighbourhoods fell back), and
 * the panel compares it against what the dropdown holds and says so rather than trusting the
 * ask. `searched` repeats the keywords this map was ranked by ("" = the unfiltered corpus),
 * and `search_files`/`search_best` ride only while a search ran — the ranking's own count and
 * best cosine, claim beside number, no score floor, the person judges.
 *
 * ADR-178's pair, same absence-not-null law: `min_cosine` echoes the person-typed cosine
 * floor that ACTUALLY applied (absent = none ran — typed-but-not-applied never echoes), and
 * `search_kept` counts the ranked files that cleared it BEFORE the cap cut the tail — the
 * floor's receipt beside `truncated`'s cap receipt, so the bottom line can print both cuts
 * and the plotted count can honestly answer the filter.
 *
 * ADR-180's pair, same absence-not-null law: `community_count` and `noise_count` describe the
 * PARTITION over the whole plottable corpus — how many galaxies HDBSCAN found, and how many
 * files it left as noise — not the drawn subset, so a cap or a floor cannot fake a smaller sky.
 * `0` is a covered statement (the partition ran and found every file semantic-free: one grey
 * field, zero galaxies); absent means the partition never ran at all — too few files, or a
 * refused clustering — which is a shrug, not a zero. */
export interface DocumentsMap {
  nodes: DocumentsMapNode[];
  points: number;
  truncated: boolean;
  layout: MapLayout;
  searched: string;
  search_files?: number;
  search_best?: number;
  min_cosine?: number;
  search_kept?: number;
  community_count?: number;
  noise_count?: number;
}

/**
 * The one answer to a `documents.pick_folder` press (ADR-172): the folder the person chose in the
 * sidecar-opened native dialog, and the backend's own sentence about what that choice **does not
 * yet do**. The pick is inert — nothing writes until the person's own `add this folder` press,
 * which rides `documents.add_source` unchanged — and `root: ""` means the dialog was closed without
 * choosing: answered with a plain sentence, not a refusal, because closing a dialog is what closing
 * one means. Never seeded, never replayed like the map page above: a window that reconnects has no
 * dialog of its own to attach a remembered path to.
 */
export interface DocumentsPicked {
  root: string;
  sentence: string;
}

/**
 * The one answer to a `pictures.save` press (ADR-191): the file the person named in the sidecar's own
 * "save as" dialog, how many bytes actually landed there, and the backend's own sentence about it.
 * The webview cannot write a file itself — zero Tauri permissions, and a Chromium download is a bar
 * along the bottom of the window, not the classic name-and-place dialog this press asked for — so the
 * sidecar raises the dialog and writes the one file, at the place the person's own hand chose. The
 * bytes are the page's copy handed back; the backend re-sniffs them and refuses anything that is not a
 * picture it paints, before any dialog opens. `path: ""` means the dialog was closed without choosing:
 * an answer, not a failure, exactly like the pick frame above. Never seeded, never replayed. The three
 * faults this press can meet — no dialog in the build, bytes that sniff as no picture, an OS that
 * refuses the write — arrive as `command.failed` instead, because a fault of the attempt and a choice
 * of the person must not share a frame.
 */
export interface PictureSaved {
  path: string;
  size_bytes: number;
  sentence: string;
}

/** One boundary crossed in a walk that takes minutes to tens of minutes — the `dream.progress`
 *  shape at per-file granularity, never replayed, because a corpus walk is hundreds of frames
 *  and the replay buffer has other things to hold. */
export interface DocumentsProgress {
  root: string;
  status: "started" | "file" | "stopping" | "stopped" | "finished" | "failed";
  /** The file just finished, for `status="file"` — enough to show what the walk is on. */
  path: string;
  seen: number;
  indexed: number;
  unchanged: number;
  skipped: number;
  chunks: number;
  failures: number;
  /** One sentence when there is a sentence: the fatal line, or the refusal that stopped a start. */
  detail: string;
}

export interface EventPayloads {
  "session.hello": SessionHello;
  "session.gap": SessionGap;
  "conversation.transcript": ConversationTranscript;
  "conversation.started": ConversationStarted;
  "conversation.loaded": ConversationLoaded;
  "history.state": HistorySurface;
  // The security journal's two halves on one ask (ADR-194), painted on request.
  "security.state": SecuritySurface;
  "health.updated": HealthUpdated;
  "llm.tested": LlmTested;
  // The settings panel's second probe (ADR-196), answered once and never replayed.
  "rag.tested": RagTested;
  "perf.status": PerfStatus;
  "turn.started": TurnStarted;
  "status.phase": StatusPhase;
  "token.delta": TokenDelta;
  "thinking.delta": ThinkingDelta;
  "turn.completed": TurnCompleted;
  "turn.cancelled": TurnCancelled;
  "turn.failed": TurnFailed;
  "settings.updated": SettingsUpdated;
  "settings.rejected": SettingsRejected;
  "settings.restarting": SettingsRestarting;
  "help.opened": HelpOpened;
  "help.refused": HelpRefused;
  "about.state": AboutState;
  "about.report": AboutReport;
  "documents.state": DocumentsSurface;
  "documents.files": DocumentsFiles;
  "documents.map": DocumentsMap;
  "documents.pick_folder": DocumentsPicked;
  "documents.progress": DocumentsProgress;
  "pictures.save": PictureSaved;
  "command.failed": CommandFailed;
  "voice.state": VoiceStateUpdated;
  "voice.status": VoiceStatus;
  "voice.wake": VoiceWake;
  "voice.transcript": VoiceTranscript;
  "shell.status": ShellStatus;
  "browser.status": BrowserStatus;
  "tools.surface": ToolSurface;
  "mcp.servers": McpSurface;
  "mcp.rejected": McpRejected;
  "mcp.catalog": McpCatalog;
  "mcp.update": McpUpdate;
  "tool.started": ToolStarted;
  "tool.parked": ToolParked;
  "tool.finished": ToolFinished;
  "approval.requested": ApprovalRequested;
  "approval.decided": ApprovalDecided;
  "approvals.state": ApprovalSurface;
  "memory.state": MemorySurface;
  "dream.state": DreamSurface;
  "dream.progress": DreamProgress;
  "dream.report": DreamReport;
  "jobs.state": JobSurface;
  "queue.state": QueueSurface;
  "queue.notice": QueueNotice;
  "skills.state": SkillsSurface;
  "skills.proposal": SkillProposal;
  "skills.rejected": SkillsRejected;
  "skills.search": SkillsSearch;
}

export type EventType = keyof EventPayloads;

export interface Envelope<T extends EventType = EventType> {
  v: number;
  seq: number;
  ts: string;
  type: T;
  turn_id?: string;
  request_id?: string;
  payload: EventPayloads[T];
}

export type Event = { [K in EventType]: Envelope<K> }[EventType];

export const EVENT_TYPES = Object.keys({
  "session.hello": 1,
  "session.gap": 1,
  "conversation.transcript": 1,
  "conversation.started": 1,
  "conversation.loaded": 1,
  "history.state": 1,
  "security.state": 1,
  "health.updated": 1,
  "llm.tested": 1,
  "rag.tested": 1,
  "perf.status": 1,
  "turn.started": 1,
  "status.phase": 1,
  "token.delta": 1,
  "thinking.delta": 1,
  "turn.completed": 1,
  "turn.cancelled": 1,
  "turn.failed": 1,
  "settings.updated": 1,
  "settings.rejected": 1,
  "settings.restarting": 1,
  "help.opened": 1,
  "help.refused": 1,
  "about.state": 1,
  "about.report": 1,
  "documents.state": 1,
  "documents.files": 1,
  "documents.map": 1,
  "documents.pick_folder": 1,
  "documents.progress": 1,
  "pictures.save": 1,
  "command.failed": 1,
  "voice.state": 1,
  "voice.status": 1,
  "voice.wake": 1,
  "voice.transcript": 1,
  "shell.status": 1,
  "browser.status": 1,
  "tools.surface": 1,
  "mcp.servers": 1,
  "mcp.rejected": 1,
  "mcp.catalog": 1,
  "mcp.update": 1,
  "tool.started": 1,
  "tool.parked": 1,
  "tool.finished": 1,
  "approval.requested": 1,
  "approval.decided": 1,
  "approvals.state": 1,
  "memory.state": 1,
  "dream.state": 1,
  "dream.progress": 1,
  "dream.report": 1,
  "jobs.state": 1,
  "queue.state": 1,
  "queue.notice": 1,
  "skills.state": 1,
  "skills.proposal": 1,
  "skills.rejected": 1,
  "skills.search": 1,
} satisfies Record<EventType, 1>) as EventType[];

export type Command =
  /**
   * `attachments` holds the ids `POST /api/attachments` answered with — nothing else about the
   * file. Not names (the backend already has those, and a name it is told could disagree with the
   * one it stored), not paths (it chose them), not contents (nothing here reads them). An id the
   * backend cannot find in *this* conversation fails the turn out loud rather than sending a
   * message whose file quietly vanished (ADR-066).
   */
  | { type: "turn.submit"; text: string; client_turn_id?: string; attachments?: string[] }
  | { type: "turn.cancel"; turn_id: string; reason?: "user" | "system" | "timeout" }
  /**
   * Ask the backend to start (or stop) streaming the model's own reasoning (ADR-087). A command
   * and not a setting on purpose: it opens a channel that carries private traces, so it has to be
   * something this window did. The backend starts closed, and a turn already streaming shows its
   * reasoning only from here onward — there is no buffer of earlier deltas to hand over.
   */
  | { type: "thinking.show"; shown: boolean }
  | { type: "health.refresh" }
  /**
   * Probe the inference endpoint now, and take the answer in a `llm.tested` frame that names what
   * was reached (ADR-076). No fields, and deliberately no URL, model or key to send: the probe can
   * only ever describe what this process is already configured with, so a panel cannot aim it at a
   * server the person never saved.
   */
  | { type: "llm.test" }
  /**
   * Probe the vector database's configured address now, and take the answer in a `rag.tested`
   * frame that names what was reached (ADR-196). ADR-076's law restated at the second door: no
   * fields, and deliberately no host, port, collection or key — the only address ever dialed is
   * the one in `[rag]`, and the frame spells it back.
   */
  | { type: "rag.test" }
  /**
   * Close the conversation this process is writing to and open the next one. The closed half
   * stays on disk — it is what the consolidation pass reads — and the answer is a
   * `conversation.started` frame carrying what was closed, or a `problem` saying why nothing
   * was. There is deliberately no field here that could ask for the old conversation to be
   * deleted, and no `title`: nothing in this build reads `conversations.title`.
   */
  | { type: "conversation.new" }
  /**
   * Ask for the history panel's paint. Paged rather than whole, because the list never shrinks: a
   * year of desktop use is a few hundred rows, and a frame carrying every one of them on every open
   * is a frame the panel cannot show. `total` comes back on the surface so the panel can say how
   * many it has not shown.
   */
  | { type: "history.list"; limit?: number; offset?: number }
  /**
   * Throw one *older* conversation away for good.
   *
   * The destructive command on this socket, and the one the append-only log already accounts for:
   * every table that points at `conversations` carries `ON DELETE CASCADE` from the first migration.
   * What goes with it — the messages, the attached-file copies under the data dir, and any episode
   * the overnight pass has not consolidated — comes back on the surface rather than being left to
   * be discovered. The conversation being typed into is refused by the backend, not hidden by the
   * page.
   *
   * There is no undo, so the panel asks twice before it sends this, naming how many messages it is
   * about to remove. `limit`/`offset` are the page being looked at, echoed back on the repaint so a
   * delete on the third page does not land the person on page one.
   */
  | {
      type: "history.delete";
      conversation_id: string;
      limit?: number;
      offset?: number;
    }
  /**
   * Write one conversation out as a markdown file, into a directory this build chose.
   *
   * No path on the wire, for the reason the attachment upload has no path either: a name that
   * arrives over a socket is a string, and the filesystem has no parameter binding. The backend
   * builds the filename from the conversation's own date and id and reports where it put it, in the
   * `notice` of the surface that answers.
   */
  | {
      type: "history.export";
      conversation_id: string;
      limit?: number;
      offset?: number;
    }
  /**
   * Make an older conversation the one being typed into, and paint its rows in the window.
   *
   * The mirror of `conversation.new`, and the reason both exist: the person chooses which thread
   * the next answer belongs to. Nothing is written and nothing is deleted — the conversation that
   * was on screen keeps its rows and stays in the list, and its own button opens it again.
   *
   * A running turn is stopped before the append target moves, because the backend files an
   * exchange under whatever conversation is current when the turn *finishes*; the answer arrives
   * with `cancelled_turn` set rather than being left to be inferred. The refusals are checked
   * before that stop, so a conversation this build never wrote, or the one already live, costs an
   * answer nothing.
   *
   * `limit`/`offset` are the page the panel is looking at, echoed back on the repaint so adopting a
   * conversation from the third page does not land the person on page one.
   */
  | {
      type: "history.load";
      conversation_id: string;
      limit?: number;
      offset?: number;
    }
  /**
   * Ask for the security panel's paint (ADR-194): the grant journal and the gated calls,
   * one page of the same width for both — the person's ask is ONE question. Deliberately
   * no window field: the 30 days is the setting `[permissions].journal_days`, not something
   * a page widens for itself, and the backend applies it at read time and answers with the
   * horizon it used (`since`).
   */
  | { type: "security.list"; limit?: number; offset?: number }
  /** A nested patch mirroring the config sections, e.g. `{ llm: { max_tokens: 4096 } }`. */
  | { type: "settings.update"; patch: Record<string, unknown> }
  /**
   * Relaunch the sidecar so what the panel staged takes effect (ADR-051).
   *
   * No fields, and deliberately no "restart anyway" flag: the backend refuses a request with
   * nothing staged, which is the only guard a restart needs. Without it a stray click — or a
   * script in the page — restarts the app for nothing, and a shell that relaunches a process for
   * nothing is one double-click away from a loop.
   */
  | { type: "settings.restart" }
  /**
   * Open the microphone. A command and not a setting, on purpose: opening a capture device
   * is a privacy-relevant action, so it has to be something the user did in this session.
   * `device` is optional — omitted means the machine's own first device, and a name that is
   * not one comes back as an error carrying that name.
   */
  | { type: "voice.start"; device?: string }
  /** Close the microphone and stop talking. Idempotent. */
  | { type: "voice.stop" }
  /**
   * Stop the sentence being read aloud, and nothing else: the microphone stays open, the wake
   * window stays where it was, and the answer stays on screen. This is the one a person wants
   * when an answer has started reading itself back at them, and `voice.stop` is the wrong tool
   * for it — that takes the capture path down with the voice, closing the microphone they were
   * about to speak into. No fields: this process knows which one sentence it is speaking.
   * Idempotent, so a second window clicking an already-silent chip gets silence rather than a
   * fault. The chip redraws from the `voice.state` frame the pipeline sends when the sentence
   * ends, back to whatever it showed before it started.
   */
  | { type: "voice.interrupt" }
  /**
   * Answer one approval card. There is deliberately no `scope` field and no tool name: the tool
   * `allow_session` grants is read off the pending request the id belongs to, so the widest thing
   * this can ask for is the exact tool the card was showing. It is not a pattern, not a prefix,
   * and no route to a tool `[permissions].deny` refuses — that never draws a card to click.
   *
   * The permanent way to pre-approve is still an entry in `[permissions].allow` — written into
   * `config.toml`, or staged from the tool's row in the tools panel (ADR-108). A session grant is
   * never written to disk and is forgotten when the process exits.
   */
  | {
      type: "approval.decide";
      approval_id: string;
      decision: "allow" | "deny" | "allow_session";
    }
  /**
   * Take one session grant back. The name has to be the exact one the panel is showing, because
   * that is the key the grant was stored under. Revoking only ever narrows what is open, which is
   * why this needs no confirmation of its own.
   */
  | { type: "approvals.revoke"; tool: string }
  /**
   * Tell Maximus something to keep. There is deliberately no `origin` field: provenance is
   * decided by the backend, and a client that could label its own input "the model inferred
   * this" would put the lie in the one column the memory design depends on.
   */
  | {
      type: "memory.remember";
      value: string;
      kind?: MemoryKind;
      /**
       * What the note is about. The contradiction rule is "same subject, same predicate,
       * different value", so a note without them is stored faithfully and never compared to
       * anything — which is why the explorer offers the pair rather than hiding it.
       */
      subject?: string;
      predicate?: string;
    }
  /** Rewrite a memory's text. The backend records the change in its revision history. */
  | { type: "memory.correct"; fact_id: string; value: string }
  /** Delete a memory for real. The value goes; a tombstone stays. */
  | { type: "memory.forget"; fact_id: string }
  /**
   * Decide a contradiction. `keep_fact_id` names the memory that wins — pointing at a fact
   * is what the explorer lets a person do — and omitting it means both stand, which is a
   * real answer rather than a way of avoiding the question.
   */
  | { type: "memory.resolve"; conflict_id: string; keep_fact_id?: string; resolution?: string }
  /** Ask for the explorer's paint. An empty `query` means browse, not search. */
  | { type: "memory.list"; query?: string }
  /**
   * Ask for a consolidation run now rather than at the scheduled hour. `dry_run` defaults to
   * true here and on the wire: the request that is safe to make from a UI at any moment of the
   * day is the one that changes nothing, and a run that stages proposals is a separate choice.
   */
  | { type: "dream.run"; dry_run?: boolean }
  /** Stop a running job. Its checkpoint stays, so a later run resumes rather than restarts. */
  | { type: "dream.cancel"; job_id: string }
  /**
   * Accept or reject one proposal. Accepting writes the memory through the same path as any
   * other — contradiction rule included — with `origin` fixed to `dream` on the server. There
   * is deliberately no field here that could claim the proposal was something the user said.
   */
  | { type: "dream.decide"; proposal_id: string; decision: "accept" | "reject" }
  /** Ask for the journal's paint. */
  | { type: "dream.list" }
  /**
   * Schedule a job: a start time, a frequency, and the prompt or two it runs.
   *
   * `start_at` is local wall-clock — `YYYY-MM-DDTHH:MM`, what a `datetime-local` control on this
   * machine produces — because "every morning at 09:00" is a sentence about this machine's morning.
   * `recurring_prompt` is the optional half of the brief: empty means `base_prompt` runs every time,
   * set means it runs from the second occurrence on. Creating a job never runs it: that is `job.run`.
   */
  | {
      type: "job.create";
      name: string;
      base_prompt: string;
      frequency: JobFrequency;
      start_at: string;
      recurring_prompt?: string;
      /** Absent means 1. Bounded at both ends by the command model: 1..`EVERY_MAX`. */
      every?: number;
    }
  /**
   * Change one job. Absent fields stay as they are, which is what keeps a stale window from
   * undoing an edit a fresher one just made. An empty `recurring_prompt` is not absent — it is how
   * the panel says "go back to the base prompt every time". Editing the prompts does not rewrite
   * the run log: what ran last week ran with last week's prompt, and that is the record.
   */
  | {
      type: "job.update";
      job_id: string;
      name?: string;
      base_prompt?: string;
      recurring_prompt?: string;
      frequency?: JobFrequency;
      /**
       * Patched on its own, and the pair is what means anything: a job shown as "every 15 minutes"
       * whose unit is then moved to `day` becomes "every 15 days", because the count is the person's
       * and was not the thing they touched.
       */
      every?: number;
      start_at?: string;
      enabled?: boolean;
    }
  /**
   * Stop a job repeating, and drop its run log. The only destructive command in this set, and it is
   * the person's own: the run rows belong to the job. The conversation the job's turns took part in
   * is untouched.
   */
  | { type: "job.delete"; job_id: string }
  /**
   * Run one job now, whether or not its scheduled minute has arrived. This is how a person checks a
   * job works before trusting a schedule with it, and it writes the same run-log row a scheduled run
   * does, with `requested_by: "user"`. It cannot create a job or widen what the job may do.
   */
  | { type: "job.run"; job_id: string }
  /** Stop a run that is in flight. Its row stays, labelled `cancelled`, with the partial answer. */
  | { type: "job.cancel"; run_id: string }
  /** Ask for the Jobs panel's paint. */
  | { type: "job.list" }
  /** Put the composer's text into the conversation queue (ADR-202). One prompt, no schedule. */
  | { type: "queue.add"; prompt: string }
  /** Ask for the queue panel's paint. */
  | { type: "queue.list" }
  /** Stop one job: a waiting row leaves play, a running one closes through its own record. */
  | { type: "queue.cancel"; queue_id: string }
  /** Drop a row and its worker conversation together (§6: together or not at all). */
  | { type: "queue.remove"; queue_id: string }
  /**
   * Write a skill to its own file: a name, and the prompt it contributes to future turns.
   *
   * This is the "type the prompt directly" path — the person's own words, no model in between. It is
   * also what confirming a proposal turns into: the panel sends the proposal's text back through this
   * command, edited if the person edited it, so there is no `skill.accept` and no pending state
   * server-side. What goes on the wire is the thing that gets saved.
   */
  | {
      type: "skill.create";
      name: string;
      prompt: string;
      summary?: string;
      source?: "manual" | "conversation";
      conversation_id?: string;
    }
  /**
   * Change one skill. Absent fields stay as they are, which is what keeps a stale window from
   * undoing an edit a fresher one just made. `enabled` is the activate/deactivate control: it
   * changes what the *next* turn is told, and nothing about a turn already in flight.
   */
  | {
      type: "skill.update";
      skill_id: string;
      name?: string;
      prompt?: string;
      summary?: string;
      enabled?: boolean;
    }
  /**
   * Remove a skill, which means deleting its file. The only destructive command in this set, and the
   * person's own: the file is the record, so there is no hidden "deactivate instead" — the panel
   * asks twice, and says which file it is about to remove.
   */
  | { type: "skill.delete"; skill_id: string }
  /**
   * Ask the model what skill this conversation suggests — and get a proposal, not a skill.
   *
   * There is no conversation id here on purpose: the conversation to read is the one this process is
   * holding, which is the only one the person in front of the panel means. The call goes through the
   * same single inference slot as a typed turn and is refused while a turn is in flight rather than
   * queued. `note` is an optional steer in the person's own words.
   */
  | { type: "skill.distil"; note?: string }
  /** Ask for the Skills panel's paint, re-reading the directory first. */
  | { type: "skill.list" }
  /**
   * Ask the index for a keyword (ADR-093). Writes nothing, on either side of the wire.
   *
   * `owner` narrows the search to one publisher. A leading dash is refused by the backend before
   * anything runs, because the word becomes an argument to a program this build spawns.
   */
  | { type: "skill.search"; query: string; owner?: string }
  /**
   * Fetch one named skill out of one repository and hold it as a **switched-off** skill (ADR-093).
   *
   * There is no "install and activate" on this wire, and that is the whole design: the sequence that
   * puts a stranger's instructions in front of the model is search, read the whole text in the row,
   * press activate — three separate acts, each one the person's.
   */
  | { type: "skill.install"; source: string; skill: string }
  /**
   * Re-fetch a downloaded skill from the repository already recorded for it (ADR-093).
   *
   * Distinct from `skill.update`, which is the person editing their own text. This one replaces that
   * text with the published one, and refuses outright when the two have diverged — because then
   * somebody wrote words, and an update would silently replace them. When the text does change, the
   * skill comes back switched off.
   */
  | { type: "skill.update_source"; skill_id: string }
  /**
   * Define a tool server Maximus owns, in Maximus's own file (ADR-036).
   *
   * This never writes `~/.claude.json` or `.mcp.json`: a definition added here is Maximus's, and
   * the pin rule applies here first, because a server this build owns has no excuse for
   * floating. Adding one says a process may start — it grants nothing about what its tools do,
   * which is still decided per tool by name and per call by the policy.
   */
  | {
      type: "mcp.add";
      /** Lower-case letters, digits, `-` and `_`. It becomes part of every tool name. */
      name: string;
      /**
       * Which of the two forms this is (ADR-133). Omitting it is what a page written before that
       * change sends, and the backend reads an absent field as `stdio`, so an older client keeps
       * adding local servers unchanged.
       */
      transport?: "stdio" | "streamable-http";
      /** The program to start. Refused on a `streamable-http` add: an endpoint is not started. */
      command?: string;
      args?: string[];
      env?: Record<string, string>;
      /** The endpoint to dial. Required on a remote add, and checked twice before it is used. */
      url?: string;
      /**
       * Request headers for a remote add — where a bearer token goes. They travel in and are written
       * to the definitions file; the row that comes back names the keys and never the values.
       */
      headers?: Record<string, string>;
      note?: string;
    }
  /**
   * Install an MCP Bundle (`.mcpb`) — the download a search hit carried, or a file the person
   * chose (ADR-154).
   *
   * A *human* command on the same footing as `mcp.add`: what the command cannot do is skip the
   * rules the landed row still has to pass — the unpacker's refusals, the store's name and pin
   * rules, and the classification wall. Exactly one of `path`/`url` names the source; the
   * backend's validator (`events.py::_one_source`) refuses both-or-neither, and the `BundleSource`
   * union the panel hands over is what keeps that visible before the round trip. `sha256` is the
   * digest the registry published, checked against the download before anything is unpacked —
   * integrity, not trust: a signed bundle is reported as *signed, not verified*, because the
   * format has no trust root. `config` answers the bundle's declared `user_config` keys; this
   * panel sends none today, so a bundle that requires a value it was not given is refused with a
   * sentence rather than guessed at.
   */
  | {
      type: "mcp.install_bundle";
      /** A local `.mcpb` the person chose, as the absolute path the picker reported. */
      path?: string;
      /** A search hit's download location. Filled only from a hit this build rendered. */
      url?: string;
      /** The digest the registry published for that url, carried so the download can be checked. */
      sha256?: string;
      /** Values for the bundle's declared `user_config` keys, by key name. */
      config?: Record<string, string>;
    }
  /** Delete a Maximus-owned definition. It cannot remove one found in another tool's file. */
  | { type: "mcp.remove"; name: string }
  /** Stop or allow one server, by name. */
  | { type: "mcp.set_enabled"; name: string; enabled: boolean }
  /**
   * Say how often one row's server may be called (ADR-091).
   *
   * `max_concurrent` is how many calls may be in flight at once and `min_gap_ms` is the floor in
   * milliseconds between the moments two calls may start; both `0` mean unlimited. They exist
   * because a server that is reachable is not a server that is welcome — asking a search server too
   * often is what makes the far end answer with a bot check — and the throttle can only go on this
   * side of the wire. A command rather than a settings field because the numbers belong to a row,
   * not to the build, and they bind the next call without a relaunch. Owned rows only: a server
   * found in another tool's configuration is limited in the file that declares it, and the backend
   * refuses this one for it.
   */
  | { type: "mcp.set_limits"; name: string; max_concurrent: number; min_gap_ms: number }
  /**
   * Take a row this build assembled itself out of the panel, or put it back (ADR-081).
   *
   * The browser server has no definition to delete — its command line is assembled at startup
   * from a runtime and a browser found on disk — so `mcp.remove` refuses it and this records the
   * decision that is available instead: that this build stops assembling that line and stops
   * listing the row. `false` records the opposite, and the panel keeps naming what was removed so
   * the removal can be undone from the panel. It is not a way to hide a server another tool
   * declared, and not a way to delete one this app owns; the backend refuses both.
   */
  | { type: "mcp.set_dismissed"; name: string; dismissed: boolean }
  /**
   * Allow or disallow one advertised tool, by server and by the name the *server* advertises
   * (ADR-068). Not the qualified `<server>_<name>` the model sees: that one cannot be split back
   * apart, because server names may contain underscores.
   */
  | { type: "mcp.set_tool_enabled"; server: string; tool: string; enabled: boolean }
  /**
   * Stage the two configuration entries that let one code-execution tool be offered (ADR-108).
   *
   * The panel had been printing "needs [mcp].register_tools and an explicit allow rule" — two keys
   * in a file — beside a button that wrote nothing. This is the click that writes them, through the
   * settings service, and both keys are restart-required: the patch is **staged**, so the tool stays
   * refused in this session and the row says so until the next launch. A running process still
   * cannot widen its own permission table; a person can queue a widening for the next one.
   *
   * `granted: false` takes both entries back out. The backend refuses a name no connected server
   * advertised, a row it is holding back for some other reason than executing code, and a name
   * `[permissions].deny` already speaks for — the stricter rule wins, so an allow entry there would
   * be inert and the button would be a control that does nothing.
   */
  | { type: "mcp.grant_tool"; server: string; tool: string; granted: boolean }
  /**
   * Stage one tool's effect tier into `[mcp].classify`, or take that line back out (ADR-157).
   *
   * The tier picker on a tool row is the writer of the table every classifier sentence has been
   * pointing at since ADR-069 — *add it to [mcp].classify* — which until now only a text file
   * could do. It is a tier and not an allow switch because the tier is what each call is decided
   * against: read-only and reversible-write run card-free, destructive asks every time, and
   * code-execution and unclassified stay refused. A boolean would have had to pick one of those
   * silently for every tool it was clicked on.
   *
   * Like the grant pair, the write is **staged**: the line joins this app's `settings.json`, never
   * the running process's table, and the row keeps saying *refused* until the assistant restarts.
   * `effect: null` takes the line out — the tool falls back to the shipped table, or to refused
   * when nothing else names it. The key is always `<server>:<tool>`, never the bare name: one bare
   * line would classify every server that ever advertises that word.
   */
  | { type: "mcp.set_classify"; server: string; tool: string; effect: ToolEffect | null }
  /**
   * Allow one server, or refuse it, while the person is watching (ADR-092).
   *
   * With the head/headless chip on `head`, a server whose "Head" switch is off is not offered to
   * the model at all, and a call that names it anyway is refused with that sentence rather than
   * with "unknown tool". The chip is the setting; this belongs to a row, which is why it is a
   * command and not a second settings field listing every server. The browser row and any server
   * advertising `ControlStatus` are refused — they are the surfaces head mode means — and the
   * terminal, PowerShell and the built-in tools are not rows at all.
   */
  | { type: "mcp.set_head"; name: string; allowed: boolean }
  /**
   * Ask whether one row's package has a newer release, and take it if it does (ADR-088).
   *
   * One field, and it is a row's name rather than a version or an address: the version comes from
   * the package index that owns the package, whose origin is a constant in the backend for the same
   * reason the registry origin is one. What it may change is one argument of one command line, and
   * only for a row this build owns; the browser row is the one case where "take it" installs
   * something, which is why the answer always names the versions that went in.
   */
  | { type: "mcp.update"; name: string }
  /**
   * Ask the public MCP registry for servers matching one phrase (ADR-082).
   *
   * The box is capped at the same 200 characters the command allows: a longer frame is dropped
   * silently by the backend (`parse_command` returns `None` rather than raising), so a search that
   * looked like it hung would in fact have been thrown away. Stopping it here is the honest half.
   */
  | { type: "mcp.search"; query: string }
  /** Ask for the server panel's paint. */
  | { type: "mcp.list" }
  /**
   * Open the help in the person's own browser (ADR-059).
   *
   * No fields, and that is the design: the alternative is this process opening whatever address a
   * client names, on a socket any loopback process holding a token can reach. The backend decides
   * *which* file — the help index that this build ships with, resolved from its own folder — and the
   * page decides only whether. It is a command rather than something the page does itself because the
   * webview is granted no Tauri capabilities at all and cannot open a browser.
   *
   * The answer is not a reply on this socket: `help.opened` / `help.refused` go out on the bus, so a
   * second window sees the same thing, and neither is replayed — a window that connects later has not
   * just read the help.
   */
  | { type: "help.open" }
  /**
   * Ask for the About panel's paint, re-read from this build's files now (ADR-071).
   *
   * No fields. The panel is the whole reason it is a command rather than a `hello` field: the licence
   * report is a generated file, so a window left open across a rebuild holds a list from before it,
   * and nothing else in the window paints from this payload — so there is no stale state a late
   * window would need handed to it.
   */
  | { type: "about.refresh" }
  /**
   * Hand this build's licence report to the operating system (ADR-071).
   *
   * The same shape as `help.open` and for the same reason: the webview is granted no Tauri
   * capabilities, so the page cannot open a file itself, and a command that *took* a path would put
   * this process in the business of opening whatever a client names. The path is chosen by the
   * backend, out of the two names a build can carry.
   */
  | { type: "about.open_report" }
  /**
   * Ask for the Documents panel's paint — the surface, and optionally one root's file rows
   * (ADR-162). The file list is asked for rather than carried: it is a 500-row page of a table
   * that moves during a walk, and the socket cannot know which root the person is about to look
   * at. `root` empty means "surface only" — the chip's open, before any directory is picked.
   *
   * `query` (ADR-167) is the folder-agnostic search: a non-empty needle answers the page of
   * **every root's** rows whose path contains it — one corpus, one collection, so the search
   * has no folder to be scoped to — and the `root` half is ignored. The needle's own SQL
   * wildcards are escaped backend-side, and the frame echoes `query` back.
   */
  | { type: "documents.list"; root?: string; query?: string }
  /**
   * Stand a directory up as a corpus root (ADR-162). The path is the person's own sentence
   * about their machine, and the panel is the first place in this build where they can type
   * one; the directory checks (is it one, can it be opened) are the backend's to answer with
   * sentences, not exceptions. ADR-161's corpus law travels with the command: adding a root is
   * intent, and no file under it is created, moved, renamed or rewritten by anything this does.
   */
  | { type: "documents.add_source"; root: string }
  /**
   * Withdraw a root: the standing intent goes, the file rows cascade with it, and the root's
   * vectors are deleted from the collection — the one deletion this panel is allowed to make,
   * and only ever of derived data. The person's own correction, quoted in ADR-161's row, is
   * what pins this: the throwaway is the collection, never the files. Armed twice before
   * sending, like `history.delete` — the vectors are the expensive thing to lose.
   */
  | { type: "documents.remove_source"; root: string }
  /**
   * Walk one root: read what changed, embed, write (ADR-162). One walk at a time, and a second
   * request while one runs is refused with a sentence naming the root that is walking. The run
   * answers with `documents.progress` frames rather than an acknowledgement — the measured cost
   * is minutes to tens of minutes, which is the whole reason this command spawns.
   */
  | { type: "documents.index"; root: string }
  /**
   * Ask the running walk to stop at the next file boundary (ADR-162). Cooperative by
   * construction, and the panel says so: a file already inside the guarded extractor runs to
   * its own 120 s wall first, because that wall is what ADR-161 measured on a real 27 MB PDF.
   * `root` empty means "whatever is running".
   */
  | { type: "documents.stop"; root?: string }
  /**
   * Walk every declared folder in one press (ADR-166) — the night clock's fire in the
   * person's own hands. Each root goes through the same walk as `documents.index`, in the
   * order the panel lists them; there is no `root` on the wire because the folders to walk
   * are the ones already declared, so the press can never name a path nobody added. One
   * walk at a time, so a press while any root walks meets the single-flight sentence — and
   * a Stop ends the whole sequence, not just the folder walking when the press landed.
   */
  | { type: "documents.walk_all" }
  /**
   * Re-walk ONE file the panel is already showing (ADR-167). Keyed on the store row's path,
   * not a typed one — a file this index has no verdict on is refused with "press index on its
   * folder first", 166's no-root law for a single row. Same machinery as a folder walk
   * (digest first, the incremental rule, delete-before-upsert), the same single-flight slot
   * under the file's root, and a fresh page rides back unasked — `query` is the page the press
   * was made from, echoed so that page (search or folder) is the one that repaints. No ledger
   * row: the clock keeps its one author.
   */
  | { type: "documents.update_file"; path: string; query?: string }
  /**
   * Forget ONE file's row and delete ITS vectors — the file on disk is never in reach (ADR-167).
   * The per-file sibling of `documents.remove_source`, same derived-data-only law, armed twice
   * before sending like it. Points go first; a refused delete leaves row and vectors both
   * standing with a sentence saying nothing went. `query` echoes the page the press came from,
   * same as the update.
   */
  | { type: "documents.remove_file"; path: string; query?: string }
  /**
   * Ask for the corpus map — one star per indexed file, cosine links between them (ADR-170).
   * No root and no path on the wire: the corpus to plot is the corpus already declared, 166's
   * `walk_all` law restated. `max_nodes` is a display cap, never a filter — the answer says
   * `truncated` when it bites. The answer is a `documents.map` frame, not a reply: a running
   * walk is met with its single-flight sentence, and an absent collection answers the empty map
   * at `points: 0`. ADR-174 widened the SAME read without widening it into a new verb:
   * `query` carries keywords (max 400 chars, `rag/search.py`'s law) embedded sidecar-side by
   * the same nomic query path the assistant's document search uses, and `layout` names the
   * projection — the frame's `layout` field answers which one ACTUALLY drew. ADR-178 adds
   * the fourth: `min_cosine` is the PERSON'S relevance floor for a searched map — the frame
   * echoes back the floor that actually applied, so a typed-but-never-applied number can
   * never make a screen claim a cut that didn't run. ADR-180 moved NO parameter — it moved the
   * `layout` value a bare press carries: the default is now `"galaxies"`, communities drawn as
   * galaxy clusters. Still no root, no path, no new type: one `documents.map`, four parameters.
   */
  | {
      type: "documents.map";
      max_nodes?: number;
      query?: string;
      layout?: MapLayout;
      min_cosine?: number;
    }
  /**
   * Hand ONE indexed file to the operating system's own file association (ADR-170) — the
   * extension-to-application binding is the person's machine's, and no table of ours
   * second-guesses it. Safe because the check lives in the store: `path` must already be a row
   * this index created, `update_file`/`remove_file`'s keying word for word. The success word
   * is that the request was handed over and accepted, never that a window appeared. Person's
   * press only — no model-side verb, and no script may ever press a star.
   */
  | { type: "documents.open_file"; path: string }
  /**
   * Ask the sidecar to open the person's own native folder dialog and report the path chosen
   * (ADR-172) — the browse button that replaced the typed path box, because an absolute path can
   * never come out of this webview (zero Tauri permissions, and Chromium hands folder picks over
   * with relative names only). No fields: the dialog is what knows the filesystem. The pick
   * **writes nothing** — it arrives as a `documents.pick_folder` frame and is inert until the
   * person's own `add this folder` press, which rides `documents.add_source` unchanged. A build
   * without a folder dialog answers a refusal sentence, not a trace. Person's press only: no
   * model-side verb, and no script may ever press the button — the dialog is a native OS window
   * outside the webview, 170's ball law restated at OS scale.
   */
  | { type: "documents.pick_folder" }
  /**
   * Write a copy of ONE picture this page is already showing, where the person's own "save as"
   * dialog says (ADR-191). `data` is the same base64 the `<img>` paints — at most one picture's
   * ceiling — and `suggested` only prefills the dialog's name box: the sidecar strips any directory
   * out of it, and the PLACE is born in the person's dialog, 172's law at the second dialog. The
   * backend re-sniffs the bytes and refuses what is not a picture this page paints before any window
   * is raised, so a save button that only ever carries a png cannot be talked into carrying an .exe.
   * The answer is a `pictures.save` frame — written path, bytes counted at the write, cancel included
   * — and the faults answer through `command.failed`. Person's press only: no model-side verb, and no
   * script may ever press the save button — the dialog is a native OS window outside the webview.
   */
  | { type: "pictures.save"; data: string; suggested: string };

export const TERMINAL_TYPES = ["turn.completed", "turn.cancelled", "turn.failed"] as const;

export function isTerminal(type: EventType): boolean {
  return (TERMINAL_TYPES as readonly string[]).includes(type);
}

/**
 * Parse one frame. Anything we do not recognise returns null and is ignored: a backend
 * that has moved ahead of this build must degrade to "older UI", not to a blank screen.
 */
export function parseEvent(raw: unknown): Event | null {
  if (typeof raw !== "object" || raw === null) return null;
  const frame = raw as Record<string, unknown>;
  // (D3, 2026-11-12 audit) Every backend Event prints its `v`; a frame that does not print
  // THIS build's version is not this build's frame, whatever its type says. Without this
  // line the parser checked type/seq/payload and nothing else, so the day PROTOCOL_VERSION
  // moves the old window would have fed v+1 payloads to v reducers as if nothing changed —
  // the whole reason the number rides every frame is that someone refuses on mismatch.
  if (frame.v !== PROTOCOL_VERSION) return null;
  if (typeof frame.type !== "string") return null;
  if (!EVENT_TYPES.includes(frame.type as EventType)) return null;
  if (typeof frame.seq !== "number") return null;
  if (typeof frame.payload !== "object" || frame.payload === null) return null;
  return frame as unknown as Event;
}
