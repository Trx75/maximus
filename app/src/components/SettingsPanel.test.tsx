import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import {
  enterCommits,
  filterRows,
  groupBySection,
  noticeNamesRow,
  SettingsPanel,
} from "./SettingsPanel";
// The stylesheet as text, through Vite's `?raw` import — the only way this suite can read a rule it
// cannot render. There is no CSS engine and no jsdom here, so the geometry the ask was about has to be
// asserted where it is written.
import themeCss from "../styles/theme.css?raw";
// The panel's own source, for the same reason: a keydown handler this suite cannot fire, and an `apply`
// whose whole defect is which lines it used to contain, are both asserted where they are written.
import panelSource from "./SettingsPanel.tsx?raw";
import { tipId } from "./InfoTip";
import type { LlmTested, RagTested, SettingDescription } from "../lib/protocol";
import type { SettingsNotice } from "../state/reducer";
import { duplicateTooltipIds, untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — the same reason as `JobsPanel.test.tsx`: there is no
 * jsdom in this project's test setup. What is under test here is which control the panel emits for
 * which kind of field, what it puts inside it, and what it refuses to put anywhere in the document.
 *
 * What a control *sends* is asserted in `lib/settings-values.test.ts`, over the one function every
 * control goes through on its way to the patch. That half used to be left to the backend's wire
 * tests, and the division is precisely where `voice.wake_words` fell through: those tests sent a
 * list, the page sent a string, and both suites were green.
 */
function render(
  rows: SettingDescription[],
  online = true,
  restarting = false,
  probe: {
    llmTest?: LlmTested | null;
    llmTesting?: boolean;
    ragTest?: RagTested | null;
    ragTesting?: boolean;
  } = {},
): string {
  return renderToStaticMarkup(
    <SettingsPanel
      settings={rows}
      notice={null}
      restarting={restarting}
      tools={null}
      llmTest={probe.llmTest ?? null}
      llmTesting={probe.llmTesting ?? false}
      ragTest={probe.ragTest ?? null}
      ragTesting={probe.ragTesting ?? false}
      online={online}
      onPatch={vi.fn()}
      onRestart={vi.fn()}
      onTestLlm={vi.fn()}
      onTestRag={vi.fn()}
      onDismissNotice={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

function row(over: Partial<SettingDescription> & { path: string }): SettingDescription {
  return { value: "", source: "default", live: true, ...over };
}

/**
 * The rows the panel drew, without the chrome around them.
 *
 * A search box now sits at the top of the drawer, and it is an `<input>` (ADR-143), so a
 * document-wide `not.toContain("<input")` no longer says anything about *a row*. What those
 * assertions mean is: this field gets a picker, this one gets a box, and a path no patch may name
 * gets nothing at all. So they read the markup from the first `<section>` on, which is where a row's
 * control lives — the header, the filter box and the closing paragraph are outside it.
 */
function drawnRows(html: string): string {
  const start = html.indexOf("<section");
  // A test that calls this is asserting something is *absent* from the rows, so an empty slice would
  // pass it for the wrong reason: no sections means no rows were drawn at all.
  expect(start).toBeGreaterThan(-1);
  return html.slice(start);
}

/** A restart-required row, as the backend describes one: editable, with the reason attached. */
function restartRow(over: Partial<SettingDescription> & { path: string }): SettingDescription {
  return row({ live: false, restart_reason: "the log handler is open", ...over });
}

const ENGINE_OPTIONS = ["strata", "anthropic", "openai", "ollama", "custom"];

/**
 * The sentence the backend sends for `llm.engine`, copied from `backend/maximus/settings_help.py`.
 *
 * Copied rather than imported because the two halves of this product are separate builds and there is
 * no shared module between them. The backend test suite asserts every described path carries a
 * sentence; this file asserts what the panel does with one when it arrives.
 */
const ENGINE_HELP =
  "Which server answers. Strata is the local server this product was built against; Anthropic and " +
  "OpenAI are cloud APIs, so choosing one sends your conversation to that company. Ollama and custom " +
  "run on an address you name. The change lands on the next turn — an answer being written now keeps " +
  "the engine it started on.";

describe("the settings panel: choosing an engine", () => {
  it("offers the engine names the backend sent, as a choice and not a text box", () => {
    // The list is read off the `Literal` in the config schema, so the panel cannot offer an engine
    // the process would refuse, and cannot omit one the process accepts. A new engine in
    // `config.py` appears here without this file being edited.
    const html = render([row({ path: "llm.engine", value: "strata", options: ENGINE_OPTIONS })]);
    expect(html).toContain("<select");
    for (const engine of ENGINE_OPTIONS) {
      expect(html).toContain(`>${engine}<`);
    }
    // The rows, not the document: the drawer's own search box is an input, and it is not this row's
    // control. What is under test is that a field the schema constrains gets a picker and no box.
    expect(drawnRows(html)).not.toContain("<input");
  });

  it("marks the engine the process is actually on", () => {
    const html = render([row({ path: "llm.engine", value: "ollama", options: ENGINE_OPTIONS })]);
    const selected = html.match(/<option value="([^"]+)" selected/);
    expect(selected?.[1]).toBe("ollama");
  });

  it("shows a value the list does not offer instead of displaying the first entry", () => {
    // Should not happen — the options come from the same schema the value was validated against.
    // When it does (a `config.toml` naming an engine this build no longer offers), a select that
    // quietly showed `strata` would be the panel describing a setting it does not have.
    const html = render([row({ path: "llm.engine", value: "llama.cpp", options: ENGINE_OPTIONS })]);
    expect(html).toContain(">llama.cpp<");
    expect(html.match(/<option value="([^"]+)" selected/)?.[1]).toBe("llama.cpp");
  });

  it("gives the voice engines the same pickers, from their own lists", () => {
    // Anthropic is absent from these two because it serves no audio, and that is the schema's
    // decision rather than a list kept here.
    const html = render([
      row({ path: "voice.tts_engine", value: "system", options: ["system", "openai", "none"] }),
      row({
        path: "voice.asr_engine",
        value: "auto",
        options: ["auto", "system", "whisper", "openai", "none"],
      }),
    ]);
    expect(html.match(/<select/g)).toHaveLength(2);
    expect(html).toContain(">whisper<");
    expect(html).not.toContain(">anthropic<");
  });

  it("leaves a field the schema does not constrain a text box", () => {
    // `llm.base_url` takes any address, so it gets a box — and the box names the default an empty
    // value means, because "empty" is a real state here and not a blank someone forgot.
    const html = render([row({ path: "llm.base_url", value: "", options: [] })]);
    expect(html).not.toContain("<select");
    expect(html).toContain('placeholder="the endpoint that engine uses"');
  });

  it("says what choosing a cloud engine costs, in the bubble over the row", () => {
    // The person picks the engine here and meets the consequence somewhere else, so the row has to
    // carry the cost. It no longer carries a sentence this file wrote: the words arrive with the row
    // as `help`, from the one table the settings page of the help site is generated from. What is
    // under test is that the panel puts the backend's sentence where both a pointer and a keyboard
    // reach it — a hover-only paragraph is a cost a keyboard user never pays attention to.
    const html = render([
      row({
        path: "llm.engine",
        value: "strata",
        options: ENGINE_OPTIONS,
        help: ENGINE_HELP,
      }),
    ]);
    expect(html).toContain("sends your conversation to that company");
    expect(html).toContain('role="tooltip"');
    // The control names its own bubble, which is what puts the sentence in the accessibility tree.
    // The id is asked for, not spelled: it is derived from a path that carries a dot, and the
    // derivation is deliberately one-to-one (`llm.engine` and `llm_engine` are different settings and
    // must not end up sharing one bubble). Spelling the id here would pin a spelling this file does
    // not own, and would break the day the derivation changes for a reason that has nothing to do
    // with this row.
    const bubble = tipId("llm.engine");
    expect(html).toContain(`aria-describedby="${bubble}"`);
    expect(html).toContain(`id="${bubble}"`);
  });

  it("invents no sentence of its own about a setting", () => {
    // This panel used to keep a `HINTS` map with prose for nine paths, written by whoever noticed the
    // row needed explaining. Two sources describing one setting is how they start disagreeing, and the
    // backend now answers that question for every path it describes. A row that arrives with nothing
    // to say therefore gets no bubble — rather than one this page made up about a process it cannot
    // inspect.
    const html = render([row({ path: "llm.temperature", value: 0.2 })]);
    // Asked for, not spelled — and here it matters more than in the test above. A spelled id would
    // pass for the wrong reason the moment the derivation changed: the bubble this row must not get
    // is the one this row's *own path* would name, whatever that id turns out to be.
    const bubble = tipId("llm.temperature");
    expect(html).not.toContain(`id="${bubble}"`);
    expect(html).not.toContain(`aria-describedby="${bubble}"`);
  });
});

describe("the settings panel: a choice whose options are not all usable here", () => {
  const SIZES = ["tiny", "base", "small", "medium", "large-v3"];
  const NOTES: Record<string, string> = {
    tiny: "on this machine",
    base: "on this machine",
    small: "not downloaded (~484 MB)",
    medium: "not downloaded (~1.5 GB)",
    "large-v3": "not downloaded (~3.1 GB)",
  };

  it("marks each size with what the backend found on this machine", () => {
    // The list of sizes comes from the schema and the notes come from a directory walk, so the panel
    // can offer all five without pretending this machine has all five. A picker of bare names would
    // offer a 1.5 GB download exactly like it offered a setting.
    const html = render([
      restartRow({
        path: "voice.whisper_model",
        value: "base",
        options: SIZES,
        option_notes: NOTES,
      }),
    ]);
    expect(html.match(/<option/g)).toHaveLength(5);
    expect(html).toContain("medium — not downloaded (~1.5 GB)");
    expect(html).toContain("base — on this machine");
  });

  it("sends the size, never the note", () => {
    // The note is part of the label and nothing else: the value the patch carries, and the value a
    // `config.toml` would name, stay the bare size.
    const html = render([
      restartRow({
        path: "voice.whisper_model",
        value: "medium",
        options: SIZES,
        option_notes: NOTES,
      }),
    ]);
    const selected = html.match(/<option value="([^"]+)" selected/);
    expect(selected?.[1]).toBe("medium");
    expect(html).not.toContain('value="medium — not downloaded (~1.5 GB)"');
  });

  it("prints the backend's warning under the row, and only when there is one", () => {
    const warning =
      "the next launch would use Whisper medium: no weights for 'medium' under D:\\data — " +
      "fetch them with: uv run --project backend python scripts/fetch-asr-model.py medium " +
      "(~1.5 GB). until they are there, speech input keeps using the recogniser Windows has installed";
    const warned = render([
      restartRow({
        path: "voice.whisper_model",
        value: "base",
        pending: "medium",
        has_pending: true,
        options: SIZES,
        option_notes: NOTES,
        warning,
      }),
    ]);
    expect(warned).toContain('class="setting-warn"');
    expect(warned).toContain("fetch them with: uv run");

    // The same row with nothing missing gets no warning block at all — an empty one would be a
    // caption about nothing, which is the failure this panel keeps refusing.
    const clean = render([
      restartRow({
        path: "voice.whisper_model",
        value: "base",
        options: SIZES,
        option_notes: NOTES,
      }),
    ]);
    expect(clean).not.toContain("setting-warn");
  });

  it("leaves a row the backend said nothing about a plain list of values", () => {
    // `option_notes` is optional on the wire, and an older backend sends none. The picker still
    // works; it just has nothing to add, and adding a dash and a blank would be the panel inventing
    // a fact it was never told.
    const html = render([row({ path: "voice.asr_engine", value: "auto", options: ["auto", "none"] })]);
    expect(html).toContain(">auto<");
    expect(html).toContain(">none<");
  });
});

describe("the settings panel: a setting that needs a restart", () => {
  it("gives a restart-required row a control, and calls it a save rather than an apply", () => {
    // The row used to be an `<output>` with "needs a restart" beside it. That made the setting
    // visible and unchangeable, and the only way to learn what the panel had refused was to edit
    // config.toml and wonder why nothing happened. The control is now a real one; what it promises
    // is what changed — the button writes a plan instead of moving a running process.
    const html = render([restartRow({ path: "logging.level", value: "INFO" })]);
    expect(html).toContain('data-patchable="true"');
    expect(drawnRows(html)).toContain("<input");
    expect(html).toContain(">save<");
    expect(html).not.toContain("needs a restart");
    expect(html).toContain("the log handler is open");
  });

  it("leaves a path no patch may name at all without a control, and says where it is set", () => {
    const html = render([
      row({
        path: "server.bind_host",
        value: "127.0.0.1",
        live: false,
        patchable: false,
        restart_reason:
          "who can reach this process is set in config.toml before the socket is bound, " +
          "and never by the panel",
      }),
    ]);
    expect(html).toContain('data-patchable="false"');
    expect(html).toContain("not set from the panel");
    expect(html).toContain("before the socket is bound");
    // The rows again: this asserts the row got no control, not that the drawer has no text field.
    expect(drawnRows(html)).not.toContain("<input");
    expect(html).not.toContain(">save<");
  });

  it("shows both halves of a staged row: what is running, and what the next launch will use", () => {
    // One value on screen was the whole misunderstanding. The box holds the person's last word, and
    // the caption under it names the value this process is still running with.
    const html = render([
      restartRow({ path: "dream.enabled", value: false, pending: true, has_pending: true }),
    ]);
    expect(html).toContain('data-pending="true"');
    expect(html).toContain(">on<");
    expect(html).toContain("saved for the next launch");
    expect(html).toContain("this process is still running with");
    expect(html).toContain("<b>false</b>");
  });

  it("offers the restart once, naming every waiting setting and both of its values", () => {
    // The banner lists the set the next launch will adopt, not the patch that just landed: a change
    // staged an hour ago, or staged in another window, belongs to the same decision.
    const html = render([
      restartRow({ path: "logging.level", value: "INFO", pending: "DEBUG", has_pending: true }),
      restartRow({ path: "dream.enabled", value: false, pending: true, has_pending: true }),
      row({ path: "llm.model", value: "gpt-not-waiting" }),
    ]);
    expect(html).toContain("2 settings waiting for a restart");
    expect(html).toContain(">INFO<");
    expect(html).toContain(">DEBUG<");
    expect(html).toContain(">restart now<");
    expect(html.match(/<li/g)).toHaveLength(2);
  });

  it("turns the offer into a statement once the process has been told to restart", () => {
    // The socket is about to close for a reason the person chose. Left to the connection layer this
    // is "socket closed (1006)" and a retry; the frame the backend sends first is what makes the
    // panel say what is actually happening, and stop offering to do it again.
    const html = render(
      [restartRow({ path: "logging.level", value: "INFO", pending: "DEBUG", has_pending: true })],
      true,
      true,
    );
    expect(html).toContain(">restarting<");
    expect(html).toContain("This window reconnects on its own");
    expect(html).toContain("disabled");
    expect(html).not.toContain(">restart now<");
  });

  it("puts the offer away when nothing is waiting", () => {
    // Putting a row back to what the process already runs with withdraws the plan, and the banner
    // goes with it — no discard control, because there is nothing left to discard.
    const html = render([restartRow({ path: "logging.level", value: "DEBUG" })]);
    expect(html).not.toContain("waiting for a restart");
    expect(html).not.toContain("restart now");
  });

  it("never prints a staged credential, in the row or in the banner", () => {
    const html = render([
      restartRow({
        path: "llm.api_key",
        value: "",
        secret: true,
        has_value: true,
        pending: "sk-staged",
        has_pending: true,
      }),
    ]);
    expect(html).not.toContain("sk-staged");
    expect(html).toContain("a credential");
    expect(html).toContain("waiting for a restart");
  });
});

describe("the settings panel: a credential", () => {
  const KEY = row({
    path: "llm.api_key",
    value: "",
    secret: true,
    has_value: true,
    help:
      "The credential for a cloud engine. It is stored in settings.json under the data dir in plain " +
      "text — that file is the only place this build can remember a value across launches — and it is " +
      "never sent back to this page or written to a log line.",
  });

  it("writes a box that never holds the value", () => {
    const html = render([KEY]);
    expect(html).toContain('type="password"');
    // React puts a controlled input's value in the markup, so an empty attribute is the proof
    // that nothing was loaded into the box.
    for (const input of html.match(/<input[^>]*>/g) ?? []) {
      expect(input).not.toMatch(/value="[^"]/);
    }
  });

  it("keeps a credential out of the document even if a frame ever carried one", () => {
    // The backend masks these fields, and this asserts the panel's own half of that: the value is
    // not printed as a value, an attribute, a title or a placeholder, whatever arrives in it.
    const html = render([row({ path: "llm.api_key", value: "sk-leaked", secret: true, has_value: true })]);
    expect(html).not.toContain("sk-leaked");
    expect(html).toContain("set");
  });

  it("says whether one is stored, and offers to remove it only when there is one", () => {
    const stored = render([KEY]);
    expect(stored).toContain('class="setting-secret__state">set<');
    expect(stored).toContain(">clear<");

    const absent = render([row({ path: "llm.api_key", value: "", secret: true, has_value: false })]);
    expect(absent).toContain('class="setting-secret__state">not set<');
    expect(absent).not.toContain(">clear<");
    expect(absent).toContain('placeholder="not set"');
  });

  it("names the key as a stored thing, not as a blank field", () => {
    // The hint is the disclosure: a key set here goes into settings.json in plain text, and the
    // panel says so rather than letting the word "key" imply a vault.
    const html = render([KEY]);
    expect(html).toContain("engine API key");
    expect(html).toContain("never sent back to this page");
    expect(html).toContain("plain text");
  });
});

describe("the settings panel: a list of words", () => {
  // Seven rows are like this: the wake and sleep phrases, the two tool-server lists and the three
  // permission lists. All of them are a `tuple[str, ...]` in the schema, and until 2026-10-19 all
  // seven were a box of JSON that sent its contents back as one string — which is how the panel
  // came to answer the wake word with "not changed — invalid value — voice.wake_words: Input should
  // be a valid tuple".

  it("shows the words, not the JSON around them", () => {
    const html = render([row({ path: "voice.wake_words", value: ["maximus"] })]);
    expect(html).toContain('value="maximus"');
    expect(html).not.toContain("[&quot;");
    // And the box says what the commas mean, because "maximus, maximum" in a text field is otherwise
    // a guess about what gets stored.
    expect(html).toContain("one entry per comma");
  });

  it("shows several phrases the way config.toml writes them", () => {
    const html = render([
      row({ path: "voice.sleep_words", value: ["merci maximus", "thank you maximus"] }),
    ]);
    expect(html).toContain('value="merci maximus, thank you maximus"');
  });

  it("gives a list row that ships empty an empty box, and a save rather than an apply", () => {
    // `permissions.allow` starts empty, and it is restart-staged: the same marshalling has to work
    // for a value that waits for the next launch, or the fix only covers the rows that are live.
    const html = render([restartRow({ path: "permissions.allow", value: [] })]);
    expect(html).toContain('value=""');
    expect(html).toContain(">save<");
    expect(html).toContain("one entry per comma");
  });

  it("puts a staged list in the box and the running one under it", () => {
    const html = render([
      restartRow({
        path: "mcp.servers",
        value: ["playwright"],
        pending: ["playwright", "filesystem"],
        has_pending: true,
      }),
    ]);
    expect(html).toContain('value="playwright, filesystem"');
    expect(html).toContain("saved for the next launch");
    expect(html).toContain("<b>playwright</b>");
  });
});

describe("the settings panel: the standing instruction to the model", () => {
  // `system_prompt` is the one row whose stored value is only a placeholder: empty means "the wording
  // this build ships with", which is six sentences the page has never seen. The box used to show the
  // empty string, so editing one word meant writing the whole prompt from memory — and once the box
  // holds the real text, going back needs a route that is not "delete it all and hope empty means the
  // same thing". The backend sends both halves: `effective` is what the process uses, `restore` is the
  // patch that gets back there, and it sends `restore` only while one is needed.

  const BUILTIN = "You are Maximus, a local assistant. Be precise, calm and concise.";

  it("fills the box with the wording in force, not with the empty override", () => {
    const html = render([row({ path: "system_prompt", value: "", effective: BUILTIN })]);
    // A textarea's content is its children in static markup, so this is the text in the box.
    expect(html).toContain(BUILTIN);
    // And the placeholder stays, because it is what the box says while a person is typing into an
    // override they have cleared.
    expect(html).toContain('placeholder="the built-in prompt"');
  });

  it("offers the way back only while the row is off the built-in wording", () => {
    const overridden = render([
      row({
        path: "system_prompt",
        value: "Answer in French.",
        source: "settings",
        effective: "Answer in French.",
        restore: "",
      }),
    ]);
    expect(overridden).toContain('class="setting-restore"');
    // `>default</button>` and not `>default<`: the source label beside the row's name prints the word
    // "default" too, and a span is not the control.
    expect(overridden).toContain(">default</button>");

    // The same row with nothing to undo: the backend sent no `restore`, so a button that would patch
    // the row to what it already is cannot be drawn.
    const atBuiltIn = render([row({ path: "system_prompt", value: "", effective: BUILTIN })]);
    expect(atBuiltIn).not.toContain("setting-restore");
    expect(atBuiltIn).not.toContain(">default</button>");
  });

  it("draws the box an older backend described out of the value it did send", () => {
    // `effective` and `restore` are additions to the frame, not requirements of it. A panel talking to
    // a backend that sends neither behaves exactly as it did before: the box holds `value`, and there
    // is no control whose payload this page would have to invent.
    const html = render([row({ path: "system_prompt", value: "Answer in French." })]);
    expect(html).toContain("Answer in French.");
    expect(html).not.toContain("setting-restore");
  });

  it("gives the box the width of the row and puts its buttons underneath it", () => {
    // The ask was readability: the standing instruction is six sentences, and the row used to draw it
    // in the right-hand column of a two-column grid with `apply` and `default` eating part of that
    // column. The class is what the stylesheet hangs the one-column layout on, and the button order in
    // the markup is the order the column paints them in — read, then `apply`, then `default`.
    const html = render([
      row({
        path: "system_prompt",
        value: "Answer in French.",
        source: "settings",
        effective: "Answer in French.",
        restore: "",
        help: "What the model is told before every answer.",
      }),
    ]);
    expect(html).toContain('class="setting multiline"');
    expect(html.indexOf(">apply</button>")).toBeLessThan(html.indexOf(">default</button>"));

    // And nothing about the row a one-line value uses. The layout is this row's, not the panel's.
    const ordinary = render([row({ path: "llm.model", value: "gpt-4o", help: "Which model answers." })]);
    expect(ordinary).toContain('class="setting"');
    expect(ordinary).not.toContain("setting multiline");
  });

  it("keeps the rules that do it in the stylesheet, by name", () => {
    // A rendered-string test can see the class and the button order but not the geometry, and the
    // geometry is the whole ask. So the two rules that produce it are asserted where they live: a
    // restyle that puts the buttons back inline fails here instead of quietly making the box narrow
    // again.
    expect(themeCss).toMatch(/\.setting\.multiline\s*{[^}]*grid-template-columns:\s*minmax\(0, 1fr\)/);
    expect(themeCss).toMatch(
      /\.setting\.multiline \.setting-edit\s*{[^}]*flex-direction:\s*column/,
    );
    expect(themeCss).toMatch(/\.setting\.multiline \.setting-edit textarea\s*{[^}]*width:\s*100%/);
  });
});

describe("the settings panel: what time the app thinks it is (ADR-136)", () => {
  // `[clock]` is two rows: a zone name and a one-hour switch. The panel's job is the control each one
  // needs — a box for a name this page cannot validate, a switch for the hour — and the labels, which
  // are the only prose in this file that is not the backend's. What the zone means is written by
  // `settings_help.py` and arrives with the row; the placeholder is here because an empty box has to
  // say what empty does.

  const ZONE = row({
    path: "clock.timezone",
    help: "The zone this process reads its wall clock in.",
  });
  const HOUR = row({
    path: "clock.daylight_saving",
    value: false,
    help: "One hour ahead of whatever that zone answers.",
  });

  it("draws a box for the zone and a switch for the hour", () => {
    const html = render([ZONE, HOUR]);
    expect(html).toContain('id="s_clock.timezone"');
    expect(html).toContain('id="s_clock.daylight_saving"');
    expect(html).toContain('class="setting-toggle"');
    // The panel's own two words, and the sentence that says what an empty box means.
    expect(html).toContain("time zone");
    expect(html).toContain("daylight saving");
    // The apostrophe arrives escaped, because that is what React does to an attribute — asserted in the
    // form the document holds rather than in the form the source spells, so the test says what a person
    // reading the drawer actually sees.
    expect(html).toContain("placeholder=\"this machine&#x27;s zone\"");
  });

  it("offers the way back on a clock row only while it is off what this build ships with", () => {
    const off = render([
      { ...ZONE, value: "Asia/Tokyo", source: "settings", restore: "" },
      { ...HOUR, value: true, source: "settings", restore: false },
    ]);
    expect(off.match(/class="setting-restore"/g)).toHaveLength(2);

    const shipped = render([ZONE, HOUR]);
    expect(shipped).not.toContain("setting-restore");
  });
});

describe("the settings panel: the keyboard, and the row's own answer", () => {
  // Two ways a row could do something the commit button refuses. The button is
  // `disabled={!online || !dirty}`; three of the four keyboard paths tested only the key, so a stray
  // Enter in a row nobody had changed sent a patch the button would have refused — the credential
  // row's comment records that defect for that one control and fixed it there alone. And `apply` ended
  // the edit on the way out of the send, so a refusal repainted the box from the value the process
  // held *before* the patch, and the sentence the person typed was gone.
  //
  // There is no jsdom here, so the rules are asserted as the functions the call sites now share, and
  // the call sites are pinned in the source — the division `?raw` already makes for the stylesheet.

  const enter = { key: "Enter", ctrlKey: false, metaKey: false };

  it("commits from the keyboard only when the commit button would be enabled", () => {
    // A row nobody changed: Enter does nothing, exactly like the disabled button.
    expect(enterCommits(enter, false, false)).toBe(false);
    // A row the person changed: Enter is the commit.
    expect(enterCommits(enter, false, true)).toBe(true);
    // The prompt box takes a plain Enter as a newline; only Ctrl/Meta commits, and only over a change.
    expect(enterCommits(enter, true, true)).toBe(false);
    expect(enterCommits({ ...enter, ctrlKey: true }, true, true)).toBe(true);
    expect(enterCommits({ ...enter, metaKey: true }, true, true)).toBe(true);
    expect(enterCommits({ ...enter, metaKey: true }, true, false)).toBe(false);
    // Any other key is not a commit whatever else is true.
    expect(enterCommits({ key: "a", ctrlKey: false, metaKey: false }, false, true)).toBe(false);
  });

  it("routes every keyboard commit through that one predicate", () => {
    // The shape of the defect was `if (event.key === "Enter") apply();`, at three sites. The shape of
    // the fix is one shared call at all four — the credential row's own guard excepted, because it
    // tests `draft !== ""` for the reason its comment gives and that row is not this defect.
    expect(panelSource).not.toMatch(/event\.key === "Enter"\) apply\(\)/);
    expect(panelSource.match(/if \(enterCommits\(event, multiline, dirty\)\) apply\(\);/g)).toHaveLength(
      4,
    );
  });

  it("names the row's own answer, and only that row's", () => {
    const notice = (over: Partial<SettingsNotice>): SettingsNotice => ({
      kind: "updated",
      changed: [],
      staged: [],
      persisted: true,
      reason: "",
      fields: [],
      at: 1_000,
      ...over,
    });
    // An accepted patch names what moved in `changed` and what it staged for the next launch in
    // `staged`; a restart-required row is answered by the second, and it is still that row's answer.
    expect(noticeNamesRow(notice({ changed: ["llm.model"] }), "llm.model")).toBe(true);
    expect(noticeNamesRow(notice({ staged: ["logging.level"] }), "logging.level")).toBe(true);
    // A refusal names what it refused in `fields`.
    expect(
      noticeNamesRow(notice({ kind: "rejected", fields: ["llm.max_tokens"] }), "llm.max_tokens"),
    ).toBe(true);
    // Another row's answer, and a refusal that names no field at all, are not this row's answer.
    expect(noticeNamesRow(notice({ changed: ["llm.engine"] }), "llm.model")).toBe(false);
    expect(noticeNamesRow(notice({ kind: "rejected", fields: [] }), "llm.model")).toBe(false);
  });

  it("holds the typed wording until the row's answer arrives", () => {
    // `apply` used to end the edit and empty a credential box on the way out of the send. Both now
    // wait for the notice that names the row's path, so the two lines that lost the wording are
    // pinned out of `apply`, and the answer — not the send — is what ends the edit.
    const applyBody = /function apply\(\) \{([\s\S]*?)\n  \}/.exec(panelSource)?.[1] ?? "";
    expect(applyBody).not.toBe("");
    expect(applyBody).not.toContain("setEditing(false)");
    expect(applyBody).not.toContain('setDraft("")');
    expect(panelSource).toContain("noticeNamesRow(notice, row.path)");
  });

  it("names the JSON spelling when a mapping row's box holds words (A6, 2026-11-12 audit)", () => {
    // The unsent sentence's fallback - "one of the values it offers" - became reachable from a
    // mapping row the moment `settingValue` started answering undefined for a box that spells no
    // JSON, and a row that offers no values would have been describing itself wrongly. The row now
    // says the spelling its box actually shows, off the same one reading the send uses.
    expect(panelSource).toContain('"one JSON object, spelled the way the box shows it');
    expect(panelSource).toContain("isMappingValue(row.value)");
  });
});

describe("the settings panel: a box that narrows the rows (ADR-143)", () => {
  // The fixtures are the rows that produced the ask. The person reading the panel saw a box holding
  // `whisper-1` four rows down and a size picker thirty rows further down, in the same section, and
  // asked where the sizes were. Nothing was missing and nothing was broken: the panel had no way to
  // jump between the settings it had already been given. (ADR-144 closed the distance from the other
  // end — the backend now emits those two rows next to each other — which is why these fixtures are
  // kept: the phrase rule has to hold whether the rows are neighbours or not.) So every phrase below
  // is one a person could plausibly type at that screen, and the rule under test is which rows that
  // phrase selects.
  // Both help sentences below are copied from `backend/maximus/settings_help.py`, and both are copied
  // rather than written. It matters twice over: the pair is what makes the live panel answer
  // `whisper size` with **two** rows instead of one, because the recognition row's sentence uses both
  // words while pointing at the picker; and since ADR-144 the two sentences name each other ("the row
  // above asks a server for a model *name*"), which is only true of the fixtures if they are the real
  // ones. A fixture invented here would let this suite pass on a panel that does not exist.
  // `scripts/settings-filter-probe.mjs` measures the same phrase against a running backend and
  // reported 2 of 127; the assertions below are the rule that produces that number.
  const SIZE_HELP =
    "Which Whisper model this machine loads, smallest first, each one marked with whether its " +
    "weights are here. Bigger hears more and answers more slowly. Nothing is downloaded by itself: " +
    "a size marked as missing needs the weights fetched, or copied into the models folder on a " +
    "portable build. The row above asks a server for a model *name*; this one picks weights on " +
    "this machine.";
  const SIZE = row({
    path: "voice.whisper_model",
    value: "base",
    options: ["tiny", "base", "small", "medium", "large-v3"],
    option_notes: { base: "on this machine", "large-v3": "1.5 GB, not on this machine" },
    help: SIZE_HELP,
  });
  const ASR_HELP =
    "Which model the recognition server is asked for. It names a model on that server, not a size " +
    "on this machine — the local weights are chosen by the Whisper model (size) row immediately " +
    "below.";
  const ASR = row({ path: "voice.asr_model", value: "whisper-1", help: ASR_HELP });
  const ZONE = row({
    path: "clock.timezone",
    help: "Which zone the app stamps its own timestamps with.",
  });
  // A path with no entry in `LABELS`: the panel shows its path, so the path is the only words this
  // page owns for it — and the only ones a search can use, which is what makes it worth a fixture.
  const FILE = row({ path: "logging.file", help: "Where the log goes." });
  const ALL = [SIZE, ASR, ZONE, FILE];
  const paths = (rows: SettingDescription[]): string[] => rows.map((each) => each.path);

  it("finds a row by the words it is shown by, and by nothing else", () => {
    // Five sources, one rule: if the person can read it on the row, the row is findable by it.
    // Two rows for `whisper size`, and the second is not an accident: it is found by its *sentence*,
    // which uses both words to point at the first. The window run reports the same pair, 2 of 127.
    expect(paths(filterRows(ALL, "whisper size"))).toEqual(["voice.whisper_model", "voice.asr_model"]);
    expect(paths(filterRows(ALL, "recognition"))).toEqual(["voice.asr_model"]); // also a label
    expect(paths(filterRows(ALL, "logging.file"))).toEqual(["logging.file"]); // the path
    expect(paths(filterRows(ALL, "large-v3"))).toEqual(["voice.whisper_model"]); // a choice on offer
    expect(paths(filterRows(ALL, "whisper-1"))).toEqual(["voice.asr_model"]); // the placeholder
    expect(paths(filterRows(ALL, "portable"))).toEqual(["voice.whisper_model"]); // its own sentence
    // The labels, since ADR-144 renamed both rows for the confusion this one caused. Typing the
    // picker's own label answers with the pair, and that is the backend's doing rather than a hole in
    // the rule: the recognition row's sentence quotes the label verbatim — "the Whisper model (size)
    // row" — so the two rows are now each other's synonym. `remote` is the word only the recognition
    // row owns.
    expect(paths(filterRows(ALL, "model (size)"))).toEqual(["voice.whisper_model", "voice.asr_model"]);
    expect(paths(filterRows(ALL, "remote"))).toEqual(["voice.asr_model"]);
    // The one visible thing on a row that is not searched: `option_notes`. Those sentences are where
    // the disk footprint lives — `1.5 GB, not on this machine` is a note on the large size — and a box
    // that found a row through one would be answering "what would this cost", which is a different
    // question and one the picker answers the moment the row is in front of you.
    expect(paths(filterRows(ALL, "1.5 GB"))).toEqual([]);
    // A placeholder, on the other hand, *is* a word on the row, and the matching is by substring
    // rather than by whole word: `zone` is inside `this machine's zone`, and `on` is inside `zone`.
    // That is what makes a two-word phrase forgiving about where the hyphens and apostrophes are.
    // Three rows answer `this machine` here — two of them through the backend's prose, one through a
    // placeholder — which is the same fact `whisper size` above, seen from the other end: the
    // sentences the process sends are in the box, all of them, whether or not this file wrote them.
    expect(paths(filterRows(ALL, "this machine"))).toEqual([
      "voice.whisper_model",
      "voice.asr_model",
      "clock.timezone",
    ]);
    expect(paths(filterRows(ALL, "machines"))).toEqual([]); // substring, one way only
  });

  it("needs every word it is given to match the same row, in any order", () => {
    // Two words, one row each: the pair above is what an AND of the terms gives, and the same pair in
    // the other order. Unioning the terms instead would answer "does this panel contain the word size"
    // and keep every row mentioning size at all — a superset of the six rows the window run measured
    // for `whisper` on its own, against the two it measured for the pair.
    const both = ["voice.whisper_model", "voice.asr_model"];
    expect(paths(filterRows(ALL, "whisper size"))).toEqual(both);
    expect(paths(filterRows(ALL, "size whisper"))).toEqual(both);
    // Two words that name two different rows find nothing, and the panel says so out loud rather
    // than drawing both and letting the person wonder which word did it.
    expect(paths(filterRows(ALL, "whisper zone"))).toEqual([]);
    // Leading, trailing and repeated spaces are not words.
    expect(paths(filterRows(ALL, "  whisper   size  "))).toEqual(both);
  });

  it("finds the size picker from any size the picker offers", () => {
    // The question that started this: a person who knows they want the big model should be able to
    // type its name. The names come off the row's own `options`, so a size added to the schema is
    // findable here the same day it is selectable, with this file unedited.
    for (const size of ["tiny", "base", "small", "medium", "large-v3"]) {
      expect(paths(filterRows(ALL, size))).toEqual(["voice.whisper_model"]);
    }
  });

  it("folds case and accents, in both directions", () => {
    expect(paths(filterRows(ALL, "WHISPER SIZE"))).toEqual(["voice.whisper_model", "voice.asr_model"]);
    expect(paths(filterRows(ALL, "Time Zone"))).toEqual(["clock.timezone"]);
    // The accented word is in the fixture on purpose: the backend's real sentences happen not to
    // carry one, and it is the rule that is under test, not any particular phrase. A person typing
    // the plain letters finds the accented word, and a person typing the accent finds it too,
    // because both are folded to the same thing.
    const accented = row({ path: "voice.tts_voice", help: "The voice’s café accent, if you like." });
    expect(paths(filterRows([accented], "cafe"))).toEqual(["voice.tts_voice"]);
    expect(paths(filterRows([accented], "café"))).toEqual(["voice.tts_voice"]);
    expect(paths(filterRows([accented], "CAFÉ"))).toEqual(["voice.tts_voice"]);
  });

  it("never searches a value, which is what keeps a credential row ordinary", () => {
    const MODEL = row({
      path: "llm.model",
      value: "gpt-4o-mini",
      help: "Which model name to ask the server for.",
    });
    // The row is findable by its words, and not by what it holds.
    expect(paths(filterRows([MODEL], "model"))).toEqual(["llm.model"]);
    expect(paths(filterRows([MODEL], "gpt-4o-mini"))).toEqual([]);
    // A credential is the case that would otherwise split the rule in two: no value ever arrives for
    // these, so a box that searched values would work on every row except the one a person most
    // wants to search, and would be a way to ask the page whether it holds a string it never shows.
    const KEY = row({
      path: "voice.asr_api_key",
      secret: true,
      has_value: true,
      help: "The key for a cloud speech endpoint.",
    });
    expect(paths(filterRows([KEY], "sk-live-abc123"))).toEqual([]);
    expect(paths(filterRows([KEY], "key"))).toEqual(["voice.asr_api_key"]);
  });

  it("hands back the rows it was given while the box is empty, as the same objects", () => {
    // Identity, not an equal copy: a filtered row has to be *the* row, with its draft value and its
    // staged change, so no other half of the panel has to know a filter exists.
    expect(filterRows(ALL, "")).toBe(ALL);
    expect(filterRows(ALL, "   ")).toBe(ALL);
    expect(filterRows(ALL, "whisper")[0]).toBe(SIZE);
  });

  it("drops a section heading, and the probe under it, when its rows are all filtered out", () => {
    // `groupBySection` is handed the filtered rows, and a bucket exists only if a row landed in it,
    // so this is where "no `<h3>` for a section you cannot see" lives. The `llm` probe is drawn
    // inside the same map, so it goes with its heading rather than standing alone over no rows.
    const sections = (query: string): string[] => {
      const picked = filterRows([row({ path: "llm.engine", options: ["strata"] }), ...ALL], query);
      return groupBySection(picked).map(([section]) => section);
    };
    expect(sections("")).toEqual(["llm", "voice", "clock", "logging"]);
    expect(sections("whisper")).toEqual(["voice"]);
    expect(sections("zone")).toEqual(["clock"]);
    // The probe's own guard, pinned where it is written: it belongs to the `llm` group, and there is
    // no `llm` group in a filtered view that contains no `llm` row.
    expect(sections("whisper")).not.toContain("llm");
    expect(panelSource).toContain("const sections = groupBySection(shown);");
    expect(panelSource).toContain('{section === "llm" && online ? (');
  });

  it("draws the box over the rows, with a bubble of its own and no count while it is empty", () => {
    const html = render([SIZE, ASR, ZONE]);
    expect(html).toContain('class="settings-filter"');
    expect(html).toContain('type="search"');
    expect(html).toContain('aria-label="filter settings"');
    expect(html).toContain('placeholder="search settings"');
    // The bubble says what is searched and what is not, which is the part a person would otherwise
    // have to guess — and the guess would be wrong, because the honest answer is "not your values".
    const bubble = tipId("settings_filter");
    expect(html).toContain(`aria-describedby="${bubble}"`);
    expect(html).toContain(`id="${bubble}"`);
    expect(html).toContain("Every word you type has to match the same setting");
    // Nothing is counted while nothing is filtered: `127 of 127` over an empty box is a number
    // asking to be compared against a box that has not been typed in.
    expect(html).not.toContain("settings-filter-count");
    // And the box is not drawn over a panel with no rows to narrow — the state an old backend leaves
    // the page in, where the sentence above has already said what is wrong.
    expect(render([])).not.toContain("settings-filter");
  });

  it("counts the rows the backend reported, and hides that count while the box is empty", () => {
    // No jsdom, so the count cannot be typed into here: the phrase lives in the component's own
    // state, and this suite renders a fresh mount. What is pinned is the pair of numbers it prints —
    // the rows in view over every row this backend reported, never over a number this page invented.
    // The typed case is measured in the real window, and ADR-143 records what that measurement said.
    expect(panelSource).toMatch(/\{shown\.length\} of \{settings\.length\}/);
    expect(panelSource).toContain('className="settings-filter-count"');
    expect(panelSource).toMatch(/query\.trim\(\) === "" \? null : \(/);
  });

  it("says no match without saying no settings", () => {
    // Two empty states, and only one of them is a fault. The panel already has a sentence for a
    // backend that reported nothing; the filter's empty state has to be visibly a different one,
    // because the settings are all still there and the phrase is what came up empty.
    const empty = render([]);
    expect(empty).toContain("did not report any settings");
    // Neither sentence can be rendered with a phrase typed into it from here, for the reason the
    // test above gives, so both are pinned at the source: the wording, and the fact that the no-match
    // one quotes the phrase back rather than describing the backend.
    expect(panelSource).toContain("did not report any settings. It is older than this build");
    expect(panelSource).toMatch(
      /None of the \{settings\.length\} settings this backend reported contains every word you typed\./,
    );
    expect(panelSource).toContain("<code>{query}</code>");
    expect(panelSource).not.toMatch(/No settings match/);
    // The branch is reachable, and this is where it is decided: a phrase nothing matches leaves zero
    // visible rows over a non-empty list. Over an *empty* box that branch must not fire, which is the
    // other half of the pairing — an untyped panel never shows a person a sentence about a phrase.
    expect(filterRows(ALL, "banana")).toEqual([]);
    expect(render([SIZE, ASR, ZONE])).not.toContain("contains every word you typed");
  });

  it("still offers the restart for a change the phrase is hiding", () => {
    // Filtering rows is not undoing a plan. A staged change that the phrase happens to hide is still
    // a change the next launch will adopt, and the banner above the rows is where the panel says so,
    // so the set the banner lists comes from every reported row and never from the filtered view.
    const staged = restartRow({
      path: "logging.level",
      value: "INFO",
      pending: "DEBUG",
      has_pending: true,
    });
    const visible = filterRows([staged, SIZE], "whisper");
    expect(paths(visible)).toEqual(["voice.whisper_model"]); // the staged row is out of view
    expect(staged.has_pending).toBe(true); // and still waiting
    // Which array the banner's set is built from is the whole rule, so that is what is pinned: the
    // reported rows, never the filtered view.
    expect(panelSource).toContain("const waiting = settings.filter(");
    expect(panelSource).not.toContain("const waiting = shown.filter(");
    // And the banner really is drawn outside the filtered map, above it.
    expect(panelSource).toMatch(
      /<RestartOffer rows=\{waiting\}[\s\S]*?settings\.length === 0 && online/,
    );
  });

  it("lets Escape empty the box and still close the panel from anywhere else", () => {
    // A field being edited swallows Escape; that rule already existed for the rows, and the box is
    // now one of those fields — the same trap `McpPanel.tsx` widened its own selector for, and the
    // reason a half-typed phrase must not be an excuse to close the drawer.
    expect(panelSource).toContain('closest(".setting, .settings-filter")');
    // `s+` and not a literal newline: the file is CRLF on this machine, and a pattern written with
    // `\n` in it is a test that fails for a reason that has nothing to do with the rule.
    expect(panelSource).toMatch(/if \(event\.key !== "Escape"\) return;\s+setQuery\(""\);/);
    // The panel keeps its own way out.
    expect(panelSource).toContain('if (event.key === "Escape" && !inField) onClose();');
  });
});

describe("the settings panel: the row order arrives on the wire (ADR-144)", () => {
  it("draws the rows in the order it was handed them and sorts none of them itself", () => {
    // The order is a backend decision — `VOICE_ORDER` in `settings.py` — precisely because it travels
    // on the wire. A page that sorted what it was handed would be a second sorter, and the person
    // would get the 28-row distance back while the backend believed it had removed one. The input
    // below is deliberately not alphabetical and not the order the old build drew.
    const voice = [
      row({ path: "voice.whisper_model", options: ["tiny", "base"] }),
      row({ path: "voice.asr_model", value: "whisper-1" }),
      row({ path: "voice.asr_engine", options: ["auto"] }),
    ];
    const drawn = [...drawnRows(render(voice)).matchAll(/data-path="([^"]+)"/g)].map((m) => m[1]);
    expect(drawn).toEqual(["voice.whisper_model", "voice.asr_model", "voice.asr_engine"]);
    // The same list in the old order, spelled out so the failure names the defect: sorted() inside
    // `voice.` is what put the picker thirty-second and the row reading `whisper-1` fourth.
    expect(drawn).not.toEqual([...drawn].sort());
  });

  it("draws a section where its first row arrived, so re-ordering one cannot move another", () => {
    // The backend's voice block is one contiguous run spliced into an otherwise sorted list, and the
    // panel groups by first appearance. Both halves are needed for "no other panel moved", and the
    // backend half is pinned in `tests/test_settings.py`.
    const html = render([
      row({ path: "logging.level", options: ["INFO"] }),
      row({ path: "voice.whisper_model", options: ["base"] }),
      row({ path: "clock.timezone" }),
    ]);
    const headings = [...html.matchAll(/<h3>([^<]+)<\/h3>/g)].map((m) => m[1]);
    // `tools` last, and not because it arrived last on the wire: the tool stack is a readout rather
    // than a row, so `ToolsSection` is drawn after the sections in its own pass (ADR-037). It is
    // pinned here so the heading list stays honest about which headings the wire order decides.
    expect(headings).toEqual(["logging", "voice", "clock", "tools"]);
  });
});

describe("the retrieval rows' words", () => {
  it("names all eight [rag] paths, so none of them falls back to a dotted path", () => {
    // ADR-160 put eight new paths on this panel, and `LABELS` is the only file that gives any of
    // them words. That deserves a pin of its own because the fallback contract above is what makes
    // a missing entry silent: drop a label and no other test goes red — the row just starts
    // showing `rag.qdrant_port` beside a number, which is the dotted-path display the two clock
    // rows were renamed away from (ADR-144) and exactly what a person reaches this panel to not
    // have to decode. Rows drawn the way this backend describes them: two wait for a restart,
    // one is a credential box, one is a picker with a single member.
    const html = render([
      { ...row({ path: "rag.enabled", live: false }), value: false },
      row({ path: "rag.qdrant_host", value: "127.0.0.1" }),
      row({ path: "rag.qdrant_port", value: 6333 }),
      row({ path: "rag.api_key", secret: true, has_value: false }),
      row({ path: "rag.collection", value: "maximus_documents" }),
      {
        ...row({ path: "rag.embed_model", live: false }),
        value: "nomic-embed-text-v1.5",
        options: ["nomic-embed-text-v1.5"],
      },
      row({ path: "rag.timeout_s", value: 10 }),
      row({ path: "rag.connect_timeout_s", value: 3 }),
    ]);
    for (const words of [
      "search my documents",
      "vector database address",
      "vector database port",
      "vector database API key",
      "document collection",
      "embedding model",
      "database timeout (s)",
      "database connect timeout (s)",
    ]) {
      expect(html).toContain(`>${words}<`);
    }
    // And the failure this pins: the label fallback rendering the path as the row's own text. The
    // dotted paths still appear in attributes (`data-path`, the `s_` id) — that is plumbing; only
    // `>rag.…<` is a word a person reads.
    for (const path of [
      "rag.enabled",
      "rag.qdrant_host",
      "rag.qdrant_port",
      "rag.api_key",
      "rag.collection",
      "rag.embed_model",
      "rag.timeout_s",
      "rag.connect_timeout_s",
    ]) {
      expect(html).not.toContain(`>${path}<`);
    }
  });
});

describe("every control the panel emits", () => {
  it("says what it does, in a bubble, for each kind of field it can draw", () => {
    // The settings panel is where the brief's first requirement lands: an external engine's API format
    // is a decision with consequences, and the sentence that explains it is the one the backend sent
    // with the row (`settings_help.HELP`, 112 of them). So the pairing of control to bubble is gated
    // here, over one row of every kind the panel draws — picker, box, number, tick, list, credential,
    // the multi-line prompt, and a row whose change waits for the next launch.
    //
    // Every row carries a `help` sentence because that is what the backend sends. A row without one is
    // an older backend, and the panel deliberately writes no sentence of its own for it (ADR-059): a
    // page that explains a setting the process did not explain is making claims about it.
    const described = (path: string): SettingDescription =>
      row({ path, help: `What ${path} decides, in the backend's own sentence.` });

    const html = renderToStaticMarkup(
      <SettingsPanel
        settings={[
          described("llm.engine"),
          {
            ...described("voice.whisper_model"),
            value: "base",
            options: ["tiny", "base", "small", "medium", "large-v3"],
            option_notes: { tiny: "the smallest, and the least accurate", base: "on this machine" },
          },
          { ...described("dream.auto_commit"), value: true },
          { ...described("llm.max_tokens"), value: 512 },
          { ...described("llm.temperature"), value: 0.7 },
          described("llm.base_url"),
          described("llm.model"),
          { ...described("mcp.servers"), value: ["playwright"] },
          { ...described("llm.api_key"), secret: true, has_value: true },
          { ...described("voice.tts_api_key"), secret: true, has_value: false },
          // The prompt row as the current backend describes one: an override in force, so the row
          // carries both the wording in the box and the way back — and the way back is a control.
          {
            ...described("system_prompt"),
            value: "Answer in French.",
            source: "settings",
            effective: "Answer in French.",
            restore: "",
          },
          // The two clock rows (ADR-136): a zone name this page cannot validate, drawn as a box, and
          // the hour, drawn as a switch. The zone row carries `restore` because a set zone is a row a
          // person can put back, and that button is a control like every other one here.
          {
            ...described("clock.timezone"),
            value: "Asia/Tokyo",
            source: "settings",
            restore: "",
          },
          { ...described("clock.daylight_saving"), value: true },
          restartRow({ ...described("log.level"), value: "info" }),
          { ...described("server.host"), patchable: false },
          // ADR-196: a `rag.` row joins the audit so the second probe's button is counted here
          // too — it renders under the rag section, and its tip has to hold the same line.
          { ...described("rag.qdrant_host"), value: "127.0.0.1" },
        ]}
        notice={{
          kind: "rejected",
          changed: [],
          staged: [],
          persisted: false,
          reason: "not a number",
          fields: ["llm.max_tokens"],
          at: 1_000,
        }}
        restarting
        tools={null}
        llmTest={{
          engine: "strata",
          base_url: "http://127.0.0.1:2054/v1",
          reachable: false,
          detail: "ConnectError",
        }}
        llmTesting={false}
        ragTest={null}
        ragTesting={false}
        online
        onPatch={vi.fn()}
        onRestart={vi.fn()}
        onTestLlm={vi.fn()}
        onTestRag={vi.fn()}
        onDismissNotice={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(untippedControls(html)).toEqual([]);
    // And no two controls in that drawer share a bubble. The search box adds a sentence to a document
    // that already carries over a hundred, and a collision is exactly the failure `untippedControls`
    // cannot see: the second control's `aria-describedby` resolves, to the *first* control's sentence,
    // so the description is not missing — it is about somebody else's row.
    expect(duplicateTooltipIds(html)).toEqual([]);
  });
});

describe("the settings panel: probing the endpoint (ADR-076)", () => {
  // The rows carry a `help` sentence because that is what the backend sends, and because the tip
  // audit below counts an input with no sentence as a control with nothing to say.
  const rows = () => [
    row({
      path: "llm.base_url",
      value: "http://127.0.0.1:2054/v1",
      help: "The address this process dials for an answer.",
    }),
    row({
      path: "voice.tts_base_url",
      value: "https://api.openai.com/v1",
      help: "The address the speech output engine reads.",
    }),
  ];

  it("offers the probe once, under the rows it probes, and not under the voice ones", () => {
    const html = render(rows());
    expect(html.match(/test connection/g)).toHaveLength(1);
    expect(html.indexOf("test connection")).toBeGreaterThan(html.indexOf("engine endpoint"));
    expect(html.indexOf("test connection")).toBeLessThan(html.indexOf("speech endpoint"));
  });

  it("is not offered over a connection that is not there", () => {
    // The probe measures a running process. With no backend there is nothing to reach, and a
    // button that reports "no answer" would be describing the socket rather than an endpoint.
    expect(render(rows(), false)).not.toContain("test connection");
  });

  it("names the endpoint it reached, in the words the backend sent", () => {
    const html = render(rows(), true, false, {
      llmTest: {
        engine: "strata",
        base_url: "http://127.0.0.1:2054/v1",
        model: "qwen3-32b-q8",
        version: "0.1.43",
        reachable: true,
        loaded: true,
        latency_ms: 41.2,
      },
      llmTesting: false,
    });
    expect(html).toContain('data-reachable="true"');
    // The reading, not the tip's prose: a bubble that explains what a probe reports in general is
    // not evidence that this endpoint was reached.
    expect(html).toContain("answered · strata");
    expect(html).toContain("http://127.0.0.1:2054/v1");
    expect(html).toContain("qwen3-32b-q8");
    expect(html).toContain("0.1.43");
    expect(html).toContain("41 ms");
  });

  it("says when the engine answers but nothing is loaded, instead of calling that connected", () => {
    const html = render(rows(), true, false, {
      llmTest: { engine: "strata", reachable: true, loaded: false },
      llmTesting: false,
    });
    expect(html).toContain("reachable, no model loaded");
  });

  it("says there was no answer, and hands over the server's own words", () => {
    const html = render(rows(), true, false, {
      llmTest: {
        engine: "openai",
        base_url: "https://api.openai.com/v1",
        reachable: false,
        detail: "ConnectError",
      },
      llmTesting: false,
    });
    expect(html).toContain('data-reachable="false"');
    expect(html).toContain("no answer");
    expect(html).toContain("https://api.openai.com/v1");
    expect(html).toContain("ConnectError");
    // The reading itself, not the tip's prose: the bubble over the button says what a probe
    // reports in general, which is not a claim about this endpoint.
    expect(html).not.toContain("answered ·");
  });

  it("says it has not probed, rather than guessing from the rows on screen", () => {
    const html = render(rows());
    expect(html).toContain("Not probed since these rows last moved");
    expect(html).toContain('data-reachable="unknown"');
    // No reading line at all: the panel states what it has not done rather than painting a
    // plausible one from the rows it was handed.
    expect(html).not.toContain('class="llm-probe-line"');
  });

  it("spends the button while the probe is in flight", () => {
    const html = render(rows(), true, false, { llmTest: null, llmTesting: true });
    expect(html).toContain("probing…");
    expect(html).toContain('disabled=""');
    expect(html).toContain("asking the endpoint…");
  });

  it("leaves the probe's own control tipped", () => {
    const html = render(rows(), true, false, {
      llmTest: { engine: "strata", reachable: false, detail: "ConnectError" },
      llmTesting: false,
    });
    expect(untippedControls(html)).toEqual([]);
  });
});

describe("the settings panel: probing the vector database (ADR-196)", () => {
  // The second `test connection` button, mirrored whole from the ADR-076 describe: same shapes,
  // its own words. The two greens the backend can send — answers-with-a-collection and
  // answers-with-no-collection — must stay visibly different HERE, because the action they call
  // for is different: one is nothing to fix, the other is "wait for the indexing".
  const rows = () => [
    row({
      path: "rag.qdrant_host",
      value: "127.0.0.1",
      help: "The address the vector database listens on.",
    }),
    row({
      path: "voice.tts_base_url",
      value: "https://api.openai.com/v1",
      help: "The address the speech output engine reads.",
    }),
  ];

  it("offers the probe once, under the rows it probes, and not under the voice ones", () => {
    const html = render(rows());
    expect(html.match(/test connection/g)).toHaveLength(1);
    expect(html.indexOf("test connection")).toBeGreaterThan(html.indexOf("vector database address"));
    expect(html.indexOf("test connection")).toBeLessThan(html.indexOf("speech endpoint"));
  });

  it("hangs the button on the rag section, the way the endpoint button hangs on the llm one", () => {
    // The source pin, beside its ADR-076 sibling at the other hook: the draw condition IS the
    // placement, and a hook moved into the wrong section would still satisfy the ordering pin
    // above as long as the fixture happens to be ordered the same way.
    expect(panelSource).toContain('{section === "rag" && online ? (');
  });

  it("is not offered over a connection that is not there", () => {
    // Same law as the endpoint probe: with no backend there is no process holding an address to
    // dial, and "no answer" would be describing the missing socket, not a missing container.
    expect(render(rows(), false)).not.toContain("test connection");
  });

  it("names the database it reached, in the words the backend sent", () => {
    const html = render(rows(), true, false, {
      ragTest: {
        reachable: true,
        collection_missing: false,
        enabled: true,
        address: "127.0.0.1:6333",
        version: "1.12.4",
        collection: "maximus_documents",
        points: 137,
        latency_ms: 18.4,
      },
      ragTesting: false,
    });
    expect(html).toContain('data-reachable="true"');
    // The reading line, not the tip's prose — and `answered · Qdrant 1.12.4` is a string this
    // frame's own detail sentence does NOT contain, so the line cannot pass by echoing it.
    expect(html).toContain("answered · Qdrant 1.12.4");
    expect(html).toContain("127.0.0.1:6333");
    expect(html).toContain("maximus_documents");
    expect(html).toContain("137 points");
    expect(html).toContain("18 ms");
  });

  it("says the database answers but the collection is not there, instead of calling that a filled collection", () => {
    const html = render(rows(), true, false, {
      ragTest: {
        reachable: true,
        collection_missing: true,
        enabled: true,
        address: "127.0.0.1:6333",
        version: "1.12.4",
        collection: "maximus_documents",
      },
      ragTesting: false,
    });
    // Green on the reachability axis — the container is fine — and a sentence that says what is
    // actually missing. Merging this with the plain green would send the person to fix a
    // running container; merging it with `no answer` would send them to start one.
    expect(html).toContain('data-reachable="true"');
    expect(html).toContain("reachable — the collection does not exist yet");
    expect(html).not.toContain("answered ·");
  });

  it("says the switch is off without turning that into a failure of the address", () => {
    // The probe measures the address, not the restart-required switch; the panel says which is
    // which instead of letting a green dial and an off switch collapse into one mood.
    const html = render(rows(), true, false, {
      ragTest: {
        reachable: true,
        collection_missing: false,
        enabled: false,
        address: "127.0.0.1:6333",
        version: "1.12.4",
        collection: "maximus_documents",
        points: 0,
      },
      ragTesting: false,
    });
    expect(html).toContain('data-reachable="true"');
    expect(html).toContain("retrieval is switched off in these settings");
  });

  it("says there was no answer, and hands over the ladder's own words", () => {
    const html = render(rows(), true, false, {
      ragTest: {
        reachable: false,
        address: "127.0.0.1:6333",
        detail: "nothing is listening on 127.0.0.1:6333 — is the container running?",
      },
      ragTesting: false,
    });
    expect(html).toContain('data-reachable="false"');
    expect(html).toContain("no answer");
    expect(html).toContain("nothing is listening on 127.0.0.1:6333 — is the container running?");
    expect(html).not.toContain("answered ·");
  });

  it("says it has not probed, rather than guessing from the rows on screen", () => {
    const html = render(rows());
    expect(html).toContain("Not probed since these rows last moved");
    expect(html).toContain('data-reachable="unknown"');
    expect(html).not.toContain('class="rag-probe-line"');
  });

  it("spends the button while the probe is in flight", () => {
    const html = render(rows(), true, false, { ragTest: null, ragTesting: true });
    expect(html).toContain("probing…");
    expect(html).toContain('disabled=""');
    expect(html).toContain("asking the database…");
  });

  it("leaves the probe's own control tipped", () => {
    const html = render(rows(), true, false, {
      ragTest: { reachable: false, address: "127.0.0.1:6333", detail: "ConnectError" },
      ragTesting: false,
    });
    expect(untippedControls(html)).toEqual([]);
  });
});

describe("the repeat guard's row (ADR-200)", () => {
  it("gives mcp.repeat_limit its own words, not the dotted path", () => {
    // The fallback contract (`LABELS[row.path] ?? row.path`) is what makes a missing entry
    // SILENT: drop the label and no other test goes red — the row just starts showing the path
    // beside the number, which is the dotted-path display a person reaches this panel to not
    // decode. That is why every new row family earns its own pin, the way the [rag] eight did
    // at ADR-160: this one pins the words and refuses the fallback in the same breath.
    const html = render([row({ path: "mcp.repeat_limit", value: 3 })]);
    expect(html).toContain(">repeats of one call per conversation<");
    expect(html).not.toContain(">mcp.repeat_limit<");
  });
});
