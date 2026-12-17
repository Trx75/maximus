import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { StatusBar } from "./StatusBar";
import {
  canToggleHead,
  deriveDream,
  deriveDocuments,
  deriveHead,
  deriveJobs,
  deriveQueue,
  deriveMcp,
  deriveSkills,
  deriveVoice,
  initialState,
  reducer,
  type MaximusState,
} from "../state/reducer";
import type { Event, EventPayloads, EventType, VoiceStatus } from "../lib/protocol";
import { untippedControls } from "../lib/tipAudit";

/**
 * The microphone chip, rendered to a string rather than mounted — the same reason as
 * `PerfPanel.test.tsx`: there is no jsdom in this project's test setup, and every claim here is
 * about which words the chip puts on screen and which it leaves in the tooltip.
 *
 * These tests run the whole path: wire frames through the reducer, `deriveVoice` folding them,
 * and the chip drawing the result. A unit test on the label function alone would pass while the
 * fold dropped the field it reads.
 */

const MACHINE_VOICE: VoiceStatus = {
  available: ["voice.tts", "voice.asr", "voice.capture"],
  state: "off",
  devices: ["Microphone (USB 2.0 Camera)", "Microphone (NVIDIA Broadcast)"],
  voices: ["Microsoft Hortense Desktop (fr-FR)", "Microsoft Zira Desktop (en-US)"],
  language: "fr-FR",
  spoken_languages: ["fr", "en"],
  problems: [],
};

/** The same machine with the wake word configured (ADR-048). */
const WAKED: VoiceStatus = {
  ...MACHINE_VOICE,
  wake_enabled: true,
  wake_words: ["maximus"],
  sleep_words: ["merci maximus", "thank you maximus"],
  armed: false,
  wake_timeout_s: 12,
};

/**
 * Frames with a rising sequence number, because the reducer treats a number it has already seen
 * as a duplicate and drops it. A fixture that reused one would quietly test a window that never
 * received the wake frame.
 */
let seq = 0;
function ev<T extends EventType>(type: T, payload: EventPayloads[T]): Event {
  seq += 1;
  return { v: 1, seq, ts: "2026-10-18T06:00:00Z", type, payload } as Event;
}

function voiceHello(voice: VoiceStatus): Event {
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

function play(events: Event[]): MaximusState {
  return events.reduce(
    (state, event) => reducer(state, { type: "event", event, at: 1_000 }),
    initialState,
  );
}

function render(
  state: MaximusState,
  options: { canAskHelp?: boolean; canAskAbout?: boolean; canSeeHistory?: boolean; canSeeSecurity?: boolean } = {},
): string {
  return renderToStaticMarkup(
    <StatusBar
      hello={state.hello}
      health={state.health}
      link={{ state: "open", attempts: 0 }}
      voice={deriveVoice(state)}
      canListen
      onToggleMic={() => {}}
      onPickLanguage={() => {}}
      head={null}
      canToggleHead={false}
      onToggleHead={() => {}}
      onOpenSettings={() => {}}
      canAskHelp={options.canAskHelp ?? false}
      onOpenHelp={() => {}}
      canAskAbout={options.canAskAbout ?? false}
      onOpenAbout={() => {}}
      mcp={null}
      onOpenServers={() => {}}
      canRemember={false}
      onOpenMemory={() => {}}
      dream={null}
      onOpenDream={() => {}}
      jobs={null}
      onOpenJobs={() => {}}
      queue={deriveQueue(state)}
      onOpenQueue={() => {}}
      skills={null}
      onOpenSkills={() => {}}
      documents={null}
      onOpenDocuments={() => {}}
      onOpenMap={() => {}}
      canSeeHistory={options.canSeeHistory ?? false}
      onOpenHistory={() => {}}
      canSeeSecurity={options.canSeeSecurity ?? false}
      onOpenSecurity={() => {}}
    />,
  );
}

/**
 * The chip's visible words and its info bubble, pulled out of the rendered markup.
 *
 * The bubble is found the way a screen reader finds it — by the id the control names in
 * `aria-describedby` — rather than by a `title` attribute, because ADR-059 replaced the attribute
 * with a bubble that is in the document on every render. A test that reached for `title=` would
 * fail on a chip whose sentence is present and painted, which is the wrong thing to be told.
 *
 * The entities are decoded back because the bubble quotes the phrases it names: React writes
 * `say &quot;maximus&quot; to ask`, and a test asserting on `say "maximus" to ask` is asserting the
 * sentence a person actually reads, not the escaping that carried it.
 */
function micChip(html: string): { label: string; bubble: string } {
  // The button is the control; the span is the same chip on a machine with no capture path. The
  // span case has to reach past the dot inside it, which is why the two patterns are not one.
  const chip =
    /<button[^>]*data-chip="microphone"[\s\S]*?<\/button>/.exec(html) ??
    /<span[^>]*data-chip="microphone"[\s\S]*?<\/span>[^<]*<\/span>/.exec(html);
  if (chip === null) throw new Error("no microphone chip was rendered");
  const unescape = (text: string): string =>
    text.replace(/&quot;/g, '"').replace(/&#x27;/g, "'").replace(/&amp;/g, "&");
  const described = (/aria-describedby="([^"]*)"/.exec(chip[0]) ?? [])[1] ?? "";
  if (described === "") throw new Error("the microphone chip names no bubble");
  // The opening tag is matched on its own, and then checked for `role="tooltip"`, rather than
  // written as one pattern: attribute order in the markup is an implementation detail of
  // `InfoTip`, and a test that depends on it fails for a reason nobody should care about.
  const open = new RegExp(`<span[^>]*id="${described}"[^>]*>`).exec(html);
  if (open === null) throw new Error(`no bubble with id ${described} was rendered`);
  if (!open[0].includes('role="tooltip"')) throw new Error(`#${described} is not a tooltip`);
  const rest = html.slice(open.index + open[0].length);
  const bubble = unescape(rest.slice(0, rest.indexOf("</span>")));
  const label = unescape(chip[0].replace(/<[^>]*>/g, "")).trim();
  return { label, bubble };
}

/**
 * The bubble a rendered control points at, by the id in its own `aria-describedby`.
 *
 * The same lookup `micChip` does, for every other control in the bar: the bubble is found the way a
 * screen reader finds it rather than by a `title=` attribute, because ADR-059 replaced the attribute
 * with a bubble that is in the document on every render.
 */
function bubbleFor(html: string, control: RegExp): string {
  const tag = control.exec(html);
  if (tag === null) throw new Error("the control was not rendered");
  const described = (/aria-describedby="([^"]*)"/.exec(tag[0]) ?? [])[1] ?? "";
  if (described === "") throw new Error("the control names no bubble");
  const open = new RegExp(`<span[^>]*id="${described}"[^>]*>`).exec(html);
  if (open === null) throw new Error(`no bubble with id ${described} was rendered`);
  const rest = html.slice(open.index + open[0].length);
  return rest.slice(0, rest.indexOf("</span>"));
}

describe("the microphone chip and the wake word", () => {
  it("says mic open when no wake word is configured", () => {
    // The label every build had before ADR-048, and the one a build with the switch off keeps:
    // there is no wake state to report, and inventing one would be a claim the backend did not
    // make.
    const { label } = micChip(render(play([voiceHello(MACHINE_VOICE), ev("voice.state", { state: "idle" })])));
    expect(label).toBe("mic open");
  });

  it("says standby, not open, when the microphone is listening for a name", () => {
    // The whole reason the label changes. "mic open" over a wake-word microphone is the sentence
    // that sends someone straight into a request the assistant will not answer: the capture path
    // is live and the name still has to be said.
    const { label, bubble } = micChip(
      render(play([voiceHello(WAKED), ev("voice.state", { state: "idle" })])),
    );
    expect(label).toBe("wake · standby");
    expect(bubble).toContain('say "maximus" to ask');
    expect(bubble).toContain('"merci maximus" / "thank you maximus" to stop');
    expect(bubble).toContain("nothing for 12 s");
  });

  it("says the exchange stays open when the silence window is switched off", () => {
    // `wake_timeout_s: 0` is neither "no window information" nor "closes in nothing": it is the
    // arrangement the person at the machine asked for — say the name once, then keep talking until
    // the stop phrase. The tooltip has to carry that, because the worry it removes is having to
    // say the name again for every sentence, and a tooltip that goes quiet about the window leaves
    // that worry exactly where it was.
    const { bubble } = micChip(
      render(
        play([
          voiceHello({ ...WAKED, armed: true, wake_timeout_s: 0 }),
          ev("voice.state", { state: "idle" }),
        ]),
      ),
    );
    expect(bubble).toContain('say "merci maximus" / "thank you maximus" to close this exchange');
    expect(bubble).toContain("stays open until you say it");
    expect(bubble).not.toContain("nothing for");
  });

  it("flips to armed the moment the wake frame arrives, with no surface frame in sight", () => {
    // `voice.wake` is not replayed and `voice.status` does not follow an arm, so a chip that
    // waited for a surface frame would sit on "standby" through the whole exchange — which is
    // exactly the moment the person needs to know they can drop the name.
    const { label, bubble } = micChip(
      render(
        play([
          voiceHello(WAKED),
          ev("voice.state", { state: "idle" }),
          ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus", heard: "Maximus" }),
        ]),
      ),
    );
    expect(label).toBe("wake · armed");
    expect(bubble).toContain("armed");
    expect(bubble).toContain('say "merci maximus" / "thank you maximus" to close');
    // While armed the wake word is not what they need, so the tooltip does not lead with it.
    expect(bubble).not.toContain("to ask");
  });

  it("goes back to standby on the stop phrase, and keeps the reason the backend gave", () => {
    const state = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
      ev("voice.wake", { armed: false, reason: "heard 'merci maximus'", phrase: "merci maximus" }),
    ]);
    expect(deriveVoice(state)?.armed).toBe(false);
    expect(micChip(render(state)).label).toBe("wake · standby");
    // The reason is kept verbatim in state rather than folded into a bool: a timeout and a
    // phrase are different diagnoses, and the person changing the setting needs to know which
    // one they are changing.
    expect(state.voiceWake?.reason).toBe("heard 'merci maximus'");
  });

  it("never says armed over a closed microphone", () => {
    // The backend resets the armed state when the device closes and says so in a frame. A window
    // that connected after that has only the state frame, and "wake · armed" over a shut
    // microphone is the same class of lie as "listening" over a dead one.
    const state = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
      ev("voice.state", { state: "off" }),
    ]);
    expect(deriveVoice(state)?.armed).toBe(false);
    expect(micChip(render(state)).label).toBe("mic off");
  });

  it("keeps the transient labels, because they answer a different question", () => {
    // "did it hear me just now" is not a wake-word question. Overriding listening,
    // recognising and speaking with a wake state would trade the one piece of live feedback the
    // chip has for a fact that has not changed.
    for (const state of ["listening", "recognising", "speaking"] as const) {
      const played = play([
        voiceHello(WAKED),
        ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
        ev("voice.state", { state }),
      ]);
      expect(micChip(render(played)).label).toBe(state);
    }
  });

  it("says the sentence stops and nothing else does, while the assistant is speaking", () => {
    // The label stays a readout of the state, as it is in every other state; the action lives in
    // the bubble, per the house rule. What has to be in that sentence is the promise the click
    // does not make, because the obvious reading of a "speaking" chip is the `voice.stop` it used
    // to send — and that one closes the microphone.
    const { label, bubble } = micChip(
      render(play([voiceHello(WAKED), ev("voice.state", { state: "speaking" })])),
    );
    expect(label).toBe("speaking");
    expect(bubble).toContain("stop the sentence being read aloud");
    expect(bubble).toContain("microphone stays open");
    expect(bubble).not.toContain("Opens or closes the microphone");
  });

  it("keeps the open-and-close sentence in the bubble for every state that is not speaking", () => {
    // The other half of the same change: a bubble that promised the mid-sentence reading in the
    // state where there is no sentence would be describing a click that does something else.
    const { bubble } = micChip(
      render(play([voiceHello(WAKED), ev("voice.state", { state: "idle" })])),
    );
    expect(bubble).toContain("Opens or closes the microphone");
    expect(bubble).not.toContain("stop the sentence being read aloud");
  });

  it("reads armed from a reconnect hello, not from a wake frame the new process never sent", () => {
    // A wake moment belongs to the process that published it and is dropped on a new hello. The
    // standing answer is `voice.armed` in the snapshot, which is what lets a window opened in the
    // middle of an exchange draw the chip correctly.
    const before = play([
      voiceHello(WAKED),
      ev("voice.state", { state: "idle" }),
      ev("voice.wake", { armed: true, reason: "heard 'maximus'", phrase: "maximus" }),
    ]);
    expect(before.voiceWake).not.toBeNull();

    const reconnected = play([voiceHello({ ...WAKED, state: "idle", armed: true })]);
    expect(reconnected.voiceWake).toBeNull();
    expect(deriveVoice(reconnected)?.armed).toBe(true);
    expect(micChip(render(reconnected)).label).toBe("wake · armed");
    expect(deriveVoice(before)?.armed).toBe(true);
  });

  it("names the phrases rather than the switch, because a switch is not something you can say", () => {
    // A tooltip that says "wake word enabled" leaves the person guessing at a word, and a wrong
    // guess reads as a broken microphone. Both stop phrases are printed because the recogniser
    // picks the language of an utterance, not the configuration.
    const { bubble } = micChip(
      render(play([voiceHello(WAKED), ev("voice.state", { state: "idle" })])),
    );
    expect(bubble).toContain("wake word on");
    expect(bubble).toContain("maximus");
    expect(bubble).toContain("thank you maximus");
  });
});

describe("the help chip", () => {
  /** A hello from a build that found help pages beside its own executable (ADR-059). */
  function helpHello(): Event {
    return ev("session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: ["settings", "help"],
      model: "m",
      max_context: 100,
      settings: [],
      voice: MACHINE_VOICE,
    });
  }

  it("is not drawn when the process says it shipped no help pages", () => {
    // Gated on the capability rather than always drawn, so a package that lost its `help` folder
    // does not offer a button whose only answer is a refusal. `canAskHelp` is what the page derived
    // from that capability, and this is the assertion that the bar honours it.
    const html = render(play([voiceHello(MACHINE_VOICE)]), { canAskHelp: false });
    expect(html).not.toContain('data-chip="help"');
  });

  it("is drawn after the settings chip it explains", () => {
    const html = render(play([helpHello()]), { canAskHelp: true });
    expect(html).toContain('data-chip="help"');
    // Reading order is markup order, and the order was chosen: the help belongs beside the panel it
    // documents, not at the far end of the bar where a person looking for it would not think to look.
    expect(html.indexOf('data-chip="help"')).toBeGreaterThan(html.indexOf("settings</button>"));
  });

  it("says what clicking it does, in a bubble the button points at", () => {
    const html = render(play([helpHello()]), { canAskHelp: true });
    const bubble = bubbleFor(html, /<button[^>]*data-chip="help"[^>]*>/);
    // The two facts worth knowing before the click: that the page opens in the person's own browser
    // rather than in a window here, and that reading it needs no network and nothing installed.
    expect(bubble).toContain("your own browser");
    expect(bubble).toContain("nothing to install");
  });
});

describe("the about chip", () => {
  /** A hello from a process that answers `about.*` (ADR-071). */
  function aboutHello(): Event {
    return ev("session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: ["settings", "help", "about"],
      model: "m",
      max_context: 100,
      settings: [],
      voice: MACHINE_VOICE,
    });
  }

  it("is not drawn when the process answers no about command", () => {
    // The same shape of gate as the help beside it, and the same reason: a newer window beside an
    // older sidecar would otherwise draw a button whose only answer is silence.
    const html = render(play([voiceHello(MACHINE_VOICE)]), { canAskAbout: false });
    expect(html).not.toContain('data-chip="about"');
  });

  it("is drawn to the right of the help chip it belongs with", () => {
    const html = render(play([aboutHello()]), { canAskHelp: true, canAskAbout: true });
    expect(html).toContain('data-chip="about"');
    // The order is the ask: "what does this do" and "what am I running" are asked in the same breath,
    // and the second one is asked of the help's neighbour rather than at the far end of the bar.
    expect(html.indexOf('data-chip="about"')).toBeGreaterThan(html.indexOf('data-chip="help"'));
  });

  it("says what clicking it does, in a bubble the button points at", () => {
    const html = render(play([aboutHello()]), { canAskAbout: true });
    const bubble = bubbleFor(html, /<button[^>]*data-chip="about"[^>]*>/);
    // The three facts worth knowing before the click: that the numbers come from this build's own
    // files, that the date it shows is labelled by how it was found, and that the software credits
    // are here rather than nowhere.
    expect(bubble).toContain("own files");
    expect(bubble).toContain("newest commit");
    expect(bubble).toContain("licence report");
  });
});

describe("the history chip", () => {
  /** A hello from a sidecar that opened a conversation store (`__main__.py` adds "history"). */
  function storeHello(): Event {
    return ev("session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: ["settings", "persistence", "history"],
      model: "m",
      max_context: 100,
      settings: [],
      voice: MACHINE_VOICE,
    });
  }

  it("is not drawn when this build keeps no conversation log", () => {
    // The same shape of gate as every other chip: the sidecar adds the capability only when it
    // opened a store, and a chip that opens a drawer with nothing to list is a control that
    // misdescribes the machine. Deriving it from `state.messages.length` instead would draw the
    // chip for a build that keeps nothing in memory and nothing on disk.
    const html = render(play([voiceHello(MACHINE_VOICE)]), { canSeeHistory: false });
    expect(html).not.toContain('data-chip="history"');
  });

  it("is drawn immediately left of the settings chip it was asked to sit beside", () => {
    const html = render(play([storeHello()]), { canSeeHistory: true });
    expect(html).toContain('data-chip="history"');
    // Reading order is markup order, and this one is the request itself: the chip belongs to the
    // left of settings, not at the far end of the bar. Asserted against the settings chip rather
    // than a fixed index, so the bar can grow on its right without breaking this.
    // The settings chip has to be in this render for the comparison to mean anything — `storeHello`
    // carries the `settings` capability, so it is, and this says so rather than letting an
    // `indexOf` of -1 pass for a bar that stopped drawing the neighbour.
    expect(html).toContain('data-chip="settings"');
    expect(html.indexOf('data-chip="history"')).toBeLessThan(html.indexOf('data-chip="settings"'));
  });

  it("says what clicking it does, and what the destructive half of it takes", () => {
    const html = render(play([storeHello()]), { canSeeHistory: true });
    const bubble = bubbleFor(html, /<button[^>]*data-chip="history"[^>]*>/);
    // The facts worth knowing before the click: that a conversation can be written out as a file,
    // that deleting one is for good, and that the memories it produced are a separate layer and
    // stay — the last of these is the one a person is most likely to assume wrongly.
    expect(bubble).toContain("markdown file");
    expect(bubble).toContain("for good");
    expect(bubble).toContain("separate layer");
  });
});

describe("the security chip (ADR-194)", () => {
  it("is not drawn on a build that has no grant journal to open", () => {
    // The capability word rides the hello only when the sidecar built a store — the same gating as
    // the history chip beside it, and for the same reason: a chip that opens a panel saying "no
    // journal" is a control that misdescribes the machine.
    const html = render(play([voiceHello(MACHINE_VOICE)]), { canSeeSecurity: false });
    expect(html).not.toContain('data-chip="security"');
  });

  it("is drawn when the capability is present, among the drawer chips and not the status chips", () => {
    const html = render(play([voiceHello(MACHINE_VOICE)]), { canSeeSecurity: true });
    expect(html).toContain('data-chip="security"');
    // After the microphone — which leads the bar — so the chip sits in the drawer half of it.
    expect(html.indexOf('data-chip="microphone"')).toBeLessThan(html.indexOf('data-chip="security"'));
  });

  it("says what the panel holds before the click: both journals, the window, and the rewrite rule", () => {
    // Static-pinned fragments, on the ADR-191 law: the bubble carries the facts a person should
    // know before opening — the 30-day window is a filter and not a delete, and the journal is
    // append-only — and pinning the words here is what stops them drifting behind a window.
    const html = render(play([voiceHello(MACHINE_VOICE)]), { canSeeSecurity: true });
    const bubble = bubbleFor(html, /<button[^>]*data-chip="security"[^>]*>/);
    expect(bubble).toContain("30 days");
    expect(bubble).toContain("refuses to rewrite");
    expect(bubble).toContain("opt in");
  });
});

/**
 * The bar with every chip drawn at once.
 *
 * Each chip is drawn only when the backend said it has something to show, so the ordinary `render`
 * above — which passes nulls for the five panel chips — is a bar with three controls. This one turns
 * them all on, which is what makes the audit below worth running: an audit can only check what is on
 * the page.
 */
function renderEvery(state: MaximusState): string {
  const head = deriveHead(state);
  return renderToStaticMarkup(
    <StatusBar
      hello={state.hello}
      health={state.health}
      link={{ state: "open", attempts: 0 }}
      voice={deriveVoice(state)}
      canListen
      onToggleMic={() => {}}
      onPickLanguage={() => {}}
      head={head}
      canToggleHead={canToggleHead(head, true)}
      onToggleHead={() => {}}
      onOpenSettings={() => {}}
      canAskHelp
      onOpenHelp={() => {}}
      canAskAbout
      onOpenAbout={() => {}}
      mcp={deriveMcp(state)}
      onOpenServers={() => {}}
      canRemember={state.memory !== null}
      onOpenMemory={() => {}}
      dream={deriveDream(state)}
      onOpenDream={() => {}}
      jobs={deriveJobs(state)}
      onOpenJobs={() => {}}
      queue={deriveQueue(state)}
      onOpenQueue={() => {}}
      skills={deriveSkills(state)}
      onOpenSkills={() => {}}
      documents={deriveDocuments(state)}
      onOpenDocuments={() => {}}
      onOpenMap={() => {}}
      canSeeHistory
      onOpenHistory={() => {}}
      canSeeSecurity
      onOpenSecurity={() => {}}
    />,
  );
}

/**
 * The bar with the jobs chip on it, which is drawn only once a `jobs.state` frame has
 * arrived. Built the way the other tests here are — a frame through the real reducer and
 * `deriveJobs` — because a unit test on the label function would pass while the fold dropped
 * the count the label reads.
 */
function renderJobs(state: MaximusState): string {
  return renderToStaticMarkup(
    <StatusBar
      hello={state.hello}
      health={state.health}
      link={{ state: "open", attempts: 0 }}
      voice={deriveVoice(state)}
      canListen
      onToggleMic={() => {}}
      onPickLanguage={() => {}}
      head={null}
      canToggleHead={false}
      onToggleHead={() => {}}
      onOpenSettings={() => {}}
      canAskHelp={false}
      onOpenHelp={() => {}}
      canAskAbout={false}
      onOpenAbout={() => {}}
      mcp={null}
      onOpenServers={() => {}}
      canRemember={false}
      onOpenMemory={() => {}}
      dream={null}
      onOpenDream={() => {}}
      jobs={deriveJobs(state)}
      onOpenJobs={() => {}}
      queue={deriveQueue(state)}
      onOpenQueue={() => {}}
      skills={null}
      onOpenSkills={() => {}}
      documents={null}
      onOpenDocuments={() => {}}
      onOpenMap={() => {}}
      canSeeHistory={false}
      onOpenHistory={() => {}}
      canSeeSecurity={false}
      onOpenSecurity={() => {}}
    />,
  );
}

function jobSurface(over: Partial<EventPayloads["jobs.state"]> = {}): EventPayloads["jobs.state"] {
  return {
    jobs: [],
    runs: [],
    counts: { jobs: 1, enabled: 1, runs: 3, failed: 0 },
    enabled: true,
    idle_only: true,
    catch_up: true,
    truncated: false,
    ...over,
  };
}

describe("the jobs chip", () => {
  it("counts a skipped occurrence in its number, and says the number holds two kinds", () => {
    // The backend adds up `status IN ('failed', 'skipped')`, so a job whose 09:00 occurrence
    // never started because the assistant was busy is in this figure. It belongs on the chip:
    // a scheduled thing that did not happen is what the bar exists to show without opening the
    // panel. What was wrong was the wording — the label said `2 failed` and the bubble said
    // `ended in error`, which reports a crash that never happened.
    const html = renderJobs(
      play([
        ev(
          "jobs.state",
          jobSurface({ counts: { jobs: 1, enabled: 1, runs: 3, failed: 2 } }),
        ),
      ]),
    );
    expect(html).toContain('data-state="error"');
    expect(html).toContain("2 failed or skipped");
    expect(bubbleFor(html, /<button[^>]*data-chip="jobs"[^>]*>/)).toContain(
      "ended in error or were skipped",
    );
  });

  it("says nothing about failures when every run answered", () => {
    const html = renderJobs(play([ev("jobs.state", jobSurface())]));
    expect(html).not.toContain('data-state="error"');
    // The word appears in the bubble as a description of what the chip would count; what must
    // be absent is the count itself and the sentence built from it.
    expect(html).not.toContain("failed or skipped");
    expect(html).not.toContain("run(s) ended in error");
  });

  it("says scheduled jobs, so the queue chip beside it can mean something else", () => {
    // ADR-202's rename, asked for in the person's own words. The old label was the bare "jobs",
    // which the new "jobs queue" chip two seats down would have quietly shared — and the ask named
    // the rename in the same sentence as the new chip, so the pairing is pinned here: these two
    // labels are different words saying different features. The count pairing stays where it was.
    const html = renderJobs(play([ev("jobs.state", jobSurface())]));
    const button = /<button[^>]*data-chip="jobs"[\s\S]*?<\/button>/.exec(html)?.[0] ?? "";
    expect(button).toContain("scheduled jobs · 1");
  });
});

function queueSurface(
  over: Partial<EventPayloads["queue.state"]> = {},
): EventPayloads["queue.state"] {
  return { rows: [], max_workers: 2, running: 0, waiting: 0, truncated: false, ...over };
}

describe("the jobs queue chip (ADR-202)", () => {
  it("is not drawn on a build with no queue layer at all", () => {
    // No `queue.state` frame means `deriveQueue` answers null, and the chip follows the capability
    // law every other drawer chip follows: a button opening a panel that answers nothing is a
    // claim about the build that the build did not make.
    expect(render(play([voiceHello(MACHINE_VOICE)]))).not.toContain('data-chip="queue"');
  });

  it("is the chip beside the schedule, immediately after the one it is not", () => {
    // The ask named the rename and the new chip in one breath; the placement is the window's answer
    // to it — a schedule is a *when* and a queue is a *who*, sitting side by side so the difference
    // is one glance wide. Pinned as markup order, the way the history/settings pairing is.
    const html = renderJobs(
      play([ev("jobs.state", jobSurface()), ev("queue.state", queueSurface())]),
    );
    expect(html).toContain('data-chip="jobs"');
    expect(html).toContain('data-chip="queue"');
    expect(html.indexOf('data-chip="jobs"')).toBeLessThan(html.indexOf('data-chip="queue"'));
  });

  it("counts what is owed a seat — both waiting words, past the painted window — and lights no dot", () => {
    // `waiting` is the store's whole-queue count, not a length of the truncated row list the panel
    // paints; the store suite's window-outrun pin keeps that number honest across a scroll. No dot
    // when nothing runs: an amber light claiming background work that has not started would be
    // telemetry this window has not measured.
    const html = renderJobs(play([ev("queue.state", queueSurface({ waiting: 5 })) ]));
    const button = /<button[^>]*data-chip="queue"[\s\S]*?<\/button>/.exec(html)?.[0] ?? "";
    expect(button).toContain("jobs queue · 5 waiting");
    expect(button).not.toContain("data-state=");
  });

  it("lights amber only while workers run, and shows the seat arithmetic in the bubble", () => {
    const html = renderJobs(
      play([ev("queue.state", queueSurface({ running: 2, max_workers: 3, waiting: 1 }))]),
    );
    const button = /<button[^>]*data-chip="queue"[\s\S]*?<\/button>/.exec(html)?.[0] ?? "";
    expect(button).toContain('data-state="queued"');
    expect(button).not.toContain('data-state="error"');
    const bubble = bubbleFor(html, /<button[^>]*data-chip="queue"[^>]*>/);
    expect(bubble).toContain("2/3 worker(s) running");
    expect(bubble).toContain("1 waiting for a free worker");
  });

  it("says before the click what the worker inherits and what the pause does", () => {
    // The ask's core idea, in the bubble a person reads before opening the drawer: the worker
    // carries THIS build's permissions and enabled skills — inheritance was asked for in the ask's
    // own words — and an over-ceiling row pauses rather than being refused. No apostrophes in the
    // asserted fragments: static markup escapes them to `&#x27;`.
    const bubble = bubbleFor(
      renderJobs(play([ev("queue.state", queueSurface({ max_workers: 1 }))])),
      /<button[^>]*data-chip="queue"[^>]*>/,
    );
    expect(bubble).toContain("permissions and enabled skills");
    expect(bubble).toContain("paused and resume on their own as seats open");
    expect(bubble).toContain("up to 1 worker(s) at once, none running");
  });
});

function docSource(over: Partial<EventPayloads["documents.state"]["sources"][number]> = {}) {
  return {
    root: "D:/Documents",
    added_at: "2026-11-08T18:00:00.000Z",
    indexed: 14,
    failed: 2,
    skipped: 1,
    chunks: 96,
    ...over,
  };
}

function docSurface(over: Partial<EventPayloads["documents.state"]> = {}): EventPayloads["documents.state"] {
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

describe("the documents chip", () => {
  // A hello that can draw the whole bar: `settings` for the right-hand neighbour, `history` for
  // the left one, so the ordering assertion below compares three real chips.
  function docHello(documents?: EventPayloads["documents.state"]): Event {
    return ev("session.hello", {
      backend_version: "0.1.0",
      protocol: 1,
      capabilities: ["settings", "persistence", "history", "documents"],
      model: "m",
      max_context: 100,
      settings: [],
      voice: MACHINE_VOICE,
      ...(documents === undefined ? {} : { documents }),
    });
  }

  it("is absent when the layer is absent, and present when a frame carries one", () => {
    // No `documents.state` frame means `deriveDocuments` hands null — the same no-chip mechanism
    // the dream/jobs/skills chips use, decided here by the fold and there by the capability word.
    const bare = renderEvery(play([docHello()]));
    expect(bare).not.toContain('data-chip="documents"');
    // A fresh window opens painted: the hello carries the surface, no extra frame needed.
    const painted = renderEvery(play([docHello(docSurface())]));
    expect(painted).toContain('data-chip="documents"');
    // The bar's own ordering: the chip sits between the two drawers it must not be confused with.
    expect(painted.indexOf('data-chip="history"')).toBeLessThan(painted.indexOf('data-chip="documents"'));
    expect(painted.indexOf('data-chip="documents"')).toBeLessThan(painted.indexOf('data-chip="settings"'));
  });

  it("the map chip rides the same gate as its sibling, and sits to its right (ADR-170)", () => {
    // The tenth drawer asks the documents layer its question, so its chip appears exactly when the
    // documents chip does — one gate, not a capability the bar would have to learn twice. A chip
    // for a map no layer can answer is a chip that opens an empty promise.
    const bare = renderEvery(play([docHello()]));
    expect(bare).not.toContain('data-chip="map"');
    const painted = renderEvery(play([docHello(docSurface())]));
    expect(painted).toContain('data-chip="map"');
    // The bar's ordering: `map` belongs beside `documents`, which is also what the probe's
    // roster cross-check (169) and the exclusive-open scan (166) both read off this bar.
    expect(painted.indexOf('data-chip="documents"')).toBeLessThan(painted.indexOf('data-chip="map"'));
    expect(painted.indexOf('data-chip="map"')).toBeLessThan(painted.indexOf('data-chip="settings"'));
  });

  it("counts the folders it points at, not the files inside them", () => {
    const html = renderEvery(
      play([
        docHello(),
        ev("documents.state", docSurface({ sources: [docSource(), docSource({ root: "D:/Other" })] })),
      ]),
    );
    expect(html).toContain("documents · 2");
    // A layer with nothing pointed at it still gets the chip, without the count.
    const empty = renderEvery(play([docHello(), ev("documents.state", docSurface({ sources: [] }))]));
    expect(empty).toContain('data-chip="documents"');
    expect(empty).not.toContain("documents ·");
  });

  it("puts an amber dot on the one state this machine can act on", () => {
    const walking = renderEvery(
      play([docHello(), ev("documents.state", docSurface({ running_root: "D:/Documents" }))]),
    );
    const chip = /<button[^>]*data-chip="documents"[^>]*>/.exec(walking)?.[0] ?? "";
    expect(walking.slice(walking.indexOf('data-chip="documents"'))).toContain('data-state="queued"');
    expect(chip).not.toBe("");
    expect(walking).toContain("documents · 1 · walking");
    // A finished walk is an outcome, and an off switch is a choice: neither dot on the idle chip.
    const idle = renderEvery(play([docHello(), ev("documents.state", docSurface())]));
    const idleChip = idle.slice(idle.indexOf('data-chip="documents"'));
    expect(idleChip.slice(0, idleChip.indexOf("</button>"))).not.toContain('class="dot"');
    const off = renderEvery(
      play([docHello(), ev("documents.state", docSurface({ enabled: false, extra_present: false }))]),
    );
    // The missing payload is the one dot no click here can clear — it gets the red one.
    const offChip = off.slice(off.indexOf('data-chip="documents"'));
    expect(offChip.slice(0, offChip.indexOf("</button>"))).toContain('data-state="error"');
  });

  it("the bubble says reading is all this build does to a corpus, and what state it is in", () => {
    const html = renderEvery(
      play([
        docHello(),
        ev(
          "documents.state",
          docSurface({ points_count: 135, database: "Qdrant 1.20.0 answered" }),
        ),
      ]),
    );
    const bubble = bubbleFor(html, /<button[^>]*data-chip="documents"[^>]*>/);
    expect(bubble).toContain("reading is the only thing done to them");
    expect(bubble).toContain("never the documents");
    expect(bubble).toContain("collection maximus_documents holds 135 vectors");
  });
});

describe("every control the bar emits", () => {
  it("says what it does, in a bubble, with every chip drawn", () => {
    // The bar is the part of the window a person uses without reading anything first, which is where
    // an unexplained control costs most: the microphone chip decides whether the machine is listening,
    // the head chip decides whether a command shows a window, and the five panel chips each open a
    // drawer whose rules are stated inside it.
    const full: MaximusState = {
      ...play([voiceHello(WAKED)]),
      shell: {
        available: true,
        enabled: true,
        headless: false,
        shell: "pwsh.exe",
        cwd: "C:/Maximus",
        timeout_s: 120,
        max_output_chars: 8_000,
        running: 0,
        problems: [],
      },
      browser: {
        available: true,
        enabled: true,
        headed: false,
        wanted_headed: true,
        pending_restart: true,
        browser: "chromium-1248",
        browser_source: "playwright-cache",
        runtime: "@playwright/mcp 0.0.83 via node.exe (bundled)",
        isolated: true,
        output_dir: "C:/Maximus/data/browser",
        problems: [],
      },
      memory: {
        facts: [],
        conflicts: [],
        counts: { "status:active": 0, conflicts: 0, revisions: 0 },
        query: "",
        truncated: false,
      },
      dream: {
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
      },
      jobs: {
        jobs: [],
        runs: [],
        counts: { jobs: 0, enabled: 0, runs: 0, failed: 0 },
        enabled: true,
        idle_only: true,
        catch_up: true,
        truncated: false,
      },
      skills: {
        skills: [],
        counts: { skills: 0, enabled: 0, from_conversation: 0, downloaded: 0, broken: 0 },
        enabled: true,
        max_context_chars: 4_000,
        injected: 0,
        omitted: 0,
        dir: "C:/Maximus/data/skills",
        problems: [],
        truncated: false,
        can_download: false,
        fetcher: "no `skills` CLI found — looked beside the bundle and in the repository",
      },
      mcp: {
        servers: [],
        tools: [],
        problems: [],
        path: "C:/Maximus/data/mcp.toml",
        applied: "",
        dismissed: [],
      },
      documents: docSurface({ points_count: 12, last_run: null, problem: null }),
    };
    expect(untippedControls(renderEvery(full))).toEqual([]);
  });
});
