import { useEffect, useRef, useState } from "react";
import type {
  LlmTested,
  RagTested,
  SettingDescription,
  SettingSource,
  ToolEffect,
} from "../lib/protocol";
import type { SettingsNotice, ToolView } from "../state/reducer";
import {
  asBoolean,
  describeSettingValue,
  formatSettingValue,
  isListRow,
  isMappingValue,
  restorePatch,
  settingValue,
} from "../lib/settings-values";
import { InfoTip, Tipped, tipId, useTipPlacement } from "./InfoTip";

interface Props {
  settings: SettingDescription[];
  notice: SettingsNotice | null;
  /**
   * A `settings.restarting` frame has arrived, so the process behind this panel is on its way out
   * and the shell is bringing another one up (ADR-051). Turns the restart offer into a statement.
   */
  restarting: boolean;
  /** Null when this build has no tool stack at all — a different case from an empty one. */
  tools: ToolView | null;
  /**
   * The last answer to `test connection` (ADR-076). Null means this page has not asked since the
   * `llm.` rows last moved, which the row says out loud rather than filling in with a guess about
   * the endpoint.
   */
  llmTest: LlmTested | null;
  /** A probe is in flight, so the button is spent until the answer arrives. */
  llmTesting: boolean;
  /**
   * The last answer to the vector database's `test connection` button (ADR-196). Null means this
   * page has not asked since the `rag.` rows last moved — said out loud, not guessed from rows.
   */
  ragTest: RagTested | null;
  /** The database probe is in flight, so its button is spent until the answer arrives. */
  ragTesting: boolean;
  online: boolean;
  onPatch: (patch: Record<string, unknown>) => void;
  onRestart: () => void;
  onTestLlm: () => void;
  onTestRag: () => void;
  onDismissNotice: () => void;
  onClose: () => void;
}

/** How a value came to be what it is. `env` is the launcher's, never the user's. */
const SOURCE_LABEL: Record<SettingSource, string> = {
  default: "default",
  config: "config.toml",
  env: "launcher",
  settings: "yours",
};

// Exported for the close-time ask (ADR-150), which names the same rows the panel labels: one name
// per path, said the same way in both places, because two vocabularies for one setting is how a
// person starts doubting both.
export const LABELS: Record<string, string> = {
  "llm.engine": "inference engine",
  "llm.base_url": "engine endpoint",
  "llm.api_key": "engine API key",
  "llm.model": "model",
  "llm.timeout_s": "answer timeout (s)",
  "llm.connect_timeout_s": "connect timeout (s)",
  "llm.max_retries": "retries",
  "llm.max_tokens": "max answer tokens",
  "llm.temperature": "temperature",
  "llm.top_p": "top-p",
  "llm.reasoning_effort": "reasoning effort",
  "voice.tts_engine": "speech output engine",
  "voice.tts_base_url": "speech endpoint",
  "voice.tts_api_key": "speech API key",
  "voice.tts_model": "speech model",
  "voice.tts_voice": "voice name",
  "voice.asr_engine": "speech input engine",
  "voice.asr_base_url": "recognition endpoint",
  "voice.asr_api_key": "recognition API key",
  // Named for the confusion this row caused (ADR-144). A person who read `whisper-1` in this box went
  // looking for the Whisper model and never reached the picker, which sat twenty-eight rows further
  // down the same section (measured in a drawer, 1 594 px) — and the two rows are not the same
  // decision: this one is a name asked of a server, that one is weights on this machine.
  "voice.asr_model": "recognition model name (remote)",
  // The row the author was looking for. "Whisper size" read as a measurement of something, and the
  // word a person scans for is the model.
  "voice.whisper_model": "Whisper model (size)",
  "server.health_interval_s": "health poll interval (s)",
  "logging.level": "log level",
  "system_prompt": "system prompt",
  // The two rows of `[clock]`. Named in words rather than left as the path because "timezone" and
  // "daylight saving" are the two things a person reaches for this panel to type, and a row reading
  // `clock.daylight_saving` next to a switch is a row that has to be decoded before it can be used.
  "clock.timezone": "time zone",
  "clock.daylight_saving": "daylight saving",
  "session.headed": "show windows (headed)",
  // Named for the question that asked for it. The field is `[mcp].max_rounds`, because the tool loop
  // and the tool servers grew up in the same section, and a person looking for "how many tool steps
  // before it stops" should not have to know that history to find the row.
  "mcp.max_rounds": "tool steps per turn",
  // The row ADR-200 grew beside it, named for what it counts: a person hunting the sentence about
  // "kept repeating the same tool call" needs the word "repeats" on the row, not a dotted path.
  "mcp.repeat_limit": "repeats of one call per conversation",
  // The `[rag]` section (ADR-160). Named in words because these are rows a person reaches for
  // this panel to *type into* — the address and port of a database whose port they had to move
  // themselves — and a row reading `rag.qdrant_port` next to a number has to be decoded before
  // it can be used. Same reasoning as the two `[clock]` rows above.
  "rag.enabled": "search my documents",
  "rag.qdrant_host": "vector database address",
  "rag.qdrant_port": "vector database port",
  "rag.api_key": "vector database API key",
  "rag.collection": "document collection",
  "rag.embed_model": "embedding model",
  "rag.timeout_s": "database timeout (s)",
  "rag.connect_timeout_s": "database connect timeout (s)",
  // The queue ceiling (ADR-202). The `[jobs]` rows have always printed their dotted path as the
  // label — none of them is a row this panel exists to type into. This one is the exception that
  // proves the rule: the person reaches for it by the word "workers", which is what the queue
  // panel's own box calls it, and a row reading `jobs.queue_workers` beside a number makes them
  // translate before they can agree.
  "jobs.queue_workers": "jobs queue workers",
};

/*
 * There used to be a `HINTS` map here, holding a sentence for nine of these paths. It is gone, and
 * the reason is the same one that put the option list on the wire instead of in this file: a page
 * that writes its own explanation of a setting is a second source, free to disagree with the first.
 * The sentence now arrives with the row as `row.help`, from `backend/maximus/settings_help.py`, and
 * the settings page of the help site is generated from that same table — so the bubble over a control
 * and the paragraph about it in the browser are one sentence, and a setting added to a config model
 * without prose fails a backend test rather than arriving here as a control with nothing to say.
 */

/**
 * What an empty box means for each field. An empty `llm.model` is not "no model" — it is
 * "ask the server", which is the state the process is actually in.
 */
const PLACEHOLDERS: Record<string, string> = {
  "llm.model": "discovered from the server",
  "llm.top_p": "server default",
  // A placeholder that names the default is how an empty box stops being a guess: the field is
  // empty because the engine decides, and the box says which engine decides what.
  "llm.base_url": "the endpoint that engine uses",
  "voice.tts_base_url": "https://api.openai.com/v1",
  "voice.asr_base_url": "https://api.openai.com/v1",
  // No default to name, and the box says so instead of inventing one: this build has never seen a
  // speech endpoint it could take a model from.
  "voice.tts_model": "no default — name one",
  "voice.asr_model": "whisper-1",
  "system_prompt": "the built-in prompt",
  "logging.file": "under the data dir",
  // An empty zone is not "no zone" — it is "the one this machine already has", which is the state
  // every install starts in and the state the `default` button puts the row back to.
  "clock.timezone": "this machine's zone",
};

/**
 * The settings the running process reported, and the only way to change them from here.
 *
 * Three rules the panel has to keep honest:
 *
 * * A setting that cannot move while the process runs is still editable, and is still not shown as
 *   applied (ADR-051). It is saved as a plan: the row holds the value this process is running with
 *   *and* the value the next launch will use, and the banner above offers the restart that turns the
 *   second into the first. A row that showed only one of the two is how a person ends up believing
 *   their change was ignored — which is exactly what the greyed-out row used to make them believe.
 * * The handful of paths no patch may name at all stay read-only, with the sentence saying where
 *   they are set instead. A control that saves a value nothing can honour is a fake success.
 * * The numbers come from the process, not from this file. If the backend is not reporting
 *   a setting, the panel says so instead of showing a plausible default.
 */
export function SettingsPanel({
  settings,
  notice,
  restarting,
  tools,
  llmTest,
  llmTesting,
  ragTest,
  ragTesting,
  online,
  onPatch,
  onRestart,
  onTestLlm,
  onTestRag,
  onDismissNotice,
  onClose,
}: Props) {
  /**
   * The phrase typed into the search box (ADR-143).
   *
   * Held in the component and not in the store, for the reason `McpPanel.tsx:345-352` gives for its
   * registry phrase: it is not a record of anything, and the answer to it is. The store keeps the rows
   * the process reported, and the box is a view over those, so a drawer closed and reopened shows all
   * of them again — and nothing about a *change* lives here, which is what keeps a search from being
   * mistaken for a way to stage one.
   */
  const [query, setQuery] = useState("");
  const shown = filterRows(settings, query);
  const sections = groupBySection(shown);
  // Derived from every row the process reported, never from the filtered view: a staged change the
  // phrase happens to hide is still a change waiting for the next launch, and the banner above is where
  // the panel says so. Filtering rows is not undoing a plan.
  const waiting = settings.filter((row) => row.has_pending === true);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // A field that is being edited swallows Escape to abandon the edit; only an Escape
      // that reaches the panel itself closes it. The search box is one of those fields, which is
      // the same trap `McpPanel.tsx:396-403` widened its own selector for: a half-typed phrase
      // cancelled by a key that closes the whole drawer is a worse edit than the one the key was
      // asked to cancel. The box clears itself, in its own handler below.
      const target = event.target;
      const inField =
        target instanceof HTMLElement &&
        target.closest(".setting, .settings-filter") !== null;
      if (event.key === "Escape" && !inField) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <aside className="settings" aria-label="settings">
      <header>
        <h2>Settings</h2>
        <Tipped
          id="tip_settings_close"
          place="below-left"
          text={
            "Closes this panel. Nothing is undone on the way out: a value already applied is still " +
            "applied, and a value already saved is still waiting for the next launch."
          }
        >
          <button type="button" onClick={onClose} aria-label="close settings">
            close
          </button>
        </Tipped>
      </header>

      {/* Gated on there being rows, not on the socket being live: the box is a view over what is on
          screen, and the drawer keeps drawing the last rows it was given while it is not connected.
          The note above that says so stays, so nothing here claims the values are current. */}
      {settings.length > 0 ? (
        <div className="settings-filter">
          <Tipped
            id={tipId("settings_filter")}
            place="below-left"
            text={
              "Narrows the list below to the settings whose own words contain what you type: the name " +
              "of the row, the path it is saved under, the sentence the process gives for it, the " +
              "choices a picker offers, and what an empty box says it means. Every word you type has " +
              "to match the same setting. Nothing else is searched: not a value, and a credential's " +
              "value never reaches this page at all. And nothing moves: a hidden row is still there, " +
              "still set to what it is, and still listed above if a change to it is waiting for the " +
              "next launch."
            }
          >
            <input
              type="search"
              aria-label="filter settings"
              placeholder="search settings"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              onKeyDown={(event) => {
                // Escape empties the box rather than closing the drawer, which is the same thing the
                // memory explorer's box does and the reason `closest(".settings-filter")` is in the
                // panel's own guard above. One mechanism, not two: the guard is what decides, so a
                // second stop here would only ever hide the guard's answer from a test.
                if (event.key !== "Escape") return;
                setQuery("");
              }}
            />
          </Tipped>
          {query.trim() === "" ? null : (
            <span className="settings-filter-count">
              {shown.length} of {settings.length}
            </span>
          )}
        </div>
      ) : null}

      {!online ? (
        <p className="settings-note">
          Not connected to a backend, so there is nothing live to read or change.
        </p>
      ) : null}

      {notice ? <Notice notice={notice} onDismiss={onDismissNotice} /> : null}

      {waiting.length > 0 ? (
        <RestartOffer rows={waiting} restarting={restarting} online={online} onRestart={onRestart} />
      ) : null}

      {settings.length === 0 && online ? (
        <p className="settings-note">
          This backend did not report any settings. It is older than this build of the UI.
        </p>
      ) : null}

      {/* The other empty case, and it must not read like that one. The settings are all still there;
          the phrase is what found none of them. Saying "no settings" here would be the panel
          describing a state it is not in, which is the sentence directly above it. */}
      {settings.length > 0 && shown.length === 0 ? (
        <p className="settings-note">
          None of the {settings.length} settings this backend reported contains every word you typed.
          They are all still here — <code>{query}</code> is a view over them, not a search of anything
          else — so the phrase is the thing to change. A setting this panel cannot find is a phrase
          problem, never a missing setting.
        </p>
      ) : null}

      {sections.map(([section, rows]) => (
        <section key={section}>
          <h3>{section}</h3>
          {rows.map((row) => (
            <SettingRow
              key={row.path}
              row={row}
              online={online}
              notice={notice}
              onPatch={onPatch}
            />
          ))}
          {/* The one control here that measures instead of configuring. It belongs under `llm`
              because the rows above it are what it is probing. */}
          {section === "llm" && online ? (
            <LlmProbe test={llmTest} testing={llmTesting} onTest={onTestLlm} />
          ) : null}
          {/* The second measuring control (ADR-196), under `rag` for the same reason: the rows
              above it are the address it dials. */}
          {section === "rag" && online ? (
            <RagProbe test={ragTest} testing={ragTesting} onTest={onTestRag} />
          ) : null}
        </section>
      ))}

      {online ? <ToolsSection tools={tools} /> : null}

      <p className="settings-foot">
        A setting that cannot move while the process runs is saved as a plan: written now, read by
        the next launch, with the restart offered above. The few that are never set from here — who
        may reach this process, and where its own files live — are shown with where they are set
        instead. Everything here also lives in <code>config.toml</code> and{" "}
        <code>settings.json</code> under the data directory.
      </p>
    </aside>
  );
}

/**
 * The endpoint probe (ADR-076): the one control in this panel that measures rather than configures.
 *
 * The chip at the top of the window already answers "is the engine up", on a timer, and never says
 * what it reached. This answers the question a person has about ten seconds after editing *engine
 * endpoint*: did **that** URL answer, and what did it say. Every word on the line is the backend's —
 * the engine it dialed, the URL it dialed, the model it found there, how long it took, and the
 * server's own explanation when it had one — because a panel that re-derived those from the rows it
 * was handed would be reporting what it expected to reach instead of what was reached.
 *
 * The answer is dropped by the reducer the moment an `llm.` row moves, so "answered" can never sit
 * under a URL that has not been asked.
 */
function LlmProbe({
  test,
  testing,
  onTest,
}: {
  test: LlmTested | null;
  testing: boolean;
  onTest: () => void;
}) {
  return (
    <div className="llm-probe" data-reachable={test === null ? "unknown" : test.reachable}>
      <Tipped
        id="tip_llm_test"
        place="below"
        text={
          "Asks the endpoint these settings name, right now, and reports what answered: the engine, " +
          "the URL, the model it found, how long it took, and the server's own words when it had any. " +
          "It changes nothing, and reaches only the endpoint this process is already configured with — " +
          "there is no field here for a URL to probe instead."
        }
      >
        <button type="button" onClick={onTest} disabled={testing}>
          {testing ? "probing…" : "test connection"}
        </button>
      </Tipped>

      {/* Announced, because the answer arrives after the click and a screen reader would otherwise
          be left holding a button that changed state for no visible reason. */}
      <div className="llm-probe-answer" role="status" aria-live="polite">
        {testing ? <p className="llm-probe-wait">asking the endpoint…</p> : null}
        {test === null && !testing ? (
          <p className="llm-probe-idle">
            Not probed since these rows last moved. The chip at the top says whether the engine is up;
            this says whether the endpoint named above answers.
          </p>
        ) : null}
        {test !== null ? (
          <p className="llm-probe-line">
            {test.reachable ? "answered" : "no answer"} · {test.engine}
            {test.base_url ? ` · ${test.base_url}` : ""}
            {test.model ? ` · ${test.model}` : ""}
            {test.version ? ` · ${test.version}` : ""}
            {typeof test.latency_ms === "number" ? ` · ${Math.round(test.latency_ms)} ms` : ""}
            {test.loaded === false ? " · reachable, no model loaded" : ""}
          </p>
        ) : null}
        {test?.detail ? <p className="llm-probe-detail">{test.detail}</p> : null}
      </div>
    </div>
  );
}

/**
 * The vector database probe (ADR-196): the panel's second measuring control, one door over.
 *
 * The rows above it spell an address — "vector database address", "vector database port" — and a
 * person who just typed one wants to know whether anything is listening there, the same way the
 * endpoint button answers for a URL. Every word of the reading is the backend's: the address it
 * actually dialed, what it called itself, the collection, the point count, the latency, and the
 * reachability ladder's own sentence for what to fix.
 *
 * The one thing this row must not blur is the switch. `[rag].enabled` waits for a restart, and the
 * press happens on the very panel staging it, so the button measures the address and says so: a
 * green dial under an off switch prints both facts, one under the other, rather than a mood.
 * And the two greens stay apart — `reachable` with a missing collection is a running container
 * with nothing in it, `reachable` without one is nothing to fix — because the sentence the person
 * acts on differs; merging them sends someone to fix a container that is running.
 */
function RagProbe({
  test,
  testing,
  onTest,
}: {
  test: RagTested | null;
  testing: boolean;
  onTest: () => void;
}) {
  return (
    <div className="rag-probe" data-reachable={test === null ? "unknown" : test.reachable}>
      <Tipped
        id="tip_rag_test"
        place="below"
        text={
          "Dials the vector database's configured address right now and reports what answered: the " +
          "address, the Qdrant version found there, the collection and its point count, how long it " +
          "took, and the backend's own words for what to fix. It changes nothing and tests neither " +
          "the retrieval switch nor the embedder — it reaches only the address this process is " +
          "already configured with, and there is no field here for an address to probe instead."
        }
      >
        <button type="button" onClick={onTest} disabled={testing}>
          {testing ? "probing…" : "test connection"}
        </button>
      </Tipped>

      {/* Announced, the endpoint probe's reason restated: the answer arrives after the click. */}
      <div className="rag-probe-answer" role="status" aria-live="polite">
        {testing ? <p className="rag-probe-wait">asking the database…</p> : null}
        {test === null && !testing ? (
          <p className="rag-probe-idle">
            Not probed since these rows last moved. The documents panel says what the collection
            holds; this says whether the database named above answers at all.
          </p>
        ) : null}
        {test !== null ? (
          <p className="rag-probe-line">
            {test.reachable
              ? test.collection_missing
                ? "reachable — the collection does not exist yet"
                : `answered · Qdrant ${test.version ?? "version not reported"}`
              : "no answer"}
            {test.address ? ` · ${test.address}` : ""}
            {test.collection ? ` · ${test.collection}` : ""}
            {typeof test.points === "number" ? ` · ${test.points} points` : ""}
            {typeof test.latency_ms === "number" ? ` · ${Math.round(test.latency_ms)} ms` : ""}
          </p>
        ) : null}
        {test && test.reachable && !test.collection_missing && test.enabled === false ? (
          <p className="rag-probe-off">
            retrieval is switched off in these settings — the answer above measures the address,
            not the switch, and turning the switch on waits for a restart.
          </p>
        ) : null}
        {test?.detail ? <p className="rag-probe-detail">{test.detail}</p> : null}
      </div>
    </div>
  );
}

/** The tiers, in the order a reader would want them: harmless first, then the dangerous ones. */
const EFFECT_ORDER: ToolEffect[] = [
  "read-only",
  "reversible-write",
  "destructive",
  "code-execution",
  "unclassified",
];

/**
 * What this process may let the model do, and what it refused before the model could ask.
 *
 * Read-only, and read from the process rather than from a config file: the point of showing
 * the tiers is to answer "what can this assistant do to my browser" with a list, and a list
 * guessed from defaults would be a claim rather than a measurement. The refusals are here
 * for the same reason ADR-022 puts them in the log — a tool that quietly disappeared from
 * the user's own configuration should say why.
 */
function ToolsSection({ tools }: { tools: ToolView | null }) {
  if (tools === null) {
    return (
      <section>
        <h3>tools</h3>
        <p className="settings-note">
          This backend has no tool stack: no MCP server is configured for it, so the assistant
          answers with words only.
        </p>
      </section>
    );
  }

  const counts = new Map<ToolEffect, number>();
  for (const tool of tools.tools) counts.set(tool.effect, (counts.get(tool.effect) ?? 0) + 1);

  return (
    <section>
      <h3>tools</h3>

      {tools.servers.map((server) => (
        <div key={server.name} className="tool-server" data-connected={server.connected}>
          <b>{server.name}</b>
          <span>
            {server.connected
              ? `connected · ${server.tools} advertised${server.version ? ` · ${server.version}` : ""}`
              : "not connected"}
          </span>
          {server.problem ? <p className="tool-problem">{server.problem}</p> : null}
        </div>
      ))}

      <ul className="tool-tiers">
        {EFFECT_ORDER.filter((effect) => counts.has(effect)).map((effect) => (
          <li key={effect} data-effect={effect}>
            <span className="chip" data-effect={effect}>
              {effect}
            </span>
            <span>{counts.get(effect)} offered</span>
          </li>
        ))}
      </ul>

      {tools.tools.some((tool) => tool.confirm_first) ? (
        <p className="settings-note">
          {tools.tools.filter((tool) => tool.confirm_first).map((tool) => tool.name).join(", ")} ask
          first even though the effect is undoable: the payload leaves this machine.
        </p>
      ) : null}

      {tools.problems.length > 0 ? (
        <ul className="tool-problems">
          {tools.problems.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}

function Notice({ notice, onDismiss }: { notice: SettingsNotice; onDismiss: () => void }) {
  const persisted = notice.persisted;
  const applied = notice.changed.length > 0;
  const staged = notice.staged.length > 0;
  return (
    <div className={notice.kind === "updated" && persisted ? "settings-notice" : "settings-notice warn"}>
      {notice.kind === "updated" ? (
        <span>
          {applied ? (
            <>
              <b>{notice.changed.join(", ")}</b>
              {persisted
                ? " — applied and saved"
                : " — applied for this run only; it could not be saved"}
            </>
          ) : null}
          {staged ? (
            <>
              {applied ? " · " : ""}
              <b>{notice.staged.join(", ")}</b> — saved for the next launch, not applied to this one
            </>
          ) : null}
          {/* A patch that moved nothing and staged nothing is a real outcome, and saying so beats a
              notice that reads like a success because it has a green border. */}
          {!applied && !staged ? <b>nothing changed</b> : null}
        </span>
      ) : (
        <span>
          <b>not changed</b> — {notice.reason}
          {notice.fields.length > 0 ? <em> ({notice.fields.join(", ")})</em> : null}
        </span>
      )}
      <Tipped
        id="tip_settings_dismiss"
        place="below-left"
        text={
          "Clears this line. It does not undo what the line describes — the sentence is here to tell " +
          "you what the patch did."
        }
      >
        <button type="button" onClick={onDismiss}>
          dismiss
        </button>
      </Tipped>
    </div>
  );
}

/**
 * The offer the whole restart design exists for (ADR-051).
 *
 * It names every waiting setting rather than the one just touched, because that is the set the next
 * launch will adopt — a person deciding whether to restart is deciding about all of it, and a banner
 * that listed only the last patch would hide a change staged an hour ago, or staged in another
 * window. The button is the only way the plan becomes real: nothing here restarts the app on its own,
 * and a settings panel that relaunched a process without being asked is not this panel's job.
 */
function RestartOffer({
  rows,
  restarting,
  online,
  onRestart,
}: {
  rows: SettingDescription[];
  restarting: boolean;
  online: boolean;
  onRestart: () => void;
}) {
  return (
    <div className="settings-restart" data-restarting={restarting} role="status">
      <b>
        {restarting
          ? "restarting"
          : `${rows.length} setting${rows.length === 1 ? "" : "s"} waiting for a restart`}
      </b>
      <ul>
        {rows.map((row) => (
          <li key={row.path}>
            <span>{LABELS[row.path] ?? row.path}</span>
            <code>{runningText(row)}</code>
            <span className="settings-restart__arrow" aria-hidden="true">
              →
            </span>
            <code>{pendingText(row)}</code>
          </li>
        ))}
      </ul>
      <p>
        {restarting
          ? "the app is coming back with these values. This window reconnects on its own — nothing " +
            "needs to be typed in, and the conversation stays on disk."
          : "saved, and the next launch will use them. This process is still running with the value " +
            "on the left of each pair, and nothing changes until it is restarted."}
      </p>
      <Tipped
        id="tip_settings_restart"
        place="below-left"
        text={
          "Asks the app to start this process again so the values on the right of each pair become " +
          "the ones in use. Nothing happens on its own — this is the only way the plan becomes real. " +
          "Everything, the conversation included, stays on disk through it."
        }
      >
        <button type="button" onClick={onRestart} disabled={!online || restarting}>
          {restarting ? "restarting…" : "restart now"}
        </button>
      </Tipped>
    </div>
  );
}

/**
 * Whether this keypress is the row's commit — the commit button's condition, written once.
 *
 * The button is `disabled={!online || !dirty}`. Three of the four keyboard paths tested only the key,
 * so a stray Enter in a row nobody had changed sent a patch the button would have refused; the
 * credential row's comment records that same defect for that one control and fixed it there alone.
 * The predicate carries the button's `dirty` test so the two paths cannot drift apart again, and the
 * `multiline` test because a plain Enter in the prompt box is a newline, not a patch. `online` is not
 * tested here: every control that reaches this handler is `disabled={!online}`, so a disconnected
 * panel never fires a keydown at all.
 */
export function enterCommits(
  event: { key: string; ctrlKey: boolean; metaKey: boolean },
  multiline: boolean,
  dirty: boolean,
): boolean {
  if (event.key !== "Enter") return false;
  if (multiline && !(event.ctrlKey || event.metaKey)) return false;
  return dirty;
}

/**
 * Whether this notice is the answer to *this* row's patch.
 *
 * The two kinds name paths in different fields because they describe different things: an accepted
 * patch reports what moved in `changed` and what it staged for the next launch in `staged` (ADR-051),
 * and a refusal reports what it refused in `fields`. A notice that names neither belongs to another
 * row, or to another window, and a row that reacted to it would be undoing someone else's edit.
 */
export function noticeNamesRow(notice: SettingsNotice, path: string): boolean {
  return notice.kind === "updated"
    ? notice.changed.includes(path) || notice.staged.includes(path)
    : notice.fields.includes(path);
}

function SettingRow({
  row,
  online,
  notice,
  onPatch,
}: {
  row: SettingDescription;
  online: boolean;
  notice: SettingsNotice | null;
  onPatch: (patch: Record<string, unknown>) => void;
}) {
  const [section, field] = splitPath(row.path);
  // A switch, drawn as a switch. The box this row used to be asked the person to type the word
  // `true` into, which is how a settings panel ends up in a bug report: a boolean typed by hand
  // looks exactly like a boolean the process agreed to, and the two are not the same thing.
  const boolean = typeof row.value === "boolean";
  // Both of these come from the backend, not from a list kept here: `options` is read off the
  // `Literal` in the config schema, and `secret` is the settings service saying which fields it
  // masks. A page that decided on its own which fields are credentials would be one patch away
  // from printing a key.
  const options = row.options ?? [];
  // What the backend said about each option, for the rows where being accepted is not the same as
  // being usable here. Like `options` itself, this arrives with the row: the page does not know which
  // Whisper weights sit on this machine, and guessing would be the panel advertising a 1.5 GB
  // download as though it were a setting.
  const notes = row.option_notes ?? {};
  const secret = row.secret === true;
  // A refused path is not a control at all. `patchable` is the backend's word for it, and the only
  // alternative to honouring it is a box that saves a value nothing in this process can read.
  const patchable = row.patchable !== false;
  const waiting = row.has_pending === true;
  // What the box holds when nobody is editing it. For a staged row that is the *staged* value and
  // not the running one: the person's last word is what the next launch will use, and a box showing
  // the old value would offer to re-apply a change that is already waiting. The running value is not
  // hidden — it is in the caption under the control, and in the banner above.
  //
  // For a credential that is the empty string and never `row.value` — the backend sends `""` for
  // these, and this row refuses to read the field whatever arrives in it, because a key loaded into
  // a box in a webview is the exact leak the masking on the wire exists to prevent.
  //
  // A row whose value is a list of words — the wake and sleep words, the tool servers, the three
  // permission lists — is a box of comma-separated words, in both directions. It used to be a box of
  // JSON: the row showed `["maximus"]`, `parse` handed that string straight back, and pydantic
  // answered a string sent to a `tuple[str, ...]` with "Input should be a valid tuple". Measured
  // 2026-10-19 on the wake-word row: "not changed — invalid value — voice.wake_words: Input should
  // be a valid tuple", on the one interface built to change it. The comma spelling is not invented
  // here either: it is what `config.toml` writes for these fields, what `MAXIMUS_MCP_SERVERS` and
  // `MAXIMUS_ALLOWED_ORIGINS` already take, and what the backend's patch validator now accepts too.
  const list = isListRow(row);
  /*
   * One row in this panel holds prose rather than a word, a number or a switch, and it was drawn as
   * though it did not: the two-column grid gave the box the right-hand column of a 420 px drawer and
   * `apply` and `default` sat beside it inside that column, so the standing instruction — four
   * sentences, 474 characters in this build — arrived as a narrow strip of wrapped mono text three
   * lines deep. Asked to be made readable on 2026-11-01, and the class is what the CSS hangs it on:
   * the label above, the box across the whole row, and the two buttons stacked under it in the order
   * they are used — read, then `apply`, and `default` only if the reading was the problem.
   */
  const multiline = row.path === "system_prompt";
  // A row whose stored value is a placeholder is drawn from what the process actually uses, which the
  // backend sends as `effective`. The system prompt is that row: an empty prompt means "the built-in
  // wording", and this box used to show the empty string — a blank field standing in for four
  // sentences of standing instruction, so changing one word meant writing the whole prompt from
  // memory. `value` is still what a patch is compared against and what the caption under a
  // restart-required row prints, because an empty prompt really is the state "no override".
  const baseline = secret
    ? ""
    : formatSettingValue(waiting ? row.pending : (row.effective ?? row.value));
  // Null means the backend sent no way back, which it does only when the row is already on the value
  // this build ships with — so the button below cannot be drawn as a no-op.
  const restore = restorePatch(row, section, field);
  const [draft, setDraft] = useState<string>(baseline);
  const [editing, setEditing] = useState(false);
  /*
   * Why the last press sent nothing, kept against the exact text it was worked out from.
   *
   * A box that does not hold the kind of value its row describes produces no command at all,
   * so no `settings.rejected` frame can come back to explain it — the backend never learns the
   * button was pressed. Silence is the one answer this panel cannot give: the row going back to
   * what it said before reads as a click that worked. The pair is stored rather than the
   * sentence alone so that the line goes away the moment the box changes again, because it is a
   * report about the text that was sent and not a property of the row.
   */
  const [unsent, setUnsent] = useState<{ from: string; said: string } | null>(null);
  const dirty = editing && draft !== baseline;
  const shown = editing ? draft : baseline;

  /*
   * The row's own answer, and why the box waits for it before leaving the edit.
   *
   * `apply` used to end the edit on the way out of the send: `editing` went false the moment the patch
   * left, so the box repainted from `baseline` — what the process held *before* the patch — while the
   * patch was still in flight, and a `settings.rejected` naming this path left the person looking at
   * the old wording with the sentence they typed gone (and a typed key wiped outright by the
   * `setDraft("")` that used to sit in `apply`). The choice of which state is which is made here
   * rather than by restoring the draft on refusal: `editing` means "this box holds what the person
   * wrote", and it now stops meaning that only when a frame says the process has answered *this* row.
   * A refusal therefore keeps the draft exactly as typed — the fix-and-retry loop has something to
   * fix, and the button is still live over it — and an acceptance hands the box back to the value the
   * process reports. The `at` guard is because the notice outlives the answer: it stays on the panel
   * until dismissed, and a row that re-reacted to it on every render would keep kicking itself out of
   * an edit the person started afterwards.
   */
  const answered = useRef(0);
  useEffect(() => {
    if (notice === null || notice.at === answered.current) return;
    if (!noticeNamesRow(notice, row.path)) return;
    answered.current = notice.at;
    if (notice.kind !== "updated") return;
    setEditing(false);
    // A credential box empties once the process says it stored the key — not on the way out of
    // `apply`, which is what used to throw away a key the backend had refused. The value is stored
    // now and the row's answer to "is there one" is the `set` beside the box; leaving the typed key
    // on screen after that would keep a copy of it on screen for no reason at all.
    if (secret) setDraft("");
  }, [notice, row.path]);

  /*
   * The sentence the backend sent with the row, as a bubble under it. Two things point at the same
   * text: the CSS reveals it when any part of the row is hovered, and `aria-describedby` on the
   * control hands it to a screen reader when the control takes focus — which is why the bubble is in
   * the document always rather than built on hover.
   *
   * No help means an older backend, and an older backend gets no bubble. It does not get one written
   * here, because that is the second source the `HINTS` map used to be, and a page that explains a
   * setting the process did not explain is a page making claims about it.
   */
  const help = row.help ?? "";
  const helpId = tipId(row.path);
  const described = help ? helpId : undefined;
  // The commit button is the row's one irreversible-feeling act, and what it does differs by row:
  // over a live field it means "the process will use this now", over a restart-required one it means
  // "the next launch will". One label for both is the misunderstanding ADR-051 exists to remove, so
  // the bubble says which of the two this button is.
  const commitHelp = row.live
    ? "Sends what is in the box to the running process. It answers with what actually changed, and " +
      "the row shows the value the process holds — not what was typed."
    : "Writes this into the plan for the next launch. This process keeps running with the value it " +
      "started with, and nothing here restarts it: the button above does that, and only if you press it.";

  function apply() {
    const value = settingValue(row, draft);
    if (value === undefined) {
      setUnsent({
        from: draft,
        said:
          `the box holds ${draft.trim() === "" ? "nothing" : `"${draft.trim()}"`}, and this row ` +
          `takes ${
            typeof row.value === "number"
              ? "a number"
              : isMappingValue(row.value)
                ? "one JSON object, spelled the way the box shows it — braces and quotes and all"
                : "one of the values it offers"
          } — ` +
          `nothing was sent, and ${runningText(row)} is still what this process runs with.`,
      });
      return;
    }
    setUnsent(null);
    onPatch(section ? { [section]: { [field]: value } } : { [field]: value });
    // The edit is kept and the credential box is not emptied here: both wait for the row's answer in
    // the effect above. Ending the edit on the way out of the send is what used to lose the typed
    // wording — the box snapped back to the value the process held before the patch, and a refusal
    // never put it back.
  }

  /*
   * Back onto the value this build ships with. The *value* to send is the backend's, not this page's:
   * for the system prompt the way back is an empty string — "no override" — and the built-in wording
   * is resolved in the runtime, so a copy of it written here would be a second source free to disagree
   * with the one that actually opens a conversation. Leaving the edit is what makes the box repaint
   * from the answer rather than from whatever was typed into it.
   */
  function restoreDefault() {
    if (restore === null) return;
    onPatch(restore);
    setEditing(false);
    setUnsent(null);
  }

  /** Escape in a field abandons the edit; Escape in the panel closes the panel. */
  function revert() {
    setDraft(baseline);
    setEditing(false);
    setUnsent(null);
  }

  /*
   * The row is the host its own sentence hangs off, so the row is what gets measured: a sentence asked
   * for `below` a row near the bottom of this drawer is cut off by the drawer, which scrolls and clips.
   * `useTipPlacement` re-decides that against the drawer's box — see `components/InfoTip.tsx`.
   */
  const rowBox = useRef<HTMLDivElement | null>(null);
  const { place: helpPlace, shift: helpShift } = useTipPlacement(rowBox, "below");

  return (
    <div
      ref={rowBox}
      className={multiline ? "setting multiline" : "setting"}
      data-live={row.live}
      data-patchable={patchable}
      data-pending={waiting}
      data-path={row.path}
    >
      <label htmlFor={`s_${row.path}`}>
        {LABELS[row.path] ?? row.path}
        <span className="setting-source" title={`set by: ${row.source}`}>
          {SOURCE_LABEL[row.source]}
        </span>
      </label>

      {patchable ? (
        <div className="setting-edit">
          {row.path === "system_prompt" ? (
            <textarea
              id={`s_${row.path}`}
              aria-describedby={described}
              rows={8}
              placeholder={PLACEHOLDERS[row.path] ?? ""}
              value={shown}
              onChange={(event) => {
                setDraft(event.target.value);
                setEditing(true);
              }}
              onKeyDown={(event) => {
                // Enter adds a line here; the patch is Ctrl+Enter or the button — and only over a
                // change, which is the same test the button carries.
                if (enterCommits(event, multiline, dirty)) apply();
                if (event.key === "Escape") revert();
              }}
              disabled={!online}
            />
          ) : boolean ? (
            <span className="setting-toggle">
              <input
                type="checkbox"
                id={`s_${row.path}`}
                aria-describedby={described}
                checked={asBoolean(shown)}
                onChange={(event) => {
                  setDraft(event.target.checked ? "true" : "false");
                  setEditing(true);
                }}
                onKeyDown={(event) => {
                  if (enterCommits(event, multiline, dirty)) apply();
                  if (event.key === "Escape") revert();
                }}
                disabled={!online}
              />
              <span>{asBoolean(shown) ? "on" : "off"}</span>
            </span>
          ) : options.length > 0 ? (
            /*
             * A choice from a list the backend sent, not one written here. `llm.engine` and the two
             * voice engines are `Literal` fields in the schema, so the list arrives with the row and
             * a new engine in `config.py` shows up in this picker without a page being edited. The
             * current value is added when it is not in the list — which should not happen, and if it
             * does (a value from a config file this build no longer offers) a select that silently
             * displayed something else would be the panel lying about the process.
             */
            <select
              id={`s_${row.path}`}
              aria-describedby={described}
              value={shown}
              onChange={(event) => {
                setDraft(event.target.value);
                setEditing(true);
              }}
              onKeyDown={(event) => {
                if (enterCommits(event, multiline, dirty)) apply();
                if (event.key === "Escape") revert();
              }}
              disabled={!online}
            >
              {selectOptions(options, shown).map((option) => (
                <option key={option} value={option}>
                  {optionLabel(option, notes)}
                </option>
              ))}
            </select>
          ) : secret ? (
            /*
             * A credential is written, never read back. The box starts empty because the value never
             * arrives; the state beside it is the only thing this page is told — set, or not set.
             * Clearing is its own control rather than an empty box, because an empty box is what the
             * field already looks like and a patch nobody meant would be indistinguishable from one
             * nobody sent.
             */
            <span className="setting-secret">
              <input
                type="password"
                id={`s_${row.path}`}
                aria-describedby={described}
                autoComplete="off"
                spellCheck={false}
                placeholder={row.has_value ? "type to replace it" : "not set"}
                value={draft}
                onChange={(event) => {
                  setDraft(event.target.value);
                  setEditing(true);
                }}
                onKeyDown={(event) => {
                  // Enter here means "store what I typed", and an empty box is nothing typed.
                  // The commit button is disabled in exactly this case; the keyboard path used to
                  // skip that guard and send `""`, which is the patch the "clear" button below is
                  // the deliberate way to send — so a stray Enter in a field the person had only
                  // clicked into forgot a key they never meant to remove.
                  if (event.key === "Enter" && draft !== "") apply();
                  if (event.key === "Escape") revert();
                }}
                disabled={!online}
              />
              <span className="setting-secret__state">
                {row.has_value ? "set" : "not set"}
              </span>
              {row.has_value ? (
                <Tipped
                  id={tipId(`${row.path}.clear`)}
                  place="below-left"
                  text={
                    "Forgets the stored credential. It is its own button rather than an empty box: " +
                    "this field already looks empty, so an unwanted patch could not be told apart " +
                    "from one nobody sent."
                  }
                >
                  <button
                    type="button"
                    className="setting-secret__clear"
                    onClick={() =>
                      onPatch(section ? { [section]: { [field]: "" } } : { [field]: "" })
                    }
                    disabled={!online}
                  >
                    clear
                  </button>
                </Tipped>
              ) : null}
            </span>
          ) : (
            <input
              id={`s_${row.path}`}
              aria-describedby={described}
              placeholder={PLACEHOLDERS[row.path] ?? ""}
              value={shown}
              onChange={(event) => {
                setDraft(event.target.value);
                setEditing(true);
              }}
              onKeyDown={(event) => {
                if (enterCommits(event, multiline, dirty)) apply();
                if (event.key === "Escape") revert();
              }}
              disabled={!online}
            />
          )}
          {/* Two different promises, and the label has to pick the right one: a live row's value is
              in use the moment the backend answers, and a restart-required row's is only written.
              "apply" over the second is the misunderstanding this whole change exists to remove. */}
          <Tipped id={tipId(`${row.path}.commit`)} text={commitHelp} place="below-left">
            <button type="button" onClick={apply} disabled={!online || !dirty}>
              {row.live ? "apply" : "save"}
            </button>
          </Tipped>
          {/*
            The way back, and it is drawn only when the backend sent one — which it does only while the
            row is *off* the value this build ships with, so this button can never be a no-op. The
            system prompt is the row that needed it: once the box is filled with the wording in force,
            a person can edit from it, and then they need a route to the shipped text that is not
            "delete everything and hope empty means the same thing".
          */}
          {restore === null ? null : (
            <Tipped
              id={tipId(`${row.path}.restore`)}
              place="below-left"
              text={
                "Puts this row back on the value this build ships with. It is an ordinary patch: the " +
                "process answers with what actually changed, and the box shows what it holds."
              }
            >
              <button
                type="button"
                className="setting-restore"
                onClick={restoreDefault}
                disabled={!online}
              >
                default
              </button>
            </Tipped>
          )}
        </div>
      ) : (
        <div className="setting-locked">
          {/* A refused row still never prints a credential: none of the refused paths is one today,
              and the rule is here so that adding one to `REFUSED_FIELDS` cannot turn this line into
              the leak the rest of this file works to close. */}
          <output id={`s_${row.path}`} aria-describedby={described}>
            {secret ? (row.has_value ? "set" : "not set") : runningText(row)}
          </output>
          <span>not set from the panel</span>
        </div>
      )}

      {waiting ? (
        <p className="setting-pending">
          saved for the next launch — this process is still running with{" "}
          <b>{runningText(row)}</b>
        </p>
      ) : row.live ? null : (
        <p className="setting-pending setting-pending--quiet">
          {patchable
            ? `changing this is saved for the next launch — ${row.restart_reason ?? "it is decided when the process starts"}`
            : (row.restart_reason ?? "this is set in config.toml, not here")}
        </p>
      )}

      {unsent !== null && unsent.from === draft ? (
        <p className="setting-unsent">{unsent.said}</p>
      ) : null}

      {/* The backend's own sentence about why the value this row holds is not usable here yet — a
          Whisper size nobody has fetched, most often. It is not a refusal and it is not a failure:
          the value is saved, and the next launch will use it once the weights are on the machine.
          Amber for the same reason the captions above are amber, and it sits under them because the
          order a reader needs is "what is waiting", then "what is missing". */}
      {row.warning ? <p className="setting-warn">{row.warning}</p> : null}

      {/* The one thing a list box cannot show by itself: that the commas are the separator and not
          part of a word. Without it, "maximus, maximum" in a box is a guess about what gets stored. */}
      {list ? (
        <p className="setting-hint">
          one entry per comma — each phrase is used exactly as it is written here.
        </p>
      ) : null}

      {/*
        The bubble, last so it paints over whatever follows the row, and anchored to the row rather
        than to the control: a boolean's box is 16 px wide, and a pointer has to be somewhere in the
        row anyway to be wondering about it.
      */}
      {help ? <InfoTip id={helpId} text={help} place={helpPlace} shift={helpShift} /> : null}
    </div>
  );
}

/**
 * The rows in report order, bucketed by the first element of their path.
 *
 * A bucket exists only when at least one row landed in it, which is what lets a filter above this
 * point make a heading and an `llm` probe disappear without a line of code here knowing a filter
 * exists. Exported for the suite, which pins that property rather than trusting it: a section that
 * drew its heading over zero rows would be a heading about settings that are not there.
 */
export function groupBySection(settings: SettingDescription[]): [string, SettingDescription[]][] {
  const groups = new Map<string, SettingDescription[]>();
  for (const row of settings) {
    const [section] = splitPath(row.path);
    const key = section ?? "general";
    const bucket = groups.get(key);
    if (bucket) bucket.push(row);
    else groups.set(key, [row]);
  }
  return [...groups.entries()];
}

function splitPath(path: string): [string | undefined, string] {
  const index = path.lastIndexOf(".");
  return index === -1 ? [undefined, path] : [path.slice(0, index), path.slice(index + 1)];
}

/**
 * The rows this phrase picks out (ADR-143).
 *
 * A view, not a query: the array in and the array out are the same row objects, so a filtered row is
 * the row — same draft value, same staged change, same control — and no other half of the panel has
 * to know a filter exists. An empty phrase returns the input untouched, which is what keeps the
 * unfiltered panel the ordinary case rather than a special one.
 *
 * Every term has to match the *same* row. Measured in a window on 2026-11-04, over the 127 rows this
 * backend reports: `whisper` keeps six, and `whisper size` keeps two — the size picker, and the
 * recognition-model row, whose own sentence reads *"the local weights are chosen by the Whisper model
 * (size) row immediately below"*. The alternative — one row per term, unioned — answers "does this
 * panel contain the word size" instead, and keeps more than that.
 *
 * Exported for the vitest suite, which is where the match rule is worth pinning: the box itself is
 * three lines of markup, and everything that could be wrong about it is here.
 */
export function filterRows(rows: SettingDescription[], query: string): SettingDescription[] {
  const terms = foldText(query).split(/\s+/).filter(Boolean);
  if (terms.length === 0) return rows;
  return rows.filter((row) => {
    const haystack = foldText(searchText(row));
    return terms.every((term) => haystack.includes(term));
  });
}

/**
 * The words a row can be found by: its path, the label this page shows for it, the sentence the
 * backend sends, the choices a picker offers, and the placeholder this page shows in a text box.
 *
 * Two things are deliberately not here. `value` is not searched, because a search that matched
 * values would answer differently for a secret row — where no value ever arrives — than for every
 * other row, and a person cannot type a key they were never shown. `option_notes` is not searched
 * either: those sentences come from the backend looking at this disk, so `on this machine` would
 * match five rows and answer a question this box does not ask. If you want the size that has weights
 * here, the picker says so on each option; this box finds a row by its name.
 *
 * The placeholder is searched because it is a word on the row, in the same sense the label is. The
 * sentence that starts with it is worth knowing: the ask was a person reading `whisper-1` in a box and
 * looking for the sizes, and measured in a window, typing `whisper-1` finds that one row — not the
 * picker. What it finds instead is a row whose own sentence points at the picker, so the route from
 * the symptom to the setting is the phrase, then the row's sentence, then `whisper size`. Since
 * ADR-144 that route is one row long: the backend now emits the recognition rows together, so the
 * picker sits immediately below the row that reads `whisper-1`.
 */
function searchText(row: SettingDescription): string {
  const label = LABELS[row.path] ?? row.path;
  const placeholder = PLACEHOLDERS[row.path] ?? "";
  return [row.path, label, row.help ?? "", (row.options ?? []).join(" "), placeholder].join(" · ");
}

/**
 * Case and accents folded, so `Whisper`, `whisper` and `WHISPER` are one phrase and a typed `e`
 * finds `clé`. NFD, then every combining mark goes (`\p{M}`, so this is not a Latin-only trick): the
 * letter the mark was attached to survives, so `é` becomes `e` rather than nothing. A search box that
 * is stricter about typing than the rest of the page is a box people stop using.
 */
function foldText(text: string): string {
  return text
    .normalize("NFD")
    .replace(/\p{M}/gu, "")
    .toLowerCase();
}

/**
 * The value this process is running with, in words. `undefined` means the backend never described
 * this row, which is a different sentence from "it holds nothing" and gets different words: there is
 * no measurement here to report, and printing a plausible default is the failure the rest of this
 * file keeps refusing. A credential is named as stored or not stored, never as a value.
 *
 * Both halves of the pair read values through `describeSettingValue` rather than the box's own
 * `formatSettingValue`, and the difference is the value's shape. A mapping-valued row — the
 * `[mcp].classify` table since ADR-157 — is a set of decisions, and the box's spelling for it is the
 * JSON the field round-trips: measured 2026-11-09, the close-time ask over one staged classify table
 * printed 9 195 characters of that in a 430px box, which is the wall the person meant by "a kind of
 * log or a json file that appears on top of the window". The ask was right to appear; only its words
 * were wrong. A box that has to send the value back keeps the box's spelling — see `SettingRow`'s
 * draft, which still uses `formatSettingValue`, because that text is what the patch carries.
 */
export function runningText(row: SettingDescription): string {
  if (row.secret === true) return row.has_value ? "set" : "not set";
  if (row.value === undefined) return "not reported";
  return describeSettingValue(row.value) || "not set";
}

/**
 * The value the next launch will use. A credential's staged value never crosses this socket, so the
 * row says that a key is waiting without saying which one — the same rule the row's own box follows.
 */
export function pendingText(row: SettingDescription): string {
  if (row.secret === true) return "a credential";
  return describeSettingValue(row.pending) || "an empty value";
}

/**
 * The list to offer, with the current value added when the list does not contain it.
 *
 * That should not happen — the options come from the same schema the value was validated against.
 * When it does (a `config.toml` naming an engine this build no longer offers, say) a select that
 * quietly displayed the first entry instead would be the panel describing a setting it did not
 * have. Showing the odd value is the version that tells the truth, and the row's own hint then
 * explains why changing it is the way out.
 */
function selectOptions(options: string[], current: string): string[] {
  if (current === "" || options.includes(current)) return options;
  return [...options, current];
}

/**
 * What one choice reads as in the picker: the value the patch will send, then what the backend said
 * about using it here.
 *
 * The note is part of the label rather than a separate line because a `<select>` shows one line per
 * option — a note the reader only sees after choosing is a note that costs them a patch to read, and
 * the whole point of the Whisper sizes is that the person decides *before* saving which one this
 * machine can actually run. The value itself stays first and unadorned, because it is what the row
 * holds and what a test, a config file or a log line would name.
 */
function optionLabel(option: string, notes: Record<string, string>): string {
  const note = notes[option];
  return note ? `${option} — ${note}` : option;
}

// The text of a box becomes a value in `lib/settings-values.ts`, not here. It used to be a
// `parse` in this file, and the gap between it and the controls above is where
// `voice.wake_words` fell through: the row drew JSON, the function handed that string straight
// back, and the backend refused a string sent to a list of words.
