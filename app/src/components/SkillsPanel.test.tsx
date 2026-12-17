import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { SkillsPanel, type ProposalEdits } from "./SkillsPanel";
import { deriveSkills, initialState, type MaximusState } from "../state/reducer";
import type {
  SkillDefinition,
  SkillProposal,
  SkillSearchResult,
  SkillsRejected,
  SkillsSearch,
  SkillsSurface,
} from "../lib/protocol";
import { labelStainedControls, untippedControls } from "../lib/tipAudit";
import skillsPanelSource from "./SkillsPanel.tsx?raw";

/**
 * Rendered to a string rather than mounted — the same reason as `JobsPanel.test.tsx` and
 * `PerfPanel.test.tsx`: there is no jsdom in this project's test setup. What is under test is which
 * sentences the panel emits, which counts it puts next to them, and which controls it refuses to
 * enable — all of which a static render shows. What those controls send is covered by the backend's
 * wire tests, and the local edit bookkeeping (which row is being edited, whether the delete button is
 * armed) needs a mount and is not claimed here.
 */
function render(
  state: MaximusState,
  online = true,
  proposalEdits: ProposalEdits | null = null,
): string {
  return renderToStaticMarkup(
    <SkillsPanel
      skills={deriveSkills(state)}
      online={online}
      onCreate={vi.fn()}
      onUpdate={vi.fn()}
      onDelete={vi.fn()}
      onDistil={vi.fn()}
      onDiscardProposal={vi.fn()}
      onSaveProposal={vi.fn()}
      proposalEdits={proposalEdits}
      onProposalEdits={vi.fn()}
      onSearch={vi.fn()}
      onInstall={vi.fn()}
      onUpdateSource={vi.fn()}
      onDismissSearch={vi.fn()}
      onRefresh={vi.fn()}
      onDismissNotice={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

function definition(over: Partial<SkillDefinition> = {}): SkillDefinition {
  return {
    id: "review-the-diff",
    name: "Review the diff before answering",
    prompt: "When asked about a change, read the diff first and quote the lines you are talking about.",
    enabled: true,
    created_at: "2026-10-17T07:00:00.000Z",
    updated_at: "2026-10-17T09:00:00.000Z",
    source: "conversation",
    conversation_id: "conv_9",
    summary: "Read the diff before describing it.",
    // Provenance for a download (ADR-093). Empty on a skill this machine wrote, which is what the row
    // shows for anything that was not fetched.
    origin: "",
    upstream: "",
    hash: "",
    extra_files: 0,
    ...over,
  };
}

/** A skill fetched from the index: switched off, and naming whose repository it came out of. */
function downloaded(over: Partial<SkillDefinition> = {}): SkillDefinition {
  return definition({
    id: "azure-prepare",
    name: "azure-prepare",
    prompt: "Plan the deployment before writing any infrastructure code.",
    enabled: false,
    source: "downloaded",
    conversation_id: "",
    summary: "From microsoft/azure-skills.",
    origin: "microsoft/azure-skills",
    upstream: "azure-prepare",
    hash: "a".repeat(64),
    extra_files: 1,
    ...over,
  });
}

function hit(over: Partial<SkillSearchResult> = {}): SkillSearchResult {
  return {
    name: "azure-prepare",
    source: "microsoft/azure-skills",
    installs: 567_000,
    page: "https://skills.sh/microsoft/azure-skills/azure-prepare",
    ...over,
  };
}

function search(over: Partial<SkillsSearch> = {}): SkillsSearch {
  return {
    query: "azure",
    results: [hit()],
    note: "",
    at: "2026-10-25T09:00:00.000Z",
    truncated: false,
    owner: "",
    ...over,
  };
}

function proposal(over: Partial<SkillProposal> = {}): SkillProposal {
  return {
    proposal_id: "prop_1",
    name: "Review the diff before answering",
    summary: "The conversation was about reviewing changes before describing them.",
    prompt: "Read the diff before answering, and quote the lines you mean.",
    conversation_id: "conv_9",
    model: "qwen3.8-flash-next-iq3_s",
    created_at: "2026-10-17T09:30:00.000Z",
    note: "read 14 messages, none dropped",
    ...over,
  };
}

/** The sentence a build that found the fetcher next to its own node reports (ADR-093). */
const FETCHER = "skills@1.7.4 (bundled) at C:/Maximus/dist/tools/node_modules/skills/bin/cli.mjs";

function stateWith(over: Partial<SkillsSurface>, extra: Partial<MaximusState> = {}): MaximusState {
  const surface: SkillsSurface = {
    skills: [definition()],
    counts: { skills: 1, enabled: 1, from_conversation: 1, downloaded: 0, broken: 0 },
    enabled: true,
    max_context_chars: 4_000,
    injected: 1,
    omitted: 0,
    dir: "C:/Maximus/data/skills",
    problems: [],
    truncated: false,
    can_download: true,
    fetcher: FETCHER,
    ...over,
  };
  return {
    ...initialState,
    link: { state: "open", attempts: 0 },
    skills: surface,
    ...extra,
  };
}

describe("the Skills panel with nothing to show", () => {
  it("says there is no skills layer, and offers no form to write a skill with", () => {
    // `skills === null` means this build has no skills layer at all. A create form here would be an
    // offer the backend cannot honour.
    const markup = render({ ...initialState, link: { state: "open", attempts: 0 } });
    expect(markup).toContain("This build has no skills layer");
    expect(markup).not.toContain("Write a skill");
    expect(markup).not.toContain("ask what skill this conversation suggests");
  });

  it("says the layer is armed and nobody has written a skill yet", () => {
    const markup = render(
      stateWith({ skills: [], counts: { skills: 0, enabled: 0, from_conversation: 0, broken: 0 } }),
    );
    expect(markup).toContain("no skill written yet");
    // The distil control is still offered: an empty directory is the most likely moment to ask what a
    // conversation suggests.
    expect(markup).toContain("ask what skill this conversation suggests");
  });

  it("says skills are switched off in config, which is not the same as having none", () => {
    const markup = render(stateWith({ enabled: false }));
    expect(markup).toContain("skills are switched off for this build");
    expect(markup).toContain("injection off in config");
    // The row is still listed — the file exists, and the switch on it is not what is holding it back.
    expect(markup).toContain("Review the diff before answering");
  });

  it("says skills exist with none activated, which is a third sentence again", () => {
    const markup = render(
      stateWith({
        skills: [definition({ enabled: false })],
        counts: { skills: 1, enabled: 0, from_conversation: 1, broken: 0 },
        injected: 0,
      }),
    );
    expect(markup).toContain("1 skill(s) written, none activated");
    expect(markup).toContain("switched off");
  });
});

describe("what actually reaches the model", () => {
  it("counts the activated skills and the ones reaching the model, separately", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain("1 skill(s) activated, 1 reaching the model");
    expect(markup).toContain("all 1 fit 4000 chars");
  });

  it("says when an activated skill did not fit the block, and how much of the block there was", () => {
    // The case a person cannot work out for themselves: the switch is on, the layer is armed, and the
    // skill still never reaches a turn.
    const markup = render(
      stateWith({
        skills: [definition(), definition({ id: "other", enabled: false })],
        counts: { skills: 2, enabled: 1, from_conversation: 2, broken: 0 },
        injected: 0,
        omitted: 1,
      }),
    );
    expect(markup).toContain("1 skill(s) activated, 0 reaching the model");
    expect(markup).toContain("0 of 1 fit 4000 chars");
  });

  it("says where the files are, as this process resolved it", () => {
    // `[skills].dir` is relative to the data directory, so the panel prints the path rather than
    // assuming one: the promise of the feature is that these are files you can open.
    const markup = render(stateWith({}));
    expect(markup).toContain("<code>C:/Maximus/data/skills</code>");
    expect(markup).toContain("refresh picks the change up without a restart");
  });

  it("says a skill grants no tool, no permission and no approval", () => {
    // "Activated" is a word that invites the opposite reading, and the panel is where the reading
    // happens. The injected block says the same thing to the model; this says it to the person.
    const markup = render(stateWith({}));
    expect(markup).toContain("grants no tool, no permission and no approval");
  });

  it("lists a file it could not read, with the backend's reason, instead of saying there is nothing", () => {
    const markup = render(
      stateWith({
        skills: [],
        counts: { skills: 0, enabled: 0, from_conversation: 0, broken: 1 },
        problems: ["review-the-diff.json: the `id` inside does not match the file name"],
      }),
    );
    expect(markup).toContain('class="skills-problems" role="alert"');
    expect(markup).toContain("1 file(s) this build could not read");
    expect(markup).toContain("the `id` inside does not match the file name");
    expect(markup).toContain("no skill written yet");
  });

  it("says when the list below is a page rather than the whole directory", () => {
    const markup = render(
      stateWith({
        counts: { skills: 40, enabled: 30, from_conversation: 12, broken: 0 },
        truncated: true,
      }),
    );
    expect(markup).toContain("The list below is a page, not all of them");
    // The headline number stays the total, because it is the backend's count and not a row count.
    expect(markup).toContain("30 skill(s) activated");
  });
});

describe("a refusal, next to the control that made it", () => {
  it("names the reason and the field, and offers to dismiss it", () => {
    // A reason the backend can still produce. It used to be "the prompt is too long", which since
    // ADR-094 is a sentence nothing in this build says.
    const notice: SkillsRejected = {
      reason: "a skill name is at most 80 characters; this one is 91",
      fields: ["name"],
    };
    const markup = render(stateWith({}, { skillsNotice: notice }));
    expect(markup).toContain("not changed");
    expect(markup).toContain("a skill name is at most 80 characters; this one is 91");
    expect(markup).toContain("(name)");
    expect(markup).toContain("dismiss");
    // The list is still correct — it is the request that failed — so the row is still there.
    expect(markup).toContain("Review the diff before answering");
  });

  it("draws no notice when nothing was refused", () => {
    expect(render(stateWith({}))).not.toContain("not changed");
  });
});

describe("the conversation → skill step", () => {
  it("offers the model call, and says it writes nothing", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain("From this conversation");
    expect(markup).toContain("ask what skill this conversation suggests");
    expect(markup).toContain("it writes nothing");
    // The steer is optional, and the panel says so rather than leaving it ambiguous.
    expect(markup).toContain("what to look for — optional, in your own words");
  });

  it("says the conversation is being read, and will not be asked twice", () => {
    // The backend refuses a second distillation while one is in flight. Saying so here is cheaper than
    // sending the call and painting the refusal.
    const markup = render(stateWith({}, { skillsDistilling: true }));
    expect(markup).toContain("reading the conversation…");
    // `[^>]*` because the control's bubble rides on the same tag: what is being asserted is the
    // `disabled`, not the shape of the tag around it.
    expect(markup).toMatch(/<button type="submit" disabled=""[^>]*>reading the conversation…<\/button>/);
  });

  it("refuses every control when the link is down", () => {
    // Nothing here is applied locally, so with no link there is nothing a control could do.
    const markup = render(stateWith({}), false);
    expect(markup).toMatch(/<button type="submit" disabled=""[^>]*>ask what skill this conversation suggests/);
    expect(markup).toMatch(/<input type="checkbox"[^>]*disabled=""/);
    expect(markup).toMatch(/<button type="button" disabled=""[^>]*>refresh<\/button>/);
  });
});

describe("the confirmation step", () => {
  it("shows the proposal as text that has not been saved, with what the call actually read", () => {
    const markup = render(stateWith({}, { skillProposal: proposal() }));
    expect(markup).toContain("Proposed skill — not saved yet");
    expect(markup).toContain("The conversation was about reviewing changes before describing them.");
    expect(markup).toContain("qwen3.8-flash-next-iq3_s");
    expect(markup).toContain("read 14 messages, none dropped");
    expect(markup).toContain("from conversation conv_9");
    // The instruction is shown in an editable box, because what gets saved is what is in the box when
    // Confirm is pressed — not what the model first wrote.
    expect(markup).toContain("the instruction it would add to future turns");
    expect(markup).toContain("Read the diff before answering, and quote the lines you mean.");
    expect(markup).toContain("save as a skill");
    expect(markup).toContain("throw it away");
  });

  it("stops offering a second save while the first is still being written", () => {
    // The draft stays on screen through the round trip — that is what keeps a refused create from
    // taking the person's own edits with it — so the button, not the box, is what has to say
    // "this was already sent". Without it the wait offers a second write of the same text.
    const markup = render(
      stateWith({}, { skillProposal: proposal(), skillProposalSaving: true }),
    );
    expect(markup).toContain("save as a skill");
    expect(markup).toMatch(/<button[^>]*disabled="[^"]*"[^>]*>save as a skill<\/button>/);
  });

  it("draws no proposal box when nothing is pending", () => {
    const markup = render(stateWith({}));
    expect(markup).not.toContain("Proposed skill");
    expect(markup).not.toContain("save as a skill");
  });

  it("says when the model gave no reading of the conversation, rather than printing a blank", () => {
    const markup = render(stateWith({}, { skillProposal: proposal({ summary: "", note: "" }) }));
    expect(markup).toContain("The model gave no one-line reading of the conversation.");
    expect(markup).toContain("no note given");
  });

  it("confirms by saving, and not by any other word", () => {
    // The brief asked for a confirmation step; a button that says "accept" or "apply" would suggest the
    // backend is holding something, which it is not.
    const markup = render(stateWith({}, { skillProposal: proposal() }));
    expect(markup).not.toContain(">accept<");
    expect(markup).not.toContain(">apply<");
  });

  it("shows the corrections the window is holding, and keeps no copy of its own", () => {
    // The drawer is unmounted the moment it closes and the proposal outlives it, so the edits have to
    // be window state as well — otherwise closing the panel to go and read the conversation the draft
    // was distilled from puts the model's words back in the boxes. The bubble over the close button
    // promises exactly the opposite, and a static render is the only place that promise can be checked.
    const markup = render(stateWith({}, { skillProposal: proposal() }), true, {
      id: "prop_1",
      name: "Review the diff before answering anything",
      prompt: "Read the diff, quote the lines, and say what is missing from them.",
      summary: "Describe the change only from the lines you read.",
    });
    expect(markup).toContain('value="Review the diff before answering anything"');
    expect(markup).toContain("Read the diff, quote the lines, and say what is missing from them.");
    expect(markup).toContain('value="Describe the change only from the lines you read."');
    // The paragraph under the heading stays the model's own line while the boxes hold the person's, and
    // the chip is what says the two have come apart. Both facts are shown; neither is inferred.
    expect(markup).toContain("The conversation was about reviewing changes before describing them.");
    expect(markup).toContain("edited here");
  });

  it("ignores corrections made against a proposal that is gone", () => {
    // The id travels with the edits for this case alone: a second proposal must not inherit the
    // corrections typed into the first, which would save words nobody is looking at as the new draft.
    const markup = render(stateWith({}, { skillProposal: proposal() }), true, {
      id: "prop_0",
      name: "A draft from the question before this one",
      prompt: "Corrections that belong to a proposal nobody is holding any more.",
      summary: "gone",
    });
    expect(markup).toContain('value="Review the diff before answering"');
    expect(markup).toContain("Read the diff before answering, and quote the lines you mean.");
    expect(markup).not.toContain("Corrections that belong to a proposal nobody is holding any more.");
    expect(markup).not.toContain("edited here");
  });
});

describe("a skill row", () => {
  it("prints the instruction in full, in mono, because that is the text a future turn will read", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain(
      "When asked about a change, read the diff first and quote the lines you are talking about.",
    );
    expect(markup).toContain('class="skill-prompt"');
    expect(markup).toContain("Read the diff before describing it.");
  });

  it("folds a long instruction to its beginning and names the whole length beside it", () => {
    // The request this answers: past two skills, printing every instruction in full stopped being
    // readable. What is pinned is the pair — a row that hides the end, and a control that says how much
    // is on the other side of the cut.
    const long = `${"filler that makes this instruction longer than a row wants to print ".repeat(20)}END OF THE INSTRUCTION`;
    const markup = render(stateWith({ skills: [definition({ prompt: long })] }));
    expect(markup).toContain('data-folded="true"');
    expect(markup).toContain(`show the whole instruction (${long.length} characters)`);
    expect(markup).not.toContain("END OF THE INSTRUCTION");
    // The cut is marked, and it is marked at a word rather than through one. This string is built so
    // that a plain `slice(0, 240)` would land inside a word — the phrase repeats every 68 characters,
    // so the 240th falls on the "l" of "longer" — and the row would print a stray "l" as though the
    // person had typed it. Measured 2026-10-28: the row ends at "instruction".
    expect(markup).toContain("this instruction …</p>");
    expect(markup).not.toContain("instruction l …");
  });

  it("prints a short instruction whole, and offers no control that could only do nothing", () => {
    // A fold button on a row that has nothing to fold is decoration, and this panel does not draw
    // decoration next to a control that changes state.
    const markup = render(stateWith({}));
    expect(markup).toContain('data-folded="false"');
    expect(markup).not.toContain("show the whole instruction");
    expect(markup).not.toContain('class="skill-fold"');
  });

  it("says the fold is this window's view, and not what the model is told", () => {
    // The sentence a person needs before they trust a folded row: the cut is in the window, and the
    // instruction that reaches a turn is the file's either way.
    const long = `${"filler that makes this instruction longer than a row wants to print ".repeat(20)}END`;
    const markup = render(stateWith({ skills: [definition({ prompt: long })] }));
    expect(markup).toContain("whole, whether this row is open or shut");
    expect(markup).toContain("opening it sends nothing at all");
  });

  it("says whether it is activated and where it came from", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain('data-enabled="true"');
    expect(markup).toContain("activated");
    expect(markup).toContain("from a conversation");
    expect(markup).toContain("2026-10-17T09:00:00.000Z");
  });

  it("marks a typed-in skill as typed in, and a switched-off one as switched off", () => {
    const markup = render(
      stateWith({
        skills: [definition({ source: "manual", enabled: false })],
        counts: { skills: 1, enabled: 0, from_conversation: 0, broken: 0 },
        injected: 0,
      }),
    );
    expect(markup).toContain("typed in");
    expect(markup).toContain('data-enabled="false"');
    expect(markup).toContain("switched off");
  });

  it("offers activate, edit and a delete that has to be armed before it names the file", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain("activate");
    expect(markup).toContain(">edit<");
    // Unarmed, the button says only "delete". The file name appears on the second click, which a
    // static render cannot reach — so what is checked here is that the first click is not the one
    // that says what it destroys.
    expect(markup).toContain(">delete<");
    expect(markup).not.toContain("delete review-the-diff.json");
  });

  it("does not claim which skill was left out of the block", () => {
    // The store decides the cut, in its own order. A row that said "this one is in" would be
    // re-implementing that arithmetic in the panel, where it could be wrong silently.
    const markup = render(
      stateWith({
        skills: [definition(), definition({ id: "second" })],
        counts: { skills: 2, enabled: 2, from_conversation: 2, broken: 0 },
        injected: 1,
        omitted: 1,
      }),
    );
    expect(markup).toContain("1 of 2 fit 4000 chars");
    expect(markup).not.toContain("in the block");
    expect(markup).not.toContain("left out of this turn");
  });
});

describe("the write form", () => {
  it("offers a name and one instruction, and says no model reads what is typed", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain("Write a skill");
    expect(markup).toContain(">write it<");
    // The other half of the feature: a skill typed in here is the person's own words, with no model
    // between the box and the file. The panel says that, because the distil button next to it does not.
    expect(markup).toContain("model reads it, rewrites it or decides what it means");
  });

  it("will not submit an empty form", () => {
    const markup = render(stateWith({}));
    // The submit button of the write form is the last one drawn, and it starts disabled: a name and a
    // prompt are both required, and the backend would refuse the send.
    expect(markup).toMatch(/<button type="submit" disabled=""[^>]*>write it<\/button>/);
  });
});

describe("the index search (ADR-093)", () => {
  it("offers the search, names the fetcher it will run, and says it writes nothing", () => {
    const markup = render(stateWith({}));
    expect(markup).toContain("From the skill index");
    // The fetcher is named because whether this machine can search at all is a fact about the machine,
    // and the panel is where a person finds out which case they are in.
    expect(markup).toContain("skills@1.7.4 (bundled)");
    expect(markup).toContain("Searches a public index of skills other people have published");
    expect(markup).toContain("downloads nothing, installs nothing and writes nothing");
    expect(markup).toContain(">search<");
  });

  it("draws no search at all when this machine has no fetcher, and says which half is missing", () => {
    const markup = render(
      stateWith({
        can_download: false,
        fetcher: "no `skills` CLI found — looked beside the bundle and in the repository",
      }),
    );
    expect(markup).not.toContain("From the skill index");
    expect(markup).toContain("No skill fetcher on this machine, so there is nothing to search");
    // The backend's own sentence, not a paraphrase: it is the one the startup log printed too.
    expect(markup).toContain("looked beside the bundle and in the repository");
    // And the rest of the panel is still there — a skill is a file, and writing one needs no fetcher.
    expect(markup).toContain("Write a skill");
  });

  it("will not search an empty phrase, and will not start a second search while one is running", () => {
    const idle = render(stateWith({}));
    expect(idle).toMatch(/<button type="submit" disabled=""[^>]*>search<\/button>/);
    const busy = render(stateWith({}, { skillsSearching: true }));
    expect(busy).toContain("asking the index…");
    expect(busy).toMatch(/<button type="submit" disabled=""[^>]*>asking the index…<\/button>/);
  });

  it("prints what the index named, one install per row, and the address of its page", () => {
    const markup = render(stateWith({}, { skillsSearch: search() }));
    expect(markup).toContain("1 result for “azure”");
    expect(markup).toContain("microsoft/azure-skills");
    expect(markup).toContain("azure-prepare");
    // The index's own count, in the index's own style — not `567,000`, which claims a precision the
    // index never had.
    expect(markup).toContain("567K installs");
    expect(markup).toContain(">install<");
    expect(markup).toContain("https://skills.sh/microsoft/azure-skills/azure-prepare");
    // Printed, never linked: this window has no opener plugin, and an anchor would navigate the app away.
    expect(markup).not.toContain("<a href");
    expect(markup).toContain("ordered by how many people installed each one");
  });

  it("says what the index said when the list is empty, because an empty list is not an answer", () => {
    const markup = render(
      stateWith(
        {},
        { skillsSearch: search({ results: [], note: "nothing on the index matched “azure”" }) },
      ),
    );
    expect(markup).toContain("0 results for “azure”");
    expect(markup).toContain("nothing on the index matched “azure”");
    expect(markup).not.toContain(">install<");
  });

  it("says a full page is not the whole list", () => {
    const markup = render(stateWith({}, { skillsSearch: search({ truncated: true }) }));
    expect(markup).toContain("a full page, so not the whole list");
  });

  it("names the publisher the page was narrowed to", () => {
    const markup = render(stateWith({}, { skillsSearch: search({ owner: "microsoft" }) }));
    expect(markup).toContain("from microsoft");
  });

  it("marks a result this machine already holds, and offers to fetch it rather than duplicate it", () => {
    const markup = render(
      stateWith({ skills: [downloaded()], counts: { skills: 1, enabled: 0, downloaded: 1 } }, {
        skillsSearch: search(),
      }),
    );
    expect(markup).toContain("already here");
    expect(markup).toContain(">fetch it again<");
    expect(markup).not.toContain(">install<");
  });

  it("fetches one at a time: the pressed row says so and no other row offers it", () => {
    const markup = render(
      stateWith(
        { skills: [downloaded(), definition()], counts: { skills: 2, enabled: 1, downloaded: 1 } },
        {
          skillsSearch: search({ results: [hit(), hit({ name: "azure-diagnostics" })] }),
          skillsFetching: "microsoft/azure-skills@azure-prepare",
        },
      ),
    );
    expect(markup).toContain(">fetching…<");
    // Both rows are greyed — the fetcher answers one at a time, and a refusal the panel could have
    // prevented is a refusal it should have prevented.
    expect(markup.match(/<button type="button" disabled=""[^>]*>/g)?.length).toBeGreaterThanOrEqual(3);
    // The row's own update button is greyed for the same reason.
    expect(markup).toContain('disabled=""');
  });

  it("offers to hide the results, and says that changes nothing", () => {
    const markup = render(stateWith({}, { skillsSearch: search() }));
    expect(markup).toContain(">hide the results<");
    expect(markup).toContain("the results were never written to disk");
  });
});

describe("a downloaded skill in the list", () => {
  it("carries the chip, the repository it came out of, and an update button", () => {
    const markup = render(
      stateWith({ skills: [downloaded()], counts: { skills: 1, enabled: 0, downloaded: 1 } }),
    );
    expect(markup).toContain(">downloaded<");
    expect(markup).toContain("microsoft/azure-skills@azure-prepare");
    expect(markup).toContain(">update<");
    // It arrived switched off, and the row says so rather than the panel implying otherwise.
    expect(markup).toContain("switched off");
    expect(markup).toContain("1 downloaded");
  });

  it("counts the files that came beside it, and says they were never read", () => {
    const markup = render(
      stateWith({
        skills: [downloaded({ extra_files: 2 })],
        counts: { skills: 1, enabled: 0, downloaded: 1 },
      }),
    );
    expect(markup).toContain("2 other file(s) came with it");
    expect(markup).toContain("They are counted and not read");
  });

  it("offers no update on a skill that was not fetched from anywhere", () => {
    const markup = render(stateWith({}));
    expect(markup).not.toContain(">update<");
    expect(markup).not.toContain("skill-origin");
  });

  it("says the hash an update is compared against, and that it is not a signature", () => {
    const markup = render(
      stateWith({ skills: [downloaded()], counts: { skills: 1, enabled: 0, downloaded: 1 } }),
    );
    expect(markup).toContain(`${"a".repeat(64)} when it arrived`);
    expect(markup).toContain("It is not a signature");
  });
});

describe("every control the panel emits", () => {
  it("says what it does, in a bubble, in each state the panel can be in", () => {
    // The same gate as the job panel's: a bubble is where the *why* of a control lives, and prose that
    // exists only in the source can be dropped by an edit that breaks nothing else. The proposal state
    // is the one that matters most here — the confirmation step is five controls the person has never
    // seen before, and it only exists after a distillation.
    const notice: SkillsRejected = {
      reason: "a skill name is at most 80 characters; this one is 91",
      fields: ["name"],
    };
    for (const state of [
      { ...initialState, link: { state: "open" as const, attempts: 0 } },
      stateWith({}, { skillsNotice: notice }),
      stateWith({ enabled: false, omitted: 1, injected: 0 }, { skillProposal: proposal() }),
      // The download states (ADR-093), which are the newest controls on this panel and the ones nobody
      // has muscle memory for: the search box while it waits, a page of results with one install each,
      // a fetched row with its update button, and a machine that has no fetcher to search with.
      stateWith({}, { skillsSearch: search(), skillsSearching: true }),
      stateWith(
        { skills: [downloaded(), definition()], counts: { skills: 2, enabled: 1, downloaded: 1 } },
        { skillsSearch: search(), skillsFetching: "microsoft/azure-skills@azure-prepare" },
      ),
      stateWith({ can_download: false, fetcher: "no `skills` CLI found — looked beside the bundle" }),
    ]) {
      expect(untippedControls(render(state))).toEqual([]);
    }
  });

  it("no bubble sits inside the label that names its control", () => {
    // (E2, 2026-11-12 audit) NINE controls on this panel had their bubble inside their own
    // `<label>` — the distil note, the three proposal fields, the two search boxes, the two
    // write-form fields and every row's enable box — so each one's accessible name was the
    // whole sentence. The states below carry all nine; see `labelStainedControls` for the law.
    for (const state of [
      stateWith({}, { skillProposal: proposal() }),
      stateWith(
        { skills: [downloaded(), definition()], counts: { skills: 2, enabled: 1, downloaded: 1 } },
        { skillsSearch: search() },
      ),
    ]) {
      expect(labelStainedControls(render(state))).toEqual([]);
    }
  });
});

describe("the name and note boxes say their caps (ADR-191)", () => {
  /*
    (the person's 2026-11-15 ask) Both name boxes and the distill note box carry `maxLength`
    caps no keystroke can break, so the popup half of the ask has nothing reachable here and
    the tooltip half does: each cap, stated from the same constant `maxLength` and the submit
    gate read. The row's own audit caught the two search boxes short: their ceilings were
    spelled only in the SUBMIT button's tooltip and nowhere above the boxes themselves, and
    the confirmation card's one-line summary box (a `maxLength` of 300) was silent too, so the
    keyword, publisher and summary tooltips say theirs as well — six boxes, six ceilings.
  */
  it("six caps, spelled", () => {
    expect(
      (
        skillsPanelSource.match(
          /\$\{NAME_LIMIT\} characters, and the box stops typing past that\./g,
        ) ?? []
      ).length,
    ).toBe(2);
    expect(skillsPanelSource).toMatch(
      /\$\{NOTE_LIMIT\} characters, and the box stops typing past that\./,
    );
    expect(skillsPanelSource).toMatch(
      /\$\{QUERY_LIMIT\} characters, and the box stops typing past that\./,
    );
    expect(skillsPanelSource).toMatch(
      /\$\{OWNER_LIMIT\} characters, and the box stops typing past that\./,
    );
    // The confirmation card's one-line summary box: a bare `maxLength={300}`, whose tooltip
    // never named the number. The row caught it while reading the boxes the person typed into.
    expect(skillsPanelSource).toContain(
      "capped at 300 characters, and the box stops typing past that.",
    );
  });
});
