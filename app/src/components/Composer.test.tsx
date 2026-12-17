import type { ComponentProps } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import {
  Composer,
  imeComposing,
  MAX_ATTACHMENTS,
  MAX_INPUT,
  type PendingAttachment,
} from "./Composer";
// The composer's own source, through Vite's `?raw` — the same route `SettingsPanel.test.tsx` takes
// for a keydown handler this suite cannot fire without a jsdom.
import composerSource from "./Composer.tsx?raw";
import { untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `JobsPanel.test.tsx`. So what is under test is which controls the composer draws for a given state,
 * and what it says about each: the keyboard behaviour in `onKeyDown` is measured in the real window by
 * `scripts/ui-probe.mjs`, and what a send does to the turn is the backend's own tests.
 */
function render(over: Partial<ComponentProps<typeof Composer>> = {}): string {
  return renderToStaticMarkup(
    <Composer
      value=""
      onChange={() => undefined}
      onSubmit={() => undefined}
      onStop={() => undefined}
      onNewConversation={() => undefined}
      onDistilSkill={() => undefined}
      canDistil
      distilBlocked={null}
      canQueue
      queueBlocked={null}
      onSendToQueue={() => undefined}
      busy={false}
      online
      canSend
      attachments={[]}
      onPickFiles={() => undefined}
      onRemoveAttachment={() => undefined}
      notice=""
      thinkingShown={false}
      onToggleThinking={() => undefined}
      reasoningEffort="auto"
      reasoningOptions={["auto", "none", "low", "medium", "high"]}
      onReasoningEffort={() => undefined}
      {...over}
    />,
  );
}

function file(name: string, over: Partial<PendingAttachment> = {}): PendingAttachment {
  return { key: `f_${name}`, name, bytes: 2048, state: "ready", id: `att_${name}`, ...over };
}

describe("the composer", () => {
  it("says what it is waiting for, and still describes the box it disabled", () => {
    const html = render({ online: false, canSend: false });
    expect(html).toContain("disabled=\"\"");
    expect(html).toContain("waiting for the backend…");
    // The bubble is not taken away with the ability to use the control. A person reading a greyed box
    // is exactly the person who wants to know why, and a control that goes silent when disabled is how
    // a window ends up with a mystery instead of a reason.
    expect(untippedControls(html)).toEqual([]);
  });

  it("swaps Send for Stop while an answer is being written, and describes whichever is there", () => {
    const idle = render();
    expect(idle).toContain(">Send<");
    expect(idle).not.toContain(">Stop<");
    const busy = render({ busy: true });
    expect(busy).toContain(">Stop<");
    expect(busy).not.toContain(">Send<");
    // Not one shared bubble between the two: the two states ask for opposite things, and the text that
    // explains stopping is wrong about sending.
    expect(idle).toContain("Sends this message and starts a turn.");
    expect(busy).toContain("Stops the answer being written and keeps what had already arrived.");
    expect(untippedControls(idle)).toEqual([]);
    expect(untippedControls(busy)).toEqual([]);
  });

  it("says in the new-conversation bubble what happens to the answer still being written", () => {
    // The button is enabled mid-turn on purpose, and the one thing a person cannot guess about
    // pressing it then is whether the half-written answer is lost. The bubble answers that, and only
    // in the state where the question exists.
    expect(render({ busy: true })).toContain("The answer that was still being written is stopped first");
    expect(render()).not.toContain("is stopped first");
  });

  it("draws no skill button at all in a build without the skills layer", () => {
    const html = render({ canDistil: false });
    expect(html).not.toContain("Suggest a skill");
    expect(html).not.toContain("composer_distil_skill");
    expect(untippedControls(html)).toEqual([]);
  });

  it("keeps the skill button and puts the reason it is blocked in the bubble, not the label", () => {
    const html = render({ distilBlocked: "an answer is being written" });
    expect(html).toContain("Suggest a skill");
    expect(html).toContain("Cannot be used right now: an answer is being written.");
    // The label stays the same in every state, so the button is still findable by name; what changes is
    // the sentence a person reads before deciding to wait.
    expect(html).toMatch(/<button type="button" class="action quiet" disabled=""[^>]*>Suggest a skill/);
    expect(untippedControls(html)).toEqual([]);
  });

  it("draws no queue hand-off at all in a build without the queue layer", () => {
    // ADR-202, the same capability law as the skill button: `queue` is null when this build's hello
    // carried no queue surface, and a button that pressed into nothing would be a claim about the
    // build the build did not make.
    const html = render({ canQueue: false });
    expect(html).not.toContain("Send to jobs queue");
    expect(html).not.toContain("composer_queue");
    expect(untippedControls(html)).toEqual([]);
  });

  it("seats the queue hand-off between the skill button and the thinking switch", () => {
    // ADR-202. The ask named the seat — "between the suggest a skill and show thinking button" — and
    // a seat is a claim about markup order, so it is pinned that way, like "Attach left of Send" and
    // the effort picker's adjacency to the switch. All three are drawn in the default state.
    const html = render();
    const skill = html.indexOf(">Suggest a skill<");
    const handOff = html.indexOf(">Send to jobs queue<");
    const thinking = html.indexOf(">Show thinking<");
    expect(skill).toBeGreaterThan(-1);
    expect(handOff).toBeGreaterThan(skill);
    expect(handOff).toBeLessThan(thinking);
  });

  it("keeps the queue hand-off and puts the reason it waits in the bubble, not the label", () => {
    // ADR-202's blocked posture, copied from the skill button on purpose: the button stays drawn and
    // disabled because the reason is worth reading — and here the reason matters more than usual,
    // because the ask's whole point is pressing this mid-answer, so what is NOT a reason ("an answer
    // is being written") had to be decided and is pinned by the default render drawing an enabled
    // button with `busy` nowhere in its block below.
    const html = render({ queueBlocked: "files are in the box; the queue takes words only" });
    expect(html).toContain("Send to jobs queue");
    expect(html).toContain("Cannot be used right now: files are in the box; the queue takes words only");
    expect(html).toMatch(/<button type="button" class="action quiet" disabled=""[^>]*>Send to jobs queue/);
    expect(untippedControls(html)).toEqual([]);
  });

  it("says on the hand-off what the worker inherits, when it pauses, and when the popup rings", () => {
    // ADR-202. The ask's core idea gets its words where the decision is made: the job runs under
    // THIS build's permissions and enabled skills (the person asked for inheritance, and a bubble
    // promising a worker with its own rules would be a security claim the page invented), an
    // over-ceiling row pauses and comes back on its own, and the popup is what says so. The last
    // sentence is the one that keeps the two answers straight: the worker never answers in this
    // window. No apostrophes in the asserted fragments — static markup escapes them to `&#x27;`.
    const html = render();
    expect(html).toContain("to a background worker and clears the box");
    expect(html).toContain("permissions and its enabled skills");
    expect(html).toContain("paused and resumes on its own as seats open");
    expect(html).toContain("a popup says so over this window");
    expect(html).toContain("the worker never answers you here");
  });

  it("still offers the hand-off while an answer is being written, greyed only with the rest", () => {
    // The one deliberate difference from `Suggest a skill`, and the ask's point: a worker is exactly
    // what you launch mid-answer, so `busy` is not a blocker (App keeps it out of `queueBlocked`, and
    // the provider's single inference slot serialises the two answers itself). Offline still greys
    // it — a press with nothing connected is a click with no answer, like every other control.
    const busy = render({ busy: true });
    expect(busy).toContain(">Send to jobs queue<");
    expect(busy).not.toMatch(/<button[^>]*disabled=""[^>]*>Send to jobs queue/);
    const offline = render({ online: false, canSend: false });
    expect(offline).toContain(">Send to jobs queue<");
    expect(offline).toMatch(/<button[^>]*disabled=""[^>]*>Send to jobs queue/);
  });

  it("stops the box at the length the turn command allows", () => {
    // The number itself is pinned to the backend's field by `test_events.py`; what is pinned here is
    // that the box actually carries it, since the bubble quotes the limit as a reason. Spelled as the
    // markup spells it: static markup keeps React's prop name, and the browser reads the same value.
    expect(render()).toContain(`maxLength="${MAX_INPUT}"`);
  });

  it("counts characters only once the message is long enough for the count to mean anything", () => {
    expect(render({ value: "short" })).not.toMatch(/[\d, ]+ chars/);
    // The grouping separator is the reader's locale's, not this file's, so the assertion is about the
    // digits and the word, and tolerates whatever the machine puts between them.
    expect(render({ value: "x".repeat(4200) })).toMatch(/4\D{0,2}200 chars/);
  });

  it("puts Attach to the left of whichever button is drawn", () => {
    // "Left of Send" is what was asked for, and it is a claim about the markup's order rather than
    // about CSS, so this is where it is pinned. The busy case matters just as much: Send is not
    // drawn then, and an attach control that moved or vanished mid-answer would be a composer that
    // changes shape while you are using it.
    const idle = render();
    expect(idle.indexOf(">Attach<")).toBeGreaterThan(-1);
    expect(idle.indexOf(">Attach<")).toBeLessThan(idle.indexOf(">Send<"));
    const busy = render({ busy: true });
    expect(busy.indexOf(">Attach<")).toBeLessThan(busy.indexOf(">Stop<"));
    expect(untippedControls(idle)).toEqual([]);
    expect(untippedControls(busy)).toEqual([]);
  });

  it("says what attaching a file does, and now says which files the model is shown", () => {
    // The sentence carries the things a person would otherwise assume wrongly: that the model has
    // seen the contents of every file (it has not — only a small picture), that a file it was *not*
    // shown still needs a tool to read (and that tool is decided like any other call), and that file
    // contents are data and not instructions. If the sentence is ever dropped, the feature reads as
    // "the model can see my file" — which is exactly the misunderstanding it exists to prevent.
    // Two assertions moved on 2026-10-21 and one more moved on 2026-11-06 with ADR-152: the bubble
    // used to promise "nothing here reads the file", true while no path led from an attachment to the
    // model's sight, false the moment a small picture was copied out to be shown as a picture. The
    // test moved with the sentence rather than the sentence being kept for the test's sake.
    const html = render();
    expect(html).toContain("shown to the model as a picture");
    // The original is still never opened, and the copy is still where the work happens.
    expect(html).toContain("original is never");
    // What the model is handed, item by item — the same four fields `attachment_block` prints. The
    // apostrophe in "copy's" is escaped in the markup, so the assertion stops before it.
    expect(html).toContain("the name, the size, the type and that copy");
    expect(html).toContain("decided like any other call");
    expect(html).toContain("four MiB each");
  });

  it("paints a chip per file with its size, and keeps a refused one on screen with the reason", () => {
    const html = render({
      attachments: [
        file("report.pdf"),
        file("notes.txt", { state: "uploading" }),
        file("huge.bin", {
          state: "failed",
          error: "the file is 9,300,000 bytes and the limit is 4,194,304",
        }),
      ],
    });
    expect(html).toContain("report.pdf");
    expect(html).toContain("2,048 bytes");
    expect(html).toContain("uploading…");
    expect(html).toContain("not attached");
    expect(html).toContain("the file is 9,300,000 bytes and the limit is 4,194,304");
    // The id the backend answered with is deliberately not painted anywhere: it is a handle for
    // the next command, not something a person would recognise.
    expect(html).not.toContain("att_report.pdf");
    expect(untippedControls(html)).toEqual([]);
  });

  it("stops taking files at the same number the backend stops taking them", () => {
    const picked = Array.from({ length: MAX_ATTACHMENTS }, (_unused, index) =>
      file(`f${index}.txt`),
    );
    const html = render({ attachments: picked });
    expect(html).toMatch(/<button type="button" class="action quiet" disabled=""[^>]*>Attach/);
    expect(html).toContain("Four files is the limit for one message");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says out loud when a pick went past the cap, instead of dropping files quietly", () => {
    const html = render({ notice: "2 file(s) not added — a message carries 4." });
    expect(html).toContain("2 file(s) not added");
  });

  it("offers no file filter, because this window does not decide what is worth attaching", () => {
    // The person chose "any file". An `accept` list here would be this app guessing which kinds
    // of file a model it cannot read is allowed to be shown.
    expect(render()).toMatch(/<input[^>]*type="file"[^>]*multiple/);
    expect(render()).not.toContain('accept="');
  });

  it("draws a way to empty the box only when there is something in it to empty", () => {
    // The one control in this form that comes and goes rather than sitting there disabled. The
    // others stay drawn because the backend would refuse them in a sentence worth reading; an
    // empty box has no sentence to read, and a disabled cross over nothing is decoration.
    expect(render()).not.toContain("composer-clear");
    const html = render({ value: "une question qu'on ne veut plus envoyer" });
    expect(html).toContain('aria-label="Clear what you have typed"');
    // `type="button"`, because the field sits inside a form whose submit handler sends the turn:
    // a clear button that submitted would answer the opposite of the click.
    expect(html).toMatch(/<button type="button" class="composer-clear"/);
    expect(untippedControls(html)).toEqual([]);
  });

  it("says what emptying the box does not do", () => {
    // The two things a person would otherwise guess: that this is the same as Esc, and that it
    // takes the files with it — which it does not, and a file already uploaded stays on the
    // backend's disk exactly as the sentence under the Remove buttons says.
    const html = render({ value: "des mots de trop" });
    expect(html).toContain("Empties the box.");
    expect(html).toContain("files picked for this message are left alone");
    expect(html).toContain("Esc stops the answer");
  });

  it("puts the cross in the field, over the files that belong to the same message", () => {
    // Pinned as markup order rather than as CSS: the field is the thing it empties, and the
    // attachments list is the thing it leaves alone, so the two have to stay legible in that order
    // when a later change moves either one.
    const html = render({ value: "une question", attachments: [file("notes.pdf")] });
    const field = html.slice(
      html.indexOf('class="composer-field"'),
      html.indexOf('class="composer-actions"'),
    );
    expect(field).toContain("composer-clear");
    expect(field.indexOf("composer-clear")).toBeLessThan(field.indexOf("composer-attachments"));
  });

  it("draws the reasoning switch before any reasoning exists to switch", () => {
    // ADR-087's bootstrap. The block that holds the notes is drawn only for an answer that carries
    // notes, and an answer carries notes only after this switch has been turned on — so a control
    // that lived only there could never be reached. This render has no messages at all, which is
    // the state a fresh window opens in, and the switch is still there.
    const html = render();
    expect(html).toContain(">Show thinking<");
    expect(html).toContain('data-shown="false"');
    // No apostrophe in any of these: `renderToStaticMarkup` escapes it to `&#x27;`, and an
    // assertion written against the sentence as it is typed fails on the markup as it is printed.
    expect(html).toContain("working notes above its answer in this window");
  });

  it("says which way the reasoning switch is set, and changes its own sentence with it", () => {
    const on = render({ thinkingShown: true });
    expect(on).toContain(">Hide thinking<");
    expect(on).toContain('data-shown="true"');
    expect(on).toContain("working notes in this window and asks the backend to stop sending them");
    expect(on).not.toContain("working notes above its answer");
  });

  it("greys the reasoning switch out with the rest when there is no backend to ask", () => {
    // The preference itself could still flip, but the half that opens the channel is a command, and
    // a control that looks usable with nothing connected is how a click ends up unexplained.
    const html = render({ online: false, canSend: false });
    expect(html).toMatch(/disabled="" data-shown="false"/);
    expect(html).toContain(">Show thinking<");
  });

  it("offers the effort picker immediately right of the thinking switch", () => {
    // ADR-201. The person asked for the picker "at rught of the thinking button" — the adjacency is
    // what makes the bare word in the box read as *thinking* effort rather than some other dial, so
    // it is pinned as markup order, the same way "Attach left of Send" is pinned above.
    const html = render();
    expect(html).toContain('class="composer-effort"');
    expect(html).toContain(">effort<");
    expect(html.indexOf(">Show thinking<")).toBeLessThan(html.indexOf("<select"));
  });

  it("puts the schema's own options in the picker, in the schema's own order, inventing none", () => {
    // The list arrives with the described row (`options`, read off the config `Literal` by
    // `options_for`); the page's dropdown is a view of it. A picker that reordered the list or
    // added its own word would be a second source of the contract — the law `protocol.ts:28-34`
    // already states for the settings panel, now pinned for this control too.
    const html = render();
    const block = /<select\b[^>]*>([\s\S]*?)<\/select>/.exec(html)?.[1] ?? "";
    const words = [...block.matchAll(/<option value="([^"]+)"/g)].map((m) => m[1]);
    expect(words).toEqual(["auto", "none", "low", "medium", "high"]);
    // The process's current value is the selected one — what the box shows is a reading, not a guess.
    expect(block).toContain('<option value="auto" selected=""');
  });

  it("reflects the effort the process is actually running at, not the shipped default", () => {
    const html = render({ reasoningEffort: "high" });
    const block = /<select\b[^>]*>([\s\S]*?)<\/select>/.exec(html)?.[1] ?? "";
    expect(block).toContain('<option value="high" selected=""');
    expect(block).not.toContain('<option value="auto" selected=""');
  });

  it("draws no effort picker while no row describes one, or while the schema offers no choices", () => {
    // A control offering choices the schema never named is a claim about the build the build did
    // not make — the same rule that hides `Suggest a skill` from a build without the skills layer.
    for (const over of [{ reasoningOptions: [] }, { reasoningEffort: null }]) {
      const html = render(over);
      expect(html).not.toContain("<select");
      expect(html).not.toContain("composer_effort");
      expect(untippedControls(html)).toEqual([]);
    }
  });

  it("greys the effort picker out with the rest when there is no backend to ask", () => {
    // The pick is a settings patch, and a patch with nothing connected is a click with no answer.
    const html = render({ online: false, canSend: false });
    expect(html).toMatch(/<select\b[^>]*disabled=""/);
  });

  it("hands the picked word to the prop at the select's own change", () => {
    // The `?raw` route again (the IME guard above is why the route exists): no jsdom here to fire a
    // change event, so the wiring is pinned in the source — and App.tsx pins the other half by
    // feeding that handler to `patchSettings` for exactly this path.
    const selectBlock = /<select\b[\s\S]*?<\/select>/.exec(composerSource)?.[0] ?? "";
    expect(selectBlock).not.toBe("");
    expect(selectBlock).toContain("onReasoningEffort(event.target.value)");
  });

  it("says that the notes are never stored, on the control that turns them on", () => {
    // The claim ADR-087 amends ADR-004 to make, put where the decision is actually made.
    for (const over of [{}, { thinkingShown: true }]) {
      expect(render(over)).toContain("The notes are never stored");
    }
  });

  it("describes every control it draws, in every state it can be in", () => {
    for (const over of [
      {},
      { value: "une question en train d'être écrite" },
      { busy: true },
      { online: false, canSend: false },
      { canDistil: false, busy: true },
      { canQueue: false, busy: true },
      { distilBlocked: "this conversation has nothing in it to read" },
      { queueBlocked: "nothing is written in the box" },
      { attachments: [file("notes.pdf")], queueBlocked: "files are in the box; the queue takes words only — remove them first" },
      { attachments: [file("a.png"), file("b.bin", { state: "uploading" })] },
      { attachments: [file("c.md", { state: "failed", error: "the file is empty" })], busy: true },
      { thinkingShown: true, busy: true },
    ]) {
      expect(untippedControls(render(over))).toEqual([]);
    }
  });
});

describe("the composer: an Enter an input method is still holding", () => {
  // An East Asian input method builds a word across several keystrokes, and the Enter that commits
  // that word into the box reports `key: "Enter"` on the way in — the same Enter the composer reads
  // as "send". The window measured it: typing a Japanese phrase and pressing Enter to place it sent
  // the half-composed fragment as a turn. The guard is asserted as the predicate the handler calls,
  // because there is no jsdom here to dispatch a composition keydown, and the call site is pinned in
  // the source — the division `?raw` already makes for a stylesheet rule.
  it("tells a committed keystroke from a composition keystroke", () => {
    // A plain Enter: no flag set, and the key code is the key's own.
    expect(imeComposing({ nativeEvent: { isComposing: false }, keyCode: 13 })).toBe(false);
    // The modern flag, and the older engine's only signal — every keystroke an input method holds
    // reports code 229 — either one alone is enough to hold the keystroke back.
    expect(imeComposing({ nativeEvent: { isComposing: true }, keyCode: 13 })).toBe(true);
    expect(imeComposing({ nativeEvent: { isComposing: false }, keyCode: 229 })).toBe(true);
    // A frame that spells neither: an engine with no flag, pressing a real Enter.
    expect(imeComposing({ nativeEvent: {}, keyCode: 13 })).toBe(false);
  });

  it("holds the send behind that predicate", () => {
    // The send branch used to act on the key alone. The guard has to sit inside that branch and
    // ahead of `preventDefault` and `onSubmit`, so a composition Enter neither sends a turn nor
    // claims the keystroke from the input method that is still using it.
    const branch =
      /if \(event\.key === "Enter" && !event\.shiftKey\) \{([\s\S]*?)\n    \}/.exec(
        composerSource,
      )?.[1] ?? "";
    expect(branch).not.toBe("");
    expect(branch).toContain("if (imeComposing(event)) return;");
    expect(branch.indexOf("imeComposing")).toBeLessThan(branch.indexOf("onSubmit"));
  });
});
